"""Read-only SQL-aggregated user stats builder (no Codeforces API calls)."""

from datetime import datetime, time, timedelta
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import DailyLog, SolvedProblem, User
from app.timeutils import IST, today_ist

_PROBLEM_KEY_RE = re.compile(r"^(\d+)([A-Za-z][A-Za-z0-9]*)$")


def _problem_url(problem_key: str) -> str | None:
    """Build a Codeforces problemset URL when problem_key matches <contestId><index>."""
    match = _PROBLEM_KEY_RE.match(problem_key)
    if match is None:
        return None
    contest_id, index = match.groups()
    return f"https://codeforces.com/problemset/problem/{contest_id}/{index}"


def get_stats(db: Session, cf_handle: str) -> dict[str, Any] | None:
    """Return public statistics for a registered handle (case-insensitive), or None."""
    cleaned = cf_handle.strip()
    if not cleaned:
        return None

    user = db.scalar(
        select(User).where(
            User.cf_handle.is_not(None),
            func.lower(User.cf_handle) == cleaned.lower(),
        )
    )
    if user is None:
        return None

    chat_id = user.telegram_chat_id
    today = today_ist()
    cutoff_date = today - timedelta(days=365)
    window_start_dt = datetime.combine(cutoff_date, time.min, tzinfo=IST)

    today_log = db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == chat_id,
            DailyLog.log_date == today,
        )
    )

    total_solved = (
        db.scalar(
            select(func.count(SolvedProblem.id)).where(
                SolvedProblem.telegram_chat_id == chat_id
            )
        )
        or 0
    )

    # Group solves by IST calendar date in PostgreSQL for the last 365 days.
    ist_date_expr = func.date(func.timezone("Asia/Kolkata", SolvedProblem.solved_at))
    activity_rows = db.execute(
        select(
            ist_date_expr.label("ist_date"),
            func.count(SolvedProblem.id).label("cnt"),
        )
        .where(
            SolvedProblem.telegram_chat_id == chat_id,
            SolvedProblem.solved_at >= window_start_dt,
        )
        .group_by(ist_date_expr)
        .order_by(ist_date_expr.asc())
    ).all()
    activity = {
        row.ist_date.isoformat(): int(row.cnt or 0)
        for row in activity_rows
        if row.ist_date is not None
    }

    completed_dates = db.scalars(
        select(DailyLog.log_date)
        .where(
            DailyLog.telegram_chat_id == chat_id,
            DailyLog.status == "COMPLETED",
            DailyLog.log_date >= cutoff_date,
        )
        .order_by(DailyLog.log_date.asc())
    )
    completed_days = [d.isoformat() for d in completed_dates if d is not None]

    # Top 15 tags aggregated via PostgreSQL unnest(string_to_array(...)).
    unnested_tag = func.btrim(
        func.unnest(func.string_to_array(SolvedProblem.tags, ","))
    ).label("tag")
    tag_subq = (
        select(unnested_tag)
        .where(
            SolvedProblem.telegram_chat_id == chat_id,
            SolvedProblem.tags != "",
        )
        .subquery()
    )
    tag_rows = db.execute(
        select(tag_subq.c.tag, func.count().label("cnt"))
        .where(tag_subq.c.tag != "")
        .group_by(tag_subq.c.tag)
        .order_by(func.count().desc(), tag_subq.c.tag.asc())
        .limit(15)
    ).all()
    tags = [{"tag": row.tag, "count": int(row.cnt)} for row in tag_rows]

    # Exact rating buckets ascending, with unrated (None) last if present.
    rating_rows = db.execute(
        select(SolvedProblem.rating, func.count(SolvedProblem.id).label("cnt"))
        .where(SolvedProblem.telegram_chat_id == chat_id)
        .group_by(SolvedProblem.rating)
        .order_by(SolvedProblem.rating.asc().nulls_last())
    ).all()
    rating_buckets = [{"rating": row.rating, "count": int(row.cnt)} for row in rating_rows]

    recent_rows = db.execute(
        select(
            SolvedProblem.problem_key,
            SolvedProblem.problem_name,
            SolvedProblem.rating,
            SolvedProblem.solved_at,
        )
        .where(SolvedProblem.telegram_chat_id == chat_id)
        .order_by(SolvedProblem.solved_at.desc(), SolvedProblem.id.desc())
        .limit(10)
    ).all()
    recent = [
        {
            "name": row.problem_name or "",
            "rating": row.rating,
            "date": (
                (
                    row.solved_at.replace(tzinfo=IST)
                    if row.solved_at.tzinfo is None
                    else row.solved_at.astimezone(IST)
                )
                .date()
                .isoformat()
                if row.solved_at is not None
                else None
            ),
            "url": _problem_url(row.problem_key) if row.problem_key else None,
        }
        for row in recent_rows
    ]

    cur_streak = 0 if user.current_streak is None else max(0, int(user.current_streak))
    best_streak = max(cur_streak, 0 if user.longest_streak is None else int(user.longest_streak))
    daily_target = 1 if (user.daily_target is None or int(user.daily_target) <= 0) else int(user.daily_target)
    today_status = (today_log.status or "PENDING") if today_log is not None else "PENDING"
    today_solved = (
        0
        if (today_log is None or today_log.problems_solved_count is None)
        else max(0, int(today_log.problems_solved_count))
    )

    return {
        "handle": user.cf_handle,
        "current_streak": cur_streak,
        "longest_streak": best_streak,
        "daily_target": daily_target,
        "today": {
            "status": today_status,
            "solved": today_solved,
            "target": daily_target,
        },
        "total_solved": int(total_solved),
        "activity": activity,
        "completed_days": completed_days,
        "tags": tags,
        "rating_buckets": rating_buckets,
        "recent": recent,
    }
