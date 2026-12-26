"""Feedback from the community: the "Share your feedback" form and the public reviews page.

Each review is a row in the sheet's "reviews" tab. The Status column is not on the form: it is a checkbox in
the sheet, ticked (shown) for new reviews. Untick it to hide a review from the page.

The reviewer types their role on the form (e.g. "Full Stack Developer"). After a review is saved, their LinkedIn
photo is looked up once through Bright Data (see linkedin_data.py) and kept on this server, because LinkedIn's
photo links expire. Reviews that were never looked up (older ones, or ones saved while Bright Data was off) are
filled in by a background job. The "Fetched" column records the lookup, so nobody is paid for twice. Without
Bright Data, a direct (usually refused) LinkedIn request is tried instead. Photo and Role can always be filled or
corrected by hand in the sheet; a lookup never overwrites them.

Order on the page: put a number in the sheet's Rank column to pin a review (1 = first, 2 = second, ...). Reviews
without a Rank come after the ranked ones, newest first.

The sheet's ID, Experience and Fetched columns are for the server only (Experience is no longer used and stays
empty; it is kept so the columns after it don't move).
"""

import asyncio
import html
import logging
import re
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import linkedin_data
from . import validation as v
from .linkedin_data import BrightData
from .security import HttpError, ValidationFailed
from .sheets import SheetsClient, SheetsError, sheet_time

log = logging.getLogger(__name__)

TAB = "reviews"
FEEDBACK_MIN = 10
FEEDBACK_MAX = 1000
ROLE_MAX = 60
# New reviews show on the page straight away; untick Status in the sheet to hide one.
NEW_REVIEW_STATUS = "TRUE"
# The meeting a review came from: the Calendly event ID that the WhatsApp follow-up puts in the feedback link
# (?m=...). It lets the "Pending reviews" tab match a review to its meeting without relying on names.
MEETING_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
CACHE_SECONDS = 60
SHOWN = {"true", "yes", "y", "1", "✓", "✔", "✅", "show", "shown", "approved"}


def is_shown(status: str | None) -> bool:
    return (status or "").strip().lower() in SHOWN


def check_rating(value: str | None, errors: dict[str, str]) -> int | None:
    text = v.clean_text(value)
    if text.isdigit() and 1 <= int(text) <= 5:
        return int(text)
    errors["rating"] = "Please pick a rating from 1 to 5 stars."
    return None


async def submit_review(
    db: SheetsClient,
    *,
    full_name: str | None,
    rating: str | None,
    linkedin_url: str | None,
    feedback: str | None,
    role: str | None = None,
    meeting: str | None = None,
) -> tuple[str, dict]:
    """Validate and save a review. Returns its ID and the saved row (the photo is added to it later)."""
    errors: dict[str, str] = {}
    name = v.check_name(full_name, errors)
    stars = check_rating(rating, errors)
    linkedin = v.check_linkedin(linkedin_url, errors, required=True)
    if linkedin and not urlparse(linkedin).path.lower().startswith("/in/"):
        errors["linkedin_url"] = "Please share your LinkedIn profile link, e.g. https://www.linkedin.com/in/your-name."
    job = " ".join(v.clean_text(role).split())
    if not job:
        errors["role"] = "Please tell us your role, e.g. Full Stack Developer."
    elif len(job) > ROLE_MAX:
        errors["role"] = f"Your role must be {ROLE_MAX} characters or fewer."
    text = v.check_long_text(feedback, errors, "feedback", required=True, label="Your feedback", max_len=FEEDBACK_MAX)
    if text and len(text) < FEEDBACK_MIN and "feedback" not in errors:
        errors["feedback"] = f"Please write a little more (at least {FEEDBACK_MIN} characters)."
    if errors:
        raise ValidationFailed(errors)
    review_id = str(uuid.uuid4())
    row = {
        "Submitted at": sheet_time(),
        "Full name": name,
        "Rating": stars,
        "LinkedIn": linkedin or "",
        "Feedback": text,
        "Status": NEW_REVIEW_STATUS,
        "ID": review_id,
        "Photo": "",
        "Role": job,
        "Experience": "",
        "Fetched": "",
        "Rank": "",
        "Meeting": meeting if meeting and MEETING_ID.fullmatch(meeting) else "",  # a bad value is dropped, not refused
    }
    try:
        await db.append(TAB, row)
    except SheetsError:
        log.exception("Saving to the reviews sheet failed")
        raise HttpError(502, "We couldn't save your feedback. Please try again.")
    feed.clear()  # show it on the next page load, not after the cache expires
    return review_id, row


