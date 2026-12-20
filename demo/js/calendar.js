/**
 * Per-month route color assignment, calendar payload builder, and HTML5 Canvas PNG renderer.
 * Exact port of app/calendar_render.py (preserving visualize_calendar.py palette & shading).
 */

import { parseIsoLocal } from "./arc_csv.js";

export const LRT_COLORS = {
  "Capital Line": "#003DA5", // Deep Blue
  "Metro Line": "#C60C30", // Deep Red
  "Valley Line": "#007A33", // Deep Green
};

export const DEFAULT_COLORS = [
  "#FFE119", // Yellow
  "#F58231", // Orange
  "#911EB4", // Purple
  "#42D4F4", // Cyan
  "#F032E6", // Magenta
  "#BFEF45", // Lime
  "#FABED4", // Pink
  "#469990", // Teal
  "#DCBEFF", // Lavender
  "#9A6324", // Brown
  "#FFFAC8", // Beige
  "#800000", // Maroon
  "#AAFFC3", // Mint
  "#808000", // Olive
  "#FFD8B1", // Apricot
  "#000075", // Navy
  "#A9A9A9", // Grey
  "#FFD700", // Gold
  "#8B4513", // Saddle Brown
  "#D2B48C", // Tan
];

export const UNKNOWN_COLOR = "#A9A9A9";

