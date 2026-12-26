"""
by jiawenshen
凝胶检测统一入口：预测 → 判定 → 可视化
"""

from __future__ import annotations
from pathlib import Path
import json
from datetime import datetime

from .config import resolve_model_path, resolve_output_dir
from .image_utils import resolve_frame_path
from .predict_segment import run_predict
from .judge_by_features import SCORE_THRESHOLD, _load_instances, run_judge
from .visualize import run_visualize


def _build_tube_correspondence(mask_dir: Path, sample_frames: dict) -> list:
    """Match tube masks by left-to-right order across available sample frames."""
    frame_markers = (("t_pre", "_pre"), ("t0", 0), ("t2", 2))
    correspondence = []

    for stem, paths in sorted(sample_frames.items()):
        instances_by_frame = {
            frame: _load_instances(mask_dir, stem, marker, "tube") if frame in paths else []
            for frame, marker in frame_markers
        }
        counts = [len(instances_by_frame[frame]) for frame, _ in frame_markers]
        tube_count = max(len(instances_by_frame["t0"]), len(instances_by_frame["t2"]))

        if "t_pre" not in paths:
            status = "t_pre_missing"
        elif tube_count == 0:
            status = "no_tubes"
        elif len(set(counts)) == 1:
            status = "matched"
        else:
            status = "count_mismatch"

        tubes = []
        for index in range(tube_count):
            tube = {"position": index + 1}
            for frame, marker in frame_markers:
                instances = instances_by_frame[frame]
                if index >= len(instances):
                    tube[frame] = None
                    continue
                instance = instances[index]
                tube[frame] = {
                    "instance": instance["instance"],
                    "x_center": round(instance["x"], 1),
                    "mask_path": str(
                        Path(mask_dir) / f"{stem}_t{marker}_tube_inst{instance['instance']}.png"
                    ),
                }
            tubes.append(tube)

        correspondence.append(
            {
                "stem": stem,
                "matching_method": "left_to_right",
                "status": status,
                "t_pre_image_path": str(paths["t_pre"]) if "t_pre" in paths else None,
                "tubes": tubes,
            }
        )

    return correspondence


