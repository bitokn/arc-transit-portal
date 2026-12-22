"""Browser defense-in-depth headers, disabled API explorer, and zero third-party asset loads (S8)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.helpers import make_settings

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"


@pytest.mark.parametrize("path", ["/", "/widget", "/api/me"])
def test_S8_the_browser_blocks_foreign_scripts_and_frames(tmp_path: Path, path: str):
    headers = TestClient(create_app(make_settings(tmp_path))).get(path).headers
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") in {"no-referrer", "same-origin"}
    parts = [part.split() for part in headers.get("content-security-policy", "").split(";")]
    policy = {part[0]: set(part[1:]) for part in parts if part}
    scripts = policy.get("script-src") or policy.get("default-src") or {"*"}
    assert "'unsafe-inline'" not in scripts and all(source.startswith("'") for source in scripts)
    assert policy.get("frame-ancestors") in ({"'none'"}, {"'self'"})


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_S8_no_public_api_explorer(tmp_path: Path, path: str):
    """FastAPI serves these by default, with scripts from a third-party CDN."""
    assert TestClient(create_app(make_settings(tmp_path))).get(path).status_code == 404


def test_S8_hsts_set_only_when_base_url_is_https(tmp_path: Path):
    http_headers = TestClient(create_app(make_settings(tmp_path))).get("/health").headers
    assert "strict-transport-security" not in http_headers

    https_settings = make_settings(
        tmp_path,
        base_url="https://transit.example.com",
        app_secret_key="k" * 48,
        allow_dev_auth=False,
    )
    https_headers = TestClient(create_app(https_settings)).get("/health").headers
    assert "max-age=" in https_headers.get("strict-transport-security", "")


def test_S8_server_pages_have_no_inline_scripts_or_external_assets(tmp_path: Path):
    for name in ("index.html", "widget.html"):
        html = (STATIC_DIR / name).read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), f"Inline script in {name}"
        tags = re.findall(r"<(?:link|script|img|iframe|source)\b[^>]*>", html)
        external = [t for t in tags if re.search(r'(?:href|src|srcset)="(?:https?:)?//', t)]
        assert external == [], f"External asset in {name}: {external}"

    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    assert not re.search(r'url\(["\']?(?:https?:)?//|@import', css)

    client = TestClient(create_app(make_settings(tmp_path)))
    assert client.get("/static/widget.js").status_code == 200
    assert client.get("/static/fonts/inter-latin-wght-normal.woff2").status_code == 200
    assert client.get("/static/fonts/jetbrains-mono-latin-wght-normal.woff2").status_code == 200
