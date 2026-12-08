"""媒体目录搬迁后，读取路径与回放哈希仍然有效。"""

import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from gelinspect.infrastructure.db import open_database
from gelinspect.infrastructure.db.media_paths import MediaPaths
from gelinspect.infrastructure.db.models import MediaFileRow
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
