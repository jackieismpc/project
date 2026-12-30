"""实验记录 / 报告详情：向导启动模拟试验 → 复核 → 签署 → 验签 → 篡改 → 导出。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QPageSize
from PySide6.QtPrintSupport import QPrinter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import AuditAction, Interpretation, PermissionGroup
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import AuditQuery, PageRequest
from gelinspect.services.reporting.texts import ReportLanguage
from gelinspect.ui.i18n import Language, LanguageManager
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.monitor_page import TAB_REPORT, MonitorPage
from gelinspect.ui.pages.report_dialogs import BatchExportDialog, SignDialog
from gelinspect.ui.pages.reports_page import ReportsPage
from tests.services.reporting.pdftext import has_text
from tests.ui.conftest import DEMO_PASSWORDS, settle, sign_in, wait_for
from tests.ui.monitor_helpers import start_sensitivity, wait_finished


def reports_of(window: MainWindow) -> ReportsPage:
    page = window.page("reports")
    assert isinstance(page, ReportsPage)
    return page


def finish_experiment(app: QApplication, window: MainWindow, context: AppContext) -> str:
    """走真实向导跑完模拟灵敏度试验，并由实验与结果处理用户复核到“已完成”。"""
    monitor = start_sensitivity(app, window)
    experiment_id = monitor.experiment_id
    assert experiment_id is not None
    wait_finished(app, context)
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


def click(app: QApplication, widget: object) -> None:
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)  # type: ignore[call-overload]
    settle(app)


def auto_sign(monkeypatch: pytest.MonkeyPatch, password: str) -> list[str]:
    """把签署对话框的 exec 换成：填密码、点“签署”，返回对话框里显示过的错误。"""
    errors: list[str] = []

    def fake_exec(self: SignDialog) -> int:
        self.password.setText(password)
        click_ok = self.ok_button
        click_ok.click()
        if self.error_label.text():
            errors.append(self.error_label.text())
        return int(self.result())

    monkeypatch.setattr(SignDialog, "exec", fake_exec)
    return errors


def test_end_to_end_sign_verify_tamper_export(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    window, context = fast_window, fast_context
    admin = context.auth.login("admin", DEMO_PASSWORDS["admin"])
    experimenter = context.database.users.get_by_username("experimenter")
    assert experimenter is not None
    context.users.set_permission_groups(
        admin,
        experimenter.user_id,
        frozenset({PermissionGroup.EXPERIMENT, PermissionGroup.OUTPUT}),
    )
    experiment_id = finish_experiment(qapp, window, context)

    # 实验与结果处理用户未配置电子签名时先被拦截，配置“测试员”签名后可签署。
    sign_in(qapp, window, "experimenter")
    assert window.navigate("reports")
    page = reports_of(window)
    assert page.open_experiment(experiment_id)
    assert page.experiment_id == experiment_id
    assert not page.sign_button.isEnabled()
    assert page.configure_signature_button.isVisibleTo(page)

    from tests.signature_helper import make_test_signature_png

    exp_session = window.session
    assert exp_session is not None
    context.users.set_own_signature(exp_session, make_test_signature_png("测试员"), source="upload")
    assert page.open_experiment(experiment_id)
    assert page.sign_button.isEnabled()
    assert page.print_button.isEnabled()
    window.logout(confirm=False)
    settle(qapp)

    # 同一用户再次确认密码；密码错误时对话框保持打开并说明。
    sign_in(qapp, window, "experimenter")
    assert window.navigate("reports")
    page = reports_of(window)
    assert page.open_experiment(experiment_id)
    assert page.preview_widget.pageCount() >= 1
    assert page.current_preview is not None and page.current_preview.can_sign
    assert page.sign_button.isEnabled()
    errors = auto_sign(monkeypatch, "wrong-password")
    click(qapp, page.sign_button)
    assert errors and "密码" in errors[0]
    stored = context.database.experiments.get(experiment_id)
    assert stored is not None and stored.state is ExperimentState.COMPLETED

    # 正确密码：签署成功，界面显示已签署，状态被锁定
    auto_sign(monkeypatch, DEMO_PASSWORDS["experimenter"])
    signed: list[str] = []
    page.signedExperiment.connect(signed.append)
    click(qapp, page.sign_button)
    assert signed == [experiment_id]
    stored = context.database.experiments.get(experiment_id)
    assert stored is not None and stored.state is ExperimentState.SIGNED
    record = page.current_record
    assert record is not None and record.signed
    assert page.status_text.text() == "已签署"
    assert not page.sign_button.isEnabled()
    assert not hasattr(page, "language_box")
    path = context.reports.resolve(record)

    # 实验记录页可直接导入外部 PDF；有效签名与数据库报告匹配后可一键打开对应报告。
    from gelinspect.ui.pages.records_page import RecordsPage

    records = window.page("history")
    assert isinstance(records, RecordsPage)
    records.show_history()
    history = records.history_page
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(path), ""))
    )
    click(qapp, history.import_pdf_button)
    assert history.import_open.isVisible()
    assert "签名有效" in history.import_result.text()
    click(qapp, history.import_open)
    assert page.experiment_id == experiment_id

    # 重新验签通过
    click(qapp, page.verify_button)
    result = page.last_verification
    assert result is not None and result.ok
    assert "验签通过" in page.verify_result.text()

    # 篡改一个字节：界面显示明确原因
    original = path.read_bytes()
    broken = bytearray(original)
    broken[len(broken) // 2] ^= 0x01
    path.write_bytes(bytes(broken))
    click(qapp, page.verify_button)
    failed = page.last_verification
    assert failed is not None and not failed.ok
    text = page.verify_result.text()
    assert "验签未通过" in text and "SHA-256" in text
    path.write_bytes(original)

    # 导出同一份文件 + 批量导出（管理员和分析员有 data_export）
    target = tmp_path / "exported.pdf"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(target), ""))
    )
    click(qapp, page.export_button)
    assert target.read_bytes() == original
    assert has_text(original, f"{experiment_id}")

    def batch_exec(self: BatchExportDialog) -> int:
        self.directory.setText(str(tmp_path / "bulk"))
        self.export_button.click()
        assert self.export_result is not None and self.export_result.exported == 1
        assert "已导出 1 份" in self.result_label.text()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(BatchExportDialog, "exec", batch_exec)
    click(qapp, page.back_to_list)
    history.table.view.selectRow(0)
    assert history.batch_export_button.isEnabled()
    click(qapp, history.batch_export_button)
    assert (tmp_path / "bulk" / f"{experiment_id}.pdf").read_bytes() == original
    assert (tmp_path / "bulk" / "manifest.csv").is_file()
    assert window.open_report(experiment_id)

    # 打印：写到 PDF 打印机，并留审计
    out = tmp_path / "printed.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    assert page.print_to(printer) >= 1
    assert out.stat().st_size > 1000
    printed = context.database.audit.query(
        AuditQuery(action=AuditAction.REPORT_PRINTED), PageRequest()
    )
    assert any("打印报告" in r.event.detail for r in printed.items)


def test_monitor_report_tab_and_quick_action_open_report(
    qapp: QApplication, fast_window: MainWindow, fast_context: AppContext
) -> None:
    window, context = fast_window, fast_context
    experiment_id = finish_experiment(qapp, window, context)
    sign_in(qapp, window, "analyst")
    # 监控页报告预览与快捷栏都定位到独立报告。
    assert window.open_experiment(experiment_id)
    monitor = window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    monitor.tabs.set_current(TAB_REPORT)
    settle(qapp)
    assert monitor.report_open.isEnabled()
    click(qapp, monitor.report_open)
    assert window.current_route == "reports" and reports_of(window).experiment_id == experiment_id
    # 兼容路由入口回到统一的实验记录列表。
    from gelinspect.ui.pages.records_page import RecordsPage

    assert window.open_experiment(experiment_id)
    assert window.navigate("reports")
    records = window.page("history")
    assert isinstance(records, RecordsPage) and records.active_tab == "history"


def test_empty_state_and_language_follow(
    qapp: QApplication,
    window: MainWindow,
    language: LanguageManager,
) -> None:
    from gelinspect.ui.pages.records_page import RecordsPage

    sign_in(qapp, window, "analyst")
    assert window.navigate("history")
    records = window.page("history")
    assert isinstance(records, RecordsPage)
    history = records.history_page
    assert history.table.row_count() == 0
    assert history.batch_export_button.text() == "导出实验报告"
    assert history.import_pdf_button.text() == "验证外部 PDF…"
    language.set_language(Language.EN)
    settle(qapp)
    assert history.batch_export_button.text() == "Export Reports"
    assert history.import_pdf_button.text() == "Verify External PDF…"
    assert records.reports_page._ui_language is ReportLanguage.EN
    language.set_language(Language.ZH_CN)
    assert ReportLanguage.EN.value == "en"


def test_report_center_fits_in_both_languages_and_sizes(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    language: LanguageManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.ui.test_layout_languages import SIZES, overflow_report, use

    window, context = fast_window, fast_context
    experiment_id = finish_experiment(qapp, window, context)
    sign_in(qapp, window, "analyst")
    for lang in (Language.ZH_CN, Language.ZH_TW, Language.EN):
        for size in SIZES:
            use(window, language, lang, size)
            assert window.open_report(experiment_id)
            page = reports_of(window)
            page.verify_result.setText("验签未通过：\n· 文件内容与签名不符：签署之后被修改过。")
            page.verify_result.setVisible(True)
            settle(qapp)
            report = overflow_report(window)
            assert report == [], f"实验记录 / 报告详情（未签署）/ {lang.value} / {size}：{report}"
    # 已签署
    use(window, language, Language.ZH_CN, SIZES[0])
    auto_sign(monkeypatch, DEMO_PASSWORDS["analyst"])
    assert window.open_report(experiment_id)
    click(qapp, reports_of(window).sign_button)
    for lang in (Language.ZH_CN, Language.ZH_TW, Language.EN):
        for size in SIZES:
            use(window, language, lang, size)
            assert window.open_report(experiment_id)
            click(qapp, reports_of(window).verify_button)
            report = overflow_report(window)
            assert report == [], f"实验记录 / 报告详情（已签署）/ {lang.value} / {size}：{report}"
    assert wait_for(qapp, lambda: True)


def test_preview_layout_settles_instead_of_oscillating(
    qapp: QApplication, fast_window: MainWindow, fast_context: AppContext
) -> None:
    """“适应宽度”的预览曾因滚动条时有时无而无限重排（界面卡死）：布局必须稳定下来。"""
    from PySide6.QtCore import QEvent, QObject

    window, context = fast_window, fast_context
    experiment_id = finish_experiment(qapp, window, context)
    sign_in(qapp, window, "analyst")
    window.resize(1280, 900)
    assert window.open_report(experiment_id)
    resizes = 0

    class Counter(QObject):
        def eventFilter(self, _watched: QObject, event: QEvent) -> bool:  # noqa: N802
            nonlocal resizes
            resizes += event.type() == QEvent.Type.Resize
            return False

    counter = Counter()
    qapp.installEventFilter(counter)
    page = reports_of(window)
    page.verify_result.setText(
        "验签未通过：\n· 文件的 SHA-256 与库里记录的不一致\n· 文件内容与签名不符"
    )
    page.verify_result.setVisible(True)
    settle(qapp, 30)
    qapp.removeEventFilter(counter)
    assert resizes < 200, resizes


def test_external_verification_selects_match_and_resets_on_navigation(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from gelinspect.ui.pages.records_page import RecordsPage

    sign_in(qapp, window, "analyst")
    assert window.navigate("history")
    records = window.page("history")
    assert isinstance(records, RecordsPage)
    page = records.history_page
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: ("sample.pdf", ""))
    result = SimpleNamespace(signature_status="valid", experiment_id="EXP-1", message="matched")
    monkeypatch.setattr(page._services.reports, "verify_imported_file", lambda *a: result)
    page.import_external_pdf()
    assert page.import_result.property("role") == "ok"
    assert page.import_open.isVisibleTo(page)
    result.signature_status = "invalid"
    page.import_external_pdf()
    assert page.import_result.property("role") == "danger"
    assert not page.import_open.isVisibleTo(page)
    assert window.navigate("dashboard")
    assert page.import_result.text() == "" and page._import_verification is None


def test_export_signing_certificate_button_and_hint(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from cryptography import x509

    from tests.signature_helper import make_test_signature_png

    window, context = fast_window, fast_context
    experiment_id = finish_experiment(qapp, window, context)

    # 未签署时：导出签名证书按钮可用，WPS 提示隐藏
    sign_in(qapp, window, "analyst")
    assert window.session is not None
    context.users.set_own_signature(
        window.session, make_test_signature_png("分析员"), source="upload"
    )
    assert window.open_report(experiment_id)
    page = reports_of(window)
    assert page.export_cert_button.isEnabled()
    assert page.export_cert_button.text() == "安装签名证书…"
    assert not page.cert_hint.isVisibleTo(page)

    # 签署后：显示 WPS 友好提示
    assert page.sign_button.isEnabled()
    auto_sign(monkeypatch, DEMO_PASSWORDS["analyst"])
    click(qapp, page.sign_button)
    assert page.current_record is not None
    assert page.cert_hint.isVisibleTo(page)
    assert "WPS" in page.cert_hint.text()

    # 点击“安装签名证书…”弹窗中的“另存为证书文件…”：默认文件名、写入有效 DER 证书
    from gelinspect.ui.pages.report_dialogs import InstallCertificateDialog

    cert_dest = tmp_path / "凝胶智检系统签名证书.cer"
    captured_args: list[tuple[object, ...]] = []

    def fake_save(*args: object, **_kwargs: object) -> tuple[str, str]:
        captured_args.append(args)
        return (str(cert_dest), "证书文件 (*.cer *.crt *.pem)")

    def fake_install_dialog_exec(self: InstallCertificateDialog) -> int:
        self.export_button.click()
        self.close_button.click()
        return int(self.result())

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(fake_save))
    monkeypatch.setattr(InstallCertificateDialog, "exec", fake_install_dialog_exec)
    click(qapp, page.export_cert_button)
    assert captured_args and captured_args[0][2] == "凝胶智检系统签名证书.cer"
    cert = x509.load_der_x509_certificate(cert_dest.read_bytes())
    assert b"PRIVATE" not in cert_dest.read_bytes()
    assert cert.subject is not None
    toast = getattr(window, "_gel_toast", None)
    assert toast is not None and "WPS" in toast.message_label.text()


def test_report_center_pagination_buttons_update_page_and_controls(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
) -> None:
    """实验记录 / 报告详情上一页/下一页按钮点击后真实翻页，并同步页码标签与按钮启用状态。"""
    from PySide6.QtWidgets import QGraphicsView

    from tests.services.reporting.test_rendering import big_experiment

    experiment = big_experiment(96)
    app_context.database.experiments.save(experiment)
    window.resize(1280, 800)
    sign_in(qapp, window, "admin")
    assert window.open_report(experiment.experiment_id)
    settle(qapp, 5)
    page = reports_of(window)
    gv = page.preview_widget.findChild(QGraphicsView)
    assert gv is not None
    vsb = gv.verticalScrollBar()

    total = page.preview_widget.pageCount()
    assert total >= 3
    assert page.preview_widget.currentPage() == 1
    assert page.page_label.text() == f"第 1 / {total} 页"
    assert not page.prev_button.isEnabled()
    assert page.next_button.isEnabled()
    y1 = vsb.value()

    click(qapp, page.next_button)
    assert page.preview_widget.currentPage() == 2
    assert page.page_label.text() == f"第 2 / {total} 页"
    assert page.prev_button.isEnabled()
    y2 = vsb.value()
    assert y2 > y1

    click(qapp, page.prev_button)
    assert page.preview_widget.currentPage() == 1
    assert page.page_label.text() == f"第 1 / {total} 页"
    assert not page.prev_button.isEnabled()
    assert vsb.value() < y2


def test_excel_button_exports_per_tube_results_and_review_without_rule_summary(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openpyxl import load_workbook

    experiment_id = finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    assert fast_window.navigate("reports")
    page = reports_of(fast_window)
    assert page.open_experiment(experiment_id)
    assert page.excel_button.text() == "导出实验数据" and page.excel_button.isEnabled()
    target = tmp_path / "导出.xlsx"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(target), ""))
    page.excel_button.click()
    assert target.is_file()
    book = load_workbook(target)
    assert book.sheetnames == ["试验", "单管结果"]
    summary_sheet = book["试验"]
    summary = [c.value for c in summary_sheet[2]]
    headers = [c.value for c in summary_sheet[1]]
    assert summary[0] == experiment_id
    assert not {"结论", "结论数值", "规则版本", "实测灵敏度 λc（EU/mL）"} & set(headers)
    # 主表下方应包含每支试管的数据与结果
    overview_header = [c.value for c in summary_sheet[4]]
    assert overview_header[:9] == [
        "试验编号",
        "试管编号",
        "样品名称",
        "序列号",
        "样品批号",
        "稀释倍数",
        "外加内毒素（EU/mL）",
        "阴阳性",
        "复核状态",
    ]
    assert summary_sheet.max_row == 4 + 18
    tubes = book["单管结果"]
    header = [c.value for c in tubes[1]]
    reviewed = [
        r for r in tubes.iter_rows(min_row=2, values_only=True) if r[header.index("复核人")]
    ]
    assert reviewed and all(r[header.index("复核备注")] == "人工判阳性" for r in reviewed)
    assert tubes.max_row == 19  # 18 管
    events = fast_context.database.audit.query(
        AuditQuery(action=AuditAction.DATA_EXPORTED), PageRequest()
    )
    assert any("导出试验结果到 Excel" in r.event.detail for r in events.items)


def test_the_experimenter_cannot_export_excel(
    qapp: QApplication, fast_window: MainWindow, fast_context: AppContext
) -> None:
    experiment_id = finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "experimenter")
    fast_window.navigate("reports")
    page = reports_of(fast_window)
    assert page.open_experiment(experiment_id)
    assert not page.excel_button.isEnabled() and "无此权限" in page.excel_button.toolTip()


_FIXED_RULE_TEXT = (
    "sensitivity-v1",
    "规则版本",
    "规则来源",
    "中国药典通则 1143",
    "未满足的前提",
    "λc",
    "待定",
    "合格",
    "不合格",
    "管位与规则要求的布局不符",
)


def _visible_text(root: object) -> str:
    from PySide6.QtWidgets import QWidget

    assert isinstance(root, QWidget)
    texts: list[str] = []
    for widget in (root, *root.findChildren(QWidget)):
        if widget is not root and not widget.isVisibleTo(root):
            continue
        for attribute in ("text", "toolTip", "placeholderText"):
            getter = getattr(widget, attribute, None)
            value = getter() if callable(getter) else None
            if isinstance(value, str) and value:
                texts.append(value)
    return "\n".join(texts)


def _assert_no_fixed_rule_text(root: object) -> None:
    text = _visible_text(root)
    found = [value for value in _FIXED_RULE_TEXT if value in text]
    assert not found, f"界面遗留了固定实验级规则结论：{found}"


def test_monitor_history_and_reports_keep_per_tube_review_and_signing_without_rule_summary(
    qapp: QApplication,
    fast_window: MainWindow,
    fast_context: AppContext,
) -> None:
    from gelinspect.ui.widgets.marks import StateCell, WellState
    from tests.signature_helper import provision_test_signature

    experiment_id = finish_experiment(qapp, fast_window, fast_context)
    sign_in(qapp, fast_window, "analyst")
    assert fast_context.config is not None
    provision_test_signature(fast_context.database, fast_context.config.data_dir, "analyst")

    assert fast_window.open_experiment(experiment_id)
    monitor = fast_window.page("monitor")
    assert isinstance(monitor, MonitorPage)
    assert not hasattr(monitor, "conclusion_card")
    assert "lambda_c" not in monitor._fact_values  # noqa: SLF001
    rows = monitor.table.model.rows
    assert len(rows) == 18
    assert any(isinstance(value, (WellState, StateCell)) for row in rows for value in row.values())
    assert any(column.key == "result" for column in monitor.table.model.columns)
    _assert_no_fixed_rule_text(monitor)

    assert fast_window.navigate("history")
    history = fast_window.page("history")
    assert history is not None
    _assert_no_fixed_rule_text(history)

    assert fast_window.navigate("reports")
    reports = reports_of(fast_window)
    assert reports.open_experiment(experiment_id)
    preview = reports.current_preview
    assert preview is not None and preview.can_sign
    assert reports.sign_button.isEnabled()
    assert reports.status_text.text() == "可以签署：全部待复核已处理，实验已完成"
    _assert_no_fixed_rule_text(reports)


def test_sign_dialog_shows_declaration_and_passes_comment(qapp: QApplication) -> None:
    """签署报告弹窗展示电子签名声明，并将填写的注释传递给签署回调。"""
    captured: list[tuple[str, str]] = []

    def apply(password: str, comment: str) -> None:
        captured.append((password, comment))

    dialog = SignDialog(apply, subject="EXP-100", signer="Alex Chen")
    assert "同等法律约束力" in dialog._declaration.text()
    dialog.password.setText("Gel@1234")
    dialog.comment_edit.setPlainText("复核无误，准予放行")
    dialog.ok_button.click()
    assert dialog.result() == int(SignDialog.DialogCode.Accepted)
    assert captured == [("Gel@1234", "复核无误，准予放行")]
    dialog.close()


def test_install_signing_certificate_service_and_dialog(
    qapp: QApplication,
    fast_context: AppContext,
) -> None:
    """Windows 自动安装签名证书（首次安装/已安装/取消）与非 Windows 降级提示。"""
    import subprocess
    from collections.abc import Sequence

    from gelinspect.services.reporting.report_service import CertificateInstallStatus
    from gelinspect.ui.pages.report_dialogs import InstallCertificateDialog

    session = fast_context.auth.login("analyst", DEMO_PASSWORDS["analyst"])
    reports = fast_context.services().reports

    # 1. 非 Windows 返回 UNSUPPORTED
    mac_res = reports.install_signing_certificate(session, platform="darwin")
    assert mac_res.status is CertificateInstallStatus.UNSUPPORTED

    # 2. Windows 首次安装成功
    calls: list[list[str]] = []

    def run_install_ok(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if "-verifystore" in cmd:
            return subprocess.CompletedProcess(list(cmd), 1, "", "not found")
        return subprocess.CompletedProcess(list(cmd), 0, "ok", "")

    ok_res = reports.install_signing_certificate(session, platform="win32", runner=run_install_ok)
    assert ok_res.status is CertificateInstallStatus.INSTALLED
    assert any("-addstore" in c and "Root" in c for c in calls)

    # 3. Windows 已安装
    def run_already(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 0, "found", "")

    already_res = reports.install_signing_certificate(session, platform="win32", runner=run_already)
    assert already_res.status is CertificateInstallStatus.ALREADY_INSTALLED

    # 4. Windows 用户取消
    def run_cancel(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if "-verifystore" in cmd:
            return subprocess.CompletedProcess(list(cmd), 1, "", "not found")
        return subprocess.CompletedProcess(list(cmd), 1223, "", "cancelled by user")

    cancel_res = reports.install_signing_certificate(session, platform="win32", runner=run_cancel)
    assert cancel_res.status is CertificateInstallStatus.CANCELLED

    # 5. 对话框在 Windows 展示一键安装按钮与友好提示
    dlg = InstallCertificateDialog(
        lambda: ok_res,
        lambda: True,
        platform="win32",
    )
    assert not dlg.install_button.isHidden()
    assert "安全确认" in dlg._tip_label.text()
    dlg.install_button.click()
    assert "成功安装" in dlg.status_label.text()
    dlg.close()
