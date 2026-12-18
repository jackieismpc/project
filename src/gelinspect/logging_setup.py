"""日志：滚动归档文件日志与未捕获异常的兜底。

日志写到 ``<data_dir>/logs/gelinspect.log``，单个文件上限 1 MB；滚动文件按时间戳归档且不自动删除。
界面线程、工作线程里未捕获的异常，以及 Qt 自己的警告都会进入日志，
不会只留在控制台。
"""

from __future__ import annotations

import contextlib
import faulthandler
import io
import logging
import os
import sys
import threading
import types
import uuid
from collections.abc import Callable
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QtMsgType, qInstallMessageHandler

LOG_FILE_NAME = "gelinspect.log"
"""日志文件名。"""

FAULTHANDLER_LOG_NAME = "faulthandler.log"
"""原生 C/C++ 崩溃堆栈文件名。"""

MAX_LOG_BYTES = 1_000_000
"""单个日志文件上限。"""

BACKUP_COUNT = 5
"""兼容标准 handler 属性。"""

MAX_ARCHIVE_FILES = 50
"""滚动归档日志最大保留份数（约 50 MB 上限，防止长期运行写满磁盘）。"""

_FORMAT = (
    "%(asctime)s %(levelname)-8s run=%(run_id)s thread=%(threadName)s logger=%(name)s: %(message)s"
)
_HANDLER_TAG = "gelinspect-file-handler"
_DAILY_HANDLER_TAG = "gelinspect-diagnostic-daily-handler"

CrashReporter = Callable[[BaseException, Path], None]
"""未捕获异常的界面提示，参数为异常和日志文件路径。"""

_log = logging.getLogger("gelinspect")
_crash_reporter: CrashReporter | None = None
_log_path: Path | None = None
_previous_qt_handler: object = None
_qt_handler_installed = False
_previous_excepthook: object = None
_previous_thread_excepthook: object = None
_hooks_installed = False
_fault_stream: io.TextIOWrapper | None = None
_run_id = ""


class _RunFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = _run_id
        return True


class _LocalTimeFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        timestamp = datetime.fromtimestamp(record.created).astimezone()
        return timestamp.isoformat(timespec="milliseconds")


def current_run_id() -> str:
    """当前进程日志会话标识。"""
    return _run_id


class _ArchiveRotatingFileHandler(RotatingFileHandler):
    """按容量切分日志并保留最近 ``MAX_ARCHIVE_FILES`` 份归档文件。"""

    def doRollover(self) -> None:  # noqa: N802
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        source = Path(self.baseFilename)
        if source.exists():
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            destination = source.with_name(f"{source.name}.{stamp}")
            suffix = 1
            while destination.exists():
                destination = source.with_name(f"{source.name}.{stamp}-{suffix}")
                suffix += 1
            os.replace(source, destination)
            self._prune_archives(source)
        if not self.delay:
            self.stream = self._open()

    @staticmethod
    def _prune_archives(source: Path) -> None:
        archives = sorted(source.parent.glob(f"{source.name}.*"))
        excess = len(archives) - MAX_ARCHIVE_FILES
        for old in archives[: max(excess, 0)]:
            with contextlib.suppress(OSError):
                old.unlink(missing_ok=True)


class _DailyDiagnosticHandler(logging.Handler):
    """按记录本地日期追加独立诊断日志；按日期复用文件句柄，减少频繁开关开销。"""

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self._current_day: str | None = None
        self._stream: io.TextIOWrapper | None = None

    def _stream_for(self, day: str) -> io.TextIOWrapper:
        if self._stream is not None and not self._stream.closed and self._current_day == day:
            return self._stream
        self._close_stream()
        self._stream = (self.directory / f"{day}.log").open("a", encoding="utf-8")
        self._current_day = day
        return self._stream

    def _close_stream(self) -> None:
        if self._stream is not None:
            with contextlib.suppress(OSError):
                self._stream.close()
            self._stream = None
            self._current_day = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            day = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d")
            stream = self._stream_for(day)
            stream.write(self.format(record) + "\n")
            stream.flush()
        except Exception:
            self._close_stream()
            self.handleError(record)

    def close(self) -> None:
        self.acquire()
        try:
            self._close_stream()
            super().close()
        finally:
            self.release()


def _qt_message(kind: QtMsgType, _context: object, message: str) -> None:
    levels = {
        QtMsgType.QtDebugMsg: logging.DEBUG,
        QtMsgType.QtInfoMsg: logging.INFO,
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }
    logging.getLogger("gelinspect.qt").log(levels.get(kind, logging.WARNING), "%s", message)
    if kind is QtMsgType.QtFatalMsg:
        for handler in logging.getLogger().handlers:
            with contextlib.suppress(Exception):
                handler.flush()


