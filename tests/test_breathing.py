"""Tests for Nanit Breathing Wear (STING) WebSocket monitor, codec, and UI."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QByteArray, QCoreApplication, QEventLoop
from PySide6.QtGui import QColor, QImage
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWebSockets import QWebSocket, QWebSocketServer
from PySide6.QtWidgets import QApplication

from nanit_pip.app import NanitPipWindow
from nanit_pip.breathing import (
    AUTH_REFRESH_COOLDOWN_SEC,
    BREATHING_STALE_SEC,
    LIVENESS_TIMEOUT_SEC,
    MSG_TYPE_REQUEST,
    MSG_TYPE_RESPONSE,
    REQ_FIELD_STING_STATUS,
    REQ_TYPE_GET_STING_STATUS,
    REQ_TYPE_PUT_STING_STATUS,
    RESP_FIELD_STING_STATUS,
    BreathingMonitor,
    BreathingStatus,
    _encode_bytes_field,
    _encode_varint_field,
    build_camera_ws_url,
    decode_sting_status,
    encode_get_sting_status,
    encode_keepalive,
    parse_ws_message,
)
from nanit_pip.config import AppConfig
from nanit_pip.settings_dialog import SettingsDialog
from nanit_pip.sleep import BabyInfo, SleepPoller, parse_babies_info
from nanit_pip.video_canvas import VideoCanvas

# Real PUT_STING_STATUS StingStatus payload captured from a Nanit Pro with
# Breathing Wear active (anonymized IDs, from AlexAbraham1/ha-nanit MIT tests).
# The Nanit app displayed 43 breaths per minute for this frame.
_CAPTURED_STING_FRAME = (
    b"\x08\x02\x10\x01\x18\x01 \x00*\x06\x08\xf3\x04\x10\xad\x032\x06\x08\xf3\x04"
    b"\x10\xad\x03@\xb0\xdb\xc2\xd2\x06J\x19CAMUID0000TEST_1783672150P+X\x00b\n"
    b"SESSION001h\x86\x04p\xd6\xda\xc2\xd2\x06\x88\x01\x00\x95\x01\xf8\xc1#@\x9d"
    b"\x01\x90\x1e{@"
)


def _wrap_put_sting_request(sting_bytes: bytes, req_id: int = 7) -> bytes:
    req = (
        _encode_varint_field(1, req_id)
        + _encode_varint_field(2, REQ_TYPE_PUT_STING_STATUS)
        + _encode_bytes_field(REQ_FIELD_STING_STATUS, sting_bytes)
    )
    return _encode_varint_field(1, MSG_TYPE_REQUEST) + _encode_bytes_field(2, req)


def _wrap_get_sting_response(
    sting_bytes: bytes,
    *,
    req_id: int = 1,
    status_code: int = 200,
) -> bytes:
    resp = (
        _encode_varint_field(1, req_id)
        + _encode_varint_field(2, REQ_TYPE_GET_STING_STATUS)
        + _encode_varint_field(3, status_code)
        + _encode_bytes_field(RESP_FIELD_STING_STATUS, sting_bytes)
    )
    return _encode_varint_field(1, MSG_TYPE_RESPONSE) + _encode_bytes_field(3, resp)


def _build_sting_bytes(
    *,
    state: int | None = 2,
    breathing: int | None = 1,
    server_connected: bool | None = None,
    bpm: int | None = None,
    mode: int | None = None,
) -> bytes:
    out = bytearray()
    if state is not None:
        out += _encode_varint_field(1, state)
    if breathing is not None:
        out += _encode_varint_field(2, breathing)
    if server_connected is not None:
        out += _encode_varint_field(4, 1 if server_connected else 0)
    if bpm is not None:
        out += _encode_varint_field(10, bpm)
    if mode is not None:
        out += _encode_varint_field(11, mode)
    return bytes(out)


def _pump_until(predicate: Any, timeout_sec: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class BreathingTests(unittest.TestCase):
    _tmp_xdg: tempfile.TemporaryDirectory[str]
    _prev_xdg: str | None
    _app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_xdg = tempfile.TemporaryDirectory()
        cls._prev_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = cls._tmp_xdg.name
        cls._app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._prev_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = cls._prev_xdg
        cls._tmp_xdg.cleanup()

    def setUp(self) -> None:
        kwin_patch = mock.patch("nanit_pip.app.is_kwin_available", return_value=False)
        kwin_patch.start()
        self.addCleanup(kwin_patch.stop)

    # ------------------------------------------------------------------ protobuf codec
    def test_captured_hardware_frame_decodes_bpm_43(self) -> None:
        now_mono = 1000.0
        now_wall = 1783672200.0
        frame = _wrap_put_sting_request(_CAPTURED_STING_FRAME)
        parsed = parse_ws_message(frame, received_mono=now_mono, received_wall=now_wall)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.session_state, "running")
        self.assertEqual(parsed.breathing, "normal")
        self.assertEqual(parsed.breaths_per_minute, 43)
        self.assertEqual(parsed.alert_level, "green")
        self.assertFalse(parsed.is_alert())
        self.assertEqual(parsed.format_badge(now_mono + 2.0, now_wall + 2.0), "43 bpm")
        self.assertEqual(parsed.dot_color(), QColor(34, 197, 94))

    def test_get_sting_status_encoding_and_response_decoding(self) -> None:
        encoded_ka = encode_keepalive()
        self.assertEqual(encoded_ka, b"\x08\x00")
        self.assertIsNone(parse_ws_message(encoded_ka))

        encoded_req = encode_get_sting_status(5)
        self.assertIsNone(parse_ws_message(encoded_req))
        # Ensure encoded_req matches Message(type=1, request=Request(id=5, type=36))
        expected_req = _encode_varint_field(1, MSG_TYPE_REQUEST) + _encode_bytes_field(
            2,
            _encode_varint_field(1, 5) + _encode_varint_field(2, REQ_TYPE_GET_STING_STATUS),
        )
        self.assertEqual(encoded_req, expected_req)

        sting = _build_sting_bytes(state=2, breathing=1, bpm=31, mode=0)
        resp_ok = _wrap_get_sting_response(sting, req_id=5, status_code=200)
        parsed = parse_ws_message(resp_ok, received_mono=10.0, received_wall=100.0)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.breaths_per_minute, 31)
        self.assertEqual(parsed.session_state, "running")

        # Non-2xx response is ignored
        resp_err = _wrap_get_sting_response(sting, req_id=5, status_code=500)
        self.assertIsNone(parse_ws_message(resp_err))

        # Unrelated push request (PUT_SENSOR_DATA = 11) is ignored
        unrelated = _encode_varint_field(1, MSG_TYPE_REQUEST) + _encode_bytes_field(
            2,
            _encode_varint_field(1, 9) + _encode_varint_field(2, 11),
        )
        self.assertIsNone(parse_ws_message(unrelated))

    def test_alert_modes_and_invalid_values(self) -> None:
        # Field 4 (server_connected) is NOT an alert
        connected_ok = decode_sting_status(
            _build_sting_bytes(state=2, breathing=1, server_connected=True, bpm=29, mode=0),
            received_mono=50.0,
            received_wall=500.0,
        )
        assert connected_ok is not None
        self.assertFalse(connected_ok.is_alert())
        self.assertEqual(connected_ok.alert_level, "green")

        # Yellow mode -> amber dot, not red alert
        yellow = decode_sting_status(
            _build_sting_bytes(state=2, breathing=2, bpm=None, mode=1),
            received_mono=50.0,
            received_wall=500.0,
        )
        assert yellow is not None
        self.assertFalse(yellow.is_alert())
        self.assertEqual(yellow.dot_color(), QColor(245, 158, 11))
        self.assertEqual(yellow.format_badge(51.0, 501.0), "Wiggling")

        # Red alert + no_breathing (even if camera retains a stale non-zero BPM)
        red = decode_sting_status(
            _build_sting_bytes(state=2, breathing=4, bpm=0, mode=2),
            received_mono=50.0,
            received_wall=500.0,
        )
        assert red is not None
        self.assertTrue(red.is_alert())
        self.assertIsNone(red.breaths_per_minute)
        self.assertEqual(red.dot_color(), QColor(239, 68, 68))
        self.assertEqual(red.format_badge(51.0, 501.0), "No motion")

        red_with_bpm = decode_sting_status(
            _build_sting_bytes(state=2, breathing=4, bpm=24, mode=2),
            received_mono=50.0,
            received_wall=500.0,
        )
        assert red_with_bpm is not None
        self.assertTrue(red_with_bpm.is_alert())
        self.assertEqual(red_with_bpm.format_badge(51.0, 501.0), "No motion")

        not_in_bed_with_bpm = decode_sting_status(
            _build_sting_bytes(state=2, breathing=9, bpm=24, mode=0),
            received_mono=50.0,
            received_wall=500.0,
        )
        assert not_in_bed_with_bpm is not None
        self.assertEqual(not_in_bed_with_bpm.format_badge(51.0, 501.0), "")

        # Out-of-range / negative BPM sanitized to None
        for bad_bpm in (0, -5, 151, 2**31 - 1):
            st = decode_sting_status(
                _build_sting_bytes(state=2, breathing=1, bpm=bad_bpm, mode=0),
                received_mono=50.0,
                received_wall=500.0,
            )
            assert st is not None
            self.assertIsNone(st.breaths_per_minute)

        # Unknown enum numbers become None without raising
        unknown = decode_sting_status(
            _build_sting_bytes(state=99, breathing=99, bpm=42, mode=9),
            received_mono=50.0,
            received_wall=500.0,
        )
        assert unknown is not None
        self.assertIsNone(unknown.session_state)
        self.assertIsNone(unknown.breathing)
        self.assertIsNone(unknown.alert_level)
        self.assertEqual(unknown.breaths_per_minute, 42)
        self.assertEqual(unknown.format_badge(51.0, 501.0), "")

        # Malformed/truncated wire frames return None cleanly
        bad_frames = (
            b"",
            b"\x80",
            b"\x08\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01",
            b"\x0b",
        )
        for bad_frame in bad_frames:
            self.assertIsNone(parse_ws_message(bad_frame))
            self.assertIsNone(decode_sting_status(b"\x12\x10abc"))

    def test_staleness_and_non_running_sessions(self) -> None:
        st = BreathingStatus(
            session_state="running",
            breathing="normal",
            breaths_per_minute=34,
            alert_level="green",
            received_mono=100.0,
            received_wall=1000.0,
        )
        self.assertTrue(st.is_active(100.0 + BREATHING_STALE_SEC - 0.1, 1000.0 + 10.0))
        # Expired on monotonic clock
        self.assertFalse(st.is_active(100.0 + BREATHING_STALE_SEC, 1000.0 + 10.0))
        self.assertEqual(st.format_badge(100.0 + BREATHING_STALE_SEC, 1000.0 + 10.0), "")
        # Expired on wall-clock jump (e.g. system suspend)
        self.assertFalse(st.is_active(101.0, 1000.0 + BREATHING_STALE_SEC + 5.0))
        self.assertEqual(st.format_badge(101.0, 1000.0 + BREATHING_STALE_SEC + 5.0), "")

        # Non-running states stay hidden
        for inactive_state in ("off", "initing", "paused", "completed", "aborted", "stale"):
            s = BreathingStatus(
                session_state=inactive_state,
                breathing="normal",
                breaths_per_minute=30,
                alert_level="green",
                received_mono=100.0,
                received_wall=1000.0,
            )
            self.assertFalse(s.is_active(101.0, 1001.0))
            self.assertEqual(s.format_badge(101.0, 1001.0), "")

        # Searching / Monitoring / baby_not_in_bed formatting while running
        self.assertEqual(
            BreathingStatus(
                session_state="running",
                breathing="no_pattern",
                received_mono=100.0,
                received_wall=1000.0,
            ).format_badge(101.0, 1001.0),
            "Searching",
        )
        self.assertEqual(
            BreathingStatus(
                session_state="running",
                breathing="init",
                received_mono=100.0,
                received_wall=1000.0,
            ).format_badge(101.0, 1001.0),
            "Monitoring",
        )
        self.assertEqual(
            BreathingStatus(
                session_state="running",
                breathing="baby_not_in_bed",
                received_mono=100.0,
                received_wall=1000.0,
            ).format_badge(101.0, 1001.0),
            "",
        )

    # ------------------------------------------------------------------ WebSocket monitor
    def test_breathing_monitor_live_websocket_roundtrip(self) -> None:
        self.assertEqual(
            build_camera_ws_url("cam 1", "wss://api.nanit.com/"),
            "wss://api.nanit.com/focus/cameras/cam%201/user_connect",
        )
        self.assertEqual(build_camera_ws_url(""), "")

        server = QWebSocketServer("test-nanit-ws", QWebSocketServer.SslMode.NonSecureMode)
        self.assertTrue(server.listen(QHostAddress.SpecialAddress.LocalHost, 0))
        self.addCleanup(server.close)

        received_frames: list[bytes] = []
        server_sockets: list[QWebSocket] = []
        auth_headers: list[str] = []

        def _on_new_conn() -> None:
            sock = server.nextPendingConnection()
            if sock is None:
                return
            server_sockets.append(sock)
            raw_hdr = sock.request().rawHeader("Authorization")
            auth_headers.append(bytes(raw_hdr.data()).decode())

            def _on_bin(data: QByteArray) -> None:
                raw = bytes(data.data())
                received_frames.append(raw)
                # Reply to GET_STING_STATUS with BPM 31
                if raw == encode_get_sting_status(1):
                    sting = _build_sting_bytes(state=2, breathing=1, bpm=31, mode=0)
                    sock.sendBinaryMessage(QByteArray(_wrap_get_sting_response(sting, req_id=1)))

            sock.binaryMessageReceived.connect(_on_bin)

        server.newConnection.connect(_on_new_conn)

        updates: list[BreathingStatus | None] = []
        monitor = BreathingMonitor(ws_base=f"ws://127.0.0.1:{server.serverPort()}")
        self.addCleanup(monitor.stop)
        monitor.status_updated.connect(updates.append)
        monitor.configure(camera_uid="CAM123", access_token="tok_secret")

        # 1. Handshake sends Bearer token and GET_STING_STATUS, receives BPM 31
        self.assertTrue(_pump_until(lambda: len(updates) >= 1))
        self.assertEqual(auth_headers, ["Bearer tok_secret"])
        self.assertIn(encode_get_sting_status(1), received_frames)
        self.assertIsNotNone(updates[-1])
        assert updates[-1] is not None
        self.assertEqual(updates[-1].breaths_per_minute, 31)

        # 2. Server pushes real captured PUT_STING_STATUS frame (BPM 43)
        server_sockets[0].sendBinaryMessage(
            QByteArray(_wrap_put_sting_request(_CAPTURED_STING_FRAME))
        )

        def _got_bpm_43() -> bool:
            return (
                len(updates) >= 2
                and updates[-1] is not None
                and updates[-1].breaths_per_minute == 43
            )

        self.assertTrue(_pump_until(_got_bpm_43))

        # 3. Server pushes COMPLETED session -> monitor emits None
        done_frame = _wrap_put_sting_request(_build_sting_bytes(state=6, breathing=1, bpm=43))
        server_sockets[0].sendBinaryMessage(QByteArray(done_frame))
        self.assertTrue(_pump_until(lambda: updates[-1] is None))

        # 4. Active session pushed again, then staleness expires -> clears status & emits None
        server_sockets[0].sendBinaryMessage(
            QByteArray(_wrap_put_sting_request(_CAPTURED_STING_FRAME))
        )
        self.assertTrue(_pump_until(lambda: updates[-1] is not None))
        monitor._latest_status = BreathingStatus(
            session_state="running",
            breathing="normal",
            breaths_per_minute=43,
            alert_level="green",
            received_mono=time.monotonic() - BREATHING_STALE_SEC - 1.0,
            received_wall=time.time() - BREATHING_STALE_SEC - 1.0,
        )
        monitor._check_staleness()
        self.assertIsNone(updates[-1])

        # 5. Liveness timeout on half-open silent socket triggers teardown & reconnect
        monitor._last_rx_mono = time.monotonic() - LIVENESS_TIMEOUT_SEC - 1.0
        monitor._on_keepalive_tick()
        self.assertFalse(monitor._connected)
        self.assertTrue(monitor._reconnect_timer.isActive())

        # 6. reconnect_now() opens a fresh connection immediately
        prev_conns = len(server_sockets)
        monitor.reconnect_now()
        self.assertTrue(
            _pump_until(lambda: len(server_sockets) > prev_conns and monitor._connected)
        )

        # 7. Socket drops -> clears status & schedules reconnect
        server_sockets[-1].close()
        self.assertTrue(_pump_until(lambda: not monitor._connected))
        self.assertTrue(monitor._reconnect_timer.isActive())

    def test_breathing_monitor_http_401_403_auth_refresh_and_inflight_token_update(self) -> None:
        # Raw TCP server returning realistic HTTP 401/403 handshake rejections to Qt6 QWebSocket
        for response_bytes in (
            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n",
            (
                b"HTTP/1.1 401 Unauthorized\r\n"
                b"WWW-Authenticate: Bearer\r\n"
                b"Content-Length: 0\r\n\r\n"
            ),
            b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n",
        ):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            srv.settimeout(0.05)
            port = srv.getsockname()[1]
            stop_evt = threading.Event()
            seen_requests: list[bytes] = []

            def _serve(
                sock_srv: socket.socket = srv,
                resp: bytes = response_bytes,
                evt: threading.Event = stop_evt,
                reqs: list[bytes] = seen_requests,
            ) -> None:
                while not evt.is_set():
                    try:
                        conn, _ = sock_srv.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    with conn:
                        conn.settimeout(1.0)
                        try:
                            data = conn.recv(4096)
                            if data:
                                reqs.append(data)
                            conn.sendall(resp)
                        except OSError:
                            pass

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            try:
                refresh_calls = 0

                def _on_refresh() -> None:
                    nonlocal refresh_calls
                    refresh_calls += 1

                monitor = BreathingMonitor(ws_base=f"ws://127.0.0.1:{port}")
                monitor.auth_refresh_needed.connect(_on_refresh)
                monitor.configure(camera_uid="CAM1", access_token="expired_tok")
                self.assertTrue(_pump_until(lambda: refresh_calls == 1, timeout_sec=2.0))

                # Second auth error within cooldown is suppressed (no redundant refresh)
                prev_req_count = len(seen_requests)
                monitor._reconnect_timer.stop()
                monitor._open_socket()
                self.assertTrue(
                    _pump_until(lambda: len(seen_requests) > prev_req_count, timeout_sec=2.0)
                )
                self.assertTrue(_pump_until(lambda: monitor._ws is None, timeout_sec=2.0))
                self.assertEqual(refresh_calls, 1)

                # Once cooldown elapses, auth_refresh_needed emits again
                monitor._last_auth_refresh_mono = time.monotonic() - AUTH_REFRESH_COOLDOWN_SEC - 1.0
                monitor._reconnect_timer.stop()
                monitor._open_socket()
                self.assertTrue(_pump_until(lambda: refresh_calls == 2, timeout_sec=2.0))

                # update_access_token() aborts even an in-flight handshake and sends the new token
                monitor._reconnect_timer.stop()
                monitor._open_socket()
                self.assertIsNotNone(monitor._ws)
                monitor.update_access_token("fresh_tok")
                self.assertTrue(
                    _pump_until(
                        lambda: any(b"Bearer fresh_tok" in req for req in seen_requests),
                        timeout_sec=2.0,
                    )
                )
                monitor.stop()
            finally:
                stop_evt.set()
                srv.close()
                t.join(timeout=1.0)

        # Hung handshake timeout cleans up and schedules reconnect
        hang_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        hang_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        hang_srv.bind(("127.0.0.1", 0))
        hang_srv.listen(2)
        hang_port = hang_srv.getsockname()[1]
        self.addCleanup(hang_srv.close)

        monitor = BreathingMonitor(ws_base=f"ws://127.0.0.1:{hang_port}")
        self.addCleanup(monitor.stop)
        monitor._handshake_timer.setInterval(80)
        monitor.configure(camera_uid="CAM_HANG", access_token="tok")
        self.assertTrue(_pump_until(lambda: monitor._reconnect_timer.isActive(), timeout_sec=2.0))
        self.assertIsNone(monitor._ws)

    # ------------------------------------------------------------------ /babies + SleepPoller
    def test_parse_babies_info_and_camera_uid_signal(self) -> None:
        payload = json.dumps(
            {
                "babies": [
                    {"uid": "b1", "name": "Leo", "camera_uid": "N123CAM"},
                    {"uid": "b2", "name": "Maya", "camera": {"uid": "NESTEDCAM"}},
                    {"uid": "b3", "name": "NoCam"},
                ]
            }
        )
        info = parse_babies_info(payload)
        self.assertEqual(
            info,
            [
                BabyInfo(uid="b1", name="Leo", camera_uid="N123CAM"),
                BabyInfo(uid="b2", name="Maya", camera_uid="NESTEDCAM"),
                BabyInfo(uid="b3", name="NoCam", camera_uid=""),
            ],
        )

        # Local HTTP server serving /babies, /events, and /tokens/refresh
        state: dict[str, Any] = {
            "refresh_calls": 0,
            "events_calls": 0,
            "babies_status": 200,
            "release_babies": threading.Event(),
            "babies_started": threading.Event(),
            "release_events": threading.Event(),
            "events_started": threading.Event(),
        }
        state["release_babies"].set()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _write_json(self, status: int, body: bytes) -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self) -> None:
                if self.path == "/babies":
                    state["babies_started"].set()
                    state["release_babies"].wait(timeout=2.0)
                    status = int(state["babies_status"])
                    body = payload.encode("utf-8") if status == 200 else b"{}"
                    self._write_json(status, body)
                    return
                if self.path.startswith("/babies/b1/events"):
                    state["events_calls"] += 1
                    state["events_started"].set()
                    state["release_events"].wait(timeout=2.0)
                    body = json.dumps({"events": []}).encode("utf-8")
                    self._write_json(200, body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if self.path == "/tokens/refresh":
                    state["refresh_calls"] += 1
                    length = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(length)
                    body = json.dumps(
                        {"access_token": "tok_v2", "refresh_token": "ref_v2"}
                    ).encode("utf-8")
                    self._write_json(200, body)
                    return
                self.send_response(404)
                self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        poller = SleepPoller(base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        cam_uids: list[str] = []
        tokens: list[tuple[str, str]] = []
        babies_failures: list[bool] = []
        poller.camera_uid_resolved.connect(cam_uids.append)
        poller.tokens_updated.connect(lambda a, r: tokens.append((a, r)))
        poller.babies_lookup_failed.connect(lambda: babies_failures.append(True))

        # Transient /babies failure emits babies_lookup_failed
        state["babies_status"] = 503
        poller.fetch_baby_name_once(
            access_token="tok_v1",
            refresh_token="ref_v1",
            baby_uid="b1",
            need_camera_uid=True,
        )
        self.assertTrue(_pump_until(lambda: len(babies_failures) == 1))

        # Subsequent /babies 200 resolves camera_uid
        state["babies_status"] = 200
        poller.fetch_baby_name_once(
            access_token="tok_v1",
            refresh_token="ref_v1",
            baby_uid="b1",
            need_camera_uid=True,
        )
        self.assertTrue(_pump_until(lambda: cam_uids == ["N123CAM"]))
        self.assertFalse(poller._timer.isActive())

        # Single-owner token refresh when periodic sleep polling is inactive
        poller.request_token_refresh(access_token="tok_v1", refresh_token="ref_v1")
        self.assertTrue(_pump_until(lambda: tokens == [("tok_v2", "ref_v2")]))
        self.assertEqual(state["refresh_calls"], 1)
        self.assertFalse(poller._timer.isActive())

        # Queued token refresh during one-shot /babies does NOT start /events polling
        tokens.clear()
        state["babies_started"].clear()
        state["release_babies"].clear()
        poller.fetch_baby_name_once(
            access_token="tok_v1",
            refresh_token="ref_v1",
            baby_uid="b1",
            need_camera_uid=True,
        )
        self.assertTrue(_pump_until(lambda: state["babies_started"].is_set()))
        poller.request_token_refresh(access_token="tok_v1", refresh_token="ref_v1")
        self.assertTrue(poller._pending_token_refresh)
        state["release_babies"].set()
        self.assertTrue(_pump_until(lambda: tokens == [("tok_v2", "ref_v2")]))
        self.assertEqual(state["events_calls"], 0)
        self.assertFalse(poller._timer.isActive())

        # Pending token refresh queued while /events is in flight still runs after 200 reply
        tokens.clear()
        poller.configure(
            access_token="tok_v2",
            refresh_token="ref_v2",
            baby_uid="b1",
            need_baby_name=False,
            need_camera_uid=False,
        )
        self.assertTrue(_pump_until(lambda: state["events_started"].is_set()))
        poller.request_token_refresh()
        self.assertTrue(poller._pending_token_refresh)
        state["release_events"].set()
        self.assertTrue(_pump_until(lambda: tokens == [("tok_v2", "ref_v2")]))
        self.assertEqual(state["refresh_calls"], 3)
        poller.stop()

    # ------------------------------------------------------------------ Config, Canvas, Window
    def test_config_roundtrip_breathing_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = AppConfig(show_breathing=False, nanit_camera_uid="CAM_XYZ")
            cfg.save(cfg_path)
            loaded = AppConfig.load(cfg_path)
            self.assertFalse(loaded.show_breathing)
            self.assertEqual(loaded.nanit_camera_uid, "CAM_XYZ")

    def test_canvas_paints_breathing_badge_in_normal_alert_and_narrow_layouts(self) -> None:
        canvas = VideoCanvas()
        self.addCleanup(canvas.close)
        frame = QImage(320, 180, QImage.Format.Format_RGB32)
        frame.fill(QColor(20, 24, 30))
        canvas.set_frame(frame)
        canvas.set_status("", warning=False, live=True)
        canvas.set_sensor_text("69.1°F · 48%")
        canvas.set_baby_name("Leo")
        canvas.set_sleep_badge("Asleep 42m", QColor(129, 140, 248))
        canvas.set_activity_badges("now", "2m")

        for size in ((440, 280), (200, 140)):
            canvas.resize(*size)
            canvas.set_breathing_badge("32 bpm", QColor(34, 197, 94), alert=False)
            self.assertFalse(canvas.grab().isNull())
            canvas.set_breathing_badge("No motion", QColor(239, 68, 68), alert=True)
            self.assertFalse(canvas.grab().isNull())

        # Also test with sleep badge hidden
        canvas.set_sleep_badge("")
        canvas.resize(440, 280)
        canvas.set_breathing_badge("32 bpm", QColor(34, 197, 94), alert=False)
        self.assertFalse(canvas.grab().isNull())

    def test_window_demo_and_live_breathing_wiring(self) -> None:
        # 1. Demo mode shows 28 bpm badge when show_breathing=True, hides when toggled off
        demo_cfg = AppConfig(demo_mode=True, show_breathing=True)
        win_demo = NanitPipWindow(demo_cfg)
        self.addCleanup(win_demo.close)
        self.assertEqual(win_demo._canvas._breathing_text, "28 bpm")
        win_demo._set_show_breathing(False)
        self.assertEqual(win_demo._canvas._breathing_text, "")
        win_demo._set_show_breathing(True)
        self.assertEqual(win_demo._canvas._breathing_text, "28 bpm")

        # 2. Live mode resolves camera_uid -> configures BreathingMonitor & clears on auth_expired
        live_cfg = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/b1",
            demo_mode=False,
            show_sensors=False,
            show_sleep_status=False,
            show_activity_indicators=False,
            show_baby_name=False,
            show_breathing=True,
            nanit_access_token="tok_live",
            nanit_refresh_token="ref_live",
            nanit_camera_uid="",
        )
        with (
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
            mock.patch("nanit_pip.app.SleepPoller.fetch_baby_name_once") as fetch_once,
            mock.patch("nanit_pip.app.BreathingMonitor.configure") as bm_cfg,
            mock.patch("nanit_pip.app.BreathingMonitor.stop") as bm_stop,
        ):
            win = NanitPipWindow(live_cfg)
            self.addCleanup(win.close)
            self.assertEqual(fetch_once.call_count, 1)
            self.assertTrue(fetch_once.call_args.kwargs["need_camera_uid"])
            self.assertEqual(bm_cfg.call_count, 0)

            win._on_nanit_camera_uid_resolved("CAM_99")
            self.assertEqual(win._config.nanit_camera_uid, "CAM_99")
            bm_cfg.assert_called_once_with(camera_uid="CAM_99", access_token="tok_live")

            # Resolving a DIFFERENT camera_uid while active reconfigures BreathingMonitor
            with (
                mock.patch("nanit_pip.app.BreathingMonitor.is_active_session", return_value=True),
                mock.patch("nanit_pip.app.BreathingMonitor.camera_uid", return_value="CAM_99"),
            ):
                win._on_nanit_camera_uid_resolved("CAM_NEW")
            self.assertEqual(win._config.nanit_camera_uid, "CAM_NEW")
            self.assertEqual(bm_cfg.call_count, 2)
            bm_cfg.assert_called_with(camera_uid="CAM_NEW", access_token="tok_live")

            # Live status updates overlay
            now_m = time.monotonic()
            now_w = time.time()
            win._on_breathing_status(
                BreathingStatus(
                    session_state="running",
                    breathing="normal",
                    breaths_per_minute=36,
                    alert_level="green",
                    received_mono=now_m,
                    received_wall=now_w,
                )
            )
            self.assertEqual(win._canvas._breathing_text, "36 bpm")

            # Auth refresh request delegates even when refresh token is empty
            win._config.nanit_refresh_token = ""
            with mock.patch("nanit_pip.app.SleepPoller.request_token_refresh") as req_ref:
                win._on_breathing_auth_refresh_needed()
            req_ref.assert_called_once_with(access_token="tok_live", refresh_token="")
            win._config.nanit_refresh_token = "ref_live"

            # Switching stream URL to a different baby in Settings clears nanit_camera_uid
            def _switch_baby(target_cfg: AppConfig) -> None:
                target_cfg.stream_url = "rtmp://192.168.1.50:1935/local/b2"

            with (
                mock.patch("nanit_pip.app.SettingsDialog.exec", return_value=1),
                mock.patch(
                    "nanit_pip.app.SettingsDialog.apply_to_config",
                    side_effect=_switch_baby,
                ),
            ):
                win.open_settings()
            self.assertEqual(win._config.nanit_camera_uid, "")

            # Toggling sleep status off in Settings only fetches /babies once (no duplicate)
            fetch_once.reset_mock()
            win._config.show_sleep_status = True
            win._sleep_poller_active = True

            def _disable_sleep(target_cfg: AppConfig) -> None:
                target_cfg.show_sleep_status = False

            with (
                mock.patch("nanit_pip.app.SettingsDialog.exec", return_value=1),
                mock.patch(
                    "nanit_pip.app.SettingsDialog.apply_to_config",
                    side_effect=_disable_sleep,
                ),
            ):
                win.open_settings()
            self.assertEqual(fetch_once.call_count, 1)

            # Transient /babies failure arms retry timer, and retry calls fetch_baby_name_once
            win._on_nanit_babies_lookup_failed()
            self.assertTrue(win._camera_lookup_retry_timer.isActive())
            fetch_once.reset_mock()
            win._on_camera_lookup_retry()
            self.assertEqual(fetch_once.call_count, 1)

            # Wall-clock jump arms resume timer even when sleep polling is off & camera unresolved
            win._resume_poll_timer.stop()
            win._last_overlay_tick_wall_ts = time.time() - 120.0
            win._on_overlay_tick()
            self.assertTrue(win._resume_poll_timer.isActive())
            fetch_once.reset_mock()
            win._on_resume_poll_timeout()
            self.assertEqual(fetch_once.call_count, 1)

            # Active sleep poller with unresolved camera_uid passes retry_babies=True on resume
            win._sleep_poller_active = True
            with mock.patch("nanit_pip.app.SleepPoller.poll_now") as poll_now:
                win._on_resume_poll_timeout()
            poll_now.assert_called_once_with(retry_babies=True)
            win._sleep_poller_active = False

            # Auth expiration stops BreathingMonitor and clears badge
            win._on_nanit_auth_expired("expired")
            self.assertGreaterEqual(bm_stop.call_count, 1)
            self.assertFalse(win._camera_lookup_retry_timer.isActive())
            self.assertEqual(win._canvas._breathing_text, "")

    def test_settings_dialog_show_breathing_toggle(self) -> None:
        cfg = AppConfig(show_breathing=True, nanit_camera_uid="CAM_1")
        dlg = SettingsDialog(cfg)
        self.addCleanup(dlg.close)
        self.assertTrue(dlg.show_breathing_cb.isChecked())
        dlg.show_breathing_cb.setChecked(False)
        dlg.apply_to_config(cfg)
        self.assertFalse(cfg.show_breathing)
        self.assertEqual(cfg.nanit_camera_uid, "CAM_1")


if __name__ == "__main__":
    unittest.main()
