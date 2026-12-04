"""Tests for Telegram notification behavior in app/tick.py against Neon."""

from datetime import date, datetime
from pathlib import Path
import sys
from unittest.mock import patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_messages.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, select

from app.database import SessionLocal, init_db
from app.models import DailyLog, SolvedProblem, User
from app.tick import run_tick
from app.timeutils import IST

TEST_CHAT_ID = 999999997
FAIL_USER_CHAT_ID = 999999996
BUDDY_CHAT_ID = 888888888


def _cleanup(db) -> None:
    db.rollback()
    for cid in (TEST_CHAT_ID, FAIL_USER_CHAT_ID):
        db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == cid))
        db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == cid))
        db.execute(delete(User).where(User.telegram_chat_id == cid))
    db.commit()


def _get_log(db, chat_id: int, day: date) -> DailyLog | None:
    return db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == chat_id,
            DailyLog.log_date == day,
        )
    )


def main() -> int:
    init_db()
    day1 = date(2026, 12, 10)
    day2 = date(2026, 12, 11)

    with SessionLocal() as db:
        try:
            _cleanup(db)

            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="msg_test_user",
                min_rating=800,
                daily_target=1,
                buddy_chat_id=BUDDY_CHAT_ID,
                current_streak=2,
                longest_streak=2,
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            # Scope active users to throwaway test users so real users in Neon are untouched.
            def only_test_users(session):
                return list(
                    session.scalars(
                        select(User)
                        .where(
                            User.telegram_chat_id.in_([TEST_CHAT_ID, FAIL_USER_CHAT_ID]),
                            User.is_active.is_(True),
                        )
                        .order_by(User.telegram_chat_id)
                    )
                )

            sent: list[tuple[int, str]] = []

            with patch("app.tick._get_active_users", side_effect=only_test_users):
                # 1. Failed send at 18:00 does NOT set last_reminded_at
                def send_fail(chat_id, text):
                    sent.append((chat_id, text))
                    return "error"

                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_fail),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 18, 0, tzinfo=IST),
                        dry_run_messages=False,
                    )
                log1 = _get_log(db, TEST_CHAT_ID, day1)
                assert s["reminders_due"] == 0 and len(sent) == 1
                assert log1 is not None and log1.last_reminded_at is None and log1.reminders_sent == 0

                # 2. Reminder succeeds at 18:05 -> sets last_reminded_at, then skips at 18:30
                sent.clear()

                def send_ok(chat_id, text):
                    sent.append((chat_id, text))
                    return "ok"

                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_ok),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 18, 5, tzinfo=IST),
                        dry_run_messages=False,
                    )
                    db.refresh(log1)
                    assert s["reminders_due"] == 1 and len(sent) == 1
                    assert "0 of 1" in sent[0][1] and "2" in sent[0][1]
                    assert log1.last_reminded_at is not None and log1.reminders_sent == 1

                    # Within 60 minutes (18:30) -> no second reminder
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 18, 30, tzinfo=IST),
                        dry_run_messages=False,
                    )
                    assert s["reminders_due"] == 0 and len(sent) == 1

                # 3. FINAL_CALL: failed send doesn't set status, ok send sets status & fires once
                sent.clear()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_fail),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 22, 0, tzinfo=IST),
                        dry_run_messages=False,
                    )
                db.refresh(log1)
                assert s["final_calls_due"] == 0 and log1.status == "REMINDING"

                sent.clear()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_ok),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 22, 5, tzinfo=IST),
                        dry_run_messages=False,
                    )
                    db.refresh(log1)
                    assert s["final_calls_due"] == 1 and log1.status == "FINAL_CALL" and len(sent) == 1

                    # Subsequent tick at 22:30 -> does not fire FINAL_CALL again
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 22, 30, tzinfo=IST),
                        dry_run_messages=False,
                    )
                    assert s["final_calls_due"] == 0 and len(sent) == 1

                # 4. COMPLETED message fires once when poll_user completes today
                sent.clear()
                log1.status = "PENDING"
                db.commit()
                solve_ts = int(datetime(2026, 12, 10, 22, 40, tzinfo=IST).timestamp())
                solve_subs = [
                    {
                        "verdict": "OK",
                        "creationTimeSeconds": solve_ts,
                        "problem": {"contestId": 2001, "index": "A", "name": "DoneToday", "rating": 900, "tags": []},
                    }
                ]
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=solve_subs),
                    patch("app.tick.send_message", side_effect=send_ok),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 22, 45, tzinfo=IST),
                        dry_run_messages=False,
                    )
                    assert s["completed_today"] == 1
                    assert sent == [(TEST_CHAT_ID, "✅ Done for today! Streak: 3 🔥")]

                    # Next tick does not re-send COMPLETED
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 10, 22, 50, tzinfo=IST),
                        dry_run_messages=False,
                    )
                    assert s["users_polled"] == 0 and len(sent) == 1

                # 5. MISSED day messages both user and buddy
                sent.clear()
                log1.status = "PENDING"
                log1.problems_solved_count = 0
                user.current_streak = 3
                db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == TEST_CHAT_ID))
                db.commit()

                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_ok),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 11, 0, 5, tzinfo=IST),
                        dry_run_messages=False,
                    )
                db.refresh(log1)
                db.refresh(user)
                assert s["newly_missed"] == 1 and log1.status == "MISSED" and user.current_streak == 0
                recipients = [cid for cid, _ in sent]
                assert TEST_CHAT_ID in recipients and BUDDY_CHAT_ID in recipients
                buddy_msgs = [txt for cid, txt in sent if cid == BUDDY_CHAT_ID]
                assert "msg_test_user" in buddy_msgs[0]

                # 6. Buddy failure (403) notifies user without deactivating user or buddy
                sent.clear()
                log1.status = "PENDING"
                user.current_streak = 2
                db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == TEST_CHAT_ID, DailyLog.log_date == day2))
                db.commit()

                def send_buddy_forbidden(chat_id, text):
                    sent.append((chat_id, text))
                    return "forbidden" if chat_id == BUDDY_CHAT_ID else "ok"

                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_buddy_forbidden),
                ):
                    run_tick(
                        db,
                        now_ist=datetime(2026, 12, 11, 0, 5, tzinfo=IST),
                        dry_run_messages=False,
                    )
                db.refresh(user)
                assert user.is_active is True
                user_msgs = [txt for cid, txt in sent if cid == TEST_CHAT_ID]
                assert any("buddy couldn't be reached" in txt.lower() and "start" in txt.lower() for txt in user_msgs), user_msgs

                # 7. One user's failure doesn't stop another user in the same tick
                sent.clear()
                fail_user = User(
                    telegram_chat_id=FAIL_USER_CHAT_ID,
                    cf_handle="failing_user",
                    min_rating=800,
                    daily_target=1,
                    is_active=True,
                )
                db.add(fail_user)
                db.commit()

                def send_explode_on_fail_user(chat_id, text):
                    if chat_id == FAIL_USER_CHAT_ID:
                        raise RuntimeError("simulated crash")
                    sent.append((chat_id, text))
                    return "ok"

                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_explode_on_fail_user),
                    patch("app.tick.time_mod.sleep"),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 11, 18, 0, tzinfo=IST),
                        dry_run_messages=False,
                    )
                assert any(cid == TEST_CHAT_ID for cid, _ in sent)
                db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == FAIL_USER_CHAT_ID))
                db.execute(delete(User).where(User.telegram_chat_id == FAIL_USER_CHAT_ID))
                db.commit()

                # 8. User 403 sets is_active=False and later ticks skip them
                sent.clear()
                def send_user_forbidden(chat_id, text):
                    sent.append((chat_id, text))
                    return "forbidden"

                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_user_forbidden),
                ):
                    run_tick(
                        db,
                        now_ist=datetime(2026, 12, 11, 19, 5, tzinfo=IST),
                        dry_run_messages=False,
                    )
                db.refresh(user)
                assert user.is_active is False

                sent.clear()
                with (
                    patch("app.poller.fetch_recent_submissions", return_value=[]),
                    patch("app.tick.send_message", side_effect=send_ok),
                ):
                    s = run_tick(
                        db,
                        now_ist=datetime(2026, 12, 11, 20, 10, tzinfo=IST),
                        dry_run_messages=False,
                    )
                assert s["users_polled"] == 0 and sent == []

            print("ALL MESSAGE CHECKS PASSED")
        finally:
            _cleanup(db)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
