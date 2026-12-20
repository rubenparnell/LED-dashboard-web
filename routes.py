from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, session, abort, Response
from flask_login import login_user, login_required, logout_user, current_user
from functools import wraps
import hmac
import requests
import json
import os
import re
import secrets
import time
import paho.mqtt.publish as publish
import ssl
import random
from models import User, Device, UserDeviceLink, Message, PageDefinition
from models import db
from incoming_mqtt_handler import start_website_mqtt_listener, shared_state, publish_message
from server_broadcaster import notify_mode_updated, push_scene_async
from server_providers import validate_public_http_url
from default_pages import get_default_blueprints_copy
from pages import (
    build_manifest,
    build_ordered_page_list,
    get_default_page_ids,
    sanitize_pages,
)

main = Blueprint('main', __name__)
start_website_mqtt_listener()

MQTT_BROKER = os.getenv('MQTT_BROKER')
MQTT_PORT = int(os.getenv('MQTT_PORT', 1883))
MQTT_USERNAME = os.getenv('MQTT_USERNAME')
MQTT_PWD = os.getenv('MQTT_PWD')

# Fetch station names
stations = {'APT': 'Airport', 'BDE': 'Bede', 'BFT': 'Bank Foot', 'BTN': 'Benton', 'BYK': 'Byker', 'BYW': 'Brockley Whins', 'CAL': 'Callerton Parkway', 'CEN': 'Central Station', 'CHI': 'Chichester', 'CRD': 'Chillingham Road', 'CUL': 'Cullercoats', 'EBO': 'East Boldon', 'FAW': 'Fawdon', 'FEL': 'Felling', 'FGT': 'Fellgate', 'FLE': 'Four Lane Ends', 'GHD': 'Gateshead', 'GST': 'Gateshead Stadium', 'HAY': 'Haymarket', 'HDR': 'Hadrian Road', 'HEB': 'Hebburn', 'HOW': 'Howdon', 'HTH': 'Heworth', 'ILF': 'Ilford Road', 'JAR': 'Jarrow', 'JES': 'Jesmond', 'KSP': 'Kingston Park', 'LBN': 'Longbenton', 'MAN': 'Manors', 'MLF': 'Millfield', 'MSN': 'Monkseaton', 'MSP': "St Peter's", 'MTS': 'Monument N-S', 'MTW': 'Monument W-E', 'MWL': 'Meadow Well', 'NPK': 'Northumberland Park', 'NSH': 'North Shields', 'PAL': 'Pallion', 'PCM': 'Percy Main', 'PLI': 'Park Lane', 'PLW': 'Pelaw', 'PMV': 'Palmersville', 'RGC': 'Regent Centre', 'SBN': 'Seaburn', 'SFC': 'Stadium of Light', 'SGF': 'South Gosforth', 'SHL': 'South Hylton', 'SJM': 'St James', 'SMD': 'Simonside', 'SMR': 'Shiremoor', 'SSS': 'South Shields', 'SUN': 'Sunderland', 'TDK': 'Tyne Dock', 'TYN': 'Tynemouth', 'UNI': 'University', 'WBR': 'Wansbeck Road', 'WJS': 'West Jesmond', 'WKG': 'Walkergate', 'WMN': 'West Monkseaton', 'WSD': 'Wallsend', 'WTL': 'Whitley Bay'}

# utils
def load_settings(board_id):
    settings, size = db.session.query(Device.settings, Device.size).filter_by(board_id=board_id).first()
    if settings != None:
        return settings
    else:
        if size == "large":
            return {
                "station1": "TYN",
                "platform1": "1",
                "station2": "TYN",
                "platform2": "2",
                "lat": 0.0,
                "lon": 0.0,
                "forecast_hours": [9, 12, 15, 18]
            }
        elif size == "small":
            return {
                "station": "TYN"
            }


def _get_ordered_messages(board_id: str):
    """Return (device, list_of_Message) ordered by device.settings['message_order']."""
    device = Device.query.filter_by(board_id=board_id).first()
    raw_messages = Message.query.filter_by(board_id=board_id).order_by(Message.id.asc()).all()
    if not device or not raw_messages:
        return device, raw_messages

    order = (device.settings or {}).get("message_order") or []
    by_id = {m.id: m for m in raw_messages}
    ordered = []
    seen = set()

    for mid in order:
        if mid in by_id and mid not in seen:
            ordered.append(by_id[mid])
            seen.add(mid)

    for m in raw_messages:
        if m.id not in seen:
            ordered.append(m)

    return device, ordered


