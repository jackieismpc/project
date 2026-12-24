"""审计追踪展示格式化：隐藏原始输入输出与底层技术字段，生成用户友好的操作说明。

数据库内保留原始审计内容以维持哈希链完整；本模块仅在界面展示与导出时做纯文本清洗，
不修改已入库记录。
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime

from gelinspect.domain.entities import AuditEvent
from gelinspect.domain.enums import AuditAction, ExperimentType, PermissionGroup, Role
from gelinspect.domain.permissions import Permission
from gelinspect.domain.state_machine import ExperimentEvent, ExperimentState
from gelinspect.interfaces.storage import ChainFailure
from gelinspect.services.auth import AuthErrorCode
from gelinspect.services.errors import ServiceErrorCode
from gelinspect.services.media_service import ImageWarning
from gelinspect.services.reporting.verify import VerifyFailure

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
    AuditAction.EXPERIMENT_EDITED: "编辑实验数据",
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
    AuditAction.AUDIT_CHAIN_REBUILT: "重建审计链",
    AuditAction.KEY_PROTECTION_CHANGED: "密钥保护",
    AuditAction.INTEGRITY_CHECKED: "程序校验",
}
"""审计事件类型的用户友好中文名称。"""

_STATE_NAMES: dict[str, str] = {
    ExperimentState.DRAFT.value: "草稿",
    ExperimentState.REAGENT_CHECK.value: "试剂校验中",
    ExperimentState.REAGENT_LOCKED.value: "试剂已锁定",
    ExperimentState.READY.value: "就绪",
    ExperimentState.INCUBATING.value: "孵育中",
    ExperimentState.READING.value: "读数中",
    ExperimentState.ANALYZING.value: "分析中",
    "running": "进行中",
    ExperimentState.PENDING_REVIEW.value: "待复核",
    ExperimentState.COMPLETED.value: "已完成",
    ExperimentState.SIGNED.value: "已签署",
    ExperimentState.STOPPED.value: "已停止",
    "aborted": "已停止",
    ExperimentState.FAULTED.value: "异常",
    "fault": "异常",
}

_EVENT_TRIGGER_NAMES: dict[str, str] = {
    ExperimentEvent.SUBMIT_FOR_REAGENT_CHECK.value: "提交试剂校验",
    ExperimentEvent.REAGENT_CHECK_PASSED.value: "试剂校验通过",
    ExperimentEvent.REAGENT_CHECK_FAILED.value: "试剂校验未通过",
    ExperimentEvent.RETRY_REAGENT_CHECK.value: "重新校验试剂",
    ExperimentEvent.EDIT.value: "退回编辑",
    ExperimentEvent.START.value: "启动试验",
    ExperimentEvent.ROW_DUE.value: "孵育到时",
    ExperimentEvent.ROW_CAPTURED.value: "读数抓帧",
    ExperimentEvent.ROW_ANALYZED.value: "分析完成",
    ExperimentEvent.ALL_ANALYZED_CLEAN.value: "全部完成",
    ExperimentEvent.ALL_ANALYZED_NEEDS_REVIEW.value: "待人工复核",
    ExperimentEvent.REVIEW_COMPLETED.value: "复核完成",
    ExperimentEvent.REOPEN_REVIEW.value: "重开复核",
    ExperimentEvent.SIGN.value: "签署",
    ExperimentEvent.UNSIGN.value: "取消签署",
    ExperimentEvent.STOP.value: "人工停止",
    ExperimentEvent.FAULT.value: "异常",
    ExperimentEvent.RESUME_INCUBATION.value: "恢复孵育",
    ExperimentEvent.RESUME_READING.value: "恢复读数",
    ExperimentEvent.RESUME_ANALYSIS.value: "恢复分析",
}

_EXPERIMENT_TYPE_NAMES: dict[str, str] = {
    ExperimentType.SENSITIVITY_CONFIRMATION.value: "灵敏度复核",
    ExperimentType.INTERFERENCE.value: "干扰试验",
    ExperimentType.SEMI_QUANTITATIVE.value: "半定量试验",
    ExperimentType.LIMIT.value: "限度试验",
    ExperimentType.GENERAL.value: "通用检测",
}

_REAGENT_OUTCOMES: dict[str, str] = {
    "valid": "通过",
    "expired": "已过期",
    "not_registered": "未备案",
    "expiry_unknown": "有效期未知",
    "kind_mismatch": "试剂种类不符",
    "unreadable": "无法识别",
    "registry_unavailable": "备案清单不可用",
    "not_configured": "未配置校验服务",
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
    Permission.AUDIT_REBUILD.value: "重建审计链",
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

_PERMISSION_GROUP_NAMES: dict[str, str] = {
    PermissionGroup.VIEW.value: "查看记录",
    PermissionGroup.EXPERIMENT.value: "实验与结果处理",
    PermissionGroup.TEMPLATE.value: "模板管理",
    PermissionGroup.OUTPUT.value: "打印与导出",
    PermissionGroup.AUDIT.value: "审计查询",
    PermissionGroup.MAINTENANCE.value: "仪器与维护",
}

_ROLE_NAMES: dict[str, str] = {
    Role.ADMIN.value: "管理员",
    Role.USER.value: "普通用户",
    Role.DEVELOPER.value: "管理身份",
}

_CHAIN_FAILURE_NAMES: dict[str, str] = {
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

_QUERY_FILTER_NAMES: dict[str, str] = {
    "experiment_type": "试验类型",
    "start": "开始时间",
    "end": "结束时间",
    "batch_no": "批号",
    "sample_batch": "样品批号",
    "lal_batch": "鲎试剂批号",
    "water_batch": "检查用水批号",
    "endotoxin_batch": "内毒素批号",
    "state": "状态",
    "operator": "操作人",
    "max_created_at": "截止时间",
}

_TIME_FILTER_KEYS: frozenset[str] = frozenset({"start", "end", "max_created_at"})

_SETTING_NAMES: dict[str, str] = {
    "instrument_no": "仪器编号",
    "incubation_minutes": "孵育时间（分钟）",
    "temperature_target_c": "目标温度（℃）",
    "temperature_tolerance_c": "允许偏差（℃）",
    "temperature_hold_s": "越限告警持续时间（秒）",
    "video_input": "视频输入",
    "video_path": "视频路径",
    "retention_days": "数据保留天数",
    "copyright_holder": "版权方名称",
    "encrypt_exports": "导出加密",
    "camera_exposure_auto": "曝光模式",
    "camera_exposure_us": "曝光时间（µs）",
    "idle_lock_minutes": "自动锁屏时间（分钟）",
    "max_login_attempts": "密码错误最大尝试次数",
    "password_expiry_days": "密码有效期（天）",
    "profile": "运行模式",
    "config_path": "配置文件",
    "data_dir": "数据目录",
}

_SETTING_VALUE_NAMES: dict[str, str] = {
    "production": "生产模式",
    "simulation": "模拟模式",
    "custom": "自定义模式",
    "config": "沿用配置文件",
    "file": "视频文件",
    "images": "图片文件夹",
    "off": "手动",
    "once": "单次自动",
    "continuous": "连续自动",
}

_OUTCOME_NAMES: dict[str, str] = {
    "success": "成功",
    "ok": "成功",
    "failed": "失败",
    "denied": "拒绝",
    "成功": "成功",
    "失败": "失败",
    "拒绝": "拒绝",
}

_REASON_NAMES: dict[str, str] = {
    AuthErrorCode.INVALID_CREDENTIALS.value: "用户名或密码错误",
    AuthErrorCode.LOCKED.value: "账号暂时锁定",
    AuthErrorCode.SIGNING_LOCKED.value: "签署功能暂时锁定",
    AuthErrorCode.PERMANENTLY_LOCKED.value: "账号已永久锁定",
    AuthErrorCode.DISABLED.value: "账号已停用",
    AuthErrorCode.NOT_LOGGED_IN.value: "未登录",
    AuthErrorCode.SESSION_INVALID.value: "会话已失效",
    AuthErrorCode.SCREEN_LOCKED.value: "屏幕已锁定",
    AuthErrorCode.MUST_CHANGE_PASSWORD.value: "须先修改初始密码",
    AuthErrorCode.DENIED.value: "当前角色无此权限",
    AuthErrorCode.STORAGE_BUSY.value: "数据库正忙",
    ServiceErrorCode.EXPERIMENT_NOT_FOUND.value: "实验不存在",
    ServiceErrorCode.MEDIA_MISSING.value: "媒体文件缺失",
    ServiceErrorCode.MEDIA_TAMPERED.value: "媒体文件校验不通过",
    ServiceErrorCode.REPORT_NOT_FOUND.value: "报告不存在",
    ServiceErrorCode.REPORT_FILE_MISSING.value: "报告文件缺失",
    ServiceErrorCode.REPORT_HASH_MISMATCH.value: "报告文件哈希不匹配",
    ServiceErrorCode.EXPORT_EMPTY.value: "没有可导出的数据",
    ServiceErrorCode.EXPORT_FAILED.value: "导出失败",
    ServiceErrorCode.DISK_SPACE_LOW.value: "磁盘空间不足",
    ServiceErrorCode.AUDIT_QUERY_INVALID.value: "查询时间范围无效",
    ServiceErrorCode.INVALID_INPUT.value: "输入参数无效",
    "PermissionDeniedError": "当前角色无此权限",
    "AuthError": "身份认证或权限校验未通过",
    "StorageBusyError": "数据库正忙",
    "StorageError": "数据访问失败",
    "ServiceError": "业务校验未通过",
    "FileNotFoundError": "文件不存在",
    "PermissionError": "无文件访问权限",
    "OSError": "文件读写失败",
    "ValueError": "参数格式有误",
    "RuntimeError": "系统运行异常",
}

_VERIFY_FAILURE_NAMES: dict[str, str] = {
    VerifyFailure.FILE_MISSING.value: "报告文件不存在",
    VerifyFailure.FILE_HASH_MISMATCH.value: "文件哈希与记录不一致",
    VerifyFailure.UNREADABLE.value: "PDF 无法解析",
    VerifyFailure.NOT_SIGNED.value: "文件没有数字签名",
    VerifyFailure.MULTIPLE_SIGNATURES.value: "包含多个签名",
    VerifyFailure.CONTENT_MODIFIED.value: "文件内容被修改",
    VerifyFailure.SIGNATURE_INVALID.value: "签名无效",
    VerifyFailure.NOT_ENTIRE_FILE.value: "签名未覆盖整个文件",
    VerifyFailure.UNTRUSTED_CERTIFICATE.value: "签名证书不受本机信任",
    VerifyFailure.NO_LOCAL_CERTIFICATE.value: "本机尚无签名证书",
    VerifyFailure.REVOKED.value: "该报告已取消签署",
}

_IMPORTED_STATUS_NAMES: dict[str, str] = {
    "valid": "有效",
    "invalid": "无效",
    "external": "外部签名",
    "unsigned": "未签名",
    "corrupt": "文件损坏",
    "unknown": "未知",
}

_GEL_STATE_NAMES: dict[str, str] = {
    "fully_gelled": "完全凝固",
    "partially_gelled": "部分凝固",
    "not_gelled": "未凝固",
}

_INTERPRETATION_NAMES: dict[str, str] = {
    "positive": "阳性",
    "negative": "阴性",
    "pending_review": "待复核",
}

_TUBE_STATUS_NAMES: dict[str, str] = {
    "ok": "正常",
    "gel_missing": "凝胶缺失",
    "tube_not_found": "未找到试管",
    "low_quality": "图像质量不足",
    "failed": "分析失败",
}

_IMAGE_WARNING_NAMES: dict[str, str] = {
    ImageWarning.HASH_MISMATCH.value: "图像哈希不匹配",
    ImageWarning.FILE_MISSING.value: "图像文件缺失",
    ImageWarning.NO_MASKS.value: "缺少掩码",
    ImageWarning.CROP_UNRESOLVED.value: "裁剪路径失效",
}

_INTEGRITY_STATUS_NAMES: dict[str, str] = {
    "ok": "通过",
    "skipped": "已跳过",
    "missing_manifest": "缺少校验清单",
    "bad_signature": "清单签名无效",
    "mismatch": "文件校验不匹配",
}

_LANGUAGE_NAMES: dict[str, str] = {
    "zh_CN": "简体中文",
    "zh_TW": "繁體中文",
    "en": "English",
}

_RAW_INPUT_RE = re.compile(r"[；;]\s*原始输入=.*?(?=(?:，流程锁定|$))")
_SHA256_PAREN_RE = re.compile(r"（\s*SHA-256[^）]*）")
_SHA256_INLINE_RE = re.compile(r"[，,；;]?\s*(?:文件\s*)?SHA-256[：:=\s]*[0-9a-fA-F]+")
_CONTENT_DIGEST_RE = re.compile(r"[，,；;]?\s*内容摘要\s+[0-9a-fA-F]+")
_CERT_FP_RE = re.compile(r"[，,；;]?\s*证书指纹\s+[0-9a-fA-F]+")
_BRACKET_ID_RE = re.compile(r"［[^］]+］")
_STATE_WORD_RE = re.compile(r"\b(" + "|".join(_STATE_NAMES) + r")\b")
_REAGENT_OUTCOME_RE = re.compile(r"(?<=：)(" + "|".join(_REAGENT_OUTCOMES) + r")(?=[（(，,。]|$)")
_PERM_DENIED_RE = re.compile(r"^拒绝\s+([a-z_]+)(?=[：:]|$)")
_EXP_QUERY_RE = re.compile(
    r"^结果=(?P<outcome>[^，,]+)[，,]\s*筛选=(?P<filters>\{.*\})"
    r"[，,]\s*偏移=\d+[，,]\s*页大小=\d+(?P<tail>.*)$"
)
_EXP_QUERY_COUNT_RE = re.compile(r"[，,]\s*返回=(\d+)")
_EXP_QUERY_REASON_RE = re.compile(r"[，,]\s*原因=([^，,]+)")
_PAREN_CODE_RE = re.compile(r"\s*[（(]([A-Za-z_][A-Za-z0-9_]*)[）)]")
_USER_DELETE_ID_RE = re.compile(r"^(删除用户\s+\S+?)\s*[（(][A-Za-z0-9_-]+[）)]$")
_PERM_GROUP_LIST_RE = re.compile(r"\[(?:\s*'[^']*'\s*(?:,\s*'[^']*'\s*)*)?\]")
_SETTING_KEY_RE = re.compile(r"\b(" + "|".join(_SETTING_NAMES) + r")\b")
_OUTCOME_KV_RE = re.compile(r"(结果|result)=(success|ok|failed|denied)\b")
_REASON_KV_RE = re.compile(r"原因=([A-Za-z0-9_]+)")
_WARNING_KV_RE = re.compile(r"提示=([A-Za-z0-9_,]+)")
_ISO_Z_MINUTE_RE = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)Z\b")
_HEX32_REV_RE = re.compile(r"\b[0-9a-fA-F]{32}\(v(\d+)\)")
_ALERT_PREFIX_RE = re.compile(r"^(?:\[[a-z0-9_]+\]\s*)+")


def audit_action_text(action: AuditAction) -> str:
    """返回审计事件类型的简体中文名称。"""
    return AUDIT_ACTION_NAMES.get(action, action.value)


def _format_iso_local(raw: str) -> str:
    """将 ISO 8601（含 UTC/Z）时间字符串转为本地时区 ``YYYY-MM-DD HH:MM``。"""
    candidate = raw.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def _translate_reason(raw: str) -> str:
    """将底层错误码或异常类名转换为中文说明。"""
    key = raw.strip()
    if key in _REASON_NAMES:
        return _REASON_NAMES[key]
    if key.endswith(("Error", "Exception")):
        return "系统异常"
    return key


def _format_filter_entry(key: str, value: object) -> str:
    label = _QUERY_FILTER_NAMES.get(key, key)
    if key in _TIME_FILTER_KEYS:
        val_text = _format_iso_local(str(value))
    elif key == "experiment_type":
        val_text = _EXPERIMENT_TYPE_NAMES.get(str(value), str(value))
    elif key == "state":
        val_text = _STATE_NAMES.get(str(value), str(value))
    else:
        val_text = str(value)
    return f"{label}：{val_text}"


def _format_experiment_queried(text: str) -> str:
    match = _EXP_QUERY_RE.match(text)
    if match is None:
        return text
    outcome = _OUTCOME_NAMES.get(match.group("outcome").strip(), match.group("outcome").strip())
    filters_raw = match.group("filters")
    tail = match.group("tail")

    filter_text = "无筛选条件"
    try:
        parsed = ast.literal_eval(filters_raw)
    except (SyntaxError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        if parsed:
            filter_text = "，".join(_format_filter_entry(str(k), v) for k, v in parsed.items())
    else:
        filter_text = "已设置筛选条件"

    parts = [f"查询实验记录：{outcome}"]
    count_match = _EXP_QUERY_COUNT_RE.search(tail)
    if count_match is not None:
        parts.append(f"返回 {count_match.group(1)} 条")
    reason_match = _EXP_QUERY_REASON_RE.search(tail)
    if reason_match is not None:
        parts.append(f"原因：{_translate_reason(reason_match.group(1))}")
    return f"{'，'.join(parts)}（{filter_text}）"


def _format_audit_viewed(text: str) -> str:
    text = _ISO_Z_MINUTE_RE.sub(lambda m: _format_iso_local(m.group(0)), text)
    text = text.replace("起=", "开始时间=").replace("止=", "结束时间=")
    return text


def _format_audit_verified(text: str) -> str:
    return _PAREN_CODE_RE.sub(
        lambda m: f"（{_CHAIN_FAILURE_NAMES.get(m.group(1), m.group(1))}）",
        text,
    )


def _format_audit_rebuilt(text: str) -> str:
    text = _PAREN_CODE_RE.sub(
        lambda m: f"（{_CHAIN_FAILURE_NAMES.get(m.group(1), m.group(1))}）",
        text,
    )
    for code, label in _CHAIN_FAILURE_NAMES.items():
        text = re.sub(rf"\b{re.escape(code)}\b", label, text)
    return text


def _format_permission_group_list(raw_list: str) -> str:
    try:
        items = ast.literal_eval(raw_list)
    except (SyntaxError, ValueError):
        return raw_list
    if not isinstance(items, list):
        return raw_list
    if not items:
        return "无"
    return "、".join(_PERMISSION_GROUP_NAMES.get(str(item), str(item)) for item in items)


def _format_user_changed(text: str) -> str:
    text = _USER_DELETE_ID_RE.sub(r"\1", text)
    text = _PAREN_CODE_RE.sub(
        lambda m: f"（{_ROLE_NAMES[m.group(1)]}）" if m.group(1) in _ROLE_NAMES else m.group(0),
        text,
    )
    text = _PERM_GROUP_LIST_RE.sub(lambda m: _format_permission_group_list(m.group(0)), text)
    return text


def _format_settings_changed(text: str) -> str:
    text = _SETTING_KEY_RE.sub(lambda m: _SETTING_NAMES[m.group(1)], text)
    for raw_val, label in _SETTING_VALUE_NAMES.items():
        text = re.sub(rf"(?<=[=：\s]){re.escape(raw_val)}(?=[；;，,\s]|$)", label, text)
    return text


def _format_tube_terms(text: str) -> str:
    for mapping in (_TUBE_STATUS_NAMES, _GEL_STATE_NAMES, _INTERPRETATION_NAMES):
        pattern = re.compile(r"\b(" + "|".join(mapping) + r")\b")

        def _replace(match: re.Match[str], mp: dict[str, str] = mapping) -> str:
            return mp[match.group(1)]

        text = pattern.sub(_replace, text)
    return text


def _format_report_verified(text: str) -> str:
    text = re.sub(
        r"；状态\s+([a-z_]+)",
        lambda m: f"；状态 {_IMPORTED_STATUS_NAMES.get(m.group(1), m.group(1))}",
        text,
    )
    text = re.sub(r"；报告\s+(?:[0-9a-fA-F]{32}|-)(?=；|$)", "", text)
    for code, label in _VERIFY_FAILURE_NAMES.items():
        text = re.sub(rf"\b{re.escape(code)}\b", label, text)
    return text


def _format_experiment_signed(text: str) -> str:
    text = re.sub(r"；前版\s+(?:[0-9a-fA-F]{32}|-)(?=；|$)", "", text)
    text = re.sub(
        r"语言\s+(zh_CN|zh_TW|en)\b",
        lambda m: f"语言 {_LANGUAGE_NAMES.get(m.group(1), m.group(1))}",
        text,
    )
    text = _CERT_FP_RE.sub("", text)
    text = _CONTENT_DIGEST_RE.sub("", text)
    return text


def _format_common_outcomes_and_reasons(text: str) -> str:
    text = _OUTCOME_KV_RE.sub(lambda m: f"结果={_OUTCOME_NAMES[m.group(2)]}", text)
    text = _WARNING_KV_RE.sub(
        lambda m: (
            "提示="
            + "、".join(_IMAGE_WARNING_NAMES.get(part, part) for part in m.group(1).split(","))
        ),
        text,
    )
    text = _REASON_KV_RE.sub(lambda m: f"原因={_translate_reason(m.group(1))}", text)
    return text


def format_audit_detail(event: AuditEvent) -> str:
    """将审计原始记录清洗为用户可读的操作说明。

    隐藏原始扫码/JSON 输入、哈希摘要、内部 ID、底层英文状态/权限键与 ISO UTC 时间戳。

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
    text = _CONTENT_DIGEST_RE.sub("", text)
    text = _BRACKET_ID_RE.sub("", text)

    # 3. 特定事件类型的结构化中文格式化
    if event.action is AuditAction.EXPERIMENT_QUERIED:
        return _format_experiment_queried(text).strip()
    if event.action is AuditAction.AUDIT_VIEWED:
        return _format_audit_viewed(text).strip()
    if event.action is AuditAction.AUDIT_VERIFIED:
        return _format_audit_verified(text).strip()
    if event.action is AuditAction.AUDIT_CHAIN_REBUILT:
        return _format_audit_rebuilt(text).strip()
    if event.action is AuditAction.USER_CHANGED:
        return _format_user_changed(text).strip()
    if event.action is AuditAction.SETTINGS_CHANGED:
        return _format_settings_changed(text).strip()

    # 4. 试剂校验方式与结果口语化
    if text.startswith("manual校验"):
        text = "手动校验" + text[len("manual校验") :]
    elif text.startswith("scan校验"):
        text = "扫码校验" + text[len("scan校验") :]
    text = _REAGENT_OUTCOME_RE.sub(lambda m: _REAGENT_OUTCOMES[m.group(1)], text)

    # 5. 电子签名上传/手绘方式中文友好化
    text = text.replace("方式：upload", "方式：上传图片").replace("方式：draw", "方式：手绘签名")

    # 6. 权限拒绝英文权限键转中文
    if event.action is AuditAction.PERMISSION_DENIED:
        text = _PERM_DENIED_RE.sub(
            lambda m: f"无权执行“{_PERMISSION_NAMES.get(m.group(1), m.group(1))}”",
            text,
        )

    # 7. 实验状态流转中的英文状态值与触发器转中文
    if event.action in {
        AuditAction.EXPERIMENT_STATE_CHANGED,
        AuditAction.REAGENT_CHECKED,
        AuditAction.TUBE_REVIEWED,
        AuditAction.EXPERIMENT_SIGNED,
        AuditAction.EXPERIMENT_UNSIGNED,
    }:
        text = _PAREN_CODE_RE.sub(
            lambda m: (
                f"（{_EVENT_TRIGGER_NAMES[m.group(1)]}）"
                if m.group(1) in _EVENT_TRIGGER_NAMES
                else m.group(0)
            ),
            text,
        )
        text = _STATE_WORD_RE.sub(lambda m: _STATE_NAMES[m.group(1)], text)

    if event.action is AuditAction.EXPERIMENT_SIGNED:
        text = _format_experiment_signed(text)
    elif event.action is AuditAction.EXPERIMENT_UNSIGNED:
        text = _HEX32_REV_RE.sub(r"第 \1 版", text)
    elif event.action is AuditAction.TUBE_REVIEWED:
        text = _format_tube_terms(text)
    elif event.action is AuditAction.ROW_ANALYZED:
        text = _format_tube_terms(text).replace("score=", "置信度=")
    elif event.action in {AuditAction.ENGINE_ALERT, AuditAction.ANALYSIS_TIMEOUT}:
        text = _ALERT_PREFIX_RE.sub("", text)
    elif event.action is AuditAction.REPORT_PRINTED:
        text = text.replace("（已签署）", "（已签署）")
    elif event.action is AuditAction.REPORT_VERIFIED:
        text = _format_report_verified(text)
    elif event.action is AuditAction.INTEGRITY_CHECKED:
        text = _PAREN_CODE_RE.sub(
            lambda m: (
                f"（{_INTEGRITY_STATUS_NAMES[m.group(1)]}）"
                if m.group(1) in _INTEGRITY_STATUS_NAMES
                else m.group(0)
            ),
            text,
        )

    # 8. 通用结果/告警/错误码清洗（查看实验、查看录像、查看图像、导出诊断包/数据等）
    text = _format_common_outcomes_and_reasons(text)
    text = re.sub(r"（([^）]*?)[，,]\s*）", r"（\1）", text)
    text = re.sub(r"\s*[，,]\s*$", "", text)

    return text.strip()
