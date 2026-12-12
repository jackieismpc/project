"""界面查看原图、掩码和录像的服务：读文件、核对哈希、裁剪出单管、提取掩码轮廓。

解码大图（12 MP 的 PNG）要几百毫秒，所以这里的方法都是同步的、与线程无关的纯函数式调用，
界面把它们放到后台线程里执行（见 ``ui/background.py``）。每个入口先校验 ``experiment_view``。

* **原图和掩码**：入库时记录了 SHA-256，读出来先核对。哈希不符的文件仍然显示（让人看到问题），
  但在结果里带上 :attr:`ImageWarning.HASH_MISMATCH`，界面必须提示。
* **裁剪**：整排大图里按试管掩码的外接框裁出本管；没有掩码（算法失败）时按孔号把整幅图
  切成 8 列取对应的一列。
* **轮廓**：掩码在缩小后的裁剪图上提取轮廓，界面用矢量线条叠加，缩放不失真。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Protocol

import cv2
import numpy as np
from numpy.typing import NDArray

from gelinspect.domain.entities import AuditEvent, User
from gelinspect.domain.enums import AuditAction
from gelinspect.domain.permissions import Permission
from gelinspect.domain.plate import HOLES_PER_ROW, tube_to_position
from gelinspect.interfaces.storage import AuditRepository, MediaFile, MediaKind, MediaRepository
from gelinspect.services.auth import AuthError, AuthService, Session
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.mask_archive import MaskKind, MaskPhase, latest_masks
from gelinspect.services.replay import ReplayError, VideoClip
from gelinspect.services.video.media import (
    ALGORITHM_FRAME_NAME,
    ALGORITHM_TUBE_DIR,
    RAW_IMAGE_NAME,
    latest_algorithm_images,
    latest_raw_images,
    latest_tube_crops,
)
from gelinspect.services.video.preview import resize_to_long_side

CROP_LONG_SIDE = 520
"""单管裁剪图的长边上限。"""
SEQUENCE_LONG_SIDE = 220
"""3 帧序列缩略图的长边上限。"""
MIN_SIDE_PADDING = 0.06
"""裁剪框短边外扩量的下限，相对长边。"""

Image = NDArray[np.uint8]
Polygons = tuple[NDArray[np.int32], ...]
_log = logging.getLogger(__name__)


def _relocate(normalized: str, experiment_id: str, root: Path | None) -> Path | None:
    """旧机器的绝对路径：按 ``images|videos/<试验标识>/...`` 尾段挂到本机数据目录。"""
    if root is None:
        return None
    parts = PurePosixPath(normalized).parts
    for index in range(len(parts) - 1):
        if parts[index] in {"images", "videos"} and parts[index + 1] == experiment_id:
            candidate = root.joinpath(*parts[index:]).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                return candidate
            return None
    return None


class ImageWarning(StrEnum):
    """读图时发现的问题，界面据此提示，不能悄悄忽略。"""

    HASH_MISMATCH = "hash_mismatch"
    """文件内容与入库的 SHA-256 不符，可能已被改动。"""
    FILE_MISSING = "file_missing"
    """入库的文件不存在或无法解码。"""
    NO_MASKS = "no_masks"
    """这支试管没有存档的掩码（算法失败，或旧数据），裁剪按孔位切分。"""
    CROP_UNRESOLVED = "crop_unresolved"
    """记录的单管裁剪路径在本机找不到，已改用整排原图按掩码或孔位裁剪。"""


class MediaStorage(Protocol):
    """媒体服务需要的存储。"""

    @property
    def media(self) -> MediaRepository:
        """媒体文件记录仓储。"""
        ...

    @property
    def audit(self) -> AuditRepository:
        """追加-only audit repository."""
        ...


@dataclass(frozen=True, slots=True)
class TubeSideImage:
    """单管翻转前或翻转后的一张图。

    Attributes:
        image: BGR 裁剪图（已缩小）。
        gel: 凝胶掩码轮廓（裁剪图坐标），可能有多个，带孔的轮廓用奇偶填充。
        tube: 试管掩码轮廓。
        source_name: 原图文件名。
        recorded_at: 该排抓帧入库的时间。
    """

    image: Image
    gel: Polygons
    tube: Polygons
    source_name: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class TubeImages:
    """单管详情要显示的全部图像。

    Attributes:
        experiment_id: 试验标识。
        tube_no: 管号。
        row_index: 排号。
        before: 翻转前代表帧（该排最后一张翻转前原图）。
        after: 翻转后代表帧。
        sequence_before: 翻转前各帧的缩略图（同一个裁剪框）。
        sequence_after: 翻转后各帧的缩略图。
        warnings: 读图时发现的问题。
        after_initial: 翻转后首帧（t0）的裁剪图与掩码轮廓，供 ``post_flip_span`` 模式展示。
    """

    experiment_id: str
    tube_no: int
    row_index: int
    before: TubeSideImage | None
    after: TubeSideImage | None
    sequence_before: tuple[Image, ...] = ()
    sequence_after: tuple[Image, ...] = ()
    warnings: tuple[ImageWarning, ...] = ()
    after_initial: TubeSideImage | None = None


@dataclass(frozen=True, slots=True)
class RowThumbnails:
    """一排整幅原图的缩略图（图像显示标签的 8 连图）。

    Attributes:
        row_index: 排号。
        before: 翻转前代表帧。
        after: 翻转后代表帧。
        warnings: 读图时发现的问题。
    """

    row_index: int
    before: Image | None
    after: Image | None
    warnings: tuple[ImageWarning, ...] = ()


@dataclass(frozen=True, slots=True)
class Recording:
    """一排的录像记录。

    Attributes:
        row_index: 排号。
        path: MP4 路径。
        sha256: 入库的哈希。
        size_bytes: 文件大小。
    """

    row_index: int
    path: Path
    sha256: str
    size_bytes: int | None


@dataclass(slots=True)
class _Reader:
    """带告警收集的读图器。"""

    warnings: list[ImageWarning] = field(default_factory=list)

    def warn(self, warning: ImageWarning) -> None:
        if warning not in self.warnings:
            self.warnings.append(warning)

    def read_path(self, path: Path, flags: int) -> Image | None:
        try:
            data = np.fromfile(path, dtype=np.uint8)
        except OSError:
            self.warn(ImageWarning.FILE_MISSING)
            return None
        decoded = cv2.imdecode(data, flags)
        if decoded is None:
            self.warn(ImageWarning.FILE_MISSING)
            return None
        return np.asarray(decoded, dtype=np.uint8)

    def read(self, item: MediaFile, flags: int) -> Image | None:
        try:
            data = np.fromfile(item.path, dtype=np.uint8)
        except OSError:
            self.warn(ImageWarning.FILE_MISSING)
            return None
        if hashlib.sha256(data.tobytes()).hexdigest() != item.sha256:
            self.warn(ImageWarning.HASH_MISMATCH)
        decoded = cv2.imdecode(data, flags)
        if decoded is None:
            self.warn(ImageWarning.FILE_MISSING)
            return None
        return np.asarray(decoded, dtype=np.uint8)


def _bounding_box(mask: Image, margin: float = 0.18) -> tuple[int, int, int, int] | None:
    """掩码的外接框，向外扩一圈。返回 ``(x0, y0, x1, y1)``，掩码为空时为 None。"""
    points = cv2.findNonZero(mask)
    if points is None:
        return None
    x, y, w, h = cv2.boundingRect(points)
    # 按各自方向外扩：都按长边外扩的话，竖长的试管两侧会留下大片背景。
    # 短边至少外扩长边的 6%，管壁外留一点背景，掩码轮廓才看得清。
    pad_x, pad_y = (round(max(margin * side, MIN_SIDE_PADDING * max(w, h))) for side in (w, h))
    height, width = mask.shape[:2]
    return (
        max(0, x - pad_x),
        max(0, y - pad_y),
        min(width, x + w + pad_x),
        min(height, y + h + pad_y),
    )


def _column_box(shape: tuple[int, ...], position: int) -> tuple[int, int, int, int]:
    """没有掩码时的后备裁剪：把整幅图切成 8 列取第 ``position`` 列。"""
    height, width = shape[:2]
    step = width / HOLES_PER_ROW
    return round((position - 1) * step), 0, round(position * step), height


def _contours(mask: Image) -> Polygons:
    found, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    polygons: list[NDArray[np.int32]] = []
    for contour in found:
        if len(contour) < 3:
            continue
        approx = cv2.approxPolyDP(contour, 0.8, True)
        polygons.append(np.asarray(approx, dtype=np.int32).reshape(-1, 2))
    return tuple(polygons)


def _crop(
    image: Image, box: tuple[int, int, int, int], long_side: int
) -> tuple[Image, float, tuple[int, int, int, int]]:
    x0, y0, x1, y1 = box
    crop = image[y0:y1, x0:x1]
    small = resize_to_long_side(np.ascontiguousarray(crop), long_side)
    scale = small.shape[1] / max(1, crop.shape[1])
    return small, scale, box


def _crop_mask(mask: Image | None, box: tuple[int, int, int, int], size: tuple[int, int]) -> Image:
    """裁剪掩码并缩放到图像大小（最近邻，保持二值）。"""
    x0, y0, x1, y1 = box
    if mask is None:
        return np.zeros((size[1], size[0]), dtype=np.uint8)
    crop = np.ascontiguousarray(mask[y0:y1, x0:x1])
    resized = cv2.resize(crop, size, interpolation=cv2.INTER_NEAREST)
    return np.asarray(resized, dtype=np.uint8)


class MediaService:
    """读取原图、掩码和录像，供监控页和单管详情使用。"""

    def __init__(
        self,
        auth: AuthService,
        storage: MediaStorage,
        *,
        media_root: Path | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """创建服务。

        Args:
            auth: 认证服务，用于校验权限。
            storage: 存储。
            media_root: 数据根目录，用于把特征里记录的相对路径还原成本机路径。
            clock: 可注入时钟，用于记录媒体访问审计时间。
        """
        self._auth = auth
        self._storage = storage
        self._media_root = media_root.resolve() if media_root is not None else None
        self._clock = clock or (lambda: datetime.now(UTC))

    # ------------------------------------------------------------------ 录像

    def recordings(self, session: Session | None, experiment_id: str) -> dict[int, Recording]:
        """试验里每一排最新的录像。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            experiment_id: 试验标识。

        Returns:
            排号到录像的映射。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.EXPERIMENT_VIEW)
        found: dict[int, Recording] = {}
        for item in self._storage.media.list_for_experiment(experiment_id, kind=MediaKind.VIDEO):
            if item.row_index is not None:
                found[item.row_index] = Recording(
                    item.row_index, Path(item.path), item.sha256, item.size_bytes
                )
        return found

    def open_clip(self, session: Session | None, experiment_id: str, row_index: int) -> VideoClip:
        """打开一排的录像用于回放，打开前核对哈希。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            experiment_id: 试验标识。
            row_index: 排号。

        Returns:
            录像，用完调用 ``close``。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 这一排没有录像（``MEDIA_MISSING``），或文件被改动、无法解码
                （``MEDIA_TAMPERED`` / ``MEDIA_MISSING``）。
        """
        try:
            user = self._auth.authorize(session, Permission.EXPERIMENT_VIEW)
        except AuthError as error:
            self._audit_video_access(
                session, None, experiment_id, row_index, outcome="denied", error=error
            )
            raise
        try:
            items = self._storage.media.list_for_experiment(experiment_id, kind=MediaKind.VIDEO)
            recording = next(
                (
                    Recording(item.row_index, Path(item.path), item.sha256, item.size_bytes)
                    for item in reversed(items)
                    if item.row_index == row_index
                ),
                None,
            )
        except Exception as storage_error:
            self._audit_video_access(
                session, user, experiment_id, row_index, outcome="failed", error=storage_error
            )
            raise
        if recording is None:
            missing_error = ServiceError(
                f"第 {row_index} 排没有录像", ServiceErrorCode.MEDIA_MISSING, row=row_index
            )
            self._audit_video_access(
                session, user, experiment_id, row_index, outcome="failed", error=missing_error
            )
            raise missing_error
        try:
            clip = VideoClip(recording.path, sha256=recording.sha256)
        except ReplayError as exc:
            code = (
                ServiceErrorCode.MEDIA_TAMPERED
                if "SHA-256" in str(exc)
                else ServiceErrorCode.MEDIA_MISSING
            )
            replay_error = ServiceError(str(exc), code, row=row_index)
            self._audit_video_access(
                session, user, experiment_id, row_index, outcome="failed", error=replay_error
            )
            raise replay_error from exc
        self._audit_video_access(session, user, experiment_id, row_index, outcome="success")
        return clip

    def _audit_video_access(
        self,
        session: Session | None,
        user: User | None,
        experiment_id: str,
        row_index: int,
        *,
        outcome: str,
        error: Exception | None = None,
    ) -> None:
        session_user = getattr(session, "user", None)
        actor = (
            user.username if user is not None else getattr(session_user, "username", "anonymous")
        )
        role = user.role if user is not None else getattr(session_user, "role", None)
        detail = f"打开录像：Row{row_index:02d}，结果={outcome}"
        if error is not None:
            detail += f"，原因={getattr(error, 'code', type(error).__name__)}"
        try:
            self._storage.audit.append(
                AuditEvent(
                    occurred_at=self._clock(),
                    actor=actor,
                    actor_role=role,
                    action=AuditAction.VIDEO_ACCESSED,
                    detail=detail,
                    experiment_id=experiment_id,
                )
            )
        except Exception:
            _log.exception("记录录像访问审计失败")

    # ------------------------------------------------------------------ 图像

    def rows_with_images(self, session: Session | None, experiment_id: str) -> list[int]:
        """有抓拍原图的排号。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            experiment_id: 试验标识。

        Returns:
            升序排号。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.EXPERIMENT_VIEW)
        files = self._storage.media.list_for_experiment(experiment_id, kind=MediaKind.IMAGE)
        rows = set()
        for i in files:
            if i.row_index is None:
                continue
            path = Path(i.path)
            if (
                RAW_IMAGE_NAME.match(path.name)
                or ALGORITHM_FRAME_NAME.match(path.name)
                or ALGORITHM_TUBE_DIR.match(path.parent.name)
            ):
                rows.add(i.row_index)
        return sorted(rows)

    def row_thumbnails(
        self,
        session: Session | None,
        experiment_id: str,
        row_index: int,
        long_side: int = 640,
    ) -> RowThumbnails:
        """一排整幅原图的缩略图：翻转前后的代表帧（各自最后一张）。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            experiment_id: 试验标识。
            row_index: 排号。
            long_side: 缩略图长边。

        Returns:
            缩略图；这一排没有原图时两张都是 None。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        user = self._authorize_media_view(session, experiment_id, f"Row{row_index:02d}縮略圖")
        try:
            files = self._storage.media.list_for_experiment(
                experiment_id, kind=MediaKind.IMAGE, row_index=row_index
            )
            reader = _Reader()
            algo_frames = latest_algorithm_images(files)
            sides: dict[str, Image | None] = {}
            if algo_frames:
                before_item = algo_frames.get("t_pre") or algo_frames.get("t0")
                after_item = algo_frames.get("t2") or algo_frames.get("t0")
                for phase, item in (("before", before_item), ("after", after_item)):
                    image = reader.read(item, cv2.IMREAD_COLOR) if item is not None else None
                    sides[phase] = None if image is None else resize_to_long_side(image, long_side)
            else:
                raw = latest_raw_images(files)
                for phase in ("before", "after"):
                    image = reader.read(raw[phase][-1], cv2.IMREAD_COLOR) if raw[phase] else None
                    sides[phase] = None if image is None else resize_to_long_side(image, long_side)
            result = RowThumbnails(
                row_index, sides["before"], sides["after"], tuple(reader.warnings)
            )
        except Exception as error:
            self._audit_image_access(
                session, user, experiment_id, f"Row{row_index:02d}", "failed", error
            )
            raise
        outcome = "partial" if result.warnings else "success"
        self._audit_image_access(
            session, user, experiment_id, f"Row{row_index:02d}", outcome, warnings=result.warnings
        )
        return result

    def tube_images(
        self,
        session: Session | None,
        experiment_id: str,
        tube_no: int,
        *,
        post_flip_span: bool = False,
        crop_paths: Mapping[str, str] | None = None,
        tube_mask_paths: Mapping[str, str] | None = None,
    ) -> TubeImages:
        """单管详情的图像：翻转前后的代表帧裁剪、掩码轮廓和 3 帧序列。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            experiment_id: 试验标识。
            tube_no: 管号 1–96。
            post_flip_span: 为 True 时表示 ``before`` 槽位掩码对应翻转后首帧 ``t0``，
                翻转前代表帧与序列改用孔位裁剪且不叠加 ``t0`` 掩码。
            crop_paths: 可选的算法单管裁剪路径映射（``t_pre``/``t2``，兼容旧版 ``t0``）。
            tube_mask_paths: 可选的算法单管掩码路径映射（``t_pre``/``t0``/``t2``），
                当 ``count_mismatch`` 导致无单管裁剪图时，用于按真实试管掩码裁剪。

        Returns:
            图像集合；缺的图为 None，原因在 ``warnings``。

        Raises:
            PermissionDeniedError: 没有权限。
            InvalidPlatePositionError: 管号超出范围。
        """
        user = self._authorize_media_view(session, experiment_id, f"管{tube_no:02d}图像")
        position = tube_to_position(tube_no)
        try:
            files = self._storage.media.list_for_experiment(
                experiment_id, kind=MediaKind.IMAGE, row_index=position.row_index
            )
        except Exception as error:
            self._audit_image_access(
                session, user, experiment_id, f"管{tube_no:02d}", "failed", error
            )
            raise
        raw = latest_raw_images(files)
        reader = _Reader()

        # 优先使用后端算法直接裁剪好的单管图（t_pre / t2，兼容旧版 t0），
        # 前端只读盘展示与复制 3 帧过渡。
        algo_crops = self._load_algorithm_tube_images(
            experiment_id=experiment_id,
            tube_no=tube_no,
            row_index=position.row_index,
            hole_index=position.hole_index,
            files=files,
            crop_paths=crop_paths,
            tube_mask_paths=tube_mask_paths,
            reader=reader,
        )
        if algo_crops is not None:
            outcome = "partial" if algo_crops.warnings else "success"
            self._audit_image_access(
                session,
                user,
                experiment_id,
                f"管{tube_no:02d}",
                outcome,
                warnings=algo_crops.warnings,
            )
            return algo_crops

        masks = {k: v for k, v in latest_masks(files).items() if k[0] == tube_no}
        if not any(key[1] == "tube" for key in masks):
            reader.warn(ImageWarning.NO_MASKS)

        def mask_of(kind: MaskKind, phase: MaskPhase) -> Image | None:
            item = masks.get((tube_no, kind, phase))
            return None if item is None else reader.read(item, cv2.IMREAD_GRAYSCALE)

        sides: dict[str, TubeSideImage | None] = {}
        boxes: dict[str, tuple[int, int, int, int] | None] = {}
        for phase_name in ("before", "after"):
            phase: MaskPhase = "before" if phase_name == "before" else "after"
            frames = raw[phase_name]
            if not frames:
                sides[phase_name] = None
                boxes[phase_name] = None
                continue
            image = reader.read(frames[-1], cv2.IMREAD_COLOR)
            if image is None:
                sides[phase_name] = None
                boxes[phase_name] = None
                continue
            use_phase_mask = not (post_flip_span and phase == "before")
            tube_mask = mask_of("tube", phase) if use_phase_mask else None
            gel_mask = mask_of("gel", phase) if use_phase_mask else None
            found = _bounding_box(tube_mask) if tube_mask is not None else None
            box = found or _column_box(image.shape, position.hole_index)
            crop, _, _ = _crop(image, box, CROP_LONG_SIDE)
            size = (crop.shape[1], crop.shape[0])
            sides[phase_name] = TubeSideImage(
                image=crop,
                gel=_contours(_crop_mask(gel_mask, box, size)) if gel_mask is not None else (),
                tube=_contours(_crop_mask(tube_mask, box, size)) if tube_mask is not None else (),
                source_name=Path(frames[-1].path).name,
                recorded_at=frames[-1].created_at,
            )
            boxes[phase_name] = box

        after_initial: TubeSideImage | None = None
        if len(raw["after"]) >= 2:
            t0_item = raw["after"][0]
            t0_image = reader.read(t0_item, cv2.IMREAD_COLOR)
            if t0_image is not None:
                tube_t0_mask = mask_of("tube", "before")
                gel_t0_mask = mask_of("gel", "before")
                found_t0 = _bounding_box(tube_t0_mask) if tube_t0_mask is not None else None
                box_t0 = found_t0 or _column_box(t0_image.shape, position.hole_index)
                crop_t0, _, _ = _crop(t0_image, box_t0, CROP_LONG_SIDE)
                size_t0 = (crop_t0.shape[1], crop_t0.shape[0])
                after_initial = TubeSideImage(
                    image=crop_t0,
                    gel=_contours(_crop_mask(gel_t0_mask, box_t0, size_t0))
                    if gel_t0_mask is not None
                    else (),
                    tube=_contours(_crop_mask(tube_t0_mask, box_t0, size_t0))
                    if tube_t0_mask is not None
                    else (),
                    source_name=Path(t0_item.path).name,
                    recorded_at=t0_item.created_at,
                )

        sequences: dict[str, list[Image]] = {"before": [], "after": []}
        for phase_name in ("before", "after"):
            seq_box = boxes[phase_name]
            if seq_box is None:
                continue
            box = seq_box
            for item in raw[phase_name]:
                frame = reader.read(item, cv2.IMREAD_COLOR)
                if frame is not None:
                    thumb, _, _ = _crop(frame, box, SEQUENCE_LONG_SIDE)
                    sequences[phase_name].append(thumb)
        result = TubeImages(
            experiment_id=experiment_id,
            tube_no=tube_no,
            row_index=position.row_index,
            before=sides["before"],
            after=sides["after"],
            sequence_before=tuple(sequences["before"]),
            sequence_after=tuple(sequences["after"]),
            warnings=tuple(reader.warnings),
            after_initial=after_initial,
        )
        outcome = "partial" if result.warnings else "success"
        self._audit_image_access(
            session, user, experiment_id, f"管{tube_no:02d}", outcome, warnings=result.warnings
        )
        return result

    def _load_algorithm_tube_images(
        self,
        *,
        experiment_id: str,
        tube_no: int,
        row_index: int,
        hole_index: int,
        files: Sequence[MediaFile],
        crop_paths: Mapping[str, str] | None,
        tube_mask_paths: Mapping[str, str] | None,
        reader: _Reader,
    ) -> TubeImages | None:
        by_resolved: dict[Path, MediaFile] = {}
        by_tail: dict[tuple[str, str], MediaFile] = {}
        for item in files:
            p = Path(item.path)
            if p.parent.name:
                by_tail[(p.parent.name.lower(), p.name.lower())] = item
            try:
                by_resolved[p.resolve()] = item
            except OSError:
                continue

        def _resolve_media(raw_path: str | None) -> tuple[Path, MediaFile | None] | None:
            """把记录的路径还原成本机文件；绝不按文件名跨目录猜测。"""
            if not raw_path:
                return None
            text = str(raw_path)
            normalized = text.replace("\\", "/")
            pure = PurePosixPath(normalized)
            candidates: list[Path] = []
            if pure.is_absolute() or PureWindowsPath(text).is_absolute():
                candidates.append(Path(text))
                # 换机器后旧绝对路径失效：按 images|videos/<试验>/... 尾段挂到本机数据目录。
                relocated = _relocate(normalized, experiment_id, self._media_root)
                if relocated is not None:
                    candidates.append(relocated)
            else:
                if self._media_root is not None:
                    candidates.append(self._media_root.joinpath(*pure.parts))
                candidates.append(Path(text))
            for candidate in candidates:
                if not candidate.is_file():
                    continue
                try:
                    media_item = by_resolved.get(candidate.resolve())
                except OSError:
                    media_item = None
                return candidate, media_item
            # 只做“目录名 + 文件名”同时匹配：单管裁剪图的文件名叫 t_pre/t0/t2，
            # 与整排关键帧同名，单按文件名兜底会把整排图当成单管显示。
            tail_hit = by_tail.get((pure.parent.name.lower(), pure.name.lower()))
            if tail_hit is not None:
                return Path(tail_hit.path), tail_hit
            return None

        selected: dict[str, tuple[Path, MediaFile | None]] = {}
        if crop_paths:
            for key in ("t_pre", "t2", "t0"):
                raw = crop_paths.get(key)
                if not raw:
                    continue
                resolved = _resolve_media(raw)
                if resolved is None:
                    reader.warn(ImageWarning.CROP_UNRESOLVED)
                    continue
                selected[key] = resolved

        # 翻转后这一帧的记录路径失效时，用按目录校验过的单管裁剪图补上；
        # 补不到就交给下面的“整排原图 + 掩码”分支，绝不猜同名文件。
        if selected.get("t2") is None and selected.get("t0") is None:
            for key, found_item in latest_tube_crops(files, hole_index).items():
                if key in ("t2", "t0") and key not in selected:
                    selected[key] = (Path(found_item.path), found_item)

        after_entry = selected.get("t2") or selected.get("t0")
        if after_entry is not None:
            sides: dict[str, TubeSideImage | None] = {"before": None, "after": None}
            sequences: dict[str, tuple[Image, ...]] = {"before": (), "after": ()}
            side_entries = (("before", selected.get("t_pre")), ("after", after_entry))
            for side_key, entry in side_entries:
                if entry is None:
                    continue
                path, media_item = entry
                image = (
                    reader.read(media_item, cv2.IMREAD_COLOR)
                    if media_item is not None
                    else reader.read_path(path, cv2.IMREAD_COLOR)
                )
                if image is None:
                    continue
                cropped = resize_to_long_side(np.ascontiguousarray(image), CROP_LONG_SIDE)
                thumb = resize_to_long_side(np.ascontiguousarray(image), SEQUENCE_LONG_SIDE)
                sides[side_key] = TubeSideImage(
                    image=cropped,
                    gel=(),
                    tube=(),
                    source_name=path.name,
                    recorded_at=(
                        media_item.created_at if media_item is not None else self._clock()
                    ),
                )
                sequences[side_key] = (thumb, thumb, thumb)
            return TubeImages(
                experiment_id=experiment_id,
                tube_no=tube_no,
                row_index=row_index,
                before=sides["before"],
                after=sides["after"],
                sequence_before=sequences["before"],
                sequence_after=sequences["after"],
                warnings=tuple(reader.warnings),
            )

        # 若无单管裁剪图（如 count_mismatch 导致未生成 crop_paths）但存在算法整排原图：
        # 优先使用该管在任一帧（t_pre / t0 / t2）的真实试管掩码外接框裁剪，避免 8 等分切到暗箱黑边。
        algo_frames = latest_algorithm_images(files)
        raw_frames = latest_raw_images(files)
        if not algo_frames or raw_frames["before"] or raw_frames["after"]:
            return None

        mask_boxes: dict[str, tuple[int, int, int, int]] = {}
        if tube_mask_paths:
            for frame_key in ("t_pre", "t0", "t2"):
                resolved_mask = _resolve_media(tube_mask_paths.get(frame_key))
                if resolved_mask is None:
                    continue
                m_path, m_item = resolved_mask
                mask_img = (
                    reader.read(m_item, cv2.IMREAD_GRAYSCALE)
                    if m_item is not None
                    else reader.read_path(m_path, cv2.IMREAD_GRAYSCALE)
                )
                if mask_img is not None:
                    found_box = _bounding_box(mask_img)
                    if found_box is not None:
                        mask_boxes[frame_key] = found_box

        shared_box = mask_boxes.get("t0") or mask_boxes.get("t2") or mask_boxes.get("t_pre")
        if shared_box is None:
            reader.warn(ImageWarning.NO_MASKS)

        fallback_sides: dict[str, TubeSideImage | None] = {"before": None, "after": None}
        fallback_seq: dict[str, tuple[Image, ...]] = {"before": (), "after": ()}
        after_key = "t2" if algo_frames.get("t2") is not None else "t0"
        for side_key, frame_key in (("before", "t_pre"), ("after", after_key)):
            frame_item = algo_frames.get(frame_key)
            if frame_item is None:
                continue
            full_img = reader.read(frame_item, cv2.IMREAD_COLOR)
            if full_img is None:
                continue
            box = mask_boxes.get(frame_key) or shared_box or _column_box(full_img.shape, hole_index)
            crop, _, _ = _crop(full_img, box, CROP_LONG_SIDE)
            thumb, _, _ = _crop(full_img, box, SEQUENCE_LONG_SIDE)
            fallback_sides[side_key] = TubeSideImage(
                image=crop,
                gel=(),
                tube=(),
                source_name=Path(frame_item.path).name,
                recorded_at=frame_item.created_at,
            )
            fallback_seq[side_key] = (thumb, thumb, thumb)
        return TubeImages(
            experiment_id=experiment_id,
            tube_no=tube_no,
            row_index=row_index,
            before=fallback_sides["before"],
            after=fallback_sides["after"],
            sequence_before=fallback_seq["before"],
            sequence_after=fallback_seq["after"],
            warnings=tuple(reader.warnings),
        )

    def _authorize_media_view(
        self, session: Session | None, experiment_id: str, target: str
    ) -> User:
        try:
            return self._auth.authorize(session, Permission.EXPERIMENT_VIEW)
        except AuthError as error:
            self._audit_image_access(session, None, experiment_id, target, "denied", error)
            raise

    def _audit_image_access(
        self,
        session: Session | None,
        user: User | None,
        experiment_id: str,
        target: str,
        outcome: str,
        error: Exception | None = None,
        *,
        warnings: tuple[ImageWarning, ...] = (),
    ) -> None:
        session_user = getattr(session, "user", None)
        actor = (
            user.username if user is not None else getattr(session_user, "username", "anonymous")
        )
        role = user.role if user is not None else getattr(session_user, "role", None)
        detail = f"查看图像：{target}，结果={outcome}"
        if warnings:
            detail += f"，提示={','.join(warning.value for warning in warnings)}"
        if error is not None:
            detail += f"，原因={getattr(error, 'code', type(error).__name__)}"
        self._append_audit(
            AuditEvent(
                occurred_at=self._clock(),
                actor=actor,
                actor_role=role,
                action=AuditAction.IMAGE_ACCESSED,
                detail=detail,
                experiment_id=experiment_id,
            )
        )

    def _append_audit(self, event: AuditEvent) -> None:
        try:
            self._storage.audit.append(event)
        except Exception:
            _log.exception("记录媒体访问审计失败")


__all__ = [
    "CROP_LONG_SIDE",
    "ImageWarning",
    "MediaService",
    "Recording",
    "RowThumbnails",
    "TubeImages",
    "TubeSideImage",
]
