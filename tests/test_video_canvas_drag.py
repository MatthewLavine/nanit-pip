"""Tests for VideoCanvas fallback manual move and resize dragging."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PySide6.QtGui import QFocusEvent, QHideEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from nanit_pip.app import NanitPipWindow
from nanit_pip.config import AppConfig
from nanit_pip.video_canvas import VideoCanvas


def _make_mouse_event(
    event_type: QEvent.Type,
    local_pos: QPointF,
    global_pos: QPointF,
    button: Qt.MouseButton,
    buttons: Qt.MouseButton,
) -> QMouseEvent:
    return QMouseEvent(
        event_type,
        local_pos,
        global_pos,
        button,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )


class VideoCanvasDragFallbackTests(unittest.TestCase):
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

    def _make_host(self) -> tuple[QWidget, VideoCanvas]:
        host = QWidget()
        host.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        host.setMinimumSize(200, 140)
        host.setMaximumSize(800, 600)
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, 0, 0)
        canvas = VideoCanvas(host)
        lay.addWidget(canvas)
        host.setGeometry(100, 100, 400, 300)
        host.show()
        self._app.processEvents()
        self.addCleanup(host.close)
        return host, canvas

    def test_manual_move_fallback_and_pointer_activity_suppression(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None
        moved_signals: list[bool] = []
        finished_modes: list[str] = []
        pointer_events: list[bool] = []
        canvas.move_started.connect(lambda: moved_signals.append(True))
        canvas.window_drag_finished.connect(finished_modes.append)
        canvas.pointer_activity.connect(lambda: pointer_events.append(True))

        with mock.patch.object(win_handle, "startSystemMove", return_value=False):
            press = _make_mouse_event(
                QEvent.Type.MouseButtonPress,
                QPointF(200.0, 150.0),
                QPointF(300.0, 250.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mousePressEvent(press)
            self.assertEqual(moved_signals, [True])
            self.assertTrue(canvas.is_window_dragging())

            # Negative multi-monitor & fractional HiDPI delta; pointer_activity stays quiet mid-drag
            move = _make_mouse_event(
                QEvent.Type.MouseMove,
                QPointF(40.2, 24.8),
                QPointF(-20.4, 24.6),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mouseMoveEvent(move)
            self.assertEqual((host.x(), host.y()), (-220, -125))
            self.assertEqual(pointer_events, [])

            release = _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                QPointF(40.2, 24.8),
                QPointF(-20.4, 24.6),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
            )
            canvas.mouseReleaseEvent(release)
            self.assertFalse(canvas.is_window_dragging())
            self.assertEqual(finished_modes, ["move"])

    def test_manual_resize_fallback_edges_corners_and_min_max_clamping(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None
        resize_edges: list[Qt.Edge] = []
        canvas.resize_started.connect(resize_edges.append)

        with mock.patch.object(win_handle, "startSystemResize", return_value=False):
            # 1. Bottom-right drag exceeds max -> clamped to 800x600
            canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(398.0, 298.0),
                    QPointF(498.0, 398.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(resize_edges[-1], Qt.Edge.RightEdge | Qt.Edge.BottomEdge)
            canvas.mouseMoveEvent(
                _make_mouse_event(
                    QEvent.Type.MouseMove,
                    QPointF(950.0, 850.0),
                    QPointF(1050.0, 950.0),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(
                (host.x(), host.y(), host.width(), host.height()),
                (100, 100, 800, 600),
            )
            canvas.mouseReleaseEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(950.0, 850.0),
                    QPointF(1050.0, 950.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                )
            )

            # 2. Top-left drag shrinks to min (200x140) and expands to max (800x600) with
            #    bottom-right anchored at (500, 400)
            host.setGeometry(100, 100, 400, 300)
            self._app.processEvents()
            canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(2.0, 2.0),
                    QPointF(102.0, 102.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            canvas.mouseMoveEvent(
                _make_mouse_event(
                    QEvent.Type.MouseMove,
                    QPointF(300.0, 300.0),
                    QPointF(402.0, 402.0),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(
                (host.x(), host.y(), host.width(), host.height()),
                (300, 260, 200, 140),
            )
            canvas.mouseMoveEvent(
                _make_mouse_event(
                    QEvent.Type.MouseMove,
                    QPointF(-500.0, -500.0),
                    QPointF(-498.0, -498.0),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(
                (host.x(), host.y(), host.width(), host.height()),
                (-300, -200, 800, 600),
            )
            canvas.mouseReleaseEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(-500.0, -500.0),
                    QPointF(-498.0, -498.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                )
            )

            # 3. Single-edge RightEdge and TopRight corner drags
            host.setGeometry(100, 100, 400, 300)
            self._app.processEvents()
            canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(398.0, 150.0),
                    QPointF(498.0, 250.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            canvas.mouseMoveEvent(
                _make_mouse_event(
                    QEvent.Type.MouseMove,
                    QPointF(448.0, 190.0),
                    QPointF(548.0, 290.0),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(
                (host.x(), host.y(), host.width(), host.height()),
                (100, 100, 450, 300),
            )
            canvas.mouseReleaseEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(448.0, 190.0),
                    QPointF(548.0, 290.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                )
            )

    def test_drag_cancellation_and_window_handle_none_fallback(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None
        double_clicks: list[bool] = []
        canvas.double_clicked.connect(lambda: double_clicks.append(True))

        def _arm_move() -> None:
            with mock.patch.object(win_handle, "startSystemMove", return_value=False):
                canvas.mousePressEvent(
                    _make_mouse_event(
                        QEvent.Type.MouseButtonPress,
                        QPointF(200.0, 150.0),
                        QPointF(300.0, 250.0),
                        Qt.MouseButton.LeftButton,
                        Qt.MouseButton.LeftButton,
                    )
                )
            self.assertTrue(canvas.is_window_dragging())

        # Button released outside window (mouseMoveEvent without LeftButton)
        _arm_move()
        canvas.mouseMoveEvent(
            _make_mouse_event(
                QEvent.Type.MouseMove,
                QPointF(210.0, 150.0),
                QPointF(310.0, 250.0),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
            )
        )
        self.assertFalse(canvas.is_window_dragging())

        # Right-click cancels active drag
        _arm_move()
        canvas.mousePressEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonPress,
                QPointF(200.0, 150.0),
                QPointF(300.0, 250.0),
                Qt.MouseButton.RightButton,
                Qt.MouseButton.RightButton,
            )
        )
        self.assertFalse(canvas.is_window_dragging())

        # Double-click cancels drag and emits double_clicked
        _arm_move()
        canvas.mouseDoubleClickEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonDblClick,
                QPointF(200.0, 150.0),
                QPointF(300.0, 250.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            )
        )
        self.assertFalse(canvas.is_window_dragging())
        self.assertEqual(double_clicks, [True])

        # Focus out, deactivation, hide, and crop mode all cancel drag
        _arm_move()
        canvas.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
        self.assertFalse(canvas.is_window_dragging())

        _arm_move()
        with mock.patch.object(canvas, "isActiveWindow", return_value=False):
            canvas.changeEvent(QEvent(QEvent.Type.ActivationChange))
        self.assertFalse(canvas.is_window_dragging())

        _arm_move()
        canvas.hideEvent(QHideEvent())
        self.assertFalse(canvas.is_window_dragging())

        _arm_move()
        canvas.set_crop_mode(True)
        self.assertFalse(canvas.is_window_dragging())
        canvas.set_crop_mode(False)

        # Fallback works even when windowHandle() is None
        with mock.patch.object(host, "windowHandle", return_value=None):
            canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(200.0, 150.0),
                    QPointF(300.0, 250.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertTrue(canvas.is_window_dragging())
            canvas._end_window_drag()

    def test_native_system_drag_does_not_arm_manual_fallback(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None

        with mock.patch.object(win_handle, "startSystemResize", return_value=True):
            canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(398.0, 150.0),
                    QPointF(498.0, 250.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertFalse(canvas.is_window_dragging())

        with mock.patch.object(win_handle, "startSystemMove", return_value=True):
            canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(200.0, 150.0),
                    QPointF(300.0, 250.0),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertFalse(canvas.is_window_dragging())

    def test_window_defers_aspect_snap_and_position_save_until_manual_drag_ends(self) -> None:
        cfg = AppConfig(
            demo_mode=True,
            lock_aspect_ratio=True,
            show_sensors=False,
            window_width=440,
            window_height=248,
        )
        win = NanitPipWindow(cfg)
        self.addCleanup(win.close)
        win.show()
        self._app.processEvents()
        win._aspect_snap_timer.stop()
        win._resize_save_timer.stop()
        win._pos_query_timer.stop()

        win_handle = win.windowHandle()
        assert win_handle is not None
        with (
            mock.patch.object(win_handle, "startSystemResize", return_value=False),
            mock.patch.object(win_handle, "startSystemMove", return_value=False),
        ):
            # Already-armed timers are cancelled on resize start and guarded mid-drag
            win._aspect_snap_timer.start(500)
            win._resize_save_timer.start(500)
            win._did_initial_aspect_snap = False
            w = win.width()
            h = win.height()
            win._canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(float(w - 2), float(h // 2)),
                    QPointF(float(win.x() + w - 2), float(win.y() + h // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(win._canvas.cursor().shape(), Qt.CursorShape.SizeHorCursor)
            self.assertFalse(win._aspect_snap_timer.isActive())
            self.assertFalse(win._resize_save_timer.isActive())

            win._canvas.mouseMoveEvent(
                _make_mouse_event(
                    QEvent.Type.MouseMove,
                    QPointF(float(w + 60), float(h // 2)),
                    QPointF(float(win.x() + w + 60), float(win.y() + h // 2)),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self._app.processEvents()
            # Mid-drag: aspect snap, demo initial snap, and persist are all deferred
            dragged_w = win.width()
            with mock.patch.object(win._config, "save") as cfg_save:
                win._snap_window_to_aspect()
                win._persist_window_size()
                win._on_demo_tick()
                cfg_save.assert_not_called()
            self.assertFalse(win._did_initial_aspect_snap)
            self.assertFalse(win._aspect_snap_timer.isActive())
            self.assertFalse(win._resize_save_timer.isActive())
            self.assertEqual(win._last_resize_edges, Qt.Edge.RightEdge)

            # On release: snaps cleanly using the dragged width and schedules save
            win._canvas.mouseReleaseEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(float(w + 60), float(h // 2)),
                    QPointF(float(win.x() + w + 60), float(win.y() + h // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                )
            )
            self.assertEqual(win.width(), dragged_w)
            self.assertAlmostEqual(win.width() / win.height(), 960 / 540, delta=0.03)
            self.assertTrue(win._resize_save_timer.isActive())

            # Consecutive resize on the same edge restores resize cursor even without pointer move
            w2 = win.width()
            h2 = win.height()
            win._canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(float(w2 - 2), float(h2 // 2)),
                    QPointF(float(win.x() + w2 - 2), float(win.y() + h2 // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(win._canvas.cursor().shape(), Qt.CursorShape.SizeHorCursor)
            win._canvas.mouseReleaseEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(float(w2 - 2), float(h2 // 2)),
                    QPointF(float(win.x() + w2 - 2), float(win.y() + h2 // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                )
            )

            # Manual move defers moveEvent, leaveEvent, and _capture_window_position until release
            win._pos_query_timer.stop()
            win._canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(float(win.width() // 2), float(win.height() // 2)),
                    QPointF(float(win.x() + win.width() // 2), float(win.y() + win.height() // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            win._pos_query_timer.stop()
            win._canvas.mouseMoveEvent(
                _make_mouse_event(
                    QEvent.Type.MouseMove,
                    QPointF(float(win.width() // 2 + 25), float(win.height() // 2 + 15)),
                    QPointF(
                        float(win.x() + win.width() // 2 + 25),
                        float(win.y() + win.height() // 2 + 15),
                    ),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self._app.processEvents()
            win.leaveEvent(QEvent(QEvent.Type.Leave))
            self.assertFalse(win._pos_query_timer.isActive())
            self.assertTrue(win._awaiting_move_finish)
            with mock.patch.object(win, "_on_kwin_position_received") as pos_cb:
                win._capture_window_position()
                pos_cb.assert_not_called()

            # Starting a new drag while a prior manual drag is active ends the old drag first
            # so _last_resize_edges for the new drag is preserved
            win._canvas.mousePressEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonPress,
                    QPointF(2.0, float(win.height() // 2)),
                    QPointF(float(win.x() + 2), float(win.y() + win.height() // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                )
            )
            self.assertEqual(win._last_resize_edges, Qt.Edge.LeftEdge)
            self.assertEqual(win._canvas.cursor().shape(), Qt.CursorShape.SizeHorCursor)
            win._canvas.mouseReleaseEvent(
                _make_mouse_event(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(2.0, float(win.height() // 2)),
                    QPointF(float(win.x() + 2), float(win.y() + win.height() // 2)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                )
            )
            self.assertTrue(win._pos_query_timer.isActive())


if __name__ == "__main__":
    unittest.main()
