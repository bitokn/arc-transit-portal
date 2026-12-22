"""Rides imported from the old tool, when their days are fetched from Arc again.

They exist only on the server, so conformance/cases.json does not cover them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.helpers import SHARED_A, SHARED_B, STOP_A, STOP_B, signed_in_client, tap, upload

HEADER = "Route,Direction,Entry Stop,Exit Stop,Start Time,End Time,Duration,Is Guessed\n"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return signed_in_client(tmp_path)


def _import_legacy(client: TestClient, row: str) -> None:
    files = {"file": ("2030_01.csv", (HEADER + row + "\n").encode(), "text/csv")}
    assert client.post("/api/import/legacy", files=files).json()["stats"]["imported"] == 1


def _only_ride(client: TestClient) -> dict[str, Any]:
    rides = client.get("/api/rides?include_deleted=true").json()["rides"]
    assert len(rides) == 1, rides
    return rides[0]


@pytest.mark.parametrize("corrected_end", ["2030-01-15T09:10:00", "2030-01-15T08:50:00"])
def test_a_corrected_exit_is_neither_changed_nor_duplicated(client: TestClient, corrected_end: str):
    _import_legacy(
        client, f"X9,Downtown,{STOP_A},Corrected Stop,2030-01-15T08:45:00,{corrected_end},,False"
    )
    before = _only_ride(client)
    run = upload(client, tap("08:58 AM", "exit", STOP_B), tap("08:45 AM", "entry", STOP_A))
    assert (run["added_count"], run["upgraded_count"], run["skipped_count"]) == (0, 0, 1)
    assert _only_ride(client) == before


def test_an_unknown_exit_is_filled_in_and_the_route_kept(client: TestClient):
    _import_legacy(
        client, f"901,West Edm Mall,{SHARED_A},Unknown,2030-01-15T08:45:00,Unknown,,False"
    )
    assert _only_ride(client)["status"] == "incomplete"
    run = upload(client, tap("08:58 AM", "exit", SHARED_B), tap("08:45 AM", "entry", SHARED_A))
    assert (run["added_count"], run["upgraded_count"]) == (0, 1)
    ride = _only_ride(client)
    assert (ride["route"], ride["exit_stop"], ride["status"]) == ("901", SHARED_B, "confirmed")
    assert ride["duration_seconds"] == 780
