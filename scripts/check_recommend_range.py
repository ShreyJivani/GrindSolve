"""Tests for Step H1 user-adjustable recommendation rating ranges."""

import asyncio
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_recommend_range.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete
from sqlalchemy.orm import Session
from telegram import InlineKeyboardMarkup

import app.bot as bot
from app.cache import recommend_problem
import app.callbacks as callbacks
from app.database import SessionLocal, engine, init_db
from app.models import ProblemCache, SolvedProblem, User
from app.timeutils import IST
import app.ui as ui
from app.user_settings import (
    RECOMMEND_PRESETS,
    describe_recommend_range,
    parse_range_text,
    set_recommend_auto,
    set_recommend_range,
    step_recommend_max,
    step_recommend_min,
)
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

USER_1 = 999999960
USER_2 = 999999961
USER_3 = 999999962
USER_4 = 999999963
USER_5 = 999999964
TEST_IDS = [USER_1, USER_2, USER_3, USER_4, USER_5]


def _all_callback_datas(markup: InlineKeyboardMarkup) -> list[str]:
    return [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data is not None
    ]


def _make_cmd_update(chat_id: int) -> tuple[SimpleNamespace, MagicMock]:
    msg = MagicMock()
    msg.reply_text = AsyncMock(return_value=None)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=chat_id, first_name="Tester"),
        effective_message=msg,
    )
    return update, msg


def _make_cb_update(chat_id: int, from_user_id: int, data: str) -> tuple[SimpleNamespace, MagicMock]:
    query = MagicMock()
    query.message = SimpleNamespace(chat_id=chat_id)
    query.from_user = SimpleNamespace(id=from_user_id, first_name="Tester")
    query.data = data
    query.answer = AsyncMock(return_value=None)
    query.edit_message_text = AsyncMock(return_value=None)
    return SimpleNamespace(callback_query=query), query


def _seed_mock_cache(db: Session, owner_chat_id: int) -> None:
    fixtures = [
        ("9000A", 9000, "A", "Sub800DP", 700, "dp", 100),
        ("9000B", 9000, "B", "Floor800Math", 800, "math", 100),
        ("9000C", 9000, "C", "Solved900DP", 900, "dp", 100),
        ("9000D", 9000, "D", "LowGreedy1000", 1000, "greedy", 100),
        ("9000E", 9000, "E", "CustomDP1200", 1200, "dp", 100),
        ("9000F", 9000, "F", "CustomDPMath1400", 1400, "dp,math", 100),
        ("9000G", 9000, "G", "ExactGraphs1400", 1400, "graphs", 100),
        ("9000H", 9000, "H", "OverDP1500", 1500, "dp", 100),
        ("9000I", 9000, "I", "MidImpl1700", 1700, "implementation", 100),
        ("9000J", 9000, "J", "HighFFT2200", 2200, "fft", 100),
        ("9000K", 9000, "K", "HighTrees3200", 3200, "trees", 100),
        ("9000L", 9000, "L", "CapGeometry3500", 3500, "geometry", 100),
        ("9000M", 9000, "M", "OverCapDP3600", 3600, "dp", 100),
        ("9000N", 9000, "N", "UnratedDP", None, "dp", 9999),
        ("9000O", 9000, "O", "LowNumTheory1000", 1000, "number theory", 100),
        ("9000P", 9000, "P", "HighNumTheory1600", 1600, "number theory", 100),
    ]
    for key, cid, idx, name, rating, tags, solved_count in fixtures:
        db.add(
            ProblemCache(
                problem_key=key,
                contest_id=cid,
                index=idx,
                name=name,
                rating=rating,
                tags=tags,
                solved_count=solved_count,
            )
        )
    db.add(
        SolvedProblem(
            telegram_chat_id=owner_chat_id,
            problem_key="9000C",
            problem_name="Solved900DP",
            rating=900,
            tags="dp",
            solved_at=datetime(2026, 12, 1, 10, 0, tzinfo=IST),
        )
    )
    db.commit()


