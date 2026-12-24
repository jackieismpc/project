"""领域枚举在界面上的显示名称，随语言切换。

源文本是简体中文，用 ``QT_TRANSLATE_NOOP`` 标记，显示时经 ``QCoreApplication.translate``。
"""

from __future__ import annotations

import math

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication

from gelinspect.domain.enums import (
    AuditAction,
    ExperimentType,
    ReagentKind,
    Role,
    TubeRole,
)
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.services.auth import AuthError, AuthErrorCode
from gelinspect.services.engine_types import AlertCode
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.reagent_service import ReagentLockedError, ReagentScan, ScanOutcome
from gelinspect.services.user_settings import SettingsProblem, SettingsProblemCode
from gelinspect.services.video.events import VideoEventCode

_ROLES: dict[Role, str] = {
    Role.ADMIN: str(QT_TRANSLATE_NOOP("Role", "管理员")),
    Role.USER: str(QT_TRANSLATE_NOOP("Role", "普通用户")),
    Role.DEVELOPER: str(QT_TRANSLATE_NOOP("Role", "管理身份")),
}

_EXPERIMENT_TYPES: dict[ExperimentType, str] = {
    ExperimentType.SENSITIVITY_CONFIRMATION: str(QT_TRANSLATE_NOOP("ExperimentType", "灵敏度复核")),
    ExperimentType.INTERFERENCE: str(QT_TRANSLATE_NOOP("ExperimentType", "干扰试验")),
    ExperimentType.SEMI_QUANTITATIVE: str(QT_TRANSLATE_NOOP("ExperimentType", "半定量试验")),
    ExperimentType.LIMIT: str(QT_TRANSLATE_NOOP("ExperimentType", "限度试验")),
    ExperimentType.GENERAL: str(QT_TRANSLATE_NOOP("ExperimentType", "通用检测")),
}

_EXPERIMENT_STATES: dict[ExperimentState, str] = {
    ExperimentState.DRAFT: str(QT_TRANSLATE_NOOP("ExperimentState", "草稿")),
    ExperimentState.REAGENT_CHECK: str(QT_TRANSLATE_NOOP("ExperimentState", "试剂校验中")),
    ExperimentState.REAGENT_LOCKED: str(QT_TRANSLATE_NOOP("ExperimentState", "试剂已锁定")),
    ExperimentState.READY: str(QT_TRANSLATE_NOOP("ExperimentState", "就绪")),
    ExperimentState.INCUBATING: str(QT_TRANSLATE_NOOP("ExperimentState", "孵育中")),
    ExperimentState.READING: str(QT_TRANSLATE_NOOP("ExperimentState", "读数中")),
    ExperimentState.ANALYZING: str(QT_TRANSLATE_NOOP("ExperimentState", "分析中")),
    ExperimentState.PENDING_REVIEW: str(QT_TRANSLATE_NOOP("ExperimentState", "待复核")),
    ExperimentState.COMPLETED: str(QT_TRANSLATE_NOOP("ExperimentState", "已完成")),
    ExperimentState.SIGNED: str(QT_TRANSLATE_NOOP("ExperimentState", "已签署")),
    ExperimentState.STOPPED: str(QT_TRANSLATE_NOOP("ExperimentState", "已停止")),
    ExperimentState.FAULTED: str(QT_TRANSLATE_NOOP("ExperimentState", "异常")),
}

_AUDIT_ACTIONS: dict[AuditAction, str] = {
    AuditAction.LOGIN: str(QT_TRANSLATE_NOOP("AuditAction", "登录")),
    AuditAction.LOGOUT: str(QT_TRANSLATE_NOOP("AuditAction", "退出登录")),
    AuditAction.LOGIN_FAILED: str(QT_TRANSLATE_NOOP("AuditAction", "登录失败")),
    AuditAction.PASSWORD_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "修改密码")),
    AuditAction.SCREEN_LOCKED: str(QT_TRANSLATE_NOOP("AuditAction", "锁定屏幕")),
    AuditAction.SCREEN_UNLOCKED: str(QT_TRANSLATE_NOOP("AuditAction", "解锁屏幕")),
    AuditAction.PERMISSION_DENIED: str(QT_TRANSLATE_NOOP("AuditAction", "权限拒绝")),
    AuditAction.USER_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "用户与权限")),
    AuditAction.USER_SIGNATURE_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "电子签名")),
    AuditAction.SETTINGS_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "系统设置")),
    AuditAction.TEMPLATE_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "模板管理")),
    AuditAction.REAGENT_CHECKED: str(QT_TRANSLATE_NOOP("AuditAction", "试剂校验")),
    AuditAction.REAGENT_ATTENTION_DISMISSED: str(QT_TRANSLATE_NOOP("AuditAction", "试剂提醒")),
    AuditAction.CONSUMABLE_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "耗材管理")),
    AuditAction.EXPERIMENT_CREATED: str(QT_TRANSLATE_NOOP("AuditAction", "新建实验")),
    AuditAction.EXPERIMENT_EDITED: str(QT_TRANSLATE_NOOP("AuditAction", "编辑实验数据")),
    AuditAction.EXPERIMENT_STATE_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "实验状态")),
    AuditAction.EXPERIMENT_QUERIED: str(QT_TRANSLATE_NOOP("AuditAction", "查询实验")),
    AuditAction.EXPERIMENT_VIEWED: str(QT_TRANSLATE_NOOP("AuditAction", "查看实验")),
    AuditAction.IMAGE_ACCESSED: str(QT_TRANSLATE_NOOP("AuditAction", "查看图像")),
    AuditAction.ROW_ANALYZED: str(QT_TRANSLATE_NOOP("AuditAction", "自动分析")),
    AuditAction.ANALYSIS_TIMEOUT: str(QT_TRANSLATE_NOOP("AuditAction", "分析超时")),
    AuditAction.ENGINE_ALERT: str(QT_TRANSLATE_NOOP("AuditAction", "运行告警")),
    AuditAction.TUBE_REVIEWED: str(QT_TRANSLATE_NOOP("AuditAction", "人工复核")),
    AuditAction.CONCLUSION_RECORDED: str(QT_TRANSLATE_NOOP("AuditAction", "实验结论")),
    AuditAction.EXPERIMENT_SIGNED: str(QT_TRANSLATE_NOOP("AuditAction", "实验签署")),
    AuditAction.EXPERIMENT_UNSIGNED: str(QT_TRANSLATE_NOOP("AuditAction", "取消签署")),
    AuditAction.REPORT_EXPORTED: str(QT_TRANSLATE_NOOP("AuditAction", "导出报告")),
    AuditAction.REPORT_SIGNED: str(QT_TRANSLATE_NOOP("AuditAction", "报告签署")),
    AuditAction.REPORT_VERIFIED: str(QT_TRANSLATE_NOOP("AuditAction", "报告验签")),
    AuditAction.REPORT_PRINTED: str(QT_TRANSLATE_NOOP("AuditAction", "打印报告")),
    AuditAction.DATA_EXPORTED: str(QT_TRANSLATE_NOOP("AuditAction", "导出数据")),
    AuditAction.VIDEO_ACCESSED: str(QT_TRANSLATE_NOOP("AuditAction", "查看录像")),
    AuditAction.AUDIT_VIEWED: str(QT_TRANSLATE_NOOP("AuditAction", "审计查询")),
    AuditAction.AUDIT_VERIFIED: str(QT_TRANSLATE_NOOP("AuditAction", "完整性校验")),
    AuditAction.LIMITS_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "修改限值")),
    AuditAction.AUDIT_CHAIN_KEYED: str(QT_TRANSLATE_NOOP("AuditAction", "审计密钥")),
    AuditAction.AUDIT_CHAIN_REBUILT: str(QT_TRANSLATE_NOOP("AuditAction", "重建审计链")),
    AuditAction.KEY_PROTECTION_CHANGED: str(QT_TRANSLATE_NOOP("AuditAction", "密钥保护")),
    AuditAction.INTEGRITY_CHECKED: str(QT_TRANSLATE_NOOP("AuditAction", "程序校验")),
}


