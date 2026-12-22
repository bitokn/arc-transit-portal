"""End-to-end FastAPI tests for auth allowlist, upload sync, disambiguation, and exports."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.gtfs_fixture import write_fake_gtfs_zip


def _build_test_app(tmp_path: Path, *, allow_dev_auth: bool = True):
    cache_dir = tmp_path / "gtfs_cache"
    write_fake_gtfs_zip(cache_dir / "GTFS.zip")
    settings = Settings(
        app_secret_key="super-secret-test-key",
        base_url="http://127.0.0.1:8080",
        host="127.0.0.1",
        port=8080,
        local_tz_name="America/Edmonton",
        data_dir=tmp_path,
        db_path=tmp_path / "api.db",
        gtfs_cache_dir=cache_dir,
        google_client_id="",
        google_client_secret="",
        allowed_google_emails=frozenset({"owner@example.com"}),
        myarc_owner_emails=frozenset({"owner@example.com"}),
        myarc_email="",
        myarc_password="",
        myarc_lockout_cooldown_minutes=30,
        allow_dev_auth=allow_dev_auth,
        dev_auth_email="owner@example.com",
    )
    return create_app(settings)


def test_unauthenticated_requests_blocked(tmp_path: Path):
    app = _build_test_app(tmp_path, allow_dev_auth=False)
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    assert client.get("/api/overview").status_code == 401
    assert client.get("/api/rides").status_code == 401
    assert client.post("/auth/dev-login").status_code == 403


def test_full_portal_workflow(tmp_path: Path):
    app = _build_test_app(tmp_path, allow_dev_auth=True)
    client = TestClient(app)

    # Dev sign-in sets session cookie
    assert client.post("/auth/dev-login").status_code == 200
    me = client.get("/api/me").json()
    assert me["authenticated"] is True
    assert me["user"]["email"] == "owner@example.com"

    # Upload an Arc CSV containing one unambiguous ride (5) and one ambiguous ride (7 vs 901)
    arc_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,09:20 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:05 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")

    res = client.post(
        "/api/sync/upload",
        files={"file": ("arc_sample.csv", arc_csv, "text/csv")},
    )
    assert res.status_code == 200
    run = res.json()["run"]
    assert run["added_count"] == 2
    assert run["disambiguate_count"] == 1

    # Queue should hold the ambiguous ride
    queue = client.get("/api/queue").json()["rides"]
    assert len(queue) == 1
    ambig_id = queue[0]["id"]

    # Disambiguate it as Route 7 (West Edm Mall)
    dis = client.post(
        f"/api/rides/{ambig_id}/disambiguate",
        json={"route": "7", "direction": "West Edm Mall"},
    )
    assert dis.status_code == 200
    assert dis.json()["ride"]["status"] == "confirmed"
    assert client.get("/api/queue").json()["rides"] == []

    # Check calendar JSON, PNG export, CSV export, and plain-text output
    cal = client.get("/api/calendar/2030/1").json()
    assert cal["total_rides"] == 2

    png_resp = client.get("/api/export/png/2030/1")
    assert png_resp.status_code == 200
    assert png_resp.headers["content-type"] == "image/png"
    assert png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

    csv_resp = client.get("/api/export/csv?month=2030-01")
    assert csv_resp.status_code == 200
    assert "124 Street & 109A Avenue" in csv_resp.text

    txt_resp = client.get("/api/rides/text?month=2030-01")
    assert txt_resp.status_code == 200
    assert "7 West Edm Mall" in txt_resp.text

    # Patch + Soft-delete + Restore
    patch_resp = client.patch(f"/api/rides/{ambig_id}", json={"note": "Checked bus photo"})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["ride"]["note"] == "Checked bus photo"

    del_resp = client.delete(f"/api/rides/{ambig_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["ride"]["status"] == "deleted"

    rest_resp = client.post(f"/api/rides/{ambig_id}/restore")
    assert rest_resp.status_code == 200
    assert rest_resp.json()["ride"]["status"] == "confirmed"


def test_apply_suggestion_rejects_empty_and_overflowing_start_time(tmp_path: Path):
    app = _build_test_app(tmp_path, allow_dev_auth=True)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/auth/dev-login").status_code == 200
    db = app.state.db
    user = db.get_user_by_email("owner@example.com")
    suggestion = {
        "route": "5",
        "direction": "Coliseum",
        "exit_stop": "107 Street & Jasper Avenue",
        "duration_seconds": 780,
    }

    for bad_start in ("", "9999-12-31T23:55:00"):
        ride = db.insert_ride(
            user["id"],
            {
                "raw_entry_stop": "124 Street & 109A Avenue",
                "raw_entry_time": bad_start or "2030-01-15T08:45:00",
                "entry_stop": "124 Street & 109A Avenue",
                "start_time": bad_start,
                "status": "incomplete",
                "review_reason": "missing_exit_tap",
                "suggested_exit": suggestion,
            },
        )
        resp = client.post(f"/api/rides/{ride['id']}/apply-suggestion")
        assert resp.status_code == 422, (bad_start, resp.text)
        assert "start time" in resp.json()["detail"].lower()

