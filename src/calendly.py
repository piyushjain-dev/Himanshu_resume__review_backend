"""Calendly API client and the mapping of a Calendly booking to a row of the meetings sheet."""

import logging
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
    }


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

