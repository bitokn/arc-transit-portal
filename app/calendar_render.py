"""Original per-month route color assignment and lightweight Pillow calendar PNG renderer.

Preserves the exact color palette, lexicographical per-month assignment order,
and direction shading (+40% lighter for secondary directions) from
bus-tracking-manual's visualize_calendar.py, while rendering PNGs with Pillow
(~10 MB RAM) instead of matplotlib (~154 MB RAM) for the e2-micro VM.
"""

from __future__ import annotations

import calendar
import datetime as dt
import io
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from app.db import Database

# Fixed official Edmonton LRT colors (exact match to visualize_calendar.py)
LRT_COLORS: dict[str, str] = {
    "Capital Line": "#003DA5",  # Deep Blue
    "Metro Line": "#C60C30",    # Deep Red
    "Valley Line": "#007A33",   # Deep Green
}

# Distinguishable high-contrast palette (20 colors), exact match to visualize_calendar.py
DEFAULT_COLORS: tuple[str, ...] = (
    "#FFE119",  # Yellow
    "#F58231",  # Orange
    "#911EB4",  # Purple
    "#42D4F4",  # Cyan
    "#F032E6",  # Magenta
    "#BFEF45",  # Lime
    "#FABED4",  # Pink
    "#469990",  # Teal
    "#DCBEFF",  # Lavender
    "#9A6324",  # Brown
    "#FFFAC8",  # Beige
    "#800000",  # Maroon
    "#AAFFC3",  # Mint
    "#808000",  # Olive
    "#FFD8B1",  # Apricot
    "#000075",  # Navy
    "#A9A9A9",  # Grey
    "#FFD700",  # Gold
    "#8B4513",  # Saddle Brown
    "#D2B48C",  # Tan
)

UNKNOWN_COLOR = "#A9A9A9"


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, rgb[0])),
        max(0, min(255, rgb[1])),
        max(0, min(255, rgb[2])),
    )


def adjust_color(base_color: str, factor: float = 0.0) -> str:
    """Adjusts brightness exactly like visualize_calendar.adjust_color.

    factor > 0 lightens toward white; factor < 0 darkens toward black.
    """
    r, g, b = hex_to_rgb(base_color)
    if factor > 0:
        rgb = (
            int(round(r + (255 - r) * factor)),
            int(round(g + (255 - g) * factor)),
            int(round(b + (255 - b) * factor)),
        )
        return rgb_to_hex(rgb)
    if factor < 0:
        rgb = (
            int(round(r * (1.0 + factor))),
            int(round(g * (1.0 + factor))),
            int(round(b * (1.0 + factor))),
        )
        return rgb_to_hex(rgb)
    return base_color.upper()


def get_route_color_map(routes: list[tuple[str, str]]) -> dict[str, dict[str, str]]:
    """Assigns colors per month using the exact original visualize_calendar.py algorithm."""
    sorted_routes = sorted(set(routes))
    unique_route_names = sorted({r for r, _ in sorted_routes})

    base_colors: dict[str, str] = {}
    non_lrt_count = 0
    for route in unique_route_names:
        if route in LRT_COLORS:
            base_colors[route] = LRT_COLORS[route]
        else:
            palette_idx = non_lrt_count % len(DEFAULT_COLORS)
            wrap_count = non_lrt_count // len(DEFAULT_COLORS)
            base_color = DEFAULT_COLORS[palette_idx]
            if wrap_count > 0:
                darken_factor = max(-0.8, -0.2 * wrap_count)
                base_colors[route] = adjust_color(base_color, factor=darken_factor)
            else:
                base_colors[route] = base_color
            non_lrt_count += 1

    color_map: dict[str, dict[str, str]] = {}
    for route, direction in sorted_routes:
        if route not in color_map:
            color_map[route] = {}
        directions = sorted({d for r, d in sorted_routes if r == route})
        dir_idx = directions.index(direction)
        shade_factor = 0.0 if dir_idx == 0 else 0.4
        color_map[route][direction] = adjust_color(base_colors[route], factor=shade_factor)

    return color_map


def build_direction_color_map(
    db: Database, rides: list[dict[str, Any]]
) -> dict[str, dict[str, str]]:
    """Builds the per-month route -> direction -> hex color map for the given rides."""
    _ = db  # Kept in signature for compatibility; per-month colors are computed directly from month rides
    route_pairs: list[tuple[str, str]] = []
    for r in rides:
        route = (r.get("route") or "Unknown Route").strip()
        direction = (r.get("direction") or "Unknown Dir").strip()
        route_pairs.append((route, direction))
    return get_route_color_map(route_pairs)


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
        route = (r.get("route") or "Unknown Route").strip()
        direction = (r.get("direction") or "Unknown Dir").strip()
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
