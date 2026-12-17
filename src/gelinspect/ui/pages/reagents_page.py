"""试剂记录页：耗材库管理、校验记录和扫码查询。

所有角色可以查看和查询（查询只校验、不写记录）；有试剂管理权限的用户可在耗材库新增、编辑与删除耗材。
过期的批次整行高亮并写明“已过期”，剩余天数不超过 30 天的提示“即将到期”。
"""

from __future__ import annotations

from datetime import date

from PySide6.QtCore import QEvent, QModelIndex, Qt
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QScrollArea, QVBoxLayout, QWidget

from gelinspect.domain.entities import ReagentBatch
from gelinspect.domain.enums import ReagentCheckStatus
from gelinspect.domain.permissions import Permission
from gelinspect.interfaces.storage import (
    ConsumableRecord,
    ReagentCheckRecord,
    StorageBusyError,
)
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError
from gelinspect.services.reagent_service import EXPIRING_SOON_DAYS
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
    reagent_kind_label,
)
from gelinspect.ui.pages.consumable_dialog import ConsumableDialog, ConsumableDialogMode
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.card import Card
from gelinspect.ui.widgets.data_table import Column, DataTable
from gelinspect.ui.widgets.dialog import ConfirmDialog
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.reagent_result import ReagentResultView


def _local(value: object) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M") if hasattr(value, "astimezone") else ""


