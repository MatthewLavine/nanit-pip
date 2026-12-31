"""Video rendering canvas with interactive crib crop selection and Wayland move/resize."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QImage,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QWidget

from .config import CropRect

RESIZE_MARGIN = 10
HANDLE_RADIUS = 7
MIN_CROP_NORM = 0.08


class VideoCanvas(QWidget):
    """Renders the live video frame, handles interactive crop editing and Wayland dragging."""

    double_clicked = Signal()
    context_menu_requested = Signal(QPointF)
    resize_started = Signal(object)
    move_started = Signal()
    window_drag_finished = Signal(str)
    pointer_activity = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._frame: QImage | None = None
        self._crop = CropRect()
        self._draft_crop = CropRect()
        self._crop_mode = False
        self._opacity = 1.0

        self._status_text = "Not connected"
        self._status_is_warning = False
        self._show_live_badge = False
        self._badge_label = ""
        self._badge_dot_color = QColor(34, 197, 94)
        self._sensor_text = ""
        self._baby_name = ""
        self._sleep_text = ""
        self._sleep_dot_color = QColor(129, 140, 248)
        self._breathing_text = ""
        self._breathing_dot_color = QColor(34, 197, 94)
        self._breathing_is_alert = False
        self._motion_age_text = ""
        self._sound_age_text = ""

        self._pulse_color: QColor | None = None
        self._pulse_started_at = 0.0
        self._pulse_duration_sec = 8.0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(50)
        self._pulse_timer.timeout.connect(self._on_pulse_tick)

        # Interactive crop drag state
        self._drag_mode: str | None = (
            None  # "new", "move", or handle id ("nw","n","ne","e","se","s","sw","w")
        )
        self._drag_start_img_pt = QPointF()
        self._drag_start_crop = CropRect()

        # Fallback manual drag state when startSystemMove/startSystemResize is unavailable
        self._window_drag_mode: str | None = None  # "move" | "resize"
        self._window_drag_edges: Qt.Edge = Qt.Edge(0)
        self._window_drag_start_global = QPointF()
        self._window_drag_start_pos = QPoint()
        self._window_drag_start_geom = QRect()

    # ------------------------------------------------------------------ state
    def set_frame(self, image: QImage) -> None:
        self._frame = image
        self.update()

    def clear_frame(self) -> None:
        self._frame = None
        self.update()

    def current_frame_size(self) -> tuple[int, int] | None:
        if self._frame is None or self._frame.isNull():
            return None
        return (self._frame.width(), self._frame.height())

    def set_crop(self, crop: CropRect) -> None:
        self._crop = crop.clamped(MIN_CROP_NORM)
        self._draft_crop = CropRect(self._crop.x, self._crop.y, self._crop.w, self._crop.h)
        self.update()

    def crop(self) -> CropRect:
        return self._crop

    def draft_crop(self) -> CropRect:
        return self._draft_crop

    def set_crop_mode(self, enabled: bool) -> None:
        self._crop_mode = enabled
        self._drag_mode = None
        self._end_window_drag()
        if enabled:
            self._draft_crop = CropRect(self._crop.x, self._crop.y, self._crop.w, self._crop.h)
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.unsetCursor()
        self.update()

    def is_crop_mode(self) -> bool:
        return self._crop_mode

    def is_window_dragging(self) -> bool:
        return self._window_drag_mode is not None

    def _end_window_drag(self) -> None:
        mode = self._window_drag_mode
        if mode is None:
            return
        self._window_drag_mode = None
        self._window_drag_edges = Qt.Edge(0)
        if not self._crop_mode:
            self.unsetCursor()
        self.window_drag_finished.emit(mode)

    def reset_draft_crop(self) -> None:
        self._draft_crop = CropRect(0.0, 0.0, 1.0, 1.0)
        self.update()

    def set_opacity(self, opacity: float) -> None:
        self._opacity = max(0.2, min(1.0, float(opacity)))
        self.update()

    def set_sensor_text(self, text: str) -> None:
        if self._sensor_text != text:
            self._sensor_text = text
            self.update()

    def set_baby_name(self, name: str) -> None:
        clean = name.strip()
        if self._baby_name != clean:
            self._baby_name = clean
            self.update()

    def set_sleep_badge(self, text: str, dot_color: QColor | None = None) -> None:
        color = dot_color or QColor(129, 140, 248)
        if self._sleep_text != text or self._sleep_dot_color != color:
            self._sleep_text = text
            self._sleep_dot_color = color
            self.update()

    def set_breathing_badge(
        self,
        text: str,
        dot_color: QColor | None = None,
        *,
        alert: bool = False,
    ) -> None:
        color = dot_color or QColor(34, 197, 94)
        is_alert = bool(alert) and bool(text)
        if (
            self._breathing_text != text
            or self._breathing_dot_color != color
            or self._breathing_is_alert != is_alert
        ):
            self._breathing_text = text
            self._breathing_dot_color = color
            self._breathing_is_alert = is_alert
            self.update()

    def set_activity_badges(self, motion_text: str = "", sound_text: str = "") -> None:
        if self._motion_age_text != motion_text or self._sound_age_text != sound_text:
            self._motion_age_text = motion_text
            self._sound_age_text = sound_text
            self.update()

    def trigger_activity_pulse(self, kind: str) -> None:
        if kind == "sound":
            self._pulse_color = QColor(251, 146, 60)
        else:
            self._pulse_color = QColor(56, 189, 248)
        self._pulse_started_at = time.monotonic()
        if not self._pulse_timer.isActive():
            self._pulse_timer.start()
        self.update()

    def clear_activity_pulse(self) -> None:
        self._pulse_timer.stop()
        if self._pulse_color is not None:
            self._pulse_color = None
            self.update()

    def _on_pulse_tick(self) -> None:
        if self._pulse_color is None:
            self._pulse_timer.stop()
            return
        if (time.monotonic() - self._pulse_started_at) >= self._pulse_duration_sec:
            self._pulse_color = None
            self._pulse_timer.stop()
        self.update()

    def set_status(
        self,
        text: str,
        *,
        warning: bool = False,
        live: bool = False,
        badge: str = "",
        badge_color: QColor | None = None,
    ) -> None:
        self._status_text = text
        self._status_is_warning = warning
        self._show_live_badge = live
        if badge:
            self._badge_label = badge
            self._badge_dot_color = badge_color or QColor(56, 189, 248)
        elif live:
            self._badge_label = "Live"
            self._badge_dot_color = badge_color or QColor(34, 197, 94)
        else:
            self._badge_label = ""
        self.update()

    # ------------------------------------------------------------------ geometry helpers
    def _full_image_target_rect(self) -> QRectF:
        """Compute the aspect-fitted rect for the full uncropped image inside this widget."""
        w_rect = QRectF(self.rect())
        if self._frame is None or self._frame.isNull():
            return w_rect
        img_w = float(self._frame.width())
        img_h = float(self._frame.height())
        if img_w <= 0 or img_h <= 0 or w_rect.width() <= 0 or w_rect.height() <= 0:
            return w_rect

        scale = min(w_rect.width() / img_w, w_rect.height() / img_h)
        dw = img_w * scale
        dh = img_h * scale
        dx = w_rect.left() + (w_rect.width() - dw) * 0.5
        dy = w_rect.top() + (w_rect.height() - dh) * 0.5
        return QRectF(dx, dy, dw, dh)

    def _crop_to_widget_rect(self, crop: CropRect, img_rect: QRectF) -> QRectF:
        return QRectF(
            img_rect.left() + crop.x * img_rect.width(),
            img_rect.top() + crop.y * img_rect.height(),
            crop.w * img_rect.width(),
            crop.h * img_rect.height(),
        )

    def _widget_to_norm(self, pos: QPointF, img_rect: QRectF) -> QPointF:
        if img_rect.width() <= 0 or img_rect.height() <= 0:
            return QPointF(0.0, 0.0)
        nx = (pos.x() - img_rect.left()) / img_rect.width()
        ny = (pos.y() - img_rect.top()) / img_rect.height()
        return QPointF(max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny)))

    def _handle_points(self, rect: QRectF) -> dict[str, QPointF]:
        cx = rect.center().x()
        cy = rect.center().y()
        return {
            "nw": rect.topLeft(),
            "n": QPointF(cx, rect.top()),
            "ne": rect.topRight(),
            "e": QPointF(rect.right(), cy),
            "se": rect.bottomRight(),
            "s": QPointF(cx, rect.bottom()),
            "sw": rect.bottomLeft(),
            "w": QPointF(rect.left(), cy),
        }

    def _hit_test_crop(self, pos: QPointF) -> str | None:
        img_rect = self._full_image_target_rect()
        sel = self._crop_to_widget_rect(self._draft_crop, img_rect)
        for name, pt in self._handle_points(sel).items():
            if (pos - pt).manhattanLength() <= HANDLE_RADIUS * 2.2:
                return name
        if sel.contains(pos):
            return "move"
        return "new"

    def _resize_edges_at(self, pos: QPointF) -> Qt.Edge:
        edges = Qt.Edge(0)
        if pos.x() <= RESIZE_MARGIN:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - RESIZE_MARGIN:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= RESIZE_MARGIN:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - RESIZE_MARGIN:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _cursor_for_edges(self, edges: Qt.Edge) -> Qt.CursorShape:
        left = bool(edges & Qt.Edge.LeftEdge)
        right = bool(edges & Qt.Edge.RightEdge)
        top = bool(edges & Qt.Edge.TopEdge)
        bottom = bool(edges & Qt.Edge.BottomEdge)
        if (left and top) or (right and bottom):
            return Qt.CursorShape.SizeFDiagCursor
        if (right and top) or (left and bottom):
            return Qt.CursorShape.SizeBDiagCursor
        if left or right:
            return Qt.CursorShape.SizeHorCursor
        if top or bottom:
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.OpenHandCursor

    def _cursor_for_handle(self, mode: str | None) -> Qt.CursorShape:
        mapping = {
            "nw": Qt.CursorShape.SizeFDiagCursor,
            "se": Qt.CursorShape.SizeFDiagCursor,
            "ne": Qt.CursorShape.SizeBDiagCursor,
            "sw": Qt.CursorShape.SizeBDiagCursor,
            "n": Qt.CursorShape.SizeVerCursor,
            "s": Qt.CursorShape.SizeVerCursor,
            "e": Qt.CursorShape.SizeHorCursor,
            "w": Qt.CursorShape.SizeHorCursor,
            "move": Qt.CursorShape.SizeAllCursor,
            "new": Qt.CursorShape.CrossCursor,
        }
        return mapping.get(mode or "new", Qt.CursorShape.CrossCursor)

    # ------------------------------------------------------------------ painting
    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        w_rect = QRectF(self.rect())

        # Clear backing store to transparent so KWin native blur shows cleanly through alpha
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(w_rect, Qt.GlobalColor.transparent)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        if self._frame is not None and not self._frame.isNull():
            if self._crop_mode:
                p.setOpacity(1.0)
                p.fillRect(w_rect, QColor(12, 14, 18))
                self._paint_crop_mode(p)
            else:
                self._paint_normal_mode(p, w_rect)
        else:
            p.setOpacity(self._opacity)
            p.fillRect(w_rect, QColor(12, 14, 18))
            p.setOpacity(1.0)
            self._paint_placeholder(p, w_rect)

        p.setOpacity(1.0)
        if not self._crop_mode:
            status_rect = self._paint_status_badge(p, w_rect)
            left_edge = status_rect.right() if not status_rect.isNull() else 0.0
            sensor_rect = self._paint_sensor_badge(p, w_rect, left_edge)
            name_rect = self._paint_baby_name_badge(p, w_rect, status_rect, sensor_rect)
            sleep_rect = self._paint_sleep_badge(p, w_rect, status_rect, sensor_rect, name_rect)
            breathing_rect = self._paint_breathing_badge(
                p, w_rect, status_rect, sleep_rect, sensor_rect, name_rect
            )
            self._paint_activity_badge(
                p, w_rect, status_rect, sleep_rect, sensor_rect, name_rect, breathing_rect
            )

        self._paint_outer_border(p, w_rect)
        p.end()

    def _paint_normal_mode(self, p: QPainter, w_rect: QRectF) -> None:
        assert self._frame is not None
        iw = float(self._frame.width())
        ih = float(self._frame.height())
        src = QRectF(
            self._crop.x * iw,
            self._crop.y * ih,
            self._crop.w * iw,
            self._crop.h * ih,
        )
        # Aspect-preserving fit of the cropped region into the PiP window
        if src.width() <= 0 or src.height() <= 0:
            return
        scale = min(w_rect.width() / src.width(), w_rect.height() / src.height())
        dw = src.width() * scale
        dh = src.height() * scale
        dst = QRectF(
            w_rect.left() + (w_rect.width() - dw) * 0.5,
            w_rect.top() + (w_rect.height() - dh) * 0.5,
            dw,
            dh,
        )
        p.setOpacity(self._opacity)
        # Fill any letterbox margins without double-blending behind the video rect
        if dst.width() < w_rect.width() - 0.5 or dst.height() < w_rect.height() - 0.5:
            bg_path = QPainterPath()
            bg_path.addRect(w_rect)
            vid_path = QPainterPath()
            vid_path.addRect(dst)
            p.fillPath(bg_path.subtracted(vid_path), QColor(12, 14, 18))
        p.drawImage(dst, self._frame, src)

    def _paint_crop_mode(self, p: QPainter) -> None:
        assert self._frame is not None
        img_rect = self._full_image_target_rect()
        p.drawImage(img_rect, self._frame, QRectF(0, 0, self._frame.width(), self._frame.height()))

        sel = self._crop_to_widget_rect(self._draft_crop, img_rect)

        # Dim everything outside the selected crib rectangle
        overlay = QPainterPath()
        overlay.addRect(QRectF(self.rect()))
        hole = QPainterPath()
        hole.addRect(sel)
        p.fillPath(overlay.subtracted(hole), QColor(0, 0, 0, 155))

        # Rule-of-thirds guides inside selection
        p.setPen(QPen(QColor(255, 255, 255, 70), 1, Qt.PenStyle.DashLine))
        for frac in (1.0 / 3.0, 2.0 / 3.0):
            gx = sel.left() + sel.width() * frac
            gy = sel.top() + sel.height() * frac
            p.drawLine(QPointF(gx, sel.top()), QPointF(gx, sel.bottom()))
            p.drawLine(QPointF(sel.left(), gy), QPointF(sel.right(), gy))

        # Bright cyan border around crop box
        p.setPen(QPen(QColor(56, 189, 248), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(sel)

        # Drag handles
        p.setPen(QPen(QColor(15, 23, 42), 1.5))
        p.setBrush(QColor(56, 189, 248))
        for pt in self._handle_points(sel).values():
            p.drawEllipse(pt, HANDLE_RADIUS - 1.5, HANDLE_RADIUS - 1.5)

        # Top helper hint
        hint = "Drag to select the crib area  •  Click Apply when ready"
        font = QFont()
        font.setPointSize(9)
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(hint) + 22
        th = fm.height() + 10
        pill = QRectF((self.width() - tw) * 0.5, 10, tw, th)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 210))
        p.drawRoundedRect(pill, 6, 6)
        p.setPen(QColor(226, 232, 240))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, hint)

    def _paint_placeholder(self, p: QPainter, w_rect: QRectF) -> None:
        font = QFont()
        font.setPointSize(10)
        p.setFont(font)
        p.setPen(QColor(175, 185, 200))
        p.drawText(
            w_rect.adjusted(18, 18, -18, -18),
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            self._status_text or "Configure stream URL in Settings",
        )

    def _paint_status_badge(self, p: QPainter, w_rect: QRectF) -> QRectF:
        if self._status_is_warning and self._status_text:
            font = QFont()
            font.setPointSize(9)
            font.setBold(True)
            p.setFont(font)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(self._status_text) + 24
            th = fm.height() + 10
            pill = QRectF(10, 10, min(tw, w_rect.width() - 20), th)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(185, 28, 28, 220))
            p.drawRoundedRect(pill, 6, 6)
            p.setPen(QColor(255, 255, 255))
            p.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._status_text)
            return pill
        if self._badge_label:
            label = self._badge_label
            font = QFont()
            font.setPointSize(9)
            font.setBold(True)
            p.setFont(font)
            fm = p.fontMetrics()
            text_w = fm.horizontalAdvance(label)
            dot_r = 3.5
            pad_x = 8.0
            gap = 6.0
            pill_w = pad_x + dot_r * 2 + gap + text_w + pad_x
            th = fm.height() + 8
            pill = QRectF(10, 8, pill_w, th)
            p.setPen(QPen(QColor(148, 163, 184, 75), 1.0))
            p.setBrush(QColor(15, 23, 42, 190))
            p.drawRoundedRect(pill, 6, 6)

            dot_cx = pill.left() + pad_x + dot_r
            dot_cy = pill.center().y()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._badge_dot_color)
            p.drawEllipse(QPointF(dot_cx, dot_cy), dot_r, dot_r)

            text_rect = QRectF(dot_cx + dot_r + gap, pill.top(), text_w + 2, pill.height())
            p.setPen(QColor(226, 232, 240))
            p.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            return pill
        return QRectF()

    def _paint_sensor_badge(self, p: QPainter, w_rect: QRectF, left_edge: float) -> QRectF:
        if not self._sensor_text:
            return QRectF()
        font = QFont()
        font.setPointSize(9)
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(self._sensor_text) + 18
        th = fm.height() + 8
        pill_left = w_rect.right() - tw - 10
        if pill_left < max(10.0, left_edge + 8.0):
            return QRectF()
        pill = QRectF(pill_left, 8, tw, th)
        p.setPen(QPen(QColor(148, 163, 184, 75), 1.0))
        p.setBrush(QColor(15, 23, 42, 190))
        p.drawRoundedRect(pill, 6, 6)
        p.setPen(QColor(226, 232, 240))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._sensor_text)
        return pill

    def _paint_baby_name_badge(
        self,
        p: QPainter,
        w_rect: QRectF,
        status_rect: QRectF,
        sensor_rect: QRectF,
    ) -> QRectF:
        if not self._baby_name or self._status_is_warning:
            return QRectF()
        font = QFont()
        font.setPointSize(9)
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()

        pad_x = 10.0
        desired_w = float(fm.horizontalAdvance(self._baby_name)) + pad_x * 2.0
        th = fm.height() + 8

        left_bound = (status_rect.right() + 8.0) if not status_rect.isNull() else 10.0
        right_bound = (
            (sensor_rect.left() - 8.0) if not sensor_rect.isNull() else (w_rect.right() - 10.0)
        )
        avail_w = right_bound - left_bound
        if avail_w < 36.0:
            return QRectF()

        pill_w = min(desired_w, avail_w)
        ideal_x = (w_rect.width() - pill_w) * 0.5
        pill_x = max(left_bound, min(ideal_x, right_bound - pill_w))
        pill = QRectF(pill_x, 8.0, pill_w, th)

        p.setPen(QPen(QColor(148, 163, 184, 75), 1.0))
        p.setBrush(QColor(15, 23, 42, 190))
        p.drawRoundedRect(pill, 6, 6)

        text_avail = max(0.0, pill.width() - pad_x * 2.0)
        elided = fm.elidedText(self._baby_name, Qt.TextElideMode.ElideRight, int(text_avail) + 2)
        text_rect = pill.adjusted(pad_x - 1.0, 0.0, -(pad_x - 1.0), 0.0)
        p.setPen(QColor(226, 232, 240))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, elided)
        return pill

    def _paint_sleep_badge(
        self,
        p: QPainter,
        w_rect: QRectF,
        status_rect: QRectF,
        sensor_rect: QRectF,
        name_rect: QRectF | None = None,
    ) -> QRectF:
        if not self._sleep_text:
            return QRectF()
        name_box = name_rect if name_rect is not None else QRectF()
        font = QFont()
        font.setPointSize(9)
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()
        text_w = fm.horizontalAdvance(self._sleep_text)
        dot_r = 3.5
        pad_x = 8.0
        gap = 6.0
        pill_w = pad_x + dot_r * 2 + gap + text_w + pad_x
        th = fm.height() + 8

        right_candidates = [w_rect.right() - 10.0]
        if not sensor_rect.isNull():
            right_candidates.append(sensor_rect.left() - 8.0)
        if not name_box.isNull():
            right_candidates.append(name_box.left() - 8.0)
        right_limit = min(right_candidates)
        if status_rect.isNull():
            pill_x = 10.0
            pill_y = 8.0
            if pill_x + pill_w > right_limit:
                top_bottoms = [r.bottom() for r in (name_box, sensor_rect) if not r.isNull()]
                if top_bottoms:
                    pill_y = max(top_bottoms) + 6.0
        elif not self._status_is_warning and status_rect.right() + 6.0 + pill_w <= right_limit:
            pill_x = status_rect.right() + 6.0
            pill_y = status_rect.top()
        else:
            pill_x = 10.0
            pill_y = status_rect.bottom() + 6.0

        max_w = w_rect.right() - pill_x - 10.0
        if max_w < dot_r * 2 + pad_x * 2 or pill_y + th > w_rect.bottom() - 8.0:
            return QRectF()
        pill_w = min(pill_w, max_w)
        pill = QRectF(pill_x, pill_y, pill_w, th)

        p.setPen(QPen(QColor(148, 163, 184, 75), 1.0))
        p.setBrush(QColor(15, 23, 42, 190))
        p.drawRoundedRect(pill, 6, 6)

        dot_cx = pill.left() + pad_x + dot_r
        dot_cy = pill.center().y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._sleep_dot_color)
        p.drawEllipse(QPointF(dot_cx, dot_cy), dot_r, dot_r)

        text_left = dot_cx + dot_r + gap
        text_avail = max(0.0, pill.right() - pad_x - text_left)
        elided = fm.elidedText(self._sleep_text, Qt.TextElideMode.ElideRight, int(text_avail) + 2)
        text_rect = QRectF(text_left, pill.top(), text_avail + 2, pill.height())
        p.setPen(QColor(226, 232, 240))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        return pill

    def _paint_breathing_badge(
        self,
        p: QPainter,
        w_rect: QRectF,
        status_rect: QRectF,
        sleep_rect: QRectF,
        sensor_rect: QRectF,
        name_rect: QRectF | None = None,
    ) -> QRectF:
        if not self._breathing_text:
            return QRectF()
        name_box = name_rect if name_rect is not None else QRectF()
        font = QFont()
        font.setPointSize(9)
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()
        text_w = fm.horizontalAdvance(self._breathing_text)
        dot_r = 3.5
        pad_x = 8.0
        gap = 6.0
        pill_w = pad_x + dot_r * 2 + gap + text_w + pad_x
        th = fm.height() + 8

        row1_right_candidates = [w_rect.right() - 10.0]
        if not sensor_rect.isNull():
            row1_right_candidates.append(sensor_rect.left() - 8.0)
        if not name_box.isNull():
            row1_right_candidates.append(name_box.left() - 8.0)
        row1_right_limit = min(row1_right_candidates)

        if not sleep_rect.isNull():
            on_row1 = sleep_rect.top() <= 14.0
            same_row_limit = row1_right_limit if on_row1 else (w_rect.right() - 10.0)
            if sleep_rect.right() + 6.0 + pill_w <= same_row_limit:
                pill_x = sleep_rect.right() + 6.0
                pill_y = sleep_rect.top()
            else:
                pill_x = 10.0
                pill_y = sleep_rect.bottom() + 6.0
        elif not status_rect.isNull():
            if (
                not self._status_is_warning
                and status_rect.right() + 6.0 + pill_w <= row1_right_limit
            ):
                pill_x = status_rect.right() + 6.0
                pill_y = status_rect.top()
            else:
                pill_x = 10.0
                pill_y = status_rect.bottom() + 6.0
        else:
            pill_x = 10.0
            pill_y = 8.0
            if pill_x + pill_w > row1_right_limit:
                top_bottoms = [r.bottom() for r in (name_box, sensor_rect) if not r.isNull()]
                if top_bottoms:
                    pill_y = max(top_bottoms) + 6.0

        max_w = w_rect.right() - pill_x - 10.0
        if max_w < dot_r * 2 + pad_x * 2 or pill_y + th > w_rect.bottom() - 8.0:
            return QRectF()
        pill_w = min(pill_w, max_w)
        pill = QRectF(pill_x, pill_y, pill_w, th)

        if self._breathing_is_alert:
            p.setPen(QPen(QColor(248, 113, 113, 215), 1.25))
            p.setBrush(QColor(127, 29, 29, 220))
            text_color = QColor(254, 226, 226)
        else:
            p.setPen(QPen(QColor(148, 163, 184, 75), 1.0))
            p.setBrush(QColor(15, 23, 42, 190))
            text_color = QColor(226, 232, 240)
        p.drawRoundedRect(pill, 6, 6)

        dot_cx = pill.left() + pad_x + dot_r
        dot_cy = pill.center().y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._breathing_dot_color)
        p.drawEllipse(QPointF(dot_cx, dot_cy), dot_r, dot_r)

        text_left = dot_cx + dot_r + gap
        text_avail = max(0.0, pill.right() - pad_x - text_left)
        elided = fm.elidedText(
            self._breathing_text, Qt.TextElideMode.ElideRight, int(text_avail) + 2
        )
        text_rect = QRectF(text_left, pill.top(), text_avail + 2, pill.height())
        p.setPen(text_color)
        p.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        return pill

    def _draw_motion_icon(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawEllipse(QPointF(cx, cy), 1.8, 1.8)
        pen = QPen(color, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Subtle symmetric motion arcs around the center dot
        inner = QRectF(cx - 4.2, cy - 4.2, 8.4, 8.4)
        p.drawArc(inner, 140 * 16, 80 * 16)
        p.drawArc(inner, -40 * 16, 80 * 16)
        outer = QRectF(cx - 6.6, cy - 6.6, 13.2, 13.2)
        p.drawArc(outer, 148 * 16, 64 * 16)
        p.drawArc(outer, -32 * 16, 64 * 16)
        p.restore()

    def _draw_sound_icon(self, p: QPainter, cx: float, cy: float, color: QColor) -> None:
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        speaker = QPolygonF(
            [
                QPointF(cx - 5.2, cy - 2.0),
                QPointF(cx - 2.6, cy - 2.0),
                QPointF(cx + 0.2, cy - 4.4),
                QPointF(cx + 0.2, cy + 4.4),
                QPointF(cx - 2.6, cy + 2.0),
                QPointF(cx - 5.2, cy + 2.0),
            ]
        )
        p.drawPolygon(speaker)
        pen = QPen(color, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        wave1 = QRectF(cx - 1.4, cy - 3.0, 5.4, 6.0)
        p.drawArc(wave1, -45 * 16, 90 * 16)
        wave2 = QRectF(cx - 0.6, cy - 5.0, 7.6, 10.0)
        p.drawArc(wave2, -45 * 16, 90 * 16)
        p.restore()

    def _paint_activity_badge(
        self,
        p: QPainter,
        w_rect: QRectF,
        status_rect: QRectF,
        sleep_rect: QRectF,
        sensor_rect: QRectF,
        name_rect: QRectF | None = None,
        breathing_rect: QRectF | None = None,
    ) -> None:
        items: list[tuple[str, str, QColor]] = []
        if self._motion_age_text:
            items.append(("motion", self._motion_age_text, QColor(56, 189, 248)))
        if self._sound_age_text:
            items.append(("sound", self._sound_age_text, QColor(251, 146, 60)))
        if not items:
            return

        name_box = name_rect if name_rect is not None else QRectF()
        breathing_box = breathing_rect if breathing_rect is not None else QRectF()
        font = QFont()
        font.setPointSizeF(8.5)
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()

        pad_x = 8.0
        icon_w = 13.0
        icon_gap = 4.0
        sep = " · "
        sep_w = float(fm.horizontalAdvance(sep))

        content_w = 0.0
        for idx, (_, label, _) in enumerate(items):
            if idx > 0:
                content_w += sep_w
            content_w += icon_w + icon_gap + float(fm.horizontalAdvance(label))

        pill_w = pad_x + content_w + pad_x
        th = fm.height() + 7
        pill_x = w_rect.right() - pill_w - 10.0
        pill_y = (sensor_rect.bottom() + 6.0) if not sensor_rect.isNull() else 8.0

        cand = QRectF(pill_x, pill_y, pill_w, th)
        blockers = [r for r in (status_rect, name_box, sleep_rect, breathing_box) if not r.isNull()]
        for blocker in blockers:
            if cand.intersects(blocker.adjusted(-6.0, -4.0, 6.0, 4.0)):
                pill_y = max(r.bottom() for r in blockers) + 6.0
                cand = QRectF(pill_x, pill_y, pill_w, th)
                break

        if pill_x < 10.0 or pill_y + th > w_rect.bottom() - 12.0:
            return

        p.setPen(QPen(QColor(148, 163, 184, 70), 1.0))
        p.setBrush(QColor(15, 23, 42, 185))
        p.drawRoundedRect(cand, 6, 6)

        cursor_x = cand.left() + pad_x
        cy = cand.center().y()
        for idx, (kind, label, color) in enumerate(items):
            if idx > 0:
                sep_rect = QRectF(cursor_x, cand.top(), sep_w + 1.0, cand.height())
                p.setPen(QColor(148, 163, 184, 180))
                p.drawText(
                    sep_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    sep,
                )
                cursor_x += sep_w
            icon_cx = cursor_x + icon_w * 0.5
            if kind == "motion":
                self._draw_motion_icon(p, icon_cx, cy, color)
            else:
                self._draw_sound_icon(p, icon_cx, cy, color)
            cursor_x += icon_w + icon_gap
            tw = float(fm.horizontalAdvance(label))
            text_rect = QRectF(cursor_x, cand.top(), tw + 2.0, cand.height())
            p.setPen(QColor(226, 232, 240))
            p.drawText(
                text_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                label,
            )
            cursor_x += tw

    def _paint_outer_border(self, p: QPainter, w_rect: QRectF) -> None:
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Subtle crisp outer border so floating window is always legible over dark apps
        p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
        p.drawRect(w_rect.adjusted(0.5, 0.5, -0.5, -0.5))

        if not self._crop_mode and self._pulse_color is not None:
            elapsed = time.monotonic() - self._pulse_started_at
            if 0.0 <= elapsed < self._pulse_duration_sec:
                progress = elapsed / self._pulse_duration_sec
                breath = 0.55 + 0.45 * (math.sin(progress * math.pi * 4.0) ** 2)
                strength = (1.0 - progress) * breath
                outer = QColor(self._pulse_color)
                outer.setAlpha(round(175 * strength))
                p.setPen(QPen(outer, 2.0))
                p.drawRect(w_rect.adjusted(1.0, 1.0, -1.0, -1.0))
                halo = QColor(self._pulse_color)
                halo.setAlpha(round(55 * strength))
                p.setPen(QPen(halo, 1.5))
                p.drawRect(w_rect.adjusted(2.5, 2.5, -2.5, -2.5))

    # ------------------------------------------------------------------ mouse events
    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if event.button() == Qt.MouseButton.RightButton:
            self._end_window_drag()
            self.context_menu_requested.emit(event.globalPosition())
            event.accept()
            return

        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        if self._crop_mode:
            img_rect = self._full_image_target_rect()
            self._drag_mode = self._hit_test_crop(pos)
            self._drag_start_img_pt = self._widget_to_norm(pos, img_rect)
            self._drag_start_crop = CropRect(
                self._draft_crop.x,
                self._draft_crop.y,
                self._draft_crop.w,
                self._draft_crop.h,
            )
            if self._drag_mode == "new":
                self._draft_crop = CropRect(
                    self._drag_start_img_pt.x(),
                    self._drag_start_img_pt.y(),
                    MIN_CROP_NORM,
                    MIN_CROP_NORM,
                ).clamped(MIN_CROP_NORM)
                self.update()
            event.accept()
            return

        # Normal PiP mode: prefer native compositor resize/move, fall back to manual Qt drag
        # on platforms where startSystemResize/startSystemMove is unsupported (e.g. macOS).
        self._end_window_drag()
        top = self.window()
        if top is None:
            super().mousePressEvent(event)
            return

        edges = self._resize_edges_at(pos)
        win = top.windowHandle()
        if edges != Qt.Edge(0):
            self.resize_started.emit(edges)
            if win is not None and win.startSystemResize(edges):
                event.accept()
                return
            self._window_drag_mode = "resize"
            self._window_drag_edges = edges
            self._window_drag_start_global = event.globalPosition()
            self._window_drag_start_pos = top.pos()
            self._window_drag_start_geom = top.geometry()
            self.setCursor(QCursor(self._cursor_for_edges(edges)))
            event.accept()
            return

        self.move_started.emit()
        if win is not None and win.startSystemMove():
            event.accept()
            return
        self._window_drag_mode = "move"
        self._window_drag_edges = Qt.Edge(0)
        self._window_drag_start_global = event.globalPosition()
        self._window_drag_start_pos = top.pos()
        self._window_drag_start_geom = top.geometry()
        self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
        event.accept()

    def _apply_manual_window_drag(self, global_pos: QPointF) -> None:
        top = self.window()
        if top is None:
            return
        dx = round(global_pos.x() - self._window_drag_start_global.x())
        dy = round(global_pos.y() - self._window_drag_start_global.y())

        if self._window_drag_mode == "move":
            top.move(self._window_drag_start_pos.x() + dx, self._window_drag_start_pos.y() + dy)
            return

        g = self._window_drag_start_geom
        left = g.x()
        top_y = g.y()
        right = g.x() + g.width()
        bottom = g.y() + g.height()
        min_w = max(1, top.minimumWidth())
        min_h = max(1, top.minimumHeight())
        max_w = max(min_w, top.maximumWidth())
        max_h = max(min_h, top.maximumHeight())

        if self._window_drag_edges & Qt.Edge.LeftEdge:
            new_w = max(min_w, min(max_w, right - (left + dx)))
            left = right - new_w
        if self._window_drag_edges & Qt.Edge.RightEdge:
            new_w = max(min_w, min(max_w, (right + dx) - left))
            right = left + new_w
        if self._window_drag_edges & Qt.Edge.TopEdge:
            new_h = max(min_h, min(max_h, bottom - (top_y + dy)))
            top_y = bottom - new_h
        if self._window_drag_edges & Qt.Edge.BottomEdge:
            new_h = max(min_h, min(max_h, (bottom + dy) - top_y))
            bottom = top_y + new_h

        top.setGeometry(left, top_y, right - left, bottom - top_y)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._crop_mode:
            if self._drag_mode is None:
                mode = self._hit_test_crop(pos)
                self.setCursor(QCursor(self._cursor_for_handle(mode)))
                return

            img_rect = self._full_image_target_rect()
            cur = self._widget_to_norm(pos, img_rect)
            s = self._drag_start_crop
            dx = cur.x() - self._drag_start_img_pt.x()
            dy = cur.y() - self._drag_start_img_pt.y()

            if self._drag_mode == "new":
                x1 = min(self._drag_start_img_pt.x(), cur.x())
                y1 = min(self._drag_start_img_pt.y(), cur.y())
                x2 = max(self._drag_start_img_pt.x(), cur.x())
                y2 = max(self._drag_start_img_pt.y(), cur.y())
                self._draft_crop = CropRect(
                    x1, y1, max(MIN_CROP_NORM, x2 - x1), max(MIN_CROP_NORM, y2 - y1)
                ).clamped(MIN_CROP_NORM)
            elif self._drag_mode == "move":
                nx = max(0.0, min(1.0 - s.w, s.x + dx))
                ny = max(0.0, min(1.0 - s.h, s.y + dy))
                self._draft_crop = CropRect(nx, ny, s.w, s.h).clamped(MIN_CROP_NORM)
            else:
                left = s.x
                top = s.y
                right = s.x + s.w
                bottom = s.y + s.h
                if "w" in self._drag_mode:
                    left = max(0.0, min(right - MIN_CROP_NORM, s.x + dx))
                if "e" in self._drag_mode:
                    right = min(1.0, max(left + MIN_CROP_NORM, s.x + s.w + dx))
                if "n" in self._drag_mode:
                    top = max(0.0, min(bottom - MIN_CROP_NORM, s.y + dy))
                if "s" in self._drag_mode:
                    bottom = min(1.0, max(top + MIN_CROP_NORM, s.y + s.h + dy))
                self._draft_crop = CropRect(left, top, right - left, bottom - top).clamped(
                    MIN_CROP_NORM
                )

            self.update()
            event.accept()
            return

        if self._window_drag_mode is not None:
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self._end_window_drag()
            else:
                self._apply_manual_window_drag(event.globalPosition())
                event.accept()
                return

        edges = self._resize_edges_at(pos)
        self.setCursor(QCursor(self._cursor_for_edges(edges)))
        self.pointer_activity.emit()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._crop_mode and self._drag_mode is not None:
            self._drag_mode = None
            event.accept()
            return
        if self._window_drag_mode is not None and event.button() == Qt.MouseButton.LeftButton:
            self._end_window_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if not self._crop_mode and event.button() == Qt.MouseButton.LeftButton:
            self._end_window_drag()
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def hideEvent(self, event) -> None:
        self._end_window_drag()
        super().hideEvent(event)

    def focusOutEvent(self, event) -> None:
        self._end_window_drag()
        super().focusOutEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self._end_window_drag()
        super().changeEvent(event)
