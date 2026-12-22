"""Unit tests for transit matching rules and GTFS caching/parsing."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from unittest.mock import patch

from app.gtfs import (
    build_patterns_data,
    get_cache_status,
    load_all_patterns,
    load_timetable_archive,
)
from app.transit import (
    RoutePattern,
    build_lrt_patterns,
    find_matching_routes,
    is_suspicious_stop,
    normalize_stop_name,
)
from tests.gtfs_fixture import write_fake_gtfs_zip


def test_normalize_stop_name():
    assert normalize_stop_name("University Transit Centre Bay B") == "university transit centre"
    assert (
        normalize_stop_name("  107\xa0Street  &  Jasper Avenue  ") == "107 street & jasper avenue"
    )
    assert normalize_stop_name("Bay Enterprise Square Station") == "bay enterprise square station"


def test_strict_entry_before_exit_and_loop_routes():
    loop = RoutePattern.create(
        "51",
        "University",
        ["Loop Hub Stop", "Loop Mid Stop", "Loop Hub Stop", "University Transit Centre Bay D"],
    )
    # entry == exit must NOT match (fixes legacy stuck-terminal bug)
    assert not loop.matches("Loop Hub Stop", "Loop Hub Stop")
    # Forward match across loop
    assert loop.matches("Loop Mid Stop", "Loop Hub Stop")
    assert loop.matches("Loop Hub Stop", "University Transit Centre Bay B")
    # Reverse order fails
    assert not loop.matches("University Transit Centre Bay B", "Loop Mid Stop")


def test_mode_aware_matching_prefers_lrt_or_bus():
    bus = RoutePattern.create(
        "5", "Coliseum", ["Corona Station", "University Station"], is_lrt=False
    )
    patterns = [bus, *build_lrt_patterns()]

    lrt_matches = find_matching_routes(
        "Corona Station", "University Station", patterns, is_lrt=True
    )
    assert ("Capital Line", "Century Park") in lrt_matches
    assert ("Metro Line", "Health Sciences") in lrt_matches
    assert ("5", "Coliseum") not in lrt_matches

    bus_matches = find_matching_routes(
        "Corona Station", "University Station", patterns, is_lrt=False
    )
    assert bus_matches == [("5", "Coliseum")]


def test_suspicious_stops_rejected():
    assert is_suspicious_stop("RSFS Default Location")
    assert is_suspicious_stop("Unknown")
    assert is_suspicious_stop("")
    assert not is_suspicious_stop("Corona Station")


def test_gtfs_build_patterns_and_cache(tmp_path: Path):
    cache_dir = tmp_path / "gtfs_cache"
    zip_path = write_fake_gtfs_zip(cache_dir / "GTFS.zip", feed_version="2030.01")

    data = build_patterns_data(zip_path)
    assert data["feed_version"] == "2030.01"
    routes = [(t["route"], t["dir"]) for t in data["trips"]]
    # Leading zeros stripped, route prefix removed from headsign, LRT skipped, short-turn dropped
    assert ("5", "Coliseum") in routes
    assert routes.count(("5", "Coliseum")) == 1
    assert ("7", "West Edm Mall") in routes
    assert ("901", "West Edm Mall") in routes
    assert ("51", "University") in routes
    assert not any(r == "Capital" for r, _ in routes)

    patterns, meta = load_all_patterns(cache_dir, refresh=False, today=dt.date(2030, 1, 15))
    assert meta["feed_version"] == "2030.01"
    assert (cache_dir / "bus_patterns.json").exists()
    # Includes 4 bus patterns + 6 hardcoded LRT directions
    assert len(patterns) == 10

    status = get_cache_status(cache_dir, today=dt.date(2030, 1, 15))
    assert status.has_zip and status.has_patterns
    assert not status.is_stale
    assert status.pattern_count == 4


def test_gtfs_offline_fallback_uses_cached_zip(tmp_path: Path):
    cache_dir = tmp_path / "gtfs_cache"
    write_fake_gtfs_zip(cache_dir / "GTFS.zip", feed_version="2030.01", feed_end_date="20300105")

    with patch("app.gtfs.requests.get", side_effect=OSError("offline")):
        patterns, meta = load_all_patterns(cache_dir, refresh=True, today=dt.date(2030, 1, 20))
    assert meta["feed_version"] == "2030.01"
    assert len(patterns) == 10


def test_gtfs_archive_preserves_old_timetables_and_matches_by_date(tmp_path: Path):
    import zipfile

    cache_dir = tmp_path / "gtfs_cache"
    # Winter timetable (Jan-Mar 2030) has route 5 serving S1 -> S2 -> S3
    write_fake_gtfs_zip(
        cache_dir / "GTFS.zip",
        feed_version="2030.winter",
        feed_start_date="20300101",
        feed_end_date="20300331",
    )
    archive1 = load_timetable_archive(cache_dir, refresh=False, today=dt.date(2030, 2, 1))
    assert (cache_dir / "history" / "20300101_20300331_2030.winter.json").exists()
    winter_patterns, covered_winter = archive1.patterns_for_date(dt.date(2030, 2, 10))
    assert covered_winter is True
    assert find_matching_routes(
        "124 Street & 109A Avenue", "107 Street & Jasper Avenue", winter_patterns, is_lrt=False
    ) == [("5", "Coliseum")]

    # Spring timetable (Apr-Jun 2030) renames/replaces route 5 with route 55 on S1 -> S2 -> S3
    spring_zip = cache_dir / "GTFS.zip"
    with zipfile.ZipFile(spring_zip, "w") as zf:
        zf.writestr(
            "feed_info.txt",
            "feed_publisher_name,feed_version,feed_start_date,feed_end_date\n"
            "ETS,2030.spring,20300401,20300630\n",
        )
        zf.writestr("routes.txt", "route_id,route_short_name,route_type\n055,055,3\n")
        zf.writestr(
            "stops.txt",
            "stop_id,stop_name\nS1,124 Street & 109A Avenue\nS2,107 Street & Jasper Avenue\n",
        )
        zf.writestr(
            "trips.txt",
            "route_id,trip_id,direction_id,trip_headsign\n055,T55,0,55 Downtown\n",
        )
        zf.writestr("stop_times.txt", "trip_id,stop_sequence,stop_id\nT55,1,S1\nT55,2,S2\n")

    archive2 = load_timetable_archive(cache_dir, refresh=False, today=dt.date(2030, 5, 1))
    assert (cache_dir / "history" / "20300401_20300630_2030.spring.json").exists()
    assert archive2.coverage_label() == "2030-01-01 to 2030-06-30"

    # A February ride still uses the archived winter timetable (route 5)
    feb_patterns, feb_covered = archive2.patterns_for_date(dt.date(2030, 2, 15))
    assert feb_covered is True
    assert find_matching_routes(
        "124 Street & 109A Avenue", "107 Street & Jasper Avenue", feb_patterns, is_lrt=False
    ) == [("5", "Coliseum")]

    # A May ride uses the current spring timetable (route 55)
    may_patterns, may_covered = archive2.patterns_for_date(dt.date(2030, 5, 15))
    assert may_covered is True
    assert find_matching_routes(
        "124 Street & 109A Avenue", "107 Street & Jasper Avenue", may_patterns, is_lrt=False
    ) == [("55", "Downtown")]

    # A ride outside all archived timetables falls back to current and flags covered=False
    old_patterns, old_covered = archive2.patterns_for_date(dt.date(2029, 10, 1))
    assert old_covered is False
    assert find_matching_routes(
        "124 Street & 109A Avenue", "107 Street & Jasper Avenue", old_patterns, is_lrt=False
    ) == [("55", "Downtown")]


def test_timetable_archive_loads_only_needed_snapshots(tmp_path: Path):
    import json

    import app.gtfs as gtfs_mod

    cache_dir = tmp_path / "gtfs_cache"
    write_fake_gtfs_zip(
        cache_dir / "GTFS.zip",
        feed_version="2030.spring",
        feed_start_date="20300401",
        feed_end_date="20300630",
    )
    # Build current bus_patterns.json and its history snapshot first.
    load_timetable_archive(cache_dir, refresh=False, today=dt.date(2030, 5, 1))

    history_dir = cache_dir / "history"
    stop_a = "124 Street & 109A Avenue"
    stop_b = "107 Street & Jasper Avenue"
    snap_2028 = history_dir / "20280101_20280331_2028.winter.json"
    snap_2029 = history_dir / "20290101_20290331_2029.winter.json"
    snap_2028.write_text(
        json.dumps(
            {
                "feed_version": "2028.winter",
                "feed_start_date": "20280101",
                "feed_end_date": "20280331",
                "trips": [{"route": "8", "dir": "Downtown", "stops": [stop_a, stop_b]}],
            }
        ),
        encoding="utf-8",
    )
    snap_2029.write_text(
        json.dumps(
            {
                "feed_version": "2029.winter",
                "feed_start_date": "20290101",
                "feed_end_date": "20290331",
                "trips": [{"route": "9", "dir": "Westmount", "stops": [stop_a, stop_b]}],
            }
        ),
        encoding="utf-8",
    )

    built_versions: list[str] = []
    real_patterns_from_data = gtfs_mod._patterns_from_data

    def spy_patterns_from_data(data: dict) -> list[RoutePattern]:
        built_versions.append(str(data.get("feed_version") or ""))
        return real_patterns_from_data(data)

    read_history_files: list[str] = []
    real_read_text = Path.read_text

    def spy_read_text(self: Path, *args, **kwargs) -> str:
        if self.parent == history_dir:
            read_history_files.append(self.name)
        return real_read_text(self, *args, **kwargs)

    with (
        patch.object(gtfs_mod, "_patterns_from_data", side_effect=spy_patterns_from_data),
        patch.object(Path, "read_text", spy_read_text),
    ):
        archive = load_timetable_archive(cache_dir, refresh=False, today=dt.date(2030, 5, 1))
        assert archive.coverage_label() == "2028-01-01 to 2030-06-30"
        # Opening the archive must not read or build patterns for unused historical snapshots.
        assert read_history_files == []
        assert built_versions == []

        # Matching a May 2030 ride loads only the 2030.spring timetable.
        may_patterns, may_covered = archive.patterns_for_date(dt.date(2030, 5, 15))
        assert may_covered is True
        assert find_matching_routes(stop_a, stop_b, may_patterns, is_lrt=False) == [
            ("5", "Coliseum")
        ]
        assert built_versions == ["2030.spring"]
        assert snap_2028.name not in read_history_files
        assert snap_2029.name not in read_history_files

        # Matching a February 2029 ride loads only the 2029 snapshot (still never 2028).
        feb29_patterns, feb29_covered = archive.patterns_for_date(dt.date(2029, 2, 10))
        assert feb29_covered is True
        assert find_matching_routes(stop_a, stop_b, feb29_patterns, is_lrt=False) == [
            ("9", "Westmount")
        ]
        assert built_versions == ["2030.spring", "2029.winter"]
        assert snap_2029.name in read_history_files
        assert snap_2028.name not in read_history_files

        # A second query in the same 2029 window reuses the cached snapshot without re-reading it.
        archive.patterns_for_date(dt.date(2029, 2, 11))
        assert built_versions == ["2030.spring", "2029.winter"]
        assert read_history_files.count(snap_2029.name) == 1

        # Loading a 3rd timetable evicts the oldest cached one so memory stays bounded.
        feb28_patterns, feb28_covered = archive.patterns_for_date(dt.date(2028, 2, 10))
        assert feb28_covered is True
        assert find_matching_routes(stop_a, stop_b, feb28_patterns, is_lrt=False) == [
            ("8", "Downtown")
        ]
        assert len(archive._loaded) == 2

    # A corrupt archived snapshot is ignored at load time and falls back safely when queried.
    (history_dir / "20270101_20270331_2027.winter.json").write_text("{not-json", encoding="utf-8")
    archive_corrupt = load_timetable_archive(cache_dir, refresh=False, today=dt.date(2030, 5, 1))
    fallback_patterns, covered = archive_corrupt.patterns_for_date(dt.date(2027, 2, 10))
    assert covered is False
    assert find_matching_routes(stop_a, stop_b, fallback_patterns, is_lrt=False) == [
        ("5", "Coliseum")
    ]
