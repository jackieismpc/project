"""Split motion events in a video into paired t0/t2 sample frames."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import cv2
import numpy as np

from gelinspect.infrastructure.video._ascii_path import (
    discard_scratch,
    link_to_ascii_path,
    needs_ascii_path,
)

from .image_utils import write_image

VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv"}
MEDIAN_WINDOW_SEC = 1.5
MOTION_START_RATIO = 0.20
ROI_CROP = (0.15, 0.85, 0.15, 0.85)
T2_DELAY_SEC = 2.0
PRE_STABLE_SEC = 1.0
STABLE_FRAMES = 5
BRIGHTNESS_WINDOW_SEC = 0.5
MIN_BRIGHTNESS_RATIO = 0.8


def _open_video_capture(video_path: Path) -> tuple[cv2.VideoCapture, Path | None, Path]:
    """打开视频文件；Windows 下含非 ASCII 路径时先建立纯 ASCII 临时副本。"""
    scratch_link: Path | None = None
    open_path = video_path
    if needs_ascii_path(video_path):
        try:
            open_path = scratch_link = link_to_ascii_path(video_path)
        except OSError as exc:
            raise ValueError(f"无法打开视频：{video_path}（{exc}）") from exc
    cap = cv2.VideoCapture(str(open_path))
    if not cap.isOpened():
        cap.release()
        if scratch_link is not None:
            discard_scratch(scratch_link)
        raise ValueError(f"无法打开视频：{video_path}")
    return cap, scratch_link, open_path


def read_video_frames(video_path: Path):
    """Read video frames and return the frame rate, grayscale frames, and color frames."""
    cap, scratch_link, _ = _open_video_capture(video_path)
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        fps = fps if fps > 0 else 25.0
        grays, colors = [], []
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            colors.append(frame)
            grays.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    finally:
        cap.release()
        if scratch_link is not None:
            discard_scratch(scratch_link)

    if not colors:
        raise ValueError(f"视频没有可读取的帧：{video_path}")
    return fps, grays, colors


def compute_diff_curve(grays):
    """Compute mean optical-flow magnitude in the center region."""
    diffs = np.zeros(len(grays), dtype=np.float32)
    height, width = grays[0].shape
    y1, y2 = int(height * ROI_CROP[0]), int(height * ROI_CROP[1])
    x1, x2 = int(width * ROI_CROP[2]), int(width * ROI_CROP[3])

    previous = None
    for index, gray in enumerate(grays):
        current = cv2.resize(
            gray[y1:y2, x1:x2],
            None,
            fx=0.5,
            fy=0.5,
            interpolation=cv2.INTER_AREA,
        )
        if previous is not None:
            flow = cv2.calcOpticalFlowFarneback(previous, current, None, 0.5, 3, 15, 3, 5, 1.2, 0)
            magnitude = cv2.magnitude(flow[..., 0], flow[..., 1])
            diffs[index] = float(magnitude.mean())
        previous = current
    return diffs


def median_filter_1d(data, window):
    """Apply a one-dimensional median filter to suppress flicker."""
    if window <= 1 or len(data) < window:
        return data.copy()
    if window % 2 == 0:
        window += 1
    pad = window // 2
    padded = np.pad(data, (pad, pad), mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(padded, window), axis=-1).astype(
        data.dtype
    )


def _select_bright_frame_from_means(
    target_idx: int, brightness_means: np.ndarray, fps: float
) -> int:
    """Keep the target frame unless it is unusually dark compared with nearby frames."""
    radius = max(1, int(round(fps * BRIGHTNESS_WINDOW_SEC)))
    start = max(0, target_idx - radius)
    end = min(len(brightness_means), target_idx + radius + 1)
    brightness = brightness_means[start:end]
    median_brightness = float(np.median(brightness))

    if float(brightness[target_idx - start]) >= median_brightness * MIN_BRIGHTNESS_RATIO:
        return target_idx

    candidates = [
        start + offset
        for offset, value in enumerate(brightness)
        if float(value) >= median_brightness * MIN_BRIGHTNESS_RATIO
    ]
    return min(
        candidates,
        key=lambda index: (
            abs(float(brightness_means[index]) - median_brightness),
            abs(index - target_idx),
        ),
    )


def select_bright_frame(target_idx, grays, fps):
    """Keep the target frame unless it is unusually dark compared with nearby frames."""
    radius = max(1, int(round(fps * BRIGHTNESS_WINDOW_SEC)))
    start = max(0, target_idx - radius)
    end = min(len(grays), target_idx + radius + 1)
    brightness = np.array([gray.mean() for gray in grays[start:end]])
    median_brightness = float(np.median(brightness))

    if brightness[target_idx - start] >= median_brightness * MIN_BRIGHTNESS_RATIO:
        return target_idx

    candidates = [
        start + offset
        for offset, value in enumerate(brightness)
        if value >= median_brightness * MIN_BRIGHTNESS_RATIO
    ]
    return min(
        candidates,
        key=lambda index: (
            abs(float(grays[index].mean()) - median_brightness),
            abs(index - target_idx),
        ),
    )


def detect_motion_segment(smoothed):
    """Find the longest motion segment in the smoothed difference curve."""
    if len(smoothed) < 10:
        return None

    baseline = np.percentile(smoothed, 10)
    peak = np.percentile(smoothed, 95)
    if peak - baseline < 1e-3:
        return None

    active = smoothed > baseline + (peak - baseline) * MOTION_START_RATIO
    segments, start = [], None
    for index, is_active in enumerate(active):
        if is_active and start is None:
            start = index
        elif not is_active and start is not None:
            segments.append((start, index - 1))
            start = None
    if start is not None:
        segments.append((start, len(active) - 1))

    if not segments:
        return None
    segments.sort(key=lambda segment: segment[1] - segment[0], reverse=True)
    return segments[0]


def save_debug_curve(diffs, smoothed, segments, out_path: Path):
    """Save a plot of detected motion segments for the standalone splitter CLI."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(14, 4))
    ax.plot(diffs, color="lightgray", linewidth=1, label="raw optical flow")
    ax.plot(smoothed, color="steelblue", linewidth=2, label="median filtered flow")
    for index, (start, end) in enumerate(segments, start=1):
        ax.axvspan(start, end, color="red", alpha=0.15)
        ax.text(start, np.max(smoothed) * 0.9, f"Act {index}", color="red", fontsize=10)
    ax.legend(loc="upper right", fontsize=9)
    fig.tight_layout()
    fig.savefig(str(out_path), dpi=120)
    plt.close(fig)


