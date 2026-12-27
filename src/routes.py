"""Public endpoints: health, public config, the submission forms, booking, and community reviews."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Request, UploadFile
import hmac
from html import escape

from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from . import booking, reviews, submissions, validation
from .meeting_messages import EVENT_ID
from .config import CANDIDATE_ROLES, EXPERIENCE_OPTIONS, JOB_SEARCH_CHALLENGES, REVIEWER_AREAS, Settings, get_settings
from .security import HttpError, ValidationFailed, client_ip, limiter, submission_rate_limit
from .sheets import SheetsClient

router = APIRouter(prefix="/api")


def get_sheets(request: Request) -> SheetsClient:
    return request.app.state.sheets


def get_slot_service(request: Request) -> booking.SlotService:
    service = getattr(request.app.state, "slots", None)
    if service is None:
        raise HttpError(503, "Booking is not available right now.")
    return service


def _page(title: str, detail: str, status: int = 200) -> HTMLResponse:
    """A small page for whoever clicked a dashboard link."""
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title><body style='font-family:system-ui,sans-serif;max-width:480px;margin:15vh auto;"
        f"padding:0 20px;text-align:center'><h1 style='font-size:26px'>{escape(title)}</h1>"
        f"<p style='font-size:17px;line-height:1.5;color:#444'>{escape(detail)}</p>"
        "<p style='color:#888'>You can close this tab.</p></body>",
        status_code=status,
    )


@router.get("/whatsapp/followup", include_in_schema=False)
async def whatsapp_followup(request: Request, m: str = Query("", max_length=64), k: str = Query("", max_length=128),
                            settings: Settings = Depends(get_settings)) -> HTMLResponse:
    """The "Send" link on the sheet dashboard: thank the person on WhatsApp and take the meeting off the dashboard."""
    messenger = getattr(request.app.state, "messenger", None)
    key = settings.whatsapp_followup_key
    if not key or not hmac.compare_digest(k.encode(), key.encode()):
        return _page("Link not valid", "This link isn't valid. Use the Send link on the sheet dashboard.", 403)
    if messenger is None:
        return _page("WhatsApp is off", "WhatsApp messages aren't set up on the server.", 503)
    if not EVENT_ID.fullmatch(f"/events/{m}/"):
        return _page("Link not valid", "This link doesn't point to a meeting.", 400)
    result = await messenger.send_followup(m)
    return _page(result.title, result.detail, 200 if result.ok else 503)


async def _mark_link(request: Request, m: str, k: str, settings: Settings, label: str, action: str) -> HTMLResponse:
    """A dashboard link that only marks the meeting (never sends anything). Same key as the Send link."""
    messenger = getattr(request.app.state, "messenger", None)
    key = settings.whatsapp_followup_key
    if not key or not hmac.compare_digest(k.encode(), key.encode()):
        return _page("Link not valid", f"This link isn't valid. Use the {label} link on the sheet dashboard.", 403)
    if messenger is None:
        return _page("Not set up", "Meeting links aren't set up on the server.", 503)
    if not EVENT_ID.fullmatch(f"/events/{m}/"):
        return _page("Link not valid", "This link doesn't point to a meeting.", 400)
    result = await getattr(messenger, action)(m)
    return _page(result.title, result.detail, 200 if result.ok else 503)


@router.get("/whatsapp/noshow", include_in_schema=False)
async def whatsapp_no_show(request: Request, m: str = Query("", max_length=64), k: str = Query("", max_length=128),
                           settings: Settings = Depends(get_settings)) -> HTMLResponse:
    """The "Didn't join" link on the sheet dashboard: the person never joined."""
    return await _mark_link(request, m, k, settings, "Didn't join", "mark_no_show")


@router.get("/whatsapp/done", include_in_schema=False)
async def whatsapp_done(request: Request, m: str = Query("", max_length=64), k: str = Query("", max_length=128),
                        settings: Settings = Depends(get_settings)) -> HTMLResponse:
    """The "Meeting done" link on the sheet dashboard: the call happened, no thank-you goes out."""
    return await _mark_link(request, m, k, settings, "Meeting done", "mark_done")


@router.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/public-config")
async def public_config(settings: Settings = Depends(get_settings)) -> dict:
    """The single source of truth for links shown after submission (Calendly, WhatsApp, Instagram)."""
    return {
        "calendly_url": settings.calendly_url or None,
        "whatsapp_community_url": settings.whatsapp_community_url or None,
        "instagram_url": settings.instagram_url or None,
        "candidate_roles": list(CANDIDATE_ROLES),
        "job_search_challenges": list(JOB_SEARCH_CHALLENGES),
        "reviewer_areas": list(REVIEWER_AREAS),
        "experience_options": list(EXPERIENCE_OPTIONS),
    }


def upload_rate_limit(request: Request) -> None:
    if not limiter.hit(f"upload:{client_ip(request)}", 10, 600):
        raise HttpError(429, "Too many uploads. Please try again later.")


@router.post("/resumes", status_code=201, dependencies=[Depends(upload_rate_limit)])
async def upload_resume(resume: UploadFile | None = File(None), db: SheetsClient = Depends(get_sheets)) -> dict:
    """Save a resume in Drive as soon as it's picked; returns a token the form sends back."""
    return await submissions.upload_resume(db, resume)


