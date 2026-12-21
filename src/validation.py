"""Server-side validation for the public forms, including email-domain typo and DNS checks."""

import logging
import re

import phonenumbers
from functools import lru_cache
from urllib.parse import urlparse

from email_validator import EmailNotValidError, EmailUndeliverableError, caching_resolver, validate_email

from .config import MAX_RESUME_BYTES

log = logging.getLogger(__name__)

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(value: str | None) -> str:
    """Trim and strip control characters (keeps newlines and tabs)."""
    return _CONTROL_CHARS.sub("", value or "").strip()


def check_name(value: str | None, errors: dict[str, str], field: str = "full_name") -> str:
    name = " ".join(clean_text(value).split())
    if not name:
        errors[field] = "Full name is required."
    elif len(name) > 100:
        errors[field] = "Full name must be 100 characters or fewer."
    return name


def check_email(value: str | None, errors: dict[str, str], field: str = "email", *, required: bool = True) -> str | None:
    raw = clean_text(value)
    if not raw:
        if required:
            errors[field] = "Email is required."
            return raw
        return None
    if len(raw) > 254:
        errors[field] = "Email is too long."
        return raw
    try:
        email = validate_email(raw, check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        errors[field] = "Enter a valid email address."
        return raw
    local, _, domain = email.rpartition("@")
    suggestion = suggest_domain(domain)
    if suggestion:
        errors[field] = f"Did you mean {local}@{suggestion}? Please check your email address."
    return email


def check_phone(
    value: str | None, errors: dict[str, str], field: str = "phone", *, required: bool = False, label: str = "Phone number"
) -> str | None:
    raw = clean_text(value)
    if not raw:
        if required:
            errors[field] = f"{label} is required."
        return None
    if re.search(r"[^\d\s+\-().]", raw):  # only digits and the usual separators (no letters "1-800-FLOWERS")
        errors[field] = "Enter a valid phone number for the selected country."
        return None
    try:
        number = phonenumbers.parse(raw, "IN")  # no country code: an Indian number
    except phonenumbers.NumberParseException:
        number = None
    if number is None or not phonenumbers.is_valid_number(number):
        errors[field] = "Enter a valid phone number for the selected country."
        return None
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.INTERNATIONAL)  # "+91 98765 43210"


def check_short_text(
    value: str | None, errors: dict[str, str], field: str, label: str, max_len: int = 100, *, required: bool = True
) -> str | None:
    """One-line text (spaces collapsed). Optional fields return None when empty."""
    text = " ".join(clean_text(value).split())
    if not text:
        if required:
            errors[field] = f"{label} is required."
        return text if required else None
    elif len(text) > max_len:
        errors[field] = f"{label} must be {max_len} characters or fewer."
    return text


def check_many(
    values: list[str] | None,
    other: str | None,
    errors: dict[str, str],
    field: str,
    options: tuple[str, ...],
    *,
    empty_message: str,
    other_label: str,
    other_prefix: str = "",
) -> list[str]:
    """Multi-select from `options`, plus "Other" with a typed answer. Returned in the form's order,
    the typed answer last (as `other_prefix + text`). A single value still works."""
    picked = {clean_text(x) for x in (values or []) if clean_text(x)}
    if not picked:
        errors[field] = empty_message
        return []
    if not picked <= set(options) | {"Other"}:
        errors[field] = "Please select from the listed options."
        return []
    out = [o for o in options if o in picked]
    if "Other" in picked:
        text = " ".join(clean_text(other).split())
        if not text:
            errors[field] = f"Please type your {other_label}."
        elif len(text) > 100:
            errors[field] = f"Your {other_label} must be 100 characters or fewer."
        else:
            out.append(other_prefix + text)
    return out


def check_linkedin(
    value: str | None, errors: dict[str, str], field: str = "linkedin_url", *, required: bool = False
) -> str | None:
    raw = clean_text(value)
    if not raw:
        if required:
            errors[field] = "LinkedIn profile is required."
        return None
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if (
        len(raw) > 300
        or parsed.scheme.lower() not in ("http", "https")
        or not (host == "linkedin.com" or host.endswith(".linkedin.com"))
        or parsed.username
        or parsed.password
    ):
        errors[field] = "Enter a valid LinkedIn profile link, e.g. https://www.linkedin.com/in/your-name."
        return None
    return raw


