/**
 * Arc Transit Portal, the public page. Everything runs in the visitor's browser: files are read
 * here, rides are kept in localStorage, and no request ever carries ride data.
 */

import { buildMonthCalendarPayloadFromRides, renderCalendarPngBlob } from "./calendar.js";
import {
  STORAGE_KEY,
  acceptGuesses,
  applyExitSuggestion,
  bestGuess,
  clearLedgerStorage,
  createLedger,
  exportBackup,
  ingestCsvFiles,
  listGuessedRides,
  listMonths,
  listQueueRides,
  listRidesForMonth,
  loadLedgerFromStorage,
  refreshQueueAnalysis,
  restoreBackup,
  restoreRide,
  ridesToCsvString,
  saveLedgerToStorage,
  softDeleteRide,
  updateRide,
} from "./ledger.js";
import {
  buildPatternsFromBundle,
  checkTimetableStatus,
  linkedStops,
  normalizeStopName,
  summarizeTimetableCoverage,
} from "./transit.js";

const state = {
  patterns: [],
  timetable: null,
  ledger: createLedger(),
  month: null, // "YYYY-MM"
  view: "calendar",
  calendar: null, // the month on screen, from the calendar engine
  colors: new Map(), // "Route||Direction" -> fill, for that month
  rides: [], // the same month, for the list and the text
  questions: [], // see listQuestions()
  areQuestionsOpen: false,
  askKey: null, // the question on the card
  askAt: 0, // its place among the questions
  askedAt: 0, // when it came up, so that a double click does not answer the next one too
  askEach: new Set(), // shared questions that are asked ride by ride instead
  filled: null, // the guesses accepted last, and how to take them back; see fillIn()
  routeFilter: null, // "Route||Direction"
  freshIds: new Set(), // rides that were just added to others, shown arriving once
  preview: null, // the sample month on the first visit
};

const $ = (id) => document.getElementById(id);

/* ---------- Text ---------- */

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}" /></svg>`;
const plural = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** A calendar date has no time zone. Noon UTC keeps it on the right day everywhere. */
function dateText(isoDate, options) {
  const noon = new Date(`${isoDate.slice(0, 10)}T12:00:00Z`);
  return noon.toLocaleDateString("en-US", { timeZone: "UTC", ...options });
}

const longDay = (iso) => dateText(iso, { weekday: "long", month: "long", day: "numeric" });
const shortDay = (iso) => dateText(iso, { weekday: "short", month: "short", day: "numeric" });
const plainDay = (iso) => dateText(iso, { month: "short", day: "numeric" });
const fullDate = (iso) => dateText(iso, { month: "short", day: "numeric", year: "numeric" });
const monthName = (month) => dateText(`${month}-15`, { month: "long", year: "numeric" });
const monthOnly = (month) => dateText(`${month}-15`, { month: "long" });
const clock = (iso) => String(iso || "").slice(11, 16);
const todayInEdmonton = () => new Date().toLocaleDateString("sv-SE", { timeZone: "America/Edmonton" });

function lengthText(seconds) {
  if (!(seconds > 0)) return "";
  const minutes = Math.max(1, Math.round(seconds / 60));
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (!hours) return `${minutes} min`;
  return rest ? `${hours} h ${rest} min` : `${hours} h`;
}

