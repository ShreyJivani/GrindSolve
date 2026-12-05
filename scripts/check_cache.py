"""Tests for problems_cache sync, cache_needs_sync, and /recommend against Neon."""

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_cache.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

import app.bot as bot
from app.cache import cache_needs_sync, known_tags, recommend_problem, sync_problems_cache
from app.database import SessionLocal, engine, init_db
from app.models import ProblemCache, SolvedProblem, User
from app.tick import run_tick
from app.timeutils import IST
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

TEST_CHAT_ID = 999999996


def _sample_problems() -> list[dict]:
    return [
        {
            "key": "100A",
            "contestId": 100,
            "index": "A",
            "name": "SolvedEasy",
            "rating": 900,
            "tags": ["math", "greedy"],
            "solved_count": 50000,
        },
        {
            "key": "100B",
            "contestId": 100,
            "index": "B",
            "name": "UnsolvedDP",
            "rating": 950,
            "tags": ["dp", "math"],
            "solved_count": 12000,
        },
        {
            "key": "100C",
            "contestId": 100,
            "index": "C",
            "name": "WideGraph",
            "rating": 1500,
            "tags": ["graphs", "binary search"],
            "solved_count": 4500,
        },
        {
            "key": "100D",
            "contestId": 100,
            "index": "D",
            "name": "MaxRatingProb",
            "rating": 3500,
            "tags": ["fft"],
            "solved_count": 200,
        },
        {
            "key": "100E",
            "contestId": 100,
            "index": "E",
            "name": "UnratedProb",
            "rating": None,
            "tags": ["dp"],
            "solved_count": 99999,
        },
    ]


def _main() -> int:
    # Run inside a rolled-back outer Neon transaction with savepoints so real cache data stays untouched.
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == TEST_CHAT_ID))
                db.execute(delete(User).where(User.telegram_chat_id == TEST_CHAT_ID))
                db.execute(delete(ProblemCache))
                db.commit()

                # Empty cache checks
                assert cache_needs_sync(db, datetime(2026, 12, 5, 1, 0, tzinfo=IST)) is True

                # Create throwaway user who already solved 100A
                user = User(
                    telegram_chat_id=TEST_CHAT_ID,
                    cf_handle="cache_test_user",
                    min_rating=800,
                    is_active=True,
                )
                db.add(user)
                db.add(
                    SolvedProblem(
                        telegram_chat_id=TEST_CHAT_ID,
                        problem_key="100A",
                        problem_name="SolvedEasy",
                        rating=900,
                        tags="math,greedy",
                        solved_at=datetime(2026, 12, 1, 10, 0, tzinfo=IST),
                    )
                )
                db.commit()

                # /recommend when cache is empty
                @contextmanager
                def use_test_db():
                    yield db

                with patch("app.bot.SessionLocal", side_effect=use_test_db):
                    empty_reply = bot._handle_recommend_sync(TEST_CHAT_ID, None)
                    assert "10 minutes" in empty_reply, empty_reply

                # 1. Sync inserts rows
                mock_now = datetime(2026, 12, 5, 4, 0, tzinfo=IST)
                with (
                    patch("app.cache.fetch_problemset", return_value=_sample_problems()),
                    patch("app.cache.current_now_ist", return_value=mock_now),
                ):
                    assert sync_problems_cache(db) == "synced"
                count1 = db.scalar(select(func.count()).select_from(ProblemCache))
                assert count1 == 5, count1

                # 2. Second sync upserts without duplicating
                with (
                    patch("app.cache.fetch_problemset", return_value=_sample_problems()),
                    patch("app.cache.current_now_ist", return_value=mock_now),
                ):
                    assert sync_problems_cache(db) == "synced"
                count2 = db.scalar(select(func.count()).select_from(ProblemCache))
                assert count2 == 5, count2

                # 3. Failed fetch leaves existing cache untouched
                with patch("app.cache.fetch_problemset", return_value=None):
                    assert sync_problems_cache(db) == "skipped"
                assert db.scalar(select(func.count()).select_from(ProblemCache)) == 5

                # 4. cache_needs_sync timing rules
                assert cache_needs_sync(db, datetime(2026, 12, 5, 23, 0, tzinfo=IST)) is False
                assert cache_needs_sync(db, datetime(2026, 12, 6, 2, 59, tzinfo=IST)) is False
                assert cache_needs_sync(db, datetime(2026, 12, 6, 3, 0, tzinfo=IST)) is True

                # 5. Never returns already-solved problem (100A); skips unrated (100E)
                for _ in range(10):
                    rec = recommend_problem(db, user, tag="math")
                    assert rec is not None and rec["key"] == "100B", rec

                # 6. Case-insensitive tag filter + band widening to 1500
                rec_graph = recommend_problem(db, user, tag="Binary Search")
                assert rec_graph is not None and rec_graph["key"] == "100C", rec_graph

                # Widens up to 3500
                rec_fft = recommend_problem(db, user, tag="FFT")
                assert rec_fft is not None and rec_fft["key"] == "100D", rec_fft

                # Non-existent tag returns None
                assert recommend_problem(db, user, tag="nonexistent") is None

                # 7. known_tags + /recommend unknown tag & valid output
                tags = known_tags(db)
                assert tags == ["binary search", "dp", "fft", "graphs", "greedy", "math"], tags

                with patch("app.bot.SessionLocal", side_effect=use_test_db):
                    unknown_reply = bot._handle_recommend_sync(TEST_CHAT_ID, "unknown_tag")
                    assert "isn't a known tag" in unknown_reply and "binary search" in unknown_reply

                    valid_reply = bot._handle_recommend_sync(TEST_CHAT_ID, "DP")
                    assert "UnsolvedDP" in valid_reply
                    assert "https://codeforces.com/problemset/problem/100/B" in valid_reply

                # 8. run_tick records cache_sync at end
                with (
                    patch("app.tick._get_active_users", return_value=[]),
                    patch("app.cache.fetch_problemset", return_value=_sample_problems()),
                    patch("app.cache.current_now_ist", return_value=datetime(2026, 12, 6, 3, 5, tzinfo=IST)),
                ):
                    summary_synced = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 6, 3, 5, tzinfo=IST),
                        dry_run_messages=True,
                    )
                    assert summary_synced["cache_sync"] == "synced"

                    summary_not_needed = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 6, 4, 0, tzinfo=IST),
                        dry_run_messages=True,
                    )
                    assert summary_not_needed["cache_sync"] == "not_needed"
        finally:
            outer_tx.rollback()

    print("ALL CACHE CHECKS PASSED")
    return 0


def main() -> int:
    with test_lock():
        init_db()
        with SessionLocal() as clean_db:
            cleanup_throwaway_data(clean_db, verbose=False)
        try:
            return _main()
        finally:
            with SessionLocal() as clean_db:
                cleanup_throwaway_data(clean_db, verbose=False)


if __name__ == "__main__":
    raise SystemExit(main())
