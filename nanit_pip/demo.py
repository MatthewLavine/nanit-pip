"""Animated night-vision crib demo feed for testing cropping & PiP without a live stream."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen


def render_demo_frame(width: int = 960, height: int = 540, now: float | None = None) -> QImage:
    """Render a synthetic overhead nursery camera frame with a crib in the middle."""
    t = time.monotonic() if now is None else now
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor(18, 22, 26))

    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # Subtle radial-like nursery floor vignette (night-vision grayscale/blue tint)
    bg_grad = QLinearGradient(0, 0, width, height)
    bg_grad.setColorAt(0.0, QColor(24, 29, 34))
    bg_grad.setColorAt(0.5, QColor(36, 42, 48))
    bg_grad.setColorAt(1.0, QColor(18, 22, 26))
    p.fillRect(0, 0, width, height, bg_grad)

    # Nursery rug & wall trim outside the crib (so cropping to the crib is obvious)
    p.setPen(QPen(QColor(52, 60, 68), 2))
    p.setBrush(QColor(30, 36, 42))
    p.drawRoundedRect(QRectF(width * 0.05, height * 0.08, width * 0.18, height * 0.35), 8, 8)
    p.drawRoundedRect(QRectF(width * 0.78, height * 0.52, width * 0.17, height * 0.38), 8, 8)

    # Crib frame (centered slightly right-of-center to test asymmetric cropping)
    crib = QRectF(width * 0.28, height * 0.16, width * 0.48, height * 0.68)
    p.setPen(QPen(QColor(175, 185, 195), 8))
    p.setBrush(QColor(54, 62, 70))
    p.drawRoundedRect(crib, 16, 16)

    # Crib mattress
    mattress = crib.adjusted(14, 14, -14, -14)
    p.setPen(QPen(QColor(115, 125, 135), 2))
    p.setBrush(QColor(82, 92, 102))
    p.drawRoundedRect(mattress, 10, 10)

    # Subtle slat ticks on top and bottom rails
    p.setPen(QPen(QColor(135, 145, 155), 3))
    slats = 10
    for i in range(1, slats):
        sx = crib.left() + crib.width() * (i / slats)
        p.drawLine(QPointF(sx, crib.top() - 3), QPointF(sx, crib.top() + 8))
        p.drawLine(QPointF(sx, crib.bottom() - 8), QPointF(sx, crib.bottom() + 3))

    # Gently breathing sleeping baby silhouette inside the crib
    breath = math.sin(t * 2.0) * 3.0
    cx = mattress.center().x() + math.sin(t * 0.35) * 4.0
    cy = mattress.center().y() + 8.0

    # Sleep sack / body
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(185, 196, 206))
    body_rect = QRectF(cx - 46 - breath * 0.5, cy - 22 - breath * 0.3, 92 + breath, 104 + breath)
    p.drawRoundedRect(body_rect, 34, 34)

    # Head
    p.setBrush(QColor(215, 222, 230))
    p.drawEllipse(QPointF(cx, cy - 42), 26, 24)

    # Timestamp & demo watermark (top-left, like a camera OSD)
    font = QFont("monospace", 12)
    font.setBold(True)
    p.setFont(font)
    p.setPen(QColor(180, 210, 225, 210))
    ts = time.strftime("%H:%M:%S")
    p.drawText(
        QRectF(18, 14, width - 36, 28),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        f"DEMO NURSERY CAM  •  {ts}  •  69°F  48%",
    )

    p.end()
    return img
