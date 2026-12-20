"""End-to-end tests for app/ui.py, app/callbacks.py, interactive commands, and security."""

import asyncio
from datetime import date, datetime
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_ui.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

import app.bot as bot
import app.callbacks as callbacks
from app.database import SessionLocal, init_db
import app.main as main_mod
from app.models import ProblemCache, User
from app.timeutils import IST
import app.ui as ui
from app.user_settings import make_buddy_token, verify_buddy_token
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

USER_A = 999999980
USER_B = 999999981
USER_ODD = 999999982
USER_OPENER = 999999984
USER_UNREG = 999999985
TEST_IDS = [USER_A, USER_B, USER_ODD, 999999983, USER_OPENER, USER_UNREG, 999999986]
FAKE_TODAY = date(2026, 12, 15)


def _all_callback_datas(markup: InlineKeyboardMarkup) -> list[str]:
    callbacks_list: list[str] = []
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                callbacks_list.append(btn.callback_data)
    return callbacks_list


def _make_fake_bot(username: str = "GrindSolveTestBot") -> MagicMock:
    bot_client = MagicMock()
    bot_client.get_me = AsyncMock(return_value=SimpleNamespace(username=username))
    bot_client.send_message = AsyncMock(return_value=None)
    return bot_client


def _make_callback_update(
    chat_id: int,
    from_user_id: int,
    data: str,
    *,
    first_name: str = "Alice",
) -> tuple[SimpleNamespace, MagicMock]:
    query = MagicMock()
    query.message = SimpleNamespace(chat_id=chat_id)
    query.from_user = SimpleNamespace(id=from_user_id, first_name=first_name)
    query.data = data
    query.answer = AsyncMock(return_value=None)
    query.edit_message_text = AsyncMock(return_value=None)
    update = SimpleNamespace(callback_query=query)
    return update, query


def _make_cmd_update(chat_id: int, first_name: str = "Alice") -> tuple[SimpleNamespace, MagicMock]:
    msg = MagicMock()
    msg.reply_text = AsyncMock(return_value=None)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=chat_id, first_name=first_name),
        effective_message=msg,
    )
    return update, msg


def _make_sample_problem(contest_id: int = 2050, index: str = "C", name: str = "Prob <A&B>") -> dict:
    return {
        "key": f"{contest_id}{index}",
        "contest_id": contest_id,
        "index": index,
        "name": name,
        "rating": 1400,
        "tags": ["dp", "binary search", "x<y"],
        "solved_count": 5000,
    }


