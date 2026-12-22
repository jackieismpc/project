"""监控页的真实报告预览：按需排版并显示完整分页。"""

from __future__ import annotations

import logging

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtPrintSupport import QPrinter, QPrintPreviewWidget
from PySide6.QtWidgets import QGraphicsView, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget

from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.services.reporting.renderer import configure_printer
from gelinspect.services.reporting.report_service import ReportPreview, ReportService
from gelinspect.services.reporting.texts import ReportLanguage, report_language_of
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
)
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.label import Label

_log = logging.getLogger(__name__)


class MonitorReportPreview(QWidget):
    """使用报告中心同一排版服务显示当前实验，隐藏时不执行排版。"""

    def __init__(self, reports: ReportService, parent: QWidget | None = None) -> None:
        """创建预览，尚未绑定实验。"""
        super().__init__(parent)
        self._reports = reports
        self._session: Session | None = None
        self._experiment_id: str | None = None
        self._language = ReportLanguage.ZH_CN
        self._revision: object = None
        self._active = False
        self._rendering = False
        self._paint_failed = False
        self.current_preview: ReportPreview | None = None
        self._printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        configure_printer(self._printer)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.refresh_button = Button("", parent=self)
        self.message = Label("", "meta")
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.preview_widget = QPrintPreviewWidget(self._printer, self)
        self.preview_widget.setMinimumHeight(240)
        self.preview_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.preview_widget.setViewMode(QPrintPreviewWidget.ViewMode.SinglePageView)
        self.preview_widget.setZoomMode(QPrintPreviewWidget.ZoomMode.FitToWidth)
        # “适应宽度”时滚动条常驻，避免可用宽度变化引起布局来回震荡。
        for view in self.preview_widget.findChildren(QGraphicsView):
            view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            view.verticalScrollBar().valueChanged.connect(self._update_controls)
        self.preview_widget.setAccessibleName("monitor-report-preview")
        self.preview_widget.paintRequested.connect(self._paint)
        self.preview_widget.previewChanged.connect(self._update_controls)
        layout.addWidget(self.preview_widget, 1)
        self.toolbar = QWidget(self)
        toolbar_layout = QHBoxLayout(self.toolbar)
        toolbar_layout.setContentsMargins(0, 0, 0, 0)
        toolbar_layout.setSpacing(6)
        self.prev_button = Button("", ButtonVariant.SECONDARY, parent=self.toolbar)
        self.page_label = Label("", "meta", mono=True)
        self.next_button = Button("", ButtonVariant.SECONDARY, parent=self.toolbar)
        self.zoom_out_button = Button("", ButtonVariant.SECONDARY, parent=self.toolbar)
        self.zoom_label = Label("", "meta", mono=True)
        self.zoom_in_button = Button("", ButtonVariant.SECONDARY, parent=self.toolbar)
        self.fit_width_button = Button("", ButtonVariant.SECONDARY, parent=self.toolbar)
        toolbar_layout.addWidget(self.prev_button)
        toolbar_layout.addWidget(self.page_label)
        toolbar_layout.addWidget(self.next_button)
        toolbar_layout.addSpacing(8)
        toolbar_layout.addWidget(self.zoom_out_button)
        toolbar_layout.addWidget(self.zoom_label)
        toolbar_layout.addWidget(self.zoom_in_button)
        toolbar_layout.addWidget(self.fit_width_button)
        layout.addWidget(self.toolbar, 0, Qt.AlignmentFlag.AlignHCenter)
        self.prev_button.clicked.connect(lambda: self._turn(-1))
        self.next_button.clicked.connect(lambda: self._turn(1))
        self.zoom_out_button.clicked.connect(self._zoom_out)
        self.zoom_in_button.clicked.connect(self._zoom_in)
        self.fit_width_button.clicked.connect(self._fit_width)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self.refresh)
        self.refresh_button.clicked.connect(self.refresh)
        self.retranslate()
        self.clear()

    def clear(self) -> None:
        """清除旧报告显示，取消尚未执行的刷新。"""
        self._timer.stop()
        self.current_preview = None
        self.preview_widget.hide()
        self.toolbar.hide()
        self._set_message("")
        self._update_controls()

    def set_context(
        self,
        session: Session | None,
        experiment_id: str | None,
        revision: object,
    ) -> None:
        """绑定实验及数据版本，变化时立即隐藏过期画面。"""
        if (
            session is not self._session
            or experiment_id != self._experiment_id
            or revision != self._revision
        ):
            self.clear()
            self._session, self._experiment_id, self._revision = session, experiment_id, revision
            if self._active:
                self._timer.start()
        self.refresh_button.setEnabled(session is not None and experiment_id is not None)

    @property
    def language(self) -> ReportLanguage:
        """当前预览语言。"""
        return self._language

    def set_ui_language(self, code: str) -> None:
        """更换预览语言，已签署报告仍由服务选择原签署语言。"""
        language = report_language_of(code)
        if language != self._language:
            self._language = language
            self.clear()
            if self._active:
                self._timer.start()

    def set_active(self, active: bool) -> None:
        """进入报告页签时刷新，离开时取消尚未执行的任务。"""
        self._active = active
        if active:
            self.refresh()
        elif not active:
            self._timer.stop()

    def refresh(self) -> None:
        """重新授权、读取和排版；失败时不展示上一个实验的报告。"""
        self._timer.stop()
        if self._rendering or not self._active:
            return
        self.clear()
        if self._session is None or self._experiment_id is None:
            self._set_message(self.tr("先选择一个实验。"))
            return
        self._rendering = True
        self.refresh_button.setEnabled(False)
        try:
            self.current_preview = self._reports.preview(
                self._session, self._experiment_id, self._language
            )
            self._paint_failed = False
            self.preview_widget.updatePreview()
            if self._paint_failed:
                return
            total = self.preview_widget.pageCount()
            if total < 1:
                raise RuntimeError("report preview returned no pages")
            self.preview_widget.setViewMode(QPrintPreviewWidget.ViewMode.SinglePageView)
            self.preview_widget.setZoomMode(QPrintPreviewWidget.ZoomMode.FitToWidth)
            self.preview_widget.show()
            self.toolbar.show()
            self._update_controls()
        except (AuthError, ServiceError, StorageBusyError) as error:
            _log.warning(
                "REPORT_PREVIEW_LOAD_FAILED experiment=%s code=%s: %s",
                self._experiment_id,
                getattr(error, "code", type(error).__name__),
                error,
                exc_info=True,
            )
            if isinstance(error, AuthError):
                text = describe_auth_error(error)
            elif isinstance(error, ServiceError):
                text = describe_service_error(error)
            else:
                text = describe_storage_busy()
            self.current_preview = None
            self.preview_widget.hide()
            self.toolbar.hide()
            self._set_message(text)
            self._update_controls()
        except Exception:
            _log.exception("REPORT_PREVIEW_LOAD_FAILED experiment=%s", self._experiment_id)
            self._show_failure()
        finally:
            self._rendering = False
            self.refresh_button.setEnabled(True)

    def _paint(self, printer: QPrinter) -> None:
        # 异常不能穿过 Qt 回调边界；失败状态在 updatePreview 返回后由界面处理。
        if self.current_preview is None:
            return
        try:
            self._reports.paint(self._session, self.current_preview, printer)
        except Exception:
            self._paint_failed = True
            _log.exception("REPORT_PREVIEW_PAINT_FAILED experiment=%s", self._experiment_id)
            self._show_failure()

    def _set_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _turn(self, delta: int) -> None:
        total = self.preview_widget.pageCount()
        if total < 1:
            return
        target = max(1, min(total, self.preview_widget.currentPage() + delta))
        if target != self.preview_widget.currentPage():
            self.preview_widget.setCurrentPage(target)
        self._update_controls()

    def _zoom_in(self) -> None:
        if self.preview_widget.zoomFactor() < 3.0:
            self.preview_widget.zoomIn(1.15)
            if self.preview_widget.zoomFactor() > 3.0:
                self.preview_widget.setZoomFactor(3.0)
        self._update_controls()

    def _zoom_out(self) -> None:
        if self.preview_widget.zoomFactor() > 0.35:
            self.preview_widget.zoomOut(1.15)
            if self.preview_widget.zoomFactor() < 0.35:
                self.preview_widget.setZoomFactor(0.35)
        self._update_controls()

    def _fit_width(self) -> None:
        self.preview_widget.fitToWidth()
        self._update_controls()

    def _update_controls(self) -> None:
        total = self.preview_widget.pageCount()
        current = min(max(1, self.preview_widget.currentPage()), max(1, total))
        has_preview = self.current_preview is not None and total > 0
        self.page_label.setText(f"{current} / {total}" if total > 0 else "0 / 0")
        self.prev_button.setEnabled(has_preview and current > 1)
        self.next_button.setEnabled(has_preview and current < total)
        self.zoom_label.setText(f"{round(self.preview_widget.zoomFactor() * 100)}%")
        self.zoom_out_button.setEnabled(has_preview)
        self.zoom_in_button.setEnabled(has_preview)
        self.fit_width_button.setEnabled(has_preview)

    def _show_failure(self) -> None:
        self.current_preview = None
        self.preview_widget.hide()
        self.toolbar.hide()
        self._set_message(self.tr("报告预览暂时无法显示，请点击“刷新预览”重试。"))
        self._update_controls()

    def retranslate(self) -> None:
        """刷新预览操作文字。"""
        self.refresh_button.setText(self.tr("刷新预览"))
        self.prev_button.setText(self.tr("上一页"))
        self.next_button.setText(self.tr("下一页"))
        self.zoom_out_button.setText(self.tr("缩小"))
        self.zoom_in_button.setText(self.tr("放大"))
        self.fit_width_button.setText(self.tr("适应宽度"))
        self.prev_button.setAccessibleName(self.tr("上一页"))
        self.next_button.setAccessibleName(self.tr("下一页"))
        self.zoom_out_button.setAccessibleName(self.tr("缩小"))
        self.zoom_in_button.setAccessibleName(self.tr("放大"))
        self.fit_width_button.setAccessibleName(self.tr("适应宽度"))
        self._update_controls()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """处理界面语言切换。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
