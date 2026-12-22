/** Saved rides exist only in the visitor's browser, so nothing here may lose them silently. */

import assert from "node:assert/strict";
import test from "node:test";

import {
  STORAGE_KEY,
  clearLedgerStorage,
  createLedger,
  exportBackup,
  ingestCsvFiles,
  loadLedgerFromStorage,
  restoreBackup,
  saveLedgerToStorage,
  updateRide,
} from "../js/ledger.js";
import { RoutePattern } from "../js/transit.js";

const STOP_A = "124 Street & 109A Avenue";
const STOP_B = "107 Street & Jasper Avenue";
const PATTERNS = [RoutePattern.create("5", "Coliseum", [STOP_A, STOP_B])];
const HEADER =
  "Date,Time,Action,Description,Location,Agency,Service Type,Product,Amount,Balance\n";

/** One ride on the given January day, starting at the given hour, newest tap first. */
function ride(day, hour) {
  const at = (minute, what, stop) =>
    `Jan-${day}-2030,${hour}:${minute} AM,Usage,Pass Use On ${what},${stop},ETS,ETS Local,Pass,,\n`;
  return at("58", "Exit", STOP_B) + at("45", "Entry", STOP_A);
}

const csv = (name, ...rides) => ({ name, text: HEADER + rides.join("") });

/** Behaves like localStorage: stored keys are its own enumerable properties. */
class FakeStorage {
  getItem(key) {
    return Object.hasOwn(this, key) ? this[key] : null;
  }
  setItem(key, value) {
    this[key] = String(value);
  }
  removeItem(key) {
    delete this[key];
  }
}

class FullStorage extends FakeStorage {
  setItem() {
    throw new DOMException("full", "QuotaExceededError");
  }
}

function ledgerWithOneRide() {
  const ledger = createLedger();
  ingestCsvFiles(ledger, [csv("a.csv", ride("15", "08"))], PATTERNS);
  return ledger;
}

test("a refused save is reported and the earlier save survives", () => {
  const ledger = ledgerWithOneRide();
  assert.equal(saveLedgerToStorage(ledger, new FullStorage()), false);
  assert.equal(ledger.saveError, "storage");
  assert.equal(saveLedgerToStorage(ledger, null), false);
  assert.equal(loadLedgerFromStorage(null).saveError, "storage");

  const storage = new FakeStorage();
  assert.equal(saveLedgerToStorage(ledger, storage), true);
  assert.equal(ledger.saveError, null);
  assert.equal(loadLedgerFromStorage(storage).rides.length, 1);
});

test("saves written before revisions existed still load and save", () => {
  const storage = new FakeStorage();
  const rides = ledgerWithOneRide().rides;
  storage.setItem(STORAGE_KEY, JSON.stringify({ version: 1, isSampleDataset: false, rides }));
  const ledger = loadLedgerFromStorage(storage);
  assert.equal(ledger.rides.length, 1);
  assert.equal(saveLedgerToStorage(ledger, storage), true);
});

for (const [name, raw] of [
  ["damaged", '{"version":1,"rides":[{"id":1,"status":"conf'],
  ["from a newer version of the page", JSON.stringify({ version: 99, trips: [{ id: 1 }] })],
  ["with broken rides", JSON.stringify({ version: 1, rides: [null] })],
]) {
  test(`a save that is ${name} is set aside, never overwritten`, () => {
    const storage = new FakeStorage();
    storage.setItem(STORAGE_KEY, raw);

    const ledger = loadLedgerFromStorage(storage);
    assert.equal(ledger.rides.length, 0);
    assert.equal(ledger.setAside, true);
    assert.equal(saveLedgerToStorage(ledger, storage), true);
    assert.ok(Object.values(storage).includes(raw));

    clearLedgerStorage(ledger, storage);
    assert.deepEqual(Object.keys(storage), []);
  });

  test(`a save that is ${name} blocks saving when it cannot be set aside`, () => {
    const storage = new FullStorage();
    storage[STORAGE_KEY] = raw;

    const ledger = loadLedgerFromStorage(storage);
    assert.equal(ledger.saveError, "unreadable");
    assert.equal(saveLedgerToStorage(ledger, storage), false);
    assert.equal(storage.getItem(STORAGE_KEY), raw);
  });
}

test("a second tab cannot overwrite what the first tab saved", () => {
  const storage = new FakeStorage();
  saveLedgerToStorage(ledgerWithOneRide(), storage);
  const first = loadLedgerFromStorage(storage);
  const second = loadLedgerFromStorage(storage);

  updateRide(first, 1, { note: "from the first tab" });
  assert.equal(saveLedgerToStorage(first, storage), true);
  updateRide(second, 1, { note: "from the second tab" });
  assert.equal(saveLedgerToStorage(second, storage), false);
  assert.equal(second.saveError, "conflict");
  assert.equal(loadLedgerFromStorage(storage).rides[0].note, "from the first tab");
});

