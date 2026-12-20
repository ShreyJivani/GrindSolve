"""Validated per-user reminder, goal, rule, buddy, and contest settings helpers."""

import hashlib
import hmac
import re
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import User

ALLOWED_INTERVALS: list[int] = [30, 60, 90, 120, 180]
ALLOWED_DIVS: list[str] = ["1", "2", "3", "4", "edu", "other"]

DIV_LABELS: dict[str, str] = {
    "1": "Div. 1",
    "2": "Div. 2",
    "3": "Div. 3",
    "4": "Div. 4",
    "edu": "Educational",
    "other": "Other",
}

REMINDER_START_MIN = 5 * 60     # 05:00 IST (300)
REMINDER_START_MAX = 22 * 60    # 22:00 IST (1320)
FINAL_CALL_MIN = 12 * 60        # 12:00 IST (720)
FINAL_CALL_MAX = 23 * 60 + 30   # 23:30 IST (1410)
STEP_MINUTES = 30
DAILY_TARGET_MIN = 1
DAILY_TARGET_MAX = 10
MIN_RATING_MIN = 800
MIN_RATING_MAX = 3500
RATING_PRESETS: list[int] = [0, 800, 1000, 1200, 1400, 1600, 1800, 2000]
RECOMMEND_RANGE_MIN = 800
RECOMMEND_RANGE_MAX = 3500
RECOMMEND_STEP = 100
RECOMMEND_PRESETS: list[tuple[int, int]] = [
    (800, 1000),
    (1000, 1200),
    (1200, 1400),
    (1400, 1600),
    (1600, 1800),
    (1800, 2000),
    (2000, 2400),
]
_BUDDY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")


def _is_strict_int(value: Any) -> bool:
    """Return True only for genuine integers (rejecting bools)."""
    return isinstance(value, int) and not isinstance(value, bool)


def format_minute(minute: int) -> str:
    """Format minutes since midnight (0..1439) as e.g. '6:30 PM'."""
    if not _is_strict_int(minute) or minute < 0 or minute >= 1440:
        raise ValueError(f"Invalid minute of day: {minute!r}")
    hour24, rem = divmod(minute, 60)
    period = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12
    if hour12 == 0:
        hour12 = 12
    return f"{hour12}:{rem:02d} {period}"


def format_minute_short(minute: int) -> str:
    """Format minutes since midnight (0..1439) as '6 PM' on the hour or '6:30 PM'."""
    if not _is_strict_int(minute) or minute < 0 or minute >= 1440:
        raise ValueError(f"Invalid minute of day: {minute!r}")
    hour24, rem = divmod(minute, 60)
    period = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12
    if hour12 == 0:
        hour12 = 12
    if rem == 0:
        return f"{hour12} {period}"
    return f"{hour12}:{rem:02d} {period}"


def auto_min_rating_for_cf_rating(rating: int | None) -> int:
    """Map a user's Codeforces rating to automatic streak min_rating."""
    if not _is_strict_int(rating) or rating < 1200:
        return 800
    if rating <= 1599:
        return 1000
    if rating <= 1899:
        return 1200
    return 1400


def describe_interval(minutes: int) -> str:
    """Format a reminder interval in minutes as e.g. 'every 1 h 30 min'."""
    if not _is_strict_int(minutes) or minutes <= 0:
        return "invalid interval"
    hours, rem = divmod(minutes, 60)
    if hours == 0:
        return f"every {rem} min"
    if rem == 0:
        return f"every {hours} h"
    return f"every {hours} h {rem} min"


def parse_interval(value: int | str) -> int | None:
    """Parse an integer or interval string (e.g. '90', '1 h 30 min', '2h') into minutes."""
    if _is_strict_int(value):
        return int(value) if value in ALLOWED_INTERVALS else None
    if not isinstance(value, str):
        return None

    text = value.strip().lower()
    if not text:
        return None
    if text.isdigit():
        parsed = int(text)
        return parsed if parsed in ALLOWED_INTERVALS else None

    cleaned = text.removeprefix("every").strip()
    m = re.fullmatch(
        r"(?:(\d+)\s*h(?:ours?|rs?)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?",
        cleaned,
    )
    if not m or (m.group(1) is None and m.group(2) is None):
        return None
    hours = int(m.group(1)) if m.group(1) else 0
    mins = int(m.group(2)) if m.group(2) else 0
    total = hours * 60 + mins
    return total if total in ALLOWED_INTERVALS else None


