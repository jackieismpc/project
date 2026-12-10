"""报告里的全部固定文字（简体中文原文）。

每个键对应一条原文，用 ``QT_TRANSLATE_NOOP("Report", …)`` 标记，让
``scripts/update_translations.py`` 能收集；英文译文在 ``translations/gelinspect_en.ts``，
测试保证每个键都有英文。使用时调用 :meth:`ReportTexts.s`。
"""

from __future__ import annotations

from enum import StrEnum

from PySide6.QtCore import QT_TRANSLATE_NOOP


class S(StrEnum):
    """报告文字的键。"""

    TITLE = "title"
    FILE_NAME = "file_name"
    INSTRUMENT_NO = "instrument_no"
    TEST_DATE = "test_date"
    TEMPERATURE_RANGE = "temperature_range"
    OPERATOR = "operator"
    SIGNED_BY_DATE = "signed_by_date"
    UNSIGNED = "unsigned"
    EXPERIMENT_TYPE = "experiment_type"
    SENSITIVITY = "sensitivity"
    LAL_BATCH = "lal_batch"
    ENDOTOXIN_BATCH = "endotoxin_batch"
    WATER_BATCH = "water_batch"
    SAMPLE_BATCH = "sample_batch"
    MVD = "mvd"
    ENDOTOXIN_LIMIT = "endotoxin_limit"
    COL_TUBE = "col_tube"
    COL_SAMPLE = "col_sample"
    COL_SERIAL = "col_serial"
    COL_DILUTION = "col_dilution"
    COL_SPIKED = "col_spiked"
    COL_RESULT = "col_result"
    POSITIVE = "positive"
    NEGATIVE = "negative"
    PENDING = "pending"
    NO_RESULT = "no_result"
    REVIEWED = "reviewed"
    PENDING_SUFFIX = "pending_suffix"
    LABELED_LAMBDA = "labeled_lambda"
    IMAGES_TITLE = "images_title"
    ROW_N = "row_n"
    BEFORE = "before"
    AFTER = "after"
    NO_IMAGE = "no_image"
    FOOT_SIGNED = "foot_signed"
    FOOT_UNSIGNED = "foot_unsigned"
    FOOT_COPYRIGHT = "foot_copyright"
    FOOT_DIGEST = "foot_digest"
    FOOT_PAGE = "foot_page"
    META_TITLE = "meta_title"
    META_SUBJECT = "meta_subject"
    SIGN_REASON = "sign_reason"
    HOLDER_PLACEHOLDER = "holder_placeholder"
    CLIENT_COMPANY = "client_company"
    SIG_BLOCK_TITLE = "sig_block_title"
    SIG_OPERATOR = "sig_operator"
    SIG_SIGNER = "sig_signer"