def _get_message_colour(device: Device | None, msg: Message) -> str:
    if device and isinstance(device.settings, dict):
        colours = device.settings.get("message_colours")
        if isinstance(colours, dict):
            col = colours.get(str(msg.id))
            if isinstance(col, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", col):
                return col
    return msg.user.colour


def _save_message_meta(
    device: Device,
    ordered_ids: list[int] | None = None,
    set_colour: tuple[int, str] | None = None,
    remove_colour_id: int | None = None,
) -> None:
    if not device:
        return
    new_settings = dict(device.settings or {})
    if ordered_ids is not None:
        new_settings["message_order"] = ordered_ids
    colours = dict(new_settings.get("message_colours") or {})
    if set_colour is not None:
        mid, col = set_colour
        if re.fullmatch(r"#[0-9a-fA-F]{6}", str(col or "")):
            colours[str(mid)] = col
    if remove_colour_id is not None:
        colours.pop(str(remove_colour_id), None)
    new_settings["message_colours"] = colours
    device.settings = new_settings


def _serialize_board_messages(board_id: str, viewer_user_id: int | None = None) -> list[dict]:
    device, ordered = _get_ordered_messages(board_id)
    return [
        {
            "id": m.id,
            "text": m.message or "",
            "colour": _get_message_colour(device, m),
            "user_email": m.user.email,
            "is_current_user": (viewer_user_id is not None and m.user_id == viewer_user_id),
        }
        for m in ordered
    ]


def convertStationCode(code):
    return stations.get(code, "Unknown")


def _mqtt_publish(topic: str, payload: str, retain: bool = False) -> None:
    """Publish via the persistent MQTT client, falling back to publish.single if disconnected."""
    if publish_message(topic, payload, retain=retain):
        return
    publish.single(
        topic,
        payload,
        retain=retain,
        hostname=MQTT_BROKER,
        port=MQTT_PORT,
        auth={
            'username': MQTT_USERNAME,
            'password': MQTT_PWD
        },
        tls={
            'tls_version': ssl.PROTOCOL_TLSv1_2
        }
    )


_seeded_this_process = False


def _ensure_default_pages_seeded(seed_missing: bool = False) -> int:
    """
    Seed standard board pages into PageDefinition so all pages are managed via the VPS.
    Runs once per server boot to add any newly introduced default blueprints (such as
    `countdown`) without overwriting existing customized or disabled pages.
    """
    global _seeded_this_process
    if not seed_missing and _seeded_this_process:
        return 0

    defaults = get_default_blueprints_copy()
    existing_slugs = {
        row[0] for row in db.session.query(PageDefinition.slug).all()
    }
    _seeded_this_process = True

    added = 0
    for bp in defaults:
        if bp["slug"] in existing_slugs:
            continue
        page = PageDefinition(
            slug=bp["slug"],
            label=bp["label"],
            sizes=bp["sizes"],
            refresh_seconds=bp["refresh_seconds"],
            version=1,
            layout=bp["layout"],
            enabled=True,
        )
        page.set_data_source_and_meta(
            None,
            brightness=bp.get("brightness", 100),
            is_default=bp.get("is_default", True),
            screen_off=bp.get("screen_off", False),
        )
        db.session.add(page)
        added += 1

    if added:
        db.session.commit()
    return added


def _get_custom_pages_manifest_dicts(enabled_only: bool = True) -> list[dict]:
    _ensure_default_pages_seeded(seed_missing=False)
    query = PageDefinition.query
    if enabled_only:
        query = query.filter_by(enabled=True)
    return [p.to_manifest_dict() for p in query.order_by(PageDefinition.id.asc()).all()]


def _get_visible_pages_for_user(user) -> list[dict]:
    _ensure_default_pages_seeded(seed_missing=False)
    uid = user.id if (user and user.is_authenticated) else None
    admin_flag = is_admin_user(user)
    pages = PageDefinition.query.filter_by(enabled=True).order_by(PageDefinition.id.asc()).all()
    result = []
    for p in pages:
        if p.is_visible_to(uid, is_admin=admin_flag):
            d = p.to_manifest_dict()
            d["can_edit"] = p.can_edit(uid, is_admin=admin_flag)
            result.append(d)
    return result


def _publish_pages_manifest() -> tuple[bool, dict]:
    custom_pages = _get_custom_pages_manifest_dicts(enabled_only=True)
    manifest = build_manifest(custom_pages)
    try:
        _mqtt_publish("pages/manifest", json.dumps(manifest), retain=True)
        return True, manifest
    except Exception as exc:
        print(f"Failed to publish pages/manifest: {exc}")
        return False, manifest


def get_contrast_background(hex_colour):
    hex_colour = hex_colour.lstrip("#")
    r, g, b = tuple(int(hex_colour[i:i+2], 16) for i in (0, 2, 4))
    brightness = (r * 299 + g * 587 + b * 114) / 1000  # Per W3C standard

    # Light text? Use dark background. Dark text? Use light background.
    return "#000000" if brightness > 128 else "#ffffff"


def is_admin_user(user):
    if not user or not user.is_authenticated or not getattr(user, "email", None):
        return False
    raw = os.getenv("ADMIN_EMAILS", "")
    admin_emails = {e.strip().lower() for e in raw.split(",") if e.strip()}
    return user.email.strip().lower() in admin_emails


def admin_required(f):
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if not is_admin_user(current_user):
            abort(403)
        return f(*args, **kwargs)
    return decorated


@main.app_context_processor
def inject_admin_flag():
    return {"is_admin": is_admin_user(current_user)}


# Routes
@main.route('/')
def home():
    if current_user.is_authenticated:
        catalog = _get_visible_pages_for_user(current_user)
        allowed_by_size = {
            "large": {p["id"] for p in catalog if "large" in (p.get("sizes") or ["large"])},
            "small": {p["id"] for p in catalog if "small" in (p.get("sizes") or ["large"])},
        }
        links = db.session.query(UserDeviceLink).filter_by(user_id=current_user.id).all()
        user_devices = []
        for link in links:
            device = link.device
            frame_info = shared_state.get_frame(device.board_id)
            settings = device.settings or {}
            size_key = device.size if device.size in ("large", "small") else "large"
            raw_pages = settings.get("pages") or get_default_page_ids(device.size, catalog)
            enabled_pages = [pid for pid in raw_pages if pid in allowed_by_size[size_key]] or get_default_page_ids(device.size, catalog)
            user_devices.append({
                "device": device,
                "mode": shared_state.board_mode.get(device.board_id),
                "has_frame": frame_info is not None,
                "frame_ts": frame_info["ts"] if frame_info else None,
                "pages": enabled_pages,
            })

        return render_template('dashboard.html', devices=user_devices)
    else:
        return render_template('home.html')


@main.route('/board/<board_id>')
@login_required
def board_detail(board_id):
    device = Device.query.filter_by(board_id=board_id).first_or_404()
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        abort(403)

    catalog = _get_visible_pages_for_user(current_user)
    raw_settings = load_settings(board_id) or {}
    board_overrides = (device.settings or {}).get("page_overrides") if isinstance(device.settings, dict) else {}
    if not isinstance(board_overrides, dict):
        board_overrides = {}

    ordered_pages = build_ordered_page_list(raw_settings.get("pages"), device.size, catalog)
    by_slug_meta = {p["slug"]: p for p in catalog}
    for op in ordered_pages:
        src = by_slug_meta.get(op["id"], {})
        override = board_overrides.get(op["id"])
        if isinstance(override, dict) and override.get("label"):
            op["label"] = override["label"]
        op["id_db"] = src.get("id_db")
        op["is_custom_user"] = src.get("owner_user_id") is not None
        op["admin_only"] = bool(src.get("admin_only", False))
        op["is_overridden"] = op["id"] in board_overrides
        # Every page on the board can now be opened in the Visual Page Studio
        if op["is_custom_user"] and src.get("can_edit") and op["id_db"]:
            op["edit_url"] = url_for("main.user_edit_page", page_id=op["id_db"], board_id=board_id)
        else:
            op["edit_url"] = url_for("main.board_customize_page", board_id=board_id, slug=op["id"])
    enabled_pages = [p for p in ordered_pages if p["enabled"]]

    # Normalize forecast hours to 4 integer slots
    raw_hours = raw_settings.get("forecast_hours", [9, 12, 15, 18])
    if isinstance(raw_hours, str):
        raw_hours = raw_hours.split(",")
    forecast_hours_list = []
    for h in raw_hours:
        s = str(h).strip()
        if s.isdigit() and 0 <= int(s) <= 23:
            forecast_hours_list.append(int(s))
    default_slots = [9, 12, 15, 18]
    while len(forecast_hours_list) < 4:
        forecast_hours_list.append(default_slots[len(forecast_hours_list)])
    forecast_hours_list = forecast_hours_list[:4]

    try:
        lat_val = float(raw_settings.get("lat", 0.0))
    except (TypeError, ValueError):
        lat_val = 0.0
    try:
        lon_val = float(raw_settings.get("lon", 0.0))
    except (TypeError, ValueError):
        lon_val = 0.0

    # Inspect each page blueprint (including any per-board override) for contextual settings
    page_capabilities = {}
    for p in catalog:
        slug = p["slug"]
        ov = board_overrides.get(slug) if isinstance(board_overrides.get(slug), dict) else None
        layout_els = (ov.get("layout") if ov and "layout" in ov else p.get("layout")) or []
        widgets = {
            el.get("widget")
            for el in layout_els
            if isinstance(el, dict) and el.get("type") == "widget"
        }
        uses_countdown = slug == "countdown" or any(
            isinstance(el, dict) and el.get("type") == "text" and "countdown_" in str(el.get("value", ""))
            for el in layout_els
        )
        is_user_owned = p.get("owner_user_id") is not None
        if is_user_owned and p.get("can_edit") and p.get("id_db"):
            edit_url = url_for("main.user_edit_page", page_id=p["id_db"], board_id=board_id)
        else:
            edit_url = url_for("main.board_customize_page", board_id=board_id, slug=slug)
        ds_src = (ov.get("data_source") if ov and "data_source" in ov else p.get("data_source")) or {}
        user_vars_schema = ds_src.get("user_vars") if isinstance(ds_src, dict) and isinstance(ds_src.get("user_vars"), list) else []
        page_capabilities[slug] = {
            "label": (ov.get("label") if ov and ov.get("label") else p.get("label", slug)),
            "id_db": p.get("id_db"),
            "can_edit": True,
            "edit_url": edit_url,
            "is_overridden": ov is not None,
            "has_metro": ("metro_platform" in widgets) or slug == "metro",
            "has_weather_map": bool({"weather_columns", "weather_graph"} & widgets) or slug in ("weather", "weather_graph"),
            "has_weather_hours": ("weather_columns" in widgets) or slug == "weather",
            "has_messages": ("messages_board" in widgets) or slug == "messages",
            "has_countdown": uses_countdown,
            "user_vars": user_vars_schema,
            "screen_off": bool((ov.get("screen_off") if ov and "screen_off" in ov else p.get("screen_off", False))) or slug == "off",
        }

    frame_info = shared_state.get_frame(board_id)
    current_mode = shared_state.get_mode(board_id) or (enabled_pages[0]["id"] if enabled_pages else "clock")

    try:
        brightness_val = max(0, min(100, int(raw_settings.get("brightness", 100))))
    except (TypeError, ValueError):
        brightness_val = 100

    from datetime import datetime as _dt
    cur_year = _dt.now().year
    default_cd_target = f"{cur_year}-12-25T00:00"

    raw_page_vars = (device.settings or {}).get("page_vars") if isinstance(device.settings, dict) else {}
    page_vars_by_slug = {
        str(k): dict(v)
        for k, v in (raw_page_vars.items() if isinstance(raw_page_vars, dict) else [])
        if isinstance(v, dict)
    }
    # Ensure built-in 'countdown' inherits legacy board-level countdown_title/target if not yet migrated
    if "countdown" not in page_vars_by_slug:
        page_vars_by_slug["countdown"] = {
            "countdown_title": raw_settings.get("countdown_title") or "Christmas",
            "countdown_target": raw_settings.get("countdown_target") or default_cd_target,
        }

    view_settings = {
        "board_name": device.name or "",
        "station": raw_settings.get("station", "TYN"),
        "station1": raw_settings.get("station1", "TYN"),
        "platform1": raw_settings.get("platform1", "1"),
        "station2": raw_settings.get("station2", "TYN"),
        "platform2": raw_settings.get("platform2", "2"),
        "lat": lat_val,
        "lon": lon_val,
        "forecast_hours": forecast_hours_list,
        "brightness": brightness_val,
        "flip_180": bool(raw_settings.get("flip_180", False)),
        "countdown_title": raw_settings.get("countdown_title") or "Christmas",
        "countdown_target": raw_settings.get("countdown_target") or default_cd_target,
        "default_countdown_target": default_cd_target,
    }

    return render_template(
        "board_detail.html",
        device=device,
        settings=view_settings,
        page_vars_by_slug=page_vars_by_slug,
        ordered_pages=ordered_pages,
        enabled_pages=enabled_pages,
        page_capabilities=page_capabilities,
        stations=stations,
        board_messages=_serialize_board_messages(board_id, current_user.id),
        current_mode=current_mode,
        has_frame=frame_info is not None,
    )


@main.route('/api/board/<board_id>/settings', methods=['POST'])
@login_required
def api_update_board_settings(board_id):
    device = Device.query.filter_by(board_id=board_id).first_or_404()
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    current_settings = dict(load_settings(board_id) or {})
    if device.settings:
        for meta_key in ("message_order", "message_colours", "page_overrides", "page_vars"):
            if meta_key in device.settings:
                current_settings[meta_key] = device.settings[meta_key]

    if "board_name" in data:
        new_name = (str(data.get("board_name") or "").strip())[:128]
        device.name = new_name or None
        current_settings["board_name"] = device.name

    for key in ("station", "station1", "platform1", "station2", "platform2"):
        if key in data and data[key] is not None:
            current_settings[key] = str(data[key]).strip()

    if "lat" in data and "lon" in data:
        try:
            current_settings["lat"] = round(float(data["lat"]), 6)
            current_settings["lon"] = round(float(data["lon"]), 6)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid coordinates."}), 400

    if "forecast_hours" in data:
        raw_hours = data["forecast_hours"]
        if isinstance(raw_hours, list):
            parsed = []
            for h in raw_hours:
                s = str(h).strip()
                if s.isdigit() and 0 <= int(s) <= 23:
                    val = int(s)
                    if val not in parsed:
                        parsed.append(val)
            if len(parsed) != 4:
                return jsonify({"error": "Choose 4 different forecast hours."}), 400
            current_settings["forecast_hours"] = sorted(parsed)

    if "brightness" in data and data["brightness"] is not None:
        try:
            current_settings["brightness"] = max(0, min(100, int(data["brightness"])))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid brightness value."}), 400

    if "flip_180" in data and data["flip_180"] is not None:
        current_settings["flip_180"] = bool(data["flip_180"])

    target_page_slug = str(data.get("page_slug") or "").strip()[:64] or None
    if "countdown_title" in data or "countdown_target" in data:
        cd_slug = target_page_slug or "countdown"
        all_pvars = dict(current_settings.get("page_vars") or {}) if isinstance(current_settings.get("page_vars"), dict) else {}
        pvars = dict(all_pvars.get(cd_slug) or {}) if isinstance(all_pvars.get(cd_slug), dict) else {}
        if "countdown_title" in data:
            cd_title = str(data.get("countdown_title") or "Countdown").strip()[:24] or "Countdown"
            pvars["countdown_title"] = cd_title
            if cd_slug == "countdown":
                current_settings["countdown_title"] = cd_title
        if "countdown_target" in data:
            cd_target = str(data.get("countdown_target") or "").strip()[:32]
            if cd_target:
                pvars["countdown_target"] = cd_target
                if cd_slug == "countdown":
                    current_settings["countdown_target"] = cd_target
        all_pvars[cd_slug] = pvars
        current_settings["page_vars"] = all_pvars

    if "page_vars" in data and isinstance(data.get("page_vars"), dict) and target_page_slug:
        all_pvars = dict(current_settings.get("page_vars") or {}) if isinstance(current_settings.get("page_vars"), dict) else {}
        pvars = dict(all_pvars.get(target_page_slug) or {}) if isinstance(all_pvars.get(target_page_slug), dict) else {}
        for k, v in data["page_vars"].items():
            clean_k = re.sub(r"[^a-z0-9_]", "", str(k).strip().lower())[:32]
            if clean_k:
                pvars[clean_k] = str(v if v is not None else "").strip()[:120]
        all_pvars[target_page_slug] = pvars
        current_settings["page_vars"] = all_pvars

    catalog = _get_visible_pages_for_user(current_user)
    if "pages" in data:
        raw_pages = data.get("pages") or []
        if not isinstance(raw_pages, list) or len(raw_pages) == 0:
            return jsonify({"error": "Select at least one enabled page."}), 400
        current_settings["pages"] = sanitize_pages(raw_pages, device.size, catalog)

    device.settings = current_settings
    db.session.commit()

    # Broadcast updated settings & re-render current board scene immediately
    mqtt_settings = {
        k: v for k, v in current_settings.items()
        if k not in ("message_order", "message_colours", "page_overrides", "page_vars")
    }
    try:
        _mqtt_publish(f"boards/{board_id}/settings", json.dumps(mqtt_settings))
    except Exception as exc:
        print(f"MQTT settings publish failed for {board_id}: {exc}")

    push_scene_async(board_id)

    ordered_pages = build_ordered_page_list(current_settings.get("pages"), device.size, catalog)
    return jsonify({
        "ok": True,
        "board_name": device.name or "",
        "enabled_pages": [p for p in ordered_pages if p["enabled"]],
    }), 200


@main.route('/api/user/colour', methods=['POST'])
@login_required
def api_update_user_colour():
    data = request.get_json(silent=True) or {}
    colour = str(data.get("colour") or "").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", colour):
        return jsonify({"error": "Invalid hex colour."}), 400

    current_user.colour = colour
    db.session.commit()

    user_links = UserDeviceLink.query.filter_by(user_id=current_user.id).all()
    for ul in user_links:
        push_scene_async(ul.device.board_id)

    return jsonify({"ok": True, "colour": colour}), 200


@main.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        email = request.form['email']
        password = request.form['password']
        password2 = request.form['password2']
        if User.query.filter_by(email=email).first():
            flash('Email address already exists', 'danger')
            return redirect(url_for('main.register'))
        
        if password != password2:
            flash('The passwords entered do not match!', 'danger')
            return redirect(url_for('main.register'))
        
        user = User(email=email, colour="#{:06x}".format(random.randint(0, 0xFFFFFF)))
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        flash('Registration successful. Please log in.', 'success')
        return redirect(url_for('main.login'))
    return render_template('register.html')

@main.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email']
        password = request.form['password']
        user = User.query.filter_by(email=email).first()
        if not user or not user.check_password(password):
            flash('Invalid credentials', 'danger')
            return redirect(url_for('main.login'))
        login_user(user)

        # Handle session-stored board linking
        if session.get('pending_board_id'):
            return redirect(url_for('main.process_device_link'))
        
        next_page = request.args.get('next')
        return redirect(next_page or url_for('main.home'))
    return render_template('login.html')

@main.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('main.home'))


