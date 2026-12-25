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
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 6, 30, tzinfo=IST)) is False
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 20, 8, 59, tzinfo=IST)) is False
    finally:
        main_mod._rollover_pending_flag = False
    print("  Rollover retry window (00:16-08:59 IST) OK")


def _check_jitter_and_direct_429_breaker() -> None:
    """Verify random 0..0.5s jitter, immediate HTTP 429 breaker trip, and clear on success."""
    class _FakeResp:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    sleeps: list[float] = []
    opened = 0
    cleared = 0

    def _fake_open(_path: str) -> None:
        nonlocal opened
        cf._breaker_may_be_open = True
        opened += 1

    def _fake_clear() -> None:
        nonlocal cleared
        if not cf._breaker_may_be_open:
            return
        cf._breaker_may_be_open = False
        cleared += 1

    cf._last_request_ts = None
    cf._breaker_may_be_open = False
    cf._breaker_open_until_dt = None
    cf._breaker_kind = None
    cf._breaker_cache_checked_mono = None
    with (
        patch("app.codeforces.requests.get", return_value=_FakeResp(200, {"status": "OK", "result": []})),
        patch("app.codeforces.random.uniform", return_value=0.4) as mock_rand,
        patch("app.codeforces.time.sleep", side_effect=lambda s: sleeps.append(s)),
        patch("app.codeforces._check_cf_circuit_breaker"),
        patch("app.codeforces._on_cf_rate_limit", side_effect=_fake_open),
        patch("app.codeforces._on_cf_success", side_effect=_fake_clear),
    ):
        cf._cf_get("user.status", {"handle": "alice"})
        cf._cf_get("user.status", {"handle": "bob"})

    mock_rand.assert_called_with(0.0, cf.CF_JITTER_MAX_SECONDS)
    assert len(sleeps) == 1 and sleeps[0] >= 2.45 and sleeps[0] <= 2.55, sleeps
    assert cleared == 0

    # Immediate HTTP 429 -> 1 request, opens breaker, NO retry storm
    calls = 0

    def _resp_429(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _FakeResp(429, {})

    cf._last_request_ts = None
    with (
        patch("app.codeforces.requests.get", side_effect=_resp_429),
        patch("app.codeforces.time.sleep"),
        patch("app.codeforces._check_cf_circuit_breaker"),
        patch("app.codeforces._on_cf_rate_limit", side_effect=_fake_open),
        patch("app.codeforces._on_cf_success", side_effect=_fake_clear),
    ):
        try:
            cf._cf_get("user.status", {"handle": "alice"})
            raise AssertionError("Expected CFRateLimited on HTTP 429")
        except cf.CFRateLimited:
            pass
    assert calls == 1, f"Expected immediate stop on HTTP 429, got {calls} calls"
    assert opened == 1

    # Next successful CF request clears the breaker flag
    with (
        patch("app.codeforces.requests.get", return_value=_FakeResp(200, {"status": "OK", "result": []})),
        patch("app.codeforces.time.sleep"),
        patch("app.codeforces._check_cf_circuit_breaker"),
        patch("app.codeforces._on_cf_rate_limit", side_effect=_fake_open),
        patch("app.codeforces._on_cf_success", side_effect=_fake_clear),
    ):
        ok, _ = cf._cf_get("user.status", {"handle": "alice"})
    assert ok is True and cleared == 1 and cf._breaker_may_be_open is False
    print("  Jitter (2.1s + 0..0.5s), immediate HTTP 429 trip, and success clear OK")


def _main() -> int:
    init_db()
    _check_head_routes()
    _check_quiet_hours_rollover_retry()
    _check_jitter_and_direct_429_breaker()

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

            # 6. Polling gates: start - 30m lead, 10m normal gap, 5m final-call & rollover gap, FROZEN skipped
            u_gate = db.get(User, TEST_CHAT_ID)
            assert u_gate is not None
            u_gate.last_checked_at = None
            u_gate.reminder_start_minute = 1080  # 18:00
            u_gate.final_call_minute = 1320      # 22:00
            u_gate.final_call_enabled = True
            u_gate.current_streak = 3
            db.commit()

            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.tick._deliver_message", return_value="ok"),
            ):
                # 17:29 IST (< 18:00 - 30m) -> NOT polled
                with patch("app.poller.fetch_recent_submissions", side_effect=AssertionError("Too early to poll")):
                    sg1 = run_tick(db, now_ist=datetime(2026, 12, 22, 17, 29, tzinfo=IST), dry_run_messages=False)
                assert sg1["checked"] == 0

                # 17:30 IST (== 18:00 - 30m) -> polled!
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    sg2 = run_tick(db, now_ist=datetime(2026, 12, 22, 17, 30, tzinfo=IST), dry_run_messages=False)
                assert sg2["checked"] == 1

                # 17:39 IST (9m < 10m normal gap) -> NOT polled
                with patch("app.poller.fetch_recent_submissions", side_effect=AssertionError("10m gap not elapsed")):
                    sg3 = run_tick(db, now_ist=datetime(2026, 12, 22, 17, 39, tzinfo=IST), dry_run_messages=False)
                assert sg3["checked"] == 0

                # 17:40 IST (10m elapsed) -> polled!
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    sg4 = run_tick(db, now_ist=datetime(2026, 12, 22, 17, 40, tzinfo=IST), dry_run_messages=False)
                assert sg4["checked"] == 1

                # 22:00 IST (final call) -> polled! 22:04 -> skipped (< 5m). 22:05 -> polled!
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    sf1 = run_tick(db, now_ist=datetime(2026, 12, 22, 22, 0, tzinfo=IST), dry_run_messages=False)
                assert sf1["checked"] == 1
                with patch("app.poller.fetch_recent_submissions", side_effect=AssertionError("5m final gap not elapsed")):
                    sf2 = run_tick(db, now_ist=datetime(2026, 12, 22, 22, 4, tzinfo=IST), dry_run_messages=False)
                assert sf2["checked"] == 0
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    sf3 = run_tick(db, now_ist=datetime(2026, 12, 22, 22, 5, tzinfo=IST), dry_run_messages=False)
                assert sf3["checked"] == 1

                # Rollover 5m gap: last_checked_at=00:05 skips 00:09, checks at 00:10
                u_gate.last_checked_at = datetime(2026, 12, 23, 0, 5, tzinfo=IST)
                db.commit()
                with patch("app.poller.fetch_recent_submissions", side_effect=AssertionError("5m rollover gap not elapsed")):
                    sr1 = run_tick(db, now_ist=datetime(2026, 12, 23, 0, 9, tzinfo=IST), dry_run_messages=False)
                assert sr1["checked"] == 0 and sr1["rollover_pending"] == 1
                with patch("app.poller.fetch_recent_submissions", return_value=[]):
                    sr2 = run_tick(db, now_ist=datetime(2026, 12, 23, 0, 10, tzinfo=IST), dry_run_messages=False)
                assert sr2["checked"] == 1 and sr2["newly_missed"] == 1

                # FROZEN day is never polled
                f_day = date(2026, 12, 23)
                db.add(DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=f_day, status="FROZEN", problems_solved_count=0))
                u_gate.last_checked_at = None
                db.commit()
                with patch("app.poller.fetch_recent_submissions", side_effect=AssertionError("FROZEN user must not be polled")):
                    sfz = run_tick(db, now_ist=datetime(2026, 12, 23, 19, 0, tzinfo=IST), dry_run_messages=False)
                assert sfz["checked"] == 0

            print("  Polling gates (start-30m, 10m normal, 5m final/rollover, FROZEN skip) OK")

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
