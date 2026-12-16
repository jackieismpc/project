"""审计追踪展示格式化：隐藏原始输入输出与底层技术字段，生成用户友好的操作说明。

数据库内保留原始审计内容以维持哈希链完整；本模块仅在界面展示与导出时做纯文本清洗，
不修改已入库记录。
"""

from __future__ import annotations

import re

from gelinspect.domain.entities import AuditEvent
from gelinspect.domain.enums import AuditAction
from gelinspect.domain.permissions import Permission

AUDIT_ACTION_NAMES: dict[AuditAction, str] = {
    AuditAction.LOGIN: "登录",
    AuditAction.LOGOUT: "退出登录",
    AuditAction.LOGIN_FAILED: "登录失败",
    AuditAction.PASSWORD_CHANGED: "修改密码",
    AuditAction.SCREEN_LOCKED: "锁定屏幕",
    AuditAction.SCREEN_UNLOCKED: "解锁屏幕",
    AuditAction.PERMISSION_DENIED: "权限拒绝",
    AuditAction.USER_CHANGED: "用户与权限",
    AuditAction.USER_SIGNATURE_CHANGED: "电子签名",
    AuditAction.SETTINGS_CHANGED: "系统设置",
    AuditAction.TEMPLATE_CHANGED: "模板管理",
    AuditAction.REAGENT_CHECKED: "试剂校验",
    AuditAction.REAGENT_ATTENTION_DISMISSED: "试剂提醒",
    AuditAction.CONSUMABLE_CHANGED: "耗材管理",
    AuditAction.EXPERIMENT_CREATED: "新建实验",
    AuditAction.EXPERIMENT_STATE_CHANGED: "实验状态",
    AuditAction.EXPERIMENT_QUERIED: "查询实验",
    AuditAction.EXPERIMENT_VIEWED: "查看实验",
    AuditAction.IMAGE_ACCESSED: "查看图像",
    AuditAction.ROW_ANALYZED: "自动分析",
    AuditAction.ANALYSIS_TIMEOUT: "分析超时",
    AuditAction.ENGINE_ALERT: "运行告警",
    AuditAction.TUBE_REVIEWED: "人工复核",
    AuditAction.CONCLUSION_RECORDED: "实验结论",
    AuditAction.EXPERIMENT_SIGNED: "实验签署",
    AuditAction.EXPERIMENT_UNSIGNED: "取消签署",
    AuditAction.REPORT_EXPORTED: "导出报告",
    AuditAction.REPORT_SIGNED: "报告签署",
    AuditAction.REPORT_VERIFIED: "报告验签",
    AuditAction.REPORT_PRINTED: "打印报告",
    AuditAction.DATA_EXPORTED: "导出数据",
    AuditAction.VIDEO_ACCESSED: "查看录像",
    AuditAction.AUDIT_VIEWED: "审计查询",
    AuditAction.AUDIT_VERIFIED: "完整性校验",
    AuditAction.LIMITS_CHANGED: "修改限值",
    AuditAction.AUDIT_CHAIN_KEYED: "审计密钥",
    AuditAction.KEY_PROTECTION_CHANGED: "密钥保护",
    AuditAction.INTEGRITY_CHECKED: "程序校验",
}
"""审计事件类型的用户友好中文名称。"""

_STATE_NAMES: dict[str, str] = {
    "draft": "草稿",
    "reagent_check": "试剂校验中",
    "reagent_locked": "试剂已锁定",
    "ready": "就绪",
    "incubating": "孵育中",
    "reading": "读数中",
    "analyzing": "分析中",
    "running": "进行中",
    "pending_review": "待复核",
    "completed": "已完成",
    "signed": "已签署",
    "stopped": "已停止",
    "aborted": "已停止",
    "faulted": "异常",
    "fault": "异常",
}

_REAGENT_OUTCOMES: dict[str, str] = {
    "valid": "通过",
    "expired": "已过期",
    "not_registered": "未备案",
    "expiry_unknown": "有效期未知",
    "unreadable": "无法识别",
}

