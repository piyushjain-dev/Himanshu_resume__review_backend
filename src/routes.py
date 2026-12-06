"""Public endpoints: health, public config, the two submission forms, and booking."""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field

from . import booking, submissions, validation
from .config import JOB_SEARCH_CHALLENGES, REVIEWER_HELP_OPTIONS, Settings, get_settings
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
        "job_search_challenges": list(JOB_SEARCH_CHALLENGES),
        "reviewer_help_options": list(REVIEWER_HELP_OPTIONS),
    }


@router.post("/candidates", status_code=201, dependencies=[Depends(submission_rate_limit)])
async def create_candidate(
    email: str = Form(""),
    full_name: str = Form(""),
    phone: str = Form(""),
    linkedin_url: str = Form(""),
    target_role: str = Form(""),
    job_search_challenge: list[str] = Form([]),  # checkboxes: may repeat
    pain_points: str = Form(""),
    website: str = Form(""),  # honeypot
    resume: UploadFile | None = File(None),
    db: SheetsClient = Depends(get_sheets),
) -> dict:
    submissions.reject_spam(website)
    submission_id = await submissions.submit_candidate(
        db,
        email=email,
        full_name=full_name,
        phone=phone,
        linkedin_url=linkedin_url,
        target_role=target_role,
        job_search_challenge=job_search_challenge,
        pain_points=pain_points,
        resume=resume,
    )
    return {"submission_id": submission_id}


@router.post("/reviewers", status_code=201, dependencies=[Depends(submission_rate_limit)])
async def create_reviewer(
    full_name: str = Form(""),
    email: str = Form(""),
    help_types: list[str] = Form([]),  # checkboxes: may repeat
    contribution_description: str = Form(""),
    website: str = Form(""),  # honeypot
    resume: UploadFile | None = File(None),
    db: SheetsClient = Depends(get_sheets),
) -> dict:
    submissions.reject_spam(website)
    submission_id = await submissions.submit_reviewer(
        db,
        full_name=full_name,
        email=email,
        help_types=help_types,
        contribution_description=contribution_description,
        resume=resume,
    )
    return {"submission_id": submission_id}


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
