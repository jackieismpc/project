"""新建实验向导用到的小部件：试剂卡片、状态横幅和汇总磁贴。

只负责显示和发出信号，业务判断在 ``services/`` 里。颜色全部来自 QSS 的 token。
"""

from __future__ import annotations

import math

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.enums import ReagentKind
from gelinspect.interfaces.storage import ConsumableRecord
from gelinspect.interfaces.traceability import ReagentInput
from gelinspect.services.reagent_service import ReagentScan
from gelinspect.ui.labels import (
    describe_scan,
    reagent_kind_label,
)
from gelinspect.ui.widgets.badge import BadgeTone, StatusBadge
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.icons import IconLoader
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.reagent_result import ReagentResultView
from gelinspect.ui.widgets.util import repolish


class Banner(QFrame):
    """整行的状态横幅：图标、标题和若干行说明；没有内容时隐藏。"""

    closed = Signal()

    def __init__(self, parent: QWidget | None = None, *, closable: bool = False) -> None:
        """创建横幅，初始隐藏。

        Args:
            parent: 父控件。
            closable: 是否在右侧显示关闭图标按钮。
        """
        super().__init__(parent)
        self.setProperty("role", "banner")
        self.setProperty("tone", "info")
        outer = QHBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(12)
        self._icon = Label()
        self._icon.setFixedSize(24, 24)
        outer.addWidget(self._icon, 0, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout()
        column.setSpacing(2)
        self.title = Label("", "h2")
        self.title.setWordWrap(True)
        self.detail = Label("", "body")
        self.detail.setWordWrap(True)
        column.addWidget(self.title)
        column.addWidget(self.detail)
        outer.addLayout(column, 1)
        self.close_button = Button("", ButtonVariant.SECONDARY, icon="x")
        self.close_button.setFixedSize(32, 32)
        self.close_button.setMinimumHeight(32)
        self.close_button.setVisible(closable)
        self.close_button.clicked.connect(self._dismiss)
        outer.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        self._retranslate_close()
        self.setVisible(False)

    def _retranslate_close(self) -> None:
        text = self.tr("关闭")
        self.close_button.setAccessibleName(text)
        self.close_button.setToolTip(text)

    def set_closable(self, closable: bool) -> None:
        """设置右侧关闭按钮是否显示。"""
        self.close_button.setVisible(closable)

    def _dismiss(self) -> None:
        self.clear()
        self.closed.emit()

    def show_message(self, tone: str, icon: str, title: str, detail: str = "") -> None:
        """显示横幅。

        Args:
            tone: ``danger``、``warning`` 或 ``info``。
            icon: Lucide 图标名。
            title: 标题。
            detail: 说明，多行用换行分隔。
        """
        self.setProperty("tone", tone)
        color = {"danger": "danger", "warning": "warning", "success": "success"}.get(
            tone, "primary"
        )
        self._icon.setPixmap(IconLoader.pixmap(icon, 22, color))
        self.title.setText(title)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))
        self.setAccessibleName(f"{title} {detail}".strip())
        repolish(self)
        self.setVisible(True)

    def clear(self) -> None:
        """隐藏横幅。"""
        self.setVisible(False)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新关闭按钮提示。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self._retranslate_close()