def _check_pure_screens_and_escaping() -> list[str]:
    default_user = User(
        telegram_chat_id=USER_A,
        cf_handle="default_user",
        is_active=True,
    )
    odd_user = User(
        telegram_chat_id=USER_ODD,
        cf_handle="odd<handle>&1",
        min_rating=2400,
        daily_target=10,
        buddy_chat_id=USER_B,
        current_streak=15,
        longest_streak=30,
        is_active=True,
        count_repeats=True,
        count_attempts=True,
        reminders_enabled=False,
        reminder_start_minute=300,
        reminder_interval_minutes=180,
        final_call_enabled=False,
        final_call_minute=1410,
        contest_alerts_enabled=False,
        contest_divs="1,2,3,4,edu,other",
        contest_alert_day=False,
        contest_alert_hour=True,
    )

    sample_prob = _make_sample_problem()
    sample_tags = [
        "dp",
        "math",
        "greedy",
        "graphs",
        "binary search",
        "implementation",
        "trees",
        "constructive algorithms",
        "bitmasks",
        "two pointers",
        "number theory",
        "strings",
        "sortings",
        "very_long_tag_" + "x" * 60,
    ]

    screens = []
    for u in (default_user, odd_user):
        screens.extend(
            [
                ui.build_main_menu(u, solved_today=1, today_status="PENDING", public_url="https://grind.example.com"),
                ui.build_main_menu(u, solved_today=0, today_status="PENDING", public_url="http://not-https"),
                ui.build_settings_home(u),
                ui.build_reminders_screen(u),
                ui.build_daily_goal_screen(u),
                ui.build_contest_alerts_screen(u),
                ui.build_streak_rules_screen(u),
                ui.build_buddy_screen(u),
            ]
        )

    screens.extend(
        [
            ui.build_unregistered_screen(),
            ui.build_welcome_new_screen(),
            ui.build_error_screen(),
            ui.build_action_result("Streak <3> & test"),
            ui.build_buddy_invite_link_screen("https://t.me/GrindSolveTestBot?start=buddy_123_abc"),
            ui.build_buddy_remove_confirm_screen(USER_B),
            ui.build_buddy_request_screen("inviter<1>", USER_A),
            ui.build_recommend_problem_screen(sample_prob, active_tag="dp"),
            ui.build_recommend_problem_screen(sample_prob, active_tag=None),
            ui.build_recommend_tags_screen(sample_tags),
        ]
    )

    # Check HTML escaping on odd handle & problem/tag strings
    odd_menu_text, _ = ui.build_main_menu(
        odd_user, solved_today=2, today_status="COMPLETED", public_url="https://grind.example.com"
    )
    assert "odd&lt;handle&gt;&amp;1" in odd_menu_text
    _, odd_settings_kb = ui.build_settings_home(odd_user, public_url="https://grind.example.com")
    assert any(
        btn.url == "https://grind.example.com/?h=odd%3Chandle%3E%261"
        for row in odd_settings_kb.inline_keyboard
        for btn in row
        if btn.url
    )

    _, no_https_kb = ui.build_settings_home(default_user, public_url="")
    assert not any(btn.url for row in no_https_kb.inline_keyboard for btn in row)

    prob_text, _ = ui.build_recommend_problem_screen(sample_prob, active_tag="x<y")
    assert "Prob &lt;A&amp;B&gt;" in prob_text and "x&lt;y" in prob_text

    _, tags_kb = ui.build_recommend_tags_screen(sample_tags)
    tag_cbs = [cb for cb in _all_callback_datas(tags_kb) if cb.startswith("rec:tag:")]
    assert len(tag_cbs) == 12
    assert not any("very_long_tag_" in cb for cb in tag_cbs)

    all_cbs: list[str] = []
    for html_text, kb in screens:
        assert isinstance(html_text, str) and len(html_text) > 0
        for cb in _all_callback_datas(kb):
            assert len(cb.encode("utf-8")) <= 64, (cb, len(cb.encode("utf-8")))
            if cb not in all_cbs:
                all_cbs.append(cb)
    return all_cbs


