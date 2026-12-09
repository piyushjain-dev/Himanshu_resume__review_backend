"""Meeting sync: cancellations and reschedules in Calendly reach the meetings tab."""

import asyncio

import httpx
import pytest

from src import calendly as cal
from src.booking import SlotService
from src.meeting_sync import MeetingSync

from .test_booking import ET, OTHER_ET, FakeCalendly

API = "https://api.calendly.com/scheduled_events"


def event(eid, start, status="active", updated="1", event_type=ET):
    return {
        "uri": f"{API}/{eid}", "event_type": event_type, "start_time": start, "status": status, "updated_at": updated,
        "location": {"join_url": f"https://calendly.com/events/{eid}/google_meet"},
    }


def invitee(eid, iid, name="Asha", email="asha@example.com", status="active", **extra):
    return {"uri": f"{API}/{eid}/invitees/{iid}", "name": name, "email": email, "status": status,
            "created_at": "2026-12-09T05:00:00Z", **extra}


class SyncCalendly(FakeCalendly):
    def __init__(self):
        super().__init__()
        self.events: list[dict] = []
        self.invitees: dict[str, list[dict]] = {}
        self.invitee_calls = 0
        self.error: Exception | None = None

    async def scheduled_events(self, user, *, min_start_time, max_start_time):
        if self.error:
            raise self.error
        return self.events

    async def event_invitees(self, event_uri):
        self.invitee_calls += 1
        return self.invitees.get(event_uri, [])

    async def get_resource(self, uri):
        for people in self.invitees.values():
            for person in people:
                if person["uri"] == uri:
                    return person
        return await super().get_resource(uri)


@pytest.fixture
def fake():
    return SyncCalendly()


@pytest.fixture
def sync(fake, db):
    return MeetingSync(SlotService(fake, "https://calendly.com/host/30min"), db)


def run(coro):
    return asyncio.run(coro)


def rows(db):
    return {r["Calendly invitee"].rsplit("/", 1)[1]: r for r in db.tabs["meetings"]}


def test_adds_new_booking_with_its_details(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", tracking={"utm_source": "website"})]
    assert run(sync.run_once()) == 1
    row = rows(db)["I1"]
    assert row["Meeting time (IST)"] == "20 Dec 2026, 9:45 AM"
    assert row["Booked at"] == "09 Dec 2026, 10:30 AM"  # when it was booked, not when synced
    assert row["Status"] == "scheduled"
    assert row["Booked via"] == "Website"
    assert row["Meet link"] == "https://calendly.com/events/E1/google_meet"
    assert row["Cancelled by"] == "" and row["Reason"] == ""


def test_cancellation_updates_the_same_row(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1")]
    run(sync.run_once())
    fake.events = [event("E1", "2026-12-20T04:15:00Z", status="canceled", updated="2")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", status="canceled", cancellation={
        "canceled_by": "Asha", "canceler_type": "invitee", "reason": "Got an offer already"})]
    assert run(sync.run_once()) == 1
    assert len(db.tabs["meetings"]) == 1
    row = rows(db)["I1"]
    assert row["Status"] == "cancelled"
    assert row["Cancelled by"] == "Asha (invitee)"
    assert row["Reason"] == "Got an offer already"


def test_cancel_without_reason_and_by_host(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z", status="canceled")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", status="canceled", cancellation={
        "canceled_by": "Himanshu Jain", "canceler_type": "host", "reason": ""})]
    run(sync.run_once())
    row = rows(db)["I1"]
    assert row["Cancelled by"] == "Himanshu Jain (host)"
    assert row["Reason"] == "No reason given"


