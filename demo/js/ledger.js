/**
 * Client-side ride ledger, multi-CSV sync/merge engine, and localStorage persistence.
 * Ports app/db.py + app/sync_service.py to run 100% in the browser without a backend.
 */

import { HistoricalAnalyzer } from "./analyzer.js";
import { addSecondsToIsoLocal, pairTaps, parseArcCsvText, parseIsoLocal } from "./arc_csv.js";
import {
  findMatchingRoutes,
  inferMissingTapFromPatterns,
  isSuspiciousStop,
  normalizeStopName,
} from "./transit.js";

export const MAX_NORMAL_RIDE_SECONDS = 3 * 3600;
const WAITING = ["needs_disambiguation", "needs_review", "incomplete"];

// What a person can correct, and what the card recorded there.
const RECORDED = {
  entry_stop: "raw_entry_stop",
  start_time: "raw_entry_time",
  exit_stop: "raw_exit_stop",
  end_time: "raw_exit_time",
};
export const STORAGE_KEY = "arc_transit_portal_demo_v1";
const STORAGE_VERSION = 1;
const UNREADABLE_PREFIX = `${STORAGE_KEY}_unreadable_`;

export function makeRawTapKey(rawEntryStop, rawEntryTime, rawExitStop, rawExitTime) {
  const entryNorm = normalizeStopName(rawEntryStop);
  const exitNorm = rawExitStop ? normalizeStopName(rawExitStop) : "";
  return `${entryNorm}|${rawEntryTime}|${exitNorm}|${rawExitTime || ""}`;
}

