"""主窗口：登录、锁屏、创建管理员和外壳（快捷栏、侧栏、页面栈）。

窗口自己不碰数据库和引擎线程：登录、权限和读数据走 ``AppServices``，
引擎事件通过 :class:`~gelinspect.ui.bridge.EngineBridge` 转到主线程。

状态：

* ``setup``：系统里没有账号（真实配置首次启动），显示“创建管理员”。
* ``login``：未登录。
* ``shell``：已登录，显示外壳。
* ``lock``：空闲或手动锁屏，试验在后台继续，输入密码解锁。
"""

from __future__ import annotations

import logging
from enum import StrEnum

from PySide6.QtCore import QEvent, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow, QStackedWidget, QWidget

from gelinspect.domain.state_machine import ExperimentState
from gelinspect.domain.templates import ExperimentTemplate
from gelinspect.services.app_services import AppServices
from gelinspect.services.appearance_service import AppearancePreferences
from gelinspect.services.auth import AccountLockedError, AuthError, Session
from gelinspect.services.engine_types import (
    AlertCode,
    AlertLevel,
    EngineAlert,
    StateChanged,
    TemperatureChanged,
)
from gelinspect.services.instrument_monitor import InstrumentStatus
from gelinspect.ui.bridge import EngineBridge
from gelinspect.ui.i18n import LanguageManager
from gelinspect.ui.idle import IdleWatcher
from gelinspect.ui.labels import describe_alert, role_label
from gelinspect.ui.pages.about import AboutPage
from gelinspect.ui.pages.audit_page import AuditPage
from gelinspect.ui.pages.auth_pages import (
    ChangePasswordDialog,
    LoginMode,
    LoginPage,
    SetupPage,
    SwitchUserDialog,
)
from gelinspect.ui.pages.dashboard import DashboardPage
from gelinspect.ui.pages.monitor_page import MonitorPage
from gelinspect.ui.pages.new_experiment import NewExperimentPage
from gelinspect.ui.pages.reagents_page import ReagentsPage
from gelinspect.ui.pages.records_page import RecordsPage
from gelinspect.ui.pages.replay_dialog import ReplayDialog
from gelinspect.ui.pages.settings_page import SettingsPage
from gelinspect.ui.pages.templates_page import TemplatesPage
from gelinspect.ui.pages.tube_detail_page import TubeDetailPage
from gelinspect.ui.pages.users_page import UsersPage
from gelinspect.ui.routes import (
    PAGE_ROUTES,
    QUICK_ACTION_ROUTES,
    Route,
    can_enter,
    denied_nav_keys,
    route_for,
    route_title,
)
from gelinspect.ui.theme.appearance import apply_appearance
from gelinspect.ui.widgets.app_shell import AppShell, ShellSettings
from gelinspect.ui.widgets.dialog import ConfirmDialog
from gelinspect.ui.widgets.toast import Toast, ToastKind

_log = logging.getLogger(__name__)

MIN_WINDOW_SIZE = (1024, 700)
"""窗口最小尺寸；设计目标最低分辨率为 1280×800。"""


class Screen(StrEnum):
    """主窗口当前显示的界面。"""

    SETUP = "setup"
    LOGIN = "login"
    SHELL = "shell"
    LOCK = "lock"


_RUNNING_BLOCKED_ROUTES = frozenset({"settings", "users", "new"})
"""实验运行期间禁止进入的页面（设置、用户管理、新建实验）。"""

_SILENT_TOAST_ALERTS = frozenset(
    {
        AlertCode.ANALYSIS_TIMEOUT,
        AlertCode.VIDEO_QUALITY,
        AlertCode.SEGMENT_INTERRUPTED,
        AlertCode.STORAGE_BUSY,
        AlertCode.WORKER_STUCK,
        AlertCode.STOP_IGNORED,
        AlertCode.VIDEO_RECONNECTED,
        AlertCode.TEMPERATURE_RECOVERED,
    }
)
"""实验过程中仅记录后台日志、不弹全局 Toast 打扰用户的告警码。"""