def check_choices(
    values: list[str] | None,
    errors: dict[str, str],
    field: str,
    options: tuple[str, ...],
    empty_message: str,
) -> list[str]:
    """Multi-select: at least one option, all from the list. Returned in the form's display order."""
    picked = {clean_text(v) for v in (values or []) if clean_text(v)}
    if not picked:
        errors[field] = empty_message
        return []
    if not picked <= set(options):
        errors[field] = "Please select from the listed options."
        return []
    return [c for c in options if c in picked]


def check_long_text(
    value: str | None,
    errors: dict[str, str],
    field: str,
    *,
    required: bool,
    label: str,
    max_len: int = 5000,
) -> str | None:
    text = clean_text(value)
    if not text:
        if required:
            errors[field] = f"{label} is required."
        return None
    if len(text) > max_len:
        errors[field] = f"{label} must be {max_len} characters or fewer."
    return text


RESUME_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def check_resume(
    filename: str | None,
    content_type: str | None,
    data: bytes | None,
    errors: dict[str, str],
    field: str = "resume",
) -> str | None:
    """PDF or DOCX: extension, declared MIME type, magic bytes and size. Returns the file's MIME type."""
    if data is None or not filename:
        errors[field] = "Please upload your resume (PDF or DOCX)."
        return None
    if len(data) == 0:
        errors[field] = "The uploaded file is empty."
        return None
    if len(data) > MAX_RESUME_BYTES:
        errors[field] = "The resume must be 10 MB or smaller."
        return None
    ext = "." + filename.lower().rpartition(".")[2]
    mime = (content_type or "").split(";")[0].strip().lower()
    expected = RESUME_TYPES.get(ext)
    # Some browsers send DOCX as application/octet-stream or application/zip.
    if not expected or not (mime == expected or (ext == ".docx" and mime in ("application/octet-stream", "application/zip"))):
        errors[field] = "Only PDF or DOCX files are accepted."
        return None
    # Real PDFs start with "%PDF-" (allow a little leading junk); DOCX files are ZIP archives.
    if (ext == ".pdf" and b"%PDF-" not in data[:1024]) or (ext == ".docx" and not data.startswith(b"PK\x03\x04")):
        errors[field] = "The file is not a valid PDF or DOCX."
        return None
    return expected


# ---------- Email domains: common-provider typos (gmai.com -> gmail.com) and DNS deliverability

POPULAR = (
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "live.com",
    "rediffmail.com", "protonmail.com", "aol.com", "yahoo.co.in", "yahoo.in", "zoho.com",
)
# Real domains that happen to look like a popular one: never flag these.
KNOWN_OK = frozenset(POPULAR) | {
    "mail.com", "ymail.com", "gmx.com", "gmx.net", "me.com", "mac.com", "msn.com", "proton.me", "pm.me",
    "outlook.in", "hotmail.co.uk", "yahoo.co.uk", "live.in", "rocketmail.com", "googlemail.com", "zohomail.in",
}


def _distance(a: str, b: str) -> int:
    """Damerau-Levenshtein (optimal string alignment) distance; counts swapped letters as 1."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def suggest_domain(domain: str) -> str | None:
    """Return the popular domain this one is probably a typo of, or None."""
    domain = domain.lower()
    if domain in KNOWN_OK or len(domain) < 5:
        return None
    best = min(POPULAR, key=lambda p: _distance(domain, p))
    limit = 1 if len(best) <= 8 else 2
    return best if _distance(domain, best) <= limit else None


_resolver = None


@lru_cache(maxsize=2048)
def domain_accepts_mail(domain: str) -> bool:
    """DNS check (MX, or A/AAAA fallback). Fails OPEN on timeouts/network errors so outages don't block users."""
    global _resolver
    if _resolver is None:
        _resolver = caching_resolver(timeout=4)
    try:
        validate_email(f"check@{domain}", check_deliverability=True, dns_resolver=_resolver)
        return True
    except EmailUndeliverableError as e:
        msg = str(e).lower()
        if "timed out" in msg or "no nameservers" in msg or "network" in msg:
            log.warning("DNS check inconclusive for %s: %s", domain, e)
            return True
        return False
    except EmailNotValidError:
        return False
    except Exception:
        log.warning("DNS check failed for %s; allowing", domain, exc_info=True)
        return True
