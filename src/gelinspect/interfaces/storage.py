"""存储接口：仓储 ``Protocol`` 与分页、查询、记录等数据契约。

服务层只依赖本模块，不导入 ``infrastructure.db`` 的具体类。仓储实现与权限无关：
是否有权限执行某个操作由服务层用 ``domain.permissions`` 检查。

审计仓储只提供追加和查询，**不提供更新和删除**。

单个仓储方法各自是一个事务。需要让多个写入一起生效时使用 :class:`UnitOfWork`：
试验状态、单管结果、媒体记录和审计事件在同一事务提交，要么都生效，要么都不生效。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Generic, Protocol, TypeVar

from gelinspect.domain.entities import AuditEvent, Experiment, TubeAssignment, TubeResult, User
from gelinspect.domain.enums import (
    AuditAction,
    ExperimentType,
    ReagentCheckStatus,
    ReagentKind,
    ReportScope,
    Role,
)
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.domain.templates import ExperimentTemplate

T = TypeVar("T")

MAX_PAGE_SIZE = 1000
"""单页最大条数。"""

GENESIS_HASH = "0" * 64
"""审计哈希链第一条记录的 ``prev_hash``。"""


class StorageError(Exception):
    """存储层异常基类。"""


class StorageBusyError(StorageError):
    """等待写锁超时，事务还没有开始。什么都没有写入，调用方可以原样重试。"""


class NotFoundError(StorageError):
    """要操作的记录不存在。"""


class DuplicateError(StorageError):
    """记录已存在，违反唯一性约束。"""


class DatabaseVersionError(StorageError):
    """数据库版本比当前程序更新，或迁移失败。"""


class StateConflictError(StorageError):
    """试验在库中的状态与调用方预期不符，说明有别的写入者改过它。"""


@dataclass(frozen=True, slots=True)
class PageRequest:
    """分页请求。

    Attributes:
        offset: 跳过的条数，不小于 0。
        limit: 本页最多条数，1 到 :data:`MAX_PAGE_SIZE`。
    """

    offset: int = 0
    limit: int = 50

    def __post_init__(self) -> None:
        """校验分页参数。

        Raises:
            ValueError: ``offset`` 为负或 ``limit`` 超出范围。
        """
        if self.offset < 0:
            raise ValueError(f"offset 不能为负：{self.offset}")
        if not 1 <= self.limit <= MAX_PAGE_SIZE:
            raise ValueError(f"limit 应在 1–{MAX_PAGE_SIZE} 内：{self.limit}")


@dataclass(frozen=True, slots=True)
class Page(Generic[T]):  # noqa: UP046
    """分页结果。

    Attributes:
        items: 本页记录。
        total: 满足条件的总条数。
        request: 产生本页的请求。
    """

    items: tuple[T, ...]
    total: int
    request: PageRequest


@dataclass(frozen=True, slots=True)
class UserCredentials:
    """登录校验所需的用户信息。

    Attributes:
        user: 用户。
        password_hash: argon2 密码哈希。
        must_change_password: 首次登录是否必须修改密码。
        password_changed_at: 最近一次修改密码的时间（UTC）；历史记录为空时回退至创建时间。
    """

    user: User
    password_hash: str
    must_change_password: bool
    password_changed_at: datetime | None = None
    failed_login_attempts: int = 0
    lockout_count: int = 0
    locked_until: datetime | None = None
    permanently_locked: bool = False
    sign_failed_attempts: int = 0
    sign_locked_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """已入库的审计记录。

    Attributes:
        seq: 序号，从 1 开始连续递增。
        event: 审计事件，时间统一为 UTC。
        prev_hash: 上一条记录的 ``hash``，第一条为 :data:`GENESIS_HASH`。
        hash: 本条记录的 SHA-256（十六进制）。
    """

    seq: int
    event: AuditEvent
    prev_hash: str
    hash: str


@dataclass(frozen=True, slots=True)
class AuditQuery:
    """审计查询条件，条件之间为“且”，为 None 的条件不生效。

    Attributes:
        start: 起始时间（含）。
        end: 结束时间（不含）。
        actor: 操作者用户名，精确匹配。
        keyword: 在操作记录和试验标识中做子串匹配，不区分大小写。
        action: 事件类型。
        experiment_id: 关联试验，精确匹配。
        max_seq: 序号上限（含）。翻页时用第一页看到的最大序号固定范围，翻页期间新写入的记录
            不会把后面的页往后顶，造成同一条记录出现两次。
        user_only: 为 True 时只返回用户操作记录，隐藏系统账号与程序后台事件。
    """

    start: datetime | None = None
    end: datetime | None = None
    actor: str | None = None
    keyword: str | None = None
    action: AuditAction | None = None
    experiment_id: str | None = None
    max_seq: int | None = None
    user_only: bool = False


class ChainFailure(StrEnum):
    """哈希链校验失败的原因。"""

    HASH_MISMATCH = "hash_mismatch"
    """记录内容与其 ``hash`` 不符，内容被改动。"""
    LINK_BROKEN = "link_broken"
    """``prev_hash`` 与上一条的 ``hash`` 不符。"""
    MISSING = "missing"
    """序号不连续或尾部缺失，有记录被删除。"""
    HEAD_MISMATCH = "head_mismatch"
    """链头记录与最后一条记录不符。"""
    SEGMENT_MISMATCH = "segment_mismatch"
    """数据库里的分段（从哪个序号起用 HMAC、用哪把密钥）与密钥文件的记录不符：
    链可能被降级回 SHA-256 后整条重算，或切换点被伪造。"""
    KEY_UNAVAILABLE = "key_unavailable"
    """这一段用 HMAC 计算，但它的密钥不可用（密钥文件丢失、换了电脑或系统用户），无法校验。"""


class ChainType(StrEnum):
    """审计链的类型。"""

    SHA256 = "sha256"
    """全部记录按 SHA-256 链接：能改库的人重算整条链就发现不了。"""
    HMAC_SHA256 = "hmac-sha256"
    """全部记录按 HMAC-SHA256 链接：没有密钥无法重算。"""
    MIXED = "sha256+hmac-sha256"
    """旧记录按 SHA-256，从切换事件起按 HMAC-SHA256（升级前已有记录的数据库）。"""


@dataclass(frozen=True, slots=True)
class AuditChainRebuildRecord:
    """审计哈希链重建锚点记录。

    Attributes:
        rebuild_id: 重建序号（自增主键）。
        rebuilt_at: 重建时间（UTC）。
        actor: 执行重建的用户名。
        actor_role: 执行重建的账号角色。
        reason: 重建原因说明。
        previous_failure: 重建前校验失败的原因。
        previous_first_bad_seq: 重建前第一处异常的序号。
        sealed_through_seq: 封存的历史最大序号。
        new_from_seq: 新链锚点的起始序号。
        new_key_id: 新锚点分段使用的 HMAC 密钥标识。
    """

    rebuild_id: int
    rebuilt_at: datetime
    actor: str
    actor_role: Role | None
    reason: str
    previous_failure: ChainFailure | None
    previous_first_bad_seq: int | None
    sealed_through_seq: int
    new_from_seq: int
    new_key_id: str


@dataclass(frozen=True, slots=True)
class ChainVerification:
    """哈希链校验结果。

    Attributes:
        ok: 当前生效纪元的链是否完好（重建前的历史记录仍封存保留在库中）。
        checked: 已校验的记录条数。
        first_bad_seq: 第一处异常的序号。记录被删除时是缺失的序号；
            链头缺失时为 None。
        failure: 异常原因，完好时为 None。
        message: 面向用户的说明。
        chain_type: 链的类型。
        hmac_from_seq: 从哪个序号起使用 HMAC-SHA256；纯 SHA-256 链为 None。
        active_from_seq: 当前生效链的起始序号（从未重建时为 1）。
        rebuild_count: 历史重建次数。
        last_rebuild: 最近一次重建记录，从未重建时为 None。
    """

    ok: bool
    checked: int
    first_bad_seq: int | None = None
    failure: ChainFailure | None = None
    message: str = ""
    chain_type: ChainType = ChainType.SHA256
    hmac_from_seq: int | None = None
    active_from_seq: int = 1
    rebuild_count: int = 0
    last_rebuild: AuditChainRebuildRecord | None = None


@dataclass(frozen=True, slots=True)
class ExperimentQuery:
    """历史试验查询条件，条件之间为“且”。

    Attributes:
        experiment_type: 试验类型。
        start: 创建时间起点（含）。
        end: 创建时间终点（不含）。
        batch_no: 批号，匹配试剂批号或样品批号，精确匹配。
        state: 试验状态。
        operator: 操作人用户名。
        max_created_at: 创建时间上限（含）。翻页时用这次查询开始时最新试验的创建时间，
            让期间新建的试验不把后面的页顶歪。
    """

    experiment_type: ExperimentType | None = None
    start: datetime | None = None
    end: datetime | None = None
    batch_no: str | None = None
    sample_batch: str | None = None
    lal_batch: str | None = None
    water_batch: str | None = None
    endotoxin_batch: str | None = None
    state: ExperimentState | None = None
    operator: str | None = None
    max_created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ExperimentSummary:
    """历史列表中的一行试验摘要。

    Attributes:
        experiment_id: 试验标识。
        experiment_type: 试验类型。
        template_id: 模板标识。
        instrument_no: 仪器编号。
        operator: 操作人用户名。
        created_at: 创建时间。
        state: 当前状态。
        tube_count: 试管数。
        signed_by: 签署人。
        signed_at: 签署时间。
        completed_at: 转为已完成的时间，还没完成时为 None。
    """

    experiment_id: str
    experiment_type: ExperimentType
    template_id: str
    instrument_no: str
    operator: str
    created_at: datetime
    state: ExperimentState
    tube_count: int
    signed_by: str | None = None
    signed_at: datetime | None = None
    completed_at: datetime | None = None
    sample_batches: tuple[str, ...] = ()
    reagent_batches: tuple[str, ...] = ()
    has_signed_report: bool = False


class MediaKind(StrEnum):
    """媒体文件种类。"""

    VIDEO = "video"
    """视频。"""
    IMAGE = "image"
    """图像。"""


@dataclass(frozen=True, slots=True)
class MediaFile:
    """视频或图像文件记录。数据库只存路径和哈希，不存文件内容。

    Attributes:
        file_id: 文件标识。
        experiment_id: 所属试验。
        kind: 种类。
        path: 文件路径。
        sha256: 文件内容的 SHA-256（64 位小写十六进制）。
        created_at: 记录时间。
        row_index: 排号 1–12，与排无关的文件为 None。
        size_bytes: 文件大小。
        captured_at: 原图的帧采集时间，其他文件为 None。软件重启后重试分析要用。
        flip_angle_deg: 原图所属那次翻转的实际角度，其他文件为 None。
    """

    file_id: str
    experiment_id: str
    kind: MediaKind
    path: str
    sha256: str
    created_at: datetime
    row_index: int | None = None
    size_bytes: int | None = None
    captured_at: datetime | None = None
    flip_angle_deg: float | None = None


@dataclass(frozen=True, slots=True)
class ReportRecord:
    """报告记录。

    Attributes:
        report_id: 报告标识。
        experiment_id: 所属试验。
        path: 报告文件路径（相对数据目录，或绝对路径）。
        sha256: 报告文件的 SHA-256。
        created_by: 生成者用户名。
        created_at: 生成时间。
        signed: 是否已签名。
        scope: 报告范围；新建报告均对应单个试验。
        language: 报告语言（``zh_CN`` 或 ``en``）。
        signed_by: 签署人用户名。
        signed_at: 签署时间。
        certificate_sha256: 签名证书的 SHA-256 指纹（DER）。
        content_sha256: 页脚显示的“内容摘要”：报告数据的 SHA-256，不是文件哈希。
    """

    report_id: str
    experiment_id: str | None
    path: str
    sha256: str
    created_by: str
    created_at: datetime
    signed: bool = False
    scope: ReportScope | str = ReportScope.EXPERIMENT
    language: str = "zh_CN"
    signed_by: str | None = None
    signed_at: datetime | None = None
    certificate_sha256: str | None = None
    content_sha256: str | None = None
    revision: int = 1
    supersedes_report_id: str | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    revocation_reason: str | None = None
    signer_signature_path: str | None = None
    signer_signature_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class TemperatureSample:
    """一次温度采样。

    Attributes:
        recorded_at: 采样时间。
        channel: 通道名，例如 ``incubator``。
        celsius: 摄氏度。
        experiment_id: 关联试验，可为空。
    """

    recorded_at: datetime
    channel: str
    celsius: float
    experiment_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeviceLogEntry:
    """一条设备日志。

    Attributes:
        recorded_at: 记录时间。
        level: 级别，例如 ``INFO``、``WARNING``、``ERROR``。
        source: 来源，例如设备或模块名。
        message: 日志内容。
        experiment_id: 关联试验，可为空。
    """

    recorded_at: datetime
    level: str
    source: str
    message: str
    experiment_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConsumableRecord:
    """耗材库中的一条耗材信息。

    Attributes:
        consumable_id: 耗材记录唯一标识。
        kind: 耗材种类（鲎试剂、内毒素、检查用水）。
        product_code: 产品编码。
        batch_no: 批号。
        expiry_date: 有效期。
        labeled_sensitivity: 标示灵敏度（仅鲎试剂）。
        raw_code: 扫码原文（扫码录入时保存，可用于快捷填入）。
        manufacturer: 生产厂家。
        note: 备注说明。
        created_by: 创建人用户名。
        created_at: 创建时间，带时区。
        updated_at: 最近更新时间，带时区。
    """

    consumable_id: str
    kind: ReagentKind
    product_code: str
    batch_no: str
    expiry_date: date | None
    labeled_sensitivity: float | None
    raw_code: str
    manufacturer: str
    note: str
    created_by: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ReagentCheckRecord:
    """一次试剂扫码校验的记录（试剂溯源页的“校验记录”）。

    Attributes:
        checked_at: 校验时间，带时区。
        actor: 操作者用户名。
        kind: 试剂种类。
        batch_no: 批号。
        product_code: 产品编码。
        status: 当时的校验结果。
        registered: 备案清单中是否有该批次。
        expiry_date: 有效期，未知时为 None。
        labeled_sensitivity: 标示灵敏度，仅鲎试剂有。
        message: 补充说明，例如过期日期。
        raw_code: 扫码得到的原文。
        experiment_id: 关联试验，向导里扫码时试验尚未创建，为 None。
        record_id: 记录序号，由存储层生成；新记录为 None。
    """

    checked_at: datetime
    actor: str
    kind: ReagentKind
    batch_no: str
    product_code: str
    status: ReagentCheckStatus
    registered: bool
    expiry_date: date | None = None
    labeled_sensitivity: float | None = None
    message: str = ""
    raw_code: str = ""
    input_mode: str = "scan"
    experiment_id: str | None = None
    record_id: int | None = None


@dataclass(frozen=True, slots=True)
class ReagentBatchEntry:
    """已录入的试剂批次：同一种类同一批号只出现一次，取最近一次校验。

    Attributes:
        kind: 试剂种类。
        batch_no: 批号。
        product_code: 产品编码。
        expiry_date: 有效期，未知时为 None。
        registered: 备案清单中是否有该批次。
        labeled_sensitivity: 标示灵敏度。
        last_checked_at: 最近一次校验时间。
        last_actor: 最近一次校验的操作者。
        check_count: 累计校验次数。
    """

    kind: ReagentKind
    batch_no: str
    product_code: str
    expiry_date: date | None
    registered: bool
    labeled_sensitivity: float | None
    last_checked_at: datetime
    last_actor: str
    check_count: int
    last_check_id: int = 0


class UserRepository(Protocol):
    """用户仓储。"""

    def add(self, user: User, *, password_hash: str, must_change_password: bool) -> None:
        """新增用户。

        Args:
            user: 用户。
            password_hash: argon2 密码哈希。
            must_change_password: 首次登录是否必须改密。

        Raises:
            DuplicateError: 用户标识或登录名已存在。
        """
        ...

    def delete(self, user_id: str) -> None:
        """删除用户账号。"""
        ...

    def update_signature(
        self,
        user_id: str,
        *,
        path: str | None,
        sha256: str | None,
        updated_at: datetime | None,
    ) -> None:
        """更新用户的电子签名图片路径与哈希。"""
        ...

    def get(self, user_id: str) -> User | None:
        """按标识查询用户。"""
        ...

    def get_by_username(self, username: str) -> User | None:
        """按登录名查询用户。"""
        ...

    def get_credentials(self, username: str) -> UserCredentials | None:
        """按登录名查询登录校验信息。"""
        ...

    def list_all(self) -> list[User]:
        """列出全部用户，按登录名排序。"""
        ...

    def update(self, user: User) -> None:
        """更新显示名称、角色和启用状态。

        Raises:
            NotFoundError: 用户不存在。
        """
        ...

    def set_password_hash(
        self,
        user_id: str,
        password_hash: str,
        *,
        must_change_password: bool,
        expected_version: int | None = None,
        changed_at: datetime | None = None,
        bump_version: bool = True,
    ) -> None:
        """更新密码哈希和改密标记。

        Raises:
            NotFoundError: 用户不存在。
        """
        ...

    def list_all_credentials(self) -> list[UserCredentials]:
        """一次查询返回全部用户及其登录校验信息，按登录名排序。"""
        ...

    def set_lockout_state(
        self,
        user_id: str,
        *,
        failed_login_attempts: int,
        lockout_count: int,
        locked_until: datetime | None,
        permanently_locked: bool,
    ) -> None:
        """持久化更新用户的登录失败计数与锁定状态。"""
        ...

    def set_sign_lockout_state(
        self,
        user_id: str,
        *,
        sign_failed_attempts: int,
        sign_locked_until: datetime | None,
    ) -> None:
        """持久化更新用户的签署密码失败计数与签署锁定状态。"""
        ...


class TemplateRepository(Protocol):
    """试验模板仓储。"""

    def save(self, template: ExperimentTemplate, *, builtin: bool = False) -> None:
        """新增或覆盖模板。

        Args:
            template: 模板。
            builtin: 是否内置模板。
        """
        ...

    def get(self, template_id: str) -> ExperimentTemplate | None:
        """按标识查询模板。"""
        ...

    def list_all(
        self,
        experiment_type: ExperimentType | None = None,
        *,
        include_hidden: bool = False,
        include_deleted: bool = False,
    ) -> list[ExperimentTemplate]:
        """列出模板，可按试验类型过滤，按标识排序。"""
        ...

    def list_all_with_flags(
        self,
        experiment_type: ExperimentType | None = None,
        *,
        include_hidden: bool = False,
        include_deleted: bool = False,
    ) -> list[tuple[ExperimentTemplate, bool, bool]]:
        """一次查询返回模板及其 ``(builtin, hidden)`` 标记，避免 N+1 查询。"""
        ...

    def set_visibility(
        self,
        template_id: str,
        *,
        hidden: bool | None = None,
        deleted: bool | None = None,
        deleted_at: datetime | None = None,
        deleted_by: str | None = None,
    ) -> None:
        """更新隐藏或软删除状态。"""
        ...

    def is_builtin(self, template_id: str) -> bool:
        """模板是否为内置模板，不存在时为 False。"""
        ...

    def is_hidden(self, template_id: str) -> bool:
        """模板当前已隐藏时返回 True。"""
        ...

    def is_deleted(self, template_id: str) -> bool:
        """自建模板已软删除时返回 True。"""
        ...


class ConsumableRepository(Protocol):
    """耗材库仓储。"""

    def list_all(self, kind: ReagentKind | None = None, limit: int = 500) -> list[ConsumableRecord]:
        """列出耗材库记录，按最近更新时间倒序。"""
        ...

    def get(self, consumable_id: str) -> ConsumableRecord | None:
        """按标识读取单条耗材，不存在时返回 None。"""
        ...

    def find_by_kind_and_batch(self, kind: ReagentKind, batch_no: str) -> ConsumableRecord | None:
        """按种类和批号精确查找耗材，不存在时返回 None。"""
        ...

    def save(self, record: ConsumableRecord) -> None:
        """新增或更新一条耗材记录。

        Raises:
            DuplicateError: 同一种类和批号已存在。
            StorageBusyError: 等写锁超时，什么都没有写入。
        """
        ...

    def delete(self, consumable_id: str) -> bool:
        """删除一条耗材记录，存在并删除返回 True。"""
        ...


class ReagentCheckRepository(Protocol):
    """试剂校验记录仓储。只追加。"""

    def add(self, record: ReagentCheckRecord) -> None:
        """追加一条校验记录。

        Raises:
            StorageBusyError: 等写锁超时，什么都没有写入。
        """
        ...

    def list_batches(self, limit: int = 200) -> list[ReagentBatchEntry]:
        """列出已录入的批次，按最近校验时间倒序。"""
        ...

    def dismiss_attention(self, kind: ReagentKind, batch_no: str, through_id: int) -> bool:
        """关闭当前校验对应的提醒，不改变批次或历史。"""
        ...

    def attention_dismissed(self, kind: ReagentKind, batch_no: str) -> bool:
        """当前最新校验对应的提醒是否已关闭。"""
        ...

    def dismissed_batch_keys(self) -> set[tuple[ReagentKind, str]]:
        """批量返回当前最新校验提醒已关闭的 ``(kind, batch_no)`` 集合。"""
        ...

    def query(self, page: PageRequest) -> Page[ReagentCheckRecord]:
        """分页查询校验记录，最新在前。"""
        ...


class ExperimentRepository(Protocol):
    """试验仓储。"""

    def save(self, experiment: Experiment) -> None:
        """新增或整体覆盖试验（含管位安排、试剂批次和单管结果）。"""
        ...

    def create(self, experiment: Experiment) -> None:
        """仅新增试验（含管位安排、试剂批次和单管结果）；标识已存在时抛出 DuplicateError。"""
        ...

    def save_results(self, experiment_id: str, results: Sequence[TubeResult]) -> None:
        """新增或覆盖若干单管结果，供试验引擎按排写入。

        Raises:
            NotFoundError: 试验不存在。
        """
        ...

    def update_assignments(self, experiment_id: str, assignments: Sequence[TubeAssignment]) -> None:
        """更新试验中指定管位的样品/稀释倍数/外加内毒素等数据。

        Raises:
            NotFoundError: 试验或管位不存在。
        """
        ...

    def record_completion(
        self,
        experiment_id: str,
        *,
        completed_at: datetime,
    ) -> None:
        """写入完成时间，与“已完成”状态在同一事务调用。

        Raises:
            NotFoundError: 试验不存在。
        """
        ...

    def update_state(
        self,
        experiment_id: str,
        state: ExperimentState,
        *,
        expected: ExperimentState | None = None,
    ) -> None:
        """只更新试验状态，不触碰子记录。

        Args:
            experiment_id: 试验标识。
            state: 新状态。
            expected: 预期的当前状态，不为 None 时做比较后更新。

        Raises:
            NotFoundError: 试验不存在。
            StateConflictError: 当前状态与 ``expected`` 不符。
        """
        ...

    def record_signature(self, experiment_id: str, *, signed_by: str, signed_at: datetime) -> None:
        """写入签署人和签署时间，与“已签署”状态在同一事务调用。

        Raises:
            NotFoundError: 试验不存在。
        """
        ...

    def clear_signature(self, experiment_id: str) -> None:
        """清空试验的当前签署人和签署时间（取消签署时使用）。"""
        ...

    def update_limits(
        self, experiment_id: str, *, mvd: float | None, endotoxin_limit: float | None
    ) -> None:
        """只更新 MVD 和内毒素限值，不触碰其他内容；是否允许由服务层判断。

        Raises:
            NotFoundError: 试验不存在。
        """
        ...

    def latest_analyzer_versions(self) -> tuple[str, str] | None:
        """最近一个有算法结果的试验所用的模型版本和配置版本，没有时为 None。"""
        ...

    def get(self, experiment_id: str) -> Experiment | None:
        """按标识加载完整试验。"""
        ...

    def query(self, query: ExperimentQuery, page: PageRequest) -> Page[ExperimentSummary]:
        """分页查询历史试验，按创建时间倒序。"""
        ...

    def latest_created_at(self) -> datetime | None:
        """最新试验的创建时间，没有试验时为 None，用来固定一次历史查询的范围。"""
        ...

    def distinct_batch_options(
        self,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """轻量返回历史记录筛选用的去重批号集合 ``(样品, 鲎试剂, 缓冲液/水, 内毒素)``。"""
        ...

    def report_list_batches(
        self, experiment_ids: Sequence[str]
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, dict[ReagentKind, str]]]:
        """批量查询指定试验的样品批号与试剂批号（按种类），避免 N+1。"""
        ...

    def tube_result_counts(
        self, experiment_ids: Sequence[str]
    ) -> dict[str, tuple[int, int, int, int]]:
        """批量统计指定试验的 ``(阳性数, 阴性数, 待复核数, 总结果数)``，避免 N+1。"""
        ...


class AuditRepository(Protocol):
    """审计仓储。只追加，不提供更新和删除。"""

    def append(self, event: AuditEvent) -> AuditRecord:
        """追加一条事件并生成哈希链。"""
        ...

    def append_many(self, events: Sequence[AuditEvent]) -> int:
        """在同一事务中按顺序追加多条事件，返回条数。"""
        ...

    def get(self, seq: int) -> AuditRecord | None:
        """按序号查询一条记录。"""
        ...

    def latest_seq(self) -> int:
        """当前已提交的最大序号，一条记录也没有时为 0。

        界面开始一次新查询时记下它，之后这次查询的翻页、总数和导出都用它做
        ``AuditQuery.max_seq``，期间新写入的记录不会让后面的页错位。
        """
        ...

    def query(self, query: AuditQuery, page: PageRequest) -> Page[AuditRecord]:
        """分页查询，按序号倒序（最新在前）。"""
        ...

    def verify_chain(self, progress: Callable[[int], None] | None = None) -> ChainVerification:
        """校验整条哈希链，定位第一条被篡改或删除的记录。

        Args:
            progress: 每校验完一批记录后调用，参数是已校验到的序号，在调用本方法的线程上执行。
        """
        ...

    def list_rebuilds(self) -> list[AuditChainRebuildRecord]:
        """按重建序号升序返回全部审计链重建记录。"""
        ...

    def latest_rebuild(self) -> AuditChainRebuildRecord | None:
        """返回最近一次审计链重建记录，从未重建时为 None。"""
        ...


class MediaRepository(Protocol):
    """视频与图像文件记录仓储。"""

    def add(self, media: MediaFile) -> None:
        """新增记录。

        Raises:
            DuplicateError: 文件标识已存在。
            NotFoundError: 试验不存在。
        """
        ...

    def get(self, file_id: str) -> MediaFile | None:
        """按标识查询。"""
        ...

    def purge_state(self, file_id: str) -> str | None:
        """返回保留策略清理状态。"""
        ...

    def purge_record_matches(self, media: MediaFile) -> bool:
        """核对清理意图是否与媒体登记一致。"""
        ...

    def set_purge_state(self, media: MediaFile, state: str, at: datetime) -> None:
        """记录清理意图或结果。"""
        ...

    def clear_purge_state(self, file_id: str, *, only_state: str | None = None) -> None:
        """清除保留策略清理状态（可选仅当状态匹配时清除）。"""
        ...

    def list_for_experiment(
        self,
        experiment_id: str,
        *,
        kind: MediaKind | None = None,
        row_index: int | None = None,
    ) -> list[MediaFile]:
        """列出试验的文件，按排号和记录时间排序。"""
        ...


class ReportRepository(Protocol):
    """报告记录仓储。"""

    def add(self, report: ReportRecord) -> None:
        """新增记录。

        Raises:
            DuplicateError: 报告标识已存在。
            NotFoundError: 试验不存在。
        """
        ...

    def get(self, report_id: str) -> ReportRecord | None:
        """按标识查询。"""
        ...

    def list_for_experiment(self, experiment_id: str) -> list[ReportRecord]:
        """列出试验的报告，按生成时间排序。"""
        ...

    def latest_signed_for_experiments(
        self, experiment_ids: Sequence[str]
    ) -> dict[str, ReportRecord]:
        """批量查询指定试验最新一份未撤销的已签署报告，避免 N+1。"""
        ...

    def list_recent(
        self,
        *,
        scope: ReportScope | None = None,
        signed_only: bool = False,
        limit: int = 200,
    ) -> list[ReportRecord]:
        """最近生成的报告，新的在前。"""
        ...

    def revoke_for_experiment(
        self,
        experiment_id: str,
        *,
        revoked_by: str,
        revoked_at: datetime,
        reason: str,
    ) -> list[ReportRecord]:
        """将试验当前有效已签署报告标记为已取消签署，保留原记录与文件。"""
        ...


class TelemetryRepository(Protocol):
    """温度日志与设备日志仓储。"""

    def add_temperatures(self, samples: Sequence[TemperatureSample]) -> int:
        """批量写入温度采样，返回条数。"""
        ...

    def query_temperatures(
        self,
        *,
        experiment_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        page: PageRequest,
        descending: bool = False,
    ) -> Page[TemperatureSample]:
        """分页查询温度采样，默认按时间正序；``descending=True`` 时按时间倒序。"""
        ...

    def temperature_range(self, experiment_id: str) -> tuple[float, float] | None:
        """试验期间记录到的最低和最高温度（℃），没有记录时为 None。"""
        ...

    def add_device_logs(self, entries: Sequence[DeviceLogEntry]) -> int:
        """批量写入设备日志，返回条数。"""
        ...

    def query_device_logs(
        self,
        *,
        experiment_id: str | None = None,
        level: str | None = None,
        keyword: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        page: PageRequest,
    ) -> Page[DeviceLogEntry]:
        """分页查询设备日志，按时间倒序。"""
        ...


class UnitOfWork(Protocol):
    """一个事务内的仓储集合。通过它写入的内容一起提交或一起回滚。

    从进入事务起就持有数据库写锁，所以应尽快结束，不要在其中调用设备、算法或等待。
    只能在事务内使用；事务内抛出的异常必须传出 ``with`` 块，吞掉后事务不会提交。
    """

    @property
    def experiments(self) -> ExperimentRepository:
        """本事务的试验仓储。"""
        ...

    @property
    def audit(self) -> AuditRepository:
        """本事务的审计仓储。"""
        ...

    @property
    def media(self) -> MediaRepository:
        """本事务的媒体文件记录仓储。"""
        ...

    @property
    def telemetry(self) -> TelemetryRepository:
        """本事务的温度与设备日志仓储。"""
        ...

    @property
    def templates(self) -> TemplateRepository:
        """本事务的模板仓储。"""
        ...

    @property
    def reagent_checks(self) -> ReagentCheckRepository:
        """本事务的试剂校验记录仓储。"""
        ...

    @property
    def consumables(self) -> ConsumableRepository:
        """本事务的耗材库仓储。"""
        ...

    @property
    def reports(self) -> ReportRepository:
        """本事务的报告记录仓储。"""
        ...

    @property
    def users(self) -> UserRepository:
        """本事务的用户仓储。用户的改动和它的审计事件要在同一事务里提交。"""
        ...


class TransactionalStorage(Protocol):
    """试验引擎需要的存储：读试验，加上开启工作单元。"""

    @property
    def experiments(self) -> ExperimentRepository:
        """试验仓储，每个方法各自是一个事务。"""
        ...

    @property
    def media(self) -> MediaRepository:
        """媒体文件记录仓储。软件重启后重试分析要读。"""
        ...

    def unit_of_work(self) -> AbstractContextManager[UnitOfWork]:
        """开启工作单元：正常退出 ``with`` 块时提交，异常时回滚。

        Returns:
            进入后得到 :class:`UnitOfWork` 的上下文管理器。

        Raises:
            StorageBusyError: 等待写锁超时，什么都没有写入，可以重试。
            StorageError: 提交失败。
        """
        ...


__all__ = [
    "GENESIS_HASH",
    "MAX_PAGE_SIZE",
    "AuditChainRebuildRecord",
    "AuditQuery",
    "AuditRecord",
    "AuditRepository",
    "ChainFailure",
    "ChainType",
    "ChainVerification",
    "ConsumableRecord",
    "ConsumableRepository",
    "DatabaseVersionError",
    "DeviceLogEntry",
    "DuplicateError",
    "ExperimentQuery",
    "ExperimentRepository",
    "ExperimentSummary",
    "MediaFile",
    "MediaKind",
    "MediaRepository",
    "NotFoundError",
    "Page",
    "PageRequest",
    "ReagentBatchEntry",
    "ReagentCheckRecord",
    "ReagentCheckRepository",
    "ReportRecord",
    "ReportRepository",
    "StateConflictError",
    "StorageBusyError",
    "StorageError",
    "TelemetryRepository",
    "TemperatureSample",
    "TemplateRepository",
    "TransactionalStorage",
    "UnitOfWork",
    "UserCredentials",
    "UserRepository",
]
