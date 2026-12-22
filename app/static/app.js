/* Arc Transit Portal — Frontend Controller */

const state = {
  user: null,
  overview: null,
  months: [],
  selectedMonth: null, // "YYYY-MM"
  activeView: "calendar",
  calendarData: null,
  monthRides: [],
  queueRides: [],
  routeFilter: null, // "Route||Direction"
};

const $ = (id) => document.getElementById(id);

function showToast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 3800);
}

async function api(url, options = {}) {
  const resp = await fetch(url, {
    credentials: "same-origin",
    ...options,
  });
  if (resp.status === 401) {
    renderSignedOut();
    throw new Error("Session expired. Please sign in again.");
  }
  const contentType = resp.headers.get("content-type") || "";
  if (!resp.ok) {
    let detail = `Request failed (${resp.status})`;
    if (contentType.includes("application/json")) {
      const err = await resp.json().catch(() => ({}));
      if (err.detail) detail = err.detail;
    } else {
      const txt = await resp.text().catch(() => "");
      if (txt) detail = txt;
    }
    throw new Error(detail);
  }
  if (contentType.includes("application/json")) {
    return resp.json();
  }
  return resp.text();
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return "Unknown";
  const mins = Math.round(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return `${h}h ${String(m).padStart(2, "0")}m`;
}

function luminance(hex) {
  const clean = (hex || "#888888").replace("#", "");
  const r = parseInt(clean.slice(0, 2), 16) || 0;
  const g = parseInt(clean.slice(2, 4), 16) || 0;
  const b = parseInt(clean.slice(4, 6), 16) || 0;
  return 0.299 * r + 0.587 * g + 0.114 * b;
}

function renderSignedOut(meData = null) {
  $("loading-screen").classList.add("hidden");
  $("app-shell").classList.add("hidden");
  $("login-screen").classList.remove("hidden");

  if (meData) {
    if (!meData.google_oauth_configured) {
      $("google-login-btn").classList.add("hidden");
      $("oauth-warning").classList.remove("hidden");
    } else {
      $("google-login-btn").classList.remove("hidden");
      $("oauth-warning").classList.add("hidden");
    }
    if (meData.dev_auth_enabled) {
      $("dev-login-btn").classList.remove("hidden");
    } else {
      $("dev-login-btn").classList.add("hidden");
    }
  }
}

async function bootstrap() {
  try {
    const me = await fetch("/api/me", { credentials: "same-origin" }).then((r) => r.json());
    if (!me.authenticated) {
      renderSignedOut(me);
      return;
    }
    state.user = me.user;
    $("loading-screen").classList.add("hidden");
    $("login-screen").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    $("user-email-label").textContent = me.user.email;

    await refreshAll();
  } catch (err) {
    renderSignedOut();
    showToast(err.message);
  }
}

async function refreshAll() {
  const [overview, queue] = await Promise.all([api("/api/overview"), api("/api/queue")]);
  state.overview = overview;
  state.months = overview.months || [];
  state.queueRides = queue.rides || [];

  renderOverview(overview);
  renderQueue();

  // Select latest recorded month (or current Edmonton month if empty)
  if (!state.selectedMonth) {
    if (state.months.length > 0) {
      state.selectedMonth = state.months[0].month;
    } else {
      state.selectedMonth = overview.today.slice(0, 7);
    }
  }
  renderMonthSelector();
  await loadSelectedMonth();
}

function renderOverview(ov) {
  const stats = ov.stats || {};
  $("topbar-meta").textContent = `${ov.local_tz} · ${stats.total_rides - (stats.deleted_count || 0)} rides`;

  const syncBtn = $("run-sync-btn");
  if (!ov.can_fetch_myarc) {
    syncBtn.classList.add("hidden");
    $("sync-range-hint").textContent = "Upload an Arc CSV export under Options & Import to add rides.";
  } else {
    syncBtn.classList.remove("hidden");
    const hint = ov.myarc_configured
      ? `Default fetch: ${ov.default_fetch_from} → ${ov.default_fetch_to} (America/Edmonton)`
      : "myarc.ca credentials not set in .env — use Manual Arc CSV Upload or configure MYARC_EMAIL/PASSWORD.";
    $("sync-range-hint").textContent = hint;
    syncBtn.disabled = !ov.myarc_configured || Boolean(ov.myarc_cooldown_until);
  }

  if (ov.can_fetch_myarc && ov.myarc_cooldown_until) {
    $("cooldown-banner").classList.remove("hidden");
    $("cooldown-text").textContent = `myarc.ca login paused until ${ov.myarc_cooldown_until} after a rejected login to avoid locking your account.`;
  } else {
    $("cooldown-banner").classList.add("hidden");
  }

  const g = ov.gtfs || {};
  const chip = $("gtfs-chip");
  if (!g.has_patterns) {
    chip.textContent = "GTFS: not cached (click to download)";
    chip.classList.add("chip-stale");
  } else {
    const ver = g.feed_version || "cached";
    const age = g.age_days !== null ? `${g.age_days}d old` : "";
    chip.textContent = `GTFS ${ver} · ${g.pattern_count} patterns (${age})${g.is_stale ? " · stale" : ""}`;
    chip.classList.toggle("chip-stale", Boolean(g.is_stale));
  }
}

function renderQueue() {
  const section = $("queue-section");
  const list = $("queue-list");
  const badge = $("queue-count-badge");

  badge.textContent = String(state.queueRides.length);
  if (state.queueRides.length === 0) {
    section.classList.add("hidden");
    list.innerHTML = "";
    return;
  }
  section.classList.remove("hidden");

  list.innerHTML = state.queueRides
    .map((r) => {
      const startLabel = r.start_time.replace("T", " ").slice(0, 16);
      const endLabel = r.end_time ? r.end_time.slice(11, 16) : "No exit tap";
      const durLabel = formatDuration(r.duration_seconds);
      const exitLabel = r.exit_stop || "Unknown exit";
      const reasonText = (r.review_reason || r.status).replaceAll("_", " ");

      let bodyHtml = "";
      if (r.status === "needs_disambiguation" && r.candidate_routes?.length) {
        bodyHtml = `
          <div class="candidate-grid">
            ${r.candidate_routes
              .map(
                (c, i) => `
              <button type="button" class="candidate-btn ${i === 0 ? "top-pick" : ""}"
                data-action="pick-route" data-ride-id="${r.id}"
                data-route="${escapeHtml(c.route)}" data-dir="${escapeHtml(c.direction)}">
                <span class="candidate-title">${escapeHtml(c.route)} (${escapeHtml(c.direction)})</span>
                <span class="candidate-sub">${escapeHtml(c.reason || "Schedule match")}</span>
              </button>`
              )
              .join("")}
          </div>`;
      } else if (r.status === "incomplete" && r.suggested_exit) {
        const s = r.suggested_exit;
        bodyHtml = `
          <div class="queue-card-actions">
            <button type="button" class="btn btn-primary btn-sm" data-action="apply-suggestion" data-ride-id="${r.id}">
              Apply history suggestion: ${escapeHtml(s.route)} (${escapeHtml(s.direction)}) &rarr; ${escapeHtml(s.exit_stop)} (~${formatDuration(s.duration_seconds)})
            </button>
          </div>`;
      }

      return `
        <article class="queue-card">
          <div class="queue-card-top">
            <div>
              <div class="queue-stops">${escapeHtml(r.entry_stop)} &rarr; ${escapeHtml(exitLabel)}</div>
              <div class="queue-time">${escapeHtml(startLabel)} &ndash; ${escapeHtml(endLabel)} · ${escapeHtml(durLabel)} ${r.service_type ? `· ${escapeHtml(r.service_type)}` : ""}</div>
            </div>
            <span class="status-tag status-${escapeHtml(r.status)}">${escapeHtml(reasonText)}</span>
          </div>
          ${bodyHtml}
          <div class="queue-card-actions">
            <button type="button" class="btn btn-secondary btn-xs" data-action="edit-ride" data-ride-id="${r.id}">Edit manually</button>
            <button type="button" class="btn btn-danger-ghost btn-xs" data-action="delete-ride" data-ride-id="${r.id}">Delete phantom tap</button>
          </div>
        </article>`;
    })
    .join("");
}

function renderMonthSelector() {
  const select = $("month-select");
  const known = new Map(state.months.map((m) => [m.month, m]));
  if (state.selectedMonth && !known.has(state.selectedMonth)) {
    known.set(state.selectedMonth, {
      month: state.selectedMonth,
      total_rides: 0,
      pending_rides: 0,
    });
  }
  const sorted = Array.from(known.values()).sort((a, b) => b.month.localeCompare(a.month));

  select.innerHTML = sorted
    .map((m) => {
      const [y, mo] = m.month.split("-").map(Number);
      const label = new Date(y, mo - 1, 1).toLocaleString("en-CA", {
        month: "long",
        year: "numeric",
      });
      const suffix = m.total_rides ? ` (${m.total_rides})` : " (0)";
      return `<option value="${m.month}" ${m.month === state.selectedMonth ? "selected" : ""}>${escapeHtml(label + suffix)}</option>`;
    })
    .join("");
}

function shiftMonth(delta) {
  if (!state.selectedMonth) return;
  const [y, m] = state.selectedMonth.split("-").map(Number);
  const d = new Date(y, m - 1 + delta, 1);
  state.selectedMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
  state.routeFilter = null;
  renderMonthSelector();
  loadSelectedMonth();
}

async function loadSelectedMonth() {
  if (!state.selectedMonth) return;
  const [year, month] = state.selectedMonth.split("-").map(Number);

  $("download-png-btn").href = `/api/export/png/${year}/${month}`;
  $("download-csv-btn").href = `/api/export/csv?month=${state.selectedMonth}`;

  const includeDeleted = $("show-deleted-toggle").checked;
  const [calData, ridesRes, textOut] = await Promise.all([
    api(`/api/calendar/${year}/${month}`),
    api(`/api/rides?month=${state.selectedMonth}&include_deleted=${includeDeleted}`),
    api(`/api/rides/text?month=${state.selectedMonth}`),
  ]);

  state.calendarData = calData;
  state.monthRides = ridesRes.rides || [];

  renderCalendar(calData);
  renderTable(state.monthRides);
  $("plain-text-output").textContent = textOut || "No rides recorded for this month.";

  if (state.activeView === "runs") {
    await loadRuns();
  }
}

function renderCalendar(data) {
  $("cal-month-title").textContent = data.month_name;
  $("cal-month-stats").textContent = `${data.total_rides} ride${data.total_rides === 1 ? "" : "s"}`;

  const grid = $("calendar-grid");
  const cells = [];

  for (const week of data.weeks) {
    for (const day of week) {
      if (day === 0) {
        cells.push(`<div class="cal-cell empty" aria-hidden="true"></div>`);
        continue;
      }
      const rides = data.days[String(day)] || [];
      if (rides.length === 0) {
        cells.push(`
          <div class="cal-cell">
            <span class="cal-day-badge">${day}</span>
          </div>`);
      } else {
        const bars = rides
          .map((r) => {
            const key = `${r.route}||${r.direction}`;
            const dimmed = state.routeFilter && state.routeFilter !== key ? "dimmed" : "";
            const pending = r.status !== "confirmed" ? "pending-stripe" : "";
            const txtColor = luminance(r.color) > 155 ? "#000000" : "#FFFFFF";
            const tooltip = `${r.route} (${r.direction}) · ${r.time_label} · ${r.entry_stop} → ${r.exit_stop || "Unknown"} (${formatDuration(r.duration_seconds)})`;
            return `
              <button type="button"
                class="cal-bar ${dimmed} ${pending}"
                style="background-color:${r.color};color:${txtColor}"
                title="${escapeHtml(tooltip)}"
                data-action="edit-ride"
                data-ride-id="${r.id}">
                <span>${escapeHtml(r.route)}</span>
              </button>`;
          })
          .join("");
        const dayColor = luminance(rides[0].color) > 155 ? "#000000" : "#FFFFFF";
        cells.push(`
          <div class="cal-cell has-rides">
            <span class="cal-day-badge" style="color:${dayColor}">${day}</span>
            ${bars}
          </div>`);
      }
    }
  }
  grid.innerHTML = cells.join("");

  const legendEl = $("calendar-legend");
  $("clear-filter-btn").classList.toggle("hidden", !state.routeFilter);

  if (!data.legend || data.legend.length === 0) {
    legendEl.innerHTML = `<p class="muted small">No rides recorded in ${escapeHtml(data.month_name)}.</p>`;
  } else {
    legendEl.innerHTML = data.legend
      .map((item) => {
        const key = `${item.route}||${item.direction}`;
        const active = state.routeFilter === key ? "active" : "";
        return `
          <button type="button" class="legend-item ${active}" data-filter-key="${escapeHtml(key)}">
            <span class="legend-swatch" style="background:${item.color}"></span>
            <span>${escapeHtml(item.label)}</span>
          </button>`;
      })
      .join("");
  }
}

function renderTable(rides) {
  $("table-count-label").textContent = `${rides.length} ride${rides.length === 1 ? "" : "s"} in ${state.selectedMonth}`;
  const tbody = $("rides-table-body");
  if (rides.length === 0) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">No rides found for this month.</td></tr>`;
    return;
  }

  tbody.innerHTML = rides
    .map((r) => {
      const start = r.start_time.replace("T", " ").slice(0, 16);
      const end = r.end_time ? r.end_time.slice(11, 16) : "—";
      const routeText = r.route ? `${r.route} (${r.direction || ""})` : "Unknown";
      const statusBadge =
        r.status !== "confirmed"
          ? ` <span class="status-tag status-${escapeHtml(r.status)}">${escapeHtml(r.status.replaceAll("_", " "))}</span>`
          : "";
      const actionBtn =
        r.status === "deleted"
          ? `<button type="button" class="btn btn-secondary btn-xs" data-action="restore-ride" data-ride-id="${r.id}">Restore</button>`
          : `<button type="button" class="btn btn-secondary btn-xs" data-action="edit-ride" data-ride-id="${r.id}">Edit</button>`;
      return `
        <tr>
          <td class="mono">${escapeHtml(start)} &ndash; ${escapeHtml(end)}</td>
          <td><strong>${escapeHtml(routeText)}</strong>${r.is_guessed ? ' <span class="muted tiny">(guessed)</span>' : ""}${statusBadge}</td>
          <td>${escapeHtml(r.entry_stop)} &rarr; ${escapeHtml(r.exit_stop || "Unknown")}${r.note ? `<div class="muted tiny">Note: ${escapeHtml(r.note)}</div>` : ""}</td>
          <td class="mono">${escapeHtml(formatDuration(r.duration_seconds))}</td>
          <td>${actionBtn}</td>
        </tr>`;
    })
    .join("");
}

