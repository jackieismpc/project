"""视频管线配置。

全部配置项都有默认值，可以直接由 YAML 字典 ``VideoPipelineConfig.model_validate`` 解析。
未知字段会被拒绝，避免拼写错误被静默忽略。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gelinspect.interfaces.video import VideoConfig

MIB = 1024 * 1024


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BufferConfig(_Model):
    """环形缓冲配置。

    Attributes:
        max_bytes: 缓冲的字节数上限（按图像 ``nbytes`` 累计），超出时淘汰最旧的未受保护帧。
        pin_hard_limit_bytes: 含受保护帧在内的硬上限，默认为 ``max_bytes`` 的 1.5 倍。
            超过时发出 ``PIN_OVERFLOW`` 告警，并淘汰最旧的受保护帧，内存绝不无限增长。
    """

    max_bytes: int = Field(default=1024 * MIB, gt=0)
    pin_hard_limit_bytes: int | None = Field(default=None, gt=0)

    @property
    def hard_limit_bytes(self) -> int:
        """生效的硬上限（不小于 ``max_bytes``）。"""
        if self.pin_hard_limit_bytes is None:
            return self.max_bytes + self.max_bytes // 2
        return max(self.pin_hard_limit_bytes, self.max_bytes)


class PreviewConfig(_Model):
    """预览配置。

    Attributes:
        max_fps: 预览帧率上限。
        long_side: 预览图长边像素数，大于原图时不放大。
    """

    max_fps: float = Field(default=15.0, gt=0)
    long_side: int = Field(default=960, gt=0)


class RecorderConfig(_Model):
    """分段录制配置。

    Attributes:
        long_side: 录制图像长边像素数。12MP 原尺寸写盘不现实，所以默认缩到 1920。
        fourcc: 编码器四字符码，默认 ``mp4v``。
        default_fps: 无法得知帧率时写入容器的帧率。
        queue_max_frames: 写盘队列的帧数上限，满了丢录制帧。
        queue_max_bytes: 写盘队列的字节数上限，满了丢录制帧。
        finish_timeout_s: ``stop_segment`` 等待写盘线程收尾的最长时间。
        pre_flip_s: 开始录制后等待翻转前的留白时长（秒），0 表示不等待。
        min_duration_s: 每排录像的最短录制时长（秒），0 表示不延长。
    """

    long_side: int = Field(default=1920, gt=0)
    fourcc: str = Field(default="mp4v", min_length=4, max_length=4)
    default_fps: float = Field(default=10.0, gt=0)
    queue_max_frames: int = Field(default=60, gt=0)
    queue_max_bytes: int = Field(default=512 * MIB, gt=0)
    finish_timeout_s: float = Field(default=60.0, gt=0)
    pre_flip_s: float = Field(default=0.0, ge=0)
    post_flip_s: float = Field(default=0.0, ge=0)
    min_duration_s: float = Field(default=0.0, ge=0)


class FlipDetectConfig(_Model):
    """基于帧差与滑动中值滤波的自动翻转检测配置（严格禁用均值/高斯滤波）。

    Attributes:
        roi_crop: 归一化中心区域 ``(y_min, y_max, x_min, x_max)``，降低背光外围干扰。
        analysis_width: 计算帧差前的 ROI 降采样目标宽度（像素），保持 12MP 下每帧耗时 < 1 ms。
        spatial_median_ksize: 空间中值滤波核大小（0 或 1 禁用，否则为 >=3 的奇数）。
        median_window_sec: 时域一维滑动中值滤波窗口时长（秒），用于滤除背光频闪尖峰。
        baseline_sec: 翻转前预热估计静止基线（中位数 + MAD）的时长（秒）。
        motion_start_ratio: 动作结束阈值比例 ``baseline + (peak - baseline) * ratio``。
        min_peak_delta: 有效翻转相对于基线的最小峰值增量，防止静止画面误触发。
        enter_mad_multiplier: 在线进入翻转的 MAD 倍数。
        enter_frames: 连续多少帧平滑值超过进入阈值才判定开始翻转。
        exit_frames: 连续多少帧平滑值回落至结束阈值以下才判定翻转结束。
        min_motion_sec: 有效翻转的最短持续时长（秒）。
        pre_stable_sec: 翻转前选择稳定帧的回溯窗口（秒）。
        refine_t0_frames: 中值滤波锁定粗结束点后，向前用原始帧差精定位清晰 ``t0`` 的最大帧数。
        after_frame_offsets: 可选，以 ``t0`` 为 0 的固定帧偏移序列（如 ``(0, 15, 30)``）；
            为 None 时使用 ``SnapshotConfig.after_span_s`` 按时间等间隔取帧。
        detect_timeout_s: 自动检测翻转并收齐全部帧的总超时（秒）。
    """

    roi_crop: tuple[float, float, float, float] = (0.15, 0.85, 0.15, 0.85)
    analysis_width: int = Field(default=320, ge=32)
    spatial_median_ksize: int = Field(default=3, ge=0)
    median_window_sec: float = Field(default=0.8, gt=0)
    baseline_sec: float = Field(default=0.6, gt=0)
    motion_start_ratio: float = Field(default=0.20, gt=0, lt=1)
    min_peak_delta: float = Field(default=2.0, gt=0)
    enter_mad_multiplier: float = Field(default=6.0, gt=0)
    enter_frames: int = Field(default=2, ge=1)
    exit_frames: int = Field(default=2, ge=1)
    min_motion_sec: float = Field(default=0.25, ge=0)
    pre_stable_sec: float = Field(default=1.0, gt=0)
    refine_t0_frames: int = Field(default=3, ge=0)
    after_frame_offsets: tuple[int, ...] | None = None
    detect_timeout_s: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _validate_params(self) -> FlipDetectConfig:
        y_min, y_max, x_min, x_max = self.roi_crop
        if not (0.0 <= y_min < y_max <= 1.0 and 0.0 <= x_min < x_max <= 1.0):
            raise ValueError(
                "roi_crop 须满足 0 <= y_min < y_max <= 1 且 "
                f"0 <= x_min < x_max <= 1：{self.roi_crop}"
            )
        if self.spatial_median_ksize > 1 and self.spatial_median_ksize % 2 == 0:
            raise ValueError(
                f"spatial_median_ksize 必须为 0、1 或 >=3 的奇数：{self.spatial_median_ksize}"
            )
        if self.after_frame_offsets is not None:
            offsets = self.after_frame_offsets
            if not offsets or offsets[0] != 0:
                raise ValueError("after_frame_offsets 必须以 0 开头且非空")
            if any(b <= a for a, b in zip(offsets, offsets[1:], strict=False)):
                raise ValueError("after_frame_offsets 必须严格递增")
        return self


class SnapshotConfig(_Model):
    """抓帧配置。

    Attributes:
        frames_per_side: 翻转前后各取多少帧，算法要求至少 3 帧。
        settle_s: 翻转结束后的稳定时间，之后的帧才算翻转后的帧。
        after_span_s: 翻转后各帧覆盖的时间跨度（秒）；0 表示连续取帧，
            设为 2.0 且 ``settle_s=0`` 时，3 帧将依次落在 +0.0s (t0)、+1.0s、+2.0s (t2)。
        wait_timeout_s: 等待翻转后帧凑够 n 帧的最长时间（从翻转结束起算）。
        image_format: ``png`` 为无损，``jpg`` 为有损。
        png_compression: PNG 压缩级别 0–9，越大越慢越小。
        jpeg_quality: JPG 质量 1–100。
        io_workers: 并行编码、写盘的线程数。
        trigger_mode: ``device_time`` 按设备翻转时间戳抓帧；``auto_flip`` 按视觉帧差自动检测翻转。
        flip_detect: ``auto_flip`` 模式的检测参数。
    """

    frames_per_side: int = Field(default=3, ge=1)
    settle_s: float = Field(default=1.0, ge=0)
    after_span_s: float = Field(default=0.0, ge=0)
    wait_timeout_s: float = Field(default=10.0, gt=0)
    image_format: Literal["png", "jpg"] = "png"
    png_compression: int = Field(default=3, ge=0, le=9)
    jpeg_quality: int = Field(default=95, ge=1, le=100)
    io_workers: int = Field(default=4, ge=1)
    trigger_mode: Literal["device_time", "auto_flip", "video_algorithm"] = "device_time"
    flip_detect: FlipDetectConfig = FlipDetectConfig()


class QualityConfig(_Model):
    """质量检查配置。

    Attributes:
        enabled: 是否启用图像质量检查（看门狗和帧率统计始终启用）。
        check_every_n_frames: 每隔多少帧取一帧做图像分析。
        analysis_long_side: 分析用缩小图的长边像素数。
        black_mean_max: 平均灰度低于此值判为黑屏。
        overexposed_level: 灰度不低于此值的像素算饱和。
        overexposed_fraction: 饱和像素占比超过此值判为过曝。
        frozen_enabled: 是否以图像不变推测卡帧；孵育场景本来静止，默认关闭。
        frozen_diff_max: 相邻两次采样的平均绝对差低于此值算“无变化”。
        frozen_samples: 连续多少次无变化判为卡帧。
        expected_fps: 期望帧率，None 时用视频源报告的帧率；都没有则不检查低帧率。
        low_fps_ratio: 实测帧率低于期望的这个比例时告警。
        fps_window_s: 统计实测帧率的滑动窗口。
        watchdog_timeout_s: 超过这么久没收到新帧，判为断流。
        tick_interval_s: 看门狗和帧率检查的周期。
    """

    enabled: bool = True
    check_every_n_frames: int = Field(default=10, ge=1)
    analysis_long_side: int = Field(default=160, ge=8)
    black_mean_max: float = Field(default=8.0, ge=0)
    overexposed_level: int = Field(default=250, ge=1, le=255)
    overexposed_fraction: float = Field(default=0.6, gt=0, le=1)
    frozen_enabled: bool = False
    frozen_diff_max: float = Field(default=0.02, ge=0)
    frozen_samples: int = Field(default=3, ge=1)
    expected_fps: float | None = Field(default=None, gt=0)
    low_fps_ratio: float = Field(default=0.5, gt=0, le=1)
    fps_window_s: float = Field(default=5.0, gt=0)
    watchdog_timeout_s: float = Field(default=3.0, gt=0)
    tick_interval_s: float = Field(default=0.25, gt=0)


class ReconnectConfig(_Model):
    """断流后的重连策略（指数退避）。

    Attributes:
        enabled: 是否自动重连。关闭时断流后采集线程直接结束，状态为失败。
        initial_delay_s: 第一次重试前的等待。
        max_delay_s: 退避的最长等待。
        factor: 每次失败后的等待倍数。
        max_attempts: 最多重试次数，None 表示一直重试直到停止。
        stall_disconnect_s: 实时源连续这么久读不到帧（``read`` 一直返回 None）就当作断流，
            None 表示不判定。
    """

    enabled: bool = True
    initial_delay_s: float = Field(default=0.5, gt=0)
    max_delay_s: float = Field(default=10.0, gt=0)
    factor: float = Field(default=2.0, ge=1)
    max_attempts: int | None = Field(default=None, ge=1)
    stall_disconnect_s: float | None = Field(default=10.0, gt=0)


class VideoPipelineConfig(_Model):
    """视频管线总配置。

    Attributes:
        data_dir: 数据根目录，视频写到 ``<data_dir>/videos``，图像写到 ``<data_dir>/images``。
        source: 视频源配置，传给 ``VideoSource.open``。
        buffer: 环形缓冲。
        preview: 预览。
        recorder: 分段录制。
        snapshot: 抓帧。
        quality: 质量检查。
        reconnect: 重连策略。
        open_timeout_s: ``start`` 等待视频源打开的最长时间。
        stop_timeout_s: ``stop`` 等待每个工作线程退出的最长时间。
    """

    data_dir: Path
    source: VideoConfig
    buffer: BufferConfig = BufferConfig()
    preview: PreviewConfig = PreviewConfig()
    recorder: RecorderConfig = RecorderConfig()
    snapshot: SnapshotConfig = SnapshotConfig()
    quality: QualityConfig = QualityConfig()
    reconnect: ReconnectConfig = ReconnectConfig()
    open_timeout_s: float = Field(default=30.0, gt=0)
    stop_timeout_s: float = Field(default=5.0, gt=0)

    @model_validator(mode="after")
    def _check_limits(self) -> VideoPipelineConfig:
        if self.reconnect.initial_delay_s > self.reconnect.max_delay_s:
            raise ValueError("reconnect.initial_delay_s 不能大于 max_delay_s")
        return self
