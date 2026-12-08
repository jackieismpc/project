"""测试用“测试员”电子签名图片生成与预置辅助函数。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np

from gelinspect.infrastructure.db.database import Database
from gelinspect.services.signature_image import normalize_signature_image


def make_test_signature_png(label: str = "测试员", *, width: int = 320, height: int = 120) -> bytes:
    """生成带手写风格笔迹的“测试员”电子签名测试 PNG 字节流。"""
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    cv2.putText(
        canvas,
        "Tester",
        (28, height // 2 + 10),
        cv2.FONT_HERSHEY_SCRIPT_COMPLEX,
        1.5,
        (20, 24, 32),
        2,
        cv2.LINE_AA,
    )
    cv2.line(canvas, (24, height - 24), (width - 24, height - 30), (30, 60, 120), 2, cv2.LINE_AA)
    ok, encoded = cv2.imencode(".png", canvas)
    assert ok
    _ = label
    return bytes(encoded.tobytes())


def provision_test_signature(
    database: Database,
    data_dir: Path,
    username: str = "analyst",
    *,
    label: str = "测试员",
) -> str:
    """为指定测试用户生成并绑定“测试员”电子签名图片。"""
    user = database.users.get_by_username(username)
    assert user is not None
    png_bytes, sha256 = normalize_signature_image(make_test_signature_png(label))
    rel_path = f"signatures/{sha256}.png"
    target = data_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(png_bytes)
    database.users.update_signature(
        user.user_id,
        path=rel_path,
        sha256=sha256,
        updated_at=datetime.now(UTC),
    )
    return sha256
