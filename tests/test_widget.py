"""Tests for the ETS Blue transit widget endpoints, auth, payload, and PNG renderer."""

from __future__ import annotations

import datetime as dt
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.helpers import OWNER, STOP_A, make_settings, signed_in_client, tap, upload

ROOT = Path(__file__).parent.parent
FRIEND = "a-friend@example.com"
TOKEN = "a-widget-token-for-tests"


def _build_widget_app(
    tmp_path: Path,
    *,
    widget_token: str = "",
    allow_dev_auth: bool = True,
):
    settings = Settings(
        app_secret_key="widget-test-secret",
        base_url="http://127.0.0.1:8080",
        host="127.0.0.1",
        port=8080,
        local_tz_name="America/Edmonton",
        data_dir=tmp_path,
        db_path=tmp_path / "widget.db",
        gtfs_cache_dir=tmp_path / "gtfs_cache",
        google_client_id="",
        google_client_secret="",
        allowed_google_emails=frozenset({"owner@example.com"}),
        myarc_owner_emails=frozenset({"owner@example.com"}),
        myarc_email="",
        myarc_password="",
        myarc_lockout_cooldown_minutes=30,
        allow_dev_auth=allow_dev_auth,
        dev_auth_email="owner@example.com",
        widget_token=widget_token,
    )
    return create_app(settings)


def _seed_rides(app, today: dt.date) -> int:
    db = app.state.db
    user = db.upsert_user("owner@example.com", display_name="Owner")
    uid = user["id"]

    # Ride today (Capital Line)
    t_start = dt.datetime.combine(today, dt.time(8, 15))
    t_end = t_start + dt.timedelta(minutes=22)
    db.insert_ride(
        uid,
        {
            "raw_entry_stop": "Churchill Station",
            "raw_entry_time": t_start.isoformat(),
            "raw_exit_stop": "Century Park Station",
            "raw_exit_time": t_end.isoformat(),
            "route": "Capital Line",
            "direction": "South",
            "entry_stop": "Churchill Station",
            "exit_stop": "Century Park Station",
            "start_time": t_start.isoformat(),
            "end_time": t_end.isoformat(),
            "duration_seconds": 22 * 60,
            "status": "confirmed",
        },
    )

    # Deleted ride today (must be excluded)
    d_start = dt.datetime.combine(today, dt.time(10, 0))
    d_end = d_start + dt.timedelta(minutes=15)
    db.insert_ride(
        uid,
        {
            "raw_entry_stop": "Corona Station",
            "raw_entry_time": d_start.isoformat(),
            "raw_exit_stop": "Bay Station",
            "raw_exit_time": d_end.isoformat(),
            "route": "Metro Line",
            "direction": "North",
            "entry_stop": "Corona Station",
            "exit_stop": "Bay Station",
            "start_time": d_start.isoformat(),
            "end_time": d_end.isoformat(),
            "duration_seconds": 15 * 60,
            "status": "deleted",
        },
    )

    # Two rides yesterday (same route, opposite directions -> +40% shading check)
    yday = today - dt.timedelta(days=1)
    y1_start = dt.datetime.combine(yday, dt.time(9, 0))
    y1_end = y1_start + dt.timedelta(minutes=18)
    y2_start = dt.datetime.combine(yday, dt.time(17, 30))
    y2_end = y2_start + dt.timedelta(minutes=20)
    db.insert_ride(
        uid,
        {
            "raw_entry_stop": "107 Avenue & 124 Street",
            "raw_entry_time": y1_start.isoformat(),
            "raw_exit_stop": "107 Avenue & 142 Street",
            "raw_exit_time": y1_end.isoformat(),
            "route": "5",
            "direction": "East",
            "entry_stop": "107 Avenue & 124 Street",
            "exit_stop": "107 Avenue & 142 Street",
            "start_time": y1_start.isoformat(),
            "end_time": y1_end.isoformat(),
            "duration_seconds": 18 * 60,
            "status": "confirmed",
        },
    )
    db.insert_ride(
        uid,
        {
            "raw_entry_stop": "107 Avenue & 142 Street",
            "raw_entry_time": y2_start.isoformat(),
            "raw_exit_stop": "107 Avenue & 124 Street",
            "raw_exit_time": y2_end.isoformat(),
            "route": "5",
            "direction": "West",
            "entry_stop": "107 Avenue & 142 Street",
            "exit_stop": "107 Avenue & 124 Street",
            "start_time": y2_start.isoformat(),
            "end_time": y2_end.isoformat(),
            "duration_seconds": 20 * 60,
            "status": "confirmed",
        },
    )
    return uid


def test_widget_disabled_when_token_unset(tmp_path: Path):
    app = _build_widget_app(tmp_path, widget_token="", allow_dev_auth=False)
    client = TestClient(app)

    assert client.get("/api/widget").status_code == 401
    assert client.get("/api/widget?token=anything").status_code == 401
    assert client.get("/api/widget/calendar.png").status_code == 401


