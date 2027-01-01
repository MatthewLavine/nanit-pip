"""Automated headless tests for Nanit PiP."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QByteArray, QCoreApplication, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from nanit_pip import REPO_URL, __version__, kwin
from nanit_pip.__main__ import parse_args
from nanit_pip.about_dialog import AboutDialog
from nanit_pip.app import NanitPipWindow, _icon_asset_path, load_app_icon
from nanit_pip.config import AppConfig, CropRect, credentials_path_for
from nanit_pip.demo import render_demo_frame
from nanit_pip.kwin import (
    KWinPositionReceiver,
    _build_arm_placement_js,
    _build_kwin_js,
)
from nanit_pip.sensors import (
    ActivityPoller,
    SensorPoller,
    SensorReading,
    derive_history_events_url,
    derive_history_sensor_url,
    derive_status_url,
    extract_baby_uid,
    parse_history_events_payload,
    parse_history_payload,
    parse_status_payload,
)
from nanit_pip.settings_dialog import NanitLoginDialog, SettingsDialog
from nanit_pip.sleep import (
    ATTENDED_SETTLE_SEC,
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_ATTENDED,
    SLEEP_STATE_AWAKE,
    SLEEP_STATE_OUT_OF_BED,
    NanitAuthClient,
    SleepPoller,
    SleepStatus,
    extract_latest_activity,
    format_activity_age,
    format_sleep_duration,
    parse_activity_events,
    parse_babies_payload,
    parse_last_event,
    sleep_status_from_log,
    update_sleep_log,
)


class NanitPipTests(unittest.TestCase):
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

    def test_config_roundtrip_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = AppConfig(
                stream_url="rtmp://192.168.1.100:1935/local/baby123",
                api_url="http://192.168.1.100:8085",
                show_sensors=True,
                temperature_unit="C",
                show_sleep_status=False,
                show_activity_indicators=False,
                show_baby_name=False,
                baby_name="Leo",
                nanit_cloud_email="parent@example.com",
                nanit_access_token="tok_access",
                nanit_refresh_token="tok_refresh",
                nanit_baby_uid="baby123",
                crop=CropRect(x=0.25, y=0.15, w=0.5, h=0.6),
                always_on_top=True,
                on_all_desktops=False,
                skip_taskbar=True,
                lock_aspect_ratio=True,
                muted=False,
                volume=0.8,
                opacity=0.75,
                window_x=1420,
                window_y=84,
                window_width=480,
                window_height=320,
            )
            cfg.save(cfg_path)
            creds_path = credentials_path_for(cfg_path)
            self.assertTrue(creds_path.exists())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(creds_path.stat().st_mode), 0o600)

            # config.json never contains credentials; credentials.json holds them
            raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn("nanit_access_token", raw_cfg)
            self.assertNotIn("nanit_refresh_token", raw_cfg)
            self.assertNotIn("nanit_cloud_email", raw_cfg)
            raw_creds = json.loads(creds_path.read_text(encoding="utf-8"))
            self.assertEqual(raw_creds["nanit_access_token"], "tok_access")
            self.assertEqual(raw_creds["nanit_refresh_token"], "tok_refresh")
            self.assertEqual(raw_creds["nanit_cloud_email"], "parent@example.com")

            loaded = AppConfig.load(cfg_path)
            self.assertEqual(loaded.stream_url, cfg.stream_url)
            self.assertEqual(loaded.api_url, "http://192.168.1.100:8085")
            self.assertTrue(loaded.show_sensors)
            self.assertEqual(loaded.temperature_unit, "C")
            self.assertFalse(loaded.show_sleep_status)
            self.assertFalse(loaded.show_activity_indicators)
            self.assertFalse(loaded.show_baby_name)
            self.assertEqual(loaded.baby_name, "Leo")
            self.assertEqual(loaded.nanit_cloud_email, "parent@example.com")
            self.assertEqual(loaded.nanit_access_token, "tok_access")
            self.assertEqual(loaded.nanit_refresh_token, "tok_refresh")
            self.assertEqual(loaded.nanit_baby_uid, "baby123")
            self.assertTrue(loaded.has_nanit_cloud_auth())
            self.assertEqual(loaded.crop, CropRect(0.25, 0.15, 0.5, 0.6))
            self.assertEqual((loaded.window_x, loaded.window_y), (1420, 84))
            self.assertAlmostEqual(loaded.opacity, 0.75, places=4)
            self.assertFalse(loaded.muted)

            # Clearing tokens removes credentials.json on save
            loaded.nanit_access_token = ""
            loaded.nanit_refresh_token = ""
            loaded.save(cfg_path)
            self.assertFalse(creds_path.exists())

            # Legacy tokens in config.json are migrated automatically into credentials.json
            legacy_cfg = Path(td) / "legacy" / "config.json"
            legacy_cfg.parent.mkdir(parents=True)
            legacy_cfg.write_text(
                json.dumps(
                    {
                        "stream_url": "rtmp://192.168.1.100:1935/local/baby123",
                        "nanit_cloud_email": "legacy@example.com",
                        "nanit_access_token": "leg_acc",
                        "nanit_refresh_token": "leg_ref",
                    }
                ),
                encoding="utf-8",
            )
            migrated = AppConfig.load(legacy_cfg)
            self.assertEqual(migrated.nanit_access_token, "leg_acc")
            self.assertEqual(migrated.nanit_refresh_token, "leg_ref")
            self.assertEqual(migrated.nanit_cloud_email, "legacy@example.com")
            legacy_creds = credentials_path_for(legacy_cfg)
            self.assertTrue(legacy_creds.exists())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(legacy_creds.stat().st_mode), 0o600)
            scrubbed_cfg = json.loads(legacy_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("nanit_access_token", scrubbed_cfg)
            self.assertNotIn("nanit_refresh_token", scrubbed_cfg)
            self.assertNotIn("nanit_cloud_email", scrubbed_cfg)

    def test_config_load_handles_corrupt_types_nulls_and_non_finite_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            creds_path = credentials_path_for(cfg_path)
            huge_int = "1" + ("0" * 400)
            cfg_path.write_text(
                '{"stream_url": null, "api_url": 123, "baby_name": null, '
                '"show_sensors": null, "always_on_top": 0, "muted": null, '
                '"demo_mode": "yes", "skip_taskbar": 1, '
                f'"temperature_unit": null, "volume": {huge_int}, "opacity": Infinity, '
                f'"window_x": {huge_int}, "window_y": 1e30, "window_width": "bad", '
                '"window_height": false, "stale_timeout_sec": null, '
                f'"crop": {{"x": {huge_int}, "y": "oops", "w": NaN, "h": Infinity}}}}',
                encoding="utf-8",
            )
            creds_path.write_text(
                '{"nanit_cloud_email": null, "nanit_access_token": 99, '
                '"nanit_refresh_token": null}',
                encoding="utf-8",
            )
            loaded = AppConfig.load(cfg_path)
            self.assertEqual(loaded.stream_url, "")
            self.assertEqual(loaded.api_url, "")
            self.assertEqual(loaded.baby_name, "")
            self.assertEqual(loaded.nanit_cloud_email, "")
            self.assertEqual(loaded.nanit_access_token, "")
            self.assertEqual(loaded.nanit_refresh_token, "")
            self.assertTrue(loaded.show_sensors)
            self.assertTrue(loaded.always_on_top)
            self.assertTrue(loaded.muted)
            self.assertFalse(loaded.demo_mode)
            self.assertFalse(loaded.skip_taskbar)
            self.assertEqual(loaded.temperature_unit, "F")
            self.assertAlmostEqual(loaded.volume, 0.7)
            self.assertAlmostEqual(loaded.opacity, 1.0)
            self.assertIsNone(loaded.window_x)
            self.assertIsNone(loaded.window_y)
            self.assertEqual(loaded.window_width, 440)
            self.assertEqual(loaded.window_height, 280)
            self.assertEqual(loaded.stale_timeout_sec, 10)
            self.assertEqual(loaded.crop, CropRect(0.0, 0.0, 1.0, 1.0))

            # Direct CropRect.clamped() also sanitizes non-finite and overflowing inputs
            clamped = CropRect(
                x=float("nan"), y=float("-inf"), w=float("inf"), h=float("nan")
            ).clamped()
            self.assertEqual(clamped, CropRect(0.0, 0.0, 1.0, 1.0))
            huge_clamped = CropRect(x=10**400, y=0.0, w=10**400, h=1.0).clamped()
            self.assertEqual(huge_clamped, CropRect(0.0, 0.0, 1.0, 1.0))

            # Failed atomic write cleans up unique temporary files for both config and credentials
            cfg = AppConfig(nanit_access_token="tok_a", nanit_refresh_token="tok_r")
            with (
                mock.patch("nanit_pip.config.Path.replace", side_effect=OSError("disk full")),
                self.assertRaises(OSError),
            ):
                cfg.save(cfg_path)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

            orig_replace = Path.replace

            def _fail_creds_replace(self_path: Path, target: Any) -> Path:
                if Path(target) == creds_path:
                    raise OSError("disk full")
                return orig_replace(self_path, target)

            with (
                mock.patch(
                    "nanit_pip.config.Path.replace",
                    autospec=True,
                    side_effect=_fail_creds_replace,
                ),
                self.assertRaises(OSError),
            ):
                cfg.save(cfg_path)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_kwin_js_generation(self) -> None:
        js = _build_kwin_js(
            resource_class="io.github.nanit_pip",
            window_title="Nanit PiP",
            keep_above=True,
            on_all_desktops=True,
            skip_taskbar=False,
            opacity=1.0,
            position=(1400, 90),
            report_to_service=":1.999",
        )
        self.assertIn("w.keepAbove = true;", js)
        self.assertIn("w.onAllDesktops = true;", js)
        self.assertIn("w.skipTaskbar = false;", js)
        self.assertIn("w.frameGeometry = geo;", js)
        self.assertIn("workspace.virtualScreenGeometry", js)
        self.assertIn('callDBus(":1.999"', js)
        self.assertNotIn("gw", js)

        arm_js = _build_arm_placement_js(
            resource_class="io.github.nanit_pip",
            window_title="Nanit PiP",
            keep_above=True,
            position=(1400, 90),
            fallback_size=(440, 280),
        )
        self.assertIn("workspace.windowAdded.connect", arm_js)
        self.assertIn("const gw =", arm_js)
        self.assertIn("geo.width = gw;", arm_js)

    def test_position_receiver_parses_coords(self) -> None:
        rec = KWinPositionReceiver()
        received: list[tuple[int, int]] = []
        rec.position_received.connect(lambda x, y: received.append((x, y)))
        rec.reportPosition("1420,84")
        rec.reportPosition("-50, 200.4")
        rec.reportPosition("invalid")
        rec.reportPosition("inf, 10")
        rec.reportPosition("10, -inf")
        rec.reportPosition("nan, 20")
        rec.reportPosition("1e30, 10")
        rec.reportPosition("2147483648, 0")
        rec.reportPosition("0, -2147483649")
        self.assertEqual(received, [(1420, 84), (-50, 200)])

    def test_kwin_graceful_when_qtdbus_unavailable(self) -> None:
        with (
            mock.patch.object(kwin, "QDBusConnection", None),
            mock.patch.object(kwin, "QDBusInterface", None),
            mock.patch.object(kwin, "QDBusMessage", None),
            mock.patch.object(kwin, "shiboken6", None),
        ):
            self.assertFalse(kwin.is_kwin_available())
            rec = KWinPositionReceiver()
            self.assertEqual(rec.service_name, "")
            res = kwin.apply_window_state(
                resource_class="io.github.nanit_pip",
                window_title="Nanit PiP",
                keep_above=True,
            )
            self.assertFalse(res.ok)
            self.assertFalse(kwin.set_blur_behind(None, True))

    def test_demo_frame_rendering(self) -> None:
        img = render_demo_frame(640, 360, now=1.25)
        self.assertFalse(img.isNull())
        self.assertEqual((img.width(), img.height()), (640, 360))

    def test_cli_version_and_frozen_icon_path(self) -> None:
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stdout(buf):
            parse_args(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(__version__, buf.getvalue())

        with tempfile.TemporaryDirectory() as td:
            assets_dir = Path(td) / "assets"
            assets_dir.mkdir()
            icon_file = assets_dir / "io.github.nanit_pip.svg"
            icon_file.write_text("<svg/>", encoding="utf-8")
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", td, create=True),
            ):
                self.assertEqual(_icon_asset_path(), icon_file)

    def test_sensor_url_derivation_and_payload_parsing(self) -> None:
        self.assertEqual(
            derive_status_url("rtmp://192.168.1.50:1935/local/abc12345"),
            "http://192.168.1.50:8080/api/status",
        )
        self.assertEqual(
            derive_status_url("http://192.168.1.50:8085/api/stream/hls/abc12345/playlist.m3u8"),
            "http://192.168.1.50:8085/api/status",
        )
        self.assertEqual(
            derive_status_url("rtmp://192.168.1.50:1935/local/abc12345", "https://nanit.local"),
            "https://nanit.local/api/status",
        )
        self.assertEqual(derive_status_url("/tmp/local_video.flv"), "")

        self.assertEqual(
            extract_baby_uid("rtmp://192.168.1.50:1935/local/abc12345"),
            "abc12345",
        )
        self.assertEqual(
            extract_baby_uid("http://192.168.1.50:8080/api/stream/hls/abc12345/playlist.m3u8"),
            "abc12345",
        )

        payload = (
            '{"timestamp": 1735329000, "babies": ['
            '{"uid": "other1", "name": "Other", "temperature": 18.0, "humidity": 40.0},'
            '{"uid": "abc12345", "name": "Leo", "temperature": 21.0, "humidity": 49.6, '
            '"is_night": true}'
            "]}"
        )
        reading = parse_status_payload(payload, preferred_uid="abc12345")
        assert reading is not None
        self.assertEqual(reading.baby_uid, "abc12345")
        self.assertEqual(reading.baby_name, "Leo")
        self.assertAlmostEqual(reading.temperature_c or 0.0, 21.0, places=2)
        self.assertAlmostEqual(reading.humidity or 0.0, 49.6, places=2)
        self.assertEqual(reading.format_badge("F"), "69.8°F · 50%")
        self.assertEqual(reading.format_badge("C"), "21.0°C · 50%")

        # Invalid/zero sensor readings are omitted cleanly
        self.assertEqual(SensorReading(temperature_c=0.0, humidity=0.0).format_badge("F"), "")
        self.assertIsNone(parse_status_payload("not-json"))

        # History endpoint fallback (handles separate temp/humidity rows)
        hist_url = derive_history_sensor_url(
            "http://192.168.1.50:9050/api/status", "abc12345", now_ts=1700021600
        )
        self.assertEqual(
            hist_url,
            "http://192.168.1.50:9050/api/history/sensor/abc12345"
            "?start=1700000000&end=1700021900&limit=200",
        )
        hist_payload = (
            '{"baby_uid": "abc12345", "readings": ['
            '{"timestamp": 100, "humidity_percent": 34.4},'
            '{"timestamp": 200, "temperature_celsius": 23.9, "is_night": false}'
            "]}"
        )
        hist_reading = parse_history_payload(hist_payload)
        assert hist_reading is not None
        self.assertEqual(hist_reading.format_badge("F"), "75.0°F · 34%")
        self.assertEqual(hist_reading.format_badge("C"), "23.9°C · 34%")

    def test_window_crop_aspect_opacity_and_playback_options(self) -> None:
        cfg = AppConfig(
            demo_mode=True,
            lock_aspect_ratio=True,
            opacity=0.60,
            window_width=440,
            window_height=400,
        )
        win = NanitPipWindow(cfg)
        self.addCleanup(win.close)
        win.show()
        self._app.processEvents()

        # Fast RTMP probe size configured
        self.assertEqual(win._player.playbackOptions().probeSize(), 32768)

        # Initial aspect snap to 960x540 (16:9)
        self.assertAlmostEqual(win.width() / win.height(), 960 / 540, delta=0.02)

        # Per-pixel translucency matches 60% opacity
        img = QImage(win._canvas.size(), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        win._canvas.render(img)
        alpha = img.pixelColor(img.width() // 2, img.height() // 2).alpha()
        self.assertGreaterEqual(alpha, 140)
        self.assertLessEqual(alpha, 168)

        # Interactive crop + aspect-locked horizontal & vertical resizing
        win._enter_crop_mode()
        self.assertTrue(win._canvas.is_crop_mode())
        win._canvas._draft_crop = CropRect(0.3, 0.1, 0.4, 0.8)
        win._apply_crop()
        self.assertFalse(win._canvas.is_crop_mode())
        crop_aspect = (960 * 0.4) / (540 * 0.8)
        self.assertAlmostEqual(win.width() / win.height(), crop_aspect, delta=0.02)

        win._on_canvas_resize_started(Qt.Edge.RightEdge)
        win.resize(320, win.height())
        win._snap_window_to_aspect()
        self.assertEqual(win.width(), 320)
        self.assertLessEqual(abs(win.height() - round(320 / crop_aspect)), 1)

        win._on_canvas_resize_started(Qt.Edge.BottomEdge)
        win.resize(win.width(), 450)
        win._snap_window_to_aspect()
        self.assertEqual(win.height(), 450)
        self.assertLessEqual(abs(win.width() - round(450 * crop_aspect)), 1)

        # Demo mode populates sensor, baby name, sleep, and activity badges
        self.assertIn("°F", win._canvas._sensor_text)
        self.assertIn("%", win._canvas._sensor_text)
        self.assertEqual(win._canvas._baby_name, "Baby")
        self.assertEqual(win._canvas._sleep_text, "Asleep 42m")
        self.assertEqual(win._canvas._motion_age_text, "now")
        self.assertEqual(win._canvas._sound_age_text, "2m")
        win._on_sensor_reading(SensorReading(temperature_c=20.0, humidity=52.0, baby_name="Leo"))
        self.assertEqual(win._canvas._sensor_text, "68.0°F · 52%")
        self.assertEqual(win._detected_baby_name, "Leo")
        win._on_sleep_status(SleepStatus(state=SLEEP_STATE_AWAKE, since_ts=time.time() - 19 * 60))
        self.assertEqual(win._canvas._sleep_text, "Awake 19m")
        # Fresh motion/sound events trigger subtle border pulse; wide & narrow render all pills
        win._on_activity_events(time.time() - 5.0, None)
        self.assertIsNotNone(win._canvas._pulse_color)
        win._on_activity_events(None, time.time() - 3.0)
        self.assertIsNotNone(win._canvas._pulse_color)
        win.resize(560, 320)
        self._app.processEvents()
        self.assertFalse(win._canvas.grab().isNull())
        win.resize(210, 210)
        self._app.processEvents()
        self.assertFalse(win._canvas.grab().isNull())
        # Stale events (>5m) hide the activity pill cleanly
        win._activity_by_source = {"demo": (time.time() - 400.0, time.time() - 400.0)}
        win._refresh_activity_badges()
        self.assertEqual(win._canvas._motion_age_text, "")
        self.assertEqual(win._canvas._sound_age_text, "")

        # Settings dialog live preview signal & apply
        dlg = SettingsDialog(cfg, win)
        seen: list[float] = []
        dlg.opacity_changed.connect(seen.append)
        dlg.opacity_slider.setValue(85)
        dlg.unit_combo.setCurrentIndex(1)
        dlg.show_sleep_cb.setChecked(False)
        dlg.show_activity_cb.setChecked(False)
        dlg.show_baby_name_cb.setChecked(False)
        dlg.baby_name_edit.setText("Milo")
        self.assertTrue(seen)
        self.assertAlmostEqual(seen[-1], 0.85, places=4)
        dlg.apply_to_config(cfg)
        self.assertAlmostEqual(cfg.opacity, 0.85, places=4)
        self.assertEqual(cfg.temperature_unit, "C")
        self.assertFalse(cfg.show_sleep_status)
        self.assertFalse(cfg.show_activity_indicators)
        self.assertFalse(cfg.show_baby_name)
        self.assertEqual(cfg.baby_name, "Milo")

    def test_connecting_and_reconnecting_badges(self) -> None:
        cfg = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/abc12345",
            demo_mode=False,
            show_sensors=False,
        )
        with (
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            win.show()
            self._app.processEvents()

            # Startup shows "Connecting" pill
            self.assertEqual(win._canvas._badge_label, "Connecting")
            first_player = win._player
            pm_conn = win._canvas.grab()
            self.assertFalse(pm_conn.isNull())

            # Manual reconnect replaces QMediaPlayer (avoids Qt6 same-URL no-op) and shows pill
            win._manual_reconnect()
            self.assertIsNot(win._player, first_player)
            self.assertEqual(win._canvas._badge_label, "Reconnecting")
            pm_reconn = win._canvas.grab()
            self.assertFalse(pm_reconn.isNull())

            # Receiving live status switches back to "Live"
            win._canvas.set_status("", warning=False, live=True)
            self.assertEqual(win._canvas._badge_label, "Live")

    def test_about_dialog_links_to_github_repo(self) -> None:
        dlg = AboutDialog(load_app_icon())
        self.addCleanup(dlg.close)
        self.assertIn(REPO_URL, dlg.links_label.text())
        self.assertTrue(dlg.links_label.openExternalLinks())
        self.assertIn("Nanit PiP", dlg.windowTitle())
        self.assertGreaterEqual(dlg.sizeHint().width(), 420)
        self.assertGreaterEqual(dlg.sizeHint().height(), 160)

    def test_follows_default_audio_output_changes(self) -> None:
        class _FakeAudioDevice:
            def __init__(self, dev_id: bytes) -> None:
                self._id = QByteArray(dev_id)

            def isNull(self) -> bool:
                return not bool(self._id)

            def id(self) -> QByteArray:
                return self._id

        speakers = _FakeAudioDevice(b"alsa_speakers")
        headphones = _FakeAudioDevice(b"bluez_headphones")
        hdmi = _FakeAudioDevice(b"alsa_hdmi")

        state: dict[str, object] = {
            "default": speakers,
            "outputs": [speakers, headphones],
            "bound": speakers,
        }
        set_calls: list[bytes] = []

        def fake_set_device(dev: _FakeAudioDevice) -> None:
            state["bound"] = dev
            set_calls.append(bytes(dev.id().data()))

        cfg = AppConfig(demo_mode=True, muted=False, volume=0.65)
        with (
            mock.patch(
                "nanit_pip.app.QMediaDevices.defaultAudioOutput",
                side_effect=lambda: state["default"],
            ),
            mock.patch(
                "nanit_pip.app.QMediaDevices.audioOutputs",
                side_effect=lambda: state["outputs"],
            ),
            mock.patch(
                "nanit_pip.app.QAudioOutput.device",
                side_effect=lambda: state["bound"],
            ),
            mock.patch(
                "nanit_pip.app.QAudioOutput.setDevice",
                side_effect=fake_set_device,
            ),
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            self.assertEqual(set_calls, [b"alsa_speakers"])

            # Switching system default output rebinds QAudioOutput immediately
            state["default"] = headphones
            win._media_devices.audioOutputsChanged.emit()
            self.assertEqual(set_calls, [b"alsa_speakers", b"bluez_headphones"])
            self.assertFalse(win._audio.isMuted())
            self.assertAlmostEqual(win._audio.volume(), 0.65, places=2)

            # Unrelated device hotplug with same default does not rebind
            state["outputs"] = [speakers, headphones, hdmi]
            win._media_devices.audioOutputsChanged.emit()
            self.assertEqual(set_calls, [b"alsa_speakers", b"bluez_headphones"])

            # If currently bound device disappears, fall back to active default
            state["bound"] = hdmi
            state["outputs"] = [speakers, headphones]
            win._media_devices.audioOutputsChanged.emit()
            self.assertEqual(
                set_calls,
                [b"alsa_speakers", b"bluez_headphones", b"bluez_headphones"],
            )

    def test_sleep_duration_parsing_and_log_updates(self) -> None:
        self.assertEqual(format_sleep_duration(-5), "<1m")
        self.assertEqual(format_sleep_duration(45), "<1m")
        self.assertEqual(format_sleep_duration(60), "1m")
        self.assertEqual(format_sleep_duration(42 * 60), "42m")
        self.assertEqual(format_sleep_duration(60 * 60), "1h")
        self.assertEqual(format_sleep_duration(75 * 60), "1h 15m")

        self.assertEqual(
            SleepStatus(SLEEP_STATE_ASLEEP, 1000.0).format_badge(now_ts=1000.0 + 42 * 60),
            "Asleep 42m",
        )
        self.assertEqual(
            SleepStatus(SLEEP_STATE_AWAKE, 1000.0).format_badge(now_ts=1000.0 + 95 * 60),
            "Awake 1h 35m",
        )
        self.assertEqual(
            SleepStatus(SLEEP_STATE_OUT_OF_BED, 1000.0).format_badge(now_ts=1000.0 + 12 * 60),
            "Out of crib 12m",
        )
        self.assertEqual(
            SleepStatus(SLEEP_STATE_ATTENDED, 1000.0).format_badge(now_ts=1000.0 + 9 * 60),
            "Attended 9m",
        )

        payload = json.dumps(
            {
                "events": [
                    {"uid": "e1", "key": "PUT_IN_BED", "time": 1_700_000_000},
                    {"uid": "e2", "key": "MOTION", "time": 1_700_000_300},
                    {
                        "uid": "e3",
                        "key": "VISIT",
                        "internal_key": "VISIT_FELL_ASLEEP",
                        "time": 1_700_000_600,
                    },
                    {
                        "uid": "e4",
                        "key": "WOKE_UP",
                        "time": 1_700_000_900,
                        "obsolete": True,
                    },
                    {
                        "uid": "e5",
                        "key": "REMOVED",
                        "time": 1_700_001_000,
                        "deleted_at": "2025-01-01T00:00:00Z",
                    },
                    {
                        "uid": "e6",
                        "key": "WOKE_UP",
                        "time": 1_700_001_100,
                        "is_hidden": True,
                    },
                ]
            }
        )
        events = parse_activity_events(payload)
        assert events is not None
        self.assertEqual([e.uid for e in events], ["e1", "e2", "e3"])
        log = update_sleep_log({}, events, now=1_700_001_200.0)
        self.assertEqual(set(log.keys()), {"e1", "e3"})

        # Recent caregiver-present VISIT_FELL_ASLEEP (10m old) shows "Attended" until settled
        provisional = sleep_status_from_log(log.values(), now_ts=1_700_001_200.0)
        assert provisional is not None
        self.assertEqual(provisional.state, SLEEP_STATE_ATTENDED)
        self.assertEqual(provisional.format_badge(now_ts=1_700_001_200.0), "Attended 10m")
        # Once settle window passes with no newer event, it promotes to "Asleep"
        settled_now = 1_700_000_600.0 + ATTENDED_SETTLE_SEC + 60.0
        self.assertEqual(provisional.format_badge(now_ts=settled_now), "Asleep 21m")

        settled = sleep_status_from_log(log.values(), now_ts=settled_now)
        assert settled is not None
        self.assertEqual(settled.state, SLEEP_STATE_ASLEEP)
        self.assertEqual(settled.since_ts, 1_700_000_600.0)

        # Withdrawn event missing from a newer range fetch is dropped
        feed_payload = json.dumps(
            {
                "feed": [
                    {"uid": "e2", "key": "MOTION", "time": 1_700_000_300},
                ]
            }
        )
        feed_events = parse_activity_events(feed_payload, list_key="feed")
        assert feed_events is not None
        log2 = update_sleep_log(
            log,
            feed_events,
            now=1_700_001_500.0,
            complete_after=1_700_000_200.0,
        )
        self.assertEqual(set(log2.keys()), {"e1"})
        status2 = sleep_status_from_log(log2.values(), now_ts=1_700_001_500.0)
        assert status2 is not None
        self.assertEqual(status2.state, SLEEP_STATE_AWAKE)
        self.assertEqual(status2.since_ts, 1_700_000_000.0)

        # Newest event survives past 48h retention cutoff
        log3 = update_sleep_log(log2, [], now=1_700_000_000.0 + 96 * 3600.0)
        self.assertEqual(set(log3.keys()), {"e1"})

        babies = parse_babies_payload('{"babies": [{"uid": "b1", "name": "Leo"}]}')
        self.assertEqual(babies, [("b1", "Leo")])
        self.assertIsNone(parse_activity_events("not-json"))
        self.assertIsNone(parse_babies_payload("{}"))

    def test_sure_vs_unsure_sleep_event_classification(self) -> None:
        base = 1_700_000_000.0

        # 1. Brief PUT_TO_SLEEP followed 16m later by REMOVED_ASLEEP never falsely shows Asleep
        put_events = parse_activity_events(
            json.dumps({"events": [{"uid": "p1", "key": "PUT_TO_SLEEP", "time": base}]})
        )
        assert put_events is not None
        log = update_sleep_log({}, put_events, now=base + 9 * 60)
        st = sleep_status_from_log(log.values(), now_ts=base + 9 * 60)
        assert st is not None
        self.assertEqual(st.format_badge(now_ts=base + 9 * 60), "Attended 9m")

        removed_payload = json.dumps(
            {"feed": [{"uid": "r1", "key": "REMOVED_ASLEEP", "time": base + 75}]}
        )
        removed_events = parse_activity_events(removed_payload, list_key="feed")
        assert removed_events is not None
        log = update_sleep_log(log, removed_events, now=base + 17 * 60, complete_after=base + 60)
        st_removed = sleep_status_from_log(log.values(), now_ts=base + 17 * 60)
        assert st_removed is not None
        self.assertEqual(st_removed.state, SLEEP_STATE_OUT_OF_BED)
        self.assertEqual(st_removed.format_badge(now_ts=base + 17 * 60), "Out of crib 15m")

        # 2. Autonomous FELL_ASLEEP / WOKE_UP are immediately sure
        auto_events = parse_activity_events(
            json.dumps({"events": [{"uid": "a1", "key": "FELL_ASLEEP", "time": base}]})
        )
        assert auto_events is not None
        auto_log = update_sleep_log({}, auto_events, now=base + 3 * 60)
        st_auto = sleep_status_from_log(auto_log.values(), now_ts=base + 3 * 60)
        assert st_auto is not None
        self.assertEqual(st_auto.state, SLEEP_STATE_ASLEEP)
        self.assertEqual(st_auto.format_badge(now_ts=base + 3 * 60), "Asleep 3m")

        # 3. Plain VISIT during a nap shows Attended briefly, then restores original nap start
        visit_events = parse_activity_events(
            json.dumps({"feed": [{"uid": "v1", "key": "VISIT", "time": base + 30 * 60}]}),
            list_key="feed",
        )
        assert visit_events is not None
        visit_log = update_sleep_log(
            auto_log, visit_events, now=base + 35 * 60, complete_after=base + 20 * 60
        )
        st_visit = sleep_status_from_log(visit_log.values(), now_ts=base + 35 * 60)
        assert st_visit is not None
        self.assertEqual(st_visit.format_badge(now_ts=base + 35 * 60), "Attended 5m")
        # After settle window elapses, timer reverts to original nap start (55m, not 25m)
        self.assertEqual(st_visit.format_badge(now_ts=base + 55 * 60), "Asleep 55m")

        # 4. Low-confidence event stays Attended rather than claiming certainty
        low_conf_payload = json.dumps(
            {"events": [{"uid": "lc1", "key": "FELL_ASLEEP", "time": base, "confidence": 0.5}]}
        )
        low_conf = parse_activity_events(low_conf_payload)
        assert low_conf is not None
        lc_log = update_sleep_log({}, low_conf, now=base + 40 * 60)
        st_lc = sleep_status_from_log(lc_log.values(), now_ts=base + 40 * 60)
        assert st_lc is not None
        self.assertEqual(st_lc.state, SLEEP_STATE_ATTENDED)
        self.assertEqual(st_lc.format_badge(now_ts=base + 40 * 60), "Attended 40m")

        # 5. Short (<5m) ghost sleep blip between out-of-crib events collapses to real prior exit
        ghost_payload = json.dumps(
            {
                "events": [
                    {"uid": "g1", "key": "PUT_TO_SLEEP", "time": base},
                    {"uid": "g2", "key": "WOKE_UP", "time": base + 33 * 60},
                    {"uid": "g3", "key": "REMOVED", "time": base + 40 * 60},
                    {"uid": "g4", "key": "PUT_TO_SLEEP", "time": base + 69 * 60},
                    {"uid": "g5", "key": "REMOVED_ASLEEP", "time": base + 70 * 60 + 18},
                    {"uid": "g6", "key": "PUT_IN_BED", "time": base + 80 * 60},
                    {"uid": "g7", "key": "REMOVED", "time": base + 82 * 60},
                ]
            }
        )
        ghost_events = parse_activity_events(ghost_payload)
        assert ghost_events is not None
        now_after_blips = base + 138 * 60  # 1h 38m after g3 (base + 40m)
        ghost_log = update_sleep_log({}, ghost_events, now=now_after_blips)
        st_ghost = sleep_status_from_log(ghost_log.values(), now_ts=now_after_blips)
        assert st_ghost is not None
        self.assertEqual(st_ghost.state, SLEEP_STATE_OUT_OF_BED)
        self.assertEqual(st_ghost.since_ts, base + 40 * 60)
        self.assertEqual(st_ghost.format_badge(now_ts=now_after_blips), "Out of crib 1h 38m")

        # A real >=5m nap between REMOVED events is NOT collapsed
        real_nap_payload = json.dumps(
            {
                "events": [
                    {"uid": "n1", "key": "REMOVED", "time": base},
                    {"uid": "n2", "key": "PUT_TO_SLEEP", "time": base + 30 * 60},
                    {"uid": "n3", "key": "REMOVED_ASLEEP", "time": base + 40 * 60},
                ]
            }
        )
        real_nap_events = parse_activity_events(real_nap_payload)
        assert real_nap_events is not None
        real_log = update_sleep_log({}, real_nap_events, now=base + 60 * 60)
        st_real = sleep_status_from_log(real_log.values(), now_ts=base + 60 * 60)
        assert st_real is not None
        self.assertEqual(st_real.since_ts, base + 40 * 60)
        self.assertEqual(st_real.format_badge(now_ts=base + 60 * 60), "Out of crib 20m")

        # 6. /events/last PARENT_INTERVENTION shows provisional "Attended" over out-of-crib
        #    while Nanit classifies the crib visit, then settles back if no state event lands
        pi_event = parse_last_event(
            json.dumps(
                {
                    "time": base + 130 * 60 - 0.316,
                    "key": "PARENT_INTERVENTION",
                    "updated_at": base + 131 * 60 + 42,
                }
            )
        )
        assert pi_event is not None
        self.assertEqual(pi_event.key, "PARENT_INTERVENTION")
        st_pi = sleep_status_from_log(
            ghost_log.values(),
            now_ts=now_after_blips,
            last_event=pi_event,
        )
        assert st_pi is not None
        self.assertEqual(st_pi.state, SLEEP_STATE_ATTENDED)
        self.assertEqual(st_pi.format_badge(now_ts=now_after_blips), "Attended 8m")
        # Once settle window elapses without a transition, reverts to original out-of-crib anchor
        settled_pi_now = pi_event.timestamp + ATTENDED_SETTLE_SEC + 60.0
        self.assertEqual(st_pi.format_badge(now_ts=settled_pi_now), "Out of crib 1h 50m")

        # 7. /events/last PUT_TO_SLEEP (even slightly earlier than prior PARENT_INTERVENTION)
        #    holds "Attended" until settle, then promotes to "Asleep"; FELL_ASLEEP is immediately
        #    "Asleep"; older/same-timestamp REMOVED does not undo blip-collapsing; MOTION ignored.
        pts_last = parse_last_event(
            json.dumps({"time": base + 129 * 60 + 41.184, "key": "PUT_TO_SLEEP"})
        )
        assert pts_last is not None
        st_pts = sleep_status_from_log(
            ghost_log.values(),
            now_ts=base + 146 * 60,
            last_event=pts_last,
        )
        assert st_pts is not None
        self.assertEqual(st_pts.state, SLEEP_STATE_ATTENDED)
        self.assertEqual(st_pts.settled_state, SLEEP_STATE_ASLEEP)
        self.assertEqual(st_pts.format_badge(now_ts=base + 146 * 60), "Attended 16m")
        self.assertEqual(st_pts.format_badge(now_ts=base + 150 * 60), "Asleep 20m")

        asleep_last = parse_last_event(json.dumps({"time": base + 130 * 60, "key": "FELL_ASLEEP"}))
        assert asleep_last is not None
        st_asleep_last = sleep_status_from_log(
            ghost_log.values(),
            now_ts=base + 146 * 60,
            last_event=asleep_last,
        )
        assert st_asleep_last is not None
        self.assertEqual(st_asleep_last.state, SLEEP_STATE_ASLEEP)
        self.assertEqual(st_asleep_last.format_badge(now_ts=base + 146 * 60), "Asleep 16m")

        # Same-timestamp REMOVED from /events/last must NOT break blip collapsing
        blip_rem_last = parse_last_event(json.dumps({"time": base + 82 * 60, "key": "REMOVED"}))
        assert blip_rem_last is not None
        st_keep_collapse = sleep_status_from_log(
            ghost_log.values(),
            now_ts=now_after_blips,
            last_event=blip_rem_last,
        )
        assert st_keep_collapse is not None
        self.assertEqual(st_keep_collapse.since_ts, base + 40 * 60)

        # Sub-second float /events/last must NOT shadow integer-second low-confidence log entry,
        # and matching uid must NOT duplicate or override richer log metadata
        subsec_asleep = parse_last_event(json.dumps({"time": base + 0.412, "key": "FELL_ASLEEP"}))
        assert subsec_asleep is not None
        st_keep_lc = sleep_status_from_log(
            lc_log.values(),
            now_ts=base + 40 * 60,
            last_event=subsec_asleep,
        )
        assert st_keep_lc is not None
        self.assertEqual(st_keep_lc.state, SLEEP_STATE_ATTENDED)

        same_uid_last = parse_last_event(
            json.dumps(
                {
                    "uid": "lc1",
                    "time": base + 5.0,
                    "key": "FELL_ASLEEP",
                    "internal_key": "FELL_ASLEEP",
                    "confidence": 1.0,
                }
            )
        )
        assert same_uid_last is not None
        self.assertEqual(same_uid_last.uid, "lc1")
        self.assertEqual(same_uid_last.confidence, 1.0)
        st_keep_uid = sleep_status_from_log(
            lc_log.values(),
            now_ts=base + 40 * 60,
            last_event=same_uid_last,
        )
        assert st_keep_uid is not None
        self.assertEqual(st_keep_uid.state, SLEEP_STATE_ATTENDED)

        # Non-sleep /events/last (MOTION) is ignored; empty log still uses valid /events/last
        motion_last = parse_last_event(json.dumps({"time": base + 135 * 60, "key": "MOTION"}))
        assert motion_last is not None
        st_ignore_motion = sleep_status_from_log(
            ghost_log.values(),
            now_ts=now_after_blips,
            last_event=motion_last,
        )
        assert st_ignore_motion is not None
        self.assertEqual(st_ignore_motion.state, SLEEP_STATE_OUT_OF_BED)

        st_empty_pi = sleep_status_from_log([], now_ts=now_after_blips, last_event=pi_event)
        assert st_empty_pi is not None
        self.assertEqual(st_empty_pi.state, SLEEP_STATE_ATTENDED)
        self.assertEqual(st_empty_pi.format_badge(now_ts=now_after_blips), "Attended 8m")
        self.assertEqual(st_empty_pi.format_badge(now_ts=settled_pi_now), "")

        # Explicit uid / internal_key / confidence parsing and invalid / filtered payloads
        rich_last = parse_last_event(
            json.dumps(
                {
                    "uid": "v_custom",
                    "key": "VISIT",
                    "internal_key": "VISIT_FELL_ASLEEP",
                    "time": base + 10.0,
                    "confidence": 0.95,
                }
            )
        )
        assert rich_last is not None
        self.assertEqual(rich_last.uid, "v_custom")
        self.assertEqual(rich_last.detail_key, "VISIT_FELL_ASLEEP")
        self.assertEqual(rich_last.confidence, 0.95)

        self.assertIsNone(parse_last_event("not-json"))
        self.assertIsNone(parse_last_event("{}"))
        self.assertIsNone(parse_last_event("[]"))
        self.assertIsNone(parse_last_event(json.dumps({"time": True, "key": "VISIT"})))
        self.assertIsNone(parse_last_event(json.dumps({"time": 1e13, "key": "VISIT"})))
        self.assertIsNone(parse_last_event(json.dumps({"time": base, "key": "lowercase"})))
        self.assertIsNone(
            parse_last_event(
                json.dumps({"time": base, "key": "PARENT_INTERVENTION", "obsolete": True})
            )
        )
        self.assertIsNone(
            parse_last_event(
                json.dumps({"time": base, "key": "PARENT_INTERVENTION", "is_hidden": True})
            )
        )
        self.assertIsNone(
            parse_last_event(
                json.dumps(
                    {
                        "time": base,
                        "key": "PARENT_INTERVENTION",
                        "deleted_at": "2026-01-01T00:00:00Z",
                    }
                )
            )
        )

    def _wait_until(self, predicate: Any, timeout_sec: float = 3.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            self._app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for async QtNetwork event")

    def test_nanit_auth_client_and_sleep_poller_end_to_end(self) -> None:
        now_ts = int(time.time())
        state: dict[str, Any] = {
            "events_401_once": False,
            "refresh_expired": False,
            "feed_events": [
                {"uid": "ev_wake", "key": "WOKE_UP", "time": now_ts - 600},
            ],
        }

        class _FakeNanitHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/login":
                    if body.get("password") == "wrong":
                        self._send_json(401, {"error": "Invalid credentials"})
                        return
                    if not body.get("mfa_code"):
                        self._send_json(482, {"mfa_token": "mfa_tok_123", "phone_suffix": "4242"})
                        return
                    if body.get("mfa_code") == "0123" and body.get("mfa_token") == "mfa_tok_123":
                        self._send_json(
                            201,
                            {"access_token": "access_v1", "refresh_token": "refresh_v1"},
                        )
                        return
                    self._send_json(401, {"error": "Invalid MFA code"})
                    return
                if self.path == "/tokens/refresh":
                    if state["refresh_expired"]:
                        self._send_json(404, {"error": "Refresh token expired"})
                        return
                    self._send_json(
                        200,
                        {"access_token": "access_v2", "refresh_token": "refresh_v2"},
                    )
                    return
                self._send_json(404, {"error": "Not found"})

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                path = self.path.split("?", 1)[0]
                if path == "/babies":
                    if auth != "access_v1":
                        self._send_json(401, {"error": "Unauthorized"})
                        return
                    self._send_json(200, {"babies": [{"uid": "baby_xyz", "name": "Sam"}]})
                    return
                if path == "/babies/baby_xyz/events/last":
                    self._send_json(404, {"error": "Not found"})
                    return
                if path == "/babies/baby_xyz/events":
                    self._send_json(
                        200,
                        {
                            "events": [
                                {"uid": "ev_sleep", "key": "FELL_ASLEEP", "time": now_ts - 2400}
                            ]
                        },
                    )
                    return
                if path == "/babies/baby_xyz/feed":
                    if state["events_401_once"] and auth == "access_v1":
                        self._send_json(401, {"error": "Token expired"})
                        return
                    self._send_json(200, {"feed": state["feed_events"]})
                    return
                self._send_json(404, {"error": "Not found"})

        server = HTTPServer(("127.0.0.1", 0), _FakeNanitHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{port}"

        # 1. NanitAuthClient: bad password -> MFA required -> MFA verified
        auth_client = NanitAuthClient(base_url=base_url)
        failures: list[str] = []
        mfa_prompts: list[tuple[str, str]] = []
        authed: list[tuple[str, str]] = []
        auth_client.auth_failed.connect(failures.append)
        auth_client.mfa_required.connect(lambda tok, hint: mfa_prompts.append((tok, hint)))
        auth_client.authenticated.connect(lambda a, r: authed.append((a, r)))

        auth_client.login("parent@example.com", "wrong")
        self._wait_until(lambda: len(failures) == 1)
        self.assertIn("Invalid", failures[0])

        auth_client.login("parent@example.com", "secret")
        self._wait_until(lambda: len(mfa_prompts) == 1)
        self.assertEqual(mfa_prompts[0][0], "mfa_tok_123")
        self.assertIn("4242", mfa_prompts[0][1])

        auth_client.verify_mfa("parent@example.com", "secret", "mfa_tok_123", "0123")
        self._wait_until(lambda: len(authed) == 1)
        self.assertEqual(authed[0], ("access_v1", "refresh_v1"))

        # 2. SleepPoller: resolves baby_uid -> fetches /events -> 401 triggers refresh -> /feed
        poller = SleepPoller(interval_ms=60_000, base_url=base_url)
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        activities: list[tuple[float | None, float | None]] = []
        rotated: list[tuple[str, str]] = []
        resolved_uids: list[str] = []
        resolved_names: list[str] = []
        expired: list[str] = []
        poller.status_updated.connect(statuses.append)
        poller.activity_updated.connect(lambda m, s: activities.append((m, s)))
        poller.tokens_updated.connect(lambda a, r: rotated.append((a, r)))
        poller.baby_uid_resolved.connect(resolved_uids.append)
        poller.baby_name_resolved.connect(resolved_names.append)
        poller.auth_expired.connect(expired.append)

        poller.configure(access_token="access_v1", refresh_token="refresh_v1")
        self._wait_until(lambda: len(statuses) == 1 and len(activities) == 1)
        self.assertEqual(resolved_uids, ["baby_xyz"])
        self.assertEqual(resolved_names, ["Sam"])
        assert statuses[0] is not None
        self.assertEqual(statuses[0].state, SLEEP_STATE_ASLEEP)
        # Empty activity poll still emits (None, None) so the cloud source seeds cleanly
        self.assertEqual(activities[0], (None, None))

        # Next poll hits /feed with MOTION + SOUND, refreshes on 401, and emits activity timestamps
        state["events_401_once"] = True
        state["feed_events"] = [
            {"uid": "ev_wake", "key": "WOKE_UP", "time": now_ts - 600},
            {"uid": "ev_mot", "key": "MOTION", "time": now_ts - 20},
            {"uid": "ev_snd", "key": "SOUND", "time": now_ts - 10},
        ]
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 2 and len(activities) == 2)
        self.assertEqual(rotated, [("access_v2", "refresh_v2")])
        assert statuses[1] is not None
        self.assertEqual(statuses[1].state, SLEEP_STATE_AWAKE)
        self.assertEqual(activities[1], (float(now_ts - 20), float(now_ts - 10)))

        # Expired refresh token emits auth_expired cleanly
        state["refresh_expired"] = True
        poller._access_token = ""
        poller._poll_once()
        self._wait_until(lambda: len(expired) == 1)
        self.assertIsNone(statuses[-1])

        # 3. NanitLoginDialog UI state and password buffer clearing checks
        login_dlg = NanitLoginDialog(initial_email="parent@example.com")
        self.addCleanup(login_dlg.close)
        self.assertEqual(login_dlg.email_edit.text(), "parent@example.com")
        login_dlg.password_edit.setText("super-secret")
        login_dlg._on_mfa_required("mfa_tok_123", "Check email")
        self.assertEqual(login_dlg.submit_btn.text(), "Verify Code")
        self.assertFalse(login_dlg.email_edit.isEnabled())
        login_dlg.mfa_edit.setText("0123")
        login_dlg._on_authenticated("acc", "ref")
        self.assertEqual((login_dlg.access_token, login_dlg.refresh_token), ("acc", "ref"))
        self.assertEqual(login_dlg.password_edit.text(), "")
        self.assertEqual(login_dlg.mfa_edit.text(), "")

        cancel_dlg = NanitLoginDialog(initial_email="parent@example.com")
        self.addCleanup(cancel_dlg.close)
        cancel_dlg.password_edit.setText("secret-cancelled")
        cancel_dlg.reject()
        self.assertEqual(cancel_dlg.password_edit.text(), "")

    def test_motion_and_sound_activity_parsing_and_poller(self) -> None:
        self.assertEqual(format_activity_age(-2.0), "now")
        self.assertEqual(format_activity_age(45.0), "now")
        self.assertEqual(format_activity_age(60.0), "1m")
        self.assertEqual(format_activity_age(250.0), "4m")

        ev_url = derive_history_events_url(
            "http://192.168.1.50:8080/api/status", "baby/123?x=1", now_ts=1700001000
        )
        self.assertEqual(
            ev_url,
            "http://192.168.1.50:8080/api/history/events/baby%2F123%3Fx%3D1"
            "?start=1700000400&end=1700001060&limit=50",
        )

        # Accepts Go nil-slice null events cleanly and ignores non-finite/ms timestamps
        self.assertEqual(parse_history_events_payload('{"events": null, "count": 0}'), (None, None))
        raw_hist = (
            '{"baby_uid": "baby123", "events": ['
            '{"timestamp": 1000, "event_type": "motion"},'
            '{"timestamp": 1050, "event_type": "sound"},'
            '{"timestamp": 1120, "event_type": "MOTION"},'
            '{"timestamp": Infinity, "event_type": "motion"},'
            '{"timestamp": 1700000000000, "event_type": "sound"}'
            "]}"
        )
        self.assertEqual(parse_history_events_payload(raw_hist), (1120.0, 1050.0))
        self.assertIsNone(parse_history_events_payload("bad-json"))
        self.assertIsNone(parse_history_events_payload("{}"))

        cloud_events = parse_activity_events(
            json.dumps(
                {
                    "events": [
                        {"uid": "m1", "key": "MOTION", "time": 2000},
                        {"uid": "s1", "key": "SOUND", "time": 2040},
                        {"uid": "f1", "key": "FELL_ASLEEP", "time": 2050},
                    ]
                }
            )
        )
        assert cloud_events is not None
        self.assertEqual(extract_latest_activity(cloud_events), (2000.0, 2040.0))

        # End-to-end ActivityPoller: HTTP error & bad JSON don't wedge; empty poll seeds
        handler_state: dict[str, Any] = {"mode": "error", "events": None}

        class _EventsHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/api/history/events/baby123"):
                    mode = handler_state["mode"]
                    if mode == "error":
                        self.send_response(500)
                        self.end_headers()
                        return
                    if mode == "bad_json":
                        raw = b"not-json"
                    else:
                        raw = json.dumps(
                            {"baby_uid": "baby123", "events": handler_state["events"]}
                        ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        server = HTTPServer(("127.0.0.1", 0), _EventsHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        poller = ActivityPoller(interval_ms=60_000)
        self.addCleanup(poller.stop)
        received: list[tuple[float | None, float | None]] = []
        poller.activity_updated.connect(lambda m, s: received.append((m, s)))

        # HTTP 500 and malformed JSON do not emit or wedge future polls
        poller.configure(f"http://127.0.0.1:{port}/api/status", "baby123")
        self._wait_until(lambda: poller._active_reply is None)
        self.assertEqual(received, [])

        handler_state["mode"] = "bad_json"
        poller._poll_once()
        self._wait_until(lambda: poller._active_reply is None)
        self.assertEqual(received, [])

        handler_state["mode"] = "ok"
        poller._poll_once()
        self._wait_until(lambda: len(received) == 1)
        self.assertEqual(received[0], (None, None))

        handler_state["events"] = [
            {"timestamp": 1700000500, "event_type": "motion"},
            {"timestamp": 1700000540, "event_type": "sound"},
        ]
        # Rapid reconfigure exercises aborting an in-flight reply before starting a new one
        poller.configure(f"http://127.0.0.1:{port}/api/status", "baby123")
        poller.configure(f"http://127.0.0.1:{port}/api/status", "baby123")
        self._wait_until(lambda: len(received) == 2)
        self.assertEqual(received[1], (1700000500.0, 1700000540.0))

    def test_activity_seeding_dedupe_pulse_and_cloud_lifecycle(self) -> None:
        cfg = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/abc12345",
            demo_mode=False,
            show_sensors=False,
            show_sleep_status=False,
            show_activity_indicators=True,
            nanit_access_token="tok_a",
            nanit_refresh_token="tok_r",
        )
        with (
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
            mock.patch("nanit_pip.app.ActivityPoller.configure"),
            mock.patch("nanit_pip.app.SleepPoller.configure") as sleep_cfg,
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            win.show()
            self._app.processEvents()

            # SleepPoller still configures for cloud activity even when show_sleep_status is False
            self.assertEqual(sleep_cfg.call_count, 1)
            self.assertEqual(win._canvas._sleep_text, "")

            now = time.time()
            # Quiet initial poll from local seeds local without pulsing
            win._on_local_activity_events(None, None)
            self.assertIsNone(win._canvas._pulse_color)

            # Initial cloud poll with recent event seeds cloud without false startup pulse
            win._on_cloud_activity_events(now - 30.0, None)
            self.assertIsNone(win._canvas._pulse_color)
            self.assertEqual(win._canvas._motion_age_text, "now")

            # Cross-source skew (+2s within dedupe tolerance) does not pulse
            win._on_local_activity_events(now - 28.0, None)
            self.assertIsNone(win._canvas._pulse_color)

            # Distinct fresh motion triggers cyan pulse; sound takes amber priority
            win._on_local_activity_events(now - 5.0, None)
            mc = win._canvas._pulse_color
            assert mc is not None
            self.assertEqual((mc.red(), mc.green(), mc.blue()), (56, 189, 248))
            self.assertFalse(win._canvas.grab().isNull())

            win._on_cloud_activity_events(now - 4.0, now - 2.0)
            sc = win._canvas._pulse_color
            assert sc is not None
            self.assertEqual((sc.red(), sc.green(), sc.blue()), (251, 146, 60))
            self.assertFalse(win._canvas.grab().isNull())

            # Pulse expires cleanly when duration elapses
            win._canvas._pulse_started_at = time.monotonic() - 10.0
            win._canvas._on_pulse_tick()
            self.assertIsNone(win._canvas._pulse_color)
            self.assertFalse(win._canvas._pulse_timer.isActive())

            # Far-future clock skew (>60s ahead) is rejected; slight skew (+10s) clamps to "now"
            win._activity_by_source.clear()
            win._on_local_activity_events(now + 120.0, None)
            self.assertEqual(win._latest_activity_timestamps(), (None, None))
            self.assertIsNone(win._canvas._pulse_color)
            win._on_local_activity_events(now + 10.0, None)
            self.assertEqual(win._canvas._motion_age_text, "now")

            # Aged-but-visible event (150s < age < 300s) shows badge without pulsing
            win._canvas.clear_activity_pulse()
            win._activity_by_source.clear()
            win._on_cloud_activity_events(now - 200.0, None)
            self.assertEqual(win._canvas._motion_age_text, "3m")
            self.assertIsNone(win._canvas._pulse_color)

            # Toggling sleep status on while poller already runs does not restart SleepPoller
            win._set_show_sleep_status(True)
            self.assertEqual(sleep_cfg.call_count, 1)

            # Toggling activity off->on preserves cloud seed & badge while SleepPoller stays active
            win._canvas.trigger_activity_pulse("motion")
            win._set_show_activity_indicators(False)
            self.assertEqual(sleep_cfg.call_count, 1)
            self.assertEqual(win._canvas._motion_age_text, "")
            self.assertEqual(win._canvas._sound_age_text, "")
            self.assertIsNone(win._canvas._pulse_color)

            win._set_show_activity_indicators(True)
            self.assertEqual(sleep_cfg.call_count, 1)
            self.assertIn("cloud", win._seeded_activity_sources)
            self.assertEqual(win._canvas._motion_age_text, "3m")
            # Next genuine cloud event still pulses because cloud stayed seeded
            win._on_cloud_activity_events(now - 10.0, None)
            self.assertIsNotNone(win._canvas._pulse_color)

            # Auth expiry clears stale cloud activity badges and cloud-only baby name
            win._on_nanit_baby_name_resolved("Sam")
            self.assertEqual(win._canvas._baby_name, "Sam")
            win._set_show_baby_name(False)
            self.assertEqual(win._canvas._baby_name, "")
            win._set_show_baby_name(True)
            self.assertEqual(win._canvas._baby_name, "Sam")
            win._on_nanit_auth_expired("expired")
            self.assertEqual(win._canvas._motion_age_text, "")
            self.assertEqual(win._canvas._sound_age_text, "")
            self.assertEqual(win._canvas._baby_name, "")

    def test_baby_name_lookup_edge_cases_and_fallbacks(self) -> None:
        now_ts = int(time.time())
        state: dict[str, Any] = {
            "babies_status": 200,
            "babies": [
                {"uid": "b1", "name": "Leo"},
                {"uid": "b2", "name": "Maya"},
            ],
            "events_calls": 0,
            "babies_calls": 0,
        }

        class _MultiBabyHandler(BaseHTTPRequestHandler):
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
                if path == "/babies":
                    state["babies_calls"] += 1
                    if state["babies_status"] != 200:
                        self._send_json(state["babies_status"], {"error": "server error"})
                        return
                    self._send_json(200, {"babies": state["babies"]})
                    return
                if path.endswith("/events/last"):
                    self._send_json(404, {"error": "Not found"})
                    return
                if path.endswith("/events"):
                    state["events_calls"] += 1
                    self._send_json(
                        200,
                        {"events": [{"uid": "e1", "key": "FELL_ASLEEP", "time": now_ts - 600}]},
                    )
                    return
                if path.endswith("/feed"):
                    state["events_calls"] += 1
                    self._send_json(
                        200,
                        {"feed": [{"uid": "e1", "key": "FELL_ASLEEP", "time": now_ts - 600}]},
                    )
                    return
                if self.path == "/api/status":
                    baby = {"uid": "b2", "name": "Nova", "temperature": 0, "humidity": 0}
                    self._send_json(200, {"babies": [baby]})
                    return
                if self.path.startswith("/api/history/sensor/b2"):
                    self._send_json(
                        200,
                        {
                            "baby_uid": "b2",
                            "readings": [
                                {"timestamp": now_ts - 10, "temperature_celsius": 21.5},
                                {"timestamp": now_ts - 5, "humidity_percent": 49.0},
                            ],
                        },
                    )
                    return
                self.send_response(404)
                self.end_headers()

        server = HTTPServer(("127.0.0.1", 0), _MultiBabyHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        base_url = f"http://127.0.0.1:{port}"

        # 1. Matching pre-configured baby_uid resolves that specific baby's name (not babies[0])
        poller = SleepPoller(interval_ms=60_000, base_url=base_url)
        self.addCleanup(poller.stop)
        names: list[str] = []
        statuses: list[SleepStatus | None] = []
        poller.baby_name_resolved.connect(names.append)
        poller.status_updated.connect(statuses.append)

        poller.configure(
            access_token="tok", refresh_token="ref", baby_uid="b2", need_baby_name=True
        )
        self._wait_until(lambda: len(statuses) == 1)
        self.assertEqual(names, ["Maya"])

        # 2. Non-matching pre-configured baby_uid does NOT fall back to babies[0]'s name
        names.clear()
        statuses.clear()
        poller.configure(
            access_token="tok", refresh_token="ref", baby_uid="unknown_uid", need_baby_name=True
        )
        self._wait_until(lambda: len(statuses) == 1)
        self.assertEqual(names, [])

        # 3. Non-200 /babies does NOT stall /events when baby_uid is already known
        state["babies_status"] = 500
        statuses.clear()
        poller.configure(
            access_token="tok", refresh_token="ref", baby_uid="b2", need_baby_name=True
        )
        self._wait_until(lambda: len(statuses) == 1)
        self.assertTrue(poller._did_babies_lookup)

        # 3b. Re-calling configure() with the same baby_uid & need_baby_name=True retries /babies
        state["babies_status"] = 200
        names.clear()
        statuses.clear()
        poller.configure(
            access_token="tok2", refresh_token="ref2", baby_uid="b2", need_baby_name=True
        )
        self._wait_until(lambda: len(names) == 1 and len(statuses) == 1)
        self.assertEqual(names, ["Maya"])

        # 4. request_baby_name() triggers a fresh /babies lookup on demand
        state["babies_status"] = 200
        names.clear()
        poller.request_baby_name()
        self._wait_until(lambda: len(names) == 1 and poller._active_reply is None)
        self.assertEqual(names, ["Maya"])

        # 5. fetch_baby_name_once() fetches /babies without starting timer or calling /events
        events_before = state["events_calls"]
        names.clear()
        poller.fetch_baby_name_once(access_token="tok", refresh_token="ref", baby_uid="b2")
        self._wait_until(lambda: len(names) == 1)
        self.assertEqual(names, ["Maya"])
        self.assertFalse(poller._timer.isActive())
        self.assertEqual(state["events_calls"], events_before)

        # 6. SensorPoller preserves baby_name across /api/status -> /api/history/sensor fallback
        sensor_poller = SensorPoller(interval_ms=60_000)
        self.addCleanup(sensor_poller.stop)
        readings: list[SensorReading | None] = []
        sensor_poller.reading_updated.connect(readings.append)
        sensor_poller.configure(f"{base_url}/api/status", preferred_uid="b2")
        self._wait_until(lambda: len(readings) == 1)
        assert readings[0] is not None
        self.assertEqual(readings[0].baby_name, "Nova")
        self.assertAlmostEqual(readings[0].temperature_c or 0.0, 21.5, places=1)

        # 7. One-shot cloud baby-name lookup works when sleep & activity overlays are disabled,
        #    and open_settings() resets stale detected name before restarting SleepPoller
        cfg = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/b2",
            demo_mode=False,
            show_sensors=False,
            show_sleep_status=False,
            show_activity_indicators=False,
            show_baby_name=True,
            nanit_access_token="tok_a",
            nanit_refresh_token="tok_r",
        )
        with (
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
            mock.patch("nanit_pip.app.ActivityPoller.configure"),
            mock.patch("nanit_pip.app.SleepPoller.configure") as sleep_cfg,
            mock.patch("nanit_pip.app.SleepPoller.fetch_baby_name_once") as fetch_once,
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            self.assertEqual(sleep_cfg.call_count, 0)
            self.assertEqual(fetch_once.call_count, 1)

            # Re-authenticating via open_settings() clears stale name before computing need_name
            win._detected_baby_name = "OldBaby"
            win._config.show_sleep_status = True

            def _apply_new_auth(target_cfg: AppConfig) -> None:
                target_cfg.nanit_access_token = "tok_new"
                target_cfg.nanit_refresh_token = "ref_new"

            with (
                mock.patch("nanit_pip.app.SettingsDialog.exec", return_value=1),
                mock.patch(
                    "nanit_pip.app.SettingsDialog.apply_to_config",
                    side_effect=_apply_new_auth,
                ),
            ):
                win.open_settings()

            self.assertEqual(sleep_cfg.call_count, 1)
            self.assertTrue(sleep_cfg.call_args.kwargs["need_baby_name"])

    def test_sleep_poller_transient_refresh_failure_does_not_logout(self) -> None:
        now_ts = int(time.time())
        state: dict[str, Any] = {
            "refresh_status": 503,
            "refresh_body": None,
            "events_status_on_v2": 200,
            "refresh_calls": 0,
        }

        class _RefreshHandler(BaseHTTPRequestHandler):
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
                if self.path == "/tokens/refresh":
                    state["refresh_calls"] += 1
                    code = int(state["refresh_status"])
                    if state["refresh_body"] is not None:
                        self._send_raw(code, state["refresh_body"])
                    elif code == 200:
                        self._send_json(
                            200,
                            {"access_token": "access_v2", "refresh_token": "refresh_v2"},
                        )
                    else:
                        self._send_json(code, {"error": "Upstream unavailable"})
                    return
                self._send_json(404, {"error": "Not found"})

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                path = self.path.split("?", 1)[0]
                if path == "/babies/baby_1/events/last":
                    self._send_json(404, {"error": "Not found"})
                    return
                if path == "/babies/baby_1/events":
                    if auth != "access_v2":
                        self._send_json(401, {"error": "Expired"})
                        return
                    code = int(state["events_status_on_v2"])
                    if code != 200:
                        self._send_json(code, {"error": "Error"})
                        return
                    self._send_json(
                        200,
                        {"events": [{"uid": "ev_1", "key": "FELL_ASLEEP", "time": now_ts - 900}]},
                    )
                    return
                self._send_json(404, {"error": "Not found"})

        server = HTTPServer(("127.0.0.1", 0), _RefreshHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        poller = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller.stop)
        statuses: list[SleepStatus | None] = []
        rotated: list[tuple[str, str]] = []
        expired: list[str] = []
        poller.status_updated.connect(statuses.append)
        poller.tokens_updated.connect(lambda a, r: rotated.append((a, r)))
        poller.auth_expired.connect(expired.append)

        # Poll 1: /events -> 401 -> /tokens/refresh -> 503 (transient)
        poller.configure(access_token="access_v1", refresh_token="refresh_v1", baby_uid="baby_1")
        self._wait_until(lambda: state["refresh_calls"] == 1 and poller._active_reply is None)
        self.assertEqual(expired, [])
        self.assertFalse(poller._retried_after_refresh)
        self.assertEqual(poller._refresh_token, "refresh_v1")

        # Poll 2: malformed 200 JSON is transient (does not log out)
        state["refresh_status"] = 200
        state["refresh_body"] = b"not-json"
        poller._poll_once()
        self._wait_until(lambda: state["refresh_calls"] == 2 and poller._active_reply is None)
        self.assertEqual(expired, [])
        self.assertEqual(statuses, [])

        # Poll 3: 3rd consecutive transient refresh failure (missing tokens) clears stale status
        state["refresh_body"] = b'{"access_token": "only_one"}'
        poller._poll_once()
        self._wait_until(lambda: state["refresh_calls"] == 3 and poller._active_reply is None)
        self.assertEqual(expired, [])
        self.assertEqual(statuses, [None])
        self.assertEqual(poller._refresh_token, "refresh_v1")

        # Direct network_error=True on HTTP 200 refresh is also treated as transient
        poller._retried_after_refresh = True
        poller._handle_refresh_response(
            200,
            b'{"access_token": "a", "refresh_token": "r"}',
            network_error=True,
        )
        self.assertFalse(poller._retried_after_refresh)
        self.assertEqual(expired, [])

        # Poll 4: /tokens/refresh recovers -> retries /events -> succeeds without logging out
        state["refresh_status"] = 200
        state["refresh_body"] = None
        statuses.clear()
        poller._poll_once()
        self._wait_until(lambda: len(statuses) == 1 and len(rotated) == 1)
        self.assertEqual(expired, [])
        self.assertEqual(poller._consecutive_refresh_failures, 0)
        self.assertEqual(rotated[0], ("access_v2", "refresh_v2"))
        assert statuses[0] is not None
        self.assertEqual(statuses[0].state, SLEEP_STATE_ASLEEP)

        # Genuine post-refresh 401 logs out after exactly one refresh (no infinite loop)
        poller2 = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
        self.addCleanup(poller2.stop)
        expired2: list[str] = []
        poller2.auth_expired.connect(expired2.append)
        refresh_before = state["refresh_calls"]
        state["events_status_on_v2"] = 401
        poller2.configure(access_token="access_v1", refresh_token="refresh_v1", baby_uid="baby_1")
        self._wait_until(lambda: len(expired2) == 1)
        self.assertEqual(state["refresh_calls"], refresh_before + 1)

        # Non-transient 4xx (e.g. 400 / 403) on /tokens/refresh immediately expires auth
        for err_code in (400, 403):
            poller_err = SleepPoller(interval_ms=60_000, base_url=f"http://127.0.0.1:{port}")
            self.addCleanup(poller_err.stop)
            expired_err: list[str] = []
            poller_err.auth_expired.connect(expired_err.append)
            state["refresh_status"] = err_code
            state["refresh_body"] = None
            poller_err.configure(
                access_token="access_v1", refresh_token="refresh_v1", baby_uid="baby_1"
            )
            self._wait_until(expired_err.__len__)
            self.assertEqual(len(expired_err), 1)

    def test_sensor_poller_and_auth_client_ignore_stale_aborted_replies(self) -> None:
        release_first = threading.Event()
        first_started = threading.Event()
        first_finished = threading.Event()
        req_count = {"status": 0, "login": 0}

        class _RaceHandler(BaseHTTPRequestHandler):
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
                if self.path == "/api/status":
                    req_count["status"] += 1
                    if req_count["status"] == 1:
                        try:
                            first_started.set()
                            release_first.wait(timeout=2.0)
                            self._send_json(
                                200,
                                {"babies": [{"uid": "b1", "temperature": 19.0, "humidity": 40.0}]},
                            )
                        finally:
                            first_finished.set()
                        return
                    self._send_json(
                        200,
                        {"babies": [{"uid": "b2", "temperature": 22.5, "humidity": 55.0}]},
                    )
                    return
                self._send_json(404, {})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/login":
                    req_count["login"] += 1
                    if req_count["login"] == 1:
                        try:
                            first_started.set()
                            release_first.wait(timeout=2.0)
                            self._send_json(401, {"error": "Stale error"})
                        finally:
                            first_finished.set()
                        return
                    self._send_json(
                        201,
                        {"access_token": "fresh_acc", "refresh_token": "fresh_ref"},
                    )
                    return
                self._send_json(404, {})

        server = ThreadingHTTPServer(("127.0.0.1", 0), _RaceHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(release_first.set)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{port}"

        # 1. SensorPoller: aborting in-flight request via reconfigure must not poison new request
        sp = SensorPoller(interval_ms=60_000)
        self.addCleanup(sp.stop)
        readings: list[SensorReading | None] = []
        sp.reading_updated.connect(readings.append)
        sp.configure(f"{base_url}/api/status", preferred_uid="b1")
        self._wait_until(first_started.is_set)
        sp.configure(f"{base_url}/api/status", preferred_uid="b2")
        release_first.set()
        self._wait_until(lambda: len(readings) == 1 and first_finished.is_set())
        self._app.processEvents()
        self.assertEqual(len(readings), 1)
        assert readings[0] is not None
        self.assertEqual(readings[0].baby_uid, "b2")
        self.assertEqual(sp._consecutive_errors, 0)

        # 2. NanitAuthClient: starting a second login cancels the first without emitting auth_failed
        first_started.clear()
        first_finished.clear()
        release_first.clear()
        auth = NanitAuthClient(base_url=base_url)
        self.addCleanup(auth.cancel)
        failures: list[str] = []
        authed: list[tuple[str, str]] = []
        auth.auth_failed.connect(failures.append)
        auth.authenticated.connect(lambda a, r: authed.append((a, r)))
        auth.login("parent@example.com", "old")
        self._wait_until(first_started.is_set)
        auth.login("parent@example.com", "new")
        release_first.set()
        self._wait_until(lambda: len(authed) == 1 and first_finished.is_set())
        self._app.processEvents()
        self.assertEqual(len(authed), 1)
        self.assertEqual(authed[0], ("fresh_acc", "fresh_ref"))
        self.assertEqual(failures, [])

    def test_reconnect_backoff_watchdog_and_window_lifecycle(self) -> None:
        cfg = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/abc12345",
            demo_mode=False,
            show_sensors=False,
            show_sleep_status=False,
            show_activity_indicators=False,
            stale_timeout_sec=10,
        )
        with (
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)

            # 1. Paired error + EndOfMedia does not double-increment backoff or clobber status
            win._schedule_reconnect("Stream error (timeout)")
            self.assertEqual(win._reconnect_attempt, 1)
            self.assertTrue(win._reconnect_timer.isActive())
            self.assertEqual(
                win._canvas._status_text,
                "Stream error (timeout) — reconnecting in 2s",
            )
            win._schedule_reconnect("Stream ended")
            self.assertEqual(win._reconnect_attempt, 1)
            self.assertEqual(
                win._canvas._status_text,
                "Stream error (timeout) — reconnecting in 2s",
            )

            # 2. Reconnecting after a prior frame resets _has_received_frame so slow reconnect
            #    does not falsely show "Feed frozen" at 4s; post-frame stalls still trigger properly
            win._reconnect_timer.stop()
            win._has_received_frame = True
            win._last_frame_at = time.monotonic() - 12.0
            win._connect_stream(reconnecting=True)
            self.assertFalse(win._has_received_frame)
            win._stream_started_at = time.monotonic() - 5.0
            win._on_watchdog_tick()
            self.assertEqual(win._canvas._badge_label, "Reconnecting")
            self.assertNotIn("Feed frozen", win._canvas._status_text)

            win._has_received_frame = True
            win._last_frame_at = time.monotonic() - 5.0
            win._on_watchdog_tick()
            self.assertIn("Feed frozen", win._canvas._status_text)

            win._last_frame_at = time.monotonic() - 11.0
            win._on_watchdog_tick()
            self.assertIn("Stream stalled", win._canvas._status_text)
            self.assertTrue(win._reconnect_timer.isActive())
            win._reconnect_timer.stop()

            # 3. _show_from_tray() triggers schedule_kwin_sync once whether hidden or visible
            with mock.patch.object(win, "schedule_kwin_sync") as kwin_sync:
                win.hide()
                win._show_from_tray()
                self._app.processEvents()
                self.assertEqual(kwin_sync.call_count, 1)
                win._show_from_tray()
                self._app.processEvents()
                self.assertEqual(kwin_sync.call_count, 2)

            # 4. Closing with a visible tray hides to tray and updates menu label without quitting
            fake_tray = mock.MagicMock()
            fake_tray.isVisible.return_value = True
            fake_action = mock.MagicMock()
            win._tray = fake_tray
            win._act_show_hide = fake_action
            win.close()
            self.assertFalse(win.isVisible())
            self.assertFalse(win._quitting)
            fake_action.setText.assert_called_with("Show PiP Window")

            # 5. Session logout (commitDataRequest) allows closeEvent to accept even with tray
            win.show()
            win._on_commit_data_request(object())
            self.assertTrue(win._quitting)
            self.assertFalse(win._watchdog_timer.isActive())
            win.close()
            self.assertFalse(win.isVisible())

            # 6. Closing when tray exists but is hidden quits cleanly instead of trapping window
            win2 = NanitPipWindow(cfg)
            self.addCleanup(win2.close)
            hidden_tray = mock.MagicMock()
            hidden_tray.isVisible.return_value = False
            win2._tray = hidden_tray
            win2.show()
            win2._reconnect_timer.start(5000)
            win2._hud_hide_timer.start(5000)
            win2._resize_save_timer.start(5000)
            win2._aspect_snap_timer.start(5000)
            win2._pos_query_timer.start(5000)
            win2._demo_timer.start(5000)
            with mock.patch.object(self._app, "quit") as app_quit:
                win2.close()
                app_quit.assert_called_once()
            self.assertTrue(win2._quitting)
            self.assertFalse(win2.isVisible())
            for timer in (
                win2._watchdog_timer,
                win2._reconnect_timer,
                win2._sleep_tick_timer,
                win2._hud_hide_timer,
                win2._resize_save_timer,
                win2._aspect_snap_timer,
                win2._pos_query_timer,
                win2._demo_timer,
            ):
                self.assertFalse(timer.isActive())
            # Quitting guards prevent re-arming reconnect/KWin during shutdown
            win2._schedule_reconnect("Late error")
            self.assertFalse(win2._reconnect_timer.isActive())
            with mock.patch("nanit_pip.app.apply_window_state") as apply_kwin:
                win2._kwin_available = True
                win2._apply_kwin_state(restore_position=True)
                apply_kwin.assert_not_called()

            # 7. Closing with KWin enabled defers finalize_quit in normal mode, immediate in crop
            win3 = NanitPipWindow(cfg)
            self.addCleanup(win3.close)
            win3._tray = None
            win3._kwin_available = True
            with (
                mock.patch("nanit_pip.app.arm_window_placement"),
                mock.patch.object(win3, "schedule_kwin_sync"),
            ):
                win3.show()
            with (
                mock.patch.object(win3, "_capture_window_position") as cap_pos,
                mock.patch("nanit_pip.app.QTimer.singleShot") as single_shot,
            ):
                win3.close()
                cap_pos.assert_called_once()
                single_shot.assert_called_once_with(180, win3._finalize_quit)
                self.assertTrue(win3._quitting)
                self.assertFalse(win3._watchdog_timer.isActive())
                self.assertFalse(win3._reconnect_timer.isActive())
            with mock.patch.object(self._app, "quit") as app_quit:
                win3._finalize_quit()
                app_quit.assert_called_once()
            self.assertFalse(win3.isVisible())

            win4 = NanitPipWindow(cfg)
            self.addCleanup(win4.close)
            win4._tray = None
            win4._kwin_available = True
            with (
                mock.patch("nanit_pip.app.arm_window_placement"),
                mock.patch.object(win4, "schedule_kwin_sync"),
            ):
                win4.show()
            win4._canvas.set_crop_mode(True)
            with (
                mock.patch.object(win4, "_capture_window_position") as cap_pos,
                mock.patch.object(self._app, "quit") as app_quit,
            ):
                win4.close()
                cap_pos.assert_not_called()
                app_quit.assert_called_once()
            self.assertTrue(win4._quitting)
            self.assertFalse(win4.isVisible())


if __name__ == "__main__":
    unittest.main()