def _stream_diff_curve(
    cap: cv2.VideoCapture, video_path: Path
) -> tuple[float, np.ndarray, np.ndarray, int]:
    """流式计算中心 ROI 的光流帧差曲线与整帧平均亮度，仅在内存中保留相邻两帧低分辨率灰度 ROI。"""
    fps = cap.get(cv2.CAP_PROP_FPS)
    fps = fps if fps > 0 else 25.0
    diffs_list: list[float] = []
    brightness_list: list[float] = []
    previous: np.ndarray | None = None
    bounds: tuple[int, int, int, int] | None = None
    roi_size: tuple[int, int] | None = None
    frame_count = 0

    while True:
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        height, width = frame.shape[:2]
        if bounds is None or roi_size is None:
            y1 = int(height * ROI_CROP[0])
            y2 = int(height * ROI_CROP[1])
            x1 = int(width * ROI_CROP[2])
            x2 = int(width * ROI_CROP[3])
            bounds = (y1, y2, x1, x2)
            roi_w = max(1, x2 - x1)
            roi_h = max(1, y2 - y1)
            scale = min(0.5, 320.0 / roi_w)
            roi_size = (max(1, int(round(roi_w * scale))), max(1, int(round(roi_h * scale))))
        y1, y2, x1, x2 = bounds
        if width >= 640:
            gray_small = cv2.cvtColor(frame[::4, ::4], cv2.COLOR_BGR2GRAY)
            brightness_list.append(float(gray_small.mean()))
            roi_small = cv2.resize(frame[y1:y2, x1:x2], roi_size, interpolation=cv2.INTER_AREA)
            current = cv2.cvtColor(roi_small, cv2.COLOR_BGR2GRAY)
        else:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            brightness_list.append(float(gray.mean()))
            current = cv2.resize(gray[y1:y2, x1:x2], roi_size, interpolation=cv2.INTER_AREA)
        if previous is None:
            diffs_list.append(0.0)
        else:
            flow = cv2.calcOpticalFlowFarneback(previous, current, None, 0.5, 3, 15, 3, 5, 1.2, 0)
            magnitude = cv2.magnitude(flow[..., 0], flow[..., 1])
            diffs_list.append(float(magnitude.mean()))
        previous = current
        frame_count += 1

    if frame_count == 0:
        raise ValueError(f"视频没有可读取的帧：{video_path}")
    return (
        fps,
        np.asarray(diffs_list, dtype=np.float32),
        np.asarray(brightness_list, dtype=np.float64),
        frame_count,
    )


def _save_selected_frames(
    cap: cv2.VideoCapture,
    open_path: Path,
    targets: dict[int, list[str]],
    sample_dir: Path,
) -> cv2.VideoCapture:
    """回卷视频并仅解码保存选定的关键帧索引，避免全片帧缓存进内存。"""
    max_idx = max(targets)
    replaced = False
    if not cap.set(cv2.CAP_PROP_POS_FRAMES, 0):
        cap.release()
        cap = cv2.VideoCapture(str(open_path))
        replaced = True
        if not cap.isOpened():
            raise ValueError(f"无法重新打开视频：{open_path}")
    try:
        for idx in range(max_idx + 1):
            if idx in targets:
                ok, frame = cap.read()
                if not ok or frame is None:
                    raise ValueError(f"无法读取切分帧索引：{idx}")
                for frame_name in targets[idx]:
                    if not write_image(sample_dir / f"{frame_name}.jpg", frame):
                        raise OSError(f"无法保存切分帧：{sample_dir / f'{frame_name}.jpg'}")
            elif not cap.grab():
                raise ValueError(f"无法定位切分帧索引：{idx}")
    except BaseException:
        if replaced:
            cap.release()
        raise
    return cap


