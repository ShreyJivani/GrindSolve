"""End-to-end checks for the tap-first onboarding flow."""

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from telegram import InlineKeyboardMarkup

import app.bot as bot
import app.callbacks as callbacks
import app.codeforces as cf
from app.database import SessionLocal, init_db
import app.messages as messages
from app.models import User
import app.onboarding as ob
import app.ui as ui
from app.user_settings import auto_min_rating_for_cf_rating, format_minute_short
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

CHAT_DEFAULTS = 999999950
CHAT_QUICK = 999999951
CHAT_OWNER = 999999952
CHAT_SHORTCUT = 999999953
CHAT_RETRY = 999999954


def _cb_datas(markup: InlineKeyboardMarkup) -> list[str]:
    return [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data is not None
    ]


def _btn_texts(markup: InlineKeyboardMarkup) -> list[str]:
    return [btn.text for row in markup.inline_keyboard for btn in row]


def _make_cmd_update(chat_id: int, text: str = "") -> tuple[SimpleNamespace, MagicMock]:
    msg = MagicMock()
    msg.text = text
    msg.reply_text = AsyncMock(return_value=None)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=chat_id, first_name="Tester"),
        effective_message=msg,
    )
    return update, msg


def _make_cb_update(chat_id: int, from_id: int, data: str) -> tuple[SimpleNamespace, MagicMock]:
    query = MagicMock()
    query.message = SimpleNamespace(chat_id=chat_id)
    query.from_user = SimpleNamespace(id=from_id, first_name="Tester")
    query.data = data
    query.answer = AsyncMock(return_value=None)
    query.edit_message_text = AsyncMock(return_value=None)
    return SimpleNamespace(callback_query=query), query


def _check_pure_helpers() -> None:
    # Auto min_rating mapping
    assert auto_min_rating_for_cf_rating(None) == 800
    assert auto_min_rating_for_cf_rating(800) == 800
    assert auto_min_rating_for_cf_rating(1199) == 800
    assert auto_min_rating_for_cf_rating(1200) == 1000
    assert auto_min_rating_for_cf_rating(1599) == 1000
    assert auto_min_rating_for_cf_rating(1600) == 1200
    assert auto_min_rating_for_cf_rating(1899) == 1200
    assert auto_min_rating_for_cf_rating(1900) == 1400
    assert auto_min_rating_for_cf_rating(2500) == 1400
    assert auto_min_rating_for_cf_rating(True) == 800

    # Short time formatting
    assert format_minute_short(960) == "4 PM"
    assert format_minute_short(1080) == "6 PM"
    assert format_minute_short(1110) == "6:30 PM"
    assert format_minute_short(1320) == "10 PM"

    # fetch_user_info uses shared _cf_get with 10s timeout
    with patch("app.codeforces._cf_get", return_value=(True, [{"handle": "Tourist", "rating": 3900}])) as m:
        info = cf.fetch_user_info("tourist")
        assert info == {"status": "valid", "handle": "Tourist", "rating": 3900}
        assert m.call_args.kwargs["timeout"] == 10

    with patch("app.codeforces._cf_get", return_value=(True, [{"handle": "newbie_x"}])):
        assert cf.fetch_user_info("newbie_x") == {"status": "valid", "handle": "newbie_x", "rating": None}

    with patch("app.codeforces._cf_get", return_value=(False, "handles: User with handle nope not found")):
        assert cf.fetch_user_info("nope")["status"] == "not_found"

    with patch("app.codeforces._cf_get", side_effect=RuntimeError("boom")):
        assert cf.fetch_user_info("slow")["status"] == "error"

    # Pure screen checks: <= 3 lines on welcome & all_set, NO buddy, all callbacks <= 64 bytes
    w_txt, w_kb = ui.build_welcome_new_screen()
    assert len(w_txt.splitlines()) <= 3
    assert "buddy" not in w_txt.lower()
    assert _btn_texts(w_kb) == ["Let's go"]

    sample_user = User(
        telegram_chat_id=CHAT_DEFAULTS,
        cf_handle="a<b>_c",
        min_rating=1000,
        daily_target=2,
        reminder_start_minute=960,
        final_call_minute=1380,
    )
    a_txt, a_kb = ui.build_onboarding_all_set_screen(sample_user)
    assert len(a_txt.splitlines()) == 3
    assert "buddy" not in a_txt.lower()
    assert "a&lt;b&gt;_c" in a_txt
    assert "2 problems a day" in a_txt and "4:00 PM IST" in a_txt and "11:00 PM IST" in a_txt and "1000+" in a_txt
    assert _btn_texts(a_kb) == ["Get a problem now", "Change setup", "Open menu"]

    screens = [
        w_kb,
        ui.build_unregistered_screen()[1],
        ui.build_onboarding_ask_handle_screen()[1],
        ui.build_onboarding_confirm_screen("alice", 1400)[1],
        ui.build_onboarding_choice_screen()[1],
        ui.build_onboarding_q1_screen()[1],
        ui.build_onboarding_q2_screen()[1],
        ui.build_onboarding_q3_screen()[1],
        a_kb,
    ]
    for kb in screens:
        for cb in _cb_datas(kb):
            assert len(cb.encode("utf-8")) <= 64, cb


