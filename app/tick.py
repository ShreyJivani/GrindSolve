"""Stateless daily tick state machine for rollover and IST reminders."""

from datetime import datetime, time, timedelta
import logging
import time as time_mod

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import (
    FINAL_CALL_HOUR_IST,
    REMINDER_INTERVAL_MINUTES,
    REMINDER_START_HOUR_IST,
    ROLLOVER_HOUR_IST,
    ROLLOVER_MINUTE_IST,
)
from app.models import DailyLog, User
from app.poller import poll_user
from app.timeutils import IST, now_ist as current_now_ist

logger = logging.getLogger(__name__)

POLL_DELAY_SECONDS = 2.1


def _get_active_users(db: Session) -> list[User]:
    """Return active registered users ordered deterministically by chat ID."""
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True), User.cf_handle.is_not(None))
            .order_by(User.telegram_chat_id)
        )
    )


def _record_message(chat_id: int, text: str, dry_run_messages: bool) -> None:
    """Log outgoing messages in dry-run mode without sending to Telegram."""
    if dry_run_messages:
        logger.info("[DRY RUN] chat_id=%s | %s", chat_id, text)


def _to_ist(dt: datetime) -> datetime:
    """Return a timezone-aware IST datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def run_tick(
    db: Session,
    now_ist: datetime | None = None,
    dry_run_messages: bool = True,
) -> dict[str, int]:
    """Run one stateless rollover + daily polling/reminder tick in IST."""
    current_ist = current_now_ist() if now_ist is None else _to_ist(now_ist)

    today = current_ist.date()
    active_users = _get_active_users(db)

    polled_chat_ids: set[int] = set()
    completed_today = 0
    newly_missed = 0
    reminders_due = 0
    final_calls_due = 0
    buddy_alerts_due = 0
    skipped_cf_errors = 0

    # --- a) ROLLOVER: close yesterday (or earlier unclosed day) after 00:05 IST ---
    rollover_candidates: list[tuple[User, DailyLog]] = []
    for user in active_users:
        pending_old_log = db.scalar(
            select(DailyLog)
            .where(
                DailyLog.telegram_chat_id == user.telegram_chat_id,
                DailyLog.log_date < today,
                DailyLog.status.notin_(["COMPLETED", "MISSED"]),
            )
            .order_by(DailyLog.log_date.desc())
            .limit(1)
        )
        if pending_old_log is None:
            continue

        rollover_cutoff = datetime.combine(
            pending_old_log.log_date + timedelta(days=1),
            time(ROLLOVER_HOUR_IST, ROLLOVER_MINUTE_IST),
            tzinfo=IST,
        )
        if current_ist >= rollover_cutoff:
            rollover_candidates.append((user, pending_old_log))

    for idx, (user, old_log) in enumerate(rollover_candidates):
        res = poll_user(db, user, day=old_log.log_date)
        polled_chat_ids.add(user.telegram_chat_id)

        if res in ("skipped", "error"):
            # Do not penalize when Codeforces cannot be reached; retry next tick.
            skipped_cf_errors += 1
        else:
            db.refresh(old_log)
            if old_log.status not in ("COMPLETED", "MISSED"):
                old_log.status = "MISSED"
                user.current_streak = 0
                db.commit()
                newly_missed += 1
                if user.buddy_chat_id is not None:
                    buddy_alerts_due += 1
                    _record_message(
                        user.buddy_chat_id,
                        (
                            f"👀 Buddy alert: {user.cf_handle} missed their Codeforces goal "
                            f"on {old_log.log_date.isoformat()}."
                        ),
                        dry_run_messages,
                    )

        if idx < len(rollover_candidates) - 1:
            time_mod.sleep(POLL_DELAY_SECONDS)

    # --- b) TODAY: poll every active user not yet COMPLETED or MISSED ---
    today_candidates: list[User] = []
    for user in active_users:
        today_log = db.scalar(
            select(DailyLog).where(
                DailyLog.telegram_chat_id == user.telegram_chat_id,
                DailyLog.log_date == today,
            )
        )
        if today_log is not None and today_log.status in ("COMPLETED", "MISSED"):
            continue
        today_candidates.append(user)

    reminder_interval = timedelta(minutes=REMINDER_INTERVAL_MINUTES)

    for idx, user in enumerate(today_candidates):
        res = poll_user(db, user, day=today)
        polled_chat_ids.add(user.telegram_chat_id)

        if res == "completed":
            completed_today += 1
        elif res in ("skipped", "error"):
            skipped_cf_errors += 1
        elif res in ("no_new_solves", "progress"):
            today_log = db.scalar(
                select(DailyLog).where(
                    DailyLog.telegram_chat_id == user.telegram_chat_id,
                    DailyLog.log_date == today,
                )
            )
            if today_log is not None and today_log.status not in ("COMPLETED", "MISSED"):
                goal = user.daily_target if user.daily_target > 0 else 1
                if current_ist.hour >= FINAL_CALL_HOUR_IST:
                    if today_log.status != "FINAL_CALL":
                        today_log.status = "FINAL_CALL"
                        db.commit()
                        final_calls_due += 1
                        _record_message(
                            user.telegram_chat_id,
                            (
                                f"🚨 Final call! Solved {today_log.problems_solved_count}/{goal} "
                                f"today ({user.cf_handle}). Solve before midnight IST to keep "
                                f"your {user.current_streak}-day streak!"
                            ),
                            dry_run_messages,
                        )
                elif current_ist.hour >= REMINDER_START_HOUR_IST:
                    due = (
                        today_log.last_reminded_at is None
                        or (current_ist - _to_ist(today_log.last_reminded_at)) >= reminder_interval
                    )
                    today_log.status = "REMINDING"
                    if due:
                        today_log.last_reminded_at = current_ist
                        today_log.reminders_sent += 1
                        reminders_due += 1
                        _record_message(
                            user.telegram_chat_id,
                            (
                                f"⏰ Reminder: solved {today_log.problems_solved_count}/{goal} "
                                f"today ({user.cf_handle}). Keep your {user.current_streak}-day "
                                "streak alive!"
                            ),
                            dry_run_messages,
                        )
                    db.commit()
                else:
                    if today_log.status != "PENDING":
                        today_log.status = "PENDING"
                        db.commit()

        if idx < len(today_candidates) - 1:
            time_mod.sleep(POLL_DELAY_SECONDS)

    return {
        "users_polled": len(polled_chat_ids),
        "completed_today": completed_today,
        "newly_missed": newly_missed,
        "reminders_due": reminders_due,
        "final_calls_due": final_calls_due,
        "buddy_alerts_due": buddy_alerts_due,
        "skipped_cf_errors": skipped_cf_errors,
    }
