"""Keeps the meetings tab in step with Calendly, so cancellations and reschedules show up in the sheet.

Calendly's free plan has no webhooks, so every MEETING_SYNC_SECONDS (default 60) this asks Calendly for the
meetings of our event type from yesterday to MAX_DAYS_AHEAD days ahead, and updates the sheet row of every
booking whose details changed. A cancelled booking becomes "cancelled"; a reschedule marks the old booking
"rescheduled" and adds the new one as its own row. Bookings made straight on the Calendly link are added too.

Cheap on the API: one call per run for the list of meetings, plus one per meeting that changed since the last run.
After a restart the first run rewrites every row in the window once (rows are matched on "Calendly invitee").
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx

from . import calendly as cal
from .booking import MAX_DAYS_AHEAD, SlotService
from .sheets import SheetsClient, SheetsError

log = logging.getLogger(__name__)

LOOKBACK = timedelta(days=1)
BACKOFF_SECONDS = 300  # wait this long after Calendly says "too many requests"


class MeetingSync:
    def __init__(self, slots: SlotService, db: SheetsClient):
        self.slots = slots
        self.db = db
        self._event_seen: dict[str, str] = {}  # event URI -> its updated_at when its invitees were last read
        self._written: dict[str, tuple] = {}  # invitee URI -> the row last written to the sheet
        self._old: dict[str, dict] = {}  # old invitee URI -> that invitee (for the reason of a reschedule)

    async def run_once(self) -> int:
        """One sync pass. Returns how many sheet rows were written."""
        host = await self.slots.host()
        now = datetime.now(timezone.utc)
        events = await self.slots.client.scheduled_events(
            host.user_uri,
            min_start_time=_iso(now - LOOKBACK),
            max_start_time=_iso(now + timedelta(days=MAX_DAYS_AHEAD)),
        )
        written = 0
        for event in events:
            if event.get("event_type") != host.event_type_uri:
                continue  # some other event type of the host's
            uri, updated = event["uri"], event.get("updated_at") or ""
            if self._event_seen.get(uri) == updated:
                continue  # nothing changed in this meeting since the last run
            all_saved = True
            for invitee in await self.slots.client.event_invitees(uri):
                row = cal.sync_row(invitee, event, await self._old_invitee(invitee))
                key = tuple(row.values())
                if self._written.get(invitee["uri"]) == key:
                    continue
                try:
                    await self.db.append("meetings", row, unique="Calendly invitee")
                except SheetsError:
                    log.exception("Could not update the meetings sheet for %s", invitee["uri"])
                    all_saved = False
                    continue
                self._written[invitee["uri"]] = key
                written += 1
            if all_saved:
                self._event_seen[uri] = updated
        if written:
            self.slots.invalidate()  # a cancelled slot is free again on the site straight away
            log.info("Meeting sync: updated %d row(s) in the meetings sheet", written)
        return written

    async def _old_invitee(self, invitee: dict) -> dict | None:
        """The booking a reschedule replaced (fetched once, then remembered)."""
        uri = invitee.get("old_invitee")
        if not uri:
            return None
        if uri not in self._old:
            try:
                self._old[uri] = await self.slots.client.get_resource(uri)
            except Exception:
                log.warning("Meeting sync: could not read the rescheduled booking %s", uri)
                return None
        return self._old[uri]

    async def run_forever(self, every_seconds: int) -> None:
        while True:
            wait = every_seconds
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429:
                    wait = BACKOFF_SECONDS
                    log.warning("Meeting sync: Calendly rate limit hit; waiting %d s", wait)
                else:
                    log.error("Meeting sync: Calendly error %s", exc.response.status_code)
            except Exception:
                log.exception("Meeting sync failed; will retry")
            await asyncio.sleep(wait)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
