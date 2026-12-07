"""Unit tests for legacy JSON/CSV/corrections import and Pillow calendar rendering."""

from __future__ import annotations

import io
import json
from pathlib import Path

from PIL import Image

from app.calendar_render import (
    DEFAULT_COLORS,
    LRT_COLORS,
    adjust_color,
    build_month_calendar_payload,
    get_route_color_map,
    render_calendar_png,
)
from app.db import Database
from app.legacy_import import (
    import_corrections_csv,
    import_legacy_bundle_json,
    import_legacy_month_csv,
)


def test_legacy_bundle_json_and_corrections_import(tmp_path: Path):
    db = Database(tmp_path / "legacy.db")
    user = db.upsert_user("owner@example.com")

    bundle = {
        "files": [
            {
                "file_name": "2030_01_updated_0115.csv",
                "columns": [
                    "Route",
                    "Direction",
                    "Entry Stop",
                    "Exit Stop",
                    "Start Time",
                    "End Time",
                    "Duration",
                    "Is Guessed",
                ],
                "rows": [
                    {
                        "Route": "5",
                        "Direction": "Coliseum",
                        "Entry Stop": "124 Street & 109A Avenue",
                        "Exit Stop": "107 Street & Jasper Avenue",
                        "Start Time": "2030-01-15T08:45:00",
                        "End Time": "2030-01-15T08:58:00",
                        "Duration": "0:13:00",
                        "Is Guessed": "False",
                    },
                    {
                        "Route": "Unknown Route",
                        "Direction": "Unknown Dir",
                        "Entry Stop": "114 Street & 89 Avenue",
                        "Exit Stop": "Unknown",
                        "Start Time": "2030-01-16T12:54:00",
                        "End Time": "Unknown",
                        "Duration": "Unknown",
                        "Is Guessed": "False",
                    },
                    {
                        "Route": "Capital Line",
                        "Direction": "Century Park",
                        "Entry Stop": "Corona Station",
                        "Exit Stop": "University Station",
                        "Start Time": "2030-01-15T09:04:00",
                        "End Time": "2030-01-15T09:12:00",
                        "Duration": "0:08:00",
                        "Is Guessed": "True",
                    },
                ],
            }
        ]
    }
    raw = json.dumps(bundle).encode("utf-8")

    s1 = import_legacy_bundle_json(db, user["id"], raw)
    assert s1.imported == 3
    assert s1.flagged_incomplete == 1

    # Re-importing is idempotent
    s2 = import_legacy_bundle_json(db, user["id"], raw)
    assert s2.imported == 0
    assert s2.skipped_duplicates == 3

    # Apply legacy corrections.csv (delete the incomplete phantom ride)
    corr_csv = (
        "match_entry_stop,match_start_time,route,direction,entry_stop,exit_stop,start_time,end_time,note\n"
        "114 Street & 89 Avenue,2030-01-16T12:54:00,DELETE,,,,,,Tapped wrong bus\n"
    ).encode("utf-8")
    cs = import_corrections_csv(db, user["id"], corr_csv)
    assert cs.corrections_applied == 1

    active = db.list_rides(user["id"], month="2030-01", include_deleted=False)
    assert len(active) == 2


def test_original_per_month_colors_and_pillow_png_render(tmp_path: Path):
    db = Database(tmp_path / "cal.db")
    user = db.upsert_user("owner@example.com")

    # Verify exact original lexicographical order: "4" -> index 0, "404" -> index 1, "5" -> index 2
    cmap = get_route_color_map(
        [
            ("Capital Line", "Century Park"),
            ("Capital Line", "Clareview"),
            ("5", "Coliseum"),
            ("404", "Southgate"),
            ("4", "Capilano"),
        ]
    )
    assert cmap["Capital Line"]["Century Park"] == LRT_COLORS["Capital Line"]
    assert cmap["Capital Line"]["Clareview"] == adjust_color(LRT_COLORS["Capital Line"], 0.4)
    assert cmap["4"]["Capilano"] == DEFAULT_COLORS[0]
    assert cmap["404"]["Southgate"] == DEFAULT_COLORS[1]
    assert cmap["5"]["Coliseum"] == DEFAULT_COLORS[2]

    csv_bytes = (
        "Route,Direction,Entry Stop,Exit Stop,Start Time,End Time,Duration,Is Guessed\n"
        "5,Coliseum,124 Street & 109A Avenue,107 Street & Jasper Avenue,2030-01-15T08:45:00,2030-01-15T08:58:00,0:13:00,False\n"
        "Capital Line,Century Park,Corona Station,University Station,2030-01-15T09:04:00,2030-01-15T09:12:00,0:08:00,False\n"
    ).encode("utf-8")
    import_legacy_month_csv(db, user["id"], csv_bytes)

    payload = build_month_calendar_payload(db, user["id"], 2030, 1)
    assert payload["total_rides"] == 2
    assert len(payload["days"]["15"]) == 2
    assert payload["days"]["15"][0]["color"] == DEFAULT_COLORS[0]
    assert payload["days"]["15"][1]["color"] == LRT_COLORS["Capital Line"]

    png_bytes = render_calendar_png(payload)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(png_bytes))
    assert img.width > 1000
    assert img.height > 700
