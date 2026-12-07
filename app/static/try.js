/* Zero-login Arc CSV Converter (browser-local state, zero server storage) */

const STORAGE_KEY = "arc_public_rides_v1";

const LRT_COLORS = {
  "Capital Line": "#003DA5",
  "Metro Line": "#C60C30",
  "Valley Line": "#007A33",
};

const DEFAULT_COLORS = [
  "#FFE119", "#F58231", "#911EB4", "#42D4F4", "#F032E6",
  "#BFEF45", "#FABED4", "#469990", "#DCBEFF", "#9A6324",
  "#FFFAC8", "#800000", "#AAFFC3", "#808000", "#FFD8B1",
  "#000075", "#A9A9A9", "#FFD700", "#8B4513", "#D2B48C",
];

const pubState = {
  rides: [],
  nextId: 1,
  selectedMonth: null,
  activeView: "calendar",
  routeFilter: null,
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 3600);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function hexToRgb(hex) {
  const h = (hex || "#A9A9A9").replace("#", "");
  return [
    parseInt(h.slice(0, 2), 16) || 0,
    parseInt(h.slice(2, 4), 16) || 0,
    parseInt(h.slice(4, 6), 16) || 0,
  ];
}

function rgbToHex(r, g, b) {
  const c = (n) => Math.max(0, Math.min(255, Math.round(n))).toString(16).padStart(2, "0");
  return `#${c(r)}${c(g)}${c(b)}`.toUpperCase();
}

function adjustColor(hex, factor = 0) {
  const [r, g, b] = hexToRgb(hex);
  if (factor > 0) return rgbToHex(r + (255 - r) * factor, g + (255 - g) * factor, b + (255 - b) * factor);
  if (factor < 0) return rgbToHex(r * (1 + factor), g * (1 + factor), b * (1 + factor));
  return hex.toUpperCase();
}

function luminance(hex) {
  const [r, g, b] = hexToRgb(hex);
  return 0.299 * r + 0.587 * g + 0.114 * b;
}

function formatDuration(sec) {
  if (sec === null || sec === undefined) return "Unknown";
  const mins = Math.round(sec / 60);
  if (mins < 60) return `${mins}m`;
  return `${Math.floor(mins / 60)}h ${String(mins % 60).padStart(2, "0")}m`;
}

function formatDurationHms(sec) {
  if (sec === null || sec === undefined) return "Unknown";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

/* Exact original visualize_calendar.py per-month color assignment */
function buildRouteColorMap(rides) {
  const pairSet = new Set();
  const pairs = [];
  for (const r of rides) {
    const rt = (r.route || "Unknown Route").trim();
    const dr = (r.direction || "Unknown Dir").trim();
    const key = `${rt}\0${dr}`;
    if (!pairSet.has(key)) {
      pairSet.add(key);
      pairs.push([rt, dr]);
    }
  }
  pairs.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));

  const uniqueRoutes = Array.from(new Set(pairs.map((p) => p[0]))).sort();
  const baseColors = {};
  let nonLrt = 0;
  for (const route of uniqueRoutes) {
    if (LRT_COLORS[route]) {
      baseColors[route] = LRT_COLORS[route];
    } else {
      const idx = nonLrt % DEFAULT_COLORS.length;
      const wrap = Math.floor(nonLrt / DEFAULT_COLORS.length);
      const base = DEFAULT_COLORS[idx];
      baseColors[route] = wrap > 0 ? adjustColor(base, Math.max(-0.8, -0.2 * wrap)) : base;
      nonLrt += 1;
    }
  }

  const colorMap = {};
  for (const [route, dir] of pairs) {
    if (!colorMap[route]) colorMap[route] = {};
    const dirs = Array.from(new Set(pairs.filter((p) => p[0] === route).map((p) => p[1]))).sort();
    const dirIdx = dirs.indexOf(dir);
    colorMap[route][dir] = adjustColor(baseColors[route], dirIdx === 0 ? 0.0 : 0.4);
  }
  return { colorMap, pairs };
}

