"""领域枚举。

枚举值会写入数据库、配置和审计日志，属于稳定契约，修改已有值需要数据迁移。
"""

from __future__ import annotations

from enum import StrEnum


class ExperimentType(StrEnum):
    """试验类型。"""

    SENSITIVITY_CONFIRMATION = "sensitivity_confirmation"
    """灵敏度复核。"""
    INTERFERENCE = "interference"
    """干扰试验。"""
    SEMI_QUANTITATIVE = "semi_quantitative"
    """半定量试验。"""
    LIMIT = "limit"
    """限度试验。"""
    GENERAL = "general"
    """通用检测：每支管按凝固状态直接给出阴阳性，没有试验级的判定规则。"""


VISIBLE_EXPERIMENT_TYPES: tuple[ExperimentType, ...] = (
    ExperimentType.SENSITIVITY_CONFIRMATION,
    ExperimentType.INTERFERENCE,
    ExperimentType.SEMI_QUANTITATIVE,
    ExperimentType.LIMIT,
)
"""界面中展示与可选的试验类型（保留 ``GENERAL`` 仅用于兼容旧库反序列化）。"""


class TubeRole(StrEnum):
    """模板中一支试管的用途。"""

    TEST = "test"
    """内毒素标准系列：检查用水中加入 2λ–λ/4 内毒素。"""
    NEGATIVE_CONTROL = "negative_control"
    """阴性对照。"""
    SAMPLE = "sample"
    """供试品。"""
    POSITIVE_CONTROL = "positive_control"
    """阳性对照。"""
    SAMPLE_POSITIVE_CONTROL = "sample_positive_control"
    """供试品阳性对照。"""
    SAMPLE_SERIES = "sample_series"
    """供试品内毒素系列：干扰试验中加入 2λ–λ/4 内毒素的供试品溶液。"""
    UNCONFIRMED = "unconfirmed"
    """未指定用途，只出现在旧数据里，不参与判定。"""


class GelState(StrEnum):
    """算法输出的凝固三态。"""

    FULLY_GELLED = "fully_gelled"
    """完全凝固。"""
    PARTIALLY_GELLED = "partially_gelled"
    """部分凝固。"""
    NOT_GELLED = "not_gelled"
    """未凝固。"""


class TubeAnalysisStatus(StrEnum):
    """算法对单支试管的处理状态。"""

    OK = "ok"
    """分析成功，``state`` 必有值。"""
    GEL_MISSING = "gel_missing"
    """翻转前或翻转后凝胶缺失（面积低于算法阈值）。"""
    TUBE_NOT_FOUND = "tube_not_found"
    """未找到试管，无法分析。"""
    LOW_QUALITY = "low_quality"
    """图像质量不足，结果不可靠。"""
    FAILED = "failed"
    """该支试管分析失败。"""


class Interpretation(StrEnum):
    """软件侧的判读结果。算法不输出此枚举。"""

    POSITIVE = "positive"
    """阳性。"""
    NEGATIVE = "negative"
    """阴性。"""
    PENDING_REVIEW = "pending_review"
    """待复核，人工确认前不能签署。"""


class ConclusionVerdict(StrEnum):
    """试验结论。写入数据库和审计，属于稳定契约。"""

    PASS = "pass"
    """合格。"""
    FAIL = "fail"
    """不合格。"""
    INVALID = "invalid"
    """无效：有效性前提不满足，不得据此放行。"""
    PENDING = "pending"
    """待定：前提未满足或规则待确认，不是最终结论。"""
    NOT_APPLICABLE = "not_applicable"
    """不适用：通用检测没有试验级结论，结果就是每支管的阴阳性。"""


class ReviewStatus(StrEnum):
    """单管人工复核状态。"""

    NOT_REQUIRED = "not_required"
    """自动判读已有明确结果，无需复核。"""
    PENDING = "pending"
    """等待人工复核。"""
    REVIEWED = "reviewed"
    """已人工复核，以复核结论为准。"""


class ReagentKind(StrEnum):
    """试验所需的试剂种类，对应报告中的三种批号。"""

    LAL_REAGENT = "lal_reagent"
    """鲎试剂。"""
    ENDOTOXIN = "endotoxin"
    """内毒素。"""
    WATER = "water"
    """检查用水。"""