@main.route('/messages', methods=["GET", "POST"])
@login_required
def messages():
    first_link = UserDeviceLink.query.filter_by(user_id=current_user.id).first()
    if first_link:
        return redirect(url_for("main.board_detail", board_id=first_link.device.board_id))
    return redirect(url_for("main.home"))


@main.route("/api/messages", methods=["POST"])
@login_required
def api_create_message():
    data = request.get_json(silent=True) or {}
    board_id = (data.get("board_id") or "").strip()
    text = (data.get("message") or "").strip()
    insert_before_id = data.get("insert_before_id")
    raw_colour = str(data.get("colour") or "").strip()
    colour = raw_colour if re.fullmatch(r"#[0-9a-fA-F]{6}", raw_colour) else current_user.colour

    if not board_id or not text:
        return jsonify({"error": "Board and message text are required."}), 400

    device, ordered = _get_ordered_messages(board_id)
    if not device:
        return jsonify({"error": "Board not found."}), 404

    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        return jsonify({"error": "Forbidden"}), 403

    msg = Message(user_id=current_user.id, board_id=board_id, message=text)
    db.session.add(msg)
    db.session.flush()  # assign msg.id before updating order

    ordered_ids = [m.id for m in ordered]
    if insert_before_id is not None:
        try:
            target_id = int(insert_before_id)
            idx = ordered_ids.index(target_id)
            ordered_ids.insert(idx, msg.id)
        except (TypeError, ValueError):
            ordered_ids.append(msg.id)
    else:
        ordered_ids.append(msg.id)

    _save_message_meta(device, ordered_ids=ordered_ids, set_colour=(msg.id, colour))
    db.session.commit()
    push_scene_async(board_id)

    return jsonify({
        "ok": True,
        "id": msg.id,
        "messages": _serialize_board_messages(board_id, current_user.id),
    }), 201


