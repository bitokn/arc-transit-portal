"""Stable per-route color assignment and lightweight Pillow calendar PNG renderer.

Uses Pillow (~10 MB RAM) instead of matplotlib (~154 MB RAM) so PNG generation
stays safe and fast on a 1 GB RAM GCP e2-micro VM.
"""

from __future__ import annotations

import calendar
import datetime as dt
import io
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from app.db import Database

# Fixed official Edmonton LRT colors
LRT_COLORS: dict[str, str] = {
    "Capital Line": "#003DA5",  # Deep Blue
    "Metro Line": "#C60C30",    # Deep Red
    "Valley Line": "#007A33",   # Deep Green
}

UNKNOWN_COLOR = "#8C95A6"

# Curated high-contrast, legible 24-color palette (no invisible beige/pale yellows)
ROUTE_PALETTE: tuple[str, ...] = (
    "#E67E22",  # Vivid Orange
    "#7E3AF2",  # Royal Purple
    "#0891B2",  # Deep Cyan
    "#D946EF",  # Bright Fuchsia
    "#65A30D",  # Fresh Lime
    "#DB2777",  # Rose Pink
    "#0D9488",  # Teal
    "#CA8A04",  # Ochre Gold
    "#B45309",  # Burnt Amber
    "#2563EB",  # Cobalt Blue
    "#9333EA",  # Violet
    "#059669",  # Emerald
    "#E11D48",  # Crimson Rose
    "#4F46E5",  # Indigo
    "#0284C7",  # Sky Blue
    "#C2410C",  # Terracotta
    "#15803D",  # Forest Green
    "#A21CAF",  # Plum
    "#9A3412",  # Rust Brown
    "#0F766E",  # Pine Teal
    "#B91C1C",  # Brick Red
    "#4338CA",  # Deep Indigo
    "#4D7C0F",  # Olive Moss
    "#6D28D9",  # Amethyst
)


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, rgb[0])),
        max(0, min(255, rgb[1])),
        max(0, min(255, rgb[2])),
    )


def lighten_hex(hex_color: str, factor: float = 0.38) -> str:
    r, g, b = hex_to_rgb(hex_color)
    return rgb_to_hex(
        (
            int(round(r + (255 - r) * factor)),
            int(round(g + (255 - g) * factor)),
            int(round(b + (255 - b) * factor)),
        )
    )


def darken_hex(hex_color: str, factor: float = 0.22) -> str:
    r, g, b = hex_to_rgb(hex_color)
    return rgb_to_hex(
        (
            int(round(r * (1.0 - factor))),
            int(round(g * (1.0 - factor))),
            int(round(b * (1.0 - factor))),
        )
    )


def _route_sort_key(route: str) -> tuple[int, int, str]:
    """Natural sort: LRT lines first, then numeric bus routes in numeric order, then others."""
    if route in LRT_COLORS:
        return (0, list(LRT_COLORS.keys()).index(route), route)
    if route == "Unknown Route":
        return (3, 0, route)
    digits = "".join(ch for ch in route if ch.isdigit())
    if digits:
        return (1, int(digits), route)
    return (2, 0, route)