def role_label(role: Role) -> str:
    """角色的当前语言名称。

    Args:
        role: 角色。

    Returns:
        翻译后的名称。
    """
    return QCoreApplication.translate("Role", _ROLES[role])


def experiment_type_label(value: ExperimentType) -> str:
    """试验类型的当前语言名称。

    Args:
        value: 试验类型。

    Returns:
        翻译后的名称。
    """
    return QCoreApplication.translate("ExperimentType", _EXPERIMENT_TYPES[value])


def experiment_state_label(value: ExperimentState) -> str:
    """试验状态的当前语言名称。

    Args:
        value: 试验状态。

    Returns:
        翻译后的名称。
    """
    return QCoreApplication.translate("ExperimentState", _EXPERIMENT_STATES[value])


def audit_action_label(value: AuditAction) -> str:
    """审计事件类型的当前语言名称。

    Args:
        value: 审计事件类型。

    Returns:
        翻译后的名称。
    """
    return QCoreApplication.translate("AuditAction", _AUDIT_ACTIONS[value])


_AUTH_MESSAGES: dict[AuthErrorCode, str] = {
    AuthErrorCode.INVALID_CREDENTIALS: str(
        QT_TRANSLATE_NOOP("AuthError", "用户名或密码错误，还可以尝试 {remaining} 次")
    ),
    AuthErrorCode.LOCKED: str(
        QT_TRANSLATE_NOOP("AuthError", "失败次数过多，已暂时锁定，请 {minutes} 分钟后再试")
    ),
    AuthErrorCode.SIGNING_LOCKED: str(
        QT_TRANSLATE_NOOP(
            "AuthError", "签署密码失败次数过多，已暂停签署所有报告，请 {minutes} 分钟后再试"
        )
    ),
    AuthErrorCode.PERMANENTLY_LOCKED: str(
        QT_TRANSLATE_NOOP("AuthError", "失败次数过多，账号已永久锁定，请联系管理员解除锁定")
    ),
    AuthErrorCode.DISABLED: str(QT_TRANSLATE_NOOP("AuthError", "账号已停用，请联系管理员")),
    AuthErrorCode.USERNAME_INVALID: str(
        QT_TRANSLATE_NOOP("AuthError", "登录名不能为空、不能含空白，且不超过 {max} 个字符")
    ),
    AuthErrorCode.PASSWORD_TOO_SHORT: str(
        QT_TRANSLATE_NOOP("AuthError", "密码不能少于 {min} 个字符")
    ),
    AuthErrorCode.PASSWORD_SAME_AS_OLD: str(
        QT_TRANSLATE_NOOP("AuthError", "新密码不能与当前密码相同")
    ),
    AuthErrorCode.PASSWORD_SAME_AS_USERNAME: str(
        QT_TRANSLATE_NOOP("AuthError", "新密码不能与登录名相同")
    ),
    AuthErrorCode.PASSWORD_TOO_WEAK: str(
        QT_TRANSLATE_NOOP("AuthError", "密码至少需包含数字、字母、特殊符号中的两种")
    ),
    AuthErrorCode.NOT_LOGGED_IN: str(QT_TRANSLATE_NOOP("AuthError", "请先登录")),
    AuthErrorCode.SESSION_INVALID: str(QT_TRANSLATE_NOOP("AuthError", "会话已失效，请重新登录")),
    AuthErrorCode.SCREEN_LOCKED: str(QT_TRANSLATE_NOOP("AuthError", "屏幕已锁定，请先解锁")),
    AuthErrorCode.MUST_CHANGE_PASSWORD: str(QT_TRANSLATE_NOOP("AuthError", "请先修改初始密码")),
    AuthErrorCode.DENIED: str(QT_TRANSLATE_NOOP("AuthError", "当前角色无此权限")),
    AuthErrorCode.ALREADY_INITIALIZED: str(
        QT_TRANSLATE_NOOP("AuthError", "系统已经初始化，不能再创建首个管理员")
    ),
    AuthErrorCode.SETUP_DISABLED: str(
        QT_TRANSLATE_NOOP("AuthError", "当前配置不允许在界面创建管理员")
    ),
    AuthErrorCode.STORAGE_BUSY: str(
        QT_TRANSLATE_NOOP("AuthError", "数据库正忙，操作没有生效，请稍后再试")
    ),
}


