"""手绘电子签名画板：支持平滑笔迹、撤销、清空并导出标准透明 PNG。"""

from __future__ import annotations

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QImage,
    QImageWriter,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QWidget

from gelinspect.services.signature_image import SIGNATURE_CANVAS_HEIGHT, SIGNATURE_CANVAS_WIDTH


class SignaturePad(QWidget):
    """手绘签名画板控件（3:1 比例）。"""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        """创建签名画板。

        Args:
            parent: 父控件。
        """
        super().__init__(parent)
        self.setMinimumSize(420, 140)
        self.setFixedHeight(160)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._strokes: list[tuple[float, list[QPointF]]] = []
        self._active_points: list[QPointF] = []
        self._pen_width: float = 3.5

    def set_pen_width(self, width: float) -> None:
        """设置画笔粗细（逻辑像素）。"""
        self._pen_width = max(1.0, float(width))

    def has_strokes(self) -> bool:
        """画板上是否已有有效笔迹。"""
        return bool(self._strokes)

    def clear(self) -> None:
        """清空全部笔迹。"""
        if not self._strokes and not self._active_points:
            return
        self._strokes.clear()
        self._active_points.clear()
        self.update()
        self.changed.emit()

    def undo(self) -> None:
        """撤销最后一笔。"""
        if not self._strokes:
            return
        self._strokes.pop()
        self.update()
        self.changed.emit()

    def export_png_bytes(self) -> bytes:
        """将当前笔迹渲染为标准 ``480 × 160`` 透明 PNG 字节流。"""
        image = QImage(
            SIGNATURE_CANVAS_WIDTH,
            SIGNATURE_CANVAS_HEIGHT,
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = max(1, self.width())
        h = max(1, self.height())
        sx = SIGNATURE_CANVAS_WIDTH / w
        sy = SIGNATURE_CANVAS_HEIGHT / h
        scale = min(sx, sy)
        for width, points in self._strokes:
            pen = QPen(
                QColor(17, 17, 17),
                max(2.0, width * scale),
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            scaled = [QPointF(pt.x() * sx, pt.y() * sy) for pt in points]
            painter.drawPath(_build_path(scaled))
        painter.end()
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        writer = QImageWriter(buf, b"PNG")
        writer.write(image)
        return bytes(ba.data())

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """按下鼠标左键开始一笔。"""
        if event.button() == Qt.MouseButton.LeftButton:
            self._active_points = [event.position()]
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """拖动鼠标追加笔迹点。"""
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._active_points:
            self._active_points.append(event.position())
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """松开鼠标完成一笔。"""
        if event.button() == Qt.MouseButton.LeftButton and self._active_points:
            self._active_points.append(event.position())
            self._strokes.append((self._pen_width, list(self._active_points)))
            self._active_points.clear()
            self.update()
            self.changed.emit()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        """绘制白底边框、辅助基线和所有签名笔迹。"""
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), Qt.GlobalColor.white)
        painter.setPen(QPen(QColor(208, 215, 222), 1))
        painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)
        baseline_y = round(self.height() * 0.72)
        painter.setPen(QPen(QColor(229, 231, 235), 1, Qt.PenStyle.DashLine))
        painter.drawLine(16, baseline_y, max(16, self.width() - 16), baseline_y)

        for width, points in self._strokes:
            painter.setPen(
                QPen(
                    QColor(17, 17, 17),
                    width,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            painter.drawPath(_build_path(points))
        if self._active_points:
            painter.setPen(
                QPen(
                    QColor(17, 17, 17),
                    self._pen_width,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            painter.drawPath(_build_path(self._active_points))
        painter.end()


def _build_path(points: list[QPointF]) -> QPainterPath:
    path = QPainterPath()
    if not points:
        return path
    path.moveTo(points[0])
    if len(points) == 1:
        path.lineTo(points[0] + QPointF(0.1, 0.1))
        return path
    for i in range(1, len(points)):
        prev = points[i - 1]
        curr = points[i]
        mid = QPointF((prev.x() + curr.x()) / 2.0, (prev.y() + curr.y()) / 2.0)
        path.quadTo(prev, mid)
    path.lineTo(points[-1])
    return path
