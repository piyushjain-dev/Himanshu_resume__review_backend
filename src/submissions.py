"""Public candidate and reviewer submissions."""

import logging
import uuid
from typing import Any

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from . import validation as v
from .config import MAX_RESUME_BYTES, RESUME_BUCKET, get_settings
from .security import HttpError, ValidationFailed
from .supabase import SupabaseClient, SupabaseError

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


async def _store(
    db: SupabaseClient, table: str, folder: str, row: dict[str, Any], pdf: bytes
) -> str:
    submission_id = str(uuid.uuid4())
    path = f"{folder}/{submission_id}.pdf"
    try:
        await db.upload(RESUME_BUCKET, path, pdf, "application/pdf")
    except SupabaseError:
        log.exception("Resume upload failed for %s", table)
        raise HttpError(502, "We couldn't upload your resume. Please try again.")
    try:
        await db.insert(table, {"id": submission_id, "resume_path": path, **row})
    except SupabaseError:
        log.exception("Insert failed for %s", table)
        try:  # don't leave orphaned files behind
            await db.remove(RESUME_BUCKET, [path])
        except SupabaseError:
            log.exception("Cleanup of %s failed", path)
        raise HttpError(502, "We couldn't save your submission. Please try again.")
    return submission_id


async def submit_candidate(
    db: SupabaseClient,
    *,
    email: str | None,
    full_name: str | None,
    phone: str | None,
    linkedin_url: str | None,
    job_search_challenge: list[str] | None,
    pain_points: str | None,
    resume: UploadFile | None,
) -> str:
    errors: dict[str, str] = {}
    row = {
        "email": v.check_email(email, errors),
        "full_name": v.check_name(full_name, errors),
        "phone": v.check_phone(phone, errors),
        "linkedin_url": v.check_linkedin(linkedin_url, errors),
        "job_search_challenge": v.check_choices(job_search_challenge, errors),
        "pain_points": v.check_long_text(
            pain_points, errors, "pain_points", required=False, label="Pain points"
        ),
    }
    filename, content_type, data = await read_upload(resume)
    v.check_pdf(filename, content_type, data, errors)
    await check_email_domain(row["email"], errors)
    if errors:
        raise ValidationFailed(errors)
    return await _store(db, "candidates", "candidates", row, data)  # type: ignore[arg-type]


async def submit_reviewer(
    db: SupabaseClient,
    *,
    full_name: str | None,
    email: str | None,
    help_types: list[str] | None,
    contribution_description: str | None,
    resume: UploadFile | None,
) -> str:
    errors: dict[str, str] = {}
    row = {
        "full_name": v.check_name(full_name, errors),
        "email": v.check_email(email, errors),
        "help_types": v.check_help_types(help_types, errors),
        "contribution_description": v.check_long_text(
            contribution_description,
            errors,
            "contribution_description",
            required=True,
            label="This field",
        ),
    }
    filename, content_type, data = await read_upload(resume)
    v.check_pdf(filename, content_type, data, errors)
    await check_email_domain(row["email"], errors)
    if errors:
        raise ValidationFailed(errors)
    return await _store(db, "reviewers", "reviewers", row, data)  # type: ignore[arg-type]