async def _run_async_checks(all_cbs: list[str]) -> None:
    callbacks._cached_bot_username = None
    fake_bot = _make_fake_bot("GrindSolveTestBot")

    def ctx() -> SimpleNamespace:
        return SimpleNamespace(bot=fake_bot, args=[])

    # Route EVERY callback emitted by EVERY screen cleanly (mocking external CF / recommend tags).
    sample_prob = _make_sample_problem(contest_id=2055, index="B", name="RouteProb")
    sample_contests = [
        {
            "id": 990101,
            "name": "Test Contest (Div. 3)",
            "start": datetime(2026, 12, 20, 20, 0, tzinfo=IST),
            "duration_minutes": 120,
            "divs": {"3"},
        }
    ]
    with (
        patch("app.callbacks.today_ist", return_value=FAKE_TODAY),
        patch("app.callbacks.send_message", return_value="ok"),
        patch("app.callbacks.known_tags", return_value=["dp", "math", "greedy"]),
        patch("app.callbacks.top_tags", return_value=["dp", "math", "greedy"]),
        patch("app.callbacks.recommend_problem", return_value=sample_prob),
        patch("app.bot.today_ist", return_value=FAKE_TODAY),
        patch("app.bot.poll_user", return_value="no_new_solves"),
        patch("app.bot.fetch_upcoming_contests", return_value=sample_contests),
        patch("app.bot.backfill_streak", return_value={"current_streak": 4, "longest_streak": 7, "days_created": 0}),
        patch("app.bot.SessionLocal", SessionLocal),
    ):
        # Reset USER_A buddy_chat_id cleanly before running the full buddy invite flow test
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None
            ua.buddy_chat_id = None
            db.commit()

        # First verify every callback routes without "Unknown action." on a registered user
        for cb in all_cbs:
            target_chat = USER_OPENER if cb.startswith("bud:ok:") or cb == "bud:no" else USER_ODD
            upd, qry = _make_callback_update(target_chat, target_chat, cb, first_name="BuddyOne")
            await callbacks.handle_callback(upd, ctx())
            assert qry.answer.await_count == 1, (cb, qry.answer.await_args_list)
            for call in qry.answer.await_args_list:
                if call.kwargs.get("text"):
                    assert "Unknown" not in call.kwargs["text"], (cb, call)

        # Restore USER_A buddy_chat_id=None (since bud:ok:<USER_A> in all_cbs tested acceptance)
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None
            ua.buddy_chat_id = None
            db.commit()

        # Verify unknown/stale callback answers politely without crashing
        u_unk, q_unk = _make_callback_update(USER_A, USER_A, "unknown:xyz")
        await callbacks.handle_callback(u_unk, ctx())
        assert "expired" in (q_unk.answer.await_args.kwargs.get("text") or "").lower()

        # Interactive mutations on USER_A
        # 1) Reminders: toggle off/on, +30m start (18:00 -> 18:30), 90m interval, final call toggle & +30m (22:00 -> 22:30)
        for cb in ("rem:tgl", "rem:st:+", "rem:int:90", "fin:tgl", "fin:t:+"):
            upd, qry = _make_callback_update(USER_A, USER_A, cb)
            await callbacks.handle_callback(upd, ctx())
            assert qry.answer.await_count == 1

        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None
            assert ua.reminders_enabled is False
            assert ua.reminder_start_minute == 1110
            assert ua.reminder_interval_minutes == 90
            assert ua.final_call_enabled is False
            assert ua.final_call_minute == 1350

        # Restore defaults via UI steps + invalid boundary checks
        u_step, _ = _make_callback_update(USER_A, USER_A, "rem:st:-")
        await callbacks.handle_callback(u_step, ctx())
        # Lower reminder start down to 05:00 (300) directly via setter test check then press rem:st:- for out-of-range alert
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None
            from app.user_settings import set_final_call_minute, set_reminder_start

            assert set_reminder_start(db, ua, 300)[0]
            assert set_final_call_minute(db, ua, 720)[0]

        u_oob, q_oob = _make_callback_update(USER_A, USER_A, "rem:st:-")
        await callbacks.handle_callback(u_oob, ctx())
        assert q_oob.answer.await_args.kwargs.get("show_alert") is True

        # Move start up to 690 (11:30), final call is 720 (12:00) -> fin:t:- rejected AND rem:st:+ rejected
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None
            from app.user_settings import set_reminder_start

            assert set_reminder_start(db, ua, 690)[0]

        for bad_cb in ("fin:t:-", "rem:st:+"):
            u_bad, q_bad = _make_callback_update(USER_A, USER_A, bad_cb)
            await callbacks.handle_callback(u_bad, ctx())
            assert q_bad.answer.await_args.kwargs.get("show_alert") is True
            with SessionLocal() as db:
                ua = db.get(User, USER_A)
                assert ua is not None and ua.reminder_start_minute == 690 and ua.final_call_minute == 720

        # 2) Daily goal: +, preset 1200, +100 -> 1300, -100 -> 1200; target=1 -> - rejected
        for cb in ("goal:t:+", "goal:mr:1200", "goal:mr:+"):
            u_g, q_g = _make_callback_update(USER_A, USER_A, cb)
            await callbacks.handle_callback(u_g, ctx())
            assert "✅" in q_g.edit_message_text.await_args.kwargs["text"] or "Daily Goal" in q_g.edit_message_text.await_args.kwargs["text"]
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None and ua.daily_target == 2 and ua.min_rating == 1300

        # Invalid goal step: target=1 -> goal:t:- alerts; min_rating=0 -> goal:mr:- alerts
        await callbacks.handle_callback(_make_callback_update(USER_A, USER_A, "goal:t:-")[0], ctx())
        u_gt, q_gt = _make_callback_update(USER_A, USER_A, "goal:t:-")
        await callbacks.handle_callback(u_gt, ctx())
        assert q_gt.answer.await_args.kwargs.get("show_alert") is True
        await callbacks.handle_callback(_make_callback_update(USER_A, USER_A, "goal:mr:0")[0], ctx())
        u_mr, q_mr = _make_callback_update(USER_A, USER_A, "goal:mr:-")
        await callbacks.handle_callback(u_mr, ctx())
        assert q_mr.answer.await_args.kwargs.get("show_alert") is True

        # 3) Contest alerts: toggle off, add div 1, remove div 3 & 4 -> cannot remove last div 1; cannot turn off both timings
        for cb in ("con:tgl", "con:div:1", "con:div:3", "con:div:4"):
            await callbacks.handle_callback(_make_callback_update(USER_A, USER_A, cb)[0], ctx())
        u_last_div, q_last_div = _make_callback_update(USER_A, USER_A, "con:div:1")
        await callbacks.handle_callback(u_last_div, ctx())
        assert q_last_div.answer.await_args.kwargs.get("show_alert") is True
        await callbacks.handle_callback(_make_callback_update(USER_A, USER_A, "con:tm:day")[0], ctx())
        u_last_tm, q_last_tm = _make_callback_update(USER_A, USER_A, "con:tm:hour")
        await callbacks.handle_callback(u_last_tm, ctx())
        assert q_last_tm.answer.await_args.kwargs.get("show_alert") is True
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None
            assert ua.contest_alerts_enabled is False
            assert ua.contest_divs == "1"
            assert ua.contest_alert_day is False and ua.contest_alert_hour is True

        # 4) Streak rules
        for cb in ("rule:rep", "rule:att"):
            await callbacks.handle_callback(_make_callback_update(USER_A, USER_A, cb)[0], ctx())
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None and ua.count_repeats is True and ua.count_attempts is True

        # 5) Main menu actions & Recommend
        for cb in ("m:home", "m:streak", "m:lb", "m:contests", "m:sync", "m:rec", "rec:more", "rec:tag", "rec:tag:dp", "rec:more:dp"):
            upd, qry = _make_callback_update(USER_A, USER_A, cb)
            await callbacks.handle_callback(upd, ctx())
            assert qry.answer.await_count == 1
            assert qry.edit_message_text.await_count == 1

        # 6) Security: unregistered chat & cross-user callback isolation
        u_unreg, q_unreg = _make_callback_update(USER_UNREG, USER_UNREG, "rem:tgl")
        await callbacks.handle_callback(u_unreg, ctx())
        assert q_unreg.answer.await_count == 1
        assert "not set up" in q_unreg.edit_message_text.await_args.kwargs["text"].lower()
        assert "ob:go" in _all_callback_datas(q_unreg.edit_message_text.await_args.kwargs["reply_markup"])

        # User A tapping inside User B's chat must NOT modify User B!
        with SessionLocal() as db:
            ub_before = db.get(User, USER_B)
            assert ub_before is not None
            orig_target = ub_before.daily_target
        u_cross, q_cross = _make_callback_update(USER_B, USER_A, "goal:t:+")
        await callbacks.handle_callback(u_cross, ctx())
        assert q_cross.answer.await_args.kwargs.get("show_alert") is True
        assert q_cross.edit_message_text.await_count == 0
        with SessionLocal() as db:
            ub_after = db.get(User, USER_B)
            assert ub_after is not None and ub_after.daily_target == orig_target

        # 7) Buddy invite flow (get_me cached once, HMAC signature verified, accept/decline/notify/remove)
        fake_bot.get_me.reset_mock()
        callbacks._cached_bot_username = None
        for _ in range(2):
            u_inv, q_inv = _make_callback_update(USER_A, USER_A, "bud:inv")
            await callbacks.handle_callback(u_inv, ctx())
            inv_html = q_inv.edit_message_text.await_args.kwargs["text"]
            assert "https://t.me/GrindSolveTestBot?start=buddy_" in inv_html
        assert fake_bot.get_me.await_count == 1

        payload = make_buddy_token(USER_A)
        assert len(payload) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", payload)
        assert verify_buddy_token(f"buddy_{payload}") == USER_A
        assert verify_buddy_token(f"buddy_{USER_A}_0000000000") is None

        # Self-invite & bad token via /start
        u_self, m_self = _make_cmd_update(USER_A)
        await bot.start_command(u_self, SimpleNamespace(bot=fake_bot, args=[f"buddy_{payload}"]))
        assert "own buddy" in m_self.reply_text.await_args.args[0].lower()

        u_badtok, m_badtok = _make_cmd_update(USER_OPENER)
        await bot.start_command(u_badtok, SimpleNamespace(bot=fake_bot, args=[f"buddy_{USER_A}_badbadbad0"]))
        assert "invalid" in m_badtok.reply_text.await_args.args[0].lower()

        # Valid invite opened by unregistered opener USER_OPENER -> shows Accept/Decline
        u_open, m_open = _make_cmd_update(USER_OPENER, first_name="Bala")
        await bot.start_command(u_open, SimpleNamespace(bot=fake_bot, args=[f"buddy_{payload}"]))
        open_kb = m_open.reply_text.await_args.kwargs["reply_markup"]
        assert _all_callback_datas(open_kb) == [f"bud:ok:{USER_A}", "bud:no"]

        # Decline does not set buddy
        u_dec, q_dec = _make_callback_update(USER_OPENER, USER_OPENER, "bud:no", first_name="Bala")
        await callbacks.handle_callback(u_dec, ctx())
        assert "declined" in q_dec.edit_message_text.await_args.kwargs["text"].lower()
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None and ua.buddy_chat_id is None

        # Accept sets inviter.buddy_chat_id and sends notification via send_message
        with patch("app.callbacks.send_message", return_value="ok") as spy_send:
            u_acc, q_acc = _make_callback_update(USER_OPENER, USER_OPENER, f"bud:ok:{USER_A}", first_name="Bala")
            await callbacks.handle_callback(u_acc, ctx())
            assert "accountability buddy" in q_acc.edit_message_text.await_args.kwargs["text"].lower()
            spy_send.assert_called_once_with(USER_A, "Bala is now your accountability buddy ✅")
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None and ua.buddy_chat_id == USER_OPENER

        # Remove buddy confirm & confirm yes
        u_rm, q_rm = _make_callback_update(USER_A, USER_A, "bud:off")
        await callbacks.handle_callback(u_rm, ctx())
        assert "bud:off:y" in _all_callback_datas(q_rm.edit_message_text.await_args.kwargs["reply_markup"])
        u_rmy, _ = _make_callback_update(USER_A, USER_A, "bud:off:y")
        await callbacks.handle_callback(u_rmy, ctx())
        with SessionLocal() as db:
            ua = db.get(User, USER_A)
            assert ua is not None and ua.buddy_chat_id is None

        # 8) BadRequest resilience: not modified swallowed; too-old falls back to send_message
        u_nm, q_nm = _make_callback_update(USER_A, USER_A, "m:home")
        q_nm.edit_message_text = AsyncMock(side_effect=BadRequest("Message is not modified"))
        fake_bot.send_message.reset_mock()
        await callbacks.handle_callback(u_nm, ctx())
        assert fake_bot.send_message.await_count == 0 and q_nm.answer.await_count == 1

        u_old, q_old = _make_callback_update(USER_A, USER_A, "m:home")
        q_old.edit_message_text = AsyncMock(side_effect=BadRequest("Message can't be edited"))
        await callbacks.handle_callback(u_old, ctx())
        assert fake_bot.send_message.await_count == 1 and q_old.answer.await_count == 1

        # 9) Commands: /menu, /help, /settings (home & text arg), /recommend, /start registered & unregistered
        for cmd_fn, cid, cmd_args, expected in (
            (bot.menu_command, USER_A, [], "Streak"),
            (bot.menu_command, USER_UNREG, [], "not set up"),
            (bot.help_command, USER_UNREG, [], "How GrindSolve Works"),
            (bot.settings_command, USER_A, [], "Settings"),
            (bot.settings_command, USER_A, ["target", "4"], "Daily target set to 4"),
            (bot.recommend_command, USER_A, [], "RouteProb"),
            (bot.start_command, USER_A, [], "Welcome back"),
            (bot.start_command, USER_UNREG, [], "Setup takes under a minute"),
        ):
            cu, cm = _make_cmd_update(cid)
            await cmd_fn(cu, SimpleNamespace(bot=fake_bot, args=cmd_args))
            assert expected in cm.reply_text.await_args_list[0].args[0], (cmd_fn.__name__, cm.reply_text.await_args_list)

        # 10) Error fallback logs, calls answer(), and renders Back button
        with patch("app.callbacks._process_callback_sync", side_effect=RuntimeError("boom")):
            u_err, q_err = _make_callback_update(USER_A, USER_A, "m:home")
            await callbacks.handle_callback(u_err, ctx())
            assert q_err.answer.await_count == 1
            assert "Something went wrong" in q_err.edit_message_text.await_args.kwargs["text"]
            assert "m:home" in _all_callback_datas(q_err.edit_message_text.await_args.kwargs["reply_markup"])

    # 11) Verify main.lifespan passes allowed_updates=["message", "callback_query"] to set_webhook
    fake_app_tg = MagicMock()
    fake_app_tg.initialize = AsyncMock()
    fake_app_tg.start = AsyncMock()
    fake_app_tg.stop = AsyncMock()
    fake_app_tg.shutdown = AsyncMock()
    fake_app_tg.bot = MagicMock()
    fake_app_tg.bot.set_webhook = AsyncMock(return_value=True)
    fake_app_tg.bot.set_my_commands = AsyncMock(return_value=True)
    fake_app_tg.bot.set_chat_menu_button = AsyncMock(return_value=True)
    fake_app_tg.bot.set_my_short_description = AsyncMock(return_value=True)
    fake_app_tg.bot.set_my_description = AsyncMock(return_value=True)

    with (
        patch("app.main.init_db"),
        patch("app.main.build_application", return_value=fake_app_tg),
        patch("app.main.PUBLIC_URL", "https://example.onrender.com"),
        patch("app.main.WEBHOOK_SECRET", "sec123"),
    ):
        async def _check_lifespan() -> None:
            async with main_mod.lifespan(main_mod.app):
                pass

        await _check_lifespan()
        fake_app_tg.bot.set_webhook.assert_awaited_once_with(
            url="https://example.onrender.com/webhook",
            secret_token="sec123",
            allowed_updates=["message", "callback_query"],
        )


