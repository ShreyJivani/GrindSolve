"""Security, auth, rate-limit, CRUD, and static safety tests for the private admin panel."""

from datetime import datetime
import logging
from pathlib import Path
import re
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_admin.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient

import app.admin as admin_mod
from app.database import SessionLocal, init_db
import app.main as main_mod
from app.models import ContestAlert, DailyLog, SolvedProblem, User
from app.timeutils import IST, today_ist
from scripts._test_lock import test_lock
from scripts.cleanup_test_data import cleanup_throwaway_data

U1 = 999999940
U2 = 999999941
U3 = 999999942
U_BUDDY = 999999943
TEST_IDS = [U1, U2, U3, U_BUDDY, 999999944, 999999945]

TEST_ADMIN_PW = "s3cret-test-password-xyz!"
TEST_SESSION_SECRET = "test-session-signing-secret-987654321"
ADMIN_STATIC_DIR = PROJECT_ROOT / "static" / "admin"


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _check_static_admin_safety() -> None:
    url_re = re.compile(r"https?://[^\s'\"`<>)]+")
    for name in ("login.html", "login.js", "index.html", "admin.js", "admin.css"):
        content = (ADMIN_STATIC_DIR / name).read_text(encoding="utf-8")
        assert "innerhtml" not in content.lower(), f"innerHTML found in {name}"
        assert "setinterval" not in content.lower(), f"setInterval polling found in {name}"
        assert not url_re.findall(content), f"Unexpected external URL in {name}: {url_re.findall(content)}"


