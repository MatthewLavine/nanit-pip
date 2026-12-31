"""Live Breathing Motion Monitoring ("STING") over Nanit's camera WebSocket.

Read-only convenience client: connects passively to Nanit's camera WebSocket,
queries ``GET_STING_STATUS`` once on connect, and listens for ``PUT_STING_STATUS``
pushes (~every 4-5s while a Breathing Wear session is active). Never sends
stream-control or start/stop commands.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import quote

from PySide6.QtCore import QByteArray, QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QColor
from PySide6.QtNetwork import QAbstractSocket, QNetworkRequest
from PySide6.QtWebSockets import QWebSocket

from .sleep import NANIT_USER_AGENT

NANIT_WS_BASE = "wss://api.nanit.com"

# Protocol constants from Nanit's camera WebSocket protobuf schema.
MSG_TYPE_KEEPALIVE = 0
MSG_TYPE_REQUEST = 1
MSG_TYPE_RESPONSE = 2

REQ_TYPE_PUT_STING_STATUS = 32
REQ_TYPE_GET_STING_STATUS = 36

REQ_FIELD_STING_STATUS = 23
RESP_FIELD_STING_STATUS = 21

BREATHS_PER_MINUTE_MAX = 150
BREATHING_STALE_SEC = 25.0
KEEPALIVE_INTERVAL_MS = 25_000
HANDSHAKE_TIMEOUT_MS = 15_000
LIVENESS_TIMEOUT_SEC = 60.0
AUTH_REFRESH_COOLDOWN_SEC = 20.0
STALE_CHECK_INTERVAL_MS = 5_000
MAX_RECONNECT_BACKOFF_SEC = 60

_STING_STATE_MAP: dict[int, str] = {
    0: "off",
    1: "initing",
    2: "running",
    3: "paused",
    4: "resuming",
    5: "init_failed",
    6: "completed",
    7: "aborted",
    8: "stale",
    9: "completed_after_init_failed",
    10: "completed_after_baby_not_in_bed",
}

_STING_BREATHING_MAP: dict[int, str] = {
    0: "lack_texture",
    1: "normal",
    2: "wiggling",
    3: "no_pattern",
    4: "no_breathing",
    5: "low_bpm",
    6: "high_bpm",
    7: "init",
    8: "pattern_found",
    9: "baby_not_in_bed",
}

_STING_MODE_MAP: dict[int, str] = {
    0: "green",
    1: "yellow",
    2: "red",
}

_DOT_GREEN = QColor(34, 197, 94)
_DOT_AMBER = QColor(245, 158, 11)
_DOT_RED = QColor(239, 68, 68)
_DOT_NEUTRAL = QColor(148, 163, 184)


@dataclass(frozen=True)
class BreathingStatus:
    """Decoded Nanit Breathing Wear (STING) reading."""

    session_state: str | None = None
    breathing: str | None = None
    breaths_per_minute: int | None = None
    alert_level: str | None = None
    received_mono: float | None = None
    received_wall: float = 0.0

    def is_fresh(
        self,
        now_mono: float | None = None,
        now_wall: float | None = None,
        stale_sec: float = BREATHING_STALE_SEC,
    ) -> bool:
        """Return True if this reading was received within ``stale_sec``."""
        if self.received_mono is None:
            return False
        mono = time.monotonic() if now_mono is None else now_mono
        mono_age = mono - self.received_mono
        if mono_age < 0.0 or mono_age >= stale_sec:
            return False
        if self.received_wall > 0.0:
            wall = time.time() if now_wall is None else now_wall
            if abs(wall - self.received_wall) >= stale_sec:
                return False
        return True

    def is_active(
        self,
        now_mono: float | None = None,
        now_wall: float | None = None,
        stale_sec: float = BREATHING_STALE_SEC,
    ) -> bool:
        """Return True while a Breathing Wear session is actively running and fresh."""
        return self.session_state == "running" and self.is_fresh(
            now_mono=now_mono,
            now_wall=now_wall,
            stale_sec=stale_sec,
        )

    def is_alert(self) -> bool:
        return self.alert_level == "red" or self.breathing == "no_breathing"

    def format_badge(
        self,
        now_mono: float | None = None,
        now_wall: float | None = None,
        stale_sec: float = BREATHING_STALE_SEC,
        *,
        ignore_staleness: bool = False,
    ) -> str:
        """Format compact badge text (e.g. '32 bpm'), or '' when inactive."""
        if self.session_state != "running":
            return ""
        if not ignore_staleness and not self.is_fresh(
            now_mono=now_mono,
            now_wall=now_wall,
            stale_sec=stale_sec,
        ):
            return ""
        if self.breathing == "no_breathing":
            return "No motion"
        if self.breathing == "baby_not_in_bed":
            return ""
        if self.breaths_per_minute is not None:
            return f"{self.breaths_per_minute} bpm"
        if self.breathing == "wiggling":
            return "Wiggling"
        if self.breathing in ("no_pattern", "lack_texture"):
            return "Searching"
        if self.breathing in ("init", "pattern_found"):
            return "Monitoring"
        if self.alert_level == "red":
            return "Alert"
        return ""

    def dot_color(self) -> QColor:
        if self.is_alert():
            return _DOT_RED
        if self.alert_level == "yellow":
            return _DOT_AMBER
        if self.alert_level == "green" or self.breaths_per_minute is not None:
            return _DOT_GREEN
        return _DOT_NEUTRAL


# ------------------------------------------------------------------ minimal protobuf wire codec
def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _encode_tag(field_number: int, wire_type: int) -> bytes:
    return _encode_varint((field_number << 3) | wire_type)


def _encode_varint_field(field_number: int, value: int) -> bytes:
    return _encode_tag(field_number, 0) + _encode_varint(value)


def _encode_bytes_field(field_number: int, payload: bytes) -> bytes:
    return _encode_tag(field_number, 2) + _encode_varint(len(payload)) + payload


def encode_keepalive() -> bytes:
    """Serialize ``Message(type=KEEPALIVE)``."""
    return _encode_varint_field(1, MSG_TYPE_KEEPALIVE)


def encode_get_sting_status(request_id: int) -> bytes:
    """Serialize ``Message(type=REQUEST, request=Request(id=..., type=GET_STING_STATUS))``."""
    req = _encode_varint_field(1, request_id) + _encode_varint_field(2, REQ_TYPE_GET_STING_STATUS)
    return _encode_varint_field(1, MSG_TYPE_REQUEST) + _encode_bytes_field(2, req)


def _decode_varint(data: bytes, pos: int) -> tuple[int, int] | None:
    result = 0
    shift = 0
    end = len(data)
    while pos < end and shift < 70:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return (result, pos)
        shift += 7
    return None


def _iter_fields(data: bytes) -> list[tuple[int, int, int | bytes]] | None:
    """Decode top-level protobuf wire fields, returning None on malformed input."""
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    end = len(data)
    while pos < end:
        tag_res = _decode_varint(data, pos)
        if tag_res is None:
            return None
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            return None

        if wire_type == 0:
            val_res = _decode_varint(data, pos)
            if val_res is None:
                return None
            val, pos = val_res
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > end:
                return None
            fields.append((field_num, wire_type, data[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            len_res = _decode_varint(data, pos)
            if len_res is None:
                return None
            length, pos = len_res
            if length < 0 or pos + length > end:
                return None
            fields.append((field_num, wire_type, data[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                return None
            fields.append((field_num, wire_type, data[pos : pos + 4]))
            pos += 4
        else:
            return None
    return fields


def _to_int32(raw_varint: int) -> int:
    val = raw_varint & 0xFFFFFFFF
    return val - 0x100000000 if val >= 0x80000000 else val


def decode_sting_status(
    data: bytes,
    *,
    received_mono: float | None = None,
    received_wall: float | None = None,
) -> BreathingStatus | None:
    """Decode a protobuf ``StingStatus`` message into a ``BreathingStatus``."""
    fields = _iter_fields(data)
    if fields is None:
        return None

    session_state: str | None = None
    breathing: str | None = None
    bpm: int | None = None
    alert_level: str | None = None

    for field_num, wire_type, value in fields:
        if wire_type != 0 or not isinstance(value, int):
            continue
        if field_num == 1:
            session_state = _STING_STATE_MAP.get(_to_int32(value))
        elif field_num == 2:
            breathing = _STING_BREATHING_MAP.get(_to_int32(value))
        elif field_num == 10:
            parsed_bpm = _to_int32(value)
            bpm = parsed_bpm if 0 < parsed_bpm <= BREATHS_PER_MINUTE_MAX else None
        elif field_num == 11:
            alert_level = _STING_MODE_MAP.get(_to_int32(value))

    mono = time.monotonic() if received_mono is None else received_mono
    wall = time.time() if received_wall is None else received_wall
    return BreathingStatus(
        session_state=session_state,
        breathing=breathing,
        breaths_per_minute=bpm,
        alert_level=alert_level,
        received_mono=mono,
        received_wall=wall,
    )


def parse_ws_message(
    data: bytes,
    *,
    received_mono: float | None = None,
    received_wall: float | None = None,
) -> BreathingStatus | None:
    """Extract a ``BreathingStatus`` from a Nanit WebSocket ``Message`` frame, if present."""
    if not data:
        return None
    top_fields = _iter_fields(data)
    if top_fields is None:
        return None

    msg_type: int | None = None
    request_bytes: bytes | None = None
    response_bytes: bytes | None = None

    for field_num, wire_type, value in top_fields:
        if field_num == 1 and wire_type == 0 and isinstance(value, int):
            msg_type = _to_int32(value)
        elif field_num == 2 and wire_type == 2 and isinstance(value, bytes):
            request_bytes = value
        elif field_num == 3 and wire_type == 2 and isinstance(value, bytes):
            response_bytes = value

    if msg_type == MSG_TYPE_REQUEST and request_bytes is not None:
        req_fields = _iter_fields(request_bytes)
        if req_fields is None:
            return None
        req_type: int | None = None
        sting_bytes: bytes | None = None
        for field_num, wire_type, value in req_fields:
            if field_num == 2 and wire_type == 0 and isinstance(value, int):
                req_type = _to_int32(value)
            elif (
                field_num == REQ_FIELD_STING_STATUS
                and wire_type == 2
                and isinstance(value, bytes)
            ):
                sting_bytes = value
        if req_type == REQ_TYPE_PUT_STING_STATUS and sting_bytes is not None:
            return decode_sting_status(
                sting_bytes,
                received_mono=received_mono,
                received_wall=received_wall,
            )
        return None

    if msg_type == MSG_TYPE_RESPONSE and response_bytes is not None:
        resp_fields = _iter_fields(response_bytes)
        if resp_fields is None:
            return None
        resp_type: int | None = None
        status_code: int | None = None
        sting_bytes = None
        for field_num, wire_type, value in resp_fields:
            if field_num == 2 and wire_type == 0 and isinstance(value, int):
                resp_type = _to_int32(value)
            elif field_num == 3 and wire_type == 0 and isinstance(value, int):
                status_code = _to_int32(value)
            elif (
                field_num == RESP_FIELD_STING_STATUS
                and wire_type == 2
                and isinstance(value, bytes)
            ):
                sting_bytes = value
        if (
            resp_type == REQ_TYPE_GET_STING_STATUS
            and sting_bytes is not None
            and (status_code is None or 200 <= status_code < 300)
        ):
            return decode_sting_status(
                sting_bytes,
                received_mono=received_mono,
                received_wall=received_wall,
            )
        return None

    return None


def build_camera_ws_url(camera_uid: str, ws_base: str = NANIT_WS_BASE) -> str:
    """Build the Nanit Cloud camera relay WebSocket URL."""
    uid = camera_uid.strip()
    base = ws_base.strip().rstrip("/")
    if not uid or not base:
        return ""
    return f"{base}/focus/cameras/{quote(uid, safe='')}/user_connect"


def _looks_like_auth_error(error_text: str) -> bool:
    lower = error_text.lower()
    return any(
        needle in lower
        for needle in (
            "401",
            "unauthorized",
            "403",
            "forbidden",
            "www-authenticate",
            "requires authentication",
        )
    )


class BreathingMonitor(QObject):
    """Maintains a passive Nanit camera WebSocket to receive live breathing updates."""

    status_updated = Signal(object)  # BreathingStatus | None
    auth_refresh_needed = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        ws_base: str = NANIT_WS_BASE,
    ) -> None:
        super().__init__(parent)
        self._ws_base = ws_base.rstrip("/")
        self._camera_uid = ""
        self._access_token = ""
        self._enabled = False
        self._connected = False
        self._reconnect_attempt = 0
        self._next_request_id = 1
        self._last_auth_refresh_mono: float | None = None
        self._last_rx_mono: float | None = None
        self._latest_status: BreathingStatus | None = None

        self._ws: QWebSocket | None = None

        self._keepalive_timer = QTimer(self)
        self._keepalive_timer.setInterval(KEEPALIVE_INTERVAL_MS)
        self._keepalive_timer.timeout.connect(self._on_keepalive_tick)

        self._handshake_timer = QTimer(self)
        self._handshake_timer.setSingleShot(True)
        self._handshake_timer.setInterval(HANDSHAKE_TIMEOUT_MS)
        self._handshake_timer.timeout.connect(self._on_handshake_timeout)

        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._open_socket)

        self._stale_timer = QTimer(self)
        self._stale_timer.setInterval(STALE_CHECK_INTERVAL_MS)
        self._stale_timer.timeout.connect(self._check_staleness)

    def is_active_session(self) -> bool:
        return self._enabled

    def camera_uid(self) -> str:
        return self._camera_uid

    def configure(self, *, camera_uid: str, access_token: str) -> None:
        self.stop()
        clean_uid = camera_uid.strip()
        clean_token = access_token.strip()
        self._camera_uid = clean_uid
        self._access_token = clean_token
        self._last_auth_refresh_mono = None
        self._reconnect_attempt = 0
        if not clean_uid or not clean_token:
            return
        self._enabled = True
        self._open_socket()

    def update_access_token(self, access_token: str) -> None:
        """Update the bearer token, reconnecting immediately if not yet connected."""
        clean_token = access_token.strip()
        if not clean_token:
            return
        self._access_token = clean_token
        self._last_auth_refresh_mono = None
        if not self._enabled or not self._camera_uid:
            return
        if not self._connected:
            self._reconnect_timer.stop()
            self._reconnect_attempt = 0
            self._open_socket()

    def reconnect_now(self) -> None:
        """Force a fresh WebSocket connection (e.g. after system suspend/resume)."""
        if not self._enabled or not self._camera_uid or not self._access_token:
            return
        self._reconnect_timer.stop()
        self._teardown_socket()
        self._clear_status()
        self._last_auth_refresh_mono = None
        self._reconnect_attempt = 0
        self._open_socket()

    def stop(self) -> None:
        self._enabled = False
        self._last_auth_refresh_mono = None
        self._keepalive_timer.stop()
        self._handshake_timer.stop()
        self._reconnect_timer.stop()
        self._stale_timer.stop()
        self._teardown_socket()
        self._clear_status()

    def _clear_status(self) -> None:
        self._stale_timer.stop()
        if self._latest_status is not None:
            self._latest_status = None
            self.status_updated.emit(None)

    def _teardown_socket(self) -> None:
        self._keepalive_timer.stop()
        self._handshake_timer.stop()
        self._connected = False
        self._last_rx_mono = None
        ws = self._ws
        self._ws = None
        if ws is None:
            return
        for sig, slot in (
            (ws.connected, self._on_connected),
            (ws.disconnected, self._on_disconnected),
            (ws.binaryMessageReceived, self._on_binary_message),
            (ws.pong, self._on_pong),
            (ws.errorOccurred, self._on_socket_error),
        ):
            try:
                sig.disconnect(slot)
            except RuntimeError:
                pass
        ws.abort()
        ws.deleteLater()

    def _open_socket(self) -> None:
        if not self._enabled or not self._camera_uid or not self._access_token:
            return
        url = build_camera_ws_url(self._camera_uid, ws_base=self._ws_base)
        if not url:
            return
        self._teardown_socket()

        ws = QWebSocket()
        ws.setParent(self)
        ws.connected.connect(self._on_connected)
        ws.disconnected.connect(self._on_disconnected)
        ws.binaryMessageReceived.connect(self._on_binary_message)
        ws.pong.connect(self._on_pong)
        ws.errorOccurred.connect(self._on_socket_error)
        self._ws = ws

        req = QNetworkRequest(QUrl(url))
        req.setRawHeader(b"Authorization", f"Bearer {self._access_token}".encode())
        req.setRawHeader(b"User-Agent", NANIT_USER_AGENT.encode("ascii"))
        self._handshake_timer.start()
        ws.open(req)

    def _on_connected(self) -> None:
        if self.sender() is not self._ws or self._ws is None:
            return
        self._handshake_timer.stop()
        self._reconnect_timer.stop()
        self._connected = True
        self._reconnect_attempt = 0
        self._last_auth_refresh_mono = None
        self._last_rx_mono = time.monotonic()
        self._keepalive_timer.start()
        req_id = self._next_request_id
        self._next_request_id += 1
        self._ws.sendBinaryMessage(QByteArray(encode_get_sting_status(req_id)))

    def _on_pong(self, _elapsed_ms: int, _payload: QByteArray) -> None:
        if self.sender() is not self._ws:
            return
        self._last_rx_mono = time.monotonic()

    def _on_binary_message(self, payload: QByteArray) -> None:
        if self.sender() is not self._ws:
            return
        self._last_rx_mono = time.monotonic()
        status = parse_ws_message(bytes(payload.data()))
        if status is None:
            return
        if status.session_state == "running":
            self._latest_status = status
            if not self._stale_timer.isActive():
                self._stale_timer.start()
            self.status_updated.emit(status)
        else:
            self._clear_status()

    def _on_handshake_timeout(self) -> None:
        if not self._enabled or self._connected or self._ws is None:
            return
        self._teardown_socket()
        self._clear_status()
        self._schedule_reconnect()

    def _on_socket_error(self, _error: QAbstractSocket.SocketError) -> None:
        sender = self.sender()
        if sender is not self._ws or self._ws is None:
            return
        err_text = self._ws.errorString()
        if _looks_like_auth_error(err_text):
            now_mono = time.monotonic()
            can_refresh = (
                self._last_auth_refresh_mono is None
                or (now_mono - self._last_auth_refresh_mono) >= AUTH_REFRESH_COOLDOWN_SEC
            )
            self._teardown_socket()
            self._clear_status()
            if can_refresh:
                self._last_auth_refresh_mono = now_mono
                self.auth_refresh_needed.emit()
            if self._ws is None:
                self._schedule_reconnect()
            return
        # If handshake never reached connected, Qt may not emit disconnected;
        # tear down and schedule backoff retry cleanly.
        if not self._connected:
            self._teardown_socket()
            self._clear_status()
            self._schedule_reconnect()

    def _on_disconnected(self) -> None:
        if self.sender() is not self._ws:
            return
        self._teardown_socket()
        self._clear_status()
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if not self._enabled or self._reconnect_timer.isActive():
            return
        delay_sec = min(MAX_RECONNECT_BACKOFF_SEC, 2 * (2 ** min(self._reconnect_attempt, 5)))
        self._reconnect_attempt += 1
        self._reconnect_timer.start(delay_sec * 1000)

    def _on_keepalive_tick(self) -> None:
        if not self._connected or self._ws is None:
            return
        if self._last_rx_mono is not None and (time.monotonic() - self._last_rx_mono) >= (
            LIVENESS_TIMEOUT_SEC
        ):
            self._teardown_socket()
            self._clear_status()
            self._schedule_reconnect()
            return
        self._ws.sendBinaryMessage(QByteArray(encode_keepalive()))
        self._ws.ping()

    def _check_staleness(self) -> None:
        if self._latest_status is None:
            self._stale_timer.stop()
            return
        if not self._latest_status.is_active():
            self._clear_status()
