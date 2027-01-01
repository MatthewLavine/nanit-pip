"""Nanit Cloud authentication and sleep/awake timeline polling."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from PySide6.QtCore import QByteArray, QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QColor
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

NANIT_API_BASE = "https://api.nanit.com"
NANIT_API_VERSION = "1"
NANIT_USER_AGENT = "Nanit/767 CFNetwork/1498.700.2 Darwin/23.6.0"

SLEEP_STATE_ASLEEP = "asleep"
SLEEP_STATE_AWAKE = "awake"
SLEEP_STATE_OUT_OF_BED = "out_of_bed"
SLEEP_STATE_ATTENDED = "attended"

SLEEP_LOG_RETENTION_HOURS = 48.0
ATTENDED_SETTLE_SEC = 20 * 60.0
MIN_SLEEP_SESSION_SEC = 5 * 60.0
MIN_SURE_CONFIDENCE = 0.9
INITIAL_EVENTS_LIMIT = 100
FEED_LOOKBACK_SEC = 3600
FEED_RESYNC_GAP_SEC = 15 * 60.0
FULL_RESYNC_INTERVAL_SEC = 2 * 3600.0
STALE_REPLY_AGE_SEC = 30.0
GAP_RESYNC_RETRY_MS = 15_000
MAX_FAST_RESYNC_RETRIES = 3

_EVENT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{0,47}")
_MAX_UID_LENGTH = 64
_MAX_UNIX_SECONDS = 10_000_000_000.0

_SURE_STATE_BY_EVENT: dict[str, str] = {
    "FELL_ASLEEP": SLEEP_STATE_ASLEEP,
    "WOKE_UP": SLEEP_STATE_AWAKE,
    "REMOVED": SLEEP_STATE_OUT_OF_BED,
    "REMOVED_ASLEEP": SLEEP_STATE_OUT_OF_BED,
}

# Caregiver-present transitions are often posted ~3m after crib activity while
# Nanit's REMOVED classification takes ~15-17m, so treat them as "Attended"
# until the settle window elapses without a newer event.
_ATTENDED_STATE_BY_EVENT: dict[str, str] = {
    "PUT_TO_SLEEP": SLEEP_STATE_ASLEEP,
    "VISIT_FELL_ASLEEP": SLEEP_STATE_ASLEEP,
    "PUT_IN_BED": SLEEP_STATE_AWAKE,
    "VISIT_WOKE_UP": SLEEP_STATE_AWAKE,
}

# Plain caregiver visit / real-time intervention events (e.g. from /events/last)
# that provisionally display "Attended" until a settled state transition arrives.
_PLAIN_ATTENDED_KEYS = frozenset({"VISIT", "PARENT_INTERVENTION"})

_SLEEP_STATE_BY_EVENT: dict[str, str] = {
    **_SURE_STATE_BY_EVENT,
    **_ATTENDED_STATE_BY_EVENT,
}


@dataclass(frozen=True)
class SleepEvent:
    """One activity timeline event from the Nanit cloud API."""

    uid: str
    key: str
    detail_key: str
    timestamp: float
    confidence: float | None = None


@dataclass(frozen=True)
class SleepStatus:
    """Current sleep state and the Unix timestamp when it started."""

    state: str
    since_ts: float
    event_uid: str = ""
    settled_state: str | None = None
    settled_since_ts: float | None = None
    settle_at_ts: float | None = None

    def effective_state(self, now_ts: float | None = None) -> tuple[str, float]:
        """Resolve provisional 'attended' status to its settled state once past settle_at_ts."""
        now = time.time() if now_ts is None else now_ts
        if (
            self.state == SLEEP_STATE_ATTENDED
            and self.settle_at_ts is not None
            and now >= self.settle_at_ts
        ):
            if self.settled_state is not None and self.settled_since_ts is not None:
                return (self.settled_state, self.settled_since_ts)
            return ("", 0.0)
        return (self.state, self.since_ts)

    def format_badge(self, now_ts: float | None = None) -> str:
        now = time.time() if now_ts is None else now_ts
        state, since_ts = self.effective_state(now)
        if not state:
            return ""
        elapsed = max(0.0, now - since_ts)
        duration = format_sleep_duration(elapsed)
        if state == SLEEP_STATE_ASLEEP:
            return f"Asleep {duration}"
        if state == SLEEP_STATE_AWAKE:
            return f"Awake {duration}"
        if state == SLEEP_STATE_OUT_OF_BED:
            return f"Out of crib {duration}"
        if state == SLEEP_STATE_ATTENDED:
            return f"Attended {duration}"
        return ""

    def dot_color(self, now_ts: float | None = None) -> QColor:
        state, _ = self.effective_state(now_ts)
        if state == SLEEP_STATE_ASLEEP:
            return QColor(129, 140, 248)
        if state == SLEEP_STATE_AWAKE:
            return QColor(251, 191, 36)
        if state == SLEEP_STATE_ATTENDED:
            return QColor(56, 189, 248)
        return QColor(148, 163, 184)


def format_sleep_duration(elapsed_sec: float) -> str:
    """Format an elapsed duration compactly (e.g. '<1m', '42m', '1h 15m', '2h')."""
    secs = max(0.0, float(elapsed_sec))
    if secs < 60.0:
        return "<1m"
    total_mins = int(secs // 60.0)
    if total_mins < 60:
        return f"{total_mins}m"
    hours, rem = divmod(total_mins, 60)
    if rem == 0:
        return f"{hours}h"
    return f"{hours}h {rem}m"


def format_activity_age(elapsed_sec: float) -> str:
    """Format recent motion/sound age compactly (e.g. 'now', '1m', '4m')."""
    secs = max(0.0, float(elapsed_sec))
    if secs < 60.0:
        return "now"
    return f"{int(secs // 60.0)}m"


def extract_latest_activity(
    events: Iterable[SleepEvent],
) -> tuple[float | None, float | None]:
    """Extract the newest (motion_ts, sound_ts) from parsed Nanit timeline events."""
    latest_motion: float | None = None
    latest_sound: float | None = None
    for ev in events:
        if ev.key == "MOTION":
            if latest_motion is None or ev.timestamp > latest_motion:
                latest_motion = ev.timestamp
        elif ev.key == "SOUND" and (latest_sound is None or ev.timestamp > latest_sound):
            latest_sound = ev.timestamp
    return (latest_motion, latest_sound)


def sleep_state_of(event: SleepEvent) -> str | None:
    """Return the sleep state started by this event, or None if it does not change state."""
    return _SLEEP_STATE_BY_EVENT.get(event.detail_key) or _SLEEP_STATE_BY_EVENT.get(event.key)


def is_attended_event(event: SleepEvent) -> bool:
    """Return True for caregiver-present events that start as provisional 'Attended'."""
    return (
        event.detail_key in _ATTENDED_STATE_BY_EVENT
        or event.key in _ATTENDED_STATE_BY_EVENT
        or event.detail_key in _PLAIN_ATTENDED_KEYS
        or event.key in _PLAIN_ATTENDED_KEYS
    )


def is_trackable_sleep_event(event: SleepEvent) -> bool:
    """Return True if an event affects the displayed sleep or attended status."""
    return sleep_state_of(event) is not None or is_attended_event(event)


def is_sure_event(
    event: SleepEvent,
    now_ts: float,
    settle_sec: float = ATTENDED_SETTLE_SEC,
) -> bool:
    """Return True when an event's specific sleep classification is considered sure."""
    if sleep_state_of(event) is None:
        return False
    if event.confidence is not None and event.confidence < MIN_SURE_CONFIDENCE:
        return False
    if is_attended_event(event):
        return (now_ts - event.timestamp) >= settle_sec
    return True


