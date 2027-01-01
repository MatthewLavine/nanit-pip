"""Tests for Nanit PiP restart menu actions and process relaunch lifecycle."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from nanit_pip.app import (
    NanitPipWindow,
    _restart_env,
    build_restart_command,
    spawn_restarted_process,
)
from nanit_pip.config import AppConfig


class RestartTests(unittest.TestCase):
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

    def test_build_restart_command_and_env_modes(self) -> None:
        # 1. Source / repo launch derives --demo from current runtime state
        self.assertEqual(
            build_restart_command(
                demo_mode=False,
                executable="/usr/bin/python3",
                frozen=False,
                environ={},
            ),
            ["/usr/bin/python3", "-m", "nanit_pip"],
        )
        self.assertEqual(
            build_restart_command(
                demo_mode=True,
                executable="/usr/bin/python3",
                frozen=False,
                environ={},
            ),
            ["/usr/bin/python3", "-m", "nanit_pip", "--demo"],
        )

        # 2. Frozen PyInstaller binary uses executable directly
        self.assertEqual(
            build_restart_command(
                demo_mode=True,
                executable="/opt/nanit-pip/nanit-pip",
                frozen=True,
                environ={},
            ),
            ["/opt/nanit-pip/nanit-pip", "--demo"],
        )

        # 3. Frozen AppImage uses APPIMAGE only when executable resides inside APPDIR
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            appimage = root / "nanit-pip.AppImage"
            appimage.write_bytes(b"")
            appdir = root / "mount_nanit"
            nested_exe = appdir / "usr" / "bin" / "nanit-pip" / "nanit-pip"
            nested_exe.parent.mkdir(parents=True)
            nested_exe.write_bytes(b"")
            other_exe = root / "standalone" / "nanit-pip"
            other_exe.parent.mkdir(parents=True)
            other_exe.write_bytes(b"")

            self.assertEqual(
                build_restart_command(
                    demo_mode=True,
                    executable=str(nested_exe),
                    frozen=True,
                    environ={"APPIMAGE": str(appimage), "APPDIR": str(appdir)},
                ),
                [str(appimage), "--demo"],
            )
            # Standalone frozen binary launched from an AppImage terminal is NOT hijacked
            self.assertEqual(
                build_restart_command(
                    demo_mode=False,
                    executable=str(other_exe),
                    frozen=True,
                    environ={"APPIMAGE": str(appimage), "APPDIR": str(appdir)},
                ),
                [str(other_exe)],
            )
            # Non-frozen run ignores outer APPIMAGE
            self.assertEqual(
                build_restart_command(
                    demo_mode=True,
                    executable="/usr/bin/python3",
                    frozen=False,
                    environ={"APPIMAGE": str(appimage), "APPDIR": str(appdir)},
                ),
                ["/usr/bin/python3", "-m", "nanit_pip", "--demo"],
            )
            # Missing APPIMAGE falls back to executable
            self.assertEqual(
                build_restart_command(
                    demo_mode=False,
                    executable=str(nested_exe),
                    frozen=True,
                    environ={"APPIMAGE": str(root / "missing.AppImage"), "APPDIR": str(appdir)},
                ),
                [str(nested_exe)],
            )

        # 4. _restart_env sets PYINSTALLER_RESET_ENVIRONMENT and cleans LD_LIBRARY_PATH when frozen
        src_env = _restart_env({"LD_LIBRARY_PATH": "/custom"}, frozen=False)
        self.assertEqual(src_env["LD_LIBRARY_PATH"], "/custom")
        self.assertNotIn("PYINSTALLER_RESET_ENVIRONMENT", src_env)

        restored_env = _restart_env(
            {"LD_LIBRARY_PATH": "/tmp/.mount/lib", "LD_LIBRARY_PATH_ORIG": "/usr/lib64"},
            frozen=True,
        )
        self.assertEqual(restored_env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertEqual(restored_env["LD_LIBRARY_PATH"], "/usr/lib64")
        self.assertNotIn("LD_LIBRARY_PATH_ORIG", restored_env)

        # Frozen Linux tar.gz without LD_LIBRARY_PATH_ORIG also strips PyInstaller LD_LIBRARY_PATH
        stripped_env = _restart_env({"LD_LIBRARY_PATH": "/opt/nanit-pip/_internal"}, frozen=True)
        self.assertEqual(stripped_env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertNotIn("LD_LIBRARY_PATH", stripped_env)

    def test_spawn_restarted_process_posix_and_windows(self) -> None:
        with (
            mock.patch("nanit_pip.app.os.name", "posix"),
            mock.patch("nanit_pip.app.subprocess.Popen") as popen,
        ):
            spawn_restarted_process(
                demo_mode=True,
                executable="/usr/bin/python3",
                frozen=False,
                environ={"PYTHONPATH": "/repo"},
            )
            popen.assert_called_once()
            args, kwargs = popen.call_args
            self.assertEqual(args[0], ["/usr/bin/python3", "-m", "nanit_pip", "--demo"])
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertTrue(kwargs["close_fds"])
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["env"]["PYTHONPATH"], "/repo")

        with (
            mock.patch("nanit_pip.app.os.name", "nt"),
            mock.patch("nanit_pip.app.subprocess.DETACHED_PROCESS", 0x8, create=True),
            mock.patch("nanit_pip.app.subprocess.CREATE_NEW_PROCESS_GROUP", 0x200, create=True),
            mock.patch("nanit_pip.app.subprocess.Popen") as popen_nt,
        ):
            spawn_restarted_process(
                demo_mode=False,
                executable=r"C:\Apps\nanit-pip.exe",
                frozen=True,
                environ={},
            )
            popen_nt.assert_called_once()
            args, kwargs = popen_nt.call_args
            self.assertEqual(args[0], [r"C:\Apps\nanit-pip.exe"])
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(kwargs["creationflags"], 0x208)
            self.assertNotIn("start_new_session", kwargs)
            self.assertEqual(kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")

        with self.assertRaises(OSError):
            spawn_restarted_process(demo_mode=False, executable="", frozen=True, environ={})

    def test_restart_action_in_context_and_tray_menus_and_lifecycle(self) -> None:
        cfg = AppConfig(demo_mode=True, show_sensors=False, show_sleep_status=False)
        with (
            mock.patch("nanit_pip.app.is_kwin_available", return_value=False),
            mock.patch("nanit_pip.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=True),
            mock.patch("nanit_pip.app.QSystemTrayIcon.show"),
            mock.patch("nanit_pip.app.QSystemTrayIcon.hide"),
        ):
            win = NanitPipWindow(cfg)
            self.addCleanup(win.close)

            # 1. Right-click context menu has Restart directly before Quit, wired to _restart_app
            ctx_menu = win._build_context_menu()
            ctx_actions = [a for a in ctx_menu.actions() if not a.isSeparator()]
            self.assertEqual([a.text() for a in ctx_actions[-2:]], ["Restart", "Quit"])
            with mock.patch.object(win, "_restart_app") as restart_mock:
                ctx_actions[-2].trigger()
                restart_mock.assert_called_once_with()

            # 2. System tray (taskbar icon) menu has Restart directly before Quit
            assert win._tray is not None
            tray_menu = win._tray.contextMenu()
            assert tray_menu is not None
            tray_labels = [a.text() for a in tray_menu.actions() if not a.isSeparator()]
            self.assertEqual(tray_labels[-2:], ["Restart", "Quit"])

            # 3. Triggering Restart flushes pending resize, cleans up, spawns once, and quits
            win._resize_save_timer.start(450)
            with (
                mock.patch.object(win, "_persist_window_size") as persist_size,
                mock.patch("nanit_pip.app.cleanup_pending_scripts") as cleanup,
                mock.patch("nanit_pip.app.spawn_restarted_process") as spawn,
                mock.patch.object(self._app, "quit") as app_quit,
            ):
                win._act_restart.trigger()
                persist_size.assert_called_once()
                cleanup.assert_called_once()
                spawn.assert_called_once_with(demo_mode=True)
                app_quit.assert_called_once()

            # Duplicate restart trigger while already quitting does not spawn again
            with (
                mock.patch("nanit_pip.app.spawn_restarted_process") as spawn_dup,
                mock.patch.object(self._app, "quit") as app_quit_dup,
            ):
                win._restart_app()
                spawn_dup.assert_not_called()
                app_quit_dup.assert_not_called()

    def test_restart_with_kwin_delay_crop_mode_session_abort_and_live_recovery(self) -> None:
        cfg_demo = AppConfig(demo_mode=True, show_sensors=False, show_sleep_status=False)

        # 1. KWin visible happy path: captures position, defers 180ms, then spawns & quits
        with (
            mock.patch("nanit_pip.app.is_kwin_available", return_value=True),
            mock.patch("nanit_pip.app.apply_window_state"),
            mock.patch("nanit_pip.app.arm_window_placement"),
            mock.patch("nanit_pip.app.set_blur_behind"),
            mock.patch("nanit_pip.app.request_window_position") as req_pos,
        ):
            win = NanitPipWindow(cfg_demo)
            self.addCleanup(win.close)
            win.show()
            self._app.processEvents()

            with (
                mock.patch("nanit_pip.app.QTimer.singleShot") as single_shot,
                mock.patch("nanit_pip.app.spawn_restarted_process") as spawn,
                mock.patch.object(self._app, "quit") as app_quit,
            ):
                win._restart_app()
                self.assertTrue(win._quitting)
                self.assertTrue(win._restarting)
                req_pos.assert_called()
                single_shot.assert_called_once_with(180, win._finalize_quit)
                spawn.assert_not_called()
                app_quit.assert_not_called()

                win._finalize_quit()
                spawn.assert_called_once_with(demo_mode=True)
                app_quit.assert_called_once()

            # 2. Session logout during the 180ms grace window cancels respawn
            win_abort = NanitPipWindow(cfg_demo)
            self.addCleanup(win_abort.close)
            win_abort.show()
            self._app.processEvents()
            with (
                mock.patch("nanit_pip.app.QTimer.singleShot"),
                mock.patch("nanit_pip.app.spawn_restarted_process") as spawn_abort,
                mock.patch.object(self._app, "quit") as quit_abort,
            ):
                win_abort._restart_app()
                win_abort._on_commit_data_request(object())
                self.assertFalse(win_abort._restarting)
                win_abort._finalize_quit()
                spawn_abort.assert_not_called()
                quit_abort.assert_called_once()

            # 3. Restarting while in crop mode skips KWin 180ms delay and preserves saved size
            win_crop = NanitPipWindow(
                AppConfig(
                    demo_mode=True,
                    show_sensors=False,
                    show_sleep_status=False,
                    window_width=400,
                    window_height=225,
                )
            )
            self.addCleanup(win_crop.close)
            win_crop.show()
            win_crop._enter_crop_mode()
            self._app.processEvents()
            self.assertGreater(win_crop.width(), 400)
            with (
                mock.patch("nanit_pip.app.QTimer.singleShot") as single_shot_crop,
                mock.patch("nanit_pip.app.spawn_restarted_process") as spawn_crop,
                mock.patch.object(self._app, "quit") as quit_crop,
            ):
                win_crop._restart_app()
                single_shot_crop.assert_not_called()
                spawn_crop.assert_called_once_with(demo_mode=True)
                quit_crop.assert_called_once()
                self.assertEqual(win_crop._config.window_width, 400)
                self.assertEqual(win_crop._config.window_height, 225)

        # 4. Failed spawn in live mode while hidden to tray recovers timers, player, tray & dialog
        cfg_live = AppConfig(
            stream_url="rtmp://192.168.1.50:1935/local/baby_1",
            demo_mode=False,
            show_sensors=False,
            show_sleep_status=False,
        )
        with (
            mock.patch("nanit_pip.app.is_kwin_available", return_value=False),
            mock.patch("nanit_pip.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=True),
            mock.patch("nanit_pip.app.QSystemTrayIcon.show") as tray_show,
            mock.patch("nanit_pip.app.QSystemTrayIcon.hide"),
            mock.patch("nanit_pip.app.QMediaPlayer.setSource"),
            mock.patch("nanit_pip.app.QMediaPlayer.play"),
            mock.patch("nanit_pip.app.ActivityPoller.configure"),
        ):
            win_live = NanitPipWindow(cfg_live)
            self.addCleanup(win_live.close)
            win_live.hide()
            tray_show.reset_mock()

            stderr_buf = io.StringIO()
            with (
                mock.patch(
                    "nanit_pip.app.spawn_restarted_process",
                    side_effect=OSError("binary missing"),
                ),
                mock.patch("nanit_pip.app.QMessageBox.warning") as warn_box,
                mock.patch.object(self._app, "quit") as app_quit,
                contextlib.redirect_stderr(stderr_buf),
            ):
                win_live._restart_app()
                app_quit.assert_not_called()
                self.assertFalse(win_live._quitting)
                self.assertFalse(win_live._restarting)
                self.assertTrue(win_live._sleep_tick_timer.isActive())
                self.assertTrue(win_live._watchdog_timer.isActive())
                self.assertTrue(win_live._player_signals_connected)
                self.assertTrue(win_live.isVisible())
                tray_show.assert_called_once()
                warn_box.assert_called_once()
                self.assertIn("binary missing", warn_box.call_args.args[2])
                self.assertIn("binary missing", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