LINKEDIN_PHOTO = re.compile(r"^https://media\.licdn\.com/dms/image/[\w./%=&?-]+$")
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
)


def _meta(page: str, prop: str) -> str:
    found = re.search(rf'property="{prop}"\s+content="([^"]*)"', page)
    return html.unescape(found.group(1)).strip() if found else ""


async def linkedin_profile(profile_url: str, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, str]:
    """The photo shown on a public LinkedIn profile; empty when LinkedIn doesn't share it."""
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, transport=transport,
                                     headers={"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en"}) as http:
            resp = await http.get(profile_url)
    except httpx.HTTPError:
        return {"photo": ""}
    if resp.status_code != 200:
        return {"photo": ""}
    url = _meta(resp.text, "og:image")
    return {"photo": url if LINKEDIN_PHOTO.match(url) else ""}  # LinkedIn's grey placeholder lives elsewhere: skip it


PHOTO_ROUTE = "/api/reviews/photos/"
PHOTO_NAME = re.compile(r"^[0-9a-f-]{36}\.(jpg|png|webp)$")
FIELDS = ("Photo",)


def _photo_lost(photo: str, photo_dir: Path) -> bool:
    """A photo this server saved but no longer has (e.g. the lookup ran on another machine)."""
    return photo.startswith(PHOTO_ROUTE) and not (photo_dir / photo[len(PHOTO_ROUTE):]).is_file()


async def _save_photo(bd: BrightData, url: str, review_id: str, photo_dir: Path) -> str:
    got = await bd.photo(url)
    if not got or not re.fullmatch(r"[0-9a-f-]{36}", review_id):
        return ""
    data, ext = got
    photo_dir.mkdir(parents=True, exist_ok=True)
    (photo_dir / f"{review_id}.{ext}").write_bytes(data)
    return f"{PHOTO_ROUTE}{review_id}.{ext}"


async def look_up(db: SheetsClient, bd: BrightData, review_id: str, linkedin: str, photo_dir: Path) -> None:
    """Fill in one review's photo from LinkedIn (unless it has one), and mark it fetched."""
    record = await bd.profile(linkedin)
    found = {"Photo": ""}
    if record:
        if linkedin_data.photo_url(record):
            found["Photo"] = await _save_photo(bd, linkedin_data.photo_url(record), review_id, photo_dir)
    try:
        rows = await db.read(TAB)  # read again just before writing, so edits made meanwhile are kept
        row = next((r for r in rows if r.get("ID") == review_id), None)
        if row is None:
            return
        if _photo_lost((row.get("Photo") or "").strip(), photo_dir):
            row["Photo"] = ""
        for key in FIELDS:
            if not (row.get(key) or "").strip() and found[key]:
                row[key] = found[key]
        row["Fetched"] = f"{date.today():%d %b %Y}" + ("" if record else " (no data)")
        await db.append(TAB, row, unique="ID")
    except SheetsError:
        log.exception("Saving the LinkedIn data for review %s failed", review_id)
        return
    feed.clear()


async def add_linkedin_data(db: SheetsClient, row: dict, bd: BrightData | None, photo_dir: Path) -> None:
    """After a review is saved. Without Bright Data, a direct LinkedIn request (usually refused) is tried."""
    if bd:
        await look_up(db, bd, row["ID"], row["LinkedIn"], photo_dir)
        return
    found = await linkedin_profile(row["LinkedIn"])
    if not found["photo"]:
        log.info("No LinkedIn photo for review %s", row["ID"])
        return
    try:
        await db.append(TAB, {**row, "Photo": found["photo"]}, unique="ID")
    except SheetsError:
        log.exception("Saving the LinkedIn photo for review %s failed", row["ID"])
        return
    feed.clear()


