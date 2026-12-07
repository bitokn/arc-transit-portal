"""Opt-in missing tap-off inference engine for single-tappers (riders who don't tap off).

NEVER runs unless explicitly opted into (`infer_missing_taps=True`). Normal two-tap
matching in sync_service.py takes strict precedence and never loads stop_times.txt.

Uses the cached regional ETS GTFS.zip (stop bays via platform_code, agency filtering,
schedules, stop coordinates, drop-off terminus exclusion) together with:
  - Tier 1: Arc "Pass Missing Tap Fare" transfer stop & timestamp (<= 450m)
  - Tier 2: Same-day next chronological boarding as destination hint (0.2–16h, <= 800m)
  - Tier 3: Entry stop + exact bay + schedule window + Pass 2 rider priors

Serialized with a module-level Lock + gc.collect() so concurrent requests on a 1 GB
RAM e2-micro VM never spike memory simultaneously.
"""

from __future__ import annotations

import csv
import datetime as dt
import gc
import io
import logging
import math
import threading
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from app.arc_client import RawTap
from app.transit import (
    RoutePattern,
    extract_bay,
    is_suspicious_stop,
    normalize_stop_name,
)

logger = logging.getLogger(__name__)

# Serialize full stop_times.txt streaming scans to protect e2-micro RAM/CPU
_INFER_LOCK = threading.Lock()

# Transit centres co-located with LRT stations (normalized names).
_TC_TO_LRT_STATION: dict[str, str] = {
    "southgate transit centre": "southgate station",
    "century park transit centre": "century park station",
    "university transit centre": "university station",
    "south campus fort edmonton transit centre": "south campus ft edmonton station",
    "davies transit centre": "davies station",
    "mill woods transit centre": "mill woods stop",
    "clareview transit centre": "clareview station",
    "stadium transit centre": "stadium station",
    "belvedere transit centre": "belvedere station",
    "kingsway/royal alex transit centre": "kingsway rah station",
    "churchill": "churchill station",
}
_LRT_STATION_TO_TC: dict[str, str] = {v: k for k, v in _TC_TO_LRT_STATION.items()}

_TRANSFER_WALK_M = 450.0
_NEXT_TRIP_WALK_M = 800.0
_MAX_SCHEDULE_DIFF_MIN = 45.0
_FALLBACK_ALL_DAY_THRESHOLD_MIN = 20.0
_DOUBLE_TAP_MINUTES = 2.0


@dataclass(frozen=True)
class InferredTrip:
    route: str
    direction: str
    exit_stop: str | None
    end_time: dt.datetime | None
    confidence: str  # "high" | "medium" | "low"
    method: str  # "lrt_transfer" | "transfer" | "next_trip" | "schedule_only"
    candidate_routes: tuple[tuple[str, str], ...] = ()


@dataclass
class RoutePriors:
    """Observed route frequencies for a rider, used in Pass 2 to break close schedule ties."""

    by_stop: dict[str, Counter[tuple[str, str]]]
    global_counts: Counter[tuple[str, str]]


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _parse_gtfs_minutes(time_str: str) -> float | None:
    if not time_str:
        return None
    parts = time_str.split(":")
    if len(parts) < 2:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return None
    return hours * 60.0 + minutes + seconds / 60.0


def _schedule_time_diff(dep_min: float | None, tap_min: float) -> float:
    """Minimum distance in minutes between a GTFS departure time and a tap time,
    accounting for after-midnight GTFS times like 24:15:00."""
    if dep_min is None:
        return 0.0
    return min(
        abs(dep_min - tap_min),
        abs(dep_min - (tap_min + 1440.0)),
        abs((dep_min + 1440.0) - tap_min),
    )


def _day_type_from_service(service_id: str) -> str:
    if not service_id:
        return "all"
    s = service_id.lower()
    if "saturday" in s or s.endswith("0000010"):
        return "sat"
    if "sunday" in s or s.endswith("0000001"):
        return "sun"
    return "wkd"


