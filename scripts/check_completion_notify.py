"""Verification checks for daily_logs.completion_notified and complete_day_and_notify."""

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select, text

from app.completion import complete_day_and_notify
from app.database import SessionLocal, ensure_completion_notified_column, init_db
from app.models import DailyLog, User
from app.tick import run_tick
from app.timeutils import IST
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

TEST_CHAT_ID = 999999979


def _main() -> int:
    init_db()
    ensure_completion_notified_column()  # idempotency check

    with SessionLocal() as db:
        col_exists = db.scalar(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'daily_logs' AND column_name = 'completion_notified'"
            )
        )
        assert col_exists == 1, "completion_notified column missing on daily_logs"

        try:
            cleanup_throwaway_data(db, verbose=False)

            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="notify_test_user",
                min_rating=800,
                daily_target=1,
                current_streak=2,
                longest_streak=2,
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            # 1. Transient error: commits COMPLETED + streak FIRST, leaves completion_notified=False
            d1 = date(2026, 12, 20)
            log1 = DailyLog(
                telegram_chat_id=TEST_CHAT_ID,
                log_date=d1,
                status="PENDING",
                problems_solved_count=1,
                reminders_sent=0,
            )
            db.add(log1)
            db.commit()
            db.refresh(log1)

            def _check_committed_then_fail(_cid: int, _txt: str) -> str:
                with SessionLocal() as probe:
                    p_log = probe.get(DailyLog, log1.id)
                    p_user = probe.get(User, TEST_CHAT_ID)
                    assert p_log is not None and p_log.status == "COMPLETED", "status not committed before send"
                    assert p_user is not None and p_user.current_streak == 3, "streak not committed before send"
                    assert p_log.completion_notified is True, "atomic claim not committed before send"
                return "error"

            res = complete_day_and_notify(db, user, log1, deliver=_check_committed_then_fail)
            db.refresh(log1)
            db.refresh(user)
            assert res == "error"
            assert log1.status == "COMPLETED" and user.current_streak == 3
            assert log1.completion_notified is False, "flag must reset to False on transient error"

            # 2. Retry via run_tick sends missed notification for today and sets flag True
            only_test_user = lambda session: [session.get(User, TEST_CHAT_ID)]
            sent_messages: list[tuple[int, str]] = []

            def _fake_deliver(cid: int, txt: str, _dry: bool, reply_markup=None) -> str:
                sent_messages.append((cid, txt))
                return "ok"

            with (
                patch("app.tick._get_active_users", side_effect=only_test_user),
                patch("app.tick._deliver_message", side_effect=_fake_deliver),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
            ):
                s = run_tick(db, now_ist=datetime(2026, 12, 20, 12, 0, tzinfo=IST), dry_run_messages=False)

            db.refresh(log1)
            assert s["retried_notifications"] == 1
            assert s["users_polled"] == 0, "COMPLETED user must not be polled again"
            assert len(sent_messages) == 1 and sent_messages[0][0] == TEST_CHAT_ID
            assert log1.completion_notified is True

            # 3. Calling complete_day_and_notify again NEVER double-sends
            res2 = complete_day_and_notify(
                db, user, log1, deliver=lambda _c, _t: (_ for _ in ()).throw(AssertionError("duplicate send!"))
            )
            assert res2 == "already_notified"

            # 4. Pre-today unnotified row is NOT retried by run_tick
            d_old = d1 - timedelta(days=1)
            log_old = DailyLog(
                telegram_chat_id=TEST_CHAT_ID,
                log_date=d_old,
                status="COMPLETED",
                problems_solved_count=1,
                completion_notified=False,
            )
            db.add(log_old)
            db.commit()
            sent_messages.clear()
            with (
                patch("app.tick._get_active_users", side_effect=only_test_user),
                patch("app.tick._deliver_message", side_effect=_fake_deliver),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
            ):
                s_old = run_tick(db, now_ist=datetime(2026, 12, 20, 12, 5, tzinfo=IST), dry_run_messages=False)
            assert s_old["retried_notifications"] == 0 and len(sent_messages) == 0

            # 5. 403 Forbidden marks user inactive and keeps completion_notified=True
            d2 = date(2026, 12, 21)
            log2 = DailyLog(
                telegram_chat_id=TEST_CHAT_ID,
                log_date=d2,
                status="PENDING",
                problems_solved_count=1,
            )
            db.add(log2)
            db.commit()
            db.refresh(log2)

            res_403 = complete_day_and_notify(db, user, log2, deliver=lambda _c, _t: "forbidden")
            db.refresh(log2)
            db.refresh(user)
            assert res_403 == "forbidden"
            assert user.is_active is False
            assert log2.completion_notified is True

            # 6. Late solve during rollover sends confirmation message
            user.is_active = True
            d_prev = date(2026, 12, 22)
            d_next = date(2026, 12, 23)
            log_prev = DailyLog(
                telegram_chat_id=TEST_CHAT_ID,
                log_date=d_prev,
                status="PENDING",
                problems_solved_count=0,
            )
            db.add(log_prev)
            db.commit()
            sent_messages.clear()

            late_ts = int(datetime(2026, 12, 22, 23, 55, tzinfo=IST).timestamp())
            late_subs = [
                {
                    "verdict": "OK",
                    "creationTimeSeconds": late_ts,
                    "problem": {
                        "contestId": 1998,
                        "index": "A",
                        "name": "LateNotifyTest",
                        "rating": 900,
                        "tags": ["math"],
                    },
                }
            ]
            with (
                patch("app.tick._get_active_users", side_effect=only_test_user),
                patch("app.tick._deliver_message", side_effect=_fake_deliver),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
                patch("app.poller.fetch_recent_submissions", return_value=late_subs),
            ):
                s_roll = run_tick(db, now_ist=datetime(2026, 12, 23, 0, 5, tzinfo=IST), dry_run_messages=False)

            db.refresh(log_prev)
            assert log_prev.status == "COMPLETED"
            assert log_prev.completion_notified is True
            assert s_roll["newly_missed"] == 0
            assert len(sent_messages) == 1 and "Done" in sent_messages[0][1] or "Target" in sent_messages[0][1] or "Goal" in sent_messages[0][1] or "Day locked" in sent_messages[0][1]

            print("ALL COMPLETION NOTIFY CHECKS PASSED")
        finally:
            cleanup_throwaway_data(db, verbose=False)

    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
