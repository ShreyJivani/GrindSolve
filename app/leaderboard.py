"""Database-only leaderboard ranking and formatting helpers."""

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import DailyLog, SolvedProblem, User
from app.timeutils import today_ist


def get_leaderboard(db: Session, chat_id: int) -> dict[str, Any]:
    """Return top 10 active users, requesting user's rank ('me'), and active count ('total')."""
    today = today_ist()

    solved_counts_sq = (
        select(
            SolvedProblem.telegram_chat_id.label("chat_id"),
            func.count(SolvedProblem.id).label("solved_total"),
        )
        .group_by(SolvedProblem.telegram_chat_id)
        .subquery()
    )

    today_logs_sq = (
        select(
            DailyLog.telegram_chat_id.label("chat_id"),
            DailyLog.status.label("today_status"),
        )
        .where(DailyLog.log_date == today)
        .subquery()
    )

    stmt = (
        select(
            User.telegram_chat_id,
            User.cf_handle,
            func.coalesce(User.current_streak, 0).label("current_streak"),
            func.coalesce(User.longest_streak, 0).label("longest_streak"),
            func.coalesce(solved_counts_sq.c.solved_total, 0).label("solved_total"),
            today_logs_sq.c.today_status,
        )
        .outerjoin(solved_counts_sq, solved_counts_sq.c.chat_id == User.telegram_chat_id)
        .outerjoin(today_logs_sq, today_logs_sq.c.chat_id == User.telegram_chat_id)
        .where(User.is_active.is_(True), User.cf_handle.is_not(None))
        .order_by(
            func.coalesce(User.current_streak, 0).desc(),
            func.coalesce(User.longest_streak, 0).desc(),
            func.coalesce(solved_counts_sq.c.solved_total, 0).desc(),
            User.cf_handle.asc(),
        )
    )

    rows = db.execute(stmt).all()

    top: list[dict[str, Any]] = []
    me: dict[str, Any] | None = None

    for rank, row in enumerate(rows, start=1):
        cur = 0 if row.current_streak is None else max(0, int(row.current_streak))
        best = max(cur, 0 if row.longest_streak is None else int(row.longest_streak))
        entry = {
            "rank": rank,
            "cf_handle": row.cf_handle or "coder",
            "current_streak": cur,
            "longest_streak": best,
            "done_today": (row.today_status or "") == "COMPLETED",
        }
        if rank <= 10:
            top.append(entry)
        if row.telegram_chat_id == chat_id:
            me = entry

    return {
        "top": top,
        "me": me,
        "total": len(rows),
    }
