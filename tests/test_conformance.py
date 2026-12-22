"""Runs conformance/cases.json against the server. demo/tests/conformance.test.mjs runs the same
file against the browser version. See conformance/README.md."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.calendar_render import build_month_calendar_payload_from_rides
from app.transit import (
    RoutePattern,
    build_lrt_patterns,
    extract_bay,
    linked_stops,
    normalize_stop_name,
)
from tests.helpers import ARC_HEADER, signed_in_client

SUITE = json.loads(
    (Path(__file__).parent.parent / "conformance/cases.json").read_text(encoding="utf-8")
)


class Server:
    """Performs the steps of a case through the HTTP API, as the web page does."""

    def __init__(self, tmp_path: Path) -> None:
        self.client: TestClient = signed_in_client(tmp_path)
        # Same feed version as the fake GTFS zip, so the app uses these patterns as its cache.
        cache = {"feed_version": "2030.01", "trips": SUITE["patterns"]}
        (tmp_path / "gtfs_cache" / "bus_patterns.json").write_text(json.dumps(cache))

    def rides(self) -> list[dict[str, Any]]:
        rides = self.client.get("/api/rides?include_deleted=true").json()["rides"]
        return sorted(rides, key=lambda r: (r["raw_entry_time"], r["raw_exit_time"] or ""))

    def _url(self, raw_entry_time: str) -> str:
        ride = next(r for r in self.rides() if r["raw_entry_time"] == raw_entry_time)
        return f"/api/rides/{ride['id']}"

    def run(self, step: dict[str, Any]) -> str:
        """Returns "ok", "warning" or "error"."""
        if "import" in step:
            header = step.get("header", ARC_HEADER.strip())
            text = "\n".join([header, *step["import"]]) + "\n"
            resp = self.client.post(
                "/api/sync/upload",
                files={"file": ("arc.csv", text.encode(), "text/csv")},
                data=step.get("options", {}),
            )
            return resp.json()["run"]["status"] if resp.status_code == 200 else "error"
        if "edit" in step:
            resp = self.client.patch(self._url(step["edit"]), json=step["set"])
        elif "delete" in step:
            resp = self.client.delete(self._url(step["delete"]))
        elif "restore" in step:
            resp = self.client.post(self._url(step["restore"]) + "/restore")
        elif "accept_suggestion" in step:
            resp = self.client.post(self._url(step["accept_suggestion"]) + "/apply-suggestion")
        else:
            choice = {"route": step["route"], "direction": step["direction"]}
            resp = self.client.post(self._url(step["choose"]) + "/disambiguate", json=choice)
        assert resp.status_code < 500, f"server crashed on {step}"
        return "ok" if resp.status_code == 200 else "error"


def _likely(ride: dict[str, Any]) -> str | None:
    """The strong guess for a waiting ride."""
    if ride["status"] == "incomplete":
        guess = ride["suggested_exit"]
        to_stop = f" to {guess['exit_stop']}" if guess else ""
    else:
        guess = next(iter(ride["candidate_routes"]), None)
        to_stop = ""
    if not guess or not guess["strong"]:
        return None
    return f"{guess['route']} ({guess['direction']}){to_stop}"


def _seen(ride: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    names = [f"{c['route']} ({c['direction']})" for c in ride["candidate_routes"]]
    return {key: ({"candidates": names, "likely": _likely(ride)} | ride)[key] for key in expected}


@pytest.mark.parametrize("case", SUITE["cases"], ids=lambda case: case["name"])
def test_case(case: dict[str, Any], tmp_path: Path):
    server = Server(tmp_path)
    for step in case["steps"]:
        assert server.run(step) == step.get("result", "ok"), step
    rides = server.rides()
    assert len(rides) == len(case["rides"]), rides
    assert [_seen(r, e) for r, e in zip(rides, case["rides"], strict=True)] == case["rides"]


@pytest.mark.parametrize(("name", "normalized", "bay"), SUITE["stop_names"])
def test_stop_names(name: str, normalized: str, bay: str):
    assert (normalize_stop_name(name), extract_bay(name)) == (normalized, bay)


@pytest.mark.parametrize("case", SUITE["linked_stops"], ids=lambda case: case["name"])
def test_linked_stops(case: dict[str, Any]):
    patterns = [RoutePattern.create(p["route"], p["dir"], p["stops"]) for p in SUITE["patterns"]]
    patterns += build_lrt_patterns()
    options = {key: case[key] for key in ("is_lrt", "before") if key in case}
    stops = linked_stops(case["stop"], patterns, **options)
    assert case["contains"] in stops if "contains" in case else stops == case["stops"]


@pytest.mark.parametrize("case", SUITE["calendar_cases"], ids=lambda case: case["name"])
def test_calendar_case(case: dict[str, Any]):
    payload = build_month_calendar_payload_from_rides(case["rides"], case["year"], case["month"])
    assert payload == case["expected"]
