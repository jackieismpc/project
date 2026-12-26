"""审计追踪展示格式化测试：验证各类原始记录转为面向用户的友好中文，且不修改入库原文。"""

from __future__ import annotations

from datetime import UTC, datetime

from gelinspect.domain.entities import AuditEvent
from gelinspect.domain.enums import AuditAction, Role
from gelinspect.interfaces.storage import ChainFailure
from gelinspect.services.audit_format import format_audit_detail

NOW = datetime(2026, 12, 19, 1, 19, 53, 409006, tzinfo=UTC)


def _event(action: AuditAction, detail: str) -> AuditEvent:
    return AuditEvent(
        occurred_at=NOW,
        actor="admin",
        actor_role=Role.ADMIN,
        action=action,
        detail=detail,
    )


def _local_hhmm(iso_str: str) -> str:
    return datetime.fromisoformat(iso_str).astimezone().strftime("%Y-%m-%d %H:%M")


def test_experiment_queried_formats_filters_timestamps_and_hides_pagination() -> None:
    iso = "2026-12-19T01:19:53.409006+00:00"
    raw = f"结果=成功，筛选={{'max_created_at': '{iso}'}}，偏移=0，页大小=50，返回=3"
    formatted = format_audit_detail(_event(AuditAction.EXPERIMENT_QUERIED, raw))
    expected_time = _local_hhmm(iso)
    assert formatted == f"查询实验记录：成功，返回 3 条（截止时间：{expected_time}）"
    assert "偏移" not in formatted
    assert "页大小" not in formatted
    assert "+00:00" not in formatted
    assert "max_created_at" not in formatted


def test_experiment_queried_empty_filters_and_all_filter_keys() -> None:
    empty_raw = "结果=成功，筛选={}，偏移=0，页大小=50，返回=0"
    assert (
        format_audit_detail(_event(AuditAction.EXPERIMENT_QUERIED, empty_raw))
        == "查询实验记录：成功，返回 0 条（无筛选条件）"
    )

    iso_start = "2026-12-18T00:00:00+00:00"
    iso_end = "2026-12-19T00:00:00+00:00"
    full_raw = (
        "结果=成功，筛选={"
        "'experiment_type': 'sensitivity_confirmation', "
        "'state': 'completed', "
        "'operator': 'alice', "
        "'batch_no': 'B001', "
        "'sample_batch': 'S001', "
        "'lal_batch': 'L001', "
        "'water_batch': 'W001', "
        "'endotoxin_batch': 'E001', "
        f"'start': '{iso_start}', "
        f"'end': '{iso_end}'"
        "}，偏移=20，页大小=20，返回=5"
    )
    formatted = format_audit_detail(_event(AuditAction.EXPERIMENT_QUERIED, full_raw))
    assert "试验类型：灵敏度复核" in formatted
    assert "状态：已完成" in formatted
    assert "操作人：alice" in formatted
    assert "批号：B001" in formatted
    assert "样品批号：S001" in formatted
    assert "鲎试剂批号：L001" in formatted
    assert "检查用水批号：W001" in formatted
    assert "内毒素批号：E001" in formatted
    assert f"开始时间：{_local_hhmm(iso_start)}" in formatted
    assert f"结束时间：{_local_hhmm(iso_end)}" in formatted
    for technical in (
        "experiment_type",
        "sensitivity_confirmation",
        "sample_batch",
        "lal_batch",
        "water_batch",
        "endotoxin_batch",
        "偏移",
        "页大小",
    ):
        assert technical not in formatted


def test_experiment_queried_denied_and_failed_variants() -> None:
    denied = format_audit_detail(
        _event(
            AuditAction.EXPERIMENT_QUERIED,
            "结果=拒绝，筛选={'batch_no': 'LOT-2'}，偏移=0，页大小=50，原因=denied",
        )
    )
    assert denied == "查询实验记录：拒绝，原因：当前角色无此权限（批号：LOT-2）"

    failed = format_audit_detail(
        _event(
            AuditAction.EXPERIMENT_QUERIED,
            "结果=失败，筛选={}，偏移=0，页大小=50，原因=StorageBusyError",
        )
    )
    assert failed == "查询实验记录：失败，原因：数据库正忙（无筛选条件）"