def configure_logging(
    log_dir: Path, *, level: int = logging.INFO, diagnostic_dir: Path | None = None
) -> Path:
    """配置根日志：滚动文件加控制台警告。可重复调用，会替换旧的文件处理器。

    Args:
        log_dir: 日志目录，不存在时创建。
        level: 文件日志级别。
        diagnostic_dir: 按日诊断日志目录；默认位于数据目录的 diagnostics/logs。

    Returns:
        日志文件路径。

    Raises:
        OSError: 目录无法创建或文件无法打开。
    """
    global _log_path, _previous_qt_handler, _qt_handler_installed, _run_id
    log_dir.mkdir(parents=True, exist_ok=True)
    _run_id = uuid.uuid4().hex
    path = log_dir / LOG_FILE_NAME
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "name", None) in (_HANDLER_TAG, _DAILY_HANDLER_TAG):
            root.removeHandler(handler)
            handler.close()
    file_handler = _ArchiveRotatingFileHandler(
        path, maxBytes=MAX_LOG_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.set_name(_HANDLER_TAG)
    file_handler.setFormatter(_LocalTimeFormatter(_FORMAT))
    file_handler.addFilter(_RunFilter())
    file_handler.setLevel(level)
    root.addHandler(file_handler)
    daily = _DailyDiagnosticHandler(diagnostic_dir or log_dir.parent / "diagnostics" / "logs")
    daily.set_name(_DAILY_HANDLER_TAG)
    daily.setFormatter(_LocalTimeFormatter(_FORMAT))
    daily.addFilter(_RunFilter())
    daily.setLevel(level)
    root.addHandler(daily)
    if not _qt_handler_installed:
        _previous_qt_handler = qInstallMessageHandler(_qt_message)
        _qt_handler_installed = True
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    _enable_faulthandler(log_dir / FAULTHANDLER_LOG_NAME)
    _log_path = path
    return path


def _enable_faulthandler(path: Path) -> None:
    """启用原生 C/C++ 崩溃堆栈记录（PySide6 / OpenCV / ONNX / 相机 SDK）。"""
    global _fault_stream
    _disable_faulthandler()
    stream: io.TextIOWrapper | None = None
    try:
        stream = path.open("a", encoding="utf-8")
        faulthandler.enable(file=stream, all_threads=True)
        _fault_stream = stream
    except (OSError, RuntimeError, ValueError):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
        _fault_stream = None


def _disable_faulthandler() -> None:
    global _fault_stream
    if _fault_stream is None:
        return
    try:
        if faulthandler.is_enabled():
            faulthandler.disable()
    except Exception:
        pass
    with contextlib.suppress(OSError):
        _fault_stream.close()
    _fault_stream = None


def shutdown_logging() -> None:
    """移除并关闭本模块安装的文件处理器，恢复全局钩子并释放日志文件。"""
    global _previous_qt_handler, _qt_handler_installed
    global _crash_reporter, _hooks_installed, _previous_excepthook, _previous_thread_excepthook
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "name", None) in (_HANDLER_TAG, _DAILY_HANDLER_TAG):
            root.removeHandler(handler)
            handler.close()
    if _qt_handler_installed:
        qInstallMessageHandler(_previous_qt_handler)  # type: ignore[arg-type]
        _previous_qt_handler = None
        _qt_handler_installed = False
    if _hooks_installed:
        if _previous_excepthook is not None:
            sys.excepthook = _previous_excepthook  # type: ignore[assignment]
        if _previous_thread_excepthook is not None:
            threading.excepthook = _previous_thread_excepthook  # type: ignore[assignment]
        _previous_excepthook = None
        _previous_thread_excepthook = None
        _hooks_installed = False
    _crash_reporter = None
    _disable_faulthandler()


def install_exception_hooks(reporter: CrashReporter | None = None) -> None:
    """安装未捕获异常的兜底：写日志，并可选地提示用户。

    覆盖主线程（``sys.excepthook``）和工作线程（``threading.excepthook``）。

    Args:
        reporter: 提示用户的回调，在抛出异常的线程上调用；回调自己要保证线程安全。
    """
    global _crash_reporter, _hooks_installed, _previous_excepthook, _previous_thread_excepthook
    _crash_reporter = reporter
    if not _hooks_installed:
        _previous_excepthook = sys.excepthook
        _previous_thread_excepthook = threading.excepthook
        _hooks_installed = True
    sys.excepthook = _handle_exception
    threading.excepthook = _handle_thread_exception


def _handle_exception(
    exc_type: type[BaseException],
    exc: BaseException,
    tb: types.TracebackType | None,
) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    _log.critical("未捕获的异常", exc_info=(exc_type, exc, tb))
    reporter = _crash_reporter
    if reporter is not None and _log_path is not None:
        try:
            reporter(exc, _log_path)
        except Exception:
            _log.exception("显示错误提示失败")


def _handle_thread_exception(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is None or args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else "?"
    _log.critical(
        "线程 %s 中未捕获的异常",
        name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )
