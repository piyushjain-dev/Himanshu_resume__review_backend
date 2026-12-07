"""Resume uploads and the candidate / reviewer submissions.

The resume is saved in Drive as soon as it is picked (POST /api/resumes), whether or not the form is sent.
That call returns a signed token; the form sends the token back, and its row in the sheet links to that file.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from typing import Any

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from . import validation as v
from .config import CANDIDATE_ROLES, EXPERIENCE_OPTIONS, JOB_SEARCH_CHALLENGES, MAX_RESUME_BYTES, REVIEWER_AREAS, get_settings
from .security import HttpError, ValidationFailed
from .sheets import RESUME, SheetsClient, SheetsError, sheet_time

log = logging.getLogger(__name__)


async def read_upload(file: UploadFile | None) -> tuple[str | None, str | None, bytes | None]:
    """Read at most MAX_RESUME_BYTES + 1 bytes, so oversized files are detected without loading them fully."""
    if file is None or not file.filename:
        return None, None, None
    data = await file.read(MAX_RESUME_BYTES + 1)
    return file.filename, file.content_type, data


async def check_email_domain(email: str | None, errors: dict[str, str]) -> None:
    if not email or "email" in errors or not get_settings().email_dns_check:
        return
    domain = email.rpartition("@")[2]
    if not await run_in_threadpool(v.domain_accepts_mail, domain):
        errors["email"] = f"The email domain \"{domain}\" can't receive emails. Please check your email address."


def reject_spam(honeypot: str | None) -> None:
    # Hidden "website" field: humans never see it, simple bots fill it in.
    if honeypot:
        raise HttpError(400, "Your submission could not be accepted.")


TOKEN_TTL = 7 * 24 * 3600  # a token from the landing page stays valid for a week


def _token_key() -> bytes:
    return hashlib.sha256(b"resume-token:" + get_settings().sheets_webhook_secret.encode()).digest()


def make_resume_token(url: str, name: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"u": url, "n": name, "e": int(time.time()) + TOKEN_TTL}).encode()).decode()
    sig = hmac.new(_token_key(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_resume_token(token: str | None) -> tuple[str, str] | None:
    """(Drive link, file name) for a token this server issued and that hasn't expired, else None."""
    payload, _, sig = (token or "").strip().partition(".")
    if not payload or not hmac.compare_digest(sig, hmac.new(_token_key(), payload.encode(), hashlib.sha256).hexdigest()):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
    except ValueError:
        return None
    if data.get("e", 0) < time.time() or not str(data.get("u", "")).startswith("https://"):
        return None
    return data["u"], data.get("n", "")


async def upload_resume(db: SheetsClient, resume: UploadFile | None) -> dict[str, str]:
    """Validate and save the resume in Drive right away. Returns a token for the form to send back."""
    errors: dict[str, str] = {}
    filename, content_type, data = await read_upload(resume)
    mime = v.check_resume(filename, content_type, data, errors)
    if errors:
        raise ValidationFailed(errors)
    safe = re.sub(r"[^\w .-]", "", filename.rpartition(".")[0]).strip()[:80] or "resume"  # type: ignore[union-attr]
    ext = filename.lower().rpartition(".")[2]  # type: ignore[union-attr]
    stamp = sheet_time().replace(",", "").replace(":", ".")
    try:
        url = await db.upload(data, f"{safe} - {stamp} - {uuid.uuid4().hex[:6]}.{ext}", mime)  # type: ignore[arg-type]
    except SheetsError:
        log.exception("Resume upload to Drive failed")
        raise HttpError(502, "We couldn't upload your resume. Please try again.")
    return {"resume_token": make_resume_token(url, filename), "name": filename}  # type: ignore[arg-type]


Resume = tuple[str, str, bytes] | str  # a new file (name, mime, bytes), or the Drive link of an uploaded one