def describe_auth_error(error: AuthError) -> str:
    """把账号相关异常翻译成当前语言的提示。

    服务层的异常信息是简体中文（写审计和日志用），界面按错误分类和参数重新生成提示。

    Args:
        error: 服务层抛出的异常。

    Returns:
        面向用户的提示。
    """
    params = dict(error.params)
    if error.code in (AuthErrorCode.LOCKED, AuthErrorCode.SIGNING_LOCKED):
        seconds = float(params.pop("retry_after_s", 0.0))
        params["minutes"] = max(1, math.ceil(seconds / 60))
    template = QCoreApplication.translate("AuthError", _AUTH_MESSAGES[error.code])
    try:
        return template.format(**params)
    except (KeyError, IndexError):
        return template


_REAGENT_KINDS: dict[ReagentKind, str] = {
    ReagentKind.LAL_REAGENT: str(QT_TRANSLATE_NOOP("ReagentKind", "鲎试剂")),
    ReagentKind.ENDOTOXIN: str(QT_TRANSLATE_NOOP("ReagentKind", "内毒素")),
    ReagentKind.WATER: str(QT_TRANSLATE_NOOP("ReagentKind", "检查用水")),
}

_TUBE_ROLES: dict[TubeRole, str] = {
    TubeRole.TEST: str(QT_TRANSLATE_NOOP("TubeRole", "内毒素标准系列")),
    TubeRole.NEGATIVE_CONTROL: str(QT_TRANSLATE_NOOP("TubeRole", "阴性对照")),
    TubeRole.SAMPLE: str(QT_TRANSLATE_NOOP("TubeRole", "供试品")),
    TubeRole.POSITIVE_CONTROL: str(QT_TRANSLATE_NOOP("TubeRole", "阳性对照")),
    TubeRole.SAMPLE_POSITIVE_CONTROL: str(QT_TRANSLATE_NOOP("TubeRole", "供试品阳性对照")),
    TubeRole.SAMPLE_SERIES: str(QT_TRANSLATE_NOOP("TubeRole", "供试品内毒素系列")),
    TubeRole.UNCONFIRMED: str(QT_TRANSLATE_NOOP("TubeRole", "未指定")),
}


def reagent_kind_label(kind: ReagentKind) -> str:
    """试剂种类的当前语言名称。

    Args:
        kind: 试剂种类。

    Returns:
        翻译后的名称。
    """
    return QCoreApplication.translate("ReagentKind", _REAGENT_KINDS[kind])


def tube_role_label(role: TubeRole) -> str:
    """试管用途的当前语言名称。

    Args:
        role: 试管用途。

    Returns:
        翻译后的名称。
    """
    return QCoreApplication.translate("TubeRole", _TUBE_ROLES[role])


STORAGE_BUSY_TEXT = str(QT_TRANSLATE_NOOP("ServiceError", "数据库正忙，操作没有生效，请稍后再试"))
"""数据库等写锁超时（``StorageBusyError``）时的提示源文本。"""


def describe_storage_busy() -> str:
    """数据库忙时的提示，当前语言。

    Returns:
        提示文字。
    """
    return QCoreApplication.translate("ServiceError", STORAGE_BUSY_TEXT)


_SCAN_MESSAGES: dict[ScanOutcome, str] = {
    ScanOutcome.VALID: str(QT_TRANSLATE_NOOP("ReagentScan", "已备案")),
    ScanOutcome.EXPIRED: str(QT_TRANSLATE_NOOP("ReagentScan", "已过期")),
    ScanOutcome.NOT_REGISTERED: str(QT_TRANSLATE_NOOP("ReagentScan", "未备案")),
    ScanOutcome.EXPIRY_UNKNOWN: str(
        QT_TRANSLATE_NOOP("ReagentScan", "有效期未知，无法确认在有效期内")
    ),
    ScanOutcome.KIND_MISMATCH: str(
        QT_TRANSLATE_NOOP("ReagentScan", "这是{found}，不是{expected}，请扫对应的试剂")
    ),
    ScanOutcome.UNREADABLE: str(QT_TRANSLATE_NOOP("ReagentScan", "无法识别这个码，请重新扫码")),
    ScanOutcome.REGISTRY_UNAVAILABLE: str(
        QT_TRANSLATE_NOOP("ReagentScan", "备案清单不可用，无法确认试剂合格")
    ),
    ScanOutcome.NOT_CONFIGURED: str(
        QT_TRANSLATE_NOOP("ReagentScan", "未配置试剂码解析或备案清单，无法确认试剂合格")
    ),
}

_MANUAL_REAGENT_MESSAGES = {
    "missing": str(QT_TRANSLATE_NOOP("ReagentScan", "缺少必填字段：{fields}")),
    "expiry": str(QT_TRANSLATE_NOOP("ReagentScan", "有效期格式应为 YYYY-MM-DD")),
}


def describe_scan(scan: ReagentScan, expected: ReagentKind | None = None) -> str:
    """一次扫码校验结论的当前语言说明。

    Args:
        scan: 校验结果。
        expected: 期望的试剂种类（种类放错时用于说明）。

    Returns:
        例如“已备案 · 效期至 2027-06-30”“已于 2026-01-31 过期”。
    """
    if scan.input_mode == "manual" and scan.outcome is ScanOutcome.UNREADABLE:
        if scan.message.startswith("缺少必填字段："):
            fields = scan.message.removeprefix("缺少必填字段：")
            return QCoreApplication.translate(
                "ReagentScan", _MANUAL_REAGENT_MESSAGES["missing"]
            ).format(fields=fields)
        if scan.message == "有效期格式应为 YYYY-MM-DD":
            return QCoreApplication.translate("ReagentScan", _MANUAL_REAGENT_MESSAGES["expiry"])
        return scan.message
    template = QCoreApplication.translate("ReagentScan", _SCAN_MESSAGES[scan.outcome])
    if scan.outcome is ScanOutcome.VALID:
        if scan.expiry_date is None:
            return template
        until = QCoreApplication.translate("ReagentScan", "效期至 {date}")
        return f"{template} · {until.format(date=scan.expiry_date.isoformat())}"
    if scan.outcome is ScanOutcome.EXPIRED and scan.expiry_date is not None:
        return QCoreApplication.translate("ReagentScan", "已于 {date} 过期").format(
            date=scan.expiry_date.isoformat()
        )
    if scan.outcome is ScanOutcome.KIND_MISMATCH:
        found = reagent_kind_label(scan.kind) if scan.kind is not None else "?"
        wanted = reagent_kind_label(expected) if expected is not None else "?"
        return template.format(found=found, expected=wanted)
    return template


