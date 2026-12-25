"""Stateless daily tick state machine for rollover and IST Telegram notifications."""

from datetime import date, datetime, time, timedelta, timezone
import logging
import time as time_mod
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased

from app.admin_alerts import (
    get_cf_circuit_info,
    get_cf_circuit_open_until,
    is_cf_unreachable_30m,
    open_cf_block_breaker,
    open_cf_circuit_breaker,
    record_cf_failure,
    record_tick_success,
    send_admin_alert,
)
from app.cache import cache_needs_sync, sync_problems_cache
from app.codeforces import (
    CFBlocked,
    CFRateLimited,
    CFUnavailable,
    fetch_upcoming_contests,
    reset_cf_tick_diagnostics,
    sync_local_cf_breaker,
)
from app.completion import complete_day_and_notify
from app.contests import run_contest_alerts

from app.config import ROLLOVER_HOUR_IST, ROLLOVER_MINUTE_IST
from app.database import run_with_db_retry
from app.messages import (
    buddy_alert_message,
    final_call_message,
    missed_message,
    reminder_message,
)
from app.models import DailyLog, SolvedProblem, User
from app.notifications import (
    claim_notification,
    cleanup_old_notifications,
    release_notification,
    reminder_slot_kind,
    should_skip_reminders,
)
from app.poller import poll_user
from app.telegram_send import send_message
from app.timeutils import IST, now_ist as current_now_ist
from app.ui import build_reminder_reply_markup_dict

logger = logging.getLogger(__name__)

# Stop starting new Codeforces requests near the 50s tick budget so cron runs finish cleanly.
TICK_TIME_BUDGET_SECONDS = 50.0
TICK_SOFT_STOP_SECONDS = 45.0
PER_USER_POLL_GAP_MINUTES = 10
PER_USER_URGENT_GAP_MINUTES = 5
POLL_LEAD_MINUTES = 30


def _is_in_final_call_window(user: User, now_minutes: int) -> bool:
    """Return True when current IST minute is at or after the user's final-call time."""
    if not user.final_call_enabled:
        return False
    return now_minutes >= int(user.final_call_minute)


def _user_gap_elapsed(
    user: User,
    current_ist: datetime,
    gap_minutes: int,
    *,
    last_checked_at: datetime | None = None,
    use_override: bool = False,
) -> bool:
    """Return True if user has never been checked or last_checked_at is >= gap_minutes ago."""
    ts = last_checked_at if use_override else user.last_checked_at
    if ts is None:
        return True
    return (current_ist - _to_ist(ts)) >= timedelta(minutes=gap_minutes)


def _should_poll_today(
    user: User,
    today_log: DailyLog | None,
    current_ist: datetime,
    *,
    pre_tick_last_checked: datetime | None = None,
    use_pre_tick: bool = False,
) -> bool:
    """Return True only when user is due for a Codeforces check right now."""
    if should_skip_reminders(today_log):
        return False
    now_minutes = current_ist.hour * 60 + current_ist.minute
    earliest_minute = int(user.reminder_start_minute) - POLL_LEAD_MINUTES
    if now_minutes < earliest_minute:
        return False
    gap_mins = (
        PER_USER_URGENT_GAP_MINUTES
        if _is_in_final_call_window(user, now_minutes)
        else PER_USER_POLL_GAP_MINUTES
    )
    return _user_gap_elapsed(
        user,
        current_ist,
        gap_mins,
        last_checked_at=pre_tick_last_checked,
        use_override=use_pre_tick,
    )


def _fair_sort_key(user: User) -> tuple[int, float, int]:
    """Order never-checked users first, then oldest last_checked_at, then chat ID."""
    ts = user.last_checked_at
    if ts is None:
        return (0, 0.0, int(user.telegram_chat_id))
    return (1, _to_ist(ts).timestamp(), int(user.telegram_chat_id))


def _default_get_active_users(db: Session) -> list[User]:
    """Return active registered users ordered deterministically by chat ID."""
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True), User.cf_handle.is_not(None))
            .order_by(
            User.last_checked_at.asc().nulls_first(),
            User.telegram_chat_id.asc(),
        )
        )
    )


_get_active_users = _default_get_active_users