def _confidence_value(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0.0 or val > 1.0:
        return None
    return val


def _event_key(value: Any) -> str | None:
    return value if isinstance(value, str) and _EVENT_KEY_RE.fullmatch(value) else None


def _unix_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val <= 0.0 or val >= _MAX_UNIX_SECONDS:
        return None
    return val


def _order_event(event: SleepEvent) -> tuple[float, str]:
    return (event.timestamp, event.uid)


def _parse_activity_events_with_meta(
    payload: bytes | str,
    list_key: str = "events",
) -> tuple[list[SleepEvent], int, float | None] | None:
    """Parse Nanit /events or /feed JSON into (events, raw row count, oldest raw timestamp)."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    rows = data.get(list_key)
    if not isinstance(rows, list):
        return None

    events: list[SleepEvent] = []
    oldest_raw_ts: float | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        timestamp = _unix_seconds(row.get("time"))
        if timestamp is not None and (oldest_raw_ts is None or timestamp < oldest_raw_ts):
            oldest_raw_ts = timestamp
        if (
            row.get("obsolete") is True
            or row.get("deleted_at") is not None
            or row.get("is_hidden") is True
        ):
            continue
        uid = row.get("uid")
        key = _event_key(row.get("key"))
        if not isinstance(uid, str) or not 0 < len(uid) <= _MAX_UID_LENGTH:
            continue
        if key is None or timestamp is None:
            continue
        detail_key = _event_key(row.get("internal_key")) or key
        confidence = _confidence_value(row.get("confidence"))
        events.append(
            SleepEvent(
                uid=uid,
                key=key,
                detail_key=detail_key,
                timestamp=timestamp,
                confidence=confidence,
            )
        )

    events.sort(key=_order_event)
    return (events, len(rows), oldest_raw_ts)


def parse_activity_events(
    payload: bytes | str,
    list_key: str = "events",
) -> list[SleepEvent] | None:
    """Parse Nanit /babies/{uid}/events or /feed JSON payload into sorted SleepEvents."""
    parsed = _parse_activity_events_with_meta(payload, list_key=list_key)
    return None if parsed is None else parsed[0]


def parse_last_event(payload: bytes | str) -> SleepEvent | None:
    """Parse Nanit GET /babies/{uid}/events/last JSON into a single SleepEvent."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    if (
        data.get("obsolete") is True
        or data.get("deleted_at") is not None
        or data.get("is_hidden") is True
    ):
        return None
    key = _event_key(data.get("key"))
    timestamp = _unix_seconds(data.get("time"))
    if key is None or timestamp is None:
        return None
    detail_key = _event_key(data.get("internal_key")) or key
    confidence = _confidence_value(data.get("confidence"))
    raw_uid = data.get("uid")
    if isinstance(raw_uid, str) and 0 < len(raw_uid) <= _MAX_UID_LENGTH:
        uid = raw_uid
    else:
        uid = f"last:{detail_key}:{int(timestamp)}"
    return SleepEvent(
        uid=uid,
        key=key,
        detail_key=detail_key,
        timestamp=timestamp,
        confidence=confidence,
    )


