"""Calendly API client, mapping Calendly bookings to our meetings rows, and the periodic sync."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

CALENDLY_API = "https://api.calendly.com"

log = logging.getLogger(__name__)

def meeting_status_for(invitee: dict[str, Any], scheduled_event: dict[str, Any]) -> str:
    """Map a Calendly invitee to our status. A reschedule cancels the old invitee with rescheduled=true."""
    canceled = invitee.get("status") == "canceled" or scheduled_event.get("status") == "canceled"
    if not canceled:
        return "scheduled"
    return "rescheduled" if invitee.get("rescheduled") else "cancelled"


def meeting_row(invitee: dict[str, Any], scheduled_event: dict[str, Any], status: str) -> dict[str, Any]:
    location = scheduled_event.get("location") or {}
    meeting_url = location.get("join_url") or None
    if not meeting_url and str(location.get("location") or "").startswith("http"):
        meeting_url = location["location"]
    return {
        "calendly_event_uri": scheduled_event["uri"],
        "calendly_invitee_uri": invitee["uri"],
        "invitee_name": (invitee.get("name") or "")[:200] or None,
        "invitee_email": (invitee.get("email") or "").lower()[:254] or None,
        "scheduled_at": scheduled_event["start_time"],
        "event_end_time": scheduled_event["end_time"],
        "meeting_status": status,
        "meeting_url": meeting_url,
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

    async def scheduled_events(self, user_uri: str, min_start_time: str) -> list[dict[str, Any]]:
        return await self._paginate(
            "/scheduled_events",
            {"user": user_uri, "min_start_time": min_start_time, "count": 100, "sort": "start_time:asc"},
        )

    async def invitees(self, event_uri: str) -> list[dict[str, Any]]:
        return await self._paginate(f"{event_uri}/invitees", {"count": 100})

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


async def sync_from_api(db, client: CalendlyClient, days_back: int = 60) -> dict:
    """Pull scheduled events and invitees from the Calendly API and upsert them.

    Uses the API as the source of truth, so cancellations and reschedules made in Calendly show up here too.
    """
    user = await client.current_user()
    since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    events = await client.scheduled_events(user["uri"], since)
    synced = 0
    for event in events:
        for invitee in await client.invitees(event["uri"]):
            row = meeting_row(invitee, event, meeting_status_for(invitee, event))
            await db.upsert("meetings", row, "calendly_invitee_uri")
            synced += 1
    return {"events": len(events), "invitees_synced": synced}
