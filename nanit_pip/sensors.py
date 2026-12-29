"""Live temperature & humidity polling from nanit-web's HTTP API."""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest


@dataclass
class SensorReading:
    temperature_c: float | None = None
    humidity: float | None = None
    is_night: bool | None = None
    night_light: bool | None = None
    baby_uid: str = ""
    baby_name: str = ""

    def format_badge(self, unit: str = "F") -> str:
        parts: list[str] = []
        if self.temperature_c is not None and self.temperature_c > 0:
            if unit.upper() == "C":
                parts.append(f"{self.temperature_c:.1f}°C")
            else:
                temp_f = (self.temperature_c * 9.0 / 5.0) + 32.0
                parts.append(f"{temp_f:.1f}°F")
        if self.humidity is not None and self.humidity > 0:
            parts.append(f"{round(self.humidity)}%")
        return " · ".join(parts)


def extract_baby_uid(stream_url: str) -> str | None:
    """Extract baby_uid from common nanit-web RTMP or HLS stream URLs."""
    text = stream_url.strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in ("rtmp", "rtmps", "http", "https"):
        return None
    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        return None
    # HLS: /api/stream/hls/<baby_uid>/playlist.m3u8
    if segments[-1].endswith(".m3u8") and len(segments) >= 2:
        return segments[-2]
    # RTMP: /local/<baby_uid>
    return segments[-1]


def derive_status_url(stream_url: str, api_url_override: str = "") -> str:
    """Build the nanit-web /api/status URL from an override or the stream URL."""
    override = api_url_override.strip()
    if override:
        if "://" not in override:
            override = f"http://{override}"
        override = override.rstrip("/")
        if override.endswith("/api/status"):
            return override
        if override.endswith("/api"):
            return f"{override}/status"
        return f"{override}/api/status"

    text = stream_url.strip()
    if not text:
        return ""
    parsed = urlparse(text)
    if not parsed.hostname:
        return ""
    if parsed.scheme in ("http", "https"):
        return f"{parsed.scheme}://{parsed.netloc}/api/status"
    if parsed.scheme in ("rtmp", "rtmps"):
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:8080/api/status"
    return ""


_MAX_UNIX_SECONDS = 10_000_000_000.0


def _optional_positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) and val > 0.0 else None


def _optional_unix_seconds(value: Any) -> float | None:
    val = _optional_positive_float(value)
    if val is None or val >= _MAX_UNIX_SECONDS:
        return None
    return val