def parse_contest_divs(raw: str | None) -> list[str]:
    """Parse a comma-separated contest_divs string into canonical ALLOWED_DIVS order."""
    if not raw:
        return []
    tokens = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return [div for div in ALLOWED_DIVS if div in tokens]


def format_contest_divs(divs: list[str] | set[str]) -> str:
    """Format selected division tokens as human-readable labels."""
    ordered = [DIV_LABELS[d] for d in ALLOWED_DIVS if d in divs]
    return ", ".join(ordered) if ordered else "None"


def get_settings(user: User) -> dict[str, Any]:
    """Return a clean dictionary of all reminder and contest settings for a user."""
    raw_divs = "3,4" if user.contest_divs is None else user.contest_divs
    return {
        "reminders_enabled": True if user.reminders_enabled is None else bool(user.reminders_enabled),
        "reminder_start_minute": 1080 if user.reminder_start_minute is None else int(user.reminder_start_minute),
        "reminder_interval_minutes": 60 if user.reminder_interval_minutes is None else int(user.reminder_interval_minutes),
        "final_call_enabled": True if user.final_call_enabled is None else bool(user.final_call_enabled),
        "final_call_minute": 1320 if user.final_call_minute is None else int(user.final_call_minute),
        "contest_alerts_enabled": True if user.contest_alerts_enabled is None else bool(user.contest_alerts_enabled),
        "contest_divs": parse_contest_divs(raw_divs),
        "contest_alert_day": True if user.contest_alert_day is None else bool(user.contest_alert_day),
        "contest_alert_hour": True if user.contest_alert_hour is None else bool(user.contest_alert_hour),
    }


def _commit(db: Session | None) -> None:
    if db is not None:
        db.commit()


def _set_bool_field(
    db: Session | None,
    user: User,
    attr: str,
    enabled: bool,
    label: str,
) -> tuple[bool, str]:
    """Validate and update a boolean setting field."""
    if not isinstance(enabled, bool):
        return False, f"{label} must be True or False."
    setattr(user, attr, enabled)
    _commit(db)
    state = "enabled" if enabled else "disabled"
    return True, f"{label} {state}."


def set_reminders_enabled(db: Session | None, user: User, enabled: bool) -> tuple[bool, str]:
    """Enable or disable daily streak reminders for a user."""
    return _set_bool_field(db, user, "reminders_enabled", enabled, "Daily reminders")


def set_final_call_enabled(db: Session | None, user: User, enabled: bool) -> tuple[bool, str]:
    """Enable or disable final call notifications for a user."""
    return _set_bool_field(db, user, "final_call_enabled", enabled, "Final call")


def set_contest_alerts_enabled(db: Session | None, user: User, enabled: bool) -> tuple[bool, str]:
    """Enable or disable contest alert notifications for a user."""
    return _set_bool_field(db, user, "contest_alerts_enabled", enabled, "Contest alerts")


def set_reminder_start(db: Session | None, user: User, minute: int) -> tuple[bool, str]:
    """Set reminder start time in IST minutes after midnight (05:00-22:00, step 30)."""
    if not _is_strict_int(minute):
        return False, "Reminder start must be an integer number of minutes."
    if minute < REMINDER_START_MIN or minute > REMINDER_START_MAX:
        return (
            False,
            f"Reminder start must be between {format_minute(REMINDER_START_MIN)} "
            f"and {format_minute(REMINDER_START_MAX)}.",
        )
    if minute % STEP_MINUTES != 0:
        return False, "Reminder start must be on a 30-minute boundary."
    current_fc = 1320 if user.final_call_minute is None else int(user.final_call_minute)
    if minute > current_fc - STEP_MINUTES:
        return (
            False,
            f"Reminder start must be at least 30 minutes before final call "
            f"({format_minute(current_fc)}).",
        )

    user.reminder_start_minute = minute
    user.reminder_start_time = f"{minute // 60:02d}:{minute % 60:02d}"
    _commit(db)
    return True, f"Reminder start set to {format_minute(minute)} IST."


