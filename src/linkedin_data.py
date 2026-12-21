"""Public LinkedIn profile data for review cards (photo, role, experience), through Bright Data's LinkedIn
People Profiles dataset. One profile is one paid record, so each review is looked up once.

Bright Data sees only what a logged-out visitor sees: usually the photo, current company, education and the
About text, but not the job title or the list of jobs. Role and experience are worked out from those.
"""

import asyncio
import logging
import re
from datetime import date

import httpx

log = logging.getLogger(__name__)

API = "https://api.brightdata.com/datasets/v3"
POLL_SECONDS = 10
MAX_WAIT_SECONDS = 300
MAX_PHOTO_BYTES = 2_000_000
PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class BrightData:
    def __init__(self, api_key: str, dataset_id: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.dataset_id = dataset_id
        self._http = httpx.AsyncClient(
            timeout=90.0, transport=transport, headers={"Authorization": f"Bearer {api_key}"}
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def profile(self, url: str) -> dict | None:
        """The profile record, or None if Bright Data has nothing for it (or fails)."""
        try:
            r = await self._http.post(
                f"{API}/scrape", params={"dataset_id": self.dataset_id, "format": "json", "include_errors": "true"},
                json=[{"url": url}],
            )
            if r.status_code == 202:  # still running after a minute: wait for the snapshot
                data = await self._snapshot(r.json()["snapshot_id"])
            elif r.status_code == 200:
                data = r.json()
            else:
                log.warning("Bright Data answered %s for a profile lookup", r.status_code)
                return None
        except (httpx.HTTPError, ValueError, KeyError):
            log.exception("Bright Data profile lookup failed")
            return None
        record = data[0] if isinstance(data, list) and data else data
        if not isinstance(record, dict) or record.get("error") or not record.get("name"):
            return None
        return record

    async def _snapshot(self, snapshot_id: str) -> list | dict:
        waited = 0
        while waited < MAX_WAIT_SECONDS:
            await asyncio.sleep(POLL_SECONDS)
            waited += POLL_SECONDS
            status = (await self._http.get(f"{API}/progress/{snapshot_id}")).json().get("status")
            if status == "ready":
                return (await self._http.get(f"{API}/snapshot/{snapshot_id}", params={"format": "json"})).json()
            if status == "failed":
                return []
        return []

    async def photo(self, url: str) -> tuple[bytes, str] | None:
        """Download a profile photo: (bytes, file extension), or None. LinkedIn photo links expire, so we keep a copy."""
        if not url.startswith("https://media.licdn.com/"):
            return None
        try:
            async with httpx.AsyncClient(timeout=20.0) as http:
                r = await http.get(url)
        except httpx.HTTPError:
            return None
        kind = r.headers.get("content-type", "").split(";")[0].strip()
        if r.status_code != 200 or kind not in PHOTO_TYPES or not 0 < len(r.content) <= MAX_PHOTO_BYTES:
            return None
        return r.content, PHOTO_TYPES[kind]


def _year_month(text: str | None) -> date | None:
    found = re.match(r"\s*(\d{4})(?:-(\d{1,2}))?", text or "")
    if not found:
        return None
    return date(int(found.group(1)), int(found.group(2) or 6), 1)  # a year alone: count from mid-year


def _plus_years(since: date, today: date) -> str:
    years = (today - since).days // 365
    return "Fresher" if years < 1 else f"{years}+ years"


def _about(record: dict) -> str:
    return " ".join((record.get("about") or "").replace("\u2019", "'").split())


def is_student(record: dict, today: date) -> bool:
    words = f"{record.get('position') or ''} {_about(record)}".lower()
    if re.search(r"\b(i'?m|i am)\s+(an?\s+)?([\w-]+\s+){0,3}student\b|\bfinal[- ]year\b|\bundergrad", words):
        return True
    ends = [_year_month(e.get("end_year")) for e in record.get("education") or []]
    return any(end and end > today for end in ends)


def experience(record: dict, today: date | None = None) -> str:
    """"Student", "Fresher" or "N+ years": from the jobs if LinkedIn shows them, else years since graduating."""
    today = today or date.today()
    if is_student(record, today):
        return "Student"
    starts = [_year_month(j.get("start_date")) for j in record.get("experience") or []]
    starts = [s for s in starts if s]
    if starts:
        return _plus_years(min(starts), today)
    ends = [_year_month(e.get("end_year")) for e in record.get("education") or []]
    ends = [e for e in ends if e and e <= today]
    return _plus_years(max(ends), today) if ends else ""


_TITLE = r"([A-Za-z][\w/&+-]*(?: [A-Za-z][\w/&+-]*){0,4})"
ABOUT_ROLE = [
    re.compile(rf"\b[Aa]s an? {_TITLE} at ([A-Z][\w&.-]*(?: [A-Z][\w&.-]*){{0,3}})"),  # "As a Data Engineer at Genpact"
    re.compile(rf"^{_TITLE} with \d+\+? years"),  # "Embedded Software Engineer with 5+ years of experience"
    re.compile(rf"\bI am an? {_TITLE}(?: with| at| who|,|\.)"),  # "I am an HR professional with an MBA"
]


def about_role(record: dict) -> str:
    text = _about(record)
    for pattern in ABOUT_ROLE:
        found = pattern.search(text)
        if found:
            title = found.group(1).strip()
            title = title[0].upper() + title[1:]
            return f"{title} at {found.group(2)}" if found.lastindex and found.lastindex > 1 else title
    return ""


def role(record: dict, today: date | None = None) -> str:
    """Their headline when LinkedIn shows it; else a title from their About, "Student, <college>",
    or "Working at <company>"."""
    today = today or date.today()
    headline = " ".join((record.get("position") or "").split())
    if headline:
        return headline[:80]
    if is_student(record, today):
        colleges = [e.get("title") for e in record.get("education") or [] if e.get("title")]
        return f"Student, {colleges[0]}"[:80] if colleges else "Student"
    company = (record.get("current_company") or {}).get("name")
    from_about = about_role(record)
    if from_about:
        if company and " at " not in from_about:
            from_about = f"{from_about} at {company}"
        return from_about[:80]
    return f"Working at {company}"[:80] if company else ""


def photo_url(record: dict) -> str:
    url = record.get("avatar") or ""
    return "" if record.get("default_avatar") else url
