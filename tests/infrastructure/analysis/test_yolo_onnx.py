"""YoloOnnxAnalyzer、vendored gel_inspection 与全链路集成测试。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from gelinspect.domain.enums import GelState, TubeAnalysisStatus
from gelinspect.infrastructure.analysis.gel_inspection.image_utils import (
    read_image,
    write_image,
)
from gelinspect.infrastructure.analysis.gel_inspection.judge_by_features import (
    classify_score,
    score_features,
)
from gelinspect.infrastructure.analysis.gel_inspection.predict_segment import (
    OnnxSessionBundle,
    _inference_providers,
    load_onnx_session,
    run_predict,
)
from gelinspect.infrastructure.analysis.yolo_onnx import (
    YoloOnnxAnalyzer,
    YoloOnnxConfig,
    resolve_model_path,
)
from gelinspect.interfaces.analysis import (
    AnalyzerError,
    CapturedFrame,
    GelAnalyzer,
    RowAnalysisRequest,
    TubeSlot,
    check_row_result,
)

ROOT = Path(__file__).resolve().parents[3]
REAL_MODEL = ROOT / "ckpt" / "gel-seg-v1.onnx"
REAL_CONFIG = ROOT / "packaging" / "config" / "analyzer.yolo_onnx.yaml"


def _make_rect_mask(
    shape: tuple[int, int], x0: int, y0: int, x1: int, y1: int
) -> NDArray[np.uint8]:
    mask = np.zeros(shape, dtype=np.uint8)
    mask[y0:y1, x0:x1] = 255
    return mask


def _dummy_bundle() -> OnnxSessionBundle:
    return OnnxSessionBundle(
        session=object(),
        input_name="images",
        input_height=640,
        input_width=640,
        output_names=["output0", "output1"],
        names={0: "gel", 1: "tube"},
        provider="CPUExecutionProvider",
    )


def _request_from_images(
    before_img: NDArray[np.uint8],
    t0_img: NDArray[np.uint8],
    t2_img: NDArray[np.uint8],
    *,
    tube_nos: list[int],
    row_index: int = 1,
    output_dir: Path | None = None,
) -> RowAnalysisRequest:
    base = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    frames_before = [
        CapturedFrame(image=before_img, captured_at=base + timedelta(milliseconds=100 * i))
        for i in range(3)
    ]
    frames_after = [
        CapturedFrame(image=t0_img, captured_at=base + timedelta(seconds=1)),
        CapturedFrame(image=t0_img, captured_at=base + timedelta(seconds=2)),
        CapturedFrame(image=t2_img, captured_at=base + timedelta(seconds=3)),
    ]
    return RowAnalysisRequest(
        experiment_id="exp-onnx-test",
        row_index=row_index,
        tubes=[TubeSlot.from_tube_no(n) for n in tube_nos],
        frames_before=frames_before,
        frames_after=frames_after,
        output_dir=output_dir,
        flip_angle_deg=180.0,
    )


def _install_stub_predict(
    monkeypatch: pytest.MonkeyPatch,
    masks_by_frame: dict[str, tuple[list[NDArray[np.uint8]], list[NDArray[np.uint8]]]],
) -> None:
    """用确定性掩码写入替换 ONNX 推理，完整覆盖 GelInspector 判定、可视化与 JSON 适配。"""
    import gelinspect.infrastructure.analysis.gel_inspection.inspector as insp_mod
    import gelinspect.infrastructure.analysis.yolo_onnx as yolo_mod

    monkeypatch.setattr(yolo_mod, "load_onnx_session", lambda *_a, **_kw: _dummy_bundle())

    def _fake_run_predict(
        model_path: Any,
        source: list[str],
        mask_dir: Path,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        del model_path
        mask_dir = Path(mask_dir)
        mask_dir.mkdir(parents=True, exist_ok=True)
        saved = 0
        for raw in source:
            img_path = Path(raw)
            stem = f"{img_path.parent.name}_{img_path.stem}"
            gels, tubes = masks_by_frame.get(img_path.stem, ([], []))
            for idx, mask in enumerate(gels):
                assert write_image(mask_dir / f"{stem}_gel_inst{idx}.png", mask)
                saved += 1
            for idx, mask in enumerate(tubes):
                assert write_image(mask_dir / f"{stem}_tube_inst{idx}.png", mask)
                saved += 1
        return {"saved_masks": saved, "mask_dir": str(mask_dir)}

    monkeypatch.setattr(insp_mod, "run_predict", _fake_run_predict)


def test_feature_scoring_and_thresholds_match_gel_inspection() -> None:
    fill_s, height_s, flat_s, total = score_features(0.12, 0.50, 0.0)
    assert (fill_s, height_s, flat_s) == (1.0, 1.0, 1.0)
    assert total == pytest.approx(1.0)
    assert classify_score(0.606) == "positive"
    assert classify_score(0.6001) == "positive"
    assert classify_score(0.600) == "negative"
    assert classify_score(0.595) == "negative"
    assert classify_score(0.594) == "negative"


def test_vendored_judge_boundaries_and_merge_tube_fragments(tmp_path: Path) -> None:
    from gelinspect.infrastructure.analysis.gel_inspection.judge_by_features import run_judge
    from gelinspect.infrastructure.analysis.gel_inspection.predict_segment import (
        _merge_tube_fragments,
    )

    # _merge_tube_fragments 合并横向接近的碎片，保留间隔较大的独立试管
    shape = (100, 300)
    frag_a = {"mask": _make_rect_mask(shape, 20, 10, 50, 90) > 0, "conf": 0.8, "index": 0}
    frag_b = {"mask": _make_rect_mask(shape, 30, 10, 60, 90) > 0, "conf": 0.9, "index": 1}
    other = {"mask": _make_rect_mask(shape, 180, 10, 220, 90) > 0, "conf": 0.7, "index": 2}
    merged = _merge_tube_fragments([frag_a, frag_b, other])
    assert len(merged) == 2
    assert merged[0]["conf"] == pytest.approx(0.9)

    # run_judge：正常复核区间边界与缺少试管掩码场景
    mask_dir = tmp_path / "masks"
    mask_dir.mkdir()
    # 管1：有 t0/t2 凝胶，无任何试管掩码 -> 暂判 negative + review_required=True
    assert write_image(
        mask_dir / "s1_t0_gel_inst0.png", _make_rect_mask(shape, 20, 20, 50, 50)
    )
    assert write_image(
        mask_dir / "s1_t2_gel_inst0.png", _make_rect_mask(shape, 20, 25, 50, 55)
    )
    rows = run_judge(mask_dir, tmp_path / "judge.csv", ["s1"])  # type: ignore[no-untyped-call]
    assert len(rows) == 1
    assert rows[0]["prediction"] == "negative"
    assert rows[0]["review_required"] is True
    assert rows[0]["score"] == ""
    assert "暂判阴性，需人工复核" in rows[0]["reason"]


def test_analyzer_lifecycle_and_all_status_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_file = tmp_path / "dummy.onnx"
    model_file.write_bytes(b"onnx-stub")
    shape = (240, 640)
    before_img = np.full((*shape, 3), 20, dtype=np.uint8)
    t0_img = np.full((*shape, 3), 30, dtype=np.uint8)
    t2_img = np.full((*shape, 3), 40, dtype=np.uint8)
    t0_img[0, 0] = 200
    t2_img[0, 0] = 210

    # 管1 (x~60): 正常阳性（饱满+高度0.5+平底）
    # 管2 (x~200): t2 缺凝胶 -> GEL_MISSING + state=NOT_GELLED + review_required=False
    # 管3 (x~340): 无凝胶空管 -> GEL_MISSING + state=NOT_GELLED + review_required=False
    # 管4: 完全未检出 -> TUBE_NOT_FOUND
    tube1 = _make_rect_mask(shape, 15, 10, 105, 190)
    tube2 = _make_rect_mask(shape, 155, 10, 245, 190)
    tube3 = _make_rect_mask(shape, 295, 10, 385, 190)
    _install_stub_predict(
        monkeypatch,
        {
            "t_pre": ([], [tube1, tube2, tube3]),
            "t0": (
                [
                    _make_rect_mask(shape, 20, 20, 100, 70),
                    _make_rect_mask(shape, 160, 20, 240, 70),
                ],
                [tube1, tube2, tube3],
            ),
            "t2": (
                [_make_rect_mask(shape, 20, 20, 100, 65)],
                [tube1, tube2, tube3],
            ),
        },
    )

    analyzer = YoloOnnxAnalyzer(model_path=model_file)
    assert isinstance(analyzer, GelAnalyzer)

    out_dir = tmp_path / "persisted_run"
    req = _request_from_images(
        before_img, t0_img, t2_img, tube_nos=[1, 2, 3, 4], output_dir=out_dir
    )
    with pytest.raises(AnalyzerError):
        analyzer.analyze_row(req)

    info = analyzer.load(None)
    assert "dummy" in info.model_version
    assert info.thresholds is not None
    assert (info.thresholds.not_gelled_max, info.thresholds.fully_gelled_min) == (0.595, 0.605)

    result = analyzer.analyze_row(req)
    assert check_row_result(req, result) == []
    assert result.output_dir == out_dir
    assert result.result_json_path == out_dir / "result.json"
    assert result.result_json_path.is_file()

    by_no = {t.tube_no: t for t in result.tubes}

    assert by_no[1].status is TubeAnalysisStatus.OK
    assert by_no[1].state is GelState.FULLY_GELLED
    assert by_no[1].features.extra["frame_pair_mode"] == "post_flip_span"
    assert by_no[1].features.extra["result_json_path"] == str(out_dir / "result.json")
    assert "crop_paths" in by_no[1].features.extra
    assert by_no[1].masks is not None

    assert by_no[2].status is TubeAnalysisStatus.GEL_MISSING
    assert by_no[2].state is GelState.NOT_GELLED
    assert by_no[2].review_required is False
    assert by_no[2].message == "t2帧未检测到匹配凝胶，判为阴性"
    assert by_no[2].features.gel_missing_after is True
    assert by_no[2].features.area_after is None
    assert by_no[2].features.delta_area_pct is None

    assert by_no[3].status is TubeAnalysisStatus.GEL_MISSING
    assert by_no[3].state is GelState.NOT_GELLED
    assert by_no[3].review_required is False
    assert by_no[3].message == "未检测到凝胶，判为阴性"
    assert by_no[3].masks is not None
    assert "crop_paths" in by_no[3].features.extra

    assert by_no[4].status is TubeAnalysisStatus.TUBE_NOT_FOUND
    assert by_no[4].state is GelState.NOT_GELLED
    assert by_no[4].review_required is True
    assert by_no[4].masks is None

    # 常量黑帧不抛异常，统一返回 LOW_QUALITY
    black = np.zeros((*shape, 3), dtype=np.uint8)
    black_req = _request_from_images(black, black, black, tube_nos=[1, 2])
    black_res = analyzer.analyze_row(black_req)
    assert check_row_result(black_req, black_res) == []
    assert all(t.status is TubeAnalysisStatus.LOW_QUALITY for t in black_res.tubes)

    analyzer.close()
    analyzer.close()
    with pytest.raises(AnalyzerError):
        analyzer.analyze_row(req)


def test_video_mode_no_motion_returns_low_quality_and_missing_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gelinspect.infrastructure.analysis.yolo_onnx as yolo_mod

    model_file = tmp_path / "dummy.onnx"
    model_file.write_bytes(b"onnx-stub")
    monkeypatch.setattr(yolo_mod, "load_onnx_session", lambda *_a, **_kw: _dummy_bundle())

    analyzer = YoloOnnxAnalyzer(model_path=model_file)
    analyzer.load(None)

    missing_video = tmp_path / "missing.mp4"
    req_missing = RowAnalysisRequest(
        experiment_id="exp-vid",
        row_index=1,
        tubes=[TubeSlot.from_tube_no(1)],
        video_path=missing_video,
    )
    with pytest.raises(AnalyzerError):
        analyzer.analyze_row(req_missing)

    static_video = tmp_path / "中文视频_static.mp4"
    static_video.write_bytes(b"fake")
    from gelinspect.infrastructure.analysis.gel_inspection.inspector import GelInspector

    monkeypatch.setattr(
        GelInspector,
        "run_video",
        lambda _self, _vp: (_ for _ in ()).throw(
            ValueError("视频中未检测到有效动作，无法切分样本")
        ),
    )
    req_static = RowAnalysisRequest(
        experiment_id="exp-vid",
        row_index=1,
        tubes=[TubeSlot.from_tube_no(1), TubeSlot.from_tube_no(2)],
        video_path=static_video,
    )
    res_static = analyzer.analyze_row(req_static)
    assert check_row_result(req_static, res_static) == []
    assert all(t.status is TubeAnalysisStatus.LOW_QUALITY for t in res_static.tubes)
    analyzer.close()


def test_onnx_session_bundle_and_non_ascii_run_predict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import onnxruntime as ort

    model_file = tmp_path / "模型_fake.onnx"
    model_file.write_bytes(b"fake")

    @dataclass
    class _Node:
        name: str
        shape: list[Any]

    @dataclass
    class _Meta:
        custom_metadata_map: dict[str, str]

    class _FakeSession:
        def __init__(self) -> None:
            self._pred = np.zeros((1, 4 + 2 + 32, 2), dtype=np.float32)
            self._pred[0, :4, 0] = [320.0, 200.0, 80.0, 60.0]
            self._pred[0, 4, 0] = 0.95
            self._pred[0, 6:, 0] = 1.0
            self._pred[0, :4, 1] = [320.0, 260.0, 100.0, 220.0]
            self._pred[0, 5, 1] = 0.96
            self._pred[0, 6:, 1] = 1.0
            self._proto = np.ones((1, 32, 160, 160), dtype=np.float32)

        def get_inputs(self) -> list[_Node]:
            return [_Node("images", [1, 3, 640, 640])]

        def get_outputs(self) -> list[_Node]:
            return [_Node("output0", [1, 38, 2]), _Node("output1", [1, 32, 160, 160])]

        def get_modelmeta(self) -> _Meta:
            return _Meta(custom_metadata_map={"names": "{0: 'gel', 1: 'tube'}"})

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

        def run(self, _outputs: list[str], _inputs: dict[str, Any]) -> list[Any]:
            return [self._pred, self._proto]

    monkeypatch.setattr(ort, "InferenceSession", lambda *_a, **_kw: _FakeSession())
    bundle = load_onnx_session(model_file, device="cpu", intra_op_num_threads=2)
    assert bundle.names == {0: "gel", 1: "tube"}
    assert bundle.provider == "CPUExecutionProvider"

    img_dir = tmp_path / "样本目录"
    img_dir.mkdir()
    img_path = img_dir / "t0.jpg"
    assert write_image(img_path, np.full((480, 640, 3), 80, dtype=np.uint8))
    assert read_image(img_path) is not None

    mask_dir = tmp_path / "掩码输出"
    out = run_predict(
        model_file,
        [img_path],
        mask_dir,
        conf=0.65,
        session_bundle=bundle,
    )
    assert out["saved_masks"] == 2
    assert (mask_dir / "样本目录_t0_gel_inst0.png").is_file()
    assert (mask_dir / "样本目录_t0_tube_inst0.png").is_file()


def test_segment_conf_default_matches_gel_inspection_spec() -> None:
    """默认置信度与正式配置文件应与 yolov8seg_tubegel/gel_inspection 一致（0.65）。"""
    import yaml

    from gelinspect.infrastructure.analysis.yolo_onnx import SegmentConfig, YoloOnnxConfig

    assert SegmentConfig().conf == 0.65
    cfg_raw = yaml.safe_load(REAL_CONFIG.read_text(encoding="utf-8"))
    cfg = YoloOnnxConfig.model_validate(cfg_raw)
    assert cfg.segment.conf == 0.65


def test_gel_inspector_build_payload_preserves_bool_review_required(tmp_path: Path) -> None:
    """回归测试：judge_by_features 返回 bool 型 review_required=True 时，result.json 不得丢失。"""
    from gelinspect.infrastructure.analysis.gel_inspection.inspector import GelInspector

    inspector = GelInspector(
        model_path=None,
        output_dir=str(tmp_path),
        run_id="review_bool_check",
        session_bundle=_dummy_bundle(),
    )
    judge_rows = [
        {
            "stem": "sample_1",
            "position": 1,
            "tube_instance": 0,
            "t0_instance": 0,
            "t2_instance": 0,
            "gel_area_t0": 1200,
            "fill_ratio_t0": 0.1,
            "height_norm_t2": 0.5,
            "curvature_t2": 0.15,
            "fill_score": 1.0,
            "height_score": 1.0,
            "flatness_score": 0.0,
            "score": 0.6,
            "prediction": "negative",
            "review_required": True,
            "reason": "边界复核",
        }
    ]
    (tmp_path / "t0.jpg").write_bytes(b"")
    (tmp_path / "t2.jpg").write_bytes(b"")
    vis_result = {
        "sorted_rows": [
            {
                "stem": "sample_1",
                "t0_instance": "0",
                "tube_instance": "0",
                "x_center": 120.5,
            }
        ],
        "image_map": {"sample_1": tmp_path / "t2.jpg"},
        "vis_map": {"sample_1": tmp_path / "vis.jpg"},
        "tube_crop_paths": {},
    }
    payload = inspector._build_payload(judge_rows, vis_result)
    assert payload["summary"]["review"] == 1
    assert payload["images"][0]["instances"][0]["review_required"] is True


def test_end_to_end_pipeline_engine_yolo_onnx_and_media_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """打通视频流 -> 抓帧 -> 引擎 -> YoloOnnxAnalyzer -> 掩码归档 -> MediaService 全链路。"""
    from gelinspect.app_context import build_app_context
    from gelinspect.domain.enums import ReagentKind
    from gelinspect.services.config import parse_config
    from gelinspect.services.experiment_draft import ExperimentDraft, NewExperimentRequest

    model_file = tmp_path / "e2e.onnx"
    model_file.write_bytes(b"e2e-stub")
    algo_cfg = tmp_path / "analyzer.yaml"
    algo_cfg.write_text(
        f"model_path: {model_file.as_posix()!r}\nframe_pair_mode: 'post_flip_span'\n",
        encoding="utf-8",
    )

    shape = (360, 640)
    _install_stub_predict(
        monkeypatch,
        {
            "t_pre": ([], [_make_rect_mask(shape, 35, 30, 125, 220)]),
            "t0": (
                [_make_rect_mask(shape, 40, 40, 120, 90)],
                [_make_rect_mask(shape, 35, 30, 125, 220)],
            ),
            "t2": (
                [_make_rect_mask(shape, 40, 40, 120, 85)],
                [_make_rect_mask(shape, 35, 30, 125, 220)],
            ),
        },
    )

    cfg = parse_config(
        {
            "data_dir": str(tmp_path / "data"),
            "analysis": {
                "backend": "gelinspect.infrastructure.analysis.yolo_onnx:YoloOnnxAnalyzer",
                "config_path": str(algo_cfg),
                "timeout_ms": 5000,
            },
            "video": {
                "source": "simulation.sim_video:SimVideoSource",
                "device": "sim",
                "width": 640,
                "height": 360,
                "fps": 20,
                "snapshot": {"settle_s": 0.0, "after_span_s": 0.2, "wait_timeout_s": 5.0},
            },
            "device": {
                "backend": "simulation.sim_device:SimDevice",
                "options": {
                    "time_scale": 600.0,
                    "tray_duration_s": 0.0,
                    "flip_duration_s": 0.0,
                    "settle_duration_s": 0.0,
                },
            },
            "engine": {"incubation_minutes": 0.01, "time_scale": 600.0},
            "bootstrap": {"hook": "simulation.demo_accounts:DemoAccounts"},
            "traceability": {
                "parser": {"backend": "simulation.reagents:SimReagentCodeParser"},
                "registry": {"backend": "simulation.reagents:SimReagentRegistry"},
                "government": {"backend": "simulation.reagents:SimTraceabilityClient"},
            },
        },
        base_dir=ROOT,
    )
    ctx = build_app_context(cfg)
    try:
        from gelinspect.infrastructure.db import seed_builtin_templates

        seed_builtin_templates(ctx.database)
        assert isinstance(ctx.analyzer, YoloOnnxAnalyzer)
        session = ctx.auth.login("analyst", "Gel@1234")
        tpl = ctx.templates.get_template(session, "builtin.limit").template
        draft = ExperimentDraft()
        draft.choose_template(tpl)
        draft.set_selected(range(1, len(tpl.items) + 1))
        base = draft.to_request()
        codes = {
            ReagentKind.LAL_REAGENT: "GL-LAL-0.25|LAL2606A|lal_reagent|20991231|0001",
            ReagentKind.ENDOTOXIN: "GL-CSE-10|CSE2605A|endotoxin|20991231|0001",
            ReagentKind.WATER: "GL-BET-W|WAT2607A|water|20991231|0001",
        }
        experiment_id = ctx.experiments.create_experiment(
            session, NewExperimentRequest(base.template_id, base.assignments, codes)
        )
        ctx.experiments.start_experiment(session, experiment_id)
        assert ctx.engine.wait(30.0)

        exp = ctx.database.experiments.get(experiment_id)
        assert exp is not None
        res = exp.results.get(1)
        assert res is not None
        assert res.analysis_status is TubeAnalysisStatus.OK
        extra = res.features.get("extra")
        assert isinstance(extra, dict)
        assert extra["frame_pair_mode"] == "post_flip_span"

        imgs = ctx.media.tube_images(session, experiment_id, 1, post_flip_span=True)
        assert imgs.before is not None and imgs.after is not None
        assert imgs.after_initial is not None
        assert len(imgs.sequence_before) == 3 and len(imgs.sequence_after) == 3
    finally:
        ctx.close()


def test_config_validation_provider_and_model_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import onnxruntime as ort
    from pydantic import ValidationError

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["CPUExecutionProvider"])
    assert _inference_providers("cpu") == ["CPUExecutionProvider"]
    assert _inference_providers("auto") == ["CPUExecutionProvider"]

    with pytest.raises(ValidationError):
        YoloOnnxConfig(slot_x_centers=[1.0, 2.0])
    with pytest.raises(ValidationError):
        YoloOnnxConfig(roi_x_range=(500.0, 100.0))

    deploy = tmp_path / "deploy"
    (deploy / "config").mkdir(parents=True)
    (deploy / "ckpt").mkdir(parents=True)
    cfg_file = deploy / "config" / "analyzer.yolo_onnx.yaml"
    cfg_file.write_text("model_path: 'ckpt/custom-external.onnx'\n", encoding="utf-8")
    expected_ckpt = deploy / "ckpt" / "custom-external.onnx"
    expected_ckpt.write_bytes(b"onnx")
    assert resolve_model_path("ckpt/custom-external.onnx", cfg_file) == expected_ckpt


def test_slot_mapping_position_and_grid_align_with_plate_holes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_file = tmp_path / "dummy.onnx"
    model_file.write_bytes(b"onnx-stub")
    shape = (240, 800)
    before_img = np.full((*shape, 3), 20, dtype=np.uint8)
    t0_img = np.full((*shape, 3), 30, dtype=np.uint8)
    t2_img = np.full((*shape, 3), 40, dtype=np.uint8)
    t0_img[0, 0] = 200
    t2_img[0, 0] = 210

    gels_t0: list[NDArray[np.uint8]] = []
    gels_t2: list[NDArray[np.uint8]] = []
    tubes: list[NDArray[np.uint8]] = []
    for hole in range(1, 6):
        cx = 50 + (hole - 1) * 100
        tubes.append(_make_rect_mask(shape, cx - 35, 10, cx + 35, 190))
        if hole % 2 == 1:
            gels_t0.append(_make_rect_mask(shape, cx - 30, 20, cx + 30, 70))
            gels_t2.append(_make_rect_mask(shape, cx - 30, 30, cx + 30, 66))
        else:
            gels_t0.append(_make_rect_mask(shape, cx - 10, 20, cx + 10, 25))
            gels_t2.append(_make_rect_mask(shape, cx - 30, 160, cx + 30, 175))

    _install_stub_predict(
        monkeypatch,
        {
            "t_pre": ([], tubes),
            "t0": (gels_t0, tubes),
            "t2": (gels_t2, tubes),
        },
    )

    cfg_pos = tmp_path / "pos.yaml"
    cfg_pos.write_text(f"model_path: {model_file}\nslot_mapping: position\n", encoding="utf-8")
    analyzer = YoloOnnxAnalyzer()
    analyzer.load(cfg_pos)
    req = _request_from_images(before_img, t0_img, t2_img, tube_nos=[10, 13], row_index=2)
    res = analyzer.analyze_row(req)
    assert check_row_result(req, res) == []
    by_no = {t.tube_no: t for t in res.tubes}
    assert by_no[10].state is GelState.NOT_GELLED
    assert by_no[10].features.extra["algo_position"] == 2
    assert by_no[10].features.extra["hole_index"] == 2
    assert by_no[13].state is GelState.FULLY_GELLED
    assert by_no[13].features.extra["algo_position"] == 5
    analyzer.close()

    _install_stub_predict(
        monkeypatch,
        {
            "t_pre": (
                [],
                [
                    _make_rect_mask(shape, 115, 10, 185, 190),
                    _make_rect_mask(shape, 515, 10, 585, 190),
                ],
            ),
            "t0": (
                [
                    _make_rect_mask(shape, 120, 20, 180, 70),
                    _make_rect_mask(shape, 520, 20, 580, 70),
                ],
                [
                    _make_rect_mask(shape, 115, 10, 185, 190),
                    _make_rect_mask(shape, 515, 10, 585, 190),
                ],
            ),
            "t2": (
                [
                    _make_rect_mask(shape, 120, 30, 180, 66),
                    _make_rect_mask(shape, 520, 30, 580, 66),
                ],
                [
                    _make_rect_mask(shape, 115, 10, 185, 190),
                    _make_rect_mask(shape, 515, 10, 585, 190),
                ],
            ),
        },
    )
    cfg_grid = tmp_path / "grid.yaml"
    cfg_grid.write_text(
        f"model_path: {model_file}\n"
        "slot_mapping: grid\n"
        "slot_x_centers: [50, 150, 250, 350, 450, 550, 650, 750]\n"
        "max_slot_x_dist: 40.0\n",
        encoding="utf-8",
    )
    grid_analyzer = YoloOnnxAnalyzer()
    grid_analyzer.load(cfg_grid)
    req_grid = _request_from_images(before_img, t0_img, t2_img, tube_nos=[1, 2, 6], row_index=1)
    res_grid = grid_analyzer.analyze_row(req_grid)
    assert check_row_result(req_grid, res_grid) == []
    by_grid = {t.tube_no: t for t in res_grid.tubes}
    assert by_grid[1].status is TubeAnalysisStatus.TUBE_NOT_FOUND
    assert by_grid[1].state is GelState.NOT_GELLED
    assert by_grid[1].review_required is True
    assert by_grid[2].status is TubeAnalysisStatus.OK
    assert by_grid[6].status is TubeAnalysisStatus.OK
    grid_analyzer.close()
