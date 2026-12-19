"""审计追踪页的服务：按时间段、操作者、关键字查询，校验哈希链，校验失败后按权限重建。

权限：``audit_view``（管理员和分析员）用于查询与校验；``audit_rebuild`` 仅管理员和开发人员
具备，用于在链受损后填写原因并输入登录密码确认重建，服务层每次都重新校验。**查看审计本身也写审计**：

* 新开一次查询（第一页）在查询之后写一条 ``audit_viewed``，记下条件；同一次查询往后翻页不再重复写，
  否则每翻一页都会多出一条记录，把正在看的列表往后顶。导出另有 ``data_exported``。
* 校验完整性写一条 ``audit_verified``，记下结果和第一处异常的序号。这条事件在校验**之后**追加，
  所以不会影响本次校验的结果。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from gelinspect.domain.entities import AuditEvent
from gelinspect.domain.enums import AuditAction, Role
from gelinspect.domain.permissions import Permission
from gelinspect.interfaces.storage import (
    AuditChainRebuildRecord,
    AuditQuery,
    AuditRecord,
    AuditRepository,
    ChainVerification,
    Page,
    PageRequest,
    StorageError,
    UserRepository,
)
from gelinspect.services.auth import AuthService, Session
from gelinspect.services.errors import ServiceError, ServiceErrorCode

_log = logging.getLogger(__name__)

SYSTEM_ACTOR = "system"
"""系统自己写入的事件的操作者。"""


class AuditStorage(Protocol):
    """审计服务需要的存储。"""

    @property
    def audit(self) -> AuditRepository:
        """审计仓储。"""
        ...

    @property
    def users(self) -> UserRepository:
        """用户仓储（用来列出可选的操作者）。"""
        ...


class ChainRebuilder(Protocol):
    """受损审计链重建协议（由组装根注入具体实现，保持服务层与基础设施隔离）。"""

    def __call__(
        self,
        *,
        actor: str,
        actor_role: Role | None,
        reason: str,
        verification: ChainVerification,
    ) -> tuple[AuditRecord, AuditChainRebuildRecord]:
        """执行重建并返回新锚点事件与重建记录。"""
        ...


@dataclass(frozen=True, slots=True)
class AuditFilter:
    """审计查询条件，条件之间为“且”，为 None 或空的条件不生效。

    Attributes:
        start: 起始时间（含）。
        end: 结束时间（不含）。
        actor: 操作者登录名，精确匹配。
        keyword: 在操作记录和试验标识里不区分大小写地做子串匹配。
        max_seq: 序号上限（含）。翻页时用第一页看到的最大序号，让后面的页不受期间新写入的
            记录影响。
        user_only: 为 True 时只查询用户操作，隐藏系统账号与程序后台事件。
    """

    start: datetime | None = None
    end: datetime | None = None
    actor: str | None = None
    keyword: str | None = None
    max_seq: int | None = None
    user_only: bool = False

    def to_query(self) -> AuditQuery:
        """转成存储层的查询条件。

        Returns:
            查询条件；空白的操作者和关键字视为没有。

        Raises:
            ServiceError: 起始时间不早于结束时间。
        """
        if self.start is not None and self.end is not None and self.start >= self.end:
            raise ServiceError("起始时间必须早于结束时间", ServiceErrorCode.AUDIT_QUERY_INVALID)
        return AuditQuery(
            start=self.start,
            end=self.end,
            actor=(self.actor or "").strip() or None,
            keyword=(self.keyword or "").strip() or None,
            max_seq=self.max_seq,
            user_only=self.user_only,
        )

    def describe(self) -> str:
        """条件的简体中文说明，写入审计。

        Returns:
            例如“操作者=admin，关键字=登录”；没有条件时为“无条件”。
        """
        parts: list[str] = []
        if self.start is not None:
            parts.append(f"起={self.start.astimezone(UTC).strftime('%Y-%m-%d %H:%M')}Z")
        if self.end is not None:
            parts.append(f"止={self.end.astimezone(UTC).strftime('%Y-%m-%d %H:%M')}Z")
        actor = (self.actor or "").strip()
        keyword = (self.keyword or "").strip()
        if actor:
            parts.append(f"操作者={actor}")
        if keyword:
            parts.append(f"关键字={keyword}")
        return "，".join(parts) if parts else "无条件"


class AuditService:
    """审计追踪服务。线程安全：界面把查询和校验放在后台线程调用。"""

    def __init__(
        self,
        auth: AuthService,
        storage: AuditStorage,
        *,
        clock: Callable[[], datetime] | None = None,
        rebuilder: ChainRebuilder | None = None,
        is_busy: Callable[[], bool] | None = None,
    ) -> None:
        """创建服务。

        Args:
            auth: 认证服务，用来校验权限。
            storage: 存储。
            clock: 返回带时区当前时间的函数，测试注入。
            rebuilder: 重建受损审计链的执行器，未传入时拒绝重建。
            is_busy: 检查当前是否有试验在运行的可调用对象。
        """
        self._auth = auth
        self._storage = storage
        self._clock = clock or (lambda: datetime.now(UTC))
        self._rebuilder = rebuilder
        self._is_busy = is_busy

    def query(
        self, session: Session | None, audit_filter: AuditFilter, page: PageRequest
    ) -> Page[AuditRecord]:
        """分页查询审计记录，最新在前。新开一次查询（第一页）时写 ``audit_viewed``。

        Args:
            session: 调用者的会话，需要 ``audit_view`` 权限。
            audit_filter: 查询条件。
            page: 分页请求。

        Returns:
            一页记录和满足条件的总数。

        Raises:
            PermissionDeniedError: 没有权限。
            ServiceError: 条件不合法。
            StorageBusyError: 数据库忙。
        """
        user = self._auth.authorize(session, Permission.AUDIT_VIEW)
        query = audit_filter.to_query()
        result = self._storage.audit.query(query, page)
        if page.offset == 0:
            # 先查后记：这次查看不会出现在自己的结果里（否则按关键字查什么都至少有一条命中）。
            self._storage.audit.append(
                AuditEvent(
                    occurred_at=self._clock(),
                    actor=user.username,
                    actor_role=user.role,
                    action=AuditAction.AUDIT_VIEWED,
                    detail=f"查看审计追踪：{audit_filter.describe()}",
                )
            )
        return result

    def latest_seq(self, session: Session | None) -> int:
        """当前最大的审计序号，用来固定一次查询的范围。

        界面开始一次新查询时先取它，之后这次查询的每一页、总数和导出都带上它做
        ``AuditFilter.max_seq``：期间别人写入的审计（例如有人登录）不会让后面的页错位，
        点“查询”或“刷新”重新开始查询时才看到新记录。

        Args:
            session: 调用者的会话，需要 ``audit_view`` 权限。

        Returns:
            最大序号；一条记录也没有时为 0。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.AUDIT_VIEW)
        return self._storage.audit.latest_seq()

    def actors(self, session: Session | None, *, include_system: bool = True) -> list[str]:
        """可选的操作者：全部账号的登录名，可按需附加系统账号。

        Args:
            session: 调用者的会话，需要 ``audit_view`` 权限。
            include_system: 是否包含 ``system`` 系统账号。

        Returns:
            登录名列表。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.AUDIT_VIEW)
        names = [u.username for u in self._storage.users.list_all()]
        if include_system and SYSTEM_ACTOR not in names:
            return [*names, SYSTEM_ACTOR]
        return names

    def verify_chain(
        self,
        session: Session | None,
        progress: Callable[[int, int], None] | None = None,
    ) -> ChainVerification:
        """校验审计哈希链，并把结果写入审计。

        Args:
            session: 调用者的会话，需要 ``audit_view`` 权限。
            progress: 每校验完一批后调用，参数为（已校验到的序号，总条数），在本线程上执行。

        Returns:
            校验结果；不通过时 ``first_bad_seq`` 是第一处异常的序号。

        Raises:
            PermissionDeniedError: 没有权限。
            StorageBusyError: 数据库忙，校验结果没有写入审计。
        """
        user = self._auth.authorize(session, Permission.AUDIT_VIEW)
        audit = self._storage.audit
        total = audit.query(AuditQuery(), PageRequest(limit=1)).total

        def report(done: int) -> None:
            if progress is not None:
                progress(done, total)

        result = audit.verify_chain(report)
        if result.ok:
            detail = f"校验审计完整性：通过，共 {result.checked} 条"
        else:
            where = (
                "" if result.first_bad_seq is None else f"，第一处异常在序号 {result.first_bad_seq}"
            )
            kind = "" if result.failure is None else f"（{result.failure.value}）"
            detail = f"校验审计完整性：未通过{where}{kind}"
        try:
            audit.append(
                AuditEvent(
                    occurred_at=self._clock(),
                    actor=user.username,
                    actor_role=user.role,
                    action=AuditAction.AUDIT_VERIFIED,
                    detail=detail,
                )
            )
        except (StorageError, RuntimeError):
            _log.exception("写入审计校验结果失败：%s", detail)
        return result

    def latest_rebuild(self, session: Session | None) -> AuditChainRebuildRecord | None:
        """返回最近一次审计链重建记录，从未重建时为 None。

        Args:
            session: 调用者的会话，需要 ``audit_view`` 权限。

        Returns:
            最近一次重建记录或 None。

        Raises:
            PermissionDeniedError: 没有权限。
        """
        self._auth.authorize(session, Permission.AUDIT_VIEW)
        return self._storage.audit.latest_rebuild()

    def rebuild_chain(
        self,
        session: Session | None,
        *,
        password: str,
        reason: str,
    ) -> tuple[AuditChainRebuildRecord, ChainVerification]:
        """在审计哈希链受损后封存历史并从新锚点重建。

        Args:
            session: 调用者的会话，需要 ``audit_rebuild`` 权限。
            password: 当前操作者的登录密码，用于二次确认。
            reason: 重建原因（非空且不超过 500 字）。

        Returns:
            ``(本次重建记录, 重建后的链校验结果)``。

        Raises:
            PermissionDeniedError: 没有权限或会话无效。
            InvalidCredentialsError: 密码错误。
            ServiceError: 原因不合法、试验运行中、未配置重建器或当前链本身完好。
        """
        user = self._auth.authorize(session, Permission.AUDIT_REBUILD)
        assert session is not None
        cleaned_reason = reason.strip()
        if not cleaned_reason or len(cleaned_reason) > 500:
            raise ServiceError(
                "请填写重建原因（1 到 500 字）",
                ServiceErrorCode.AUDIT_REBUILD_REASON_REQUIRED,
            )
        if self._is_busy is not None and self._is_busy():
            raise ServiceError(
                "当前有试验正在运行，请等待试验结束后再重建审计链",
                ServiceErrorCode.AUDIT_REBUILD_BUSY,
            )
        if self._rebuilder is None:
            raise ServiceError(
                "当前环境未启用审计链重建功能",
                ServiceErrorCode.AUDIT_REBUILD_UNAVAILABLE,
            )
        self._auth.confirm_password(session, password, purpose="重建审计链")
        before = self._storage.audit.verify_chain()
        if before.ok:
            raise ServiceError(
                "当前审计链校验正常，不允许重建",
                ServiceErrorCode.AUDIT_REBUILD_NOT_NEEDED,
            )
        _record, rebuild_record = self._rebuilder(
            actor=user.username,
            actor_role=user.role,
            reason=cleaned_reason,
            verification=before,
        )
        after = self._storage.audit.verify_chain()
        return rebuild_record, after
