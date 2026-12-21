"""Candidate/reviewer submissions, resume upload rules (PDF/DOCX), email checks, and general API behaviour."""

import pytest

from src.validation import check_phone

from src import validation
from src.config import MAX_RESUME_BYTES

from .conftest import PDF_BYTES

DOCX_BYTES = b"PK\x03\x04" + b"\x00" * 40
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

CANDIDATE = {
    "full_name": "  Jane   Doe ",
    "email": "Jane.Doe@Example.com",
    "phone": "+91 98765-43210",
    "linkedin_url": "linkedin.com/in/janedoe",
    "target_role": "Product",
    "job_search_challenge": "Not able to crack interviews",
    "pain_points": "Interviews go well until the final round.",
}
REVIEWER = {
    "full_name": "Raj Kumar",
    "email": "raj@example.com",
    "whatsapp": "+91 98765 43210",
    "linkedin_url": "https://www.linkedin.com/in/rajkumar",
    "designation": "Senior PM",
    "company": "Fintech",
    "experience": "6–10 years",
    "areas": ["Product", "Engineering"],
}


def pdf(name="resume.pdf", data=PDF_BYTES, mime="application/pdf"):
    return {"resume": (name, data, mime)}


def test_candidate_valid_submission_stores_row_and_file(client, db):
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf())
    assert r.status_code == 201, r.text
    sid = r.json()["submission_id"]
    [row] = db.tabs["candidates"]
    assert list(row) == ["Submitted at", "Full name", "Email", "Phone", "LinkedIn", "Target role",
                         "Challenge", "Pain points", "Resume", "ID"]
    assert row["ID"] == sid
    assert row["Email"] == "jane.doe@example.com" and row["Full name"] == "Jane Doe"
    assert row["Phone"] == "+91 98765 43210" and row["LinkedIn"] == "https://linkedin.com/in/janedoe"
    assert row["Target role"] == ["Product"] and row["Challenge"] == ["Not able to crack interviews"]
    [(filename, (data, mime))] = db.files.items()
    assert filename == f"candidate - Jane Doe - {sid[:8]}.pdf" and data == PDF_BYTES and mime == "application/pdf"
    assert row["Resume"].endswith(filename)
    assert db.tabs["reviewers"] == []


def test_candidate_other_role_and_challenge(client, db):
    data = {**CANDIDATE, "target_role": ["Other", "QA"], "role_other": "  Data   Analyst ",
            "job_search_challenge": ["Other", "No response from recruiters"], "challenge_other": "Visa sponsorship"}
    r = client.post("/api/candidates", data=data, files=pdf())
    assert r.status_code == 201, r.text
    row = db.tabs["candidates"][0]
    assert row["Target role"] == ["QA", "Data Analyst"]
    assert row["Challenge"] == ["No response from recruiters", "Other: Visa sponsorship"]


def test_candidate_multiple_roles_and_challenges(client, db):
    data = {**CANDIDATE, "target_role": ["DevOps", "Software Engineer", "DevOps"],
            "job_search_challenge": ["Not able to track applications", "Finding the relevant jobs"]}
    r = client.post("/api/candidates", data=data, files=pdf())
    assert r.status_code == 201, r.text
    row = db.tabs["candidates"][0]
    assert row["Target role"] == ["Software Engineer", "DevOps"]  # form order, duplicates merged
    assert row["Challenge"] == ["Finding the relevant jobs", "Not able to track applications"]


def test_candidate_other_needs_text(client):
    r = client.post("/api/candidates", data={**CANDIDATE, "target_role": "Other", "job_search_challenge": "Other"}, files=pdf())
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"target_role", "job_search_challenge"}


def test_candidate_optional_fields_can_be_empty(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "linkedin_url": "", "pain_points": ""}, files=pdf())
    assert r.status_code == 201
    row = db.tabs["candidates"][0]
    assert row["LinkedIn"] is None and row["Pain points"] is None


