"""ETS Blue transit widget payload builder and calendar strip PNG renderer.

Reuses the portal's exact per-month route color map and +40% direction shading
from app.calendar_render so widget visuals match the main calendar identically.
"""

from __future__ import annotations

import calendar
import datetime as dt
import io
from typing import Any

from PIL import Image, ImageDraw

from app.calendar_render import (
    UNKNOWN_COLOR,
    _load_font,
    _text_luminance,
    get_route_color_map,
)
from app.db import Database

ETS_BLUE = "#003DA5"
ETS_BLUE_DARK = "#002B75"
ETS_BLUE_CARD = "#0A4BBE"


def _format_duration_label(total_seconds: int | None) -> str:
    if total_seconds is None or total_seconds <= 0:
        return "0m"
    minutes = int(round(total_seconds / 60))
    if minutes < 60:
        return f"{minutes}m"
    hours, rem_min = divmod(minutes, 60)
    if rem_min == 0:
        return f"{hours}h"
    return f"{hours}h {rem_min}m"


def _text_color_for_bg(hex_color: str) -> str:
    return "#111111" if _text_luminance(hex_color) > 155 else "#FFFFFF"


def _parse_start_dt(ride: dict[str, Any]) -> dt.datetime | None:
    raw = ride.get("start_time") or ""
    try:
        return dt.datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None


