"""Thread-safe, rate-limited Codeforces public API client and solve filter."""

from datetime import date, datetime
import logging
import random
import re
import threading
import time
from typing import Any, Literal

import requests

from app.timeutils import IST, ist_day_window, today_ist

logger = logging.getLogger(__name__)

CF_API_BASE = "https://codeforces.com/api/"
CF_HEADERS = {"User-Agent": "GrindSolve/1.0"}
CF_TIMEOUT_SECONDS = 10
CF_MIN_INTERVAL_SECONDS = 2.1
CF_JITTER_MAX_SECONDS = 0.5
CF_RETRY_BACKOFFS: tuple[float, ...] = (3.0, 6.0, 12.0)

_rate_lock = threading.Lock()
_last_request_ts: float | None = None
_breaker_may_be_open = False


def _on_cf_rate_limit(path: str) -> None:
    """Open the 8-minute circuit breaker in system_state on ANY 429 or Call limit exceeded."""
    global _breaker_may_be_open
    _breaker_may_be_open = True
    try:
        from app.admin_alerts import open_cf_circuit_breaker
        from app.database import SessionLocal

        with SessionLocal() as db:
            open_cf_circuit_breaker(db)
    except Exception:
        logger.warning("Failed opening CF circuit breaker from %s", path)


def _on_cf_success() -> None:
    """Clear the circuit breaker after a successful request (zero DB queries when closed)."""
    global _breaker_may_be_open
    if not _breaker_may_be_open:
        return
    try:
        from app.admin_alerts import clear_cf_circuit_breaker
        from app.database import SessionLocal

        with SessionLocal() as db:
            clear_cf_circuit_breaker(db)
        _breaker_may_be_open = False
    except Exception:
        pass


class CFUnavailable(Exception):
    """Raised when Codeforces times out or is unavailable after all retries."""


class CFRateLimited(CFUnavailable):
    """Raised when Codeforces keeps returning rate limit ('Call limit exceeded' or HTTP 429)."""


