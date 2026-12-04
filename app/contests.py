"""Upcoming Div. 3 / Div. 4 Codeforces contest alerts and formatting."""

from datetime import datetime, timedelta
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.codeforces import fetch_upcoming_contests
from app.models import ContestAlert, User
from app.telegram_send import send_message
from app.timeutils import IST, now_ist as current_now_ist

logger = logging.getLogger(__name__)


def _to_ist(dt: datetime) -> datetime:
    """Return a timezone-aware IST datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _get_active_users(db: Session) -> list[User]:
    """Return all active users ordered by chat ID."""
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True))
            .order_by(User.telegram_chat_id)
        )
    )


def format_duration(duration_minutes: int) -> str:
    """Format contest duration in minutes as e.g. '2h' or '2h 15m'."""
    hours, minutes = divmod(max(0, duration_minutes), 60)
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    return f"{minutes}m"


def contest_alerts_due(
    db: Session,
    contests: list[dict[str, Any]],
    now_ist: datetime,
) -> list[tuple[dict[str, Any], str]]:
    """Return (contest, kind) pairs due now that have not yet been recorded in contest_alerts."""
    if not contests:
        return []

    current_ist = _to_ist(now_ist)
    sent_pairs = set(db.execute(select(ContestAlert.contest_id, ContestAlert.kind)).all())

    due: list[tuple[dict[str, Any], str]] = []
    for contest in contests:
        start_ist = _to_ist(contest["start"])
        delta = start_ist - current_ist
        if delta.total_seconds() <= 0:
            continue

        if delta <= timedelta(minutes=60):
            kind = "hour"
        elif delta <= timedelta(hours=24):
            kind = "day"
        else:
            continue

        if (contest["id"], kind) in sent_pairs:
            continue
        due.append((contest, kind))

    return due


def format_contest_message(
    contest: dict[str, Any],
    kind: str,
    now_ist: datetime | None = None,
) -> str:
    """Build a friendly contest reminder message for 'day' or 'hour' alerts."""
    ref_ist = current_now_ist() if now_ist is None else _to_ist(now_ist)
    start_ist = _to_ist(contest["start"])

    total_mins = max(1, round((start_ist - ref_ist).total_seconds() / 60))
    if total_mins < 60:
        starts_in = f"starts in about {total_mins} minute{'s' if total_mins != 1 else ''}"
    else:
        hrs, rem = divmod(total_mins, 60)
        if rem == 0 or hrs >= 2:
            rounded_hrs = round(total_mins / 60)
            starts_in = f"starts in about {rounded_hrs} hour{'s' if rounded_hrs != 1 else ''}"
        else:
            starts_in = f"starts in about 1 hour {rem} minute{'s' if rem != 1 else ''}"

    opening = (
        "⏰ Contest starting soon!"
        if kind == "hour"
        else "📅 Upcoming Codeforces contest!"
    )
    start_str = start_ist.strftime("%a, %d %b, %I:%M %p IST")
    dur_str = format_duration(int(contest.get("duration_minutes") or 0))
    link = f"https://codeforces.com/contest/{contest['id']}"

    return (
        f"{opening}\n"
        f"🏆 {contest['name']}\n"
        f"🕒 {start_str} ({starts_in})\n"
        f"⏳ Duration: {dur_str}\n"
        f"🔗 {link}"
    )


def _record_contest_alert(db: Session, contest_id: int, kind: str, sent_at: datetime) -> None:
    """Insert a contest_alerts row idempotently."""
    stmt = (
        pg_insert(ContestAlert)
        .values(contest_id=contest_id, kind=kind, sent_at=sent_at)
        .on_conflict_do_nothing(constraint="uq_contest_alerts_contest_kind")
    )
    db.execute(stmt)
    db.commit()


def run_contest_alerts(
    db: Session,
    now_ist: datetime | None = None,
    contests: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Send due Div. 3 / Div. 4 contest alerts outside quiet hours (23:00-07:00 IST)."""
    current_ist = current_now_ist() if now_ist is None else _to_ist(now_ist)

    # Quiet hours: between 23:00 and 07:00 IST, send nothing and record nothing.
    if current_ist.hour >= 23 or current_ist.hour < 7:
        return {"checked": 0, "sent_to": 0, "skipped": "quiet_hours"}

    if contests is None:
        contests = fetch_upcoming_contests()
        if contests is None:
            return {"checked": 0, "sent_to": 0, "skipped": "cf_error"}

    due = contest_alerts_due(db, contests, current_ist)
    if not due:
        return {"checked": len(contests), "sent_to": 0, "skipped": None}

    active_users = _get_active_users(db)
    sent_to = 0

    for contest, kind in due:
        targets = [u for u in active_users if u.is_active]
        if not targets:
            _record_contest_alert(db, contest["id"], kind, current_ist)
            continue

        msg = format_contest_message(contest, kind, now_ist=current_ist)
        ok_for_alert = 0

        for user in targets:
            try:
                res = send_message(user.telegram_chat_id, msg)
            except Exception as exc:
                logger.warning(
                    "Contest alert send failed for chat_id=%s (%s)",
                    user.telegram_chat_id,
                    type(exc).__name__,
                )
                continue

            if res == "ok":
                ok_for_alert += 1
                sent_to += 1
            elif res == "forbidden":
                user.is_active = False
                db.commit()
                logger.warning(
                    "User chat_id=%s blocked the bot (403) during contest alert; marked is_active=False.",
                    user.telegram_chat_id,
                )

        if ok_for_alert > 0:
            _record_contest_alert(db, contest["id"], kind, current_ist)

    return {"checked": len(contests), "sent_to": sent_to, "skipped": None}