def build_widget_payload(
    db: Database,
    user_id: int,
    *,
    today: dt.date,
    days: int = 5,
    recent_limit: int = 6,
) -> dict[str, Any]:
    """Builds the KWGT-ready JSON payload for the ETS Blue transit widget."""
    clamped_days = max(1, min(7, int(days)))
    recent_cap = max(1, min(20, int(recent_limit)))

    rides = db.list_rides(user_id, include_deleted=False, order_desc=False)

    parsed_rides: list[tuple[dt.datetime, dict[str, Any]]] = []
    for r in rides:
        if r.get("status") == "deleted":
            continue
        sdt = _parse_start_dt(r)
        if sdt is None:
            continue
        parsed_rides.append((sdt, r))

    # Build per-month color maps matching app.calendar_render exactly
    month_pairs: dict[tuple[int, int], list[tuple[str, str]]] = {}
    for sdt, r in parsed_rides:
        key = (sdt.year, sdt.month)
        route = (r.get("route") or "Unknown Route").strip()
        direction = (r.get("direction") or "Unknown Dir").strip()
        month_pairs.setdefault(key, []).append((route, direction))

    month_color_maps = {key: get_route_color_map(pairs) for key, pairs in month_pairs.items()}

    def ride_color(sdt: dt.datetime, r: dict[str, Any]) -> str:
        route = (r.get("route") or "Unknown Route").strip()
        direction = (r.get("direction") or "Unknown Dir").strip()
        return (
            month_color_maps.get((sdt.year, sdt.month), {})
            .get(route, {})
            .get(direction, UNKNOWN_COLOR)
        )

    # Group rides by calendar date
    by_date: dict[dt.date, list[tuple[dt.datetime, dict[str, Any]]]] = {}
    for sdt, r in parsed_rides:
        by_date.setdefault(sdt.date(), []).append((sdt, r))
    for items in by_date.values():
        items.sort(key=lambda pair: pair[0])

    # Summary stats
    today_items = by_date.get(today, [])
    today_rides_count = len(today_items)
    today_duration_seconds = sum(
        int(r["duration_seconds"])
        for _, r in today_items
        if r.get("duration_seconds") and int(r["duration_seconds"]) > 0
    )

    week_dates = [today - dt.timedelta(days=offset) for offset in range(6, -1, -1)]
    week_counts: list[int] = []
    week_duration_seconds = 0
    for d in week_dates:
        items = by_date.get(d, [])
        week_counts.append(len(items))
        week_duration_seconds += sum(
            int(r["duration_seconds"])
            for _, r in items
            if r.get("duration_seconds") and int(r["duration_seconds"]) > 0
        )

    max_week_count = max(week_counts) if week_counts else 0
    week_bars: list[dict[str, Any]] = []
    for d, count in zip(week_dates, week_counts, strict=True):
        height_pct = int(round((count / max_week_count) * 100)) if max_week_count > 0 else 0
        week_bars.append(
            {
                "date": d.isoformat(),
                "label": d.strftime("%a"),
                "short_label": d.strftime("%a")[0],
                "day_num": d.day,
                "rides": count,
                "is_today": d == today,
                "height_pct": height_pct,
            }
        )

    month_rides_count = sum(
        1 for sdt, _ in parsed_rides if sdt.year == today.year and sdt.month == today.month
    )

    # Calendar strip days (ending on today)
    strip_dates = [today - dt.timedelta(days=offset) for offset in range(clamped_days - 1, -1, -1)]
    calendar_days: list[dict[str, Any]] = []
    for d in strip_dates:
        items = by_date.get(d, [])
        day_rides: list[dict[str, Any]] = []
        for sdt, r in items:
            route = (r.get("route") or "Unknown Route").strip()
            direction = (r.get("direction") or "Unknown Dir").strip()
            color = ride_color(sdt, r)
            dur = r.get("duration_seconds")
            dur_int = int(dur) if dur is not None and int(dur) > 0 else None
            day_rides.append(
                {
                    "id": r.get("id"),
                    "route": route,
                    "direction": direction,
                    "entry_stop": r.get("entry_stop") or "",
                    "exit_stop": r.get("exit_stop"),
                    "time_label": sdt.strftime("%H:%M"),
                    "duration_seconds": dur_int,
                    "duration_label": _format_duration_label(dur_int) if dur_int else "—",
                    "color": color,
                    "text_color": _text_color_for_bg(color),
                    "status": r.get("status", "confirmed"),
                    "is_guessed": bool(r.get("is_guessed", False)),
                }
            )
        calendar_days.append(
            {
                "date": d.isoformat(),
                "dow": d.strftime("%a"),
                "day_num": d.day,
                "is_today": d == today,
                "ride_count": len(day_rides),
                "rides": day_rides,
            }
        )

    # Recent rides (most recent first)
    recent_rides: list[dict[str, Any]] = []
    for sdt, r in sorted(parsed_rides, key=lambda pair: pair[0], reverse=True)[:recent_cap]:
        route = (r.get("route") or "Unknown Route").strip()
        direction = (r.get("direction") or "Unknown Dir").strip()
        color = ride_color(sdt, r)
        dur = r.get("duration_seconds")
        dur_int = int(dur) if dur is not None and int(dur) > 0 else None
        recent_rides.append(
            {
                "id": r.get("id"),
                "route": route,
                "direction": direction,
                "entry_stop": r.get("entry_stop") or "",
                "exit_stop": r.get("exit_stop"),
                "start_time": r.get("start_time"),
                "end_time": r.get("end_time"),
                "date_label": sdt.strftime("%b %-d")
                if _supports_dash_format()
                else sdt.strftime("%b %d").replace(" 0", " "),
                "time_label": sdt.strftime("%H:%M"),
                "duration_seconds": dur_int,
                "duration_label": _format_duration_label(dur_int) if dur_int else "—",
                "color": color,
                "text_color": _text_color_for_bg(color),
                "status": r.get("status", "confirmed"),
                "is_guessed": bool(r.get("is_guessed", False)),
            }
        )

    return {
        "days": clamped_days,
        "summary": {
            "today": today.isoformat(),
            "date_label": today.strftime("%a, %b %-d")
            if _supports_dash_format()
            else today.strftime("%a, %b %d").replace(" 0", " "),
            "month_name": f"{calendar.month_name[today.month]} {today.year}",
            "today_rides": today_rides_count,
            "today_duration_seconds": today_duration_seconds,
            "today_duration_label": _format_duration_label(today_duration_seconds),
            "week_rides": sum(week_counts),
            "week_duration_seconds": week_duration_seconds,
            "week_duration_label": _format_duration_label(week_duration_seconds),
            "month_rides": month_rides_count,
            "updated_at": dt.datetime.now(dt.UTC).isoformat(),
        },
        "week_bars": week_bars,
        "calendar_days": calendar_days,
        "recent_rides": recent_rides,
    }


