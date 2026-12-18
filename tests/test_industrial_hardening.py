"""工业级性能、稳定性、错误友好化与防卡死回归测试。"""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication
from sqlalchemy import event

from gelinspect.domain.enums import ExperimentType
from gelinspect.domain.templates import ALL_BUILTIN_TEMPLATES
from gelinspect.infrastructure.db import open_database
from gelinspect.infrastructure.db.database import HEAD_REVISION, _is_at_head
from gelinspect.interfaces.storage import StorageBusyError, StorageError
from gelinspect.logging_setup import (
    FAULTHANDLER_LOG_NAME,
    LOG_FILE_NAME,
    configure_logging,
    install_exception_hooks,
    shutdown_logging,
)
from gelinspect.services.disk_guard import (
    MIN_FREE_BLOCK_BYTES,
    MIN_FREE_WARN_BYTES,
    check_disk_space,
    cleanup_orphan_temp_files,
    ensure_disk_space,
)
from gelinspect.services.engine_types import AlertCode
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.video import PreviewFrame, VideoEventCode
from gelinspect.ui.bridge import EngineBridge
from gelinspect.ui.labels import describe_alert, describe_error, describe_video_event
from gelinspect.ui.widgets.dialog import ErrorDialog
from gelinspect.ui.widgets.icons import IconLoader


def _count_queries(engine: object, fn: Callable[[], object]) -> int:
    count = 0

    def before_exec(*_args: object, **_kwargs: object) -> None:
        nonlocal count
        count += 1

    event.listen(engine, "before_cursor_execute", before_exec)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", before_exec)
    return count


def test_sqlite_pragmas_fast_head_and_wal_checkpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "perf.db"
    db = open_database(db_path)
    try:
        assert _is_at_head(db.engine)
        with db.engine.connect() as conn:
            ver = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            cache_size = conn.exec_driver_sql("PRAGMA cache_size").scalar_one()
            temp_store = conn.exec_driver_sql("PRAGMA temp_store").scalar_one()
        assert ver == HEAD_REVISION
        assert int(cache_size) == -32000
        assert int(temp_store) == 2  # MEMORY
        db.wal_checkpoint()
    finally:
        db.close()


def test_template_and_user_list_queries_are_constant_count(tmp_path: Path) -> None:
    from tests.services.conftest import build_stack

    stack = build_stack(tmp_path)
    try:
        admin = stack.login("admin")
        for i in range(10):
            base = ALL_BUILTIN_TEMPLATES[0]
            stack.database.templates.save(
                base.__class__(
                    template_id=f"custom.perf_{i}",
                    name=f"模板{i}",
                    experiment_type=ExperimentType.LIMIT,
                    items=base.items[:2],
                ),
                builtin=False,
            )
        sql_count = _count_queries(
            stack.database.engine,
            lambda: stack.templates.list_templates(admin),
        )
        # 1 auth check + 1 templates query + 1 template_items query = 3 (no 2N is_builtin/is_hidden)
        assert sql_count <= 5
    finally:
        stack.database.close()


def test_disk_guard_blocks_under_100mb_and_warns_under_500mb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    def fake_usage(free: int) -> SimpleNamespace:
        return SimpleNamespace(total=10 * 1024**3, used=10 * 1024**3 - free, free=free)

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: fake_usage(50 * 1024 * 1024))
    status = check_disk_space(tmp_path)
    assert status is not None and status.blocked and status.warning
    with pytest.raises(ServiceError) as caught:
        ensure_disk_space(tmp_path)
    assert caught.value.code is ServiceErrorCode.DISK_SPACE_LOW

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: fake_usage(300 * 1024 * 1024))
    status = ensure_disk_space(tmp_path)
    assert status is not None and not status.blocked and status.warning

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: fake_usage(2 * 1024**3))
    status = ensure_disk_space(tmp_path)
    assert status is not None and not status.blocked and not status.warning
    assert MIN_FREE_BLOCK_BYTES == 100 * 1024 * 1024
    assert MIN_FREE_WARN_BYTES == 500 * 1024 * 1024


def test_cleanup_orphan_temp_files_removes_old_parts_and_keeps_fresh(tmp_path: Path) -> None:
    old_part = tmp_path / "video" / "row01.part.mp4"
    fresh_part = tmp_path / "video" / "row02.part.mp4"
    keep_mp4 = tmp_path / "video" / "row03.mp4"
    old_part.parent.mkdir(parents=True, exist_ok=True)
    for p in (old_part, fresh_part, keep_mp4):
        p.write_bytes(b"data")
    old_time = time.time() - 48 * 3600
    os.utime(old_part, (old_time, old_time))
    os.utime(keep_mp4, (old_time, old_time))

    removed = cleanup_orphan_temp_files(tmp_path, max_age_hours=24.0)
    assert removed == 1
    assert not old_part.exists()
    assert fresh_part.exists()
    assert keep_mp4.exists()


