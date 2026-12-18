"""媒体服务：单管裁剪与掩码轮廓、哈希校验、3 帧序列、录像回放。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np
import pytest

from gelinspect.domain.state_machine import ExperimentState as S
from gelinspect.interfaces.storage import MediaFile, MediaKind
from gelinspect.services.auth import AuthService, PermissionDeniedError
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.media_service import ImageWarning, MediaService
from gelinspect.services.replay import ReplayError, VideoClip
from gelinspect.services.video.paths import sha256_file
from tests.services.conftest import Stack
from tests.services.engine_helpers import EXP_ID, Harness, make_harness, tubes_of_rows

NOW = datetime(2026, 3, 1, 8, 0, 0, tzinfo=UTC)

HarnessFactory = Callable[..., Harness]


@pytest.fixture
def harness(tmp_path: Path, thread_baseline: None) -> Iterator[HarnessFactory]:
    built: list[Harness] = []

    def build(*args: object, **kwargs: object) -> Harness:
        item = make_harness(tmp_path, *args, **kwargs)  # type: ignore[arg-type]
        built.append(item)
        return item

    yield build
    for item in built:
        item.close()


class _Auth:
    """只放行有会话的调用，足够测试媒体读取本身。"""

    def authorize(self, session: object, permission: object) -> None:
        if session is None:
            raise PermissionDeniedError("请先登录")


def finished_run(harness: HarnessFactory, **kwargs: object) -> tuple[Harness, MediaService]:
    h = harness(tubes_of_rows(1), **kwargs)
    h.save_and_start()
    h.incubating()
    h.fire_rows()
    h.finished()
    assert h.stored().state is S.COMPLETED
    return h, MediaService(_Auth(), h.database)  # type: ignore[arg-type]


SESSION = object()


def test_tube_images_crop_the_tube_and_carry_real_mask_outlines(harness: HarnessFactory) -> None:
    h, media = finished_run(harness)
    images = media.tube_images(SESSION, EXP_ID, 3)  # type: ignore[arg-type]
    assert images.tube_no == 3 and images.row_index == 1 and images.warnings == ()
    assert images.before is not None and images.after is not None
    frame = h.analyzer.requests[0].frames_before[-1].image
    for side in (images.before, images.after):
        height, width = side.image.shape[:2]
        assert side.image.dtype == np.uint8 and side.image.ndim == 3
        assert max(height, width) <= 520 and width < frame.shape[1] / 2  # 只裁出一支管
        assert side.tube and side.gel
        for polygon in (*side.tube, *side.gel):
            assert polygon.shape[1] == 2 and polygon.min() >= 0
            assert polygon[:, 0].max() < width and polygon[:, 1].max() < height
    # 凝胶轮廓在试管轮廓之内（外接框）
    tube_box = np.concatenate(images.before.tube)
    gel_box = np.concatenate(images.before.gel)
    assert gel_box.min(axis=0)[0] >= tube_box.min(axis=0)[0] - 2
    assert gel_box.max(axis=0)[0] <= tube_box.max(axis=0)[0] + 2
    assert len(images.sequence_before) == 3 and len(images.sequence_after) == 3
    assert images.before.source_name == "before_03.png"  # 代表帧是最后一张
    assert images.after.source_name == "after_03.png"


def test_row_thumbnails_and_listing(harness: HarnessFactory) -> None:
    h, media = finished_run(harness)
    assert media.rows_with_images(SESSION, EXP_ID) == [1]  # type: ignore[arg-type]
    thumbs = media.row_thumbnails(SESSION, EXP_ID, 1, long_side=300)  # type: ignore[arg-type]
    assert thumbs.before is not None and thumbs.after is not None and thumbs.warnings == ()
    assert max(thumbs.before.shape[:2]) <= 300
    assert media.row_thumbnails(SESSION, EXP_ID, 2).before is None  # type: ignore[arg-type]
    assert media.rows_with_images(SESSION, "NOPE") == []  # type: ignore[arg-type]
    with pytest.raises(PermissionDeniedError):
        media.rows_with_images(None, EXP_ID)


def test_a_changed_file_is_reported_not_hidden(harness: HarnessFactory) -> None:
    h, media = finished_run(harness)
    mask = next(m for m in h.mask_files() if "t03_gel_after" in m.path)
    raw = next(
        m
        for m in h.database.media.list_for_experiment(EXP_ID)
        if Path(m.path).name == "before_01.png"
    )
    Path(mask.path).write_bytes(Path(mask.path).read_bytes() + b"0")  # 掩码被改动
    images = media.tube_images(SESSION, EXP_ID, 3)  # type: ignore[arg-type]
    assert ImageWarning.HASH_MISMATCH in images.warnings
    assert images.after is not None  # 仍然显示，让人看到问题
    Path(raw.path).unlink()
    assert ImageWarning.FILE_MISSING in media.tube_images(SESSION, EXP_ID, 3).warnings  # type: ignore[arg-type]


def test_a_tube_without_masks_is_cropped_by_position(harness: HarnessFactory) -> None:
    h = harness(tubes_of_rows(1))
    h.analyzer.drop_tubes = {4}  # 算法没返回 4 号管：转待复核，没有掩码
    h.save_and_start()
    h.incubating()
    h.fire_rows()
    h.finished()
    media = MediaService(_Auth(), h.database)  # type: ignore[arg-type]
    images = media.tube_images(SESSION, EXP_ID, 4)  # type: ignore[arg-type]
    assert ImageWarning.NO_MASKS in images.warnings
    assert images.before is not None and images.before.tube == ()
    width = h.analyzer.requests[0].frames_before[-1].image.shape[1]
    assert images.before.image.shape[1] <= width / 8 + 2  # 整幅图的 1/8 列


def test_recordings_play_and_a_changed_recording_is_refused(harness: HarnessFactory) -> None:
    h, media = finished_run(harness)
    recordings = media.recordings(SESSION, EXP_ID)  # type: ignore[arg-type]
    assert set(recordings) == {1} and recordings[1].path.is_file()
    clip = media.open_clip(SESSION, EXP_ID, 1)  # type: ignore[arg-type]
    try:
        assert isinstance(clip, VideoClip) and clip.frame_count > 0 and clip.fps > 0
        first = clip.read_next()
        assert first is not None and first.dtype == np.uint8 and max(first.shape[:2]) <= 640
        assert clip._long_side == 640  # noqa: SLF001
        clip.seek(clip.frame_count - 1)
        assert clip.read_next() is not None and clip.read_next() is None  # 末尾
        clip.seek(0)
        assert clip.position == 0 and clip.read_next() is not None
    finally:
        clip.close()
    clip.close()  # 可重复关闭
    with pytest.raises(ServiceError) as missing:
        media.open_clip(SESSION, EXP_ID, 5)  # type: ignore[arg-type]
    assert missing.value.code is ServiceErrorCode.MEDIA_MISSING
    recordings[1].path.write_bytes(recordings[1].path.read_bytes() + b"\0")
    with pytest.raises(ServiceError) as tampered:
        media.open_clip(SESSION, EXP_ID, 1)  # type: ignore[arg-type]
    assert tampered.value.code is ServiceErrorCode.MEDIA_TAMPERED
    with pytest.raises(ReplayError):
        VideoClip(Path("/nonexistent/clip.mp4"))


def test_unknown_session_is_refused_by_the_real_auth(stack: Stack) -> None:
    media = MediaService(stack.auth, stack.database)
    assert isinstance(stack.auth, AuthService)
    with pytest.raises(PermissionDeniedError):
        media.recordings(None, "E1")
    assert media.recordings(stack.login("analyst"), "E1") == {}


@pytest.mark.parametrize("failure", ["copy", "capture", "metadata", "release"])
def test_clip_constructor_cleans_resources_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from gelinspect.services import replay

    source = tmp_path / "录像.mp4"
    source.write_bytes(b"video")
    scratch = tmp_path / "scratch"
    released: list[bool] = []

    def make_scratch() -> Path:
        scratch.mkdir()
        return scratch

    def fail(*_args: object) -> None:
        raise OSError("injected failure")

    class Capture:
        def isOpened(self) -> bool:  # noqa: N802
            return True

        def get(self, _property: int) -> float:
            raise OSError("injected failure")

        def release(self) -> None:
            released.append(True)
            if failure == "release":
                raise RuntimeError("release failed")

    monkeypatch.setattr(replay, "needs_ascii_path", lambda _path: True)
    monkeypatch.setattr(replay, "make_ascii_scratch_dir", make_scratch)
    if failure == "copy":
        monkeypatch.setattr("gelinspect.services.replay.os.link", fail)
        monkeypatch.setattr("gelinspect.services.replay.shutil.copyfile", fail)
    elif failure == "capture":
        monkeypatch.setattr("gelinspect.services.replay.cv2.VideoCapture", fail)
    else:
        monkeypatch.setattr("gelinspect.services.replay.cv2.VideoCapture", lambda _path: Capture())
    with pytest.raises(OSError, match="injected failure"):
        VideoClip(source)
    assert not scratch.exists()
    assert released == ([True] if failure in {"metadata", "release"} else [])


def test_tube_images_post_flip_span_keeps_pre_flip_clean_and_overlays_t0(
    harness: HarnessFactory,
) -> None:
    _h, media = finished_run(harness)
    imgs = media.tube_images(SESSION, EXP_ID, 3, post_flip_span=True)  # type: ignore[arg-type]
    assert imgs.before is not None and imgs.before.tube == () and imgs.before.gel == ()
    assert imgs.after_initial is not None and imgs.after_initial.tube and imgs.after_initial.gel
    assert imgs.after is not None and imgs.after.tube and imgs.after.gel


def test_tube_images_reads_algorithm_crops_and_copies_3_frame_sequence(
    harness: HarnessFactory, tmp_path: Path
) -> None:
    import cv2

    from gelinspect.interfaces.storage import MediaFile, MediaKind
    from gelinspect.services.video.paths import sha256_file
    from tests.services.conftest import NOW

    h = harness(tubes_of_rows(1))
    h.save_and_start()
    h.incubating()
    h.fire_rows()
    h.finished()
    media = MediaService(_Auth(), h.database)  # type: ignore[arg-type]

    tube_dir = tmp_path / "algo_out" / "vis" / "tubes" / "row_01_act1" / "tube_02"
    tube_dir.mkdir(parents=True)
    t_pre_path = tube_dir / "t_pre.jpg"
    t2_path = tube_dir / "t2.jpg"
    cv2.imwrite(str(t_pre_path), np.full((120, 40, 3), 80, dtype=np.uint8))
    cv2.imwrite(str(t2_path), np.full((120, 40, 3), 160, dtype=np.uint8))
    for path in (t_pre_path, t2_path):
        h.database.media.add(
            MediaFile(
                file_id=path.stem,
                experiment_id=EXP_ID,
                kind=MediaKind.IMAGE,
                path=str(path),
                sha256=sha256_file(path),
                created_at=NOW,
                row_index=1,
                size_bytes=path.stat().st_size,
            )
        )

    imgs = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        2,
        crop_paths={"t_pre": str(t_pre_path), "t2": str(t2_path)},
    )
    assert imgs.warnings == ()
    assert imgs.before is not None and imgs.after is not None
    assert imgs.before.source_name == "t_pre.jpg"
    assert imgs.after.source_name == "t2.jpg"
    assert len(imgs.sequence_before) == 3 and len(imgs.sequence_after) == 3
    assert np.array_equal(imgs.sequence_before[0], imgs.sequence_before[1])
    assert np.array_equal(imgs.sequence_before[1], imgs.sequence_before[2])
    assert np.array_equal(imgs.sequence_after[0], imgs.sequence_after[1])
    assert np.array_equal(imgs.sequence_after[1], imgs.sequence_after[2])

    # 篡改裁剪图文件应触发 HASH_MISMATCH
    cv2.imwrite(str(t2_path), np.full((120, 40, 3), 240, dtype=np.uint8))
    tampered = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        2,
        crop_paths={"t_pre": str(t_pre_path), "t2": str(t2_path)},
    )
    assert ImageWarning.HASH_MISMATCH in tampered.warnings


def test_tube_images_count_mismatch_falls_back_to_tube_mask_not_black_column(
    harness: HarnessFactory, tmp_path: Path
) -> None:
    """count_mismatch 缺少 crop_paths 时，借用 t0 试管掩码裁剪，不切到暗箱黑边也不报 NO_MASKS。"""
    import cv2

    from gelinspect.interfaces.storage import MediaFile, MediaKind
    from gelinspect.services.video.paths import sha256_file
    from tests.services.conftest import NOW
    from tests.services.engine_helpers import ready_experiment

    h = harness(tubes_of_rows(1))
    h.database.experiments.save(ready_experiment(h.tubes, EXP_ID))
    media = MediaService(_Auth(), h.database)  # type: ignore[arg-type]
    frames = tmp_path / "algo_out" / "frames" / "row_01_act1"
    masks_dir = tmp_path / "algo_out" / "masks"
    frames.mkdir(parents=True)
    masks_dir.mkdir(parents=True)

    # 整幅图两侧是纯黑暗箱（第 1 列 [0..50] 全黑），1 号试管位于中间 x=[160..200]
    full_pre = np.zeros((200, 400, 3), dtype=np.uint8)
    full_pre[30:170, 160:200] = 180
    full_t2 = np.zeros((200, 400, 3), dtype=np.uint8)
    full_t2[30:170, 160:200] = 210
    t_pre_path = frames / "t_pre.jpg"
    t2_path = frames / "t2.jpg"
    cv2.imwrite(str(t_pre_path), full_pre)
    cv2.imwrite(str(t2_path), full_t2)

    t0_mask = np.zeros((200, 400), dtype=np.uint8)
    t0_mask[30:170, 160:200] = 255
    t0_mask_path = masks_dir / "row_01_act1_t0_tube_inst0.png"
    cv2.imwrite(str(t0_mask_path), t0_mask)

    for idx, path in enumerate((t_pre_path, t2_path, t0_mask_path)):
        h.database.media.add(
            MediaFile(
                file_id=f"m-{idx}",
                experiment_id=EXP_ID,
                kind=MediaKind.IMAGE,
                path=str(path),
                sha256=sha256_file(path),
                created_at=NOW,
                row_index=1,
                size_bytes=path.stat().st_size,
            )
        )

    imgs = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        1,
        crop_paths=None,
        tube_mask_paths={"t0": str(t0_mask_path)},
    )
    assert ImageWarning.NO_MASKS not in imgs.warnings
    assert imgs.before is not None and imgs.after is not None
    # 裁剪结果包含明亮的试管像素，而非全黑边缘列
    assert float(imgs.before.image.mean()) > 80.0
    assert float(imgs.after.image.mean()) > 90.0


def test_tube_images_prefers_t2_crop_and_handles_missing_t_pre(
    harness: HarnessFactory, tmp_path: Path
) -> None:
    """新版算法优先加载 t_pre + t2 裁剪图，t_pre 为 None 时仍正常展示 t2。"""
    import cv2

    from gelinspect.interfaces.storage import MediaFile, MediaKind
    from gelinspect.services.video.paths import sha256_file
    from tests.services.conftest import NOW

    h = harness(tubes_of_rows(1))
    h.save_and_start()
    h.incubating()
    h.fire_rows()
    h.finished()
    media = MediaService(_Auth(), h.database)  # type: ignore[arg-type]

    tube_dir = tmp_path / "algo_out" / "vis" / "tubes" / "row_01_act1" / "tube_01"
    tube_dir.mkdir(parents=True)
    t_pre_path = tube_dir / "t_pre.jpg"
    t2_path = tube_dir / "t2.jpg"
    cv2.imwrite(str(t_pre_path), np.full((120, 40, 3), 70, dtype=np.uint8))
    cv2.imwrite(str(t2_path), np.full((120, 40, 3), 190, dtype=np.uint8))
    for path in (t_pre_path, t2_path):
        h.database.media.add(
            MediaFile(
                file_id=f"new-{path.stem}",
                experiment_id=EXP_ID,
                kind=MediaKind.IMAGE,
                path=str(path),
                sha256=sha256_file(path),
                created_at=NOW,
                row_index=1,
                size_bytes=path.stat().st_size,
            )
        )

    imgs = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        1,
        crop_paths={"t_pre": str(t_pre_path), "t2": str(t2_path)},
    )
    assert imgs.before is not None and imgs.before.source_name == "t_pre.jpg"
    assert imgs.after is not None and imgs.after.source_name == "t2.jpg"

    only_t2 = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        1,
        crop_paths={"t2": str(t2_path)},
    )
    assert only_t2.before is None
    assert only_t2.after is not None and only_t2.after.source_name == "t2.jpg"


def _write_png(path: Path, shape: tuple[int, int, int], value: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), np.full(shape, value, dtype=np.uint8))
    return path


def test_missing_t2_crop_never_shows_the_whole_row_frame(tmp_path: Path) -> None:
    """记录里的 t2 裁剪图找不到时，不能按同名文件兜底到整排关键帧。"""
    data = tmp_path / "data"
    row_dir = data / "images" / EXP_ID / "row_01"
    row_frame = _write_png(row_dir / "frames" / "row_01_act1" / "t2.jpg", (300, 900, 3), 140)
    full_t_pre = _write_png(row_dir / "frames" / "row_01_act1" / "t_pre.jpg", (300, 900, 3), 90)
    crop_dir = row_dir / "vis" / "tubes" / "row_01_act1" / "tube_03"
    t_pre_crop = _write_png(crop_dir / "t_pre.jpg", (300, 46, 3), 90)

    media = MediaService(_Auth(), _StorageWith(data, [t_pre_crop, full_t_pre, row_frame]))  # type: ignore[arg-type]
    images = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        3,
        crop_paths={
            "t_pre": str(t_pre_crop),
            "t2": str(crop_dir / "t2.jpg"),  # 文件不存在，也没有登记
        },
    )

    assert ImageWarning.CROP_UNRESOLVED in images.warnings
    assert images.after is not None
    assert images.after.image.shape[1] < row_frame_width(row_frame) // 3  # 单管，不是整排


def row_frame_width(path: Path) -> int:
    image = cv2.imread(str(path))
    assert image is not None
    return int(image.shape[1])


class _StorageWith:
    """只提供媒体记录与审计的最小存储。"""

    def __init__(self, root: Path, files: list[Path]) -> None:
        self.root = root
        rows = [
            MediaFile(
                file_id=f"f{i}",
                experiment_id=EXP_ID,
                kind=MediaKind.IMAGE,
                path=str(path),
                sha256=sha256_file(path),
                created_at=NOW,
                row_index=1,
                size_bytes=path.stat().st_size,
            )
            for i, path in enumerate(files)
        ]
        self.media = _MediaRepo(rows)
        self.audit = _Audit()


class _MediaRepo:
    def __init__(self, rows: list[MediaFile]) -> None:
        self._rows = rows

    def list_for_experiment(
        self, experiment_id: str, *, kind: MediaKind | None = None, row_index: int | None = None
    ) -> list[MediaFile]:
        return [
            row
            for row in self._rows
            if row.experiment_id == experiment_id
            and (kind is None or row.kind is kind)
            and (row_index is None or row.row_index == row_index)
        ]


class _Audit:
    def append(self, event: object) -> None:
        pass


def test_relative_crop_path_resolves_against_the_data_root(tmp_path: Path) -> None:
    """Windows 便携版存的是相对路径，必须按数据根目录解析，而不是进程当前目录。"""
    data = tmp_path / "data"
    crop_dir = data / "images" / EXP_ID / "row_01" / "vis" / "tubes" / "row_01_act1" / "tube_03"
    t_pre_crop = _write_png(crop_dir / "t_pre.jpg", (300, 46, 3), 90)
    t2_crop = _write_png(crop_dir / "t2.jpg", (300, 46, 3), 190)

    media = MediaService(
        _Auth(),  # type: ignore[arg-type]
        _StorageWith(data, [t_pre_crop, t2_crop]),  # type: ignore[arg-type]
        media_root=data,
    )
    images = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        3,
        crop_paths={
            "t_pre": f"images/{EXP_ID}/row_01/vis/tubes/row_01_act1/tube_03/t_pre.jpg",
            "t2": f"images/{EXP_ID}/row_01/vis/tubes/row_01_act1/tube_03/t2.jpg",
        },
    )

    assert ImageWarning.CROP_UNRESOLVED not in images.warnings
    assert images.before is not None and images.before.source_name == "t_pre.jpg"
    assert images.after is not None and images.after.source_name == "t2.jpg"


def test_empty_and_corrupt_images_and_traversal_or_windows_paths_do_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect.services.media_service import _Reader

    data = tmp_path / "data"
    row_dir = data / "images" / EXP_ID / "row_01"
    row_frame = _write_png(row_dir / "frames" / "row_01_act1" / "t2.jpg", (200, 400, 3), 140)
    full_pre = _write_png(row_dir / "frames" / "row_01_act1" / "t_pre.jpg", (200, 400, 3), 90)
    media = MediaService(
        _Auth(),  # type: ignore[arg-type]
        _StorageWith(data, [full_pre, row_frame]),  # type: ignore[arg-type]
        media_root=data,
    )
    # H-20: Windows 绝对路径或相对越界路径不会当成 data_dir 子路径或崩溃
    images = media.tube_images(
        SESSION,  # type: ignore[arg-type]
        EXP_ID,
        1,
        crop_paths={"t_pre": "../../outside.jpg", "t2": r"C:\missing\t2.jpg"},
    )
    assert ImageWarning.CROP_UNRESOLVED in images.warnings

    # M-5: 空文件（0 字节）与 cv2.imdecode 抛出 cv2.error 时均发出 FILE_MISSING 并返回 None
    empty_file = tmp_path / "empty.png"
    empty_file.write_bytes(b"")
    reader = _Reader()
    assert reader.read_path(empty_file, cv2.IMREAD_COLOR) is None
    assert ImageWarning.FILE_MISSING in reader.warnings

    item = MediaFile(
        file_id="empty",
        experiment_id=EXP_ID,
        kind=MediaKind.IMAGE,
        path=str(empty_file),
        sha256="0" * 64,
        created_at=NOW,
    )
    reader2 = _Reader()
    assert reader2.read(item, cv2.IMREAD_COLOR) is None
    assert ImageWarning.FILE_MISSING in reader2.warnings
    assert ImageWarning.HASH_MISMATCH in reader2.warnings

    monkeypatch.setattr(
        cv2, "imdecode", lambda *_args, **_kwargs: (_ for _ in ()).throw(cv2.error("bad"))
    )
    reader3 = _Reader()
    assert reader3.read_path(row_frame, cv2.IMREAD_COLOR) is None
    assert ImageWarning.FILE_MISSING in reader3.warnings
