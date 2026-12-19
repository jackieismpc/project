"""审计追踪页：按时间段、操作者、关键字查询，校验哈希链，导出 Excel。

字段与参考软件一致：序号、操作者、时间、权限（操作时的角色）、操作记录。需要 ``audit_view``；
查询、校验和导出都在后台线程执行（10 万条的校验约 0.4 秒，导出更久），界面不冻结，
校验显示进度。**查看审计本身也写审计**（服务层负责）：新开一次查询写一条，往后翻页不重复写。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, time, timedelta
from functools import partial
from pathlib import Path

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, QEvent, Qt, Signal
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.permissions import Permission
from gelinspect.interfaces.storage import (
    AuditChainRebuildRecord,
    AuditRecord,
    ChainFailure,
    ChainType,
    ChainVerification,
    Page,
    PageRequest,
    StorageBusyError,
)
from gelinspect.services.app_services import AppServices
from gelinspect.services.audit_format import format_audit_detail
from gelinspect.services.audit_service import AuditFilter
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.services.export_service import ExportSummary, suggested_filename
from gelinspect.ui.background import BackgroundRunner
from gelinspect.ui.export_labels import export_labels
from gelinspect.ui.labels import (
    audit_action_label,
    describe_error,
    role_label,
)
from gelinspect.ui.pages.export_password import PasswordProvider, ask_export_password
from gelinspect.ui.pages.page_frame import build_page_column, labeled
from gelinspect.ui.pages.wizard_widgets import Banner
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.date_edit import OptionalDateEdit
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.pager import Pager
from gelinspect.ui.widgets.progress_bar import ProgressBar
from gelinspect.ui.widgets.toast import Toast, ToastKind

_log = logging.getLogger(__name__)

PAGE_SIZE = 50
"""每页显示的审计记录数。"""


def _stamp(record: AuditRecord) -> str:
    return record.event.occurred_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")


_CHAIN_FAILURE_MESSAGES: dict[ChainFailure, str] = {
    ChainFailure.HASH_MISMATCH: str(
        QT_TRANSLATE_NOOP("AuditPage", "这条记录的内容与它的哈希不符，内容可能被改动。")
    ),
    ChainFailure.LINK_BROKEN: str(
        QT_TRANSLATE_NOOP("AuditPage", "这条记录与上一条的哈希衔接不上，前一条可能被改动。")
    ),
    ChainFailure.MISSING: str(
        QT_TRANSLATE_NOOP("AuditPage", "序号不连续，这个序号的记录可能被删除。")
    ),
    ChainFailure.HEAD_MISMATCH: str(
        QT_TRANSLATE_NOOP("AuditPage", "链头与最后一条记录不符，末尾的记录可能被删除。")
    ),
    ChainFailure.SEGMENT_MISMATCH: str(
        QT_TRANSLATE_NOOP(
            "AuditPage", "链的类型或切换点与密钥文件的记录不符，审计链可能被降级后整条重算。"
        )
    ),
    ChainFailure.KEY_UNAVAILABLE: str(
        QT_TRANSLATE_NOOP(
            "AuditPage",
            "这一段记录用密钥计算，但密钥不可用（密钥文件丢失，或换了电脑、系统用户），无法校验。",
        )
    ),
}


def _chain_failure_text(failure: ChainFailure | None) -> str:
    if failure is None:
        return ""
    return QCoreApplication.translate("AuditPage", _CHAIN_FAILURE_MESSAGES[failure])


def _verification_failure_summary(result: ChainVerification) -> str:
    where = (
        QCoreApplication.translate("AuditPage", "链头记录缺失")
        if result.first_bad_seq is None
        else QCoreApplication.translate("AuditPage", "第一处异常在序号 {seq}").format(
            seq=result.first_bad_seq
        )
    )
    return f"{where}。{_chain_failure_text(result.failure)}"


class AuditDetailDialog(QDialog):
    """查看单条审计记录完整内容的只读对话框。"""

    def __init__(self, record: AuditRecord, parent: QWidget | None = None) -> None:
        """创建详情对话框。

        Args:
            record: 审计记录。
            parent: 父控件。
        """
        super().__init__(parent)
        self.setWindowTitle(self.tr("审计记录详情"))
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(8)
        role_text = "" if record.event.actor_role is None else role_label(record.event.actor_role)
        fields = (
            (self.tr("序号"), str(record.seq)),
            (self.tr("时间"), _stamp(record)),
            (self.tr("操作者"), record.event.actor),
            (self.tr("权限"), role_text or "–"),
            (self.tr("事件类型"), audit_action_label(record.event.action)),
        )
        for name, value in fields:
            val_label = Label(value, "body")
            val_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(Label(name, "lab"), val_label)
        if record.event.experiment_id:
            exp_label = Label(record.event.experiment_id, "mono")
            exp_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(Label(self.tr("关联实验"), "lab"), exp_label)
        layout.addLayout(form)

        layout.addWidget(Label(self.tr("操作记录"), "lab"))
        self.detail_view = QPlainTextEdit()
        self.detail_view.setReadOnly(True)
        self.detail_view.setMinimumHeight(140)
        self.detail_view.setPlainText(format_audit_detail(record.event))
        layout.addWidget(self.detail_view, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.close_button = Button(self.tr("关闭"), ButtonVariant.PRIMARY)
        self.close_button.clicked.connect(self.accept)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)


class RebuildAuditChainDialog(QDialog):
    """在审计链校验失败后确认原因与账号密码以封存异常段并重建审计链。"""

    def __init__(
        self,
        verification: ChainVerification,
        last_rebuild: AuditChainRebuildRecord | None,
        submit: Callable[[str, str], tuple[AuditChainRebuildRecord, ChainVerification]],
        parent: QWidget | None = None,
    ) -> None:
        """创建重建审计链确认对话框。

        Args:
            verification: 当前未通过的链校验结果。
            last_rebuild: 最近一次历史重建记录，从未重建时为 ``None``。
            submit: 提交回调函数，参数为 ``(reason, password)``。
            parent: 父控件。
        """
        super().__init__(parent)
        self._verification = verification
        self._last_rebuild = last_rebuild
        self._submit = submit
        self._error_factory: Callable[[], str] | None = None
        self.result_pair: tuple[AuditChainRebuildRecord, ChainVerification] | None = None

        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(10)

        self.heading = Label("", "h2")
        layout.addWidget(self.heading)

        self.failure_banner = Banner(closable=False)
        layout.addWidget(self.failure_banner)

        self.history_card = Card()
        self.history_title = Label("", "lab")
        self.history_card.body.addWidget(self.history_title)

        self.no_rebuild_label = Label("", "meta")
        self.no_rebuild_label.setWordWrap(True)
        self.history_card.body.addWidget(self.no_rebuild_label)

        self.last_rebuild_details = QWidget()
        history_form = QFormLayout(self.last_rebuild_details)
        history_form.setContentsMargins(0, 0, 0, 0)
        history_form.setSpacing(6)
        self.last_rebuild_time_title = Label("", "lab")
        self.last_rebuild_actor_title = Label("", "lab")
        self.last_rebuild_reason_title = Label("", "lab")
        self.last_rebuild_time_value = Label("", "body", mono=True)
        self.last_rebuild_actor_value = Label("", "body")
        self.last_rebuild_reason_value = Label("", "body")
        self.last_rebuild_reason_value.setWordWrap(True)
        for label in (
            self.last_rebuild_time_value,
            self.last_rebuild_actor_value,
            self.last_rebuild_reason_value,
        ):
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        history_form.addRow(self.last_rebuild_time_title, self.last_rebuild_time_value)
        history_form.addRow(self.last_rebuild_actor_title, self.last_rebuild_actor_value)
        history_form.addRow(self.last_rebuild_reason_title, self.last_rebuild_reason_value)
        self.history_card.body.addWidget(self.last_rebuild_details)

        if last_rebuild is not None:
            self.no_rebuild_label.setVisible(False)
            self.last_rebuild_details.setVisible(True)
            self.last_rebuild_time_value.setText(
                last_rebuild.rebuilt_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            )
            self.last_rebuild_actor_value.setText(last_rebuild.actor)
            self.last_rebuild_reason_value.setText(last_rebuild.reason)
        else:
            self.no_rebuild_label.setVisible(True)
            self.last_rebuild_details.setVisible(False)
        layout.addWidget(self.history_card)

        self.compliance_note = Label("", "meta")
        self.compliance_note.setWordWrap(True)
        layout.addWidget(self.compliance_note)

        self.reason_label = Label("", "lab")
        self.reason_edit = QPlainTextEdit()
        self.reason_edit.setMinimumHeight(84)
        self.reason_edit.setMaximumHeight(120)
        layout.addWidget(self.reason_label)
        layout.addWidget(self.reason_edit)

        self.password_label = Label("", "lab")
        self.password_edit = QLineEdit()
        self.password_edit.setMinimumHeight(44)
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addWidget(self.password_label)
        layout.addWidget(self.password_edit)

        self.error_label = Label("", "danger")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        self.cancel_button = Button("", ButtonVariant.SECONDARY)
        self.confirm_button = Button("", ButtonVariant.DANGER)
        for button in (self.cancel_button, self.confirm_button):
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.cancel_button.setAutoDefault(False)
        self.confirm_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.reject)
        self.confirm_button.clicked.connect(self.submit)
        self.password_edit.returnPressed.connect(self.submit)
        self.retranslate()

    def submit(self) -> bool:
        """提交重建请求；失败时保留输入并在对话框内显示错误。"""
        self._error_factory = None
        self.error_label.setVisible(False)
        self.error_label.setText("")
        reason = self.reason_edit.toPlainText()
        password = self.password_edit.text()
        self.confirm_button.setEnabled(False)
        accepted = False
        try:
            self.result_pair = self._submit(reason, password)
            accepted = True
        except (ServiceError, AuthError, StorageBusyError) as error:
            self._error_factory = partial(describe_error, error)
            self.error_label.setText(self._error_factory())
            self.error_label.setVisible(True)
            if isinstance(error, AuthError):
                self.password_edit.clear()
                self.password_edit.setFocus()
            else:
                self.reason_edit.setFocus()
            return False
        finally:
            if not accepted:
                self.confirm_button.setEnabled(True)
        self.password_edit.clear()
        self.accept()
        return True

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.setWindowTitle(self.tr("重建审计链"))
        self.heading.setText(self.tr("重建审计链"))
        self.failure_banner.show_message(
            "danger",
            "triangle-alert",
            self.tr("当前审计链校验未通过"),
            _verification_failure_summary(self._verification),
        )
        self.history_title.setText(self.tr("历史重建记录"))
        self.no_rebuild_label.setText(self.tr("此前没有重建记录"))
        self.last_rebuild_time_title.setText(self.tr("上一次重建时间"))
        self.last_rebuild_actor_title.setText(self.tr("操作者"))
        self.last_rebuild_reason_title.setText(self.tr("上一次重建原因"))
        self.compliance_note.setText(
            self.tr(
                "重建不会删除或修改任何历史记录，而是封存当前异常段并启用新密钥从新序号继续记链；"
                "本次操作与原因将永久写入审计日志。"
            )
        )
        self.reason_label.setText(self.tr("重建原因"))
        self.reason_edit.setPlaceholderText(self.tr("请说明重建审计链的具体原因（必填）"))
        self.password_label.setText(self.tr("当前账号密码"))
        self.password_edit.setPlaceholderText(self.tr("请输入当前登录账号的密码以确认"))
        self.cancel_button.setText(self.tr("取消"))
        self.confirm_button.setText(self.tr("确认重建"))
        if self._error_factory is not None:
            self.error_label.setText(self._error_factory())

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()


class AuditPage(QWidget):
    """审计追踪页。

    Signals:
        loaded: 一次查询的结果已显示。
        verified: 一次校验已结束并显示了结果。
        exportFinished: 一次导出结束（成功或失败），参数为提示文字。
    """

    loaded = Signal()
    verified = Signal()
    exportFinished = Signal(str)  # noqa: N815
    _progressed = Signal(int, int, int)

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
        self._records: list[AuditRecord] = []
        self._page = 0
        self._total = 0
        self._loading = False
        self._verifying = False
        self._verify_gen = 0
        self._verify_token: int | None = None
        self._exporting = False
        self._query_token: int | None = None
        self._snapshot_seq: int | None = None
        self._bad_seq: int | None = None
        self._error_text = ""
        self._last_verification: ChainVerification | None = None
        self._running_locked = False
        self._banner_content: Callable[[], tuple[str, str, str, str]] | None = None
        self._runner = BackgroundRunner(self)

        column, _scroll = build_page_column(self)
        top = QHBoxLayout()
        top.setSpacing(12)
        self.title = Label("", "h1")
        self.status = Label("", "meta")
        self.detail_button = Button("", ButtonVariant.SECONDARY, icon="file-text")
        self.verify_button = Button("", ButtonVariant.PRIMARY, icon="shield-check")
        self.rebuild_button = Button("", ButtonVariant.DANGER)
        self.rebuild_button.setVisible(False)
        self.export_button = Button("", ButtonVariant.SECONDARY, icon="copy")
        top.addWidget(self.title)
        top.addWidget(self.status)
        top.addStretch(1)
        top.addWidget(self.detail_button)
        top.addWidget(self.verify_button)
        top.addWidget(self.rebuild_button)
        top.addWidget(self.export_button)
        column.addLayout(top)

        self.filter_card = Card()
        row = QHBoxLayout()
        row.setSpacing(12)
        self.start_label = Label("", "lab")
        self.start_edit = OptionalDateEdit()
        self.end_label = Label("", "lab")
        self.end_edit = OptionalDateEdit()
        self.actor_label = Label("", "lab")
        self.actor_box = QComboBox()
        self.actor_box.setEditable(True)
        self.actor_box.setMinimumHeight(44)
        self.keyword_label = Label("", "lab")
        self.keyword_edit = QLineEdit()
        self.keyword_edit.setMinimumHeight(44)
        for label, field, weight in (
            (self.start_label, self.start_edit, 1),
            (self.end_label, self.end_edit, 1),
            (self.actor_label, self.actor_box, 1),
            (self.keyword_label, self.keyword_edit, 2),
        ):
            row.addLayout(labeled(label, field), weight)
        self.search_button = Button("", ButtonVariant.PRIMARY, icon="search")
        self.reset_button = Button("")
        row.addWidget(self.search_button)
        row.addWidget(self.reset_button)
        row.setAlignment(self.search_button, Qt.AlignmentFlag.AlignBottom)
        row.setAlignment(self.reset_button, Qt.AlignmentFlag.AlignBottom)
        self.filter_card.body.addLayout(row)
        column.addWidget(self.filter_card)

        self.banner = Banner(closable=True)
        self.banner.closed.connect(self._dismiss_banner)
        column.addWidget(self.banner)
        self.progress_card = Card()
        progress_row = QHBoxLayout()
        progress_row.setSpacing(12)
        self.progress_label = Label("", "body")
        self.progress_bar = ProgressBar()
        progress_row.addWidget(self.progress_label)
        progress_row.addWidget(self.progress_bar, 1)
        self.progress_card.body.addLayout(progress_row)
        self.progress_card.setVisible(False)
        column.addWidget(self.progress_card)

        self.card = Card()
        self.table = DataTable(self._columns())
        self.pager = Pager()
        self.card.body.addWidget(self.table, 1)
        self.card.body.addWidget(self.pager)
        column.addWidget(self.card, 1)

        self.search_button.clicked.connect(self.search)
        self.reset_button.clicked.connect(self.reset_filters)
        self.keyword_edit.returnPressed.connect(self.search)
        self.detail_button.clicked.connect(self.open_selected_detail)
        self.verify_button.clicked.connect(self.verify_integrity)
        self.rebuild_button.clicked.connect(self.open_rebuild_dialog)
        self.export_button.clicked.connect(self.request_export)
        self.table.rowActivated.connect(self.open_record_detail)
        self.table.selectionChanged.connect(self._sync_state)
        self.pager.pageRequested.connect(self.load_page)
        self._progressed.connect(self._on_progress)
        self.retranslate()

    # ------------------------------------------------------------------ 属性

    @property
    def loading(self) -> bool:
        """是否有查询在后台进行。"""
        return self._loading

    @property
    def verifying(self) -> bool:
        """是否有校验在后台进行。"""
        return self._verifying

    @property
    def exporting(self) -> bool:
        """是否有导出在后台进行。"""
        return self._exporting

    @property
    def page_index(self) -> int:
        """当前页（从 0 起）。"""
        return self._page

    @property
    def total(self) -> int:
        """满足条件的总条数。"""
        return self._total

    @property
    def records(self) -> list[AuditRecord]:
        """当前页的记录（最新在前）。"""
        return list(self._records)

    @property
    def last_verification(self) -> ChainVerification | None:
        """最近一次校验的结果。"""
        return self._last_verification

    def wait_idle(self, timeout_ms: int = 5000) -> bool:
        """等后台任务跑完（不处理回调），关闭窗口和测试清理用。

        Args:
            timeout_ms: 时限。

        Returns:
            是否已全部结束。
        """
        return self._runner.wait(timeout_ms)

    # ------------------------------------------------------------------ 查询

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。

        Args:
            session: 会话。
        """
        self._session = session
        self.refresh()

    def current_filter(self) -> AuditFilter:
        """按筛选控件生成查询条件。

        Returns:
            查询条件；日期按本地时区，结束日期含当天。
        """
        start_day = self.start_edit.value()
        end_day = self.end_edit.value()
        return AuditFilter(
            start=None if start_day is None else datetime.combine(start_day, time.min).astimezone(),
            end=(
                None
                if end_day is None
                else datetime.combine(end_day + timedelta(days=1), time.min).astimezone()
            ),
            actor=self.actor_box.currentText().strip() or None,
            keyword=self.keyword_edit.text().strip() or None,
            user_only=True,
        )

    def refresh(self) -> None:
        """进入页面时：刷新操作者列表，开始一次新查询（看到此刻之前的全部记录）。"""
        self._load_actors()
        self.start_query()

    def search(self) -> None:
        """按当前条件开始一次新查询：记下此刻的最大序号，从第一页开始。"""
        self.start_query()

    def reset_filters(self) -> None:
        """清空全部条件并重新查询。"""
        self.start_edit.set_value(None)
        self.end_edit.set_value(None)
        self.actor_box.setCurrentIndex(0)
        self.actor_box.setEditText("")
        self.keyword_edit.clear()
        self.start_query()

    def start_query(self) -> None:
        """开始一次新查询：在后台先记下当时的最大序号，再查第一页。

        这次查询的翻页、总数和导出都限定在该序号及以前，所以翻页期间别人写入的审计
        不会让后面的页错位；再点“查询”或“刷新”才会看到新记录。
        """
        self._submit(0, fresh=True)

    def load_page(self, page: int) -> None:
        """翻到某一页，沿用当前这次查询的范围（序号上限）。

        还没有做过查询时当作新查询。

        Args:
            page: 页号（从 0 起）。
        """
        self._submit(page, fresh=self._snapshot_seq is None)

    def _submit(self, page: int, *, fresh: bool) -> None:
        """在后台查询某一页；新的请求让还没返回的旧请求作废。

        Args:
            page: 页号（从 0 起）。
            fresh: 是否新查询：是则先取当前最大序号作为这次查询的范围。
        """
        session = self._session
        if session is None:
            return
        audit_filter = self.current_filter()
        known = self._snapshot_seq
        request = PageRequest(offset=max(page, 0) * PAGE_SIZE, limit=PAGE_SIZE)
        if self._query_token is not None:
            self._runner.cancel(self._query_token)
        self._loading = True
        self._error_text = ""
        self._sync_state()

        def work() -> tuple[int, Page[AuditRecord]]:
            # 范围先于查询确定，总数和记录都在同一个上限内，两条语句之间的新写入看不到。
            audit = self._services.audit
            bound = audit.latest_seq(session) if fresh or known is None else known
            bounded = replace(audit_filter, max_seq=bound)
            return bound, audit.query(session, bounded, request)

        self._query_token = self._runner.submit(
            work,
            lambda outcome: self._on_loaded(
                max(page, 0), outcome[1].items, outcome[1].total, outcome[0]
            ),
            self._on_query_failed,
        )

    def _on_loaded(self, page: int, items: tuple[AuditRecord, ...], total: int, bound: int) -> None:
        self._loading = False
        self._query_token = None
        self._snapshot_seq = bound
        if not items and total > 0 and page > 0:
            self.load_page((total - 1) // PAGE_SIZE)  # 记录变少后落到末页
            return
        self._records, self._total, self._page = list(items), total, page
        self._render()
        self.loaded.emit()

    def _on_query_failed(self, error: Exception) -> None:
        self._loading = False
        self._query_token = None
        self._records, self._total = [], 0
        self._error_text = self._describe(error)
        self._render()
        self.loaded.emit()

    def _load_actors(self) -> None:
        names: list[str] = []
        if self._session is not None:
            try:
                names = self._services.audit.actors(self._session, include_system=False)
            except AuthError:
                names = []
        keep = self.actor_box.currentText()
        self.actor_box.blockSignals(True)
        self.actor_box.clear()
        self.actor_box.addItem("")
        self.actor_box.addItems(names)
        self.actor_box.setEditText(keep)
        self.actor_box.blockSignals(False)

    def _render(self) -> None:
        bad = self._bad_seq
        self.table.set_rows(
            [
                {
                    "seq": r.seq,
                    "actor": r.event.actor,
                    "time": _stamp(r),
                    "role": "" if r.event.actor_role is None else role_label(r.event.actor_role),
                    "action": audit_action_label(r.event.action),
                    "detail": format_audit_detail(r.event),
                    **({"_tone": "danger"} if bad is not None and r.seq == bad else {}),
                }
                for r in self._records
            ]
        )
        active = self.current_filter() != AuditFilter(user_only=True)
        if self._error_text:
            self.table.set_empty_text(self._error_text, "")
        elif active:
            self.table.set_empty_text(
                self.tr("没有符合条件的审计记录"),
                self.tr("调整查询条件，或点“重置”清除条件后再查"),
            )
        else:
            self.table.set_empty_text(self.tr("还没有审计记录"), "")
        self.pager.set_state(page=self._page, total=self._total, page_size=PAGE_SIZE)
        self._sync_state()

    def set_running_locked(self, locked: bool) -> None:
        """实验运行中禁用重建审计链。"""
        if self._running_locked == locked:
            return
        self._running_locked = locked
        self._sync_state()

    def _sync_state(self) -> None:
        self.status.setText(self.tr("正在查询……") if self._loading else "")
        self.detail_button.setEnabled(self.selected_record() is not None)
        self.verify_button.setEnabled(not self._verifying)
        self.search_button.setEnabled(not self._exporting)
        session = self._session
        can_export = session is not None and session.can(Permission.AUDIT_EXPORT)
        self.export_button.setEnabled(can_export and not self._exporting and self._total > 0)
        self.export_button.setToolTip("" if can_export else self.tr("当前角色无此权限"))
        can_rebuild = session is not None and session.can(Permission.AUDIT_REBUILD)
        verification_failed = (
            self._last_verification is not None and not self._last_verification.ok
        )
        show_rebuild = can_rebuild and verification_failed
        self.rebuild_button.setVisible(show_rebuild)
        self.rebuild_button.setEnabled(
            show_rebuild and not self._running_locked and not self._verifying
        )
        self.rebuild_button.setToolTip(
            self.tr("实验运行中不可重建审计链") if self._running_locked else ""
        )

    def selected_record(self) -> AuditRecord | None:
        """当前表格选中的审计记录。"""
        rows = self.table.selected_rows()
        if not rows:
            index = self.table.view.currentIndex()
            rows = [index.row()] if index.isValid() else []
        return self._records[rows[0]] if rows and rows[0] < len(self._records) else None

    def build_detail_dialog(self, record: AuditRecord) -> AuditDetailDialog:
        """构造单条审计记录详情对话框。"""
        return AuditDetailDialog(record, parent=self)

    def open_selected_detail(self) -> None:
        """打开当前选中行的完整审计记录详情对话框。"""
        record = self.selected_record()
        if record is None:
            return
        dialog = self.build_detail_dialog(record)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def open_record_detail(self, row: int) -> None:
        """按行号打开完整审计记录详情对话框。"""
        if 0 <= row < len(self._records):
            dialog = self.build_detail_dialog(self._records[row])
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()

    # ------------------------------------------------------------------ 校验

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        """离开页面时丢弃校验提示，包括仍在执行的校验结果。"""
        self._verify_gen += 1
        if self._verify_token is not None:
            self._runner.cancel(self._verify_token)
            self._verify_token = None
        self._verifying = False
        self._last_verification = None
        self._bad_seq = None
        self._banner_content = None
        self.banner.clear()
        self.progress_card.setVisible(False)
        self._render()
        super().hideEvent(event)

    def verify_integrity(self) -> None:
        """在后台校验整条哈希链，显示进度，结束后用横幅给出结果。"""
        session = self._session
        if session is None or self._verifying:
            return
        self._verify_gen += 1
        gen = self._verify_gen
        self._verifying = True
        self._last_verification = None
        self._bad_seq = None
        self._banner_content = None
        self.banner.clear()
        self.progress_bar.set_value(0.0)
        self.progress_label.setText(self.tr("正在校验完整性……"))
        self.progress_card.setVisible(True)
        self._sync_state()

        def emit_progress(done: int, total: int) -> None:
            with contextlib.suppress(RuntimeError):
                self._progressed.emit(gen, done, total)

        def work() -> ChainVerification:
            return self._services.audit.verify_chain(session, emit_progress)

        self._verify_token = self._runner.submit(
            work,
            lambda result: self._on_verified(gen, result),
            lambda error: self._on_verify_failed(gen, error),
        )

    def _on_progress(self, gen: int, done: int, total: int) -> None:
        if not self._verifying or gen != self._verify_gen:
            return
        self.progress_bar.set_value(done / total if total else 1.0)
        self.progress_label.setText(
            self.tr("正在校验完整性：{done} / {total}").format(done=done, total=total)
        )

    def _on_verified(self, gen: int, result: ChainVerification) -> None:
        if gen != self._verify_gen:
            return
        self._verifying = False
        self._verify_token = None
        self._last_verification = result
        self.progress_card.setVisible(False)
        self._bad_seq = None if result.ok else result.first_bad_seq
        self._banner_content = lambda: self._verification_banner(result)
        self._show_banner()
        self._render()
        self.verified.emit()

    def _verification_banner(self, result: ChainVerification) -> tuple[str, str, str, str]:
        """校验结果横幅的（色调、图标、标题、说明），按当前语言生成。"""
        if result.ok:
            return (
                "success",
                "shield-check",
                self.tr("校验通过：哈希链完好"),
                self.tr("共校验 {count} 条记录，没有发现被改动或删除的记录。").format(
                    count=result.checked
                )
                + self._chain_type_text(result),
            )
        return (
            "danger",
            "triangle-alert",
            self.tr("校验未通过：审计记录可能被改动或删除"),
            _verification_failure_summary(result),
        )

    def _dismiss_banner(self) -> None:
        self._banner_content = None
        self.banner.clear()

    def _show_banner(self) -> None:
        if self._banner_content is None:
            self.banner.clear()
            return
        tone, icon, title, detail = self._banner_content()
        self.banner.show_message(tone, icon, title, detail)

    def _on_verify_failed(self, gen: int, error: Exception) -> None:
        if gen != self._verify_gen:
            return
        self._verifying = False
        self._verify_token = None
        self.progress_card.setVisible(False)
        reason = self._describe(error)
        self._banner_content = lambda: (
            "warning",
            "triangle-alert",
            self.tr("校验没有完成"),
            reason,
        )
        self._show_banner()
        self._sync_state()
        self.verified.emit()

    def _chain_type_text(self, result: ChainVerification) -> str:
        """链类型的说明（接在校验通过的说明后面）。"""
        if result.chain_type is ChainType.HMAC_SHA256:
            return self.tr("全部记录使用密钥（HMAC-SHA256）链接。")
        if result.chain_type is ChainType.MIXED:
            return self.tr(
                "序号 {seq} 之前的旧记录使用 SHA-256，从序号 {seq} 起使用密钥（HMAC-SHA256）。"
            ).format(seq=result.hmac_from_seq)
        return self.tr("记录使用 SHA-256 链接（未启用密钥）。")

    # ------------------------------------------------------------------ 重建

    def build_rebuild_dialog(
        self,
        verification: ChainVerification,
        last_rebuild: AuditChainRebuildRecord | None,
    ) -> RebuildAuditChainDialog:
        """构造重建审计链确认对话框。"""

        def submit(reason: str, password: str) -> tuple[AuditChainRebuildRecord, ChainVerification]:
            return self._services.audit.rebuild_chain(
                self._session, password=password, reason=reason
            )

        return RebuildAuditChainDialog(verification, last_rebuild, submit, parent=self)

    def open_rebuild_dialog(self) -> None:
        """在校验失败后弹出重建审计链对话框，成功则刷新页面并提示。"""
        session = self._session
        verification = self._last_verification
        if session is None or verification is None or verification.ok or self._running_locked:
            return
        try:
            last_rebuild = self._services.audit.latest_rebuild(session)
        except (AuthError, ServiceError, StorageBusyError) as error:
            Toast.show_message(self.window(), self._describe(error), ToastKind.WARNING)
            return
        if last_rebuild is None:
            last_rebuild = verification.last_rebuild
        dialog = self.build_rebuild_dialog(verification, last_rebuild)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.result_pair is None:
                return
            _record, after = dialog.result_pair
        finally:
            dialog.deleteLater()
        self._on_rebuilt(after)

    def _on_rebuilt(self, after: ChainVerification) -> None:
        self._last_verification = after
        self._bad_seq = None if after.ok else after.first_bad_seq
        self._banner_content = lambda: self._verification_banner(after)
        self._show_banner()
        self._render()
        self.start_query()
        Toast.show_message(
            self.window(),
            self.tr("审计链已重建，新段校验通过"),
            ToastKind.SUCCESS,
        )

    # ------------------------------------------------------------------ 导出

    def request_export(self) -> None:
        """选择文件并导出符合当前条件的全部审计记录。"""
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出审计追踪"),
            suggested_filename("audit"),
            self.tr("Excel 文件 (*.xlsx)"),
        )
        if target:
            self.export_to(Path(target))

    def export_to(self, destination: Path) -> None:
        """把符合当前条件的全部审计记录导出到文件（后台线程）。

        Args:
            destination: 目标文件。
        """
        session = self._session
        if session is None or self._exporting:
            return
        audit_filter = self.current_filter()
        if self._snapshot_seq is not None:  # 导出的就是这次查询看到的范围
            audit_filter = replace(audit_filter, max_seq=self._snapshot_seq)
        labels = export_labels()
        password: str | None = None
        if self._services.exports.encryption_required:
            password = self.export_password_provider(self)
            if password is None:
                return
        self._exporting = True
        self._sync_state()

        def job() -> ExportSummary:
            return self._services.exports.export_audit(
                session, audit_filter, destination, labels, password=password
            )

        self._runner.submit(job, self._export_done, self._export_failed)

    def _export_done(self, summary: ExportSummary) -> None:
        self._exporting = False
        text = self.tr("已导出 {rows} 条：{name}").format(rows=summary.rows, name=summary.path.name)
        Toast.show_message(self.window(), text, ToastKind.SUCCESS)
        self._sync_state()
        self.exportFinished.emit(text)

    def _export_failed(self, error: Exception) -> None:
        self._exporting = False
        text = self._describe(error)
        Toast.show_message(self.window(), text, ToastKind.WARNING)
        self._sync_state()
        self.exportFinished.emit(text)

    def _describe(self, error: Exception) -> str:
        return describe_error(error)

    # ------------------------------------------------------------------ 文字

    def _columns(self) -> list[Column]:
        return [
            Column("seq", self.tr("序号"), mono=True),
            Column("actor", self.tr("操作者")),
            Column("time", self.tr("时间"), mono=True),
            Column("role", self.tr("权限")),
            Column("action", self.tr("事件类型")),
            Column("detail", self.tr("操作记录")),
        ]

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.title.setText(self.tr("审计追踪"))
        self.detail_button.setText(self.tr("查看详情"))
        self.verify_button.setText(self.tr("校验完整性"))
        self.rebuild_button.setText(self.tr("重建审计链…"))
        self.export_button.setText(self.tr("导出 Excel…"))
        self.start_label.setText(self.tr("开始日期"))
        self.end_label.setText(self.tr("结束日期"))
        self.actor_label.setText(self.tr("操作者"))
        line_edit = self.actor_box.lineEdit()
        if line_edit is not None:
            line_edit.setPlaceholderText(self.tr("全部操作者"))
        self.keyword_label.setText(self.tr("关键字"))
        self.keyword_edit.setPlaceholderText(self.tr("操作记录或实验编号"))
        self.search_button.setText(self.tr("查询"))
        self.reset_button.setText(self.tr("重置"))
        self.table.set_columns(self._columns())
        self._render()
        self._show_banner()
        self.pager.retranslate()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    def shutdown(self) -> None:
        """取消在途审计查询/校验/导出并等待线程池退出。"""
        self._verify_gen += 1
        self._verify_token = None
        self._verifying = False
        self._runner.cancel()
        self._runner.wait(5000)
