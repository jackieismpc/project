"""报告中心：实验报告列表、独立报告预览和导出。

页面不碰数据库和文件：预览、签署、验签、导出都走 ``ReportService``，权限由服务层再校验一遍。
预览用 ``QPrintPreviewWidget``，画的是和 PDF 同一套排版（``ReportService.paint``）。

* 单个试验的报告：按当前界面语言预览和签署、签署（再次输入密码）、
  重新验签、打印、导出已签名 PDF。
* 签名用本机自签证书：能防篡改，没有第三方 CA 的法律效力，界面常驻说明。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QHideEvent
from PySide6.QtPrintSupport import QPrintDialog, QPrinter, QPrintPreviewWidget
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsView,
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.permissions import Permission
from gelinspect.interfaces.storage import ExperimentSummary, ReportRecord, StorageBusyError
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.services.export_service import suggested_filename
from gelinspect.services.reporting.renderer import configure_printer
from gelinspect.services.reporting.report_service import (
    ReportPreview,
    SignedReport,
)
from gelinspect.services.reporting.texts import ReportLanguage, report_language_of
from gelinspect.services.reporting.verify import SignatureVerification
from gelinspect.ui.export_labels import export_labels
from gelinspect.ui.labels import (
    describe_storage_busy,
    experiment_state_label,
    experiment_type_label,
)
from gelinspect.ui.pages.export_password import PasswordProvider, ask_export_password
from gelinspect.ui.pages.report_dialogs import InstallCertificateDialog, SignDialog, UnsignDialog
from gelinspect.ui.report_labels import (
    describe_signing_blocks,
    describe_verification,
)
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.icons import IconLoader
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.toast import Toast, ToastKind

_log = logging.getLogger(__name__)

MAX_EXPERIMENTS = 200
"""单个实验快捷下拉框最多列出的试验数。报告中心列表单独全量查询。"""
PANEL_WIDTH = 330
"""右侧操作栏宽度。"""
_LANGUAGE_NAMES = {
    ReportLanguage.ZH_CN: "简体中文",
    ReportLanguage.ZH_TW: "繁體中文",
    ReportLanguage.EN: "English",
}
"""报告语言自己的名字，不翻译。"""


def _stamp(value: datetime | None) -> str:
    return "–" if value is None else value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _short(digest: str | None) -> str:
    return "–" if not digest else f"{digest[:8]}…{digest[-6:]}"


class ReportsPage(QWidget):
    """报告中心页。

    Signals:
        signedExperiment: 签署成功，参数为试验标识（监控页、工作台据此刷新）。
        navigationRequested: 请求跳转到某页面，参数为路由标识。
    """

    signedExperiment = Signal(str)  # noqa: N815
    experimentDataRequested = Signal(str)  # noqa: N815
    navigationRequested = Signal(str)  # noqa: N815
    backRequested = Signal()  # noqa: N815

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
        self._experiments: list[ExperimentSummary] = []
        self._current_experiment_id: str | None = None
        self._preview: ReportPreview | None = None
        self._ui_language = ReportLanguage.ZH_CN
        self._record: ReportRecord | None = None
        self._verification: tuple[SignatureVerification, str, bool] | None = None
        self._loading = False
        self.setProperty("role", "root")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(scroll.Shape.NoFrame)
        # 滚动条常驻：预览按宽度缩放、文字按宽度换行，滚动条时有时无会让布局来回震荡。
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        outer.addWidget(scroll)
        page = QWidget()
        page.setProperty("role", "root")
        scroll.setWidget(page)
        self._column = QVBoxLayout(page)
        self._column.setContentsMargins(24, 20, 24, 28)
        self._column.setSpacing(14)

        self._build_header()
        self._build_empty()
        self._build_content()
        self._column.addStretch(1)
        self.retranslate()
        self._show_empty(True)

    # ------------------------------------------------------------------ 搭建

    def _build_header(self) -> None:
        top = QHBoxLayout()
        top.setSpacing(12)
        self.meta = Label("", "meta", mono=True)
        self.experiment_label = Label("", "lab")
        self.experiment_box = QComboBox()
        self.experiment_box.setMinimumWidth(300)
        self.experiment_box.setMaximumWidth(460)
        self.refresh_button = Button("", ButtonVariant.SECONDARY, icon="rotate-ccw")
        self.back_to_list = Button("", ButtonVariant.SECONDARY)
        self.back_to_list.setVisible(False)
        top.addWidget(self.back_to_list)
        top.addWidget(self.meta)
        top.addStretch(1)
        top.addWidget(self.experiment_label)
        top.addWidget(self.experiment_box)
        top.addWidget(self.refresh_button)
        self.header = QWidget()
        self.header.setLayout(top)
        top.setContentsMargins(0, 0, 0, 0)
        self._column.addWidget(self.header)
        self.experiment_box.currentIndexChanged.connect(self._on_experiment_changed)
        self.refresh_button.clicked.connect(self.refresh)
        self.back_to_list.clicked.connect(self._on_back_to_list)

    def _build_empty(self) -> None:
        self.empty_card = Card()
        icon = Label()
        icon.setPixmap(IconLoader.pixmap("file-text", 36, "ink_muted"))
        self.empty_title = Label("", "val")
        self.empty_hint = Label("", "body")
        self.empty_hint.setWordWrap(True)
        self.empty_button = Button("", ButtonVariant.PRIMARY)
        self.empty_button.clicked.connect(lambda: self.navigationRequested.emit("history"))
        for widget in (icon, self.empty_title, self.empty_hint):
            self.empty_card.body.addWidget(widget)
        self.empty_card.body.addWidget(self.empty_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._column.addWidget(self.empty_card)

    def _build_content(self) -> None:
        self.content = QWidget()
        row = QHBoxLayout(self.content)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        row.addWidget(self._build_desk(), 1)
        row.addWidget(self._build_panel(), 0, Qt.AlignmentFlag.AlignTop)
        self._column.addWidget(self.content)

    def _build_desk(self) -> QWidget:
        self.desk = QFrame()
        self.desk.setProperty("role", "desk")
        layout = QVBoxLayout(self.desk)
        layout.setContentsMargins(14, 14, 14, 10)
        layout.setSpacing(8)
        self._printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        configure_printer(self._printer)
        self.preview_widget = QPrintPreviewWidget(self._printer)
        self.preview_widget.setMinimumWidth(420)
        self.preview_widget.setZoomMode(QPrintPreviewWidget.ZoomMode.FitToWidth)
        # “适应宽度”时滚动条一出现可用宽度就变小，重新适应后又不需要滚动条：来回震荡。
        # 让预览里的滚动条常驻，宽度就固定了。
        for view in self.preview_widget.findChildren(QGraphicsView):
            view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            view.verticalScrollBar().valueChanged.connect(self._update_pager)
        self.preview_widget.setAccessibleName("report-preview")
        self.preview_widget.paintRequested.connect(self._paint_preview)
        self.preview_widget.previewChanged.connect(self._update_pager)
        layout.addWidget(self.preview_widget, 1)
        pager = QHBoxLayout()
        pager.setSpacing(6)
        self.prev_button = Button("", ButtonVariant.SECONDARY)
        self.next_button = Button("", ButtonVariant.SECONDARY)
        self.page_label = Label("", "meta", mono=True)
        self.zoom_out_button = Button("", ButtonVariant.SECONDARY)
        self.zoom_label = Label("", "meta", mono=True)
        self.zoom_in_button = Button("", ButtonVariant.SECONDARY)
        self.fit_width_button = Button("", ButtonVariant.SECONDARY)
        pager.addStretch(1)
        pager.addWidget(self.prev_button)
        pager.addWidget(self.page_label)
        pager.addWidget(self.next_button)
        pager.addSpacing(8)
        pager.addWidget(self.zoom_out_button)
        pager.addWidget(self.zoom_label)
        pager.addWidget(self.zoom_in_button)
        pager.addWidget(self.fit_width_button)
        pager.addStretch(1)
        layout.addLayout(pager)
        self.prev_button.clicked.connect(lambda: self._turn(-1))
        self.next_button.clicked.connect(lambda: self._turn(1))
        self.zoom_out_button.clicked.connect(self._zoom_out)
        self.zoom_in_button.clicked.connect(self._zoom_in)
        self.fit_width_button.clicked.connect(self._fit_width)
        return self.desk

    def _build_panel(self) -> QWidget:
        panel = QWidget()
        panel.setFixedWidth(PANEL_WIDTH)
        column = QVBoxLayout(panel)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)

        # 签名状态
        self.status_card = Card(" ")
        self.status_banner = QFrame()
        self.status_banner.setProperty("role", "banner")
        banner = QHBoxLayout(self.status_banner)
        banner.setContentsMargins(12, 10, 12, 10)
        banner.setSpacing(10)
        self.status_icon = Label()
        self.status_text = Label("", "body")
        self.status_text.setWordWrap(True)
        banner.addWidget(self.status_icon, 0, Qt.AlignmentFlag.AlignTop)
        banner.addWidget(self.status_text, 1)
        self.status_card.body.addWidget(self.status_banner)
        self.reasons_label = Label("", "body")
        self.reasons_label.setWordWrap(True)
        self.reasons_label.setVisible(False)
        self.status_card.body.addWidget(self.reasons_label)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self._kv_labels: dict[str, Label] = {}
        self._kv_values: dict[str, Label] = {}
        for index, key in enumerate(("signer", "signed_at", "certificate", "file", "language")):
            name = Label("", "meta")
            value = Label("", "body", mono=key in {"signed_at", "file"})
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(name, index, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(value, index, 1)
            self._kv_labels[key] = name
            self._kv_values[key] = value
        self.status_card.body.addLayout(grid)
        self.verify_button = Button("", ButtonVariant.SECONDARY, icon="shield-check")
        self.verify_result = Label("", "body")
        self.verify_result.setWordWrap(True)
        self.verify_result.setVisible(False)
        self.cert_hint = Label("", "meta")
        self.cert_hint.setWordWrap(True)
        self.cert_hint.setVisible(False)
        self.status_card.body.addWidget(self.verify_button)
        self.status_card.body.addWidget(self.verify_result)
        self.status_card.body.addWidget(self.cert_hint)
        column.addWidget(self.status_card)

        # 签署和导出
        self.actions_card = Card(" ")
        self.sign_button = Button("", ButtonVariant.PRIMARY, icon="key-round")
        self.configure_signature_button = Button("", ButtonVariant.SECONDARY, icon="pencil")
        self.configure_signature_button.setVisible(False)
        self.unsign_button = Button("", ButtonVariant.DANGER)
        self.sign_hint = Label("", "meta")
        self.sign_hint.setWordWrap(True)
        self.print_button = Button("", ButtonVariant.SECONDARY, icon="printer")
        self.export_button = Button("", ButtonVariant.SECONDARY)
        self.export_cert_button = Button("", ButtonVariant.SECONDARY)
        self.excel_button = Button("", ButtonVariant.SECONDARY)
        self.experiment_data_button = Button("", ButtonVariant.SECONDARY)
        for action_widget in (
            self.sign_button,
            self.configure_signature_button,
            self.unsign_button,
            self.sign_hint,
            self.print_button,
            self.export_button,
            self.export_cert_button,
            self.excel_button,
            self.experiment_data_button,
        ):
            self.actions_card.body.addWidget(action_widget)
        column.addWidget(self.actions_card)

        column.addStretch(1)

        for wrapped in panel.findChildren(Label):
            if wrapped.wordWrap():
                # 自动换行的文字要按宽度算高度，不能被“只取需要的高度”截断。
                wrapped.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.sign_button.clicked.connect(self.request_sign)
        self.configure_signature_button.clicked.connect(self._configure_own_signature)
        self.unsign_button.clicked.connect(self.request_unsign)
        self.verify_button.clicked.connect(self.verify_current)
        self.print_button.clicked.connect(self.request_print)
        self.export_button.clicked.connect(self.export_current)
        self.export_cert_button.clicked.connect(self.install_certificate)
        self.excel_button.clicked.connect(self.export_excel)
        self.experiment_data_button.clicked.connect(self.open_experiment_data)
        return panel

    # ------------------------------------------------------------------ 公开接口

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。

        Args:
            session: 会话。
        """
        self._session = session
        self.refresh()

    def bind_session(self, session: Session | None) -> None:
        """设置会话但不读取报告；用于尚未显示的惰性页面。"""
        self._session = session

    def set_ui_language(self, code: str) -> None:
        """记录当前界面语言，报告操作使用该语言快照。

        Args:
            code: 语言代码（``zh_CN``、``zh_TW`` 或 ``en``）。
        """
        language = report_language_of(code)
        if language != self._ui_language:
            self._ui_language = language
            if self.experiment_id is not None:
                self._reload_preview()

    @property
    def current_preview(self) -> ReportPreview | None:
        """当前预览，没有时为 None。"""
        return self._preview

    @property
    def experiment_id(self) -> str | None:
        """当前显示的实验标识；空状态时为 None。"""
        if self._preview is not None:
            return self._preview.experiment_id
        return self._current_experiment_id

    @property
    def current_record(self) -> ReportRecord | None:
        """当前报告已入库的签署记录。"""
        return self._record

    @property
    def last_verification(self) -> SignatureVerification | None:
        """最近一次验签的结果。"""
        return None if self._verification is None else self._verification[0]

    def refresh(self) -> None:
        """重新读取可出报告的试验，保持当前选择。"""
        keep = self.experiment_id
        self._experiments = []
        if self._session is not None:
            try:
                self._experiments = self._services.reports.report_experiments(
                    self._session, MAX_EXPERIMENTS
                )
            except (AuthError, ServiceError):
                self._experiments = []
        self._loading = True
        try:
            self.experiment_box.clear()
            for item in self._experiments:
                self.experiment_box.addItem(self._item_text(item), item.experiment_id)
        finally:
            self._loading = False
        if not self._experiments:
            self._current_experiment_id = None
            self._preview = None
            self._record = None
            self._show_empty(True)
            return
        self._show_empty(False)
        target = keep or self._experiments[0].experiment_id
        self.open_experiment(target)

    def open_experiment(self, experiment_id: str) -> bool:
        """显示某个试验的报告（试验不在列表里时临时加上，例如还没完成的试验）。

        Args:
            experiment_id: 试验标识。

        Returns:
            成功显示时为 True。
        """
        if self._session is None:
            return False
        self.back_to_list.setVisible(True)
        index = self.experiment_box.findData(experiment_id)
        self._loading = True
        try:
            if index < 0:
                self.experiment_box.insertItem(0, experiment_id, experiment_id)
                index = 0
            self.experiment_box.setCurrentIndex(index)
        finally:
            self._loading = False
        self._current_experiment_id = experiment_id
        self._show_empty(False)
        return self._load_experiment(experiment_id)

    def _on_back_to_list(self) -> None:
        self.backRequested.emit()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        """离开页面后清除临时校验结果。"""
        self.verify_result.clear()
        self.verify_result.setVisible(False)
        super().hideEvent(event)

    def open_experiment_data(self) -> None:
        """请求打开当前报告对应的实验数据。"""
        experiment_id = self.experiment_id
        if experiment_id:
            self.experimentDataRequested.emit(experiment_id)

    # ------------------------------------------------------------------ 读取和显示

    def _item_text(self, item: ExperimentSummary) -> str:
        return (
            f"{item.experiment_id} · {experiment_type_label(item.experiment_type)} · "
            f"{experiment_state_label(item.state)}"
        )

    def _on_experiment_changed(self, index: int) -> None:
        if self._loading or index < 0:
            return
        experiment_id = self.experiment_box.itemData(index)
        if experiment_id:
            self._current_experiment_id = str(experiment_id)
            self._load_experiment(self._current_experiment_id)

    def _load_experiment(self, experiment_id: str) -> bool:
        if self._session is None:
            return False
        self._preview = None
        self._record = None
        self._verification = None
        try:
            self._preview = self._services.reports.preview(
                self._session, experiment_id, self._ui_language
            )
        except (AuthError, ServiceError) as error:
            self.preview_widget.hide()
            self._render()
            self._fail(error)
            return False
        except StorageBusyError:
            self.preview_widget.hide()
            self._render()
            self._toast(describe_storage_busy(), ToastKind.WARNING)
            return False
        self._record = self._preview.record
        self._verification = None
        self._after_preview()
        return True

    def _reload_preview(self) -> None:
        if self.experiment_id is not None:
            self._load_experiment(self.experiment_id)

    def _after_preview(self) -> None:
        self.preview_widget.show()
        self._render()
        self.preview_widget.updatePreview()

    def _paint_preview(self, printer: QPrinter) -> None:
        preview = self._preview
        if preview is None:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._services.reports.paint(self._session, preview, printer)
        except (AuthError, ServiceError) as error:
            self._clear_failed_preview(self._error_text(error))
            self._fail(error)
        except Exception:
            _log.exception("REPORT_PREVIEW_PAINT_FAILED")
            self._clear_failed_preview(self.tr("报告预览暂时无法显示，请点击“刷新预览”重试。"))
        finally:
            QApplication.restoreOverrideCursor()

    def _turn(self, step: int) -> None:
        total = self.preview_widget.pageCount()
        if total < 1:
            return
        page = max(1, min(total, self.preview_widget.currentPage() + step))
        if page != self.preview_widget.currentPage():
            self.preview_widget.setCurrentPage(page)
        self._update_pager()

    def _zoom_in(self) -> None:
        if self.preview_widget.zoomFactor() < 3.0:
            self.preview_widget.zoomIn(1.15)
            if self.preview_widget.zoomFactor() > 3.0:
                self.preview_widget.setZoomFactor(3.0)
        self._update_pager()

    def _zoom_out(self) -> None:
        if self.preview_widget.zoomFactor() > 0.35:
            self.preview_widget.zoomOut(1.15)
            if self.preview_widget.zoomFactor() < 0.35:
                self.preview_widget.setZoomFactor(0.35)
        self._update_pager()

    def _fit_width(self) -> None:
        self.preview_widget.fitToWidth()
        self._update_pager()

    def _update_pager(self) -> None:
        total = self.preview_widget.pageCount()
        current = min(max(1, self.preview_widget.currentPage()), max(1, total))
        has_preview = self._preview is not None and total > 0
        self.page_label.setText(self.tr("第 {page} / {total} 页").format(page=current, total=total))
        self.prev_button.setEnabled(has_preview and current > 1)
        self.next_button.setEnabled(has_preview and current < total)
        self.zoom_label.setText(f"{round(self.preview_widget.zoomFactor() * 100)}%")
        self.zoom_out_button.setEnabled(has_preview)
        self.zoom_in_button.setEnabled(has_preview)
        self.fit_width_button.setEnabled(has_preview)

    def _show_empty(self, empty: bool) -> None:
        self.empty_card.setVisible(empty)
        self.content.setVisible(not empty)
        self.header.setVisible(not empty)
        self.experiment_box.setVisible(not empty)
        self.experiment_label.setVisible(not empty)
        self.refresh_button.setVisible(not empty)
        self.back_to_list.setVisible(not empty)

    # ------------------------------------------------------------------ 渲染右侧状态

    def _can(self, permission: Permission) -> bool:
        return self._session is not None and self._session.can(permission)

    def _render(self) -> None:
        preview = self._preview
        if preview is None:
            self.meta.setText("")
            self.sign_button.setEnabled(False)
            self.configure_signature_button.setVisible(False)
            self.unsign_button.setVisible(False)
            self.print_button.setEnabled(False)
            self.export_button.setEnabled(False)
            self.export_cert_button.setEnabled(self._can(Permission.REPORT_VIEW))
            self.excel_button.setEnabled(False)
            self.experiment_data_button.setEnabled(False)
            self.verify_button.setEnabled(False)
            self.verify_result.setVisible(False)
            self.cert_hint.setVisible(False)
            self.reasons_label.setVisible(False)
            for value in self._kv_values.values():
                value.setText("–")
            self._update_pager()
            return
        section = preview.document.sections[0]
        self.meta.setText(
            f"{section.experiment_id} · {experiment_type_label(section.experiment_type)}"
        )
        self._render_status(preview)
        self._render_actions(preview)
        self.experiment_data_button.setEnabled(bool(preview.experiment_id))
        self._update_pager()

    def _tone(self, tone: str, text: str) -> None:
        self.status_banner.setProperty("tone", tone)
        self.status_banner.style().unpolish(self.status_banner)
        self.status_banner.style().polish(self.status_banner)
        icon, color = {
            "success": ("shield-check", "success"),
            "warning": ("triangle-alert", "warning"),
            "danger": ("triangle-alert", "danger"),
            "info": ("info", "primary"),
        }[tone]
        self.status_icon.setPixmap(IconLoader.pixmap(icon, 22, color))
        self.status_text.setText(text)

    def _render_status(self, preview: ReportPreview) -> None:
        record = self._record
        signed = record is not None
        reasons: list[str] = []
        if signed:
            self._tone("success", self.tr("已签署"))
        elif preview.can_sign:
            text = self.tr("可以签署：全部待复核已处理，实验已完成")
            self._tone("info", text)
        else:
            reasons = describe_signing_blocks(preview.blocks)
            self._tone("warning", self.tr("现在不能签署"))
        self.reasons_label.setText("\n".join(reasons))
        self.reasons_label.setVisible(bool(reasons))
        who = None if record is None else record.signed_by
        if record is not None and record.signed_by is not None:
            who = self._display_name(record.signed_by)
        self._kv_values["signer"].setText(who or "–")
        self._kv_values["signed_at"].setText(_stamp(None if record is None else record.signed_at))
        certificate = self._services.reports.certificate_info(self._session) if signed else None
        if record is not None and record.certificate_sha256:
            subject = certificate[0] if certificate is not None else ""
            self._kv_values["certificate"].setText(
                f"{subject}\n{_short(record.certificate_sha256)}".strip()
            )
        else:
            self._kv_values["certificate"].setText("–")
        self._kv_values["file"].setText(
            "–" if record is None else f"{Path(record.path).name}\n{_short(record.sha256)}"
        )
        self._kv_values["language"].setText(
            "–" if record is None else _LANGUAGE_NAMES[report_language_of(record.language)]
        )
        self.verify_button.setEnabled(signed)
        self.cert_hint.setVisible(signed)
        self._render_verification()

    def _display_name(self, username: str) -> str:
        """签署人显示名：报告预览里已经解析过，直接取。"""
        preview = self._preview
        if preview is not None and preview.document.signed_by is not None:
            return preview.document.signed_by
        if preview is not None:
            for section in preview.document.sections:
                if section.signer_name:
                    return section.signer_name
        return username

    def _render_verification(self) -> None:
        if self._verification is None:
            self.verify_result.setVisible(False)
            return
        result, name, stored = self._verification
        lines = describe_verification(result, stored=stored)
        prefix = "" if stored else f"{name}\n"
        self.verify_result.set_role("ok" if result.ok else "danger")
        self.verify_result.setText(prefix + "\n".join(lines))
        self.verify_result.setVisible(True)

    def _render_actions(self, preview: ReportPreview) -> None:
        can_sign_role = self._can(Permission.EXPERIMENT_SIGN)
        signed = self._record is not None
        from gelinspect.domain.signing import SigningBlocker

        self.sign_button.setEnabled(preview.can_sign and can_sign_role and not signed)
        missing_sig = any(b.blocker is SigningBlocker.SIGNATURE_MISSING for b in preview.blocks)
        self.configure_signature_button.setVisible(not signed and can_sign_role and missing_sig)
        self.unsign_button.setVisible(signed)
        self.unsign_button.setEnabled(signed and can_sign_role)
        if not can_sign_role:
            self.sign_hint.setText(self.tr("当前账号没有报告签署权限，请联系管理员授权。"))
        elif signed:
            self.sign_hint.setText(
                self.tr("已经签署，可以重新验签或导出；如需调整结果，请先取消签署。")
            )
        else:
            self.sign_hint.setText(self.tr("签署需要再次输入密码；签署后结果和复核将被锁定。"))
        self.print_button.setEnabled(
            self._session is not None and self._session.can(Permission.REPORT_PRINT)
        )
        can_export = self._can(Permission.DATA_EXPORT)
        can_view = self._can(Permission.REPORT_VIEW)
        self.export_button.setEnabled(signed and can_export)
        self.export_cert_button.setEnabled(can_view)
        self.export_cert_button.setToolTip("" if can_view else self.tr("当前角色无此权限"))
        self.excel_button.setEnabled(can_export)
        self.excel_button.setToolTip("" if can_export else self.tr("当前角色无此权限"))

    # ------------------------------------------------------------------ 操作

    def request_sign(self) -> None:
        """签署当前报告：弹出对话框，再次输入密码。"""
        preview = self._preview
        session = self._session
        if preview is None or session is None or not preview.can_sign:
            return
        subject = str(preview.experiment_id)
        # Snapshot language before the password dialog; subsequent UI changes
        # cannot silently change this signing operation.
        language = self._ui_language
        outcome: list[SignedReport] = []

        def apply(password: str, comment: str = "") -> None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                outcome.append(
                    self._services.reports.sign(
                        session, str(preview.experiment_id), password, language, comment=comment
                    )
                )
            finally:
                QApplication.restoreOverrideCursor()

        dialog = SignDialog(apply, subject=subject, signer=session.user.display_name, parent=self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or not outcome:
                return
        finally:
            dialog.deleteLater()
        self._toast(
            self.tr("已签署，报告已保存：{name}").format(name=outcome[0].path.name),
            ToastKind.SUCCESS,
        )
        record = outcome[0].record
        if record.experiment_id is not None:
            self._current_experiment_id = record.experiment_id
        self.refresh()
        if record.experiment_id is not None:
            self.signedExperiment.emit(record.experiment_id)

    def request_unsign(self) -> None:
        """取消签署：填写原因并验证登录密码，将报告退回未签署状态。"""
        preview = self._preview
        session = self._session
        if preview is None or session is None or self._record is None:
            return
        subject = str(preview.experiment_id)

        def apply(password: str, reason: str) -> None:
            self._services.reports.unsign(session, subject, password, reason=reason)

        dialog = UnsignDialog(
            apply, subject=subject, operator=session.user.display_name, parent=self
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
        finally:
            dialog.deleteLater()
        self._toast(self.tr("已取消签署，报告退回未签署状态"), ToastKind.SUCCESS)
        self._current_experiment_id = subject
        self.refresh()
        self.signedExperiment.emit(subject)

    def _configure_own_signature(self) -> None:
        session = self._session
        if session is None:
            return
        from gelinspect.ui.pages.signature_dialog import SignatureDialog

        dialog = SignatureDialog(self._services, session, parent=self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted or dialog.changed:
                experiment_id = self._preview.experiment_id if self._preview else None
                self.refresh()
                if experiment_id is not None:
                    self.open_experiment(experiment_id)
        finally:
            dialog.deleteLater()

    def verify_current(self) -> None:
        """重新验签当前报告：签名、证书、是否覆盖整个文件、文件哈希。"""
        record = self._record
        if record is None or self._session is None:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = self._services.reports.verify_report(self._session, record.report_id)
        except (AuthError, ServiceError) as error:
            self._fail(error)
            return
        except StorageBusyError:
            Toast.show_message(self, describe_storage_busy(), ToastKind.WARNING)
            return
        finally:
            QApplication.restoreOverrideCursor()
        self._verification = (result, Path(record.path).name, True)
        self._render_verification()

    def request_print(self) -> None:
        """打印当前报告：弹出系统打印对话框。"""
        if self._preview is None:
            return
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        configure_printer(printer)
        dialog = QPrintDialog(printer, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.print_to(printer)
        finally:
            dialog.deleteLater()

    def print_to(self, printer: QPrinter) -> int:
        """把当前报告画到打印机上，并写打印审计。

        Args:
            printer: 打印机（也可以是输出到 PDF 的 ``QPrinter``）。

        Returns:
            页数；没有可打印的报告时为 0。
        """
        preview = self._preview
        if preview is None or self._session is None:
            return 0
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._services.auth.authorize(self._session, Permission.REPORT_PRINT)
            pages = self._services.reports.paint(self._session, preview, printer)
            self._services.reports.record_print(self._session, preview)
        except (AuthError, ServiceError) as error:
            self._fail(error)
            return 0
        except StorageBusyError:
            Toast.show_message(self, describe_storage_busy(), ToastKind.WARNING)
            return 0
        finally:
            QApplication.restoreOverrideCursor()
        self._toast(self.tr("已发送到打印机（{pages} 页）").format(pages=pages), ToastKind.SUCCESS)
        return pages

    def export_current(self) -> None:
        """把当前已签署的 PDF 另存为一个文件（同一份签名文件）。"""
        record = self._record
        if record is None or self._session is None:
            return
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出已签名 PDF"),
            Path(record.path).name,
            self.tr("PDF 文件 (*.pdf)"),
        )
        if not target:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            written = self._services.reports.export_report_file(
                self._session, record.report_id, Path(target)
            )
        except (AuthError, ServiceError, OSError) as error:
            self._fail(error)
            return
        except StorageBusyError:
            Toast.show_message(self, describe_storage_busy(), ToastKind.WARNING)
            return
        finally:
            QApplication.restoreOverrideCursor()
        self._toast(self.tr("已导出：{name}").format(name=written.name), ToastKind.SUCCESS)

    def install_certificate(self) -> None:
        """打开安装签名证书弹窗：Windows 支持一键安装到本机根证书库，同时支持另存为文件。"""
        session = self._session
        if session is None:
            return
        dialog = InstallCertificateDialog(
            lambda: self._services.reports.install_signing_certificate(session),
            self.export_certificate,
            parent=self,
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def export_certificate(self) -> bool:
        """导出本机签名公钥证书，供其他电脑或阅读器导入信任。"""
        if self._session is None:
            return False
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出签名证书"),
            "凝胶智检系统签名证书.cer",
            self.tr("证书文件 (*.cer *.crt *.pem)"),
        )
        if not target:
            return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._services.reports.export_signing_certificate(self._session, Path(target))
        except (AuthError, ServiceError, OSError) as error:
            self._fail(error)
            return False
        finally:
            QApplication.restoreOverrideCursor()
        self._toast(
            self.tr(
                "签名证书已导出。如需在 WPS / Adobe 中显示“签名有效”，"
                "请在阅读器的“可信证书列表”（或双击安装到本机受信任的根证书颁发机构）"
                "中导入此证书；也可直接在本软件“实验记录 → 验证外部 PDF”中验签。"
            ),
            ToastKind.SUCCESS,
            timeout_ms=8000,
        )
        return True

    def export_excel(self) -> None:
        """选择文件并把当前试验的逐管结果、特征和复核记录导出为 Excel。"""
        experiment_id = self.experiment_id
        if experiment_id is None or self._session is None:
            return
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出实验数据"),
            suggested_filename(f"results-{experiment_id}"),
            self.tr("Excel 文件 (*.xlsx)"),
        )
        if target:
            self.export_excel_to(Path(target))

    def export_excel_to(self, destination: Path) -> bool:
        """把当前试验的结果导出到指定的 Excel 文件。

        Args:
            destination: 目标文件。

        Returns:
            导出成功时为 True。
        """
        experiment_id = self.experiment_id
        if experiment_id is None or self._session is None:
            return False
        password: str | None = None
        if self._services.exports.encryption_required:
            password = self.export_password_provider(self)
            if password is None:
                return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            summary = self._services.exports.export_results(
                self._session, [experiment_id], destination, export_labels(), password=password
            )
        except (AuthError, ServiceError, OSError) as error:
            self._fail(error)
            return False
        finally:
            QApplication.restoreOverrideCursor()
        self._toast(self.tr("已导出：{name}").format(name=summary.path.name), ToastKind.SUCCESS)
        return True

    # ------------------------------------------------------------------ 提示

    def _error_text(self, error: Exception) -> str:
        from gelinspect.ui.labels import describe_error

        return describe_error(error)

    def _clear_failed_preview(self, message: str) -> None:
        """清除失效预览并在原位置说明原因。"""
        self._preview = None
        self._record = None
        self._verification = None
        self.preview_widget.hide()
        self._render()
        self.status_text.setText(message)
        self.status_text.setVisible(True)
        self._update_pager()

    def _fail(self, error: Exception) -> None:
        _log.info("报告中心操作失败：%s", error)
        self._toast(self._error_text(error), ToastKind.WARNING)

    def _toast(self, text: str, kind: ToastKind, *, timeout_ms: int = 3000) -> None:
        Toast.show_message(self.window(), text, kind, timeout_ms=timeout_ms)

    # ------------------------------------------------------------------ 文字

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.experiment_label.setText(self.tr("实验"))
        self.refresh_button.setText(self.tr("刷新"))
        self.back_to_list.setText(self.tr("返回实验记录"))
        self.empty_title.setText(self.tr("还没有可出报告的实验"))
        self.empty_hint.setText(
            self.tr(
                "实验完成并复核后，在这里预览、打印和签署报告。可以先到历史记录里查看已有的实验。"
            )
        )
        self.empty_button.setText(self.tr("打开历史记录"))
        self.status_card.set_title(self.tr("签名状态"))
        for key, text in (
            ("signer", self.tr("签署人")),
            ("signed_at", self.tr("签署时间")),
            ("certificate", self.tr("证书")),
            ("file", self.tr("文件")),
            ("language", self.tr("语言")),
        ):
            self._kv_labels[key].setText(text)
        self.verify_button.setText(self.tr("重新验签"))
        self.cert_hint.setText(
            self.tr(
                "外部阅读器（如 WPS）首次打开需导入一次签名证书，才能显示绿色“签名有效”；"
                "也可直接在本软件内验签。"
            )
        )
        self.cert_hint.setToolTip(
            self.tr(
                "点击下方“安装签名证书…”可一键安装到本机（Windows），"
                "或另存为证书文件在其他电脑导入。"
            )
        )
        self.actions_card.set_title(self.tr("签署和导出"))
        self.sign_button.setText(self.tr("签署并生成 PDF"))
        self.configure_signature_button.setText(self.tr("配置我的电子签名…"))
        self.unsign_button.setText(self.tr("取消签署"))
        self.print_button.setText(self.tr("打印"))
        self.export_button.setText(self.tr("导出已签名 PDF"))
        self.export_cert_button.setText(self.tr("安装签名证书…"))
        self.excel_button.setText(self.tr("导出实验数据"))
        self.experiment_data_button.setText(self.tr("查看实验数据"))
        self.prev_button.setText(self.tr("上一页"))
        self.next_button.setText(self.tr("下一页"))
        self.prev_button.setToolTip(self.tr("上一页"))
        self.next_button.setToolTip(self.tr("下一页"))
        self.prev_button.setAccessibleName(self.tr("上一页"))
        self.next_button.setAccessibleName(self.tr("下一页"))
        self.zoom_out_button.setText(self.tr("缩小"))
        self.zoom_in_button.setText(self.tr("放大"))
        self.fit_width_button.setText(self.tr("适应宽度"))
        self.zoom_out_button.setToolTip(self.tr("缩小"))
        self.zoom_in_button.setToolTip(self.tr("放大"))
        self.fit_width_button.setToolTip(self.tr("适应宽度"))
        self.zoom_out_button.setAccessibleName(self.tr("缩小"))
        self.zoom_in_button.setAccessibleName(self.tr("放大"))
        self.fit_width_button.setAccessibleName(self.tr("适应宽度"))
        for index in range(self.experiment_box.count()):
            experiment_id = self.experiment_box.itemData(index)
            match = next((e for e in self._experiments if e.experiment_id == experiment_id), None)
            if match is not None:
                self.experiment_box.setItemText(index, self._item_text(match))
        self._update_pager()
        if self._preview is not None:
            self._render()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()


__all__ = ["ReportsPage"]