def test_logging_archive_cap_faulthandler_and_hook_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect import logging_setup

    orig_excepthook = sys.excepthook
    orig_thread_hook = threading.excepthook
    monkeypatch.setattr(logging_setup, "MAX_LOG_BYTES", 500)
    monkeypatch.setattr(logging_setup, "MAX_ARCHIVE_FILES", 3)
    log_dir = tmp_path / "logs"
    path = configure_logging(log_dir)
    install_exception_hooks(lambda _e, _p: None)
    try:
        assert (log_dir / FAULTHANDLER_LOG_NAME).exists()
        assert faulthandler.is_enabled()
        for i in range(40):
            logging.getLogger("gelinspect.cap").warning("日志轮转测试 %d %s", i, "x" * 60)
        archives = list(log_dir.glob(f"{LOG_FILE_NAME}.*"))
        assert 1 <= len(archives) <= 3
        assert path.exists()
    finally:
        shutdown_logging()
    assert sys.excepthook is orig_excepthook
    assert threading.excepthook is orig_thread_hook


def test_describe_error_and_alerts_never_leak_raw_exceptions_or_paths() -> None:
    secret_path = "/Users/secret/internal/db.sqlite"
    for err in (
        OSError(f"[Errno 13] Permission denied: '{secret_path}'"),
        RuntimeError("Traceback: internal_frame_xyz"),
        StorageError(f"sqlite3.OperationalError at {secret_path}"),
        StorageBusyError("database is locked"),
        ServiceError("raw", ServiceErrorCode.EXPORT_FAILED, reason=secret_path),
        ServiceError("raw", ServiceErrorCode.REPORT_FILE_MISSING, path=secret_path),
        ServiceError("raw", ServiceErrorCode.DISK_SPACE_LOW),
    ):
        text = describe_error(err)
        assert secret_path not in text
        assert "Traceback" not in text
        assert "sqlite3" not in text
        assert text.strip()

    alert_text = describe_alert(
        AlertCode.START_FAILED,
        f"启动失败：{secret_path} RuntimeError('boom')",
        None,
        closed=False,
    )
    assert secret_path not in alert_text and "RuntimeError" not in alert_text

    video_text = describe_video_event(
        VideoEventCode.CONSUMER_ERROR,
        "帧消费者 CaptureWorker 抛出异常：RuntimeError('boom')",
    )
    assert "CaptureWorker" not in video_text and "RuntimeError" not in video_text


def test_error_dialog_never_exposes_raw_details_on_frontend(qapp: QApplication) -> None:
    dialog = ErrorDialog(
        "操作失败",
        "请稍后重试",
        details="Traceback: /secret/file.py",
        log_path="/secret/logs/gelinspect.log",
    )
    assert dialog.details_view is None
    dialog.close()


def test_sign_dialog_reenables_ok_button_on_unexpected_error(qapp: QApplication) -> None:
    from gelinspect.ui.pages.report_dialogs import SignDialog

    def boom(_password: str) -> None:
        raise RuntimeError("unexpected crash detail")

    dialog = SignDialog(boom, subject="EXP-1", signer="Admin")
    dialog.password.setText("secret")
    dialog._submit()
    assert dialog.ok_button.isEnabled()
    assert dialog.error_label.isVisibleTo(dialog)
    assert "unexpected crash detail" not in dialog.error_label.text()
    dialog.close()


def test_engine_bridge_preview_gating_and_icon_cache_bound(qapp: QApplication) -> None:
    bridge = EngineBridge(None, None)
    frame = PreviewFrame(
        image=np.zeros((24, 32, 3), dtype=np.uint8),
        sequence=1,
        captured_at=datetime.now(UTC),
        source_width=32,
        source_height=24,
    )
    bridge.set_preview_enabled(False)
    bridge.handle_preview(frame)
    assert bridge.preview_received == 0

    bridge.set_preview_enabled(True)
    bridge.handle_preview(frame)
    assert bridge.preview_received == 1
    bridge.close()

    IconLoader.clear_cache()
    assert IconLoader._MAX_CACHE == 256


def test_optional_date_edit_calendar_defaults_to_today_and_banner_is_closable(
    qapp: QApplication,
) -> None:
    from PySide6.QtCore import QDate, QEvent

    from gelinspect.ui.pages.wizard_widgets import Banner
    from gelinspect.ui.widgets.date_edit import OptionalDateEdit

    edit = OptionalDateEdit()
    assert edit.value() is None
    cal = edit.calendarWidget()
    assert cal is not None
    # 模拟 Qt 弹窗打开时重置到 2000-01-01 后触发 Show 事件
    cal.setSelectedDate(QDate(2000, 1, 1))
    cal.setCurrentPage(2000, 1)
    edit.eventFilter(cal, QEvent(QEvent.Type.Show))
    qapp.processEvents()
    today = QDate.currentDate()
    assert (cal.yearShown(), cal.monthShown()) == (today.year(), today.month())
    assert cal.selectedDate() == today
    assert edit.value() is None  # 仍保持未填状态，直到用户真正点选
    edit.close()

    banner = Banner(closable=True)
    closed_events: list[bool] = []
    banner.closed.connect(lambda: closed_events.append(True))
    banner.show_message("success", "shield-check", "校验通过", "哈希链完好")
    assert banner.isVisibleTo(banner)
    assert banner.close_button.isVisibleTo(banner)
    banner.close_button.click()
    assert not banner.isVisibleTo(banner)
    assert closed_events == [True]
    banner.close()


