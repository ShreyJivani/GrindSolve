"""Reproduce /streak behavior after admin-style streak edits and inconsistent/None fields."""

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
import traceback
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import text

import app.admin as admin
import app.bot as bot
from app.database import SessionLocal
import app.messages as messages
from app.models import DailyLog, User
from app.timeutils import IST, today_ist
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

TEST_CHAT_ID = 999999949


def _run_case(label: str, fn) -> None:
    print(f"\n=== CASE: {label} ===")
    try:
        fn()
        print("OK")
    except Exception:
        traceback.print_exc()


def _main() -> int:
    # Check live schema on Neon first (columns of users and daily_logs)
    with SessionLocal() as db:
        print("=== SCHEMA CHECK ===")
        for tbl in ("users", "daily_logs"):
            cols = db.execute(
                text(
                    "SELECT column_name, data_type, is_nullable, column_default "
                    "FROM information_schema.columns "
                    "WHERE table_name = :tbl ORDER BY ordinal_position"
                ),
                {"tbl": tbl},
            ).all()
            print(tbl, "->", [f"{c[0]}:{c[1]}(null={c[2]})" for c in cols])

        try:
            cleanup_throwaway_data(db, verbose=False)
            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="repro_streak_user",
                min_rating=800,
                daily_target=1,
                current_streak=2,
                longest_streak=5,
                is_active=True,
            )
            db.add(user)
            db.commit()

            def _patch_and_streak(payload: dict, cf_subs: list | None = None) -> None:
                code, resp = admin._patch_user_sync(TEST_CHAT_ID, payload)
                print(f"admin PATCH {payload} -> HTTP {code}: {resp.get('error', 'ok')}")
                if code != 200:
                    return
                with patch(
                    "app.poller.fetch_recent_submissions",
                    return_value=[] if cf_subs is None else cf_subs,
                ), patch("app.completion.send_message", return_value="ok"):
                    reply, ms = bot._handle_streak_with_milestone_sync(TEST_CHAT_ID)
                print(f"/streak reply (first line): {reply.splitlines()[0]} | milestone={bool(ms)}")

            _run_case("current_streak > longest_streak (10 > 5)", lambda: _patch_and_streak({"current_streak": 10}))
            _run_case("current_streak = 0", lambda: _patch_and_streak({"current_streak": 0}))
            _run_case("current_streak = 9999 (large)", lambda: _patch_and_streak({"current_streak": 9999}))
            _run_case("current_streak = 10000 (max)", lambda: _patch_and_streak({"current_streak": 10000}))

            # Case: completing today when current_streak = 6 -> hits milestone 7
            today = today_ist()
            solve_sub = [
                {
                    "verdict": "OK",
                    "creationTimeSeconds": int(datetime.now(IST).timestamp()) - 30,
                    "problem": {"contestId": 2100, "index": "A", "name": "ReproProb", "rating": 900, "tags": ["math"]},
                }
            ]
            _run_case(
                "current_streak = 6 then solve completes day (milestone 7)",
                lambda: _patch_and_streak({"current_streak": 6}, cf_subs=solve_sub),
            )

            # Case: None/missing values passed directly into streak_message
            _run_case(
                "streak_message with None current_streak / longest_streak / daily_target / today_status",
                lambda: messages.streak_message(
                    None, None, None, None, None, None, [None, None], datetime.now(IST)
                ),
            )

            # Case: daily_logs row with None log_date / None solved_count / None status (pure)
            _run_case(
                "streak_message with None now_ist",
                lambda: messages.streak_message(
                    "alice", 5, 5, 1, 1, "COMPLETED", ["COMPLETED"], None
                ),
            )

            # Case: /streak with a real handle that hits Telegram send_message
            # Check what happens with bot._handle_streak_with_milestone_sync when today_log has status COMPLETED
            # and completion_notified is False, and send_message runs.
            _run_case(
                "admin edit current_streak=10 then /streak when today is COMPLETED",
                lambda: _patch_and_streak({"current_streak": 10}),
            )

            # Case: check bot._handle_streak_with_milestone_sync with no CF mock (does not hit CF if already COMPLETED)
            def _test_completed_no_cf() -> None:
                reply, ms = bot._handle_streak_with_milestone_sync(TEST_CHAT_ID)
                print(f"/streak (COMPLETED) -> {reply.splitlines()[0]}")

            _run_case("COMPLETED /streak without mock", _test_completed_no_cf)

            # Case: check ALL real users' streak fields (NO private data printed!) for anomalies
            def _check_real_users_for_anomalies() -> None:
                rows = db.query(User).all()
                print(f"Total users in DB: {len(rows)}")
                for u in rows:
                    anomalies = []
                    if u.current_streak is None:
                        anomalies.append("current_streak=None")
                    if u.longest_streak is None:
                        anomalies.append("longest_streak=None")
                    if u.daily_target is None or u.daily_target <= 0:
                        anomalies.append(f"daily_target={u.daily_target}")
                    if u.current_streak is not None and u.longest_streak is not None and u.current_streak > u.longest_streak:
                        anomalies.append("current>longest")
                    if u.cf_handle is None:
                        anomalies.append("cf_handle=None")
                    # Try rendering pure streak_message with this user's values
                    logs = db.query(DailyLog).filter(DailyLog.telegram_chat_id == u.telegram_chat_id).all()
                    tlog = next((l for l in logs if l.log_date == today), None)
                    t_status = tlog.status if tlog else "PENDING"
                    t_solved = tlog.problems_solved_count if tlog else 0
                    week = [None] * 7
                    messages.streak_message(
                        u.cf_handle,
                        u.current_streak,
                        u.longest_streak,
                        t_solved,
                        u.daily_target,
                        t_status,
                        week,
                        datetime.now(IST),
                    )
                    if anomalies:
                        print(f"  User anomaly (chat_id={u.telegram_chat_id}): {anomalies}")
                    else:
                        print(f"  User chat_id={u.telegram_chat_id}: clean (streak={u.current_streak}, best={u.longest_streak}, today={t_status})")

            _run_case("audit live users for None/inconsistent fields", _check_real_users_for_anomalies)

            # Case: check admin._patch_user_sync with current_streak edited to 7 and test sending streak_command directly
            _run_case(
                "admin edit current_streak=1 then call _handle_streak_with_milestone_sync with real DB row having daily_log.last_reminded_at=None",
                lambda: _patch_and_streak({"current_streak": 1}),
            )

            # Case: admin sets current_streak > longest_streak explicitly (12 > 4) -> auto-raises longest_streak to 12
            def _test_admin_auto_raise_longest() -> None:
                code, resp = admin._patch_user_sync(TEST_CHAT_ID, {"current_streak": 12, "longest_streak": 4})
                assert code == 200 and resp["current_streak"] == 12 and resp["longest_streak"] == 12, resp
                print(f"auto-raised longest_streak={resp['longest_streak']}")

            _run_case("admin current_streak=12 > longest_streak=4 auto-raises longest_streak", _test_admin_auto_raise_longest)

            # Case: admin sets negative / float streak -> rejected cleanly with HTTP 400
            def _test_admin_reject_bad_streaks() -> None:
                for bad in ({"current_streak": -1}, {"longest_streak": -5}, {"current_streak": "abc"}):
                    code, resp = admin._patch_user_sync(TEST_CHAT_ID, bad)
                    assert code == 400 and "error" in resp, (bad, code, resp)
                print("bad streak inputs rejected with HTTP 400")

            _run_case("admin rejects negative and non-integer streak edits", _test_admin_reject_bad_streaks)

            # Case: admin sets current_streak=0 when today's log is COMPLETED -> resets today's log to PENDING
            def _test_admin_reset_syncs_today_log() -> None:
                tlog = db.query(DailyLog).filter_by(telegram_chat_id=TEST_CHAT_ID, log_date=today).one_or_none()
                if tlog is None:
                    tlog = DailyLog(telegram_chat_id=TEST_CHAT_ID, log_date=today, status="COMPLETED", problems_solved_count=1, completion_notified=True)
                    db.add(tlog)
                else:
                    tlog.status = "COMPLETED"
                    tlog.completion_notified = True
                db.commit()
                code, resp = admin._patch_user_sync(TEST_CHAT_ID, {"current_streak": 0})
                assert code == 200 and resp["current_streak"] == 0 and resp["today_status"] == "PENDING", resp
                print(f"after reset to 0: today_status={resp['today_status']}")

            _run_case("admin reset current_streak=0 syncs today's COMPLETED log back to PENDING", _test_admin_reset_syncs_today_log)

        finally:
            cleanup_throwaway_data(db, verbose=False)
    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