@main.route("/api/messages/<int:message_id>", methods=["PUT"])
@login_required
def api_update_message(message_id):
    msg = Message.query.get_or_404(message_id)
    if msg.user_id != current_user.id:
        return jsonify({"error": "You can only edit your own messages."}), 403

    data = request.get_json(silent=True) or {}
    new_text = (data["message"] if "message" in data else (msg.message or "")).strip()
    raw_colour = str(data.get("colour") or "").strip() if "colour" in data else None
    board_id = msg.board_id
    device, ordered = _get_ordered_messages(board_id)

    if not new_text:
        # Empty text deletes the message and shifts remaining messages up
        ordered_ids = [m.id for m in ordered if m.id != message_id]
        db.session.delete(msg)
        if device:
            _save_message_meta(device, ordered_ids=ordered_ids, remove_colour_id=message_id)
        db.session.commit()
        action = "deleted"
    else:
        msg.message = new_text
        if device and raw_colour and re.fullmatch(r"#[0-9a-fA-F]{6}", raw_colour):
            _save_message_meta(device, set_colour=(message_id, raw_colour))
        db.session.commit()
        action = "updated"

    push_scene_async(board_id)

    return jsonify({
        "ok": True,
        "action": action,
        "messages": _serialize_board_messages(board_id, current_user.id),
    }), 200


@main.route("/api/messages/<int:message_id>", methods=["DELETE"])
@login_required
def api_delete_message_api(message_id):
    msg = Message.query.get_or_404(message_id)
    if msg.user_id != current_user.id:
        return jsonify({"error": "You can only delete your own messages."}), 403

    board_id = msg.board_id
    device, ordered = _get_ordered_messages(board_id)
    ordered_ids = [m.id for m in ordered if m.id != message_id]

    db.session.delete(msg)
    if device:
        _save_message_meta(device, ordered_ids=ordered_ids, remove_colour_id=message_id)
    db.session.commit()
    push_scene_async(board_id)

    return jsonify({
        "ok": True,
        "messages": _serialize_board_messages(board_id, current_user.id),
    }), 200


@main.route("/messages/delete/<int:message_id>", methods=["POST"])
@login_required
def delete_message(message_id):
    msg = Message.query.get_or_404(message_id)
    if msg.user_id != current_user.id:
        flash("You cannot delete this message.", "danger")
        return redirect(url_for("main.messages"))

    payload = {"delete":message_id}
    publish.single(
        f"boards/{msg.board_id}/message",
        json.dumps(payload),
        hostname=MQTT_BROKER,
        port=MQTT_PORT,
        auth={
            'username': MQTT_USERNAME,
            'password': MQTT_PWD
        },
        tls={
            'tls_version': ssl.PROTOCOL_TLSv1_2
        }
    )
    db.session.delete(msg)
    db.session.commit()
    flash("Message deleted.", "success")
    return redirect(url_for("main.messages"))


@main.route("/get_messages/<board_id>")
def get_messages(board_id):
    device, ordered = _get_ordered_messages(board_id)
    return jsonify({"messages": [{"text": message.message, "colour": _get_message_colour(device, message)} for message in ordered]})


@main.route('/link-device', methods=['GET', 'POST'])
@login_required
def link_device():
    if request.method == 'POST':
        board_id = (request.form.get('board_id') or '').strip()
        device = Device.query.filter_by(board_id=board_id).first()

        if not device:
            flash('Board not found. Check the Board ID and try again.', 'danger')
            return redirect(url_for('main.home'))

        existing = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
        if existing:
            flash('That board is already linked to your account.', 'info')
            return redirect(url_for('main.board_detail', board_id=device.board_id))

        new_link = UserDeviceLink(user_id=current_user.id, device_id=device.id)
        db.session.add(new_link)
        db.session.commit()
        flash('Board linked successfully!', 'success')
        return redirect(url_for('main.board_detail', board_id=device.board_id))

    return redirect(url_for('main.home'))


@main.route('/addBoard/<board_id>')
def new_device_link(board_id):
    session['pending_board_id'] = board_id
    if current_user.is_authenticated:
        return redirect(url_for('main.process_device_link'))
    else:
        # Redirect to login, after login they will be redirected back to process_device_link
        return redirect(url_for('main.login', next=url_for('main.process_device_link')))


@main.route('/process-device-link')
@login_required
def process_device_link():
    board_id = session.pop('pending_board_id', None)
    if not board_id:
        flash('No pending device to link.', 'warning')
        return redirect(url_for('main.home'))

    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        flash('Device not found.', 'danger')
        return redirect(url_for('main.home'))

    existing_link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if existing_link:
        flash('This device is already linked to your account.', 'info')
    else:
        new_link = UserDeviceLink(user_id=current_user.id, device_id=device.id)
        db.session.add(new_link)
        db.session.commit()
        flash('Device linked successfully!', 'success')

    return redirect(url_for('main.board_detail', board_id=device.board_id))


@main.route('/update_settings', methods=['GET', 'POST'])
@login_required
def update_settings():
    first_link = UserDeviceLink.query.filter_by(user_id=current_user.id).first()
    if first_link:
        return redirect(url_for('main.board_detail', board_id=first_link.device.board_id))
    return redirect(url_for('main.home'))


@main.route('/admin', methods=['GET', 'POST'])
@admin_required
def admin():
    if request.method == 'POST':
        board_id = (request.form.get('board_id') or '').strip()
        name = (request.form.get('name') or '').strip() or None
        size = (request.form.get('size') or '').strip()
        api_key = (request.form.get('api_key') or '').strip() or secrets.token_urlsafe(32)

        if not board_id:
            flash('Board ID is required.', 'danger')
            return redirect(url_for('main.admin'))

        if len(board_id) > 64:
            flash('Board ID must be 64 characters or fewer.', 'danger')
            return redirect(url_for('main.admin'))

        if name and len(name) > 128:
            flash('Board name must be 128 characters or fewer.', 'danger')
            return redirect(url_for('main.admin'))

        if size not in ('large', 'small'):
            flash('Size must be either "large" or "small".', 'danger')
            return redirect(url_for('main.admin'))

        if len(api_key) > 128:
            flash('API key must be 128 characters or fewer.', 'danger')
            return redirect(url_for('main.admin'))

        if Device.query.filter_by(board_id=board_id).first():
            flash(f'A board with ID "{board_id}" already exists.', 'danger')
            return redirect(url_for('main.admin'))

        if Device.query.filter_by(api_key=api_key).first():
            flash('That API key is already in use.', 'danger')
            return redirect(url_for('main.admin'))

        default_settings = (
            {
                "station1": "TYN",
                "platform1": "1",
                "station2": "TYN",
                "platform2": "2",
                "lat": 0.0,
                "lon": 0.0,
                "forecast_hours": [9, 12, 15, 18],
                "pages": get_default_page_ids(size),
            }
            if size == 'large'
            else {"station": "TYN", "pages": get_default_page_ids(size)}
        )

        new_device = Device(
            board_id=board_id,
            api_key=api_key,
            size=size,
            name=name,
            settings=default_settings,
        )
        db.session.add(new_device)
        db.session.commit()
        flash(f'Board "{board_id}" added successfully.', 'success')
        return redirect(url_for('main.admin'))

    devices = Device.query.order_by(Device.id.desc()).all()
    board_rows = []
    for device in devices:
        linked_users = [link.user.email for link in device.user_device_links if link.user]
        board_rows.append({
            "device": device,
            "mode": shared_state.board_mode.get(device.board_id),
            "linked_users": linked_users,
        })

    return render_template('admin.html', board_rows=board_rows)


