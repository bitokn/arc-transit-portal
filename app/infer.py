"""Opt-in missing tap-off inference engine for single-tappers (riders who don't tap off).

NEVER runs unless explicitly opted into (`infer_missing_taps=True`). Normal two-tap
matching in sync_service.py takes strict precedence and never reads stop_times.txt.

Engineered for a 1 GB RAM GCP e2-micro VM:
  - Streams stop_times.txt ONE trip at a time and NEVER retains trip stop lists in RAM.
  - Precomputes target stop_ids (within 450m / 800m) once from stops.txt before streaming.
  - Keeps only the best candidate per (ride, route, direction) for Tier 1, Tier 2, and
    Tier 3 so Pass 1 and Pass 2 rider-prior refinement run in < 1 ms at ~15–30 MB peak RSS.
  - Serializes scans with _INFER_LOCK + gc.collect() so concurrent uploads cannot OOM.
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
from dataclasses import dataclass, field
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


def _agency_matches(trip_agency: str, tap_agency: str) -> bool:
    return not tap_agency or not trip_agency or trip_agency == tap_agency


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


@dataclass
class _ItemSpec:
    key: int
    entry_tap: RawTap
    missing_tap: RawTap | None
    next_entry_tap: RawTap | None
    norm_entry: str
    dtype: str
    t_min: float
    tap_agency: str
    entry_sids: set[str]
    # target stop_id -> (tier, dist_bucket, stop_name)
    t1_targets: dict[str, tuple[int, int, str]] = field(default_factory=dict)
    t1_max_dur: float | None = None
    t1_xfer_time: dt.datetime | None = None
    t2_targets: dict[str, tuple[int, int, str]] = field(default_factory=dict)
    # Collected during single streaming pass over stop_times.txt:
    # nominal_only (True/False) -> (rno, dir) -> (tier, dur_over, dist_bucket, time_diff, exit_name, sched_dur, sid, agency)
    t1_nom: dict[tuple[str, str], tuple[int, int, int, float, str, float | None, str, str]] = field(default_factory=dict)
    t1_any: dict[tuple[str, str], tuple[int, int, int, float, str, float | None, str, str]] = field(default_factory=dict)
    t2_nom: dict[tuple[str, str], tuple[int, int, int, float, str, float | None, str, str]] = field(default_factory=dict)
    t2_any: dict[tuple[str, str], tuple[int, int, int, float, str, float | None, str, str]] = field(default_factory=dict)
    # (rno, dir) -> (time_diff, sid, agency)
    t3_nom: dict[tuple[str, str], tuple[float, str, str]] = field(default_factory=dict)
    t3_any: dict[tuple[str, str], tuple[float, str, str]] = field(default_factory=dict)


def _compute_target_sids(
    target_loc: str,
    walk_radius_m: float,
    stops: dict[str, tuple[str, str, str, float | None, float | None]],
    stop_lookup_bay: dict[tuple[str, str], set[str]],
    stop_lookup_norm: dict[str, set[str]],
) -> dict[str, tuple[int, int, str]]:
    """Precomputes all GTFS stop_ids matching target_loc exactly (tier=0) or within walk_radius_m (tier=1)."""
    t_norm = normalize_stop_name(target_loc)
    t_alt = _LRT_STATION_TO_TC.get(t_norm)
    bay = extract_bay(target_loc)

    # Resolve target coordinates
    coord_sids = stop_lookup_bay.get((t_norm, bay)) if bay else None
    if not coord_sids:
        coord_sids = stop_lookup_norm.get(t_norm)
    if not coord_sids and t_alt:
        coord_sids = stop_lookup_norm.get(t_alt)
    t_pt: tuple[float, float] | None = None
    if coord_sids:
        pts = [
            (stops[s][3], stops[s][4])
            for s in coord_sids
            if s in stops and stops[s][3] is not None and stops[s][4] is not None
        ]
        if pts:
            t_pt = (
                sum(p[0] for p in pts) / len(pts),
                sum(p[1] for p in pts) / len(pts),
            )

    # Fast lat/lon bounding box pre-filter (~111 km per degree lat)
    lat_pad = (walk_radius_m / 111000.0) + 0.001
    lon_pad = (walk_radius_m / 65000.0) + 0.002 if t_pt else 0.0

    matched: dict[str, tuple[int, int, str]] = {}
    for sid, (name, norm, _, lat, lon) in stops.items():
        if norm == t_norm or (t_alt and norm == t_alt):
            matched[sid] = (0, 0, name)
        elif t_pt is not None and lat is not None and lon is not None:
            if abs(lat - t_pt[0]) > lat_pad or abs(lon - t_pt[1]) > lon_pad:
                continue
            dist = _haversine_m(t_pt[0], t_pt[1], lat, lon)
            if dist <= walk_radius_m:
                matched[sid] = (1, round(dist / 100.0), name)
    return matched


def _select_from_spec(
    spec: _ItemSpec,
    route_freq_at_sid: dict[str, Counter[tuple[str, str, str]]],
    priors: RoutePriors | None,
) -> InferredTrip | None:
    """Applies the exact 3-tier ranking formula to a pre-streamed _ItemSpec."""
    unique_routes: set[tuple[str, str]] = set()
    for sid in spec.entry_sids:
        for (rno, direction, agency) in route_freq_at_sid.get(sid, ()):
            if _agency_matches(agency, spec.tap_agency):
                unique_routes.add((rno, direction))

    def _pick_target(
        cands: dict[tuple[str, str], tuple[int, int, int, float, str, float | None, str, str]]
    ) -> tuple[str, str, str, float | None] | None:
        if not cands:
            return None
        best_key: tuple[str, str] | None = None
        best_rank: tuple[Any, ...] | None = None
        best_payload: tuple[str, float | None] = ("", None)
        for (rno, direction), (tier, dur_over, dist_b, tdiff, x_name, sdur, sid, agency) in cands.items():
            stop_prior = (
                priors.by_stop.get(spec.norm_entry, Counter()).get((rno, direction), 0)
                if priors
                else 0
            )
            glob_prior = priors.global_counts.get((rno, direction), 0) if priors else 0
            gtfs_freq = route_freq_at_sid[sid].get((rno, direction, agency), 0)
            rank = (
                tier,
                dur_over,
                dist_b,
                round(tdiff / 4.0),
                -stop_prior,
                -glob_prior,
                tdiff,
                -gtfs_freq,
            )
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_key = (rno, direction)
                best_payload = (x_name, sdur)
        assert best_key is not None
        return best_key[0], best_key[1], best_payload[0], best_payload[1]

    # Tier 1: Transfer location from Pass Missing Tap Fare
    t1_hit = _pick_target(spec.t1_nom) or _pick_target(spec.t1_any)
    if t1_hit is not None:
        rno, direction, exit_name, sched_dur = t1_hit
        if sched_dur is not None and spec.t1_max_dur is not None and 0 < sched_dur <= spec.t1_max_dur:
            est_end = spec.entry_tap.timestamp + dt.timedelta(minutes=round(sched_dur))
        else:
            est_end = spec.t1_xfer_time
        return InferredTrip(
            route=rno,
            direction=direction,
            exit_stop=exit_name,
            end_time=est_end,
            confidence="high",
            method="transfer",
        )

    # Tier 2: Next chronological boarding as destination hint
    t2_hit = _pick_target(spec.t2_nom) or _pick_target(spec.t2_any)
    if t2_hit is not None:
        rno, direction, exit_name, sched_dur = t2_hit
        est_end = (
            spec.entry_tap.timestamp + dt.timedelta(minutes=round(sched_dur))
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

    # Tier 3: Entry stop + exact bay + schedule + rider prior fallback
    t3_pool = spec.t3_nom
    if not t3_pool or min(v[0] for v in t3_pool.values()) > _FALLBACK_ALL_DAY_THRESHOLD_MIN:
        if spec.t3_any:
            t3_pool = spec.t3_any

    if t3_pool:
        best_key3: tuple[str, str] | None = None
        best_rank3: tuple[Any, ...] | None = None
        for (rno, direction), (tdiff, sid, agency) in t3_pool.items():
            stop_prior = (
                priors.by_stop.get(spec.norm_entry, Counter()).get((rno, direction), 0)
                if priors
                else 0
            )
            glob_prior = priors.global_counts.get((rno, direction), 0) if priors else 0
            gtfs_freq = route_freq_at_sid[sid].get((rno, direction, agency), 0)
            plausible = 0 if tdiff <= 12.0 else 1
            known_at_stop = 0 if stop_prior > 0 else 1
            rank3 = (
                plausible,
                known_at_stop,
                round(tdiff / 6.0),
                -stop_prior,
                -glob_prior,
                tdiff,
                -gtfs_freq,
            )
            if best_rank3 is None or rank3 < best_rank3:
                best_rank3 = rank3
                best_key3 = (rno, direction)
        if best_key3 is not None:
            return InferredTrip(
                route=best_key3[0],
                direction=best_key3[1],
                exit_stop=None,
                end_time=None,
                confidence="high" if len(unique_routes) == 1 else "low",
                method="schedule_only",
            )

    return None


def _stream_bus_specs(
    zip_path: Path | str,
    bus_items: list[tuple[int, RawTap, RawTap | None, RawTap | None]],
) -> tuple[dict[int, _ItemSpec], dict[str, Counter[tuple[str, str, str]]]]:
    """Single low-memory streaming pass over GTFS.zip populating candidate matches per item."""
    specs: dict[int, _ItemSpec] = {}
    route_freq_at_sid: dict[str, Counter[tuple[str, str, str]]] = defaultdict(Counter)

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

        stops: dict[str, tuple[str, str, str, float | None, float | None]] = {}
        stop_lookup_bay: dict[tuple[str, str], set[str]] = defaultdict(set)
        stop_lookup_norm: dict[str, set[str]] = defaultdict(set)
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
            stops[sid] = (name, norm, bay, lat, lon)
            stop_lookup_norm[norm].add(sid)
            if bay:
                stop_lookup_bay[(norm, bay)].add(sid)

        # Precompute target stop sets (cached by (target_loc, radius))
        target_cache: dict[tuple[str, float], dict[str, tuple[int, int, str]]] = {}

        def get_targets(loc: str, radius: float) -> dict[str, tuple[int, int, str]]:
            ck = (loc, radius)
            if ck not in target_cache:
                target_cache[ck] = _compute_target_sids(
                    loc, radius, stops, stop_lookup_bay, stop_lookup_norm
                )
            return target_cache[ck]

        items_at_sid: dict[str, list[_ItemSpec]] = defaultdict(list)
        needed_entry_sids: set[str] = set()

        for key, entry, missing, nxt in bus_items:
            if not entry.location or is_suspicious_stop(entry.location):
                continue
            norm_entry = normalize_stop_name(entry.location)
            bay = extract_bay(entry.location)
            entry_sids = (
                set(stop_lookup_bay[(norm_entry, bay)])
                if bay and (norm_entry, bay) in stop_lookup_bay
                else set(stop_lookup_norm.get(norm_entry, set()))
            )
            if not entry_sids:
                continue

            spec = _ItemSpec(
                key=key,
                entry_tap=entry,
                missing_tap=missing,
                next_entry_tap=nxt,
                norm_entry=norm_entry,
                dtype=_day_type_from_dt(entry.timestamp),
                t_min=entry.timestamp.hour * 60.0 + entry.timestamp.minute,
                tap_agency=entry.agency,
                entry_sids=entry_sids,
            )

            # Tier 1 target
            if missing and missing.location and not is_suspicious_stop(missing.location):
                xfer_loc = missing.location.strip()
                max_dur = (missing.timestamp - entry.timestamp).total_seconds() / 60.0
                is_dbl = max_dur <= _DOUBLE_TAP_MINUTES and normalize_stop_name(xfer_loc) == norm_entry
                if max_dur >= 0 and not is_dbl:
                    spec.t1_targets = get_targets(xfer_loc, _TRANSFER_WALK_M)
                    spec.t1_max_dur = max_dur
                    spec.t1_xfer_time = missing.timestamp

            # Tier 2 target
            if nxt and nxt.location and not is_suspicious_stop(nxt.location):
                next_loc = nxt.location.strip()
                dt_hours = (nxt.timestamp - entry.timestamp).total_seconds() / 3600.0
                if 0.2 <= dt_hours <= 16.0 and normalize_stop_name(next_loc) != norm_entry:
                    spec.t2_targets = get_targets(next_loc, _NEXT_TRIP_WALK_M)

            specs[key] = spec
            needed_entry_sids |= entry_sids
            for sid in entry_sids:
                items_at_sid[sid].append(spec)

        # Free stops lookup tables before reading trips.txt + stop_times.txt
        stops.clear()
        stop_lookup_bay.clear()
        stop_lookup_norm.clear()
        target_cache.clear()

        if not needed_entry_sids:
            return specs, route_freq_at_sid

        # Compact trip_id -> int meta_idx (avoids repeating strings across 50k+ trips)
        raw_trips: list[tuple[str, str, str, str, str]] = []
        headsigns: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
        for t in _read_gtfs_table(zf, "trips.txt"):
            rid = _clean(t.get("route_id"))
            if rid not in routes:
                continue
            rno, agency = routes[rid]
            did = _clean(t.get("direction_id"))
            hs = _clean(t.get("trip_headsign"))
            dtype = _day_type_from_service(_clean(t.get("service_id")))
            raw_trips.append((_clean(t.get("trip_id")), rno, agency, did, dtype))
            headsigns[(rno, agency, did)][hs] += 1

        dir_names: dict[tuple[str, str, str], str] = {
            key: _strip_route_prefix(counter.most_common(1)[0][0], key[0])
            for key, counter in headsigns.items()
        }
        headsigns.clear()

        meta_table: list[tuple[str, str, str, str]] = []
        meta_to_idx: dict[tuple[str, str, str, str], int] = {}
        trip_to_meta: dict[str, int] = {}
        for tid, rno, agency, did, dtype in raw_trips:
            m = (rno, dir_names[(rno, agency, did)], agency, dtype)
            idx = meta_to_idx.get(m)
            if idx is None:
                idx = len(meta_table)
                meta_to_idx[m] = idx
                meta_table.append(m)
            trip_to_meta[tid] = idx
        raw_trips.clear()
        dir_names.clear()
        meta_to_idx.clear()

        def flush(tid: str | None, rows: list[tuple[int, str, float | None]]) -> None:
            if not tid or len(rows) < 2:
                return
            midx = trip_to_meta.get(tid)
            if midx is None:
                return
            # Fast rejection before sorting: does this trip visit any needed boarding stop?
            if not any(sid in needed_entry_sids for _, sid, _ in rows):
                return
            rows.sort(key=lambda item: item[0])
            rno, direction, agency, dtype = meta_table[midx]
            rd_key = (rno, direction)

            # Exclude last stop (terminus / drop-off only) from boarding index
            for e_idx, (_, sid, dep) in enumerate(rows[:-1]):
                matching_specs = items_at_sid.get(sid)
                if not matching_specs:
                    continue
                route_freq_at_sid[sid][(rno, direction, agency)] += 1

                downstream = rows[e_idx + 1 :]
                for spec in matching_specs:
                    if not _agency_matches(agency, spec.tap_agency):
                        continue
                    tdiff = _schedule_time_diff(dep, spec.t_min)
                    is_nom = dtype == spec.dtype or dtype == "all"

                    # Tier 3 candidate update (smallest time_diff per route/dir)
                    if is_nom:
                        prev3 = spec.t3_nom.get(rd_key)
                        if prev3 is None or tdiff < prev3[0]:
                            spec.t3_nom[rd_key] = (tdiff, sid, agency)
                    prev3_any = spec.t3_any.get(rd_key)
                    if prev3_any is None or tdiff < prev3_any[0]:
                        spec.t3_any[rd_key] = (tdiff, sid, agency)

                    if dep is not None and tdiff > _MAX_SCHEDULE_DIFF_MIN:
                        continue
                    if not spec.t1_targets and not spec.t2_targets:
                        continue

                    # Scan downstream stops against precomputed Tier 1 / Tier 2 target sets
                    for _, x_sid, arr in downstream:
                        t1_hit = spec.t1_targets.get(x_sid)
                        if t1_hit is not None:
                            tier, dist_b, x_name = t1_hit
                            sdur = (arr - dep) if (dep is not None and arr is not None and arr >= dep) else None
                            max_d = spec.t1_max_dur
                            if max_d is None or sdur is None or sdur <= max_d + 10.0:
                                dur_over = 0 if (max_d is None or sdur is None or sdur <= max_d + 2.0) else 1
                                cand = (tier, dur_over, dist_b, tdiff, x_name, sdur, sid, agency)
                                if is_nom:
                                    p1 = spec.t1_nom.get(rd_key)
                                    if p1 is None or cand[:4] < p1[:4]:
                                        spec.t1_nom[rd_key] = cand
                                p1a = spec.t1_any.get(rd_key)
                                if p1a is None or cand[:4] < p1a[:4]:
                                    spec.t1_any[rd_key] = cand

                        t2_hit = spec.t2_targets.get(x_sid)
                        if t2_hit is not None:
                            tier2, dist_b2, x_name2 = t2_hit
                            sdur2 = (arr - dep) if (dep is not None and arr is not None and arr >= dep) else None
                            cand2 = (tier2, 0, dist_b2, tdiff, x_name2, sdur2, sid, agency)
                            if is_nom:
                                p2 = spec.t2_nom.get(rd_key)
                                if p2 is None or cand2[:4] < p2[:4]:
                                    spec.t2_nom[rd_key] = cand2
                            p2a = spec.t2_any.get(rd_key)
                            if p2a is None or cand2[:4] < p2a[:4]:
                                spec.t2_any[rd_key] = cand2

        # Stream stop_times.txt with positional csv.reader (~4x faster & zero per-row dicts)
        if "stop_times.txt" in zf.namelist():
            with zf.open("stop_times.txt") as raw_f:
                reader = csv.reader(io.TextIOWrapper(raw_f, encoding="utf-8-sig", newline=""))
                header = next(reader, None)
                if header:
                    col = {name.strip(): idx for idx, name in enumerate(header)}
                    i_tid = col.get("trip_id")
                    i_seq = col.get("stop_sequence")
                    i_sid = col.get("stop_id")
                    i_dep = col.get("departure_time")
                    i_arr = col.get("arrival_time")
                    if i_tid is not None and i_seq is not None and i_sid is not None:
                        current_tid: str | None = None
                        current_rows: list[tuple[int, str, float | None]] = []
                        for row in reader:
                            if len(row) <= i_tid:
                                continue
                            tid = row[i_tid].strip()
                            if tid != current_tid:
                                flush(current_tid, current_rows)
                                current_tid = tid
                                current_rows = []
                            if tid in trip_to_meta:
                                try:
                                    seq = int(row[i_seq].strip())
                                except (ValueError, IndexError):
                                    continue
                                dep_s = row[i_dep].strip() if (i_dep is not None and i_dep < len(row)) else ""
                                if not dep_s and i_arr is not None and i_arr < len(row):
                                    dep_s = row[i_arr].strip()
                                dep = _parse_gtfs_minutes(dep_s) if dep_s else None
                                sid = row[i_sid].strip() if i_sid < len(row) else ""
                                current_rows.append((seq, sid, dep))
                        flush(current_tid, current_rows)

    return specs, route_freq_at_sid


def infer_batch_missing_taps(
    items: list[tuple[int, RawTap, RawTap | None, RawTap | None]],
    confirmed_priors_seed: list[tuple[str, str, str, int]],
    gtfs_zip_path: Path | None,
    lrt_patterns: list[RoutePattern],
) -> dict[int, InferredTrip]:
    """Runs streaming Pass 1 + Pass 2 rider-prior refinement on a batch of missing-exit rides."""
    if not items:
        return {}

    results: dict[int, InferredTrip] = {}
    prior_sources: list[tuple[str, str, str, int]] = list(confirmed_priors_seed)
    bus_items: list[tuple[int, RawTap, RawTap | None, RawTap | None]] = []

    for key, entry, missing, nxt in items:
        if entry.is_lrt:
            inf = _infer_lrt_missing(entry, missing, lrt_patterns)
            if inf is not None:
                results[key] = inf
                if inf.confidence == "high":
                    prior_sources.append((normalize_stop_name(entry.location), inf.route, inf.direction, 2))
        elif entry.location and not is_suspicious_stop(entry.location):
            bus_items.append((key, entry, missing, nxt))

    if not bus_items or not gtfs_zip_path or not Path(gtfs_zip_path).exists():
        return results

    with _INFER_LOCK:
        try:
            specs, route_freq_at_sid = _stream_bus_specs(gtfs_zip_path, bus_items)
            refinable: list[_ItemSpec] = []

            # Pass 1
            for spec in specs.values():
                inf = _select_from_spec(spec, route_freq_at_sid, priors=None)
                if inf is None:
                    continue
                results[spec.key] = inf
                if inf.confidence == "high":
                    prior_sources.append((spec.norm_entry, inf.route, inf.direction, 2))
                elif inf.confidence == "medium":
                    prior_sources.append((spec.norm_entry, inf.route, inf.direction, 1))
                    refinable.append(spec)
                else:
                    refinable.append(spec)

            # Pass 2: refine medium/low-confidence inferences using weighted rider priors
            if refinable and prior_sources:
                by_stop: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)
                global_counts: Counter[tuple[str, str]] = Counter()
                for norm_e, route, direction, weight in prior_sources:
                    by_stop[norm_e][(route, direction)] += weight
                    global_counts[(route, direction)] += weight
                priors = RoutePriors(by_stop=by_stop, global_counts=global_counts)

                for spec in refinable:
                    refined = _select_from_spec(spec, route_freq_at_sid, priors=priors)
                    if refined is not None:
                        results[spec.key] = refined

            return results
        finally:
            gc.collect()


def infer_single_missing_trip(
    entry_tap: RawTap,
    missing_tap: RawTap | None,
    next_entry_tap: RawTap | None,
    gtfs_zip_path: Path | None,
    lrt_patterns: list[RoutePattern],
) -> InferredTrip | None:
    """Convenience helper for single-ride inference (used in unit tests)."""
    out = infer_batch_missing_taps(
        [(0, entry_tap, missing_tap, next_entry_tap)],
        [],
        gtfs_zip_path,
        lrt_patterns,
    )
    return out.get(0)