def describe_days_remaining(days: int | None) -> str:
    """距有效期天数的当前语言说明。

    Args:
        days: 天数（有效期当天为 0，过期为负）；未知时为 None。

    Returns:
        例如“剩余 237 天”“今天到期”“已过期 279 天”；未知时为空串。
    """
    if days is None:
        return ""
    if days > 0:
        return QCoreApplication.translate("ReagentScan", "剩余 {n} 天").format(n=days)
    if days == 0:
        return QCoreApplication.translate("ReagentScan", "今天到期")
    return QCoreApplication.translate("ReagentScan", "已过期 {n} 天").format(n=-days)


def describe_lock_reasons(error: ReagentLockedError) -> list[str]:
    """试剂锁定的原因，每种不合格的试剂一行，当前语言。

    Args:
        error: 锁定异常。

    Returns:
        形如“鲎试剂 LAL2501B：已于 2026-01-31 过期”的行。
    """
    lines: list[str] = []
    for kind, scan in error.scans.items():
        if scan.valid:
            continue
        batch = f" {scan.batch_no}" if scan.batch_no else ""
        lines.append(f"{reagent_kind_label(kind)}{batch}：{describe_scan(scan, kind)}")
    return lines


_SERVICE_MESSAGES: dict[ServiceErrorCode, str] = {
    ServiceErrorCode.TEMPLATE_NOT_FOUND: str(QT_TRANSLATE_NOOP("ServiceError", "模板不存在")),
    ServiceErrorCode.TEMPLATE_READ_ONLY: str(
        QT_TRANSLATE_NOOP("ServiceError", "内置模板 {name} 只读，请复制后再编辑")
    ),
    ServiceErrorCode.TEMPLATE_NAME_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "模板名称不能为空")
    ),
    ServiceErrorCode.TEMPLATE_NAME_DUPLICATE: str(
        QT_TRANSLATE_NOOP("ServiceError", "已有同名模板：{name}")
    ),
    ServiceErrorCode.TEMPLATE_NAME_TOO_LONG: str(
        QT_TRANSLATE_NOOP("ServiceError", "模板名称不能超过 {max} 个字符")
    ),
    ServiceErrorCode.TEMPLATE_TUBE_COUNT: str(
        QT_TRANSLATE_NOOP("ServiceError", "模板的试管数应在 1 到 {max} 之间")
    ),
    ServiceErrorCode.TEMPLATE_SAMPLE_NAME_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "第 {index} 支试管的样品名称不能为空")
    ),
    ServiceErrorCode.TEMPLATE_VALUE_INVALID: str(
        QT_TRANSLATE_NOOP("ServiceError", "第 {index} 支试管的数值不合法（不能为负数）")
    ),
    ServiceErrorCode.DRAFT_TEMPLATE_MISSING: str(
        QT_TRANSLATE_NOOP("ServiceError", "请先选择检测模板")
    ),
    ServiceErrorCode.DRAFT_COUNT_MISMATCH: str(
        QT_TRANSLATE_NOOP("ServiceError", "模板要求 {expected} 支试管，实际安排了 {actual} 支")
    ),
    ServiceErrorCode.DRAFT_TUBES_INVALID: str(QT_TRANSLATE_NOOP("ServiceError", "管位不合法")),
    ServiceErrorCode.DRAFT_SAMPLE_NAME_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "第 {index} 行的样品名称为空")
    ),
    ServiceErrorCode.EXPERIMENT_NOT_FOUND: str(
        QT_TRANSLATE_NOOP("ServiceError", "实验不存在：{id}")
    ),
    ServiceErrorCode.EXPERIMENT_TEMPLATE_SNAPSHOT_MISSING: str(
        QT_TRANSLATE_NOOP("ServiceError", "该实验没有保存完整模板配置，无法另存为模板")
    ),
    ServiceErrorCode.EXPERIMENT_NOT_READY: str(
        QT_TRANSLATE_NOOP("ServiceError", "实验 {id} 不是就绪状态，不能启动")
    ),
    ServiceErrorCode.ENGINE_BUSY: str(
        QT_TRANSLATE_NOOP("ServiceError", "已有实验正在运行，设备同一时间只能运行一个实验")
    ),
    ServiceErrorCode.ENGINE_REFUSED: str(QT_TRANSLATE_NOOP("ServiceError", "引擎拒绝启动实验")),
    ServiceErrorCode.STOP_NOT_ALLOWED: str(
        QT_TRANSLATE_NOOP("ServiceError", "实验 {id} 当前状态不能停止")
    ),
    ServiceErrorCode.TUBE_NOT_FOUND: str(QT_TRANSLATE_NOOP("ServiceError", "{tube} 号管没有结果")),
    ServiceErrorCode.REVIEW_NOTE_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "复核意见必填，且不超过 {max} 个字符")
    ),
    ServiceErrorCode.REVIEW_NOT_ALLOWED: str(
        QT_TRANSLATE_NOOP("ServiceError", "这支管当前没有可复核的结果，请等待结果生成后重试")
    ),
    ServiceErrorCode.REVIEW_CONCLUSION_INVALID: str(
        QT_TRANSLATE_NOOP("ServiceError", "复核结论只能是阳性或阴性")
    ),
    ServiceErrorCode.REVIEW_CONFLICT: str(
        QT_TRANSLATE_NOOP("ServiceError", "实验状态已被其他操作改变，请刷新后重试")
    ),
    ServiceErrorCode.RESUME_NOT_ALLOWED: str(
        QT_TRANSLATE_NOOP("ServiceError", "这个实验现在不能恢复，软件重启后只能重试分析或停止")
    ),
    ServiceErrorCode.RETRY_NOT_ALLOWED: str(
        QT_TRANSLATE_NOOP("ServiceError", "这个实验现在不能重试分析")
    ),
    ServiceErrorCode.LAMBDA_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "这个模板需要鲎试剂的标示灵敏度 λ，当前试剂没有提供")
    ),
    ServiceErrorCode.MEDIA_MISSING: str(
        QT_TRANSLATE_NOOP("ServiceError", "第 {row} 排没有可播放的录像")
    ),
    ServiceErrorCode.MEDIA_TAMPERED: str(
        QT_TRANSLATE_NOOP("ServiceError", "第 {row} 排的录像与入库的哈希不符，可能已被改动")
    ),
    ServiceErrorCode.REAGENT_LOCKED: str(
        QT_TRANSLATE_NOOP("ServiceError", "试剂未通过校验，流程已锁定")
    ),
    ServiceErrorCode.CONSUMABLE_NOT_FOUND: str(
        QT_TRANSLATE_NOOP("ServiceError", "耗材记录不存在或已被删除")
    ),
    ServiceErrorCode.CONSUMABLE_DUPLICATE: str(
        QT_TRANSLATE_NOOP("ServiceError", "耗材库中已存在相同种类和批号的记录")
    ),
    ServiceErrorCode.EXPERIMENT_SIGNED: str(
        QT_TRANSLATE_NOOP(
            "ServiceError", "报告已签署锁定，禁止修改或人工复核；如需调整请先取消签署"
        )
    ),
    ServiceErrorCode.SIGN_NOT_ALLOWED: str(
        QT_TRANSLATE_NOOP("ServiceError", "现在不能签署这个实验")
    ),
    ServiceErrorCode.SIGN_FAILED: str(
        QT_TRANSLATE_NOOP("ServiceError", "签署未能完成，没有生成报告，实验状态未改变，请稍后重试")
    ),
    ServiceErrorCode.SIGN_CONFLICT: str(
        QT_TRANSLATE_NOOP("ServiceError", "实验状态已被其他操作改变，请刷新后重试")
    ),
    ServiceErrorCode.SIGNATURE_MISSING: str(
        QT_TRANSLATE_NOOP("ServiceError", "请先配置个人电子签名图片后再签署")
    ),
    ServiceErrorCode.REPORT_NOT_FOUND: str(QT_TRANSLATE_NOOP("ServiceError", "报告不存在")),
    ServiceErrorCode.REPORT_FILE_MISSING: str(
        QT_TRANSLATE_NOOP("ServiceError", "报告文件丢失或无法访问，请联系管理员核查")
    ),
    ServiceErrorCode.REPORT_HASH_MISMATCH: str(
        QT_TRANSLATE_NOOP("ServiceError", "报告文件与入库的 SHA-256 不符，可能已被改动：{name}")
    ),
    ServiceErrorCode.EXPORT_EMPTY: str(QT_TRANSLATE_NOOP("ServiceError", "没有可导出的报告")),
    ServiceErrorCode.EXPORT_FAILED: str(
        QT_TRANSLATE_NOOP("ServiceError", "导出未能完成，请检查目标目录权限与磁盘空间后重试")
    ),
    ServiceErrorCode.EXPORT_PASSWORD_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "已开启导出加密，请设置导出密码")
    ),
    ServiceErrorCode.EXPORT_PASSWORD_WEAK: str(
        QT_TRANSLATE_NOOP("ServiceError", "导出密码至少 {min} 个字符")
    ),
    ServiceErrorCode.USER_PROTECTED: str(QT_TRANSLATE_NOOP("ServiceError", "该账号不允许在此修改")),
    ServiceErrorCode.USER_PERMISSION_INVALID: str(
        QT_TRANSLATE_NOOP("ServiceError", "权限组不合法")
    ),
    ServiceErrorCode.USER_NOT_FOUND: str(QT_TRANSLATE_NOOP("ServiceError", "用户不存在")),
    ServiceErrorCode.USER_DUPLICATE: str(QT_TRANSLATE_NOOP("ServiceError", "登录名已存在：{name}")),
    ServiceErrorCode.USER_LAST_ADMIN: str(
        QT_TRANSLATE_NOOP("ServiceError", "不能停用或降级最后一个管理员，否则没有人能管理用户")
    ),
    ServiceErrorCode.USER_SELF_DISABLE: str(
        QT_TRANSLATE_NOOP("ServiceError", "不能停用自己的账号")
    ),
    ServiceErrorCode.USER_SELF_RESET: str(
        QT_TRANSLATE_NOOP("ServiceError", "不能在这里重置自己的密码，请用用户菜单里的“修改密码”")
    ),
    ServiceErrorCode.USER_NAME_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "显示名称不能超过 {max} 个字符")
    ),
    ServiceErrorCode.SETTINGS_INVALID: str(QT_TRANSLATE_NOOP("ServiceError", "设置有误，没有保存")),
    ServiceErrorCode.SETTINGS_BUSY: str(
        QT_TRANSLATE_NOOP(
            "ServiceError", "实验正在运行，现在不能修改影响运行的设置（孵育、读数、温度、视频输入）"
        )
    ),
    ServiceErrorCode.SETTINGS_SAVE_FAILED: str(
        QT_TRANSLATE_NOOP("ServiceError", "设置未能保存，请检查磁盘空间或权限后重试")
    ),
    ServiceErrorCode.SETTINGS_PREVIEW_FAILED: str(
        QT_TRANSLATE_NOOP("ServiceError", "无法读取视频输入，请检查相机连接或输入路径后重试")
    ),
    ServiceErrorCode.LIMITS_INVALID: str(
        QT_TRANSLATE_NOOP("ServiceError", "“{field}”必须是大于 0 的数字")
    ),
    ServiceErrorCode.AUDIT_QUERY_INVALID: str(
        QT_TRANSLATE_NOOP("ServiceError", "起始时间必须早于结束时间")
    ),
    ServiceErrorCode.AUDIT_REBUILD_NOT_NEEDED: str(
        QT_TRANSLATE_NOOP("ServiceError", "当前审计链校验正常，不允许重建")
    ),
    ServiceErrorCode.AUDIT_REBUILD_REASON_REQUIRED: str(
        QT_TRANSLATE_NOOP("ServiceError", "请填写重建原因（不超过 500 个字符）")
    ),
    ServiceErrorCode.AUDIT_REBUILD_BUSY: str(
        QT_TRANSLATE_NOOP("ServiceError", "实验正在运行，请等待实验结束后再重建审计链")
    ),
    ServiceErrorCode.AUDIT_REBUILD_UNAVAILABLE: str(
        QT_TRANSLATE_NOOP("ServiceError", "当前环境不支持重建审计链")
    ),
    ServiceErrorCode.DISK_SPACE_LOW: str(
        QT_TRANSLATE_NOOP(
            "ServiceError", "磁盘可用空间不足（低于 100 MB），请先清理磁盘空间后再继续操作"
        )
    ),
    ServiceErrorCode.INVALID_INPUT: str(
        QT_TRANSLATE_NOOP("ServiceError", "输入内容无效，请检查后重试")
    ),
}

