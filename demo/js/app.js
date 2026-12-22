/**
 * Arc Transit Portal — Public Zero-Login Client-Side Application Controller.
 * Everything runs locally in the visitor's browser (GitHub Pages compatible, zero server calls).
 */

import {
  buildMonthCalendarPayloadFromRides,
  renderCalendarPngBlob,
  textLuminance,
} from "./calendar.js";
import {
  STORAGE_KEY,
  applyExitSuggestion,
  clearLedgerStorage,
  createLedger,
  disambiguateRide,
  exportBackup,
  formatDurationShort,
  formatRideLine,
  ingestCsvFiles,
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
  summarizeTimetableCoverage,
} from "./transit.js";

const uiState = {
  patterns: [],
  feedVersion: null,
  timetableStatus: null,
  ledger: createLedger(),
  selectedMonth: null,
  activeView: "calendar",
  routeFilter: null,
  hasParseLog: false,
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 3800);
}

const plural = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;

function ownRideCount() {
  if (uiState.ledger.isSampleDataset) return 0;
  return uiState.ledger.rides.filter((r) => r.status !== "deleted").length;
}

/** An empty ledger that may replace the current save. Fill it first, then swap it in. */
function emptyReplacement() {
  return { ...createLedger(), revision: uiState.ledger.revision, saveError: uiState.ledger.saveError };
}

/** Saves and redraws. Claims success only if the browser really stored the change. */
function commit(successMessage) {
  const saved = saveLedgerToStorage(uiState.ledger);
  if (uiState.ledger.saveError === "conflict") {
    uiState.ledger = loadLedgerFromStorage();
    renderAll();
    showToast("Your rides changed in another tab, so this change was not saved. Please try again.");
    return;
  }
  renderAll();
  showToast(saved ? successMessage : "Not saved. See the warning above.");
}