@router.post("/candidates", status_code=201, dependencies=[Depends(submission_rate_limit)])
async def create_candidate(
    full_name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    linkedin_url: str = Form(""),
    target_role: list[str] = Form([]),  # checkboxes: may repeat
    role_other: str = Form(""),
    job_search_challenge: list[str] = Form([]),  # checkboxes: may repeat
    challenge_other: str = Form(""),
    pain_points: str = Form(""),
    resume_token: str = Form(""),
    website: str = Form(""),  # honeypot
    resume: UploadFile | None = File(None),
    db: SheetsClient = Depends(get_sheets),
) -> dict:
    submissions.reject_spam(website)
    submission_id = await submissions.submit_candidate(
        db, full_name=full_name, email=email, phone=phone, linkedin_url=linkedin_url,
        target_role=target_role, role_other=role_other, job_search_challenge=job_search_challenge,
        challenge_other=challenge_other, pain_points=pain_points, resume=resume, resume_token=resume_token,
    )
    return {"submission_id": submission_id}


@router.post("/reviewers", status_code=201, dependencies=[Depends(submission_rate_limit)])
async def create_reviewer(
    full_name: str = Form(""),
    email: str = Form(""),
    whatsapp: str = Form(""),
    linkedin_url: str = Form(""),
    designation: str = Form(""),
    company: str = Form(""),
    experience: str = Form(""),
    areas: list[str] = Form([]),  # toggle buttons: may repeat
    resume_token: str = Form(""),
    website: str = Form(""),  # honeypot
    resume: UploadFile | None = File(None),
    db: SheetsClient = Depends(get_sheets),
) -> dict:
    submissions.reject_spam(website)
    submission_id = await submissions.submit_reviewer(
        db, full_name=full_name, email=email, whatsapp=whatsapp, linkedin_url=linkedin_url,
        designation=designation, company=company, experience=experience, areas=areas, resume=resume,
        resume_token=resume_token,
    )
    return {"submission_id": submission_id}


@router.post("/reviews", status_code=201, dependencies=[Depends(submission_rate_limit)])
async def create_review(
    background: BackgroundTasks,
    request: Request,
    full_name: str = Form(""),
    rating: str = Form(""),
    linkedin_url: str = Form(""),
    feedback: str = Form(""),
    role: str = Form(""),
    meeting: str = Form(""),
    website: str = Form(""),  # honeypot
    db: SheetsClient = Depends(get_sheets),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The "Share your feedback" form. Saved to the sheet's reviews tab; the LinkedIn photo is added afterwards."""
    submissions.reject_spam(website)
    review_id, row = await reviews.submit_review(
        db, full_name=full_name, rating=rating, linkedin_url=linkedin_url, feedback=feedback, role=role, meeting=meeting)
    background.add_task(reviews.add_linkedin_data, db, row, getattr(request.app.state, "brightdata", None),
                        Path(settings.review_photo_dir))
    return {"review_id": review_id}


@router.get("/reviews/photos/{name}")
async def review_photo(name: str, settings: Settings = Depends(get_settings)) -> FileResponse:
    """A reviewer's LinkedIn photo, kept on this server. Shown on the website, which lives on another domain."""
    path = Path(settings.review_photo_dir) / name
    if not reviews.PHOTO_NAME.match(name) or not path.is_file():
        raise HttpError(404, "Not found.")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400", "Cross-Origin-Resource-Policy": "cross-origin"})


@router.get("/reviews")
async def list_reviews(db: SheetsClient = Depends(get_sheets)) -> dict:
    """Reviews whose Status is ticked in the sheet: ranked ones first, then newest."""
    return await reviews.public_reviews(db)


@router.get("/slots/month")
async def slots_month(month: str = Query(..., max_length=7), service=Depends(get_slot_service)) -> dict:
    """Booking slots for one calendar month (YYYY-MM): open ones plus greyed-out taken ones."""
    return await service.month(month)


class ConfirmBooking(BaseModel):
    invitee_uri: str


@router.post("/meetings/confirm")
async def confirm_meeting(
    body: ConfirmBooking,
    request: Request,
    db: SheetsClient = Depends(get_sheets),
    service=Depends(get_slot_service),
) -> dict:
    """Called by the page right after a booking, so it shows up immediately (no webhook needed)."""
    if not limiter.hit(f"confirm:{client_ip(request)}", 10, 600):
        raise HttpError(429, "Too many requests. Please try again later.")
    return await booking.confirm_booking(db, service, body.invitee_uri)


class BookingRequest(BaseModel):
    start_time: str = Field(max_length=40)
    name: str = Field(max_length=200)
    email: str = Field(max_length=254)
    timezone: str = Field(max_length=64)
    notes: str = Field("", max_length=2000)
    website: str = ""  # honeypot


@router.post("/meetings/book")
async def book_meeting(
    body: BookingRequest,
    request: Request,
    db: SheetsClient = Depends(get_sheets),
    service=Depends(get_slot_service),
) -> dict:
    """Book a slot via Calendly's API with our own form (no Calendly CAPTCHA)."""
    submissions.reject_spam(body.website)
    if not limiter.hit(f"book:{client_ip(request)}", 5, 3600):
        raise HttpError(429, "Too many booking attempts. Please try again later.")
    errors: dict[str, str] = {}
    name = validation.check_name(body.name, errors, "name")
    email = validation.check_email(body.email, errors)
    await submissions.check_email_domain(email, errors)
    try:
        ZoneInfo(body.timezone)
    except Exception:
        errors["timezone"] = "Invalid timezone."
    try:
        datetime.fromisoformat(body.start_time.replace("Z", "+00:00"))
    except ValueError:
        errors["start_time"] = "Invalid time."
    if errors:
        raise ValidationFailed(errors)
    return await booking.book_slot(
        db, service, start_time=body.start_time, name=name, email=email,
        timezone_name=body.timezone, notes=validation.clean_text(body.notes) or None,
    )
