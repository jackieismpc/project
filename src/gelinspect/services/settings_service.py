"""仪器设置：查看、校验、保存、预览视频输入。

权限：任何登录用户可以**查看**当前设置（``experiment_view``）；**修改**和预览别的视频路径需要
``instrument_configure``（管理员），服务层每次都重新校验，界面只是把输入框置灰。

规则：

* 保存前整体校验，所有不合法的项一次报出（:class:`SettingsError`），一项都不会写。
* **试验进行中不能改影响运行的项**（孵育时间、读数参数、温度、视频输入）；仪器编号、保留天数和
  版权方名称随时可改。运行中提交这类改动会被拒绝，什么都不改。
* 保存分三步：运行时生效 → 写用户配置文件（``data/`` 下，不改仓库里的默认配置）→ 写审计
  （``settings_changed``，逐项记录旧值和新值）。任何一步失败，前面的步骤都撤销，不会留下
  “界面显示一套、文件里另一套”的状态。
* 改动对**之后启动的试验**生效；视频输入换成新的视频文件或图片文件夹后，下一个试验用的就是它。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

import cv2
import numpy as np
from numpy.typing import NDArray

from gelinspect.domain.entities import AuditEvent
from gelinspect.domain.enums import AuditAction
from gelinspect.domain.permissions import Permission
from gelinspect.interfaces.storage import ExperimentRepository, UnitOfWork
from gelinspect.interfaces.video import ExposureAutoMode, VideoConfig, VideoError, VideoSource
from gelinspect.services.auth import AuthService, Session
from gelinspect.services.config import AppConfig, ConfigError, load_config
from gelinspect.services.engine_types import EngineBusyError
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.runtime_paths import (
    RuntimeProfile,
    detect_runtime_profile,
    preset_config_path,
    runtime_selection_file,
    validate_packaged_data_dir,
)
from gelinspect.services.user_settings import (
    FIELD_NAMES,
    InstrumentSettings,
    SettingsDraft,
    SettingsProblem,
    VideoInput,
    apply_settings,
    overrides_between,
    parse_camera_exposure,
    parse_draft,
    settings_file,
    settings_of,
    write_overrides,
)
from gelinspect.services.video.errors import PipelineStateError

_log = logging.getLogger(__name__)

RuntimeApplier = Callable[[AppConfig], None]
"""把新配置应用到运行中的引擎、视频管线等；失败抛 ``ConfigError``、``EngineBusyError`` 或
``PipelineStateError``，且不留下半个状态。由组装根提供。"""

SourceFactory = Callable[[str, Mapping[str, Any]], VideoSource]
"""按类路径或别名创建视频源（尚未打开）。由组装根提供，服务层不导入具体实现。"""

LiveProbe = Callable[[], "VideoProbe | None"]
"""当视频管线正在运行时读取当前画面与参数，避免重复以独占方式打开相机。"""


class SettingsEngine(Protocol):
    """设置服务需要知道的引擎状态。"""

    @property
    def active_experiment_id(self) -> str | None:
        """正在运行的试验。"""
        ...


class SettingsStorage(Protocol):
    """设置服务需要的存储。"""

    @property
    def experiments(self) -> ExperimentRepository:
        """试验仓储（读最近的算法版本）。"""
        ...

    def unit_of_work(self) -> AbstractContextManager[UnitOfWork]:
        """开启工作单元。"""
        ...


class SettingsError(ServiceError):
    """有设置项不合法。

    Attributes:
        problems: 每个不合法的项和原因。
    """

    def __init__(self, problems: list[SettingsProblem]) -> None:
        """创建异常。

        Args:
            problems: 不合法的项，至少一项。
        """
        super().__init__(
            "设置有误：" + "；".join(p.describe() for p in problems),
            ServiceErrorCode.SETTINGS_INVALID,
        )
        self.problems = tuple(problems)


@dataclass(frozen=True, slots=True)
class BackendInfo:
    """算法等后端的只读信息。

    Attributes:
        analysis_backend: 算法后端的类路径。
        analysis_config_path: 算法配置文件。
        model_version: 最近一次分析所用的模型版本；还没有跑过试验时为 None。
        config_version: 最近一次分析所用的阈值配置版本。
        device_backend: 设备后端的类路径。
        video_source: 视频源的类路径或别名。
    """

    analysis_backend: str
    analysis_config_path: str | None
    model_version: str | None
    config_version: str | None
    device_backend: str
    video_source: str


@dataclass(frozen=True, slots=True)
class SettingsView:
    """设置页要显示的内容。

    Attributes:
        settings: 生效的设置。
        defaults: 默认配置下的设置（没有用户改动时的值）。
        backend: 后端信息。
        running_experiment: 正在运行的试验；不为 None 时影响运行的项不能改。
    """

    settings: InstrumentSettings
    defaults: InstrumentSettings
    backend: BackendInfo
    running_experiment: str | None


@dataclass(frozen=True, slots=True)
class SaveResult:
    """保存的结果。

    Attributes:
        settings: 保存后生效的设置。
        changed: 实际改动的项（设置项名）；没有改动时为空，此时什么都没有写。
    """

    settings: InstrumentSettings
    changed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VideoProbe:
    """视频输入的预览：第一帧和基本参数。

    Attributes:
        width: 分辨率宽。
        height: 分辨率高。
        fps: 帧率，未知时为 None。
        frame_count: 总帧数（文件或图片数），未知时为 None。
        description: 来源描述。
        frame: 第一帧（BGR），读不到时为 None。
    """

    width: int
    height: int
    fps: float | None
    frame_count: int | None
    description: str
    frame: NDArray[np.uint8] | None


_FIELD_LABELS: dict[str, str] = {
    "instrument_no": "仪器编号",
    "incubation_minutes": "孵育时间（分钟）",
    "temperature_target_c": "目标温度（℃）",
    "temperature_tolerance_c": "允许偏差（℃）",
    "temperature_hold_s": "越限告警持续时间（秒）",
    "video_input": "视频输入",
    "video_path": "视频路径",
    "retention_days": "数据保留天数",
    "copyright_holder": "版权方名称",
    "encrypt_exports": "导出加密",
    "camera_exposure_auto": "曝光模式",
    "camera_exposure_us": "曝光时间（µs）",
    "idle_lock_minutes": "自动锁屏时间（分钟）",
    "max_login_attempts": "密码错误最大尝试次数",
    "password_expiry_days": "密码有效期（天）",
}
_INPUT_LABELS = {
    VideoInput.CONFIG: "沿用配置文件",
    VideoInput.FILE: "视频文件",
    VideoInput.IMAGES: "图片文件夹",
}
_EXPOSURE_MODE_LABELS = {
    "": "沿用默认",
    "off": "手动",
    "once": "单次自动",
    "continuous": "连续自动",
}


def _show(name: str, value: object) -> str:
    if name == "video_input" and isinstance(value, VideoInput):
        return _INPUT_LABELS[value]
    if name == "camera_exposure_auto" and isinstance(value, str):
        return _EXPOSURE_MODE_LABELS.get(value, value)
    if name == "camera_exposure_us" and value is None:
        return "沿用默认"
    if name == "retention_days" and value is None:
        return "不自动删除"
    if name == "idle_lock_minutes" and value == 0:
        return "不自动锁屏"
    if name == "password_expiry_days" and value == 0:
        return "永不过期"
    if name == "video_path" and value == "":
        return "（无）"
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


PREVIEW_LONG_SIDE = 960
"""预览图的长边像素数：12 MP 的原图不必整张送到界面。"""

DEFAULT_MANUAL_EXPOSURE_US = 10000.0
"""手动曝光模式的默认曝光时间（微秒）。"""

_LIVE_PREVIEW_INTERVAL_S = 1.0 / 12.0


class LivePreviewSession:
    """设置页的独立实时预览会话：进入页面自动取流，离开或实验启动时立即释放相机。"""

    def __init__(
        self,
        *,
        create_source: Callable[[], VideoSource],
        initial_config: VideoConfig,
        is_experiment_running: Callable[[], bool],
        on_probe: Callable[[VideoProbe], None],
        on_error: Callable[[Exception], None],
        on_exposure_error: Callable[[Exception], None],
    ) -> None:
        """创建并启动实时预览线程。"""
        self._create_source = create_source
        self._config = initial_config
        self._is_experiment_running = is_experiment_running
        self._on_probe = on_probe
        self._on_error = on_error
        self._on_exposure_error = on_exposure_error
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pending_exposure: tuple[ExposureAutoMode | None, float | None] | None = None
        self._thread = threading.Thread(
            target=self._run, name="gelinspect-settings-preview", daemon=True
        )
        self._thread.start()

    def update_exposure(
        self,
        exposure_auto: ExposureAutoMode | None,
        exposure_us: float | None,
    ) -> None:
        """提交新的曝光参数，由预览线程实时下发（后提交覆盖先提交）。"""
        with self._lock:
            self._pending_exposure = (exposure_auto, exposure_us)

    def stop(self, *, timeout_s: float = 3.0) -> None:
        """停止预览并同步等待相机句柄释放。"""
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout_s)

    def _pop_pending_exposure(
        self,
    ) -> tuple[ExposureAutoMode | None, float | None] | None:
        with self._lock:
            pending = self._pending_exposure
            self._pending_exposure = None
            return pending

    def _run(self) -> None:
        if self._stop.is_set() or self._is_experiment_running():
            return
        try:
            source = self._create_source()
        except VideoError as error:
            self._on_error(
                ServiceError(
                    f"无法创建视频源：{error}",
                    ServiceErrorCode.SETTINGS_PREVIEW_FAILED,
                    reason=str(error),
                )
            )
            return

        opened = False
        try:
            info = source.open(self._config)
            opened = True
            next_frame_at = 0.0
            while not self._stop.is_set():
                if self._is_experiment_running():
                    break
                pending = self._pop_pending_exposure()
                if pending is not None:
                    new_auto, new_us = pending
                    self._config = self._config.model_copy(
                        update={
                            "exposure_auto": new_auto,
                            "exposure_us": new_us,
                        }
                    )
                    setter = getattr(source, "set_exposure", None)
                    try:
                        if callable(setter):
                            setter(new_auto, new_us)
                        else:
                            source.close()
                            opened = False
                            info = source.open(self._config)
                            opened = True
                    except VideoError as error:
                        self._on_exposure_error(
                            ServiceError(
                                f"调整曝光失败：{error}",
                                ServiceErrorCode.SETTINGS_PREVIEW_FAILED,
                                reason=str(error),
                            )
                        )
                now = time.monotonic()
                if now < next_frame_at:
                    self._stop.wait(min(0.03, next_frame_at - now))
                    continue
                next_frame_at = now + _LIVE_PREVIEW_INTERVAL_S
                got = source.read()
                if self._stop.is_set() or self._is_experiment_running():
                    break
                if got is None:
                    continue
                self._on_probe(
                    VideoProbe(
                        width=info.width,
                        height=info.height,
                        fps=info.fps,
                        frame_count=info.frame_count,
                        description=info.description,
                        frame=_shrink(got.image),
                    )
                )
        except VideoError as error:
            if not self._stop.is_set():
                self._on_error(
                    ServiceError(
                        f"无法读取视频输入：{error}",
                        ServiceErrorCode.SETTINGS_PREVIEW_FAILED,
                        reason=str(error),
                    )
                )
        finally:
            if opened:
                try:
                    source.close()
                except Exception:
                    _log.exception("关闭设置页实时预览视频源失败（已忽略）")


def _shrink(frame: NDArray[np.uint8]) -> NDArray[np.uint8]:
    long_side = max(frame.shape[:2])
    if long_side <= PREVIEW_LONG_SIDE:
        return frame
    scale = PREVIEW_LONG_SIDE / long_side
    size = (max(1, round(frame.shape[1] * scale)), max(1, round(frame.shape[0] * scale)))
    return np.asarray(cv2.resize(frame, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)


class InstrumentSettingsService:
    """仪器设置服务。保存时串行，线程安全。"""

    def __init__(
        self,
        auth: AuthService,
        storage: SettingsStorage,
        engine: SettingsEngine,
        *,
        base_config: AppConfig,
        effective_config: AppConfig,
        apply: RuntimeApplier,
        source_factory: SourceFactory,
        live_probe: LiveProbe | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """创建服务。

        Args:
            auth: 认证服务，用来校验权限。
            storage: 存储。
            engine: 引擎（只读它是否有试验在运行）。
            base_config: 没有叠加用户设置的默认配置。
            effective_config: 启动时已叠加用户设置的配置。
            apply: 把新配置应用到运行中的各部分。
            source_factory: 创建视频源，用来预览视频输入。
            live_probe: 可选的运行中视频管线帧读取器。
            clock: 返回带时区当前时间的函数，测试注入。
        """
        self._auth = auth
        self._storage = storage
        self._engine = engine
        self._base = base_config
        self._effective = effective_config
        self._apply = apply
        self._source_factory = source_factory
        self._live_probe = live_probe
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._path = settings_file(base_config.data_dir)
        self._runtime_selection_path = runtime_selection_file()

    def _default_runtime_profile(self) -> RuntimeProfile:
        return RuntimeProfile.PRODUCTION

    def runtime_selection(self) -> dict[str, str]:
        """读取已暂存的启动路径；记录异常时回到当前生效配置。

        与启动解析（``startup.resolve_runtime_paths``）使用同一口径：换机器、清理临时目录后
        记录里的路径可能已经不存在，此时回落当前生效值。否则设置页会把死路径填进表单，用户
        只切换运行模式也会被路径校验拦住，表现为“设置无法保存”。
        """
        try:
            raw = json.loads(self._runtime_selection_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("启动路径记录不是对象")
            config_str = str(raw.get("config_path", ""))
            data_str = str(raw.get("data_dir", ""))
            raw_profile = raw.get("profile")
            if isinstance(raw_profile, str) and raw_profile in {p.value for p in RuntimeProfile}:
                profile = RuntimeProfile(raw_profile)
            else:
                profile = detect_runtime_profile(Path(config_str) if config_str.strip() else None)
            config = Path(config_str) if config_str.strip() else None
            if profile is RuntimeProfile.CUSTOM:
                if config is None or not config.is_file():
                    profile = self._default_runtime_profile()
                    config = preset_config_path(profile)
            else:
                config = preset_config_path(profile)
            if config is not None and not config.is_file():
                config = None
            data = Path(data_str) if data_str.strip() else None
            if data is None or not data.is_dir():
                data = self._effective.data_dir
            return {
                "profile": profile.value,
                "config_path": "" if config is None else str(config),
                "data_dir": str(data),
            }
        except (OSError, ValueError, TypeError):
            profile = self._default_runtime_profile()
            preset = preset_config_path(profile)
            return {
                "profile": profile.value,
                "config_path": str(preset) if preset is not None and preset.is_file() else "",
                "data_dir": str(self._effective.data_dir),
            }

    def runtime_selection_is_saved(self, selection: Mapping[str, str]) -> bool:
        """判断路径是否已明确保存，区别于运行配置提供的临时默认值。"""
        try:
            raw = json.loads(self._runtime_selection_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return False
        if not isinstance(raw, dict):
            return False
        keys = ("profile", "config_path", "data_dir")
        return {key: str(raw.get(key, "")) for key in keys} == {
            key: str(selection.get(key, "")) for key in keys
        }

    def save_runtime_selection(
        self,
        session: Session | None,
        *,
        profile: str | None = None,
        config_path: str = "",
        data_dir: str = "",
    ) -> None:
        """校验并保存下次启动路径，不触碰现有数据。"""
        user = self._auth.authorize(session, Permission.INSTRUMENT_CONFIGURE)
        if self._engine.active_experiment_id is not None:
            raise ServiceError("试验运行中不能切换配置或数据目录", ServiceErrorCode.SETTINGS_BUSY)
        problems: list[str] = []
        try:
            if profile is None:
                inferred_input = (
                    Path(config_path).expanduser().resolve() if config_path.strip() else None
                )
                prof = detect_runtime_profile(inferred_input)
            else:
                prof = RuntimeProfile(profile)
            if prof is RuntimeProfile.CUSTOM:
                config = Path(config_path).expanduser().resolve() if config_path.strip() else None
            else:
                config = (
                    Path(config_path).expanduser().resolve()
                    if config_path.strip()
                    else preset_config_path(prof)
                )
            root = (
                Path(data_dir).expanduser().resolve()
                if data_dir.strip()
                else self._effective.data_dir
            )
            root = validate_packaged_data_dir(root)
        except (OSError, RuntimeError, ValueError) as error:
            raise ServiceError(
                f"启动路径无效：{error}", ServiceErrorCode.SETTINGS_INVALID
            ) from error
        if prof is RuntimeProfile.CUSTOM and config is None:
            problems.append("自定义模式必须选择配置文件")
        elif config is not None and not config.is_file():
            problems.append("配置文件不存在或不是文件")
        if not root.exists() or not root.is_dir():
            problems.append("数据目录必须是已存在的文件夹")
        else:
            try:
                with tempfile.NamedTemporaryFile(
                    prefix=".gelinspect-check-", dir=root, delete=True
                ):
                    pass
            except OSError:
                problems.append("数据目录不可写，请检查文件夹权限")
        if config is not None and config.is_file():
            try:
                load_config(config)
            except ConfigError as error:
                problems.append(str(error))
        elif prof is not RuntimeProfile.CUSTOM and config is None:
            try:
                load_config(None)
            except ConfigError as error:
                problems.append(str(error))
        if problems:
            raise ServiceError("；".join(problems), ServiceErrorCode.SETTINGS_INVALID)
        values = {
            "profile": prof.value,
            "config_path": str(config or ""),
            "data_dir": str(root),
        }
        try:
            self._runtime_selection_path.parent.mkdir(parents=True, exist_ok=True)
            old = (
                self._runtime_selection_path.read_bytes()
                if self._runtime_selection_path.exists()
                else None
            )
        except OSError as error:
            raise ServiceError(
                f"无法读取启动路径记录：{error}", ServiceErrorCode.SETTINGS_SAVE_FAILED
            ) from error
        try:
            self._write_runtime_selection(values)
            with self._storage.unit_of_work() as uow:
                config_label = values["config_path"] or "默认"
                uow.audit.append(
                    AuditEvent(
                        occurred_at=self._clock(),
                        actor=user.username,
                        actor_role=user.role,
                        action=AuditAction.SETTINGS_CHANGED,
                        detail=(
                            f"修改启动配置路径：模式={prof.value}；"
                            f"配置文件={config_label}；数据目录={values['data_dir']}"
                        ),
                    )
                )
        except BaseException as error:
            try:
                if old is None:
                    self._runtime_selection_path.unlink(missing_ok=True)
                else:
                    self._atomic_write(self._runtime_selection_path, old)
            except OSError:
                _log.exception("恢复启动路径记录失败：%s", self._runtime_selection_path)
            if isinstance(error, OSError):
                raise ServiceError(
                    f"无法保存启动路径记录：{error}",
                    ServiceErrorCode.SETTINGS_SAVE_FAILED,
                ) from error
            raise

    def _write_runtime_selection(self, values: Mapping[str, str]) -> None:
        self._atomic_write(
            self._runtime_selection_path,
            (json.dumps(values, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )

    @staticmethod
    def _atomic_write(path: Path, content: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    # ------------------------------------------------------------------ 查看

    @property
    def settings_path(self) -> Path:
        """用户配置文件的路径。"""
        return self._path

    @property
    def retention_days(self) -> int | None:
        """当前生效的数据保留期限。"""
        return self._effective.retention_days

    @property
    def idle_lock_minutes(self) -> float:
        """当前生效的自动锁屏空闲时间（分钟，0 表示关闭）。"""
        return self._effective.security.idle_lock_minutes

    def current(self, session: Session | None) -> SettingsView:
        """当前生效的设置、默认值和后端信息。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限（所有角色）。

        Returns:
            设置页内容。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.SETTINGS_VIEW)
        return SettingsView(
            settings=settings_of(self._effective),
            defaults=settings_of(self._base),
            backend=self.backend_info(),
            running_experiment=self._engine.active_experiment_id,
        )

    def backend_info(self) -> BackendInfo:
        """算法、设备和视频后端的信息；模型和配置版本取自最近一次分析的记录。

        Returns:
            后端信息。
        """
        config = self._effective
        versions = self._storage.experiments.latest_analyzer_versions()
        return BackendInfo(
            analysis_backend=config.analysis.backend,
            analysis_config_path=(
                None if config.analysis.config_path is None else str(config.analysis.config_path)
            ),
            model_version=None if versions is None else versions[0],
            config_version=None if versions is None else versions[1] or None,
            device_backend=config.device.backend,
            video_source=config.video.source,
        )

    def validate(self, session: Session | None, draft: SettingsDraft) -> list[SettingsProblem]:
        """校验输入框的内容，不保存。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            draft: 输入框内容。

        Returns:
            不合法的项；空表示都合法。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.SETTINGS_VIEW)
        return parse_draft(draft, current=self._current_draft())[1]

    def _current_draft(self) -> SettingsDraft:
        return SettingsDraft.from_settings(settings_of(self._effective))

    # ------------------------------------------------------------------ 保存

    def save(self, session: Session | None, draft: SettingsDraft) -> SaveResult:
        """校验并保存设置，立即对之后的试验生效。

        Args:
            session: 调用者的会话，需要 ``instrument_configure`` 权限。
            draft: 输入框内容。

        Returns:
            保存的结果；没有任何改动时 ``changed`` 为空，什么都不写。

        Raises:
            PermissionDeniedError: 没有权限。
            SettingsError: 有设置项不合法。
            ServiceError: 试验进行中不能改影响运行的项（``SETTINGS_BUSY``），或写文件失败
                （``SETTINGS_SAVE_FAILED``，已撤销）。
            StorageBusyError: 数据库忙，审计没有写入，设置已撤销，可重试。
        """
        user = self._auth.authorize(session, Permission.INSTRUMENT_CONFIGURE)
        new, problems = parse_draft(draft, current=self._current_draft())
        if new is None:
            raise SettingsError(problems)
        with self._lock:
            old = settings_of(self._effective)
            changed = tuple(n for n in FIELD_NAMES if getattr(old, n) != getattr(new, n))
            if "copyright_holder" in changed:
                self._auth.authorize(session, Permission.COMPANY_CONFIGURE)
            if not changed:
                return SaveResult(old, ())
            running = self._engine.active_experiment_id
            if running is not None:
                raise ServiceError(
                    f"试验 {running} 正在运行，现在不能修改系统设置",
                    ServiceErrorCode.SETTINGS_BUSY,
                    id=running,
                )
            new_config = apply_settings(self._base, new)
            self._commit(new_config, new)
            detail = "修改仪器设置：" + "；".join(
                f"{_FIELD_LABELS[n]} {_show(n, getattr(old, n))} → {_show(n, getattr(new, n))}"
                for n in changed
            )
            try:
                with self._storage.unit_of_work() as uow:
                    uow.audit.append(
                        AuditEvent(
                            occurred_at=self._clock(),
                            actor=user.username,
                            actor_role=user.role,
                            action=AuditAction.SETTINGS_CHANGED,
                            detail=detail,
                        )
                    )
            except BaseException:
                self._rollback(old)
                raise
            self._effective = new_config
            return SaveResult(new, changed)

    def _commit(self, new_config: AppConfig, new: InstrumentSettings) -> None:
        """运行时生效，再写文件；失败就撤销已做的部分。"""
        try:
            self._apply(new_config)
            self._auth.update_policy(
                max_attempts=new_config.security.max_login_attempts,
                password_expiry_days=new_config.security.password_expiry_days,
            )
        except (ConfigError, EngineBusyError, PipelineStateError) as error:
            code = (
                ServiceErrorCode.SETTINGS_BUSY
                if isinstance(error, EngineBusyError | PipelineStateError)
                else ServiceErrorCode.SETTINGS_SAVE_FAILED
            )
            raise ServiceError(f"设置没有生效：{error}", code, reason=str(error)) from error
        try:
            write_overrides(self._path, overrides_between(settings_of(self._base), new))
        except OSError as error:
            self._apply_quietly(self._effective)
            raise ServiceError(
                f"无法写入用户设置文件 {self._path}：{error}",
                ServiceErrorCode.SETTINGS_SAVE_FAILED,
                reason=str(error),
            ) from error

    def _rollback(self, old: InstrumentSettings) -> None:
        """审计没写进去：撤销运行时设置和文件。"""
        self._apply_quietly(self._effective)
        try:
            write_overrides(self._path, overrides_between(settings_of(self._base), old))
        except OSError:
            _log.exception("撤销用户设置文件失败：%s", self._path)

    def _apply_quietly(self, config: AppConfig) -> None:
        try:
            self._apply(config)
            self._auth.update_policy(
                max_attempts=config.security.max_login_attempts,
                password_expiry_days=config.security.password_expiry_days,
            )
        except (ConfigError, EngineBusyError, PipelineStateError):
            _log.exception("撤销运行时设置失败")

    # ------------------------------------------------------------------ 预览视频输入

    def preview_video(
        self,
        session: Session | None,
        kind: VideoInput | None = None,
        path: str | None = None,
        *,
        exposure_auto: str | None = None,
        exposure_us: str | None = None,
    ) -> VideoProbe:
        """读取当前配置视频源的第一帧和参数，用于设置页预览。应放在后台线程调用。

        不带曝光参数覆盖时预览当前生效的视频源（``settings_view``）；指定曝光参数覆盖需要
        ``instrument_configure``。旧版传入的 ``kind``/``path`` 参数会被忽略。预览不改变任何设置，
        也不影响运行中的试验。

        Args:
            session: 调用者的会话。
            kind: 保留兼容性，已忽略。
            path: 保留兼容性，已忽略。
            exposure_auto: 可选预览曝光模式覆盖。
            exposure_us: 可选预览曝光时间覆盖（微秒字符串）。

        Returns:
            第一帧和参数。

        Raises:
            PermissionDeniedError: 没有权限。
            SettingsError: 曝光参数不合法。
            ServiceError: 打不开或读不到画面（``SETTINGS_PREVIEW_FAILED``）。
        """
        del kind, path
        has_override = exposure_auto is not None or exposure_us is not None
        if not has_override:
            self._auth.authorize(session, Permission.SETTINGS_VIEW)
            if self._live_probe is not None:
                live = self._live_probe()
                if live is not None:
                    return live
            video = self._effective.video
            config = VideoConfig(
                device=video.device,
                width=video.width,
                height=video.height,
                fps=video.fps,
                exposure_auto=video.exposure_auto,
                exposure_us=video.exposure_us,
            )
            return self._probe(video.source, video.options, config)

        self._auth.authorize(session, Permission.INSTRUMENT_CONFIGURE)
        video = self._effective.video
        exp_problems: list[SettingsProblem] = []
        mode_str, us_val = parse_camera_exposure(
            "" if exposure_auto is None else exposure_auto,
            "" if exposure_us is None else exposure_us,
            exp_problems,
        )
        if exp_problems:
            raise SettingsError(exp_problems)
        resolved_auto = cast(ExposureAutoMode, mode_str) if mode_str else None
        resolved_us = us_val
        if self._live_probe is not None:
            live = self._live_probe()
            if live is not None:
                if (
                    resolved_auto == self._effective.video.exposure_auto
                    and resolved_us == self._effective.video.exposure_us
                ):
                    return live
                raise ServiceError(
                    "视频采集运行中，请先停止实验后再预览新的曝光参数",
                    ServiceErrorCode.SETTINGS_BUSY,
                )
        config = VideoConfig(
            device=video.device,
            width=video.width,
            height=video.height,
            fps=video.fps,
            exposure_auto=resolved_auto,
            exposure_us=resolved_us,
        )
        return self._probe(video.source, video.options, config)

    def start_live_preview(
        self,
        session: Session | None,
        *,
        on_probe: Callable[[VideoProbe], None],
        on_error: Callable[[Exception], None],
        on_exposure_error: Callable[[Exception], None],
        exposure_auto: str | None = None,
        exposure_us: str | None = None,
    ) -> LivePreviewSession | None:
        """启动设置页的自动实时预览会话。

        防冲突保护：若实验正在运行或主视频管线已占用相机，绝不二次打开相机句柄，
        而是直接复用只读 ``live_probe`` 帧并返回 None。
        """
        has_override = exposure_auto is not None or exposure_us is not None
        if has_override:
            self._auth.authorize(session, Permission.INSTRUMENT_CONFIGURE)
        else:
            self._auth.authorize(session, Permission.SETTINGS_VIEW)

        if self._engine.active_experiment_id is not None:
            if self._live_probe is not None:
                live = self._live_probe()
                if live is not None:
                    on_probe(live)
            return None

        if self._live_probe is not None:
            live = self._live_probe()
            if live is not None:
                on_probe(live)
                return None

        video = self._effective.video
        resolved_auto = video.exposure_auto
        resolved_us = video.exposure_us
        if has_override:
            exp_problems: list[SettingsProblem] = []
            mode_str, us_val = parse_camera_exposure(
                "" if exposure_auto is None else exposure_auto,
                "" if exposure_us is None else exposure_us,
                exp_problems,
            )
            if exp_problems:
                raise SettingsError(exp_problems)
            resolved_auto = cast(ExposureAutoMode, mode_str) if mode_str else None
            resolved_us = us_val

        config = VideoConfig(
            device=video.device,
            width=video.width,
            height=video.height,
            fps=video.fps,
            exposure_auto=resolved_auto,
            exposure_us=resolved_us,
        )
        safe = {k: v for k, v in video.options.items() if k != "loop"}
        return LivePreviewSession(
            create_source=lambda: self._source_factory(video.source, safe),
            initial_config=config,
            is_experiment_running=lambda: self._engine.active_experiment_id is not None,
            on_probe=on_probe,
            on_error=on_error,
            on_exposure_error=on_exposure_error,
        )

    def _create_source(self, spec: str, options: Mapping[str, Any]) -> VideoSource:
        """创建预览用的视频源：尽快读完（不按帧率限速）；不认这个选项的视频源按原样创建。"""
        try:
            return self._source_factory(spec, {**options, "realtime": False})
        except VideoError:
            return self._source_factory(spec, options)

    def _probe(self, spec: str, options: Mapping[str, Any], config: VideoConfig) -> VideoProbe:
        safe = {k: v for k, v in options.items() if k != "loop"}
        try:
            source = self._create_source(spec, safe)
        except VideoError as error:
            raise ServiceError(
                f"无法创建视频源：{error}",
                ServiceErrorCode.SETTINGS_PREVIEW_FAILED,
                reason=str(error),
            ) from error
        try:
            info = source.open(config)
            frame: NDArray[np.uint8] | None = None
            for _ in range(10):
                got = source.read()
                if got is not None:
                    frame = got.image
                    break
        except VideoError as error:
            raise ServiceError(
                f"无法读取视频输入：{error}",
                ServiceErrorCode.SETTINGS_PREVIEW_FAILED,
                reason=str(error),
            ) from error
        finally:
            source.close()
        return VideoProbe(
            width=info.width,
            height=info.height,
            fps=info.fps,
            frame_count=info.frame_count,
            description=info.description,
            frame=None if frame is None else _shrink(frame),
        )
