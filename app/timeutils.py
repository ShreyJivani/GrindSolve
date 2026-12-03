"""IST (Asia/Kolkata, UTC+5:30) date and day-boundary helpers."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    """Return the current timezone-aware datetime in IST."""
    return datetime.now(IST)


def today_ist() -> date:
    """Return today's calendar date in IST."""
    return now_ist().date()


def ist_day_window(target_date: date) -> tuple[int, int]:
    """Return (start_ts, end_ts) Unix timestamps for the given IST day [00:00, next day 00:00)."""
    start_dt = datetime.combine(target_date, time.min, tzinfo=IST)
    end_dt = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=IST)
    return int(start_dt.timestamp()), int(end_dt.timestamp())
