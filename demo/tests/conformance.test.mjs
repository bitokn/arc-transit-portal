/**
 * Runs conformance/cases.json against the browser version. tests/test_conformance.py runs the
 * same file against the server. See conformance/README.md.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { buildMonthCalendarPayloadFromRides } from "../js/calendar.js";
import {
  acceptGuesses,
  applyExitSuggestion,
  createLedger,
  disambiguateRide,
  ingestCsvFiles,
  listGuessedRides,
  restoreRide,
  softDeleteRide,
  updateRide,
} from "../js/ledger.js";
import {
  buildPatternsFromBundle,
  extractBay,
  linkedStops,
  normalizeStopName,
} from "../js/transit.js";

const SUITE = JSON.parse(
  fs.readFileSync(new URL("../../conformance/cases.json", import.meta.url), "utf8")
);
const PATTERNS = buildPatternsFromBundle({ trips: SUITE.patterns });
const HEADER = "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance";

function sortedRides(ledger) {
  const key = (r) => `${r.raw_entry_time}|${r.raw_exit_time ?? ""}`;
  return [...ledger.rides].sort((a, b) => (key(a) < key(b) ? -1 : 1));
}

/** Performs one step as the page does. Returns "ok", "warning" or "error". */
function run(ledger, step) {
  const idOf = (time) => sortedRides(ledger).find((r) => r.raw_entry_time === time).id;
  try {
    if (step.import) {
      const text = [step.header ?? HEADER, ...step.import].join("\n") + "\n";
      const { auto_pick_first = false, allow_time_shift = false } = step.options ?? {};
      const { status } = ingestCsvFiles(ledger, [{ name: "arc.csv", text }], PATTERNS, {
        allowTimeShift: allow_time_shift,
      });
      if (auto_pick_first) {
        // What the server's auto-pick does while importing, the page does when asked to.
        const likely = listGuessedRides(ledger, { onlyStrong: true });
        const routes = likely.filter((ride) => ride.status === "needs_disambiguation");
        acceptGuesses(ledger, routes, PATTERNS);
      }
      return status;
    }
    let ride;
    if (step.edit) ride = updateRide(ledger, idOf(step.edit), step.set, PATTERNS);
    else if (step.delete) ride = softDeleteRide(ledger, idOf(step.delete), "", PATTERNS);
    else if (step.restore) ride = restoreRide(ledger, idOf(step.restore), PATTERNS);
    else if (step.accept_suggestion) {
      ride = applyExitSuggestion(ledger, idOf(step.accept_suggestion), PATTERNS);
    } else {
      ride = disambiguateRide(ledger, idOf(step.choose), step.route, step.direction, PATTERNS);
    }
    return ride ? "ok" : "error";
  } catch {
    return "error";
  }
}

/** The strong guess for a waiting ride, or null. */
function likely({ status, candidate_routes: [first], suggested_exit: exit }) {
  if (status === "incomplete") {
    return exit?.strong ? `${exit.route} (${exit.direction}) to ${exit.exit_stop}` : null;
  }
  return first?.strong ? `${first.route} (${first.direction})` : null;
}

for (const { name, steps, rides: expected } of SUITE.cases) {
  test(name, () => {
    const ledger = createLedger();
    for (const step of steps) {
      assert.equal(run(ledger, step), step.result ?? "ok", JSON.stringify(step));
    }
    const seen = sortedRides(ledger).map((ride, i) => {
      const candidates = ride.candidate_routes.map((c) => `${c.route} (${c.direction})`);
      const fields = { ...ride, candidates, likely: likely(ride) };
      return Object.fromEntries(Object.keys(expected[i] ?? {}).map((key) => [key, fields[key]]));
    });
    assert.deepEqual(seen, expected);
  });
}

test("stop names", () => {
  for (const [name, normalized, bay] of SUITE.stop_names) {
    assert.deepEqual([normalizeStopName(name), extractBay(name)], [normalized, bay]);
  }
});

for (const { name, stop, is_lrt: isLrt = null, before = false, stops, contains } of SUITE.linked_stops) {
  test(`linked stops: ${name}`, () => {
    const seen = linkedStops(stop, PATTERNS, { isLrt, before });
    if (contains) assert.ok(seen.includes(contains));
    else assert.deepEqual(seen, stops);
  });
}

for (const { name, year, month, rides, expected } of SUITE.calendar_cases) {
  test(`calendar: ${name}`, () => {
    assert.deepEqual(buildMonthCalendarPayloadFromRides(rides, year, month), expected);
  });
}

