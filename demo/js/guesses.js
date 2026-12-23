/**
 * Where a ride without an exit tap probably ended, judged by where the next ride began.
 * Only the browser version does this, because many people who open it never tap off.
 */

import { addSecondsToIsoLocal } from "./arc_csv.js";
import {
  LRT_STOP_ALIASES,
  findMatchingRoutes,
  isSuspiciousStop,
  normalizeStopName,
} from "./transit.js";

/** Bus and LRT stops at one place, which ETS gives different names. */
export const SAME_PLACE = [
  ["belvedere transit centre", "belvedere station"],
  ["century park transit centre", "century park station"],
  ["coliseum transit centre", "coliseum station"],
  ["davies transit centre", "davies station"],
  ["east clareview transit centre", "west clareview transit centre", "clareview station"],
  ["government transit centre", "government station"],
  ["kingsway rah transit centre", "kingsway rah station"],
  ["mill woods transit centre", "mill woods stop"],
  ["south campus fort edmonton transit centre", "south campus ft edmonton station"],
  ["southgate transit centre", "southgate station"],
  ["stadium transit centre", "stadium station"],
  ["university transit centre", "university station"],
];
const PLACES = new Map(SAME_PLACE.flatMap((names) => names.map((name) => [name, names])));

/** Every normalized name of the place where this stop is, its own name first. */
export function namesOfPlace(stop) {
  const name = normalizeStopName(stop);
  const station = LRT_STOP_ALIASES[name] ?? name;
  return [...new Set([name, station, ...(PLACES.get(station) ?? [])])];
}

/** One name for a place, to compare and count places by. */
export const placeKey = (stop) => namesOfPlace(stop).sort()[0];

const indexes = new WeakMap();

/** The patterns that serve each stop, and those of each route. Built once per timetable. */
function indexOf(patterns) {
  if (!indexes.has(patterns)) {
    const byStop = new Map();
    const byRoute = new Map();
    const add = (map, key, pattern) => map.set(key, [...(map.get(key) ?? []), pattern]);
    for (const pattern of patterns) {
      add(byRoute, pattern.route, pattern);
      for (const stop of pattern.stopSet) add(byStop, stop, pattern);
    }
    indexes.set(patterns, { byStop, byRoute });
  }
  return indexes.get(patterns);
}

/**
 * The stop of `there` across the road from `stop`, which only the other direction (`back`) serves:
 * it lies between the nearest stops that both directions share. Null if too far from any.
 */
function acrossTheRoad(there, back, start, stop) {
  const at = back.normalizedStops.indexOf(stop);
  const nearestShared = (step) => {
    for (let i = at + step; i >= 0 && i < back.normalizedStops.length; i += step) {
      const shared = there.normalizedStops.indexOf(back.normalizedStops[i]);
      if (shared !== -1) return { index: shared, steps: Math.abs(i - at) };
    }
    return null;
  };
  const before = nearestShared(1); // the other direction runs the other way round
  const after = nearestShared(-1);
  let index;
  let span;
  if (before && after) {
    span = after.index - before.index;
    if (span < 0 || span > 8) return null;
    index = Math.round(before.index + (span * before.steps) / (before.steps + after.steps));
  } else {
    const only = before ?? after;
    if (!only || only.steps > 4) return null;
    span = 2 * only.steps;
    index = only.index + (before ? only.steps : -only.steps);
  }
  if (index <= start || index >= there.stops.length) return null;
  return { exit_stop: there.stops[index], span };
}

/**
 * The routes that could have taken someone from `entryStop` to where they next got on, each with
 * the stop where they would have got off. Empty if no route explains it.
 */
export function routesToNextBoarding(entryStop, nextStop, patterns, isLrt = null) {
  if (isSuspiciousStop(entryStop) || isSuspiciousStop(nextStop) || !patterns?.length) return [];
  const entry = normalizeStopName(entryStop);
  const targets = namesOfPlace(nextStop);
  if (targets.includes(entry)) return [];

  const { byStop, byRoute } = indexOf(patterns);
  const possible = (byStop.get(LRT_STOP_ALIASES[entry] ?? entry) ?? []).filter(
    (pattern) => isLrt === null || pattern.isLrt === isLrt
  );
  const found = new Map();
  const keep = (pattern, method, { exit_stop, span = 0 }) => {
    const key = `${pattern.route}\0${pattern.direction}`;
    if (!found.has(key) || span < found.get(key).span) {
      found.set(key, { route: pattern.route, direction: pattern.direction, exit_stop, method, span });
    }
  };

  for (const pattern of possible) {
    const target = targets.find((name) => pattern.connects(entry, name));
    if (target) keep(pattern, "next_boarding", { exit_stop: pattern.canonicalStopName(target) });
  }
  if (found.size === 0) {
    for (const there of possible) {
      const start = there.normalizedStops.indexOf(entry);
      for (const back of byRoute.get(there.route)) {
        if (start === -1 || back.direction === there.direction) continue;
        const stop = targets.find((name) => back.stopSet.has(name));
        const exit = stop && acrossTheRoad(there, back, start, stop);
        if (exit) keep(there, "across_the_road", exit);
      }
    }
  }
  return [...found.values()].map(({ span, ...guess }) => guess);
}

