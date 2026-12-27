"""WhatsApp reminders and follow-ups around meetings. Never talks to a real WhatsApp gateway."""

import asyncio
from datetime import datetime, timedelta

import pytest

from src.meeting_messages import FOLLOWUP_COL, DONE_COL, NOSHOW_COL, REMINDER_COL, MeetingMessenger, meeting_time, phone_for, whatsapp_number
from src.sheets import SHEET_TZ
from src.whatsapp import NotOnWhatsApp, WhatsAppError

NOW = datetime(2026, 12, 24, 20, 0, tzinfo=SHEET_TZ)


class FakeWhatsApp:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.fail: Exception | None = None

    async def send_text(self, phone, text):
        if self.fail:
            raise self.fail
        self.sent.append((phone, text))
        return "MSG1"


def meeting(name="Aditya Kalel", at=NOW + timedelta(minutes=20), status="scheduled", email="aditya@example.com",
            form_id="", key="inv-1", event="ev-11111111"):
    return {"Booked at": "", "Meeting time (IST)": at.strftime("%d %b %Y, %I:%M %p").replace(", 0", ", "),
            "Name": name, "Email": email, "Status": status,
            "Meet link": f"https://calendly.com/events/{event}/google_meet", "Calendly invitee": key, "Form ID": form_id}


@pytest.fixture
def wa():
    return FakeWhatsApp()


@pytest.fixture
def messenger(db, wa):
    return MeetingMessenger(db, wa, 30, send_gap=(0, 0))


def run(coro):
    return asyncio.run(coro)


def test_number_formats():
    assert whatsapp_number("+91 98765 43210") == "919876543210"
    assert whatsapp_number("9876543210") == "919876543210"
    assert whatsapp_number("+1 202 555 0123") == "12025550123"
    assert whatsapp_number("12345") == ""
    assert meeting_time("18 Dec 2026, 9:45 AM") == datetime(2026, 12, 18, 9, 45, tzinfo=SHEET_TZ)
    assert meeting_time("not a time") is None


def test_phone_matching_order():
    cands = [{"ID": "f1", "Email": "old@x.com", "Full name": "Ravi", "Phone": "+91 90000 00001"},
             {"ID": "f2", "Email": "a@x.com", "Full name": "Asha", "Phone": "+91 90000 00002"}]
    revs = [{"ID": "r1", "Email": "rev@x.com", "Full name": "Asha", "WhatsApp": "+91 90000 00003"}]
    assert phone_for({"Form ID": "f1", "Email": "a@x.com"}, cands, revs) == "919000000001"  # form ID first
    assert phone_for({"Email": "REV@x.com "}, cands, revs) == "919000000003"  # then email (any case)
    assert phone_for({"Name": "Ravi"}, cands, revs) == "919000000001"  # a name only one person has
    assert phone_for({"Name": "Asha"}, cands, revs) == ""  # two people called Asha: never guess
    assert phone_for({"Name": "Nobody"}, cands, revs) == ""


def test_reminder_sent_once_in_window(db, wa, messenger):
    db.tabs["candidates"] = [{"ID": "", "Email": "aditya@example.com", "Full name": "Aditya Kalel", "Phone": "9876543210"}]
    db.tabs["meetings"] = [meeting(), meeting(key="inv-2", at=NOW + timedelta(minutes=50)),
                           meeting(key="inv-3", status="cancelled"), meeting(key="inv-4", at=NOW - timedelta(minutes=5))]
    assert run(messenger.send_reminders(NOW)) == 1
    phone, text = wa.sent[0]
    assert phone == "919876543210"
    assert text.startswith("Hi Aditya 👋") and "starts at *8:20 PM* today." in text
    assert "https://calendly.com/events/ev-11111111/google_meet" in text
    assert db.tabs["meetings"][0][REMINDER_COL].startswith("Sent ")
    assert run(messenger.send_reminders(NOW + timedelta(minutes=1))) == 0  # never twice
    assert len(wa.sent) == 1


def test_reminder_without_number_is_noted(db, wa, messenger):
    db.tabs["meetings"] = [meeting(email="nobody@example.com", name="Zed")]
    assert run(messenger.send_reminders(NOW)) == 0
    assert db.tabs["meetings"][0][REMINDER_COL] == "No WhatsApp number"
    assert wa.sent == []


def test_reminder_retried_when_gateway_down(db, wa, messenger):
    db.tabs["candidates"] = [{"Email": "aditya@example.com", "Phone": "9876543210"}]
    db.tabs["meetings"] = [meeting()]
    wa.fail = WhatsAppError("down")
    assert run(messenger.send_reminders(NOW)) == 0
    assert REMINDER_COL not in db.tabs["meetings"][0]
    wa.fail = None
    assert run(messenger.send_reminders(NOW + timedelta(minutes=1))) == 1


