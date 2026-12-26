"""工作台：仪器温度、进行中的试验、最近结果和需要处理的事项。

用真实组件搭骨架，数据通过 ``AppServices`` 读取：温度来自仪器状态和引擎事件，
试验列表来自 ``QueryService``（带权限校验）。没有数据时显示空状态。
"""

from __future__ import annotations

import time
from datetime import datetime

from PySide6.QtCore import QEvent, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QFontMetrics, QResizeEvent
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.dashboard_service import (
    AttentionItem,
    AttentionKind,
    RecentResult,
)
from gelinspect.services.engine_types import (
    RowCountdown,
    RowPhase,
    TemperatureChanged,
    WellStatus,
    WellUpdated,
)
from gelinspect.services.instrument_monitor import InstrumentStatus
from gelinspect.services.monitor_service import ExperimentView
from gelinspect.ui.labels import (
    experiment_state_label,
    experiment_type_label,
    reagent_kind_label,
)
from gelinspect.ui.pages.monitor_format import experiment_title, status_badge, well_state
from gelinspect.ui.theme.tokens import current_tokens
from gelinspect.ui.widgets.badge import BadgeTone, StatusBadge
from gelinspect.ui.widgets.button import Button
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.mini_plate import MiniPlate
from gelinspect.ui.widgets.progress_bar import ProgressBar
from gelinspect.ui.widgets.sparkline import Sparkline
from gelinspect.ui.widgets.stat_card import ReadoutCard

TARGET_C = 37.0
TOLERANCE_C = 1.0
MAX_POINTS = 120
"""曲线最多保留的采样点数。"""
RUNNING_REFRESH_MS = 250
"""进行中试验卡片的最短刷新间隔。"""
RUNNING_FALLBACK_SYNC_S = 2.0
"""无状态变化事件时回退查询 SQLite 的最小间隔（秒）。"""


def _local(value: datetime) -> str:
    return value.astimezone().strftime("%m-%d %H:%M")


class _AttentionLinkButton(Button):
    """按当前可用宽度截短待办链接，完整文字保留给辅助功能和提示。"""

    def __init__(self, text: str) -> None:
        self._full_text = text
        super().__init__(text)
        self.setStyleSheet("text-align: left; padding-left: 0px;")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)
        self.setToolTip(text)
        self._update_elided_text()

    def available_text_width(self) -> int:
        """当前按钮样式留给文字的宽度。"""
        option = QStyleOptionButton()
        option.initFrom(self)
        content = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, self)
        padding = self.style().pixelMetric(QStyle.PixelMetric.PM_ButtonMargin, option, self)
        return max(0, content.width() - 2 * padding)

    def _update_elided_text(self) -> None:
        metrics = QFontMetrics(self.font())
        available = self.available_text_width()
        width = available
        text = metrics.elidedText(self._full_text, Qt.TextElideMode.ElideRight, width)
        # Qt may round the elided text wider than the requested width.
        while text and width > 0:
            overflow = metrics.horizontalAdvance(text) - available
            if overflow <= 0:
                break
            width = max(0, width - max(1, overflow))
            text = metrics.elidedText(self._full_text, Qt.TextElideMode.ElideRight, width)
        super().setText(text if metrics.horizontalAdvance(text) <= available else "")

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elided_text()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in {
            QEvent.Type.FontChange,
            QEvent.Type.ApplicationFontChange,
            QEvent.Type.StyleChange,
        }:
            self._update_elided_text()


