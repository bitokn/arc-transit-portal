/**
 * Guessing where a ride without an exit tap ended. Only the browser version looks at the next
 * boarding, so these rules are tested here. What both versions share is in conformance/cases.json.
 * All rides are made up.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { routesToNextBoarding } from "../js/guesses.js";
import {
  acceptGuesses,
  createLedger,
  disambiguateRide,
  ingestCsvFiles,
  listGuessedRides,
  listQueueRides,
  refreshQueueAnalysis,
  restoreRide,
  softDeleteRide,
  updateRide,
} from "../js/ledger.js";
import { RoutePattern, buildLrtPatterns, buildPatternsFromBundle } from "../js/transit.js";

const HOME = "10 Street & 1 Avenue";
const WORK = "20 Street & 1 Avenue";
const MALL = "30 Street & 1 Avenue";
const PATTERNS = [
  // Across the road from each other, stops have other names, except at WORK.
  RoutePattern.create("11", "East", [HOME, "12 Street & 1 Avenue", "16 Street & 1 Avenue", WORK, "24 Street & 1 Avenue", MALL]),
  RoutePattern.create("11", "West", [MALL, "23 Street & 1 Avenue", WORK, "15 Street & 1 Avenue", "11 Street & 1 Avenue", HOME]),
  RoutePattern.create("22", "North", [WORK, "20 Street & 5 Avenue", "University Transit Centre Bay A"]),
  RoutePattern.create("33", "North", [WORK, "20 Street & 5 Avenue", "20 Street & 9 Avenue"]),
  ...buildLrtPatterns(),
];

/** One line per tap, "day time kind stop", oldest first; a stop that is a Station or Stop is LRT. */
function arcFile(...taps) {
  const lines = taps.map((tap) => {
    const [, day, hour, minute, kind, stop] = /^(\d+) (\d+):(\d+) (\w+) (.*)$/.exec(tap);
    const time = `${String(hour % 12 || 12).padStart(2, "0")}:${minute} ${hour < 12 ? "AM" : "PM"}`;
    const service = / (Station|Stop)$/.test(stop) ? "ETS LRT" : "ETS Local";
    const what = kind === "on" ? "Pass Use On Entry" : "Pass Use On Exit";
    return `Jan-${day.padStart(2, "0")}-2030,${time},Usage,${what},${stop},ETS,${service},Pass,,`;
  });
  const header = "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance";
  return [{ name: "arc.csv", text: [header, ...lines.reverse()].join("\n") + "\n" }];
}

function ledgerOf(...taps) {
  const ledger = createLedger();
  assert.equal(ingestCsvFiles(ledger, arcFile(...taps), PATTERNS).status, "ok");
  return ledger;
}

const boarded = (ledger, day, time) =>
  ledger.rides.find((r) => r.start_time === `2030-01-${String(day).padStart(2, "0")}T${time}:00`);

/** What is guessed about a ride, in one line, or null. */
function guessFor(ledger, day, time) {
  const guess = boarded(ledger, day, time).suggested_exit;
  return guess && `${guess.strong ? "strong" : "weak"} ${guess.route} ${guess.direction} to ${guess.exit_stop}`;
}

test("a ride ended where the next one began, however much later that was", () => {
  const ledger = ledgerOf(`7 08:00 on ${HOME}`, `7 17:00 on ${WORK}`, `28 09:00 on ${WORK}`);
  assert.equal(guessFor(ledger, 7, "08:00"), `strong 11 East to ${WORK}`);
  assert.equal(guessFor(ledger, 7, "17:00"), null); // got on at the same stop again: no clue
  assert.equal(guessFor(ledger, 28, "09:00"), null); // the last ride: no next one yet

  const later = ledgerOf(`1 08:00 on ${HOME}`, `28 09:00 on ${MALL}`);
  assert.equal(guessFor(later, 1, "08:00"), `strong 11 East to ${MALL}`);
});

test("the last ride of a day ended across the road from the next morning's first stop", () => {
  const ledger = ledgerOf(`7 17:00 on ${MALL}`, `8 08:00 on 12 Street & 1 Avenue`);
  // Only the eastbound bus stops at 12 Street. Westbound, 11 Street is the stop beside it.
  assert.equal(guessFor(ledger, 7, "17:00"), "strong 11 West to 11 Street & 1 Avenue");
  assert.equal(boarded(ledger, 7, "17:00").suggested_exit.method, "across_the_road");
});

test("no route explains a next boarding behind the first stop or far off the route", () => {
  assert.deepEqual(routesToNextBoarding(WORK, "Nowhere Road", PATTERNS), []);
  assert.deepEqual(routesToNextBoarding("Nowhere Road", WORK, PATTERNS), []);
  const oneWay = PATTERNS.filter((p) => p.direction === "East");
  assert.deepEqual(routesToNextBoarding(MALL, HOME, oneWay), []);
});