def _check_admin_end_to_end() -> None:
    fake_tg_app = MagicMock()
    fake_tg_app.initialize = AsyncMock()
    fake_tg_app.start = AsyncMock()
    fake_tg_app.stop = AsyncMock()
    fake_tg_app.shutdown = AsyncMock()

    cap = _CaptureHandler()
    root = logging.getLogger()
    root.addHandler(cap)
    admin_mod._failed_logins.clear()

    try:
        with patch("app.main.build_application", return_value=fake_tg_app):
            # 1. Missing env vars -> all admin routes refuse with 503 + X-Robots-Tag: noindex
            with (
                patch("app.config.ADMIN_PASSWORD", ""),
                patch("app.config.SESSION_SECRET", ""),
                TestClient(main_mod.app, base_url="https://testserver") as client,
            ):
                for method, path, kwargs in (
                    ("get", "/admin", {}),
                    ("post", "/admin/login", {"json": {"password": "anything"}}),
                    ("post", "/admin/logout", {}),
                    ("get", "/api/admin/users", {}),
                    ("get", f"/api/admin/users/{U1}", {}),
                    ("patch", f"/api/admin/users/{U1}", {"json": {"daily_target": 2}}),
                    ("post", "/api/admin/users", {"json": {"telegram_chat_id": U1, "cf_handle": "x"}}),
                    ("delete", f"/api/admin/users/{U1}", {"json": {"confirm": "x"}}),
                    ("post", f"/api/admin/users/{U1}/test-message", {}),
                ):
                    r = client.request(method.upper(), path, **kwargs)
                    assert r.status_code == 503, (method, path, r.status_code, r.text)
                    assert r.headers.get("x-robots-tag") == "noindex", (method, path, r.headers)

            # Half-configured (missing SESSION_SECRET) also refuses with 503
            with (
                patch("app.config.ADMIN_PASSWORD", TEST_ADMIN_PW),
                patch("app.config.SESSION_SECRET", ""),
                TestClient(main_mod.app, base_url="https://testserver") as client,
            ):
                assert client.get("/admin").status_code == 503
                assert client.post("/admin/login", json={"password": TEST_ADMIN_PW}).status_code == 503

            # 2. Configured admin routes
            with (
                patch("app.config.ADMIN_PASSWORD", TEST_ADMIN_PW),
                patch("app.config.SESSION_SECRET", TEST_SESSION_SECRET),
                TestClient(main_mod.app, base_url="https://testserver") as client,
            ):
                # Static admin assets served with noindex
                for rel in ("/static/admin/admin.css", "/static/admin/admin.js", "/static/admin/login.js"):
                    rs = client.get(rel)
                    assert rs.status_code == 200, rel
                    assert rs.headers.get("x-robots-tag") == "noindex", rel

                # Unauthenticated GET /admin shows login page
                r_login_page = client.get("/admin")
                assert r_login_page.status_code == 200
                assert "Sign in" in r_login_page.text
                assert "users-tbody" not in r_login_page.text
                assert r_login_page.headers.get("x-robots-tag") == "noindex"

                # Unauthenticated /api/admin/* all return 401 with noindex
                for method, path, kwargs in (
                    ("get", "/api/admin/users", {}),
                    ("get", f"/api/admin/users/{U1}", {}),
                    ("patch", f"/api/admin/users/{U1}", {"json": {"daily_target": 2}}),
                    ("post", "/api/admin/users", {"json": {"telegram_chat_id": U1, "cf_handle": "x"}}),
                    ("delete", f"/api/admin/users/{U1}", {"json": {"confirm": "x"}}),
                    ("post", f"/api/admin/users/{U1}/test-message", {}),
                ):
                    r = client.request(method.upper(), path, **kwargs)
                    assert r.status_code == 401, (method, path, r.status_code)
                    assert r.headers.get("x-robots-tag") == "noindex"

                # Forged & expired cookies rejected
                for bad_cookie in (
                    "not-a-token",
                    "abc.def",
                    admin_mod._sign_session("wrong-secret"),
                ):
                    rb = client.get(
                        "/api/admin/users",
                        headers={"Cookie": f"{admin_mod.SESSION_COOKIE_NAME}={bad_cookie}"},
                    )
                    assert rb.status_code == 401

                with patch("app.admin.time.time", return_value=time.time() - 50000):
                    expired_tok = admin_mod._sign_session(TEST_SESSION_SECRET)
                rexp = client.get(
                    "/api/admin/users",
                    headers={"Cookie": f"{admin_mod.SESSION_COOKIE_NAME}={expired_tok}"},
                )
                assert rexp.status_code == 401

                # Rate limit: 5 failed attempts -> 401, 6th -> 429 for that IP; other IP unaffected
                admin_mod._failed_logins.clear()
                ip_a = {"X-Forwarded-For": "203.0.113.10"}
                ip_b = {"X-Forwarded-For": "203.0.113.20"}
                for i in range(5):
                    rf = client.post("/admin/login", json={"password": "wrong"}, headers=ip_a)
                    assert rf.status_code == 401, (i, rf.status_code)
                    assert rf.headers.get("x-robots-tag") == "noindex"
                r_429 = client.post("/admin/login", json={"password": TEST_ADMIN_PW}, headers=ip_a)
                assert r_429.status_code == 429, r_429.status_code
                assert r_429.headers.get("x-robots-tag") == "noindex"

                # Successful login from ip_b sets HttpOnly, Secure, SameSite=Strict, 12h cookie
                r_ok = client.post("/admin/login", json={"password": TEST_ADMIN_PW}, headers=ip_b)
                assert r_ok.status_code == 200
                assert r_ok.headers.get("x-robots-tag") == "noindex"
                set_cookie = r_ok.headers.get("set-cookie", "")
                lower_cookie = set_cookie.lower()
                assert f"{admin_mod.SESSION_COOKIE_NAME}=" in set_cookie
                assert "httponly" in lower_cookie, set_cookie
                assert "secure" in lower_cookie, set_cookie
                assert "samesite=strict" in lower_cookie, set_cookie
                assert f"max-age={admin_mod.SESSION_TTL_SECONDS}" in lower_cookie, set_cookie

                cookie_token = r_ok.cookies.get(admin_mod.SESSION_COOKIE_NAME) or ""
                assert cookie_token

                # Authenticated GET /admin serves the panel HTML
                r_panel = client.get("/admin")
                assert r_panel.status_code == 200
                assert "users-tbody" in r_panel.text
                assert r_panel.headers.get("x-robots-tag") == "noindex"

                # Verify no secret/password/token was ever logged
                for rec in cap.records:
                    msg = rec.getMessage()
                    assert TEST_ADMIN_PW not in msg
                    assert TEST_SESSION_SECRET not in msg
                    assert cookie_token not in msg

                # 3. Seed one extra user directly with solved_problems & today's COMPLETED log
                with SessionLocal() as db:
                    db.add(
                        User(
                            telegram_chat_id=U2,
                            cf_handle="adm_search_me",
                            is_active=True,
                            current_streak=3,
                            longest_streak=7,
                        )
                    )
                    db.add(
                        DailyLog(
                            telegram_chat_id=U2,
                            log_date=today_ist(),
                            status="COMPLETED",
                            problems_solved_count=1,
                        )
                    )
                    db.add(
                        SolvedProblem(
                            telegram_chat_id=U2,
                            problem_key="100A",
                            problem_name="TestA",
                            rating=900,
                            tags="dp",
                            solved_at=datetime(2026, 12, 18, 20, 30, tzinfo=IST),
                        )
                    )
                    db.add(
                        ContestAlert(
                            contest_id=990006,
                            kind="day",
                            chat_id=U2,
                        )
                    )
                    db.commit()

                # POST /api/admin/users: create, invalid, duplicate
                rc = client.post(
                    "/api/admin/users",
                    json={"telegram_chat_id": U1, "cf_handle": "Adm_User_One"},
                )
                assert rc.status_code == 201, rc.text
                assert rc.headers.get("x-robots-tag") == "noindex"
                assert rc.json()["cf_handle"] == "Adm_User_One"

                assert client.post(
                    "/api/admin/users",
                    json={"telegram_chat_id": U1, "cf_handle": "other_name"},
                ).status_code == 409
                assert client.post(
                    "/api/admin/users",
                    json={"telegram_chat_id": U3, "cf_handle": "adm_user_one"},
                ).status_code == 409
                assert client.post(
                    "/api/admin/users",
                    json={"telegram_chat_id": -5, "cf_handle": "valid"},
                ).status_code == 400
                assert client.post(
                    "/api/admin/users",
                    json={"telegram_chat_id": U3, "cf_handle": "bad handle!"},
                ).status_code == 400

                # GET /api/admin/users & ?search= (case-insensitive + wildcard escaping)
                r_all = client.get("/api/admin/users")
                assert r_all.status_code == 200
                assert r_all.headers.get("x-robots-tag") == "noindex"
                by_id = {u["telegram_chat_id"]: u for u in r_all.json()["users"]}
                assert U1 in by_id and U2 in by_id
                assert by_id[U2]["today_status"] == "COMPLETED"
                assert by_id[U2]["longest_streak"] == 7
                assert by_id[U2]["last_solved_at"] is not None
                assert by_id[U1]["today_status"] == "PENDING"
                assert by_id[U1]["last_solved_at"] is None

                r_search = client.get("/api/admin/users", params={"search": "SEARCH_ME"})
                assert r_search.status_code == 200
                assert [u["telegram_chat_id"] for u in r_search.json()["users"]] == [U2]

                r_wild = client.get("/api/admin/users", params={"search": "%"})
                assert r_wild.status_code == 200 and r_wild.json()["users"] == []

                # GET /api/admin/users/{chat_id}
                r_det = client.get(f"/api/admin/users/{U1}")
                assert r_det.status_code == 200 and r_det.json()["reminder_start_time"] == "18:00"
                assert client.get("/api/admin/users/999999945").status_code == 404

                # PATCH /api/admin/users/{chat_id}: valid updates + validation rejections
                r_patch = client.patch(
                    f"/api/admin/users/{U1}",
                    json={
                        "min_rating": 1200,
                        "daily_target": 3,
                        "reminder_start_time": "17:30",
                        "reminder_interval_minutes": 90,
                        "final_call_time": "22:30",
                        "buddy_chat_id": U_BUDDY,
                        "count_repeats": True,
                        "count_attempts": True,
                        "is_active": False,
                        "current_streak": 12,
                    },
                )
                assert r_patch.status_code == 200, r_patch.text
                pd = r_patch.json()
                assert pd["min_rating"] == 1200
                assert pd["daily_target"] == 3
                assert pd["reminder_start_time"] == "17:30" and pd["reminder_start_minute"] == 1050
                assert pd["reminder_interval_minutes"] == 90
                assert pd["final_call_time"] == "22:30" and pd["final_call_minute"] == 1350
                assert pd["buddy_chat_id"] == U_BUDDY
                assert pd["count_repeats"] is True and pd["count_attempts"] is True
                assert pd["is_active"] is False
                assert pd["current_streak"] == 12 and pd["longest_streak"] == 12

                # Clear buddy_chat_id with null, restore is_active=True
                r_clear = client.patch(
                    f"/api/admin/users/{U1}",
                    json={"buddy_chat_id": None, "is_active": True},
                )
                assert r_clear.status_code == 200
                assert r_clear.json()["buddy_chat_id"] is None and r_clear.json()["is_active"] is True

                # Invalid PATCH payloads leave DB unchanged
                for bad_patch in (
                    {"min_rating": 500},
                    {"daily_target": 11},
                    {"reminder_start_time": "18:15"},
                    {"reminder_start_time": "22:30"},
                    {"final_call_time": "17:30"},
                    {"reminder_interval_minutes": 45},
                    {"buddy_chat_id": U1},
                    {"current_streak": -1},
                    {"is_active": "yes"},
                    {"unknown_field": 1},
                    {},
                ):
                    rb_p = client.patch(f"/api/admin/users/{U1}", json=bad_patch)
                    assert rb_p.status_code == 400, (bad_patch, rb_p.status_code, rb_p.text)

                after_bad = client.get(f"/api/admin/users/{U1}").json()
                assert after_bad["min_rating"] == 1200 and after_bad["daily_target"] == 3

                # POST /api/admin/users/{chat_id}/test-message: ok, forbidden (403 -> inactive), error
                with patch("app.admin.send_message", return_value="ok") as spy_send:
                    rt_ok = client.post(f"/api/admin/users/{U1}/test-message")
                    assert rt_ok.status_code == 200 and rt_ok.json()["ok"] is True
                    spy_send.assert_called_once_with(U1, "Test message from admin", parse_mode=None)

                with patch("app.admin.send_message", return_value="forbidden"):
                    rt_403 = client.post(f"/api/admin/users/{U1}/test-message")
                    assert rt_403.status_code == 200 and rt_403.json()["status"] == "forbidden"
                    assert rt_403.json()["is_active"] is False
                assert client.get(f"/api/admin/users/{U1}").json()["is_active"] is False

                with patch("app.admin.send_message", return_value="error"):
                    rt_err = client.post(f"/api/admin/users/{U1}/test-message")
                    assert rt_err.status_code == 502

                # DELETE /api/admin/users/{chat_id}: wrong confirm -> 400; exact confirm cascades
                assert client.request(
                    "DELETE", f"/api/admin/users/{U2}", json={"confirm": "wrong_handle"}
                ).status_code == 400
                assert client.get(f"/api/admin/users/{U2}").status_code == 200

                r_del = client.request(
                    "DELETE", f"/api/admin/users/{U2}", json={"confirm": "adm_search_me"}
                )
                assert r_del.status_code == 200, r_del.text
                dd = r_del.json()
                assert dd["deleted"] is True and dd["daily_logs_deleted"] == 1 and dd["solved_problems_deleted"] == 1
                assert client.get(f"/api/admin/users/{U2}").status_code == 404

                # Logout clears cookie and subsequent request returns 401
                r_out = client.post("/admin/logout")
                assert r_out.status_code == 200
                assert r_out.headers.get("x-robots-tag") == "noindex"
                assert client.get("/api/admin/users").status_code == 401
    finally:
        root.removeHandler(cap)
        admin_mod._failed_logins.clear()


def _main() -> int:
    init_db()
    _check_static_admin_safety()
    with SessionLocal() as db:
        cleanup_throwaway_data(db, chat_ids=TEST_IDS, verbose=False)
    try:
        _check_admin_end_to_end()
        print("ALL ADMIN CHECKS PASSED")
        return 0
    finally:
        with SessionLocal() as db:
            cleanup_throwaway_data(db, chat_ids=TEST_IDS, verbose=False)


def main() -> int:
    with test_lock():
        return _main()


if __name__ == "__main__":
    raise SystemExit(main())
