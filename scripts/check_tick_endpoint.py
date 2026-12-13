"""Tests for async POST /tick, lock safety, error isolation, logging, and overnight rollover."""

from datetime import date, datetime
import logging
from pathlib import Path
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_tick_endpoint.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal, init_db
import app.main as main_mod
from app.models import DailyLog, User
from app.tick import POLL_DELAY_SECONDS, run_tick
from app.timeutils import IST
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

U1 = 999999950
U2 = 999999951
U3 = 999999952
U4 = 999999953
TEST_IDS = [U1, U2, U3, U4]


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _check_http_tick_background_and_lock() -> None:
    fake_tg_app = MagicMock()
    fake_tg_app.initialize = AsyncMock()
    fake_tg_app.start = AsyncMock()
    fake_tg_app.stop = AsyncMock()
    fake_tg_app.shutdown = AsyncMock()

    handler = _ListHandler()
    app_logger = logging.getLogger("app")
    app_logger.addHandler(handler)
    old_level = app_logger.level
    app_logger.setLevel(logging.INFO)

    try:
        with (
            patch("app.main.init_db"),
            patch("app.main.build_application", return_value=fake_tg_app),
            patch("app.main.TICK_SECRET", "cron_test_secret_123"),
        ):
            with TestClient(main_mod.app) as client:
                # 1. Auth check: missing & wrong X-CRON-SECRET rejected
                assert client.post("/tick").status_code == 401
                assert client.post("/tick", headers={"X-CRON-SECRET": "wrong"}).status_code == 401

                # 2. Immediate plain text "ok" + lock blocks concurrent runs
                started = threading.Event()
                release = threading.Event()
                calls = 0

                def slow_tick():
                    nonlocal calls
                    calls += 1
                    started.set()
                    release.wait(timeout=5.0)
                    return {"users_polled": 1, "errors": 0}

                with patch("app.main._run_tick_sync", side_effect=slow_tick):
                    t0 = time.monotonic()
                    r1 = client.post("/tick", headers={"X-CRON-SECRET": "cron_test_secret_123"})
                    elapsed = time.monotonic() - t0
                    assert r1.status_code == 200
                    assert r1.text == "ok", r1.text
                    assert r1.headers.get("content-type", "").startswith("text/plain")
                    assert elapsed < 1.0, f"/tick should return immediately, took {elapsed:.2f}s"

                    assert started.wait(timeout=2.0), "Background tick thread did not start"

                    # Second trigger while first holds lock -> returns "ok", does NOT spawn 2nd tick
                    r2 = client.post("/tick", headers={"X-CRON-SECRET": "cron_test_secret_123"})
                    assert r2.status_code == 200 and r2.text == "ok"
                    assert calls == 1

                    release.set()
                    assert main_mod._wait_for_tick(timeout=5.0)
                    assert not main_mod._tick_lock.locked()

                # 3. Crash releases lock AND logs full traceback
                def crashing_tick():
                    raise RuntimeError("boom in background tick")

                handler.records.clear()
                with patch("app.main._run_tick_sync", side_effect=crashing_tick):
                    r3 = client.post("/tick", headers={"X-CRON-SECRET": "cron_test_secret_123"})
                    assert r3.status_code == 200 and r3.text == "ok"
                    assert main_mod._wait_for_tick(timeout=5.0)
                    assert not main_mod._tick_lock.locked()

                formatter = logging.Formatter()
                crash_logs = [formatter.format(r) for r in handler.records if r.exc_info]
                assert any(
                    "RuntimeError: boom in background tick" in text and "Traceback" in text
                    for text in crash_logs
                ), crash_logs

                # 4. Next tick acquires lock normally after crash recovery
                recovered = threading.Event()

                def ok_after_crash():
                    recovered.set()
                    return {"users_polled": 0, "errors": 0}

                with patch("app.main._run_tick_sync", side_effect=ok_after_crash):
                    r4 = client.post("/tick", headers={"X-CRON-SECRET": "cron_test_secret_123"})
                    assert r4.status_code == 200 and r4.text == "ok"
                    assert main_mod._wait_for_tick(timeout=5.0)
                    assert recovered.is_set()
                    assert not main_mod._tick_lock.locked()
    finally:
        app_logger.removeHandler(handler)
        app_logger.setLevel(old_level)