function shiftDate(isoDate, days) {
  const d = new Date(`${isoDate}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

/* ETS gives every word of a destination a capital: "Kingsway Tc Via Nait". This is for reading
   only; a ride keeps the name it was saved with, so that its colour and history stay together. */

const SPELLINGS = {
  Am: "AM", Cmn: "Common", "Gov'T": "Gov't", He: "HE", Hs: "HS", Jj: "JJ", Macdonald: "MacDonald",
  Macewan: "MacEwan", Mccaffery: "McCaffery", Mcnally: "McNally", Mcqueen: "McQueen", Nait: "NAIT",
  Pm: "PM", Rah: "RAH", Sjt: "SJT", Tc: "TC", Wem: "WEM",
};
const SMALL_WORDS = new Set(["And", "At", "In", "Of", "The", "To", "Via"]);

function nameText(name) {
  return String(name || "")
    .replace(/^\| /, "")
    .replaceAll(" | ", ", ")
    .replace(/[A-Za-z']+/g, (word, at) => {
      if (at > 0 && SMALL_WORDS.has(word)) return word.toLowerCase();
      return Object.hasOwn(SPELLINGS, word) ? SPELLINGS[word] : word;
    });
}

/** Keeps the bay letter on the same line as the word "Bay". */
const stopText = (name) => String(name || "").replace(/ Bay (\w+)$/, " Bay\u00a0$1");

/* ---------- Routes and their colours ---------- */

// The calendar engine names a ride without a route this way; the ride itself holds null.
const NO_ROUTE = "Unknown Route";
const NO_DIRECTION = "Unknown Dir";

const hasRoute = (r) => Boolean(r.route) && r.route !== NO_ROUTE;
const routeKey = (r) => `${r.route || NO_ROUTE}||${r.direction || NO_DIRECTION}`;
const shortRoute = (route) => route.replace(/ Line$/, "");
const directionText = (r) => (r.direction && r.direction !== NO_DIRECTION ? nameText(r.direction) : "");

function routeText(r) {
  if (!hasRoute(r)) return "Route not known yet";
  return [isSuggested(r) && "Probably", r.route, directionText(r)].filter(Boolean).join(" ");
}

/** What to call a ride beside its badge, which already shows the route. */
function rideName(r) {
  if (!hasRoute(r)) return routeText(r);
  const name = directionText(r) || r.route;
  return isSuggested(r) ? `Probably ${name}` : name;
}

/** White where it reads well on the route colour (4.5:1 or better), otherwise black. */
function textOn(hex) {
  const n = parseInt(hex.slice(1), 16);
  const [r, g, b] = [n >> 16, (n >> 8) & 255, n & 255].map((v) => {
    const c = v / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05) >= 4.5 ? "#ffffff" : "#000000";
}

function fill(r) {
  const color = hasRoute(r) ? r.color || state.colors.get(routeKey(r)) : null;
  return /^#[0-9a-f]{6}$/i.test(color || "") ? `--c:${color};--on:${textOn(color)}` : "";
}

function badge(r) {
  if (!hasRoute(r)) return `<span class="badge badge-unknown">?</span>`;
  return `<span class="badge ${isSuggested(r) ? "is-guess" : ""}" style="${fill(r)}">${escapeHtml(shortRoute(r.route))}</span>`;
}

/* ---------- Guesses ---------- */

/** A ride that waits for an answer, the way it would look with its best guess. */
function withGuess(r) {
  const guess = bestGuess(r);
  if (!guess) return r;
  return { ...r, route: guess.route, direction: guess.direction, exit_stop: r.exit_stop || guess.exit_stop };
}

/** Whether withGuess() filled this in. Drawn as an outline, and never told as a fact. */
const isSuggested = (r) => hasRoute(r) && ["incomplete", "needs_disambiguation"].includes(r.status);

/** The stop where a ride ended, as far as that is known. */
function exitText(r, unknown) {
  if (!r.exit_stop) return unknown;
  return r.status === "incomplete" ? `probably ${stopText(r.exit_stop)}` : stopText(r.exit_stop);
}

/* ---------- Pieces used in several places ---------- */

const rideTimes = (r) =>
  r.end_time ? `${clock(r.start_time)} – ${clock(r.end_time)}` : clock(r.start_time);

const rideWhen = (r) =>
  [shortDay(r.start_time), rideTimes(r), lengthText(r.duration_seconds)].filter(Boolean).join(" · ");

/** "at least" as long as some ride has no length, "about" if the end of one is a guess. A length
 *  that is in question does not count. */
function totalText(rides) {
  const timed = rides.filter((r) => r.duration_seconds > 0 && r.review_reason !== "unusual_duration");
  const total = lengthText(timed.reduce((sum, r) => sum + r.duration_seconds, 0));
  if (!total) return "";
  if (timed.length < rides.length) return `at least ${total}`;
  return timed.some((r) => r.is_guessed && !r.raw_exit_time) ? `about ${total}` : total;
}

/** The two stops, joined by the line that was ridden. */
function legHtml(r) {
  const isKnown = r.exit_stop && r.status !== "incomplete";
  const end = `<li class="${isKnown ? "" : "leg-none"}">${escapeHtml(capital(exitText(r, "No exit tap")))}</li>`;
  return `<ol class="leg ${isKnown ? "" : "leg-open"}"><li>${escapeHtml(stopText(r.entry_stop))}</li>${end}</ol>`;
}

function rideCardHtml(r) {
  const about = [rideTimes(r), lengthText(r.duration_seconds), r.is_guessed ? "guessed" : ""];
  return `
    <div class="ride-top">${badge(r)}<span>${escapeHtml(rideName(r))}</span></div>
    <p class="ride-when">${about.filter(Boolean).join(" · ")}</p>
    ${legHtml(r)}
    ${r.note ? `<p class="ride-note">${escapeHtml(r.note)}</p>` : ""}`;
}

/** Fills a part of the page again. The focus stays on the same ride or day, or moves to the button
 *  that took its place. */
function redraw(container, html) {
  const buttons = () => [...container.querySelectorAll("button")];
  const focused = buttons().indexOf(document.activeElement);
  const was = { ...document.activeElement?.dataset };
  container.innerHTML = html;
  if (focused < 0) return;
  const now = buttons();
  const isSame = (b) => ["action", "rideId", "date", "key"].every((name) => b.dataset[name] === was[name]);
  (now.find(isSame) || now[Math.min(focused, now.length - 1)] || $("main")).focus({ preventScroll: true });
}

/* ---------- Messages ---------- */

/** A short message at the bottom. While a dialog is open it has to sit inside: everything else is
 *  out of reach then. */
function showToast(message, { isBad = false, isBusy = false, action = null } = {}) {
  const el = $("toast");
  if (el.matches(":popover-open")) el.hidePopover();
  ([...document.querySelectorAll("dialog[open]")].at(-1) || document.body).append(el);
  el.className = `toast ${isBad ? "toast-bad" : ""} ${isBusy ? "is-busy" : ""}`;
  el.setAttribute("role", isBad ? "alert" : "status");
  el.replaceChildren();
  el.showPopover();

  // Screen readers announce what changes in a message that is already there.
  requestAnimationFrame(() => {
    el.innerHTML = `${isBusy ? icon("sync") : ""}<span>${escapeHtml(message)}</span>${action ? `<button type="button">${escapeHtml(action.label)}</button>` : ""}`;
    el.querySelector("button")?.addEventListener("click", () => {
      hideToast();
      try {
        action.run();
      } catch (err) {
        showError(err);
      }
    });
  });
  showToast.ms = isBusy ? 0 : isBad || action ? 9000 : 4500;
  startToastTimer();
}

function startToastTimer() {
  clearTimeout(showToast.timer);
  if (showToast.ms) showToast.timer = setTimeout(hideToast, showToast.ms);
}

function hideToast() {
  if ($("toast").matches(":popover-open")) $("toast").hidePopover();
}

const showError = (err) => showToast(err.message, { isBad: true });

/** Shows what is going on until the work is done. The work replaces the message with its own. */
async function whileBusy(btn, working, work) {
  btn.disabled = true;
  showToast(working, { isBusy: true });
  // Let the browser show that before the page is busy.
  await new Promise((resolve) => setTimeout(resolve, 30));
  try {
    await work();
  } catch (err) {
    showError(err);
  } finally {
    btn.disabled = false;
    if (document.activeElement === document.body) $("main").focus({ preventScroll: true });
  }
}

/** Something about a file went wrong. Stays until it is closed or the next file. */
function showImportNote(text, { needsOtherFile = false, importAnyway = null } = {}) {
  $("import-note-text").textContent = text;
  $("import-note").classList.toggle("hidden", !text);
  $("import-note-how-btn").classList.toggle("hidden", !needsOtherFile);
  $("import-anyway-btn").classList.toggle("hidden", !importAnyway);
  $("import-anyway-btn").onclick = importAnyway;
  if (!text) return;
  hideToast();
  window.scrollTo({ top: 0 });
}

/** Asks before something that cannot be undone. */
function askFirst(title, text, yes) {
  const dialog = $("confirm-modal");
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-yes-btn").textContent = yes;
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true });
  });
}

/* ---------- Saving ---------- */

/** Saves, redraws and says so, unless the page itself says it (""). Claims success only if the
 *  browser really stored the change. */
function commit(successMessage, options) {
  const saved = saveLedgerToStorage(state.ledger);
  if (state.ledger.saveError === "conflict") {
    state.ledger = loadLedgerFromStorage();
    renderAll();
    showToast("Your rides changed in another tab, so this change was not saved. Please try again.", { isBad: true });
    return;
  }
  renderAll();
  if (!saved) showToast("Not saved. See the warning at the top.", { isBad: true });
  else if (successMessage) showToast(successMessage, options);
}

function renderSaveWarning() {
  const { saveError, setAside } = state.ledger;
  let text = "";
  if (saveError === "storage") {
    text =
      "Your rides are not being saved: this browser is out of storage space or blocks it for this page. " +
      "Open the menu at the top right and save a backup before you close this page.";
  } else if (saveError === "unreadable") {
    text =
      "The rides saved in this browser could not be read. They were left untouched, so nothing new can be saved here.";
  } else if (setAside) {
    text =
      "The rides saved in this browser could not be read. They were set aside, not deleted, and this list starts empty.";
  }
  $("save-warning-text").textContent = text;
  $("save-warning-banner").classList.toggle("hidden", !text);
}

let persistenceRequested = false;

function requestPersistentStorage() {
  if (persistenceRequested) return;
  persistenceRequested = true;
  try {
    navigator.storage?.persist?.().catch?.(() => {});
  } catch {
    // Best-effort only; some browsers restrict or omit navigator.storage.
  }
}

function ownRideCount() {
  if (state.ledger.isSampleDataset) return 0;
  return state.ledger.rides.filter((r) => r.status !== "deleted").length;
}

/** An empty ledger that may replace the current save. Fill it first, then swap it in. */
function emptyReplacement() {
  return { ...createLedger(), revision: state.ledger.revision, saveError: state.ledger.saveError };
}

/** Starts over at the newest month, for another set of rides. */
function showNewestMonth() {
  state.month = null;
  state.routeFilter = null;
  state.askKey = null;
  state.askAt = 0;
  state.askEach.clear();
  state.areQuestionsOpen = false;
}

/* ---------- Timetable ---------- */

/** Gets one of the files that come with this page. */
async function loadFile(name, what) {
  const resp = await fetch(`./data/${name}`).catch(() => null);
  if (!resp?.ok) throw new Error(`${what} did not load. Check your connection and reload the page.`);
  return resp;
}

/** Loads the timetable once, however many parts of the page wait for it. */
function loadTimetable() {
  loadTimetable.result ??= readTimetable().catch((err) => {
    loadTimetable.result = null;
    throw err;
  });
  return loadTimetable.result;
}

async function readTimetable() {
  const bundle = await (await loadFile("bus_patterns.json", "The ETS timetable")).json();
  state.patterns = buildPatternsFromBundle(bundle);
  state.timetable = checkTimetableStatus(bundle);
  $("gtfs-badge").textContent = timetableDates(" – ") || state.timetable.feedVersion;
  return state.patterns;
}

const timetableDates = (between) =>
  [state.timetable.startDate, state.timetable.endDate].filter(Boolean).map(fullDate).join(between);

/** Says when the month has rides that are older or newer than the timetable. */
function renderTimetableCaveat() {
  const { timetable, ledger, rides } = state;
  const isOutside =
    timetable && !ledger.isSampleDataset && summarizeTimetableCoverage(rides, timetable).outOfRangeCount > 0;
  $("timetable-warning-banner").classList.toggle("hidden", !isOutside);
  $("timetable-warning-banner").textContent = isOutside
    ? `Routes are looked up in the ETS timetable of ${timetableDates(" to ")}. ` +
      `If a route was different in ${monthOnly(state.month)}, its name can be missing or wrong.`
    : "";
}

/* ---------- Files ---------- */

const isCsv = (f) => /\.csv$/i.test(f.name) || f.type.includes("csv") || f.type === "text/plain" || !f.type;

const howToLook = () =>
  window.matchMedia("(pointer: coarse)").matches
    ? "Tap a day to see its rides."
    : "Click a ride to see or change it.";

function describeImport(res) {
  const { addedCount: added, upgradedCount: updated, skippedCount: known } = res;
  const parts = [];
  if (added) parts.push(`${plural(added, "ride")} added`);
  if (updated) parts.push(`${plural(updated, "ride")} updated with ${updated === 1 ? "its" : "their"} exit`);
  if (known) parts.push(`${known} you already had`);
  return `${parts.join(", ")}.${added ? ` ${howToLook()}` : ""}`;
}

async function importFiles(fileList, { anyway = false } = {}) {
  const backup = [...fileList].find((f) => /\.json$/i.test(f.name));
  if (backup) {
    await openBackup(backup);
    return;
  }
  const files = [...fileList].filter(isCsv);
  showImportNote("");
  if (files.length === 0) {
    showImportNote("That is not a CSV file.", { needsOtherFile: true });
    return;
  }
  const isFirst = state.ledger.rides.length === 0;
  const name = files.length === 1 ? files[0].name : plural(files.length, "file");
  await whileBusy(isFirst ? $("hero-file-btn") : $("add-file-btn"), `Reading ${name}…`, async () => {
    try {
      const patterns = await loadTimetable();
      const texts = await Promise.all(files.map(async (f) => ({ name: f.name, text: await f.text() })));

      // A visitor's own file replaces the sample, but only once it has been read.
      const replacesSample = state.ledger.isSampleDataset && !isFirst;
      const target = replacesSample ? emptyReplacement() : state.ledger;
      const known = new Set(target.rides.map((r) => r.id));
      const res = ingestCsvFiles(target, texts, patterns, {
        allowTimeShift: anyway,
        source: "csv_upload",
        isSample: false,
      });

      if (res.status === "warning") {
        showImportNote(
          `Nothing was added. Every time in this file is an hour ${res.shiftMinutes > 0 ? "later" : "earlier"} than in the rides you have. ` +
            "myarc.ca sometimes gets this wrong, and each ride would then show twice. " +
            "Download the file again, or import it anyway if its times are right.",
          { importAnyway: () => importFiles(files, { anyway: true }) }
        );
        return;
      }
      $("parse-output-pre").textContent = res.summaryText;
      $("toggle-log-btn").classList.remove("hidden");
      if (res.addedCount + res.upgradedCount + res.skippedCount === 0) {
        showImportNote(`There are no rides in ${files.length === 1 ? name : "those files"}. Did you pick the right dates on myarc.ca?`);
        return;
      }

      state.ledger = target;
      if (known.size > 0) state.freshIds = new Set(target.rides.map((r) => r.id).filter((id) => !known.has(id)));
      if (res.addedCount > 0) showNewestMonth();
      requestPersistentStorage();
      commit(describeImport(res));
      if (known.size === 0) window.scrollTo({ top: 0 });
    } catch (err) {
      const isOtherFile = err.message.startsWith("This is not an Arc transaction export");
      const which = files.length === 1 ? name : "One of those files";
      showImportNote(isOtherFile ? `${which} is not from Arc.` : err.message, { needsOtherFile: isOtherFile });
    }
  });
}

async function readSample() {
  const [patterns, file] = await Promise.all([
    loadTimetable(),
    loadFile("sample_arc_export.csv", "The sample"),
  ]);
  const sample = emptyReplacement();
  ingestCsvFiles(sample, [{ name: "sample_arc_export.csv", text: await file.text() }], patterns, {
    source: "sample_data",
    isSample: true,
  });
  return sample;
}

async function showSample() {
  showImportNote("");
  await whileBusy($("try-sample-btn"), "Loading the sample…", async () => {
    state.ledger = await readSample();
    showNewestMonth();
    commit(howToLook());
    window.scrollTo({ top: 0 });
  });
}

function showHow() {
  $("how-body").replaceChildren($("how-list").cloneNode(true));
  $("how-body").firstElementChild.removeAttribute("id");
  $("how-modal").showModal();
}

/* ---------- Backup ---------- */

function download(blob, name) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

function saveBackup() {
  const json = exportBackup(state.ledger);
  const name = `arc_transit_backup_${todayInEdmonton()}.json`;
  download(new Blob([json], { type: "application/json;charset=utf-8" }), name);
  showToast(`Saved ${name}.`);
}

async function openBackup(file) {
  showImportNote("");
  try {
    const restored = restoreBackup(await file.text());
    const own = ownRideCount();
    if (
      own > 0 &&
      !(await askFirst(
        own === 1 ? "Replace your ride?" : `Replace your ${own} rides?`,
        `The backup holds ${plural(restored.rides.length, "ride")}. They take the place of the rides in this browser.`,
        "Replace my rides"
      ))
    ) {
      return;
    }
    const { revision, saveError } = state.ledger;
    state.ledger = { ...restored, revision, saveError };
    if (state.patterns.length > 0) refreshQueueAnalysis(state.ledger, state.patterns);
    showNewestMonth();
    if (!state.ledger.isSampleDataset) requestPersistentStorage();
    commit(`${plural(state.ledger.rides.length, "ride")} restored from the backup.`);
    window.scrollTo({ top: 0 });
  } catch (err) {
    showImportNote(err.message);
  }
}

async function deleteEverything() {
  const own = ownRideCount();
  if (
    own > 0 &&
    !(await askFirst(
      `Delete ${plural(own, "ride")}?`,
      "They exist only in this browser. Without a backup they cannot be brought back.",
      "Delete them"
    ))
  ) {
    return;
  }
  const cleared = clearLedgerStorage(state.ledger);
  $("toggle-log-btn").classList.add("hidden");
  startOver();
  if (cleared) showToast("All rides are deleted.");
  else showToast("This browser refused to delete its saved rides.", { isBad: true });
}

function leaveSample() {
  clearLedgerStorage(state.ledger);
  startOver();
}

/** Back to the first screen. The new object keeps an earlier Undo from reaching the next rides. */
function startOver() {
  state.ledger = { ...state.ledger };
  hideToast();
  showNewestMonth();
  showImportNote("");
  renderAll();
  window.scrollTo({ top: 0 });
  $("main").focus({ preventScroll: true });
}

/* ---------- First visit ---------- */

const PREVIEW_MONTH = [2026, 10];

/** The sample month on the first screen is drawn by the same code as a real one. */
async function renderPreview() {
  const [year, month] = PREVIEW_MONTH;
  const draw = (rides) => {
    state.preview = buildMonthCalendarPayloadFromRides(rides, year, month);
    $("preview-title").textContent = monthName(state.preview.month_key);
    $("preview-grid").innerHTML = calendarHtml(state.preview, { isPreview: true });
  };
  if (state.preview) return;
  draw([]);
  draw((await readSample()).rides.map(withGuess));
}

/* ---------- Whole page ---------- */

function renderAll() {
  const { ledger } = state;
  const hasRides = ledger.rides.length > 0;
  const isSample = ledger.isSampleDataset;
  $("landing-panel").classList.toggle("hidden", hasRides);
  $("workspace-section").classList.toggle("hidden", !hasRides);
  for (const el of document.querySelectorAll(".with-rides")) el.classList.toggle("hidden", !hasRides);
  for (const el of document.querySelectorAll(".own-only")) el.classList.toggle("hidden", isSample);
  for (const el of document.querySelectorAll(".sample-only")) el.classList.toggle("hidden", !isSample);
  $("topbar-note").textContent = isSample ? "Made-up sample rides" : "Saved in this browser only";
  $("add-file-btn").querySelector(".btn-label").textContent = isSample ? "Use my file" : "Add a file";
  renderSaveWarning();

  if (!hasRides) {
    document.title = "Arc Transit Portal: your Edmonton bus and train rides on a calendar";
    history.replaceState(null, "", location.pathname);
    renderPreview().catch(showError);
    return;
  }
  state.month ||= newestMonth();
  state.questions = listQuestions();
  pickQuestion();
  renderMonth();
  renderQueue();
  if ($("ride-modal").open) openRide(openedRide.id);
}

const newestMonth = () =>
  listMonths(state.ledger)[0]?.month || state.ledger.rides[0].start_time.slice(0, 7);

/** Reloading the page keeps the month and view, except that the newest month needs no address. */
function rememberPlace() {
  const month = state.month === newestMonth() ? "" : state.month;
  const view = state.view === "calendar" ? "" : `/${state.view}`;
  history.replaceState(null, "", month || view ? `#${month}${view}` : location.pathname);
}

/* ---------- Month ---------- */

function renderMonthPicker() {
  const months = listMonths(state.ledger);
  const known = new Map(months.map((m) => [m.month, m.total_rides]));
  if (!known.has(state.month)) known.set(state.month, 0);
  $("month-select").innerHTML = [...known]
    .sort(([a], [b]) => b.localeCompare(a))
    .map(
      ([month, rides]) =>
        `<option value="${escapeHtml(month)}" ${month === state.month ? "selected" : ""}>${monthName(month)} (${plural(rides, "ride")})</option>`
    )
    .join("");

  const name = monthName(state.month);
  $("cal-month-title").textContent = name;
  $("save-heading").textContent = `Download ${monthOnly(state.month)}`;
  document.title = `${name} · Arc Transit Portal`;

  const newest = newestMonth();
  $("prev-month-btn").disabled = state.month <= (months.at(-1)?.month || state.month);
  $("next-month-btn").disabled = state.month >= newest;
  $("this-month-btn").classList.toggle("hidden", state.month === newest);
  $("this-month-btn").textContent = `Back to ${monthOnly(newest)}`;
}

function showMonth(month) {
  state.month = month;
  renderMonth();
  markAsked();
}

function shiftMonth(step) {
  const [y, m] = state.month.split("-").map(Number);
  showMonth(new Date(Date.UTC(y, m - 1 + step, 15)).toISOString().slice(0, 7));
}

const isShown = (r) => !state.routeFilter || routeKey(r) === state.routeFilter;

/** The rides of a list by day, in the order of the list. */
function byDay(rides) {
  const days = new Map();
  for (const r of rides) {
    const day = r.start_time.slice(0, 10);
    days.set(day, [...(days.get(day) || []), r]);
  }
  return [...days];
}

function renderMonth() {
  const [year, month] = state.month.split("-").map(Number);
  state.calendar = buildMonthCalendarPayloadFromRides(state.ledger.rides.map(withGuess), year, month);
  state.colors = new Map(state.calendar.legend.map((item) => [routeKey(item), item.color]));
  state.rides = listRidesForMonth(state.ledger, state.month).map(withGuess);
  renderMonthPicker();
  renderStats();
  renderCalendar();
  renderRoutes();
  renderList();
  renderText();
  renderTimetableCaveat();
  if ($("day-modal").open) renderDay($("day-modal").dataset.date);
  rememberPlace();
}

function renderStats() {
  const rides = state.rides;
  const shown = rides.filter(isShown);
  const total = totalText(shown);
  const count = state.routeFilter
    ? `${shown.length} of ${plural(rides.length, "ride")}`
    : `${plural(rides.length, "ride")}<span class="wide-only"> on ${plural(byDay(rides).length, "day")}</span>`;
  $("cal-month-stats").innerHTML = rides.length
    ? `${count}${total ? `, ${total} on board` : ""}`
    : "No rides this month";

  const [route, direction] = (state.routeFilter || "").split("||");
  const chip = $("filter-chip");
  chip.classList.toggle("hidden", !state.routeFilter);
  chip.innerHTML = `${badge({ route, direction })}<span>${escapeHtml(hasRoute({ route }) ? directionText({ direction }) : "Not known yet")}</span>${icon("close")}`;
  chip.setAttribute("aria-label", `Showing only ${routeText({ route, direction })}. Show all routes`);
}

/* ---------- Calendar ---------- */

function chipHtml(r, { isPreview = false, order = 0 } = {}) {
  const [route, more] = !hasRoute(r)
    ? ["?", ""]
    : [shortRoute(r.route), r.route.slice(shortRoute(r.route).length)];
  const classes = [
    "chip",
    hasRoute(r) ? "" : "chip-unknown",
    isSuggested(r) ? "is-guess" : "",
    r.is_guessed ? "is-guessed" : "",
    isShown(r) ? "" : "is-dim",
    state.freshIds.has(r.id) ? "is-new" : "",
  ];
  const inside = `<span>${escapeHtml(route)}<span class="chip-more">${escapeHtml(more)}</span></span><span class="chip-time">${escapeHtml(r.time_label)}</span>`;
  const attributes = `class="${classes.filter(Boolean).join(" ")}" style="${fill(r)};--order:${order}" data-ride-id="${escapeHtml(r.id)}"`;
  if (isPreview) return `<span ${attributes}>${inside}</span>`;
  const label = `${routeText(r)}, ${rideTimes(r)}, ${r.entry_stop} to ${exitText(r, "an unknown stop")}${r.is_guessed ? ", guessed" : ""}`;
  return `<button type="button" tabindex="-1" ${attributes} data-action="open-ride" data-key="${escapeHtml(routeKey(r))}" aria-label="${escapeHtml(label)}">${inside}</button>`;
}

function calendarHtml({ weeks, days, month_key: month }, { isPreview = false } = {}) {
  const today = todayInEdmonton();
  const firstColumn = weeks[0].findIndex(Boolean) + 1;
  let order = 0;
  return weeks
    .flat()
    .filter(Boolean)
    .map((day) => {
      const date = `${month}-${String(day).padStart(2, "0")}`;
      const rides = days[day] || [];
      const kind = rides.length ? "day-ridden" : date > today ? "day-ahead" : "day-rest";
      const opener =
        rides.length && !isPreview
          ? `<button type="button" class="cover day-open" tabindex="-1" data-action="open-day" data-date="${date}" aria-label="${longDay(date)}, ${plural(rides.length, "ride")}"></button>`
          : "";
      const chips = rides.map((r) => chipHtml(r, { isPreview, order: order++ })).join("");
      return `
        <li class="day ${kind} ${date === today ? "day-today" : ""}" ${day === 1 ? `style="grid-column-start:${firstColumn}"` : ""}>
          ${opener}
          <time class="day-num" datetime="${date}">${day}</time>
          ${rides.length ? `<div class="day-rides">${chips}</div>` : ""}
        </li>`;
    })
    .join("");
}

function renderCalendar() {
  const grid = $("calendar-grid");
  grid.style.setProperty("--weeks", state.calendar.weeks.length);
  redraw(grid, calendarHtml(state.calendar));

  // One stop for the Tab key; the arrow keys move between days from there.
  const openers = [...grid.querySelectorAll(".day-open")];
  const start = openers.find((b) => b === document.activeElement || b.dataset.date === todayInEdmonton());
  if (openers.length) (start || openers.at(-1)).tabIndex = 0;

  if (state.freshIds.size) {
    state.freshIds = new Set();
    const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const first = grid.querySelector(".is-new");
    first?.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
  }
}

function moveToDay(e) {
  const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
  const from = e.target.closest(".day-open");
  if (!step || !from) return;
  e.preventDefault();
  const goal = shiftDate(from.dataset.date, step);
  const openers = [...$("calendar-grid").querySelectorAll(".day-open")];
  const to =
    step > 0
      ? openers.find((b) => b.dataset.date >= goal)
      : openers.findLast((b) => b.dataset.date <= goal);
  if (!to) return;
  from.tabIndex = -1;
  to.tabIndex = 0;
  to.focus();
}

function dimOtherRoutes(key) {
  for (const chip of $("calendar-grid").querySelectorAll(".chip")) {
    chip.classList.toggle("is-dim", Boolean(key) && chip.dataset.key !== key);
  }
}

/* The ride card that appears beside a bar under the mouse. */

function showTip(chip) {
  const found = findRide(Number(chip.dataset.rideId));
  if (!found) return;
  const ride = withGuess(found);
  const tip = $("ride-tip");
  tip.style.cssText = fill(ride);
  tip.innerHTML = rideCardHtml(ride);
  tip.classList.remove("hidden");

  const bar = chip.getBoundingClientRect();
  const box = tip.getBoundingClientRect();
  const gap = 8;
  const above = bar.top - box.height - gap;
  const x = Math.min(Math.max(12, bar.left), document.documentElement.clientWidth - box.width - 12);
  const y = above >= 8 ? above : bar.bottom + gap;
  tip.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
}

const hideTip = () => $("ride-tip").classList.add("hidden");

/* ---------- Routes beside the calendar ---------- */

function renderRoutes() {
  const counts = new Map(); // per direction, and per route
  for (const r of state.rides) {
    for (const key of [routeKey(r), r.route || NO_ROUTE]) counts.set(key, (counts.get(key) || 0) + 1);
  }
  const rows = state.calendar.legend
    .map((item) => ({ ...item, key: routeKey(item), rides: counts.get(routeKey(item)) || 0 }))
    .sort(
      (a, b) =>
        hasRoute(b) - hasRoute(a) || // rides without a route come last
        counts.get(b.route) - counts.get(a.route) ||
        a.route.localeCompare(b.route) || // both directions of a route stay together
        b.rides - a.rides ||
        a.label.localeCompare(b.label)
    );
  const most = Math.max(1, ...rows.map((item) => item.rides));

  const html = rows
    .map(
      (item) => `
        <button type="button" class="route-row" style="${fill(item)};--share:${Math.round((item.rides / most) * 100)}%"
          data-action="filter-route" data-key="${escapeHtml(item.key)}" aria-pressed="${state.routeFilter === item.key}"
          aria-label="${escapeHtml(`${routeText(item)}, ${plural(item.rides, "ride")}`)}">
          ${badge(item)}<span>${escapeHtml(hasRoute(item) ? directionText(item) : "Not known yet")}</span><span class="route-count">${item.rides}</span>
        </button>`
    )
    .join("");
  redraw($("calendar-legend"), html);
  $("shade-hint").classList.toggle("hidden", !rows.some((item, i) => item.route === rows[i + 1]?.route));
  $("guess-hint").classList.toggle("hidden", !state.rides.some((r) => r.is_guessed));
  $("routes-panel").classList.toggle("hidden", rows.length === 0);
}

function setRouteFilter(key) {
  state.routeFilter = key;
  dimOtherRoutes(key);
  renderStats();
  renderRoutes();
  renderList();
  renderText();
}

/* ---------- The month as a list and as text ---------- */

const STATUS_FLAGS = {
  needs_disambiguation: "Which route?",
  needs_review: "Check this",
  incomplete: "No exit tap",
};

function tripHtml(r) {
  const isGone = r.status === "deleted";
  const what = escapeHtml(`${routeText(r)}, ${plainDay(r.start_time)}, ${clock(r.start_time)}`);
  const flag = isGone ? "Deleted" : STATUS_FLAGS[r.status] || (r.is_guessed ? "Guessed" : "");
  const button = isGone
    ? `<button type="button" class="btn" data-action="restore-ride" data-ride-id="${escapeHtml(r.id)}" aria-label="Restore ${what}">Restore</button>`
    : `<button type="button" class="cover" data-action="open-ride" data-ride-id="${escapeHtml(r.id)}" aria-label="Change ${what}"></button>`;
  return `
    <li class="trip ${isGone ? "trip-gone" : ""}">
      <span class="trip-time">${clock(r.start_time)}${r.end_time ? `<span> – ${clock(r.end_time)}</span>` : ""}</span>
      ${badge(r)}
      <div class="trip-where">
        <strong>${escapeHtml(rideName(r))}</strong>
        ${flag ? `<span class="trip-flag ${STATUS_FLAGS[r.status] ? "trip-flag-ask" : ""}">${flag}</span>` : ""}
        <p>${escapeHtml(stopText(r.entry_stop))} <span>→ ${escapeHtml(exitText(r, "not recorded"))}</span></p>
        ${r.note ? `<p>Note: ${escapeHtml(r.note)}</p>` : ""}
      </div>
      <span class="trip-long">${lengthText(r.duration_seconds)}</span>
      ${button}
    </li>`;
}

function renderList() {
  const includeDeleted = $("show-deleted-toggle").checked;
  const all = listRidesForMonth(state.ledger, state.month, { includeDeleted }).map(withGuess);
  const shown = all.filter(isShown).reverse();
  $("table-count-label").textContent = `${plural(shown.length, "ride")}, newest first`;
  const html = byDay(shown)
    .map(([day, rides]) => {
      const total = totalText(rides.filter((r) => r.status !== "deleted"));
      return `
        <li class="trip-day">
          <h3>${longDay(day)}${total ? ` <span>${total}</span>` : ""}</h3>
          <ol>${rides.map(tripHtml).join("")}</ol>
        </li>`;
    })
    .join("");
  redraw($("rides-list"), html || `<li class="empty">No rides this month.</li>`);
}

function renderText() {
  const line = (r) => {
    const about = [r.is_guessed && "guessed", r.note].filter(Boolean).join(", ");
    return `${rideTimes(r)}: ${routeText(r)}, ${r.entry_stop} to ${exitText(r, "an unknown stop")}${about && ` (${about})`}`;
  };
  const rides = state.rides.filter(isShown).sort((a, b) => a.start_time.localeCompare(b.start_time));
  $("plain-text-output").textContent =
    byDay(rides)
      .map(([day, items]) => [longDay(day), ...items.map(line)].join("\n"))
      .join("\n\n") || "No rides this month.";
}

/* ---------- One day ---------- */

function renderDay(date) {
  const day = state.calendar.days[Number(date.slice(8))] || [];
  const rides = day.map((r) => findRide(r.id)).filter(Boolean).map(withGuess);
  const dialog = $("day-modal");
  if (!rides.length || !date.startsWith(state.calendar.month_key)) {
    dialog.close();
    return;
  }
  dialog.dataset.date = date;
  $("day-title").textContent = longDay(date);
  $("day-summary").textContent = [plural(rides.length, "ride"), totalText(rides)].filter(Boolean).join(", ");
  const html = rides
    .map(
      (r) => `
        <li class="day-ride" style="${fill(r)}">
          ${rideCardHtml(r)}
          <button type="button" class="cover" data-action="open-ride" data-ride-id="${escapeHtml(r.id)}" aria-label="${escapeHtml(`Change ${routeText(r)}, ${rideTimes(r)}`)}"></button>
        </li>`
    )
    .join("");
  redraw($("day-list"), html);
  if (!dialog.open) dialog.showModal();
}

/* ---------- Questions ---------- */

const WAITING = ["needs_disambiguation", "needs_review", "incomplete"];
const isWaiting = (r) => WAITING.includes(r.status);

/** The ride with this id: one that is loaded, or one of the example on the first screen. */
function findRide(id) {
  const { ledger, preview } = state;
  const rides = ledger.rides.length ? ledger.rides : Object.values(preview?.days || {}).flat();
  return rides.find((r) => r.id === id);
}

// Names that a card reader without a location sends instead of a stop.
const isPlaceholder = (stop) => !stop || /default location|^unknown/i.test(stop);

/** What to ask about a ride, and what kind of answer that needs. */
const QUESTIONS = {
  multiple_routes: () => ({ title: "Which route was it?", needs: "pick" }),
  no_matching_route: () => ({
    title: "Which route was it?",
    detail: "The timetable has no route between these stops.",
    needs: "route",
  }),
  missing_exit_tap: () => ({ title: "Where did you get off?", needs: "exit" }),
  missing_tap_fare: () => ({
    title: "Where did you get off?",
    detail: "Arc recorded a missing tap for this ride.",
    needs: "exit",
  }),
  suspicious_stop: (r) => ({
    title: isPlaceholder(r.entry_stop) ? "Where did you get on?" : "Where did you get off?",
    detail: "The card reader sent a placeholder name instead of the stop.",
    needs: isPlaceholder(r.entry_stop) ? "entry" : "exit",
  }),
  same_entry_exit: () => ({
    title: "Was this a ride?",
    detail: "You tapped on and off at the same stop.",
    needs: "ride",
  }),
  unusual_duration: (r) => ({
    title: "Are the times right?",
    detail:
      r.duration_seconds > 0
        ? `This ride would have taken ${lengthText(r.duration_seconds)}.`
        : "The exit tap is earlier than the entry tap.",
    needs: "times",
  }),
};

function questionFor(r) {
  if (routesToExit(r).length) {
    return {
      title: "Which route was it?",
      detail: "There is no exit tap. These routes go to where you probably got off.",
      needs: "exit",
    };
  }
  return Object.hasOwn(QUESTIONS, r.review_reason)
    ? QUESTIONS[r.review_reason](r)
    : { title: "Which route was it?", needs: "route" };
}

/** The routes that could have been taken to a guessed exit, if there are several. */
function routesToExit(r) {
  const routes = (r.status === "incomplete" && r.suggested_exit?.routes) || [];
  return routes.length > 1 ? routes : [];
}

/** Rides between the same stops that could have been the same routes are asked about together. */
function shareKey(r) {
  const routes = (r.candidate_routes || []).map(routeKey).sort();
  return JSON.stringify([normalizeStopName(r.entry_stop), normalizeStopName(r.exit_stop), ...routes]);
}

/** What to ask, in order: [{ key, rides }]. Most questions are about one ride. */
function listQuestions() {
  const questions = new Map();
  for (const r of listQueueRides(state.ledger)) {
    const isShared = r.review_reason === "multiple_routes" && !state.askEach.has(shareKey(r));
    const key = isShared ? shareKey(r) : String(r.id);
    questions.set(key, [...(questions.get(key) || []), r]);
  }
  return [...questions].map(([key, rides]) => ({ key, rides }));
}

function optionHtml(ride, { action, name, why, route = null, direction = null }) {
  const mark = route ? badge({ route, direction }) : "";
  return `
    <button type="button" class="option" data-action="${action}" data-ride-id="${escapeHtml(ride.id)}" data-route="${escapeHtml(route)}" data-direction="${escapeHtml(direction)}">
      ${mark}<span class="option-name">${escapeHtml(name)}</span>${why ? `<span class="option-why">${escapeHtml(why)}</span>` : ""}
    </button>`;
}

const times = (n) => (n === 1 ? "once" : `${n} times`);

function routeOptionHtml(ride, c) {
  const elsewhere = Number(/(\d+)× overall/.exec(c.reason || "")?.[1]) || 0;
  let why = "Runs between these stops";
  if (c.history_count) why = `You took it here ${times(c.history_count)}`;
  else if (elsewhere) why = `${capital(times(elsewhere))} from other stops`;
  return optionHtml(ride, {
    action: "pick-route",
    route: c.route,
    direction: c.direction,
    name: nameText(c.direction),
    why,
  });
}

/** One of several routes that could have been taken to a guessed exit. */
const routeToExitHtml = (ride, c) =>
  optionHtml(ride, {
    action: "pick-route-to-exit",
    route: c.route,
    direction: c.direction,
    name: nameText(c.direction),
    why: `To ${stopText(c.exit_stop)}${c.history_count ? `. You took it ${times(c.history_count)}` : ""}`,
  });

const EXIT_REASONS = {
  same_trip: "You got off there on the same trip before",
  next_boarding: "Your next ride began there",
  across_the_road: "Your next ride began across the road",
  past_rides: "Your usual ride from here",
};

/** The likely answers as buttons, best one first. */
function optionsHtml(r, needs) {
  if (needs === "pick") return (r.candidate_routes || []).map((c) => routeOptionHtml(r, c)).join("");
  if (needs === "times") return optionHtml(r, { action: "confirm-ride", name: "Yes, they are right" });
  if (needs === "ride") return optionHtml(r, { action: "delete-ride", name: "No, leave it out" });
  const exit = needs === "exit" && r.suggested_exit;
  if (!exit) return "";
  const routes = routesToExit(r);
  if (routes.length) return routes.map((c) => routeToExitHtml(r, c)).join("");
  const length = lengthText(exit.duration_seconds);
  return optionHtml(r, {
    action: "accept-exit",
    route: exit.route,
    direction: exit.direction,
    name: stopText(exit.exit_stop),
    why: [EXIT_REASONS[exit.method], length && `About ${length}`].filter(Boolean).join(". "),
  });
}

/** One field for what is missing, with the names from the timetable to pick from. */
function fieldHtml(r, needs, place, isFolded) {
  if (needs === "times") return "";
  const list = `${place}-names`;
  const input = (label, hint = "") =>
    `<label class="field">${label}<input name="answer" type="text" list="${list}" autocomplete="off" placeholder="${hint}" /></label>`;
  const stop = { entry: "Got on at", exit: "Got off at", ride: "Yes, and I got off at" };
  const isStop = needs in stop;
  const time =
    isStop && needs !== "entry" && !r.end_time
      ? `<label class="field field-clock">Time<input name="clock" type="text" inputmode="numeric" autocomplete="off" placeholder="Optional" /></label>`
      : "";
  return `
    <form class="ask-form ${isFolded ? "hidden" : ""}" data-ride-id="${escapeHtml(r.id)}" data-needs="${isStop ? (needs === "entry" ? "entry" : "exit") : "route"}" novalidate>
      ${isStop ? input(stop[needs]) : input("Route", "4 Capilano")}
      ${time}
      <button type="submit" class="btn">Save</button>
      <p class="field-error" role="alert"></p>
      <datalist id="${list}"></datalist>
    </form>`;
}

const linkHtml = (r, action, text, kind = "") =>
  `<button type="button" class="link ${kind}" data-action="${action}" data-ride-id="${escapeHtml(r.id)}">${text}</button>`;

function askHtml(rides, place) {
  const [r] = rides;
  const isShared = rides.length > 1;
  const { detail, needs } = questionFor(r);
  const options = optionsHtml(r, needs);
  // Where the likely answers are listed, the field for any other one waits behind a link.
  const other = options && { pick: "Another route", exit: "Another stop" }[needs];
  const details = needs === "times" ? "Change the times" : "More details";
  const when = isShared ? `${plural(rides.length, "ride")}, ${spanText(rides)}` : rideWhen(r);
  return `
    ${detail ? `<p>${escapeHtml(detail)}</p>` : ""}
    ${legHtml(r)}
    ${place === "card" ? `<p>${escapeHtml(when)}</p>` : ""}
    ${options ? `<div class="options">${options}</div>` : ""}
    ${fieldHtml(r, needs, place, Boolean(other))}
    <footer>
      ${other ? linkHtml(r, "type-answer", other) : linkHtml(r, "ride-details", details)}
      ${isShared ? linkHtml(r, "ask-each", "Ask one by one", "push") : needs === "ride" ? "" : linkHtml(r, "delete-ride", "Not a ride", "link-bad push")}
    </footer>`;
}

/** "Sep 3 to Nov 14", or one day. */
function spanText(rides) {
  const days = rides.map((r) => r.start_time).sort();
  return [...new Set([days[0], days.at(-1)].map(plainDay))].join(" to ");
}

/** Keeps the card on the same question. Once that is answered, the next one takes its place. */
function pickQuestion() {
  const { questions } = state;
  const at = questions.findIndex((q) => q.key === state.askKey);
  const isNext = at < 0 && state.askKey !== null;
  state.askAt = Math.max(0, Math.min(at < 0 ? state.askAt : at, questions.length - 1));
  state.askKey = questions[state.askAt]?.key ?? null;
  if (isNext) state.askedAt = performance.now();
}

/** The guesses that one click accepts: the likely ones first, then the rest. */
function nextToFill() {
  const likely = listGuessedRides(state.ledger, { onlyStrong: true });
  const rides = likely.length ? likely : listGuessedRides(state.ledger);
  const exits = countExits(rides);
  const kind = exits === rides.length ? "exit" : exits === 0 ? "route" : "answer";
  const rough = rides.length === 1 ? "1 rough guess" : `${rides.length} rough guesses`;
  const isLikely = likely.length > 0;
  return { rides, isLikely, label: `Fill in ${isLikely ? plural(rides.length, `likely ${kind}`) : rough}` };
}

const countExits = (rides) => rides.filter((r) => r.status === "incomplete").length;

function fillIn() {
  const { ledger, patterns, filled: before } = state;
  if (before && performance.now() - before.at < 600) return; // the second half of a double click
  const { rides } = nextToFill();
  const undo = acceptGuesses(ledger, rides, patterns);
  state.filled = { ledger, count: rides.length, undo, before, at: performance.now() };
  hideToast();
  commit(""); // the line above the calendar says it, next to its Undo
  $("undo-fill-btn").focus({ preventScroll: true });
}

/** Takes back the last click. An earlier one can be taken back after that. */
function undoFill() {
  const { undo: takeBack, before } = state.filled;
  const count = takeBack();
  state.filled = before;
  commit(`${plural(count, "ride")} back to how ${count === 1 ? "it was" : "they were"}.`);
  $("fill-btn").focus({ preventScroll: true });
}

function queueText() {
  const { questions } = state;
  const rides = questions.reduce((sum, q) => sum + q.rides.length, 0);
  if (!rides) return "Every ride has a route now";
  if (questions.length * 2 <= rides) return `${plural(questions.length, "question")} about ${rides} rides`;
  return rides === 1 ? "1 ride needs your answer" : `${rides} rides need your answer`;
}

/** The line above the calendar: what is unanswered, and the guesses that can fill it in. */
function renderQueueBar(isOpen) {
  if (state.filled?.ledger !== state.ledger) state.filled = null;
  const { questions, filled } = state;
  const { rides, isLikely, label } = nextToFill();
  const guessed = listGuessedRides(state.ledger);
  const basis = countExits(guessed) * 2 > guessed.length ? "where you got on next" : "your other rides";
  $("queue-bar").classList.toggle("hidden", !questions.length && !filled);
  $("queue-icon").setAttribute("href", questions.length ? "#i-ask" : "#i-check");
  $("queue-heading").textContent = queueText();

  $("fill-note").classList.toggle("hidden", !filled && !rides.length);
  $("fill-text").textContent = filled
    ? `Filled in ${filled.count}, marked as guessed.`
    : `Outlined rides are guesses, based on ${basis}.`;
  $("undo-fill-btn").classList.toggle("hidden", !filled);
  $("fill-btn").textContent = label;
  $("fill-btn").classList.toggle("btn-primary", isLikely);
  $("fill-btn").classList.toggle("hidden", !rides.length);

  $("queue-toggle-btn").textContent = isOpen ? "Close" : "Answer";
  $("queue-toggle-btn").setAttribute("aria-expanded", String(isOpen));
  $("queue-toggle-btn").classList.toggle("hidden", !questions.length);
}

function renderQueue() {
  const { questions, askAt } = state;
  const card = $("queue-list");
  const hadFocus = card.contains(document.activeElement);
  const isOpen = state.areQuestionsOpen && questions.length > 0;
  state.areQuestionsOpen = isOpen;

  renderQueueBar(isOpen);
  $("queue-section").classList.toggle("hidden", !isOpen);

  const rides = isOpen ? questions[askAt].rides : null;
  const arrow = (step, name, label) => `
      <button type="button" class="btn btn-quiet btn-icon" data-action="show-question" data-step="${step}"
        aria-label="${label}, ${askAt + 1 + step} of ${questions.length}" ${questions[askAt + step] ? "" : "disabled"}>${icon(name)}</button>`;
  const html = rides
    ? `
    <article class="ask" tabindex="-1" aria-label="${escapeHtml(questionFor(rides[0]).title)}">
      ${questions.length > 1 ? `<div class="pager"><span>${askAt + 1} of ${questions.length}</span>${arrow(-1, "prev", "Previous question")}${arrow(1, "next", "Next question")}</div>` : ""}
      <h4>${escapeHtml(questionFor(rides[0]).title)}</h4>
      ${askHtml(rides, "card")}
    </article>`
    : "";
  if (card.dataset.html !== html) {
    card.dataset.html = html; // what somebody is typing stays, unless the question changed
    card.innerHTML = html;
    if (hadFocus) (card.querySelector(".ask") || $("main")).focus({ preventScroll: true });
    fillNames(card);
  }
  markAsked();
}

const isOnCard = (el) => $("queue-list").contains(el);

/** The rides that a button or form is about: on the card, all that share the question. */
const ridesOf = (el) =>
  isOnCard(el) ? state.questions[state.askAt].rides : [findRide(Number(el.dataset.rideId))];

/** Outlines the bars that the card asks about. */
function markAsked() {
  const asked = state.areQuestionsOpen ? state.questions[state.askAt].rides.map((r) => r.id) : [];
  for (const chip of $("calendar-grid").querySelectorAll(".chip")) {
    chip.classList.toggle("is-asked", asked.includes(Number(chip.dataset.rideId)));
  }
}

/** Going through the questions takes the calendar along to a month they are about. */
function followQuestion() {
  const months = state.areQuestionsOpen
    ? state.questions[state.askAt].rides.map((r) => r.start_time.slice(0, 7))
    : [];
  if (months.length && !months.includes(state.month)) showMonth(months[0]);
}

function showQuestion(step) {
  state.askAt += step;
  state.askKey = state.questions[state.askAt].key;
  renderQueue();
  followQuestion();
}

/* ---------- Answers ---------- */

/** Stops where a ride can have begun or ended, and every route of its kind. While the timetable is
 *  missing, the names of the month on screen. */
function choicesFor(ride) {
  const isLrt = ride.service_type ? ride.service_type === "ETS LRT" : null;
  const fitting = state.patterns.filter((p) => isLrt === null || p.isLrt === isLrt);
  const routes = new Map(fitting.map((p) => [routeKey(p), { route: p.route, direction: p.direction }]));
  const found = {
    entry_stops: linkedStops(ride.exit_stop, fitting, { before: true }),
    exit_stops: linkedStops(ride.entry_stop, fitting),
    routes: [...routes.values()],
  };
  if (!found.entry_stops.length) found.entry_stops = [...new Set(state.rides.map((r) => r.entry_stop))];
  if (!found.exit_stops.length) found.exit_stops = [...new Set(state.rides.map((r) => r.exit_stop))];
  if (!found.routes.length) found.routes = state.calendar.legend.filter(hasRoute);
  return found;
}

const datalist = (names) =>
  names
    .filter(Boolean)
    .map((name) => `<option value="${escapeHtml(name)}"></option>`)
    .join("");

/** Fills the suggestions for the field of a question that is on screen. */
function fillNames(container) {
  const form = container.querySelector(".ask-form:not(.hidden)");
  if (!form) return;
  const names = choicesFor(findRide(Number(form.dataset.rideId)));
  const { needs } = form.dataset;
  form.querySelector("datalist").innerHTML = datalist(
    needs === "route" ? names.routes.map(routeText) : needs === "entry" ? names.entry_stops : names.exit_stops
  );
}

const isSame = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase();

/** A known spelling of the stop if there is one, otherwise what was typed. */
function readStop(text, known) {
  const ridden = state.rides.flatMap((r) => [r.entry_stop, r.exit_stop]).filter(Boolean);
  return [...known, ...ridden].find((stop) => isSame(stop, text)) || text.trim();
}

/** "4 Capilano", "capital century park" or just "4" when it only goes one way. */
function readRoute(text, known) {
  const typed = text.trim();
  if (!typed) throw new Error("Type the route, for example 4 Capilano.");
  const namesOf = (r) => [r.route, shortRoute(r.route)];
  const exact = known.find((r) =>
    namesOf(r).some((route) => [r.direction, nameText(r.direction)].some((d) => isSame(`${route} ${d}`, typed)))
  );
  if (exact) return { route: exact.route, direction: exact.direction };

  const ways = known.filter((r) => namesOf(r).some((route) => isSame(route, typed)));
  if (ways.length === 1) return { route: ways[0].route, direction: ways[0].direction };
  if (ways.length) throw new Error(`Which way? ${ways.map(routeText).join(" or ")}.`);
  // Not in the timetable. The first word is the route, the rest is where it was going.
  const [route, ...rest] = typed.split(/\s+/);
  return { route, direction: rest.join(" ") || null };
}

/** "8:05", "0805" or "8:05 pm" as "08:05". */
function readClock(text) {
  const [, h, m, half] = /^(\d{1,2})[:.]?(\d{2})\s*([ap]m)?$/i.exec(text.trim()) || [];
  const hour = half ? (Number(h) % 12) + (/p/i.test(half) ? 12 : 0) : Number(h);
  if (!m || hour > 23 || Number(m) > 59 || (half && Number(h) > 12)) {
    throw new Error("Write the time like 17:45.");
  }
  return `${String(hour).padStart(2, "0")}:${m}`;
}

/** The first time after getting on that the clock shows this. Rides can go past midnight. */
function endTime(start, clockTime) {
  const minuteOf = (time) => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));
  const minutes = (minuteOf(clockTime) - minuteOf(clock(start)) + 1440) % 1440;
  if (minutes > 360) throw new Error(`You got on at ${clock(start)}. Check the time you got off.`);
  const day = start.slice(0, 10);
  return `${clockTime < clock(start) ? shiftDate(day, 1) : day}T${clockTime}:00`;
}