_LIMIT_FIELDS: dict[str, str] = {
    "mvd": str(QT_TRANSLATE_NOOP("LimitField", "MVD")),
    "endotoxin_limit": str(QT_TRANSLATE_NOOP("LimitField", "内毒素限值")),
}


def describe_service_error(error: ServiceError) -> str:
    """业务服务错误的当前语言说明。

    服务层的异常信息是简体中文（写审计和日志用），界面按错误分类和参数重新生成提示。

    Args:
        error: 服务层抛出的异常。

    Returns:
        面向用户的提示。
    """
    template = QCoreApplication.translate("ServiceError", _SERVICE_MESSAGES[error.code])
    if isinstance(error, ReagentLockedError):
        reasons = "；".join(describe_lock_reasons(error))
        return f"{template}：{reasons}" if reasons else template
    params = {"max": 1000, **error.params}
    if error.code is ServiceErrorCode.LIMITS_INVALID and str(params.get("field")) in _LIMIT_FIELDS:
        params["field"] = QCoreApplication.translate(
            "LimitField", _LIMIT_FIELDS[str(params["field"])]
        )
    try:
        return template.format(**params)
    except (KeyError, IndexError):
        return template


SETTING_LABELS: dict[str, str] = {
    "instrument_no": str(QT_TRANSLATE_NOOP("Settings", "仪器编号")),
    "incubation_minutes": str(QT_TRANSLATE_NOOP("Settings", "孵育时间（分钟）")),
    "temperature_target_c": str(QT_TRANSLATE_NOOP("Settings", "目标温度（℃）")),
    "temperature_tolerance_c": str(QT_TRANSLATE_NOOP("Settings", "允许偏差 ±（℃）")),
    "temperature_hold_s": str(QT_TRANSLATE_NOOP("Settings", "越限告警持续时间（秒）")),
    "video_input": str(QT_TRANSLATE_NOOP("Settings", "视频输入类型")),
    "video_path": str(QT_TRANSLATE_NOOP("Settings", "视频路径")),
    "retention_days": str(QT_TRANSLATE_NOOP("Settings", "数据保留天数")),
    "copyright_holder": str(QT_TRANSLATE_NOOP("Settings", "版权方名称")),
    "encrypt_exports": str(QT_TRANSLATE_NOOP("Settings", "导出加密")),
    "camera_exposure_auto": str(QT_TRANSLATE_NOOP("Settings", "曝光模式")),
    "camera_exposure_us": str(QT_TRANSLATE_NOOP("Settings", "曝光时间（µs）")),
    "idle_lock_minutes": str(QT_TRANSLATE_NOOP("Settings", "自动锁屏时间（分钟）")),
    "max_login_attempts": str(QT_TRANSLATE_NOOP("Settings", "密码错误最大尝试次数")),
    "password_expiry_days": str(QT_TRANSLATE_NOOP("Settings", "密码有效期（天）")),
}
"""设置项的显示名（带单位），设置页的标签和校验提示共用。"""

