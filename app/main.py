"""FastAPI application entrypoint, health check, and /tick endpoint."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hmac
import threading
from typing import Any

from fastapi import FastAPI, Header, HTTPException

from app.config import TICK_SECRET, settings  # noqa: F401 - validate required env vars on startup
from app.database import SessionLocal, init_db
from app.tick import run_tick

_tick_lock = threading.Lock()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize database tables on application startup."""
    init_db()
    yield


app = FastAPI(
    title="GrindSolve - Codeforces Streak & Accountability Bot",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness check endpoint."""
    return {"status": "ok"}


def _run_tick_sync() -> dict[str, int]:
    """Open a DB session inside the worker thread and execute one tick."""
    with SessionLocal() as db:
        return run_tick(db, dry_run_messages=True)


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
