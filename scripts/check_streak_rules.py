"""Mocked unit checks for all four (count_repeats, count_attempts) streak-rule combinations."""

from datetime import date, datetime
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.codeforces import todays_new_solves
from app.models import DailyLog, User
from app.poller import poll_user
from app.timeutils import IST, ist_day_window
from scripts._test_lock import test_lock

FAKE_TODAY = date(2026, 12, 15)


def make_sub(
    contest_id: int,
    index: str,
    name: str,
    rating: int | None,
    verdict: str,
    ts: int,
) -> dict:
    problem = {"contestId": contest_id, "index": index, "name": name, "tags": ["math"]}
    if rating is not None:
        problem["rating"] = rating
    return {
        "verdict": verdict,
        "creationTimeSeconds": ts,
        "problem": problem,
    }


def test_four_combinations_todays_new_solves() -> None:
    start_ts, _ = ist_day_window(FAKE_TODAY)
    already_solved = {"10A", "10B"}

    # Submissions today (newest first, matching CF user.status order):
    # - 10A: OK re-solve of an old problem
    # - 10B: WRONG_ANSWER on an old problem
    # - 20A: WRONG_ANSWER on a new problem
    # - 20B: OK + earlier WRONG_ANSWER on a new problem (must count once, verdict="OK")
    # - 20C: WRONG_ANSWER below min_rating (ignored in all modes)
    # - 20D: WRONG_ANSWER unrated (ignored when min_rating is set)
    # - 20E: OK yesterday (outside today's IST window)
    subs = [
        make_sub(10, "A", "OldOK", 1000, "OK", start_ts + 500),
        make_sub(10, "B", "OldWA", 1000, "WRONG_ANSWER", start_ts + 450),
        make_sub(20, "A", "NewWA", 1000, "WRONG_ANSWER", start_ts + 400),
        make_sub(20, "B", "NewMixed", 1000, "OK", start_ts + 300),
        make_sub(20, "B", "NewMixed", 1000, "WRONG_ANSWER", start_ts + 200),
        make_sub(20, "C", "LowRatedWA", 800, "WRONG_ANSWER", start_ts + 150),
        make_sub(20, "D", "UnratedWA", None, "WRONG_ANSWER", start_ts + 120),
        make_sub(20, "E", "YesterdayOK", 1200, "OK", start_ts - 1),
    ]

    # 1) count_repeats=False, count_attempts=False (default)
    res_ff = todays_new_solves(subs, already_solved, min_rating=1000)
    assert {item["key"]: item["verdict"] for item in res_ff} == {"20B": "OK"}, res_ff
    assert res_ff[0]["solved_at"] == datetime.fromtimestamp(start_ts + 300, tz=IST)

    # 2) count_repeats=True, count_attempts=False
    res_tf = todays_new_solves(
        subs, already_solved, min_rating=1000, count_repeats=True, count_attempts=False
    )
    assert {item["key"]: item["verdict"] for item in res_tf} == {
        "10A": "OK",
        "20B": "OK",
    }, res_tf

    # 3) count_repeats=False, count_attempts=True
    res_ft = todays_new_solves(
        subs, already_solved, min_rating=1000, count_repeats=False, count_attempts=True
    )
    assert {item["key"]: item["verdict"] for item in res_ft} == {
        "20A": "WRONG_ANSWER",
        "20B": "OK",
    }, res_ft
    by_key_ft = {item["key"]: item for item in res_ft}
    assert by_key_ft["20B"]["solved_at"] == datetime.fromtimestamp(start_ts + 200, tz=IST)

    # 4) count_repeats=True, count_attempts=True
    res_tt = todays_new_solves(
        subs, already_solved, min_rating=1000, count_repeats=True, count_attempts=True
    )
    assert {item["key"]: item["verdict"] for item in res_tt} == {
        "10A": "OK",
        "10B": "WRONG_ANSWER",
        "20A": "WRONG_ANSWER",
        "20B": "OK",
    }, res_tt

    # Mix of non-OK verdicts on same problem today -> earliest verdict wins
    mixed_fail = [
        make_sub(30, "A", "FailMix", 1000, "TIME_LIMIT_EXCEEDED", start_ts + 200),
        make_sub(30, "A", "FailMix", 1000, "WRONG_ANSWER", start_ts + 100),
    ]
    res_mix = todays_new_solves(
        mixed_fail, set(), min_rating=1000, count_repeats=False, count_attempts=True
    )
    assert len(res_mix) == 1
    assert res_mix[0]["verdict"] == "WRONG_ANSWER"
    assert res_mix[0]["solved_at"] == datetime.fromtimestamp(start_ts + 100, tz=IST)


def test_poller_truthful_solved_problems() -> None:
    start_ts, _ = ist_day_window(FAKE_TODAY)
    subs = [
        make_sub(10, "A", "OldOK", 1000, "OK", start_ts + 500),
        make_sub(10, "B", "OldWA", 1000, "WRONG_ANSWER", start_ts + 450),
        make_sub(20, "A", "NewWA", 1000, "WRONG_ANSWER", start_ts + 400),
        make_sub(20, "C", "NewOK", 1000, "OK", start_ts + 300),
    ]

    user = User(
        telegram_chat_id=123456,
        cf_handle="tester",
        min_rating=1000,
        daily_target=4,
        current_streak=0,
        longest_streak=0,
        is_active=True,
        count_repeats=True,
        count_attempts=True,
    )
    daily_log = DailyLog(
        telegram_chat_id=123456,
        log_date=FAKE_TODAY,
        status="PENDING",
        problems_solved_count=0,
        reminders_sent=0,
    )

    mock_db = MagicMock()
    # 1st scalars(): already_solved_keys (< today_start_dt); 2nd scalars(): all existing keys in DB
    mock_db.scalars.side_effect = [{"10A", "10B"}, {"10A", "10B"}]

    executed_stmts = []
    mock_db.execute.side_effect = lambda stmt: executed_stmts.append(stmt)

    with (
        patch("app.poller.get_or_create_daily_log", return_value=daily_log),
        patch("app.poller.fetch_recent_submissions", return_value=subs),
    ):
        status = poll_user(mock_db, user)

    assert status == "completed", status
    assert daily_log.status == "COMPLETED"
    assert daily_log.problems_solved_count == 4
    assert user.current_streak == 1
    assert user.longest_streak == 1

    # Only 20C (new + OK) must be inserted into solved_problems (not 10A repeat, 10B OldWA, or 20A NewWA).
    assert len(executed_stmts) == 1
    inserted_params = executed_stmts[0].compile().params
    inserted_keys = [v for k, v in inserted_params.items() if k.startswith("problem_key")]
    assert inserted_keys == ["20C"], inserted_params


if __name__ == "__main__":
    with test_lock():
        with (
            patch("app.codeforces.today_ist", return_value=FAKE_TODAY),
            patch("app.poller.today_ist", return_value=FAKE_TODAY),
        ):
            test_four_combinations_todays_new_solves()
            test_poller_truthful_solved_problems()
        print("ALL UNIT CHECKS PASSED")
