/* ETS Blue Transit Widget — Frontend Controller */
(function () {
  const params = new URLSearchParams(window.location.search);
  const token = params.get("token") || "";
  let activeDays = parseInt(params.get("days") || "5", 10);
  if (![3, 4, 5].includes(activeDays)) activeDays = 5;

  function apiUrl(path, extra) {
    const u = new URL(path, window.location.origin);
    if (extra) {
      Object.entries(extra).forEach(([k, v]) => u.searchParams.set(k, String(v)));
    }
    if (token) u.searchParams.set("token", token);
    return u.toString();
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function shortRoute(route) {
    const r = String(route || "?");
    return r.length > 8 ? r.replace(" Line", "") : r;
  }

  function renderPayload(data) {
    const s = data.summary || {};
    document.getElementById("dateLabel").textContent =
      (s.date_label || "") + (s.month_name ? " · " + s.month_name : "");

    const stripDays = data.calendar_days || [];
    const stripHtml = stripDays
      .map((d) => {
        const rides = d.rides || [];
        let stackInner = '<div class="cal-empty">—</div>';
        if (rides.length > 0) {
          stackInner = rides
            .map(
              (r) =>
                '<div class="cal-seg" style="background:' +
                esc(r.color) +
                ";color:" +
                esc(r.text_color) +
                '" title="' +
                esc(r.route + " (" + r.direction + ") " + r.time_label) +
                '">' +
                esc(shortRoute(r.route)) +
                "</div>"
            )
            .join("");
        }
        return (
          '<div class="cal-day-col">' +
          '<div class="cal-day-head ' +
          (d.is_today ? "today" : "") +
          '">' +
          esc(d.dow) +
          " " +
          esc(d.day_num) +
          "</div>" +
          '<div class="cal-stack">' +
          stackInner +
          "</div>" +
          "</div>"
        );
      })
      .join("");

    const recent = data.recent_rides || [];
    const recentHtml = recent.length
      ? recent
          .map((r) => {
            const stops = r.exit_stop
              ? r.entry_stop + " → " + r.exit_stop
              : r.entry_stop + " (in progress)";
            return (
              '<div class="ride-row">' +
              '<div class="route-pill" style="background:' +
              esc(r.color) +
              ";color:" +
              esc(r.text_color) +
              '">' +
              esc(shortRoute(r.route)) +
              "</div>" +
              '<div class="ride-meta">' +
              '<div class="ride-stops">' +
              esc(stops) +
              "</div>" +
              '<div class="ride-sub">' +
              esc(r.direction) +
              " · " +
              esc(r.date_label) +
              "</div>" +
              "</div>" +
              '<div class="ride-time">' +
              '<div class="ride-clock">' +
              esc(r.time_label) +
              "</div>" +
              '<div class="ride-dur">' +
              esc(r.duration_label) +
              "</div>" +
              "</div>" +
              "</div>"
            );
          })
          .join("")
      : '<div class="status-box" style="padding:12px">No rides recorded yet.</div>';

    const tokenPlaceholder = token || "<TOKEN>";
    const jsonUrl =
      window.location.origin + "/api/widget?days=" + activeDays + "&token=" + tokenPlaceholder;
    const pngUrl =
      window.location.origin +
      "/api/widget/calendar.png?days=" +
      activeDays +
      "&token=" +
      tokenPlaceholder;

    document.getElementById("contentArea").innerHTML =
      '<section class="kpi-grid">' +
      '<div class="kpi">' +
      '<div class="kpi-label">Today</div>' +
      '<div class="kpi-value">' +
      esc(s.today_rides ?? 0) +
      "</div>" +
      '<div class="kpi-sub">' +
      esc(s.today_duration_label || "0m") +
      "</div>" +
      "</div>" +
      '<div class="kpi">' +
      '<div class="kpi-label">7 Days</div>' +
      '<div class="kpi-value">' +
      esc(s.week_rides ?? 0) +
      "</div>" +
      '<div class="kpi-sub">' +
      esc(s.week_duration_label || "0m") +
      "</div>" +
      "</div>" +
      '<div class="kpi">' +
      '<div class="kpi-label">Month</div>' +
      '<div class="kpi-value">' +
      esc(s.month_rides ?? 0) +
      "</div>" +
      '<div class="kpi-sub">rides</div>' +
      "</div>" +
      "</section>" +
      '<section class="section">' +
      '<div class="section-head">' +
      '<span class="section-title">Calendar Strip</span>' +
      '<div class="toggle-group">' +
      [3, 4, 5]
        .map(
          (n) =>
            '<button type="button" class="toggle-btn ' +
            (activeDays === n ? "active" : "") +
            '" data-days="' +
            n +
            '">' +
            n +
            "d</button>"
        )
        .join("") +
      "</div>" +
      "</div>" +
      '<div class="cal-strip" style="grid-template-columns: repeat(' +
      stripDays.length +
      ', 1fr)">' +
      stripHtml +
      "</div>" +
      "</section>" +
      '<section class="section">' +
      '<div class="section-head"><span class="section-title">Recent Rides</span></div>' +
      '<div class="rides-list">' +
      recentHtml +
      "</div>" +
      "</section>" +
      '<details class="kwgt-helper">' +
      "<summary><span>KWGT URL Helper</span><span>▾</span></summary>" +
      '<div class="kwgt-body">' +
      "<div>" +
      '<div class="kwgt-label">Today Rides Formula</div>' +
      '<code class="kwgt-code">$wg("' +
      esc(jsonUrl) +
      '", json, .summary.today_rides)$</code>' +
      "</div>" +
      "<div>" +
      '<div class="kwgt-label">Calendar Strip Image URL</div>' +
      '<code class="kwgt-code">' +
      esc(pngUrl) +
      "</code>" +
      "</div>" +
      "</div>" +
      "</details>";

    document.querySelectorAll(".toggle-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeDays = parseInt(btn.getAttribute("data-days"), 10);
        loadWidget();
      });
    });
  }

  async function loadWidget() {
    try {
      const resp = await fetch(apiUrl("/api/widget", { days: activeDays }), {
        credentials: "same-origin",
      });
      if (resp.status === 401) {
        document.getElementById("dateLabel").textContent = "Sign-in required";
        document.getElementById("contentArea").innerHTML =
          '<div class="status-box">' +
          "Sign in to the portal or open this page with <code>?token=&lt;WIDGET_TOKEN&gt;</code>." +
          '<br /><a href="/">Go to Portal</a>' +
          "</div>";
        return;
      }
      if (!resp.ok) {
        throw new Error("HTTP " + resp.status);
      }
      const data = await resp.json();
      renderPayload(data);
    } catch (err) {
      document.getElementById("contentArea").innerHTML =
        '<div class="status-box">Failed to load widget data (' + esc(err.message) + ").</div>";
    }
  }

  document.getElementById("refreshBtn").addEventListener("click", loadWidget);
  loadWidget();
})();
