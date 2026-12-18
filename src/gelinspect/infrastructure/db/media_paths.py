"""数据库媒体路径：从接口层重导出 :class:`MediaPaths`，保持原有导入路径兼容。"""

from __future__ import annotations

from gelinspect.interfaces.media_paths import (
    FEATURE_MAPPING_KEYS,
    FEATURE_PATH_KEYS,
    MediaPaths,
)

__all__ = [
    "FEATURE_MAPPING_KEYS",
    "FEATURE_PATH_KEYS",
    "MediaPaths",
]
