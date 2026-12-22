"""Edits through the API and corrections.csv. The rules themselves: conformance/cases.json."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from tests.helpers import OWNER, STOP_A, STOP_B, signed_in_client, tap, upload

CORRECTIONS_HEADER = (
    "match_entry_stop,match_start_time,route,direction,"
    "entry_stop,exit_stop,start_time,end_time,note\n"
)


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return signed_in_client(tmp_path)


def _only_ride(client: TestClient) -> dict[str, Any]:
    (ride,) = client.get("/api/rides").json()["rides"]
    return ride


RIDE = (tap("08:58 AM", "exit", STOP_B), tap("08:45 AM", "entry", STOP_A))
PAGES = [
    "/api/overview",
    "/api/queue",
    "/api/rides",
    "/api/rides/text",
    "/api/calendar/2030/1",
    "/api/export/png/2030/1",
    "/api/export/csv",
    "/api/widget",
    "/api/widget/calendar.png",
]


def _add_ride(client: TestClient, exit_stop: str = STOP_B) -> dict[str, Any]:
    upload(client, tap("08:58 AM", "exit", exit_stop), tap("08:45 AM", "entry", STOP_A))
    return _only_ride(client)


def test_a_refused_edit_says_why_in_words(client: TestClient):
    ride = _add_ride(client)
    resp = client.patch(f"/api/rides/{ride['id']}", json={"end_time": "2030-01-15T08:00"})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "The end time is before the start time."
    assert _only_ride(client) == ride


def test_a_time_that_the_old_version_should_not_have_saved(client: TestClient, tmp_path: Path):
    upload(client, tap("08:45 AM", "entry", STOP_A))
    ride = _only_ride(client)
    with Database(tmp_path / "test.db").connection() as conn:
        conn.execute(
            "UPDATE rides SET start_time = '2030-01-15T08:45:00-07:00', is_manually_edited = 1"
        )

    for path in PAGES:
        assert client.get(path).status_code == 200, path
    # Its exit tap must not make the whole import fail.
    assert upload(client, *RIDE)["status"] == "ok"
    for path in PAGES:
        assert client.get(path).status_code == 200, path

    url = f"/api/rides/{ride['id']}"
    refused = client.patch(url, json={"note": "x"})
    assert refused.status_code == 422
    assert "start time" in refused.json()["detail"]
    fixed = client.patch(url, json={"start_time": "2030-01-15 08:45"})
    assert fixed.json()["ride"]["duration_seconds"] == 780


def test_a_mistyped_year_does_not_lock_the_owner_out(client: TestClient, tmp_path: Path):
    ride = _add_ride(client)
    edit = {"start_time": "2062-01-15T08:45:00", "end_time": "2062-01-15T08:58:00"}
    assert client.patch(f"/api/rides/{ride['id']}", json=edit).status_code == 200

    # The page still loads, and the next fetch starts from the day Arc recorded.
    assert client.get("/api/overview").status_code == 200
    db = Database(tmp_path / "test.db")
    assert db.latest_ride_date(db.get_user_by_email(OWNER)["id"]).isoformat() == "2030-01-15"


def _import_corrections(client: TestClient, *rows: str) -> dict[str, Any]:
    text = CORRECTIONS_HEADER + "".join(f"{row}\n" for row in rows)
    files = {"file": ("corrections.csv", text.encode(), "text/csv")}
    resp = client.post("/api/import/legacy", files=files)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_a_correction_with_only_a_note_does_not_confirm_a_ride(client: TestClient):
    _add_ride(client, exit_stop="Nowhere Road")
    _import_corrections(client, f"{STOP_A},2030-01-15 08:45,,,,,,,ask the driver")
    ride = _only_ride(client)
    assert (ride["note"], ride["status"]) == ("ask the driver", "needs_review")


def test_a_correction_that_cannot_be_used_is_reported_and_the_rest_applied(client: TestClient):
    _add_ride(client)
    result = _import_corrections(
        client,
        f"{STOP_A},2030-01-15 08:45,,,,,,2030-01-15 08:00,",
        f"{STOP_A},2030-01-15 08:45,X9,Downtown,,,,2030-01-15 09:10,",
    )
    assert result["stats"]["corrections_applied"] == 1
    assert (
        "Skipped: Line 2: The end time is before the start time." in result["run"]["summary_text"]
    )
    ride = _only_ride(client)
    assert (ride["route"], ride["end_time"]) == ("X9", "2030-01-15T09:10:00")


def test_an_edit_uses_the_saved_timetable_and_never_waits_for_a_download(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    upload(client, tap("08:45 AM", "entry", STOP_A))
    ride = _only_ride(client)
    long_ago = 1_000_000_000  # old enough that a sync would fetch a new timetable
    os.utime(tmp_path / "gtfs_cache" / "GTFS.zip", (long_ago, long_ago))

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an edit asked the network")

    monkeypatch.setattr("app.gtfs.requests.get", refuse)
    changes = {"exit_stop": STOP_B, "status": "confirmed"}
    resp = client.patch(f"/api/rides/{ride['id']}", json=changes)
    assert resp.json()["ride"]["route"] == "5"


def test_an_edit_without_any_timetable_keeps_the_answer_and_the_question(
    client: TestClient, tmp_path: Path
):
    upload(client, tap("08:45 AM", "entry", STOP_A))
    ride = _only_ride(client)
    cache = tmp_path / "gtfs_cache"
    for name in ("GTFS.zip", "bus_patterns.json", "history"):
        (cache / name).rename(cache / f"{name}.gone")

    changes = {"exit_stop": STOP_B, "status": "confirmed"}
    resp = client.patch(f"/api/rides/{ride['id']}", json=changes)
    assert resp.status_code == 200
    ride = _only_ride(client)
    assert (ride["exit_stop"], ride["route"]) == (STOP_B, None)
    assert ride["status"] == "needs_review"


def test_the_choices_for_a_ride_fit_its_other_stop(client: TestClient):
    upload(client, tap("08:45 AM", "entry", STOP_A))
    ride = _only_ride(client)
    choices = client.get(f"/api/rides/{ride['id']}/choices").json()
    assert STOP_B in choices["exit_stops"]
    assert STOP_A not in choices["exit_stops"]
    assert choices["entry_stops"] == []
    assert {"route": "5", "direction": "Coliseum"} in choices["routes"]
    assert not any("Line" in choice["route"] for choice in choices["routes"])  # it was a bus

    client.patch(f"/api/rides/{ride['id']}", json={"exit_stop": STOP_B})
    choices = client.get(f"/api/rides/{ride['id']}/choices").json()
    assert STOP_A in choices["entry_stops"]


def test_the_choices_for_a_ride_are_private(client: TestClient):
    ride = _add_ride(client)
    assert client.get(f"/api/rides/{ride['id'] + 1}/choices").status_code == 404
    client.post("/auth/logout")
    assert client.get(f"/api/rides/{ride['id']}/choices").status_code == 401
