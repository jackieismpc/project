"""报告中心的服务：预览、签署、验签和导出。

* 每个入口先校验权限：预览和验签需要 ``report_view``，打印需要 ``report_print``，
  签署需要 ``experiment_sign``，导出需要 ``data_export``。UI 不碰数据库，只通过这里取数据。
* **签署**是一个原子操作：任一步失败都不留下半成品，试验状态不变（见 :meth:`ReportService.sign`）。
* 已签署的原件保留且禁止直接修改；如需调整须先取消签署，之后方可重新复核并签署新修订版。
  同一份有效签名文件可以反复导出。
* 签名是本地自签证书的，只能“防篡改”，没有第三方 CA 的法律效力。
"""

from __future__ import annotations

import csv
import errno
import hashlib
import io
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, tzinfo
from enum import StrEnum
from io import BytesIO
from pathlib import Path, PureWindowsPath
from typing import Protocol

import numpy as np
from cryptography.hazmat.primitives import hashes, serialization
from numpy.typing import NDArray
from pyhanko.pdf_utils.reader import PdfFileReader
from PySide6.QtGui import QImage, QPagedPaintDevice, QPaintEngine

from gelinspect.domain.entities import AuditEvent, Experiment, User
from gelinspect.domain.enums import (
    AuditAction,
    ReagentKind,
    ReportScope,
)
from gelinspect.domain.permissions import Permission
from gelinspect.domain.signing import SigningBlock, SigningBlocker, signing_blocks
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import (
    AuditQuery,
    AuditRepository,
    ExperimentQuery,
    ExperimentRepository,
    ExperimentSummary,
    PageRequest,
    ReportRecord,
    ReportRepository,
    StateConflictError,
    TelemetryRepository,
    UnitOfWork,
    UserRepository,
)
from gelinspect.services.auth import AuthService, Session
from gelinspect.services.config import CLIENT_COMPANY
from gelinspect.services.encrypted_zip import EncryptedZipError, write_encrypted_zip
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.export_service import ExportPolicy
from gelinspect.services.media_service import MediaService
from gelinspect.services.monitor_service import audit_event
from gelinspect.services.reporting.document import (
    ExperimentSection,
    ReportDocument,
    RowImagePair,
    build_section,
)
from gelinspect.services.reporting.keystore import (
    KeyStore,
    KeyStoreError,
    SigningIdentity,
    certificate_fingerprint,
)
from gelinspect.services.reporting.pdf_signing import sign_pdf_bytes
from gelinspect.services.reporting.renderer import ReportRenderer
from gelinspect.services.reporting.strings import S
from gelinspect.services.reporting.texts import ReportLanguage, ReportTexts
from gelinspect.services.reporting.verify import (
    SignatureVerification,
    VerifyFailure,
    verify_pdf_bytes,
)
from gelinspect.services.review_snapshot import review_snapshot
from gelinspect.services.video.paths import experiment_dir

_log = logging.getLogger(__name__)

_STARTED_MARK = f"{ExperimentState.READY.value} → {ExperimentState.INCUBATING.value}"
"""审计里“开始孵育”那条状态变化的开头，与监控页取开始时间的方式一致。"""
THUMBNAIL_LONG_SIDE = 900
"""8 连图缩略图的长边（像素）。"""


class Signer(Protocol):
    """给 PDF 加数字签名的函数，测试里可以替换成会失败的实现。"""

    def __call__(
        self, pdf: bytes, identity: SigningIdentity, *, signer_name: str, reason: str
    ) -> bytes:
        """签名并返回已签名的 PDF。"""
        ...


class ReportStorage(Protocol):
    """报告服务需要的存储。"""

    @property
    def experiments(self) -> ExperimentRepository:
        """试验仓储。"""
        ...

    @property
    def audit(self) -> AuditRepository:
        """审计仓储。"""
        ...

    @property
    def reports(self) -> ReportRepository:
        """报告记录仓储。"""
        ...

    @property
    def users(self) -> UserRepository:
        """用户仓储。"""
        ...

    @property
    def telemetry(self) -> TelemetryRepository:
        """温度日志仓储。"""
        ...

    def unit_of_work(self) -> AbstractContextManager[UnitOfWork]:
        """开启工作单元。"""
        ...


class CertificateInstallStatus(StrEnum):
    """自动安装本机签名证书的结果状态。"""

    INSTALLED = "installed"
    """已成功安装到当前用户受信任的根证书库。"""
    ALREADY_INSTALLED = "already_installed"
    """当前用户根证书库中已存在该证书，无需重复安装。"""
    CANCELLED = "cancelled"
    """用户在系统安全确认框中取消了安装。"""
    UNSUPPORTED = "unsupported"
    """当前操作系统暂不支持自动安装，需导出后手动导入。"""


@dataclass(frozen=True, slots=True)
class CertificateInstallResult:
    """签名证书自动安装结果。"""

    status: CertificateInstallStatus
    fingerprint: str


class SigningNotAllowedError(ServiceError):
    """现在不能签署，带上全部原因。

    Attributes:
        blocks: 不能签署的原因。
    """

    def __init__(self, blocks: tuple[SigningBlock, ...]) -> None:
        """创建异常。

        Args:
            blocks: 不能签署的原因，非空。
        """
        names = "、".join(block.blocker.value for block in blocks)
        super().__init__(f"现在不能签署：{names}", ServiceErrorCode.SIGN_NOT_ALLOWED)
        self.blocks = blocks


@dataclass(frozen=True, slots=True)
class ReportPreview:
    """一份报告的预览：内容、语言和能否签署。

    Attributes:
        document: 报告内容。
        texts: 报告语言的文字。
        scope: 单个试验。
        experiment_id: 试验标识。
        blocks: 不能签署的原因，空表示可以签署。
        record: 已签署的报告记录（最新一份），没有为 None。
        digest: 页脚的内容摘要。
    """

    document: ReportDocument
    texts: ReportTexts
    scope: ReportScope
    experiment_id: str | None
    blocks: tuple[SigningBlock, ...]
    record: ReportRecord | None
    digest: str

    @property
    def can_sign(self) -> bool:
        """现在能否签署。"""
        return not self.blocks

    @property
    def language(self) -> ReportLanguage:
        """报告语言。"""
        return self.texts.language


@dataclass(frozen=True, slots=True)
class ReportListItem:
    """报告中心按实验展示的一行安全视图。"""

    experiment_id: str
    experiment_type: str
    created_at: datetime
    state: ExperimentState
    sample_batch_nos: tuple[str, ...]
    lal_batch_no: str | None
    endotoxin_batch_no: str | None
    water_batch_no: str | None
    latest_report: ReportRecord | None


@dataclass(frozen=True, slots=True)
class ImportedReportVerification:
    """外部PDF的签名结果及其对应的本地报告记录。"""

    signature_status: str
    message: str
    experiment_id: str | None = None
    matched_report_id: str | None = None
    hash_match: bool = False
    file_sha256: str = ""


@dataclass(frozen=True, slots=True)
class SignedReport:
    """一次签署的结果。

    Attributes:
        record: 入库的报告记录。
        path: 签名文件的绝对路径。
        pages: 页数。
        verification: 签署后立即做的自检结果（必定通过，否则签署失败）。
    """

    record: ReportRecord
    path: Path
    pages: int
    verification: SignatureVerification


@dataclass(frozen=True, slots=True)
class ExportFailure:
    """导出时没能导出的一份报告。

    Attributes:
        report_id: 报告标识。
        reason: ``missing``（文件不存在）、``hash_mismatch``（与库里的哈希不符）、
            ``unsigned``（没有签名）或 ``not_found``（没有这条记录）。
    """

    report_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ExportResult:
    """批量导出的结果。

    Attributes:
        directory: 导出目录。
        exported: 已导出的文件数。
        failures: 没能导出的报告。
        manifest: 清单 CSV 的路径；加密导出时清单在 ZIP 里，这里是 ZIP 的路径。
        elapsed_s: 用时（秒）。
        archive: 加密导出时生成的 ZIP（AES-256），不加密时为 None。
    """

    directory: Path
    exported: int
    failures: tuple[ExportFailure, ...]
    manifest: Path
    elapsed_s: float
    archive: Path | None = None


