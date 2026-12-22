/**
 * Client-side unit, integration, and sample-data smoke tests (Node.js built-in test runner).
 * Run with: node --test demo/tests/*.test.mjs
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { HistoricalAnalyzer } from "../js/analyzer.js";
import { pairTaps, parseArcCsvText } from "../js/arc_csv.js";
import {
  DEFAULT_COLORS,
  LRT_COLORS,
  adjustColor,
  buildMonthCalendarPayloadFromRides,
  getRouteColorMap,
} from "../js/calendar.js";
import {
  applyExitSuggestion,
  createLedger,
  disambiguateRide,
  ingestCsvFiles,
  listMonths,
  listQueueRides,
  loadLedgerFromStorage,
  refreshQueueAnalysis,
  ridesToCsvString,
  saveLedgerToStorage,
  softDeleteRide,
  updateRide,
} from "../js/ledger.js";
import {
  RoutePattern,
  buildLrtPatterns,
  buildPatternsFromBundle,
  checkTimetableStatus,
  extractBay,
  findMatchingRoutes,
  isSuspiciousStop,
  normalizeStopName,
  summarizeTimetableCoverage,
} from "../js/transit.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEMO_DIR = path.resolve(__dirname, "..");

function makeSyntheticPatterns() {
  return [
    RoutePattern.create("5", "Coliseum", [
      "124 Street & 109A Avenue",
      "107 Street & Jasper Avenue",
      "University Transit Centre Bay B",
    ]),
    RoutePattern.create("7", "West Edm Mall", [
      "107 Avenue & 124 Street",
      "107 Avenue & 142 Street",
      "West Edmonton Mall Transit Centre",
    ]),
    RoutePattern.create("901", "West Edm Mall", [
      "107 Avenue & 124 Street",
      "107 Avenue & 142 Street",
      "West Edmonton Mall Transit Centre",
    ]),
    RoutePattern.create("51", "University", [
      "Loop Hub Stop",
      "Loop Mid Stop",
      "Loop Hub Stop",
      "University Transit Centre Bay D",
    ]),
    ...buildLrtPatterns(),
  ];
}

test("stop normalization, bay extraction, and suspicious stop checks match Python rules", () => {
  assert.equal(normalizeStopName("University Transit Centre Bay B"), "university transit centre");
  assert.equal(normalizeStopName("  107\u00a0Street  &  Jasper Avenue  "), "107 street & jasper avenue");
  assert.equal(normalizeStopName("Bay Enterprise Square Station"), "bay enterprise square station");

  assert.equal(extractBay("Southgate Transit Centre Bay D"), "D");
  assert.equal(extractBay("West Edmonton Mall Transit Centre bay b"), "B");
  assert.equal(extractBay("107 Street & Jasper Avenue"), "");

  assert.equal(isSuspiciousStop("RSFS Default Location"), true);
  assert.equal(isSuspiciousStop("Unknown"), true);
  assert.equal(isSuspiciousStop(""), true);
  assert.equal(isSuspiciousStop("Corona Station"), false);
});

test("strict entry-before-exit, loop route handling, and mode-aware LRT vs bus matching", () => {
  const loop = RoutePattern.create("51", "University", [
    "Loop Hub Stop",
    "Loop Mid Stop",
    "Loop Hub Stop",
    "University Transit Centre Bay D",
  ]);
  assert.equal(loop.matches("Loop Hub Stop", "Loop Hub Stop"), false);
  assert.equal(loop.matches("Loop Mid Stop", "Loop Hub Stop"), true);
  assert.equal(loop.matches("Loop Hub Stop", "University Transit Centre Bay B"), true);
  assert.equal(loop.matches("University Transit Centre Bay B", "Loop Mid Stop"), false);

  const bus = RoutePattern.create("5", "Coliseum", ["Corona Station", "University Station"], {
    isLrt: false,
  });
  const patterns = [bus, ...buildLrtPatterns()];

  const lrtMatches = findMatchingRoutes("Corona Station", "University Station", patterns, {
    isLrt: true,
  });
  assert.deepEqual(lrtMatches, [
    ["Capital Line", "Century Park"],
    ["Metro Line", "Health Sciences"],
  ]);

  const busMatches = findMatchingRoutes("Corona Station", "University Station", patterns, {
    isLrt: false,
  });
  assert.deepEqual(busMatches, [["5", "Coliseum"]]);
});

test("Arc CSV parsing handles UTF-8 BOM, quoted fields, and midnight-crossing tap pairing", () => {
  const csv =
    "\uFEFFDate,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\r\n" +
    'Jan-16-2030,12:12 AM,Usage,Pass Use On Exit,"107 Street & Jasper Avenue",ETS,ETS Local,Pass,,\r\n' +
    "Jan-15-2030,11:52 PM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\r\n";

  const taps = parseArcCsvText(csv);
  assert.equal(taps.length, 2);
  const { paired, warnings } = pairTaps(taps);
  assert.equal(warnings.length, 0);
  assert.equal(paired.length, 1);
  assert.equal(paired[0].entry.iso, "2030-01-15T23:52:00");
  assert.equal(paired[0].exit.iso, "2030-01-16T00:12:00");
  assert.equal(paired[0].exit.epochSec - paired[0].entry.epochSec, 20 * 60);
});

test("history ranking, in-place incomplete upgrade, and edit/delete protection across overlapping uploads", () => {
  const patterns = makeSyntheticPatterns();
  const ledger = createLedger();

  // Seed history showing rider prefers 901 over 7 on 107 Avenue
  for (const day of [10, 11, 12]) {
    ledger.rides.push({
      id: ledger.nextId++,
      raw_entry_stop: "107 Avenue & 124 Street",
      raw_entry_time: `2030-01-${day}T08:15:00`,
      raw_exit_stop: "107 Avenue & 142 Street",
      raw_exit_time: `2030-01-${day}T08:27:00`,
      raw_tap_key: `107 avenue & 124 street|2030-01-${day}T08:15:00|107 avenue & 142 street|2030-01-${day}T08:27:00`,
      service_type: "ETS Local",
      route: "901",
      direction: "West Edm Mall",
      entry_stop: "107 Avenue & 124 Street",
      exit_stop: "107 Avenue & 142 Street",
      start_time: `2030-01-${day}T08:15:00`,
      end_time: `2030-01-${day}T08:27:00`,
      duration_seconds: 720,
      is_guessed: false,
      status: "confirmed",
      is_manually_edited: false,
    });
  }

  const csv1 =
    "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n" +
    "Jan-15-2030,09:30 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,09:05 AM,Usage,Pass Use On Exit,RSFS Default Location,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:50 AM,Usage,Pass Use On Entry,RSFS Default Location,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:26 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:14 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n";

  const run1 = ingestCsvFiles(ledger, [{ name: "day1.csv", text: csv1 }], patterns);
  assert.equal(run1.status, "ok");
  assert.equal(run1.addedCount, 3);
  assert.equal(run1.disambiguateCount, 1);
  assert.equal(run1.reviewCount, 2);

  const queue1 = listQueueRides(ledger);
  const ambig = queue1.find((r) => r.status === "needs_disambiguation");
  assert.equal(ambig.candidate_routes[0].route, "901");
  assert.equal(ambig.candidate_routes[1].route, "7");

  // Confirm disambiguation & soft-delete suspicious GPS tap
  disambiguateRide(ledger, ambig.id, "7", "West Edm Mall", patterns);
  const bad = queue1.find((r) => r.status === "needs_review");
  assert.equal(bad.review_reason, "suspicious_stop");
  softDeleteRide(ledger, bad.id, "GPS glitch", patterns);

  // Second overlapping CSV supplies exit tap for 09:30 AM ride + repeats earlier taps
  const csv2 =
    "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n" +
    "Jan-15-2030,09:42 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,09:30 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,09:05 AM,Usage,Pass Use On Exit,RSFS Default Location,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:50 AM,Usage,Pass Use On Entry,RSFS Default Location,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:26 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:14 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n";

  const run2 = ingestCsvFiles(ledger, [{ name: "day1_later.csv", text: csv2 }], patterns);
  assert.equal(run2.status, "ok");
  assert.equal(run2.addedCount, 0);
  assert.equal(run2.upgradedCount, 1);
  assert.equal(run2.skippedCount, 2);

  // Upgraded ride is confirmed on Route 5, manual choice on ambig stayed "7", deleted tap stayed deleted
  const upgraded = ledger.rides.find((r) => r.start_time === "2030-01-15T09:30:00");
  assert.equal(upgraded.route, "5");
  assert.equal(upgraded.status, "confirmed");
  assert.equal(ledger.rides.find((r) => r.id === ambig.id).route, "7");
  assert.equal(ledger.rides.find((r) => r.id === bad.id).status, "deleted");
});

test("time-shift detector blocks +60m shifted duplicate exports unless allowTimeShift is enabled", () => {
  const patterns = makeSyntheticPatterns();
  const ledger = createLedger();

  const normalCsv =
    "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n" +
    "Jan-15-2030,05:15 PM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,05:00 PM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n";

  const r1 = ingestCsvFiles(ledger, [{ name: "ok.csv", text: normalCsv }], patterns);
  assert.equal(r1.addedCount, 2);

  const shiftedCsv =
    "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n" +
    "Jan-15-2030,06:15 PM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,06:00 PM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,09:58 AM,Usage,Pass Use On Exit,107 Street & Jasper Avenue,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,09:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,\n";

  const blocked = ingestCsvFiles(ledger, [{ name: "shifted.csv", text: shiftedCsv }], patterns);
  assert.equal(blocked.status, "warning");
  assert.equal(blocked.shiftMinutes, 60);
  assert.equal(ledger.rides.length, 2);

  const allowed = ingestCsvFiles(ledger, [{ name: "shifted.csv", text: shiftedCsv }], patterns, {
    allowTimeShift: true,
  });
  assert.equal(allowed.status, "ok");
  assert.equal(allowed.addedCount, 2);
});

test("per-month route color assignment matches visualize_calendar.py palette and +40% shading", () => {
  const cmap = getRouteColorMap([
    ["Capital Line", "Century Park"],
    ["Capital Line", "Clareview"],
    ["5", "Coliseum"],
    ["404", "Southgate"],
    ["4", "Capilano"],
  ]);

  assert.equal(cmap["Capital Line"]["Century Park"], LRT_COLORS["Capital Line"]);
  assert.equal(cmap["Capital Line"]["Clareview"], adjustColor(LRT_COLORS["Capital Line"], 0.4));
  assert.equal(cmap["4"]["Capilano"], DEFAULT_COLORS[0]);
  assert.equal(cmap["404"]["Southgate"], DEFAULT_COLORS[1]);
  assert.equal(cmap["5"]["Coliseum"], DEFAULT_COLORS[2]);
});

test("smoke test: synthetic sample dataset loads, reconstructs trips, resolves queue, and persists", () => {
  const bundleRaw = fs.readFileSync(path.join(DEMO_DIR, "data", "bus_patterns.json"), "utf8");
  const committedPatterns = buildPatternsFromBundle(JSON.parse(bundleRaw));
  assert.ok(committedPatterns.length > 100, "Expected committed ETS GTFS + LRT pattern bundle");

  const fixtureRaw = fs.readFileSync(
    path.join(DEMO_DIR, "..", "conformance", "sample_fixture_patterns.json"),
    "utf8"
  );
  const sampleCsv = fs.readFileSync(path.join(DEMO_DIR, "data", "sample_arc_export.csv"), "utf8");
  const patterns = buildPatternsFromBundle(JSON.parse(fixtureRaw));

  const ledger = createLedger();
  const res = ingestCsvFiles(
    ledger,
    [{ name: "sample_arc_export.csv", text: sampleCsv }],
    patterns,
    { isSample: true }
  );

  assert.equal(res.status, "ok");
  assert.ok(res.addedCount >= 120, `Expected >= 120 sample rides, got ${res.addedCount}`);
  assert.equal(res.disambiguateCount, 2);
  assert.equal(res.reviewCount, 2); // 1 incomplete + 1 suspicious_stop

  const months = listMonths(ledger);
  assert.deepEqual(
    months.map((m) => m.month),
    ["2026-10", "2026-09"]
  );

  // Verify queue contains all 4 demoable correction workflows
  const queue = listQueueRides(ledger);
  assert.equal(queue.length, 4);

  const lrtAmbig = queue.find(
    (r) => r.status === "needs_disambiguation" && r.service_type === "ETS LRT"
  );
  assert.ok(lrtAmbig);
  assert.equal(lrtAmbig.candidate_routes[0].route, "Capital Line");

  const busAmbig = queue.find(
    (r) => r.status === "needs_disambiguation" && r.service_type === "ETS Local"
  );
  assert.ok(busAmbig);
  assert.equal(busAmbig.candidate_routes[0].route, "4");

  const missingExit = queue.find((r) => r.status === "incomplete");
  assert.ok(missingExit?.suggested_exit, "Expected 1-click historical exit suggestion");
  assert.equal(missingExit.suggested_exit.route, "4");

  const badGps = queue.find((r) => r.status === "needs_review");
  assert.equal(badGps?.review_reason, "suspicious_stop");

  // Resolve all 4 queue items and verify persistence + re-upload idempotency
  disambiguateRide(ledger, lrtAmbig.id, "Capital Line", "Century Park", patterns);
  disambiguateRide(ledger, busAmbig.id, "4", "Capilano", patterns);
  applyExitSuggestion(ledger, missingExit.id, patterns);
  updateRide(
    ledger,
    badGps.id,
    {
      route: "4",
      direction: "Lewis Farms Via Wem",
      exit_stop: "University Transit Centre Bay D",
      note: "Fixed RSFS Default Location reader glitch",
    },
    patterns
  );

  assert.equal(listQueueRides(ledger).length, 0);

  // Test localStorage serialization round-trip
  const memStore = new Map();
  const fakeStorage = {
    getItem: (k) => memStore.get(k) ?? null,
    setItem: (k, v) => memStore.set(k, v),
    removeItem: (k) => memStore.delete(k),
  };
  assert.equal(saveLedgerToStorage(ledger, fakeStorage), true);
  const reloaded = loadLedgerFromStorage(fakeStorage);
  assert.equal(reloaded.rides.length, ledger.rides.length);

  // Re-uploading the exact same sample CSV skips all rides and keeps manual edits intact
  const reupload = ingestCsvFiles(
    reloaded,
    [{ name: "sample_arc_export.csv", text: sampleCsv }],
    patterns
  );
  assert.equal(reupload.addedCount, 0);
  assert.equal(reupload.upgradedCount, 0);
  assert.equal(reupload.skippedCount, ledger.rides.length);
  assert.equal(listQueueRides(reloaded).length, 0);

  // Calendar payload and CSV export work cleanly
  const octCal = buildMonthCalendarPayloadFromRides(reloaded.rides, 2026, 10);
  assert.ok(octCal.total_rides >= 50);
  assert.ok(octCal.legend.some((l) => l.route === "Capital Line"));
  assert.ok(octCal.legend.some((l) => l.route === "Valley Line"));

  const csvOut = ridesToCsvString(reloaded.rides.slice(0, 5));
  assert.ok(csvOut.startsWith("Route,Direction,Entry Stop,Exit Stop,Start Time,End Time,Duration,Is Guessed,Status,Note\n"));
});

test("O1: checkTimetableStatus warns once the bundled timetable has ended", () => {
  const bundle = {
    feed_version: "261126_1307",
    feed_start_date: "20261126",
    feed_end_date: "20270206",
  };
  const valid = checkTimetableStatus(bundle, "2027-02-06");
  assert.equal(valid.isExpired, false);
  assert.equal(valid.warningText, "");
  assert.equal(valid.startDate, "2026-11-26");
  assert.equal(valid.endDate, "2027-02-06");

  const expired = checkTimetableStatus(bundle, "2027-02-07");
  assert.equal(expired.isExpired, true);
  assert.match(expired.warningText, /2027-02-06/);
  assert.match(expired.warningText, /has ended/i);
});

test("D12: inferred missing tap-offs stay in the review queue until accepted with one click", () => {
  const patterns = [
    RoutePattern.create("5", "Coliseum", [
      "124 Street & 109A Avenue",
      "107 Street & Jasper Avenue",
      "Southgate Transit Centre",
    ]),
    ...buildLrtPatterns(),
  ];
  const csvText = [
    "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance",
    "Jan-15-2030,09:20 AM,Usage,Pass Use On Exit,University Station,ETS,ETS LRT,Pass,,",
    "Jan-15-2030,09:05 AM,Usage,Pass Use On Entry,Southgate Station,ETS,ETS LRT,Pass,,",
    "Jan-15-2030,09:05 AM,Usage,Pass Missing Tap Fare,Southgate Station,ETS,ETS Local,Pass,,",
    "Jan-15-2030,08:45 AM,Usage,Pass Use On Entry,124 Street & 109A Avenue,ETS,ETS Local,Pass,,",
  ].join("\n") + "\n";

  const ledger = createLedger();
  const res = ingestCsvFiles(ledger, [{ name: "arc.csv", text: csvText }], patterns, {
    inferMissingTaps: true,
    autoPickFirst: true,
  });
  assert.equal(res.status, "ok");
  assert.equal(res.inferredCount, 1);

  const busRide = ledger.rides.find((r) => r.entry_stop === "124 Street & 109A Avenue");
  assert.ok(busRide);
  // Must stay in the review queue (not auto-confirmed), with the inferred exit one click away.
  assert.equal(busRide.status, "incomplete");
  assert.equal(busRide.route, null);
  assert.equal(busRide.suggested_exit?.route, "5");
  assert.equal(busRide.suggested_exit?.direction, "Coliseum");
  assert.equal(busRide.suggested_exit?.exit_stop, "Southgate Transit Centre");
  assert.equal(busRide.suggested_exit?.source, "transfer_inference");
  assert.equal(listQueueRides(ledger).some((r) => r.id === busRide.id), true);

  // Accepting the 1-click suggestion confirms the ride as guessed.
  const accepted = applyExitSuggestion(ledger, busRide.id, patterns);
  assert.equal(accepted.status, "confirmed");
  assert.equal(accepted.route, "5");
  assert.equal(accepted.exit_stop, "Southgate Transit Centre");
  assert.equal(accepted.is_guessed, true);
});

test("D9: summarizeTimetableCoverage flags out-of-range bus rides and ignores LRT/deleted rides", () => {
  const status = checkTimetableStatus(
    { feed_version: "261126_1307", feed_start_date: "20261126", feed_end_date: "20270206" },
    "2026-12-15"
  );
  const rides = [
    { status: "confirmed", service_type: "ETS Local", start_time: "2026-12-01T08:00:00" }, // in range
    { status: "confirmed", service_type: "ETS Local", start_time: "2025-10-15T08:00:00" }, // older bus
    { status: "needs_review", service_type: "ETS Local", start_time: "2027-03-01T08:00:00" }, // newer bus
    { status: "confirmed", service_type: "ETS LRT", start_time: "2025-10-15T08:30:00" }, // LRT ignored
    { status: "deleted", service_type: "ETS Local", start_time: "2025-10-15T09:00:00" }, // deleted ignored
  ];
  const summary = summarizeTimetableCoverage(rides, status);
  assert.equal(summary.outOfRangeCount, 2);
  assert.match(summary.warningText, /2 bus rides fall outside/i);
  assert.match(summary.warningText, /2026-11-26 to 2027-02-06/);

  const allInRange = summarizeTimetableCoverage([rides[0], rides[3]], status);
  assert.equal(allInRange.outOfRangeCount, 0);
  assert.equal(allInRange.warningText, "");
});

test("D9: refreshQueueAnalysis preserves stored disambiguation candidates even if a newer timetable dropped one", () => {
  const oldPatterns = [
    RoutePattern.create("7", "West Edm Mall", ["107 Avenue & 124 Street", "107 Avenue & 142 Street"]),
    RoutePattern.create("901", "West Edm Mall", ["107 Avenue & 124 Street", "107 Avenue & 142 Street"]),
  ];
  const newerPatterns = [
    RoutePattern.create("7", "West Edm Mall", ["107 Avenue & 124 Street", "107 Avenue & 142 Street"]),
  ];

  const ledger = createLedger();
  const csv =
    "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n" +
    "Jan-15-2030,08:26 AM,Usage,Pass Use On Exit,107 Avenue & 142 Street,ETS,ETS Local,Pass,,\n" +
    "Jan-15-2030,08:14 AM,Usage,Pass Use On Entry,107 Avenue & 124 Street,ETS,ETS Local,Pass,,\n";
  ingestCsvFiles(ledger, [{ name: "old.csv", text: csv }], oldPatterns);

  const ambig = ledger.rides[0];
  assert.equal(ambig.status, "needs_disambiguation");
  assert.deepEqual(
    ambig.candidate_routes.map((c) => c.route).sort(),
    ["7", "901"]
  );

  // Refreshing queue with a newer timetable that dropped route 901 keeps both stored choices.
  refreshQueueAnalysis(ledger, newerPatterns);
  assert.deepEqual(
    ambig.candidate_routes.map((c) => c.route).sort(),
    ["7", "901"]
  );
});