def _day_type_from_dt(timestamp: dt.datetime) -> str:
    wd = timestamp.weekday()
    if wd == 5:
        return "sat"
    if wd == 6:
        return "sun"
    return "wkd"


def _strip_route_prefix(headsign: str, route: str) -> str:
    parts = headsign.split(maxsplit=1)
    if len(parts) == 2 and parts[0].lstrip("0") == route:
        return parts[1]
    return headsign


def _read_gtfs_table(zf: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    if name not in zf.namelist():
        return
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


class GTFSIndex:
    """Stop-scoped in-memory GTFS index built lazily for the boarding locations in an export."""

    def __init__(self) -> None:
        # stop_id -> (name, norm_name, bay, lat, lon)
        self.stops: dict[str, tuple[str, str, str, float | None, float | None]] = {}
        self.stop_lookup_bay: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.stop_lookup_norm: dict[str, set[str]] = defaultdict(set)
        # trip_id -> (route_no, direction, agency, day_type)
        self.trips_meta: dict[str, tuple[str, str, str, str]] = {}
        # trip_id -> sorted list of (stop_seq, stop_id, dep_min)
        self.trip_stops: dict[str, list[tuple[int, str, float | None]]] = {}
        # (stop_id, day_type) -> list of (dep_min, trip_id, stop_index)
        self.trips_at_sid: dict[tuple[str, str], list[tuple[float | None, str, int]]] = defaultdict(list)
        # stop_id -> Counter[(route_no, direction, agency)]
        self.route_freq_at_sid: dict[str, Counter[tuple[str, str, str]]] = defaultdict(Counter)

    @classmethod
    def from_zip(cls, zip_path: Path | str, needed_locations: set[str]) -> GTFSIndex:
        index = cls()
        with zipfile.ZipFile(zip_path) as zf:
            agencies = {
                _clean(a.get("agency_id")): _clean(a.get("agency_name"))
                for a in _read_gtfs_table(zf, "agency.txt")
            }

            routes: dict[str, tuple[str, str]] = {}
            for r in _read_gtfs_table(zf, "routes.txt"):
                if _clean(r.get("route_type")) != "3":
                    continue
                rid = _clean(r.get("route_id"))
                rno = _clean(r.get("route_short_name")).lstrip("0") or "0"
                agency = agencies.get(_clean(r.get("agency_id")), "")
                routes[rid] = (rno, agency)

            for s in _read_gtfs_table(zf, "stops.txt"):
                sid = _clean(s.get("stop_id"))
                name = _clean(s.get("stop_name"))
                norm = normalize_stop_name(name)
                bay = _clean(s.get("platform_code")).upper()
                lat_s = _clean(s.get("stop_lat"))
                lon_s = _clean(s.get("stop_lon"))
                try:
                    lat = float(lat_s) if lat_s else None
                    lon = float(lon_s) if lon_s else None
                except ValueError:
                    lat, lon = None, None
                index.stops[sid] = (name, norm, bay, lat, lon)
                index.stop_lookup_norm[norm].add(sid)
                if bay:
                    index.stop_lookup_bay[(norm, bay)].add(sid)

            entry_sids: set[str] = set()
            for loc in needed_locations:
                if not loc or is_suspicious_stop(loc):
                    continue
                norm = normalize_stop_name(loc)
                bay = extract_bay(loc)
                if bay and (norm, bay) in index.stop_lookup_bay:
                    entry_sids |= index.stop_lookup_bay[(norm, bay)]
                else:
                    entry_sids |= index.stop_lookup_norm.get(norm, set())

            if not entry_sids:
                return index

            raw_trips: dict[str, tuple[str, str, str, str]] = {}
            headsigns: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
            for t in _read_gtfs_table(zf, "trips.txt"):
                rid = _clean(t.get("route_id"))
                if rid not in routes:
                    continue
                tid = _clean(t.get("trip_id"))
                rno, agency = routes[rid]
                did = _clean(t.get("direction_id"))
                hs = _clean(t.get("trip_headsign"))
                dtype = _day_type_from_service(_clean(t.get("service_id")))
                raw_trips[tid] = (rno, agency, did, dtype)
                headsigns[(rno, agency, did)][hs] += 1

            dir_names: dict[tuple[str, str, str], str] = {}
            for key, counter in headsigns.items():
                rno = key[0]
                hs = counter.most_common(1)[0][0]
                dir_names[key] = _strip_route_prefix(hs, rno)

            for tid, (rno, agency, did, dtype) in raw_trips.items():
                index.trips_meta[tid] = (rno, dir_names[(rno, agency, did)], agency, dtype)

            def flush(tid: str | None, rows: list[tuple[int, str, float | None]]) -> None:
                if not tid or tid not in index.trips_meta or len(rows) < 2:
                    return
                if not any(sid in entry_sids for _, sid, _ in rows):
                    return
                rows.sort(key=lambda item: item[0])
                index.trip_stops[tid] = rows
                rno, direction, agency, dtype = index.trips_meta[tid]
                # Exclude the last stop (terminus / drop-off only) from boarding index.
                for idx, (_, sid, dep) in enumerate(rows[:-1]):
                    if sid in entry_sids:
                        index.trips_at_sid[(sid, dtype)].append((dep, tid, idx))
                        index.route_freq_at_sid[sid][(rno, direction, agency)] += 1

            current_tid: str | None = None
            current_rows: list[tuple[int, str, float | None]] = []
            for st in _read_gtfs_table(zf, "stop_times.txt"):
                tid = _clean(st.get("trip_id"))
                if tid != current_tid:
                    flush(current_tid, current_rows)
                    current_tid = tid
                    current_rows = []
                if tid in index.trips_meta:
                    seq_str = _clean(st.get("stop_sequence"))
                    try:
                        seq = int(seq_str)
                    except ValueError:
                        continue
                    dep = _parse_gtfs_minutes(
                        _clean(st.get("departure_time")) or _clean(st.get("arrival_time"))
                    )
                    current_rows.append((seq, _clean(st.get("stop_id")), dep))
            flush(current_tid, current_rows)

        return index

    def resolve_entry_sids(self, location: str) -> set[str]:
        norm = normalize_stop_name(location)
        bay = extract_bay(location)
        if bay and (norm, bay) in self.stop_lookup_bay:
            return set(self.stop_lookup_bay[(norm, bay)])
        return set(self.stop_lookup_norm.get(norm, set()))

    def stop_coords(self, location: str) -> tuple[float, float] | None:
        norm = normalize_stop_name(location)
        bay = extract_bay(location)
        sids = self.stop_lookup_bay.get((norm, bay)) if bay else None
        if not sids:
            sids = self.stop_lookup_norm.get(norm)
        if not sids and norm in _LRT_STATION_TO_TC:
            sids = self.stop_lookup_norm.get(_LRT_STATION_TO_TC[norm])
        if not sids:
            return None
        pts = [
            (self.stops[s][3], self.stops[s][4])
            for s in sids
            if s in self.stops and self.stops[s][3] is not None and self.stops[s][4] is not None
        ]
        if not pts:
            return None
        return (
            sum(p[0] for p in pts) / len(pts),
            sum(p[1] for p in pts) / len(pts),
        )

    def _iter_departures(
        self, sids: set[str], dtype: str, *, allow_all_days: bool = False
    ) -> Iterator[tuple[str, float | None, str, int]]:
        day_types = ("wkd", "sat", "sun", "all") if allow_all_days else (dtype, "all")
        for sid in sids:
            for dt_key in day_types:
                for dep, tid, e_idx in self.trips_at_sid.get((sid, dt_key), ()):
                    yield sid, dep, tid, e_idx

    @staticmethod
    def _agency_matches(trip_agency: str, tap_agency: str) -> bool:
        return not tap_agency or not trip_agency or trip_agency == tap_agency

    def unique_routes_at_sids(self, sids: set[str], tap_agency: str) -> set[tuple[str, str]]:
        found: set[tuple[str, str]] = set()
        for sid in sids:
            for (rno, direction, agency) in self.route_freq_at_sid.get(sid, ()):
                if self._agency_matches(agency, tap_agency):
                    found.add((rno, direction))
        return found

    def search_to_target(
        self,
        *,
        sids: set[str],
        entry_time: dt.datetime,
        tap_agency: str,
        target_loc: str,
        walk_radius_m: float,
        max_dur_min: float | None,
        priors: RoutePriors | None,
        norm_entry: str,
        allow_all_days: bool = False,
    ) -> tuple[str, str, str, float | None] | None:
        t_norm = normalize_stop_name(target_loc)
        t_alt = _LRT_STATION_TO_TC.get(t_norm)
        t_pt = self.stop_coords(target_loc)
        dtype = _day_type_from_dt(entry_time)
        t_min = entry_time.hour * 60.0 + entry_time.minute

        best_by_route: dict[tuple[str, str], tuple[tuple[Any, ...], str, float | None]] = {}

        for sid, dep, tid, e_idx in self._iter_departures(
            sids, dtype, allow_all_days=allow_all_days
        ):
            rno, direction, agency, _ = self.trips_meta[tid]
            if not self._agency_matches(agency, tap_agency):
                continue
            time_diff = _schedule_time_diff(dep, t_min)
            if dep is not None and time_diff > _MAX_SCHEDULE_DIFF_MIN:
                continue

            seq = self.trip_stops[tid]
            best_exit_for_trip: tuple[tuple[Any, ...], str, float | None] | None = None

            for _, x_sid, arr in seq[e_idx + 1 :]:
                x_info = self.stops.get(x_sid)
                if not x_info:
                    continue
                x_name, x_norm, _, x_lat, x_lon = x_info
                if x_norm == t_norm or (t_alt and x_norm == t_alt):
                    tier, dist = 0, 0.0
                elif t_pt is not None and x_lat is not None and x_lon is not None:
                    dist = _haversine_m(t_pt[0], t_pt[1], x_lat, x_lon)
                    if dist <= walk_radius_m:
                        tier = 1
                    else:
                        continue
                else:
                    continue

                sched_dur: float | None = None
                if dep is not None and arr is not None and arr >= dep:
                    sched_dur = arr - dep

                if (
                    max_dur_min is not None
                    and sched_dur is not None
                    and sched_dur > max_dur_min + 10.0
                ):
                    continue

                dur_over = (
                    0
                    if (max_dur_min is None or sched_dur is None or sched_dur <= max_dur_min + 2.0)
                    else 1
                )
                dist_bucket = round(dist / 100.0)
                time_bucket = round(time_diff / 4.0)
                stop_prior = (
                    priors.by_stop.get(norm_entry, Counter()).get((rno, direction), 0)
                    if priors
                    else 0
                )
                glob_prior = priors.global_counts.get((rno, direction), 0) if priors else 0
                gtfs_freq = self.route_freq_at_sid[sid].get((rno, direction, agency), 0)

                rank = (
                    tier,
                    dur_over,
                    dist_bucket,
                    time_bucket,
                    -stop_prior,
                    -glob_prior,
                    time_diff,
                    -gtfs_freq,
                )
                if best_exit_for_trip is None or rank < best_exit_for_trip[0]:
                    best_exit_for_trip = (rank, x_name, sched_dur)

            if best_exit_for_trip is not None:
                key = (rno, direction)
                if key not in best_by_route or best_exit_for_trip[0] < best_by_route[key][0]:
                    best_by_route[key] = best_exit_for_trip

        if not best_by_route:
            return None
        best_key = min(best_by_route, key=lambda k: best_by_route[k][0])
        _, exit_name, sched_dur = best_by_route[best_key]
        return best_key[0], best_key[1], exit_name, sched_dur

    def search_entry_only(
        self,
        *,
        sids: set[str],
        entry_time: dt.datetime,
        tap_agency: str,
        priors: RoutePriors | None,
        norm_entry: str,
    ) -> tuple[str, str] | None:
        dtype = _day_type_from_dt(entry_time)
        t_min = entry_time.hour * 60.0 + entry_time.minute

        def collect(*, allow_all_days: bool) -> dict[tuple[str, str], tuple[Any, ...]]:
            cands: dict[tuple[str, str], tuple[Any, ...]] = {}
            for sid, dep, tid, _ in self._iter_departures(
                sids, dtype, allow_all_days=allow_all_days
            ):
                rno, direction, agency, _ = self.trips_meta[tid]
                if not self._agency_matches(agency, tap_agency):
                    continue
                time_diff = _schedule_time_diff(dep, t_min)
                stop_prior = (
                    priors.by_stop.get(norm_entry, Counter()).get((rno, direction), 0)
                    if priors
                    else 0
                )
                glob_prior = priors.global_counts.get((rno, direction), 0) if priors else 0
                gtfs_freq = self.route_freq_at_sid[sid].get((rno, direction, agency), 0)
                plausible = 0 if time_diff <= 12.0 else 1
                known_at_stop = 0 if stop_prior > 0 else 1
                time_bucket = round(time_diff / 6.0)
                rank = (
                    plausible,
                    known_at_stop,
                    time_bucket,
                    -stop_prior,
                    -glob_prior,
                    time_diff,
                    -gtfs_freq,
                )
                key = (rno, direction)
                if key not in cands or rank < cands[key]:
                    cands[key] = rank
            return cands

        cands = collect(allow_all_days=False)
        if not cands or min(v[5] for v in cands.values()) > _FALLBACK_ALL_DAY_THRESHOLD_MIN:
            all_cands = collect(allow_all_days=True)
            if all_cands:
                cands = all_cands

        if not cands:
            return None
        return min(cands, key=lambda k: cands[k])


def _infer_lrt_missing(
    entry_tap: RawTap,
    missing_tap: RawTap | None,
    lrt_patterns: list[RoutePattern],
) -> InferredTrip | None:
    if is_suspicious_stop(entry_tap.location):
        return None
    if not missing_tap or not missing_tap.location or is_suspicious_stop(missing_tap.location):
        return None

    norm_xfer = normalize_stop_name(missing_tap.location)
    lrt_target = _TC_TO_LRT_STATION.get(norm_xfer, missing_tap.location)

    matches: list[tuple[RoutePattern, str]] = []
    seen: set[tuple[str, str]] = set()
    for pat in lrt_patterns:
        key = (pat.route, pat.direction)
        if key in seen:
            continue
        if pat.matches(entry_tap.location, lrt_target):
            seen.add(key)
            norm_target = normalize_stop_name(lrt_target)
            canonical_exit = next(
                (s for s, ns in zip(pat.stops, pat.normalized_stops) if ns == norm_target),
                lrt_target,
            )
            matches.append((pat, canonical_exit))

    if not matches:
        return None

    first_pat, canonical_exit = matches[0]
    candidates = tuple((p.route, p.direction) for p, _ in matches)
    return InferredTrip(
        route=first_pat.route,
        direction=first_pat.direction,
        exit_stop=canonical_exit,
        end_time=missing_tap.timestamp,
        confidence="high" if len(matches) == 1 else "medium",
        method="lrt_transfer",
        candidate_routes=candidates if len(matches) > 1 else (),
    )


def infer_missing_trip(
    entry_tap: RawTap,
    missing_tap: RawTap | None,
    next_entry_tap: RawTap | None,
    gtfs_index: GTFSIndex | None,
    lrt_patterns: list[RoutePattern],
    priors: RoutePriors | None = None,
) -> InferredTrip | None:
    """3-tier missing-tap inference cascade (LRT transfer -> Bus transfer -> Next trip -> Schedule)."""
    if is_suspicious_stop(entry_tap.location):
        return None

    if entry_tap.is_lrt:
        return _infer_lrt_missing(entry_tap, missing_tap, lrt_patterns)

    if gtfs_index is None:
        return None

    loc = entry_tap.location.strip()
    if not loc:
        return None

    entry_time = entry_tap.timestamp
    tap_agency = entry_tap.agency
    norm_entry = normalize_stop_name(loc)
    sids = gtfs_index.resolve_entry_sids(loc)
    if not sids:
        return None

    unique_routes = gtfs_index.unique_routes_at_sids(sids, tap_agency)

    # Tier 1: Transfer location from Pass Missing Tap Fare (strongest ground truth).
    if missing_tap and missing_tap.location and not is_suspicious_stop(missing_tap.location):
        xfer_loc = missing_tap.location.strip()
        xfer_time = missing_tap.timestamp
        max_dur = (xfer_time - entry_time).total_seconds() / 60.0
        is_double_tap = max_dur <= _DOUBLE_TAP_MINUTES and normalize_stop_name(xfer_loc) == norm_entry
        if max_dur >= 0 and not is_double_tap:
            hit = gtfs_index.search_to_target(
                sids=sids,
                entry_time=entry_time,
                tap_agency=tap_agency,
                target_loc=xfer_loc,
                walk_radius_m=_TRANSFER_WALK_M,
                max_dur_min=max_dur,
                priors=priors,
                norm_entry=norm_entry,
                allow_all_days=False,
            )
            if hit is None:
                hit = gtfs_index.search_to_target(
                    sids=sids,
                    entry_time=entry_time,
                    tap_agency=tap_agency,
                    target_loc=xfer_loc,
                    walk_radius_m=_TRANSFER_WALK_M,
                    max_dur_min=max_dur,
                    priors=priors,
                    norm_entry=norm_entry,
                    allow_all_days=True,
                )
            if hit is not None:
                rno, direction, exit_name, sched_dur = hit
                if sched_dur is not None and 0 < sched_dur <= max_dur:
                    est_end = entry_time + dt.timedelta(minutes=round(sched_dur))
                else:
                    est_end = xfer_time
                return InferredTrip(
                    route=rno,
                    direction=direction,
                    exit_stop=exit_name,
                    end_time=est_end,
                    confidence="high",
                    method="transfer",
                )

    # Tier 2: Next chronological entry tap (0.2–16h) as a destination hint.
    if next_entry_tap and next_entry_tap.location and not is_suspicious_stop(next_entry_tap.location):
        next_loc = next_entry_tap.location.strip()
        dt_hours = (next_entry_tap.timestamp - entry_time).total_seconds() / 3600.0
        if 0.2 <= dt_hours <= 16.0 and normalize_stop_name(next_loc) != norm_entry:
            hit = gtfs_index.search_to_target(
                sids=sids,
                entry_time=entry_time,
                tap_agency=tap_agency,
                target_loc=next_loc,
                walk_radius_m=_NEXT_TRIP_WALK_M,
                max_dur_min=None,
                priors=priors,
                norm_entry=norm_entry,
                allow_all_days=False,
            )
            if hit is None:
                hit = gtfs_index.search_to_target(
                    sids=sids,
                    entry_time=entry_time,
                    tap_agency=tap_agency,
                    target_loc=next_loc,
                    walk_radius_m=_NEXT_TRIP_WALK_M,
                    max_dur_min=None,
                    priors=priors,
                    norm_entry=norm_entry,
                    allow_all_days=True,
                )
            if hit is not None:
                rno, direction, exit_name, sched_dur = hit
                est_end = (
                    entry_time + dt.timedelta(minutes=round(sched_dur))
                    if sched_dur is not None and sched_dur > 0
                    else None
                )
                return InferredTrip(
                    route=rno,
                    direction=direction,
                    exit_stop=exit_name,
                    end_time=est_end,
                    confidence="high" if len(unique_routes) == 1 else "medium",
                    method="next_trip",
                )

    # Tier 3: Entry stop + exact bay + schedule window + rider prior fallback.
    entry_hit = gtfs_index.search_entry_only(
        sids=sids,
        entry_time=entry_time,
        tap_agency=tap_agency,
        priors=priors,
        norm_entry=norm_entry,
    )
    if entry_hit is not None:
        rno, direction = entry_hit
        return InferredTrip(
            route=rno,
            direction=direction,
            exit_stop=None,
            end_time=None,
            confidence="high" if len(unique_routes) == 1 else "low",
            method="schedule_only",
        )

    return None


def infer_batch_missing_taps(
    items: list[tuple[int, RawTap, RawTap | None, RawTap | None]],
    confirmed_priors_seed: list[tuple[str, str, str, int]],
    gtfs_zip_path: Path | None,
    lrt_patterns: list[RoutePattern],
) -> dict[int, InferredTrip]:
    """Runs Pass 1 + Pass 2 rider-prior refinement on a batch of missing-exit rides.

    Args:
        items: list of (item_key, entry_tap, missing_tap, next_entry_tap)
        confirmed_priors_seed: list of (norm_entry_stop, route, direction, weight)
        gtfs_zip_path: path to cached GTFS.zip (may be None if only LRT rides exist)
        lrt_patterns: hardcoded Edmonton LRT patterns

    Returns:
        mapping item_key -> InferredTrip for every item that could be inferred.
    """
    if not items:
        return {}

    needed_bus_locs = {
        entry.location
        for _, entry, _, _ in items
        if not entry.is_lrt and entry.location and not is_suspicious_stop(entry.location)
    }

    with _INFER_LOCK:
        gtfs_index: GTFSIndex | None = None
        try:
            if needed_bus_locs and gtfs_zip_path and Path(gtfs_zip_path).exists():
                gtfs_index = GTFSIndex.from_zip(gtfs_zip_path, needed_bus_locs)

            results: dict[int, InferredTrip] = {}
            prior_sources: list[tuple[str, str, str, int]] = list(confirmed_priors_seed)
            refinable: list[tuple[int, RawTap, RawTap | None, RawTap | None]] = []

            # Pass 1
            for key, entry, missing, nxt in items:
                inf = infer_missing_trip(entry, missing, nxt, gtfs_index, lrt_patterns, priors=None)
                if inf is None:
                    continue
                results[key] = inf
                norm_e = normalize_stop_name(entry.location)
                if inf.confidence == "high":
                    prior_sources.append((norm_e, inf.route, inf.direction, 2))
                elif inf.confidence == "medium":
                    prior_sources.append((norm_e, inf.route, inf.direction, 1))
                    refinable.append((key, entry, missing, nxt))
                else:
                    refinable.append((key, entry, missing, nxt))

            # Pass 2: refine medium/low-confidence inferences using weighted rider priors
            if refinable and prior_sources:
                by_stop: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)
                global_counts: Counter[tuple[str, str]] = Counter()
                for norm_e, route, direction, weight in prior_sources:
                    by_stop[norm_e][(route, direction)] += weight
                    global_counts[(route, direction)] += weight
                priors = RoutePriors(by_stop=by_stop, global_counts=global_counts)

                for key, entry, missing, nxt in refinable:
                    refined = infer_missing_trip(
                        entry, missing, nxt, gtfs_index, lrt_patterns, priors=priors
                    )
                    if refined is not None:
                        results[key] = refined

            return results
        finally:
            gtfs_index = None
            gc.collect()
