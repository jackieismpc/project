"""正式 YOLOv8-Seg ONNX 算法后端（实现 :class:`~gelinspect.interfaces.analysis.GelAnalyzer`）。

基于 vendored ``gel_inspection`` 算法包（``GelInspector`` / ``load_onnx_session``）执行
视频切帧或图像对推理、特征判读与可视化，并通过 ``algorithm_json`` 将结果适配为严格满足
软件契约的 ``RowAnalysisResult``。
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import numpy as np
import yaml
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from gelinspect.domain.enums import GelState, TubeAnalysisStatus
from gelinspect.infrastructure.analysis.algorithm_json import (
    AlgorithmImageResult,
    AlgorithmInstance,
    AlgorithmRunResult,
    LetterboxTransform,
    SampleTubeCorrespondence,
    TubeCorrespondenceEntry,
    _load_phase_tube_masks,
    convert_instance_to_tube_analysis,
    match_instances_to_tubes,
    read_binary_mask,
    resolve_run_asset,
)
from gelinspect.infrastructure.analysis.gel_inspection.image_utils import (
    read_image,
    write_image,
)
from gelinspect.infrastructure.analysis.gel_inspection.inspector import GelInspector
from gelinspect.infrastructure.analysis.gel_inspection.judge_by_features import (
    SCORE_REVIEW_BUFFER,
    SCORE_THRESHOLD,
)
from gelinspect.infrastructure.analysis.gel_inspection.predict_segment import (
    OnnxSessionBundle,
    load_onnx_session,
)
from gelinspect.interfaces.analysis import (
    AnalyzerError,
    AnalyzerInfo,
    GelFeatures,
    RowAnalysisRequest,
    RowAnalysisResult,
    StateThresholds,
    TubeAnalysis,
    TubeMasks,
    TubeSlot,
)
from gelinspect.services.runtime_paths import app_root

_log = logging.getLogger(__name__)

MODEL_PATH_ENV = "GEL_MODEL_PATH"
"""覆盖 ONNX 权重路径的环境变量。"""

DEFAULT_MODEL_PATH = Path("ckpt") / "gel-seg-v1.onnx"
"""默认 ONNX 权重相对路径。"""

FramePairMode = Literal["post_flip_span", "before_after", "gel_inspection"]
SlotMappingMode = Literal["position", "grid", "order"]
Uint8Array = NDArray[np.uint8]


class SegmentConfig(BaseModel):
    """ONNX 实例分割推理参数配置。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    conf: float = Field(default=0.65, gt=0.0, le=1.0)
    nms_iou: float = Field(default=0.7, gt=0.0, le=1.0)
    iou_dup_thres: float = Field(default=0.7, gt=0.0, le=1.0)
    min_area_ratio: float = Field(default=0.0005, ge=0.0, le=1.0)
    device: int | str = "auto"
    intra_op_num_threads: int | None = Field(default=None, ge=1)


