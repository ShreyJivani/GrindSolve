"""Per-user upcoming Codeforces contest alerts and formatting."""

from datetime import datetime, timedelta
import html
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.codeforces import CFRateLimited, CFUnavailable, classify_contest, fetch_upcoming_contests
from app.models import ContestAlert, User
from app.notifications import claim_notification, release_notification
from app.telegram_send import send_message
from app.timeutils import IST, now_ist as current_now_ist
from app.user_settings import parse_contest_divs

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
    """Return (contest, kind) pairs due now without a legacy global contest_alerts row."""
    if not contests:
        return []

    current_ist = _to_ist(now_ist)
    legacy_sent_pairs = set(
        db.execute(
            select(ContestAlert.contest_id, ContestAlert.kind).where(
                ContestAlert.chat_id.is_(None)
            )
        ).all()
    )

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

        if (contest["id"], kind) in legacy_sent_pairs:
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
        "⏰ <b>Contest starting soon!</b>"
        if kind == "hour"
        else "📅 <b>Upcoming Codeforces contest!</b>"
    )
    start_str = start_ist.strftime("%a, %d %b, %I:%M %p IST")
    dur_str = format_duration(int(contest.get("duration_minutes") or 0))
    link = f"https://codeforces.com/contest/{contest['id']}"
    safe_name = html.escape(str(contest["name"]))

    return (
        f"{opening}\n"
        f"🏆 {safe_name}\n"
        f"🕒 {start_str} ({starts_in})\n"
        f"⏳ Duration: {dur_str}\n"
        f"🔗 {html.escape(link)}"
    )


def _record_contest_alert(
    db: Session,
    contest_id: int,
    kind: str,
    chat_id: int,
    sent_at: datetime,
    *,
    commit: bool = True,
) -> None:
    """Insert a per-user contest_alerts row idempotently."""
    stmt = (
        pg_insert(ContestAlert)
        .values(contest_id=contest_id, kind=kind, chat_id=chat_id, sent_at=sent_at)
        .on_conflict_do_nothing(constraint="uq_contest_alerts_contest_kind_chat")
    )
    db.execute(stmt)
    if commit:
        db.commit()


def _contest_divs(contest: dict[str, Any]) -> set[str]:
    """Return normalized division tokens for a contest dict."""
    divs = contest.get("divs")
    if isinstance(divs, (set, list, tuple)) and divs:
        return {str(d).strip().lower() for d in divs if str(d).strip()}
    return classify_contest(str(contest.get("name") or ""))


def run_contest_alerts(
    db: Session,
    now_ist: datetime | None = None,
    contests: list[dict[str, Any]] | None = None,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """Send per-user due contest alerts outside quiet hours (23:00-07:00 IST)."""
    current_ist = current_now_ist() if now_ist is None else _to_ist(now_ist)

    # Quiet hours: between 23:00 and 07:00 IST, send nothing and record nothing.
    if current_ist.hour >= 23 or current_ist.hour < 7:
        return {"checked": 0, "sent_to": 0, "skipped": "quiet_hours"}

    if contests is None:
        try:
            contests = fetch_upcoming_contests()
        except (CFRateLimited, CFUnavailable) as exc:
            logger.warning("Codeforces busy during contest alerts: %s", exc)
            return {"checked": 0, "sent_to": 0, "skipped": "cf_busy"}
        if contests is None:
            return {"checked": 0, "sent_to": 0, "skipped": "cf_error"}

    due = contest_alerts_due(db, contests, current_ist)
    if not due:
        return {"checked": len(contests), "sent_to": 0, "skipped": None}

    active_users = _get_active_users(db)
    due_contest_ids = {c["id"] for c, _ in due}
    existing_rows = db.execute(
        select(ContestAlert.contest_id, ContestAlert.kind, ContestAlert.chat_id).where(
            ContestAlert.contest_id.in_(due_contest_ids)
        )
    ).all()
    legacy_sent = {(cid, k) for cid, k, cid_chat in existing_rows if cid_chat is None}
    user_sent = {(cid, k, cid_chat) for cid, k, cid_chat in existing_rows if cid_chat is not None}

    sent_to = 0

    for contest, kind in due:
        contest_id = contest["id"]
        if (contest_id, kind) in legacy_sent:
            continue

        contest_divs = _contest_divs(contest)
        targets: list[User] = []
        for user in active_users:
            if not user.is_active or not user.contest_alerts_enabled:
                continue
            if kind == "day" and not user.contest_alert_day:
                continue
            if kind == "hour" and not user.contest_alert_hour:
                continue
            if not (set(parse_contest_divs(user.contest_divs)) & contest_divs):
                continue
            if (contest_id, kind, user.telegram_chat_id) in user_sent:
                continue
            targets.append(user)

        if not targets:
            continue

        msg = format_contest_message(contest, kind, now_ist=current_ist)
        period_key = _to_ist(contest["start"]).date().isoformat()
        notif_kind = f"contest_{contest_id}_{kind}"

        for user in targets:
            chat_id = user.telegram_chat_id
            if not claim_notification(chat_id, notif_kind, period_key):
                continue
            try:
                res = send_message(chat_id, msg)
                if res == "ok":
                    if commit:
                        _record_contest_alert(
                            db, contest_id, kind, chat_id, current_ist, commit=True
                        )
                    else:
                        with db.begin_nested():
                            _record_contest_alert(
                                db, contest_id, kind, chat_id, current_ist, commit=False
                            )
                    user_sent.add((contest_id, kind, chat_id))
                    sent_to += 1
                elif res == "forbidden":
                    if commit:
                        user.is_active = False
                        db.commit()
                    else:
                        with db.begin_nested():
                            user.is_active = False
                    logger.warning(
                        "User chat_id=%s blocked the bot (403) during contest alert; marked is_active=False.",
                        chat_id,
                    )
                else:
                    release_notification(chat_id, notif_kind, period_key)
            except Exception:
                release_notification(chat_id, notif_kind, period_key)
                if commit:
                    db.rollback()
                logger.exception(
                    "Contest alert processing failed for chat_id=%s contest_id=%s",
                    chat_id,
                    contest_id,
                )
                continue

    return {"checked": len(contests), "sent_to": sent_to, "skipped": None}