function renderSaveWarning() {
  const { saveError, setAside } = uiState.ledger;
  let text = "";
  if (saveError === "storage") {
    text =
      "Your rides are not being saved: this browser is out of storage space or blocks it for this site. " +
      'Click "Back up" to save a JSON copy before you close this page.';
  } else if (saveError === "unreadable") {
    text =
      "The rides saved in this browser could not be read. They were left untouched, so nothing new can be saved here.";
  } else if (setAside) {
    text =
      "The rides saved in this browser could not be read. They were set aside, not deleted, and this list starts empty.";
  }
  $("save-warning-banner").textContent = text;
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

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function syncOptionCheckboxes(sourcePrefix) {
  const pairs = [
    ["opt-infer-missing", "opt-infer-missing-compact"],
    ["opt-auto-pick", "opt-auto-pick-compact"],
    ["opt-allow-shift", "opt-allow-shift-compact"],
  ];
  for (const [heroId, compactId] of pairs) {
    if (sourcePrefix === "compact") {
      $(heroId).checked = $(compactId).checked;
    } else {
      $(compactId).checked = $(heroId).checked;
    }
  }
}

function getImportOptions() {
  return {
    inferMissingTaps: $("opt-infer-missing").checked,
    autoPickFirst: $("opt-auto-pick").checked,
    allowTimeShift: $("opt-allow-shift").checked,
  };
}

function renderTimetableWarning() {
  const banner = $("timetable-warning-banner");
  if (!banner) return;
  const parts = [];
  if (uiState.timetableStatus?.warningText) {
    parts.push(uiState.timetableStatus.warningText);
  }
  if (uiState.timetableStatus && !uiState.ledger.isSampleDataset) {
    const coverage = summarizeTimetableCoverage(uiState.ledger.rides, uiState.timetableStatus);
    if (coverage.warningText) {
      parts.push(coverage.warningText);
    }
  }
  const text = parts.join(" ");
  banner.textContent = text;
  banner.classList.toggle("hidden", !text);
}

async function ensurePatternsLoaded() {
  if (uiState.patterns.length > 0) return uiState.patterns;
  const resp = await fetch("./data/bus_patterns.json");
  if (!resp.ok) {
    throw new Error(`Could not load ETS GTFS patterns (${resp.status}).`);
  }
  const bundle = await resp.json();
  uiState.patterns = buildPatternsFromBundle(bundle);
  uiState.timetableStatus = checkTimetableStatus(bundle);
  uiState.feedVersion = uiState.timetableStatus.feedVersion;
  const expiryLabel = uiState.timetableStatus.isExpired
    ? ` · expired ${uiState.timetableStatus.endDate}`
    : "";
  $("gtfs-badge").textContent =
    `ETS GTFS ${uiState.feedVersion} · ${uiState.patterns.length} patterns${expiryLabel}`;
  renderTimetableWarning();
  return uiState.patterns;
}

async function handleUploadedFiles(fileList) {
  const files = Array.from(fileList || []).filter(
    (f) => f && (f.name.toLowerCase().endsWith(".csv") || f.type.includes("csv") || f.type === "text/plain" || f.type === "")
  );
  if (files.length === 0) {
    showToast("Please select one or more Arc .csv files.");
    return;
  }

  $("shift-warning-banner").classList.add("hidden");
  try {
    const patterns = await ensurePatternsLoaded();
    const texts = await Promise.all(
      files.map(async (f) => ({ name: f.name, text: await f.text() }))
    );

    // A visitor's own CSVs replace the synthetic sample, but only once they have been read.
    const replacesSample = uiState.ledger.isSampleDataset && uiState.ledger.rides.length > 0;
    const target = replacesSample ? emptyReplacement() : uiState.ledger;
    const res = ingestCsvFiles(target, texts, patterns, {
      ...getImportOptions(),
      source: "csv_upload",
      isSample: false,
    });

    if (res.status === "warning") {
      $("shift-warning-banner").textContent = res.errorMessage || res.summaryText;
      $("shift-warning-banner").classList.remove("hidden");
      showToast("Blocked shifted CSV export (±60m check).");
      return;
    }

    showParseLog(
      `Processed ${plural(files.length, "CSV")} (${res.addedCount} new, ${res.upgradedCount} upgraded, ${res.skippedCount} skipped)`,
      res.summaryText,
      false
    );
    if (res.addedCount + res.upgradedCount + res.skippedCount === 0) {
      showToast("No rides found in that file. Nothing was changed.");
      return;
    }

    uiState.ledger = target;
    if (replacesSample) {
      uiState.selectedMonth = null;
      uiState.routeFilter = null;
    }

    requestPersistentStorage();

    if (replacesSample) {
      commit(`Replaced sample data with ${plural(res.addedCount, "ride")} from your CSV.`);
    } else if (res.upgradedCount > 0) {
      commit(`Added ${res.addedCount}, upgraded ${plural(res.upgradedCount, "in-progress ride")}.`);
    } else if (res.addedCount > 0) {
      commit(`Loaded ${plural(res.addedCount, "new ride")} (${res.skippedCount} duplicates skipped).`);
    } else {
      commit(`All ${plural(res.skippedCount, "ride")} already in browser (edits preserved).`);
    }
  } catch (err) {
    showToast(err.message || "Failed to parse CSV.");
  } finally {
    $("file-input").value = "";
  }
}

async function loadSampleDataset() {
  const own = ownRideCount();
  if (
    own > 0 &&
    !window.confirm(
      `Replace your ${plural(own, "saved ride")} with sample data? Your rides exist only in this browser and cannot be recovered.`
    )
  ) {
    return;
  }

  const btns = [$("try-sample-btn"), $("reload-sample-btn")];
  for (const b of btns) if (b) b.disabled = true;
  $("shift-warning-banner").classList.add("hidden");

  try {
    const [patterns, csvResp] = await Promise.all([
      ensurePatternsLoaded(),
      fetch("./data/sample_arc_export.csv"),
    ]);
    if (!csvResp.ok) {
      throw new Error(`Could not load sample dataset (${csvResp.status}).`);
    }
    const csvText = await csvResp.text();

    const sample = emptyReplacement();
    const res = ingestCsvFiles(
      sample,
      [{ name: "sample_arc_export.csv", text: csvText }],
      patterns,
      {
        autoPickFirst: false,
        allowTimeShift: false,
        inferMissingTaps: false,
        source: "sample_data",
        isSample: true,
      }
    );

    uiState.ledger = sample;
    uiState.selectedMonth = null;
    uiState.routeFilter = null;
    showParseLog(
      `Loaded synthetic sample dataset (${res.addedCount} rides across Oct–Nov 2025)`,
      res.summaryText,
      false
    );
    commit(`Loaded ${res.addedCount} synthetic sample rides — ${res.disambiguateCount + res.reviewCount} items ready in review queue.`);
  } catch (err) {
    showToast(err.message || "Could not load sample data.");
  } finally {
    for (const b of btns) if (b) b.disabled = false;
  }
}

function showParseLog(title, text, autoOpen = false) {
  uiState.hasParseLog = true;
  $("parse-output-title").textContent = title;
  $("parse-output-pre").textContent = text;
  $("toggle-log-btn").classList.remove("hidden");
  $("parse-output-box").classList.toggle("hidden", !autoOpen);
}

function renderAll() {
  const activeCount = uiState.ledger.rides.filter((r) => r.status !== "deleted").length;
  const hasAnyRides = uiState.ledger.rides.length > 0;

  // Toggle full hero vs compact top bar
  $("hero-view").classList.toggle("hidden", hasAnyRides);
  $("landing-panel").classList.toggle("hero-panel", !hasAnyRides);
  $("compact-upload-view").classList.toggle("hidden", !hasAnyRides);
  if (!hasAnyRides) {
    $("compact-options-drawer").classList.add("hidden");
  }
  $("sample-dataset-badge").classList.toggle(
    "hidden",
    !hasAnyRides || !uiState.ledger.isSampleDataset
  );

  if (activeCount > 0) {
    const label = uiState.ledger.isSampleDataset ? "synthetic sample rides" : "rides saved in browser";
    $("topbar-meta").textContent = `${activeCount} ${label} · America/Edmonton`;
  } else {
    $("topbar-meta").textContent = "Edmonton Arc Card & ETS GTFS Trip Reconstructor";
  }

  renderTimetableWarning();
  renderSaveWarning();
  renderQueue();

  const months = listMonths(uiState.ledger);
  if (activeCount === 0 && !uiState.ledger.rides.some((r) => r.status === "deleted")) {
    $("workspace-section").classList.add("hidden");
    return;
  }
  $("workspace-section").classList.remove("hidden");

  if (!uiState.selectedMonth || !months.some((m) => m.month === uiState.selectedMonth)) {
    const fallbackMonth =
      months[0]?.month ||
      uiState.ledger.rides[0]?.start_time?.slice(0, 7) ||
      "2025-11";
    uiState.selectedMonth = fallbackMonth;
  }

  renderMonthSelector(months);
  renderSelectedMonth();
}

function renderQueue() {
  const queue = listQueueRides(uiState.ledger);
  const section = $("queue-section");
  const list = $("queue-list");
  $("queue-count-badge").textContent = String(queue.length);

  if (queue.length === 0) {
    section.classList.add("hidden");
    list.innerHTML = "";
    return;
  }
  section.classList.remove("hidden");

  list.innerHTML = queue
    .map((r) => {
      const startLabel = (r.start_time || "").replace("T", " ").slice(0, 16);
      const endLabel = r.end_time ? r.end_time.slice(11, 16) : "No exit tap";
      const durLabel = formatDurationShort(r.duration_seconds);
      const exitLabel = r.exit_stop || "Unknown exit";
      const reasonText = (r.review_reason || r.status).replaceAll("_", " ");

      let bodyHtml = "";
      if (r.status === "needs_disambiguation" && r.candidate_routes?.length) {
        bodyHtml = `
          <div class="candidate-grid">
            ${r.candidate_routes
              .map(
                (c, idx) => `
              <button type="button" class="candidate-btn ${idx === 0 ? "top-pick" : ""}"
                data-action="pick-route" data-ride-id="${escapeHtml(r.id)}"
                data-route="${escapeHtml(c.route)}" data-dir="${escapeHtml(c.direction)}">
                <span class="candidate-title">${escapeHtml(c.route)} (${escapeHtml(c.direction)})</span>
                <span class="candidate-sub">${escapeHtml(c.reason || "Schedule match")}</span>
              </button>`
              )
              .join("")}
          </div>`;
      } else if (r.status === "incomplete" && r.suggested_exit) {
        const s = r.suggested_exit;
        const prefix =
          s.source === "transfer_inference" ? "Apply transfer guess" : "Apply history suggestion";
        bodyHtml = `
          <div class="queue-card-actions">
            <button type="button" class="btn btn-primary btn-sm suggestion-btn" data-action="apply-suggestion" data-ride-id="${escapeHtml(r.id)}">
              ${prefix}: ${escapeHtml(s.route)} (${escapeHtml(s.direction)}) &rarr; ${escapeHtml(s.exit_stop)} (~${escapeHtml(formatDurationShort(s.duration_seconds))})
            </button>
          </div>`;
      }

      return `
        <article class="queue-card">
          <div>
            <div class="queue-card-top">
              <div>
                <div class="queue-stops">${escapeHtml(r.entry_stop)} &rarr; ${escapeHtml(exitLabel)}</div>
                <div class="queue-time">${escapeHtml(startLabel)} &ndash; ${escapeHtml(endLabel)} · ${escapeHtml(durLabel)}${r.service_type ? ` · ${escapeHtml(r.service_type)}` : ""}</div>
              </div>
              <span class="status-tag status-${escapeHtml(r.status)}">${escapeHtml(reasonText)}</span>
            </div>
          </div>
          ${bodyHtml}
          <div class="queue-card-actions">
            <button type="button" class="btn btn-secondary btn-xs" data-action="edit-ride" data-ride-id="${escapeHtml(r.id)}">Edit manually</button>
            <button type="button" class="btn btn-danger-ghost btn-xs" data-action="delete-ride" data-ride-id="${escapeHtml(r.id)}">Delete phantom tap</button>
          </div>
        </article>`;
    })
    .join("");
}

function renderMonthSelector(months) {
  const known = new Map(months.map((m) => [m.month, m]));
  if (uiState.selectedMonth && !known.has(uiState.selectedMonth)) {
    known.set(uiState.selectedMonth, {
      month: uiState.selectedMonth,
      total_rides: 0,
      confirmed_rides: 0,
      pending_rides: 0,
    });
  }
  const sorted = Array.from(known.values()).sort((a, b) => b.month.localeCompare(a.month));

  $("month-select").innerHTML = sorted
    .map((m) => {
      const [y, mo] = m.month.split("-").map(Number);
      const label = new Date(Date.UTC(y, mo - 1, 15)).toLocaleString("en-CA", {
        month: "long",
        year: "numeric",
        timeZone: "UTC",
      });
      return `<option value="${escapeHtml(m.month)}" ${m.month === uiState.selectedMonth ? "selected" : ""}>${escapeHtml(`${label} (${m.total_rides})`)}</option>`;
    })
    .join("");
}

function renderSelectedMonth() {
  if (!uiState.selectedMonth) return;
  const [year, month] = uiState.selectedMonth.split("-").map(Number);

  // 1. Calendar View
  const calData = buildMonthCalendarPayloadFromRides(uiState.ledger.rides, year, month);
  $("cal-month-title").textContent = calData.month_name;
  $("cal-month-stats").textContent = `${calData.total_rides} ride${calData.total_rides === 1 ? "" : "s"}`;

  const cells = [];
  for (const week of calData.weeks) {
    for (const day of week) {
      if (day === 0) {
        cells.push(`<div class="cal-cell empty" aria-hidden="true"></div>`);
        continue;
      }
      const dayRides = calData.days[String(day)] || [];
      if (dayRides.length === 0) {
        cells.push(`<div class="cal-cell"><span class="cal-day-badge">${day}</span></div>`);
      } else {
        const dayColor = textLuminance(dayRides[0].color) > 155 ? "#000000" : "#FFFFFF";
        const bars = dayRides
          .map((r) => {
            const key = `${r.route}||${r.direction}`;
            const dimmed = uiState.routeFilter && uiState.routeFilter !== key ? "dimmed" : "";
            const pending = r.status !== "confirmed" ? "pending-stripe" : "";
            const txtColor = textLuminance(r.color) > 155 ? "#000000" : "#FFFFFF";
            const tooltip = `${r.route} (${r.direction}) · ${r.time_label} · ${r.entry_stop} → ${r.exit_stop || "Unknown"} (${formatDurationShort(r.duration_seconds)})`;
            return `<button type="button" class="cal-bar ${dimmed} ${pending}" style="background-color:${escapeHtml(r.color)};color:${txtColor}" title="${escapeHtml(tooltip)}" data-action="edit-ride" data-ride-id="${escapeHtml(r.id)}"><span>${escapeHtml(r.route)}</span></button>`;
          })
          .join("");
        cells.push(
          `<div class="cal-cell has-rides"><span class="cal-day-badge" style="color:${dayColor}">${day}</span>${bars}</div>`
        );
      }
    }
  }
  $("calendar-grid").innerHTML = cells.join("");

  $("clear-filter-btn").classList.toggle("hidden", !uiState.routeFilter);
  if (!calData.legend.length) {
    $("calendar-legend").innerHTML = `<p class="muted small">No rides in ${escapeHtml(calData.month_name)}.</p>`;
  } else {
    $("calendar-legend").innerHTML = calData.legend
      .map((item) => {
        const key = `${item.route}||${item.direction}`;
        const active = uiState.routeFilter === key ? "active" : "";
        return `<button type="button" class="legend-item ${active}" data-filter-key="${escapeHtml(key)}"><span class="legend-swatch" style="background:${escapeHtml(item.color)}"></span><span>${escapeHtml(item.label)}</span></button>`;
      })
      .join("");
  }

  // 2. Trip List View
  const includeDeleted = $("show-deleted-toggle").checked;
  const tableRides = listRidesForMonth(uiState.ledger, uiState.selectedMonth, { includeDeleted });
  $("table-count-label").textContent = `${tableRides.length} ride${tableRides.length === 1 ? "" : "s"} in ${uiState.selectedMonth}`;
  if (tableRides.length === 0) {
    $("rides-table-body").innerHTML = `<tr><td colspan="5" class="muted">No rides recorded in this month.</td></tr>`;
  } else {
    $("rides-table-body").innerHTML = tableRides
      .map((r) => {
        const start = (r.start_time || "").replace("T", " ").slice(0, 16);
        const end = r.end_time ? r.end_time.slice(11, 16) : "—";
        const routeText = r.route ? `${r.route} (${r.direction || ""})` : "Unknown";
        const statusBadge =
          r.status !== "confirmed"
            ? ` <span class="status-tag status-${escapeHtml(r.status)}">${escapeHtml(r.status.replaceAll("_", " "))}</span>`
            : "";
        const actionBtn =
          r.status === "deleted"
            ? `<button type="button" class="btn btn-secondary btn-xs" data-action="restore-ride" data-ride-id="${escapeHtml(r.id)}">Restore</button>`
            : `<button type="button" class="btn btn-secondary btn-xs" data-action="edit-ride" data-ride-id="${escapeHtml(r.id)}">Edit</button>`;
        return `
          <tr>
            <td class="mono">${escapeHtml(start)} &ndash; ${escapeHtml(end)}</td>
            <td><strong>${escapeHtml(routeText)}</strong>${r.is_guessed ? ' <span class="muted tiny">(guessed)</span>' : ""}${statusBadge}</td>
            <td>${escapeHtml(r.entry_stop)} &rarr; ${escapeHtml(r.exit_stop || "Unknown")}${r.note ? `<div class="muted tiny">Note: ${escapeHtml(r.note)}</div>` : ""}</td>
            <td class="mono">${escapeHtml(formatDurationShort(r.duration_seconds))}</td>
            <td>${actionBtn}</td>
          </tr>`;
      })
      .join("");
  }

  // 3. Plain Text Output View
  const activeMonthRides = listRidesForMonth(uiState.ledger, uiState.selectedMonth, {
    includeDeleted: false,
  });
  $("plain-text-output").textContent =
    activeMonthRides.map((r) => formatRideLine(r)).join("\n") ||
    "No rides recorded in this month.";
}

function shiftMonth(delta) {
  if (!uiState.selectedMonth) return;
  const [y, m] = uiState.selectedMonth.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 1 + delta, 15));
  uiState.selectedMonth = `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`;
  uiState.routeFilter = null;
  renderAll();
}