def _check_parse_and_setters_unit() -> None:
    assert parse_range_text("1200-1500") == (1200, 1500)
    assert parse_range_text("1200 - 1500") == (1200, 1500)
    assert parse_range_text("1200 1500") == (1200, 1500)
    assert parse_range_text("  1400-1400  ") == (1400, 1400)
    assert parse_range_text("800-3500") == (800, 3500)

    for bad_text in (
        "",
        "auto",
        "1200",
        "1500-1200",
        "700-1000",
        "1200-3600",
        "1250-1500",
        "1200-1550",
        "1200-1500-1800",
        "dp 1200-1500",
        "1200-",
        "-1500",
    ):
        assert parse_range_text(bad_text) is None, bad_text

    # Valid setters & invalid rejections leave state untouched
    u = User(telegram_chat_id=USER_1, cf_handle="u1", min_rating=1200, is_active=True)
    assert describe_recommend_range(u) == "Auto"

    ok, _ = set_recommend_range(None, u, 1200, 1500)
    assert ok and u.recommend_min == 1200 and u.recommend_max == 1500
    assert describe_recommend_range(u) == "1200-1500"

    # Equal min and max allowed
    ok, _ = set_recommend_range(None, u, 1400, 1400)
    assert ok and u.recommend_min == 1400 and u.recommend_max == 1400
    assert describe_recommend_range(u) == "1400-1400"

    for bad_min, bad_max in (
        (1250, 1500),
        (1200, 1550),
        (700, 1200),
        (1200, 3600),
        (1600, 1400),
        (True, 1500),
        (1200, False),
    ):
        ok, msg = set_recommend_range(None, u, bad_min, bad_max)  # type: ignore[arg-type]
        assert not ok and msg
        assert u.recommend_min == 1400 and u.recommend_max == 1400

    # Stepping from equal 1400-1400 never crosses
    ok, msg = step_recommend_min(None, u, 100)
    assert not ok and "1400" in msg
    assert u.recommend_min == 1400 and u.recommend_max == 1400

    ok, msg = step_recommend_max(None, u, -100)
    assert not ok and "1400" in msg
    assert u.recommend_min == 1400 and u.recommend_max == 1400

    # Auto reset
    ok, _ = set_recommend_auto(None, u)
    assert ok and u.recommend_min is None and u.recommend_max is None
    assert describe_recommend_range(u) == "Auto"

    # Step from Auto uses (min_rating or 800, min(+200, 3500))
    u.min_rating = 1200
    ok, _ = step_recommend_max(None, u, 100)
    assert ok and u.recommend_min == 1200 and u.recommend_max == 1500

    set_recommend_auto(None, u)
    u.min_rating = 0
    ok, _ = step_recommend_min(None, u, -100)  # 800 -> 700 rejected, stays Auto!
    assert not ok and u.recommend_min is None and u.recommend_max is None
    ok, _ = step_recommend_max(None, u, 100)  # Auto band 800-1000 -> 800-1100
    assert ok and u.recommend_min == 800 and u.recommend_max == 1100

    # Screen callback_data safety & oversized tag dropping (no truncation!)
    sample_prob = {
        "key": "9000E",
        "contest_id": 9000,
        "index": "E",
        "name": "Sample",
        "rating": 1200,
        "tags": ["dp"],
        "solved_count": 100,
    }
    huge_tag = "super_long_tag_" + "z" * 55
    p_text, p_kb = ui.build_recommend_problem_screen(
        sample_prob, active_tag=huge_tag, range_label="1200-1500", one_off_range=(1200, 1500)
    )
    assert "Range: 1200-1500" in p_text
    p_cbs = _all_callback_datas(p_kb)
    assert all(len(cb.encode("utf-8")) <= 64 for cb in p_cbs)
    assert not any("super_long_tag_" in cb for cb in p_cbs)

    _, t_kb = ui.build_recommend_tags_screen(["dp", huge_tag], one_off_range=(1200, 1500))
    t_cbs = _all_callback_datas(t_kb)
    assert "rec:tag:dp:1200-1500" in t_cbs
    assert not any("super_long_tag_" in cb for cb in t_cbs)
    assert all(len(cb.encode("utf-8")) <= 64 for cb in t_cbs)

    _, rr_kb = ui.build_recommend_range_screen(u)
    assert all(len(cb.encode("utf-8")) <= 64 for cb in _all_callback_datas(rr_kb))


