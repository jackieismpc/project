"""组件内部的小工具。"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QSlider,
    QTabBar,
    QWidget,
)

_GUARDED_WHEEL_TYPES = (QComboBox, QAbstractSpinBox, QSlider, QTabBar)
_APP_GUARD_ATTR = "_gelinspect_wheel_guard"


class WheelGuardFilter(QObject):
    """禁用下拉框、数值/日期框、滑块和标签栏的鼠标滚轮切换，避免滚动页面时误触。

    被拦截的滚轮事件会转发给最近的可滚动祖先 ``QAbstractScrollArea``，
    保证页面仍可平滑滚动；下拉框展开后的弹出列表仍支持滚轮浏览。
    """

    def __init__(self, parent: QObject | None = None) -> None:
        """初始化滚轮误触防护过滤器。

        Args:
            parent: 父级 Qt 对象。
        """
        super().__init__(parent)
        self._forwarding = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        """拦截目标控件的滚轮事件并转发至外层滚动容器。"""
        if self._forwarding or event.type() != QEvent.Type.Wheel:
            return False
        if not isinstance(watched, _GUARDED_WHEEL_TYPES) or not isinstance(event, QWheelEvent):
            return False
        event.ignore()
        scroll_area = _nearest_scroll_area(watched)
        if scroll_area is not None:
            viewport = scroll_area.viewport()
            if viewport is not None:
                local_pos = viewport.mapFromGlobal(event.globalPosition())
                forwarded = QWheelEvent(
                    local_pos,
                    event.globalPosition(),
                    event.pixelDelta(),
                    event.angleDelta(),
                    event.buttons(),
                    event.modifiers(),
                    event.phase(),
                    event.inverted(),
                    event.source(),
                )
                self._forwarding = True
                try:
                    QCoreApplication.sendEvent(viewport, forwarded)
                finally:
                    self._forwarding = False
        return True


def _nearest_scroll_area(widget: QWidget) -> QAbstractScrollArea | None:
    parent = widget.parentWidget()
    while parent is not None:
        if isinstance(parent, QAbstractScrollArea):
            return parent
        parent = parent.parentWidget()
    return None


def install_wheel_guard(app: QApplication) -> WheelGuardFilter:
    """为应用幂等安装滚轮误触防护过滤器。

    Args:
        app: Qt 应用实例。

    Returns:
        已安装的过滤器实例。
    """
    existing = getattr(app, _APP_GUARD_ATTR, None)
    if isinstance(existing, WheelGuardFilter):
        return existing
    guard = WheelGuardFilter(app)
    app.installEventFilter(guard)
    setattr(app, _APP_GUARD_ATTR, guard)
    return guard


def repolish(widget: QWidget) -> None:
    """动态属性变化后让 QSS 重新生效。

    Args:
        widget: 需要刷新样式的控件。
    """
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()
