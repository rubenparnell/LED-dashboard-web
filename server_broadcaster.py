"""
Central VPS scene broadcaster.

- Listens for board mode changes (`board/<id>/status`) and pushes the newly
  selected page's compiled scene to `boards/<id>/scene` immediately.
- Periodically refreshes active boards on their current page using centrally
  cached upstream data (1 upstream request shared across all boards).
- Allows routes to trigger immediate pushes when settings, messages, or page
  blueprints are edited on the website.
"""

import json
import os
import threading
import time

from default_pages import DEFAULT_PAGE_BLUEPRINTS
from incoming_mqtt_handler import publish_message, register_mode_change_callback, shared_state
from models import Device, Message, PageDefinition
from server_renderer import compile_board_scene

_app = None
_started = False
_start_lock = threading.Lock()
_last_pushed: dict[str, tuple[str, float]] = {}  # board_id -> (mode, timestamp)
_push_lock = threading.Lock()


def _load_board_context(board_id: str):
    device = Device.query.filter_by(board_id=board_id).first()
    settings = (device.settings if device and device.settings else None) or {
        "station1": "TYN",
        "platform1": "1",
        "station2": "TYN",
        "platform2": "2",
        "lat": 55.017,
        "lon": -1.425,
        "forecast_hours": [9, 12, 15, 18],
    }

    raw_messages = Message.query.filter_by(board_id=board_id).order_by(Message.id.asc()).all()
    order = settings.get("message_order") or []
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

    colours_map = settings.get("message_colours") if isinstance(settings.get("message_colours"), dict) else {}
    msg_dicts = [
        {"text": m.message or "", "colour": colours_map.get(str(m.id)) or m.user.colour}
        for m in ordered
    ]
    return settings, msg_dicts


def _find_page_dict(mode: str) -> dict | None:
    page = PageDefinition.query.filter_by(slug=mode, enabled=True).first()
    if page:
        return page.to_manifest_dict()
    for bp in DEFAULT_PAGE_BLUEPRINTS:
        if bp["slug"] == mode:
            return dict(bp)
    return None


def push_scene_for_board(board_id: str, mode: str | None = None) -> bool:
    """Compile and publish the current page scene for a single board."""
    if _app is None:
        return False

    target_mode = mode or shared_state.get_mode(board_id)
    if not target_mode:
        return False

    dashboard_url = os.getenv("DASHBOARD_URL", "https://dash.rubenp.com")

    try:
        with _app.app_context():
            page_dict = _find_page_dict(target_mode)
            if not page_dict:
                return False
            settings, msg_dicts = _load_board_context(board_id)
            overrides = settings.get("page_overrides") if isinstance(settings, dict) else None
            if isinstance(overrides, dict) and isinstance(overrides.get(target_mode), dict):
                page_dict = {**page_dict, **overrides[target_mode], "slug": target_mode, "id": target_mode}
            scene, preview_png = compile_board_scene(
                page_dict=page_dict,
                board_id=board_id,
                settings=settings,
                ordered_messages=msg_dicts,
                dashboard_url=dashboard_url,
            )

        # Update web Live Preview immediately on the VPS (zero round-trip wait!)
        shared_state.set_frame(board_id, preview_png, time.time())

        published = publish_message(f"boards/{board_id}/scene", json.dumps(scene))
        with _push_lock:
            _last_pushed[board_id] = (target_mode, time.time())
        return published
    except Exception as exc:
        print(f"[Broadcaster] Failed to compile/push scene for {board_id} ({target_mode}): {exc}")
        return False


def push_scene_async(board_id: str, mode: str | None = None) -> None:
    threading.Thread(
        target=push_scene_for_board,
        args=(board_id, mode),
        daemon=True,
    ).start()


def notify_mode_updated(mode_slug: str) -> None:
    """Re-push scenes immediately to all active boards currently viewing mode_slug."""
    active = shared_state.get_all_modes()
    for board_id, current_mode in active.items():
        if current_mode == mode_slug:
            push_scene_async(board_id, current_mode)


def _scheduler_loop() -> None:
    while True:
        time.sleep(5)
        if _app is None:
            continue
        try:
            active = shared_state.get_all_modes()
            if not active:
                continue

            now = time.time()
            with _app.app_context():
                page_refresh_by_slug = {
                    p.slug: (0 if p.screen_off else max(5, int(p.refresh_seconds or 30)))
                    for p in PageDefinition.query.filter_by(enabled=True).all()
                }

            for board_id, mode in active.items():
                # Local primitive clock ticks on the Pi itself; only push periodic updates for server pages
                if mode in ("clock", "off", "link"):
                    continue
                interval = page_refresh_by_slug.get(mode, 30)
                if interval <= 0:
                    continue
                with _push_lock:
                    prev_mode, prev_ts = _last_pushed.get(board_id, (None, 0.0))
                if prev_mode != mode or (now - prev_ts) >= interval:
                    push_scene_for_board(board_id, mode)
        except Exception as exc:
            print(f"[Broadcaster] Scheduler error: {exc}")


def init_broadcaster(app) -> None:
    global _app, _started
    _app = app
    with _start_lock:
        if _started:
            return
        _started = True
        register_mode_change_callback(lambda board_id, mode: push_scene_async(board_id, mode))
        threading.Thread(target=_scheduler_loop, daemon=True).start()
