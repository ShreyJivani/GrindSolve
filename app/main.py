"""FastAPI application entrypoint, health check, Telegram webhook, and /tick endpoint."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
import hmac
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError
from telegram import BotCommand, MenuButtonCommands, Update

from app.admin import api_router as admin_api_router, page_router as admin_page_router
from app.admin_alerts import send_admin_alert
from app.bot import build_application
from app.config import PUBLIC_URL, TICK_SECRET, WEBHOOK_SECRET, settings  # noqa: F401
from app.database import (
    SessionLocal,
    ensure_completion_notified_column,
    ensure_last_checked_at_column,
    ensure_notifications_sent_table,
    ensure_system_state_table,
    init_db,
    run_with_db_retry,
)  # noqa: F401
from app.stats import get_stats
from app.tick import run_tick
from app.timeutils import IST, now_ist as current_now_ist


def _configure_logging() -> None:
    """Ensure app INFO summaries and exception tracebacks emit even under uvicorn."""
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
    elif root_logger.level > logging.INFO or root_logger.level == logging.NOTSET:
        root_logger.setLevel(logging.INFO)
    logging.getLogger("app").setLevel(logging.INFO)


_configure_logging()
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_tick_lock = threading.Lock()
_active_tick_thread: threading.Thread | None = None
_rollover_pending_flag = False
_stats_cache_lock = threading.Lock()
_stats_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_STATS_CACHE_TTL_SECONDS = 60.0
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,24}\Z")
BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Initialize Telegram Application, run safe idempotent migrations, and optional webhook."""
    try:
        await asyncio.to_thread(ensure_completion_notified_column)
        await asyncio.to_thread(ensure_last_checked_at_column)
        await asyncio.to_thread(ensure_system_state_table)
        await asyncio.to_thread(ensure_notifications_sent_table)
    except Exception as exc:
        logger.warning(
            "Startup migration failed (%s)",
            type(exc).__name__,
        )

    tg_app = build_application(force_ipv4=False)
    fastapi_app.state.tg_app = tg_app

    await tg_app.initialize()
    await tg_app.start()

    if settings.telegram_bot_token and getattr(tg_app, "bot", None) is not None:
        commands = [
            BotCommand("menu", "Open the main menu"),
            BotCommand("streak", "My streak and progress"),
            BotCommand("recommend", "Get a problem to solve"),
            BotCommand("leaderboard", "Top 10 streaks"),
            BotCommand("contests", "Upcoming contests"),
            BotCommand("settings", "Reminders, goal, and rules"),
            BotCommand("help", "How the bot works"),
        ]
        try:
            await tg_app.bot.set_my_commands(commands)
        except Exception as exc:
            logger.warning("Failed to set Telegram bot commands (%s)", type(exc).__name__)

        try:
            await tg_app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        except Exception as exc:
            logger.warning("Failed to set Telegram chat menu button (%s)", type(exc).__name__)

        try:
            await tg_app.bot.set_my_short_description(
                short_description="Daily Codeforces streak tracker with reminders, buddy alerts and stats."
            )
        except Exception as exc:
            logger.warning("Failed to set Telegram short description (%s)", type(exc).__name__)

        try:
            await tg_app.bot.set_my_description(
                description=(
                    "GrindSolve keeps your Codeforces streak alive: it checks your solves automatically, "
                    "reminds you before the day ends, alerts your buddy if you miss, recommends problems "
                    "and shows your stats. Send /start to begin."
                )
            )
        except Exception as exc:
            logger.warning("Failed to set Telegram description (%s)", type(exc).__name__)

    if PUBLIC_URL and WEBHOOK_SECRET:
        webhook_url = f"{PUBLIC_URL}/webhook"
        try:
            ok = await tg_app.bot.set_webhook(
                url=webhook_url,
                secret_token=WEBHOOK_SECRET,
                allowed_updates=["message", "callback_query"],
            )
            if ok:
                logger.info("Telegram webhook registered at %s", webhook_url)
            else:
                logger.warning("Telegram set_webhook returned False for %s", webhook_url)
        except Exception as exc:
            logger.warning("Failed to set Telegram webhook (%s)", type(exc).__name__)
    else:
        logger.info("PUBLIC_URL or WEBHOOK_SECRET not set; skipping set_webhook.")

    try:
        yield
    finally:
        await tg_app.stop()
        await tg_app.shutdown()


app = FastAPI(
    title="GrindSolve - Codeforces Streak & Accountability Bot",
    lifespan=lifespan,
)


@app.middleware("http")
async def admin_noindex_header(request: Request, call_next: Any) -> Any:
    """Attach X-Robots-Tag: noindex to all admin panel, auth, API, and static admin responses."""
    response = await call_next(request)
    path = request.url.path
    if (
        path == "/admin"
        or path.startswith("/admin/")
        or path.startswith("/api/admin/")
        or path.startswith("/static/admin/")
    ):
        response.headers["X-Robots-Tag"] = "noindex"
        if path == "/admin" or path.startswith("/admin/") or path.startswith("/api/admin/"):
            response.headers.setdefault("Cache-Control", "no-store")
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(admin_page_router)
app.include_router(admin_api_router)


