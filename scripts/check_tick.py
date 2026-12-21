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
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

TEST_CHAT_ID = 999999998
BUDDY_CHAT_ID = 999999997


def _get_log(db, day: date) -> DailyLog | None:
    return db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == TEST_CHAT_ID,
            DailyLog.log_date == day,
        )
    )


def _main() -> int:
    init_db()
    day1 = date(2026, 12, 10)
    day2 = date(2026, 12, 11)

    with SessionLocal() as db:
        try:
            cleanup_throwaway_data(db, verbose=False)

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

            with (
                patch("app.tick._get_active_users", side_effect=only_test_user),
                patch("app.tick.get_cf_circuit_open_until", return_value=None),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                # 1. Before reminder_start - 30m (10:00 IST for 18:00 start): NOT polled
                with patch(
                    "app.poller.fetch_recent_submissions",
                    side_effect=AssertionError("Must not poll before reminder start - 30m"),
                ):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 10, 0, tzinfo=IST))
                log1 = _get_log(db, day1)
                assert s["users_polled"] == 0 and s["reminders_due"] == 0
                assert log1 is None

                # 2. Enters REMINDING at 18:00, skips 18:30, reminds again at 19:00
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    s = run_tick(db, now_ist=datetime(2026, 12, 10, 18, 0, tzinfo=IST))
                log1 = _get_log(db, day1)
                assert s["users_polled"] == 1 and s["reminders_due"] == 1
                assert log1 is not None and log1.status == "REMINDING" and log1.reminders_sent == 1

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
                user.last_checked_at = None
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
                # Day 2 is not polled yet at 00:05 IST (before reminder_start - 30m).
                assert log2 is None

                # 10. Custom reminder_start_minute=1200 (20:00): NOT reminded at 19:00, IS reminded at 20:00
                day3 = date(2026, 12, 12)
                user.reminder_start_minute = 1200
                user.reminder_interval_minutes = 60
                user.final_call_enabled = True
                user.final_call_minute = 1320
                user.reminders_enabled = True
                db.commit()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.cache_needs_sync", return_value=False),
                ):
                    s = run_tick(db, now_ist=datetime(2026, 12, 12, 19, 0, tzinfo=IST))
                    log3 = _get_log(db, day3)
                    assert s["users_polled"] == 0 and s["reminders_due"] == 0 and log3 is None

                    s = run_tick(db, now_ist=datetime(2026, 12, 12, 20, 0, tzinfo=IST))
                    log3 = _get_log(db, day3)
                    assert s["reminders_due"] == 1 and log3 is not None and log3.status == "REMINDING" and log3.reminders_sent == 1

                # 11. Custom 30-minute interval: reminded 18:00, skipped 18:15, reminded 18:30
                day4 = date(2026, 12, 13)
                user.reminder_start_minute = 1080
                user.reminder_interval_minutes = 30
                db.commit()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.cache_needs_sync", return_value=False),
                ):
                    s1 = run_tick(db, now_ist=datetime(2026, 12, 13, 18, 0, tzinfo=IST))
                    s2 = run_tick(db, now_ist=datetime(2026, 12, 13, 18, 15, tzinfo=IST))
                    s3 = run_tick(db, now_ist=datetime(2026, 12, 13, 18, 30, tzinfo=IST))
                log4 = _get_log(db, day4)
                assert s1["reminders_due"] == 1 and s2["reminders_due"] == 0 and s3["reminders_due"] == 1
                assert log4 is not None and log4.reminders_sent == 2

                # 12. Custom 180-minute interval + final_call_enabled=False
                day5 = date(2026, 12, 14)
                user.reminder_start_minute = 1080
                user.reminder_interval_minutes = 180
                user.final_call_enabled = False
                db.commit()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.cache_needs_sync", return_value=False),
                ):
                    r18 = run_tick(db, now_ist=datetime(2026, 12, 14, 18, 0, tzinfo=IST))
                    r20 = run_tick(db, now_ist=datetime(2026, 12, 14, 20, 0, tzinfo=IST))
                    r21 = run_tick(db, now_ist=datetime(2026, 12, 14, 21, 0, tzinfo=IST))
                    r22 = run_tick(db, now_ist=datetime(2026, 12, 14, 22, 0, tzinfo=IST))
                log5 = _get_log(db, day5)
                assert r18["reminders_due"] == 1 and r20["reminders_due"] == 0 and r21["reminders_due"] == 1
                assert r22["final_calls_due"] == 0 and log5 is not None and log5.status == "REMINDING"

                # 13. reminders_enabled=False: polls CF & advances state without sending reminders or final call
                day6 = date(2026, 12, 15)
                user.reminders_enabled = False
                user.final_call_enabled = True
                user.reminder_interval_minutes = 60
                db.commit()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.cache_needs_sync", return_value=False),
                ):
                    n1 = run_tick(db, now_ist=datetime(2026, 12, 15, 19, 0, tzinfo=IST))
                    n2 = run_tick(db, now_ist=datetime(2026, 12, 15, 22, 0, tzinfo=IST))
                log6 = _get_log(db, day6)
                assert n1["users_polled"] == 1 and n1["reminders_due"] == 0
                assert n2["users_polled"] == 1 and n2["final_calls_due"] == 0
                assert log6 is not None and log6.reminders_sent == 0 and log6.status == "FINAL_CALL"

            print("ALL TICK CHECKS PASSED")
        finally:
            cleanup_throwaway_data(db, verbose=False)

    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
