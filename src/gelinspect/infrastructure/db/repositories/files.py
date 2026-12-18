"""视频、图像与报告的文件记录仓储。数据库只存路径与 SHA-256，不存文件内容。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from gelinspect.domain.enums import ReportScope
from gelinspect.domain.plate import ROW_COUNT
from gelinspect.infrastructure.db.media_paths import MediaPaths
from gelinspect.infrastructure.db.models import MediaFileRow, MediaPurgeRow, ReportRow
from gelinspect.infrastructure.db.repositories._common import (
    SessionProvider,
    translate_lock_errors,
)
from gelinspect.interfaces.storage import (
    DuplicateError,
    MediaFile,
    MediaKind,
    MediaRepository,
    NotFoundError,
    ReportRecord,
    ReportRepository,
)

_HEX = frozenset("0123456789abcdef")


def _require_sha256(value: str) -> None:
    """校验 SHA-256 为 64 位小写十六进制。

    Args:
        value: 待校验的文本。

    Raises:
        ValueError: 格式不符。
    """
    if len(value) != 64 or not set(value) <= _HEX:
        raise ValueError("sha256 应为 64 位小写十六进制")


def _translate(error: IntegrityError, what: str) -> Exception:
    """把完整性错误转换为存储层异常。

    Args:
        error: SQLAlchemy 抛出的完整性错误。
        what: 记录的描述。

    Returns:
        外键失败时为 :class:`NotFoundError`，其余为 :class:`DuplicateError`。
    """
    if "FOREIGN KEY" in str(error.orig).upper():
        return NotFoundError(f"{what} 关联的试验不存在")
    return DuplicateError(f"{what} 已存在")


class SqlMediaRepository(MediaRepository):
    """基于 SQLAlchemy 的媒体文件记录仓储。"""

    def __init__(self, sessions: SessionProvider, data_dir: Path | None = None) -> None:
        """记录会话提供者。

        Args:
            sessions: 返回事务会话上下文的可调用对象。
            data_dir: 媒体相对路径的基准目录。
        """
        self._sessions = sessions
        self._paths = MediaPaths(data_dir)

    def add(self, media: MediaFile) -> None:
        """新增记录。

        Args:
            media: 文件记录。

        Raises:
            DuplicateError: 文件标识已存在。
            NotFoundError: 试验不存在。
            ValueError: ``sha256`` 格式不符，或排号超出 1–12。
        """
        _require_sha256(media.sha256)
        if media.row_index is not None and not 1 <= media.row_index <= ROW_COUNT:
            raise ValueError(f"排号应在 1–{ROW_COUNT} 内：{media.row_index}")
        try:
            with translate_lock_errors(), self._sessions() as session:
                session.add(
                    MediaFileRow(
                        file_id=media.file_id,
                        experiment_id=media.experiment_id,
                        kind=media.kind.value,
                        path=self._paths.store(media.path),
                        sha256=media.sha256,
                        row_index=media.row_index,
                        size_bytes=media.size_bytes,
                        created_at=media.created_at,
                        captured_at=media.captured_at,
                        flip_angle_deg=media.flip_angle_deg,
                    )
                )
        except IntegrityError as error:
            raise _translate(error, f"文件 {media.file_id}") from error

    def _to_media(self, row: MediaFileRow) -> MediaFile:
        """ORM 行转文件记录。"""
        return MediaFile(
            file_id=row.file_id,
            experiment_id=row.experiment_id,
            kind=MediaKind(row.kind),
            path=self._paths.load(row.path),
            sha256=row.sha256,
            created_at=row.created_at,
            row_index=row.row_index,
            size_bytes=row.size_bytes,
            captured_at=row.captured_at,
            flip_angle_deg=row.flip_angle_deg,
        )

    def get(self, file_id: str) -> MediaFile | None:
        """按标识查询。

        Args:
            file_id: 文件标识。

        Returns:
            文件记录，不存在时为 None。
        """
        with self._sessions() as session:
            row = session.get(MediaFileRow, file_id)
            return None if row is None else self._to_media(row)

    def purge_state(self, file_id: str) -> str | None:
        """返回清理状态。"""
        with self._sessions() as session:
            row = session.get(MediaPurgeRow, file_id)
            return None if row is None else row.state

    def set_purge_state(self, media: MediaFile, state: str, at: datetime) -> None:
        """保存媒体清理意图或结果。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(MediaPurgeRow, media.file_id)
            if row is None:
                session.add(
                    MediaPurgeRow(
                        file_id=media.file_id,
                        path=self._paths.store(media.path),
                        sha256=media.sha256,
                        state=state,
                        updated_at=at,
                    )
                )
            else:
                row.state, row.updated_at = state, at

    def clear_purge_state(self, file_id: str, *, only_state: str | None = None) -> None:
        """清除保留策略清理状态（可选仅当状态匹配时清除）。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(MediaPurgeRow, file_id)
            if row is None:
                return
            if only_state is not None and row.state != only_state:
                return
            session.delete(row)

    def purge_record_matches(self, media: MediaFile) -> bool:
        """核对清理记录和原始登记的路径、哈希。"""
        with self._sessions() as session:
            row = session.get(MediaPurgeRow, media.file_id)
            return (
                row is not None
                and self._paths.store(row.path) == self._paths.store(media.path)
                and row.sha256 == media.sha256
            )

    def list_for_experiment(
        self,
        experiment_id: str,
        *,
        kind: MediaKind | None = None,
        row_index: int | None = None,
    ) -> list[MediaFile]:
        """列出试验的文件，按排号和记录时间排序。

        Args:
            experiment_id: 试验标识。
            kind: 种类过滤。
            row_index: 排号过滤。

        Returns:
            文件记录列表。
        """
        statement = (
            select(MediaFileRow)
            .where(MediaFileRow.experiment_id == experiment_id)
            .order_by(MediaFileRow.row_index, MediaFileRow.created_at, MediaFileRow.file_id)
        )
        if kind is not None:
            statement = statement.where(MediaFileRow.kind == kind.value)
        if row_index is not None:
            statement = statement.where(MediaFileRow.row_index == row_index)
        with self._sessions() as session:
            return [self._to_media(row) for row in session.execute(statement).scalars()]


class SqlReportRepository(ReportRepository):
    """基于 SQLAlchemy 的报告记录仓储。"""

    def __init__(self, sessions: SessionProvider) -> None:
        """记录会话提供者。

        Args:
            sessions: 返回事务会话上下文的可调用对象。
        """
        self._sessions = sessions

    @staticmethod
    def _to_report(row: ReportRow) -> ReportRecord:
        """ORM 行转报告记录。"""
        return ReportRecord(
            report_id=row.report_id,
            experiment_id=row.experiment_id,
            path=row.path,
            sha256=row.sha256,
            created_by=row.created_by,
            created_at=row.created_at,
            signed=row.signed,
            scope=ReportScope(row.scope)
            if row.scope == ReportScope.EXPERIMENT.value
            else row.scope,
            language=row.language,
            signed_by=row.signed_by,
            signed_at=row.signed_at,
            certificate_sha256=row.certificate_sha256,
            content_sha256=row.content_sha256,
            revision=row.revision,
            supersedes_report_id=row.supersedes_report_id,
            revoked_at=row.revoked_at,
            revoked_by=row.revoked_by,
            revocation_reason=row.revocation_reason,
            signer_signature_path=row.signer_signature_path,
            signer_signature_sha256=row.signer_signature_sha256,
        )

    def add(self, report: ReportRecord) -> None:
        """新增记录。

        Args:
            report: 报告记录。

        Raises:
            DuplicateError: 报告标识已存在。
            NotFoundError: 试验不存在。
            ValueError: ``sha256`` 格式不符。
        """
        _require_sha256(report.sha256)
        if report.certificate_sha256 is not None:
            _require_sha256(report.certificate_sha256)
        if report.content_sha256 is not None:
            _require_sha256(report.content_sha256)
        try:
            with translate_lock_errors(), self._sessions() as session:
                session.add(
                    ReportRow(
                        report_id=report.report_id,
                        experiment_id=report.experiment_id,
                        path=report.path,
                        sha256=report.sha256,
                        created_by=report.created_by,
                        created_at=report.created_at,
                        signed=report.signed,
                        scope=(
                            report.scope.value
                            if isinstance(report.scope, ReportScope)
                            else report.scope
                        ),
                        language=report.language,
                        signed_by=report.signed_by,
                        signed_at=report.signed_at,
                        certificate_sha256=report.certificate_sha256,
                        content_sha256=report.content_sha256,
                        revision=report.revision,
                        supersedes_report_id=report.supersedes_report_id,
                        revoked_at=report.revoked_at,
                        revoked_by=report.revoked_by,
                        revocation_reason=report.revocation_reason,
                        signer_signature_path=report.signer_signature_path,
                        signer_signature_sha256=report.signer_signature_sha256,
                    )
                )
        except IntegrityError as error:
            raise _translate(error, f"报告 {report.report_id}") from error

    def get(self, report_id: str) -> ReportRecord | None:
        """按标识查询。

        Args:
            report_id: 报告标识。

        Returns:
            报告记录，不存在时为 None。
        """
        with self._sessions() as session:
            row = session.get(ReportRow, report_id)
            return None if row is None else self._to_report(row)

    def list_for_experiment(self, experiment_id: str) -> list[ReportRecord]:
        """列出试验的报告，按生成时间排序。

        Args:
            experiment_id: 试验标识。

        Returns:
            报告记录列表。
        """
        with self._sessions() as session:
            rows = session.execute(
                select(ReportRow)
                .where(ReportRow.experiment_id == experiment_id)
                .order_by(ReportRow.created_at, ReportRow.report_id)
            ).scalars()
            return [self._to_report(row) for row in rows]

    def latest_signed_for_experiments(
        self, experiment_ids: Sequence[str]
    ) -> dict[str, ReportRecord]:
        """批量查询指定试验最新一份未撤销的已签署报告，避免 N+1。"""
        ids = list(dict.fromkeys(experiment_ids))
        if not ids:
            return {}
        result: dict[str, ReportRecord] = {}
        with self._sessions() as session:
            rows = session.execute(
                select(ReportRow)
                .where(
                    ReportRow.experiment_id.in_(ids),
                    ReportRow.signed.is_(True),
                    ReportRow.revoked_at.is_(None),
                )
                .order_by(ReportRow.created_at.desc(), ReportRow.report_id.desc())
            ).scalars()
            for row in rows:
                if row.experiment_id and row.experiment_id not in result:
                    result[row.experiment_id] = self._to_report(row)
        return result

    def list_recent(
        self,
        *,
        scope: ReportScope | None = None,
        signed_only: bool = False,
        limit: int = 200,
    ) -> list[ReportRecord]:
        """最近生成的报告，新的在前。

        Args:
            scope: 只看单个试验或单批次的报告，None 为全部。
            signed_only: 只列已签名的。
            limit: 最多条数。

        Returns:
            报告记录列表。
        """
        statement = select(ReportRow)
        if scope is not None:
            statement = statement.where(ReportRow.scope == scope.value)
        else:
            statement = statement.where(ReportRow.scope == ReportScope.EXPERIMENT.value)
        if signed_only:
            statement = statement.where(ReportRow.signed.is_(True), ReportRow.revoked_at.is_(None))
        statement = statement.order_by(ReportRow.created_at.desc(), ReportRow.report_id.desc())
        with self._sessions() as session:
            rows = session.execute(statement.limit(limit)).scalars()
            return [self._to_report(row) for row in rows]

    def revoke_for_experiment(
        self,
        experiment_id: str,
        *,
        revoked_by: str,
        revoked_at: datetime,
        reason: str,
    ) -> list[ReportRecord]:
        """将试验当前有效已签署报告标记为已取消签署，保留原记录与文件。"""
        with translate_lock_errors(), self._sessions() as session:
            rows = list(
                session.execute(
                    select(ReportRow).where(
                        ReportRow.experiment_id == experiment_id,
                        ReportRow.signed.is_(True),
                        ReportRow.revoked_at.is_(None),
                    )
                ).scalars()
            )
            for row in rows:
                row.revoked_at = revoked_at
                row.revoked_by = revoked_by
                row.revocation_reason = reason
            return [self._to_report(row) for row in rows]
