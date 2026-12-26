"""单管详情页：翻转前后图、默认展开的3帧序列、最终结果和人工复核。

算法掩码、评分分项、特征值、阈值及内部版本信息不显示。
复核由 :class:`~gelinspect.services.review_service.ReviewService`
校验权限和状态并写审计；算法的原始结果不被覆盖，界面同时显示“算法：部分凝固 → 人工：阳性”。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.entities import TubeResult
from gelinspect.domain.enums import Interpretation
from gelinspect.domain.judgment import JudgmentBasis, Thresholds, read_judgment
from gelinspect.domain.permissions import Permission
from gelinspect.domain.plate import HOLES_PER_ROW, position_to_tube, row_label, tube_to_position
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.services.media_service import TubeImages
from gelinspect.services.monitor_service import ExperimentView, TubeRow
from gelinspect.services.replay import VideoClip
from gelinspect.ui.background import BackgroundRunner
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
    role_label,
)
from gelinspect.ui.pages.judgment_guide import JudgmentGuideDialog
from gelinspect.ui.pages.monitor_format import (
    experiment_title,
    gel_state_label,
    interpretation_label,
    interpretation_state,
    number,
    well_state,
)
from gelinspect.ui.theme.fonts import mono_font
from gelinspect.ui.theme.tokens import current_tokens
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.dialog import ConfirmDialog
from gelinspect.ui.widgets.imaging import bgr_to_qimage
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.marks import WellState, paint_focus_ring, paint_well
from gelinspect.ui.widgets.replay_player import ReplayPlayer
from gelinspect.ui.widgets.toast import Toast, ToastKind
from gelinspect.ui.widgets.tube_image_view import TubeImageView
from gelinspect.ui.widgets.video_view import VideoView

_log = logging.getLogger(__name__)

_FEATURE_KEYS = ("delta_area_pct", "delta_s", "sigma_area", "sigma_axial")


class StateMark(QWidget):
    """判读标记：与孔板相同的形状，36px。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        """创建标记。

        Args:
            parent: 父控件。
        """
        super().__init__(parent)
        self._state = WellState.EMPTY
        self._manual = False
        self.setFixedSize(36, 36)

    def set_state(self, state: WellState, *, manual: bool = False) -> None:
        """设置显示状态。

        Args:
            state: 孔状态。
            manual: 是否人工复核。
        """
        self._state = state
        self._manual = manual
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        """绘制。

        Args:
            event: 绘制事件。
        """
        p = QPainter(self)
        paint_well(p, QRectF(0, 0, 36, 36), self._state, current_tokens(), manual=self._manual)
        p.end()


class _RowPositionStrip(QWidget):
    """单管所属排的 8 孔位置示意图（从左到右 1–8 孔，高亮当前管位）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._row_index = 1
        self._current_tube = 0
        self._states: dict[int, WellState] = {}
        self._reviewed: set[int] = set()
        self.setFixedHeight(64)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_row_data(
        self,
        row_index: int,
        current_tube: int,
        states: dict[int, WellState],
        reviewed: set[int],
    ) -> None:
        self._row_index = row_index
        self._current_tube = current_tube
        self._states = dict(states)
        self._reviewed = set(reviewed)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        tokens = current_tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        width = max(1, self.width())
        col_w = width / HOLES_PER_ROW
        diameter = max(24.0, min(38.0, col_w - 10.0))
        top = (self.height() - diameter) / 2.0
        num_font = mono_font(max(10, min(14, round(diameter * 0.34))))
        for hole in range(1, HOLES_PER_ROW + 1):
            tube_no = position_to_tube(self._row_index, hole)
            x = (hole - 1) * col_w + (col_w - diameter) / 2.0
            rect = QRectF(x, top, diameter, diameter)
            state = self._states.get(tube_no, WellState.EMPTY)
            paint_well(
                p,
                rect,
                state,
                tokens,
                text=str(tube_no),
                font=num_font,
                manual=tube_no in self._reviewed,
            )
            if tube_no == self._current_tube:
                paint_focus_ring(p, rect, tokens, offset=2.5)
        p.end()


class _ZoomableVideoView(VideoView):
    """单管页的序列帧视图；点击图像时请求放大查看。"""

    clicked = Signal()

    def set_image(self, image: QImage | None) -> None:
        super().set_image(image)
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if image is not None and not image.isNull()
            else Qt.CursorShape.ArrowCursor
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """点击有效图像时发出放大查看请求。"""
        image = self.image()
        if event.button() == Qt.MouseButton.LeftButton and image is not None and not image.isNull():
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class ScoreBar(QWidget):
    """融合评分条（0–1）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        """创建评分条。

        Args:
            parent: 父控件。
        """
        super().__init__(parent)
        self._value: float | None = None
        self._thresholds: Thresholds | None = None
        self.setFixedHeight(10)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_value(self, value: float | None) -> None:
        """设置评分。

        Args:
            value: 0–1，None 表示没有。
        """
        self._value = value
        self.update()

    def set_thresholds(self, thresholds: Thresholds | None) -> None:
        """设置三态阈值，在评分条上画出两条刻度。

        Args:
            thresholds: 阈值，None 表示不画。
        """
        self._thresholds = thresholds
        self.update()

    @property
    def thresholds(self) -> Thresholds | None:
        """当前画出的阈值。"""
        return self._thresholds

    def sizeHint(self) -> QSize:  # noqa: N802
        """建议尺寸。

        Returns:
            尺寸。
        """
        return QSize(200, 10)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        """绘制轨道和填充。

        Args:
            event: 绘制事件。
        """
        c = current_tokens().colors
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(c.track))
        p.drawRoundedRect(QRectF(self.rect()), 5, 5)
        if self._value is not None:
            width = self.width() * max(0.0, min(1.0, self._value))
            p.setBrush(QColor(c.review))
            p.drawRoundedRect(QRectF(0, 0, width, self.height()), 5, 5)
        if self._thresholds is not None:
            p.setBrush(QColor(c.ink))
            for level in (self._thresholds.not_gelled_max, self._thresholds.fully_gelled_min):
                x = self.width() * level
                p.drawRect(QRectF(x - 1, 0, 2, self.height()))
        p.end()


