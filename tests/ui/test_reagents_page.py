"""试剂溯源页：批次列表（过期高亮、剩余天数）、校验记录和扫码查询。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import AuditAction, ReagentCheckStatus, ReagentKind, Role
from gelinspect.domain.permissions import PermissionGroup
from gelinspect.interfaces.storage import PageRequest, ReagentCheckRecord
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.consumable_dialog import ConsumableDialog
from gelinspect.ui.pages.dashboard import DashboardPage
from gelinspect.ui.pages.reagents_page import ReagentsPage
from simulation.reagents import SAMPLE_CODES
from tests.ui.conftest import FIXED_NOW, settle, sign_in
from tests.ui.test_new_experiment import audit_actions
from tests.ui.wizard_helpers import choose_template, click, open_wizard, scan


def test_dashboard_expired_batch_can_be_removed_after_confirmation(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_context.database.reagent_checks.add(
        ReagentCheckRecord(
            checked_at=FIXED_NOW,
            actor="experimenter",
            kind=ReagentKind.LAL_REAGENT,
            batch_no="LAL2501B",
            product_code="P",
            status=ReagentCheckStatus.EXPIRED,
            registered=True,
            expiry_date=FIXED_NOW.date() - timedelta(days=10),
        )
    )
    sign_in(qapp, window, "experimenter")
    dashboard = window.page("dashboard")
    assert isinstance(dashboard, DashboardPage)
    links = [dashboard.attention_box.itemAt(i) for i in range(dashboard.attention_box.count())]
    link = next(
        widget
        for item in links
        if item is not None
        if isinstance((widget := item.widget()), QAbstractButton)
        and "LAL2501B" in widget.accessibleName()
    )
    link.click()
    page = window.page("reagents")
    assert isinstance(page, ReagentsPage)
    selected = page.check_table.view.selectionModel().selectedRows()
    assert (
        len(selected) == 1 and page.check_table.model.rows[selected[0].row()]["batch"] == "LAL2501B"
    )
    assert not hasattr(page, "action_card")
    monkeypatch.setattr(
        "gelinspect.ui.pages.reagents_page.ConfirmDialog.ask", lambda *a, **kw: True
    )
    page.check_table.view.clicked.emit(page.check_table.model.index(selected[0].row(), 0))
    assert app_context.database.reagent_checks.query(PageRequest()).total == 1
    assert app_context.reagents.attention_dismissed(
        window.session, ReagentKind.LAL_REAGENT, "LAL2501B"
    )
    assert not app_context.reagents.dismiss_attention(
        window.session, ReagentKind.LAL_REAGENT, "LAL2501B", 1
    )
    assert len(audit_actions(app_context, AuditAction.REAGENT_ATTENTION_DISMISSED)) == 1
    assert window.navigate("dashboard")
    assert all(item.batch_no != "LAL2501B" for item in dashboard._attention)
    app_context.database.reagent_checks.add(
        ReagentCheckRecord(
            checked_at=FIXED_NOW,
            actor="experimenter",
            kind=ReagentKind.LAL_REAGENT,
            batch_no="LAL2501B",
            product_code="P",
            status=ReagentCheckStatus.EXPIRED,
            registered=True,
            expiry_date=FIXED_NOW.date() - timedelta(days=10),
        )
    )
    dashboard.refresh()
    assert any(item.batch_no == "LAL2501B" for item in dashboard._attention)


def open_reagents(app: QApplication, win: MainWindow, username: str) -> ReagentsPage:
    sign_in(app, win, username)
    assert win.navigate("reagents")
    page = win.page("reagents")
    assert isinstance(page, ReagentsPage)
    settle(app)
    return page


def test_empty_page_explains_where_batches_come_from(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    for item in app_context.database.consumables.list_all():
        app_context.database.consumables.delete(item.consumable_id)
    page = open_reagents(qapp, window, "experimenter")
    assert page.batch_table.is_empty_state_visible() and page.check_table.is_empty_state_visible()
    assert page.batch_table._empty_title.text() == "耗材库暂无记录"
    assert page.batch_card.accessibleName() == "耗材库"
    assert not hasattr(page, "gov_card")


def test_wizard_checks_show_in_check_table_and_library_shows_consumables(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    wizard = open_wizard(qapp, window)
    choose_template(qapp, wizard, "限度试验")
    click(qapp, wizard.template_next)
    scan(qapp, wizard, ReagentKind.LAL_REAGENT, SAMPLE_CODES["lal_expired"])
    scan(qapp, wizard, ReagentKind.LAL_REAGENT, SAMPLE_CODES["lal_valid"])
    scan(qapp, wizard, ReagentKind.ENDOTOXIN, SAMPLE_CODES["endotoxin_valid"])
    wizard.reset()
    assert window.navigate("reagents")
    page = window.page("reagents")
    assert isinstance(page, ReagentsPage)
    # 校验记录：最新在前，过期那条标红并写明锁定
    checks = page.check_table.model.rows
    assert [c["batch"] for c in checks] == ["CSE2605A", "LAL2606A", "LAL2501B"]
    assert checks[2]["result"] == "已过期，锁定" and checks[2]["_tone"] == "danger"
    assert checks[0]["result"] == "通过" and checks[0]["actor"] == "experimenter"


def test_consumables_library_crud_view_and_permissions(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    for item in app_context.database.consumables.list_all():
        app_context.database.consumables.delete(item.consumable_id)
    page = open_reagents(qapp, window, "experimenter")
    assert page.add_button.isEnabled()
    assert not page.edit_button.isEnabled()
    assert not page.delete_button.isEnabled()
    assert not page.view_button.isEnabled()

    services = app_context.services()
    # 1. 通过对话框扫码解析并新建一条耗材
    dlg = ConsumableDialog(services, page._session, mode="create", parent=page)
    dlg.scan_input.setText(SAMPLE_CODES["lal_valid"])
    dlg._parse_scan()
    assert dlg.batch_input.text() == "LAL2606A"
    dlg.sensitivity_input.setText("0.25")
    dlg.manufacturer_input.setText("测试生物")
    dlg._save()
    assert dlg.result() == ConsumableDialog.DialogCode.Accepted
    page.refresh()

    # 2. 手动增加一条即将过期的耗材和一条已过期的耗材
    soon = (FIXED_NOW.date() + timedelta(days=10)).isoformat()
    dlg_soon = ConsumableDialog(services, page._session, mode="create", parent=page)
    dlg_soon.kind_combo.setCurrentIndex(dlg_soon.kind_combo.findData(ReagentKind.WATER.value))
    dlg_soon.product_input.setText("GL-BET-W")
    dlg_soon.batch_input.setText("SOON")
    dlg_soon.expiry_input.setText(soon)
    dlg_soon._save()
    assert dlg_soon.result() == ConsumableDialog.DialogCode.Accepted

    expired_day = (FIXED_NOW.date() - timedelta(days=5)).isoformat()
    dlg_exp = ConsumableDialog(services, page._session, mode="create", parent=page)
    dlg_exp.kind_combo.setCurrentIndex(dlg_exp.kind_combo.findData(ReagentKind.ENDOTOXIN.value))
    dlg_exp.product_input.setText("GL-CSE-10")
    dlg_exp.batch_input.setText("EXPIRED1")
    dlg_exp.expiry_input.setText(expired_day)
    dlg_exp._save()
    assert dlg_exp.result() == ConsumableDialog.DialogCode.Accepted

    page.refresh()
    rows = {r["batch"]: dict(r) for r in page.batch_table.model.rows}
    assert set(rows) == {"LAL2606A", "SOON", "EXPIRED1"}
    assert rows["LAL2606A"]["status"] == "有效" and "_tone" not in rows["LAL2606A"]
    assert rows["SOON"]["status"] == "即将到期" and rows["SOON"]["_tone"] == "warning"
    assert rows["EXPIRED1"]["status"] == "已过期" and rows["EXPIRED1"]["_tone"] == "danger"

    # 3. 选中行后可编辑、查看、删除
    row_idx = next(
        i for i, item in enumerate(page.batch_table.model.rows) if item["batch"] == "SOON"
    )
    page.batch_table.view.selectRow(row_idx)
    settle(qapp)
    assert (
        page.edit_button.isEnabled()
        and page.delete_button.isEnabled()
        and page.view_button.isEnabled()
    )

    view_dlg = ConsumableDialog(
        services,
        page._session,
        mode="view",
        consumable=page._selected_consumable(),
        parent=page,
    )
    assert view_dlg.product_input.isReadOnly() and not view_dlg.kind_combo.isEnabled()

    monkeypatch.setattr(
        "gelinspect.ui.pages.reagents_page.ConfirmDialog.ask", lambda *a, **kw: True
    )
    click(qapp, page.delete_button)
    assert all(r["batch"] != "SOON" for r in page.batch_table.model.rows)

    # 4. 只读角色（无 REAGENT_MANAGE）只能查看，不能新建/编辑/删除
    admin_session = app_context.services().auth.login("admin", "Gel@1234")
    app_context.services().users.create_user(
        admin_session,
        username="viewer_only",
        display_name="只读观察员",
        role=Role.USER,
        permission_groups=frozenset({PermissionGroup.VIEW}),
        password="Gel@1234",
    )
    app_context.services().auth.logout(admin_session)
    window.logout(force=True)
    window.login_page.username.setText("viewer_only")
    window.login_page.password.setText("Gel@1234")
    window.login_page._submit()
    settle(qapp)
    assert window.navigate("reagents")
    viewer_page = window.page("reagents")
    assert isinstance(viewer_page, ReagentsPage)
    settle(qapp)
    assert not viewer_page.add_button.isEnabled()
    viewer_page.batch_table.view.selectRow(0)
    settle(qapp)
    assert viewer_page.view_button.isEnabled()
    assert not viewer_page.edit_button.isEnabled()
    assert not viewer_page.delete_button.isEnabled()


@pytest.mark.parametrize("username", ["experimenter", "analyst", "admin"])
def test_scan_query_checks_without_recording(
    qapp: QApplication, window: MainWindow, app_context: AppContext, username: str
) -> None:
    page = open_reagents(qapp, window, username)
    page.query_input.setFocus()
    QTest.keyClicks(page.query_input, SAMPLE_CODES["lal_expired"])
    QTest.keyClick(page.query_input, Qt.Key.Key_Return)  # 扫码枪回车
    settle(qapp)
    result = page.query_result
    assert result.batch.text() == "LAL2501B"
    assert (
        result.status.text() == "已于 2026-01-31 过期"
        and result.status.property("role") == "danger"
    )
    assert "已过期" in result.days.text() and "0.25" in result.extra.text()
    # 查询不写校验记录，也不出现在耗材库（仅有预置的 3 条演示耗材）
    assert app_context.database.reagent_checks.query(PageRequest()).total == 0
    assert page.batch_table.row_count() == 3
    assert all(r["batch"] != "LAL2501B" for r in page.batch_table.model.rows)
    assert audit_actions(app_context, AuditAction.REAGENT_CHECKED) == []
    page.query_input.setText(SAMPLE_CODES["water_valid"])
    page.run_query()
    assert result.status.text().startswith("已备案") and result.status.property("role") == "ok"
    page.query_input.setText("not-a-reagent-code")
    page.run_query()
    assert result.status.text() == "无法识别这个码，请重新扫码"
    page.query_input.setText("   ")
    page.run_query()  # 空输入什么都不做
    assert result.status.text() == "无法识别这个码，请重新扫码"