def set_interval(db: Session | None, user: User, minutes: int) -> tuple[bool, str]:
    """Set reminder repeat interval from ALLOWED_INTERVALS."""
    if not _is_strict_int(minutes) or minutes not in ALLOWED_INTERVALS:
        allowed_str = ", ".join(describe_interval(m) for m in ALLOWED_INTERVALS)
        return False, f"Interval must be one of: {allowed_str}."

    user.reminder_interval_minutes = minutes
    _commit(db)
    return True, f"Reminder interval set to {describe_interval(minutes)}."


def set_final_call_minute(db: Session | None, user: User, minute: int) -> tuple[bool, str]:
    """Set final call time in IST minutes after midnight (12:00-23:30, step 30)."""
    if not _is_strict_int(minute):
        return False, "Final call must be an integer number of minutes."
    if minute < FINAL_CALL_MIN or minute > FINAL_CALL_MAX:
        return (
            False,
            f"Final call must be between {format_minute(FINAL_CALL_MIN)} "
            f"and {format_minute(FINAL_CALL_MAX)}.",
        )
    if minute % STEP_MINUTES != 0:
        return False, "Final call must be on a 30-minute boundary."
    current_start = 1080 if user.reminder_start_minute is None else int(user.reminder_start_minute)
    if minute < current_start + STEP_MINUTES:
        return (
            False,
            f"Final call must be at least 30 minutes after reminder start "
            f"({format_minute(current_start)}).",
        )

    user.final_call_minute = minute
    user.final_call_time = f"{minute // 60:02d}:{minute % 60:02d}"
    _commit(db)
    return True, f"Final call set to {format_minute(minute)} IST."


def toggle_contest_div(db: Session | None, user: User, token: str) -> tuple[bool, str]:
    """Toggle one division token in user.contest_divs, keeping at least one selected."""
    if not isinstance(token, str):
        return False, "Division token must be a string."
    normalized = token.strip().lower()
    if normalized not in ALLOWED_DIVS:
        return False, f"Unknown division '{token}'. Allowed: {', '.join(ALLOWED_DIVS)}."

    raw_divs = "3,4" if user.contest_divs is None else user.contest_divs
    current = set(parse_contest_divs(raw_divs))
    if normalized in current:
        if len(current) <= 1:
            return False, "At least one contest division must stay selected."
        current.remove(normalized)
        action = "Removed"
    else:
        current.add(normalized)
        action = "Added"

    user.contest_divs = ",".join(d for d in ALLOWED_DIVS if d in current)
    _commit(db)
    return True, f"{action} {DIV_LABELS[normalized]}."


def set_contest_timing(
    db: Session | None, user: User, day: bool, hour: bool
) -> tuple[bool, str]:
    """Update contest alert timing toggles, requiring at least one enabled."""
    if not isinstance(day, bool) or not isinstance(hour, bool):
        return False, "Contest alert timing values must be booleans."
    if not day and not hour:
        return False, "At least one contest alert timing (day or hour) must be enabled."

    user.contest_alert_day = day
    user.contest_alert_hour = hour
    _commit(db)

    parts = []
    if day:
        parts.append("1 day before")
    if hour:
        parts.append("1 hour before")
    return True, f"Contest timing set to: {' & '.join(parts)}."


def set_daily_target(db: Session | None, user: User, target: int) -> tuple[bool, str]:
    """Set daily problem count target between 1 and 10."""
    if not _is_strict_int(target) or target < DAILY_TARGET_MIN or target > DAILY_TARGET_MAX:
        return False, f"Daily target must be between {DAILY_TARGET_MIN} and {DAILY_TARGET_MAX}."
    user.daily_target = target
    _commit(db)
    return True, f"Daily target set to {target}."