function openRideModal(rideId) {
  const ride = uiState.ledger.rides.find((r) => r.id === rideId);
  if (!ride) return;

  $("edit-ride-id").value = ride.id;
  $("modal-title").textContent = `Edit Ride #${ride.id}`;
  $("modal-raw-provenance").textContent = `Raw Arc tap: ${ride.raw_entry_stop} (${ride.raw_entry_time}) → ${ride.raw_exit_stop || "none"} (${ride.raw_exit_time || "none"})`;
  $("edit-route").value = ride.route || "";
  $("edit-direction").value = ride.direction || "";
  $("edit-entry-stop").value = ride.entry_stop || "";
  $("edit-exit-stop").value = ride.exit_stop || "";
  const toDatetimeLocal = (iso) => String(iso || "").trim().replace(" ", "T").slice(0, 19);
  $("edit-start-time").value = toDatetimeLocal(ride.start_time);
  $("edit-end-time").value = toDatetimeLocal(ride.end_time);
  $("edit-note").value = ride.note || "";

  $("ride-modal").showModal();
}

function bindDropzone(el) {
  el.addEventListener("click", () => $("file-input").click());
  el.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      $("file-input").click();
    }
  });
  for (const evtName of ["dragenter", "dragover"]) {
    el.addEventListener(evtName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      el.classList.add("drag-active");
    });
  }
  for (const evtName of ["dragleave", "drop"]) {
    el.addEventListener(evtName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      el.classList.remove("drag-active");
    });
  }
  el.addEventListener("drop", (e) => {
    const dtFiles = e.dataTransfer?.files;
    if (dtFiles?.length) {
      handleUploadedFiles(dtFiles);
    }
  });
}

