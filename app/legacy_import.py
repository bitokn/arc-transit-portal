"""Legacy data importer for bus-tracking-manual month CSVs, bundled JSON, and corrections.csv."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
from dataclasses import dataclass
from typing import Any

from app.db import Database, make_raw_tap_key
from app.transit import is_suspicious_stop, normalize_stop_name


@dataclass
class ImportStats:
    files_processed: int = 0
    rows_read: int = 0
    imported: int = 0
    skipped_duplicates: int = 0
    flagged_incomplete: int = 0
    flagged_review: int = 0
    corrections_applied: int = 0
    errors: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "files_processed": self.files_processed,
            "rows_read": self.rows_read,
            "imported": self.imported,
            "skipped_duplicates": self.skipped_duplicates,
            "flagged_incomplete": self.flagged_incomplete,
            "flagged_review": self.flagged_review,
            "corrections_applied": self.corrections_applied,
            "errors": self.errors or [],
        }


def _clean(val: str | None) -> str:
    return (val or "").strip()


def _parse_bool_flag(val: str | None) -> bool:
    return _clean(val).lower() in {"true", "1", "yes"}


def _import_row(db: Database, user_id: int, row: dict[str, str], stats: ImportStats) -> None:
    stats.rows_read += 1

    route = _clean(row.get("Route"))
    direction = _clean(row.get("Direction"))
    entry_stop = _clean(row.get("Entry Stop"))
    exit_stop = _clean(row.get("Exit Stop"))
    start_str = _clean(row.get("Start Time"))
    end_str = _clean(row.get("End Time"))
    is_guessed = _parse_bool_flag(row.get("Is Guessed"))

    if not start_str or not entry_stop:
        return

    try:
        start_dt = dt.datetime.fromisoformat(start_str)
    except ValueError:
        if stats.errors is not None:
            stats.errors.append(f"Invalid Start Time '{start_str}'")
        return

    start_iso = start_dt.isoformat(timespec="seconds")

    end_iso: str | None = None
    duration_seconds: int | None = None
    if end_str and end_str.lower() != "unknown":
        try:
            end_dt = dt.datetime.fromisoformat(end_str)
            end_iso = end_dt.isoformat(timespec="seconds")
            duration_seconds = int((end_dt - start_dt).total_seconds())
        except ValueError:
            end_iso = None

    eff_exit = None if (not exit_stop or exit_stop.lower() == "unknown") else exit_stop
    eff_route = None if (not route or route == "Unknown Route") else route
    eff_dir = None if (not direction or direction == "Unknown Dir") else direction

    raw_key = make_raw_tap_key(entry_stop, start_iso, eff_exit, end_iso)
    if db.get_ride_by_raw_key(user_id, raw_key):
        stats.skipped_duplicates += 1
        return

    review_reason: str | None = None
    if eff_exit is None or end_iso is None:
        status = "incomplete"
        review_reason = "missing_exit_tap"
        stats.flagged_incomplete += 1
    elif eff_route is None:
        status = "needs_review"
        review_reason = "no_matching_route"
        stats.flagged_review += 1
    elif normalize_stop_name(entry_stop) == normalize_stop_name(eff_exit):
        # Preserve legacy confirmed route if present, but tag note if suspicious
        status = "confirmed"
        review_reason = None
    else:
        status = "confirmed"

    if is_suspicious_stop(entry_stop) and status == "confirmed":
        review_reason = "suspicious_stop"

    service_type = (
        "ETS LRT"
        if eff_route in {"Capital Line", "Metro Line", "Valley Line"}
        else "ETS Local"
    )

    db.insert_ride(
        user_id,
        {
            "raw_entry_stop": entry_stop,
            "raw_entry_time": start_iso,
            "raw_exit_stop": eff_exit,
            "raw_exit_time": end_iso,
            "service_type": service_type,
            "route": eff_route,
            "direction": eff_dir,
            "entry_stop": entry_stop,
            "exit_stop": eff_exit,
            "start_time": start_iso,
            "end_time": end_iso,
            "duration_seconds": duration_seconds,
            "is_guessed": is_guessed,
            "status": status,
            "review_reason": review_reason,
            "note": "",
            "is_manually_edited": False,
            "source": "legacy_import",
        },
    )
    stats.imported += 1


def import_legacy_bundle_json(db: Database, user_id: int, raw_bytes: bytes) -> ImportStats:
    """Imports the bundled bus-tracking-legacy-month-data.json export."""
    stats = ImportStats(errors=[])
    payload = json.loads(raw_bytes.decode("utf-8-sig"))
    files = payload.get("files", [])
    if not isinstance(files, list):
        raise ValueError("Legacy JSON must contain a top-level 'files' list.")

    with db.batch():
        for entry in files:
            stats.files_processed += 1
            rows = entry.get("rows")
            if isinstance(rows, list):
                for row in rows:
                    _import_row(db, user_id, row, stats)
            elif isinstance(entry.get("content"), str):
                reader = csv.DictReader(io.StringIO(entry["content"]))
                for row in reader:
                    _import_row(db, user_id, row, stats)
    return stats


def import_legacy_month_csv(db: Database, user_id: int, raw_bytes: bytes) -> ImportStats:
    """Imports a single legacy YYYY_MM*.csv month file."""
    stats = ImportStats(files_processed=1, errors=[])
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    with db.batch():
        for row in reader:
            _import_row(db, user_id, row, stats)
    return stats


def import_corrections_csv(db: Database, user_id: int, raw_bytes: bytes) -> ImportStats:
    """Applies legacy corrections.csv rows directly onto matching rides in SQLite."""
    stats = ImportStats(files_processed=1, errors=[])
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    with db.batch():
        for line_no, row in enumerate(reader, start=2):
            stats.rows_read += 1
            match_stop = _clean(row.get("match_entry_stop"))
            match_time = _clean(row.get("match_start_time"))
            if not match_stop or not match_time:
                continue
            try:
                parsed_time = dt.datetime.fromisoformat(match_time).replace(second=0, microsecond=0)
            except ValueError:
                if stats.errors is not None:
                    stats.errors.append(f"Line {line_no}: invalid match_start_time '{match_time}'")
                continue

            minute_prefix = parsed_time.isoformat(timespec="minutes")
            ride = db.find_ride_by_raw_entry_and_minute(user_id, match_stop, minute_prefix)
            if not ride:
                continue

            route = _clean(row.get("route"))
            note = _clean(row.get("note"))
            if route.upper() == "DELETE":
                db.soft_delete_ride(user_id, ride["id"], note=note)
                stats.corrections_applied += 1
                continue

            start_override = _clean(row.get("start_time")) or None
            end_override = _clean(row.get("end_time")) or None
            if start_override:
                start_override = dt.datetime.fromisoformat(start_override).isoformat(timespec="seconds")
            if end_override:
                end_override = dt.datetime.fromisoformat(end_override).isoformat(timespec="seconds")

            db.update_ride(
                user_id,
                ride["id"],
                route=route or None,
                direction=_clean(row.get("direction")) or None,
                entry_stop=_clean(row.get("entry_stop")) or None,
                exit_stop=_clean(row.get("exit_stop")) or None,
                start_time=start_override,
                end_time=end_override,
                is_guessed=False,
                status="confirmed",
                note=note or None,
                clear_candidates=True,
                clear_review_reason=True,
                mark_manual=True,
            )
            stats.corrections_applied += 1
    return stats
