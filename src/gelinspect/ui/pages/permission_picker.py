"""普通用户的六组授权选择，界面只呈现业务组而非底层权限。"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from gelinspect.domain.permissions import PermissionGroup
from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.auth import AuthError
from gelinspect.services.errors import ServiceError
from gelinspect.ui.pages.users_dialogs import _problem_text
from gelinspect.ui.widgets.button import Button
from gelinspect.ui.widgets.label import Label

_NAMES: dict[PermissionGroup, str] = {
    PermissionGroup.VIEW: str(QT_TRANSLATE_NOOP("PermissionGroup", "查看记录")),
    PermissionGroup.EXPERIMENT: str(QT_TRANSLATE_NOOP("PermissionGroup", "实验与结果处理")),
    PermissionGroup.TEMPLATE: str(QT_TRANSLATE_NOOP("PermissionGroup", "模板管理")),
    PermissionGroup.OUTPUT: str(QT_TRANSLATE_NOOP("PermissionGroup", "打印与导出")),
    PermissionGroup.AUDIT: str(QT_TRANSLATE_NOOP("PermissionGroup", "审计查询")),
    PermissionGroup.MAINTENANCE: str(QT_TRANSLATE_NOOP("PermissionGroup", "仪器与维护")),
}

_DESCRIPTIONS: dict[PermissionGroup, str] = {
    PermissionGroup.VIEW: str(
        QT_TRANSLATE_NOOP(
            "PermissionGroup",
            "查看实验记录、试剂信息、检测模板和实验报告（只读）。",
        )
    ),
    PermissionGroup.EXPERIMENT: str(
        QT_TRANSLATE_NOOP(
            "PermissionGroup",
            "新建、启动和停止实验，录入校验试剂，进行人工复核与报告签署。",
        )
    ),
    PermissionGroup.TEMPLATE: str(
        QT_TRANSLATE_NOOP(
            "PermissionGroup",
            "新建、编辑、复制、隐藏和删除检测模板。",
        )
    ),
    PermissionGroup.OUTPUT: str(
        QT_TRANSLATE_NOOP(
            "PermissionGroup",
            "打印实验报告，导出 PDF 报告和 Excel 实验数据。",
        )
    ),
    PermissionGroup.AUDIT: str(
        QT_TRANSLATE_NOOP(
            "PermissionGroup",
            "查看审计追踪记录、校验哈希链完整性并导出审计日志。",
        )
    ),
    PermissionGroup.MAINTENANCE: str(
        QT_TRANSLATE_NOOP(
            "PermissionGroup",
            "查看和修改仪器、相机及系统运行设置，导出诊断包。",
        )
    ),
}


def group_label(group: PermissionGroup) -> str:
    """返回授权组的界面名称。"""
    return QCoreApplication.translate("PermissionGroup", _NAMES[group])


def group_description(group: PermissionGroup) -> str:
    """返回授权组的功能说明。"""
    return QCoreApplication.translate("PermissionGroup", _DESCRIPTIONS[group])


class PermissionPicker(QWidget):
    """六个可组合勾选项及悬停说明框，默认不选。"""

    def __init__(
        self, groups: frozenset[PermissionGroup] = frozenset(), parent: QWidget | None = None
    ) -> None:
        """创建授权选择区。"""
        super().__init__(parent)
        self._hovered: PermissionGroup | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        self.boxes = {g: QCheckBox(group_label(g)) for g in PermissionGroup}
        self._group_by_box = {box: g for g, box in self.boxes.items()}
        for index, (group, box) in enumerate(self.boxes.items()):
            box.setChecked(group in groups)
            box.setToolTip(group_description(group))
            box.installEventFilter(self)
            grid.addWidget(box, index // 2, index % 2)
        root.addLayout(grid)

        self.description_box = QFrame()
        self.description_box.setFrameShape(QFrame.Shape.StyledPanel)
        self.description_box.setProperty("role", "card")
        box_layout = QVBoxLayout(self.description_box)
        box_layout.setContentsMargins(10, 8, 10, 8)
        self.description_label = Label("", "meta")
        self.description_label.setWordWrap(True)
        self.description_label.setMinimumHeight(36)
        box_layout.addWidget(self.description_label)
        root.addWidget(self.description_box)
        self._refresh_description()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        """鼠标悬停或键盘聚焦权限项时更新下方说明框。"""
        group = self._group_by_box.get(watched) if isinstance(watched, QCheckBox) else None
        if group is not None:
            kind = event.type()
            if kind in (QEvent.Type.Enter, QEvent.Type.FocusIn):
                self._hovered = group
                self._refresh_description()
            elif kind in (QEvent.Type.Leave, QEvent.Type.FocusOut) and self._hovered is group:
                self._hovered = None
                self._refresh_description()
        return super().eventFilter(watched, event)

    def _refresh_description(self) -> None:
        if self._hovered is None:
            self.description_label.setText(self.tr("将鼠标悬停在上方权限项上可查看具体说明。"))
            return
        self.description_label.setText(
            f"{group_label(self._hovered)}：{group_description(self._hovered)}"
        )

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """切换语言时保留选择，刷新组名称与说明。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            for group, box in self.boxes.items():
                box.setText(group_label(group))
                box.setToolTip(group_description(group))
            self._refresh_description()

    def groups(self) -> frozenset[PermissionGroup]:
        """获取当前选中的业务组。"""
        return frozenset(g for g, box in self.boxes.items() if box.isChecked())


