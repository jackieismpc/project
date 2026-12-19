"""用已有录像重建可移植演示数据目录 ``demo-data/``。

做法：把录像当成相机（``scripts.demo_replay``），用**真实的试验引擎**跑两次灵敏度复核
（各 18 管、3 排）：先用模板服务保存一个可复用的演示模板，再由引擎自己生成试验记录、
逐管结果、掩码、裁剪图和每排录像；跑完再用 ``scripts/export_demo_data`` 导出成相对路径
的演示包。因此数据天然符合当前版本的数据库结构、媒体路径与判读口径，不需要手工改库。

用法::

    uv run python scripts/build_demo_data.py                       # 从 dist/GelInspect/data 重建
    uv run python scripts/build_demo_data.py --sources demo-data   # 用已导出的演示数据再重建

``--sources`` 可以是数据目录（读其 ``videos/<实验>/row_*.mp4``），也可以是只含
``videos/`` 的目录。每次重建都会生成**新的实验标识与当前时间**，旧的演示记录被整体替换。
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from gelinspect.app_context import AppContext, build_app_context  # noqa: E402
from gelinspect.domain.enums import ExperimentType, ReagentKind  # noqa: E402
from gelinspect.domain.state_machine import ExperimentState  # noqa: E402
from gelinspect.domain.templates import BUILTIN_TEMPLATES, ExperimentTemplate  # noqa: E402
from gelinspect.services.config import DEFAULT_CONFIG, parse_config  # noqa: E402
from gelinspect.services.experiment_draft import ExperimentDraft  # noqa: E402
from gelinspect.services.template_service import draft_of  # noqa: E402
from scripts.demo_replay import DemoReplayVideoSource  # noqa: E402
from scripts.export_demo_data import export_demo_bundle  # noqa: E402
from simulation.demo_accounts import DEMO_ACCOUNTS  # noqa: E402
from simulation.reagents import SAMPLE_CODES  # noqa: E402

TEMPLATE_START = BUILTIN_TEMPLATES[ExperimentType.SENSITIVITY_CONFIRMATION]
"""灵敏度复核起始配置（18 管、3 排），用于创建演示模板。"""

TUBES = list(range(1, 19))
"""每份演示记录跑满 18 管。"""

CODES: dict[ReagentKind, str] = {
    ReagentKind.LAL_REAGENT: SAMPLE_CODES["lal_valid"],
    ReagentKind.ENDOTOXIN: SAMPLE_CODES["endotoxin_valid"],
    ReagentKind.WATER: SAMPLE_CODES["water_valid"],
}

FINISHED = (ExperimentState.PENDING_REVIEW, ExperimentState.COMPLETED)
PASSWORDS = {account.username: account.password for account in DEMO_ACCOUNTS}
PASSWORD = PASSWORDS["experimenter"]


def log(message: str) -> None:
    """打印带时间的进度。"""
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def source_groups(sources: Path) -> list[list[Path]]:
    """找出每组录像（一个实验一排一段），按目录名排序。"""
    videos = sources / "videos" if (sources / "videos").is_dir() else sources
    if sorted(videos.glob("row_*.mp4")) or sorted(videos.glob("*.mp4")):
        directories = [videos]
    else:
        directories = sorted(path for path in videos.iterdir() if path.is_dir())
    groups: list[list[Path]] = []
    for directory in directories:
        rows = sorted(directory.glob("row_*.mp4")) or sorted(directory.glob("*.mp4"))
        if len(rows) < 3:
            raise SystemExit(f"{directory} 里少于 3 段录像，无法重建三排记录")
        groups.append(rows[:3])
    if not groups:
        raise SystemExit(f"{videos} 下没有找到实验录像")
    return groups


def build_config(work: Path) -> dict[str, object]:
    """演示重建用的配置：回放源 + 模拟设备 + 真实 ONNX 判读。"""
    config: dict[str, object] = dict(DEFAULT_CONFIG)
    config["data_dir"] = str(work / "data")
    config["video"] = {
        "source": "scripts.demo_replay:DemoReplayVideoSource",
        "device": "sim",
        "width": 1280,
        "height": 1024,
        "fps": 15,
        "snapshot": {
            "settle_s": 0.0,
            "after_span_s": 2.0,
            "wait_timeout_s": 20.0,
            "trigger_mode": "video_algorithm",
        },
        "recorder": {"pre_flip_s": 1.5, "post_flip_s": 3.0, "min_duration_s": 5.0},
    }
    config["device"] = {
        "backend": "simulation.sim_device:SimDevice",
        "options": {
            "time_scale": 1.0,
            "tray_duration_s": 1.0,
            "flip_duration_s": 1.0,
            "settle_duration_s": 2.0,
        },
    }
    config["engine"] = {"incubation_minutes": 60.0, "time_scale": 600.0}
    config["analysis"] = {
        "backend": "gelinspect.infrastructure.analysis.yolo_onnx:YoloOnnxAnalyzer",
        "config_path": "packaging/config/analyzer.yolo_onnx.yaml",
        "timeout_ms": 120000,
    }
    return config


def create_demo_template(context: AppContext) -> ExperimentTemplate:
    """通过模板服务创建并保存演示模板。

    当前版本不再预置内置模板，创建试验必须引用模板库中已保存的模板。

    Args:
        context: 应用上下文。

    Returns:
        已保存的自定义模板。
    """
    admin = context.auth.login("admin", PASSWORDS["admin"])
    template = context.templates.create_template(admin, draft_of(TEMPLATE_START))
    log(f"已创建演示模板 {template.name}（{template.template_id}，{len(template.items)} 管）")
    return template


def run_experiment(
    context: AppContext,
    row_videos: Sequence[Path],
    template: ExperimentTemplate,
    timeout_s: float,
) -> str:
    """用指定录像跑一次 18 管灵敏度复核，等它跑完。"""
    log(f"回放录像：{[path.name for path in row_videos]}")
    DemoReplayVideoSource.set_row_videos(list(row_videos))
    for clip in DemoReplayVideoSource.clips():
        log(
            f"  {clip.path.name}: {clip.count} 帧 @ {clip.fps:.1f} fps，"
            f"t_pre=#{clip.t_pre} t0=#{clip.t0} t2=#{clip.t2}"
        )

    session = context.auth.login("experimenter", PASSWORD)
    draft = ExperimentDraft()
    draft.choose_template(template)
    draft.set_selected(TUBES)
    request = replace(draft.to_request(), reagent_codes=CODES)
    experiment_id = context.experiments.create_experiment(session, request)
    log(f"已创建试验 {experiment_id}，启动引擎")
    context.experiments.start_experiment(session, experiment_id)

    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        snapshot = context.engine.snapshot()
        if snapshot is not None:
            state = f"{snapshot.state.value} 排={[row.phase.value for row in snapshot.rows]}"
            if state != last:
                log(f"  引擎状态：{state}")
                last = state
            if snapshot.state in FINISHED and not snapshot.running:
                break
        time.sleep(0.5)
    else:
        raise SystemExit(f"试验 {experiment_id} 超时未结束")

    if not context.engine.wait(30.0):
        raise SystemExit("引擎线程没有退出")
    stored = context.database.experiments.get(experiment_id)
    if stored is None:
        raise SystemExit(f"试验 {experiment_id} 没有入库")
    log(
        f"试验 {experiment_id} 结束：{stored.state.value}，"
        f"待复核 {len(stored.pending_review_tubes)} 管"
    )
    return experiment_id


def unpack_bundle(bundle: Path, output: Path) -> None:
    """把演示包解压成数据目录。"""
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    with zipfile.ZipFile(bundle) as archive:
        archive.extractall(output)


def main(argv: Iterable[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="用已有录像重建演示数据目录")
    parser.add_argument(
        "--sources",
        type=Path,
        default=ROOT / "dist" / "GelInspect" / "data",
        help="录像来源目录（数据目录或只含 videos/ 的目录）",
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "demo-data", help="输出的演示数据目录"
    )
    parser.add_argument(
        "--work", type=Path, default=ROOT / "build" / "demo-work", help="中间数据目录"
    )
    parser.add_argument("--timeout", type=float, default=900.0, help="单次试验等待上限（秒）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    sources = args.sources.expanduser().resolve()
    output = args.output.expanduser().resolve()
    work = args.work.expanduser().resolve()
    groups = source_groups(sources)
    log(f"找到 {len(groups)} 组录像，来源 {sources}")

    if work.exists():
        shutil.rmtree(work)
    (work / "data").mkdir(parents=True)

    context = build_app_context(parse_config(build_config(work)))
    experiment_ids: list[str] = []
    try:
        template = create_demo_template(context)
        for index, rows in enumerate(groups, start=1):
            log(f"第 {index}/{len(groups)} 次试验")
            experiment_ids.append(run_experiment(context, rows, template, args.timeout))
    finally:
        context.close()

    bundle = work / "demo-records.zip"
    log("导出可移植演示包")
    export_demo_bundle(data_dir=work / "data", output_zip=bundle, experiment_ids=experiment_ids)
    unpack_bundle(bundle, output)

    images = sum(1 for _ in (output / "images").rglob("*") if _.is_file())
    videos = sum(1 for _ in (output / "videos").rglob("*.mp4"))
    log(f"已生成 {output}：实验 {', '.join(experiment_ids)}；图片 {images} 个、录像 {videos} 段")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
