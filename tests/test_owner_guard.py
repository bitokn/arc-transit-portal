"""Only the owner may use the myarc.ca login; other signed-in users may not."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.gtfs_fixture import write_fake_gtfs_zip


def _build_multi_user_app(tmp_path: Path):
    cache_dir = tmp_path / "gtfs_cache"
    write_fake_gtfs_zip(cache_dir / "GTFS.zip")
    settings = Settings(
        app_secret_key="test-secret-key",
        base_url="http://127.0.0.1:8080",
        host="127.0.0.1",
        port=8080,
        local_tz_name="America/Edmonton",
        data_dir=tmp_path,
        db_path=tmp_path / "multi.db",
        gtfs_cache_dir=cache_dir,
        google_client_id="",
        google_client_secret="",
        allowed_google_emails=frozenset({"owner@example.com", "friend@example.com"}),
        myarc_owner_emails=frozenset({"owner@example.com"}),
        myarc_email="secret-owner@myarc.ca",
        myarc_password="secret-password",
        myarc_lockout_cooldown_minutes=30,
        allow_dev_auth=True,
        dev_auth_email="friend@example.com",
    )
    return create_app(settings)


def test_non_owner_cannot_trigger_myarc_fetch_or_cooldown_reset(tmp_path: Path):
    app = _build_multi_user_app(tmp_path)
    client = TestClient(app)

    # Sign in as friend@example.com (allowed to use app, but NOT in myarc_owner_emails)
    assert client.post("/auth/dev-login").status_code == 200

    me = client.get("/api/me").json()
    assert me["authenticated"] is True
    assert me["can_fetch_myarc"] is False
    assert me["myarc_configured"] is False

    ov = client.get("/api/overview").json()
    assert ov["can_fetch_myarc"] is False
    assert ov["myarc_configured"] is False

    # Friend must get 403 on server-side myarc fetch and cooldown reset
    fetch_resp = client.post("/api/sync/fetch", json={})
    assert fetch_resp.status_code == 403

    reset_resp = client.post("/api/sync/reset-cooldown")
    assert reset_resp.status_code == 403