class MainWindow(QMainWindow):
    """应用主窗口。"""

    def __init__(
        self,
        services: AppServices,
        language: LanguageManager,
        *,
        shell_settings: ShellSettings | None = None,
        animations_enabled: bool = True,
        idle_timeout_s: float | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """创建主窗口，显示登录页（或创建管理员页）。

        Args:
            services: 界面服务。
            language: 语言管理器。
            shell_settings: 侧栏模式的持久化接口，默认 ``QSettings``。
            animations_enabled: 是否启用侧栏动画；测试和截图关闭。
            idle_timeout_s: 空闲锁屏秒数，默认取配置（分钟）；0 表示不自动锁屏。
            parent: 父控件。
        """
        super().__init__(parent)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            from gelinspect.ui.widgets.util import install_wheel_guard

            install_wheel_guard(app)
        self._services = services
        self._language = language
        self._session: Session | None = None
        self._screen = Screen.LOGIN
        self._pages: dict[str, QWidget] = {}
        self._current_route = "dashboard"
        self._closing = False
        self._pending_report_experiment: str | None = None
        self._tube_return_context: tuple[str, int] | None = None
        self.resize(1280, 800)
        self.setMinimumSize(*MIN_WINDOW_SIZE)

        self.bridge = EngineBridge(
            services.engine, services.instrument, self, video=services.monitor
        )
        self._idle_timeout_override = idle_timeout_s
        timeout = idle_timeout_s if idle_timeout_s is not None else services.idle_lock_minutes * 60
        self.idle = IdleWatcher(timeout, parent=self)
        self.idle.idle.connect(self.lock_screen)
        self._permission_snapshot: object = None
        self._permission_timer = QTimer(self)
        self._permission_timer.setInterval(5000)
        self._permission_timer.timeout.connect(self._sync_permissions)

        self._stack = QStackedWidget()
        self.setCentralWidget(self._stack)
        self.setup_page = SetupPage()
        self.login_page = LoginPage()
        self.lock_page = LoginPage()
        self.page_stack = QStackedWidget()
        self.page_stack.setProperty("role", "root")
        self.shell = AppShell(
            self.page_stack, settings=shell_settings, animations_enabled=animations_enabled
        )
        for widget in (self.setup_page, self.login_page, self.shell, self.lock_page):
            self._stack.addWidget(widget)

        self.setup_page.submitted.connect(self._on_setup_submitted)
        self.login_page.submitted.connect(self._on_login_submitted)
        self.lock_page.submitted.connect(self._on_unlock_submitted)
        self.lock_page.logoutRequested.connect(lambda: self.logout(confirm=False, force=False))
        for page in (self.setup_page, self.login_page, self.lock_page):
            page.languageRequested.connect(self._on_language_selected)
        toolbar = self.shell.toolbar
        toolbar.actionTriggered.connect(self._on_quick_action)
        toolbar.languageSelected.connect(self._on_language_selected)
        toolbar.userActionRequested.connect(self._on_user_action)
        self.shell.navigationRequested.connect(self.navigate)
        self.bridge.instrumentChanged.connect(self._on_instrument)
        self.bridge.temperatureChanged.connect(self._on_temperature)
        self.bridge.stateChanged.connect(self._on_state_changed)
        self.bridge.alertRaised.connect(self._on_alert)
        language.languageChanged.connect(self._on_language_changed)

        self._apply_language_widgets()
        toolbar.set_user("", "")
        toolbar.set_user_permissions(())
        self.shell.nav.set_denied([r.key for r in PAGE_ROUTES if r.in_nav])
        self.retranslate()
        self.show_start_screen()

    # ------------------------------------------------------------------ 属性

    @property
    def services(self) -> AppServices:
        """界面服务。"""
        return self._services

    @property
    def session(self) -> Session | None:
        """当前会话，未登录时为 None。"""
        return self._session

    @property
    def current_screen(self) -> Screen:
        """当前显示的界面。"""
        return self._screen

    @property
    def current_route(self) -> str:
        """当前页面的路由标识。"""
        return self._current_route

    def page(self, key: str) -> QWidget | None:
        """已创建的页面（页面按需创建）。

        Args:
            key: 路由标识。

        Returns:
            页面，尚未创建时为 None。
        """
        if key == "reports":
            records = self._pages.get("history")
            if isinstance(records, RecordsPage):
                return records.reports_page
        return self._pages.get(key)

    # ------------------------------------------------------------------ 界面切换

    def _show(self, screen: Screen) -> None:
        self._screen = screen
        widget = {
            Screen.SETUP: self.setup_page,
            Screen.LOGIN: self.login_page,
            Screen.SHELL: self.shell,
            Screen.LOCK: self.lock_page,
        }[screen]
        self._stack.setCurrentWidget(widget)
        if isinstance(widget, LoginPage):
            widget.focus_input()

    def show_start_screen(self) -> None:
        """显示登录页；系统里还没有账号时显示创建管理员页。"""
        self.login_page.reset()
        if self._services.auth.needs_first_admin():
            self._show(Screen.SETUP)
        else:
            self._show(Screen.LOGIN)

    # ------------------------------------------------------------------ 登录

    def _on_setup_submitted(self, username: str, display_name: str, password: str) -> None:
        try:
            self._services.auth.create_first_admin(
                username=username, display_name=display_name, password=password
            )
        except AuthError as error:
            self.setup_page.show_auth_error(error)
            return
        self.show_start_screen()
        self.login_page.username.setText(username)
        self.login_page.password.setFocus()

    def _on_login_submitted(self, username: str, password: str) -> None:
        try:
            session = self._services.auth.login(username, password)
        except AuthError as error:
            self.login_page.password.clear()
            self.login_page.show_auth_error(error)
            return
        self.login_page.reset()
        self._enter_session(session)

    def _enter_session(self, session: Session) -> None:
        self._session = session
        user = session.user
        app = QApplication.instance()
        if isinstance(app, QApplication):
            try:
                preferences = self._services.appearance.get(user.username)
            except Exception:
                _log.exception("APPEARANCE_LOAD_FAILED")
                preferences = AppearancePreferences()
            apply_appearance(app, preferences)
        toolbar = self.shell.toolbar
        toolbar.set_user(user.display_name, role_label(user.role))
        self._apply_permissions()
        self._show(Screen.SHELL)
        self.navigate("dashboard")
        if session.must_change_password and not self._force_password_change(session):
            return
        self.idle.start()
        self._permission_timer.start()
        self._services.instrument.start()

    def _force_password_change(self, session: Session) -> bool:
        """首次登录强制改密；取消则退出登录。

        Returns:
            改密成功时为 True。
        """
        dialog = ChangePasswordDialog(
            lambda old, new: self._services.auth.change_password(session, old, new),
            forced=True,
            parent=self,
        )
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()
        if not accepted:
            self.logout(confirm=False, force=True)
            return False
        self._apply_permissions()
        self.navigate(self._current_route)
        return True

    def _close_open_dialogs(self) -> None:
        """关闭当前打开的所有模态对话框及非模态回放对话框。"""
        prev: QWidget | None = None
        for _ in range(16):
            modal = QApplication.activeModalWidget()
            if modal is None or modal is prev:
                break
            prev = modal
            modal.reject() if isinstance(modal, QDialog) else modal.close()
        monitor = self._pages.get("monitor")
        if isinstance(monitor, MonitorPage):
            monitor.close_replay_dialog()
        for dialog in self.findChildren(ReplayDialog):
            dialog.close()

    def _sync_permissions(self) -> None:
        """同步后台授权变化，关闭旧对话框及旧页面，保留后台实验运行。"""
        session = self._session
        if session is None or self._closing:
            return
        try:
            valid = self._services.auth.sync_session(session)
        except Exception:
            _log.exception("SESSION_REFRESH_FAILED")
            return
        if not valid:
            self._close_open_dialogs()
            settings_page = self._pages.get("settings")
            if isinstance(settings_page, SettingsPage):
                settings_page.stop_live_preview()
            self.logout(confirm=False, force=True)
            return
        signature = (session.user.role, session.permissions())
        if self._permission_snapshot is None:
            self._permission_snapshot = signature
            return
        if signature == self._permission_snapshot or session.locked or session.must_change_password:
            return
        self._permission_snapshot = signature
        self._close_open_dialogs()
        settings_page = self._pages.get("settings")
        if isinstance(settings_page, SettingsPage):
            settings_page.stop_live_preview()
        self._drop_pages()
        self._pending_report_experiment = None
        self._apply_permissions()
        self.navigate("dashboard")

    def is_experiment_running(self) -> bool:
        """当前是否有实验正在运行。"""
        return self.active_experiment_id() is not None

    def _sync_running_guards(self, running: bool | None = None) -> None:
        """按运行状态同步工具栏、侧栏和锁屏页的禁用保护。"""
        active = self.is_experiment_running() if running is None else running
        has_session = self._session is not None
        toolbar = self.shell.toolbar
        toolbar.set_experiment_active(has_session and active)
        toolbar.set_running_lock(has_session and active)
        self.shell.nav.set_running_locked(
            _RUNNING_BLOCKED_ROUTES if (has_session and active) else ()
        )
        self.lock_page.set_logout_allowed(not active)
        templates = self._pages.get("templates")
        if isinstance(templates, TemplatesPage):
            templates.set_running_locked(has_session and active)
        audit = self._pages.get("audit")
        if isinstance(audit, AuditPage):
            audit.set_running_locked(has_session and active)

    def _apply_permissions(self) -> None:
        session = self._session
        self._permission_snapshot = (
            None if session is None else (session.role, session.permissions())
        )
        toolbar = self.shell.toolbar
        toolbar.set_user_permissions(session.permissions() if session is not None else ())
        self.shell.nav.set_denied(denied_nav_keys(session))
        self._sync_running_guards()

    def logout(self, *, confirm: bool = True, force: bool = False) -> bool:
        """退出登录，回到登录页。

        实验运行期间禁止主动退出登录或切换账号；向导/设置里有未完成内容时先确认。

        Args:
            confirm: 为 False 时不弹离开确认。
            force: 为 True 时绕过运行中检查（仅用于会话失效或关闭窗口）。

        Returns:
            已退出时为 True；被拒绝或用户取消时为 False。
        """
        if not force and self.is_experiment_running():
            Toast.show_message(
                self,
                self.tr("实验运行中，不可退出登录或切换用户"),
                ToastKind.WARNING,
            )
            return False
        if confirm and not self._confirm_leave_current():
            return False
        session = self._session
        if session is not None:
            try:
                self._services.auth.logout(session)
            except Exception:
                _log.exception("退出登录写库失败，继续清理本地会话")
        self._close_open_dialogs()
        settings_page = self._pages.get("settings")
        if isinstance(settings_page, SettingsPage):
            settings_page.stop_live_preview()
        self._session = None
        self._permission_timer.stop()
        self.idle.stop()
        self._drop_pages()
        self.lock_page.reset()
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_appearance(app, AppearancePreferences())
        self.shell.toolbar.set_user("", "")
        self._apply_permissions()
        self.show_start_screen()
        return True

    def apply_idle_lock_minutes(self, minutes: float) -> None:
        """按设置更新自动锁屏超时（测试显式注入 ``idle_timeout_s`` 时不覆盖）。"""
        if self._idle_timeout_override is not None:
            return
        self.idle.set_timeout(minutes * 60.0)

    def lock_screen(self) -> None:
        """锁屏：试验继续运行，输入密码解锁。没有登录时无操作。"""
        session = self._session
        if session is None or self._screen is not Screen.SHELL:
            return
        self._close_open_dialogs()
        settings_page = self._pages.get("settings")
        if isinstance(settings_page, SettingsPage):
            settings_page.stop_live_preview()
        try:
            self._services.auth.lock(session)
        except Exception:
            _log.exception("锁屏写库失败，继续锁定界面")
        self.idle.stop()
        user = session.user
        self.lock_page.reset()
        self.lock_page.set_mode(
            LoginMode.LOCKED,
            username=user.username,
            user_label=f"{user.display_name} · {role_label(user.role)}",
        )
        self._apply_permissions()
        self._show(Screen.LOCK)
        self._sync_running_guards()

    def _on_unlock_submitted(self, _username: str, password: str) -> None:
        session = self._session
        if session is None:
            self.show_start_screen()
            return
        try:
            self._services.auth.unlock(session, password)
        except AccountLockedError as error:
            self.lock_page.password.clear()
            self.lock_page.show_auth_error(error)
            return
        except AuthError as error:
            self.lock_page.password.clear()
            self.lock_page.show_auth_error(error)
            if error.code.value == "permanently_locked":
                self.lock_page.set_logout_allowed(True)
            elif error.code.value == "session_invalid":
                self.logout(confirm=False, force=True)
            return
        self.lock_page.reset()
        self._apply_permissions()
        self._show(Screen.SHELL)
        self.idle.start()
        self.navigate(self._current_route)

    # ------------------------------------------------------------------ 导航

    def navigate(self, key: str) -> bool:
        """切换到某页面。没有权限时提示并留在原页面。

        Args:
            key: 路由标识。

        Returns:
            成功切换时为 True。
        """
        route = route_for(key)
        session = self._session
        if session is None:
            return False
        if not self._services.auth.sync_session(session):
            self.logout(confirm=False, force=True)
            return False
        if self.is_experiment_running() and key in _RUNNING_BLOCKED_ROUTES:
            Toast.show_message(
                self,
                self.tr("实验运行中，禁止进入{page}").format(page=route_title(route)),
                ToastKind.WARNING,
            )
            return False
        if not can_enter(route, session):
            Toast.show_message(
                self,
                self.tr("当前角色无此权限：{page}").format(page=route_title(route)),
                ToastKind.WARNING,
            )
            return False
        if key != self._current_route and not self._confirm_leave_current():
            return False
        if self._current_route == "settings" and key != "settings":
            settings_page = self._pages.get("settings")
            if isinstance(settings_page, SettingsPage):
                settings_page.stop_live_preview()
        if key == "reports":
            records = self._pages.get("history")
            if not isinstance(records, RecordsPage):
                records = self._create_page(route_for("history"))
                self._pages["history"] = records
                self.page_stack.addWidget(records)
            self.page_stack.setCurrentWidget(records)
            self._current_route = "reports"
            self.shell.nav.set_current("history")
            if isinstance(records, RecordsPage):
                if self._pending_report_experiment is not None:
                    records.show_reports(self._pending_report_experiment)
                    self._pending_report_experiment = None
                else:
                    records.show_reports()
            self.setWindowTitle(self._window_title())
            _log.info("打开页面 route=%s", key)
            return True
        page = self._pages.get(key)
        created = page is None
        if page is None:
            page = self._create_page(route)
            self._pages[key] = page
            self.page_stack.addWidget(page)
        self.page_stack.setCurrentWidget(page)
        self._current_route = key
        nav_key = (
            "templates"
            if key == "new"
            else (key if key in {r.key for r in PAGE_ROUTES if r.in_nav} else "history")
        )
        self.shell.nav.set_current(nav_key)
        refreshable = (
            DashboardPage
            | TemplatesPage
            | ReagentsPage
            | NewExperimentPage
            | AuditPage
            | UsersPage
            | SettingsPage
        )
        if isinstance(page, RecordsPage) and not created:
            page.show_history()
        if isinstance(page, SettingsPage) and key == self._current_route and page.is_dirty():
            pass
        elif isinstance(page, refreshable) and not created:
            page.refresh()
        elif isinstance(page, MonitorPage):
            if page.experiment_id is None:
                page.open_experiment(None)
            elif not created:
                page.reload()
        self.setWindowTitle(self._window_title())
        _log.info("打开页面 route=%s", key)
        return True

    def open_reagent_batch(self, kind: str, batch_no: str) -> None:
        """打开试剂记录并定位工作台提醒对应的批次。"""
        if self.navigate("reagents"):
            page = self._pages.get("reagents")
            if isinstance(page, ReagentsPage):
                page.focus_batch(kind, batch_no)

    def _confirm_leave_current(self) -> bool:
        """离开当前页面前的确认：向导、详情、监控或设置页有未保存改动时先确认。"""
        page = self._pages.get(self._current_route)
        if isinstance(page, MonitorPage | NewExperimentPage | TubeDetailPage | SettingsPage):
            return page.confirm_leave()
        return True

    def _create_page(self, route: Route) -> QWidget:
        if route.key == "dashboard":
            dashboard = DashboardPage(self._services)
            dashboard.set_session(self._session)
            dashboard.navigationRequested.connect(self.navigate)
            dashboard.experimentRequested.connect(self.open_experiment)
            dashboard.reagentRequested.connect(self.open_reagent_batch)
            # 用页面的槽而不是 lambda：退出登录销毁页面时 Qt 会自动断开，旧页面不会再被调用
            self.bridge.wellUpdated.connect(dashboard.on_engine_activity)
            self.bridge.rowCountdown.connect(dashboard.on_engine_activity)
            self.bridge.instrumentChanged.connect(dashboard.on_instrument)
            self.bridge.temperatureChanged.connect(dashboard.on_temperature)
            self.bridge.stateChanged.connect(dashboard.on_state_changed)
            last = self._services.instrument.last
            if last is not None:
                dashboard.on_instrument(last)
            return dashboard
        if route.key == "about":
            return AboutPage(self._services)
        if route.key == "new":
            wizard = NewExperimentPage(self._services, self.bridge)
            wizard.set_session(self._session)
            wizard.started.connect(self._on_experiment_started)
            wizard.backToTemplatesRequested.connect(lambda: self.navigate("templates"))
            return wizard
        if route.key == "templates":
            templates = TemplatesPage(self._services)
            templates.set_running_locked(self._session is not None and self.is_experiment_running())
            templates.set_session(self._session)
            templates.use_template_requested.connect(self._use_template_in_experiment)
            return templates
        if route.key == "reagents":
            reagents = ReagentsPage(self._services)
            reagents.set_session(self._session)
            return reagents
        if route.key == "monitor":
            monitor = MonitorPage(self._services, self.bridge)
            monitor.report_preview.set_ui_language(self._language.current.value)
            monitor.set_session(self._session)
            monitor.tubeRequested.connect(self.open_tube)
            monitor.navigationRequested.connect(self.navigate)
            monitor.reportRequested.connect(self.open_report)
            return monitor
        if route.key == "tube":
            tube = TubeDetailPage(self._services)
            tube.set_session(self._session)
            tube.backRequested.connect(self._back_to_monitor)
            tube.reviewed.connect(self._on_reviewed)
            return tube
        if route.key == "history":
            records = RecordsPage(self._services)
            records.set_ui_language(self._language.current.value)
            records.set_session(self._session)
            records.experimentRequested.connect(self.open_experiment)
            records.reportRequested.connect(self.open_report)
            records.navigationRequested.connect(self.navigate)
            records.signedExperiment.connect(self._on_reviewed)
            records.experimentDataRequested.connect(self.open_experiment)
            records.backRequested.connect(lambda: self.navigate("history"))
            return records
        if route.key == "audit":
            audit = AuditPage(self._services)
            audit.set_running_locked(self._session is not None and self.is_experiment_running())
            audit.set_session(self._session)
            return audit
        if route.key == "users":
            users = UsersPage(self._services)
            users.set_session(self._session)
            users.sessionChanged.connect(self._on_own_role_changed)
            return users
        if route.key == "settings":
            settings = SettingsPage(self._services)
            settings.set_session(self._session)
            settings.idleLockChanged.connect(self.apply_idle_lock_minutes)
            return settings
        raise KeyError(f"没有页面：{route.key}")

    def _use_template_in_experiment(self, template: ExperimentTemplate) -> None:
        """从模板管理带配置跳转到新建实验向导。"""
        if not self.navigate("new"):
            return
        page = self._pages.get("new")
        if isinstance(page, NewExperimentPage):
            page.use_template(template)

    def _start_blank_experiment(self) -> None:
        """从模板管理以空白配置进入新建实验向导。"""
        if not self.navigate("new"):
            return
        page = self._pages.get("new")
        if isinstance(page, NewExperimentPage) and not page.start_blank():
            self.navigate("templates")

    def _on_own_role_changed(self) -> None:
        """管理员改了自己的角色：会话已经换成新角色，立即刷新入口，当前页没有权限就回工作台。"""
        session = self._session
        if session is None:
            return
        self.shell.toolbar.set_user(session.user.display_name, role_label(session.user.role))
        self._apply_permissions()
        if not can_enter(route_for(self._current_route), session):
            self.navigate("dashboard")

    def open_experiment(self, experiment_id: str) -> bool:
        """打开试验监控页显示某个试验（运行中的实时显示，其余只读回看）。

        Args:
            experiment_id: 试验标识。

        Returns:
            成功显示时为 True。
        """
        if not self.navigate("monitor"):
            return False
        page = self._pages.get("monitor")
        return isinstance(page, MonitorPage) and page.open_experiment(experiment_id)

    def open_report(self, experiment_id: str) -> bool:
        """打开报告中心显示某个试验的报告。

        Args:
            experiment_id: 试验标识。

        Returns:
            成功显示时为 True。
        """
        self._pending_report_experiment = experiment_id
        if not self.navigate("reports"):
            self._pending_report_experiment = None
            return False
        return True

    def open_tube(self, experiment_id: str, tube_no: int) -> bool:
        """打开单管详情页。

        Args:
            experiment_id: 试验标识。
            tube_no: 管号。

        Returns:
            成功显示时为 True。
        """
        self._tube_return_context = (experiment_id, tube_no)
        if not self.navigate("tube"):
            return False
        page = self._pages.get("tube")
        return isinstance(page, TubeDetailPage) and page.open_tube(experiment_id, tube_no)

    def _back_to_monitor(self) -> None:
        if not self.navigate("monitor"):
            return
        context, self._tube_return_context = self._tube_return_context, None
        monitor = self._pages.get("monitor")
        if context is not None and isinstance(monitor, MonitorPage):
            if monitor.experiment_id != context[0] and not monitor.open_experiment(context[0]):
                return
            monitor.focus_tube(context[1])

    def _on_reviewed(self, experiment_id: str) -> None:
        monitor = self._pages.get("monitor")
        if isinstance(monitor, MonitorPage) and monitor.experiment_id == experiment_id:
            monitor.reload()
        dashboard = self._pages.get("dashboard")
        if isinstance(dashboard, DashboardPage):
            dashboard.refresh()
        records = self._pages.get("history")
        if isinstance(records, RecordsPage):
            records.refresh()
        tube = self._pages.get("tube")
        if isinstance(tube, TubeDetailPage) and tube.experiment_id == experiment_id:
            tube.reload()

    def _on_experiment_started(self, experiment_id: str) -> None:
        """向导启动了试验：留在向导页的用户跳到试验监控页。"""
        _log.info("试验 %s 已启动", experiment_id)
        self._sync_running_guards(True)
        if self._current_route == "new":
            self.open_experiment(experiment_id)

    def _drop_pages(self) -> None:
        for page in self._pages.values():
            shutdown_fn = getattr(page, "shutdown", None)
            if callable(shutdown_fn):
                shutdown_fn()
            self.page_stack.removeWidget(page)
            page.deleteLater()
        self._pages.clear()
        self._tube_return_context = None

    def _on_quick_action(self, action_id: str) -> None:
        if action_id == "current_experiment":
            active = self._services.monitor.active_experiment_id()
            if active is not None:
                self.open_experiment(active)
            return
        key = QUICK_ACTION_ROUTES.get(action_id)
        if key is not None:
            self.navigate(key)

    def _on_user_action(self, action: str) -> None:
        if action == "logout":
            self.logout()
        elif action == "switch_user":
            self.switch_user()
        elif action == "lock":
            self.lock_screen()
        elif action == "change_password":
            self.change_password()
        elif action == "my_signature":
            self.manage_signature()

    def switch_user(self) -> bool:
        """弹出切换用户对话框，验证成功后快速切换登录，失败或取消保留当前用户。"""
        session = self._session
        if session is None:
            return False
        if self.is_experiment_running():
            Toast.show_message(
                self,
                self.tr("实验运行中，不可退出登录或切换用户"),
                ToastKind.WARNING,
            )
            return False
        if not self._confirm_leave_current():
            return False
        dialog = SwitchUserDialog(
            self._services.auth.login,
            current_user=session.user.display_name,
            parent=self,
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.new_session is None:
                return False
            new_session = dialog.new_session
        finally:
            dialog.deleteLater()
        try:
            self._services.auth.logout(session)
        except Exception:
            _log.exception("切换用户时注销旧会话失败，继续切换到新会话")
        self._close_open_dialogs()
        settings_page = self._pages.get("settings")
        if isinstance(settings_page, SettingsPage):
            settings_page.stop_live_preview()
        self._permission_timer.stop()
        self.idle.stop()
        self._drop_pages()
        self.lock_page.reset()
        self._pending_report_experiment = None
        self._enter_session(new_session)
        return True

    def manage_signature(self) -> None:
        """打开当前登录用户本人的电子签名管理弹窗。"""
        session = self._session
        if session is None:
            return
        from gelinspect.ui.pages.signature_dialog import SignatureDialog

        dialog = SignatureDialog(self._services, session, parent=self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted or dialog.changed:
                Toast.show_message(self, self.tr("电子签名已更新"), ToastKind.SUCCESS)
                settings = self._pages.get("settings")
                if isinstance(settings, SettingsPage):
                    settings.refresh()
                users = self._pages.get("users")
                if isinstance(users, UsersPage):
                    users.refresh()
                records = self._pages.get("history")
                if isinstance(records, RecordsPage):
                    records.refresh()
        finally:
            dialog.deleteLater()

    def change_password(self) -> None:
        """打开修改密码对话框。"""
        session = self._session
        if session is None:
            return
        dialog = ChangePasswordDialog(
            lambda old, new: self._services.auth.change_password(session, old, new),
            parent=self,
        )
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                Toast.show_message(self, self.tr("密码已修改"), ToastKind.SUCCESS)
        finally:
            dialog.deleteLater()

    # ------------------------------------------------------------------ 事件

    def _on_instrument(self, status: InstrumentStatus) -> None:
        self.shell.toolbar.set_instrument_status(status.connected)

    def _on_temperature(self, event: TemperatureChanged) -> None:
        self.shell.toolbar.set_instrument_status(event.celsius is not None)

    def _on_state_changed(self, event: StateChanged) -> None:
        _log.info(
            "试验 %s：%s → %s", event.experiment_id, event.previous.value, event.current.value
        )
        if event.current in {
            ExperimentState.INCUBATING,
            ExperimentState.READING,
            ExperimentState.ANALYZING,
        }:
            running_now = True
        elif event.current is ExperimentState.FAULTED:
            running_now = self._services.monitor.active_experiment_id() is not None
            QTimer.singleShot(0, self, self._sync_running_guards)
        else:
            running_now = False
        self._sync_running_guards(running_now)
        if self._screen is not Screen.SHELL:
            return
        if event.current is ExperimentState.PENDING_REVIEW:
            monitor = self._pages.get("monitor")
            pending = 0
            if isinstance(monitor, MonitorPage) and monitor.experiment_id == event.experiment_id:
                monitor.reload()
                view = monitor.view_model
                pending = 0 if view is None else len(view.pending_review)
            text = self.tr("实验 {id} 检测完成，{count} 管待复核。")
            Toast.show_message(
                self,
                text.format(id=event.experiment_id, count=pending or self.tr("若干")),
                ToastKind.WARNING,
                6000,
            )
        elif event.current is ExperimentState.COMPLETED:
            Toast.show_message(
                self,
                self.tr("实验 {id} 已完成，可查看报告。").format(id=event.experiment_id),
                ToastKind.SUCCESS,
                6000,
            )

    def _on_alert(self, alert: EngineAlert) -> None:
        if self._screen is not Screen.SHELL:
            return
        if alert.code in _SILENT_TOAST_ALERTS:
            _log.warning(
                "静默记录全局告警 exp=%s code=%s row=%s msg=%s",
                alert.experiment_id,
                alert.code.value,
                alert.row_index,
                alert.message,
            )
            return
        # 当前页面已经有内联横幅展示该告警时，不再重复弹出全局 Toast。
        current_page = self._pages.get(self._current_route)
        if (
            self._current_route == "new"
            and isinstance(current_page, NewExperimentPage)
            and (
                alert.code in (AlertCode.START_FAILED, AlertCode.START_CANCELLED)
                or (
                    alert.level is AlertLevel.ERROR
                    and current_page._created_id == alert.experiment_id
                )
            )
        ):
            return
        if (
            self._current_route == "monitor"
            and isinstance(current_page, MonitorPage)
            and current_page.experiment_id == alert.experiment_id
        ):
            return
        kind = {
            "info": ToastKind.INFO,
            "warning": ToastKind.WARNING,
            "error": ToastKind.DANGER,
        }[alert.level.value]
        text = describe_alert(
            alert.code,
            alert.message,
            alert.row_index,
            closed=alert.level is AlertLevel.INFO,
            reason=alert.reason,
        )
        Toast.show_message(self, text, kind, 6000)

    def active_experiment_id(self) -> str | None:
        """正在运行的试验。

        Returns:
            试验标识，没有时为 None。
        """
        return self._services.engine.active_experiment_id

    # ------------------------------------------------------------------ 语言

    def _apply_language_widgets(self) -> None:
        options = self._language.options()
        current = self._language.current.value
        self.shell.toolbar.set_language_options(options, current)
        for page in (self.setup_page, self.login_page, self.lock_page):
            page.set_language_options(options, current)

    def _on_language_selected(self, code: str) -> None:
        self._language.set_language(code)

    def _on_language_changed(self, code: str) -> None:
        self._apply_language_widgets()
        records = self._pages.get("history")
        if isinstance(records, RecordsPage):
            records.set_ui_language(code)
        monitor = self._pages.get("monitor")
        if isinstance(monitor, MonitorPage):
            monitor.report_preview.set_ui_language(code)
        session = self._session
        if session is not None:
            user = session.user
            self.shell.toolbar.set_user(user.display_name, role_label(user.role))
            if self._screen is Screen.LOCK:
                self.lock_page.set_locked_user_label(
                    f"{user.display_name} · {role_label(user.role)}"
                )
        self.retranslate()

    def retranslate(self) -> None:
        """刷新窗口标题；各页面和组件自己响应 ``LanguageChange``。"""
        self.setWindowTitle(self._window_title())

    def _window_title(self) -> str:
        base = self.tr("凝胶智检系统 GelInspect")
        if self._session is None:
            return base
        return f"{route_title(route_for(self._current_route))} - {base}"

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """语言切换时刷新窗口标题。

        Args:
            event: 事件。
        """
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()

    # ------------------------------------------------------------------ 退出

    def confirm_close(self) -> bool:
        """退出前的确认：有试验在进行时要用户确认；锁屏时必须先解锁。

        Returns:
            可以退出时为 True。
        """
        running = self.active_experiment_id()
        if running is None:
            return True
        if self._screen is Screen.LOCK:
            Toast.show_message(self, self.tr("有实验正在进行，请先解锁再退出"), ToastKind.WARNING)
            return False
        return ConfirmDialog.ask(
            self,
            self.tr("退出并中断实验？"),
            self.tr(
                "实验 {id} 仍在进行。退出会中断它并标记为异常，设备状态需要人工检查，"
                "未读数的排会错过读数时间。确定要退出吗？"
            ).format(id=running),
            confirm_text=self.tr("中断并退出"),
            cancel_text=self.tr("继续实验"),
            danger=True,
        )

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """关窗：必要时确认，然后停止监视、断开桥并退出登录。

        引擎、视频管线和数据库由应用启动代码在事件循环结束后有序关闭。

        Args:
            event: 关闭事件。
        """
        if not self._closing and not self.confirm_close():
            event.ignore()
            return
        self._closing = True
        self._permission_timer.stop()
        self.idle.stop()
        self.bridge.close()
        self._drop_pages()
        session = self._session
        if session is not None:
            try:
                self._services.auth.logout(session)
            except Exception:
                _log.exception("退出时写审计失败")
            self._session = None
        event.accept()


__all__ = ["MainWindow", "Screen"]
