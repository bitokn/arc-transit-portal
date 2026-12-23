"""Rules for changing a ride that is already stored.

demo/js/ledger.js implements the same rules for the browser version, and conformance/cases.json
tests both. Rides are the dicts that Database returns.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from typing import Any

from app.transit import is_suspicious_stop, normalize_stop_name

Ride = dict[str, Any]
FindRoutes = Callable[[Ride], list[tuple[str, str]]]

MAX_NORMAL_RIDE_SECONDS = 3 * 3600
WAITING = frozenset({"needs_disambiguation", "needs_review", "incomplete"})

# What a person can correct, and what the card recorded there.
_RECORDED = {
    "entry_stop": "raw_entry_stop",
    "start_time": "raw_entry_time",
    "exit_stop": "raw_exit_stop",
    "end_time": "raw_exit_time",
}

_LOCAL_TIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?")


class InvalidEdit(ValueError):
    """The edit would leave a ride that makes no sense. The message is written for the user."""


def seconds_between(start: str, end: str | None) -> int | None:
    """None if the ride has no end, or a time that an older version should not have saved."""
    try:
        duration = dt.datetime.fromisoformat(end or "") - dt.datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return None
    return int(duration.total_seconds())


def status_from_data(ride: Ride) -> str:
    """The status a ride has when nobody has just confirmed or deleted it."""
    if ride["review_reason"] == "multiple_routes":
        return "needs_disambiguation"
    no_exit_tap = ride["review_reason"] in {"missing_exit_tap", "missing_tap_fare"}
    if not ride["exit_stop"] and (no_exit_tap or not ride["route"]):
        return "incomplete"
    return "confirmed" if ride["route"] else "needs_review"


def matched(ride: Ride, find_routes: FindRoutes, *, check_times: bool = True) -> Ride:
    """The ride with its route if exactly one fits its stops, or else with the question to ask.

    `check_times=False` is for a person who says that the times are right.
    """

    def result(status: str, reason: str | None, **found: Any) -> Ride:
        cleared: Ride = {"route": None, "direction": None, "suggested_exit": None}
        answer: Ride = {"status": status, "review_reason": reason, "candidate_routes": []}
        return ride | cleared | answer | found

    if not ride["exit_stop"]:
        is_fare = ride["review_reason"] == "missing_tap_fare"
        return result("incomplete", "missing_tap_fare" if is_fare else "missing_exit_tap")
    if is_suspicious_stop(ride["entry_stop"]) or is_suspicious_stop(ride["exit_stop"]):
        return result("needs_review", "suspicious_stop")
    if normalize_stop_name(ride["entry_stop"]) == normalize_stop_name(ride["exit_stop"]):
        return result("needs_review", "same_entry_exit")
    seconds = ride["duration_seconds"]
    if check_times and seconds is not None and not 0 <= seconds <= MAX_NORMAL_RIDE_SECONDS:
        return result("needs_review", "unusual_duration")

    routes = find_routes(ride)
    if len(routes) == 1:
        return result("confirmed", None, route=routes[0][0], direction=routes[0][1])
    if not routes:
        return result("needs_review", "no_matching_route")
    choices = [{"route": route, "direction": direction} for route, direction in routes]
    return result("needs_disambiguation", "multiple_routes", candidate_routes=choices)


def _local_time(field: str, text: str) -> str:
    """Rides are in Edmonton time without an offset. One time with an offset breaks comparisons."""
    try:
        if not _LOCAL_TIME.fullmatch(text):
            raise ValueError
        return dt.datetime.fromisoformat(text).isoformat(timespec="seconds")
    except ValueError:
        label = field.replace("_", " ")
        raise InvalidEdit(f"The {label} must look like 2030-01-15T08:45.") from None


def edited(ride: Ride, changes: dict[str, Any], find_routes: FindRoutes | None = None) -> Ride:
    """The ride with a person's changes. Fields left out stay as they are; None or "" clears one.

    Giving a route confirms the ride unless another status is asked for. Confirming it without a
    route looks the route up from its stops, and keeps asking if that does not settle it. Asking
    for a waiting status asks about the ride again, as if it were new. Raises InvalidEdit.
    """
    result: Ride = ride | {"is_manually_edited": True}
    asked = changes.get("status") or ("confirmed" if changes.get("route") else None)
    if asked:
        result["status"] = asked
    for field, value in changes.items():
        if field in {"status", "is_guessed"}:
            result[field] = value
            continue
        text = (value or "").strip()
        result[field] = text if field == "note" else text or None

    if not result["entry_stop"] or not result["start_time"]:
        raise InvalidEdit("A ride needs an entry stop and a start time.")
    for field in ("start_time", "end_time"):
        if result[field]:
            result[field] = _local_time(field, result[field])
    result["duration_seconds"] = seconds_between(result["start_time"], result["end_time"])
    if (result["duration_seconds"] or 0) < 0:
        raise InvalidEdit("The end time is before the start time.")

    trip = ("route", "direction", "exit_stop", "end_time")
    if "is_guessed" not in changes and any(result[field] != ride[field] for field in trip):
        result["is_guessed"] = False  # no longer the suggestion, but what a person says

    if asked in WAITING and find_routes:
        result = matched(result, find_routes)
        as_recorded = all(result[field] == result[raw] for field, raw in _RECORDED.items())
        result["is_manually_edited"] = bool(result["note"]) or not as_recorded
    elif result["status"] == "confirmed" and result["route"]:
        result |= {"review_reason": None, "candidate_routes": [], "suggested_exit": None}
    elif asked == "confirmed" and find_routes:
        result = matched(result, find_routes, check_times=False)
    elif result["status"] == "confirmed":
        result["status"] = status_from_data(result)
    return result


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
    ride: Ride = stored | {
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
