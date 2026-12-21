"""Poller service connecting the Codeforces API client to the PostgreSQL database."""

from datetime import date, datetime
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.codeforces import (
    CFBlocked,
    CFRateLimited,
    CFUnavailable,
    fetch_all_submissions,
    fetch_recent_submissions,
    problem_key,
    todays_new_solves,
)
from app.models import DailyLog, SolvedProblem, User
from app.timeutils import IST, ist_day_window, now_ist as current_now_ist, today_ist

logger = logging.getLogger(__name__)


def get_or_create_daily_log(db: Session, user: User, day: date) -> DailyLog:
    """Return the daily_logs row for (user, day), creating it with status PENDING if missing."""
    log = db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == user.telegram_chat_id,
            DailyLog.log_date == day,
        )
    )
    if log is not None:
        return log

    log = DailyLog(
        telegram_chat_id=user.telegram_chat_id,
        log_date=day,
        status="PENDING",
        problems_solved_count=0,
        reminders_sent=0,
    )
    db.add(log)
    db.flush()
    return log


def seed_history(db: Session, user: User) -> bool:
    """Fetch full CF history for user and insert earliest OK solve per problem key."""
    if not user.cf_handle:
        return False

    try:
        submissions = fetch_all_submissions(user.cf_handle)
    except (CFRateLimited, CFUnavailable) as exc:
        logger.warning("Codeforces busy while seeding history for chat_id=%s: %s", user.telegram_chat_id, exc)
        return False
    if submissions is None:
        return False

    try:
        # Keep the earliest accepted submission per problem_key.
        earliest_by_key: dict[str, dict[str, Any]] = {}
        for sub in submissions:
            if sub.get("verdict") != "OK":
                continue

            created_ts = sub.get("creationTimeSeconds")
            if not isinstance(created_ts, (int, float)) or isinstance(created_ts, bool):
                continue

            problem = sub.get("problem")
            if not isinstance(problem, dict):
                continue

            key = problem_key(problem)[:255]
            existing = earliest_by_key.get(key)
            if existing is not None and created_ts >= existing["created_ts"]:
                continue

            rating = problem.get("rating")
            clean_rating = rating if isinstance(rating, int) and not isinstance(rating, bool) else None
            tags_str = ",".join(str(tag) for tag in (problem.get("tags") or []))
            earliest_by_key[key] = {
                "created_ts": created_ts,
                "problem_name": str(problem.get("name", ""))[:255],
                "rating": clean_rating,
                "tags": tags_str,
            }

        existing_keys = set(
            db.scalars(
                select(SolvedProblem.problem_key).where(
                    SolvedProblem.telegram_chat_id == user.telegram_chat_id
                )
            )
        )

        new_rows: list[dict[str, Any]] = []
        for key, info in earliest_by_key.items():
            if key in existing_keys:
                continue
            new_rows.append(
                {
                    "telegram_chat_id": user.telegram_chat_id,
                    "problem_key": key,
                    "problem_name": info["problem_name"],
                    "rating": info["rating"],
                    "tags": info["tags"],
                    "solved_at": datetime.fromtimestamp(info["created_ts"], tz=IST),
                }
            )

        # Batch multi-row inserts (500/chunk) so seeding thousands of solves over Neon stays fast.
        chunk_size = 500
        for i in range(0, len(new_rows), chunk_size):
            stmt = (
                pg_insert(SolvedProblem)
                .values(new_rows[i : i + chunk_size])
                .on_conflict_do_nothing(constraint="uq_solved_problems_user_problem")
            )
            db.execute(stmt)
        db.commit()
        return True
    except Exception:
        db.rollback()
        logger.exception("Failed seeding history for chat_id=%s", user.telegram_chat_id)
        return False


