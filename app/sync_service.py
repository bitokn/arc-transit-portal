"""Core 'transit' sync orchestration: tap pairing, +1h shift detection, matching, and DB upsert."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

from app.analyzer import HistoricalAnalyzer
from app.arc_client import (
    ArcAuthError,
    ArcFetchError,
    ArcFormatError,
    RawTap,
    fetch_arc_exports,
    parse_arc_csv_bytes,
)
from app.config import Settings
from app.db import Database, make_raw_tap_key
from app.gtfs import TimetableArchive, load_timetable_archive
from app.ride_rules import knows_more, with_exit_tap
from app.transit import (
    RoutePattern,
    find_matching_routes,
    is_suspicious_stop,
    normalize_stop_name,
)

logger = logging.getLogger(__name__)

FETCH_MARGIN = dt.timedelta(days=1)
MAX_NORMAL_RIDE_SECONDS = 3 * 3600
LOCKOUT_KV_KEY = "myarc_auth_cooldown_until"


@dataclass
class PairedTap:
    entry: RawTap
    exit: RawTap | None
    is_missing_fare: bool = False


def pair_taps(taps: list[RawTap]) -> tuple[list[PairedTap], list[str]]:
    """Pairs reverse-chronological Arc taps into chronological (oldest-first) rides.

    Preserves midnight-crossing trips naturally because each tap carries its own
    full date + time and pairing matches exit -> preceding entry.
    """
    paired_rev: list[PairedTap] = []
    warnings: list[str] = []
    pending_exit: RawTap | None = None

    for tap in taps:
        if tap.tap_type in {"exit", "missing"}:
            if pending_exit is not None:
                warnings.append(
                    f"Skipped unpaired exit tap at {pending_exit.timestamp:%Y-%m-%d %H:%M} "
                    f"({pending_exit.location})"
                )
            pending_exit = tap
        elif tap.tap_type == "entry":
            if pending_exit is None:
                paired_rev.append(PairedTap(entry=tap, exit=None, is_missing_fare=False))
                continue

            exit_tap = pending_exit
            pending_exit = None

            if exit_tap.tap_type == "missing":
                paired_rev.append(PairedTap(entry=tap, exit=None, is_missing_fare=True))
                continue

            paired_rev.append(PairedTap(entry=tap, exit=exit_tap, is_missing_fare=False))

    if pending_exit is not None:
        warnings.append(
            f"Skipped unpaired exit tap at {pending_exit.timestamp:%Y-%m-%d %H:%M} "
            f"({pending_exit.location})"
        )

    paired_rev.reverse()
    return paired_rev, warnings


def detect_time_shift(paired: list[PairedTap], existing_rides: list[dict[str, Any]]) -> int | None:
    """Detects myarc.ca's ±1 hour timezone export bug before writing shifted duplicates.

    Returns +60 or -60 (minutes) if a saved ride comes back exactly an hour off and none comes back
    at its own time. Exports cover whole days, so when you really make the same trip again an hour
    later, the first one is in the export too.
    """
    if not paired or not existing_rides:
        return None

    exact_hits = 0
    shift_plus_60 = 0
    shift_minus_60 = 0

    existing_index: list[tuple[str, str, dt.datetime]] = []
    for r in existing_rides:
        if r.get("status") == "deleted":
            continue
        try:
            sdt = dt.datetime.fromisoformat(r["raw_entry_time"])
        except (ValueError, TypeError):
            continue
        existing_index.append(
            (
                normalize_stop_name(r["raw_entry_stop"]),
                normalize_stop_name(r["raw_exit_stop"] or ""),
                sdt,
            )
        )

    for p in paired:
        en = normalize_stop_name(p.entry.location)
        ex = normalize_stop_name(p.exit.location) if p.exit else ""
        t = p.entry.timestamp
        for e_en, e_ex, e_t in existing_index:
            if en == e_en and (ex == e_ex or not ex or not e_ex):  # no exit: still riding
                delta_min = int(round((t - e_t).total_seconds() / 60.0))
                if delta_min == 0:
                    exact_hits += 1
                elif delta_min == 60:
                    shift_plus_60 += 1
                elif delta_min == -60:
                    shift_minus_60 += 1

    if exact_hits or not (shift_plus_60 or shift_minus_60):
        return None
    return 60 if shift_plus_60 >= shift_minus_60 else -60


def refresh_queue_analysis(db: Database, user_id: int) -> None:
    """Brings the route rankings and suggested exits of waiting rides up to date with the rides
    confirmed so far. Call after every change to rides."""
    with db.batch():  # holds the write lock, so a choice made meanwhile is not overwritten
        rides = db.list_rides(user_id)
        analyzer = HistoricalAnalyzer(rides)
        for ride in rides:
            if ride["is_manually_edited"]:
                continue
            fresh = ride
            if ride["status"] == "incomplete":
                try:
                    start = dt.datetime.fromisoformat(ride["start_time"] or "")
                except (TypeError, ValueError):
                    continue
                fresh = ride | {"suggested_exit": analyzer.suggest_exit(ride["entry_stop"], start)}
            elif ride["status"] == "needs_disambiguation":
                try:
                    start = dt.datetime.fromisoformat(ride["start_time"] or "")
                except (TypeError, ValueError):
                    continue
                ranked = analyzer.rank_candidates(
                    ride["entry_stop"],
                    ride["exit_stop"],
                    start,
                    [(choice["route"], choice["direction"]) for choice in ride["candidate_routes"]],
                )
                fresh = ride | {"candidate_routes": ranked}
            if fresh != ride:
                db.save_ride(fresh)


def compute_default_fetch_range(
    db: Database,
    user_id: int,
    today: dt.date,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
) -> tuple[dt.date, dt.date]:
    """Defaults to (day before newest ride) through (tomorrow in America/Edmonton)."""
    end = date_to or (today + FETCH_MARGIN)
    if date_from is None:
        latest = db.latest_ride_date(user_id)
        if latest is None:
            start = today - dt.timedelta(days=14)
        else:
            start = min(latest, today) - FETCH_MARGIN
    else:
        start = date_from

    if start > end:
        raise ValueError(f"Start date {start} is after end date {end}.")
    return start, end


def check_myarc_cooldown(db: Database) -> dt.datetime | None:
    """Returns cooldown expiry UTC datetime if myarc login is paused, else None."""
    raw = db.get_kv(LOCKOUT_KV_KEY)
    if not raw:
        return None
    try:
        until = dt.datetime.fromisoformat(raw)
    except ValueError:
        db.delete_kv(LOCKOUT_KV_KEY)
        return None
    if dt.datetime.now(dt.UTC) < until:
        return until
    db.delete_kv(LOCKOUT_KV_KEY)
    return None


def record_myarc_auth_failure(db: Database, cooldown_minutes: int) -> dt.datetime:
    until = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=cooldown_minutes)
    db.set_kv(LOCKOUT_KV_KEY, until.isoformat(timespec="seconds"))
    return until


def clear_myarc_cooldown(db: Database) -> None:
    db.delete_kv(LOCKOUT_KV_KEY)


def format_ride_line(ride: dict[str, Any]) -> str:
    """Formats a ride into the classic readable CLI text line."""
    start = ride["start_time"][:16].replace("T", " ")
    end = ride["end_time"][11:16] if ride.get("end_time") else "Unknown"
    dur = (
        str(dt.timedelta(seconds=ride["duration_seconds"]))
        if ride.get("duration_seconds") is not None
        else "Unknown"
    )
    route = ride.get("route") or "Unknown Route"
    direction = ride.get("direction") or "Unknown Dir"
    exit_stop = ride.get("exit_stop") or "Unknown"
    tag = f" [{ride['status']}]" if ride["status"] != "confirmed" else ""
    return (
        f"{route} {direction}: {ride['entry_stop']} ({start}) -> {exit_stop} ({end}) [{dur}]{tag}"
    )


def ingest_arc_csv(
    db: Database,
    settings: Settings,
    user_id: int,
    csv_bytes: bytes,
    *,
    trigger_type: str,
    source_name: str,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    refresh_gtfs: bool = False,
    auto_pick_first: bool = False,
    allow_time_shift: bool = False,
    patterns_override: list[RoutePattern] | None = None,
) -> dict[str, Any]:
    """Parses Arc CSV bytes, matches against GTFS+LRT, upserts into SQLite, and logs the run."""
    return ingest_arc_csvs(
        db,
        settings,
        user_id,
        [(source_name, csv_bytes)],
        trigger_type=trigger_type,
        date_from=date_from,
        date_to=date_to,
        refresh_gtfs=refresh_gtfs,
        auto_pick_first=auto_pick_first,
        allow_time_shift=allow_time_shift,
        patterns_override=patterns_override,
    )


def ingest_arc_csvs(
    db: Database,
    settings: Settings,
    user_id: int,
    csv_exports: list[tuple[str, bytes]],
    *,
    trigger_type: str,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    refresh_gtfs: bool = False,
    auto_pick_first: bool = False,
    allow_time_shift: bool = False,
    patterns_override: list[RoutePattern] | None = None,
    extra_notes: list[str] | None = None,
) -> dict[str, Any]:
    """Pairs each Arc card's CSV stream independently, then matches and upserts in one sync run."""
    source_name = ", ".join(name for name, _ in csv_exports) if csv_exports else "export.csv"
    run_id = db.create_sync_run(
        user_id,
        trigger_type=trigger_type,
        date_from=date_from.isoformat() if date_from else None,
        date_to=date_to.isoformat() if date_to else None,
        source_name=source_name,
    )

    try:
        archive: TimetableArchive | None = None
        if patterns_override is None:
            archive = load_timetable_archive(
                settings.gtfs_cache_dir,
                refresh=refresh_gtfs,
                today=settings.today_local(),
            )

        paired: list[PairedTap] = []
        partial_failures: list[str] = list(extra_notes or [])
        tap_warnings: list[str] = list(partial_failures)
        parsed_cards = 0
        parse_errors: list[ArcFormatError] = []
        for export_name, csv_bytes in csv_exports:
            try:
                taps = parse_arc_csv_bytes(csv_bytes)
            except ArcFormatError as exc:
                if len(csv_exports) == 1:
                    raise
                parse_errors.append(exc)
                failure_msg = f"Failed to read {export_name}: {exc}"
                partial_failures.append(failure_msg)
                tap_warnings.append(failure_msg)
                continue
            parsed_cards += 1
            card_paired, card_warnings = pair_taps(taps)
            paired.extend(card_paired)
            if len(csv_exports) > 1:
                tap_warnings.extend(f"[{export_name}] {w}" for w in card_warnings)
            else:
                tap_warnings.extend(card_warnings)
        if parsed_cards == 0 and parse_errors:
            raise parse_errors[0]
        paired.sort(key=lambda p: p.entry.timestamp)

        run_status = "warning" if partial_failures else "ok"
        partial_error = "; ".join(partial_failures) if partial_failures else None

        if not paired:
            empty_lines = [f"Export: {source_name}", "No transit rides found in this export."]
            empty_lines.extend(f"Note: {w}" for w in tap_warnings)
            return db.finish_sync_run(
                run_id,
                status=run_status,
                summary_text="\n".join(empty_lines),
                error_message=partial_error,
            )

        # Check for myarc ±1h shift bug against existing rides in the same window
        min_date = min(p.entry.timestamp.date() for p in paired) - dt.timedelta(days=1)
        max_date = max(p.entry.timestamp.date() for p in paired) + dt.timedelta(days=1)
        window_rides = db.list_rides_in_date_window(user_id, min_date, max_date)
        shift_minutes = detect_time_shift(paired, window_rides)
        if shift_minutes is not None and not allow_time_shift:
            sign = "+" if shift_minutes > 0 else ""
            msg = (
                f"Blocked sync: myarc.ca appears to have shifted tap timestamps by "
                f"{sign}{shift_minutes} minutes compared to your saved history. "
                "No rides were written to prevent duplicates. "
                "Retry later or check 'Allow time shift'."
            )
            return db.finish_sync_run(
                run_id,
                status="warning",
                summary_text=msg,
                error_message=msg,
            )

        # Build historical analyzer from existing confirmed rides
        all_existing = db.list_rides(user_id, include_deleted=False)
        analyzer = HistoricalAnalyzer(all_existing)

        added = 0
        upgraded = 0
        skipped = 0
        disambiguate_count = 0
        review_count = 0
        out_of_range_bus = 0
        log_lines: list[str] = [f"Source: {source_name}"]
        if len(csv_exports) > 1:
            log_lines.append(f"Cards fetched: {len(csv_exports)}")
        if date_from and date_to:
            log_lines.append(f"Date range: {date_from} through {date_to}")
        log_lines.extend(f"Note: {w}" for w in tap_warnings)

        incoming: list[dict[str, Any]] = []
        for p in paired:
            if archive is not None:
                ride_patterns, covered = archive.patterns_for_date(p.entry.timestamp.date())
                if not p.entry.is_lrt and not covered:
                    out_of_range_bus += 1
            else:
                assert patterns_override is not None
                ride_patterns = patterns_override
            incoming.append(
                classify_paired_tap(
                    p, ride_patterns, analyzer, auto_pick_first=auto_pick_first, source=trigger_type
                )
            )
        if archive is not None and out_of_range_bus > 0:
            noun = "bus ride falls" if out_of_range_bus == 1 else "bus rides fall"
            log_lines.append(
                f"Note: {out_of_range_bus} {noun} outside available ETS timetable dates "
                f"({archive.coverage_label()}); matched using the latest timetable."
            )
        incoming_keys = {_raw_key(ride) for ride in incoming}

        with db.batch():
            for ride in incoming:
                if db.get_ride_by_raw_key(user_id, _raw_key(ride)) or (
                    ride["end_time"]
                    and db.find_legacy_ride(user_id, ride["start_time"], ride["end_time"])
                ):
                    skipped += 1
                    continue

                stored = db.find_same_boarding(
                    user_id, ride["raw_entry_stop"], ride["raw_entry_time"], not_in=incoming_keys
                )
                if stored is None:
                    saved = db.insert_ride(user_id, ride)
                    added += 1
                    log_lines.append(f"  [new]      {format_ride_line(saved)}")
                elif not knows_more(ride, stored):
                    skipped += 1
                    continue
                else:
                    saved = db.save_ride(with_exit_tap(stored, ride))
                    if saved["status"] == "deleted" or format_ride_line(saved) == format_ride_line(
                        stored
                    ):
                        skipped += 1
                        continue
                    upgraded += 1
                    log_lines.append(f"  [upgraded] {format_ride_line(saved)}")

                if saved["status"] == "needs_disambiguation":
                    disambiguate_count += 1
                elif saved["status"] in {"needs_review", "incomplete"}:
                    review_count += 1
            refresh_queue_analysis(db, user_id)

        headline = (
            f"Summary: {added} new, {upgraded} upgraded, {skipped} already recorded"
            + (f", {disambiguate_count} need route choice" if disambiguate_count else "")
            + (f", {review_count} need review" if review_count else "")
        )
        log_lines.insert(1, headline)

        return db.finish_sync_run(
            run_id,
            status=run_status,
            added_count=added,
            upgraded_count=upgraded,
            skipped_count=skipped,
            disambiguate_count=disambiguate_count,
            review_count=review_count,
            summary_text="\n".join(log_lines),
            error_message=partial_error,
        )
    except Exception as exc:
        logger.exception("Sync run %s failed", run_id)
        return db.finish_sync_run(
            run_id,
            status="error",
            summary_text=f"Sync failed: {exc}",
            error_message=str(exc),
        )


