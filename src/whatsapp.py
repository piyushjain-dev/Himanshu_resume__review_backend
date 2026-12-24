"""Sends WhatsApp messages from our own WhatsApp number through GOWA, a self-hosted WhatsApp Web gateway
(github.com/aldinokemal/go-whatsapp-web-multidevice) running next to the backend on the same machine.

The number is linked to the gateway once, like WhatsApp Web (Linked devices), and the gateway keeps that session.
"""

import logging

import httpx

log = logging.getLogger(__name__)


class WhatsAppError(Exception):
    """The message could not be sent now (gateway down, not logged in, ...): try again later."""


class NotOnWhatsApp(WhatsAppError):
    """The number has no WhatsApp account: trying again won't help."""


class WhatsAppClient:
    def __init__(self, url: str, auth: str = "", device_id: str = "", transport: httpx.AsyncBaseTransport | None = None):
        user, _, password = auth.partition(":")
        self.device_id = device_id
        self._http = httpx.AsyncClient(
            base_url=url.rstrip("/"),
            auth=(user, password) if auth else None,
            headers={"X-Device-Id": device_id} if device_id else {},
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def send_text(self, phone: str, text: str) -> str:
        """Send `text` to `phone` (digits with country code, e.g. 919876543210). Returns the message ID."""
        try:
            resp = await self._http.post("/send/message", json={"phone": f"{phone}@s.whatsapp.net", "message": text})
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise WhatsAppError(f"WhatsApp gateway unreachable: {exc!r}") from exc
        if resp.status_code == 400 and "INVALID_JID" in str(data):
            raise NotOnWhatsApp(f"{phone[:4]}… is not on WhatsApp")
        if resp.status_code >= 400 or not isinstance(data, dict) or data.get("code") != "SUCCESS":
            raise WhatsAppError(f"WhatsApp gateway error {resp.status_code}: {str(data)[:200]}")
        return str((data.get("results") or {}).get("message_id") or "")

    async def connected(self) -> bool:
        """Whether our number is linked and online in the gateway."""
        try:
            resp = await self._http.get(f"/devices/{self.device_id}/status")
            results = resp.json().get("results") or {}
        except (httpx.HTTPError, ValueError, AttributeError):
            return False
        return bool(results.get("is_logged_in") and results.get("is_connected"))
