"""开发机专用：把已有录像当成相机回放，让真实引擎按当前代码重建演示数据。

真实引擎按设备状态抓帧：翻转前取 ``t_pre``，翻转结束后 0 秒取 ``t0``、2 秒取 ``t2``。
回放源据此在录像里挑帧：

* 翻转前（``flip_phase == 0``）：一直给动作开始前的稳定帧；
* 翻转中（``0 < flip_phase < 1``）：按进度走过动作帧；
* 翻转后（``flip_phase == 1``）：从 ``t0`` 起按 1 倍速播到 ``t2``，之后停在最后一帧。

帧索引沿用 ``gel_inspection`` 的切帧规则（光流中值滤波 + 最长动作段），因此抓到的
``t_pre``/``t0``/``t2`` 与离线算法自己切出来的帧是同一批，判读结果与真机一致。

只在 ``scripts/build_demo_data.py`` 里使用，不参与发布包。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Protocol

import cv2
import numpy as np

from gelinspect.infrastructure.analysis.gel_inspection.video_splitter import (
    MEDIAN_WINDOW_SEC,
    PRE_STABLE_SEC,
    STABLE_FRAMES,
    T2_DELAY_SEC,
    compute_diff_curve,
    median_filter_1d,
    read_video_frames,
)
from gelinspect.interfaces.video import (
    VideoConfig,
    VideoFrame,
    VideoInfo,
    VideoNotOpenError,
)
from simulation.clock import Clock, SystemClock
from simulation.scene import SceneProvider, SceneSnapshot, StaticScene
from simulation.sim_device import SimDevice

DEFAULT_FPS = 15.0


@dataclass(slots=True)
class _Clip:
    """一段录像的切帧索引与顺序读取句柄。"""

    path: Path
    fps: float
    count: int
    t_pre: int
    t0: int
    t2: int
    _capture: cv2.VideoCapture | None = field(default=None, repr=False)
    _position: int = field(default=-1, repr=False)
    _cached_index: int = field(default=-1, repr=False)
    _cached_image: np.ndarray | None = field(default=None, repr=False)

    def image(self, index: int) -> np.ndarray:
        """读取指定帧，重复请求同一帧时直接返回缓存。"""
        index = max(0, min(index, self.count - 1))
        if index == self._cached_index and self._cached_image is not None:
            return self._cached_image
        if self._capture is None:
            self._capture = cv2.VideoCapture(str(self.path))
            if not self._capture.isOpened():
                raise VideoNotOpenError(f"无法打开录像：{self.path}")
            self._position = -1
        if index != self._position + 1:
            self._capture.set(cv2.CAP_PROP_POS_FRAMES, index)
            self._position = index
        ok, frame = self._capture.read()
        if not ok:
            self._capture.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, frame = self._capture.read()
        if not ok or frame is None:
            raise VideoNotOpenError(f"录像读取失败：{self.path} #{index}")
        self._position = index
        self._cached_index = index
        self._cached_image = frame
        return frame

    def close(self) -> None:
        """释放解码句柄。"""
        if self._capture is not None:
            self._capture.release()
            self._capture = None
        self._cached_index = -1
        self._cached_image = None


class _Provider(Protocol):
    def scene_snapshot(self) -> SceneSnapshot: ...


def _motion_runs(
    diffs: np.ndarray, baseline: float, peak: float, ratio: float = 0.2
) -> list[tuple[int, int]]:
    """光流大于阈值的连续区间，间隔 3 帧以内的合并，过短的尖峰忽略。"""
    if peak - baseline <= 1e-3:
        return []
    active = diffs > baseline + (peak - baseline) * ratio
    runs: list[list[int]] = []
    start: int | None = None
    for index, flag in enumerate(active):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            runs.append([start, index - 1])
            start = None
    if start is not None:
        runs.append([start, len(active) - 1])

    merged: list[tuple[int, int]] = []
    for run in runs:
        if merged and run[0] - merged[-1][1] <= 3:
            merged[-1] = (merged[-1][0], run[1])
        else:
            merged.append((run[0], run[1]))
    return [run for run in merged if run[1] - run[0] >= 2]


def _quiet_after(diffs: np.ndarray, start: int, limit: int, threshold: float, span: int = 4) -> int:
    """从 ``start`` 起找到第一段连续 ``span`` 帧都安静的位置，找不到用 ``limit``。"""
    for index in range(start, limit + 1):
        window = diffs[index : index + span]
        if len(window) >= 2 and float(window.max()) <= threshold:
            return index
    return limit


def analyse_clip(path: Path) -> _Clip:
    """定位翻转区间，并挑出翻转前的稳定帧、翻转后 0 秒与 2 秒的帧。

    录像里通常有三段动作：把排推进舱、翻转、之后换排。只看中值滤波后的**持续**动作段
    （推进和换排是短促尖峰，会被滤掉），翻转后 ``t2`` 不能越过下一次动作。
    """
    fps, grays, colors = read_video_frames(path)
    del colors
    if len(grays) < 10:
        raise ValueError(f"录像帧数太少：{path}")
    diffs = compute_diff_curve(grays)
    del grays
    count = len(diffs)

    window = max(3, int(round(fps * MEDIAN_WINDOW_SEC)))
    if window % 2 == 0:
        window += 1
    smoothed = median_filter_1d(diffs, window)
    runs = _motion_runs(smoothed, float(np.percentile(smoothed, 10)), float(smoothed.max()))
    if not runs:
        raise ValueError(f"录像里没有可识别的翻转动作：{path}")

    # 翻转之后还有静止的判读画面；录像末尾的换排动作后面没有画面，先排除掉。
    tail = max(4, int(round(0.5 * fps)))
    settled_runs = [run for run in runs if count - 1 - run[1] >= tail] or runs
    flip = max(settled_runs, key=lambda run: float(smoothed[run[0] : run[1] + 1].max()))
    flip_start, flip_end = flip

    raw_base = float(np.percentile(diffs, 10))
    raw_peak = float(diffs.max())
    raw_threshold = raw_base + (raw_peak - raw_base) * 0.2
    peak_index = int(np.argmax(smoothed))
    end_scan = min(flip_end, peak_index + window // 2 + 5)
    t0_index = _quiet_after(diffs, end_scan, flip_end, raw_threshold)

    later = [run for run in runs if run[0] > t0_index]
    quiet_end = (later[0][0] - 1) if later else count - 1
    t2_index = min(t0_index + int(round(T2_DELAY_SEC * fps)), max(quiet_end, t0_index))

    pre_start = max(0, flip_start - int(round(PRE_STABLE_SEC * fps)))
    candidates = list(range(pre_start, max(flip_start, pre_start + 1))) or [max(0, flip_start - 1)]
    ranked = sorted(candidates, key=lambda index: float(diffs[index]))
    stable = sorted(ranked[:STABLE_FRAMES])
    t_pre_index = stable[len(stable) // 2] if stable else candidates[0]

    return _Clip(
        path=path,
        fps=fps,
        count=count,
        t_pre=min(t_pre_index, t0_index),
        t0=t0_index,
        t2=t2_index,
    )


class DemoReplayVideoSource:
    """按设备场景回放录像的 ``VideoSource``。"""

    _row_videos: ClassVar[tuple[Path, ...]] = ()
    _clips: ClassVar[dict[Path, _Clip]] = {}
    _guard: ClassVar[threading.Lock] = threading.Lock()

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        scene: SceneProvider | None = None,
    ) -> None:
        """创建回放源，不做耗时操作。"""
        self.scene = scene
        self._clock: Clock = clock or SystemClock()
        self._static = StaticScene()
        self._config = VideoConfig(device="replay")
        self._interval = 1.0 / DEFAULT_FPS
        self._next_due = 0.0
        self._sequence = 0
        self._opened = False
        self._info: VideoInfo | None = None
        self._post_row: int | None = None
        self._post_started: float | None = None
        self._row_index: int | None = None

    @classmethod
    def set_row_videos(cls, paths: list[Path]) -> None:
        """指定第 1–3 排分别回放的录像，并预先算好切帧索引。"""
        resolved = tuple(Path(path).resolve() for path in paths)
        if not resolved:
            raise ValueError("至少需要一段录像")
        with cls._guard:
            cls._row_videos = resolved
            if not all(path in cls._clips for path in resolved):
                for path in resolved:
                    if path not in cls._clips:
                        cls._clips[path] = analyse_clip(path)
        # 保留输出目录里的中间结果，避免二次解码
        for clip in cls._clips.values():
            clip.close()

    @classmethod
    def clips(cls) -> list[_Clip]:
        """当前回放录像的切帧信息，供脚本打印核对。"""
        with cls._guard:
            return [cls._clips[path] for path in cls._row_videos if path in cls._clips]

    def open(self, config: VideoConfig) -> VideoInfo:
        """打开回放源；尺寸取录像的实际尺寸。"""
        with self._guard:
            if not self._row_videos:
                raise VideoNotOpenError("回放源没有指定录像")
            first = self._clips[self._row_videos[0]]
        probe = first.image(0)
        height, width = probe.shape[:2]
        self._config = config
        self._interval = 1.0 / (config.fps or DEFAULT_FPS)
        self._next_due = self._clock.monotonic()
        self._sequence = 0
        self._post_row = None
        self._post_started = None
        self._row_index = None
        self._opened = True
        self._info = VideoInfo(
            width=int(width),
            height=int(height),
            fps=config.fps or DEFAULT_FPS,
            is_live=True,
            description="recorded row replay",
        )
        return self._info

    def read(self) -> VideoFrame | None:
        """按帧率产出下一帧。"""
        if not self._opened:
            raise VideoNotOpenError("视频源未打开")
        timeout = self._config.read_timeout_ms / 1000
        wait = self._next_due - self._clock.monotonic()
        if wait > timeout:
            self._clock.sleep(timeout)
            return None
        self._clock.sleep(max(wait, 0.0))
        now = self._clock.monotonic()
        self._next_due = max(self._next_due + self._interval, now - 1.0)

        snapshot = self._provider().scene_snapshot()
        frame = VideoFrame(
            image=self._image(snapshot, now),
            sequence=self._sequence,
            captured_at=snapshot.at or self._clock.now(),
            monotonic_s=now,
        )
        self._sequence += 1
        return frame

    def close(self) -> None:
        """关闭回放源，可重复调用。"""
        self._opened = False

    def _provider(self) -> _Provider:
        if self.scene is not None:
            return self.scene
        device = SimDevice.latest()
        return device if device is not None else self._static

    def _clip_for(self, row_index: int) -> _Clip:
        with self._guard:
            videos = self._row_videos
            if not videos:
                raise VideoNotOpenError("回放源没有指定录像")
            path = videos[min(max(row_index, 1), len(videos)) - 1]
            return self._clips[path]

    def _image(self, snapshot: SceneSnapshot, now: float) -> np.ndarray:
        """按场景进度在录像里挑帧。"""
        row = snapshot.row_index
        if row != self._row_index:
            self._row_index = row
            self._post_started = None
            self._post_row = None
        clip = self._clip_for(row)
        phase = snapshot.flip_phase

        if phase <= 0.0:
            self._post_started = None
            self._post_row = None
            index = clip.t_pre
        elif phase < 1.0:
            index = int(round(clip.t_pre + phase * (clip.t0 - clip.t_pre)))
        else:
            if self._post_row != row or self._post_started is None:
                self._post_row = row
                self._post_started = now
            elapsed = now - self._post_started
            index = clip.t0 + int(round(elapsed * clip.fps))
        return clip.image(index)


__all__ = ["DemoReplayVideoSource", "analyse_clip"]
