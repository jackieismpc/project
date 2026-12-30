"""试验监控页：数据来自引擎和视频管线。

* 进行中的试验：孔板、倒计时、结果表随引擎事件刷新，实时视频卡显示管线预览帧。
* 已结束的试验（历史回看）：只读，没有停止按钮和实时视频，有回放和结果。

事件很密（每秒十几条倒计时、每管一条孔更新），所以事件只改内存里的状态并请求一次刷新，
刷新由单次定时器合并，孔板和表格最多每 100 ms 重绘一次。预览帧由桥保证只保留最新一帧。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from gelinspect.domain.enums import Interpretation, ReagentKind
from gelinspect.domain.permissions import Permission
from gelinspect.domain.plate import ROW_COUNT, row_label
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.engine_types import (
    AlertCode,
    AlertLevel,
    CaptureStage,
    CaptureStageChanged,
    EngineAlert,
    RowCaptured,
    RowCountdown,
    RowPhase,
    StateChanged,
    TemperatureChanged,
    WellStatus,
    WellUpdated,
)
from gelinspect.services.errors import ServiceError
from gelinspect.services.experiment_service import TubeAssignmentUpdate
from gelinspect.services.monitor_service import ExperimentView
from gelinspect.services.reporting.renderer import configure_printer
from gelinspect.services.video.events import VideoEvent, VideoEventCode, VideoEventLevel
from gelinspect.ui.bridge import EngineBridge
from gelinspect.ui.labels import (
    builtin_name_text,
    describe_alert,
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
    describe_video_event,
    reagent_kind_label,
)
from gelinspect.ui.pages.monitor_format import (
    countdown,
    experiment_title,
    interpretation_state,
    mono_span,
    status_badge,
    well_state,
)
from gelinspect.ui.pages.monitor_images import ImagesTab
from gelinspect.ui.pages.monitor_report import MonitorReportPreview
from gelinspect.ui.pages.replay_dialog import ReplayDialog
from gelinspect.ui.punctuation import join_items
from gelinspect.ui.widgets.alert_stack import AlertStack
from gelinspect.ui.widgets.badge import StatusBadge
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.dialog import ConfirmDialog
from gelinspect.ui.widgets.edit_table import EditColumn, EditTable
from gelinspect.ui.widgets.icons import IconLoader
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.marks import StateCell, WellState
from gelinspect.ui.widgets.plate_grid import PlateGrid, PlateLegend, plate_title
from gelinspect.ui.widgets.replay_player import ReplayPlayer
from gelinspect.ui.widgets.tabs import Tabs
from gelinspect.ui.widgets.toast import Toast, ToastKind
from gelinspect.ui.widgets.video_view import VideoView

_log = logging.getLogger(__name__)

REFRESH_INTERVAL_MS = 100
"""孔板和表格的最短刷新间隔（≤10 Hz）。"""
TAB_DATA, TAB_IMAGES, TAB_REPORT = range(3)

_VIDEO_TONES = {
    VideoEventLevel.INFO: "info",
    VideoEventLevel.WARNING: "warning",
    VideoEventLevel.ERROR: "danger",
}
_ENGINE_TONES = {AlertLevel.INFO: "info", AlertLevel.WARNING: "warning", AlertLevel.ERROR: "danger"}
_RESOLVING = {
    AlertCode.TEMPERATURE_RECOVERED: AlertCode.TEMPERATURE_EXCURSION,
    AlertCode.VIDEO_RECONNECTED: AlertCode.VIDEO_DISCONNECTED,
}
_VIDEO_RESOLVING = {VideoEventCode.RECONNECTED: VideoEventCode.DISCONNECTED}
_VIDEO_HIDDEN = frozenset(
    {
        VideoEventCode.LOW_FPS,
        VideoEventCode.FRAMES_DROPPED,
        VideoEventCode.RECORDING_DROPPED,
        VideoEventCode.PIN_OVERFLOW,
        VideoEventCode.SEGMENT_INTERRUPTED,
        VideoEventCode.FROZEN_FRAME,
        VideoEventCode.OVEREXPOSED,
        VideoEventCode.STREAM_STALLED,
        VideoEventCode.RECONNECTING,
        VideoEventCode.CONSUMER_ERROR,
        VideoEventCode.CALLBACK_ERROR,
        VideoEventCode.STOP_TIMEOUT,
        VideoEventCode.END_OF_STREAM,
    }
)
"""不打扰操作员的视频事件：仅写后台日志，不在界面弹横幅。"""
_SILENT_ENGINE_ALERTS = frozenset(
    {
        AlertCode.ANALYSIS_TIMEOUT,
        AlertCode.VIDEO_QUALITY,
        AlertCode.SEGMENT_INTERRUPTED,
        AlertCode.STORAGE_BUSY,
        AlertCode.WORKER_STUCK,
    }
)
"""实验过程中用户无法干预的瞬态/后台引擎告警：仅写后台日志，不弹横幅。"""


def _clock(value: datetime | None) -> str:
    return "–" if value is None else value.astimezone().strftime("%H:%M:%S")


def _plain(value: float | None) -> str:
    return "" if value is None else f"{value:g}"


class _FixedPromptLabel(Label):
    """固定高度的两行提示标签，屏蔽 wordWrap 触发的 heightForWidth 布局跳变。"""

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return False


class _AdaptiveStackedWidget(QStackedWidget):
    """仅按当前激活页计算尺寸建议，避免不可见的长表格页撑高报告预览页。"""

    def sizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        return current.sizeHint() if current is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        return current.minimumSizeHint() if current is not None else super().minimumSizeHint()


class MonitorPage(QWidget):
    """试验监控页。

    Signals:
        tubeRequested: 请求打开单管详情，参数为试验标识和管号。
        navigationRequested: 请求跳转到某页面，参数为路由标识。
    """

    tubeRequested = Signal(str, int)  # noqa: N815
    navigationRequested = Signal(str)  # noqa: N815
    reportRequested = Signal(str)  # noqa: N815

    def __init__(
        self, services: AppServices, bridge: EngineBridge, parent: QWidget | None = None
    ) -> None:
        """创建页面并连接桥的信号。

        Args:
            services: 界面服务。
            bridge: 引擎事件桥。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session: Session | None = None
        self._view: ExperimentView | None = None
        self._status: dict[int, WellStatus | None] = {}
        self._rows: dict[int, tuple[RowPhase | None, float | None]] = {}
        self._recordings: list[int] = []
        self._selected_video_row: int | None = None
        self._reload_pending = False
        self._dirty = False
        self._countdown_dirty = False
        self._closed = False
        self._editing_data = False
        self._edit_original_names: list[tuple[str, str]] = []
        self._signature: object = None
        self._replay_dialog: ReplayDialog | None = None
        self._angle: float | None = None
        self._capture_stage: CaptureStageChanged | None = None
        self._fps_mark = (time.monotonic(), 0)
        self._fps = 0.0
        self.refresh_count = 0
        """孔板和表格实际重绘的次数（测试用，验证合并刷新）。"""

        self.setProperty("role", "root")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(scroll.Shape.NoFrame)
        self.scroll_area = scroll
        outer.addWidget(scroll)
        page = QWidget()
        page.setProperty("role", "root")
        scroll.setWidget(page)
        self._column = QVBoxLayout(page)
        self._column.setContentsMargins(24, 20, 24, 28)
        self._column.setSpacing(14)

        self._build_empty()
        self._build_header()
        self.alerts = AlertStack()
        self._column.addWidget(self.alerts)
        self._build_facts()
        self.tabs = Tabs(["", "", ""])
        self._column.addWidget(self.tabs)
        self.stack = _AdaptiveStackedWidget()
        self._column.addWidget(self.stack)
        self._build_data_tab()
        self.images_tab = ImagesTab(services.media)
        self.stack.addWidget(self.images_tab)
        self.report_tab = self._build_report_tab()
        self.stack.addWidget(self.report_tab)
        self._column.addStretch(1)
        self._sync_stack_layout(TAB_DATA)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self._flush)

        self.tabs.currentChanged.connect(self._on_tab)
        self.plate.tubeClicked.connect(self._on_tube_clicked)
        self.plate.rowActivated.connect(self._on_row_title_activated)
        self.table.rowActivated.connect(self._on_row_activated)
        self.stop_button.clicked.connect(self.request_stop)
        self.resume_button.clicked.connect(self.request_resume)
        self.retry_button.clicked.connect(self.request_retry)
        self.replay_button.clicked.connect(self.open_replay)
        self.replay_rows.currentIndexChanged.connect(self._on_replay_row)
        self._bridge = bridge
        bridge.wellUpdated.connect(self._on_well)
        bridge.rowCountdown.connect(self._on_countdown)
        bridge.stateChanged.connect(self._on_state)
        bridge.temperatureChanged.connect(self._on_temperature)
        bridge.alertRaised.connect(self._on_alert)
        bridge.videoEvent.connect(self._on_video_event)
        bridge.previewFrame.connect(self._on_preview)
        bridge.rowCaptured.connect(self._on_captured)
        bridge.captureStageChanged.connect(self._on_capture_stage)

        self.retranslate()
        self._show_empty(True)

    # ------------------------------------------------------------------ 搭建

    def _build_empty(self) -> None:
        self.empty_card = Card()
        icon = Label()
        icon.setPixmap(IconLoader.pixmap("video", 36, "ink_muted"))
        self.empty_title = Label("", "val")
        self.empty_hint = Label("", "body")
        self.empty_hint.setWordWrap(True)
        self.empty_history = Button("", ButtonVariant.PRIMARY)
        self.empty_history.clicked.connect(lambda: self.navigationRequested.emit("history"))
        for widget in (icon, self.empty_title, self.empty_hint):
            self.empty_card.body.addWidget(widget)
        self.empty_card.body.addWidget(self.empty_history, 0, Qt.AlignmentFlag.AlignLeft)
        self._column.addWidget(self.empty_card)

    def _build_header(self) -> None:
        self.header = QWidget()
        row = QHBoxLayout(self.header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.back_to_list = Button("", ButtonVariant.SECONDARY)
        self.back_to_list.clicked.connect(lambda: self.navigationRequested.emit("history"))
        self.title = Label("", "h1")
        self.id_label = Label("", "meta", mono=True)
        self.badge = StatusBadge("")
        self.temperature = Label("", "readout", mono=True)
        self.resume_button = Button("", ButtonVariant.PRIMARY, icon="play")
        self.retry_button = Button("", ButtonVariant.SECONDARY, icon="rotate-ccw")
        self.stop_button = Button("", ButtonVariant.DANGER, icon="square")
        for widget in (self.back_to_list, self.title, self.id_label, self.badge):
            row.addWidget(widget)
        row.addStretch(1)
        row.addWidget(self.temperature)
        row.addWidget(self.resume_button)
        row.addWidget(self.retry_button)
        row.addWidget(self.stop_button)
        self._column.addWidget(self.header)
        self.recovery_hint = Label("", "warn")
        self.recovery_hint.setWordWrap(True)
        self.recovery_hint.setVisible(False)
        self._column.addWidget(self.recovery_hint)

    def _build_facts(self) -> None:
        self.facts_card = Card()
        row = QHBoxLayout()
        row.setSpacing(20)
        self._fact_labels: dict[str, Label] = {}
        self._fact_values: dict[str, Label] = {}
        for key, mono in (
            ("lal", True),
            ("endotoxin", True),
            ("water", True),
            ("lambda", True),
            ("operator", False),
            ("started", True),
        ):
            cell = QVBoxLayout()
            cell.setSpacing(2)
            label = Label("", "lab")
            value = Label("", "val", mono=mono)
            cell.addWidget(label)
            cell.addWidget(value)
            row.addLayout(cell, 1)
            self._fact_labels[key] = label
            self._fact_values[key] = value
        self.facts_card.body.addLayout(row)
        self._column.addWidget(self.facts_card)

    def _build_data_tab(self) -> None:
        data = QWidget()
        layout = QVBoxLayout(data)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        work = QHBoxLayout()
        work.setSpacing(14)
        self.plate_card = Card(" ")
        assert self.plate_card.header is not None
        self.plate_card.header.addWidget(PlateLegend())
        self.plate = PlateGrid()
        self.plate_card.body.addWidget(self.plate)
        work.addWidget(self.plate_card, 2)

        self.video_card = Card(" ")
        assert self.video_card.header is not None
        self.video_state = Label("", "meta")
        self.video_card.header.addWidget(self.video_state)
        dark = Card(role="video")
        dark.body.setContentsMargins(10, 10, 10, 8)
        dark.body.setSpacing(6)
        self.video = VideoView(min_height=200, max_height=200)
        dark.body.addWidget(self.video)
        captions = QHBoxLayout()
        self.video_left = Label("", "video-meta", mono=True)
        self.video_right = Label("", "video-meta", mono=True)
        captions.addWidget(self.video_left)
        captions.addStretch(1)
        captions.addWidget(self.video_right)
        dark.body.addLayout(captions)
        self.video_card.body.addWidget(dark)
        self.video_prompt = _FixedPromptLabel("", "val")
        self.video_prompt.setWordWrap(True)
        self.video_prompt.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._sync_video_prompt_height()
        self.video_card.body.addWidget(self.video_prompt)
        self.algo_info = Label("", "meta")
        self.algo_info.setTextFormat(Qt.TextFormat.RichText)
        self.video_card.body.addWidget(self.algo_info)
        self.replay_button = Button("")
        self.video_card.body.addWidget(self.replay_button)
        self.video_card.body.addStretch(1)
        self.live_box = dark

        self.replay_card = Card(" ")
        self.replay_rows = QComboBox()
        self.back_to_live_button = Button("", ButtonVariant.SECONDARY)
        self.back_to_live_button.clicked.connect(self._return_to_live_video)
        assert self.replay_card.header is not None
        self.replay_card.header.addWidget(self.back_to_live_button)
        self.replay_card.header.addWidget(self.replay_rows)
        self.replay_player = ReplayPlayer()
        self.replay_card.body.addWidget(self.replay_player)
        self.replay_empty = Label("", "meta")
        self.replay_empty.setWordWrap(True)
        self.replay_card.body.addWidget(self.replay_empty)
        work.addWidget(self.video_card, 1)
        work.addWidget(self.replay_card, 1)
        layout.addLayout(work)

        self.table_card = Card(" ")
        assert self.table_card.header is not None
        self.edit_data_button = Button("", ButtonVariant.SECONDARY)
        self.cancel_edit_data_button = Button("", ButtonVariant.SECONDARY)
        self.save_edit_data_button = Button("", ButtonVariant.PRIMARY)
        self.edit_data_button.clicked.connect(self.start_edit_data)
        self.cancel_edit_data_button.clicked.connect(self.cancel_edit_data)
        self.save_edit_data_button.clicked.connect(self.save_edit_data)
        self.cancel_edit_data_button.setVisible(False)
        self.save_edit_data_button.setVisible(False)
        self.table_card.header.addWidget(self.edit_data_button)
        self.table_card.header.addWidget(self.cancel_edit_data_button)
        self.table_card.header.addWidget(self.save_edit_data_button)
        self.table = DataTable(self._columns(), fit_content=True)
        self.edit_table = EditTable(self._edit_columns())
        self.edit_table.setVisible(False)
        self.table_card.body.addWidget(self.table)
        self.table_card.body.addWidget(self.edit_table)
        layout.addWidget(self.table_card)
        self.stack.addWidget(data)

    def _build_report_tab(self) -> Card:
        """“报告打印预览”标签：真实分页预览，并可到报告中心处理。"""
        card = Card()
        icon = Label()
        icon.setPixmap(IconLoader.pixmap("file-text", 36, "ink_muted"))
        self.report_headline = Label("", "val")
        self.report_summary = Label("", "body")
        self.report_summary.setWordWrap(True)
        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)
        heading.addWidget(self.report_headline, 1, Qt.AlignmentFlag.AlignVCenter)
        self.report_open = Button("", ButtonVariant.PRIMARY, icon="file-text")
        self.report_open.clicked.connect(self._open_report)
        self.export_pdf_button = Button("", ButtonVariant.SECONDARY, icon="copy")
        self.export_pdf_button.clicked.connect(self.request_export_pdf)
        self.print_button = Button("", ButtonVariant.SECONDARY, icon="printer")
        self.print_button.clicked.connect(self.request_print)
        card.body.addLayout(heading)
        card.body.addWidget(self.report_summary)
        self.report_preview = MonitorReportPreview(self._services.reports)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addWidget(self.report_open)
        actions.addWidget(self.export_pdf_button)
        actions.addWidget(self.print_button)
        actions.addStretch(1)
        actions.addWidget(self.report_preview.toolbar)
        actions.addStretch(1)
        actions.addWidget(self.report_preview.refresh_button)
        card.body.addLayout(actions)
        card.body.addWidget(self.report_preview, 1)
        return card

    def _open_report(self) -> None:
        view = self._view
        if view is not None:
            self.reportRequested.emit(view.experiment_id)

    def request_export_pdf(self) -> Path | None:
        """选择保存位置并将当前实验报告导出为 PDF（无论是否已签署）。"""
        view = self._view
        if view is None or self._session is None:
            return None
        target, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("导出 PDF"),
            f"{view.experiment_id}.pdf",
            self.tr("PDF 文件 (*.pdf)"),
        )
        if not target:
            return None
        return self.export_pdf_to(Path(target))

    def export_pdf_to(self, destination: Path) -> Path | None:
        """将当前实验报告导出到指定 PDF 文件（已签署导出签名原件，未签署按预览渲染）。

        Args:
            destination: 目标 PDF 文件路径。

        Returns:
            成功写出的文件路径；失败或无当前实验时为 None。
        """
        view = self._view
        session = self._session
        if view is None or session is None:
            return None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            written = self._services.reports.export_experiment_pdf(
                session,
                view.experiment_id,
                destination,
                self.report_preview.language,
            )
        except AuthError as error:
            Toast.show_message(self.window(), describe_auth_error(error), ToastKind.WARNING)
            return None
        except ServiceError as error:
            Toast.show_message(self.window(), describe_service_error(error), ToastKind.WARNING)
            return None
        except StorageBusyError:
            Toast.show_message(self.window(), describe_storage_busy(), ToastKind.WARNING)
            return None
        except OSError as error:
            from gelinspect.ui.labels import describe_error

            Toast.show_message(self.window(), describe_error(error), ToastKind.WARNING)
            return None
        finally:
            QApplication.restoreOverrideCursor()
        Toast.show_message(
            self.window(),
            self.tr("已导出：{name}").format(name=written.name),
            ToastKind.SUCCESS,
        )
        return written

    def request_print(self) -> int:
        """弹出系统打印对话框并打印当前预览报告。"""
        if self._view is None or self._session is None:
            return 0
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        configure_printer(printer)
        dialog = QPrintDialog(printer, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return self.print_to(printer)
            return 0
        finally:
            dialog.deleteLater()

    def print_to(self, printer: QPrinter) -> int:
        """将当前预览报告画到打印机上，并记录打印审计。

        Args:
            printer: 打印机（也可以是输出到 PDF 的 ``QPrinter``）。

        Returns:
            打印页数；无当前实验或失败时为 0。
        """
        view = self._view
        session = self._session
        if view is None or session is None:
            return 0
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._services.auth.authorize(session, Permission.REPORT_PRINT)
            preview = self.report_preview.current_preview
            if preview is None:
                preview = self._services.reports.preview(
                    session, view.experiment_id, self.report_preview.language
                )
            pages = self._services.reports.paint(session, preview, printer)
            self._services.reports.record_print(session, preview)
        except AuthError as error:
            Toast.show_message(self.window(), describe_auth_error(error), ToastKind.WARNING)
            return 0
        except ServiceError as error:
            Toast.show_message(self.window(), describe_service_error(error), ToastKind.WARNING)
            return 0
        except StorageBusyError:
            Toast.show_message(self.window(), describe_storage_busy(), ToastKind.WARNING)
            return 0
        finally:
            QApplication.restoreOverrideCursor()
        Toast.show_message(
            self.window(),
            self.tr("已发送到打印机（{pages} 页）").format(pages=pages),
            ToastKind.SUCCESS,
        )
        return pages

    def _render_report_tabs(self) -> None:
        """按当前试验刷新报告预览标签。"""
        view = self._view
        self.report_open.setEnabled(view is not None)
        self.report_preview.set_context(
            self._session,
            view.experiment_id if view is not None else None,
            (view.state, view.tubes) if view is not None else None,
        )
        if view is None:
            self.report_summary.setText(self.tr("先选择一个实验。"))
            return
        if view.state is ExperimentState.SIGNED:
            text = self.tr("这个实验已签署，可以预览、打印、验签和导出已签名的 PDF。")
        elif view.state is ExperimentState.COMPLETED:
            text = self.tr("这个实验已完成，可以预览报告；有签署权限的用户核对后签署。")
        else:
            text = self.tr("这个实验还没有完成，可以先预览报告；完成并复核后才能签署。")
        self.report_summary.setText(text)

    def _columns(self) -> list[Column]:
        return [
            Column("tube", self.tr("试管编号"), mono=True),
            Column("sample", self.tr("样品名称")),
            Column("serial", self.tr("序列号"), mono=True),
            Column("batch", self.tr("批号"), mono=True),
            Column("dilution", self.tr("稀释倍数"), mono=True),
            Column("spike", self.tr("外加内毒素"), mono=True),
            Column("result", self.tr("阴阳性"), kind="state"),
        ]

    def _edit_columns(self) -> list[EditColumn]:
        return [
            EditColumn(self.tr("试管编号"), kind="readonly", mono=True),
            EditColumn(self.tr("样品名称"), kind="text", max_length=128),
            EditColumn(self.tr("序列号"), kind="text", mono=True, placeholder="–", max_length=64),
            EditColumn(self.tr("批号"), kind="text", mono=True, placeholder="–", max_length=64),
            EditColumn(self.tr("稀释倍数"), kind="number", mono=True, placeholder="–"),
            EditColumn(self.tr("外加内毒素"), kind="number", mono=True, placeholder="–"),
            EditColumn(self.tr("阴阳性"), kind="readonly"),
        ]

    # ------------------------------------------------------------------ 打开

    def set_session(self, session: Session | None) -> None:
        """设置当前会话。

        Args:
            session: 会话，退出登录时为 None。
        """
        self._session = session
        self.report_preview.set_context(session, None, None)
        self._render_permissions()

    @property
    def experiment_id(self) -> str | None:
        """正在显示的试验。"""
        return self._view.experiment_id if self._view is not None else None

    @property
    def view_model(self) -> ExperimentView | None:
        """最近一次读到的试验视图。"""
        return self._view

    @property
    def read_only(self) -> bool:
        """是否为只读回看（试验不在运行）。"""
        return self._view is None or not self._view.live

    def open_experiment(self, experiment_id: str | None) -> bool:
        """显示某个试验；None 表示默认的（运行中的，否则最近的）。

        Args:
            experiment_id: 试验标识。

        Returns:
            成功显示时为 True；没有试验或没有权限时显示空状态并返回 False。
        """
        self.close_replay_dialog()
        self.replay_player.unload()
        self._set_editing_data(False)
        self._selected_video_row = None
        self.plate.set_active_row(None)
        try:
            target = experiment_id or self._services.monitor.default_experiment_id(self._session)
            view = (
                None
                if target is None
                else self._services.monitor.view(
                    self._session, target, audit_access=experiment_id is not None
                )
            )
        except (AuthError, ServiceError):
            view = None
        self.alerts.clear()
        self._angle = None
        self._capture_stage = None
        self._signature = None
        self._view = view
        if view is None:
            self.report_preview.set_context(self._session, None, None)
            self._show_empty(True)
            self.images_tab.set_experiment(self._session, None)
            self._render_permissions()
            return False
        self._show_empty(False)
        self._adopt(view)
        self.images_tab.set_experiment(self._session, view.experiment_id)
        if view.live:
            for event in self._services.monitor.recent_video_alerts():
                self._on_video_event(event)
        self.tabs.set_current(TAB_DATA)
        self._sync_stack_layout(TAB_DATA)
        return True

    def reload(self) -> None:
        """重新读取当前试验（复核后、状态变化后）。"""
        if self._view is None or self._editing_data:
            return
        try:
            view = self._services.monitor.view(self._session, self._view.experiment_id)
        except (AuthError, ServiceError):
            return
        self._view = view
        self._adopt(view)
        if self.tabs.current() == TAB_IMAGES:
            self.images_tab.refresh()

    def _adopt(self, view: ExperimentView) -> None:
        self._status = {t.tube_no: t.status for t in view.tubes}
        self._rows = {r.row_index: (r.phase, r.remaining_s) for r in view.rows}
        try:
            self._recordings = sorted(
                self._services.media.recordings(self._session, view.experiment_id)
            )
        except AuthError:
            self._recordings = []
        self._render_header()
        self._render_facts()
        self._render_video()
        self._signature = None
        self._flush()

    def _show_empty(self, empty: bool) -> None:
        self.empty_card.setVisible(empty)
        for widget in (self.header, self.facts_card, self.tabs, self.stack):
            widget.setVisible(not empty)
        if empty:
            self.recovery_hint.setVisible(False)
        self.alerts.setVisible(not empty and bool(self.alerts.active_keys()))

    # ------------------------------------------------------------------ 事件

    def _mine(self, experiment_id: str) -> bool:
        return (
            not self._closed
            and self._view is not None
            and experiment_id == self._view.experiment_id
        )

    def _request_flush(self) -> None:
        self._dirty = True
        if not self._timer.isActive():
            self._timer.start()

    def _on_well(self, event: WellUpdated) -> None:
        if self._mine(event.experiment_id):
            self._status[event.tube_no] = event.status
            self._request_flush()

    def _request_countdown_flush(self) -> None:
        self._countdown_dirty = True
        if not self._timer.isActive():
            self._timer.start()

    def _on_countdown(self, event: RowCountdown) -> None:
        if self._mine(event.experiment_id):
            self._rows[event.row_index] = (event.phase, event.remaining_s)
            self._request_countdown_flush()

    def _on_state(self, event: StateChanged) -> None:
        if self._mine(event.experiment_id):
            self._reload_pending = True
            self._request_flush()

    def _on_temperature(self, event: TemperatureChanged) -> None:
        if self._mine(event.experiment_id) and self._view is not None and self._view.live:
            self.temperature.setText("–– ℃" if event.celsius is None else f"{event.celsius:.1f} ℃")

    def _on_captured(self, event: RowCaptured) -> None:
        if not self._mine(event.experiment_id):
            return
        self._angle = event.flip_angle_deg
        self.images_tab.mark_stale(event.row_index)
        if self.tabs.current() == TAB_IMAGES:
            self.images_tab.refresh()
        self._reload_pending = True
        self._request_flush()

    def _on_alert(self, alert: EngineAlert) -> None:
        if not self._mine(alert.experiment_id):
            return
        if alert.code in _SILENT_ENGINE_ALERTS:
            _log.warning(
                "静默记录运行告警 exp=%s code=%s row=%s msg=%s",
                alert.experiment_id,
                alert.code.value,
                alert.row_index,
                alert.message,
            )
            return
        resolved = _RESOLVING.get(alert.code)
        if resolved is not None:
            self.alerts.clear_key(f"engine:{resolved.value}")
            return
        if alert.code in (AlertCode.STOP_IGNORED,):
            self._reload_pending = True
            self._request_flush()
            return
        text = describe_alert(
            alert.code,
            alert.message,
            alert.row_index,
            closed=alert.level is AlertLevel.INFO,
            reason=alert.reason,
        )
        self.alerts.post(f"engine:{alert.code.value}", _ENGINE_TONES[alert.level], text)
        self.alerts.setVisible(True)

    def _on_video_event(self, event: VideoEvent) -> None:
        if self._closed or self._view is None or not self._view.live:
            return
        if event.code in _VIDEO_HIDDEN:
            if event.active and event.level is not VideoEventLevel.INFO:
                _log.warning(
                    "静默记录视频事件 code=%s level=%s msg=%s",
                    event.code.value,
                    event.level.value,
                    event.message,
                )
            return
        if event.active and event.code in {
            VideoEventCode.DISCONNECTED,
            VideoEventCode.RECONNECT_FAILED,
        }:
            self.video.set_image(None)
            self.video.set_text(describe_video_event(event.code, event.message))
        key = f"video:{event.code.value}"
        resolved = _VIDEO_RESOLVING.get(event.code)
        if resolved is not None:
            self.alerts.clear_key(f"video:{resolved.value}")
            return
        if not event.active:
            self.alerts.clear_key(key)
            return
        if event.level is VideoEventLevel.INFO:
            return
        self.alerts.post(
            key, _VIDEO_TONES[event.level], describe_video_event(event.code, event.message)
        )
        self.alerts.setVisible(True)

    def _on_preview(self, image: QImage) -> None:
        if self._closed or self._view is None or not self._view.live:
            return
        self.video.set_image(image)
        now = time.monotonic()
        mark_time, mark_frames = self._fps_mark
        if now - mark_time >= 1.0:
            shown = self.video.frames_shown
            self._fps = (shown - mark_frames) / (now - mark_time)
            self._fps_mark = (now, shown)
            self._render_video_meta()

    def _on_capture_stage(self, event: CaptureStageChanged) -> None:
        if self._closed or self._view is None or event.experiment_id != self._view.experiment_id:
            return
        self._capture_stage = None if event.stage is CaptureStage.IDLE else event
        self._render_video_meta()

    # ------------------------------------------------------------------ 刷新

    def _flush_countdowns(self, view: ExperimentView) -> None:
        for index in range(1, ROW_COUNT + 1):
            if index not in self._rows:
                self.plate.set_countdown(index, "")
                continue
            phase, remaining = self._rows[index]
            done = all((t.result is not None) for t in view.tubes if t.row_index == index)
            text, active = countdown(phase, remaining, done=done)
            self.plate.set_countdown(index, text, active=active)

    def _flush(self) -> None:
        """合并后的刷新：必要时先重读视图，再重绘孔板和表格。"""
        self._timer.stop()
        if self._editing_data:
            self._dirty = True
            return
        if self._reload_pending:
            self._reload_pending = False
            self.reload_quiet()
        if not self._dirty and self._signature is not None:
            if self._countdown_dirty and self._view is not None:
                self._countdown_dirty = False
                self.refresh_count += 1
                self._flush_countdowns(self._view)
            return
        self._dirty = False
        self._countdown_dirty = False
        view = self._view
        if view is None:
            return
        self.refresh_count += 1
        states: dict[int, WellState] = {
            t.tube_no: well_state(self._status.get(t.tube_no)) for t in view.tubes
        }
        self.plate.set_states(states)
        self.plate.set_reviewed(t.tube_no for t in view.tubes if t.reviewed)
        self.plate.set_pending_machine_states(
            {
                t.tube_no: interpretation_state(t.result.auto_interpretation)
                for t in view.tubes
                if t.needs_review
                and t.result is not None
                and t.result.auto_interpretation
                in (Interpretation.POSITIVE, Interpretation.NEGATIVE)
            }
        )
        self._flush_countdowns(view)
        rows = [
            {
                "tube": t.tube_no,
                "sample": builtin_name_text(t.sample_name),
                "serial": t.serial_no or "",
                "batch": t.batch_no or "",
                "dilution": _plain(t.dilution_factor),
                "spike": _plain(t.spiked_endotoxin),
                "result": StateCell(
                    states[t.tube_no],
                    manual=t.reviewed,
                    pending_review=t.needs_review,
                    machine_state=(
                        interpretation_state(t.result.auto_interpretation)
                        if t.result is not None
                        and t.result.auto_interpretation
                        in (Interpretation.POSITIVE, Interpretation.NEGATIVE)
                        else None
                    ),
                ),
            }
            for t in view.tubes
        ]
        signature = tuple(
            (
                r["tube"],
                r["sample"],
                r["serial"],
                r["batch"],
                r["dilution"],
                r["spike"],
                r["result"],
            )
            for r in rows
        )
        if signature != self._signature:
            self._signature = signature
            self.table.set_rows(rows)
        self._render_header()
        self._render_video_meta()

    def reload_quiet(self) -> None:
        """重读视图但不触发重绘（供 :meth:`_flush` 内部使用）。"""
        if self._view is None:
            return
        try:
            view = self._services.monitor.view(self._session, self._view.experiment_id)
        except (AuthError, ServiceError):
            return
        self._view = view
        self._status = {t.tube_no: t.status for t in view.tubes}
        self._rows = {r.row_index: (r.phase, r.remaining_s) for r in view.rows}
        try:
            self._recordings = sorted(
                self._services.media.recordings(self._session, view.experiment_id)
            )
        except AuthError:
            self._recordings = []
        self._dirty = True
        self._render_facts()
        self._render_video()

    # ------------------------------------------------------------------ 显示

    def _render_header(self) -> None:
        self._render_report_tabs()
        view = self._view
        if view is None:
            return
        self.title.setText(experiment_title(view))
        self.id_label.setText(self.tr("实验 {id}").format(id=view.experiment_id))
        text, tone = status_badge(view)
        self.badge.set_text(text)
        self.badge.set_tone(tone)
        self.temperature.setVisible(view.live)
        if view.live and view.temperature_c is not None and "℃" not in self.temperature.text():
            self.temperature.setText(f"{view.temperature_c:.1f} ℃")
        elif view.live and not self.temperature.text():
            self.temperature.setText("–– ℃")
        self.stop_button.setVisible(view.can_stop)
        self.resume_button.setVisible(view.can_resume)
        self.retry_button.setVisible(bool(view.retry_rows or view.failed_rows))
        self._render_recovery_hint()
        self._render_permissions()

    def _render_permissions(self) -> None:
        allowed = self._session is not None and self._session.can(Permission.EXPERIMENT_STOP)
        self.stop_button.setEnabled(allowed)
        self.stop_button.setToolTip("" if allowed else self.tr("当前角色无此权限"))
        view = self._view
        runnable = self._session is not None and self._session.can(Permission.EXPERIMENT_RUN)
        denied = "" if runnable else self.tr("当前角色无此权限")
        self.resume_button.setEnabled(runnable)
        self.resume_button.setToolTip(denied)
        waiting = view is not None and bool(view.failed_rows) and not view.retry_rows
        self.retry_button.setEnabled(runnable and not waiting)
        self.retry_button.setToolTip(
            denied or (self.tr("全部排读完后才能重试分析") if waiting else "")
        )
        can_export = self._session is not None and self._session.can(Permission.DATA_EXPORT)
        self.export_pdf_button.setEnabled(view is not None and can_export)
        self.export_pdf_button.setToolTip("" if can_export else self.tr("当前角色无此权限"))
        can_print = self._session is not None and self._session.can(Permission.REPORT_PRINT)
        self.print_button.setEnabled(view is not None and can_print)
        self.print_button.setToolTip("" if can_print else self.tr("当前角色无此权限"))
        can_edit_perm = self._session is not None and self._session.can(
            Permission.EXPERIMENT_CREATE
        )
        signed = view is not None and view.state is ExperimentState.SIGNED
        stopped = view is not None and view.state is ExperimentState.STOPPED
        live = view is not None and view.live
        can_edit = view is not None and can_edit_perm and not signed and not stopped and not live
        if self._editing_data and not can_edit:
            self._set_editing_data(False)
        self.edit_data_button.setVisible(view is not None and not self._editing_data)
        self.edit_data_button.setEnabled(can_edit)
        if not can_edit_perm:
            self.edit_data_button.setToolTip(self.tr("当前角色无此权限"))
        elif signed:
            self.edit_data_button.setToolTip(
                self.tr("报告已签署锁定，请先在报告页取消签署后再编辑")
            )
        elif stopped:
            self.edit_data_button.setToolTip(self.tr("实验已停止，不能编辑数据记录"))
        elif live:
            self.edit_data_button.setToolTip(self.tr("实验运行中不能编辑数据记录"))
        else:
            self.edit_data_button.setToolTip("")
        self.cancel_edit_data_button.setVisible(view is not None and self._editing_data)
        self.save_edit_data_button.setVisible(view is not None and self._editing_data)
        self.save_edit_data_button.setEnabled(can_edit)

    def _render_recovery_hint(self) -> None:
        view = self._view
        if view is None:
            return
        hint = ""
        if view.interrupted and view.retry_rows and view.unread_rows:
            hint = self.tr(
                "软件重启过，调度已经丢失，这个实验不能恢复。"
                "第 {rows} 排已抓帧，可以重试分析（不翻转）；"
                "第 {unread} 排错过了读数时间，所以分析后实验仍只能停止。"
            ).format(
                rows=join_items(view.retry_rows),
                unread=join_items(view.unread_rows),
            )
        elif view.interrupted and view.retry_rows:
            hint = self.tr(
                "软件重启过，调度已经丢失，这个实验不能恢复。"
                "全部排都已抓帧：第 {rows} 排可以重试分析（不翻转），"
                "完成后实验照常结束。"
            ).format(rows=join_items(view.retry_rows))
        elif view.interrupted:
            hint = self.tr(
                "软件重启过，调度已经丢失，这个实验不能恢复。没有可以重试分析的排（没有抓帧，或抓帧记录缺少抓帧时间），只能停止实验。"
            )
        elif view.failed_rows and not view.retry_rows:
            hint = self.tr("第 {rows} 排分析失败，原图已保留。全部排读完后可以重试分析。").format(
                rows=join_items(view.failed_rows)
            )
        elif view.can_resume:
            hint = self.tr("实验运行中断，请检查设备与相机连接后点击“恢复实验”或“停止实验”。")
        self.recovery_hint.setText(hint)
        self.recovery_hint.setVisible(bool(hint))

    def _render_facts(self) -> None:
        view = self._view
        if view is None:
            return
        batches = view.reagent_batches
        values = {
            "lal": batches.get(ReagentKind.LAL_REAGENT, "–"),
            "endotoxin": batches.get(ReagentKind.ENDOTOXIN, "–"),
            "water": batches.get(ReagentKind.WATER, "–"),
            "lambda": "–"
            if view.labeled_sensitivity is None
            else f"{view.labeled_sensitivity:g} EU/mL",
            "operator": view.operator_name,
            "started": _clock(view.started_at),
        }
        for key, value in values.items():
            self._fact_values[key].setText(value)

    def _render_video(self) -> None:
        view = self._view
        if view is None:
            return
        live = view.live
        row_playback = self._selected_video_row is not None
        self.video_card.setVisible(live and not row_playback)
        self.replay_card.setVisible(not live or row_playback)
        self.back_to_live_button.setVisible(live)
        self.replay_button.setEnabled(bool(self._recordings))
        if self._recordings:
            self.replay_button.setText(self.tr("回放第 {n} 排").format(n=self._recordings[-1]))
        else:
            self.replay_button.setText(self.tr("回放（还没有录像）"))
        if not live or row_playback:
            current = self._selected_video_row or self.replay_rows.currentData()
            self.replay_rows.blockSignals(True)
            self.replay_rows.clear()
            for row in self._recordings:
                self.replay_rows.addItem(row_label(row), row)
            index = self.replay_rows.findData(current)
            self.replay_rows.setCurrentIndex(index if row_playback else max(0, index))
            self.replay_rows.blockSignals(False)
            self.replay_rows.setVisible(bool(self._recordings))
            missing = row_playback and current not in self._recordings
            self.replay_empty.setVisible(missing or not self._recordings)
            self.replay_player.setVisible(row_playback or bool(self._recordings))
            if missing:
                self.replay_empty.setText(self.tr("这个排没有录像"))
                self.replay_player.show_message(self.tr("这个排没有录像"))
            elif self._recordings and self.replay_player.clip is None:
                self._load_inline(self.replay_rows.currentData(), autoplay=False)
        else:
            if self.video.image() is None:
                self.video.set_text(self.tr("等待视频画面…"))
        self._render_video_meta()

    def _format_capture_stage(self, stage: CaptureStageChanged) -> tuple[str, str, str]:
        row = row_label(stage.row_index)
        rem = f"{stage.remaining_s:.1f}s"
        if stage.stage is CaptureStage.PRE_FLIP:
            prompt = (
                self.tr("{row} · 翻转前原始画面采集中，请保持静止（剩余 {rem}）").format(
                    row=row, rem=rem
                )
                if stage.remaining_s > 0
                else self.tr("{row} · 翻转前原始画面采集中，请保持静止").format(row=row)
            )
            return self.tr("翻转前采集"), f"{row} · " + self.tr("原始静止"), prompt
        if stage.stage is CaptureStage.FLIPPING:
            return (
                self.tr("请翻转"),
                f"{row} · " + self.tr("翻转中"),
                self.tr("{row} · 请立即翻转 180°").format(row=row),
            )
        if stage.stage is CaptureStage.POST_FLIP:
            prompt = (
                self.tr("{row} · 翻转后观察中，请保持静止（剩余 {rem}）").format(row=row, rem=rem)
                if stage.remaining_s > 0
                else self.tr("{row} · 翻转后观察中，请保持静止").format(row=row)
            )
            return self.tr("翻转后采集"), f"{row} · " + self.tr("翻转后静止"), prompt
        if stage.stage is CaptureStage.RESTORING:
            return (
                self.tr("复位中"),
                f"{row} · " + self.tr("复位中"),
                self.tr("{row} · 正在复位，请稍候").format(row=row),
            )
        if stage.stage is CaptureStage.SWITCHING:
            if stage.next_row_index is not None:
                next_row = row_label(stage.next_row_index)
                prompt = self.tr("{row} 采集完成 · 请更换为 {next_row}（缓冲倒计时 {rem}）").format(
                    row=row, next_row=next_row, rem=rem
                )
                left = f"{row} → {next_row} · " + self.tr("换排缓冲")
            else:
                prompt = self.tr("{row} 采集完成 · 排间缓冲（剩余 {rem}）").format(row=row, rem=rem)
                left = f"{row} · " + self.tr("换排缓冲")
            return self.tr("换排缓冲中"), left, prompt
        return self.tr("孵育中"), self.tr("待机"), ""

    def _render_video_meta(self) -> None:
        view = self._view
        if view is None or not view.live:
            self.video_prompt.setText("")
            return
        prompt = ""
        stage = self._capture_stage
        if stage is not None and stage.experiment_id == view.experiment_id:
            state, left, prompt = self._format_capture_stage(stage)
        else:
            active = next(
                (r for r in view.rows if r.phase in (RowPhase.READING, RowPhase.ANALYZING)), None
            )
            if active is not None and active.phase is RowPhase.READING:
                state, left = (
                    self.tr("翻转录制中"),
                    f"{row_label(active.row_index)} · " + self.tr("翻转中"),
                )
            elif active is not None:
                state, left = (
                    self.tr("算法判读中"),
                    f"{row_label(active.row_index)} · " + self.tr("翻转后"),
                )
            else:
                state, left = self.tr("孵育中"), self.tr("待机")
        self.video_state.setText(state)
        self.video_left.setText(left)
        self.video_prompt.setText(prompt)
        info = self._services.monitor.video_info()
        if info is None:
            right = ""
        else:
            fps = f"{self._fps:.0f}" if self._fps else (f"{info.fps:g}" if info.fps else "–")
            right = f"{info.width}×{info.height} · {fps} fps"
        self.video_right.setText(right)
        elapsed = "–" if view.last_elapsed_ms is None else f"{view.last_elapsed_ms / 1000:.1f} s"
        angle_value = self._angle if self._angle is not None else view.last_flip_angle_deg
        angle = "–" if angle_value is None else f"{angle_value:.1f}°"
        self.algo_info.setText(
            self.tr("算法判读 {elapsed} · 翻转角度 {angle}").format(
                elapsed=mono_span(elapsed), angle=mono_span(angle)
            )
        )

    # ------------------------------------------------------------------ 操作

    def _sync_video_prompt_height(self) -> None:
        """为翻转提示预留固定两行高度，避免运行过程中实时视频与孔板卡片突然跳变。"""
        line_height = self.video_prompt.fontMetrics().lineSpacing()
        self.video_prompt.setFixedHeight(max(42, line_height * 2 + 4))

    def _sync_stack_layout(self, index: int) -> None:
        """仅让当前激活标签参与高度计算；报告预览页填满视口，避免双滚动条。"""
        self.stack.setCurrentIndex(index)
        is_report = index == TAB_REPORT
        for tab_idx in range(self.stack.count()):
            widget = self.stack.widget(tab_idx)
            if widget is None:
                continue
            if tab_idx == index:
                v_policy = (
                    QSizePolicy.Policy.Expanding if is_report else QSizePolicy.Policy.Preferred
                )
                widget.setSizePolicy(QSizePolicy.Policy.Expanding, v_policy)
            else:
                widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        stack_idx = self._column.indexOf(self.stack)
        if stack_idx >= 0:
            self._column.setStretch(stack_idx, 1 if is_report else 0)
            self._column.setStretch(self._column.count() - 1, 0 if is_report else 1)
        if is_report:
            self.scroll_area.verticalScrollBar().setValue(0)
            self._fit_report_height()
        else:
            self.stack.setMinimumHeight(0)
            self.stack.setMaximumHeight(16777215)
        self.stack.updateGeometry()
        page_widget = self.scroll_area.widget()
        if page_widget is not None:
            page_widget.updateGeometry()

    def _fit_report_height(self) -> None:
        """在报告打印预览标签下将堆叠区限制在当前视口剩余高度内，避免外层滚动条叠加。"""
        if self.stack.currentIndex() != TAB_REPORT:
            return
        viewport_h = self.scroll_area.viewport().height()
        page_widget = self.scroll_area.widget()
        if viewport_h <= 0 or page_widget is None:
            return
        margins = self._column.contentsMargins()
        spacing = self._column.spacing()
        used = margins.top() + margins.bottom()
        for widget in (self.header, self.recovery_hint, self.alerts, self.facts_card, self.tabs):
            if widget.isVisibleTo(page_widget):
                used += max(widget.height(), widget.sizeHint().height()) + spacing
        target = max(340, viewport_h - used)
        self.stack.setFixedHeight(target)

    def _on_tab(self, index: int) -> None:
        self._sync_stack_layout(index)
        self.report_preview.set_active(index == TAB_REPORT)
        if index == TAB_IMAGES:
            self.images_tab.refresh()

    def _on_tube_clicked(self, tube_no: int) -> None:
        view = self._view
        if view is not None and view.tube(tube_no) is not None:
            self.tubeRequested.emit(view.experiment_id, tube_no)

    def _on_row_activated(self, row: int) -> None:
        view = self._view
        if view is not None and 0 <= row < len(view.tubes):
            self.tubeRequested.emit(view.experiment_id, view.tubes[row].tube_no)

    def _return_to_live_video(self) -> None:
        self._selected_video_row = None
        self.replay_player.unload()
        self.plate.set_active_row(None)
        self._render_video()

    def _on_row_title_activated(self, row_index: int) -> None:
        """选择整排并播放对应录像；再次点击同一排时退回实时视频或取消选中。"""
        if self._selected_video_row == row_index:
            self._return_to_live_video()
            return
        self._selected_video_row = row_index
        self.plate.set_active_row(row_index)
        recordings = set(self._recordings)
        if row_index not in recordings:
            self.replay_player.show_message(self.tr("这个排没有录像"))
            self.replay_empty.setText(self.tr("这个排没有录像"))
            self.replay_empty.setVisible(True)
        else:
            self.replay_rows.blockSignals(True)
            self.replay_rows.setCurrentIndex(self.replay_rows.findData(row_index))
            self.replay_rows.blockSignals(False)
            self._load_inline(row_index, autoplay=True)
        self._render_video()

    def focus_tube(self, tube_no: int) -> None:
        """返回监控页时重新选中原管位。"""
        self.plate.set_current_tube(tube_no)
        row = (
            next(
                (index for index, tube in enumerate(self._view.tubes) if tube.tube_no == tube_no),
                None,
            )
            if self._view is not None
            else None
        )
        if row is not None:
            self.table.view.selectRow(row)

    def _set_editing_data(self, editing: bool) -> None:
        self._editing_data = editing
        if not editing:
            self._edit_original_names.clear()
        self.table.setVisible(not editing)
        self.edit_table.setVisible(editing)
        self._render_permissions()

    def is_dirty(self) -> bool:
        """是否有未保存的实验数据记录编辑。

        Returns:
            处于编辑模式时为 True。
        """
        return self._editing_data

    def confirm_leave(self) -> bool:
        """离开监控页前确认：正在编辑数据记录时询问是否放弃修改。

        Returns:
            可以离开时为 True。
        """
        if not self._editing_data:
            return True
        confirmed = ConfirmDialog.ask(
            self,
            self.tr("放弃未保存的编辑？"),
            self.tr("实验数据记录修改还没有保存，离开后会丢失。"),
            confirm_text=self.tr("放弃并离开"),
            cancel_text=self.tr("留在本页"),
            danger=True,
        )
        if confirmed:
            self.cancel_edit_data()
        return confirmed

    def start_edit_data(self) -> bool:
        """进入实验数据记录编辑模式。"""
        view = self._view
        if (
            view is None
            or view.live
            or view.state in (ExperimentState.SIGNED, ExperimentState.STOPPED)
        ):
            return False
        states = {t.tube_no: well_state(self._status.get(t.tube_no, t.status)) for t in view.tubes}
        rows: list[list[str]] = []
        original_names: list[tuple[str, str]] = []
        for t in view.tubes:
            cell = StateCell(
                states[t.tube_no],
                manual=t.reviewed,
                pending_review=t.needs_review,
                machine_state=(
                    interpretation_state(t.result.auto_interpretation)
                    if t.result is not None
                    and t.result.auto_interpretation
                    in (Interpretation.POSITIVE, Interpretation.NEGATIVE)
                    else None
                ),
            )
            displayed_name = builtin_name_text(t.sample_name)
            original_names.append((t.sample_name, displayed_name))
            rows.append(
                [
                    str(t.tube_no),
                    displayed_name,
                    t.serial_no or "",
                    t.batch_no or "",
                    _plain(t.dilution_factor),
                    _plain(t.spiked_endotoxin),
                    cell.label,
                ]
            )
        self._edit_original_names = original_names
        self.edit_table.set_rows(rows)
        header_h = max(36, self.edit_table.horizontalHeader().height())
        row_h = self.edit_table.verticalHeader().defaultSectionSize()
        self.edit_table.setFixedHeight(header_h + len(rows) * row_h + 4)
        self._set_editing_data(True)
        return True

    def cancel_edit_data(self) -> None:
        """取消实验数据记录编辑。"""
        self._set_editing_data(False)

    def save_edit_data(self) -> bool:
        """保存实验数据记录修改并同步刷新页面与报告预览。"""
        view = self._view
        if view is None or not self._editing_data:
            return False
        self.edit_table.commit_editor()
        updates: list[TubeAssignmentUpdate] = []
        for row_idx, tube in enumerate(view.tubes):
            edited_name = self.edit_table.cell_text(row_idx, 1).strip()
            if row_idx < len(self._edit_original_names):
                raw_name, displayed_name = self._edit_original_names[row_idx]
                sample_name = raw_name if edited_name == displayed_name else edited_name
            else:
                sample_name = edited_name
            if not sample_name:
                Toast.show_message(
                    self,
                    self.tr("{no} 号管样品名称不能为空").format(no=tube.tube_no),
                    ToastKind.WARNING,
                )
                return False
            serial_no = self.edit_table.cell_text(row_idx, 2).strip() or None
            batch_no = self.edit_table.cell_text(row_idx, 3).strip() or None
            dilution_raw = self.edit_table.cell_text(row_idx, 4).strip()
            spike_raw = self.edit_table.cell_text(row_idx, 5).strip()
            try:
                dilution = float(dilution_raw) if dilution_raw else None
            except ValueError:
                Toast.show_message(
                    self,
                    self.tr("{no} 号管稀释倍数必须是数字").format(no=tube.tube_no),
                    ToastKind.WARNING,
                )
                return False
            try:
                spike = float(spike_raw) if spike_raw else None
            except ValueError:
                Toast.show_message(
                    self,
                    self.tr("{no} 号管外加内毒素必须是数字").format(no=tube.tube_no),
                    ToastKind.WARNING,
                )
                return False
            updates.append(
                TubeAssignmentUpdate(
                    tube_no=tube.tube_no,
                    sample_name=sample_name,
                    serial_no=serial_no,
                    batch_no=batch_no,
                    dilution_factor=dilution,
                    spiked_endotoxin=spike,
                )
            )
        try:
            changed = self._services.experiments.update_assignments(
                self._session, view.experiment_id, updates
            )
        except AuthError as error:
            Toast.show_message(self, describe_auth_error(error), ToastKind.WARNING)
            return False
        except ServiceError as error:
            Toast.show_message(self, describe_service_error(error), ToastKind.WARNING)
            return False
        except StorageBusyError:
            Toast.show_message(self, describe_storage_busy(), ToastKind.WARNING)
            return False
        self._set_editing_data(False)
        self._signature = None
        self.reload_quiet()
        self._flush()
        Toast.show_message(
            self,
            self.tr("已保存 {n} 管实验数据，报告已同步更新").format(n=changed)
            if changed
            else self.tr("实验数据未发生变化"),
            ToastKind.SUCCESS if changed else ToastKind.INFO,
        )
        return True

    def request_stop(self) -> bool:
        """弹出确认框，确认后停止试验。

        Returns:
            已提交停止请求时为 True。
        """
        view = self._view
        if view is None or not view.can_stop:
            return False
        confirmed = ConfirmDialog.ask(
            self,
            self.tr("停止实验？"),
            self.tr(
                "停止后实验 {id} 不能继续，还没读数的排会错过读数时间；"
                "已经翻转的排会复位。确定要停止吗？"
            ).format(id=view.experiment_id),
            confirm_text=self.tr("停止实验"),
            cancel_text=self.tr("继续实验"),
            danger=True,
        )
        if not confirmed:
            return False
        try:
            self._services.monitor.stop(self._session, view.experiment_id, "用户在试验监控页停止")
        except AuthError as error:
            Toast.show_message(self, describe_auth_error(error), ToastKind.WARNING)
            return False
        except ServiceError as error:
            Toast.show_message(self, describe_service_error(error), ToastKind.WARNING)
            return False
        except StorageBusyError:
            Toast.show_message(self, describe_storage_busy(), ToastKind.WARNING)
            return False
        self.stop_button.setEnabled(False)
        Toast.show_message(self, self.tr("已请求停止，正在收尾"), ToastKind.INFO)
        return True

    def request_resume(self) -> bool:
        """弹出确认框，确认后恢复异常的试验。

        读数失败的排会重新翻转，翻动过的凝胶状态可能已变（PLAN 第 7 节第 15 项），所以必须由人确认。
        恢复条件不满足时引擎发告警，显示在横幅里，试验保持异常。

        Returns:
            已提交恢复请求时为 True。
        """
        view = self._view
        if view is None or not view.can_resume:
            return False
        confirmed = ConfirmDialog.ask(
            self,
            self.tr("恢复实验？"),
            self.tr(
                "恢复前请确认设备和温度已正常。读数失败的排会重新翻转，翻动过的凝胶状态可能已变；"
                "分析失败的排用保留的原图重试。确定要恢复吗？"
            ),
            confirm_text=self.tr("恢复实验"),
            cancel_text=self.tr("暂不恢复"),
        )
        if not confirmed:
            return False
        return self._run_recovery(self._services.monitor.resume, self.tr("已请求恢复实验"))

    def request_retry(self) -> bool:
        """重试分析失败的排：用保留的原图重新分析，不翻转。

        Returns:
            已提交重试请求时为 True。
        """
        view = self._view
        if view is None or not view.retry_rows:
            return False
        return self._run_recovery(self._services.monitor.retry_analysis, self.tr("已请求重试分析"))

    def _run_recovery(self, action: Callable[[Session | None, str], None], done: str) -> bool:
        view = self._view
        assert view is not None
        try:
            action(self._session, view.experiment_id)
        except AuthError as error:
            Toast.show_message(self, describe_auth_error(error), ToastKind.WARNING)
            return False
        except ServiceError as error:
            Toast.show_message(self, describe_service_error(error), ToastKind.WARNING)
            return False
        except StorageBusyError:
            Toast.show_message(self, describe_storage_busy(), ToastKind.WARNING)
            return False
        Toast.show_message(self, done, ToastKind.INFO)
        self._reload_pending = True
        self._request_flush()
        return True

    def close_replay_dialog(self) -> None:
        """关闭并释放当前打开的非模态回放对话框。"""
        dialog = self._replay_dialog
        self._replay_dialog = None
        if dialog is not None and isValid(dialog):
            dialog.close()
            dialog.deleteLater()

    def _forget_replay_dialog(self, dialog: ReplayDialog) -> None:
        if self._replay_dialog is dialog:
            self._replay_dialog = None

    def open_replay(self) -> None:
        """打开按排回放对话框（默认最近有录像的一排）。"""
        view = self._view
        if view is None or not self._recordings:
            return
        self.close_replay_dialog()
        dialog = ReplayDialog(
            self._services.media,
            self._session,
            view.experiment_id,
            self._recordings,
            self._recordings[-1],
            self,
        )
        dialog.destroyed.connect(lambda _obj=None, d=dialog: self._forget_replay_dialog(d))
        self._replay_dialog = dialog
        dialog.show()

    def replay_dialog(self) -> ReplayDialog | None:
        """最近打开的回放对话框。

        Returns:
            对话框，没有时为 None。
        """
        return self._replay_dialog

    def _on_replay_row(self, _index: int) -> None:
        row = self.replay_rows.currentData()
        if row is not None:
            self._selected_video_row = int(row)
            self.plate.set_active_row(int(row))
            self._load_inline(int(row), autoplay=True)
            self._render_video()

    def _load_inline(self, row: int | None, *, autoplay: bool) -> None:
        view = self._view
        if view is None or row is None:
            return
        try:
            clip = self._services.media.open_clip(self._session, view.experiment_id, int(row))
        except ServiceError as error:
            self.replay_player.show_message(describe_service_error(error))
            return
        except AuthError as error:
            self.replay_player.show_message(describe_auth_error(error))
            return
        self.replay_player.load(clip, autoplay=autoplay)

    # ------------------------------------------------------------------ 文字

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        for index, text in enumerate(
            (
                self.tr("实验数据记录"),
                self.tr("图像显示"),
                self.tr("报告打印预览"),
            )
        ):
            self.tabs.set_tab_text(index, text)
        self.empty_title.setText(self.tr("当前没有进行中的实验"))
        self.empty_hint.setText(
            self.tr(
                "在“模板管理”里启动实验后，这里显示实时画面、孔板和结果；也可以到“实验记录”回看已完成的实验。"
            )
        )
        self.empty_history.setText(self.tr("打开历史记录"))
        self.back_to_list.setText(self.tr("返回实验记录"))
        self.stop_button.setText(self.tr("停止实验"))
        self.resume_button.setText(self.tr("恢复实验"))
        self.retry_button.setText(self.tr("重试分析"))
        for key, text in (
            ("lal", self.tr("{kind}批号").format(kind=reagent_kind_label(ReagentKind.LAL_REAGENT))),
            (
                "endotoxin",
                self.tr("{kind}批号").format(kind=reagent_kind_label(ReagentKind.ENDOTOXIN)),
            ),
            ("water", self.tr("{kind}批号").format(kind=reagent_kind_label(ReagentKind.WATER))),
            ("lambda", self.tr("标示灵敏度 λ")),
            ("operator", self.tr("操作人")),
            ("started", self.tr("开始时间")),
        ):
            self._fact_labels[key].setText(text)
        self.plate_card.set_title(plate_title())
        self.video_card.set_title(self.tr("实时视频"))
        self.replay_card.set_title(self.tr("按排回放"))
        self.back_to_live_button.setText(self.tr("返回实时视频"))
        self.replay_empty.setText(self.tr("这个实验没有录像"))
        self.table_card.set_title(self.tr("实验数据记录"))
        self.edit_data_button.setText(self.tr("编辑"))
        self.cancel_edit_data_button.setText(self.tr("取消"))
        self.save_edit_data_button.setText(self.tr("保存"))
        self.table.set_columns(self._columns())
        self.edit_table.set_columns(self._edit_columns())
        self.table.set_empty_text(self.tr("没有试管"))
        self.report_headline.setText(self.tr("报告打印预览"))
        self.report_open.setText(self.tr("查看完整报告"))
        self.export_pdf_button.setText(self.tr("导出PDF"))
        self.print_button.setText(self.tr("打印"))
        self._render_report_tabs()
        self._signature = None
        if self._view is not None:
            self._render_header()
            self._render_facts()
            self._render_video()
            self._dirty = True
            self._flush()
        else:
            self._render_permissions()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._sync_video_prompt_height()
        if event.type() == QEvent.Type.LanguageChange:
            self._sync_video_prompt_height()
            self.retranslate()

    def showEvent(self, event: object) -> None:  # noqa: N802
        """监控页显示时启用实时预览投递。"""
        super().showEvent(event)  # type: ignore[arg-type]
        if not self._closed:
            self._bridge.set_preview_enabled(True)
        self._fit_report_height()

    def resizeEvent(self, event: object) -> None:  # noqa: N802
        """窗口缩放时同步报告预览区高度，保持单滚动条体验。"""
        super().resizeEvent(event)  # type: ignore[arg-type]
        self._fit_report_height()

    def hideEvent(self, event: object) -> None:  # noqa: N802
        """监控页隐藏时暂停实时预览拷贝以节省 CPU。"""
        self._bridge.set_preview_enabled(False)
        self.replay_player.unload()
        self.close_replay_dialog()
        super().hideEvent(event)  # type: ignore[arg-type]

    def shutdown(self) -> None:
        """页面销毁前释放回放和后台缩略图线程，之后不再响应引擎事件。"""
        self._closed = True
        self._bridge.set_preview_enabled(False)
        self._view = None
        self._timer.stop()
        self.images_tab.shutdown()
        self.report_preview.set_active(False)
        self.report_preview.set_context(None, None, None)
        self.replay_player.unload()
        self.close_replay_dialog()
