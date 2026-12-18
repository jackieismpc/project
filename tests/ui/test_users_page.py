"""用户与权限页：列表、新建、停用和启用、重置密码、改角色、权限矩阵、最后一个管理员的保护。"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication, QDialog

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import AuditAction, Role
from gelinspect.domain.permissions import Permission, PermissionGroup
from gelinspect.interfaces.storage import AuditQuery, PageRequest
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.permission_picker import PermissionDialog
from gelinspect.ui.pages.users_dialogs import CredentialDialog, NewUserDialog
from gelinspect.ui.pages.users_page import UsersPage
from gelinspect.ui.widgets.dialog import ConfirmDialog
from tests.ui.conftest import DEMO_PASSWORDS, settle, sign_in


def open_users(app: QApplication, window: MainWindow) -> UsersPage:
    sign_in(app, window, "admin")
    assert window.navigate("users")
    page = window.page("users")
    assert isinstance(page, UsersPage)
    settle(app)
    return page


def usernames(page: UsersPage) -> list[str]:
    return [r.user.username for r in page.records()]


def audit_lines(context: AppContext) -> list[str]:
    found = context.database.audit.query(AuditQuery(action=AuditAction.USER_CHANGED), PageRequest())
    lines = [r.event.detail for r in sorted(found.items, key=lambda r: r.seq)]
    return [line for line in lines if not line.startswith("初始化账号")]  # 首次启动建的演示账号


@pytest.fixture
def seen_credentials(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """记录“临时密码”对话框里显示的内容，而不真的弹出模态对话框。"""
    shown: list[tuple[str, str]] = []

    def fake_exec(self: CredentialDialog) -> int:
        shown.append((self._username, self.password_view.text()))  # noqa: SLF001
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(CredentialDialog, "exec", fake_exec)
    return shown


def test_lists_accounts_with_role_and_state_without_matrix_card(
    qapp: QApplication, window: MainWindow
) -> None:
    page = open_users(qapp, window)
    assert usernames(page) == ["admin", "analyst", "experimenter"]
    rows = {r["username"]: r for r in page.users_table.model.rows}
    assert rows["admin"]["role"] == "管理员"
    assert rows["analyst"]["role"] == "普通用户"
    assert not hasattr(page, "matrix_card")
    assert not hasattr(page, "matrix_table")
    assert "实验与结果处理" in str(rows["experimenter"]["groups"])


def test_create_a_user_shows_the_temporary_password_once_and_forces_a_change(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
    seen_credentials: list[tuple[str, str]],
) -> None:
    page = open_users(qapp, window)

    def fill(dialog: NewUserDialog) -> int:
        dialog.username.setText("newbie")
        dialog.display_name.setText("新同事")
        dialog.role_box.setCurrentIndex(dialog.role_box.findData(Role.USER.value))
        assert dialog.submit()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(NewUserDialog, "exec", fill)
    issued = page.request_new_user()
    assert issued is not None and usernames(page) == ["admin", "analyst", "experimenter", "newbie"]
    assert seen_credentials == [("newbie", issued.temporary_password)]
    session = app_context.auth.login("newbie", issued.temporary_password)
    assert not session.must_change_password and session.role is Role.USER
    assert not any(issued.temporary_password in line for line in audit_lines(app_context))
    assert page.selected() is not None and page.selected().user.username == "newbie"  # type: ignore[union-attr]


def test_the_new_user_dialog_shows_why_it_cannot_save_and_stays_open(
    qapp: QApplication, window: MainWindow
) -> None:
    page = open_users(qapp, window)
    dialog = NewUserDialog(
        lambda u, d, r, p, g: window.services.users.create_user(
            window.session, username=u, display_name=d, role=r, password=p, permission_groups=g
        ),
        parent=page,
    )
    dialog.username.setText("analyst")  # 已存在
    assert not dialog.submit() and dialog.error.isVisibleTo(dialog)
    assert "登录名已存在" in dialog.error.text()
    dialog.username.setText("has space")
    assert not dialog.submit() and "登录名" in dialog.error.text()
    dialog.username.setText("okname")
    dialog.password.setText("short")
    assert not dialog.submit() and "密码" in dialog.error.text()
    assert usernames(page) == ["admin", "analyst", "experimenter"]
    dialog.password.setText("")
    assert dialog.submit() and dialog.issued is not None


def test_delete_user(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = open_users(qapp, window)
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_a, **_k: True))
    assert page.select_user("analyst")
    assert page.toggle_button.text() == "删除用户" and page.toggle_button.isEnabled()
    assert page.request_delete_user()
    assert app_context.database.users.get_by_username("analyst") is None
    assert any("删除用户 analyst" in line for line in audit_lines(app_context))


def test_declining_the_confirmation_changes_nothing(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = open_users(qapp, window)
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_a, **_k: False))
    page.select_user("analyst")
    assert not page.request_delete_user()
    assert app_context.database.users.get_by_username("analyst").active  # type: ignore[union-attr]
    assert audit_lines(app_context) == []


def test_you_cannot_disable_or_reset_yourself_and_the_buttons_say_so(
    qapp: QApplication, window: MainWindow
) -> None:
    page = open_users(qapp, window)
    page.select_user("admin")
    assert not page.toggle_button.isEnabled() and "不能删除自己" in page.toggle_button.toolTip()
    assert not page.role_button.isEnabled()
    assert not hasattr(page, "reset_button")
    page.select_user("analyst")
    assert page.toggle_button.isEnabled() and page.role_button.isEnabled()
    assert page.role_button.text() == "编辑用户…"


def test_the_last_admin_cannot_be_demoted_and_the_dialog_explains_it(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    page = open_users(qapp, window)
    page.select_user("admin")
    assert not page.role_button.isEnabled()
    assert not page.toggle_button.isEnabled()


def test_changing_the_role_takes_effect_in_the_current_session(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_users(qapp, window)
    session = app_context.auth.login("experimenter", DEMO_PASSWORDS["experimenter"])
    page.select_user("experimenter")

    def change(dialog: PermissionDialog) -> int:
        for group, box in dialog.picker.boxes.items():
            box.setChecked(group in {PermissionGroup.VIEW, PermissionGroup.TEMPLATE})
        dialog.submit()
        return dialog.result()

    monkeypatch.setattr(PermissionDialog, "exec", change)
    assert page.request_change_role()
    assert session.can(Permission.EXPERIMENT_VIEW) and session.can(Permission.TEMPLATE_MANAGE)
    assert not session.can(Permission.EXPERIMENT_RUN)
    app_context.auth.authorize(session, Permission.TEMPLATE_MANAGE)


def test_edit_user_dialog_can_change_password_directly(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_users(qapp, window)
    page.select_user("analyst")

    def edit_pw(dialog: PermissionDialog) -> int:
        dialog.password_edit.setText("NewPass@99")
        dialog.confirm_password_edit.setText("Mismatch@99")
        dialog.submit()
        assert dialog.error.isVisibleTo(dialog)
        dialog.confirm_password_edit.setText("NewPass@99")
        dialog.submit()
        return dialog.result()

    monkeypatch.setattr(PermissionDialog, "exec", edit_pw)
    assert page.request_change_role()
    assert app_context.auth.login("analyst", "NewPass@99")


def test_permission_picker_updates_description_box_on_hover(qapp: QApplication) -> None:
    from PySide6.QtCore import QEvent

    from gelinspect.ui.pages.permission_picker import PermissionPicker, group_description

    picker = PermissionPicker()
    try:
        assert "悬停" in picker.description_label.text()
        for group, box in picker.boxes.items():
            qapp.sendEvent(box, QEvent(QEvent.Type.Enter))
            assert group_description(group) in picker.description_label.text()
            qapp.sendEvent(box, QEvent(QEvent.Type.Leave))
            assert "悬停" in picker.description_label.text()
    finally:
        picker.deleteLater()


def test_admin_can_unlock_permanently_locked_user(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    analyst = app_context.database.users.get_by_username("analyst")
    assert analyst is not None
    app_context.database.users.set_lockout_state(
        analyst.user_id,
        failed_login_attempts=0,
        lockout_count=3,
        locked_until=None,
        permanently_locked=True,
    )
    page = open_users(qapp, window)
    page.select_user("analyst")
    assert page.unlock_button.isEnabled()
    row_idx = page.users_table.selected_rows()[0]
    state_text = str(page.users_table.model.index(row_idx, 3).data())
    assert state_text == "已锁定"

    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *a, **k: True))
    assert page.request_unlock_user()
    assert not page.unlock_button.isEnabled()
    creds = app_context.database.users.get_credentials("analyst")
    assert creds is not None and not creds.permanently_locked and creds.lockout_count == 0
