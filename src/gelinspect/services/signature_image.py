"""个人电子签名图片归一化处理：裁切留白、去白底、等比居中输出标准透明 PNG。"""

from __future__ import annotations

import hashlib

import cv2
import numpy as np
from numpy.typing import NDArray

from gelinspect.services.errors import ServiceError, ServiceErrorCode

SIGNATURE_CANVAS_WIDTH = 480
"""归一化后的电子签名画布宽度（像素，3:1 横版比例）。"""
SIGNATURE_CANVAS_HEIGHT = 160
"""归一化后的电子签名画布高度（像素）。"""
SIGNATURE_PADDING_PX = 12
"""归一化画布四周留白（像素）。"""
MAX_SIGNATURE_BYTES = 5 * 1024 * 1024
"""允许导入的最大原始签名文件体积（5 MiB）。"""
MAX_SIGNATURE_DIM = 8192
"""允许解码的单边最大像素尺寸（防解压炸弹）。"""
MAX_SIGNATURE_PIXELS = 40_000_000
"""允许解码的最大总像素数（防解压炸弹）。"""


def normalize_signature_image(raw_bytes: bytes) -> tuple[bytes, str]:
    """校验并归一化电子签名图片为标准尺寸（480×160）的透明 PNG。

    支持 PNG、JPG、BMP、WebP 等常见格式：
    - 对不透明白底图片自动柔化去除近白背景，保留清晰笔迹；
    - 拒绝空白或几乎无有效笔迹的图片；
    - 自动裁切外围留白并等比缩放居中，确保不同来源的图片在报告中占据一致的版式尺寸。

    Args:
        raw_bytes: 原始图片字节流。

    Returns:
        ``(归一化透明 PNG 字节, 64 位小写 SHA-256)``。

    Raises:
        ServiceError: 文件过大、格式无法解码或图片为空白。
    """
    if not raw_bytes:
        raise ServiceError("签名图片内容为空", ServiceErrorCode.INVALID_INPUT)
    if len(raw_bytes) > MAX_SIGNATURE_BYTES:
        raise ServiceError("签名图片文件过大（上限 5 MB）", ServiceErrorCode.INVALID_INPUT)
    buffer = np.frombuffer(raw_bytes, dtype=np.uint8)
    decoded = cv2.imdecode(buffer, cv2.IMREAD_UNCHANGED)
    if decoded is None or decoded.size == 0:
        raise ServiceError(
            "无法识别签名图片格式，请选择有效的 PNG/JPG/BMP/WebP 图片",
            ServiceErrorCode.INVALID_INPUT,
        )

    height, width = decoded.shape[:2]
    if (
        height > MAX_SIGNATURE_DIM
        or width > MAX_SIGNATURE_DIM
        or height * width > MAX_SIGNATURE_PIXELS
    ):
        raise ServiceError(
            "签名图片像素尺寸过大，请缩小后重新导入",
            ServiceErrorCode.INVALID_INPUT,
        )
    if decoded.dtype == np.uint16:
        decoded_u8 = (decoded.astype(np.uint16) >> 8).astype(np.uint8)
    else:
        decoded_u8 = np.asarray(decoded, dtype=np.uint8)
    bgra = _to_transparent_bgra(decoded_u8)
    alpha = bgra[:, :, 3]
    ys, xs = np.where(alpha > 20)
    if len(xs) < 10 or len(ys) < 10:
        raise ServiceError(
            "未检测到有效签名笔迹，请重新绘制或选择清晰的签名图片",
            ServiceErrorCode.INVALID_INPUT,
        )

    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    cropped = bgra[y0:y1, x0:x1]

    avail_w = SIGNATURE_CANVAS_WIDTH - 2 * SIGNATURE_PADDING_PX
    avail_h = SIGNATURE_CANVAS_HEIGHT - 2 * SIGNATURE_PADDING_PX
    crop_h, crop_w = cropped.shape[:2]
    scale = min(avail_w / crop_w, avail_h / crop_h)
    target_w = max(1, min(avail_w, round(crop_w * scale)))
    target_h = max(1, min(avail_h, round(crop_h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    resized = cv2.resize(cropped, (target_w, target_h), interpolation=interp)

    canvas = np.zeros((SIGNATURE_CANVAS_HEIGHT, SIGNATURE_CANVAS_WIDTH, 4), dtype=np.uint8)
    offset_x = (SIGNATURE_CANVAS_WIDTH - target_w) // 2
    offset_y = (SIGNATURE_CANVAS_HEIGHT - target_h) // 2
    canvas[offset_y : offset_y + target_h, offset_x : offset_x + target_w] = resized

    ok, encoded = cv2.imencode(".png", canvas)
    if not ok:
        raise ServiceError("签名图片编码失败", ServiceErrorCode.INVALID_INPUT)
    png_bytes = bytes(encoded.tobytes())
    return png_bytes, hashlib.sha256(png_bytes).hexdigest()


def _to_transparent_bgra(image: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """将灰度、BGR 或 BGRA 图片统一转为透明底 BGRA。"""
    if image.ndim == 2:
        bgr = np.asarray(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR), dtype=np.uint8)
        return _strip_white_background(bgr)
    channels = image.shape[2]
    if channels == 3:
        return _strip_white_background(image)
    if channels == 4:
        alpha = image[:, :, 3]
        if int(alpha.min()) >= 250:
            return _strip_white_background(image[:, :, :3])
        return image.copy()
    raise ServiceError("不支持的图片通道数", ServiceErrorCode.INVALID_INPUT)


def _strip_white_background(bgr: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """将近白背景柔和转为透明通道，保留深色或彩色笔迹。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    alpha = np.clip((245.0 - gray) * 4.0, 0.0, 255.0).astype(np.uint8)
    bgra = np.empty((bgr.shape[0], bgr.shape[1], 4), dtype=np.uint8)
    bgra[:, :, :3] = bgr
    bgra[:, :, 3] = alpha
    return bgra
