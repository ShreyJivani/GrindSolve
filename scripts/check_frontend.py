"""Tests for FastAPI PWA static routes, manifest, service worker, and frontend safety checks."""

from pathlib import Path
import re
import sys
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure the repository root is on sys.path when invoked as `python scripts/check_frontend.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient

import app.main as main_mod
from scripts._test_lock import test_lock

STATIC_DIR = PROJECT_ROOT / "static"


def check_static_source_safety() -> None:
    url_re = re.compile(r"https?://[^\s'\"`<>)]+")
    for rel in ("index.html", "app.js", "sw.js"):
        content = (STATIC_DIR / rel).read_text(encoding="utf-8")
        assert "innerhtml" not in content.lower(), f"Found innerHTML in {rel}"
        urls = url_re.findall(content)
        for url in urls:
            assert url.startswith("https://codeforces.com/"), f"Unexpected URL {url} in {rel}"


def main() -> int:
    with test_lock():
        check_static_source_safety()

        fake_tg_app = MagicMock()
        fake_tg_app.initialize = AsyncMock()
        fake_tg_app.start = AsyncMock()
        fake_tg_app.stop = AsyncMock()
        fake_tg_app.shutdown = AsyncMock()

        with (
            patch("app.main.init_db"),
            patch("app.main.build_application", return_value=fake_tg_app),
        ):
            with TestClient(main_mod.app) as client:
                # 1. GET / -> 200 HTML
                r_root = client.get("/")
                assert r_root.status_code == 200
                assert "text/html" in r_root.headers.get("content-type", "")
                assert "<title>GrindSolve</title>" in r_root.text

                # 2. GET /manifest.json -> 200 valid manifest with existing 192 & 512 icons
                r_manifest = client.get("/manifest.json")
                assert r_manifest.status_code == 200
                assert "application/manifest+json" in r_manifest.headers.get("content-type", "")
                manifest = r_manifest.json()
                assert manifest["name"] == "GrindSolve"
                assert manifest["start_url"] == "/"
                assert manifest["display"] == "standalone"
                icons = manifest.get("icons", [])
                sizes = {icon.get("sizes") for icon in icons}
                assert {"192x192", "512x512"}.issubset(sizes), icons
                for icon in icons:
                    src = icon["src"]
                    assert src.startswith("/static/")
                    rel_path = src[len("/static/") :]
                    assert (STATIC_DIR / rel_path).is_file(), f"Missing icon file: {rel_path}"
                    assert client.get(src).status_code == 200

                # 3. GET /sw.js -> 200 JS with Service-Worker-Allowed: /
                r_sw = client.get("/sw.js")
                assert r_sw.status_code == 200
                ct_sw = r_sw.headers.get("content-type", "")
                assert "javascript" in ct_sw, ct_sw
                assert r_sw.headers.get("service-worker-allowed") == "/"

                # 4. Static CSS & JS
                assert client.get("/static/style.css").status_code == 200
                assert client.get("/static/app.js").status_code == 200

                # 5. Existing endpoints still behave as before
                r_health = client.get("/health")
                assert r_health.status_code == 200 and r_health.json() == {"status": "ok"}

                with patch("app.main.get_stats", return_value=None):
                    r_stats_404 = client.get("/api/stats/unknown_handle_xyz_404")
                    assert r_stats_404.status_code == 404
                    assert r_stats_404.json() == {"error": "not found"}

                r_tick_401 = client.post("/tick")
                assert r_tick_401.status_code == 401

        print("ALL FRONTEND CHECKS PASSED")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