class DashboardPage(QWidget):
    """工作台页面。

    Signals:
        navigationRequested: 请求跳转到某页面，参数为路由标识。
        experimentRequested: 请求打开某个试验（监控页），参数为试验标识。
    """

    navigationRequested = Signal(str)  # noqa: N815
    experimentRequested = Signal(str)  # noqa: N815
    reagentRequested = Signal(str, str)  # noqa: N815

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建页面。

        Args:
            services: 界面服务。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session: Session | None = None
        self._status: InstrumentStatus | None = None
        self._points: list[float] = []
        self._recent: list[RecentResult] = []
        self._attention: list[AttentionItem] = []
        self._running: ExperimentView | None = None
        self._live_statuses: dict[int, WellStatus] = {}
        self._live_phases: dict[int, RowPhase] = {}
        self._running_synced_at = 0.0
        self._denied = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(RUNNING_REFRESH_MS)
        self._timer.timeout.connect(self._refresh_running)

        self.setProperty("role", "root")
        col = QVBoxLayout(self)
        col.setContentsMargins(24, 20, 24, 28)
        col.setSpacing(14)

        top = QHBoxLayout()
        top.setSpacing(12)
        self.title = Label("", "h1")
        self.instrument_label = Label("", "meta")
        top.addWidget(self.title)
        top.addWidget(self.instrument_label)
        top.addStretch(1)
        col.addLayout(top)

        self.sparkline = Sparkline(compact=True)
        self.temperature = ReadoutCard("", "--", "℃", sparkline=self.sparkline)
        self.temperature.body.addStretch(1)
        self.running_card = Card(" ")
        self.running_state = StatusBadge("", BadgeTone.INFO)
        self.running_id = Label("", "meta", mono=True)
        self.running_id.setMinimumWidth(0)
        self.running_id.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.running_title = Label("", "val")
        self.running_title.setWordWrap(True)
        self.running_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.running_rows = Label("", "meta")
        self.running_rows.setWordWrap(True)
        self.mini_plate = MiniPlate(compact=True)
        self.progress = ProgressBar()
        self.running_open = Button("")
        self.running_open.clicked.connect(self._open_running)
        assert self.running_card.header is not None
        self.running_card.header.addWidget(self.running_id)
        running_actions = QHBoxLayout()
        running_actions.addWidget(self.running_state, 0, Qt.AlignmentFlag.AlignLeft)
        running_actions.addStretch(1)
        running_actions.addWidget(self.running_open)
        self.running_card.body.addLayout(running_actions)
        running_row = QHBoxLayout()
        running_row.setSpacing(16)
        running_row.addWidget(self.mini_plate, 0, Qt.AlignmentFlag.AlignTop)
        running_text = QVBoxLayout()
        running_text.setSpacing(6)
        for w in (self.running_title, self.progress):
            running_text.addWidget(w)
        running_text.addStretch(1)
        running_row.addLayout(running_text, 1)
        self.running_card.body.addLayout(running_row)
        self.running_card.body.addWidget(self.running_rows)
        self.running_empty = Label("", "meta")
        self.running_empty.setWordWrap(True)
        self.running_card.body.addWidget(self.running_empty)
        self.running_card.body.addStretch(1)
        self.recent_card = Card(" ")
        self.recent_table = DataTable(self._columns())
        self.recent_table.rowActivated.connect(self._on_recent_activated)
        self.recent_card.body.addWidget(self.recent_table, 1)
        self.attention_card = Card(" ")
        self.attention_scroll = QScrollArea()
        self.attention_scroll.setWidgetResizable(True)
        self.attention_scroll.setFrameShape(self.attention_scroll.Shape.NoFrame)
        self.attention_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        attention_content = QWidget()
        self.attention_box = QVBoxLayout(attention_content)
        self.attention_box.setContentsMargins(0, 0, 0, 0)
        self.attention_box.setSpacing(10)
        self.attention_box.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.attention_scroll.setWidget(attention_content)
        self.attention_card.body.addWidget(self.attention_scroll, 1)
        cards = QGridLayout()
        cards.setContentsMargins(0, 0, 0, 0)
        cards.setHorizontalSpacing(14)
        cards.setVerticalSpacing(14)
        cards.addWidget(self.temperature, 0, 0)
        cards.addWidget(self.running_card, 0, 1)
        cards.addWidget(self.recent_card, 1, 0)
        cards.addWidget(self.attention_card, 1, 1)
        cards.setColumnStretch(0, 2)
        cards.setColumnStretch(1, 1)
        cards.setRowStretch(0, 1)
        cards.setRowStretch(1, 1)
        col.addLayout(cards, 1)
        self.retranslate()

    # ------------------------------------------------------------------ 数据

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。

        Args:
            session: 会话，退出登录时为 None。
        """
        self._session = session
        self.refresh()

    def _adopt_running(self, view: ExperimentView | None) -> None:
        self._running = view
        self._running_synced_at = time.monotonic()
        if view is None:
            self._live_statuses.clear()
            self._live_phases.clear()
        else:
            self._live_statuses = {t.tube_no: t.status for t in view.tubes if t.status is not None}
            self._live_phases = {r.row_index: r.phase for r in view.rows if r.phase is not None}

    def refresh(self) -> None:
        """重新读取进行中的试验、最近结果和待处理事项。无权限时显示空状态。"""
        self._denied = False
        self._recent, self._attention = [], []
        running: ExperimentView | None = None
        if self._session is not None:
            try:
                dashboard = self._services.dashboard
                self._recent = dashboard.recent_results(self._session, 8)
                self._attention = dashboard.attention(self._session)
                running = dashboard.running(self._session)
                if not self._points:
                    self._points = dashboard.temperatures(self._session)[-MAX_POINTS:]
                    self.sparkline.set_values(self._points)
            except AuthError:
                self._denied = True
        self._adopt_running(running)
        self._render()

    def _open_running(self) -> None:
        if self._running is not None:
            self.experimentRequested.emit(self._running.experiment_id)
        else:
            self.navigationRequested.emit("monitor")

    def request_running_refresh(self) -> None:
        """孔和倒计时事件很密：合并成每 250 ms 最多一次的刷新；不可见时跳过。"""
        if not self.isVisible():
            return
        if not self._timer.isActive():
            self._timer.start()

    @Slot(object)
    def on_engine_activity(self, event: object) -> None:
        """引擎的孔更新和倒计时事件：合并刷新进行中的试验。

        用页面自己的槽连接引擎信号（不用 lambda），页面销毁时 Qt 自动断开，
        退出登录重建页面后旧页面不会再被调用。

        Args:
            event: 引擎事件，优先更新内存状态以减少 SQLite 轮询。
        """
        running = self._running
        if running is not None:
            if isinstance(event, WellUpdated) and event.experiment_id == running.experiment_id:
                self._live_statuses[event.tube_no] = event.status
            elif isinstance(event, RowCountdown) and event.experiment_id == running.experiment_id:
                self._live_phases[event.row_index] = event.phase
        self.request_running_refresh()

    @Slot(object)
    def on_state_changed(self, _event: object) -> None:
        """试验状态变化：整页刷新（页面不可见时延后至切回页面时刷新）。

        Args:
            _event: 事件，不使用。
        """
        if not self.isVisible():
            return
        self.refresh()

    def _refresh_running(self) -> None:
        if self._session is None:
            return
        snapshot = self._services.engine.snapshot()
        active_id = snapshot.experiment_id if snapshot is not None else None
        current_id = self._running.experiment_id if self._running is not None else None
        now = time.monotonic()
        if (
            snapshot is not None
            and active_id == current_id
            and now - self._running_synced_at < RUNNING_FALLBACK_SYNC_S
        ):
            for row in snapshot.rows:
                self._live_phases[row.row_index] = row.phase
            self._render_running()
            return
        if active_id is None and current_id is None:
            return
        if active_id == current_id and now - self._running_synced_at < RUNNING_FALLBACK_SYNC_S:
            self._render_running()
            return
        try:
            running = self._services.dashboard.running(self._session)
        except Exception:
            running = None
        self._adopt_running(running)
        self._render_running()

    @Slot(object)
    def on_instrument(self, status: InstrumentStatus) -> None:
        """收到仪器状态（空闲时的探测结果）。

        Args:
            status: 仪器状态。
        """
        self._status = status
        if status.temperature_c is not None:
            self._push(status.temperature_c)
        self._render_temperature()

    @Slot(object)
    def on_temperature(self, event: TemperatureChanged) -> None:
        """收到试验期间的温度读数。

        Args:
            event: 温度事件。
        """
        self._status = InstrumentStatus(event.celsius is not None, event.celsius, event.at)
        if event.celsius is not None:
            self._push(event.celsius)
        self._render_temperature()

    def _push(self, celsius: float) -> None:
        self._points.append(celsius)
        del self._points[:-MAX_POINTS]
        self.sparkline.set_values(self._points)

    # ------------------------------------------------------------------ 显示

    def _columns(self) -> list[Column]:
        return [
            Column("id", self.tr("实验"), mono=True),
            Column("type", self.tr("类型")),
            Column("tubes", self.tr("试管"), mono=True),
            Column("result", self.tr("结果")),
            Column("state", self.tr("状态")),
            Column("completed", self.tr("完成时间"), mono=True),
        ]

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.title.setText(self.tr("工作台"))
        self.temperature.set_label(self.tr("检测室温度"))
        self.running_card.set_title(self.tr("进行中的实验"))
        self.running_open.setText(self.tr("打开监控"))
        self.recent_card.set_title(self.tr("最近结果"))
        self.attention_card.set_title(self.tr("需要处理"))
        self.recent_table.set_columns(self._columns())
        self.recent_table.set_empty_text(
            self.tr("还没有历史实验"), self.tr("完成第一次实验后，结果会显示在这里")
        )
        self._render()

    def _render(self) -> None:
        self._render_temperature()
        self._render_running()
        self._render_recent()
        self._render_attention()

    def _render_temperature(self) -> None:
        status = self._status
        if status is None or not status.connected or status.temperature_c is None:
            self.temperature.set_value("--", "℃")
            self.temperature.set_note(self.tr("仪器未连接"))
            self.instrument_label.setText(self.tr("仪器未连接"))
            return
        value = status.temperature_c
        ok = abs(value - TARGET_C) <= TOLERANCE_C
        self.temperature.set_value(f"{value:.1f}", "℃")
        verdict = self.tr("正常") if ok else self.tr("偏离范围")
        colors = current_tokens().colors
        color = colors.success if ok else colors.danger
        self.temperature.set_note(
            self.tr("要求 37 ± 1 ℃ · ") + f"<span style='color:{color}'>{verdict}</span>"
        )
        self.instrument_label.setText(self.tr("仪器已连接"))

    def _render_running(self) -> None:
        view = self._running
        running = view is not None
        for w in (
            self.running_state,
            self.mini_plate,
            self.running_title,
            self.running_rows,
            self.progress,
            self.running_open,
        ):
            w.setVisible(running)
        self.running_empty.setVisible(not running)
        if view is None:
            self.running_id.setText("")
            self.running_id.setToolTip("")
            self.running_empty.setText(self.tr("当前没有进行中的实验。"))
            return
        self.running_id.setText(view.experiment_id)
        self.running_id.setToolTip(view.experiment_id)
        text, tone = status_badge(view)
        self.running_state.set_text(text)
        self.running_state.set_tone(tone)
        self.mini_plate.set_states(
            {
                t.tube_no: well_state(self._live_statuses.get(t.tube_no, t.status))
                for t in view.tubes
            }
        )
        done = sum(
            1 for r in view.rows if self._live_phases.get(r.row_index, r.phase) is RowPhase.DONE
        )
        total = len(view.rows)
        self.progress.set_value(done / total if total else 0.0)
        name = experiment_title(view)
        self.running_title.setText(name)
        self.running_rows.setText(
            self.tr("{tubes} 管 · 已完成 {done} / {total} 排").format(
                tubes=len(view.tubes), done=done, total=total
            )
        )

    def _result_text(self, item: RecentResult) -> str:
        if not item.finished:
            return ""
        if item.pending:
            return self.tr("{n} 管待复核").format(n=item.pending)
        if item.positives == 0:
            return self.tr("全部阴性")
        return self.tr("阳性 {p} · 阴性 {n}").format(p=item.positives, n=item.negatives)

    def _render_recent(self) -> None:
        self.recent_table.set_rows(
            [
                {
                    "id": s.experiment_id,
                    "type": experiment_type_label(s.experiment_type),
                    "tubes": s.tube_count,
                    "result": self._result_text(s),
                    "state": experiment_state_label(s.state),
                    "completed": "" if s.completed_at is None else _local(s.completed_at),
                }
                for s in self._recent
            ]
        )

    def _on_recent_activated(self, row: int) -> None:
        if 0 <= row < len(self._recent):
            self.experimentRequested.emit(self._recent[row].experiment_id)

    def _attention_line(self, item: AttentionItem) -> tuple[str, str, str | None]:
        """（样式角色, 文字, 点击后打开的试验）。"""
        if item.kind is AttentionKind.REVIEW_PENDING:
            text = self.tr("实验 {id} 有 {n} 管待复核").format(id=item.experiment_id, n=item.count)
            return "link", text, item.experiment_id
        if item.kind is AttentionKind.FAULTED:
            text = self.tr("实验 {id} 处于异常状态，需要人工处理").format(id=item.experiment_id)
            return "link", text, item.experiment_id
        assert item.label is not None
        name = f"{reagent_kind_label(item.label)} {item.batch_no}"
        if item.kind is AttentionKind.REAGENT_EXPIRED:
            return "danger", self.tr("{name} 已过期 {n} 天").format(name=name, n=item.count), None
        return "warn", self.tr("{name} 还有 {n} 天过期").format(name=name, n=item.count), None

    def _render_attention(self) -> None:
        while self.attention_box.count():
            item = self.attention_box.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        if self._denied:
            self.attention_box.addWidget(Label(self.tr("当前角色无此权限"), "meta"))
            return
        if not self._attention:
            self.attention_box.addWidget(Label(self.tr("没有需要处理的事项"), "ok"))
            return
        for entry in self._attention:
            role, text, target = self._attention_line(entry)
            if entry.kind in (AttentionKind.REAGENT_EXPIRED, AttentionKind.REAGENT_EXPIRING):
                assert entry.label is not None and entry.batch_no is not None
                button = _AttentionLinkButton(text)
                button.setProperty("role", "link")
                button.clicked.connect(
                    lambda _c=False, k=entry.label.value, b=entry.batch_no: (
                        self.reagentRequested.emit(k, b)
                    )
                )
                self.attention_box.addWidget(button)
            elif target is not None:
                button = _AttentionLinkButton(text)
                button.setProperty("role", "link")
                button.clicked.connect(lambda _c=False, t=target: self.experimentRequested.emit(t))
                self.attention_box.addWidget(button)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    def shutdown(self) -> None:
        """停止合并刷新定时器。"""
        self._timer.stop()
