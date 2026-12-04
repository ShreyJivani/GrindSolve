"""Backfill historical streaks and past daily_logs from solved_problems."""

from collections import defaultdict
from datetime import date, datetime, timedelta
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import DailyLog, SolvedProblem, User
from app.timeutils import IST, today_ist

logger = logging.getLogger(__name__)


def _to_ist(dt: datetime) -> datetime:
    """Return a timezone-aware IST datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def backfill_streak(db: Session, user: User) -> dict[str, int]:
    """Recalculate historical streaks and create missing past COMPLETED daily_logs."""
    orig_current = user.current_streak
    orig_longest = user.longest_streak

    try:
        today = today_ist()
        yesterday = today - timedelta(days=1)
        cutoff_date = today - timedelta(days=365)

        enforce_min_rating = user.min_rating is not None and user.min_rating > 0
        goal = user.daily_target if user.daily_target > 0 else 1

        solve_rows = db.execute(
            select(SolvedProblem.solved_at, SolvedProblem.rating).where(
                SolvedProblem.telegram_chat_id == user.telegram_chat_id
            )
        ).all()

        counts_by_day: dict[date, int] = defaultdict(int)
        for solved_at, rating in solve_rows:
            if enforce_min_rating:
                if rating is None or rating < user.min_rating:
                    continue
            solve_day = _to_ist(solved_at).date()
            # Ignore today; the live poller handles today's progress.
            if solve_day >= today:
                continue
            counts_by_day[solve_day] += 1

        completed_past_days = {
            d: cnt for d, cnt in counts_by_day.items() if cnt >= goal
        }

        # Unbroken chain ending yesterday.
        run_through_yesterday = 0
        cursor = yesterday
        while cursor in completed_past_days:
            run_through_yesterday += 1
            cursor -= timedelta(days=1)

        today_log = db.scalar(
            select(DailyLog).where(
                DailyLog.telegram_chat_id == user.telegram_chat_id,
                DailyLog.log_date == today,
            )
        )
        today_bonus = 1 if (today_log is not None and today_log.status == "COMPLETED") else 0

        new_current = run_through_yesterday + today_bonus
        user.current_streak = max(user.current_streak, new_current)

        # Longest unbroken chain anywhere in past history (excluding today).
        longest_historical_run = 0
        if completed_past_days:
            streak = 0
            prev_day: date | None = None
            for d in sorted(completed_past_days):
                if prev_day is not None and d == prev_day + timedelta(days=1):
                    streak += 1
                else:
                    streak = 1
                if streak > longest_historical_run:
                    longest_historical_run = streak
                prev_day = d

        user.longest_streak = max(
            user.longest_streak,
            longest_historical_run,
            user.current_streak,
        )

        # Insert missing COMPLETED daily_logs for past completed days in the last 365 days.
        eligible_days = [
            d for d in sorted(completed_past_days) if cutoff_date <= d < today
        ]
        days_created = 0
        if eligible_days:
            existing_log_dates = set(
                db.scalars(
                    select(DailyLog.log_date).where(
                        DailyLog.telegram_chat_id == user.telegram_chat_id,
                        DailyLog.log_date >= cutoff_date,
                        DailyLog.log_date < today,
                    )
                )
            )
            missing_rows: list[dict[str, Any]] = [
                {
                    "telegram_chat_id": user.telegram_chat_id,
                    "log_date": d,
                    "status": "COMPLETED",
                    "problems_solved_count": completed_past_days[d],
                    "reminders_sent": 0,
                    "last_reminded_at": None,
                }
                for d in eligible_days
                if d not in existing_log_dates
            ]
            days_created = len(missing_rows)

            chunk_size = 500
            for i in range(0, len(missing_rows), chunk_size):
                stmt = (
                    pg_insert(DailyLog)
                    .values(missing_rows[i : i + chunk_size])
                    .on_conflict_do_nothing(constraint="uq_daily_logs_user_date")
                )
                db.execute(stmt)

        db.commit()
        return {
            "current_streak": user.current_streak,
            "longest_streak": user.longest_streak,
            "days_created": days_created,
        }
    except Exception:
        db.rollback()
        logger.exception("Failed backfilling streak for chat_id=%s", user.telegram_chat_id)
        return {
            "current_streak": orig_current,
            "longest_streak": orig_longest,
            "days_created": 0,
        }