@main.route('/api/pages/manifest', methods=['GET'])
def api_pages_manifest():
    custom_pages = _get_custom_pages_manifest_dicts(enabled_only=True)
    return jsonify(build_manifest(custom_pages)), 200


@main.route('/api/board/<board_id>/scene', methods=['GET'])
def api_board_scene(board_id):
    from server_renderer import compile_board_scene

    _ensure_default_pages_seeded(seed_missing=False)
    mode = (request.args.get('mode') or shared_state.get_mode(board_id) or 'clock').strip()
    page = PageDefinition.query.filter_by(slug=mode, enabled=True).first()
    if not page:
        return jsonify({"error": f"Unknown mode {mode!r}"}), 404

    device, ordered_msgs = _get_ordered_messages(board_id)
    settings = load_settings(board_id) if device else {
        "station1": "TYN", "platform1": "1", "station2": "TYN", "platform2": "2",
        "lat": 55.017, "lon": -1.425, "forecast_hours": [9, 12, 15, 18],
    }
    page_dict = page.to_manifest_dict()
    overrides = (device.settings or {}).get("page_overrides") if (device and isinstance(device.settings, dict)) else None
    if isinstance(overrides, dict) and isinstance(overrides.get(mode), dict):
        page_dict = {**page_dict, **overrides[mode], "slug": mode, "id": mode}
    msg_dicts = [{"text": m.message or "", "colour": _get_message_colour(device, m)} for m in ordered_msgs]
    dashboard_url = os.getenv("DASHBOARD_URL", request.host_url.rstrip("/"))
    scene, preview_png = compile_board_scene(page_dict, board_id, settings, msg_dicts, dashboard_url)
    shared_state.set_frame(board_id, preview_png, time.time())
    return jsonify(scene), 200


@main.route('/admin/pages', methods=['GET'])
@admin_required
def admin_pages():
    _ensure_default_pages_seeded(seed_missing=False)
    pages = PageDefinition.query.order_by(PageDefinition.id.asc()).all()
    return render_template('admin_pages.html', pages=pages)


@main.route('/admin/pages/restore-defaults', methods=['POST'])
@admin_required
def admin_restore_default_pages():
    added = _ensure_default_pages_seeded(seed_missing=True)
    published, _ = _publish_pages_manifest()
    if added:
        flash(f'Restored {added} missing default page(s) and broadcast manifest.', 'success' if published else 'warning')
    else:
        flash('All default pages are already present.', 'info')
    return redirect(url_for('main.admin_pages'))


RESERVED_VAR_KEYS = {
    "time", "time_hms", "hour", "minute", "second",
    "date", "day_name", "day", "month", "year",
    "board_id", "lat", "lon", "station1", "station2",
    "link_url", "link_line_1", "link_line_2", "link_line_3", "link_line_4",
}


def _validate_and_clean_data_source(raw_ds: str):
    if not raw_ds:
        return None, None
    try:
        parsed = json.loads(raw_ds)
    except Exception as exc:
        return None, f'Invalid Data Source JSON: {exc}'
    if not isinstance(parsed, dict):
        return None, 'Data Source JSON must be an object (or left blank).'

    cleaned = {}
    url = str(parsed.get("url") or "").strip()
    if url:
        url_err = validate_public_http_url(url)
        if url_err:
            return None, url_err
        cleaned["url"] = url
        try:
            cleaned["ttl"] = max(10, int(parsed.get("ttl", 300)))
        except (TypeError, ValueError):
            cleaned["ttl"] = 300
        if isinstance(parsed.get("fields"), dict):
            cleaned["fields"] = {
                str(k).strip(): str(v).strip()
                for k, v in parsed["fields"].items()
                if str(k).strip() and str(v).strip()
            }
        if isinstance(parsed.get("headers"), dict):
            hdrs = {
                str(k).strip(): str(v).strip()
                for k, v in parsed["headers"].items()
                if str(k).strip() and str(v).strip()
            }
            if hdrs:
                cleaned["headers"] = hdrs

    raw_user_vars = parsed.get("user_vars")
    if raw_user_vars is not None:
        if not isinstance(raw_user_vars, list):
            return None, 'Page variables must be a list.'
        seen_keys = set()
        cleaned_vars = []
        for item in raw_user_vars:
            if not isinstance(item, dict):
                continue
            raw_key = str(item.get("key") or "").strip().lower()
            if not raw_key:
                continue
            if not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', raw_key):
                return None, f'Variable name "{raw_key}" must start with a letter and use only lowercase letters, numbers, or underscores.'
            if raw_key in RESERVED_VAR_KEYS:
                return None, f'Variable name "{raw_key}" is reserved by the system — pick a different name.'
            if raw_key in seen_keys:
                return None, f'Duplicate variable name "{raw_key}" — each variable on a page must have a unique name.'
            seen_keys.add(raw_key)
            vtype = str(item.get("type") or "text").strip().lower()
            if vtype not in ("text", "number", "datetime", "date"):
                vtype = "text"
            label = str(item.get("label") or raw_key.replace("_", " ").title()).strip()[:48]
            default_val = str(item.get("default") if item.get("default") is not None else "").strip()[:120]
            cleaned_vars.append({
                "key": raw_key,
                "label": label or raw_key,
                "type": vtype,
                "default": default_val,
            })
        if cleaned_vars:
            cleaned["user_vars"] = cleaned_vars

    return (cleaned if cleaned else None), None


def _parse_page_form(existing: PageDefinition | None = None, for_user_id: int | None = None, admin_mode: bool = False):
    raw_slug = (request.form.get('slug') or '').strip().lower()
    label = (request.form.get('label') or '').strip()
    sizes = [s for s in request.form.getlist('sizes') if s in ('large', 'small')] or ['large']
    enabled = True if not admin_mode else (request.form.get('enabled') == 'on')
    is_default = (request.form.get('is_default') == 'on') if admin_mode else False
    screen_off = (request.form.get('screen_off') == 'on') if admin_mode else False
    admin_only = (request.form.get('admin_only') == 'on') if admin_mode else False

    if not label or len(label) > 64:
        return None, 'Display name is required and must be 64 characters or fewer.'

    if not raw_slug:
        raw_slug = re.sub(r'[^a-z0-9]+', '_', label.lower()).strip('_') or 'page'

    if for_user_id is not None and not admin_mode:
        prefix = f"u{for_user_id}_"
        slug = raw_slug if raw_slug.startswith(prefix) else f"{prefix}{raw_slug}"
        slug = slug[:64]
    else:
        slug = raw_slug

    try:
        refresh_seconds = max(1, min(86400, int(request.form.get('refresh_seconds', 60))))
    except (TypeError, ValueError):
        refresh_seconds = 60

    try:
        brightness = max(0, min(100, int(request.form.get('brightness', 100))))
    except (TypeError, ValueError):
        brightness = 100

    if not slug or not re.fullmatch(r'[a-z0-9_-]{2,64}', slug):
        return None, 'Page ID must be 2–64 characters using lowercase letters, numbers, hyphens, or underscores.'

    conflict = PageDefinition.query.filter_by(slug=slug).first()
    if conflict and (existing is None or conflict.id != existing.id):
        return None, f'A page with ID "{slug}" already exists — choose a slightly different name.'

    try:
        layout = json.loads(request.form.get('layout_json') or '[]')
        if not isinstance(layout, list):
            return None, 'Layout JSON must be a list of drawing elements.'
    except Exception as exc:
        return None, f'Invalid Layout JSON: {exc}'

    raw_ds = (request.form.get('data_source_json') or '').strip()
    data_source, ds_err = _validate_and_clean_data_source(raw_ds)
    if ds_err:
        return None, ds_err

    return {
        "slug": slug,
        "label": label,
        "sizes": sizes,
        "refresh_seconds": refresh_seconds,
        "brightness": brightness,
        "is_default": is_default,
        "screen_off": screen_off,
        "admin_only": admin_only,
        "layout": layout,
        "data_source": data_source,
        "enabled": enabled,
    }, None


