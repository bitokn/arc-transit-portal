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
    """Loads the small fixed timetable used to verify the Oct-Nov 2025 synthetic sample CSV."""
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
    - Spans two full months (Oct & Nov 2025) so month navigation, route color assignment, and +40%
      return-direction shading are immediately visible.
    - Includes four deliberate edge cases in November 2025 so the 'Needs Your Answer' review queue
      is demoable in one click:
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

    start_day = dt.date(2025, 10, 1)
    end_day = dt.date(2025, 11, 28)

    # Add two synthetic monthly pass/purse load rows (non-tap rows that parser cleanly ignores)
    for load_dt in (dt.datetime(2025, 10, 1, 7, 15), dt.datetime(2025, 11, 1, 7, 20)):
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

    cur = start_day
    while cur <= end_day:
        wd = cur.weekday()  # Mon=0 .. Sun=6

        # Skip special manual demo dates in late November so their exact timestamps never collide
        if cur in {
            dt.date(2025, 11, 25),
            dt.date(2025, 11, 26),
            dt.date(2025, 11, 27),
            dt.date(2025, 11, 28),
        }:
            cur += dt.timedelta(days=1)
            continue

        if wd < 5:
            # Weekday commute rhythm (skipping ~12% of weekdays for WFH / variety)
            if rng.random() < 0.88:
                am_hour = 8
                am_min = rng.randint(4, 24)
                pm_hour = 17
                pm_min = rng.randint(6, 34)

                if wd in {0, 2, 4}:
                    # Mon/Wed/Fri: Route 4 between Capilano TC and University TC
                    push_ride(
                        dt.datetime(cur.year, cur.month, cur.day, am_hour, am_min),
                        rng.randint(22, 27),
                        "Capilano Transit Centre Bay B",
                        "University Transit Centre Bay D",
                        is_lrt=False,
                    )
                    push_ride(
                        dt.datetime(cur.year, cur.month, cur.day, pm_hour, pm_min),
                        rng.randint(23, 28),
                        "University Transit Centre Bay B",
                        "Capilano Transit Centre Bay A",
                        is_lrt=False,
                    )
                else:
                    # Tue/Thu: Multi-leg Valley + Capital LRT via Churchill/Downtown & Southgate
                    t1 = dt.datetime(cur.year, cur.month, cur.day, am_hour - 1, rng.randint(44, 56))
                    d1 = rng.randint(13, 16)
                    push_ride(t1, d1, "Bonnie Doon Stop", "Churchill Station", is_lrt=True)

                    t2 = t1 + dt.timedelta(minutes=d1 + rng.randint(5, 8))
                    d2 = rng.randint(16, 19)
                    push_ride(t2, d2, "Southgate Station", "University Station", is_lrt=True)

                    # Evening return on Capital Line + Route 55 or Valley Line
                    t3 = dt.datetime(cur.year, cur.month, cur.day, pm_hour, pm_min)
                    d3 = rng.randint(15, 19)
                    push_ride(t3, d3, "University Station", "Southgate Station", is_lrt=True)

                    if rng.random() < 0.45:
                        t4 = t3 + dt.timedelta(minutes=d3 + 42)
                        push_ride(
                            t4,
                            rng.randint(13, 16),
                            "Churchill Station",
                            "Bonnie Doon Stop",
                            is_lrt=True,
                        )

                # Occasional midday Jasper Ave or Metro Line NAIT errand (~25% of weekdays)
                if rng.random() < 0.24:
                    noon_t = dt.datetime(cur.year, cur.month, cur.day, 12, rng.randint(10, 32))
                    if wd % 2 == 0:
                        push_ride(
                            noon_t,
                            rng.randint(13, 17),
                            "Westmount Transit Centre",
                            "109 Street & Jasper Avenue",
                            is_lrt=False,
                        )
                        push_ride(
                            noon_t + dt.timedelta(minutes=65),
                            rng.randint(14, 18),
                            "109 Street & Jasper Avenue",
                            "Westmount Transit Centre",
                            is_lrt=False,
                        )
                    else:
                        push_ride(
                            noon_t,
                            rng.randint(11, 14),
                            "Churchill Station",
                            "NAIT Blatchford Market Station",
                            is_lrt=True,
                        )
                        push_ride(
                            noon_t + dt.timedelta(minutes=75),
                            rng.randint(11, 14),
                            "NAIT Blatchford Market Station",
                            "Churchill Station",
                            is_lrt=True,
                        )
        else:
            # Weekend trips (~55% of weekend days): Route 55 to WEM or Valley Line downtown
            if rng.random() < 0.55:
                wk_t = dt.datetime(
                    cur.year, cur.month, cur.day, rng.randint(10, 12), rng.randint(5, 45)
                )
                if wd == 5:
                    push_ride(
                        wk_t,
                        rng.randint(25, 31),
                        "Southgate Transit Centre Bay D",
                        "West Edmonton Mall Transit Centre Bay A",
                        is_lrt=False,
                    )
                    push_ride(
                        wk_t + dt.timedelta(hours=3, minutes=rng.randint(10, 35)),
                        rng.randint(26, 32),
                        "West Edmonton Mall Transit Centre Bay A",
                        "Southgate Transit Centre Bay D",
                        is_lrt=False,
                    )
                else:
                    push_ride(
                        wk_t,
                        rng.randint(13, 16),
                        "Bonnie Doon Stop",
                        "Churchill Station",
                        is_lrt=True,
                    )
                    push_ride(
                        wk_t + dt.timedelta(hours=2, minutes=rng.randint(15, 40)),
                        rng.randint(13, 16),
                        "Churchill Station",
                        "Bonnie Doon Stop",
                        is_lrt=True,
                    )

        cur += dt.timedelta(days=1)

    # --- Deliberate November 2025 Demo & Edge-Case Days ---

    # Tue Nov 25, 2025: Morning commute + Case 1 (overlapping LRT: Corona -> University)
    push_ride(
        dt.datetime(2025, 11, 25, 8, 12),
        24,
        "Capilano Transit Centre Bay B",
        "University Transit Centre Bay D",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2025, 11, 25, 13, 18),
        9,
        "Corona Station",
        "University Station",
        is_lrt=True,
    )
    push_ride(
        dt.datetime(2025, 11, 25, 17, 19),
        25,
        "University Transit Centre Bay B",
        "Capilano Transit Centre Bay A",
        is_lrt=False,
    )

    # Wed Nov 26, 2025: Morning commute + Case 2 (overlapping Whyte Ave bus: Route 4 vs 8)
    push_ride(
        dt.datetime(2025, 11, 26, 8, 9),
        25,
        "Capilano Transit Centre Bay B",
        "University Transit Centre Bay D",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2025, 11, 26, 12, 22),
        8,
        "University Transit Centre Bay C",
        "107 Street & 82 Avenue",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2025, 11, 26, 17, 14),
        26,
        "University Transit Centre Bay B",
        "Capilano Transit Centre Bay A",
        is_lrt=False,
    )

    # Thu Nov 27, 2025: Case 4 (broken reader GPS 'RSFS Default Location') + normal afternoon return
    push_ride(
        dt.datetime(2025, 11, 27, 8, 16),
        23,
        "Capilano Transit Centre Bay B",
        "RSFS Default Location",
        is_lrt=False,
    )
    push_ride(
        dt.datetime(2025, 11, 27, 17, 21),
        24,
        "University Transit Centre Bay B",
        "Capilano Transit Centre Bay A",
        is_lrt=False,
    )

    # Fri Nov 28, 2025: Morning commute + Case 3 (forgot to tap off leaving University TC Bay B)
    push_ride(
        dt.datetime(2025, 11, 28, 8, 11),
        24,
        "Capilano Transit Centre Bay B",
        "University Transit Centre Bay D",
        is_lrt=False,
    )
    missing_entry_ts = dt.datetime(2025, 11, 28, 17, 16)
    missing_fare_ts = dt.datetime(2025, 11, 28, 19, 4)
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
