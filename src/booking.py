"""Public booking slots: every slot in the host's working hours, marked available or not.

Calendly's own calendar simply hides taken times. Here we build the full grid from the host's
availability schedule and mark any slot Calendly doesn't offer (already booked, calendar busy,
too soon) as unavailable, so visitors see it greyed out. Never returns who booked a slot.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import calendly as cal
from .calendly import CalendlyClient
from .security import HttpError
from .sheets import SheetsClient, SheetsError

log = logging.getLogger(__name__)

HOST_TTL = 600  # seconds
SLOTS_TTL = 60
MAX_DAYS_AHEAD = 62  # how far ahead the month view can go
INVITEE_URI_RE = re.compile(
    r"^https://api\.calendly\.com/scheduled_events/[A-Za-z0-9-]{8,64}/invitees/[A-Za-z0-9-]{8,64}$"
)


@dataclass
class HostInfo:
    user_uri: str
    host_name: str
    event_type_uri: str
    event_name: str
    duration: int  # minutes
    timezone: str
    rules: list[dict[str, Any]]
    location_kind: str | None
    location: dict[str, Any] | None
    questions: list[dict[str, Any]]


class SlotService:
    """Caches host info and slot lookups so page views don't hammer the Calendly API."""

    def __init__(self, client: CalendlyClient, calendly_url: str):
        self.client = client
        self.calendly_url = calendly_url.rstrip("/")
        self._host: tuple[float, HostInfo] | None = None
        self._slots: dict[str, tuple[float, dict]] = {}
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._slots.clear()

    async def host(self) -> HostInfo:
        if self._host and time.monotonic() - self._host[0] < HOST_TTL:
            return self._host[1]
        user = await self.client.current_user()
        event_type = next(
            (e for e in await self.client.event_types(user["uri"])
             if e.get("scheduling_url", "").rstrip("/") == self.calendly_url and e.get("active")),
            None,
        )
        if not event_type:
            raise HttpError(503, "Booking is not configured correctly. Please try again later.")
        schedules = await self.client.availability_schedules(user["uri"])
        schedule = next((s for s in schedules if s.get("default")), schedules[0] if schedules else {})
        locations = event_type.get("locations") or []
        info = HostInfo(
            user_uri=user["uri"],
            host_name=user.get("name") or "",
            event_type_uri=event_type["uri"],
            event_name=event_type.get("name", "Meeting"),
            duration=int(event_type.get("duration") or 30),
            timezone=schedule.get("timezone") or user.get("timezone") or "UTC",
            rules=schedule.get("rules", []),
            location_kind=(locations[0].get("kind") if locations else None),
            location=(locations[0] if len(locations) == 1 else None),
            questions=[q for q in event_type.get("custom_questions") or [] if q.get("enabled")],
        )
        self._host = (time.monotonic(), info)
        return info

    async def month(self, ym: str) -> dict:
        """All slots for a calendar month (in the host's timezone), for the month-calendar view."""
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", ym or ""):
            raise HttpError(400, "Invalid month.")
        key = f"m:{ym}"
        cached = self._slots.get(key)
        if cached and time.monotonic() - cached[0] < SLOTS_TTL:
            return cached[1]
        async with self._lock:
            cached = self._slots.get(key)
            if cached and time.monotonic() - cached[0] < SLOTS_TTL:
                return cached[1]
            result = await self._build_month(ym)
            self._slots[key] = (time.monotonic(), result)
            return result

    async def _build_month(self, ym: str) -> dict:
        host = await self.host()
        tz = ZoneInfo(host.timezone)
        year, mon = int(ym[:4]), int(ym[5:])
        month_start = datetime(year, mon, 1, tzinfo=tz)
        month_end = datetime(year + (mon == 12), mon % 12 + 1, 1, tzinfo=tz)
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=MAX_DAYS_AHEAD)
        this_month = now.astimezone(tz).strftime("%Y-%m")

        start = max(month_start.astimezone(timezone.utc), now + timedelta(minutes=1))
        end = min(month_end.astimezone(timezone.utc), horizon)
        open_by_start: dict[datetime, dict] = {}
        grid: set[datetime] = set()
        if start < end:
            windows = []  # Calendly allows at most 7 days per availability request
            chunk = start
            while chunk < end:
                windows.append((chunk, min(chunk + timedelta(days=7), end)))
                chunk = windows[-1][1]
            results = await asyncio.gather(*(
                self.client.available_times(host.event_type_uri, _iso(a), _iso(b)) for a, b in windows
            ))  # fetched in parallel
            for batch in results:
                for s in batch:
                    if s.get("status") == "available":
                        open_by_start[_parse(s["start_time"])] = s
            grid = _working_hours_grid(host, tz, start, end)

        days: dict[str, list[dict]] = {}
        for st in sorted(grid | set(open_by_start)):
            if st < now:
                continue
            slot = open_by_start.get(st)
            days.setdefault(st.astimezone(tz).date().isoformat(), []).append({
                "start_time": _iso(st),
                "available": slot is not None,
                "scheduling_url": slot.get("scheduling_url") if slot else None,
            })
        return {
            "host_name": host.host_name,
            "event_name": host.event_name,
            "duration": host.duration,
            "host_timezone": host.timezone,
            "location_kind": host.location_kind,
            "month": ym,
            "has_prev": ym > this_month,
            "has_next": month_end.astimezone(timezone.utc) < horizon,
            "days": [{"date": d, "slots": s} for d, s in sorted(days.items())],
        }


