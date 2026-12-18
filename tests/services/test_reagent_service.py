"""试剂扫码校验：过期、未备案、种类放错、读不出码、清单不可用都不放行，并写校验记录和审计。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from gelinspect.domain.enums import AuditAction, ReagentCheckStatus, ReagentKind, Role
from gelinspect.domain.permissions import PermissionGroup
from gelinspect.interfaces.storage import PageRequest
from gelinspect.interfaces.traceability import ReagentInput
from gelinspect.services.auth import PermissionDeniedError
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.reagent_service import ReagentService, ScanOutcome
from gelinspect.services.user_service import UserService
from simulation.reagents import SAMPLE_CODES, SimReagentRegistry, SimTraceabilityClient

from .conftest import NOW, Stack, build_stack


def test_valid_code_passes_and_is_recorded(stack: Stack) -> None:
    session = stack.login("experimenter")
    scan = stack.reagents.scan(
        session, SAMPLE_CODES["lal_valid"], expected_kind=ReagentKind.LAL_REAGENT
    )
    assert scan.valid and not scan.locks and scan.outcome is ScanOutcome.VALID
    assert scan.batch_no == "LAL2606A" and scan.kind is ReagentKind.LAL_REAGENT
    assert scan.expiry_date is not None and scan.expiry_date.isoformat() == "2027-06-30"
    assert scan.days_remaining == (scan.expiry_date - NOW.date()).days
    assert scan.labeled_sensitivity == 0.25 and scan.registered
    batch = scan.to_batch()
    assert batch is not None and batch.check(NOW.date()) is ReagentCheckStatus.VALID
    records = stack.database.reagent_checks.query(PageRequest()).items
    assert [(r.batch_no, r.status, r.actor) for r in records] == [
        ("LAL2606A", ReagentCheckStatus.VALID, "experimenter")
    ]
    assert any("LAL2606A" in d and "valid" in d for d in stack.audit(AuditAction.REAGENT_CHECKED))


def test_dismissing_old_reminder_does_not_hide_new_scan(stack: Stack) -> None:
    session = stack.login("experimenter")
    stack.reagents.scan(session, SAMPLE_CODES["lal_expired"])
    first = stack.reagents.list_batches(session)[0]
    stack.reagents.scan(session, SAMPLE_CODES["lal_expired"])
    assert stack.reagents.dismiss_attention(
        session, first.kind, first.batch_no, first.last_check_id
    )
    assert not stack.reagents.attention_dismissed(session, first.kind, first.batch_no)
    assert len(stack.reagents.recent_checks(session).items) == 2


def test_water_code_without_an_expiry_uses_the_registry_expiry(stack: Stack) -> None:
    """试剂码里没有有效期时，用备案清单确认的有效期；不会因此变成“有效期未知”。"""
    scan = stack.reagents.evaluate(SAMPLE_CODES["water_valid"], ReagentKind.WATER)
    assert scan.valid and scan.expiry_date is not None
    assert scan.expiry_date.isoformat() == "2028-07-31"


def test_manual_fields_use_registry_and_record_original_input_and_mode(stack: Stack) -> None:
    scan = stack.reagents.check_input(
        stack.login("experimenter"),
        ReagentInput(mode="manual", product_code="GL-LAL-0.25", batch_no="LAL2606A"),
        expected_kind=ReagentKind.LAL_REAGENT,
    )
    assert scan.valid and scan.expiry_date is not None
    assert scan.expiry_date.isoformat() == "2027-06-30"
    assert scan.labeled_sensitivity == 0.25  # 来自备案记录，不采信手输值
    record = stack.database.reagent_checks.query(PageRequest()).items[0]
    assert record.input_mode == "manual"
    assert '"batch_no": "LAL2606A"' in record.raw_code
    assert '"expiry_date": ""' in record.raw_code
    assert "manual" in stack.audit(AuditAction.REAGENT_CHECKED)[0]


def test_manual_fields_report_missing_inputs_and_keep_attempt_in_audit(stack: Stack) -> None:
    scan = stack.reagents.check_input(
        stack.login("experimenter"),
        ReagentInput(mode="manual", batch_no="LAL2606A"),
        expected_kind=ReagentKind.LAL_REAGENT,
    )
    assert scan.outcome is ScanOutcome.UNREADABLE
    assert scan.message == "缺少必填字段：产品编码"
    audit = stack.audit(AuditAction.REAGENT_CHECKED)[0]
    assert "product_code" in audit and "LAL2606A" in audit


def test_scanner_original_text_is_preserved_and_invalid_modes_are_rejected(stack: Stack) -> None:
    raw = f"  {SAMPLE_CODES['lal_valid']}  "
    scan = stack.reagents.check_input(
        stack.login("experimenter"),
        ReagentInput(mode="scan", raw_code=raw),
        expected_kind=ReagentKind.LAL_REAGENT,
    )
    assert scan.valid and scan.raw == raw
    record = stack.database.reagent_checks.query(PageRequest()).items[0]
    assert record.raw_code == raw and record.input_mode == "scan"
    invalid = stack.reagents.evaluate_input(
        ReagentInput(mode="other", raw_code=raw), ReagentKind.LAL_REAGENT
    )
    assert invalid.outcome is ScanOutcome.UNREADABLE
    assert "录入方式无效" in invalid.message


@pytest.mark.parametrize(
    ("code", "kind", "outcome"),
    [
        (SAMPLE_CODES["lal_expired"], ReagentKind.LAL_REAGENT, ScanOutcome.EXPIRED),
        (SAMPLE_CODES["lal_unregistered"], ReagentKind.LAL_REAGENT, ScanOutcome.NOT_REGISTERED),
    ],
)
def test_expired_and_unregistered_lock_the_flow_and_write_the_audit(
    stack: Stack, code: str, kind: ReagentKind, outcome: ScanOutcome
) -> None:
    scan = stack.reagents.scan(stack.login("experimenter"), code, expected_kind=kind)
    assert scan.outcome is outcome and scan.locks and not scan.valid
    assert any("流程锁定" in d for d in stack.audit(AuditAction.REAGENT_CHECKED))
    record = stack.database.reagent_checks.query(PageRequest()).items[0]
    assert record.status in (ReagentCheckStatus.EXPIRED, ReagentCheckStatus.NOT_REGISTERED)


def test_expiry_is_judged_on_the_check_date(tmp_path: Path) -> None:
    built = build_stack(tmp_path)
    try:
        code = SAMPLE_CODES["lal_valid"]  # 有效期 2027-06-30（含当天）
        last_day = ReagentService(
            built.auth, built.database, parser=built.reagents._parser,
            registry=SimReagentRegistry(), clock=lambda: NOW.replace(year=2027, month=6, day=30),
        )  # fmt: skip
        assert last_day.evaluate(code).valid
        next_day = ReagentService(
            built.auth, built.database, parser=built.reagents._parser,
            registry=SimReagentRegistry(),
            clock=lambda: NOW.replace(year=2027, month=6, day=30) + timedelta(days=1),
        )  # fmt: skip
        assert next_day.evaluate(code).outcome is ScanOutcome.EXPIRED
    finally:
        built.database.close()


def test_wrong_kind_and_unreadable_codes_are_rejected_without_locking(stack: Stack) -> None:
    session = stack.login("experimenter")
    wrong = stack.reagents.scan(
        session, SAMPLE_CODES["water_valid"], expected_kind=ReagentKind.LAL_REAGENT
    )
    assert wrong.outcome is ScanOutcome.KIND_MISMATCH and not wrong.valid and not wrong.locks
    unreadable = stack.reagents.scan(session, "not a reagent code", expected_kind=ReagentKind.WATER)
    assert unreadable.outcome is ScanOutcome.UNREADABLE and not unreadable.locks
    # 没有校验结论，所以不写校验记录；但两次扫码都留了审计
    assert stack.database.reagent_checks.query(PageRequest()).total == 0
    assert len(stack.audit(AuditAction.REAGENT_CHECKED)) == 2


def test_an_unavailable_registry_locks_instead_of_passing(tmp_path: Path) -> None:
    built = build_stack(tmp_path, registry=SimReagentRegistry(available=False))
    try:
        scan = built.reagents.scan(
            built.login("experimenter"),
            SAMPLE_CODES["lal_valid"],
            expected_kind=ReagentKind.LAL_REAGENT,
        )
        assert scan.outcome is ScanOutcome.REGISTRY_UNAVAILABLE and scan.locks
    finally:
        built.database.close()


def test_without_a_parser_or_registry_nothing_can_pass(stack: Stack) -> None:
    bare = ReagentService(stack.auth, stack.database, clock=lambda: NOW)
    assert not bare.configured
    scan = bare.evaluate(SAMPLE_CODES["lal_valid"], ReagentKind.LAL_REAGENT)
    assert scan.outcome is ScanOutcome.NOT_CONFIGURED and scan.locks
    assert bare.sample_codes() == []
    assert not bare.government_status().configured


def test_missing_kinds_are_locked_when_checking_a_whole_experiment(stack: Stack) -> None:
    scans = stack.reagents.evaluate_all({ReagentKind.LAL_REAGENT: SAMPLE_CODES["lal_valid"]})
    assert scans[ReagentKind.LAL_REAGENT].valid
    assert scans[ReagentKind.ENDOTOXIN].outcome is ScanOutcome.NOT_CONFIGURED
    assert scans[ReagentKind.WATER].locks


def test_stored_batches_are_rechecked_against_todays_date(stack: Stack) -> None:
    scan = stack.reagents.evaluate(SAMPLE_CODES["lal_valid"], ReagentKind.LAL_REAGENT)
    batch = scan.to_batch()
    assert batch is not None
    assert stack.reagents.evaluate_batches([batch])[ReagentKind.LAL_REAGENT].valid
    expired = type(batch)(
        kind=batch.kind, batch_no=batch.batch_no, expiry_date=NOW.date() - timedelta(days=1),
        registered=True,
    )  # fmt: skip
    assert stack.reagents.evaluate_batches([expired])[ReagentKind.LAL_REAGENT].outcome is (
        ScanOutcome.EXPIRED
    )
    unregistered = type(batch)(
        kind=batch.kind, batch_no=batch.batch_no, expiry_date=batch.expiry_date, registered=False
    )
    assert stack.reagents.evaluate_batches([unregistered])[ReagentKind.LAL_REAGENT].outcome is (
        ScanOutcome.NOT_REGISTERED
    )


def test_permissions(stack: Stack) -> None:
    code = SAMPLE_CODES["lal_valid"]
    from gelinspect.domain.enums import PermissionGroup
    from gelinspect.services.user_service import UserService

    admin = stack.login("admin")
    analyst = stack.database.users.get_by_username("analyst")
    assert analyst is not None
    UserService(stack.auth, stack.database).set_permission_groups(
        admin, analyst.user_id, frozenset({PermissionGroup.VIEW})
    )
    with pytest.raises(PermissionDeniedError):
        stack.reagents.scan(stack.login("analyst"), code)  # 录入和校验需要 reagent_manage
    # 查询、批次列表和校验记录所有角色都能看
    for role in ("analyst", "admin", "experimenter"):
        session = stack.login(role)
        assert stack.reagents.lookup(session, code).valid
        stack.reagents.list_batches(session)
        stack.reagents.recent_checks(session)
    with pytest.raises(PermissionDeniedError):
        stack.reagents.lookup(None, code)
    assert stack.database.reagent_checks.query(PageRequest()).total == 0  # 查询不写记录


def test_batch_list_and_check_log(stack: Stack) -> None:
    session = stack.login("experimenter")
    for key in ("lal_valid", "lal_expired", "endotoxin_valid", "lal_valid"):
        stack.reagents.scan(session, SAMPLE_CODES[key])
    batches = stack.reagents.list_batches(session)
    assert {(b.batch_no, b.check_count) for b in batches} == {
        ("LAL2606A", 2), ("LAL2501B", 1), ("CSE2605A", 1),
    }  # fmt: skip
    assert stack.reagents.recent_checks(session).total == 4
    assert stack.reagents.days_remaining(None) is None
    assert stack.reagents.days_remaining(NOW.date()) == 0


def test_sample_codes_and_government_placeholder(stack: Stack) -> None:
    lal = stack.reagents.sample_codes(ReagentKind.LAL_REAGENT)
    assert len(lal) == 3
    assert all(raw.split("|")[2] == "lal_reagent" for _label, raw in lal)
    assert len(stack.reagents.sample_codes()) == 5
    assert not stack.reagents.government_status().configured
    wired = ReagentService(
        stack.auth, stack.database, government=SimTraceabilityClient(), clock=lambda: NOW
    )
    status = wired.government_status()
    assert status.configured and not status.enabled


def test_consumables_library_crud_permissions_and_verification_fallback(stack: Stack) -> None:
    manager = stack.login("experimenter")
    admin = stack.login("admin")
    UserService(stack.auth, stack.database).create_user(
        admin,
        username="viewer_only",
        display_name="只读观察员",
        role=Role.USER,
        permission_groups=frozenset({PermissionGroup.VIEW}),
        password="Gel@1234",
    )
    viewer = stack.auth.login("viewer_only", "Gel@1234")

    # 扫码直接录入
    created = stack.reagents.create_consumable_from_scan(
        manager,
        "GL-LAL-0.5|LALNEW01|lal_reagent|20270831|0001",
        manufacturer="测试厂商",
        note="库内新增",
    )
    assert created.batch_no == "LALNEW01" and created.kind is ReagentKind.LAL_REAGENT
    assert created.manufacturer == "测试厂商"

    # 重复批号禁止创建
    with pytest.raises(ServiceError) as dup:
        stack.reagents.create_consumable(
            manager,
            kind=ReagentKind.LAL_REAGENT,
            product_code="GL-LAL-0.5",
            batch_no="LALNEW01",
            expiry_date=date(2027, 8, 31),
        )
    assert dup.value.code is ServiceErrorCode.CONSUMABLE_DUPLICATE

    # 编辑耗材（补充标示灵敏度）
    updated = stack.reagents.update_consumable(
        manager,
        created.consumable_id,
        kind=ReagentKind.LAL_REAGENT,
        product_code="GL-LAL-0.5",
        batch_no="LALNEW01",
        expiry_date=date(2027, 8, 31),
        labeled_sensitivity=0.5,
        raw_code=created.raw_code,
        manufacturer="测试厂商B",
        note="已更新",
    )
    assert updated.labeled_sensitivity == 0.5 and updated.manufacturer == "测试厂商B"

    # 只读用户可查看但不可增删改
    items = stack.reagents.list_consumables(viewer)
    assert len(items) == 1 and items[0].consumable_id == created.consumable_id
    assert stack.reagents.get_consumable(viewer, created.consumable_id).batch_no == "LALNEW01"
    with pytest.raises(PermissionDeniedError):
        stack.reagents.create_consumable(
            viewer,
            kind=ReagentKind.WATER,
            product_code="GL-BET-W",
            batch_no="WATNEW01",
            expiry_date=date(2028, 1, 1),
        )
    with pytest.raises(PermissionDeniedError):
        stack.reagents.delete_consumable(viewer, created.consumable_id)

    # 耗材库作为回退：未在外部备案清单但存在于耗材库且未过期时可以通过
    scan_ok = stack.reagents.scan(
        manager,
        "GL-LAL-0.5|LALNEW01|lal_reagent|20270831|0001",
        expected_kind=ReagentKind.LAL_REAGENT,
    )
    assert scan_ok.valid and scan_ok.labeled_sensitivity == 0.5

    # 已过期的耗材库记录绝不允许通过
    expired = stack.reagents.create_consumable(
        manager,
        kind=ReagentKind.WATER,
        product_code="GL-BET-W",
        batch_no="WATOLD01",
        expiry_date=date(2025, 1, 1),
        raw_code="GL-BET-W|WATOLD01|water|20250101|0001",
    )
    assert [
        c.batch_no for c in stack.reagents.quick_fill_consumables(viewer, ReagentKind.LAL_REAGENT)
    ] == ["LALNEW01"]
    assert stack.reagents.quick_fill_consumables(viewer, ReagentKind.WATER) == []
    scan_expired = stack.reagents.scan(manager, expired.raw_code, expected_kind=ReagentKind.WATER)
    assert not scan_expired.valid and scan_expired.outcome is ScanOutcome.EXPIRED

    # 手动输入未来效期也不能绕过耗材库已过期批次
    from gelinspect.interfaces.traceability import ReagentInput

    manual_bypass = stack.reagents.evaluate_input(
        ReagentInput(
            mode="manual",
            product_code="GL-BET-W",
            batch_no="WATOLD01",
            expiry_date=date(2099, 1, 1),
        ),
        ReagentKind.WATER,
    )
    assert not manual_bypass.valid and manual_bypass.outcome is ScanOutcome.EXPIRED

    # 非有限灵敏度（nan / inf）必须被拒绝
    for bad_val in (float("nan"), float("inf")):
        with pytest.raises(ServiceError) as bad_sens:
            stack.reagents.create_consumable(
                manager,
                kind=ReagentKind.LAL_REAGENT,
                product_code="GL-LAL-0.5",
                batch_no="LALNAN01",
                expiry_date=date(2027, 8, 31),
                labeled_sensitivity=bad_val,
            )
        assert bad_sens.value.code is ServiceErrorCode.INVALID_INPUT

    # 删除与审计追踪
    stack.reagents.delete_consumable(manager, expired.consumable_id)
    assert len(stack.reagents.list_consumables(viewer)) == 1
    assert len(stack.audit(AuditAction.CONSUMABLE_CHANGED)) >= 4


def test_update_and_delete_consumable_recheck_existence_inside_uow(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = stack.login("admin")
    created = stack.reagents.create_consumable(
        manager,
        kind=ReagentKind.WATER,
        product_code="GL-BET-W",
        batch_no="WATCONC01",
        expiry_date=date(2028, 1, 1),
    )
    before_audits = len(stack.audit(AuditAction.CONSUMABLE_CHANGED))
    real_uow = stack.database.unit_of_work
    deleted_in_race = False

    def racing_uow() -> object:
        nonlocal deleted_in_race
        if not deleted_in_race:
            deleted_in_race = True
            stack.database.consumables.delete(created.consumable_id)
        return real_uow()

    monkeypatch.setattr(stack.database, "unit_of_work", racing_uow)
    with pytest.raises(ServiceError) as upd_err:
        stack.reagents.update_consumable(
            manager,
            created.consumable_id,
            kind=ReagentKind.WATER,
            product_code="GL-BET-W",
            batch_no="WATCONC01",
            expiry_date=date(2028, 1, 1),
        )
    assert upd_err.value.code is ServiceErrorCode.CONSUMABLE_NOT_FOUND
    assert len(stack.audit(AuditAction.CONSUMABLE_CHANGED)) == before_audits

    with pytest.raises(ServiceError) as del_err:
        stack.reagents.delete_consumable(manager, created.consumable_id)
    assert del_err.value.code is ServiceErrorCode.CONSUMABLE_NOT_FOUND
    assert len(stack.audit(AuditAction.CONSUMABLE_CHANGED)) == before_audits
