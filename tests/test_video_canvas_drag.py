"""Tests for VideoCanvas fallback manual move and resize dragging."""

from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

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
    _app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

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

    def test_manual_move_fallback_when_system_move_unsupported(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None
        moved_signals: list[bool] = []
        canvas.move_started.connect(lambda: moved_signals.append(True))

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
            self.assertEqual(canvas._window_drag_mode, "move")

            move = _make_mouse_event(
                QEvent.Type.MouseMove,
                QPointF(240.0, 175.0),
                QPointF(340.0, 275.0),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mouseMoveEvent(move)
            self.assertEqual((host.x(), host.y()), (140, 125))

            release = _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                QPointF(240.0, 175.0),
                QPointF(340.0, 275.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
            )
            canvas.mouseReleaseEvent(release)
            self.assertIsNone(canvas._window_drag_mode)

    def test_manual_resize_fallback_respects_edges_and_min_max_bounds(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None
        resize_edges: list[Qt.Edge] = []
        canvas.resize_started.connect(resize_edges.append)

        with mock.patch.object(win_handle, "startSystemResize", return_value=False):
            # Bottom-right corner drag grows window, clamped to max (800x600)
            press_br = _make_mouse_event(
                QEvent.Type.MouseButtonPress,
                QPointF(398.0, 298.0),
                QPointF(498.0, 398.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mousePressEvent(press_br)
            self.assertEqual(resize_edges[-1], Qt.Edge.RightEdge | Qt.Edge.BottomEdge)
            self.assertEqual(canvas._window_drag_mode, "resize")

            move_br = _make_mouse_event(
                QEvent.Type.MouseMove,
                QPointF(450.0, 340.0),
                QPointF(550.0, 440.0),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mouseMoveEvent(move_br)
            self.assertEqual(
                (host.x(), host.y(), host.width(), host.height()),
                (100, 100, 452, 342),
            )

            release_br = _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                QPointF(450.0, 340.0),
                QPointF(550.0, 440.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
            )
            canvas.mouseReleaseEvent(release_br)

            # Top-left corner drag shrinks window, anchoring bottom-right and clamping to min size
            host.setGeometry(100, 100, 400, 300)
            self._app.processEvents()
            press_tl = _make_mouse_event(
                QEvent.Type.MouseButtonPress,
                QPointF(2.0, 2.0),
                QPointF(102.0, 102.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mousePressEvent(press_tl)
            move_tl = _make_mouse_event(
                QEvent.Type.MouseMove,
                QPointF(300.0, 300.0),
                QPointF(402.0, 402.0),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mouseMoveEvent(move_tl)
            # Right/bottom stayed anchored at (500, 400); clamped to min 200x140 -> (300, 260)
            self.assertEqual(
                (host.x(), host.y(), host.width(), host.height()),
                (300, 260, 200, 140),
            )

            # Crop mode clears any active manual window drag
            canvas.set_crop_mode(True)
            self.assertIsNone(canvas._window_drag_mode)

    def test_native_system_drag_does_not_arm_manual_fallback(self) -> None:
        host, canvas = self._make_host()
        win_handle = host.windowHandle()
        assert win_handle is not None

        with mock.patch.object(win_handle, "startSystemResize", return_value=True):
            press = _make_mouse_event(
                QEvent.Type.MouseButtonPress,
                QPointF(398.0, 150.0),
                QPointF(498.0, 250.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mousePressEvent(press)
            self.assertIsNone(canvas._window_drag_mode)

        with mock.patch.object(win_handle, "startSystemMove", return_value=True):
            press = _make_mouse_event(
                QEvent.Type.MouseButtonPress,
                QPointF(200.0, 150.0),
                QPointF(300.0, 250.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
            )
            canvas.mousePressEvent(press)
            self.assertIsNone(canvas._window_drag_mode)


if __name__ == "__main__":
    unittest.main()