def _fetch_active_users_with_today_log(
    db: Session, today: date
) -> list[tuple[User, DailyLog | None]]:
    """Fetch active users with today's status != COMPLETED (or unclosed old log) in ONE query."""
    old_log_alias = aliased(DailyLog)
    has_unclosed_old = exists(
        select(1).where(
            old_log_alias.telegram_chat_id == User.telegram_chat_id,
            old_log_alias.log_date < today,
            old_log_alias.status.notin_(["COMPLETED", "MISSED"]),
        )
    )
    stmt = (
        select(User, DailyLog)
        .outerjoin(
            DailyLog,
            and_(
                DailyLog.telegram_chat_id == User.telegram_chat_id,
                DailyLog.log_date == today,
            ),
        )
        .where(
            User.is_active.is_(True),
            User.cf_handle.is_not(None),
            or_(
                DailyLog.id.is_(None),
                DailyLog.status != "COMPLETED",
                has_unclosed_old,
            ),
        )
        .order_by(
            User.last_checked_at.asc().nulls_first(),
            User.telegram_chat_id.asc(),
        )
    )
    return [(user, today_log) for user, today_log in db.execute(stmt).all()]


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
    commit: bool = True,
    kind: str | None = None,
    period_key: str | None = None,
) -> str:
    """Atomically claim (if kind/period_key given), send message, handle 403 and retry release."""
    chat_id = user.telegram_chat_id
    if kind is not None and period_key is not None:
        if not claim_notification(chat_id, kind, period_key):
            return "duplicate"

    res = _deliver_message(
        chat_id,
        text,
        dry_run_messages,
        reply_markup=reply_markup,
    )
    if res == "forbidden":
        user.is_active = False
        if commit:
            db.commit()
        logger.warning(
            "User chat_id=%s blocked the bot (403); marked is_active=False.",
            chat_id,
        )
    elif res == "error" and kind is not None and period_key is not None:
        release_notification(chat_id, kind, period_key)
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


def _retry_missed_notifications(
    db: Session,
    today: date,
    dry_run_messages: bool,
    *,
    allowed_chat_ids: list[int] | None = None,
) -> tuple[int, int]:
    """Retry today's COMPLETED daily_logs that still have completion_notified=False."""
    stmt = (
        select(User, DailyLog)
        .join(DailyLog, DailyLog.telegram_chat_id == User.telegram_chat_id)
        .where(
            User.is_active.is_(True),
            User.cf_handle.is_not(None),
            DailyLog.log_date == today,
            DailyLog.status == "COMPLETED",
            DailyLog.completion_notified.is_(False),
        )
        .order_by(
            User.last_checked_at.asc().nulls_first(),
            User.telegram_chat_id.asc(),
        )
    )
    if allowed_chat_ids is not None:
        if not allowed_chat_ids:
            return 0, 0
        stmt = stmt.where(User.telegram_chat_id.in_(allowed_chat_ids))

    rows = db.execute(stmt).all()
    sent_count = 0
    error_count = 0
    for user, log in rows:
        try:
            res = complete_day_and_notify(
                db,
                user,
                log,
                dry_run_messages=dry_run_messages,
                deliver=lambda cid, txt: _deliver_message(cid, txt, dry_run_messages),
            )
            if res == "ok":
                sent_count += 1
            elif res == "error":
                error_count += 1
        except Exception:
            error_count += 1
            logger.exception(
                "Unhandled error retrying completion notification for chat_id=%s",
                user.telegram_chat_id,
            )
    return sent_count, error_count


