"""Offline test script simulating HTTP 429 on consecutive /tick runs (no Neon, no Telegram, no live CF).

Run:
    python scripts/test_429_resilience.py
"""

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.codeforces as cf
import app.main as main_mod
from app.models import Base, DailyLog, User
from app.tick import run_tick
from app.timeutils import IST


class _Fake429Resp:
    status_code = 429
    text = "Too Many Requests"
    headers = {"content-type": "text/plain"}

    def json(self):
        raise ValueError("not json")


def _reset_cf() -> None:
    cf._last_request_ts = None
    cf._breaker_may_be_open = False
    cf._breaker_open_until_dt = None
    cf._breaker_kind = None
    cf._breaker_cache_checked_mono = None
    cf._block_diag_logged = False
    cf._last_success_persisted_mono = None


def main() -> int:
    # Isolated in-memory SQLite DB — never touches Neon or real users.
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    # 1. Verify 2.1s base delay constant and immediate HTTP 429 -> CFRateLimited (no retry storm).
    assert cf.CF_MIN_INTERVAL_SECONDS == 2.1, cf.CF_MIN_INTERVAL_SECONDS
    _reset_cf()
    http_attempts = 0
    breaker_opened_flag = False

    def _fake_429_http(*args, **kwargs):
        nonlocal http_attempts
        http_attempts += 1
        return _Fake429Resp()

    def _fake_open_rl(_path):
        nonlocal breaker_opened_flag
        breaker_opened_flag = True

    with (
        patch("app.codeforces.requests.get", side_effect=_fake_429_http),
        patch("app.codeforces._check_cf_circuit_breaker"),
        patch("app.codeforces._on_cf_rate_limit", side_effect=_fake_open_rl),
    ):
        raised = False
        try:
            cf._cf_get("user.status", {"handle": "alice"})
        except cf.CFRateLimited as exc:
            raised = True
            assert exc.breaker_opened is True
        assert raised and http_attempts == 1 and breaker_opened_flag is True
    print("[PASS] 1. HTTP 429 trips CFRateLimited on attempt 1 (2.1s delay intact, breaker opened)")

    with Session() as db:
        t0 = datetime(2026, 12, 25, 18, 0, tzinfo=IST)
        u_never = User(
            telegram_chat_id=-101,
            cf_handle="never_checked",
            current_streak=5,
            longest_streak=5,
            daily_target=1,
            reminder_start_minute=1080,  # 18:00
            reminder_interval_minutes=60,
            final_call_minute=1320,      # 22:00
            buddy_chat_id=-999,
            last_checked_at=None,
            is_active=True,
        )
        u_old = User(
            telegram_chat_id=-102,
            cf_handle="old_checked",
            current_streak=3,
            longest_streak=4,
            daily_target=1,
            reminder_start_minute=1080,
            reminder_interval_minutes=60,
            final_call_minute=1320,
            last_checked_at=t0 - timedelta(hours=4),
            is_active=True,
        )
        u_recent = User(
            telegram_chat_id=-103,
            cf_handle="recent_checked",
            current_streak=2,
            longest_streak=3,
            daily_target=1,
            reminder_start_minute=1080,
            reminder_interval_minutes=60,
            final_call_minute=1320,
            last_checked_at=t0 - timedelta(minutes=20),
            is_active=True,
        )
        db.add_all([u_never, u_old, u_recent])
        db.commit()

        claimed: set[tuple[int, str, str]] = set()
        sent: list[tuple[int, str]] = []
        poll_order: list[str] = []
        breaker_until: list[datetime | None] = [None]
        cf_failures: list[str] = []

        def fake_claim(chat_id, kind, period_key, db=None):
            key = (chat_id, kind, period_key)
            if key in claimed:
                return False
            claimed.add(key)
            return True

        def fake_release(chat_id, kind, period_key, db=None):
            claimed.discard((chat_id, kind, period_key))
            return True

        def fake_open_breaker(_db, now_ist=None, minutes=8, kind="rate_limit"):
            breaker_until[0] = now_ist + timedelta(minutes=minutes)
            return breaker_until[0]

        def fake_get_breaker(_db, now_ist=None):
            if breaker_until[0] is not None and now_ist < breaker_until[0]:
                return breaker_until[0]
            return None

        def fake_poll_429(_db, user, day=None, **kwargs):
            poll_order.append(user.cf_handle)
            raise cf.CFRateLimited("HTTP 429 on user.status")

        def fake_deliver(chat_id, text, dry_run, reply_markup=None):
            sent.append((chat_id, text))
            return "ok"

        common_patches = (
            patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, -103), s.get(User, -102), s.get(User, -101)]),
            patch("app.tick.claim_notification", side_effect=fake_claim),
            patch("app.tick.release_notification", side_effect=fake_release),
            patch("app.tick.cleanup_old_notifications", return_value=0),
            patch("app.tick.open_cf_circuit_breaker", side_effect=fake_open_breaker),
            patch("app.tick.get_cf_circuit_open_until", side_effect=fake_get_breaker),
            patch("app.tick.get_cf_circuit_info", side_effect=lambda _db, now: {"open_until": fake_get_breaker(_db, now), "kind": "rate_limit", "block_level": 0, "unreachable_since": None, "last_success_at": None}),
            patch("app.tick.is_cf_unreachable_30m", return_value=False),
            patch("app.tick.record_cf_failure", side_effect=lambda _db, reason, _now: cf_failures.append(reason) or (len(cf_failures), False)),
            patch("app.tick.record_tick_success", return_value=False),
            patch("app.tick.cache_needs_sync", return_value=False),
            patch("app.tick.fetch_upcoming_contests", side_effect=AssertionError("Must not call contest.list while stopped")),
            patch("app.tick._deliver_message", side_effect=fake_deliver),
        )

        # 2. Tick 1 at 18:00: 429 on oldest/never-checked user -> stops polling, sends honest reminder to ALL 3 users.
        _reset_cf()
        with (
            common_patches[0], common_patches[1], common_patches[2], common_patches[3],
            common_patches[4], common_patches[5], common_patches[6], common_patches[7],
            common_patches[8], common_patches[9], common_patches[10], common_patches[11],
            common_patches[12],
            patch("app.tick.poll_user", side_effect=fake_poll_429),
        ):
            s1 = run_tick(db, now_ist=t0, dry_run_messages=False)

        assert poll_order == ["never_checked"], f"Expected never_checked first & stop on 429, got {poll_order}"
        assert s1["cf_rate_limited"] is True and s1["stopped_early"] is True
        assert s1["reminders_due"] == 3 and len(sent) == 3, (s1, len(sent))
        for cid, txt in sent:
            assert "couldn't check Codeforces" in txt and "ignore" in txt.lower(), (cid, txt)
        assert len(cf_failures) == 1
        print("[PASS] 2. Tick 1 (18:00): polled never_checked first, stopped on 429, sent honest reminder to all 3 users")

        # 3. Tick 2 at 18:03 (breaker open): 0 CF calls, 0 duplicate reminders!
        sent.clear()
        poll_order.clear()
        with (
            common_patches[0], common_patches[1], common_patches[2], common_patches[3],
            common_patches[4], common_patches[5], common_patches[6], common_patches[7],
            common_patches[8], common_patches[9], common_patches[10], common_patches[11],
            common_patches[12],
            patch("app.tick.poll_user", side_effect=AssertionError("Must not poll while breaker open")),
        ):
            s2 = run_tick(db, now_ist=t0 + timedelta(minutes=3), dry_run_messages=False)

        assert s2["cf_circuit_open"] is True and s2["checked"] == 0
        assert s2["reminders_due"] == 0 and len(sent) == 0
        print("[PASS] 3. Tick 2 (18:03, breaker open): 0 CF calls, 0 duplicate reminders")

        # 4. Tick 3 at 22:00 (breaker still open via simulated 429): sends honest FINAL CALL once; 22:30 sends 0 dupes.
        breaker_until[0] = t0 + timedelta(hours=5)
        sent.clear()
        with (
            common_patches[0], common_patches[1], common_patches[2], common_patches[3],
            common_patches[4], common_patches[5], common_patches[6], common_patches[7],
            common_patches[8], common_patches[9], common_patches[10], common_patches[11],
            common_patches[12],
            patch("app.tick.poll_user", side_effect=AssertionError("Must not poll while breaker open")),
        ):
            s_fc = run_tick(db, now_ist=datetime(2026, 12, 25, 22, 0, tzinfo=IST), dry_run_messages=False)
            s_fc2 = run_tick(db, now_ist=datetime(2026, 12, 25, 22, 30, tzinfo=IST), dry_run_messages=False)

        assert s_fc["final_calls_due"] == 3 and len(sent) == 3
        assert s_fc2["final_calls_due"] == 0
        assert all("Final call!" in txt and "couldn't check Codeforces" in txt and "ignore" in txt.lower() for _, txt in sent)
        print("[PASS] 4. Final call (22:00 & 22:30, breaker open): honest text sent once per user, 0 duplicates")

        # 5. In-tick "skipped" result still sends due reminder with honest text (no exception raised).
        breaker_until[0] = None
        day2 = date(2026, 12, 26)
        t_day2 = datetime(2026, 12, 26, 18, 0, tzinfo=IST)
        db.add(DailyLog(telegram_chat_id=-101, log_date=day2, status="PENDING", problems_solved_count=0))
        db.commit()
        sent.clear()
        with (
            patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, -101)]),
            patch("app.tick.claim_notification", side_effect=fake_claim),
            patch("app.tick.release_notification", side_effect=fake_release),
            patch("app.tick.cleanup_old_notifications", return_value=0),
            patch("app.tick.open_cf_circuit_breaker", side_effect=fake_open_breaker),
            patch("app.tick.get_cf_circuit_open_until", side_effect=fake_get_breaker),
            patch("app.tick.is_cf_unreachable_30m", return_value=False),
            patch("app.tick.record_cf_failure", return_value=(1, False)),
            patch("app.tick.record_tick_success", return_value=False),
            patch("app.tick.cache_needs_sync", return_value=False),
            patch("app.tick.fetch_upcoming_contests", return_value=[]),
            patch("app.tick._deliver_message", side_effect=fake_deliver),
            patch("app.tick.poll_user", return_value="skipped"),
        ):
            s_skip = run_tick(db, now_ist=t_day2, dry_run_messages=False)

        assert s_skip["reminders_due"] == 1 and len(sent) == 1
        assert "couldn't check Codeforces" in sent[0][1] and "ignore" in sent[0][1].lower()
        print("[PASS] 5. poll_user 'skipped': due reminder still sent with honest wording")

        # 6. Rollover safety: 429 and 'inactive' NEVER mark MISSED, reset streak, or message buddy;
        #    quiet hours stay open through 08:59 IST when rollover_pending is True; closes once CF answers OK.
        db.query(DailyLog).delete(synchronize_session="fetch")
        db.commit()
        db.expire_all()
        roll_day = date(2026, 12, 24)
        db.add(DailyLog(telegram_chat_id=-101, log_date=roll_day, status="FINAL_CALL", problems_solved_count=0))
        u1 = db.get(User, -101)
        u1.current_streak = 5
        u1.last_checked_at = None
        db.commit()
        sent.clear()
        breaker_until[0] = None

        with (
            patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, -101)]),
            patch("app.tick.claim_notification", side_effect=fake_claim),
            patch("app.tick.release_notification", side_effect=fake_release),
            patch("app.tick.cleanup_old_notifications", return_value=0),
            patch("app.tick.open_cf_circuit_breaker", side_effect=fake_open_breaker),
            patch("app.tick.get_cf_circuit_open_until", side_effect=fake_get_breaker),
            patch("app.tick.is_cf_unreachable_30m", return_value=False),
            patch("app.tick.record_cf_failure", return_value=(1, False)),
            patch("app.tick.record_tick_success", return_value=False),
            patch("app.tick.cache_needs_sync", return_value=False),
            patch("app.tick.fetch_upcoming_contests", return_value=[]),
            patch("app.tick._deliver_message", side_effect=fake_deliver),
            patch("app.tick.poll_user", side_effect=cf.CFRateLimited("429 at 00:05")),
        ):
            s_roll_429 = run_tick(db, now_ist=datetime(2026, 12, 25, 0, 5, tzinfo=IST), dry_run_messages=False)

        old_log = db.query(DailyLog).filter_by(telegram_chat_id=-101, log_date=roll_day).one()
        assert s_roll_429["newly_missed"] == 0 and s_roll_429["buddy_alerts_due"] == 0
        assert s_roll_429["rollover_pending"] == 1
        assert old_log.status == "FINAL_CALL" and db.get(User, -101).current_streak == 5
        assert sent == []

        # Also verify 'inactive' return does NOT trigger MISSED/reset/buddy alert.
        breaker_until[0] = None
        with (
            patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, -101)]),
            patch("app.tick.claim_notification", side_effect=fake_claim),
            patch("app.tick.release_notification", side_effect=fake_release),
            patch("app.tick.cleanup_old_notifications", return_value=0),
            patch("app.tick.open_cf_circuit_breaker", side_effect=fake_open_breaker),
            patch("app.tick.get_cf_circuit_open_until", side_effect=fake_get_breaker),
            patch("app.tick.is_cf_unreachable_30m", return_value=False),
            patch("app.tick.record_cf_failure", return_value=(1, False)),
            patch("app.tick.record_tick_success", return_value=False),
            patch("app.tick.cache_needs_sync", return_value=False),
            patch("app.tick.fetch_upcoming_contests", return_value=[]),
            patch("app.tick._deliver_message", side_effect=fake_deliver),
            patch("app.tick.poll_user", return_value="inactive"),
        ):
            s_roll_inact = run_tick(db, now_ist=datetime(2026, 12, 25, 0, 20, tzinfo=IST), dry_run_messages=False)
        assert s_roll_inact["newly_missed"] == 0 and s_roll_inact["buddy_alerts_due"] == 0
        assert old_log.status == "FINAL_CALL" and db.get(User, -101).current_streak == 5

        # Quiet hours check while rollover pending vs healthy night.
        main_mod._rollover_pending_flag = True
        try:
            for hh, mm in ((0, 16), (1, 30), (5, 59), (6, 30), (8, 59)):
                assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 25, hh, mm, tzinfo=IST)) is False, (hh, mm)
        finally:
            main_mod._rollover_pending_flag = False
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 25, 1, 30, tzinfo=IST)) is True
        assert main_mod._is_tick_quiet_hours(datetime(2026, 12, 25, 6, 30, tzinfo=IST)) is True

        # Retry at 02:00 IST once CF answers OK with no solves -> now marks MISSED, resets streak, alerts buddy.
        with (
            patch("app.tick._get_active_users", side_effect=lambda s: [s.get(User, -101)]),
            patch("app.tick.claim_notification", side_effect=fake_claim),
            patch("app.tick.release_notification", side_effect=fake_release),
            patch("app.tick.cleanup_old_notifications", return_value=0),
            patch("app.tick.open_cf_circuit_breaker", side_effect=fake_open_breaker),
            patch("app.tick.get_cf_circuit_open_until", side_effect=fake_get_breaker),
            patch("app.tick.is_cf_unreachable_30m", return_value=False),
            patch("app.tick.record_cf_failure", return_value=(1, False)),
            patch("app.tick.record_tick_success", return_value=False),
            patch("app.tick.cache_needs_sync", return_value=False),
            patch("app.tick.fetch_upcoming_contests", return_value=[]),
            patch("app.tick._deliver_message", side_effect=fake_deliver),
            patch("app.tick.poll_user", return_value="no_new_solves"),
        ):
            s_roll_ok = run_tick(db, now_ist=datetime(2026, 12, 25, 2, 0, tzinfo=IST), dry_run_messages=False)

        assert s_roll_ok["newly_missed"] == 1 and s_roll_ok["buddy_alerts_due"] == 1
        assert s_roll_ok["rollover_pending"] == 0
        assert old_log.status == "MISSED" and db.get(User, -101).current_streak == 0
        assert {cid for cid, _ in sent} == {-101, -999}
        print("[PASS] 6. Rollover (00:05 429, inactive guard, 00:16-08:59 retry window, 02:00 recovery -> MISSED + buddy)")

        # 7. Fairness order across retries: after never_checked gets a successful check, old_checked goes FIRST next tick.
        poll_order.clear()
        u_never = db.get(User, -101)
        u_old = db.get(User, -102)
        u_recent = db.get(User, -103)
        u_never.last_checked_at = datetime(2026, 12, 25, 19, 0, tzinfo=IST)
        u_old.last_checked_at = datetime(2026, 12, 25, 14, 0, tzinfo=IST)
        u_recent.last_checked_at = datetime(2026, 12, 25, 17, 40, tzinfo=IST)
        db.commit()

        with (
            common_patches[0], common_patches[1], common_patches[2], common_patches[3],
            common_patches[4], common_patches[5], common_patches[6], common_patches[7],
            common_patches[8], common_patches[9], common_patches[10], common_patches[11],
            common_patches[12],
            patch("app.tick.poll_user", side_effect=fake_poll_429),
        ):
            run_tick(db, now_ist=datetime(2026, 12, 25, 19, 20, tzinfo=IST), dry_run_messages=False)

        assert poll_order == ["old_checked"], poll_order
        print("[PASS] 7. Fairness: oldest-checked user (old_checked) polled first on next tick")

    print("ALL 429 RESILIENCE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