def test_email_optional_on_both_forms(client, db):
    assert client.post("/api/candidates", data={**CANDIDATE, "email": ""}, files=pdf()).status_code == 201
    assert client.post("/api/reviewers", data={**REVIEWER, "email": ""}, files=pdf()).status_code == 201
    assert db.tabs["candidates"][0]["Email"] is None and db.tabs["reviewers"][0]["Email"] is None
    r = client.post("/api/candidates", data={**CANDIDATE, "email": "not-an-email"}, files=pdf())
    assert r.status_code == 422 and "email" in r.json()["fields"]  # if given, it must still be valid


def test_candidate_phone_required(client):
    r = client.post("/api/candidates", data={**CANDIDATE, "phone": ""}, files=pdf())
    assert r.status_code == 422 and r.json()["fields"]["phone"] == "Phone number is required."


def test_reviewer_linkedin_optional(client, db):
    r = client.post("/api/reviewers", data={**REVIEWER, "linkedin_url": ""}, files=pdf())
    assert r.status_code == 201 and db.tabs["reviewers"][0]["LinkedIn"] is None


def test_candidate_missing_required_fields(client, db):
    r = client.post("/api/candidates", data={})
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"full_name", "phone", "target_role", "job_search_challenge", "resume"}
    assert db.tabs["candidates"] == [] and db.files == {}


def test_candidate_invalid_formats(client):
    data = {**CANDIDATE, "email": "not-an-email", "phone": "98765", "linkedin_url": "https://evil.com/in/x",
            "target_role": "Astronaut", "job_search_challenge": "Something made up"}
    r = client.post("/api/candidates", data=data, files=pdf())
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"email", "phone", "linkedin_url", "target_role", "job_search_challenge"}


def test_phone_is_checked_for_its_country(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "phone": "98765 43210"}, files=pdf())  # no code: India
    assert r.status_code == 201 and db.tabs["candidates"][0]["Phone"] == "+91 98765 43210"
    for good, saved in [("+91 98765-43210", "+91 98765 43210"), ("+1 415 555 0132", "+1 415-555-0132"),
                        ("+44 7911 123456", "+44 7911 123456"), ("+971 50 123 4567", "+971 50 123 4567")]:
        errors: dict = {}
        assert check_phone(good, errors) == saved and not errors, good
    for bad in ("12345", "98765abc10", "+91 98765 4321", "+91 98765 432100", "+44 123", "+999 12345678"):
        errors = {}
        assert check_phone(bad, errors) is None and errors["phone"] == "Enter a valid phone number for the selected country.", bad
    r = client.post("/api/candidates", data={**CANDIDATE, "phone": "12345"}, files=pdf())
    assert r.status_code == 422 and "phone" in r.json()["fields"]


def test_reviewer_company_optional(client, db):
    r = client.post("/api/reviewers", data={**REVIEWER, "company": ""}, files=pdf())
    assert r.status_code == 201 and db.tabs["reviewers"][0]["Company / industry"] is None


def test_linkedin_lookalike_domain_rejected(client):
    r = client.post("/api/candidates", data={**CANDIDATE, "linkedin_url": "https://linkedin.com.evil.io/in/x"}, files=pdf())
    assert r.status_code == 422 and "linkedin_url" in r.json()["fields"]


def test_accepts_docx(client, db):
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf("cv.docx", DOCX_BYTES, DOCX_MIME))
    assert r.status_code == 201, r.text
    [(filename, (_, mime))] = db.files.items()
    assert filename.endswith(".docx") and mime == DOCX_MIME


def test_rejects_other_file_types_and_mismatched_mime(client, db):
    for name, data, mime in [
        ("resume.doc", b"\xd0\xcf\x11\xe0", "application/msword"),
        ("resume.pdf", PDF_BYTES, "image/png"),
        ("resume.png", PDF_BYTES, "application/pdf"),
    ]:
        r = client.post("/api/candidates", data=CANDIDATE, files={"resume": (name, data, mime)})
        assert r.status_code == 422, name
        assert r.json()["fields"]["resume"] == "Only PDF or DOCX files are accepted."
    assert db.files == {}