async function loadRuns() {
  const data = await api("/api/runs?limit=20");
  const container = $("runs-list");
  if (!data.runs.length) {
    container.innerHTML = `<p class="muted small">No sync runs recorded yet.</p>`;
    return;
  }
  container.innerHTML = data.runs
    .map((run) => {
      const statusTag =
        run.status !== "ok"
          ? `<span class="status-tag status-needs_review">${escapeHtml(run.status)}</span>`
          : "";
      return `
      <div class="run-item">
        <div class="run-item-top">
          <strong>#${run.id} · ${escapeHtml(run.trigger_type)} ${run.source_name ? `(${escapeHtml(run.source_name)})` : ""}</strong>
          ${statusTag}
        </div>
        <div class="muted tiny" style="margin-bottom:0.4rem">${escapeHtml(run.started_at)}</div>
        <pre>${escapeHtml(run.summary_text || run.error_message || "")}</pre>
      </div>`;
    })
    .join("");
}

function showRunOutput(title, text) {
  $("run-output-title").textContent = title;
  $("run-output-pre").textContent = text;
  $("run-output-box").classList.remove("hidden");
}

function openRideModal(rideId) {
  const ride =
    state.monthRides.find((r) => r.id === rideId) ||
    state.queueRides.find((r) => r.id === rideId);
  if (!ride) return;

  $("edit-ride-id").value = ride.id;
  $("modal-title").textContent = `Ride #${ride.id}`;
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

/* --- Event Listeners --- */

$("dev-login-btn").addEventListener("click", async () => {
  try {
    await api("/auth/dev-login", { method: "POST" });
    await bootstrap();
  } catch (err) {
    showToast(err.message);
  }
});

$("logout-btn").addEventListener("click", async () => {
  await api("/auth/logout", { method: "POST" });
  location.reload();
});

$("toggle-options-btn").addEventListener("click", () => {
  const box = $("sync-options");
  const open = box.classList.toggle("hidden") === false;
  $("toggle-options-btn").setAttribute("aria-expanded", String(open));
});

$("close-output-btn").addEventListener("click", () => {
  $("run-output-box").classList.add("hidden");
});

$("run-sync-btn").addEventListener("click", async () => {
  const btn = $("run-sync-btn");
  btn.disabled = true;
  btn.textContent = "Syncing myarc.ca…";
  try {
    const payload = {
      date_from: $("fetch-from").value || null,
      date_to: $("fetch-to").value || null,
      refresh_gtfs: $("opt-refresh-gtfs").checked,
      auto_pick_first: $("opt-auto-pick").checked,
      allow_time_shift: $("opt-allow-shift").checked,
    };
    const res = await api("/api/sync/fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    showRunOutput(`Transit Sync #${res.run.id} (${res.run.status})`, res.run.summary_text);
    showToast(res.run.status === "ok" ? "Transit sync complete." : res.run.error_message || "Sync finished with warning.");
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.textContent = "Run Transit Sync";
    btn.disabled = false;
  }
});

$("upload-arc-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const file = $("arc-file-input").files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  fd.append("refresh_gtfs", String($("opt-refresh-gtfs").checked));
  fd.append("auto_pick_first", String($("opt-auto-pick").checked));
  fd.append("allow_time_shift", String($("opt-allow-shift").checked));
  try {
    const res = await api("/api/sync/upload", { method: "POST", body: fd });
    showRunOutput(`Arc CSV Upload #${res.run.id}`, res.run.summary_text);
    $("arc-file-input").value = "";
    showToast("Arc CSV processed.");
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
});

$("upload-legacy-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const file = $("legacy-file-input").files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const res = await api("/api/import/legacy", { method: "POST", body: fd });
    showRunOutput(`Legacy Import #${res.run.id}`, res.run.summary_text);
    $("legacy-file-input").value = "";
    showToast(`Imported ${res.stats.imported} legacy rides.`);
    state.selectedMonth = null;
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
});

$("gtfs-chip").addEventListener("click", async () => {
  const chip = $("gtfs-chip");
  chip.textContent = "Refreshing ETS GTFS…";
  try {
    const res = await api("/api/gtfs/refresh", { method: "POST" });
    showToast(`GTFS refreshed (${res.feed_version || "ok"}, ${res.pattern_count} patterns).`);
    await refreshAll();
  } catch (err) {
    showToast(err.message);
    await refreshAll();
  }
});

$("reset-cooldown-btn").addEventListener("click", async () => {
  await api("/api/sync/reset-cooldown", { method: "POST" });
  showToast("myarc.ca login cooldown cleared.");
  await refreshAll();
});

// Delegated click handler for queue buttons, calendar bars, table actions, legend
document.addEventListener("click", async (e) => {
  const filterBtn = e.target.closest("[data-filter-key]");
  if (filterBtn) {
    const key = filterBtn.getAttribute("data-filter-key");
    state.routeFilter = state.routeFilter === key ? null : key;
    if (state.calendarData) renderCalendar(state.calendarData);
    return;
  }

  const actionEl = e.target.closest("[data-action]");
  if (!actionEl) return;
  const action = actionEl.getAttribute("data-action");
  const rideId = Number(actionEl.getAttribute("data-ride-id"));

  try {
    if (action === "pick-route") {
      await api(`/api/rides/${rideId}/disambiguate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          route: actionEl.getAttribute("data-route"),
          direction: actionEl.getAttribute("data-dir"),
        }),
      });
      showToast("Route saved.");
      await refreshAll();
    } else if (action === "apply-suggestion") {
      await api(`/api/rides/${rideId}/apply-suggestion`, { method: "POST" });
      showToast("Suggested exit applied.");
      await refreshAll();
    } else if (action === "edit-ride") {
      openRideModal(rideId);
    } else if (action === "delete-ride") {
      await api(`/api/rides/${rideId}?note=Deleted+from+queue`, { method: "DELETE" });
      showToast("Ride deleted (protected from re-sync).");
      await refreshAll();
    } else if (action === "restore-ride") {
      await api(`/api/rides/${rideId}/restore`, { method: "POST" });
      showToast("Ride restored.");
      await refreshAll();
    }
  } catch (err) {
    showToast(err.message);
  }
});

$("clear-filter-btn").addEventListener("click", () => {
  state.routeFilter = null;
  if (state.calendarData) renderCalendar(state.calendarData);
});

$("month-select").addEventListener("change", (e) => {
  state.selectedMonth = e.target.value;
  state.routeFilter = null;
  loadSelectedMonth();
});

$("prev-month-btn").addEventListener("click", () => shiftMonth(-1));
$("next-month-btn").addEventListener("click", () => shiftMonth(1));
$("show-deleted-toggle").addEventListener("change", () => loadSelectedMonth());

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const view = btn.getAttribute("data-view");
    state.activeView = view;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b === btn;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".view-pane").forEach((pane) => pane.classList.add("hidden"));
    $(`view-${view}`).classList.remove("hidden");
    if (view === "runs") {
      await loadRuns();
    }
  });
});

$("copy-text-btn").addEventListener("click", async () => {
  await navigator.clipboard.writeText($("plain-text-output").textContent);
  showToast("Copied text output to clipboard.");
});

$("modal-close-btn").addEventListener("click", () => $("ride-modal").close());
$("modal-cancel-btn").addEventListener("click", () => $("ride-modal").close());

$("ride-edit-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const rideId = Number($("edit-ride-id").value);
  const body = {
    route: $("edit-route").value.trim() || null,
    direction: $("edit-direction").value.trim() || null,
    entry_stop: $("edit-entry-stop").value.trim(),
    exit_stop: $("edit-exit-stop").value.trim() || null,
    start_time: $("edit-start-time").value.trim(),
    end_time: $("edit-end-time").value.trim() || null,
    note: $("edit-note").value.trim(),
    status: "confirmed",
  };
  try {
    await api(`/api/rides/${rideId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    $("ride-modal").close();
    showToast("Ride updated.");
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
});

$("modal-delete-btn").addEventListener("click", async () => {
  const rideId = Number($("edit-ride-id").value);
  const note = encodeURIComponent($("edit-note").value.trim() || "Manually deleted");
  try {
    await api(`/api/rides/${rideId}?note=${note}`, { method: "DELETE" });
    $("ride-modal").close();
    showToast("Ride soft-deleted.");
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  }
});

bootstrap();
