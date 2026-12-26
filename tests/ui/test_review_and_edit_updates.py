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


def _seed_experiment(
    context: AppContext,
    *,
    exp_id: str = "EXP-20261224-UPDATE01",
    pending_tube: int = 2,
    sample_name_1: str = "样品A",
    state: ExperimentState | None = None,
) -> str:
    now = datetime.now(UTC)
    assignments = (
        TubeAssignment(
            tube_no=1,
            sample=Sample(sample_id="s1", name=sample_name_1, serial_no="SN-01", batch_no="B-01"),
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
        state=(
            state
            if state is not None
            else (
                ExperimentState.PENDING_REVIEW if pending_tube == 2 else ExperimentState.COMPLETED
            )
        ),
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


def test_c1_save_edit_data_commits_active_line_editor(
    qapp: QApplication, app_context: AppContext, tmp_path: Path
) -> None:
    """C1：单元格处于活跃 QLineEdit 编辑状态（未按回车、未失焦）时直接保存，能提交并持久化。"""
    from PySide6.QtWidgets import QLineEdit

    context = app_context
    exp_id = _seed_experiment(context, exp_id="EXP-20261226-C1", pending_tube=0)
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    bridge = EngineBridge(context.engine)
    monitor = MonitorPage(context.services(log_dir=tmp_path), bridge)
    monitor.set_session(session)
    try:
        monitor.show()
        assert monitor.open_experiment(exp_id)
        settle(qapp)
        assert monitor.start_edit_data()
        index = monitor.edit_table.model().index(0, 1)
        monitor.edit_table.setCurrentIndex(index)
        monitor.edit_table.edit(index)
        settle(qapp)
        editor = monitor.edit_table.viewport().findChild(QLineEdit)
        assert editor is not None
        editor.setText("活动编辑器新名称")
        assert monitor.save_edit_data()
        settle(qapp)
        exp = context.database.experiments.get(exp_id)
        assert exp is not None
        a1 = next(a for a in exp.assignments if a.tube_no == 1)
        assert a1.sample.name == "活动编辑器新名称"
    finally:
        monitor.shutdown()
        bridge.close()


def test_h3_edit_data_preserves_builtin_chinese_sample_name_in_english(
    qapp: QApplication,
    app_context: AppContext,
    tmp_path: Path,
    language: object,
) -> None:
    """H3：英文界面下编辑内置样品名“阳性对照”显示 Positive control，未修改保存保留原始中文。"""
    from gelinspect.ui.i18n import Language, LanguageManager

    assert isinstance(language, LanguageManager)
    context = app_context
    exp_id = _seed_experiment(
        context,
        exp_id="EXP-20261226-H3",
        pending_tube=0,
        sample_name_1="阳性对照",
    )
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    bridge = EngineBridge(context.engine)
    monitor = MonitorPage(context.services(log_dir=tmp_path), bridge)
    monitor.set_session(session)
    try:
        language.set_language(Language.EN, persist=False)
        settle(qapp)
        assert monitor.open_experiment(exp_id)
        settle(qapp)
        assert monitor.start_edit_data()
        assert monitor.edit_table.cell_text(0, 1) == "Positive control"
        assert monitor.save_edit_data()
        settle(qapp)
        exp = context.database.experiments.get(exp_id)
        assert exp is not None
        a1 = next(a for a in exp.assignments if a.tube_no == 1)
        assert a1.sample.name == "阳性对照"
        audit_page = context.database.audit.query(
            AuditQuery(experiment_id=exp_id, action=AuditAction.EXPERIMENT_EDITED),
            PageRequest(limit=10),
        )
        assert audit_page.total == 0
    finally:
        language.set_language(Language.ZH_CN, persist=False)
        monitor.shutdown()
        bridge.close()


def test_h7_stopped_disables_edit_and_m1_confirm_leave(
    qapp: QApplication,
    app_context: AppContext,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """H7-UI & M1：STOPPED 实验禁用编辑按钮；编辑中 is_dirty 为 True 且离开需确认。"""
    import pytest

    from gelinspect.ui.widgets.dialog import ConfirmDialog

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    context = app_context
    stopped_id = _seed_experiment(
        context,
        exp_id="EXP-20261226-H7STOP",
        pending_tube=0,
        state=ExperimentState.STOPPED,
    )
    done_id = _seed_experiment(
        context,
        exp_id="EXP-20261226-M1DONE",
        pending_tube=0,
        state=ExperimentState.COMPLETED,
    )
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    bridge = EngineBridge(context.engine)
    monitor = MonitorPage(context.services(log_dir=tmp_path), bridge)
    monitor.set_session(session)
    try:
        assert monitor.open_experiment(stopped_id)
        settle(qapp)
        assert not monitor.edit_data_button.isEnabled()
        assert not monitor.start_edit_data()

        assert monitor.open_experiment(done_id)
        settle(qapp)
        assert not monitor.is_dirty()
        assert monitor.start_edit_data()
        assert monitor.is_dirty()

        monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_a, **_k: False))
        assert not monitor.confirm_leave()
        assert monitor.is_dirty()

        monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_a, **_k: True))
        assert monitor.confirm_leave()
        assert not monitor.is_dirty()
    finally:
        monitor.shutdown()
        bridge.close()


