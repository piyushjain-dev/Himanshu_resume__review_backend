"""Test fixtures. Tests never touch the real Google Sheet, Drive or Calendly."""

import os
import tempfile
from typing import Any

# Isolated settings — set before the app (and its settings) are imported.
os.environ.update(
    SHEETS_WEBHOOK_URL="https://script.google.com/macros/s/TEST/exec",
    SHEETS_WEBHOOK_SECRET="test-secret",
    CALENDLY_URL="https://calendly.com/test-host/30min",
    CALENDLY_PERSONAL_ACCESS_TOKEN="",
    WHATSAPP_COMMUNITY_URL="https://chat.whatsapp.com/test",
    INSTAGRAM_URL="https://instagram.com/test",
    ALLOWED_ORIGINS="http://localhost:5173",
    TRUST_PROXY_HEADERS="false",
    EMAIL_DNS_CHECK="false",
    BRIGHTDATA_API_KEY="",  # tests never call Bright Data (it is paid): they use a fake
    REVIEW_PHOTO_DIR=tempfile.mkdtemp(prefix="review-photos-"),
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.config import get_settings  # noqa: E402

get_settings.cache_clear()

from src.main import create_app  # noqa: E402
from src.security import limiter  # noqa: E402
from src.sheets import RESUME, SheetsError  # noqa: E402

PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class FakeSheets:
    """In-memory stand-in for SheetsClient: tabs of rows (column name -> value) plus uploaded files."""

    def __init__(self) -> None:
        self.tabs: dict[str, list[dict[str, Any]]] = {"candidates": [], "reviewers": [], "meetings": [], "reviews": []}
        self.files: dict[str, bytes] = {}
        self.fail = False

    async def aclose(self) -> None:
        pass

    async def upload(self, file, filename, mime):
        if self.fail:
            raise SheetsError("boom")
        self.files[filename] = (file, mime)
        return f"https://drive.google.com/file/{filename}"

    async def append(self, tab, row, *, file=None, filename="", mime="application/pdf", unique=None):
        if self.fail:
            raise SheetsError("boom")
        row = dict(row)
        if file is not None:
            self.files[filename] = (file, mime)
            row = {k: (f"https://drive.google.com/file/{filename}" if v == RESUME else v) for k, v in row.items()}
        for existing in self.tabs[tab]:
            if unique and existing[unique] == row[unique]:
                existing.update(row)
                return {"ok": True}
        self.tabs[tab].append(row)
        return {"ok": True}


    async def mark(self, tab, match, value, cells):
        if self.fail:
            raise SheetsError("boom")
        for row in self.tabs[tab]:
            if str(row.get(match, "")) == value:
                row.update(cells)
                return
        raise SheetsError("row not found")

    async def read(self, tab):
        if self.fail:
            raise SheetsError("boom")
        return [{k: str(v) for k, v in row.items()} for row in self.tabs[tab]]


@pytest.fixture(autouse=True)
def no_linkedin(monkeypatch):
    """Tests never call LinkedIn: the profile lookup finds nothing unless a test says otherwise."""
    import src.reviews

    async def none(url, transport=None):
        return {"photo": ""}

    monkeypatch.setattr(src.reviews, "linkedin_profile", none)


@pytest.fixture
def db():
    return FakeSheets()


@pytest.fixture
def client(db):
    limiter.reset()
    from src.reviews import feed
    feed._data = None
    feed.clear()
    app = create_app()
    app.state.sheets = db
    with TestClient(app) as c:
        yield c