class GelInspector:
    """
    前端统一入口。

    用法：
        inspector = GelInspector(model_path, output_dir)
        result = inspector.run("path/to/split_output")

    参数列表:
        model_path (str): YOLOv8 seg 模型路径。后台固定使用最佳模型进行预测，
            通常无需显式设置
        output_dir (str): 输出目录，内部会按run_id创建子目录
        conf (float): YOLO 置信度阈值 default 0.6
        iou_dup_thres (float): YOLO 重叠掩码去重阈值 default 0.7
        min_area_ratio (float): YOLO 掩码最小面积比例 default 0.0005
        device (int | str): 运行模型设备号或 "cpu"
        run_id (str | None): 可选的运行 ID，用于输出目录命名，默认使用时间戳

    """

    def __init__(
        self,
        model_path: str | None = None,  # 改为可选
        output_dir: str | None = None,  # 改为可选
        conf: float = 0.65,
        nms_iou: float = 0.7,
        iou_dup_thres: float = 0.7,
        min_area_ratio: float = 0.0005,
        device: int | str = 0,
        run_id: str | None = None,
        session_bundle=None,
    ):
        self.model_path = resolve_model_path(model_path)
        self.base_dir = Path(resolve_output_dir(output_dir))
        self.session_bundle = session_bundle

        # 启动时校验模型文件存在，报错信息要清晰
        if self.session_bundle is None and not Path(self.model_path).exists():
            raise FileNotFoundError(
                f"模型文件不存在：{self.model_path}\n"
                f"请通过以下任一方式指定：\n"
                f"  1. 环境变量 GEL_MODEL_PATH\n"
                f"  2. config.yaml 的 model.path\n"
                f"  3. 构造参数 model_path="
            )

        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self.output_dir = self.base_dir / self.run_id
        self.conf = conf
        self.nms_iou = nms_iou
        self.iou_dup_thres = iou_dup_thres
        self.min_area_ratio = min_area_ratio
        self.device = device

        self.mask_dir = self.output_dir / "masks"
        self.vis_dir = self.output_dir / "vis"
        self.csv_path = self.output_dir / "judge_result.csv"
        self.sorted_csv_path = self.output_dir / "judge_result_sorted.csv"
        self.json_path = self.output_dir / "result.json"

        self.output_dir.mkdir(parents=True, exist_ok=True)

    def run(self, source: str) -> dict:
        """执行完整流程；可选识别 t_pre 试管并返回其与 t0/t2 的对应关系。"""
        source_dir = Path(source).resolve()
        if not source_dir.is_dir():
            raise FileNotFoundError(f"样本根目录不存在：{source_dir}")

        sample_dirs = sorted(path for path in source_dir.iterdir() if path.is_dir())
        if not sample_dirs:
            raise ValueError(f"样本根目录下没有样本子目录：{source_dir}")

        frame_paths = []
        sample_frames = {}
        for sample_dir in sample_dirs:
            frames = {}
            try:
                frames["t_pre"] = resolve_frame_path(sample_dir, "t_pre")
            except FileNotFoundError:
                pass
            for frame in ("t0", "t2"):
                frames[frame] = resolve_frame_path(sample_dir, frame)
            sample_frames[sample_dir.name] = frames
            frame_paths.extend(str(path) for path in frames.values())

        print(f"[1/3] 开始分割预测：{len(frame_paths)} 张图像", flush=True)
        run_predict(
            model_path=self.model_path,
            source=frame_paths,
            mask_dir=self.mask_dir,
            conf=self.conf,
            nms_iou=self.nms_iou,
            iou_dup_thres=self.iou_dup_thres,
            min_area_ratio=self.min_area_ratio,
            device=self.device,
            session_bundle=self.session_bundle,
        )
        print("[1/3] 分割预测完成", flush=True)

        print("[2/3] 开始特征判定", flush=True)
        judge_rows = run_judge(
            mask_dir=self.mask_dir,
            output_csv=self.csv_path,
            sample_stems=[path.name for path in sample_dirs],
        )
        print(f"[2/3] 特征判定完成：{len(judge_rows)} 条结果", flush=True)

        tube_correspondence = _build_tube_correspondence(self.mask_dir, sample_frames)
        print("[3/3] 开始生成可视化结果", flush=True)
        vis_result = run_visualize(
            mask_dir=self.mask_dir,
            result_csv=self.csv_path,
            source_dir=source_dir,
            vis_dir=self.vis_dir,
            sorted_csv=self.sorted_csv_path,
            tube_correspondence=tube_correspondence,
        )
        print("[3/3] 可视化结果生成完成", flush=True)

        for sample in tube_correspondence:
            for tube in sample["tubes"]:
                tube["crop_paths"] = vis_result["tube_crop_paths"].get(
                    (sample["stem"], tube["position"])
                )

        payload = self._build_payload(judge_rows, vis_result)
        payload["tube_correspondence"] = tube_correspondence
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"实验结果已保存：{self.json_path}", flush=True)

        return payload

    def run_video(self, video_path: str | Path) -> dict:
        """切分 t_pre/t0/t2，识别三帧试管对应关系，并用 t0/t2 执行检定。"""
        from .video_splitter import split_video

        video_path = Path(video_path).resolve()
        frame_dir = self.output_dir / "frames"
        print(f"正在切分视频：{video_path}", flush=True)
        split_rows = split_video(video_path, frame_dir)
        if not split_rows:
            raise ValueError(f"视频中未检测到有效动作，无法切分样本：{video_path}")
        print(f"视频切帧完成：检测到 {len(split_rows)} 个动作样本", flush=True)
        return self.run(str(frame_dir))

    def run_video_dir(self, input_dir: str | Path = "input") -> dict:
        """处理输入目录中按实验子目录归档的视频。"""
        input_dir = Path(input_dir).resolve()
        if not input_dir.is_dir():
            raise FileNotFoundError(f"视频输入目录不存在：{input_dir}")

        from .video_splitter import VIDEO_EXTS

        experiment_dirs = sorted(path for path in input_dir.iterdir() if path.is_dir())
        root_videos = sorted(
            path
            for path in input_dir.iterdir()
            if path.is_file() and path.suffix.lower() in VIDEO_EXTS
        )
        if root_videos and experiment_dirs:
            raise ValueError(f"请将根目录下的视频分别放入实验子目录：{input_dir}")
        if root_videos:
            if len(root_videos) != 1:
                raise ValueError(
                    f"视频目录中只能直接包含一个视频，请为每个实验创建子目录：{input_dir}"
                )
            experiments = [(input_dir.name, root_videos[0])]
        else:
            if not experiment_dirs:
                raise ValueError(f"视频输入目录下没有实验子目录：{input_dir}")
            experiments = []
            for experiment_dir in experiment_dirs:
                videos = sorted(
                    path
                    for path in experiment_dir.iterdir()
                    if path.is_file() and path.suffix.lower() in VIDEO_EXTS
                )
                if len(videos) != 1:
                    raise ValueError(
                        f"每个实验子目录必须恰好包含一个视频，当前找到 {len(videos)} 个：{experiment_dir}"
                    )
                experiments.append((experiment_dir.name, videos[0]))

        print(f"发现 {len(experiments)} 个实验，开始批量处理", flush=True)
        results = []
        for index, (name, video_path) in enumerate(experiments, start=1):
            print(f"\n[实验 {index}/{len(experiments)}] {name}：{video_path}", flush=True)
            inspector = GelInspector(
                model_path=self.model_path,
                output_dir=str(self.output_dir / "experiments"),
                conf=self.conf,
                nms_iou=self.nms_iou,
                iou_dup_thres=self.iou_dup_thres,
                min_area_ratio=self.min_area_ratio,
                device=self.device,
                run_id=f"experiment_{index:03d}",
                session_bundle=self.session_bundle,
            )
            result = inspector.run_video(video_path)
            results.append({"name": name, "video_path": str(video_path), **result})
            print(f"[实验 {index}/{len(experiments)}] {name} 处理完成", flush=True)

        summary = {
            key: sum(result["summary"][key] for result in results)
            for key in ("total_images", "total_instances", "positive", "negative", "review")
        }
        summary["score_threshold"] = SCORE_THRESHOLD
        batch_summary_path = self.output_dir / "batch_summary.json"
        payload = {
            "summary": summary,
            "experiments": results,
            "output_dir": str(self.output_dir),
            "result_json_path": str(batch_summary_path),
        }
        with open(batch_summary_path, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2)
        print(f"\n批次汇总已保存：{batch_summary_path}", flush=True)
        return payload

    def _build_payload(self, judge_rows, vis_result) -> dict:
        """组装返回给前端的字典"""
        grouped = {}
        for row in judge_rows:
            stem = row["stem"]
            grouped.setdefault(stem, []).append(
                {
                    "position": int(row["position"]),
                    "tube_instance": int(row["tube_instance"])
                    if row["tube_instance"] != ""
                    else None,
                    "orig_instance": int(row["t0_instance"]) if row["t0_instance"] != "" else None,
                    "gel_area": int(row["gel_area_t0"]),
                    "fill_ratio_t0": float(row["fill_ratio_t0"])
                    if row["fill_ratio_t0"] != "" and row["fill_ratio_t0"] is not None
                    else None,
                    "height_norm_t2": float(row["height_norm_t2"])
                    if row["height_norm_t2"] != "" and row["height_norm_t2"] is not None
                    else None,
                    "curvature_t2": float(row["curvature_t2"])
                    if row["curvature_t2"] != "" and row["curvature_t2"] is not None
                    else None,
                    "fill_score": float(row["fill_score"])
                    if row["fill_score"] != "" and row["fill_score"] is not None
                    else None,
                    "height_score": float(row["height_score"])
                    if row["height_score"] != "" and row["height_score"] is not None
                    else None,
                    "flatness_score": float(row["flatness_score"])
                    if row["flatness_score"] != "" and row["flatness_score"] is not None
                    else None,
                    "score": float(row["score"])
                    if row["score"] != "" and row["score"] is not None
                    else None,
                    "t2_instance": int(row["t2_instance"]) if row["t2_instance"] != "" else None,
                    "prediction": row["prediction"],
                    "review_required": (
                        row["review_required"]
                        if isinstance(row["review_required"], bool)
                        else str(row["review_required"]).strip().lower() == "true"
                    ),
                    "note": row["reason"],
                    "mask_path": str(self.mask_dir / f"{stem}_t0_gel_inst{row['t0_instance']}.png")
                    if row["t0_instance"] != ""
                    else None,
                    "x_center": None,
                }
            )

        vis_lookup = {
            (r["stem"], str(r["t0_instance"])): r["x_center"]
            for r in vis_result["sorted_rows"]
            if r["t0_instance"] != ""
        }
        tube_x_lookup = {
            (r["stem"], str(r["tube_instance"])): r["x_center"]
            for r in vis_result["sorted_rows"]
            if r["tube_instance"] != ""
        }
        for stem, insts in grouped.items():
            for inst in insts:
                inst["x_center"] = (
                    vis_lookup.get((stem, str(inst["orig_instance"])))
                    if inst["orig_instance"] is not None
                    else tube_x_lookup.get((stem, str(inst["tube_instance"])))
                )
            insts.sort(key=lambda x: x["position"])

        # 统计
        all_insts = [i for insts in grouped.values() for i in insts]
        summary = {
            "total_images": len(grouped),
            "total_instances": len(all_insts),
            "positive": sum(1 for i in all_insts if i["prediction"] == "positive"),
            "negative": sum(1 for i in all_insts if i["prediction"] == "negative"),
            "review": sum(1 for i in all_insts if i["review_required"]),
            "score_threshold": SCORE_THRESHOLD,
        }

        # 每张图的 vis 路径
        images = []
        for stem in sorted(grouped.keys()):
            img_path = vis_result["image_map"].get(stem)
            vis_path = vis_result["vis_map"].get(stem)
            images.append(
                {
                    "stem": stem,
                    "image_path": str(img_path) if img_path else None,
                    "t0_image_path": (
                        str(resolve_frame_path(Path(img_path).parent, "t0")) if img_path else None
                    ),
                    "vis_path": str(vis_path) if vis_path else None,
                    "instances": grouped[stem],
                }
            )

        return {
            "summary": summary,
            "images": images,
            "csv_path": str(self.csv_path),
            "sorted_csv_path": str(self.sorted_csv_path),
            "output_dir": str(self.output_dir),
            "result_json_path": str(self.json_path),
        }
