"""实验记录页：按类型、时间段、批号、状态与操作人筛选，查看实验/报告、批量导出及外部 PDF 验签。

参考“审计追踪”页布局：
* 顶栏：页面标题 + 右侧全局操作（刷新、验证外部 PDF、批量导出、导出当前列表）；
* 筛选卡片：两行规整筛选控件 + 右下对齐的查询与重置；
* 数据卡片：卡片头部放选中行操作（打开所选实验、打开所选报告、导出所选结果），下方为表格与分页器。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path

from PySide6.QtCore import QEvent, QItemSelectionModel, Qt, Signal
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import QComboBox, QFileDialog, QGridLayout, QHBoxLayout, QLineEdit, QWidget

from gelinspect.domain.enums import VISIBLE_EXPERIMENT_TYPES, ExperimentType
from gelinspect.domain.permissions import Permission
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import ExperimentQuery, ExperimentSummary, PageRequest
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.export_service import ExportSummary, suggested_filename
from gelinspect.services.reporting.report_service import ExportResult
from gelinspect.services.reporting.texts import ReportLanguage
from gelinspect.ui.background import BackgroundRunner
from gelinspect.ui.export_labels import export_labels
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    experiment_state_label,
    experiment_type_label,
)
from gelinspect.ui.pages.export_password import PasswordProvider, ask_export_password
from gelinspect.ui.pages.page_frame import build_page_column, labeled
from gelinspect.ui.pages.report_dialogs import BatchExportCandidate, BatchExportDialog
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.date_edit import OptionalDateEdit
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.pager import Pager
from gelinspect.ui.widgets.toast import Toast, ToastKind

_log = logging.getLogger(__name__)

PAGE_SIZE = 50
"""每页显示的试验数。"""

_HISTORY_STATES: tuple[ExperimentState, ...] = (
    ExperimentState.PENDING_REVIEW,
    ExperimentState.COMPLETED,
    ExperimentState.SIGNED,
    ExperimentState.STOPPED,
    ExperimentState.FAULTED,
)


def _local(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


class HistoryPage(QWidget):
    """统一实验记录页。

    Signals:
        experimentRequested: 请求回看某个试验，参数为试验标识。
        reportRequested: 请求打开某个试验的完整报告，参数为试验标识。
        exportFinished: 一次导出结束（成功或失败），参数为提示文字。
    """

    experimentRequested = Signal(str)  # noqa: N815
    reportRequested = Signal(str)  # noqa: N815
    exportFinished = Signal(str)  # noqa: N815

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建页面。

        Args:
            services: 界面服务。
            parent: 父控件。
        """
        super().__init__(parent)
        self.export_password_provider: PasswordProvider = ask_export_password
        self._services = services
        self._session: Session | None = None
        self._items: list[ExperimentSummary] = []
        self._page = 0
        self._total = 0
        self._bound: datetime | None = None
        self._bounded = False
        self._export_busy = False
        self._ui_language = ReportLanguage.ZH_CN
        self._import_verification: object | None = None
        self._runner = BackgroundRunner(self)

        column, _scroll = build_page_column(self)

        # 顶栏（参考审计追踪页：左标题+说明，右全局操作）
        top = QHBoxLayout()
        top.setSpacing(10)
        self.title = Label("", "h1")
        self.hint = Label("", "meta")
        self.refresh_button = Button("", ButtonVariant.SECONDARY, icon="rotate-ccw")
        self.import_pdf_button = Button("", ButtonVariant.SECONDARY)
        self.export_list_button = Button("", ButtonVariant.SECONDARY, icon="copy")
        top.addWidget(self.title)
        top.addWidget(self.hint)
        top.addStretch(1)
        for button in (
            self.refresh_button,
            self.import_pdf_button,
            self.export_list_button,
        ):
            top.addWidget(button)
        column.addLayout(top)

        # 筛选卡片（5 列网格，按钮右下对齐）
        self.filter_card = Card()
        self.type_label = Label("", "lab")
        self.type_box = QComboBox()
        self.type_box.setMinimumHeight(44)
        self.start_label = Label("", "lab")
        self.start_edit = OptionalDateEdit()
        self.end_label = Label("", "lab")
        self.end_edit = OptionalDateEdit()
        self.state_label = Label("", "lab")
        self.state_box = QComboBox()
        self.state_box.setMinimumHeight(44)
        self.operator_label = Label("", "lab")
        self.operator_box = QComboBox()
        self.operator_box.setMinimumHeight(44)

        self.sample_label = Label("", "lab")
        self.sample_filter = QComboBox()
        self.sample_filter.setEditable(True)
        self.sample_filter.setMinimumHeight(44)
        self.lal_label = Label("", "lab")
        self.lal_filter = QComboBox()
        self.lal_filter.setEditable(True)
        self.lal_filter.setMinimumHeight(44)
        self.buffer_label = Label("", "lab")
        self.buffer_filter = QComboBox()
        self.buffer_filter.setEditable(True)
        self.buffer_filter.setMinimumHeight(44)
        self.endotoxin_label = Label("", "lab")
        self.endotoxin_filter = QComboBox()
        self.endotoxin_filter.setEditable(True)
        self.endotoxin_filter.setMinimumHeight(44)
        # 保留隐藏的通用批号输入框以兼容直接按 batch_no 筛选的调用方
        self.batch_edit = QLineEdit()
        self.batch_edit.setVisible(False)

        self.filter_grid = QGridLayout()
        self.filter_grid.setHorizontalSpacing(12)
        self.filter_grid.setVerticalSpacing(10)
        for col in range(5):
            self.filter_grid.setColumnStretch(col, 1)
        for col, (label, field) in enumerate(
            (
                (self.type_label, self.type_box),
                (self.start_label, self.start_edit),
                (self.end_label, self.end_edit),
                (self.state_label, self.state_box),
                (self.operator_label, self.operator_box),
            )
        ):
            self.filter_grid.addLayout(labeled(label, field), 0, col)
        for col, (label, field) in enumerate(
            (
                (self.sample_label, self.sample_filter),
                (self.lal_label, self.lal_filter),
                (self.buffer_label, self.buffer_filter),
                (self.endotoxin_label, self.endotoxin_filter),
            )
        ):
            self.filter_grid.addLayout(labeled(label, field), 1, col)
        self.search_button = Button("", ButtonVariant.PRIMARY, icon="search")
        self.reset_button = Button("")
        filter_actions = QHBoxLayout()
        filter_actions.setSpacing(8)
        filter_actions.addWidget(self.search_button, 1)
        filter_actions.addWidget(self.reset_button, 1)
        self.filter_grid.addLayout(filter_actions, 1, 4, Qt.AlignmentFlag.AlignBottom)
        self.filter_card.body.addLayout(self.filter_grid)
        column.addWidget(self.filter_card)

        # 外部 PDF 验签提示条（默认隐藏）
        self.import_card = Card()
        import_row = QHBoxLayout()
        import_row.setSpacing(12)
        self.import_result = Label("", "body")
        self.import_result.setWordWrap(True)
        self.import_open = Button("", ButtonVariant.SECONDARY)
        self.import_open.setVisible(False)
        self.import_close = Button("", ButtonVariant.SECONDARY, icon="x")
        self.import_close.setFixedSize(32, 32)
        self.import_close.setMinimumHeight(32)
        self.import_close.clicked.connect(self._clear_import_result)
        import_row.addWidget(self.import_result, 1)
        import_row.addWidget(self.import_open)
        import_row.addWidget(self.import_close)
        self.import_card.body.addLayout(import_row)
        self.import_card.setVisible(False)
        column.addWidget(self.import_card)

        # 数据卡片（头部放选中行操作，主体放表格和分页器）
        self.card = Card()
        row_actions = QHBoxLayout()
        row_actions.setSpacing(8)
        self.open_button = Button("", ButtonVariant.SECONDARY)
        self.open_report_button = Button("", ButtonVariant.SECONDARY)
        self.export_selected_button = Button("", ButtonVariant.SECONDARY, icon="copy")
        self.batch_export_button = Button("", ButtonVariant.SECONDARY, icon="copy")
        for button in (
            self.open_button,
            self.open_report_button,
            self.export_selected_button,
            self.batch_export_button,
        ):
            row_actions.addWidget(button)
        row_actions.addStretch(1)
        self.card.body.addLayout(row_actions)

        self.table = DataTable(self._columns())
        self.table.set_multi_select(True)
        self.pager = Pager()
        self.card.body.addWidget(self.table, 1)
        self.card.body.addWidget(self.pager)
        column.addWidget(self.card, 1)

        self.refresh_button.clicked.connect(self.refresh)
        self.import_pdf_button.clicked.connect(self.import_external_pdf)
        self.import_open.clicked.connect(self.open_imported_match)
        self.batch_export_button.clicked.connect(self.request_batch_export)
        self.open_button.clicked.connect(self._open_selected)
        self.open_report_button.clicked.connect(self._open_selected_report)
        self.search_button.clicked.connect(self.search)
        self.reset_button.clicked.connect(self.reset_filters)
        self.batch_edit.returnPressed.connect(self.search)
        for combo in (
            self.sample_filter,
            self.lal_filter,
            self.buffer_filter,
            self.endotoxin_filter,
        ):
            line_edit = combo.lineEdit()
            if line_edit is not None:
                line_edit.returnPressed.connect(self.search)
        self.export_selected_button.clicked.connect(self.request_export_selected)
        self.export_list_button.clicked.connect(self.request_export_list)
        self.table.rowActivated.connect(self._on_activated)
        self.table.selectionChanged.connect(self._update_buttons)
        self.pager.pageRequested.connect(self.load_page)
        self._fill_combos()
        self.retranslate()

    # ------------------------------------------------------------------ 数据

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。"""
        self._session = session
        self.refresh()

    def bind_session(self, session: Session | None) -> None:
        """设置会话但不查询；用于尚未显示的惰性页面。"""
        self._session = session

    def set_ui_language(self, code: str) -> None:
        """同步界面语言，供批量导出未签署报告时使用。"""
        if code == ReportLanguage.EN.value:
            self._ui_language = ReportLanguage.EN
        elif code == ReportLanguage.ZH_TW.value:
            self._ui_language = ReportLanguage.ZH_TW
        else:
            self._ui_language = ReportLanguage.ZH_CN

    @property
    def page_index(self) -> int:
        """当前页（从 0 起）。"""
        return self._page

    @property
    def total(self) -> int:
        """满足条件的总条数。"""
        return self._total

    @property
    def export_busy(self) -> bool:
        """是否有导出正在后台进行。"""
        return self._export_busy

    def items(self) -> list[ExperimentSummary]:
        """当前页的试验。"""
        return list(self._items)

    @staticmethod
    def _combo_text(box: QComboBox) -> str | None:
        text = box.currentText().strip()
        if not text:
            return None
        if box.currentIndex() == 0 and box.itemData(0) is None and text == box.itemText(0):
            return None
        return text

    def current_query(self) -> ExperimentQuery:
        """按筛选控件生成查询条件。"""
        start_day = self.start_edit.value()
        end_day = self.end_edit.value()
        type_value = self.type_box.currentData()
        state_value = self.state_box.currentData()
        return ExperimentQuery(
            experiment_type=None if type_value is None else ExperimentType(type_value),
            start=None if start_day is None else datetime.combine(start_day, time.min).astimezone(),
            end=(
                None
                if end_day is None
                else datetime.combine(end_day + timedelta(days=1), time.min).astimezone()
            ),
            batch_no=self.batch_edit.text().strip() or None,
            sample_batch=self._combo_text(self.sample_filter),
            lal_batch=self._combo_text(self.lal_filter),
            water_batch=self._combo_text(self.buffer_filter),
            endotoxin_batch=self._combo_text(self.endotoxin_filter),
            state=None if state_value is None else ExperimentState(state_value),
            operator=self.operator_box.currentData(),
        )

    def empty_title(self) -> str:
        """空状态的标题文字（测试用）。"""
        return self.table.empty_title_text()

    def filters_active(self) -> bool:
        """是否设置了任何筛选条件。"""
        return self.current_query() != ExperimentQuery()

    def refresh(self) -> None:
        """重新读取筛选选项与当前页，开始一次新查询。"""
        selected_ids = {
            self._items[row].experiment_id
            for row in self.table.selected_rows()
            if 0 <= row < len(self._items)
        }
        current = self.table.view.currentIndex()
        current_id = (
            self._items[current.row()].experiment_id
            if current.isValid() and 0 <= current.row() < len(self._items)
            else None
        )
        self._load_operators()
        self._load_batch_options()
        self._load(self._page, fresh=True)
        selection = self.table.view.selectionModel()
        selection.clearSelection()
        for row, item in enumerate(self._items):
            if item.experiment_id in selected_ids:
                selection.select(
                    self.table.model.index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
            if item.experiment_id == current_id:
                selection.setCurrentIndex(
                    self.table.model.index(row, 0),
                    QItemSelectionModel.SelectionFlag.NoUpdate,
                )

    def search(self) -> None:
        """按当前筛选条件开始一次新查询，从第一页开始。"""
        self._load(0, fresh=True)

    def reset_filters(self) -> None:
        """清空全部筛选条件并重新查询。"""
        self.type_box.setCurrentIndex(0)
        self.state_box.setCurrentIndex(0)
        self.operator_box.setCurrentIndex(0)
        self.start_edit.set_value(None)
        self.end_edit.set_value(None)
        self.batch_edit.clear()
        for box in (
            self.sample_filter,
            self.lal_filter,
            self.buffer_filter,
            self.endotoxin_filter,
        ):
            box.setCurrentIndex(0)
            box.setEditText("")
        self._load(0, fresh=True)

    def load_page(self, page: int) -> None:
        """翻到某一页，沿用当前这次查询的范围；超出末页时落到末页。"""
        self._load(page, fresh=not self._bounded)

    def _load(self, page: int, *, fresh: bool) -> None:
        self._items, self._total = [], 0
        if self._session is not None:
            try:
                if fresh:
                    self._bound = self._services.queries.latest_experiment_time(self._session)
                    self._bounded = True
                query = replace(self.current_query(), max_created_at=self._bound)
                result = self._services.queries.search_experiments(
                    self._session,
                    query,
                    PageRequest(offset=max(page, 0) * PAGE_SIZE, limit=PAGE_SIZE),
                )
                if not result.items and result.total > 0 and page > 0:
                    last = (result.total - 1) // PAGE_SIZE
                    result = self._services.queries.search_experiments(
                        self._session, query, PageRequest(offset=last * PAGE_SIZE, limit=PAGE_SIZE)
                    )
                    page = last
                self._items, self._total = list(result.items), result.total
            except AuthError as error:
                _log.info("实验记录查询被拒绝：%s", error)
        self._page = max(page, 0)
        self._render()

    def _load_operators(self) -> None:
        names: list[str] = []
        if self._session is not None:
            try:
                names = self._services.queries.operators(self._session)
            except AuthError:
                names = []
        keep = self.operator_box.currentData()
        self.operator_box.blockSignals(True)
        self.operator_box.clear()
        self.operator_box.addItem(self.tr("全部操作人"), None)
        for name in names:
            self.operator_box.addItem(name, name)
        index = self.operator_box.findData(keep)
        self.operator_box.setCurrentIndex(max(index, 0))
        self.operator_box.blockSignals(False)

    def _load_batch_options(self) -> None:
        if self._session is None or not self._session.can(Permission.REPORT_VIEW):
            return
        try:
            sample_vals, lal_vals, water_vals, endo_vals = (
                self._services.reports.batch_filter_options(self._session)
            )
        except (AuthError, ServiceError):
            return
        for box, values in (
            (self.sample_filter, sample_vals),
            (self.lal_filter, lal_vals),
            (self.buffer_filter, water_vals),
            (self.endotoxin_filter, endo_vals),
        ):
            keep = box.currentText()
            box.blockSignals(True)
            box.clear()
            box.addItem("", None)
            for value in values:
                box.addItem(value, value)
            box.setEditText(keep)
            box.blockSignals(False)

    def _report_status_text(self, item: ExperimentSummary) -> str:
        if item.has_signed_report or item.state is ExperimentState.SIGNED:
            return self.tr("已签署")
        if item.state is ExperimentState.COMPLETED:
            return self.tr("待签署")
        return self.tr("未完成")

    def _render(self) -> None:
        self.table.set_rows(
            [
                {
                    "id": s.experiment_id,
                    "type": experiment_type_label(s.experiment_type),
                    "tubes": s.tube_count,
                    "sample_batches": "、".join(s.sample_batches) if s.sample_batches else "–",
                    "reagent_batches": "、".join(s.reagent_batches) if s.reagent_batches else "–",
                    "state": experiment_state_label(s.state),
                    "report_state": self._report_status_text(s),
                    "operator": s.operator,
                    "created": _local(s.created_at),
                    "completed": "" if s.completed_at is None else _local(s.completed_at),
                    "signed": "" if s.signed_at is None else _local(s.signed_at),
                }
                for s in self._items
            ]
        )
        if self.filters_active():
            self.table.set_empty_text(
                self.tr("没有符合条件的实验"), self.tr("调整筛选条件，或点“重置”清除条件后再查")
            )
        else:
            self.table.set_empty_text(
                self.tr("还没有历史实验"), self.tr("完成第一次实验后，结果会显示在这里")
            )
        self.pager.set_state(page=self._page, total=self._total, page_size=PAGE_SIZE)
        self._update_buttons()

    def _update_buttons(self) -> None:
        session = self._session
        can_export = session is not None and session.can(Permission.DATA_EXPORT)
        can_report = session is not None and session.can(Permission.REPORT_VIEW)
        selected = self.table.selected_rows()
        busy = self._export_busy
        self.open_button.setEnabled(bool(self._items))
        self.open_report_button.setEnabled(bool(self._items) and can_report)
        self.export_selected_button.setEnabled(can_export and bool(selected) and not busy)
        self.export_list_button.setEnabled(
            can_export and (self._total > 0 or self.filters_active()) and not busy
        )
        self.batch_export_button.setEnabled(can_export and bool(selected) and not busy)
        self.import_pdf_button.setEnabled(can_report)
        tip = "" if can_export else self.tr("当前角色无此权限")
        self.export_selected_button.setToolTip(
            tip or ("" if selected else self.tr("先在列表里点选要导出的实验"))
        )
        self.batch_export_button.setToolTip(
            tip or ("" if selected else self.tr("先在列表里选择要批量导出报告的实验"))
        )
        self.export_list_button.setToolTip(tip)
        self.import_pdf_button.setToolTip("" if can_report else self.tr("当前角色无此权限"))

    def _clear_import_result(self) -> None:
        """清除外部 PDF 校验提示条。"""
        self._import_verification = None
        self.import_result.clear()
        self.import_open.setVisible(False)
        self.import_card.setVisible(False)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        """离开页面后清除临时外部 PDF 校验结果。"""
        self._clear_import_result()
        super().hideEvent(event)

    # ------------------------------------------------------------------ 打开

    def _open_selected(self) -> None:
        rows = self.table.selected_rows()
        index = self.table.view.currentIndex()
        if rows:
            self._on_activated(rows[0])
        elif index.isValid():
            self._on_activated(index.row())

    def _open_selected_report(self) -> None:
        rows = self.table.selected_rows()
        index = self.table.view.currentIndex()
        row = rows[0] if rows else index.row() if index.isValid() else None
        if row is not None and 0 <= row < len(self._items):
            self.reportRequested.emit(self._items[row].experiment_id)

    def _on_activated(self, row: int) -> None:
        if 0 <= row < len(self._items):
            self.experimentRequested.emit(self._items[row].experiment_id)

    # ------------------------------------------------------------------ 外部 PDF 验签与批量导出

    def import_external_pdf(self) -> None:
        """校验外部 PDF，并显示其签署状态及本库匹配的实验。"""
        if self._session is None:
            return
        filename, _ = QFileDialog.getOpenFileName(
            self, self.tr("验证外部 PDF"), "", self.tr("PDF 文件 (*.pdf)")
        )
        if not filename:
            return
        try:
            result = self._services.reports.verify_imported_file(self._session, Path(filename))
        except Exception as error:
            from gelinspect.ui.labels import describe_error

            self._import_verification = None
            self.import_result.set_role("danger")
            self.import_result.setText(describe_error(error))
            self.import_open.setVisible(False)
            self.import_card.setVisible(True)
            return
        self._import_verification = result
        status = str(result.signature_status)
        status_text = {
            "valid": self.tr("数字签名有效，报告内容和签署记录已匹配。"),
            "invalid": self.tr("数字签名无效，文件不能作为可信报告。"),
            "unsigned": self.tr("PDF 未签名。"),
            "unknown": self.tr("无法识别签名或签署者，请检查文件权限并联系后台检查。"),
            "corrupt": self.tr("PDF 损坏或无法读取，请检查文件权限并联系后台检查。"),
            "external": self.tr("数字签名有效，但不是本系统已知报告。"),
        }.get(status, self.tr("无法确认 PDF 状态，请检查文件权限并联系后台检查。"))
        self.import_result.set_role("ok" if status in ("valid", "external") else "danger")
        self.import_result.setText(status_text)
        self.import_open.setVisible(bool(result.experiment_id and status == "valid"))
        self.import_card.setVisible(True)
        if status == "valid" and result.experiment_id:
            matched = str(result.experiment_id)
            for row, item in enumerate(self._items):
                if item.experiment_id == matched:
                    self.table.view.clearSelection()
                    self.table.view.selectRow(row)
                    self.table.view.scrollTo(self.table.view.model().index(row, 0))
                    break

    def open_imported_match(self) -> None:
        """打开外部 PDF 验签匹配到的实验报告。"""
        result = self._import_verification
        experiment_id = None if result is None else getattr(result, "experiment_id", None)
        if experiment_id:
            self.reportRequested.emit(str(experiment_id))

    def request_batch_export(self) -> None:
        """从列表中选择的实验打开批量导出实验报告对话框（支持已签署和未签署）。"""
        session = self._session
        if session is None:
            return
        selected = self.table.selected_rows()
        if not selected:
            Toast.show_message(self.window(), self.tr("请先选择要导出的实验。"), ToastKind.WARNING)
            return
        selected_items = [self._items[row] for row in selected if 0 <= row < len(self._items)]
        selected_ids = [item.experiment_id for item in selected_items]
        try:
            signed_records = self._services.reports.latest_signed_reports(session, selected_ids)
        except (AuthError, ServiceError) as error:
            text = (
                describe_auth_error(error)
                if isinstance(error, AuthError)
                else describe_service_error(error)
            )
            Toast.show_message(self.window(), text, ToastKind.WARNING)
            return
        signed_by_exp = {
            record.experiment_id: record
            for record in signed_records
            if record.experiment_id is not None
        }
        candidates: list[BatchExportCandidate] = []
        for item in selected_items:
            record = signed_by_exp.get(item.experiment_id)
            candidates.append(
                BatchExportCandidate(
                    target_id=item.experiment_id,
                    experiment_id=item.experiment_id,
                    signed=record is not None,
                    signed_by=record.signed_by if record is not None else item.signed_by,
                    signed_at=record.signed_at if record is not None else item.signed_at,
                )
            )

        def export(ids: Sequence[str], directory: str) -> ExportResult:
            password: str | None = None
            if self._services.exports.encryption_required:
                password = self.export_password_provider(self)
                if password is None:
                    raise ServiceError(
                        "已开启导出加密，必须设置导出密码",
                        ServiceErrorCode.EXPORT_PASSWORD_REQUIRED,
                    )
            return self._services.reports.export_experiment_reports(
                session,
                ids,
                Path(directory),
                language=self._ui_language,
                password=password,
            )

        dialog = BatchExportDialog(candidates, export, parent=self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    # ------------------------------------------------------------------ Excel 导出

    def request_export_selected(self) -> None:
        """选择文件并导出选中试验的逐管结果、特征和复核记录。"""
        if not self.table.selected_rows():
            return
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出所选实验结果"),
            suggested_filename("results"),
            self.tr("Excel 文件 (*.xlsx)"),
        )
        if target:
            self.export_selected_to(Path(target))

    def export_selected_to(self, destination: Path) -> None:
        """把选中试验的结果导出到文件（后台线程）。"""
        session = self._session
        ids = [self._items[row].experiment_id for row in self.table.selected_rows()]
        if session is None or not ids:
            return
        labels = export_labels()
        password, ok = self._export_password()
        if not ok:
            return
        self._start_export(
            lambda: self._services.exports.export_results(
                session, ids, destination, labels, password=password
            )
        )

    def request_export_list(self) -> None:
        """选择文件并导出全部实验记录列表（整列表，不受筛选和分页限制）。"""
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出列表"),
            suggested_filename("history"),
            self.tr("Excel 文件 (*.xlsx)"),
        )
        if target:
            self.export_list_to(Path(target))

    def export_list_to(self, destination: Path) -> None:
        """把整个实验记录列表导出到文件（后台线程，不受筛选和分页限制）。"""
        session = self._session
        if session is None:
            return
        query = ExperimentQuery()
        labels = export_labels()
        password, ok = self._export_password()
        if not ok:
            return
        self._start_export(
            lambda: self._services.exports.export_history(
                session, query, destination, labels, password=password
            )
        )

    def _export_password(self) -> tuple[str | None, bool]:
        if not self._services.exports.encryption_required:
            return None, True
        password = self.export_password_provider(self)
        return password, password is not None

    def _start_export(self, job: Callable[[], ExportSummary]) -> None:
        self._export_busy = True
        self._update_buttons()
        self._runner.submit(job, self._export_done, self._export_failed)

    def _export_done(self, summary: ExportSummary) -> None:
        self._export_busy = False
        text = self.tr("已导出 {rows} 行：{name}").format(rows=summary.rows, name=summary.path.name)
        Toast.show_message(self.window(), text, ToastKind.SUCCESS)
        self._update_buttons()
        self.exportFinished.emit(text)

    def _export_failed(self, error: Exception) -> None:
        from gelinspect.ui.labels import describe_error

        self._export_busy = False
        text = describe_error(error)
        Toast.show_message(self.window(), text, ToastKind.WARNING)
        self._update_buttons()
        self.exportFinished.emit(text)

    # ------------------------------------------------------------------ 文字

    def _columns(self) -> list[Column]:
        return [
            Column("id", self.tr("实验"), mono=True),
            Column("type", self.tr("类型")),
            Column("tubes", self.tr("试管"), mono=True),
            Column("sample_batches", self.tr("样品批号"), mono=True),
            Column("reagent_batches", self.tr("试剂批号"), mono=True),
            Column("state", self.tr("状态")),
            Column("report_state", self.tr("报告状态")),
            Column("operator", self.tr("操作人")),
            Column("created", self.tr("创建时间"), mono=True),
            Column("completed", self.tr("完成时间"), mono=True),
            Column("signed", self.tr("签署时间"), mono=True),
        ]

    def _fill_combos(self) -> None:
        for box, first, entries in (
            (
                self.type_box,
                self.tr("全部类型"),
                [(experiment_type_label(t), t.value) for t in VISIBLE_EXPERIMENT_TYPES],
            ),
            (
                self.state_box,
                self.tr("全部状态"),
                [(experiment_state_label(s), s.value) for s in _HISTORY_STATES],
            ),
        ):
            keep = box.currentData()
            box.blockSignals(True)
            box.clear()
            box.addItem(first, None)
            for text, value in entries:
                box.addItem(text, value)
            box.setCurrentIndex(max(box.findData(keep), 0))
            box.blockSignals(False)

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.title.setText(self.tr("实验记录"))
        self.hint.setText(self.tr("双击一行打开回看；拖动或按住 Ctrl/Shift 可多选导出"))
        self.refresh_button.setText(self.tr("刷新"))
        self.import_pdf_button.setText(self.tr("验证外部 PDF…"))
        self.import_open.setText(self.tr("打开匹配的报告"))
        close_text = self.tr("关闭")
        self.import_close.setAccessibleName(close_text)
        self.import_close.setToolTip(close_text)
        self.batch_export_button.setText(self.tr("导出实验报告"))
        self.open_button.setText(self.tr("打开所选实验"))
        self.open_report_button.setText(self.tr("打开所选报告"))
        self.export_selected_button.setText(self.tr("导出所选列表"))
        self.export_list_button.setText(self.tr("导出列表"))
        self.type_label.setText(self.tr("试验类型"))
        self.start_label.setText(self.tr("开始日期"))
        self.end_label.setText(self.tr("结束日期"))
        self.state_label.setText(self.tr("状态"))
        self.operator_label.setText(self.tr("操作人"))
        self.sample_label.setText(self.tr("样品批号"))
        self.lal_label.setText(self.tr("鲎试剂批号"))
        self.buffer_label.setText(self.tr("检查用水批号"))
        self.endotoxin_label.setText(self.tr("内毒素批号"))
        for box, placeholder in (
            (self.sample_filter, self.tr("全部样品批号")),
            (self.lal_filter, self.tr("全部鲎试剂批号")),
            (self.buffer_filter, self.tr("全部检查用水批号")),
            (self.endotoxin_filter, self.tr("全部内毒素批号")),
        ):
            line_edit = box.lineEdit()
            if line_edit is not None:
                line_edit.setPlaceholderText(placeholder)
        self.search_button.setText(self.tr("查询"))
        self.reset_button.setText(self.tr("重置"))
        self.table.set_columns(self._columns())
        self._fill_combos()
        self._load_operators()
        self._render()
        self.pager.retranslate()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    def shutdown(self) -> None:
        """取消在途后台导出/查询并等待线程池退出。"""
        self._runner.cancel()
        self._runner.wait(5000)