def _raw_key(ride: dict[str, Any]) -> str:
    return make_raw_tap_key(
        ride["raw_entry_stop"], ride["raw_entry_time"], ride["raw_exit_stop"], ride["raw_exit_time"]
    )


def classify_paired_tap(
    p: PairedTap,
    patterns: list[RoutePattern],
    analyzer: HistoricalAnalyzer,
    *,
    source: str,
    auto_pick_first: bool = False,
) -> dict[str, Any]:
    """Matches one ride to the routes that serve it, or says why it needs a person's answer."""
    entry_iso = p.entry.timestamp.isoformat(timespec="seconds")
    base: dict[str, Any] = {
        "raw_entry_stop": p.entry.location,
        "raw_entry_time": entry_iso,
        "raw_exit_stop": p.exit.location if p.exit else None,
        "raw_exit_time": p.exit.timestamp.isoformat(timespec="seconds") if p.exit else None,
        "service_type": p.entry.service_type,
        "entry_stop": p.entry.location,
        "exit_stop": p.exit.location if p.exit else None,
        "start_time": entry_iso,
        "end_time": p.exit.timestamp.isoformat(timespec="seconds") if p.exit else None,
        "duration_seconds": None,
        "is_guessed": False,
        "route": None,
        "direction": None,
        "candidate_routes": [],
        "suggested_exit": None,
        "review_reason": None,
        "note": "",
        "is_manually_edited": False,
        "source": source,
    }

    # Case A: Missing exit tap (or Arc "missing tap" fare)
    if p.exit is None:
        suggestion = analyzer.suggest_exit(p.entry.location, p.entry.timestamp)
        base["status"] = "incomplete"
        base["review_reason"] = "missing_tap_fare" if p.is_missing_fare else "missing_exit_tap"
        base["suggested_exit"] = suggestion
        return base

    duration_sec = int((p.exit.timestamp - p.entry.timestamp).total_seconds())
    base["duration_seconds"] = duration_sec

    # Case B: Broken Arc terminal GPS / impossible ride checks
    if is_suspicious_stop(p.entry.location) or is_suspicious_stop(p.exit.location):
        base["status"] = "needs_review"
        base["review_reason"] = "suspicious_stop"
        return base

    if normalize_stop_name(p.entry.location) == normalize_stop_name(p.exit.location):
        base["status"] = "needs_review"
        base["review_reason"] = "same_entry_exit"
        return base

    if duration_sec < 0 or duration_sec > MAX_NORMAL_RIDE_SECONDS:
        base["status"] = "needs_review"
        base["review_reason"] = "unusual_duration"
        return base

    # Case C: Match against GTFS bus patterns + LRT lines
    candidates = find_matching_routes(
        p.entry.location,
        p.exit.location,
        patterns,
        is_lrt=p.entry.is_lrt if p.entry.service_type else None,
    )

    if len(candidates) == 1:
        route, direction = candidates[0]
        base["route"] = route
        base["direction"] = direction
        base["status"] = "confirmed"
        return base

    if len(candidates) > 1:
        ranked = analyzer.rank_candidates(
            p.entry.location, p.exit.location, p.entry.timestamp, candidates
        )
        if auto_pick_first:
            base["route"] = ranked[0]["route"]
            base["direction"] = ranked[0]["direction"]
            base["status"] = "confirmed"
            return base
        base["status"] = "needs_disambiguation"
        base["candidate_routes"] = ranked
        base["review_reason"] = "multiple_routes"
        return base

    # Case D: Zero matching routes
    base["status"] = "needs_review"
    base["review_reason"] = "no_matching_route"
    return base


