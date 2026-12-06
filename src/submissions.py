"""Public candidate and reviewer submissions: one row in the Google Sheet, the resume PDF in Drive."""

import logging
import re
import uuid
from typing import Any

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from . import validation as v
from .config import MAX_RESUME_BYTES, get_settings
from .security import HttpError, ValidationFailed
from .sheets import RESUME, SheetsClient, SheetsError, sheet_time

log = logging.getLogger(__name__)


async def read_upload(file: UploadFile | None) -> tuple[str | None, str | None, bytes | None]:
    """Read at most MAX_RESUME_BYTES + 1 bytes, so oversized files are detected without loading them fully."""
    if file is None or not file.filename:
        return None, None, None
    data = await file.read(MAX_RESUME_BYTES + 1)
    return file.filename, file.content_type, data


async def check_email_domain(email: str, errors: dict[str, str]) -> None:
    if "email" in errors or not get_settings().email_dns_check:
        return
    domain = email.rpartition("@")[2]
    if not await run_in_threadpool(v.domain_accepts_mail, domain):
        errors["email"] = f"The email domain \"{domain}\" can't receive emails. Please check your email address."


def reject_spam(honeypot: str | None) -> None:
    # Hidden "website" field: humans never see it, simple bots fill it in.
    if honeypot:
        raise HttpError(400, "Your submission could not be accepted.")


async def _store(db: SheetsClient, tab: str, row: dict[str, Any], pdf: bytes) -> str:
    """Append the row (Submitted at + fields + Resume link + ID) and upload the PDF, in one call."""
    submission_id = str(uuid.uuid4())
    safe_name = re.sub(r"[^\w .-]", "", row["Full name"]).strip() or "resume"
    try:
        await db.append(
            tab,
            {"Submitted at": sheet_time(), **row, "Resume": RESUME, "ID": submission_id},
            pdf=pdf,
            filename=f"{tab[:-1]} - {safe_name} - {submission_id[:8]}.pdf",
        )
    except SheetsError:
        log.exception("Saving to the %s sheet failed", tab)
        raise HttpError(502, "We couldn't save your submission. Please try again.")
    return submission_id


async def submit_candidate(
    db: SheetsClient,
    *,
    email: str | None,
    full_name: str | None,
    phone: str | None,
    linkedin_url: str | None,
    target_role: str | None,
    job_search_challenge: list[str] | None,
    pain_points: str | None,
    resume: UploadFile | None,
) -> str:
    errors: dict[str, str] = {}
    row = {
        "Full name": v.check_name(full_name, errors),
        "Email": v.check_email(email, errors),
        "Phone": v.check_phone(phone, errors),
        "LinkedIn": v.check_linkedin(linkedin_url, errors),
        "Target role": v.check_target_role(target_role, errors),
        "Challenges": v.check_choices(job_search_challenge, errors),
        "Anything else": v.check_long_text(
            pain_points, errors, "pain_points", required=False, label="Pain points"
        ),
    }
    filename, content_type, data = await read_upload(resume)
    v.check_pdf(filename, content_type, data, errors)
    await check_email_domain(row["Email"], errors)
    if errors:
        raise ValidationFailed(errors)
    return await _store(db, "candidates", row, data)  # type: ignore[arg-type]


async def submit_reviewer(
    db: SheetsClient,
    *,
    full_name: str | None,
    email: str | None,
    help_types: list[str] | None,
    contribution_description: str | None,
    resume: UploadFile | None,
) -> str:
    errors: dict[str, str] = {}
    row = {
        "Full name": v.check_name(full_name, errors),
        "Email": v.check_email(email, errors),
        "Wants to help with": v.check_help_types(help_types, errors),
        "How they can contribute": v.check_long_text(
            contribution_description,
            errors,
            "contribution_description",
            required=True,
            label="This field",
        ),
    }
    filename, content_type, data = await read_upload(resume)
    v.check_pdf(filename, content_type, data, errors)
    await check_email_domain(row["Email"], errors)
    if errors:
        raise ValidationFailed(errors)
    return await _store(db, "reviewers", row, data)  # type: ignore[arg-type]