class ReagentCard(QFrame):
    """步骤 2 的一张试剂卡：扫码输入、校验结果和示例码。

    扫码枪是键盘楔式：它把码当作键盘输入并以回车结束，所以输入框的回车就是触发点；
    手输后按回车或点“校验”效果相同。

    Signals:
        scanRequested: 请求校验，参数为试剂种类的值和输入的文字。
    """

    scanRequested = Signal(str, str)  # noqa: N815
    inputChanged = Signal(str)  # noqa: N815

    def __init__(self, kind: ReagentKind, parent: QWidget | None = None) -> None:
        """创建卡片。

        Args:
            kind: 这张卡对应的试剂种类。
            parent: 父控件。
        """
        super().__init__(parent)
        self.kind = kind
        self.setProperty("role", "reagent")
        self.setProperty("state", "idle")
        self._scan: ReagentScan | None = None
        self._consumables: list[ConsumableRecord] = []
        self._scan_enabled = True
        self._mode = "scan"
        self._updating = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.title = Label("", "h2")
        self.badge = StatusBadge("", BadgeTone.NEUTRAL)
        header.addWidget(self.title)
        header.addStretch(1)
        header.addWidget(self.badge)
        layout.addLayout(header)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.input = QLineEdit()
        self.input.setMinimumHeight(44)
        self.input.setClearButtonEnabled(False)
        self.input.returnPressed.connect(self._emit_scan)
        self.input.textChanged.connect(self._edited)
        self.scan_mode_button = Button("", ButtonVariant.SECONDARY)
        self.manual_mode_button = Button("", ButtonVariant.SECONDARY)
        self.scan_mode_button.setCheckable(True)
        self.manual_mode_button.setCheckable(True)
        self.scan_mode_button.setChecked(True)
        self.scan_mode_button.clicked.connect(lambda: self.set_mode("scan"))
        self.manual_mode_button.clicked.connect(lambda: self.set_mode("manual"))
        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        mode_row.addWidget(self.scan_mode_button)
        mode_row.addWidget(self.manual_mode_button)
        mode_row.addStretch(1)
        layout.addLayout(mode_row)
        self.product_input = QLineEdit()
        self.batch_input = QLineEdit()
        self.expiry_input = QLineEdit()
        self.sensitivity_input = QLineEdit()
        self.sensitivity_input.setReadOnly(kind is not ReagentKind.LAL_REAGENT)
        self.product_label = Label("", "field-lab")
        self.batch_label = Label("", "field-lab")
        self.expiry_label = Label("", "field-lab")
        self.sensitivity_label = Label("", "field-lab")
        self.expiry_hint = Label("", "meta")
        self.expiry_hint.setWordWrap(True)
        self.manual_fields = [
            self.product_input,
            self.batch_input,
            self.expiry_input,
            self.sensitivity_input,
        ]
        for field in self.manual_fields:
            field.textChanged.connect(self._edited)
        self.manual_fields_box = QVBoxLayout()
        self.manual_fields_box.setSpacing(8)
        self._manual_rows: list[tuple[QWidget, QLineEdit]] = []
        for label, field, hint in (
            (self.product_label, self.product_input, None),
            (self.batch_label, self.batch_input, None),
            (self.expiry_label, self.expiry_input, self.expiry_hint),
            (self.sensitivity_label, self.sensitivity_input, None),
        ):
            label.setMinimumWidth(92)
            label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row_widget = QWidget()
            row_layout = QVBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(3)
            line = QHBoxLayout()
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(10)
            line.addWidget(label, 0)
            line.addWidget(field, 1)
            row_layout.addLayout(line)
            if hint is not None:
                hint_row = QHBoxLayout()
                hint_row.setContentsMargins(102, 0, 0, 0)
                hint_row.addWidget(hint, 1)
                row_layout.addLayout(hint_row)
            row_widget.setVisible(False)
            self._manual_rows.append((row_widget, field))
            self.manual_fields_box.addWidget(row_widget)
        layout.addLayout(self.manual_fields_box)
        self.scan_button = Button("", ButtonVariant.SECONDARY)
        self.scan_button.clicked.connect(self._emit_scan)
        row.addWidget(self.input, 1)
        row.addWidget(self.scan_button)
        layout.addLayout(row)
        self.message = Label("", "warn")
        self.message.setWordWrap(True)
        self.message.setVisible(False)
        layout.addWidget(self.message)
        self.result = ReagentResultView()
        layout.addWidget(self.result)
        self.samples_title = Label("", "lab")
        layout.addWidget(self.samples_title)
        self.samples_scroll = QScrollArea()
        self.samples_scroll.setWidgetResizable(True)
        self.samples_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.samples_scroll.setMaximumHeight(140)
        samples_container = QWidget()
        self.samples_box = QVBoxLayout(samples_container)
        self.samples_box.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.samples_box.setContentsMargins(0, 0, 0, 0)
        self.samples_box.setSpacing(2)
        self.samples_scroll.setWidget(samples_container)
        layout.addWidget(self.samples_scroll)
        layout.addStretch(1)
        self.retranslate()

    # ------------------------------------------------------------------ 公共接口

    def scan(self) -> ReagentScan | None:
        """当前显示的校验结果。

        Returns:
            结果，尚未校验时为 None。
        """
        return self._scan

    def input_payload(self) -> ReagentInput:
        """读取卡片当前输入，字段由服务层统一解析校验。"""
        from datetime import date

        expiry_text = self.expiry_input.text().strip()
        try:
            expiry = date.fromisoformat(expiry_text) if expiry_text else None
        except ValueError:
            expiry = None
        sens_text = self.sensitivity_input.text().strip()
        try:
            sensitivity = float(sens_text) if sens_text else None
        except ValueError:
            sensitivity = None
        error = (
            "有效期格式应为 YYYY-MM-DD"
            if self._mode == "manual" and expiry_text and expiry is None
            else ""
        )
        if (
            self._mode == "manual"
            and sens_text
            and (sensitivity is None or not math.isfinite(sensitivity) or sensitivity <= 0)
            and not error
        ):
            error = "标示灵敏度必须是大于 0 的有限数"
        return ReagentInput(
            mode=self._mode,
            raw_code=self.input.text(),
            product_code=self.product_input.text(),
            batch_no=self.batch_input.text(),
            expiry_date=expiry,
            labeled_sensitivity=sensitivity,
            validation_error=error,
            raw_fields={
                "product_code": self.product_input.text(),
                "batch_no": self.batch_input.text(),
                "expiry_date": expiry_text,
                "labeled_sensitivity": self.sensitivity_input.text(),
            },
        )

    def set_mode(self, mode: str) -> None:
        """切换扫码与手动录入并使旧校验失效。"""
        self._mode = mode
        self.scan_mode_button.setChecked(mode == "scan")
        self.manual_mode_button.setChecked(mode == "manual")
        self.input.setVisible(mode == "scan")
        self.scan_button.setVisible(True)
        for row_widget, field in self._manual_rows:
            visible = mode == "manual" and (
                field is not self.sensitivity_input or self.kind is ReagentKind.LAL_REAGENT
            )
            row_widget.setVisible(visible)
            field.setVisible(visible)
        self._invalidate()

    def _edited(self, _text: str = "") -> None:
        if not self._updating:
            self._invalidate()

    def _invalidate(self) -> None:
        if self._scan is not None:
            self.set_scan(None)
            self.inputChanged.emit(self.kind.value)

    def clear(self) -> None:
        """重置卡片到初始扫码空状态。"""
        self._scan = None
        self._updating = True
        try:
            self.input.clear()
            self.product_input.clear()
            self.batch_input.clear()
            self.expiry_input.clear()
            self.sensitivity_input.clear()
            self.result.clear()
            self.message.setVisible(False)
            self.set_mode("scan")
        finally:
            self._updating = False
        self._refresh_state()

    def set_scan(self, scan: ReagentScan | None) -> None:
        """显示校验结果并更新卡片状态。

        Args:
            scan: 校验结果；None 表示清空。
        """
        self._scan = scan
        self._updating = True
        if scan is None:
            self.result.clear()
            self.message.setVisible(False)
        else:
            if self._mode == "scan":
                self.input.setText(scan.raw)
            self.sensitivity_input.setText(
                "" if scan.labeled_sensitivity is None else str(scan.labeled_sensitivity)
            )
            if scan.batch_no is not None and scan.kind is self.kind:
                self.result.set_scan(scan, self.kind)
                self.message.setVisible(False)
            else:  # 读不出码、种类放错：只提示，不当作这张卡的批次
                self.result.clear()
                self.message.setText(describe_scan(scan, self.kind))
                self.message.setVisible(True)
        self._updating = False
        self._refresh_state()

    def set_consumables(self, items: list[ConsumableRecord]) -> None:
        """设置耗材库快捷填入列表。"""
        self._consumables = list(items)
        self._clear_samples_box()
        for item in self._consumables:
            label = (
                f"{item.batch_no} ({item.expiry_date.isoformat()})"
                if item.expiry_date
                else item.batch_no
            )
            button = Button(label, ButtonVariant.SECONDARY)
            button.setProperty("role", "link")
            button.setMinimumHeight(32)
            button.setEnabled(self._scan_enabled)
            button.setToolTip(self.tr("点击快捷填入并校验：{code}").format(code=item.product_code))
            button.clicked.connect(lambda _=False, rec=item: self._use_consumable(rec))
            self.samples_box.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
        has_items = bool(self._consumables)
        self.samples_title.setVisible(has_items)
        self.samples_scroll.setVisible(has_items)

    def _clear_samples_box(self) -> None:
        while self.samples_box.count():
            item = self.samples_box.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def focus_input(self) -> None:
        """把光标放到输入框，方便直接扫码。"""
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)
        self.input.selectAll()

    def set_scan_enabled(self, enabled: bool) -> None:
        """启用或禁用扫码输入（没有权限时禁用）。

        Args:
            enabled: 是否可用。
        """
        self._scan_enabled = enabled
        for widget in (self.input, self.scan_button):
            widget.setEnabled(enabled)
        for i in range(self.samples_box.count()):
            item = self.samples_box.itemAt(i)
            btn = item.widget() if item is not None else None
            if btn is not None:
                btn.setEnabled(enabled)
        self.input.setToolTip("" if enabled else self.tr("当前角色无此权限"))

    # ------------------------------------------------------------------ 内部

    def _emit_scan(self) -> None:
        text = self.input.text() if self._mode == "scan" else "manual"
        if text.strip():
            self.scanRequested.emit(self.kind.value, text)

    def _use_consumable(self, item: ConsumableRecord) -> None:
        if self._mode == "scan" and item.raw_code:
            self.input.setText(item.raw_code)
            self._emit_scan()
            return
        self.set_mode("manual")
        self._updating = True
        self.product_input.setText(item.product_code)
        self.batch_input.setText(item.batch_no)
        self.expiry_input.setText(item.expiry_date.isoformat() if item.expiry_date else "")
        self.sensitivity_input.setText(
            "" if item.labeled_sensitivity is None else f"{item.labeled_sensitivity:g}"
        )
        self._updating = False
        self._emit_scan()

    def _refresh_state(self) -> None:
        scan = self._scan
        if scan is not None and scan.valid:
            state, tone, text = "ok", BadgeTone.SUCCESS, self.tr("已通过")
        elif scan is not None and scan.locks:
            state, tone, text = "bad", BadgeTone.DANGER, self.tr("已锁定")
        elif scan is not None:
            state, tone, text = "idle", BadgeTone.WARNING, self.tr("请重新扫码")
        else:
            state, tone, text = "idle", BadgeTone.NEUTRAL, self.tr("待扫码")
        self.setProperty("state", state)
        self.badge.set_tone(tone)
        self.badge.set_text(text)
        repolish(self)

    def retranslate(self) -> None:
        """按当前语言刷新文字。"""
        name = reagent_kind_label(self.kind)
        self.title.setText(name)
        self.scan_mode_button.setText(self.tr("扫码"))
        self.manual_mode_button.setText(self.tr("手动录入"))
        self.product_label.setText(self.tr("产品编码"))
        self.batch_label.setText(self.tr("批号"))
        self.expiry_label.setText(self.tr("有效期"))
        self.expiry_hint.setText(self.tr("格式：YYYY-MM-DD（可由备案记录补全）"))
        self.sensitivity_label.setText(self.tr("标示灵敏度 λ"))
        self.product_input.setAccessibleName(self.tr("产品编码"))
        self.batch_input.setAccessibleName(self.tr("批号"))
        self.expiry_input.setAccessibleName(self.tr("有效期"))
        self.sensitivity_input.setAccessibleName(self.tr("标示灵敏度 λ"))
        self.input.setPlaceholderText(self.tr("扫码或输入试剂码，按回车确认"))
        self.input.setAccessibleName(self.tr("{name}试剂码").format(name=name))
        self.scan_button.setText(self.tr("校验"))
        self.scan_button.setAccessibleName(self.tr("校验{name}").format(name=name))
        self.samples_title.setText(self.tr("耗材库快捷填入"))
        self.setAccessibleName(name)
        if self._scan is not None and self.message.isVisible():
            self.message.setText(describe_scan(self._scan, self.kind))
        self._refresh_state()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()


