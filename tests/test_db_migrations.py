"""Tests for SQLite schema versioning and transactional migrations (O3)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import db as db_mod
from app.db import CURRENT_SCHEMA_VERSION, Database


def test_O3_schema_version_is_recorded(tmp_path: Path):
    """Without one, no later change to the tables can tell which databases already have it."""
    db = Database(tmp_path / "new.db")
    with db.connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 1
        assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_existing_unversioned_database_upgrades_without_losing_data(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    # Simulate a pre-O3 database with user_version = 0 and existing data
    db1 = Database(db_path)
    user = db1.upsert_user("owner@example.com")
    db1.set_kv("example_key", "preserved")
    with db1.connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS route_colors "
            "(route TEXT PRIMARY KEY, hex_color TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO route_colors (route, hex_color) VALUES ('5', '#FFE119')")
        conn.execute("PRAGMA user_version = 0")

    db2 = Database(db_path)
    with db2.connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "route_colors" not in tables
    assert db2.get_user_by_email("owner@example.com")["id"] == user["id"]
    assert db2.get_kv("example_key") == "preserved"


def test_failed_migration_rolls_back_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "rollback.db"
    Database(db_path)

    def _broken_v2(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE temp_should_rollback (id INTEGER PRIMARY KEY)")
        raise RuntimeError("boom")

    monkeypatch.setattr(
        db_mod, "MIGRATIONS", (*db_mod.MIGRATIONS, (CURRENT_SCHEMA_VERSION + 1, _broken_v2))
    )
    monkeypatch.setattr(db_mod, "CURRENT_SCHEMA_VERSION", CURRENT_SCHEMA_VERSION + 1)

    with pytest.raises(RuntimeError, match="boom"):
        Database(db_path)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "temp_should_rollback" not in tables


def test_newer_schema_version_is_refused(tmp_path: Path):
    db_path = tmp_path / "future.db"
    db = Database(db_path)
    with db.connection() as conn:
        conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION + 5}")

    with pytest.raises(RuntimeError, match="newer than this app supports"):
        Database(db_path)
