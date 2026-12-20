"""Tests for get_leaderboard and /leaderboard against Neon PostgreSQL."""

from contextlib import contextmanager
from datetime import date, datetime
import json
from pathlib import Path
import sys
from unittest.mock import patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_leaderboard.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, update
from sqlalchemy.orm import Session

import app.bot as bot
from app.database import SessionLocal, engine, init_db
from app.leaderboard import get_leaderboard
from app.models import DailyLog, SolvedProblem, User
from app.timeutils import IST
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

FAKE_TODAY = date(2026, 12, 15)

MAIN_CHAT_IDS = [999999990, 999999991, 999999992, 999999993]
EXTRA_CHAT_IDS = list(range(999999981, 999999989))
ALL_TEST_IDS = MAIN_CHAT_IDS + EXTRA_CHAT_IDS


def _assert_no_chat_ids(payload_text: str, chat_ids: list[int]) -> None:
    for cid in chat_ids:
        assert str(cid) not in payload_text, f"Found chat_id {cid} in output: {payload_text}"


def _main() -> int:
    today = FAKE_TODAY
    solved_dt = datetime.combine(today, datetime.min.time(), tzinfo=IST)

    # Run inside a rolled-back outer transaction with savepoints so real users stay untouched.
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                # Isolate ranking/totals from any real users in Neon during this rolled-back test.
                db.execute(update(User).values(is_active=False))
                db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id.in_(ALL_TEST_IDS)))
                db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id.in_(ALL_TEST_IDS)))
                db.execute(delete(User).where(User.telegram_chat_id.in_(ALL_TEST_IDS)))
                db.commit()

                # Four throwaway users (999999990..999999993):
                # 990: streak 10, longest 12, 1 solved, done_today=True
                # 991: streak 5, longest 15, 0 solved (no solved_problems), done_today=False
                # 992: streak 5, longest 10, 3 solved, no daily log (done_today=False)
                # 993: streak 99, inactive (excluded from top and total)
                u0 = User(telegram_chat_id=999999990, cf_handle="lb_alice", current_streak=10, longest_streak=12, is_active=True)
                u1 = User(telegram_chat_id=999999991, cf_handle="lb_bob", current_streak=5, longest_streak=15, is_active=True)
                u2 = User(telegram_chat_id=999999992, cf_handle="lb_carol_dev", current_streak=5, longest_streak=10, is_active=True)
                u3 = User(telegram_chat_id=999999993, cf_handle="lb_dave_inactive", current_streak=99, longest_streak=99, is_active=False)
                db.add_all([u0, u1, u2, u3])
                db.flush()

                db.add_all(
                    [
                        DailyLog(telegram_chat_id=999999990, log_date=today, status="COMPLETED", problems_solved_count=1),
                        DailyLog(telegram_chat_id=999999991, log_date=today, status="PENDING", problems_solved_count=0),
                        SolvedProblem(telegram_chat_id=999999990, problem_key="1A", problem_name="P1", solved_at=solved_dt),
                        SolvedProblem(telegram_chat_id=999999992, problem_key="2A", problem_name="P2A", solved_at=solved_dt),
                        SolvedProblem(telegram_chat_id=999999992, problem_key="2B", problem_name="P2B", solved_at=solved_dt),
                        SolvedProblem(telegram_chat_id=999999992, problem_key="2C", problem_name="P2C", solved_at=solved_dt),
                    ]
                )
                db.commit()

                # 1. Order by current_streak, tie broken by longest_streak, inactive excluded, done_today check
                res = get_leaderboard(db, 999999991)
                assert res["total"] == 3, res
                assert [r["cf_handle"] for r in res["top"]] == ["lb_alice", "lb_bob", "lb_carol_dev"], res["top"]
                assert [r["done_today"] for r in res["top"]] == [True, False, False]
                assert res["me"] == {
                    "rank": 2,
                    "cf_handle": "lb_bob",
                    "current_streak": 5,
                    "longest_streak": 15,
                    "done_today": False,
                }
                _assert_no_chat_ids(json.dumps(res), ALL_TEST_IDS)

                # Inactive and unregistered users get me=None
                assert get_leaderboard(db, 999999993)["me"] is None
                assert get_leaderboard(db, 999999979)["me"] is None

                # 2. Tie on BOTH current_streak and longest_streak -> broken by solved count (3 > 0)
                u1.longest_streak = 10
                db.commit()
                res_tie = get_leaderboard(db, 999999991)
                assert [r["cf_handle"] for r in res_tie["top"]] == ["lb_alice", "lb_carol_dev", "lb_bob"], res_tie["top"]

                @contextmanager
                def use_test_db():
                    yield db

                # 3. Extra test users so 999999992 is rank 10 (in top 10) and 999999991 is rank 11 (outside top 10)
                for idx, cid in enumerate(EXTRA_CHAT_IDS, start=1):
                    db.add(
                        User(
                            telegram_chat_id=cid,
                            cf_handle=f"lb_extra_{idx:02d}",
                            current_streak=20 + idx,
                            longest_streak=20 + idx,
                            is_active=True,
                        )
                    )
                db.commit()

                res_deep = get_leaderboard(db, 999999991)
                assert len(res_deep["top"]) == 10
                assert res_deep["total"] == 11
                assert res_deep["me"] is not None and res_deep["me"]["rank"] == 11

                with patch("app.bot.SessionLocal", side_effect=use_test_db):
                    text_outside = bot._handle_leaderboard_sync(999999991)
                    assert "🥇 " in text_outside and "🥈 " in text_outside and "🥉 " in text_outside
                    assert "\n4. " in text_outside
                    assert "👉 You:</b> #11 of 11" in text_outside and "5d" in text_outside
                    _assert_no_chat_ids(text_outside, ALL_TEST_IDS)

                    # Underscore handle appears cleanly in plain text when inside top 10
                    text_carol = bot._handle_leaderboard_sync(999999992)
                    assert "10. lb_carol_dev" in text_carol
                    assert "👉 You</b>" in text_carol
                    _assert_no_chat_ids(text_carol, ALL_TEST_IDS)

                    # Unregistered user reply
                    assert "not set up" in bot._handle_leaderboard_sync(999999979).lower()

                # 4. Single-user board message
                db.execute(update(User).where(User.telegram_chat_id != 999999990).values(is_active=False))
                db.commit()
                with patch("app.bot.SessionLocal", side_effect=use_test_db):
                    single_text = bot._handle_leaderboard_sync(999999990)
                    assert "only one" in single_text.lower() and "share" in single_text.lower()
                    _assert_no_chat_ids(single_text, ALL_TEST_IDS)
        finally:
            outer_tx.rollback()

    print("ALL LEADERBOARD CHECKS PASSED")
    return 0


def main() -> int:
    with test_lock():
        init_db()
        with SessionLocal() as clean_db:
            cleanup_throwaway_data(clean_db, verbose=False)
        try:
            with patch("app.leaderboard.today_ist", return_value=FAKE_TODAY):
                return _main()
        finally:
            with SessionLocal() as clean_db:
                cleanup_throwaway_data(clean_db, verbose=False)


if __name__ == "__main__":
    raise SystemExit(main())
