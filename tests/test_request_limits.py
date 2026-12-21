"""Request bodies are capped before they are read, and imports never freeze or corrupt anything."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import gtfs
from app.db import Database
from app.limits import FORM_OVERHEAD_BYTES, MAX_UPLOAD_BYTES, MEGABYTE
from app.main import create_app
from app.sync_service import ingest_arc_csv
from tests.helpers import (
    ARC_HEADER,
    OWNER,
    STOP_A,
    STOP_B,
    arc_csv,
    make_settings,
    signed_in_client,
    tap,
)

UPLOAD_PATHS = ["/api/sync/upload", "/api/import/legacy", "/api/public/parse"]
FORM_HEAD = b'--BB\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
FORM_TYPE = "multipart/form-data; boundary=BB"
ONE_RIDE = (tap("08:58 AM", "exit", STOP_B), tap("08:45 AM", "entry", STOP_A))


@pytest.mark.parametrize("path", UPLOAD_PATHS)
def test_declared_oversize_is_refused(tmp_path: Path, path: str):
    client = TestClient(create_app(make_settings(tmp_path)))
    resp = client.post(path, files={"file": ("a.csv", b"a" * (6 * MEGABYTE), "text/csv")})
    assert resp.status_code == 413


@pytest.mark.parametrize("path", UPLOAD_PATHS)
def test_streamed_upload_stops_at_the_limit(tmp_path: Path, path: str):
    """No Content-Length, no login, 300 MB on offer: the server must stop pulling early."""
    app = create_app(make_settings(tmp_path))
    pulled = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal pulled
        body = FORM_HEAD if pulled == 0 else b"a" * MEGABYTE
        pulled += len(body)
        return {"type": "http.request", "body": body, "more_body": pulled < 300 * MEGABYTE}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", FORM_TYPE.encode())],
        "client": ("203.0.113.9", 1),
        "server": ("127.0.0.1", 8080),
    }
    asyncio.run(app(scope, receive, send))

    assert sent[0]["status"] == 413
    assert pulled <= MAX_UPLOAD_BYTES + FORM_OVERHEAD_BYTES + 2 * MEGABYTE


def test_large_json_is_refused(tmp_path: Path):
    client = TestClient(create_app(make_settings(tmp_path)))
    body = {"year": 2030, "month": 1, "rides": [{"note": "a" * (2 * MEGABYTE)}]}
    assert client.post("/api/public/render-png", json=body).status_code == 413


def test_upload_just_under_the_limit_is_accepted(tmp_path: Path):
    client = signed_in_client(tmp_path)
    other_row = b"Jan-15-2030,08:45 AM,Load,Autoload,,ETS,,Pass,5.00,5.00\n"
    head = arc_csv(*ONE_RIDE)
    body = head + other_row * ((MAX_UPLOAD_BYTES - len(head)) // len(other_row))
    resp = client.post("/api/sync/upload", files={"file": ("a.csv", body, "text/csv")})
    assert resp.status_code == 200
    assert resp.json()["run"]["added_count"] == 1


def test_server_answers_while_an_import_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = create_app(make_settings(tmp_path))
    started = threading.Event()

    def slow_ingest(*args, **kwargs):
        started.set()
        time.sleep(1.0)
        return {"status": "ok"}

    monkeypatch.setattr("app.main.ingest_arc_csv", slow_ingest)

    async def scenario() -> tuple[bool, int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            await client.post("/auth/dev-login")
            files = {"file": ("a.csv", ARC_HEADER.encode(), "text/csv")}
            upload = asyncio.create_task(client.post("/api/sync/upload", files=files))
            while not started.is_set():
                await asyncio.sleep(0.01)
            health = await client.get("/health")
            answered_first = not upload.done()
            await upload
            return answered_first, health.status_code

    assert asyncio.run(scenario()) == (True, 200)


def _sync_twice_at_once(tmp_path: Path) -> tuple[list[dict], int]:
    """Returns both runs and the number of rides recorded."""
    settings = make_settings(tmp_path)
    db = Database(settings.db_path)
    user_id = db.upsert_user(OWNER)["id"]
    runs: list[dict] = []

    def sync() -> None:
        runs.append(
            ingest_arc_csv(
                db, settings, user_id, arc_csv(*ONE_RIDE), trigger_type="t", source_name="a.csv"
            )
        )

    threads = [threading.Thread(target=sync) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return runs, len(db.list_rides(user_id))


def _slowed(function):
    def slow(*args, **kwargs):
        time.sleep(0.2)  # time for the other sync to catch up, unless it has to wait
        return function(*args, **kwargs)

    return slow


def test_two_syncs_at_once_record_each_ride_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(Database, "insert_ride", _slowed(Database.insert_ride))
    runs, ride_count = _sync_twice_at_once(tmp_path)
    assert [run["status"] for run in runs] == ["ok", "ok"]
    assert sorted(run["added_count"] for run in runs) == [0, 1]
    assert ride_count == 1


def test_two_syncs_at_once_build_the_timetable_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    builds: list[Path] = []
    build = _slowed(gtfs.build_patterns_data)

    def counted_build(zip_path: Path) -> dict:
        builds.append(zip_path)
        return build(zip_path)

    monkeypatch.setattr(gtfs, "build_patterns_data", counted_build)
    runs, _ = _sync_twice_at_once(tmp_path)
    assert [run["status"] for run in runs] == ["ok", "ok"]
    assert len(builds) == 1
