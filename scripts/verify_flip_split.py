"""离线实拍视频翻转切帧核验与 8 孔中心横坐标标定工具。

用法示例::

    # 1. 对实拍翻转视频跑同源中值滤波检测器并保存切帧与曲线图
    uv run python scripts/verify_flip_split.py --video recording.mp4 --out-dir tmp/flip_check

    # 2. 对满 8 管的 t0 图像自动标定 slot_x_centers（用于 analyzer.yolo_onnx.yaml 的 grid 模式）
    uv run python scripts/verify_flip_split.py --calibrate-slots path/to/t0.jpg
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from gelinspect.interfaces.video import VideoFrame  # noqa: E402
from gelinspect.services.video.config import FlipDetectConfig  # noqa: E402
from gelinspect.services.video.flip_detector import (  # noqa: E402
    FlipDetectionTrace,
    OnlineFlipDetector,
    detect_flip_offline,
    preprocess_roi_gray,
)

VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv"}


def _read_video(video_path: Path) -> tuple[float, list[VideoFrame]]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise OSError(f"无法打开视频：{video_path}")
    try:
        raw_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        fps = raw_fps if raw_fps > 0 else 15.0
        base_ts = datetime(2026, 1, 1, tzinfo=UTC)
        frames: list[VideoFrame] = []
        seq = 0
        while True:
            ok, img = cap.read()
            if not ok:
                break
            frames.append(
                VideoFrame(
                    image=np.asarray(img, dtype=np.uint8),
                    captured_at=base_ts + timedelta(seconds=seq / fps),
                    monotonic_s=seq / fps,
                    sequence=seq,
                )
            )
            seq += 1
    finally:
        cap.release()
    if not frames:
        raise OSError(f"视频为空：{video_path}")
    return fps, frames


def _save_debug_plot(trace: FlipDetectionTrace, out_path: Path) -> bool:
    try:
        import matplotlib  # type: ignore[import-not-found]

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt  # type: ignore[import-not-found]
    except ImportError:
        return False

    fig, ax = plt.subplots(figsize=(12, 4))
    ax.plot(trace.diffs, color="lightgray", linewidth=1, label="raw diff")
    if trace.smoothed:
        ax.plot(trace.smoothed, color="steelblue", linewidth=2, label="median filtered")
    ax.axhline(trace.threshold, color="purple", linestyle=":", alpha=0.6, label="threshold")
    if trace.motion_segment is not None:
        ax.axvspan(
            trace.motion_segment[0],
            trace.motion_segment[1],
            color="red",
            alpha=0.12,
            label="motion",
        )
    for name, idx, color in (
        ("t0", trace.t0_index, "red"),
        ("t2", trace.t2_index, "orange"),
    ):
        if idx is not None:
            ax.axvline(idx, color=color, linestyle="--", linewidth=1.5, label=name)
    for idx in trace.pre_indices:
        ax.axvline(idx, color="green", linestyle=":", linewidth=1.0)
    ax.set_xlabel("frame index")
    ax.set_ylabel("mean abs diff (ROI)")
    ax.set_title("Median-Filtered Flip Detection")
    ax.legend(loc="upper right", fontsize=9)
    fig.tight_layout()
    fig.savefig(str(out_path), dpi=120)
    plt.close(fig)
    return True


def verify_video(
    video_path: Path,
    out_dir: Path,
    cfg: FlipDetectConfig,
    *,
    mode: Literal["online", "offline"] = "online",
    after_span_s: float = 2.0,
) -> dict[str, object]:
    """对单个视频运行翻转检测并保存切帧与诊断报告。"""
    fps, frames = _read_video(video_path)
    sample_dir = out_dir / video_path.stem
    sample_dir.mkdir(parents=True, exist_ok=True)

    if mode == "online":
        detector = OnlineFlipDetector(cfg, fps=fps, frames_per_side=3, after_span_s=after_span_s)
        for frame in frames:
            if detector.update(frame):
                break
        if detector.phase.value != "done":
            return {
                "stem": video_path.stem,
                "mode": mode,
                "ok": False,
                "fps": round(fps, 2),
                "n_frames": len(frames),
                "reason": f"未完成检测（结束阶段：{detector.phase.value}）",
            }
        capture = detector.result()
        trace = capture.trace
        for i, fr in enumerate(capture.before, start=1):
            cv2.imwrite(str(sample_dir / f"before_{i:02d}.jpg"), fr.image)
        for name, fr in zip(("t0", "t1", "t2"), capture.after, strict=False):
            cv2.imwrite(str(sample_dir / f"{name}.jpg"), fr.image)
    else:
        grays = [preprocess_roi_gray(fr.image, cfg) for fr in frames]
        trace = detect_flip_offline(grays, fps, cfg, frames_per_side=3, after_span_s=after_span_s)
        if trace.motion_segment is None or trace.t0_index is None or trace.t2_index is None:
            _save_debug_plot(trace, sample_dir / "debug_diff.png")
            return {
                "stem": video_path.stem,
                "mode": mode,
                "ok": False,
                "fps": round(fps, 2),
                "n_frames": len(frames),
                "reason": trace.reason,
            }
        for i, idx in enumerate(trace.pre_indices, start=1):
            cv2.imwrite(str(sample_dir / f"before_{i:02d}.jpg"), frames[idx].image)
        t1_idx = (trace.t0_index + trace.t2_index) // 2
        for name, idx in (("t0", trace.t0_index), ("t1", t1_idx), ("t2", trace.t2_index)):
            cv2.imwrite(str(sample_dir / f"{name}.jpg"), frames[idx].image)

    plotted = _save_debug_plot(trace, sample_dir / "debug_diff.png")
    row: dict[str, object] = {
        "stem": video_path.stem,
        "mode": mode,
        "ok": True,
        "fps": round(fps, 2),
        "n_frames": len(frames),
        "baseline": trace.baseline,
        "peak": trace.peak,
        "motion_segment": trace.motion_segment,
        "t0_index": trace.t0_index,
        "t2_index": trace.t2_index,
        "plot": str(sample_dir / "debug_diff.png") if plotted else None,
        "out_dir": str(sample_dir),
    }
    (sample_dir / "trace.json").write_text(
        json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return row


def calibrate_slots(image_path: Path, config_path: Path) -> int:
    """用 YOLOv8-Seg ONNX 模型识别满 8 管图像并打印 ``slot_x_centers`` 配置片段。"""
    import tempfile

    import numpy as np
    import yaml

    from gelinspect.infrastructure.analysis.gel_inspection.image_utils import read_image
    from gelinspect.infrastructure.analysis.gel_inspection.predict_segment import (
        load_onnx_session,
        run_predict,
    )
    from gelinspect.infrastructure.analysis.yolo_onnx import SegmentConfig, resolve_model_path

    raw_cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    seg_cfg = SegmentConfig.model_validate(raw_cfg.get("segment") or {})
    model_path = resolve_model_path(raw_cfg.get("model_path"), config_path)
    if read_image(image_path) is None:
        raise SystemExit(f"无法读取图像：{image_path}")

    bundle = load_onnx_session(model_path, device=seg_cfg.device)
    centers: list[float] = []
    with tempfile.TemporaryDirectory(prefix="calibrate_slots_") as tmp_dir:
        mask_dir = Path(tmp_dir) / "masks"
        run_predict(
            model_path=model_path,
            source=[image_path],
            mask_dir=mask_dir,
            conf=seg_cfg.conf,
            iou_dup_thres=seg_cfg.iou_dup_thres,
            min_area_ratio=seg_cfg.min_area_ratio,
            device=seg_cfg.device,
            session_bundle=bundle,
        )
        for mask_path in sorted(mask_dir.glob("*_tube_inst*.png")):
            mask_img = read_image(mask_path, cv2.IMREAD_GRAYSCALE)
            if mask_img is None:
                continue
            xs = np.flatnonzero((mask_img > 127).any(axis=0))
            if len(xs):
                centers.append(round(float(xs.mean()), 1))
    centers.sort()
    print(f"检测到 {len(centers)} 支试管中心横坐标：{centers}")
    if len(centers) == 8:
        print("可直接写入 analyzer.yolo_onnx.yaml：")
        print('slot_mapping: "grid"')
        print(f"slot_x_centers: {centers}")
        return 0
    print("提示：需使用包含完整 8 支试管的清晰图像才能生成 8 孔标定列表。")
    return 1


def main(argv: list[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="中值滤波自动翻转切帧核验与 8 孔坐标标定")
    parser.add_argument("--video", type=Path, help="单个录像文件")
    parser.add_argument("--video-dir", type=Path, help="批量录像目录")
    parser.add_argument("--out-dir", type=Path, default=Path("runs/flip_verify"), help="输出目录")
    parser.add_argument("--mode", choices=("online", "offline"), default="online")
    parser.add_argument("--median-window-sec", type=float, default=0.8)
    parser.add_argument("--min-peak-delta", type=float, default=2.0)
    parser.add_argument("--after-span-s", type=float, default=2.0)
    parser.add_argument("--calibrate-slots", type=Path, help="满 8 管 t0 图像路径（标定孔位）")
    parser.add_argument(
        "--config",
        type=Path,
        default=ROOT / "packaging" / "config" / "analyzer.yolo_onnx.yaml",
        help="YoloOnnxAnalyzer 配置文件",
    )
    args = parser.parse_args(argv)

    if args.calibrate_slots is not None:
        return calibrate_slots(args.calibrate_slots, args.config)

    videos: list[Path] = []
    if args.video is not None:
        videos.append(args.video)
    elif args.video_dir is not None:
        videos.extend(
            sorted(
                p
                for p in args.video_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in VIDEO_EXTS
            )
        )
    else:
        parser.error("请指定 --video、--video-dir 或 --calibrate-slots")

    cfg = FlipDetectConfig(
        median_window_sec=args.median_window_sec,
        min_peak_delta=args.min_peak_delta,
    )
    args.out_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        verify_video(v, args.out_dir, cfg, mode=args.mode, after_span_s=args.after_span_s)
        for v in videos
    ]
    summary_path = args.out_dir / "summary.csv"
    if rows:
        fieldnames = sorted({k for row in rows for k in row})
        with summary_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0 if all(bool(r.get("ok")) for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