/** How to put rides back the way they are now. */
function undo(rides) {
  const { ledger, askKey } = state;
  const before = structuredClone(rides);
  const wasAsked = isWaiting(before[0]);
  const run = () => {
    if (state.ledger !== ledger) {
      throw new Error("Your rides changed since then, so this cannot be undone any more.");
    }
    const isBack = wasAsked && !isWaiting(findRide(before[0].id));
    for (const ride of before) Object.assign(findRide(ride.id), ride);
    refreshQueueAnalysis(ledger, state.patterns);
    if (wasAsked) state.askKey = askKey;
    commit(isBack ? "Undone. The question is back." : "Undone.");
  };
  return { label: "Undo", run };
}

// What to say when an answer leads to another question about the same ride.
const NEXT_QUESTION = {
  multiple_routes: "Saved. Several routes go there, so pick yours.",
  no_matching_route: "Saved, but the timetable has no route between these stops.",
};

/** Saves a change to rides, shows what became of them, and offers to take it back. */
function change(rides, changes, { isFromCard = false } = {}) {
  const [ride] = rides;
  const isNote = !changes.status; // a note answers nothing
  const isAnswer = isWaiting(ride);
  const action = undo(rides);
  for (const { id } of rides) updateRide(state.ledger, id, changes, state.patterns);
  const stillAsks = !isNote && isWaiting(ride);
  if (stillAsks) {
    openedRide.inFull = false;
    state.askKey = isFromCard ? listQuestions().find((q) => q.rides.includes(ride)).key : state.askKey;
  } else {
    $("ride-modal").close();
  }

  const saved = rides.length > 1 ? `Saved ${rides.length} rides` : "Saved";
  let text = isAnswer || changes.route ? `${saved} as ${routeText(ride)}.` : "Ride saved.";
  if (stillAsks) text = NEXT_QUESTION[ride.review_reason] || "Saved. One more question about this ride.";
  if (isNote) text = "Note saved.";
  commit(text, { action });
  if (isFromCard) followQuestion();
}

