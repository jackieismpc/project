"""媒体目录搬迁后，读取路径与回放哈希仍然有效。"""

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from gelinspect.domain.entities import FeatureValue
from gelinspect.infrastructure.db import open_database
from gelinspect.infrastructure.db.media_paths import MediaPaths
from gelinspect.interfaces.storage import MediaFile, MediaKind

from .conftest import T0, make_experiment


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
    db.close()
    moved = tmp_path / "新位置"
    shutil.move(original, moved)
    db = open_database(moved / "gelinspect.db")
    try:
        expected = replace(media, path=str(moved / "videos/E1/row_01.mp4"))
        assert db.media.get("v1") == expected
        assert db.media.list_for_experiment("E1") == [expected]
        assert Path(expected.path).read_bytes() == b"recording"
    finally:
        db.close()


def test_paths_preserve_external_files_and_reject_escape(tmp_path: Path) -> None:
    paths = MediaPaths(tmp_path / "data")
    external = str(tmp_path / "external.mp4")
    assert paths.store(external) == external
    assert paths.load(external) == external
    with pytest.raises(ValueError, match="超出"):
        paths.load("../external.mp4")


def test_normalize_features_rewrites_media_paths_and_keeps_external(tmp_path: Path) -> None:
    """特征里的路径改成相对数据目录，``extra`` 里的副本一并处理，重复执行不变。"""
    root = tmp_path / "data"
    root.mkdir()
    features: dict[str, FeatureValue] = {
        "mask_path": str(root / "images/E1/row_01/masks/a.png"),
        "crop_paths": {  # 旧数据里是 JSON 文本
            "t_pre": str(root / "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg"),
            "t2": str(root / "images/E1/row_01/vis/tubes/tube_02/t2.jpg"),
        },
        "extra": {
            "vis_path": str(root / "images/E1/row_01/vis/judge.jpg"),
            "crop_paths": {
                "t_pre": str(root / "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg"),
            },
        },
    }
    paths = MediaPaths(root)
    normalized = paths.normalize_features(features)
    assert normalized["mask_path"] == "images/E1/row_01/masks/a.png"
    assert json.loads(normalized["crop_paths"]) == {
        "t_pre": "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg",
        "t2": "images/E1/row_01/vis/tubes/tube_02/t2.jpg",
    }
    assert normalized["extra"]["vis_path"] == "images/E1/row_01/vis/judge.jpg"
    assert json.loads(normalized["extra"]["crop_paths"]) == {
        "t_pre": "images/E1/row_01/vis/tubes/tube_02/t_pre.jpg"
    }
    # 原字典不被就地修改
    extra = features["extra"]
    assert isinstance(extra, dict)
    vis_path = extra["vis_path"]
    assert isinstance(vis_path, str)
    assert vis_path.startswith(str(root))
    # 幂等
    assert paths.normalize_features(normalized) == normalized
