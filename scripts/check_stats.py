"""Tests for app/stats.py and GET /api/stats/{cf_handle} against Neon PostgreSQL."""

from datetime import datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_stats.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from sqlalchemy import delete

import app.main as main_mod
from app.database import SessionLocal, init_db
from app.models import DailyLog, SolvedProblem, User
from app.stats import get_stats
from app.timeutils import IST, today_ist

TEST_CHAT_ID = 999999989
BUDDY_CHAT_ID = 777666555


def _cleanup(db) -> None:
    db.rollback()
    db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == TEST_CHAT_ID))
    db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID))
    db.execute(delete(User).where(User.telegram_chat_id == TEST_CHAT_ID))
    db.commit()


def main() -> int:
    init_db()
    today = today_ist()
    yesterday = today - timedelta(days=1)
    three_days_ago = today - timedelta(days=3)
    five_days_ago = today - timedelta(days=5)
    old_day = today - timedelta(days=400)

    with SessionLocal() as db:
        try:
            _cleanup(db)

            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="Stats_Tester.1",
                min_rating=800,
                daily_target=2,
                buddy_chat_id=BUDDY_CHAT_ID,
                current_streak=4,
                longest_streak=7,
                is_active=True,
            )
            db.add(user)
            db.flush()

            # Daily logs: PENDING today, 2 COMPLETED in last 365 days, 1 MISSED, 1 >365 days ago
            db.add_all(
                [
                    DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=today, status="PENDING", problems_solved_count=1),
                    DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=yesterday, status="COMPLETED", problems_solved_count=2),
                    DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=three_days_ago, status="COMPLETED", problems_solved_count=2),
                    DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=five_days_ago, status="MISSED", problems_solved_count=0),
                    DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=old_day, status="COMPLETED", problems_solved_count=2),
                ]
            )

            # Solved problems:
            # - 00:30 IST today (must stay on today, not yesterday UTC)
            # - 23:50 IST yesterday (must stay on yesterday, not today UTC)
            # - 17 distinct tags so top-15 limit and descending order are verified
            # - Exact rating buckets 800, 1000, 1200, 1400 + 1 unrated (GymProb:None -> url None)
            # - 1 solve 400 days ago (included in total_solved, excluded from 365-day activity)
            solves = [
                SolvedProblem(
                    telegram_chat_id=TEST_CHAT_ID,
                    problem_key="2000A",
                    problem_name="EarlyToday",
                    rating=800,
                    tags="dp,greedy,math,tag01",
                    solved_at=datetime(today.year, today.month, today.day, 0, 30, tzinfo=IST),
                ),
                SolvedProblem(
                    telegram_chat_id=TEST_CHAT_ID,
                    problem_key="1999B",
                    problem_name="LateYesterday",
                    rating=1000,
                    tags="dp,greedy,tag02",
                    solved_at=datetime(yesterday.year, yesterday.month, yesterday.day, 23, 50, tzinfo=IST),
                ),
                SolvedProblem(
                    telegram_chat_id=TEST_CHAT_ID,
                    problem_key="GymProb:None",
                    problem_name="UnratedGym",
                    rating=None,
                    tags="dp,tag03,tag04",
                    solved_at=datetime(yesterday.year, yesterday.month, yesterday.day, 15, 0, tzinfo=IST),
                ),
            ]

            for i in range(4, 15):  # 11 more recent problems (total 14 recent + 1 old = 15)
                d = today - timedelta(days=i)
                rating = 1200 if i % 2 == 0 else 1400
                extra_tag = f"tag{i:02d}"
                # Give tag05 extra frequency by adding it on i >= 12 too
                tag_str = f"dp,{extra_tag}" + (",tag05" if i >= 12 else "")
                solves.append(
                    SolvedProblem(
                        telegram_chat_id=TEST_CHAT_ID,
                        problem_key=f"{1900 + i}C1",
                        problem_name=f"Prob{i}",
                        rating=rating,
                        tags=tag_str,
                        solved_at=datetime(d.year, d.month, d.day, 12, 0, tzinfo=IST),
                    )
                )

            solves.append(
                SolvedProblem(
                    telegram_chat_id=TEST_CHAT_ID,
                    problem_key="1000A",
                    problem_name="VeryOld",
                    rating=800,
                    tags="tag15,tag16,tag17",
                    solved_at=datetime(old_day.year, old_day.month, old_day.day, 14, 0, tzinfo=IST),
                )
            )
            db.add_all(solves)
            db.commit()

            main_mod._stats_cache.clear()
            fake_tg_app = MagicMock()
            fake_tg_app.initialize = AsyncMock()
            fake_tg_app.start = AsyncMock()
            fake_tg_app.stop = AsyncMock()
            fake_tg_app.shutdown = AsyncMock()

            with (
                patch("app.main.build_application", return_value=fake_tg_app),
                patch("app.main.get_stats", wraps=get_stats) as spy_stats,
            ):
                with TestClient(main_mod.app) as client:
                    # 1. Valid request & case-insensitive handle
                    r1 = client.get("/api/stats/stats_tester.1")
                    assert r1.status_code == 200, r1.text
                    assert r1.headers.get("cache-control") == "no-store"
                    assert spy_stats.call_count == 1
                    data = r1.json()

                    # 2. Cached repeat request (same handle in different case) must NOT hit DB
                    r2 = client.get("/api/stats/Stats_Tester.1")
                    assert r2.status_code == 200
                    assert r2.headers.get("cache-control") == "no-store"
                    assert r2.json() == data
                    assert spy_stats.call_count == 1

                    # 3. Verify all fields and types
                    assert data["handle"] == "Stats_Tester.1"
                    assert data["current_streak"] == 4
                    assert data["longest_streak"] == 7
                    assert data["daily_target"] == 2
                    assert data["today"] == {"status": "PENDING", "solved": 1, "target": 2}
                    assert data["total_solved"] == 15

                    # 4. IST day boundary checks in activity + 365-day cutoff
                    activity = data["activity"]
                    assert activity.get(today.isoformat()) == 1, activity
                    assert activity.get(yesterday.isoformat()) == 2, activity
                    assert old_day.isoformat() not in activity

                    # 5. completed_days matches last 365 days COMPLETED logs
                    assert data["completed_days"] == [
                        three_days_ago.isoformat(),
                        yesterday.isoformat(),
                    ], data["completed_days"]

                    # 6. Tags sorted descending and capped at 15
                    tags = data["tags"]
                    assert len(tags) == 15, len(tags)
                    assert tags[0]["tag"] == "dp" and tags[0]["count"] == 14, tags
                    counts = [t["count"] for t in tags]
                    assert counts == sorted(counts, reverse=True)

                    # 7. Rating buckets ascending with unrated last
                    assert data["rating_buckets"] == [
                        {"rating": 800, "count": 2},
                        {"rating": 1000, "count": 1},
                        {"rating": 1200, "count": 6},
                        {"rating": 1400, "count": 5},
                        {"rating": None, "count": 1},
                    ], data["rating_buckets"]

                    # 8. Recent capped at 10 newest first, with reliable URL or None
                    recent = data["recent"]
                    assert len(recent) == 10
                    assert recent[0] == {
                        "name": "EarlyToday",
                        "rating": 800,
                        "date": today.isoformat(),
                        "url": "https://codeforces.com/problemset/problem/2000/A",
                    }, recent[0]
                    assert recent[1]["name"] == "LateYesterday"
                    assert recent[1]["date"] == yesterday.isoformat()
                    assert recent[2]["name"] == "UnratedGym" and recent[2]["url"] is None

                    # 9. Never expose chat_id or buddy_chat_id
                    raw_text = r1.text
                    assert str(TEST_CHAT_ID) not in raw_text
                    assert str(BUDDY_CHAT_ID) not in raw_text

                    # 10. Unknown handle -> 404; invalid handle -> 400
                    r_404 = client.get("/api/stats/unknown_user_999")
                    assert r_404.status_code == 404
                    assert r_404.json() == {"error": "not found"}
                    assert r_404.headers.get("cache-control") == "no-store"

                    for bad in ("bad!handle", "a" * 25):
                        r_400 = client.get(f"/api/stats/{bad}")
                        assert r_400.status_code == 400, (bad, r_400.text)
                        assert r_400.json() == {"error": "invalid handle"}
                        assert r_400.headers.get("cache-control") == "no-store"

                    # 11. Only GET exists on /api/stats/{cf_handle}
                    assert client.post("/api/stats/Stats_Tester.1").status_code == 405

            print("ALL STATS CHECKS PASSED")
        finally:
            main_mod._stats_cache.clear()
            _cleanup(db)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