def test_rejects_fake_files_by_magic_bytes(client, db):
    for name, data, mime in [("resume.pdf", b"MZ\x90\x00 exe", "application/pdf"), ("cv.docx", b"MZ\x90 exe", DOCX_MIME)]:
        r = client.post("/api/candidates", data=CANDIDATE, files={"resume": (name, data, mime)})
        assert r.status_code == 422
        assert r.json()["fields"]["resume"] == "The file is not a valid PDF or DOCX."
    assert db.files == {}


def test_rejects_empty_file(client):
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf(data=b""))
    assert r.status_code == 422


def test_rejects_file_over_10mb(client, db):
    big = PDF_BYTES + b"0" * (MAX_RESUME_BYTES + 1 - len(PDF_BYTES))
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf(data=big))
    assert r.status_code == 422  # caught by the per-file check
    assert "10 MB" in r.json()["fields"]["resume"]
    assert db.files == {}


def test_rejects_huge_request_before_parsing(client, db):
    huge = PDF_BYTES + b"0" * (MAX_RESUME_BYTES * 2)
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf(data=huge))
    assert r.status_code == 413  # caught by the Content-Length guard
    assert "10 MB" in r.json()["fields"]["resume"]
    assert db.files == {}


def test_accepts_file_of_exactly_10mb(client):
    data = PDF_BYTES + b"0" * (MAX_RESUME_BYTES - len(PDF_BYTES))
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf(data=data))
    assert r.status_code == 201


def test_reviewer_valid_submission(client, db):
    r = client.post("/api/reviewers", data=REVIEWER, files=pdf())
    assert r.status_code == 201, r.text
    row = db.tabs["reviewers"][0]
    assert list(row) == ["Submitted at", "Full name", "Email", "WhatsApp", "LinkedIn", "Designation",
                         "Company / industry", "Experience", "Areas", "Resume", "ID"]
    assert row["ID"] == r.json()["submission_id"]
    assert row["WhatsApp"] == "+91 98765 43210" and row["Designation"] == "Senior PM"
    assert row["Experience"] == "6–10 years"
    assert row["Areas"] == ["Engineering", "Product"]  # in the form's order
    assert "reviewer - Raj Kumar" in row["Resume"]
    assert db.tabs["candidates"] == []


def test_reviewer_required_fields(client):
    r = client.post("/api/reviewers", data={"full_name": "Raj"})
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"whatsapp", "designation", "experience", "areas", "resume"}


def test_reviewer_options_must_be_listed(client, db):
    r = client.post("/api/reviewers", data={**REVIEWER, "areas": ["Product", "Astrology"], "experience": "50 years"}, files=pdf())
    assert r.status_code == 422 and {"areas", "experience"} <= set(r.json()["fields"])
    assert db.tabs["reviewers"] == []


def test_honeypot_blocks_bots(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "website": "http://spam"}, files=pdf())
    assert r.status_code == 400
    assert db.tabs["candidates"] == []


def test_rate_limit(client):
    codes = [client.post("/api/reviewers", data=REVIEWER, files=pdf()).status_code for _ in range(6)]
    assert codes == [201] * 5 + [429]


def test_sheet_failure_is_a_friendly_error(client, db):
    db.fail = True
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf())
    assert r.status_code == 502
    assert "boom" not in r.text and "couldn't save" in r.json()["error"]


def test_duplicate_areas_are_merged(client, db):
    r = client.post("/api/reviewers", data={**REVIEWER, "areas": ["HR", "HR"]}, files=pdf())
    assert r.status_code == 201
    assert db.tabs["reviewers"][0]["Areas"] == ["HR"]


# ---------- Resume saved on upload, linked when the form is sent

def test_upload_saves_resume_and_returns_token(client, db):
    r = client.post("/api/resumes", files=pdf("My CV.pdf"))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "My CV.pdf" and body["resume_token"]
    [(filename, (data, mime))] = db.files.items()
    assert filename.startswith("My CV - ") and filename.endswith(".pdf") and data == PDF_BYTES
    assert db.tabs["candidates"] == []  # saved even though no form was sent


