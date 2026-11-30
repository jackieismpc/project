"""中值滤波自动翻转检测器（``flip_detector``）单元测试。"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from gelinspect.interfaces.video import VideoFrame
from gelinspect.services.video.config import FlipDetectConfig
from gelinspect.services.video.flip_detector import (
    FlipPhase,
    OnlineFlipDetector,
    detect_flip_offline,
    median_filter_1d,
    preprocess_roi_gray,
)

FLIP_DETECTOR_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "gelinspect"
    / "services"
    / "video"
    / "flip_detector.py"
)


def _make_backlit_sequence(
    *,
    fps: float = 15.0,
    pre_s: float = 2.0,
    flip_s: float = 1.2,
    post_s: float = 3.0,
    flicker_every: int = 7,
    include_flip: bool = True,
    vibration_at: int | None = None,
) -> list[VideoFrame]:
    """构造带高频背光频闪（1~2 帧窄尖峰）和宽峰翻转动作的合成序列。"""
    base = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    n_pre = int(round(pre_s * fps))
    n_flip = int(round(flip_s * fps))
    n_post = int(round(post_s * fps))
    total = n_pre + n_flip + n_post

    frames: list[VideoFrame] = []
    h, w = 180, 320
    for idx in range(total):
        img = np.full((h, w, 3), 22, dtype=np.uint8)
        # 背光灯箱中心区域
        img[25:155, 40:280] = 210
        # 8 支竖直试管
        for tube_i in range(8):
            x0 = 55 + tube_i * 27
            img[40:140, x0 : x0 + 12] = 90

        if include_flip and n_pre <= idx < n_pre + n_flip:
            # 翻转过程中：整排大面积扫动，产生高幅持续帧差
            phase = idx - n_pre
            shift_y = int(45 * np.sin(np.pi * phase / max(1, n_flip)))
            offset_x = (phase % 3 - 1) * 14
            img[30 + shift_y : 145 + shift_y, 35 + offset_x : 285 + offset_x] = (
                40 if phase % 2 == 0 else 185
            )
        elif include_flip and idx >= n_pre + n_flip:
            # 翻转到位后：稳定但试管位置与翻转前略不同（倒立）
            for tube_i in range(8):
                x0 = 55 + tube_i * 27
                img[35:135, x0 : x0 + 12] = 110

        # 轻微振动误触测试（单帧小扰动）
        if vibration_at is not None and idx == vibration_at:
            img[45:125, 60:260] = 150

        # 高频背光频闪（单帧整体亮度跳变，模拟现实窄尖峰干扰）
        if flicker_every > 0 and idx % flicker_every == 3 and idx != 0:
            img = np.clip(img.astype(np.int16) + 55, 0, 255).astype(np.uint8)

        frames.append(
            VideoFrame(
                image=img,
                captured_at=base + timedelta(seconds=idx / fps),
                monotonic_s=idx / fps,
                sequence=idx,
            )
        )
    return frames


def test_flip_detector_uses_strictly_median_filtering_only() -> None:
    """AST 检查：绝不使用均值滤波或高斯滤波。"""
    source = FLIP_DETECTOR_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"blur", "GaussianBlur", "boxFilter", "uniform_filter", "gaussian_filter"}
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            called.add(node.attr)
        elif isinstance(node, ast.Name):
            called.add(node.id)
    assert not (called & forbidden), f"发现禁用滤波器：{called & forbidden}"


def test_median_filter_1d_suppresses_flicker_spikes() -> None:
    raw = np.zeros(45, dtype=np.float32)
    # 频闪窄尖峰
    raw[5] = 28.0
    raw[12] = 30.0
    # 宽峰翻转动作（持续 12 帧）
    raw[20:32] = 18.0
    smoothed = median_filter_1d(raw, 9)
    assert float(smoothed[:15].max()) == pytest.approx(0.0)
    assert float(smoothed[22:30].min()) >= 15.0


def test_detect_flip_offline_ignores_static_flicker_and_finds_real_flip() -> None:
    cfg = FlipDetectConfig(median_window_sec=0.8, min_peak_delta=2.0)

    static_frames = _make_backlit_sequence(include_flip=False, flicker_every=5)
    static_grays = [preprocess_roi_gray(f.image, cfg) for f in static_frames]
    static_trace = detect_flip_offline(static_grays, 15.0, cfg)
    assert static_trace.motion_segment is None
    assert static_trace.t0_index is None

    flip_frames = _make_backlit_sequence(pre_s=2.0, flip_s=1.2, post_s=3.0, flicker_every=6)
    flip_grays = [preprocess_roi_gray(f.image, cfg) for f in flip_frames]
    trace = detect_flip_offline(flip_grays, 15.0, cfg, frames_per_side=3, after_span_s=2.0)
    assert trace.motion_segment is not None
    assert trace.t0_index is not None and trace.t2_index is not None
    assert len(trace.pre_indices) == 3
    assert max(trace.pre_indices) < trace.motion_segment[0]
    assert (
        trace.motion_segment[1] <= trace.t0_index <= trace.motion_segment[1] + cfg.refine_t0_frames
    )
    assert trace.t2_index - trace.t0_index == 30


@pytest.mark.parametrize("flip_s", [0.8, 2.2])
def test_online_flip_detector_handles_variable_flip_durations(flip_s: float) -> None:
    fps = 15.0
    cfg = FlipDetectConfig(
        median_window_sec=0.6,
        baseline_sec=0.5,
        min_peak_delta=2.0,
        min_motion_sec=0.25,
    )
    frames = _make_backlit_sequence(fps=fps, pre_s=2.0, flip_s=flip_s, post_s=3.0, flicker_every=6)
    detector = OnlineFlipDetector(cfg, fps=fps, frames_per_side=3, after_span_s=2.0)
    for frame in frames:
        if detector.update(frame):
            break

    assert detector.phase is FlipPhase.DONE
    cap = detector.result()
    assert len(cap.before) == 3
    assert len(cap.after) == 3
    assert cap.before[-1].captured_at < cap.after[0].captured_at
    span = (cap.after[-1].captured_at - cap.after[0].captured_at).total_seconds()
    assert span >= 2.0 - 1e-6


def test_online_flip_detector_with_frame_offsets_and_vibration_recovery() -> None:
    fps = 15.0
    cfg = FlipDetectConfig(
        median_window_sec=0.5,
        baseline_sec=0.5,
        min_peak_delta=2.0,
        min_motion_sec=0.25,
        after_frame_offsets=(0, 5, 10),
    )
    frames = _make_backlit_sequence(
        fps=fps,
        pre_s=2.5,
        flip_s=1.0,
        post_s=2.0,
        flicker_every=0,
        vibration_at=18,
    )
    detector = OnlineFlipDetector(cfg, fps=fps, frames_per_side=3, after_span_s=2.0)
    for frame in frames:
        if detector.update(frame):
            break

    assert detector.phase is FlipPhase.DONE
    cap = detector.result()
    assert cap.after[1].sequence - cap.after[0].sequence == 5
    assert cap.after[2].sequence - cap.after[0].sequence == 10
