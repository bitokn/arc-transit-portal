/* Arc Transit Portal, the owner's private site. Plain script, no build step. names.js comes first. */
"use strict";

const state = {
  overview: null,
  months: [], // newest first, only months with rides
  month: null, // "YYYY-MM"
  view: "calendar",
  calendar: null,
  colors: new Map(), // "Route||Direction" -> fill, for the month on screen
  rides: [], // the same month, for the list and the dialogs
  runs: [],
  queue: [], // rides that need an answer
  askId: null, // the one on the card
  askAt: 0, // its place in the queue
  askedAt: 0, // when it came up, so that a double click does not answer the next one too
  routeFilter: null, // "Route||Direction"
  freshSince: null, // rides saved after this moment are shown arriving, once
};

const LATEST_RUNS = 20;

const $ = (id) => document.getElementById(id);

/* ---------- Text ---------- */

const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}" /></svg>`;

const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** A calendar date has no time zone. Noon UTC keeps it on the right day everywhere. */
function dateText(isoDate, options) {
  const noon = new Date(`${isoDate.slice(0, 10)}T12:00:00Z`);
  return noon.toLocaleDateString("en-US", { timeZone: "UTC", ...options });
}

const longDay = (iso) => dateText(iso, { weekday: "long", month: "long", day: "numeric" });
const shortDay = (iso) => dateText(iso, { weekday: "short", month: "short", day: "numeric" });
const plainDay = (iso) => dateText(iso, { month: "short", day: "numeric" });
const monthName = (month) => dateText(`${month}-15`, { month: "long", year: "numeric" });
const monthOnly = (month) => dateText(`${month}-15`, { month: "long" });
const clock = (iso) => String(iso || "").slice(11, 16);

/** Server timestamps are UTC. People read them in the portal's own time zone. */
function momentText(utc) {
  const timeZone = state.overview?.local_tz || "America/Edmonton";
  const at = new Date(utc);
  const day = at.toLocaleDateString("sv-SE", { timeZone });
  const time = at.toLocaleTimeString("en-GB", { timeZone, hour: "2-digit", minute: "2-digit" });
  const today = state.overview?.today;
  if (day === today) return `today at ${time}`;
  if (day === shiftDate(today, -1)) return `yesterday at ${time}`;
  return `${plainDay(day)} at ${time}`;
}

