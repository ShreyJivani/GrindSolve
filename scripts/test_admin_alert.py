"""Test and verify admin self-check alerts, 1-hour cooldown, recovery, and hidden /status.

Usage:
    python scripts/test_admin_alert.py          # sends real test alert if ADMIN_CHAT_ID is set, else mocked
    python scripts/test_admin_alert.py --mock   # runs all alert/cooldown/recovery checks without sending Telegram
"""

import argparse
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete

import app.admin_alerts as alerts
import app.bot as bot
import app.config as app_config
from app.database import SessionLocal, ensure_system_state_table, init_db
from app.models import SystemState
from app.timeutils import IST
from scripts._test_lock import test_lock


def _snapshot_keys(db) -> dict[str, str]:
    rows = db.query(SystemState).all()
    return {r.key: r.value for r in rows}


def _restore_keys(db, original: dict[str, str]) -> None:
    db.execute(delete(SystemState))
    for k, v in original.items():
        db.add(SystemState(key=k, value=v))
    db.commit()


def _run_checks(*, use_mock: bool) -> int:
    init_db()
    ensure_system_state_table()

    real_admin_id = alerts.get_admin_chat_id()
    if not use_mock and real_admin_id is None:
        print("ADMIN_CHAT_ID is not set in .env yet — running checks in mock mode.")
        use_mock = True

    with SessionLocal() as db:
        original_state = _snapshot_keys(db)
        try:
            db.execute(delete(SystemState))
            db.commit()
            alerts.reset_in_memory_alert_state()

            base_now = datetime(2026, 12, 20, 18, 45, tzinfo=IST)

            # 0. Missing/invalid ADMIN_CHAT_ID silently does nothing
            with patch.object(app_config, "ADMIN_CHAT_ID", None):
                assert alerts.send_admin_alert("tick_error", "should not send", db=db, now_ist=base_now) is False

            # 1. Real (or mocked) test alert + duplicate suppression within 1 hour
            if not use_mock:
                print(f"Sending real test alert to ADMIN_CHAT_ID={real_admin_id}...")
                sent_first = alerts.send_admin_alert(
                    "tick_error",
                    "Test alert from scripts/test_admin_alert.py (simulated failing tick).",
                    db=db,
                    now_ist=base_now,
                )
                assert sent_first is True, "Failed delivering real test alert to ADMIN_CHAT_ID"
                print("  First alert delivered! Now simulating a second failure 10 minutes later...")
                sent_second = alerts.send_admin_alert(
                    "tick_error",
                    "Duplicate test failure (must be suppressed by 1-hour cooldown).",
                    db=db,
                    now_ist=base_now + timedelta(minutes=10),
                )
                assert sent_second is False, "Expected 1-hour cooldown to suppress duplicate alert"
                print("  Duplicate suppressed cleanly!")
            else:
                sent_msgs: list[tuple[int, str]] = []

                def fake_send(cid, txt, reply_markup=None, parse_mode=None, track_admin_alert=True):
                    sent_msgs.append((cid, txt))
                    return "ok"

                with (
                    patch.object(app_config, "ADMIN_CHAT_ID", 999999901),
                    patch("app.telegram_send.send_message", side_effect=fake_send),
                ):
                    # 1a. Simulated failing tick sends alert once, suppresses repeat within 1h
                    assert alerts.send_admin_alert("tick_error", "Simulated /tick crash.", db=db, now_ist=base_now) is True
                    assert alerts.send_admin_alert("tick_error", "Second crash.", db=db, now_ist=base_now + timedelta(minutes=20)) is False
                    assert len(sent_msgs) == 1
                    assert "6:45 PM IST" in sent_msgs[0][1]

                    # 1b. After 61 minutes, cooldown expires and alert sends again
                    assert alerts.send_admin_alert("tick_error", "Later crash.", db=db, now_ist=base_now + timedelta(minutes=61)) is True
                    assert len(sent_msgs) == 2

                    # 1c. 3 consecutive CF failures trigger cf_failures alert; recovery sends Back to normal
                    sent_msgs.clear()
                    c1, s1 = alerts.record_cf_failure(db, "rate limit", base_now)
                    c2, s2 = alerts.record_cf_failure(db, "rate limit", base_now)
                    c3, s3 = alerts.record_cf_failure(db, "rate limit", base_now)
                    assert (c1, s1) == (1, False) and (c2, s2) == (2, False) and (c3, s3) == (3, True)
                    assert "3 ticks in a row" in sent_msgs[0][1] and "rate limit" in sent_msgs[0][1]

                    # Recovery resets counter and sends Back to normal
                    assert alerts.record_tick_success(db, base_now + timedelta(minutes=5)) is True
                    assert "back to normal" in sent_msgs[1][1].lower()
                    st_after = alerts.get_system_status(db, base_now + timedelta(minutes=6))
                    assert st_after["consecutive_cf_failures"] == 0
                    assert st_after["minutes_since_last_tick"] == 1

                    # 1d. 403 does NOT trigger tg_failures; 3 non-403 failures DO trigger
                    sent_msgs.clear()
                    alerts.record_tg_send_result("forbidden", now_ist=base_now)
                    alerts.record_tg_send_result("forbidden", now_ist=base_now)
                    alerts.record_tg_send_result("forbidden", now_ist=base_now)
                    assert len(sent_msgs) == 0

                    assert alerts.record_tg_send_result("error", now_ist=base_now) is False
                    assert alerts.record_tg_send_result("error", now_ist=base_now) is False
                    assert alerts.record_tg_send_result("error", now_ist=base_now) is True
                    assert "3 times in a row" in sent_msgs[0][1]
                    assert alerts.record_tg_send_result("ok", now_ist=base_now + timedelta(minutes=1)) is True
                    assert "back to normal" in sent_msgs[1][1].lower()

                    # 1e. In-memory fallback cooldown when DB is unreachable (db_down)
                    sent_msgs.clear()
                    assert alerts.send_admin_alert("db_down", "DB down", db=None, now_ist=base_now, use_db_cooldown=False) is True
                    assert alerts.send_admin_alert("db_down", "DB still down", db=None, now_ist=base_now + timedelta(minutes=5), use_db_cooldown=False) is False
                    assert len(sent_msgs) == 1

                    # 1f. Hidden /status command ignores non-admin silently and answers admin
                    msg_non_admin = MagicMock()
                    msg_non_admin.reply_text = AsyncMock()
                    upd_non_admin = SimpleNamespace(
                        effective_chat=SimpleNamespace(id=111111),
                        effective_message=msg_non_admin,
                    )
                    asyncio.run(bot.status_command(upd_non_admin, SimpleNamespace()))
                    assert msg_non_admin.reply_text.await_count == 0

                    msg_admin = MagicMock()
                    msg_admin.reply_text = AsyncMock()
                    upd_admin = SimpleNamespace(
                        effective_chat=SimpleNamespace(id=999999901),
                        effective_message=msg_admin,
                    )
                    asyncio.run(bot.status_command(upd_admin, SimpleNamespace()))
                    assert msg_admin.reply_text.await_count == 1
                    card = msg_admin.reply_text.await_args.args[0]
                    assert "System Status" in card and "CF failures in a row" in card

            print("ALL ADMIN ALERT CHECKS PASSED")
        finally:
            alerts.reset_in_memory_alert_state()
            _restore_keys(db, original_state)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Test admin self-check alerts.")
    parser.add_argument("--mock", action="store_true", help="Mock Telegram sends instead of messaging ADMIN_CHAT_ID.")
    args = parser.parse_args()
    with test_lock():
        return _run_checks(use_mock=args.mock)


if __name__ == "__main__":
    raise SystemExit(main())
