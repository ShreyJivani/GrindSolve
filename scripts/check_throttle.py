"""Check the single shared Codeforces throttle (2.1s gap) and retry/stop-early behavior.

Usage:
    python scripts/check_throttle.py                   # 5 live calls through _cf_get (prints gaps)
    python scripts/check_throttle.py --mock            # 5 mocked calls proving >= 2.1s spacing
    python scripts/check_throttle.py --simulate-limit  # simulates 'Call limit exceeded' + backoff + tick stop-early
"""

import argparse
from datetime import datetime, timedelta
import logging
from pathlib import Path
import sys
import time
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app.codeforces as cf
from app.database import SessionLocal, init_db
from app.models import User
from app.tick import run_tick
from app.timeutils import IST
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data


class _FakeResp:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def _run_spacing_check(*, mock_http: bool) -> int:
    print(f"Running 5 calls through app.codeforces._cf_get ({'mocked HTTP' if mock_http else 'live Codeforces'})...")
    call_times: list[float] = []
    cf._last_request_ts = None

    def _fake_get(url, params=None, headers=None, timeout=None):
        assert timeout is not None and timeout <= cf.CF_TIMEOUT_SECONDS, f"timeout={timeout} > 10s"
        return _FakeResp(200, {"status": "OK", "result": [{"handle": "tourist"}]})

    ctx = patch("app.codeforces.requests.get", side_effect=_fake_get) if mock_http else patch("builtins.id", id)
    # Only patch requests.get in mock mode.
    if mock_http:
        with ctx:
            for i in range(1, 6):
                t0 = time.monotonic()
                ok, _ = cf._cf_get("user.info", {"handles": "tourist"})
                assert ok, f"Call {i} failed"
                call_times.append(time.monotonic())
                if i == 1:
                    print(f"  Call {i}: t=0.00s (ok={ok})")
                else:
                    gap = call_times[-1] - call_times[-2]
                    print(f"  Call {i}: gap={gap:.3f}s (ok={ok})")
                    assert gap >= cf.CF_MIN_INTERVAL_SECONDS - 0.05, f"Gap {gap:.3f}s < 2.1s!"
                # Small reference timestamp note for first call spacing
                _ = t0
    else:
        for i in range(1, 6):
            ok, data = cf._cf_get("user.info", {"handles": "tourist"})
            now = time.monotonic()
            call_times.append(now)
            if i == 1:
                print(f"  Call {i}: start (ok={ok})")
            else:
                gap = call_times[-1] - call_times[-2]
                print(f"  Call {i}: gap={gap:.3f}s (ok={ok})")
                assert gap >= cf.CF_MIN_INTERVAL_SECONDS - 0.05, f"Gap {gap:.3f}s < 2.1s!"
            if not ok:
                print(f"    detail: {data}")

    print("ALL THROTTLE SPACING CHECKS PASSED")
    return 0


def _run_simulate_limit() -> int:
    print("Simulating 'Call limit exceeded' across 3 retries (3s, 6s, 12s) and /tick stop-early...")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s [%(name)s] %(message)s")

    waits: list[float] = []
    attempts = 0
    fake_now = [100.0]

    def _fake_monotonic() -> float:
        return fake_now[0]

    def _fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        fake_now[0] += seconds
        print(f"  [backoff] sleep({seconds:.1f}s)")

    def _always_limit(url, params=None, headers=None, timeout=None):
        nonlocal attempts
        attempts += 1
        print(f"  [request #{attempts}] timeout={timeout}s -> Call limit exceeded")
        return _FakeResp(
            200,
            {"status": "FAILED", "comment": "Call limit exceeded"},
        )

    cf._last_request_ts = None
    with (
        patch("app.codeforces.requests.get", side_effect=_always_limit),
        patch("app.codeforces.time.sleep", side_effect=_fake_sleep),
        patch("app.codeforces.time.monotonic", side_effect=_fake_monotonic),
    ):
        raised = False
        try:
            cf._cf_get("user.status", {"handle": "tourist", "count": 10})
        except cf.CFRateLimited as exc:
            raised = True
            print(f"  Raised CFRateLimited as expected: {exc}")
        assert raised, "Expected CFRateLimited after retries exhausted"
        assert attempts == 4, f"Expected 1 initial + 3 retries = 4 attempts, got {attempts}"
        assert waits == [3.0, 6.0, 12.0], f"Expected waits [3.0, 6.0, 12.0], got {waits}"

    # Verify /tick stops polling immediately on CFRateLimited without penalizing remaining users,
    # and orders oldest last_checked_at / NULL first.
    u_never = 999999940
    u_old = 999999941
    u_recent = 999999942
    init_db()
    with test_lock():
        with SessionLocal() as db:
            cleanup_throwaway_data(db, verbose=False)
            now = datetime(2026, 12, 20, 19, 0, tzinfo=IST)
            try:
                db.add_all(
                    [
                        User(telegram_chat_id=u_recent, cf_handle="th_recent", is_active=True, last_checked_at=now - timedelta(minutes=5)),
                        User(telegram_chat_id=u_old, cf_handle="th_old", is_active=True, last_checked_at=now - timedelta(hours=3)),
                        User(telegram_chat_id=u_never, cf_handle="th_never", is_active=True, last_checked_at=None),
                    ]
                )
                db.commit()

                polled_order: list[str] = []

                def _fake_poll_subs(handle: str, count: int = 100):
                    polled_order.append(handle)
                    if handle == "th_old":
                        raise cf.CFRateLimited("simulated Call limit exceeded")
                    return []

                only_three = lambda session: [
                    session.get(User, u_recent),
                    session.get(User, u_old),
                    session.get(User, u_never),
                ]
                with (
                    patch("app.tick._get_active_users", side_effect=only_three),
                    patch("app.poller.fetch_recent_submissions", side_effect=_fake_poll_subs),
                    patch("app.tick.cache_needs_sync", return_value=False),
                    patch("app.tick.fetch_upcoming_contests", return_value=[]),
                    patch("app.tick.send_message", return_value="ok"),
                ):
                    summary = run_tick(db, now_ist=now, dry_run_messages=True)

                print(f"  Poll order: {polled_order}")
                print(f"  Tick summary: ok={summary['ok']}, checked={summary['checked']}, stopped_early={summary['stopped_early']}")
                assert polled_order == ["th_never", "th_old"], f"Expected oldest-first stop-early, got {polled_order}"
                assert summary["ok"] is True
                assert summary["checked"] == 1
                assert summary["stopped_early"] is True

                db.expire_all()
                assert db.get(User, u_never).last_checked_at is not None
                assert db.get(User, u_old).last_checked_at == now - timedelta(hours=3)
                assert db.get(User, u_recent).last_checked_at == now - timedelta(minutes=5)
            finally:
                cleanup_throwaway_data(db, verbose=False)

    print("ALL SIMULATED LIMIT CHECKS PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Codeforces throttling and retry backoff.")
    parser.add_argument("--simulate-limit", action="store_true", help="Simulate 'Call limit exceeded' and tick stop-early.")
    parser.add_argument("--mock", action="store_true", help="Mock HTTP for spacing check instead of calling live Codeforces.")
    args = parser.parse_args()

    if args.simulate_limit:
        return _run_simulate_limit()
    return _run_spacing_check(mock_http=args.mock)


if __name__ == "__main__":
    raise SystemExit(main())
