"""ETS GTFS static feed downloader and streaming pattern cache.

Downloads City of Edmonton's GTFS.zip (~22 MB), caches it for 7 days (or until
feed_end_date), falls back to the cached zip if offline, and extracts distinct
bus stop sequences into bus_patterns.json (~460 KB) once per feed_version.
"""

from __future__ import annotations

import csv
import datetime as dt
import fcntl
import io
import json
import logging
import os
import re
import time
import zipfile
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

import requests

from app.transit import RoutePattern, build_lrt_patterns, normalize_stop_name

logger = logging.getLogger(__name__)

FEED_URL = "https://gtfs.edmonton.ca/TMGTFSRealTimeWebService/GTFS/GTFS.zip"
MAX_AGE = dt.timedelta(days=7)
BUS_ROUTE_TYPE = "3"


class GTFSError(Exception):
    """Raised when the GTFS feed cannot be downloaded or parsed."""


@dataclass(frozen=True)
class GTFSCacheStatus:
    has_zip: bool
    has_patterns: bool
    feed_version: str | None
    feed_start_date: str | None
    feed_end_date: str | None
    age_days: float | None
    is_stale: bool
    pattern_count: int


def _read_table(zf: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def _clean(value: str | None) -> str:
    return (value or "").strip()


def read_feed_info(zip_path: Path) -> dict[str, str]:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            row = next(_read_table(zf, "feed_info.txt"), {})
        return {_clean(k): _clean(v) for k, v in row.items()}
    except (zipfile.BadZipFile, KeyError, OSError):
        return {}


def is_feed_stale(zip_path: Path, today: dt.date) -> bool:
    if not zip_path.exists():
        return True
    age_seconds = time.time() - zip_path.stat().st_mtime
    if age_seconds > MAX_AGE.total_seconds():
        return True
    info = read_feed_info(zip_path)
    end_str = info.get("feed_end_date", "")
    if end_str:
        try:
            end_date = dt.datetime.strptime(end_str, "%Y%m%d").date()
            if today > end_date:
                return True
        except ValueError:
            pass
    return False


def ensure_feed(
    cache_dir: Path,
    *,
    refresh: bool = False,
    today: dt.date | None = None,
    feed_url: str = FEED_URL,
) -> Path:
    """Returns path to a usable GTFS.zip, downloading if missing/stale or refresh=True."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    zip_path = cache_dir / "GTFS.zip"
    check_date = today or dt.date.today()

    if not refresh and not is_feed_stale(zip_path, check_date):
        return zip_path

    logger.info("Downloading ETS GTFS feed from %s", feed_url)
    tmp_path = cache_dir / "GTFS.zip.part"
    try:
        with requests.get(feed_url, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)
        # Validate zip archive before atomically swapping into place
        with zipfile.ZipFile(tmp_path) as zf:
            if "routes.txt" not in zf.namelist():
                raise zipfile.BadZipFile("Missing routes.txt in GTFS zip")
        os.replace(tmp_path, zip_path)
    except (requests.RequestException, zipfile.BadZipFile, OSError) as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        if zip_path.exists():
            logger.warning("GTFS download failed (%s); falling back to cached zip.", exc)
            return zip_path
        raise GTFSError(
            f"Could not download ETS GTFS feed and no cached copy exists: {exc}"
        ) from exc

    return zip_path


def _strip_route_prefix(headsign: str, route: str) -> str:
    """'7 West Edm Mall' -> 'West Edm Mall' for route '7'."""
    parts = headsign.split(maxsplit=1)
    if len(parts) == 2 and parts[0].lstrip("0") == route:
        return parts[1]
    return headsign


def _drop_contained(patterns: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Removes short-turn patterns that are a contiguous slice of a longer pattern."""
    by_len = sorted(set(patterns), key=len, reverse=True)
    kept: list[tuple[str, ...]] = []
    kept_strings: list[str] = []
    for seq in by_len:
        marker = "|" + "|".join(seq) + "|"
        if not any(marker in existing for existing in kept_strings):
            kept.append(seq)
            kept_strings.append(marker)
    return kept


def build_patterns_data(zip_path: Path) -> dict:
    """Streaming pass over GTFS.zip extracting distinct bus stop sequences per (route, dir)."""
    with zipfile.ZipFile(zip_path) as zf:
        bus_routes: dict[str, str] = {}
        for r in _read_table(zf, "routes.txt"):
            if _clean(r.get("route_type")) == BUS_ROUTE_TYPE:
                short_name = _clean(r.get("route_short_name")).lstrip("0") or "0"
                bus_routes[_clean(r.get("route_id"))] = short_name

        stop_names = {
            _clean(s.get("stop_id")): _clean(s.get("stop_name"))
            for s in _read_table(zf, "stops.txt")
        }

        trip_key: dict[str, tuple[str, str]] = {}
        headsigns: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
        for t in _read_table(zf, "trips.txt"):
            route = bus_routes.get(_clean(t.get("route_id")))
            if route is None:
                continue
            key = (route, _clean(t.get("direction_id")))
            trip_id = _clean(t.get("trip_id"))
            trip_key[trip_id] = key
            headsigns[key][_clean(t.get("trip_headsign"))] += 1

        patterns: dict[tuple[str, str], set[tuple[str, ...]]] = defaultdict(set)

        def flush(tid: str | None, rows: list[tuple[int, str]]) -> None:
            if tid and tid in trip_key and rows:
                rows.sort()
                patterns[trip_key[tid]].add(tuple(stop_id for _, stop_id in rows))

        current: str | None = None
        rows: list[tuple[int, str]] = []
        for st in _read_table(zf, "stop_times.txt"):
            tid = _clean(st.get("trip_id"))
            if tid != current:
                flush(current, rows)
                current, rows = tid, []
            if tid in trip_key:
                rows.append((int(_clean(st.get("stop_sequence"))), _clean(st.get("stop_id"))))
        flush(current, rows)

    trips_out: list[dict] = []
    for (route, dir_id), seqs in sorted(patterns.items()):
        headsign = headsigns[(route, dir_id)].most_common(1)[0][0]
        direction = _strip_route_prefix(headsign, route)
        named_seqs = [tuple(stop_names.get(s, s) for s in seq) for seq in seqs]
        norm_to_named: dict[tuple[str, ...], tuple[str, ...]] = {}
        for named in named_seqs:
            norm = tuple(normalize_stop_name(x) for x in named)
            norm_to_named.setdefault(norm, named)
        for norm in _drop_contained(list(norm_to_named)):
            trips_out.append({"route": route, "dir": direction, "stops": list(norm_to_named[norm])})

    info = read_feed_info(zip_path)
    return {
        "feed_version": info.get("feed_version", ""),
        "feed_start_date": info.get("feed_start_date", ""),
        "feed_end_date": info.get("feed_end_date", ""),
        "built_at": dt.datetime.now(dt.UTC).isoformat(),
        "trips": trips_out,
    }


def _parse_feed_date(raw: str | None) -> dt.date | None:
    text = (raw or "").strip()
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return dt.datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def _patterns_from_data(data: dict) -> list[RoutePattern]:
    patterns = [
        RoutePattern.create(t["route"], t["dir"], t["stops"], is_lrt=False)
        for t in data.get("trips", [])
    ]
    patterns.extend(build_lrt_patterns())
    return patterns


_SNAPSHOT_NAME_RE = re.compile(r"^(\d{8})_(\d{8})_(.+)\.json$")


def _safe_version(version: str) -> str:
    return (
        "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in version.strip())
        or "unknown"
    )


def _snapshot_path(cache_dir: Path, data: dict) -> Path | None:
    version = str(data.get("feed_version") or "").strip()
    start = str(data.get("feed_start_date") or "").strip()
    end = str(data.get("feed_end_date") or "").strip()
    if not (version or (start and end)):
        return None
    safe_ver = _safe_version(version)
    return cache_dir / "history" / f"{start or '00000000'}_{end or '99999999'}_{safe_ver}.json"


def _parse_snapshot_filename(path: Path) -> tuple[dt.date | None, dt.date | None, str] | None:
    match = _SNAPSHOT_NAME_RE.match(path.name)
    if not match:
        return None
    start_str, end_str, safe_ver = match.groups()
    start_date = None if start_str == "00000000" else _parse_feed_date(start_str)
    if start_str != "00000000" and start_date is None:
        return None
    end_date = None if end_str == "99999999" else _parse_feed_date(end_str)
    if end_str != "99999999" and end_date is None:
        return None
    return start_date, end_date, safe_ver


def _archive_snapshot(cache_dir: Path, data: dict) -> Path | None:
    """Preserves each distinct GTFS pattern snapshot under cache_dir/history/ (~460 KB each)."""
    snap_path = _snapshot_path(cache_dir, data)
    if snap_path is None:
        return None
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    if snap_path.exists():
        return snap_path
    tmp_path = snap_path.parent / f".{snap_path.name}.part"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp_path, snap_path)
    return snap_path


