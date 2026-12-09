"""Booking: slot grid (taken slots greyed out), month view, booking via Calendly API, confirm, config, sheet client."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.booking import SlotService, book_slot, confirm_booking
from src.security import HttpError

ET = "https://api.calendly.com/event_types/ET1"
OTHER_ET = "https://api.calendly.com/event_types/OTHER"
INV = "https://api.calendly.com/scheduled_events/EVENT0001/invitees/INVITEE001"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeCalendly:
    """Host works every day 00:00-24:00 UTC in 30-min slots; Calendly offers all but `booked`."""

    def __init__(self):
        self.calls = 0
        self.booked: set[str] = set()
        self.event_type = ET

    async def current_user(self):
        return {"uri": "https://api.calendly.com/users/U1", "timezone": "UTC", "name": "Host Person"}

    async def event_types(self, user):
        return [
            {"uri": OTHER_ET, "scheduling_url": "https://calendly.com/host/other", "active": True, "duration": 60},
            {"uri": ET, "scheduling_url": "https://calendly.com/host/30min", "active": True, "duration": 30,
             "name": "30 Minute Meeting", "locations": [{"kind": "google_conference"}]},
        ]

    async def availability_schedules(self, user):
        day = {"intervals": [{"from": "00:00", "to": "24:00"}]}
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        return [{"default": True, "timezone": "UTC", "rules": [{"type": "wday", "wday": d, **day} for d in days]}]

    async def available_times(self, et, start, end):
        self.calls += 1
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
        t = s.replace(minute=30 if s.minute > 0 else 0, second=0, microsecond=0)
        if t < s:
            t += timedelta(minutes=30)
        out = []
        while t < e:
            if iso(t) not in self.booked:
                out.append({"start_time": iso(t), "status": "available", "scheduling_url": f"https://calendly.com/host/30min/{iso(t)}"})
            t += timedelta(minutes=30)
        return out

    async def get_resource(self, uri):
        if uri == INV:
            return {"uri": INV, "event": "https://api.calendly.com/scheduled_events/EVENT0001", "name": "Asha",
                    "email": "asha@example.com", "status": "active", "rescheduled": False}
        return {"uri": uri, "event_type": self.event_type, "status": "active",
                "start_time": "2026-12-10T10:00:00.000000Z", "end_time": "2026-12-10T10:30:00.000000Z",
                "location": {"join_url": "https://meet.google.com/x"}}


@pytest.fixture
def svc():
    return SlotService(FakeCalendly(), "https://calendly.com/host/30min/")


async def test_booked_slot_is_shown_as_unavailable(svc):
    now = datetime.now(timezone.utc)
    booked = (now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    svc.client.booked = {iso(booked)}
    week = await svc.month(booked.strftime("%Y-%m"))
    slots = {s["start_time"]: s for d in week["days"] for s in d["slots"]}
    assert slots[iso(booked)]["available"] is False
    assert slots[iso(booked)]["scheduling_url"] is None
    nxt = iso(booked + timedelta(minutes=30))
    assert slots[nxt]["available"] is True and slots[nxt]["scheduling_url"].endswith(nxt)
    assert week["duration"] == 30 and week["event_name"] == "30 Minute Meeting"
    assert all(s["start_time"] > iso(now) for s in slots.values())  # no past slots
    assert "email" not in str(week) and "name\": \"Asha" not in str(week)  # no invitee data


async def test_slots_are_cached(svc):
    ym = datetime.now(timezone.utc).strftime("%Y-%m")
    await svc.month(ym)
    calls = svc.client.calls
    await svc.month(ym)
    assert svc.client.calls == calls
    svc.invalidate(); await svc.month(ym)
    assert svc.client.calls == calls * 2


async def test_wrong_calendly_url_is_a_config_error():
    with pytest.raises(HttpError) as e:
        await SlotService(FakeCalendly(), "https://calendly.com/someone-else/30min").month(datetime.now(timezone.utc).strftime("%Y-%m"))
    assert e.value.status == 503


async def test_confirm_booking_records_meeting(svc, db):
    r = await confirm_booking(db, svc, INV)
    assert r["status"] == "scheduled"
    [m] = db.tabs["meetings"]
    assert m["Calendly invitee"] == INV and m["Email"] == "asha@example.com" and m["Booked via"] == "Calendly link"
    await confirm_booking(db, svc, INV)  # idempotent
    assert len(db.tabs["meetings"]) == 1


async def test_confirm_rejects_other_event_types_and_bad_uris(svc, db):
    svc.client.event_type = OTHER_ET
    with pytest.raises(HttpError):
        await confirm_booking(db, svc, INV)
    for bad in ("https://evil.com/scheduled_events/EVENT0001/invitees/INVITEE001",
                "https://api.calendly.com/users/me", ""):
        with pytest.raises(HttpError):
            await confirm_booking(db, svc, bad)
    assert db.tabs["meetings"] == []


def test_slots_endpoint_503_without_calendly(client):
    assert client.get("/api/slots/month?month=2026-12").status_code == 503


async def test_month_view_marks_booked_and_spans_chunks(svc):
    now = datetime.now(timezone.utc)
    ym = now.strftime("%Y-%m")
    booked = (now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    svc.client.booked = {iso(booked)}
    m = await svc.month(ym)
    assert m["host_name"] == "Host Person" and m["month"] == ym and m["has_prev"] is False
    slots = {s["start_time"]: s for d in m["days"] for s in d["slots"]}
    if booked.strftime("%Y-%m") == ym:
        assert slots[iso(booked)]["available"] is False
    assert all(d["date"].startswith(ym) for d in m["days"])
    assert all(s["start_time"] > iso(now) for s in slots.values())


async def test_month_bounds(svc):
    with pytest.raises(HttpError):
        await svc.month("2026-13")
    far = await svc.month("2099-01")
    assert far["days"] == [] and far["has_next"] is False
    past = await svc.month("2000-01")
    assert past["days"] == []


# ---------- Booking through Calendly's Scheduling API (our own form, no CAPTCHA), with fallback

FUTURE = iso((datetime.now(timezone.utc) + timedelta(days=2)).replace(hour=6, minute=0, second=0, microsecond=0))


class BookingCalendly(FakeCalendly):
    def __init__(self, status=201):
        super().__init__()
        self.status = status
        self.sent = None

    async def create_invitee(self, body):
        self.sent = body
        if self.status == 201:
            return httpx.Response(201, json={"resource": {
                "uri": "https://api.calendly.com/scheduled_events/EVENT0001/invitees/NEWINVITEE1",
                "event": "https://api.calendly.com/scheduled_events/EVENT0001",
                "name": body["invitee"]["name"], "email": body["invitee"]["email"], "status": "active"}})
        return httpx.Response(self.status, json={"title": "err"})


@pytest.fixture
def bsvc():
    return SlotService(BookingCalendly(), "https://calendly.com/host/30min")


async def test_books_via_api_with_location_and_notes(bsvc, db):
    svc = bsvc
    r = await book_slot(db, svc, start_time=FUTURE, name="Asha", email="asha@example.com",
                        timezone_name="Asia/Kolkata", notes="Interested in PM roles")
    assert r == {"ok": True, "start_time": FUTURE}
    sent = svc.client.sent
    assert sent["event_type"] == ET and sent["start_time"] == FUTURE
    assert sent["invitee"] == {"name": "Asha", "email": "asha@example.com", "timezone": "Asia/Kolkata"}
    assert sent["location"] == {"kind": "google_conference"}
    assert "questions_and_answers" not in sent  # FakeCalendly event type has no custom question
    [m] = db.tabs["meetings"]
    assert m["Status"] == "scheduled" and m["Booked via"] == "Website" and m["Name"] == "Asha"


async def test_free_plan_limit_falls_back_to_calendly_form(db):
    svc = SlotService(BookingCalendly(status=429), "https://calendly.com/host/30min")
    r = await book_slot(db, svc, start_time=FUTURE, name="A", email="a@example.com", timezone_name="UTC", notes=None)
    assert r["ok"] is False and r["reason"] == "limit"
    assert r["fallback_url"] == f"https://calendly.com/host/30min/{FUTURE}"
    assert db.tabs["meetings"] == []


async def test_taken_slot_is_a_friendly_conflict(db):
    svc = SlotService(BookingCalendly(status=404), "https://calendly.com/host/30min")
    with pytest.raises(HttpError) as e:
        await book_slot(db, svc, start_time=FUTURE, name="A", email="a@example.com", timezone_name="UTC", notes=None)
    assert e.value.status == 409 and "taken" in e.value.message


async def test_past_slot_rejected(bsvc, db):
    svc = bsvc
    past = iso(datetime.now(timezone.utc) - timedelta(hours=1))
    with pytest.raises(HttpError) as e:
        await book_slot(db, svc, start_time=past, name="A", email="a@example.com", timezone_name="UTC", notes=None)
    assert e.value.status == 409


async def test_required_custom_question_uses_calendly_form(db):
    cal = BookingCalendly()
    orig = cal.event_types

    async def with_required(user):
        types = await orig(user)
        types[1]["custom_questions"] = [{"name": "Company?", "type": "string", "required": True, "enabled": True, "position": 0}]
        return types

    cal.event_types = with_required
    svc = SlotService(cal, "https://calendly.com/host/30min")
    r = await book_slot(db, svc, start_time=FUTURE, name="A", email="a@example.com", timezone_name="UTC", notes=None)
    assert r["ok"] is False and r["reason"] == "unsupported" and cal.sent is None


async def test_notes_sent_as_answer_to_optional_question(db):
    cal = BookingCalendly()
    orig = cal.event_types

    async def with_q(user):
        types = await orig(user)
        types[1]["custom_questions"] = [{"name": "Anything to prepare?", "type": "text", "required": False, "enabled": True, "position": 0}]
        return types

    cal.event_types = with_q
    svc = SlotService(cal, "https://calendly.com/host/30min")
    await book_slot(db, svc, start_time=FUTURE, name="A", email="a@example.com", timezone_name="UTC", notes="Hi")
    assert cal.sent["questions_and_answers"] == [{"question": "Anything to prepare?", "answer": "Hi", "position": 0}]


def test_book_endpoint_validates_input(client):
    client.app.state.slots = SlotService(BookingCalendly(), "https://calendly.com/host/30min")
    r = client.post("/api/meetings/book", json={"start_time": "nope", "name": "", "email": "bad", "timezone": "Mars/Base"})
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"start_time", "name", "email", "timezone"}
    r = client.post("/api/meetings/book", json={"start_time": FUTURE, "name": "A", "email": "a@example.com",
                                                "timezone": "UTC", "website": "spam"})
    assert r.status_code == 400
    r = client.post("/api/meetings/book", json={"start_time": FUTURE, "name": "Asha", "email": "asha@example.com", "timezone": "Asia/Kolkata"})
    assert r.status_code == 200 and r.json()["ok"] is True


# ---------- Config

def test_public_config_comes_from_env(client):
    r = client.get("/api/public-config").json()
    assert r["calendly_url"] == "https://calendly.com/test-host/30min"
    assert r["whatsapp_community_url"] == "https://chat.whatsapp.com/test"
    assert len(r["job_search_challenges"]) == 4 and r["candidate_roles"][0] == "Software Engineer"
    assert r["reviewer_areas"][0] == "Engineering" and r["experience_options"][-1] == "10+ years"


def test_switching_calendly_url_needs_only_config(monkeypatch, db):
    """Spec test 11: a different host URL flows through without code changes."""
    from fastapi.testclient import TestClient

    from src.config import get_settings
    from src.main import create_app

    monkeypatch.setenv("CALENDLY_URL", "https://calendly.com/friend/30min")
    get_settings.cache_clear()
    try:
        app = create_app()
        app.state.sheets = db
        with TestClient(app) as c:
            assert c.get("/api/public-config").json()["calendly_url"] == "https://calendly.com/friend/30min"
    finally:
        get_settings.cache_clear()


# ---------- Google Sheets client (the Apps Script call)

async def test_sheets_client_payload_and_redirect():
    import base64
    import json

    from src.sheets import RESUME, SheetsClient, SheetsError

    seen = {}

    def handler(request: httpx.Request):
        if request.method == "POST":  # Apps Script answers with a redirect to the result
            seen.update(json.loads(request.content))
            return httpx.Response(302, headers={"Location": "https://script.googleusercontent.com/echo?x=1"})
        return httpx.Response(200, json={"ok": True, "resume_url": "https://drive.google.com/file/d/1"})

    client = SheetsClient("https://script.google.com/macros/s/X/exec", "s3cret", transport=httpx.MockTransport(handler))
    row = {"Full name": "=HYPERLINK(\"x\")", "Phone": "+919876543210", "Challenges": ["A", "B"], "LinkedIn": None, "Resume": RESUME}
    r = await client.append("candidates", row, file=b"%PDF-1", filename="c.pdf")
    assert r["resume_url"].startswith("https://drive.google.com/")
    assert seen["secret"] == "s3cret" and seen["tab"] == "candidates"
    assert seen["headers"] == ["Full name", "Phone", "Challenges", "LinkedIn", "Resume"]
    # user text can't become a formula; lists are joined; the resume placeholder is passed through
    assert seen["values"] == ["'=HYPERLINK(\"x\")", "'+919876543210", "A, B", "", RESUME]
    assert base64.b64decode(seen["file"]["data"]) == b"%PDF-1" and seen["file"]["name"] == "c.pdf"
    assert seen["file"]["mime"] == "application/pdf"
    # the file's fingerprint lets the script reuse a resume already in Drive (same bytes -> same value)
    import hashlib
    assert seen["file"]["sha256"] == hashlib.sha256(b"%PDF-1").hexdigest()
    sent = []
    same = SheetsClient("https://x/exec", "s", transport=httpx.MockTransport(
        lambda req: sent.append(json.loads(req.content)["file"]["sha256"]) or httpx.Response(200, json={"ok": True, "resume_url": "https://drive.google.com/file/d/3"})))
    await same.upload(b"%PDF-same", "first-name.pdf", "application/pdf")
    await same.upload(b"%PDF-same", "renamed.pdf", "application/pdf")
    await same.upload(b"%PDF-other", "first-name.pdf", "application/pdf")
    assert sent[0] == sent[1] != sent[2]

    up = SheetsClient("https://x/exec", "s", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"ok": True, "resume_url": "https://drive.google.com/file/d/2"})))
    assert await up.upload(b"%PDF-1", "a.pdf", "application/pdf") == "https://drive.google.com/file/d/2"
    nolink = SheetsClient("https://x/exec", "s", transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})))
    with pytest.raises(SheetsError):
        await nolink.upload(b"%PDF-1", "a.pdf", "application/pdf")

    bad = SheetsClient("https://x/exec", "s", transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": False, "error": "unauthorized"})))
    with pytest.raises(SheetsError):
        await bad.append("reviewers", {"A": "1"})
    html = SheetsClient("https://x/exec", "s", transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>error</html>")))
    with pytest.raises(SheetsError):
        await html.append("reviewers", {"A": "1"})