def _cf_get(
    path: str,
    params: dict[str, Any] | None = None,
    timeout: float = CF_TIMEOUT_SECONDS,
) -> tuple[bool, Any]:
    """Single process-wide throttled GET against Codeforces API.

    Enforces >= 2.1s + (0..0.5s random jitter) between ANY two requests and a 10s hard timeout.
    Any HTTP 429 or 'Call limit exceeded' opens the 8-minute circuit breaker and raises
    CFRateLimited immediately (no retry storm). Timeouts retry 3s, 6s, 12s before raising.
    """
    global _last_request_ts

    url = f"{CF_API_BASE}{path.lstrip('/')}"
    hard_timeout = min(float(timeout), float(CF_TIMEOUT_SECONDS))
    max_attempts = len(CF_RETRY_BACKOFFS) + 1

    # Hold the module lock across request + jittered throttle slot so threads stay serialized.
    with _rate_lock:
        for attempt in range(max_attempts):
            if _last_request_ts is not None:
                required_gap = CF_MIN_INTERVAL_SECONDS + random.uniform(0.0, CF_JITTER_MAX_SECONDS)
                elapsed = time.monotonic() - _last_request_ts
                if elapsed < required_gap:
                    time.sleep(required_gap - elapsed)

            retry_exc: CFUnavailable | None = None
            retry_reason = ""
            resp = None

            try:
                resp = requests.get(
                    url,
                    params=params,
                    headers=CF_HEADERS,
                    timeout=hard_timeout,
                )
            except requests.Timeout as exc:
                retry_reason = f"timeout ({exc})"
                retry_exc = CFUnavailable(f"Codeforces timeout on {path}")
            except requests.RequestException as exc:
                logger.warning("Codeforces network error on %s: %s", path, exc)
                return False, f"Network error: {exc}"
            except Exception as exc:
                logger.warning("Codeforces unexpected request error on %s: %s", path, exc)
                return False, f"Unexpected error: {exc}"
            finally:
                _last_request_ts = time.monotonic()

            if retry_exc is not None:
                if attempt < len(CF_RETRY_BACKOFFS):
                    wait_s = CF_RETRY_BACKOFFS[attempt]
                    logger.warning(
                        "Codeforces %s on %s (attempt %d/%d); waiting %.0fs before retry.",
                        retry_reason,
                        path,
                        attempt + 1,
                        max_attempts,
                        wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                logger.warning(
                    "Codeforces %s on %s persisted after %d retries; giving up.",
                    retry_reason,
                    path,
                    len(CF_RETRY_BACKOFFS),
                )
                raise retry_exc

            assert resp is not None
            if resp.status_code == 429:
                logger.warning(
                    "Codeforces HTTP 429 on %s; opening 8-minute circuit breaker and stopping immediately.",
                    path,
                )
                _on_cf_rate_limit(path)
                raise CFRateLimited(f"Codeforces HTTP 429 on {path}")

            if resp.status_code >= 500:
                logger.warning("Codeforces HTTP %s on %s", resp.status_code, path)
                return False, f"HTTP {resp.status_code}"

            try:
                payload = resp.json()
            except ValueError as exc:
                logger.warning(
                    "Codeforces invalid JSON (HTTP %s) on %s: %s",
                    resp.status_code,
                    path,
                    exc,
                )
                return False, f"Invalid JSON (HTTP {resp.status_code})"

            if not isinstance(payload, dict):
                logger.warning("Codeforces unexpected payload type on %s", path)
                return False, "Unexpected payload format"

            status = payload.get("status")
            comment = str(payload.get("comment") or "")

            if "limit exceeded" in comment.lower():
                logger.warning(
                    "Codeforces rate limit on %s; opening 8-minute circuit breaker and stopping immediately.",
                    path,
                )
                _on_cf_rate_limit(path)
                raise CFRateLimited(comment or f"Codeforces rate limit on {path}")

            if status != "OK":
                logger.warning(
                    "Codeforces API status=%s on %s: %s",
                    status,
                    path,
                    comment or f"HTTP {resp.status_code}",
                )
                return False, comment or f"Status {status} (HTTP {resp.status_code})"

            if resp.status_code >= 400:
                logger.warning("Codeforces HTTP %s on %s", resp.status_code, path)
                return False, f"HTTP {resp.status_code}"

            _on_cf_success()
            return True, payload.get("result")

    raise CFUnavailable(f"Codeforces unavailable on {path}")


def fetch_user_info(handle: str) -> dict[str, Any]:
    """Fetch Codeforces user.info via the shared throttled client (10s hard timeout).

    Returns {"status": "valid" | "not_found" | "error", "handle": str, "rating": int | None}.
    """
    cleaned = handle.strip() if isinstance(handle, str) else ""
    if not cleaned:
        return {"status": "not_found", "handle": "", "rating": None}

    try:
        ok, data = _cf_get("user.info", {"handles": cleaned}, timeout=CF_TIMEOUT_SECONDS)
    except (CFRateLimited, CFUnavailable) as exc:
        logger.warning("Codeforces busy during user.info: %s", exc)
        return {"status": "error", "handle": cleaned, "rating": None, "busy": True}
    except Exception as exc:
        logger.warning("Unexpected error in fetch_user_info (%s)", type(exc).__name__)
        return {"status": "error", "handle": cleaned, "rating": None}

    if ok:
        if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
            user_obj = data[0]
            canonical = str(user_obj.get("handle") or cleaned).strip() or cleaned
            raw_rating = user_obj.get("rating")
            rating = (
                raw_rating
                if isinstance(raw_rating, int) and not isinstance(raw_rating, bool)
                else None
            )
            return {"status": "valid", "handle": canonical, "rating": rating}
        return {"status": "not_found", "handle": cleaned, "rating": None}

    if "not found" in str(data).lower():
        return {"status": "not_found", "handle": cleaned, "rating": None}
    return {"status": "error", "handle": cleaned, "rating": None}


def verify_handle(handle: str) -> Literal["valid", "not_found", "error"]:
    """Check whether a Codeforces handle exists via user.info."""
    status = fetch_user_info(handle)["status"]
    if status == "valid":
        return "valid"
    if status == "not_found":
        return "not_found"
    return "error"


def fetch_recent_submissions(handle: str, count: int = 100) -> list[dict[str, Any]] | None:
    """Fetch up to `count` recent submissions for a handle, or None on API failure."""
    ok, data = _cf_get("user.status", {"handle": handle.strip(), "from": 1, "count": count})
    if not ok or not isinstance(data, list):
        return None
    return data


def fetch_all_submissions(handle: str) -> list[dict[str, Any]] | None:
    """Fetch full submission history for a handle (no count limit), or None on failure."""
    ok, data = _cf_get("user.status", {"handle": handle.strip()})
    if not ok or not isinstance(data, list):
        return None
    return data


def fetch_problemset() -> list[dict[str, Any]] | None:
    """Fetch the full Codeforces problemset merged with solvedCount statistics."""
    ok, data = _cf_get("problemset.problems", timeout=CF_TIMEOUT_SECONDS)
    if not ok or not isinstance(data, dict):
        return None

    problems = data.get("problems")
    if not isinstance(problems, list):
        return None

    stats_by_pair: dict[tuple[Any, Any], int] = {}
    stats = data.get("problemStatistics")
    if isinstance(stats, list):
        for stat in stats:
            if not isinstance(stat, dict):
                continue
            solved_count = stat.get("solvedCount")
            if isinstance(solved_count, int) and not isinstance(solved_count, bool):
                stats_by_pair[(stat.get("contestId"), stat.get("index"))] = solved_count

    merged: list[dict[str, Any]] = []
    for prob in problems:
        if not isinstance(prob, dict):
            continue
        contest_id = prob.get("contestId")
        clean_contest_id = (
            contest_id if isinstance(contest_id, int) and not isinstance(contest_id, bool) else None
        )
        index = str(prob.get("index", ""))
        rating = prob.get("rating")
        clean_rating = rating if isinstance(rating, int) and not isinstance(rating, bool) else None
        tags = [str(tag) for tag in (prob.get("tags") or [])]

        merged.append(
            {
                "key": problem_key(prob),
                "contestId": clean_contest_id,
                "index": index,
                "name": str(prob.get("name", "")),
                "rating": clean_rating,
                "tags": tags,
                "solved_count": stats_by_pair.get((clean_contest_id, index), 0),
            }
        )

    return merged


_DIV_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("1", re.compile(r"div\.?\s*1\b", re.IGNORECASE)),
    ("2", re.compile(r"div\.?\s*2\b", re.IGNORECASE)),
    ("3", re.compile(r"div\.?\s*3\b", re.IGNORECASE)),
    ("4", re.compile(r"div\.?\s*4\b", re.IGNORECASE)),
)