def _check_error_isolation_logging_and_overnight_rollover() -> None:
    handler = _ListHandler()
    tick_logger = logging.getLogger("app.tick")
    tick_logger.addHandler(handler)
    old_level = tick_logger.level
    tick_logger.setLevel(logging.INFO)

    try:
        with SessionLocal() as db:
            u1 = User(telegram_chat_id=U1, cf_handle="ep_fail_user", is_active=True)
            u2 = User(telegram_chat_id=U2, cf_handle="ep_ok_user", is_active=True)
            u3 = User(telegram_chat_id=U3, cf_handle="ep_overnight_done", current_streak=4, longest_streak=4, is_active=True)
            u4 = User(telegram_chat_id=U4, cf_handle="ep_overnight_miss", current_streak=4, longest_streak=4, is_active=True)
            db.add_all([u1, u2, u3, u4])
            db.commit()

            # Add Dec 12 unclosed REMINDING logs (simulating ticks stopping after 18:25 IST)
            dec12 = date(2026, 12, 12)
            db.add(DailyLog(telegram_chat_id=U3, log_date=dec12, status="REMINDING", problems_solved_count=0))
            db.add(DailyLog(telegram_chat_id=U4, log_date=dec12, status="REMINDING", problems_solved_count=0))
            db.commit()

            # 1. Per-user error isolation + full traceback + summary log
            def poll_one_crashes(_db, user, day=None):
                if user.telegram_chat_id == U1:
                    raise ValueError("simulated per-user poll crash")
                from app.poller import poll_user as real_poll_user

                return real_poll_user(_db, user, day=day)

            pair_12 = lambda session: [session.get(User, U1), session.get(User, U2)]
            sleep_calls: list[float] = []

            with (
                patch("app.tick._get_active_users", side_effect=pair_12),
                patch("app.tick.poll_user", side_effect=poll_one_crashes),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.tick.send_message", return_value="ok"),
                patch("app.tick.time_mod.sleep", side_effect=lambda s: sleep_calls.append(s)),
            ):
                handler.records.clear()
                summary = run_tick(
                    db,
                    now_ist=datetime(2026, 12, 13, 19, 0, tzinfo=IST),
                    dry_run_messages=False,
                )
                assert summary["users_polled"] == 1
                assert summary["reminders_due"] == 1
                assert summary["errors"] >= 1
                assert POLL_DELAY_SECONDS == 2.1
                assert sleep_calls == [2.1], sleep_calls

                formatter = logging.Formatter()
                formatted = [formatter.format(r) for r in handler.records]
                assert any(
                    "Tick summary:" in line
                    and "users_checked=1" in line
                    and "reminders_sent=1" in line
                    and "errors=" in line
                    for line in formatted
                ), formatted
                assert any("ValueError: simulated per-user poll crash" in line for line in formatted), formatted

            # 2. Overnight missed ticks (Dec 12 -> Dec 13 21:30 IST):
            # 2a. CF unreachable -> no penalty on either user
            pair_34 = lambda session: [session.get(User, U3), session.get(User, U4)]
            sleep_calls.clear()
            with (
                patch("app.tick._get_active_users", side_effect=pair_34),
                patch("app.poller.fetch_recent_submissions", return_value=None),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.tick.send_message", return_value="ok"),
                patch("app.tick.time_mod.sleep", side_effect=lambda s: sleep_calls.append(s)),
            ):
                s_cf_fail = run_tick(
                    db,
                    now_ist=datetime(2026, 12, 13, 21, 30, tzinfo=IST),
                    dry_run_messages=False,
                )
                assert s_cf_fail["newly_missed"] == 0
                assert s_cf_fail["skipped_cf_errors"] >= 2
                # Delayed between U3 and U4 during rollover AND today
                assert sleep_calls == [2.1, 2.1], sleep_calls

                for uid in (U3, U4):
                    u = db.get(User, uid)
                    d12 = db.scalar(
                        select(DailyLog).where(DailyLog.telegram_chat_id == uid, DailyLog.log_date == dec12)
                    )
                    assert u is not None and u.current_streak == 4
                    assert d12 is not None and d12.status == "REMINDING"

            # 2b. CF recovers -> U3 late solve on Dec 12 closes COMPLETED (+1 streak), U4 closes MISSED (streak=0)
            dec12_late_solve = [
                {
                    "verdict": "OK",
                    "creationTimeSeconds": int(datetime(2026, 12, 12, 23, 40, tzinfo=IST).timestamp()),
                    "problem": {"contestId": 2222, "index": "A", "name": "NightSolve", "rating": 900, "tags": ["math"]},
                }
            ]

            def cf_for_overnight(handle, count=100):
                if handle == "ep_overnight_done":
                    return dec12_late_solve
                return []

            with (
                patch("app.tick._get_active_users", side_effect=pair_34),
                patch("app.poller.fetch_recent_submissions", side_effect=cf_for_overnight),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.tick.send_message", return_value="ok"),
                patch("app.tick.time_mod.sleep"),
            ):
                s_ok = run_tick(
                    db,
                    now_ist=datetime(2026, 12, 13, 21, 35, tzinfo=IST),
                    dry_run_messages=False,
                )
                assert s_ok["newly_missed"] == 1
                u3_after = db.get(User, U3)
                u4_after = db.get(User, U4)
                l3 = db.scalar(
                    select(DailyLog).where(DailyLog.telegram_chat_id == U3, DailyLog.log_date == dec12)
                )
                l4 = db.scalar(
                    select(DailyLog).where(DailyLog.telegram_chat_id == U4, DailyLog.log_date == dec12)
                )
                assert l3 is not None and l3.status == "COMPLETED"
                assert u3_after is not None and u3_after.current_streak == 5
                assert l4 is not None and l4.status == "MISSED"
                assert u4_after is not None and u4_after.current_streak == 0
    finally:
        tick_logger.removeHandler(handler)
        tick_logger.setLevel(old_level)


def _main() -> int:
    init_db()
    with SessionLocal() as db:
        cleanup_throwaway_data(db, chat_ids=TEST_IDS, verbose=False)

    try:
        _check_http_tick_background_and_lock()
        _check_error_isolation_logging_and_overnight_rollover()
        print("ALL TICK ENDPOINT CHECKS PASSED")
        return 0
    finally:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, chat_ids=TEST_IDS, verbose=False)


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
