"""Checks for 8-minute CF circuit breaker, rollover outage safety, HEAD routes, and status card."""

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from sqlalchemy import delete, event

import app.admin_alerts as alerts
import app.codeforces as cf
from app.database import SessionLocal, engine, init_db
import app.main as main_mod
from app.models import DailyLog, SystemState, User
from app.tick import run_tick
from app.timeutils import IST
import app.ui as ui
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

TEST_CHAT_ID = 999999930


def _snapshot_state(db) -> dict[str, str]:
    return {r.key: r.value for r in db.query(SystemState).all()}


def _restore_state(db, snap: dict[str, str]) -> None:
    db.execute(delete(SystemState))
    for k, v in snap.items():
        db.add(SystemState(key=k, value=v))
    db.commit()


def _check_head_routes() -> None:
    hits: list[str] = []

    def count_sql(conn, cursor, statement, parameters, context, executemany):
        hits.append(statement)

    event.listen(engine, "before_cursor_execute", count_sql)
    client = TestClient(main_mod.app)
    try:
        rh = client.head("/health")
        rg = client.get("/health")
        r_idx_h = client.head("/")
        r_idx_g = client.get("/")
    finally:
        event.remove(engine, "before_cursor_execute", count_sql)

    assert rh.status_code == 200 and rh.content == b"", (rh.status_code, rh.content)
    assert rg.status_code == 200 and rg.json() == {"status": "ok"}
    assert r_idx_h.status_code == 200 and r_idx_h.content == b""
    assert r_idx_g.status_code == 200 and "GrindSolve" in r_idx_g.text
    assert len(hits) == 0, f"Health/index routes must not query DB, got {hits}"
    print("  HEAD/GET /health and / OK (0 DB queries)")


def _check_quiet_hours_rollover_retry() -> None:
    main_mod._rollover_pending_flag = False
    assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 1, 30, tzinfo=IST)) is True
    assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 5, 59, tzinfo=IST)) is True

    main_mod._rollover_pending_flag = True
    try:
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 1, 30, tzinfo=IST)) is False
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 5, 59, tzinfo=IST)) is False
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 6, 30, tzinfo=IST)) is True
    finally:
        main_mod._rollover_pending_flag = False
    print("  Rollover retry window (00:16-06:00 IST) OK")


def _main() -> int:
    init_db()
    _check_head_routes()
    _check_quiet_hours_rollover_retry()

    with SessionLocal() as db:
        snap = _snapshot_state(db)
        cleanup_throwaway_data(db, verbose=False)
        try:
            db.execute(delete(SystemState))
            db.commit()
            alerts.reset_in_memory_alert_state()

            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="rel_test_user",
                current_streak=5,
                longest_streak=10,
                daily_target=1,
                reminder_start_minute=1080,  # 18:00
                reminder_interval_minutes=60,
                final_call_minute=1320,      # 22:00
                is_active=True,
            )
            db.add(user)
            db.add(
                DailyLog(
                    telegram_chat_id=TEST_CHAT_ID,
                    log_date=date(2026, 12, 20),
                    status="PENDING",
                    problems_solved_count=0,
                )
            )
            db.commit()

            only_test = lambda s: [s.get(User, TEST_CHAT_ID)]
            t0 = datetime(2026, 12, 20, 18, 0, tzinfo=IST)

            # 1. Simulate CFRateLimited -> opens 8-minute circuit breaker
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.poller.fetch_recent_submissions", side_effect=cf.CFRateLimited("HTTP 429")),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                s_open = run_tick(db, now_ist=t0, dry_run_messages=False)

            assert s_open["cf_rate_limited"] is True
            assert s_open["stopped_early"] is True
            assert alerts.get_cf_circuit_open_until(db, t0 + timedelta(minutes=3)) is not None

            # Status card displays OPEN circuit breaker
            st_open = alerts.get_system_status(db, t0 + timedelta(minutes=3))
            assert st_open["cf_circuit_open"] is True and st_open["cf_circuit_minutes_left"] >= 4
            card_open = ui.build_admin_status_card(st_open)
            assert "OPEN" in card_open and "Rollover pending" in card_open

            # 2. Tick at +3 min skips ALL CF polling, STILL sends due reminder!
            sent: list[tuple[int, str]] = []
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.poller.fetch_recent_submissions", side_effect=AssertionError("Must NOT poll CF while circuit open")),
                patch("app.tick._deliver_message", side_effect=lambda cid, txt, dry, reply_markup=None: sent.append((cid, txt)) or "ok"),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", side_effect=AssertionError("Must NOT fetch contests while circuit open")),
            ):
                s_skip = run_tick(db, now_ist=t0 + timedelta(minutes=3), dry_run_messages=False)

            assert s_skip["cf_circuit_open"] is True
            assert s_skip["checked"] == 0
            assert s_skip["reminders_due"] == 1
            assert len(sent) == 1
            print("  8-minute circuit breaker skip + reminder continuation OK")

            # 3. Tick at +9 min polls normally and clears circuit breaker
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick._deliver_message", return_value="ok"),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                s_recover = run_tick(db, now_ist=t0 + timedelta(minutes=9), dry_run_messages=False)

            assert s_recover["cf_circuit_open"] is False
            assert s_recover["checked"] == 1
            assert alerts.get_cf_circuit_open_until(db, t0 + timedelta(minutes=9)) is None
            print("  Circuit breaker recovery after 8 minutes OK")

            # 4. Simulated Codeforces outage at 12:05 AM rollover leaves user PENDING (NOT MISSED, streak untouched!)
            t_roll = datetime(2026, 12, 21, 0, 5, tzinfo=IST)
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.poller.fetch_recent_submissions", side_effect=cf.CFUnavailable("timeout")),
                patch("app.tick._deliver_message", return_value="ok"),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                s_outage = run_tick(db, now_ist=t_roll, dry_run_messages=False)

            db.expire_all()
            old_log = db.query(DailyLog).filter_by(telegram_chat_id=TEST_CHAT_ID, log_date=date(2026, 12, 20)).one()
            u_after = db.get(User, TEST_CHAT_ID)
            assert s_outage["newly_missed"] == 0
            assert s_outage["rollover_pending"] == 1
            assert old_log.status != "MISSED"
            assert u_after is not None and u_after.current_streak == 5

            st_pending = alerts.get_system_status(db, t_roll + timedelta(minutes=5))
            assert st_pending["rollover_pending_count"] >= 1
            print("  Rollover outage safety (no MISSED, streak preserved, rollover_pending=1) OK")

            # 5. Once CF responds at 01:30 IST with no solves, user is marked MISSED and streak resets to 0
            t_retry = datetime(2026, 12, 21, 1, 30, tzinfo=IST)
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick._deliver_message", return_value="ok"),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                s_close = run_tick(db, now_ist=t_retry, dry_run_messages=False)

            db.expire_all()
            old_log = db.query(DailyLog).filter_by(telegram_chat_id=TEST_CHAT_ID, log_date=date(2026, 12, 20)).one()
            u_after = db.get(User, TEST_CHAT_ID)
            assert s_close["newly_missed"] == 1
            assert s_close["rollover_pending"] == 0
            assert old_log.status == "MISSED"
            assert u_after is not None and u_after.current_streak == 0
            print("  Rollover retry resolves MISSED once CF answers OK")

            print("ALL RELIABILITY CHECKS PASSED")
        finally:
            alerts.reset_in_memory_alert_state()
            _restore_state(db, snap)
            cleanup_throwaway_data(db, verbose=False)
    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
