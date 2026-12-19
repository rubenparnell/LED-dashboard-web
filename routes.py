from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, session, abort, Response
from flask_login import login_user, login_required, logout_user, current_user
from functools import wraps
import hmac
import requests
import json
import os
import secrets
import time
import paho.mqtt.publish as publish
import ssl
import random
from models import User, Device, UserDeviceLink, Message
from models import db
from incoming_mqtt_handler import start_website_mqtt_listener, shared_state, publish_message
from pages import build_ordered_page_list, get_default_page_ids, sanitize_pages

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


def _save_message_order(device: Device, ordered_ids: list[int]) -> None:
    if not device:
        return
    new_settings = dict(device.settings or {})
    new_settings["message_order"] = ordered_ids
    device.settings = new_settings


def _serialize_board_messages(board_id: str, viewer_user_id: int | None = None) -> list[dict]:
    _, ordered = _get_ordered_messages(board_id)
    return [
        {
            "id": m.id,
            "text": m.message or "",
            "colour": m.user.colour,
            "user_email": m.user.email,
            "is_current_user": (viewer_user_id is not None and m.user_id == viewer_user_id),
        }
        for m in ordered
    ]


def convertStationCode(code):
    return stations.get(code, "Unknown")


def _mqtt_publish(topic: str, payload: str) -> None:
    """Publish via the persistent MQTT client, falling back to publish.single if disconnected."""
    if publish_message(topic, payload):
        return
    publish.single(
        topic,
        payload,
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
        links = db.session.query(UserDeviceLink).filter_by(user_id=current_user.id).all()
        user_devices = []
        for link in links:
            device = link.device
            frame_info = shared_state.get_frame(device.board_id)
            settings = device.settings or {}
            enabled_pages = settings.get("pages") or get_default_page_ids(device.size)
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
    if request.method == "POST":
        form_name = request.form.get("form_name")

        if form_name == "colour_form":
            userColour = request.form.get("userColour")
            current_user.colour = userColour
            db.session.commit()

            # get user board links
            userBoards = UserDeviceLink.query.filter_by(user_id=current_user.id).all()
            for board in userBoards:
                try:
                    _mqtt_publish(f"boards/{board.device.board_id}/message", "colour updated")
                except Exception as exc:
                    print(f"MQTT colour update notify failed: {exc}")

            flash("Colour Updated.", "success")

        elif form_name == "message_form":
            board_id = request.form.get("board_id")
            message = (request.form.get("message") or "").strip()
            if message:
                msg = Message(user_id=current_user.id, board_id=board_id, message=message)
                db.session.add(msg)
                db.session.commit()

                try:
                    _mqtt_publish(f"boards/{board_id}/message", json.dumps({"message": message}))
                except Exception as exc:
                    print(f"MQTT new message notify failed: {exc}")

                flash("Message added.", "success")

        return redirect(url_for("main.messages"))

    # Get all device links for current user
    links = UserDeviceLink.query.filter_by(user_id=current_user.id).all()
    devices = [link.device for link in links]

    # Get messages for each linked device in exact board display order
    messages_json_by_board = {}
    for device in devices:
        messages_json_by_board[device.board_id] = _serialize_board_messages(device.board_id, current_user.id)

    return render_template(
        "messages.html",
        messages_json_by_board=messages_json_by_board,
        devices=devices,
    )


@main.route("/api/messages", methods=["POST"])
@login_required
def api_create_message():
    data = request.get_json(silent=True) or {}
    board_id = (data.get("board_id") or "").strip()
    text = (data.get("message") or "").strip()
    insert_before_id = data.get("insert_before_id")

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

    _save_message_order(device, ordered_ids)
    db.session.commit()

    try:
        _mqtt_publish(f"boards/{board_id}/message", json.dumps({"message": text}))
    except Exception as exc:
        print(f"MQTT create message notify failed: {exc}")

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
    new_text = (data.get("message") or "").strip()
    board_id = msg.board_id
    device, ordered = _get_ordered_messages(board_id)

    if not new_text:
        # Empty text deletes the message and shifts remaining messages up
        ordered_ids = [m.id for m in ordered if m.id != message_id]
        db.session.delete(msg)
        if device:
            _save_message_order(device, ordered_ids)
        db.session.commit()
        action = "deleted"
        payload = {"delete": message_id}
    else:
        msg.message = new_text
        db.session.commit()
        action = "updated"
        payload = {"update": message_id, "message": new_text}

    try:
        _mqtt_publish(f"boards/{board_id}/message", json.dumps(payload))
    except Exception as exc:
        print(f"MQTT {action} message notify failed: {exc}")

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
        _save_message_order(device, ordered_ids)
    db.session.commit()

    try:
        _mqtt_publish(f"boards/{board_id}/message", json.dumps({"delete": message_id}))
    except Exception as exc:
        print(f"MQTT delete message notify failed: {exc}")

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
    _, ordered = _get_ordered_messages(board_id)
    return jsonify({"messages": [{"text": message.message, "colour": message.user.colour} for message in ordered]})


@main.route('/link-device', methods=['GET', 'POST'])
@login_required
def link_device():
    if request.method == 'POST':
        board_id = request.form.get('board_id')

        device = Device.query.filter_by(board_id=board_id).first()

        if not device:
            flash('Device not found.', 'danger')
        else:
            currentDevices = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).all()

            if len(currentDevices) > 0:
                flash('You have already linked that board to your account!', 'danger')
                return redirect(url_for('main.link_device'))
            
            new_link = UserDeviceLink(user_id=current_user.id, device_id=device.id)
            db.session.add(new_link)
            db.session.commit()
            flash('Device linked successfully.', 'success')
            return redirect(url_for('main.link_device'))

    return render_template('link_device.html')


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
        return redirect(url_for('main.link_device'))

    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        flash('Device not found.', 'danger')
        return redirect(url_for('main.link_device'))

    existing_link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if existing_link:
        flash('This device is already linked to your account.', 'info')
    else:
        new_link = UserDeviceLink(user_id=current_user.id, device_id=device.id)
        db.session.add(new_link)
        db.session.commit()
        flash('Device linked successfully!', 'success')

    return redirect(url_for('main.home'))