function getMonthWeeks(year, month) {
  const firstDay = new Date(year, month - 1, 1);
  const daysInMonth = new Date(year, month, 0).getDate();
  const startDow = (firstDay.getDay() + 6) % 7; // Mon=0 .. Sun=6
  const weeks = [];
  let week = new Array(startDow).fill(0);
  for (let d = 1; d <= daysInMonth; d++) {
    week.push(d);
    if (week.length === 7) {
      weeks.push(week);
      week = [];
    }
  }
  if (week.length > 0) {
    while (week.length < 7) week.push(0);
    weeks.push(week);
  }
  return weeks;
}

function saveLocal() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(pubState.rides));
  } catch {
    // Ignore storage quota errors
  }
}

function loadLocal() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      pubState.rides = parsed;
      pubState.nextId = parsed.reduce((mx, r) => Math.max(mx, Number(r.id) || 0), 0) + 1;
    }
  } catch {
    pubState.rides = [];
  }
}

function activeRides() {
  return pubState.rides.filter((r) => r.status !== "deleted");
}

function getMonthsSummary() {
  const counts = new Map();
  for (const r of activeRides()) {
    const m = (r.start_time || "").slice(0, 7);
    if (/^\d{4}-\d{2}$/.test(m)) {
      counts.set(m, (counts.get(m) || 0) + 1);
    }
  }
  return Array.from(counts.entries())
    .sort((a, b) => b[0].localeCompare(a[0]))
    .map(([month, count]) => ({ month, count }));
}

function renderAll() {
  const active = activeRides();
  $("public-meta").textContent = active.length
    ? `No sign-in · ${active.length} ride${active.length === 1 ? "" : "s"} in browser`
    : "No sign-in · nothing stored on server";
  $("public-clear-btn").classList.toggle("hidden", pubState.rides.length === 0);

  renderQueue();

  const months = getMonthsSummary();
  if (active.length === 0) {
    $("public-workspace").classList.add("hidden");
    return;
  }
  $("public-workspace").classList.remove("hidden");

  if (!pubState.selectedMonth || !months.some((m) => m.month === pubState.selectedMonth)) {
    pubState.selectedMonth = months[0]?.month || new Date().toISOString().slice(0, 7);
  }

  renderMonthSelect(months);
  renderSelectedMonth();
}

function renderQueue() {
  const queue = activeRides().filter((r) =>
    ["needs_disambiguation", "needs_review", "incomplete"].includes(r.status)
  );
  $("public-queue-badge").textContent = String(queue.length);
  const sec = $("public-queue-section");
  const list = $("public-queue-list");
  if (queue.length === 0) {
    sec.classList.add("hidden");
    list.innerHTML = "";
    return;
  }
  sec.classList.remove("hidden");

  list.innerHTML = queue
    .map((r) => {
      const startLabel = (r.start_time || "").replace("T", " ").slice(0, 16);
      const endLabel = r.end_time ? r.end_time.slice(11, 16) : "No exit tap";
      const reasonText = (r.review_reason || r.status).replaceAll("_", " ");
      const candHtml =
        r.status === "needs_disambiguation" && r.candidate_routes?.length
          ? `<div class="candidate-grid">
              ${r.candidate_routes
                .map(
                  (c, idx) => `
                <button type="button" class="candidate-btn ${idx === 0 ? "top-pick" : ""}"
                  data-action="pick" data-id="${r.id}"
                  data-route="${escapeHtml(c.route)}" data-dir="${escapeHtml(c.direction)}">
                  <span class="candidate-title">${escapeHtml(c.route)} (${escapeHtml(c.direction)})</span>
                </button>`
                )
                .join("")}
            </div>`
          : "";
      return `
        <article class="queue-card">
          <div class="queue-card-top">
            <div>
              <div class="queue-stops">${escapeHtml(r.entry_stop)} &rarr; ${escapeHtml(r.exit_stop || "Unknown")}</div>
              <div class="queue-time">${escapeHtml(startLabel)} &ndash; ${escapeHtml(endLabel)} · ${escapeHtml(formatDuration(r.duration_seconds))}</div>
            </div>
            <span class="status-tag status-${escapeHtml(r.status)}">${escapeHtml(reasonText)}</span>
          </div>
          ${candHtml}
          <div class="queue-card-actions">
            <button type="button" class="btn btn-secondary btn-xs" data-action="edit" data-id="${r.id}">Edit manually</button>
            <button type="button" class="btn btn-danger-ghost btn-xs" data-action="delete" data-id="${r.id}">Delete</button>
          </div>
        </article>`;
    })
    .join("");
}

