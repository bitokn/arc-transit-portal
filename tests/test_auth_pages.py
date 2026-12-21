"""The sign-in error pages must never treat outside text as markup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.helpers import make_settings
from tests.test_auth_oauth import _mock_httpx_google


@pytest.mark.parametrize(
    "error",
    [
        "<script>alert(1)</script>",
        "</p><img src=x onerror=alert(1)>",
        "Your account is locked. Call 555-0100",
    ],
)
def test_callback_never_echoes_attacker_text(tmp_path: Path, error: str):
    client = TestClient(create_app(make_settings(tmp_path)))
    resp = client.get("/auth/callback", params={"error": error})
    assert resp.status_code == 400
    assert error not in resp.text
    assert "<script" not in resp.text and "<img" not in resp.text


def test_callback_shows_real_oauth_error_codes(tmp_path: Path):
    client = TestClient(create_app(make_settings(tmp_path)))
    resp = client.get("/auth/callback", params={"error": "access_denied"})
    assert resp.status_code == 400
    assert "access_denied" in resp.text


def test_access_restricted_page_escapes_the_address(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        base_url="https://transit.example.com",
        google_client_id="id",
        google_client_secret="secret",
        allow_dev_auth=False,
    )
    client = TestClient(create_app(settings), base_url="https://transit.example.com")
    login = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]

    google = _mock_httpx_google(email='"<img src=x onerror=alert(1)>"@example.net')
    with patch("app.auth.httpx.AsyncClient", return_value=google):
        resp = client.get(f"/auth/callback?code=c&state={state}", follow_redirects=False)

    assert resp.status_code == 403
    assert "Access Restricted" in resp.text
    assert "<img" not in resp.text
