"""Unit and API tests for opt-in missing tap-off inference (single-tapper mode)."""

from __future__ import annotations

import datetime as dt
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.arc_client import parse_arc_csv_bytes
from app.config import Settings
from app.infer import GTFSIndex, infer_missing_trip
from app.main import create_app
from app.transit import build_lrt_patterns, extract_bay


def _write_rich_gtfs(path: Path) -> Path:
    """Synthetic regional GTFS feed with bays, coordinates, schedules, and St. Albert agency."""
    files = {
        "feed_info.txt": (
            "feed_publisher_name,feed_version,feed_start_date,feed_end_date\n"
            "ETS,2030.01,20300101,20301231\n"
        ),
        "agency.txt": (
            "agency_id,agency_name\n"
            "ETS,Edmonton Transit Service\n"
            "STA,St. Albert Transit\n"
        ),
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_type\n"
            "R55,ETS,055,3\n"
            "R54,ETS,054,3\n"
            "R918,ETS,918A,3\n"
            "R205,STA,205,3\n"
            "R205_IN,STA,205,3\n"
        ),
        "stops.txt": (
            "stop_id,stop_name,platform_code,stop_lat,stop_lon\n"
            "SG_D,Southgate Transit Centre,D,53.4856,-113.5162\n"
            "WEM_A,West Edmonton Mall Transit Centre,A,53.5225,-113.6242\n"
            "WEM_B,West Edmonton Mall Transit Centre,B,53.5226,-113.6240\n"
            "STOP_WORK,176 Street & 102 Avenue,,53.5430,-113.6255\n"
            "STOP_NEAR_WORK,172 Street & 103 Avenue,,53.5445,-113.6190\n"
            "STOP_SOUTH,170 Street & 69 Avenue,,53.5030,-113.6150\n"
            "STA_HUB,St. Albert Centre Exchange,,53.6310,-113.6250\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,direction_id,trip_headsign\n"
            "R55,Weekday,T55_AM,0,55 West Edm Mall\n"
            "R55,Weekday,T55_LATE,0,55 West Edm Mall\n"
            "R54,Weekday,T54_1,0,54 Clareview\n"
            "R54,Weekday,T54_2,0,54 Clareview\n"
            "R918,Weekday,T918_1,0,918A Lessard\n"
            "R205,Weekday,T205_OUT,0,205 St. Albert\n"
            "R205_IN,Weekday,T205_IN,1,205 West Edmonton\n"
        ),
        "stop_times.txt": (
            "trip_id,stop_sequence,stop_id,arrival_time,departure_time\n"
            # Route 55 Southgate Bay D -> WEM Bay A (25 min)
            "T55_AM,1,SG_D,08:10:00,08:10:00\n"
            "T55_AM,2,WEM_A,08:35:00,08:35:00\n"
            # Route 55 late-night after-midnight departure (24:15 -> 00:15)
            "T55_LATE,1,SG_D,24:15:00,24:15:00\n"
            "T55_LATE,2,WEM_A,24:40:00,24:40:00\n"
            # Route 54 WEM Bay A -> 176 St & 102 Ave (near 172 St & 103 Ave, ~460m)
            "T54_1,1,WEM_A,09:42:00,09:42:00\n"
            "T54_1,2,STOP_WORK,09:56:00,09:56:00\n"
            "T54_2,1,WEM_A,14:00:00,14:00:00\n"
            "T54_2,2,STOP_WORK,14:15:00,14:15:00\n"
            # Route 918A also leaves WEM Bay A near 14:01, goes south instead
            "T918_1,1,WEM_A,14:01:00,14:01:00\n"
            "T918_1,2,STOP_SOUTH,14:16:00,14:16:00\n"
            # St. Albert 205 departing WEM Bay B -> St. Albert Centre
            "T205_OUT,1,WEM_B,08:40:00,08:40:00\n"
            "T205_OUT,2,STA_HUB,09:05:00,09:05:00\n"
            # St. Albert 205 arriving at WEM Bay B (terminus — must be excluded from boarding!)
            "T205_IN,1,STA_HUB,08:10:00,08:10:00\n"
            "T205_IN,2,WEM_B,08:35:00,08:35:00\n"
        ),
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


def test_extract_bay():
    assert extract_bay("Southgate Transit Centre Bay D") == "D"
    assert extract_bay("West Edmonton Mall Transit Centre bay b") == "B"
    assert extract_bay("107 Street & Jasper Avenue") == ""