@dataclass(frozen=True)
class TimetableSnapshot:
    feed_version: str
    start_date: dt.date | None
    end_date: dt.date | None
    patterns: list[RoutePattern] | None = None
    source_path: Path | None = None

    def covers(self, day: dt.date) -> bool:
        if self.start_date and day < self.start_date:
            return False
        if self.end_date and day > self.end_date:
            return False
        return bool(self.start_date or self.end_date)


class TimetableArchive:
    """Matches each ride against the archived ETS timetable valid on that day.

    Archived snapshots stay on disk until a ride date actually needs them, keeping only a
    small LRU cache of parsed pattern sets in memory.
    """

    def __init__(
        self,
        current: TimetableSnapshot,
        snapshots: list[TimetableSnapshot],
        *,
        max_loaded: int = 2,
    ) -> None:
        self.current = current
        # Prefer the newest timetable when two archived feeds overlap on transition days.
        self.snapshots = sorted(
            snapshots,
            key=lambda s: (s.start_date or dt.date.min, s.end_date or dt.date.min, s.feed_version),
            reverse=True,
        )
        self._max_loaded = max(1, max_loaded)
        self._loaded: OrderedDict[Path, list[RoutePattern]] = OrderedDict()
        self._failed: set[Path] = set()

    def _load_snapshot_patterns(self, snap: TimetableSnapshot) -> list[RoutePattern] | None:
        if snap.patterns is not None:
            return snap.patterns
        path = snap.source_path
        if path is None or path in self._failed:
            return None
        cached = self._loaded.get(path)
        if cached is not None:
            self._loaded.move_to_end(path)
            return cached
        try:
            snap_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Skipping unreadable timetable snapshot %s", path)
            self._failed.add(path)
            return None
        if not isinstance(snap_data, dict) or not isinstance(snap_data.get("trips"), list):
            logger.warning("Skipping invalid timetable snapshot %s", path)
            self._failed.add(path)
            return None
        patterns = _patterns_from_data(snap_data)
        self._loaded[path] = patterns
        while len(self._loaded) > self._max_loaded:
            self._loaded.popitem(last=False)
        return patterns

    def patterns_for_date(self, day: dt.date) -> tuple[list[RoutePattern], bool]:
        """Returns (patterns, covered_by_timetable) for the given ride date."""
        for snap in self.snapshots:
            if snap.covers(day):
                loaded = self._load_snapshot_patterns(snap)
                if loaded is not None:
                    return loaded, True
        fallback = self._load_snapshot_patterns(self.current)
        return (fallback if fallback is not None else build_lrt_patterns()), False

    def coverage_label(self) -> str:
        starts = [s.start_date for s in self.snapshots if s.start_date]
        ends = [s.end_date for s in self.snapshots if s.end_date]
        if starts and ends:
            return f"{min(starts).isoformat()} to {max(ends).isoformat()}"
        if ends:
            return f"through {max(ends).isoformat()}"
        if starts:
            return f"from {min(starts).isoformat()}"
        return "unknown dates"


