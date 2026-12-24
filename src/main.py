"""FastAPI application entry point.  Run: uv run uvicorn src.main:app --reload --port 8787"""

import asyncio
from pathlib import Path
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import get_settings
from .booking import SlotService
from .calendly import CalendlyClient
from . import reviews
from .linkedin_data import BrightData
from .meeting_messages import MeetingMessenger
from .meeting_sync import MeetingSync
from .routes import router
from .security import HttpError, SecurityMiddleware
from .sheets import SheetsClient
from .whatsapp import WhatsAppClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # don't log every outbound request
log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not getattr(app.state, "sheets", None):
        app.state.sheets = SheetsClient(settings.sheets_webhook_url, settings.sheets_webhook_secret)
    if settings.calendly_personal_access_token and not getattr(app.state, "calendly", None):
        app.state.calendly = CalendlyClient(settings.calendly_personal_access_token)
        app.state.slots = SlotService(app.state.calendly, settings.calendly_url)
    sync_task = None
    if getattr(app.state, "slots", None) and settings.meeting_sync_seconds > 0:
        sync = MeetingSync(app.state.slots, app.state.sheets)
        sync_task = asyncio.create_task(sync.run_forever(settings.meeting_sync_seconds))
    lookup_task = None
    if settings.brightdata_api_key and not getattr(app.state, "brightdata", None):
        app.state.brightdata = BrightData(settings.brightdata_api_key, settings.brightdata_dataset_id)
        if settings.review_lookup_seconds > 0:
            lookup_task = asyncio.create_task(reviews.look_up_forever(
                app.state.sheets, app.state.brightdata, Path(settings.review_photo_dir), settings.review_lookup_seconds))
    wa_task = None
    if settings.whatsapp_gateway_url and not getattr(app.state, "messenger", None):
        app.state.whatsapp = WhatsAppClient(
            settings.whatsapp_gateway_url, settings.whatsapp_gateway_auth, settings.whatsapp_device_id)
        app.state.messenger = MeetingMessenger(app.state.sheets, app.state.whatsapp, settings.whatsapp_reminder_minutes)
        if settings.whatsapp_check_seconds > 0:
            wa_task = asyncio.create_task(app.state.messenger.run_forever(settings.whatsapp_check_seconds))
    yield
    if wa_task:
        wa_task.cancel()
    if getattr(app.state, "whatsapp", None):
        await app.state.whatsapp.aclose()
    if sync_task:
        sync_task.cancel()
    if lookup_task:
        lookup_task.cancel()
    if getattr(app.state, "brightdata", None):
        await app.state.brightdata.aclose()
    if getattr(app.state, "calendly", None):
        await app.state.calendly.aclose()
    await app.state.sheets.aclose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Resume Review Portal API",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    app.add_middleware(SecurityMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origin_list,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
        max_age=600,
    )

    app.include_router(router)

    @app.exception_handler(HttpError)
    async def http_error(_: Request, exc: HttpError):
        body: dict = {"error": exc.message}
        if exc.fields:
            body["fields"] = exc.fields
        return JSONResponse(body, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def request_validation(_: Request, exc: RequestValidationError):
        fields = {}
        for err in exc.errors():
            loc = [str(p) for p in err.get("loc", []) if p not in ("body", "query", "path")]
            if loc:
                fields[loc[-1]] = "Invalid value."
        return JSONResponse({"error": "Invalid request.", "fields": fields}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def starlette_http(_: Request, exc: StarletteHTTPException):
        message = {404: "Not found", 405: "Method not allowed"}.get(exc.status_code, "Request failed")
        return JSONResponse({"error": message}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        log.exception("Unhandled error", exc_info=exc)
        return JSONResponse({"error": "Something went wrong. Please try again."}, status_code=500)

    return app


app = create_app()
