"""把录制和抓帧的结果转换为 ``interfaces.storage.MediaFile``。

管线本身不访问数据库。试验引擎在自己的线程里拿到 :class:`SegmentRecord` 或
:class:`SnapshotResult` 后，用这里的函数转换，再交给 ``MediaRepository.add``，
这样仓储的线程归属由引擎决定。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from gelinspect.interfaces.storage import MediaFile, MediaKind
from gelinspect.services.video.paths import sha256_file
from gelinspect.services.video.recorder import SegmentRecord
from gelinspect.services.video.snapshot import SnapshotResult

RAW_IMAGE_NAME = re.compile(
    r"^(?P<phase>before|after)_(?P<index>\d+)\.(?:png|jpg|jpeg)$", re.IGNORECASE
)
"""原图的文件名：翻转前后各自的序号。"""

ALGORITHM_FRAME_NAME = re.compile(r"^(?P<frame>t_pre|t0|t2)\.(?:png|jpg|jpeg)$", re.IGNORECASE)
"""算法切分整排关键帧的文件名。"""

ALGORITHM_TUBE_CROP_NAME = re.compile(r"^(?P<frame>t_pre|t2)\.(?:png|jpg|jpeg)$", re.IGNORECASE)
"""算法单管裁剪图的文件名。"""

ALGORITHM_TUBE_DIR = re.compile(r"^tube_(?P<pos>\d{2})$", re.IGNORECASE)
"""算法单管裁剪目录名。"""


def segment_to_media_file(
    record: SegmentRecord,
    *,
    created_at: datetime | None = None,
    flip_angle_deg: float | None = None,
) -> MediaFile:
    """把录制段记录转换为媒体文件记录。

    Args:
        record: 录制段记录。
        created_at: 记录时间，默认当前 UTC 时间。
        flip_angle_deg: 这次翻转的实际角度。

    Returns:
        ``kind=VIDEO`` 的媒体文件记录。
    """
    return MediaFile(
        file_id=uuid.uuid4().hex,
        experiment_id=record.experiment_id,
        kind=MediaKind.VIDEO,
        path=str(record.path),
        sha256=record.sha256,
        created_at=created_at or datetime.now(UTC),
        row_index=record.row_index,
        size_bytes=record.size_bytes,
        flip_angle_deg=flip_angle_deg,
    )


def snapshot_to_media_files(
    result: SnapshotResult,
    *,
    created_at: datetime | None = None,
    flip_angle_deg: float | None = None,
) -> list[MediaFile]:
    """把抓帧结果转换为每张图一条的媒体文件记录。

    Args:
        result: 抓帧结果。
        created_at: 记录时间，默认当前 UTC 时间。
        flip_angle_deg: 这次翻转的实际角度。

    Returns:
        ``kind=IMAGE`` 的媒体文件记录，顺序同 ``result.files``。
    """
    stamp = created_at or datetime.now(UTC)
    return [
        MediaFile(
            file_id=uuid.uuid4().hex,
            experiment_id=result.experiment_id,
            kind=MediaKind.IMAGE,
            path=str(item.path),
            sha256=item.sha256,
            created_at=stamp,
            row_index=result.row_index,
            size_bytes=item.size_bytes,
            captured_at=item.captured_at,
            flip_angle_deg=flip_angle_deg,
        )
        for item in result.files
    ]


def latest_raw_images(files: Sequence[MediaFile]) -> dict[str, list[MediaFile]]:
    """一排最新一次抓帧的原图，按序号升序（掩码等其他图像不算）。

    Args:
        files: 这一排的媒体记录。

    Returns:
        ``{"before": [...], "after": [...]}``。
    """
    by_dir: dict[Path, list[tuple[str, int, MediaFile]]] = {}
    for item in files:
        if item.kind is not MediaKind.IMAGE:
            continue
        match = RAW_IMAGE_NAME.match(Path(item.path).name)
        if match is None:
            continue
        by_dir.setdefault(Path(item.path).parent, []).append(
            (match["phase"].lower(), int(match["index"]), item)
        )
    result: dict[str, list[MediaFile]] = {"before": [], "after": []}
    if not by_dir:
        return result
    newest = max(by_dir, key=lambda d: (max(i.created_at for _, _, i in by_dir[d]), d.name))
    for phase, _, item in sorted(by_dir[newest], key=lambda e: (e[0], e[1])):
        result[phase].append(item)
    return result


def latest_row_video(files: Sequence[MediaFile]) -> MediaFile | None:
    """返回一排最新录制的 MP4 媒体记录，没有时为 None。"""
    videos = [item for item in files if item.kind is MediaKind.VIDEO]
    if not videos:
        return None
    return max(videos, key=lambda item: (item.created_at, Path(item.path).name))


def latest_algorithm_images(files: Sequence[MediaFile]) -> dict[str, MediaFile]:
    """一排最新一次算法落盘的整排关键帧（``t_pre``/``t0``/``t2``）。"""
    by_dir: dict[Path, list[tuple[str, MediaFile]]] = {}
    for item in files:
        if item.kind is not MediaKind.IMAGE:
            continue
        path = Path(item.path)
        if path.parent.parent.name != "frames":
            continue
        match = ALGORITHM_FRAME_NAME.match(path.name)
        if match is None:
            continue
        by_dir.setdefault(path.parent, []).append((match["frame"].lower(), item))
    if not by_dir:
        return {}
    newest = max(
        by_dir,
        key=lambda d: (max(i.created_at for _, i in by_dir[d]), d.name),
    )
    return dict(by_dir[newest])


def latest_tube_crops(files: Sequence[MediaFile], position: int) -> dict[str, MediaFile]:
    """一排最新一次算法落盘的单管裁剪图（``t_pre``/``t2``）。"""
    target_dir = f"tube_{position:02d}"
    by_dir: dict[Path, list[tuple[str, MediaFile]]] = {}
    for item in files:
        if item.kind is not MediaKind.IMAGE:
            continue
        path = Path(item.path)
        if path.parent.name.lower() != target_dir or path.parent.parent.parent.name != "tubes":
            continue
        match = ALGORITHM_TUBE_CROP_NAME.match(path.name)
        if match is None:
            continue
        by_dir.setdefault(path.parent, []).append((match["frame"].lower(), item))
    if not by_dir:
        return {}
    newest = max(by_dir, key=lambda d: (max(i.created_at for _, i in by_dir[d]), str(d)))
    return dict(by_dir[newest])


def collect_algorithm_media(
    output_dir: Path,
    *,
    experiment_id: str,
    row_index: int,
    created_at: datetime,
) -> list[MediaFile]:
    """扫描算法标准输出目录，为所有生成的图像文件构建带 SHA-256 的媒体记录。"""
    image_suffixes = {".png", ".jpg", ".jpeg"}
    records: list[MediaFile] = []
    if not output_dir.is_dir():
        return records
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in image_suffixes:
            continue
        records.append(
            MediaFile(
                file_id=uuid.uuid4().hex,
                experiment_id=experiment_id,
                kind=MediaKind.IMAGE,
                path=str(path),
                sha256=sha256_file(path),
                created_at=created_at,
                row_index=row_index,
                size_bytes=path.stat().st_size,
            )
        )
    return records