def classify_contest(name: str) -> set[str]:
    """Classify a Codeforces contest name into normalized division tokens."""
    divs: set[str] = set()
    for token, pattern in _DIV_PATTERNS:
        if pattern.search(name):
            divs.add(token)
    if "educational" in name.lower():
        divs.add("edu")
    if not divs:
        divs.add("other")
    return divs


def fetch_upcoming_contests() -> list[dict[str, Any]] | None:
    """Fetch all upcoming Codeforces contests sorted by IST start time with classified divs."""
    ok, data = _cf_get("contest.list", {"gym": "false"})
    if not ok or not isinstance(data, list):
        return None

    upcoming: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("phase") != "BEFORE":
            continue

        name = str(item.get("name") or "")
        contest_id = item.get("id")
        start_ts = item.get("startTimeSeconds")
        if not isinstance(contest_id, int) or isinstance(contest_id, bool):
            continue
        if not isinstance(start_ts, (int, float)) or isinstance(start_ts, bool):
            continue

        duration_sec = item.get("durationSeconds")
        duration_minutes = (
            int(duration_sec // 60)
            if isinstance(duration_sec, (int, float)) and not isinstance(duration_sec, bool)
            else 0
        )

        upcoming.append(
            {
                "id": contest_id,
                "name": name,
                "start": datetime.fromtimestamp(start_ts, tz=IST),
                "duration_minutes": duration_minutes,
                "divs": classify_contest(name),
            }
        )

    upcoming.sort(key=lambda c: c["start"])
    return upcoming


def problem_key(problem: dict[str, Any]) -> str:
    """Return '{contestId}{index}' or '{name}:{rating}' when contestId is missing."""
    contest_id = problem.get("contestId")
    if contest_id is not None:
        return f"{contest_id}{problem.get('index', '')}"
    return f"{problem.get('name', '')}:{problem.get('rating')}"


def todays_new_solves(
    submissions: list[dict[str, Any]],
    already_solved_keys: set[str],
    min_rating: int | None,
    count_repeats: bool = False,
    count_attempts: bool = False,
    day: date | None = None,
) -> list[dict[str, Any]]:
    """Return distinct qualifying problems for `day` (default today IST) per user streak rules."""
    if not submissions:
        return []

    target_day = day if day is not None else today_ist()
    start_ts, end_ts = ist_day_window(target_day)
    enforce_min_rating = min_rating is not None and min_rating > 0
    solved_today: dict[str, dict[str, Any]] = {}

    for sub in submissions:
        verdict = str(sub.get("verdict") or "UNKNOWN")
        if not count_attempts and verdict != "OK":
            continue

        created_ts = sub.get("creationTimeSeconds")
        if not isinstance(created_ts, (int, float)) or isinstance(created_ts, bool):
            continue
        if not (start_ts <= created_ts < end_ts):
            continue

        problem = sub.get("problem")
        if not isinstance(problem, dict):
            continue

        key = problem_key(problem)
        if not count_repeats and key in already_solved_keys:
            continue

        rating = problem.get("rating")
        if enforce_min_rating:
            if not isinstance(rating, int) or isinstance(rating, bool) or rating < min_rating:
                continue

        solved_at = datetime.fromtimestamp(created_ts, tz=IST)
        existing = solved_today.get(key)
        if existing is not None:
            # Keep the earliest qualifying timestamp, and prefer "OK" if any solve was accepted.
            if solved_at < existing["solved_at"]:
                existing["solved_at"] = solved_at
                if existing["verdict"] != "OK":
                    existing["verdict"] = verdict
            if verdict == "OK":
                existing["verdict"] = "OK"
            continue

        tags = [str(tag) for tag in (problem.get("tags") or [])]
        solved_today[key] = {
            "key": key,
            "name": str(problem.get("name", "")),
            "rating": rating if isinstance(rating, int) and not isinstance(rating, bool) else None,
            "tags": tags,
            "solved_at": solved_at,
            "verdict": verdict,
        }

    return sorted(solved_today.values(), key=lambda item: item["solved_at"])
