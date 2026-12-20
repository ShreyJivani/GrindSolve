"""Tests for notifications_sent atomic claim/release duplicate protection."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, select

from app.contests import run_contest_alerts
from app.database import SessionLocal, ensure_notifications_sent_table, init_db
from app.models import DailyLog, NotificationSent, User
from app.notifications import (
    claim_notification,
    cleanup_old_notifications,
    release_notification,
    reminder_slot_kind,
    should_skip_reminders,
)
from app.tick import run_tick
from app.timeutils import IST
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

TEST_USER_ID = 999999935
TEST_BUDDY_ID = 999999936
TEST_CONTEST_ID = 990006


def _main() -> int:
    init_db()
    ensure_notifications_sent_table()

    with SessionLocal() as db:
        cleanup_throwaway_data(db, verbose=False)
        try:
            # 1. Pure slot & skip checks (including future FROZEN status)
            assert reminder_slot_kind(1080, 1080, 60) == "reminder_1"
            assert reminder_slot_kind(1139, 1080, 60) == "reminder_1"
            assert reminder_slot_kind(1140, 1080, 60) == "reminder_2"
            assert reminder_slot_kind(1080, 1080, 30) == "reminder_1"
            assert reminder_slot_kind(1110, 1080, 30) == "reminder_2"
            assert should_skip_reminders(DailyLog(status="COMPLETED")) is True
            assert should_skip_reminders(DailyLog(status="MISSED")) is True
            assert should_skip_reminders(DailyLog(status="FROZEN")) is True
            assert should_skip_reminders(DailyLog(status="PENDING")) is False
            assert should_skip_reminders(None) is False

            # 2. Simultaneous concurrent claims: EXACTLY ONE thread wins!
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(claim_notification, TEST_USER_ID, "reminder_1", "2026-12-20"),
                    pool.submit(claim_notification, TEST_USER_ID, "reminder_1", "2026-12-20"),
                ]
                results = [f.result() for f in futures]
            assert sorted(results) == [False, True], f"Expected exactly one winner, got {results}"

            # Release lets a retry claim again
            assert release_notification(TEST_USER_ID, "reminder_1", "2026-12-20") is True
            assert claim_notification(TEST_USER_ID, "reminder_1", "2026-12-20") is True
            assert release_notification(TEST_USER_ID, "reminder_1", "2026-12-20") is True

            # 3. DB error during claim refuses to send (returns False, never raises)
            with patch("app.notifications.SessionLocal", side_effect=RuntimeError("db down")):
                assert claim_notification(TEST_USER_ID, "reminder_9", "2026-12-20") is False

            # 4. Same tick logic run TWICE in a row for reminder_1 sends ONLY ONCE
            user = User(
                telegram_chat_id=TEST_USER_ID,
                cf_handle="nodup_test_user",
                is_active=True,
                buddy_chat_id=TEST_BUDDY_ID,
                reminder_start_minute=1080,
                reminder_interval_minutes=60,
                final_call_minute=1320,
                contest_divs="3,4",
            )
            db.add(user)
            db.commit()

            sent: list[tuple[int, str]] = []

            def fake_deliver(cid, text, dry, reply_markup=None):
                sent.append((cid, text))
                return "ok"

            only_test = lambda s: [s.get(User, TEST_USER_ID)]
            now_18 = datetime(2026, 12, 20, 18, 0, tzinfo=IST)
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.tick._deliver_message", side_effect=fake_deliver),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                s1 = run_tick(db, now_ist=now_18, dry_run_messages=False)
                # Force last_reminded_at = None to simulate an overlapping second tick!
                tlog = db.scalar(
                    select(DailyLog).where(
                        DailyLog.telegram_chat_id == TEST_USER_ID,
                        DailyLog.log_date == date(2026, 12, 20),
                    )
                )
                assert tlog is not None
                tlog.last_reminded_at = None
                db.commit()
                s2 = run_tick(db, now_ist=now_18 + timedelta(minutes=2), dry_run_messages=False)

            assert s1["reminders_due"] == 1
            assert s2["reminders_due"] == 0
            assert len(sent) == 1, f"Duplicate reminder sent: {sent}"

            # 5. Temporary Telegram failure releases claim so next tick retries cleanly
            sent.clear()
            now_19 = datetime(2026, 12, 20, 19, 0, tzinfo=IST)
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.tick._deliver_message", return_value="error"),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                sf = run_tick(db, now_ist=now_19, dry_run_messages=False)
            assert sf["reminders_due"] == 0
            row_r2 = db.scalar(
                select(NotificationSent).where(
                    NotificationSent.telegram_chat_id == TEST_USER_ID,
                    NotificationSent.kind == "reminder_2",
                    NotificationSent.period_key == "2026-12-20",
                )
            )
            assert row_r2 is None, "Claim must be released after transient error"

            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.tick._deliver_message", side_effect=fake_deliver),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                sr = run_tick(db, now_ist=now_19 + timedelta(minutes=1), dry_run_messages=False)
            assert sr["reminders_due"] == 1 and len(sent) == 1

            # 6. 403 Forbidden keeps claim in place and marks user inactive
            now_22 = datetime(2026, 12, 20, 22, 0, tzinfo=IST)
            with (
                patch("app.tick._get_active_users", side_effect=only_test),
                patch("app.tick._deliver_message", return_value="forbidden"),
                patch("app.poller.fetch_recent_submissions", return_value=[]),
                patch("app.tick.cache_needs_sync", return_value=False),
                patch("app.tick.fetch_upcoming_contests", return_value=[]),
            ):
                run_tick(db, now_ist=now_22, dry_run_messages=False)
            db.refresh(user)
            assert user.is_active is False
            row_fc = db.scalar(
                select(NotificationSent).where(
                    NotificationSent.telegram_chat_id == TEST_USER_ID,
                    NotificationSent.kind == "final_call",
                    NotificationSent.period_key == "2026-12-20",
                )
            )
            assert row_fc is not None, "Claim must remain in place after 403 Forbidden"

            # 7. Contest alert duplicate protection (two calls send only once)
            user.is_active = True
            db.commit()
            contest_sent: list[int] = []
            contest = {
                "id": TEST_CONTEST_ID,
                "name": "NoDup Round (Div. 3)",
                "start": datetime(2026, 12, 20, 20, 0, tzinfo=IST),
                "duration_minutes": 120,
                "divs": {"3"},
            }
            with (
                patch("app.contests._get_active_users", side_effect=only_test),
                patch("app.contests.send_message", side_effect=lambda cid, _t: contest_sent.append(cid) or "ok"),
            ):
                run_contest_alerts(db, datetime(2026, 12, 20, 19, 30, tzinfo=IST), contests=[contest])
                run_contest_alerts(db, datetime(2026, 12, 20, 19, 35, tzinfo=IST), contests=[contest])
            assert contest_sent == [TEST_USER_ID], contest_sent

            # 8. 60-day cleanup deletes only rows older than 60 days
            old_ts = datetime.now(timezone.utc) - timedelta(days=61)
            new_ts = datetime.now(timezone.utc) - timedelta(days=5)
            db.add_all(
                [
                    NotificationSent(telegram_chat_id=TEST_USER_ID, kind="old_k", period_key="2026-09-01", created_at=old_ts),
                    NotificationSent(telegram_chat_id=TEST_USER_ID, kind="new_k", period_key="2026-12-15", created_at=new_ts),
                ]
            )
            db.commit()
            removed = cleanup_old_notifications(60)
            assert removed >= 1
            remaining_kinds = set(
                db.scalars(
                    select(NotificationSent.kind).where(
                        NotificationSent.telegram_chat_id == TEST_USER_ID
                    )
                )
            )
            assert "old_k" not in remaining_kinds and "new_k" in remaining_kinds

            print("ALL NO-DUPLICATE CHECKS PASSED")
        finally:
            cleanup_throwaway_data(db, verbose=False)
    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