async def _store(db: SheetsClient, tab: str, row: dict[str, Any], resume: Resume) -> str:
    """Append the row (Submitted at + fields + Resume link + ID). A new file is uploaded in the same call."""
    submission_id = str(uuid.uuid4())
    full = {"Submitted at": sheet_time(), **row, "Resume": resume if isinstance(resume, str) else RESUME, "ID": submission_id}
    try:
        if isinstance(resume, str):
            await db.append(tab, full)
        else:
            filename, mime, data = resume
            safe_name = re.sub(r"[^\w .-]", "", row["Full name"]).strip() or "resume"
            ext = filename.lower().rpartition(".")[2]
            await db.append(tab, full, file=data, filename=f"{tab[:-1]} - {safe_name} - {submission_id[:8]}.{ext}", mime=mime)
    except SheetsError:
        log.exception("Saving to the %s sheet failed", tab)
        raise HttpError(502, "We couldn't save your submission. Please try again.")
    return submission_id


async def _resume(file: UploadFile | None, token: str | None, errors: dict[str, str]) -> Resume | None:
    """The uploaded resume (from its token), or a file sent with the form."""
    if token:
        found = read_resume_token(token)
        if found:
            return found[0]
        if not (file and file.filename):
            errors["resume"] = "Your resume upload has expired. Please upload it again."
            return None
    filename, content_type, data = await read_upload(file)
    mime = v.check_resume(filename, content_type, data, errors)
    return (filename, mime, data) if mime else None  # type: ignore[return-value]


async def submit_candidate(
    db: SheetsClient,
    *,
    full_name: str | None,
    email: str | None,
    phone: str | None,
    linkedin_url: str | None,
    target_role: str | None,
    role_other: str | None,
    job_search_challenge: str | None,
    challenge_other: str | None,
    pain_points: str | None,
    resume: UploadFile | None,
    resume_token: str | None = None,
) -> str:
    errors: dict[str, str] = {}
    challenge = v.check_one(
        job_search_challenge, challenge_other, errors, "job_search_challenge", JOB_SEARCH_CHALLENGES,
        empty_message="Please pick your biggest job search challenge.", other_label="challenge",
    )
    row = {
        "Full name": v.check_name(full_name, errors),
        "Email": v.check_email(email, errors, required=False),
        "Phone": v.check_phone(phone, errors, required=True),
        "LinkedIn": v.check_linkedin(linkedin_url, errors),
        "Target role": v.check_one(
            target_role, role_other, errors, "target_role", CANDIDATE_ROLES,
            empty_message="Please pick the role you're looking for.", other_label="role",
        ),
        "Challenge": challenge if job_search_challenge != "Other" or not challenge else f"Other: {challenge}",
        "Pain points": v.check_long_text(pain_points, errors, "pain_points", required=False, label="Pain points"),
    }
    file = await _resume(resume, resume_token, errors)
    await check_email_domain(row["Email"], errors)
    if errors:
        raise ValidationFailed(errors)
    return await _store(db, "candidates", row, file)  # type: ignore[arg-type]


async def submit_reviewer(
    db: SheetsClient,
    *,
    full_name: str | None,
    email: str | None,
    whatsapp: str | None,
    linkedin_url: str | None,
    designation: str | None,
    company: str | None,
    experience: str | None,
    areas: list[str] | None,
    resume: UploadFile | None,
    resume_token: str | None = None,
) -> str:
    errors: dict[str, str] = {}
    exp = v.clean_text(experience)
    if not exp:
        errors["experience"] = "Please select your years of experience."
    elif exp not in EXPERIENCE_OPTIONS:
        errors["experience"] = "Please select from the listed options."
    row = {
        "Full name": v.check_name(full_name, errors),
        "Email": v.check_email(email, errors, required=False),
        "WhatsApp": v.check_phone(whatsapp, errors, "whatsapp", required=True, label="WhatsApp number"),
        "LinkedIn": v.check_linkedin(linkedin_url, errors),
        "Designation": v.check_short_text(designation, errors, "designation", "Current designation"),
        "Company / industry": v.check_short_text(company, errors, "company", "Company or industry", required=False),
        "Experience": exp,
        "Areas": v.check_choices(areas, errors, "areas", REVIEWER_AREAS, "Pick at least one area where you can help."),
    }
    file = await _resume(resume, resume_token, errors)
    await check_email_domain(row["Email"], errors)
    if errors:
        raise ValidationFailed(errors)
    return await _store(db, "reviewers", row, file)  # type: ignore[arg-type]
