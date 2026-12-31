import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.chat import router
from app.api.meta_whatsapp_webhook import router as meta_whatsapp_router
from app.api.recommendations import router as recommendations_router
from app.api.stats import router as stats_router
from app.api.twilio_whatsapp_webhook import router as twilio_whatsapp_router
from app.body_limit import BodyLimitMiddleware
from app.config import settings
from app.db import init_db
from app.ui.routes import router as ui_router

# Without this, app.* loggers (e.g. the mock WhatsApp provider) never reach
# the console. Attached directly to the "app" logger, not the root logger —
# uvicorn configures its own root/uvicorn.* logging independently, and
# basicConfig() on root is unreliable relative to that (order-dependent).
# Level is configurable (LOG_LEVEL in .env) — DEBUG additionally logs the
# full AI prompt/context sent on every request, see app/api/chat.py.
_app_logger = logging.getLogger("app")
_app_logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
_app_logger.addHandler(logging.StreamHandler())


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Hotel Concierge Bot",
    lifespan=lifespan,
    # No schema also means no /docs and /redoc.
    openapi_url="/openapi.json" if settings.enable_docs else None,
)

app.add_middleware(BodyLimitMiddleware)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's usual 422, without repeating the input: it can be text that
    is not valid UTF-8 or JSON (which turned the 422 into a 500), or an API key."""
    errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


app.include_router(router)
app.include_router(recommendations_router)
app.include_router(stats_router)
app.include_router(meta_whatsapp_router)
app.include_router(twilio_whatsapp_router)
app.include_router(ui_router)

# Static assets for the browser UI (background images, etc.) — no build
# step/asset pipeline in this repo, so this is a plain file mount rather
# than anything bundler-driven. See app/ui/README.md.
_STATIC_DIR = Path(__file__).parent / "ui" / "static"
_STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

# Private per-hotel branding images (logos, backgrounds) — one subfolder
# per hotel_id, gitignored, synced via deploy/sync-private-data.sh. See
# app/ui/hotel_assets/README.md. mkdir here so a fresh checkout (which has
# no hotel subfolders yet, only the tracked README.md) doesn't crash.
_HOTEL_ASSETS_DIR = Path(__file__).parent / "ui" / "hotel_assets"
_HOTEL_ASSETS_DIR.mkdir(exist_ok=True)
app.mount("/hotel-assets", StaticFiles(directory=_HOTEL_ASSETS_DIR), name="hotel-assets")

# Site-wide private assets (currently just the /about page's photo) — a
# single flat folder, entirely gitignored, synced via
# deploy/sync-private-data.sh. See app/ui/README.md's "About page" section.
_PRIVATE_ASSETS_DIR = Path(__file__).parent / "ui" / "private_assets"
_PRIVATE_ASSETS_DIR.mkdir(exist_ok=True)
app.mount("/private-assets", StaticFiles(directory=_PRIVATE_ASSETS_DIR), name="private-assets")


# Standalone contact page for the NorthStarAI course team ("צוות טל"),
# linked from a QR code on the Demo Day slides. Plain static files with no
# connection to the bot; html=True serves index.html for the folder URL.
_TAL_TEAM_DIR = Path(__file__).parent / "ui" / "tal_team"
app.mount("/northstarai-tal-team", StaticFiles(directory=_TAL_TEAM_DIR, html=True), name="tal-team")

@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
