"""Saves rows to the Google Sheet (tabs: candidates, reviewers, meetings, reviews) and resumes (PDF/DOCX) to the
Drive folder, and reads the reviews tab back for the public reviews page.

The backend never talks to Google directly: it calls a small Google Apps Script web app
(apps_script/Code.gs) that runs as the sheet's owner. A shared secret proves the call is ours.
"""

import base64
import hashlib
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

RESUME = "{{resume}}"  # placeholder cell the script replaces with the uploaded file's Drive link
SHEET_TZ = ZoneInfo("Asia/Kolkata")


class SheetsError(Exception):
    """The Apps Script call failed. The message is for logs only, never for clients."""


def cell(value: Any) -> str:
    """Plain text for a sheet cell. Lists become comma-separated; anything Sheets would read as a
    formula (=, +, -, @) is prefixed with ' so user input can never run as a formula."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value)
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def sheet_time(value: datetime | str | None = None) -> str:
    """A readable India time, e.g. '06 Dec 2026, 2:05 PM'. Defaults to now."""
    if value is None:
        dt = datetime.now(SHEET_TZ)
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(SHEET_TZ)
    else:
        dt = value.astimezone(SHEET_TZ)
    return dt.strftime("%d %b %Y, %I:%M %p").replace(", 0", ", ")


class SheetsClient:
    def __init__(self, url: str, secret: str, transport: httpx.AsyncBaseTransport | None = None):
        self.url = url
        self.secret = secret
        # Apps Script answers a POST with a redirect to the result, so redirects must be followed.
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(90.0, connect=10.0), follow_redirects=True, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def upload(self, file: bytes, filename: str, mime: str) -> str:
        """Save a resume in the Drive folder (no sheet row) and return its Drive link."""
        data = await self._call({
            "secret": self.secret, "action": "upload",
            "file": _file(file, filename, mime),
        })
        url = data.get("resume_url") or ""
        if not url.startswith("https://"):
            raise SheetsError(f"Apps Script upload returned no link: {str(data)[:200]}")
        return url

    async def read(self, tab: str) -> list[dict[str, str]]:
        """All rows of a tab as {header: text shown in the cell}. The script only allows tabs meant to be public."""
        data = await self._call({"secret": self.secret, "action": "list", "tab": tab})
        headers = [str(h) for h in data.get("headers") or []]
        rows = data.get("rows") or []
        return [dict(zip(headers, (str(c) for c in r))) for r in rows if isinstance(r, list)]

    async def mark(self, tab: str, match: str, value: str, cells: dict[str, Any]) -> None:
        """Fill some cells of the row whose `match` column holds `value` (other cells are kept)."""
        await self._call({
            "secret": self.secret, "action": "mark", "tab": tab, "match": match, "value": value,
            "set": {k: cell(v) for k, v in cells.items()},
        })

    async def _call(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._http.post(self.url, json=body)
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SheetsError(f"Apps Script call failed: {exc!r}") from exc
        if resp.status_code >= 400 or not isinstance(data, dict) or not data.get("ok"):
            raise SheetsError(f"Apps Script error {resp.status_code}: {str(data)[:300]}")
        return data

    async def append(
        self,
        tab: str,
        row: dict[str, Any],
        *,
        file: bytes | None = None,
        filename: str = "",
        mime: str = "application/pdf",
        unique: str | None = None,
    ) -> dict[str, Any]:
        """Add one row under the headers (the row's keys). The tab and header row are created on first use.
        With `unique`, a row whose `unique` column already holds the same value is updated instead."""
        body: dict[str, Any] = {
            "secret": self.secret,
            "tab": tab,
            "headers": list(row),
            "values": [v if v == RESUME else cell(v) for v in row.values()],
        }
        if unique:
            body["unique"] = unique
        if file is not None:
            body["file"] = _file(file, filename, mime)
        return await self._call(body)


def _file(data: bytes, filename: str, mime: str) -> dict[str, str]:
    """A file for the script. `sha256` (the same for the same file, whatever its name) lets the script reuse a
    resume that is already in Drive instead of saving it twice."""
    return {"name": filename, "mime": mime, "data": base64.b64encode(data).decode(), "sha256": hashlib.sha256(data).hexdigest()}