function answerTyped(form) {
  const rides = ridesOf(form);
  const [ride] = rides;
  const { answer, clock: time } = form.elements;
  const { needs } = form.dataset;
  const names = choicesFor(ride);
  let changes;
  if (needs === "route") {
    changes = readRoute(answer.value, names.routes);
  } else {
    if (!answer.value.trim()) throw new Error("Type the name of the stop.");
    changes =
      needs === "entry"
        ? { entry_stop: readStop(answer.value, names.entry_stops) }
        : { exit_stop: readStop(answer.value, names.exit_stops) };
    if (time?.value.trim()) changes.end_time = endTime(ride.start_time, readClock(time.value));
  }
  change(rides, { ...changes, status: "confirmed" }, { isFromCard: isOnCard(form) });
}

function deleteRide(id, note = "") {
  const action = undo([findRide(id)]);
  $("ride-modal").close();
  softDeleteRide(state.ledger, id, note, state.patterns);
  commit("Ride deleted. Adding the same file again will not bring it back.", { action });
}

/* ---------- One ride ---------- */

const openedRide = { id: null, inFull: false, before: null };

const FORM = {
  route: "edit-route",
  entry_stop: "edit-entry-stop",
  exit_stop: "edit-exit-stop",
  date: "edit-date",
  start: "edit-start-clock",
  end: "edit-end-clock",
  note: "edit-note",
};

