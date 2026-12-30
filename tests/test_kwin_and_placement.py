"""Tests for KF6 blur ABI safety, deferred KWin script cleanup, and screen clamping."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication, QRect
from PySide6.QtWidgets import QApplication

from nanit_pip import kwin
from nanit_pip.app import NanitPipWindow, _clamp_position_to_screens
from nanit_pip.config import AppConfig


class KWinBlurCleanupAndPlacementTests(unittest.TestCase):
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
        self.addCleanup(kwin.cleanup_pending_scripts)

    def test_blur_loader_skips_system_kf6_when_frozen_or_bundled_qt(self) -> None:
        with mock.patch.object(kwin.sys, "frozen", True, create=True):
            self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        with tempfile.TemporaryDirectory() as td:
            fake_pkg = Path(td) / "PySide6"
            (fake_pkg / "Qt" / "lib").mkdir(parents=True)
            fake_init = fake_pkg / "__init__.py"
            fake_init.write_text("", encoding="utf-8")
            fake_mod = SimpleNamespace(__file__=str(fake_init))
            with (
                mock.patch.object(kwin.sys, "platform", "linux"),
                mock.patch.object(kwin.sys, "frozen", False, create=True),
                mock.patch.dict("sys.modules", {"PySide6": fake_mod}),
            ):
                self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        fake_maps = "7f0000000000-7f0000001000 r-xp 00000000 00:00 1 /opt/venv/libQt6Gui.so.6\n"
        with (
            mock.patch.object(kwin.sys, "platform", "linux"),
            mock.patch.object(kwin.sys, "frozen", False, create=True),
            mock.patch("nanit_pip.kwin.Path.is_dir", return_value=False),
            mock.patch("nanit_pip.kwin.Path.read_text", return_value=fake_maps),
        ):
            self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        # _load_blur_fn never calls ctypes.CDLL when safety check fails
        with (
            mock.patch.object(kwin, "_BLUR_LOADED", False),
            mock.patch.object(kwin, "_BLUR_FN", None),
            mock.patch.object(kwin, "_is_safe_for_system_kf6_blur", return_value=False),
            mock.patch("nanit_pip.kwin.ctypes.CDLL") as cdll_mock,
        ):
            self.assertIsNone(kwin._load_blur_fn())
            cdll_mock.assert_not_called()

    def test_opaque_window_does_not_invoke_set_blur_behind(self) -> None:
        cfg = AppConfig(demo_mode=True, opacity=1.0, show_sensors=False)
        with mock.patch("nanit_pip.app.set_blur_behind", return_value=True) as blur_mock:
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            win.show()
            self._app.processEvents()
            blur_mock.assert_not_called()

            # Lowering opacity enables blur; restoring opacity=1.0 disables it once
            win._apply_surface_opacity(0.7)
            self.assertEqual(blur_mock.call_count, 1)
            self.assertTrue(blur_mock.call_args.args[1])
            self.assertTrue(win._blur_enabled)

            win._apply_surface_opacity(1.0)
            self.assertEqual(blur_mock.call_count, 2)
            self.assertFalse(blur_mock.call_args.args[1])
            self.assertFalse(win._blur_enabled)

            # Subsequent 100% opacity calls do not call set_blur_behind again
            win._apply_surface_opacity(1.0)
            self.assertEqual(blur_mock.call_count, 2)

    def test_cleanup_pending_scripts_unloads_and_unlinks_before_timer_fires(self) -> None:
        class _FakeMsg:
            def __init__(self, msg_type: int, args: list[object] | None = None) -> None:
                self._type = msg_type
                self._args = args or []

            def type(self) -> int:
                return self._type

            def arguments(self) -> list[object]:
                return self._args

            def errorMessage(self) -> str:
                return ""

        class _FakeMsgType:
            ErrorMessage = 3
            ReplyMessage = 2

        class _FakeBus:
            def isConnected(self) -> bool:
                return True

        unload_calls: list[str] = []

        class _FakeIface:
            def __init__(self, service: str, path: str, iface: str, bus: object) -> None:
                self._path = path

            def isValid(self) -> bool:
                return True

            def call(self, method: str, *args: object) -> _FakeMsg:
                if method == "loadScript":
                    return _FakeMsg(_FakeMsgType.ReplyMessage, [7])
                if method == "unloadScript":
                    unload_calls.append(str(args[0]))
                    return _FakeMsg(_FakeMsgType.ReplyMessage)
                return _FakeMsg(_FakeMsgType.ReplyMessage)

        fake_conn = mock.MagicMock()
        fake_conn.sessionBus.return_value = _FakeBus()
        fake_qdbus_msg = mock.MagicMock()
        fake_qdbus_msg.MessageType = _FakeMsgType

        with (
            mock.patch.object(kwin, "QDBusConnection", fake_conn),
            mock.patch.object(kwin, "QDBusInterface", _FakeIface),
            mock.patch.object(kwin, "QDBusMessage", fake_qdbus_msg),
        ):
            res = kwin._run_kwin_js("/* test */", defer_unload_ms=5000)
            self.assertTrue(res.ok)
            self.assertEqual(len(kwin._PENDING_CLEANUPS), 1)
            plugin_name, (tmp_path, timer) = next(iter(kwin._PENDING_CLEANUPS.items()))
            self.assertTrue(Path(tmp_path).exists())
            assert timer is not None
            self.assertTrue(timer.isActive())

            # Synchronous cleanup on quit unloads script, stops timer, and deletes temp file
            kwin.cleanup_pending_scripts()
            self.assertEqual(kwin._PENDING_CLEANUPS, {})
            self.assertEqual(unload_calls, [plugin_name])
            self.assertFalse(Path(tmp_path).exists())
            self.assertFalse(timer.isActive())

            # Calling again is idempotent
            kwin.cleanup_pending_scripts()
            self.assertEqual(unload_calls, [plugin_name])

    def test_finalize_quit_calls_cleanup_pending_scripts(self) -> None:
        cfg = AppConfig(demo_mode=True, show_sensors=False)
        win = NanitPipWindow(cfg)
        self.addCleanup(win.close)
        with (
            mock.patch("nanit_pip.app.cleanup_pending_scripts") as cleanup_mock,
            mock.patch.object(self._app, "quit"),
        ):
            win._finalize_quit()
            cleanup_mock.assert_called_once()

    def test_clamp_position_to_screens_rescues_offscreen_window(self) -> None:
        primary = QRect(0, 0, 1920, 1080)
        secondary = QRect(1920, 0, 2560, 1440)

        # On-screen position on secondary monitor is preserved
        self.assertEqual(
            _clamp_position_to_screens(2100, 120, 440, 280, [primary, secondary]),
            (2100, 120),
        )

        # After secondary monitor is unplugged, off-screen coords clamp onto primary monitor
        self.assertEqual(
            _clamp_position_to_screens(2500, 200, 440, 280, [primary]),
            (1920 - 440, 200),
        )

        # Negative off-screen coordinates clamp to top-left
        self.assertEqual(
            _clamp_position_to_screens(-1000, -500, 440, 280, [primary]),
            (0, 0),
        )

        # Barely peeking window (<80px visible) is rescued fully onto the screen
        self.assertEqual(
            _clamp_position_to_screens(1900, 100, 440, 280, [primary]),
            (1920 - 440, 100),
        )

        # Empty screen list returns original coordinates safely
        self.assertEqual(_clamp_position_to_screens(500, 300, 440, 280, []), (500, 300))


if __name__ == "__main__":
    unittest.main()
