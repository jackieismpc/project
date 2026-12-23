"""审计追踪服务：按时间段、操作者、关键字查询，分页；校验哈希链；查看审计本身写审计。"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from gelinspect.domain.entities import AuditEvent
from gelinspect.domain.enums import AuditAction, Role
from gelinspect.infrastructure.security.audit_keys import (
    AUDIT_KEY_FILE,
    AuditKeyRing,
    activate_audit_hmac,
    rebuild_audit_hmac,
)
from gelinspect.infrastructure.security.protectors import INSTALL_SECRET_FILE, FileKeyProtector
from gelinspect.interfaces.storage import AuditQuery, ChainFailure, PageRequest
from gelinspect.services.audit_service import AuditFilter, AuditService
from gelinspect.services.auth import InvalidCredentialsError, PermissionDeniedError
from gelinspect.services.errors import ServiceError, ServiceErrorCode

from .conftest import NOW, PASSWORDS, Stack


@pytest.fixture
def audit(stack: Stack) -> AuditService:
    return AuditService(stack.auth, stack.database, clock=lambda: NOW)


def seed(stack: Stack, count: int = 120) -> None:
    stack.database.audit.append_many(
        [
            AuditEvent(
                occurred_at=NOW - timedelta(hours=count - i),
                actor="alice" if i % 3 else "bob",
                actor_role=Role.USER,
                action=AuditAction.LOGIN if i % 2 else AuditAction.TEMPLATE_CHANGED,
                detail=f"第 {i} 条 批号 LAL-{i % 7}",
                experiment_id=f"E{i % 4}",
            )
            for i in range(count)
        ]
    )


def test_experimenter_cannot_view_audit(stack: Stack, audit: AuditService) -> None:
    session = stack.login("experimenter")
    for call in (
        lambda: audit.query(session, AuditFilter(), PageRequest()),
        lambda: audit.verify_chain(session),
        lambda: audit.actors(session),
    ):
        with pytest.raises(PermissionDeniedError):
            call()
    assert any("audit_view" in d for d in stack.audit(AuditAction.PERMISSION_DENIED))


@pytest.mark.parametrize("who", ["admin", "analyst"])
def test_admin_and_analyst_can_query(stack: Stack, audit: AuditService, who: str) -> None:
    seed(stack)
    page = audit.query(stack.login(who), AuditFilter(), PageRequest(limit=50))
    assert page.total >= 120 and len(page.items) == 50
    assert page.items[0].seq > page.items[1].seq  # 最新在前


def test_filters_by_actor_keyword_and_time_and_paginates(stack: Stack, audit: AuditService) -> None:
    seed(stack)
    session = stack.login("analyst")
    bob = audit.query(session, AuditFilter(actor="bob"), PageRequest(limit=1000))
    assert bob.total == 40 and {r.event.actor for r in bob.items} == {"bob"}
    by_word = audit.query(session, AuditFilter(keyword="lal-3"), PageRequest(limit=1000))
    assert by_word.total == len([i for i in range(120) if i % 7 == 3])  # 本次查看写在查询之后
    window = audit.query(
        session,
        AuditFilter(start=NOW - timedelta(hours=10), end=NOW - timedelta(hours=5)),
        PageRequest(limit=1000),
    )
    assert window.total == 5
    combined = audit.query(
        session, AuditFilter(actor="alice", keyword="批号 LAL-1"), PageRequest(limit=1000)
    )
    assert all(r.event.actor == "alice" and "LAL-1" in r.event.detail for r in combined.items)
    first = audit.query(session, AuditFilter(), PageRequest(offset=0, limit=50))
    # 第一页之后写了一条“查看审计追踪”：用第一页看到的最大序号固定范围，第二页不被它顶歪
    bound = AuditFilter(max_seq=first.items[0].seq)
    second = audit.query(session, bound, PageRequest(offset=50, limit=50))
    assert not {r.seq for r in first.items} & {r.seq for r in second.items}
    drifted = audit.query(session, AuditFilter(), PageRequest(offset=50, limit=50))
    assert {r.seq for r in first.items} & {r.seq for r in drifted.items}  # 不固定范围就会重复
    assert min(r.seq for r in first.items) > max(r.seq for r in second.items)


def test_latest_seq_fixes_the_range_of_a_query(stack: Stack, audit: AuditService) -> None:
    session = stack.login("analyst")
    assert audit.latest_seq(session) == stack.database.audit.latest_seq() >= 0
    seed(stack, 30)
    bound = audit.latest_seq(session)
    assert bound == stack.database.audit.query(AuditQuery(), PageRequest(limit=1)).items[0].seq
    before = audit.query(session, AuditFilter(max_seq=bound), PageRequest(limit=1000))
    seed(stack, 5)  # 之后写入的记录
    after = audit.query(session, AuditFilter(max_seq=bound), PageRequest(limit=1000))
    assert after.total == before.total and [r.seq for r in after.items] == [
        r.seq for r in before.items
    ]
    assert audit.latest_seq(session) > bound


def test_latest_seq_needs_the_audit_permission(stack: Stack, audit: AuditService) -> None:
    with pytest.raises(PermissionDeniedError):
        audit.latest_seq(stack.login("experimenter"))


def test_blank_conditions_are_ignored_and_bad_ranges_are_rejected(
    stack: Stack, audit: AuditService
) -> None:
    session = stack.login("admin")
    assert AuditFilter(actor="  ", keyword="").to_query() == AuditQuery()
    with pytest.raises(ServiceError) as caught:
        audit.query(session, AuditFilter(start=NOW, end=NOW - timedelta(days=1)), PageRequest())
    assert caught.value.code is ServiceErrorCode.AUDIT_QUERY_INVALID


def test_viewing_the_audit_is_itself_audited_once_per_query(
    stack: Stack, audit: AuditService
) -> None:
    seed(stack, 130)
    session = stack.login("analyst")
    audit.query(session, AuditFilter(keyword="LAL"), PageRequest(offset=0, limit=50))
    audit.query(session, AuditFilter(keyword="LAL"), PageRequest(offset=50, limit=50))  # 翻页
    audit.query(session, AuditFilter(keyword="LAL"), PageRequest(offset=100, limit=50))
    views = stack.audit(AuditAction.AUDIT_VIEWED)
    assert views == ["查看审计追踪：关键字=LAL"]
    audit.query(session, AuditFilter(), PageRequest(offset=0, limit=50))
    assert stack.audit(AuditAction.AUDIT_VIEWED)[-1] == "查看审计追踪：无条件"
    page = stack.database.audit.query(AuditQuery(action=AuditAction.AUDIT_VIEWED), PageRequest())
    assert {r.event.actor for r in page.items} == {"analyst"}


def test_actors_list_all_users_plus_the_system(stack: Stack, audit: AuditService) -> None:
    names = audit.actors(stack.login("admin"))
    assert {"admin", "experimenter", "analyst", "system"} <= set(names)


def test_verify_passes_on_an_intact_chain_reports_progress_and_audits(
    stack: Stack, audit: AuditService
) -> None:
    seed(stack, 50)
    seen: list[tuple[int, int]] = []
    result = audit.verify_chain(
        stack.login("admin"), lambda done, total: seen.append((done, total))
    )
    assert result.ok and result.first_bad_seq is None
    assert seen and seen[-1][0] <= seen[-1][1]
    assert all(total >= done for done, total in seen)
    assert stack.audit(AuditAction.AUDIT_VERIFIED)[-1].startswith("校验审计完整性：通过，共")
    # 校验之后追加的这条不影响下一次校验
    assert audit.verify_chain(stack.login("admin")).ok


def raw(stack: Stack, sql: str, *params: object) -> None:
    path = stack.database.engine.url.database
    assert path is not None
    with sqlite3.connect(path) as connection:
        connection.execute(sql, params)


def test_verify_detects_tampering_and_names_the_first_bad_record(
    stack: Stack, audit: AuditService
) -> None:
    seed(stack, 30)
    admin = stack.login("admin")
    seq = 12
    raw(stack, "UPDATE audit_events SET detail = '被篡改' WHERE seq = ?", seq)
    result = audit.verify_chain(admin)
    assert not result.ok and result.first_bad_seq == seq
    assert result.failure is ChainFailure.HASH_MISMATCH
    line = stack.audit(AuditAction.AUDIT_VERIFIED)[-1]
    assert f"第一处异常在序号 {seq}" in line and "未通过" in line


def test_verify_detects_a_deleted_record(stack: Stack, audit: AuditService) -> None:
    seed(stack, 30)
    raw(stack, "DELETE FROM audit_events WHERE seq = 9")
    result = audit.verify_chain(stack.login("analyst"))
    assert not result.ok and result.first_bad_seq == 9 and result.failure is ChainFailure.MISSING


def test_user_only_filters_out_system_and_background_events(
    stack: Stack, audit: AuditService
) -> None:
    stack.database.audit.append_many(
        [
            AuditEvent(
                occurred_at=NOW,
                actor="system",
                actor_role=None,
                action=AuditAction.INTEGRITY_CHECKED,
                detail="程序完整性校验通过",
            ),
            AuditEvent(
                occurred_at=NOW,
                actor="admin",
                actor_role=Role.ADMIN,
                action=AuditAction.ROW_ANALYZED,
                detail="第 1 排自动分析完成",
            ),
            AuditEvent(
                occurred_at=NOW,
                actor="admin",
                actor_role=Role.ADMIN,
                action=AuditAction.REAGENT_CHECKED,
                detail=(
                    "manual校验鲎试剂批号 321321：valid（已备案，在有效期内）；"
                    '原始输入={"batch_no": "321321", "expiry_date": ""}'
                ),
            ),
        ]
    )
    session = stack.login("admin")
    page = audit.query(session, AuditFilter(user_only=True), PageRequest(limit=100))
    assert all(r.event.actor != "system" for r in page.items)
    assert all(r.event.action is not AuditAction.ROW_ANALYZED for r in page.items)
    assert any(r.event.action is AuditAction.REAGENT_CHECKED for r in page.items)
    assert "system" not in audit.actors(session, include_system=False)
    assert audit.verify_chain(session).ok


def test_format_audit_detail_hides_raw_input_and_internal_fields() -> None:
    from gelinspect.services.audit_format import format_audit_detail

    reagent = AuditEvent(
        occurred_at=NOW,
        actor="admin",
        actor_role=Role.ADMIN,
        action=AuditAction.REAGENT_CHECKED,
        detail=(
            "manual校验鲎试剂批号 321321：valid（已备案，在有效期内）；"
            '原始输入={"batch_no": "321321", "expiry_date": ""}，流程锁定'
        ),
    )
    formatted = format_audit_detail(reagent)
    assert "原始输入" not in formatted and "batch_no" not in formatted
    assert formatted == "手动校验鲎试剂批号 321321：通过（已备案，在有效期内），流程锁定"

    exported = AuditEvent(
        occurred_at=NOW,
        actor="admin",
        actor_role=Role.ADMIN,
        action=AuditAction.REPORT_EXPORTED,
        detail="导出报告 a.pdf → b.pdf（SHA-256 deadbeef1234）",
    )
    assert format_audit_detail(exported) == "导出报告 a.pdf → b.pdf"

    transition = AuditEvent(
        occurred_at=NOW,
        actor="admin",
        actor_role=Role.ADMIN,
        action=AuditAction.EXPERIMENT_STATE_CHANGED,
        detail="draft → ready（试剂校验通过）",
    )
    assert format_audit_detail(transition) == "草稿 → 就绪（试剂校验通过）"


def test_verify_chain_still_returns_result_when_audit_append_fails(
    stack: Stack, audit: AuditService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect.interfaces.storage import StorageError

    seed(stack, 5)
    admin = stack.login("admin")
    raw(stack, "UPDATE audit_events SET detail = '篡改' WHERE seq = 2")

    def fail_append(_event: AuditEvent) -> object:
        raise StorageError("audit key unavailable")

    monkeypatch.setattr(stack.database.audit, "append", fail_append)
    result = audit.verify_chain(admin)
    assert not result.ok and result.first_bad_seq == 2
    assert result.failure is ChainFailure.HASH_MISMATCH


def _wired_audit(stack: Stack, tmp_path: Path, *, busy: list[bool] | None = None) -> AuditService:
    keys_dir = tmp_path / "keys"
    ring = AuditKeyRing(keys_dir / AUDIT_KEY_FILE, FileKeyProtector(keys_dir / INSTALL_SECRET_FILE))
    activate_audit_hmac(stack.database, ring, clock=lambda: NOW)
    flag = busy if busy is not None else [False]
    return AuditService(
        stack.auth,
        stack.database,
        clock=lambda: NOW,
        rebuilder=lambda *, actor, actor_role, reason, verification: rebuild_audit_hmac(
            stack.database,
            ring,
            actor=actor,
            actor_role=actor_role,
            reason=reason,
            verification=verification,
            clock=lambda: NOW,
        ),
        is_busy=lambda: flag[0],
    )


def test_rebuild_chain_validation_and_guards(stack: Stack, tmp_path: Path) -> None:
    seed(stack, 5)
    busy = [False]
    service = _wired_audit(stack, tmp_path, busy=busy)
    dev_pw = PASSWORDS["admin"]
    dev = stack.auth.login("developer", dev_pw)

    # 无权限用户拒绝（包括管理员和普通用户）
    for username in ("admin", "experimenter", "analyst"):
        with pytest.raises(PermissionDeniedError):
            service.rebuild_chain(
                stack.login(username), password=PASSWORDS[username], reason="修复"
            )
    assert any("audit_rebuild" in d for d in stack.audit(AuditAction.PERMISSION_DENIED))

    # 原因为空或超长拒绝
    for bad_reason in ("", "   ", "x" * 501):
        with pytest.raises(ServiceError) as exc:
            service.rebuild_chain(dev, password=dev_pw, reason=bad_reason)
        assert exc.value.code is ServiceErrorCode.AUDIT_REBUILD_REASON_REQUIRED

    # 试验运行中拒绝
    busy[0] = True
    with pytest.raises(ServiceError) as exc:
        service.rebuild_chain(dev, password=dev_pw, reason="试验中测试")
    assert exc.value.code is ServiceErrorCode.AUDIT_REBUILD_BUSY
    busy[0] = False

    # 未注入 rebuilder 时拒绝
    stub_service = AuditService(stack.auth, stack.database, clock=lambda: NOW)
    with pytest.raises(ServiceError) as exc:
        stub_service.rebuild_chain(dev, password=dev_pw, reason="无重建器")
    assert exc.value.code is ServiceErrorCode.AUDIT_REBUILD_UNAVAILABLE

    # 密码错误拒绝
    with pytest.raises(InvalidCredentialsError):
        service.rebuild_chain(dev, password="Wrong@Password", reason="测试")

    # 链健康时禁止重建
    with pytest.raises(ServiceError) as exc:
        service.rebuild_chain(dev, password=dev_pw, reason="健康链不允许重建")
    assert exc.value.code is ServiceErrorCode.AUDIT_REBUILD_NOT_NEEDED


def test_rebuild_chain_succeeds_and_is_visible_to_users(stack: Stack, tmp_path: Path) -> None:
    seed(stack, 10)
    service = _wired_audit(stack, tmp_path)
    dev_pw = PASSWORDS["admin"]
    dev = stack.auth.login("developer", dev_pw)
    assert service.latest_rebuild(dev) is None

    raw(stack, "UPDATE audit_events SET detail = '恶意篡改' WHERE seq = 3")
    rebuild_rec, after = service.rebuild_chain(
        dev, password=dev_pw, reason="发现第3条被篡改，经核查后重建"
    )
    assert after.ok
    assert after.rebuild_count == 1
    assert after.last_rebuild == rebuild_rec
    assert service.latest_rebuild(dev) == rebuild_rec
    assert rebuild_rec.previous_failure is ChainFailure.HASH_MISMATCH
    assert rebuild_rec.previous_first_bad_seq == 3

    # AUDIT_CHAIN_REBUILT 在面向用户的查询中可见
    user_page = service.query(dev, AuditFilter(user_only=True), PageRequest(limit=100))
    rebuilt_events = [
        r for r in user_page.items if r.event.action is AuditAction.AUDIT_CHAIN_REBUILT
    ]
    assert len(rebuilt_events) == 1
    assert "发现第3条被篡改，经核查后重建" in rebuilt_events[0].event.detail

    # 后续仍可正常写审计并通过校验
    assert service.verify_chain(dev).ok


def test_app_context_audit_rebuild_wiring(real_app: object) -> None:
    from gelinspect.app_context import AppContext

    assert isinstance(real_app, AppContext)
    dev_pw = PASSWORDS["admin"]
    dev = real_app.auth.login("developer", dev_pw)
    db_path = real_app.database.engine.url.database
    assert db_path is not None
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE audit_events SET detail = '装配篡改' WHERE seq = 1")

    rebuild_rec, after = real_app.audit.rebuild_chain(
        dev, password=dev_pw, reason="验证 AppContext 装配重建"
    )
    assert after.ok
    assert after.rebuild_count == 1
    assert real_app.audit.latest_rebuild(dev) == rebuild_rec
