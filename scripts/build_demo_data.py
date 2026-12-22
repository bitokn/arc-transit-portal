#!/usr/bin/env python3
"""Builds static GTFS pattern data and deterministic synthetic sample Arc CSV for demo/.

Usage:
    python3 scripts/build_demo_data.py            # refresh GTFS if reachable + generate sample CSV
    python3 scripts/build_demo_data.py --offline  # verify committed JSON + generate sample CSV
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import random
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.gtfs import GTFSError, load_all_patterns  # noqa: E402
from app.transit import RoutePattern, build_lrt_patterns, find_matching_routes  # noqa: E402

DEMO_DATA_DIR = REPO_ROOT / "demo" / "data"
PATTERNS_OUT = DEMO_DATA_DIR / "bus_patterns.json"
SAMPLE_CSV_OUT = DEMO_DATA_DIR / "sample_arc_export.csv"
SAMPLE_FIXTURE_PATH = REPO_ROOT / "conformance" / "sample_fixture_patterns.json"

SEED = 20260115

CSV_HEADER = [
    "Date",
    "Time",
    "Action",
    "Description",
    "Location",
    "Agency",
    "Service Type",
    "Product",
    "Amount",
    "Balance",
]


def sample_fixture_patterns() -> list[RoutePattern]:
    """Loads the small fixed timetable used to verify the Sep-Oct 2026 synthetic sample CSV."""
    data = json.loads(SAMPLE_FIXTURE_PATH.read_text(encoding="utf-8"))
    patterns = [
        RoutePattern.create(t["route"], t["dir"], t["stops"], is_lrt=False)
        for t in data.get("trips", [])
    ]
    patterns.extend(build_lrt_patterns())
    return patterns


def verify_patterns_bundle(data: dict) -> None:
    """Checks bus_patterns.json structure without depending on specific ETS routes."""
    trips = data.get("trips")
    if not isinstance(trips, list) or len(trips) < 100:
        got = len(trips) if isinstance(trips, list) else type(trips).__name__
        raise ValueError(f"Expected at least 100 ETS bus patterns in bus_patterns.json, got {got}")
    for field in ("feed_start_date", "feed_end_date"):
        raw = str(data.get(field) or "")
        if raw:
            dt.datetime.strptime(raw, "%Y%m%d")
    for idx, trip in enumerate(trips):
        if (
            not trip.get("route")
            or not isinstance(trip.get("stops"), list)
            or len(trip["stops"]) < 2
        ):
            raise ValueError(f"Invalid bus pattern entry at index {idx}")


def _timetable_content(data: dict) -> dict:
    """Returns timetable payload excluding build timestamp so unchanged feeds produce zero diff."""
    return {k: v for k, v in data.items() if k != "built_at"}


def ensure_demo_patterns(
    *, offline: bool = False, strict: bool = False, cache_dir: Path | None = None
) -> dict:
    """Writes demo/data/bus_patterns.json from ETS GTFS, or uses the committed snapshot offline."""
    import tempfile

    DEMO_DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_ctx = tempfile.TemporaryDirectory() if (strict and cache_dir is None) else None
    work_cache = (
        Path(tmp_ctx.name)
        if tmp_ctx is not None
        else (cache_dir or Path("/tmp/arc_demo_gtfs_cache"))
    )

    data: dict | None = None
    try:
        if not offline:
            try:
                _, fresh = load_all_patterns(work_cache, refresh=True)
                verify_patterns_bundle(fresh)
                existing: dict | None = None
                if PATTERNS_OUT.exists():
                    try:
                        existing = json.loads(PATTERNS_OUT.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        existing = None
                if existing is not None and _timetable_content(fresh) == _timetable_content(
                    existing
                ):
                    print(
                        f"ETS timetable unchanged (feed_version={existing.get('feed_version')}); "
                        f"keeping committed {PATTERNS_OUT.name}."
                    )
                    data = existing
                else:
                    PATTERNS_OUT.write_text(
                        json.dumps(fresh, separators=(",", ":")),
                        encoding="utf-8",
                    )
                    print(
                        f"Wrote {PATTERNS_OUT.relative_to(REPO_ROOT)} "
                        f"(feed_version={fresh.get('feed_version')}, "
                        f"trips={len(fresh.get('trips', []))}, "
                        f"bytes={PATTERNS_OUT.stat().st_size:,})"
                    )
                    data = fresh
            except (GTFSError, OSError, ValueError) as exc:
                if strict or not PATTERNS_OUT.exists():
                    raise RuntimeError(f"Failed to refresh ETS GTFS timetable: {exc}") from exc
                print(
                    f"Warning: GTFS refresh skipped ({exc}); using committed {PATTERNS_OUT.name}."
                )
                data = None
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    if data is None:
        if not PATTERNS_OUT.exists():
            raise RuntimeError(f"Missing {PATTERNS_OUT}; run without --offline once to populate.")
        data = json.loads(PATTERNS_OUT.read_text(encoding="utf-8"))
        verify_patterns_bundle(data)

    return data


def _fmt_arc_dt(ts: dt.datetime) -> tuple[str, str]:
    return ts.strftime("%b-%d-%Y"), ts.strftime("%I:%M %p")


def _make_tap_row(
    ts: dt.datetime,
    *,
    action: str = "Usage",
    description: str,
    location: str,
    agency: str = "Edmonton Transit Service",
    service_type: str = "ETS Local",
    product: str = "Arc Monthly Cap",
    amount: str = "",
    balance: str = "",
) -> tuple[dt.datetime, list[str]]:
    d_str, t_str = _fmt_arc_dt(ts)
    return (
        ts,
        [
            d_str,
            t_str,
            action,
            description,
            location,
            agency,
            service_type,
            product,
            amount,
            balance,
        ],
    )


def generate_synthetic_sample_csv() -> str:
    """Generates a 100% synthetic 2-month Arc CSV modelled on public Edmonton transit corridors.

    Design guarantees:
    - Deterministic output from fixed PRNG seed (no personal taps, dates, or residential stops).
    - Exclusively uses public Edmonton Transit Centres, LRT Stations, and commercial avenues.
    - Spans two full months (Sep & Oct 2026) so month navigation, route color assignment, and +40%
      return-direction shading are immediately visible.
    - Every ride starts near where the last one ended, as real days do, so that the page can guess
      a missing exit from the next boarding.
    - Includes four deliberate edge cases in October 2026 so the questions are demoable in one
      click:
        1. Overlapping LRT corridor (Corona -> University Station: Capital Line vs Metro Line)
        2. Overlapping bus corridor (University TC -> 107 St & 82 Ave: Route 4 vs Route 8)
        3. Missing tap-off at University TC Bay B (with 1-click HistoricalAnalyzer suggestion)
        4. Broken reader GPS ('RSFS Default Location') flagged as suspicious_stop
    """
    rng = random.Random(SEED)
    events: list[tuple[dt.datetime, int, list[str]]] = []
    seq = 0

    def push_ride(
        start: dt.datetime,
        dur_min: int,
        entry_stop: str,
        exit_stop: str,
        *,
        is_lrt: bool = False,
    ) -> None:
        nonlocal seq
        svc = "ETS LRT" if is_lrt else "ETS Local"
        end = start + dt.timedelta(minutes=dur_min)
        _, row_entry = _make_tap_row(
            start, description="Pass Use On Entry", location=entry_stop, service_type=svc
        )
        events.append((start, seq, row_entry))
        seq += 1
        _, row_exit = _make_tap_row(
            end, description="Pass Use On Exit", location=exit_stop, service_type=svc
        )
        events.append((end, seq, row_exit))
        seq += 1

    start_day = dt.date(2026, 9, 1)
    end_day = dt.date(2026, 10, 30)

    # Add two synthetic monthly pass/purse load rows (non-tap rows that parser cleanly ignores)
    for load_dt in (dt.datetime(2026, 9, 1, 7, 15), dt.datetime(2026, 10, 1, 7, 20)):
        _, load_row = _make_tap_row(
            load_dt,
            action="Load",
            description="Purse Load - Web",
            location="myarc.ca",
            service_type="",
            product="Arc Purse",
            amount="$50.00",
            balance="$50.00",
        )
        events.append((load_dt, seq, load_row))
        seq += 1

    def at(day: dt.date, hour: int, minute: int) -> dt.datetime:
        return dt.datetime(day.year, day.month, day.day, hour, minute)

    def push_chain(start: dt.datetime, legs: list[tuple[int, int, str, str, bool]]) -> None:
        """Connected rides, each: minutes of waiting, minutes on board, from, to, whether LRT."""
        t = start
        for wait, on_board, entry_stop, exit_stop, is_lrt in legs:
            t += dt.timedelta(minutes=wait)
            push_ride(t, on_board, entry_stop, exit_stop, is_lrt=is_lrt)
            t += dt.timedelta(minutes=on_board)

    def valley(wait: int, *, homeward: bool) -> tuple[int, int, str, str, bool]:
        stops = ("Bonnie Doon Stop", "Churchill Station")
        entry_stop, exit_stop = reversed(stops) if homeward else stops
        return wait, rng.randint(13, 16), entry_stop, exit_stop, True

    minutes = rng.randint
    southgate, churchill = "Southgate Station", "Churchill Station"
    jasper, westmount = "109 Street & Jasper Avenue", "Westmount Transit Centre"
    market = "NAIT Blatchford Market Station"
    mall = "West Edmonton Mall Transit Centre Bay A"

    # The days of the late October demo cases below, so that their exact times never collide.
    demo_days = {dt.date(2026, 10, day) for day in (27, 28, 29, 30)}
    for offset in range((end_day - start_day).days + 1):
        cur = start_day + dt.timedelta(days=offset)
        wd = cur.weekday()  # Mon=0 .. Sun=6
        # About 12% of weekdays at home, and about half of the weekend.
        if cur in demo_days or rng.random() > (0.88 if wd < 5 else 0.55):
            continue

        if wd in {0, 2, 4}:
            # Mon/Wed/Fri: route 4 to the university and back, now and then an evening downtown.
            push_ride(
                at(cur, 8, minutes(4, 24)),
                minutes(22, 27),
                "Capilano Transit Centre Bay B",
                "University Transit Centre Bay D",
            )
            push_ride(
                at(cur, 17, minutes(6, 34)),
                minutes(23, 28),
                "University Transit Centre Bay B",
                "Capilano Transit Centre Bay A",
            )
            if rng.random() < 0.24:
                evening = [valley(0, homeward=False), valley(minutes(110, 160), homeward=True)]
                push_chain(at(cur, 18, minutes(30, 50)), evening)
        elif wd in {1, 3}:
            # Tue/Thu: Valley Line and Capital Line to Southgate, and the same way back.
            to_work = (minutes(5, 8), minutes(17, 20), churchill, southgate, True)
            push_chain(at(cur, 7, minutes(44, 56)), [valley(0, homeward=False), to_work])
            from_work = (0, minutes(17, 20), southgate, churchill, True)
            push_chain(
                at(cur, 17, minutes(6, 34)), [from_work, valley(minutes(4, 9), homeward=True)]
            )
        elif wd == 5 and rng.random() < 0.5:
            # Saturday: route 4 to West Edmonton Mall, home by way of Southgate.
            push_chain(
                at(cur, minutes(10, 12), minutes(5, 45)),
                [
                    (0, minutes(48, 55), "Capilano Transit Centre Bay B", mall, False),
                    (
                        minutes(150, 190),
                        minutes(26, 32),
                        mall,
                        "Southgate Transit Centre Bay D",
                        False,
                    ),
                    (minutes(5, 9), minutes(17, 20), southgate, churchill, True),
                    valley(minutes(4, 9), homeward=True),
                ],
            )
        elif wd == 5:
            # Saturday: downtown, a walk along Jasper Avenue and route 5 to Westmount.
            push_chain(
                at(cur, minutes(10, 12), minutes(5, 45)),
                [
                    valley(0, homeward=False),
                    (minutes(18, 30), minutes(14, 18), jasper, westmount, False),
                    (minutes(70, 110), minutes(13, 17), westmount, jasper, False),
                    valley(minutes(18, 30), homeward=True),
                ],
            )
        else:
            # Sunday: the market at Blatchford.
            push_chain(
                at(cur, minutes(10, 12), minutes(5, 45)),
                [
                    valley(0, homeward=False),
                    (minutes(4, 9), minutes(11, 14), churchill, market, True),
                    (minutes(60, 100), minutes(11, 14), market, churchill, True),
                    valley(minutes(4, 9), homeward=True),
                ],
            )

    # --- Deliberate October 2026 Demo & Edge-Case Days ---

    # Tue Oct 27, 2026: Morning downtown + Case 1 (overlapping LRT: Corona -> University)
    push_ride(
        dt.datetime(2026, 10, 27, 8, 12),
        14,
        "Bonnie Doon Stop",
        "Churchill Station",
        is_lrt=True,
    )
    push_ride(
        dt.datetime(2026, 10, 27, 13, 18),
        9,
        "Corona Station",
        "University Station",
        is_lrt=True,
    )
    push_ride(
        dt.datetime(2026, 10, 27, 17, 19),
        25,
        "University Transit Centre Bay B",
        "Capilano Transit Centre Bay A",
        is_lrt=False,
    )

    # Wed Oct 28, 2026: Morning commute + Case 2 (overlapping Whyte Ave bus: Route 4 vs 8)
    push_ride(
        dt.datetime(2026, 10, 28, 8, 9),
        25,
        "Capilano Transit Centre Bay B",
        "University Transit Centre Bay D",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2026, 10, 28, 12, 22),
        8,
        "University Transit Centre Bay C",
        "107 Street & 82 Avenue",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2026, 10, 28, 17, 14),
        26,
        "University Transit Centre Bay B",
        "Capilano Transit Centre Bay A",
        is_lrt=False,
    )

    # Thu Oct 29, 2026: Case 4 (broken reader GPS 'RSFS Default Location') + normal afternoon return
    push_ride(
        dt.datetime(2026, 10, 29, 8, 16),
        23,
        "Capilano Transit Centre Bay B",
        "RSFS Default Location",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2026, 10, 29, 17, 21),
        24,
        "University Transit Centre Bay B",
        "Capilano Transit Centre Bay A",
        is_lrt=False,
    )

    # Fri Oct 30, 2026: Morning commute + Case 3 (forgot to tap off leaving University TC Bay B)
    push_ride(
        dt.datetime(2026, 10, 30, 8, 11),
        24,
        "Capilano Transit Centre Bay B",
        "University Transit Centre Bay D",
        is_lrt=False,
    )
    missing_entry_ts = dt.datetime(2026, 10, 30, 17, 16)
    missing_fare_ts = dt.datetime(2026, 10, 30, 19, 4)
    _, row_m_entry = _make_tap_row(
        missing_entry_ts,
        description="Pass Use On Entry",
        location="University Transit Centre Bay B",
        service_type="ETS Local",
    )
    events.append((missing_entry_ts, seq, row_m_entry))
    seq += 1
    _, row_m_fare = _make_tap_row(
        missing_fare_ts,
        action="Sales",
        description="Pass Missing Tap Fare",
        location="",
        service_type="ETS Local",
        amount="$0.00",
    )
    events.append((missing_fare_ts, seq, row_m_fare))
    seq += 1

    # Arc CSV exports are ordered newest-first (reverse chronological)
    events.sort(key=lambda item: (item[0], item[1]), reverse=True)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for _, _, row in events:
        writer.writerow(row)
    return "\ufeff" + buf.getvalue()


def verify_sample_dataset(csv_text: str, patterns: list[RoutePattern]) -> None:
    """Asserts that the synthetic CSV exercises confirmed routes and all 4 correction types."""
    from app.analyzer import HistoricalAnalyzer
    from app.arc_client import parse_arc_csv_bytes
    from app.sync_service import classify_paired_tap, pair_taps

    paired, _ = pair_taps(parse_arc_csv_bytes(csv_text.encode("utf-8")))
    no_history = HistoricalAnalyzer([])
    rides = [classify_paired_tap(p, patterns, no_history, source="sample") for p in paired]
    confirmed = [r for r in rides if r["status"] == "confirmed"]
    disambig = [r for r in rides if r["status"] == "needs_disambiguation"]
    incomplete = [r for r in rides if r["status"] == "incomplete"]
    review = [r for r in rides if r["status"] == "needs_review"]

    assert len(confirmed) >= 60, f"Expected >= 60 confirmed rides, got {len(confirmed)}"
    assert len(disambig) == 2, f"Expected 2 disambiguation rides, got {len(disambig)}"
    assert len(incomplete) == 1, f"Expected 1 incomplete ride, got {len(incomplete)}"
    assert len(review) == 1, f"Expected 1 suspicious-stop review ride, got {len(review)}"
    assert review[0]["review_reason"] == "suspicious_stop"

    # Verify HistoricalAnalyzer produces exit suggestion and ranked disambiguation.
    analyzer = HistoricalAnalyzer(rides)
    sugg = analyzer.suggest_exit(
        incomplete[0]["entry_stop"],
        dt.datetime.fromisoformat(incomplete[0]["start_time"]),
    )
    assert sugg is not None and sugg["route"] == "4", (
        f"Expected Route 4 exit suggestion, got {sugg}"
    )

    bus_ambig = next(r for r in disambig if r["service_type"] == "ETS Local")
    cands = find_matching_routes(
        bus_ambig["entry_stop"], bus_ambig["exit_stop"], patterns, is_lrt=False
    )
    ranked = analyzer.rank_candidates(
        bus_ambig["entry_stop"],
        bus_ambig["exit_stop"],
        dt.datetime.fromisoformat(bus_ambig["start_time"]),
        cands,
    )
    assert ranked[0]["route"] == "4", f"Expected Route 4 ranked first by history, got {ranked}"

    print(
        f"Verified synthetic sample CSV: {len(rides)} total rides "
        f"({len(confirmed)} confirmed, {len(disambig)} disambiguation, "
        f"{len(incomplete)} missing tap-off with 1-click suggestion, "
        f"{len(review)} suspicious-stop review)."
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build GTFS patterns and synthetic sample CSV for demo/"
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use committed bus_patterns.json without network fetch",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail instead of falling back to committed JSON if live GTFS download fails",
    )
    args = parser.parse_args()

    bundle_data = ensure_demo_patterns(offline=args.offline, strict=args.strict)
    print(
        f"Verified {PATTERNS_OUT.relative_to(REPO_ROOT)} "
        f"(feed_version={bundle_data.get('feed_version')}, "
        f"valid {bundle_data.get('feed_start_date')}..{bundle_data.get('feed_end_date')}, "
        f"{len(bundle_data.get('trips', []))} bus patterns)"
    )
    csv_text = generate_synthetic_sample_csv()
    SAMPLE_CSV_OUT.write_text(csv_text, encoding="utf-8")
    print(
        f"Wrote {SAMPLE_CSV_OUT.relative_to(REPO_ROOT)} ({SAMPLE_CSV_OUT.stat().st_size:,} bytes)"
    )
    verify_sample_dataset(csv_text, sample_fixture_patterns())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
