"""报告中心的对话框：签署（再次输入密码）和批量导出。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from gelinspect.interfaces.storage import ReportRecord, StorageBusyError
from gelinspect.services.auth import AuthError
from gelinspect.services.errors import ServiceError
from gelinspect.services.reporting.report_service import (
    ExportResult,
    SigningNotAllowedError,
)
from gelinspect.ui.labels import (
    describe_auth_error,
    describe_service_error,
    describe_storage_busy,
)
from gelinspect.ui.report_labels import describe_signing_blocks
from gelinspect.ui.theme.tokens import current_tokens
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.label import Label

ErrorFactory = Callable[[], str]


def _error_text(error: Exception) -> str:
    """把签署、导出时可能出现的异常说成当前语言的话。"""
    if isinstance(error, AuthError):
        return describe_auth_error(error)
    if isinstance(error, SigningNotAllowedError):
        return "\n".join(describe_signing_blocks(error.blocks))
    if isinstance(error, ServiceError):
        return describe_service_error(error)
    if isinstance(error, StorageBusyError):
        return describe_storage_busy()
    raise error


class SignDialog(QDialog):
    """签署对话框：再次输入密码确认身份。

    密码只在内存里传给服务层，不保存、不写日志。失败（密码错误、有待复核等）时对话框保持打开，
    显示原因；成功后关闭。
    """

    def __init__(
        self,
        apply: Callable[[str], None],
        *,
        subject: str,
        signer: str,
        parent: QWidget | None = None,
    ) -> None:
        """创建对话框。

        Args:
            apply: 执行签署的函数，参数是密码；失败时抛出服务层的异常。
            subject: 要签署的对象，例如试验标识或批号。
            signer: 签署人（当前登录用户的显示名）。
            parent: 父窗口。
        """
        super().__init__(parent)
        self._apply = apply
        self._subject = subject
        self._signer = signer
        self._error_factory: ErrorFactory | None = None
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(6)
        self._title = Label("", "h2")
        self._intro = Label("", "body")
        self._intro.setWordWrap(True)
        self._note = Label("", "meta")
        self._note.setWordWrap(True)
        layout.addWidget(self._title)
        layout.addWidget(self._intro)
        self._password_label = Label("", "lab")
        self._password_label.setContentsMargins(0, 8, 0, 0)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setMinimumHeight(current_tokens().space.touch)
        layout.addWidget(self._password_label)
        layout.addWidget(self.password)
        layout.addWidget(self._note)
        self.error_label = Label("", "danger")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        layout.addSpacing(8)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = Button("", ButtonVariant.SECONDARY)
        self.ok_button = Button("", ButtonVariant.PRIMARY)
        for button in (self.cancel_button, self.ok_button):
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.cancel_button.setAutoDefault(False)
        self.ok_button.setDefault(True)
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button.clicked.connect(self._submit)
        self.password.returnPressed.connect(self._submit)
        self.retranslate()

    def _submit(self) -> None:
        password = self.password.text()
        self.ok_button.setEnabled(False)
        accepted = False
        try:
            self._apply(password)
            accepted = True
        except Exception as error:
            from gelinspect.ui.labels import describe_error

            self.password.clear()
            self._show(partial(describe_error, error))
            return
        finally:
            if not accepted:
                self.ok_button.setEnabled(True)
        self.password.clear()
        self.accept()

    def _show(self, factory: ErrorFactory) -> None:
        self._error_factory = factory
        self.error_label.setText(factory())
        self.error_label.setVisible(True)

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.setWindowTitle(self.tr("签署报告"))
        self._title.setText(self.tr("签署报告"))
        self._intro.setText(
            self.tr("{signer} 将签署 {subject}。请再次输入你的登录密码确认身份。").format(
                signer=self._signer, subject=self._subject
            )
        )
        self._password_label.setText(self.tr("登录密码"))
        self._note.setText(
            self.tr(
                "签署后试验的结果和复核将被锁定，生成带数字签名的 PDF；如需修改需验证密码取消签署。"
            )
        )
        self.cancel_button.setText(self.tr("取消"))
        self.ok_button.setText(self.tr("签署"))
        for button in (self.cancel_button, self.ok_button):
            button.setAccessibleName(button.text())
        if self._error_factory is not None:
            self.error_label.setText(self._error_factory())

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()


class UnsignDialog(QDialog):
    """取消签署对话框：填写原因并验证当前操作员登录密码。"""

    def __init__(
        self,
        apply: Callable[[str, str], None],
        *,
        subject: str,
        operator: str,
        parent: QWidget | None = None,
    ) -> None:
        """创建取消签署弹窗。

        Args:
            apply: 执行取消签署的回调，参数为 ``(password, reason)``。
            subject: 试验标识。
            operator: 当前操作员显示名称。
            parent: 父控件。
        """
        super().__init__(parent)
        self._apply = apply
        self._subject = subject
        self._operator = operator
        self._error_factory: ErrorFactory | None = None
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        self._title = Label("", "h2")
        self._intro = Label("", "body")
        self._intro.setWordWrap(True)
        self._reason_label = Label("", "lab")
        self.reason_edit = QPlainTextEdit()
        self.reason_edit.setFixedHeight(88)
        self._password_label = Label("", "lab")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setMinimumHeight(44)
        self.error_label = Label("", "danger")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        self._note = Label("", "meta")
        self._note.setWordWrap(True)
        for widget in (
            self._title,
            self._intro,
            self._reason_label,
            self.reason_edit,
            self._password_label,
            self.password,
            self.error_label,
            self._note,
        ):
            layout.addWidget(widget)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        self.cancel_button = Button("", ButtonVariant.SECONDARY)
        self.ok_button = Button("", ButtonVariant.DANGER)
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button.clicked.connect(self._submit)
        self.password.returnPressed.connect(self._submit)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        layout.addLayout(buttons)
        self.retranslate()
        self.reason_edit.setFocus()

    def _submit(self) -> None:
        reason = self.reason_edit.toPlainText().strip()
        if not reason:
            self._show(lambda: self.tr("请填写取消签署的原因"))
            self.reason_edit.setFocus()
            return
        password = self.password.text()
        if not password:
            self._show(lambda: self.tr("请输入当前登录密码"))
            self.password.setFocus()
            return
        self.error_label.setVisible(False)
        self.ok_button.setEnabled(False)
        accepted = False
        try:
            self._apply(password, reason)
            accepted = True
        except Exception as error:
            from gelinspect.ui.labels import describe_error

            self.password.clear()
            self._show(partial(describe_error, error))
            return
        finally:
            if not accepted:
                self.ok_button.setEnabled(True)
        self.password.clear()
        self.accept()

    def _show(self, factory: ErrorFactory) -> None:
        self._error_factory = factory
        self.error_label.setText(factory())
        self.error_label.setVisible(True)

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.setWindowTitle(self.tr("取消签署"))
        self._title.setText(self.tr("取消签署"))
        self._intro.setText(
            self.tr(
                "{operator} 即将取消 {subject} 的已签署状态。请填写原因并输入登录密码确认。"
            ).format(operator=self._operator, subject=self._subject)
        )
        self._reason_label.setText(self.tr("取消签署原因（必填）"))
        self.reason_edit.setPlaceholderText(self.tr("例如：发现单管人工复核有误，需要退回修改"))
        self._password_label.setText(self.tr("登录密码"))
        self._note.setText(
            self.tr(
                "原签署 PDF 与审计记录将完整保留；取消后试验退回已完成状态，"
                "可重新复核并签署新版本。"
            )
        )
        self.cancel_button.setText(self.tr("取消"))
        self.ok_button.setText(self.tr("确认取消签署"))
        for button in (self.cancel_button, self.ok_button):
            button.setAccessibleName(button.text())
        if self._error_factory is not None:
            self.error_label.setText(self._error_factory())

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()


@dataclass(frozen=True, slots=True)
class BatchExportCandidate:
    """批量导出实验报告的一条可勾选项（支持已签署和未签署实验）。"""

    target_id: str
    experiment_id: str
    signed: bool = False
    signed_by: str | None = None
    signed_at: datetime | None = None


class BatchExportDialog(QDialog):
    """批量导出对话框：勾选实验报告（已签署或未签署），选目录，导出 PDF 和清单 CSV。"""

    def __init__(
        self,
        records: Sequence[ReportRecord | BatchExportCandidate],
        export: Callable[[Sequence[str], str], ExportResult],
        parent: QWidget | None = None,
    ) -> None:
        """创建对话框。

        Args:
            records: 可导出的报告记录或实验候选项。
            export: 执行导出的函数 ``(目标标识列表, 目录)``，失败时抛出服务层的异常。
            parent: 父窗口。
        """
        super().__init__(parent)
        self._records = [
            r
            if isinstance(r, BatchExportCandidate)
            else BatchExportCandidate(
                target_id=r.report_id,
                experiment_id=r.experiment_id or r.report_id,
                signed=r.signed,
                signed_by=r.signed_by,
                signed_at=r.signed_at,
            )
            for r in records
        ]
        self._export = export
        self._result: ExportResult | None = None
        self._error_factory: ErrorFactory | None = None
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(8)
        self._title = Label("", "h2")
        self._intro = Label("", "body")
        self._intro.setWordWrap(True)
        layout.addWidget(self._title)
        layout.addWidget(self._intro)
        self.list = QListWidget()
        self.list.setMinimumHeight(180)
        for record in self._records:
            item = QListWidgetItem("")
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            item.setData(Qt.ItemDataRole.UserRole, record.target_id)
            self.list.addItem(item)
        layout.addWidget(self.list)
        select = QHBoxLayout()
        self.all_button = Button("", ButtonVariant.SECONDARY)
        self.none_button = Button("", ButtonVariant.SECONDARY)
        select.addWidget(self.all_button)
        select.addWidget(self.none_button)
        select.addStretch(1)
        layout.addLayout(select)
        self._directory_label = Label("", "lab")
        layout.addWidget(self._directory_label)
        row = QHBoxLayout()
        self.directory = QLineEdit()
        self.directory.setMinimumHeight(current_tokens().space.touch)
        self.browse_button = Button("", ButtonVariant.SECONDARY)
        row.addWidget(self.directory, 1)
        row.addWidget(self.browse_button)
        layout.addLayout(row)
        self.result_label = Label("", "body")
        self.result_label.setWordWrap(True)
        self.result_label.setVisible(False)
        layout.addWidget(self.result_label)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.close_button = Button("", ButtonVariant.SECONDARY)
        self.export_button = Button("", ButtonVariant.PRIMARY)
        for button in (self.close_button, self.export_button):
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.reject)
        self.export_button.clicked.connect(self._run)
        self.browse_button.clicked.connect(self._browse)
        self.all_button.clicked.connect(lambda: self._check_all(Qt.CheckState.Checked))
        self.none_button.clicked.connect(lambda: self._check_all(Qt.CheckState.Unchecked))
        self.retranslate()

    def _label_of(self, record: BatchExportCandidate) -> str:
        what = record.experiment_id
        if not record.signed:
            return f"{what}  ·  {self.tr('未签署')}"
        when = (
            ""
            if record.signed_at is None
            else record.signed_at.astimezone().strftime("%Y-%m-%d %H:%M")
        )
        return f"{what}  ·  {self.tr('已签署')}  ·  {record.signed_by or ''}  ·  {when}"

    @property
    def export_result(self) -> ExportResult | None:
        """最近一次导出的结果，还没有导出时为 None。"""
        return self._result

    def selected_ids(self) -> list[str]:
        """勾选的报告标识。

        Returns:
            报告标识列表。
        """
        ids: list[str] = []
        for index in range(self.list.count()):
            item = self.list.item(index)
            if item is not None and item.checkState() is Qt.CheckState.Checked:
                ids.append(str(item.data(Qt.ItemDataRole.UserRole)))
        return ids

    def _check_all(self, state: Qt.CheckState) -> None:
        for index in range(self.list.count()):
            item = self.list.item(index)
            if item is not None:
                item.setCheckState(state)

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, self.tr("选择导出目录"))
        if chosen:
            self.directory.setText(chosen)

    def _run(self) -> None:
        directory = self.directory.text().strip()
        ids = self.selected_ids()
        if not ids:
            self._show(lambda: self.tr("请至少勾选一份报告。"), error=True)
            return
        if not directory:
            self._show(lambda: self.tr("请先选择导出目录。"), error=True)
            return
        self.export_button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._result = self._export(ids, directory)
        except (AuthError, ServiceError, StorageBusyError) as error:
            self._show(partial(_error_text, error), error=True)
            return
        except OSError as error:
            from gelinspect.ui.labels import describe_error

            self._show(partial(describe_error, error), error=True)
            return
        finally:
            QApplication.restoreOverrideCursor()
            self.export_button.setEnabled(True)
        self._show(self._summary, error=bool(self._result.failures))

    def _summary(self) -> str:
        result = self._result
        if result is None:
            return ""
        text = self.tr("已导出 {n} 份到 {dir}，用时 {s:.2f} 秒。清单：{manifest}").format(
            n=result.exported,
            dir=str(result.directory),
            s=result.elapsed_s,
            manifest=result.manifest.name,
        )
        if result.failures:
            reasons = {
                "missing": self.tr("文件不存在"),
                "hash_mismatch": self.tr("与入库的哈希不符（可能被改动）"),
                "unsigned": self.tr("没有签名"),
                "revoked": self.tr("已取消签署"),
                "not_found": self.tr("没有这条记录"),
            }
            text += "\n" + self.tr("有 {n} 份没有导出：").format(n=len(result.failures))
            text += "；".join(
                reasons.get(failure.reason, self.tr("导出异常")) for failure in result.failures
            )
        return text

    def _show(self, factory: ErrorFactory, *, error: bool) -> None:
        self._error_factory = factory
        self.result_label.set_role("danger" if error else "ok")
        self.result_label.setText(factory())
        self.result_label.setVisible(True)

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.setWindowTitle(self.tr("导出实验报告"))
        self._title.setText(self.tr("导出实验报告"))
        self._intro.setText(
            self.tr(
                "把勾选的实验报告导出到一个目录，并写一份清单 CSV。"
                "已签署实验导出带数字签名的正式 PDF，未签署实验按当前排版导出 PDF。"
            )
        )
        for index, record in enumerate(self._records):
            item = self.list.item(index)
            if item is not None:
                item.setText(self._label_of(record))
        self.all_button.setText(self.tr("全选"))
        self.none_button.setText(self.tr("全不选"))
        self._directory_label.setText(self.tr("导出目录"))
        self.browse_button.setText(self.tr("浏览…"))
        self.close_button.setText(self.tr("关闭"))
        self.export_button.setText(self.tr("导出"))
        for button in (self.close_button, self.export_button):
            button.setAccessibleName(button.text())
        if self._error_factory is not None:
            self.result_label.setText(self._error_factory())

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