def get_stable_route_colors(db: Database, routes: list[str]) -> dict[str, str]:
    """Returns a persistent hex color per route, assigning and saving any new routes."""
    existing = db.get_all_route_colors()
    used_colors = set(existing.values())
    result: dict[str, str] = {}

    for route in sorted(set(routes), key=_route_sort_key):
        if not route or route == "Unknown Route":
            result[route or "Unknown Route"] = UNKNOWN_COLOR
            continue
        if route in LRT_COLORS:
            result[route] = LRT_COLORS[route]
            continue
        if route in existing:
            result[route] = existing[route]
            continue

        # Pick first unused palette color; if exhausted, wrap with progressive darkening
        chosen = None
        for color in ROUTE_PALETTE:
            if color not in used_colors:
                chosen = color
                break
        if chosen is None:
            idx = len(existing) % len(ROUTE_PALETTE)
            wrap = (len(existing) // len(ROUTE_PALETTE)) + 1
            chosen = darken_hex(ROUTE_PALETTE[idx], min(0.55, 0.2 * wrap))

        db.save_route_color(route, chosen)
        existing[route] = chosen
        used_colors.add(chosen)
        result[route] = chosen

    return result


def build_direction_color_map(
    db: Database, rides: list[dict[str, Any]]
) -> dict[str, dict[str, str]]:
    """Maps route -> direction -> hex color (base color for 1st direction, lighter for 2nd)."""
    dirs_by_route: dict[str, set[str]] = {}
    for r in rides:
        route = r.get("route") or "Unknown Route"
        direction = r.get("direction") or "Unknown Dir"
        dirs_by_route.setdefault(route, set()).add(direction)

    base_colors = get_stable_route_colors(db, list(dirs_by_route.keys()))
    color_map: dict[str, dict[str, str]] = {}

    for route in sorted(dirs_by_route.keys(), key=_route_sort_key):
        base = base_colors.get(route, UNKNOWN_COLOR)
        sorted_dirs = sorted(dirs_by_route[route])
        color_map[route] = {}
        for idx, direction in enumerate(sorted_dirs):
            if idx == 0:
                color_map[route][direction] = base
            elif idx == 1:
                color_map[route][direction] = lighten_hex(base, 0.36)
            else:
                color_map[route][direction] = darken_hex(base, 0.20)
    return color_map


def build_month_calendar_payload(
    db: Database, user_id: int, year: int, month: int
) -> dict[str, Any]:
    """Builds the complete JSON payload for the interactive browser calendar & PNG renderer."""
    month_str = f"{year:04d}-{month:02d}"
    rides = db.list_rides(user_id, month=month_str, include_deleted=False)
    color_map = build_direction_color_map(db, rides)

    days_map: dict[int, list[dict[str, Any]]] = {}
    for r in rides:
        try:
            start_dt = dt.datetime.fromisoformat(r["start_time"])
        except (ValueError, TypeError):
            continue
        if start_dt.year != year or start_dt.month != month:
            continue
        route = r.get("route") or "Unknown Route"
        direction = r.get("direction") or "Unknown Dir"
        color = color_map.get(route, {}).get(direction, UNKNOWN_COLOR)
        days_map.setdefault(start_dt.day, []).append(
            {
                "id": r["id"],
                "route": route,
                "direction": direction,
                "entry_stop": r["entry_stop"],
                "exit_stop": r.get("exit_stop"),
                "start_time": r["start_time"],
                "end_time": r.get("end_time"),
                "time_label": start_dt.strftime("%H:%M"),
                "duration_seconds": r.get("duration_seconds"),
                "status": r["status"],
                "is_guessed": r["is_guessed"],
                "note": r.get("note", ""),
                "color": color,
            }
        )

    for day_rides in days_map.values():
        day_rides.sort(key=lambda x: x["start_time"])

    cal_matrix = calendar.monthcalendar(year, month)
    legend = []
    for route, dirs in color_map.items():
        for direction, color in dirs.items():
            legend.append(
                {
                    "route": route,
                    "direction": direction,
                    "label": f"{route} ({direction})",
                    "color": color,
                }
            )

    return {
        "year": year,
        "month": month,
        "month_key": month_str,
        "month_name": f"{calendar.month_name[month]} {year}",
        "weeks": cal_matrix,
        "days": {str(day): items for day, items in sorted(days_map.items())},
        "legend": legend,
        "total_rides": sum(len(v) for v in days_map.values()),
    }


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _text_luminance(hex_color: str) -> float:
    r, g, b = hex_to_rgb(hex_color)
    return 0.299 * r + 0.587 * g + 0.114 * b


def render_calendar_png(payload: dict[str, Any]) -> bytes:
    """Renders a crisp, high-resolution month calendar PNG using Pillow (~10 MB RAM)."""
    weeks: list[list[int]] = payload["weeks"]
    days_data: dict[str, list[dict[str, Any]]] = payload["days"]
    legend: list[dict[str, Any]] = payload["legend"]
    month_name: str = payload["month_name"]

    cell_size = 164
    gap = 6
    margin = 48
    title_h = 74
    header_h = 38
    legend_w = 340
    legend_gap = 36

    grid_w = 7 * cell_size + 6 * gap
    grid_h = len(weeks) * cell_size + (len(weeks) - 1) * gap

    legend_item_h = 30
    legend_needed_h = 54 + max(1, len(legend)) * legend_item_h + 24
    content_h = max(header_h + grid_h, legend_needed_h)

    img_w = margin * 2 + grid_w + legend_gap + legend_w
    img_h = margin * 2 + title_h + content_h

    img = Image.new("RGB", (img_w, img_h), "#F8F9FB")
    draw = ImageDraw.Draw(img)

    title_font = _load_font(34, bold=True)
    subtitle_font = _load_font(16, bold=False)
    dow_font = _load_font(18, bold=True)
    day_font = _load_font(18, bold=True)
    bar_font = _load_font(13, bold=True)
    legend_title_font = _load_font(20, bold=True)
    legend_font = _load_font(15, bold=False)

    # Title
    draw.text((margin, margin), month_name, fill="#111827", font=title_font)
    total_rides = payload.get("total_rides", 0)
    draw.text(
        (margin, margin + 44),
        f"{total_rides} ride{'s' if total_rides != 1 else ''} recorded",
        fill="#4B5563",
        font=subtitle_font,
    )

    grid_x0 = margin
    grid_y0 = margin + title_h

    # Day-of-week headers
    dow_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for col_idx, name in enumerate(dow_names):
        cx = grid_x0 + col_idx * (cell_size + gap) + cell_size // 2
        bbox = draw.textbbox((0, 0), name, font=dow_font)
        tw = bbox[2] - bbox[0]
        draw.text((cx - tw // 2, grid_y0 + 6), name, fill="#374151", font=dow_font)

    cells_y0 = grid_y0 + header_h

    # Calendar cells
    for row_idx, week in enumerate(weeks):
        y0 = cells_y0 + row_idx * (cell_size + gap)
        for col_idx, day in enumerate(week):
            if day == 0:
                continue
            x0 = grid_x0 + col_idx * (cell_size + gap)
            x1 = x0 + cell_size
            y1 = y0 + cell_size

            trips = days_data.get(str(day), [])
            if not trips:
                draw.rounded_rectangle(
                    [x0, y0, x1, y1], radius=8, fill="#E5E7EB", outline="#FFFFFF", width=2
                )
                draw.text((x0 + 10, y0 + 8), str(day), fill="#4B5563", font=day_font)
            else:
                # Draw stacked horizontal bars (top = earliest ride, bottom = latest)
                draw.rounded_rectangle(
                    [x0, y0, x1, y1], radius=8, fill="#FFFFFF", outline="#D1D5DB", width=1
                )
                n = len(trips)
                inner_pad = 2
                avail_h = cell_size - inner_pad * 2
                bar_h = avail_h / n
                for i, trip in enumerate(trips):
                    by0 = int(round(y0 + inner_pad + i * bar_h))
                    by1 = int(round(y0 + inner_pad + (i + 1) * bar_h))
                    if i < n - 1:
                        by1 = max(by0 + 1, by1 - 1)
                    color = trip["color"]
                    draw.rectangle(
                        [x0 + inner_pad, by0, x1 - inner_pad, by1],
                        fill=color,
                    )
                    # Draw short route label inside bar if bar is tall enough
                    if (by1 - by0) >= 22:
                        label_text = trip["route"]
                        txt_fill = "#111827" if _text_luminance(color) > 165 else "#FFFFFF"
                        tb = draw.textbbox((0, 0), label_text, font=bar_font)
                        tw = tb[2] - tb[0]
                        th = tb[3] - tb[1]
                        tx = x1 - inner_pad - tw - 8
                        ty = by0 + (by1 - by0 - th) // 2 - 1
                        draw.text((tx, ty), label_text, fill=txt_fill, font=bar_font)

                # Day number badge in top-left for guaranteed legibility over any route color
                day_str = str(day)
                db_box = draw.textbbox((0, 0), day_str, font=day_font)
                dw = db_box[2] - db_box[0]
                dh = db_box[3] - db_box[1]
                draw.rounded_rectangle(
                    [x0 + 7, y0 + 6, x0 + 7 + dw + 12, y0 + 6 + dh + 8],
                    radius=5,
                    fill="#FFFFFF",
                )
                draw.text((x0 + 13, y0 + 8), day_str, fill="#111827", font=day_font)

    # Legend panel
    lx0 = grid_x0 + grid_w + legend_gap
    ly0 = cells_y0
    legend_h = max(140, 52 + len(legend) * legend_item_h + 18)
    draw.rounded_rectangle(
        [lx0, ly0, lx0 + legend_w, ly0 + legend_h],
        radius=12,
        fill="#FFFFFF",
        outline="#E5E7EB",
        width=1,
    )
    draw.text((lx0 + 20, ly0 + 16), "Routes", fill="#111827", font=legend_title_font)

    if not legend:
        draw.text((lx0 + 20, ly0 + 56), "No rides this month", fill="#6B7280", font=legend_font)
    else:
        for i, item in enumerate(legend):
            iy = ly0 + 54 + i * legend_item_h
            draw.rounded_rectangle(
                [lx0 + 20, iy + 2, lx0 + 44, iy + 20],
                radius=4,
                fill=item["color"],
                outline="#D1D5DB",
                width=1,
            )
            label = item["label"]
            if len(label) > 32:
                label = label[:31] + "…"
            draw.text((lx0 + 54, iy + 2), label, fill="#1F2937", font=legend_font)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
