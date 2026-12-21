"""Interactive inline-keyboard CallbackQuery router."""

import asyncio
from dataclasses import dataclass
import html
import logging
import threading
import time
from typing import Any

from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from app.cache import known_tags, recommend_problem, top_tags
from app.codeforces import CFRateLimited, CFUnavailable
from app.completion import complete_day_and_notify
from app.config import PUBLIC_URL
from app.database import SessionLocal
from app.messages import (
    completion_milestone_for_user,
    done_message,
    final_call_message,
    reminder_message,
)
from app.models import DailyLog, ProblemCache, User
from app.onboarding import (
    MODE_CREATE,
    MODE_SWITCH,
    MODE_UPDATE,
    OB_ANSWERS_KEY,
    OB_CANDIDATE_KEY,
    OB_MODE_KEY,
    OB_STATE_KEY,
    OB_TRIES_KEY,
    ONBOARDING_DEFAULTS,
    Q1_OPTIONS,
    Q2_OPTIONS,
    Q3_OPTIONS,
    STATE_AWAIT_HANDLE,
    STATE_CHOOSE_MODE,
    STATE_CONFIRM_HANDLE,
    STATE_Q1,
    STATE_Q2,
    STATE_Q3,
    clear_onboarding_state,
    finalize_onboarding_sync,
)
from app.poller import poll_user
from app.telegram_send import send_message
from app.timeutils import now_ist as current_now_ist, today_ist
from app.ui import (
    BOTTOM_KEYBOARD,
    build_action_result,
    build_buddy_invite_link_screen,
    build_buddy_remove_confirm_screen,
    build_buddy_screen,
    build_contest_alerts_screen,
    build_daily_goal_screen,
    build_dashboard_screen,
    build_error_screen,
    build_help_screen,
    build_leaderboard_markup,
    build_main_menu,
    build_onboarding_all_set_screen,
    build_onboarding_ask_handle_screen,
    build_onboarding_choice_screen,
    build_onboarding_q1_screen,
    build_onboarding_q2_screen,
    build_onboarding_q3_screen,
    build_recommend_empty_screen,
    build_recommend_problem_screen,
    build_recommend_range_screen,
    build_recommend_tags_screen,
    build_reminder_markup,
    build_reminders_screen,
    build_settings_home,
    build_streak_card_markup,
    build_streak_rules_screen,
    build_unregistered_screen,
)
from app.user_settings import (
    describe_recommend_range,
    make_buddy_token,
    parse_range_text,
    set_buddy_chat_id,
    set_contest_alerts_enabled,
    set_contest_timing,
    set_count_attempts,
    set_count_repeats,
    set_daily_target,
    set_final_call_enabled,
    set_final_call_minute,
    set_interval,
    set_min_rating,
    set_recommend_auto,
    set_recommend_range,
    set_reminder_start,
    set_reminders_enabled,
    step_recommend_max,
    step_recommend_min,
    toggle_contest_div,
)

logger = logging.getLogger(__name__)

_bot_username_lock = threading.Lock()
_cached_bot_username: str | None = None
_chk_rate_lock = threading.Lock()
_chk_last_ts: dict[int, float] = {}
CHK_NOW_COOLDOWN_SECONDS = 30.0


@dataclass
class CallbackOutcome:
    """Result returned by synchronous callback processing for async Telegram rendering."""

    text: str | None = None
    markup: InlineKeyboardMarkup | None = None
    alert: str | None = None
    show_alert: bool = False
    notify: tuple[int, str] | None = None
    send_bottom_keyboard: bool = False
    handled: bool = True


_STALE_ONBOARDING_ALERT = "That setup step has expired. Send /start or /menu to continue."
_VALID_Q2_VALUES = {m for m, _ in Q2_OPTIONS}
_VALID_Q3_VALUES = {m for m, _ in Q3_OPTIONS}


def _stale_onboarding_outcome() -> CallbackOutcome:
    return CallbackOutcome(alert=_STALE_ONBOARDING_ALERT, show_alert=False)


