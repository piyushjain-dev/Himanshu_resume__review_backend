"""Test fixtures. Tests never touch the real Supabase project or Calendly."""

import os
import uuid
from typing import Any

# Isolated settings — set before the app (and its settings) are imported.
os.environ.update(
    SUPABASE_URL="https://test-project.supabase.co",
    SUPABASE_SECRET_KEY="sb_secret_test",
    CALENDLY_URL="https://calendly.com/test-host/30min",
    CALENDLY_PERSONAL_ACCESS_TOKEN="",
    WHATSAPP_COMMUNITY_URL="https://chat.whatsapp.com/test",
    INSTAGRAM_URL="https://instagram.com/test",
    ALLOWED_ORIGINS="http://localhost:5173",
    TRUST_PROXY_HEADERS="false",
    CALENDLY_SYNC_INTERVAL_SECONDS="0",
    EMAIL_DNS_CHECK="false",
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.config import get_settings  # noqa: E402

get_settings.cache_clear()

from src.main import create_app  # noqa: E402
from src.security import limiter  # noqa: E402
from src.supabase import SupabaseError  # noqa: E402

PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class FakeSupabase:
    """In-memory stand-in for SupabaseClient with the same async interface."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "candidates": [], "reviewers": [], "meetings": [],
        }
        self.files: dict[str, bytes] = {}
        self.fail_insert = False

    async def aclose(self) -> None:
        pass

    async def insert(self, table, row):
        if self.fail_insert:
            raise SupabaseError(500, "boom")
        row = {"created_at": "2026-12-02T00:00:00Z", **row}
        self.tables[table].append(row)
        return row

    async def upsert(self, table, row, on_conflict, *, ignore_duplicates=False):
        for existing in self.tables[table]:
            if existing[on_conflict] == row[on_conflict]:
                if ignore_duplicates:
                    return []
                existing.update(row)
                existing["updated_at"] = "later"
                return [existing]
        new = {"id": str(uuid.uuid4()), **row}
        self.tables[table].append(new)
        return [new]

    async def upload(self, bucket, path, data, content_type):
        assert bucket == "resumes" and content_type == "application/pdf"
        self.files[path] = data

    async def remove(self, bucket, paths):
        for p in paths:
            self.files.pop(p, None)



@pytest.fixture
def db():
    return FakeSupabase()


@pytest.fixture
def client(db):
    limiter.reset()
    app = create_app()
    app.state.supabase = db
    with TestClient(app) as c:
        yield c

