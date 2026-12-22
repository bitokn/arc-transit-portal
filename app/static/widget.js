/* The phone widget page. It reads /api/widget, the same address the home-screen widget uses. */
"use strict";

const params = new URLSearchParams(location.search);
const token = params.get("token") || "";
const days = [1, 2, 3, 4, 5, 6, 7].find((n) => String(n) === params.get("days")) || 7;

const $ = (id) => document.getElementById(id);

function address(path) {
  const url = new URL(path, location.origin);
  url.searchParams.set("days", days);
  if (token) url.searchParams.set("token", token);
  return url;
}

const routeLabel = (r) => (hasRoute(r) ? shortRoute(r.route) : "?");

const fill = (r) =>
  hasRoute(r) && /^#[0-9a-f]{6}$/i.test(r.color) ? `--c:${r.color};--on:${textOn(r.color)}` : "";

const isWaiting = (r) => ["needs_disambiguation", "needs_review", "incomplete"].includes(r.status);

/** "3 rides today, at least 41 min": some rides have no length. */
function ridesText(rides, when) {
  if (!rides.length) return `No rides ${when}`;
  const total = lengthText(rides.reduce((sum, r) => sum + (r.duration_seconds || 0), 0));
  const atLeast = rides.every((r) => r.duration_seconds) ? "" : "at least ";
  return `${plural(rides.length, "ride")} ${when}${total ? `, ${atLeast}${total}` : ""}`;
}

function dayHtml(day) {
  const chips = day.rides
    .map(
      (r) =>
        `<span class="chip ${hasRoute(r) ? "" : "chip-unknown"}" style="${fill(r)}"><span>${escapeHtml(routeLabel(r))}</span></span>`
    )
    .join("");
  return `
    <li class="day ${day.rides.length ? "day-ridden" : "day-rest"} ${day.is_today ? "day-today" : ""}">
      <time class="day-num" datetime="${escapeHtml(day.date)}">${escapeHtml(day.day_num)}</time>
      <div class="day-rides">${chips}</div>
    </li>`;
}

function rideHtml(r) {
  const badge = `<span class="badge ${hasRoute(r) ? "" : "badge-unknown"}" style="${fill(r)}">${escapeHtml(routeLabel(r))}</span>`;
  const exit = r.exit_stop ? stopText(r.exit_stop) : "not recorded";
  return `
    <li>
      ${badge}
      <div>${escapeHtml(hasRoute(r) ? directionText(r) || r.route : "Route not known yet")}
        <p>${escapeHtml(stopText(r.entry_stop))} <span>→ ${escapeHtml(exit)}</span></p></div>
      <time datetime="${escapeHtml(r.start_time)}">${escapeHtml(r.date_label)}, ${escapeHtml(r.time_label)}<span>${lengthText(r.duration_seconds)}</span></time>
    </li>`;
}

function renderHelp() {
  const example = token ? address("/api/widget") : `${address("/api/widget")}&token=YOUR_WIDGET_TOKEN`;
  $("picture-address").textContent = String(example).replace("/api/widget", "/api/widget/calendar.png");
  $("kwgt-formula").textContent = `$wg("${example}", json, .summary.today_rides)$`;
  $("phone-help").classList.remove("hidden");
}

function render({ summary, calendar_days: strip, recent_rides: latest }) {
  const shown = strip.flatMap((day) => day.rides);
  const waiting = shown.filter(isWaiting).length;
  $("widget-date").textContent = summary.date_label;
  $("widget-today").textContent = ridesText(strip.at(-1).rides, "today");
  $("widget-body").innerHTML = `
    <div class="weekdays" style="--days:${days}" aria-hidden="true">
      ${strip.map((day) => `<span>${escapeHtml(day.dow)}</span>`).join("")}
    </div>
    <ol class="days" style="--days:${days}">${strip.map(dayHtml).join("")}</ol>
    <p class="totals">
      ${days > 1 ? `<span>${ridesText(shown, `in ${days} days`)}</span>` : ""}
      <span>${plural(summary.month_rides, "ride")} in ${escapeHtml(summary.month_name)}</span>
    </p>
    ${
      waiting
        ? `<div class="note note-line">
            <svg class="icon" aria-hidden="true"><use href="#i-ask" /></svg>
            <p class="note-body">${waiting === 1 ? "1 ride here needs" : `${waiting} rides here need`} your answer</p>
            <div class="note-actions"><a class="btn" href="/">Answer</a></div>
          </div>`
        : ""
    }
    <section class="recent">
      <h2>Latest rides</h2>
      <ol>${latest.map(rideHtml).join("") || "<li>No rides yet.</li>"}</ol>
    </section>`;
  renderHelp();
}

async function load() {
  const btn = $("refresh-btn");
  btn.classList.add("is-busy");
  try {
    const resp = await fetch(address("/api/widget"), { credentials: "same-origin" });
    if (resp.status === 401) {
      $("widget-today").textContent = "Open the portal and sign in, then come back to this page.";
    } else if (!resp.ok) {
      const { detail } = await resp.json().catch(() => ({}));
      $("widget-today").textContent =
        typeof detail === "string" ? detail : `The server could not answer (error ${resp.status}).`;
    } else {
      render(await resp.json());
    }
  } catch {
    $("widget-today").textContent = "The server did not answer. Check your connection.";
  } finally {
    btn.classList.remove("is-busy");
  }
}

$("refresh-btn").addEventListener("click", load);
load();