def test_form_with_token_links_uploaded_file(client, db):
    token = client.post("/api/resumes", files=pdf("cv.docx", DOCX_BYTES, DOCX_MIME)).json()["resume_token"]
    r = client.post("/api/candidates", data={**CANDIDATE, "resume_token": token})
    assert r.status_code == 201, r.text
    row = db.tabs["candidates"][0]
    assert row["Resume"].startswith("https://drive.google.com/file/cv - ")
    assert len(db.files) == 1  # not uploaded a second time
    r = client.post("/api/reviewers", data={**REVIEWER, "resume_token": token})
    assert r.status_code == 201 and db.tabs["reviewers"][0]["Resume"] == row["Resume"]


def test_tampered_or_expired_token_rejected(client, monkeypatch):
    from src import submissions
    token = client.post("/api/resumes", files=pdf()).json()["resume_token"]
    payload, _, sig = token.partition(".")
    forged = submissions.base64.urlsafe_b64encode(b'{"u": "https://evil.example/x", "n": "x", "e": 9999999999}').decode()
    for bad in (f"{forged}.{sig}", token[:-2] + "00"):
        r = client.post("/api/candidates", data={**CANDIDATE, "resume_token": bad})
        assert r.status_code == 422 and "expired" in r.json()["fields"]["resume"]
    monkeypatch.setattr(submissions.time, "time", lambda: 9_999_999_999)
    r = client.post("/api/candidates", data={**CANDIDATE, "resume_token": token})
    assert r.status_code == 422 and "resume" in r.json()["fields"]


def test_upload_rejects_bad_files_and_drive_errors(client, db):
    assert client.post("/api/resumes", files=pdf("x.png", PDF_BYTES, "image/png")).status_code == 422
    assert client.post("/api/resumes").status_code == 422
    db.fail = True
    r = client.post("/api/resumes", files=pdf())
    assert r.status_code == 502 and "boom" not in r.text


def test_upload_rate_limit(client):
    codes = [client.post("/api/resumes", files=pdf()).status_code for _ in range(11)]
    assert codes == [201] * 10 + [429]


# ---------- Email domain checks


@pytest.mark.parametrize("typo,fix", [
    ("gmai.com", "gmail.com"), ("gmial.com", "gmail.com"), ("gamil.com", "gmail.com"), ("gmail.co", "gmail.com"),
    ("gnail.com", "gmail.com"), ("yahooo.com", "yahoo.com"), ("yaho.com", "yahoo.com"), ("hotmial.com", "hotmail.com"),
    ("outlok.com", "outlook.com"), ("iclod.com", "icloud.com"), ("redifmail.com", "rediffmail.com"),
])
def test_typos_are_caught(typo, fix):
    assert validation.suggest_domain(typo) == fix


@pytest.mark.parametrize("ok", [
    "gmail.com", "mail.com", "ymail.com", "me.com", "gmx.com", "msn.com", "autoplaced.ai", "company.in",
    "iitb.ac.in", "proton.me", "googlemail.com", "outlook.in", "live.in",
])
def test_real_domains_not_flagged(ok):
    assert validation.suggest_domain(ok) is None


def test_typo_rejected_with_suggestion(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "email": "asha@gmai.com"}, files=pdf())
    assert r.status_code == 422
    assert r.json()["fields"]["email"].startswith("Did you mean asha@gmail.com?")
    assert db.tabs["candidates"] == []


def test_dns_check_rejects_dead_domain(client, db, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "email_dns_check", True)
    monkeypatch.setattr(validation, "domain_accepts_mail", lambda d: d != "dead-domain.org")
    r = client.post("/api/reviewers", data={**REVIEWER, "email": "x@dead-domain.org"}, files=pdf())
    assert r.status_code == 422 and "can't receive emails" in r.json()["fields"]["email"]
    r = client.post("/api/reviewers", data={**REVIEWER, "email": "x@good.org"}, files=pdf())
    assert r.status_code == 201


# ---------- General API behaviour

def test_health_and_security_headers(client):
    r = client.get("/api/health")
    assert r.json() == {"status": "ok"}
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"


def test_cors_only_allowed_origins(client):
    ok = client.options("/api/candidates", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    bad = client.options("/api/candidates", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in bad.headers


def test_unknown_route_json_404(client):
    r = client.get("/api/nope")
    assert r.status_code == 404 and r.json() == {"error": "Not found"}
