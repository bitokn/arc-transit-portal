/**
 * Core transit domain logic ported from app/transit.py (plus pattern-based single-tapper helpers).
 * Pure ES module — runs identically in modern browsers and Node.js tests.
 */

export const BAD_STOP_NAMES = new Set(["", "unknown", "rsfs default location"]);
const BAY_RE = /\s+Bay\s+(\w+)$/i;

// Co-located Edmonton Transit Centres <-> LRT Stations
export const TC_TO_LRT_STATION = {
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
  "kingsway rah transit centre": "kingsway rah station",
  "churchill": "churchill station",
};

export const LRT_STATION_TO_TC = Object.fromEntries(
  Object.entries(TC_TO_LRT_STATION).map(([tc, stn]) => [stn, tc])
);

/** Normalizes whitespace and strips a trailing "Bay X". */
export function stopWithoutBay(name) {
  return String(name || "")
    .replaceAll("\u00a0", " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .join(" ")
    .replace(BAY_RE, "");
}

export const normalizeStopName = (name) => stopWithoutBay(name).toLowerCase();

export function extractBay(name) {
  const cleaned = String(name || "")
    .replaceAll("\u00a0", " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .join(" ");
  const m = cleaned.match(BAY_RE);
  return m ? m[1].toUpperCase() : "";
}

export function isSuspiciousStop(name) {
  if (!name) return true;
  return BAD_STOP_NAMES.has(normalizeStopName(name));
}

export const LRT_STOP_ALIASES = {
  "buffalo crossing station": "government station",
  "nait - blatchford market station": "nait blatchford market station",
  "churchill stop": "churchill station",
};

export class RoutePattern {
  constructor(route, direction, stops, isLrt = false) {
    this.route = route;
    this.direction = direction;
    this.stops = Array.from(stops);
    this.normalizedStops = this.stops.map((s) => normalizeStopName(s));
    // Lets connects() rule out almost every pattern without walking its stops.
    this.stopSet = new Set(this.normalizedStops);
    this.isLrt = Boolean(isLrt);
  }

  static create(route, direction, stops, { isLrt = false } = {}) {
    return new RoutePattern(route, direction, stops, isLrt);
  }

  /**
   * True if entryStop strictly precedes exitStop anywhere in this stop sequence.
   * 1. Rejects entry == exit (preventing stuck-terminal taps from silently matching).
   * 2. Checks every occurrence of entryStop (properly handling loop routes).
   */
  matches(entryStop, exitStop) {
    return this.connects(normalizeStopName(entryStop), normalizeStopName(exitStop));
  }

  /** Same as matches(), for names that are already normalized. */
  connects(normEntry, normExit) {
    if (this.isLrt) {
      normEntry = LRT_STOP_ALIASES[normEntry] ?? normEntry;
      normExit = LRT_STOP_ALIASES[normExit] ?? normExit;
    }
    if (!normEntry || !normExit || normEntry === normExit) {
      return false;
    }

    if (!this.stopSet.has(normEntry) || !this.stopSet.has(normExit)) {
      return false;
    }

    for (let idx = 0; idx < this.normalizedStops.length; idx++) {
      if (this.normalizedStops[idx] === normEntry) {
        if (this.normalizedStops.indexOf(normExit, idx + 1) !== -1) {
          return true;
        }
      }
    }
    return false;
  }

  canonicalStopName(stop) {
    let norm = normalizeStopName(stop);
    if (this.isLrt) norm = LRT_STOP_ALIASES[norm] ?? norm;
    const idx = this.normalizedStops.indexOf(norm);
    return idx !== -1 ? this.stops[idx] : stop;
  }
}

/**
 * Edmonton LRT lines with all passenger stations verified against ETS GTFS 261126_1307.
 * Matches app/transit.py:build_lrt_patterns() exactly.
 */
export function buildLrtPatterns() {
  const capitalStops = [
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
  ];
  const metroStops = [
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
  ];
  const valleyStops = [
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
  ];

  return [
    RoutePattern.create("Capital Line", "Clareview", capitalStops, { isLrt: true }),
    RoutePattern.create("Capital Line", "Century Park", [...capitalStops].reverse(), { isLrt: true }),
    RoutePattern.create("Metro Line", "NAIT", metroStops, { isLrt: true }),
    RoutePattern.create("Metro Line", "Health Sciences", [...metroStops].reverse(), { isLrt: true }),
    RoutePattern.create("Valley Line", "Mill Woods", valleyStops, { isLrt: true }),
    RoutePattern.create("Valley Line", "102 Street", [...valleyStops].reverse(), { isLrt: true }),
  ];
}

/**
 * Where a ride from this stop can end without changing, or, with `before`, where a ride to it can
 * have begun. Alphabetical and without bay letters.
 */
export function linkedStops(stop, patterns, { isLrt = null, before = false } = {}) {
  const normStop = normalizeStopName(stop);
  const names = new Map();
  for (const pattern of patterns) {
    if ((isLrt !== null && pattern.isLrt !== isLrt) || !pattern.stopSet.has(normStop)) continue;
    const linked = before
      ? pattern.stops.slice(0, pattern.normalizedStops.lastIndexOf(normStop))
      : pattern.stops.slice(pattern.normalizedStops.indexOf(normStop) + 1);
    for (const name of linked) {
      const key = normalizeStopName(name);
      if (!names.has(key)) names.set(key, stopWithoutBay(name));
    }
  }
  names.delete(normStop);
  return [...names.keys()].sort().map((key) => names.get(key));
}

export function buildPatternsFromBundle(bundleData) {
  const trips = Array.isArray(bundleData?.trips) ? bundleData.trips : [];
  const patterns = trips.map((t) =>
    RoutePattern.create(t.route, t.dir, t.stops, { isLrt: false })
  );
  patterns.push(...buildLrtPatterns());
  return patterns;
}

/** Converts GTFS YYYYMMDD date string to YYYY-MM-DD, or null if absent/invalid. */
export function formatFeedDate(raw) {
  const s = String(raw || "").trim();
  if (!/^\d{8}$/.test(s)) return null;
  return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
}

/**
 * Checks whether the bundled ETS GTFS timetable has ended relative to todayIso (YYYY-MM-DD).
 * Returns metadata plus a user-facing warning message when expired.
 */
export function checkTimetableStatus(bundleData, todayIso = null) {
  const startDate = formatFeedDate(bundleData?.feed_start_date);
  const endDate = formatFeedDate(bundleData?.feed_end_date);
  const feedVersion = bundleData?.feed_version || "cached";
  let today = todayIso;
  if (!today) {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, "0");
    const d = String(now.getDate()).padStart(2, "0");
    today = `${y}-${m}-${d}`;
  }
  const isExpired = Boolean(endDate && today > endDate);
  const warningText = isExpired
    ? `The bundled ETS timetable (valid through ${endDate}) has ended. Recent route changes may not match until the timetable is refreshed.`
    : "";
  return { feedVersion, startDate, endDate, isExpired, warningText };
}

/**
 * Counts active bus rides whose date falls outside the bundled timetable's [startDate, endDate]
 * window and returns a plain-language notice when any do.
 */
export function summarizeTimetableCoverage(rides, timetableStatus) {
  const startDate = timetableStatus?.startDate || null;
  const endDate = timetableStatus?.endDate || null;
  if (!startDate && !endDate) {
    return { outOfRangeCount: 0, warningText: "" };
  }
  let outOfRangeCount = 0;
  for (const r of rides || []) {
    if (!r || r.status === "deleted") continue;
    if (r.service_type === "ETS LRT") continue;
    const day = String(r.start_time || "").slice(0, 10);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) continue;
    if ((startDate && day < startDate) || (endDate && day > endDate)) {
      outOfRangeCount++;
    }
  }
  if (outOfRangeCount === 0) {
    return { outOfRangeCount: 0, warningText: "" };
  }
  const span =
    startDate && endDate
      ? `${startDate} to ${endDate}`
      : startDate
        ? `from ${startDate}`
        : `through ${endDate}`;
  const noun = outOfRangeCount === 1 ? "bus ride falls" : "bus rides fall";
  return {
    outOfRangeCount,
    warningText:
      `${outOfRangeCount} ${noun} outside the bundled ETS timetable (${span}); ` +
      "older or newer schedules may differ from today's routes.",
  };
}

