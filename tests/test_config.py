"""Unsafe configurations must stop the app at startup instead of running open."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from app.auth import SESSION_COOKIE
from app.config import PUBLISHED_PLACEHOLDER_SECRET, ConfigError, load_settings
from app.main import create_app
from tests.helpers import OWNER, make_settings

GOOD_SECRET = "k" * 48
PUBLIC = "https://transit.example.com"
FRIEND = "friend@example.com"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Sets environment variables on a clean slate, ignoring any real .env file."""
    names = ("APP_SECRET_KEY", "BASE_URL", "ALLOW_DEV_AUTH", "MYARC_OWNER_EMAILS", "WIDGET_TOKEN")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    def load(**values: str):
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        return load_settings(tmp_path / "no-such.env")

    return load


@pytest.mark.parametrize("secret", ["", "short", PUBLISHED_PLACEHOLDER_SECRET])
def test_public_portal_needs_a_private_secret(env, secret: str):
    with pytest.raises(ConfigError, match="APP_SECRET_KEY"):
        env(BASE_URL=PUBLIC, APP_SECRET_KEY=secret)


def test_public_portal_refuses_dev_sign_in(env):
    with pytest.raises(ConfigError, match="ALLOW_DEV_AUTH"):
        env(BASE_URL=PUBLIC, APP_SECRET_KEY=GOOD_SECRET, ALLOW_DEV_AUTH="true")


def test_public_portal_refuses_a_widget_token_that_can_be_guessed(env):
    with pytest.raises(ConfigError, match="WIDGET_TOKEN"):
        env(BASE_URL=PUBLIC, APP_SECRET_KEY=GOOD_SECRET, WIDGET_TOKEN="transit")


def test_safe_public_config_loads(env):
    assert env(BASE_URL=PUBLIC, APP_SECRET_KEY=GOOD_SECRET).app_secret_key == GOOD_SECRET


@pytest.mark.parametrize(
    "base_url", ["http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080"]
)
def test_local_run_needs_no_setup_and_never_uses_the_published_secret(env, base_url: str):
    settings = env(
        BASE_URL=base_url, APP_SECRET_KEY=PUBLISHED_PLACEHOLDER_SECRET, ALLOW_DEV_AUTH="true"
    )
    assert settings.allow_dev_auth is True
    assert settings.app_secret_key != PUBLISHED_PLACEHOLDER_SECRET
    assert len(settings.app_secret_key) >= 32


def test_lookalike_host_is_not_local(env):
    with pytest.raises(ConfigError):
        env(BASE_URL="https://localhost.example.com", APP_SECRET_KEY="short")


def test_env_example_works_unedited_and_contains_no_secret(env):
    example = dotenv_values(Path(__file__).parent.parent / ".env.example")
    assert example["APP_SECRET_KEY"] == ""
    settings = env(**{name: value or "" for name, value in example.items() if name != "DATA_DIR"})
    assert settings.allow_dev_auth is False


def _client_for(app, email: str) -> TestClient:
    user = app.state.db.upsert_user(email)
    client = TestClient(app)
    token = app.state.auth.session_signer.dumps({"uid": user["id"], "email": email})
    client.cookies.set(SESSION_COOKIE, token)
    return client


def test_nobody_may_fetch_until_an_owner_is_listed(tmp_path: Path):
    app = create_app(
        make_settings(
            tmp_path,
            allowed_google_emails=frozenset({OWNER, FRIEND}),
            myarc_owner_emails=frozenset(),
            myarc_email="card@example.com",
            myarc_password="pw",
            allow_dev_auth=False,
        )
    )
    with patch("app.main.run_arc_fetch_sync") as fetch:
        for email in (OWNER, FRIEND):
            client = _client_for(app, email)
            assert client.get("/api/me").json()["can_fetch_myarc"] is False
            assert client.post("/api/sync/fetch", json={}).status_code == 403
    fetch.assert_not_called()


def test_dev_sign_in_never_works_through_a_proxy(tmp_path: Path):
    """A local .env pushed to the server says BASE_URL=127.0.0.1, so the startup check passes."""
    client = TestClient(create_app(make_settings(tmp_path, allow_dev_auth=True)))
    resp = client.post("/auth/dev-login", headers={"x-forwarded-for": "203.0.113.9"})
    assert resp.status_code == 403
    assert client.post("/auth/dev-login").status_code == 200


def test_dev_sign_in_does_not_keep_removed_accounts_alive(tmp_path: Path):
    app = create_app(make_settings(tmp_path, allow_dev_auth=True))
    assert _client_for(app, OWNER).get("/api/rides").status_code == 200
    assert _client_for(app, "removed@example.com").get("/api/rides").status_code == 401