def _handle_onboarding_callback_sync(
    chat_id: int,
    from_user_id: int,
    data: str,
    user_data: dict[str, Any] | None,
) -> CallbackOutcome:
    """Process ob:* (and legacy start:reg) callbacks safely with stale-state protection."""
    if chat_id != from_user_id:
        return CallbackOutcome(
            alert="This menu only responds to its chat owner.",
            show_alert=True,
        )

    if data in ("ob:go", "start:reg"):
        with SessionLocal() as db:
            user = db.get(User, chat_id)
            if user is not None and user.cf_handle:
                clear_onboarding_state(user_data)
                text, markup = _load_main_menu_for_user(db, user)
                return CallbackOutcome(text=text, markup=markup)
        if isinstance(user_data, dict):
            user_data.pop(OB_CANDIDATE_KEY, None)
            user_data.pop(OB_ANSWERS_KEY, None)
            user_data[OB_MODE_KEY] = MODE_CREATE
            user_data[OB_STATE_KEY] = STATE_AWAIT_HANDLE
            user_data[OB_TRIES_KEY] = 0
        text, markup = build_onboarding_ask_handle_screen()
        return CallbackOutcome(text=text, markup=markup)

    if data == "ob:cancel":
        mode = user_data.get(OB_MODE_KEY) if isinstance(user_data, dict) else None
        clear_onboarding_state(user_data)
        if mode == MODE_UPDATE:
            return CallbackOutcome(
                text="Setup canceled. Your current settings are unchanged.",
                markup=InlineKeyboardMarkup([]),
            )
        return CallbackOutcome(
            text="Setup canceled. Send /start anytime to begin again.",
            markup=InlineKeyboardMarkup([]),
        )

    if data == "ob:change":
        with SessionLocal() as db:
            user = db.get(User, chat_id)
            if user is None or not user.cf_handle:
                text, markup = build_unregistered_screen()
                return CallbackOutcome(text=text, markup=markup)
        if isinstance(user_data, dict):
            user_data.pop(OB_CANDIDATE_KEY, None)
            user_data.pop(OB_ANSWERS_KEY, None)
            user_data[OB_MODE_KEY] = MODE_UPDATE
            user_data[OB_STATE_KEY] = STATE_CHOOSE_MODE
        text, markup = build_onboarding_choice_screen()
        return CallbackOutcome(text=text, markup=markup)

    if not isinstance(user_data, dict):
        return _stale_onboarding_outcome()

    state = user_data.get(OB_STATE_KEY)
    mode = user_data.get(OB_MODE_KEY)
    candidate = user_data.get(OB_CANDIDATE_KEY)
    answers = user_data.get(OB_ANSWERS_KEY)
    if not isinstance(answers, dict):
        answers = {}

    if data == "ob:retype":
        if mode not in (MODE_CREATE, MODE_SWITCH) or state not in (
            STATE_CONFIRM_HANDLE,
            STATE_CHOOSE_MODE,
            STATE_AWAIT_HANDLE,
        ):
            return _stale_onboarding_outcome()
        user_data.pop(OB_CANDIDATE_KEY, None)
        user_data.pop(OB_ANSWERS_KEY, None)
        user_data[OB_STATE_KEY] = STATE_AWAIT_HANDLE
        text, markup = build_onboarding_ask_handle_screen()
        return CallbackOutcome(text=text, markup=markup)

    if data == "ob:yes":
        if state != STATE_CONFIRM_HANDLE or not isinstance(candidate, dict) or not candidate.get("handle"):
            return _stale_onboarding_outcome()
        user_data[OB_STATE_KEY] = STATE_CHOOSE_MODE
        text, markup = build_onboarding_choice_screen()
        return CallbackOutcome(text=text, markup=markup)

    has_valid_target = mode == MODE_UPDATE or (
        mode in (MODE_CREATE, MODE_SWITCH)
        and isinstance(candidate, dict)
        and bool(candidate.get("handle"))
    )

    if data == "ob:def":
        if state != STATE_CHOOSE_MODE or not has_valid_target:
            return _stale_onboarding_outcome()
        status, user_obj, msg, created_new = finalize_onboarding_sync(
            chat_id,
            mode=str(mode),
            candidate=candidate if isinstance(candidate, dict) else None,
            daily_target=ONBOARDING_DEFAULTS["daily_target"],
            reminder_start_minute=ONBOARDING_DEFAULTS["reminder_start_minute"],
            final_call_minute=ONBOARDING_DEFAULTS["final_call_minute"],
        )
        if status == "ok" and user_obj is not None:
            clear_onboarding_state(user_data)
            text, markup = build_onboarding_all_set_screen(user_obj)
            return CallbackOutcome(
                text=text,
                markup=markup,
                send_bottom_keyboard=created_new,
            )
        if status == "taken":
            user_data.pop(OB_CANDIDATE_KEY, None)
            user_data[OB_STATE_KEY] = STATE_AWAIT_HANDLE
            text, markup = build_onboarding_ask_handle_screen(msg)
            return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
        if status == "cf_error":
            choice_text, choice_markup = build_onboarding_choice_screen()
            return CallbackOutcome(
                text=f"⚠️ {html.escape(msg)}\n\n{choice_text}",
                markup=choice_markup,
                alert=msg,
                show_alert=True,
            )
        return CallbackOutcome(alert=msg, show_alert=True)

    if data == "ob:qs":
        if state != STATE_CHOOSE_MODE or not has_valid_target:
            return _stale_onboarding_outcome()
        user_data[OB_STATE_KEY] = STATE_Q1
        user_data[OB_ANSWERS_KEY] = {}
        text, markup = build_onboarding_q1_screen()
        return CallbackOutcome(text=text, markup=markup)

    if data == "ob:q1:back":
        if state != STATE_Q1 or not has_valid_target:
            return _stale_onboarding_outcome()
        user_data[OB_STATE_KEY] = STATE_CHOOSE_MODE
        text, markup = build_onboarding_choice_screen()
        return CallbackOutcome(text=text, markup=markup)

    if data.startswith("ob:q1:"):
        if state != STATE_Q1 or not has_valid_target:
            return _stale_onboarding_outcome()
        try:
            target = int(data[len("ob:q1:") :])
        except ValueError:
            return _stale_onboarding_outcome()
        if target not in Q1_OPTIONS:
            return _stale_onboarding_outcome()
        answers["daily_target"] = target
        user_data[OB_ANSWERS_KEY] = answers
        user_data[OB_STATE_KEY] = STATE_Q2
        text, markup = build_onboarding_q2_screen(selected=answers.get("reminder_start_minute"))
        return CallbackOutcome(text=text, markup=markup)

    if data == "ob:q2:back":
        if state != STATE_Q2 or not has_valid_target:
            return _stale_onboarding_outcome()
        user_data[OB_STATE_KEY] = STATE_Q1
        text, markup = build_onboarding_q1_screen(selected=answers.get("daily_target"))
        return CallbackOutcome(text=text, markup=markup)

    if data.startswith("ob:q2:"):
        if state != STATE_Q2 or not has_valid_target:
            return _stale_onboarding_outcome()
        try:
            start_min = int(data[len("ob:q2:") :])
        except ValueError:
            return _stale_onboarding_outcome()
        if start_min not in _VALID_Q2_VALUES:
            return _stale_onboarding_outcome()
        answers["reminder_start_minute"] = start_min
        user_data[OB_ANSWERS_KEY] = answers
        user_data[OB_STATE_KEY] = STATE_Q3
        text, markup = build_onboarding_q3_screen(selected=answers.get("final_call_minute"))
        return CallbackOutcome(text=text, markup=markup)

    if data == "ob:q3:back":
        if state != STATE_Q3 or not has_valid_target:
            return _stale_onboarding_outcome()
        user_data[OB_STATE_KEY] = STATE_Q2
        text, markup = build_onboarding_q2_screen(selected=answers.get("reminder_start_minute"))
        return CallbackOutcome(text=text, markup=markup)

    if data.startswith("ob:q3:"):
        if state != STATE_Q3 or not has_valid_target:
            return _stale_onboarding_outcome()
        try:
            final_min = int(data[len("ob:q3:") :])
        except ValueError:
            return _stale_onboarding_outcome()
        if final_min not in _VALID_Q3_VALUES:
            return _stale_onboarding_outcome()
        daily_target = answers.get("daily_target")
        start_min = answers.get("reminder_start_minute")
        if daily_target not in Q1_OPTIONS or start_min not in _VALID_Q2_VALUES:
            return _stale_onboarding_outcome()
        answers["final_call_minute"] = final_min
        user_data[OB_ANSWERS_KEY] = answers

        status, user_obj, msg, created_new = finalize_onboarding_sync(
            chat_id,
            mode=str(mode),
            candidate=candidate if isinstance(candidate, dict) else None,
            daily_target=int(daily_target),
            reminder_start_minute=int(start_min),
            final_call_minute=final_min,
        )
        if status == "ok" and user_obj is not None:
            clear_onboarding_state(user_data)
            text, markup = build_onboarding_all_set_screen(user_obj)
            return CallbackOutcome(
                text=text,
                markup=markup,
                send_bottom_keyboard=created_new,
            )
        if status == "taken":
            user_data.pop(OB_CANDIDATE_KEY, None)
            user_data[OB_STATE_KEY] = STATE_AWAIT_HANDLE
            text, markup = build_onboarding_ask_handle_screen(msg)
            return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
        if status == "cf_error":
            q3_text, q3_markup = build_onboarding_q3_screen(selected=final_min)
            return CallbackOutcome(
                text=f"⚠️ {html.escape(msg)}\n\n{q3_text}",
                markup=q3_markup,
                alert=msg,
                show_alert=True,
            )
        return CallbackOutcome(alert=msg, show_alert=True)

    return _stale_onboarding_outcome()


