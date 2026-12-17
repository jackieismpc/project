"""磁盘可用空间预检与崩溃残留临时文件清理。

工业级长期运行约束：
- 剩余磁盘空间 < 100 MB：阻止启动新实验与关键写入，避免孵育后写盘失败导致整批样本报废；
- 剩余磁盘空间 < 500 MB：触发低空间预警日志与前端提示；
- 启动时清理遗留超过 24 小时的 ``*.part`` / ``*.part.mp4`` 崩溃残留文件。
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from gelinspect.services.errors import ServiceError, ServiceErrorCode

MIN_FREE_BLOCK_BYTES = 100 * 1024 * 1024
"""阻断启动新实验与关键写入的最低磁盘可用空间（100 MB）。"""

MIN_FREE_WARN_BYTES = 500 * 1024 * 1024
"""低磁盘空间预警阈值（500 MB）。"""

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DiskSpaceStatus:
    """磁盘可用空间检查结果。"""

    free_bytes: int
    total_bytes: int
    blocked: bool
    warning: bool

    @property
    def free_mb(self) -> float:
        """剩余可用空间（MB）。"""
        return self.free_bytes / (1024 * 1024)


def _existing_anchor(path: Path) -> Path:
    current = path.resolve()
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def check_disk_space(
    path: Path,
    *,
    block_bytes: int = MIN_FREE_BLOCK_BYTES,
    warn_bytes: int = MIN_FREE_WARN_BYTES,
) -> DiskSpaceStatus | None:
    """检查目标路径所在磁盘的可用空间，系统调用异常时返回 None。"""
    try:
        usage = shutil.disk_usage(_existing_anchor(path))
    except OSError:
        _log.debug("无法读取磁盘空间信息 path=%s", path, exc_info=True)
        return None
    return DiskSpaceStatus(
        free_bytes=usage.free,
        total_bytes=usage.total,
        blocked=usage.free < block_bytes,
        warning=usage.free < warn_bytes,
    )


def ensure_disk_space(
    path: Path,
    *,
    block_bytes: int = MIN_FREE_BLOCK_BYTES,
    warn_bytes: int = MIN_FREE_WARN_BYTES,
) -> DiskSpaceStatus | None:
    """校验磁盘可用空间；低于阻断阈值时抛出 ``ServiceError(DISK_SPACE_LOW)``。"""
    status = check_disk_space(path, block_bytes=block_bytes, warn_bytes=warn_bytes)
    if status is None:
        return None
    if status.blocked:
        _log.error(
            "磁盘可用空间不足（剩余 %.1f MB，低于 %.0f MB 阻断阈值），已阻止写入",
            status.free_mb,
            block_bytes / (1024 * 1024),
        )
        raise ServiceError(
            "磁盘可用空间不足（低于 100 MB），请先清理磁盘空间后再继续操作",
            ServiceErrorCode.DISK_SPACE_LOW,
        )
    if status.warning:
        _log.warning(
            "磁盘可用空间偏低（剩余 %.1f MB，低于 %.0f MB 预警阈值），请尽快清理磁盘",
            status.free_mb,
            warn_bytes / (1024 * 1024),
        )
    return status


def cleanup_orphan_temp_files(data_dir: Path, *, max_age_hours: float = 24.0) -> int:
    """清理数据目录中超过指定时长的崩溃残留 ``*.part`` / ``*.part.mp4`` 临时文件。"""
    if not data_dir.is_dir():
        return 0
    cutoff = time.time() - max_age_hours * 3600.0
    removed = 0
    for pattern in ("*.part", "*.part.mp4"):
        try:
            candidates = list(data_dir.rglob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
                if candidate.stat().st_mtime > cutoff:
                    continue
                candidate.unlink(missing_ok=True)
                removed += 1
            except OSError:
                _log.debug("清理残留临时文件失败 path=%s", candidate, exc_info=True)
    if removed:
        _log.info("启动清理：已移除 %d 个超过 %.0f 小时的残留临时文件", removed, max_age_hours)
    return removed
