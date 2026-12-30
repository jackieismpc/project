"""UI 与内存泄漏修复回归测试。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QWidget
from pytestqt.qtbot import QtBot
from shiboken6 import isValid

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import ExperimentType, Interpretation, ReagentKind
from gelinspect.domain.permissions import PermissionGroup
from gelinspect.interfaces.storage import ChainType, ChainVerification, ReportRecord
from gelinspect.interfaces.traceability import ReagentInput
from gelinspect.services.auth import AuthError, AuthErrorCode
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.template_service import TemplateDraft, TemplateItemInput
from gelinspect.services.user_settings import SettingsProblem, SettingsProblemCode
from gelinspect.ui.i18n import Language, LanguageManager, MemoryLanguageSettings
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.audit_page import AuditPage
from gelinspect.ui.pages.auth_pages import LoginMode, LoginPage
from gelinspect.ui.pages.monitor_images import ImagesTab
from gelinspect.ui.pages.monitor_page import MonitorPage
from gelinspect.ui.pages.new_experiment import (
    COL_LAMBDA,
    COL_SPIKE,
    STEP_CONFIRM,
    STEP_SAMPLES,
    NewExperimentPage,
)
from gelinspect.ui.pages.permission_picker import PermissionDialog
from gelinspect.ui.pages.reagents_page import ReagentsPage
from gelinspect.ui.pages.records_page import RecordsPage
from gelinspect.ui.pages.replay_dialog import ReplayDialog
from gelinspect.ui.pages.report_dialogs import BatchExportDialog
from gelinspect.ui.pages.reports_page import ReportsPage
from gelinspect.ui.pages.settings_page import SettingsPage
from gelinspect.ui.pages.template_editor import TemplateEditorDialog
from gelinspect.ui.pages.tube_detail_page import TubeDetailPage
from gelinspect.ui.pages.wizard_widgets import ReagentCard
from gelinspect.ui.widgets.app_shell import AppShell, MemoryShellSettings
from gelinspect.ui.widgets.quick_toolbar import QuickToolbar
from gelinspect.ui.widgets.replay_player import ReplayPlayer
from gelinspect.ui.widgets.side_nav import DEFAULT_NAV, SideNav
from gelinspect.ui.widgets.video_view import VideoView
from tests.ui.conftest import DEMO_PASSWORDS, settle, sign_in, wait_for
from tests.ui.monitor_helpers import start_sensitivity, wait_finished
from tests.ui.wizard_helpers import choose_template, click, open_wizard, pass_reagents


def _finish_experiment(app: QApplication, window: MainWindow, context: AppContext) -> str:
    monitor = start_sensitivity(app, window)
    experiment_id = monitor.experiment_id
    assert experiment_id is not None
    wait_finished(app, context)
    assert wait_for(app, lambda: monitor.view_model is not None and not monitor.view_model.live)
    operator = context.auth.login("experimenter", DEMO_PASSWORDS["experimenter"])
    stored = context.database.experiments.get(experiment_id)
    assert stored is not None
    for tube in stored.pending_review_tubes:
        context.reviews.review_tube(
            operator, experiment_id, tube, Interpretation.POSITIVE, "人工判阳性"
        )
    window.logout(confirm=False)
    settle(app)
    return experiment_id


def _reach_confirm(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> tuple[NewExperimentPage, AppContext]:
    # 给 admin 账号打开向导，确保有 TEMPLATE_MANAGE 权限
    page = open_wizard(qapp, window, "admin")
    choose_template(qapp, page, "灵敏度复核 (2λ:1)")
    pass_reagents(qapp, page)
    click(qapp, page.reagent_next)
    assert page.current_step() == STEP_SAMPLES
    click(qapp, page.sample_next)
    assert page.current_step() == STEP_CONFIRM
    return page, app_context


def test_confirm_step_template_error_banner_titles(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复制/保存模板失败显示对应标题，启动失败仍显示“无法启动”。"""
    page, _ = _reach_confirm(qapp, window, app_context)

    # 先创建一个同名自定义模板，再在确认页点击“复制模板”并输入同名
    session = window.session
    assert session is not None
    existing = page._services.templates.create_template(
        session,
        TemplateDraft(
            "3",
            ExperimentType.GENERAL,
            [TemplateItemInput("样品")],
        ),
    )
    page._load_templates(silent=True)

    monkeypatch.setattr(page, "_prompt_template_name", lambda _title, _default: existing.name)
    click(qapp, page.confirm_copy_template)
    assert page.start_banner.isVisible()
    assert page.start_banner.title.text() == "复制模板失败"
    assert existing.name in page.start_banner.detail.text()

    # 保存模板失败应显示“保存模板失败”
    def fail_save(*_args: object, **_kwargs: object) -> object:
        raise ServiceError("已有同名模板：3", ServiceErrorCode.TEMPLATE_NAME_DUPLICATE, name="3")

    monkeypatch.setattr(page._services.templates, "create_template", fail_save)
    monkeypatch.setattr(page._services.templates, "update_template", fail_save)
    click(qapp, page.confirm_save_template)
    assert page.start_banner.isVisible()
    assert page.start_banner.title.text() == "保存模板失败"

    # 启动失败仍保持“无法启动”
    def fail_start(*_args: object, **_kwargs: object) -> object:
        raise ServiceError("设备未连接", ServiceErrorCode.TEMPLATE_NOT_FOUND)

    monkeypatch.setattr(page._services.experiments, "start_experiment", fail_start)
    click(qapp, page.confirm_start)
    assert page.start_banner.isVisible()
    assert page.start_banner.title.text() == "无法启动"


