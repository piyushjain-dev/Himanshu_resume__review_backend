"""The reviewer's LinkedIn profile photo for review cards, through Bright Data's LinkedIn People Profiles
dataset. One profile is one paid record, so each review is looked up once.
"""

import asyncio
import logging
import re

import httpx

log = logging.getLogger(__name__)

API = "https://api.brightdata.com/datasets/v3"
POLL_SECONDS = 10
MAX_WAIT_SECONDS = 300
MAX_PHOTO_BYTES = 2_000_000
PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class BrightData:
    def __init__(self, api_key: str, dataset_id: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.dataset_id = dataset_id
        self._http = httpx.AsyncClient(
            timeout=90.0, transport=transport, headers={"Authorization": f"Bearer {api_key}"}
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def profile(self, url: str) -> dict | None:
        """The profile record, or None if Bright Data has nothing for it (or fails)."""
        try:
            r = await self._http.post(
                f"{API}/scrape", params={"dataset_id": self.dataset_id, "format": "json", "include_errors": "true"},
                json=[{"url": url}],
            )
            if r.status_code == 202:  # still running after a minute: wait for the snapshot
                data = await self._snapshot(r.json()["snapshot_id"])
            elif r.status_code == 200:
                data = r.json()
            else:
                log.warning("Bright Data answered %s for a profile lookup", r.status_code)
                return None
        except (httpx.HTTPError, ValueError, KeyError):
            log.exception("Bright Data profile lookup failed")
            return None
        record = data[0] if isinstance(data, list) and data else data
        if not isinstance(record, dict) or record.get("error") or not record.get("name"):
            return None
        return record

    async def _snapshot(self, snapshot_id: str) -> list | dict:
        waited = 0
        while waited < MAX_WAIT_SECONDS:
            await asyncio.sleep(POLL_SECONDS)
            waited += POLL_SECONDS
            status = (await self._http.get(f"{API}/progress/{snapshot_id}")).json().get("status")
            if status == "ready":
                return (await self._http.get(f"{API}/snapshot/{snapshot_id}", params={"format": "json"})).json()
            if status == "failed":
                return []
        return []

    async def photo(self, url: str) -> tuple[bytes, str] | None:
        """Download a profile photo: (bytes, file extension), or None. LinkedIn photo links expire, so we keep a copy."""
        if not url.startswith("https://media.licdn.com/"):
            return None
        try:
            async with httpx.AsyncClient(timeout=20.0) as http:
                r = await http.get(url)
        except httpx.HTTPError:
            return None
        kind = r.headers.get("content-type", "").split(";")[0].strip()
        if r.status_code != 200 or kind not in PHOTO_TYPES or not 0 < len(r.content) <= MAX_PHOTO_BYTES:
            return None
        return r.content, PHOTO_TYPES[kind]


def photo_url(record: dict) -> str:
    url = record.get("avatar") or ""
    return "" if record.get("default_avatar") else url
