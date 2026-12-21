"""Unified SQLite (WAL) storage layer for rides, sync runs, users, and stable route colors."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.transit import normalize_stop_name


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def make_raw_tap_key(
    raw_entry_stop: str,
    raw_entry_time: str,
    raw_exit_stop: str | None,
    raw_exit_time: str | None,
) -> str:
    entry_norm = normalize_stop_name(raw_entry_stop)
    exit_norm = normalize_stop_name(raw_exit_stop) if raw_exit_stop else ""
    return f"{entry_norm}|{raw_entry_time}|{exit_norm}|{raw_exit_time or ''}"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    google_sub TEXT,
    display_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_login_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    raw_entry_stop TEXT NOT NULL,
    raw_entry_time TEXT NOT NULL,
    raw_exit_stop TEXT,
    raw_exit_time TEXT,
    service_type TEXT NOT NULL DEFAULT '',
    raw_tap_key TEXT NOT NULL,
    route TEXT,
    direction TEXT,
    entry_stop TEXT NOT NULL,
    exit_stop TEXT,
    start_time TEXT NOT NULL,
    end_time TEXT,
    duration_seconds INTEGER,
    is_guessed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    candidate_routes_json TEXT,
    suggested_exit_json TEXT,
    review_reason TEXT,
    note TEXT NOT NULL DEFAULT '',
    is_manually_edited INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'arc_fetch',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, raw_tap_key)
);

CREATE INDEX IF NOT EXISTS idx_rides_user_start ON rides(user_id, start_time);
CREATE INDEX IF NOT EXISTS idx_rides_user_status ON rides(user_id, status);
CREATE INDEX IF NOT EXISTS idx_rides_user_raw_entry ON rides(user_id, raw_entry_time);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trigger_type TEXT NOT NULL,
    date_from TEXT,
    date_to TEXT,
    source_name TEXT,
    status TEXT NOT NULL,
    added_count INTEGER NOT NULL DEFAULT 0,
    upgraded_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    disambiguate_count INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    summary_text TEXT NOT NULL DEFAULT '',
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_sync_runs_user_started ON sync_runs(user_id, started_at DESC);

CREATE TABLE IF NOT EXISTS route_colors (
    route TEXT PRIMARY KEY,
    hex_color TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _row_to_ride_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["is_guessed"] = bool(d["is_guessed"])
    d["is_manually_edited"] = bool(d["is_manually_edited"])
    d["candidate_routes"] = (
        json.loads(d["candidate_routes_json"]) if d.get("candidate_routes_json") else []
    )
    d["suggested_exit"] = (
        json.loads(d["suggested_exit_json"]) if d.get("suggested_exit_json") else None
    )
    return d


class Database:
    """Thin, explicit SQLite wrapper with WAL mode and per-user data isolation."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def batch(self) -> Iterator[sqlite3.Connection]:
        """Groups multiple DB operations in a single SQLite transaction on this thread.

        Takes the write lock up front, so what a sync reads stays true until it writes. Two
        syncs at once (two tabs, or the web app and the CLI) run one after the other.
        """
        existing = getattr(self._local, "conn", None)
        if existing is not None:
            yield existing
            return
        conn = self._connect()
        self._local.conn = conn
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._local.conn = None
            conn.close()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        existing = getattr(self._local, "conn", None)
        if existing is not None:
            yield existing
            return
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA_SQL)

    # --- Users ---

    def upsert_user(
        self, email: str, *, google_sub: str | None = None, display_name: str = ""
    ) -> dict[str, Any]:
        norm_email = email.strip().lower()
        now = utc_now_iso()
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ?", (norm_email,)
            ).fetchone()
            if row:
                conn.execute(
                    """
                    UPDATE users
                    SET google_sub = COALESCE(?, google_sub),
                        display_name = CASE WHEN ? != '' THEN ? ELSE display_name END,
                        last_login_at = ?
                    WHERE id = ?
                    """,
                    (google_sub, display_name, display_name, now, row["id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM users WHERE id = ?", (row["id"],)
                ).fetchone()
                return dict(updated)
            cur = conn.execute(
                """
                INSERT INTO users (email, google_sub, display_name, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (norm_email, google_sub, display_name or norm_email.split("@")[0], now, now),
            )
            created = conn.execute(
                "SELECT * FROM users WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(created)

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ?", (email.strip().lower(),)
            ).fetchone()
            return dict(row) if row else None

    # --- KV state (lockout cooldowns, etc.) ---

    def get_kv(self, key: str) -> str | None:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO kv_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_kv(self, key: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))

    # --- Route colors ---

    def get_all_route_colors(self) -> dict[str, str]:
        with self.connection() as conn:
            rows = conn.execute("SELECT route, hex_color FROM route_colors").fetchall()
            return {r["route"]: r["hex_color"] for r in rows}

    def save_route_color(self, route: str, hex_color: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO route_colors (route, hex_color) VALUES (?, ?) "
                "ON CONFLICT(route) DO NOTHING",
                (route, hex_color),
            )

    # --- Rides ---

    def get_ride(self, user_id: int, ride_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rides WHERE user_id = ? AND id = ?", (user_id, ride_id)
            ).fetchone()
            return _row_to_ride_dict(row) if row else None

    def get_ride_by_raw_key(self, user_id: int, raw_tap_key: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rides WHERE user_id = ? AND raw_tap_key = ?",
                (user_id, raw_tap_key),
            ).fetchone()
            return _row_to_ride_dict(row) if row else None

    def find_incomplete_ride_for_entry(
        self, user_id: int, raw_entry_stop: str, raw_entry_time: str
    ) -> dict[str, Any] | None:
        """Finds an unedited incomplete ride matching the exact entry stop & time."""
        entry_norm = normalize_stop_name(raw_entry_stop)
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rides
                WHERE user_id = ?
                  AND raw_entry_time = ?
                  AND raw_exit_time IS NULL
                  AND status = 'incomplete'
                  AND is_manually_edited = 0
                """,
                (user_id, raw_entry_time),
            ).fetchall()
            for row in rows:
                if normalize_stop_name(row["raw_entry_stop"]) == entry_norm:
                    return _row_to_ride_dict(row)
        return None

    def find_ride_by_entry_time_and_end_time(
        self, user_id: int, start_time: str, end_time: str | None
    ) -> dict[str, Any] | None:
        """Fallback match for legacy-imported or manually edited rides with altered stop names."""
        with self.connection() as conn:
            if end_time:
                row = conn.execute(
                    """
                    SELECT * FROM rides
                    WHERE user_id = ? AND start_time = ? AND end_time = ?
                    LIMIT 1
                    """,
                    (user_id, start_time, end_time),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM rides
                    WHERE user_id = ? AND start_time = ? AND end_time IS NULL
                    LIMIT 1
                    """,
                    (user_id, start_time),
                ).fetchone()
            return _row_to_ride_dict(row) if row else None

    def find_ride_by_raw_entry_and_minute(
        self, user_id: int, raw_entry_stop: str, entry_minute_prefix: str
    ) -> dict[str, Any] | None:
        """Finds a ride by normalized raw entry stop and YYYY-MM-DDTHH:MM prefix."""
        entry_norm = normalize_stop_name(raw_entry_stop)
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rides
                WHERE user_id = ? AND substr(raw_entry_time, 1, 16) = ?
                """,
                (user_id, entry_minute_prefix),
            ).fetchall()
            for row in rows:
                if normalize_stop_name(row["raw_entry_stop"]) == entry_norm:
                    return _row_to_ride_dict(row)
        return None

    def insert_ride(self, user_id: int, ride: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        raw_tap_key = make_raw_tap_key(
            ride["raw_entry_stop"],
            ride["raw_entry_time"],
            ride.get("raw_exit_stop"),
            ride.get("raw_exit_time"),
        )
        candidates_json = (
            json.dumps(ride["candidate_routes"])
            if ride.get("candidate_routes")
            else None
        )
        suggested_json = (
            json.dumps(ride["suggested_exit"]) if ride.get("suggested_exit") else None
        )
        with self.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO rides (
                    user_id, raw_entry_stop, raw_entry_time, raw_exit_stop, raw_exit_time,
                    service_type, raw_tap_key, route, direction, entry_stop, exit_stop,
                    start_time, end_time, duration_seconds, is_guessed, status,
                    candidate_routes_json, suggested_exit_json, review_reason, note,
                    is_manually_edited, source, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    user_id,
                    ride["raw_entry_stop"],
                    ride["raw_entry_time"],
                    ride.get("raw_exit_stop"),
                    ride.get("raw_exit_time"),
                    ride.get("service_type", ""),
                    raw_tap_key,
                    ride.get("route"),
                    ride.get("direction"),
                    ride["entry_stop"],
                    ride.get("exit_stop"),
                    ride["start_time"],
                    ride.get("end_time"),
                    ride.get("duration_seconds"),
                    1 if ride.get("is_guessed") else 0,
                    ride["status"],
                    candidates_json,
                    suggested_json,
                    ride.get("review_reason"),
                    ride.get("note", ""),
                    1 if ride.get("is_manually_edited") else 0,
                    ride.get("source", "arc_fetch"),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rides WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return _row_to_ride_dict(row)

    def upgrade_incomplete_ride(
        self, user_id: int, ride_id: int, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """Upgrades an incomplete ride in-place once its exit tap arrives."""
        now = utc_now_iso()
        raw_tap_key = make_raw_tap_key(
            updates["raw_entry_stop"],
            updates["raw_entry_time"],
            updates.get("raw_exit_stop"),
            updates.get("raw_exit_time"),
        )
        candidates_json = (
            json.dumps(updates["candidate_routes"])
            if updates.get("candidate_routes")
            else None
        )
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE rides
                SET raw_exit_stop = ?,
                    raw_exit_time = ?,
                    raw_tap_key = ?,
                    route = ?,
                    direction = ?,
                    exit_stop = ?,
                    end_time = ?,
                    duration_seconds = ?,
                    is_guessed = 0,
                    status = ?,
                    candidate_routes_json = ?,
                    suggested_exit_json = NULL,
                    review_reason = ?,
                    updated_at = ?
                WHERE user_id = ? AND id = ?
                """,
                (
                    updates.get("raw_exit_stop"),
                    updates.get("raw_exit_time"),
                    raw_tap_key,
                    updates.get("route"),
                    updates.get("direction"),
                    updates.get("exit_stop"),
                    updates.get("end_time"),
                    updates.get("duration_seconds"),
                    updates["status"],
                    candidates_json,
                    updates.get("review_reason"),
                    now,
                    user_id,
                    ride_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rides WHERE user_id = ? AND id = ?", (user_id, ride_id)
            ).fetchone()
            return _row_to_ride_dict(row)

    def update_ride(
        self,
        user_id: int,
        ride_id: int,
        *,
        route: str | None = None,
        direction: str | None = None,
        entry_stop: str | None = None,
        exit_stop: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        is_guessed: bool | None = None,
        status: str | None = None,
        note: str | None = None,
        clear_candidates: bool = False,
        clear_review_reason: bool = False,
        mark_manual: bool = True,
    ) -> dict[str, Any] | None:
        existing = self.get_ride(user_id, ride_id)
        if not existing:
            return None

        new_route = existing["route"] if route is None else route
        new_dir = existing["direction"] if direction is None else direction
        new_entry = existing["entry_stop"] if entry_stop is None else entry_stop
        new_exit = existing["exit_stop"] if exit_stop is None else exit_stop
        new_start = existing["start_time"] if start_time is None else start_time
        new_end = existing["end_time"] if end_time is None else end_time
        new_guessed = existing["is_guessed"] if is_guessed is None else is_guessed
        new_status = existing["status"] if status is None else status
        new_note = existing["note"] if note is None else note

        duration_seconds = existing["duration_seconds"]
        if new_start and new_end:
            try:
                sdt = dt.datetime.fromisoformat(new_start)
                edt = dt.datetime.fromisoformat(new_end)
                duration_seconds = int((edt - sdt).total_seconds())
            except ValueError:
                pass
        elif new_end is None:
            duration_seconds = None

        candidates_json = (
            None
            if clear_candidates
            else existing.get("candidate_routes_json")
        )
        review_reason = None if clear_review_reason else existing.get("review_reason")
        manual_flag = 1 if (mark_manual or existing["is_manually_edited"]) else 0

        with self.connection() as conn:
            conn.execute(
                """
                UPDATE rides
                SET route = ?,
                    direction = ?,
                    entry_stop = ?,
                    exit_stop = ?,
                    start_time = ?,
                    end_time = ?,
                    duration_seconds = ?,
                    is_guessed = ?,
                    status = ?,
                    candidate_routes_json = ?,
                    review_reason = ?,
                    note = ?,
                    is_manually_edited = ?,
                    updated_at = ?
                WHERE user_id = ? AND id = ?
                """,
                (
                    new_route,
                    new_dir,
                    new_entry,
                    new_exit,
                    new_start,
                    new_end,
                    duration_seconds,
                    1 if new_guessed else 0,
                    new_status,
                    candidates_json,
                    review_reason,
                    new_note,
                    manual_flag,
                    utc_now_iso(),
                    user_id,
                    ride_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rides WHERE user_id = ? AND id = ?", (user_id, ride_id)
            ).fetchone()
            return _row_to_ride_dict(row)

    def soft_delete_ride(
        self, user_id: int, ride_id: int, note: str = ""
    ) -> dict[str, Any] | None:
        return self.update_ride(
            user_id,
            ride_id,
            status="deleted",
            note=note if note else None,
            clear_candidates=True,
            clear_review_reason=True,
            mark_manual=True,
        )

    def list_rides(
        self,
        user_id: int,
        *,
        month: str | None = None,
        status: str | None = None,
        include_deleted: bool = False,
        order_desc: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if month:
            clauses.append("substr(start_time, 1, 7) = ?")
            params.append(month)
        if status:
            clauses.append("status = ?")
            params.append(status)
        elif not include_deleted:
            clauses.append("status != 'deleted'")

        order_sql = "DESC" if order_desc else "ASC"
        sql = f"SELECT * FROM rides WHERE {' AND '.join(clauses)} ORDER BY start_time {order_sql}, id {order_sql}"
        with self.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_ride_dict(r) for r in rows]

    def list_queue_rides(self, user_id: int) -> list[dict[str, Any]]:
        """Rides needing user attention: disambiguation, review, or incomplete."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rides
                WHERE user_id = ?
                  AND status IN ('needs_disambiguation', 'needs_review', 'incomplete')
                ORDER BY
                    CASE status
                        WHEN 'needs_disambiguation' THEN 1
                        WHEN 'needs_review' THEN 2
                        WHEN 'incomplete' THEN 3
                    END,
                    start_time DESC
                """,
                (user_id,),
            ).fetchall()
            return [_row_to_ride_dict(r) for r in rows]

    def list_months(self, user_id: int) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT substr(start_time, 1, 7) AS month,
                       COUNT(*) AS total_rides,
                       SUM(CASE WHEN status = 'confirmed' THEN 1 ELSE 0 END) AS confirmed_rides,
                       SUM(CASE WHEN status IN ('needs_disambiguation', 'needs_review', 'incomplete') THEN 1 ELSE 0 END) AS pending_rides
                FROM rides
                WHERE user_id = ? AND status != 'deleted'
                GROUP BY substr(start_time, 1, 7)
                ORDER BY month DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def latest_ride_date(self, user_id: int) -> dt.date | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT MAX(start_time) AS max_start
                FROM rides
                WHERE user_id = ? AND status != 'deleted'
                """,
                (user_id,),
            ).fetchone()
            if not row or not row["max_start"]:
                return None
            try:
                return dt.datetime.fromisoformat(row["max_start"]).date()
            except ValueError:
                return None

    def list_rides_in_date_window(
        self, user_id: int, start_date: dt.date, end_date: dt.date
    ) -> list[dict[str, Any]]:
        lo = f"{start_date.isoformat()}T00:00:00"
        hi = f"{end_date.isoformat()}T23:59:59"
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rides
                WHERE user_id = ? AND raw_entry_time >= ? AND raw_entry_time <= ?
                ORDER BY raw_entry_time ASC
                """,
                (user_id, lo, hi),
            ).fetchall()
            return [_row_to_ride_dict(r) for r in rows]

    def get_summary_stats(self, user_id: int) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_rides,
                    SUM(CASE WHEN status = 'confirmed' THEN 1 ELSE 0 END) AS confirmed_count,
                    SUM(CASE WHEN status = 'needs_disambiguation' THEN 1 ELSE 0 END) AS disambiguation_count,
                    SUM(CASE WHEN status = 'needs_review' THEN 1 ELSE 0 END) AS review_count,
                    SUM(CASE WHEN status = 'incomplete' THEN 1 ELSE 0 END) AS incomplete_count,
                    SUM(CASE WHEN status = 'deleted' THEN 1 ELSE 0 END) AS deleted_count,
                    MAX(CASE WHEN status != 'deleted' THEN start_time END) AS latest_start_time
                FROM rides
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            return {k: (row[k] if row[k] is not None else 0) for k in row.keys()}

    # --- Sync runs ---

    def create_sync_run(
        self,
        user_id: int,
        *,
        trigger_type: str,
        date_from: str | None = None,
        date_to: str | None = None,
        source_name: str | None = None,
    ) -> int:
        with self.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_runs (
                    user_id, started_at, trigger_type, date_from, date_to, source_name, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'running')
                """,
                (user_id, utc_now_iso(), trigger_type, date_from, date_to, source_name),
            )
            return int(cur.lastrowid)

    def finish_sync_run(
        self,
        run_id: int,
        *,
        status: str,
        added_count: int = 0,
        upgraded_count: int = 0,
        skipped_count: int = 0,
        disambiguate_count: int = 0,
        review_count: int = 0,
        summary_text: str = "",
        error_message: str | None = None,
    ) -> dict[str, Any]:
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE sync_runs
                SET finished_at = ?,
                    status = ?,
                    added_count = ?,
                    upgraded_count = ?,
                    skipped_count = ?,
                    disambiguate_count = ?,
                    review_count = ?,
                    summary_text = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (
                    utc_now_iso(),
                    status,
                    added_count,
                    upgraded_count,
                    skipped_count,
                    disambiguate_count,
                    review_count,
                    summary_text,
                    error_message,
                    run_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM sync_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return dict(row)

    def list_sync_runs(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sync_runs
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]