def test_tier1_transfer_multi_agency_and_terminus_exclusion(tmp_path: Path):
    zip_path = _write_rich_gtfs(tmp_path / "GTFS.zip")
    csv_bytes = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Dec-02-2030,08:40 AM,Usage,Pass Use On Entry,West Edmonton Mall Transit Centre Bay B,St. Albert Transit,STA Commuter,U-Pass,,\n"
        "Dec-02-2030,08:40 AM,Sales,Pass Missing Tap Fare,West Edmonton Mall Transit Centre Bay A,Edmonton Transit Service,ETS Local,U-Pass,$0.00,\n"
        "Dec-02-2030,08:09 AM,Usage,Pass Use On Entry,Southgate Transit Centre Bay D,Edmonton Transit Service,ETS Local,U-Pass,,\n"
    ).encode("utf-8")

    taps = parse_arc_csv_bytes(csv_bytes)
    assert taps[0].agency == "St. Albert Transit"
    assert taps[1].tap_type == "missing"

    idx = GTFSIndex.from_zip(zip_path, {t.location for t in taps if t.tap_type == "entry"})
    lrt = build_lrt_patterns()

    # Leg 1: Southgate Bay D at 08:09 -> missing transfer at WEM Bay A at 08:40 => 55 West Edm Mall
    inf1 = infer_missing_trip(taps[2], taps[1], taps[0], idx, lrt)
    assert inf1 is not None
    assert inf1.route == "55"
    assert inf1.direction == "West Edm Mall"
    assert inf1.method == "transfer"
    assert inf1.confidence == "high"
    assert inf1.end_time == dt.datetime(2030, 12, 2, 8, 34)

    # Leg 2: WEM Bay B + St. Albert Transit => 205 St. Albert (NOT arriving 205 West Edmonton terminus!)
    inf2 = infer_missing_trip(taps[0], None, None, idx, lrt)
    assert inf2 is not None
    assert inf2.route == "205"
    assert inf2.direction == "St. Albert"
    assert inf2.confidence == "high"


def test_after_midnight_and_lrt_hub_mapping_and_ambiguity(tmp_path: Path):
    zip_path = _write_rich_gtfs(tmp_path / "GTFS.zip")
    lrt = build_lrt_patterns()

    # After-midnight 00:14 AM tap matching GTFS 24:15:00 departure
    csv_late = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Dec-03-2030,12:42 AM,Sales,Pass Missing Tap Fare,West Edmonton Mall Transit Centre Bay A,Edmonton Transit Service,ETS Local,U-Pass,$0.00,\n"
        "Dec-03-2030,12:14 AM,Usage,Pass Use On Entry,Southgate Transit Centre Bay D,Edmonton Transit Service,ETS Local,U-Pass,,\n"
    ).encode("utf-8")
    taps = parse_arc_csv_bytes(csv_late)
    idx = GTFSIndex.from_zip(zip_path, {"Southgate Transit Centre Bay D"})
    inf_late = infer_missing_trip(taps[1], taps[0], None, idx, lrt)
    assert inf_late is not None
    assert inf_late.route == "55"

    # LRT transfer: University Station -> Southgate Transit Centre maps to Southgate Station (unambiguous Capital Line)
    csv_lrt = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Dec-03-2030,09:25 AM,Sales,Pass Missing Tap Fare,Southgate Transit Centre Bay D,Edmonton Transit Service,ETS LRT,U-Pass,$0.00,\n"
        "Dec-03-2030,09:10 AM,Usage,Pass Use On Entry,University Station,Edmonton Transit Service,ETS LRT,U-Pass,,\n"
    ).encode("utf-8")
    ltaps = parse_arc_csv_bytes(csv_lrt)
    inf_lrt = infer_missing_trip(ltaps[1], ltaps[0], None, None, lrt)
    assert inf_lrt is not None
    assert inf_lrt.route == "Capital Line"
    assert inf_lrt.exit_stop == "Southgate Station"
    assert inf_lrt.candidate_routes == ()

    # Ambiguous LRT transfer: Corona Station -> University Transit Centre matches BOTH Capital and Metro
    csv_lrt_ambig = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Dec-03-2030,09:20 AM,Sales,Pass Missing Tap Fare,University Transit Centre Bay B,Edmonton Transit Service,ETS LRT,U-Pass,$0.00,\n"
        "Dec-03-2030,09:10 AM,Usage,Pass Use On Entry,Corona Station,Edmonton Transit Service,ETS LRT,U-Pass,,\n"
    ).encode("utf-8")
    ataps = parse_arc_csv_bytes(csv_lrt_ambig)
    inf_ambig = infer_missing_trip(ataps[1], ataps[0], None, None, lrt)
    assert inf_ambig is not None
    assert len(inf_ambig.candidate_routes) == 2


