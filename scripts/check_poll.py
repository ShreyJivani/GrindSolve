"""CLI script to verify history seeding and user polling against PostgreSQL."""

import argparse
from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/check_poll.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, func, select

from app.database import SessionLocal, init_db
from app.models import DailyLog, SolvedProblem, User
from app.poller import poll_user, seed_history
from app.timeutils import today_ist

TEST_CHAT_ID = 999999999


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Test seed_history and poll_user against the configured database."
    )
    parser.add_argument("cf_handle", help="Codeforces handle for the test user")
    parser.add_argument(
        "min_rating",
        nargs="?",
        type=int,
        default=None,
        help="Optional minimum problem rating (defaults to 800 on user creation)",
    )
    parser.add_argument(
        "--repeats",
        action="store_true",
        help="Enable count_repeats on the test user before polling",
    )
    parser.add_argument(
        "--attempts",
        action="store_true",
        help="Enable count_attempts on the test user before polling",
    )
    parser.add_argument(
        "--skip-seed",
        action="store_true",
        help="Skip running seed_history before polling",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete the test user and its daily_logs / solved_problems at the end",
    )
    return parser.parse_args()


def print_poll_state(db, user: User, label: str, result: str) -> None:
    db.refresh(user)
    log = db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == user.telegram_chat_id,
            DailyLog.log_date == today_ist(),
        )
    )
    if log is not None:
        log_info = f"status={log.status}, solved_count={log.problems_solved_count}"
    else:
        log_info = "no daily_log row"
    print(
        f"[{label}] poll_user -> {result} | daily_log: {log_info} | "
        f"current_streak={user.current_streak} (repeats={user.count_repeats}, attempts={user.count_attempts})"
    )


def main() -> int:
    args = parse_args()
    init_db()

    with SessionLocal() as db:
        try:
            user = db.get(User, TEST_CHAT_ID)
            if user is None:
                user = User(
                    telegram_chat_id=TEST_CHAT_ID,
                    cf_handle=args.cf_handle,
                    min_rating=args.min_rating if args.min_rating is not None else 800,
                    is_active=True,
                    count_repeats=args.repeats,
                    count_attempts=args.attempts,
                )
                db.add(user)
            else:
                user.cf_handle = args.cf_handle
                user.is_active = True
                user.count_repeats = args.repeats
                user.count_attempts = args.attempts
                if args.min_rating is not None:
                    user.min_rating = args.min_rating
            db.commit()
            db.refresh(user)

            if not args.skip_seed:
                seeded = seed_history(db, user)
                count = db.scalar(
                    select(func.count())
                    .select_from(SolvedProblem)
                    .where(SolvedProblem.telegram_chat_id == TEST_CHAT_ID)
                )
                print(f"seed_history -> {seeded} | solved_problems rows={count}")

            res1 = poll_user(db, user)
            print_poll_state(db, user, "poll 1", res1)

            res2 = poll_user(db, user)
            print_poll_state(db, user, "poll 2", res2)
        finally:
            if args.cleanup:
                db.rollback()
                db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == TEST_CHAT_ID))
                db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID))
                db.execute(delete(User).where(User.telegram_chat_id == TEST_CHAT_ID))
                db.commit()
                print(f"Cleaned up test user {TEST_CHAT_ID} and related rows.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