test("rides cleared in one tab are not brought back by another", () => {
  const storage = new FakeStorage();
  saveLedgerToStorage(ledgerWithOneRide(), storage);
  const first = loadLedgerFromStorage(storage);
  const second = loadLedgerFromStorage(storage);

  assert.equal(clearLedgerStorage(first, storage), true);
  assert.equal(saveLedgerToStorage(second, storage), false);
  assert.equal(storage.getItem(STORAGE_KEY), null);
});

test("an import with one blocked file changes nothing", () => {
  const ledger = createLedger();
  ingestCsvFiles(ledger, [csv("saved.csv", ride("21", "08"), ride("20", "08"))], PATTERNS);
  const before = structuredClone(ledger);

  const result = ingestCsvFiles(
    ledger,
    [csv("good.csv", ride("02", "08")), csv("shifted.csv", ride("21", "09"), ride("20", "09"))],
    PATTERNS
  );
  assert.equal(result.status, "warning");
  assert.equal(result.addedCount, 0);
  assert.deepEqual(ledger, before);

  assert.throws(() =>
    ingestCsvFiles(ledger, [csv("good.csv", ride("02", "08")), { name: "x", text: "a,b\n" }], PATTERNS)
  );
  assert.deepEqual(ledger, before);
});

test("D11: a backup restores every ride exactly", () => {
  const rides = [
    {
      id: 1,
      raw_tap_key: "a|t1|b|t2",
      start_time: "2030-01-15T08:45:00",
      route: "5",
      note: 'edited, "by hand"',
      status: "confirmed",
    },
    {
      id: 7,
      raw_tap_key: "a|t3||",
      start_time: "2030-01-16T09:10:00",
      route: null,
      note: "",
      status: "deleted",
    },
  ];
  const restored = restoreBackup(exportBackup(createLedger(structuredClone(rides))));
  assert.deepEqual(restored.rides, rides);
  assert.equal(restored.nextId, 8);
});

test("D11: a file that is not a backup is refused", () => {
  assert.equal(typeof restoreBackup, "function");
  for (const text of [
    "",
    "Route,Direction\n5,Coliseum\n",
    '{"version":99,"rides":[]}',
    '{"rides":[null]}',
    '{"rides":[[]]}',
  ]) {
    assert.throws(() => restoreBackup(text), Error);
  }
});

test("restoreBackup refuses rides with missing or unsafe id, start_time, end_time, or status", () => {
  const wrap = (rides) => JSON.stringify({ version: 1, rides });
  const badBackups = [
    // Missing or invalid id (including HTML payloads and duplicates)
    wrap([{ start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([{ id: null, start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([{ id: "1", start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([{ id: '<img src=x onerror="alert(1)">', start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([{ id: 0, start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([{ id: -5, start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([{ id: 1.5, start_time: "2030-01-15T08:45:00", status: "confirmed" }]),
    wrap([
      { id: 1, start_time: "2030-01-15T08:45:00", status: "confirmed" },
      { id: 1, start_time: "2030-01-15T09:45:00", status: "confirmed" },
    ]),
    // Missing or invalid start_time / end_time
    wrap([{ id: 1, status: "confirmed" }]),
    wrap([{ id: 1, start_time: "", status: "confirmed" }]),
    wrap([{ id: 1, start_time: "not-a-timestamp", status: "confirmed" }]),
    wrap([{ id: 1, start_time: "2030-02-30T08:45:00", status: "confirmed" }]),
    wrap([{ id: 1, start_time: "2030-01-15T08:45:00Z", status: "confirmed" }]),
    wrap([{ id: 1, start_time: "2030-01-15T08:45:00", end_time: "bad", status: "confirmed" }]),
    // Missing or unknown status
    wrap([{ id: 1, start_time: "2030-01-15T08:45:00" }]),
    wrap([{ id: 1, start_time: "2030-01-15T08:45:00", status: "injected" }]),
  ];

  for (const raw of badBackups) {
    assert.throws(() => restoreBackup(raw), Error, `expected refusal for ${raw}`);
  }
});

test("demo/js/app.js escapes ride ids in all HTML template attributes", async () => {
  const fs = await import("node:fs");
  const appJs = fs.readFileSync(new URL("../js/app.js", import.meta.url), "utf8");
  assert.doesNotMatch(appJs, /data-ride-id="\$\{r\.id\}"/);
  assert.match(appJs, /data-ride-id="\$\{escapeHtml\(r\.id\)\}"/);
});