def _default_starter_layout():
    return [
        {"type": "rect", "x": 0, "y": 0, "w": 96, "h": 9, "fill": "#1f2937"},
        {"type": "text", "x": 48, "y": 2, "font": "4x6", "colour": "#06ea31", "align": "center", "value": "MY PAGE"},
        {"type": "line", "x1": 0, "y1": 10, "x2": 95, "y2": 10, "colour": "#f67319", "width": 1},
        {"type": "text", "x": 48, "y": 18, "font": "5x8", "colour": "#ffffff", "align": "center", "value": "{{ day_name }} {{ day }} {{ month }}"},
        {"type": "text", "x": 48, "y": 38, "font": "4x6", "colour": "#21e3fd", "align": "center", "value": "{{ time }}"},
    ]


def _enable_page_on_board_if_owned(board_id: str | None, slug: str, user) -> bool:
    if not board_id:
        return False
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        return False
    link = UserDeviceLink.query.filter_by(user_id=user.id, device_id=device.id).first()
    if not link and not is_admin_user(user):
        return False
    cur = dict(load_settings(board_id) or {})
    if device.settings:
        for mk in ("message_order", "message_colours", "page_overrides", "page_vars"):
            if mk in device.settings:
                cur[mk] = device.settings[mk]
    pages_list = list(cur.get("pages") or get_default_page_ids(device.size, _get_visible_pages_for_user(user)))
    if slug not in pages_list:
        pages_list.append(slug)
    cur["pages"] = pages_list
    device.settings = cur
    db.session.commit()
    mqtt_settings = {k: v for k, v in cur.items() if k not in ("message_order", "message_colours", "page_overrides", "page_vars")}
    try:
        _mqtt_publish(f"boards/{board_id}/settings", json.dumps(mqtt_settings))
    except Exception:
        pass
    return True


@main.route('/board/<board_id>/pages/<slug>/customize', methods=['GET', 'POST'])
@login_required
def board_customize_page(board_id, slug):
    device = Device.query.filter_by(board_id=board_id).first_or_404()
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        abort(403)

    _ensure_default_pages_seeded(seed_missing=False)
    base_page = PageDefinition.query.filter_by(slug=slug, enabled=True).first_or_404()
    if not base_page.is_visible_to(current_user.id, is_admin=is_admin_user(current_user)):
        abort(403)

    back_url = url_for('main.board_detail', board_id=board_id)
    reset_url = url_for('main.board_reset_page', board_id=board_id, slug=slug)
    cur_settings = dict(load_settings(board_id) or {})
    if isinstance(device.settings, dict):
        for mk in ("message_order", "message_colours", "page_overrides", "page_vars"):
            if mk in device.settings:
                cur_settings[mk] = device.settings[mk]

    overrides = dict(cur_settings.get("page_overrides") or {})
    existing_ov = overrides.get(slug) if isinstance(overrides.get(slug), dict) else None
    merged_dict = {**base_page.to_manifest_dict(), **(existing_ov or {})}

    class _VirtualPage:
        def __init__(self, d, db_id):
            self.id = db_id
            self.slug = d["slug"]
            self.label = d.get("label", d["slug"])
            self.sizes = d.get("sizes") or ["large"]
            self.refresh_seconds = int(d.get("refresh_seconds", 30))
            self.brightness = int(d.get("brightness", 100))
            self.layout = d.get("layout") or []
            self.clean_data_source = d.get("data_source")
            self.enabled = True
            self.is_default = bool(d.get("default", False))
            self.screen_off = bool(d.get("screen_off", False))
            self.admin_only = bool(d.get("admin_only", False))

    vpage = _VirtualPage(merged_dict, base_page.id)

    if request.method == 'POST':
        label = (request.form.get('label') or base_page.label).strip()[:64] or base_page.label
        try:
            refresh_seconds = max(1, min(86400, int(request.form.get('refresh_seconds', vpage.refresh_seconds))))
        except (TypeError, ValueError):
            refresh_seconds = vpage.refresh_seconds
        try:
            brightness = max(0, min(100, int(request.form.get('brightness', vpage.brightness))))
        except (TypeError, ValueError):
            brightness = vpage.brightness

        try:
            layout = json.loads(request.form.get('layout_json') or '[]')
            if not isinstance(layout, list):
                raise ValueError('Layout JSON must be a list of drawing elements.')
        except Exception as exc:
            flash(f'Invalid Layout JSON: {exc}', 'danger')
            return render_template(
                'admin_page_editor.html',
                page=vpage,
                form_data=request.form,
                default_layout_json=request.form.get('layout_json', json.dumps(vpage.layout, indent=2)),
                admin_mode=False,
                is_override_editor=True,
                is_overridden=existing_ov is not None,
                reset_url=reset_url,
                back_url=back_url,
                return_board_id=board_id,
            )

        raw_ds = (request.form.get('data_source_json') or '').strip()
        data_source, ds_err = _validate_and_clean_data_source(raw_ds)
        if ds_err:
            flash(f'Invalid Data Source: {ds_err}', 'danger')
            return render_template(
                'admin_page_editor.html',
                page=vpage,
                form_data=request.form,
                default_layout_json=request.form.get('layout_json', json.dumps(vpage.layout, indent=2)),
                admin_mode=False,
                is_override_editor=True,
                is_overridden=existing_ov is not None,
                reset_url=reset_url,
                back_url=back_url,
                return_board_id=board_id,
            )

        overrides[slug] = {
            "label": label,
            "refresh_seconds": refresh_seconds,
            "brightness": brightness,
            "layout": layout,
            "data_source": data_source,
        }
        cur_settings["page_overrides"] = overrides
        device.settings = cur_settings
        db.session.commit()

        push_scene_async(board_id, slug)
        flash(f'Customized "{label}" for this board!', 'success')
        return redirect(back_url)

    return render_template(
        'admin_page_editor.html',
        page=vpage,
        form_data={},
        default_layout_json=json.dumps(vpage.layout or [], indent=2),
        admin_mode=False,
        is_override_editor=True,
        is_overridden=existing_ov is not None,
        reset_url=reset_url,
        back_url=back_url,
        return_board_id=board_id,
    )


@main.route('/board/<board_id>/pages/<slug>/reset', methods=['POST'])
@login_required
def board_reset_page(board_id, slug):
    device = Device.query.filter_by(board_id=board_id).first_or_404()
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        abort(403)

    cur_settings = dict(device.settings or {})
    overrides = dict(cur_settings.get("page_overrides") or {})
    if slug in overrides:
        overrides.pop(slug, None)
        cur_settings["page_overrides"] = overrides
        device.settings = cur_settings
        db.session.commit()
        push_scene_async(board_id, slug)
        flash(f'Restored "{slug}" back to default layout!', 'success')
    else:
        flash(f'"{slug}" is already using the default layout.', 'info')
    return redirect(url_for('main.board_detail', board_id=board_id))


