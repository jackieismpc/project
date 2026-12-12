"""数据库媒体路径：相对数据目录保存，读取时恢复为本机路径。

入库路径一律优先存成**相对数据目录的 POSIX 路径**：软件连同 ``data/`` 整体搬走
（换机器、换盘符、换用户目录）后仍然可用。只有数据目录之外的文件（例如用户自己指定
的外部录像）才保留原样的绝对路径。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

FEATURE_PATH_KEYS = ("mask_path", "vis_path", "result_json_path")
"""单管特征里直接存路径的键。"""

FEATURE_MAPPING_KEYS = ("crop_paths", "tube_mask_paths")
"""单管特征里存“帧 → 路径”映射的键，值是 JSON 文本或字典。"""

_MEDIA_ROOTS = ("images", "videos")
"""媒体路径里可以按试验目录重新定位的一级目录。"""


class MediaPaths:
    """在存储路径和运行时路径之间转换，兼容旧版绝对地址。"""

    def __init__(self, root: Path | None) -> None:
        """设置数据根目录；None 保持原始路径行为。"""
        self.root = root.resolve() if root is not None else None

    def store(self, value: str) -> str:
        """仅将数据目录内的文件改为相对路径，保留外部文件地址。"""
        if self.root is None:
            return value
        path = Path(value)
        if not path.is_absolute():
            return value.replace("\\", "/")
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return value

    def load(self, value: str, experiment_id: str) -> str:
        """旧绝对路径失效时，按实验目录定位随数据一起迁移的媒体。"""
        if self.root is None:
            return value
        normalized = value.replace("\\", "/")
        path = PurePosixPath(normalized)
        absolute = path.is_absolute() or PureWindowsPath(value).is_absolute()
        if not absolute:
            candidate = (self.root / normalized).resolve()
            if not candidate.is_relative_to(self.root):
                raise ValueError("媒体相对路径超出数据目录")
            return str(candidate)
        # 不按文件名搜索，避免误关联其他实验或外部原文件。
        if not Path(value).is_file():
            relocated = self._relocate(normalized, experiment_id)
            if relocated is not None:
                return str(relocated)
        return value

    def to_relative(self, value: str, experiment_id: str) -> str:
        """把路径改写成相对数据目录的形式，可重复执行。

        数据目录内的路径取最短形式；从别的机器搬过来的绝对路径按
        ``images|videos/<试验标识>/...`` 尾段重挂到本机数据目录。

        Args:
            value: 入库或待入库的路径。
            experiment_id: 路径所属的试验。

        Returns:
            相对路径；数据目录之外、也定位不到的文件保持原样。
        """
        stored = self.store(value)
        if stored != value or not Path(value).is_absolute():
            return stored
        if self.root is None:
            return value
        relocated = self._relocate(value.replace("\\", "/"), experiment_id)
        if relocated is None:
            return value
        return relocated.relative_to(self.root).as_posix()

    def normalize_features(
        self, features: Mapping[str, Any], experiment_id: str
    ) -> dict[str, Any]:
        """把单管特征里的媒体路径改成本机数据目录下的相对路径（幂等）。

        Args:
            features: 单管特征字典，``extra`` 里可能还有一份同样的路径。
            experiment_id: 路径所属的试验。

        Returns:
            新的特征字典，路径已是相对路径；数据目录之外的文件保持原样。
        """
        normalized: dict[str, Any] = dict(features)
        if self.root is None:
            return normalized
        extra = normalized.get("extra")
        if isinstance(extra, dict):
            extra = dict(extra)
            normalized["extra"] = extra
        for holder in (normalized, extra):
            if not isinstance(holder, dict):
                continue
            for key in FEATURE_PATH_KEYS:
                value = holder.get(key)
                if isinstance(value, str) and value:
                    holder[key] = self.to_relative(value, experiment_id)
            for key in FEATURE_MAPPING_KEYS:
                value = holder.get(key)
                mapping = value
                if isinstance(value, str) and value:
                    try:
                        mapping = json.loads(value)
                    except json.JSONDecodeError:
                        continue
                if not isinstance(mapping, dict):
                    continue
                holder[key] = json.dumps(
                    {
                        name: self.to_relative(item, experiment_id)
                        if isinstance(item, str) and item
                        else item
                        for name, item in mapping.items()
                    },
                    ensure_ascii=False,
                )
        return normalized

    def _relocate(self, normalized: str, experiment_id: str) -> Path | None:
        """按 ``images|videos/<试验标识>/...`` 尾段把旧机器路径挂到本机数据目录。"""
        if self.root is None:
            return None
        parts = PurePosixPath(normalized).parts
        for index in range(len(parts) - 1):
            if parts[index] in _MEDIA_ROOTS and parts[index + 1] == experiment_id:
                candidate = self.root.joinpath(*parts[index:]).resolve()
                if candidate.is_relative_to(self.root) and candidate.is_file():
                    return candidate
                return None
        return None
