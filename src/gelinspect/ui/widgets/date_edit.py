"""可以留空的日期输入：留空表示“不限”，点开日历从当前月份选。"""

from __future__ import annotations

from datetime import date

from PySide6.QtCore import QDate, QEvent, QObject, QTimer
from PySide6.QtGui import QFont, QMouseEvent
from PySide6.QtWidgets import QCalendarWidget, QDateEdit, QWidget

_EMPTY = QDate(2000, 1, 1)
"""代表“没有填”的日期：显示为空白。"""


class OptionalDateEdit(QDateEdit):
    """带日历弹窗、可以留空的日期输入。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        """创建输入框，初始为空。

        Args:
            parent: 父控件。
        """
        super().__init__(parent)
        # Qt 日历内部使用点字号；像素字体的 pointSize 为 -1。
        font = QFont(self.font())
        if font.pointSizeF() <= 0 and font.pixelSize() > 0:
            font.setPointSizeF(font.pixelSize() * 72.0 / self.logicalDpiY())
            self.setFont(font)
        self.setCalendarPopup(True)
        self.setDisplayFormat("yyyy-MM-dd")
        self.setMinimumDate(_EMPTY)
        self.setSpecialValueText(" ")
        self.setMinimumHeight(44)
        self.setDate(_EMPTY)
        calendar = self.calendarWidget()
        if calendar is not None:
            calendar.installEventFilter(self)
            calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
            self._sync_calendar_to_today()

    def value(self) -> date | None:
        """当前填的日期。

        Returns:
            日期；留空时为 None。
        """
        current = self.date()
        return None if current == _EMPTY else date(current.year(), current.month(), current.day())

    def set_value(self, value: date | None) -> None:
        """设置日期。

        Args:
            value: 日期，None 表示清空。
        """
        self.setDate(_EMPTY if value is None else QDate(value.year, value.month, value.day))
        if value is None:
            self._sync_calendar_to_today()

    def _sync_calendar_to_today(self) -> None:
        """输入框留空时，把日历弹窗定位并高亮到当前日期（不改变输入框的空值状态）。"""
        calendar = self.calendarWidget()
        if self.value() is not None or calendar is None:
            return
        today = QDate.currentDate()
        min_date = self.minimumDate()
        max_date = self.maximumDate()
        if min_date.isValid() and today < min_date:
            today = min_date
        if max_date.isValid() and today > max_date:
            today = max_date
        blocked = calendar.blockSignals(True)
        try:
            calendar.setSelectedDate(today)
            calendar.setCurrentPage(today.year(), today.month())
        finally:
            calendar.blockSignals(blocked)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        """日历弹窗显示时（含鼠标和键盘 Alt+Down 打开）切到当前日期。"""
        if watched is self.calendarWidget() and event.type() is QEvent.Type.Show:
            self._sync_calendar_to_today()
            QTimer.singleShot(0, self, self._sync_calendar_to_today)
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """点开日历后，空白时把日历翻到当前日期（Qt 在 super 内会重置到 _EMPTY）。

        Args:
            event: 鼠标事件。
        """
        super().mousePressEvent(event)
        self._sync_calendar_to_today()
        QTimer.singleShot(0, self, self._sync_calendar_to_today)