@main.route('/pages/new', methods=['GET', 'POST'])
@login_required
def user_new_page():
    board_id = (request.args.get('board_id') or request.form.get('return_board_id') or '').strip() or None
    admin_flag = is_admin_user(current_user)
    back_url = url_for('main.board_detail', board_id=board_id) if board_id else url_for('main.home')
    default_layout = _default_starter_layout()

    if request.method == 'POST':
        parsed, error = _parse_page_form(for_user_id=current_user.id, admin_mode=False)
        if error:
            flash(error, 'danger')
            return render_template(
                'admin_page_editor.html',
                page=None,
                form_data=request.form,
                default_layout_json=request.form.get('layout_json', json.dumps(default_layout, indent=2)),
                admin_mode=False,
                back_url=back_url,
                return_board_id=board_id,
            )

        page = PageDefinition(
            slug=parsed["slug"],
            label=parsed["label"],
            sizes=parsed["sizes"],
            refresh_seconds=parsed["refresh_seconds"],
            layout=parsed["layout"],
            enabled=True,
            version=1,
        )
        page.set_data_source_and_meta(
            parsed["data_source"],
            brightness=parsed["brightness"],
            is_default=False,
            screen_off=False,
            owner_user_id=current_user.id,
            admin_only=False,
        )
        db.session.add(page)
        db.session.commit()

        _publish_pages_manifest()
        if _enable_page_on_board_if_owned(board_id, page.slug, current_user):
            shared_state.set_mode(board_id, page.slug)
            push_scene_async(board_id, page.slug)

        flash(f'Custom page "{page.label}" created!', 'success')
        return redirect(back_url)

    return render_template(
        'admin_page_editor.html',
        page=None,
        form_data={},
        default_layout_json=json.dumps(default_layout, indent=2),
        admin_mode=False,
        back_url=back_url,
        return_board_id=board_id,
    )


@main.route('/pages/<int:page_id>/edit', methods=['GET', 'POST'])
@login_required
def user_edit_page(page_id):
    page = PageDefinition.query.get_or_404(page_id)
    admin_flag = is_admin_user(current_user)
    if not page.can_edit(current_user.id, is_admin=admin_flag):
        abort(403)

    board_id = (request.args.get('board_id') or request.form.get('return_board_id') or '').strip() or None
    back_url = url_for('main.board_detail', board_id=board_id) if board_id else (
        url_for('main.admin_pages') if admin_flag else url_for('main.home')
    )
    use_admin_controls = admin_flag and (page.owner_user_id is None)

    if request.method == 'POST':
        parsed, error = _parse_page_form(
            existing=page,
            for_user_id=page.owner_user_id,
            admin_mode=use_admin_controls,
        )
        if error:
            flash(error, 'danger')
            return render_template(
                'admin_page_editor.html',
                page=page,
                form_data=request.form,
                default_layout_json=request.form.get('layout_json', json.dumps(page.layout, indent=2)),
                admin_mode=use_admin_controls,
                back_url=back_url,
                return_board_id=board_id,
            )

        page.slug = parsed["slug"]
        page.label = parsed["label"]
        page.sizes = parsed["sizes"]
        page.refresh_seconds = parsed["refresh_seconds"]
        page.layout = parsed["layout"]
        page.enabled = parsed["enabled"]
        page.set_data_source_and_meta(
            parsed["data_source"],
            brightness=parsed["brightness"],
            is_default=parsed["is_default"] if use_admin_controls else page.is_default,
            screen_off=parsed["screen_off"] if use_admin_controls else page.screen_off,
            owner_user_id=page.owner_user_id,
            admin_only=parsed["admin_only"] if use_admin_controls else page.admin_only,
        )
        page.version = (page.version or 0) + 1
        db.session.commit()

        _publish_pages_manifest()
        notify_mode_updated(page.slug)
        if board_id:
            push_scene_async(board_id)
        flash(f'Page "{page.label}" updated!', 'success')
        return redirect(back_url)

    return render_template(
        'admin_page_editor.html',
        page=page,
        form_data={},
        default_layout_json=json.dumps(page.layout or [], indent=2),
        admin_mode=use_admin_controls,
        back_url=back_url,
        return_board_id=board_id,
    )


@main.route('/pages/<int:page_id>/delete', methods=['POST'])
@login_required
def user_delete_page(page_id):
    page = PageDefinition.query.get_or_404(page_id)
    admin_flag = is_admin_user(current_user)
    if not page.can_edit(current_user.id, is_admin=admin_flag):
        abort(403)

    board_id = (request.args.get('board_id') or request.form.get('return_board_id') or '').strip() or None
    label = page.label
    db.session.delete(page)
    db.session.commit()
    _publish_pages_manifest()
    flash(f'Page "{label}" deleted.', 'success')
    if board_id:
        return redirect(url_for('main.board_detail', board_id=board_id))
    return redirect(url_for('main.admin_pages') if admin_flag else url_for('main.home'))


@main.route('/admin/pages/new', methods=['GET', 'POST'])
@admin_required
def admin_new_page():
    default_layout = _default_starter_layout()
    back_url = url_for('main.admin_pages')
    if request.method == 'POST':
        parsed, error = _parse_page_form(admin_mode=True)
        if error:
            flash(error, 'danger')
            return render_template(
                'admin_page_editor.html',
                page=None,
                form_data=request.form,
                default_layout_json=request.form.get('layout_json', json.dumps(default_layout, indent=2)),
                admin_mode=True,
                back_url=back_url,
                return_board_id=None,
            )

        page = PageDefinition(
            slug=parsed["slug"],
            label=parsed["label"],
            sizes=parsed["sizes"],
            refresh_seconds=parsed["refresh_seconds"],
            layout=parsed["layout"],
            enabled=parsed["enabled"],
            version=1,
        )
        page.set_data_source_and_meta(
            parsed["data_source"],
            brightness=parsed["brightness"],
            is_default=parsed["is_default"],
            screen_off=parsed["screen_off"],
            owner_user_id=None,
            admin_only=parsed["admin_only"],
        )
        db.session.add(page)
        db.session.commit()

        published, _ = _publish_pages_manifest()
        notify_mode_updated(page.slug)
        if published:
            flash(f'Page "{page.label}" created and broadcast to all boards!', 'success')
        else:
            flash(f'Page "{page.label}" saved, but MQTT broadcast failed (use Re-publish once online).', 'warning')
        return redirect(back_url)

    return render_template(
        'admin_page_editor.html',
        page=None,
        form_data={},
        default_layout_json=json.dumps(default_layout, indent=2),
        admin_mode=True,
        back_url=back_url,
        return_board_id=None,
    )


@main.route('/admin/pages/<int:page_id>/edit', methods=['GET', 'POST'])
@admin_required
def admin_edit_page(page_id):
    page = PageDefinition.query.get_or_404(page_id)
    back_url = url_for('main.admin_pages')
    if request.method == 'POST':
        parsed, error = _parse_page_form(existing=page, admin_mode=True)
        if error:
            flash(error, 'danger')
            return render_template(
                'admin_page_editor.html',
                page=page,
                form_data=request.form,
                default_layout_json=request.form.get('layout_json', json.dumps(page.layout, indent=2)),
                admin_mode=True,
                back_url=back_url,
                return_board_id=None,
            )

        page.slug = parsed["slug"]
        page.label = parsed["label"]
        page.sizes = parsed["sizes"]
        page.refresh_seconds = parsed["refresh_seconds"]
        page.layout = parsed["layout"]
        page.enabled = parsed["enabled"]
        page.set_data_source_and_meta(
            parsed["data_source"],
            brightness=parsed["brightness"],
            is_default=parsed["is_default"],
            screen_off=parsed["screen_off"],
            owner_user_id=page.owner_user_id,
            admin_only=parsed["admin_only"],
        )
        page.version = (page.version or 0) + 1
        db.session.commit()

        published, _ = _publish_pages_manifest()
        notify_mode_updated(page.slug)
        if published:
            flash(f'Page "{page.label}" updated (v{page.version}) and broadcast to all boards!', 'success')
        else:
            flash(f'Page "{page.label}" saved (v{page.version}), but MQTT broadcast failed.', 'warning')
        return redirect(back_url)

    default_slugs = {bp["slug"] for bp in get_default_blueprints_copy()}
    reset_url = url_for('main.admin_reset_page_default', page_id=page.id) if page.slug in default_slugs else None

    return render_template(
        'admin_page_editor.html',
        page=page,
        form_data={},
        default_layout_json=json.dumps(page.layout or [], indent=2),
        admin_mode=True,
        reset_url=reset_url,
        back_url=back_url,
        return_board_id=None,
    )


