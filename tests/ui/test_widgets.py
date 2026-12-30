import pytest
from PySide6.QtCore import QTimer, qInstallMessageHandler
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QDateEdit, QFileDialog, QWidget
from pytestqt.qtbot import QtBot

from gelinspect.ui.widgets.badge import StatusBadge
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.date_edit import OptionalDateEdit
from gelinspect.ui.widgets.icons import IconLoader, available_icons
from gelinspect.ui.widgets.marks import WellState
from gelinspect.ui.widgets.side_nav import DEFAULT_NAV, SideNav
from gelinspect.ui.widgets.sparkline import Sparkline
from gelinspect.ui.widgets.stat_card import ReadoutCard
from gelinspect.ui.widgets.step_indicator import StepIndicator
from gelinspect.ui.widgets.tabs import Tabs
from gelinspect.ui.widgets.toast import Toast


def test_data_table_empty_state(qtbot: QtBot) -> None:
    table = DataTable([Column("a", "A")], empty_title="没有数据")
    qtbot.addWidget(table)
    assert table.is_empty_state_visible()
    table.set_rows([{"a": 1}, {"a": WellState.POSITIVE}])
    assert not table.is_empty_state_visible()
    assert table.row_count() == 2
    table.set_rows([])
    assert table.is_empty_state_visible()


def test_toast_shows_and_expires(qtbot: QtBot) -> None:
    host = QWidget()
    host.resize(400, 300)
    qtbot.addWidget(host)
    host.show()
    toast = Toast.show_message(host, "已保存", "success", timeout_ms=50)
    assert toast.isVisible()
    assert toast.x() + toast.width() <= host.width()
    qtbot.waitUntil(lambda: not host.findChildren(Toast), timeout=2000)


def test_button_min_height_and_variant(qtbot: QtBot) -> None:
    button = Button("停止", ButtonVariant.DANGER, icon="x")
    qtbot.addWidget(button)
    button.show()
    assert button.height() >= 44
    assert button.property("variant") == "danger"


def test_side_nav_selection(qtbot: QtBot) -> None:
    nav = SideNav(DEFAULT_NAV)
    qtbot.addWidget(nav)
    with qtbot.waitSignal(nav.currentChanged) as blocker:
        nav.set_current("history")
    assert blocker.args == ["history"]
    assert nav.current() == "history"


def test_step_tabs_badge_sparkline_paint(qtbot: QtBot) -> None:
    widgets: list[QWidget] = [
        StepIndicator(["a", "b", "c"], 1),
        Tabs(["x", "y"]),
        StatusBadge("ok", "success"),
        Sparkline([36.9, 37.0, 37.2]),
        Sparkline([], compact=True),
    ]
    for w in widgets:
        qtbot.addWidget(w)
        w.resize(w.sizeHint())
        assert not w.grab().isNull()


@pytest.mark.parametrize("font_scale", ["small", "system", "large"])
def test_readout_value_keeps_its_font_metrics_height(
    qtbot: QtBot, qapp: QApplication, font_scale: str
) -> None:
    from gelinspect.services.appearance_service import AppearancePreferences
    from gelinspect.ui.theme.appearance import apply_appearance

    apply_appearance(qapp, AppearancePreferences(font_scale=font_scale))
    try:
        card = ReadoutCard("室温", "37.1", "℃")
        qtbot.addWidget(card)
        card.resize(560, card.sizeHint().height())
        card.show()
        qtbot.wait(20)
        assert "37.1" in card._value.text() and "℃" in card._value.text()
        assert card._value.height() >= card._value.sizeHint().height()
    finally:
        apply_appearance(qapp, AppearancePreferences())


def test_all_icons_load(qapp: QApplication) -> None:
    names = available_icons()
    assert len(names) >= 20
    for name in names:
        assert not IconLoader.pixmap(name, 18, "primary").isNull()


def test_toast_can_be_replaced_after_native_deletion(qtbot: QtBot) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    host = QWidget()
    qtbot.addWidget(host)
    first = Toast.show_message(host, "第一条", timeout_ms=0)
    # 也覆盖外部直接删除；此时 Python 引用仍在，但原生对象已经不存在。
    first.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(first)
    second = Toast.show_message(host, "第二条", timeout_ms=0)
    assert second.message_label.text() == "第二条"
    assert isValid(second)


