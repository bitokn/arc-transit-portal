"""Synthetic GTFS zip builder for fast, offline unit & API tests."""

from __future__ import annotations

import zipfile
from pathlib import Path


def write_fake_gtfs_zip(
    path: Path,
    *,
    feed_version: str = "2030.01",
    feed_start_date: str = "20300101",
    feed_end_date: str = "20301231",
) -> Path:
    """Creates a minimal valid ETS-like GTFS zip with shared corridors, short-turns, and a loop."""
    files = {
        "feed_info.txt": (
            "feed_publisher_name,feed_version,feed_start_date,feed_end_date\n"
            f"ETS,{feed_version},{feed_start_date},{feed_end_date}\n"
        ),
        "routes.txt": (
            "route_id,route_short_name,route_type\n"
            "005,005,3\n"
            "007,007,3\n"
            "901,901,3\n"
            "051,051,3\n"
            "CAP,Capital,0\n"
        ),
        "stops.txt": (
            "stop_id,stop_name\n"
            "S1,124 Street & 109A Avenue\n"
            "S2,107 Street & Jasper Avenue\n"
            "S3,University Transit Centre Bay B\n"
            "S4,University Transit Centre Bay D\n"
            "S5,107 Avenue & 124 Street\n"
            "S6,107 Avenue & 142 Street\n"
            "S7,West Edmonton Mall Transit Centre\n"
            "S8,Loop Hub Stop\n"
            "S9,Loop Mid Stop\n"
        ),
        "trips.txt": (
            "route_id,trip_id,direction_id,trip_headsign\n"
            "005,T5_FULL,0,5 Coliseum\n"
            "005,T5_SHORT,0,5 Coliseum\n"
            "007,T7_WEM,0,7 West Edm Mall\n"
            "901,T901_WEM,0,901 West Edm Mall\n"
            "051,T51_LOOP,0,51 University\n"
            "CAP,TCAP,0,Capital Line\n"
        ),
        "stop_times.txt": (
            "trip_id,stop_sequence,stop_id\n"
            # Route 5 full
            "T5_FULL,1,S1\n"
            "T5_FULL,2,S2\n"
            "T5_FULL,3,S3\n"
            # Route 5 short-turn (contained inside full, should be dropped)
            "T5_SHORT,1,S1\n"
            "T5_SHORT,2,S2\n"
            # Route 7 & 901 share S5 -> S6 -> S7
            "T7_WEM,1,S5\n"
            "T7_WEM,2,S6\n"
            "T7_WEM,3,S7\n"
            "T901_WEM,1,S5\n"
            "T901_WEM,2,S6\n"
            "T901_WEM,3,S7\n"
            # Route 51 loop: S8 -> S9 -> S8 -> S4
            "T51_LOOP,1,S8\n"
            "T51_LOOP,2,S9\n"
            "T51_LOOP,3,S8\n"
            "T51_LOOP,4,S4\n"
            # LRT trip in GTFS (should be ignored because route_type=0)
            "TCAP,1,S3\n"
            "TCAP,2,S2\n"
        ),
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path