class MetricTile(QFrame):
    """数值块：标签加数值（等宽 22px），浅色底。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        """创建数值块。

        Args:
            parent: 父控件。
        """
        super().__init__(parent)
        self.setProperty("role", "tile")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(2)
        self._label = Label("", "lab")
        self._value = Label("", "stat", mono=True)
        layout.addWidget(self._label)
        layout.addWidget(self._value)

    def set_content(self, label: str, value: str, unit: str = "") -> None:
        """设置内容。

        Args:
            label: 说明。
            value: 数值文字。
            unit: 单位。
        """
        self._label.setText(label)
        self._value.setText(f"{value} {unit}".strip() if value != "–" else value)
        self.setAccessibleName(f"{label} {self._value.text()}")


def _clock(value: datetime | None) -> str:
    return "" if value is None else value.astimezone().strftime("%H:%M:%S")


def _is_post_flip_span(result: TubeResult | None) -> bool:
    if result is None:
        return False
    extra = result.features.get("extra")
    return isinstance(extra, dict) and extra.get("frame_pair_mode") == "post_flip_span"


def _parse_path_mapping(result: TubeResult | None, key: str) -> dict[str, str] | None:
    if result is None:
        return None
    raw = result.features.get(key)
    if raw is None:
        extra = result.features.get("extra")
        raw = extra.get(key) if isinstance(extra, dict) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    cleaned = {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v}
    return cleaned or None


def _tube_crop_paths(result: TubeResult | None) -> dict[str, str] | None:
    return _parse_path_mapping(result, "crop_paths")


def _tube_mask_paths(result: TubeResult | None) -> dict[str, str] | None:
    return _parse_path_mapping(result, "tube_mask_paths")


def _is_gel_inspection_result(result: TubeResult | None) -> bool:
    if result is None:
        return False
    if _tube_crop_paths(result) is not None or _tube_mask_paths(result) is not None:
        return True
    if _correspondence_status(result) is not None:
        return True
    extra = result.features.get("extra")
    return isinstance(extra, dict) and extra.get("frame_pair_mode") == "gel_inspection"


def _frame_key_of(name: str | None) -> str | None:
    """从文件名（``t_pre.jpg``/``t2.jpg``）判断这一侧用的是哪一帧。"""
    if not name:
        return None
    stem = Path(name).stem.lower()
    return stem if stem in {"t_pre", "t2"} else None


def _correspondence_status(result: TubeResult | None) -> str | None:
    if result is None:
        return None
    status = result.features.get("correspondence_status")
    if isinstance(status, str):
        return status
    extra = result.features.get("extra")
    if isinstance(extra, dict) and isinstance(extra.get("correspondence_status"), str):
        return str(extra["correspondence_status"])
    return None


class TubeDetailPage(QWidget):
    """单管详情页。

    Signals:
        backRequested: 点击“返回孔板”。
        reviewed: 复核已提交，参数为试验标识。
    """

    backRequested = Signal()  # noqa: N815
    reviewed = Signal(str)

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建页面。

        Args:
            services: 界面服务。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session: Session | None = None
        self._view: ExperimentView | None = None
        self._tube_no = 0
        self._images: TubeImages | None = None
        self._runner = BackgroundRunner(self)
        self._video_runner = BackgroundRunner(self)
        self._video_gen = 0
        self._pick: Interpretation | None = None
        self._guide_dialog: JudgmentGuideDialog | None = None

        self.setProperty("role", "root")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(self.scroll_area.Shape.NoFrame)
        outer.addWidget(self.scroll_area)
        page = QWidget()
        page.setProperty("role", "root")
        self.scroll_area.setWidget(page)
        col = QVBoxLayout(page)
        col.setContentsMargins(24, 20, 24, 28)
        col.setSpacing(14)

        top = QHBoxLayout()
        top.setSpacing(12)
        self.back_button = Button("")
        self.back_button.clicked.connect(self.backRequested)
        self.title = Label("", "h1")
        self.meta = Label("", "meta")
        self.meta.setTextFormat(Qt.TextFormat.RichText)
        self.user_label = Label("", "meta")
        top.addWidget(self.back_button)
        top.addWidget(self.title)
        top.addWidget(self.meta)
        top.addStretch(1)
        top.addWidget(self.user_label)
        col.addLayout(top)

        self.empty = Label("", "body")
        self.empty.setWordWrap(True)
        col.addWidget(self.empty)

        self.body = QWidget()
        work = QHBoxLayout(self.body)
        work.setContentsMargins(0, 0, 0, 0)
        work.setSpacing(14)
        left = QVBoxLayout()
        left.setSpacing(14)
        left.addWidget(self._build_compare(), 1)
        left.addWidget(self._build_row_video())
        work.addLayout(left, 2)
        self.judgment_card = self._build_judgment()
        self.judgment_card.hide()
        self.source_card = self._build_source()
        self.source_card.hide()
        right = QVBoxLayout()
        right.setSpacing(14)
        right.addWidget(self._build_verdict())
        right.addWidget(self._build_review())
        right.addStretch(1)
        work.addLayout(right, 1)
        col.addWidget(self.body, 1)

        self.mask_toggle.toggled.connect(self._on_mask_toggled)
        self.before_view.clicked.connect(
            lambda: self._show_zoom(self.before_view.image(), self._side_title(is_left=True))
        )
        self.after_view.clicked.connect(
            lambda: self._show_zoom(self.after_view.image(), self._side_title(is_left=False))
        )
        for index, frame_view in enumerate(self.sequence_views):
            frame_view.clicked.connect(lambda i=index: self._zoom_sequence_frame(i))
        self.positive_button.clicked.connect(lambda: self._choose(Interpretation.POSITIVE))
        self.negative_button.clicked.connect(lambda: self._choose(Interpretation.NEGATIVE))
        self.accept_auto_button.clicked.connect(self.accept_auto_review)
        self.submit_button.clicked.connect(self.submit_review)
        self.guide_button.clicked.connect(self.open_guide)
        self.note.textChanged.connect(self._clear_error)
        self.retranslate()

    # ------------------------------------------------------------------ 搭建

    def _build_compare(self) -> Card:
        card = Card(" ")
        self.compare_card = card
        assert card.header is not None
        self.mask_toggle = QCheckBox()
        self.mask_toggle.setChecked(False)
        self.mask_toggle.setVisible(False)
        card.header.addWidget(self.mask_toggle)
        pair = QGridLayout()
        pair.setContentsMargins(0, 0, 0, 0)
        pair.setHorizontalSpacing(12)
        pair.setVerticalSpacing(6)
        self.before_view = TubeImageView(min_height=180, max_height=280)
        self.after_view = TubeImageView(min_height=180, max_height=280)
        self.before_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.after_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.before_view.setToolTip(self.tr("点击图像放大查看"))
        self.after_view.setToolTip(self.tr("点击图像放大查看"))
        self.before_view.set_overlay_visible(False)
        self.after_view.set_overlay_visible(False)
        self.before_caption = Label("", "meta", mono=True)
        self.after_caption = Label("", "meta", mono=True)
        pair.addWidget(self.before_view, 0, 0)
        pair.addWidget(self.after_view, 0, 1)
        pair.addWidget(self.before_caption, 1, 0, Qt.AlignmentFlag.AlignHCenter)
        pair.addWidget(self.after_caption, 1, 1, Qt.AlignmentFlag.AlignHCenter)
        pair.setColumnStretch(0, 1)
        pair.setColumnStretch(1, 1)
        card.body.addLayout(pair, 1)
        self.sequence_box = QWidget()
        sequence_layout = QVBoxLayout(self.sequence_box)
        sequence_layout.setContentsMargins(0, 0, 0, 0)
        sequence_layout.setSpacing(6)
        self.sequence_before_label = Label("", "lab")
        self.sequence_after_label = Label("", "lab")
        before_row = QHBoxLayout()
        before_row.setContentsMargins(0, 0, 0, 0)
        before_row.setSpacing(8)
        after_row = QHBoxLayout()
        after_row.setContentsMargins(0, 0, 0, 0)
        after_row.setSpacing(8)
        self.sequence_views: list[_ZoomableVideoView] = []
        for index in range(6):
            frame_view = _ZoomableVideoView(min_height=84, max_height=120)
            frame_view.setToolTip(self.tr("点击图像放大查看"))
            self.sequence_views.append(frame_view)
            (before_row if index < 3 else after_row).addWidget(frame_view, 1)
        sequence_layout.addWidget(self.sequence_before_label)
        sequence_layout.addLayout(before_row)
        sequence_layout.addWidget(self.sequence_after_label)
        sequence_layout.addLayout(after_row)
        self.sequence_caption = Label("", "meta")
        self.sequence_caption.setWordWrap(True)
        sequence_layout.addWidget(self.sequence_caption)
        card.body.addWidget(self.sequence_box)
        return card

    def _build_row_video(self) -> Card:
        card = Card(" ")
        self.row_video_card = card
        assert card.header is not None
        self.row_position_meta = Label("", "meta", mono=True)
        card.header.addWidget(self.row_position_meta)
        self.row_position_strip = _RowPositionStrip()
        card.body.addWidget(self.row_position_strip)
        self.row_replay_player = ReplayPlayer()
        card.body.addWidget(self.row_replay_player)
        return card

    def _build_verdict(self) -> Card:
        card = Card()
        head = QHBoxLayout()
        head.setSpacing(12)
        self.mark = StateMark()
        text = QVBoxLayout()
        text.setSpacing(0)
        self.verdict_title = Label("", "val")
        self.verdict_title.setWordWrap(True)
        self.verdict_sub = Label("", "meta")
        self.verdict_sub.setWordWrap(True)
        text.addWidget(self.verdict_title)
        text.addWidget(self.verdict_sub)
        head.addWidget(self.mark)
        head.addLayout(text, 1)
        card.body.addLayout(head)
        score_row = QHBoxLayout()
        self.score_label = Label("", "meta")
        self.score_value = Label("", "meta", mono=True)
        self.score_label.setVisible(False)
        self.score_value.setVisible(False)
        score_row.addWidget(self.score_label)
        score_row.addStretch(1)
        score_row.addWidget(self.score_value)
        card.body.addLayout(score_row)
        self.score_bar = ScoreBar()
        self.score_bar.setVisible(False)
        card.body.addWidget(self.score_bar)
        self.zone_label = Label("", "meta")
        self.zone_label.setVisible(False)
        self.zone_label.setWordWrap(True)
        card.body.addWidget(self.zone_label)
        grid = QGridLayout()
        grid.setSpacing(12)
        self.tiles = [MetricTile() for _ in range(4)]
        for index, tile in enumerate(self.tiles):
            tile.setVisible(False)
            grid.addWidget(tile, index // 2, index % 2)
        card.body.addLayout(grid)
        return card

    def _build_judgment(self) -> Card:
        card = Card(" ")
        self.judgment_card = card
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        self.judgment_headers = [Label("", "meta") for _ in range(5)]
        for column, header in enumerate(self.judgment_headers):
            grid.addWidget(
                header,
                0,
                column,
                Qt.AlignmentFlag.AlignRight if column else Qt.AlignmentFlag.AlignLeft,
            )
        self.judgment_cells: list[list[Label]] = []
        for row in range(5):
            cells = [Label("", "body", mono=column > 0) for column in range(5)]
            for column, cell in enumerate(cells):
                align = Qt.AlignmentFlag.AlignRight if column else Qt.AlignmentFlag.AlignLeft
                grid.addWidget(cell, row + 1, column, align)
            self.judgment_cells.append(cells)
        grid.setColumnStretch(0, 1)
        card.body.addLayout(grid)
        self.judgment_note = Label("", "meta")
        self.judgment_note.setWordWrap(True)
        card.body.addWidget(self.judgment_note)
        self.mapping_label = Label("", "body")
        self.mapping_label.setWordWrap(True)
        card.body.addWidget(self.mapping_label)
        self.guide_button = Button("")
        card.body.addWidget(self.guide_button, 0, Qt.AlignmentFlag.AlignLeft)
        return card

    def _build_review(self) -> Card:
        card = Card(" ")
        self.review_card = card
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.positive_button = Button("")
        self.negative_button = Button("")
        # 选中后按阴阳性着色（样式表 tone），提交后也保持显示复核结果
        self.positive_button.setProperty("tone", "positive")
        self.negative_button.setProperty("tone", "negative")
        for button in (self.positive_button, self.negative_button):
            button.setCheckable(True)
            buttons.addWidget(button)
        card.body.addLayout(buttons)
        self.note_label = Label("", "lab")
        self.note = QPlainTextEdit()
        self.note.setMinimumHeight(68)
        self.note.setMaximumHeight(110)
        self.accept_auto_button = Button("", ButtonVariant.SECONDARY)
        self.submit_button = Button("", ButtonVariant.PRIMARY)
        self.review_error = Label("", "danger")
        self.review_error.setWordWrap(True)
        self.review_error.setVisible(False)
        self.review_hint = Label("", "meta")
        self.review_hint.setWordWrap(True)
        self.review_hint.setVisible(False)
        self.reviewed_box = Label("", "body")
        self.reviewed_box.setWordWrap(True)
        self.reviewed_box.setVisible(False)
        for widget in (
            self.reviewed_box,
            self.note_label,
            self.note,
            self.review_error,
            self.review_hint,
        ):
            card.body.addWidget(widget)
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        action_row.addWidget(self.accept_auto_button)
        action_row.addWidget(self.submit_button)
        action_row.addStretch(1)
        card.body.addLayout(action_row)
        return card

    def _build_source(self) -> Card:
        card = Card(" ")
        self.source_card = card
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        self.source_keys = [Label("", "meta") for _ in range(3)]
        self.source_values = [Label("", "body", mono=True) for _ in range(3)]
        for index in range(3):
            grid.addWidget(self.source_keys[index], index, 0)
            grid.addWidget(self.source_values[index], index, 1)
        grid.setColumnStretch(1, 1)
        card.body.addLayout(grid)
        return card

    # ------------------------------------------------------------------ 打开

    def set_session(self, session: Session | None) -> None:
        """设置当前会话。

        Args:
            session: 会话，退出登录时为 None。
        """
        self._session = session
        if session is not None:
            user = session.user
            self.user_label.setText(f"{user.display_name} · {role_label(user.role)}")
        else:
            self.user_label.setText("")
        self._render_review()

    @property
    def tube_no(self) -> int:
        """正在显示的管号，没有打开时为 0。"""
        return self._tube_no

    @property
    def experiment_id(self) -> str | None:
        """正在显示的试验。"""
        return self._view.experiment_id if self._view is not None else None

    @property
    def images(self) -> TubeImages | None:
        """已读到的图像（后台加载完成后才有）。"""
        return self._images

    def open_tube(self, experiment_id: str, tube_no: int) -> bool:
        """显示某支试管。

        Args:
            experiment_id: 试验标识。
            tube_no: 管号。

        Returns:
            成功时为 True；试验或试管不存在、无权限时显示说明并返回 False。
        """
        self._runner.cancel()
        self._video_gen += 1
        self._video_runner.cancel()
        self._images = None
        self._view = None
        self._tube_no = 0
        self._pick = None
        self.note.clear()
        self.positive_button.setChecked(False)
        self.negative_button.setChecked(False)
        self.before_view.set_content(None)
        self.after_view.set_content(None)
        self.row_replay_player.unload()
        for frame_view in self.sequence_views:
            frame_view.set_image(None)
            frame_view.set_text(self.tr("正在读取图像…"))
        self._clear_error()
        try:
            view = self._services.monitor.view(self._session, experiment_id)
        except (AuthError, ServiceError) as error:
            self._show_problem(
                describe_auth_error(error)
                if isinstance(error, AuthError)
                else describe_service_error(error)
            )
            return False
        if view.tube(tube_no) is None:
            self._show_problem(self.tr("{no} 号管不属于这个实验").format(no=tube_no))
            return False
        self._view = view
        self._tube_no = tube_no
        self.empty.setVisible(False)
        self.body.setVisible(True)
        self._render()
        self._load_images()
        self._load_row_video()
        return True

    def reload(self) -> None:
        """重新读取试验视图（复核之后）。"""
        if self._view is None:
            return
        try:
            self._view = self._services.monitor.view(self._session, self._view.experiment_id)
        except (AuthError, ServiceError):
            return
        self._render()

    def _show_problem(self, text: str) -> None:
        self.body.setVisible(False)
        self.empty.setText(text)
        self.empty.setVisible(True)
        self.title.setText(self.tr("单管详情"))
        self.meta.setText("")

    def _load_images(self) -> None:
        view = self._view
        if view is None:
            return
        session, experiment_id, tube = self._session, view.experiment_id, self._tube_no
        self.before_view.set_text(self.tr("正在读取图像…"))
        self.after_view.set_text(self.tr("正在读取图像…"))
        post_flip = _is_post_flip_span(self._result())
        crop_paths = _tube_crop_paths(self._result())
        tube_mask_paths = _tube_mask_paths(self._result())
        self._runner.submit(
            lambda: self._services.media.tube_images(
                session,
                experiment_id,
                tube,
                post_flip_span=post_flip,
                crop_paths=crop_paths,
                tube_mask_paths=tube_mask_paths,
            ),
            self._on_images,
            self._on_images_failed,
        )

    def _using_t0_pair(self) -> bool:
        if _is_gel_inspection_result(self._result()):
            return False
        post_flip = _is_post_flip_span(self._result())
        return post_flip and (self._images is None or self._images.after_initial is not None)

    def _after_frame_key(self) -> str | None:
        """翻转后这一侧实际用的是哪一帧：优先看真正加载到的图，其次看记录。"""
        images = self._images
        loaded = _frame_key_of(images.after.source_name if images and images.after else None)
        if loaded == "t2":
            return loaded
        result = self._result()
        if not _is_gel_inspection_result(result):
            return None
        crop_paths = _tube_crop_paths(result)
        if crop_paths is None:
            return None
        return "t2" if "t2" in crop_paths else None

    def _side_title(self, *, is_left: bool) -> str:
        result = self._result()
        if _is_gel_inspection_result(result):
            if is_left:
                return self.tr("翻转前 t_pre")
            key = self._after_frame_key()
            if key == "t2":
                return self.tr("翻转后 t2")
            return self.tr("翻转后")
        if self._using_t0_pair():
            return self.tr("翻转后 t0") if is_left else self.tr("翻转后 t2")
        return self.tr("翻转前") if is_left else self.tr("翻转后")

    def _apply_images_to_views(self) -> None:
        images = self._images
        if images is None:
            return
        text = self.tr("这支试管没有抓拍图像")
        left_side = images.after_initial if self._using_t0_pair() else images.before
        for side, view in ((left_side, self.before_view), (images.after, self.after_view)):
            view.set_text(text)
            if side is None:
                view.set_content(None)
            else:
                view.set_content(side.image, side.gel, side.tube)

    def _on_images(self, images: TubeImages) -> None:
        if images.tube_no != self._tube_no:
            return
        self._images = images
        self._apply_images_to_views()
        self._log_image_warnings(images)
        for views, frames in (
            (self.sequence_views[:3], images.sequence_before),
            (self.sequence_views[3:], images.sequence_after),
        ):
            for index, frame_view in enumerate(views):
                frame_view.set_image(bgr_to_qimage(frames[index]) if index < len(frames) else None)
                frame_view.set_text(self.tr("没有这一帧"))
        self._render_captions()

    def _log_image_warnings(self, images: TubeImages) -> None:
        """读图告警与实例匹配异常只写日志，不在界面上显示。"""
        problems = [warning.name.lower() for warning in images.warnings]
        if _correspondence_status(self._result()) == "count_mismatch":
            problems.append("count_mismatch")
        if not problems:
            return
        _log.info(
            "单管图像提示：试验 %s 第 %s 管（%s）：%s",
            getattr(self._view, "experiment_id", None),
            self._tube_no,
            row_label(tube_to_position(self._tube_no).row_index),
            "、".join(problems),
        )

    def _on_images_failed(self, error: Exception) -> None:
        text = (
            describe_service_error(error)
            if isinstance(error, ServiceError)
            else self.tr("读取图像失败")
        )
        self.before_view.set_text(text)
        self.after_view.set_text(text)
        for frame_view in self.sequence_views:
            frame_view.set_image(None)
            frame_view.set_text(text)

    # ------------------------------------------------------------------ 显示

    def _row(self) -> TubeRow | None:
        return self._view.tube(self._tube_no) if self._view is not None else None

    def _result(self) -> TubeResult | None:
        row = self._row()
        return row.result if row is not None else None

    def _render(self) -> None:
        view, row = self._view, self._row()
        if view is None or row is None:
            return
        pos = tube_to_position(row.tube_no)
        self.title.setText(self.tr("{no} 号管").format(no=row.tube_no))
        spike = (
            ""
            if row.spiked_endotoxin is None
            else self.tr(" · 外加内毒素 {v} EU/mL").format(v=f"{row.spiked_endotoxin:g}")
        )
        name = experiment_title(view)
        self.meta.setText(
            f"{row_label(pos.row_index)} · {name}{spike} · "
            + self.tr("实验 {id}").format(id=view.experiment_id)
        )
        result = row.result
        self._apply_images_to_views()
        self._render_verdict(result)
        self._render_row_position()
        self._render_source(result)
        self._render_review()
        self._render_captions()

    def _render_row_position(self) -> None:
        view, row = self._view, self._row()
        if view is None or row is None:
            return
        pos = tube_to_position(row.tube_no)
        self.row_position_meta.setText(
            self.tr("{row} · 第 {hole} 孔（{no} 号管）").format(
                row=row_label(pos.row_index),
                hole=pos.hole_index,
                no=row.tube_no,
            )
        )
        states = {
            t.tube_no: well_state(t.status) for t in view.tubes if t.row_index == pos.row_index
        }
        reviewed = {t.tube_no for t in view.tubes if t.row_index == pos.row_index and t.reviewed}
        self.row_position_strip.set_row_data(pos.row_index, row.tube_no, states, reviewed)

    def _load_row_video(self) -> None:
        self._video_gen += 1
        self._video_runner.cancel()
        view, row = self._view, self._row()
        if view is None or row is None:
            self.row_replay_player.show_message(self.tr("本排暂无翻转视频"))
            return
        pos = tube_to_position(row.tube_no)
        gen = self._video_gen
        session = self._session
        experiment_id = view.experiment_id
        tube_no = row.tube_no
        row_index = pos.row_index
        self.row_replay_player.show_message(self.tr("正在加载翻转视频…"))

        def _open() -> VideoClip | None:
            if gen != self._video_gen:
                return None
            clip = self._services.media.open_clip(session, experiment_id, row_index)
            if gen != self._video_gen:
                clip.close()
                return None
            return clip

        def _on_loaded(clip: VideoClip | None) -> None:
            if clip is None:
                return
            if (
                gen != self._video_gen
                or tube_no != self._tube_no
                or experiment_id != self.experiment_id
            ):
                clip.close()
                return
            self.row_replay_player.load(clip, autoplay=False)

        def _on_failed(_error: Exception) -> None:
            if (
                gen != self._video_gen
                or tube_no != self._tube_no
                or experiment_id != self.experiment_id
            ):
                return
            self.row_replay_player.show_message(self.tr("本排暂无翻转视频"))

        self._video_runner.submit(_open, _on_loaded, _on_failed)

    def _render_verdict(self, result: TubeResult | None) -> None:
        for tile, key, label, digits, unit in zip(
            self.tiles,
            _FEATURE_KEYS,
            (
                self.tr("面积变化率 ΔA"),
                self.tr("质心偏移 Δs"),
                self.tr("面积波动 σ_A"),
                self.tr("位置波动 σ_s"),
            ),
            (1, 3, 3, 3),
            ("%", "", "", ""),
            strict=True,
        ):
            raw = None if result is None else result.features.get(key)
            tile.set_content(label, number(raw if isinstance(raw, float) else None, digits), unit)
        if result is None:
            self.mark.set_state(WellState.EMPTY)
            self.verdict_title.setText(self.tr("暂无结果"))
            self.verdict_sub.setText(self.tr("这支试管还没有分析结果"))
            self.score_bar.set_value(None)
            self.score_bar.set_thresholds(None)
            self.zone_label.setVisible(False)
            self.score_value.setText("–")
            self._render_judgment(None)
            return
        reviewed = result.reviewed_interpretation
        algorithm = gel_state_label(result.gel_state)
        gel_inspection_mode = _is_gel_inspection_result(result)
        if reviewed is not None:
            self.mark.set_state(interpretation_state(reviewed), manual=True)
            self.verdict_title.setText(
                self.tr("{human}（人工）").format(human=interpretation_label(reviewed))
            )
            if gel_inspection_mode:
                sub = self.tr("机器原判：{auto} · 已人工复核，以人工结论为准").format(
                    auto=interpretation_label(result.auto_interpretation)
                )
            else:
                sub = self.tr("机器原判：{algo}（{auto}） · 已人工复核，以人工结论为准").format(
                    algo=algorithm,
                    auto=interpretation_label(result.auto_interpretation),
                )
            self.verdict_sub.setText(sub)
        elif result.needs_review:
            self.mark.set_state(WellState.REVIEW)
            if result.auto_interpretation in (Interpretation.POSITIVE, Interpretation.NEGATIVE):
                auto_text = interpretation_label(result.auto_interpretation)
                self.verdict_title.setText(self.tr("{auto}（待复核）").format(auto=auto_text))
                self.verdict_sub.setText(
                    self.tr("机器判读：{auto} · 需要人工复核后才能签署").format(auto=auto_text)
                )
            else:
                self.verdict_title.setText(interpretation_label(result.auto_interpretation))
                self.verdict_sub.setText(
                    self.tr("机器判读：{algo} · 需要人工复核后才能签署").format(algo=algorithm)
                )
        else:
            self.mark.set_state(interpretation_state(result.auto_interpretation))
            self.verdict_title.setText(interpretation_label(result.auto_interpretation))
            if gel_inspection_mode:
                sub = self.tr("机器判读")
            else:
                sub = self.tr("机器判读 · {algo}").format(algo=algorithm)
            self.verdict_sub.setText(sub)
        basis = read_judgment(result.features)
        self.score_bar.set_value(result.score)
        self.score_bar.set_thresholds(basis.thresholds)
        self.score_value.setText(number(result.score, 2))
        if basis.thresholds is not None:
            if gel_inspection_mode:
                self.zone_label.setText(
                    self.tr("阴性 ≤ 0.60 · 阳性 > 0.60 · 复核带 [{low}, {high}]").format(
                        low=f"{basis.thresholds.not_gelled_max:g}",
                        high=f"{basis.thresholds.fully_gelled_min:g}",
                    )
                )
            else:
                self.zone_label.setText(
                    self.tr("未凝固 ≤ {low} · 部分凝固 · 完全凝固 ≥ {high}").format(
                        low=f"{basis.thresholds.not_gelled_max:g}",
                        high=f"{basis.thresholds.fully_gelled_min:g}",
                    )
                )
        self.zone_label.setVisible(False)
        self._render_judgment(result, basis)

    def _feature_names(self) -> dict[str, str]:
        return {
            "delta_area_pct": self.tr("面积变化率 ΔA"),
            "delta_s": self.tr("质心偏移 Δs"),
            "sigma_area": self.tr("面积波动 σ_A"),
            "sigma_axial": self.tr("位置波动 σ_s"),
            "fill_ratio_t0": self.tr("初始占比"),
            "height_norm_t2": self.tr("高度归一化"),
            "curvature_t2": self.tr("下缘曲率"),
        }

    def _render_judgment(
        self, result: TubeResult | None, basis: JudgmentBasis | None = None
    ) -> None:
        """判读过程：每项特征的测量值、归一化得分、权重和贡献，评分和三态到阴阳性的换算。"""
        names = self._feature_names()
        terms = basis.terms if basis is not None else ()
        for index, cells in enumerate(self.judgment_cells):
            visible = index < len(terms) or (index == 4 and bool(terms))
            for cell in cells:
                cell.setVisible(visible)
            if index < len(terms):
                term = terms[index]
                raw = result.features.get(term.feature) if result is not None else None
                digits = 1 if term.feature == "delta_area_pct" else 3
                value = number(raw if isinstance(raw, float) else None, digits)
                texts = (
                    names.get(term.feature, term.feature),
                    value,
                    f"{term.normalized:.2f}",
                    f"{term.weight:g}",
                    f"{term.contribution:.3f}",
                )
                for cell, text in zip(cells, texts, strict=True):
                    cell.setText(text)
            elif index == 4 and basis is not None and basis.total is not None:
                texts = (self.tr("融合评分 Score"), "", "", "", f"{basis.total:.3f}")
                for cell, text in zip(cells, texts, strict=True):
                    cell.setText(text)
        for header in self.judgment_headers:
            header.setVisible(bool(terms))
        if result is None:
            self.judgment_note.setText(self.tr("还没有分析结果"))
            self.mapping_label.setVisible(False)
            return
        if not terms:
            self.judgment_note.setText(self.tr("算法没有提供评分分项，只显示上面的特征值和评分。"))
        else:
            self.judgment_note.setText(
                self.tr(
                    "测量值 → 归一化得分 f（0–1，越大越像凝胶）× 权重 ω = 贡献，各项相加为 Score。"
                )
            )
        self.mapping_label.setVisible(True)
        self.mapping_label.setText(
            self.tr("凝固状态 → 阴阳性：{state} → {result}").format(
                state=gel_state_label(result.gel_state),
                result=interpretation_label(result.auto_interpretation),
            )
        )

    def open_guide(self) -> JudgmentGuideDialog:
        """打开判读依据对话框（非阻塞）。

        Returns:
            对话框。
        """
        dialog = JudgmentGuideDialog(self._services.engine.mapping, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.destroyed.connect(self._forget_guide)
        self._guide_dialog = dialog
        dialog.open()
        return dialog

    def _forget_guide(self) -> None:
        self._guide_dialog = None

    @property
    def guide_dialog(self) -> JudgmentGuideDialog | None:
        """当前打开的判读依据对话框。"""
        return self._guide_dialog

    def _render_source(self, result: TubeResult | None) -> None:
        elapsed = (
            "–"
            if result is None or result.elapsed_ms is None
            else self.tr("{s} s（本排 {n} 支）").format(
                s=f"{result.elapsed_ms / 1000:.1f}", n=self._row_size()
            )
        )
        values = [
            (result.model_version if result else None) or "–",
            (result.config_version if result else None) or "–",
            elapsed,
        ]
        for label, value in zip(self.source_values, values, strict=True):
            label.setText(value)

    def _row_size(self) -> int:
        row = self._row()
        if self._view is None or row is None:
            return 0
        return sum(1 for t in self._view.tubes if t.row_index == row.row_index)

    def _render_captions(self) -> None:
        result = self._result()
        angle = result.features.get("flip_angle_deg") if result is not None else None
        post_flip = _is_post_flip_span(result)
        gel_inspection_mode = _is_gel_inspection_result(result)
        using_t0 = self._using_t0_pair()
        if gel_inspection_mode:
            angle_suffix = f" · {angle:.1f}°" if isinstance(angle, float) else ""
            before = self.tr("翻转前 t_pre") + " · 0.0°"
            after_key = self._after_frame_key()
            if after_key == "t0":
                after = self.tr("翻转后 t0") + angle_suffix
                self.sequence_caption.setText(self.tr("关键帧序列：翻转前 t_pre、翻转后 t0"))
            elif after_key == "t2":
                after = self.tr("翻转后 t2") + angle_suffix
                self.sequence_caption.setText(self.tr("关键帧序列：翻转前 t_pre、翻转后 t2"))
            else:
                # 记录里没有可用的单管裁剪图：不声称 t2，避免标题与实际图像不符。
                after = self.tr("翻转后") + angle_suffix
                self.sequence_caption.setText(self.tr("3帧序列：翻转前3帧、翻转后3帧"))
        elif using_t0:
            angle_suffix = f" · {angle:.1f}°" if isinstance(angle, float) else ""
            before = self.tr("翻转后 t0") + angle_suffix
            after = self.tr("翻转后 t2") + angle_suffix
            self.sequence_caption.setText(self.tr("3帧序列：翻转前3帧、翻转后3帧（t0→t2）"))
        else:
            before = self.tr("翻转前") + " · 0.0°"
            after = self.tr("翻转后") + (f" · {angle:.1f}°" if isinstance(angle, float) else "")
            self.sequence_caption.setText(
                self.tr("3帧序列：翻转前3帧、翻转后3帧（t0→t2）")
                if post_flip
                else self.tr("3帧序列：翻转前3帧、翻转后3帧")
            )
        images = self._images
        left_side = (
            images.after_initial
            if (using_t0 and images is not None and images.after_initial is not None)
            else (None if images is None else images.before)
        )
        if left_side is not None:
            before += f"    {_clock(left_side.recorded_at)}"
        if images is not None and images.after is not None:
            after += f"    {_clock(images.after.recorded_at)}"
        self.before_caption.setText(before)
        self.after_caption.setText(after)

    # ------------------------------------------------------------------ 复核

    def _render_review(self) -> None:
        result = self._result()
        can_review = self._session is not None and self._session.can(Permission.RESULT_REVIEW)
        signed = self._view is not None and self._view.state is ExperimentState.SIGNED
        stopped = self._view is not None and self._view.state is ExperimentState.STOPPED
        editable = can_review and result is not None and not signed and not stopped
        can_accept_auto = (
            editable
            and result is not None
            and result.auto_interpretation in (Interpretation.POSITIVE, Interpretation.NEGATIVE)
        )
        for widget in (
            self.positive_button,
            self.negative_button,
            self.note,
            self.submit_button,
        ):
            widget.setEnabled(editable)
        self.accept_auto_button.setEnabled(can_accept_auto)
        hint = ""
        if signed:
            hint = self.tr("报告已签署锁定，禁止人工复核或修改；如需调整，请先在报告页取消签署。")
        elif stopped:
            hint = self.tr("实验已停止，禁止人工复核。")
        elif result is None:
            hint = self.tr("这支试管还没有分析结果，不能复核")
        elif not can_review:
            hint = self.tr("当前角色没有复核权限，只有分析员可以复核")
        self.review_hint.setText(hint)
        self.review_hint.setVisible(bool(hint))
        default_pick: Interpretation | None = None
        if result is not None:
            candidate = result.reviewed_interpretation or result.auto_interpretation
            if candidate in (Interpretation.POSITIVE, Interpretation.NEGATIVE):
                default_pick = candidate
        if editable and self._pick is None and default_pick is not None:
            self._pick = default_pick
        shown = self._pick if editable else default_pick
        self.positive_button.setChecked(shown is Interpretation.POSITIVE)
        self.negative_button.setChecked(shown is Interpretation.NEGATIVE)
        if result is not None and result.reviewed_interpretation is not None:
            who = result.reviewed_by or "–"
            when = (
                result.reviewed_at.astimezone().strftime("%m-%d %H:%M")
                if result.reviewed_at
                else ""
            )
            latest = self.tr("已由 {who} 于 {when} 复核为{v}。原因：{note}").format(
                who=who,
                when=when,
                v=interpretation_label(result.reviewed_interpretation),
                note=result.review_note or "–",
            )
            history = [
                self.tr("{when} · {who} · {v} · {note}").format(
                    when=entry.reviewed_at.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                    who=entry.reviewed_by,
                    v=interpretation_label(entry.interpretation),
                    note=entry.reason,
                )
                for entry in result.review_history
            ]
            self.reviewed_box.setText("\n".join([latest, *history]))
            self.reviewed_box.setVisible(True)
        else:
            self.reviewed_box.setVisible(False)

    def _choose(self, value: Interpretation) -> None:
        self._pick = value
        self.positive_button.setChecked(value is Interpretation.POSITIVE)
        self.negative_button.setChecked(value is Interpretation.NEGATIVE)
        self._clear_error()

    def _clear_error(self) -> None:
        self.review_error.setVisible(False)

    def is_dirty(self) -> bool:
        """是否有写了一半、还没提交的复核意见。

        Returns:
            有未提交的意见时为 True。
        """
        return bool(self.note.toPlainText().strip()) and self.note.isEnabled()

    def confirm_leave(self) -> bool:
        """离开页面前的确认：有未提交的复核意见时询问。

        Returns:
            可以离开时为 True。
        """
        if not self.is_dirty():
            return True
        return ConfirmDialog.ask(
            self,
            self.tr("放弃未提交的复核？"),
            self.tr("复核意见还没有提交，离开后会丢失。"),
            confirm_text=self.tr("放弃并离开"),
            cancel_text=self.tr("留在本页"),
            danger=True,
        )

    def submit_review(self) -> bool:
        """提交复核。校验失败时在按钮下方显示原因。

        Returns:
            复核已写入时为 True。
        """
        view = self._view
        if view is None:
            return False
        if self._pick is None:
            self._fail(self.tr("请先选择判为阳性或判为阴性"))
            return False
        try:
            outcome = self._services.reviews.review_tube(
                self._session,
                view.experiment_id,
                self._tube_no,
                self._pick,
                self.note.toPlainText(),
            )
        except AuthError as error:
            self._fail(describe_auth_error(error))
            return False
        except ServiceError as error:
            self._fail(describe_service_error(error))
            return False
        except StorageBusyError:
            self._fail(describe_storage_busy())
            return False
        self.note.clear()
        self._pick = None
        self.positive_button.setChecked(False)
        self.negative_button.setChecked(False)
        self.reload()
        if self._session is not None:
            Toast.show_message(
                self,
                self.tr("复核已提交")
                if outcome.remaining
                else self.tr("全部待复核的试管已处理，实验可以签署"),
                ToastKind.SUCCESS,
            )
        self.reviewed.emit(view.experiment_id)
        return True

    def accept_auto_review(self) -> bool:
        """无需复核：接受机器判读结果，不标记为人工判读且无需填写复核意见。

        Returns:
            成功写入时为 True。
        """
        view = self._view
        if view is None:
            return False
        self._clear_error()
        try:
            outcome = self._services.reviews.accept_auto_result(
                self._session,
                view.experiment_id,
                self._tube_no,
            )
        except AuthError as error:
            self._fail(describe_auth_error(error))
            return False
        except ServiceError as error:
            self._fail(describe_service_error(error))
            return False
        except StorageBusyError:
            self._fail(describe_storage_busy())
            return False
        self.note.clear()
        self._pick = None
        self.reload()
        if self._session is not None:
            Toast.show_message(
                self,
                self.tr("已接受机器判读结果（无需复核）")
                if outcome.remaining
                else self.tr("全部待复核的试管已处理，实验可以签署"),
                ToastKind.SUCCESS,
            )
        self.reviewed.emit(view.experiment_id)
        return True

    def _fail(self, text: str) -> None:
        self.review_error.setText(text)
        self.review_error.setVisible(True)

    # ------------------------------------------------------------------ 其他操作

    def _on_mask_toggled(self, checked: bool) -> None:
        self.before_view.set_overlay_visible(checked)
        self.after_view.set_overlay_visible(checked)

    def _zoom_sequence_frame(self, index: int) -> None:
        image = self.sequence_views[index].image()
        title = self.tr("序列帧 {index}").format(index=index + 1)
        self._show_zoom(image, title)

    def _show_zoom(self, image: QImage | None, title: str) -> None:
        """在屏幕可用尺寸内保持比例显示图像。"""
        if image is None or image.isNull():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(self.tr("放大查看：{title}").format(title=title))
        layout = QVBoxLayout(dialog)
        view = VideoView(dialog, min_height=100)
        view.set_image(image)
        layout.addWidget(view, 1)
        close_button = Button(self.tr("关闭"), ButtonVariant.SECONDARY)
        close_button.clicked.connect(dialog.accept)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)
        screen = self.screen() or self.window().screen()
        bounds = screen.availableGeometry() if screen is not None else self.geometry()
        width = max(1, min(1200, bounds.width() - 48))
        height = max(1, min(760, bounds.height() - 48))
        dialog.resize(width, height)
        try:
            dialog.exec()
        finally:
            view.set_image(None)
            dialog.deleteLater()

    def mask_overlay_visible(self) -> bool:
        """掩码叠加开关的状态。

        Returns:
            打开时为 True。
        """
        return self.mask_toggle.isChecked()

    # ------------------------------------------------------------------ 文字

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.back_button.setText(self.tr("返回孔板"))
        self.compare_card.set_title(self.tr("翻转前后对比"))
        self.row_video_card.set_title(self.tr("所属排位置与翻转视频"))
        self.sequence_before_label.setText(self.tr("翻转前 3 帧"))
        self.sequence_after_label.setText(self.tr("翻转后 3 帧"))
        self.mask_toggle.setText(self.tr("显示算法掩码"))
        self.sequence_caption.setText(self.tr("3帧序列：翻转前3帧、翻转后3帧"))
        for view in (self.before_view, self.after_view, *self.sequence_views):
            view.setToolTip(self.tr("点击图像放大查看"))
        self.score_label.setText(self.tr("融合评分 Score"))
        self.judgment_card.set_title(self.tr("判读过程"))
        for header, text in zip(
            self.judgment_headers,
            (
                self.tr("特征"),
                self.tr("测量值"),
                self.tr("归一化 f"),
                self.tr("权重 ω"),
                self.tr("贡献"),
            ),
            strict=True,
        ):
            header.setText(text)
        self.guide_button.setText(self.tr("判读依据"))
        self.review_card.set_title(self.tr("人工复核"))
        self.positive_button.setText(self.tr("判为阳性"))
        self.negative_button.setText(self.tr("判为阴性"))
        self.note_label.setText(self.tr("复核意见（提交复核时必填）"))
        self.note.setPlaceholderText(self.tr("说明判定依据，会写入审计追踪"))
        self.accept_auto_button.setText(self.tr("无需复核"))
        self.submit_button.setText(self.tr("提交复核"))
        self.source_card.set_title(self.tr("判读来源"))
        for label, text in zip(
            self.source_keys,
            (self.tr("模型版本"), self.tr("阈值配置"), self.tr("判读耗时")),
            strict=True,
        ):
            label.setText(text)
        for view in (self.before_view, self.after_view):
            if not view.has_image():
                view.set_text(self.tr("暂无图像"))
        if self._view is not None:
            self._render()
        else:
            self.empty.setText(self.tr("从实验监控的孔板或结果表里点一支试管查看详情。"))
            self.empty.setVisible(True)
            self.body.setVisible(False)
            self.title.setText(self.tr("单管详情"))
        if self._session is not None:
            self.set_session(self._session)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    def hideEvent(self, event: object) -> None:  # noqa: N802
        """详情页隐藏时停止视频加载并释放回放句柄。"""
        self._video_gen += 1
        self._video_runner.cancel()
        self.row_replay_player.unload()
        super().hideEvent(event)  # type: ignore[arg-type]

    def shutdown(self) -> None:
        """页面销毁前取消后台图像和视频任务。"""
        self._runner.cancel()
        self._video_gen += 1
        self._video_runner.cancel()
        self._runner.wait(2000)
        self._video_runner.wait(2000)
        self._images = None
        self.row_replay_player.unload()
        self.before_view.set_content(None)
        self.after_view.set_content(None)
        for frame_view in self.sequence_views:
            frame_view.set_image(None)