/* --- Wire Event Listeners --- */

bindDropzone($("hero-dropzone"));
bindDropzone($("compact-dropzone"));

// Allow dropping files anywhere on the window for effortless drag-and-drop
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  if (e.target.closest("#hero-dropzone, #compact-dropzone")) return;
  e.preventDefault();
  if (e.dataTransfer?.files?.length) {
    handleUploadedFiles(e.dataTransfer.files);
  }
});

$("file-input").addEventListener("change", (e) => {
  if (e.target.files?.length) {
    handleUploadedFiles(e.target.files);
  }
});

for (const id of ["opt-infer-missing", "opt-auto-pick", "opt-allow-shift"]) {
  $(id).addEventListener("change", () => syncOptionCheckboxes("hero"));
}
for (const id of ["opt-infer-missing-compact", "opt-auto-pick-compact", "opt-allow-shift-compact"]) {
  $(id).addEventListener("change", () => syncOptionCheckboxes("compact"));
}

function downloadBackup() {
  const json = exportBackup(uiState.ledger);
  const blob = new Blob([json], { type: "application/json;charset=utf-8" });
  const a = document.createElement("a");
  const today = new Date().toISOString().slice(0, 10);
  a.href = URL.createObjectURL(blob);
  a.download = `arc_transit_backup_${today}.json`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  showToast(`Downloaded backup (${plural(uiState.ledger.rides.length, "ride")}).`);
}

