import json
import os
import ssl
import threading
import time
import paho.mqtt.client as mqtt


class SharedState:
    """Thread-safe in-memory store for board status/frames with SSE change notifications."""

    def __init__(self):
        self._cond = threading.Condition()
        self.board_mode: dict[str, str] = {}
        self.board_frames: dict[str, dict] = {}  # board_id -> {"png": bytes, "ts": float}
        self.last_seen: dict[str, float] = {}
        self._versions: dict[str, int] = {}

    def _bump(self, board_id: str) -> int:
        v = self._versions.get(board_id, 0) + 1
        self._versions[board_id] = v
        self._cond.notify_all()
        return v

    def set_mode(self, board_id: str, mode: str) -> None:
        with self._cond:
            self.board_mode[board_id] = mode
            self.last_seen[board_id] = time.time()
            self._bump(board_id)

    def get_mode(self, board_id: str):
        with self._cond:
            return self.board_mode.get(board_id)

    def get_all_modes(self) -> dict[str, str]:
        with self._cond:
            return dict(self.board_mode)

    def set_frame(self, board_id: str, png_bytes: bytes, timestamp: float | None = None) -> None:
        ts = timestamp if timestamp is not None else time.time()
        with self._cond:
            self.board_frames[board_id] = {"png": png_bytes, "ts": ts}
            self._bump(board_id)

    def get_frame(self, board_id: str):
        with self._cond:
            return self.board_frames.get(board_id)

    def get_snapshot(self, board_id: str) -> tuple[int, dict]:
        with self._cond:
            version = self._versions.get(board_id, 0)
            frame_info = self.board_frames.get(board_id)
            ts = frame_info["ts"] if frame_info else None
            seen_ts = max(ts or 0.0, self.last_seen.get(board_id, 0.0))
            return version, {
                "board_id": board_id,
                "mode": self.board_mode.get(board_id),
                "has_frame": frame_info is not None,
                "frame_ts": ts,
                "online": bool(seen_ts and (time.time() - seen_ts) < 90),
            }

    def wait_for_update(self, board_id: str, last_version: int, timeout: float = 15.0) -> tuple[int, dict, bool]:
        """Block until board_id's version advances past last_version or timeout expires."""
        with self._cond:
            changed = self._cond.wait_for(
                lambda: self._versions.get(board_id, 0) != last_version,
                timeout=timeout,
            )
            version = self._versions.get(board_id, 0)
            frame_info = self.board_frames.get(board_id)
            ts = frame_info["ts"] if frame_info else None
            seen_ts = max(ts or 0.0, self.last_seen.get(board_id, 0.0))
            snapshot = {
                "board_id": board_id,
                "mode": self.board_mode.get(board_id),
                "has_frame": frame_info is not None,
                "frame_ts": ts,
                "online": bool(seen_ts and (time.time() - seen_ts) < 90),
            }
            return version, snapshot, changed


shared_state = SharedState()

_mqtt_client = None
_mqtt_connected = threading.Event()
_mode_callbacks = []


def register_mode_change_callback(fn) -> None:
    _mode_callbacks.append(fn)

MQTT_BROKER = os.getenv("MQTT_BROKER")
MQTT_PORT = int(os.getenv("MQTT_PORT", 8883))
MQTT_USERNAME = os.getenv("MQTT_USERNAME")
MQTT_PWD = os.getenv("MQTT_PWD")


def on_connect(client, userdata, flags, rc):
    print("Website MQTT client connected with result code", rc)
    if rc == 0:
        _mqtt_connected.set()
        client.subscribe("board/+/status")
        client.subscribe("board/+/frame")
    else:
        _mqtt_connected.clear()


def on_disconnect(client, userdata, rc):
    _mqtt_connected.clear()
    if rc != 0:
        print(f"Website MQTT disconnected unexpectedly (rc={rc}); reconnecting...")


def on_message(client, userdata, msg):
    parts = msg.topic.split("/")
    if len(parts) != 3 or parts[0] != "board":
        return

    board_id = parts[1]
    kind = parts[2]

    if kind == "status":
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
            mode = payload.get("mode")
            if mode is not None:
                mode_str = str(mode)
                shared_state.set_mode(board_id, mode_str)
                for cb in _mode_callbacks:
                    try:
                        cb(board_id, mode_str)
                    except Exception as cb_exc:
                        print(f"Mode callback error: {cb_exc}")
        except Exception as exc:
            print(f"Failed to parse MQTT status on {msg.topic}: {exc}")

    elif kind == "frame":
        raw = msg.payload
        if raw and len(raw) <= 256 * 1024 and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            shared_state.set_frame(board_id, raw, time.time())


def publish_message(topic: str, payload, qos: int = 0, retain: bool = False) -> bool:
    """Publish using the already-open persistent MQTT connection (no new TLS handshake)."""
    if _mqtt_client is None or not _mqtt_connected.is_set():
        return False
    try:
        info = _mqtt_client.publish(topic, payload, qos=qos, retain=retain)
        return info.rc == mqtt.MQTT_ERR_SUCCESS
    except Exception as exc:
        print(f"MQTT publish failed on {topic}: {exc}")
        return False


def start_website_mqtt_listener():
    global _mqtt_client
    client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION1)
    client.username_pw_set(MQTT_USERNAME, MQTT_PWD)
    client.tls_set(tls_version=ssl.PROTOCOL_TLSv1_2)
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    _mqtt_client = client
    try:
        client.connect_async(MQTT_BROKER, MQTT_PORT, 60)
        client.loop_start()  # Non-blocking
    except Exception as exc:
        print(f"Website MQTT startup error: {exc}")
