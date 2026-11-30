"""图像路径解析工具，用于处理不同的图片格式"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}


def read_image(path: str | Path, flags: int = cv2.IMREAD_COLOR) -> np.ndarray | None:
    """读取图像（支持含非 ASCII 字符的路径）。"""
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, flags)


def write_image(path: str | Path, image: np.ndarray) -> bool:
    """写入图像（支持含非 ASCII 字符的路径）。"""
    target = Path(path)
    ext = target.suffix or ".png"
    ok, encoded = cv2.imencode(ext, image)
    if not ok:
        return False
    try:
        target.write_bytes(encoded.tobytes())
    except OSError:
        return False
    return True


def resolve_frame_path(sample_dir: str | Path, frame_stem: str) -> Path:
    """查找样本目录中的指定帧，支持大小写不敏感的 jpg/jpeg/png 扩展名。"""
    sample_dir = Path(sample_dir)
    matches = sorted(
        path
        for path in sample_dir.iterdir()
        if path.is_file()
        and path.stem.casefold() == frame_stem.casefold()
        and path.suffix.casefold() in _IMAGE_SUFFIXES
    )
    if not matches:
        raise FileNotFoundError(
            f"样本缺少必需图像：{sample_dir / frame_stem} "
            "(支持 .jpg、.jpeg、.png)"
        )
    if len(matches) > 1:
        raise ValueError(f"样本帧存在多个图像文件，无法确定使用哪一个：{matches}")
    return matches[0]