def run_arc_fetch_sync(
    db: Database,
    settings: Settings,
    user_id: int,
    *,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    refresh_gtfs: bool = False,
    auto_pick_first: bool = False,
    allow_time_shift: bool = False,
) -> dict[str, Any]:
    """Full 'transit' fetch: checks cooldown, downloads from myarc.ca, and ingests into SQLite."""
    cooldown_until = check_myarc_cooldown(db)
    if cooldown_until is not None:
        msg = (
            f"myarc.ca login is paused until {cooldown_until.isoformat()} due to a recent "
            "rejected login (prevents account lockout). Upload a CSV manually or reset "
            "cooldown once credentials are verified."
        )
        run_id = db.create_sync_run(user_id, trigger_type="arc_fetch")
        return db.finish_sync_run(run_id, status="error", summary_text=msg, error_message=msg)

    start, end = compute_default_fetch_range(
        db, user_id, settings.today_local(), date_from=date_from, date_to=date_to
    )

    card_failures: list[str] = []
    try:
        exports = fetch_arc_exports(
            settings.myarc_email,
            settings.myarc_password,
            start,
            end,
            failures_out=card_failures,
        )
        clear_myarc_cooldown(db)
    except ArcAuthError as exc:
        record_myarc_auth_failure(db, settings.myarc_lockout_cooldown_minutes)
        run_id = db.create_sync_run(
            user_id,
            trigger_type="arc_fetch",
            date_from=start.isoformat(),
            date_to=end.isoformat(),
        )
        return db.finish_sync_run(
            run_id, status="error", summary_text=str(exc), error_message=str(exc)
        )
    except ArcFetchError as exc:
        run_id = db.create_sync_run(
            user_id,
            trigger_type="arc_fetch",
            date_from=start.isoformat(),
            date_to=end.isoformat(),
        )
        return db.finish_sync_run(
            run_id, status="error", summary_text=str(exc), error_message=str(exc)
        )

    return ingest_arc_csvs(
        db,
        settings,
        user_id,
        exports,
        trigger_type="arc_fetch",
        date_from=start,
        date_to=end,
        refresh_gtfs=refresh_gtfs,
        auto_pick_first=auto_pick_first,
        allow_time_shift=allow_time_shift,
        extra_notes=card_failures,
    )
