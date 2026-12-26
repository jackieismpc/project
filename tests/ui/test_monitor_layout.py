"""监控页、单管详情和历史页：中英文、两种窗口尺寸下没有控件超界或文字被截断；英文译文完整。"""

from __future__ import annotations

from functools import partial
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QDialog
from pytest import MonkeyPatch

from gelinspect.app_context import AppContext
from gelinspect.services.appearance_service import AppearancePreferences
from gelinspect.ui.i18n import Language, LanguageManager
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.monitor_page import MonitorPage
from gelinspect.ui.pages.tube_detail_page import TubeDetailPage
from gelinspect.ui.theme.appearance import apply_appearance
from gelinspect.ui.widgets.video_view import VideoView
from tests.ui.conftest import settle, sign_in, wait_for
from tests.ui.monitor_helpers import (
    start_sensitivity,
    wait_finished,
)
from tests.ui.test_layout_languages import SIZES, overflow_report, use


def loaded(page: MonitorPage) -> bool:
    return len(page.images_tab.loaded_rows()) == 3


def has_images(detail: TubeDetailPage) -> bool:
    return detail.images is not None


def test_monitor_tube_and_history_pages_fit_in_both_languages(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    language: LanguageManager,
    monkeypatch: MonkeyPatch,
) -> None:
    window = fast_window
    monitor = start_sensitivity(qapp, window)
    experiment_id = monitor.experiment_id
    assert experiment_id is not None
    wait_finished(qapp, fast_context)
    assert wait_for(qapp, lambda: monitor.view_model is not None and not monitor.view_model.live)
    assert window.logout()
    sign_in(qapp, window, "analyst")
    pending = fast_context.database.experiments.get(experiment_id).pending_review_tubes  # type: ignore[union-attr]
    for lang in (Language.ZH_CN, Language.ZH_TW, Language.EN):
        for size in SIZES:
            use(window, language, lang, size)
            assert window.open_experiment(experiment_id)
            page = window.page("monitor")
            assert isinstance(page, MonitorPage)
            for tab in range(3):
                page.tabs.set_current(tab)
                if tab == 1:
                    assert wait_for(qapp, partial(loaded, page), 30.0)
                settle(qapp)
                report = overflow_report(window)
                assert report == [], f"监控页标签 {tab} / {lang.value} / {size}：{report}"
            page.tabs.set_current(0)
            assert window.open_tube(experiment_id, pending[0])
            detail = window.page("tube")
            assert isinstance(detail, TubeDetailPage)
            assert wait_for(qapp, partial(has_images, detail), 30.0)
            assert len(detail.sequence_views) == 6
            assert detail.sequence_caption.isVisible()
            assert all(view.isVisible() for view in detail.sequence_views)
            detail.review_error.setText("复核意见必填" * 4)
            detail.review_error.setVisible(True)
            assert detail.sequence_box.isVisible()
            report = overflow_report(window)
            assert report == [], f"单管详情 / {lang.value} / {size}：{report}"
            if lang is Language.ZH_CN and size == SIZES[0]:
                apply_appearance(qapp, AppearancePreferences(font_scale="large"))
                window.resize(1280, 828)
                settle(qapp)
                assert all(view.isVisible() for view in detail.sequence_views)
                assert detail.sequence_caption.isVisible()
                assert detail.row_position_strip.isVisible()
                assert detail.row_replay_player.isVisible()
                window.resize(1024, 700)
                settle(qapp)
                assert (
                    detail.scroll_area.verticalScrollBarPolicy()
                    != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                )
                assert all(view.isVisible() for view in detail.sequence_views)
                apply_appearance(qapp, AppearancePreferences())

                previous_dialog_count = len(detail.findChildren(QDialog))
                image = QImage(16, 16, QImage.Format.Format_ARGB32)
                zoom_dialogs: list[QDialog] = []
                zoom_views: list[VideoView | None] = []

                def finish_zoom(
                    dialog: QDialog,
                    dialogs: list[QDialog] = zoom_dialogs,
                    views: list[VideoView | None] = zoom_views,
                ) -> int:
                    dialogs.append(dialog)
                    view = dialog.findChild(VideoView)
                    assert view is not None and view.image() is not None
                    views.append(view)
                    return int(QDialog.DialogCode.Accepted)

                with monkeypatch.context() as patch:
                    patch.setattr(QDialog, "exec", finish_zoom)
                    detail._show_zoom(image, "测试图像")
                assert zoom_views[0] is not None and zoom_views[0].image() is None
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                assert len(detail.findChildren(QDialog)) == previous_dialog_count
            window.navigate("history")
            assert overflow_report(window) == [], f"历史 / {lang.value} / {size}"
            window.navigate("dashboard")
            assert overflow_report(window) == [], f"工作台 / {lang.value} / {size}"


