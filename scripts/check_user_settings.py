"""Tests for app/user_settings.py validation, persistence, and helpers against Neon."""

from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/check_user_settings.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app.bot as bot
from app.database import SessionLocal, init_db
from app.models import User
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data
from app.user_settings import (
    ALLOWED_DIVS,
    ALLOWED_INTERVALS,
    describe_interval,
    format_minute,
    get_settings,
    parse_interval,
    set_contest_alerts_enabled,
    set_contest_timing,
    set_final_call_enabled,
    set_final_call_minute,
    set_interval,
    set_reminder_start,
    set_reminders_enabled,
    toggle_contest_div,
)

TEST_CHAT_ID = 999999987


def test_formatting_and_parsing_helpers() -> None:
    assert format_minute(0) == "12:00 AM"
    assert format_minute(300) == "5:00 AM"
    assert format_minute(720) == "12:00 PM"
    assert format_minute(1110) == "6:30 PM"
    assert format_minute(1410) == "11:30 PM"

    assert describe_interval(30) == "every 30 min"
    assert describe_interval(60) == "every 1 h"
    assert describe_interval(90) == "every 1 h 30 min"
    assert describe_interval(120) == "every 2 h"
    assert describe_interval(180) == "every 3 h"

    assert parse_interval(90) == 90
    assert parse_interval("90") == 90
    assert parse_interval("1 h 30 min") == 90
    assert parse_interval("every 1h 30m") == 90
    assert parse_interval("2h") == 120
    assert parse_interval("45") is None
    assert parse_interval(True) is None