SOURCES: dict[S, str] = {
    S.TITLE: str(QT_TRANSLATE_NOOP("Report", "自动凝胶检测报告")),
    S.FILE_NAME: str(QT_TRANSLATE_NOOP("Report", "文件名（试验编号）")),
    S.INSTRUMENT_NO: str(QT_TRANSLATE_NOOP("Report", "仪器编号")),
    S.TEST_DATE: str(QT_TRANSLATE_NOOP("Report", "检测日期")),
    S.TEMPERATURE_RANGE: str(QT_TRANSLATE_NOOP("Report", "温度范围")),
    S.OPERATOR: str(QT_TRANSLATE_NOOP("Report", "操作人")),
    S.SIGNED_BY_DATE: str(QT_TRANSLATE_NOOP("Report", "签署人 / 日期")),
    S.UNSIGNED: str(QT_TRANSLATE_NOOP("Report", "未签署")),
    S.EXPERIMENT_TYPE: str(QT_TRANSLATE_NOOP("Report", "试验类型")),
    S.SENSITIVITY: str(QT_TRANSLATE_NOOP("Report", "鲎试剂灵敏度")),
    S.LAL_BATCH: str(QT_TRANSLATE_NOOP("Report", "鲎试剂批号")),
    S.ENDOTOXIN_BATCH: str(QT_TRANSLATE_NOOP("Report", "内毒素批号")),
    S.WATER_BATCH: str(QT_TRANSLATE_NOOP("Report", "检测用水批号")),
    S.SAMPLE_BATCH: str(QT_TRANSLATE_NOOP("Report", "样品批号")),
    S.MVD: str(QT_TRANSLATE_NOOP("Report", "MVD")),
    S.ENDOTOXIN_LIMIT: str(QT_TRANSLATE_NOOP("Report", "内毒素限值")),
    S.COL_TUBE: str(QT_TRANSLATE_NOOP("Report", "试管编号")),
    S.COL_SAMPLE: str(QT_TRANSLATE_NOOP("Report", "样品名称")),
    S.COL_SERIAL: str(QT_TRANSLATE_NOOP("Report", "序列号")),
    S.COL_DILUTION: str(QT_TRANSLATE_NOOP("Report", "稀释倍数")),
    S.COL_SPIKED: str(QT_TRANSLATE_NOOP("Report", "外加内毒素（EU/mL）")),
    S.COL_RESULT: str(QT_TRANSLATE_NOOP("Report", "阴阳性")),
    S.POSITIVE: str(QT_TRANSLATE_NOOP("Report", "阳性")),
    S.NEGATIVE: str(QT_TRANSLATE_NOOP("Report", "阴性")),
    S.PENDING: str(QT_TRANSLATE_NOOP("Report", "待复核")),
    S.NO_RESULT: str(QT_TRANSLATE_NOOP("Report", "无结果")),
    S.REVIEWED: str(QT_TRANSLATE_NOOP("Report", "（人工）")),
    S.PENDING_SUFFIX: str(QT_TRANSLATE_NOOP("Report", "（待复核）")),
    S.LABELED_LAMBDA: str(QT_TRANSLATE_NOOP("Report", "标示灵敏度 λ")),
    S.IMAGES_TITLE: str(QT_TRANSLATE_NOOP("Report", "8 连图（每排翻转前、翻转后代表帧）")),
    S.ROW_N: str(QT_TRANSLATE_NOOP("Report", "第 {row} 排")),
    S.BEFORE: str(QT_TRANSLATE_NOOP("Report", "翻转前")),
    S.AFTER: str(QT_TRANSLATE_NOOP("Report", "翻转后")),
    S.NO_IMAGE: str(QT_TRANSLATE_NOOP("Report", "没有图像")),
    S.FOOT_SIGNED: str(
        QT_TRANSLATE_NOOP("Report", "本报告已使用数字签名，任何修改都会导致验签失败。")
    ),
    S.FOOT_UNSIGNED: str(
        QT_TRANSLATE_NOOP("Report", "本报告尚未签署，仅供预览和核对，不具备签署报告的效力。")
    ),
    S.FOOT_COPYRIGHT: str(QT_TRANSLATE_NOOP("Report", "© {holder}，未经许可不得复制。")),
    S.FOOT_DIGEST: str(QT_TRANSLATE_NOOP("Report", "内容摘要 SHA-256")),
    S.FOOT_PAGE: str(QT_TRANSLATE_NOOP("Report", "第 {page} 页 / 共 {total} 页")),
    S.META_TITLE: str(QT_TRANSLATE_NOOP("Report", "自动凝胶检测报告 {id}")),
    S.META_SUBJECT: str(QT_TRANSLATE_NOOP("Report", "凝胶法细菌内毒素检测")),
    S.SIGN_REASON: str(QT_TRANSLATE_NOOP("Report", "签署报告 {id}")),
    S.HOLDER_PLACEHOLDER: str(QT_TRANSLATE_NOOP("Report", "[版权方名称]")),
    S.CLIENT_COMPANY: str(QT_TRANSLATE_NOOP("Report", "厦门鲎试剂生物科技股份有限公司")),
    S.SIG_BLOCK_TITLE: str(QT_TRANSLATE_NOOP("Report", "电子签名")),
    S.SIG_OPERATOR: str(QT_TRANSLATE_NOOP("Report", "实验操作人")),
    S.SIG_SIGNER: str(QT_TRANSLATE_NOOP("Report", "报告签署人")),
}
"""键到简体中文原文。"""

DEFAULT_HOLDER = "[版权方名称]"
"""配置里版权权利人的默认值（占位文字）：报告按语言显示对应的占位文字。"""
