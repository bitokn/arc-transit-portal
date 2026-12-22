"""Unit tests for Google OAuth2 PKCE flow and strict email allowlist enforcement."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_oauth_app(tmp_path: Path):
    settings = Settings(
        app_secret_key="oauth-test-secret",
        base_url="https://transit.example.com",
        host="127.0.0.1",
        port=8080,
        local_tz_name="America/Edmonton",
        data_dir=tmp_path,
        db_path=tmp_path / "oauth.db",
        gtfs_cache_dir=tmp_path / "gtfs_cache",
        google_client_id="fake-client-id",
        google_client_secret="fake-client-secret",
        allowed_google_emails=frozenset({"owner@example.com"}),
        myarc_owner_emails=frozenset({"owner@example.com"}),
        myarc_email="",
        myarc_password="",
        myarc_lockout_cooldown_minutes=30,
        allow_dev_auth=False,
        dev_auth_email="",
    )
    return create_app(settings)


def _mock_httpx_google(*, email: str, email_verified: bool = True):
    token_resp = MagicMock(status_code=200)
    token_resp.json.return_value = {"access_token": "tok_123"}
    info_resp = MagicMock(status_code=200)
    info_resp.json.return_value = {
        "sub": "google-sub-1",
        "email": email,
        "email_verified": email_verified,
        "name": "Owner",
    }

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    fake_client.post = AsyncMock(return_value=token_resp)
    fake_client.get = AsyncMock(return_value=info_resp)
    return fake_client


def test_google_oauth_allows_allowlisted_email(tmp_path: Path):
    app = _make_oauth_app(tmp_path)
    client = TestClient(app, base_url="https://transit.example.com")

    login_resp = client.get("/auth/login", follow_redirects=False)
    assert login_resp.status_code == 302
    loc = urlparse(login_resp.headers["location"])
    assert loc.netloc == "accounts.google.com"
    qs = parse_qs(loc.query)
    state = qs["state"][0]
    assert qs["code_challenge_method"] == ["S256"]

    fake_client = _mock_httpx_google(email="owner@example.com", email_verified=True)
    with patch("app.auth.httpx.AsyncClient", return_value=fake_client):
        cb = client.get(
            f"/auth/callback?code=authcode123&state={state}",
            follow_redirects=False,
        )
    assert cb.status_code == 302
    assert cb.headers["location"] == "/"

    me = client.get("/api/me").json()
    assert me["authenticated"] is True
    assert me["user"]["email"] == "owner@example.com"


def test_google_oauth_blocks_non_allowlisted_email(tmp_path: Path):
    app = _make_oauth_app(tmp_path)
    client = TestClient(app, base_url="https://transit.example.com")

    login_resp = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(login_resp.headers["location"]).query)["state"][0]

    fake_client = _mock_httpx_google(email="stranger@gmail.com", email_verified=True)
    with patch("app.auth.httpx.AsyncClient", return_value=fake_client):
        cb = client.get(
            f"/auth/callback?code=authcode123&state={state}",
            follow_redirects=False,
        )
    assert cb.status_code == 403
    assert "Access Restricted" in cb.text
    assert client.get("/api/me").json()["authenticated"] is False


def test_google_oauth_rejects_state_mismatch(tmp_path: Path):
    app = _make_oauth_app(tmp_path)
    client = TestClient(app, base_url="https://transit.example.com")
    client.get("/auth/login", follow_redirects=False)

    cb = client.get("/auth/callback?code=abc&state=wrong-state", follow_redirects=False)
    assert cb.status_code == 400


def test_S7_a_copied_cookie_stops_working_after_sign_out(tmp_path: Path):
    from tests.helpers import signed_in_client

    client = signed_in_client(tmp_path)
    copied = dict(client.cookies)
    assert client.post("/auth/logout").status_code == 200
    thief = TestClient(client.app, cookies=copied)
    assert thief.get("/api/rides").status_code == 401


def test_S7_pre_upgrade_cookie_without_version_survives_until_sign_out(tmp_path: Path):
    from app.auth import SESSION_COOKIE
    from tests.helpers import OWNER, make_settings

    app = create_app(make_settings(tmp_path))
    user = app.state.db.upsert_user(OWNER)
    legacy_token = app.state.auth.session_signer.dumps({"uid": user["id"], "email": OWNER})
    client = TestClient(app, cookies={SESSION_COOKIE: legacy_token})

    # Before signing out, pre-update cookies without "sv" still work.
    assert client.get("/api/rides").status_code == 200

    # Signing out revokes the legacy cookie too, and signing back in works normally.
    assert client.post("/auth/logout").status_code == 200
    assert (
        TestClient(app, cookies={SESSION_COOKIE: legacy_token}).get("/api/rides").status_code == 401
    )
    assert client.post("/auth/dev-login").status_code == 200
    assert client.get("/api/rides").status_code == 200
