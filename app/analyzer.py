"""Historical analyzer built from SQLite ride history.

Provides two capabilities:
1. History-ranked disambiguation: orders candidate (route, direction) options
   by how often the user took each route for the same stop pair, hour window,
   and day-of-week.
2. Missing tap-off suggestion: suggests the most likely (route, direction,
   exit_stop, median_duration) for an incomplete ride so the user can accept it
   with one click instead of silently guessing.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import Counter, defaultdict
from typing import Any

from app.transit import normalize_stop_name

CLEAR_RIDES = 3


def is_clear_favourite(hits: int, total: int) -> bool:
    """Whether past rides clearly favour an answer: at least 3 rides, and 4 out of 5, gave it."""
    return hits >= CLEAR_RIDES and hits * 5 >= total * 4


class HistoricalAnalyzer:
    """Builds frequency & duration statistics from confirmed, non-guessed rides."""

    def __init__(self, rides: list[dict[str, Any]]):
        # (norm_entry, norm_exit) -> Counter[(route, dir)]
        self.pair_counts: dict[tuple[str, str], Counter[tuple[str, str]]] = defaultdict(Counter)
        # (norm_entry, norm_exit, hour) -> Counter[(route, dir)]
        self.pair_hour_counts: dict[tuple[str, str, int], Counter[tuple[str, str]]] = defaultdict(
            Counter
        )
        # (norm_entry, norm_exit, weekday) -> Counter[(route, dir)]
        self.pair_weekday_counts: dict[tuple[str, str, int], Counter[tuple[str, str]]] = (
            defaultdict(Counter)
        )
        # Global frequency per (route, dir)
        self.route_counts: Counter[tuple[str, str]] = Counter()

        # For missing exit tap suggestions:
        # (norm_entry, hour) -> list[(route, direction, exit_stop, duration_seconds)]
        self.exit_by_stop_hour: dict[tuple[str, int], list[tuple[str, str, str, int]]] = (
            defaultdict(list)
        )
        # norm_entry -> list[(route, direction, exit_stop, duration_seconds)]
        self.exit_by_stop: dict[str, list[tuple[str, str, str, int]]] = defaultdict(list)

        self._build(rides)

    def _build(self, rides: list[dict[str, Any]]) -> None:
        for r in rides:
            if r.get("status") != "confirmed" or r.get("is_guessed"):
                continue
            route = r.get("route")
            direction = r.get("direction")
            entry_stop = r.get("entry_stop")
            exit_stop = r.get("exit_stop")
            start_str = r.get("start_time")
            duration_sec = r.get("duration_seconds")

            if not (
                isinstance(route, str)
                and route
                and isinstance(direction, str)
                and direction
                and isinstance(entry_stop, str)
                and entry_stop
                and isinstance(exit_stop, str)
                and exit_stop
                and isinstance(start_str, str)
                and start_str
            ):
                continue
            if any("Unknown" in str(v) for v in (route, direction, entry_stop, exit_stop)):
                continue

            try:
                start_dt = dt.datetime.fromisoformat(start_str)
            except ValueError:
                continue

            norm_entry = normalize_stop_name(entry_stop)
            norm_exit = normalize_stop_name(exit_stop)
            rd = (route, direction)

            self.pair_counts[(norm_entry, norm_exit)][rd] += 1
            self.pair_hour_counts[(norm_entry, norm_exit, start_dt.hour)][rd] += 1
            self.pair_weekday_counts[(norm_entry, norm_exit, start_dt.weekday())][rd] += 1
            self.route_counts[rd] += 1

            if duration_sec is not None and 0 < int(duration_sec) < 4 * 3600:
                entry = (route, direction, exit_stop, int(duration_sec))
                self.exit_by_stop_hour[(norm_entry, start_dt.hour)].append(entry)
                self.exit_by_stop[norm_entry].append(entry)

    def rank_candidates(
        self,
        entry_stop: str,
        exit_stop: str,
        start_time: dt.datetime,
        candidates: list[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        """Scores and ranks (route, direction) candidates using the user's history.

        The first is `strong` if past rides between these stops clearly favour it: those near this
        time of day if there are enough of them, otherwise all.
        """
        norm_entry = normalize_stop_name(entry_stop)
        norm_exit = normalize_stop_name(exit_stop)
        hour = start_time.hour
        weekday = start_time.weekday()
        hours_window = [(hour - 1) % 24, hour, (hour + 1) % 24]

        scored: list[tuple[tuple[float, int, str, str], int, int, dict[str, Any]]] = []
        for idx, (route, direction) in enumerate(candidates):
            rd = (route, direction)
            pair_hits = self.pair_counts[(norm_entry, norm_exit)][rd]
            hour_hits = sum(
                self.pair_hour_counts[(norm_entry, norm_exit, h)][rd] for h in hours_window
            )
            weekday_hits = self.pair_weekday_counts[(norm_entry, norm_exit, weekday)][rd]
            global_hits = self.route_counts[rd]

            # Weighted score: same stop pair + time window dominates, then weekday,
            # then general pair, then overall route usage.
            score = (
                pair_hits * 10.0 + hour_hits * 5.0 + weekday_hits * 3.0 + min(global_hits, 50) * 0.1
            )

            reason_parts = []
            if pair_hits:
                reason_parts.append(f"{pair_hits}× on this stop pair")
            if hour_hits:
                reason_parts.append(f"{hour_hits}× near this hour")
            elif global_hits:
                reason_parts.append(f"{global_hits}× overall")

            item = {
                "route": route,
                "direction": direction,
                "score": round(score, 2),
                "history_count": pair_hits,
                "reason": ", ".join(reason_parts) if reason_parts else "Schedule match",
                "strong": False,
            }
            # Negative score for descending sort, then original order as tie-breaker
            scored.append(((-score, idx, route, direction), pair_hits, hour_hits, item))

        scored.sort(key=lambda x: x[0])
        if scored:
            _, top_pair_hits, top_hour_hits, top = scored[0]
            near_this_hour = sum(hour_hits for _, _, hour_hits, _ in scored)
            if near_this_hour >= CLEAR_RIDES:
                top["strong"] = is_clear_favourite(top_hour_hits, near_this_hour)
            else:
                at_any_hour = sum(pair_hits for _, pair_hits, _, _ in scored)
                top["strong"] = is_clear_favourite(top_pair_hits, at_any_hour)
        return [item for _, _, _, item in scored]

    def suggest_exit(self, entry_stop: str, start_time: dt.datetime) -> dict[str, Any] | None:
        """Suggests the most frequent (route, direction, exit_stop, median_duration) for entry."""
        norm_entry = normalize_stop_name(entry_stop)
        hour = start_time.hour
        candidates: list[tuple[str, str, str, int]] = []
        for h in ((hour - 1) % 24, hour, (hour + 1) % 24):
            candidates.extend(self.exit_by_stop_hour.get((norm_entry, h), []))
        if not candidates:
            candidates = list(self.exit_by_stop.get(norm_entry, []))
        if not candidates:
            return None

        counts: Counter[tuple[str, str, str]] = Counter()
        for route, direction, exit_stop, _ in candidates:
            counts[(route, direction, normalize_stop_name(exit_stop))] += 1

        (best_route, best_dir, best_exit_norm), hit_count = counts.most_common(1)[0]
        durations = []
        representative_exit = None
        for route, direction, exit_stop, dur in candidates:
            if (route, direction, normalize_stop_name(exit_stop)) == (
                best_route,
                best_dir,
                best_exit_norm,
            ):
                durations.append(dur)
                if representative_exit is None:
                    representative_exit = exit_stop

        if not durations or not representative_exit:
            return None

        median_sec = int(round(statistics.median(durations)))
        end_dt = start_time + dt.timedelta(seconds=median_sec)
        return {
            "route": best_route,
            "direction": best_dir,
            "exit_stop": representative_exit,
            "end_time": end_dt.isoformat(timespec="seconds"),
            "duration_seconds": median_sec,
            "sample_count": hit_count,
            "strong": is_clear_favourite(hit_count, len(candidates)),
        }
