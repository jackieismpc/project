"""验证 5 项界面与业务更新：
1. 阴性结果实心绿色样式 + 人工复核黄色小三角角标；
2. 单管详情人工复核预选当前阴阳性结果；
3. “无需复核”按钮接受机器判读、不要求意见、不在数据与报告中标记为人工判读；
4. 单管详情翻转前/后 3 帧分别提示 + 所属排位置示意 + 翻转视频回放；
5. 实验监控页“编辑”实验数据记录，保存入库并同步到报告。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from gelinspect.app_context import AppContext
from gelinspect.domain.entities import Experiment, Sample, TubeAssignment, TubeResult
from gelinspect.domain.enums import (
    AuditAction,
    ExperimentType,
    GelState,
    Interpretation,
    ReviewStatus,
    TubeAnalysisStatus,
    TubeRole,
)
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import AuditQuery, PageRequest
from gelinspect.services.reporting.document import build_section
from gelinspect.ui.bridge import EngineBridge
from gelinspect.ui.pages.monitor_page import MonitorPage
from gelinspect.ui.pages.tube_detail_page import TubeDetailPage
from gelinspect.ui.theme.tokens import LIGHT
from gelinspect.ui.widgets.marks import WellState, paint_well
from tests.ui.conftest import DEMO_PASSWORDS, settle


def _seed_experiment(context: AppContext, *, pending_tube: int = 2) -> str:
    now = datetime.now(UTC)
    exp_id = "EXP-20261224-UPDATE01"
    assignments = (
        TubeAssignment(
            tube_no=1,
            sample=Sample(sample_id="s1", name="样品A", serial_no="SN-01", batch_no="B-01"),
            role=TubeRole.SAMPLE,
            dilution_factor=10.0,
            spiked_endotoxin=0.5,
        ),
        TubeAssignment(
            tube_no=2,
            sample=Sample(sample_id="s2", name="样品B", serial_no="SN-02", batch_no="B-02"),
            role=TubeRole.SAMPLE,
            dilution_factor=20.0,
            spiked_endotoxin=0.25,
        ),
    )
    results = {
        1: TubeResult(
            tube_no=1,
            analysis_status=TubeAnalysisStatus.OK,
            gel_state=GelState.FULLY_GELLED,
            auto_interpretation=Interpretation.POSITIVE,
            review_status=ReviewStatus.NOT_REQUIRED,
        ),
        2: TubeResult(
            tube_no=2,
            analysis_status=TubeAnalysisStatus.OK,
            gel_state=GelState.NOT_GELLED,
            auto_interpretation=Interpretation.NEGATIVE,
            review_status=ReviewStatus.PENDING if pending_tube == 2 else ReviewStatus.NOT_REQUIRED,
        ),
    }
    experiment = Experiment(
        experiment_id=exp_id,
        experiment_type=ExperimentType.LIMIT,
        template_id="custom.test",
        instrument_no="GI-001",
        operator="admin",
        created_at=now,
        assignments=assignments,
        state=ExperimentState.PENDING_REVIEW if pending_tube == 2 else ExperimentState.COMPLETED,
        results=results,
    )
    context.database.experiments.save(experiment)
    return exp_id


def test_negative_solid_green_and_yellow_triangle_review_badge(qapp: QApplication) -> None:
    assert QColor(LIGHT.colors.negative).green() > QColor(LIGHT.colors.negative).blue()
    assert QColor(LIGHT.colors.negative).green() > QColor(LIGHT.colors.negative).red()

    img = QImage(48, 48, QImage.Format.Format_ARGB32)
    img.fill(QColor("#FFFFFF"))
    painter = QPainter(img)
    paint_well(painter, QRectF(4, 4, 40, 40), WellState.NEGATIVE, LIGHT, manual=True)
    painter.end()

    # 孔中心必须是实心绿色（与阳性实心风格一致，不再是白底空心）
    center = img.pixelColor(24, 24)
    assert center == QColor(LIGHT.colors.negative)

    # 右上角区域存在黄色小三角角标像素
    badge = QColor(LIGHT.colors.review_badge)
    found_yellow = any(img.pixelColor(x, y) == badge for x in range(30, 46) for y in range(2, 18))
    assert found_yellow


def test_tube_detail_preselect_accept_auto_and_row_layout(
    qapp: QApplication, app_context: AppContext, tmp_path: Path
) -> None:
    context = app_context
    exp_id = _seed_experiment(context, pending_tube=2)
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    page = TubeDetailPage(context.services(log_dir=tmp_path))
    page.set_session(session)
    try:
        # 1 号管（阳性）自动预选“判为阳性”
        assert page.open_tube(exp_id, 1)
        settle(qapp)
        assert page.positive_button.isChecked()
        assert not page.negative_button.isChecked()
        assert page.sequence_before_label.text() == "翻转前 3 帧"
        assert page.sequence_after_label.text() == "翻转后 3 帧"
        assert "Row01" in page.row_position_meta.text()
        assert "1 号管" in page.row_position_meta.text()

        # 一侧无图、另一侧有窄图时，左右两框仍保持等宽（50% / 50%）
        page.resize(1280, 900)
        page.before_view.set_content(None)
        page.after_view.set_content(np.zeros((240, 40, 3), dtype=np.uint8))
        settle(qapp)
        assert abs(page.before_view.width() - page.after_view.width()) <= 2

        # 2 号管（阴性待复核）自动预选“判为阴性”
        assert page.open_tube(exp_id, 2)
        settle(qapp)
        assert page.negative_button.isChecked()
        assert not page.positive_button.isChecked()

        # 不填复核意见，直接点击“无需复核”
        assert page.note.toPlainText() == ""
        assert page.accept_auto_review()
        settle(qapp)

        exp = context.database.experiments.get(exp_id)
        assert exp is not None
        assert exp.state is ExperimentState.COMPLETED
        tube2 = exp.results[2]
        assert tube2.review_status is ReviewStatus.NOT_REQUIRED
        assert tube2.reviewed_interpretation is None
        assert tube2.final_interpretation is Interpretation.NEGATIVE

        # 报告中该管不标记为人工判读，也不为待复核
        section = build_section(
            exp,
            operator_name="admin",
            signer_name=None,
            started_at=exp.created_at,
            temperature_range=None,
        )
        row2 = next(r for r in section.rows if r.tube_no == 2)
        assert row2.reviewed is False
        assert row2.pending_review is False
        assert row2.interpretation is Interpretation.NEGATIVE
    finally:
        page.shutdown()


def test_monitor_edit_data_persists_and_syncs_to_report(
    qapp: QApplication, app_context: AppContext, tmp_path: Path
) -> None:
    context = app_context
    exp_id = _seed_experiment(context, pending_tube=0)
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    bridge = EngineBridge(context.engine)
    monitor = MonitorPage(context.services(log_dir=tmp_path), bridge)
    monitor.set_session(session)
    try:
        assert monitor.open_experiment(exp_id)
        settle(qapp)
        assert monitor.edit_data_button.isEnabled()

        assert monitor.start_edit_data()
        assert monitor.edit_table.isVisibleTo(monitor) or not monitor.table.isVisible()
        # 修改第 1 行（1 号管）的 5 个字段
        for col, value in (
            (1, "新样品名称"),
            (2, "SN-999"),
            (3, "LOT-888"),
            (4, "40"),
            (5, "1.25"),
        ):
            item = monitor.edit_table.item(0, col)
            assert item is not None
            item.setText(value)

        assert monitor.save_edit_data()
        settle(qapp)

        # 验证数据库已更新
        exp = context.database.experiments.get(exp_id)
        assert exp is not None
        a1 = next(a for a in exp.assignments if a.tube_no == 1)
        assert a1.sample.name == "新样品名称"
        assert a1.sample.serial_no == "SN-999"
        assert a1.sample.batch_no == "LOT-888"
        assert a1.dilution_factor == 40.0
        assert a1.spiked_endotoxin == 1.25

        # 验证实验报告数据已同步
        section = build_section(
            exp,
            operator_name="admin",
            signer_name=None,
            started_at=exp.created_at,
            temperature_range=None,
        )
        r1 = next(r for r in section.rows if r.tube_no == 1)
        assert r1.sample_name == "新样品名称"
        assert r1.serial_no == "SN-999"
        assert r1.batch_no == "LOT-888"
        assert r1.dilution_factor == 40.0
        assert r1.spiked_endotoxin == 1.25

        # 验证审计日志已写入
        audit_page = context.database.audit.query(
            AuditQuery(experiment_id=exp_id, action=AuditAction.EXPERIMENT_EDITED),
            PageRequest(limit=10),
        )
        assert audit_page.total == 1
    finally:
        monitor.shutdown()
        bridge.close()


def test_start_failure_reason_classification_and_no_duplicate_toast(
    qapp: QApplication, window: object
) -> None:
    from gelinspect.interfaces.device import DeviceConnectionError
    from gelinspect.interfaces.video import VideoOpenError
    from gelinspect.services.engine_run import EngineRun
    from gelinspect.services.engine_types import AlertCode, AlertLevel, EngineAlert
    from gelinspect.services.errors import ServiceError, ServiceErrorCode
    from gelinspect.ui.main_window import MainWindow
    from gelinspect.ui.widgets.toast import Toast
    from tests.ui.conftest import sign_in

    # 1. 启动失败原因细分，不再全部混成笼统的“请检查设备与磁盘空间”
    assert (
        EngineRun._start_failure_reason(
            ServiceError("磁盘空间不足", ServiceErrorCode.DISK_SPACE_LOW)
        )
        == "磁盘可用空间不足（低于 100 MB），请先清理磁盘空间后重试"
    )
    assert (
        EngineRun._start_failure_reason(VideoOpenError("camera busy"))
        == "相机或视频源启动失败，请检查相机连接与运行模式配置后重试"
    )
    assert (
        EngineRun._start_failure_reason(DeviceConnectionError("port closed"))
        == "仪器设备连接或初始化失败，请检查设备状态后重试"
    )

    # 2. 在“新建实验”页触发 START_FAILED 时，不再弹出重复的全局 Toast
    assert isinstance(window, MainWindow)
    sign_in(qapp, window, "admin")
    window.navigate("new")
    settle(qapp)
    for existing in window.findChildren(Toast):
        existing.close()
    settle(qapp)

    alert = EngineAlert(
        "EXP-TEST-001",
        datetime.now(UTC),
        AlertLevel.ERROR,
        AlertCode.START_FAILED,
        "启动失败",
        reason="相机或视频源启动失败，请检查相机连接与运行模式配置后重试",
    )
    window._on_alert(alert)
    settle(qapp)
    assert not [t for t in window.findChildren(Toast) if t.isVisible()]

    # 切到其他页面（如工作台）时，后台告警仍正常弹出全局 Toast
    window.navigate("dashboard")
    settle(qapp)
    window._on_alert(alert)
    settle(qapp)
    assert any(t.isVisible() for t in window.findChildren(Toast))

    # 分析超时告警前端绝不展示 Toast
    for existing in window.findChildren(Toast):
        existing.close()
    settle(qapp)
    timeout_alert = EngineAlert(
        "EXP-TEST-001",
        datetime.now(UTC),
        AlertLevel.WARNING,
        AlertCode.ANALYSIS_TIMEOUT,
        "Row01 分析超过 15 秒",
        row_index=1,
    )
    window._on_alert(timeout_alert)
    settle(qapp)
    assert not [t for t in window.findChildren(Toast) if t.isVisible()]
