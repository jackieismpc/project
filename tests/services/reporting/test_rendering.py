"""排版：多页、表头重复、中英文、长文字不超界、版权占位、8 连图。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from gelinspect.domain.entities import (
    Experiment,
    ReagentBatch,
    Sample,
    TubeAssignment,
    TubeResult,
)
from gelinspect.domain.enums import (
    ExperimentType,
    GelState,
    ReagentKind,
    ReportScope,
    TubeAnalysisStatus,
    TubeRole,
)
from gelinspect.domain.interpretation import GelStateMapping
from gelinspect.domain.plate import TUBE_COUNT
from gelinspect.domain.state_machine import ExperimentEvent
from gelinspect.services.reporting.document import ReportDocument, build_section
from gelinspect.services.reporting.renderer import ReportRenderer, ensure_fonts
from gelinspect.services.reporting.texts import ReportLanguage, ReportTexts
from tests.services.conftest import NOW, PASSWORDS, Stack

from .conftest import SIGN_TIME, make_completed, make_service
from .pdftext import flat_text, has_text, pdf_font_report, pdf_page_count, pdf_pages_text


def big_experiment(
    tubes: int = TUBE_COUNT, *, name: str = "供试品", batch: str = "批号-2606"
) -> Experiment:
    """整板结果用来测多页排版。"""
    assignments = tuple(
        TubeAssignment(
            tube_no=no,
            sample=Sample(f"S{no}", f"{name}{no}", f"SN{no:04d}", batch),
            role=TubeRole.SAMPLE,
            dilution_factor=2.0,
            spiked_endotoxin=0.25,
        )
        for no in range(1, tubes + 1)
    )
    experiment = Experiment(
        experiment_id="EXP-BIG-0001",
        experiment_type=ExperimentType.LIMIT,
        template_id="t",
        instrument_no="GI-001",
        operator="op",
        created_at=datetime(2026, 11, 4, 9, 0, tzinfo=UTC),
        assignments=assignments,
        reagents=(
            ReagentBatch(ReagentKind.LAL_REAGENT, "LAL2606A", None, True, 0.25),
            ReagentBatch(ReagentKind.ENDOTOXIN, "CSE2605A", None, True),
            ReagentBatch(ReagentKind.WATER, "WAT2607A", None, True),
        ),
        layout_confirmed=True,
    )
    for event in (
        ExperimentEvent.SUBMIT_FOR_REAGENT_CHECK,
        ExperimentEvent.REAGENT_CHECK_PASSED,
        ExperimentEvent.START,
        ExperimentEvent.ROW_DUE,
        ExperimentEvent.ROW_CAPTURED,
    ):
        experiment.apply(event)
    for no in range(1, tubes + 1):
        experiment.record_result(
            TubeResult.from_analysis(
                tube_no=no,
                status=TubeAnalysisStatus.OK,
                state=GelState.NOT_GELLED,
                mapping=GelStateMapping(),
            )
        )
    experiment.apply(ExperimentEvent.ALL_ANALYZED_CLEAN)
    experiment.completed_at = NOW
    return experiment


def document_of(
    experiment: Experiment,
    *,
    holder: str = "[版权方名称]",
    operator: str = "张工",
) -> ReportDocument:
    section = build_section(
        experiment,
        operator_name=operator,
        signer_name=None,
        started_at=None,
        temperature_range=(36.9, 37.2),
    )
    return ReportDocument(
        scope=ReportScope.EXPERIMENT, sections=(section,), copyright_holder=holder
    )


def test_eighty_tubes_span_pages_and_repeat_the_table_header_and_footer() -> None:
    document = document_of(big_experiment())
    renderer = ReportRenderer(zone=UTC)
    data, pages = renderer.render_pdf(document, ReportTexts(ReportLanguage.ZH_CN))
    assert pages >= 3 and pdf_page_count(data) == pages
    page_texts = pdf_pages_text(data)
    for number, text in enumerate(page_texts, start=1):
        assert "试管编号" in text and "样品名称" in text, number  # 表头每页重复
        assert f"第{number}页/共{pages}页" in "".join(text.split())  # 页脚逐页
        assert "SHA-256" in text and "未经许可不得复制" in text
    everything = flat_text(data)
    for tube in (1, 40, TUBE_COUNT):
        assert f"供试品{tube}" in everything
    assert "未签署" in everything  # 预览页脚明确说明还没有签署
    # 全部行排进了表里：每个管号都出现
    assert all(f"SN{no:04d}" in flat_text(data) for no in range(1, TUBE_COUNT + 1))


def test_rows_never_split_across_pages_and_nothing_is_cut_off() -> None:
    data, pages = ReportRenderer(zone=UTC).render_pdf(
        document_of(big_experiment()), ReportTexts(ReportLanguage.ZH_CN)
    )
    seen = [
        no
        for text in pdf_pages_text(data)
        for no in range(1, TUBE_COUNT + 1)
        if f"SN{no:04d}" in text
    ]
    assert sorted(seen) == list(range(1, TUBE_COUNT + 1))  # 每行恰好出现在一页上
    assert pages >= 3


@pytest.mark.parametrize("language", [ReportLanguage.ZH_CN, ReportLanguage.EN])
def test_long_unbroken_text_wraps_and_stays_inside_the_page(language: ReportLanguage) -> None:
    experiment = big_experiment(17, name="X" * 60)
    renderer = ReportRenderer(zone=UTC)
    renderer.render_pdf(document_of(experiment), ReportTexts(language))
    assert renderer.last_page_width > 0
    assert renderer.last_ideal_width <= renderer.last_page_width + 1


def test_english_report_has_no_chinese_and_no_missing_translation() -> None:
    texts = ReportTexts(ReportLanguage.EN)
    experiment = big_experiment(17, name="Sample", batch="LOT-2606")
    experiment.experiment_type = ExperimentType.SENSITIVITY_CONFIRMATION
    data, _ = ReportRenderer(zone=UTC).render_pdf(document_of(experiment, operator="Wang"), texts)
    text = flat_text(data)
    assert "Conclusion" not in text and "合格" not in text and "规则版本" not in text
    for expected in (
        "Automated Gel-Clot Test Report",
        "File name (Exp. ID)",
        "Instrument No.",
        "Temperature range",
        "36.9–37.2",
        "Tube No.",
        "Serial No.",
        "Spiked endotoxin (EU/mL)",
        "Page 1 / 1",
        "Reproduction without permission is prohibited.",
        "Content digest SHA-256",
    ):
        assert has_text(data, expected), expected
    chinese = [ch for ch in text if "一" <= ch <= "鿿"]
    # 只允许用户自己录入的中文（样品名“供试品”），固定文字不能有中文
    assert set(chinese) <= set("供试品"), "".join(sorted(set(chinese)))
    assert texts.missing == frozenset()


def test_every_report_string_has_an_english_translation() -> None:
    from gelinspect.services.reporting.strings import SOURCES, S

    texts = ReportTexts(ReportLanguage.EN)
    assert set(SOURCES) == set(S)
    for key in S:
        translated = texts.s(key, row=1, n=1, holder="X", page=1, total=1, id="X")
        assert translated, key
    assert texts.missing == frozenset(), sorted(texts.missing)
    # 英文里不应该残留中文原文
    for key in S:
        english = texts.tr(SOURCES[key])
        assert not any("一" <= ch <= "鿿" for ch in english), (key, english)


def test_copyright_holder_comes_from_configuration_and_defaults_to_a_placeholder() -> None:
    renderer = ReportRenderer(zone=UTC)
    experiment = big_experiment(5)
    default, _ = renderer.render_pdf(document_of(experiment), ReportTexts(ReportLanguage.ZH_CN))
    assert "© [版权方名称]，未经许可不得复制。" in flat_text(default)
    custom, _ = renderer.render_pdf(
        document_of(experiment, holder="厦门某某生物科技股份有限公司"),
        ReportTexts(ReportLanguage.ZH_CN),
    )
    assert "© 厦门某某生物科技股份有限公司，未经许可不得复制。" in flat_text(custom)


def test_user_text_is_escaped_not_interpreted_as_markup() -> None:
    experiment = big_experiment(3, name="<b>粗体</b>&<script>")
    data, _ = ReportRenderer(zone=UTC).render_pdf(
        document_of(experiment), ReportTexts(ReportLanguage.ZH_CN)
    )
    assert "<b>粗体</b>&<script>1" in flat_text(data)


def test_report_system_fonts_are_available_and_embedded() -> None:
    if not ensure_fonts():
        pytest.skip("目标系统未安装 Times New Roman 和 SimSun，字体验收待目标机执行")
    data, _ = ReportRenderer(zone=UTC).render_pdf(
        document_of(big_experiment(3)), ReportTexts(ReportLanguage.ZH_CN)
    )
    fonts = pdf_font_report(data)
    assert fonts and all(embedded for _, embedded in fonts)
    assert any("TimesNewRoman" in name or "Times New Roman" in name for name, _ in fonts)
    assert any("SimSun" in name for name, _ in fonts)
    assert any("SimHei" in name for name, _ in fonts)


def test_content_digest_ignores_language_and_changes_with_content() -> None:
    experiment = big_experiment(5)
    one = document_of(experiment)
    assert one.content_digest() == document_of(experiment).content_digest()
    other = big_experiment(6)
    assert one.content_digest() != document_of(other).content_digest()
    texts_zh = ReportRenderer(zone=UTC)
    data_zh, _ = texts_zh.render_pdf(one, ReportTexts(ReportLanguage.ZH_CN))
    data_en, _ = texts_zh.render_pdf(one, ReportTexts(ReportLanguage.EN))
    digest = one.content_digest()
    assert digest in flat_text(data_zh) and digest in flat_text(data_en)


def test_eight_tube_thumbnail_pages_are_optional(signing_stack: Stack, tmp_path: Path) -> None:
    """附 8 连图时多出缩略页；没有图的排说明“没有图像”。"""
    import numpy as np

    from gelinspect.services.reporting.document import RowImagePair
    from gelinspect.services.reporting.report_service import bgr_to_qimage

    experiment = big_experiment(8)
    image = bgr_to_qimage(np.full((60, 480, 3), 120, dtype=np.uint8))
    document = document_of(experiment)
    with_images = ReportDocument(
        scope=document.scope,
        sections=document.sections,
        copyright_holder=document.copyright_holder,
        images={
            "EXP-BIG-0001": (
                RowImagePair(1, image, image),
                RowImagePair(2, image, None),
            )
        },
    )
    renderer = ReportRenderer(zone=UTC)
    plain, plain_pages = renderer.render_pdf(document, ReportTexts(ReportLanguage.ZH_CN))
    attached, pages = renderer.render_pdf(with_images, ReportTexts(ReportLanguage.ZH_CN))
    assert pages == plain_pages + 1
    text = flat_text(attached)
    assert "8 连图" in text and "第 1 排" in text and "没有图像" in text
    assert "8 连图" not in flat_text(plain)
    assert b"/Subtype /Image" in attached or b"/Subtype/Image" in attached


def test_service_attaches_real_images_only_when_asked(signing_stack: Stack, tmp_path: Path) -> None:
    """服务层：默认不附图；要求附图但没有媒体服务时也不出错（没有图就不附）。"""
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    assert service.preview(analyst, "EXP-SAMPLE-0001").document.images == {}
    assert service.preview(analyst, "EXP-SAMPLE-0001", with_images=True).document.images == {}
    assert PASSWORDS and SIGN_TIME  # 夹具已使用


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (ReportLanguage.ZH_CN, "© 厦门鲎试剂生物科技股份有限公司，未经许可不得复制。"),
        (ReportLanguage.ZH_TW, "© 廈門鱟試劑生物科技股份有限公司，未經許可不得複製。"),
        (ReportLanguage.EN, "© Xiamen Bioendo Technology Co., Ltd."),
    ],
)
def test_default_copyright_holder_is_the_client_company_in_the_report_language(
    language: ReportLanguage, expected: str
) -> None:
    from gelinspect.services.config import CLIENT_COMPANY

    renderer = ReportRenderer(zone=UTC)
    pdf, _ = renderer.render_pdf(
        document_of(big_experiment(5), holder=CLIENT_COMPANY), ReportTexts(language)
    )
    assert expected in flat_text(pdf)


def test_signature_area_is_fixed_at_bottom_and_borderless() -> None:
    """签名区域固定位于页底且尺寸恒定，不受数据量或签名图影响，且不绘制表框。"""
    from dataclasses import replace

    from gelinspect.services.reporting.html import render_html
    from gelinspect.services.reporting.renderer import PDF_RESOLUTION, SIGNATURE_MM
    from tests.signature_helper import make_test_signature_png

    texts = ReportTexts(ReportLanguage.ZH_CN)
    renderer = ReportRenderer(zone=UTC)
    expected_height = round(SIGNATURE_MM / 25.4 * PDF_RESOLUTION)

    rects = []
    for tubes in (3, 12, TUBE_COUNT):
        doc = document_of(big_experiment(tubes))
        # HTML 正文不包含签名表格框
        html = render_html(doc, texts, include_images=False)
        assert "实验操作人" not in html and "报告签署人" not in html
        pdf, pages = renderer.render_pdf(doc, texts)
        rects.append(renderer.last_signature_rect)
        assert renderer.last_signature_rect.height() == expected_height
        page_texts = pdf_pages_text(pdf)
        sig_text = page_texts[renderer.last_signature_page - 1]
        assert "实验操作人" in sig_text and "报告签署人" in sig_text
        assert pages == len(page_texts)

    # 带电子签名图的已签署报告，签名区域位置和大小与未签署完全一致
    base_doc = document_of(big_experiment(5))
    signed_section = replace(
        base_doc.sections[0],
        signer_name="李工",
        signed_at=SIGN_TIME,
        signer_signature_png=make_test_signature_png("李工"),
    )
    signed_doc = ReportDocument(
        scope=base_doc.scope,
        sections=(signed_section,),
        copyright_holder=base_doc.copyright_holder,
        signed_by="李工",
        signed_at=SIGN_TIME,
    )
    signed_pdf, _ = renderer.render_pdf(signed_doc, texts)
    rects.append(renderer.last_signature_rect)
    assert b"/Subtype /Image" in signed_pdf or b"/Subtype/Image" in signed_pdf

    # 所有场景下签名区域矩形完全一致
    first_rect = rects[0]
    for rect in rects[1:]:
        assert rect == first_rect


def test_signature_moves_to_next_page_at_same_bottom_position_when_data_fills_page() -> None:
    """当末页数据过多导致签名区放不下时，顺延到下一页同样位置展示且尺寸不变。"""
    texts = ReportTexts(ReportLanguage.ZH_CN)
    renderer = ReportRenderer(zone=UTC)

    # 先测 3 管单页报告的固定签名矩形
    _, single_pages = renderer.render_pdf(document_of(big_experiment(3)), texts)
    assert single_pages == 1
    assert renderer.last_signature_page == 1
    fixed_rect = renderer.last_signature_rect

    # 找到恰好把第 1 页正文填到超过签名安全线、但正文自身仍在第 1 页的管数
    overflow_result = None
    for tubes in range(18, 40):
        pdf, pages = renderer.render_pdf(document_of(big_experiment(tubes)), texts)
        page_texts = pdf_pages_text(pdf)
        if (
            pages == 2
            and renderer.last_signature_page == 2
            and f"SN{tubes:04d}" in page_texts[0]
            and f"SN{tubes:04d}" not in page_texts[1]
        ):
            overflow_result = (tubes, page_texts, renderer.last_signature_rect)
            break

    assert overflow_result is not None, "未能构造正文在第一页、签名区顺延到第二页的边界场景"
    _, page_texts, overflow_rect = overflow_result
    assert overflow_rect == fixed_rect
    assert "实验操作人" not in page_texts[0] and "报告签署人" not in page_texts[0]
    assert "实验操作人" in page_texts[1] and "报告签署人" in page_texts[1]


def test_pending_review_rows_render_machine_interpretation_with_pending_suffix() -> None:
    from gelinspect.domain.enums import Interpretation
    from gelinspect.services.reporting.document import ReportRowData
    from gelinspect.services.reporting.html import result_text

    pos_pending = ReportRowData(
        1, "S1", None, None, None, None, Interpretation.POSITIVE, False, True
    )
    neg_pending = ReportRowData(
        2, "S2", None, None, None, None, Interpretation.NEGATIVE, False, True
    )
    pos_manual = ReportRowData(
        3, "S3", None, None, None, None, Interpretation.POSITIVE, True, False
    )

    zh_texts = ReportTexts(ReportLanguage.ZH_CN)
    assert result_text(zh_texts, pos_pending) == "阳性（待复核）"
    assert result_text(zh_texts, neg_pending) == "阴性（待复核）"
    assert result_text(zh_texts, pos_manual) == "阳性（人工）"

    en_texts = ReportTexts(ReportLanguage.EN)
    assert result_text(en_texts, pos_pending) == "Positive (Pending review)"
    assert result_text(en_texts, neg_pending) == "Negative (Pending review)"
    assert result_text(en_texts, pos_manual) == "Positive (Manual)"

    tw_texts = ReportTexts(ReportLanguage.ZH_TW)
    assert result_text(tw_texts, pos_pending) == "陽性（待複核）"
    assert result_text(tw_texts, neg_pending) == "陰性（待複核）"
    assert result_text(tw_texts, pos_manual) == "陽性（人工）"


def test_entered_mvd_and_limit_appear_in_the_signed_pdf(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack, operator="zhang")
    stack.experiments.update_limits(
        stack.login("experimenter"), "EXP-SAMPLE-0001", mvd=1280.0, endotoxin_limit=0.25
    )
    service, _ = make_service(stack, tmp_path)
    result = service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    text = flat_text(result.path.read_bytes())
    assert "MVD" in text and "1280" in text
    assert "内毒素限值" in text and "0.25 EU/mL" in text


def test_the_english_report_shows_the_entered_limits_too(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack, experiment_id="EXP-SAMPLE-0002", operator="zhang")
    stack.experiments.update_limits(
        stack.login("experimenter"), "EXP-SAMPLE-0002", mvd=64.0, endotoxin_limit=10.0
    )
    service, _ = make_service(stack, tmp_path)
    result = service.sign(
        stack.login("analyst"), "EXP-SAMPLE-0002", PASSWORDS["analyst"], ReportLanguage.EN
    )
    text = flat_text(result.path.read_bytes())
    assert "Endotoxin limit" in text and "10 EU/mL" in text and "64" in text