@main.route('/update_settings', methods=['GET', 'POST'])
def update_settings():
    if request.method == 'POST':
        board_id = request.form.get('board_id')
        device = db.session.query(Device).filter_by(board_id=board_id).first()
        size = request.form.get('size')
        board_name = request.form.get('board_name')
        device.name = board_name
        db.session.commit()

        selected_pages = sanitize_pages(request.form.getlist('pages'), size)

        if size == "large":
            station1 = request.form['station1']
            platform1 = request.form['platform1']
            station2 = request.form['station2']
            platform2 = request.form['platform2']
            try:
                lat = round(float(request.form.get('lat', 0)), 6)
            except (TypeError, ValueError):
                lat = 0.0
            try:
                lon = round(float(request.form.get('lon', 0)), 6)
            except (TypeError, ValueError):
                lon = 0.0

            raw_hours = request.form.getlist('forecast_hours')
            if len(raw_hours) == 1 and ',' in raw_hours[0]:
                raw_hours = raw_hours[0].split(',')
            parsed_hours = []
            for h in raw_hours:
                s = str(h).strip()
                if s.isdigit():
                    hour_val = int(s)
                    if 0 <= hour_val <= 23 and hour_val not in parsed_hours:
                        parsed_hours.append(hour_val)
            forecast_hours = sorted(parsed_hours) if parsed_hours else [9, 12, 15, 18]

            settings = {
                "station1": station1,
                "platform1": platform1,
                "station2": station2,
                "platform2": platform2,
                "lat": lat,
                "lon": lon,
                "forecast_hours": forecast_hours,
                "pages": selected_pages,
                "board_name": device.name
            }

        elif size == "small":
            station = request.form['station']

            settings = {
                "station": station,
                "pages": selected_pages,
                "board_name": device.name
            }

        device.settings = settings
        db.session.commit()

        topic = f"boards/{board_id}/settings"
        payload = json.dumps(settings)

        try:
            publish.single(
                topic,
                payload,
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

            flash('Settings sent successfully!', 'success')
        except Exception as e:
            flash('Settings saved, but failed to send to board over MQTT.', 'warning')

        return redirect('/update_settings')
    
    # Get Request:
    boardSettings = {}
    boards = {}

    devices = db.session.query(UserDeviceLink).filter_by(user_id=current_user.id).all()

    for device in devices:
        board_id = device.device.board_id
        settings = load_settings(board_id)

        ordered_pages = build_ordered_page_list(settings.get("pages"), device.device.size)

        if device.device.size == "large":
            # Convert station codes to names for pre-filled form values
            station1_name = convertStationCode(settings["station1"])
            station2_name = convertStationCode(settings["station2"])

            # Normalize forecast hours to 4 integer slots for the dropdown selectors
            raw_hours = settings.get("forecast_hours", [9, 12, 15, 18])
            if isinstance(raw_hours, str):
                raw_hours = raw_hours.split(",")
            forecast_hours_list = []
            for h in raw_hours:
                s = str(h).strip()
                if s.isdigit():
                    val = int(s)
                    if 0 <= val <= 23:
                        forecast_hours_list.append(val)
            default_slots = [9, 12, 15, 18]
            while len(forecast_hours_list) < 4:
                fallback = default_slots[len(forecast_hours_list)]
                forecast_hours_list.append(fallback)
            forecast_hours_list = forecast_hours_list[:4]

            try:
                lat_val = float(settings.get("lat", 0.0))
            except (TypeError, ValueError):
                lat_val = 0.0
            try:
                lon_val = float(settings.get("lon", 0.0))
            except (TypeError, ValueError):
                lon_val = 0.0

            boardSettings[board_id] = {
                "station1": station1_name,
                "station1_code": settings["station1"],
                "platform1": settings["platform1"],
                "station2": station2_name,
                "station2_code": settings["station2"],
                "platform2": settings["platform2"],
                "lat": lat_val,
                "lon": lon_val,
                "forecast_hours": forecast_hours_list,
                "pages": ordered_pages,
                "board_name": device.device.name
            }

        elif device.device.size == "small":
            # Convert station codes to names for pre-filled form values
            station_name = convertStationCode(settings["station"])

            boardSettings[board_id] = {
                "station": station_name,
                "station_code": settings["station"],
                "pages": ordered_pages,
                "board_name": device.device.name
            }

        boards[board_id] = device.device

    return render_template(
        'update_settings.html',
        stations=stations,
        boardSettings=boardSettings,
        boards=boards,
        )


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


@main.route('/api/board/<board_id>/status', methods=['GET'])
@login_required
def api_get_board_status(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        return jsonify({"error": "Device not found"}), 404
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        return jsonify({"error": "Forbidden"}), 403

    frame_info = shared_state.get_frame(board_id)
    return jsonify({
        "board_id": board_id,
        "mode": shared_state.board_mode.get(board_id),
        "has_frame": frame_info is not None,
        "frame_ts": frame_info["ts"] if frame_info else None,
        "online": bool(frame_info and (time.time() - frame_info["ts"]) < 60),
    })


@main.route('/api/board/<board_id>/stream', methods=['GET'])
@login_required
def api_board_stream(board_id):
    device = Device.query.filter_by(board_id=board_id).first()
    if not device:
        abort(404)
    link = UserDeviceLink.query.filter_by(user_id=current_user.id, device_id=device.id).first()
    if not link and not is_admin_user(current_user):
        abort(403)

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
    if action == "set_mode":
        mode = str(data.get("mode", "")).strip()
        if not mode:
            return jsonify({"error": "Missing mode"}), 400
        payload["mode"] = mode

    try:
        _mqtt_publish(f"boards/{board_id}/command", json.dumps(payload))
        return jsonify({"ok": True, "sent": payload}), 200
    except Exception as exc:
        print(f"Failed to send board command: {exc}")
        return jsonify({"error": "Failed to publish command over MQTT"}), 502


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