def test_widget_token_auth_and_payload(tmp_path: Path):
    app = _build_widget_app(tmp_path, widget_token="secret-widget-tok", allow_dev_auth=False)
    today = app.state.settings.today_local()
    _seed_rides(app, today)
    client = TestClient(app)

    # Wrong token rejected
    assert client.get("/api/widget?token=wrong").status_code == 401
    assert (
        client.get("/api/widget", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )

    # Query token accepted
    resp = client.get("/api/widget?days=5&token=secret-widget-tok")
    assert resp.status_code == 200
    data = resp.json()

    assert data["days"] == 5
    assert data["summary"]["today_rides"] == 1
    assert data["summary"]["today_duration_label"] == "22m"
    assert data["summary"]["week_rides"] == 3
    assert len(data["week_bars"]) == 7
    assert all(0 <= b["height_pct"] <= 100 for b in data["week_bars"])
    assert len(data["calendar_days"]) == 5
    assert len(data["recent_rides"]) == 3
    assert all(r["status"] != "deleted" for r in data["recent_rides"])

    # Opposite directions of route 5 get distinct shaded colors
    yday_entry = next(
        d for d in data["calendar_days"] if d["date"] == (today - dt.timedelta(days=1)).isoformat()
    )
    assert len(yday_entry["rides"]) == 2
    assert yday_entry["rides"][0]["color"] != yday_entry["rides"][1]["color"]

    # Bearer header accepted
    bearer = client.get(
        "/api/widget?days=3",
        headers={"Authorization": "Bearer secret-widget-tok"},
    )
    assert bearer.status_code == 200
    assert len(bearer.json()["calendar_days"]) == 3

    # PNG renderer returns valid PNG
    png_resp = client.get("/api/widget/calendar.png?days=5&token=secret-widget-tok")
    assert png_resp.status_code == 200
    assert png_resp.headers["content-type"] == "image/png"
    assert png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_widget_cookie_auth_and_html(tmp_path: Path):
    app = _build_widget_app(tmp_path, widget_token="", allow_dev_auth=True)
    today = app.state.settings.today_local()
    _seed_rides(app, today)
    client = TestClient(app)

    # HTML page loads
    page = client.get("/widget")
    assert page.status_code == 200
    assert "#003DA5" in page.text
    assert "KWGT" in page.text

    # Session cookie unlocks API without WIDGET_TOKEN
    assert client.post("/auth/dev-login").status_code == 200
    resp = client.get("/api/widget?days=4")
    assert resp.status_code == 200
    assert len(resp.json()["calendar_days"]) == 4

    png_resp = client.get("/api/widget/calendar.png?days=3")
    assert png_resp.status_code == 200
    assert png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_the_token_never_reaches_the_server_log(tmp_path: Path):
    """Uses the start command from the systemd unit, so it logs what the real server logs."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    unit = (ROOT / "deploy/bus-tracker.service").read_text(encoding="utf-8")
    arguments = re.search(r"^ExecStart=\S+/uvicorn (.+)$", unit, re.MULTILINE).group(1)
    env = os.environ | {
        "BASE_URL": f"http://127.0.0.1:{port}",
        "DATA_DIR": str(tmp_path),
        "GTFS_CACHE_DIR": str(tmp_path),
        "ALLOW_DEV_AUTH": "true",
        "DEV_AUTH_EMAIL": OWNER,
        "MYARC_OWNER_EMAILS": OWNER,
        "MYARC_EMAIL": "",
        "MYARC_PASSWORD": "",
        "WIDGET_TOKEN": TOKEN,
    }
    log = tmp_path / "server.log"
    with log.open("wb") as output:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", *arguments.replace("8080", port).split()],
            cwd=ROOT,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        waits_for_start = httpx.HTTPTransport(retries=6)
        with httpx.Client(base_url=env["BASE_URL"], transport=waits_for_start) as http:
            assert http.post("/auth/dev-login").status_code == 200
            http.cookies.clear()
            assert http.get(f"/api/widget?days=3&token={TOKEN}").status_code == 200
            assert http.get(f"/api/widget/calendar.png?token={TOKEN}").status_code == 200
    finally:
        server.kill()
        server.wait()
    logged = log.read_text(encoding="utf-8")
    assert "GET /api/widget?days=3&token=***" in logged
    assert TOKEN not in logged


@pytest.mark.parametrize("owners", [frozenset({OWNER}), frozenset()])
def test_the_token_never_shows_someone_elses_rides(tmp_path: Path, owners: frozenset[str]):
    both = {"allowed_google_emails": frozenset({OWNER, FRIEND}), "myarc_owner_emails": owners}
    friend = signed_in_client(tmp_path, dev_auth_email=FRIEND, **both)
    upload(friend, tap("08:45 AM", "entry", STOP_A))

    settings = make_settings(tmp_path, widget_token=TOKEN, allow_dev_auth=False, **both)
    resp = TestClient(create_app(settings)).get(f"/api/widget?token={TOKEN}")
    assert resp.status_code == 404
    assert STOP_A not in resp.text