async function handleRestoreFile(file) {
  if (!file) return;
  try {
    const text = await file.text();
    const restored = restoreBackup(text);
    const own = ownRideCount();
    if (
      own > 0 &&
      !window.confirm(
        `Replace your ${plural(own, "saved ride")} with ${plural(restored.rides.length, "ride")} from this backup?`
      )
    ) {
      return;
    }
    uiState.ledger = {
      ...restored,
      revision: uiState.ledger.revision,
      saveError: uiState.ledger.saveError,
    };
    if (uiState.patterns.length > 0) {
      refreshQueueAnalysis(uiState.ledger, uiState.patterns);
    }
    uiState.selectedMonth = null;
    uiState.routeFilter = null;
    $("shift-warning-banner").classList.add("hidden");
    if (!uiState.ledger.isSampleDataset) {
      requestPersistentStorage();
    }
    commit(`Restored ${plural(uiState.ledger.rides.length, "ride")} from backup.`);
  } catch (err) {
    showToast(err.message || "Could not restore backup file.");
  } finally {
    $("restore-file-input").value = "";
  }
}

$("try-sample-btn").addEventListener("click", () => loadSampleDataset());
$("reload-sample-btn").addEventListener("click", () => loadSampleDataset());
$("backup-btn").addEventListener("click", () => downloadBackup());
$("restore-btn").addEventListener("click", () => $("restore-file-input").click());
$("hero-restore-btn").addEventListener("click", () => $("restore-file-input").click());
$("restore-file-input").addEventListener("change", (e) => {
  if (e.target.files?.[0]) {
    handleRestoreFile(e.target.files[0]);
  }
});