const MONTH_NAMES = [
  "",
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

export function hexToRgb(hexColor) {
  const h = String(hexColor || UNKNOWN_COLOR).replace("#", "");
  return [
    parseInt(h.slice(0, 2), 16) || 0,
    parseInt(h.slice(2, 4), 16) || 0,
    parseInt(h.slice(4, 6), 16) || 0,
  ];
}

export function rgbToHex(r, g, b) {
  const clamp = (v) =>
    Math.max(0, Math.min(255, Math.round(v)))
      .toString(16)
      .padStart(2, "0");
  return `#${clamp(r)}${clamp(g)}${clamp(b)}`.toUpperCase();
}

export function adjustColor(baseColor, factor = 0.0) {
  const [r, g, b] = hexToRgb(baseColor);
  if (factor > 0) {
    return rgbToHex(
      r + (255 - r) * factor,
      g + (255 - g) * factor,
      b + (255 - b) * factor
    );
  }
  if (factor < 0) {
    return rgbToHex(r * (1 + factor), g * (1 + factor), b * (1 + factor));
  }
  return String(baseColor).toUpperCase();
}

export function textLuminance(hexColor) {
  const [r, g, b] = hexToRgb(hexColor);
  return 0.299 * r + 0.587 * g + 0.114 * b;
}

function cmpStr(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * Assigns colors per month using the exact original visualize_calendar.py algorithm:
 * lexicographical route sort, fixed official LRT colors, 20-color palette with -20% wrap darkening,
 * and +40% brightness shading for secondary directions of the same route.
 */
export function getRouteColorMap(routePairs) {
  const seen = new Set();
  const sortedRoutes = [];
  for (const [rt, dr] of routePairs) {
    const key = `${rt}\0${dr}`;
    if (!seen.has(key)) {
      seen.add(key);
      sortedRoutes.push([rt, dr]);
    }
  }
  sortedRoutes.sort((a, b) => cmpStr(a[0], b[0]) || cmpStr(a[1], b[1]));

  const uniqueRouteNames = Array.from(new Set(sortedRoutes.map((p) => p[0]))).sort(cmpStr);
  const baseColors = {};
  let nonLrtCount = 0;

  for (const route of uniqueRouteNames) {
    if (route in LRT_COLORS) {
      baseColors[route] = LRT_COLORS[route];
    } else {
      const paletteIdx = nonLrtCount % DEFAULT_COLORS.length;
      const wrapCount = Math.floor(nonLrtCount / DEFAULT_COLORS.length);
      const baseColor = DEFAULT_COLORS[paletteIdx];
      baseColors[route] =
        wrapCount > 0
          ? adjustColor(baseColor, Math.max(-0.8, -0.2 * wrapCount))
          : baseColor;
      nonLrtCount++;
    }
  }

  const colorMap = {};
  for (const [route, direction] of sortedRoutes) {
    if (!colorMap[route]) colorMap[route] = {};
    const directions = Array.from(
      new Set(sortedRoutes.filter((p) => p[0] === route).map((p) => p[1]))
    ).sort(cmpStr);
    const dirIdx = directions.indexOf(direction);
    const shadeFactor = dirIdx === 0 ? 0.0 : 0.4;
    colorMap[route][direction] = adjustColor(baseColors[route], shadeFactor);
  }

  return colorMap;
}

export function getMonthWeeks(year, month) {
  const firstUtc = new Date(Date.UTC(year, month - 1, 1));
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const startDow = (firstUtc.getUTCDay() + 6) % 7; // Mon=0 .. Sun=6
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

export function buildMonthCalendarPayloadFromRides(rides, year, month) {
  const monthStr = `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}`;
  const filtered = [];
  for (const r of rides) {
    if (r.status === "deleted") continue;
    const dt = parseIsoLocal(r.start_time);
    if (dt && dt.year === year && dt.month === month) {
      filtered.push({ ride: r, dt });
    }
  }

  const routePairs = filtered.map(({ ride }) => [
    (ride.route || "Unknown Route").trim(),
    (ride.direction || "Unknown Dir").trim(),
  ]);
  const colorMap = getRouteColorMap(routePairs);

  const daysMap = new Map();
  for (const { ride, dt } of filtered) {
    const route = (ride.route || "Unknown Route").trim();
    const direction = (ride.direction || "Unknown Dir").trim();
    const color = colorMap[route]?.[direction] || UNKNOWN_COLOR;
    if (!daysMap.has(dt.day)) daysMap.set(dt.day, []);
    daysMap.get(dt.day).push({
      id: ride.id,
      route,
      direction,
      entry_stop: ride.entry_stop || "",
      exit_stop: ride.exit_stop || null,
      start_time: ride.start_time,
      end_time: ride.end_time || null,
      time_label: `${String(dt.hour).padStart(2, "0")}:${String(dt.minute).padStart(2, "0")}`,
      duration_seconds: ride.duration_seconds,
      status: ride.status || "confirmed",
      is_guessed: Boolean(ride.is_guessed),
      note: ride.note || "",
      color,
    });
  }

  const daysObj = {};
  const sortedDayNums = Array.from(daysMap.keys()).sort((a, b) => a - b);
  let totalRides = 0;
  for (const day of sortedDayNums) {
    const items = daysMap.get(day);
    items.sort((a, b) => cmpStr(a.start_time, b.start_time));
    daysObj[String(day)] = items;
    totalRides += items.length;
  }

  const legend = [];
  for (const route of Object.keys(colorMap).sort(cmpStr)) {
    const dirs = colorMap[route];
    for (const direction of Object.keys(dirs).sort(cmpStr)) {
      legend.push({
        route,
        direction,
        label: `${route} (${direction})`,
        color: dirs[direction],
      });
    }
  }

  return {
    year,
    month,
    month_key: monthStr,
    month_name: `${MONTH_NAMES[month] || monthStr} ${year}`,
    weeks: getMonthWeeks(year, month),
    days: daysObj,
    legend,
    total_rides: totalRides,
  };
}

/**
 * Renders a crisp Matplotlib-style monthly calendar PNG completely client-side on an HTML5 <canvas>,
 * matching app/calendar_render.py:render_calendar_png geometry and styling.
 */
export async function renderCalendarPngBlob(payload) {
  const weeks = payload.weeks;
  const daysData = payload.days;
  const legend = payload.legend;
  const monthName = payload.month_name;

  const cellSize = 164;
  const borderW = 2;
  const margin = 44;
  const titleH = 56;
  const headerH = 36;
  const legendW = 310;
  const legendGap = 34;

  const gridW = 7 * cellSize;
  const gridH = weeks.length * cellSize;

  const legendItemH = 28;
  const legendBoxH = 46 + Math.max(1, legend.length) * legendItemH + 14;
  const contentH = Math.max(headerH + gridH, legendBoxH);

  const imgW = margin * 2 + gridW + legendGap + legendW;
  const imgH = margin * 2 + titleH + contentH;

  const dpr = 2;
  const canvas = document.createElement("canvas");
  canvas.width = imgW * dpr;
  canvas.height = imgH * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);

  const fontSans = `"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`;

  // White canvas
  ctx.fillStyle = "#FFFFFF";
  ctx.fillRect(0, 0, imgW, imgH);

  const gridX0 = margin;
  const gridY0 = margin + titleH;

  // Centered month title
  ctx.font = `700 30px ${fontSans}`;
  ctx.fillStyle = "#000000";
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.fillText(monthName, gridX0 + gridW / 2, margin + 6);

  // Day-of-week headers
  const dowNames = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  ctx.font = `500 18px ${fontSans}`;
  ctx.fillStyle = "#111111";
  for (let col = 0; col < 7; col++) {
    const cx = gridX0 + col * cellSize + cellSize / 2;
    ctx.fillText(dowNames[col], cx, gridY0 + 6);
  }

  const cellsY0 = gridY0 + headerH;

  // Calendar day cells & stacked route bars
  for (let r = 0; r < weeks.length; r++) {
    const y0 = cellsY0 + r * cellSize;
    for (let c = 0; c < 7; c++) {
      const day = weeks[r][c];
      if (day === 0) continue;
      const x0 = gridX0 + c * cellSize;
      const trips = daysData[String(day)] || [];

      if (trips.length === 0) {
        ctx.fillStyle = "#D3D3D3";
        ctx.fillRect(x0, y0, cellSize, cellSize);
        ctx.strokeStyle = "#FFFFFF";
        ctx.lineWidth = borderW;
        ctx.strokeRect(x0, y0, cellSize, cellSize);

        ctx.font = `500 16px ${fontSans}`;
        ctx.fillStyle = "#000000";
        ctx.textAlign = "left";
        ctx.textBaseline = "top";
        ctx.fillText(String(day), x0 + 8, y0 + 7);
      } else {
        const n = trips.length;
        const barH = cellSize / n;
        for (let i = 0; i < n; i++) {
          const trip = trips[i];
          const by0 = Math.round(y0 + i * barH);
          const by1 = Math.round(y0 + (i + 1) * barH);
          const bh = by1 - by0;
          ctx.fillStyle = trip.color;
          ctx.fillRect(x0, by0, cellSize, bh);
          ctx.strokeStyle = "#FFFFFF";
          ctx.lineWidth = borderW;
          ctx.strokeRect(x0, by0, cellSize, bh);

          if (bh >= 20) {
            ctx.font = `700 13px ${fontSans}`;
            ctx.fillStyle = textLuminance(trip.color) > 155 ? "#000000" : "#FFFFFF";
            ctx.textAlign = "right";
            ctx.textBaseline = "middle";
            ctx.fillText(trip.route, x0 + cellSize - 9, by0 + bh / 2);
          }
        }

        const topColor = trips[0].color;
        ctx.font = `500 16px ${fontSans}`;
        ctx.fillStyle = textLuminance(topColor) > 155 ? "#000000" : "#FFFFFF";
        ctx.textAlign = "left";
        ctx.textBaseline = "top";
        ctx.fillText(String(day), x0 + 8, y0 + 7);
      }
    }
  }

  // Classic Matplotlib-style legend vertically centered alongside the grid
  const lx0 = gridX0 + gridW + legendGap;
  const ly0 = cellsY0 + Math.max(0, Math.floor((gridH - legendBoxH) / 2));

  ctx.fillStyle = "#FFFFFF";
  ctx.fillRect(lx0, ly0, legendW, legendBoxH);
  ctx.strokeStyle = "#CCCCCC";
  ctx.lineWidth = 1;
  ctx.strokeRect(lx0, ly0, legendW, legendBoxH);

  ctx.font = `500 17px ${fontSans}`;
  ctx.fillStyle = "#000000";
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.fillText("Routes", lx0 + legendW / 2, ly0 + 12);

  ctx.font = `400 14px ${fontSans}`;
  ctx.textAlign = "left";
  ctx.textBaseline = "top";
  if (legend.length === 0) {
    ctx.fillStyle = "#666666";
    ctx.fillText("No rides", lx0 + 18, ly0 + 48);
  } else {
    for (let i = 0; i < legend.length; i++) {
      const item = legend[i];
      const iy = ly0 + 44 + i * legendItemH;
      ctx.fillStyle = item.color;
      ctx.fillRect(lx0 + 16, iy + 3, 28, 16);
      ctx.strokeStyle = "#FFFFFF";
      ctx.lineWidth = 1;
      ctx.strokeRect(lx0 + 16, iy + 3, 28, 16);

      const label = item.label.length > 30 ? item.label.slice(0, 29) + "…" : item.label;
      ctx.fillStyle = "#111111";
      ctx.fillText(label, lx0 + 54, iy + 3);
    }
  }

  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error("Canvas PNG encoding failed."));
    }, "image/png");
  });
}