class YoloOnnxConfig(BaseModel):
    """``YoloOnnxAnalyzer`` 配置模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_path: str = str(DEFAULT_MODEL_PATH)
    model_version: str | None = None
    config_version: str | None = None
    frame_pair_mode: FramePairMode = "post_flip_span"
    slot_mapping: SlotMappingMode = "position"
    reverse_x: bool = False
    roi_x_range: tuple[float, float] | None = None
    slot_x_centers: list[float] | None = None
    max_slot_x_dist: float | None = Field(default=None, gt=0)
    segment: SegmentConfig = SegmentConfig()

    @model_validator(mode="after")
    def _validate_layout(self) -> YoloOnnxConfig:
        if self.slot_x_centers is not None and len(self.slot_x_centers) != 8:
            raise ValueError("slot_x_centers 必须包含 8 个孔位中心 x 坐标")
        if self.roi_x_range is not None and self.roi_x_range[0] >= self.roi_x_range[1]:
            raise ValueError("roi_x_range 必须满足 x_min < x_max")
        return self


def resolve_model_path(raw: str | Path | None, config_path: Path | None) -> Path:
    """按优先级解析 ONNX 模型路径：环境变量 ``GEL_MODEL_PATH`` > YAML/显式路径 > 默认路径。"""
    env_path = os.environ.get(MODEL_PATH_ENV, "").strip()
    candidate = Path(env_path) if env_path else Path(raw or DEFAULT_MODEL_PATH)
    if candidate.is_absolute():
        return candidate
    if config_path is not None:
        by_config = config_path.resolve().parent / candidate
        if by_config.is_file():
            return by_config
        by_parent = config_path.resolve().parent.parent / candidate
        if by_parent.is_file():
            return by_parent
    return app_root() / candidate


def _short_sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()[:8]
    except OSError:
        return None


def _is_constant_image(image: Uint8Array) -> bool:
    return bool(image.size == 0 or int(image.min()) == int(image.max()))


def _entry_x_center(
    tube: TubeCorrespondenceEntry | None,
    inst: AlgorithmInstance | None,
) -> float | None:
    if inst is not None and inst.x_center is not None:
        return inst.x_center
    if tube is not None and tube.t0 is not None:
        return tube.t0.x_center
    if tube is not None and tube.t2 is not None:
        return tube.t2.x_center
    return None


def _assign_to_slots(
    slots: Sequence[TubeSlot],
    matched_by_pos: dict[int, tuple[TubeCorrespondenceEntry | None, AlgorithmInstance | None]],
    *,
    image_width: int,
    cfg: YoloOnnxConfig,
) -> dict[int, tuple[TubeCorrespondenceEntry | None, AlgorithmInstance | None, int | None]]:
    """将算法管位匹配结果映射到请求的孔板管号。"""
    slots_sorted = sorted(slots, key=lambda s: s.position_in_row)
    ordered_positions = sorted(matched_by_pos)
    if cfg.reverse_x:
        ordered_positions = list(reversed(ordered_positions))

    if cfg.slot_mapping == "position":
        out: dict[
            int, tuple[TubeCorrespondenceEntry | None, AlgorithmInstance | None, int | None]
        ] = {}
        for slot in slots_sorted:
            if cfg.reverse_x and ordered_positions:
                idx = slot.position_in_row - 1
                if 0 <= idx < len(ordered_positions):
                    pos = ordered_positions[idx]
                    tube, inst = matched_by_pos[pos]
                    out[slot.tube_no] = (tube, inst, pos)
                else:
                    out[slot.tube_no] = (None, None, None)
            elif slot.position_in_row in matched_by_pos:
                tube, inst = matched_by_pos[slot.position_in_row]
                out[slot.tube_no] = (tube, inst, slot.position_in_row)
            else:
                out[slot.tube_no] = (None, None, None)
        return out

    if cfg.slot_mapping == "order":
        return {
            slot.tube_no: (
                (
                    *matched_by_pos[ordered_positions[idx]],
                    ordered_positions[idx],
                )
                if idx < len(ordered_positions)
                else (None, None, None)
            )
            for idx, slot in enumerate(slots_sorted)
        }

    # grid 模式：按校准中心点或 ROI 8 等分映射孔位 1..8
    if cfg.slot_x_centers is not None and len(cfg.slot_x_centers) == 8:
        centers = list(cfg.slot_x_centers)
    else:
        x_min, x_max = cfg.roi_x_range if cfg.roi_x_range is not None else (0.0, float(image_width))
        step = max(1.0, (x_max - x_min) / 8.0)
        centers = [x_min + (idx + 0.5) * step for idx in range(8)]
    if cfg.reverse_x:
        centers = list(reversed(centers))

    by_hole: dict[int, tuple[TubeCorrespondenceEntry | None, AlgorithmInstance | None, int]] = {}
    best_dist: dict[int, float] = {}
    for pos in sorted(matched_by_pos):
        tube, inst = matched_by_pos[pos]
        x_center = _entry_x_center(tube, inst)
        if x_center is None:
            continue
        hole = min(range(1, 9), key=lambda h: abs(x_center - centers[h - 1]))
        dist = abs(x_center - centers[hole - 1])
        if cfg.max_slot_x_dist is not None and dist > cfg.max_slot_x_dist:
            continue
        if hole not in by_hole or dist < best_dist[hole]:
            by_hole[hole] = (tube, inst, pos)
            best_dist[hole] = dist

    return {
        slot.tube_no: by_hole.get(slot.position_in_row, (None, None, None)) for slot in slots_sorted
    }


def _infer_target_shape(
    request: RowAnalysisRequest,
    run_dir: Path,
    image_result: AlgorithmImageResult | None,
) -> tuple[int, int]:
    if request.image_size is not None:
        return request.image_size
    if image_result is not None:
        for raw in (image_result.t0_image_path, image_result.image_path):
            if raw:
                path = Path(raw)
                if path.is_file():
                    img = read_image(path)
                    if img is not None:
                        return int(img.shape[0]), int(img.shape[1])
    masks_dir = run_dir / "masks"
    if masks_dir.is_dir():
        for mask_path in sorted(masks_dir.glob("*.png")):
            mask = read_binary_mask(mask_path)
            if mask is not None:
                return int(mask.shape[0]), int(mask.shape[1])
    return (1024, 1280)


def _load_tube_mask_or_zeros(
    run_dir: Path,
    raw_path: str | None,
    target_shape: tuple[int, int],
) -> Uint8Array | None:
    resolved = resolve_run_asset(run_dir, raw_path, "masks")
    if resolved is None:
        return None
    raw = read_binary_mask(resolved)
    if raw is None:
        return None
    if raw.shape == target_shape:
        return raw
    return LetterboxTransform.fit((int(raw.shape[0]), int(raw.shape[1])), target_shape).apply_mask(
        raw
    )


def _tube_mask_paths(tube: TubeCorrespondenceEntry | None) -> dict[str, str] | None:
    if tube is None:
        return None
    out: dict[str, str] = {}
    for frame_key in ("t_pre", "t0", "t2"):
        match = getattr(tube, frame_key, None)
        if match is not None and match.mask_path:
            out[frame_key] = match.mask_path
    return out or None


def _build_gel_missing_tube(
    slot: TubeSlot,
    tube: TubeCorrespondenceEntry,
    *,
    run_dir: Path,
    image_result: AlgorithmImageResult | None,
    sample_corr: SampleTubeCorrespondence | None,
    result_json_path: str | None,
    target_shape: tuple[int, int],
    mapping_extra: dict[str, float | int | str | bool | None],
    frame_pair_mode: str | None = None,
) -> TubeAnalysis:
    tube_before = _load_tube_mask_or_zeros(
        run_dir, tube.t0.mask_path if tube.t0 is not None else None, target_shape
    )
    tube_after = _load_tube_mask_or_zeros(
        run_dir, tube.t2.mask_path if tube.t2 is not None else None, target_shape
    )
    if tube_before is None and tube_after is not None:
        tube_before = tube_after
    if tube_after is None and tube_before is not None:
        tube_after = tube_before
    if tube_before is None:
        tube_before = np.zeros(target_shape, dtype=np.uint8)
    if tube_after is None:
        tube_after = np.zeros(target_shape, dtype=np.uint8)

    extra: dict[str, float | int | str | bool | None] = {
        **mapping_extra,
        "stem": image_result.stem if image_result is not None else None,
        "position": tube.position,
        "vis_path": image_result.vis_path if image_result is not None else None,
        "result_json_path": result_json_path,
        "correspondence_status": sample_corr.status if sample_corr is not None else None,
        "frame_pair_mode": frame_pair_mode,
    }
    import json

    if tube.crop_paths is not None:
        extra["crop_paths"] = json.dumps(
            tube.crop_paths.model_dump(exclude_none=True), ensure_ascii=False
        )
    mask_paths = _tube_mask_paths(tube)
    if mask_paths:
        extra["tube_mask_paths"] = json.dumps(mask_paths, ensure_ascii=False)
    cleaned_extra: dict[str, float | int | str | bool | None] = {
        k: v for k, v in extra.items() if v is not None
    }

    return TubeAnalysis(
        tube_no=slot.tube_no,
        status=TubeAnalysisStatus.GEL_MISSING,
        state=GelState.NOT_GELLED,
        score=None,
        features=GelFeatures(
            gel_missing_before=True,
            gel_missing_after=True,
            extra=cleaned_extra,
        ),
        masks=TubeMasks(
            tube_before=tube_before,
            tube_after=tube_after,
            gel_before=None,
            gel_after=None,
        ),
        review_required=True,
        message="未检测到对应判读记录，暂判阴性，需人工复核",
    )


class YoloOnnxAnalyzer:
    """``GelAnalyzer`` 的 YOLOv8-Seg ONNX 实现，可无参构造。"""

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        device: int | str | None = None,
        frame_pair_mode: FramePairMode | None = None,
    ) -> None:
        """创建分析器实例，构造时不加载模型也不导入 ``onnxruntime``。"""
        self._explicit_model_path = None if model_path is None else str(model_path)
        self._explicit_device = device
        self._explicit_frame_pair_mode = frame_pair_mode
        self._model_path: Path | None = None
        self._session_bundle: OnnxSessionBundle | None = None
        self._config = YoloOnnxConfig()
        self._info: AnalyzerInfo | None = None

    def load(self, config_path: Path | None) -> AnalyzerInfo:
        """读取配置、加载 ONNX 模型并保存可复用会话束。"""
        raw_cfg: dict[str, Any] = {}
        if config_path is not None:
            try:
                loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
                raise AnalyzerError(f"无法读取算法配置文件 {config_path}：{exc}") from exc
            if not isinstance(loaded, dict):
                raise AnalyzerError(f"算法配置文件 {config_path} 顶层必须是字典")
            raw_cfg = loaded

        try:
            cfg = YoloOnnxConfig.model_validate(raw_cfg)
        except ValidationError as exc:
            raise AnalyzerError(f"算法配置无效：{exc}") from exc

        if self._explicit_model_path is not None:
            cfg = cfg.model_copy(update={"model_path": self._explicit_model_path})
        if self._explicit_device is not None:
            cfg = cfg.model_copy(
                update={"segment": cfg.segment.model_copy(update={"device": self._explicit_device})}
            )
        if self._explicit_frame_pair_mode is not None:
            cfg = cfg.model_copy(update={"frame_pair_mode": self._explicit_frame_pair_mode})

        model_path = resolve_model_path(cfg.model_path, config_path)
        try:
            bundle = load_onnx_session(
                model_path,
                device=cfg.segment.device,
                intra_op_num_threads=cfg.segment.intra_op_num_threads,
            )
        except Exception as exc:
            self.close()
            raise AnalyzerError(f"加载 ONNX 模型失败（{model_path}）：{exc}") from exc

        short_hash = _short_sha256(model_path)
        model_version = cfg.model_version or (
            f"{model_path.stem}-{short_hash}" if short_hash else model_path.stem
        )
        config_version = cfg.config_version or (
            config_path.stem if config_path is not None else "yolo-onnx-default"
        )

        self._model_path = model_path
        self._session_bundle = bundle
        self._config = cfg
        self._info = AnalyzerInfo(
            model_version=model_version,
            config_version=config_version,
            thresholds=StateThresholds(
                not_gelled_max=SCORE_THRESHOLD - SCORE_REVIEW_BUFFER,
                fully_gelled_min=SCORE_THRESHOLD + SCORE_REVIEW_BUFFER,
            ),
        )
        return self._info

    def analyze_row(self, request: RowAnalysisRequest) -> RowAnalysisResult:
        """同步分析一排试管，严格满足 ``GelAnalyzer`` 契约。"""
        if self._info is None or self._session_bundle is None:
            raise AnalyzerError("ONNX 算法模型未加载或已关闭")

        started = time.perf_counter()
        if request.output_dir is not None:
            return self._analyze_into_dir(
                request,
                base_out=request.output_dir.parent,
                run_id=request.output_dir.name,
                started=started,
                persist_paths=True,
            )
        with tempfile.TemporaryDirectory(prefix="gelinspect_row_") as tmp_dir:
            return self._analyze_into_dir(
                request,
                base_out=Path(tmp_dir),
                run_id=f"row_{request.row_index:02d}",
                started=started,
                persist_paths=False,
            )

    def _analyze_into_dir(
        self,
        request: RowAnalysisRequest,
        *,
        base_out: Path,
        run_id: str,
        started: float,
        persist_paths: bool,
    ) -> RowAnalysisResult:
        assert self._info is not None and self._session_bundle is not None
        cfg = self._config
        inspector = GelInspector(
            model_path=str(self._model_path) if self._model_path is not None else None,
            output_dir=str(base_out),
            conf=cfg.segment.conf,
            nms_iou=cfg.segment.nms_iou,
            iou_dup_thres=cfg.segment.iou_dup_thres,
            min_area_ratio=cfg.segment.min_area_ratio,
            device=cfg.segment.device,
            run_id=run_id,
            session_bundle=self._session_bundle,
        )

        if request.video_path is not None:
            if not request.video_path.is_file():
                raise AnalyzerError(f"视频文件不存在：{request.video_path}")
            try:
                payload = inspector.run_video(request.video_path)
            except ValueError as exc:
                msg = str(exc)
                if "未检测到有效动作" in msg:
                    return RowAnalysisResult(
                        analyzer_info=self._info,
                        elapsed_ms=(time.perf_counter() - started) * 1000.0,
                        tubes=[
                            TubeAnalysis(
                                tube_no=slot.tube_no,
                                status=TubeAnalysisStatus.LOW_QUALITY,
                                message=msg,
                            )
                            for slot in request.tubes
                        ],
                    )
                raise AnalyzerError(f"视频读取或切分失败：{exc}") from exc
            except Exception as exc:
                raise AnalyzerError(f"视频分析失败：{exc}") from exc
        else:
            t_pre_img = request.frames_before[-1].image
            if cfg.frame_pair_mode in {"post_flip_span", "gel_inspection"}:
                t0_frame = request.frames_after[0]
            else:
                t0_frame = request.frames_before[-1]
            t2_frame = request.frames_after[-1]
            t0_img = t0_frame.image
            t2_img = t2_frame.image

            if _is_constant_image(t0_img) or _is_constant_image(t2_img):
                return RowAnalysisResult(
                    analyzer_info=self._info,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    tubes=[
                        TubeAnalysis(
                            tube_no=slot.tube_no,
                            status=TubeAnalysisStatus.LOW_QUALITY,
                            message="图像无有效内容（全黑或全白）",
                        )
                        for slot in request.tubes
                    ],
                )

            span_s = round((t2_frame.captured_at - t0_frame.captured_at).total_seconds(), 3)
            if cfg.frame_pair_mode in {"post_flip_span", "gel_inspection"} and span_s < 0.2:
                _log.warning(
                    "第 %d 排 t0/t2 时间间隔仅 %.3f 秒，请检查 video.snapshot.after_span_s 配置",
                    request.row_index,
                    span_s,
                )

            frames_root = inspector.output_dir / "frames"
            sample_dir = frames_root / f"row_{request.row_index:02d}"
            sample_dir.mkdir(parents=True, exist_ok=True)
            for name, img in (("t_pre", t_pre_img), ("t0", t0_img), ("t2", t2_img)):
                out_img = sample_dir / f"{name}.jpg"
                if not write_image(out_img, img):
                    raise AnalyzerError(f"无法写入待分析图像：{out_img}")

            try:
                payload = inspector.run(str(frames_root))
            except Exception as exc:
                raise AnalyzerError(f"ONNX 推理或后处理失败：{exc}") from exc

        run_res = AlgorithmRunResult.model_validate(payload)
        run_dir = Path(run_res.output_dir or inspector.output_dir)
        image_result = run_res.images[0] if run_res.images else None
        sample_corr = run_res.tube_correspondence[0] if run_res.tube_correspondence else None
        target_shape = _infer_target_shape(request, run_dir, image_result)
        matched_by_pos = match_instances_to_tubes(image_result, sample_corr)
        slot_map = _assign_to_slots(
            request.tubes, matched_by_pos, image_width=target_shape[1], cfg=cfg
        )

        result_json_str = run_res.result_json_path if persist_paths else None
        corr_status = sample_corr.status if sample_corr is not None else None
        effective_pair_mode: str | None = (
            "gel_inspection" if request.video_path is not None else cfg.frame_pair_mode
        )
        cached_tubes_before: list[Uint8Array] | None = None
        cached_tubes_after: list[Uint8Array] | None = None
        if image_result is not None:
            cached_tubes_before = _load_phase_tube_masks(run_dir, image_result.stem, "t0")
            cached_tubes_after = _load_phase_tube_masks(run_dir, image_result.stem, "t2")
        tubes_out: list[TubeAnalysis] = []
        for slot in request.tubes:
            tube, inst, algo_pos = slot_map.get(slot.tube_no, (None, None, None))
            mapping_extra: dict[str, float | int | str | bool | None] = {
                "algo_position": algo_pos,
                "hole_index": slot.position_in_row,
                "slot_mapping": cfg.slot_mapping,
            }
            if inst is None and tube is None:
                tubes_out.append(
                    TubeAnalysis(
                        tube_no=slot.tube_no,
                        status=TubeAnalysisStatus.TUBE_NOT_FOUND,
                        state=GelState.NOT_GELLED,
                        review_required=True,
                        features=GelFeatures(extra=mapping_extra),
                        message="未检测到试管，暂判阴性，需人工复核",
                    )
                )
            elif inst is None and tube is not None:
                tubes_out.append(
                    _build_gel_missing_tube(
                        slot,
                        tube,
                        run_dir=run_dir,
                        image_result=image_result,
                        sample_corr=sample_corr,
                        result_json_path=result_json_str,
                        target_shape=target_shape,
                        mapping_extra=mapping_extra,
                        frame_pair_mode=effective_pair_mode,
                    )
                )
            else:
                assert inst is not None and image_result is not None
                ta = convert_instance_to_tube_analysis(
                    slot.tube_no,
                    inst,
                    run_dir=run_dir,
                    image_result=image_result,
                    target_shape=target_shape,
                    cached_tubes_before=cached_tubes_before,
                    cached_tubes_after=cached_tubes_after,
                    result_json_path=result_json_str,
                    correspondence_status=corr_status,
                    crop_paths=tube.crop_paths if tube is not None else None,
                    tube_mask_paths=_tube_mask_paths(tube),
                    frame_pair_mode=effective_pair_mode,
                )
                merged_extra = {**mapping_extra, **ta.features.extra}
                tubes_out.append(
                    ta.model_copy(
                        update={"features": ta.features.model_copy(update={"extra": merged_extra})}
                    )
                )

        return RowAnalysisResult(
            analyzer_info=self._info,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tubes=tubes_out,
            output_dir=run_dir if persist_paths else None,
            result_json_path=Path(run_res.result_json_path)
            if persist_paths and run_res.result_json_path
            else None,
        )

    def close(self) -> None:
        """释放模型资源，可重复调用。"""
        self._session_bundle = None
        self._info = None