$("toggle-import-opts-btn").addEventListener("click", () => {
  const drawer = $("compact-options-drawer");
  const open = drawer.classList.toggle("hidden") === false;
  $("toggle-import-opts-btn").setAttribute("aria-expanded", String(open));
});

$("toggle-log-btn").addEventListener("click", () => {
  if (!uiState.hasParseLog) return;
  $("parse-output-box").classList.toggle("hidden");
});

$("close-output-btn").addEventListener("click", () => {
  $("parse-output-box").classList.add("hidden");
});

$("clear-data-btn").addEventListener("click", () => {
  const own = ownRideCount();
  if (
    own > 0 &&
    !window.confirm(`Delete all ${plural(own, "ride")} saved in this browser? This cannot be undone.`)
  ) {
    return;
  }
  const cleared = clearLedgerStorage(uiState.ledger);
  uiState.selectedMonth = null;
  uiState.routeFilter = null;
  uiState.hasParseLog = false;
  $("parse-output-box").classList.add("hidden");
  $("toggle-log-btn").classList.add("hidden");
  $("shift-warning-banner").classList.add("hidden");
  renderAll();
  showToast(cleared ? "Cleared browser ride data." : "This browser refused to clear its saved data.");
});

/** Throws an Error written for the user when the action makes no sense for this ride. */
function runRideAction(action, rideId, actionEl) {
  const { ledger, patterns } = uiState;
  if (action === "pick-route") {
    const rt = actionEl.getAttribute("data-route");
    const dr = actionEl.getAttribute("data-dir");
    disambiguateRide(ledger, rideId, rt, dr, patterns);
    commit(`Confirmed ${rt} (${dr}).`);
  } else if (action === "apply-suggestion") {
    const updated = applyExitSuggestion(ledger, rideId, patterns);
    if (updated) {
      commit(`Applied ${updated.route} (${updated.direction}) → ${updated.exit_stop}.`);
    }
  } else if (action === "edit-ride") {
    openRideModal(rideId);
  } else if (action === "delete-ride") {
    softDeleteRide(ledger, rideId, "Deleted from review queue", patterns);
    commit("Phantom tap deleted (protected across re-uploads).");
  } else if (action === "restore-ride") {
    restoreRide(ledger, rideId, patterns);
    commit("Ride restored.");
  }
}