def parse_status_payload(
    payload: bytes | str,
    preferred_uid: str | None = None,
) -> SensorReading | None:
    """Parse nanit-web's GET /api/status response into a SensorReading."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    babies = data.get("babies")
    if not isinstance(babies, list) or not babies:
        return None

    selected: dict[str, Any] | None = None
    if preferred_uid:
        for entry in babies:
            if isinstance(entry, dict) and str(entry.get("uid", "")) == preferred_uid:
                selected = entry
                break
    if selected is None:
        for entry in babies:
            if isinstance(entry, dict):
                selected = entry
                break
    if selected is None:
        return None

    is_night = selected.get("is_night")
    night_light = selected.get("night_light")
    raw_name = selected.get("name")
    baby_name = raw_name.strip() if isinstance(raw_name, str) else ""
    return SensorReading(
        temperature_c=_optional_positive_float(selected.get("temperature")),
        humidity=_optional_positive_float(selected.get("humidity")),
        is_night=is_night if isinstance(is_night, bool) else None,
        night_light=night_light if isinstance(night_light, bool) else None,
        baby_uid=str(selected.get("uid", "")),
        baby_name=baby_name,
    )


def _api_root_from_status_url(status_url: str) -> str:
    base = status_url.strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/api/status"):
        return base[: -len("/status")]
    if base.endswith("/api"):
        return base
    return f"{base}/api"


def derive_history_sensor_url(
    status_url: str,
    baby_uid: str,
    now_ts: int | None = None,
) -> str:
    """Derive the nanit-web /api/history/sensor/<uid> fallback URL from /api/status."""
    api_root = _api_root_from_status_url(status_url)
    uid = baby_uid.strip()
    if not api_root or not uid:
        return ""
    now = int(time.time()) if now_ts is None else int(now_ts)
    safe_uid = quote(uid, safe="")
    # Keep window <= 6 hours so nanit-web returns raw un-averaged readings.
    return f"{api_root}/history/sensor/{safe_uid}?start={now - 21600}&end={now + 300}&limit=200"


def derive_history_events_url(
    status_url: str,
    baby_uid: str,
    now_ts: int | None = None,
    lookback_sec: int = 600,
) -> str:
    """Derive the nanit-web /api/history/events/<uid> URL for recent motion/sound events."""
    api_root = _api_root_from_status_url(status_url)
    uid = baby_uid.strip()
    if not api_root or not uid:
        return ""
    now = int(time.time()) if now_ts is None else int(now_ts)
    safe_uid = quote(uid, safe="")
    start = now - lookback_sec
    return f"{api_root}/history/events/{safe_uid}?start={start}&end={now + 60}&limit=50"


def parse_history_events_payload(
    payload: bytes | str,
) -> tuple[float | None, float | None] | None:
    """Parse nanit-web's GET /api/history/events/<uid> response into (motion_ts, sound_ts)."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict) or "events" not in data:
        return None
    events = data.get("events")
    if events is None:
        return (None, None)
    if not isinstance(events, list):
        return None

    latest_motion: float | None = None
    latest_sound: float | None = None
    for entry in events:
        if not isinstance(entry, dict):
            continue
        ts = _optional_unix_seconds(entry.get("timestamp"))
        if ts is None:
            continue
        kind = str(entry.get("event_type", "")).strip().lower()
        if kind == "motion":
            if latest_motion is None or ts > latest_motion:
                latest_motion = ts
        elif kind == "sound" and (latest_sound is None or ts > latest_sound):
            latest_sound = ts
    return (latest_motion, latest_sound)


def parse_history_payload(payload: bytes | str) -> SensorReading | None:
    """Parse nanit-web's GET /api/history/sensor/<uid> response for latest readings."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    readings = data.get("readings")
    if not isinstance(readings, list) or not readings:
        return None

    temp_c: float | None = None
    humidity: float | None = None
    is_night: bool | None = None

    # Readings are ordered ascending by timestamp, and temp/humidity often arrive in separate rows.
    for entry in reversed(readings):
        if not isinstance(entry, dict):
            continue
        if temp_c is None:
            temp_c = _optional_positive_float(entry.get("temperature_celsius"))
        if humidity is None:
            humidity = _optional_positive_float(entry.get("humidity_percent"))
        if is_night is None and isinstance(entry.get("is_night"), bool):
            is_night = entry["is_night"]
        if temp_c is not None and humidity is not None and is_night is not None:
            break

    if temp_c is None and humidity is None:
        return None
    return SensorReading(
        temperature_c=temp_c,
        humidity=humidity,
        is_night=is_night,
        baby_uid=str(data.get("baby_uid", "")),
    )


class SensorPoller(QObject):
    """Periodically fetches live sensor telemetry from nanit-web's HTTP API."""

    reading_updated = Signal(object)

    def __init__(self, parent: QObject | None = None, interval_ms: int = 15000) -> None:
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._poll_once)

        self._status_url = ""
        self._preferred_uid: str | None = None
        self._active_reply: QNetworkReply | None = None
        self._active_is_history = False
        self._pending_baby_name = ""
        self._consecutive_errors = 0

    def configure(self, status_url: str, preferred_uid: str | None = None) -> None:
        self.stop()
        self._status_url = status_url.strip()
        self._preferred_uid = preferred_uid
        self._pending_baby_name = ""
        self._consecutive_errors = 0
        if self._status_url:
            self._timer.start()
            self._poll_once()

    def stop(self) -> None:
        self._timer.stop()
        self._active_is_history = False
        if self._active_reply is not None:
            reply = self._active_reply
            self._active_reply = None
            try:
                reply.finished.disconnect(self._on_reply_finished)
            except RuntimeError:
                pass
            reply.abort()
            reply.deleteLater()

    def _start_request(self, url: str, *, is_history: bool) -> None:
        req = QNetworkRequest(QUrl(url))
        req.setTransferTimeout(5000)
        reply = self._nam.get(req)
        self._active_reply = reply
        self._active_is_history = is_history
        reply.finished.connect(self._on_reply_finished)

    def _poll_once(self) -> None:
        if not self._status_url or self._active_reply is not None:
            return
        self._start_request(self._status_url, is_history=False)

    def _record_error(self) -> None:
        self._consecutive_errors += 1
        if self._consecutive_errors >= 3:
            self.reading_updated.emit(None)

    def _on_reply_finished(self) -> None:
        sender = self.sender()
        if not isinstance(sender, QNetworkReply):
            return
        if sender is not self._active_reply:
            sender.deleteLater()
            return
        reply = sender
        is_history = self._active_is_history
        self._active_reply = None
        self._active_is_history = False
        try:
            if reply.error() != QNetworkReply.NetworkError.NoError:
                self._record_error()
                return

            raw = bytes(reply.readAll().data())
            if is_history:
                reading = parse_history_payload(raw)
                if reading is not None:
                    if not reading.baby_name and self._pending_baby_name:
                        reading.baby_name = self._pending_baby_name
                    self._consecutive_errors = 0
                    self.reading_updated.emit(reading)
                else:
                    self._record_error()
                return

            reading = parse_status_payload(raw, preferred_uid=self._preferred_uid)
            if reading is not None and reading.baby_name:
                self._pending_baby_name = reading.baby_name
            if reading is not None and (
                reading.temperature_c is not None or reading.humidity is not None
            ):
                self._consecutive_errors = 0
                self.reading_updated.emit(reading)
                return

            # Fallback for nanit-web instances where /api/status returns babies: []
            # until the container is restarted after initial web 2FA login.
            if self._preferred_uid:
                history_url = derive_history_sensor_url(self._status_url, self._preferred_uid)
                if history_url:
                    self._start_request(history_url, is_history=True)
                    return

            self._record_error()
        finally:
            reply.deleteLater()