def _main() -> int:
    init_db()
    test_formatting_and_parsing_helpers()

    with SessionLocal() as db:
        try:
            cleanup_throwaway_data(db, verbose=False)
            user = User(
                telegram_chat_id=TEST_CHAT_ID,
                cf_handle="settings_test_user",
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            # 1. Defaults match legacy behavior
            s = get_settings(user)
            assert s == {
                "reminders_enabled": True,
                "reminder_start_minute": 1080,
                "reminder_interval_minutes": 60,
                "final_call_enabled": True,
                "final_call_minute": 1320,
                "contest_alerts_enabled": True,
                "contest_divs": ["3", "4"],
                "contest_alert_day": True,
                "contest_alert_hour": True,
            }, s

            # 2. Reminder start invalid cases leave DB unchanged
            for bad_start in (270, 1350, 1095, -30, True, "18:00"):
                ok, _ = set_reminder_start(db, user, bad_start)  # type: ignore[arg-type]
                db.refresh(user)
                assert not ok and user.reminder_start_minute == 1080, (bad_start, ok)
                assert user.final_call_minute == 1320

            # Moving reminder start to or past final_call_minute - 30 must error without mutating final_call
            for too_late in (1320, 1350):
                ok, _ = set_reminder_start(db, user, too_late)
                db.refresh(user)
                assert not ok
                assert user.reminder_start_minute == 1080
                assert user.final_call_minute == 1320

            # Lower start to 05:00 (300) and lower final call to 12:00 (720)
            ok, _ = set_reminder_start(db, user, 300)
            assert ok and user.reminder_start_minute == 300
            ok, _ = set_final_call_minute(db, user, 720)
            assert ok and user.final_call_minute == 720

            # Trying to move start later than current final call (750 > 720) fails & keeps final call at 720
            ok, _ = set_reminder_start(db, user, 750)
            db.refresh(user)
            assert not ok and user.reminder_start_minute == 300 and user.final_call_minute == 720

            # 3. Final call validation
            for bad_fc in (690, 1440, 735, True, "22:00"):
                ok, _ = set_final_call_minute(db, user, bad_fc)  # type: ignore[arg-type]
                db.refresh(user)
                assert not ok and user.final_call_minute == 720, (bad_fc, ok)

            ok, _ = set_reminder_start(db, user, 690)  # 11:30
            assert ok
            # Earlier than start + 30 -> rejected
            ok, _ = set_final_call_minute(db, user, 690)
            db.refresh(user)
            assert not ok and user.final_call_minute == 720
            ok, _ = set_final_call_minute(db, user, 660)
            db.refresh(user)
            assert not ok and user.final_call_minute == 720

            # Move final call up to 23:30 (1410), then move start up to 22:00 (1320)
            ok, _ = set_final_call_minute(db, user, 1410)
            assert ok and user.final_call_minute == 1410
            ok, _ = set_reminder_start(db, user, 1320)
            db.refresh(user)
            assert ok and user.reminder_start_minute == 1320 and user.final_call_minute == 1410

            # 4. Reminder interval validation
            for bad_interval in (15, 45, 75, 240, 0, True, "60"):
                ok, _ = set_interval(db, user, bad_interval)  # type: ignore[arg-type]
                db.refresh(user)
                assert not ok and user.reminder_interval_minutes == 60, (bad_interval, ok)

            for good_interval in ALLOWED_INTERVALS:
                ok, _ = set_interval(db, user, good_interval)
                db.refresh(user)
                assert ok and user.reminder_interval_minutes == good_interval

            # 5. Boolean toggles reject non-bools and persist valid booleans
            ok, _ = set_reminders_enabled(db, user, "off")  # type: ignore[arg-type]
            db.refresh(user)
            assert not ok and user.reminders_enabled is True
            ok, _ = set_reminders_enabled(db, user, False)
            db.refresh(user)
            assert ok and user.reminders_enabled is False
            ok, _ = set_reminders_enabled(db, user, True)
            assert ok and user.reminders_enabled is True

            ok, _ = set_final_call_enabled(db, user, 0)  # type: ignore[arg-type]
            assert not ok and user.final_call_enabled is True
            ok, _ = set_final_call_enabled(db, user, False)
            db.refresh(user)
            assert ok and user.final_call_enabled is False

            ok, _ = set_contest_alerts_enabled(db, user, "yes")  # type: ignore[arg-type]
            assert not ok and user.contest_alerts_enabled is True
            ok, _ = set_contest_alerts_enabled(db, user, False)
            db.refresh(user)
            assert ok and user.contest_alerts_enabled is False
            ok, _ = set_contest_alerts_enabled(db, user, True)
            assert ok and user.contest_alerts_enabled is True

            # 6. Division toggling & minimum 1 selected
            ok, _ = toggle_contest_div(db, user, "div5")
            db.refresh(user)
            assert not ok and user.contest_divs == "3,4"

            for tok in ("1", "2", "edu", "other"):
                ok, _ = toggle_contest_div(db, user, tok)
                assert ok
            db.refresh(user)
            assert get_settings(user)["contest_divs"] == ALLOWED_DIVS

            for tok in ("1", "2", "3", "edu", "other"):
                ok, _ = toggle_contest_div(db, user, tok)
                assert ok
            db.refresh(user)
            assert user.contest_divs == "4"

            # Removing the last division must be rejected
            ok, _ = toggle_contest_div(db, user, "4")
            db.refresh(user)
            assert not ok and user.contest_divs == "4"

            # 7. Contest timing requires at least one True
            ok, _ = set_contest_timing(db, user, False, False)
            db.refresh(user)
            assert not ok and user.contest_alert_day is True and user.contest_alert_hour is True

            ok, _ = set_contest_timing(db, user, True, False)
            db.refresh(user)
            assert ok and user.contest_alert_day is True and user.contest_alert_hour is False

            ok, _ = set_contest_timing(db, user, False, True)
            db.refresh(user)
            assert ok and user.contest_alert_day is False and user.contest_alert_hour is True

            # 8. Text-based /settings keeps working and displays new settings read-only
            reply = bot._handle_settings_sync(TEST_CHAT_ID, [])
            assert "Daily target:" in reply
            assert "Reminders:" in reply
            assert "Final call:" in reply
            assert "Contest alerts:" in reply
            assert "10:00 PM" in reply or "11:30 PM" in reply
            upd = bot._handle_settings_sync(TEST_CHAT_ID, ["target", "2"])
            assert "set to 2" in upd.lower()

            print("ALL SETTINGS CHECKS PASSED")
        finally:
            cleanup_throwaway_data(db, verbose=False)

    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
