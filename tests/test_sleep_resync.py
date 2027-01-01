"""Tests for SleepPoller gap/suspend resync, periodic reconciliation, and resume handling."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from nanit_pip.app import WALL_CLOCK_JUMP_SEC, NanitPipWindow
from nanit_pip.config import AppConfig
from nanit_pip.sleep import (
    FEED_RESYNC_GAP_SEC,
    FULL_RESYNC_INTERVAL_SEC,
    INITIAL_EVENTS_LIMIT,
    MAX_FAST_RESYNC_RETRIES,
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_ATTENDED,
    SLEEP_STATE_AWAKE,
    SLEEP_STATE_OUT_OF_BED,
    STALE_REPLY_AGE_SEC,
    SleepEvent,
    SleepPoller,
    SleepStatus,
)


class SleepResyncTests(unittest.TestCase):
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

    def _wait_until(self, predicate: Any, timeout_sec: float = 3.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            self._app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for async QtNetwork event")

    def test_suspend_gap_triggers_full_events_resync_even_after_token_refresh(self) -> None:
        now_ts = int(time.time())
        t_put = now_ts - int(9.9 * 3600)
        t_removed = t_put + 126
        t_woke = now_ts - int(2.2 * 3600)
        t_asleep = now_ts - 107 * 60

        state: dict[str, Any] = {
            "events": [
                {"uid": "e_put", "key": "PUT_TO_SLEEP", "time": t_put},
            ],
            "feed": [],
            "require_v2": False,
            "requests": [],
            "events_status": 200,
            "events_raw": None,
            "feed_status": 200,
        }

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_raw(self, code: int, raw: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                self._send_raw(code, json.dumps(body).encode("utf-8"))

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                state["requests"].append(("POST", self.path))
                if self.path == "/tokens/refresh":
                    self._send_json(
                        200,
                        {"access_token": "access_v2", "refresh_token": "refresh_v2"},
                    )
                    return
                self._send_json(404, {"error": "Not found"})

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                path = self.path.split("?", 1)[0]
                state["requests"].append(("GET", path))
                if state["require_v2"] and auth != "access_v2":
                    self._send_json(401, {"error": "Token expired"})
                    return
                if path == "/babies/baby_1/events/last":
                    self._send_json(404, {"error": "Not found"})
                    return
                if path == "/babies/baby_1/events":
                    if state["events_raw"] is not None:
                        self._send_raw(200, state["events_raw"])
                        return
                    if state["events_status"] != 200:
                        self._send_json(state["events_status"], {"error": "Transient error"})
                        return
                    self._send_json(200, {"events": state["events"]})
                    return
                if self.path.startswith("/babies/baby_1/feed"):
                    if state["feed_status"] != 200:
                        self._send_json(state["feed_status"], {"error": "Transient feed error"})
                        return
                    self._send_json(200, {"feed": state["feed"]})
                    return
                self._send_json(404, {"error": "Not found"})

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        poller.status_updated.connect(statuses.append)

        # 1. Initial sync hits /events (then /events/last) and logs PUT_TO_SLEEP from last night
        poller.configure(access_token="access_v1", refresh_token="refresh_v1", baby_uid="baby_1")
        self._wait_until(lambda: len(statuses) == 1)
        self.assertEqual(
            state["requests"],
            [("GET", "/babies/baby_1/events"), ("GET", "/babies/baby_1/events/last")],
        )
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].event_uid, "e_put")

        # 2. Normal subsequent poll within gap threshold still uses lightweight /feed
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 2)
        self.assertEqual(
            state["requests"][-2:],
            [("GET", "/babies/baby_1/feed"), ("GET", "/babies/baby_1/events/last")],
        )

        # 2b. A pre-suspend in-flight /feed failing on resume schedules a fast resync retry
        state["feed_status"] = 503
        poller._poll_once()
        self.assertEqual(poller._active_kind, "feed")
        poller._last_sync_wall_ts = time.time() - 9.5 * 3600.0
        self._wait_until(lambda: poller._active_reply is None)
        self.assertTrue(poller._resync_retry_timer.isActive())
        self.assertEqual(poller._fast_resync_retries, 1)
        state["feed_status"] = 200
        poller._fast_resync_retries = 0
        poller._resync_retry_timer.stop()

        # 3. Simulate overnight suspend (> FEED_RESYNC_GAP_SEC), expired access token,
        #    and overnight events older than 1h so /feed returns [].
        state["events"] = [
            {"uid": "e_put", "key": "PUT_TO_SLEEP", "time": t_put},
            {"uid": "e_rem", "key": "REMOVED_ASLEEP", "time": t_removed},
            {"uid": "e_woke", "key": "WOKE_UP", "time": t_woke},
            {"uid": "e_asleep", "key": "FELL_ASLEEP", "time": t_asleep},
        ]
        state["feed"] = []
        state["require_v2"] = True
        state["events_status"] = 503
        poller._last_sync_wall_ts = time.time() - 9.5 * 3600.0
        reqs_before = len(state["requests"])

        # First post-resume poll refreshes token then fails with 503 -> arms bounded fast retry
        poller._poll_once()
        self._wait_until(
            lambda: len(state["requests"]) >= reqs_before + 3 and poller._active_reply is None
        )
        self.assertEqual(
            state["requests"][reqs_before:],
            [
                ("GET", "/babies/baby_1/events"),
                ("POST", "/tokens/refresh"),
                ("GET", "/babies/baby_1/events"),
            ],
        )
        self.assertEqual(len(statuses), 2)
        self.assertTrue(poller._resync_retry_timer.isActive())
        self.assertEqual(poller._fast_resync_retries, 1)

        # Dispatching a new poll cancels any previously armed retry timer before hitting a
        # non-re-arming path (unparseable HTTP 200 body), leaving the timer inactive.
        state["events_raw"] = b"not-json"
        poller._poll_once()
        self.assertFalse(poller._resync_retry_timer.isActive())
        self._wait_until(lambda: poller._active_reply is None)
        self.assertFalse(poller._resync_retry_timer.isActive())
        state["events_raw"] = None

        # Bounded fast retries stop arming once MAX_FAST_RESYNC_RETRIES is reached without
        # needing manual timer stops between polls.
        for _ in range(MAX_FAST_RESYNC_RETRIES):
            poller._poll_once()
            self.assertFalse(poller._resync_retry_timer.isActive())
            self._wait_until(lambda: poller._active_reply is None)
        self.assertEqual(poller._fast_resync_retries, MAX_FAST_RESYNC_RETRIES)
        self.assertFalse(poller._resync_retry_timer.isActive())

        # A subsequent wake cycle (poll_now) gets a fresh fast-retry budget
        poller.poll_now()
        self._wait_until(lambda: poller._active_reply is None)
        self.assertEqual(poller._fast_resync_retries, 1)
        self.assertTrue(poller._resync_retry_timer.isActive())

        # Next poll recovers: still fetches /events (not /feed) and updates to 1h 47m asleep
        state["events_status"] = 200
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 3)
        self.assertEqual(
            state["requests"][-2:],
            [("GET", "/babies/baby_1/events"), ("GET", "/babies/baby_1/events/last")],
        )
        self.assertEqual(poller._fast_resync_retries, 0)
        self.assertFalse(poller._resync_retry_timer.isActive())
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ASLEEP)
        self.assertEqual(statuses[-1].event_uid, "e_asleep")
        self.assertEqual(statuses[-1].format_badge(now_ts=float(now_ts)), "Asleep 1h 47m")

    def test_unbridged_gap_truncation_and_boundary_cases(self) -> None:
        now_ts = int(time.time())
        t_old_sleep = now_ts - 10 * 3600
        motion_flood = [
            {"uid": f"m_{i}", "key": "MOTION", "time": now_ts - 3600 + i * 30}
            for i in range(INITIAL_EVENTS_LIMIT)
        ]

        state: dict[str, Any] = {
            "events": [{"uid": "e_old", "key": "PUT_TO_SLEEP", "time": t_old_sleep}],
            "paths": [],
        }

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                state["paths"].append(path)
                if path.endswith("/events"):
                    self._send_json(200, {"events": state["events"]})
                    return
                self._send_json(404, {"error": "Not found"})

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        poller.status_updated.connect(statuses.append)

        poller.configure(access_token="tok", refresh_token="ref", baby_uid="baby_1")
        self._wait_until(lambda: len(statuses) == 1)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].event_uid, "e_old")

        # 1. Normal periodic full resync (no polling gap) with 100 MOTION events keeps prior anchor
        state["events"] = motion_flood
        poller._last_sync_wall_ts = float(now_ts - 60)
        poller._last_full_events_wall_ts = float(now_ts) - FULL_RESYNC_INTERVAL_SEC - 10.0
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 2)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].event_uid, "e_old")

        # 2. Gap resync with < INITIAL_EVENTS_LIMIT rows is not truncated -> preserves prior anchor
        state["events"] = motion_flood[:-1]
        poller._last_sync_wall_ts = float(now_ts - 8 * 3600)
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 3)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].event_uid, "e_old")

        # 3. Gap resync with 100 rows whose oldest raw row is hidden/obsolete and <= prev_sync_ts
        #    still bridges prev_sync_ts -> preserves prior anchor.
        bridged_with_hidden_oldest = [
            {
                "uid": "m_bridge",
                "key": "MOTION",
                "time": now_ts - 9 * 3600,
                "is_hidden": True,
            },
            *motion_flood[1:],
        ]
        state["events"] = bridged_with_hidden_oldest
        poller._last_sync_wall_ts = float(now_ts - 8 * 3600)
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 4)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].event_uid, "e_old")

        # 4. Gap resync where all 100 raw rows are newer than prev_sync_ts drops stale pre-gap log
        state["events"] = motion_flood
        poller._last_sync_wall_ts = float(now_ts - 8 * 3600)
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 5)
        self.assertIsNone(statuses[-1])
        self.assertEqual(poller._sleep_log, {})

    def test_backward_clock_jump_periodic_resync_and_buffered_response(self) -> None:
        now_ts = int(time.time())
        t_asleep = now_ts - 5400  # 1.5h ago
        t_withdrawn = now_ts - 4200  # 70m ago (outside 1h /feed lookback)

        state: dict[str, Any] = {
            "events": [
                {"uid": "e_asleep", "key": "FELL_ASLEEP", "time": t_asleep},
                {"uid": "e_woke", "key": "WOKE_UP", "time": t_withdrawn},
            ],
            "feed": [],
            "paths": [],
        }

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                state["paths"].append(path)
                if path.endswith("/events"):
                    self._send_json(200, {"events": state["events"]})
                    return
                if path.endswith("/feed"):
                    self._send_json(200, {"feed": state["feed"]})
                    return
                self._send_json(404, {"error": "Not found"})

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        poller.status_updated.connect(statuses.append)

        poller.configure(access_token="tok", refresh_token="ref", baby_uid="baby_1")
        self._wait_until(lambda: len(statuses) == 1)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_AWAKE)

        # 1. Backward wall-clock jump triggers full /events resync
        poller._last_sync_wall_ts = time.time() + 120.0
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 2)
        self.assertEqual(
            state["paths"][-2:],
            ["/babies/baby_1/events", "/babies/baby_1/events/last"],
        )

        # 2. Periodic full resync reconciles an event withdrawn > 1h ago
        state["events"] = [
            {"uid": "e_asleep", "key": "FELL_ASLEEP", "time": t_asleep},
        ]
        poller._last_sync_wall_ts = time.time() - 60.0
        poller._last_full_events_wall_ts = time.time() - FULL_RESYNC_INTERVAL_SEC - 10.0
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 3)
        self.assertEqual(
            state["paths"][-2:],
            ["/babies/baby_1/events", "/babies/baby_1/events/last"],
        )
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ASLEEP)
        self.assertEqual(statuses[-1].event_uid, "e_asleep")

        # 3. A buffered pre-suspend /feed reply records its request start time, so next poll resyncs
        pre_suspend_ts = time.time() - FEED_RESYNC_GAP_SEC - 300.0
        poller._poll_once()
        self.assertEqual(poller._active_kind, "feed")
        poller._active_started_wall_ts = pre_suspend_ts
        self._wait_until(lambda: len(statuses) == 4)
        self.assertEqual(
            state["paths"][-2:],
            ["/babies/baby_1/feed", "/babies/baby_1/events/last"],
        )
        self.assertEqual(poller._last_sync_wall_ts, pre_suspend_ts)

        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 5)
        self.assertEqual(
            state["paths"][-2:],
            ["/babies/baby_1/events", "/babies/baby_1/events/last"],
        )

    def test_stale_inflight_reply_is_aborted_on_wall_and_monotonic_age(self) -> None:
        now_ts = int(time.time())
        feed_started = threading.Event()
        release_feed = threading.Event()
        paths: list[str] = []

        class _SlowFeedHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                paths.append(path)
                if path.endswith("/events"):
                    self._send_json(
                        200,
                        {"events": [{"uid": "e1", "key": "FELL_ASLEEP", "time": now_ts - 600}]},
                    )
                    return
                if path.endswith("/feed"):
                    feed_started.set()
                    release_feed.wait(timeout=3.0)
                    self._send_json(200, {"feed": []})
                    return
                self._send_json(404, {"error": "Not found"})

        server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowFeedHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release_feed.set)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        poller.status_updated.connect(statuses.append)

        poller.configure(access_token="tok", refresh_token="ref", baby_uid="baby_1")
        self._wait_until(lambda: len(statuses) == 1)

        # Start slow /feed request
        poller._poll_once()
        self.assertTrue(feed_started.wait(timeout=2.0))
        in_flight = poller._active_reply
        self.assertIsNotNone(in_flight)

        # Fresh in-flight reply is NOT aborted and does NOT reset the periodic timer
        with mock.patch.object(poller._timer, "start") as timer_start:
            poller.poll_now()
            timer_start.assert_not_called()
        self.assertIs(poller._active_reply, in_flight)

        # 1. Wall-clock age past STALE_REPLY_AGE_SEC (OS suspended mid-request) -> aborted
        poller._active_started_wall_ts = time.time() - STALE_REPLY_AGE_SEC - 10.0
        poller._last_sync_wall_ts = time.time() - FEED_RESYNC_GAP_SEC - 10.0
        with mock.patch.object(poller._timer, "start") as timer_start:
            poller.poll_now()
            timer_start.assert_called_once_with()
        self.assertIsNot(poller._active_reply, in_flight)
        self._wait_until(lambda: len(statuses) == 2 and poller._active_reply is None)
        self.assertEqual(paths[-2:], ["/babies/baby_1/events", "/babies/baby_1/events/last"])

        # 2. Monotonic age past STALE_REPLY_AGE_SEC (even with fresh wall ts) -> aborted
        feed_started.clear()
        poller._poll_once()
        self.assertTrue(feed_started.wait(timeout=2.0))
        in_flight2 = poller._active_reply
        self.assertIsNotNone(in_flight2)
        poller._active_started_wall_ts = time.time()
        poller._active_started_mono = time.monotonic() - STALE_REPLY_AGE_SEC - 10.0
        poller._last_sync_wall_ts = time.time() - FEED_RESYNC_GAP_SEC - 10.0
        poller.poll_now()
        self.assertIsNot(poller._active_reply, in_flight2)
        self._wait_until(lambda: len(statuses) == 3 and poller._active_reply is None)
        self.assertEqual(paths[-2:], ["/babies/baby_1/events", "/babies/baby_1/events/last"])

        release_feed.set()

    def test_poll_now_retry_helpers_auth_expiry_and_window_resume_trigger(self) -> None:
        # 1. poll_now() and _on_resync_retry_timeout() are no-ops when inactive
        poller = SleepPoller(interval_ms=60_000, base_url="http://127.0.0.1:1")
        self.addCleanup(poller.stop)
        with mock.patch.object(poller, "_poll_once") as poll_mock:
            poller.poll_now()
            poller._on_resync_retry_timeout()
            poll_mock.assert_not_called()

        # When timer is active, _on_resync_retry_timeout() triggers _poll_once() and
        # _record_transient_refresh_failure() arms bounded fast retries while resync is needed.
        poller._timer.start()
        with mock.patch.object(poller, "_poll_once") as poll_mock:
            poller._on_resync_retry_timeout()
            poll_mock.assert_called_once_with()

        poller._did_initial_events_fetch = False
        poller._fast_resync_retries = 0
        poller._record_transient_refresh_failure()
        self.assertTrue(poller._resync_retry_timer.isActive())
        self.assertEqual(poller._fast_resync_retries, 1)
        poller.stop()

        # Switching baby_uid via fetch_baby_name_once() resets cached timeline state
        poller._baby_uid = "baby_a"
        poller._sleep_log = {
            "e1": SleepEvent(uid="e1", key="FELL_ASLEEP", detail_key="FELL_ASLEEP", timestamp=100.0)
        }
        poller._did_initial_events_fetch = True
        poller._last_sync_wall_ts = 1234.0
        poller._last_full_events_wall_ts = 1234.0
        with mock.patch.object(poller, "_poll_once") as poll_mock:
            poller.fetch_baby_name_once(access_token="tok", refresh_token="ref", baby_uid="baby_b")
            self.assertEqual(poll_mock.call_count, 1)
            self.assertEqual(poller._sleep_log, {})
            self.assertFalse(poller._did_initial_events_fetch)
            self.assertIsNone(poller._last_sync_wall_ts)
            self.assertIsNone(poller._last_full_events_wall_ts)
            # poll_now() remains a no-op in name-only mode (timer inactive)
            poller.poll_now()
            self.assertEqual(poll_mock.call_count, 1)

        # Auth expiration resets non-empty cached timeline and sync timestamps
        poller._sleep_log = {
            "e2": SleepEvent(uid="e2", key="WOKE_UP", detail_key="WOKE_UP", timestamp=200.0)
        }
        poller._did_initial_events_fetch = True
        poller._last_sync_wall_ts = 1234.0
        poller._last_full_events_wall_ts = 1234.0
        poller._handle_auth_expired("expired")
        self.assertEqual(poller._sleep_log, {})
        self.assertFalse(poller._did_initial_events_fetch)
        self.assertIsNone(poller._last_sync_wall_ts)
        self.assertIsNone(poller._last_full_events_wall_ts)

        # 2. NanitPipWindow schedules resume poll on forward or backward wall-clock jump,
        #    and overnight resync motion/sound events do not trigger a false border pulse.
        cfg = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/baby_1",
            demo_mode=False,
            show_sensors=False,
            show_sleep_status=True,
            show_activity_indicators=True,
            nanit_access_token="tok_a",
            nanit_refresh_token="tok_r",
        )
        with (
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
            mock.patch("nanit_pip.app.ActivityPoller.configure"),
            mock.patch("nanit_pip.app.SleepPoller.configure"),
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            self.assertTrue(win._sleep_poller_active)

            # Seed cloud activity, then deliver old overnight resync motion/sound -> no false pulse
            now = time.time()
            win._on_cloud_activity_events(None, None)
            win._on_cloud_activity_events(now - 7200.0, now - 5400.0)
            self.assertIsNone(win._canvas._pulse_color)

            # Normal 15s tick does NOT arm resume timer
            win._last_overlay_tick_wall_ts = time.time() - 15.0
            win._on_overlay_tick()
            self.assertFalse(win._resume_poll_timer.isActive())

            # Forward wall-clock jump (suspend/resume) arms resume timer
            win._last_overlay_tick_wall_ts = time.time() - (WALL_CLOCK_JUMP_SEC + 300.0)
            win._on_overlay_tick()
            self.assertTrue(win._resume_poll_timer.isActive())

            # Timeout invokes SleepPoller.poll_now()
            with mock.patch.object(win._sleep_poller, "poll_now") as poll_now:
                win._on_resume_poll_timeout()
                poll_now.assert_called_once()

            # Backward wall-clock jump (even a 30s backward step: elapsed_wall < 0) arms timer
            win._resume_poll_timer.stop()
            win._last_overlay_tick_wall_ts = time.time() + 15.0
            win._on_overlay_tick()
            self.assertTrue(win._resume_poll_timer.isActive())

            # Auth expiry cancels pending resume timer
            win._on_nanit_auth_expired("expired")
            self.assertFalse(win._resume_poll_timer.isActive())

            # Stop runtime activity cancels pending resume timer
            win._sleep_poller_active = True
            win._resume_poll_timer.start(5000)
            win._stop_runtime_activity()
            self.assertFalse(win._resume_poll_timer.isActive())

    def test_events_last_parent_intervention_provisional_and_transition(self) -> None:
        now_ts = int(time.time())
        t_removed = now_ts - 158 * 60
        t_blip_in = now_ts - 31 * 60
        t_blip_out = now_ts - 29 * 60
        t_pi = float(now_ts - 8 * 60) - 0.316
        t_put_sleep = t_pi - 19.5

        state: dict[str, Any] = {
            "events": [
                {"uid": "r0", "key": "REMOVED", "time": t_removed},
                {"uid": "b1", "key": "PUT_IN_BED", "time": t_blip_in},
                {"uid": "b2", "key": "REMOVED", "time": t_blip_out},
            ],
            "feed": [
                {"uid": "b1", "key": "PUT_IN_BED", "time": t_blip_in},
                {"uid": "b2", "key": "REMOVED", "time": t_blip_out},
            ],
            "last_status": 200,
            "last_body": {
                "time": t_pi,
                "key": "PARENT_INTERVENTION",
                "updated_at": now_ts - 6 * 60,
            },
        }

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/babies/baby_1/events":
                    self._send_json(200, {"events": state["events"]})
                    return
                if path == "/babies/baby_1/feed":
                    self._send_json(200, {"feed": state["feed"]})
                    return
                if path == "/babies/baby_1/events/last":
                    code = int(state["last_status"])
                    if code == 204:
                        self.send_response(204)
                        self.end_headers()
                        return
                    self._send_json(code, state["last_body"])
                    return
                self._send_json(404, {"error": "Not found"})

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        poller.status_updated.connect(statuses.append)

        # 1. Initial sync: /events has out-of-crib 2h 38m, /events/last has PARENT_INTERVENTION 8m
        poller.configure(access_token="tok", refresh_token="ref", baby_uid="baby_1")
        self._wait_until(lambda: len(statuses) == 1)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ATTENDED)
        self.assertEqual(statuses[-1].settled_state, SLEEP_STATE_OUT_OF_BED)
        self.assertEqual(statuses[-1].format_badge(now_ts=float(now_ts)), "Attended 8m")

        # 2. Transient 503 on /events/last with unchanged /feed preserves provisional Attended
        state["last_status"] = 503
        state["last_body"] = {"error": "upstream unavailable"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 2)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ATTENDED)

        # 3. /events/last transitions to PUT_TO_SLEEP (timestamp 19.5s before PARENT_INTERVENTION)
        #    while /feed still has nothing new
        state["last_status"] = 200
        state["last_body"] = {
            "time": t_put_sleep,
            "key": "PUT_TO_SLEEP",
            "updated_at": now_ts,
        }
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 3)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ATTENDED)
        self.assertEqual(statuses[-1].settled_state, SLEEP_STATE_ASLEEP)
        self.assertEqual(statuses[-1].since_ts, t_put_sleep)

        # 4. /feed receives FELL_ASLEEP (earlier than prior cached PARENT_INTERVENTION) even if
        #    /events/last transiently 503s -> stale cached last_event is cleared & Asleep wins
        state["last_status"] = 200
        state["last_body"] = {"time": t_pi, "key": "PARENT_INTERVENTION"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 4)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ATTENDED)

        state["feed"] = [{"uid": "f_asleep", "key": "FELL_ASLEEP", "time": t_put_sleep}]
        state["last_status"] = 503
        state["last_body"] = {"error": "upstream unavailable"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 5)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ASLEEP)
        self.assertEqual(statuses[-1].event_uid, "f_asleep")

        # 5. HTTP 404 and 204 on /events/last each clear a non-None cached last_event cleanly
        state["feed"] = [
            {"uid": "b1", "key": "PUT_IN_BED", "time": t_blip_in},
            {"uid": "b2", "key": "REMOVED", "time": t_blip_out},
        ]
        state["last_status"] = 200
        state["last_body"] = {"time": t_pi, "key": "PARENT_INTERVENTION"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 6)
        self.assertIsNotNone(poller._last_event)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ATTENDED)

        state["last_status"] = 404
        state["last_body"] = {"error": "Not found"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 7)
        self.assertIsNone(poller._last_event)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_OUT_OF_BED)

        state["last_status"] = 200
        state["last_body"] = {"time": t_pi, "key": "PARENT_INTERVENTION"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 8)
        self.assertIsNotNone(poller._last_event)

        state["last_status"] = 204
        state["last_body"] = {}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 9)
        self.assertIsNone(poller._last_event)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_OUT_OF_BED)

        # 6. HTTP 401 on /events/last never triggers token refresh loop or auth_expired
        expired: list[str] = []
        poller.auth_expired.connect(expired.append)
        state["last_status"] = 401
        state["last_body"] = {"error": "Unauthorized"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 10 and poller._active_reply is None)
        self.assertEqual(expired, [])
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_OUT_OF_BED)

        # 7. Withdrawing the newest /feed event clears an older cached _last_event (no resurrection)
        state["feed"] = [
            {"uid": "b1", "key": "PUT_IN_BED", "time": t_blip_in},
            {"uid": "b2", "key": "REMOVED", "time": t_blip_out},
            {"uid": "f_tmp", "key": "FELL_ASLEEP", "time": t_pi + 60.0},
        ]
        state["last_status"] = 200
        state["last_body"] = {"time": t_pi, "key": "PARENT_INTERVENTION"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 11)
        self.assertIsNotNone(poller._last_event)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ASLEEP)

        state["feed"] = [
            {"uid": "b1", "key": "PUT_IN_BED", "time": t_blip_in},
            {"uid": "b2", "key": "REMOVED", "time": t_blip_out},
        ]
        state["last_status"] = 503
        state["last_body"] = {"error": "upstream unavailable"}
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 12)
        self.assertIsNone(poller._last_event)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_OUT_OF_BED)

    def test_events_last_pending_refresh_and_unbridged_gap_handling(self) -> None:
        now_ts = int(time.time())
        last_started = threading.Event()
        release_last = threading.Event()
        motion_flood = [
            {"uid": f"m_{i}", "key": "MOTION", "time": now_ts - 3600 + i * 30}
            for i in range(INITIAL_EVENTS_LIMIT)
        ]

        state: dict[str, Any] = {
            "events": [{"uid": "r0", "key": "REMOVED", "time": now_ts - 7200}],
            "feed": [],
            "last_status": 200,
            "last_body": {"time": now_ts - 300, "key": "PARENT_INTERVENTION"},
            "block_last": True,
            "refresh_calls": 0,
        }

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/tokens/refresh":
                    state["refresh_calls"] += 1
                    self._send_json(
                        200,
                        {"access_token": "tok_v2", "refresh_token": "ref_v2"},
                    )
                    return
                self._send_json(404, {"error": "Not found"})

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/babies/baby_1/events":
                    self._send_json(200, {"events": state["events"]})
                    return
                if path == "/babies/baby_1/feed":
                    self._send_json(200, {"feed": state["feed"]})
                    return
                if path == "/babies/baby_1/events/last":
                    if state["block_last"]:
                        last_started.set()
                        release_last.wait(timeout=3.0)
                    self._send_json(int(state["last_status"]), state["last_body"])
                    return
                self._send_json(404, {"error": "Not found"})

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release_last.set)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        tokens: list[tuple[str, str]] = []
        poller.status_updated.connect(statuses.append)
        poller.tokens_updated.connect(lambda a, r: tokens.append((a, r)))

        # 1. Queuing request_token_refresh() while /events/last is in flight runs refresh right
        #    after /events/last finishes (on 200)
        poller.configure(access_token="tok_v1", refresh_token="ref_v1", baby_uid="baby_1")
        self._wait_until(last_started.is_set)
        poller.request_token_refresh()
        self.assertTrue(poller._pending_token_refresh)
        state["block_last"] = False
        release_last.set()
        self._wait_until(lambda: len(tokens) == 1 and poller._active_reply is None)
        self.assertEqual(state["refresh_calls"], 1)
        assert statuses[-1] is not None
        self.assertEqual(statuses[-1].state, SLEEP_STATE_ATTENDED)

        # 2. Unbridged gap with 503 on /events/last clears cached pre-gap _last_event
        state["events"] = motion_flood
        state["last_status"] = 503
        state["last_body"] = {"error": "upstream unavailable"}
        poller._last_sync_wall_ts = float(now_ts - 8 * 3600)
        before_count = len(statuses)
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == before_count + 1 and poller._active_reply is None)
        self.assertIsNone(poller._last_event)
        self.assertIsNone(statuses[-1])


if __name__ == "__main__":
    unittest.main()
