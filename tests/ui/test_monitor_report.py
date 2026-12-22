"""监控页报告预览：真实分页、延迟加载、刷新、错误恢复及上下文隔离。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtPrintSupport import QPrintPreviewWidget
from PySide6.QtWidgets import QApplication, QGraphicsView
from pytestqt.qtbot import QtBot

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import PermissionGroup
from gelinspect.services.auth import Session
from gelinspect.services.reporting.texts import ReportLanguage
from gelinspect.ui.i18n import Language, LanguageManager
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.monitor_page import TAB_DATA, TAB_REPORT, MonitorPage
from gelinspect.ui.pages.monitor_report import MonitorReportPreview
from tests.services.reporting.test_rendering import big_experiment
from tests.ui.conftest import DEMO_PASSWORDS, settle, sign_in
from tests.ui.test_layout_languages import overflow_report, use


def prepare(context: AppContext, tubes: int = 18) -> tuple[Session, str]:
    experiment = big_experiment(tubes)
    context.database.experiments.save(experiment)
    session = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    return session, experiment.experiment_id


def test_read_only_session_can_render_monitor_preview(
    qtbot: QtBot, qapp: QApplication, app_context: AppContext
) -> None:
    experiment = big_experiment(18)
    app_context.database.experiments.save(experiment)
    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    user = app_context.database.users.get_by_username("experimenter")
    assert user is not None
    app_context.users.set_permission_groups(admin, user.user_id, frozenset({PermissionGroup.VIEW}))
    session = app_context.auth.login("experimenter", DEMO_PASSWORDS["experimenter"])
    pane = MonitorReportPreview(app_context.reports)
    qtbot.addWidget(pane)
    pane.show()
    pane.set_context(session, experiment.experiment_id, 1)
    pane.set_active(True)
    settle(qapp)
    assert pane.current_preview is not None
    assert pane.preview_widget.pageCount() > 0


@pytest.mark.parametrize("tubes", [18, 96])
def test_preview_is_real_paginated_and_matches_report_center(
    qtbot: QtBot, qapp: QApplication, app_context: AppContext, tmp_path: Path, tubes: int
) -> None:
    session, experiment_id = prepare(app_context, tubes)
    pane = MonitorReportPreview(app_context.reports)
    qtbot.addWidget(pane)
    pane.resize(850, 700)
    pane.show()
    pane.set_context(session, experiment_id, 1)
    assert pane.current_preview is None  # 尚未进入报告页签，不排版
    pane.set_active(True)
    settle(qapp)
    assert pane.current_preview is not None
    assert pane.current_preview.digest == app_context.reports.preview(session, experiment_id).digest
    count = pane.preview_widget.pageCount()
    assert count >= (3 if tubes == 96 else 1)
    assert not hasattr(pane, "pages") and not hasattr(pane, "overview_button")
    assert pane.preview_widget.isVisible()
    assert pane.preview_widget.viewMode() == QPrintPreviewWidget.ViewMode.SinglePageView
    assert pane.preview_widget.zoomMode() == QPrintPreviewWidget.ZoomMode.FitToWidth
    assert pane.toolbar.isVisible()
    assert not pane.message.isVisible()
    # 检查实际纸面区域有文字笔画，不能仅断言pageCount存在。
    settle(qapp)
    view = pane.preview_widget.findChild(QGraphicsView)
    assert view is not None
    image = view.viewport().grab().toImage()
    assert not image.isNull()
    colors = [
        image.pixelColor(x, y)
        for x in range(20, image.width() - 20, 3)
        for y in range(20, image.height() - 20, 3)
    ]
    assert sum(c.lightness() > 240 for c in colors) > 100
    assert sum(c.lightness() < 80 for c in colors) > 20
    assert pane.grab().save(str(tmp_path / f"monitor-report-{tubes}.png"))


def test_switch_language_experiment_and_logout_clear_old_content(
    qtbot: QtBot, app_context: AppContext
) -> None:
    session, experiment_id = prepare(app_context)
    pane = MonitorReportPreview(app_context.reports)
    qtbot.addWidget(pane)
    pane.set_context(session, experiment_id, 1)
    pane.set_active(True)
    assert pane.current_preview is not None
    pane.set_active(False)
    pane.set_ui_language("en")
    assert pane.current_preview is None and pane.preview_widget.isHidden()
    pane.set_active(True)
    assert pane.current_preview is not None
    assert pane.current_preview.language is ReportLanguage.EN
    pane.set_context(session, "missing-experiment", 2)
    assert pane.current_preview is None and pane.preview_widget.isHidden()
    pane.refresh()
    assert pane.current_preview is None and pane.message.text()
    pane.set_context(None, None, None)
    pane.refresh()
    assert pane.current_preview is None


def test_paint_failure_is_logged_and_retry_recovers(
    qtbot: QtBot,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, experiment_id = prepare(app_context)
    pane = MonitorReportPreview(app_context.reports)
    qtbot.addWidget(pane)
    pane.set_context(session, experiment_id, 1)
    original = app_context.reports.paint

    def broken(*args: object) -> int:
        raise RuntimeError("injected paint failure")

    monkeypatch.setattr(app_context.reports, "paint", broken)
    pane.set_active(True)
    assert pane.current_preview is None
    assert pane.preview_widget.isHidden()
    assert pane.toolbar.isHidden()
    assert "刷新预览" in pane.message.text()
    assert "REPORT_PREVIEW_PAINT_FAILED" in caplog.text
    assert "injected paint failure" in caplog.text
    assert pane.refresh_button.isEnabled()
    monkeypatch.setattr(app_context.reports, "paint", original)
    pane.refresh_button.click()
    assert pane.current_preview is not None
    assert not pane.preview_widget.isHidden() and pane.preview_widget.pageCount() > 0
    assert not pane.toolbar.isHidden()
    assert not pane.message.text()
    assert pane.message.isHidden()


def test_failed_load_does_not_keep_old_preview(qtbot: QtBot, app_context: AppContext) -> None:
    session, experiment_id = prepare(app_context)
    pane = MonitorReportPreview(app_context.reports)
    qtbot.addWidget(pane)
    pane.set_context(session, experiment_id, 1)
    pane.set_active(True)
    assert pane.current_preview is not None
    pane.set_active(False)
    app_context.auth.logout(session)
    pane.set_active(True)
    assert pane.current_preview is None
    assert pane.preview_widget.isHidden()
    assert pane.message.text()


def test_monitor_tab_opens_current_experiment_and_cancels_pending_refresh(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    _, experiment_id = prepare(app_context)
    sign_in(qapp, window, "admin")
    assert window.open_experiment(experiment_id)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    assert monitor.report_preview.current_preview is None
    monitor.tabs.set_current(TAB_REPORT)
    settle(qapp)
    preview = monitor.report_preview.current_preview
    assert preview is not None and preview.experiment_id == experiment_id
    monitor.report_preview.set_ui_language("en")
    monitor.tabs.set_current(TAB_DATA)
    settle(qapp)
    assert not monitor.report_preview._timer.isActive()
    monitor.tabs.set_current(TAB_REPORT)
    assert monitor.report_preview.current_preview is not None
    assert monitor.report_preview.current_preview.language is ReportLanguage.EN
    monitor.shutdown()
    assert monitor.report_preview.current_preview is None
    assert not monitor.report_preview._timer.isActive()


@pytest.mark.parametrize("size", [(1024, 700), (1280, 800)])
@pytest.mark.parametrize("lang", list(Language))
def test_monitor_report_layout_and_language(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    language: LanguageManager,
    size: tuple[int, int],
    lang: Language,
) -> None:
    _, experiment_id = prepare(app_context)
    use(window, language, lang, size)
    sign_in(qapp, window, "admin")
    assert window.open_experiment(experiment_id)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    monitor.tabs.set_current(TAB_REPORT)
    settle(qapp)
    assert monitor.report_preview.current_preview is not None
    assert monitor.report_preview.current_preview.language.value == lang.value
    assert (
        monitor.report_open.parentWidget() is monitor.report_preview.refresh_button.parentWidget()
    )
    assert (
        monitor.report_open.geometry().center().y()
        == monitor.report_preview.refresh_button.geometry().center().y()
    )
    assert overflow_report(window) == []


def test_monitor_report_export_pdf_unsigned_and_signed_and_print(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    tmp_path: Path,
) -> None:
    from PySide6.QtPrintSupport import QPrinter

    from gelinspect.domain.enums import AuditAction
    from gelinspect.interfaces.storage import AuditQuery, PageRequest

    _, experiment_id = prepare(app_context)
    sign_in(qapp, window, "admin")
    assert window.open_experiment(experiment_id)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    monitor.tabs.set_current(TAB_REPORT)
    settle(qapp)

    # 1. 未签署时导出 PDF
    unsigned_pdf = tmp_path / "unsigned.pdf"
    written = monitor.export_pdf_to(unsigned_pdf)
    assert written == unsigned_pdf and unsigned_pdf.read_bytes().startswith(b"%PDF-")

    # 2. 打印当前预览报告
    printed_pdf = tmp_path / "printed.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(printed_pdf))
    pages = monitor.print_to(printer)
    assert pages >= 1 and printed_pdf.read_bytes().startswith(b"%PDF-")
    prints = app_context.database.audit.query(
        AuditQuery(experiment_id=experiment_id, action=AuditAction.REPORT_PRINTED),
        PageRequest(limit=10),
    ).items
    assert len(prints) >= 1

    # 3. 签署后导出 PDF（直接导出已签名的正式 PDF 原件）
    from tests.signature_helper import make_test_signature_png

    assert window.session is not None
    app_context.users.set_own_signature(
        window.session, make_test_signature_png("管理员"), source="upload"
    )
    signed = app_context.reports.sign(window.session, experiment_id, DEMO_PASSWORDS["admin"])
    signed_pdf = tmp_path / "signed.pdf"
    written_signed = monitor.export_pdf_to(signed_pdf)
    assert written_signed == signed_pdf
    assert (
        signed_pdf.read_bytes() == (app_context.config.data_dir / signed.record.path).read_bytes()
    )

    # 4. 无打印与导出权限的用户（experimenter）禁用导出和打印按钮
    assert window.logout(confirm=False)
    sign_in(qapp, window, "experimenter")
    assert window.open_experiment(experiment_id)
    monitor2 = window.page("monitor")
    assert isinstance(monitor2, MonitorPage)
    monitor2.tabs.set_current(TAB_REPORT)
    settle(qapp)
    assert not monitor2.export_pdf_button.isEnabled()
    assert not monitor2.print_button.isEnabled()


def test_monitor_report_pagination_and_zoom(
    qtbot: QtBot, qapp: QApplication, app_context: AppContext
) -> None:
    session, experiment_id = prepare(app_context, tubes=96)
    pane = MonitorReportPreview(app_context.reports)
    qtbot.addWidget(pane)
    pane.resize(850, 700)
    pane.show()
    pane.set_context(session, experiment_id, 1)
    pane.set_active(True)
    settle(qapp)

    total = pane.preview_widget.pageCount()
    assert total >= 3
    assert pane.page_label.text() == f"1 / {total}"
    assert not pane.prev_button.isEnabled()
    assert pane.next_button.isEnabled()

    pane.next_button.click()
    settle(qapp)
    assert pane.preview_widget.currentPage() == 2
    assert pane.page_label.text() == f"2 / {total}"
    assert pane.prev_button.isEnabled()

    pane.prev_button.click()
    settle(qapp)
    assert pane.preview_widget.currentPage() == 1
    assert pane.page_label.text() == f"1 / {total}"

    base_zoom = pane.preview_widget.zoomFactor()
    assert pane.zoom_label.text() == f"{round(base_zoom * 100)}%"

    pane.zoom_in_button.click()
    settle(qapp)
    zoomed_in = pane.preview_widget.zoomFactor()
    assert zoomed_in > base_zoom
    assert pane.zoom_label.text() == f"{round(zoomed_in * 100)}%"

    pane.zoom_out_button.click()
    settle(qapp)
    zoomed_out = pane.preview_widget.zoomFactor()
    assert zoomed_out < zoomed_in
    assert pane.zoom_label.text() == f"{round(zoomed_out * 100)}%"

    pane.fit_width_button.click()
    settle(qapp)
    assert pane.preview_widget.zoomMode() == QPrintPreviewWidget.ZoomMode.FitToWidth
    assert pane.zoom_label.text() == f"{round(pane.preview_widget.zoomFactor() * 100)}%"

    for _ in range(20):
        pane._zoom_in()
    assert pane.preview_widget.zoomFactor() <= 3.0
    for _ in range(30):
        pane._zoom_out()
    assert pane.preview_widget.zoomFactor() >= 0.35

    pane.clear()
    assert pane.toolbar.isHidden()
    assert pane.message.isHidden()


def test_monitor_report_embedded_controls_single_scrollbar_and_pagination(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    """监控页报告预览：翻页缩放工具栏常驻操作行中间、无外层双滚动条、上下页切换真实翻页。"""
    _, experiment_id = prepare(app_context, tubes=96)
    window.resize(1280, 800)
    sign_in(qapp, window, "admin")
    assert window.open_experiment(experiment_id)
    settle(qapp, 8)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)

    monitor.tabs.set_current(TAB_REPORT)
    settle(qapp, 8)

    # 1. 无外层滚动条，仅保留报告预览区单滚动条。
    assert monitor.scroll_area.verticalScrollBar().maximum() == 0

    # 2. 翻页/缩放工具栏位于“打印”和“刷新预览”之间的同一操作行，始终保持可见。
    toolbar = monitor.report_preview.toolbar
    assert toolbar.isVisible()
    assert toolbar.parentWidget() is monitor.print_button.parentWidget()
    assert toolbar.geometry().center().y() == monitor.print_button.geometry().center().y()
    assert monitor.print_button.geometry().right() <= toolbar.geometry().left()
    assert toolbar.geometry().right() <= monitor.report_preview.refresh_button.geometry().left()

    # 3. 点击下一页/上一页真实滚动页面并同步页码与按钮状态。
    pw = monitor.report_preview.preview_widget
    gv = pw.findChild(QGraphicsView)
    assert gv is not None
    vsb = gv.verticalScrollBar()
    total = pw.pageCount()
    assert total >= 3
    y1 = vsb.value()
    monitor.report_preview.next_button.click()
    settle(qapp, 3)
    assert pw.currentPage() == 2
    assert monitor.report_preview.page_label.text() == f"2 / {total}"
    y2 = vsb.value()
    assert y2 > y1

    monitor.report_preview.next_button.click()
    settle(qapp, 3)
    assert pw.currentPage() == 3
    assert monitor.report_preview.page_label.text() == f"3 / {total}"
    assert vsb.value() > y2

    monitor.report_preview.prev_button.click()
    settle(qapp, 3)
    assert pw.currentPage() == 2
    assert monitor.report_preview.page_label.text() == f"2 / {total}"
    assert vsb.value() == y2
