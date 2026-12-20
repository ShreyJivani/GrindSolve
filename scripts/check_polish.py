"""Tests for Step G3 message polish, milestones, quick-action buttons, startup commands, and bottom keyboard."""

import asyncio
from datetime import date, datetime, timedelta
import html
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import xml.etree.ElementTree as ET

# Ensure the repository root is on sys.path when invoked as `python scripts/check_polish.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from telegram import MenuButtonCommands, ReplyKeyboardRemove
from telegram.ext import CommandHandler, MessageHandler

import app.bot as bot
import app.callbacks as callbacks
from app.database import SessionLocal, init_db
import app.main as main_mod
import app.messages as messages
from app.models import DailyLog, SolvedProblem, User
from app.telegram_send import send_message
from app.tick import run_tick
from app.timeutils import IST
import app.ui as ui
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

CHAT_MAIN = 999999970
CHAT_OTHER = 999999971
CHAT_UNREG = 999999972
CHAT_TICK = 999999973
CHAT_NEW_REG = 999999974
CHAT_BUDDY = 999999975


def _assert_valid_html(fragment: str) -> None:
    """Validate fragment is well-formed XML/HTML subset supported by Telegram and < 4000 chars."""
    assert len(fragment) < 4000, f"Message exceeded 4000 chars: {len(fragment)}"
    ET.fromstring(f"<root>{fragment}</root>")


def _emoji_count(line: str) -> int:
    tracked = ("🔥", "✅", "⏰", "🚨", "💔", "🏆", "👋", "📖", "⚠️", "📋", "📊", "💡", "📅", "⚙️", "📝", "🔄", "🎯")
    return sum(line.count(ch) for ch in tracked)


