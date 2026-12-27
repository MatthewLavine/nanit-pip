"""Live temperature & humidity polling from nanit-web's HTTP API."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest


@dataclass
class SensorReading:
    temperature_c: float | None = None
    humidity: float | None = None
    is_night: bool | None = None
    night_light: bool | None = None
    baby_uid: str = ""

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


def _optional_positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if val > 0 else None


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
    return SensorReading(
        temperature_c=_optional_positive_float(selected.get("temperature")),
        humidity=_optional_positive_float(selected.get("humidity")),
        is_night=is_night if isinstance(is_night, bool) else None,
        night_light=night_light if isinstance(night_light, bool) else None,
        baby_uid=str(selected.get("uid", "")),
    )


class SensorPoller(QObject):
    """Periodically fetches live sensor telemetry from nanit-web's /api/status."""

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
        self._consecutive_errors = 0

    def configure(self, status_url: str, preferred_uid: str | None = None) -> None:
        self.stop()
        self._status_url = status_url.strip()
        self._preferred_uid = preferred_uid
        self._consecutive_errors = 0
        if self._status_url:
            self._timer.start()
            self._poll_once()

    def stop(self) -> None:
        self._timer.stop()
        if self._active_reply is not None:
            self._active_reply.abort()
            self._active_reply.deleteLater()
            self._active_reply = None

    def _poll_once(self) -> None:
        if not self._status_url or self._active_reply is not None:
            return
        req = QNetworkRequest(QUrl(self._status_url))
        req.setTransferTimeout(5000)
        reply = self._nam.get(req)
        self._active_reply = reply
        reply.finished.connect(self._on_reply_finished)

    def _on_reply_finished(self) -> None:
        reply = self._active_reply
        self._active_reply = None
        if reply is None:
            return
        try:
            if reply.error() != QNetworkReply.NetworkError.NoError:
                self._consecutive_errors += 1
                if self._consecutive_errors >= 3:
                    self.reading_updated.emit(None)
                return

            raw = bytes(reply.readAll().data())
            reading = parse_status_payload(raw, preferred_uid=self._preferred_uid)
            if reading is not None:
                self._consecutive_errors = 0
                self.reading_updated.emit(reading)
            else:
                self._consecutive_errors += 1
                if self._consecutive_errors >= 3:
                    self.reading_updated.emit(None)
        finally:
            reply.deleteLater()
