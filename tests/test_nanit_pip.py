"""Automated headless tests for Nanit PiP."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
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
from nanit_pip.config import AppConfig, CropRect
from nanit_pip.demo import render_demo_frame
from nanit_pip.kwin import (
    KWinPositionReceiver,
    _build_arm_placement_js,
    _build_kwin_js,
)
from nanit_pip.sensors import (
    SensorReading,
    derive_history_sensor_url,
    derive_status_url,
    extract_baby_uid,
    parse_history_payload,
    parse_status_payload,
)
from nanit_pip.settings_dialog import SettingsDialog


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

    def test_config_roundtrip_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = AppConfig(
                stream_url="rtmp://192.168.1.100:1935/local/baby123",
                api_url="http://192.168.1.100:8085",
                show_sensors=True,
                temperature_unit="C",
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
            loaded = AppConfig.load(cfg_path)
            self.assertEqual(loaded.stream_url, cfg.stream_url)
            self.assertEqual(loaded.api_url, "http://192.168.1.100:8085")
            self.assertTrue(loaded.show_sensors)
            self.assertEqual(loaded.temperature_unit, "C")
            self.assertEqual(loaded.crop, CropRect(0.25, 0.15, 0.5, 0.6))
            self.assertEqual((loaded.window_x, loaded.window_y), (1420, 84))
            self.assertAlmostEqual(loaded.opacity, 0.75, places=4)
            self.assertFalse(loaded.muted)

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
            '{"uid": "other1", "temperature": 18.0, "humidity": 40.0},'
            '{"uid": "abc12345", "temperature": 21.0, "humidity": 49.6, "is_night": true}'
            "]}"
        )
        reading = parse_status_payload(payload, preferred_uid="abc12345")
        assert reading is not None
        self.assertEqual(reading.baby_uid, "abc12345")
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

        # Demo mode populates sensor badge and respects unit changes
        self.assertIn("°F", win._canvas._sensor_text)
        self.assertIn("%", win._canvas._sensor_text)
        win._on_sensor_reading(SensorReading(temperature_c=20.0, humidity=52.0))
        self.assertEqual(win._canvas._sensor_text, "68.0°F · 52%")

        # Settings dialog live preview signal & apply
        dlg = SettingsDialog(cfg, win)
        seen: list[float] = []
        dlg.opacity_changed.connect(seen.append)
        dlg.opacity_slider.setValue(85)
        dlg.unit_combo.setCurrentIndex(1)
        self.assertTrue(seen)
        self.assertAlmostEqual(seen[-1], 0.85, places=4)
        dlg.apply_to_config(cfg)
        self.assertAlmostEqual(cfg.opacity, 0.85, places=4)
        self.assertEqual(cfg.temperature_unit, "C")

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


if __name__ == "__main__":
    unittest.main()
