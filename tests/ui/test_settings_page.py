"""仪器设置页：只读与可编辑、非法值提示、保存与持久化、试验进行中的限制、视频输入和预览。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QApplication, QFileDialog, QSizePolicy

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import AuditAction
from gelinspect.infrastructure.video.image_io import write_image
from gelinspect.interfaces.storage import AuditQuery, PageRequest
from gelinspect.services.auth import PermissionDeniedError
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.experiment_engine import ExperimentEngine
from gelinspect.services.user_settings import settings_file
from gelinspect.ui.i18n import Language, LanguageManager
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.settings_page import SettingsPage
from tests.ui.conftest import settle, sign_in, wait_for


def open_settings(app: QApplication, window: MainWindow, who: str = "admin") -> SettingsPage:
    sign_in(app, window, who)
    assert window.navigate("settings")
    page = window.page("settings")
    assert isinstance(page, SettingsPage)
    assert wait_for(app, lambda: not page.previewing)
    return page


def set_text(page: SettingsPage, name: str, text: str) -> None:
    page.fields[name].edit.setText(text)


def finish_field(page: SettingsPage, name: str) -> None:
    page.fields[name].edit.editingFinished.emit()


def make_images(folder: Path, count: int = 3) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        image = np.full((360, 640, 3), 90 + i * 20, np.uint8)
        write_image(folder / f"f{i}.png", image)
    return folder


def test_shows_every_setting_with_the_effective_values(
    qapp: QApplication, window: MainWindow
) -> None:
    page = open_settings(qapp, window)
    assert page.editable and not page.locked
    assert not hasattr(page, "hint")
    text = {name: field.edit.text() for name, field in page.fields.items()}
    assert text["instrument_no"] == "GI-001"
    assert "incubation_minutes" not in text and "temperature_target_c" not in text
    assert "temperature_tolerance_c" not in text and "temperature_hold_s" not in text
    assert "frames_per_side" not in text and "settle_s" not in text
    assert text["retention_days"] == ""  # 默认不自动删除
    assert text["idle_lock_minutes"] == "15"
    assert text["max_login_attempts"] == "5"
    assert text["password_expiry_days"] == "0"
    assert text["copyright_holder"] == "厦门鲎试剂生物科技股份有限公司"
    assert not hasattr(page, "run_card") and not hasattr(page, "temperature_card")
    assert page.security_card.isVisibleTo(page)
    assert "全部保留" in page.fields["retention_days"].hint.text()
    assert not hasattr(page, "backend_card")
    assert page.runtime_card.isVisibleTo(page)
    assert page.diagnostics_button.isEnabled()
    assert "默认保留" in page.diagnostics_hint.text()
    assert page.runtime_paths["data_dir"].text().endswith("data")
    assert "analysis_config_path" not in page.runtime_paths
    assert page.runtime_profile_box.currentData() == "production"
    assert [
        page.runtime_profile_box.itemData(i) for i in range(page.runtime_profile_box.count())
    ] == ["production", "custom"]
    assert not page.runtime_custom_row.isVisibleTo(page)
    assert all(page.fields[n].edit.isEnabled() == (n != "copyright_holder") for n in page.fields)


def test_runtime_profile_switching_in_settings_page(qapp: QApplication, window: MainWindow) -> None:
    page = open_settings(qapp, window)
    custom_index = page.runtime_profile_box.findData("custom")
    assert custom_index >= 0
    config_file = Path(__file__).parents[2] / "simulation" / "config.example.yaml"
    page.runtime_profile_box.setCurrentIndex(custom_index)
    settle(qapp)
    assert page.runtime_custom_row.isVisibleTo(page)
    page.runtime_paths["config_path"].setText(str(config_file))
    settle(qapp)
    assert page._services.settings.runtime_selection()["profile"] == "production"
    assert page.save_button.isEnabled()
    page.save_button.click()
    assert page._services.settings.runtime_selection()["profile"] == "custom"

    assert page.runtime_profile_box.findData("simulation") == -1

    prod_index = page.runtime_profile_box.findData("production")
    assert prod_index >= 0
    page.runtime_profile_box.setCurrentIndex(prod_index)
    settle(qapp)
    assert not page.runtime_custom_row.isVisibleTo(page)
    page.save_button.click()
    assert page._services.settings.runtime_selection()["profile"] == "production"


def test_a_stale_runtime_record_does_not_block_saving_the_mode(
    qapp: QApplication, window: MainWindow, tmp_path: Path
) -> None:
    """记录里的数据目录已被删除时，切模式仍要能保存（死路径不能进表单拦住校验）。"""
    from gelinspect.services.runtime_paths import runtime_selection_file

    config_file = Path(__file__).parents[2] / "simulation" / "config.example.yaml"
    record = runtime_selection_file()
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "profile": "production",
                "config_path": "",
                "data_dir": str(tmp_path / "deleted-data"),
            }
        ),
        encoding="utf-8",
    )
    page = open_settings(qapp, window)
    assert page.runtime_paths["data_dir"].text() == str(page._services.data_dir)

    page.runtime_profile_box.setCurrentIndex(page.runtime_profile_box.findData("custom"))
    page.runtime_paths["config_path"].setText(str(config_file))
    settle(qapp)
    assert page.save_button.isEnabled()
    page.save_button.click()
    settle(qapp)

    persisted = json.loads(record.read_text(encoding="utf-8"))
    assert persisted["profile"] == "custom"
    assert persisted["data_dir"] == str(page._services.data_dir)
    assert not page.runtime_error.isVisibleTo(page)
    assert "无法保存" not in page.save_message.text()
    assert not page.is_dirty()


def test_a_rejected_runtime_path_is_shown_next_to_the_card(
    qapp: QApplication, window: MainWindow, tmp_path: Path
) -> None:
    """保存被拒时错误要出现在启动配置卡片里，而不是只写页面最底部的标签。"""
    config_file = Path(__file__).parents[2] / "simulation" / "config.example.yaml"
    page = open_settings(qapp, window)
    page.runtime_paths["data_dir"].setText(str(tmp_path / "missing-folder"))
    page.runtime_profile_box.setCurrentIndex(page.runtime_profile_box.findData("custom"))
    page.runtime_paths["config_path"].setText(str(config_file))
    settle(qapp)
    page.save_button.click()
    settle(qapp)
    assert page.runtime_error.isVisibleTo(page)
    assert page.runtime_error.text().strip()
    assert "missing-folder" not in page.runtime_error.text()
    assert page._services.settings.runtime_selection()["profile"] == "production"


def test_diagnostic_log_size_refreshes_periodically(qapp: QApplication, window: MainWindow) -> None:
    page = open_settings(qapp, window)
    assert wait_for(qapp, lambda: page._capacity_token is None)
    data_dir = page._services.data_dir
    log_dir = data_dir / "diagnostics" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / "2026-01-01.log"
    log.write_bytes(b"x" * 1234)
    page._capacity_updated_at = 0
    page._request_diagnostic_capacity()
    assert wait_for(qapp, lambda: "0.001234 MB" in page.diagnostics_hint.text())
    log.write_bytes(b"x" * 2345)
    assert window.navigate("dashboard")
    assert window.navigate("settings")
    assert "0.001234 MB" in page.diagnostics_hint.text()
    page._capacity_updated_at = 0
    page._capacity_timer.timeout.emit()
    assert wait_for(qapp, lambda: "0.002345 MB" in page.diagnostics_hint.text())


def test_diagnostic_capacity_is_read_in_background(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect.ui.pages import settings_page

    worker_threads: list[int] = []
    original = settings_page._diagnostic_capacity

    def measure(log_dir: Path, data_dir: Path) -> tuple[int, int]:
        worker_threads.append(threading.get_ident())
        return original(log_dir, data_dir)

    monkeypatch.setattr(settings_page, "_diagnostic_capacity", measure)
    page = open_settings(qapp, window)
    assert wait_for(qapp, lambda: page._capacity is not None)
    assert worker_threads and worker_threads[0] != threading.get_ident()


@pytest.mark.parametrize("lang", ["zh_CN", "zh_TW", "en"])
def test_diagnostics_description_can_grow_when_wrapped(
    qapp: QApplication,
    window: MainWindow,
    language: LanguageManager,
    lang: str,
) -> None:
    from gelinspect.services.appearance_service import AppearancePreferences
    from gelinspect.ui.theme.appearance import apply_appearance

    language.set_language(Language(lang), persist=False)
    page = open_settings(qapp, window)
    apply_appearance(qapp, AppearancePreferences(font_scale="large"))
    try:
        settle(qapp)
        window.resize(1280, 828)
        settle(qapp)
        hint = page.diagnostics_hint
        metrics = QFontMetrics(hint.font())
        measured = metrics.boundingRect(
            0, 0, hint.width(), 2000, int(Qt.TextFlag.TextWordWrap), hint.text()
        )
        assert hint.wordWrap()
        assert hint.hasHeightForWidth()
        assert hint.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Minimum
        assert hint.height() >= measured.height()
    finally:
        apply_appearance(qapp, AppearancePreferences())
        language.set_language(Language.ZH_CN, persist=False)


def test_appearance_requires_explicit_save_and_failure_keeps_controls(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect.services.appearance_service import AppearancePreferences
    from gelinspect.ui.theme.appearance import apply_appearance
    from gelinspect.ui.theme.tokens import current_tokens

    appearance_path = window.services.data_dir / "appearance_settings.json"
    initial_appearance_file = appearance_path.read_bytes() if appearance_path.exists() else None
    page = open_settings(qapp, window)
    assert (
        appearance_path.read_bytes() if appearance_path.exists() else None
    ) == initial_appearance_file
    before = current_tokens()
    old_preferences = window.services.appearance.get("admin")
    save = window.services.appearance.save
    old_appearance_file = appearance_path.read_bytes() if appearance_path.exists() else None

    # 仅选择下拉框不会自动保存或切换主题
    page.palette_box.setCurrentIndex(page.palette_box.findData("blue"))
    assert page.is_dirty() and page.save_button.isEnabled()
    assert current_tokens() == before
    assert window.services.appearance.get("admin") == old_preferences

    def fail_save(_username: str, _preferences: AppearancePreferences) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(window.services.appearance, "save", fail_save)
    page.save_button.click()
    assert "保存失败" in page.appearance_message.text()
    assert current_tokens() == before
    assert window.services.appearance.get("admin") == old_preferences
    if old_appearance_file is None:
        assert not appearance_path.exists()
    else:
        assert appearance_path.read_bytes() == old_appearance_file

    monkeypatch.setattr(window.services.appearance, "save", save)
    page.font_scale_box.setCurrentIndex(page.font_scale_box.findData("large"))
    page.save_button.click()
    assert window.services.appearance.get("admin") == AppearancePreferences(
        palette="blue", font_scale="large"
    )
    assert current_tokens().type.body == 16
    assert current_tokens().colors.primary == "#315F9B"
    assert not page.is_dirty() and not settings_file(window.services.data_dir).exists()

    assert window.logout(confirm=False)
    sign_in(qapp, window, "experimenter")
    assert window.navigate("settings")
    other_page = window.page("settings")
    assert isinstance(other_page, SettingsPage)
    assert other_page.palette_box.currentData() == "teal"
    assert other_page.font_scale_box.currentData() == "system"
    apply_appearance(qapp, AppearancePreferences())


def test_the_video_card_shows_active_source_exposure_and_preview_without_file_picker(
    qapp: QApplication, window: MainWindow
) -> None:
    page = open_settings(qapp, window)
    assert not hasattr(page, "type_box")
    assert not hasattr(page, "path_edit")
    assert not hasattr(page, "browse_button")
    assert not hasattr(page, "path_error")
    assert page.video_source_value.text().strip()
    assert page.camera_exposure_box.isVisibleTo(page)
    # 当前生效的视频源已经预览：分辨率和帧率
    assert page.probe_label.text().startswith("1920×1080") and "15 帧/秒" in page.probe_label.text()
    assert page.preview_view.image() is not None


@pytest.mark.parametrize("who", ["experimenter", "analyst"])
def test_other_roles_see_a_read_only_page(
    qapp: QApplication, window: MainWindow, app_context: AppContext, who: str
) -> None:
    sign_in(qapp, window, who)
    assert window.navigate("settings")
    page = window.page("settings")
    assert isinstance(page, SettingsPage)
    assert page.personal_card.isVisibleTo(page)
    assert page.palette_box.isEnabled() and page.font_scale_box.isEnabled()
    assert not page.configuration_area.isVisibleTo(page)
    assert page.save_button.isVisibleTo(page) and not page.save_button.isEnabled()
    assert page.reset_button.isVisibleTo(page) and not page.reset_button.isEnabled()
    assert not page.previewing
    assert page._saved_draft is None
    with pytest.raises(PermissionDeniedError):
        app_context.settings.current(window.session)


def test_invalid_values_get_a_clear_message_per_field_and_nothing_is_saved(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    page = open_settings(qapp, window)
    set_text(page, "max_login_attempts", "abc")
    set_text(page, "password_expiry_days", "9999")
    set_text(page, "retention_days", "1.5")
    set_text(page, "instrument_no", "  ")
    page.save_button.click()
    errors = {n: f.error.text() for n, f in page.fields.items() if f.error.isVisibleTo(page)}
    assert errors == {
        "max_login_attempts": "密码错误最大尝试次数必须是数字，范围 1–20",
        "password_expiry_days": "密码有效期（天）应在 0–3650 之间",
        "retention_days": "数据保留天数必须是整数，范围 0–36500",
        "instrument_no": "仪器编号不能为空",
    }
    assert "没有保存" in page.save_message.text()
    assert not settings_file(app_context.config.data_dir).exists()
    assert app_context.auth.policy.max_attempts == 5
    # 改正后点击保存成功，错误提示消失
    fixes = {
        "max_login_attempts": "3",
        "password_expiry_days": "90",
        "retention_days": "",
        "instrument_no": "GI-002",
    }
    for name, value in fixes.items():
        set_text(page, name, value)
    page.save_button.click()
    assert not any(f.error.isVisibleTo(page) for f in page.fields.values())
    assert app_context.experiments.instrument_no == "GI-002"
    assert app_context.auth.policy.max_attempts == 3
    assert app_context.auth.policy.password_expiry_days == 90


def test_discard_changes_restores_saved_values_and_leaving_dirty_page_asks(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gelinspect.ui.widgets.dialog import ConfirmDialog

    page = open_settings(qapp, window)
    set_text(page, "instrument_no", "GI-UNSAVED")
    assert page.is_dirty() and page.save_button.isEnabled() and page.reset_button.isEnabled()
    assert app_context.experiments.instrument_no == "GI-001"

    # 取消离开时留在当前页并保留修改
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_a, **_k: False)
    assert not window.navigate("dashboard")
    assert page.fields["instrument_no"].edit.text() == "GI-UNSAVED"

    # 点击“放弃修改”恢复原值
    page.reset_button.click()
    assert not page.is_dirty()
    assert page.fields["instrument_no"].edit.text() == "GI-001"
    assert window.navigate("dashboard")


def test_save_persists_audits_and_applies_to_the_runtime(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    window._on_login_submitted("developer", "Gel@1234")
    assert window.navigate("settings")
    page = window.page("settings")
    assert isinstance(page, SettingsPage)
    assert wait_for(qapp, lambda: not page.previewing)
    changes = {
        "instrument_no": "GI-042",
        "max_login_attempts": "4",
        "password_expiry_days": "60",
        "retention_days": "90",
        "copyright_holder": "厦门某某生物科技股份有限公司",
    }
    for name, value in changes.items():
        set_text(page, name, value)
    page.save_button.click()
    assert "设置已保存" in page.save_message.text()
    assert app_context.auth.policy.max_attempts == 4
    assert app_context.auth.policy.password_expiry_days == 60
    assert app_context.experiments.instrument_no == "GI-042"
    assert app_context.reports.copyright_holder == "厦门某某生物科技股份有限公司"
    saved = json.loads(settings_file(app_context.config.data_dir).read_text(encoding="utf-8"))
    assert (
        saved["settings"]["retention_days"] == 90 and saved["settings"]["instrument_no"] == "GI-042"
    )
    events = app_context.database.audit.query(
        AuditQuery(action=AuditAction.SETTINGS_CHANGED), PageRequest()
    )
    details = [r.event.detail for r in events.items]
    assert any("仪器编号 GI-001 → GI-042" in detail for detail in details)
    assert any("密码错误最大尝试次数 5 → 4" in detail for detail in details)
    # 切页再回来，显示的是已保存的值。
    window.navigate("dashboard")
    window.navigate("settings")
    assert page.fields["instrument_no"].edit.text() == "GI-042"


def test_refresh_discards_uncommitted_edit(qapp: QApplication, window: MainWindow) -> None:
    page = open_settings(qapp, window)
    set_text(page, "instrument_no", "NOT-SAVED")
    page.refresh()
    assert page.fields["instrument_no"].edit.text() == "GI-001"


def test_logout_clears_old_session_draft_before_page_hide(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    page = open_settings(qapp, window)
    set_text(page, "instrument_no", "OLD-SESSION-DRAFT")
    page.set_session(None)
    assert page._saved_draft is None and not page.editable
    assert not page.save()
    assert app_context.experiments.instrument_no == "GI-001"
    assert not settings_file(app_context.config.data_dir).exists()


def test_while_an_experiment_runs_only_the_non_impacting_fields_can_be_edited(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_settings(qapp, window)  # 先进入页面，再假装有试验在运行（工作台读不到假试验）
    monkeypatch.setattr(ExperimentEngine, "active_experiment_id", property(lambda _s: "EXP-RUN-1"))
    page.refresh()
    assert page.locked and page.banner.isVisibleTo(page)
    assert "EXP-RUN-1" in page.banner.title.text()
    for name, field in page.fields.items():
        assert field.edit.isEnabled() is (name != "copyright_holder"), name
    assert not page.exposure_mode_box.isEnabled() and not page.exposure_us_edit.isEnabled()
    set_text(page, "retention_days", "30")
    page.save_button.click()
    assert "正在运行" in page.save_message.text()
    page.reset_button.click()
    monkeypatch.undo()  # 关闭窗口时不能还“有试验在运行”，否则会弹出退出确认


def test_preview_failure_is_shown_not_raised(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_settings(qapp, window)
    page.stop_live_preview()

    def fail_preview(*_args: object, **_kwargs: object) -> object:
        raise ServiceError("无法读取视频输入", ServiceErrorCode.SETTINGS_PREVIEW_FAILED)

    monkeypatch.setattr(page._services.settings, "start_live_preview", fail_preview)
    page.preview()
    assert wait_for(qapp, lambda: not page.previewing)
    assert (
        page.exposure_error.isVisibleTo(page) and "无法读取视频输入" in page.exposure_error.text()
    )
    assert page.preview_view.image() is None


def test_refresh_cancels_background_tasks_when_session_cleared_or_unauthorized(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_settings(qapp, window)
    gate = threading.Event()
    canceled: list[int | None] = []
    orig_cancel = page._runner.cancel

    def spy_cancel(token: int | None = None) -> None:
        canceled.append(token)
        orig_cancel(token)

    monkeypatch.setattr(page._runner, "cancel", spy_cancel)
    page._preview_token = page._runner.submit(lambda: gate.wait(2.0), lambda _v: None)
    page._previewing = True
    page._capacity_token = page._runner.submit(lambda: gate.wait(2.0), lambda _v: None)
    prev_tok, cap_tok = page._preview_token, page._capacity_token

    page.set_session(None)
    assert prev_tok in canceled and cap_tok in canceled
    assert page._preview_token is None and page._capacity_token is None
    assert not page.previewing
    gate.set()
    page.wait_idle()

    # 无 SETTINGS_VIEW 权限的会话刷新也应取消在途任务
    gate.clear()
    canceled.clear()
    page._preview_token = page._runner.submit(lambda: gate.wait(2.0), lambda _v: None)
    page._previewing = True
    page._capacity_token = page._runner.submit(lambda: gate.wait(2.0), lambda _v: None)
    prev_tok2, cap_tok2 = page._preview_token, page._capacity_token
    exp_session = window.services.auth.login("experimenter", "Gel@1234")
    page.set_session(exp_session)
    assert prev_tok2 in canceled and cap_tok2 in canceled
    assert page._preview_token is None and page._capacity_token is None
    assert not page.previewing
    gate.set()
    page.wait_idle()


def test_diagnostic_export_uses_selected_dates_and_creates_zip(
    qapp: QApplication, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_settings(qapp, window)
    target = tmp_path / "diagnostic.zip"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(target), ""))
    today = QDate.currentDate()
    page.diagnostics_range.setChecked(True)
    page.diagnostics_start.setDate(today.addDays(-1))
    page.diagnostics_end.setDate(today)
    page.diagnostics_button.click()
    assert wait_for(qapp, lambda: page._diagnostic_token is None, 30)
    assert target.is_file()
    assert "诊断包已生成" in page.save_message.text()


def test_diagnostic_export_rejects_inverted_dates(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_settings(qapp, window)
    page.diagnostics_range.setChecked(True)
    today = QDate.currentDate()
    page.diagnostics_start.setDate(today)
    page.diagnostics_end.setDate(today.addDays(-1))
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *_a, **_k: pytest.fail("unexpected dialog")
    )
    page.diagnostics_button.click()
    assert "开始日期不能晚于结束日期" in page.save_message.text()


def test_camera_exposure_controls_visibility_and_explicit_save(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    page = open_settings(qapp, window)
    assert page.camera_exposure_box.isVisibleTo(page)
    assert page.exposure_mode_box.isEnabled()
    assert page.exposure_us_edit.isEnabled()

    # 切换到连续自动曝光时，曝光时间输入框置灰，未保存前不写入
    page.exposure_mode_box.setCurrentIndex(page.exposure_mode_box.findData("continuous"))
    assert not page.exposure_us_edit.isEnabled()
    assert str(app_context.config.video.exposure_auto or "") != "continuous"
    page.save_button.click()
    assert app_context.config.video.exposure_auto == "continuous"

    # 切回手动并输入有效曝光时间，点击保存后生效
    assert not hasattr(page, "preview_button")
    page.exposure_mode_box.setCurrentIndex(page.exposure_mode_box.findData("off"))
    assert page.exposure_us_edit.isEnabled()
    assert page.exposure_us_edit.text() == "10000"
    page.exposure_us_edit.setText("12000")
    page.save_button.click()
    saved_video = app_context.config.video
    assert saved_video.exposure_auto == "off"
    assert saved_video.exposure_us == 12000.0

    # 离开设置页时同步释放实时预览句柄，不占用摄像头
    assert window.navigate("dashboard")
    assert page._live_session is None

    # 实验运行期间调用 start_live_preview 绝不会打开第二个摄像头句柄
    assert window.session is not None
    opened_count = 0
    orig_factory = app_context.settings._source_factory

    def guarded_factory(spec: str, options: object) -> object:
        nonlocal opened_count
        opened_count += 1
        return orig_factory(spec, options)  # type: ignore[arg-type]

    app_context.settings._source_factory = guarded_factory  # type: ignore[assignment]
    orig_engine = app_context.settings._engine
    app_context.settings._engine = type("RunningEngine", (), {"active_experiment_id": "EXP-RUN"})()
    try:
        live = app_context.settings.start_live_preview(
            window.session,
            on_probe=lambda _p: None,
            on_error=lambda _e: None,
            on_exposure_error=lambda _e: None,
        )
        assert live is None
        assert opened_count == 0
    finally:
        app_context.settings._engine = orig_engine
        app_context.settings._source_factory = orig_factory

    # 回到设置页测试输入规范化，并验证后台权限同步定时器不会误把设置页踢回登录页
    page = open_settings(qapp, window)
    window._sync_permissions()
    assert window.session is not None
    assert window.current_route == "settings"
    page.fields["idle_lock_minutes"].edit.setText("030")
    assert page.is_dirty()
    assert page.save()
    assert not page.is_dirty()
    assert page.fields["idle_lock_minutes"].edit.text() == "30"