def _supports_dash_format() -> bool:
    try:
        dt.date(2026, 1, 5).strftime("%-d")
        return True
    except ValueError:
        return False


def render_widget_calendar_strip_png(payload: dict[str, Any]) -> bytes:
    """Renders a crisp stacked-bar calendar strip PNG for KWGT Image modules."""
    days: list[dict[str, Any]] = payload.get("calendar_days") or []
    n_days = max(1, len(days))

    img_w = 900
    img_h = 260
    pad_x = 18
    pad_top = 14
    pad_bottom = 14
    header_h = 34
    col_gap = 10

    usable_w = img_w - pad_x * 2 - col_gap * (n_days - 1)
    col_w = usable_w / n_days
    bar_y0 = pad_top + header_h
    bar_y1 = img_h - pad_bottom
    bar_h_total = bar_y1 - bar_y0

    img = Image.new("RGBA", (img_w, img_h), (0, 61, 165, 255))
    draw = ImageDraw.Draw(img)

    dow_font = _load_font(20, bold=True)
    day_font = _load_font(18, bold=False)
    route_font = _load_font(20, bold=True)
    empty_font = _load_font(18, bold=False)

    for idx, day in enumerate(days):
        x0 = int(round(pad_x + idx * (col_w + col_gap)))
        x1 = int(round(x0 + col_w))
        cx = (x0 + x1) // 2

        is_today = bool(day.get("is_today"))
        dow_text = f"{day.get('dow', '')} {day.get('day_num', '')}".strip()
        bbox = draw.textbbox((0, 0), dow_text, font=dow_font if is_today else day_font)
        tw = bbox[2] - bbox[0]
        draw.text(
            (cx - tw // 2, pad_top + 4),
            dow_text,
            fill="#FFFFFF" if is_today else "#CFE0FF",
            font=dow_font if is_today else day_font,
        )

        # Underline today's header
        if is_today:
            draw.rounded_rectangle(
                [x0 + 18, pad_top + header_h - 6, x1 - 18, pad_top + header_h - 2],
                radius=2,
                fill="#FFFFFF",
            )

        trips: list[dict[str, Any]] = day.get("rides") or []
        if not trips:
            draw.rounded_rectangle(
                [x0, bar_y0, x1, bar_y1],
                radius=12,
                fill=(255, 255, 255, 34),
                outline=(255, 255, 255, 70),
                width=2,
            )
            dash_box = draw.textbbox((0, 0), "—", font=empty_font)
            dw = dash_box[2] - dash_box[0]
            dh = dash_box[3] - dash_box[1]
            draw.text(
                (cx - dw // 2, bar_y0 + (bar_h_total - dh) // 2 - 2),
                "—",
                fill=(255, 255, 255, 160),
                font=empty_font,
            )
            continue

        # Stacked route bars matching the portal calendar style
        n_trips = len(trips)
        seg_h = bar_h_total / n_trips
        for i, trip in enumerate(trips):
            sy0 = int(round(bar_y0 + i * seg_h))
            sy1 = int(round(bar_y0 + (i + 1) * seg_h))
            color = trip.get("color") or UNKNOWN_COLOR
            draw.rectangle(
                [x0, sy0, x1, sy1],
                fill=color,
                outline="#FFFFFF",
                width=2,
            )
            if (sy1 - sy0) >= 28:
                label = str(trip.get("route") or "?")
                # Shorten very long route names for narrow columns
                if len(label) > 10 and n_days >= 5:
                    label = label.replace(" Line", "")
                if len(label) > 12:
                    label = label[:11] + "…"
                t_fill = _text_color_for_bg(color)
                tb = draw.textbbox((0, 0), label, font=route_font)
                lw = tb[2] - tb[0]
                lh = tb[3] - tb[1]
                draw.text(
                    (cx - lw // 2, sy0 + (sy1 - sy0 - lh) // 2 - 2),
                    label,
                    fill=t_fill,
                    font=route_font,
                )

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