async def _check_neon_user_settings_and_ui_callbacks() -> None:
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=None)
    ctx = SimpleNamespace(bot=fake_bot, args=[])

    with SessionLocal() as db:
        u1 = User(telegram_chat_id=USER_1, cf_handle="h1_user_a", min_rating=1200, is_active=True)
        u2 = User(telegram_chat_id=USER_2, cf_handle="h1_user_b", min_rating=1000, is_active=True)
        db.add_all([u1, u2])
        db.commit()

    # Settings home includes Recommendations button leading to rr:v
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None
        sh_text, sh_kb = ui.build_settings_home(u1)
        assert "Auto" in sh_text and "rr:v" in _all_callback_datas(sh_kb)

    # Open rr:v from USER_1 in Auto mode (min_rating=1200 -> 1200-1400 shown on edit rows)
    u_open, q_open = _make_cb_update(USER_1, USER_1, "rr:v")
    await callbacks.handle_callback(u_open, ctx)
    open_html = q_open.edit_message_text.await_args.kwargs["text"]
    open_kb = q_open.edit_message_text.await_args.kwargs["reply_markup"]
    btn_texts = [b.text for row in open_kb.inline_keyboard for b in row]
    assert "Current mode" in open_html and "Auto" in open_html
    assert any("Auto" in t and "✅" in t for t in btn_texts)
    assert "Min: 1200" in btn_texts and "Max: 1400" in btn_texts
    for lo, hi in RECOMMEND_PRESETS:
        assert f"{lo}-{hi}" in btn_texts

    # Tap preset chip rr:p:1400-1600 -> saved & marked ✅
    u_pre, q_pre = _make_cb_update(USER_1, USER_1, "rr:p:1400-1600")
    await callbacks.handle_callback(u_pre, ctx)
    pre_kb = q_pre.edit_message_text.await_args.kwargs["reply_markup"]
    assert any(b.text == "✅ 1400-1600" for row in pre_kb.inline_keyboard for b in row)
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min == 1400 and u1.recommend_max == 1600

    # Step down max twice -> 1400-1400 -> third max:- blocked with alert!
    for _ in range(2):
        await callbacks.handle_callback(_make_cb_update(USER_1, USER_1, "rr:max:-")[0], ctx)
    u_bad_max, q_bad_max = _make_cb_update(USER_1, USER_1, "rr:max:-")
    await callbacks.handle_callback(u_bad_max, ctx)
    assert q_bad_max.answer.await_args.kwargs.get("show_alert") is True
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min == 1400 and u1.recommend_max == 1400

    # Step min:+ when min == max -> blocked with alert!
    u_bad_min, q_bad_min = _make_cb_update(USER_1, USER_1, "rr:min:+")
    await callbacks.handle_callback(u_bad_min, ctx)
    assert q_bad_min.answer.await_args.kwargs.get("show_alert") is True
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min == 1400 and u1.recommend_max == 1400

    # Cross-user security: USER_2 cannot mutate USER_1 via rr:*
    u_sec, q_sec = _make_cb_update(USER_1, USER_2, "rr:p:1800-2000")
    await callbacks.handle_callback(u_sec, ctx)
    assert q_sec.answer.await_args.kwargs.get("show_alert") is True
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min == 1400 and u1.recommend_max == 1400

    # Tap rr:auto -> back to Auto (NULL, NULL)
    await callbacks.handle_callback(_make_cb_update(USER_1, USER_1, "rr:auto")[0], ctx)
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min is None and u1.recommend_max is None

    # /settings recrange typed forms
    assert "1200-1500" in bot._handle_settings_sync(USER_1, ["recrange", "1200", "1500"])
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min == 1200 and u1.recommend_max == 1500

    assert "Auto" in bot._handle_settings_sync(USER_1, ["recrange", "auto"])
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min is None and u1.recommend_max is None

    bad_res = bot._handle_settings_sync(USER_1, ["recrange", "1500", "1200"])
    assert "❌" in bad_res
    with SessionLocal() as db:
        u1 = db.get(User, USER_1)
        assert u1 is not None and u1.recommend_min is None and u1.recommend_max is None

    assert "Recommend range:" in bot._handle_settings_sync(USER_1, [])


