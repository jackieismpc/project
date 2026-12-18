"""用户与权限页：账号列表、新建、删除、重置密码与权限调整。

需要 ``user_manage``（管理员）。规则在服务层（``UserService``）：不能删除自己，不能删除或降级
最后一个管理员；改角色后该账号已登录的会话立即采用新角色；重置密码后对方首次登录必须改密。
本页只收集输入、显示结果，每个操作都会写审计。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from PySide6.QtCore import QEvent, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QWidget

from gelinspect.domain.enums import Role
from gelinspect.domain.permissions import Permission, PermissionGroup
from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.services.user_service import CredentialIssue, UserRecord
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
    role_label,
)
from gelinspect.ui.pages.page_frame import build_page_column
from gelinspect.ui.pages.permission_picker import PermissionDialog, group_label
from gelinspect.ui.pages.users_dialogs import CredentialDialog, NewUserDialog
from gelinspect.ui.punctuation import join_items
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.dialog import ConfirmDialog
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.toast import Toast, ToastKind

_log = logging.getLogger(__name__)


class UsersPage(QWidget):
    """用户与权限页。

    Signals:
        sessionChanged: 当前登录用户自己的角色被改了，主窗口据此刷新入口和权限。
    """

    sessionChanged = Signal()  # noqa: N815

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建页面。

        Args:
            services: 界面服务。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session: Session | None = None
        self._records: list[UserRecord] = []

        column, _scroll = build_page_column(self)
        top = QHBoxLayout()
        top.setSpacing(12)
        self.title = Label("", "h1")
        self.hint = Label("", "meta")
        self.new_button = Button("", ButtonVariant.PRIMARY, icon="plus")
        top.addWidget(self.title)
        top.addWidget(self.hint)
        top.addStretch(1)
        top.addWidget(self.new_button)
        column.addLayout(top)

        self.users_card = Card(" ")
        self.users_table = DataTable(self._user_columns())
        self.users_card.body.addWidget(self.users_table, 1)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.role_button = Button("", ButtonVariant.SECONDARY, icon="pencil")
        self.unlock_button = Button("", ButtonVariant.SECONDARY)
        self.toggle_button = Button("", ButtonVariant.SECONDARY)
        self.signature_button = Button("", ButtonVariant.SECONDARY, icon="pencil")
        self.rule_note = Label("", "meta")
        self.rule_note.setWordWrap(True)
        actions.addWidget(self.role_button)
        actions.addWidget(self.unlock_button)
        actions.addWidget(self.toggle_button)
        actions.addWidget(self.signature_button)
        actions.addStretch(1)
        self.users_card.body.addLayout(actions)
        self.users_card.body.addWidget(self.rule_note)
        column.addWidget(self.users_card, 1)

        self.new_button.clicked.connect(self.request_new_user)
        self.role_button.clicked.connect(self.request_change_role)
        self.unlock_button.clicked.connect(self.request_unlock_user)
        self.toggle_button.clicked.connect(self.request_delete_user)
        self.signature_button.clicked.connect(self.request_own_signature)
        self.users_table.selectionChanged.connect(self._update_buttons)
        self.retranslate()

    # ------------------------------------------------------------------ 数据

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。

        Args:
            session: 会话。
        """
        self._session = session
        self.refresh()

    def records(self) -> list[UserRecord]:
        """列表里的用户。

        Returns:
            用户记录列表。
        """
        return list(self._records)

    def refresh(self) -> None:
        """重新读取用户列表。"""
        self._records = []
        if self._session is not None:
            try:
                self._records = self._services.users.list_users(self._session)
            except (AuthError, StorageBusyError) as error:
                self._fail(error)
        self._render()

    def select_user(self, username: str) -> bool:
        """选中某个用户（测试和对话框之后恢复选中用）。

        Args:
            username: 登录名。

        Returns:
            找到并选中时为 True。
        """
        for row, record in enumerate(self._records):
            if record.user.username == username:
                self.users_table.view.selectRow(row)
                return True
        return False

    def selected(self) -> UserRecord | None:
        """当前选中的用户。

        Returns:
            用户记录；没有选中时为 None。
        """
        rows = self.users_table.selected_rows()
        if not rows:
            index = self.users_table.view.currentIndex()
            rows = [index.row()] if index.isValid() else []
        return self._records[rows[0]] if rows and rows[0] < len(self._records) else None

    def _render(self) -> None:
        me = self._session.user.user_id if self._session is not None else None
        selected = self.selected()
        keep = None if selected is None else selected.user.username
        now = datetime.now(UTC)
        rows = []
        for record in self._records:
            user = record.user
            temp_locked = (
                not record.permanently_locked
                and record.locked_until is not None
                and record.locked_until > now
            )
            tone: dict[str, object] = {}
            if not user.active:
                state = self.tr("已停用")
                tone = {"_tone": "warning"}
            elif record.permanently_locked:
                state = self.tr("已锁定")
                tone = {"_tone": "danger"}
            elif temp_locked:
                state = self.tr("暂时锁定")
                tone = {"_tone": "warning"}
            else:
                state = self.tr("使用中")
                if record.must_change_password:
                    state += " · " + self.tr("须改密")
            name = user.display_name + (self.tr("（我）") if user.user_id == me else "")
            rows.append(
                {
                    "username": user.username,
                    "name": name,
                    "role": role_label(user.role),
                    "state": state,
                    "signature": (self.tr("已设置") if user.signature_path else self.tr("未设置")),
                    "groups": join_items(
                        group_label(g) for g in PermissionGroup if g in user.permission_groups
                    ),
                    **tone,
                }
            )
        self.users_table.set_rows(rows)
        if keep is not None:
            self.select_user(keep)
        self._update_buttons()

    def _update_buttons(self) -> None:
        record = self.selected()
        me = self._session.user.user_id if self._session is not None else None
        is_self = record is not None and record.user.user_id == me
        actor = self._session.user if self._session is not None else None
        manageable = (
            record is not None
            and actor is not None
            and (
                record.user.role is Role.USER
                or (actor.role is Role.DEVELOPER and record.user.role is Role.ADMIN)
            )
        )
        self.new_button.setEnabled(
            self._session is not None and self._session.can(Permission.USER_MANAGE)
        )
        self.role_button.setEnabled(manageable and not is_self)
        self.role_button.setToolTip(
            self.tr("自己的密码请用用户菜单里的“修改密码”") if is_self else ""
        )
        now = datetime.now(UTC)
        is_locked = record is not None and (
            record.permanently_locked
            or (record.locked_until is not None and record.locked_until > now)
        )
        self.unlock_button.setEnabled(manageable and not is_self and is_locked)
        self.unlock_button.setToolTip(
            "" if is_locked else self.tr("仅对已锁定的账号可用")
        )
        self.toggle_button.setEnabled(manageable and not is_self)
        self.toggle_button.setToolTip(self.tr("不能删除自己的账号") if is_self else "")
        self.toggle_button.setText(self.tr("删除用户"))
        self.signature_button.setEnabled(is_self)
        self.signature_button.setToolTip(
            "" if is_self else self.tr("仅可编辑本人的电子签名，不能修改他人签名")
        )

    # ------------------------------------------------------------------ 操作

    def request_new_user(self) -> CredentialIssue | None:
        """打开新建用户对话框；成功后显示临时密码。

        Returns:
            新账号和临时密码；取消时为 None。
        """
        session = self._session

        def submit(
            username: str,
            display_name: str,
            role: Role,
            password: str | None,
            groups: frozenset[PermissionGroup],
        ) -> CredentialIssue:
            return self._services.users.create_user(
                session,
                username=username,
                display_name=display_name,
                role=role,
                password=password,
                permission_groups=groups,
            )

        dialog = NewUserDialog(
            submit, parent=self, allow_admin=session is not None and session.role is Role.DEVELOPER
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.issued is None:
                return None
            issued = dialog.issued
        finally:
            dialog.deleteLater()
        self.refresh()
        self.select_user(issued.user.username)
        self._show_credentials(issued)
        return issued

    def request_change_role(self) -> bool:
        """打开改角色对话框；成功后刷新。

        Returns:
            已修改时为 True。
        """
        record = self.selected()
        session = self._session
        if record is None or session is None:
            return False

        def submit(groups: frozenset[PermissionGroup]) -> object:
            return self._services.users.set_permission_groups(session, record.user.user_id, groups)

        def submit_password(new_password: str) -> object:
            return self._services.users.set_user_password(
                session, record.user.user_id, new_password
            )

        dialog = PermissionDialog(
            record.user.username,
            record.user.permission_groups,
            submit,
            parent=self,
            allow_permissions=record.user.role is Role.USER,
            submit_password=submit_password,
        )
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            if accepted or dialog.changed:
                self.refresh()
                self.select_user(record.user.username)
                if record.user.user_id == session.user.user_id:
                    self.sessionChanged.emit()
            return accepted
        finally:
            dialog.deleteLater()

    def request_unlock_user(self) -> bool:
        """确认后解除目标用户的账号锁定。"""
        record = self.selected()
        if record is None or not ConfirmDialog.ask(
            self,
            self.tr("解除锁定？"),
            self.tr("解除 {name} 的账号锁定？解除后该用户可重新登录。").format(
                name=record.user.username
            ),
            confirm_text=self.tr("解除锁定"),
        ):
            return False
        try:
            self._services.users.unlock_user(self._session, record.user.user_id)
        except (AuthError, ServiceError, StorageBusyError) as error:
            self._fail(error)
            return False
        self.refresh()
        self.select_user(record.user.username)
        self._toast(self.tr("已解除 {name} 的锁定"), record.user.username)
        return True

    def request_delete_user(self) -> bool:
        """确认后删除账号，保留历史记录。"""
        record = self.selected()
        if record is None or not ConfirmDialog.ask(
            self,
            self.tr("删除用户？"),
            self.tr("删除 {name} 的账号？该用户将无法登录，实验和审计记录会保留。").format(
                name=record.user.username
            ),
            confirm_text=self.tr("删除"),
            danger=True,
        ):
            return False
        try:
            self._services.users.delete_user(self._session, record.user.user_id)
        except (AuthError, ServiceError, StorageBusyError) as error:
            self._fail(error)
            return False
        self.refresh()
        self._toast(self.tr("已删除 {name}"), record.user.username)
        return True

    def request_own_signature(self) -> None:
        """仅当选中本人行时，打开自己的电子签名管理弹窗。"""
        session = self._session
        record = self.selected()
        if session is None or record is None or record.user.user_id != session.user.user_id:
            return
        from gelinspect.ui.pages.signature_dialog import SignatureDialog

        dialog = SignatureDialog(self._services, session, parent=self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted or dialog.changed:
                self.refresh()
                self._toast(self.tr("已更新 {name} 的电子签名"), session.user.username)
        finally:
            dialog.deleteLater()

    def _show_credentials(self, issued: CredentialIssue) -> None:
        dialog = CredentialDialog(issued.user.username, issued.temporary_password, parent=self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    # ------------------------------------------------------------------ 提示

    def _toast(self, template: str, name: str) -> None:
        Toast.show_message(self.window(), template.format(name=name), ToastKind.SUCCESS)

    def _fail(self, error: Exception) -> None:
        _log.warning(
            "USER_MANAGEMENT_FAILED code=%s: %s",
            getattr(error, "code", type(error).__name__),
            error,
            exc_info=True,
        )
        if isinstance(error, ServiceError):
            text = describe_service_error(error)
        elif isinstance(error, AuthError):
            text = describe_auth_error(error)
        else:
            text = describe_storage_busy()
        Toast.show_message(self.window(), text, ToastKind.WARNING)

    # ------------------------------------------------------------------ 文字

    def _user_columns(self) -> list[Column]:
        return [
            Column("username", self.tr("登录名"), mono=True),
            Column("name", self.tr("显示名称")),
            Column("role", self.tr("角色")),
            Column("state", self.tr("状态")),
            Column("signature", self.tr("电子签名")),
            Column("groups", self.tr("已授权权限组")),
        ]

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.title.setText(self.tr("用户管理"))
        self.hint.setText(self.tr("改动立即生效，并记入审计追踪"))
        self.new_button.setText(self.tr("新建用户"))
        self.users_card.set_title(self.tr("账号"))
        self.role_button.setText(self.tr("编辑用户…"))
        self.unlock_button.setText(self.tr("解除锁定"))
        self.signature_button.setText(self.tr("我的电子签名"))
        self.rule_note.setText(
            self.tr(
                "不能删除自己，也不能删除或降级最后一个管理员。自己的密码请通过右上角用户菜单修改。"
            )
        )
        self.users_table.set_columns(self._user_columns())
        self.users_table.set_empty_text(self.tr("还没有账号"))
        self._render()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