_PROBLEM_TEXTS: dict[SettingsProblemCode, str] = {
    SettingsProblemCode.REQUIRED: str(QT_TRANSLATE_NOOP("SettingsProblem", "{name}不能为空")),
    SettingsProblemCode.NOT_A_NUMBER: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "{name}必须是数字，范围 {min:g}–{max:g}")
    ),
    SettingsProblemCode.NOT_AN_INTEGER: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "{name}必须是整数，范围 {min:g}–{max:g}")
    ),
    SettingsProblemCode.OUT_OF_RANGE: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "{name}应在 {min:g}–{max:g} 之间")
    ),
    SettingsProblemCode.TOO_LONG: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "{name}不能超过 {max:g} 个字符")
    ),
    SettingsProblemCode.BAD_CHARACTERS: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "{name}不能含控制字符")
    ),
    SettingsProblemCode.PATH_MISSING: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "路径不存在：{path}")
    ),
    SettingsProblemCode.NOT_A_FILE: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "这不是一个文件：{path}")
    ),
    SettingsProblemCode.NOT_A_FOLDER: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "这不是一个文件夹：{path}")
    ),
    SettingsProblemCode.NO_IMAGES: str(
        QT_TRANSLATE_NOOP("SettingsProblem", "文件夹里没有 JPG 或 PNG 图片：{path}")
    ),
}


def setting_label(name: str) -> str:
    """设置项的当前语言显示名。

    Args:
        name: 设置项名称。

    Returns:
        带单位的名称，例如“孵育时间（分钟）”。
    """
    return QCoreApplication.translate("Settings", SETTING_LABELS[name])


