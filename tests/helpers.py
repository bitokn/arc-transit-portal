"""Shared builders for tests: settings, Arc CSV rows and a signed-in client."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.gtfs_fixture import write_fake_gtfs_zip

ARC_HEADER = "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
OWNER = "owner@example.com"

# Stops from tests/gtfs_fixture.py: route 5 serves the first pair, 7 and 901 share the second.
STOP_A = "124 Street & 109A Avenue"
STOP_B = "107 Street & Jasper Avenue"
SHARED_A = "107 Avenue & 124 Street"
SHARED_B = "107 Avenue & 142 Street"

_DESCRIPTIONS = {
    "entry": "Pass Use On Entry",
    "exit": "Pass Use On Exit",
    "missing": "Pass Missing Tap Fare",
}


def tap(
    time: str, kind: str, stop: str, *, day: str = "Jan-15-2030", service: str = "ETS Local"
) -> str:
    """One Arc CSV row. Rows go newest first, as myarc.ca exports them."""
    return f"{day},{time},Usage,{_DESCRIPTIONS[kind]},{stop},ETS,{service},Pass,,\n"


def arc_csv(*rows: str) -> bytes:
    return (ARC_HEADER + "".join(rows)).encode("utf-8")


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    cache_dir = tmp_path / "gtfs_cache"
    write_fake_gtfs_zip(cache_dir / "GTFS.zip")
    values: dict[str, Any] = {
        "app_secret_key": "test-secret-key",
        "base_url": "http://127.0.0.1:8080",
        "host": "127.0.0.1",
        "port": 8080,
        "local_tz_name": "America/Edmonton",
        "data_dir": tmp_path,
        "db_path": tmp_path / "test.db",
        "gtfs_cache_dir": cache_dir,
        "google_client_id": "",
        "google_client_secret": "",
        "allowed_google_emails": frozenset({OWNER}),
        "myarc_owner_emails": frozenset({OWNER}),
        "myarc_email": "",
        "myarc_password": "",
        "myarc_lockout_cooldown_minutes": 30,
        "allow_dev_auth": True,
        "dev_auth_email": OWNER,
    }
    values.update(overrides)
    return Settings(**values)


def signed_in_client(tmp_path: Path, **overrides: Any) -> TestClient:
    client = TestClient(
        create_app(make_settings(tmp_path, **overrides)), raise_server_exceptions=False
    )
    assert client.post("/auth/dev-login").status_code == 200
    return client


def upload(client: TestClient, *rows: str) -> dict[str, Any]:
    resp = client.post("/api/sync/upload", files={"file": ("arc.csv", arc_csv(*rows), "text/csv")})
    assert resp.status_code == 200, resp.text
    return resp.json()["run"]
