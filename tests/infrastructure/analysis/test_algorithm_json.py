"""真实算法 JSON 协议适配层（``algorithm_json.py``）单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from gelinspect.domain.enums import GelState, TubeAnalysisStatus
from gelinspect.infrastructure.analysis.algorithm_json import (
    AlgorithmImageResult,
    AlgorithmInstance,
    AlgorithmSummary,
    LetterboxTransform,
    convert_instance_to_tube_analysis,
    extract_thresholds,
    load_algorithm_run,
    match_tube_mask,
)
from gelinspect.interfaces.analysis import (
    AnalyzerInfo,
    CapturedFrame,
    RowAnalysisRequest,
    RowAnalysisResult,
    TubeSlot,
    check_row_result,
)


def _write_mask(path: Path, shape: tuple[int, int], box: tuple[int, int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mask = np.zeros(shape, dtype=np.uint8)
    x0, y0, x1, y1 = box
    mask[y0:y1, x0:x1] = 255
    assert cv2.imwrite(str(path), mask)


def test_match_tube_mask_handles_independent_yolo_indices() -> None:
    shape = (100, 200)
    gel = np.zeros(shape, dtype=np.uint8)
    gel[30:45, 20:40] = 255  # 位于左侧 x=[20, 40]

    # tube_inst0 故意放在右侧，tube_inst1 在左侧
    tube_right = np.zeros(shape, dtype=np.uint8)
    tube_right[20:90, 150:180] = 255
    tube_left = np.zeros(shape, dtype=np.uint8)
    tube_left[20:90, 15:45] = 255

    matched = match_tube_mask(gel, [tube_right, tube_left])
    assert matched is tube_left


def test_convert_v2_dual_frame_and_missing_t2_satisfies_contract(tmp_path: Path) -> None:
    run_dir = tmp_path / "20261125_094748"
    masks = run_dir / "masks"
    shape = (120, 240)

    # 两支试管：gel_inst 与 tube_inst 编号故意交叉
    _write_mask(masks / "Video_1_t0_gel_inst1.png", shape, (20, 20, 40, 35))
    _write_mask(masks / "Video_1_t0_tube_inst0.png", shape, (100, 10, 130, 90))
    _write_mask(masks / "Video_1_t0_tube_inst1.png", shape, (15, 10, 45, 90))
    _write_mask(masks / "Video_1_t2_gel_inst0.png", shape, (20, 25, 40, 40))
    _write_mask(masks / "Video_1_t2_tube_inst0.png", shape, (15, 10, 45, 90))

    # 第 2 支试管：t2 缺失（t2_instance=None, score=None, REVIEW）
    _write_mask(masks / "Video_1_t0_gel_inst0.png", shape, (105, 20, 125, 35))

    payload = {
        "summary": {
            "total_images": 1,
            "total_instances": 2,
            "positive": 1,
            "negative": 0,
            "review": 1,
            "score_threshold": 0.6,
        },
        "images": [
            {
                "stem": "Video_1",
                "image_path": "/srv/Video_1/t2.jpg",
                "t0_image_path": "/srv/Video_1/t0.jpg",
                "vis_path": "runs/inspection/20261125_094748/vis/Video_1_judge.jpg",
                "instances": [
                    {
                        "position": 1,
                        "orig_instance": 1,
                        "t2_instance": 0,
                        "gel_area": 300,
                        "fill_ratio_t0": 0.18,
                        "height_norm_t2": 0.44,
                        "curvature_t2": 0.08,
                        "score": 0.78,
                        "prediction": "positive",
                        "note": "阳性",
                        "mask_path": "runs/inspection/x/masks/Video_1_t0_gel_inst1.png",
                        "x_center": 30.0,
                    },
                    {
                        "position": 2,
                        "orig_instance": 0,
                        "t2_instance": None,
                        "gel_area": 300,
                        "score": None,
                        "prediction": "REVIEW",
                        "note": "某一帧未检测到或无法匹配",
                        "mask_path": "runs/inspection/x/masks/Video_1_t0_gel_inst0.png",
                        "x_center": 115.0,
                    },
                ],
            }
        ],
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")

    loaded = load_algorithm_run(run_dir)
    thresholds = extract_thresholds(loaded.summary)
    assert thresholds is not None and thresholds.not_gelled_max < thresholds.fully_gelled_min

    tr = LetterboxTransform.fit(shape, (240, 320))
    img_res = loaded.images[0]
    t1 = convert_instance_to_tube_analysis(
        1,
        img_res.instances[0],
        run_dir=run_dir,
        image_result=img_res,
        target_shape=(240, 320),
        transform_before=tr,
        transform_after=tr,
    )
    t2 = convert_instance_to_tube_analysis(
        2,
        img_res.instances[1],
        run_dir=run_dir,
        image_result=img_res,
        target_shape=(240, 320),
        transform_before=tr,
        transform_after=tr,
    )

    assert t1.status is TubeAnalysisStatus.OK
    assert t1.state is GelState.FULLY_GELLED
    assert t1.features.extra["fill_ratio_t0"] == 0.18
    assert t2.status is TubeAnalysisStatus.GEL_MISSING
    assert t2.state is None
    assert t2.features.gel_missing_after is True
    assert t2.features.area_after is None
    assert t2.features.delta_area_pct is None

    from datetime import UTC, datetime

    now = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    req = RowAnalysisRequest(
        experiment_id="exp-1",
        row_index=1,
        tubes=[TubeSlot.from_tube_no(1), TubeSlot.from_tube_no(2)],
        frames_before=[CapturedFrame(image=frame, captured_at=now) for _ in range(3)],
        frames_after=[CapturedFrame(image=frame, captured_at=now) for _ in range(3)],
    )
    res = RowAnalysisResult(
        analyzer_info=AnalyzerInfo(model_version="v2", config_version="c", thresholds=thresholds),
        elapsed_ms=5.0,
        tubes=[t1, t2],
    )
    assert check_row_result(req, res) == []


def test_convert_v1_single_frame_format(tmp_path: Path) -> None:
    run_dir = tmp_path / "20261105_205026"
    _write_mask(run_dir / "masks" / "test0001_gel_inst0.png", (100, 160), (20, 20, 40, 40))
    _write_mask(run_dir / "masks" / "test0001_tube_inst0.png", (100, 160), (15, 10, 45, 90))
    img_res = AlgorithmImageResult(
        stem="test0001",
        instances=[
            AlgorithmInstance(
                position=1,
                orig_instance=0,
                gel_area=400,
                prediction="negative",
                note="低于阈值",
            )
        ],
    )
    summary = AlgorithmSummary(total_images=1, total_instances=1, negative=1, threshold=1500)
    assert extract_thresholds(summary) is None
    out = convert_instance_to_tube_analysis(
        1,
        img_res.instances[0],
        run_dir=run_dir,
        image_result=img_res,
        target_shape=(100, 160),
    )
    assert out.status is TubeAnalysisStatus.OK
    assert out.state is GelState.NOT_GELLED
    assert out.masks is not None


def test_match_instances_to_tubes_and_extra_features_preserve_zero() -> None:
    from gelinspect.infrastructure.analysis.algorithm_json import (
        AlgorithmRunResult,
        SampleTubeCorrespondence,
        TubeCorrespondenceEntry,
        TubeCropPaths,
        TubeFrameMatch,
        _build_extra_features,
        match_instances_to_tubes,
    )

    sample_corr = SampleTubeCorrespondence(
        stem="row_01",
        status="matched",
        tubes=[
            TubeCorrespondenceEntry(
                position=1,
                t0=TubeFrameMatch(instance=0, x_center=100.0, mask_path="t0_0.png"),
                crop_paths=TubeCropPaths(t_pre="p1.jpg", t0="0_1.jpg"),
            ),
            TubeCorrespondenceEntry(
                position=2,
                t0=TubeFrameMatch(instance=1, x_center=200.0, mask_path="t0_1.png"),
                crop_paths=TubeCropPaths(t_pre="p2.jpg", t0="0_2.jpg"),
            ),
            TubeCorrespondenceEntry(
                position=3,
                t0=TubeFrameMatch(instance=2, x_center=300.0, mask_path="t0_2.png"),
                crop_paths=TubeCropPaths(t_pre="p3.jpg", t0="0_3.jpg"),
            ),
        ],
    )
    # 管2缺失凝胶，instances 只有管1与管3（position 分别顺延为 1, 2）
    img_res = AlgorithmImageResult(
        stem="row_01",
        vis_path="vis/row_01_judge.jpg",
        instances=[
            AlgorithmInstance(
                position=1,
                orig_instance=0,
                prediction="negative",
                score=0.0,
                fill_score=0.0,
                x_center=102.0,
            ),
            AlgorithmInstance(
                position=2,
                orig_instance=1,
                prediction="positive",
                score=0.85,
                x_center=298.0,
            ),
        ],
    )
    run_res = AlgorithmRunResult(
        summary=AlgorithmSummary(total_images=1, total_instances=2),
        images=[img_res],
        result_json_path="out/result.json",
        tube_correspondence=[sample_corr],
    )
    assert run_res.result_json_path == "out/result.json"
    assert len(run_res.tube_correspondence) == 1

    matched = match_instances_to_tubes(img_res, sample_corr, max_x_dist=120.0)
    assert matched[1][0] is not None and matched[1][0].crop_paths is not None
    assert matched[1][0].crop_paths.t0 == "0_1.jpg"
    assert matched[1][1] is not None and matched[1][1].orig_instance == 0

    assert matched[2][0] is not None and matched[2][0].crop_paths is not None
    assert matched[2][0].crop_paths.t0 == "0_2.jpg"
    assert matched[2][1] is None  # 管2缺失凝胶，但不影响管3的 crop_paths

    assert matched[3][0] is not None and matched[3][0].crop_paths is not None
    assert matched[3][0].crop_paths.t0 == "0_3.jpg"
    assert matched[3][1] is not None and matched[3][1].orig_instance == 1

    extra = _build_extra_features(
        img_res.instances[0],
        image_result=img_res,
        result_json_path="out/result.json",
        correspondence_status="matched",
        crop_paths=sample_corr.tubes[0].crop_paths,
    )
    assert extra["score"] == 0.0
    assert extra["fill_score"] == 0.0
    assert extra["stem"] == "row_01"
    assert extra["result_json_path"] == "out/result.json"
    assert extra["correspondence_status"] == "matched"
    assert "0_1.jpg" in str(extra["crop_paths"])
    assert "t2_instance" not in extra  # None 被安全过滤


def test_convert_empty_tube_without_gel_maps_to_gel_missing_pending_review(tmp_path: Path) -> None:
    """空管 orig_instance=None 应保留 GEL_MISSING 并置 state=None，交由软件判为待复核。"""
    run_dir = tmp_path / "row_01"
    _write_mask(run_dir / "masks" / "row_01_act1_t0_tube_inst2.png", (100, 160), (50, 10, 80, 90))
    img_res = AlgorithmImageResult(
        stem="row_01_act1",
        t0_image_path=str(run_dir / "frames" / "row_01_act1" / "t0.jpg"),
        image_path=str(run_dir / "frames" / "row_01_act1" / "t2.jpg"),
        instances=[
            AlgorithmInstance(
                position=2,
                tube_instance=2,
                orig_instance=None,
                t2_instance=None,
                gel_area=0,
                prediction="negative",
                note="未检测到凝胶，判为阴性",
                mask_path=None,
                x_center=65.0,
            )
        ],
    )
    out = convert_instance_to_tube_analysis(
        2,
        img_res.instances[0],
        run_dir=run_dir,
        image_result=img_res,
        target_shape=(100, 160),
        frame_pair_mode="gel_inspection",
    )
    assert out.status is TubeAnalysisStatus.GEL_MISSING
    assert out.state is None
    assert out.score is None
    assert out.features.gel_missing_before is True
    assert out.features.gel_missing_after is True
    assert out.features.extra["tube_instance"] == 2
    assert out.masks is not None
    assert out.masks.tube_before.any()
    assert out.masks.gel_before is None and out.masks.gel_after is None
    assert out.message == "未检测到凝胶，需人工复核"


def test_convert_review_distinguishes_scored_partial_from_unscored_anomaly(tmp_path: Path) -> None:
    """pred=REVIEW：有得分时为部分凝固（默认阳性），无得分时为图像质量异常（待复核）。"""
    from gelinspect.domain.enums import Interpretation
    from gelinspect.domain.interpretation import GelStateMapping

    run_dir = tmp_path / "row_01"
    _write_mask(run_dir / "masks" / "s_t0_gel_inst0.png", (100, 160), (20, 20, 40, 40))
    _write_mask(run_dir / "masks" / "s_t2_gel_inst0.png", (100, 160), (20, 25, 40, 45))
    _write_mask(run_dir / "masks" / "s_t0_tube_inst0.png", (100, 160), (15, 10, 45, 90))
    _write_mask(run_dir / "masks" / "s_t2_tube_inst0.png", (100, 160), (15, 10, 45, 90))

    scored_inst = AlgorithmInstance(
        position=1, orig_instance=0, t2_instance=0, prediction="REVIEW", score=0.5
    )
    unscored_inst = AlgorithmInstance(
        position=1,
        orig_instance=0,
        t2_instance=0,
        prediction="REVIEW",
        score=None,
        note="试管掩码缺失，无法计算判读得分",
    )
    img_res = AlgorithmImageResult(
        stem="s",
        t0_image_path=str(run_dir / "frames" / "s" / "t0.jpg"),
        image_path=str(run_dir / "frames" / "s" / "t2.jpg"),
        instances=[scored_inst, unscored_inst],
    )
    tr = LetterboxTransform.fit((100, 160), (100, 160))

    scored_out = convert_instance_to_tube_analysis(
        1,
        scored_inst,
        run_dir=run_dir,
        image_result=img_res,
        target_shape=(100, 160),
        transform_before=tr,
        transform_after=tr,
        frame_pair_mode="gel_inspection",
    )
    unscored_out = convert_instance_to_tube_analysis(
        1,
        unscored_inst,
        run_dir=run_dir,
        image_result=img_res,
        target_shape=(100, 160),
        transform_before=tr,
        transform_after=tr,
        frame_pair_mode="gel_inspection",
    )

    mapping = GelStateMapping()
    assert scored_out.status is TubeAnalysisStatus.OK
    assert scored_out.state is GelState.PARTIALLY_GELLED
    assert mapping.interpret(scored_out.status, scored_out.state) is Interpretation.POSITIVE

    assert unscored_out.status is TubeAnalysisStatus.LOW_QUALITY
    assert unscored_out.state is None
    assert (
        mapping.interpret(unscored_out.status, unscored_out.state) is Interpretation.PENDING_REVIEW
    )


def test_vendored_judge_and_visualize_handles_empty_tube_and_vis_tubes_dir(
    tmp_path: Path,
) -> None:
    """验证同步后的 vendored judge_by_features + visualize 输出空管阴性与 vis/tubes/ 裁剪目录。"""
    import cv2
    import numpy as np

    from gelinspect.infrastructure.analysis.gel_inspection.judge_by_features import run_judge
    from gelinspect.infrastructure.analysis.gel_inspection.visualize import run_visualize

    sample_dir = tmp_path / "frames" / "row_01"
    sample_dir.mkdir(parents=True)
    for name in ("t_pre", "t0", "t2"):
        cv2.imwrite(str(sample_dir / f"{name}.jpg"), np.full((120, 200, 3), 180, dtype=np.uint8))

    mask_dir = tmp_path / "masks"
    _write_mask(mask_dir / "row_01_t_pre_tube_inst0.png", (120, 200), (40, 10, 70, 110))
    _write_mask(mask_dir / "row_01_t0_tube_inst0.png", (120, 200), (40, 10, 70, 110))
    _write_mask(mask_dir / "row_01_t2_tube_inst0.png", (120, 200), (40, 10, 70, 110))

    csv_path = tmp_path / "judge_result.csv"
    rows = run_judge(mask_dir, csv_path, ["row_01"])  # type: ignore[no-untyped-call]
    assert len(rows) == 1
    assert rows[0]["position"] == 1
    assert rows[0]["tube_instance"] == 0
    assert rows[0]["t0_instance"] == ""
    assert rows[0]["prediction"] == "negative"
    assert rows[0]["gel_area_t0"] == 0

    corr = [
        {
            "stem": "row_01",
            "matching_method": "left_to_right",
            "status": "matched",
            "t_pre_image_path": str(sample_dir / "t_pre.jpg"),
            "tubes": [
                {
                    "position": 1,
                    "t_pre": {
                        "instance": 0,
                        "x_center": 55.0,
                        "mask_path": str(mask_dir / "row_01_t_pre_tube_inst0.png"),
                    },
                    "t0": {
                        "instance": 0,
                        "x_center": 55.0,
                        "mask_path": str(mask_dir / "row_01_t0_tube_inst0.png"),
                    },
                    "t2": {
                        "instance": 0,
                        "x_center": 55.0,
                        "mask_path": str(mask_dir / "row_01_t2_tube_inst0.png"),
                    },
                }
            ],
        }
    ]
    vis_dir = tmp_path / "vis"
    vis_res = run_visualize(  # type: ignore[no-untyped-call]
        mask_dir, csv_path, tmp_path / "frames", vis_dir, tmp_path / "sorted.csv", corr
    )
    assert not (vis_dir / "originals").exists()
    crop_map = vis_res["tube_crop_paths"][("row_01", 1)]
    assert Path(crop_map["t_pre"]).is_file()
    assert Path(crop_map["t0"]).is_file()
    assert "tubes" in Path(crop_map["t0"]).parts


def test_match_instances_to_tubes_prefers_explicit_tube_instance() -> None:
    """算法给出 tube_instance 时优先按 t0 试管实例号精确匹配，不因 x_center 偏差被丢弃。"""
    from gelinspect.infrastructure.analysis.algorithm_json import (
        SampleTubeCorrespondence,
        TubeCorrespondenceEntry,
        TubeFrameMatch,
        match_instances_to_tubes,
    )

    sample_corr = SampleTubeCorrespondence(
        stem="row_01_act1",
        status="count_mismatch",
        tubes=[
            TubeCorrespondenceEntry(
                position=4,
                t0=TubeFrameMatch(instance=7, x_center=755.3, mask_path="t0_7.png"),
            ),
            TubeCorrespondenceEntry(
                position=5,
                t0=TubeFrameMatch(instance=5, x_center=756.7, mask_path="t0_5.png"),
            ),
        ],
    )
    img_res = AlgorithmImageResult(
        stem="row_01_act1",
        instances=[
            AlgorithmInstance(
                position=4,
                tube_instance=7,
                orig_instance=3,
                prediction="negative",
                score=0.298,
                x_center=1248.9,
            ),
            AlgorithmInstance(
                position=5,
                tube_instance=5,
                orig_instance=7,
                prediction="negative",
                score=0.3796,
                x_center=756.8,
            ),
        ],
    )
    matched = match_instances_to_tubes(img_res, sample_corr, max_x_dist=120.0)
    assert matched[4][1] is not None and matched[4][1].prediction == "negative"
    assert matched[5][1] is not None and matched[5][1].prediction == "negative"