const formValues = () =>
  Object.fromEntries(Object.entries(FORM).map(([name, id]) => [name, $(id).value.trim()]));

const isFormChanged = () =>
  $("ride-modal").open &&
  !$("ride-edit-form").classList.contains("hidden") &&
  JSON.stringify(formValues()) !== JSON.stringify(openedRide.before);

/** Shows the question about a ride, or everything about it when nothing is asked or `inFull`. */
function openRide(id, { inFull = openedRide.id === id && openedRide.inFull } = {}) {
  const ride = findRide(id);
  const dialog = $("ride-modal");
  if (!ride) {
    dialog.close();
    return;
  }
  Object.assign(openedRide, { id, inFull });
  const asks = isWaiting(ride) && !inFull;
  const title = asks ? questionFor(ride).title : rideName(ride);
  $("modal-title").innerHTML = `${asks ? "" : badge(ride)}<span>${escapeHtml(title)}</span>`;
  $("modal-when").textContent = rideWhen(ride);
  $("modal-question").classList.toggle("hidden", !asks);
  $("modal-question").innerHTML = asks ? askHtml([ride], "dialog") : "";
  $("ride-edit-form").classList.toggle("hidden", asks);
  if (asks) fillNames($("modal-question"));
  else fillForm(ride);
  if (!dialog.open) dialog.showModal();
}