test("buses and trains at the same place count as one stop", () => {
  const toTrain = ledgerOf(`7 08:00 on ${WORK}`, "7 08:30 on University Station");
  assert.equal(guessFor(toTrain, 7, "08:00"), "strong 22 North to University Transit Centre Bay A");
  const toBus = ledgerOf("7 08:00 on Davies Station", "7 17:00 on Mill Woods Transit Centre Bay C");
  assert.equal(guessFor(toBus, 7, "08:00"), "strong Valley Line Mill Woods to Mill Woods Stop");
});

test("every name in the list of shared places exists in the timetable", async () => {
  const bundle = fs.readFileSync(new URL("../data/bus_patterns.json", import.meta.url), "utf8");
  const known = new Set(buildPatternsFromBundle(JSON.parse(bundle)).flatMap((p) => p.normalizedStops));
  const { SAME_PLACE } = await import("../js/guesses.js");
  assert.deepEqual(SAME_PLACE.flat().filter((name) => !known.has(name)), []);
});

test("trains are guessed like buses", () => {
  const ledger = ledgerOf("7 08:00 on Davies Station", "7 17:00 on Churchill Station", "8 08:00 on Davies Station");
  assert.equal(guessFor(ledger, 7, "08:00"), "strong Valley Line 102 Street to Churchill Station");
  assert.equal(guessFor(ledger, 7, "17:00"), "strong Valley Line Mill Woods to Davies Station");
});

test("a placeholder stop says nothing about where a ride ended", () => {
  const next = ledgerOf(`7 08:00 on ${HOME}`, "7 12:00 on RSFS Default Location", `7 17:00 on ${WORK}`);
  assert.equal(guessFor(next, 7, "08:00"), null);
  const own = ledgerOf("7 08:00 on RSFS Default Location", `7 17:00 on ${WORK}`);
  assert.equal(guessFor(own, 7, "08:00"), null);

  // Two rides are not the same trip because a placeholder followed both. Its time is real, though.
  const twice = ledgerOf(
    `7 08:00 on ${HOME}`, `7 08:20 off ${WORK}`, "7 12:00 on RSFS Default Location",
    `8 08:00 on ${HOME}`, "8 08:15 on RSFS Default Location"
  );
  assert.equal(guessFor(twice, 8, "08:00"), `weak 11 East to ${WORK}`);
  assert.equal(boarded(twice, 8, "08:00").suggested_exit.end_time, null);
});

test("the end time comes from the usual ride length, or stays empty", () => {
  const timeOf = (ledger, day) => boarded(ledger, day, "08:00").suggested_exit.end_time;
  const known = [`7 08:00 on ${HOME}`, `7 08:20 off ${WORK}`];
  assert.equal(timeOf(ledgerOf(`8 08:00 on ${HOME}`, `8 17:00 on ${WORK}`), 8), null);
  assert.equal(timeOf(ledgerOf(...known, `8 08:00 on ${HOME}`, `8 17:00 on ${WORK}`), 8), "2030-01-08T08:20:00");
  // Already on the next bus by then, so this ride was shorter than usual.
  assert.equal(timeOf(ledgerOf(...known, `8 08:00 on ${HOME}`, `8 08:15 on ${WORK}`), 8), null);
});

test("accepting a guess without an end time leaves the end time empty", () => {
  const ledger = ledgerOf(`7 08:00 on ${HOME}`, `7 17:00 on ${WORK}`);
  acceptGuesses(ledger, [boarded(ledger, 7, "08:00")], PATTERNS);
  const { status, exit_stop, end_time, duration_seconds, is_guessed } = boarded(ledger, 7, "08:00");
  assert.deepEqual([status, exit_stop, end_time, duration_seconds, is_guessed], ["confirmed", WORK, null, null, true]);
});

test("if several routes fit, it is a question until past rides clearly favour one", () => {
  const days = [7, 8, 9, 10];
  const ledger = ledgerOf(...days.flatMap((d) => [`${d} 08:00 on ${WORK}`, `${d} 17:00 on 20 Street & 5 Avenue`]));
  assert.equal(guessFor(ledger, 7, "08:00"), "weak 22 North to 20 Street & 5 Avenue");
  assert.deepEqual(boarded(ledger, 7, "08:00").suggested_exit.routes.map((r) => r.route), ["22", "33"]);
  assert.equal(listGuessedRides(ledger, { onlyStrong: true }).length, 0);

  const answer = { route: "33", direction: "North", exit_stop: "20 Street & 5 Avenue" };
  for (const d of [7, 8]) updateRide(ledger, boarded(ledger, d, "08:00").id, answer, PATTERNS);
  assert.equal(guessFor(ledger, 10, "08:00"), "weak 33 North to 20 Street & 5 Avenue");
  updateRide(ledger, boarded(ledger, 9, "08:00").id, answer, PATTERNS);
  assert.equal(guessFor(ledger, 10, "08:00"), "strong 33 North to 20 Street & 5 Avenue");
});

