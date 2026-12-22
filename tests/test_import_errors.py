"""Imports that are refused, and what the person is told. The rules: conformance/cases.json."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tests.helpers import SHARED_A, SHARED_B, STOP_A, arc_csv, signed_in_client, tap, upload

UNREADABLE = [
    (b"<html><p>Please log in</p></html>", "it needs the columns Date, Time, Description"),
    (
        arc_csv(tap("08:45 AM", "entry", STOP_A), tap("08:58", "exit", STOP_A, day="2030-01-14")),
        'Line 3: cannot read the date "2030-01-14 08:58".',
    ),
]


@pytest.mark.parametrize(("content", "message"), UNREADABLE)
def test_an_unreadable_export_is_refused_in_plain_words(
    tmp_path: Path, content: bytes, message: str
):
    client = signed_in_client(tmp_path)
    files = {"file": ("arc.csv", content, "text/csv")}
    run = client.post("/api/sync/upload", files=files).json()["run"]
    assert run["status"] == "error"
    assert message in run["summary_text"]
    assert client.get("/api/rides").json()["rides"] == []


def test_choices_made_at_the_same_moment_are_all_kept(tmp_path: Path):
    """Each choice also ranks the rides that still wait, which must not undo another choice."""
    client = signed_in_client(tmp_path)
    days = [f"Jan-{day}-2030" for day in range(17, 9, -1)]
    upload(
        client,
        *(
            row
            for day in days
            for row in (
                tap("09:20 AM", "exit", SHARED_B, day=day),
                tap("09:05 AM", "entry", SHARED_A, day=day),
            )
        ),
    )
    waiting = client.get("/api/queue").json()["rides"]
    assert len(waiting) == len(days)
    together = threading.Barrier(len(waiting))

    def choose(ride_id: int) -> None:
        together.wait()
        choice = {"route": "901", "direction": "West Edm Mall"}
        client.post(f"/api/rides/{ride_id}/disambiguate", json=choice)

    threads = [threading.Thread(target=choose, args=(ride["id"],)) for ride in waiting]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert client.get("/api/queue").json()["rides"] == []
