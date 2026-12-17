"""Feedback from the community: the "Share your feedback" form and the public reviews page.

Each review is a row in the sheet's "reviews" tab. The Status column is not on the form: it is a checkbox in
the sheet, ticked (shown) for new reviews. Untick it to hide a review from the page.

The reviewer's LinkedIn profile photo is looked up after the review is saved. This is best effort: LinkedIn
often refuses requests from servers, and then the card shows their initials. A photo link can also be pasted
into the Photo column of the sheet by hand.
"""

import html
import logging
import re
import time
import uuid
from urllib.parse import urlparse

import httpx

from . import validation as v
from .security import HttpError, ValidationFailed
from .sheets import SheetsClient, SheetsError, sheet_time

log = logging.getLogger(__name__)

TAB = "reviews"
FEEDBACK_MIN = 10
FEEDBACK_MAX = 1000
# New reviews show on the page straight away; untick Status in the sheet to hide one.
NEW_REVIEW_STATUS = "TRUE"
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
) -> tuple[str, dict]:
    """Validate and save a review. Returns its ID and the saved row (the photo is added to it later)."""
    errors: dict[str, str] = {}
    name = v.check_name(full_name, errors)
    stars = check_rating(rating, errors)
    linkedin = v.check_linkedin(linkedin_url, errors, required=True)
    if linkedin and not urlparse(linkedin).path.lower().startswith("/in/"):
        errors["linkedin_url"] = "Please share your LinkedIn profile link, e.g. https://www.linkedin.com/in/your-name."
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


async def linkedin_photo(profile_url: str, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """The profile photo shown on a public LinkedIn profile, or "" if LinkedIn doesn't share one with us."""
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, transport=transport,
                                     headers={"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en"}) as http:
            resp = await http.get(profile_url)
    except httpx.HTTPError:
        return ""
    if resp.status_code != 200:
        return ""
    found = re.search(r'property="og:image"\s+content="([^"]+)"', resp.text)
    url = html.unescape(found.group(1)) if found else ""
    return url if LINKEDIN_PHOTO.match(url) else ""  # LinkedIn's grey placeholder lives elsewhere: skip it


async def add_photo(db: SheetsClient, row: dict) -> None:
    """After the review is saved: look up the LinkedIn photo and write it into the same row."""
    photo = await linkedin_photo(row["LinkedIn"])
    if not photo:
        log.info("No LinkedIn photo for review %s", row["ID"])
        return
    try:
        await db.append(TAB, {**row, "Photo": photo}, unique="ID")
    except SheetsError:
        log.exception("Saving the LinkedIn photo for review %s failed", row["ID"])
        return
    feed.clear()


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
    return {
        "id": row.get("ID") or "",
        "name": name,
        "rating": stars,
        "linkedin": linkedin if linkedin.startswith("https://") else None,
        "feedback": text,
        "date": (row.get("Submitted at") or "").split(",")[0].strip(),
        # Filled in by the LinkedIn lookup, or pasted into the sheet by hand (any https image link).
        "photo": photo if photo.startswith("https://") and len(photo) < 2000 else None,
    }


class ReviewFeed:
    """The shown reviews, newest first, read from the sheet at most once a minute."""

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
        if version == self._version:  # nothing was saved while we were reading
            self._data, self._at = items, time.monotonic()
        return items


feed = ReviewFeed()


async def public_reviews(db: SheetsClient) -> dict:
    items = await feed.get(db)
    average = round(sum(r["rating"] for r in items) / len(items), 1) if items else None
    return {"reviews": items, "count": len(items), "average": average}