def _check_pure_builders() -> None:
    # 1. progress_bar edge cases
    assert messages.progress_bar(0, 1) == "▱▱▱▱▱▱▱▱▱▱ 0/1"
    assert messages.progress_bar(1, 3) == "▰▰▰▱▱▱▱▱▱▱ 1/3"
    assert messages.progress_bar(3, 3) == "▰▰▰▰▰▰▰▰▰▰ 3/3"
    assert messages.progress_bar(5, 3) == "▰▰▰▰▰▰▰▰▰▰ 5/3"
    assert messages.progress_bar(0, 0) == "▱▱▱▱▱▱▱▱▱▱ 0/0"
    assert messages.progress_bar(-2, 3) == "▱▱▱▱▱▱▱▱▱▱ 0/3"
    assert messages.progress_bar(-1, -4) == "▱▱▱▱▱▱▱▱▱▱ 0/0"

    # 2. week_strip mixed statuses -> header + exactly 7 symbols
    strip = messages.week_strip(["COMPLETED", "MISSED", None, "COMPLETED", "PENDING", "MISSED", "COMPLETED"])
    hdr, tiles = strip.splitlines()
    assert hdr == "M T W T F S S", hdr
    assert tiles == "✅❌⬜✅⬜❌✅", tiles
    assert sum(tiles.count(c) for c in "✅❌⬜") == 7

    strip_short = messages.week_strip(["COMPLETED", "MISSED"])
    assert len(strip_short.splitlines()[1]) == 7

    # 3. time_left_text exact IST formatting
    assert messages.time_left_text(datetime(2026, 12, 15, 18, 0, tzinfo=IST)) == "6h left today"
    assert messages.time_left_text(datetime(2026, 12, 15, 23, 59, tzinfo=IST)) == "1m left today"
    assert messages.time_left_text(datetime(2026, 12, 15, 0, 1, tzinfo=IST)) == "23h 59m left today"
    assert messages.time_left_text(datetime(2026, 12, 15, 18, 40, tzinfo=IST)) == "5h 20m left today"

    # 4. Escaping & valid HTML & < 4000 chars & <= 2 emoji per non-strip line
    tricky_handle = "a<b>&_c"
    now_sample = datetime(2026, 12, 15, 18, 40, tzinfo=IST)
    day_sample = date(2026, 12, 15)

    built = [
        messages.streak_message(
            tricky_handle, 7, 14, 1, 3, "REMINDING", ["COMPLETED", None, "MISSED"], now_sample
        ),
        messages.reminder_message(tricky_handle, 1, 3, 7, now_sample),
        messages.final_call_message(tricky_handle, 1, 3, 7, now_sample),
        messages.done_message(CHAT_MAIN, day_sample, tricky_handle, 7, 3, 3),
        messages.missed_message(CHAT_MAIN, day_sample, tricky_handle),
        messages.buddy_alert_message(tricky_handle, day_sample),
        messages.milestone_message(7, tricky_handle) or "",
        messages.welcome_message(),
        messages.help_message(),
    ]
    for idx, msg in enumerate(built):
        _assert_valid_html(msg)
        if idx < 7:
            assert tricky_handle not in msg, f"Unescaped handle found in builder {idx}: {msg}"
            assert html.escape(tricky_handle) in msg
        for line in msg.splitlines():
            if all(ch in "✅❌⬜" for ch in line) and len(line) == 7:
                continue
            assert _emoji_count(line) <= 2, f"Too many emojis on line {line!r} in msg {idx}"

    # 5. Deterministic variety for done_message and missed_message
    d_base = messages.done_message(CHAT_MAIN, day_sample, "alice", 5, 1, 1)
    assert d_base == messages.done_message(CHAT_MAIN, day_sample, "alice", 5, 1, 1)
    done_variants = {
        messages.done_message(CHAT_MAIN, day_sample + timedelta(days=offset), "alice", 5, 1, 1)
        for offset in range(30)
    }
    assert len(done_variants) == 4, len(done_variants)

    m_base = messages.missed_message(CHAT_MAIN, day_sample, "alice")
    assert m_base == messages.missed_message(CHAT_MAIN, day_sample, "alice")
    missed_variants = {
        messages.missed_message(CHAT_MAIN, day_sample + timedelta(days=offset), "alice")
        .replace((day_sample + timedelta(days=offset)).isoformat(), "DATE")
        for offset in range(30)
    }
    assert len(missed_variants) == 4, len(missed_variants)

    # 6. MILESTONES exact match
    assert messages.MILESTONES == [7, 14, 30, 50, 100, 200, 365]
    for m in messages.MILESTONES:
        txt = messages.milestone_message(m, "alice")
        assert txt is not None and f"{m}" in txt
    for non_m in (0, 1, 6, 8, 15, 29, 99, 366):
        assert messages.milestone_message(non_m, "alice") is None

    # 7. Persistent keyboard labels exact check + /start & /help label line
    assert ui.PERSISTENT_BUTTON_LABELS == (
        "📋 Menu",
        "📊 Streak",
        "💡 Recommend",
        "🏆 Leaderboard",
        "📅 Contests",
        "⚙️ Settings",
    )
    flat_kb_labels = [btn.text for row in ui.BOTTOM_KEYBOARD.keyboard for btn in row]
    assert flat_kb_labels == list(ui.PERSISTENT_BUTTON_LABELS), flat_kb_labels
    assert len(messages.welcome_message().splitlines()) <= 3
    assert "buddy" not in messages.welcome_message().lower()
    for lbl in ("My streak", "Get a problem", "Leaderboard", "Contests", "Settings"):
        assert lbl in messages.help_message(), lbl