/** Both a ride's stops are certain: tapped, or entered by a person. */
const hasKnownExit = (ride) =>
  ["confirmed", "needs_disambiguation"].includes(ride.status) &&
  !ride.is_guessed &&
  !isSuspiciousStop(ride.exit_stop);

/** Guesses the exits that are missing. Make a new one whenever rides have changed. */
export class ExitGuesser {
  constructor(rides, history, patterns) {
    this.history = history;
    this.patterns = patterns ?? [];
    this.next = new Map(); // ride -> the one that began after it
    this.sameTrip = new Map(); // tripKey -> past rides with a known exit

    const inOrder = rides
      .filter((ride) => ride.status !== "deleted" && ride.start_time)
      .sort((a, b) => (a.start_time < b.start_time ? -1 : a.start_time > b.start_time ? 1 : a.id - b.id));
    inOrder.forEach((ride, i) => {
      const next = inOrder[i + 1];
      if (!next) return;
      this.next.set(ride, next);
      if (!hasKnownExit(ride) || isSuspiciousStop(next.entry_stop)) return;
      const key = this.tripKey(ride, next);
      this.sameTrip.set(key, [...(this.sameTrip.get(key) ?? []), ride]);
    });
  }

  tripKey(ride, next) {
    return `${normalizeStopName(ride.entry_stop)}|${placeKey(next.entry_stop)}`;
  }

  /**
   * The best guess for a ride, or null. It is `strong` if one route fits or past rides clearly
   * favour one. If several routes fit, `routes` lists them, best first.
   */
  guess(ride) {
    const next = this.next.get(ride);
    const fits = next ? this.fitsFor(ride, next) : [];
    if (fits.length === 0) {
      const usual = this.history.suggestExit(ride.entry_stop, ride.start_time);
      return usual && this.endingBefore(next, { ...usual, method: "past_rides", routes: [] });
    }

    const ranked = this.history
      .rankCandidates(ride.entry_stop, fits[0].exit_stop, ride.start_time, fits.map((f) => [f.route, f.direction]))
      .map((c) => ({ ...c, ...fits.find((f) => f.route === c.route && f.direction === c.direction) }));
    const { route, direction, exit_stop, method, strong } = ranked[0];
    const seconds = this.history.usualSeconds(ride.entry_stop, exit_stop);
    return this.endingBefore(next, {
      route,
      direction,
      exit_stop,
      end_time: seconds ? addSecondsToIsoLocal(ride.start_time, seconds) : null,
      duration_seconds: seconds,
      sample_count: fits.sample_count ?? 0,
      strong: ranked.length === 1 || strong,
      method,
      routes: ranked.length > 1 ? ranked : [],
    });
  }

  /** The routes that explain where the next ride began, each with the stop to get off at. */
  fitsFor(ride, next) {
    const isLrt = ride.service_type ? ride.service_type === "ETS LRT" : null;
    const before = this.sameTrip.get(this.tripKey(ride, next)) ?? [];
    const exits = new Map();
    for (const { exit_stop } of before) {
      const key = placeKey(exit_stop);
      exits.set(key, [...(exits.get(key) ?? []), exit_stop]);
    }
    const [usual] = [...exits.values()].sort((a, b) => b.length - a.length);
    if (usual && usual.length * 2 > before.length) {
      const exit_stop = usual[0];
      const routes = findMatchingRoutes(ride.entry_stop, exit_stop, this.patterns, { isLrt });
      if (routes.length > 0) {
        const fits = routes.map(([route, direction]) => ({ route, direction, exit_stop, method: "same_trip" }));
        return Object.assign(fits, { sample_count: usual.length });
      }
    }
    return routesToNextBoarding(ride.entry_stop, next.entry_stop, this.patterns, isLrt);
  }

  /** Drops an end time after the next ride had begun: that ride was shorter than usual. */
  endingBefore(next, guess) {
    const isPossible = !next || !guess.end_time || guess.end_time <= next.start_time;
    return isPossible ? guess : { ...guess, end_time: null, duration_seconds: null };
  }
}