test("on the same trip as before, you got off where you did before", () => {
  // Got off a stop early and walked: the next boarding alone would say WORK.
  const early = "16 Street & 1 Avenue";
  const ledger = ledgerOf(
    `7 08:00 on ${HOME}`, `7 08:10 off ${early}`, `7 17:00 on ${WORK}`, `7 17:20 off ${HOME}`,
    `8 08:00 on ${HOME}`, `8 17:00 on ${WORK}`
  );
  assert.equal(guessFor(ledger, 8, "08:00"), `strong 11 East to ${early}`);
  assert.equal(boarded(ledger, 8, "08:00").suggested_exit.end_time, "2030-01-08T08:10:00");
});

test("accepting guesses can be taken back, but not over someone's own change", () => {
  const ledger = ledgerOf(`7 08:00 on ${HOME}`, `7 17:00 on ${WORK}`, `8 08:00 on ${HOME}`, `8 17:00 on ${WORK}`, `9 08:00 on ${HOME}`);
  const before = structuredClone(ledger.rides);
  const likely = listGuessedRides(ledger, { onlyStrong: true });
  assert.equal(likely.length, 4);

  const undo = acceptGuesses(ledger, likely, PATTERNS);
  assert.deepEqual(likely.map((r) => [r.status, r.is_guessed]), Array(4).fill(["confirmed", true]));
  assert.equal(listQueueRides(ledger).length, 1);
  assert.equal(undo(), 4);
  assert.deepEqual(ledger.rides, before);

  const undoAgain = acceptGuesses(ledger, listGuessedRides(ledger, { onlyStrong: true }), PATTERNS);
  updateRide(ledger, boarded(ledger, 7, "08:00").id, { note: "with a friend" }, PATTERNS);
  assert.equal(undoAgain(), 3);
  assert.equal(boarded(ledger, 7, "08:00").note, "with a friend");
  assert.equal(boarded(ledger, 7, "08:00").status, "confirmed");
});

test("a real exit tap replaces an accepted guess", () => {
  const ledger = ledgerOf(`7 08:00 on ${HOME}`, `7 17:00 on ${WORK}`);
  acceptGuesses(ledger, [boarded(ledger, 7, "08:00")], PATTERNS);
  const late = arcFile(`7 08:00 on ${HOME}`, `7 08:12 off 16 Street & 1 Avenue`, `7 17:00 on ${WORK}`);
  assert.equal(ingestCsvFiles(ledger, late, PATTERNS).upgradedCount, 1);
  const { exit_stop, end_time, is_guessed } = boarded(ledger, 7, "08:00");
  assert.deepEqual([exit_stop, end_time, is_guessed], ["16 Street & 1 Avenue", "2030-01-07T08:12:00", false]);
});

test("guesses follow every import, edit, deletion and restoration", () => {
  const ledger = ledgerOf(`7 08:00 on ${HOME}`, `9 08:00 on ${MALL}`);
  const guess = () => guessFor(ledger, 7, "08:00");
  assert.equal(guess(), `strong 11 East to ${MALL}`);
  ingestCsvFiles(ledger, arcFile(`7 08:00 on ${HOME}`, `7 17:00 on ${WORK}`), PATTERNS);
  assert.equal(guess(), `strong 11 East to ${WORK}`);
  const between = boarded(ledger, 7, "17:00");
  softDeleteRide(ledger, between.id, "", PATTERNS);
  assert.equal(guess(), `strong 11 East to ${MALL}`);
  restoreRide(ledger, between.id, PATTERNS);
  assert.equal(guess(), `strong 11 East to ${WORK}`);
  updateRide(ledger, between.id, { entry_stop: "24 Street & 1 Avenue" }, PATTERNS);
  assert.equal(guess(), "strong 11 East to 24 Street & 1 Avenue");
});

test("an answered route question makes the same question easier for other rides", () => {
  const days = [7, 8, 9, 10];
  const ledger = ledgerOf(...days.flatMap((d) => [`${d} 08:00 on ${WORK}`, `${d} 08:10 off 20 Street & 5 Avenue`]));
  assert.equal(listGuessedRides(ledger, { onlyStrong: true }).length, 0);
  assert.equal(listGuessedRides(ledger).length, 4);
  for (const d of [7, 8, 9]) disambiguateRide(ledger, boarded(ledger, d, "08:00").id, "33", "North", PATTERNS);
  assert.deepEqual(listGuessedRides(ledger, { onlyStrong: true }), [boarded(ledger, 10, "08:00")]);
});

test("a guess that an older version wrote into the ride becomes a question again", () => {
  const ledger = ledgerOf(`7 08:00 on ${WORK}`, `7 17:00 on 20 Street & 5 Avenue`);
  Object.assign(boarded(ledger, 7, "08:00"), {
    status: "needs_disambiguation",
    review_reason: "multiple_routes",
    is_guessed: true,
    exit_stop: "20 Street & 5 Avenue",
    candidate_routes: [{ route: "22", direction: "North" }, { route: "33", direction: "North" }],
    suggested_exit: null,
  });
  refreshQueueAnalysis(ledger, PATTERNS);
  const ride = boarded(ledger, 7, "08:00");
  assert.deepEqual([ride.status, ride.exit_stop, ride.is_guessed], ["incomplete", null, false]);
  assert.equal(guessFor(ledger, 7, "08:00"), "weak 22 North to 20 Street & 5 Avenue");
});