def test_audit_verified_translates_all_chain_failure_codes() -> None:
    expected = {
        ChainFailure.HASH_MISMATCH.value: "哈希不匹配",
        ChainFailure.LINK_BROKEN.value: "链条断裂",
        ChainFailure.MISSING.value: "记录缺失",
        ChainFailure.HEAD_MISMATCH.value: "链头不匹配",
        ChainFailure.SEGMENT_MISMATCH.value: "分段校验不匹配",
        ChainFailure.KEY_UNAVAILABLE.value: "密钥不可用",
        "prev_hash_mismatch": "前序哈希不匹配",
        "seq_gap": "序号不连续",
        "missing_head": "链头缺失",
        "invalid_signature": "签名无效",
    }
    for code, zh in expected.items():
        for parens in (f"（{code}）", f"({code})"):
            formatted = format_audit_detail(
                _event(
                    AuditAction.AUDIT_VERIFIED,
                    f"校验审计完整性：未通过，第一处异常在序号 5{parens}",
                )
            )
            assert formatted == f"校验审计完整性：未通过，第一处异常在序号 5（{zh}）"


def test_user_changed_cleans_user_ids_roles_and_permission_groups() -> None:
    assert (
        format_audit_detail(_event(AuditAction.USER_CHANGED, "删除用户 foo（u_1234abcd）"))
        == "删除用户 foo"
    )
    assert (
        format_audit_detail(
            _event(AuditAction.USER_CHANGED, "删除用户 bar (0123456789abcdef0123456789abcdef)")
        )
        == "删除用户 bar"
    )
    created = format_audit_detail(
        _event(
            AuditAction.USER_CHANGED,
            "新建用户 alice（普通用户），权限组 ['experiment', 'output']",
        )
    )
    assert created == "新建用户 alice（普通用户），权限组 实验与结果处理、打印与导出"

    empty_groups = format_audit_detail(
        _event(AuditAction.USER_CHANGED, "新建用户 bob（普通用户），权限组 []")
    )
    assert empty_groups == "新建用户 bob（普通用户），权限组 无"

    changed = format_audit_detail(
        _event(
            AuditAction.USER_CHANGED,
            "修改用户 alice 的权限组：['view'] → ['audit', 'maintenance']",
        )
    )
    assert changed == "修改用户 alice 的权限组：查看记录 → 审计查询、仪器与维护"

    boot = format_audit_detail(_event(AuditAction.USER_CHANGED, "初始化账号 admin（admin）"))
    assert boot == "初始化账号 admin（管理员）"


def test_settings_changed_translates_english_keys_and_profile_values() -> None:
    formatted = format_audit_detail(
        _event(
            AuditAction.SETTINGS_CHANGED,
            "修改仪器设置：incubation_minutes 60 → 45；encrypt_exports 关闭 → 开启",
        )
    )
    assert "孵育时间（分钟）" in formatted
    assert "导出加密" in formatted
    assert "incubation_minutes" not in formatted
    assert "encrypt_exports" not in formatted

    startup_cfg = format_audit_detail(
        _event(
            AuditAction.SETTINGS_CHANGED,
            "修改启动配置路径：模式=production；配置文件=默认；数据目录=/data",
        )
    )
    assert "模式=生产模式" in startup_cfg
    assert "production" not in startup_cfg

    sim_cfg = format_audit_detail(
        _event(
            AuditAction.SETTINGS_CHANGED,
            "修改启动配置路径：模式=simulation；配置文件=默认；数据目录=/data",
        )
    )
    assert "模式=模拟模式" in sim_cfg
    assert "simulation" not in sim_cfg


def test_experiment_state_review_and_engine_details_translated() -> None:
    faulted = format_audit_detail(
        _event(AuditAction.EXPERIMENT_STATE_CHANGED, "incubating → faulted（fault）：设备异常")
    )
    assert faulted == "孵育中 → 异常（异常）：设备异常"

    stopped = format_audit_detail(
        _event(AuditAction.EXPERIMENT_STATE_CHANGED, "faulted → stopped (stop)：用户停止")
    )
    assert stopped == "异常 → 已停止（人工停止）：用户停止"

    reviewed = format_audit_detail(
        _event(
            AuditAction.TUBE_REVIEWED,
            "7 号管：算法 partially_gelled（pending_review）→ 人工 positive；意见：人工判阳性",
        )
    )
    assert reviewed == "7 号管：算法 部分凝固（待复核）→ 人工 阳性；意见：人工判阳性"

    analyzed = format_audit_detail(
        _event(
            AuditAction.ROW_ANALYZED,
            "第 1 排 第 1 次分析完成：模型 m1，配置 c1，耗时 12 ms；"
            "1号 ok/fully_gelled→negative（score=0.123）",
        )
    )
    assert "正常/完全凝固→阴性" in analyzed
    assert "置信度=0.123" in analyzed

    alert = format_audit_detail(
        _event(AuditAction.ENGINE_ALERT, "[temperature_excursion] 温度超出允许范围")
    )
    assert alert == "温度超出允许范围"