function renderMonthSelect(months) {
  const known = new Map(months.map((m) => [m.month, m.count]));
  if (pubState.selectedMonth && !known.has(pubState.selectedMonth)) {
    known.set(pubState.selectedMonth, 0);
  }
  const sorted = Array.from(known.entries()).sort((a, b) => b[0].localeCompare(a[0]));
  $("pub-month-select").innerHTML = sorted
    .map(([ym, cnt]) => {
      const [y, m] = ym.split("-").map(Number);
      const label = new Date(y, m - 1, 1).toLocaleString("en-CA", { month: "long", year: "numeric" });
      return `<option value="${ym}" ${ym === pubState.selectedMonth ? "selected" : ""}>${escapeHtml(`${label} (${cnt})`)}</option>`;
    })
    .join("");
}

function getSelectedMonthRides() {
  return activeRides()
    .filter((r) => (r.start_time || "").slice(0, 7) === pubState.selectedMonth)
    .sort((a, b) => (a.start_time || "").localeCompare(b.start_time || ""));
}

function renderSelectedMonth() {
  const [year, month] = pubState.selectedMonth.split("-").map(Number);
  const rides = getSelectedMonthRides();
  const monthName = new Date(year, month - 1, 1).toLocaleString("en-CA", {
    month: "long",
    year: "numeric",
  });

  // 1. Calendar
  $("pub-cal-title").textContent = monthName;
  $("pub-cal-stats").textContent = `${rides.length} ride${rides.length === 1 ? "" : "s"}`;

  const { colorMap, pairs } = buildRouteColorMap(rides);
  const byDay = new Map();
  for (const r of rides) {
    const day = Number((r.start_time || "").slice(8, 10));
    if (!day) continue;
    if (!byDay.has(day)) byDay.set(day, []);
    byDay.get(day).push(r);
  }

  const weeks = getMonthWeeks(year, month);
  const cells = [];
  for (const week of weeks) {
    for (const day of week) {
      if (day === 0) {
        cells.push(`<div class="cal-cell empty" aria-hidden="true"></div>`);
        continue;
      }
      const dayRides = byDay.get(day) || [];
      if (dayRides.length === 0) {
        cells.push(`<div class="cal-cell"><span class="cal-day-badge">${day}</span></div>`);
      } else {
        const topRoute = (dayRides[0].route || "Unknown Route").trim();
        const topDir = (dayRides[0].direction || "Unknown Dir").trim();
        const topColor = colorMap[topRoute]?.[topDir] || "#A9A9A9";
        const dayColor = luminance(topColor) > 155 ? "#000000" : "#FFFFFF";

        const bars = dayRides
          .map((r) => {
            const rt = (r.route || "Unknown Route").trim();
            const dr = (r.direction || "Unknown Dir").trim();
            const color = colorMap[rt]?.[dr] || "#A9A9A9";
            const key = `${rt}||${dr}`;
            const dimmed = pubState.routeFilter && pubState.routeFilter !== key ? "dimmed" : "";
            const pending = r.status !== "confirmed" ? "pending-stripe" : "";
            const txtColor = luminance(color) > 155 ? "#000000" : "#FFFFFF";
            const tooltip = `${rt} (${dr}) · ${(r.start_time || "").slice(11, 16)} · ${r.entry_stop} → ${r.exit_stop || "Unknown"} (${formatDuration(r.duration_seconds)})`;
            return `<button type="button" class="cal-bar ${dimmed} ${pending}" style="background-color:${color};color:${txtColor}" title="${escapeHtml(tooltip)}" data-action="edit" data-id="${r.id}"><span>${escapeHtml(rt)}</span></button>`;
          })
          .join("");

        cells.push(`<div class="cal-cell has-rides"><span class="cal-day-badge" style="color:${dayColor}">${day}</span>${bars}</div>`);
      }
    }
  }
  $("pub-calendar-grid").innerHTML = cells.join("");

  $("pub-clear-filter").classList.toggle("hidden", !pubState.routeFilter);
  $("pub-legend-list").innerHTML =
    pairs.length === 0
      ? `<p class="muted small">No rides in ${escapeHtml(monthName)}.</p>`
      : pairs
          .map(([rt, dr]) => {
            const color = colorMap[rt]?.[dr] || "#A9A9A9";
            const key = `${rt}||${dr}`;
            const active = pubState.routeFilter === key ? "active" : "";
            return `<button type="button" class="legend-item ${active}" data-filter-key="${escapeHtml(key)}"><span class="legend-swatch" style="background:${color}"></span><span>${escapeHtml(`${rt} (${dr})`)}</span></button>`;
          })
          .join("");

  // 2. Trip List
  $("pub-table-count").textContent = `${rides.length} ride${rides.length === 1 ? "" : "s"} in ${pubState.selectedMonth}`;
  $("pub-table-body").innerHTML =
    rides.length === 0
      ? `<tr><td colspan="5" class="muted">No rides in this month.</td></tr>`
      : rides
          .map((r) => {
            const start = (r.start_time || "").replace("T", " ").slice(0, 16);
            const end = r.end_time ? r.end_time.slice(11, 16) : "—";
            const rt = r.route ? `${r.route} (${r.direction || ""})` : "Unknown";
            const badge =
              r.status !== "confirmed"
                ? ` <span class="status-tag status-${escapeHtml(r.status)}">${escapeHtml(r.status.replaceAll("_", " "))}</span>`
                : "";
            return `
              <tr>
                <td class="mono">${escapeHtml(start)} &ndash; ${escapeHtml(end)}</td>
                <td><strong>${escapeHtml(rt)}</strong>${r.is_guessed ? ' <span class="muted tiny">(guessed)</span>' : ""}${badge}</td>
                <td>${escapeHtml(r.entry_stop)} &rarr; ${escapeHtml(r.exit_stop || "Unknown")}</td>
                <td class="mono">${escapeHtml(formatDuration(r.duration_seconds))}</td>
                <td><button type="button" class="btn btn-secondary btn-xs" data-action="edit" data-id="${r.id}">Edit</button></td>
              </tr>`;
          })
          .join("");

  // 3. Plain Text
  const lines = rides.map((r) => {
    const start = (r.start_time || "").replace("T", " ").slice(0, 16);
    const end = r.end_time ? r.end_time.slice(11, 16) : "Unknown";
    const rt = r.route || "Unknown Route";
    const dr = r.direction || "Unknown Dir";
    return `${rt} ${dr}: ${r.entry_stop} (${start}) -> ${r.exit_stop || "Unknown"} (${end}) [${formatDurationHms(r.duration_seconds)}]`;
  });
  $("pub-plain-text").textContent = lines.join("\n") || "No rides in this month.";
}

