"""Calendly API client and the mapping of a Calendly booking to a row of the meetings sheet."""

import logging
import re
from typing import Any

import httpx

from .sheets import sheet_time

CALENDLY_API = "https://api.calendly.com"

log = logging.getLogger(__name__)


def meeting_status_for(invitee: dict[str, Any], scheduled_event: dict[str, Any]) -> str:
    """Map a Calendly invitee to our status. A reschedule cancels the old invitee with rescheduled=true."""
    canceled = invitee.get("status") == "canceled" or scheduled_event.get("status") == "canceled"
    if not canceled:
        return "scheduled"
    return "rescheduled" if invitee.get("rescheduled") else "cancelled"


def meeting_row(invitee: dict[str, Any], scheduled_event: dict[str, Any], status: str, source: str) -> dict[str, Any]:
    """One row of the meetings sheet (column name -> value). Times are shown in India time."""
    location = scheduled_event.get("location") or {}
    meeting_url = location.get("join_url") or ""
    if not meeting_url and str(location.get("location") or "").startswith("http"):
        meeting_url = location["location"]
    return {
        "Booked at": sheet_time(),
        "Meeting time (IST)": sheet_time(scheduled_event["start_time"]),
        "Name": (invitee.get("name") or "")[:200],
        "Email": (invitee.get("email") or "").lower()[:254],
        "Status": status,
        "Meet link": meeting_url,
        "Booked via": source,
        "Calendly invitee": invitee["uri"],
        # Filled in by sync_row when the booking is cancelled or rescheduled. Always present so every
        # writer sends the same columns (the script rewrites the header row when the columns differ).
        "Cancelled by": "",
        "Reason": "",
        "Form ID": form_id(invitee),
    }


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def form_id(invitee: dict[str, Any] | None) -> str:
    """The ID of the candidate / reviewer form this booking belongs to. The site passes it to Calendly as
    utm_content, and Calendly keeps it on the booking. Only a well-formed ID is used ("" otherwise)."""
    value = (((invitee or {}).get("tracking") or {}).get("utm_content") or "").strip()
    return value.lower() if UUID_RE.match(value) else ""


def booked_via(invitee: dict[str, Any]) -> str:
    """Where a booking came from, worked out from Calendly's own data so it is the same every time."""
    if invitee.get("old_invitee"):
        return "Rescheduled"
    if ((invitee.get("tracking") or {}).get("utm_source") or "").lower() == "website":
        return "Website"
    return "Calendly link"


def cancelled_by(invitee: dict[str, Any]) -> str:
    """Who cancelled (or rescheduled) a booking, e.g. "Asha (invitee)" or "Himanshu Jain (host)"."""
    c = invitee.get("cancellation") or {}
    if not c:
        return ""
    who = "host" if c.get("canceler_type") == "host" else "invitee"
    name = (c.get("canceled_by") or "").strip()
    return f"{name} ({who})"[:200] if name else who


def cancel_reason(invitee: dict[str, Any]) -> str:
    """The reason typed into Calendly's cancel / reschedule page ("" when none was given)."""
    return ((invitee.get("cancellation") or {}).get("reason") or "").strip()[:1000]


def sync_row(
    invitee: dict[str, Any], scheduled_event: dict[str, Any], old_invitee: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The meetings-tab row for a booking as Calendly has it now. "Booked at" is when the booking was made.

    A cancelled or rescheduled booking gets who did it and their reason. The new booking made by a reschedule
    gets the reason from the booking it replaced (`old_invitee`), so the dashboard can show why it moved."""
    status = meeting_status_for(invitee, scheduled_event)
    row = meeting_row(invitee, scheduled_event, status, booked_via(invitee))
    if invitee.get("created_at"):
        row["Booked at"] = sheet_time(invitee["created_at"])
    if status != "scheduled":
        row["Cancelled by"] = cancelled_by(invitee)
        row["Reason"] = cancel_reason(invitee) or "No reason given"
    elif old_invitee:
        row["Cancelled by"] = cancelled_by(old_invitee)
        row["Reason"] = "Rescheduled: " + (cancel_reason(old_invitee) or "no reason given")
    if old_invitee and not row["Form ID"]:
        row["Form ID"] = form_id(old_invitee)  # a reschedule keeps the link to the same form
    return row


class CalendlyClient:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=CALENDLY_API,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = await self._http.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    async def current_user(self) -> dict[str, Any]:
        return (await self._get("/users/me"))["resource"]

    async def _paginate(self, url: str, params: dict[str, Any], max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        next_params: dict[str, Any] | None = params
        for _ in range(max_pages):
            if not next_url:
                break
            data = await self._get(next_url, next_params)
            items.extend(data.get("collection", []))
            next_url = (data.get("pagination") or {}).get("next_page")
            next_params = None  # next_page already carries the query string
        return items

    async def scheduled_events(self, user_uri: str, *, min_start_time: str, max_start_time: str) -> list[dict[str, Any]]:
        """The host's meetings (active and cancelled) starting in the given window."""
        return await self._paginate(
            "/scheduled_events",
            {"user": user_uri, "min_start_time": min_start_time, "max_start_time": max_start_time, "count": 100},
        )

    async def event_invitees(self, event_uri: str) -> list[dict[str, Any]]:
        """Everyone booked on one meeting, cancelled bookings included."""
        if not event_uri.startswith(CALENDLY_API + "/scheduled_events/"):
            raise ValueError("Not a Calendly scheduled event URI")
        return await self._paginate(event_uri + "/invitees", {"count": 100})

    async def get_resource(self, uri: str) -> dict[str, Any]:
        """GET an absolute Calendly API URI. Callers must validate the URI first."""
        if not uri.startswith(CALENDLY_API + "/"):
            raise ValueError("Not a Calendly API URI")
        return (await self._get(uri))["resource"]

    async def event_types(self, user_uri: str) -> list[dict[str, Any]]:
        return await self._paginate("/event_types", {"user": user_uri, "count": 100})

    async def availability_schedules(self, user_uri: str) -> list[dict[str, Any]]:
        return (await self._get("/user_availability_schedules", {"user": user_uri})).get("collection", [])

    async def create_invitee(self, body: dict[str, Any]) -> httpx.Response:
        """POST /invitees (Scheduling API). Returns the raw response so callers can handle 4xx/429."""
        return await self._http.post("/invitees", json=body)

    async def available_times(self, event_type_uri: str, start_time: str, end_time: str) -> list[dict[str, Any]]:
        """Open slots (max 7-day window). Already excludes booked times and the host's calendar conflicts."""
        data = await self._get(
            "/event_type_available_times",
            {"event_type": event_type_uri, "start_time": start_time, "end_time": end_time},
        )
        return data.get("collection", [])

