"""可以留空的日期输入：留空表示“不限”，统一通过日历弹窗选择。"""

from __future__ import annotations

from datetime import date

from PySide6.QtCore import QDate, QEvent, QObject, QPointF, Qt, QTimer
from PySide6.QtGui import QAction, QFont, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QCalendarWidget,
    QDateEdit,
    QLineEdit,
    QStyle,
    QStyleOptionSpinBox,
    QWidget,
)

from gelinspect.ui.widgets.icons import IconLoader

_EMPTY = QDate(2000, 1, 1)
"""代表“没有填”的日期：显示为空白。"""


class OptionalDateEdit(QDateEdit):
    """带日历弹窗、可以留空的日期输入。

    只允许通过日历弹窗选择或清空，避免用户按固定格式手输或因内部哨兵值
    误跳到很早的日期（如 2000-01-01）。
    """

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
        self._clear_action: QAction | None = None
        line_edit = self.lineEdit()
        if line_edit is not None:
            line_edit.setReadOnly(True)
            line_edit.setCursor(Qt.CursorShape.PointingHandCursor)
            line_edit.installEventFilter(self)
            action = line_edit.addAction(
                IconLoader.icon("x", 14, "ink_muted"),
                QLineEdit.ActionPosition.TrailingPosition,
            )
            action.setToolTip(self.tr("清除日期"))
            action.triggered.connect(lambda _=False: self.set_value(None))
            self._clear_action = action
        self.dateChanged.connect(self._on_date_changed)
        calendar = self.calendarWidget()
        if calendar is not None:
            calendar.installEventFilter(self)
            calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
            self._sync_calendar_to_today()
        self._update_clear_action()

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
        self._update_clear_action()

    def clear(self) -> None:
        """清空已选日期。"""
        self.set_value(None)

    def setReadOnly(self, r: bool) -> None:  # noqa: N802
        """设置只读状态：只读时禁止弹出日历或清空。"""
        super().setReadOnly(r)
        line_edit = self.lineEdit()
        if line_edit is not None:
            line_edit.setReadOnly(True)
            line_edit.setCursor(
                Qt.CursorShape.ArrowCursor if r else Qt.CursorShape.PointingHandCursor
            )
        self._update_clear_action()

    def stepBy(self, steps: int) -> None:  # noqa: N802
        """禁止从 _EMPTY 哨兵日期步进，空值步进时定位到今天。"""
        if self.isReadOnly() or not self.isEnabled():
            return
        if self.value() is None:
            self.setDate(self._today_clamped())
            return
        super().stepBy(steps)

    def _today_clamped(self) -> QDate:
        today = QDate.currentDate()
        min_date = self.minimumDate()
        max_date = self.maximumDate()
        if min_date.isValid() and today < min_date:
            today = min_date
        if max_date.isValid() and today > max_date:
            today = max_date
        return today

    def _update_clear_action(self) -> None:
        if self._clear_action is not None:
            self._clear_action.setVisible(self.value() is not None and not self.isReadOnly())

    def _on_date_changed(self, _new_date: QDate) -> None:
        self._update_clear_action()

    def _sync_calendar_to_today(self) -> None:
        """输入框留空时，把日历弹窗定位并高亮到当前日期（不改变输入框的空值状态）。"""
        calendar = self.calendarWidget()
        if self.value() is not None or calendar is None:
            return
        today = self._today_clamped()
        blocked = calendar.blockSignals(True)
        try:
            calendar.setSelectedDate(today)
            calendar.setCurrentPage(today.year(), today.month())
        finally:
            calendar.blockSignals(blocked)

    def _open_calendar_popup(self) -> None:
        """打开日历弹窗（空值时定位到今天）。"""
        if self.isReadOnly() or not self.isEnabled():
            return
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        arrow_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxArrow,
            self,
        )
        pos = (
            QPointF(arrow_rect.center())
            if arrow_rect.isValid()
            else QPointF(max(1, self.width() - 10), self.height() / 2.0)
        )
        global_pos = QPointF(self.mapToGlobal(pos.toPoint()))
        press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            pos,
            global_pos,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        super().mousePressEvent(press)
        self._sync_calendar_to_today()
        QTimer.singleShot(0, self, self._sync_calendar_to_today)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        """日历弹窗显示时切到当前日期；点击输入区域时直接弹出日历。"""
        if watched is self.calendarWidget() and event.type() is QEvent.Type.Show:
            self._sync_calendar_to_today()
            QTimer.singleShot(0, self, self._sync_calendar_to_today)
        elif (
            watched is self.lineEdit()
            and event.type() is QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and event.button() is Qt.MouseButton.LeftButton
            and not self.isReadOnly()
            and self.isEnabled()
        ):
            self._open_calendar_popup()
            return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        """支持 Delete/Backspace 清空和空格/回车/下箭头打开日历，阻止直接键入 2000 年。"""
        key = event.key()
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab, Qt.Key.Key_Escape):
            super().keyPressEvent(event)
            return
        if self.isReadOnly() or not self.isEnabled():
            event.ignore()
            return
        if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self.set_value(None)
            event.accept()
            return
        if key in (
            Qt.Key.Key_Space,
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Down,
            Qt.Key.Key_Up,
        ):
            self._open_calendar_popup()
            event.accept()
            return
        event.ignore()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """点击控件任意位置（非只读时）打开日历，空值时定位到今天。

        Args:
            event: 鼠标事件。
        """
        if self.isReadOnly() or not self.isEnabled():
            event.ignore()
            return
        super().mousePressEvent(event)
        self._sync_calendar_to_today()
        QTimer.singleShot(0, self, self._sync_calendar_to_today)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新清除按钮提示。"""
        if event.type() == QEvent.Type.LanguageChange and self._clear_action is not None:
            self._clear_action.setToolTip(self.tr("清除日期"))
        super().changeEvent(event)
