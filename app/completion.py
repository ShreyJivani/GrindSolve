"""Shared day-completion and idempotent Telegram notification helper."""

from collections.abc import Callable
import logging
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.messages import completion_milestone_for_user, done_message
from app.models import DailyLog, User
from app.telegram_send import send_message

logger = logging.getLogger(__name__)


def complete_day_and_notify(
    db: Session,
    user: User,
    log: DailyLog,
    solved_problem: Any | None = None,
    *,
    dry_run_messages: bool = False,
    deliver: Callable[[int, str], str] | None = None,
    send_milestone: bool = True,
) -> str:
    """Commit COMPLETED + streak first, then atomically send the confirmation message once.

    Returns one of: "ok", "already_notified", "forbidden", "error".
    """
    chat_id = user.telegram_chat_id
    changed = False

    if log not in db:
        db.add(log)
        changed = True

    if log.status != "COMPLETED":
        log.status = "COMPLETED"
        user.current_streak += 1
        if user.current_streak > user.longest_streak:
            user.longest_streak = user.current_streak
        changed = True

    # Always commit COMPLETED + streak (and any pending transaction changes) BEFORE sending.
    if changed or log.id is None or db.in_transaction():
        db.commit()

    # Atomic claim guarantees at most one caller sends the confirmation even under overlap.
    claim_result = db.execute(
        update(DailyLog)
        .where(
            DailyLog.id == log.id,
            DailyLog.completion_notified.is_(False),
        )
        .values(completion_notified=True)
    )
    db.commit()

    if (claim_result.rowcount or 0) != 1:
        log.completion_notified = True
        return "already_notified"

    log.completion_notified = True

    goal = user.daily_target if user.daily_target > 0 else 1
    solved_count = log.problems_solved_count if log.problems_solved_count > 0 else goal
    done_text = done_message(
        chat_id,
        log.log_date,
        user.cf_handle or "coder",
        user.current_streak,
        solved_today=solved_count,
        daily_target=user.daily_target,
    )

    def _send(target_chat_id: int, text: str) -> str:
        if deliver is not None:
            return deliver(target_chat_id, text)
        if dry_run_messages:
            logger.info("[DRY RUN] chat_id=%s | %s", target_chat_id, text)
            return "ok"
        return send_message(target_chat_id, text)

    try:
        res = _send(chat_id, done_text)
    except Exception as exc:
        logger.warning(
            "Completion notification failed for chat_id=%s (%s)",
            chat_id,
            type(exc).__name__,
        )
        res = "error"

    if res == "forbidden":
        user.is_active = False
        db.commit()
        logger.warning(
            "User chat_id=%s blocked the bot (403); marked is_active=False and completion_notified=True.",
            chat_id,
        )
        return "forbidden"

    if res == "ok":
        if send_milestone:
            milestone_text = completion_milestone_for_user(
                user.current_streak, user.cf_handle
            )
            if milestone_text is not None and user.is_active:
                try:
                    ms_res = _send(chat_id, milestone_text)
                except Exception as exc:
                    logger.warning(
                        "Milestone notification failed for chat_id=%s (%s)",
                        chat_id,
                        type(exc).__name__,
                    )
                    ms_res = "error"
                if ms_res == "forbidden":
                    user.is_active = False
                    db.commit()
                    logger.warning(
                        "User chat_id=%s blocked the bot (403) on milestone; marked is_active=False.",
                        chat_id,
                    )
        return "ok"

    # Transient failure: reset completion_notified=False so the next tick retries.
    logger.warning(
        "Completion notification returned %s for chat_id=%s log_date=%s; will retry on next tick.",
        res,
        chat_id,
        log.log_date,
    )
    db.execute(
        update(DailyLog)
        .where(DailyLog.id == log.id)
        .values(completion_notified=False)
    )
    db.commit()
    log.completion_notified = False
    return "error"
