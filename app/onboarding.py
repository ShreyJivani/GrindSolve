"""First-time onboarding state constants and DB finalization helpers."""

import logging
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import SolvedProblem, User
from app.poller import seed_history
from app.streak_backfill import backfill_streak
from app.user_settings import (
    auto_min_rating_for_cf_rating,
    set_daily_target,
    set_final_call_minute,
    set_reminder_start,
)

logger = logging.getLogger(__name__)

OB_STATE_KEY = "ob_state"
OB_MODE_KEY = "ob_mode"
OB_CANDIDATE_KEY = "ob_candidate"
OB_ANSWERS_KEY = "ob_answers"
OB_TRIES_KEY = "ob_tries"

STATE_AWAIT_HANDLE = "await_handle"
STATE_CONFIRM_HANDLE = "confirm_handle"
STATE_CHOOSE_MODE = "choose_mode"
STATE_Q1 = "q1"
STATE_Q2 = "q2"
STATE_Q3 = "q3"

MODE_CREATE = "create"
MODE_UPDATE = "update"
MODE_SWITCH = "switch"

MAX_HANDLE_TRIES = 3

ONBOARDING_DEFAULTS = {
    "daily_target": 1,
    "reminder_start_minute": 1080,  # 6 PM IST
    "final_call_minute": 1320,      # 10 PM IST
}

Q1_OPTIONS: tuple[int, ...] = (1, 2, 3)
Q2_OPTIONS: tuple[tuple[int, str], ...] = (
    (960, "4 PM"),
    (1080, "6 PM"),
    (1200, "8 PM"),
)
Q3_OPTIONS: tuple[tuple[int, str], ...] = (
    (1260, "9 PM"),
    (1320, "10 PM"),
    (1380, "11 PM"),
)

_ALL_OB_KEYS = (
    OB_STATE_KEY,
    OB_MODE_KEY,
    OB_CANDIDATE_KEY,
    OB_ANSWERS_KEY,
    OB_TRIES_KEY,
)


def clear_onboarding_state(user_data: dict[str, Any] | None) -> None:
    """Remove all onboarding keys from context.user_data safely."""
    if not isinstance(user_data, dict):
        return
    for key in _ALL_OB_KEYS:
        user_data.pop(key, None)


def is_handle_taken(db: Session, chat_id: int, handle: str) -> bool:
    """Return True if another chat already owns `handle` (case-insensitive)."""
    cleaned = handle.strip().lower()
    if not cleaned:
        return False
    other_id = db.scalar(
        select(User.telegram_chat_id).where(
            func.lower(User.cf_handle) == cleaned,
            User.telegram_chat_id != chat_id,
        )
    )
    return other_id is not None


def check_handle_taken_sync(chat_id: int, handle: str) -> bool:
    """DB helper returning True when `handle` belongs to another chat."""
    with SessionLocal() as db:
        return is_handle_taken(db, chat_id, handle)


def _apply_time_and_target_settings(
    db: Session,
    user: User,
    *,
    daily_target: int,
    reminder_start_minute: int,
    final_call_minute: int,
) -> tuple[bool, str]:
    """Update daily_target, reminder_start, and final_call using user_settings validators."""
    ok, msg = set_daily_target(None, user, daily_target)
    if not ok:
        return False, msg

    # Order start vs final_call updates so transitioning past the old boundary never rejects.
    current_final = 1320 if user.final_call_minute is None else int(user.final_call_minute)
    if reminder_start_minute >= current_final:
        ok, msg = set_final_call_minute(None, user, final_call_minute)
        if not ok:
            return False, msg
        ok, msg = set_reminder_start(None, user, reminder_start_minute)
        if not ok:
            return False, msg
    else:
        ok, msg = set_reminder_start(None, user, reminder_start_minute)
        if not ok:
            return False, msg
        ok, msg = set_final_call_minute(None, user, final_call_minute)
        if not ok:
            return False, msg

    return True, ""


def finalize_onboarding_sync(
    chat_id: int,
    *,
    mode: str,
    candidate: dict[str, Any] | None,
    daily_target: int,
    reminder_start_minute: int,
    final_call_minute: int,
) -> tuple[str, User | None, str, bool]:
    """Create or update the user, seed history & backfill streak on create/switch.

    Returns (status, user_or_none, message, created_new_user).
    Status is one of: "ok", "taken", "cf_error", "not_registered", "invalid", "error".
    """
    with SessionLocal() as db:
        try:
            existing = db.get(User, chat_id)

            if mode == MODE_UPDATE:
                if existing is None or not existing.cf_handle:
                    return (
                        "not_registered",
                        None,
                        "Please finish setting up your account first.",
                        False,
                    )
                ok, err = _apply_time_and_target_settings(
                    db,
                    existing,
                    daily_target=daily_target,
                    reminder_start_minute=reminder_start_minute,
                    final_call_minute=final_call_minute,
                )
                if not ok:
                    db.rollback()
                    return "invalid", None, err, False
                db.commit()
                db.refresh(existing)
                return "ok", existing, "", False

            if not isinstance(candidate, dict) or not str(candidate.get("handle") or "").strip():
                return (
                    "invalid",
                    None,
                    "That setup step has expired. Send /start to begin again.",
                    False,
                )

            handle = str(candidate["handle"]).strip()
            raw_rating = candidate.get("rating")
            auto_min = auto_min_rating_for_cf_rating(raw_rating)

            if is_handle_taken(db, chat_id, handle):
                return (
                    "taken",
                    None,
                    "That Codeforces handle is already registered by another account. Please pick a different handle.",
                    False,
                )

            created_new = existing is None or not existing.cf_handle
            if existing is None:
                user = User(
                    telegram_chat_id=chat_id,
                    cf_handle=handle,
                    min_rating=auto_min,
                    is_active=True,
                )
                ok, err = _apply_time_and_target_settings(
                    db,
                    user,
                    daily_target=daily_target,
                    reminder_start_minute=reminder_start_minute,
                    final_call_minute=final_call_minute,
                )
                if not ok:
                    return "invalid", None, err, False
                db.add(user)
            else:
                user = existing
                handle_changed = (user.cf_handle or "").lower() != handle.lower()
                if handle_changed:
                    db.execute(
                        delete(SolvedProblem).where(
                            SolvedProblem.telegram_chat_id == chat_id
                        )
                    )
                user.cf_handle = handle
                user.min_rating = auto_min
                user.is_active = True
                ok, err = _apply_time_and_target_settings(
                    db,
                    user,
                    daily_target=daily_target,
                    reminder_start_minute=reminder_start_minute,
                    final_call_minute=final_call_minute,
                )
                if not ok:
                    db.rollback()
                    return "invalid", None, err, False

            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                return (
                    "taken",
                    None,
                    "That Codeforces handle is already registered by another account. Please pick a different handle.",
                    False,
                )

            if not seed_history(db, user):
                db.rollback()
                return (
                    "cf_error",
                    None,
                    "Codeforces is slow right now, try again in a minute.",
                    False,
                )

            backfill_streak(db, user)
            db.commit()
            db.refresh(user)
            return "ok", user, "", created_new
        except Exception:
            db.rollback()
            logger.exception("Failed finalizing onboarding for chat_id=%s mode=%s", chat_id, mode)
            return "error", None, "Something went wrong, please try again.", False
