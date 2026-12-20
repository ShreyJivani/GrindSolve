"""Atomic claim/release deduplication ledger for scheduled Telegram notifications."""

from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import DailyLog, NotificationSent

logger = logging.getLogger(__name__)

SKIP_REMINDER_STATUSES: frozenset[str] = frozenset({"COMPLETED", "MISSED", "FROZEN"})
DEFAULT_RETENTION_DAYS = 60


def should_skip_reminders(daily_log: DailyLog | None) -> bool:
    """Single check for statuses that must never receive reminders (incl. future FROZEN)."""
    if daily_log is None:
        return False
    return (daily_log.status or "") in SKIP_REMINDER_STATUSES


def reminder_slot_kind(
    now_minutes: int,
    start_minute: int,
    interval_minutes: int,
) -> str:
    """Return deterministic slot kind (e.g. 'reminder_1', 'reminder_2') for a day's interval."""
    safe_interval = max(1, int(interval_minutes))
    elapsed = max(0, int(now_minutes) - int(start_minute))
    slot = (elapsed // safe_interval) + 1
    return f"reminder_{slot}"


def claim_notification(
    chat_id: int,
    kind: str,
    period_key: str,
    *,
    db: Session | None = None,
) -> bool:
    """Atomically insert a claim row before sending a scheduled notification.

    Returns True ONLY if this call created the row (safe to send).
    Returns False if already claimed OR on any DB error (never send on DB failure).
    """
    clean_kind = str(kind)[:64]
    clean_period = str(period_key)[:32]

    def _do_claim(session: Session, *, commit: bool) -> bool:
        stmt = (
            pg_insert(NotificationSent)
            .values(
                telegram_chat_id=int(chat_id),
                kind=clean_kind,
                period_key=clean_period,
                created_at=datetime.now(timezone.utc),
            )
            .on_conflict_do_nothing(constraint="uq_notifications_sent_chat_kind_period")
            .returning(NotificationSent.id)
        )
        inserted_id = session.scalar(stmt)
        if commit:
            session.commit()
        return inserted_id is not None

    try:
        if db is not None:
            return _do_claim(db, commit=False)
        with SessionLocal() as own_db:
            return _do_claim(own_db, commit=True)
    except Exception:
        logger.exception(
            "Failed claiming notification chat_id=%s kind=%s period=%s; skipping send.",
            chat_id,
            clean_kind,
            clean_period,
        )
        return False


def release_notification(
    chat_id: int,
    kind: str,
    period_key: str,
    *,
    db: Session | None = None,
) -> bool:
    """Delete a claim row after a temporary (non-403) send failure so the next tick retries."""
    clean_kind = str(kind)[:64]
    clean_period = str(period_key)[:32]

    def _do_release(session: Session, *, commit: bool) -> bool:
        stmt = delete(NotificationSent).where(
            NotificationSent.telegram_chat_id == int(chat_id),
            NotificationSent.kind == clean_kind,
            NotificationSent.period_key == clean_period,
        )
        result = session.execute(stmt)
        if commit:
            session.commit()
        return (result.rowcount or 0) > 0

    try:
        if db is not None:
            return _do_release(db, commit=False)
        with SessionLocal() as own_db:
            return _do_release(own_db, commit=True)
    except Exception:
        logger.exception(
            "Failed releasing notification claim chat_id=%s kind=%s period=%s",
            chat_id,
            clean_kind,
            clean_period,
        )
        return False


def cleanup_old_notifications(
    days: int = DEFAULT_RETENTION_DAYS,
    *,
    now_utc: datetime | None = None,
    db: Session | None = None,
) -> int:
    """Delete notifications_sent rows older than `days` (default 60)."""
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    cutoff = ref - timedelta(days=max(1, int(days)))

    def _do_cleanup(session: Session, *, commit: bool) -> int:
        res = session.execute(
            delete(NotificationSent).where(NotificationSent.created_at < cutoff)
        )
        if commit:
            session.commit()
        return int(res.rowcount or 0)

    try:
        if db is not None:
            return _do_cleanup(db, commit=False)
        with SessionLocal() as own_db:
            return _do_cleanup(own_db, commit=True)
    except Exception:
        logger.exception("Failed cleaning up old notifications_sent rows")
        return 0