@main.route('/admin/pages/<int:page_id>/reset-default', methods=['POST'])
@admin_required
def admin_reset_page_default(page_id):
    page = PageDefinition.query.get_or_404(page_id)
    matching = next((bp for bp in get_default_blueprints_copy() if bp["slug"] == page.slug), None)
    if not matching:
        flash('This custom page does not have a built-in default blueprint.', 'warning')
        return redirect(url_for('main.admin_edit_page', page_id=page.id))

    page.label = matching["label"]
    page.sizes = matching["sizes"]
    page.refresh_seconds = matching["refresh_seconds"]
    page.layout = matching["layout"]
    page.enabled = True
    page.set_data_source_and_meta(
        None,
        brightness=matching.get("brightness", 100),
        is_default=matching.get("is_default", True),
        screen_off=matching.get("screen_off", False),
        owner_user_id=None,
        admin_only=False,
    )
    page.version = (page.version or 0) + 1
    db.session.commit()
    _publish_pages_manifest()
    notify_mode_updated(page.slug)
    flash(f'Restored "{page.label}" to its built-in default blueprint!', 'success')
    return redirect(url_for('main.admin_edit_page', page_id=page.id))


@main.route('/admin/pages/<int:page_id>/delete', methods=['POST'])
@admin_required
def admin_delete_page(page_id):
    page = PageDefinition.query.get_or_404(page_id)
    label = page.label
    db.session.delete(page)
    db.session.commit()
    _publish_pages_manifest()
    flash(f'Page "{label}" deleted and manifest updated.', 'success')
    return redirect(url_for('main.admin_pages'))


def _extract_json_path(obj, path: str):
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


@main.route('/pages/test-fetch', methods=['POST'])
@main.route('/admin/pages/test-fetch', methods=['POST'])
@login_required
def test_fetch_data_source():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    fields = data.get("fields") or {}
    raw_headers = data.get("headers") or {}

    err = validate_public_http_url(url)
    if err:
        return jsonify({"error": err}), 400

    clean_headers = {}
    if isinstance(raw_headers, dict):
        for hk, hv in raw_headers.items():
            k_s, v_s = str(hk).strip(), str(hv).strip()
            if k_s and v_s and "\n" not in k_s and "\r" not in k_s and "\n" not in v_s and "\r" not in v_s:
                clean_headers[k_s] = v_s

    try:
        res = requests.get(url, headers=clean_headers or None, timeout=5, allow_redirects=False)
        res.raise_for_status()
        payload = res.json()
    except Exception as exc:
        return jsonify({"error": f"Fetch failed: {exc}"}), 502

    extracted = {}
    if isinstance(fields, dict):
        for var_name, dot_path in fields.items():
            if var_name:
                extracted[str(var_name)] = str(_extract_json_path(payload, str(dot_path)))

    return jsonify({"ok": True, "extracted": extracted}), 200


@main.route('/admin/pages/publish', methods=['POST'])
@admin_required
def admin_publish_pages():
    published, manifest = _publish_pages_manifest()
    if published:
        flash(f'Published manifest ({len(manifest["pages"])} custom page(s)) to all boards.', 'success')
    else:
        flash('Failed to publish manifest over MQTT.', 'danger')
    return redirect(url_for('main.admin_pages'))


@main.route('/admin/boards/<int:device_id>/delete', methods=['POST'])
@admin_required
def admin_delete_board(device_id):
    device = Device.query.get_or_404(device_id)
    UserDeviceLink.query.filter_by(device_id=device.id).delete()
    Message.query.filter_by(board_id=device.board_id).delete()
    db.session.delete(device)
    db.session.commit()
    flash(f'Board "{device.board_id}" deleted.', 'success')
    return redirect(url_for('main.admin'))


@main.route('/api/board/<board_id>/frame', methods=['POST'])
def api_upload_board_frame(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        return jsonify({"error": "Device not found"}), 404

    api_key = request.headers.get("X-API-Key", "")
    if not api_key or not hmac.compare_digest(api_key, device.api_key):
        return jsonify({"error": "Unauthorized"}), 401

    png_bytes = request.get_data(cache=False)
    if not png_bytes or len(png_bytes) > 256 * 1024:
        return jsonify({"error": "Invalid frame payload"}), 400

    # Minimal PNG magic-byte check
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return jsonify({"error": "Frame must be a PNG image"}), 400

    shared_state.set_frame(board_id, png_bytes, time.time())
    return jsonify({"ok": True}), 200


@main.route('/api/board/<board_id>/frame', methods=['GET'])
@login_required
def api_get_board_frame(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        abort(404)
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        abort(403)

    frame_info = shared_state.get_frame(board_id)
    if not frame_info:
        return ("", 204)

    resp = Response(frame_info["png"], mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@main.route('/api/boards/status', methods=['GET'])
@login_required
def api_get_all_boards_status():
    links = db.session.query(UserDeviceLink).filter_by(user_id=current_user.id).all()
    snapshots = {}
    for link in links:
        if link.device:
            _, snap = shared_state.get_snapshot(link.device.board_id)
            snapshots[link.device.board_id] = snap
    return jsonify({"boards": snapshots})


@main.route('/api/board/<board_id>/status', methods=['GET'])
@login_required
def api_get_board_status(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        return jsonify({"error": "Device not found"}), 404
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        return jsonify({"error": "Forbidden"}), 403

    _, snapshot = shared_state.get_snapshot(board_id)
    return jsonify(snapshot)


@main.route('/api/board/<board_id>/stream', methods=['GET'])
@login_required
def api_board_stream(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        abort(404)
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        abort(403)

    # Release the DB connection back to the pool before entering the long-lived stream
    db.session.remove()

    def event_stream():
        version, snapshot = shared_state.get_snapshot(board_id)
        yield f"data: {json.dumps(snapshot)}\n\n"
        while True:
            version, snapshot, changed = shared_state.wait_for_update(board_id, version, timeout=15.0)
            if changed:
                yield f"data: {json.dumps(snapshot)}\n\n"
            else:
                # Heartbeat keeps the connection alive through proxies
                yield ": keepalive\n\n"

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",  # Disable Nginx response buffering for instant SSE push
    }
    return Response(event_stream(), mimetype="text/event-stream", headers=headers)


@main.route('/api/board/<board_id>/command', methods=['POST'])
@login_required
def api_board_command(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        return jsonify({"error": "Device not found"}), 404
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action not in ("next", "prev", "set_mode"):
        return jsonify({"error": "Invalid action"}), 400

    payload = {"action": action}
    target_mode = None
    if action == "set_mode":
        mode = str(data.get("mode", "")).strip()
        if not mode:
            return jsonify({"error": "Missing mode"}), 400
        payload["mode"] = mode
        target_mode = mode
    else:
        catalog = _get_visible_pages_for_user(current_user)
        raw_settings = device.settings or {}
        enabled = sanitize_pages(raw_settings.get("pages"), device.size, catalog)
        cur = shared_state.get_mode(board_id)
        if enabled:
            if cur in enabled:
                idx = enabled.index(cur)
                step = 1 if action == "next" else -1
                target_mode = enabled[(idx + step) % len(enabled)]
            else:
                target_mode = enabled[0]

    mqtt_ok = True
    try:
        _mqtt_publish(f"boards/{board_id}/command", json.dumps(payload))
    except Exception as exc:
        print(f"Failed to send board command over MQTT: {exc}")
        mqtt_ok = False

    if target_mode:
        shared_state.set_mode(board_id, target_mode)
        push_scene_async(board_id, target_mode)

    if not mqtt_ok and not target_mode:
        return jsonify({"error": "Failed to publish command over MQTT"}), 502
    return jsonify({"ok": True, "sent": payload, "mode": target_mode, "mqtt_ok": mqtt_ok}), 200


@main.route("/api/register-device", methods=["POST"])
def api_register_device():
    data = request.get_json()

    board_id = data.get("board_id")
    api_key = data.get("api_key")

    if not board_id or not api_key:
        return jsonify({"error": "Missing board_id or api_key"}), 400

    existing = Device.query.filter_by(board_id=board_id).first()
    if existing:
        return jsonify({"message": "Device already registered"}), 200

    new_device = Device(board_id=board_id, api_key=api_key)
    db.session.add(new_device)
    db.session.commit()

    return jsonify({"message": "Device registered"}), 200