def _main() -> int:
    init_db()
    all_cbs = _check_pure_screens_and_escaping()

    created_dummy_cache = False
    try:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=False)

            ua = User(telegram_chat_id=USER_A, cf_handle="ui_user_a", is_active=True, current_streak=3, longest_streak=5)
            ub = User(telegram_chat_id=USER_B, cf_handle="ui_user_b", is_active=True, daily_target=2)
            u_odd = User(
                telegram_chat_id=USER_ODD,
                cf_handle="odd<handle>&1",
                is_active=True,
                contest_divs="1,2,3,4,edu,other",
                reminders_enabled=False,
                buddy_chat_id=USER_B,
            )
            db.add_all([ua, ub, u_odd])
            db.commit()

            # Ensure at least 1 ProblemCache row exists in DB (Neon normally already has >11k rows)
            if db.query(ProblemCache.problem_key).limit(1).first() is None:
                db.add(
                    ProblemCache(
                        problem_key="9999A",
                        name="Dummy",
                        rating=900,
                        tags="dp",
                        contest_id=9999,
                        index="A",
                        solved_count=100,
                    )
                )
                db.commit()
                created_dummy_cache = True

        asyncio.run(_run_async_checks(all_cbs))
        print("ALL UI CHECKS PASSED")
    finally:
        with SessionLocal() as db:
            if created_dummy_cache:
                db.query(ProblemCache).filter(ProblemCache.problem_key == "9999A").delete()
                db.commit()
            cleanup_throwaway_data(db, verbose=False)

    return 0


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
