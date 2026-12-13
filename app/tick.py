"""Stateless daily tick state machine for rollover and IST Telegram notifications."""

from datetime import datetime, time, timedelta
import logging
import time as time_mod
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.cache import cache_needs_sync, sync_problems_cache
from app.codeforces import fetch_upcoming_contests
from app.contests import run_contest_alerts

from app.config import ROLLOVER_HOUR_IST, ROLLOVER_MINUTE_IST
from app.messages import (
    buddy_alert_message,
    completion_milestone_for_user,
    done_message,
    final_call_message,
    missed_message,
    reminder_message,
)
from app.models import DailyLog, User
from app.poller import poll_user
from app.telegram_send import send_message
from app.timeutils import IST, now_ist as current_now_ist
from app.ui import build_reminder_reply_markup_dict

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


def _deliver_message(
    chat_id: int,
    text: str,
    dry_run_messages: bool,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> str:
    """Log in dry-run mode or send via Telegram API, never raising."""
    if dry_run_messages:
        logger.info("[DRY RUN] chat_id=%s | %s", chat_id, text)
        return "ok"
    try:
        if reply_markup is not None:
            return send_message(chat_id, text, reply_markup=reply_markup)
        return send_message(chat_id, text)
    except Exception:
        logger.exception("Message delivery failed for chat_id=%s", chat_id)
        return "error"


def _send_to_user(
    db: Session,
    user: User,
    text: str,
    dry_run_messages: bool,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> str:
    """Send a message to a user and deactivate them if Telegram returns 403 forbidden."""
    res = _deliver_message(
        user.telegram_chat_id,
        text,
        dry_run_messages,
        reply_markup=reply_markup,
    )
    if res == "forbidden":
        user.is_active = False
        db.commit()
        logger.warning(
            "User chat_id=%s blocked the bot (403); marked is_active=False.",
            user.telegram_chat_id,
        )
    return res


def _to_ist(dt: datetime) -> datetime:
    """Return a timezone-aware IST datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _time_left_until_midnight(current_ist: datetime) -> str:
    """Format hours and minutes remaining until midnight IST."""
    next_midnight = datetime.combine(
        current_ist.date() + timedelta(days=1),
        time.min,
        tzinfo=IST,
    )
    total_minutes = max(0, int((next_midnight - current_ist).total_seconds() // 60))
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    return f"{minutes}m"


def run_tick(
    db: Session,
    now_ist: datetime | None = None,
    dry_run_messages: bool = True,
) -> dict[str, Any]:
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
    errors = 0

    # --- a) ROLLOVER: close yesterday (or earlier unclosed day) after 00:05 IST ---
    rollover_candidates: list[tuple[User, DailyLog]] = []
    for user in active_users:
        try:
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
        except Exception:
            db.rollback()
            errors += 1
            logger.exception(
                "Error checking rollover candidate for chat_id=%s", user.telegram_chat_id
            )

    for idx, (user, old_log) in enumerate(rollover_candidates):
        try:
            res = poll_user(db, user, day=old_log.log_date)
            polled_chat_ids.add(user.telegram_chat_id)

            if res in ("skipped", "error"):
                # Do not penalize when Codeforces cannot be reached; retry next tick.
                skipped_cf_errors += 1
                if res == "error":
                    errors += 1
            else:
                db.refresh(old_log)
                if old_log.status not in ("COMPLETED", "MISSED"):
                    old_log.status = "MISSED"
                    user.current_streak = 0
                    db.commit()
                    newly_missed += 1

                    missed_text = missed_message(
                        user.telegram_chat_id,
                        old_log.log_date,
                        user.cf_handle or "coder",
                    )
                    if _send_to_user(db, user, missed_text, dry_run_messages) == "error":
                        errors += 1

                    if user.buddy_chat_id is not None:
                        buddy_alerts_due += 1
                        buddy_text = buddy_alert_message(
                            user.cf_handle or "your buddy",
                            old_log.log_date,
                        )
                        buddy_res = _deliver_message(
                            user.buddy_chat_id, buddy_text, dry_run_messages
                        )
                        if buddy_res == "error":
                            errors += 1
                        if buddy_res in ("forbidden", "error") and user.is_active:
                            warn_res = _send_to_user(
                                db,
                                user,
                                "⚠️ Your buddy couldn't be reached and should press Start on the bot.",
                                dry_run_messages,
                            )
                            if warn_res == "error":
                                errors += 1
        except Exception:
            db.rollback()
            errors += 1
            logger.exception("Unhandled error during rollover for chat_id=%s", user.telegram_chat_id)

        if idx < len(rollover_candidates) - 1:
            time_mod.sleep(POLL_DELAY_SECONDS)

    # --- b) TODAY: poll every active user not yet COMPLETED or MISSED ---
    today_candidates: list[User] = []
    for user in active_users:
        try:
            if not user.is_active:
                continue
            today_log = db.scalar(
                select(DailyLog).where(
                    DailyLog.telegram_chat_id == user.telegram_chat_id,
                    DailyLog.log_date == today,
                )
            )
            if today_log is not None and today_log.status in ("COMPLETED", "MISSED"):
                continue
            today_candidates.append(user)
        except Exception:
            db.rollback()
            errors += 1
            logger.exception(
                "Error checking today candidate for chat_id=%s", user.telegram_chat_id
            )

    now_minutes = current_ist.hour * 60 + current_ist.minute

    for idx, user in enumerate(today_candidates):
        try:
            res = poll_user(db, user, day=today)
            polled_chat_ids.add(user.telegram_chat_id)

            if res == "completed":
                completed_today += 1
                db.refresh(user)
                today_log = db.scalar(
                    select(DailyLog).where(
                        DailyLog.telegram_chat_id == user.telegram_chat_id,
                        DailyLog.log_date == today,
                    )
                )
                solved_count = (
                    today_log.problems_solved_count
                    if today_log is not None
                    else (user.daily_target if user.daily_target > 0 else 1)
                )
                done_text = done_message(
                    user.telegram_chat_id,
                    today,
                    user.cf_handle or "coder",
                    user.current_streak,
                    solved_today=solved_count,
                    daily_target=user.daily_target,
                )
                done_res = _send_to_user(db, user, done_text, dry_run_messages)
                if done_res == "error":
                    errors += 1
                milestone_text = completion_milestone_for_user(
                    user.current_streak, user.cf_handle
                )
                if milestone_text is not None and done_res == "ok" and user.is_active:
                    if _send_to_user(db, user, milestone_text, dry_run_messages) == "error":
                        errors += 1
            elif res in ("skipped", "error"):
                skipped_cf_errors += 1
                if res == "error":
                    errors += 1
            elif res in ("no_new_solves", "progress"):
                today_log = db.scalar(
                    select(DailyLog).where(
                        DailyLog.telegram_chat_id == user.telegram_chat_id,
                        DailyLog.log_date == today,
                    )
                )
                if today_log is not None and today_log.status not in ("COMPLETED", "MISSED"):
                    goal = user.daily_target if user.daily_target > 0 else 1
                    time_left = _time_left_until_midnight(current_ist)
                    start_minute = int(user.reminder_start_minute)
                    final_minute = int(user.final_call_minute)
                    reminder_interval = timedelta(minutes=int(user.reminder_interval_minutes))

                    if user.final_call_enabled and now_minutes >= final_minute:
                        if today_log.status != "FINAL_CALL":
                            if user.reminders_enabled:
                                final_text = final_call_message(
                                    user.cf_handle or "coder",
                                    today_log.problems_solved_count,
                                    goal,
                                    user.current_streak,
                                    current_ist,
                                )
                                send_res = _send_to_user(
                                    db,
                                    user,
                                    final_text,
                                    dry_run_messages,
                                    reply_markup=build_reminder_reply_markup_dict(),
                                )
                                if send_res == "ok":
                                    today_log.status = "FINAL_CALL"
                                    db.commit()
                                    final_calls_due += 1
                                elif send_res == "error":
                                    errors += 1
                            else:
                                today_log.status = "FINAL_CALL"
                                db.commit()
                    elif now_minutes >= start_minute:
                        due = (
                            today_log.last_reminded_at is None
                            or (current_ist - _to_ist(today_log.last_reminded_at))
                            >= reminder_interval
                        )
                        today_log.status = "REMINDING"
                        if due and user.reminders_enabled:
                            reminder_text = reminder_message(
                                user.cf_handle or "coder",
                                today_log.problems_solved_count,
                                goal,
                                user.current_streak,
                                current_ist,
                            )
                            send_res = _send_to_user(
                                db,
                                user,
                                reminder_text,
                                dry_run_messages,
                                reply_markup=build_reminder_reply_markup_dict(),
                            )
                            if send_res == "ok":
                                today_log.last_reminded_at = current_ist
                                today_log.reminders_sent += 1
                                reminders_due += 1
                            elif send_res == "error":
                                errors += 1
                        db.commit()
                    else:
                        if today_log.status != "PENDING":
                            today_log.status = "PENDING"
                            db.commit()
        except Exception:
            db.rollback()
            errors += 1
            logger.exception("Unhandled error during daily tick for chat_id=%s", user.telegram_chat_id)

        if idx < len(today_candidates) - 1:
            time_mod.sleep(POLL_DELAY_SECONDS)

    # --- c) DAILY CACHE SYNC: runs at end so polling/messaging is never delayed ---
    cache_sync = "not_needed"
    try:
        if cache_needs_sync(db, current_ist):
            cache_sync = sync_problems_cache(db)
    except Exception:
        db.rollback()
        errors += 1
        logger.exception("Unexpected error during problems_cache sync in run_tick")
        cache_sync = "skipped"

    # --- d) UPCOMING DIV. 3 / DIV. 4 CONTEST ALERTS (only when sending real messages) ---
    contest_alerts: dict[str, Any] = {"checked": 0, "sent_to": 0, "skipped": "dry_run"}
    if not dry_run_messages:
        try:
            upcoming = fetch_upcoming_contests()
            if upcoming is None:
                contest_alerts = {"checked": 0, "sent_to": 0, "skipped": "cf_error"}
            else:
                contest_alerts = run_contest_alerts(db, current_ist, contests=upcoming)
        except Exception:
            db.rollback()
            errors += 1
            logger.exception("Unexpected error during contest alerts in run_tick")
            contest_alerts = {"checked": 0, "sent_to": 0, "skipped": "error"}

    users_checked = len(polled_chat_ids)
    reminders_sent = reminders_due + final_calls_due
    logger.info(
        "Tick summary: users_checked=%s reminders_sent=%s errors=%s "
        "(completed=%s newly_missed=%s final_calls=%s skipped_cf=%s cache_sync=%s)",
        users_checked,
        reminders_sent,
        errors,
        completed_today,
        newly_missed,
        final_calls_due,
        skipped_cf_errors,
        cache_sync,
    )

    return {
        "users_polled": users_checked,
        "completed_today": completed_today,
        "newly_missed": newly_missed,
        "reminders_due": reminders_due,
        "final_calls_due": final_calls_due,
        "buddy_alerts_due": buddy_alerts_due,
        "skipped_cf_errors": skipped_cf_errors,
        "errors": errors,
        "cache_sync": cache_sync,
        "contest_alerts": contest_alerts,
    }