function shiftMonth(delta) {
  if (!pubState.selectedMonth) return;
  const [y, m] = pubState.selectedMonth.split("-").map(Number);
  const d = new Date(y, m - 1 + delta, 1);
  pubState.selectedMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
  pubState.routeFilter = null;
  renderAll();
}

function openEditModal(id) {
  const r = pubState.rides.find((x) => x.id === id);
  if (!r) return;
  $("pub-edit-id").value = r.id;
  $("pub-modal-title").textContent = `Ride #${r.id}`;
  $("pub-modal-raw").textContent = `Raw Arc tap: ${r.raw_entry_stop} (${r.raw_entry_time}) → ${r.raw_exit_stop || "none"} (${r.raw_exit_time || "none"})`;
  $("pub-edit-route").value = r.route || "";
  $("pub-edit-dir").value = r.direction || "";
  $("pub-edit-entry").value = r.entry_stop || "";
  $("pub-edit-exit").value = r.exit_stop || "";
  $("pub-edit-start").value = r.start_time || "";
  $("pub-edit-end").value = r.end_time || "";
  $("pub-ride-modal").showModal();
}

/* --- Events --- */

$("public-upload-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const files = Array.from($("public-file-input").files || []);
  if (!files.length) return;

  const inferMissing = $("public-infer-missing").checked;
  const btn = $("public-upload-btn");
  btn.disabled = true;
  btn.textContent = inferMissing ? "Inferring schedules (~10–20s)…" : "Processing…";

  const logs = [];
  let added = 0;
  let updated = 0;
  let skipped = 0;
  const existingByKey = new Map(pubState.rides.map((r) => [r.raw_tap_key, r]));

  try {
    for (const file of files) {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("auto_pick_first", String($("public-auto-pick").checked));
      fd.append("infer_missing_taps", String(inferMissing));
      const resp = await fetch("/api/public/parse", { method: "POST", body: fd });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `Failed to parse ${file.name} (${resp.status})`);
      }
      const data = await resp.json();
      logs.push(data.summary_text || "");
      for (const ride of data.rides || []) {
        const prev = existingByKey.get(ride.raw_tap_key);
        if (prev) {
          if (prev.status === "incomplete" && ride.status !== "incomplete") {
            const keepId = prev.id;
            Object.assign(prev, ride, { id: keepId });
            updated += 1;
          } else {
            skipped += 1;
          }
          continue;
        }
        ride.id = pubState.nextId++;
        pubState.rides.push(ride);
        existingByKey.set(ride.raw_tap_key, ride);
        added += 1;
      }
    }
    saveLocal();
    $("public-file-input").value = "";
    const parts = [`${added} added`];
    if (updated) parts.push(`${updated} inferred/updated`);
    parts.push(`${skipped} duplicates skipped`);
    $("public-output-title").textContent = `Parsed ${files.length} file${files.length === 1 ? "" : "s"} (${parts.join(", ")})`;
    $("public-output-pre").textContent = logs.join("\n\n");
    $("public-output-box").classList.remove("hidden");
    showToast(updated ? `Added ${added}, updated ${updated} ride${updated === 1 ? "" : "s"}.` : `Added ${added} ride${added === 1 ? "" : "s"}.`);
    pubState.selectedMonth = null;
    renderAll();
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Process CSV";
  }
});

