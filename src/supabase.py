"""Minimal async client for Supabase PostgREST and Storage, using the server secret key.

The secret key bypasses Row Level Security, so this client must only ever run on the server.
"""

from typing import Any
from urllib.parse import quote

import httpx


class SupabaseError(Exception):
    """Raised when Supabase returns an error. The message is for logs only, never for clients."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"Supabase error {status}: {detail[:500]}")
        self.status = status


class SupabaseClient:
    def __init__(self, base_url: str, secret_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"apikey": secret_key, "Authorization": f"Bearer {secret_key}"},
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    @staticmethod
    def _check(resp: httpx.Response) -> httpx.Response:
        if resp.status_code >= 400:
            raise SupabaseError(resp.status_code, resp.text)
        return resp

    # ---------- Database (PostgREST) ----------

    async def insert(self, table: str, row: dict[str, Any]) -> dict[str, Any]:
        resp = self._check(
            await self._http.post(
                f"/rest/v1/{table}", json=row, headers={"Prefer": "return=representation"}
            )
        )
        return resp.json()[0]

    async def upsert(
        self, table: str, row: dict[str, Any], on_conflict: str, *, ignore_duplicates: bool = False
    ) -> list[dict[str, Any]]:
        resolution = "ignore-duplicates" if ignore_duplicates else "merge-duplicates"
        resp = self._check(
            await self._http.post(
                f"/rest/v1/{table}",
                params={"on_conflict": on_conflict},
                json=row,
                headers={"Prefer": f"resolution={resolution},return=representation"},
            )
        )
        return resp.json()

    # ---------- Storage ----------

    async def upload(self, bucket: str, path: str, data: bytes, content_type: str) -> None:
        self._check(
            await self._http.post(
                f"/storage/v1/object/{bucket}/{quote(path)}",
                content=data,
                headers={"Content-Type": content_type, "x-upsert": "false", "Cache-Control": "no-store"},
            )
        )

    async def remove(self, bucket: str, paths: list[str]) -> None:
        self._check(
            await self._http.request("DELETE", f"/storage/v1/object/{bucket}", json={"prefixes": paths})
        )
