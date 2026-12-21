"""Application settings, read from environment variables (and backend/.env in development)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent

MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB

# Candidate form: one role and one challenge (each also allows "Other" with free text).
CANDIDATE_ROLES = ("Software Engineer", "QA", "DevOps", "Product", "Manager", "IC")
JOB_SEARCH_CHALLENGES = (
    "Finding the relevant jobs",
    "No response from recruiters",
    "Not able to crack interviews",
    "Not able to track applications",
)

# Reviewer form
REVIEWER_AREAS = ("Engineering", "Product", "Design", "Data", "Sales", "Marketing", "Operations", "HR")
EXPERIENCE_OPTIONS = ("1–2 years", "3–5 years", "6–10 years", "10+ years")

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Google Apps Script web app that writes to the Google Sheet and the resume Drive folder.
    sheets_webhook_url: str
    sheets_webhook_secret: str

    calendly_url: str = ""
    calendly_personal_access_token: str = ""
    # How often (seconds) the meetings tab is checked against Calendly for cancellations and reschedules. 0 = off.
    meeting_sync_seconds: int = 60

    # Bright Data's LinkedIn People Profiles dataset: photo, role and experience for review cards. Empty = off.
    brightdata_api_key: str = ""
    brightdata_dataset_id: str = "gd_l1viktl72bvl7bjuj0"
    # Seconds between checks for reviews whose LinkedIn data hasn't been looked up yet. 0 = only new reviews.
    review_lookup_seconds: int = 600
    # Where the reviewers' LinkedIn photos are kept (LinkedIn's own photo links expire).
    review_photo_dir: str = str(BACKEND_DIR / "data" / "review-photos")

    whatsapp_community_url: str = ""
    instagram_url: str = ""

    allowed_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    trust_proxy_headers: bool = False
    # Reject emails whose domain doesn't exist / can't receive mail (DNS lookup).
    email_dns_check: bool = True

    # Rate limits (per client IP)
    submission_rate_limit: int = 5
    submission_rate_window_seconds: int = 600

    @property
    def allowed_origin_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