$("public-close-output").addEventListener("click", () => {
  $("public-output-box").classList.add("hidden");
});

$("public-clear-btn").addEventListener("click", () => {
  pubState.rides = [];
  pubState.selectedMonth = null;
  pubState.routeFilter = null;
  localStorage.removeItem(STORAGE_KEY);
  $("public-output-box").classList.add("hidden");
  renderAll();
  showToast("Cleared browser session.");
});

document.addEventListener("click", (e) => {
  const filterBtn = e.target.closest("[data-filter-key]");
  if (filterBtn) {
    const key = filterBtn.getAttribute("data-filter-key");
    pubState.routeFilter = pubState.routeFilter === key ? null : key;
    renderSelectedMonth();
    return;
  }

  const el = e.target.closest("[data-action]");
  if (!el) return;
  const action = el.getAttribute("data-action");
  const id = Number(el.getAttribute("data-id"));
  const ride = pubState.rides.find((r) => r.id === id);
  if (!ride) return;

  if (action === "pick") {
    ride.route = el.getAttribute("data-route");
    ride.direction = el.getAttribute("data-dir");
    ride.status = "confirmed";
    ride.candidate_routes = [];
    ride.review_reason = null;
    saveLocal();
    renderAll();
  } else if (action === "edit") {
    openEditModal(id);
  } else if (action === "delete") {
    ride.status = "deleted";
    saveLocal();
    renderAll();
  }
});