@app.api_route("/", methods=["GET", "HEAD"])
def index(request: Request) -> Response:
    """Serve the single-page PWA dashboard (empty 200 for HEAD uptime checks)."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html")
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


@app.get("/manifest.json")
def manifest() -> FileResponse:
    """Serve the PWA web app manifest."""
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker() -> FileResponse:
    """Serve the service worker from root scope so it can control the whole site."""
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


@app.api_route("/health", methods=["GET", "HEAD"], response_model=None)
def health(request: Request) -> Response | dict[str, str]:
    """Liveness check endpoint (no DB access; empty 200 for HEAD uptime checks)."""
    if request.method == "HEAD":
        return Response(status_code=200)
    return {"status": "ok"}


@app.post("/webhook")
async def webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
) -> dict[str, bool]:
    """Receive Telegram webhook updates and dispatch them to the bot Application."""
    if (
        not WEBHOOK_SECRET
        or not x_telegram_bot_api_secret_token
        or not hmac.compare_digest(x_telegram_bot_api_secret_token, WEBHOOK_SECRET)
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        payload = await request.json()
        tg_app = request.app.state.tg_app
        update = Update.de_json(payload, tg_app.bot)
        if update is not None:
            await tg_app.process_update(update)
    except Exception as exc:
        logger.warning("Error handling Telegram webhook update (%s)", type(exc).__name__)

    return {"ok": True}


def _run_tick_sync() -> dict[str, Any]:
    """Open a DB session inside the worker thread and execute one tick."""
    global _rollover_pending_flag
    with SessionLocal() as db:
        result = run_tick(db, dry_run_messages=False)
    _rollover_pending_flag = bool(result.get("rollover_pending", 0) > 0)
    return result


def _run_tick_worker() -> None:
    """Run one tick in the background, logging full tracebacks on error, always releasing the lock."""
    try:
        _run_tick_sync()
    except OperationalError:
        logger.exception("Database error during background /tick execution")
        try:
            send_admin_alert(
                "db_down",
                "Database could not be reached after cold-start retries.",
                db=None,
                use_db_cooldown=False,
            )
        except Exception:
            pass
    except Exception as exc:
        logger.exception("Unhandled error during background /tick execution")
        try:
            send_admin_alert(
                "tick_error",
                f"/tick raised an unexpected error ({type(exc).__name__}).",
                db=None,
                use_db_cooldown=True,
            )
        except Exception:
            pass
    finally:
        _tick_lock.release()


def _wait_for_tick(timeout: float = 10.0) -> bool:
    """Wait for the most recently spawned background tick thread (for deterministic tests)."""
    thread = _active_tick_thread
    if thread is None:
        return True
    thread.join(timeout=timeout)
    return not thread.is_alive()


def _is_tick_quiet_hours(dt: datetime) -> bool:
    """Return True when IST time is outside 09:00-23:59, 00:00-00:15, and rollover retries (<06:00)."""
    ist_dt = dt.astimezone(IST) if dt.tzinfo is not None else dt.replace(tzinfo=IST)
    minute_of_day = ist_dt.hour * 60 + ist_dt.minute
    in_daytime = (9 * 60) <= minute_of_day <= (23 * 60 + 59)
    in_rollover_window = 0 <= minute_of_day <= 15
    in_rollover_retry = _rollover_pending_flag and (16 <= minute_of_day <= 6 * 60 + 15)
    return not (in_daytime or in_rollover_window or in_rollover_retry)


@app.post("/tick", response_model=None)
async def tick(
    x_cron_secret: str | None = Header(default=None, alias="X-CRON-SECRET"),
) -> PlainTextResponse | JSONResponse:
    """Validate cron secret, skip quiet hours without touching DB, else run tick in background."""
    global _active_tick_thread

    if (
        not TICK_SECRET
        or not x_cron_secret
        or not hmac.compare_digest(x_cron_secret, TICK_SECRET)
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

    now = current_now_ist()
    if _is_tick_quiet_hours(now):
        logger.info("Tick skipped: quiet hours (%s IST).", now.strftime("%H:%M"))
        return JSONResponse({"status": "skipped", "reason": "quiet hours"})

    if not _tick_lock.acquire(blocking=False):
        logger.info("Tick skipped: another tick is already running.")
        return PlainTextResponse("ok")

    try:
        worker = threading.Thread(
            target=_run_tick_worker,
            name="grindsolve-tick",
            daemon=True,
        )
        _active_tick_thread = worker
        worker.start()
    except Exception:
        _active_tick_thread = None
        _tick_lock.release()
        logger.exception("Failed to start background /tick thread")
        raise

    return PlainTextResponse("ok")


def _get_stats_sync(cf_handle: str) -> dict[str, Any] | None:
    """Open a DB session inside the worker thread and fetch public user stats with retry."""
    def _fetch() -> dict[str, Any] | None:
        with SessionLocal() as db:
            return get_stats(db, cf_handle)

    return run_with_db_retry(_fetch, operation="get_stats")


@app.get("/api/stats/{cf_handle}")
async def api_stats(cf_handle: str) -> JSONResponse:
    """Return read-only user stats JSON with a 60-second in-memory cache."""
    headers = {"Cache-Control": "no-store"}
    if not _HANDLE_RE.fullmatch(cf_handle):
        return JSONResponse(status_code=400, content={"error": "invalid handle"}, headers=headers)

    cache_key = cf_handle.lower()
    now = time.monotonic()
    with _stats_cache_lock:
        cached = _stats_cache.get(cache_key)
        if cached is not None and now < cached[0]:
            return JSONResponse(content=cached[1], headers=headers)

    data = await asyncio.to_thread(_get_stats_sync, cf_handle)
    if data is None:
        return JSONResponse(status_code=404, content={"error": "not found"}, headers=headers)

    with _stats_cache_lock:
        if len(_stats_cache) > 500:
            expired = [k for k, (exp, _) in _stats_cache.items() if exp <= now]
            for k in expired:
                del _stats_cache[k]
        _stats_cache[cache_key] = (now + _STATS_CACHE_TTL_SECONDS, data)

    return JSONResponse(content=data, headers=headers)
