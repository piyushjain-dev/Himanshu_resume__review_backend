"""Application settings, read from environment variables (and backend/.env in development)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent

MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB
RESUME_BUCKET = "resumes"

JOB_SEARCH_CHALLENGES = (
    "Finding relevant jobs",
    "No response from recruiters",
    "Cracking interviews",
    "Tracking applications",
    "Resume not shortlisted",
    "Something else",
)

REVIEWER_HELP_OPTIONS = (
    "Review resumes",
    "Run mock interviews",
    "Refer candidates",
    "Share career advice",
)

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    supabase_url: str
    supabase_secret_key: str

    calendly_url: str = ""
    calendly_personal_access_token: str = ""
    # Pull bookings from the Calendly API every N seconds (0 = off): picks up cancellations and reschedules.
    calendly_sync_interval_seconds: int = 120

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
    def supabase_base(self) -> str:
        return self.supabase_url.rstrip("/")

    @property
    def allowed_origin_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