class PermissionDialog(QDialog):
    """编辑用户：调整普通用户权限组及可选修改密码，保存失败保留输入。"""

    def __init__(
        self,
        username: str,
        groups: frozenset[PermissionGroup],
        submit: Callable[[frozenset[PermissionGroup]], object],
        parent: QWidget | None = None,
        *,
        allow_permissions: bool = True,
        submit_password: Callable[[str], object] | None = None,
    ) -> None:
        """创建编辑用户对话框。"""
        super().__init__(parent)
        self.setWindowTitle(self.tr("编辑用户"))
        self.setMinimumWidth(460)
        self.setProperty("role", "dialog")
        self._submit = submit
        self._allow_permissions = allow_permissions
        self._submit_password = submit_password
        self.changed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(10)
        layout.addWidget(Label(username, "val"))

        self.picker = PermissionPicker(groups)
        self.picker.setVisible(allow_permissions)
        layout.addWidget(self.picker)
        self.note = Label(
            self.tr("可组合授权；业务权限包含必要的查看能力。未选择任何项则无业务权限。"), "meta"
        )
        self.note.setWordWrap(True)
        self.note.setVisible(allow_permissions)
        layout.addWidget(self.note)

        self.password_label = Label(self.tr("修改密码（留空则不修改）"), "lab")
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setMinimumHeight(44)
        self.password_edit.setPlaceholderText(self.tr("至少 8 位，包含数字、字母、符号中的两种"))
        self.confirm_password_label = Label(self.tr("确认新密码"), "lab")
        self.confirm_password_edit = QLineEdit()
        self.confirm_password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_password_edit.setMinimumHeight(44)
        self.confirm_password_edit.setPlaceholderText(self.tr("再次输入新密码"))
        has_pw = submit_password is not None
        for widget in (
            self.password_label,
            self.password_edit,
            self.confirm_password_label,
            self.confirm_password_edit,
        ):
            widget.setVisible(has_pw)
            layout.addWidget(widget)

        self.error = Label("", "danger")
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = Button(self.tr("取消"))
        self.save_button = Button(self.tr("保存"))
        self.save_button.clicked.connect(self.submit)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

    def submit(self) -> None:
        """提交权限组与可选新密码，失败时保留输入并显示原因。"""
        self.error.hide()
        new_password = self.password_edit.text()
        confirm = self.confirm_password_edit.text()
        if (new_password or confirm) and new_password != confirm:
            self.error.setText(self.tr("两次输入的密码不一致"))
            self.error.show()
            return
        try:
            if new_password and self._submit_password is not None:
                self._submit_password(new_password)
                self.changed = True
            if self._allow_permissions:
                self._submit(self.picker.groups())
                self.changed = True
        except (AuthError, ServiceError, StorageBusyError) as error:
            self.error.setText(_problem_text(error))
            self.error.show()
            return
        self.accept()


EditUserDialog = PermissionDialog