@dataclass(frozen=True)
class BabyInfo:
    """Metadata for one baby entry returned by Nanit GET /babies."""

    uid: str
    name: str
    camera_uid: str = ""


def parse_babies_info(payload: bytes | str) -> list[BabyInfo] | None:
    """Parse Nanit GET /babies response into BabyInfo entries (uid, name, camera_uid)."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    babies = data.get("babies")
    if not isinstance(babies, list):
        return None

    result: list[BabyInfo] = []
    for entry in babies:
        if not isinstance(entry, dict):
            continue
        uid = entry.get("uid")
        if not isinstance(uid, str) or not uid.strip():
            continue
        name = entry.get("name")
        clean_name = name.strip() if isinstance(name, str) else ""
        raw_cam = entry.get("camera_uid")
        camera_uid = raw_cam.strip() if isinstance(raw_cam, str) else ""
        if not camera_uid:
            cam_obj = entry.get("camera")
            if isinstance(cam_obj, dict):
                nested_uid = cam_obj.get("uid")
                if isinstance(nested_uid, str):
                    camera_uid = nested_uid.strip()
        result.append(BabyInfo(uid=uid.strip(), name=clean_name, camera_uid=camera_uid))
    return result


def parse_babies_payload(payload: bytes | str) -> list[tuple[str, str]] | None:
    """Parse Nanit GET /babies response into a list of (uid, name) pairs."""
    info = parse_babies_info(payload)
    if info is None:
        return None
    return [(baby.uid, baby.name) for baby in info]


def _collapse_short_crib_blips(
    state_events: list[SleepEvent],
    min_session_sec: float = MIN_SLEEP_SESSION_SEC,
) -> list[SleepEvent]:
    """Drop brief (< min_session_sec) in-crib blips sandwiched between out-of-bed events."""
    collapsed: list[SleepEvent] = []
    for ev in state_events:
        if sleep_state_of(ev) == SLEEP_STATE_OUT_OF_BED and collapsed:
            idx = len(collapsed) - 1
            while idx >= 0 and sleep_state_of(collapsed[idx]) != SLEEP_STATE_OUT_OF_BED:
                idx -= 1
            if idx == len(collapsed) - 1:
                continue
            if idx >= 0:
                blip_start = collapsed[idx + 1].timestamp
                if (ev.timestamp - blip_start) < min_session_sec:
                    del collapsed[idx + 1 :]
                    continue
        collapsed.append(ev)
    return collapsed


def update_sleep_log(
    log: Mapping[str, SleepEvent],
    events: Iterable[SleepEvent],
    now: float,
    complete_after: float | None = None,
    retention_hours: float = SLEEP_LOG_RETENTION_HOURS,
) -> dict[str, SleepEvent]:
    """Merge a fetched batch of timeline events into the state-change log.

    Drops previously logged events newer than ``complete_after`` that are missing from
    the fetch (meaning Nanit withdrew them), and prunes old entries past retention
    while always retaining the newest known state transition.
    """
    batch = tuple(events)
    kept = dict(log)
    if complete_after is None and batch:
        complete_after = min(e.timestamp for e in batch)
    if complete_after is not None:
        uids = {e.uid for e in batch}
        kept = {
            uid: ev for uid, ev in kept.items() if ev.timestamp <= complete_after or uid in uids
        }
    for ev in batch:
        if is_trackable_sleep_event(ev):
            kept[ev.uid] = ev
    newest_any = max(kept.values(), key=_order_event, default=None)
    ordered_state = sorted(
        (ev for ev in kept.values() if sleep_state_of(ev) is not None),
        key=_order_event,
    )
    collapsed_state = _collapse_short_crib_blips(ordered_state)
    anchor_state = collapsed_state[-1] if collapsed_state else None
    cutoff = now - retention_hours * 3600.0
    return {
        uid: ev
        for uid, ev in kept.items()
        if ev.timestamp >= cutoff or ev is newest_any or ev is anchor_state
    }


def sleep_status_from_log(
    log: Iterable[SleepEvent],
    now_ts: float | None = None,
    settle_sec: float = ATTENDED_SETTLE_SEC,
    min_session_sec: float = MIN_SLEEP_SESSION_SEC,
    last_event: SleepEvent | None = None,
) -> SleepStatus | None:
    """Compute the active SleepStatus, showing 'Attended' for unsure recent visits."""
    items = [ev for ev in log if is_trackable_sleep_event(ev)]
    newest_log = max(items, key=_order_event, default=None)
    if last_event is not None and is_trackable_sleep_event(last_event):
        duplicate_uid = any(ev.uid == last_event.uid for ev in items)
        same_event_subsec = (
            newest_log is not None
            and last_event.key == newest_log.key
            and (last_event.timestamp - newest_log.timestamp) < 1.0
        )
        is_newer = newest_log is None or last_event.timestamp > newest_log.timestamp
        if is_newer and not duplicate_uid and not same_event_subsec:
            items.append(last_event)
    if not items:
        return None
    now = time.time() if now_ts is None else now_ts

    newest_any = max(items, key=_order_event)
    ordered_state = sorted(
        (ev for ev in items if sleep_state_of(ev) is not None),
        key=_order_event,
    )
    collapsed_state = _collapse_short_crib_blips(ordered_state, min_session_sec=min_session_sec)
    newest_state = collapsed_state[-1] if collapsed_state else None

    # A plain VISIT newer than the last state change shows "Attended" during the
    # settle window, then falls back to the underlying state if no REMOVED arrives.
    if sleep_state_of(newest_any) is None and is_attended_event(newest_any):
        settle_at = newest_any.timestamp + settle_sec
        if now < settle_at:
            settled_state = sleep_state_of(newest_state) if newest_state is not None else None
            settled_since = newest_state.timestamp if newest_state is not None else None
            return SleepStatus(
                state=SLEEP_STATE_ATTENDED,
                since_ts=newest_any.timestamp,
                event_uid=newest_any.uid,
                settled_state=settled_state,
                settled_since_ts=settled_since,
                settle_at_ts=settle_at,
            )

    if newest_state is None:
        return None
    state = sleep_state_of(newest_state)
    if state is None:
        return None

    if is_sure_event(newest_state, now, settle_sec=settle_sec):
        return SleepStatus(
            state=state,
            since_ts=newest_state.timestamp,
            event_uid=newest_state.uid,
        )

    low_conf = newest_state.confidence is not None and newest_state.confidence < MIN_SURE_CONFIDENCE
    settle_at_ts: float | None = None if low_conf else (newest_state.timestamp + settle_sec)
    return SleepStatus(
        state=SLEEP_STATE_ATTENDED,
        since_ts=newest_state.timestamp,
        event_uid=newest_state.uid,
        settled_state=state,
        settled_since_ts=newest_state.timestamp,
        settle_at_ts=settle_at_ts,
    )


def _extract_error_message(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for field in ("error", "message"):
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
        if isinstance(first, dict):
            for field in ("message", "error"):
                val = first.get(field)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _parse_json_dict(raw: bytes) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _http_status(reply: QNetworkReply) -> int:
    raw = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
    return int(raw) if isinstance(raw, int) else 0


def _make_nanit_request(
    url: str,
    *,
    access_token: str = "",
    is_json_body: bool = False,
) -> QNetworkRequest:
    req = QNetworkRequest(QUrl(url))
    req.setTransferTimeout(10000)
    req.setRawHeader(b"nanit-api-version", NANIT_API_VERSION.encode("ascii"))
    req.setRawHeader(b"User-Agent", NANIT_USER_AGENT.encode("ascii"))
    if is_json_body:
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
    if access_token:
        req.setRawHeader(b"Authorization", access_token.encode("utf-8"))
    return req


class NanitAuthClient(QObject):
    """Async Nanit Cloud login & 2FA verification client using QtNetwork."""

    authenticated = Signal(str, str)  # (access_token, refresh_token)
    mfa_required = Signal(str, str)  # (mfa_token, hint)
    auth_failed = Signal(str)

    def __init__(self, parent: QObject | None = None, base_url: str = NANIT_API_BASE) -> None:
        super().__init__(parent)
        self._base_url = base_url.rstrip("/")
        self._nam = QNetworkAccessManager(self)
        self._active_reply: QNetworkReply | None = None

    def cancel(self) -> None:
        if self._active_reply is not None:
            reply = self._active_reply
            self._active_reply = None
            try:
                reply.finished.disconnect(self._on_reply_finished)
            except RuntimeError:
                pass
            reply.abort()
            reply.deleteLater()

    def login(self, email: str, password: str) -> None:
        self._post_login({"email": email.strip(), "password": password})

    def verify_mfa(self, email: str, password: str, mfa_token: str, mfa_code: str) -> None:
        self._post_login(
            {
                "email": email.strip(),
                "password": password,
                "mfa_token": mfa_token,
                "mfa_code": mfa_code.strip(),
            }
        )

    def _post_login(self, payload: dict[str, Any]) -> None:
        self.cancel()
        req = _make_nanit_request(f"{self._base_url}/login", is_json_body=True)
        body = QByteArray(json.dumps(payload).encode("utf-8"))
        reply = self._nam.post(req, body)
        self._active_reply = reply
        reply.finished.connect(self._on_reply_finished)

    def _on_reply_finished(self) -> None:
        sender = self.sender()
        if not isinstance(sender, QNetworkReply):
            return
        if sender is not self._active_reply:
            sender.deleteLater()
            return
        reply = sender
        self._active_reply = None
        try:
            status = _http_status(reply)
            raw = bytes(reply.readAll().data())
            data = _parse_json_dict(raw)

            if data is not None and isinstance(data.get("mfa_token"), str) and data["mfa_token"]:
                hint = ""
                phone = data.get("phone_suffix")
                if isinstance(phone, str) and phone.strip():
                    hint = f"Check your phone ending in {phone.strip()} or email for the code."
                else:
                    hint = "Enter the 2FA verification code sent by Nanit."
                self.mfa_required.emit(data["mfa_token"], hint)
                return

            if status in (200, 201) and data is not None:
                access = data.get("access_token")
                refresh = data.get("refresh_token")
                if isinstance(access, str) and access and isinstance(refresh, str) and refresh:
                    self.authenticated.emit(access, refresh)
                    return

            if status == 401:
                msg = _extract_error_message(data) or "Invalid email, password, or 2FA code."
                self.auth_failed.emit(msg)
                return

            err_msg = _extract_error_message(data)
            if err_msg:
                self.auth_failed.emit(err_msg)
                return

            if status > 0:
                self.auth_failed.emit(f"Nanit login failed (HTTP {status}).")
                return

            self.auth_failed.emit(reply.errorString() or "Could not reach api.nanit.com.")
        finally:
            reply.deleteLater()


class SleepPoller(QObject):
    """Periodically polls Nanit's cloud activity timeline for asleep/awake status."""

    status_updated = Signal(object)  # SleepStatus | None
    activity_updated = Signal(object, object)  # (last_motion_ts | None, last_sound_ts | None)
    tokens_updated = Signal(str, str)  # (access_token, refresh_token)
    baby_uid_resolved = Signal(str)
    baby_name_resolved = Signal(str)
    camera_uid_resolved = Signal(str)
    babies_lookup_failed = Signal()
    auth_expired = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        interval_ms: int = 120_000,
        base_url: str = NANIT_API_BASE,
    ) -> None:
        super().__init__(parent)
        self._base_url = base_url.rstrip("/")
        self._nam = QNetworkAccessManager(self)
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._poll_once)

        self._resync_retry_timer = QTimer(self)
        self._resync_retry_timer.setSingleShot(True)
        self._resync_retry_timer.timeout.connect(self._on_resync_retry_timeout)

        self._access_token = ""
        self._refresh_token = ""
        self._baby_uid = ""
        self._need_baby_name = False
        self._need_camera_uid = False
        self._did_babies_lookup = False
        self._name_only_lookup = False
        self._pending_token_refresh = False
        self._sleep_log: dict[str, SleepEvent] = {}
        self._last_event: SleepEvent | None = None
        self._did_initial_events_fetch = False
        self._last_sync_wall_ts: float | None = None
        self._last_full_events_wall_ts: float | None = None

        self._active_reply: QNetworkReply | None = None
        self._active_kind = ""  # "refresh" | "babies" | "events" | "feed" | "last_event"
        self._active_feed_start: float | None = None
        self._active_started_wall_ts: float = 0.0
        self._active_started_mono: float = 0.0
        self._retried_after_refresh = False
        self._consecutive_refresh_failures = 0
        self._fast_resync_retries = 0

    def _reset_timeline_state(self) -> None:
        self._sleep_log = {}
        self._last_event = None
        self._did_initial_events_fetch = False
        self._last_sync_wall_ts = None
        self._last_full_events_wall_ts = None

    def _emit_sleep_status(self, now: float) -> None:
        self.status_updated.emit(
            sleep_status_from_log(
                self._sleep_log.values(),
                now_ts=now,
                last_event=self._last_event,
            )
        )

    def configure(
        self,
        *,
        access_token: str,
        refresh_token: str,
        baby_uid: str = "",
        need_baby_name: bool = False,
        need_camera_uid: bool = False,
    ) -> None:
        self.stop()
        clean_uid = baby_uid.strip()
        if clean_uid != self._baby_uid:
            self._reset_timeline_state()
        self._access_token = access_token.strip()
        self._refresh_token = refresh_token.strip()
        self._baby_uid = clean_uid
        self._need_baby_name = bool(need_baby_name)
        self._need_camera_uid = bool(need_camera_uid)
        self._did_babies_lookup = False
        self._name_only_lookup = False
        self._pending_token_refresh = False
        self._retried_after_refresh = False
        self._consecutive_refresh_failures = 0
        self._fast_resync_retries = 0

        if not self._access_token and not self._refresh_token:
            self._reset_timeline_state()
            self._did_babies_lookup = False
            self.status_updated.emit(None)
            return

        self._timer.start()
        self._poll_once()

    def poll_now(self, *, retry_babies: bool = False) -> None:
        """Trigger an immediate poll if periodic polling is active."""
        if not self._timer.isActive():
            return
        if retry_babies:
            self._need_camera_uid = True
            self._did_babies_lookup = False
        self._fast_resync_retries = 0
        prev_reply = self._active_reply
        self._poll_once()
        if self._active_reply is not None and self._active_reply is not prev_reply:
            self._timer.start()

    def _on_resync_retry_timeout(self) -> None:
        if self._timer.isActive():
            self._poll_once()

    def _maybe_schedule_fast_resync_retry(self) -> None:
        if (
            self._timer.isActive()
            and self._fast_resync_retries < MAX_FAST_RESYNC_RETRIES
            and self._needs_full_events_sync(time.time())
        ):
            self._fast_resync_retries += 1
            self._resync_retry_timer.start(GAP_RESYNC_RETRY_MS)

    def request_baby_name(self) -> None:
        """Trigger a one-shot /babies lookup while periodic polling is active."""
        if not self._access_token and not self._refresh_token:
            return
        self._need_baby_name = True
        self._did_babies_lookup = False
        self._poll_once()

    def request_camera_uid(self) -> None:
        """Trigger a one-shot /babies lookup for camera_uid while periodic polling is active."""
        if not self._access_token and not self._refresh_token:
            return
        self._need_camera_uid = True
        self._did_babies_lookup = False
        self._poll_once()

    def fetch_baby_name_once(
        self,
        *,
        access_token: str,
        refresh_token: str,
        baby_uid: str = "",
        need_camera_uid: bool = False,
    ) -> None:
        """Run a one-shot /babies lookup without starting periodic sleep/activity polling."""
        self.stop()
        clean_uid = baby_uid.strip()
        if clean_uid != self._baby_uid:
            self._reset_timeline_state()
        self._access_token = access_token.strip()
        self._refresh_token = refresh_token.strip()
        self._baby_uid = clean_uid
        self._need_baby_name = True
        self._need_camera_uid = bool(need_camera_uid)
        self._did_babies_lookup = False
        self._name_only_lookup = True
        self._pending_token_refresh = False
        self._retried_after_refresh = False
        self._consecutive_refresh_failures = 0
        self._fast_resync_retries = 0
        if not self._access_token and not self._refresh_token:
            self._reset_timeline_state()
            return
        self._poll_once()

    def request_token_refresh(
        self,
        *,
        access_token: str = "",
        refresh_token: str = "",
    ) -> None:
        """Trigger a single-owner token refresh (e.g. for the camera WebSocket)."""
        if self._active_reply is not None:
            wall_age = abs(time.time() - self._active_started_wall_ts)
            mono_age = time.monotonic() - self._active_started_mono
            if wall_age > STALE_REPLY_AGE_SEC or mono_age > STALE_REPLY_AGE_SEC:
                self._abort_active_reply()
        if self._active_kind == "refresh" and self._active_reply is not None:
            return
        if not self._timer.isActive() and not self._name_only_lookup:
            self._access_token = access_token.strip()
            self._refresh_token = refresh_token.strip()
        if not self._refresh_token:
            self._handle_auth_expired("Nanit session expired — sign in again in Settings.")
            return
        if self._active_reply is not None:
            self._pending_token_refresh = True
            return
        self._start_refresh()

    def _abort_active_reply(self) -> None:
        self._active_kind = ""
        self._active_feed_start = None
        self._active_started_wall_ts = 0.0
        self._active_started_mono = 0.0
        if self._active_reply is not None:
            reply = self._active_reply
            self._active_reply = None
            try:
                reply.finished.disconnect(self._on_reply_finished)
            except RuntimeError:
                pass
            reply.abort()
            reply.deleteLater()

    def stop(self) -> None:
        self._timer.stop()
        self._resync_retry_timer.stop()
        self._consecutive_refresh_failures = 0
        self._fast_resync_retries = 0
        self._name_only_lookup = False
        self._pending_token_refresh = False
        self._abort_active_reply()

    def _needs_full_events_sync(self, now: float) -> bool:
        if not self._did_initial_events_fetch or not self._sleep_log:
            return True
        if self._last_sync_wall_ts is None:
            return True
        sync_gap = now - self._last_sync_wall_ts
        if sync_gap < 0.0 or sync_gap >= FEED_RESYNC_GAP_SEC:
            return True
        if self._last_full_events_wall_ts is None:
            return True
        full_gap = now - self._last_full_events_wall_ts
        return full_gap < 0.0 or full_gap >= FULL_RESYNC_INTERVAL_SEC

    def _poll_once(self, *, after_refresh: bool = False) -> None:
        now = time.time()
        if self._active_reply is not None:
            wall_age = abs(now - self._active_started_wall_ts)
            mono_age = time.monotonic() - self._active_started_mono
            if wall_age <= STALE_REPLY_AGE_SEC and mono_age <= STALE_REPLY_AGE_SEC:
                return
            self._abort_active_reply()
        if not after_refresh:
            self._retried_after_refresh = False
        if not self._access_token and not self._refresh_token:
            return
        if not self._access_token:
            self._start_refresh()
            return
        if not self._baby_uid or (
            (self._need_baby_name or self._need_camera_uid) and not self._did_babies_lookup
        ):
            self._start_get("babies", f"{self._base_url}/babies")
            return
        if self._name_only_lookup:
            return
        safe_uid = quote(self._baby_uid, safe="")
        if self._needs_full_events_sync(now):
            url = f"{self._base_url}/babies/{safe_uid}/events?limit={INITIAL_EVENTS_LIMIT}"
            self._start_get("events", url)
            return

        now_sec = int(now)
        start_ts = now_sec - FEED_LOOKBACK_SEC
        end_ts = now_sec + 60
        url = f"{self._base_url}/babies/{safe_uid}/feed?start={start_ts}&end={end_ts}"
        self._start_get("feed", url, feed_start=float(start_ts))

    def _start_get(self, kind: str, url: str, *, feed_start: float | None = None) -> None:
        self._resync_retry_timer.stop()
        req = _make_nanit_request(url, access_token=self._access_token)
        reply = self._nam.get(req)
        self._active_reply = reply
        self._active_kind = kind
        self._active_feed_start = feed_start
        self._active_started_wall_ts = time.time()
        self._active_started_mono = time.monotonic()
        reply.finished.connect(self._on_reply_finished)

    def _start_refresh(self) -> None:
        self._pending_token_refresh = False
        if not self._refresh_token:
            self._handle_auth_expired("Nanit session expired — sign in again in Settings.")
            return
        self._resync_retry_timer.stop()
        req = _make_nanit_request(
            f"{self._base_url}/tokens/refresh",
            access_token=self._access_token,
            is_json_body=True,
        )
        body = QByteArray(json.dumps({"refresh_token": self._refresh_token}).encode("utf-8"))
        reply = self._nam.post(req, body)
        self._active_reply = reply
        self._active_kind = "refresh"
        self._active_feed_start = None
        self._active_started_wall_ts = time.time()
        self._active_started_mono = time.monotonic()
        reply.finished.connect(self._on_reply_finished)

    def _handle_auth_expired(self, message: str) -> None:
        self.stop()
        self._access_token = ""
        self._refresh_token = ""
        self._reset_timeline_state()
        self.status_updated.emit(None)
        self.auth_expired.emit(message)

    def _on_reply_finished(self) -> None:
        sender = self.sender()
        if not isinstance(sender, QNetworkReply):
            return
        if sender is not self._active_reply:
            sender.deleteLater()
            return
        reply = sender
        kind = self._active_kind
        feed_start = self._active_feed_start
        started_wall_ts = self._active_started_wall_ts
        self._active_reply = None
        self._active_kind = ""
        self._active_feed_start = None
        self._active_started_wall_ts = 0.0
        self._active_started_mono = 0.0
        try:
            status = _http_status(reply)
            raw = bytes(reply.readAll().data())

            if kind == "refresh":
                self._handle_refresh_response(
                    status,
                    raw,
                    network_error=reply.error() != QNetworkReply.NetworkError.NoError,
                )
                return

            if kind == "last_event":
                if status == 200 and reply.error() == QNetworkReply.NetworkError.NoError:
                    self._last_event = parse_last_event(raw)
                elif status in (204, 404):
                    self._last_event = None
                self._emit_sleep_status(time.time())
                if self._pending_token_refresh:
                    self._start_refresh()
                return

            if status == 401:
                if not self._retried_after_refresh and self._refresh_token:
                    self._retried_after_refresh = True
                    self._start_refresh()
                else:
                    self._handle_auth_expired("Nanit session expired — sign in again in Settings.")
                return

            if status != 200 or reply.error() != QNetworkReply.NetworkError.NoError:
                self._retried_after_refresh = False
                if kind == "babies":
                    self.babies_lookup_failed.emit()
                if kind == "babies" and (self._baby_uid or self._name_only_lookup):
                    self._did_babies_lookup = True
                    was_name_only = self._name_only_lookup
                    self._name_only_lookup = False
                    if self._pending_token_refresh:
                        self._start_refresh()
                    elif not was_name_only:
                        self._poll_once()
                elif self._pending_token_refresh:
                    self._start_refresh()
                elif kind in ("events", "feed"):
                    self._maybe_schedule_fast_resync_retry()
                return

            self._retried_after_refresh = False
            self._consecutive_refresh_failures = 0

            if kind == "babies":
                self._did_babies_lookup = True
                was_name_only = self._name_only_lookup
                self._name_only_lookup = False
                babies = parse_babies_info(raw)
                if babies:
                    selected = None
                    if self._baby_uid:
                        for baby in babies:
                            if baby.uid == self._baby_uid:
                                selected = baby
                                break
                    else:
                        selected = babies[0]
                        self._baby_uid = selected.uid
                        self.baby_uid_resolved.emit(self._baby_uid)
                    if selected is not None:
                        if selected.name:
                            self.baby_name_resolved.emit(selected.name)
                        if selected.camera_uid:
                            self.camera_uid_resolved.emit(selected.camera_uid)
                if self._pending_token_refresh:
                    self._start_refresh()
                elif self._baby_uid and not was_name_only:
                    self._poll_once()
                return

            list_key = "feed" if kind == "feed" else "events"
            parsed = _parse_activity_events_with_meta(raw, list_key=list_key)
            if parsed is None:
                if self._pending_token_refresh:
                    self._start_refresh()
                return
            events, raw_count, oldest_raw_ts = parsed
            now = time.time()
            sync_ts = started_wall_ts if started_wall_ts > 0.0 else now
            prev_sync_ts = self._last_sync_wall_ts
            unbridged_gap = (
                kind == "events"
                and prev_sync_ts is not None
                and (sync_ts - prev_sync_ts) >= FEED_RESYNC_GAP_SEC
                and raw_count >= INITIAL_EVENTS_LIMIT
                and (oldest_raw_ts is None or oldest_raw_ts > prev_sync_ts)
            )
            prev_newest = max(self._sleep_log.values(), key=_order_event, default=None)
            base_log = {} if unbridged_gap else self._sleep_log
            if unbridged_gap:
                self._last_event = None
            self._sleep_log = update_sleep_log(
                base_log,
                events,
                now=now,
                complete_after=feed_start if kind == "feed" else None,
            )
            new_newest = max(self._sleep_log.values(), key=_order_event, default=None)
            if new_newest != prev_newest:
                self._last_event = None
            self._last_sync_wall_ts = sync_ts
            self._fast_resync_retries = 0
            self._resync_retry_timer.stop()
            if kind == "events":
                self._did_initial_events_fetch = True
                self._last_full_events_wall_ts = sync_ts
            motion_ts, sound_ts = extract_latest_activity(events)
            self.activity_updated.emit(motion_ts, sound_ts)
            if self._pending_token_refresh:
                self._emit_sleep_status(now)
                self._start_refresh()
            elif self._baby_uid and self._timer.isActive():
                safe_uid = quote(self._baby_uid, safe="")
                self._start_get("last_event", f"{self._base_url}/babies/{safe_uid}/events/last")
            else:
                self._emit_sleep_status(now)
        finally:
            reply.deleteLater()

    def _record_transient_refresh_failure(self) -> None:
        self._retried_after_refresh = False
        self._consecutive_refresh_failures += 1
        if self._consecutive_refresh_failures >= 3:
            self.status_updated.emit(None)
        self._maybe_schedule_fast_resync_retry()

    def _handle_refresh_response(
        self,
        status: int,
        raw: bytes,
        *,
        network_error: bool = False,
    ) -> None:
        if 400 <= status < 500 and status not in (408, 429):
            self._handle_auth_expired("Nanit session expired — sign in again in Settings.")
            return
        if status not in (200, 201) or network_error:
            self._record_transient_refresh_failure()
            return
        data = _parse_json_dict(raw)
        if data is None:
            self._record_transient_refresh_failure()
            return
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        if isinstance(access, str) and access and isinstance(refresh, str) and refresh:
            self._access_token = access
            self._refresh_token = refresh
            self._consecutive_refresh_failures = 0
            self._retried_after_refresh = True
            self.tokens_updated.emit(access, refresh)
            if self._timer.isActive() or self._name_only_lookup:
                self._poll_once(after_refresh=True)
        else:
            self._record_transient_refresh_failure()
