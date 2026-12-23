"""模板编辑对话框：名称、类型，以及每支试管的样品名、稀释倍数、外加内毒素和用途。

对话框不调用服务：保存时调用外面传入的函数，函数抛 ``ServiceError`` 时在对话框里显示原因，
不关闭，让用户改完重试。
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.enums import VISIBLE_EXPERIMENT_TYPES, ExperimentType, TubeRole
from gelinspect.domain.plate import TUBE_COUNT
from gelinspect.domain.templates import ExperimentTemplate
from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.auth import AuthError
from gelinspect.services.errors import ServiceError
from gelinspect.services.template_service import TemplateDraft, TemplateItemInput
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
    experiment_type_label,
    tube_role_label,
)
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.edit_table import EditColumn, EditTable
from gelinspect.ui.widgets.label import Label

COL_NO, COL_SAMPLE, COL_DILUTION, COL_SPIKE, COL_MULTIPLE, COL_ROLE = range(6)
"""编辑表的列。"""

Submit = Callable[[TemplateDraft], ExperimentTemplate]
"""保存函数：成功返回模板，失败抛 ``ServiceError``、``AuthError`` 或 ``StorageBusyError``。"""


def _number(text: str) -> float | None:
    try:
        return float(text) if text.strip() else None
    except ValueError:
        return None


class TemplateEditorDialog(QDialog):
    """新建或编辑自定义模板的对话框。"""

    def __init__(
        self,
        submit: Submit,
        *,
        initial: TemplateDraft | None = None,
        editing: bool = False,
        per_run: bool = False,
        show_run: bool = False,
        run_enabled: bool = True,
        run_tooltip: str = "",
        parent: QWidget | None = None,
    ) -> None:
        """创建对话框。

        Args:
            submit: 保存函数。
            initial: 初始内容（复制或编辑时），默认是一支空试管。
            editing: 是编辑已有模板（影响标题）。
            per_run: 只用于当前实验，不保存为模板。
            show_run: 是否在“保存”后显示“运行”按钮（保存并以该模板运行实验）。
            run_enabled: “运行”按钮是否可用。
            run_tooltip: “运行”按钮提示文字。
            parent: 父窗口。
        """
        super().__init__(parent)
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumSize(720, 520)
        self._submit = submit
        self._editing = editing
        self._per_run = per_run
        self._initial = initial
        self.saved: ExperimentTemplate | None = None
        self.run_requested: bool = False
        draft = initial or TemplateDraft(
            "", ExperimentType.SENSITIVITY_CONFIRMATION, [TemplateItemInput("")]
        )
        self._tube_numbers = list(
            draft.tube_numbers if draft.tube_numbers is not None else range(1, len(draft.items) + 1)
        )
        if len(self._tube_numbers) != len(draft.items):
            self._tube_numbers = list(range(1, len(draft.items) + 1))
        self._sample_batches = [item.sample_batch_no for item in draft.items]

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(10)
        self.heading = Label("", "h2")
        layout.addWidget(self.heading)

        form = QHBoxLayout()
        form.setSpacing(12)
        name_col = QVBoxLayout()
        name_col.setSpacing(4)
        self.name_label = Label("", "lab")
        self.name = QLineEdit(draft.name)
        self.name.setMinimumHeight(44)
        self.name.setMaxLength(60)
        name_col.addWidget(self.name_label)
        name_col.addWidget(self.name)
        type_col = QVBoxLayout()
        type_col.setSpacing(4)
        self.type_label = Label("", "lab")
        self.type_box = QComboBox()
        self.type_box.setMinimumHeight(44)
        for kind in VISIBLE_EXPERIMENT_TYPES:
            self.type_box.addItem("", kind.value)
        type_index = self.type_box.findData(draft.experiment_type.value)
        if type_index < 0:
            type_index = max(self.type_box.findData(ExperimentType.LIMIT.value), 0)
        self.type_box.setCurrentIndex(type_index)
        type_col.addWidget(self.type_label)
        type_col.addWidget(self.type_box)
        form.addLayout(name_col, 2)
        form.addLayout(type_col, 1)

        incubation_col = QVBoxLayout()
        incubation_col.setSpacing(4)
        self.incubation_label = Label("", "lab")
        self.incubation_edit = QLineEdit(f"{draft.incubation_minutes:g}")
        self.incubation_edit.setMinimumHeight(44)
        incubation_col.addWidget(self.incubation_label)
        incubation_col.addWidget(self.incubation_edit)

        temp_col = QVBoxLayout()
        temp_col.setSpacing(4)
        self.temperature_label = Label("", "lab")
        self.temperature_edit = QLineEdit(f"{draft.temperature_target_c:g}")
        self.temperature_edit.setMinimumHeight(44)
        temp_col.addWidget(self.temperature_label)
        temp_col.addWidget(self.temperature_edit)

        form.addLayout(incubation_col, 1)
        form.addLayout(temp_col, 1)
        layout.addLayout(form)

        self.table = EditTable(self._columns())
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setMinimumHeight(220)
        layout.addWidget(self.table, 1)
        for tube_no, item in zip(self._tube_numbers, draft.items, strict=True):
            self._append(tube_no, item)
        tools = QHBoxLayout()
        tools.setSpacing(8)
        self.add_button = Button("", ButtonVariant.SECONDARY, icon="plus")
        self.remove_button = Button("", ButtonVariant.SECONDARY)
        self.count_label = Label("", "meta")
        tools.addWidget(self.add_button)
        tools.addWidget(self.remove_button)
        tools.addWidget(self.count_label)
        tools.addStretch(1)
        layout.addLayout(tools)

        self.error_label = Label("", "danger")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = Button("", ButtonVariant.SECONDARY)
        self.save_button = Button("", ButtonVariant.PRIMARY)
        self.run_button = Button("", ButtonVariant.PRIMARY)
        self.run_button.setVisible(show_run)
        self.run_button.setEnabled(run_enabled)
        self.run_button.setToolTip(run_tooltip)
        for button in (self.cancel_button, self.save_button, self.run_button):
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.cancel_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(lambda: self._save(run_after=False))
        self.run_button.clicked.connect(lambda: self._save(run_after=True))
        self.add_button.clicked.connect(self._add_row)
        self.remove_button.clicked.connect(self._remove_row)
        self.table.selectionModel().selectionChanged.connect(self._refresh_count)
        self.retranslate()

    # ------------------------------------------------------------------ 表格

    def _columns(self) -> list[EditColumn]:
        return [
            EditColumn(self.tr("管号"), "readonly", mono=True),
            EditColumn(self.tr("样品名称"), "text"),
            EditColumn(self.tr("稀释倍数"), "number", mono=True),
            EditColumn(self.tr("外加内毒素"), "number", mono=True),
            EditColumn(self.tr("λ 倍数"), "number", mono=True),
            EditColumn(
                self.tr("用途"),
                "choice",
                choices=[
                    (role.value, tube_role_label(role))
                    for role in TubeRole
                    if role is not TubeRole.UNCONFIRMED
                ],
            ),
        ]

    def _append(self, tube_no: int, item: TemplateItemInput) -> None:
        self.table.append_row(
            [
                str(tube_no),
                item.sample_name,
                "" if item.dilution_factor is None else f"{item.dilution_factor:g}",
                "" if item.spiked_endotoxin is None else f"{item.spiked_endotoxin:g}",
                "" if item.lambda_multiple is None else f"{item.lambda_multiple:g}",
                tube_role_label(item.role),
            ],
            [None, None, None, None, None, item.role.value],
        )

    def _add_row(self) -> None:
        if self.table.rowCount() >= TUBE_COUNT:
            return
        used = set(self._tube_numbers)
        next_after_last = max(used, default=0) + 1
        tube_no = (
            next_after_last
            if next_after_last <= TUBE_COUNT
            else next(number for number in range(1, TUBE_COUNT + 1) if number not in used)
        )
        self._tube_numbers.append(tube_no)
        self._sample_batches.append("")
        self._append(tube_no, TemplateItemInput(""))
        self.table.scrollToBottom()
        self._refresh_count()

    def _remove_row(self) -> None:
        self.table.commit_editor()
        rows = sorted(
            {index.row() for index in self.table.selectionModel().selectedRows()}, reverse=True
        )
        removable = max(0, self.table.rowCount() - 1)
        for row in rows[:removable]:
            self.table.removeRow(row)
            self._tube_numbers.pop(row)
            self._sample_batches.pop(row)
        self._refresh_count()

    def _refresh_count(self) -> None:
        count = self.table.rowCount()
        self.count_label.setText(self.tr("共 {count} 支试管").format(count=count))
        self.add_button.setEnabled(count < TUBE_COUNT)
        self.remove_button.setEnabled(
            count > 1 and bool(self.table.selectionModel().selectedRows())
        )

    def draft(self) -> TemplateDraft:
        """读取对话框里当前的内容。

        Returns:
            模板输入，保留每行对应的物理管号。
        """
        self.table.commit_editor()
        items = [
            TemplateItemInput(
                sample_name=self.table.cell_text(r, COL_SAMPLE),
                sample_batch_no=self._sample_batches[r],
                role=TubeRole(self.table.cell_choice(r, COL_ROLE) or TubeRole.TEST.value),
                dilution_factor=_number(self.table.cell_text(r, COL_DILUTION)),
                spiked_endotoxin=_number(self.table.cell_text(r, COL_SPIKE)),
                lambda_multiple=_number(self.table.cell_text(r, COL_MULTIPLE)),
            )
            for r in range(self.table.rowCount())
        ]
        incubation = _number(self.incubation_edit.text())
        if incubation is None:
            raise ValueError(self.tr("孵育时间必须是数字（0.1–1440 分钟）"))
        temperature = _number(self.temperature_edit.text())
        if temperature is None:
            raise ValueError(self.tr("目标温度必须是数字（20–45 ℃）"))
        return TemplateDraft(
            name=self.name.text(),
            experiment_type=ExperimentType(str(self.type_box.currentData())),
            items=items,
            tube_numbers=tuple(self._tube_numbers),
            reagent_presets=self._initial.reagent_presets if self._initial is not None else (),
            mvd=self._initial.mvd if self._initial is not None else None,
            endotoxin_limit=self._initial.endotoxin_limit if self._initial is not None else None,
            incubation_minutes=incubation,
            temperature_target_c=temperature,
        )

    # ------------------------------------------------------------------ 保存

    def _save(self, *, run_after: bool = False) -> None:
        self.run_requested = False
        try:
            self.saved = self._submit(self.draft())
        except ServiceError as error:
            self._show_error(describe_service_error(error))
            return
        except AuthError as error:
            self._show_error(describe_auth_error(error))
            return
        except StorageBusyError:
            self._show_error(describe_storage_busy())
            return
        except ValueError as error:
            self._show_error(str(error))
            return
        self.run_requested = run_after
        self.accept()

    def _show_error(self, text: str) -> None:
        self.error_label.setText(text)
        self.error_label.setVisible(True)

    # ------------------------------------------------------------------ 文字

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        title = (
            self.tr("编辑本次试管配置")
            if self._per_run
            else self.tr("编辑模板")
            if self._editing
            else self.tr("新建模板")
        )
        self.setWindowTitle(title)
        self.setAccessibleName(title)
        self.heading.setText(title)
        self.name_label.setText(self.tr("模板名称"))
        self.type_label.setText(self.tr("试验类型"))
        self.incubation_label.setText(self.tr("孵育时间（分钟）"))
        self.temperature_label.setText(self.tr("目标温度（℃）"))
        for index, kind in enumerate(VISIBLE_EXPERIMENT_TYPES):
            self.type_box.setItemText(index, experiment_type_label(kind))
        self.table.set_columns(self._columns())
        for r in range(self.table.rowCount()):
            value = self.table.cell_choice(r, COL_ROLE) or TubeRole.TEST.value
            self.table.set_cell_text(r, COL_ROLE, tube_role_label(TubeRole(value)))
            item = self.table.item(r, COL_ROLE)
            if item is not None:
                item.setData(Qt.ItemDataRole.UserRole, value)
        self.add_button.setText(self.tr("添加试管"))
        self.remove_button.setText(self.tr("删除选中试管"))
        self.cancel_button.setText(self.tr("取消"))
        self.save_button.setText(self.tr("保存"))
        self.run_button.setText(self.tr("运行"))
        self._refresh_count()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
