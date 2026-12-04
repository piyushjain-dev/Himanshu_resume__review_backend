"""Errors safe to show to clients, security headers / request-size guard, and a per-IP rate limiter.

The rate limiter is in-memory: fine for one server process. If the API runs as several processes,
move it to a shared store (e.g. Redis).
"""

import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from .config import MAX_RESUME_BYTES, get_settings


class HttpError(Exception):
    def __init__(self, status: int, message: str, fields: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.fields = fields or {}


class ValidationFailed(HttpError):
    def __init__(self, fields: dict[str, str]):
        super().__init__(422, "Please correct the highlighted fields.", fields)


# Resume (10 MB) plus generous room for the text fields and multipart overhead.
MAX_REQUEST_BYTES = MAX_RESUME_BYTES + 512 * 1024


class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        length = request.headers.get("content-length")
        if length is not None:
            if not length.isdigit():
                return JSONResponse({"error": "Invalid request."}, status_code=400)
            if int(length) > MAX_REQUEST_BYTES:
                return JSONResponse(
                    {"error": "The upload is too large. Resumes must be 10 MB or smaller.",
                     "fields": {"resume": "The resume must be 10 MB or smaller."}},
                    status_code=413,
                )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-site")
        return response


def client_ip(request: Request) -> str:
    if get_settings().trust_proxy_headers:
        cf = request.headers.get("cf-connecting-ip")
        if cf:
            return cf.strip()
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def hit(self, key: str, limit: int, window: int) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] > window:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            if len(self._hits) > 50_000:  # crude memory guard
                self._hits = defaultdict(deque, {k: v for k, v in self._hits.items() if v})
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


def submission_rate_limit(request: Request) -> None:
    s = get_settings()
    if not limiter.hit(f"submit:{client_ip(request)}", s.submission_rate_limit, s.submission_rate_window_seconds):
        raise HttpError(429, "Too many submissions. Please try again later.")