function fillForm(ride) {
  const values = {
    route: hasRoute(ride) ? routeText(ride) : "",
    entry_stop: ride.entry_stop || "",
    exit_stop: ride.exit_stop || "",
    date: ride.start_time.slice(0, 10),
    start: clock(ride.start_time),
    end: clock(ride.end_time),
    note: ride.note || "",
  };
  for (const [name, id] of Object.entries(FORM)) $(id).value = values[name];
  openedRide.before = formValues();

  const tap = (stop, time) =>
    stop ? `${stop}, ${plainDay(time)} at ${clock(time)}` : "no tap";
  $("modal-raw-provenance").textContent =
    `On: ${tap(ride.raw_entry_stop, ride.raw_entry_time)}. Off: ${tap(ride.raw_exit_stop, ride.raw_exit_time)}.`;
  $("modal-error").classList.add("hidden");
  const names = choicesFor(ride);
  $("known-routes").innerHTML = datalist(names.routes.map(routeText));
  $("known-entry-stops").innerHTML = datalist(names.entry_stops);
  $("known-exit-stops").innerHTML = datalist(names.exit_stops);
}

/** Sends only what was changed, so that the rest stays as it is. */
function saveForm() {
  const ride = findRide(openedRide.id);
  const now = formValues();
  const isChanged = (...names) => names.some((name) => now[name] !== openedRide.before[name]);
  const names = choicesFor(ride);
  const changes = {};
  if (isChanged("route")) {
    Object.assign(changes, now.route ? readRoute(now.route, names.routes) : { route: null, direction: null });
  }
  if (isChanged("entry_stop")) changes.entry_stop = readStop(now.entry_stop, names.entry_stops);
  if (isChanged("exit_stop")) changes.exit_stop = readStop(now.exit_stop, names.exit_stops) || null;
  if (isChanged("date", "start")) {
    if (!now.date) throw new Error("Pick the day of the ride.");
    changes.start_time = `${now.date}T${readClock(now.start)}:00`;
  }
  if (isChanged("date", "start", "end")) {
    changes.end_time = now.end ? endTime(changes.start_time || ride.start_time, readClock(now.end)) : null;
  }
  if (Object.keys(changes).length) changes.status = "confirmed";
  if (isChanged("note")) changes.note = now.note;
  if (Object.keys(changes).length) change([ride], changes);
  else $("ride-modal").close();
}