def set_min_rating(db: Session | None, user: User, rating: int) -> tuple[bool, str]:
    """Set minimum Codeforces rating (0 = no minimum, or 800..3500)."""
    if not _is_strict_int(rating):
        return False, "Minimum rating must be an integer."
    if rating != 0 and (rating < MIN_RATING_MIN or rating > MIN_RATING_MAX):
        return False, f"Minimum rating must be 0 (no minimum) or between {MIN_RATING_MIN} and {MIN_RATING_MAX}."
    user.min_rating = rating
    _commit(db)
    if rating == 0:
        return True, "Minimum rating disabled (0)."
    return True, f"Minimum rating set to {rating}."


def effective_recommend_bounds(user: User) -> tuple[int, int]:
    """Return active (min, max) rating band: saved custom range or Auto (min_rating or 800, +200)."""
    if user.recommend_min is not None and user.recommend_max is not None:
        return int(user.recommend_min), int(user.recommend_max)
    raw_low = user.min_rating if (user.min_rating is not None and user.min_rating > 0) else RECOMMEND_RANGE_MIN
    clamped_low = max(RECOMMEND_RANGE_MIN, min(RECOMMEND_RANGE_MAX, int(raw_low)))
    low = max(RECOMMEND_RANGE_MIN, (clamped_low // RECOMMEND_STEP) * RECOMMEND_STEP)
    high = min(low + 200, RECOMMEND_RANGE_MAX)
    return low, high


def describe_recommend_range(user: User) -> str:
    """Format user's saved recommendation range as 'Auto' or '<min>-<max>'."""
    if user.recommend_min is None or user.recommend_max is None:
        return "Auto"
    return f"{int(user.recommend_min)}-{int(user.recommend_max)}"


def _validate_recommend_bounds(min_rating: Any, max_rating: Any) -> tuple[bool, str]:
    """Validate that min_rating and max_rating are multiples of 100 within 800..3500 and min <= max."""
    if not _is_strict_int(min_rating) or not _is_strict_int(max_rating):
        return False, "Recommendation min and max must be whole numbers."
    if min_rating < RECOMMEND_RANGE_MIN or min_rating > RECOMMEND_RANGE_MAX:
        return (
            False,
            f"Minimum rating must be between {RECOMMEND_RANGE_MIN} and {RECOMMEND_RANGE_MAX}.",
        )
    if max_rating < RECOMMEND_RANGE_MIN or max_rating > RECOMMEND_RANGE_MAX:
        return (
            False,
            f"Maximum rating must be between {RECOMMEND_RANGE_MIN} and {RECOMMEND_RANGE_MAX}.",
        )
    if min_rating % RECOMMEND_STEP != 0 or max_rating % RECOMMEND_STEP != 0:
        return False, "Recommendation ratings must be multiples of 100."
    if max_rating < min_rating:
        return False, f"Minimum rating ({min_rating}) cannot be higher than maximum ({max_rating})."
    return True, ""


def parse_range_text(raw: str) -> tuple[int, int] | None:
    """Parse '1200-1500', '1200 - 1500', or '1200 1500' into validated (min, max) or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", text) or re.fullmatch(r"(\d+)\s+(\d+)", text)
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2))
    ok, _ = _validate_recommend_bounds(lo, hi)
    if not ok:
        return None
    return lo, hi


def set_recommend_range(
    db: Session | None,
    user: User,
    min_rating: int,
    max_rating: int,
) -> tuple[bool, str]:
    """Persist a custom recommendation range [min_rating, max_rating] after validation."""
    ok, err = _validate_recommend_bounds(min_rating, max_rating)
    if not ok:
        return False, err
    user.recommend_min = int(min_rating)
    user.recommend_max = int(max_rating)
    _commit(db)
    return True, f"Recommendation range set to {int(min_rating)}-{int(max_rating)}."


def set_recommend_auto(db: Session | None, user: User) -> tuple[bool, str]:
    """Reset recommendation range to Auto mode (recommend_min/max = NULL)."""
    user.recommend_min = None
    user.recommend_max = None
    _commit(db)
    return True, "Recommendation range set to Auto."


def step_recommend_min(db: Session | None, user: User, delta: int) -> tuple[bool, str]:
    """Adjust recommendation min by delta (starting from effective Auto band if currently Auto)."""
    if not _is_strict_int(delta) or delta == 0:
        return False, "Rating step must be a non-zero whole number."
    cur_min, cur_max = effective_recommend_bounds(user)
    new_min = cur_min + delta
    if new_min > cur_max:
        return False, f"Minimum rating cannot exceed maximum ({cur_max})."
    return set_recommend_range(db, user, new_min, cur_max)


def step_recommend_max(db: Session | None, user: User, delta: int) -> tuple[bool, str]:
    """Adjust recommendation max by delta (starting from effective Auto band if currently Auto)."""
    if not _is_strict_int(delta) or delta == 0:
        return False, "Rating step must be a non-zero whole number."
    cur_min, cur_max = effective_recommend_bounds(user)
    new_max = cur_max + delta
    if new_max < cur_min:
        return False, f"Maximum rating cannot be below minimum ({cur_min})."
    return set_recommend_range(db, user, cur_min, new_max)


def set_count_repeats(db: Session | None, user: User, enabled: bool) -> tuple[bool, str]:
    """Enable or disable counting previously solved problems toward daily targets."""
    return _set_bool_field(db, user, "count_repeats", enabled, "Count repeats")


def set_count_attempts(db: Session | None, user: User, enabled: bool) -> tuple[bool, str]:
    """Enable or disable counting non-OK submission attempts toward daily targets."""
    return _set_bool_field(db, user, "count_attempts", enabled, "Count attempts")


def set_buddy_chat_id(
    db: Session | None, user: User, buddy_chat_id: int | None
) -> tuple[bool, str]:
    """Set or clear a user's accountability buddy chat ID."""
    if buddy_chat_id is None:
        user.buddy_chat_id = None
        _commit(db)
        return True, "Buddy notifications turned off."
    if not _is_strict_int(buddy_chat_id) or buddy_chat_id == 0:
        return False, "Buddy chat ID cannot be 0."
    if buddy_chat_id == user.telegram_chat_id:
        return False, "You cannot set yourself as your own buddy."
    user.buddy_chat_id = buddy_chat_id
    _commit(db)
    return True, f"Buddy chat ID set to {buddy_chat_id}."


def _buddy_hmac_key() -> bytes:
    """Return signing key for buddy invites (WEBHOOK_SECRET fallback to bot token)."""
    secret = settings.webhook_secret or settings.telegram_bot_token
    return secret.encode("utf-8")


def make_buddy_token(inviter_chat_id: int) -> str:
    """Build signed '<inviter_chat_id>_<sig10>' buddy invite payload (<= 64 chars)."""
    if not _is_strict_int(inviter_chat_id) or inviter_chat_id == 0:
        raise ValueError("Invalid inviter_chat_id for buddy invite.")
    msg = str(inviter_chat_id).encode("utf-8")
    sig = hmac.new(_buddy_hmac_key(), msg, hashlib.sha256).hexdigest()[:10]
    payload = f"{inviter_chat_id}_{sig}"
    if not _BUDDY_TOKEN_RE.fullmatch(payload):
        raise ValueError("Generated buddy payload exceeded format constraints.")
    return payload


def verify_buddy_token(raw_token: str) -> int | None:
    """Verify signed buddy invite token/payload in constant time, returning inviter_chat_id or None."""
    if not isinstance(raw_token, str):
        return None
    payload = raw_token.strip()
    if payload.startswith("buddy_"):
        payload = payload[len("buddy_") :]
    if not _BUDDY_TOKEN_RE.fullmatch(payload):
        return None
    parts = payload.split("_")
    if len(parts) != 2:
        return None
    chat_part, sig_part = parts
    try:
        inviter_chat_id = int(chat_part)
    except ValueError:
        return None
    if inviter_chat_id == 0 or str(inviter_chat_id) != chat_part:
        return None
    expected_sig = hmac.new(
        _buddy_hmac_key(), chat_part.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:10]
    if not hmac.compare_digest(sig_part, expected_sig):
        return None
    return inviter_chat_id
