"""Unit tests for transit matching rules and GTFS caching/parsing."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from unittest.mock import patch

from app.gtfs import build_patterns_data, get_cache_status, load_all_patterns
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
    assert normalize_stop_name("  107\xa0Street  &  Jasper Avenue  ") == "107 street & jasper avenue"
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
    bus = RoutePattern.create("5", "Coliseum", ["Corona Station", "University Station"], is_lrt=False)
    patterns = [bus, *build_lrt_patterns()]

    lrt_matches = find_matching_routes("Corona Station", "University Station", patterns, is_lrt=True)
    assert ("Capital Line", "Century Park") in lrt_matches
    assert ("Metro Line", "Health Sciences") in lrt_matches
    assert ("5", "Coliseum") not in lrt_matches

    bus_matches = find_matching_routes("Corona Station", "University Station", patterns, is_lrt=False)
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
