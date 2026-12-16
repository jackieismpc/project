"""普通用户的六组授权选择，界面只呈现业务组而非底层权限。"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QCheckBox, QDialog, QFrame, QGridLayout, QVBoxLayout, QWidget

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
    """调整普通用户授权，保存失败保留选择。"""

    def __init__(
        self,
        username: str,
        groups: frozenset[PermissionGroup],
        submit: Callable[[frozenset[PermissionGroup]], object],
        parent: QWidget | None = None,
    ) -> None:
        """创建用户授权对话框。"""
        super().__init__(parent)
        self.setWindowTitle(self.tr("用户权限"))
        self.setMinimumWidth(420)
        self.setProperty("role", "dialog")
        self._submit = submit
        layout = QVBoxLayout(self)
        layout.addWidget(Label(username, "val"))
        self.picker = PermissionPicker(groups)
        layout.addWidget(self.picker)
        note = Label(
            self.tr("可组合授权；业务权限包含必要的查看能力。未选择任何项则无业务权限。"), "meta"
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.error = Label("", "danger")
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)
        self.save_button = Button(self.tr("保存"))
        self.cancel_button = Button(self.tr("取消"))
        self.save_button.clicked.connect(self.submit)
        self.cancel_button.clicked.connect(self.reject)
        layout.addWidget(self.save_button)
        layout.addWidget(self.cancel_button)

    def submit(self) -> None:
        """提交整组授权并保留业务失败提示。"""
        try:
            self._submit(self.picker.groups())
        except (AuthError, ServiceError, StorageBusyError) as error:
            self.error.setText(_problem_text(error))
            self.error.show()
            return
        self.accept()
