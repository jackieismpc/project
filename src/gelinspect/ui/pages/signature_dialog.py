"""个人电子签名管理对话框：支持手动绘制或导入图片，仅可编辑本人签名。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from gelinspect.interfaces.storage import StorageBusyError
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import AuthError, Session
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.signature_image import MAX_SIGNATURE_BYTES, normalize_signature_image
from gelinspect.ui.labels import describe_auth_error, describe_service_error, describe_storage_busy
from gelinspect.ui.widgets.button import Button, ButtonVariant
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.signature_pad import SignaturePad
from gelinspect.ui.widgets.tabs import Tabs


class SignatureDialog(QDialog):
    """个人电子签名配置弹窗。"""

    def __init__(
        self,
        services: AppServices,
        session: Session,
        parent: QWidget | None = None,
    ) -> None:
        """创建电子签名弹窗。

        Args:
            services: 界面服务。
            session: 当前登录会话（仅操作本人签名）。
            parent: 父控件。
        """
        super().__init__(parent)
        self._services = services
        self._session = session
        self._uploaded_bytes: bytes | None = None
        self._has_saved = False
        self.changed = False
        self.setProperty("role", "dialog")
        self.setModal(True)
        self.setMinimumWidth(540)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        self.title_label = Label("", "h2")
        self.subtitle_label = Label("", "meta")
        self.subtitle_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        layout.addWidget(self.subtitle_label)

        self.preview_caption = Label("", "lab")
        layout.addWidget(self.preview_caption)
        self.preview_box = QLabel()
        self.preview_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_box.setFixedSize(300, 100)
        self.preview_box.setStyleSheet(
            "background:#FFFFFF;border:1px solid #D0D7DE;border-radius:6px;color:#6B7280;"
        )
        preview_row = QHBoxLayout()
        preview_row.addWidget(self.preview_box)
        preview_row.addStretch(1)
        layout.addLayout(preview_row)

        self.tabs = Tabs()
        self.tabs.add_tab("")
        self.tabs.add_tab("")
        layout.addWidget(self.tabs)

        self.stack = QStackedWidget()
        # Tab 0: 手动绘制
        draw_page = QWidget()
        draw_layout = QVBoxLayout(draw_page)
        draw_layout.setContentsMargins(0, 6, 0, 0)
        draw_layout.setSpacing(8)
        self.pad = SignaturePad()
        draw_layout.addWidget(self.pad)
        pad_tools = QHBoxLayout()
        self.undo_button = Button("", ButtonVariant.SECONDARY)
        self.clear_pad_button = Button("", ButtonVariant.SECONDARY)
        pad_tools.addWidget(self.undo_button)
        pad_tools.addWidget(self.clear_pad_button)
        pad_tools.addStretch(1)
        draw_layout.addLayout(pad_tools)
        self.stack.addWidget(draw_page)

        # Tab 1: 导入图片
        upload_page = QWidget()
        upload_layout = QVBoxLayout(upload_page)
        upload_layout.setContentsMargins(0, 6, 0, 0)
        upload_layout.setSpacing(8)
        upload_row = QHBoxLayout()
        self.choose_file_button = Button("", ButtonVariant.SECONDARY, icon="folder-open")
        self.upload_hint = Label("", "meta")
        self.upload_hint.setWordWrap(True)
        upload_row.addWidget(self.choose_file_button)
        upload_row.addWidget(self.upload_hint, 1)
        upload_layout.addLayout(upload_row)
        self.upload_preview = QLabel()
        self.upload_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.upload_preview.setFixedSize(300, 100)
        self.upload_preview.setStyleSheet(
            "background:#FFFFFF;border:1px dashed #D0D7DE;border-radius:6px;color:#6B7280;"
        )
        upload_layout.addWidget(self.upload_preview)
        upload_layout.addStretch(1)
        self.stack.addWidget(upload_page)
        layout.addWidget(self.stack)

        self.error_label = Label("", "danger")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.remove_button = Button("", ButtonVariant.DANGER)
        actions.addWidget(self.remove_button)
        actions.addStretch(1)
        self.cancel_button = Button("", ButtonVariant.SECONDARY)
        self.save_button = Button("", ButtonVariant.PRIMARY, icon="check")
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.save_button)
        layout.addLayout(actions)

        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.pad.changed.connect(self._sync_buttons)
        self.undo_button.clicked.connect(self.pad.undo)
        self.clear_pad_button.clicked.connect(self.pad.clear)
        self.choose_file_button.clicked.connect(self._choose_image)
        self.remove_button.clicked.connect(self._clear_saved)
        self.cancel_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(self._save)

        self._load_existing()
        self.retranslate()
        self._sync_buttons()

    def _load_existing(self) -> None:
        try:
            existing = self._services.users.get_own_signature(self._session)
        except (AuthError, StorageBusyError):
            existing = None
        self._has_saved = existing is not None
        self._show_pixmap(self.preview_box, existing)

    @staticmethod
    def _show_pixmap(target: QLabel, png_bytes: bytes | None) -> None:
        if png_bytes:
            pixmap = QPixmap()
            if pixmap.loadFromData(png_bytes, "PNG"):
                scaled = pixmap.scaled(
                    target.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                target.setPixmap(scaled)
                return
        target.setPixmap(QPixmap())

    def _on_tab_changed(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        self.error_label.setVisible(False)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.undo_button.setEnabled(self.pad.has_strokes())
        self.clear_pad_button.setEnabled(self.pad.has_strokes())
        self.remove_button.setEnabled(self._has_saved)
        if self.tabs.current() == 0:
            self.save_button.setEnabled(self.pad.has_strokes())
        else:
            self.save_button.setEnabled(self._uploaded_bytes is not None)

    def _choose_image(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            self.tr("选择签名图片"),
            "",
            self.tr("图片文件 (*.png *.jpg *.jpeg *.bmp *.webp);;所有文件 (*)"),
        )
        if not chosen:
            return
        try:
            chosen_path = Path(chosen)
            if chosen_path.stat().st_size > MAX_SIGNATURE_BYTES:
                raise ServiceError("签名图片文件过大（上限 5 MB）", ServiceErrorCode.INVALID_INPUT)
            raw = chosen_path.read_bytes()
            normalized, _ = normalize_signature_image(raw)
        except OSError as exc:
            self._show_error(self.tr("无法读取文件：{reason}").format(reason=exc))
            return
        except ServiceError as error:
            self._show_error(describe_service_error(error))
            return
        self.error_label.setVisible(False)
        self._uploaded_bytes = normalized
        self._show_pixmap(self.upload_preview, normalized)
        self._sync_buttons()

    def _save(self) -> None:
        self.error_label.setVisible(False)
        if self.tabs.current() == 0:
            if not self.pad.has_strokes():
                self._show_error(self.tr("请先在画板上绘制签名"))
                return
            raw = self.pad.export_png_bytes()
            source = "draw"
        else:
            if self._uploaded_bytes is None:
                self._show_error(self.tr("请先选择签名图片"))
                return
            raw = self._uploaded_bytes
            source = "upload"
        try:
            self._services.users.set_own_signature(self._session, raw, source=source)
        except AuthError as error:
            self._show_error(describe_auth_error(error))
            return
        except ServiceError as error:
            self._show_error(describe_service_error(error))
            return
        except StorageBusyError:
            self._show_error(describe_storage_busy())
            return
        self.changed = True
        self.accept()

    def _clear_saved(self) -> None:
        self.error_label.setVisible(False)
        try:
            self._services.users.clear_own_signature(self._session)
        except AuthError as error:
            self._show_error(describe_auth_error(error))
            return
        except StorageBusyError:
            self._show_error(describe_storage_busy())
            return
        self._has_saved = False
        self.changed = True
        self._show_pixmap(self.preview_box, None)
        self.retranslate()
        self._sync_buttons()

    def _show_error(self, text: str) -> None:
        self.error_label.setText(text)
        self.error_label.setVisible(True)

    def retranslate(self) -> None:
        """按当前语言刷新全部文字。"""
        self.setWindowTitle(self.tr("我的电子签名"))
        self.title_label.setText(self.tr("我的电子签名"))
        self.subtitle_label.setText(
            self.tr("电子签名用于签署实验报告并自动标准化为固定版式尺寸。仅本人可编辑自己的签名。")
        )
        self.preview_caption.setText(self.tr("当前已保存签名"))
        if not self._has_saved:
            self.preview_box.setText(self.tr("尚未设置电子签名"))
        self.tabs.set_tab_text(0, self.tr("手动绘制"))
        self.tabs.set_tab_text(1, self.tr("导入图片"))
        self.undo_button.setText(self.tr("撤销"))
        self.clear_pad_button.setText(self.tr("清空画板"))
        self.choose_file_button.setText(self.tr("选择图片…"))
        self.upload_hint.setText(self.tr("支持 PNG/JPG/BMP/WebP，系统会自动去白底并统一版式比例。"))
        if self._uploaded_bytes is None:
            self.upload_preview.setText(self.tr("选择图片后在此预览标准化效果"))
        self.remove_button.setText(self.tr("清除签名"))
        self.cancel_button.setText(self.tr("取消"))
        self.save_button.setText(self.tr("保存签名"))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
