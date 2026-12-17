"""耗材库录入、编辑与只读查看对话框。"""

from __future__ import annotations

import math
from datetime import date
from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.enums import ReagentKind
from gelinspect.interfaces.storage import ConsumableRecord, StorageBusyError
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
    reagent_kind_label,
)
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.label import Label

ConsumableDialogMode = Literal["create", "edit", "view"]


class ConsumableDialog(QDialog):
    """耗材信息对话框（支持扫码解析/手动新建、编辑、只读查看）。"""

    def __init__(
        self,
        services: AppServices,
        session: Session | None,
        *,
        mode: ConsumableDialogMode,
        consumable: ConsumableRecord | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """创建耗材对话框。

        Args:
            services: 应用服务集合。
            session: 当前登录会话。
            mode: ``create``、``edit`` 或 ``view``。
            consumable: 编辑或查看时传入的原记录。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session = session
        self._mode = mode
        self._consumable = consumable
        self.saved_record: ConsumableRecord | None = None

        self.setModal(True)
        self.setMinimumWidth(480)
        self.setWindowTitle(
            {
                "create": self.tr("新建耗材"),
                "edit": self.tr("编辑耗材"),
                "view": self.tr("查看耗材详情"),
            }[mode]
        )

        root = QVBoxLayout(self)
        root.setSpacing(12)
        root.setContentsMargins(20, 18, 20, 18)

        self.scan_row_widget = QWidget()
        scan_row = QHBoxLayout(self.scan_row_widget)
        scan_row.setContentsMargins(0, 0, 0, 0)
        scan_row.setSpacing(8)
        self.scan_input = QLineEdit()
        self.scan_input.setPlaceholderText(self.tr("扫码或输入试剂码，回车自动解析填入"))
        self.scan_input.returnPressed.connect(self._parse_scan)
        self.scan_button = Button(self.tr("扫码解析"), ButtonVariant.SECONDARY)
        self.scan_button.clicked.connect(self._parse_scan)
        scan_row.addWidget(self.scan_input, 1)
        scan_row.addWidget(self.scan_button)
        self.scan_row_widget.setVisible(mode == "create")
        root.addWidget(self.scan_row_widget)

        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.kind_combo = QComboBox()
        for kind in ReagentKind:
            self.kind_combo.addItem(reagent_kind_label(kind), kind.value)
        self.kind_combo.currentIndexChanged.connect(self._sync_sensitivity_state)

        self.product_input = QLineEdit()
        self.product_input.setPlaceholderText(self.tr("如 GL-LAL-0.25"))
        self.batch_input = QLineEdit()
        self.batch_input.setPlaceholderText(self.tr("如 LAL2606A"))
        self.expiry_input = QLineEdit()
        self.expiry_input.setPlaceholderText(self.tr("YYYY-MM-DD（可留空）"))
        self.sensitivity_input = QLineEdit()
        self.sensitivity_input.setPlaceholderText(self.tr("仅鲎试剂填写，如 0.25"))
        self.manufacturer_input = QLineEdit()
        self.manufacturer_input.setPlaceholderText(self.tr("选填"))
        self.note_input = QLineEdit()
        self.note_input.setPlaceholderText(self.tr("选填"))
        self.raw_code_input = QLineEdit()
        self.raw_code_input.setPlaceholderText(self.tr("扫码原文（选填，便于快捷填入）"))

        form.addRow(self.tr("种类"), self.kind_combo)
        form.addRow(self.tr("产品编码"), self.product_input)
        form.addRow(self.tr("批号"), self.batch_input)
        form.addRow(self.tr("有效期"), self.expiry_input)
        form.addRow(self.tr("标示灵敏度 (EU/mL)"), self.sensitivity_input)
        form.addRow(self.tr("生产厂家"), self.manufacturer_input)
        form.addRow(self.tr("备注"), self.note_input)
        form.addRow(self.tr("原始试剂码"), self.raw_code_input)
        root.addLayout(form)

        self.error_label = Label("", "danger")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        if mode == "view":
            self.close_button = Button(self.tr("关闭"), ButtonVariant.PRIMARY)
            self.close_button.clicked.connect(self.reject)
            buttons.addWidget(self.close_button)
        else:
            self.cancel_button = Button(self.tr("取消"), ButtonVariant.SECONDARY)
            self.cancel_button.clicked.connect(self.reject)
            self.save_button = Button(self.tr("保存"), ButtonVariant.PRIMARY)
            self.save_button.clicked.connect(self._save)
            buttons.addWidget(self.cancel_button)
            buttons.addWidget(self.save_button)
        root.addLayout(buttons)

        if consumable is not None:
            self._populate(consumable)
        self._sync_sensitivity_state()
        if mode == "view":
            self._set_read_only()

    def _populate(self, record: ConsumableRecord) -> None:
        idx = self.kind_combo.findData(record.kind.value)
        if idx >= 0:
            self.kind_combo.setCurrentIndex(idx)
        self.product_input.setText(record.product_code)
        self.batch_input.setText(record.batch_no)
        self.expiry_input.setText(record.expiry_date.isoformat() if record.expiry_date else "")
        self.sensitivity_input.setText(
            "" if record.labeled_sensitivity is None else f"{record.labeled_sensitivity:g}"
        )
        self.manufacturer_input.setText(record.manufacturer)
        self.note_input.setText(record.note)
        self.raw_code_input.setText(record.raw_code)

    def _set_read_only(self) -> None:
        self.kind_combo.setEnabled(False)
        for field in (
            self.product_input,
            self.batch_input,
            self.expiry_input,
            self.sensitivity_input,
            self.manufacturer_input,
            self.note_input,
            self.raw_code_input,
        ):
            field.setReadOnly(True)

    def _current_kind(self) -> ReagentKind:
        return ReagentKind(str(self.kind_combo.currentData()))

    def _sync_sensitivity_state(self) -> None:
        is_lal = self._current_kind() is ReagentKind.LAL_REAGENT
        self.sensitivity_input.setEnabled(is_lal)
        if not is_lal:
            self.sensitivity_input.clear()

    def _show_error(self, text: str) -> None:
        self.error_label.setText(text)
        self.error_label.setVisible(bool(text))

    def _parse_scan(self) -> None:
        raw = self.scan_input.text().strip()
        if not raw:
            return
        self._show_error("")
        try:
            code = self._services.reagents.parse_scan_for_consumable(self._session, raw)
        except AuthError as err:
            self._show_error(describe_auth_error(err))
            return
        except ServiceError as err:
            self._show_error(describe_service_error(err))
            return
        if code.kind is not None:
            idx = self.kind_combo.findData(code.kind.value)
            if idx >= 0:
                self.kind_combo.setCurrentIndex(idx)
        self.product_input.setText(code.product_code)
        self.batch_input.setText(code.batch_no)
        self.expiry_input.setText(code.expiry_date.isoformat() if code.expiry_date else "")
        self.raw_code_input.setText(raw)
        self._sync_sensitivity_state()

    def _save(self) -> None:
        self._show_error("")
        kind = self._current_kind()
        product_code = self.product_input.text().strip()
        batch_no = self.batch_input.text().strip()
        if not product_code or not batch_no:
            self._show_error(self.tr("请填写产品编码和批号"))
            return

        expiry_text = self.expiry_input.text().strip()
        expiry_date: date | None = None
        if expiry_text:
            try:
                expiry_date = date.fromisoformat(expiry_text)
            except ValueError:
                self._show_error(self.tr("有效期格式应为 YYYY-MM-DD"))
                return

        sensitivity: float | None = None
        if kind is ReagentKind.LAL_REAGENT:
            sens_text = self.sensitivity_input.text().strip()
            if sens_text:
                try:
                    sensitivity = float(sens_text)
                except ValueError:
                    self._show_error(self.tr("标示灵敏度必须是大于 0 的数字"))
                    return
                if not math.isfinite(sensitivity) or sensitivity <= 0:
                    self._show_error(self.tr("标示灵敏度必须是大于 0 的数字"))
                    return

        try:
            if self._mode == "create":
                self.saved_record = self._services.reagents.create_consumable(
                    self._session,
                    kind=kind,
                    product_code=product_code,
                    batch_no=batch_no,
                    expiry_date=expiry_date,
                    labeled_sensitivity=sensitivity,
                    raw_code=self.raw_code_input.text().strip(),
                    manufacturer=self.manufacturer_input.text().strip(),
                    note=self.note_input.text().strip(),
                )
            elif self._mode == "edit" and self._consumable is not None:
                self.saved_record = self._services.reagents.update_consumable(
                    self._session,
                    self._consumable.consumable_id,
                    kind=kind,
                    product_code=product_code,
                    batch_no=batch_no,
                    expiry_date=expiry_date,
                    labeled_sensitivity=sensitivity,
                    raw_code=self.raw_code_input.text().strip(),
                    manufacturer=self.manufacturer_input.text().strip(),
                    note=self.note_input.text().strip(),
                )
        except AuthError as err:
            self._show_error(describe_auth_error(err))
            return
        except ServiceError as err:
            self._show_error(describe_service_error(err))
            return
        except StorageBusyError:
            self._show_error(describe_storage_busy())
            return
        self.accept()