def _as_ist(dt: datetime) -> datetime:
    """Return a timezone-aware IST datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _fetch_submissions_for_day(
    handle: str,
    target_day: date,
    ref_day: date,
    day_start_ts: int,
) -> list[dict[str, Any]] | None:
    """Fetch enough recent submissions to cover `target_day`, guarding against truncation.

    For today, uses the default count=100 call. For pending past days, fetches a larger
    window (300..1000) and returns None if the response is still truncated at/after
    `day_start_ts` so a day is never falsely marked MISSED.
    """
    if target_day >= ref_day:
        return fetch_recent_submissions(handle)

    days_ago = max(1, (ref_day - target_day).days)
    count = min(1000, max(300, 100 * (days_ago + 2)))
    submissions = fetch_recent_submissions(handle, count=count)
    if submissions is None:
        return None

    def _oldest_ts(rows: list[dict[str, Any]]) -> float | None:
        timestamps = [
            float(s["creationTimeSeconds"])
            for s in rows
            if isinstance(s.get("creationTimeSeconds"), (int, float))
            and not isinstance(s.get("creationTimeSeconds"), bool)
        ]
        return min(timestamps) if timestamps else None

    oldest = _oldest_ts(submissions)
    if len(submissions) >= count and oldest is not None and oldest >= day_start_ts:
        if count < 1000:
            submissions = fetch_recent_submissions(handle, count=1000)
            if submissions is None:
                return None
            oldest = _oldest_ts(submissions)
            if len(submissions) >= 1000 and oldest is not None and oldest >= day_start_ts:
                logger.warning(
                    "Submission history still truncated inside pending day %s; deferring rollover check.",
                    target_day,
                )
                return None
        else:
            logger.warning(
                "Submission history truncated at count=1000 inside pending day %s; deferring rollover check.",
                target_day,
            )
            return None
    return submissions


def poll_user(
    db: Session,
    user: User,
    day: date | None = None,
    *,
    commit: bool = True,
    daily_log: DailyLog | None = None,
    solved_rows: list[tuple[str, datetime]] | None = None,
    checked_at: datetime | None = None,
) -> str:
    """Poll Codeforces for `day` (default today IST), update daily_log and streaks, and return status.

    When `commit=False`, callers manage the outer transaction (typically via batched run_tick)
    and any DB error rolls back only this user's savepoint.
    """
    if not user.is_active or not user.cf_handle:
        return "inactive"

    chat_id = user.telegram_chat_id
    log_prepassed = daily_log is not None

    try:
        ref_dt = _as_ist(checked_at) if checked_at is not None else current_now_ist()
        target_day = day if day is not None else ref_dt.date()
        start_ts, _ = ist_day_window(target_day)

        if daily_log is None:
            daily_log = get_or_create_daily_log(db, user, target_day)
            if daily_log.status == "COMPLETED":
                return "already_done"
            submissions = _fetch_submissions_for_day(user.cf_handle, target_day, ref_dt.date(), start_ts)
            if submissions is None:
                if commit:
                    db.rollback()
                return "skipped"
        else:
            if daily_log.status == "COMPLETED":
                return "already_done"
            # Fetch before adding/flushing a prepassed log so API failures leave no DB writes.
            submissions = _fetch_submissions_for_day(user.cf_handle, target_day, ref_dt.date(), start_ts)
            if submissions is None:
                return "skipped"

        day_start_dt = datetime.fromtimestamp(start_ts, tz=IST)

        if solved_rows is not None:
            already_solved_keys = {
                key for key, solved_at in solved_rows if _as_ist(solved_at) < day_start_dt
            }
            existing_keys = {key for key, _ in solved_rows}
        else:
            # Problems solved before target_day's IST start must not count as that day's solves.
            already_solved_keys = set(
                db.scalars(
                    select(SolvedProblem.problem_key).where(
                        SolvedProblem.telegram_chat_id == chat_id,
                        SolvedProblem.solved_at < day_start_dt,
                    )
                )
            )
            existing_keys = set(
                db.scalars(
                    select(SolvedProblem.problem_key).where(
                        SolvedProblem.telegram_chat_id == chat_id
                    )
                )
            )

        qualifying_today = todays_new_solves(
            submissions,
            already_solved_keys=already_solved_keys,
            min_rating=user.min_rating,
            count_repeats=user.count_repeats,
            count_attempts=user.count_attempts,
            day=target_day,
        )

        # Only record genuinely new accepted ("OK") problems so solved_problems stays truthful.
        new_solves_rows: list[dict[str, Any]] = []
        for item in qualifying_today:
            if item.get("verdict") != "OK":
                continue
            key = item["key"][:255]
            if key in existing_keys:
                continue
            existing_keys.add(key)
            new_solves_rows.append(
                {
                    "telegram_chat_id": chat_id,
                    "problem_key": key,
                    "problem_name": item["name"][:255],
                    "rating": item["rating"],
                    "tags": ",".join(item["tags"]),
                    "solved_at": item["solved_at"],
                }
            )

        solved_count = len(qualifying_today)
        daily_goal = user.daily_target if user.daily_target > 0 else 1

        def _apply_updates() -> str:
            if log_prepassed and daily_log not in db:
                db.add(daily_log)
                db.flush()

            if new_solves_rows:
                db.execute(
                    pg_insert(SolvedProblem)
                    .values(new_solves_rows)
                    .on_conflict_do_nothing(constraint="uq_solved_problems_user_problem")
                )

            daily_log.problems_solved_count = solved_count
            user.last_checked_at = (
                _as_ist(checked_at) if checked_at is not None else current_now_ist()
            )
            if solved_count >= daily_goal:
                # Guard ensures streak is incremented at most once per day.
                if daily_log.status != "COMPLETED":
                    daily_log.status = "COMPLETED"
                    user.current_streak += 1
                    if user.current_streak > user.longest_streak:
                        user.longest_streak = user.current_streak
                return "completed"
            if solved_count > 0:
                return "progress"
            return "no_new_solves"

        if commit:
            outcome = _apply_updates()
            db.commit()
        else:
            with db.begin_nested():
                outcome = _apply_updates()

        if solved_rows is not None and new_solves_rows:
            for row in new_solves_rows:
                solved_rows.append((row["problem_key"], row["solved_at"]))

        return outcome
    except (CFBlocked, CFRateLimited, CFUnavailable):
        if commit:
            db.rollback()
        raise
    except Exception:
        if commit:
            db.rollback()
        logger.exception("Error polling user chat_id=%s", chat_id)
        return "error"
