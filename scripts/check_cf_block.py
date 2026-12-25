"""Tests for CFBlocked classification, escalating backoff, alert accounting, softer reminders, and rollover safety.

Safety guarantees:
- Uses fake NEGATIVE chat IDs (-999999901, -999999902) only.
- Never sends real Telegram messages (all sends are mocked).
- Refuses to run against a non-local / production database unless --allow-prod is passed.
- Snapshots and restores system_state and deletes all fake rows in finally.

Usage:
    python scripts/check_cf_block.py              # refuses remote/prod DB unless --allow-prod
    python scripts/check_cf_block.py --allow-prod # runs against configured DB safely with full cleanup
"""

import argparse
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import sys
from unittest.mock import patch
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete

import app.admin_alerts as alerts
import app.callbacks as callbacks
import app.codeforces as cf
import app.config as app_config
from app.database import SessionLocal, init_db
from app.models import DailyLog, NotificationSent, SolvedProblem, SystemState, User
import app.poller as poller
from app.tick import run_tick
from app.timeutils import IST
import app.ui as ui
from scripts._test_lock import test_lock

FAKE_U1 = -999999901
FAKE_U2 = -999999902
FAKE_IDS = [FAKE_U1, FAKE_U2]
assert all(cid < -999999000 for cid in FAKE_IDS)


class _FakeResp:
    def __init__(
        self,
        status_code: int,
        text: str = "",
        headers: dict[str, str] | None = None,
        json_data: dict | list | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self._json_data = json_data

    def json(self):
        if self._json_data is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._json_data


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _is_prod_or_remote_db() -> bool:
    url = app_config.settings.database_url or ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("", "localhost", "127.0.0.1", "::1"):
        return False
    return True


def _cleanup_fake_users(db) -> None:
    db.rollback()
    assert all(cid < -999999000 for cid in FAKE_IDS)
    db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id.in_(FAKE_IDS)))
    db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id.in_(FAKE_IDS)))
    db.execute(delete(NotificationSent).where(NotificationSent.telegram_chat_id.in_(FAKE_IDS)))
    db.execute(delete(User).where(User.telegram_chat_id.in_(FAKE_IDS)))
    db.commit()


def _snapshot_state(db) -> dict[str, str]:
    return {r.key: r.value for r in db.query(SystemState).all()}


def _restore_state(db, snap: dict[str, str]) -> None:
    db.execute(delete(SystemState))
    for k, v in snap.items():
        db.add(SystemState(key=k, value=v))
    db.commit()


def _reset_cf_module() -> None:
    cf._last_request_ts = None
    cf._breaker_may_be_open = False
    cf._breaker_open_until_dt = None
    cf._breaker_kind = None
    cf._breaker_cache_checked_mono = None
    cf._block_diag_logged = False
    cf._last_success_persisted_mono = None


