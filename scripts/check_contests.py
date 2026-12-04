"""Tests for Div. 3 / Div. 4 contest alerts and /contests against Neon."""

from datetime import datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_contests.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, select

import app.bot as bot
from app.codeforces import fetch_upcoming_contests
from app.contests import contest_alerts_due, format_contest_message, run_contest_alerts
from app.database import SessionLocal, init_db
from app.models import ContestAlert, User
from app.tick import run_tick
from app.timeutils import IST

CHAT_ACTIVE = 999999995
CHAT_SECOND = 999999994
TEST_CONTEST_IDS = [990001, 990002, 990003]


def _cleanup(db) -> None:
    db.rollback()
    db.execute(delete(ContestAlert).where(ContestAlert.contest_id.in_(TEST_CONTEST_IDS)))
    db.execute(delete(User).where(User.telegram_chat_id.in_([CHAT_ACTIVE, CHAT_SECOND])))
    db.commit()


def test_filter_and_bot_contests() -> None:
    base = datetime(2026, 12, 20, 20, 0, tzinfo=IST)
    raw_cf = [
        {"id": 999, "name": "Codeforces Round 999 (Div. 3)", "phase": "BEFORE", "startTimeSeconds": int((base + timedelta(hours=48)).timestamp()), "durationSeconds": 7200},
        {"id": 998, "name": "Codeforces Round 998 (div. 4)", "phase": "BEFORE", "startTimeSeconds": int(base.timestamp()), "durationSeconds": 8100},
        {"id": 997, "name": "Codeforces Round 997 (Div. 2)", "phase": "BEFORE", "startTimeSeconds": int(base.timestamp()), "durationSeconds": 7200},
        {"id": 996, "name": "Educational Round 170", "phase": "BEFORE", "startTimeSeconds": int(base.timestamp()), "durationSeconds": 7200},
        {"id": 995, "name": "Codeforces Round 990 (Div. 3)", "phase": "FINISHED", "startTimeSeconds": int(base.timestamp()), "durationSeconds": 7200},
        {"id": 994, "name": "Codeforces Round 991 (Div. 4)", "phase": "CODING", "startTimeSeconds": int(base.timestamp()), "durationSeconds": 7200},
    ]
    with patch("app.codeforces._cf_get", return_value=(True, raw_cf)):
        contests = fetch_upcoming_contests()
    assert contests is not None and [c["id"] for c in contests] == [998, 999], contests
    assert contests[0]["duration_minutes"] == 135

    with patch("app.bot.fetch_upcoming_contests", return_value=contests):
        msg = bot._handle_contests_sync()
        assert "Codeforces Round 998 (div. 4)" in msg
        assert "https://codeforces.com/contest/998" in msg
    with patch("app.bot.fetch_upcoming_contests", return_value=[]):
        assert "no upcoming" in bot._handle_contests_sync().lower()
    with patch("app.bot.fetch_upcoming_contests", return_value=None):
        assert "couldn't be reached" in bot._handle_contests_sync().lower()


