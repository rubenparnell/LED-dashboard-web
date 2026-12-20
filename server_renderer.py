"""
Server-side 96x48 Pillow renderer & scene compiler.

Compiles every PageDefinition (Metro, Weather, Weather Graph, Films, Messages,
Clock, Link, Off, and Admin Visual Studio pages) on the VPS into a generic,
widget-free scene payload pushed over MQTT to `boards/<board_id>/scene`, plus a
preview PNG stored directly in `shared_state` for instant web Live Preview.
"""

import base64
import os
import re
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo
import qrcode
from PIL import Image, ImageDraw, ImageFont

from server_providers import (
    films_service,
    json_source_service,
    metro_service,
    weather_service,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONTS_DIR = os.path.join(BASE_DIR, "fonts")

PRIMARY_COLOUR = (246, 115, 25)
SECONDARY_COLOUR = (6, 234, 49)
RAIN_COLOUR = (33, 227, 253)
TEMP_COLOUR = (252, 238, 70)
UV_COLOUR = (253, 72, 34)

_VAR_RE = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")
_LOCAL_CLOCK_VARS = {
    "time", "time_hms", "date",
    "hour", "minute", "second",
    "day_name", "day", "month", "year",
}

_FONTS = None


def get_fonts():
    global _FONTS
    if _FONTS is None:
        _FONTS = {
            "4x6": ImageFont.truetype(os.path.join(FONTS_DIR, "4x6.bdf"), 6),
            "5x8": ImageFont.truetype(os.path.join(FONTS_DIR, "5x8.bdf"), 8),
            "10x20": ImageFont.truetype(os.path.join(FONTS_DIR, "10x20.bdf"), 20),
        }
    return _FONTS


def _png_bytes(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


def _extract_path(obj, path: str):
    cur = obj
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return ""
        else:
            return ""
    return cur


def _substitute(template: str, variables: dict, preserve_clock: bool = False) -> str:
    def repl(match):
        key = match.group(1)
        if preserve_clock and key in _LOCAL_CLOCK_VARS:
            return match.group(0)
        return str(variables.get(key, ""))

    return _VAR_RE.sub(repl, str(template or ""))


def _render_centered(width: int, height: int, lines: list[str], colour=PRIMARY_COLOUR) -> Image.Image:
    fonts = get_fonts()
    small = fonts["4x6"]
    img = Image.new("RGB", (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    step = 8
    y = max((height - (len(lines) * step - 2)) // 2, 0)
    for line in lines:
        tw = int(small.getlength(line))
        draw.text((max((width - tw) // 2, 0), y), line, font=small, fill=colour)
        y += step
    return img


def _draw_metro_platform(draw: ImageDraw.ImageDraw, width: int, ox: int, oy: int, station_code: str, platform: str):
    fonts = get_fonts()
    small, regular = fonts["4x6"], fonts["5x8"]
    trains = metro_service.get_trains(station_code, platform)
    station_name = metro_service.station_name(station_code)

    y = oy
    draw.text((ox + 1, y), f"{station_name}: {platform}", font=small, fill=SECONDARY_COLOUR)
    y += 6

    if not trains:
        y += 2
        for line in ("There are no services", "from this platform"):
            x = ox + int(width / 2 - (len(line) * 4 / 2))
            draw.text((x, y), line, font=small, fill=PRIMARY_COLOUR)
            y += 7
        return

    for i, train in enumerate(trains):
        dest = str(train.get("destination", "Unknown"))
        is_long = len(dest) > 15
        dfont = small if is_long else regular
        if is_long and i == 0:
            y += 1
        draw.text((ox + 1, y), dest, font=dfont, fill=PRIMARY_COLOUR)

        due = str(train.get("dueIn", ""))
        if due in ("0", "-1"):
            due = "Due"
        due_y = y - 1 if is_long else y
        draw.text((ox + width - 5 * len(due), due_y), due, font=regular, fill=PRIMARY_COLOUR)
        y += 8


def _now_for_board(lat: float = 0.0, lon: float = 0.0, weather_data: dict | None = None) -> datetime:
    """Resolve current local datetime in the board location's timezone (never naive VPS UTC)."""
    if isinstance(weather_data, dict):
        tz_name = weather_data.get("timezone")
        if tz_name:
            try:
                return datetime.now(ZoneInfo(str(tz_name)))
            except Exception:
                pass
        offset = weather_data.get("utc_offset_seconds")
        if isinstance(offset, (int, float)):
            return datetime.now(timezone(timedelta(seconds=offset)))

    fallback_tz = weather_service.get_timezone_name(lat, lon)
    try:
        return datetime.now(ZoneInfo(fallback_tz))
    except Exception:
        return datetime.now(ZoneInfo("Europe/London"))


def _render_weather_columns(width: int, height: int, settings: dict) -> Image.Image:
    fonts = get_fonts()
    small = fonts["4x6"]
    lat = float(settings.get("lat", 0.0))
    lon = float(settings.get("lon", 0.0))
    data = weather_service.get_forecast(lat, lon)
    if not data:
        return _render_centered(width, height, ["Weather", "unavailable"])

    forecast_hours = settings.get("forecast_hours") or [9, 12, 15, 18]
    clean_hours = []
    for h in forecast_hours:
        try:
            clean_hours.append(int(h))
        except (TypeError, ValueError):
            pass
    forecast_hours = clean_hours or [9, 12, 15, 18]

    hourly = data.get("hourly", {})
    hours = hourly.get("time", [])
    temps = hourly.get("temperature_2m", [])
    probs = hourly.get("precipitation_probability", [])
    codes = hourly.get("weathercode", [])
    uvs = hourly.get("uv_index", [])
    is_days = hourly.get("is_day", [])
    today = _now_for_board(lat, lon, data).date()

    time_data = {}
    for i, t in enumerate(hours):
        dt = datetime.fromisoformat(t)
        if dt.hour in forecast_hours and dt.date() == today:
            time_data[dt.hour] = {
                "temp": temps[i],
                "prob": probs[i],
                "code": codes[i],
                "uv": uvs[i],
                "is_day": bool(is_days[i]),
            }

    img = Image.new("RGB", (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    num_cols = max(1, len(forecast_hours))
    col_w = width // num_cols
    icon_dim = min(24, col_w)

    for i, hr in enumerate(forecast_hours):
        x = i * col_w
        if hr in time_data:
            fc = time_data[hr]
            items = [
                (f"{hr}:00", 1, PRIMARY_COLOUR),
                (f"{round(fc['temp'])}°", 9, TEMP_COLOUR),
                (f"{fc['prob']}%", 16, RAIN_COLOUR),
                (f"{fc['uv']}", 23, UV_COLOUR),
            ]
            for txt, ty, col in items:
                tx = x + (col_w - small.getlength(txt)) // 2
                draw.text((tx, ty), txt, font=small, fill=col)

            icon = weather_service.get_icon(fc["code"], fc["is_day"], (icon_dim, icon_dim))
            if icon:
                img.paste(icon, (x + (col_w - icon.width) // 2, 25), icon)

        if i < num_cols - 1:
            draw.line([(x + col_w - 1, 0), (x + col_w - 1, height)], fill=(50, 50, 50))

    return img


def _render_weather_graph(width: int, height: int, settings: dict) -> Image.Image:
    fonts = get_fonts()
    small = fonts["4x6"]
    lat = float(settings.get("lat", 0.0))
    lon = float(settings.get("lon", 0.0))
    data = weather_service.get_forecast(lat, lon)
    if not data:
        return _render_centered(width, height, ["Weather graph", "unavailable"])

    hourly = data.get("hourly", {})
    hours = hourly.get("time", [])
    temps = hourly.get("temperature_2m", [])
    probs = hourly.get("precipitation_probability", [])
    uvs = hourly.get("uv_index", [])

    now = _now_for_board(lat, lon, data)
    today = now.date()
    times, t_temps, t_probs, t_uvs = [], [], [], []
    for i, t in enumerate(hours):
        dt = datetime.fromisoformat(t)
        if dt.date() == today:
            times.append(dt)
            t_temps.append(temps[i])
            t_probs.append(probs[i])
            t_uvs.append(uvs[i])

    if not times:
        return _render_centered(width, height, ["No weather data", "for today"])

    side_w = 18
    graph_w = width - side_w
    max_y = height - 1
    img = Image.new("RGB", (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(img)

    min_t, max_t = min(t_temps), max(t_temps)
    t_range = (max_t - min_t) or 1

    scale_x = lambda h: max(0, min(graph_w - 1, int(h / 24 * graph_w)))
    scale_yt = lambda v: max(0, min(max_y, int(max_y - ((v - min_t) / t_range * max_y))))
    scale_yp = lambda v: max(0, min(max_y, int(max_y - (v / 100 * max_y))))
    scale_yu = lambda v: max(0, min(max_y, int(max_y - (v / 11 * max_y))))

    for i in range(1, len(times)):
        x1, x2 = scale_x(times[i - 1].hour), scale_x(times[i].hour)
        draw.line((x1, scale_yt(t_temps[i - 1]), x2, scale_yt(t_temps[i])), fill=TEMP_COLOUR, width=1)
        draw.line((x1, scale_yp(t_probs[i - 1]), x2, scale_yp(t_probs[i])), fill=RAIN_COLOUR, width=1)
        draw.line((x1, scale_yu(t_uvs[i - 1]), x2, scale_yu(t_uvs[i])), fill=UV_COLOUR, width=1)

    cx = scale_x(now.hour + now.minute / 60)
    draw.line((cx, 0, cx, height), fill=PRIMARY_COLOUR, width=1)

    cur_t = cur_p = cur_u = None
    for i, dt in enumerate(times):
        if dt.hour == now.hour:
            cur_t, cur_p, cur_u = round(t_temps[i]), round(t_probs[i]), round(t_uvs[i], 1)
            break
    if cur_t is None:
        cur_t, cur_p, cur_u = round(t_temps[-1]), round(t_probs[-1]), round(t_uvs[-1], 1)

    px = width - side_w
    draw.line((px - 1, 0, px - 1, height), fill=SECONDARY_COLOUR, width=1)
    draw.text((px + 1, 0), now.strftime("%H:%M"), font=small, fill=PRIMARY_COLOUR)
    draw.text((px + 1, 7), f"{round(cur_t)}°", font=small, fill=TEMP_COLOUR)
    draw.text((px + 1, 14), f"↑{round(max_t)}°", font=small, fill=(255, 0, 0))
    draw.text((px + 1, 21), f"↓{round(min_t)}°", font=small, fill=(0, 0, 255))
    draw.text((px + 1, 28), f"{round(cur_p)}%", font=small, fill=RAIN_COLOUR)
    draw.text((px + 1, 35), f"ƀ{cur_u}", font=small, fill=UV_COLOUR)
    return img


def _wrap_messages(messages_data: list[dict], lines_per_page: int = 8) -> list[tuple[str, object]]:
    all_lines: list[tuple[str, object]] = []
    for message in messages_data:
        text = str(message.get("text", "")).strip()
        colour = message.get("colour") or PRIMARY_COLOUR
        if not text:
            continue
        words = text.split()
        cur = ""
        limit_fn = lambda: 21 if (len(all_lines) + 1) % lines_per_page == 0 else 24
        for word in words:
            lim = limit_fn()
            if not cur:
                while len(word) > lim:
                    all_lines.append((word[:lim], colour))
                    word = word[lim:]
                    lim = limit_fn()
                cur = word
            elif len(cur) + 1 + len(word) <= lim:
                cur = f"{cur} {word}"
            else:
                all_lines.append((cur, colour))
                lim = limit_fn()
                while len(word) > lim:
                    all_lines.append((word[:lim], colour))
                    word = word[lim:]
                    lim = limit_fn()
                cur = word
        if cur:
            all_lines.append((cur, colour))
    return all_lines


def _render_messages_pages(width: int, height: int, messages_data: list[dict]) -> list[Image.Image]:
    fonts = get_fonts()
    small = fonts["4x6"]
    lines_per_page = 8
    all_lines = _wrap_messages(messages_data, lines_per_page=lines_per_page)
    total_pages = max(1, (len(all_lines) + lines_per_page - 1) // lines_per_page)

    pages = []
    for p in range(total_pages):
        img = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(img)
        chunk = all_lines[p * lines_per_page : (p + 1) * lines_per_page]
        y = 0
        for line, col in chunk:
            draw.text((0, y), line, font=small, fill=col)
            y += 6
        ptxt = f"{p + 1}/{total_pages}"
        bbox = draw.textbbox((0, 0), ptxt, font=small)
        tw = bbox[2] - bbox[0]
        draw.text((width - tw, height - 6), ptxt, font=small, fill=RAIN_COLOUR)
        pages.append(img)
    return pages


def _compile_films_primitive_pages(overlay_elements: list[dict]) -> tuple[list[list[dict]], Image.Image]:
    """
    Compile Jam Jar Cinema showtimes into generic scrolling `text` primitives
    so the Pi animates smoothly at 12.5 FPS with zero cinema-specific code.
    """
    films_map = films_service.get_films()
    if not films_map:
        fallback_page = [
            {
                "type": "text",
                "x": 48,
                "y": 21,
                "font": "4x6",
                "colour": "#f67319",
                "align": "center",
                "value": "No films found",
            },
            *overlay_elements,
        ]
        preview = _render_primitive_list(96, 48, fallback_page, {})
        return [fallback_page], preview

    films = list(films_map.items())
    per_page = 4
    total_pages = max(1, (len(films) + per_page - 1) // per_page)
    pages: list[list[dict]] = []

    for p in range(total_pages):
        visible = films[p * per_page : (p + 1) * per_page]
        els: list[dict] = []
        y = 0
        for title, times in visible:
            els.append({
                "type": "text",
                "x": 0,
                "y": y,
                "font": "4x6",
                "colour": "#f67319",
                "align": "left",
                "scroll": True,
                "value": title,
            })
            y += 6
            els.append({
                "type": "text",
                "x": 0,
                "y": y,
                "font": "4x6",
                "colour": "#06ea31",
                "align": "left",
                "scroll": True,
                "value": ", ".join(times),
            })
            y += 6

        els.append({
            "type": "text",
            "x": 84,
            "y": 43,
            "font": "4x6",
            "colour": "#21e3fd",
            "align": "left",
            "value": f"{p + 1}/{total_pages}",
        })
        els.extend(overlay_elements)
        pages.append(els)

    preview = _render_primitive_list(96, 48, pages[0], {})
    return pages, preview


def _render_primitive_list(
    width: int,
    height: int,
    elements: list[dict],
    variables: dict,
    base_image: Image.Image | None = None,
) -> Image.Image:
    fonts = get_fonts()
    img = base_image.copy() if base_image is not None else Image.new("RGB", (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(img)

    for el in elements:
        if not isinstance(el, dict):
            continue
        t = el.get("type")
        if t == "rect":
            x, y = int(el.get("x", 0)), int(el.get("y", 0))
            w, h = int(el.get("w", 1)), int(el.get("h", 1))
            draw.rectangle(
                (x, y, x + max(0, w - 1), y + max(0, h - 1)),
                fill=el.get("fill") or None,
                outline=el.get("outline") or None,
            )
        elif t == "line":
            draw.line(
                (int(el.get("x1", 0)), int(el.get("y1", 0)), int(el.get("x2", 0)), int(el.get("y2", 0))),
                fill=el.get("colour", "#ffffff"),
                width=max(1, int(el.get("width", 1))),
            )
        elif t == "text":
            fname = (el.get("font") or "4x6").strip().lower()
            font = fonts.get(fname, fonts["4x6"])
            txt = _substitute(el.get("value", ""), variables)
            if not txt:
                continue
            x, y = int(el.get("x", 0)), int(el.get("y", 0))
            align = (el.get("align") or "left").lower()
            if align == "center":
                x = int(x - font.getlength(txt) / 2)
            elif align == "right":
                x = int(x - font.getlength(txt))
            draw.text((x, y), txt, font=font, fill=el.get("colour", "#ffffff"))
        elif t == "qr":
            size = max(16, min(min(width, height), int(el.get("size", 32))))
            val = _substitute(el.get("value", ""), variables)
            if val:
                qr = qrcode.QRCode(
                    version=None,
                    error_correction=qrcode.constants.ERROR_CORRECT_L,
                    box_size=1,
                    border=0,
                )
                qr.add_data(val)
                qr.make(fit=True)
                qimg = qr.make_image(fill_color="white", back_color="black").convert("RGB")
                if qimg.width != size and size != 33:
                    qimg = qimg.resize((size, size), Image.NEAREST)
                img.paste(qimg, (int(el.get("x", 0)), int(el.get("y", 0))))

    return img


def _default_countdown_target(now: datetime) -> str:
    target_year = now.year if (now.month, now.day) <= (12, 25) else now.year + 1
    return f"{target_year}-12-25T00:00"


def _compute_datetime_tokens(prefix: str, raw_target: str, now: datetime) -> dict:
    try:
        dt = datetime.fromisoformat(raw_target)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=now.tzinfo)
        else:
            dt = dt.astimezone(now.tzinfo)
    except Exception:
        dt = datetime(now.year + 1, 1, 1, 0, 0, tzinfo=now.tzinfo)

    total_sec = int((dt - now).total_seconds())
    if total_sec <= 0:
        days = hours = mins = secs = 0
        main_str = "DONE!"
        sub_str = dt.strftime("%d %b %H:%M")
    else:
        days, rem = divmod(total_sec, 86400)
        hours, rem = divmod(rem, 3600)
        mins, secs = divmod(rem, 60)
        if days >= 100:
            main_str = f"{days} DAYS"
            sub_str = dt.strftime("%d %b %Y")
        elif days >= 1:
            main_str = f"{days}d {hours:02d}h"
            sub_str = f"{mins}m · {dt.strftime('%d %b %H:%M')}"
        else:
            main_str = f"{hours:02d}h {mins:02d}m"
            sub_str = f"Until {dt.strftime('%H:%M')}"

    return {
        f"{prefix}_days": str(days),
        f"{prefix}_hours": f"{hours:02d}",
        f"{prefix}_mins": f"{mins:02d}",
        f"{prefix}_secs": f"{secs:02d}",
        f"{prefix}_date": dt.strftime("%d %b"),
        f"{prefix}_time": dt.strftime("%H:%M"),
        f"{prefix}_year": dt.strftime("%Y"),
        f"{prefix}_main": main_str,
        f"{prefix}_sub": sub_str,
    }


def _compute_countdown_vars(settings: dict, now: datetime, page_slug: str | None = None, page_label: str | None = None) -> dict:
    all_page_vars = settings.get("page_vars") if isinstance(settings.get("page_vars"), dict) else {}
    per_page = all_page_vars.get(page_slug) if (page_slug and isinstance(all_page_vars.get(page_slug), dict)) else {}

    # Prefer per-page values; only fall back to legacy global countdown_* on the built-in 'countdown' page
    legacy_title = settings.get("countdown_title") if page_slug in (None, "countdown") else None
    legacy_target = settings.get("countdown_target") if page_slug in (None, "countdown") else None

    fallback_title = (page_label or "Christmas") if page_slug not in (None, "countdown") else "Christmas"
    title = str(per_page.get("countdown_title") or legacy_title or fallback_title).strip()[:24] or "Countdown"
    raw_target = str(per_page.get("countdown_target") or legacy_target or "").strip() or _default_countdown_target(now)

    return {
        "countdown_title": title.upper(),
        **_compute_datetime_tokens("countdown", raw_target, now),
    }


def _resolve_user_vars(page_dict: dict, settings: dict, slug: str, now: datetime) -> dict:
    """Resolve user-configurable variables defined on a page, isolated per page slug."""
    ds = page_dict.get("data_source")
    if not isinstance(ds, dict):
        return {}
    user_vars = ds.get("user_vars")
    if not isinstance(user_vars, list):
        return {}

    all_page_vars = settings.get("page_vars") if isinstance(settings.get("page_vars"), dict) else {}
    saved_for_page = all_page_vars.get(slug) if isinstance(all_page_vars.get(slug), dict) else {}

    resolved = {}
    for item in user_vars:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        vtype = str(item.get("type") or "text").strip().lower()
        default_val = str(item.get("default") if item.get("default") is not None else "")
        raw_val = saved_for_page.get(key)
        val = str(raw_val) if raw_val is not None and str(raw_val) != "" else default_val

        resolved[key] = val
        if vtype == "datetime":
            target_str = val.strip() or _default_countdown_target(now)
            resolved.update(_compute_datetime_tokens(key, target_str, now))
    return resolved


def compile_board_scene(
    page_dict: dict,
    board_id: str,
    settings: dict,
    ordered_messages: list[dict],
    dashboard_url: str = "https://dash.rubenp.com",
) -> tuple[dict, bytes]:
    """
    Compile a PageDefinition manifest dict for a specific board into:
      (scene_payload_dict_for_pi, preview_png_bytes_for_web)
    """
    slug = page_dict["slug"]
    brightness = int(page_dict.get("brightness", 100))
    refresh_seconds = int(page_dict.get("refresh_seconds", 30))

    if page_dict.get("screen_off"):
        blank = Image.new("RGB", (96, 48), (0, 0, 0))
        return {"mode": slug, "kind": "off", "brightness": 0}, _png_bytes(blank)

    lat_f = float(settings.get("lat", 0.0) or 0.0)
    lon_f = float(settings.get("lon", 0.0) or 0.0)
    now = _now_for_board(lat_f, lon_f)
    link_url = f"{dashboard_url.rstrip('/')}/addBoard/{board_id}"
    short_url = link_url.replace("https://", "").replace("http://", "")
    chunks = [short_url[i : i + 15] for i in range(0, len(short_url), 15)]

    variables = {
        "time": now.strftime("%H:%M"),
        "time_hms": now.strftime("%H:%M:%S"),
        "hour": now.strftime("%H"),
        "minute": now.strftime("%M"),
        "second": now.strftime("%S"),
        "date": now.strftime("%a %d %b"),
        "day_name": now.strftime("%a"),
        "day": now.strftime("%d"),
        "month": now.strftime("%b"),
        "year": now.strftime("%Y"),
        "board_id": board_id,
        "lat": settings.get("lat", 0.0),
        "lon": settings.get("lon", 0.0),
        "station1": settings.get("station1", "TYN"),
        "station2": settings.get("station2", "TYN"),
        "link_url": link_url,
        "link_line_1": chunks[0] if len(chunks) > 0 else "",
        "link_line_2": chunks[1] if len(chunks) > 1 else "",
        "link_line_3": chunks[2] if len(chunks) > 2 else "",
        "link_line_4": chunks[3] if len(chunks) > 3 else "",
        **_compute_countdown_vars(settings, now, page_slug=slug, page_label=page_dict.get("label")),
        **_resolve_user_vars(page_dict, settings, slug, now),
    }

    ds = page_dict.get("data_source")
    if isinstance(ds, dict) and ds.get("url"):
        resolved_url = _substitute(ds["url"], variables)
        payload = json_source_service.fetch(
            resolved_url,
            ttl=int(ds.get("ttl", 300)),
            headers=ds.get("headers") if isinstance(ds.get("headers"), dict) else None,
        )
        if payload is not None and isinstance(ds.get("fields"), dict):
            for k, path in ds["fields"].items():
                variables[str(k)] = _extract_path(payload, str(path))

    layout = page_dict.get("layout") or []
    widgets = [el for el in layout if isinstance(el, dict) and el.get("type") == "widget"]
    non_widgets = [el for el in layout if isinstance(el, dict) and el.get("type") != "widget"]
    has_qr = any(el.get("type") == "qr" for el in non_widgets)

    # Case 1: Films scroller -> compile centrally scraped films into generic scrolling text primitives
    if any(w.get("widget") == "films_scroller" for w in widgets):
        resolved_overlays = []
        for el in non_widgets:
            copy_el = dict(el)
            if copy_el.get("type") == "text":
                copy_el["value"] = _substitute(copy_el.get("value", ""), variables, preserve_clock=True)
            resolved_overlays.append(copy_el)

        prim_pages, preview_img = _compile_films_primitive_pages(resolved_overlays)
        scene = {
            "mode": slug,
            "kind": "primitives",
            "brightness": brightness,
            "tick": 0.08,
            "page_ticks": 400,
            "pages": prim_pages,
        }
        return scene, _png_bytes(preview_img)

    # Case 2: Pure local primitive layout with live clock variables (e.g. 'clock') -> tick locally on Pi!
    uses_live_clock = any(
        el.get("type") == "text" and ("time_hms" in str(el.get("value", "")) or "{{ time }}" in str(el.get("value", "")))
        for el in non_widgets
    )
    if not widgets and not has_qr and not (isinstance(ds, dict) and ds.get("url")) and uses_live_clock:
        resolved_els = []
        for el in non_widgets:
            copy_el = dict(el)
            if copy_el.get("type") == "text":
                copy_el["value"] = _substitute(copy_el.get("value", ""), variables, preserve_clock=True)
            resolved_els.append(copy_el)
        preview_img = _render_primitive_list(96, 48, non_widgets, variables)
        scene = {
            "mode": slug,
            "kind": "primitives",
            "brightness": brightness,
            "tick": 1.0,
            "page_ticks": 0,
            "pages": [resolved_els],
        }
        return scene, _png_bytes(preview_img)

    # Case 3: Multi-page messages board -> render all message pages on VPS as crisp PNG frames
    if any(w.get("widget") == "messages_board" for w in widgets):
        base_pages = _render_messages_pages(96, 48, ordered_messages)
        final_pages = [_render_primitive_list(96, 48, non_widgets, variables, base_image=p) for p in base_pages]
        b64_frames = [base64.b64encode(_png_bytes(p)).decode("ascii") for p in final_pages]
        scene = {
            "mode": slug,
            "kind": "frames",
            "brightness": brightness,
            "interval": max(3, refresh_seconds),
            "frames": b64_frames,
        }
        return scene, _png_bytes(final_pages[0])

    # Case 4: Standard / Widget / Custom API pages -> render exact 96x48 PNG centrally on VPS
    img = Image.new("RGB", (96, 48), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    fonts = get_fonts()

    for el in layout:
        if not isinstance(el, dict):
            continue
        t = el.get("type")
        if t == "widget":
            wkind = el.get("widget")
            ox, oy = int(el.get("x", 0)), int(el.get("y", 0))
            if wkind == "metro_platform":
                slot = 2 if int(el.get("slot", 1)) == 2 else 1
                st = settings.get(f"station{slot}", settings.get("station", "TYN"))
                pl = settings.get(f"platform{slot}", str(slot))
                _draw_metro_platform(draw, int(el.get("w", 96)), ox, oy, st, pl)
            elif wkind == "weather_columns":
                sub = _render_weather_columns(96, 48, settings)
                img.paste(sub, (ox, oy))
            elif wkind == "weather_graph":
                sub = _render_weather_graph(96, 48, settings)
                img.paste(sub, (ox, oy))
        else:
            img = _render_primitive_list(96, 48, [el], variables, base_image=img)
            draw = ImageDraw.Draw(img)

    png = _png_bytes(img)
    scene = {
        "mode": slug,
        "kind": "frames",
        "brightness": brightness,
        "interval": max(5, refresh_seconds),
        "frames": [base64.b64encode(png).decode("ascii")],
    }
    return scene, png
