/**
 * What a rider's past rides say about an unclear one. Same rules as app/analyzer.py.
 * Only confirmed rides count, and never a guess: otherwise one wrong guess would back the next.
 */

import { addSecondsToIsoLocal, parseIsoLocal } from "./arc_csv.js";
import { normalizeStopName } from "./transit.js";

function incCounter(map, key, subKey) {
  let inner = map.get(key);
  if (!inner) {
    inner = new Map();
    map.set(key, inner);
  }
  inner.set(subKey, (inner.get(subKey) || 0) + 1);
}

function getCount(map, key, subKey) {
  return map.get(key)?.get(subKey) || 0;
}

function computeMedianRounded(values) {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  if (sorted.length % 2 === 1) {
    return Math.round(sorted[mid]);
  }
  return Math.round((sorted[mid - 1] + sorted[mid]) / 2);
}

const CLEAR_RIDES = 3;

/** Whether past rides clearly favour an answer: at least 3 rides, and 4 out of 5, gave it. */
export function isClearFavourite(hits, total) {
  return hits >= CLEAR_RIDES && hits * 5 >= total * 4;
}

export class HistoricalAnalyzer {
  constructor(rides = []) {
    this.pairCounts = new Map(); // "normEntry|normExit" -> Map("route\0dir" -> count)
    this.pairHourCounts = new Map(); // "normEntry|normExit|hour" -> Map("route\0dir" -> count)
    this.pairWeekdayCounts = new Map(); // "normEntry|normExit|weekday" -> Map("route\0dir" -> count)
    this.routeCounts = new Map(); // "route\0dir" -> count

    this.exitByStopHour = new Map(); // "normEntry|hour" -> Array<{route, direction, exitStop, durationSeconds}>
    this.exitByStop = new Map(); // "normEntry" -> Array<{route, direction, exitStop, durationSeconds}>
    this.pairSeconds = new Map(); // "normEntry|normExit" -> Array<durationSeconds>

    this._build(rides);
  }

  _build(rides) {
    for (const r of rides) {
      if (r.status !== "confirmed" || r.is_guessed) continue;
      const route = r.route;
      const direction = r.direction;
      const entryStop = r.entry_stop;
      const exitStop = r.exit_stop;
      const startStr = r.start_time;
      const durationSec = r.duration_seconds;

      if (!route || !direction || !entryStop || !exitStop || !startStr) continue;
      if (
        [route, direction, entryStop, exitStop].some((v) => String(v).includes("Unknown"))
      ) {
        continue;
      }

      const startDt = parseIsoLocal(startStr);
      if (!startDt) continue;

      const normEntry = normalizeStopName(entryStop);
      const normExit = normalizeStopName(exitStop);
      const rdKey = `${route}\0${direction}`;
      const pairKey = `${normEntry}|${normExit}`;

      incCounter(this.pairCounts, pairKey, rdKey);
      incCounter(this.pairHourCounts, `${pairKey}|${startDt.hour}`, rdKey);
      incCounter(this.pairWeekdayCounts, `${pairKey}|${startDt.weekday}`, rdKey);
      this.routeCounts.set(rdKey, (this.routeCounts.get(rdKey) || 0) + 1);

      if (
        durationSec !== null &&
        durationSec !== undefined &&
        Number(durationSec) > 0 &&
        Number(durationSec) < 4 * 3600
      ) {
        const entry = {
          route,
          direction,
          exitStop,
          durationSeconds: Math.trunc(Number(durationSec)),
        };
        const shKey = `${normEntry}|${startDt.hour}`;
        if (!this.exitByStopHour.has(shKey)) this.exitByStopHour.set(shKey, []);
        this.exitByStopHour.get(shKey).push(entry);

        if (!this.exitByStop.has(normEntry)) this.exitByStop.set(normEntry, []);
        this.exitByStop.get(normEntry).push(entry);

        if (!this.pairSeconds.has(pairKey)) this.pairSeconds.set(pairKey, []);
        this.pairSeconds.get(pairKey).push(entry.durationSeconds);
      }
    }
  }

  /** How long this ride usually takes, or null if none is known. */
  usualSeconds(entryStop, exitStop) {
    const known = this.pairSeconds.get(`${normalizeStopName(entryStop)}|${normalizeStopName(exitStop)}`);
    return known ? computeMedianRounded(known) : null;
  }