def test_c3_on_locked_at_service_clears_created_id_and_reagent_inputs(
    qapp: QApplication,
    app_context: AppContext,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """C3：服务层发现试剂锁定时清除 _created_id 与 reagent_inputs，不卡死 reset()/confirm_leave。"""
    import pytest

    from gelinspect.domain.enums import ReagentKind
    from gelinspect.interfaces.traceability import ReagentInput
    from gelinspect.services.reagent_service import ReagentLockedError, ReagentScan, ScanOutcome
    from gelinspect.ui.pages.new_experiment import NewExperimentPage
    from gelinspect.ui.widgets.dialog import ConfirmDialog, NoticeDialog

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    context = app_context
    locked_id = _seed_experiment(
        context,
        exp_id="EXP-20261226-C3LOCK",
        pending_tube=0,
        state=ExperimentState.REAGENT_LOCKED,
    )
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    bridge = EngineBridge(context.engine)
    page = NewExperimentPage(context.services(log_dir=tmp_path), bridge)
    page.set_session(session)
    try:
        monkeypatch.setattr(NoticeDialog, "exec", lambda _self: 0)
        monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_a, **_k: True))
        bad_scan = ReagentScan(
            raw="EXPIRED-001",
            outcome=ScanOutcome.EXPIRED,
            message="试剂已过期",
            kind=ReagentKind.LAL_REAGENT,
            batch_no="EXPIRED-001",
        )
        page._created_id = locked_id
        page._scans[ReagentKind.LAL_REAGENT] = bad_scan
        page._draft.reagent_codes[ReagentKind.LAL_REAGENT] = "EXPIRED-001"
        page._draft.reagent_inputs[ReagentKind.LAL_REAGENT] = ReagentInput(
            raw_code="EXPIRED-001", batch_no="EXPIRED-001"
        )
        page._on_locked_at_service(ReagentLockedError({ReagentKind.LAL_REAGENT: bad_scan}))
        settle(qapp)

        assert page._created_id is None
        assert ReagentKind.LAL_REAGENT not in page._draft.reagent_inputs
        assert ReagentKind.LAL_REAGENT not in page._draft.reagent_codes
        assert page.reset() is True
        assert page.confirm_leave() is True
    finally:
        bridge.close()