def test_lifecycle_resource_cleanup_on_applier_close_and_faulthandler_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect import logging_setup
    from gelinspect.app_context import AppContext, _RuntimeApplier
    from gelinspect.services.config import DEFAULT_CONFIG, parse_config
    from gelinspect.services.export_service import ExportPolicy

    # 1. _enable_faulthandler 失败时必须关闭已打开的文件句柄
    closed_streams: list[bool] = []
    real_open = Path.open

    def tracked_open(self: Path, *args: object, **kwargs: object) -> object:
        stream = real_open(self, *args, **kwargs)  # type: ignore[arg-type]
        if self.name == FAULTHANDLER_LOG_NAME:
            orig_close = stream.close

            def close_and_mark() -> None:
                closed_streams.append(True)
                orig_close()

            monkeypatch.setattr(stream, "close", close_and_mark)
        return stream

    monkeypatch.setattr(Path, "open", tracked_open)
    monkeypatch.setattr(
        faulthandler,
        "enable",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("faulthandler unavailable")),
    )
    logging_setup._enable_faulthandler(tmp_path / FAULTHANDLER_LOG_NAME)
    assert closed_streams == [True]

    # 2. _RuntimeApplier.apply 失败时必须关闭新创建的 video source
    import gelinspect.app_context as ac

    closed_sources: list[str] = []
    new_source = SimpleNamespace(close=lambda: closed_sources.append("new"))
    monkeypatch.setattr(ac, "_create_video_source", lambda _cfg: new_source)
    old_cfg = parse_config({**DEFAULT_CONFIG, "data_dir": str(tmp_path / "d1")})
    new_cfg = old_cfg.model_copy(
        update={"video": old_cfg.video.model_copy(update={"fps": 12.0})}
    )
    applier = _RuntimeApplier(
        engine=SimpleNamespace(update_config=lambda _c: None),  # type: ignore[arg-type]
        pipeline=SimpleNamespace(
            reconfigure=lambda _s, _c: (_ for _ in ()).throw(RuntimeError("busy"))
        ),  # type: ignore[arg-type]
        experiments=SimpleNamespace(set_instrument_no=lambda _n: None),  # type: ignore[arg-type]
        reports=SimpleNamespace(set_copyright_holder=lambda _h: None),  # type: ignore[arg-type]
        config=old_cfg,
        export_policy=ExportPolicy(),
    )
    with pytest.raises(RuntimeError, match="busy"):
        applier.apply(new_cfg)
    assert closed_sources == ["new"]

    # 3. AppContext.close() 在 pipeline.stop() 之后关闭 video_source
    events: list[str] = []
    ctx = AppContext(
        config=old_cfg,
        database=SimpleNamespace(close=lambda: events.append("db")),  # type: ignore[arg-type]
        device=SimpleNamespace(close=lambda: events.append("device")),  # type: ignore[arg-type]
        video_source=SimpleNamespace(close=lambda: events.append("source")),  # type: ignore[arg-type]
        pipeline=SimpleNamespace(stop=lambda: events.append("pipeline")),  # type: ignore[arg-type]
        analyzer=SimpleNamespace(),  # type: ignore[arg-type]
        engine=SimpleNamespace(shutdown=lambda _t: True),  # type: ignore[arg-type]
        recovered=[],
        auth=SimpleNamespace(),  # type: ignore[arg-type]
        queries=SimpleNamespace(),  # type: ignore[arg-type]
        instrument=SimpleNamespace(stop=lambda _t: True),  # type: ignore[arg-type]
        templates=SimpleNamespace(),  # type: ignore[arg-type]
        reagents=SimpleNamespace(),  # type: ignore[arg-type]
        experiments=SimpleNamespace(),  # type: ignore[arg-type]
        monitor=SimpleNamespace(),  # type: ignore[arg-type]
        media=SimpleNamespace(),  # type: ignore[arg-type]
        reviews=SimpleNamespace(),  # type: ignore[arg-type]
        dashboard=SimpleNamespace(),  # type: ignore[arg-type]
        reports=SimpleNamespace(),  # type: ignore[arg-type]
        users=SimpleNamespace(),  # type: ignore[arg-type]
        audit=SimpleNamespace(),  # type: ignore[arg-type]
        exports=SimpleNamespace(),  # type: ignore[arg-type]
        settings=SimpleNamespace(),  # type: ignore[arg-type]
        base_config=old_cfg,
    )
    ctx.close()
    assert events == ["pipeline", "source", "device", "db"]