  /**
   * The routes, best first. The first is `strong` if past rides between these stops clearly favour
   * it: those near this time of day if there are enough of them, otherwise all.
   */
  rankCandidates(entryStop, exitStop, startTimeIso, candidates) {
    const startDt = parseIsoLocal(startTimeIso);
    const normEntry = normalizeStopName(entryStop);
    const normExit = normalizeStopName(exitStop);
    const pairKey = `${normEntry}|${normExit}`;
    const hour = startDt ? startDt.hour : 0;
    const weekday = startDt ? startDt.weekday : 0;
    const hoursWindow = [(hour + 23) % 24, hour, (hour + 1) % 24];

    const scored = candidates.map(([route, direction], idx) => {
      const rdKey = `${route}\0${direction}`;
      const pairHits = getCount(this.pairCounts, pairKey, rdKey);
      const hourHits = hoursWindow.reduce(
        (acc, h) => acc + getCount(this.pairHourCounts, `${pairKey}|${h}`, rdKey),
        0
      );
      const weekdayHits = getCount(this.pairWeekdayCounts, `${pairKey}|${weekday}`, rdKey);
      const globalHits = this.routeCounts.get(rdKey) || 0;

      const score =
        pairHits * 10.0 +
        hourHits * 5.0 +
        weekdayHits * 3.0 +
        Math.min(globalHits, 50) * 0.1;

      const reasonParts = [];
      if (pairHits) reasonParts.push(`${pairHits}× on this stop pair`);
      if (hourHits) {
        reasonParts.push(`${hourHits}× near this hour`);
      } else if (globalHits) {
        reasonParts.push(`${globalHits}× overall`);
      }

      return {
        idx,
        pairHits,
        hourHits,
        item: {
          route,
          direction,
          score: Math.round(score * 100) / 100,
          history_count: pairHits,
          reason: reasonParts.length > 0 ? reasonParts.join(", ") : "Schedule match",
          strong: false,
        },
      };
    });

    scored.sort((a, b) => {
      if (b.item.score !== a.item.score) return b.item.score - a.item.score;
      if (a.idx !== b.idx) return a.idx - b.idx;
      if (a.item.route !== b.item.route) return a.item.route < b.item.route ? -1 : 1;
      return a.item.direction < b.item.direction ? -1 : a.item.direction > b.item.direction ? 1 : 0;
    });

    if (scored.length > 0) {
      const total = (hits) => scored.reduce((sum, s) => sum + s[hits], 0);
      const hits = total("hourHits") >= CLEAR_RIDES ? "hourHits" : "pairHits";
      scored[0].item.strong = isClearFavourite(scored[0][hits], total(hits));
    }
    return scored.map((s) => s.item);
  }

  suggestExit(entryStop, startTimeIso) {
    const startDt = parseIsoLocal(startTimeIso);
    if (!startDt) return null;

    const normEntry = normalizeStopName(entryStop);
    const hour = startDt.hour;
    const candidates = [];
    for (const h of [(hour + 23) % 24, hour, (hour + 1) % 24]) {
      const list = this.exitByStopHour.get(`${normEntry}|${h}`);
      if (list) candidates.push(...list);
    }
    if (candidates.length === 0) {
      const fallback = this.exitByStop.get(normEntry);
      if (fallback) candidates.push(...fallback);
    }
    if (candidates.length === 0) return null;

    const counts = new Map();
    for (const c of candidates) {
      const key = `${c.route}\0${c.direction}\0${normalizeStopName(c.exitStop)}`;
      counts.set(key, (counts.get(key) || 0) + 1);
    }

    let bestKey = null;
    let hitCount = -1;
    for (const [k, cnt] of counts.entries()) {
      if (cnt > hitCount) {
        bestKey = k;
        hitCount = cnt;
      }
    }
    if (!bestKey) return null;

    const [bestRoute, bestDir, bestExitNorm] = bestKey.split("\0");
    const durations = [];
    let representativeExit = null;
    for (const c of candidates) {
      if (
        c.route === bestRoute &&
        c.direction === bestDir &&
        normalizeStopName(c.exitStop) === bestExitNorm
      ) {
        durations.push(c.durationSeconds);
        if (representativeExit === null) {
          representativeExit = c.exitStop;
        }
      }
    }
    if (durations.length === 0 || !representativeExit) return null;

    const medianSec = computeMedianRounded(durations);
    const endIso = addSecondsToIsoLocal(startDt.iso, medianSec);
    return {
      route: bestRoute,
      direction: bestDir,
      exit_stop: representativeExit,
      end_time: endIso,
      duration_seconds: medianSec,
      sample_count: hitCount,
      strong: isClearFavourite(hitCount, candidates.length),
    };
  }
}
