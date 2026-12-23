"""Core transit domain logic: stop normalization, LRT definitions, and route matching."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

BAD_STOP_NAMES = frozenset({"", "unknown", "rsfs default location"})
_BAY_RE = re.compile(r"\s+Bay\s+(\w+)$", flags=re.IGNORECASE)


def stop_without_bay(name: str) -> str:
    """Normalizes whitespace and strips a trailing 'Bay X'."""
    return _BAY_RE.sub("", " ".join((name or "").replace("\xa0", " ").split()))


def normalize_stop_name(name: str) -> str:
    """Normalize whitespace, strip trailing 'Bay X' suffixes, and lowercase."""
    return stop_without_bay(name).lower()


def extract_bay(name: str) -> str:
    """Returns trailing bay code in uppercase (e.g. 'Transit Centre Bay D' -> 'D'), or ''."""
    cleaned = " ".join((name or "").replace("\xa0", " ").split()).strip()
    match = _BAY_RE.search(cleaned)
    return match.group(1).upper() if match else ""


def is_suspicious_stop(name: str | None) -> bool:
    """Returns True if the stop name indicates missing/broken Arc terminal GPS."""
    if not name:
        return True
    return normalize_stop_name(name) in BAD_STOP_NAMES


LRT_STOP_ALIASES: dict[str, str] = {
    "buffalo crossing station": "government station",
    "nait - blatchford market station": "nait blatchford market station",
    "churchill stop": "churchill station",
}


@dataclass(frozen=True)
class RoutePattern:
    """A single ordered stop sequence for an ETS bus route or LRT line."""

    route: str
    direction: str
    stops: tuple[str, ...]
    normalized_stops: tuple[str, ...]
    is_lrt: bool = False
    # Lets connects() rule out almost every pattern without walking its stops.
    stop_set: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "stop_set", frozenset(self.normalized_stops))

    @classmethod
    def create(
        cls,
        route: str,
        direction: str,
        stops: list[str] | tuple[str, ...],
        *,
        is_lrt: bool = False,
    ) -> RoutePattern:
        stops_tuple = tuple(stops)
        norm_tuple = tuple(normalize_stop_name(s) for s in stops_tuple)
        return cls(
            route=route,
            direction=direction,
            stops=stops_tuple,
            normalized_stops=norm_tuple,
            is_lrt=is_lrt,
        )

    def matches(self, entry_stop: str, exit_stop: str) -> bool:
        """True if entry_stop strictly precedes exit_stop anywhere in this stop sequence.

        Unlike the legacy implementation, this:
        1. Rejects entry == exit (preventing stuck-terminal taps from silently matching).
        2. Checks every occurrence of entry_stop (properly handling loop routes).
        """
        return self.connects(normalize_stop_name(entry_stop), normalize_stop_name(exit_stop))

    def connects(self, norm_entry: str, norm_exit: str) -> bool:
        """Same as matches(), for names that are already normalized."""
        if self.is_lrt:
            norm_entry = LRT_STOP_ALIASES.get(norm_entry, norm_entry)
            norm_exit = LRT_STOP_ALIASES.get(norm_exit, norm_exit)
        if not norm_entry or not norm_exit or norm_entry == norm_exit:
            return False
        if norm_entry not in self.stop_set or norm_exit not in self.stop_set:
            return False

        for idx, stop in enumerate(self.normalized_stops):
            if stop == norm_entry:
                if norm_exit in self.normalized_stops[idx + 1 :]:
                    return True
        return False


def build_lrt_patterns() -> list[RoutePattern]:
    """Edmonton LRT lines with all passenger stations verified against ETS GTFS 261126_1307.

    - Capital Line includes McKernan Belgravia Station and Coliseum Station.
    - Valley Line includes Muttart Stop, Avonmore Stop, Millbourne Woodvale Stop,
      and Grey Nuns Stop.
    - Metro Line currently terminates at NAIT Blatchford Market Station (not Blatchford Gate).
    - GTFS spelling variants (Buffalo Crossing Station, NAIT - Blatchford Market Station,
      Churchill Stop) resolve via LRT_STOP_ALIASES.
    """
    capital_stops = [
        "Century Park Station",
        "Southgate Station",
        "South Campus Ft Edmonton Station",
        "McKernan Belgravia Station",
        "Health Sciences Jubilee Station",
        "University Station",
        "Government Station",
        "Corona Station",
        "Bay Enterprise Square Station",
        "Central Station",
        "Churchill Station",
        "Stadium Station",
        "Coliseum Station",
        "Belvedere Station",
        "Clareview Station",
    ]
    metro_stops = [
        "Health Sciences Jubilee Station",
        "University Station",
        "Government Station",
        "Corona Station",
        "Bay Enterprise Square Station",
        "Central Station",
        "Churchill Station",
        "MacEwan Station",
        "Kingsway RAH Station",
        "NAIT Blatchford Market Station",
    ]
    valley_stops = [
        "102 Street Stop",
        "Churchill Station",
        "Quarters Stop",
        "Muttart Stop",
        "Strathearn Stop",
        "Holyrood Stop",
        "Bonnie Doon Stop",
        "Avonmore Stop",
        "Davies Station",
        "Millbourne Woodvale Stop",
        "Grey Nuns Stop",
        "Mill Woods Stop",
    ]

    return [
        RoutePattern.create("Capital Line", "Clareview", capital_stops, is_lrt=True),
        RoutePattern.create("Capital Line", "Century Park", capital_stops[::-1], is_lrt=True),
        RoutePattern.create("Metro Line", "NAIT", metro_stops, is_lrt=True),
        RoutePattern.create("Metro Line", "Health Sciences", metro_stops[::-1], is_lrt=True),
        RoutePattern.create("Valley Line", "Mill Woods", valley_stops, is_lrt=True),
        RoutePattern.create("Valley Line", "102 Street", valley_stops[::-1], is_lrt=True),
    ]


def find_matching_routes(
    entry_stop: str,
    exit_stop: str,
    patterns: list[RoutePattern],
    *,
    is_lrt: bool | None = None,
) -> list[tuple[str, str]]:
    """Returns deduplicated (route, direction) candidates matching entry -> exit.

    When is_lrt is known from Arc's Service Type (ETS LRT vs ETS Local), only that mode can match:
    a bus route that happens to link two stations is not what an LRT rider took.
    """
    if is_suspicious_stop(entry_stop) or is_suspicious_stop(exit_stop):
        return []
    # Normalize once per ride, not once per pattern: there are over 500 patterns.
    norm_entry = normalize_stop_name(entry_stop)
    norm_exit = normalize_stop_name(exit_stop)
    if norm_entry == norm_exit:
        return []

    matches: list[tuple[str, str]] = []
    for pattern in patterns:
        if is_lrt is not None and pattern.is_lrt != is_lrt:
            continue
        key = (pattern.route, pattern.direction)
        if key not in matches and pattern.connects(norm_entry, norm_exit):
            matches.append(key)
    return matches


def linked_stops(
    stop: str, patterns: list[RoutePattern], *, is_lrt: bool | None = None, before: bool = False
) -> list[str]:
    """Where a ride from this stop can end without changing, or, with `before`, where a ride to it
    can have begun. Alphabetical and without bay letters."""
    norm_stop = normalize_stop_name(stop)
    names: dict[str, str] = {}
    for pattern in patterns:
        if (is_lrt is not None and pattern.is_lrt != is_lrt) or norm_stop not in pattern.stop_set:
            continue
        at = [i for i, name in enumerate(pattern.normalized_stops) if name == norm_stop]
        linked = pattern.stops[: at[-1]] if before else pattern.stops[at[0] + 1 :]
        for name in linked:
            names.setdefault(normalize_stop_name(name), stop_without_bay(name))
    names.pop(norm_stop, None)
    return [names[key] for key in sorted(names)]