def test_public_parse_strictly_isolates_default_vs_single_tapper_mode(tmp_path: Path):
    cache_dir = tmp_path / "gtfs_cache"
    _write_rich_gtfs(cache_dir / "GTFS.zip")

    settings = Settings(
        app_secret_key="infer-test-key",
        base_url="http://127.0.0.1:8080",
        host="127.0.0.1",
        port=8080,
        local_tz_name="America/Edmonton",
        data_dir=tmp_path,
        db_path=tmp_path / "infer.db",
        gtfs_cache_dir=cache_dir,
        google_client_id="",
        google_client_secret="",
        allowed_google_emails=frozenset({"owner@example.com"}),
        myarc_owner_emails=frozenset({"owner@example.com"}),
        myarc_email="",
        myarc_password="",
        myarc_lockout_cooldown_minutes=30,
        allow_dev_auth=False,
        dev_auth_email="",
    )
    app = create_app(settings)
    client = TestClient(app)

    # Single-tapper CSV: Tier 2 (WEM Bay A at 09:45 -> evening boarding at 172 St & 103 Ave)
    # plus Tier 3 (WEM Bay A at 14:00, which Pass 2 priors should refine to 54 Clareview over 918A Lessard!)
    single_tap_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Dec-03-2030,03:48 PM,Sales,Pass Missing Tap Fare,,Edmonton Transit Service,ETS Local,U-Pass,$0.00,\n"
        "Dec-03-2030,02:00 PM,Usage,Pass Use On Entry,West Edmonton Mall Transit Centre Bay A,Edmonton Transit Service,ETS Local,U-Pass,,\n"
        "Dec-02-2030,08:05 PM,Sales,Pass Missing Tap Fare,,Edmonton Transit Service,ETS Local,U-Pass,$0.00,\n"
        "Dec-02-2030,06:17 PM,Usage,Pass Use On Entry,172 Street & 103 Avenue,Edmonton Transit Service,ETS Local,U-Pass,,\n"
        "Dec-02-2030,11:33 AM,Sales,Pass Missing Tap Fare,,Edmonton Transit Service,ETS Local,U-Pass,$0.00,\n"
        "Dec-02-2030,09:45 AM,Usage,Pass Use On Entry,West Edmonton Mall Transit Centre Bay A,Edmonton Transit Service,ETS Local,U-Pass,,\n"
    ).encode("utf-8")

    # 1. Default mode (infer_missing_taps=false): MUST stay untouched (all incomplete, 0 guessed)
    r_default = client.post(
        "/api/public/parse",
        files={"file": ("single.csv", single_tap_csv, "text/csv")},
        data={"infer_missing_taps": "false"},
    )
    assert r_default.status_code == 200
    d_default = r_default.json()
    assert d_default["counts"]["inferred"] == 0
    assert all(r["status"] == "incomplete" for r in d_default["rides"])

    # 2. Opt-in mode (infer_missing_taps=true): infers 54 Clareview for BOTH WEM Bay A trips (Tier 2 + Pass 2 priors!)
    r_infer = client.post(
        "/api/public/parse",
        files={"file": ("single.csv", single_tap_csv, "text/csv")},
        data={"infer_missing_taps": "true"},
    )
    assert r_infer.status_code == 200
    d_infer = r_infer.json()
    assert d_infer["counts"]["inferred"] >= 2
    wem_rides = [r for r in d_infer["rides"] if "West Edmonton Mall" in r["entry_stop"]]
    assert len(wem_rides) == 2
    assert all(r["route"] == "54" and r["direction"] == "Clareview" for r in wem_rides)
    assert all(r["is_guessed"] is True and r["status"] == "confirmed" for r in wem_rides)
    # Tier 2 morning ride should also infer the work exit stop
    assert wem_rides[0]["exit_stop"] == "176 Street & 102 Avenue"

    # 3. Verify PNG renders cleanly from inferred rides
    png = client.post(
        "/api/public/render-png",
        json={"year": 2030, "month": 12, "rides": d_infer["rides"]},
    )
    assert png.status_code == 200
    assert png.content.startswith(b"\x89PNG\r\n\x1a\n")