class ActivityPoller(QObject):
    """Periodically polls nanit-web's /api/history/events/<uid> for motion & sound events."""

    activity_updated = Signal(object, object)  # (last_motion_ts | None, last_sound_ts | None)

    def __init__(self, parent: QObject | None = None, interval_ms: int = 15000) -> None:
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._poll_once)

        self._status_url = ""
        self._baby_uid = ""
        self._active_reply: QNetworkReply | None = None

    def configure(self, status_url: str, baby_uid: str) -> None:
        self.stop()
        self._status_url = status_url.strip()
        self._baby_uid = baby_uid.strip()
        if self._status_url and self._baby_uid:
            self._timer.start()
            self._poll_once()

    def stop(self) -> None:
        self._timer.stop()
        if self._active_reply is not None:
            reply = self._active_reply
            self._active_reply = None
            try:
                reply.finished.disconnect(self._on_reply_finished)
            except RuntimeError:
                pass
            reply.abort()
            reply.deleteLater()

    def _poll_once(self) -> None:
        if not self._status_url or not self._baby_uid or self._active_reply is not None:
            return
        url = derive_history_events_url(self._status_url, self._baby_uid)
        if not url:
            return
        req = QNetworkRequest(QUrl(url))
        req.setTransferTimeout(5000)
        reply = self._nam.get(req)
        self._active_reply = reply
        reply.finished.connect(self._on_reply_finished)

    def _on_reply_finished(self) -> None:
        sender = self.sender()
        if not isinstance(sender, QNetworkReply):
            return
        if sender is not self._active_reply:
            sender.deleteLater()
            return
        self._active_reply = None
        try:
            if sender.error() != QNetworkReply.NetworkError.NoError:
                return
            raw = bytes(sender.readAll().data())
            parsed = parse_history_events_payload(raw)
            if parsed is not None:
                motion_ts, sound_ts = parsed
                self.activity_updated.emit(motion_ts, sound_ts)
        finally:
            sender.deleteLater()