function shiftDate(isoDate, days) {
  if (!isoDate) return "";
  const d = new Date(`${isoDate}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

/** Error messages from the server carry raw UTC timestamps. */
function withLocalTimes(text) {
  return String(text || "").replace(
    /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})/g,
    (utc) => momentText(utc)
  );
}

/* ---------- Routes and their colours ---------- */

const routeKey = (r) => `${r.route || NO_ROUTE}||${r.direction || NO_DIRECTION}`;

function routeText(r) {
  if (!hasRoute(r)) return "Route not known yet";
  return [r.route, directionText(r)].filter(Boolean).join(" ");
}

function fill(r) {
  const color = hasRoute(r) ? state.colors.get(routeKey(r)) : null;
  return /^#[0-9a-f]{6}$/i.test(color || "") ? `--c:${color};--on:${textOn(color)}` : "";
}

function badge(r) {
  if (!hasRoute(r)) return `<span class="badge badge-unknown">?</span>`;
  return `<span class="badge" style="${fill(r)}">${escapeHtml(shortRoute(r.route))}</span>`;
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
  const end = r.exit_stop
    ? `<li>${escapeHtml(stopText(r.exit_stop))}</li>`
    : `<li class="leg-none">No exit tap</li>`;
  return `<ol class="leg ${r.exit_stop ? "" : "leg-open"}"><li>${escapeHtml(stopText(r.entry_stop))}</li>${end}</ol>`;
}

function rideCardHtml(r) {
  const about = [rideTimes(r), lengthText(r.duration_seconds), r.is_guessed ? "guessed" : ""];
  const name = hasRoute(r) ? directionText(r) : routeText(r);
  return `
    <div class="ride-top">${badge(r)}<span>${escapeHtml(name)}</span></div>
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
      Promise.resolve(action.run()).catch(showError);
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

const showError = (err) => showToast(withLocalTimes(err.message), { isBad: true });

/** Shows that a button is working and gives it back its label however the work ends. */
async function whileBusy(btn, work) {
  btn.disabled = true;
  btn.classList.add("is-busy");
  try {
    await work();
  } catch (err) {
    showError(err);
  } finally {
    btn.classList.remove("is-busy");
    btn.disabled = false;
    if (state.overview) renderStatus(); // Sync stays off while it is paused
    if (document.activeElement === document.body) btn.focus({ preventScroll: true });
  }
}

/* ---------- Server ---------- */

async function api(url, options = {}) {
  let resp;
  try {
    resp = await fetch(url, { credentials: "same-origin", ...options });
  } catch {
    throw new Error("The server did not answer. Check your connection and try again.");
  }
  if (resp.status === 401) {
    await showSignIn();
    throw new Error("You were signed out. Please sign in again.");
  }
  const isJson = (resp.headers.get("content-type") || "").includes("application/json");
  if (!resp.ok) {
    const body = isJson ? await resp.json().catch(() => ({})) : {};
    const detail = typeof body.detail === "string" ? body.detail : "";
    throw new Error(detail || `The server could not do that (error ${resp.status}).`);
  }
  return isJson ? resp.json() : resp.text();
}

const sendJson = (method, url, body) =>
  api(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

const saveRide = (id, changes) => sendJson("PATCH", `/api/rides/${id}`, changes);

/* ---------- Signing in ---------- */

function showScreen(id) {
  for (const screen of ["loading-screen", "login-screen", "app-shell"]) {
    $(screen).hidden = screen !== id;
  }
}

async function showSignIn(me = null) {
  const info = me || (await fetch("/api/me").then((r) => r.json(), () => ({})));
  $("google-login-btn").classList.toggle("hidden", !info.google_oauth_configured);
  $("oauth-warning").classList.toggle("hidden", Boolean(info.google_oauth_configured));
  $("dev-login-btn").classList.toggle("hidden", !info.dev_auth_enabled);
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  showScreen("login-screen");
}

async function bootstrap() {
  $("retry-btn").classList.add("hidden");
  $("loading-text").textContent = "Loading…";
  showScreen("loading-screen");
  try {
    const me = await api("/api/me");
    if (!me.authenticated) {
      await showSignIn(me);
      return;
    }
    $("user-email-label").textContent = me.user.email;
    await refreshAll();
    showScreen("app-shell");
  } catch (err) {
    if (!$("login-screen").hidden) return;
    $("loading-text").textContent = err.message;
    $("retry-btn").classList.remove("hidden");
  }
}

/* ---------- Loading ---------- */

const homeMonth = () => state.months[0]?.month || state.overview.today.slice(0, 7);

/** Reads everything again. */
async function refreshAll() {
  const [overview, queue, runs] = await Promise.all([
    api("/api/overview"),
    api("/api/queue"),
    api(`/api/runs?limit=${LATEST_RUNS}`),
  ]);
  state.overview = overview;
  state.months = overview.months || [];
  state.queue = queue.rides || [];
  state.runs = runs.runs || [];
  if (!state.month) {
    const place = /^#(\d{4}-(?:0[1-9]|1[0-2]))?\/?(table|text)?$/.exec(location.hash);
    state.month = place?.[1] || homeMonth();
    if (place?.[2]) showView(place[2]);
  }
  pickQuestion();
  renderStatus();
  renderRuns();
  await loadMonth();
}

let monthRequest = 0;

async function loadMonth() {
  const request = ++monthRequest;
  const { month } = state;
  const [year, monthNumber] = month.split("-").map(Number);
  renderMonthPicker();
  $("calendar-grid").setAttribute("aria-busy", "true");

  try {
    const [calendar, { rides }] = await Promise.all([
      api(`/api/calendar/${year}/${monthNumber}`),
      api(`/api/rides?month=${month}&include_deleted=${$("show-deleted-toggle").checked}`),
    ]);
    if (request !== monthRequest) return; // a newer click already asked for another month
    state.calendar = calendar;
    state.colors = new Map(calendar.legend.map((item) => [routeKey(item), item.color]));
    state.rides = rides;
    for (const link of document.querySelectorAll("[data-download]")) {
      link.href =
        link.dataset.download === "png"
          ? `/api/export/png/${year}/${monthNumber}`
          : `/api/export/csv?month=${month}`;
    }
    renderMonth();
    renderQueue(); // its badges use the month's colours
    if ($("ride-modal").open) openRide(openedRide.id);
    rememberPlace();
  } finally {
    if (request === monthRequest) $("calendar-grid").removeAttribute("aria-busy");
  }
}

/** Reloading the page keeps the month and view, except that the newest month needs no address. */
function rememberPlace() {
  const month = state.month === homeMonth() ? "" : state.month;
  const view = state.view === "calendar" ? "" : `/${state.view}`;
  history.replaceState(null, "", month || view ? `#${month}${view}` : location.pathname);
}

/* ---------- Top bar and notices ---------- */

function lastSyncHtml() {
  const last = state.runs.find((run) => run.trigger_type === "arc_fetch" && run.status !== "running");
  if (!last) return "";
  const when = escapeHtml(momentText(last.started_at));
  if (last.status === "error") return `Sync failed ${when}`;
  const result = last.added_count ? plural(last.added_count, "new ride") : "nothing new";
  return `Synced ${when}<span class="wide-only">, ${result}</span>`;
}

function renderStatus() {
  const ov = state.overview;
  const canSync = ov.can_fetch_myarc;
  const paused = canSync && ov.myarc_cooldown_until;
  const isEmpty = state.months.length === 0;

  // The very first screen has the two buttons in the middle instead of at the top.
  $("empty-panel").classList.toggle("hidden", !isEmpty);
  $("month").classList.toggle("hidden", isEmpty);
  $("empty-text").textContent = canSync
    ? "Get your rides from myarc.ca, or import a file that you downloaded there."
    : "Import the transaction history that you downloaded from myarc.ca.";
  $("empty-sync-btn").classList.toggle("hidden", !canSync);
  $("empty-import-btn").classList.toggle("btn-primary", !canSync);

  $("run-sync-btn").classList.toggle("hidden", !canSync || isEmpty);
  $("toggle-options-btn").classList.toggle("hidden", isEmpty);
  $("toggle-options-btn").classList.toggle("btn-primary", !canSync);
  for (const id of ["run-sync-btn", "empty-sync-btn"]) $(id).disabled = Boolean(paused);
  $("fetch-range-form").classList.toggle("hidden", !canSync);
  $("sync-range-hint").textContent = ov.myarc_configured
    ? `Sync covers ${plainDay(ov.default_fetch_from)} to ${plainDay(ov.default_fetch_to)} by itself. Pick dates here to go further back.`
    : NOT_SET_UP;
  $("run-range-btn").disabled = !ov.myarc_configured || Boolean(paused);
  $("fetch-from").value ||= ov.default_fetch_from;
  $("fetch-to").value ||= ov.default_fetch_to;
  $("last-sync").innerHTML = lastSyncHtml();

  $("cooldown-banner").classList.toggle("hidden", !paused);
  if (paused) {
    $("cooldown-text").textContent =
      `myarc.ca did not accept the saved password, so syncing is paused until ${momentText(paused).replace("today at ", "")}. ` +
      "Check that you can still sign in on myarc.ca with it. Trying a wrong password again can lock your account.";
  }

  const g = ov.gtfs || {};
  const day = (d) => (d ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}` : "");
  const dates = [g.feed_start_date, g.feed_end_date]
    .filter(Boolean)
    .map((d) => dateText(day(d), { month: "short", day: "numeric", year: "numeric" }));
  $("timetable-dates").textContent = g.has_patterns
    ? dates.join(" – ") || `Version ${g.feed_version}`
    : "Not downloaded yet";
  $("timetable-checked").textContent = g.has_patterns
    ? `Downloaded ${g.age_days < 1 ? "in the last day" : `${plural(Math.round(g.age_days), "day")} ago`}`
    : "";
  const problem = g.has_patterns
    ? g.is_stale && "The saved ETS timetable is old, so new routes may not be recognised."
    : "There is no ETS timetable yet, so bus routes cannot be recognised.";
  $("timetable-banner").classList.toggle("hidden", !problem);
  $("timetable-text").textContent = problem || "";
}

/* ---------- Month ---------- */

function renderMonthPicker() {
  const known = new Map(state.months.map((m) => [m.month, m.total_rides]));
  if (!known.has(state.month)) known.set(state.month, 0);
  const options = [...known].sort(([a], [b]) => b.localeCompare(a));
  $("month-select").innerHTML = options
    .map(
      ([month, rides]) =>
        `<option value="${month}" ${month === state.month ? "selected" : ""}>${monthName(month)} (${plural(rides, "ride")})</option>`
    )
    .join("");

  const name = monthName(state.month);
  $("cal-month-title").textContent = name;
  $("save-heading").textContent = `Download ${monthOnly(state.month)}`;
  document.title = `${name} · Arc Transit Portal`;

  const oldest = state.months.at(-1)?.month || state.month;
  const home = homeMonth();
  const thisMonth = state.overview.today.slice(0, 7);
  $("prev-month-btn").disabled = state.month <= oldest;
  $("next-month-btn").disabled = state.month >= (home > thisMonth ? home : thisMonth);
  $("this-month-btn").classList.toggle("hidden", state.month === home);
  $("this-month-btn").textContent = `Back to ${monthOnly(home)}`;
}

function showMonth(month) {
  state.month = month;
  return loadMonth().catch(showError);
}

function shiftMonth(step) {
  const [y, m] = state.month.split("-").map(Number);
  showMonth(new Date(Date.UTC(y, m - 1 + step, 15)).toISOString().slice(0, 7));
}

const monthRides = () => state.rides.filter((r) => r.status !== "deleted");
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
  renderStats();
  renderCalendar();
  renderRoutes();
  renderList();
  renderText();
  if ($("day-modal").open) renderDay($("day-modal").dataset.date);
}

function renderStats() {
  const rides = monthRides();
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

function chipHtml(r, isNew) {
  const [route, more] = !hasRoute(r)
    ? ["?", ""]
    : [shortRoute(r.route), r.route.slice(shortRoute(r.route).length)];
  const classes = [
    "chip",
    hasRoute(r) ? "" : "chip-unknown",
    r.is_guessed ? "is-guessed" : "",
    isShown(r) ? "" : "is-dim",
    isNew ? "is-new" : "",
  ];
  const label = `${routeText(r)}, ${rideTimes(r)}, ${r.entry_stop} to ${r.exit_stop || "an unknown stop"}${r.is_guessed ? ", guessed" : ""}`;
  return `<button type="button" tabindex="-1" class="${classes.filter(Boolean).join(" ")}" style="${fill(r)}" data-action="open-ride" data-ride-id="${r.id}" data-key="${escapeHtml(routeKey(r))}" aria-label="${escapeHtml(label)}"><span>${escapeHtml(route)}<span class="chip-more">${escapeHtml(more)}</span></span><span class="chip-time">${escapeHtml(r.time_label)}</span></button>`;
}

function renderCalendar() {
  const { weeks, days, month_key: month } = state.calendar;
  const { today } = state.overview;
  const firstColumn = weeks[0].findIndex(Boolean) + 1;
  const savedAt = new Map(state.rides.map((r) => [r.id, r.created_at]));
  const grid = $("calendar-grid");

  grid.style.setProperty("--weeks", weeks.length);
  const html = weeks
    .flat()
    .filter(Boolean)
    .map((day) => {
      const date = `${month}-${String(day).padStart(2, "0")}`;
      const rides = days[day] || [];
      const kind = rides.length ? "day-ridden" : date > today ? "day-ahead" : "day-rest";
      const opener = rides.length
        ? `<button type="button" class="cover day-open" tabindex="-1" data-action="open-day" data-date="${date}" aria-label="${longDay(date)}, ${plural(rides.length, "ride")}"></button>`
        : "";
      const chips = rides
        .map((r) => chipHtml(r, state.freshSince && savedAt.get(r.id) >= state.freshSince))
        .join("");
      return `
        <li class="day ${kind} ${date === today ? "day-today" : ""}" ${day === 1 ? `style="grid-column-start:${firstColumn}"` : ""}>
          ${opener}
          <time class="day-num" datetime="${date}">${day}</time>
          ${rides.length ? `<div class="day-rides">${chips}</div>` : ""}
        </li>`;
    })
    .join("");
  redraw(grid, html);

  // One stop for the Tab key; the arrow keys move between days from there.
  const openers = [...grid.querySelectorAll(".day-open")];
  const start = openers.find((b) => b === document.activeElement || b.dataset.date === today);
  if (openers.length) (start || openers.at(-1)).tabIndex = 0;

  if (state.freshSince) {
    state.freshSince = null;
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
  const ride = findRide(Number(chip.dataset.rideId));
  if (!ride) return;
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
  for (const r of monthRides()) {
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
  $("guess-hint").classList.toggle("hidden", !monthRides().some((r) => r.is_guessed));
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
    ? `<button type="button" class="btn" data-action="restore-ride" data-ride-id="${r.id}" aria-label="Restore ${what}">Restore</button>`
    : `<button type="button" class="cover" data-action="open-ride" data-ride-id="${r.id}" aria-label="Change ${what}"></button>`;
  const exit = r.exit_stop ? stopText(r.exit_stop) : "not recorded";
  return `
    <li class="trip ${isGone ? "trip-gone" : ""}">
      <span class="trip-time">${clock(r.start_time)}${r.end_time ? `<span> – ${clock(r.end_time)}</span>` : ""}</span>
      ${badge(r)}
      <div class="trip-where">
        <strong>${escapeHtml(hasRoute(r) ? directionText(r) || r.route : routeText(r))}</strong>
        ${flag ? `<span class="trip-flag ${STATUS_FLAGS[r.status] ? "trip-flag-ask" : ""}">${flag}</span>` : ""}
        <p>${escapeHtml(stopText(r.entry_stop))} <span>→ ${escapeHtml(exit)}</span></p>
        ${r.note ? `<p>Note: ${escapeHtml(r.note)}</p>` : ""}
      </div>
      <span class="trip-long">${lengthText(r.duration_seconds)}</span>
      ${button}
    </li>`;
}

function renderList() {
  const shown = state.rides.filter(isShown).sort((a, b) => b.start_time.localeCompare(a.start_time));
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
    return `${rideTimes(r)}: ${routeText(r)}, ${r.entry_stop} to ${r.exit_stop || "an unknown stop"}${about && ` (${about})`}`;
  };
  const rides = monthRides().filter(isShown).sort((a, b) => a.start_time.localeCompare(b.start_time));
  $("plain-text-output").textContent =
    byDay(rides)
      .map(([day, items]) => [longDay(day), ...items.map(line)].join("\n"))
      .join("\n\n") || "No rides this month.";
}

/* ---------- One day ---------- */

function renderDay(date) {
  const day = state.calendar.days[Number(date.slice(8))] || [];
  const rides = day.map((r) => findRide(r.id)).filter(Boolean);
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
          <button type="button" class="cover" data-action="open-ride" data-ride-id="${r.id}" aria-label="${escapeHtml(`Change ${routeText(r)}, ${rideTimes(r)}`)}"></button>
        </li>`
    )
    .join("");
  redraw($("day-list"), html);
  if (!dialog.open) dialog.showModal();
}

/* ---------- Questions ---------- */

const WAITING = ["needs_disambiguation", "needs_review", "incomplete"];
const isWaiting = (r) => WAITING.includes(r.status);

const findRide = (id) => [...state.rides, ...state.queue].find((r) => r.id === id);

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

const questionFor = (r) =>
  (QUESTIONS[r.review_reason] || (() => ({ title: "Which route was it?", needs: "route" })))(r);

function optionHtml(ride, { action, name, why, route = null, direction = null }) {
  const mark = route ? badge({ route, direction }) : "";
  return `
    <button type="button" class="option" data-action="${action}" data-ride-id="${ride.id}" data-route="${escapeHtml(route)}" data-direction="${escapeHtml(direction)}">
      ${mark}<span class="option-name">${escapeHtml(name)}</span>${why ? `<span class="option-why">${escapeHtml(why)}</span>` : ""}
    </button>`;
}

function routeOptionHtml(ride, c) {
  const times = (n) => (n === 1 ? "once" : `${n} times`);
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

/** The likely answers as buttons, best one first. */
function optionsHtml(r, needs) {
  if (needs === "pick") return (r.candidate_routes || []).map((c) => routeOptionHtml(r, c)).join("");
  if (needs === "times") return optionHtml(r, { action: "confirm-ride", name: "Yes, they are right" });
  if (needs === "ride") return optionHtml(r, { action: "delete-ride", name: "No, leave it out" });
  const exit = needs === "exit" && r.suggested_exit;
  if (!exit) return "";
  return optionHtml(r, {
    action: "accept-exit",
    route: exit.route,
    direction: exit.direction,
    name: stopText(exit.exit_stop),
    why: `Your usual ride from here, about ${lengthText(exit.duration_seconds)}`,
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
    <form class="ask-form ${isFolded ? "hidden" : ""}" data-ride-id="${r.id}" data-needs="${isStop ? (needs === "entry" ? "entry" : "exit") : "route"}" novalidate>
      ${isStop ? input(stop[needs]) : input("Route", "4 Capilano")}
      ${time}
      <button type="submit" class="btn">Save</button>
      <p class="field-error" role="alert"></p>
      <datalist id="${list}"></datalist>
    </form>`;
}

const linkHtml = (r, action, text, kind = "") =>
  `<button type="button" class="link ${kind}" data-action="${action}" data-ride-id="${r.id}">${text}</button>`;

function askHtml(r, place) {
  const { detail, needs } = questionFor(r);
  const options = optionsHtml(r, needs);
  // Where the likely answers are listed, the field for any other one waits behind a link.
  const other = options && { pick: "Another route", exit: "Another stop" }[needs];
  const details = needs === "times" ? "Change the times" : "More details";
  return `
    ${detail ? `<p>${escapeHtml(detail)}</p>` : ""}
    ${legHtml(r)}
    ${place === "card" ? `<p>${escapeHtml(rideWhen(r))}</p>` : ""}
    ${options ? `<div class="options">${options}</div>` : ""}
    ${fieldHtml(r, needs, place, Boolean(other))}
    <footer>
      ${other ? linkHtml(r, "type-answer", other) : linkHtml(r, "ride-details", details)}
      ${needs === "ride" ? "" : linkHtml(r, "delete-ride", "Not a ride", "link-bad push")}
    </footer>`;
}

/** Keeps the card on the same ride. Once that is answered, the next one takes its place. */
function pickQuestion() {
  const at = state.queue.findIndex((r) => r.id === state.askId);
  const isNext = at < 0 && state.askId !== null;
  state.askAt = Math.max(0, Math.min(at < 0 ? state.askAt : at, state.queue.length - 1));
  state.askId = state.queue[state.askAt]?.id ?? null;
  if (isNext) state.askedAt = performance.now();
}

function renderQueue() {
  const { queue, askAt } = state;
  const box = $("queue-section");
  const card = $("queue-list");
  const hadFocus = card.contains(document.activeElement);
  const wasHidden = box.classList.contains("hidden");
  box.classList.toggle("hidden", queue.length === 0);
  $("queue-heading").textContent =
    queue.length === 1 ? "1 ride needs your answer" : `${queue.length} rides need your answer`;
  // Beside the calendar there is room for the question; above it, on a phone, it stays folded.
  if (wasHidden) box.open = window.matchMedia("(min-width: 1120px)").matches;

  const ride = queue[askAt];
  const arrow = (step, name, label) => `
      <button type="button" class="btn btn-quiet btn-icon" data-action="show-question" data-step="${step}"
        aria-label="${label}, ${askAt + 1 + step} of ${queue.length}" ${queue[askAt + step] ? "" : "disabled"}>${icon(name)}</button>`;
  const html = ride
    ? `
    <article class="ask" tabindex="-1" aria-label="${escapeHtml(questionFor(ride).title)}">
      ${queue.length > 1 ? `<div class="pager"><span>${askAt + 1} of ${queue.length}</span>${arrow(-1, "prev", "Previous question")}${arrow(1, "next", "Next question")}</div>` : ""}
      <h4>${escapeHtml(questionFor(ride).title)}</h4>
      ${askHtml(ride, "card")}
    </article>`
    : "";
  if (card.dataset.html !== html) {
    card.dataset.html = html; // what somebody is typing stays, unless the question changed
    card.innerHTML = html;
    if (hadFocus) (card.querySelector(".ask") || $("main")).focus({ preventScroll: true });
    if (box.open) fillNames(card);
  }
  markAsked();
}

const isOnCard = (el) => $("queue-list").contains(el);

/** Outlines the bar that the card asks about. */
function markAsked() {
  const isOpen = $("queue-section").open;
  for (const chip of $("calendar-grid").querySelectorAll(".chip")) {
    chip.classList.toggle("is-asked", isOpen && Number(chip.dataset.rideId) === state.askId);
  }
}

/** Going through the questions takes the calendar along to the month they are about. */
async function followQuestion() {
  const month = state.queue[state.askAt]?.start_time.slice(0, 7);
  if (month && month !== state.month) await showMonth(month);
}

async function showQuestion(step) {
  state.askAt += step;
  state.askId = state.queue[state.askAt].id;
  renderQueue();
  await followQuestion();
}

/* ---------- Answers ---------- */

const namesFor = new Map(); // ride -> what the timetable offers for it

/** Stops where a ride can have begun or ended, and every route. Without the timetable, the names of
 *  the month on screen. */
function choicesFor(ride) {
  const key = [ride.id, ride.entry_stop, ride.exit_stop, ride.start_time].join("|");
  if (!namesFor.has(key)) {
    const rides = monthRides();
    const fallback = {
      entry_stops: [...new Set(rides.map((r) => r.entry_stop))],
      exit_stops: [...new Set(rides.map((r) => r.exit_stop).filter(Boolean))],
      routes: state.calendar.legend.filter(hasRoute),
    };
    const request = api(`/api/rides/${ride.id}/choices`).then(
      (found) =>
        Object.fromEntries(Object.entries(found).map(([name, items]) => [name, items.length ? items : fallback[name]])),
      () => {
        namesFor.delete(key);
        return fallback;
      }
    );
    namesFor.set(key, request);
  }
  return namesFor.get(key);
}

const datalist = (names) => names.map((name) => `<option value="${escapeHtml(name)}"></option>`).join("");

/** Loads the suggestions for the field of a question that is on screen. */
async function fillNames(container) {
  const form = container.querySelector(".ask-form:not(.hidden)");
  if (!form) return;
  const names = await choicesFor(findRide(Number(form.dataset.rideId)));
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

/** What to send to put a ride back the way it was. */
function undo(ride) {
  const asks = isWaiting(ride);
  const { entry_stop, exit_stop, start_time, end_time, note, status, is_guessed } = ride;
  const { route, direction } = asks ? { route: null, direction: null } : ride;
  const before = { entry_stop, exit_stop, start_time, end_time, note, status, is_guessed, route, direction };
  const run = async () => {
    const isBack = asks && !state.queue.some((r) => r.id === ride.id);
    await saveRide(ride.id, before);
    if (asks) state.askId = ride.id;
    await refreshAll();
    showToast(isBack ? "Undone. The question is back." : "Undone.");
  };
  return { label: "Undo", run };
}

// What to say when an answer leads to another question about the same ride.
const NEXT_QUESTION = {
  multiple_routes: "Saved. Several routes go there, so pick yours.",
  no_matching_route: "Saved, but the timetable has no route between these stops.",
};

/** Saves a change to a ride, shows what became of it, and offers to take it back. */
async function change(ride, changes, { isFromCard = false } = {}) {
  const isNote = !changes.status; // a note answers nothing
  const isAnswer = isWaiting(ride);
  const { ride: saved } = await saveRide(ride.id, changes);
  const stillAsks = !isNote && isWaiting(saved);
  if (stillAsks) openedRide.inFull = false;
  else $("ride-modal").close();
  await refreshAll();
  if (isFromCard) await followQuestion();

  let text = isAnswer || changes.route ? `Saved as ${routeText(saved)}.` : "Ride saved.";
  if (stillAsks) text = NEXT_QUESTION[saved.review_reason] || "Saved. One more question about this ride.";
  if (isNote) text = "Note saved.";
  showToast(text, { action: undo(ride) });
}

async function answerTyped(form) {
  const ride = findRide(Number(form.dataset.rideId));
  const { answer, clock: time } = form.elements;
  const { needs } = form.dataset;
  const names = await choicesFor(ride);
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
  await change(ride, { ...changes, status: "confirmed" }, { isFromCard: isOnCard(form) });
}

async function deleteRide(id, note = "") {
  const wasAsked = isWaiting(findRide(id));
  $("ride-modal").close();
  await api(`/api/rides/${id}?note=${encodeURIComponent(note)}`, { method: "DELETE" });
  await refreshAll();
  const run = () => {
    if (wasAsked) state.askId = id;
    return restoreRide(id);
  };
  showToast("Ride deleted. Syncing will not bring it back.", { action: { label: "Undo", run } });
}

async function restoreRide(id) {
  await api(`/api/rides/${id}/restore`, { method: "POST" });
  await refreshAll();
  showToast("Ride restored.");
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
  const title = asks ? questionFor(ride).title : hasRoute(ride) ? directionText(ride) || ride.route : routeText(ride);
  $("modal-title").innerHTML = `${asks ? "" : badge(ride)}<span>${escapeHtml(title)}</span>`;
  $("modal-when").textContent = rideWhen(ride);
  $("modal-question").classList.toggle("hidden", !asks);
  $("modal-question").innerHTML = asks ? askHtml(ride, "dialog") : "";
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
  choicesFor(ride).then((names) => {
    $("known-routes").innerHTML = datalist(names.routes.map(routeText));
    $("known-entry-stops").innerHTML = datalist(names.entry_stops);
    $("known-exit-stops").innerHTML = datalist(names.exit_stops);
  });
}

/** Sends only what was changed, so that the rest stays as it is. */
async function saveForm() {
  const ride = findRide(openedRide.id);
  const now = formValues();
  const isChanged = (...names) => names.some((name) => now[name] !== openedRide.before[name]);
  const names = await choicesFor(ride);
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
  if (Object.keys(changes).length) await change(ride, changes);
  else $("ride-modal").close();
}

function showFormError(err) {
  $("modal-error").textContent = withLocalTimes(err.message);
  $("modal-error").classList.remove("hidden");
}

/* ---------- Syncs and imports ---------- */

const NOT_SET_UP = "Sync is not set up: MYARC_EMAIL and MYARC_PASSWORD are empty on the server.";

function describeRun(run) {
  const { added_count: added, upgraded_count: updated, skipped_count: known } = run;
  const asks = run.disambiguate_count + run.review_count;
  const problem = withLocalTimes(run.error_message);
  if (run.status === "running") return { icon: "sync", title: "Still running", text: "" };
  if (run.status === "error") {
    const what = run.trigger_type === "arc_fetch" ? "The sync did not work" : "The import did not work";
    return { icon: "alert", tone: "bad", title: what, text: problem || withLocalTimes(run.summary_text) };
  }
  if (run.status === "warning" && !(added + updated + known)) {
    return { icon: "alert", tone: "warn", title: "Nothing was saved", text: problem };
  }
  const gotExit = (n) => `${plural(n, "ride")} now ${n === 1 ? "has its" : "have their"} exit`;
  const parts = [];
  if (added && updated) parts.push(gotExit(updated));
  if (known) parts.push(`${known} already saved`);
  if (asks) parts.push(`${asks} ${asks === 1 ? "needs" : "need"} your answer`);
  return {
    icon: problem ? "alert" : "check",
    tone: problem ? "warn" : "good",
    title: added ? plural(added, "new ride") : updated ? gotExit(updated) : "No new rides",
    text: [parts.length ? `${parts.join(", ")}.` : "", problem].filter(Boolean).join(" "),
  };
}

const openRuns = () => $("runs-modal").showModal();

/** Runs a sync or an import, says what it did, and shows the new rides arriving. */
async function importRides(btn, working, request) {
  $("sync-options").close();
  $("run-output-box").classList.add("hidden");
  showToast(working, { isBusy: true });
  await whileBusy(btn, async () => {
    const { run } = await request();
    if (run.added_count) {
      // New rides are in the newest month, wherever you were looking before.
      state.freshSince = run.started_at;
      state.month = null;
      history.replaceState(null, "", location.pathname);
    }
    await refreshAll();

    const { tone, title, text } = describeRun(run);
    if (tone === "good") {
      showToast([`${title}.`, text].filter(Boolean).join(" "), { action: { label: "Details", run: openRuns } });
      return;
    }
    // A problem stays on the page until it is closed.
    hideToast();
    $("run-output-box").className = `note note-${tone}`;
    $("run-output-title").textContent = title;
    $("run-output-text").textContent = text;
    window.scrollTo({ top: 0 });
  });
}

const importSettings = () => ({
  refresh_gtfs: $("opt-refresh-gtfs").checked,
  auto_pick_first: $("opt-auto-pick").checked,
  allow_time_shift: $("opt-allow-shift").checked,
});

const NO_SETTINGS = { refresh_gtfs: false, auto_pick_first: false, allow_time_shift: false };

function sync(btn, options) {
  if (!state.overview.myarc_configured) {
    showToast(NOT_SET_UP, { isBad: true });
    return;
  }
  importRides(btn, "Syncing with myarc.ca. This can take a minute.", () =>
    sendJson("POST", "/api/sync/fetch", options)
  );
}

function upload(input, url, settings) {
  const file = input.files[0];
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  for (const [name, value] of Object.entries(settings)) form.append(name, String(value));
  importRides($("toggle-options-btn"), `Importing ${file.name}…`, () => api(url, { method: "POST", body: form }));
  input.value = "";
}

function renderRuns() {
  const heading = (run) => {
    if (run.trigger_type !== "arc_fetch") return run.source_name || "A file";
    const dates = [run.date_from, run.date_to].filter(Boolean).map(plainDay);
    return dates.length ? `myarc.ca, ${dates.join(" to ")}` : "myarc.ca";
  };
  $("runs-list").innerHTML =
    state.runs
      .map((run) => {
        const { icon: name, title, text } = describeRun(run);
        const log = run.status !== "error" && run.summary_text;
        return `
          <article class="run run-${escapeHtml(run.status)}">
            ${icon(name)}
            <div>
              <p class="run-title">${escapeHtml(title)}</p>
              ${text ? `<p>${escapeHtml(text)}</p>` : ""}
              <small>${escapeHtml(heading(run))}</small>
            </div>
            <time datetime="${escapeHtml(run.started_at)}">${escapeHtml(capital(momentText(run.started_at)))}</time>
            ${log ? `<details><summary>Show every line</summary><pre class="log" tabindex="0">${escapeHtml(withLocalTimes(run.summary_text))}</pre></details>` : ""}
          </article>`;
      })
      .join("") || `<p class="empty">No syncs or imports yet.</p>`;
}

/* ---------- Actions ---------- */

const ACTIONS = {
  "open-day": (el) => renderDay(el.dataset.date),
  "open-ride": (el, id) => openRide(id, { inFull: false }),
  "ride-details": (el, id) => openRide(id, { inFull: true }),
  "filter-route": (el) => setRouteFilter(state.routeFilter === el.dataset.key ? null : el.dataset.key),
  "show-question": (el) => showQuestion(Number(el.dataset.step)),
  "type-answer": (el, id) => {
    const box = el.closest(".ask, .ask-body");
    box.querySelector(".ask-form").classList.remove("hidden");
    box.querySelector("[name=answer]").focus();
    el.outerHTML = linkHtml(findRide(id), "ride-details", "More details");
    return fillNames(box);
  },
  "pick-route": (el, id) => {
    const { route, direction } = el.dataset;
    return change(findRide(id), { route, direction, status: "confirmed" }, { isFromCard: isOnCard(el) });
  },
  "confirm-ride": (el, id) =>
    change(findRide(id), { status: "confirmed" }, { isFromCard: isOnCard(el) }),
  "accept-exit": async (el, id) => {
    const ride = findRide(id);
    await api(`/api/rides/${id}/apply-suggestion`, { method: "POST" });
    $("ride-modal").close();
    await refreshAll();
    showToast(`Saved with ${ride.suggested_exit.exit_stop} as a guess.`, { action: undo(ride) });
  },
  "delete-ride": (el, id) => deleteRide(id),
  "restore-ride": (el, id) => restoreRide(id),
};

const atWork = new WeakSet();

document.addEventListener("click", async (e) => {
  const el = e.target.closest("[data-action]");
  if (!el || atWork.has(el)) return;
  const isAnswer = isOnCard(el) && el.dataset.action !== "show-question";
  if (isAnswer && performance.now() - state.askedAt < 400) return;
  hideTip();
  atWork.add(el);
  try {
    await ACTIONS[el.dataset.action](el, Number(el.dataset.rideId));
  } catch (err) {
    showError(err);
  } finally {
    atWork.delete(el);
  }
});

document.addEventListener("submit", async (e) => {
  const form = e.target.closest(".ask-form");
  if (!form) return;
  e.preventDefault();
  if (atWork.has(form)) return;
  atWork.add(form);
  form.querySelector(".field-error").textContent = "";
  try {
    await answerTyped(form);
  } catch (err) {
    form.querySelector(".field-error").textContent = withLocalTimes(err.message);
  } finally {
    atWork.delete(form);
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

/* ---------- Events ---------- */

for (const [type, listener] of [
  ["pointerenter", () => clearTimeout(showToast.timer)],
  ["focusin", () => clearTimeout(showToast.timer)],
  ["pointerleave", startToastTimer],
  ["focusout", startToastTimer],
]) {
  $("toast").addEventListener(type, listener);
}

$("retry-btn").addEventListener("click", bootstrap);

$("dev-login-btn").addEventListener("click", (e) =>
  whileBusy(e.currentTarget, async () => {
    await api("/auth/dev-login", { method: "POST" });
    await bootstrap();
  })
);

$("logout-btn").addEventListener("click", (e) =>
  whileBusy(e.currentTarget, async () => {
    await api("/auth/logout", { method: "POST" });
    location.reload();
  })
);

for (const id of ["run-sync-btn", "empty-sync-btn"]) {
  $(id).addEventListener("click", (e) =>
    sync(e.currentTarget, { date_from: null, date_to: null, ...NO_SETTINGS })
  );
}

$("fetch-range-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const dates = { date_from: $("fetch-from").value, date_to: $("fetch-to").value };
  sync($("run-sync-btn"), { ...dates, ...importSettings() });
});

for (const id of ["toggle-options-btn", "menu-import-btn", "empty-import-btn"]) {
  $(id).addEventListener("click", () => $("sync-options").showModal());
}
for (const id of ["last-sync", "menu-runs-btn"]) {
  $(id).addEventListener("click", openRuns);
}
$("account-menu").addEventListener("click", (e) => {
  if (e.target.closest("[aria-haspopup]")) $("account-menu").hidePopover();
});

$("arc-file-input").addEventListener("change", (e) =>
  upload(e.target, "/api/sync/upload", importSettings())
);
$("legacy-file-input").addEventListener("change", (e) => upload(e.target, "/api/import/legacy", {}));

for (const pick of document.querySelectorAll(".pick")) {
  pick.addEventListener("dragover", () => pick.classList.add("is-over"));
  for (const type of ["dragleave", "drop"]) {
    pick.addEventListener(type, () => pick.classList.remove("is-over"));
  }
}

$("close-output-btn").addEventListener("click", () => $("run-output-box").classList.add("hidden"));

for (const id of ["gtfs-chip", "timetable-btn"]) {
  $(id).addEventListener("click", (e) =>
    whileBusy(e.currentTarget, async () => {
      showToast("Downloading the newest ETS timetable…", { isBusy: true });
      await api("/api/gtfs/refresh", { method: "POST" });
      await refreshAll();
      showToast("The newest ETS timetable is saved.");
    })
  );
}

$("reset-cooldown-btn").addEventListener("click", (e) =>
  whileBusy(e.currentTarget, async () => {
    await api("/api/sync/reset-cooldown", { method: "POST" });
    await refreshAll();
    showToast("You can sync again.");
  })
);

$("month-select").addEventListener("change", (e) => showMonth(e.target.value));
$("prev-month-btn").addEventListener("click", () => shiftMonth(-1));
$("next-month-btn").addEventListener("click", () => shiftMonth(1));
$("this-month-btn").addEventListener("click", () => showMonth(homeMonth()));
$("filter-chip").addEventListener("click", () => setRouteFilter(null));
$("show-deleted-toggle").addEventListener("change", () => showMonth(state.month));
$("queue-section").addEventListener("toggle", () => {
  markAsked();
  if ($("queue-section").open) fillNames($("queue-list"));
});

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
$("calendar-grid").addEventListener("pointerover", (e) => {
  const chip = e.pointerType === "mouse" && e.target.closest(".chip");
  if (chip) showTip(chip);
  else hideTip();
});
$("calendar-grid").addEventListener("pointerleave", hideTip);
window.addEventListener("scroll", hideTip, { passive: true });

$("calendar-legend").addEventListener("pointerover", (e) => {
  const row = e.pointerType === "mouse" && e.target.closest(".route-row");
  if (row) dimOtherRoutes(row.dataset.key);
});
$("calendar-legend").addEventListener("pointerleave", () => dimOtherRoutes(state.routeFilter));

$("copy-text-btn").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("plain-text-output").textContent);
    showToast("Copied.");
  } catch {
    showToast("The browser did not allow copying. Select the text and copy it yourself.", { isBad: true });
  }
});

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

$("ride-edit-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await saveForm();
  } catch (err) {
    if ($("ride-modal").open) showFormError(err);
    else showError(err);
  }
});

$("modal-delete-btn").addEventListener("click", () =>
  deleteRide(openedRide.id, $("edit-note").value.trim()).catch(showError)
);

bootstrap();
