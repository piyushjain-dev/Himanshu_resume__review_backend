"""WhatsApp messages around a meeting, sent from our WhatsApp number (see whatsapp.py):

- a reminder about REMINDER_MINUTES before the meeting, sent by itself;
- a thank-you after it, sent when Himanshu clicks the meeting's "Send" link on the sheet dashboard. That also
  marks the meeting done, which takes its row off the dashboard.

The phone number comes from the form the person filled in (candidates or reviewers tab), matched to the meeting
the same way the dashboard does: by form ID, then email, then a name only one person has. Each message is noted on
the meetings row ("WhatsApp reminder" / "WhatsApp follow-up"), so nobody gets the same message twice.
"""

import asyncio
import logging
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import phonenumbers

from .sheets import SHEET_TZ, SheetsClient, SheetsError, sheet_time
from .whatsapp import NotOnWhatsApp, WhatsAppClient, WhatsAppError

log = logging.getLogger(__name__)

REMINDER_COL = "WhatsApp reminder"
FOLLOWUP_COL = "WhatsApp follow-up"
NOSHOW_COL = "Didn't join"  # Himanshu marked that the person never joined: off the dashboard and the pending-reviews list
DONE_COL = "Meeting done"  # Himanshu marked the call as held without sending the thank-you (e.g. they already reviewed)
KEY_COL = "Calendly invitee"
DAILY_LIMIT = 60  # never send more than this many automatic reminders in a day
EVENT_ID = re.compile(r"/events/([A-Za-z0-9-]{8,64})/")

REMINDER = """Hi {name} 👋

Your *FREE 1:1 call* with *Career Growth Community* starts at *{time}* today.

🔗 Join here: {link}

Please keep your resume handy and note down any questions you have, so we can make the most of the time.

See you soon! 🙂"""

FOLLOWUP = """Hi {name} 🙏

Thank you for joining your *FREE 1:1 call* with *Career Growth Community* today! We hope it gave you some clarity and next steps.

⭐ *Could you share a quick review?* It takes 1 minute and helps others find us:
{review_link}

🤝 Know someone who's job hunting? Share this with them, they can get a *FREE Resume Review* too:
https://community.autoplaced.ai/

💬 Join our *WhatsApp community* for daily job updates and referrals:
https://chat.whatsapp.com/GBLh1KgHAZ385QfjJqqzH6

All the best for your job search! 🚀"""


def _first_name(name: str) -> str:
    return (name or "").strip().split(" ")[0].strip().title() if (name or "").strip() else ""


REVIEW_PAGE = "https://community.autoplaced.ai/reviews/share"


def review_link(event_id: str) -> str:
    """The feedback form, tagged with the meeting so the sheet knows whose review it is (see reviews.MEETING_ID)."""
    return f"{REVIEW_PAGE}?m={event_id}"


def _fill(template: str, name: str, **kw: str) -> str:
    text = template.format(name=_first_name(name), **kw)
    return text.replace("Hi  ", "Hi ")  # no name: "Hi 👋"


def meeting_time(text: str) -> datetime | None:
    """The meeting time as the sheet shows it ('18 Dec 2026, 9:45 AM', India time)."""
    for fmt in ("%d %b %Y, %I:%M %p", "%d %B %Y, %I:%M %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M"):
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=SHEET_TZ)
        except ValueError:
            continue
    return None


def whatsapp_number(raw: str) -> str:
    """Digits with country code (919876543210), or '' when it isn't a valid number. No code = an Indian number."""
    try:
        number = phonenumbers.parse((raw or "").strip(), "IN")
    except phonenumbers.NumberParseException:
        return ""
    if not phonenumbers.is_valid_number(number):
        return ""
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164).lstrip("+")


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def phone_for(meeting: dict, candidates: list[dict], reviewers: list[dict]) -> str:
    """The WhatsApp number of whoever booked `meeting`, from their form; '' when we can't tell for sure."""
    forms = [(r, r.get("Phone", "")) for r in candidates] + [(r, r.get("WhatsApp", "")) for r in reviewers]
    form_id, email, name = _norm(meeting.get("Form ID", "")), _norm(meeting.get("Email", "")), _norm(meeting.get("Name", ""))
    for key, value in (("ID", form_id), ("Email", email)):
        if value:
            for row, phone in reversed(forms):  # the latest form wins
                if _norm(row.get(key, "")) == value and whatsapp_number(phone):
                    return whatsapp_number(phone)
    if name:
        same = {whatsapp_number(p) for r, p in forms if _norm(r.get("Full name", "")) == name and whatsapp_number(p)}
        if len(same) == 1:  # a name only one person has: never guess between two people
            return same.pop()
    return ""