class ReagentTile(QFrame):
    """步骤 3 汇总里的一块试剂信息：种类、批号、备案和效期（设计稿的 ``.rc``）。"""

    def __init__(self, kind: ReagentKind, parent: QWidget | None = None) -> None:
        """创建磁贴。

        Args:
            kind: 试剂种类。
            parent: 父控件。
        """
        super().__init__(parent)
        self.kind = kind
        self._scan: ReagentScan | None = None
        self.setProperty("role", "tile")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(2)
        self.title = Label("", "lab")
        self.batch = Label("", "body", mono=True)
        self.status = Label("", "ok")
        self.status.setWordWrap(True)
        for label in (self.title, self.batch, self.status):
            layout.addWidget(label)
        layout.addStretch(1)
        self.retranslate()

    def set_scan(self, scan: ReagentScan | None) -> None:
        """显示校验结果。

        Args:
            scan: 校验结果；None 表示未校验。
        """
        self._scan = scan
        self.retranslate()

    def retranslate(self) -> None:
        """按当前语言刷新文字。"""
        self.title.setText(reagent_kind_label(self.kind))
        scan = self._scan
        if scan is None:
            self.batch.setText("–")
            self.status.setText(self.tr("未校验"))
            self.status.set_role("warn")
            return
        self.batch.setText(scan.batch_no or "–")
        self.status.setText(describe_scan(scan, self.kind))
        self.status.set_role("ok" if scan.valid else "danger")

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