/**
 * Returns deduplicated [route, direction] candidates matching entry -> exit.
 * When isLrt is known from Arc's Service Type (ETS LRT vs ETS Local), only that mode can match:
 * a bus route that happens to link two stations is not what an LRT rider took.
 */
export function findMatchingRoutes(entryStop, exitStop, patterns, { isLrt = null } = {}) {
  if (isSuspiciousStop(entryStop) || isSuspiciousStop(exitStop)) {
    return [];
  }
  // Normalize once per ride, not once per pattern: there are over 500 patterns.
  const normEntry = normalizeStopName(entryStop);
  const normExit = normalizeStopName(exitStop);
  if (normEntry === normExit) {
    return [];
  }

  const seen = new Set();
  const matches = [];
  for (const pattern of patterns) {
    if (isLrt !== null && pattern.isLrt !== isLrt) continue;
    const key = `${pattern.route}\0${pattern.direction}`;
    if (!seen.has(key) && pattern.connects(normEntry, normExit)) {
      seen.add(key);
      matches.push([pattern.route, pattern.direction]);
    }
  }
  return matches;
}

/**
 * Lightweight client-side transfer / next-boarding missing-tap inference using RoutePatterns
 * and hub aliases (no 180 MB stop_times.txt required in the browser).
 */
export function inferMissingTapFromPatterns(
  entryTap,
  missingTap,
  nextEntryTap,
  patterns,
  priorCounts = new Map()
) {
  if (!entryTap?.location || isSuspiciousStop(entryTap.location)) {
    return null;
  }

  const lrtPatterns = patterns.filter((p) => p.isLrt);
  const busPatterns = patterns.filter((p) => !p.isLrt);
  const normEntry = normalizeStopName(entryTap.location);

  // 1. LRT transfer inference
  if (entryTap.isLrt) {
    const xferTap =
      missingTap && missingTap.location && !isSuspiciousStop(missingTap.location)
        ? missingTap
        : null;
    if (!xferTap) return null;

    const normXfer = normalizeStopName(xferTap.location);
    const lrtTarget = TC_TO_LRT_STATION[normXfer] || xferTap.location;
    const matches = [];
    const seen = new Set();
    for (const pat of lrtPatterns) {
      const key = `${pat.route}\0${pat.direction}`;
      if (seen.has(key)) continue;
      if (pat.matches(entryTap.location, lrtTarget)) {
        seen.add(key);
        matches.push([pat, pat.canonicalStopName(lrtTarget)]);
      }
    }
    if (!matches.length) return null;
    const [firstPat, canonicalExit] = matches[0];
    return {
      route: firstPat.route,
      direction: firstPat.direction,
      exitStop: canonicalExit,
      endTimeIso: xferTap.iso,
      endEpochSec: xferTap.epochSec,
      confidence: matches.length === 1 ? "high" : "medium",
      method: "lrt_transfer",
      candidateRoutes: matches.length > 1 ? matches.map(([p]) => [p.route, p.direction]) : [],
    };
  }

  // 2. Bus transfer or next-boarding destination hint against bus stop sequences
  const tryBusTarget = (targetLoc, endIso, endEpochSec, method) => {
    if (!targetLoc || isSuspiciousStop(targetLoc)) return null;
    const normTarget = normalizeStopName(targetLoc);
    if (normTarget === normEntry) return null;
    const altTarget = LRT_STATION_TO_TC[normTarget] || null;
    const targetsToCheck = altTarget ? [targetLoc, altTarget] : [targetLoc];

    for (const candidateTarget of targetsToCheck) {
      const matches = [];
      const seen = new Set();
      for (const pat of busPatterns) {
        const key = `${pat.route}\0${pat.direction}`;
        if (seen.has(key)) continue;
        if (pat.matches(entryTap.location, candidateTarget)) {
          seen.add(key);
          const prior = priorCounts.get(`${normEntry}|${pat.route}|${pat.direction}`) || 0;
          matches.push({
            route: pat.route,
            direction: pat.direction,
            exitStop: pat.canonicalStopName(candidateTarget),
            prior,
          });
        }
      }
      if (matches.length > 0) {
        matches.sort((a, b) => b.prior - a.prior);
        const top = matches[0];
        const hasUniqueTopPrior = matches.length === 1 || matches[0].prior > matches[1].prior;
        return {
          route: top.route,
          direction: top.direction,
          exitStop: top.exitStop,
          endTimeIso: endIso,
          endEpochSec: endEpochSec,
          confidence: matches.length === 1 ? "high" : "medium",
          method,
          candidateRoutes: hasUniqueTopPrior ? [] : matches.map((m) => [m.route, m.direction]),
        };
      }
    }
    return null;
  };

  if (missingTap && missingTap.location && !isSuspiciousStop(missingTap.location)) {
    const dtMin = (missingTap.epochSec - entryTap.epochSec) / 60;
    const isDoubleTap = dtMin <= 2 && normalizeStopName(missingTap.location) === normEntry;
    if (dtMin >= 0 && !isDoubleTap) {
      const hit = tryBusTarget(missingTap.location, missingTap.iso, missingTap.epochSec, "transfer");
      if (hit) return hit;
    }
  }

  if (nextEntryTap && nextEntryTap.location && !isSuspiciousStop(nextEntryTap.location)) {
    const dtHours = (nextEntryTap.epochSec - entryTap.epochSec) / 3600;
    if (dtHours >= 0.2 && dtHours <= 16.0) {
      const hit = tryBusTarget(nextEntryTap.location, null, null, "next_trip");
      if (hit) return hit;
    }
  }

  return null;
}