document.addEventListener("click", (e) => {
  const filterBtn = e.target.closest("[data-filter-key]");
  if (filterBtn) {
    const key = filterBtn.getAttribute("data-filter-key");
    uiState.routeFilter = uiState.routeFilter === key ? null : key;
    renderSelectedMonth();
    return;
  }

  const actionEl = e.target.closest("[data-action]");
  if (!actionEl) return;
  const action = actionEl.getAttribute("data-action");
  const rideId = Number(actionEl.getAttribute("data-ride-id"));

  try {
    runRideAction(action, rideId, actionEl);
  } catch (err) {
    showToast(err.message);
  }
});

$("clear-filter-btn").addEventListener("click", () => {
  uiState.routeFilter = null;
  renderSelectedMonth();
});

$("month-select").addEventListener("change", (e) => {
  uiState.selectedMonth = e.target.value;
  uiState.routeFilter = null;
  renderSelectedMonth();
});

$("prev-month-btn").addEventListener("click", () => shiftMonth(-1));
$("next-month-btn").addEventListener("click", () => shiftMonth(1));
$("show-deleted-toggle").addEventListener("change", () => renderSelectedMonth());

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const view = btn.getAttribute("data-view");
    uiState.activeView = view;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b === btn;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".view-pane").forEach((pane) => pane.classList.add("hidden"));
    $(`view-${view}`).classList.remove("hidden");
  });
});