class ReagentsPage(QWidget):
    """试剂记录页。"""

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建页面。

        Args:
            services: 界面服务。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session: Session | None = None
        self._consumables: list[ConsumableRecord] = []
        self._checks: list[ReagentCheckRecord] = []
        self._error = ""
        self._focused_batch: tuple[str, str] | None = None

        self.setProperty("role", "root")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(scroll.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll)
        page = QWidget()
        page.setProperty("role", "root")
        scroll.setWidget(page)
        column = QVBoxLayout(page)
        column.setContentsMargins(24, 20, 24, 28)
        column.setSpacing(14)

        self.title = Label("", "h1")
        column.addWidget(self.title)

        self.query_card = Card(" ")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.query_input = QLineEdit()
        self.query_input.setMinimumHeight(44)
        self.query_input.returnPressed.connect(self.run_query)
        self.query_button = Button("", ButtonVariant.PRIMARY, icon="search")
        self.query_button.clicked.connect(self.run_query)
        row.addWidget(self.query_input, 1)
        row.addWidget(self.query_button)
        self.query_card.body.addLayout(row)
        self.query_hint = Label("", "meta")
        self.query_hint.setWordWrap(True)
        self.query_card.body.addWidget(self.query_hint)
        self.query_error = Label("", "warn")
        self.query_error.setWordWrap(True)
        self.query_error.setVisible(False)
        self.query_card.body.addWidget(self.query_error)
        self.query_result = ReagentResultView()
        self.query_card.body.addWidget(self.query_result)
        column.addWidget(self.query_card)

        tables = QHBoxLayout()
        tables.setSpacing(14)
        self.batch_card = Card(" ")
        lib_actions = QHBoxLayout()
        lib_actions.setSpacing(8)
        self.add_button = Button("", ButtonVariant.PRIMARY, icon="plus")
        self.add_button.clicked.connect(self.create_consumable)
        self.edit_button = Button("", ButtonVariant.SECONDARY)
        self.edit_button.clicked.connect(self.edit_selected_consumable)
        self.delete_button = Button("", ButtonVariant.SECONDARY)
        self.delete_button.clicked.connect(self.delete_selected_consumable)
        self.view_button = Button("", ButtonVariant.SECONDARY)
        self.view_button.clicked.connect(self.view_selected_consumable)
        lib_actions.addWidget(self.add_button)
        lib_actions.addWidget(self.edit_button)
        lib_actions.addWidget(self.delete_button)
        lib_actions.addWidget(self.view_button)
        lib_actions.addStretch(1)
        self.batch_card.body.addLayout(lib_actions)

        self.batch_table = DataTable(self._batch_columns())
        self.batch_table.view.selectionModel().selectionChanged.connect(self._sync_action_buttons)
        self.batch_table.view.doubleClicked.connect(self._on_row_double_clicked)
        self.batch_card.body.addWidget(self.batch_table)
        tables.addWidget(self.batch_card, 1)
        self.check_card = Card(" ")
        self.check_table = DataTable(self._check_columns())
        self.check_table.view.clicked.connect(self._check_row_clicked)
        self.check_card.body.addWidget(self.check_table)
        tables.addWidget(self.check_card, 1)
        column.addLayout(tables)

        column.addStretch(1)
        self.retranslate()

    # ------------------------------------------------------------------ 列定义

    def _batch_columns(self) -> list[Column]:
        return [
            Column("kind", self.tr("种类")),
            Column("batch", self.tr("批号"), mono=True),
            Column("product", self.tr("产品编码"), mono=True),
            Column("expiry", self.tr("效期"), mono=True),
            Column("days", self.tr("剩余天数"), mono=True, align_right=True),
            Column("status", self.tr("状态")),
        ]

    def _check_columns(self) -> list[Column]:
        return [
            Column("time", self.tr("时间"), mono=True),
            Column("actor", self.tr("操作者")),
            Column("kind", self.tr("种类")),
            Column("batch", self.tr("批号"), mono=True),
            Column("result", self.tr("结果")),
        ]

    # ------------------------------------------------------------------ 数据

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新。

        Args:
            session: 会话，退出登录时为 None。
        """
        self._session = session
        self.refresh()

    def refresh(self) -> None:
        """重新读取耗材库和校验记录。"""
        self._error = ""
        self._consumables, self._checks = [], []
        try:
            self._consumables = self._services.reagents.list_consumables(self._session)
            self._checks = list(self._services.reagents.recent_checks(self._session).items)
        except AuthError as error:
            self._error = describe_auth_error(error)
        except StorageBusyError:
            self._error = describe_storage_busy()
        self._render()
        self._sync_action_buttons()

    def focus_batch(self, kind: str, batch_no: str) -> None:
        """定位指定耗材记录。"""
        self._focused_batch = (kind, batch_no)
        self._render()

    def _selected_consumable(self) -> ConsumableRecord | None:
        indexes = self.batch_table.view.selectionModel().selectedRows()
        if not indexes:
            return None
        row = indexes[0].row()
        if 0 <= row < len(self._consumables):
            return self._consumables[row]
        return None

    def _can_manage(self) -> bool:
        return self._session is not None and self._session.can(Permission.REAGENT_MANAGE)

    def _sync_action_buttons(self) -> None:
        can_manage = self._can_manage()
        selected = self._selected_consumable() is not None
        self.add_button.setEnabled(can_manage)
        self.edit_button.setEnabled(can_manage and selected)
        self.delete_button.setEnabled(can_manage and selected)
        self.view_button.setEnabled(selected)

    def _open_dialog(
        self, mode: ConsumableDialogMode, consumable: ConsumableRecord | None = None
    ) -> None:
        dialog = ConsumableDialog(
            self._services,
            self._session,
            mode=mode,
            consumable=consumable,
            parent=self,
        )
        if dialog.exec() == ConsumableDialog.DialogCode.Accepted:
            self.refresh()

    def create_consumable(self) -> None:
        """打开新建/扫码录入耗材对话框。"""
        self._open_dialog("create")

    def edit_selected_consumable(self) -> None:
        """编辑选中的耗材记录。"""
        selected = self._selected_consumable()
        if selected is not None:
            self._open_dialog("edit", selected)

    def view_selected_consumable(self) -> None:
        """以只读方式查看选中的耗材记录。"""
        selected = self._selected_consumable()
        if selected is not None:
            self._open_dialog("view", selected)

    def _on_row_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid() or not (0 <= index.row() < len(self._consumables)):
            return
        record = self._consumables[index.row()]
        self._open_dialog("edit" if self._can_manage() else "view", record)

    def _check_row_clicked(self, index: QModelIndex) -> None:
        if not index.isValid() or not (0 <= index.row() < len(self._checks)):
            return
        record = self._checks[index.row()]
        if record.status is ReagentCheckStatus.VALID or record.record_id is None:
            return
        if not self._can_manage():
            self._error = self.tr("当前账号没有关闭试剂提醒的权限。")
            self.query_error.setText(self._error)
            self.query_error.setVisible(True)
            return
        if not ConfirmDialog.ask(
            self,
            self.tr("关闭提醒"),
            self.tr("关闭 {kind} {batch} 的处理提醒？批次、校验历史和实验记录保留。").format(
                kind=reagent_kind_label(record.kind), batch=record.batch_no
            ),
            confirm_text=self.tr("关闭提醒"),
        ):
            return
        try:
            self._services.reagents.dismiss_attention(
                self._session, record.kind, record.batch_no, record.record_id
            )
        except AuthError as error:
            self.query_error.setText(describe_auth_error(error))
            self.query_error.setVisible(True)
            return
        except StorageBusyError:
            self.query_error.setText(describe_storage_busy())
            self.query_error.setVisible(True)
            return
        self._focused_batch = None
        self.refresh()

    def delete_selected_consumable(self) -> None:
        """删除选中的耗材记录。"""
        selected = self._selected_consumable()
        if selected is None:
            return
        if not ConfirmDialog.ask(
            self,
            self.tr("删除耗材"),
            self.tr("确定删除耗材 {kind} 批号 {batch}？已发生的实验和校验记录不会受影响。").format(
                kind=reagent_kind_label(selected.kind),
                batch=selected.batch_no,
            ),
            confirm_text=self.tr("删除"),
        ):
            return
        try:
            self._services.reagents.delete_consumable(self._session, selected.consumable_id)
        except AuthError as error:
            self.query_error.setText(describe_auth_error(error))
            self.query_error.setVisible(True)
            return
        except ServiceError as error:
            self.query_error.setText(describe_service_error(error))
            self.query_error.setVisible(True)
            return
        except StorageBusyError:
            self.query_error.setText(describe_storage_busy())
            self.query_error.setVisible(True)
            return
        self.refresh()

    def run_query(self) -> None:
        """按输入框里的试剂码查询（只校验，不写记录）。"""
        raw = self.query_input.text().strip()
        if not raw:
            return
        self.query_error.setVisible(False)
        try:
            scan = self._services.reagents.lookup(self._session, raw)
        except Exception as error:
            from gelinspect.ui.labels import describe_error

            self.query_result.clear()
            self.query_error.set_role("danger")
            self.query_error.setText(describe_error(error))
            self.query_error.setVisible(True)
            return
        self.query_result.set_scan(scan)
        if scan.kind is not None and scan.batch_no:
            self.query_error.setText(
                self.tr("{kind} · 查询结果不写入校验记录").format(
                    kind=reagent_kind_label(scan.kind)
                )
            )
            self.query_error.set_role("meta")
            self.query_error.setVisible(True)

    # ------------------------------------------------------------------ 显示

    def _status(self, entry: ConsumableRecord, today: date) -> tuple[str, str | None]:
        """耗材的状态文字和高亮色调（过期红、即将到期黄、有效期未知红）。"""
        batch = ReagentBatch(
            kind=entry.kind,
            batch_no=entry.batch_no,
            expiry_date=entry.expiry_date,
            registered=True,
            labeled_sensitivity=entry.labeled_sensitivity,
        )
        status = batch.check(today)
        if status is ReagentCheckStatus.EXPIRED:
            return self.tr("已过期"), "danger"
        if status is ReagentCheckStatus.EXPIRY_UNKNOWN:
            return self.tr("有效期未知"), "danger"
        days = (entry.expiry_date - today).days if entry.expiry_date else None
        if days is not None and days <= EXPIRING_SOON_DAYS:
            return self.tr("即将到期"), "warning"
        return self.tr("有效"), None

    def _render(self) -> None:
        today = self._services.reagents.today()
        rows = []
        for entry in self._consumables:
            text, tone = self._status(entry, today)
            days = (entry.expiry_date - today).days if entry.expiry_date else None
            row: dict[str, object] = {
                "kind": reagent_kind_label(entry.kind),
                "batch": entry.batch_no,
                "product": entry.product_code,
                "expiry": entry.expiry_date.isoformat() if entry.expiry_date else "",
                "days": "" if days is None else days,
                "status": text,
            }
            if tone is not None:
                row["_tone"] = tone
            rows.append(row)
        self.batch_table.set_rows(rows)
        if self._focused_batch is not None:
            kind, batch_no = self._focused_batch
            row_index = next(
                (
                    i
                    for i, item in enumerate(self._consumables)
                    if item.kind.value == kind and item.batch_no == batch_no
                ),
                None,
            )
            if row_index is not None:
                self.batch_table.view.selectRow(row_index)
                self.batch_table.view.scrollTo(self.batch_table.model.index(row_index, 0))
        self.batch_table.set_empty_text(
            self._error or self.tr("耗材库暂无记录"),
            "" if self._error else self.tr("点击上方“新建录入”通过扫码或手动添加耗材"),
        )
        check_rows = []
        for record in self._checks:
            result = {
                ReagentCheckStatus.VALID: self.tr("通过"),
                ReagentCheckStatus.EXPIRED: self.tr("已过期，锁定"),
                ReagentCheckStatus.NOT_REGISTERED: self.tr("未备案，锁定"),
                ReagentCheckStatus.EXPIRY_UNKNOWN: self.tr("有效期未知，锁定"),
                ReagentCheckStatus.MISSING: self.tr("缺少，锁定"),
            }[record.status]
            check_row: dict[str, object] = {
                "time": _local(record.checked_at),
                "actor": record.actor,
                "kind": reagent_kind_label(record.kind),
                "batch": record.batch_no,
                "result": result,
            }
            if record.status is not ReagentCheckStatus.VALID:
                check_row["_tone"] = "danger"
            check_rows.append(check_row)
        self.check_table.set_rows(check_rows)
        if self._focused_batch is not None:
            kind, batch_no = self._focused_batch
            check_idx = next(
                (
                    i
                    for i, rec in enumerate(self._checks)
                    if rec.kind.value == kind and rec.batch_no == batch_no
                ),
                None,
            )
            if check_idx is not None:
                self.check_table.view.selectRow(check_idx)
                self.check_table.view.scrollTo(self.check_table.model.index(check_idx, 0))
        self.check_table.set_empty_text(self.tr("还没有校验记录"))

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.title.setText(self.tr("试剂记录"))
        self.query_card.set_title(self.tr("扫码查询"))
        self.query_input.setPlaceholderText(self.tr("扫码或输入试剂码，按回车查询"))
        self.query_input.setAccessibleName(self.tr("试剂码"))
        self.query_button.setText(self.tr("查询"))
        self.query_hint.setText(
            self.tr("查询只检查备案和效期，不会录入耗材库；如需保存请点击下方“新建录入”。")
        )
        self.batch_card.set_title(self.tr("耗材库"))
        self.add_button.setText(self.tr("新建录入"))
        self.edit_button.setText(self.tr("编辑"))
        self.delete_button.setText(self.tr("删除"))
        self.view_button.setText(self.tr("查看"))
        self.batch_table.set_columns(self._batch_columns())
        self.check_card.set_title(self.tr("校验记录"))
        self.check_table.set_columns(self._check_columns())
        self._render()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
