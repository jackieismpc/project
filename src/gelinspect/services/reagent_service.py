"""试剂溯源：扫码解析、备案校验、锁定判断和校验记录。

扫码内容经 ``interfaces/traceability.py`` 的解析器和备案清单处理，二者由配置注入
（目前是 ``simulation/`` 里的模拟实现，格式和清单待甲方提供）。校验的结论只有一个口径：
:attr:`ScanOutcome.VALID` 才放行，其余（过期、未备案、有效期未知、清单不可用、没有配置）
都锁定流程，**绝不默认通过**。

向导里的每次扫码都在同一事务里写校验记录和审计；``ExperimentService`` 在创建和启动试验时
会用同一套逻辑再校验一次，所以界面被绕过也不会放行。
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Protocol

from gelinspect.domain.entities import AuditEvent, ReagentBatch, User
from gelinspect.domain.enums import AuditAction, ReagentCheckStatus, ReagentKind
from gelinspect.domain.permissions import Permission
from gelinspect.interfaces.storage import (
    AuditRepository,
    ConsumableRecord,
    ConsumableRepository,
    DuplicateError,
    Page,
    PageRequest,
    ReagentBatchEntry,
    ReagentCheckRecord,
    ReagentCheckRepository,
    UnitOfWork,
)
from gelinspect.interfaces.traceability import (
    GovernmentTraceabilityClient,
    ReagentCode,
    ReagentCodeFormatError,
    ReagentCodeParser,
    ReagentInput,
    ReagentRegistry,
    ReagentRegistryUnavailableError,
    SampleCodeProvider,
)
from gelinspect.services.auth import AuthService, Session
from gelinspect.services.errors import ServiceError, ServiceErrorCode

_log = logging.getLogger(__name__)

KIND_NAMES: Mapping[ReagentKind, str] = {
    ReagentKind.LAL_REAGENT: "鲎试剂",
    ReagentKind.ENDOTOXIN: "内毒素",
    ReagentKind.WATER: "检查用水",
}
"""试剂种类的简体中文名，写审计用；界面按当前语言另行翻译。"""

EXPIRING_SOON_DAYS = 30
"""剩余天数不超过它时，试剂溯源页提示“即将到期”。"""


class ScanOutcome(StrEnum):
    """一次扫码校验的结论。"""

    VALID = "valid"
    EXPIRED = "expired"
    NOT_REGISTERED = "not_registered"
    EXPIRY_UNKNOWN = "expiry_unknown"
    KIND_MISMATCH = "kind_mismatch"
    UNREADABLE = "unreadable"
    REGISTRY_UNAVAILABLE = "registry_unavailable"
    NOT_CONFIGURED = "not_configured"


LOCKING_OUTCOMES: frozenset[ScanOutcome] = frozenset(
    {
        ScanOutcome.EXPIRED,
        ScanOutcome.NOT_REGISTERED,
        ScanOutcome.EXPIRY_UNKNOWN,
        ScanOutcome.REGISTRY_UNAVAILABLE,
        ScanOutcome.NOT_CONFIGURED,
    }
)
"""会锁定流程的结论：试剂本身不合格，或无法确认合格。读不出码、种类放错只提示重扫，不锁定。"""

_STATUS_TO_OUTCOME: Mapping[ReagentCheckStatus, ScanOutcome] = {
    ReagentCheckStatus.VALID: ScanOutcome.VALID,
    ReagentCheckStatus.EXPIRED: ScanOutcome.EXPIRED,
    ReagentCheckStatus.NOT_REGISTERED: ScanOutcome.NOT_REGISTERED,
    ReagentCheckStatus.EXPIRY_UNKNOWN: ScanOutcome.EXPIRY_UNKNOWN,
    ReagentCheckStatus.MISSING: ScanOutcome.NOT_CONFIGURED,
}


@dataclass(frozen=True, slots=True)
class ReagentScan:
    """一次扫码校验的结果。

    Attributes:
        raw: 扫码原文。
        outcome: 结论。
        message: 简体中文说明（审计用），界面按结论重新生成当前语言的文字。
        kind: 试剂种类，读不出码时为期望的种类或 None。
        batch_no: 批号，读不出码时为 None。
        product_code: 产品编码。
        expiry_date: 有效期，未知时为 None。
        days_remaining: 距有效期的天数（含当天为 0，已过期为负），未知时为 None。
        labeled_sensitivity: 标示灵敏度，仅鲎试剂有。
        registered: 备案清单中是否有该批次。
    """

    raw: str
    outcome: ScanOutcome
    message: str
    kind: ReagentKind | None = None
    batch_no: str | None = None
    product_code: str | None = None
    expiry_date: date | None = None
    days_remaining: int | None = None
    labeled_sensitivity: float | None = None
    registered: bool = False
    input_mode: str = "scan"

    @property
    def valid(self) -> bool:
        """是否通过校验。"""
        return self.outcome is ScanOutcome.VALID

    @property
    def locks(self) -> bool:
        """是否会锁定流程。"""
        return self.outcome in LOCKING_OUTCOMES

    def to_batch(self) -> ReagentBatch | None:
        """转成试验使用的试剂批次快照。

        Returns:
            批次；读不出码或种类未知时为 None。
        """
        if self.kind is None or self.batch_no is None:
            return None
        return ReagentBatch(
            kind=self.kind,
            batch_no=self.batch_no,
            expiry_date=self.expiry_date,
            registered=self.registered,
            labeled_sensitivity=self.labeled_sensitivity,
        )


class ReagentLockedError(ServiceError):
    """试剂未通过校验，流程被锁定。

    Attributes:
        scans: 每种试剂的校验结果（含合格的）。
    """

    def __init__(self, scans: Mapping[ReagentKind, ReagentScan]) -> None:
        """创建异常。

        Args:
            scans: 每种试剂的校验结果。
        """
        reasons = "；".join(
            f"{KIND_NAMES[kind]}：{scan.message}" for kind, scan in scans.items() if not scan.valid
        )
        super().__init__(f"试剂未通过校验，流程已锁定：{reasons}", ServiceErrorCode.REAGENT_LOCKED)
        self.scans = dict(scans)


class ReagentStorage(Protocol):
    """试剂服务需要的存储。"""

    @property
    def reagent_checks(self) -> ReagentCheckRepository:
        """校验记录仓储。"""
        ...

    @property
    def consumables(self) -> ConsumableRepository:
        """耗材库仓储。"""
        ...

    @property
    def audit(self) -> AuditRepository:
        """审计仓储。"""
        ...

    def unit_of_work(self) -> AbstractContextManager[UnitOfWork]:
        """开启工作单元。"""
        ...


@dataclass(frozen=True, slots=True)
class GovernmentStatus:
    """政府溯源平台的接入状态（占位）。

    Attributes:
        configured: 是否配置了客户端实现。
        enabled: 客户端报告已启用。
    """

    configured: bool
    enabled: bool


class ReagentService:
    """试剂扫码、校验、记录与查询。线程安全（无共享可变状态）。"""

    def __init__(
        self,
        auth: AuthService,
        storage: ReagentStorage,
        *,
        parser: ReagentCodeParser | None = None,
        registry: ReagentRegistry | None = None,
        government: GovernmentTraceabilityClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """创建服务。

        Args:
            auth: 认证服务，用于校验权限。
            storage: 存储。
            parser: 试剂码解析器，没有时所有试剂都无法校验。
            registry: 备案清单，没有时所有试剂都无法校验。
            government: 政府溯源平台客户端（接入预留），没有表示未接入。
            clock: 返回带时区当前时间的函数，测试注入。
        """
        self._auth = auth
        self._storage = storage
        self._parser = parser
        self._registry = registry
        self._government = government
        self._clock = clock or (lambda: datetime.now(UTC))

    # ------------------------------------------------------------------ 校验

    @property
    def configured(self) -> bool:
        """是否配置了解析器和备案清单。"""
        return self._parser is not None and self._registry is not None

    def today(self) -> date:
        """校验使用的日期（本地日历日）。

        Returns:
            今天。
        """
        return self._clock().astimezone().date()

    def evaluate(self, raw: str, expected_kind: ReagentKind | None = None) -> ReagentScan:
        """解析并校验一个试剂码，不校验权限、不写记录。

        供 ``ExperimentService`` 在创建和启动试验时再校验使用；界面入口是 :meth:`scan`。

        Args:
            raw: 扫码原文。
            expected_kind: 期望的试剂种类；码里的种类与之不符时结论是 ``KIND_MISMATCH``。

        Returns:
            校验结果。不抛出解析和备案方面的异常，都表达在结论里。
        """
        original = raw
        text = raw.strip()
        if self._parser is None:
            return ReagentScan(
                raw=original,
                outcome=ScanOutcome.NOT_CONFIGURED,
                message="未配置试剂码解析器或备案清单，无法确认试剂合格",
                kind=expected_kind,
            )
        try:
            code = self._parser.parse(text)
        except ReagentCodeFormatError as error:
            return ReagentScan(
                raw=original,
                outcome=ScanOutcome.UNREADABLE,
                message=str(error),
                kind=expected_kind,
            )
        kind = code.kind or expected_kind
        if kind is None:
            return ReagentScan(
                raw=original,
                outcome=ScanOutcome.UNREADABLE,
                message="试剂码里没有试剂种类",
                batch_no=code.batch_no,
                product_code=code.product_code,
            )
        if expected_kind is not None and kind is not expected_kind:
            return ReagentScan(
                raw=original,
                outcome=ScanOutcome.KIND_MISMATCH,
                message=f"这是{KIND_NAMES[kind]}，不是{KIND_NAMES[expected_kind]}",
                kind=kind,
                batch_no=code.batch_no,
                product_code=code.product_code,
            )
        return self._verify(original, code, kind)

    def _verify(self, raw: str, code: ReagentCode, kind: ReagentKind) -> ReagentScan:
        today = self.today()
        if self._registry is None:
            from_lib = self._verify_from_library(raw, code, kind, today)
            if from_lib is not None:
                return from_lib
            return ReagentScan(
                raw=raw,
                outcome=ScanOutcome.NOT_CONFIGURED,
                message="未配置备案清单，无法确认试剂合格",
                kind=kind,
                batch_no=code.batch_no,
                product_code=code.product_code,
                expiry_date=code.expiry_date,
            )
        try:
            verification = self._registry.verify(code, today)
        except ReagentRegistryUnavailableError as error:
            return ReagentScan(
                raw=raw,
                outcome=ScanOutcome.REGISTRY_UNAVAILABLE,
                message=f"备案清单不可用，无法确认试剂合格：{error}",
                kind=kind,
                batch_no=code.batch_no,
                product_code=code.product_code,
                expiry_date=code.expiry_date,
            )
        if verification.status is ReagentCheckStatus.NOT_REGISTERED:
            from_lib = self._verify_from_library(raw, code, kind, today)
            if from_lib is not None:
                return from_lib
        expiry = verification.expiry_date or code.expiry_date
        registered = verification.status is not ReagentCheckStatus.NOT_REGISTERED
        batch = ReagentBatch(
            kind=kind,
            batch_no=code.batch_no,
            expiry_date=expiry,
            registered=registered,
            labeled_sensitivity=verification.labeled_sensitivity,
        )
        # 备案清单说不合格就是不合格；说合格时再用领域规则按日期复核一遍，两者取更严的。
        status = verification.status
        if status is ReagentCheckStatus.VALID:
            status = batch.check(today)
        outcome = _STATUS_TO_OUTCOME[status]
        message = verification.message or _default_message(outcome, expiry)
        return ReagentScan(
            raw=raw,
            outcome=outcome,
            message=message,
            kind=kind,
            batch_no=code.batch_no,
            product_code=code.product_code,
            expiry_date=expiry,
            days_remaining=None if expiry is None else (expiry - today).days,
            labeled_sensitivity=verification.labeled_sensitivity,
            registered=registered,
        )

    def _verify_from_library(
        self, raw: str, code: ReagentCode, kind: ReagentKind, today: date
    ) -> ReagentScan | None:
        """从本地耗材库补充检索（仅在备案清单未收录或未配置时作为回退，仍严格校验效期）。"""
        entry = self._storage.consumables.find_by_kind_and_batch(kind, code.batch_no)
        if entry is None:
            return None
        expiry = entry.expiry_date or code.expiry_date
        sensitivity = entry.labeled_sensitivity
        batch = ReagentBatch(
            kind=kind,
            batch_no=code.batch_no,
            expiry_date=expiry,
            registered=True,
            labeled_sensitivity=sensitivity,
        )
        status = batch.check(today)
        outcome = _STATUS_TO_OUTCOME[status]
        return ReagentScan(
            raw=raw,
            outcome=outcome,
            message=_default_message(outcome, expiry),
            kind=kind,
            batch_no=code.batch_no,
            product_code=code.product_code or entry.product_code,
            expiry_date=expiry,
            days_remaining=None if expiry is None else (expiry - today).days,
            labeled_sensitivity=sensitivity,
            registered=True,
        )

    def evaluate_batches(self, batches: Iterable[ReagentBatch]) -> dict[ReagentKind, ReagentScan]:
        """按今天的日期复核已保存的试剂批次（启动前用），缺少的种类视为未配置（锁定）。

        只复核批次自带的备案标记和有效期，不再询问备案清单（保存的批次没有试剂码原文）。

        Args:
            batches: 试验保存的试剂批次。

        Returns:
            三种试剂各一个结果；同一种类有多个批次时，取第一个不合格的。
        """
        today = self.today()
        results: dict[ReagentKind, ReagentScan] = {}
        grouped: dict[ReagentKind, list[ReagentBatch]] = {kind: [] for kind in ReagentKind}
        for batch in batches:
            grouped[batch.kind].append(batch)
        for kind, items in grouped.items():
            if not items:
                results[kind] = ReagentScan(
                    raw="",
                    outcome=ScanOutcome.NOT_CONFIGURED,
                    message=f"没有录入{KIND_NAMES[kind]}",
                    kind=kind,
                )
                continue
            chosen = next(
                (b for b in items if b.check(today) is not ReagentCheckStatus.VALID), items[0]
            )
            outcome = _STATUS_TO_OUTCOME[chosen.check(today)]
            results[kind] = ReagentScan(
                raw="",
                outcome=outcome,
                message=_default_message(outcome, chosen.expiry_date),
                kind=kind,
                batch_no=chosen.batch_no,
                expiry_date=chosen.expiry_date,
                days_remaining=(
                    None if chosen.expiry_date is None else (chosen.expiry_date - today).days
                ),
                labeled_sensitivity=chosen.labeled_sensitivity,
                registered=chosen.registered,
            )
        return results

    def evaluate_all(self, codes: Mapping[ReagentKind, str]) -> dict[ReagentKind, ReagentScan]:
        """校验一个试验需要的三种试剂，缺少的种类视为未配置（锁定）。

        Args:
            codes: 种类到扫码原文。

        Returns:
            三种试剂各一个结果。
        """
        results: dict[ReagentKind, ReagentScan] = {}
        for kind in ReagentKind:
            raw = codes.get(kind, "")
            results[kind] = (
                self.evaluate(raw, kind)
                if raw.strip()
                else ReagentScan(
                    raw="",
                    outcome=ScanOutcome.NOT_CONFIGURED,
                    message=f"没有录入{KIND_NAMES[kind]}",
                    kind=kind,
                )
            )
        return results

    def evaluate_input(
        self, reagent_input: ReagentInput, expected_kind: ReagentKind
    ) -> ReagentScan:
        """将扫码或字段输入转换为同一试剂码结构后走统一备案校验。"""
        if reagent_input.mode not in {"scan", "manual"}:
            return ReagentScan(
                reagent_input.raw_code,
                ScanOutcome.UNREADABLE,
                "录入方式无效，请选择扫码或手动录入",
                expected_kind,
                input_mode="invalid",
            )
        if reagent_input.validation_error:
            raw_error = json.dumps(reagent_input.raw_fields, ensure_ascii=False, sort_keys=True)
            return ReagentScan(
                raw_error,
                ScanOutcome.UNREADABLE,
                reagent_input.validation_error,
                expected_kind,
                input_mode=reagent_input.mode,
            )
        if reagent_input.mode == "scan":
            result = self.evaluate(reagent_input.raw_code, expected_kind)
            return replace(result, input_mode="scan")
        raw_fields = reagent_input.raw_fields or {
            "product_code": reagent_input.product_code,
            "batch_no": reagent_input.batch_no,
            "expiry_date": reagent_input.expiry_date.isoformat()
            if reagent_input.expiry_date
            else "",
            "labeled_sensitivity": (
                ""
                if reagent_input.labeled_sensitivity is None
                else str(reagent_input.labeled_sensitivity)
            ),
        }
        raw = json.dumps(raw_fields, ensure_ascii=False, sort_keys=True)
        product, batch = reagent_input.product_code.strip(), reagent_input.batch_no.strip()
        if not product or not batch:
            missing = "、".join(
                name for name, value in (("产品编码", product), ("批号", batch)) if not value
            )
            return ReagentScan(
                raw,
                ScanOutcome.UNREADABLE,
                f"缺少必填字段：{missing}",
                expected_kind,
                input_mode="manual",
            )
        code = ReagentCode(
            raw=raw,
            product_code=product,
            batch_no=batch,
            kind=expected_kind,
            expiry_date=reagent_input.expiry_date,
        )
        result = self._verify(raw, code, expected_kind)
        if (
            expected_kind is ReagentKind.LAL_REAGENT
            and result.labeled_sensitivity is None
            and reagent_input.labeled_sensitivity is not None
        ):
            result = replace(result, labeled_sensitivity=reagent_input.labeled_sensitivity)
        return replace(result, input_mode="manual")

    # ------------------------------------------------------------------ 界面入口

    def scan(
        self,
        session: Session | None,
        raw: str,
        *,
        expected_kind: ReagentKind | None = None,
        experiment_id: str | None = None,
    ) -> ReagentScan:
        """向导里的扫码：校验、写校验记录和审计。过期、未备案等会锁定流程，同样留痕。

        Args:
            session: 调用者的会话，需要 ``reagent_manage`` 权限。
            raw: 扫码原文（扫码枪回车或手输）。
            expected_kind: 这张卡片期望的种类。
            experiment_id: 关联的试验，向导里试验尚未创建时为 None。

        Returns:
            校验结果。

        Raises:
            PermissionDeniedError: 没有权限。
            StorageBusyError: 数据库忙，什么都没有写入，可重试。
        """
        user = self._auth.authorize(session, Permission.REAGENT_MANAGE)
        scan = self.evaluate(raw, expected_kind)
        self._record(user, scan, experiment_id)
        return scan

    def check_input(
        self, session: Session | None, reagent_input: ReagentInput, *, expected_kind: ReagentKind
    ) -> ReagentScan:
        """记录一次扫码或手动字段校验，并审计完整原始输入与方式。"""
        user = self._auth.authorize(session, Permission.REAGENT_MANAGE)
        scan = self.evaluate_input(reagent_input, expected_kind)
        self._record(user, scan, None)
        return scan

    def lookup(self, session: Session | None, raw: str) -> ReagentScan:
        """试剂溯源页的查询：只校验，不写校验记录，所有角色可用。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            raw: 扫码原文。

        Returns:
            校验结果。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        return self.evaluate(raw)

    def record_checks(
        self, user: User, scans: Iterable[ReagentScan], experiment_id: str, uow: UnitOfWork
    ) -> None:
        """在调用方的事务里为试验记下用到的批次（创建试验时用）。

        Args:
            user: 操作者。
            scans: 校验结果，读不出码的跳过。
            experiment_id: 试验标识。
            uow: 调用方的工作单元。
        """
        for scan in scans:
            record = self._to_record(user, scan, experiment_id)
            if record is not None:
                uow.reagent_checks.add(record)

    def _record(self, user: User, scan: ReagentScan, experiment_id: str | None) -> None:
        record = self._to_record(user, scan, experiment_id)
        kind_name = KIND_NAMES.get(scan.kind, "试剂") if scan.kind is not None else "试剂"
        batch = scan.batch_no or "(未知)"
        suffix = "，流程锁定" if scan.locks else ""
        event = AuditEvent(
            occurred_at=self._clock(),
            actor=user.username,
            actor_role=user.role,
            action=AuditAction.REAGENT_CHECKED,
            detail=(
                f"{scan.input_mode}校验{kind_name}批号 {batch}：{scan.outcome.value}"
                f"（{scan.message}）；原始输入={scan.raw}{suffix}"
            ),
            experiment_id=experiment_id,
        )
        with self._storage.unit_of_work() as uow:
            if record is not None:
                uow.reagent_checks.add(record)
            uow.audit.append(event)

    def _to_record(
        self, user: User, scan: ReagentScan, experiment_id: str | None
    ) -> ReagentCheckRecord | None:
        if scan.kind is None or scan.batch_no is None:
            return None
        status = {
            ScanOutcome.VALID: ReagentCheckStatus.VALID,
            ScanOutcome.EXPIRED: ReagentCheckStatus.EXPIRED,
            ScanOutcome.NOT_REGISTERED: ReagentCheckStatus.NOT_REGISTERED,
            ScanOutcome.EXPIRY_UNKNOWN: ReagentCheckStatus.EXPIRY_UNKNOWN,
        }.get(scan.outcome)
        if status is None:
            return None  # 种类放错、清单不可用等没有校验结论，只写审计
        return ReagentCheckRecord(
            checked_at=self._clock(),
            actor=user.username,
            kind=scan.kind,
            batch_no=scan.batch_no,
            product_code=scan.product_code or "",
            status=status,
            registered=scan.registered,
            expiry_date=scan.expiry_date,
            labeled_sensitivity=scan.labeled_sensitivity,
            message=scan.message,
            raw_code=scan.raw,
            input_mode=scan.input_mode,
            experiment_id=experiment_id,
        )

    # ------------------------------------------------------------------ 查询

    def list_batches(self, session: Session | None, limit: int = 200) -> list[ReagentBatchEntry]:
        """已录入的试剂批次（同一批号取最近一次校验）。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            limit: 最多返回几个批次。

        Returns:
            批次列表，最近校验的在前。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        return self._storage.reagent_checks.list_batches(limit)

    # ------------------------------------------------------------------ 耗材库

    def list_consumables(
        self,
        session: Session | None,
        *,
        kind: ReagentKind | None = None,
        limit: int = 500,
    ) -> list[ConsumableRecord]:
        """列出耗材库中的所有耗材记录。"""
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        return self._storage.consumables.list_all(kind=kind, limit=limit)

    def quick_fill_consumables(
        self, session: Session | None, kind: ReagentKind
    ) -> list[ConsumableRecord]:
        """返回可用于新实验向导快捷填入的有效耗材列表（按最近更新倒序）。"""
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        today = self.today()
        records = self._storage.consumables.list_all(kind=kind)
        return [
            item
            for item in records
            if ReagentBatch(
                kind=item.kind,
                batch_no=item.batch_no,
                expiry_date=item.expiry_date,
                registered=True,
                labeled_sensitivity=item.labeled_sensitivity,
            ).check(today)
            is ReagentCheckStatus.VALID
        ]

    def get_consumable(self, session: Session | None, consumable_id: str) -> ConsumableRecord:
        """按标识读取单条耗材记录。"""
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        record = self._storage.consumables.get(consumable_id)
        if record is None:
            raise ServiceError("耗材记录不存在", ServiceErrorCode.CONSUMABLE_NOT_FOUND)
        return record

    def parse_scan_for_consumable(self, session: Session | None, raw: str) -> ReagentCode:
        """解析耗材扫码内容并返回结构化字段（仅解析，不入库）。"""
        self._auth.authorize(session, Permission.REAGENT_MANAGE)
        if self._parser is None:
            raise ServiceError("未配置试剂码解析器，无法扫码解析", ServiceErrorCode.INVALID_INPUT)
        try:
            return self._parser.parse(raw.strip())
        except ReagentCodeFormatError as exc:
            raise ServiceError(str(exc), ServiceErrorCode.INVALID_INPUT) from exc

    def create_consumable_from_scan(
        self,
        session: Session | None,
        raw: str,
        *,
        manufacturer: str = "",
        note: str = "",
    ) -> ConsumableRecord:
        """通过扫码直接录入一条耗材记录。"""
        code = self.parse_scan_for_consumable(session, raw)
        if code.kind is None:
            raise ServiceError("试剂码中缺少耗材种类", ServiceErrorCode.INVALID_INPUT)
        sensitivity: float | None = None
        expiry = code.expiry_date
        if self._registry is not None:
            try:
                ver = self._registry.verify(code, self.today())
                if ver.expiry_date is not None:
                    expiry = ver.expiry_date
                sensitivity = ver.labeled_sensitivity
            except ReagentRegistryUnavailableError:
                pass
        return self.create_consumable(
            session,
            kind=code.kind,
            product_code=code.product_code,
            batch_no=code.batch_no,
            expiry_date=expiry,
            labeled_sensitivity=sensitivity,
            raw_code=raw.strip(),
            manufacturer=manufacturer,
            note=note,
        )

    def create_consumable(
        self,
        session: Session | None,
        *,
        kind: ReagentKind,
        product_code: str,
        batch_no: str,
        expiry_date: date | None,
        labeled_sensitivity: float | None = None,
        raw_code: str = "",
        manufacturer: str = "",
        note: str = "",
    ) -> ConsumableRecord:
        """手动或扫码新建一条耗材库记录。"""
        user = self._auth.authorize(session, Permission.REAGENT_MANAGE)
        clean_product = product_code.strip()
        clean_batch = batch_no.strip()
        if not clean_product or not clean_batch:
            raise ServiceError("产品编码和批号不能为空", ServiceErrorCode.INVALID_INPUT)
        if labeled_sensitivity is not None and (
            not math.isfinite(labeled_sensitivity) or labeled_sensitivity <= 0
        ):
            raise ServiceError("标示灵敏度必须是大于 0 的有效数字", ServiceErrorCode.INVALID_INPUT)
        now = self._clock()
        record = ConsumableRecord(
            consumable_id=uuid.uuid4().hex,
            kind=kind,
            product_code=clean_product,
            batch_no=clean_batch,
            expiry_date=expiry_date,
            labeled_sensitivity=(labeled_sensitivity if kind is ReagentKind.LAL_REAGENT else None),
            raw_code=raw_code.strip(),
            manufacturer=manufacturer.strip(),
            note=note.strip(),
            created_by=user.username,
            created_at=now,
            updated_at=now,
        )
        try:
            with self._storage.unit_of_work() as uow:
                uow.consumables.save(record)
                uow.audit.append(
                    AuditEvent(
                        occurred_at=now,
                        actor=user.username,
                        actor_role=user.role,
                        action=AuditAction.CONSUMABLE_CHANGED,
                        detail=(
                            f"新增耗材 {KIND_NAMES[kind]} 批号 {clean_batch}"
                            f"（产品编码 {clean_product}）"
                        ),
                    )
                )
        except DuplicateError as exc:
            raise ServiceError(
                f"耗材库中已存在 {KIND_NAMES[kind]} 批号 {clean_batch}",
                ServiceErrorCode.CONSUMABLE_DUPLICATE,
            ) from exc
        return record

    def update_consumable(
        self,
        session: Session | None,
        consumable_id: str,
        *,
        kind: ReagentKind,
        product_code: str,
        batch_no: str,
        expiry_date: date | None,
        labeled_sensitivity: float | None = None,
        raw_code: str = "",
        manufacturer: str = "",
        note: str = "",
    ) -> ConsumableRecord:
        """编辑耗材库中的已有记录。"""
        user = self._auth.authorize(session, Permission.REAGENT_MANAGE)
        clean_product = product_code.strip()
        clean_batch = batch_no.strip()
        if not clean_product or not clean_batch:
            raise ServiceError("产品编码和批号不能为空", ServiceErrorCode.INVALID_INPUT)
        if labeled_sensitivity is not None and (
            not math.isfinite(labeled_sensitivity) or labeled_sensitivity <= 0
        ):
            raise ServiceError("标示灵敏度必须是大于 0 的有效数字", ServiceErrorCode.INVALID_INPUT)
        try:
            with self._storage.unit_of_work() as uow:
                existing = uow.consumables.get(consumable_id)
                if existing is None:
                    raise ServiceError("耗材记录不存在", ServiceErrorCode.CONSUMABLE_NOT_FOUND)
                now = self._clock()
                updated = replace(
                    existing,
                    kind=kind,
                    product_code=clean_product,
                    batch_no=clean_batch,
                    expiry_date=expiry_date,
                    labeled_sensitivity=(
                        labeled_sensitivity if kind is ReagentKind.LAL_REAGENT else None
                    ),
                    raw_code=raw_code.strip(),
                    manufacturer=manufacturer.strip(),
                    note=note.strip(),
                    updated_at=now,
                )
                uow.consumables.save(updated)
                uow.audit.append(
                    AuditEvent(
                        occurred_at=now,
                        actor=user.username,
                        actor_role=user.role,
                        action=AuditAction.CONSUMABLE_CHANGED,
                        detail=(
                            f"编辑耗材 {KIND_NAMES[kind]} 批号 {clean_batch}"
                            f"（产品编码 {clean_product}）"
                        ),
                    )
                )
        except DuplicateError as exc:
            raise ServiceError(
                f"耗材库中已存在 {KIND_NAMES[kind]} 批号 {clean_batch}",
                ServiceErrorCode.CONSUMABLE_DUPLICATE,
            ) from exc
        return updated

    def delete_consumable(self, session: Session | None, consumable_id: str) -> None:
        """从耗材库中删除一条记录。"""
        user = self._auth.authorize(session, Permission.REAGENT_MANAGE)
        with self._storage.unit_of_work() as uow:
            existing = uow.consumables.get(consumable_id)
            if existing is None:
                raise ServiceError("耗材记录不存在", ServiceErrorCode.CONSUMABLE_NOT_FOUND)
            if not uow.consumables.delete(consumable_id):
                raise ServiceError("耗材记录不存在", ServiceErrorCode.CONSUMABLE_NOT_FOUND)
            uow.audit.append(
                AuditEvent(
                    occurred_at=self._clock(),
                    actor=user.username,
                    actor_role=user.role,
                    action=AuditAction.CONSUMABLE_CHANGED,
                    detail=f"删除耗材 {KIND_NAMES[existing.kind]} 批号 {existing.batch_no}",
                )
            )

    def dismiss_attention(
        self, session: Session | None, kind: ReagentKind, batch_no: str, through_id: int
    ) -> bool:
        """关闭当前校验对应的提醒，批次和历史保持不变。"""
        user = self._auth.authorize(session, Permission.REAGENT_MANAGE)
        with self._storage.unit_of_work() as uow:
            removed = uow.reagent_checks.dismiss_attention(kind, batch_no, through_id)
            if removed:
                uow.audit.append(
                    AuditEvent(
                        occurred_at=self._clock(),
                        actor=user.username,
                        actor_role=user.role,
                        action=AuditAction.REAGENT_ATTENTION_DISMISSED,
                        detail=(
                            f"关闭{KIND_NAMES[kind]}批号 {batch_no}的处理提醒；"
                            "保留批次、校验和实验记录"
                        ),
                    )
                )
        return removed

    def attention_dismissed(
        self, session: Session | None, kind: ReagentKind, batch_no: str
    ) -> bool:
        """检查当前批次提醒是否已关闭。"""
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        return self._storage.reagent_checks.attention_dismissed(kind, batch_no)

    def dismissed_batch_keys(self, session: Session | None) -> set[tuple[ReagentKind, str]]:
        """批量返回当前最新校验提醒已关闭的 ``(kind, batch_no)`` 集合。"""
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        return self._storage.reagent_checks.dismissed_batch_keys()

    def recent_checks(self, session: Session | None, limit: int = 100) -> Page[ReagentCheckRecord]:
        """最近的校验记录。

        Args:
            session: 调用者的会话，需要 ``experiment_view`` 权限。
            limit: 最多返回几条。

        Returns:
            一页校验记录，最新在前。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.REAGENT_VIEW)
        return self._storage.reagent_checks.query(PageRequest(limit=limit))

    def days_remaining(self, expiry: date | None) -> int | None:
        """距有效期的天数。

        Args:
            expiry: 有效期。

        Returns:
            天数（有效期当天为 0，过期为负）；未知时为 None。
        """
        return None if expiry is None else (expiry - self.today()).days

    def sample_codes(self, kind: ReagentKind | None = None) -> list[tuple[str, str]]:
        """示例扫码内容（仅模拟配置提供），按种类过滤。

        Args:
            kind: 只要这个种类的示例，None 表示全部。

        Returns:
            ``(显示名称, 扫码原文)`` 列表；真实配置没有示例时为空。
        """
        provider = self._parser
        if not isinstance(provider, SampleCodeProvider) or self._parser is None:
            return []
        result: list[tuple[str, str]] = []
        for label, raw in provider.sample_codes().items():
            try:
                code = self._parser.parse(raw)
            except ReagentCodeFormatError:
                continue
            if kind is None or code.kind is kind:
                result.append((label, raw))
        return result

    def government_status(self) -> GovernmentStatus:
        """政府溯源平台的接入状态（接入预留，目前只报告是否启用）。

        Returns:
            接入状态。
        """
        if self._government is None:
            return GovernmentStatus(configured=False, enabled=False)
        try:
            enabled = self._government.is_enabled()
        except Exception:
            _log.exception("查询政府溯源平台状态失败")
            enabled = False
        return GovernmentStatus(configured=True, enabled=enabled)


def _default_message(outcome: ScanOutcome, expiry: date | None) -> str:
    """结论的默认说明（简体中文）。"""
    if outcome is ScanOutcome.VALID:
        return "已备案，在有效期内"
    if outcome is ScanOutcome.EXPIRED:
        return f"已于 {expiry.isoformat()} 过期" if expiry is not None else "已过期"
    if outcome is ScanOutcome.NOT_REGISTERED:
        return "未在备案清单中"
    if outcome is ScanOutcome.EXPIRY_UNKNOWN:
        return "有效期未知，无法确认在有效期内"
    return "无法确认试剂合格"