/* ---------- Actions ---------- */

/** Each may throw an Error written for the user when it makes no sense for that ride. */
const ACTIONS = {
  "open-day": (el) => renderDay(el.dataset.date),
  "open-ride": (el, id) => openRide(id, { inFull: false }),
  "ride-details": (el, id) => openRide(id, { inFull: true }),
  "filter-route": (el) => setRouteFilter(state.routeFilter === el.dataset.key ? null : el.dataset.key),
  "show-question": (el) => showQuestion(Number(el.dataset.step)),
  "ask-each": (el, id) => {
    state.askEach.add(state.askKey);
    state.askKey = String(id);
    state.questions = listQuestions();
    pickQuestion();
    renderQueue();
    followQuestion();
  },
  "type-answer": (el, id) => {
    const box = el.closest(".ask, .ask-body");
    box.querySelector(".ask-form").classList.remove("hidden");
    box.querySelector("[name=answer]").focus();
    if (ridesOf(el).length > 1) el.remove();
    else el.outerHTML = linkHtml(findRide(id), "ride-details", "More details");
    fillNames(box);
  },
  "pick-route": (el) => {
    const { route, direction } = el.dataset;
    change(ridesOf(el), { route, direction, status: "confirmed" }, { isFromCard: isOnCard(el) });
  },
  "pick-route-to-exit": (el, id) => {
    const { route, direction } = el.dataset;
    const { suggested_exit: guess } = findRide(id);
    const { exit_stop } = guess.routes.find((c) => routeKey(c) === routeKey({ route, direction }));
    const end_time = exit_stop === guess.exit_stop ? guess.end_time : null;
    const answer = { route, direction, exit_stop, end_time, status: "confirmed" };
    change([findRide(id)], answer, { isFromCard: isOnCard(el) });
  },
  "confirm-ride": (el) => change(ridesOf(el), { status: "confirmed" }, { isFromCard: isOnCard(el) }),
  "accept-exit": (el, id) => {
    const action = undo([findRide(id)]);
    const ride = applyExitSuggestion(state.ledger, id, state.patterns);
    $("ride-modal").close();
    commit(`Saved with ${ride.exit_stop} as a guess.`, { action });
    if (isOnCard(el)) followQuestion();
  },
  "delete-ride": (el, id) => {
    const isFromCard = isOnCard(el);
    deleteRide(id);
    if (isFromCard) followQuestion();
  },
  "restore-ride": (el, id) => {
    restoreRide(state.ledger, id, state.patterns);
    commit("Ride restored.");
  },
};

