"""SQLAlchemy 2.x PostgreSQL engine, session factory, and schema initialization."""

from collections.abc import Callable, Generator
import logging
import os
import time
from typing import TypeVar

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

load_dotenv()

logger = logging.getLogger(__name__)

T = TypeVar("T")

DB_CONNECT_TIMEOUT_SECONDS = 5
DB_CONNECT_MAX_RETRIES = 3
DB_CONNECT_RETRY_WAIT_SECONDS = 2.0


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""


def normalize_database_url(raw_url: str) -> str:
    """Validate and normalize a PostgreSQL URL (accepting postgres:// or postgresql://)."""
    url = raw_url.strip()
    if not url:
        raise RuntimeError(
            "Missing required environment variable: DATABASE_URL. "
            "Copy .env.example to .env and set your Neon PostgreSQL connection string."
        )
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://") or url.startswith("postgresql+"):
        return url
    raise ValueError(
        "Unsupported DATABASE_URL scheme. Only PostgreSQL URLs starting with "
        "'postgresql://' or 'postgres://' are supported."
    )


DATABASE_URL = normalize_database_url(os.getenv("DATABASE_URL", ""))

# NullPool ensures no connections remain open between requests so Neon can autosuspend.
engine = create_engine(
    DATABASE_URL,
    poolclass=NullPool,
    pool_pre_ping=True,
    connect_args={"connect_timeout": DB_CONNECT_TIMEOUT_SECONDS},
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


def run_with_db_retry(
    fn: Callable[[], T],
    *,
    operation: str = "database operation",
    on_retry: Callable[[], None] | None = None,
) -> T:
    """Retry transient OperationalError (e.g. Neon cold start) up to 3 times with a 2s wait."""
    max_attempts = DB_CONNECT_MAX_RETRIES + 1
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except OperationalError as exc:
            if on_retry is not None:
                try:
                    on_retry()
                except Exception:
                    pass
            if attempt >= max_attempts:
                logger.error(
                    "Giving up on %s after %s retries due to database connection error: %s",
                    operation,
                    DB_CONNECT_MAX_RETRIES,
                    exc,
                )
                raise
            logger.warning(
                "Database connection failed during %s (attempt %s/%s); retrying in %.0fs: %s",
                operation,
                attempt,
                max_attempts,
                DB_CONNECT_RETRY_WAIT_SECONDS,
                exc,
            )
            time.sleep(DB_CONNECT_RETRY_WAIT_SECONDS)
    raise AssertionError("Unreachable")


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and ensure it is closed after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_completion_notified_column() -> None:
    """Safely add daily_logs.completion_notified and mark pre-today rows as notified."""
    from app.timeutils import today_ist

    today = today_ist()
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE daily_logs "
                "ADD COLUMN IF NOT EXISTS completion_notified BOOLEAN NOT NULL DEFAULT FALSE"
            )
        )
        conn.execute(
            text(
                "UPDATE daily_logs "
                "SET completion_notified = TRUE "
                "WHERE log_date < :today AND completion_notified = FALSE"
            ),
            {"today": today},
        )


def ensure_last_checked_at_column() -> None:
    """Safely add users.last_checked_at for fair oldest-first Codeforces polling."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE users "
                "ADD COLUMN IF NOT EXISTS last_checked_at TIMESTAMPTZ"
            )
        )


def ensure_system_state_table() -> None:
    """Safely create the system_state table for admin alerts and tick health tracking."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS system_state ("
                "key VARCHAR(64) PRIMARY KEY, "
                "value TEXT NOT NULL DEFAULT '', "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
                ")"
            )
        )


def ensure_notifications_sent_table() -> None:
    """Safely create the notifications_sent deduplication table and cleanup index."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS notifications_sent ("
                "id SERIAL PRIMARY KEY, "
                "telegram_chat_id BIGINT NOT NULL, "
                "kind VARCHAR(64) NOT NULL, "
                "period_key VARCHAR(32) NOT NULL, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
                "CONSTRAINT uq_notifications_sent_chat_kind_period "
                "UNIQUE (telegram_chat_id, kind, period_key)"
                ")"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_notifications_sent_created_at "
                "ON notifications_sent (created_at)"
            )
        )


def init_db() -> None:
    """Register all ORM models and create missing database tables."""
    import app.models  # noqa: F401 - ensure models are registered on Base.metadata

    Base.metadata.create_all(bind=engine)
    ensure_completion_notified_column()
    ensure_last_checked_at_column()
    ensure_system_state_table()
    ensure_notifications_sent_table()
