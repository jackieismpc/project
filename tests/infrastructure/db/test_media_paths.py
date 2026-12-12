"""媒体目录搬迁后，读取路径与回放哈希仍然有效。"""

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select, update

from gelinspect.domain.entities import FeatureValue
from gelinspect.infrastructure.db import open_database
from gelinspect.infrastructure.db.media_paths import MediaPaths
from gelinspect.infrastructure.db.models import MediaFileRow, TubeResultRow
from gelinspect.interfaces.storage import MediaFile, MediaKind

from .conftest import T0, make_experiment, make_result


@pytest.mark.parametrize("transaction", [False, True])
def test_media_survives_data_directory_move(tmp_path: Path, transaction: bool) -> None:
    original = tmp_path / "original"
    video = original / "videos/E1/row_01.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"recording")
    db = open_database(original / "gelinspect.db")
    db.experiments.save(make_experiment())
    media = MediaFile("v1", "E1", MediaKind.VIDEO, str(video), "a" * 64, T0, 1)
    if transaction:
        with db.unit_of_work() as uow:
            uow.media.add(media)
            assert uow.media.get("v1") == media
    else:
        db.media.add(media)
    with db.session() as session:
        assert session.scalar(select(MediaFileRow.path)) == "videos/E1/row_01.mp4"
    db.media.set_purge_state(media, "pending", T0)
    db.close()
    moved = tmp_path / "新位置"
    shutil.move(original, moved)
    db = open_database(moved / "gelinspect.db")
    try:
        expected = replace(media, path=str(moved / "videos/E1/row_01.mp4"))
        assert db.media.get("v1") == expected
        assert db.media.list_for_experiment("E1") == [expected]
        assert Path(expected.path).read_bytes() == b"recording"
        assert db.media.purge_record_matches(expected)
    finally:
        db.close()


@pytest.mark.parametrize(
    "old",
    [
        "Z:/old/data/videos/E1/row_01.mp4",
        r"Z:\old\data\videos\E1\row_01.mp4",
        "/old/data/videos/E1/row_01.mp4",
    ],
)
def test_legacy_absolute_path_falls_back_to_current_data(tmp_path: Path, old: str) -> None:
    video = tmp_path / "videos/E1/row_01.mp4"
    video.parent.mkdir(parents=True)
    video.touch()
    paths = MediaPaths(tmp_path)
    assert paths.load(old, "E1") == str(video)
    assert paths.load(old, "E2") == old


def test_paths_preserve_external_files_and_reject_escape(tmp_path: Path) -> None:
    paths = MediaPaths(tmp_path / "data")
    external = str(tmp_path / "external.mp4")
    assert paths.store(external) == external
    assert paths.load(external, "E1") == external
    with pytest.raises(ValueError, match="超出"):
        paths.load("../external.mp4", "E1")


@pytest.mark.parametrize("sep", ["/", "\\"])
def test_legacy_absolute_image_path_falls_back_to_current_data(tmp_path: Path, sep: str) -> None:
    """图像（不只是录像）换机器后也要按试验目录重新定位。"""
    crop = tmp_path / "images/E1/row_01/vis/tubes/row_01_act1/tube_02/t2.jpg"
    crop.parent.mkdir(parents=True)
    crop.touch()
    parts = [
        "C:",
        "Users",
        "jackie",
        "GelInspect",
        "data",
        "images",
        "E1",
        "row_01",
        "vis",
        "tubes",
        "row_01_act1",
        "tube_02",
        "t2.jpg",
    ]
    old = sep.join(parts)
    paths = MediaPaths(tmp_path)
    assert paths.load(old, "E1") == str(crop)
    assert paths.load(old, "E2") == old


def test_normalize_features_rewrites_media_paths_and_keeps_external(tmp_path: Path) -> None:
    """特征里的路径改成相对数据目录，``extra`` 里的副本一并处理，重复执行不变。"""
    root = tmp_path / "data"
    root.mkdir()
    external = str(tmp_path / "外部" / "result.json")
    features: dict[str, Any] = {
        "mask_path": str(root / "images/E1/row_01/masks/a.png"),
        "crop_paths": {  # 旧数据里是 JSON 文本
            "t_pre": str(root / "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg"),
            "t0": external,
        },
        "extra": {
            "vis_path": str(root / "images/E1/row_01/vis/judge.jpg"),
            "crop_paths": {
                "t_pre": str(root / "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg"),
            },
        },
    }
    paths = MediaPaths(root)
    normalized = paths.normalize_features(features, "E1")
    assert normalized["mask_path"] == "images/E1/row_01/masks/a.png"
    assert json.loads(normalized["crop_paths"]) == {
        "t_pre": "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg",
        "t0": external,
    }
    assert normalized["extra"]["vis_path"] == "images/E1/row_01/vis/judge.jpg"
    assert json.loads(normalized["extra"]["crop_paths"]) == {
        "t_pre": "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg"
    }
    # 原字典不被就地修改
    assert features["extra"]["vis_path"].startswith(str(root))
    # 幂等
    assert paths.normalize_features(normalized, "E1") == normalized


def test_open_database_normalizes_legacy_absolute_paths(tmp_path: Path) -> None:
    """旧库里存的绝对路径在启动时改写成相对路径，数据目录随后可以整体搬走。"""
    data = tmp_path / "data"
    crop = data / "images/E1/row_01/vis/tubes/row_01_act1/tube_02/t2.jpg"
    crop.parent.mkdir(parents=True)
    crop.write_bytes(b"crop")
    db = open_database(data / "gelinspect.db")
    try:
        db.experiments.save(make_experiment())
        media = MediaFile("v1", "E1", MediaKind.IMAGE, str(crop), "a" * 64, T0, 1)
        db.media.add(media)
        legacy_features = cast(
            "dict[str, FeatureValue]", {"crop_paths": {"t2": str(crop)}}
        )
        result = replace(make_result(1), features=legacy_features)
        db.experiments.save_results("E1", [result])
        # 手工写回绝对路径，模拟旧版本写入的数据
        with db.session() as session:
            session.execute(update(MediaFileRow).values(path=str(crop)))
            session.execute(update(TubeResultRow).values(features=legacy_features))
    finally:
        db.close()

    moved = tmp_path / "新位置"
    shutil.move(data, moved)
    db = open_database(moved / "gelinspect.db")
    try:
        stored = db.media.get("v1")
        assert stored is not None
        assert stored.path == str(moved / "images/E1/row_01/vis/tubes/row_01_act1/tube_02/t2.jpg")
        assert Path(stored.path).read_bytes() == b"crop"
        experiment = db.experiments.get("E1")
        assert experiment is not None
        stored_crop_paths = experiment.results[1].features["crop_paths"]
        assert isinstance(stored_crop_paths, str)
        assert json.loads(stored_crop_paths) == {
            "t2": "images/E1/row_01/vis/tubes/row_01_act1/tube_02/t2.jpg"
        }
    finally:
        db.close()
