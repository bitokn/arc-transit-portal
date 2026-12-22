"""Unit tests for Arc CSV parsing, myarc scraper flow, and sync edge cases."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from unittest.mock import patch

import pytest

from app.arc_client import (
    ArcAuthError,
    DATE_FROM_FIELD,
    DATE_TO_FIELD,
    EXPORT_BUTTON,
    EXPORT_LINK,
    LOGIN_BUTTON,
    PASSWORD_FIELD,
    USERNAME_FIELD,
    fetch_arc_export,
    fetch_arc_exports,
    find_card_history_links,
    parse_arc_csv_bytes,
)
from app.config import Settings
from app.db import Database
from app.gtfs import load_all_patterns
from app.sync_service import (
    check_myarc_cooldown,
    clear_myarc_cooldown,
    ingest_arc_csv,
    pair_taps,
    record_myarc_auth_failure,
    run_arc_fetch_sync,
)
from tests.gtfs_fixture import write_fake_gtfs_zip


class _FakeResponse:
    def __init__(self, text: str = "", content: bytes | None = None, headers: dict | None = None):
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        return None


class _FakeSession:
    def __init__(self, *, reject_login: bool = False):
        self.headers: dict[str, str] = {}
        self.reject_login = reject_login
        self.calls: list[tuple[str, str, dict | None]] = []

    def get(self, url: str, timeout: int = 30):
        self.calls.append(("GET", url, None))
        if "customer-login/" in url:
            return _FakeResponse(
                f'<form><input name="__VIEWSTATE" value="vs1">'
                f'<input name="{USERNAME_FIELD}" value="">'
                f'<input name="{PASSWORD_FIELD}" value=""></form>'
            )
        if "transaction-history?card=" in url:
            return _FakeResponse('<form><input name="__VIEWSTATE" value="vs2"></form>')
        raise AssertionError(f"Unexpected GET {url}")

    def post(self, url: str, data: dict | None = None, timeout: int = 30):
        self.calls.append(("POST", url, data))
        data = data or {}
        if data.get("__EVENTTARGET") == LOGIN_BUTTON:
            if self.reject_login:
                return _FakeResponse(f'<form><input name="{USERNAME_FIELD}"></form>')
            return _FakeResponse('<a href="/customer-login/manage-gopass/transaction-history?card=12345">Card</a>')
        if data.get("__EVENTTARGET") == EXPORT_LINK:
            return _FakeResponse(
                f'<form><input name="__VIEWSTATE" value="vs3">'
                f'<input name="{DATE_FROM_FIELD}" value="">'
                f'<input name="{DATE_TO_FIELD}" value=""></form>'
            )
        if data.get("__EVENTTARGET") == EXPORT_BUTTON:
            csv_body = (
                "\ufeffDate,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
                "Jan-15-2030,08:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
                "Jan-15-2030,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
            )
            return _FakeResponse(
                content=csv_body.encode("utf-8"),
                headers={"Content-Disposition": 'attachment; filename="transaction_export999.csv"'},
            )
        raise AssertionError(f"Unexpected POST {url} {data}")

    def close(self) -> None:
        return None


def _make_settings(tmp_path: Path) -> Settings:
    cache_dir = tmp_path / "gtfs_cache"
    write_fake_gtfs_zip(cache_dir / "GTFS.zip")
    return Settings(
        app_secret_key="test-secret",
        base_url="http://127.0.0.1:8080",
        host="127.0.0.1",
        port=8080,
        local_tz_name="America/Edmonton",
        data_dir=tmp_path,
        db_path=tmp_path / "test.db",
        gtfs_cache_dir=cache_dir,
        google_client_id="",
        google_client_secret="",
        allowed_google_emails=frozenset({"owner@example.com"}),
        myarc_owner_emails=frozenset({"owner@example.com"}),
        myarc_email="arc@example.com",
        myarc_password="pw",
        myarc_lockout_cooldown_minutes=30,
        allow_dev_auth=True,
        dev_auth_email="owner@example.com",
    )


def test_myarc_webforms_fetch_and_rejection():
    sess = _FakeSession(reject_login=False)
    sess.headers["User-Agent"] = "python-requests/2.32.3"
    filename, content = fetch_arc_export(
        "arc@example.com", "pw", dt.date(2030, 1, 14), dt.date(2030, 1, 16), session=sess
    )
    assert not sess.headers["User-Agent"].startswith("python-requests")
    assert filename == "transaction_export999.csv"
    assert content.lstrip(b"\xef\xbb\xbf").startswith(b"Date,")

    bad_sess = _FakeSession(reject_login=True)
    with pytest.raises(ArcAuthError):
        fetch_arc_export(
            "arc@example.com", "wrong", dt.date(2030, 1, 14), dt.date(2030, 1, 16), session=bad_sess
        )


def test_midnight_crossing_pairing():
    csv_bytes = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-16-2030,12:12 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,11:52 PM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")
    taps = parse_arc_csv_bytes(csv_bytes)
    paired, warnings = pair_taps(taps)
    assert not warnings
    assert len(paired) == 1
    assert paired[0].entry.timestamp == dt.datetime(2030, 1, 15, 23, 52)
    assert paired[0].exit is not None
    assert paired[0].exit.timestamp == dt.datetime(2030, 1, 16, 0, 12)


def test_sync_disambiguation_history_ranking_and_in_place_upgrade(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    user = db.upsert_user("owner@example.com")
    patterns, _ = load_all_patterns(settings.gtfs_cache_dir, today=dt.date(2030, 1, 15))

    # Seed history showing user usually takes route 901 (not 7) on 107 Ave
    for day in (10, 11, 12):
        db.insert_ride(
            user["id"],
            {
                "raw_entry_stop": "107 Avenue & 124 Street",
                "raw_entry_time": f"2030-01-{day}T08:15:00",
                "raw_exit_stop": "107 Avenue & 142 Street",
                "raw_exit_time": f"2030-01-{day}T08:27:00",
                "service_type": "ETS Local",
                "route": "901",
                "direction": "West Edm Mall",
                "entry_stop": "107 Avenue & 124 Street",
                "exit_stop": "107 Avenue & 142 Street",
                "start_time": f"2030-01-{day}T08:15:00",
                "end_time": f"2030-01-{day}T08:27:00",
                "duration_seconds": 720,
                "status": "confirmed",
            },
        )

    # First sync: one ambiguous ride (7 vs 901), one in-progress ride (no exit), one bad GPS ride
    csv1 = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,09:30 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:05 AM,Usage,Pass Use On Exit,RSFS Default Location,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:50 AM,Usage,Pass Use On Entry,RSFS Default Location,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:26 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:14 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")

    run1 = ingest_arc_csv(
        db,
        settings,
        user["id"],
        csv1,
        trigger_type="arc_upload",
        source_name="day1.csv",
        patterns_override=patterns,
    )
    assert run1["status"] == "ok"
    assert run1["added_count"] == 3
    assert run1["disambiguate_count"] == 1
    assert run1["review_count"] == 2

    queue = db.list_queue_rides(user["id"])
    ambig = next(r for r in queue if r["status"] == "needs_disambiguation")
    # History ranking puts 901 ahead of 7 even though "7" sorts earlier alphabetically
    assert ambig["candidate_routes"][0]["route"] == "901"
    assert ambig["candidate_routes"][1]["route"] == "7"

    bad = next(r for r in queue if r["status"] == "needs_review")
    assert bad["review_reason"] == "suspicious_stop"
    # Soft-delete the phantom/bad tap
    db.soft_delete_ride(user["id"], bad["id"], note="GPS glitch")

    # Second sync: exit arrives for the 09:30 AM ride, plus overlapping earlier rides
    csv2 = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,09:42 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:30 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:05 AM,Usage,Pass Use On Exit,RSFS Default Location,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:50 AM,Usage,Pass Use On Entry,RSFS Default Location,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:26 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:14 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")

    run2 = ingest_arc_csv(
        db,
        settings,
        user["id"],
        csv2,
        trigger_type="arc_upload",
        source_name="day1_later.csv",
        patterns_override=patterns,
    )
    assert run2["status"] == "ok"
    assert run2["added_count"] == 0
    assert run2["upgraded_count"] == 1
    assert run2["skipped_count"] == 2

    # Verify the upgraded ride is confirmed on Route 5 with zero duplicates
    rides = db.list_rides(user["id"], month="2030-01", include_deleted=False)
    nine_thirty = [r for r in rides if r["start_time"] == "2030-01-15T09:30:00"]
    assert len(nine_thirty) == 1
    assert nine_thirty[0]["route"] == "5"
    assert nine_thirty[0]["status"] == "confirmed"
    # Verify deleted ride stayed deleted
    assert db.get_ride(user["id"], bad["id"])["status"] == "deleted"


def test_time_shift_detector_blocks_plus_one_hour_duplicates(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    user = db.upsert_user("owner@example.com")
    patterns, _ = load_all_patterns(settings.gtfs_cache_dir, today=dt.date(2030, 1, 15))

    normal_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,05:15 PM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,05:00 PM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")
    r1 = ingest_arc_csv(
        db, settings, user["id"], normal_csv, trigger_type="arc_upload", source_name="ok.csv", patterns_override=patterns
    )
    assert r1["added_count"] == 2

    # Same two rides shifted +1 hour (myarc server-side timezone bug)
    shifted_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,06:15 PM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,06:00 PM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Jan-15-2030,09:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")
    r2 = ingest_arc_csv(
        db, settings, user["id"], shifted_csv, trigger_type="arc_upload", source_name="shifted.csv", patterns_override=patterns
    )
    assert r2["status"] == "warning"
    assert "+60 minutes" in (r2["error_message"] or "")
    assert len(db.list_rides(user["id"], month="2030-01")) == 2


def test_myarc_auth_cooldown(tmp_path: Path):
    db = Database(tmp_path / "cd.db")
    assert check_myarc_cooldown(db) is None
    record_myarc_auth_failure(db, 30)
    assert check_myarc_cooldown(db) is not None
    clear_myarc_cooldown(db)
    assert check_myarc_cooldown(db) is None


def test_sync_notes_when_bus_rides_fall_outside_timetable_dates(tmp_path: Path):
    settings = _make_settings(tmp_path)  # fake GTFS covers 2030-01-01 to 2030-12-31
    db = Database(settings.db_path)
    user = db.upsert_user("owner@example.com")

    # One bus ride from 2029 (outside 2030 timetable) + one LRT ride from 2029 (LRT is unaffected)
    old_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Oct-15-2029,09:15 AM,Usage,Pass Use On Exit,University Station,ETS,ETS LRT,Pass,,\n"
        "Oct-15-2029,09:05 AM,Usage,Pass Use On Entry,Corona Station,ETS,ETS LRT,Pass,,\n"
        "Oct-15-2029,08:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n"
        "Oct-15-2029,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    ).encode("utf-8")

    run = ingest_arc_csv(
        db,
        settings,
        user["id"],
        old_csv,
        trigger_type="arc_upload",
        source_name="old.csv",
        refresh_gtfs=False,
    )
    assert run["status"] == "ok"
    assert run["added_count"] == 2
    assert "1 bus ride falls outside available ETS timetable dates (2030-01-01 to 2030-12-31)" in (
        run["summary_text"] or ""
    )


class _MultiCardFakeSession:
    def __init__(self, card_csvs: dict[str, str]):
        self.headers: dict[str, str] = {}
        self.card_csvs = card_csvs
        self.active_card: str | None = None
        self.login_posts = 0

    def get(self, url: str, timeout: int = 30):
        if "customer-login/" in url and "transaction-history" not in url:
            return _FakeResponse(
                f'<form><input name="__VIEWSTATE" value="vs1">'
                f'<input name="{USERNAME_FIELD}" value="">'
                f'<input name="{PASSWORD_FIELD}" value=""></form>'
            )
        if "transaction-history?card=" in url:
            self.active_card = url.split("card=", 1)[1]
            return _FakeResponse(f'<form><input name="__VIEWSTATE" value="vs_{self.active_card}"></form>')
        raise AssertionError(f"Unexpected GET {url}")

    def post(self, url: str, data: dict | None = None, timeout: int = 30):
        data = data or {}
        if data.get("__EVENTTARGET") == LOGIN_BUTTON:
            self.login_posts += 1
            links = "".join(
                f'<a href="/customer-login/manage-gopass/transaction-history?card={cid}">Card {cid}</a>'
                for cid in self.card_csvs
            )
            # Repeat the first card link to verify deduplication
            first_cid = next(iter(self.card_csvs))
            links += f'<a href="/customer-login/manage-gopass/transaction-history?card={first_cid}">Again</a>'
            return _FakeResponse(links)
        if data.get("__EVENTTARGET") == EXPORT_LINK:
            return _FakeResponse(
                f'<form><input name="__VIEWSTATE" value="vs_exp_{self.active_card}">'
                f'<input name="{DATE_FROM_FIELD}" value="">'
                f'<input name="{DATE_TO_FIELD}" value=""></form>'
            )
        if data.get("__EVENTTARGET") == EXPORT_BUTTON:
            assert self.active_card is not None
            return _FakeResponse(
                content=self.card_csvs[self.active_card].encode("utf-8"),
                headers={"Content-Disposition": f'attachment; filename="card_{self.active_card}.csv"'},
            )
        raise AssertionError(f"Unexpected POST {url} {data}")

    def close(self) -> None:
        return None


def test_myarc_fetches_all_cards_and_pairs_each_card_independently(tmp_path: Path):
    card1_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,08:00 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n"
    )
    card2_csv = (
        "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n"
        "Jan-15-2030,08:25 AM,Usage,Pass Use On Exit,University Station,ETS,ETS LRT,Pass,,\n"
        "Jan-15-2030,08:10 AM,Usage,Pass Use On Entry,Corona Station,ETS,ETS LRT,Pass,,\n"
    )
    sess = _MultiCardFakeSession({"111": card1_csv, "222": card2_csv})
    exports = fetch_arc_exports(
        "arc@example.com", "pw", dt.date(2030, 1, 14), dt.date(2030, 1, 16), session=sess
    )
    assert sess.login_posts == 1
    assert [name for name, _ in exports] == ["card_111.csv", "card_222.csv"]
    assert find_card_history_links(
        '<a href="/x/transaction-history?card=1">A</a><a href="/x/transaction-history?card=2">B</a>'
        '<a href="/x/transaction-history?card=1">A dup</a>'
    ) == ["/x/transaction-history?card=1", "/x/transaction-history?card=2"]

    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    user = db.upsert_user("owner@example.com")
    with patch("app.sync_service.fetch_arc_exports", return_value=exports):
        run = run_arc_fetch_sync(
            db,
            settings,
            user["id"],
            date_from=dt.date(2030, 1, 14),
            date_to=dt.date(2030, 1, 16),
            refresh_gtfs=False,
        )

    assert run["status"] == "ok"
    assert run["added_count"] == 2
    assert "Cards fetched: 2" in (run["summary_text"] or "")
    rides = db.list_rides(user["id"], month="2030-01")
    by_entry = {r["entry_stop"]: r for r in rides}
    # Card 1's incomplete tap-in stayed incomplete instead of pairing with card 2's tap-out
    assert by_entry["124 Street & 109A Avenue"]["status"] == "incomplete"
    assert by_entry["124 Street & 109A Avenue"]["exit_stop"] is None
    # Card 2's LRT ride paired cleanly
    assert by_entry["Corona Station"]["exit_stop"] == "University Station"
    assert by_entry["Corona Station"]["status"] == "needs_disambiguation"


