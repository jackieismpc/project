"""``video_algorithm`` 录像直通算法模式与基于 MP4 的重启离线重试测试。"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from gelinspect.domain.enums import GelState, TubeAnalysisStatus
from gelinspect.domain.state_machine import ExperimentState as S
from gelinspect.interfaces.analysis import (
    AnalyzerError,
    AnalyzerInfo,
    GelFeatures,
    RowAnalysisRequest,
    RowAnalysisResult,
    TubeAnalysis,
    TubeMasks,
)
from gelinspect.interfaces.storage import MediaKind
from gelinspect.services.experiment_engine import ExperimentEngine
from gelinspect.services.video.config import RecorderConfig, SnapshotConfig, VideoPipelineConfig
from gelinspect.services.video.paths import sha256_file
from tests.services.engine_helpers import (
    EXP_ID,
    OPERATOR,
    WAIT_S,
    Harness,
    eventually,
    fast_config,
    make_harness,
    tubes_of_rows,
)


class _VideoAlgorithmAnalyzer:
    """模拟 GelInspector.run_video() 落盘标准目录并支持失败重跑。"""

    def __init__(self, *, fail_first: bool = False) -> None:
        self.fail_first = fail_first
        self.requests: list[RowAnalysisRequest] = []

    def load(self, config_path: Path | None) -> AnalyzerInfo:
        return AnalyzerInfo(model_version="gel-seg-v1", config_version="yolo-onnx-v1")

    def analyze_row(self, request: RowAnalysisRequest) -> RowAnalysisResult:
        self.requests.append(request)
        assert request.video_path is not None and request.video_path.is_file()
        assert request.output_dir is not None
        if self.fail_first and len(self.requests) == 1:
            raise AnalyzerError("模拟视频分析首次失败")

        out_dir = request.output_dir
        stem = f"{request.video_path.stem}_act1"
        originals_dir = out_dir / "vis" / "originals" / stem
        originals_dir.mkdir(parents=True, exist_ok=True)
        for frame_name in ("t_pre", "t0", "t2"):
            cv2.imwrite(
                str(originals_dir / f"{frame_name}.jpg"),
                np.full((60, 120, 3), 100, dtype=np.uint8),
            )
        mask = np.zeros((60, 120), dtype=np.uint8)
        mask[10:50, 10:30] = 255
        tubes: list[TubeAnalysis] = []
        for idx, slot in enumerate(request.tubes, start=1):
            tube_dir = originals_dir / "tubes" / f"tube_{idx:02d}"
            tube_dir.mkdir(parents=True, exist_ok=True)
            t_pre_crop = tube_dir / "t_pre.jpg"
            t0_crop = tube_dir / "t0.jpg"
            cv2.imwrite(str(t_pre_crop), np.full((60, 24, 3), 90, dtype=np.uint8))
            cv2.imwrite(str(t0_crop), np.full((60, 24, 3), 150, dtype=np.uint8))
            tubes.append(
                TubeAnalysis(
                    tube_no=slot.tube_no,
                    status=TubeAnalysisStatus.OK,
                    state=GelState.FULLY_GELLED,
                    score=0.91,
                    confidence=0.95,
                    features=GelFeatures(
                        area_before=1200.0,
                        area_after=1180.0,
                        extra={
                            "frame_pair_mode": "gel_inspection",
                            "fill_ratio_t0": 0.25,
                            "height_norm_t2": 0.5,
                            "curvature_t2": 0.02,
                            "fill_score": 1.0,
                            "height_score": 1.0,
                            "flatness_score": 0.8667,
                            "crop_paths": json.dumps(
                                {"t_pre": str(t_pre_crop), "t0": str(t0_crop)},
                                ensure_ascii=False,
                            ),
                            "correspondence_status": "matched",
                        },
                    ),
                    masks=TubeMasks(
                        tube_before=mask,
                        tube_after=mask,
                        gel_before=mask,
                        gel_after=mask,
                    ),
                )
            )
        result_json = out_dir / "result.json"
        result_json.write_text(
            json.dumps({"summary": {"total_images": 1, "total_instances": len(tubes)}}),
            encoding="utf-8",
        )
        return RowAnalysisResult(
            analyzer_info=AnalyzerInfo(model_version="gel-seg-v1", config_version="yolo-onnx-v1"),
            elapsed_ms=25.0,
            tubes=tubes,
            output_dir=out_dir,
            result_json_path=result_json,
        )

    def close(self) -> None:
        return None


def _video_pipeline_cfg(data_dir: Path, source_cfg: object) -> VideoPipelineConfig:
    return VideoPipelineConfig(
        data_dir=data_dir,
        source=source_cfg,  # type: ignore[arg-type]
        snapshot=SnapshotConfig(trigger_mode="video_algorithm"),
        recorder=RecorderConfig(pre_flip_s=0.0, post_flip_s=0.0, min_duration_s=0.1),
    )


def _make_video_harness(tmp_path: Path, analyzer: _VideoAlgorithmAnalyzer) -> Harness:
    h = make_harness(tmp_path, tubes_of_rows(1))
    assert h.engine.shutdown(WAIT_S)
    h.engine = ExperimentEngine(
        h.device,
        h.pipeline,
        analyzer,
        h.database,
        config=fast_config(),
        schedule_clock=h.schedule,
        on_event=h.log,
    )
    h.pipeline.reconfigure(
        h.source,
        _video_pipeline_cfg(h.pipeline.config.data_dir, h.pipeline.config.source),
    )
    return h


def test_video_algorithm_mode_records_mp4_and_persists_algorithm_media(tmp_path: Path) -> None:
    analyzer = _VideoAlgorithmAnalyzer()
    h = _make_video_harness(tmp_path, analyzer)
    try:
        h.save_and_start()
        h.incubating()
        h.fire_rows()
        h.finished()
        stored = h.stored()
        assert stored.state is S.COMPLETED
        assert len(analyzer.requests) == 1
        req = analyzer.requests[0]
        assert req.video_path is not None and req.video_path.suffix == ".mp4"
        assert req.frames_before == [] and req.frames_after == []
        assert req.output_dir is not None and req.output_dir.is_dir()

        res1 = stored.results[1]
        assert res1.features["fill_ratio_t0"] == 0.25
        assert res1.features["flatness_score"] == 0.8667
        assert isinstance(res1.features["crop_paths"], str)

        media_files = h.database.media.list_for_experiment(EXP_ID)
        videos = [m for m in media_files if m.kind is MediaKind.VIDEO]
        images = [m for m in media_files if m.kind is MediaKind.IMAGE]
        assert len(videos) == 1
        assert any(Path(m.path).name == "t_pre.jpg" for m in images)
        assert any(Path(m.path).name == "t0.jpg" for m in images)
        assert not any(Path(m.path).name.startswith("mask_t") for m in images)
    finally:
        h.close()


def test_video_algorithm_mode_recovers_after_restart_from_mp4(tmp_path: Path) -> None:
    analyzer = _VideoAlgorithmAnalyzer(fail_first=True)
    h = _make_video_harness(tmp_path, analyzer)
    try:
        h.save_and_start()
        h.incubating()
        h.fire_rows()
        assert eventually(lambda: h.stored().state is S.FAULTED)
        videos = h.database.media.list_for_experiment(EXP_ID, kind=MediaKind.VIDEO)
        assert len(videos) == 1
        assert sha256_file(Path(videos[0].path)) == videos[0].sha256

        engine = ExperimentEngine(
            h.device,
            h.pipeline,
            analyzer,
            h.database,
            config=fast_config(),
            schedule_clock=h.schedule,
            on_event=h.log,
        )
        assert engine.retryable_rows(EXP_ID) == (1,)
        engine.retry_interrupted(EXP_ID, OPERATOR)
        assert eventually(lambda: h.stored().state is S.COMPLETED)
        assert len(analyzer.requests) == 2
    finally:
        h.close()


def test_inter_row_buffer_emits_capture_stages_between_rows(tmp_path: Path) -> None:
    """多排读数配置 inter_row_buffer_s 后，排间发出 SWITCHING 换排缓冲与采集子阶段事件。"""
    from gelinspect.services.engine_types import CaptureStage, CaptureStageChanged
    from gelinspect.ui.pages.tube_detail_page import _is_gel_inspection_result, _tube_crop_paths

    analyzer = _VideoAlgorithmAnalyzer()
    h = make_harness(tmp_path, tubes_of_rows(1, 2))
    assert h.engine.shutdown(WAIT_S)
    cfg = fast_config().model_copy(update={"inter_row_buffer_s": 0.15})
    h.engine = ExperimentEngine(
        h.device,
        h.pipeline,
        analyzer,
        h.database,
        config=cfg,
        schedule_clock=h.schedule,
        on_event=h.log,
    )
    h.pipeline.reconfigure(
        h.source,
        _video_pipeline_cfg(h.pipeline.config.data_dir, h.pipeline.config.source),
    )
    try:
        h.save_and_start()
        h.incubating()
        h.fire_rows()
        h.finished()
        stored = h.stored()
        assert stored.state is S.COMPLETED
        assert len(analyzer.requests) == 2

        stage_events = [
            e for e in h.log.of(CaptureStageChanged) if isinstance(e, CaptureStageChanged)
        ]
        stages = [e.stage for e in stage_events]
        assert CaptureStage.PRE_FLIP in stages
        assert CaptureStage.FLIPPING in stages
        assert CaptureStage.POST_FLIP in stages
        switching = [e for e in stage_events if e.stage is CaptureStage.SWITCHING]
        assert switching, "多排之间应发出 SWITCHING 换排缓冲事件"
        assert switching[0].row_index == 1
        assert switching[0].next_row_index == 2

        # 验证单管页能正确解析 JSON 字符串形式的 crop_paths 并识别为 gel_inspection 结果
        res1 = stored.results[1]
        parsed_crops = _tube_crop_paths(res1)
        assert parsed_crops is not None and "t_pre" in parsed_crops and "t0" in parsed_crops
        assert _is_gel_inspection_result(res1) is True
    finally:
        h.close()
