"""FastAPI application entrypoint, health check, Telegram webhook, and /tick endpoint."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hmac
import logging
import threading
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from telegram import Update

from app.bot import build_application
from app.config import PUBLIC_URL, TICK_SECRET, WEBHOOK_SECRET, settings  # noqa: F401
from app.database import SessionLocal, init_db
from app.tick import run_tick

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_tick_lock = threading.Lock()


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Initialize DB, Telegram Application, and optional webhook on startup."""
    init_db()

    tg_app = build_application(force_ipv4=False)
    fastapi_app.state.tg_app = tg_app

    await tg_app.initialize()
    await tg_app.start()

    if PUBLIC_URL and WEBHOOK_SECRET:
        webhook_url = f"{PUBLIC_URL}/webhook"
        try:
            ok = await tg_app.bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET)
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


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness check endpoint."""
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


def _run_tick_sync() -> dict[str, int]:
    """Open a DB session inside the worker thread and execute one tick."""
    with SessionLocal() as db:
        return run_tick(db, dry_run_messages=False)


@app.post("/tick")
async def tick(
    x_cron_secret: str | None = Header(default=None, alias="X-CRON-SECRET"),
) -> dict[str, Any]:
    """Run one stateless rollover/polling/reminder tick when authorized."""
    if (
        not TICK_SECRET
        or not x_cron_secret
        or not hmac.compare_digest(x_cron_secret, TICK_SECRET)
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

    if not _tick_lock.acquire(blocking=False):
        return {"status": "busy"}

    try:
        summary = await asyncio.to_thread(_run_tick_sync)
        return {"status": "ok", **summary}
    finally:
        _tick_lock.release()