_PERMISSION_NAMES: dict[str, str] = {
    Permission.COMPANY_CONFIGURE.value: "公司配置",
    Permission.SETTINGS_VIEW.value: "查看设置",
    Permission.REAGENT_VIEW.value: "查看试剂",
    Permission.REPORT_PRINT.value: "打印报告",
    Permission.AUDIT_EXPORT.value: "导出审计",
    Permission.DIAGNOSTICS_EXPORT.value: "导出诊断包",
    Permission.USER_MANAGE.value: "用户管理",
    Permission.INSTRUMENT_CONFIGURE.value: "仪器设置",
    Permission.AUDIT_VIEW.value: "查看审计追踪",
    Permission.TEMPLATE_VIEW.value: "查看模板",
    Permission.TEMPLATE_MANAGE.value: "模板管理",
    Permission.REAGENT_MANAGE.value: "试剂管理",
    Permission.EXPERIMENT_VIEW.value: "查看实验",
    Permission.EXPERIMENT_CREATE.value: "新建实验",
    Permission.EXPERIMENT_RUN.value: "运行实验",
    Permission.EXPERIMENT_STOP.value: "停止实验",
    Permission.RESULT_REVIEW.value: "人工复核",
    Permission.EXPERIMENT_SIGN.value: "签署实验",
    Permission.REPORT_VIEW.value: "查看报告",
    Permission.DATA_EXPORT.value: "导出数据",
}

_RAW_INPUT_RE = re.compile(r"[；;]\s*原始输入=.*?(?=(?:，流程锁定|$))")
_SHA256_PAREN_RE = re.compile(r"（\s*SHA-256[^）]*）")
_SHA256_INLINE_RE = re.compile(r"[，,]\s*SHA-256[：:\s]*[0-9a-fA-F]+")
_BRACKET_ID_RE = re.compile(r"［[^］]+］")
_STATE_WORD_RE = re.compile(r"\b(" + "|".join(_STATE_NAMES) + r")\b")
_REAGENT_OUTCOME_RE = re.compile(r"(?<=：)(" + "|".join(_REAGENT_OUTCOMES) + r")(?=[（(，,。]|$)")
_PERM_DENIED_RE = re.compile(r"^拒绝\s+([a-z_]+)(?=[：:]|$)")


def audit_action_text(action: AuditAction) -> str:
    """返回审计事件类型的简体中文名称。"""
    return AUDIT_ACTION_NAMES.get(action, action.value)


def format_audit_detail(event: AuditEvent) -> str:
    """将审计原始记录清洗为用户可读的操作说明。

    隐藏原始扫码/JSON 输入、哈希摘要、内部 ID 与底层英文状态/权限键。

    Args:
        event: 审计事件。

    Returns:
        面向用户的操作说明文本。
    """
    text = event.detail.strip()
    if not text:
        return audit_action_text(event.action)

    # 1. 隐藏原始输入载荷（保留末尾的“，流程锁定”业务提示）
    text = _RAW_INPUT_RE.sub("", text)

    # 2. 隐藏 SHA-256 摘要与内部模板/记录标识括号
    text = _SHA256_PAREN_RE.sub("", text)
    text = _SHA256_INLINE_RE.sub("", text)
    text = _BRACKET_ID_RE.sub("", text)

    # 3. 试剂校验方式与结果口语化
    if text.startswith("manual校验"):
        text = "手动校验" + text[len("manual校验") :]
    elif text.startswith("scan校验"):
        text = "扫码校验" + text[len("scan校验") :]
    text = _REAGENT_OUTCOME_RE.sub(lambda m: _REAGENT_OUTCOMES[m.group(1)], text)

    # 4. 电子签名上传/手绘方式中文友好化
    text = text.replace("方式：upload", "方式：上传图片").replace("方式：draw", "方式：手绘签名")

    # 5. 权限拒绝英文权限键转中文
    if event.action is AuditAction.PERMISSION_DENIED:
        text = _PERM_DENIED_RE.sub(
            lambda m: f"无权执行「{_PERMISSION_NAMES.get(m.group(1), m.group(1))}」",
            text,
        )

    # 6. 实验状态流转中的英文状态值转中文
    if event.action in {
        AuditAction.EXPERIMENT_STATE_CHANGED,
        AuditAction.REAGENT_CHECKED,
        AuditAction.TUBE_REVIEWED,
        AuditAction.EXPERIMENT_SIGNED,
        AuditAction.EXPERIMENT_UNSIGNED,
    }:
        text = _STATE_WORD_RE.sub(lambda m: _STATE_NAMES[m.group(1)], text)

    return text.strip()