async def _check_mocked_cache_and_commands() -> None:
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=None)

    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                db.execute(delete(SolvedProblem).where(SolvedProblem.telegram_chat_id.in_(TEST_IDS)))
                db.execute(delete(User).where(User.telegram_chat_id.in_(TEST_IDS)))
                db.execute(delete(ProblemCache))
                db.commit()

                u3 = User(telegram_chat_id=USER_3, cf_handle="h1_cache_auto", min_rating=1200, is_active=True)
                u4 = User(
                    telegram_chat_id=USER_4,
                    cf_handle="h1_cache_custom",
                    min_rating=1000,
                    recommend_min=1200,
                    recommend_max=1400,
                    is_active=True,
                )
                u5 = User(telegram_chat_id=USER_5, cf_handle="h1_cache_unreg_check", min_rating=800, is_active=True)
                db.add_all([u3, u4, u5])
                db.commit()

                _seed_mock_cache(db, USER_3)

                # 1. Auto mode widens automatically up to 3500 (finds fft at 2200)
                rec_fft = recommend_problem(db, u3, tag="fft")
                assert rec_fft is not None and rec_fft["key"] == "9000J", rec_fft
                for _ in range(15):
                    rec_dp = recommend_problem(db, u3, tag="dp")
                    assert rec_dp is not None and rec_dp["rating"] in (1200, 1400), rec_dp

                # 2. Custom saved range is STRICT and never auto-widened
                assert recommend_problem(db, u4, tag="fft") is None
                assert recommend_problem(db, u4, tag="greedy") is None
                for _ in range(15):
                    rec_c = recommend_problem(db, u4, tag="dp")
                    assert rec_c is not None and rec_c["rating"] in (1200, 1400), rec_c

                # 3. Equal min == max returns exact match only
                for _ in range(10):
                    rec_eq = recommend_problem(db, u4, tag="dp", rating_range=(1400, 1400))
                    assert rec_eq is not None and rec_eq["key"] == "9000F", rec_eq
                assert recommend_problem(db, u4, tag="dp", rating_range=(1300, 1300)) is None

                # 4. Explicit widen: extends upper first, then lower if still empty, clamped 800..3500
                assert recommend_problem(db, u4, tag="number theory", rating_range=(1200, 1400), widen=0) is None
                for _ in range(10):
                    rec_w_up = recommend_problem(db, u4, tag="number theory", rating_range=(1200, 1400), widen=200)
                    assert rec_w_up is not None and rec_w_up["key"] == "9000P" and rec_w_up["rating"] == 1600

                rec_w_down = recommend_problem(db, u4, tag="greedy", rating_range=(1200, 1400), widen=200)
                assert rec_w_down is not None and rec_w_down["key"] == "9000D" and rec_w_down["rating"] == 1000

                # Clamping below 800 (700 dp ignored; 900 dp solved by u3) & above 3500 (3600 dp ignored)
                assert recommend_problem(db, u3, tag="dp", rating_range=(800, 900), widen=200) is None
                rec_clamp_top = recommend_problem(db, u4, tag="trees", rating_range=(3400, 3500), widen=200)
                assert rec_clamp_top is not None and rec_clamp_top["key"] == "9000K"
                assert recommend_problem(db, u4, tag="dp", rating_range=(3400, 3500), widen=200) is None

                @contextmanager
                def use_test_db():
                    yield db

                with (
                    patch("app.bot.SessionLocal", side_effect=use_test_db),
                    patch("app.callbacks.SessionLocal", side_effect=use_test_db),
                ):
                    # 5. Typed /recommend forms (including one-off preservation of saved range)
                    for args in (
                        ["1200-1500"],
                        ["dp", "1200-1500"],
                        ["1200-1500", "dp"],
                        ["1200", "1500"],
                        ["1200", "-", "1500"],
                        ["dp", "1200", "1500"],
                    ):
                        cu, cm = _make_cmd_update(USER_4)
                        await bot.recommend_command(cu, SimpleNamespace(bot=fake_bot, args=args))
                        msg_html = cm.reply_text.await_args.args[0]
                        kb = cm.reply_text.await_args.kwargs["reply_markup"]
                        assert "Range: 1200-1500" in msg_html, (args, msg_html)
                        cbs = _all_callback_datas(kb)
                        assert all(len(cb.encode("utf-8")) <= 64 for cb in cbs)
                        more_cb = cbs[0]
                        assert "1200-1500" in more_cb
                        if "dp" in args:
                            assert more_cb == "rec:more:dp:1200-1500", more_cb
                        else:
                            assert more_cb == "rec:more::1200-1500", more_cb

                    # Saved range of USER_4 (1200-1400) was NOT overwritten by one-off /recommend 1200-1500
                    db.refresh(u4)
                    assert u4.recommend_min == 1200 and u4.recommend_max == 1400

                    # Auto user sees Range: Auto
                    cu_auto, cm_auto = _make_cmd_update(USER_3)
                    await bot.recommend_command(cu_auto, SimpleNamespace(bot=fake_bot, args=[]))
                    assert "Range: Auto" in cm_auto.reply_text.await_args.args[0]

                    # Invalid range typed text returns short usage message
                    for bad_args in (["1500-1200"], ["700-1000"], ["1200-3600"], ["1250-1500"], ["1200"], ["dp", "700-1000"]):
                        cu_bad, cm_bad = _make_cmd_update(USER_4)
                        await bot.recommend_command(cu_bad, SimpleNamespace(bot=fake_bot, args=bad_args))
                        bad_msg = cm_bad.reply_text.await_args.args[0]
                        assert "Usage: /recommend" in bad_msg, (bad_args, bad_msg)

                    # Another one repeats exact tag & one-off range even for an Auto-saved user (USER_3)
                    uq_more, q_more = _make_cb_update(USER_3, USER_3, "rec:more:dp:1400-1500")
                    await callbacks.handle_callback(uq_more, SimpleNamespace(bot=fake_bot, args=[]))
                    more_html = q_more.edit_message_text.await_args.kwargs["text"]
                    more_kb = q_more.edit_message_text.await_args.kwargs["reply_markup"]
                    assert "Range: 1400-1500" in more_html
                    assert "CustomDPMath1400" in more_html or "OverDP1500" in more_html
                    assert _all_callback_datas(more_kb)[0] == "rec:more:dp:1400-1500"
                    db.refresh(u3)
                    assert u3.recommend_min is None and u3.recommend_max is None

                    # No-match custom range shows Widen by 200 button, then Widen finds 9000H (1500) -> Wait greedy finds 9000D (1000)!
                    cu_empty, cm_empty = _make_cmd_update(USER_4)
                    await bot.recommend_command(cu_empty, SimpleNamespace(bot=fake_bot, args=["greedy", "1200-1400"]))
                    empty_html = cm_empty.reply_text.await_args.args[0]
                    empty_kb = cm_empty.reply_text.await_args.kwargs["reply_markup"]
                    assert "No unsolved problems found for greedy in 1200-1400." in empty_html
                    assert _all_callback_datas(empty_kb) == ["rec:widen:greedy:1200-1400", "rr:v", "m:home"]

                    uq_widen, q_widen = _make_cb_update(USER_4, USER_4, "rec:widen:greedy:1200-1400")
                    await callbacks.handle_callback(uq_widen, SimpleNamespace(bot=fake_bot, args=[]))
                    widened_html = q_widen.edit_message_text.await_args.kwargs["text"]
                    assert "LowGreedy1000" in widened_html
                    assert "Range: 1200-1400" in widened_html
        finally:
            outer_tx.rollback()


def _main() -> int:
    init_db()
    _check_parse_and_setters_unit()

    with SessionLocal() as db:
        cleanup_throwaway_data(db, chat_ids=TEST_IDS, verbose=False)

    try:
        asyncio.run(_check_neon_user_settings_and_ui_callbacks())
        asyncio.run(_check_mocked_cache_and_commands())
        print("ALL RANGE CHECKS PASSED")
        return 0
    finally:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, chat_ids=TEST_IDS, verbose=False)


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
