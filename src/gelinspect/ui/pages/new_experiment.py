"""新建实验向导：校验试剂 → 录入样品和管位 → 确认启动（模板在模板管理页选择）。

三步胶囊步骤条；第 2 步左边是样品表、右边是 12 排×8 支管位
（选择模式）。页面只负责显示和收集输入；数量是否对得上、选中的管号如何对应样品行在
``services.experiment_draft``，试剂校验、创建和启动在 ``services`` 里，服务层会把权限、
试剂和数量**再校验一遍**，所以界面被绕过也不会放行。

试剂过期或未备案时锁定流程（红色说明原因，不能进入下一步），每次扫码都写审计。
返回上一步不丢数据；离开未完成的向导要确认。
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from typing import Any

from PySide6.QtCore import QEvent, QPoint, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.enums import ExperimentType, ReagentKind
from gelinspect.domain.permissions import Permission
from gelinspect.domain.plate import HOLES_PER_ROW, ROW_COUNT, row_label, tube_to_position
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.domain.templates import (
    ExperimentTemplate,
    TemplateReagentPreset,
)
from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.interfaces.traceability import ReagentInput
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.engine_types import AlertCode, EngineAlert, StateChanged
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.experiment_draft import ExperimentDraft, SampleRow
from gelinspect.services.reagent_service import ReagentLockedError, ReagentScan
from gelinspect.services.template_service import (
    TemplateDraft,
    TemplateInfo,
    TemplateItemInput,
    build_template_config,
)
from gelinspect.ui.bridge import EngineBridge
from gelinspect.ui.labels import (
    builtin_name_text,
    describe_auth_error,
    describe_lock_reasons,
    describe_scan,
    describe_service_error,
    describe_storage_busy,
    experiment_type_label,
    reagent_kind_label,
    role_label,
)
from gelinspect.ui.pages.template_editor import TemplateEditorDialog
from gelinspect.ui.pages.wizard_widgets import Banner, ReagentCard, ReagentTile
from gelinspect.ui.punctuation import join_items
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.dialog import ConfirmDialog, NoticeDialog
from gelinspect.ui.widgets.edit_table import EditColumn, EditTable
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.plate_grid import PlateGrid, PlateMode
from gelinspect.ui.widgets.step_indicator import StepIndicator

_log = logging.getLogger(__name__)

STEP_REAGENTS, STEP_SAMPLES, STEP_CONFIRM = range(3)
"""三个步骤的序号：校验试剂 → 录入样品和管位 → 确认启动。"""

TABLE_MAX_HEIGHT = 420
"""样品表的最大高度（设计稿 ``.tw``），超出时表内滚动。"""

COL_INDEX, COL_NAME, COL_BATCH, COL_LAMBDA, COL_SPIKE, COL_TUBE = range(6)
"""样品表的列。"""


def _format_number(value: float | None) -> str:
    return "" if value is None else f"{value:g}"


def _parse_number(text: str) -> float | None:
    try:
        return float(text) if text.strip() else None
    except ValueError:
        return None


class NewExperimentPage(QWidget):
    """新试验向导页。

    Signals:
        started: 试验已启动（引擎进入孵育），参数为试验标识；主窗口据此跳到试验监控页。
    """

    started = Signal(str)
    backToTemplatesRequested = Signal()  # noqa: N815

    def __init__(
        self,
        services: AppServices,
        bridge: EngineBridge,
        parent: QWidget | None = None,
    ) -> None:
        """创建向导页。

        Args:
            services: 界面服务。
            bridge: 引擎事件桥，用来得知启动成功或失败。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session: Session | None = None
        self._draft = ExperimentDraft()
        self._templates: list[TemplateInfo] = []
        self._scans: dict[ReagentKind, ReagentScan] = {}
        self._lock_dialog: NoticeDialog | None = None
        self._step = STEP_REAGENTS
        self._created_id: str | None = None
        self._starting = False
        self._start_error: str | None = None
        self._confirm_error: Callable[[], str] | None = None
        self._confirm_error_title: Callable[[], str] | None = None
        self._lock_banner_key: tuple[object, ...] | None = None
        self._dismissed_lock_key: tuple[object, ...] | None = None
        self._syncing = False
        self._batch_scan_active = False
        self._batch_scan_row_id: str | None = None
        self._batch_single_row_id: str | None = None
        self._sample_sort_key = "sequence_no"
        self._sample_sort_reverse = False

        self.setProperty("role", "root")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(scroll.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll)
        page = QWidget()
        page.setProperty("role", "root")
        scroll.setWidget(page)
        column = QVBoxLayout(page)
        column.setContentsMargins(24, 20, 24, 28)
        column.setSpacing(14)

        top = QHBoxLayout()
        top.setSpacing(12)
        self.title = Label("", "h1")
        self.steps = StepIndicator(["", "", ""], 0)
        top.addWidget(self.title)
        top.addStretch(1)
        top.addWidget(self.steps)
        column.addLayout(top)

        self.stack = QStackedWidget()
        column.addWidget(self.stack)
        column.addStretch(1)
        self._build_reagent_step()
        self._build_sample_step()
        self._build_confirm_step()

        bridge.stateChanged.connect(self._on_state_changed)
        bridge.alertRaised.connect(self._on_alert)
        self.retranslate()
        self._show_step(STEP_REAGENTS)

    # ================================================================== 构建

    def _nav_row(self, *, back: bool, next_variant: ButtonVariant = ButtonVariant.PRIMARY) -> Any:
        """一行导航按钮：左边留给额外按钮，右边是上一步和下一步。"""
        row = QHBoxLayout()
        row.setSpacing(8)
        left = QHBoxLayout()
        left.setSpacing(8)
        row.addLayout(left)
        row.addStretch(1)
        back_button = Button("", ButtonVariant.SECONDARY)
        back_button.setVisible(back)
        next_button = Button("", next_variant)
        row.addWidget(back_button)
        row.addWidget(next_button)
        return row, left, back_button, next_button

    def _build_reagent_step(self) -> None:
        step = QWidget()
        layout = QVBoxLayout(step)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        self.lock_banner = Banner(closable=True)
        self.lock_banner.closed.connect(self._dismiss_lock_banner)
        layout.addWidget(self.lock_banner)
        self.reagent_intro = Label("", "meta")
        self.reagent_intro.setWordWrap(True)
        layout.addWidget(self.reagent_intro)
        grid = QGridLayout()
        grid.setSpacing(14)
        self.reagent_cards: dict[ReagentKind, ReagentCard] = {}
        for index, kind in enumerate(ReagentKind):
            card = ReagentCard(kind)
            card.scanRequested.connect(self._on_scan_requested)
            card.inputChanged.connect(self._on_reagent_input_changed)
            self.reagent_cards[kind] = card
            grid.addWidget(card, 0, index)
            grid.setColumnStretch(index, 1)
        layout.addLayout(grid)
        row, _left, self.reagent_back, self.reagent_next = self._nav_row(back=True)
        layout.addLayout(row)
        layout.addStretch(1)
        self.reagent_back.clicked.connect(self.backToTemplatesRequested)
        self.reagent_next.clicked.connect(lambda: self._go(STEP_SAMPLES))
        self.stack.addWidget(step)

    def _build_sample_step(self) -> None:
        step = QWidget()
        layout = QVBoxLayout(step)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        summary = Card()
        row = QHBoxLayout()
        row.setSpacing(14)
        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(0)
        self.summary_lab = Label("", "lab")
        self.summary_line = Label("", "body")
        self.summary_line.setWordWrap(True)
        self.change_template = Button("", ButtonVariant.SECONDARY)
        self.change_template.clicked.connect(self.backToTemplatesRequested)
        info.addWidget(self.summary_lab)
        info.addWidget(self.summary_line)
        info.addSpacing(6)
        info.addWidget(self.change_template, 0, Qt.AlignmentFlag.AlignLeft)
        info.addStretch(1)
        info_box = QWidget()
        info_box.setLayout(info)
        info_box.setMinimumWidth(200)
        row.addWidget(info_box, 3)
        self.tiles: dict[ReagentKind, ReagentTile] = {}
        for kind in ReagentKind:
            tile = ReagentTile(kind)
            self.tiles[kind] = tile
            row.addWidget(tile, 2)
        summary.body.addLayout(row)
        layout.addWidget(summary)

        work = QHBoxLayout()
        work.setSpacing(14)
        self.sample_card = Card(" ")
        self.sample_table = EditTable(self._sample_columns(), clickable_headers=True)
        self.sample_table.setMaximumHeight(TABLE_MAX_HEIGHT)
        self.sample_table.setMinimumHeight(200)
        self.sample_table.setSelectionMode(self.sample_table.SelectionMode.ExtendedSelection)
        self.sample_table.setSelectionBehavior(self.sample_table.SelectionBehavior.SelectRows)
        self._sample_edit_triggers = self.sample_table.editTriggers()
        self.sample_table.cellEdited.connect(self._on_cell_edited)
        self.sample_table.cellClicked.connect(self._on_sample_cell_clicked)
        self.sample_table.horizontalHeader().sectionClicked.connect(self._on_sample_header_clicked)
        self.sample_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.sample_table.customContextMenuRequested.connect(self._show_sample_context_menu)
        self.sample_card.body.addWidget(self.sample_table, 1)

        self.batch_fill = QLineEdit()
        self.batch_fill.setMaximumWidth(210)
        self.batch_fill.setMinimumWidth(80)
        self.batch_fill.setMinimumHeight(32)
        self.batch_fill.setAccessibleName(self.tr("样品批号扫码输入"))
        self.batch_fill.setPlaceholderText(self.tr("扫码批号"))
        self.batch_fill.returnPressed.connect(self._accept_sample_scan)
        self.batch_fill.hide()
        self.batch_scan_status = Label("", "meta")
        self.batch_scan_status.setWordWrap(True)
        self.batch_scan_status.setMinimumWidth(0)
        self.batch_scan_status.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.batch_scan_status.hide()
        self._scan_highlighting = False
        scan_controls = QHBoxLayout()
        scan_controls.setSpacing(8)
        self.batch_scan_button = Button("", ButtonVariant.SECONDARY)
        self.batch_scan_button.clicked.connect(self._toggle_sample_scan)
        scan_controls.addWidget(self.batch_scan_button)
        scan_controls.addWidget(self.batch_fill)
        scan_controls.addWidget(self.batch_scan_status, 1)
        scan_controls.addStretch(1)
        self.sample_card.body.addLayout(scan_controls)
        self.sample_problem = Label("", "warn")
        self.sample_problem.setWordWrap(True)
        self.sample_problem.setVisible(False)
        self.sample_card.body.addWidget(self.sample_problem)
        limits = QHBoxLayout()
        limits.setSpacing(12)
        self.mvd_label = Label("", "lab")
        self.mvd_edit = QLineEdit()
        self.mvd_edit.setMinimumHeight(44)
        self.limit_label = Label("", "lab")
        self.limit_edit = QLineEdit()
        self.limit_edit.setMinimumHeight(44)
        self.incubation_label = Label("", "lab")
        self.incubation_edit = QLineEdit()
        self.incubation_edit.setMinimumHeight(44)
        self.temperature_label = Label("", "lab")
        self.temperature_edit = QLineEdit()
        self.temperature_edit.setMinimumHeight(44)
        for label, edit in (
            (self.incubation_label, self.incubation_edit),
            (self.temperature_label, self.temperature_edit),
            (self.mvd_label, self.mvd_edit),
            (self.limit_label, self.limit_edit),
        ):
            box = QVBoxLayout()
            box.setSpacing(4)
            box.addWidget(label)
            box.addWidget(edit)
            limits.addLayout(box, 1)
        self.sample_card.body.addLayout(limits)
        self.limit_hint = Label("", "meta")
        self.limit_hint.setWordWrap(True)
        self.sample_card.body.addWidget(self.limit_hint)
        self.limit_problem = Label("", "warn")
        self.limit_problem.setWordWrap(True)
        self.limit_problem.setVisible(False)
        self.sample_card.body.addWidget(self.limit_problem)
        self.mvd_edit.textChanged.connect(self._on_limits_edited)
        self.limit_edit.textChanged.connect(self._on_limits_edited)
        self.incubation_edit.textChanged.connect(self._on_limits_edited)
        self.temperature_edit.textChanged.connect(self._on_limits_edited)
        work.addWidget(self.sample_card, 1)

        self.plate_card = Card(" ")
        assert self.plate_card.header is not None
        self.count_label = Label("", "meta")
        self.match_label = Label("", "ok")
        self.plate_card.header.addWidget(self.count_label)
        self.plate_card.header.addWidget(self.match_label)
        self.plate = PlateGrid(PlateMode.SELECT)
        self.plate.set_countdowns_visible(False)
        self.plate.set_row_labels_visible(False)
        self.plate.selectionChanged.connect(self._on_selection_changed)
        self.plate_card.body.addWidget(self.plate)
        row, left, self.sample_back, self.sample_next = self._nav_row(back=True)
        self.auto_button = Button("", ButtonVariant.SECONDARY)
        self.clear_button = Button("", ButtonVariant.SECONDARY)
        self.save_template_button = Button("", ButtonVariant.SECONDARY)
        left.addWidget(self.auto_button)
        left.addWidget(self.clear_button)
        left.addWidget(self.save_template_button)
        self.plate_card.body.addLayout(row)
        work.addWidget(self.plate_card, 1)
        layout.addLayout(work)
        layout.addStretch(1)
        self.auto_button.clicked.connect(self._auto_select)
        self.clear_button.clicked.connect(self._clear_tube_positions)
        self.save_template_button.clicked.connect(self._save_as_template)
        self.sample_back.clicked.connect(lambda: self._go(STEP_REAGENTS))
        self.sample_next.clicked.connect(lambda: self._go(STEP_CONFIRM))
        self.stack.addWidget(step)

    def _build_confirm_step(self) -> None:
        step = QWidget()
        layout = QVBoxLayout(step)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        self.start_banner = Banner(closable=True)
        self.start_banner.closed.connect(self._dismiss_start_banner)
        layout.addWidget(self.start_banner)
        work = QHBoxLayout()
        work.setSpacing(14)
        self.info_card = Card(" ")
        self.info_grid = QGridLayout()
        self.info_grid.setHorizontalSpacing(16)
        self.info_grid.setVerticalSpacing(8)
        self.info_grid.setColumnStretch(1, 1)
        self.info_card.body.addLayout(self.info_grid)
        self.info_card.body.addStretch(1)
        self.start_note = Label("", "meta")
        self.start_note.setWordWrap(True)
        self.info_card.body.addWidget(self.start_note)
        work.addWidget(self.info_card, 1)
        self.summary_card = Card(" ")
        self.summary_table = DataTable(self._summary_columns())
        self.summary_table.setMaximumHeight(TABLE_MAX_HEIGHT)
        self.summary_table.setMinimumHeight(340)
        self.summary_card.body.addWidget(self.summary_table, 1)
        work.addWidget(self.summary_card, 1)
        layout.addLayout(work)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.confirm_back = Button("", ButtonVariant.SECONDARY)
        self.confirm_save_template = Button("", ButtonVariant.SECONDARY)
        self.confirm_copy_template = Button("", ButtonVariant.SECONDARY)
        self.confirm_start = Button("", ButtonVariant.PRIMARY)
        row.addWidget(
            self.confirm_back,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
        )
        row.addStretch(1)
        actions = QHBoxLayout()
        actions.setSpacing(12)
        for button in (
            self.confirm_save_template,
            self.confirm_copy_template,
            self.confirm_start,
        ):
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.setMinimumWidth(140)
            actions.addWidget(button)
        row.addLayout(actions, 0)
        layout.addLayout(row)
        layout.addStretch(1)
        self.confirm_back.clicked.connect(self._back_from_confirm)
        self.confirm_save_template.clicked.connect(self._save_template_only)
        self.confirm_copy_template.clicked.connect(self._copy_template_only)
        self.confirm_start.clicked.connect(self._start_with_optional_save)
        self.stack.addWidget(step)

    # ================================================================== 文字

    def _sample_columns(self) -> list[EditColumn]:
        sequence_title = self.tr("序号")
        tube_title = self.tr("管号")
        if self._sample_sort_key == "sequence_no":
            sequence_title += " ↓" if self._sample_sort_reverse else " ↑"
            tube_title += " ↕"
        else:
            sequence_title += " ↕"
            tube_title += " ↓" if self._sample_sort_reverse else " ↑"
        return [
            EditColumn(sequence_title, "readonly", mono=True),
            EditColumn(self.tr("样品名称"), "text"),
            EditColumn(self.tr("样品批号"), "text", mono=True, placeholder=self.tr("点击录入")),
            EditColumn(self.tr("λ倍数"), "number", mono=True),
            EditColumn(self.tr("外加内毒素"), "readonly", mono=True),
            EditColumn(tube_title, "readonly", mono=True),
        ]

    def _summary_columns(self) -> list[Column]:
        return [
            Column("i", self.tr("序号"), mono=True),
            Column("name", self.tr("样品名称")),
            Column("batch", self.tr("样品批号"), mono=True),
            Column("spike", self.tr("外加内毒素"), mono=True),
            Column("tube", self.tr("管号"), mono=True),
            Column("row", self.tr("排"), mono=True),
        ]

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.title.setText(self.tr("新建实验"))
        self.steps.set_steps(
            [
                self.tr("校验试剂"),
                self.tr("录入样品和管位"),
                self.tr("确认启动"),
            ]
        )
        self.reagent_intro.setText(
            self.tr(
                "用扫码枪扫试剂上的码（扫完自动回车），或手输后按回车。三种试剂都合格才能继续。"
            )
        )
        self.reagent_back.setText(self.tr("返回模板管理"))
        self.reagent_next.setText(self.tr("下一步：录入样品和管位"))
        self.summary_lab.setText(self.tr("模板"))
        self.change_template.setText(self.tr("返回模板管理"))
        self.sample_card.set_title(self.tr("样品"))
        self.incubation_label.setText(self.tr("孵育时间（分钟）"))
        self.temperature_label.setText(self.tr("目标温度（℃）"))
        self.mvd_label.setText(self.tr("MVD（可选）"))
        self.limit_label.setText(self.tr("内毒素限值 EU/mL（可选）"))
        self.mvd_edit.setPlaceholderText(self.tr("留空则报告里不填"))
        self.limit_edit.setPlaceholderText(self.tr("留空则报告里不填"))
        self.limit_hint.setText(self.tr("录入后写入实验记录并显示在报告里；实验签署后不能再修改。"))
        self.sample_table.set_columns(self._sample_columns())
        self.batch_fill.setAccessibleName(self.tr("样品批号扫码输入"))
        self.batch_fill.setPlaceholderText(self.tr("扫码批号"))
        self.batch_scan_button.setText(
            self.tr("结束扫码") if self._batch_scan_active else self.tr("扫码录入")
        )
        self._update_sample_scan_status()
        self.plate_card.set_title(self.tr("管位"))
        self.plate.setAccessibleName(
            self.tr("{rows} 排 × {holes} 支管位").format(rows=ROW_COUNT, holes=HOLES_PER_ROW)
        )
        self.auto_button.setText(self.tr("自动选择"))
        self.clear_button.setText(self.tr("清空管位"))
        self.save_template_button.setText(self.tr("另存为模板"))
        self.save_template_button.setVisible(
            self._session is not None and self._session.can(Permission.TEMPLATE_MANAGE)
        )
        self.sample_back.setText(self.tr("上一步"))
        self.sample_next.setText(self.tr("下一步：确认启动"))
        self.info_card.set_title(self.tr("实验信息"))
        self.start_note.setText(
            self.tr("确认后设备会连接并送入滑台，随后开始孵育。启动前会检查温度、舱门和视频。")
        )
        self.summary_card.set_title(self.tr("样品与管位"))
        self.summary_table.set_columns(self._summary_columns())
        self.summary_table.set_empty_text(self.tr("没有样品"))
        self.confirm_back.setText(self.tr("上一步"))
        self.confirm_save_template.setText(self.tr("保存模板"))
        self.confirm_copy_template.setText(self.tr("复制模板"))
        self._render()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    # ================================================================== 对外接口

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。

        Args:
            session: 会话，退出登录时为 None。
        """
        self._session = session
        self.refresh()

    def refresh(self) -> None:
        """进入页面时重新读取模板（没有未完成的录入时），并按权限刷新按钮。"""
        if self._session is None:
            return
        self._load_templates()
        for kind, card in self.reagent_cards.items():
            consumables = self._services.reagents.quick_fill_consumables(self._session, kind)
            card.set_consumables(consumables)
        self._render()

    def use_template(self, template: ExperimentTemplate) -> None:
        """选择模板管理页面传入的可用模板并进入试剂校验步骤。"""
        if self.is_dirty() and not self.confirm_leave():
            return
        if all(info.template.template_id != template.template_id for info in self._templates):
            self._load_templates()
        if all(info.template.template_id != template.template_id for info in self._templates):
            return
        self._draft.choose_template(template)
        self._apply_template_reagent_presets(template)
        self._sync_samples()
        self._show_step(STEP_REAGENTS)

    def start_blank(self) -> bool:
        """以空白配置进入新建实验向导；用户取消或关闭配置弹窗时返回 False。"""
        if self.is_dirty() and not self.confirm_leave():
            return False
        if not self.reset():
            return False
        self._configure_blank()
        if self._draft.template is not None:
            self._show_step(STEP_REAGENTS)
            return True
        return False

    def current_step(self) -> int:
        """当前步骤序号（0–2）。

        Returns:
            步骤序号。
        """
        return self._step

    def draft(self) -> ExperimentDraft:
        """当前草稿（测试和主窗口用）。

        Returns:
            草稿。
        """
        return self._draft

    def is_dirty(self) -> bool:
        """是否有未完成的内容，离开前需要确认。

        Returns:
            已离开第一步、录入过内容，或已创建试验但还没启动时为 True。
        """
        if self._starting:
            return False  # 启动已提交给引擎，离开不丢东西
        return (
            self._created_id is not None or self._step > STEP_REAGENTS or self._draft.is_modified()
        )

    def confirm_leave(self) -> bool:
        """离开页面前的确认；确认后丢弃向导里的内容。

        Returns:
            可以离开时为 True。
        """
        if not self.is_dirty():
            if not self._starting and self._draft.template is not None:
                return self.reset()
            return True
        confirmed = ConfirmDialog.ask(
            self,
            self.tr("离开新建实验向导？"),
            self.tr("向导里已录入的内容还没有提交，离开后会丢失。确定要离开吗？"),
            confirm_text=self.tr("离开"),
            cancel_text=self.tr("留在向导"),
            danger=True,
        )
        if confirmed:
            return self.reset()
        return False

    def _set_confirm_error(
        self,
        body: Callable[[], str],
        *,
        title: Callable[[], str] | None = None,
    ) -> None:
        self._confirm_error = body
        self._confirm_error_title = title

    def _clear_confirm_error(self) -> None:
        self._confirm_error = None
        self._confirm_error_title = None

    def reset(self) -> bool:
        """丢弃向导里的全部内容回到第一步；已创建但没启动的试验一并放弃。"""
        if not self._discard_created():
            self._set_confirm_error(lambda: self.tr("现有试验未能放弃，当前向导内容已保留。"))
            self._render()
            return False
        self._draft = ExperimentDraft()
        self._stop_sample_scan()
        self._scans.clear()
        self._start_error = None
        self._clear_confirm_error()
        self._lock_banner_key = None
        self._dismissed_lock_key = None
        self._starting = False
        for card in self.reagent_cards.values():
            card.clear()
        self._load_templates()
        self._sync_samples()
        self._show_step(STEP_REAGENTS)
        return True

    # ================================================================== 步骤 1

    def _load_templates(self, *, silent: bool = False) -> None:
        session = self._session
        try:
            self._templates = self._services.templates.list_templates(session)
        except (AuthError, StorageBusyError):
            self._templates = []
        current = self._draft.template.template_id if self._draft.template else None
        if (
            not silent
            and current is not None
            and all(t.template.template_id != current for t in self._templates)
        ):
            can_retain = (
                session is not None
                and session.can(Permission.TEMPLATE_MANAGE)
                and session.can(Permission.EXPERIMENT_CREATE)
            )
            retained = can_retain and ConfirmDialog.ask(
                self,
                self.tr("模板来源已变化"),
                self.tr("所选模板已删除或隐藏。本次草稿仍保留原配置快照；是否继续使用本次配置？"),
                confirm_text=self.tr("保留本次配置"),
            )
            if not retained:
                self._draft = ExperimentDraft()

    def _configure_blank(self) -> None:
        self._open_tube_editor(None)

    def _open_tube_editor(self, source: ExperimentTemplate | None) -> None:
        if self._draft.has_sample_input() and not ConfirmDialog.ask(
            self,
            self.tr("修改本次配置？"),
            self.tr("修改试管配置会清空已录入的样品和管位，试剂校验结果会保留。"),
            confirm_text=self.tr("继续"),
            cancel_text=self.tr("取消"),
        ):
            return
        initial = (
            self._current_configuration_draft(source)
            if source is not None
            else TemplateDraft(
                self.tr("本次实验配置"),
                ExperimentType.LIMIT,
                [TemplateItemInput(self.tr("样品"))],
            )
        )
        session = self._session
        save_template = (
            source is None and session is not None and session.can(Permission.TEMPLATE_MANAGE)
        )
        dialog = TemplateEditorDialog(
            (
                lambda draft: (
                    self._services.templates.create_template(session, draft)
                    if save_template
                    else self._build_run_template(draft)
                )
            ),
            initial=initial,
            per_run=not save_template,
            parent=self,
        )
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and dialog.saved is not None:
                configured = dialog.saved
                if not save_template:
                    configured = ExperimentTemplate(
                        f"draft.{uuid.uuid4().hex}",
                        configured.name,
                        configured.experiment_type,
                        configured.items,
                    )
                self._draft.configure(
                    configured,
                    source_template_id=(
                        self._draft.source_template_id
                        if source is not None and source.template_id.startswith("draft.")
                        else source.template_id
                        if source is not None
                        else None
                    ),
                )
                self._set_scan_cursor_to_first()
                self._sync_samples()
                if save_template:
                    self._load_templates()
                self._render()
        finally:
            dialog.deleteLater()

    @staticmethod
    def _build_run_template(draft: TemplateDraft) -> ExperimentTemplate:
        return build_template_config("draft.pending", draft)

    def _current_configuration_draft(self, template: ExperimentTemplate) -> TemplateDraft:
        """从当前样品行生成编辑器初值，保留排序、增删后的管位配置。"""
        self.sample_table.commit_editor()
        rows = sorted(self._draft.rows, key=lambda row: row.sequence_no)
        used_tubes = {row.tube_no for row in rows if row.tube_no is not None}
        tube_numbers: list[int] = []
        next_tube = 1
        for row in rows:
            if row.tube_no is not None:
                tube_numbers.append(row.tube_no)
                continue
            while next_tube in used_tubes:
                next_tube += 1
            tube_numbers.append(next_tube)
            used_tubes.add(next_tube)
            next_tube += 1
        return TemplateDraft(
            template.name,
            template.experiment_type,
            tuple(
                TemplateItemInput(
                    sample_name=row.name,
                    role=row.role,
                    dilution_factor=row.dilution_factor,
                    spiked_endotoxin=row.spiked_endotoxin,
                    lambda_multiple=row.lambda_multiple,
                    sample_batch_no=row.batch_no.strip(),
                )
                for row in rows
            ),
            tube_numbers=tuple(tube_numbers),
            reagent_presets=self._current_reagent_presets(),
            mvd=self._draft.mvd,
            endotoxin_limit=self._draft.endotoxin_limit,
            incubation_minutes=(
                self._draft.incubation_minutes
                if self._draft.incubation_minutes is not None
                else template.incubation_minutes
            ),
            temperature_target_c=(
                self._draft.temperature_target_c
                if self._draft.temperature_target_c is not None
                else template.temperature_target_c
            ),
        )

    def _save_as_template(self) -> None:
        if self._session is None or not self._session.can(Permission.TEMPLATE_MANAGE):
            return
        current = self._draft.template
        if current is None or not self._draft.rows:
            return
        original = self._current_configuration_draft(current)
        initial = TemplateDraft(
            "",
            original.experiment_type,
            original.items,
            tube_numbers=original.tube_numbers,
            reagent_presets=original.reagent_presets,
            mvd=original.mvd,
            endotoxin_limit=original.endotoxin_limit,
            incubation_minutes=original.incubation_minutes,
            temperature_target_c=original.temperature_target_c,
        )
        dialog = TemplateEditorDialog(
            lambda draft: self._services.templates.create_template(self._session, draft),
            initial=initial,
            parent=self,
        )
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                from gelinspect.ui.widgets.toast import Toast, ToastKind

                Toast.show_message(
                    self.window(), self.tr("模板已另存；当前实验草稿保留"), ToastKind.SUCCESS
                )
        finally:
            dialog.deleteLater()

    def _current_reagent_presets(self) -> tuple[TemplateReagentPreset, ...]:
        """收集当前三个试剂卡片上的输入，用于保存到模板。"""
        presets: list[TemplateReagentPreset] = []
        for kind in ReagentKind:
            card = self.reagent_cards[kind]
            payload = card.input_payload()
            scan = card.scan()
            if payload.mode == "scan":
                raw = payload.raw_code.strip()
                if not raw:
                    continue
                presets.append(
                    TemplateReagentPreset(
                        kind=kind,
                        mode="scan",
                        raw_code=raw,
                        product_code=(scan.product_code or "") if scan else "",
                        batch_no=(scan.batch_no or "") if scan else "",
                        expiry_date=scan.expiry_date if scan else None,
                        labeled_sensitivity=scan.labeled_sensitivity if scan else None,
                    )
                )
            else:
                if not payload.product_code.strip() and not payload.batch_no.strip():
                    continue
                presets.append(
                    TemplateReagentPreset(
                        kind=kind,
                        mode="manual",
                        raw_code="",
                        product_code=payload.product_code.strip(),
                        batch_no=payload.batch_no.strip(),
                        expiry_date=payload.expiry_date,
                        labeled_sensitivity=payload.labeled_sensitivity,
                    )
                )
        return tuple(presets)

    def _apply_template_reagent_presets(self, template: ExperimentTemplate) -> None:
        """恢复模板里保存的试剂预设，并立即按当前日期重新校验。"""
        for card in self.reagent_cards.values():
            card.clear()
        if not template.reagent_presets:
            return
        for preset in template.reagent_presets:
            card = self.reagent_cards[preset.kind]
            if preset.mode == "manual" or not preset.raw_code:
                card.set_mode("manual")
                card._updating = True
                card.product_input.setText(preset.product_code)
                card.batch_input.setText(preset.batch_no)
                card.expiry_input.setText(
                    preset.expiry_date.isoformat() if preset.expiry_date else ""
                )
                card.sensitivity_input.setText(
                    "" if preset.labeled_sensitivity is None else f"{preset.labeled_sensitivity:g}"
                )
                card._updating = False
                if self._session is not None and self._session.can(Permission.REAGENT_MANAGE):
                    self._on_scan_requested(preset.kind.value, "manual")
            else:
                card.set_mode("scan")
                card.input.setText(preset.raw_code)
                if self._session is not None and self._session.can(Permission.REAGENT_MANAGE):
                    self._on_scan_requested(preset.kind.value, preset.raw_code)

    def _template_draft_for_start(self) -> TemplateDraft:
        """从当前向导第 2-4 步完整配置构造模板草稿。"""
        template = self._draft.template
        if template is None:
            raise ValueError(self.tr("请选择有效模板后再保存。"))
        self.sample_table.commit_editor()
        rows = sorted(
            (row for row in self._draft.rows if row.tube_no is not None),
            key=lambda row: row.tube_no or 0,
        )
        if not rows:
            raise ValueError(self.tr("请先为试管分配管位再保存模板。"))
        return TemplateDraft(
            template.name,
            template.experiment_type,
            tuple(
                TemplateItemInput(
                    sample_name=row.name.strip(),
                    role=row.role,
                    dilution_factor=row.dilution_factor,
                    spiked_endotoxin=row.spiked_endotoxin,
                    lambda_multiple=row.lambda_multiple,
                    sample_batch_no=row.batch_no.strip(),
                )
                for row in rows
            ),
            tube_numbers=tuple(row.tube_no for row in rows if row.tube_no is not None),
            reagent_presets=self._current_reagent_presets(),
            mvd=self._draft.mvd,
            endotoxin_limit=self._draft.endotoxin_limit,
            incubation_minutes=(
                self._draft.incubation_minutes
                if self._draft.incubation_minutes is not None
                else template.incubation_minutes
            ),
            temperature_target_c=(
                self._draft.temperature_target_c
                if self._draft.temperature_target_c is not None
                else template.temperature_target_c
            ),
        )

    def _template_config_changed(self) -> bool:
        """当前向导配置是否偏离来源模板。"""
        template = self._draft.template
        if template is None:
            return False
        active_rows = {row.tube_no: row for row in self._draft.rows if row.tube_no is not None}
        if not active_rows:
            return False
        source_id = self._draft.source_template_id
        if source_id is None:
            return template.template_id.startswith("draft.")
        source = next(
            (info.template for info in self._templates if info.template.template_id == source_id),
            None,
        )
        if source is None:
            return False
        source_items = {item.tube_no: item for item in source.items}
        if active_rows.keys() != source_items.keys():
            return True
        if (
            self._current_reagent_presets() != source.reagent_presets
            or self._draft.mvd != source.mvd
            or self._draft.endotoxin_limit != source.endotoxin_limit
            or self._draft.incubation_minutes != source.incubation_minutes
            or self._draft.temperature_target_c != source.temperature_target_c
        ):
            return True
        return source.experiment_type is not template.experiment_type or any(
            row.name.strip() != source_items[tube_no].sample_name
            or row.batch_no.strip() != source_items[tube_no].sample_batch_no
            or row.role is not source_items[tube_no].role
            or row.dilution_factor != source_items[tube_no].dilution_factor
            or row.lambda_multiple != source_items[tube_no].lambda_multiple
            or (None if row.lambda_multiple is not None else row.spiked_endotoxin)
            != (
                None
                if source_items[tube_no].lambda_multiple is not None
                else source_items[tube_no].spiked_endotoxin
            )
            for tube_no, row in active_rows.items()
        )

    def _prompt_template_name(self, title: str, default_name: str) -> str | None:
        dialog = QInputDialog(self)
        dialog.setWindowTitle(title)
        dialog.setLabelText(self.tr("输入新模板名称"))
        dialog.setOkButtonText(self.tr("保存"))
        dialog.setCancelButtonText(self.tr("取消"))
        dialog.setTextValue(default_name)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            return dialog.textValue().strip() if accepted else None
        finally:
            dialog.deleteLater()

    def _is_editable_custom_template(self) -> ExperimentTemplate | None:
        source_id = self._draft.source_template_id
        if source_id is None:
            return None
        info = next((t for t in self._templates if t.template.template_id == source_id), None)
        if info is None or info.builtin:
            return None
        return info.template

    def _save_template_only(self) -> None:
        """保存当前模板信息，但不运行实验。"""
        if self._starting or self._step != STEP_CONFIRM:
            return
        session = self._session
        source_template = self._draft.template
        if (
            session is None
            or source_template is None
            or not session.can(Permission.TEMPLATE_MANAGE)
        ):
            return
        try:
            template_draft = self._template_draft_for_start()
        except ValueError as exc:
            self._set_confirm_error(
                partial(str, exc),
                title=lambda: self.tr("保存模板失败"),
            )
            self._render()
            return
        self._clear_confirm_error()
        custom = self._is_editable_custom_template()
        try:
            if custom is not None:
                named_draft = replace(template_draft, name=custom.name)
                saved_template = self._services.templates.update_template(
                    session, custom.template_id, named_draft
                )
            else:
                name = self._prompt_template_name(
                    self.tr("保存模板"),
                    self.tr("{name} 副本").format(name=source_template.name),
                )
                if name is None:
                    return
                saved_template = self._services.templates.create_template(
                    session, replace(template_draft, name=name)
                )
        except ServiceError as exc:
            self._set_confirm_error(
                partial(describe_service_error, exc),
                title=lambda: self.tr("保存模板失败"),
            )
            self._render()
            return
        except AuthError as exc:
            self._set_confirm_error(
                partial(describe_auth_error, exc),
                title=lambda: self.tr("保存模板失败"),
            )
            self._render()
            return
        except StorageBusyError:
            self._set_confirm_error(
                describe_storage_busy,
                title=lambda: self.tr("保存模板失败"),
            )
            self._render()
            return

        from gelinspect.ui.widgets.toast import Toast, ToastKind

        self._draft.configure(saved_template, source_template_id=saved_template.template_id)
        self._load_templates(silent=True)
        self._render()
        Toast.show_message(self.window(), self.tr("模板已保存"), ToastKind.SUCCESS)

    def _copy_template_only(self) -> None:
        """复制当前模板信息并另存为新模板，但不运行实验。"""
        if self._starting or self._step != STEP_CONFIRM:
            return
        session = self._session
        source_template = self._draft.template
        if (
            session is None
            or source_template is None
            or not session.can(Permission.TEMPLATE_MANAGE)
        ):
            return
        try:
            template_draft = self._template_draft_for_start()
        except ValueError as exc:
            self._set_confirm_error(
                partial(str, exc),
                title=lambda: self.tr("复制模板失败"),
            )
            self._render()
            return
        self._clear_confirm_error()
        name = self._prompt_template_name(
            self.tr("复制模板"),
            self.tr("{name} 副本").format(name=source_template.name),
        )
        if name is None:
            return
        try:
            saved_template = self._services.templates.create_template(
                session, replace(template_draft, name=name)
            )
        except ServiceError as exc:
            self._set_confirm_error(
                partial(describe_service_error, exc),
                title=lambda: self.tr("复制模板失败"),
            )
            self._render()
            return
        except AuthError as exc:
            self._set_confirm_error(
                partial(describe_auth_error, exc),
                title=lambda: self.tr("复制模板失败"),
            )
            self._render()
            return
        except StorageBusyError:
            self._set_confirm_error(
                describe_storage_busy,
                title=lambda: self.tr("复制模板失败"),
            )
            self._render()
            return

        from gelinspect.ui.widgets.toast import Toast, ToastKind

        self._load_templates(silent=True)
        self._render()
        Toast.show_message(
            self.window(),
            self.tr("已复制为新模板：{name}").format(name=saved_template.name),
            ToastKind.SUCCESS,
        )

    def _start_with_optional_save(self) -> None:
        """启动实验；若当前正在编辑自定义模板且有修改并有权限，则先自动保存模板再启动。"""
        if not self._confirm_ready():
            return
        session = self._session
        custom = self._is_editable_custom_template()
        if (
            custom is not None
            and session is not None
            and session.can(Permission.TEMPLATE_MANAGE)
            and self._template_config_changed()
        ):
            try:
                template_draft = replace(self._template_draft_for_start(), name=custom.name)
                saved = self._services.templates.update_template(
                    session, custom.template_id, template_draft
                )
            except ServiceError as exc:
                self._set_confirm_error(partial(describe_service_error, exc))
                self._render()
                return
            except AuthError as exc:
                self._set_confirm_error(partial(describe_auth_error, exc))
                self._render()
                return
            except StorageBusyError:
                self._set_confirm_error(describe_storage_busy)
                self._render()
                return
            except ValueError as exc:
                self._set_confirm_error(partial(str, exc))
                self._render()
                return
            self._draft.configure(saved, source_template_id=saved.template_id)
            self._load_templates(silent=True)
            self._confirm(saved_template=saved)
            return
        self._confirm()

    # ================================================================== 步骤 2

    @Slot(str, str)
    def _on_scan_requested(self, kind_value: str, raw: str) -> None:
        kind = ReagentKind(kind_value)
        card = self.reagent_cards[kind]
        try:
            payload = card.input_payload()
            if card.input_payload().mode == "scan":
                payload = ReagentInput(mode="scan", raw_code=raw)
            scan = self._services.reagents.check_input(self._session, payload, expected_kind=kind)
        except AuthError as exc:
            self._show_banner_error(describe_auth_error(exc))
            return
        except StorageBusyError:
            self._show_banner_error(describe_storage_busy())
            return
        card.set_scan(scan)
        if scan.kind is kind and scan.batch_no is not None:
            self._scans[kind] = scan
        else:
            self._scans.pop(kind, None)  # 种类放错、读不出码：不算这一种的批次
        if scan.valid:
            self._draft.reagent_inputs[kind] = payload
            if payload.mode == "scan":
                self._draft.reagent_codes[kind] = payload.raw_code
            else:
                self._draft.reagent_codes.pop(kind, None)
        else:
            self._draft.reagent_codes.pop(kind, None)
            self._draft.reagent_inputs.pop(kind, None)
        self._dismissed_lock_key = None
        self._sync_lambda()
        self._render()
        if scan.valid:
            self._focus_next_empty(kind)
        else:
            card.focus_input()
        if scan.locks:
            self._popup_lock({kind: scan})

    @Slot(str)
    def _on_reagent_input_changed(self, kind_value: str) -> None:
        kind = ReagentKind(kind_value)
        self._scans.pop(kind, None)
        self._draft.reagent_codes.pop(kind, None)
        self._draft.reagent_inputs.pop(kind, None)
        self._dismissed_lock_key = None
        self._sync_lambda()
        self._render()

    def _popup_lock(self, locked: Mapping[ReagentKind, ReagentScan]) -> None:
        """试剂锁定流程时弹窗提示（不阻塞），页面上的红色横幅同时保留。"""
        lines = []
        for kind, scan in locked.items():
            batch = f" {scan.batch_no}" if scan.batch_no else ""
            lines.append(f"{reagent_kind_label(kind)}{batch}：{describe_scan(scan, kind)}")
        message = (
            "\n".join(lines)
            + "\n\n"
            + self.tr(
                "实验流程已锁定，不能进入下一步。请更换合格的试剂批次后重新扫码。本次校验已记入审计。"
            )
        )
        if self._lock_dialog is not None:
            self._lock_dialog.close()
        dialog = NoticeDialog(self.tr("试剂未通过校验"), message, parent=self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.destroyed.connect(self._forget_lock_dialog)
        self._lock_dialog = dialog
        dialog.open()

    def _forget_lock_dialog(self) -> None:
        self._lock_dialog = None

    @property
    def lock_dialog(self) -> NoticeDialog | None:
        """当前打开的试剂锁定提示，没有时为 None。"""
        return self._lock_dialog

    def _sync_lambda(self) -> None:
        """把鲎试剂的 λ 交给草稿，并刷新样品表里按 λ 算出的外加内毒素。"""
        lal = self._scans.get(ReagentKind.LAL_REAGENT)
        value = lal.labeled_sensitivity if lal is not None and lal.valid else None
        self._draft.set_labeled_sensitivity(value)
        self._sync_samples()

    def reagents_ready(self) -> bool:
        """试剂是否满足进入下一步的条件：全部通过校验，且模板需要的 λ 已知。

        Returns:
            可以继续时为 True。
        """
        return self.reagents_ok() and not self._draft.lambda_missing

    def _show_banner_error(self, text: str) -> None:
        self._dismissed_lock_key = None
        self._lock_banner_key = ("error", text)
        self.lock_banner.show_message("warning", "triangle-alert", text)

    def _dismiss_lock_banner(self) -> None:
        self._dismissed_lock_key = self._lock_banner_key
        self.lock_banner.clear()

    def _dismiss_start_banner(self) -> None:
        if self._starting:
            return
        self._start_error = None
        self._clear_confirm_error()
        self._render_start_state()

    def _focus_next_empty(self, after: ReagentKind) -> None:
        kinds = list(ReagentKind)
        for kind in kinds[kinds.index(after) + 1 :] + kinds[: kinds.index(after)]:
            scan = self._scans.get(kind)
            if scan is None or not scan.valid:
                self.reagent_cards[kind].focus_input()
                return

    def reagents_ok(self) -> bool:
        """三种试剂是否都已通过校验。

        Returns:
            全部通过时为 True。
        """
        return all(
            (scan := self._scans.get(kind)) is not None and scan.valid for kind in ReagentKind
        )

    def locked_scans(self) -> dict[ReagentKind, ReagentScan]:
        """会锁定流程的校验结果。

        Returns:
            不合格的种类及其结果。
        """
        return {kind: scan for kind, scan in self._scans.items() if scan.locks}

    def is_locked(self) -> bool:
        """流程是否被试剂锁定。

        Returns:
            有任何一种试剂过期、未备案或无法确认时为 True。
        """
        return bool(self.locked_scans())

    def _render_lock(self) -> None:
        locked = self.locked_scans()
        if not locked:
            if self.reagents_ok() and self._draft.lambda_missing:
                key: tuple[object, ...] = ("lambda_missing",)
                self._lock_banner_key = key
                if key == self._dismissed_lock_key:
                    self.lock_banner.clear()
                    return
                self.lock_banner.show_message(
                    "danger",
                    "lock",
                    self.tr("缺少标示灵敏度 λ，不能进入下一步"),
                    self.tr(
                        "这个模板按 λ 计算外加内毒素。请换一个有标示灵敏度的鲎试剂批次，"
                        "或把灵敏度补录到备案信息后重新扫码。"
                    ),
                )
            else:
                self._lock_banner_key = None
                self._dismissed_lock_key = None
                self.lock_banner.clear()
            return
        key = (
            "locked",
            tuple(
                (kind.value, scan.batch_no, scan.outcome.value)
                for kind, scan in sorted(locked.items(), key=lambda pair: pair[0].value)
            ),
        )
        self._lock_banner_key = key
        if key == self._dismissed_lock_key:
            self.lock_banner.clear()
            return
        lines = []
        for kind, scan in locked.items():
            batch = f" {scan.batch_no}" if scan.batch_no else ""
            lines.append(f"{reagent_kind_label(kind)}{batch}：{describe_scan(scan, kind)}")
        self.lock_banner.show_message(
            "danger",
            "lock",
            self.tr("试剂未通过校验，流程已锁定，不能进入下一步"),
            "\n".join(lines)
            + "\n"
            + self.tr("请更换合格的试剂批次后重新扫码。本次校验已记入审计。"),
        )

    # ================================================================== 步骤 3

    def _sync_samples(self) -> None:
        """按草稿重建样品表并同步孔板。"""
        self._syncing = True
        try:
            self._draft.sort_rows(self._sample_sort_key, reverse=self._sample_sort_reverse)
            rows = self._draft.rows
            display_no = {
                item.row_id: idx
                for idx, item in enumerate(sorted(rows, key=lambda r: r.sequence_no), start=1)
            }
            self.sample_table.set_rows(
                [
                    [
                        str(display_no[row.row_id]),
                        row.name,
                        row.batch_no,
                        _format_number(row.lambda_multiple),
                        _format_number(row.spiked_endotoxin),
                        "–" if row.tube_no is None else str(row.tube_no),
                    ]
                    for row in rows
                ]
            )
            for i, _row in enumerate(rows):
                self.sample_table.cell_item(i, COL_SPIKE).setFlags(
                    self.sample_table.cell_item(i, COL_SPIKE).flags() & ~Qt.ItemFlag.ItemIsEditable
                )
            self.plate.set_selected(self._draft.selected)
            for edit, text in (
                (self.mvd_edit, self._draft.mvd_text),
                (self.limit_edit, self._draft.limit_text),
                (self.incubation_edit, self._draft.incubation_text),
                (self.temperature_edit, self._draft.temperature_text),
            ):
                if edit.text() != text:
                    edit.setText(text)
        finally:
            self._syncing = False
        self._repair_scan_cursor()
        self._update_sample_scan_status()
        if self._batch_scan_active:
            self._highlight_sample_scan_target()

    def _on_limits_edited(self) -> None:
        if self._syncing:
            return
        self._draft.mvd_text = self.mvd_edit.text()
        self._draft.limit_text = self.limit_edit.text()
        self._draft.incubation_text = self.incubation_edit.text()
        self._draft.temperature_text = self.temperature_edit.text()
        self._render()

    @Slot(int, int)
    def _on_cell_edited(self, row: int, col: int) -> None:
        if self._syncing or not 0 <= row < len(self._draft.rows):
            return
        sample = self._draft.rows[row]
        text = self.sample_table.cell_text(row, col)
        if col == COL_SPIKE:
            return
        if col == COL_NAME:
            sample.name = text
        elif col == COL_BATCH:
            sample.batch_no = text
        elif col == COL_LAMBDA:
            multiple = _parse_number(text)
            if text.strip() and (multiple is None or not math.isfinite(multiple) or multiple < 0):
                sample.lambda_multiple = None
                sample.spiked_endotoxin = None
                self.sample_table.set_cell_text(row, COL_LAMBDA, "")
                self.sample_table.set_cell_text(row, COL_SPIKE, "")
            elif not text.strip():
                sample.lambda_multiple = None
                sample.lambda_multiple_overridden = True
                sample.spiked_endotoxin = None
                self.sample_table.set_cell_text(row, COL_SPIKE, "")
            else:
                assert multiple is not None
                sample.lambda_multiple = multiple
                sample.lambda_multiple_overridden = True
                sample.spiked_endotoxin = (
                    None
                    if self._draft.labeled_sensitivity is None
                    else self._draft.labeled_sensitivity * multiple
                )
                self.sample_table.set_cell_text(
                    row, COL_SPIKE, _format_number(sample.spiked_endotoxin)
                )
        self._render()

    @Slot(int)
    def _on_sample_header_clicked(self, section: int) -> None:
        """按序号或管号表头切换排序字段和方向。"""
        key = {COL_INDEX: "sequence_no", COL_TUBE: "tube_no"}.get(section)
        if self._syncing or key is None:
            return
        self.sample_table.commit_editor()
        if key == self._sample_sort_key:
            self._sample_sort_reverse = not self._sample_sort_reverse
        else:
            self._sample_sort_key = key
            self._sample_sort_reverse = False
        self.sample_table.set_columns(self._sample_columns())
        self._sync_samples()

    @Slot(QPoint)
    def _show_sample_context_menu(self, point: QPoint) -> None:
        """对右键命中的行显示删除菜单，保留该行上的现有多选。"""
        index = self.sample_table.indexAt(point)
        if not index.isValid() or index.row() >= len(self._draft.rows):
            return
        selected_rows = {item.row() for item in self.sample_table.selectedIndexes()}
        if index.row() not in selected_rows:
            self.sample_table.clearSelection()
            self.sample_table.selectRow(index.row())
            selected_rows = {index.row()}
        row_ids = tuple(
            self._draft.rows[row_index].row_id
            for row_index in sorted(selected_rows)
            if 0 <= row_index < len(self._draft.rows)
        )
        if not row_ids:
            return
        menu = QMenu(self.sample_table)
        action = menu.addAction(self.tr("删除选中试管"))
        action.triggered.connect(lambda _checked=False: self._delete_sample_rows(row_ids))
        try:
            menu.exec(self.sample_table.viewport().mapToGlobal(point))
        finally:
            menu.deleteLater()

    def _delete_sample_rows(self, row_ids: tuple[str, ...]) -> None:
        """按稳定样品行标识删除右键菜单中捕获的样品。"""
        self.sample_table.commit_editor()
        rows_by_id = {row.row_id: row for row in self._draft.rows}
        rows = [rows_by_id[row_id] for row_id in row_ids if row_id in rows_by_id]
        if not rows:
            return
        if any(
            self._draft.row_has_user_edits(row.row_id) for row in rows
        ) and not ConfirmDialog.ask(
            self,
            self.tr("删除样品行？"),
            self.tr("选中行包含已录入的样品名称或批号，删除后无法恢复。确定删除吗？"),
            confirm_text=self.tr("删除"),
            cancel_text=self.tr("取消"),
            danger=True,
        ):
            return
        cursor = self._scan_row(self._batch_scan_row_id)
        removed_cursor_sequence = (
            cursor.sequence_no if cursor is not None and cursor in rows else None
        )
        for row in rows:
            self._draft.remove_row(row.row_id)
        self._repair_scan_cursor(removed_cursor_sequence=removed_cursor_sequence)
        self._sync_samples()
        self._render()

    def _ordered_sample_rows(self) -> list[SampleRow]:
        """返回稳定序号顺序的样品行，不受当前表格排序影响。"""
        return sorted(self._draft.rows, key=lambda row: row.sequence_no)

    def _set_scan_cursor_to_first(self) -> None:
        rows = self._ordered_sample_rows()
        self._batch_scan_row_id = rows[0].row_id if rows else None

    def _scan_row(self, row_id: str | None) -> SampleRow | None:
        return next((row for row in self._draft.rows if row.row_id == row_id), None)

    def _toggle_sample_scan(self) -> None:
        if self._batch_scan_active:
            self._stop_sample_scan()
            return
        if not self._draft.rows:
            self.batch_scan_status.setText(self.tr("没有试管，请先新增试管。"))
            self.batch_scan_status.show()
            return
        self.sample_table.commit_editor()
        self.sample_table.setEditTriggers(self.sample_table.EditTrigger.NoEditTriggers)
        self._batch_scan_active = True
        self._batch_single_row_id = None
        self._set_scan_cursor_to_first()
        self.batch_fill.clear()
        self.batch_fill.show()
        self.batch_fill.setEnabled(True)
        self._update_sample_scan_status()
        self._highlight_sample_scan_target()
        self.batch_fill.setFocus()

    def _stop_sample_scan(self) -> None:
        self._batch_scan_active = False
        self._batch_single_row_id = None
        self.batch_fill.clear()
        self.batch_fill.hide()
        self.batch_scan_status.clear()
        self.batch_scan_status.hide()
        self.batch_scan_button.setText(self.tr("扫码录入"))
        self.sample_table.set_active_row(None)
        self.sample_table.setEditTriggers(self._sample_edit_triggers)

    @Slot(int, int)
    def _on_sample_cell_clicked(self, row_index: int, _column: int) -> None:
        if not self._batch_scan_active or self._scan_highlighting:
            return
        if not 0 <= row_index < len(self._draft.rows):
            return
        self._batch_single_row_id = self._draft.rows[row_index].row_id
        self._update_sample_scan_status()
        self._highlight_sample_scan_target()
        self.batch_fill.setFocus()

    def _update_sample_scan_status(self) -> None:
        if not self._batch_scan_active:
            return
        if self._batch_single_row_id is not None:
            target = self._scan_row(self._batch_single_row_id)
            if target is None:
                self._batch_single_row_id = None
            else:
                self.batch_scan_status.setText(
                    self.tr("单扫 #{sequence}").format(sequence=target.sequence_no)
                )
                self.batch_scan_status.show()
                self.batch_scan_button.setText(self.tr("结束扫码"))
                self.batch_fill.setEnabled(True)
                return
        target = self._scan_row(self._batch_scan_row_id)
        if target is None:
            self.batch_scan_status.setText(self.tr("已扫完；点结束"))
            self.batch_scan_status.show()
            self.batch_scan_button.setText(self.tr("结束扫码"))
            self.batch_fill.setDisabled(True)
            return
        self.batch_scan_status.setText(
            self.tr("批量 #{sequence}").format(sequence=target.sequence_no)
        )
        self.batch_scan_status.show()
        self.batch_scan_button.setText(self.tr("结束扫码"))
        self.batch_fill.setEnabled(True)

    def _highlight_sample_scan_target(self) -> None:
        row = self._scan_row(self._batch_single_row_id or self._batch_scan_row_id)
        if row is None:
            self.sample_table.set_active_row(None)
            return
        row_index = self._draft.rows.index(row)
        self._scan_highlighting = True
        try:
            self.sample_table.set_active_row(row_index)
            self.sample_table.selectRow(row_index)
            self.sample_table.setCurrentCell(row_index, COL_BATCH)
            if row.tube_no is not None:
                self.plate.set_current_tube(row.tube_no)
        finally:
            self._scan_highlighting = False

    @Slot()
    def _accept_sample_scan(self) -> None:
        value = self.batch_fill.text().strip()
        if not self._batch_scan_active or not value:
            return
        target_id = self._batch_single_row_id or self._batch_scan_row_id
        row = self._scan_row(target_id)
        if row is None:
            self._update_sample_scan_status()
            return
        row.batch_no = value
        self.sample_table.set_cell_text(self._draft.rows.index(row), COL_BATCH, value)
        self.batch_fill.clear()
        if (
            self._batch_single_row_id is None
            or self._batch_single_row_id == self._batch_scan_row_id
        ):
            rows = self._ordered_sample_rows()
            current = next(i for i, item in enumerate(rows) if item.row_id == row.row_id)
            self._batch_scan_row_id = rows[current + 1].row_id if current + 1 < len(rows) else None
        self._batch_single_row_id = None
        self._update_sample_scan_status()
        self._highlight_sample_scan_target()
        if self.batch_fill.isEnabled():
            self.batch_fill.setFocus()
        self._render()

    def _repair_scan_cursor(self, *, removed_cursor_sequence: int | None = None) -> None:
        row_ids = {row.row_id for row in self._draft.rows}
        if self._batch_scan_row_id is not None and self._batch_scan_row_id not in row_ids:
            next_row = next(
                (
                    row
                    for row in self._ordered_sample_rows()
                    if removed_cursor_sequence is None or row.sequence_no > removed_cursor_sequence
                ),
                None,
            )
            self._batch_scan_row_id = next_row.row_id if next_row is not None else None
        if self._batch_single_row_id not in row_ids:
            self._batch_single_row_id = None

    @Slot(list)
    def _on_selection_changed(self, tubes: list[int]) -> None:
        if self._syncing:
            return
        self.sample_table.commit_editor()
        previous = set(self._draft.selected)
        current = set(tubes)
        removed = sorted(previous - current)
        added = sorted(current - previous)
        rows_to_remove = [
            row for row in self._draft.rows if row.tube_no is not None and row.tube_no in removed
        ]
        if any(
            self._draft.row_has_user_edits(row.row_id) for row in rows_to_remove
        ) and not ConfirmDialog.ask(
            self,
            self.tr("删除样品行？"),
            self.tr("该试管已录入样品名称或批号。删除试管也会删除这行资料，确定继续吗？"),
            confirm_text=self.tr("删除"),
            cancel_text=self.tr("取消"),
            danger=True,
        ):
            self._syncing = True
            try:
                self.plate.set_selected(previous)
            finally:
                self._syncing = False
            return
        cursor = self._scan_row(self._batch_scan_row_id)
        removed_cursor_sequence = (
            cursor.sequence_no if cursor is not None and cursor in rows_to_remove else None
        )
        for tube_no in removed:
            self._draft.remove_tube(tube_no)
        for tube_no in added:
            unassigned = min(
                (row for row in self._draft.rows if row.tube_no is None),
                key=lambda row: row.sequence_no,
                default=None,
            )
            if unassigned is None:
                self._draft.add_tube(tube_no, name=self.tr("样品"))
            else:
                self._draft.assign_tube(unassigned.row_id, tube_no)
        self._repair_scan_cursor(removed_cursor_sequence=removed_cursor_sequence)
        self._sync_samples()
        self._render()

    def _auto_select(self) -> None:
        self._draft.auto_select()
        self._sync_samples()
        self._render()

    def _clear_tube_positions(self) -> None:
        self._draft.clear_selection()
        self._sync_samples()
        self._render()

    def _render_samples(self) -> None:
        draft = self._draft
        template = draft.template
        scans = self._scans
        if template is not None:
            lal = scans.get(ReagentKind.LAL_REAGENT)
            sensitivity = (
                self.tr(" · 标示灵敏度 {value:g} EU/mL").format(value=lal.labeled_sensitivity)
                if lal is not None and lal.labeled_sensitivity is not None
                else ""
            )
            self.summary_line.setText(
                f"{builtin_name_text(template.name)}"
                + self.tr(" · {count} 管").format(count=draft.expected_count)
                + sensitivity
            )
        else:
            self.summary_line.setText("–")
        for kind, tile in self.tiles.items():
            tile.set_scan(scans.get(kind))
        total = draft.expected_count
        picked = draft.selected_count
        self.count_label.setText(
            self.tr("已选 {picked} / {total} ·").format(picked=picked, total=total)
        )
        diff = draft.difference
        if total == 0:
            text, role = self.tr("请新增试管"), "warn"
        elif picked == 0:
            text, role = self.tr("请在孔板上选择管位"), "warn"
        elif diff == 0:
            text, role = self.tr("管位已对应"), "ok"
        elif diff < 0:
            text, role = self.tr("还差 {n} 个").format(n=-diff), "warn"
        else:
            text, role = self.tr("多选了 {n} 个").format(n=diff), "warn"
        self.match_label.setText(text)
        self.match_label.set_role(role)
        empty = sorted(row.sequence_no for row in draft.rows if not row.name.strip())
        bad_limits = draft.limit_problems()
        names = {
            "mvd": self.tr("MVD"),
            "endotoxin_limit": self.tr("内毒素限值"),
            "incubation_minutes": self.tr("孵育时间（0.1–1440 分钟）"),
            "temperature_target_c": self.tr("目标温度（20–45 ℃）"),
        }
        self.limit_problem.setText(
            self.tr("“{names}”必须是大于 0 的数字，或者留空").format(
                names=self.tr("、").join(names[f] for f in bad_limits)
            )
            if bad_limits
            else ""
        )
        self.limit_problem.setVisible(bool(bad_limits))
        missing_basis = any(row.lambda_multiple is not None for row in draft.rows) and (
            draft.labeled_sensitivity is None or draft.labeled_sensitivity <= 0
        )
        problems = []
        if empty:
            problems.append(
                self.tr("第 {rows} 行的样品名称为空，请填写").format(rows=join_items(empty))
            )
        if missing_basis:
            problems.append(
                self.tr("缺少鲎试剂标示灵敏度 λ，外加内毒素无法计算；请完成有效试剂校验。")
            )
        self.sample_problem.setText("\n".join(problems))
        self.sample_problem.setVisible(bool(problems))
        self.sample_next.setEnabled(draft.tubes_match and not empty and not bad_limits)
        self.save_template_button.setEnabled(bool(draft.rows))
        if not self.sample_next.isEnabled():
            self.sample_next.setToolTip(self.tr("试管数量应与已选管位一致，样品名称不能为空"))
        else:
            self.sample_next.setToolTip("")

    # ================================================================== 步骤 4

    def _render_confirm(self) -> None:
        draft = self._draft
        template = draft.template
        session = self._session
        while self.info_grid.count():
            item = self.info_grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        if template is None or session is None:
            self.summary_table.set_rows([])
            self._render_start_state()
            return
        rows_used = sorted({tube_to_position(t).row_index for t in draft.selected})
        if rows_used:
            span = (
                row_label(rows_used[0])
                if len(rows_used) == 1
                else f"{row_label(rows_used[0])}–{row_label(rows_used[-1])}"
            )
        else:
            span = "–"
        user = session.user
        facts: list[tuple[str, str, bool]] = [
            (self.tr("模板"), builtin_name_text(template.name), False),
            (self.tr("试验类型"), experiment_type_label(template.experiment_type), False),
            (
                self.tr("试管"),
                self.tr("{count} 管 · {rows}").format(count=draft.selected_count, rows=span),
                False,
            ),
            (
                self.tr("孵育时长"),
                self.tr("{minutes:g} 分钟").format(
                    minutes=(
                        draft.incubation_minutes
                        if draft.incubation_minutes is not None
                        else template.incubation_minutes
                    )
                ),
                False,
            ),
            (
                self.tr("目标温度"),
                self.tr("{temp:g} ℃").format(
                    temp=(
                        draft.temperature_target_c
                        if draft.temperature_target_c is not None
                        else template.temperature_target_c
                    )
                ),
                False,
            ),
            (self.tr("操作人"), f"{user.display_name} · {role_label(user.role)}", False),
        ]
        if draft.mvd is not None:
            facts.append((self.tr("MVD"), f"{draft.mvd:g}", True))
        if draft.endotoxin_limit is not None:
            facts.append((self.tr("内毒素限值"), f"{draft.endotoxin_limit:g} EU/mL", True))
        for kind in ReagentKind:
            scan = self._scans.get(kind)
            if scan is not None and scan.batch_no:
                until = scan.expiry_date.isoformat() if scan.expiry_date else "–"
                facts.append(
                    (
                        reagent_kind_label(kind),
                        self.tr("{batch} · 效期至 {date}").format(batch=scan.batch_no, date=until),
                        True,
                    )
                )
        for row_no, (label, value, mono) in enumerate(facts):
            self.info_grid.addWidget(Label(label, "lab"), row_no, 0, Qt.AlignmentFlag.AlignTop)
            value_label = Label(value, "body", mono=mono)
            value_label.setWordWrap(True)
            self.info_grid.addWidget(value_label, row_no, 1)
        self.summary_table.set_rows(
            [
                {
                    "i": idx,
                    "name": row.name,
                    "batch": row.batch_no,
                    "spike": _format_number(row.spiked_endotoxin),
                    "tube": tube if (tube := row.tube_no) is not None else "",
                    "row": (
                        row_label(tube_to_position(tube).row_index)
                        if (tube := row.tube_no) is not None
                        else ""
                    ),
                }
                for idx, row in enumerate(
                    sorted(draft.rows, key=lambda item: item.sequence_no), start=1
                )
            ]
        )
        self._render_start_state()

    def can_start(self) -> bool:
        """当前会话是否有创建和启动试验的权限。

        Returns:
            两项权限都有时为 True。
        """
        session = self._session
        return (
            session is not None
            and session.can(Permission.EXPERIMENT_CREATE)
            and session.can(Permission.EXPERIMENT_RUN)
        )

    def _render_start_state(self) -> None:
        self.start_banner.set_closable(not self._starting)
        if self._starting:
            self.start_banner.show_message(
                "info",
                "info",
                self.tr("正在启动"),
                self.tr("正在连接设备、检查温度和视频，请稍候……"),
            )
        elif self._confirm_error is not None:
            self.start_banner.show_message(
                "danger",
                "triangle-alert",
                (
                    self._confirm_error_title()
                    if self._confirm_error_title is not None
                    else self.tr("无法启动")
                ),
                self._confirm_error(),
            )
        elif self._start_error is not None:
            self.start_banner.show_message(
                "danger",
                "triangle-alert",
                self.tr("启动失败，实验仍为就绪，可以重试"),
                self.tr("原因：") + self._start_error,
            )
        else:
            self.start_banner.clear()
        retry = (
            self._start_error is not None or self._confirm_error is not None
        ) and self._created_id is not None
        self.confirm_start.setText(self.tr("重试启动") if retry else self.tr("启动"))
        allowed = self.can_start()
        self.confirm_start.setEnabled(allowed and not self._starting)
        self.confirm_start.setToolTip("" if allowed else self.tr("当前角色无此权限"))
        can_manage = (
            self._session is not None
            and self._session.can(Permission.TEMPLATE_MANAGE)
            and not self._starting
        )
        self.confirm_save_template.setText(self.tr("保存模板"))
        self.confirm_save_template.setEnabled(can_manage)
        self.confirm_save_template.setToolTip("" if can_manage else self.tr("需要模板管理权限"))
        self.confirm_copy_template.setText(self.tr("复制模板"))
        self.confirm_copy_template.setEnabled(can_manage)
        self.confirm_copy_template.setToolTip("" if can_manage else self.tr("需要模板管理权限"))
        self.confirm_back.setEnabled(not self._starting)

    def _back_from_confirm(self) -> None:
        # 回去修改会让已创建的试验过时：放弃它，下次确认时按新内容重新创建。
        if not self._discard_created():
            self._set_confirm_error(lambda: self.tr("现有试验尚未放弃，无法返回修改。"))
            self._render()
            return
        self._start_error = None
        self._clear_confirm_error()
        self._lock_banner_key = None
        self._dismissed_lock_key = None
        self._go(STEP_SAMPLES)

    def _discard_created(self) -> bool:
        created, self._created_id = self._created_id, None
        if created is None:
            return True
        if self._starting:
            self._created_id = created
            return False
        try:
            self._services.experiments.abandon_experiment(self._session, created)
        except ServiceError as exc:
            if exc.code in (
                ServiceErrorCode.EXPERIMENT_NOT_READY,
                ServiceErrorCode.EXPERIMENT_NOT_FOUND,
            ):
                _log.info("试验 %s 已不在就绪状态 (%s)，直接清除本地记录", created, exc.code)
                return True
            _log.warning("放弃未启动的试验 %s 失败，它会保持就绪状态", created, exc_info=True)
            self._created_id = created
            return False
        except (AuthError, StorageBusyError):
            _log.warning("放弃未启动的试验 %s 失败，它会保持就绪状态", created, exc_info=True)
            self._created_id = created
            return False
        return True

    def _confirm_ready(self) -> bool:
        if self._starting or self._step != STEP_CONFIRM:
            return False
        if self._draft.template is None:
            self._set_confirm_error(lambda: self.tr("请先选择模板。"))
        elif not self._draft.tubes_match or self._draft.sample_problems():
            self._set_confirm_error(lambda: self.tr("试管数量应与已选管位一致，样品名称不能为空"))
        elif self._draft.limit_problems():
            self._set_confirm_error(lambda: self.tr("请返回检查 MVD 和内毒素限值。"))
        else:
            return True
        self._render()
        return False

    def _confirm(
        self,
        *,
        saved_template: ExperimentTemplate | None = None,
    ) -> None:
        if not self._confirm_ready():
            return
        session = self._session
        self._clear_confirm_error()
        self._start_error = None
        try:
            if self._created_id is None:
                request = self._draft.to_request()
                if saved_template is not None:
                    request = replace(
                        request,
                        template_id=saved_template.template_id,
                        template_snapshot=saved_template,
                    )
                self._created_id = self._services.experiments.create_experiment(session, request)
            self._services.experiments.start_experiment(session, self._created_id)
        except ReagentLockedError as exc:
            self._on_locked_at_service(exc)
            return
        except ServiceError as exc:
            self._set_confirm_error(partial(describe_service_error, exc))
            self._render()
            return
        except AuthError as exc:
            self._set_confirm_error(partial(describe_auth_error, exc))
            self._render()
            return
        except StorageBusyError:
            self._set_confirm_error(describe_storage_busy)
            self._render()
            return
        self._starting = True
        self._render()

    def _on_locked_at_service(self, error: ReagentLockedError) -> None:
        """服务层复核发现试剂不合格（例如隔夜过期）：回到“校验试剂”并锁定。"""
        self._created_id = None
        for kind, scan in error.scans.items():
            if scan.valid:
                continue
            self._scans[kind] = scan
            self._draft.reagent_codes.pop(kind, None)
            self._draft.reagent_inputs.pop(kind, None)
            self.reagent_cards[kind].set_scan(scan)
        self._dismissed_lock_key = None
        self._go(STEP_REAGENTS)
        self.lock_banner.show_message(
            "danger",
            "lock",
            self.tr("试剂未通过校验，流程已锁定，不能进入下一步"),
            "\n".join(describe_lock_reasons(error)),
        )
        self._popup_lock({k: v for k, v in error.scans.items() if not v.valid})

    # ================================================================== 引擎事件

    @Slot(object)
    def _on_state_changed(self, event: StateChanged) -> None:
        if not self._starting or event.experiment_id != self._created_id:
            return
        if event.current is ExperimentState.INCUBATING:
            experiment_id = event.experiment_id
            self._starting = False
            self._created_id = None
            self.reset()
            self.started.emit(experiment_id)
        elif event.current in (ExperimentState.FAULTED, ExperimentState.STOPPED):
            self._starting = False
            self._start_error = self.tr("实验启动异常，请检查设备状态后重试")
            self._render()

    @Slot(object)
    def _on_alert(self, alert: EngineAlert) -> None:
        if not self._starting or alert.experiment_id != self._created_id:
            return
        if alert.code in (AlertCode.START_FAILED, AlertCode.START_CANCELLED) or (
            alert.level.value == "error"
        ):
            from gelinspect.ui.labels import describe_alert

            self._starting = False
            self._start_error = describe_alert(
                alert.code,
                alert.message,
                alert.row_index,
                closed=alert.level.value == "info",
                reason=alert.reason,
            )
            self._render()

    # ================================================================== 步骤切换

    def _go(self, step: int) -> None:
        """切换步骤；前进要满足条件，后退不丢数据。"""
        if step > self._step:
            if step >= STEP_REAGENTS and self._draft.template is None:
                return
            if step >= STEP_SAMPLES and not self.reagents_ready():
                return
            if step >= STEP_CONFIRM and not (
                self._draft.tubes_match
                and not self._draft.sample_problems()
                and not self._draft.limit_problems()
            ):
                return
        self._show_step(step)

    def _show_step(self, step: int) -> None:
        if step != STEP_SAMPLES and self._batch_scan_active:
            self._stop_sample_scan()
        self._step = step
        # 栈的高度只取当前步骤的，否则最高的第 3 步会让其他步骤也出现滚动条。
        for index in range(self.stack.count()):
            page = self.stack.widget(index)
            if page is not None:
                policy = (
                    QSizePolicy.Policy.Preferred if index == step else QSizePolicy.Policy.Ignored
                )
                page.setSizePolicy(policy, policy)
        self.stack.setCurrentIndex(step)
        self.steps.set_current(step)
        self._render()
        if step == STEP_REAGENTS:
            for kind in ReagentKind:
                scan = self._scans.get(kind)
                if scan is None or not scan.valid:
                    self.reagent_cards[kind].focus_input()
                    break

    def _render(self) -> None:
        self._render_lock()
        self.reagent_next.setEnabled(self.reagents_ready())
        self.reagent_next.setToolTip(
            self.tr("这个模板需要鲎试剂的标示灵敏度 λ") if self._draft.lambda_missing else ""
        )
        scan_allowed = self._session is not None and self._session.can(Permission.REAGENT_MANAGE)
        for card in self.reagent_cards.values():
            card.set_scan_enabled(scan_allowed)
        self._render_samples()
        if self._step == STEP_CONFIRM:
            self._render_confirm()
        else:
            self._render_start_state()
