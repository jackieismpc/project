"""基于中心 ROI 帧差与一维滑动中值滤波的翻转动作自动检测。

复用并实时化 ``yolov8seg_tubegel/tools/debug/step1_split_videos.py`` 的抗频闪切帧算法：
- 严格只使用**中值滤波**（时域一维滑动中值滤波、可选空间 ``cv2.medianBlur``、
  中位数 + MAD 基线估计），**绝不使用均值滤波或高斯滤波**；
- 提供离线整段分析（``detect_flip_offline``）与在线流式状态机（``OnlineFlipDetector``），
  满足 12MP 实时取流下 < 1 ms/帧、零额外缓冲内存占用的要求。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

import cv2
import numpy as np
from numpy.typing import NDArray

from gelinspect.interfaces.video import VideoFrame
from gelinspect.services.video.config import FlipDetectConfig

Uint8Array = NDArray[np.uint8]
Float32Array = NDArray[np.float32]


class FlipPhase(StrEnum):
    """在线翻转检测状态机阶段。"""

    WARMUP = "warmup"
    ARMED = "armed"
    FLIPPING = "flipping"
    COLLECT_AFTER = "collect_after"
    DONE = "done"


@dataclass(frozen=True, slots=True)
class FlipDetectionTrace:
    """一次翻转检测的运动曲线与关键帧定位轨迹（用于诊断和可视化）。"""

    fps: float
    diffs: tuple[float, ...]
    smoothed: tuple[float, ...]
    baseline: float
    peak: float
    threshold: float
    motion_segment: tuple[int, int] | None
    pre_indices: tuple[int, ...]
    t0_index: int | None
    t2_index: int | None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class AutoFlipCapture:
    """自动翻转检测产出的关键帧集合。"""

    before: list[VideoFrame]
    after: list[VideoFrame]
    flip_started_at: datetime
    flip_completed_at: datetime
    trace: FlipDetectionTrace


def preprocess_roi_gray(image: Uint8Array, cfg: FlipDetectConfig) -> Uint8Array:
    """裁剪中心 ROI、转灰度、降采样并可选施加空间中值滤波（禁用均值/高斯滤波）。"""
    h, w = image.shape[:2]
    y_min, y_max, x_min, x_max = cfg.roi_crop
    y1 = max(0, min(h - 1, int(h * y_min)))
    y2 = max(y1 + 1, min(h, int(h * y_max)))
    x1 = max(0, min(w - 1, int(w * x_min)))
    x2 = max(x1 + 1, min(w, int(w * x_max)))
    roi = image[y1:y2, x1:x2]

    roi_h, roi_w = roi.shape[:2]
    if roi.ndim == 3 and roi_w > cfg.analysis_width * 2:
        target_h = max(1, round(roi_h * (cfg.analysis_width / roi_w)))
        roi_small = cv2.resize(roi, (cfg.analysis_width, target_h), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(roi_small, cv2.COLOR_BGR2GRAY)
    else:
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY) if roi.ndim == 3 else roi
        roi_h, roi_w = gray.shape[:2]
        if roi_w > cfg.analysis_width:
            target_h = max(1, round(roi_h * (cfg.analysis_width / roi_w)))
            gray = cv2.resize(gray, (cfg.analysis_width, target_h), interpolation=cv2.INTER_AREA)

    if cfg.spatial_median_ksize >= 3:
        gray = cv2.medianBlur(gray, cfg.spatial_median_ksize)
    return np.asarray(gray, dtype=np.uint8)


def frame_abs_diff(prev_gray: Uint8Array, curr_gray: Uint8Array) -> float:
    """计算两帧预处理灰度图之间的平均绝对像素差。"""
    return float(cv2.absdiff(curr_gray, prev_gray).mean())


def median_filter_1d(data: Float32Array, window: int) -> Float32Array:
    """一维滑动中值滤波（边缘填充，奇数窗口），彻底滤除高频窄尖峰频闪。"""
    if window <= 1 or len(data) < window:
        return data.copy()
    if window % 2 == 0:
        window += 1
    pad = window // 2
    padded = np.pad(data, (pad, pad), mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(padded, window)
    return np.median(windows, axis=1).astype(np.float32)


def select_stable_pre_indices(
    diffs: Sequence[float], start_idx: int, pre_window_frames: int, count: int
) -> tuple[int, ...]:
    """从动作开始前的稳定窗口内按原始帧差最小选出 ``count`` 帧（时间升序）。"""
    if start_idx <= 0 or count <= 0:
        return ()
    search_start = max(0, start_idx - max(1, pre_window_frames))
    candidates = list(range(search_start, start_idx))
    if len(candidates) < count:
        candidates = list(range(0, start_idx))
    if not candidates:
        return ()
    ranked = sorted(candidates, key=lambda idx: (diffs[idx], idx))
    chosen = sorted(ranked[:count])
    return tuple(chosen)


def _select_stable_pre_frames(
    candidates: Sequence[tuple[int, VideoFrame, float]],
    start_idx: int,
    pre_window_frames: int,
    count: int,
) -> list[VideoFrame]:
    eligible = [(idx, frame, diff) for idx, frame, diff in candidates if idx < start_idx]
    if not eligible:
        return []
    window_start = max(0, start_idx - max(1, pre_window_frames))
    in_window = [item for item in eligible if item[0] >= window_start]
    pool = in_window if len(in_window) >= count else eligible
    ranked = sorted(pool, key=lambda item: (item[2], item[0]))
    chosen = sorted(ranked[:count], key=lambda item: item[0])
    return [item[1] for item in chosen]


def detect_flip_offline(
    grays_roi: Sequence[Uint8Array],
    fps: float,
    cfg: FlipDetectConfig,
    *,
    frames_per_side: int = 3,
    after_span_s: float = 2.0,
) -> FlipDetectionTrace:
    """离线整段视频关键帧定位（兼容 ``step1_split_videos.py`` 逻辑并增加静态防误触发）。"""
    n = len(grays_roi)
    if n == 0:
        return FlipDetectionTrace(
            fps=fps,
            diffs=(),
            smoothed=(),
            baseline=0.0,
            peak=0.0,
            threshold=0.0,
            motion_segment=None,
            pre_indices=(),
            t0_index=None,
            t2_index=None,
            reason="视频为空",
        )

    diffs_arr = np.zeros(n, dtype=np.float32)
    for i in range(1, n):
        diffs_arr[i] = frame_abs_diff(grays_roi[i - 1], grays_roi[i])

    window = max(3, int(round(fps * cfg.median_window_sec)))
    if window % 2 == 0:
        window += 1
    smoothed_arr = median_filter_1d(diffs_arr, window)

    diffs_tuple = tuple(round(float(x), 4) for x in diffs_arr)
    smoothed_tuple = tuple(round(float(x), 4) for x in smoothed_arr)

    if n < 10:
        return FlipDetectionTrace(
            fps=fps,
            diffs=diffs_tuple,
            smoothed=smoothed_tuple,
            baseline=0.0,
            peak=0.0,
            threshold=0.0,
            motion_segment=None,
            pre_indices=(),
            t0_index=None,
            t2_index=None,
            reason="帧数过少，无法检测翻转动作",
        )

    baseline = float(np.percentile(smoothed_arr, 10))
    peak = float(np.percentile(smoothed_arr, 95))
    if peak - baseline < cfg.min_peak_delta:
        return FlipDetectionTrace(
            fps=fps,
            diffs=diffs_tuple,
            smoothed=smoothed_tuple,
            baseline=baseline,
            peak=peak,
            threshold=baseline,
            motion_segment=None,
            pre_indices=(),
            t0_index=None,
            t2_index=None,
            reason=(
                f"帧差峰值增量 {peak - baseline:.2f} 低于阈值 "
                f"{cfg.min_peak_delta:.2f}，未检测到翻转"
            ),
        )

    thresh = baseline + (peak - baseline) * cfg.motion_start_ratio
    active = smoothed_arr > thresh
    segments: list[tuple[int, int]] = []
    seg_start: int | None = None
    for idx, is_active in enumerate(active):
        if is_active and seg_start is None:
            seg_start = idx
        elif not is_active and seg_start is not None:
            segments.append((seg_start, idx - 1))
            seg_start = None
    if seg_start is not None:
        segments.append((seg_start, len(active) - 1))

    min_frames = max(1, int(round(cfg.min_motion_sec * fps)))
    valid_segments = [seg for seg in segments if seg[1] - seg[0] + 1 >= min_frames]
    if not valid_segments:
        return FlipDetectionTrace(
            fps=fps,
            diffs=diffs_tuple,
            smoothed=smoothed_tuple,
            baseline=baseline,
            peak=peak,
            threshold=thresh,
            motion_segment=None,
            pre_indices=(),
            t0_index=None,
            t2_index=None,
            reason="未检测到满足最短持续时长的翻转动作段",
        )

    valid_segments.sort(key=lambda seg: seg[1] - seg[0], reverse=True)
    start_idx, end_idx = valid_segments[0]

    # 粗定位 end_idx 后用原始帧差向后精定位第一个落回稳定基线的清晰帧作为 t0
    t0_idx = end_idx
    search_end = min(n - 1, end_idx + cfg.refine_t0_frames)
    for idx in range(end_idx, search_end + 1):
        if float(diffs_arr[idx]) <= thresh:
            t0_idx = idx
            break

    if cfg.after_frame_offsets is not None:
        t2_idx = min(n - 1, t0_idx + cfg.after_frame_offsets[-1])
    else:
        t2_idx = min(n - 1, t0_idx + int(round(after_span_s * fps)))

    pre_indices = select_stable_pre_indices(
        diffs_arr.tolist(), start_idx, int(round(cfg.pre_stable_sec * fps)), frames_per_side
    )
    return FlipDetectionTrace(
        fps=fps,
        diffs=diffs_tuple,
        smoothed=smoothed_tuple,
        baseline=baseline,
        peak=peak,
        threshold=thresh,
        motion_segment=(start_idx, end_idx),
        pre_indices=pre_indices,
        t0_index=t0_idx,
        t2_index=t2_idx,
    )


class OnlineFlipDetector:
    """逐帧流式自动翻转检测器（仅依赖中值滤波 + MAD，无未来整段依赖）。"""

    def __init__(
        self,
        cfg: FlipDetectConfig,
        *,
        fps: float,
        frames_per_side: int = 3,
        after_span_s: float = 2.0,
    ) -> None:
        """初始化流式翻转检测器。"""
        if fps <= 0:
            raise ValueError("fps 必须为正")
        if frames_per_side < 1:
            raise ValueError("frames_per_side 必须 >= 1")
        if cfg.after_frame_offsets is not None and len(cfg.after_frame_offsets) != frames_per_side:
            raise ValueError(
                f"after_frame_offsets 长度 ({len(cfg.after_frame_offsets)}) "
                f"必须等于 frames_per_side ({frames_per_side})"
            )

        self._cfg = cfg
        self._fps = float(fps)
        self._frames_per_side = frames_per_side
        self._after_span_s = float(after_span_s)

        win = max(3, int(round(self._fps * cfg.median_window_sec)))
        if win % 2 == 0:
            win += 1
        self._window = win
        self._half_w = win // 2

        self._warmup_need = max(3, int(round(self._fps * cfg.baseline_sec)))
        self._pre_window_frames = max(frames_per_side, int(round(self._fps * cfg.pre_stable_sec)))
        self._min_motion_frames = max(1, int(round(self._fps * cfg.min_motion_sec)))

        pre_cap = max(
            frames_per_side + 4,
            self._pre_window_frames + self._half_w + cfg.enter_frames + 8,
        )
        tail_cap = self._half_w + cfg.refine_t0_frames + cfg.exit_frames + 8

        self._phase: FlipPhase = FlipPhase.WARMUP
        self._prev_gray: Uint8Array | None = None
        self._raw_diffs: list[float] = []
        self._smoothed: list[float] = []
        self._warmup_vals: list[float] = []

        self._baseline: float = 0.0
        self._mad: float = 0.0
        self._enter_thresh: float = 0.0
        self._running_peak: float = 0.0
        self._exit_thresh: float = 0.0

        self._above_count = 0
        self._below_count = 0
        self._motion_start_idx: int | None = None
        self._motion_end_idx: int | None = None
        self._t0_idx: int | None = None
        self._t2_idx: int | None = None

        self._pre_ring: deque[tuple[int, VideoFrame, float]] = deque(maxlen=pre_cap)
        self._tail_frames: deque[tuple[int, VideoFrame, float]] = deque(maxlen=tail_cap)

        self._before_frames: list[VideoFrame] = []
        self._after_frames: list[VideoFrame] = []
        self._flip_started_at: datetime | None = None
        self._flip_completed_at: datetime | None = None

    @property
    def phase(self) -> FlipPhase:
        """当前检测状态机阶段。"""
        return self._phase

    def update(self, frame: VideoFrame) -> bool:
        """输入一帧并推进状态机；返回 True 表示已收齐全部前后关键帧。"""
        if self._phase is FlipPhase.DONE:
            return True

        current_idx = len(self._raw_diffs)
        gray = preprocess_roi_gray(frame.image, self._cfg)
        raw_diff = 0.0 if self._prev_gray is None else frame_abs_diff(self._prev_gray, gray)
        self._prev_gray = gray
        self._raw_diffs.append(raw_diff)

        if self._phase in (FlipPhase.WARMUP, FlipPhase.ARMED):
            self._pre_ring.append((current_idx, frame, raw_diff))
        if self._phase in (FlipPhase.WARMUP, FlipPhase.ARMED, FlipPhase.FLIPPING):
            self._tail_frames.append((current_idx, frame, raw_diff))

        if self._phase is FlipPhase.COLLECT_AFTER:
            return self._collect_after_frame(current_idx, frame)

        if len(self._raw_diffs) < self._window:
            return False

        sm_val = float(np.median(self._raw_diffs[-self._window :]))
        sm_idx = current_idx - self._half_w
        self._smoothed.append(sm_val)

        if self._phase is FlipPhase.WARMUP:
            self._warmup_vals.append(sm_val)
            if len(self._warmup_vals) >= self._warmup_need:
                arr = np.asarray(self._warmup_vals, dtype=np.float32)
                self._baseline = float(np.median(arr))
                self._mad = float(np.median(np.abs(arr - self._baseline)))
                self._enter_thresh = self._baseline + max(
                    self._cfg.min_peak_delta * 0.5,
                    self._mad * self._cfg.enter_mad_multiplier,
                )
                self._phase = FlipPhase.ARMED
            return False

        if self._phase is FlipPhase.ARMED:
            if sm_val > self._enter_thresh:
                self._above_count += 1
            else:
                self._above_count = 0
            if self._above_count >= self._cfg.enter_frames:
                start_idx = max(1, sm_idx - self._cfg.enter_frames + 1)
                before = _select_stable_pre_frames(
                    self._pre_ring,
                    start_idx,
                    self._pre_window_frames,
                    self._frames_per_side,
                )
                if len(before) < self._frames_per_side:
                    return False
                self._before_frames = before
                self._flip_started_at = self._frame_time_at(
                    start_idx, fallback=before[-1].captured_at
                )
                self._pre_ring.clear()
                self._motion_start_idx = start_idx
                self._running_peak = sm_val
                self._below_count = 0
                self._phase = FlipPhase.FLIPPING
            return False

        if self._phase is FlipPhase.FLIPPING:
            self._running_peak = max(self._running_peak, sm_val)
            self._exit_thresh = (
                self._baseline
                + (self._running_peak - self._baseline) * self._cfg.motion_start_ratio
            )
            if sm_val <= self._exit_thresh:
                self._below_count += 1
            else:
                self._below_count = 0

            if self._below_count >= self._cfg.exit_frames:
                end_idx = max(self._motion_start_idx or 0, sm_idx - self._cfg.exit_frames + 1)
                duration_frames = end_idx - (self._motion_start_idx or 0) + 1
                peak_delta = self._running_peak - self._baseline
                if (
                    duration_frames < self._min_motion_frames
                    or peak_delta < self._cfg.min_peak_delta
                ):
                    # 误触/轻微震动：回退到 ARMED 继续等待真实翻转
                    self._phase = FlipPhase.ARMED
                    self._above_count = 0
                    self._below_count = 0
                    self._before_frames = []
                    self._motion_start_idx = None
                    self._pre_ring.extend(self._tail_frames)
                    return False

                self._motion_end_idx = end_idx
                t0_idx, t0_frame = self._refine_t0(end_idx)
                self._t0_idx = t0_idx
                self._t2_idx = t0_idx
                self._flip_completed_at = t0_frame.captured_at
                self._after_frames = [t0_frame]
                self._phase = FlipPhase.COLLECT_AFTER

                # 回放窗口提前读取过的后续帧，避免短 span 时漏帧
                trailing = [(idx, fr) for idx, fr, _ in self._tail_frames if idx > t0_idx]
                self._tail_frames.clear()
                for idx, fr in trailing:
                    self._collect_after_frame(idx, fr)
                    if self._phase is FlipPhase.DONE:
                        return True
                if len(self._after_frames) >= self._frames_per_side:
                    self._phase = FlipPhase.DONE
                    return True
            return False

        return False

    def _frame_time_at(self, idx: int, *, fallback: datetime) -> datetime:
        for item_idx, frame, _ in self._pre_ring:
            if item_idx == idx:
                return frame.captured_at
        for item_idx, frame, _ in self._tail_frames:
            if item_idx == idx:
                return frame.captured_at
        return fallback

    def _refine_t0(self, end_idx: int) -> tuple[int, VideoFrame]:
        candidates = [(idx, fr, diff) for idx, fr, diff in self._tail_frames if idx >= end_idx]
        if not candidates:
            idx, fr, _ = self._tail_frames[-1]
            return idx, fr
        search_limit = end_idx + self._cfg.refine_t0_frames
        for idx, fr, diff in candidates:
            if idx > search_limit:
                break
            if diff <= self._exit_thresh:
                return idx, fr
        return candidates[0][0], candidates[0][1]

    def _collect_after_frame(self, idx: int, frame: VideoFrame) -> bool:
        if self._phase is not FlipPhase.COLLECT_AFTER or self._t0_idx is None:
            return self._phase is FlipPhase.DONE
        if len(self._after_frames) >= self._frames_per_side:
            self._phase = FlipPhase.DONE
            return True

        slot_idx = len(self._after_frames)
        offsets = self._cfg.after_frame_offsets
        if offsets is not None:
            target_idx = self._t0_idx + offsets[slot_idx]
            if idx >= target_idx:
                self._after_frames.append(frame)
                self._t2_idx = idx
        else:
            t0_ts = self._after_frames[0].captured_at
            target_ts = t0_ts + timedelta(
                seconds=self._after_span_s * slot_idx / max(1, self._frames_per_side - 1)
            )
            if (
                frame.captured_at >= target_ts
                and frame.captured_at > self._after_frames[-1].captured_at
            ):
                self._after_frames.append(frame)
                self._t2_idx = idx

        if len(self._after_frames) >= self._frames_per_side:
            self._phase = FlipPhase.DONE
            return True
        return False

    def result(self) -> AutoFlipCapture:
        """返回已收集的关键帧与运动轨迹（仅 ``DONE`` 阶段可调用）。"""
        if self._phase is not FlipPhase.DONE:
            raise RuntimeError(f"翻转检测尚未完成（当前阶段：{self._phase.value}）")
        assert self._flip_started_at is not None and self._flip_completed_at is not None
        motion_seg = (
            (self._motion_start_idx, self._motion_end_idx)
            if self._motion_start_idx is not None and self._motion_end_idx is not None
            else None
        )
        trace = FlipDetectionTrace(
            fps=self._fps,
            diffs=tuple(round(x, 4) for x in self._raw_diffs),
            smoothed=tuple(round(x, 4) for x in self._smoothed),
            baseline=round(self._baseline, 4),
            peak=round(self._running_peak, 4),
            threshold=round(self._exit_thresh, 4),
            motion_segment=motion_seg,
            pre_indices=(),
            t0_index=self._t0_idx,
            t2_index=self._t2_idx,
        )
        return AutoFlipCapture(
            before=list(self._before_frames),
            after=list(self._after_frames),
            flip_started_at=self._flip_started_at,
            flip_completed_at=self._flip_completed_at,
            trace=trace,
        )
