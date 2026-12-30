"""Tests for KF6 blur ABI safety, deferred KWin script cleanup, and screen clamping."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication, QRect
from PySide6.QtGui import QGuiApplication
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

    def test_blur_loader_abi_safety_guard(self) -> None:
        # 1. Offscreen platform fails closed
        self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        # 2. Frozen PyInstaller bundle fails closed
        with (
            mock.patch.object(kwin.sys, "frozen", True, create=True),
            mock.patch.object(QGuiApplication, "platformName", return_value="wayland"),
        ):
            self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        # 3. PySide6 pip wheel with bundled Qt/lib fails closed
        with tempfile.TemporaryDirectory() as td:
            fake_pkg = Path(td) / "PySide6"
            (fake_pkg / "Qt" / "lib").mkdir(parents=True)
            fake_init = fake_pkg / "__init__.py"
            fake_init.write_text("", encoding="utf-8")
            fake_mod = SimpleNamespace(__file__=str(fake_init))
            with (
                mock.patch.object(kwin.sys, "platform", "linux"),
                mock.patch.object(kwin.sys, "frozen", False, create=True),
                mock.patch.object(QGuiApplication, "platformName", return_value="wayland"),
                mock.patch.dict("sys.modules", {"PySide6": fake_mod}),
            ):
                self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        # 4. Non-system libQt6Gui.so or site-packages mapping fails closed
        for bad_path in (
            "/opt/venv/libQt6Gui.so.6",
            "/usr/lib/python3.13/site-packages/PySide6/Qt/lib/libQt6Gui.so.6",
        ):
            fake_maps = f"7f0000000000-7f0000001000 r-xp 00000000 00:00 1 {bad_path}\n"
            with (
                mock.patch.object(kwin.sys, "platform", "linux"),
                mock.patch.object(kwin.sys, "frozen", False, create=True),
                mock.patch.object(QGuiApplication, "platformName", return_value="wayland"),
                mock.patch("nanit_pip.kwin.Path.is_dir", return_value=False),
                mock.patch("nanit_pip.kwin.Path.read_text", return_value=fake_maps),
            ):
                self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        # 5. Unreadable /proc/self/maps or missing libQt6Gui.so fails closed
        with (
            mock.patch.object(kwin.sys, "platform", "linux"),
            mock.patch.object(kwin.sys, "frozen", False, create=True),
            mock.patch.object(QGuiApplication, "platformName", return_value="wayland"),
            mock.patch("nanit_pip.kwin.Path.is_dir", return_value=False),
            mock.patch("nanit_pip.kwin.Path.read_text", side_effect=OSError("denied")),
        ):
            self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        with (
            mock.patch.object(kwin.sys, "platform", "linux"),
            mock.patch.object(kwin.sys, "frozen", False, create=True),
            mock.patch.object(QGuiApplication, "platformName", return_value="wayland"),
            mock.patch("nanit_pip.kwin.Path.is_dir", return_value=False),
            mock.patch("nanit_pip.kwin.Path.read_text", return_value=""),
        ):
            self.assertFalse(kwin._is_safe_for_system_kf6_blur())

        # 6. Genuine system /usr/lib64/libQt6Gui.so.6 on Wayland returns True
        sys_maps = "7f0000000000-7f0000001000 r-xp 00000000 00:00 1 /usr/lib64/libQt6Gui.so.6\n"
        with (
            mock.patch.object(kwin.sys, "platform", "linux"),
            mock.patch.object(kwin.sys, "frozen", False, create=True),
            mock.patch.object(QGuiApplication, "platformName", return_value="wayland"),
            mock.patch("nanit_pip.kwin.Path.is_dir", return_value=False),
            mock.patch("nanit_pip.kwin.Path.read_text", return_value=sys_maps),
        ):
            self.assertTrue(kwin._is_safe_for_system_kf6_blur())

        # 7. _load_blur_fn never calls ctypes.CDLL when safety check fails
        with (
            mock.patch.object(kwin, "_BLUR_LOADED", False),
            mock.patch.object(kwin, "_BLUR_FN", None),
            mock.patch.object(kwin, "_is_safe_for_system_kf6_blur", return_value=False),
            mock.patch("nanit_pip.kwin.ctypes.CDLL") as cdll_mock,
        ):
            self.assertIsNone(kwin._load_blur_fn())
            cdll_mock.assert_not_called()

    def test_opaque_window_and_crop_mode_blur_transitions(self) -> None:
        cfg = AppConfig(demo_mode=True, opacity=1.0, show_sensors=False)
        with mock.patch("nanit_pip.app.set_blur_behind", return_value=True) as blur_mock:
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)
            win.show()
            self._app.processEvents()
            blur_mock.assert_not_called()

            # Lowering opacity enables blur; entering crop mode disables it; cancel restores it
            win._config.opacity = 0.7
            win._apply_surface_opacity(0.7)
            self.assertEqual(blur_mock.call_count, 1)
            self.assertTrue(blur_mock.call_args.args[1])
            self.assertTrue(win._blur_enabled)

            win._enter_crop_mode()
            self.assertEqual(blur_mock.call_count, 2)
            self.assertFalse(blur_mock.call_args.args[1])
            self.assertFalse(win._blur_enabled)

            win._cancel_crop_mode()
            self.assertEqual(blur_mock.call_count, 3)
            self.assertTrue(blur_mock.call_args.args[1])
            self.assertTrue(win._blur_enabled)

            # Restoring opacity=1.0 disables blur once and stays quiet on repeated 1.0 calls
            win._apply_surface_opacity(1.0)
            self.assertEqual(blur_mock.call_count, 4)
            self.assertFalse(blur_mock.call_args.args[1])
            self.assertFalse(win._blur_enabled)

            win._apply_surface_opacity(1.0)
            self.assertEqual(blur_mock.call_count, 4)

    def test_cleanup_pending_scripts_synchronous_timer_and_error_resilience(self) -> None:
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
        fail_unload = {"enabled": False}

        class _FakeIface:
            def __init__(self, service: str, path: str, iface: str, bus: object) -> None:
                self._path = path

            def isValid(self) -> bool:
                return True

            def call(self, method: str, *args: object) -> _FakeMsg:
                if method == "loadScript":
                    return _FakeMsg(_FakeMsgType.ReplyMessage, [7])
                if method == "unloadScript":
                    if fail_unload["enabled"]:
                        raise RuntimeError("D-Bus disconnected")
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
            # 1. Synchronous cleanup unloads script, stops timer, and deletes temp file
            res = kwin._run_kwin_js("/* test */", defer_unload_ms=5000)
            self.assertTrue(res.ok)
            self.assertEqual(len(kwin._PENDING_CLEANUPS), 1)
            plugin_name, (tmp_path, timer) = next(iter(kwin._PENDING_CLEANUPS.items()))
            self.assertTrue(Path(tmp_path).exists())
            self.assertTrue(timer.isActive())

            kwin.cleanup_pending_scripts()
            self.assertEqual(kwin._PENDING_CLEANUPS, {})
            self.assertEqual(unload_calls, [plugin_name])
            self.assertFalse(Path(tmp_path).exists())
            self.assertFalse(timer.isActive())

            # Calling again is idempotent
            kwin.cleanup_pending_scripts()
            self.assertEqual(unload_calls, [plugin_name])

            # 2. Natural timer expiry cleans up automatically
            res2 = kwin._run_kwin_js("/* auto */", defer_unload_ms=25)
            self.assertTrue(res2.ok)
            plugin_name2, (tmp_path2, _) = next(iter(kwin._PENDING_CLEANUPS.items()))
            deadline = time.monotonic() + 2.0
            while kwin._PENDING_CLEANUPS and time.monotonic() < deadline:
                self._app.processEvents()
                time.sleep(0.01)
            self.assertEqual(kwin._PENDING_CLEANUPS, {})
            self.assertIn(plugin_name2, unload_calls)
            self.assertFalse(Path(tmp_path2).exists())

            # 3. D-Bus errors during unload still unlink temp file and never raise
            res3 = kwin._run_kwin_js("/* err */", defer_unload_ms=5000)
            self.assertTrue(res3.ok)
            _, (tmp_path3, _) = next(iter(kwin._PENDING_CLEANUPS.items()))
            fail_unload["enabled"] = True
            kwin.cleanup_pending_scripts()
            self.assertEqual(kwin._PENDING_CLEANUPS, {})
            self.assertFalse(Path(tmp_path3).exists())

    def test_quit_and_about_to_quit_call_cleanup_pending_scripts(self) -> None:
        cfg = AppConfig(demo_mode=True, show_sensors=False)
        win = NanitPipWindow(cfg)
        self.addCleanup(win.close)
        with (
            mock.patch("nanit_pip.app.cleanup_pending_scripts") as cleanup_mock,
            mock.patch.object(self._app, "quit"),
        ):
            win._finalize_quit()
            cleanup_mock.assert_called_once()

        win2 = NanitPipWindow(cfg)
        self.addCleanup(win2.close)
        with mock.patch("nanit_pip.app.cleanup_pending_scripts") as cleanup_mock:
            win2._on_app_about_to_quit()
            cleanup_mock.assert_called_once()

    def test_clamp_position_to_screens_handles_multi_monitor_and_extreme_coords(self) -> None:
        primary = QRect(0, 0, 1920, 1080)
        secondary = QRect(1920, 0, 2560, 1440)
        left_monitor = QRect(-1920, 0, 1920, 1080)

        # On-screen position on secondary or negative-coordinate left monitor is preserved
        self.assertEqual(
            _clamp_position_to_screens(2100, 120, 440, 280, [primary, secondary]),
            (2100, 120),
        )
        self.assertEqual(
            _clamp_position_to_screens(-1600, 100, 440, 280, [left_monitor, primary]),
            (-1600, 100),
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

        # Int32-edge coordinates do not overflow QRect and still clamp onto screen
        self.assertEqual(
            _clamp_position_to_screens(2147483647, 0, 440, 280, [primary]),
            (1920 - 440, 0),
        )

        # Window larger than screen clamps to screen top-left without inverting bounds
        tiny_screen = QRect(100, 50, 300, 200)
        self.assertEqual(
            _clamp_position_to_screens(900, 900, 440, 280, [tiny_screen]),
            (100, 50),
        )

        # Empty screen list returns original coordinates safely
        self.assertEqual(_clamp_position_to_screens(500, 300, 440, 280, []), (500, 300))


if __name__ == "__main__":
    unittest.main()