class ReagentCheckStatus(StrEnum):
    """试剂校验结果。除 ``VALID`` 外都会锁定试验。"""

    VALID = "valid"
    """在有效期内且已备案。"""
    EXPIRED = "expired"
    """已过期。"""
    NOT_REGISTERED = "not_registered"
    """未备案。"""
    EXPIRY_UNKNOWN = "expiry_unknown"
    """有效期未知，按不合格处理。"""
    MISSING = "missing"
    """缺少该种类的试剂批次。"""


class ReportScope(StrEnum):
    """报告的范围，存库。"""

    EXPERIMENT = "experiment"
    """单个试验的报告。"""


class PermissionGroup(StrEnum):
    """管理员可以组合授予普通用户的六组能力。"""

    VIEW = "view"
    EXPERIMENT = "experiment"
    TEMPLATE = "template"
    OUTPUT = "output"
    AUDIT = "audit"
    MAINTENANCE = "maintenance"


class Role(StrEnum):
    """账号类别；普通用户的业务能力由权限组决定。"""

    DEVELOPER = "developer"
    ADMIN = "admin"
    USER = "user"


class AuditAction(StrEnum):
    """审计事件类型。"""

    LOGIN = "login"
    LOGOUT = "logout"
    LOGIN_FAILED = "login_failed"
    PASSWORD_CHANGED = "password_changed"
    SCREEN_LOCKED = "screen_locked"
    SCREEN_UNLOCKED = "screen_unlocked"
    PERMISSION_DENIED = "permission_denied"
    USER_CHANGED = "user_changed"
    USER_SIGNATURE_CHANGED = "user_signature_changed"
    SETTINGS_CHANGED = "settings_changed"
    TEMPLATE_CHANGED = "template_changed"
    REAGENT_CHECKED = "reagent_checked"
    REAGENT_ATTENTION_DISMISSED = "reagent_attention_dismissed"
    CONSUMABLE_CHANGED = "consumable_changed"
    EXPERIMENT_CREATED = "experiment_created"
    EXPERIMENT_EDITED = "experiment_edited"
    EXPERIMENT_STATE_CHANGED = "experiment_state_changed"
    EXPERIMENT_QUERIED = "experiment_queried"
    EXPERIMENT_VIEWED = "experiment_viewed"
    IMAGE_ACCESSED = "image_accessed"
    ROW_ANALYZED = "row_analyzed"
    ANALYSIS_TIMEOUT = "analysis_timeout"
    ENGINE_ALERT = "engine_alert"
    TUBE_REVIEWED = "tube_reviewed"
    CONCLUSION_RECORDED = "conclusion_recorded"
    EXPERIMENT_SIGNED = "experiment_signed"
    EXPERIMENT_UNSIGNED = "experiment_unsigned"
    REPORT_EXPORTED = "report_exported"
    REPORT_SIGNED = "report_signed"
    REPORT_VERIFIED = "report_verified"
    REPORT_PRINTED = "report_printed"
    DATA_EXPORTED = "data_exported"
    VIDEO_ACCESSED = "video_accessed"
    AUDIT_VIEWED = "audit_viewed"
    AUDIT_VERIFIED = "audit_verified"
    LIMITS_CHANGED = "limits_changed"
    AUDIT_CHAIN_KEYED = "audit_chain_keyed"
    AUDIT_CHAIN_REBUILT = "audit_chain_rebuilt"
    KEY_PROTECTION_CHANGED = "key_protection_changed"
    INTEGRITY_CHECKED = "integrity_checked"


USER_HIDDEN_AUDIT_ACTIONS: frozenset[AuditAction] = frozenset(
    {
        AuditAction.ROW_ANALYZED,
        AuditAction.ANALYSIS_TIMEOUT,
        AuditAction.ENGINE_ALERT,
        AuditAction.AUDIT_CHAIN_KEYED,
        AuditAction.KEY_PROTECTION_CHANGED,
        AuditAction.INTEGRITY_CHECKED,
    }
)
"""纯程序后台或底层安全事件，不在面向用户的操作审计列表中展示。"""