def describe_settings_problem(problem: SettingsProblem) -> str:
    """一个不合法的设置项的当前语言提示。

    Args:
        problem: 校验发现的问题。

    Returns:
        例如“孵育时间（分钟）应在 0.1–1440 之间”。
    """
    template = QCoreApplication.translate("SettingsProblem", _PROBLEM_TEXTS[problem.code])
    params: dict[str, object] = {**problem.params, "name": setting_label(problem.name)}
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError):
        return template


_BUILTIN_NAMES: tuple[str, ...] = (
    str(QT_TRANSLATE_NOOP("TemplateName", "灵敏度复核 (2λ:1)")),
    str(QT_TRANSLATE_NOOP("TemplateName", "灵敏度复核")),
    str(QT_TRANSLATE_NOOP("TemplateName", "干扰试验")),
    str(QT_TRANSLATE_NOOP("TemplateName", "限度试验（复试）")),
    str(QT_TRANSLATE_NOOP("TemplateName", "半定量试验")),
    str(QT_TRANSLATE_NOOP("TemplateName", "限度试验")),
    str(QT_TRANSLATE_NOOP("TemplateName", "阴性对照")),
    str(QT_TRANSLATE_NOOP("TemplateName", "阳性对照")),
    str(QT_TRANSLATE_NOOP("TemplateName", "供试品")),
    str(QT_TRANSLATE_NOOP("TemplateName", "供试品阳性对照")),
    str(QT_TRANSLATE_NOOP("TemplateName", "内毒素标准系列")),
    str(QT_TRANSLATE_NOOP("TemplateName", "供试品内毒素系列")),
    str(QT_TRANSLATE_NOOP("TemplateName", "通用检测（96 管）")),
    str(QT_TRANSLATE_NOOP("TemplateName", "样品")),
)
"""内置模板的名称和默认样品名（入库的原文），显示时按语言翻译。"""


def builtin_name_text(name: str) -> str:
    """内置模板名称或默认样品名的当前语言文字，自定义的名称原样返回。

    Args:
        name: 入库的名称原文。

    Returns:
        内置名称返回译文，其余原样返回。
    """
    return QCoreApplication.translate("TemplateName", name) if name in _BUILTIN_NAMES else name


_ALERT_TEXTS: dict[AlertCode, str] = {
    AlertCode.START_FAILED: str(
        QT_TRANSLATE_NOOP("Alert", "实验启动失败，当前仍为就绪状态，请检查设备与磁盘空间后重试")
    ),
    AlertCode.START_CANCELLED: str(
        QT_TRANSLATE_NOOP("Alert", "启动前检查已取消，实验仍为就绪状态")
    ),
    AlertCode.STOP_IGNORED: str(QT_TRANSLATE_NOOP("Alert", "实验已结束，停止请求未改变状态")),
    AlertCode.DEVICE_FAULT: str(
        QT_TRANSLATE_NOOP("Alert", "设备连接异常或上报故障，请检查仪器状态")
    ),
    AlertCode.RESTORE_FAILED: str(
        QT_TRANSLATE_NOOP("Alert", "翻转复位失败，该排可能仍处于翻转状态，需要人工检查")
    ),
    AlertCode.TRAY_FAILED: str(QT_TRANSLATE_NOOP("Alert", "退出滑台失败，请人工检查滑台位置")),
    AlertCode.VIDEO_DISCONNECTED: str(QT_TRANSLATE_NOOP("Alert", "视频断流，正在尝试重连")),
    AlertCode.VIDEO_RECONNECTED: str(QT_TRANSLATE_NOOP("Alert", "视频已重连")),
    AlertCode.VIDEO_QUALITY: str(QT_TRANSLATE_NOOP("Alert", "视频质量告警")),
    AlertCode.SEGMENT_INTERRUPTED: str(QT_TRANSLATE_NOOP("Alert", "录制段异常")),
    AlertCode.READ_FAILED: str(QT_TRANSLATE_NOOP("Alert", "读数失败，请检查该排后重试")),
    AlertCode.TEMPERATURE_EXCURSION: str(QT_TRANSLATE_NOOP("Alert", "温度超出允许范围")),
    AlertCode.TEMPERATURE_RECOVERED: str(QT_TRANSLATE_NOOP("Alert", "温度回到范围内")),
    AlertCode.ANALYSIS_TIMEOUT: str(QT_TRANSLATE_NOOP("Alert", "分析超时，继续等待结果")),
    AlertCode.ANALYSIS_FAILED: str(QT_TRANSLATE_NOOP("Alert", "检测未能完成，该排请进行人工复核")),
    AlertCode.ANALYSIS_CONTRACT: str(
        QT_TRANSLATE_NOOP("Alert", "检测未能完成，请检查检测条件后重试；如问题持续，请联系管理员")
    ),
    AlertCode.RESUME_REJECTED: str(
        QT_TRANSLATE_NOOP("Alert", "当前暂不满足恢复条件，请检查仪器状态后重试")
    ),
    AlertCode.WORKER_STUCK: str(QT_TRANSLATE_NOOP("Alert", "检测任务仍在处理中，请稍后查看状态")),
    AlertCode.STORAGE_FAILED: str(QT_TRANSLATE_NOOP("Alert", "数据保存失败，请检查磁盘空间后重试")),
    AlertCode.STORAGE_BUSY: str(QT_TRANSLATE_NOOP("Alert", "数据库被其他操作占用，正在等待写入")),
    AlertCode.DISK_LOW: str(
        QT_TRANSLATE_NOOP("Alert", "磁盘可用空间偏低（低于 500 MB），请尽快清理磁盘空间")
    ),
    AlertCode.INTERNAL_ERROR: str(
        QT_TRANSLATE_NOOP("Alert", "运行过程中发生异常，已记录日志，请尝试恢复或联系管理员")
    ),
}

_SANITIZED_ALERT_CODES: frozenset[AlertCode] = frozenset(
    {
        AlertCode.START_FAILED,
        AlertCode.STORAGE_FAILED,
        AlertCode.INTERNAL_ERROR,
        AlertCode.ANALYSIS_FAILED,
        AlertCode.ANALYSIS_CONTRACT,
        AlertCode.DISK_LOW,
    }
)