def _load_main_menu_for_user(db: Any, user: User) -> tuple[str, InlineKeyboardMarkup]:
    today_log = db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == user.telegram_chat_id,
            DailyLog.log_date == today_ist(),
        )
    )
    solved_today = today_log.problems_solved_count if today_log is not None else 0
    today_status = today_log.status if today_log is not None else "PENDING"
    return build_main_menu(
        user,
        solved_today=solved_today,
        today_status=today_status,
        public_url=PUBLIC_URL,
    )


def _parse_rec_tag_and_range(rest: str) -> tuple[str | None, tuple[int, int] | None]:
    """Decode '<tag>:<min>-<max>', '<tag>', '::<min>-<max>', or '<min>-<max>' payload."""
    if not rest:
        return None, None
    if ":" in rest:
        tag_part, range_part = rest.rsplit(":", 1)
        parsed_range = parse_range_text(range_part)
        if parsed_range is not None:
            return (tag_part.strip() or None), parsed_range
        if not tag_part.strip():
            return None, None
    parsed_only = parse_range_text(rest)
    if parsed_only is not None:
        return None, parsed_only
    return (rest.strip() or None), None


def _recommend_screen_for_user(
    db: Any,
    user: User,
    tag: str | None,
    rating_range: tuple[int, int] | None = None,
    widen: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    has_cache = db.scalar(select(ProblemCache.problem_key).limit(1)) is not None
    if not has_cache:
        return build_action_result(
            "⏳ The problem list is still being prepared. Please try again in about 10 minutes."
        )

    cleaned_tag = tag.strip() if tag and tag.strip() else None
    canonical_tag = cleaned_tag
    if cleaned_tag is not None:
        all_tags = known_tags(db)
        matched = next((t for t in all_tags if t.lower() == cleaned_tag.lower()), None)
        if matched is None:
            return build_action_result(
                f"❌ '{cleaned_tag}' isn't a known tag.",
                extra_rows=[[InlineKeyboardButton("🏷 Pick a tag", callback_data="rec:tag")]],
            )
        canonical_tag = matched

    if rating_range is not None:
        range_label = f"{int(rating_range[0])}-{int(rating_range[1])}"
        effective_range: tuple[int, int] | None = (int(rating_range[0]), int(rating_range[1]))
        one_off_range: tuple[int, int] | None = effective_range
    elif user.recommend_min is not None and user.recommend_max is not None:
        effective_range = (int(user.recommend_min), int(user.recommend_max))
        range_label = describe_recommend_range(user)
        one_off_range = None
    else:
        effective_range = None
        range_label = "Auto"
        one_off_range = None

    problem = recommend_problem(
        db,
        user,
        tag=canonical_tag,
        rating_range=rating_range,
        widen=widen,
    )
    if problem is None:
        return build_recommend_empty_screen(
            active_tag=canonical_tag,
            range_label=range_label,
            widen_range=effective_range,
            already_widened=(widen > 0),
        )

    widened_from = range_label if (widen > 0 and effective_range is not None) else None
    return build_recommend_problem_screen(
        problem,
        active_tag=canonical_tag,
        range_label=range_label,
        one_off_range=one_off_range,
        widened_from=widened_from,
    )


def _handle_buddy_response(
    db: Any,
    opener_chat_id: int,
    opener_first_name: str,
    data: str,
) -> CallbackOutcome:
    if data == "bud:no":
        return CallbackOutcome(
            text="❌ Buddy invite declined.",
            markup=InlineKeyboardMarkup([]),
        )

    if data.startswith("bud:ok:"):
        raw_id = data[len("bud:ok:") :]
        try:
            inviter_chat_id = int(raw_id)
        except ValueError:
            return CallbackOutcome(alert="Invalid invite request.", show_alert=True, handled=False)

        if inviter_chat_id == opener_chat_id:
            return CallbackOutcome(
                alert="You cannot be your own accountability buddy.",
                show_alert=True,
            )

        inviter = db.get(User, inviter_chat_id)
        if inviter is None or not inviter.is_active or not inviter.cf_handle:
            return CallbackOutcome(
                text="⚠️ This buddy invite is no longer valid.",
                markup=InlineKeyboardMarkup([]),
            )

        ok, msg = set_buddy_chat_id(db, inviter, opener_chat_id)
        if not ok:
            return CallbackOutcome(alert=msg, show_alert=True)

        inviter_safe = html.escape(inviter.cf_handle)
        clean_name = html.escape(opener_first_name.strip() or "Your friend")
        return CallbackOutcome(
            text=(
                f"✅ You are now <b>{inviter_safe}</b>'s accountability buddy!\n"
                "You'll receive a message if they miss a daily Codeforces goal."
            ),
            markup=InlineKeyboardMarkup([]),
            notify=(inviter_chat_id, f"{clean_name} is now your accountability buddy ✅"),
        )

    return CallbackOutcome(
        alert="That button has expired. Tap /menu or Home to continue.",
        show_alert=False,
        handled=False,
    )


def _process_callback_sync(
    chat_id: int,
    from_user_id: int,
    opener_first_name: str,
    data: str,
) -> CallbackOutcome:
    """Validate callback ownership, apply mutations via user_settings, and build next screen."""
    if chat_id != from_user_id:
        return CallbackOutcome(
            alert="This menu only responds to its chat owner.",
            show_alert=True,
        )

    if not data:
        return CallbackOutcome(
        alert="That button has expired. Tap /menu or Home to continue.",
        show_alert=False,
        handled=False,
    )

    if data == "bud:no" or data.startswith("bud:ok:"):
        with SessionLocal() as db:
            return _handle_buddy_response(db, chat_id, opener_first_name, data)

    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            text, markup = build_unregistered_screen()
            return CallbackOutcome(text=text, markup=markup)

        # --- Navigation & Home / Menu actions ---
        if data == "m:home":
            text, markup = _load_main_menu_for_user(db, user)
            return CallbackOutcome(text=text, markup=markup)

        if data == "m:help":
            text, markup = build_help_screen()
            return CallbackOutcome(text=text, markup=markup)

        if data == "s:home":
            text, markup = build_settings_home(user, public_url=PUBLIC_URL)
            return CallbackOutcome(text=text, markup=markup)

        if data == "s:dash":
            text, markup = build_dashboard_screen(user, public_url=PUBLIC_URL)
            return CallbackOutcome(text=text, markup=markup)

        if data in ("rem:noop", "goal:noop", "rr:noop"):
            return CallbackOutcome()

        if data == "chk:now":
            now_mono = time.monotonic()
            with _chk_rate_lock:
                last_check = _chk_last_ts.get(chat_id)
                if last_check is not None and (now_mono - last_check) < CHK_NOW_COOLDOWN_SECONDS:
                    return CallbackOutcome(
                        alert="Please wait a few seconds before checking again.",
                        show_alert=True,
                    )
                _chk_last_ts[chat_id] = now_mono

            try:
                poll_result = poll_user(db, user)
            except CFUnavailable:
                return CallbackOutcome(
                    alert="Codeforces is not reachable right now, I'll check automatically when it is",
                    show_alert=True,
                )
            if poll_result in ("skipped", "error"):
                return CallbackOutcome(
                    alert="Codeforces is not reachable right now, I'll check automatically when it is",
                    show_alert=True,
                )

            db.refresh(user)
            now_ist = current_now_ist()
            today = now_ist.date()
            today_log = db.scalar(
                select(DailyLog).where(
                    DailyLog.telegram_chat_id == chat_id,
                    DailyLog.log_date == today,
                )
            )
            solved_today = today_log.problems_solved_count if today_log is not None else 0
            goal = user.daily_target if user.daily_target > 0 else 1

            if poll_result == "completed" or (today_log is not None and today_log.status == "COMPLETED"):
                claimed_here = False
                if poll_result == "completed" and today_log is not None:
                    notify_res = complete_day_and_notify(
                        db,
                        user,
                        today_log,
                        deliver=lambda _cid, _txt: "ok",
                        send_milestone=False,
                    )
                    claimed_here = notify_res == "ok"
                done_text = done_message(
                    chat_id,
                    today,
                    user.cf_handle or "coder",
                    user.current_streak,
                    solved_today=solved_today,
                    daily_target=goal,
                )
                _, markup = build_action_result(done_text, back_callback="m:home", back_label="⬅ Menu", is_html=True)
                ms = (
                    completion_milestone_for_user(user.current_streak, user.cf_handle)
                    if claimed_here
                    else None
                )
                return CallbackOutcome(
                    text=done_text,
                    markup=markup,
                    notify=(chat_id, ms) if ms is not None else None,
                )

            now_minutes = now_ist.hour * 60 + now_ist.minute
            if user.final_call_enabled and now_minutes >= int(user.final_call_minute):
                msg_text = final_call_message(
                    user.cf_handle or "coder",
                    solved_today,
                    goal,
                    user.current_streak,
                    now_ist,
                )
            else:
                msg_text = reminder_message(
                    user.cf_handle or "coder",
                    solved_today,
                    goal,
                    user.current_streak,
                    now_ist,
                )
            return CallbackOutcome(text=msg_text, markup=build_reminder_markup())

        if data in ("m:streak", "m:lb", "m:contests", "m:sync"):
            # Lazy import keeps app.bot <-> app.callbacks acyclic and reuses command logic/mocks.
            import app.bot as bot

            ms: str | None = None
            if data == "m:streak":
                rendered, ms = bot._handle_streak_with_milestone_sync(chat_id)
                return CallbackOutcome(
                    text=rendered,
                    markup=build_streak_card_markup(),
                    notify=(chat_id, ms) if ms is not None else None,
                )
            if data == "m:lb":
                rendered = bot._handle_leaderboard_sync(chat_id)
                return CallbackOutcome(text=rendered, markup=build_leaderboard_markup())
            if data == "m:contests":
                rendered, markup = bot._handle_contests_screen_sync(chat_id, show_all=False)
                return CallbackOutcome(text=rendered, markup=markup)
            rendered = bot._handle_syncstreak_sync(chat_id)
            text, markup = build_action_result(
                rendered,
                back_callback="m:home",
                back_label="⬅️ Back",
                is_html=True,
            )
            return CallbackOutcome(text=text, markup=markup)

        # --- Recommend ---
        if data in ("m:rec", "rec:more"):
            text, markup = _recommend_screen_for_user(db, user, tag=None)
            return CallbackOutcome(text=text, markup=markup)

        if data.startswith("rec:more:"):
            tag, parsed_range = _parse_rec_tag_and_range(data[len("rec:more:") :])
            text, markup = _recommend_screen_for_user(
                db, user, tag=tag, rating_range=parsed_range
            )
            return CallbackOutcome(text=text, markup=markup)

        if data == "rec:widen" or data.startswith("rec:widen:"):
            rest = data[len("rec:widen:") :] if data.startswith("rec:widen:") else ""
            tag, widen_range = _parse_rec_tag_and_range(rest)
            saved_matches = (
                widen_range is not None
                and user.recommend_min is not None
                and user.recommend_max is not None
                and (int(user.recommend_min), int(user.recommend_max)) == widen_range
            )
            override_range = None if saved_matches else widen_range
            text, markup = _recommend_screen_for_user(
                db,
                user,
                tag=tag,
                rating_range=override_range,
                widen=200,
            )
            return CallbackOutcome(text=text, markup=markup)

        if data == "rec:tag":
            text, markup = build_recommend_tags_screen(top_tags(db, limit=25))
            return CallbackOutcome(text=text, markup=markup)

        if data.startswith("rec:tag:"):
            tag, parsed_range = _parse_rec_tag_and_range(data[len("rec:tag:") :])
            if tag is None and parsed_range is not None:
                text, markup = build_recommend_tags_screen(
                    top_tags(db, limit=25), one_off_range=parsed_range
                )
            else:
                text, markup = _recommend_screen_for_user(
                    db, user, tag=tag, rating_range=parsed_range
                )
            return CallbackOutcome(text=text, markup=markup)

        # --- Recommendation range screen ---
        if data == "rr:v":
            text, markup = build_recommend_range_screen(user)
            return CallbackOutcome(text=text, markup=markup)

        if data in ("rr:auto", "rr:min:+", "rr:min:-", "rr:max:+", "rr:max:-") or data.startswith("rr:p:"):
            if data == "rr:auto":
                ok, msg = set_recommend_auto(db, user)
            elif data == "rr:min:+":
                ok, msg = step_recommend_min(db, user, 100)
            elif data == "rr:min:-":
                ok, msg = step_recommend_min(db, user, -100)
            elif data == "rr:max:+":
                ok, msg = step_recommend_max(db, user, 100)
            elif data == "rr:max:-":
                ok, msg = step_recommend_max(db, user, -100)
            else:
                parsed = parse_range_text(data[len("rr:p:") :])
                if parsed is None:
                    return CallbackOutcome(alert="Invalid recommendation range.", show_alert=True, handled=False)
                ok, msg = set_recommend_range(db, user, parsed[0], parsed[1])

            db.refresh(user)
            text, markup = build_recommend_range_screen(user)
            if not ok:
                return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
            return CallbackOutcome(text=text, markup=markup)

        # --- Reminders screen ---
        if data == "rem:v":
            text, markup = build_reminders_screen(user)
            return CallbackOutcome(text=text, markup=markup)

        if data in ("rem:tgl", "rem:st:+", "rem:st:-", "fin:tgl", "fin:t:+", "fin:t:-") or data.startswith("rem:int:"):
            if data == "rem:tgl":
                ok, msg = set_reminders_enabled(db, user, not user.reminders_enabled)
            elif data == "rem:st:+":
                ok, msg = set_reminder_start(db, user, int(user.reminder_start_minute) + 30)
            elif data == "rem:st:-":
                ok, msg = set_reminder_start(db, user, int(user.reminder_start_minute) - 30)
            elif data == "fin:tgl":
                ok, msg = set_final_call_enabled(db, user, not user.final_call_enabled)
            elif data == "fin:t:+":
                ok, msg = set_final_call_minute(db, user, int(user.final_call_minute) + 30)
            elif data == "fin:t:-":
                ok, msg = set_final_call_minute(db, user, int(user.final_call_minute) - 30)
            else:
                raw_mins = data[len("rem:int:") :]
                try:
                    mins = int(raw_mins)
                except ValueError:
                    return CallbackOutcome(alert="Unknown interval.", show_alert=True, handled=False)
                ok, msg = set_interval(db, user, mins)

            db.refresh(user)
            text, markup = build_reminders_screen(user)
            if not ok:
                return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
            return CallbackOutcome(text=text, markup=markup)

        # --- Daily goal screen ---
        if data == "goal:v":
            text, markup = build_daily_goal_screen(user)
            return CallbackOutcome(text=text, markup=markup)

        if data in ("goal:t:+", "goal:t:-", "goal:mr:+", "goal:mr:-") or data.startswith("goal:mr:"):
            if data == "goal:t:+":
                ok, msg = set_daily_target(db, user, int(user.daily_target) + 1)
            elif data == "goal:t:-":
                ok, msg = set_daily_target(db, user, int(user.daily_target) - 1)
            elif data == "goal:mr:+":
                next_rating = 800 if user.min_rating == 0 else int(user.min_rating) + 100
                ok, msg = set_min_rating(db, user, next_rating)
            elif data == "goal:mr:-":
                prev_rating = 0 if user.min_rating == 800 else int(user.min_rating) - 100
                ok, msg = set_min_rating(db, user, prev_rating)
            else:
                raw_mr = data[len("goal:mr:") :]
                try:
                    mr = int(raw_mr)
                except ValueError:
                    return CallbackOutcome(alert="Invalid rating.", show_alert=True, handled=False)
                ok, msg = set_min_rating(db, user, mr)

            db.refresh(user)
            text, markup = build_daily_goal_screen(user)
            if not ok:
                return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
            return CallbackOutcome(text=text, markup=markup)

        # --- Contest alerts screen ---
        if data == "con:v":
            text, markup = build_contest_alerts_screen(user)
            return CallbackOutcome(text=text, markup=markup)

        if data in ("con:tgl", "con:tm:day", "con:tm:hour") or data.startswith("con:div:"):
            if data == "con:tgl":
                ok, msg = set_contest_alerts_enabled(db, user, not user.contest_alerts_enabled)
            elif data == "con:tm:day":
                ok, msg = set_contest_timing(
                    db, user, not user.contest_alert_day, bool(user.contest_alert_hour)
                )
            elif data == "con:tm:hour":
                ok, msg = set_contest_timing(
                    db, user, bool(user.contest_alert_day), not user.contest_alert_hour
                )
            else:
                token = data[len("con:div:") :]
                ok, msg = toggle_contest_div(db, user, token)

            db.refresh(user)
            text, markup = build_contest_alerts_screen(user)
            if not ok:
                return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
            return CallbackOutcome(text=text, markup=markup)

        # --- Streak rules screen ---
        if data == "rule:v":
            text, markup = build_streak_rules_screen(user)
            return CallbackOutcome(text=text, markup=markup)

        if data in ("rule:rep", "rule:att"):
            if data == "rule:rep":
                ok, msg = set_count_repeats(db, user, not user.count_repeats)
            else:
                ok, msg = set_count_attempts(db, user, not user.count_attempts)
            db.refresh(user)
            text, markup = build_streak_rules_screen(user)
            if not ok:
                return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
            return CallbackOutcome(text=text, markup=markup)

        # --- Buddy screen ---
        if data == "bud:v":
            text, markup = build_buddy_screen(user)
            return CallbackOutcome(text=text, markup=markup)

        if data == "bud:off":
            text, markup = build_buddy_remove_confirm_screen(user.buddy_chat_id)
            return CallbackOutcome(text=text, markup=markup)

        if data == "bud:off:y":
            ok, msg = set_buddy_chat_id(db, user, None)
            db.refresh(user)
            text, markup = build_buddy_screen(user)
            if not ok:
                return CallbackOutcome(text=text, markup=markup, alert=msg, show_alert=True)
            return CallbackOutcome(text=text, markup=markup)

    return CallbackOutcome(
        alert="That button has expired. Tap /menu or Home to continue.",
        show_alert=False,
        handled=False,
    )


async def _get_bot_username(bot_client: Any) -> str:
    """Fetch and cache the bot's Telegram username in memory."""
    global _cached_bot_username
    with _bot_username_lock:
        if _cached_bot_username:
            return _cached_bot_username

    me = await bot_client.get_me()
    username = (getattr(me, "username", None) or "").strip()
    if not username:
        raise RuntimeError("Bot username could not be resolved from get_me().")
    with _bot_username_lock:
        _cached_bot_username = username
    return username


def _prepare_buddy_invite_sync(chat_id: int) -> tuple[bool, str]:
    """Verify chat_id is registered and generate signed buddy payload."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return False, ""
        return True, make_buddy_token(chat_id)


async def _render_to_query(query: Any, bot_client: Any, chat_id: int, text: str, markup: InlineKeyboardMarkup) -> None:
    """Edit the existing message cleanly, ignoring no-op edits and falling back to send_message."""
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        await bot_client.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Single CallbackQueryHandler entrypoint for all inline buttons."""
    query = update.callback_query
    if query is None:
        return

    answered = False

    async def _safe_answer(text: str | None = None, show_alert: bool = False) -> None:
        nonlocal answered
        if answered:
            return
        answered = True
        try:
            if text is not None:
                await query.answer(text=text, show_alert=show_alert)
            else:
                await query.answer()
        except Exception:
            pass

    if query.from_user is None or query.message is None:
        await _safe_answer()
        return

    chat_id = query.message.chat_id
    from_user_id = query.from_user.id
    first_name = query.from_user.first_name or "Your friend"
    data = query.data or ""

    try:
        if data == "bud:inv":
            if chat_id != from_user_id:
                await _safe_answer("This menu only responds to its chat owner.", show_alert=True)
                return
            is_reg, payload = await asyncio.to_thread(_prepare_buddy_invite_sync, chat_id)
            if not is_reg:
                await _safe_answer()
                text, markup = build_unregistered_screen()
                await _render_to_query(query, context.bot, chat_id, text, markup)
                return
            username = await _get_bot_username(context.bot)
            invite_url = f"https://t.me/{username}?start=buddy_{payload}"
            text, markup = build_buddy_invite_link_screen(invite_url)
            await _safe_answer()
            await _render_to_query(query, context.bot, chat_id, text, markup)
            return

        user_data = getattr(context, "user_data", None)
        if data.startswith("ob:") or data == "start:reg":
            outcome = await asyncio.to_thread(
                _handle_onboarding_callback_sync,
                chat_id,
                from_user_id,
                data,
                user_data,
            )
        else:
            outcome = await asyncio.to_thread(
                _process_callback_sync,
                chat_id,
                from_user_id,
                first_name,
                data,
            )

        if outcome.alert is not None:
            await _safe_answer(outcome.alert, show_alert=outcome.show_alert)
        else:
            await _safe_answer()

        if outcome.text is not None and outcome.markup is not None:
            await _render_to_query(query, context.bot, chat_id, outcome.text, outcome.markup)

        if outcome.send_bottom_keyboard:
            await context.bot.send_message(
                chat_id=chat_id,
                text="Quick buttons are ready at the bottom ⬇️",
                reply_markup=BOTTOM_KEYBOARD,
            )

        if outcome.notify is not None:
            inviter_chat_id, notify_text = outcome.notify
            await asyncio.to_thread(send_message, inviter_chat_id, notify_text)
    except Exception:
        logger.exception(
            "Unhandled error in callback handler for chat_id=%s data=%r", chat_id, data
        )
        await _safe_answer("Something went wrong, please try again.", show_alert=False)
        err_text, err_markup = build_error_screen()
        try:
            await _render_to_query(query, context.bot, chat_id, err_text, err_markup)
        except Exception:
            pass