$("pub-clear-filter").addEventListener("click", () => {
  pubState.routeFilter = null;
  renderSelectedMonth();
});

$("pub-month-select").addEventListener("change", (e) => {
  pubState.selectedMonth = e.target.value;
  pubState.routeFilter = null;
  renderSelectedMonth();
});

$("pub-prev-month").addEventListener("click", () => shiftMonth(-1));
$("pub-next-month").addEventListener("click", () => shiftMonth(1));

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const view = btn.getAttribute("data-view");
    pubState.activeView = view;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b === btn;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".view-pane").forEach((p) => p.classList.add("hidden"));
    $(`pub-view-${view}`).classList.remove("hidden");
  });
});

$("pub-copy-text").addEventListener("click", async () => {
  await navigator.clipboard.writeText($("pub-plain-text").textContent);
  showToast("Copied to clipboard.");
});

$("pub-png-btn").addEventListener("click", async () => {
  if (!pubState.selectedMonth) return;
  const btn = $("pub-png-btn");
  const [year, month] = pubState.selectedMonth.split("-").map(Number);
  const rides = getSelectedMonthRides();
  btn.disabled = true;
  btn.textContent = "Rendering…";
  try {
    const resp = await fetch("/api/public/render-png", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ year, month, rides }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || "PNG render failed");
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${pubState.selectedMonth.replace("-", "_")}.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "PNG";
  }
});

$("pub-csv-btn").addEventListener("click", () => {
  const rides = getSelectedMonthRides();
  const header = ["Route", "Direction", "Entry Stop", "Exit Stop", "Start Time", "End Time", "Duration", "Is Guessed"];
  const esc = (v) => `"${String(v ?? "").replaceAll('"', '""')}"`;
  const rows = [
    header.join(","),
    ...rides.map((r) =>
      [
        r.route || "Unknown Route",
        r.direction || "Unknown Dir",
        r.entry_stop,
        r.exit_stop || "Unknown",
        r.start_time,
        r.end_time || "Unknown",
        formatDurationHms(r.duration_seconds),
        r.is_guessed ? "True" : "False",
      ]
        .map(esc)
        .join(",")
    ),
  ];
  const blob = new Blob([rows.join("\n") + "\n"], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${pubState.selectedMonth.replace("-", "_")}.csv`;
  a.click();
});

$("pub-modal-close").addEventListener("click", () => $("pub-ride-modal").close());
$("pub-modal-cancel").addEventListener("click", () => $("pub-ride-modal").close());

$("pub-edit-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const id = Number($("pub-edit-id").value);
  const r = pubState.rides.find((x) => x.id === id);
  if (!r) return;
  r.route = $("pub-edit-route").value.trim() || null;
  r.direction = $("pub-edit-dir").value.trim() || null;
  r.entry_stop = $("pub-edit-entry").value.trim();
  r.exit_stop = $("pub-edit-exit").value.trim() || null;
  r.start_time = $("pub-edit-start").value.trim();
  r.end_time = $("pub-edit-end").value.trim() || null;
  if (r.start_time && r.end_time) {
    const ms = Date.parse(r.end_time) - Date.parse(r.start_time);
    if (!Number.isNaN(ms)) r.duration_seconds = Math.round(ms / 1000);
  } else {
    r.duration_seconds = null;
  }
  r.status = "confirmed";
  r.candidate_routes = [];
  r.review_reason = null;
  saveLocal();
  $("pub-ride-modal").close();
  renderAll();
});

$("pub-modal-delete").addEventListener("click", () => {
  const id = Number($("pub-edit-id").value);
  const r = pubState.rides.find((x) => x.id === id);
  if (!r) return;
  r.status = "deleted";
  saveLocal();
  $("pub-ride-modal").close();
  renderAll();
});

loadLocal();
renderAll();