def test_report_and_media_and_integrity_details_hide_internal_fields() -> None:
    signed = format_audit_detail(
        _event(
            AuditAction.EXPERIMENT_SIGNED,
            "签署试验并生成报告 EXP-1.pdf；版本 1；前版 -；语言 zh_CN；"
            f"文件 SHA-256 {'a' * 64}；内容摘要 {'b' * 64}；证书指纹 {'c' * 64}",
        )
    )
    assert signed == "签署试验并生成报告 EXP-1.pdf；版本 1；语言 简体中文"

    unsigned = format_audit_detail(
        _event(
            AuditAction.EXPERIMENT_UNSIGNED,
            f"取消签署 EXP-1：原签署人 admin，撤销报告 {'a' * 32}(v2)；原因：重测",
        )
    )
    assert unsigned == "取消签署 EXP-1：原签署人 admin，撤销报告 第 2 版；原因：重测"

    printed = format_audit_detail(
        _event(AuditAction.REPORT_PRINTED, "打印报告 EXP-1（已签署，内容摘要 deadbeef1234）")
    )
    assert printed == "打印报告 EXP-1（已签署）"

    imported = format_audit_detail(
        _event(
            AuditAction.REPORT_VERIFIED,
            f"导入PDF签名校验：EXP-1.pdf；状态 valid；报告 {'d' * 32}；实验 EXP-1",
        )
    )
    assert imported == "导入PDF签名校验：EXP-1.pdf；状态 有效；实验 EXP-1"

    verified_fail = format_audit_detail(
        _event(
            AuditAction.REPORT_VERIFIED,
            "验签 EXP-1.pdf：未通过：content_modified、untrusted_certificate",
        )
    )
    assert verified_fail == "验签 EXP-1.pdf：未通过：文件内容被修改、签名证书不受本机信任"

    media = format_audit_detail(
        _event(
            AuditAction.IMAGE_ACCESSED,
            "查看图像：1号管，结果=failed，提示=hash_mismatch,no_masks，原因=media_tampered",
        )
    )
    assert (
        media
        == "查看图像：1号管，结果=失败，提示=图像哈希不匹配、缺少掩码，原因=媒体文件校验不通过"
    )

    viewed = format_audit_detail(
        _event(
            AuditAction.EXPERIMENT_VIEWED,
            "打开试验数据，结果=denied，原因=PermissionDeniedError",
        )
    )
    assert viewed == "打开试验数据，结果=拒绝，原因=当前角色无此权限"

    integrity = format_audit_detail(
        _event(AuditAction.INTEGRITY_CHECKED, "程序完整性校验未通过（bad_signature）：清单异常")
    )
    assert integrity == "程序完整性校验未通过（清单签名无效）：清单异常"


def test_audit_chain_rebuilt_and_permission_denied_formatting() -> None:
    from gelinspect.services.audit_format import audit_action_text

    assert audit_action_text(AuditAction.AUDIT_CHAIN_REBUILT) == "重建审计链"

    for code, zh in (
        (ChainFailure.HASH_MISMATCH.value, "哈希不匹配"),
        (ChainFailure.LINK_BROKEN.value, "链条断裂"),
        (ChainFailure.MISSING.value, "记录缺失"),
        (ChainFailure.HEAD_MISMATCH.value, "链头不匹配"),
        (ChainFailure.SEGMENT_MISMATCH.value, "分段校验不匹配"),
        (ChainFailure.KEY_UNAVAILABLE.value, "密钥不可用"),
    ):
        formatted = format_audit_detail(
            _event(
                AuditAction.AUDIT_CHAIN_REBUILT,
                f"第 1 次重建审计哈希链：原链异常（{code}），位置 序号 5，"
                "封存历史序号 1–10，启用新锚点密钥 abcd1234abcd1234；原因：人工核查修复",
            )
        )
        assert code not in formatted
        assert f"（{zh}）" in formatted
        assert "人工核查修复" in formatted

    denied = format_audit_detail(
        _event(AuditAction.PERMISSION_DENIED, "拒绝 audit_rebuild：当前角色无此权限")
    )
    assert denied == "无权执行“重建审计链”：当前角色无此权限"


def test_experiment_edited_action_label() -> None:
    from gelinspect.services.audit_format import audit_action_text

    assert audit_action_text(AuditAction.EXPERIMENT_EDITED) == "编辑实验数据"