@contextmanager
def _cache_lock(cache_dir: Path) -> Iterator[None]:
    """Lets one sync at a time download or rebuild the cache; others wait and reuse it."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    with open(cache_dir / ".lock", "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def load_all_patterns(
    cache_dir: Path,
    *,
    refresh: bool = False,
    today: dt.date | None = None,
    feed_url: str = FEED_URL,
) -> tuple[list[RoutePattern], dict]:
    """Loads cached bus patterns (rebuilding if GTFS feed version changed) + hardcoded LRT lines."""
    with _cache_lock(cache_dir):
        data = _load_pattern_data(cache_dir, refresh=refresh, today=today, feed_url=feed_url)
    return _patterns_from_data(data), data


def load_timetable_archive(
    cache_dir: Path,
    *,
    refresh: bool = False,
    download: bool = True,
    today: dt.date | None = None,
    feed_url: str = FEED_URL,
) -> TimetableArchive:
    """Indexes the current timetable plus archived past snapshots from cache_dir/history/.

    Archived JSON files are indexed from their filenames and only read and parsed into
    RoutePattern objects when a ride date actually falls inside that timetable. With
    `download=False` it uses what is on disk and never waits for a download.
    """
    with _cache_lock(cache_dir) if download else nullcontext():
        current_data = (
            _load_pattern_data(cache_dir, refresh=refresh, today=today, feed_url=feed_url)
            if download
            else _saved_pattern_data(cache_dir)
        )
        current_ver = str(current_data.get("feed_version") or "")
        current_start = _parse_feed_date(current_data.get("feed_start_date"))
        current_end = _parse_feed_date(current_data.get("feed_end_date"))
        archived_current = _snapshot_path(cache_dir, current_data)
        current_source = (
            archived_current
            if archived_current is not None and archived_current.exists()
            else cache_dir / "bus_patterns.json"
        )
        current_snap = TimetableSnapshot(
            feed_version=current_ver,
            start_date=current_start,
            end_date=current_end,
            source_path=current_source,
        )

        snapshots: list[TimetableSnapshot] = [current_snap]
        seen_keys: set[tuple[dt.date | None, dt.date | None, str]] = {
            (current_start, current_end, _safe_version(current_ver))
        }
        history_dir = cache_dir / "history"
        if history_dir.is_dir():
            for path in sorted(history_dir.glob("*.json")):
                meta = _parse_snapshot_filename(path)
                if meta is not None:
                    start_date, end_date, safe_ver = meta
                    key = (start_date, end_date, safe_ver)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        snapshots.append(
                            TimetableSnapshot(
                                feed_version=safe_ver,
                                start_date=start_date,
                                end_date=end_date,
                                source_path=path,
                            )
                        )
                    continue
                # Fallback for manually named snapshots that do not match the archive naming pattern
                try:
                    snap_data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(snap_data, dict) or not isinstance(snap_data.get("trips"), list):
                    continue
                ver = str(snap_data.get("feed_version") or "")
                start_date = _parse_feed_date(snap_data.get("feed_start_date"))
                end_date = _parse_feed_date(snap_data.get("feed_end_date"))
                key = (start_date, end_date, _safe_version(ver))
                if key not in seen_keys:
                    seen_keys.add(key)
                    snapshots.append(
                        TimetableSnapshot(
                            feed_version=ver,
                            start_date=start_date,
                            end_date=end_date,
                            source_path=path,
                        )
                    )

    return TimetableArchive(current=current_snap, snapshots=snapshots)


def _saved_pattern_data(cache_dir: Path) -> dict:
    try:
        data = json.loads((cache_dir / "bus_patterns.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_pattern_data(
    cache_dir: Path, *, refresh: bool, today: dt.date | None, feed_url: str
) -> dict:
    zip_path = ensure_feed(cache_dir, refresh=refresh, today=today, feed_url=feed_url)
    info = read_feed_info(zip_path)
    version = info.get("feed_version", "")
    patterns_path = cache_dir / "bus_patterns.json"

    data: dict | None = None
    if patterns_path.exists():
        try:
            with open(patterns_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = None

    if not data or data.get("feed_version") != version:
        if data:
            _archive_snapshot(cache_dir, data)
        logger.info("Building bus_patterns.json for GTFS feed version %s", version)
        data = build_patterns_data(zip_path)
        tmp_json = cache_dir / "bus_patterns.json.part"
        with open(tmp_json, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp_json, patterns_path)

    _archive_snapshot(cache_dir, data)
    return data


def get_cache_status(cache_dir: Path, today: dt.date | None = None) -> GTFSCacheStatus:
    """Inspects GTFS cache files without triggering network calls."""
    zip_path = cache_dir / "GTFS.zip"
    patterns_path = cache_dir / "bus_patterns.json"
    check_date = today or dt.date.today()

    has_zip = zip_path.exists()
    has_patterns = patterns_path.exists()
    info = read_feed_info(zip_path) if has_zip else {}
    age_days = round((time.time() - zip_path.stat().st_mtime) / 86400.0, 2) if has_zip else None

    pattern_count = 0
    feed_version = info.get("feed_version") or None
    if has_patterns:
        try:
            with open(patterns_path, encoding="utf-8") as f:
                pdata = json.load(f)
            pattern_count = len(pdata.get("trips", []))
            if not feed_version:
                feed_version = pdata.get("feed_version") or None
        except (OSError, ValueError):
            has_patterns = False

    return GTFSCacheStatus(
        has_zip=has_zip,
        has_patterns=has_patterns,
        feed_version=feed_version,
        feed_start_date=info.get("feed_start_date") or None,
        feed_end_date=info.get("feed_end_date") or None,
        age_days=age_days,
        is_stale=is_feed_stale(zip_path, check_date),
        pattern_count=pattern_count,
    )