def test_followup_link(client, db, monkeypatch):
    from src.config import get_settings

    wa = FakeWhatsApp()
    client.app.state.messenger = MeetingMessenger(db, wa, 30, send_gap=(0, 0))
    monkeypatch.setattr(get_settings(), "whatsapp_followup_key", "k-123")
    db.tabs["reviewers"] = [{"ID": "", "Email": "aditya@example.com", "Full name": "Aditya", "WhatsApp": "+91 98765 43210"}]
    db.tabs["meetings"] = [meeting(event="ev-11111111", at=NOW - timedelta(hours=1))]

    assert client.get("/api/whatsapp/followup?m=ev-11111111&k=wrong").status_code == 403
    assert client.get("/api/whatsapp/followup?m=../x&k=k-123").status_code == 400
    r = client.get("/api/whatsapp/followup?m=ev-11111111&k=k-123")
    assert r.status_code == 200 and "Message sent" in r.text
    assert wa.sent[0][0] == "919876543210" and "review" in wa.sent[0][1]
    assert "https://community.autoplaced.ai/reviews/share?m=ev-11111111\n" in wa.sent[0][1]  # tags the review
    assert db.tabs["meetings"][0][FOLLOWUP_COL].startswith("Sent ")
    r = client.get("/api/whatsapp/followup?m=ev-11111111&k=k-123")
    assert "Already sent" in r.text and len(wa.sent) == 1
    assert "not found" in client.get("/api/whatsapp/followup?m=ev-99999999&k=k-123").text


def test_no_show_link_marks_the_meeting_and_sends_nothing(client, db, monkeypatch):
    from src.config import get_settings

    wa = FakeWhatsApp()
    client.app.state.messenger = MeetingMessenger(db, wa, 30, send_gap=(0, 0))
    monkeypatch.setattr(get_settings(), "whatsapp_followup_key", "k-123")
    db.tabs["meetings"] = [meeting(event="ev-22222222", at=NOW - timedelta(hours=1))]

    assert client.get("/api/whatsapp/noshow?m=ev-22222222&k=wrong").status_code == 403
    assert client.get("/api/whatsapp/noshow?m=../x&k=k-123").status_code == 400
    r = client.get("/api/whatsapp/noshow?m=ev-22222222&k=k-123")
    assert r.status_code == 200 and "Marked: didn&#x27;t join" in r.text or "Marked: didn't join" in r.text
    assert db.tabs["meetings"][0][NOSHOW_COL].startswith("Yes, ") and wa.sent == []
    assert "Already marked" in client.get("/api/whatsapp/noshow?m=ev-22222222&k=k-123").text
    assert "not found" in client.get("/api/whatsapp/noshow?m=ev-99999999&k=k-123").text



def test_meeting_done_link_marks_the_meeting_and_sends_nothing(client, db, monkeypatch):
    from src.config import get_settings

    wa = FakeWhatsApp()
    client.app.state.messenger = MeetingMessenger(db, wa, 30, send_gap=(0, 0))
    monkeypatch.setattr(get_settings(), "whatsapp_followup_key", "k-123")
    db.tabs["meetings"] = [meeting(event="ev-33333333", at=NOW - timedelta(hours=1))]

    assert client.get("/api/whatsapp/done?m=ev-33333333&k=wrong").status_code == 403
    r = client.get("/api/whatsapp/done?m=ev-33333333&k=k-123")
    assert r.status_code == 200 and "Marked: meeting done" in r.text
    assert db.tabs["meetings"][0][DONE_COL].startswith("Yes, ") and wa.sent == []
    assert "Already marked" in client.get("/api/whatsapp/done?m=ev-33333333&k=k-123").text
    assert "not found" in client.get("/api/whatsapp/done?m=ev-99999999&k=k-123").text

def test_followup_not_on_whatsapp_marks_done(db, wa, messenger):
    db.tabs["candidates"] = [{"Email": "aditya@example.com", "Phone": "9876543210"}]
    db.tabs["meetings"] = [meeting()]
    wa.fail = NotOnWhatsApp("no")
    res = run(messenger.send_followup("ev-11111111"))
    assert res.ok and db.tabs["meetings"][0][FOLLOWUP_COL] == "Done, number not on WhatsApp"


def test_whatsapp_client_talks_to_gateway():
    import httpx

    from src.whatsapp import WhatsAppClient

    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers.get("authorization", "")
        seen["device"] = request.headers.get("x-device-id", "")
        body = request.read().decode()
        if "911111111111" in body:
            return httpx.Response(400, json={"code": "INVALID_JID", "message": "not on whatsapp"})
        seen["body"] = body
        return httpx.Response(200, json={"code": "SUCCESS", "results": {"message_id": "3EB0X"}})

    async def go():
        c = WhatsAppClient("http://gw", "u:p", "dev1", transport=httpx.MockTransport(handler))
        assert await c.send_text("919876543210", "hi") == "3EB0X"
        with pytest.raises(NotOnWhatsApp):
            await c.send_text("911111111111", "hi")
        await c.aclose()

    run(go())
    assert seen["auth"].startswith("Basic ") and seen["device"] == "dev1"
    assert '"phone":"919876543210@s.whatsapp.net"' in seen["body"].replace(" ", "")