def test_toast_repeated_replacement_and_expiry(qtbot: QtBot) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent

    host = QWidget()
    qtbot.addWidget(host)
    host.show()
    for index in range(30):
        first = Toast.show_message(host, f"保存 {index}", timeout_ms=0)
        second = Toast.show_message(host, f"替换 {index}", timeout_ms=1)
        # 重复关闭旧提示不能清除当前提示的引用。
        first.dismiss()
        assert getattr(host, "_gel_toast", None) is second
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qtbot.waitUntil(lambda: getattr(host, "_gel_toast", None) is None, timeout=2000)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not host.findChildren(Toast)
        host.resize(400 + index, 300)


def test_toast_expiry_regression_in_separate_process() -> None:
    """原生崩溃必须由独立进程的退出状态检测，不能靠捕获 Python 异常。"""
    import os
    import subprocess
    import sys

    script = """
from PySide6.QtCore import QTimer, qInstallMessageHandler
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QDateEdit, QFileDialog, QWidget
from PySide6.QtCore import QCoreApplication, QEvent
from gelinspect.ui.widgets.toast import Toast
app = QApplication([])
host = QWidget()
for i in range(50):
    toast = Toast.show_message(host, str(i), timeout_ms=0)
    toast.dismiss()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
Toast.show_message(host, "done", timeout_ms=0)
host.deleteLater()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
"""
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", script],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("dpi,pixels", [(96, 13), (144, 16)])
def test_date_calendar_accepts_pixel_font_without_qt_warning(
    qapp: QApplication, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, dpi: int, pixels: int
) -> None:
    original = qapp.font()
    font = QFont(original)
    font.setPixelSize(pixels)
    qapp.setFont(font)
    monkeypatch.setattr(OptionalDateEdit, "logicalDpiY", lambda self: dpi)
    warnings: list[str] = []
    previous = qInstallMessageHandler(lambda _kind, _context, message: warnings.append(message))
    try:
        date_edit = OptionalDateEdit()
        qtbot.addWidget(date_edit)
        assert date_edit.font().pointSizeF() == pytest.approx(pixels * 72 / dpi, abs=0.1)
        assert not any("QFont::setPointSize" in message for message in warnings)
    finally:
        qInstallMessageHandler(previous)
        qapp.setFont(original)


def test_date_calendar_preserves_point_font(qapp: QApplication, qtbot: QtBot) -> None:
    original = qapp.font()
    font = QFont(original)
    font.setPointSizeF(11)
    qapp.setFont(font)
    try:
        date_edit = OptionalDateEdit()
        qtbot.addWidget(date_edit)
        assert date_edit.font().pointSizeF() == pytest.approx(11)
    finally:
        qapp.setFont(original)


@pytest.mark.parametrize("palette", ["teal", "blue", "gray"])
@pytest.mark.parametrize("font_scale", ["small", "system", "large"])
def test_readout_curve_expands_with_card(
    qtbot: QtBot, qapp: QApplication, palette: str, font_scale: str
) -> None:
    from gelinspect.services.appearance_service import AppearancePreferences
    from gelinspect.ui.theme.appearance import apply_appearance

    apply_appearance(qapp, AppearancePreferences(palette=palette, font_scale=font_scale))
    sparkline = Sparkline([36.8, 37.0], compact=True)
    card = ReadoutCard("温度", "37.0", "℃", sparkline=sparkline)
    card.body.addStretch(1)
    qtbot.addWidget(card)
    card.resize(700, 320)
    card.show()
    qtbot.wait(20)
    assert sparkline.height() >= 180
    assert sparkline.height() <= card.height()
    assert sparkline.values() == [36.8, 37.0]
    apply_appearance(qapp, AppearancePreferences())


def test_standard_qt_calendar_and_file_dialog_keep_valid_font_sizes(
    qapp: QApplication, qtbot: QtBot
) -> None:
    from gelinspect.services.appearance_service import AppearancePreferences
    from gelinspect.ui.theme.appearance import apply_appearance

    warnings: list[str] = []
    previous = qInstallMessageHandler(lambda _kind, _context, message: warnings.append(message))
    try:
        for scale in ("small", "system", "large"):
            apply_appearance(qapp, AppearancePreferences(font_scale=scale))
            assert qapp.font().pointSizeF() > 0
            edit = QDateEdit()
            qtbot.addWidget(edit)
            edit.setCalendarPopup(True)
            edit.show()
            qapp.processEvents()
            dialog = QFileDialog()
            qtbot.addWidget(dialog)
            dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            QTimer.singleShot(0, dialog.reject)
            dialog.exec()
        assert not any("QFont::setPointSize" in message for message in warnings)
    finally:
        qInstallMessageHandler(previous)
        apply_appearance(qapp, AppearancePreferences())


