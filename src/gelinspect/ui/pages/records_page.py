"""实验记录页面：统一列表页与单次实验完整报告详情页。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QMetaMethod, Signal
from PySide6.QtWidgets import QStackedWidget, QVBoxLayout, QWidget

from gelinspect.domain.permissions import Permission
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import Session
from gelinspect.ui.pages.history_page import HistoryPage
from gelinspect.ui.pages.reports_page import ReportsPage


class RecordsPage(QWidget):
    """实验记录页：主视图为统一实验记录列表，点开报告后进入完整报告详情页。"""

    experimentRequested = Signal(str)  # noqa: N815
    reportRequested = Signal(str)  # noqa: N815
    navigationRequested = Signal(str)  # noqa: N815
    signedExperiment = Signal(str)  # noqa: N815
    experimentDataRequested = Signal(str)  # noqa: N815
    backRequested = Signal()  # noqa: N815

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建实验记录页。

        Args:
            services: 应用服务集合。
            parent: 父控件。
        """
        super().__init__(parent)
        self._session: Session | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.stack = QStackedWidget()
        self.history_page = HistoryPage(services)
        self.reports_page = ReportsPage(services)
        self.stack.addWidget(self.history_page)
        self.stack.addWidget(self.reports_page)
        root.addWidget(self.stack, 1)

        self.history_page.experimentRequested.connect(self.experimentRequested)
        self.history_page.reportRequested.connect(self.reportRequested)
        self.reports_page.navigationRequested.connect(self.navigationRequested)
        self.reports_page.signedExperiment.connect(self.signedExperiment)
        self.reports_page.experimentDataRequested.connect(self.experimentDataRequested)
        self.reports_page.backRequested.connect(self._on_back_requested)

        self.retranslate()

    @property
    def active_tab(self) -> str:
        """当前激活的子视图（``history`` 或 ``reports``）。"""
        return "reports" if self.stack.currentIndex() == 1 else "history"

    def _can_view_reports(self) -> bool:
        return self._session is not None and self._session.can(Permission.REPORT_VIEW)

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并刷新列表。"""
        self._session = session
        if not self._can_view_reports() and self.stack.currentIndex() == 1:
            self.stack.setCurrentIndex(0)
        self.history_page.set_session(session)
        self.reports_page.bind_session(session)

    def set_ui_language(self, code: str) -> None:
        """同步实验记录列表页和报告详情页的界面语言。"""
        self.history_page.set_ui_language(code)
        self.reports_page.set_ui_language(code)

    def _on_back_requested(self) -> None:
        if self.isSignalConnected(QMetaMethod.fromSignal(self.backRequested)):
            self.backRequested.emit()
        else:
            self.show_history()

    def show_history(self) -> None:
        """回到统一的实验记录列表页。"""
        if self.stack.currentIndex() != 0:
            self.stack.setCurrentIndex(0)
        self.history_page.refresh()

    def show_reports(self, experiment_id: str | None = None) -> None:
        """打开指定实验的完整报告详情页；未指定实验时停留在实验记录列表。"""
        if not self._can_view_reports() or experiment_id is None:
            self.show_history()
            return
        self.stack.setCurrentIndex(1)
        self.reports_page.open_experiment(experiment_id)

    def refresh(self) -> None:
        """刷新当前可见视图。"""
        if self.stack.currentIndex() == 1 and self._can_view_reports():
            self.reports_page.refresh()
        else:
            self.history_page.refresh()

    def retranslate(self) -> None:
        """按当前语言刷新文字。"""
        self.history_page.retranslate()
        self.reports_page.retranslate()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    def shutdown(self) -> None:
        """释放子页面的后台任务。"""
        self.history_page.shutdown()