def test_new_experiment_clears_col_spike_and_gates_render_confirm(
    qapp: QApplication,
    window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-18: 清空或输入非法 λ 倍数时同步清空外加内毒素；L7: 第 1/2 步输入不重建第 3 步控件。"""
    page = open_wizard(qapp, window, "admin")
    choose_template(qapp, page, "灵敏度复核 (2λ:1)")
    pass_reagents(qapp, page)
    click(qapp, page.reagent_next)
    assert page.current_step() == STEP_SAMPLES

    confirm_calls = 0
    orig_render_confirm = page._render_confirm

    def tracked_render_confirm() -> None:
        nonlocal confirm_calls
        confirm_calls += 1
        orig_render_confirm()

    monkeypatch.setattr(page, "_render_confirm", tracked_render_confirm)
    page.mvd_edit.setText("10")
    settle(qapp)
    assert confirm_calls == 0

    # 先确认第 0 行已有外加内毒素，再置空与置非法值
    assert page.sample_table.cell_text(0, COL_SPIKE) != ""
    page.sample_table.cell_item(0, COL_LAMBDA).setText("")
    assert page.sample_table.cell_text(0, COL_SPIKE) == ""

    page.sample_table.cell_item(0, COL_LAMBDA).setText("2")
    assert page.sample_table.cell_text(0, COL_SPIKE) != ""
    page.sample_table.cell_item(0, COL_LAMBDA).setText("-5")
    assert page.sample_table.cell_text(0, COL_LAMBDA) == ""
    assert page.sample_table.cell_text(0, COL_SPIKE) == ""

    # 进入第 3 步时应执行 _render_confirm
    click(qapp, page.sample_next)
    assert page.current_step() == STEP_CONFIRM
    assert confirm_calls >= 1


def test_reagent_card_manual_sensitivity_validation_and_calendar_expiry(
    qapp: QApplication,
) -> None:
    """M-18: 非法非数字灵敏度报错；有效期使用日历控件选择，不再要求手输格式。"""
    from datetime import date

    card = ReagentCard(ReagentKind.LAL_REAGENT)
    card.set_mode("manual")
    card.sensitivity_input.setText("not-a-number")
    payload = card.input_payload()
    assert isinstance(payload, ReagentInput)
    assert "标示灵敏度" in payload.validation_error

    card.expiry_input.set_value(date(2027, 6, 30))
    payload2 = card.input_payload()
    assert payload2.expiry_date == date(2027, 6, 30)
    assert "标示灵敏度" in payload2.validation_error


def test_app_shell_deleted_focus_widget_does_not_crash(qapp: QApplication) -> None:
    """H-8: 展开侧栏期间原焦点控件被销毁时，收起侧栏不崩溃且清理引用。"""
    content = QWidget()
    focus_child = QLineEdit(content)
    shell = AppShell(content, settings=MemoryShellSettings(), animations_enabled=False)
    shell.resize(1024, 700)
    shell.show()
    settle(qapp)

    focus_child.setFocus()
    settle(qapp)
    shell.open_nav(sticky=True, focus=True)
    settle(qapp)
    assert shell._restore_focus is focus_child

    focus_child.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(focus_child)

    shell.close_nav()
    settle(qapp)
    assert shell._restore_focus is None

    shell.open_nav(sticky=True, focus=True)
    shell.hide()
    assert shell._restore_focus is None
    shell.close()


def test_monitor_replay_dialog_lifecycle_and_live_return(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
) -> None:
    """H-9/H-11: ReplayDialog 不重复泄漏、切换/隐藏/关闭时释放；实时实验可从排回放退回实时视频。"""
    exp_done = _finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    fast_window.open_experiment(exp_done)
    monitor = fast_window.page("monitor")
    assert isinstance(monitor, MonitorPage)

    monitor.open_replay()
    first = monitor.replay_dialog()
    assert isinstance(first, ReplayDialog)
    assert first.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

    monitor.open_replay()
    second = monitor.replay_dialog()
    assert isinstance(second, ReplayDialog) and second is not first
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(first)

    monitor.hide()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert monitor.replay_dialog() is None
    monitor.show()
    settle(qapp)

    # H-11: 在实时视图下切到排回放，验证“返回实时视频”按钮与重复点击同排标题退回
    view = monitor.view_model
    assert view is not None
    live_view = replace(view, live=True)
    monitor._view = live_view
    monitor._selected_video_row = None
    monitor._render_video()
    assert monitor.video_card.isVisible()
    assert not monitor.replay_card.isVisible()

    # 点击第 1 排标题进入排回放
    monitor._on_row_title_activated(1)
    assert not monitor.video_card.isVisible()
    assert monitor.replay_card.isVisible()
    assert monitor.back_to_live_button.isVisible()
    assert monitor.back_to_live_button.text() == "返回实时视频"

    # 点击“返回实时视频”按钮退回实时视频
    click(qapp, monitor.back_to_live_button)
    assert monitor._selected_video_row is None
    assert monitor.replay_player.clip is None
    assert monitor.video_card.isVisible()
    assert not monitor.replay_card.isVisible()

    # 再次点击第 1 排，再点击同一排标题也可退回实时视频
    monitor._on_row_title_activated(1)
    assert monitor.replay_card.isVisible()
    monitor._on_row_title_activated(1)
    assert monitor._selected_video_row is None
    assert monitor.video_card.isVisible()


def test_images_tab_error_callback_clears_loading_state(
    qapp: QApplication,
    live_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-20: 缩略图后台读取失败时显示错误而非永远停留在“正在读取图像…”。"""
    media = live_context.media
    monkeypatch.setattr(media, "rows_with_images", lambda *_a, **_k: [1])

    def boom(*_a: object, **_k: object) -> object:
        raise OSError("disk read failed")

    monkeypatch.setattr(media, "row_thumbnails", boom)
    tab = ImagesTab(media)
    tab.show()
    tab.set_experiment(None, "EXP-IMG-ERR")
    settle(qapp)

    thumb = tab.thumb(1)
    assert thumb is not None
    deadline_ok = False
    for _ in range(50):
        qapp.processEvents()
        if thumb.loaded:
            deadline_ok = True
            break
    assert deadline_ok
    assert thumb.warning.isVisible()
    assert thumb.before._text == "图像读取失败"
    tab.shutdown()


def test_records_page_history_refresh_and_back_route_sync(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H-12: 重复导航 history 必刷新；报告返回按钮经 MainWindow.navigate 同步路由与标题。"""
    exp_id = _finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    assert fast_window.navigate("history")
    records = fast_window.page("history")
    assert isinstance(records, RecordsPage)

    refresh_calls = 0
    orig_refresh = records.history_page.refresh

    def counted_refresh() -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        orig_refresh()

    monkeypatch.setattr(records.history_page, "refresh", counted_refresh)
    # 即使已在 history 子页（stack=0），navigate("history") 也必须刷新
    assert fast_window.navigate("history")
    assert refresh_calls == 1

    # 打开报告后点返回列表，路由和窗口标题同步回 history
    assert fast_window.open_report(exp_id)
    assert fast_window.current_route == "reports"
    assert "报告" in fast_window.windowTitle()

    click(qapp, records.reports_page.back_to_list)
    assert fast_window.current_route == "history"
    assert records.active_tab == "history"
    assert "实验记录" in fast_window.windowTitle()


def test_lock_screen_logout_resets_lockout_and_closes_modals_and_replay(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
) -> None:
    """H-14 & H-15: 锁屏/退出重置锁定倒计时；锁屏关闭嵌套模态框与非模态回放窗口。"""
    exp_id = _finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    fast_window.open_experiment(exp_id)
    monitor = fast_window.page("monitor")
    assert isinstance(monitor, MonitorPage)

    # 打开非模态 ReplayDialog
    monitor.open_replay()
    replay = monitor.replay_dialog()
    if replay is not None:
        assert replay.isVisible()

    # 嵌套两个模态框
    d1 = QDialog(fast_window)
    d2 = QDialog(d1)
    d1.setModal(True)
    d2.setModal(True)
    d1.show()
    d2.show()
    settle(qapp)

    # 在锁屏页预先制造一个锁定倒计时，验证 lock_screen 会重置它
    fast_window.lock_page.start_lockout(30)
    assert fast_window.lock_page.is_locked_out()

    fast_window.lock_screen()
    settle(qapp)
    assert QApplication.activeModalWidget() is None
    assert not d1.isVisible() and not d2.isVisible()
    assert monitor.replay_dialog() is None
    assert not fast_window.lock_page.is_locked_out()
    assert fast_window.lock_page.password.isEnabled()

    # 再测试 LoginPage.set_mode 本身也会重置锁定状态
    fast_window.lock_page.start_lockout(25)
    assert fast_window.lock_page.is_locked_out()
    fast_window.lock_page.set_mode(LoginMode.LOGIN)
    assert not fast_window.lock_page.is_locked_out()
    assert fast_window.lock_page.submit_button.isEnabled()


def test_reports_page_failed_load_clears_stale_state_and_pager_buttons(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H-13 & L1: _load_experiment 失败清空旧状态；翻页按钮显示清晰文字。"""
    exp_id = _finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    assert fast_window.open_report(exp_id)
    records = fast_window.page("history")
    assert isinstance(records, RecordsPage)
    reports: ReportsPage = records.reports_page

    assert reports.prev_button.text() == "上一页"
    assert reports.next_button.text() == "下一页"
    assert reports.current_preview is not None

    # 模拟下一次加载失败
    def fail_preview(*_a: object, **_k: object) -> object:
        raise ServiceError("不可用", ServiceErrorCode.EXPERIMENT_NOT_FOUND)

    monkeypatch.setattr(fast_context.reports, "preview", fail_preview)
    assert not reports._load_experiment("MISSING-ID")
    assert reports.current_preview is None
    assert reports.current_record is None
    assert reports.last_verification is None
    assert not reports.preview_widget.isVisible()
    assert not reports.sign_button.isEnabled()
    assert not reports.export_button.isEnabled()


def test_batch_export_dialog_catches_oserror_cleanly(qapp: QApplication, tmp_path: Path) -> None:
    """M-6: BatchExportDialog 捕获 OSError 且恢复导出按钮状态。"""
    record = ReportRecord(
        report_id="R1",
        experiment_id="EXP-1",
        path=str(tmp_path / "r.pdf"),
        sha256="abc",
        created_by="admin",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        signed_by="admin",
        signed_at=datetime(2026, 1, 1, tzinfo=UTC),
        certificate_sha256="cert",
        language="zh_CN",
    )

    def raise_oserror(_ids: object, _dir: str) -> object:
        raise OSError("/secret/raw/path: Permission denied")

    dialog = BatchExportDialog([record], raise_oserror)  # type: ignore[arg-type]
    dialog.show()
    dialog.directory.setText(str(tmp_path))
    dialog._run()
    assert dialog.export_button.isEnabled()
    assert dialog.result_label.isVisible()
    assert "/secret/raw/path" not in dialog.result_label.text()
    dialog.close()
    dialog.deleteLater()


def test_tube_detail_page_clears_sequence_views(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
) -> None:
    """M-17: open_tube / _on_images_failed / shutdown 清空全部 6 个序列帧视图。"""
    exp_id = _finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    page = TubeDetailPage(fast_context.services())
    page.set_session(fast_window.session)
    assert page.open_tube(exp_id, 1)
    settle(qapp)

    # 人为给 6 个序列帧塞入图像，再测试失败与清理
    dummy = QImage(8, 8, QImage.Format.Format_RGB888)
    for view in page.sequence_views:
        view.set_image(dummy)
        assert view.image() is not None

    page._on_images_failed(RuntimeError("boom"))
    assert all(v.image() is None for v in page.sequence_views)

    for view in page.sequence_views:
        view.set_image(dummy)
    page.shutdown()
    assert page.images is None
    assert all(v.image() is None for v in page.sequence_views)


def test_misc_admin_and_widget_fixes(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖 M-19, M-4, M-20, L2, L3, L4, L5, L6 等修复。"""
    # M-19 PermissionDialog: 密码先于权限校验，密码失败不触发权限提交
    perm_called = False

    def submit_perms(_groups: object) -> None:
        nonlocal perm_called
        perm_called = True

    def submit_pw(_pw: str) -> None:
        raise AuthError("弱密码", AuthErrorCode.PASSWORD_TOO_WEAK)

    pd = PermissionDialog(
        "u1",
        frozenset({PermissionGroup.VIEW}),
        submit_perms,
        submit_password=submit_pw,
    )
    pd.show()
    pd.password_edit.setText("123")
    pd.confirm_password_edit.setText("123")
    pd.submit()
    assert not perm_called
    assert pd.error.isVisible()
    pd.close()
    pd.deleteLater()

    # L4 TemplateEditorDialog: 删管再加管不继承被删管的 sample_batch_no
    editor = TemplateEditorDialog(
        lambda d: d,  # type: ignore[arg-type,return-value]
        initial=TemplateDraft(
            "t",
            ExperimentType.GENERAL,
            [
                TemplateItemInput("S1", sample_batch_no="B1"),
                TemplateItemInput("S2", sample_batch_no="B2"),
            ],
            tube_numbers=(1, 2),
        ),
    )
    editor.table.selectRow(1)
    editor._remove_row()
    editor._add_row()
    result_draft = editor.draft()
    assert [item.sample_batch_no for item in result_draft.items] == ["B1", ""]
    editor.deleteLater()

    # L3 ReagentsPage: _render() 后清除 _focused_batch
    reagents = ReagentsPage(app_context.services())
    reagents.focus_batch(ReagentKind.LAL_REAGENT.value, "LAL2606A")
    assert reagents._focused_batch is None
    reagents.deleteLater()

    # L5 AuditPage: 离开并重入 AuditPage 时重置验证状态，不被卡住
    sign_in(qapp, window, "admin")
    audit = AuditPage(app_context.services())
    audit.set_session(window.session)
    audit.show()
    settle(qapp)

    def slow_verify(_s: object, _cb: object) -> ChainVerification:
        return ChainVerification(ok=True, checked=0, chain_type=ChainType.SHA256)

    monkeypatch.setattr(app_context.audit, "verify_chain", slow_verify)
    audit.verify_integrity()
    assert not audit.verify_button.isEnabled()
    audit.hide()
    assert audit.verify_button.isEnabled()
    assert not audit.verifying
    audit.shutdown()
    audit.deleteLater()

    # L6 SettingsPage: 未知字段名不 KeyError，且 _refresh_diagnostics_hint 不重写字段标签
    settings = SettingsPage(app_context.services())
    settings.fields["instrument_no"].label.setText("CUSTOM_LABEL")
    settings._refresh_diagnostics_hint()
    assert settings.fields["instrument_no"].label.text() == "CUSTOM_LABEL"
    settings._show_problems(
        [SettingsProblem("incubation_minutes", SettingsProblemCode.NOT_A_NUMBER)]
    )
    assert settings.save_message.text() != ""
    settings.shutdown()
    settings.deleteLater()

    # M-4 VideoView: set_image(None) 清空 _scaled_cache
    vv = VideoView()
    vv.resize(200, 120)
    img = QImage(32, 32, QImage.Format.Format_RGB888)
    img.fill(Qt.GlobalColor.red)
    vv.set_image(img)
    vv.grab()
    assert vv._scaled_cache is not None
    vv.set_image(None)
    assert vv._scaled_cache is None

    # M-20 ReplayPlayer: unload / hideEvent 停止 _seek_timer 并清除 _pending_seek
    rp = ReplayPlayer()
    rp.show()
    rp._pending_seek = 5
    rp._seek_timer.start()
    rp.unload()
    assert not rp._seek_timer.isActive()
    assert rp._pending_seek is None
    rp._pending_seek = 3
    rp._seek_timer.start()
    rp.hide()
    assert not rp._seek_timer.isActive()
    assert rp._pending_seek is None
    rp.close()

    # M-19 SideNav: 点击后由外部确认，未调用 set_current 前不永久切换选中
    nav = SideNav(DEFAULT_NAV)
    nav.set_current("dashboard")
    nav._on_clicked("history")
    assert nav.current() == "dashboard"

    # M-19 QuickToolbar: set_experiment_active 更新 accent 属性
    toolbar = QuickToolbar()
    toolbar.set_experiment_active(True)
    assert toolbar.button("current_experiment").property("accent") is True
    toolbar.set_experiment_active(False)
    assert toolbar.button("current_experiment").property("accent") is False

    # L2 LanguageManager: 加载失败不卸载现有翻译器
    lang = LanguageManager(qapp, settings=MemoryLanguageSettings(), compile_missing=False)
    lang._compiled = {Language.EN: tmp_path / "missing.qm"}
    # 先确保可用列表里包含 EN（模拟编译文件被删）
    assert not lang.set_language(Language.EN, persist=False)
    assert lang.current is Language.ZH_CN

    # 覆盖 _unused LoginPage standalone
    lp = LoginPage()
    lp.start_lockout(10)
    lp.reset()
    assert not lp.is_locked_out()


def test_replay_player_pause_icon_switches_with_playback(qapp: QApplication, qtbot: QtBot) -> None:
    """pause.svg 存在，且 ReplayPlayer 播放/暂停时按钮图标在 play 与 pause 之间切换。"""
    import numpy as np

    from gelinspect.ui.widgets.button import Button, ButtonVariant
    from gelinspect.ui.widgets.icons import ICON_DIR, IconLoader, available_icons

    assert (ICON_DIR / "pause.svg").is_file()
    assert "pause" in available_icons()
    assert not IconLoader.pixmap("pause", 18, "ink").isNull()

    btn = Button("test", ButtonVariant.PRIMARY, icon="play")
    qtbot.addWidget(btn)
    btn.set_icon("pause")
    assert btn._icon_name == "pause" and not btn.icon().isNull()
    btn.set_icon(None)
    assert btn._icon_name is None and btn.icon().isNull()

    class _FakeClip:
        def __init__(self) -> None:
            self.fps = 10.0
            self.frame_count = 5
            self.duration_s = 0.5
            self.position = 0

        def read_next(self) -> object:
            if self.position >= self.frame_count:
                return None
            self.position += 1
            return np.zeros((16, 16, 3), dtype=np.uint8)

        def seek(self, index: int) -> None:
            self.position = index

        def close(self) -> None:
            pass

    player = ReplayPlayer()
    qtbot.addWidget(player)
    player.load(_FakeClip(), autoplay=False)
    assert not player.is_playing
    assert player.play_button._icon_name == "play"
    assert player.play_button.text() == "播放"

    player.play()
    assert player.is_playing
    assert player.play_button._icon_name == "pause"
    assert player.play_button.text() == "暂停"

    player.pause()
    assert not player.is_playing
    assert player.play_button._icon_name == "play"
    assert player.play_button.text() == "播放"
    player.unload()


def test_images_tab_keeps_compact_vertical_spacing_for_single_row(
    qapp: QApplication,
    qtbot: QtBot,
    live_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ImagesTab 在仅有单排时保持底部 stretch 与 Maximum 纵向策略，不拉大中间空白。"""
    from PySide6.QtWidgets import QSizePolicy

    from gelinspect.services.media_service import RowThumbnails

    media = live_context.media
    monkeypatch.setattr(media, "rows_with_images", lambda *_a, **_k: [1])
    monkeypatch.setattr(
        media,
        "row_thumbnails",
        lambda *_a, **_k: RowThumbnails(row_index=1, before=None, after=None, warnings=()),
    )

    tab = ImagesTab(media)
    qtbot.addWidget(tab)
    tab.resize(800, 900)
    tab.show()
    tab.set_experiment(None, "EXP-IMG-COMPACT")
    settle(qapp)

    thumb = tab.thumb(1)
    assert thumb is not None
    assert thumb.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Maximum
    assert thumb.title.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Fixed
    last_item = tab.body.itemAt(tab.body.count() - 1)
    assert last_item is not None and last_item.spacerItem() is not None
    assert wait_for(qapp, lambda: thumb.loaded)
    settle(qapp)
    assert thumb.height() < 400
    tab.shutdown()


def test_reports_page_zoom_controls(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
) -> None:
    """ReportsPage 分页栏中的缩放与适应宽度控件可正常联动预览缩放。"""
    from PySide6.QtPrintSupport import QPrintPreviewWidget

    exp_id = _finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    assert fast_window.open_report(exp_id)
    records = fast_window.page("history")
    assert isinstance(records, RecordsPage)
    reports: ReportsPage = records.reports_page

    assert reports.zoom_out_button.text() == "缩小"
    assert reports.zoom_in_button.text() == "放大"
    assert reports.fit_width_button.text() == "适应宽度"

    base_zoom = reports.preview_widget.zoomFactor()
    assert reports.zoom_label.text() == f"{round(base_zoom * 100)}%"

    click(qapp, reports.zoom_in_button)
    zoomed_in = reports.preview_widget.zoomFactor()
    assert zoomed_in > base_zoom
    assert reports.zoom_label.text() == f"{round(zoomed_in * 100)}%"

    click(qapp, reports.zoom_out_button)
    zoomed_out = reports.preview_widget.zoomFactor()
    assert zoomed_out < zoomed_in
    assert reports.zoom_label.text() == f"{round(zoomed_out * 100)}%"

    click(qapp, reports.fit_width_button)
    assert reports.preview_widget.zoomMode() == QPrintPreviewWidget.ZoomMode.FitToWidth
    assert reports.zoom_label.text() == f"{round(reports.preview_widget.zoomFactor() * 100)}%"


def test_notification_banners_and_toast_are_closable(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    """外部 PDF 验签条、设置横幅、新建实验横幅及 Toast 均可点击关闭。"""
    from PySide6.QtWidgets import QWidget

    from gelinspect.ui.pages.history_page import HistoryPage
    from gelinspect.ui.pages.new_experiment import STEP_REAGENTS
    from gelinspect.ui.widgets.alert_stack import AlertStack
    from gelinspect.ui.widgets.toast import Toast

    wizard = open_wizard(qapp, window, "admin")
    services = app_context.services()

    # 1. HistoryPage 外部 PDF 验签提示条
    history = HistoryPage(services)
    history.show()
    history.import_result.setText("数字签名有效，但不是本系统已知报告。")
    history.import_open.setVisible(True)
    history.import_card.setVisible(True)
    assert history.import_card.isVisible() and history.import_close.isVisible()
    click(qapp, history.import_close)
    assert not history.import_card.isVisible()
    assert history.import_result.text() == ""
    assert not history.import_open.isVisible()
    history.close()

    # 2. SettingsPage 状态横幅
    settings = SettingsPage(services)
    settings.show()
    settings._editable = False
    settings._apply_enabled()
    assert settings.banner.isVisible() and settings.banner.close_button.isVisible()
    click(qapp, settings.banner.close_button)
    assert not settings.banner.isVisible()
    settings._apply_enabled()  # 同一状态重绘时不反复弹出
    assert not settings.banner.isVisible()
    settings.close()

    # 3. NewExperimentPage start_banner & lock_banner
    wizard._show_step(STEP_CONFIRM)
    wizard._starting = True
    wizard._render_start_state()
    assert wizard.start_banner.isVisible() and not wizard.start_banner.close_button.isVisible()
    wizard._starting = False
    wizard._start_error = "设备未连接"
    wizard._render_start_state()
    assert wizard.start_banner.isVisible() and wizard.start_banner.close_button.isVisible()
    click(qapp, wizard.start_banner.close_button)
    assert not wizard.start_banner.isVisible()
    assert wizard._start_error is None

    wizard._show_step(STEP_REAGENTS)
    wizard._show_banner_error("临时提示")
    assert wizard.lock_banner.isVisible() and wizard.lock_banner.close_button.isVisible()
    click(qapp, wizard.lock_banner.close_button)
    assert not wizard.lock_banner.isVisible()

    # 4. Toast 可手动关闭
    host = QWidget()
    host.resize(800, 600)
    host.show()
    toast = Toast.show_message(host, "可关闭提示", timeout_ms=0)
    assert toast.isVisible() and toast.close_button.isVisible()
    click(qapp, toast.close_button)
    settle(qapp)
    assert not toast.isVisible()
    host.close()

    # 5. AlertStack 横幅关闭按钮具备提示文本
    stack = AlertStack()
    stack.post("temp", "warning", "温度偏高")
    banner = next(iter(stack._widgets.values()))
    assert banner.close_button.toolTip() == "关闭"