def test_wheel_guard_blocks_accidental_switching_and_scrolls_parent(
    qapp: QApplication, qtbot: QtBot
) -> None:
    from datetime import date

    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QComboBox, QScrollArea, QSlider, QVBoxLayout, QWidget

    from gelinspect.ui.widgets.date_edit import OptionalDateEdit
    from gelinspect.ui.widgets.tabs import Tabs
    from gelinspect.ui.widgets.util import install_wheel_guard

    install_wheel_guard(qapp)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.resize(360, 180)
    container = QWidget()
    layout = QVBoxLayout(container)
    combo = QComboBox()
    combo.addItems(["A", "B", "C"])
    date_edit = OptionalDateEdit()
    date_edit.set_value(date(2026, 12, 1))
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 100)
    slider.setValue(50)
    tabs = Tabs(["T1", "T2", "T3"])
    spacer = QWidget()
    spacer.setMinimumHeight(400)
    for w in (combo, date_edit, slider, tabs, spacer):
        layout.addWidget(w)
    scroll.setWidget(container)
    qtbot.addWidget(scroll)
    scroll.show()
    qapp.processEvents()

    def send_wheel(target: QWidget, delta_y: int = -120) -> None:
        event = QWheelEvent(
            QPointF(10, 10),
            QPointF(10, 10),
            QPoint(0, 0),
            QPoint(0, delta_y),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        qapp.sendEvent(target, event)

    from PySide6.QtCore import QPoint

    bar = scroll.verticalScrollBar()
    assert bar.value() == 0

    send_wheel(combo)
    assert combo.currentIndex() == 0
    assert bar.value() > 0

    before = bar.value()
    send_wheel(date_edit)
    assert date_edit.value() == date(2026, 12, 1)
    assert bar.value() >= before

    send_wheel(slider)
    assert slider.value() == 50

    send_wheel(tabs._bar)
    assert tabs.current() == 0


def test_data_table_header_alignment_matches_column_config(qtbot: QtBot) -> None:
    from PySide6.QtCore import Qt

    table = DataTable(
        [
            Column("left_col", "左对齐"),
            Column("right_col", "右对齐", align_right=True),
        ]
    )
    qtbot.addWidget(table)
    assert table.model.headerData(
        0, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole
    ) == int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    assert table.model.headerData(
        1, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole
    ) == int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


def test_optional_date_edit_blank_and_highlights_today_on_popup(
    qapp: QApplication, qtbot: QtBot
) -> None:
    from datetime import date

    from PySide6.QtCore import QDate, QPoint, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QCalendarWidget

    edit = OptionalDateEdit()
    edit.resize(180, 44)
    qtbot.addWidget(edit)
    edit.show()
    qapp.processEvents()

    assert edit.value() is None
    calendar = edit.calendarWidget()
    assert calendar is not None
    assert calendar.verticalHeaderFormat() == QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader
    assert calendar.selectedDate() == QDate.currentDate()

    QTest.mouseClick(
        edit,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QPoint(edit.width() - 10, edit.height() // 2),
    )
    qapp.processEvents()
    assert edit.value() is None
    assert calendar.selectedDate() == QDate.currentDate()
    calendar.hide()

    edit.set_value(date(2026, 5, 1))
    assert edit.value() == date(2026, 5, 1)
    edit.set_value(None)
    assert edit.value() is None
    assert calendar.selectedDate() == QDate.currentDate()

    # 空值时按上下方向键或输入数字，不应误跳到 2000/2001 年
    QTest.keyClick(edit, Qt.Key.Key_Up)
    qapp.processEvents()
    assert edit.value() is None
    assert calendar.selectedDate() == QDate.currentDate()
    calendar.hide()

    QTest.keyClick(edit, Qt.Key.Key_2)
    qapp.processEvents()
    assert edit.value() is None

    # 直接调用 stepBy 时也从今天起算，绝不跳到 2000/2001 年
    edit.stepBy(1)
    assert edit.value() == date(
        QDate.currentDate().year(),
        QDate.currentDate().month(),
        QDate.currentDate().day(),
    )
    QTest.keyClick(edit, Qt.Key.Key_Delete)
    assert edit.value() is None