def test_reschedule_marks_old_row_and_adds_new_one(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1")]
    run(sync.run_once())
    fake.events = [
        event("E1", "2026-12-20T04:15:00Z", status="canceled", updated="2"),
        event("E2", "2026-12-22T15:30:00Z"),
    ]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", status="canceled", rescheduled=True, cancellation={
        "canceled_by": "Asha", "canceler_type": "invitee", "reason": "Clash with an interview"})]
    fake.invitees[f"{API}/E2"] = [invitee("E2", "I2", old_invitee=f"{API}/E1/invitees/I1")]
    assert run(sync.run_once()) == 2
    got = rows(db)
    assert got["I1"]["Status"] == "rescheduled"
    assert got["I1"]["Reason"] == "Clash with an interview"
    assert got["I2"]["Reason"] == "Rescheduled: Clash with an interview"
    assert got["I2"]["Cancelled by"] == "Asha (invitee)"
    assert got["I2"]["Status"] == "scheduled"
    assert got["I2"]["Meeting time (IST)"] == "22 Dec 2026, 9:00 PM"
    assert got["I2"]["Booked via"] == "Rescheduled"


def test_unchanged_meetings_cost_no_extra_calls_or_writes(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1")]
    run(sync.run_once())
    calls = fake.invitee_calls
    assert run(sync.run_once()) == 0
    assert fake.invitee_calls == calls  # the meeting's updated_at didn't change, so its invitees aren't re-read


def test_ignores_other_event_types(fake, sync, db):
    fake.events = [event("E9", "2026-12-20T04:15:00Z", event_type=OTHER_ET)]
    fake.invitees[f"{API}/E9"] = [invitee("E9", "I9")]
    assert run(sync.run_once()) == 0
    assert db.tabs["meetings"] == []


def test_sheet_failure_is_retried_next_run(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1")]
    db.fail = True
    assert run(sync.run_once()) == 0
    db.fail = False
    assert run(sync.run_once()) == 1
    assert rows(db)["I1"]["Status"] == "scheduled"


def test_change_frees_the_slot_on_the_site(fake, sync, db):
    sync.slots._slots["m:2026-12"] = (0.0, {"cached": True})
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1")]
    run(sync.run_once())
    assert sync.slots._slots == {}


def test_run_forever_survives_errors_and_backs_off_on_rate_limit(fake, sync, monkeypatch):
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)
        if len(waits) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("src.meeting_sync.asyncio.sleep", fake_sleep)
    resp = httpx.Response(429, request=httpx.Request("GET", API))
    fake.error = httpx.HTTPStatusError("limit", request=resp.request, response=resp)
    with pytest.raises(asyncio.CancelledError):
        run(sync.run_forever(60))
    assert waits == [300, 300]


def test_booked_via_labels():
    assert cal.booked_via({"tracking": {"utm_source": "website"}}) == "Website"
    assert cal.booked_via({"old_invitee": "x", "tracking": {"utm_source": "website"}}) == "Rescheduled"
    assert cal.booked_via({}) == "Calendly link"


def test_sync_does_not_start_without_calendly(client):
    # conftest leaves the Calendly token empty, so the app starts without a sync task and still serves requests
    assert client.get("/api/health").json() == {"status": "ok"}


FORM = "2b6b97b7-d809-4c12-b8b2-37478b82fd6f"


def test_form_id_from_website_booking(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", tracking={"utm_source": "website", "utm_content": FORM.upper()})]
    run(sync.run_once())
    assert rows(db)["I1"]["Form ID"] == FORM


def test_form_id_ignores_junk(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", tracking={"utm_content": "=HYPERLINK(1)"})]
    run(sync.run_once())
    assert rows(db)["I1"]["Form ID"] == ""


def test_reschedule_keeps_form_id(fake, sync, db):
    fake.events = [event("E1", "2026-12-20T04:15:00Z", status="canceled"), event("E2", "2026-12-22T15:30:00Z")]
    fake.invitees[f"{API}/E1"] = [invitee("E1", "I1", status="canceled", rescheduled=True, tracking={"utm_content": FORM})]
    fake.invitees[f"{API}/E2"] = [invitee("E2", "I2", old_invitee=f"{API}/E1/invitees/I1")]
    run(sync.run_once())
    got = rows(db)
    assert got["I1"]["Form ID"] == FORM and got["I2"]["Form ID"] == FORM