def bgr_to_qimage(image: NDArray[np.uint8]) -> QImage:
    """把 BGR 数组转成独立拷贝的 ``QImage``（RGB888）。

    Args:
        image: H×W×3 的 BGR 图。

    Returns:
        不依赖原数组内存的图像。
    """
    rgb = np.ascontiguousarray(image[:, :, ::-1])
    height, width = rgb.shape[:2]
    return QImage(rgb.data, width, height, width * 3, QImage.Format.Format_RGB888).copy()


class ReportService:
    """报告的预览、签署、验签、打印记录和导出。"""

    def __init__(
        self,
        auth: AuthService,
        storage: ReportStorage,
        *,
        data_dir: Path,
        keystore: KeyStore,
        media: MediaService | None = None,
        copyright_holder: str = CLIENT_COMPANY,
        include_images: bool = False,
        renderer: ReportRenderer | None = None,
        signer: Signer | None = None,
        clock: Callable[[], datetime] | None = None,
        zone: tzinfo | None = None,
        export_policy: ExportPolicy | None = None,
    ) -> None:
        """创建服务。

        Args:
            auth: 认证服务，用来校验权限和再次验证密码。
            storage: 存储。
            data_dir: 数据目录，报告放在 ``<data_dir>/reports/<试验>/``。
            keystore: 签名证书和私钥。
            media: 读取 8 连图用的媒体服务；没有时报告不能附图。
            copyright_holder: 版权声明的权利人（配置，默认为甲方公司名称）。
            include_images: 报告是否默认附 8 连图缩略页。
            renderer: 排版输出，测试可注入。
            signer: PDF 签名函数，测试可注入会失败的实现。
            clock: 返回带时区当前时间的函数，测试注入。
            zone: 报告里显示时间用的时区，默认本机时区。
            export_policy: 批量导出的加密策略（与 Excel 导出共用），默认不要求加密。
        """
        self._auth = auth
        self._export_policy = export_policy or ExportPolicy()
        self._storage = storage
        self._data_dir = data_dir
        self._keystore = keystore
        self._media = media
        self._holder = copyright_holder
        self._include_images = include_images
        self._renderer = renderer or ReportRenderer(zone=zone)
        self._signer: Signer = signer or sign_pdf_bytes
        self._clock = clock or (lambda: datetime.now(UTC))
        self._zone = zone

    # ------------------------------------------------------------------ 查询

    @property
    def copyright_holder(self) -> str:
        """版权声明里的权利人。"""
        return self._holder

    def set_copyright_holder(self, holder: str) -> None:
        """更换版权声明里的权利人（仪器设置保存后调用），之后生成的报告采用新名称。

        已签署的报告不受影响：它们的内容已经固化在签名文件里。

        Args:
            holder: 新的权利人名称。
        """
        self._holder = holder

    def certificate_info(self, session: Session | None) -> tuple[str, str] | None:
        """本机签名证书的主题和 SHA-256 指纹（不会生成证书）。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。

        Returns:
            ``(主题, 指纹)``；还没有证书时为 None。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        from gelinspect.services.reporting.keystore import certificate_subject

        self._auth.authorize(session, Permission.REPORT_VIEW)
        cert_path = getattr(self._keystore, "certificate_path", None)
        mtime = None
        if isinstance(cert_path, Path):
            try:
                mtime = cert_path.stat().st_mtime_ns
            except OSError:
                mtime = None
        cached: tuple[int | None, tuple[str, str] | None] | None = getattr(
            self, "_cert_info_cache", None
        )
        if cached is not None and cached[0] == mtime:
            return cached[1]
        try:
            certificate = self._keystore.trusted_certificate()
        except KeyStoreError as exc:
            _log.warning("读取签名证书信息失败：%s", exc)
            return None
        if certificate is None:
            self._cert_info_cache: tuple[int | None, tuple[str, str] | None] = (mtime, None)
            return None
        info = (certificate_subject(certificate), certificate_fingerprint(certificate))
        self._cert_info_cache = (mtime, info)
        return info

    def report_experiments(
        self, session: Session | None, limit: int | None = 200
    ) -> list[ExperimentSummary]:
        """可以出报告的试验：已完成和已签署的，新的在前。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            limit: 最多条数；None表示读取全部。

        Returns:
            试验摘要。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.REPORT_VIEW)
        if limit is not None and limit <= 0:
            return []
        items: list[ExperimentSummary] = []
        for state in (ExperimentState.COMPLETED, ExperimentState.SIGNED):
            offset = 0
            while True:
                page_limit = min(1000, limit - offset) if limit is not None else 1000
                page = self._storage.experiments.query(
                    ExperimentQuery(state=state),
                    PageRequest(limit=page_limit, offset=offset),
                )
                items.extend(page.items)
                offset += len(page.items)
                if (
                    not page.items
                    or offset >= page.total
                    or (limit is not None and offset >= limit)
                ):
                    break
        items.sort(key=lambda item: (item.created_at, item.experiment_id), reverse=True)
        return items if limit is None else items[:limit]

    def report_list(
        self, session: Session | None, limit: int | None = None
    ) -> tuple[ReportListItem, ...]:
        """返回报告中心所需的实验及批号筛选字段（批量查询，O(1) SQL）。"""
        self._auth.authorize(session, Permission.REPORT_VIEW)
        summaries = self.report_experiments(session, limit)
        if not summaries:
            return ()
        exp_ids = [s.experiment_id for s in summaries]
        samples_map, reagents_map = self._storage.experiments.report_list_batches(exp_ids)
        signed_map = self._storage.reports.latest_signed_for_experiments(exp_ids)
        items: list[ReportListItem] = []
        for summary in summaries:
            reagents = reagents_map.get(summary.experiment_id, {})
            items.append(
                ReportListItem(
                    experiment_id=summary.experiment_id,
                    experiment_type=summary.experiment_type.value,
                    created_at=summary.created_at,
                    state=summary.state,
                    sample_batch_nos=samples_map.get(summary.experiment_id, ()),
                    lal_batch_no=reagents.get(ReagentKind.LAL_REAGENT),
                    endotoxin_batch_no=reagents.get(ReagentKind.ENDOTOXIN),
                    water_batch_no=reagents.get(ReagentKind.WATER),
                    latest_report=signed_map.get(summary.experiment_id),
                )
            )
        return tuple(items)

    def batch_filter_options(
        self, session: Session | None
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """轻量返回历史记录筛选用的去重批号选项 ``(样品, 鲎试剂, 缓冲液/水, 内毒素)``。"""
        self._auth.authorize(session, Permission.REPORT_VIEW)
        return self._storage.experiments.distinct_batch_options()

    def latest_signed_reports(
        self, session: Session | None, experiment_ids: Sequence[str]
    ) -> list[ReportRecord]:
        """按给定实验标识批量查询最新一份未撤销的已签署报告。"""
        self._auth.authorize(session, Permission.REPORT_VIEW)
        if not experiment_ids:
            return []
        signed_map = self._storage.reports.latest_signed_for_experiments(experiment_ids)
        return [signed_map[eid] for eid in experiment_ids if eid in signed_map]

    # ------------------------------------------------------------------ 预览

    def preview(
        self,
        session: Session | None,
        experiment_id: str,
        language: ReportLanguage = ReportLanguage.ZH_CN,
        *,
        with_images: bool | None = None,
    ) -> ReportPreview:
        """单个试验的报告预览。

        语言由调用方在本次预览开始时按客户端语言快照提供。已签署版本保留原件；
        不同语言的输出需要生成并签署新的版本。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            experiment_id: 试验标识。
            language: 本次操作开始时的客户端语言快照。
            with_images: 是否附 8 连图，默认取配置。

        Returns:
            预览，``blocks`` 说明现在能否签署。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 试验不存在。
        """
        self._auth.authorize(session, Permission.REPORT_VIEW)
        experiment = self._load(experiment_id)
        record = self._latest_signed(experiment_id)
        sig_png: bytes | None = None
        sig_sha256: str | None = None
        if record is not None and experiment.state is ExperimentState.SIGNED:
            sig_png = self._read_signature_bytes(
                record.signer_signature_path, expected_sha256=record.signer_signature_sha256
            )
            sig_sha256 = record.signer_signature_sha256 if sig_png is not None else None
        section = self._section(
            experiment,
            signer_signature_png=sig_png,
            signer_signature_sha256=sig_sha256,
        )
        images: dict[str, tuple[RowImagePair, ...]] = {}
        if self._wants_images(with_images) and session is not None:
            images[experiment_id] = self._images(session, experiment_id)
        document = ReportDocument(
            scope=ReportScope.EXPERIMENT,
            sections=(section,),
            copyright_holder=self._holder,
            signed_by=section.signer_name,
            signed_at=experiment.signed_at,
            images=images,
        )
        blocks = list(signing_blocks(experiment))
        if not blocks and session is not None and self._load_user_signature(session.user) is None:
            blocks.append(SigningBlock(SigningBlocker.SIGNATURE_MISSING))
        return ReportPreview(
            document=document,
            texts=ReportTexts(language),
            scope=ReportScope.EXPERIMENT,
            experiment_id=experiment_id,
            blocks=tuple(blocks),
            record=record,
            digest=document.content_digest(),
        )

    def paint(
        self, session: Session | None, preview: ReportPreview, device: QPagedPaintDevice
    ) -> int:
        """按设备类型授权预览绘制或实际打印。

        Args:
            session: 当前会话。
            preview: 预览。
            device: 分页设备。只有 Qt 记录型预览引擎允许只读绘制。

        Returns:
            页数。

        Raises:
            PermissionDeniedError: 没有查看或打印权限。
        """
        self._auth.authorize(session, Permission.REPORT_VIEW)
        engine = device.paintEngine()
        if engine is None or engine.type() != QPaintEngine.Type.Picture:
            self._auth.authorize(session, Permission.REPORT_PRINT)
        return self._renderer.paint(preview.document, preview.texts, device)

    def record_print(self, session: Session | None, preview: ReportPreview) -> None:
        """写一条“打印”审计。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            preview: 打印的报告。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        user = self._auth.authorize(session, Permission.REPORT_PRINT)
        target = preview.experiment_id or "未知实验"
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_PRINTED,
                detail=(
                    f"打印报告 {target}（{'已签署' if preview.document.signed else '未签署'}，"
                    f"内容摘要 {preview.digest}）"
                ),
                experiment_id=preview.experiment_id,
            )
        )

    # ------------------------------------------------------------------ 签署

    def sign(
        self,
        session: Session | None,
        experiment_id: str,
        password: str,
        language: ReportLanguage = ReportLanguage.ZH_CN,
        *,
        with_images: bool | None = None,
        comment: str = "",
    ) -> SignedReport:
        """签署试验并生成带数字签名的 PDF。

        步骤：校验权限 → 检查签署前提 → 再次验证密码 → 写入签署人和时间 → 生成 PDF →
        PAdES 签名并自检 → 落盘 → 同一个工作单元里更新状态为“已签署”、写签署人和时间、
        报告记录（含文件 SHA-256）和审计。**任一步失败都不留半成品**：文件被删除，数据库不变，
        试验仍是“已完成”。

        Args:
            session: 调用者的会话，需要 ``experiment_sign`` 权限。
            experiment_id: 试验标识。
            password: 签署人再次输入的密码。
            language: 报告语言。
            with_images: 是否附 8 连图，默认取配置。
            comment: 签署注释（选填），非空时记入签署审计记录。

        Returns:
            签署结果。

        Raises:
            PermissionDeniedError: 没有权限。
            SigningNotAllowedError: 有待复核、缺少结果或状态不对。
            InvalidCredentialsError: 密码错误（计入登录失败次数，写审计）。
            ServiceError: 试验不存在、签署失败（``SIGN_FAILED``）、
                试验被别处改过（``SIGN_CONFLICT``）。
            StorageBusyError: 数据库忙，什么都没有写入，可重试。
        """
        user = self._auth.authorize(session, Permission.EXPERIMENT_SIGN)
        assert session is not None
        experiment = self._load(experiment_id)
        if experiment.state is ExperimentState.SIGNED:
            raise SigningNotAllowedError((SigningBlock(SigningBlocker.ALREADY_SIGNED),))
        blocks = list(signing_blocks(experiment))
        signer_sig = self._load_user_signature(user)
        if signer_sig is None:
            blocks.append(SigningBlock(SigningBlocker.SIGNATURE_MISSING))
        if blocks:
            raise SigningNotAllowedError(tuple(blocks))
        assert signer_sig is not None
        sig_path, sig_sha256, sig_png = signer_sig
        latest = self._latest_signed(experiment_id)
        is_revision = False
        has_new_review = False
        self._auth.confirm_password(session, password, purpose="签署")
        before = experiment.state
        now = self._clock()
        latest_review_at = max(
            (
                entry.reviewed_at
                for result in experiment.results.values()
                for entry in result.review_history
            ),
            default=None,
        )
        if is_revision and (
            latest is None
            or (latest.signed_at is not None and now <= latest.signed_at)
            or (has_new_review and latest_review_at is not None and now <= latest_review_at)
        ):
            raise SigningNotAllowedError((SigningBlock(SigningBlocker.ALREADY_SIGNED),))
        if is_revision:
            experiment.revise_signature(user.username, now)
        else:
            experiment.sign(user.username, now)
        images: dict[str, tuple[RowImagePair, ...]] = {}
        report_id = uuid.uuid4().hex
        final: Path | None = None
        staged: Path | None = None
        installed = False
        try:
            if self._wants_images(with_images):
                images[experiment_id] = self._images(session, experiment_id)
            section = self._section(
                experiment,
                signer=user,
                signer_signature_png=sig_png,
                signer_signature_sha256=sig_sha256,
            )
            document = ReportDocument(
                scope=ReportScope.EXPERIMENT,
                sections=(section,),
                copyright_holder=self._holder,
                signed_by=user.display_name,
                signed_at=now,
                images=images,
            )
            texts = ReportTexts(language)
            directory = experiment_dir(self._data_dir, "reports", experiment_id)
            all_reports = self._storage.reports.list_for_experiment(experiment_id)
            max_rev = max((item.revision for item in all_reports), default=0)
            revision = max_rev + 1
            prior_report = max(all_reports, key=lambda item: item.revision, default=None)
            name = f"{experiment_id}_rev{revision}.pdf" if revision > 1 else f"{experiment_id}.pdf"
            signed, pages, identity = self._render_and_sign(
                document,
                texts,
                signer_name=user.display_name,
                reason_id=(f"GI-REPORT:{report_id}:{experiment_id}:{document.content_digest()}"),
            )
            final = directory / name
            if final.exists():
                raise FileExistsError(f"报告文件已存在，不覆盖：{final.name}")
            staged = self._stage(directory, name, signed)
        except Exception as exc:
            self._discard(staged, final if installed else None)
            _log.exception("签署试验 %s 失败，没有生成报告", experiment_id)
            raise ServiceError(
                f"签署失败，没有生成报告，试验状态没有改变：{exc}",
                ServiceErrorCode.SIGN_FAILED,
                reason=str(exc)[:200],
            ) from exc
        record = ReportRecord(
            report_id=report_id,
            experiment_id=experiment_id,
            path=self._relative(final),
            sha256=hashlib.sha256(signed).hexdigest(),
            created_by=user.username,
            created_at=now,
            signed=True,
            scope=ReportScope.EXPERIMENT,
            language=language.value,
            signed_by=user.username,
            signed_at=now,
            certificate_sha256=identity.fingerprint,
            content_sha256=document.content_digest(),
            revision=revision,
            supersedes_report_id=prior_report.report_id if prior_report is not None else None,
            signer_signature_path=sig_path,
            signer_signature_sha256=sig_sha256,
        )
        clean_comment = " ".join(comment.split())
        comment_suffix = f"；注释 {clean_comment}" if clean_comment else ""
        events = [
            audit_event(
                user,
                AuditAction.EXPERIMENT_STATE_CHANGED,
                f"{before.value} → {experiment.state.value}（sign）：签署人 {user.username}",
                experiment_id,
                now,
            ),
            audit_event(
                user,
                AuditAction.EXPERIMENT_SIGNED,
                f"{'签署修订版' if is_revision else '签署试验'}并生成报告 {name}；"
                f"版本 {record.revision}；前版 {record.supersedes_report_id or '-'}；"
                f"语言 {language.value}；"
                f"文件 SHA-256 {record.sha256}；内容摘要 {record.content_sha256}；"
                f"证书指纹 {record.certificate_sha256}{comment_suffix}",
                experiment_id,
                now,
            ),
        ]
        try:
            with self._storage.unit_of_work() as uow:
                uow.experiments.update_state(experiment_id, experiment.state, expected=before)
                current = uow.experiments.get(experiment_id)
                if (
                    current is None
                    or review_snapshot(current) != review_snapshot(experiment)
                    or current.assignments != experiment.assignments
                    or current.mvd != experiment.mvd
                    or current.endotoxin_limit != experiment.endotoxin_limit
                ):
                    # 必须比较复核历史和实验级限值（MVD/内毒素限值），
                    # 才能阻止并发修改后仍提交旧内容生成的报告。
                    raise StateConflictError(f"试验 {experiment_id} 的内容已在签署期间改变")
                # 状态和复核历史都可能不变（例如同一签署状态下的双语修订），
                # 因此还要确认最新签署版本没有在本次渲染期间被其他操作推进。
                current_signed = [
                    item
                    for item in uow.reports.list_for_experiment(experiment_id)
                    if item.signed and item.revoked_at is None
                ]
                current_latest = max(current_signed, key=lambda item: item.revision, default=None)
                expected_version = None if latest is None else (latest.report_id, latest.revision)
                actual_version = (
                    None
                    if current_latest is None
                    else (current_latest.report_id, current_latest.revision)
                )
                if actual_version != expected_version:
                    raise StateConflictError(f"试验 {experiment_id} 的签署版本已被其他操作更新")
                uow.experiments.record_signature(
                    experiment_id, signed_by=user.username, signed_at=now
                )
                uow.reports.add(record)
                uow.audit.append_many(events)
                # 文件放到最终位置是提交前的最后一步：之后只剩提交，提交失败时下面删除它。
                try:
                    os.link(staged, final)
                except FileExistsError as exc:
                    raise StateConflictError(f"报告文件已由其他操作创建：{final.name}") from exc
                except OSError as exc:
                    _log.exception(
                        "无法安全安装签署报告 %s；请检查目录权限及文件系统硬链接支持",
                        final,
                    )
                    reason = (
                        "报告目录所在文件系统不支持硬链接"
                        if exc.errno in {errno.EOPNOTSUPP, errno.ENOTSUP}
                        else "报告目录无法创建硬链接，请检查目录权限和文件系统"
                    )
                    raise ServiceError(
                        f"{reason}，无法安全保存签署文件；请更换为支持硬链接且可写的目录后重试",
                        ServiceErrorCode.SIGN_FAILED,
                        reason=str(exc)[:200],
                    ) from exc
                installed = True
                staged.unlink()
                staged = None
        except StateConflictError as exc:
            self._discard(staged, final if installed else None)
            raise ServiceError(
                "试验状态已被其他操作改变，请刷新后重试", ServiceErrorCode.SIGN_CONFLICT
            ) from exc
        except BaseException:
            self._discard(staged, final if installed else None)
            raise
        verification = verify_pdf_bytes(signed, identity.certificate, expected_sha256=record.sha256)
        return SignedReport(record=record, path=final, pages=pages, verification=verification)

    def unsign(
        self,
        session: Session | None,
        experiment_id: str,
        password: str,
        *,
        reason: str,
    ) -> Experiment:
        """验证登录密码后取消签署，将试验退回已完成状态并完整记入审计。

        历史已签署 PDF 与报告记录均保留不删除，并标记取消签署元数据。

        Args:
            session: 当前会话，需要 ``experiment_sign`` 权限。
            experiment_id: 试验标识。
            password: 当前操作员登录密码。
            reason: 取消签署原因（必填）。

        Returns:
            状态已回退为 ``COMPLETED`` 的试验对象。

        Raises:
            PermissionDeniedError: 没有签署权限。
            InvalidCredentialsError: 密码错误。
            ServiceError: 原因未填、试验不存在、未处于已签署状态或状态冲突。
            StorageBusyError: 数据库正忙。
        """
        user = self._auth.authorize(session, Permission.EXPERIMENT_SIGN)
        assert session is not None
        clean_reason = reason.strip()
        if not clean_reason:
            raise ServiceError("取消签署原因必填", ServiceErrorCode.REVIEW_NOTE_REQUIRED)
        if len(clean_reason) > 1000:
            raise ServiceError("取消签署原因过长", ServiceErrorCode.REVIEW_NOTE_REQUIRED, max=1000)
        experiment = self._load(experiment_id)
        if experiment.state is not ExperimentState.SIGNED:
            raise ServiceError(
                "试验当前未处于已签署状态，无法取消签署",
                ServiceErrorCode.SIGN_CONFLICT,
            )
        self._auth.confirm_password(session, password, purpose="取消签署")
        before = experiment.state
        previous_signer = experiment.signed_by or "-"
        now = self._clock()
        experiment.unsign()
        try:
            with self._storage.unit_of_work() as uow:
                uow.experiments.update_state(experiment_id, experiment.state, expected=before)
                uow.experiments.clear_signature(experiment_id)
                revoked = uow.reports.revoke_for_experiment(
                    experiment_id,
                    revoked_by=user.username,
                    revoked_at=now,
                    reason=clean_reason,
                )
                revoked_ids = "、".join(f"{r.report_id}(v{r.revision})" for r in revoked) or "-"
                uow.audit.append_many(
                    [
                        audit_event(
                            user,
                            AuditAction.EXPERIMENT_UNSIGNED,
                            f"取消签署 {experiment_id}：原签署人 {previous_signer}，"
                            f"撤销报告 {revoked_ids}；原因：{clean_reason}",
                            experiment_id,
                            now,
                        ),
                        audit_event(
                            user,
                            AuditAction.EXPERIMENT_STATE_CHANGED,
                            f"{before.value} → {experiment.state.value}（unsign）："
                            f"操作人 {user.username}；原因：{clean_reason}",
                            experiment_id,
                            now,
                        ),
                    ]
                )
        except StateConflictError as exc:
            raise ServiceError(
                "试验状态已被其他操作改变，请刷新后重试", ServiceErrorCode.SIGN_CONFLICT
            ) from exc
        return experiment

    # ------------------------------------------------------------------ 验签

    def verify_imported_file(
        self, session: Session | None, path: Path
    ) -> ImportedReportVerification:
        """验签并按签名内报告标识、实验标识、内容摘要和证书指纹关联本地报告。"""
        user = self._auth.authorize(session, Permission.REPORT_VIEW)
        try:
            pdf = path.read_bytes()
        except OSError as exc:
            result = ImportedReportVerification("unknown", f"无法读取文件：{exc}")
            self._audit_best_effort(
                AuditEvent(
                    occurred_at=self._clock(),
                    actor=user.username,
                    actor_role=user.role,
                    action=AuditAction.REPORT_VERIFIED,
                    detail=f"导入PDF校验：{path.name}，无法读取",
                )
            )
            return result

        file_sha = hashlib.sha256(pdf).hexdigest()
        try:
            reader = PdfFileReader(BytesIO(pdf))
            signatures = list(reader.embedded_regular_signatures)
        except Exception:
            status = "corrupt"
            reason = "PDF结构损坏，无法读取数字签名"
            signatures = []
        else:
            status = "unknown"
            reason = "未找到可验证的数字签名"

        report_id: str | None = None
        experiment_id: str | None = None
        digest: str | None = None
        verification = None
        if not signatures:
            if status != "corrupt":
                status = "unsigned"
                reason = "PDF没有数字签名"
        elif len(signatures) != 1:
            status = "invalid"
            reason = "PDF包含多个签名，不能关联到单一报告版本"
        else:
            embedded = signatures[0]
            verification = verify_pdf_bytes(pdf, None)
            raw_reason = str(embedded.sig_object.get("/Reason", ""))
            match = re.search(r"GI-REPORT:([0-9a-f]{32}):([^:|]+):([0-9a-f]{64})", raw_reason)
            if match:
                report_id, experiment_id, digest = match.groups()
            if not verification.signature_intact:
                status = "invalid"
                reason = "数字签名无效或签署后PDF内容被改动"
            elif report_id is None:
                status = "external"
                reason = "数字签名有效，但签名中没有本系统报告标识"
            else:
                record = self._storage.reports.get(report_id)
                if record is None or record.experiment_id is None:
                    status = "external"
                    reason = "数字签名有效，但找不到对应的本系统报告"
                elif (
                    record.experiment_id != experiment_id
                    or record.content_sha256 != digest
                    or record.certificate_sha256 != verification.certificate_sha256
                ):
                    status = "invalid"
                    reason = "签名标识、报告内容摘要或证书指纹与报告记录不一致"
                else:
                    try:
                        trusted_certs = self._keystore.trusted_certificates()
                    except KeyStoreError as exc:
                        _log.warning("读取受信任签名证书失败：%s", exc)
                        status = "invalid"
                        reason = f"无法读取本机签名证书：{exc}"
                    else:
                        local = verify_pdf_bytes(pdf, trusted_certs)
                        trusted_fps = {certificate_fingerprint(c) for c in trusted_certs}
                        if local.ok and record.revoked_at is not None:
                            status = "invalid"
                            reason = (
                                f"PDF数字签名完整，但对应报告（第 {record.revision} 版）已于 "
                                f"{record.revoked_at.astimezone().strftime('%Y-%m-%d %H:%M')} "
                                f"由 {record.revoked_by or '-'} 取消签署"
                                f"（原因：{record.revocation_reason or '-'}）"
                            )
                        elif local.ok:
                            status = "valid"
                            reason = (
                                f"数字签名有效，对应实验 {record.experiment_id} 的报告"
                                f"第 {record.revision} 版"
                            )
                        elif (
                            local.signature_intact
                            and trusted_certs
                            and local.certificate_sha256 not in trusted_fps
                        ):
                            status = "external"
                            reason = "数字签名有效，但签署证书不属于本系统"
                        else:
                            status = "invalid"
                            reason = "数字签名没有通过本机报告证书验证"

        matched = self._storage.reports.get(report_id) if report_id else None
        result = ImportedReportVerification(
            signature_status=status,
            message=reason,
            experiment_id=matched.experiment_id if status == "valid" and matched else None,
            matched_report_id=matched.report_id if status == "valid" and matched else None,
            hash_match=matched is not None and matched.sha256 == file_sha,
            file_sha256=file_sha,
        )
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_VERIFIED,
                detail=(
                    f"导入PDF签名校验：{path.name}；状态 {status}；"
                    f"报告 {result.matched_report_id or '-'}；实验 {result.experiment_id or '-'}"
                ),
                experiment_id=result.experiment_id,
            )
        )
        return result

    def verify_report(self, session: Session | None, report_id: str) -> SignatureVerification:
        """重新验签一份已入库的报告：签名、证书、是否覆盖整个文件，以及文件 SHA-256。

        结果（包括失败）写审计。文件被篡改、被替换、丢失都会得到明确原因。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            report_id: 报告标识。

        Returns:
            验签结果。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 没有这条报告记录。
        """
        user = self._auth.authorize(session, Permission.REPORT_VIEW)
        record = self._storage.reports.get(report_id)
        if record is None:
            raise ServiceError(f"报告不存在：{report_id}", ServiceErrorCode.REPORT_NOT_FOUND)
        path = self.resolve(record)
        try:
            data = path.read_bytes()
        except OSError:
            result = SignatureVerification(
                ok=False,
                failures=(VerifyFailure.FILE_MISSING,),
                signature_intact=False,
                file_sha256="",
            )
        else:
            try:
                trusted_certs = self._keystore.trusted_certificates()
            except KeyStoreError as exc:
                _log.warning("读取受信任签名证书失败：%s", exc)
                result = verify_pdf_bytes(data, None, expected_sha256=record.sha256)
            else:
                result = verify_pdf_bytes(data, trusted_certs, expected_sha256=record.sha256)
            if record.revoked_at is not None and VerifyFailure.REVOKED not in result.failures:
                result = replace(
                    result,
                    ok=False,
                    failures=(*result.failures, VerifyFailure.REVOKED),
                )
        self._audit_verification(user, record.experiment_id, path.name, result)
        return result

    def verify_file(self, session: Session | None, path: Path) -> SignatureVerification:
        """验证任意一个 PDF 文件（例如别处拷来的报告）。不核对文件哈希，只验签名和证书。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            path: PDF 文件。

        Returns:
            验签结果。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        user = self._auth.authorize(session, Permission.REPORT_VIEW)
        try:
            data = path.read_bytes()
        except OSError:
            result = SignatureVerification(
                ok=False,
                failures=(VerifyFailure.FILE_MISSING,),
                signature_intact=False,
                file_sha256="",
            )
        else:
            try:
                trusted_certs = self._keystore.trusted_certificates()
            except KeyStoreError as exc:
                _log.warning("读取受信任签名证书失败：%s", exc)
                result = verify_pdf_bytes(data, None)
            else:
                result = verify_pdf_bytes(data, trusted_certs)
        self._audit_verification(user, None, path.name, result)
        return result

    # ------------------------------------------------------------------ 导出

    def export_report_file(
        self, session: Session | None, report_id: str, destination: Path
    ) -> Path:
        """把一份已签署报告导出为指定文件（同一份签名文件，可反复导出）。

        Args:
            session: 调用者的会话，需要 ``data_export`` 权限。
            report_id: 报告标识。
            destination: 目标文件路径，已存在时覆盖（用户在保存对话框里已确认）。

        Returns:
            写出的文件路径。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 没有这条记录、文件缺失或与库里的哈希不符（拒绝导出被改动的文件）。
        """
        user = self._auth.authorize(session, Permission.DATA_EXPORT)
        record = self._storage.reports.get(report_id)
        if record is None or not record.signed or record.revoked_at is not None:
            raise ServiceError(
                f"报告不存在或已取消签署：{report_id}", ServiceErrorCode.REPORT_NOT_FOUND
            )
        data = self._read_checked(record)
        self._write_file_atomically(destination, data)
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_EXPORTED,
                detail=f"导出报告 {Path(record.path).name} → {destination.name}"
                f"（SHA-256 {record.sha256}）",
                experiment_id=record.experiment_id,
            )
        )
        return destination

    def export_experiment_pdf(
        self,
        session: Session | None,
        experiment_id: str,
        destination: Path,
        language: ReportLanguage = ReportLanguage.ZH_CN,
    ) -> Path:
        """导出实验报告为 PDF（无论是否已签署均可导出）。

        已签署且未撤销的实验直接导出带数字签名的正式 PDF；未签署的实验按当前预览排版导出。

        Args:
            session: 调用者的会话，需要 ``data_export`` 权限。
            experiment_id: 试验标识。
            destination: 目标文件路径，已存在时覆盖（用户在保存对话框里已确认）。
            language: 未签署报告的排版语言。

        Returns:
            写出的文件路径。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 试验不存在、渲染失败或已签署文件校验失败。
        """
        user = self._auth.authorize(session, Permission.DATA_EXPORT)
        record = self._latest_signed(experiment_id)
        if record is not None:
            return self.export_report_file(session, record.report_id, destination)
        preview = self.preview(session, experiment_id, language)
        pdf_bytes, pages = self._renderer.render_pdf(preview.document, preview.texts)
        self._write_file_atomically(destination, pdf_bytes)
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_EXPORTED,
                detail=f"导出未签署报告 {experiment_id} → {destination.name}（{pages} 页）",
                experiment_id=experiment_id,
            )
        )
        return destination

    def export_signing_certificate(self, session: Session | None, destination: Path) -> Path:
        """导出本机报告签名公钥证书（不含私钥），供 WPS / Adobe 等阅读器导入信任。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            destination: 目标证书文件路径（``.pem`` 写 PEM，``.cer``/``.crt`` 等写 DER）。

        Returns:
            写出的文件路径。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 证书不可用或写入失败（``EXPORT_FAILED``）。
        """
        user = self._auth.authorize(session, Permission.REPORT_VIEW)
        try:
            certificate = self._keystore.trusted_certificate()
            if certificate is None:
                certificate = self._keystore.load_or_create().certificate
        except KeyStoreError as exc:
            raise ServiceError(
                f"无法读取或生成签名证书：{exc}",
                ServiceErrorCode.EXPORT_FAILED,
                reason=str(exc),
            ) from exc
        encoding = (
            serialization.Encoding.PEM
            if destination.suffix.lower() == ".pem"
            else serialization.Encoding.DER
        )
        data = certificate.public_bytes(encoding)
        self._write_file_atomically(destination, data)
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.DATA_EXPORTED,
                detail=f"导出签名证书：{destination.name}",
            )
        )
        return destination

    def install_signing_certificate(
        self,
        session: Session | None,
        *,
        platform: str | None = None,
        runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    ) -> CertificateInstallResult:
        """在 Windows 上将本机签名证书自动安装到当前用户受信任的根证书颁发机构。

        不需要管理员权限，Windows 会弹出一次系统安全确认窗，由用户点击“是”确认。

        Args:
            session: 调用者的会话，需要 ``report_view`` 权限。
            platform: 目标平台标识（默认 ``sys.platform``，测试可注入）。
            runner: 执行系统命令的函数（测试可注入）。

        Returns:
            安装状态与证书指纹。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 证书不可用或系统命令执行失败（``EXPORT_FAILED``）。
        """
        user = self._auth.authorize(session, Permission.REPORT_VIEW)
        try:
            certificate = self._keystore.trusted_certificate()
            if certificate is None:
                certificate = self._keystore.load_or_create().certificate
        except KeyStoreError as exc:
            raise ServiceError(
                f"无法读取或生成签名证书：{exc}",
                ServiceErrorCode.EXPORT_FAILED,
                reason=str(exc),
            ) from exc

        sha256_fp = certificate.fingerprint(hashes.SHA256()).hex()
        sha1_thumb = certificate.fingerprint(hashes.SHA1()).hex()
        current_platform = platform or sys.platform
        if current_platform != "win32":
            return CertificateInstallResult(
                status=CertificateInstallStatus.UNSUPPORTED,
                fingerprint=sha256_fp,
            )

        def _default_run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return subprocess.run(
                list(cmd),
                capture_output=True,
                text=True,
                check=False,
                creationflags=flags,
            )

        exec_cmd = runner or _default_run
        try:
            verify = exec_cmd(["certutil", "-user", "-verifystore", "Root", sha1_thumb])
        except OSError as exc:
            raise ServiceError(
                f"无法调用系统证书管理工具：{exc}",
                ServiceErrorCode.EXPORT_FAILED,
                reason=str(exc),
            ) from exc
        if verify.returncode == 0:
            return CertificateInstallResult(
                status=CertificateInstallStatus.ALREADY_INSTALLED,
                fingerprint=sha256_fp,
            )

        der_bytes = certificate.public_bytes(serialization.Encoding.DER)
        with tempfile.TemporaryDirectory(prefix="gelinspect-cert-") as temp_dir:
            cert_path = Path(temp_dir) / "gelinspect-signing.cer"
            cert_path.write_bytes(der_bytes)
            try:
                completed = exec_cmd(["certutil", "-user", "-addstore", "Root", str(cert_path)])
            except OSError as exc:
                raise ServiceError(
                    f"无法调用系统证书管理工具：{exc}",
                    ServiceErrorCode.EXPORT_FAILED,
                    reason=str(exc),
                ) from exc

        if completed.returncode == 0:
            self._audit_best_effort(
                AuditEvent(
                    occurred_at=self._clock(),
                    actor=user.username,
                    actor_role=user.role,
                    action=AuditAction.DATA_EXPORTED,
                    detail=f"安装签名证书到当前用户受信任根证书库（指纹 {sha256_fp[:16]}）",
                )
            )
            return CertificateInstallResult(
                status=CertificateInstallStatus.INSTALLED,
                fingerprint=sha256_fp,
            )

        combined = f"{completed.stdout}\n{completed.stderr}".lower()
        cancelled_codes = {1223, -2147023673, 0x800704C7}
        if (
            completed.returncode in cancelled_codes
            or "0x800704c7" in combined
            or "cancel" in combined
            or "取消" in combined
        ):
            return CertificateInstallResult(
                status=CertificateInstallStatus.CANCELLED,
                fingerprint=sha256_fp,
            )

        detail = (completed.stderr or completed.stdout).strip()[:200]
        raise ServiceError(
            f"安装签名证书失败（退出码 {completed.returncode}）：{detail}",
            ServiceErrorCode.EXPORT_FAILED,
            reason=detail or str(completed.returncode),
        )

    def export_reports(
        self,
        session: Session | None,
        report_ids: Sequence[str],
        directory: Path,
        *,
        password: str | None = None,
    ) -> ExportResult:
        """批量导出已签署报告到目录：复制 PDF，并写一份清单 CSV。

        每份文件先与库里的 SHA-256 核对：被改动或缺失的不导出，在清单里标出原因。
        给出密码时，PDF 和清单不落成明文，而是打进目录里的一个 AES-256 加密 ZIP。

        Args:
            session: 调用者的会话，需要 ``data_export`` 权限。
            report_ids: 要导出的报告标识。
            directory: 目标目录，不存在时创建。
            password: 导出密码；开启了导出加密时必须给出。

        Returns:
            导出结果。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 没有选择任何报告（``EXPORT_EMPTY``）、目录无法写入（``EXPORT_FAILED``）。
        """
        user = self._auth.authorize(session, Permission.DATA_EXPORT)
        self._export_policy.check(password)
        if not report_ids:
            raise ServiceError("没有可导出的报告", ServiceErrorCode.EXPORT_EMPTY)
        started = time.perf_counter()
        packed: list[tuple[str, Path | bytes]] = []
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ServiceError(
                f"无法创建导出目录：{exc}", ServiceErrorCode.EXPORT_FAILED, reason=str(exc)
            ) from exc
        rows: list[list[str]] = []
        failures: list[ExportFailure] = []
        exported = 0
        used: set[str] = set()
        for report_id in report_ids:
            record = self._storage.reports.get(report_id)
            if record is None or not record.signed:
                failures.append(ExportFailure(report_id, "not_found"))
                rows.append([report_id, "", "", "", "", "", "", "", "not_found"])
                continue
            if record.revoked_at is not None:
                failures.append(ExportFailure(report_id, "revoked"))
                rows.append(
                    [
                        record.report_id,
                        record.experiment_id or "",
                        "",
                        record.sha256,
                        record.signed_by or "",
                        record.signed_at.isoformat() if record.signed_at else "",
                        record.language,
                        record.content_sha256 or "",
                        "revoked",
                    ]
                )
                continue
            name = _unique_name(Path(record.path).name, used)
            status = "ok"
            try:
                data = self._read_checked(record)
                if password is None:
                    (directory / name).write_bytes(data)
                else:
                    packed.append((name, data))
                exported += 1
            except ServiceError as exc:
                status = (
                    "missing"
                    if exc.code is ServiceErrorCode.REPORT_FILE_MISSING
                    else "hash_mismatch"
                )
                failures.append(ExportFailure(report_id, status))
            except OSError as exc:
                raise ServiceError(
                    f"写入导出目录失败：{exc}", ServiceErrorCode.EXPORT_FAILED, reason=str(exc)
                ) from exc
            rows.append(
                [
                    record.report_id,
                    record.experiment_id or "",
                    name if status == "ok" else "",
                    record.sha256,
                    record.signed_by or "",
                    record.signed_at.isoformat() if record.signed_at else "",
                    record.language,
                    record.content_sha256 or "",
                    status,
                ]
            )
        archive: Path | None = None
        if password is None:
            manifest = self._write_manifest(directory, rows)
        else:
            archive = directory / f"reports_{self._clock():%Y%m%d_%H%M%S}.zip"
            packed.append(("manifest.csv", self._manifest_bytes(rows)))
            try:
                write_encrypted_zip(archive, packed, password)
            except (OSError, EncryptedZipError) as exc:
                raise ServiceError(
                    f"写入导出目录失败：{exc}", ServiceErrorCode.EXPORT_FAILED, reason=str(exc)
                ) from exc
            manifest = archive
        elapsed = time.perf_counter() - started
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_EXPORTED,
                detail=(
                    f"批量导出报告：{exported} 份成功，{len(failures)} 份失败，"
                    f"目录 {directory.name}"
                    + ("" if archive is None else f"，已加密（AES-256 ZIP {archive.name}）")
                ),
            )
        )
        return ExportResult(directory, exported, tuple(failures), manifest, elapsed, archive)

    def export_experiment_reports(
        self,
        session: Session | None,
        experiment_ids: Sequence[str],
        directory: Path,
        *,
        language: ReportLanguage = ReportLanguage.ZH_CN,
        password: str | None = None,
    ) -> ExportResult:
        """按试验标识批量导出实验报告 PDF（无论是否已签署均可导出），并写一份清单 CSV。

        已签署且未撤销的试验直接校验哈希并导出带数字签名的正式 PDF；未签署的试验按当前
        预览排版渲染为 PDF 导出。开启导出加密时打进目录里的 AES-256 加密 ZIP。

        Args:
            session: 调用者的会话，需要 ``data_export`` 权限。
            experiment_ids: 要导出的试验标识列表。
            directory: 目标目录，不存在时创建。
            language: 未签署报告的排版语言。
            password: 导出密码；开启了导出加密时必须给出。

        Returns:
            导出结果。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 没有选择任何试验（``EXPORT_EMPTY``）、目录无法写入（``EXPORT_FAILED``）。
        """
        user = self._auth.authorize(session, Permission.DATA_EXPORT)
        self._export_policy.check(password)
        unique_ids = list(dict.fromkeys(experiment_ids))
        if not unique_ids:
            raise ServiceError("没有可导出的报告", ServiceErrorCode.EXPORT_EMPTY)
        started = time.perf_counter()
        packed: list[tuple[str, Path | bytes]] = []
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ServiceError(
                f"无法创建导出目录：{exc}", ServiceErrorCode.EXPORT_FAILED, reason=str(exc)
            ) from exc
        rows: list[list[str]] = []
        failures: list[ExportFailure] = []
        exported = 0
        used: set[str] = set()
        for experiment_id in unique_ids:
            record = self._latest_signed(experiment_id)
            if record is not None:
                name = _unique_name(Path(record.path).name, used)
                status = "ok"
                try:
                    data = self._read_checked(record)
                    if password is None:
                        (directory / name).write_bytes(data)
                    else:
                        packed.append((name, data))
                    exported += 1
                except ServiceError as exc:
                    status = (
                        "missing"
                        if exc.code is ServiceErrorCode.REPORT_FILE_MISSING
                        else "hash_mismatch"
                    )
                    failures.append(ExportFailure(experiment_id, status))
                except OSError as exc:
                    raise ServiceError(
                        f"写入导出目录失败：{exc}",
                        ServiceErrorCode.EXPORT_FAILED,
                        reason=str(exc),
                    ) from exc
                rows.append(
                    [
                        record.report_id,
                        record.experiment_id or experiment_id,
                        name if status == "ok" else "",
                        record.sha256,
                        record.signed_by or "",
                        record.signed_at.isoformat() if record.signed_at else "",
                        record.language,
                        record.content_sha256 or "",
                        status,
                    ]
                )
                continue
            name = _unique_name(f"{experiment_id}.pdf", used)
            try:
                preview = self.preview(session, experiment_id, language)
                pdf_bytes, _pages = self._renderer.render_pdf(preview.document, preview.texts)
                if password is None:
                    (directory / name).write_bytes(pdf_bytes)
                else:
                    packed.append((name, pdf_bytes))
                exported += 1
            except (ServiceError, RuntimeError) as exc:
                reason = (
                    "not_found"
                    if isinstance(exc, ServiceError)
                    and exc.code is ServiceErrorCode.EXPERIMENT_NOT_FOUND
                    else "render_failed"
                )
                failures.append(ExportFailure(experiment_id, reason))
                rows.append(["", experiment_id, "", "", "", "", language.value, "", reason])
                continue
            except OSError as exc:
                raise ServiceError(
                    f"写入导出目录失败：{exc}",
                    ServiceErrorCode.EXPORT_FAILED,
                    reason=str(exc),
                ) from exc
            digest = hashlib.sha256(pdf_bytes).hexdigest()
            rows.append(
                [
                    "",
                    experiment_id,
                    name,
                    digest,
                    "",
                    "",
                    language.value,
                    "",
                    "unsigned",
                ]
            )
        archive: Path | None = None
        if password is None:
            manifest = self._write_manifest(directory, rows)
        else:
            archive = directory / f"reports_{self._clock():%Y%m%d_%H%M%S}.zip"
            packed.append(("manifest.csv", self._manifest_bytes(rows)))
            try:
                write_encrypted_zip(archive, packed, password)
            except (OSError, EncryptedZipError) as exc:
                raise ServiceError(
                    f"写入导出目录失败：{exc}", ServiceErrorCode.EXPORT_FAILED, reason=str(exc)
                ) from exc
            manifest = archive
        elapsed = time.perf_counter() - started
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_EXPORTED,
                detail=(
                    f"批量导出实验报告：{exported} 份成功，{len(failures)} 份失败，"
                    f"目录 {directory.name}"
                    + ("" if archive is None else f"，已加密（AES-256 ZIP {archive.name}）")
                ),
            )
        )
        return ExportResult(directory, exported, tuple(failures), manifest, elapsed, archive)

    def resolve(self, record: ReportRecord) -> Path:
        """报告文件的绝对路径（记录里存的是相对数据目录的路径）。

        Args:
            record: 报告记录。

        Returns:
            绝对路径。
        """
        path = Path(record.path)
        if path.is_absolute():
            return path
        base = self._data_dir.resolve()
        resolved = (base / path).resolve()
        if not resolved.is_relative_to(base):
            raise ServiceError(
                f"报告路径超出数据目录：{record.path}",
                ServiceErrorCode.REPORT_FILE_MISSING,
                path=record.path,
            )
        return resolved

    # ------------------------------------------------------------------ 内部

    def _load(self, experiment_id: str) -> Experiment:
        experiment = self._storage.experiments.get(experiment_id)
        if experiment is None:
            raise ServiceError(
                f"试验不存在：{experiment_id}",
                ServiceErrorCode.EXPERIMENT_NOT_FOUND,
                id=experiment_id,
            )
        return experiment

    def _latest_signed(self, experiment_id: str) -> ReportRecord | None:
        signed = [
            record
            for record in self._storage.reports.list_for_experiment(experiment_id)
            if record.signed and record.revoked_at is None
        ]
        return max(signed, key=lambda item: item.revision, default=None)

    def _display_name(self, username: str | None) -> str | None:
        if username is None:
            return None
        found = self._storage.users.get_by_username(username)
        return found.display_name if found is not None else username

    def _started_at(self, experiment_id: str) -> datetime | None:
        page = self._storage.audit.query(
            AuditQuery(experiment_id=experiment_id, action=AuditAction.EXPERIMENT_STATE_CHANGED),
            PageRequest(limit=1000),
        )
        times = [
            r.event.occurred_at for r in page.items if r.event.detail.startswith(_STARTED_MARK)
        ]
        return min(times) if times else None

    def _read_signature_bytes(
        self, rel_path: str | None, *, expected_sha256: str | None = None
    ) -> bytes | None:
        if not rel_path:
            return None
        path = Path(rel_path)
        if path.is_absolute() or PureWindowsPath(rel_path).is_absolute():
            _log.warning("拒绝读取绝对路径的电子签名文件：%s", rel_path)
            return None
        base = self._data_dir.resolve()
        resolved = (base / path).resolve()
        if not resolved.is_relative_to(base) or not resolved.is_file():
            return None
        try:
            data = resolved.read_bytes()
        except OSError:
            return None
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
            _log.warning("电子签名文件哈希不匹配：%s", resolved)
            return None
        return data

    def _load_user_signature(self, user: User) -> tuple[str, str, bytes] | None:
        fresh = self._storage.users.get(user.user_id) or user
        if not fresh.signature_path or not fresh.signature_sha256:
            return None
        png = self._read_signature_bytes(
            fresh.signature_path, expected_sha256=fresh.signature_sha256
        )
        if png is None:
            return None
        return fresh.signature_path, fresh.signature_sha256, png

    def _section(
        self,
        experiment: Experiment,
        *,
        signer: User | None = None,
        signer_signature_png: bytes | None = None,
        signer_signature_sha256: str | None = None,
    ) -> ExperimentSection:
        signer_name = (
            signer.display_name if signer is not None else self._display_name(experiment.signed_by)
        )
        return build_section(
            experiment,
            operator_name=self._display_name(experiment.operator) or experiment.operator,
            signer_name=signer_name,
            started_at=self._started_at(experiment.experiment_id),
            temperature_range=self._storage.telemetry.temperature_range(experiment.experiment_id),
            signer_signature_png=signer_signature_png,
            signer_signature_sha256=signer_signature_sha256,
        )

    def _wants_images(self, flag: bool | None) -> bool:
        return self._media is not None and (self._include_images if flag is None else flag)

    def _images(self, session: Session, experiment_id: str) -> tuple[RowImagePair, ...]:
        media = self._media
        if media is None:
            return ()
        pairs: list[RowImagePair] = []
        for row in media.rows_with_images(session, experiment_id):
            thumbnails = media.row_thumbnails(
                session, experiment_id, row, long_side=THUMBNAIL_LONG_SIDE
            )
            pairs.append(
                RowImagePair(
                    row_index=row,
                    before=None if thumbnails.before is None else bgr_to_qimage(thumbnails.before),
                    after=None if thumbnails.after is None else bgr_to_qimage(thumbnails.after),
                )
            )
        return tuple(pairs)

    def _render_and_sign(
        self, document: ReportDocument, texts: ReportTexts, *, signer_name: str, reason_id: str
    ) -> tuple[bytes, int, SigningIdentity]:
        """排版、签名并自检。自检不过就抛异常，绝不交出验不过的文件。"""
        pdf, pages = self._renderer.render_pdf(document, texts)
        identity = self._keystore.load_or_create()
        signed = self._signer(
            pdf, identity, signer_name=signer_name, reason=texts.s(S.SIGN_REASON, id=reason_id)
        )
        check = verify_pdf_bytes(signed, identity.certificate)
        if not check.ok:
            raise RuntimeError(
                "刚生成的签名没有通过自检：" + "、".join(f.value for f in check.failures)
            )
        return signed, pages, identity

    @staticmethod
    def _write_file_atomically(destination: Path, data: bytes) -> Path:
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".part",
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, destination)
            except BaseException:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise ServiceError(
                f"写入导出文件失败：{exc}",
                ServiceErrorCode.EXPORT_FAILED,
                reason=str(exc),
            ) from exc
        return destination

    @staticmethod
    def _stage(directory: Path, name: str, data: bytes) -> Path:
        """先写成同目录下的临时文件并落盘，提交成功后才改成正式名字。"""
        directory.mkdir(parents=True, exist_ok=True)
        staged = directory / f".{name}.{uuid.uuid4().hex}.part"
        try:
            with staged.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            with suppress(OSError):
                staged.unlink(missing_ok=True)
            raise
        return staged

    @staticmethod
    def _discard(staged: Path | None, final: Path | None) -> None:
        """删除签署失败留下的文件。正式文件只在本次签署刚放进去时才会存在，所以可以删。"""
        for path in (staged, final):
            if path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)

    def _relative(self, path: Path) -> str:
        try:
            return path.relative_to(self._data_dir).as_posix()
        except ValueError:
            return str(path)

    def _read_checked(self, record: ReportRecord) -> bytes:
        """读报告文件并核对库里的 SHA-256；不符不放行。"""
        path = self.resolve(record)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ServiceError(
                f"报告文件不存在：{path}", ServiceErrorCode.REPORT_FILE_MISSING, path=str(path)
            ) from exc
        if hashlib.sha256(data).hexdigest() != record.sha256:
            raise ServiceError(
                f"报告文件与入库的 SHA-256 不符，可能已被改动：{path.name}",
                ServiceErrorCode.REPORT_HASH_MISMATCH,
                name=path.name,
            )
        return data

    @staticmethod
    def _write_manifest(directory: Path, rows: list[list[str]]) -> Path:
        path = directory / "manifest.csv"
        if path.exists():
            path = directory / f"manifest_{datetime.now(UTC):%Y%m%d_%H%M%S}.csv"
        path.write_bytes(ReportService._manifest_bytes(rows))
        return path

    @staticmethod
    def _manifest_bytes(rows: list[list[str]]) -> bytes:
        """清单 CSV 的内容（UTF-8 带 BOM，Excel 能直接打开）。"""
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "report_id",
                "experiment_id",
                "file",
                "sha256",
                "signed_by",
                "signed_at",
                "language",
                "content_sha256",
                "status",
            ]
        )
        writer.writerows(rows)
        return buffer.getvalue().encode("utf-8-sig")

    def _audit_verification(
        self,
        user: User,
        experiment_id: str | None,
        name: str,
        result: SignatureVerification,
    ) -> None:
        outcome = "通过" if result.ok else "未通过：" + "、".join(f.value for f in result.failures)
        self._audit_best_effort(
            AuditEvent(
                occurred_at=self._clock(),
                actor=user.username,
                actor_role=user.role,
                action=AuditAction.REPORT_VERIFIED,
                detail=f"验签 {name}：{outcome}",
                experiment_id=experiment_id,
            )
        )

    def _audit_best_effort(self, event: AuditEvent) -> None:
        """写审计；数据库忙时只记日志（导出、打印、验签的结果已经确定，不因此回滚）。"""
        try:
            self._storage.audit.append(event)
        except Exception:
            _log.exception("审计没有写入：%s %s", event.action.value, event.detail)


def _unique_name(name: str, used: set[str]) -> str:
    """导出目录里不重名：同名时加序号。"""
    candidate, stem, suffix, counter = name, Path(name).stem, Path(name).suffix, 1
    while candidate in used:
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    used.add(candidate)
    return candidate