_DOOR_OPEN_TEXT = str(QT_TRANSLATE_NOOP("Alert", "舱门被打开，到时的排等舱门关闭后才读数"))
_DOOR_CLOSED_TEXT = str(QT_TRANSLATE_NOOP("Alert", "舱门已关闭"))


def describe_error(error: BaseException) -> str:
    """将任意异常转为面向用户的友好提示，绝不透传原始异常字符串或路径。"""
    from gelinspect.interfaces.storage import StorageBusyError, StorageError

    if isinstance(error, AuthError):
        return describe_auth_error(error)
    if isinstance(error, ServiceError):
        return describe_service_error(error)
    if isinstance(error, StorageBusyError):
        return describe_storage_busy()
    if isinstance(error, StorageError):
        return QCoreApplication.translate(
            "ServiceError", "数据访问失败，请稍后重试；如持续出现请联系管理员"
        )
    if isinstance(error, PermissionError):
        return QCoreApplication.translate(
            "ServiceError", "没有访问该文件或目录的权限，请检查后重试"
        )
    if isinstance(error, FileNotFoundError):
        return QCoreApplication.translate("ServiceError", "目标文件不存在或已被移动，请重新选择")
    if isinstance(error, OSError):
        return QCoreApplication.translate(
            "ServiceError", "文件读写失败，请检查磁盘空间与权限后重试"
        )
    return QCoreApplication.translate(
        "ServiceError", "操作未能完成，请稍后重试；如问题持续请联系管理员"
    )


def describe_alert(
    code: AlertCode,
    message: str,
    row_index: int | None,
    *,
    closed: bool,
    reason: str | None = None,
) -> str:
    """引擎告警的当前语言文字（故障与系统错误码绝不透传底层异常原文）。

    Args:
        code: 告警码。
        message: 引擎给出的完整说明（仅非脱敏告警使用）。
        row_index: 相关的排，没有时为 None。
        closed: 仅对舱门告警有意义：True 表示舱门已关闭的恢复通知。
        reason: 程序生成的脱敏原因，仅用于可安全展示的告警。

    Returns:
        用于横幅和提示的文字。
    """
    if code is AlertCode.DOOR_OPEN:
        source = _DOOR_CLOSED_TEXT if closed else _DOOR_OPEN_TEXT
    else:
        source = _ALERT_TEXTS.get(code, "")
    if not source:
        return QCoreApplication.translate("Alert", "系统产生一条运行提醒，请留意设备状态")
    text = QCoreApplication.translate("Alert", source)
    if code in _SANITIZED_ALERT_CODES:
        safe = reason or text
        return safe if row_index is None else f"Row{row_index:02d}: {safe}"
    if text == source:
        return message
    return text if row_index is None else f"Row{row_index:02d}: {text}"


_VIDEO_TEXTS: dict[VideoEventCode, str] = {
    VideoEventCode.BLACK_FRAME: str(QT_TRANSLATE_NOOP("Alert", "画面过暗（黑屏）")),
    VideoEventCode.OVEREXPOSED: str(QT_TRANSLATE_NOOP("Alert", "画面过曝")),
    VideoEventCode.FROZEN_FRAME: str(QT_TRANSLATE_NOOP("Alert", "画面长时间没有变化（卡帧）")),
    VideoEventCode.LOW_FPS: str(QT_TRANSLATE_NOOP("Alert", "视频帧率过低")),
    VideoEventCode.FRAMES_DROPPED: str(QT_TRANSLATE_NOOP("Alert", "视频源丢帧")),
    VideoEventCode.STREAM_STALLED: str(QT_TRANSLATE_NOOP("Alert", "很久没有收到新画面")),
    VideoEventCode.DISCONNECTED: str(QT_TRANSLATE_NOOP("Alert", "视频断流")),
    VideoEventCode.RECONNECTING: str(QT_TRANSLATE_NOOP("Alert", "正在重连视频")),
    VideoEventCode.RECONNECT_FAILED: str(QT_TRANSLATE_NOOP("Alert", "视频无法恢复")),
    VideoEventCode.PIN_OVERFLOW: str(QT_TRANSLATE_NOOP("Alert", "抓拍缓存溢出，抓拍帧可能丢失")),
    VideoEventCode.CONSUMER_ERROR: str(QT_TRANSLATE_NOOP("Alert", "视频处理异常，已记录日志")),
    VideoEventCode.CALLBACK_ERROR: str(QT_TRANSLATE_NOOP("Alert", "视频画面刷新异常，已记录日志")),
    VideoEventCode.RECORDING_DROPPED: str(QT_TRANSLATE_NOOP("Alert", "录制队列已满，丢弃了录制帧")),
    VideoEventCode.SEGMENT_INTERRUPTED: str(QT_TRANSLATE_NOOP("Alert", "录制段不完整")),
    VideoEventCode.STOP_TIMEOUT: str(QT_TRANSLATE_NOOP("Alert", "视频线程没有及时停止")),
    VideoEventCode.END_OF_STREAM: str(QT_TRANSLATE_NOOP("Alert", "视频流已结束")),
}

_SANITIZED_VIDEO_CODES: frozenset[VideoEventCode] = frozenset(
    {
        VideoEventCode.DISCONNECTED,
        VideoEventCode.CONSUMER_ERROR,
        VideoEventCode.CALLBACK_ERROR,
        VideoEventCode.RECONNECT_FAILED,
        VideoEventCode.END_OF_STREAM,
    }
)


def describe_video_event(code: VideoEventCode, message: str) -> str:
    """视频管线告警的当前语言文字（异常类事件绝不透传底层异常原文）。"""
    source = _VIDEO_TEXTS.get(code, "")
    if not source:
        return QCoreApplication.translate("Alert", "视频采集状态异常，请检查相机连接")
    text = QCoreApplication.translate("Alert", source)
    if code in _SANITIZED_VIDEO_CODES:
        return text
    return message if text == source else text