def test_new_pages_speak_english_when_switched(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    language: LanguageManager,
) -> None:
    window = fast_window
    monitor = start_sensitivity(qapp, window)
    experiment_id = monitor.experiment_id
    assert experiment_id is not None
    wait_finished(qapp, fast_context)
    assert wait_for(qapp, lambda: monitor.view_model is not None and not monitor.view_model.live)
    language.set_language(Language.EN, persist=False)
    settle(qapp, 8)
    assert monitor.stop_button.text() == "Stop experiment"
    assert [monitor.tabs._bar.tabText(i) for i in range(3)] == [  # noqa: SLF001
        "Experiment data",
        "Images",
        "Report preview",
    ]
    assert monitor.badge.text().startswith("Pending review")
    assert monitor.table_card._title.text() == "Experiment data"  # type: ignore[union-attr]  # noqa: SLF001
    assert window.open_tube(experiment_id, 1)
    detail = window.page("tube")
    assert isinstance(detail, TubeDetailPage)
    assert detail.mask_toggle.isHidden() and not detail.mask_overlay_visible()
    assert detail.sequence_box.isVisible()
    assert detail.positive_button.text() == "Mark positive"
    assert detail.title.text() == "Tube 1"
    language.set_language(Language.ZH_CN, persist=False)
    settle(qapp, 8)
    assert detail.title.text() == "1 号管" and detail.positive_button.text() == "判为阳性"


def _seed_detail_experiment(
    context: AppContext,
    exp_id: str,
    features: dict[str, object],
) -> tuple[str, int]:
    from datetime import UTC, datetime
    from typing import Any

    from gelinspect.domain.entities import Experiment, Sample, TubeAssignment, TubeResult
    from gelinspect.domain.enums import (
        ExperimentType,
        GelState,
        Interpretation,
        ReviewStatus,
        TubeAnalysisStatus,
        TubeRole,
    )
    from gelinspect.domain.state_machine import ExperimentState

    tube_no = 1
    typed_features: dict[str, Any] = dict(features)
    result = TubeResult(
        tube_no=tube_no,
        analysis_status=TubeAnalysisStatus.OK,
        gel_state=GelState.FULLY_GELLED,
        auto_interpretation=Interpretation.POSITIVE,
        review_status=ReviewStatus.PENDING,
        score=0.9,
        confidence=0.95,
        features=typed_features,
        model_version="gel-seg-v1",
        config_version="yolo-onnx-v1",
        elapsed_ms=120.0,
    )
    experiment = Experiment(
        experiment_id=exp_id,
        experiment_type=ExperimentType.SENSITIVITY_CONFIRMATION,
        template_id="custom.detail-caption",
        instrument_no="GI-001",
        operator="analyst",
        created_at=datetime.now(UTC),
        assignments=(
            TubeAssignment(
                tube_no=tube_no,
                sample=Sample(sample_id="s1", name="样品 1"),
                role=TubeRole.SAMPLE,
            ),
        ),
        state=ExperimentState.PENDING_REVIEW,
        results={tube_no: result},
    )
    context.database.experiments.save(experiment)
    return exp_id, tube_no


