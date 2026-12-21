/**
 * Client-side ride ledger, multi-CSV sync/merge engine, and localStorage persistence.
 * Ports app/db.py + app/sync_service.py to run 100% in the browser without a backend.
 */

import { HistoricalAnalyzer } from "./analyzer.js";
import { pairTaps, parseArcCsvText, parseIsoLocal } from "./arc_csv.js";
import {
  findMatchingRoutes,
  inferMissingTapFromPatterns,
  isSuspiciousStop,
  normalizeStopName,
} from "./transit.js";

export const MAX_NORMAL_RIDE_SECONDS = 3 * 3600;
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
 * Returns +60 or -60 (minutes) if >= 2 incoming rides match existing rides shifted by ±60m and 0 exact matches.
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
      if (en === e.en && ex === e.ex) {
        const deltaMin = Math.round((tSec - e.epochSec) / 60);
        if (deltaMin === 0) exactHits++;
        else if (deltaMin === 60) shiftPlus60++;
        else if (deltaMin === -60) shiftMinus60++;
      }
    }
  }

  if (exactHits === 0 && shiftPlus60 >= 2) return 60;
  if (exactHits === 0 && shiftMinus60 >= 2) return -60;
  return null;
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

  const base = {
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
    duration_seconds: null,
    is_guessed: false,
    route: null,
    direction: null,
    status: "incomplete",
    candidate_routes: [],
    suggested_exit: null,
    review_reason: null,
    note: "",
    is_manually_edited: false,
    source,
  };

  // Case A: Missing exit tap (or Arc "Pass Missing Tap Fare")
  if (!pairedTap.exit) {
    base.status = "incomplete";
    base.review_reason = pairedTap.isMissingFare ? "missing_tap_fare" : "missing_exit_tap";
    base.suggested_exit = analyzer.suggestExit(pairedTap.entry.location, entryIso);
    return base;
  }

  const durationSec = pairedTap.exit.epochSec - pairedTap.entry.epochSec;
  base.duration_seconds = durationSec;

  // Case B: Broken Arc terminal GPS / impossible ride checks
  if (isSuspiciousStop(pairedTap.entry.location) || isSuspiciousStop(pairedTap.exit.location)) {
    base.status = "needs_review";
    base.review_reason = "suspicious_stop";
    return base;
  }

  if (normalizeStopName(pairedTap.entry.location) === normalizeStopName(pairedTap.exit.location)) {
    base.status = "needs_review";
    base.review_reason = "same_entry_exit";
    return base;
  }

  if (durationSec < 0 || durationSec > MAX_NORMAL_RIDE_SECONDS) {
    base.status = "needs_review";
    base.review_reason = "unusual_duration";
    return base;
  }

  // Case C: Match against GTFS bus patterns + LRT lines
  const candidates = findMatchingRoutes(
    pairedTap.entry.location,
    pairedTap.exit.location,
    patterns,
    { isLrt: pairedTap.entry.serviceType ? pairedTap.entry.isLrt : null }
  );

  if (candidates.length === 1) {
    base.route = candidates[0][0];
    base.direction = candidates[0][1];
    base.status = "confirmed";
    return base;
  }

  if (candidates.length > 1) {
    const ranked = analyzer.rankCandidates(
      pairedTap.entry.location,
      pairedTap.exit.location,
      entryIso,
      candidates
    );
    if (autoPickFirst) {
      base.route = ranked[0].route;
      base.direction = ranked[0].direction;
      base.status = "confirmed";
      return base;
    }
    base.status = "needs_disambiguation";
    base.candidate_routes = ranked;
    base.review_reason = "multiple_routes";
    return base;
  }

  // Case D: Zero matching routes
  base.status = "needs_review";
  base.review_reason = "no_matching_route";
  return base;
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
    if (r.is_manually_edited) continue;
    if (r.status === "incomplete") {
      r.suggested_exit = analyzer.suggestExit(r.entry_stop, r.start_time);
    } else if (r.status === "needs_disambiguation" && r.entry_stop && r.exit_stop && patterns?.length) {
      const isLrt = r.service_type ? r.service_type === "ETS LRT" : null;
      const rawCands = findMatchingRoutes(r.entry_stop, r.exit_stop, patterns, { isLrt });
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

    for (let i = 0; i < pf.paired.length; i++) {
      const p = pf.paired[i];
      const entryIso = p.entry.iso;
      const exitStop = p.exit ? p.exit.location : null;
      const exitIso = p.exit ? p.exit.iso : null;
      const rawKey = makeRawTapKey(p.entry.location, entryIso, exitStop, exitIso);

      // 1. Exact raw tap key match (confirmed, pending, edited, or soft-deleted)
      const exactExisting = ledger.rides.find((r) => r.raw_tap_key === rawKey);
      if (exactExisting) {
        fileSkipped++;
        continue;
      }

      // 2. Same start + end span on a manually edited ride (protects rides with edited stop names)
      if (exitIso !== null) {
        const sameSpanEdited = ledger.rides.find(
          (r) => r.is_manually_edited && r.start_time === entryIso && r.end_time === exitIso
        );
        if (sameSpanEdited) {
          fileSkipped++;
          continue;
        }
      }

      // 3. Check if an unedited incomplete ride can be upgraded in-place now that exit arrived
      let incompleteMatch = null;
      if (exitIso !== null) {
        const entryNorm = normalizeStopName(p.entry.location);
        incompleteMatch =
          ledger.rides.find(
            (r) =>
              r.raw_entry_time === entryIso &&
              !r.raw_exit_time &&
              r.status === "incomplete" &&
              !r.is_manually_edited &&
              normalizeStopName(r.raw_entry_stop) === entryNorm
          ) || null;
      }

      const classified = classifyPairedTap(p, patterns, analyzer, {
        autoPickFirst,
        source,
      });

      if (incompleteMatch) {
        Object.assign(incompleteMatch, classified, {
          id: incompleteMatch.id,
          note: incompleteMatch.note || "",
        });
        fileUpgraded++;
        fileLines.push(`  [upgraded] ${formatRideLine(incompleteMatch)}`);
      } else {
        classified.id = ledger.nextId++;
        ledger.rides.push(classified);
        fileAdded++;
        fileLines.push(`  [new]      ${formatRideLine(classified)}`);
        if (!p.exit && classified.status === "incomplete") {
          const nextEntry = i + 1 < pf.paired.length ? pf.paired[i + 1].entry : null;
          newlyInsertedIncomplete.push({ ride: classified, pairedTap: p, nextEntry });
        }
      }
    }

    // Optional single-tapper inference for missing-exit rides using RoutePatterns + transfer/next taps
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
        item.ride.is_guessed = true;
        item.ride.suggested_exit = null;
        if (inf.exitStop) item.ride.exit_stop = inf.exitStop;
        if (inf.endTimeIso) {
          item.ride.end_time = inf.endTimeIso;
          item.ride.duration_seconds = Math.max(0, inf.endEpochSec - item.pairedTap.entry.epochSec);
        }
        if (inf.candidateRoutes.length > 1 && !autoPickFirst) {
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
          item.ride.route = inf.route;
          item.ride.direction = inf.direction;
          item.ride.status = "confirmed";
          item.ride.review_reason = null;
          item.ride.candidate_routes = [];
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
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;
  ride.route = String(route || "").trim() || null;
  ride.direction = String(direction || "").trim() || null;
  ride.status = "confirmed";
  ride.candidate_routes = [];
  ride.review_reason = null;
  ride.is_manually_edited = true;
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

export function applyExitSuggestion(ledger, rideId, patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride || !ride.suggested_exit) return null;
  const sugg = ride.suggested_exit;
  ride.route = sugg.route;
  ride.direction = sugg.direction;
  ride.exit_stop = sugg.exit_stop;
  ride.end_time = sugg.end_time;
  ride.duration_seconds = sugg.duration_seconds;
  ride.is_guessed = true;
  ride.status = "confirmed";
  ride.candidate_routes = [];
  ride.suggested_exit = null;
  ride.review_reason = null;
  ride.is_manually_edited = true;
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

export function updateRide(ledger, rideId, patch, patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;

  if ("route" in patch) ride.route = patch.route ? String(patch.route).trim() : null;
  if ("direction" in patch) ride.direction = patch.direction ? String(patch.direction).trim() : null;
  if ("entry_stop" in patch && patch.entry_stop) ride.entry_stop = String(patch.entry_stop).trim();
  if ("exit_stop" in patch) ride.exit_stop = patch.exit_stop ? String(patch.exit_stop).trim() : null;
  if ("start_time" in patch && patch.start_time) ride.start_time = String(patch.start_time).trim();
  if ("end_time" in patch) ride.end_time = patch.end_time ? String(patch.end_time).trim() : null;
  if ("note" in patch && patch.note !== undefined) ride.note = String(patch.note);
  if ("is_guessed" in patch && patch.is_guessed !== undefined) {
    ride.is_guessed = Boolean(patch.is_guessed);
  }

  if (ride.start_time && ride.end_time) {
    const sdt = parseIsoLocal(ride.start_time);
    const edt = parseIsoLocal(ride.end_time);
    if (sdt && edt) {
      ride.duration_seconds = edt.epochSec - sdt.epochSec;
    }
  } else if (!ride.end_time) {
    ride.duration_seconds = null;
  }

  ride.status = patch.status || "confirmed";
  if (ride.status === "confirmed") {
    ride.candidate_routes = [];
    ride.suggested_exit = null;
    ride.review_reason = null;
  }
  ride.is_manually_edited = true;
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

export function softDeleteRide(ledger, rideId, note = "", patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;
  ride.status = "deleted";
  if (note) ride.note = note;
  ride.candidate_routes = [];
  ride.suggested_exit = null;
  ride.review_reason = null;
  ride.is_manually_edited = true;
  refreshQueueAnalysis(ledger, patterns);
  return ride;
}

export function restoreRide(ledger, rideId, patterns = null) {
  const ride = ledger.rides.find((r) => r.id === rideId);
  if (!ride) return null;
  ride.status = ride.route ? "confirmed" : "needs_review";
  ride.is_manually_edited = true;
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

/** Reads a save made by this version of the page. Returns null for anything else. */
function parseSaved(raw) {
  try {
    const parsed = JSON.parse(raw);
    const saved = Array.isArray(parsed) ? { rides: parsed } : parsed;
    const readable =
      (saved?.version ?? STORAGE_VERSION) === STORAGE_VERSION &&
      Array.isArray(saved?.rides) &&
      saved.rides.every((ride) => ride !== null && typeof ride === "object");
    return readable ? { ...saved, revision: Number(saved.revision) || 0 } : null;
  } catch {
    return null;
  }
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