def test_h5_tube_detail_catches_storage_busy_on_review_actions(
    qapp: QApplication,
    app_context: AppContext,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """H5：提交复核和“无需复核”遇到 StorageBusyError 时优雅展示 review_error，不抛异常。"""
    import pytest

    from gelinspect.interfaces.storage import StorageBusyError

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    context = app_context
    exp_id = _seed_experiment(context, exp_id="EXP-20261226-H5", pending_tube=2)
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    services = context.services(log_dir=tmp_path)
    page = TubeDetailPage(services)
    page.set_session(session)
    try:
        assert page.open_tube(exp_id, 2)
        settle(qapp)

        def _busy(*_args: object, **_kwargs: object) -> object:
            raise StorageBusyError("database is locked")

        monkeypatch.setattr(services.reviews, "review_tube", _busy)
        assert not page.submit_review()
        assert page.review_error.isVisibleTo(page) or bool(page.review_error.text())

        page.review_error.setVisible(False)
        monkeypatch.setattr(services.reviews, "accept_auto_result", _busy)
        assert not page.accept_auto_review()
        assert page.review_error.isVisibleTo(page) or bool(page.review_error.text())
    finally:
        page.shutdown()


def test_h8_tube_detail_loads_row_video_async_and_unloads_on_hide(
    qapp: QApplication,
    app_context: AppContext,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """H8：单管详情异步加载排翻转视频不阻塞 UI，隐藏页面时卸载回放句柄。"""
    import threading
    from types import SimpleNamespace

    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    context = app_context
    exp_id = _seed_experiment(context, exp_id="EXP-20261226-H8", pending_tube=2)
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    services = context.services(log_dir=tmp_path)
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    fake_clip = SimpleNamespace(
        frame_count=1,
        fps=10.0,
        duration_s=0.1,
        position=0,
        read_next=lambda: None,
        seek=lambda _idx: None,
        close=lambda: closed.set(),
    )

    def _slow_open_clip(*_args: object, **_kwargs: object) -> object:
        entered.set()
        release.wait(timeout=2.0)
        return fake_clip

    monkeypatch.setattr(services.media, "open_clip", _slow_open_clip)
    page = TubeDetailPage(services)
    page.set_session(session)
    try:
        page.show()
        assert page.open_tube(exp_id, 2)
        # open_tube 已返回且后台线程正在等待 release，没有阻塞主线程
        assert entered.wait(timeout=1.0)
        assert not release.is_set()
        release.set()
        settle(qapp, 10)
        page.hide()
        settle(qapp)
        assert page.row_replay_player.clip is None
    finally:
        release.set()
        page.shutdown()


def test_m6_edit_table_number_validator_uses_c_locale(qapp: QApplication) -> None:
    """M6-UI：EditTable 的 number 列 QDoubleValidator 使用 C locale。"""
    from PySide6.QtCore import QLocale
    from PySide6.QtGui import QDoubleValidator
    from PySide6.QtWidgets import QLineEdit, QStyleOptionViewItem

    from gelinspect.ui.widgets.edit_table import EditColumn, EditTable

    table = EditTable([EditColumn("数值", kind="number")])
    table.set_rows([["1.5"]])
    editor = table.itemDelegate().createEditor(
        table, QStyleOptionViewItem(), table.model().index(0, 0)
    )
    assert isinstance(editor, QLineEdit)
    validator = editor.validator()
    assert isinstance(validator, QDoubleValidator)
    assert validator.locale() == QLocale.c()
    state = validator.validate("1.5", 0)[0]  # type: ignore[index]
    assert state == QDoubleValidator.State.Acceptable


def test_monitor_alert_dedup_and_silenced_analysis_timeout(
    qapp: QApplication,
    window: object,
    app_context: AppContext,
) -> None:
    """监控页抑制同试验的重复 Toast，但保留其他试验 Toast；MonitorPage 忽略 ANALYSIS_TIMEOUT。"""
    from gelinspect.services.engine_types import AlertCode, AlertLevel, EngineAlert
    from gelinspect.ui.main_window import MainWindow
    from gelinspect.ui.widgets.toast import Toast
    from tests.ui.conftest import sign_in

    assert isinstance(window, MainWindow)
    exp_id = _seed_experiment(app_context, exp_id="EXP-20261226-ALERT", pending_tube=0)
    sign_in(qapp, window, "admin")
    assert window.open_experiment(exp_id)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    settle(qapp)

    for existing in window.findChildren(Toast):
        existing.close()
    settle(qapp)

    # 同试验的告警在监控页内联横幅显示，MainWindow 不再弹出 Toast
    same_alert = EngineAlert(
        exp_id,
        datetime.now(UTC),
        AlertLevel.WARNING,
        AlertCode.TEMPERATURE_EXCURSION,
        "温度偏离",
    )
    window._on_alert(same_alert)
    settle(qapp)
    assert not [t for t in window.findChildren(Toast) if t.isVisible()]

    # 不同试验的告警仍应弹出 Toast
    other_alert = EngineAlert(
        "EXP-OTHER-999",
        datetime.now(UTC),
        AlertLevel.WARNING,
        AlertCode.TEMPERATURE_EXCURSION,
        "其他试验温度偏离",
    )
    window._on_alert(other_alert)
    settle(qapp)
    assert any(t.isVisible() for t in window.findChildren(Toast))

    # MonitorPage 直接忽略 ANALYSIS_TIMEOUT
    monitor.alerts.clear()
    timeout_alert = EngineAlert(
        exp_id,
        datetime.now(UTC),
        AlertLevel.WARNING,
        AlertCode.ANALYSIS_TIMEOUT,
        "Row01 分析超过 15 秒",
        row_index=1,
    )
    monitor._on_alert(timeout_alert)
    settle(qapp)
    assert not monitor.alerts.active_keys()