document.addEventListener("click", (e) => {
  const el = e.target.closest("[data-action]");
  if (!el) return;
  const isAnswer = isOnCard(el) && el.dataset.action !== "show-question";
  if (isAnswer && performance.now() - state.askedAt < 400) return;
  hideTip();
  try {
    ACTIONS[el.dataset.action](el, Number(el.dataset.rideId));
  } catch (err) {
    showError(err);
  }
});

document.addEventListener("submit", (e) => {
  const form = e.target.closest(".ask-form");
  if (!form) return;
  e.preventDefault();
  form.querySelector(".field-error").textContent = "";
  try {
    answerTyped(form);
  } catch (err) {
    form.querySelector(".field-error").textContent = err.message;
  }
});

/* ---------- Tabs ---------- */

const tabs = () => [...document.querySelectorAll(".tab-btn")];

function showView(view) {
  state.view = view;
  for (const tab of tabs()) {
    const isActive = tab.dataset.view === view;
    tab.setAttribute("aria-selected", String(isActive));
    tab.tabIndex = isActive ? 0 : -1;
    $(`view-${tab.dataset.view}`).classList.toggle("hidden", !isActive);
  }
}

/* ---------- Events: files ---------- */

const pickFile = () => $("file-input").click();
for (const id of ["hero-file-btn", "add-file-btn"]) $(id).addEventListener("click", pickFile);
$("file-input").addEventListener("change", async (e) => {
  await importFiles(e.target.files);
  e.target.value = "";
});
// Somebody who closes the file window without a file may not have one yet.
$("file-input").addEventListener("cancel", () => {
  if (ownRideCount() === 0) showToast("No Arc file yet?", { action: { label: "Where to get it", run: showHow } });
});
for (const id of ["restore-btn", "hero-restore-btn"]) {
  $(id).addEventListener("click", () => $("restore-file-input").click());
}
$("restore-file-input").addEventListener("change", async (e) => {
  if (e.target.files[0]) await openBackup(e.target.files[0]);
  e.target.value = "";
});

// A file can be dropped anywhere on the page.
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
const showDropHint = (isVisible) => $("drop-hint").classList.toggle("hidden", !isVisible);
window.addEventListener("dragover", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  showDropHint(true);
});
window.addEventListener("dragleave", (e) => {
  if (!e.relatedTarget) showDropHint(false);
});
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  showDropHint(false);
  importFiles(e.dataTransfer.files);
});

/* ---------- Events: menu and messages ---------- */

for (const [type, listener] of [
  ["pointerenter", () => clearTimeout(showToast.timer)],
  ["focusin", () => clearTimeout(showToast.timer)],
  ["pointerleave", startToastTimer],
  ["focusout", startToastTimer],
]) {
  $("toast").addEventListener(type, listener);
}

$("try-sample-btn").addEventListener("click", showSample);
$("leave-sample-btn").addEventListener("click", leaveSample);
$("backup-btn").addEventListener("click", saveBackup);
$("clear-data-btn").addEventListener("click", deleteEverything);
$("toggle-log-btn").addEventListener("click", () => $("parse-output-box").showModal());
for (const id of ["how-btn", "import-note-how-btn"]) $(id).addEventListener("click", showHow);
$("import-note-close").addEventListener("click", () => showImportNote(""));
$("more-menu").addEventListener("click", (e) => {
  if (e.target.closest("button")) $("more-menu").hidePopover();
});

$("fill-btn").addEventListener("click", fillIn);
$("undo-fill-btn").addEventListener("click", undoFill);
$("queue-toggle-btn").addEventListener("click", () => {
  state.areQuestionsOpen = !state.areQuestionsOpen;
  renderQueue();
  followQuestion();
  $("queue-list").querySelector(".ask")?.focus();
});

/* ---------- Events: month and views ---------- */

$("month-select").addEventListener("change", (e) => showMonth(e.target.value));
$("prev-month-btn").addEventListener("click", () => shiftMonth(-1));
$("next-month-btn").addEventListener("click", () => shiftMonth(1));
$("this-month-btn").addEventListener("click", () => showMonth(newestMonth()));
$("filter-chip").addEventListener("click", () => setRouteFilter(null));
$("show-deleted-toggle").addEventListener("change", renderList);

for (const tab of tabs()) {
  tab.addEventListener("click", () => {
    showView(tab.dataset.view);
    rememberPlace();
  });
  tab.addEventListener("keydown", (e) => {
    const all = tabs();
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    const next = { Home: all[0], End: all.at(-1) }[e.key] || (step && all.at((all.indexOf(tab) + step) % all.length));
    if (!next) return;
    e.preventDefault();
    next.focus();
    next.click();
  });
}

$("calendar-grid").addEventListener("keydown", moveToDay);
for (const id of ["calendar-grid", "preview-grid"]) {
  $(id).addEventListener("pointerover", (e) => {
    const chip = e.pointerType === "mouse" && e.target.closest(".chip");
    if (chip) showTip(chip);
    else hideTip();
  });
  $(id).addEventListener("pointerleave", hideTip);
}
window.addEventListener("scroll", hideTip, { passive: true });

$("calendar-legend").addEventListener("pointerover", (e) => {
  const row = e.pointerType === "mouse" && e.target.closest(".route-row");
  if (row) dimOtherRoutes(row.dataset.key);
});
$("calendar-legend").addEventListener("pointerleave", () => dimOtherRoutes(state.routeFilter));

/* ---------- Events: saving a month ---------- */

$("copy-text-btn").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("plain-text-output").textContent);
    showToast("Copied.");
  } catch {
    showToast("The browser did not allow copying. Select the text and copy it yourself.", { isBad: true });
  }
});

/** Downloads hold only what is certain or accepted. */
function saved(name) {
  const hasGuesses = state.rides.some(isSuggested);
  showToast(`Saved ${name}.${hasGuesses ? " Guesses you have not accepted are not in it." : ""}`);
}

const DOWNLOADS = {
  png: (btn, name) =>
    whileBusy(btn, "Drawing the picture…", async () => {
      const [year, month] = state.month.split("-").map(Number);
      const calendar = buildMonthCalendarPayloadFromRides(state.ledger.rides, year, month);
      download(await renderCalendarPngBlob(calendar), name);
      saved(name);
    }),
  csv: (btn, name) => {
    const rides = listRidesForMonth(state.ledger, state.month);
    download(new Blob([ridesToCsvString(rides)], { type: "text/csv;charset=utf-8" }), name);
    saved(name);
  },
};
for (const btn of document.querySelectorAll("[data-download]")) {
  const { download: kind } = btn.dataset;
  btn.addEventListener("click", () => DOWNLOADS[kind](btn, `${state.month.replace("-", "_")}.${kind}`));
}

/* ---------- Events: dialogs ---------- */

for (const dialog of document.querySelectorAll("dialog")) {
  // A click outside closes, unless it began inside or would throw away an edit.
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", (e) => {
    pressedOutside = e.target === dialog;
  });
  dialog.addEventListener("click", (e) => {
    const outside = e.target === dialog && pressedOutside;
    if (e.target.closest("[data-close]") || (outside && !(dialog.id === "ride-modal" && isFormChanged()))) {
      dialog.close();
    }
  });
  // A message in a dialog that closes goes on in the page.
  dialog.addEventListener("close", () => {
    const toast = $("toast");
    if (!dialog.contains(toast)) return;
    const wasOpen = toast.matches(":popover-open");
    document.body.append(toast);
    if (wasOpen) toast.showPopover();
  });
}

$("confirm-yes-btn").addEventListener("click", () => $("confirm-modal").close("yes"));

$("ride-edit-form").addEventListener("submit", (e) => {
  e.preventDefault();
  try {
    saveForm();
  } catch (err) {
    $("modal-error").textContent = err.message;
    $("modal-error").classList.remove("hidden");
  }
});

$("modal-delete-btn").addEventListener("click", () => deleteRide(openedRide.id, $("edit-note").value.trim()));

// Another tab changed the rides: show its version now instead of colliding with it on the next save.
window.addEventListener("storage", (e) => {
  if (e.key !== null && e.key !== STORAGE_KEY) return;
  if ($("ride-modal").open) {
    $("ride-modal").close();
    showToast("Your rides changed in another tab. Please make this edit again.", { isBad: true });
  }
  state.ledger = loadLedgerFromStorage();
  renderAll();
});

/* ---------- Start ---------- */

async function bootstrap() {
  state.ledger = loadLedgerFromStorage();
  const place = /^#(\d{4}-(?:0[1-9]|1[0-2]))?\/?(table|text)?$/.exec(location.hash);
  if (state.ledger.rides.length > 0) {
    state.month = place?.[1] || null;
    if (place?.[2]) showView(place[2]);
  }
  renderAll();
  try {
    await loadTimetable();
    if (state.ledger.rides.length > 0) {
      refreshQueueAnalysis(state.ledger, state.patterns);
      renderAll();
    }
  } catch (err) {
    $("gtfs-badge").textContent = "Did not load";
    showError(err);
  }
}

bootstrap();
