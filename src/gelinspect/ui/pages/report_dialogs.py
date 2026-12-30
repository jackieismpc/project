"""报告中心的对话框：签署（再次输入密码）和批量导出。"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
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
    CertificateInstallResult,
    CertificateInstallStatus,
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
    """签署对话框：展示电子签名声明、再次输入密码确认身份并可填写签署注释。

    密码只在内存里传给服务层，不保存、不写日志。失败（密码错误、有待复核等）时对话框保持打开，
    显示原因；成功后关闭。
    """

    def __init__(
        self,
        apply: Callable[[str], None] | Callable[[str, str], None],
        *,
        subject: str,
        signer: str,
        parent: QWidget | None = None,
    ) -> None:
        """创建对话框。

        Args:
            apply: 执行签署的函数，参数为 ``(password,)`` 或 ``(password, comment)``；
                失败时抛出服务层的异常。
            subject: 要签署的对象，例如试验标识或批号。
            signer: 签署人（当前登录用户的显示名）。
            parent: 父窗口。
        """
        super().__init__(parent)
        self._apply = apply
        self._accepts_comment = len(inspect.signature(apply).parameters) >= 2
        self._subject = subject
        self._signer = signer
        self._error_factory: ErrorFactory | None = None
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(6)
        self._title = Label("", "h2")
        self._intro = Label("", "body")
        self._intro.setWordWrap(True)
        self._declaration_box = QFrame()
        self._declaration_box.setProperty("role", "tile")
        decl_layout = QVBoxLayout(self._declaration_box)
        decl_layout.setContentsMargins(12, 10, 12, 10)
        self._declaration = Label("", "meta")
        self._declaration.setWordWrap(True)
        decl_layout.addWidget(self._declaration)
        self._note = Label("", "meta")
        self._note.setWordWrap(True)
        layout.addWidget(self._title)
        layout.addWidget(self._intro)
        layout.addSpacing(4)
        layout.addWidget(self._declaration_box)
        self._password_label = Label("", "lab")
        self._password_label.setContentsMargins(0, 8, 0, 0)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setMinimumHeight(current_tokens().space.touch)
        layout.addWidget(self._password_label)
        layout.addWidget(self.password)
        self._comment_label = Label("", "lab")
        self._comment_label.setContentsMargins(0, 8, 0, 0)
        self.comment_edit = QPlainTextEdit()
        self.comment_edit.setFixedHeight(76)
        layout.addWidget(self._comment_label)
        layout.addWidget(self.comment_edit)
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
        comment = self.comment_edit.toPlainText().strip()
        self.ok_button.setEnabled(False)
        accepted = False
        try:
            if self._accepts_comment:
                self._apply(password, comment)  # type: ignore[call-arg]
            else:
                self._apply(password)  # type: ignore[call-arg]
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
        self._declaration.setText(
            self.tr(
                "电子签名声明：本人确认本次电子签名与手写纸质签名具有同等法律约束力；"
                "共享、冒用或伪造电子签名将承担相应责任。"
            )
        )
        self._password_label.setText(self.tr("登录密码"))
        self._comment_label.setText(self.tr("签署注释（选填）"))
        self.comment_edit.setPlaceholderText(self.tr("可填写复核说明或签署备注（选填）"))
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


class InstallCertificateDialog(QDialog):
    """安装数字签名证书引导对话框（Windows 支持一键自动安装，同时支持另存为证书文件）。"""

    def __init__(
        self,
        install: Callable[[], CertificateInstallResult],
        export_file: Callable[[], bool],
        *,
        platform: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """创建安装证书对话框。

        Args:
            install: 执行一键自动安装的回调。
            export_file: 另存为证书文件的回调，成功导出返回 True。
            platform: 当前平台标识（默认 ``sys.platform``，测试可注入）。
            parent: 父窗口。
        """
        super().__init__(parent)
        self._install = install
        self._export_file = export_file
        self._is_windows = (platform or sys.platform) == "win32"
        self._status_factory: ErrorFactory | None = None
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(500)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(10)

        self._title = Label("", "h2")
        self._intro = Label("", "body")
        self._intro.setWordWrap(True)
        layout.addWidget(self._title)
        layout.addWidget(self._intro)

        self._tip_box = QFrame()
        self._tip_box.setProperty("role", "tile")
        tip_layout = QVBoxLayout(self._tip_box)
        tip_layout.setContentsMargins(12, 10, 12, 10)
        self._tip_label = Label("", "meta")
        self._tip_label.setWordWrap(True)
        tip_layout.addWidget(self._tip_label)
        layout.addWidget(self._tip_box)

        self.status_label = Label("", "body")
        self.status_label.setWordWrap(True)
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)

        layout.addSpacing(6)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.export_button = Button("", ButtonVariant.SECONDARY)
        self.close_button = Button("", ButtonVariant.SECONDARY)
        self.install_button = Button("", ButtonVariant.PRIMARY)
        for button in (self.export_button, self.close_button, self.install_button):
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        buttons.addWidget(self.export_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        buttons.addWidget(self.install_button)
        layout.addLayout(buttons)

        self.export_button.setAutoDefault(False)
        self.close_button.setAutoDefault(False)
        self.install_button.setDefault(self._is_windows)
        self.install_button.setVisible(self._is_windows)

        self.export_button.clicked.connect(self._on_export)
        self.close_button.clicked.connect(self.accept)
        self.install_button.clicked.connect(self._on_install)
        self.retranslate()

    def _show_status(self, factory: ErrorFactory, *, role: str) -> None:
        self._status_factory = factory
        self.status_label.set_role(role)
        self.status_label.setText(factory())
        self.status_label.setVisible(True)

    def _on_install(self) -> None:
        self.install_button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = self._install()
        except Exception as error:
            from gelinspect.ui.labels import describe_error

            self._show_status(partial(describe_error, error), role="danger")
            return
        finally:
            QApplication.restoreOverrideCursor()
            self.install_button.setEnabled(True)

        if result.status is CertificateInstallStatus.INSTALLED:
            self._show_status(
                lambda: self.tr(
                    "证书已成功安装到本机受信任的根证书颁发机构。"
                    "重新打开已签署的 PDF 报告即可显示“签名有效”"
                    "（Adobe Reader 需在设置中勾选集成 Windows 证书存储区）。"
                ),
                role="ok",
            )
        elif result.status is CertificateInstallStatus.ALREADY_INSTALLED:
            self._show_status(
                lambda: self.tr("本机已安装当前签名证书，无需重复安装。"),
                role="ok",
            )
        elif result.status is CertificateInstallStatus.CANCELLED:
            self._show_status(
                lambda: self.tr("已取消系统证书安装。如需稍后安装，可再次点击“一键安装证书”。"),
                role="meta",
            )
        else:
            self._show_status(
                lambda: self.tr(
                    "当前操作系统暂不支持一键自动安装，请点击“另存为证书文件…”手动导入。"
                ),
                role="meta",
            )

    def _on_export(self) -> None:
        if self._export_file():
            self._show_status(
                lambda: self.tr("签名证书文件已保存，可拷贝到其他电脑或阅读器中导入信任。"),
                role="ok",
            )

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.setWindowTitle(self.tr("安装签名证书"))
        self._title.setText(self.tr("安装数字签名证书"))
        self._intro.setText(
            self.tr(
                "安装本机签名证书到系统“受信任的根证书颁发机构”后，"
                "在 WPS、福昕等 PDF 阅读器中打开已签署报告即可显示绿色“签名有效”。"
            )
        )
        if self._is_windows:
            self._tip_label.setText(
                self.tr(
                    "提示：点击“一键安装证书”后，Windows 会弹出一次系统安全确认窗口，"
                    "点击“是”即可完成安装（无需管理员权限）。"
                    "如需在其他电脑查看报告，可点击“另存为证书文件…”拷贝导入。"
                )
            )
        else:
            self._tip_label.setText(
                self.tr(
                    "提示：当前系统需手动导入证书。请点击“另存为证书文件…”保存 .cer 证书，"
                    "再导入系统钥匙串或 PDF 阅读器的可信证书列表中。"
                )
            )
        self.export_button.setText(self.tr("另存为证书文件…"))
        self.close_button.setText(self.tr("关闭"))
        self.install_button.setText(self.tr("一键安装证书"))
        for button in (self.export_button, self.close_button, self.install_button):
            button.setAccessibleName(button.text())
        if self._status_factory is not None:
            self.status_label.setText(self._status_factory())

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