def _working_hours_grid(host: HostInfo, tz: ZoneInfo, start: datetime, end: datetime) -> set[datetime]:
    """All slot start times inside the host's weekly hours / date overrides, stepping by duration."""
    weekly = {r["wday"]: r.get("intervals", []) for r in host.rules if r.get("type") == "wday"}
    overrides = {r["date"]: r.get("intervals", []) for r in host.rules if r.get("type") == "date"}
    step = timedelta(minutes=host.duration)
    out: set[datetime] = set()
    day: date = start.astimezone(tz).date()
    last: date = end.astimezone(tz).date()
    while day <= last:
        intervals = overrides.get(day.isoformat(), weekly.get(day.strftime("%A").lower(), []))
        for iv in intervals:
            t = datetime.combine(day, _hm(iv["from"]), tz)
            stop = datetime.combine(day, _hm(iv["to"]), tz) if iv["to"] != "24:00" else datetime.combine(day + timedelta(days=1), _hm("00:00"), tz)
            while t + step <= stop:
                utc = t.astimezone(timezone.utc)
                if start <= utc < end:
                    out.add(utc)
                t += step
        day += timedelta(days=1)
    return out


def _hm(value: str):
    return datetime.strptime(value, "%H:%M").time()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).replace(microsecond=0)


async def confirm_booking(db: SheetsClient, slots: SlotService, invitee_uri: str) -> dict:
    """Record a booking right after the embed reports it. Data is re-fetched from the Calendly API,
    so a forged request can't create fake meetings: it can only re-record a real booking of our event type."""
    if not INVITEE_URI_RE.match(invitee_uri or ""):
        raise HttpError(400, "Invalid booking reference.")
    host = await slots.host()
    try:
        invitee = await slots.client.get_resource(invitee_uri)
        event = await slots.client.get_resource(invitee["event"])
    except Exception:
        log.exception("Could not fetch Calendly booking")
        raise HttpError(404, "Booking not found.")
    if event.get("event_type") != host.event_type_uri:
        raise HttpError(404, "Booking not found.")
    status = cal.meeting_status_for(invitee, event)
    try:
        await db.append("meetings", cal.meeting_row(invitee, event, status, "Calendly form"), unique="Calendly invitee")
    except SheetsError:
        log.exception("Booked in Calendly but could not add it to the meetings sheet")
    slots.invalidate()
    return {"ok": True, "status": status, "scheduled_at": event["start_time"]}


CONFERENCE_KINDS = {
    "google_conference", "zoom_conference", "microsoft_teams_conference", "gotomeeting_conference", "webex_conference",
}


def _location_body(host: HostInfo) -> dict[str, Any] | None:
    loc = host.location
    if not loc:
        return None
    kind = loc.get("kind")
    if kind in CONFERENCE_KINDS or kind == "inbound_call":
        return {"kind": kind}
    if kind in ("physical", "custom") and loc.get("location"):
        return {"kind": kind, "location": loc["location"]}
    return None  # needs input we don't collect (e.g. outbound_call phone) -> use Calendly's form


async def book_slot(
    db: SheetsClient, slots: SlotService, *, start_time: str, name: str, email: str, timezone_name: str, notes: str | None
) -> dict:
    """Book directly through Calendly's Scheduling API (no Calendly form, so no CAPTCHA).

    Returns {"ok": True, ...} on success, or {"ok": False, "fallback_url": ...} when the API can't be used
    (free-plan daily limit, unsupported event settings) so the page can show Calendly's own form instead.
    """
    host = await slots.host()
    start = _parse(start_time)
    if start <= datetime.now(timezone.utc):
        raise HttpError(409, "That time has already passed. Please pick another slot.")
    fallback_url = f"{slots.calendly_url}/{_iso(start)}"

    required = [q for q in host.questions if q.get("required")]
    location = _location_body(host)
    if required or (host.location and location is None):
        return {"ok": False, "fallback_url": fallback_url, "reason": "unsupported"}

    body: dict[str, Any] = {
        "event_type": host.event_type_uri,
        "start_time": _iso(start),
        "invitee": {"name": name, "email": email, "timezone": timezone_name},
    }
    if location:
        body["location"] = location
    text_q = next((q for q in host.questions if q.get("type") in ("text", "string")), None)
    if notes and text_q:
        body["questions_and_answers"] = [
            {"question": text_q["name"], "answer": notes, "position": text_q.get("position", 0)}
        ]

    resp = await slots.client.create_invitee(body)
    if resp.status_code == 429:
        log.warning("Calendly booking API limit reached; falling back to Calendly form")
        return {"ok": False, "fallback_url": fallback_url, "reason": "limit"}
    if resp.status_code in (400, 404, 409, 422):
        slots.invalidate()
        log.info("Calendly rejected booking: %s %s", resp.status_code, resp.text[:300])
        raise HttpError(409, "Sorry, that slot was just taken. Please pick another time.")
    if resp.status_code >= 300:
        log.error("Calendly booking failed: %s %s", resp.status_code, resp.text[:300])
        return {"ok": False, "fallback_url": fallback_url, "reason": "error"}

    invitee = resp.json()["resource"]
    slots.invalidate()
    try:  # the booking already exists in Calendly; the sheet row is a record of it
        event = await slots.client.get_resource(invitee["event"])
        await db.append("meetings", cal.meeting_row(invitee, event, "scheduled", "Website"), unique="Calendly invitee")
    except Exception:
        log.exception("Booked in Calendly but could not add it to the meetings sheet")
    return {"ok": True, "start_time": _iso(start)}
