"""Tests for the stateless /tick rollover and reminder state machine against Neon."""

from datetime import date, datetime
from pathlib import Path
import sys
from unittest.mock import patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_tick.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, select

from app.database import SessionLocal, init_db
from app.models import DailyLog, SolvedProblem, User
from app.tick import run_tick
from app.timeutils import IST

TEST_CHAT_ID = 999999998
BUDDY_CHAT_ID = 999999997


def _cleanup(db) -> None:
    db.rollback()
    db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == TEST_CHAT_ID))
    db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID))
    db.execute(delete(User).where(User.telegram_chat_id == TEST_CHAT_ID))
    db.commit()


def _get_log(db, day: date) -> DailyLog | None:
    return db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == TEST_CHAT_ID,
            DailyLog.log_date == day,
        )
    )


def main() -> int:
    init_db()
    day1 = date(2026, 12, 10)
    day2 = date(2026, 12, 11)

    with SessionLocal() as db:
        try:
            _cleanup(db)

            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="tick_test_user",
                min_rating=800,
                daily_target=1,
                buddy_chat_id=BUDDY_CHAT_ID,
                current_streak=0,
                longest_streak=0,
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            # Scope active users to our throwaway user so real users in Neon are untouched.
            only_test_user = lambda session: [session.get(User, TEST_CHAT_ID)]

            with patch("app.tick._get_active_users", side_effect=only_test_user):
                # 1. Pending user at 10:00 IST (still polled, stays PENDING)
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 10, 0, tzinfo=IST))
                log1 = _get_log(db, day1)
                assert s["users_polled"] == 1 and s["reminders_due"] == 0
                assert log1 is not None and log1.status == "PENDING"

                # 2. Enters REMINDING at 18:00, skips 18:30, reminds again at 19:00
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 18, 0, tzinfo=IST))
                db.refresh(log1)
                assert s["reminders_due"] == 1 and log1.status == "REMINDING" and log1.reminders_sent == 1

                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 18, 30, tzinfo=IST))
                db.refresh(log1)
                assert s["reminders_due"] == 0 and log1.status == "REMINDING" and log1.reminders_sent == 1

                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 19, 0, tzinfo=IST))
                db.refresh(log1)
                assert s["reminders_due"] == 1 and log1.status == "REMINDING" and log1.reminders_sent == 2

                # 3. Enters FINAL_CALL at 22:00, fires once (not again at 22:30)
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 22, 0, tzinfo=IST))
                db.refresh(log1)
                assert s["final_calls_due"] == 1 and log1.status == "FINAL_CALL"

                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 22, 30, tzinfo=IST))
                db.refresh(log1)
                assert s["final_calls_due"] == 0 and log1.status == "FINAL_CALL"

                # 4. COMPLETED user is never polled
                log1.status = "COMPLETED"
                db.commit()
                with patch(
                    "app.poller.fetch_recent_submissions",
                    side_effect=AssertionError("COMPLETED user must not be polled"),
                ):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 22, 45, tzinfo=IST))
                assert s["users_polled"] == 0

                # 5. Rollover at 00:04 does nothing
                log1.status = "PENDING"
                user.current_streak = 5
                db.commit()
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 11, 0, 4, tzinfo=IST))
                db.refresh(log1)
                db.refresh(user)
                assert s["newly_missed"] == 0 and log1.status == "PENDING" and user.current_streak == 5

                # 6. Codeforces failure at rollover leaves day unmarked (not MISSED)
                with patch("app.poller.fetch_recent_submissions", return_value=None):
                    s = run_tick(db, now_ist=datetime(2026, 12, 11, 0, 5, tzinfo=IST))
                db.refresh(log1)
                db.refresh(user)
                assert s["newly_missed"] == 0 and s["skipped_cf_errors"] >= 1
                assert log1.status == "PENDING" and user.current_streak == 5

                # 7. At 00:05 with no solves, marks MISSED and resets streak
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 11, 0, 5, tzinfo=IST))
                db.refresh(log1)
                db.refresh(user)
                assert s["newly_missed"] == 1 and s["buddy_alerts_due"] == 1
                assert log1.status == "MISSED" and user.current_streak == 0

                # 8. Running rollover twice does not double-process
                user.current_streak = 2
                db.commit()
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 11, 0, 10, tzinfo=IST))
                db.refresh(log1)
                db.refresh(user)
                assert s["newly_missed"] == 0 and s["buddy_alerts_due"] == 0
                assert log1.status == "MISSED" and user.current_streak == 2

                # 9. Late solve at 23:59 yesterday is counted by 00:05 final poll
                log1.status = "PENDING"
                log1.problems_solved_count = 0
                user.current_streak = 3
                db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID, DailyLog.log_date == day2))
                db.commit()

                late_ts = int(datetime(2026, 12, 10, 23, 59, tzinfo=IST).timestamp())
                late_subs = [
                    {
                        "verdict": "OK",
                        "creationTimeSeconds": late_ts,
                        "problem": {"contestId": 1999, "index": "A", "name": "LateSolve", "rating": 900, "tags": ["math"]},
                    }
                ]
                with patch("app.poller.fetch_recent_submissions", return_value=late_subs):
                    s = run_tick(db, now_ist=datetime(2026, 12, 11, 0, 5, tzinfo=IST))
                db.refresh(log1)
                db.refresh(user)
                log2 = _get_log(db, day2)
                assert s["newly_missed"] == 0 and s["completed_today"] == 0
                assert log1.status == "COMPLETED" and log1.problems_solved_count == 1
                assert user.current_streak == 4
                assert log2 is not None and log2.status == "PENDING" and log2.problems_solved_count == 0

            print("ALL TICK CHECKS PASSED")
        finally:
            _cleanup(db)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
