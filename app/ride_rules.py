"""Rules for changing a ride that is already stored.

demo/js/ledger.js implements the same rules for the browser version, and conformance/cases.json
tests both. Rides are the dicts that Database returns.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

Ride = dict[str, Any]


def seconds_between(start: str, end: str | None) -> int | None:
    if end is None:
        return None
    return int((dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)).total_seconds())


def status_from_data(ride: Ride) -> str:
    """The status a ride has when nobody has just confirmed or deleted it."""
    if ride["review_reason"] == "multiple_routes":
        return "needs_disambiguation"
    if ride["review_reason"] in {"missing_exit_tap", "missing_tap_fare"}:
        return "incomplete"
    if ride["route"]:
        return "confirmed"
    return "needs_review" if ride["exit_stop"] else "incomplete"


def knows_more(new: Ride, stored: Ride) -> bool:
    """For two readings of one boarding: does the new one improve on the stored one?

    A reading with an exit beats one without. Of two exits the earlier is right: the later one
    was paired while a tap in between had not reached Arc yet.
    """
    if new["raw_exit_time"] is None:
        return False
    if stored["raw_exit_time"] is None:
        return True
    # The "raw" values of legacy rides may already be corrected by hand.
    return stored["source"] != "legacy_import" and new["raw_exit_time"] < stored["raw_exit_time"]


def with_exit_tap(stored: Ride, new: Ride) -> Ride:
    """The stored ride after its exit tap became known. `new` is the same boarding, freshly matched.

    The tap fills blanks and replaces guesses. What a person entered stays, and so does a deletion.
    """
    ride = stored | {
        "raw_exit_stop": new["raw_exit_stop"],
        "raw_exit_time": new["raw_exit_time"],
        "is_guessed": False,
        "suggested_exit": None,
    }
    for field, raw_field in (("exit_stop", "raw_exit_stop"), ("end_time", "raw_exit_time")):
        if stored["is_guessed"] or stored[field] in {None, stored[raw_field]}:
            ride[field] = new[field]
    ride["duration_seconds"] = seconds_between(ride["start_time"], ride["end_time"])

    chosen = (stored["route"], stored["direction"])
    by_person = stored["is_manually_edited"] or stored["source"] == "legacy_import"
    possible = chosen in [(c["route"], c["direction"]) for c in new["candidate_routes"]]
    if stored["route"] and by_person and (possible or not stored["is_guessed"]):
        ride |= {"status": "confirmed", "review_reason": None, "candidate_routes": []}
    else:
        for field in ("route", "direction", "status", "review_reason", "candidate_routes"):
            ride[field] = new[field]

    if stored["status"] == "deleted":
        ride["status"] = "deleted"
    return ride