def main() -> int:
    init_db()
    test_filter_and_bot_contests()

    with SessionLocal() as db:
        try:
            _cleanup(db)

            u_active = User(
                telegram_chat_id=CHAT_ACTIVE,
                cf_handle="contest_user_1",
                is_active=True,
            )
            u_inactive = User(
                telegram_chat_id=CHAT_SECOND,
                cf_handle="contest_user_2",
                is_active=False,
            )
            db.add_all([u_active, u_inactive])
            db.commit()

            def only_test_users(session):
                return list(
                    session.scalars(
                        select(User)
                        .where(
                            User.telegram_chat_id.in_([CHAT_ACTIVE, CHAT_SECOND]),
                            User.is_active.is_(True),
                        )
                        .order_by(User.telegram_chat_id)
                    )
                )

            c1_start = datetime(2026, 12, 15, 20, 5, tzinfo=IST)
            c1 = {
                "id": 990001,
                "name": "Codeforces Round 990 (Div. 3)",
                "start": c1_start,
                "duration_minutes": 120,
            }

            # 1. Day alert NOT due at 25h before, IS due at 23h before
            assert contest_alerts_due(db, [c1], c1_start - timedelta(hours=25)) == []
            due_23h = contest_alerts_due(db, [c1], c1_start - timedelta(hours=23))
            assert len(due_23h) == 1 and due_23h[0][1] == "day"

            # 2. Hour alert IS due at 50m before (and day is NOT also due)
            due_50m = contest_alerts_due(db, [c1], c1_start - timedelta(minutes=50))
            assert len(due_50m) == 1 and due_50m[0][1] == "hour"

            # Distinct opening lines & formatting check
            msg_day = format_contest_message(c1, "day", now_ist=c1_start - timedelta(hours=23))
            msg_hour = format_contest_message(c1, "hour", now_ist=c1_start - timedelta(minutes=50))
            assert msg_day.splitlines()[0] != msg_hour.splitlines()[0]
            assert "https://codeforces.com/contest/990001" in msg_day and "PM IST" in msg_day

            sent: list[tuple[int, str]] = []

            def send_ok(chat_id, text):
                sent.append((chat_id, text))
                return "ok"

            with (
                patch("app.contests._get_active_users", side_effect=only_test_users),
                patch("app.contests.send_message", side_effect=send_ok),
            ):
                # 3. Inactive user receives nothing; active receives once; second run sends nothing
                with patch("app.contests.fetch_upcoming_contests", return_value=[c1]):
                    res1 = run_contest_alerts(db, now_ist=c1_start - timedelta(hours=23))
                    assert res1["sent_to"] == 1 and [cid for cid, _ in sent] == [CHAT_ACTIVE]

                    res2 = run_contest_alerts(db, now_ist=c1_start - timedelta(hours=22))
                    assert res2["sent_to"] == 0 and len(sent) == 1

                # 4. Quiet hours (02:00 IST) sends nothing & records nothing; 07:05 IST sends it
                sent.clear()
                c2_start = datetime(2026, 12, 16, 10, 0, tzinfo=IST)
                c2 = {
                    "id": 990002,
                    "name": "Codeforces Round 991 (Div. 4)",
                    "start": c2_start,
                    "duration_minutes": 120,
                }
                with patch("app.contests.fetch_upcoming_contests", return_value=[c2]):
                    q_res = run_contest_alerts(db, now_ist=datetime(2026, 12, 16, 2, 0, tzinfo=IST))
                    assert q_res["skipped"] == "quiet_hours" and sent == []
                    assert db.scalar(select(ContestAlert).where(ContestAlert.contest_id == 990002)) is None

                    m_res = run_contest_alerts(db, now_ist=datetime(2026, 12, 16, 7, 5, tzinfo=IST))
                    assert m_res["sent_to"] == 1 and [cid for cid, _ in sent] == [CHAT_ACTIVE]
                    assert db.scalar(select(ContestAlert).where(ContestAlert.contest_id == 990002, ContestAlert.kind == "day")) is not None

                # 5. 403 on one active user deactivates it without stopping the other active user
                sent.clear()
                u_inactive.is_active = True
                db.commit()
                c3_start = datetime(2026, 12, 17, 20, 0, tzinfo=IST)
                c3 = {
                    "id": 990003,
                    "name": "Codeforces Round 992 (Div. 3)",
                    "start": c3_start,
                    "duration_minutes": 120,
                }

                def send_403_on_second(chat_id, text):
                    if chat_id == CHAT_SECOND:
                        return "forbidden"
                    sent.append((chat_id, text))
                    return "ok"

                with (
                    patch("app.contests.send_message", side_effect=send_403_on_second),
                    patch("app.contests.fetch_upcoming_contests", return_value=[c3]),
                ):
                    r_403 = run_contest_alerts(db, now_ist=c3_start - timedelta(minutes=45))
                db.refresh(u_inactive)
                assert r_403["sent_to"] == 1 and [cid for cid, _ in sent] == [CHAT_ACTIVE]
                assert u_inactive.is_active is False
                assert db.scalar(select(ContestAlert).where(ContestAlert.contest_id == 990003, ContestAlert.kind == "hour")) is not None

            # 6. Verify run_tick dry_run_messages=True skips CF contest call and includes contest_alerts
            with (
                patch("app.tick._get_active_users", return_value=[]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", side_effect=AssertionError("Should not call CF in dry_run")),
            ):
                tick_res = run_tick(db, now_ist=datetime(2026, 12, 17, 12, 0, tzinfo=IST), dry_run_messages=True)
                assert "contest_alerts" in tick_res and tick_res["contest_alerts"]["skipped"] == "dry_run"

            print("ALL CONTEST CHECKS PASSED")
        finally:
            _cleanup(db)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