async def look_up_missing(db: SheetsClient, bd: BrightData, photo_dir: Path, limit: int = 20) -> int:
    """Look up reviews that never were (shown ones only). Returns how many were looked up."""
    try:
        rows = await db.read(TAB)
    except SheetsError:
        log.exception("Reading the reviews sheet for LinkedIn lookups failed")
        return 0
    todo = [r for r in rows if is_shown(r.get("Status")) and (r.get("LinkedIn") or "").startswith("https://")
            and r.get("ID") and (not (r.get("Fetched") or "").strip() or _photo_lost((r.get("Photo") or "").strip(), photo_dir))
            ][:limit]
    for r in todo:
        await look_up(db, bd, r["ID"], r["LinkedIn"].strip(), photo_dir)
    return len(todo)


async def look_up_forever(db: SheetsClient, bd: BrightData, photo_dir: Path, seconds: int) -> None:
    while True:
        try:
            done = await look_up_missing(db, bd, photo_dir)
            if done:
                log.info("Looked up LinkedIn data for %s review(s)", done)
        except Exception:  # keep the loop alive
            log.exception("LinkedIn lookup run failed")
        await asyncio.sleep(seconds)


def _public(row: dict[str, str]) -> dict | None:
    """What the page may show for one row, or None if it is hidden or unusable."""
    if not is_shown(row.get("Status")):
        return None
    name = " ".join((row.get("Full name") or "").split())
    text = (row.get("Feedback") or "").strip()
    try:
        stars = int(float(row.get("Rating") or 0))
    except ValueError:
        stars = 0
    if not name or not text or not 1 <= stars <= 5:
        return None
    linkedin = (row.get("LinkedIn") or "").strip()
    photo = (row.get("Photo") or "").strip()
    if photo.startswith(PHOTO_ROUTE) and not PHOTO_NAME.match(photo[len(PHOTO_ROUTE):]):
        photo = ""
    role = " ".join((row.get("Role") or "").split())[:80]
    return {
        "id": row.get("ID") or "",
        "name": name,
        "rating": stars,
        "linkedin": linkedin if linkedin.startswith("https://") else None,
        "feedback": text,
        "date": nice_date(row.get("Submitted at")),
        # A photo kept on this server (from the LinkedIn lookup), or any https image link pasted into the sheet.
        "photo": photo if (photo.startswith("https://") or photo.startswith(PHOTO_ROUTE)) and len(photo) < 2000 else None,
        "role": role or None,
        "rank": rank_of(row.get("Rank")),
    }


def nice_date(text: str | None) -> str:
    """"18 Dec 2026, 1:43 AM" or a date typed in the sheet as "12/17/2026" -> "18 Dec 2026" / "17 Dec 2026"."""
    text = (text or "").split(",")[0].strip()
    found = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if found:
        try:
            return f"{date(int(found.group(3)), int(found.group(1)), int(found.group(2))):%d %b %Y}".lstrip("0")
        except ValueError:
            return text
    return text


def rank_of(text: str | None) -> float | None:
    """The Rank column: a number pins the review (smaller shows first); anything else means no rank."""
    try:
        value = float((text or "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def order(item: dict) -> tuple:
    """Ranked reviews first (by rank), then the rest. Ties keep the newest first (the list is newest first)."""
    return (0, item["rank"]) if item["rank"] is not None else (1, 0)


class ReviewFeed:
    """The shown reviews in page order (see order()), read from the sheet at most once a minute."""

    def __init__(self) -> None:
        self._data: list[dict] | None = None
        self._at = 0.0
        self._version = 0  # bumped by clear(): a read that started before it must not be cached

    def clear(self) -> None:
        self._at = 0.0
        self._version += 1

    async def get(self, db: SheetsClient) -> list[dict]:
        if self._data is not None and time.monotonic() - self._at < CACHE_SECONDS:
            return self._data
        version = self._version
        try:
            rows = await db.read(TAB)
        except SheetsError:
            log.exception("Reading the reviews sheet failed")
            return self._data or []  # keep showing what we had
        items = [r for r in (_public(row) for row in reversed(rows)) if r]
        items.sort(key=order)
        if version == self._version:  # nothing was saved while we were reading
            self._data, self._at = items, time.monotonic()
        return items


feed = ReviewFeed()


async def public_reviews(db: SheetsClient) -> dict:
    items = await feed.get(db)
    average = round(sum(r["rating"] for r in items) / len(items), 1) if items else None
    return {"reviews": items, "count": len(items), "average": average}