def _check_send_message_and_no_secret_leak(caplog_records: list[logging.LogRecord]) -> None:
    class FakeResp:
        status_code = 400
        def json(self):
            return {"ok": False}

    captured: dict = {}

    def fake_post(url, json=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        return FakeResp()

    markup_dict = ui.build_reminder_reply_markup_dict()
    assert markup_dict["inline_keyboard"][0][0]["callback_data"] == "chk:now"
    assert markup_dict["inline_keyboard"][1][0]["callback_data"] == "rec:more"

    with patch("app.telegram_send.requests.post", side_effect=fake_post):
        res = send_message(CHAT_MAIN, "<b>Hi</b>", reply_markup=markup_dict)

    assert res == "error"
    assert captured["json"]["chat_id"] == CHAT_MAIN
    assert captured["json"]["text"] == "<b>Hi</b>"
    assert captured["json"]["parse_mode"] == "HTML"
    assert captured["json"]["reply_markup"] == markup_dict

    from app.config import settings

    for rec in caplog_records:
        msg = rec.getMessage()
        assert settings.telegram_bot_token not in msg
        assert "api.telegram.org/bot" not in msg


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


async def _run_async_checks() -> None:
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=None)
    ctx = lambda args=None: SimpleNamespace(bot=fake_bot, args=args or [])

    now_day = datetime(2026, 12, 15, 19, 0, tzinfo=IST)
    today = now_day.date()

    # 1. /streak displays progress bar, 7-day strip, longest streak, time left; milestone sent ONLY at completion
    with SessionLocal() as db:
        u = db.get(User, CHAT_MAIN)
        assert u is not None
        u.current_streak = 13
        u.longest_streak = 20
        u.daily_target = 2
        # Add logs over last 7 days ending yesterday
        for offset, st in [(1, "COMPLETED"), (2, "COMPLETED"), (3, "MISSED"), (5, "COMPLETED")]:
            db.add(
                DailyLog(
                    telegram_chat_id=CHAT_MAIN,
                    log_date=today - timedelta(days=offset),
                    status=st,
                    problems_solved_count=2 if st == "COMPLETED" else 0,
                )
            )
        db.commit()

    solve_now_subs = [
        {
            "verdict": "OK",
            "creationTimeSeconds": int(now_day.timestamp()) - 120,
            "problem": {"contestId": 2100, "index": "A", "name": "One", "rating": 900, "tags": ["dp"]},
        },
        {
            "verdict": "OK",
            "creationTimeSeconds": int(now_day.timestamp()) - 60,
            "problem": {"contestId": 2100, "index": "B", "name": "Two", "rating": 1000, "tags": ["math"]},
        },
    ]

    # First /streak completes day -> streak 14 -> sends milestone 14 once
    with (
        patch("app.bot.current_now_ist", return_value=now_day),
        patch("app.poller.today_ist", return_value=today),
        patch("app.codeforces.today_ist", return_value=today),
        patch("app.poller.fetch_recent_submissions", return_value=solve_now_subs),
    ):
        u_s, m_s = _make_cmd_update(CHAT_MAIN)
        await bot.streak_command(u_s, ctx())
        assert m_s.reply_text.await_count == 2
        streak_html = m_s.reply_text.await_args_list[0].args[0]
        ms_html = m_s.reply_text.await_args_list[1].args[0]
        _assert_valid_html(streak_html)
        _assert_valid_html(ms_html)
        assert "2/2" in streak_html
        assert "20" in streak_html
        assert "5h left today" in streak_html
        assert "M T W T F S S" in streak_html
        assert "✅" in streak_html and "⬜" in streak_html
        assert "14-Day Streak Milestone" in ms_html
        # Mon-Sun strip also renders missed days within the same calendar week
        missed_week_strip = ui.mon_to_sun_strip(
            {date(2026, 12, 14): "MISSED", date(2026, 12, 15): "COMPLETED"},
            date(2026, 12, 15),
        )
        assert missed_week_strip == "M T W T F S S\n❌✅⬜⬜⬜⬜⬜", missed_week_strip

        # Second /streak does NOT re-send milestone or bottom keyboard
        u_s2, m_s2 = _make_cmd_update(CHAT_MAIN)
        await bot.streak_command(u_s2, ctx())
        assert m_s2.reply_text.await_count == 1

    # 2. chk:now button: incomplete update, completion + milestone 7 once, 30s rate limit, security, CF error
    callbacks._chk_last_ts.clear()
    one_solve_sub = [
        {
            "verdict": "OK",
            "creationTimeSeconds": int(now_day.timestamp()) - 30,
            "problem": {"contestId": 2101, "index": "A", "name": "Half", "rating": 900, "tags": ["math"]},
        }
    ]
    two_solve_subs = one_solve_sub + [
        {
            "verdict": "OK",
            "creationTimeSeconds": int(now_day.timestamp()) - 10,
            "problem": {"contestId": 2101, "index": "B", "name": "Full", "rating": 900, "tags": ["dp"]},
        }
    ]

    with (
        patch("app.callbacks.current_now_ist", return_value=now_day),
        patch("app.callbacks.today_ist", return_value=today),
        patch("app.poller.today_ist", return_value=today),
        patch("app.codeforces.today_ist", return_value=today),
        patch("app.callbacks.send_message", return_value="ok") as spy_send,
    ):
        # 2a. Progress update (1/2) shows new reminder progress bar
        with patch("app.poller.fetch_recent_submissions", return_value=one_solve_sub):
            uc1, qc1 = _make_cb_update(CHAT_OTHER, CHAT_OTHER, "chk:now")
            await callbacks.handle_callback(uc1, ctx())
            assert qc1.answer.await_count == 1
            edited = qc1.edit_message_text.await_args.kwargs["text"]
            assert "1/2" in edited or "1 problem" in edited
            assert spy_send.call_count == 0

        # 2b. Immediate repeat within 30s -> "Please wait a few seconds" popup without calling poller
        with patch("app.callbacks.poll_user", side_effect=AssertionError("rate limit failed")):
            uc_fast, qc_fast = _make_cb_update(CHAT_OTHER, CHAT_OTHER, "chk:now")
            await callbacks.handle_callback(uc_fast, ctx())
            assert "wait a few seconds" in qc_fast.answer.await_args.kwargs["text"].lower()
            assert qc_fast.answer.await_args.kwargs["show_alert"] is True

        # 2b-err. CF skipped/error on incomplete day -> alert popup saying Codeforces could not be checked
        callbacks._chk_last_ts[CHAT_OTHER] = -1000.0
        with patch("app.poller.fetch_recent_submissions", return_value=None):
            uc_err, qc_err = _make_cb_update(CHAT_OTHER, CHAT_OTHER, "chk:now")
            await callbacks.handle_callback(uc_err, ctx())
            assert "codeforces could not be checked" in qc_err.answer.await_args.kwargs["text"].lower()
            assert qc_err.answer.await_args.kwargs["show_alert"] is True

        # 2c. After cooldown -> completes day & hits streak 7 -> Done + separate milestone 7 message
        callbacks._chk_last_ts[CHAT_OTHER] = -1000.0
        with patch("app.poller.fetch_recent_submissions", return_value=two_solve_subs):
            uc2, qc2 = _make_cb_update(CHAT_OTHER, CHAT_OTHER, "chk:now")
            await callbacks.handle_callback(uc2, ctx())
            done_html = qc2.edit_message_text.await_args.kwargs["text"]
            assert "▰▰▰▰▰▰▰▰▰▰ 2/2" in done_html
            spy_send.assert_called_once()
            assert "7-Day Streak Milestone" in spy_send.call_args.args[1]

        # 2d. Later chk:now after cooldown -> already_done -> no second milestone
        spy_send.reset_mock()
        callbacks._chk_last_ts[CHAT_OTHER] = -1000.0
        with patch("app.poller.fetch_recent_submissions", return_value=two_solve_subs):
            uc3, _ = _make_cb_update(CHAT_OTHER, CHAT_OTHER, "chk:now")
            await callbacks.handle_callback(uc3, ctx())
            assert spy_send.call_count == 0

        # 2f. Cross-user security on chk:now
        with patch("app.callbacks.poll_user", side_effect=AssertionError("must block cross-user")):
            uc_sec, qc_sec = _make_cb_update(CHAT_OTHER, CHAT_MAIN, "chk:now")
            await callbacks.handle_callback(uc_sec, ctx())
            assert qc_sec.answer.await_args.kwargs["show_alert"] is True

    # 3. tick.py sends reminder/final-call with 2 inline buttons AND sends milestone 30 once upon completion
    tick_sent: list[tuple[int, str, dict | None]] = []

    def tick_send_ok(cid, text, reply_markup=None):
        tick_sent.append((cid, text, reply_markup))
        return "ok"

    only_tick_user = lambda s: [s.get(User, CHAT_TICK)]
    tick_time = datetime(2026, 12, 16, 18, 5, tzinfo=IST)
    tick_fc_time = datetime(2026, 12, 16, 22, 5, tzinfo=IST)
    tick_done_subs = [
        {
            "verdict": "OK",
            "creationTimeSeconds": int(datetime(2026, 12, 16, 22, 30, tzinfo=IST).timestamp()),
            "problem": {"contestId": 2102, "index": "A", "name": "Thirty", "rating": 900, "tags": ["dp"]},
        }
    ]
    with (
        patch("app.tick._get_active_users", side_effect=only_tick_user),
        patch("app.tick.cache_needs_sync", return_value=False),
        patch("app.tick.fetch_upcoming_contests", return_value=[]),
        patch("app.tick.send_message", side_effect=tick_send_ok),
    ):
        with patch("app.poller.fetch_recent_submissions", return_value=[]):
            run_tick(SessionLocal(), now_ist=tick_time, dry_run_messages=False)
            assert len(tick_sent) == 1
            assert tick_sent[0][2] == ui.build_reminder_reply_markup_dict()

            tick_sent.clear()
            run_tick(SessionLocal(), now_ist=tick_fc_time, dry_run_messages=False)
            assert len(tick_sent) == 1
            assert tick_sent[0][2] == ui.build_reminder_reply_markup_dict()

        tick_sent.clear()
        with patch("app.poller.fetch_recent_submissions", return_value=tick_done_subs):
            run_tick(
                SessionLocal(),
                now_ist=datetime(2026, 12, 16, 22, 35, tzinfo=IST),
                dry_run_messages=False,
            )
            assert len(tick_sent) == 2
            assert "30" in tick_sent[0][1]
            assert "30-Day Streak Milestone" in tick_sent[1][1]

    # 4. /start new user vs registered user, /menu, /register new user, /help, /keyboard, persistent bottom buttons
    # 4a. Unregistered /start shows short 3-line welcome + "Let's go" ("ob:go") ONLY and NO bottom keyboard
    u_new, m_new = _make_cmd_update(CHAT_UNREG)
    await bot.start_command(u_new, ctx())
    assert m_new.reply_text.await_count == 1
    assert len(m_new.reply_text.await_args.args[0].splitlines()) <= 3
    assert "buddy" not in m_new.reply_text.await_args.args[0].lower()
    start_kb = m_new.reply_text.await_args.kwargs["reply_markup"]
    assert [(b.text, b.callback_data, b.url) for row in start_kb.inline_keyboard for b in row] == [
        ("Let's go", "ob:go", None)
    ]

    # Tapping legacy "start:reg" button aliases cleanly to asking for Codeforces username
    u_sreg, q_sreg = _make_cb_update(CHAT_UNREG, CHAT_UNREG, "start:reg")
    await callbacks.handle_callback(u_sreg, ctx())
    assert "Codeforces username" in q_sreg.edit_message_text.await_args.kwargs["text"]

    # 4b. Registered /start sends menu + separate BOTTOM_KEYBOARD message
    u_reg_s, m_reg_s = _make_cmd_update(CHAT_MAIN)
    await bot.start_command(u_reg_s, ctx())
    assert m_reg_s.reply_text.await_count == 2
    assert m_reg_s.reply_text.await_args_list[1].kwargs["reply_markup"] is ui.BOTTOM_KEYBOARD

    # 4c. /menu (both registered and unregistered) sends inline menu + separate BOTTOM_KEYBOARD message
    for cid in (CHAT_MAIN, CHAT_UNREG):
        u_m, m_m = _make_cmd_update(cid)
        await bot.menu_command(u_m, ctx())
        assert m_m.reply_text.await_count == 2
        assert m_m.reply_text.await_args_list[1].kwargs["reply_markup"] is ui.BOTTOM_KEYBOARD

    # 4d. /register shortcut verifies handle & shows confirmation -> Yes -> 2-button choice -> defaults creates user
    reg_user_data: dict = {}
    reg_ctx = lambda args=None: SimpleNamespace(bot=fake_bot, args=args or [], user_data=reg_user_data)
    with (
        patch("app.bot.fetch_user_info", return_value={"status": "valid", "handle": "brand_new_cf", "rating": 1350}),
        patch("app.onboarding.seed_history", return_value=True),
        patch("app.onboarding.backfill_streak", return_value={"current_streak": 0, "longest_streak": 0, "days_created": 0}),
    ):
        u_r1, m_r1 = _make_cmd_update(CHAT_NEW_REG)
        await bot.register_command(u_r1, reg_ctx(["brand_new_cf"]))
        assert m_r1.reply_text.await_count == 1
        assert "Found: <b>brand_new_cf</b> (rating 1350)" in m_r1.reply_text.await_args.args[0]

        uy, qy = _make_cb_update(CHAT_NEW_REG, CHAT_NEW_REG, "ob:yes")
        await callbacks.handle_callback(uy, reg_ctx())
        assert "How would you like to set things up?" in qy.edit_message_text.await_args.kwargs["text"]

        ud, qd = _make_cb_update(CHAT_NEW_REG, CHAT_NEW_REG, "ob:def")
        await callbacks.handle_callback(ud, reg_ctx())
        assert "You're all set" in qd.edit_message_text.await_args.kwargs["text"]
        assert fake_bot.send_message.await_args_list[-1].kwargs["reply_markup"] is ui.BOTTOM_KEYBOARD

        u_r2, m_r2 = _make_cmd_update(CHAT_NEW_REG)
        await bot.register_command(u_r2, reg_ctx(["brand_new_cf"]))
        assert m_r2.reply_text.await_count == 1
        assert "already registered" in m_r2.reply_text.await_args.args[0].lower()

    with (
        patch("app.bot.fetch_user_info", return_value={"status": "valid", "handle": "renamed_cf", "rating": 1600}),
        patch("app.onboarding.seed_history", return_value=True),
        patch("app.onboarding.backfill_streak", return_value={"current_streak": 0, "longest_streak": 0, "days_created": 0}),
    ):
        u_r3, m_r3 = _make_cmd_update(CHAT_NEW_REG)
        await bot.register_command(u_r3, reg_ctx(["renamed_cf"]))
        assert m_r3.reply_text.await_count == 1
        assert "renamed_cf" in m_r3.reply_text.await_args.args[0]
        await callbacks.handle_callback(_make_cb_update(CHAT_NEW_REG, CHAT_NEW_REG, "ob:yes")[0], reg_ctx())
        await callbacks.handle_callback(_make_cb_update(CHAT_NEW_REG, CHAT_NEW_REG, "ob:def")[0], reg_ctx())
        with SessionLocal() as db:
            switched = db.get(User, CHAT_NEW_REG)
            assert switched is not None and switched.cf_handle == "renamed_cf" and switched.min_rating == 1200

    # 4e. /help, /settings, /contests, /leaderboard do NOT resend BOTTOM_KEYBOARD
    for cmd_fn, cid, cmd_args in (
        (bot.help_command, CHAT_MAIN, []),
        (bot.settings_command, CHAT_MAIN, []),
        (bot.leaderboard_command, CHAT_MAIN, []),
    ):
        cu, cm = _make_cmd_update(cid)
        await cmd_fn(cu, ctx(cmd_args))
        assert cm.reply_text.await_count == 1
        assert cm.reply_text.await_args.kwargs.get("reply_markup") is not ui.BOTTOM_KEYBOARD

    # 4f. /keyboard command
    u_ko, m_ko = _make_cmd_update(CHAT_MAIN)
    await bot.keyboard_command(u_ko, ctx(["off"]))
    assert isinstance(m_ko.reply_text.await_args.kwargs["reply_markup"], ReplyKeyboardRemove)

    u_kon, m_kon = _make_cmd_update(CHAT_MAIN)
    await bot.keyboard_command(u_kon, ctx(["on"]))
    assert m_kon.reply_text.await_args.kwargs["reply_markup"] is ui.BOTTOM_KEYBOARD

    u_khelp, m_khelp = _make_cmd_update(CHAT_MAIN)
    await bot.keyboard_command(u_khelp, ctx([]))
    assert "/keyboard on" in m_khelp.reply_text.await_args.args[0] and "/keyboard off" in m_khelp.reply_text.await_args.args[0]

    # 4g. Persistent keyboard button tap handler routing + unregistered + ignore unrelated text
    sample_prob = {"key": "100A", "contest_id": 100, "index": "A", "name": "TestProb", "rating": 900, "tags": ["dp"], "solved_count": 10}
    sample_contests = [{"id": 990201, "name": "Div 3 Round", "start": datetime(2026, 12, 20, 20, 0, tzinfo=IST), "duration_minutes": 120, "divs": {"3"}}]
    with (
        patch("app.bot.poll_user", return_value="no_new_solves"),
        patch("app.bot.current_now_ist", return_value=now_day),
        patch("app.bot.fetch_upcoming_contests", return_value=sample_contests),
        patch("app.callbacks.recommend_problem", return_value=sample_prob),
    ):
        for label, expected in (
            ("📋 Menu", "Streak"),
            ("📊 Streak", "Streak"),
            ("💡 Recommend", "TestProb"),
            ("🏆 Leaderboard", "Leaderboard"),
            ("📅 Contests", "Div 3 Round"),
            ("⚙️ Settings", "Settings"),
        ):
            ut, mt = _make_cmd_update(CHAT_MAIN, text=label)
            await bot.keyboard_tap_handler(ut, ctx())
            assert mt.reply_text.await_count >= 1, label
            assert expected in mt.reply_text.await_args_list[0].args[0], (label, mt.reply_text.await_args_list)

    ut_unreg, mt_unreg = _make_cmd_update(CHAT_UNREG, text="📊 Streak")
    await bot.keyboard_tap_handler(ut_unreg, ctx())
    assert "not set up" in mt_unreg.reply_text.await_args.args[0].lower()
    unreg_btns = [b.text for row in mt_unreg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert unreg_btns == ["Let's go"]

    ut_noise, mt_noise = _make_cmd_update(CHAT_MAIN, text="hello random chat")
    await bot.keyboard_tap_handler(ut_noise, ctx())
    assert mt_noise.reply_text.await_count == 0

    # Verify build_application registers CommandHandlers BEFORE the persistent MessageHandler
    ptb_app = bot.build_application()
    handlers = ptb_app.handlers[0]
    cmd_indices = [i for i, h in enumerate(handlers) if isinstance(h, CommandHandler)]
    msg_indices = [i for i, h in enumerate(handlers) if isinstance(h, MessageHandler)]
    assert cmd_indices and msg_indices and max(cmd_indices) < min(msg_indices)

    # 5. Startup polish calls run once & tolerate individual failure; "menu" is first in set_my_commands
    fake_startup_app = MagicMock()
    fake_startup_app.initialize = AsyncMock()
    fake_startup_app.start = AsyncMock()
    fake_startup_app.stop = AsyncMock()
    fake_startup_app.shutdown = AsyncMock()
    fake_startup_app.bot = MagicMock()
    fake_startup_app.bot.set_my_commands = AsyncMock(return_value=True)
    fake_startup_app.bot.set_chat_menu_button = AsyncMock(side_effect=RuntimeError("simulated tg error"))
    fake_startup_app.bot.set_my_short_description = AsyncMock(return_value=True)
    fake_startup_app.bot.set_my_description = AsyncMock(return_value=True)
    fake_startup_app.bot.set_webhook = AsyncMock(return_value=True)

    with (
        patch("app.main.init_db"),
        patch("app.main.build_application", return_value=fake_startup_app),
        patch("app.main.PUBLIC_URL", ""),
        patch("app.main.WEBHOOK_SECRET", ""),
    ):
        async with main_mod.lifespan(main_mod.app):
            pass

    assert fake_startup_app.bot.set_my_commands.await_count == 1
    cmd_objs = fake_startup_app.bot.set_my_commands.await_args.args[0]
    assert cmd_objs[0].command == "menu", [c.command for c in cmd_objs]
    assert [c.command for c in cmd_objs] == [
        "menu",
        "streak",
        "recommend",
        "leaderboard",
        "contests",
        "settings",
        "help",
    ]
    assert fake_startup_app.bot.set_chat_menu_button.await_count == 1
    assert isinstance(
        fake_startup_app.bot.set_chat_menu_button.await_args.kwargs["menu_button"],
        MenuButtonCommands,
    )
    assert fake_startup_app.bot.set_my_short_description.await_count == 1
    assert fake_startup_app.bot.set_my_description.await_count == 1


def _main() -> int:
    init_db()
    _check_pure_builders()

    log_records: list[logging.LogRecord] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_records.append(record)

    tg_logger = logging.getLogger("app.telegram_send")
    handler = CaptureHandler()
    tg_logger.addHandler(handler)
    try:
        _check_send_message_and_no_secret_leak(log_records)
    finally:
        tg_logger.removeHandler(handler)

    try:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=False)
            db.add_all(
                [
                    User(telegram_chat_id=CHAT_MAIN, cf_handle="polish_main", is_active=True, current_streak=13, longest_streak=20, daily_target=2),
                    User(telegram_chat_id=CHAT_OTHER, cf_handle="polish_other", is_active=True, current_streak=6, longest_streak=6, daily_target=2),
                    User(telegram_chat_id=CHAT_TICK, cf_handle="polish_tick", is_active=True, current_streak=29, longest_streak=29, daily_target=1),
                ]
            )
            db.commit()

        asyncio.run(_run_async_checks())
        print("ALL POLISH CHECKS PASSED")
    finally:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=False)

    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