$("copy-text-btn").addEventListener("click", async () => {
  await navigator.clipboard.writeText($("plain-text-output").textContent);
  showToast("Copied plain-text output to clipboard.");
});

$("download-png-btn").addEventListener("click", async () => {
  if (!uiState.selectedMonth) return;
  const btn = $("download-png-btn");
  const [year, month] = uiState.selectedMonth.split("-").map(Number);
  btn.disabled = true;
  btn.textContent = "Rendering…";
  try {
    const payload = buildMonthCalendarPayloadFromRides(uiState.ledger.rides, year, month);
    const blob = await renderCalendarPngBlob(payload);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${uiState.selectedMonth.replace("-", "_")}.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    showToast(`Downloaded ${a.download}.`);
  } catch (err) {
    showToast(err.message || "PNG render failed.");
  } finally {
    btn.disabled = false;
    btn.textContent = "Download PNG";
  }
});

$("download-csv-btn").addEventListener("click", () => {
  if (!uiState.selectedMonth) return;
  const rides = listRidesForMonth(uiState.ledger, uiState.selectedMonth, { includeDeleted: false });
  const csvStr = ridesToCsvString(rides);
  const blob = new Blob([csvStr], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${uiState.selectedMonth.replace("-", "_")}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
  showToast(`Exported ${a.download}.`);
});

$("modal-close-btn").addEventListener("click", () => $("ride-modal").close());
$("modal-cancel-btn").addEventListener("click", () => $("ride-modal").close());

$("ride-edit-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const rideId = Number($("edit-ride-id").value);
  const changes = {
    route: $("edit-route").value,
    direction: $("edit-direction").value,
    entry_stop: $("edit-entry-stop").value,
    exit_stop: $("edit-exit-stop").value,
    start_time: $("edit-start-time").value,
    end_time: $("edit-end-time").value,
    note: $("edit-note").value,
    status: "confirmed",
  };
  try {
    updateRide(uiState.ledger, rideId, changes, uiState.patterns);
  } catch (err) {
    showToast(err.message);
    return;
  }
  $("ride-modal").close();
  commit("Ride saved locally.");
});

$("modal-delete-btn").addEventListener("click", () => {
  const rideId = Number($("edit-ride-id").value);
  const note = $("edit-note").value.trim() || "Manually deleted";
  softDeleteRide(uiState.ledger, rideId, note, uiState.patterns);
  $("ride-modal").close();
  commit("Ride soft-deleted (protected across re-uploads).");
});

// Another tab changed the rides: show its version now instead of colliding with it on the next save.
window.addEventListener("storage", (e) => {
  if (e.key !== null && e.key !== STORAGE_KEY) return;
  if ($("ride-modal").open) {
    $("ride-modal").close();
    showToast("Your rides changed in another tab. Please make this edit again.");
  }
  uiState.ledger = loadLedgerFromStorage();
  renderAll();
});

/* --- Bootstrap --- */

async function bootstrap() {
  uiState.ledger = loadLedgerFromStorage();
  renderAll();
  try {
    await ensurePatternsLoaded();
    if (uiState.ledger.rides.length > 0) {
      refreshQueueAnalysis(uiState.ledger, uiState.patterns);
      renderAll();
    }
  } catch (err) {
    $("gtfs-badge").textContent = "GTFS offline";
    showToast(err.message);
  }
}

bootstrap();
