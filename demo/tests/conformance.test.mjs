/**
 * Runs conformance/cases.json against the browser version. tests/test_conformance.py runs the
 * same file against the server. See conformance/README.md.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import {
  applyExitSuggestion,
  createLedger,
  disambiguateRide,
  ingestCsvFiles,
  restoreRide,
  softDeleteRide,
  updateRide,
} from "../js/ledger.js";
import { buildPatternsFromBundle, extractBay, normalizeStopName } from "../js/transit.js";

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
      return ingestCsvFiles(ledger, [{ name: "arc.csv", text }], PATTERNS, {
        autoPickFirst: auto_pick_first,
        allowTimeShift: allow_time_shift,
      }).status;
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

function runCase({ steps, rides: expected }) {
  const ledger = createLedger();
  for (const step of steps) {
    assert.equal(run(ledger, step), step.result ?? "ok", JSON.stringify(step));
  }
  const seen = sortedRides(ledger).map((ride, i) => {
    const candidates = ride.candidate_routes.map((c) => `${c.route} (${c.direction})`);
    const fields = { ...ride, candidates };
    return Object.fromEntries(Object.keys(expected[i] ?? {}).map((key) => [key, fields[key]]));
  });
  assert.deepEqual(seen, expected);
}

for (const suiteCase of SUITE.cases) {
  const gap = suiteCase.known_gap?.js;
  test(suiteCase.name, (t) => {
    if (!gap) {
      runCase(suiteCase);
      return;
    }
    assert.throws(() => runCase(suiteCase), `${gap} is fixed here: remove its known_gap marker`);
    t.diagnostic(`known gap ${gap}`);
  });
}

test("stop names", () => {
  for (const [name, normalized, bay] of SUITE.stop_names) {
    assert.deepEqual([normalizeStopName(name), extractBay(name)], [normalized, bay]);
  }
});