def test_tube_detail_page_shows_t0_t2_captions_for_post_flip_span_mode(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    import numpy as np

    from gelinspect.services.media_service import TubeImages, TubeSideImage

    experiment_id, first_tube = _seed_detail_experiment(
        app_context,
        "EXP-20261226-T0T2",
        {
            "flip_angle_deg": 180.0,
            "extra": {"frame_pair_mode": "post_flip_span", "t0_t2_span_s": 2.0},
        },
    )
    blank = np.zeros((40, 20, 3), dtype=np.uint8)
    side = TubeSideImage(
        image=blank, recorded_at=datetime.now(UTC), gel=(), tube=(), source_name="t0.jpg"
    )
    monkeypatch.setattr(
        app_context.media,
        "tube_images",
        lambda *_a, **_kw: TubeImages(
            experiment_id=experiment_id,
            tube_no=first_tube,
            row_index=1,
            before=side,
            after=side,
            after_initial=side,
            sequence_before=(),
            sequence_after=(),
        ),
    )
    sign_in(qapp, window, "analyst")
    assert window.open_tube(experiment_id, first_tube)
    detail = window.page("tube")
    assert isinstance(detail, TubeDetailPage)
    assert wait_for(qapp, lambda: detail.images is not None)
    settle(qapp)
    assert "翻转后 t0" in detail.before_caption.text()
    assert "翻转后 t2" in detail.after_caption.text()
    assert "t0→t2" in detail.sequence_caption.text()
    assert detail._side_title(is_left=True) == "翻转后 t0"
    assert detail._side_title(is_left=False) == "翻转后 t2"


def test_tube_detail_page_shows_t_pre_t2_for_gel_inspection_mode(
    qapp: QApplication, window: MainWindow, app_context: AppContext, tmp_path: Path
) -> None:
    import cv2
    import numpy as np

    crop_dir = tmp_path / "tubes" / "tube_01"
    crop_dir.mkdir(parents=True)
    t_pre_path = crop_dir / "t_pre.jpg"
    t2_path = crop_dir / "t2.jpg"
    cv2.imwrite(str(t_pre_path), np.full((120, 40, 3), 70, dtype=np.uint8))
    cv2.imwrite(str(t2_path), np.full((120, 40, 3), 150, dtype=np.uint8))

    experiment_id, first_tube = _seed_detail_experiment(
        app_context,
        "EXP-20261226-TPRET2",
        {
            "flip_angle_deg": 180.0,
            "crop_paths": {"t_pre": str(t_pre_path), "t2": str(t2_path)},
            "extra": {"frame_pair_mode": "gel_inspection"},
        },
    )
    sign_in(qapp, window, "analyst")
    assert window.open_tube(experiment_id, first_tube)
    detail = window.page("tube")
    assert isinstance(detail, TubeDetailPage)
    assert wait_for(qapp, lambda: detail.images is not None)
    settle(qapp)
    assert "翻转前 t_pre" in detail.before_caption.text()
    assert "翻转后 t2" in detail.after_caption.text()
    assert "t_pre" in detail.sequence_caption.text() and "t2" in detail.sequence_caption.text()
    assert detail._side_title(is_left=True) == "翻转前 t_pre"
    assert detail._side_title(is_left=False) == "翻转后 t2"
    assert len(detail.images.sequence_before) == 3  # type: ignore[union-attr]
    assert len(detail.images.sequence_after) == 3  # type: ignore[union-attr]


def test_live_monitor_card_heights_stay_stable_across_capture_stages(
    qapp: QApplication, fast_window: MainWindow, fast_context: AppContext
) -> None:
    """运行实验过程中进入翻转提示等采集阶段时，孔板与实时视频卡片高度不发生跳变。"""
    from datetime import UTC, datetime

    from gelinspect.services.engine_types import CaptureStage, CaptureStageChanged

    window = fast_window
    window.resize(1280, 800)
    monitor = start_sensitivity(qapp, window)
    experiment_id = monitor.experiment_id
    assert experiment_id is not None
    settle(qapp, 5)
    baseline = (
        monitor.plate_card.height(),
        monitor.video_card.height(),
        monitor.live_box.height(),
        monitor.video.height(),
    )
    for stage, next_row in (
        (CaptureStage.PRE_FLIP, None),
        (CaptureStage.FLIPPING, None),
        (CaptureStage.POST_FLIP, None),
        (CaptureStage.RESTORING, None),
        (CaptureStage.SWITCHING, 2),
        (CaptureStage.IDLE, None),
    ):
        monitor._on_capture_stage(  # noqa: SLF001
            CaptureStageChanged(
                experiment_id=experiment_id,
                row_index=1,
                stage=stage,
                remaining_s=3.0,
                next_row_index=next_row,
                at=datetime.now(UTC),
            )
        )
        settle(qapp, 3)
        current = (
            monitor.plate_card.height(),
            monitor.video_card.height(),
            monitor.live_box.height(),
            monitor.video.height(),
        )
        assert current == baseline, f"stage={stage}: {current} != {baseline}"
    wait_finished(qapp, fast_context)
