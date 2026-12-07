"""Tests for public zero-login /try converter and owner-only myarc.ca security guard."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import PUBLIC_MAX_UPLOAD_BYTES, create_app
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


def test_public_try_parse_and_render_png_without_login_or_db_writes(tmp_path: Path):
    app = _build_multi_user_app(tmp_path)
    client = TestClient(app)

    # Zero cookies / no login required for /try
    page = client.get("/try")
    assert page.status_code == 200
    assert "Arc CSV Converter" in page.text

    # Private APIs remain strictly blocked without login
    assert client.get("/api/rides").status_code == 401

    arc_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,09:20 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:05 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")

    parse_resp = client.post(
        "/api/public/parse",
        files={"file": ("friend_arc.csv", arc_csv, "text/csv")},
    )
    assert parse_resp.status_code == 200
    data = parse_resp.json()
    assert data["counts"]["total"] == 2
    assert data["counts"]["disambiguate"] == 1
    assert data["rides"][0]["route"] == "5"
    assert data["rides"][1]["status"] == "needs_disambiguation"

    # Confirm nothing was written into SQLite
    with app.state.db.connection() as conn:
        ride_count = conn.execute("SELECT COUNT(*) FROM rides").fetchone()[0]
        run_count = conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0]
    assert ride_count == 0
    assert run_count == 0

    # Render PNG from public rides
    png_resp = client.post(
        "/api/public/render-png",
        json={"year": 2030, "month": 1, "rides": data["rides"]},
    )
    assert png_resp.status_code == 200
    assert png_resp.headers["content-type"] == "image/png"
    assert png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_public_parse_rejects_oversized_upload(tmp_path: Path):
    app = _build_multi_user_app(tmp_path)
    client = TestClient(app)

    huge = b"a" * (PUBLIC_MAX_UPLOAD_BYTES + 10)
    resp = client.post(
        "/api/public/parse",
        files={"file": ("huge.csv", huge, "text/csv")},
    )
    assert resp.status_code == 413