def split_video(video_path: str | Path, out_dir: str | Path, save_debug: bool = False):
    """Extract t0/t2 image pairs from each detected motion event in one video."""
    video_path = Path(video_path)
    out_dir = Path(out_dir)
    if not video_path.is_file():
        raise FileNotFoundError(f"视频文件不存在：{video_path}")
    if video_path.suffix.lower() not in VIDEO_EXTS:
        raise ValueError(f"不支持的视频格式：{video_path.suffix}")

    cap, scratch_link, open_path = _open_video_capture(video_path)
    try:
        fps, diffs, brightness_means, frame_count = _stream_diff_curve(cap, video_path)
        window_size = int(round(fps * MEDIAN_WINDOW_SEC))
        smoothed = median_filter_1d(diffs, window_size)
        segment = detect_motion_segment(smoothed)
        out_dir.mkdir(parents=True, exist_ok=True)

        if save_debug:
            save_debug_curve(
                diffs,
                smoothed,
                [segment] if segment else [],
                out_dir / f"{video_path.stem}_debug.png",
            )

        if segment is None:
            return []

        start_idx, end_idx = segment
        t0_idx = _select_bright_frame_from_means(end_idx, brightness_means, fps)
        t2_idx = min(t0_idx + int(round(T2_DELAY_SEC * fps)), frame_count - 1)
        t2_idx = _select_bright_frame_from_means(t2_idx, brightness_means, fps)

        pre_search_start = max(0, start_idx - int(round(PRE_STABLE_SEC * fps)))
        pre_candidates = list(range(pre_search_start, max(start_idx, pre_search_start + 1)))
        if not pre_candidates:
            pre_candidates = [max(0, start_idx - 1)]
        pre_diffs = sorted(
            [(index, diffs[index]) for index in pre_candidates], key=lambda item: item[1]
        )
        stable_indices = sorted(index for index, _ in pre_diffs[:STABLE_FRAMES])
        t_pre_idx = (
            stable_indices[len(stable_indices) // 2] if stable_indices else pre_candidates[0]
        )

        sample_name = f"{video_path.stem}_act1"
        sample_dir = out_dir / sample_name
        sample_dir.mkdir(parents=True, exist_ok=True)
        targets: dict[int, list[str]] = {}
        for frame_name, frame_idx in (("t_pre", t_pre_idx), ("t0", t0_idx), ("t2", t2_idx)):
            targets.setdefault(frame_idx, []).append(frame_name)
        cap = _save_selected_frames(cap, open_path, targets, sample_dir)
    finally:
        cap.release()
        if scratch_link is not None:
            discard_scratch(scratch_link)

    return [
        {
            "video": video_path.name,
            "action_idx": 1,
            "sample_name": sample_name,
            "t_pre_idx": t_pre_idx,
            "t0_idx": t0_idx,
            "t2_idx": t2_idx,
            "t_pre_sec": round(t_pre_idx / fps, 2),
            "t0_sec": round(t0_idx / fps, 2),
            "t2_sec": round(t2_idx / fps, 2),
        }
    ]


def main(video_dir: str | Path, out_dir: str | Path):
    """Split all supported videos under a directory and write a summary CSV."""
    video_dir, out_dir = Path(video_dir), Path(out_dir)
    if not video_dir.is_dir():
        print(f"错误：指定的视频目录不存在 -> {video_dir}")
        return

    videos = sorted(
        path
        for path in video_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in VIDEO_EXTS
    )
    if not videos:
        print(f"在 {video_dir} 下未找到视频文件。")
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for video_path in videos:
        print(f"\n[处理视频] {video_path.name}")
        try:
            video_rows = split_video(video_path, out_dir, save_debug=True)
        except (OSError, ValueError) as error:
            print(f"  {error}")
            continue
        rows.extend(video_rows)
        print(f"  检测到 {len(video_rows)} 组有效翻转动作。")

    if rows:
        with open(out_dir / "split_summary.csv", "w", newline="", encoding="utf-8-sig") as file:
            writer = csv.DictWriter(file, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        print(f"\n切分结果已保存至 {out_dir}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="视频切帧工具（抗频闪、多动作）")
    parser.add_argument("--video-dir", type=str, default="inputs/", help="原视频所在的目录路径")
    parser.add_argument(
        "--out-dir", type=str, default="dataset/split_output", help="切分图像输出目录"
    )
    args = parser.parse_args()
    main(args.video_dir, args.out_dir)
