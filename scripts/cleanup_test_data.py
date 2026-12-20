"""Delete throwaway test users (999999900..999999999) and test contest_alerts safely."""

from collections.abc import Sequence
from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/cleanup_test_data.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.database import SessionLocal, init_db
from app.models import ContestAlert, DailyLog, NotificationSent, SolvedProblem, User
from scripts._test_lock import test_lock

THROWAWAY_MIN_ID = 999999900
THROWAWAY_MAX_ID = 999999999
TEST_CONTEST_IDS = [990001, 990002, 990003, 990004, 990005, 990006]


def validate_throwaway_ids(chat_ids: Sequence[int]) -> list[int]:
    """Ensure every candidate ID falls strictly inside the throwaway range 999999900..999999999."""
    validated: list[int] = []
    for cid in chat_ids:
        if isinstance(cid, bool) or not isinstance(cid, int):
            raise ValueError(f"Refusing non-integer chat_id: {cid!r}")
        if cid < THROWAWAY_MIN_ID or cid > THROWAWAY_MAX_ID:
            raise ValueError(
                f"Refusing to touch chat_id {cid} outside throwaway range "
                f"{THROWAWAY_MIN_ID}..{THROWAWAY_MAX_ID}."
            )
        validated.append(cid)
    return validated


def cleanup_throwaway_data(
    db: Session,
    *,
    chat_ids: Sequence[int] | None = None,
    verbose: bool = True,
) -> dict[str, int]:
    """Remove throwaway users (999999900..999999999), their logs/solves, and test contest_alerts."""
    db.rollback()

    scoped_ids = validate_throwaway_ids(chat_ids) if chat_ids is not None else None
    user_query = (
        select(User)
        .where(User.telegram_chat_id.between(THROWAWAY_MIN_ID, THROWAWAY_MAX_ID))
        .order_by(User.telegram_chat_id)
    )
    if scoped_ids is not None:
        if not scoped_ids:
            return {"found_users": 0, "solved_problems": 0, "daily_logs": 0, "contest_alerts": 0, "users": 0}
        user_query = user_query.where(User.telegram_chat_id.in_(scoped_ids))

    users = list(db.scalars(user_query))
    validate_throwaway_ids([u.telegram_chat_id for u in users])

    if verbose:
        print(f"Found {len(users)} throwaway user(s) in range {THROWAWAY_MIN_ID}..{THROWAWAY_MAX_ID}:")
        for u in users:
            print(f"  - id={u.telegram_chat_id}, cf_handle={u.cf_handle!r}")

    if scoped_ids is not None:
        solved_cond = SolvedProblem.telegram_chat_id.in_(scoped_ids)
        daily_cond = DailyLog.telegram_chat_id.in_(scoped_ids)
        user_cond = User.telegram_chat_id.in_(scoped_ids)
        alert_cond = or_(
            ContestAlert.chat_id.in_(scoped_ids),
            ContestAlert.contest_id.in_(TEST_CONTEST_IDS),
        )
        notif_cond = NotificationSent.telegram_chat_id.in_(scoped_ids)
    else:
        solved_cond = SolvedProblem.telegram_chat_id.between(THROWAWAY_MIN_ID, THROWAWAY_MAX_ID)
        daily_cond = DailyLog.telegram_chat_id.between(THROWAWAY_MIN_ID, THROWAWAY_MAX_ID)
        user_cond = User.telegram_chat_id.between(THROWAWAY_MIN_ID, THROWAWAY_MAX_ID)
        alert_cond = or_(
            ContestAlert.chat_id.between(THROWAWAY_MIN_ID, THROWAWAY_MAX_ID),
            ContestAlert.contest_id.in_(TEST_CONTEST_IDS),
        )
        notif_cond = NotificationSent.telegram_chat_id.between(THROWAWAY_MIN_ID, THROWAWAY_MAX_ID)

    del_solved = db.execute(delete(SolvedProblem).where(solved_cond)).rowcount or 0
    del_logs = db.execute(delete(DailyLog).where(daily_cond)).rowcount or 0
    del_alerts = db.execute(delete(ContestAlert).where(alert_cond)).rowcount or 0
    del_notifs = db.execute(delete(NotificationSent).where(notif_cond)).rowcount or 0
    del_users = db.execute(delete(User).where(user_cond)).rowcount or 0
    db.commit()

    summary = {
        "found_users": len(users),
        "solved_problems": del_solved,
        "daily_logs": del_logs,
        "contest_alerts": del_alerts,
        "users": del_users,
    }
    if verbose:
        print(
            "Cleanup summary: "
            f"solved_problems={del_solved}, daily_logs={del_logs}, "
            f"contest_alerts={del_alerts}, users={del_users}"
        )
    return summary


def main() -> int:
    with test_lock():
        init_db()
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