@dataclass
class FollowUpResult:
    ok: bool
    title: str
    detail: str


class MeetingMessenger:
    def __init__(self, db: SheetsClient, wa: WhatsAppClient, reminder_minutes: int = 30, send_gap: tuple[float, float] = (3, 9)):
        self.db = db
        self.wa = wa
        self.reminder_minutes = reminder_minutes
        self.send_gap = send_gap  # seconds between automatic messages, so they don't go out in a burst
        self._done: set[str] = set()  # invitees reminded by this run (in case noting it on the sheet failed)
        self._sent_today: tuple[str, int] = ("", 0)

    async def _forms(self) -> tuple[list[dict], list[dict], list[dict]]:
        meetings, candidates, reviewers = await asyncio.gather(
            self.db.read("meetings"), self.db.read("candidates"), self.db.read("reviewers"))
        return meetings, candidates, reviewers

    async def send_reminders(self, now: datetime | None = None) -> int:
        """Remind everyone whose meeting starts within the next REMINDER_MINUTES. Returns how many were sent."""
        now = now or datetime.now(SHEET_TZ)
        meetings, candidates, reviewers = await self._forms()
        due = []
        for m in meetings:
            key, when = m.get(KEY_COL, ""), meeting_time(m.get("Meeting time (IST)", ""))
            if (not key or key in self._done or (m.get(REMINDER_COL) or "").strip() or when is None
                    or (m.get("Status") or "").strip().lower() != "scheduled"):
                continue
            if now < when <= now + timedelta(minutes=self.reminder_minutes):
                due.append((when, m))
        sent = 0
        for when, m in sorted(due, key=lambda d: d[0]):
            if not self._under_limit(now):
                log.warning("WhatsApp reminders: daily limit of %d reached", DAILY_LIMIT)
                break
            key = m[KEY_COL]
            phone = phone_for(m, candidates, reviewers)
            if not phone:
                await self._note(key, REMINDER_COL, "No WhatsApp number")
                self._done.add(key)
                continue
            text = _fill(REMINDER, m.get("Name", ""), time=when.strftime("%I:%M %p").lstrip("0"), link=m.get("Meet link", ""))
            try:
                if sent:
                    await asyncio.sleep(random.uniform(*self.send_gap))
                await self.wa.send_text(phone, text)
            except NotOnWhatsApp:
                await self._note(key, REMINDER_COL, "Number not on WhatsApp")
                self._done.add(key)
                continue
            except WhatsAppError as exc:
                log.warning("WhatsApp reminder for %s not sent, will retry: %s", key[-12:], exc)
                break  # the gateway is down: try the rest on the next run
            self._done.add(key)
            self._count(now)
            sent += 1
            await self._note(key, REMINDER_COL, "Sent " + sheet_time())
        return sent

    @staticmethod
    def _meeting(meetings: list[dict], event_id: str) -> dict | None:
        m = next((r for r in meetings if f"/events/{event_id}/" in (r.get("Meet link") or "")
                  and (r.get("Status") or "").strip().lower() != "rescheduled"), None)
        return m if m and m.get(KEY_COL) else None

    async def _mark_only(self, event_id: str, col: str, what: str, title: str, detail: str) -> FollowUpResult:
        """Write "Yes, <time>" in one column of the meeting's row. Never sends a message."""
        m = self._meeting(await self.db.read("meetings"), event_id)
        if m is None:
            return FollowUpResult(False, "Meeting not found", "This meeting isn't in the sheet any more.")
        who = m.get("Name") or "This person"
        if (m.get(col) or "").strip():
            return FollowUpResult(True, "Already marked", f"{who} is already marked as {what}.")
        try:
            await self.db.mark("meetings", KEY_COL, m[KEY_COL], {col: "Yes, " + sheet_time()})
        except SheetsError:
            log.exception("Could not mark meeting %s as %s", m[KEY_COL][-12:], what)
            return FollowUpResult(False, "Not saved", "The sheet couldn't be updated. Try the link again in a minute.")
        return FollowUpResult(True, title, f"{who} {detail} No message was sent.")

    async def mark_no_show(self, event_id: str) -> FollowUpResult:
        """Himanshu clicked "Didn't join": the person never joined, so no thank-you and no review is chased."""
        return await self._mark_only(event_id, NOSHOW_COL, "didn't join", "Marked: didn't join",
                                     "is off the dashboard and won't show on Pending reviews.")

    async def mark_done(self, event_id: str) -> FollowUpResult:
        """Himanshu clicked "Meeting done": the call happened, but no thank-you should go (e.g. they already reviewed)."""
        return await self._mark_only(event_id, DONE_COL, "meeting done", "Marked: meeting done",
                                     "is off the dashboard. The meeting counts as held.")

    async def send_followup(self, event_id: str) -> FollowUpResult:
        """Himanshu clicked "Send" for this meeting: send the thank-you and mark the meeting done."""
        meetings, candidates, reviewers = await self._forms()
        m = self._meeting(meetings, event_id)
        if m is None:
            return FollowUpResult(False, "Meeting not found", "This meeting isn't in the sheet any more.")
        who = m.get("Name") or "them"
        if (m.get(FOLLOWUP_COL) or "").strip().lower().startswith("sent"):
            return FollowUpResult(True, "Already sent", f"The thank-you message already went to {who}.")
        phone = phone_for(m, candidates, reviewers)
        if not phone:
            await self._note(m[KEY_COL], FOLLOWUP_COL, "Done, no WhatsApp number")
            return FollowUpResult(True, "Marked done", f"No WhatsApp number for {who}, so no message was sent. "
                                                       "The meeting is off the dashboard.")
        try:
            await self.wa.send_text(phone, _fill(FOLLOWUP, m.get("Name", ""), review_link=review_link(event_id)))
        except NotOnWhatsApp:
            await self._note(m[KEY_COL], FOLLOWUP_COL, "Done, number not on WhatsApp")
            return FollowUpResult(True, "Marked done", f"{who}'s number isn't on WhatsApp, so no message was sent.")
        except WhatsAppError as exc:
            log.warning("WhatsApp follow-up for %s not sent: %s", m[KEY_COL][-12:], exc)
            return FollowUpResult(False, "Not sent", "WhatsApp isn't connected right now. Nothing changed: "
                                                     "try the Send link again in a few minutes.")
        await self._note(m[KEY_COL], FOLLOWUP_COL, "Sent " + sheet_time())
        return FollowUpResult(True, "Message sent ✅", f"The thank-you message went to {who} on WhatsApp. "
                                                     "The meeting is off the dashboard.")

    async def _note(self, key: str, column: str, text: str) -> None:
        try:
            await self.db.mark("meetings", KEY_COL, key, {column: text})
        except SheetsError:
            log.exception("Could not note '%s' on meeting %s", text, key[-12:])

    def _under_limit(self, now: datetime) -> bool:
        day, n = self._sent_today
        return day != now.date().isoformat() or n < DAILY_LIMIT

    def _count(self, now: datetime) -> None:
        day, n = self._sent_today
        today = now.date().isoformat()
        self._sent_today = (today, n + 1 if day == today else 1)

    async def run_forever(self, every_seconds: int) -> None:
        while True:
            try:
                n = await self.send_reminders()
                if n:
                    log.info("WhatsApp reminders sent: %d", n)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep reminding whatever one run hit
                log.exception("WhatsApp reminder run failed")
            await asyncio.sleep(every_seconds)