def run_tick(
    db: Session,
    now_ist: datetime | None = None,
    dry_run_messages: bool = True,
) -> dict[str, Any]:
    """Run one stateless rollover + daily polling/reminder tick in IST with batched DB access."""
    current_ist = current_now_ist() if now_ist is None else _to_ist(now_ist)
    today = current_ist.date()
    tick_started = time_mod.monotonic()
    reset_cf_tick_diagnostics()

    def _budget_exhausted() -> bool:
        return (time_mod.monotonic() - tick_started) >= TICK_SOFT_STOP_SECONDS

    # --- 0) RETRY MISSED NOTIFICATIONS for today's COMPLETED rows ---
    scoped_ids: list[int] | None = None
    if _get_active_users is not _default_get_active_users:
        scoped_ids = [
            u.telegram_chat_id for u in _get_active_users(db) if u is not None
        ]

    retried_ok, retried_errors = _retry_missed_notifications(
        db, today, dry_run_messages, allowed_chat_ids=scoped_ids
    )

    def _load_tick_snapshot() -> tuple[
        list[tuple[User, DailyLog | None]],
        dict[int, DailyLog],
        dict[int, list[tuple[str, datetime]]],
    ]:
        # Single query for active users whose today status is not COMPLETED (or with unclosed old log).
        if _get_active_users is not _default_get_active_users:
            users = [u for u in _get_active_users(db) if u is not None]
            today_map: dict[int, DailyLog] = {}
            if users:
                uids = [u.telegram_chat_id for u in users]
                for log in db.scalars(
                    select(DailyLog).where(
                        DailyLog.telegram_chat_id.in_(uids),
                        DailyLog.log_date == today,
                    )
                ):
                    today_map[log.telegram_chat_id] = log
            rows = [(u, today_map.get(u.telegram_chat_id)) for u in users]
        else:
            rows = _fetch_active_users_with_today_log(db, today)

        if not rows:
            return rows, {}, {}

        all_chat_ids = [u.telegram_chat_id for u, _ in rows]

        # One query for the newest unclosed prior daily_log per user.
        old_map: dict[int, DailyLog] = {}
        for old_log in db.scalars(
            select(DailyLog)
            .where(
                DailyLog.telegram_chat_id.in_(all_chat_ids),
                DailyLog.log_date < today,
                DailyLog.status.notin_(["COMPLETED", "MISSED"]),
            )
            .order_by(DailyLog.telegram_chat_id, DailyLog.log_date.desc())
        ):
            old_map.setdefault(old_log.telegram_chat_id, old_log)

        # One query for solved_problems across all candidate users (no per-user SELECTs).
        solved_map: dict[int, list[tuple[str, datetime]]] = {}
        for uid, prob_key, solved_at in db.execute(
            select(
                SolvedProblem.telegram_chat_id,
                SolvedProblem.problem_key,
                SolvedProblem.solved_at,
            ).where(SolvedProblem.telegram_chat_id.in_(all_chat_ids))
        ).all():
            solved_map.setdefault(uid, []).append((prob_key, solved_at))

        return rows, old_map, solved_map

    try:
        users_and_today, old_logs_by_user, solved_by_user = run_with_db_retry(
            _load_tick_snapshot,
            operation="tick initial query",
            on_retry=db.rollback,
        )
    except OperationalError:
        db.rollback()
        try:
            send_admin_alert(
                "db_down",
                "Database could not be reached after cold-start retries.",
                db=None,
                now_ist=current_ist,
                use_db_cooldown=False,
            )
        except Exception:
            pass
        raise

    today_logs_by_user: dict[int, DailyLog] = {
        u.telegram_chat_id: tlog for u, tlog in users_and_today if tlog is not None
    }
    # Snapshot last_checked_at before rollover so closing yesterday does not block today's check.
    pre_tick_last_checked: dict[int, datetime | None] = {
        u.telegram_chat_id: u.last_checked_at for u, _ in users_and_today
    }

    polled_chat_ids: set[int] = set()
    completed_today = 0
    newly_missed = 0
    reminders_due = 0
    final_calls_due = 0
    buddy_alerts_due = 0
    skipped_cf_errors = 0
    cf_attempts = 0
    cf_verifications_ok = 0
    errors = retried_errors
    cf_stopped = False
    cf_blocked = False
    cf_rate_limited = False
    cf_circuit_open = False
    cf_breaker_opened_this_tick = False
    cf_failure_reason = ""
    stopped_early = False
    rollover_pending_left = 0

    open_until = get_cf_circuit_open_until(db, current_ist)
    if open_until is not None:
        cb_info = get_cf_circuit_info(db, current_ist)
        sync_local_cf_breaker(open_until, cb_info.get("kind"))
        cf_circuit_open = True
        cf_stopped = True
        stopped_early = True
        if cb_info.get("kind") == "block":
            cf_blocked = True
            cf_failure_reason = "blocked"
        else:
            cf_failure_reason = "rate limit"
        logger.warning(
            "Codeforces circuit breaker open until %s IST; skipping CF polling (reminders still run).",
            open_until.strftime("%H:%M"),
        )
    else:
        sync_local_cf_breaker(None, None)

    def _handle_cf_exc(exc: CFUnavailable) -> None:
        nonlocal cf_stopped, cf_blocked, cf_rate_limited, cf_breaker_opened_this_tick
        nonlocal cf_failure_reason, stopped_early, skipped_cf_errors
        cf_stopped = True
        stopped_early = True
        skipped_cf_errors += 1
        if isinstance(exc, CFBlocked):
            cf_blocked = True
            cf_breaker_opened_this_tick = True
            cf_failure_reason = "blocked"
            if not getattr(exc, "breaker_opened", False):
                open_cf_block_breaker(db, current_ist)
        elif isinstance(exc, CFRateLimited):
            cf_rate_limited = True
            cf_breaker_opened_this_tick = True
            cf_failure_reason = "rate limit"
            if not getattr(exc, "breaker_opened", False):
                open_cf_circuit_breaker(db, current_ist, kind="rate_limit")
        else:
            cf_failure_reason = "unavailable"

    # --- a) ROLLOVER: close yesterday (or earlier unclosed day) after 00:05 IST ---
    if (
        current_ist.hour == ROLLOVER_HOUR_IST
        and ROLLOVER_MINUTE_IST <= current_ist.minute <= 20
    ):
        cleanup_old_notifications(60, now_utc=current_ist.astimezone(timezone.utc))

    rollover_candidates: list[tuple[User, DailyLog]] = []
    for user, _ in users_and_today:
        pending_old_log = old_logs_by_user.get(user.telegram_chat_id)
        if pending_old_log is None:
            continue

        rollover_cutoff = datetime.combine(
            pending_old_log.log_date + timedelta(days=1),
            time(ROLLOVER_HOUR_IST, ROLLOVER_MINUTE_IST),
            tzinfo=IST,
        )
        if current_ist >= rollover_cutoff:
            rollover_candidates.append((user, pending_old_log))

    rollover_candidates.sort(key=lambda pair: _fair_sort_key(pair[0]))

    for user, old_log in rollover_candidates:
        if cf_stopped:
            break
        if _budget_exhausted():
            stopped_early = True
            logger.warning(
                "Tick time budget (%.0fs) nearly reached during rollover; stopping early after %d user(s).",
                TICK_TIME_BUDGET_SECONDS,
                len(polled_chat_ids),
            )
            break

        if not _user_gap_elapsed(user, current_ist, PER_USER_URGENT_GAP_MINUTES):
            continue

        chat_id = user.telegram_chat_id
        try:
            cf_attempts += 1
            res = poll_user(
                db,
                user,
                day=old_log.log_date,
                commit=False,
                daily_log=old_log,
                solved_rows=solved_by_user.setdefault(chat_id, []),
                checked_at=current_ist,
            )
            polled_chat_ids.add(chat_id)
            if res in ("completed", "progress", "no_new_solves", "already_done"):
                cf_verifications_ok += 1

            if res in ("skipped", "error"):
                # Do not penalize when Codeforces cannot be reached; retry next tick.
                skipped_cf_errors += 1
                if res == "error":
                    errors += 1
            elif res == "completed":
                notify_res = complete_day_and_notify(
                    db,
                    user,
                    old_log,
                    dry_run_messages=dry_run_messages,
                    deliver=lambda cid, txt: _deliver_message(cid, txt, dry_run_messages),
                )
                if notify_res == "error":
                    errors += 1
            elif res in ("progress", "no_new_solves") and old_log.status not in ("COMPLETED", "MISSED"):
                with db.begin_nested():
                    old_log.status = "MISSED"
                    user.current_streak = 0
                newly_missed += 1

                old_day_key = old_log.log_date.isoformat()
                missed_text = missed_message(
                    chat_id,
                    old_log.log_date,
                    user.cf_handle or "coder",
                )
                if (
                    _send_to_user(
                        db,
                        user,
                        missed_text,
                        dry_run_messages,
                        commit=False,
                        kind="missed_day",
                        period_key=old_day_key,
                    )
                    == "error"
                ):
                    errors += 1

                if user.buddy_chat_id is not None:
                    buddy_kind = f"buddy_missed_{chat_id}"
                    if claim_notification(user.buddy_chat_id, buddy_kind, old_day_key):
                        buddy_alerts_due += 1
                        buddy_text = buddy_alert_message(
                            user.cf_handle or "your buddy",
                            old_log.log_date,
                        )
                        buddy_res = _deliver_message(
                            user.buddy_chat_id, buddy_text, dry_run_messages
                        )
                        if buddy_res == "error":
                            release_notification(user.buddy_chat_id, buddy_kind, old_day_key)
                            errors += 1
                        if buddy_res in ("forbidden", "error") and user.is_active:
                            warn_res = _send_to_user(
                                db,
                                user,
                                "⚠️ Your buddy couldn't be reached and should press Start on the bot.",
                                dry_run_messages,
                                commit=False,
                                kind="buddy_warn",
                                period_key=old_day_key,
                            )
                            if warn_res == "error":
                                errors += 1
        except (CFBlocked, CFRateLimited, CFUnavailable) as exc:
            _handle_cf_exc(exc)
            logger.warning(
                "Codeforces unavailable (%s); stopping polling for this tick after %d user(s).",
                exc,
                len(polled_chat_ids),
            )
            break
        except Exception:
            errors += 1
            logger.exception("Unhandled error during rollover for chat_id=%s", chat_id)

    # Track any yesterday/earlier logs still pending verification so quiet hours retry until 6 AM IST.
    rollover_pending_left = sum(
        1
        for _, ol in rollover_candidates
        if ol.status not in ("COMPLETED", "MISSED", "FROZEN")
    )
    if rollover_pending_left > 0 and current_ist.hour >= 6 and not dry_run_messages:
        try:
            send_admin_alert(
                "rollover_unverified",
                f"{rollover_pending_left} user day(s) are still unverified after 6 AM IST "
                "because Codeforces could not be reached. No streaks were reset.",
                db=db,
                now_ist=current_ist,
            )
        except Exception:
            logger.warning("Failed sending rollover_unverified admin alert")

    # --- b) TODAY: poll every active user not yet COMPLETED, MISSED, or FROZEN (oldest first) ---
    today_candidates: list[User] = []
    for user, today_log in users_and_today:
        if not user.is_active:
            continue
        if should_skip_reminders(today_log):
            continue
        today_candidates.append(user)

    today_candidates.sort(key=_fair_sort_key)
    now_minutes = current_ist.hour * 60 + current_ist.minute
    _cf_unreach_memo: bool | None = None

    def _cf_unreachable_for_reminders() -> bool:
        nonlocal _cf_unreach_memo
        if _cf_unreach_memo is None:
            _cf_unreach_memo = is_cf_unreachable_30m(db, current_ist)
        return _cf_unreach_memo

    def _send_due_reminders(
        user: User,
        today_log: DailyLog,
        *,
        cf_check_failed: bool = False,
    ) -> None:
        nonlocal final_calls_due, reminders_due, errors
        if should_skip_reminders(today_log):
            return
        today_key = today.isoformat()
        goal = user.daily_target if user.daily_target > 0 else 1
        start_minute = int(user.reminder_start_minute)
        final_minute = int(user.final_call_minute)
        interval_minutes = int(user.reminder_interval_minutes)
        reminder_interval = timedelta(minutes=interval_minutes)
        use_unreachable_text = cf_check_failed or _cf_unreachable_for_reminders()

        if user.final_call_enabled and now_minutes >= final_minute:
            if today_log.status != "FINAL_CALL":
                if user.reminders_enabled:
                    final_text = final_call_message(
                        user.cf_handle or "coder",
                        today_log.problems_solved_count,
                        goal,
                        user.current_streak,
                        current_ist,
                        cf_unreachable=use_unreachable_text,
                    )
                    send_res = _send_to_user(
                        db,
                        user,
                        final_text,
                        dry_run_messages,
                        reply_markup=build_reminder_reply_markup_dict(),
                        commit=False,
                        kind="final_call",
                        period_key=today_key,
                    )
                    if send_res == "ok":
                        today_log.status = "FINAL_CALL"
                        final_calls_due += 1
                    elif send_res == "duplicate":
                        today_log.status = "FINAL_CALL"
                    elif send_res == "error":
                        errors += 1
                else:
                    today_log.status = "FINAL_CALL"
        elif now_minutes >= start_minute:
            due = (
                today_log.last_reminded_at is None
                or (current_ist - _to_ist(today_log.last_reminded_at)) >= reminder_interval
            )
            today_log.status = "REMINDING"
            if due and user.reminders_enabled:
                slot_kind = reminder_slot_kind(now_minutes, start_minute, interval_minutes)
                reminder_text = reminder_message(
                    user.cf_handle or "coder",
                    today_log.problems_solved_count,
                    goal,
                    user.current_streak,
                    current_ist,
                    cf_unreachable=use_unreachable_text,
                )
                send_res = _send_to_user(
                    db,
                    user,
                    reminder_text,
                    dry_run_messages,
                    reply_markup=build_reminder_reply_markup_dict(),
                    commit=False,
                    kind=slot_kind,
                    period_key=today_key,
                )
                if send_res == "ok":
                    today_log.last_reminded_at = current_ist
                    today_log.reminders_sent += 1
                    reminders_due += 1
                elif send_res == "error":
                    errors += 1
        else:
            if today_log.status != "PENDING":
                today_log.status = "PENDING"

    def _send_reminder_without_poll(
        user: User,
        existing_log: DailyLog | None,
        *,
        cf_check_failed: bool,
    ) -> None:
        log = existing_log
        if log is None:
            if not user.reminders_enabled or now_minutes < int(user.reminder_start_minute):
                return
            log = DailyLog(
                telegram_chat_id=user.telegram_chat_id,
                log_date=today,
                status="PENDING",
                problems_solved_count=0,
                reminders_sent=0,
            )
            db.add(log)
            today_logs_by_user[user.telegram_chat_id] = log
        try:
            _send_due_reminders(user, log, cf_check_failed=cf_check_failed)
        except Exception:
            nonlocal errors
            errors += 1
            logger.exception("Unhandled reminder error for chat_id=%s", user.telegram_chat_id)

    for user in today_candidates:
        chat_id = user.telegram_chat_id
        existing_log = today_logs_by_user.get(chat_id)
        if cf_stopped or _budget_exhausted():
            if not cf_stopped:
                stopped_early = True
            _send_reminder_without_poll(user, existing_log, cf_check_failed=True)
            continue

        if not _should_poll_today(
            user,
            existing_log,
            current_ist,
            pre_tick_last_checked=pre_tick_last_checked.get(chat_id),
            use_pre_tick=True,
        ):
            # Not due for a CF check yet (before start-30m or within 10m/5m per-user gap).
            if existing_log is not None:
                _send_reminder_without_poll(user, existing_log, cf_check_failed=False)
            continue

        today_log = existing_log
        if today_log is None:
            today_log = DailyLog(
                telegram_chat_id=chat_id,
                log_date=today,
                status="PENDING",
                problems_solved_count=0,
                reminders_sent=0,
            )

        try:
            cf_attempts += 1
            res = poll_user(
                db,
                user,
                day=today,
                commit=False,
                daily_log=today_log,
                solved_rows=solved_by_user.setdefault(chat_id, []),
                checked_at=current_ist,
            )
            polled_chat_ids.add(chat_id)
            if res in ("completed", "progress", "no_new_solves", "already_done"):
                cf_verifications_ok += 1
            if res not in ("skipped", "error", "inactive"):
                today_logs_by_user[chat_id] = today_log

            if res == "completed":
                completed_today += 1
                notify_res = complete_day_and_notify(
                    db,
                    user,
                    today_log,
                    dry_run_messages=dry_run_messages,
                    deliver=lambda cid, txt: _deliver_message(cid, txt, dry_run_messages),
                )
                if notify_res == "error":
                    errors += 1
            elif res in ("skipped", "error"):
                skipped_cf_errors += 1
                if res == "error":
                    errors += 1
                _send_reminder_without_poll(user, existing_log, cf_check_failed=True)
            elif res in ("no_new_solves", "progress"):
                if today_log is not None:
                    _send_due_reminders(user, today_log)
        except (CFBlocked, CFRateLimited, CFUnavailable) as exc:
            _handle_cf_exc(exc)
            logger.warning(
                "Codeforces unavailable (%s); stopping polling for this tick after %d user(s).",
                exc,
                len(polled_chat_ids),
            )
            _send_reminder_without_poll(user, existing_log, cf_check_failed=True)
        except Exception:
            errors += 1
            logger.exception("Unhandled error during daily tick for chat_id=%s", chat_id)

    # --- c) DAILY CACHE SYNC: runs at end if CF is healthy and budget remains ---
    cache_sync = "not_needed"
    if cf_stopped or _budget_exhausted():
        cache_sync = "deferred"
    else:
        try:
            if cache_needs_sync(db, current_ist):
                cache_sync = sync_problems_cache(db, commit=False)
        except Exception:
            errors += 1
            logger.exception("Unexpected error during problems_cache sync in run_tick")
            cache_sync = "skipped"

    # --- d) UPCOMING CONTEST ALERTS (only when sending real messages, CF healthy, budget left) ---
    contest_alerts: dict[str, Any] = {"checked": 0, "sent_to": 0, "skipped": "dry_run"}
    if not dry_run_messages:
        if cf_stopped or _budget_exhausted():
            contest_alerts = {"checked": 0, "sent_to": 0, "skipped": "deferred"}
        else:
            try:
                upcoming = fetch_upcoming_contests()
                if upcoming is None:
                    contest_alerts = {"checked": 0, "sent_to": 0, "skipped": "cf_error"}
                else:
                    contest_alerts = run_contest_alerts(
                        db, current_ist, contests=upcoming, commit=False
                    )
            except (CFBlocked, CFRateLimited, CFUnavailable) as exc:
                _handle_cf_exc(exc)
                logger.warning("Codeforces unavailable during contest alerts: %s", exc)
                contest_alerts = {"checked": 0, "sent_to": 0, "skipped": "cf_busy"}
            except Exception:
                errors += 1
                logger.exception("Unexpected error during contest alerts in run_tick")
                contest_alerts = {"checked": 0, "sent_to": 0, "skipped": "error"}

    # --- e) SINGLE COMMIT at end of tick ---
    if db.in_transaction():
        try:
            db.commit()
        except Exception:
            db.rollback()
            errors += 1
            logger.exception("Failed committing final tick transaction")

    # --- f) Record operational health & trigger/recover admin alerts (never crashes tick) ---
    cf_tick_failed = (
        cf_breaker_opened_this_tick
        or cf_circuit_open
        or (cf_attempts >= 1 and cf_verifications_ok == 0)
    )
    if not dry_run_messages:
        try:
            if cf_tick_failed:
                record_cf_failure(db, cf_failure_reason or "unavailable", current_ist)
            else:
                record_tick_success(db, current_ist)
        except Exception:
            logger.warning("Admin alert/status update failed at end of tick")

    users_checked = len(polled_chat_ids)
    reminders_sent = reminders_due + final_calls_due
    logger.info(
        "Tick summary: users_checked=%s reminders_sent=%s errors=%s stopped_early=%s "
        "circuit_open=%s blocked=%s rollover_pending=%s "
        "(completed=%s newly_missed=%s final_calls=%s skipped_cf=%s cf_ok=%s cache_sync=%s)",
        users_checked,
        reminders_sent,
        errors,
        stopped_early,
        cf_circuit_open,
        cf_blocked,
        rollover_pending_left,
        completed_today,
        newly_missed,
        final_calls_due,
        skipped_cf_errors,
        cf_verifications_ok,
        cache_sync,
    )

    return {
        "ok": True,
        "checked": users_checked,
        "stopped_early": stopped_early,
        "cf_circuit_open": cf_circuit_open,
        "cf_blocked": cf_blocked,
        "cf_rate_limited": cf_rate_limited,
        "cf_attempts": cf_attempts,
        "cf_verifications_ok": cf_verifications_ok,
        "rollover_pending": rollover_pending_left,
        "users_polled": users_checked,
        "completed_today": completed_today,
        "newly_missed": newly_missed,
        "reminders_due": reminders_due,
        "final_calls_due": final_calls_due,
        "buddy_alerts_due": buddy_alerts_due,
        "skipped_cf_errors": skipped_cf_errors,
        "retried_notifications": retried_ok,
        "errors": errors,
        "cache_sync": cache_sync,
        "contest_alerts": contest_alerts,
    }
