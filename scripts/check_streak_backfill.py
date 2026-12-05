"""Tests for historical streak backfill and /syncstreak against Neon PostgreSQL."""

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_streak_backfill.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select

import app.bot as bot
from app.database import SessionLocal, init_db
from app.models import DailyLog, SolvedProblem, User
from app.poller import poll_user
from app.streak_backfill import backfill_streak
from app.timeutils import IST, ist_day_window
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

FAKE_TODAY = date(2026, 12, 15)

TEST_CHAT_ID = 999999988


def _add_solve(db, key: str, day_offset: int, rating: int | None, hour: int = 12) -> None:
    d = FAKE_TODAY - timedelta(days=day_offset)
    db.add(
        SolvedProblem(
            telegram_chat_id=TEST_CHAT_ID,
            problem_key=key,
            problem_name=f"Prob_{key}",
            rating=rating,
            tags="math",
            solved_at=datetime(d.year, d.month, d.day, hour, 0, tzinfo=IST),
        )
    )


def _main() -> int:
    init_db()
    today = FAKE_TODAY

    with SessionLocal() as db:
        try:
            cleanup_throwaway_data(db, verbose=False)

            # 1. Basic chain of 4 days ending yesterday (-1..-4), gap at -5, older chain of 6 (-6..-11)
            # Also include today's solves (must be ignored by backfill_streak) and an existing daily_log at -2
            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="backfill_tester",
                min_rating=1000,
                daily_target=1,
                current_streak=0,
                longest_streak=0,
                is_active=True,
            )
            db.add(user)
            db.flush()

            # Pre-existing daily_log at -2 (must never be modified by backfill)
            day_minus_2 = today - timedelta(days=2)
            db.add(
                DailyLog(
                    telegram_chat_id=TEST_CHAT_ID,
                    log_date=day_minus_2,
                    status="MISSED",
                    problems_solved_count=0,
                    reminders_sent=1,
                )
            )

            # Today's solve (ignored by backfill)
            _add_solve(db, "900A", 0, 1200)
            # Current 4-day chain (-1..-4)
            for offset in (1, 2, 3, 4):
                _add_solve(db, f"10{offset}A", offset, 1000)
            # Low-rated and unrated solves on gap day -5 (must NOT bridge the gap!)
            _add_solve(db, "105L", 5, 900)
            _add_solve(db, "105U", 5, None)
            # Older 6-day chain (-6..-11)
            for offset in range(6, 12):
                _add_solve(db, f"20{offset}A", offset, 1400)
            db.commit()

            with (
                patch("app.streak_backfill.today_ist", return_value=FAKE_TODAY),
                patch("app.poller.today_ist", return_value=FAKE_TODAY),
                patch("app.codeforces.today_ist", return_value=FAKE_TODAY),
            ):
                res1 = backfill_streak(db, user)
                assert res1 == {"current_streak": 4, "longest_streak": 6, "days_created": 9}, res1
                assert user.current_streak == 4 and user.longest_streak == 6

                # Existing log at -2 must remain untouched; today's log must not be created
                log_m2 = db.scalar(select(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID, DailyLog.log_date == day_minus_2))
                assert log_m2 is not None and log_m2.status == "MISSED" and log_m2.reminders_sent == 1
                log_today = db.scalar(select(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID, DailyLog.log_date == today))
                assert log_today is None

                # Created past COMPLETED logs must have last_reminded_at=None and exact solved count
                log_m1 = db.scalar(select(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID, DailyLog.log_date == today - timedelta(days=1)))
                assert log_m1 is not None and log_m1.status == "COMPLETED" and log_m1.problems_solved_count == 1 and log_m1.last_reminded_at is None

                # 2. Idempotency: running a second time changes nothing
                res2 = backfill_streak(db, user)
                assert res2 == {"current_streak": 4, "longest_streak": 6, "days_created": 0}, res2

                # 3. After backfill, mocked poller completing today adds exactly 1 (4 -> 5)
                start_ts, _ = ist_day_window(today)
                subs_today = [
                    {
                        "verdict": "OK",
                        "creationTimeSeconds": start_ts + 3600,
                        "problem": {"contestId": 900, "index": "A", "name": "Prob_900A", "rating": 1200, "tags": ["math"]},
                    }
                ]
                with patch("app.poller.fetch_recent_submissions", return_value=subs_today):
                    p_res = poll_user(db, user)
                assert p_res == "completed"
                db.refresh(user)
                assert user.current_streak == 5 and user.longest_streak == 6

                # 4. When today's log is already COMPLETED, running backfill includes today ONCE (stays 5, not 6)
                res3 = backfill_streak(db, user)
                assert res3 == {"current_streak": 5, "longest_streak": 6, "days_created": 0}, res3

                # 5. Existing higher streaks are never lowered
                user.current_streak = 20
                user.longest_streak = 30
                db.commit()
                res4 = backfill_streak(db, user)
                assert res4 == {"current_streak": 20, "longest_streak": 30, "days_created": 0}, res4

                # 6. daily_target=2 test: days with only 1 qualifying solve do NOT count
                cleanup_throwaway_data(db, verbose=False)
                user2 = User(
                    telegram_chat_id=TEST_CHAT_ID,
                    cf_handle="backfill_target2",
                    min_rating=800,
                    daily_target=2,
                    current_streak=0,
                    longest_streak=0,
                    is_active=True,
                )
                db.add(user2)
                db.flush()
                # Yesterday has 2 qualifying solves; -2 has only 1 qualifying + 1 low-rated -> breaks chain at 1
                _add_solve(db, "301A", 1, 800, hour=10)
                _add_solve(db, "301B", 1, 900, hour=14)
                _add_solve(db, "302A", 2, 1000, hour=10)
                _add_solve(db, "302B", 2, 700, hour=14)  # below min_rating=800
                db.commit()

                res_t2 = backfill_streak(db, user2)
                assert res_t2 == {"current_streak": 1, "longest_streak": 1, "days_created": 1}, res_t2

                # 7. /syncstreak bot handler check (with CF failure note + normal)
                with patch("app.bot.poll_user", return_value="skipped"):
                    msg_skip = bot._handle_syncstreak_sync(TEST_CHAT_ID)
                    assert "current 1 days, longest 1 days" in msg_skip
                    assert "could not be checked for today" in msg_skip

            print("ALL BACKFILL CHECKS PASSED")
        finally:
            cleanup_throwaway_data(db, verbose=False)

    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
