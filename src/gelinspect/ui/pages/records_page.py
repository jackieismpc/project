"""实验记录页面：把“历史记录”与“报告中心”合并为同一页面下的两个标签页。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, Signal
from PySide6.QtWidgets import QStackedWidget, QVBoxLayout, QWidget

from gelinspect.domain.permissions import Permission
from gelinspect.services.app_services import AppServices
from gelinspect.services.auth import Session
from gelinspect.ui.pages.history_page import HistoryPage
from gelinspect.ui.pages.reports_page import ReportsPage
from gelinspect.ui.widgets.label import Label
from gelinspect.ui.widgets.tabs import Tabs


class RecordsPage(QWidget):
    """实验记录页：包含“历史记录”和“报告中心”两个子页面。"""

    experimentRequested = Signal(str)  # noqa: N815
    reportRequested = Signal(str)  # noqa: N815
    navigationRequested = Signal(str)  # noqa: N815
    signedExperiment = Signal(str)  # noqa: N815
    experimentDataRequested = Signal(str)  # noqa: N815

    def __init__(self, services: AppServices, parent: QWidget | None = None) -> None:
        """创建实验记录页。

        Args:
            services: 应用服务集合。
            parent: 父控件。
        """
        super().__init__(parent)
        self._session: Session | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 24)
        root.setSpacing(12)

        self.title = Label("", "h1")
        root.addWidget(self.title)

        self.tabs = Tabs()
        self.tabs.add_tab("")
        self.tabs.add_tab("")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs)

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

        self.retranslate()

    @property
    def active_tab(self) -> str:
        """当前激活的子页面（``history`` 或 ``reports``）。"""
        return "reports" if self.stack.currentIndex() == 1 else "history"

    def _can_view_reports(self) -> bool:
        return self._session is not None and self._session.can(Permission.REPORT_VIEW)

    def _on_tab_changed(self, index: int) -> None:
        if index == 1 and not self._can_view_reports():
            self.tabs.set_current(0)
            self.stack.setCurrentIndex(0)
            return
        self.stack.setCurrentIndex(index)
        if index == 0:
            self.history_page.refresh()
        else:
            self.reports_page.refresh()

    def set_session(self, session: Session | None) -> None:
        """设置当前会话并按权限控制报告中心标签页。"""
        self._session = session
        can_reports = self._can_view_reports()
        self.tabs.set_tab_enabled(1, can_reports)
        if not can_reports and self.tabs.current() == 1:
            self.tabs.set_current(0)
            self.stack.setCurrentIndex(0)
        self.history_page.set_session(session)
        self.reports_page.bind_session(session)

    def set_ui_language(self, code: str) -> None:
        """同步报告中心预览区的界面语言。"""
        self.reports_page.set_ui_language(code)

    def show_history(self) -> None:
        """切换到历史记录标签页；若从报告页切回则刷新，保留原历史列表选择上下文。"""
        if self.stack.currentIndex() != 0 or self.tabs.current() != 0:
            self.tabs.set_current(0)
            self.stack.setCurrentIndex(0)
            self.history_page.refresh()

    def show_reports(self, experiment_id: str | None = None) -> None:
        """切换到报告中心标签页，必要时打开指定试验的报告。"""
        if not self._can_view_reports():
            self.show_history()
            return
        self.tabs.set_current(1)
        self.stack.setCurrentIndex(1)
        if experiment_id is not None:
            self.reports_page.open_experiment(experiment_id)
        else:
            self.reports_page.show_report_list()

    def refresh(self) -> None:
        """刷新当前可见标签页。"""
        if self.stack.currentIndex() == 1 and self._can_view_reports():
            self.reports_page.refresh()
        else:
            self.history_page.refresh()

    def retranslate(self) -> None:
        """按当前语言刷新标题和标签页文字。"""
        self.title.setText(self.tr("实验记录"))
        self.tabs.set_tab_text(0, self.tr("历史记录"))
        self.tabs.set_tab_text(1, self.tr("报告中心"))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新文字。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
