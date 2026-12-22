"""The no-login converter must stay cheap and predictable whatever a visitor sends."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import PUBLIC_MAX_JOBS, PUBLIC_MAX_PNG_ROUTES, PUBLIC_RATE_LIMIT_REQUESTS, create_app
from tests.helpers import ARC_HEADER, STOP_A, STOP_B, arc_csv, make_settings, tap

ONE_RIDE = arc_csv(tap("08:58 AM", "exit", STOP_B), tap("08:45 AM", "entry", STOP_A))
EMPTY_MONTH = {"year": 2030, "month": 1, "rides": []}


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(make_settings(tmp_path)), raise_server_exceptions=False)


def _parse(client: TestClient, body: bytes = ONE_RIDE):
    return client.post("/api/public/parse", files={"file": ("a.csv", body, "text/csv")})


def _rides(routes: int) -> dict:
    ride = {"start_time": "2030-01-05T08:00:00", "status": "confirmed"}
    return EMPTY_MONTH | {"rides": [ride | {"route": f"R{i}", "direction": "D"} for i in range(routes)]}


def test_rate_limit_ignores_forged_forwarding_headers(tmp_path: Path):
    client = _client(tmp_path)
    codes = [
        client.post(
            "/api/public/render-png", json=EMPTY_MONTH, headers={"x-forwarded-for": f"10.0.0.{i}"}
        ).status_code
        for i in range(PUBLIC_RATE_LIMIT_REQUESTS + 5)
    ]
    assert codes.count(200) == PUBLIC_RATE_LIMIT_REQUESTS
    assert codes[-1] == 429


def test_image_size_is_bounded(tmp_path: Path):
    client = _client(tmp_path)
    allowed = client.post("/api/public/render-png", json=_rides(PUBLIC_MAX_PNG_ROUTES))
    assert allowed.status_code == 200
    refused = client.post("/api/public/render-png", json=_rides(PUBLIC_MAX_PNG_ROUTES + 1))
    assert refused.status_code == 400


@pytest.mark.parametrize("bad", [{"route": 7}, {"start_time": None}, {"route": "x" * 500}])
def test_malformed_rides_are_a_client_error(tmp_path: Path, bad: dict):
    ride = {"start_time": "2030-01-05T08:00:00", "route": "7"} | bad
    resp = _client(tmp_path).post("/api/public/render-png", json=EMPTY_MONTH | {"rides": [ride]})
    assert resp.status_code == 422


def test_unreadable_csv_is_a_client_error(tmp_path: Path):
    row = "Jan-15-2030,09:20 AM,Usage," + "x" * 140_000 + ",a,b,c,d,,\n"
    for body in ((ARC_HEADER + row).encode(), b"<html></html>"):
        assert _parse(_client(tmp_path), body).status_code == 400


def test_visitors_never_start_a_feed_download(tmp_path: Path):
    settings = make_settings(tmp_path)
    month_ago = time.time() - 30 * 86400
    os.utime(settings.gtfs_cache_dir / "GTFS.zip", (month_ago, month_ago))
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    with patch("app.gtfs.requests.get") as download:
        assert _parse(client).status_code == 200
        (settings.gtfs_cache_dir / "GTFS.zip").unlink()
        assert _parse(client).status_code == 503
    download.assert_not_called()


def test_extra_jobs_are_turned_away_and_slots_are_freed(tmp_path: Path):
    client = _client(tmp_path)
    nested: list[int] = []

    def render_while_busy(payload: dict) -> bytes:
        # Runs inside one job. Start the next from here until the server says it is busy.
        nested.append(client.post("/api/public/render-png", json=EMPTY_MONTH).status_code)
        return b"png"

    with patch("app.main.render_calendar_png", side_effect=render_while_busy):
        assert client.post("/api/public/render-png", json=EMPTY_MONTH).status_code == 200
    assert nested == [503] + [200] * (PUBLIC_MAX_JOBS - 1)

    with patch("app.main.render_calendar_png", side_effect=RuntimeError):
        assert client.post("/api/public/render-png", json=EMPTY_MONTH).status_code == 500
    assert client.post("/api/public/render-png", json=EMPTY_MONTH).status_code == 200
