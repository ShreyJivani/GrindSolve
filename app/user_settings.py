"""Validated per-user reminder and contest alert settings and formatting helpers."""

import re
from typing import Any

from sqlalchemy.orm import Session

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
    return {
        "reminders_enabled": bool(user.reminders_enabled),
        "reminder_start_minute": int(user.reminder_start_minute),
        "reminder_interval_minutes": int(user.reminder_interval_minutes),
        "final_call_enabled": bool(user.final_call_enabled),
        "final_call_minute": int(user.final_call_minute),
        "contest_alerts_enabled": bool(user.contest_alerts_enabled),
        "contest_divs": parse_contest_divs(user.contest_divs),
        "contest_alert_day": bool(user.contest_alert_day),
        "contest_alert_hour": bool(user.contest_alert_hour),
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
    if minute > int(user.final_call_minute) - STEP_MINUTES:
        return (
            False,
            f"Reminder start must be at least 30 minutes before final call "
            f"({format_minute(int(user.final_call_minute))}).",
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
    if minute < int(user.reminder_start_minute) + STEP_MINUTES:
        return (
            False,
            f"Final call must be at least 30 minutes after reminder start "
            f"({format_minute(int(user.reminder_start_minute))}).",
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

    current = set(parse_contest_divs(user.contest_divs))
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