export function formatDurationHms(seconds) {
  if (seconds === null || seconds === undefined) return "Unknown";
  const sign = seconds < 0 ? "-" : "";
  const abs = Math.abs(Math.trunc(seconds));
  const h = Math.floor(abs / 3600);
  const m = Math.floor((abs % 3600) / 60);
  const s = abs % 60;
  return `${sign}${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function formatDurationShort(seconds) {
  if (seconds === null || seconds === undefined) return "Unknown";
  const mins = Math.round(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const h = Math.floor(mins / 60);
  const m = Math.abs(mins % 60);
  return `${h}h ${String(m).padStart(2, "0")}m`;
}

export function formatRideLine(ride) {
  const start = (ride.start_time || "").slice(0, 16).replace("T", " ");
  const end = ride.end_time ? ride.end_time.slice(11, 16) : "Unknown";
  const dur =
    ride.duration_seconds !== null && ride.duration_seconds !== undefined
      ? formatDurationHms(ride.duration_seconds)
      : "Unknown";
  const route = ride.route || "Unknown Route";
  const direction = ride.direction || "Unknown Dir";
  const exitStop = ride.exit_stop || "Unknown";
  const tag = ride.status !== "confirmed" ? ` [${ride.status}]` : "";
  return `${route} ${direction}: ${ride.entry_stop} (${start}) -> ${exitStop} (${end}) [${dur}]${tag}`;
}

/**
 * Detects myarc.ca's ±1 hour timezone export bug before writing shifted duplicates.
 * Returns +60 or -60 (minutes) if a saved ride comes back exactly an hour off and none comes back at
 * its own time. Exports cover whole days, so when you really make the same trip again an hour later,
 * the first one is in the export too.
 */
export function detectTimeShift(paired, existingRides) {
  if (!paired.length || !existingRides.length) return null;

  let exactHits = 0;
  let shiftPlus60 = 0;
  let shiftMinus60 = 0;

  const existingIndex = [];
  for (const r of existingRides) {
    if (r.status === "deleted") continue;
    const sdt = parseIsoLocal(r.raw_entry_time);
    if (!sdt) continue;
    existingIndex.push({
      en: normalizeStopName(r.raw_entry_stop),
      ex: normalizeStopName(r.raw_exit_stop || ""),
      epochSec: sdt.epochSec,
    });
  }

  for (const p of paired) {
    const en = normalizeStopName(p.entry.location);
    const ex = p.exit ? normalizeStopName(p.exit.location) : "";
    const tSec = p.entry.epochSec;
    for (const e of existingIndex) {
      // Without an exit you were still riding, so compare only where you got on.
      if (en === e.en && (ex === e.ex || !ex || !e.ex)) {
        const deltaMin = Math.round((tSec - e.epochSec) / 60);
        if (deltaMin === 0) exactHits++;
        else if (deltaMin === 60) shiftPlus60++;
        else if (deltaMin === -60) shiftMinus60++;
      }
    }
  }

  if (exactHits || !(shiftPlus60 || shiftMinus60)) return null;
  return shiftPlus60 >= shiftMinus60 ? 60 : -60;
}

export function classifyPairedTap(
  pairedTap,
  patterns,
  analyzer,
  { autoPickFirst = false, source = "csv_upload" } = {}
) {
  const entryIso = pairedTap.entry.iso;
  const exitStop = pairedTap.exit ? pairedTap.exit.location : null;
  const exitIso = pairedTap.exit ? pairedTap.exit.iso : null;
  const rawTapKey = makeRawTapKey(pairedTap.entry.location, entryIso, exitStop, exitIso);

  const ride = matched(
    {
      raw_entry_stop: pairedTap.entry.location,
      raw_entry_time: entryIso,
      raw_exit_stop: exitStop,
      raw_exit_time: exitIso,
      raw_tap_key: rawTapKey,
      service_type: pairedTap.entry.serviceType,
      entry_stop: pairedTap.entry.location,
      exit_stop: exitStop,
      start_time: entryIso,
      end_time: exitIso,
      duration_seconds: secondsBetween(entryIso, exitIso),
      is_guessed: false,
      review_reason: pairedTap.isMissingFare ? "missing_tap_fare" : null,
      note: "",
      is_manually_edited: false,
      source,
    },
    patterns
  );
  if (ride.status === "incomplete") {
    ride.suggested_exit = analyzer.suggestExit(ride.entry_stop, entryIso);
  } else if (ride.status === "needs_disambiguation") {
    const choices = ride.candidate_routes.map((c) => [c.route, c.direction]);
    ride.candidate_routes = analyzer.rankCandidates(ride.entry_stop, exitStop, entryIso, choices);
    if (autoPickFirst) {
      const [{ route, direction }] = ride.candidate_routes;
      Object.assign(ride, { route, direction, status: "confirmed" });
      Object.assign(ride, { review_reason: null, candidate_routes: [] });
    }
  }
  return ride;
}

/* --- Rules for changing a stored ride. Same rules as app/ride_rules.py; see conformance/. --- */

/** Null if the ride has no end, or a time that an older version should not have saved. */
function secondsBetween(startIso, endIso) {
  const [start, end] = [parseIsoLocal(startIso), parseIsoLocal(endIso)];
  return start && end ? end.epochSec - start.epochSec : null;
}

/** The status a ride has when nobody has just confirmed or deleted it. */
function statusFromData(ride) {
  if (ride.review_reason === "multiple_routes") return "needs_disambiguation";
  const noExitTap = ["missing_exit_tap", "missing_tap_fare"].includes(ride.review_reason);
  if (!ride.exit_stop && (noExitTap || !ride.route)) return "incomplete";
  return ride.route ? "confirmed" : "needs_review";
}

const LOCAL_TIME = /^\d{4}-\d\d-\d\d[T ]([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$/;

/** Rides are in Edmonton time without an offset. One time with an offset breaks comparisons. */
function localTime(field, text) {
  const parsed = LOCAL_TIME.test(text) ? parseIsoLocal(text) : null;
  if (!parsed) throw new Error(`The ${field.replace("_", " ")} must look like 2030-01-15T08:45.`);
  return parsed.iso;
}

/** Every [route, direction] that runs from where the ride began to where it ended. */
function routesFor(ride, patterns) {
  const isLrt = ride.service_type ? ride.service_type === "ETS LRT" : null;
  return findMatchingRoutes(ride.entry_stop, ride.exit_stop, patterns, { isLrt });
}

/**
 * The ride with its route if exactly one fits its stops, or else with the question to ask.
 * `checkTimes: false` is for a person who says that the times are right.
 */
function matched(ride, patterns, { checkTimes = true } = {}) {
  const result = (status, review_reason, found = {}) => ({
    ...ride,
    route: null,
    direction: null,
    candidate_routes: [],
    suggested_exit: null,
    status,
    review_reason,
    ...found,
  });

  if (!ride.exit_stop) {
    const isFare = ride.review_reason === "missing_tap_fare";
    return result("incomplete", isFare ? "missing_tap_fare" : "missing_exit_tap");
  }
  if (isSuspiciousStop(ride.entry_stop) || isSuspiciousStop(ride.exit_stop)) {
    return result("needs_review", "suspicious_stop");
  }
  if (normalizeStopName(ride.entry_stop) === normalizeStopName(ride.exit_stop)) {
    return result("needs_review", "same_entry_exit");
  }
  const seconds = ride.duration_seconds;
  if (checkTimes && seconds !== null && (seconds < 0 || seconds > MAX_NORMAL_RIDE_SECONDS)) {
    return result("needs_review", "unusual_duration");
  }

  const routes = routesFor(ride, patterns);
  if (routes.length === 1) {
    return result("confirmed", null, { route: routes[0][0], direction: routes[0][1] });
  }
  if (routes.length === 0) return result("needs_review", "no_matching_route");
  const candidate_routes = routes.map(([route, direction]) => ({ route, direction }));
  return result("needs_disambiguation", "multiple_routes", { candidate_routes });
}

/**
 * The ride with a person's changes. Fields left out stay as they are; null or "" clears one.
 * Giving a route confirms the ride unless another status is asked for. Confirming it without a
 * route looks the route up from its stops, and keeps asking if that does not settle it. Asking for
 * a waiting status asks about the ride again, as if it were new. Throws an Error written for the
 * user. While the timetable (`patterns`) is missing, no route is looked up.
 */
function edited(ride, changes, patterns = null) {
  const result = { ...ride, is_manually_edited: true };
  const asked = changes.status ?? (changes.route ? "confirmed" : null);
  if (asked) result.status = asked;
  for (const [field, value] of Object.entries(changes)) {
    if (field === "status" || field === "is_guessed") {
      result[field] = value;
      continue;
    }
    const text = String(value ?? "").trim();
    result[field] = field === "note" ? text : text || null;
  }

  if (!result.entry_stop || !result.start_time) {
    throw new Error("A ride needs an entry stop and a start time.");
  }
  for (const field of ["start_time", "end_time"]) {
    if (result[field]) result[field] = localTime(field, result[field]);
  }
  result.duration_seconds = secondsBetween(result.start_time, result.end_time);
  if (result.duration_seconds < 0) throw new Error("The end time is before the start time.");

  const trip = ["route", "direction", "exit_stop", "end_time"];
  if (!("is_guessed" in changes) && trip.some((field) => result[field] !== ride[field])) {
    result.is_guessed = false; // no longer the suggestion, but what a person says
  }

  const canLookUp = patterns?.length > 0;
  if (WAITING.includes(asked) && canLookUp) {
    const again = matched(result, patterns);
    const asRecorded = Object.entries(RECORDED).every(([field, raw]) => again[field] === again[raw]);
    return { ...again, is_manually_edited: Boolean(again.note) || !asRecorded };
  }
  if (result.status === "confirmed" && result.route) {
    return { ...result, review_reason: null, candidate_routes: [], suggested_exit: null };
  }
  if (asked === "confirmed" && canLookUp) return matched(result, patterns, { checkTimes: false });
  if (result.status === "confirmed") result.status = statusFromData(result);
  return result;
}

/**
 * For two readings of one boarding: does the new one improve on the stored one?
 * A reading with an exit beats one without. Of two exits the earlier is right: the later one was
 * paired while a tap in between had not reached Arc yet.
 */
function knowsMore(fresh, stored) {
  if (!fresh.raw_exit_time) return false;
  return !stored.raw_exit_time || fresh.raw_exit_time < stored.raw_exit_time;
}

/**
 * The stored ride after its exit tap became known. `fresh` is the same boarding, freshly matched.
 * The tap fills blanks and replaces guesses. What a person entered stays, and so does a deletion.
 */
function withExitTap(stored, fresh) {
  const ride = {
    ...stored,
    raw_exit_stop: fresh.raw_exit_stop,
    raw_exit_time: fresh.raw_exit_time,
    raw_tap_key: fresh.raw_tap_key,
    is_guessed: false,
    suggested_exit: null,
  };
  for (const [field, rawField] of [
    ["exit_stop", "raw_exit_stop"],
    ["end_time", "raw_exit_time"],
  ]) {
    if (stored.is_guessed || !stored[field] || stored[field] === stored[rawField]) {
      ride[field] = fresh[field];
    }
  }
  ride.duration_seconds = secondsBetween(ride.start_time, ride.end_time);

  const possible = fresh.candidate_routes.some(
    (c) => c.route === stored.route && c.direction === stored.direction
  );
  if (stored.route && stored.is_manually_edited && (possible || !stored.is_guessed)) {
    Object.assign(ride, { status: "confirmed", review_reason: null, candidate_routes: [] });
  } else {
    for (const field of ["route", "direction", "status", "review_reason", "candidate_routes"]) {
      ride[field] = fresh[field];
    }
  }

  if (stored.status === "deleted") ride.status = "deleted";
  return ride;
}

export function createLedger(initialRides = [], isSampleDataset = false) {
  const rides = Array.isArray(initialRides) ? initialRides : [];
  const nextId = rides.reduce((mx, r) => Math.max(mx, Number(r.id) || 0), 0) + 1;
  return {
    rides,
    nextId,
    isSampleDataset: Boolean(isSampleDataset),
    revision: 0, // number of the last save this ledger is based on; see saveLedgerToStorage
    saveError: null, // why the last save failed; see saveLedgerToStorage
    setAside: false, // true when unreadable saved data was moved out of the way on load
  };
}

/**
 * Re-computes HistoricalAnalyzer across all confirmed non-guessed rides so queue items
 * always show up-to-date route rankings and 1-click missing tap-off suggestions.
 */
export function refreshQueueAnalysis(ledger, patterns) {
  const analyzer = new HistoricalAnalyzer(ledger.rides);
  for (const r of ledger.rides) {
    if (r.status === "incomplete") {
      if (r.suggested_exit?.source !== "transfer_inference") {
        r.suggested_exit = analyzer.suggestExit(r.entry_stop, r.start_time);
      }
    } else if (r.status === "needs_disambiguation" && r.entry_stop && r.exit_stop) {
      // Re-rank the choices saved when this ride was matched instead of re-matching against
      // today's timetable (which may have dropped or changed older routes).
      const storedCands = Array.isArray(r.candidate_routes)
        ? r.candidate_routes.map((c) => [c.route, c.direction])
        : [];
      const rawCands =
        storedCands.length > 1
          ? storedCands
          : patterns?.length
            ? findMatchingRoutes(r.entry_stop, r.exit_stop, patterns, {
                isLrt: r.service_type ? r.service_type === "ETS LRT" : null,
              })
            : [];
      if (rawCands.length > 1) {
        r.candidate_routes = analyzer.rankCandidates(
          r.entry_stop,
          r.exit_stop,
          r.start_time,
          rawCands
        );
      }
    }
  }
  return analyzer;
}

/**
 * Parses and merges one or more Arc CSV files into the client-side ledger.
 * Preserves manual edits & soft-deletes across overlapping uploads, upgrades in-progress rides
 * in-place when exit taps arrive, and guards against myarc.ca's ±1h timestamp shift bug.
 * All or nothing: if any file is blocked or unreadable, the ledger is left exactly as it was.
 */
export function ingestCsvFiles(ledger, files, patterns, options = {}) {
  const draft = { ...ledger, rides: ledger.rides.map((ride) => ({ ...ride })) };
  const result = ingestIntoDraft(draft, files, patterns, options);
  if (result.status === "ok") {
    Object.assign(ledger, draft);
  }
  return result;
}

function ingestIntoDraft(
  ledger,
  files,
  patterns,
  {
    autoPickFirst = false,
    allowTimeShift = false,
    inferMissingTaps = false,
    source = "csv_upload",
    isSample = false,
  } = {}
) {
  if (!Array.isArray(files) || files.length === 0) {
    return {
      status: "ok",
      addedCount: 0,
      upgradedCount: 0,
      skippedCount: 0,
      inferredCount: 0,
      disambiguateCount: 0,
      reviewCount: 0,
      warnings: [],
      summaryText: "No files provided.",
    };
  }

  // Parse all files first, then sort multiple files chronologically by earliest tap
  const parsedFiles = files.map((f) => {
    const taps = parseArcCsvText(f.text);
    const { paired, warnings } = pairTaps(taps);
    const earliestSec = paired.length > 0 ? paired[0].entry.epochSec : Number.MAX_SAFE_INTEGER;
    return { name: f.name || "uploaded_arc.csv", taps, paired, warnings, earliestSec };
  });
  parsedFiles.sort((a, b) => a.earliestSec - b.earliestSec);

  let totalAdded = 0;
  let totalUpgraded = 0;
  let totalSkipped = 0;
  let totalInferred = 0;
  const allWarnings = [];
  const logBlocks = [];

  for (const pf of parsedFiles) {
    allWarnings.push(...pf.warnings);
    if (pf.paired.length === 0) {
      logBlocks.push(`Source: ${pf.name}\nNo transit rides found in this export.`);
      continue;
    }

    // Check ±1h shift bug against existing rides in overlapping window
    const minSec = Math.min(...pf.paired.map((p) => p.entry.epochSec)) - 86400;
    const maxSec = Math.max(...pf.paired.map((p) => p.entry.epochSec)) + 86400;
    const windowRides = ledger.rides.filter((r) => {
      const dt = parseIsoLocal(r.raw_entry_time);
      return dt && dt.epochSec >= minSec && dt.epochSec <= maxSec;
    });
    const shiftMinutes = detectTimeShift(pf.paired, windowRides);
    if (shiftMinutes !== null && !allowTimeShift) {
      const sign = shiftMinutes > 0 ? "+" : "";
      const msg =
        `Blocked import (${pf.name}): timestamps appear shifted by ${sign}${shiftMinutes} minutes ` +
        `compared to your saved rides (known myarc.ca timezone export bug). ` +
        `Nothing was imported, to prevent duplicates. Check "Allow ±1h timestamp shift" to override.`;
      return {
        status: "warning",
        shiftMinutes,
        addedCount: 0,
        upgradedCount: 0,
        skippedCount: 0,
        inferredCount: 0,
        disambiguateCount: countByStatus(ledger.rides, ["needs_disambiguation"]),
        reviewCount: countByStatus(ledger.rides, ["needs_review", "incomplete"]),
        warnings: allWarnings,
        summaryText: msg,
        errorMessage: msg,
      };
    }

    const analyzer = new HistoricalAnalyzer(ledger.rides);
    let fileAdded = 0;
    let fileUpgraded = 0;
    let fileSkipped = 0;
    const fileLines = [`Source: ${pf.name}`];
    for (const w of pf.warnings) fileLines.push(`Note: ${w}`);

    const newlyInsertedIncomplete = [];

    const incoming = pf.paired.map((p) =>
      classifyPairedTap(p, patterns, analyzer, { autoPickFirst, source })
    );
    const incomingKeys = new Set(incoming.map((ride) => ride.raw_tap_key));

    for (const [i, ride] of incoming.entries()) {
      if (ledger.rides.some((r) => r.raw_tap_key === ride.raw_tap_key)) {
        fileSkipped++;
        continue;
      }

      // A stored ride that this file lists itself is another boarding: tapping on, off and on
      // again within a minute makes two.
      const stored = ledger.rides
        .filter(
          (r) =>
            r.raw_entry_time === ride.raw_entry_time &&
            normalizeStopName(r.raw_entry_stop) === normalizeStopName(ride.raw_entry_stop) &&
            !incomingKeys.has(r.raw_tap_key)
        )
        .sort((a, b) => Boolean(a.raw_exit_time) - Boolean(b.raw_exit_time))[0];

      if (!stored) {
        ride.id = ledger.nextId++;
        ledger.rides.push(ride);
        fileAdded++;
        fileLines.push(`  [new]      ${formatRideLine(ride)}`);
        if (ride.status === "incomplete") {
          const nextEntry = i + 1 < pf.paired.length ? pf.paired[i + 1].entry : null;
          newlyInsertedIncomplete.push({ ride, pairedTap: pf.paired[i], nextEntry });
        }
        continue;
      }

      const before = formatRideLine(stored);
      if (knowsMore(ride, stored)) Object.assign(stored, withExitTap(stored, ride));
      if (stored.status === "deleted" || formatRideLine(stored) === before) {
        fileSkipped++;
      } else {
        fileUpgraded++;
        fileLines.push(`  [upgraded] ${formatRideLine(stored)}`);
      }
    }

    // Optional single-tapper inference for missing-exit rides using RoutePatterns + transfer/next taps.
    // Guesses stay in the review queue with 1-click acceptance instead of being confirmed automatically.
    if (inferMissingTaps && newlyInsertedIncomplete.length > 0) {
      const updatedAnalyzer = new HistoricalAnalyzer(ledger.rides);
      for (const item of newlyInsertedIncomplete) {
        const inf = inferMissingTapFromPatterns(
          item.pairedTap.entry,
          item.pairedTap.missingTap,
          item.nextEntry,
          patterns,
          updatedAnalyzer.stopRouteCounts
        );
        if (!inf) continue;
        const durationSeconds = inf.endTimeIso
          ? Math.max(0, inf.endEpochSec - item.pairedTap.entry.epochSec)
          : null;
        if (inf.candidateRoutes.length > 1) {
          item.ride.is_guessed = true;
          item.ride.suggested_exit = null;
          if (inf.exitStop) item.ride.exit_stop = inf.exitStop;
          if (inf.endTimeIso) {
            item.ride.end_time = inf.endTimeIso;
            item.ride.duration_seconds = durationSeconds;
          }
          item.ride.status = "needs_disambiguation";
          item.ride.review_reason = "multiple_routes";
          item.ride.candidate_routes = inf.candidateRoutes.map(([rt, dr]) => ({
            route: rt,
            direction: dr,
            score: 0,
            history_count: 0,
            reason: "Transfer corridor match",
          }));
        } else {
          item.ride.suggested_exit = {
            route: inf.route,
            direction: inf.direction,
            exit_stop: inf.exitStop,
            end_time: inf.endTimeIso,
            duration_seconds: durationSeconds ?? 0,
            source: "transfer_inference",
            method: inf.method,
          };
        }
        totalInferred++;
      }
    }

    totalAdded += fileAdded;
    totalUpgraded += fileUpgraded;
    totalSkipped += fileSkipped;
    fileLines.splice(
      1,
      0,
      `Summary: ${fileAdded} new, ${fileUpgraded} upgraded, ${fileSkipped} already recorded`
    );
    logBlocks.push(fileLines.join("\n"));
  }

  if (!isSample && (totalAdded > 0 || totalUpgraded > 0)) {
    ledger.isSampleDataset = false;
  } else if (isSample) {
    ledger.isSampleDataset = true;
  }

  // Re-run HistoricalAnalyzer across all confirmed rides (including newly added ones!)
  refreshQueueAnalysis(ledger, patterns);

  const disambiguateCount = countByStatus(ledger.rides, ["needs_disambiguation"]);
  const reviewCount = countByStatus(ledger.rides, ["needs_review", "incomplete"]);

  return {
    status: "ok",
    addedCount: totalAdded,
    upgradedCount: totalUpgraded,
    skippedCount: totalSkipped,
    inferredCount: totalInferred,
    disambiguateCount,
    reviewCount,
    warnings: allWarnings,
    summaryText: logBlocks.join("\n\n"),
  };
}

function countByStatus(rides, statuses) {
  const set = new Set(statuses);
  return rides.reduce((acc, r) => acc + (set.has(r.status) ? 1 : 0), 0);
}

export function disambiguateRide(ledger, rideId, route, direction, patterns = null) {
  return updateRide(ledger, rideId, { route, direction, status: "confirmed" }, patterns);
}

export function applyExitSuggestion(ledger, rideId, patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride?.suggested_exit) return null;
  const { route, direction, exit_stop, duration_seconds } = ride.suggested_exit;
  const end_time = addSecondsToIsoLocal(ride.start_time, duration_seconds); // start may be corrected
  const changes = { route, direction, exit_stop, end_time, is_guessed: true, status: "confirmed" };
  return updateRide(ledger, rideId, changes, patterns);
}

/** Applies what a person changed; see edited(). Throws if the changes make no sense. */
export function updateRide(ledger, rideId, changes, patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;
  Object.assign(ride, edited(ride, changes, patterns));
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

/** Hides a ride but keeps everything else about it, so that restoring brings it all back. */
export function softDeleteRide(ledger, rideId, note = "", patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;
  ride.status = "deleted";
  if (note) ride.note = note;
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

export function restoreRide(ledger, rideId, patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;
  ride.status = statusFromData(ride);
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

export function listQueueRides(ledger) {
  const order = { needs_disambiguation: 1, needs_review: 2, incomplete: 3 };
  return ledger.rides
    .filter((r) => r.status in order)
    .sort((a, b) => {
      if (order[a.status] !== order[b.status]) return order[a.status] - order[b.status];
      return (b.start_time || "").localeCompare(a.start_time || "");
    });
}

export function listMonths(ledger) {
  const byMonth = new Map();
  for (const r of ledger.rides) {
    if (r.status === "deleted") continue;
    const m = (r.start_time || "").slice(0, 7);
    if (!/^\d{4}-\d{2}$/.test(m)) continue;
    if (!byMonth.has(m)) {
      byMonth.set(m, { month: m, total_rides: 0, confirmed_rides: 0, pending_rides: 0 });
    }
    const bucket = byMonth.get(m);
    bucket.total_rides++;
    if (r.status === "confirmed") bucket.confirmed_rides++;
    else bucket.pending_rides++;
  }
  return Array.from(byMonth.values()).sort((a, b) => b.month.localeCompare(a.month));
}

export function listRidesForMonth(ledger, month, { includeDeleted = false } = {}) {
  return ledger.rides
    .filter((r) => {
      if (!includeDeleted && r.status === "deleted") return false;
      if (month && (r.start_time || "").slice(0, 7) !== month) return false;
      return true;
    })
    .sort((a, b) => {
      const cmp = (a.start_time || "").localeCompare(b.start_time || "");
      return cmp !== 0 ? cmp : (a.id || 0) - (b.id || 0);
    });
}

export function ridesToCsvString(rides) {
  const header = [
    "Route",
    "Direction",
    "Entry Stop",
    "Exit Stop",
    "Start Time",
    "End Time",
    "Duration",
    "Is Guessed",
    "Status",
    "Note",
  ];
  const esc = (v) => {
    const s = String(v ?? "");
    return /[",\n\r]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s;
  };
  const lines = [header.join(",")];
  for (const r of rides) {
    const row = [
      r.route || "Unknown Route",
      r.direction || "Unknown Dir",
      r.entry_stop || "",
      r.exit_stop || "Unknown",
      r.start_time || "",
      r.end_time || "Unknown",
      formatDurationHms(r.duration_seconds),
      r.is_guessed ? "True" : "False",
      r.status || "confirmed",
      r.note || "",
    ];
    lines.push(row.map(esc).join(","));
  }
  return lines.join("\n") + "\n";
}

/** localStorage, or null where the browser blocks it (reading the property can itself throw). */
function browserStorage() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

const VALID_RIDE_STATUSES = new Set([
  "confirmed",
  "needs_disambiguation",
  "needs_review",
  "incomplete",
  "deleted",
]);

function isValidSavedTime(value) {
  return typeof value === "string" && LOCAL_TIME.test(value) && parseIsoLocal(value) !== null;
}

function isValidSavedRide(ride) {
  if (ride === null || typeof ride !== "object" || Array.isArray(ride)) return false;
  if (!Number.isSafeInteger(ride.id) || ride.id <= 0) return false;
  if (!isValidSavedTime(ride.start_time)) return false;
  if (ride.end_time !== undefined && ride.end_time !== null && ride.end_time !== "") {
    if (!isValidSavedTime(ride.end_time)) return false;
  }
  if (typeof ride.status !== "string" || !VALID_RIDE_STATUSES.has(ride.status)) return false;
  if (
    ride.review_reason !== undefined &&
    ride.review_reason !== null &&
    typeof ride.review_reason !== "string"
  ) {
    return false;
  }
  if (
    ride.candidate_routes !== undefined &&
    (!Array.isArray(ride.candidate_routes) ||
      !ride.candidate_routes.every((c) => c !== null && typeof c === "object" && !Array.isArray(c)))
  ) {
    return false;
  }
  if (
    ride.suggested_exit !== undefined &&
    ride.suggested_exit !== null &&
    (typeof ride.suggested_exit !== "object" || Array.isArray(ride.suggested_exit))
  ) {
    return false;
  }
  return true;
}

/** Reads a save made by this version of the page. Returns null for anything else. */
function parseSaved(raw) {
  try {
    const parsed = JSON.parse(raw);
    const saved = Array.isArray(parsed) ? { rides: parsed } : parsed;
    if (
      saved === null ||
      typeof saved !== "object" ||
      (saved.version ?? STORAGE_VERSION) !== STORAGE_VERSION ||
      !Array.isArray(saved.rides)
    ) {
      return null;
    }
    const seenIds = new Set();
    for (const ride of saved.rides) {
      if (!isValidSavedRide(ride) || seenIds.has(ride.id)) return null;
      seenIds.add(ride.id);
    }
    return { ...saved, revision: Number(saved.revision) || 0 };
  } catch {
    return null;
  }
}

/** Serializes every ride (including edits and soft-deletes) as a JSON backup file. */
export function exportBackup(ledger) {
  return JSON.stringify(
    {
      version: STORAGE_VERSION,
      exported_at: new Date().toISOString(),
      isSampleDataset: Boolean(ledger.isSampleDataset),
      rides: ledger.rides,
    },
    null,
    2
  );
}

/** Restores a ledger from a JSON backup string. Throws if the file is not a valid backup. */
export function restoreBackup(raw) {
  const saved = typeof raw === "string" ? parseSaved(raw) : null;
  if (!saved) {
    throw new Error("This file is not a valid Arc Transit Portal backup.");
  }
  return createLedger(structuredClone(saved.rides), Boolean(saved.isSampleDataset));
}

/**
 * Saves the ledger. Returns false when nothing was written, with the reason in ledger.saveError:
 *   "conflict"   - another tab saved or cleared the rides since this ledger was loaded
 *   "storage"    - the browser refused: storage is full or blocked
 *   "unreadable" - the existing save could not be read or set aside, so it must not be replaced
 */
export function saveLedgerToStorage(ledger, storage = browserStorage()) {
  if (ledger.saveError === "unreadable") return false;
  try {
    const raw = storage.getItem(STORAGE_KEY);
    const savedRevision = raw ? parseSaved(raw)?.revision : 0;
    if (savedRevision !== ledger.revision) {
      ledger.saveError = "conflict";
      return false;
    }
    storage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        version: STORAGE_VERSION,
        revision: ledger.revision + 1,
        isSampleDataset: Boolean(ledger.isSampleDataset),
        rides: ledger.rides,
      })
    );
    ledger.revision += 1;
    ledger.saveError = null;
    return true;
  } catch {
    ledger.saveError = "storage";
    return false;
  }
}

/** Loads the saved ledger. A save that cannot be read is moved aside, never overwritten. */
export function loadLedgerFromStorage(storage = browserStorage()) {
  let raw;
  try {
    raw = storage.getItem(STORAGE_KEY);
  } catch {
    return { ...createLedger(), saveError: "storage" };
  }
  if (!raw) return createLedger();

  const saved = parseSaved(raw);
  if (saved) {
    return { ...createLedger(saved.rides, saved.isSampleDataset), revision: saved.revision };
  }
  try {
    storage.setItem(`${UNREADABLE_PREFIX}${Date.now()}`, raw);
    storage.removeItem(STORAGE_KEY);
    return { ...createLedger(), setAside: true };
  } catch {
    return { ...createLedger(), saveError: "unreadable" };
  }
}

/** Erases every ride from memory and from the browser. Returns false if the browser refused. */
export function clearLedgerStorage(ledger, storage = browserStorage()) {
  Object.assign(ledger, createLedger());
  try {
    storage.removeItem(STORAGE_KEY);
    for (const key of Object.keys(storage)) {
      if (key.startsWith(UNREADABLE_PREFIX)) storage.removeItem(key);
    }
    return true;
  } catch {
    ledger.saveError = "storage";
    return false;
  }
}
