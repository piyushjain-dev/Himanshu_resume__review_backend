"""Candidate/reviewer submissions, PDF upload rules, email checks, and general API behaviour."""

import pytest

from src import validation
from src.config import MAX_RESUME_BYTES

from .conftest import PDF_BYTES

CANDIDATE = {
    "email": "Jane.Doe@Example.com",
    "full_name": "  Jane   Doe ",
    "phone": "+91 98765-43210",
    "linkedin_url": "linkedin.com/in/janedoe",
    "job_search_challenge": ["Cracking interviews", "Finding relevant jobs"],
    "pain_points": "Interviews go well until the final round.",
}
REVIEWER = {
    "full_name": "Raj Kumar",
    "email": "raj@example.com",
    "help_types": ["Run mock interviews", "Review resumes"],
    "contribution_description": "10 years hiring engineers; happy to review 5 resumes a week.",
}


def pdf(name="resume.pdf", data=PDF_BYTES, mime="application/pdf"):
    return {"resume": (name, data, mime)}


def test_candidate_valid_submission_stores_row_and_file(client, db):
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf())
    assert r.status_code == 201, r.text
    sid = r.json()["submission_id"]
    row = db.tables["candidates"][0]
    assert row["id"] == sid
    assert row["email"] == "jane.doe@example.com"
    assert row["full_name"] == "Jane Doe"
    assert row["phone"] == "+919876543210"
    assert row["linkedin_url"] == "https://linkedin.com/in/janedoe"
    assert row["resume_path"] == f"candidates/{sid}.pdf"
    # multi-select stored as a list, in the form's order
    assert row["job_search_challenge"] == ["Finding relevant jobs", "Cracking interviews"]
    assert db.files[row["resume_path"]] == PDF_BYTES
    assert db.tables["reviewers"] == []


def test_candidate_optional_fields_can_be_empty(client, db):
    data = {**CANDIDATE, "phone": "", "linkedin_url": "", "pain_points": ""}
    r = client.post("/api/candidates", data=data, files=pdf())
    assert r.status_code == 201
    row = db.tables["candidates"][0]
    assert row["phone"] is None and row["linkedin_url"] is None and row["pain_points"] is None


def test_candidate_missing_required_fields(client, db):
    r = client.post("/api/candidates", data={})
    assert r.status_code == 422
    fields = r.json()["fields"]
    assert set(fields) == {"email", "full_name", "job_search_challenge", "resume"}
    assert db.tables["candidates"] == [] and db.files == {}


def test_candidate_invalid_formats(client):
    data = {**CANDIDATE, "email": "not-an-email", "phone": "98765", "linkedin_url": "https://evil.com/in/x",
            "job_search_challenge": ["Something else", "Other"]}
    r = client.post("/api/candidates", data=data, files=pdf())
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"email", "phone", "linkedin_url", "job_search_challenge"}


def test_phone_requires_country_code(client):
    r = client.post("/api/candidates", data={**CANDIDATE, "phone": "9876543210"}, files=pdf())
    assert r.status_code == 422 and "phone" in r.json()["fields"]


def test_linkedin_lookalike_domain_rejected(client):
    r = client.post("/api/candidates", data={**CANDIDATE, "linkedin_url": "https://linkedin.com.evil.io/in/x"}, files=pdf())
    assert r.status_code == 422 and "linkedin_url" in r.json()["fields"]


def test_rejects_non_pdf_extension_and_mime(client, db):
    for name, data, mime in [
        ("resume.docx", b"PK\x03\x04", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("resume.pdf", PDF_BYTES, "image/png"),
        ("resume.png", PDF_BYTES, "application/pdf"),
    ]:
        r = client.post("/api/candidates", data=CANDIDATE, files={"resume": (name, data, mime)})
        assert r.status_code == 422, name
        assert r.json()["fields"]["resume"] == "Only PDF files are accepted."
    assert db.files == {}


def test_rejects_fake_pdf_by_magic_bytes(client, db):
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf(data=b"MZ\x90\x00 this is an exe"))
    assert r.status_code == 422
    assert r.json()["fields"]["resume"] == "The file is not a valid PDF."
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
    assert r.status_code == 201
    row = db.tables["reviewers"][0]
    assert row["id"] == r.json()["submission_id"]
    assert row["resume_path"].startswith("reviewers/")
    assert row["contribution_description"].startswith("10 years")
    assert row["help_types"] == ["Review resumes", "Run mock interviews"]
    assert db.tables["candidates"] == []


def test_reviewer_requires_contribution_and_resume(client):
    r = client.post("/api/reviewers", data={**REVIEWER, "contribution_description": "   ", "help_types": []})
    assert r.status_code == 422
    assert set(r.json()["fields"]) == {"contribution_description", "help_types", "resume"}


def test_reviewer_help_types_must_be_listed(client, db):
    r = client.post("/api/reviewers", data={**REVIEWER, "help_types": ["Review resumes", "Write my resume"]}, files=pdf())
    assert r.status_code == 422 and "help_types" in r.json()["fields"]
    assert db.tables["reviewers"] == []


def test_old_challenge_wording_rejected(client):
    r = client.post("/api/candidates", data={**CANDIDATE, "job_search_challenge": ["Not able to crack Interviews"]}, files=pdf())
    assert r.status_code == 422 and "job_search_challenge" in r.json()["fields"]


def test_honeypot_blocks_bots(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "website": "http://spam"}, files=pdf())
    assert r.status_code == 400
    assert db.tables["candidates"] == []


def test_rate_limit(client):
    codes = [client.post("/api/reviewers", data=REVIEWER, files=pdf()).status_code for _ in range(6)]
    assert codes == [201] * 5 + [429]


def test_failed_insert_removes_uploaded_file(client, db):
    db.fail_insert = True
    r = client.post("/api/candidates", data=CANDIDATE, files=pdf())
    assert r.status_code == 502
    assert "boom" not in r.text
    assert db.files == {}


def test_single_challenge_still_works(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "job_search_challenge": "Something else"}, files=pdf())
    assert r.status_code == 201
    assert db.tables["candidates"][0]["job_search_challenge"] == ["Something else"]


def test_duplicate_challenges_are_merged(client, db):
    r = client.post("/api/candidates", data={**CANDIDATE, "job_search_challenge": ["Something else", "Something else"]}, files=pdf())
    assert r.status_code == 201
    assert db.tables["candidates"][0]["job_search_challenge"] == ["Something else"]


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
    r = client.post("/api/candidates", data={"email": "asha@gmai.com", "full_name": "Asha", "job_search_challenge": "Something else"},
                    files={"resume": ("r.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 422
    assert r.json()["fields"]["email"].startswith("Did you mean asha@gmail.com?")
    assert db.tables["candidates"] == []


def test_dns_check_rejects_dead_domain(client, db, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "email_dns_check", True)
    monkeypatch.setattr(validation, "domain_accepts_mail", lambda d: d != "dead-domain.org")
    r = client.post("/api/reviewers", data={"email": "x@dead-domain.org", "full_name": "X", "contribution_description": "Hi", "help_types": "Refer candidates"},
                    files={"resume": ("r.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 422 and "can't receive emails" in r.json()["fields"]["email"]
    r = client.post("/api/reviewers", data={"email": "x@good.org", "full_name": "X", "contribution_description": "Hi", "help_types": "Refer candidates"},
                    files={"resume": ("r.pdf", PDF_BYTES, "application/pdf")})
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