async def _run_async_checks() -> None:
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=None)

    def make_ctx(user_data: dict, args: list[str] | None = None) -> SimpleNamespace:
        return SimpleNamespace(bot=fake_bot, args=args or [], user_data=user_data)

    # 1. Defaults path (full new-user tap flow)
    ud_def: dict = {}
    with (
        patch("app.bot.fetch_user_info", return_value={"status": "valid", "handle": "DefUser", "rating": 1300}),
        patch("app.onboarding.seed_history", return_value=True) as mock_seed,
        patch("app.onboarding.backfill_streak", return_value={"current_streak": 3, "longest_streak": 5, "days_created": 2}) as mock_bf,
    ):
        u, m = _make_cmd_update(CHAT_DEFAULTS)
        await bot.start_command(u, make_ctx(ud_def))
        assert _btn_texts(m.reply_text.await_args.kwargs["reply_markup"]) == ["Let's go"]

        ug, qg = _make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:go")
        await callbacks.handle_callback(ug, make_ctx(ud_def))
        assert "Codeforces username" in qg.edit_message_text.await_args.kwargs["text"]
        assert _btn_texts(qg.edit_message_text.await_args.kwargs["reply_markup"]) == ["Cancel"]

        ut, mt = _make_cmd_update(CHAT_DEFAULTS, text="defuser")
        await bot.keyboard_tap_handler(ut, make_ctx(ud_def))
        assert "Found: <b>DefUser</b> (rating 1300). Is this you?" == mt.reply_text.await_args.args[0]
        assert _btn_texts(mt.reply_text.await_args.kwargs["reply_markup"]) == ["Yes, that's me", "No, retype"]

        uy, qy = _make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:yes")
        await callbacks.handle_callback(uy, make_ctx(ud_def))
        assert _btn_texts(qy.edit_message_text.await_args.kwargs["reply_markup"]) == [
            "⚡ Use defaults (recommended)",
            "🛠 Quick setup",
        ]

        ud, qd = _make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:def")
        await callbacks.handle_callback(ud, make_ctx(ud_def))
        assert "You're all set, DefUser!" in qd.edit_message_text.await_args.kwargs["text"]
        assert "1 problem a day" in qd.edit_message_text.await_args.kwargs["text"]
        assert "6:00 PM IST" in qd.edit_message_text.await_args.kwargs["text"]
        assert "10:00 PM IST" in qd.edit_message_text.await_args.kwargs["text"]
        assert "1000+" in qd.edit_message_text.await_args.kwargs["text"]
        assert "buddy" not in qd.edit_message_text.await_args.kwargs["text"].lower()
        assert mock_seed.call_count == 1 and mock_bf.call_count == 1
        assert fake_bot.send_message.await_args.kwargs["reply_markup"] is ui.BOTTOM_KEYBOARD

    with SessionLocal() as db:
        user = db.get(User, CHAT_DEFAULTS)
        assert user is not None
        assert user.cf_handle == "DefUser"
        assert user.daily_target == 1
        assert user.reminder_start_minute == 1080
        assert user.final_call_minute == 1320
        assert user.min_rating == 1000
        assert user.count_repeats is False and user.count_attempts is False and user.contest_divs == "3,4"

    # 2. Already-registered user sending /start sees main menu (NOT onboarding)
    us_reg, ms_reg = _make_cmd_update(CHAT_DEFAULTS)
    await bot.start_command(us_reg, make_ctx(ud_def))
    assert "Welcome back" in ms_reg.reply_text.await_args_list[0].args[0]

    # 3. Stale button press on already-finished onboarding does not crash or modify DB
    u_stale, q_stale = _make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:yes")
    await callbacks.handle_callback(u_stale, make_ctx({}))
    assert "expired" in q_stale.answer.await_args.kwargs["text"].lower()

    # 4. Change setup updates existing user without overwriting unrelated settings (like count_repeats)
    with SessionLocal() as db:
        u = db.get(User, CHAT_DEFAULTS)
        assert u is not None
        u.count_repeats = True
        u.buddy_chat_id = CHAT_OWNER
        u.min_rating = 1600
        db.commit()

    ud_chg: dict = {}
    await callbacks.handle_callback(_make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:change")[0], make_ctx(ud_chg))
    await callbacks.handle_callback(_make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:qs")[0], make_ctx(ud_chg))
    await callbacks.handle_callback(_make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:q1:2")[0], make_ctx(ud_chg))
    await callbacks.handle_callback(_make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:q2:1200")[0], make_ctx(ud_chg))
    await callbacks.handle_callback(_make_cb_update(CHAT_DEFAULTS, CHAT_DEFAULTS, "ob:q3:1380")[0], make_ctx(ud_chg))
    with SessionLocal() as db:
        u = db.get(User, CHAT_DEFAULTS)
        assert u is not None
        assert u.daily_target == 2 and u.reminder_start_minute == 1200 and u.final_call_minute == 1380
        assert u.count_repeats is True and u.buddy_chat_id == CHAT_OWNER and u.min_rating == 1600

    # 5. Quick setup path with Back at EVERY step + unrated -> min_rating 800
    ud_qs: dict = {}
    with (
        patch("app.bot.fetch_user_info", return_value={"status": "valid", "handle": "QuickUser", "rating": None}),
        patch("app.onboarding.seed_history", return_value=True),
        patch("app.onboarding.backfill_streak", return_value={"current_streak": 0, "longest_streak": 0, "days_created": 0}),
    ):
        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:go")[0], make_ctx(ud_qs))
        ut_q, mt_q = _make_cmd_update(CHAT_QUICK, text="QuickUser")
        await bot.keyboard_tap_handler(ut_q, make_ctx(ud_qs))
        assert "(rating unrated)" in mt_q.reply_text.await_args.args[0]

        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:yes")[0], make_ctx(ud_qs))
        # Q1 -> Back -> choice
        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:qs")[0], make_ctx(ud_qs))
        ub1, qb1 = _make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q1:back")
        await callbacks.handle_callback(ub1, make_ctx(ud_qs))
        assert "How would you like to set things up?" in qb1.edit_message_text.await_args.kwargs["text"]

        # Q1 -> Q2 -> Back -> Q1
        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:qs")[0], make_ctx(ud_qs))
        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q1:3")[0], make_ctx(ud_qs))
        ub2, qb2 = _make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q2:back")
        await callbacks.handle_callback(ub2, make_ctx(ud_qs))
        assert "How many problems a day?" in qb2.edit_message_text.await_args.kwargs["text"]

        # Q1 -> Q2 -> Q3 -> Back -> Q2 -> Q3 (finish!)
        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q1:3")[0], make_ctx(ud_qs))
        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q2:960")[0], make_ctx(ud_qs))
        ub3, qb3 = _make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q3:back")
        await callbacks.handle_callback(ub3, make_ctx(ud_qs))
        assert "When should I start reminding you?" in qb3.edit_message_text.await_args.kwargs["text"]

        await callbacks.handle_callback(_make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q2:960")[0], make_ctx(ud_qs))
        uf, qf = _make_cb_update(CHAT_QUICK, CHAT_QUICK, "ob:q3:1260")
        await callbacks.handle_callback(uf, make_ctx(ud_qs))
        assert "You're all set, QuickUser!" in qf.edit_message_text.await_args.kwargs["text"]

    with SessionLocal() as db:
        uq = db.get(User, CHAT_QUICK)
        assert uq is not None and uq.daily_target == 3 and uq.reminder_start_minute == 960 and uq.final_call_minute == 1260
        assert uq.min_rating == 800

    # 6. Wrong handle (max 3 tries), CF unreachable (doesn't burn a try), taken handle (no leak), /cancel
    ud_r: dict = {}
    await callbacks.handle_callback(_make_cb_update(CHAT_RETRY, CHAT_RETRY, "ob:go")[0], make_ctx(ud_r))

    with patch("app.bot.fetch_user_info", return_value={"status": "error", "handle": "x", "rating": None}):
        ue, me = _make_cmd_update(CHAT_RETRY, text="slow_handle")
        await bot.keyboard_tap_handler(ue, make_ctx(ud_r))
        assert "slow right now" in me.reply_text.await_args.args[0].lower()
        assert ud_r.get(ob.OB_TRIES_KEY) == 0

    with patch("app.bot.fetch_user_info", return_value={"status": "valid", "handle": "DefUser", "rating": 1300}):
        utk, mtk = _make_cmd_update(CHAT_RETRY, text="defuser")
        await bot.keyboard_tap_handler(utk, make_ctx(ud_r))
        msg_tk = mtk.reply_text.await_args.args[0]
        assert "already registered" in msg_tk.lower()
        assert str(CHAT_DEFAULTS) not in msg_tk

    with patch("app.bot.fetch_user_info", return_value={"status": "not_found", "handle": "bad", "rating": None}):
        for expected_tries in (1, 2):
            ub, mb = _make_cmd_update(CHAT_RETRY, text=f"bad{expected_tries}")
            await bot.keyboard_tap_handler(ub, make_ctx(ud_r))
            assert ud_r.get(ob.OB_TRIES_KEY) == expected_tries
            assert "left" in mb.reply_text.await_args.args[0].lower()
        ub3, mb3 = _make_cmd_update(CHAT_RETRY, text="bad3")
        await bot.keyboard_tap_handler(ub3, make_ctx(ud_r))
        assert ob.OB_STATE_KEY not in ud_r
        assert "/start" in mb3.reply_text.await_args.args[0]

    # /cancel midway clears state
    ud_c: dict = {}
    await callbacks.handle_callback(_make_cb_update(CHAT_RETRY, CHAT_RETRY, "ob:go")[0], make_ctx(ud_c))
    uc, mc = _make_cmd_update(CHAT_RETRY)
    await bot.cancel_command(uc, make_ctx(ud_c))
    assert ob.OB_STATE_KEY not in ud_c
    assert "canceled" in mc.reply_text.await_args.args[0].lower()

    # Cross-user security check on onboarding button
    u_sec, q_sec = _make_cb_update(CHAT_RETRY, CHAT_OWNER, "ob:go")
    await callbacks.handle_callback(u_sec, make_ctx({}))
    assert q_sec.answer.await_args.kwargs["show_alert"] is True

    # 7. Unregistered commands reply with nudge + "Let's go" button
    for cmd_fn, args in (
        (bot.streak_command, []),
        (bot.settings_command, []),
        (bot.settings_command, ["target", "2"]),
        (bot.recommend_command, []),
        (bot.leaderboard_command, []),
        (bot.contests_command, []),
        (bot.syncstreak_command, []),
    ):
        ucmd, mcmd = _make_cmd_update(CHAT_RETRY)
        await cmd_fn(ucmd, make_ctx({}, args))
        assert "not set up" in mcmd.reply_text.await_args.args[0].lower(), cmd_fn.__name__
        assert _btn_texts(mcmd.reply_text.await_args.kwargs["reply_markup"]) == ["Let's go"], cmd_fn.__name__

    # 8. /register shortcut -> confirm -> choice -> quick setup creates user with rating >= 1900 -> 1400
    ud_sc: dict = {}
    with (
        patch("app.bot.fetch_user_info", return_value={"status": "valid", "handle": "MasterCf", "rating": 2050}),
        patch("app.onboarding.seed_history", return_value=True),
        patch("app.onboarding.backfill_streak", return_value={"current_streak": 0, "longest_streak": 0, "days_created": 0}),
    ):
        ur, mr = _make_cmd_update(CHAT_SHORTCUT)
        await bot.register_command(ur, make_ctx(ud_sc, ["mastercf"]))
        assert "Found: <b>MasterCf</b> (rating 2050). Is this you?" == mr.reply_text.await_args.args[0]
        await callbacks.handle_callback(_make_cb_update(CHAT_SHORTCUT, CHAT_SHORTCUT, "ob:yes")[0], make_ctx(ud_sc))
        await callbacks.handle_callback(_make_cb_update(CHAT_SHORTCUT, CHAT_SHORTCUT, "ob:def")[0], make_ctx(ud_sc))

    with SessionLocal() as db:
        us = db.get(User, CHAT_SHORTCUT)
        assert us is not None and us.cf_handle == "MasterCf" and us.min_rating == 1400


def _main() -> int:
    init_db()
    _check_pure_helpers()
    try:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=False)
        asyncio.run(_run_async_checks())
        print("ALL ONBOARDING CHECKS PASSED")
    finally:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=False)
    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
