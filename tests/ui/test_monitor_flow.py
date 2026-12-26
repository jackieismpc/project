"""监控与复核端到端：登录 → 向导 → 启动 → 监控页随引擎更新 → 点孔进详情 → 复核。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from gelinspect.app_context import AppContext
from gelinspect.domain.entities import Experiment
from gelinspect.domain.enums import AuditAction, Interpretation
from gelinspect.domain.judgment import SCORE_FEATURES, read_judgment
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import AuditQuery, MediaKind, PageRequest
from gelinspect.services.mask_archive import MASK_PREFIX
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.monitor_page import MonitorPage
from gelinspect.ui.pages.tube_detail_page import TubeDetailPage
from gelinspect.ui.widgets.marks import WellState
from tests.ui.conftest import settle, wait_for
from tests.ui.monitor_helpers import (
    click_well,
    start_sensitivity,
    wait_finished,
)


def tube_page(window: MainWindow) -> TubeDetailPage:
    page = window.page("tube")
    assert isinstance(page, TubeDetailPage)
    return page


def test_full_review_flow_from_wizard_to_signable(
    qapp: QApplication, fast_window: MainWindow, fast_context: AppContext
) -> None:
    window, context = fast_window, fast_context
    monitor = start_sensitivity(qapp, window)

    assert window.shell.toolbar.action("current_experiment").isVisible()
    # 孵育一开始，监控页就显示 18 管和各排倒计时；孔板随引擎更新
    assert wait_for(qapp, lambda: monitor.view_model is not None and monitor.view_model.live)
    experiment_id = monitor.experiment_id
    assert experiment_id is not None
    viewed = context.database.audit.query(
        AuditQuery(action=AuditAction.EXPERIMENT_VIEWED), PageRequest(limit=100)
    )
    assert sum(item.event.experiment_id == experiment_id for item in viewed.items) == 1
    monitor.reload()
    settle(qapp)
    viewed = context.database.audit.query(
        AuditQuery(action=AuditAction.EXPERIMENT_VIEWED), PageRequest(limit=100)
    )
    assert sum(item.event.experiment_id == experiment_id for item in viewed.items) == 1
    assert monitor.table.row_count() == 18
    assert wait_for(
        qapp,
        lambda: any(
            monitor.plate.state(t) in (WellState.POSITIVE, WellState.NEGATIVE, WellState.REVIEW)
            for t in range(1, 19)
        ),
        60.0,
    )
    wait_finished(qapp, context)
    settle(qapp)
    assert not window.shell.toolbar.action("current_experiment").isVisible()
    assert wait_for(qapp, lambda: not monitor.read_only or monitor.badge.text() != "", 10.0)
    assert wait_for(qapp, lambda: monitor.view_model is not None and not monitor.view_model.live)
    stored = context.database.experiments.get(experiment_id)
    assert stored is not None and stored.state is ExperimentState.PENDING_REVIEW
    pending = list(stored.pending_review_tubes)
    assert pending, "默认场景下应有部分凝固的试管等待复核"
    expected = {
        n: (
            WellState.REVIEW
            if r.needs_review
            else WellState.POSITIVE
            if r.final_interpretation is Interpretation.POSITIVE
            else WellState.NEGATIVE
        )
        for n, r in stored.results.items()
    }
    assert wait_for(qapp, lambda: all(monitor.plate.state(n) == s for n, s in expected.items()))
    assert monitor.badge.text().startswith("待复核")

    # 点击 Row 标题会选中整排并切换右侧对应录像。
    QTest.mouseClick(
        monitor.plate,
        Qt.MouseButton.LeftButton,
        pos=QPoint(max(2, monitor.plate.width() // 24), 8),
    )
    settle(qapp)
    assert monitor.plate.active_row == 1
    assert monitor.replay_card.isVisible() and not monitor.video_card.isVisible()
    assert monitor.replay_player.clip is not None or 1 not in monitor._recordings

    # 点孔进详情：原图、掩码文件存在，掩码能叠加
    tube = pending[0]
    click_well(monitor.plate, tube)
    assert window.current_route == "tube"
    detail = window.page("tube")
    assert isinstance(detail, TubeDetailPage) and detail.tube_no == tube
    assert wait_for(qapp, lambda: tube_page(window).images is not None, 30.0)
    images = detail.images
    assert images is not None and images.before is not None and images.after is not None
    media = context.database.media.list_for_experiment(experiment_id, kind=MediaKind.IMAGE)
    masks = [
        m for m in media if Path(m.path).name.startswith(MASK_PREFIX) and f"t{tube:02d}" in m.path
    ]
    assert len(masks) == 4 and all(Path(m.path).is_file() for m in masks)
    assert images.after.gel and images.after.tube
    assert detail.before_view.has_overlay_data()
    assert not detail.mask_overlay_visible()
    assert detail.mask_toggle.isHidden()
    assert detail.sequence_box.isVisible()

    # 返回监控时恢复原管位的孔板焦点和结果表选中行。
    detail.back_button.click()
    settle(qapp)
    assert window.current_route == "monitor"
    assert monitor.plate.current_tube() == tube
    assert monitor.view_model is not None
    tube_row = next(
        index for index, item in enumerate(monitor.view_model.tubes) if item.tube_no == tube
    )
    assert monitor.table.selected_rows() == [tube_row]

    # 实验与结果处理组可以复核，服务端与界面能力一致。
    assert detail.submit_button.isEnabled()
    # 同一普通用户继续复核：意见必填；全部处理后试验转可签署。
    for number, tube_no in enumerate(pending):
        assert window.open_tube(experiment_id, tube_no)
        detail = tube_page(window)
        assert wait_for(qapp, lambda: tube_page(window).images is not None, 30.0)
        assert detail.submit_button.isEnabled()
        if number == 0:
            check_judgment(qapp, detail, context.database.experiments.get(experiment_id), tube_no)  # type: ignore[arg-type]
        detail.positive_button.click()
        detail.submit_button.click()  # 没写意见
        assert detail.review_error.isVisibleTo(detail) and "必填" in detail.review_error.text()
        assert (
            context.database.experiments.get(experiment_id).results[tube_no].reviewed_by is None  # type: ignore[union-attr]
        )
        detail.note.setPlainText(f"复核意见 {number}")
        detail.submit_button.click()
        settle(qapp)
        row = context.database.experiments.get(experiment_id)
        assert row is not None
        result = row.results[tube_no]
        assert result.reviewed_interpretation is Interpretation.POSITIVE
        assert result.reviewed_by == "experimenter" and result.review_note == f"复核意见 {number}"
        assert result.auto_interpretation is Interpretation.PENDING_REVIEW  # 算法结果不被覆盖
        assert detail.verdict_title.text() == "阳性（人工）"
        assert "机器原判：" in detail.verdict_sub.text()
        # 提交后按钮保持选中状态，显示复核结果
        assert detail.positive_button.isChecked() and not detail.negative_button.isChecked()
    final = context.database.experiments.get(experiment_id)
    assert final is not None and final.state is ExperimentState.COMPLETED
    page = context.database.audit.query(
        AuditQuery(action=AuditAction.TUBE_REVIEWED), PageRequest(limit=100)
    )
    assert len(page.items) == len(pending)
    window.navigate("monitor")
    reopened = window.page("monitor")
    assert isinstance(reopened, MonitorPage)
    assert wait_for(qapp, lambda: "已完成" in reopened.badge.text())
    reviewed_tube = pending[0]
    assert reopened.plate.is_reviewed(reviewed_tube)
    reviewed_row = next(
        index
        for index, item in enumerate(reopened.view_model.tubes)  # type: ignore[union-attr]
        if item.tube_no == reviewed_tube
    )
    result_col = next(
        i for i, col in enumerate(reopened.table.model.columns) if col.key == "result"
    )
    assert (
        reopened.table.model.data(reopened.table.model.index(reviewed_row, result_col))
        == "阳性（人工）"
    )


def check_judgment(
    qapp: QApplication, detail: TubeDetailPage, experiment: Experiment, tube_no: int
) -> None:
    """判读过程卡：四个评分分项、加权和、阈值、三态到阴阳性；判读依据对话框列出映射。"""
    result = experiment.results[tube_no]
    basis = read_judgment(result.features)
    assert [t.feature for t in basis.terms] == list(SCORE_FEATURES)
    assert basis.total == pytest.approx(result.score, abs=1e-6)
    assert basis.thresholds is not None
    assert basis.thresholds.state_for(result.score or 0) is result.gel_state
    assert detail.score_bar.thresholds == basis.thresholds
    assert detail.judgment_cells[4][4].text() == f"{basis.total:.3f}"
    assert "→ 待复核" in detail.mapping_label.text()
    guide = detail.open_guide()
    settle(qapp)
    assert guide.isVisible()
    assert [r[1] for r in guide.mapping_rows] == ["阳性", "阴性"]
    guide.close()
    settle(qapp)


def test_default_judgment_guide_maps_partially_gelled_to_positive(qapp: QApplication) -> None:
    """默认映射下，判读依据对话框将部分凝固展示为阳性，并展示对齐 README 的判读步骤。"""
    from gelinspect.domain.interpretation import GelStateMapping
    from gelinspect.ui.pages.judgment_guide import JudgmentGuideDialog
    from gelinspect.ui.widgets.label import Label

    guide = JudgmentGuideDialog(GelStateMapping())
    assert [r[1] for r in guide.mapping_rows] == ["阳性", "阴性"]
    body_text = "\n".join(lbl.text() for lbl in guide.findChildren(Label))
    for keyword in (
        "fill_ratio_t0",
        "height_norm_t2",
        "curvature_t2",
        "0.60",
        "[0.595, 0.605]",
        "t2",
    ):
        assert keyword in body_text
    guide.deleteLater()
    settle(qapp)


def test_pending_review_machine_state_and_gel_inspection_detail_ui(
    qapp: QApplication, window: MainWindow, app_context: AppContext, tmp_path: Path
) -> None:
    """待复核管保留机器判读显示“阳性（待复核）”，单管页显示正确复核状态与改判流程。"""
    from datetime import UTC, datetime

    import cv2
    import numpy as np

    from gelinspect.domain.entities import Sample, TubeAssignment, TubeResult
    from gelinspect.domain.enums import (
        ExperimentType,
        GelState,
        ReviewStatus,
        TubeAnalysisStatus,
        TubeRole,
    )
    from gelinspect.domain.interpretation import GelStateMapping
    from gelinspect.ui.widgets.marks import StateCell, state_label
    from gelinspect.ui.widgets.plate_grid import well_accessible_name
    from tests.ui.conftest import sign_in

    assert state_label(WellState.POSITIVE, pending_review=True) == "阳性（待复核）"
    assert state_label(WellState.NEGATIVE, pending_review=True) == "阴性（待复核）"
    assert (
        StateCell(WellState.REVIEW, pending_review=True, machine_state=WellState.POSITIVE).label
        == "阳性（待复核）"
    )
    assert (
        well_accessible_name(
            3, WellState.REVIEW, pending_review=True, machine_state=WellState.NEGATIVE
        )
        == "3 号管，阴性（待复核）"
    )

    experiment_id = "EXP-20261226-PENDINGUI"
    t1, t2 = 1, 2
    crop_dir = tmp_path / "crops"
    crop_dir.mkdir(parents=True)
    t_pre_path = crop_dir / "t_pre.jpg"
    t2_path = crop_dir / "t2.jpg"
    cv2.imwrite(str(t_pre_path), np.full((80, 40, 3), 80, dtype=np.uint8))
    cv2.imwrite(str(t2_path), np.full((80, 40, 3), 160, dtype=np.uint8))

    r1 = TubeResult.from_analysis(
        tube_no=t1,
        status=TubeAnalysisStatus.OK,
        state=GelState.FULLY_GELLED,
        mapping=GelStateMapping(),
        score=0.602,
        review_required=True,
        message="综合得分位于复核区间",
        features={
            "review_required": True,
            "crop_paths": {"t_pre": str(t_pre_path), "t2": str(t2_path)},
            "extra": {"frame_pair_mode": "gel_inspection"},
        },
    )
    r2 = TubeResult.from_analysis(
        tube_no=t2,
        status=TubeAnalysisStatus.GEL_MISSING,
        state=GelState.NOT_GELLED,
        mapping=GelStateMapping(),
        score=0.0,
        review_required=False,
        message="未检测到凝胶，判为阴性",
        features={
            "review_required": False,
            "crop_paths": {"t_pre": str(t_pre_path), "t2": str(t2_path)},
            "extra": {"frame_pair_mode": "gel_inspection"},
        },
    )
    app_context.database.experiments.save(
        Experiment(
            experiment_id=experiment_id,
            experiment_type=ExperimentType.SENSITIVITY_CONFIRMATION,
            template_id="custom.pending",
            instrument_no="GI-001",
            operator="analyst",
            created_at=datetime.now(UTC),
            assignments=(
                TubeAssignment(
                    tube_no=t1,
                    sample=Sample(sample_id="s1", name="样品 1"),
                    role=TubeRole.SAMPLE,
                ),
                TubeAssignment(
                    tube_no=t2,
                    sample=Sample(sample_id="s2", name="样品 2"),
                    role=TubeRole.SAMPLE,
                ),
            ),
            state=ExperimentState.PENDING_REVIEW,
            results={t1: r1, t2: r2},
        )
    )
    sign_in(qapp, window, "analyst")
    assert window.open_experiment(experiment_id)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    settle(qapp)

    result_col = next(i for i, col in enumerate(monitor.table.model.columns) if col.key == "result")
    assert monitor.plate.state(t1) is WellState.REVIEW
    assert monitor.table.model.data(monitor.table.model.index(0, result_col)) == "阳性（待复核）"
    assert monitor.table.model.data(monitor.table.model.index(1, result_col)) == "阴性"
    monitor.plate.set_current_tube(t1)
    assert monitor.plate.accessibleDescription() == f"{t1} 号管，阳性（待复核）"

    assert window.open_tube(experiment_id, t1)
    detail = tube_page(window)
    assert wait_for(qapp, lambda: detail.images is not None)
    settle(qapp)
    assert detail.verdict_title.text() == "阳性（待复核）"
    assert detail.verdict_sub.text() == "机器判读：阳性 · 需要人工复核后才能签署"
    assert not hasattr(detail, "status_note")

    assert window.open_tube(experiment_id, t2)
    assert wait_for(qapp, lambda: detail.images is not None)
    settle(qapp)
    assert detail.verdict_title.text() == "阴性"
    assert detail.verdict_sub.text() == "机器判读"

    assert window.open_tube(experiment_id, t1)
    assert wait_for(qapp, lambda: detail.images is not None)
    detail.negative_button.click()
    detail.note.setPlainText("复核改判阴性")
    detail.submit_button.click()
    settle(qapp)
    assert detail.verdict_title.text() == "阴性（人工）"
    assert detail.verdict_sub.text() == "机器原判：阳性 · 已人工复核，以人工结论为准"
    stored_after = app_context.database.experiments.get(experiment_id)
    assert stored_after is not None
    assert stored_after.results[t1].review_status is ReviewStatus.REVIEWED
