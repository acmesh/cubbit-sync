"""Programmatically drawn tray/window icons, so the app needs no image assets."""

from __future__ import annotations

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QIcon, QPainter, QPixmap, QPolygonF

STATUS_COLORS = {
    "idle": "#4a90d9",
    "scanning": "#e67e22",
    "uploading": "#27ae60",
    "downloading": "#3498db",
    "conflict": "#9b59b6",
    "error": "#e74c3c",
    "paused": "#95a5a6",
}


def make_icon(status: str = "idle", size: int = 22) -> QIcon:
    """A cloud tinted by status, with a direction arrow while transferring."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)

    color = QColor(STATUS_COLORS.get(status, STATUS_COLORS["idle"]))
    s = size / 22.0

    painter.setBrush(color)
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(QRectF(1 * s, 8 * s, 8 * s, 8 * s))
    painter.drawEllipse(QRectF(5 * s, 4 * s, 10 * s, 10 * s))
    painter.drawEllipse(QRectF(13 * s, 8 * s, 7 * s, 7 * s))
    painter.drawRect(QRectF(2 * s, 12 * s, 18 * s, 4 * s))

    painter.setBrush(Qt.white)
    cx = size / 2.0

    if status == "uploading":
        painter.drawPolygon(QPolygonF([
            QPointF(cx, 14 * s),
            QPointF(cx - 3 * s, 18 * s),
            QPointF(cx - 1.5 * s, 18 * s),
            QPointF(cx - 1.5 * s, 21 * s),
            QPointF(cx + 1.5 * s, 21 * s),
            QPointF(cx + 1.5 * s, 18 * s),
            QPointF(cx + 3 * s, 18 * s),
        ]))
    elif status == "downloading":
        painter.drawPolygon(QPolygonF([
            QPointF(cx, 21 * s),
            QPointF(cx - 3 * s, 17 * s),
            QPointF(cx - 1.5 * s, 17 * s),
            QPointF(cx - 1.5 * s, 14 * s),
            QPointF(cx + 1.5 * s, 14 * s),
            QPointF(cx + 1.5 * s, 17 * s),
            QPointF(cx + 3 * s, 17 * s),
        ]))
    elif status == "scanning":
        painter.drawEllipse(QRectF(cx - 2 * s, 16 * s, 4 * s, 4 * s))
    elif status == "error":
        painter.setPen(Qt.white)
        painter.drawLine(QPointF(cx - 2.5 * s, 15 * s), QPointF(cx + 2.5 * s, 20 * s))
        painter.drawLine(QPointF(cx + 2.5 * s, 15 * s), QPointF(cx - 2.5 * s, 20 * s))

    painter.end()
    return QIcon(pixmap)


def human_bytes(count: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(count) < 1024.0 or unit == "TB":
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1024.0
    return f"{count:.1f} TB"