def _main() -> int:
    init_db()
    with SessionLocal() as db:
        snap = _snapshot_state(db)
        _cleanup_fake_users(db)
        alerts.reset_in_memory_alert_state()
        _reset_cf_module()

        handler = _ListHandler()
        cf_logger = logging.getLogger("app.codeforces")
        cf_logger.addHandler(handler)
        old_level = cf_logger.level
        cf_logger.setLevel(logging.WARNING)

        try:
            db.execute(delete(SystemState))
            db.commit()

            t0 = datetime(2026, 12, 21, 18, 0, tzinfo=IST)
            u1 = User(
                telegram_chat_id=FAKE_U1,
                cf_handle="blk_user_one",
                current_streak=4,
                longest_streak=6,
                daily_target=1,
                reminder_start_minute=1080,  # 18:00
                reminder_interval_minutes=60,
                final_call_minute=1320,
                is_active=True,
            )
            u2 = User(
                telegram_chat_id=FAKE_U2,
                cf_handle="blk_user_two",
                current_streak=2,
                longest_streak=5,
                daily_target=1,
                reminder_start_minute=1080,  # 18:00
                reminder_interval_minutes=60,
                final_call_minute=1320,
                is_active=True,
            )
            db.add_all([u1, u2])
            db.commit()

            only_two = lambda s: [s.get(User, FAKE_U1), s.get(User, FAKE_U2)]
            admin_alerts_sent: list[tuple[int, str]] = []

            def _fake_tg_send(chat_id, text, **kwargs):
                admin_alerts_sent.append((chat_id, text))
                return "ok"

            # 1. Escalating block backoff: 10m -> 20m -> 40m -> 60m -> 60m, reset on success, 429 stays 8m
            _, lvl1, mins1 = alerts.open_cf_block_breaker(db, t0)
            _, lvl2, mins2 = alerts.open_cf_block_breaker(db, t0 + timedelta(minutes=11))
            _, lvl3, mins3 = alerts.open_cf_block_breaker(db, t0 + timedelta(minutes=32))
            _, lvl4, mins4 = alerts.open_cf_block_breaker(db, t0 + timedelta(minutes=73))
            _, lvl5, mins5 = alerts.open_cf_block_breaker(db, t0 + timedelta(minutes=140))
            assert (lvl1, mins1) == (1, 10)
            assert (lvl2, mins2) == (2, 20)
            assert (lvl3, mins3) == (3, 40)
            assert (lvl4, mins4) == (4, 60)
            assert (lvl5, mins5) == (5, 60)

            alerts.record_cf_success(db, t0 + timedelta(minutes=201))
            info_after = alerts.get_cf_circuit_info(db, t0 + timedelta(minutes=201))
            assert info_after["block_level"] == 0 and info_after["open_until"] is None
            assert info_after["unreachable_since"] is None

            until_429 = alerts.open_cf_circuit_breaker(db, t0, kind="rate_limit")
            assert int((until_429 - t0).total_seconds() // 60) == 8
            assert alerts.get_cf_circuit_info(db, t0)["block_level"] == 0
            alerts.record_cf_success(db, t0 + timedelta(minutes=1))
            print("  Escalating block backoff (10->20->40->60->60), reset, and 8m 429 OK")

            # 2. Simulated 403 HTML opens breaker on FIRST call; zero further calls (incl. contest.list)
            #    Also checks User-Agent, Accept headers, diagnostic logged once, and status card text.
            db.execute(delete(SystemState))
            db.commit()
            _reset_cf_module()
            handler.messages.clear()

            http_calls: list[tuple[str, dict]] = []
            html_body = "<!doctype html><html><title>Just a moment...</title>cloudflare challenge</html>"

            def _fake_403_html(url, params=None, headers=None, timeout=None):
                http_calls.append((url, dict(headers or {})))
                return _FakeResp(
                    403,
                    text=html_body,
                    headers={"content-type": "text/html", "server": "cloudflare"},
                    json_data=None,
                )

            with (
                patch("app.codeforces.requests.get", side_effect=_fake_403_html),
                patch("app.codeforces.time.sleep"),
                patch("app.timeutils.now_ist", return_value=t0),
                patch("app.tick._get_active_users", side_effect=only_two),
                patch("app.tick.get_cf_circuit_open_until", return_value=None),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.telegram_send.send_message", side_effect=_fake_tg_send),
                patch("app.tick.send_message", side_effect=_fake_tg_send),
                patch.object(app_config, "ADMIN_CHAT_ID", -999999999),
            ):
                s_blk = run_tick(db, now_ist=t0, dry_run_messages=False)

                # Even calling contest.list, problemset.problems, user.info directly MUST NOT hit HTTP
                raised_contests = False
                try:
                    cf.fetch_upcoming_contests()
                except cf.CFBlocked:
                    raised_contests = True
                assert raised_contests, "contest.list must be blocked by open circuit breaker"

                raised_problemset = False
                try:
                    cf.fetch_problemset()
                except cf.CFBlocked:
                    raised_problemset = True
                assert raised_problemset, "problemset.problems must be blocked by open circuit breaker"

                info_res = cf.fetch_user_info("tourist")
                assert isinstance(info_res, dict) and info_res.get("status") == "error", info_res

            assert len(http_calls) == 1, f"Expected strictly 1 HTTP call before breaker opened, got {len(http_calls)}"
            sent_headers = http_calls[0][1]
            assert sent_headers.get("User-Agent") == "GrindSolve/1.0 personal habit bot"
            assert sent_headers.get("Accept") == "application/json"
            assert s_blk["cf_blocked"] is True and s_blk["stopped_early"] is True
            assert s_blk["cf_verifications_ok"] == 0

            diag_lines = [m for m in handler.messages if "block diagnostic" in m.lower()]
            assert len(diag_lines) == 1, diag_lines
            assert "403" in diag_lines[0] and "cloudflare" in diag_lines[0].lower()

            # Check /status card shows "Codeforces unreachable since 18:00 IST"
            st = alerts.get_system_status(db, t0 + timedelta(minutes=2))
            assert st["cf_unreachable_since_ist"] == "18:00 IST", st
            card = ui.build_admin_status_card(st)
            assert "Codeforces unreachable since 18:00 IST" in card, card
            print("  403 HTML -> CFBlocked on 1st call, 0 further calls, headers/diag/status OK")

            # Also verify HTTP 503 and non-JSON 200 classify as CFBlocked without retry
            for bad_resp in (
                _FakeResp(503, text="Service Unavailable", headers={"server": "nginx"}),
                _FakeResp(200, text="<html>oops</html>", headers={"content-type": "text/html"}),
            ):
                _reset_cf_module()
                seen = 0

                def _one_bad(*args, _r=bad_resp, **kwargs):
                    nonlocal seen
                    seen += 1
                    return _r

                with (
                    patch("app.codeforces.requests.get", side_effect=_one_bad),
                    patch("app.codeforces.time.sleep"),
                    patch("app.codeforces._on_cf_block"),
                    patch("app.codeforces._check_cf_circuit_breaker"),
                ):
                    try:
                        cf._cf_get("user.status", {"handle": "alice"})
                        raise AssertionError("Expected CFBlocked")
                    except cf.CFBlocked:
                        pass
                assert seen == 1, f"Expected no retry on {bad_resp.status_code}, got {seen}"
            print("  HTTP 503 and non-JSON 200 -> CFBlocked (no retry) OK")

            # 3. Alert accounting: tick where ALL calls fail (stopped_early=False) counts as failure; 3 in a row alerts admin
            db.execute(delete(SystemState))
            db.commit()
            _reset_cf_module()
            alerts.reset_in_memory_alert_state()
            admin_alerts_sent.clear()

            with (
                patch("app.tick._get_active_users", side_effect=only_two),
                patch("app.tick.get_cf_circuit_open_until", return_value=None),
                patch("app.poller.fetch_recent_submissions", return_value=None),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.telegram_send.send_message", side_effect=_fake_tg_send),
                patch("app.tick.send_message", side_effect=_fake_tg_send),
                patch.object(app_config, "ADMIN_CHAT_ID", -999999999),
            ):
                for i in range(3):
                    s_fail = run_tick(
                        db,
                        now_ist=t0 + timedelta(minutes=10 * i),
                        dry_run_messages=False,
                    )
                    assert s_fail["stopped_early"] is False
                    assert s_fail["cf_attempts"] >= 1 and s_fail["cf_verifications_ok"] == 0

            st_after_3 = alerts.get_system_status(db, t0 + timedelta(minutes=21))
            assert st_after_3["consecutive_cf_failures"] == 3, st_after_3
            assert any("3 ticks in a row" in txt for _, txt in admin_alerts_sent), admin_alerts_sent
            print("  Alert accounting (all calls fail -> counted as failure, 3x alerts admin) OK")

            # 4. Softer reminder text after 30 minutes of no successful CF answer + chk:now friendly reply
            sent_reminders: list[tuple[int, str]] = []
            alerts.record_cf_success(db, t0)
            alerts.open_cf_block_breaker(db, t0 + timedelta(minutes=1))
            db.add(
                DailyLog(
                    telegram_chat_id=FAKE_U1,
                    log_date=date(2026, 12, 21),
                    status="REMINDING",
                    problems_solved_count=0,
                    last_reminded_at=t0 - timedelta(minutes=65),
                )
            )
            db.commit()

            # Simulate 35 minutes later with open block breaker (open until +41m)
            t_35 = t0 + timedelta(minutes=35)
            alerts._set_state(db, alerts.KEY_CF_CIRCUIT_UNTIL, (t_35 + timedelta(minutes=5)).isoformat(), commit=True)
            assert alerts.is_cf_unreachable_30m(db, t_35) is True

            with (
                patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, FAKE_U1)]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.tick._deliver_message", side_effect=lambda cid, txt, dry, reply_markup=None: sent_reminders.append((cid, txt)) or "ok"),
            ):
                s_soft = run_tick(db, now_ist=t_35, dry_run_messages=False)

            assert s_soft["reminders_due"] == 1 and len(sent_reminders) == 1
            assert (
                "I couldn't check Codeforces right now, so I can't confirm today's solve. "
                "If you've already solved, please ignore this — I'll verify as soon as I can."
            ) in sent_reminders[0][1], sent_reminders[0][1]

            # chk:now button reply when CFBlocked
            callbacks._chk_last_ts.clear()
            with patch("app.callbacks.poll_user", side_effect=cf.CFBlocked("403 HTML")):
                outcome = callbacks._process_callback_sync(FAKE_U1, FAKE_U1, "Tester", "chk:now")
            assert outcome.alert == "Codeforces is not reachable right now, I'll check automatically when it is", outcome.alert
            assert outcome.show_alert is True
            print("  Softer reminder text (after 30m) + friendly chk:now reply OK")

            # 5. Rollover during CFBlocked marks nobody MISSED, preserves streak, uses larger count on retry,
            #    and alerts admin after 6 AM IST if still unverified.
            db.execute(delete(SystemState))
            db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id.in_(FAKE_IDS)))
            db.commit()
            _reset_cf_module()
            alerts.reset_in_memory_alert_state()
            admin_alerts_sent.clear()

            u1_db = db.get(User, FAKE_U1)
            assert u1_db is not None
            u1_db.current_streak = 7
            u1_db.last_checked_at = None
            db.add(
                DailyLog(
                    telegram_chat_id=FAKE_U1,
                    log_date=date(2026, 12, 20),
                    status="PENDING",
                    problems_solved_count=0,
                )
            )
            db.commit()

            t_roll = datetime(2026, 12, 21, 0, 5, tzinfo=IST)
            with (
                patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, FAKE_U1)]),
                patch("app.tick.get_cf_circuit_open_until", return_value=None),
                patch("app.poller.fetch_recent_submissions", side_effect=cf.CFBlocked("403")),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.telegram_send.send_message", side_effect=_fake_tg_send),
                patch.object(app_config, "ADMIN_CHAT_ID", -999999999),
            ):
                s_roll = run_tick(db, now_ist=t_roll, dry_run_messages=False)

            db.expire_all()
            log_old = db.query(DailyLog).filter_by(telegram_chat_id=FAKE_U1, log_date=date(2026, 12, 20)).one()
            assert s_roll["newly_missed"] == 0 and s_roll["rollover_pending"] == 1
            assert log_old.status == "PENDING"
            assert db.get(User, FAKE_U1).current_streak == 7

            # After 6 AM IST with still-pending unverified day -> admin alert fires
            db.execute(delete(SystemState))
            db.commit()
            _reset_cf_module()
            t_after_6 = datetime(2026, 12, 21, 6, 10, tzinfo=IST)
            seen_counts: list[int] = []

            def _record_count_then_block(handle, count=100):
                seen_counts.append(count)
                raise cf.CFBlocked("still blocked at 6am")

            with (
                patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, FAKE_U1)]),
                patch("app.tick.get_cf_circuit_open_until", return_value=None),
                patch("app.poller.fetch_recent_submissions", side_effect=_record_count_then_block),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.telegram_send.send_message", side_effect=_fake_tg_send),
                patch.object(app_config, "ADMIN_CHAT_ID", -999999999),
            ):
                s_6am = run_tick(db, now_ist=t_after_6, dry_run_messages=False)

            assert s_6am["newly_missed"] == 0 and s_6am["rollover_pending"] == 1
            assert seen_counts and seen_counts[0] >= 300, seen_counts
            assert any("after 6 AM IST" in txt for _, txt in admin_alerts_sent), admin_alerts_sent

            # Verify truncation safety: full page still inside target_day defers rollover check (returns None)
            day_start_ts = int(datetime(2026, 12, 20, 0, 0, tzinfo=IST).timestamp())
            fake_full = [{"creationTimeSeconds": day_start_ts + 60, "verdict": "WRONG_ANSWER"} for _ in range(1000)]
            with patch("app.poller.fetch_recent_submissions", return_value=fake_full):
                assert poller._fetch_submissions_for_day("blk_user_one", date(2026, 12, 20), date(2026, 12, 21), day_start_ts) is None
            print("  Rollover safety (CFBlocked, larger count>=300, >6 AM alert, truncation guard) OK")

            print("ALL CF BLOCK CHECKS PASSED")
            return 0
        finally:
            cf_logger.removeHandler(handler)
            cf_logger.setLevel(old_level)
            _reset_cf_module()
            alerts.reset_in_memory_alert_state()
            _restore_state(db, snap)
            _cleanup_fake_users(db)


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify CFBlocked handling, backoff, reminders, and rollover safety.")
    parser.add_argument(
        "--allow-prod",
        action="store_true",
        help="Allow running against a non-local/production DATABASE_URL (uses fake negative IDs and restores state).",
    )
    args = parser.parse_args()

    if _is_prod_or_remote_db() and not args.allow_prod:
        print(
            "Refusing to run against a remote/production DATABASE_URL without --allow-prod.",
            file=sys.stderr,
        )
        return 2

    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
