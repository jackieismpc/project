"""签署全流程：真实 SQLite、真实 Qt 排版、真实 pyHanko 签名。"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from datetime import UTC, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from asn1crypto import cms
from pyhanko.pdf_utils.reader import PdfFileReader

from gelinspect.domain.enums import AuditAction, Interpretation, PermissionGroup, ReportScope
from gelinspect.domain.permissions import Permission
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.services.auth import (
    InvalidCredentialsError,
    PermissionDeniedError,
    SigningLockedError,
)
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.reporting.report_service import SigningNotAllowedError
from gelinspect.services.reporting.texts import ReportLanguage
from gelinspect.services.reporting.verify import VerifyFailure, verify_pdf_bytes
from tests.services.conftest import PASSWORDS, Stack

from .conftest import SIGN_TIME, make_completed, make_service
from .pdftext import flat_text, pdf_font_report


def test_sign_generates_a_valid_pades_pdf_and_records_everything(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack, operator="zhang")
    service, keystore = make_service(stack, tmp_path)
    analyst = stack.login("analyst")

    result = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])

    path = result.path
    assert path == tmp_path / "data" / "reports" / "EXP-SAMPLE-0001" / "EXP-SAMPLE-0001.pdf"
    data = path.read_bytes()
    assert data.startswith(b"%PDF")
    record = result.record
    assert record.sha256 == hashlib.sha256(data).hexdigest()
    assert record.path == "reports/EXP-SAMPLE-0001/EXP-SAMPLE-0001.pdf"
    assert record.signed and record.signed_by == "analyst" and record.signed_at == SIGN_TIME
    assert record.scope is ReportScope.EXPERIMENT
    assert stack.database.reports.get(record.report_id) == record
    # pyHanko 验签：完整、有效、覆盖整个文件、证书是本机信任的那张
    verification = verify_pdf_bytes(
        data, keystore.trusted_certificate(), expected_sha256=record.sha256
    )
    assert verification.ok and verification.signature_intact
    assert verification.certificate_sha256 == record.certificate_sha256
    imported = service.verify_imported_file(analyst, path)
    assert imported.signature_status == "valid"
    assert imported.matched_report_id == record.report_id
    assert imported.experiment_id == record.experiment_id
    assert imported.hash_match
    embedded = list(PdfFileReader(BytesIO(data)).embedded_regular_signatures)[0]
    reason_obj = embedded.sig_object.get("/Reason")
    assert f"GI-REPORT:{record.report_id}:{record.experiment_id}:{record.content_sha256}" in str(
        reason_obj
    )
    raw_reason = reason_obj.original_bytes
    escaped_reason = b"".join(
        bytes([value])
        if bytes([value]).isalnum() or value == 0x20
        else f"\\{value:03o}".encode("ascii")
        for value in raw_reason
    )
    reason_offset = data.index(escaped_reason) + len(escaped_reason) - 1
    tampered = bytearray(data)
    tampered[reason_offset] = ord("0") if tampered[reason_offset] != ord("0") else ord("1")
    tampered_path = tmp_path / "tampered-reason.pdf"
    tampered_path.write_bytes(tampered)
    rejected = service.verify_imported_file(analyst, tampered_path)
    assert rejected.signature_status == "invalid"
    assert rejected.matched_report_id is None and rejected.experiment_id is None
    # 状态、签署人和时间、审计在同一个工作单元里生效
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None
    assert stored.state is ExperimentState.SIGNED
    assert stored.signed_by == "analyst" and stored.signed_at == SIGN_TIME
    signed_audit = stack.audit(AuditAction.EXPERIMENT_SIGNED)
    assert len(signed_audit) == 1
    assert record.sha256 in signed_audit[0] and "-----" not in signed_audit[0]
    assert not list(path.parent.glob(".*.part"))


def test_pdf_has_chinese_text_key_fields_and_embedded_bundled_font(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack, operator="zhang")
    service, _ = make_service(stack, tmp_path)
    result = service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    data = result.path.read_bytes()
    text = flat_text(data)
    for expected in (
        "自动凝胶检测报告",
        "文件名（试验编号）",
        "EXP-SAMPLE-0001",
        "GI-001",
        "张工",  # 操作人
        "李工",  # 签署人
        "2026-11-05 13:30",  # 签署日期
        "LAL2606A",
        "CSE2605A",
        "WAT2607A",
        "0.5 EU/mL",
        "试管编号",
        "样品名称",
        "序列号",
        "样品批号",
        "稀释倍数",
        "外加内毒素",
        "阳性（人工）",
        "本报告已使用数字签名，任何修改都会导致验签失败。",
        "© 厦门鲎试剂生物科技股份有限公司，未经许可不得复制。",
        "SHA-256",
        "第 1 页 / 共 1 页",
    ):
        assert expected in text, expected
    assert "结论" not in text and "λc" not in text and "规则版本" not in text
    assert "�" not in text  # 没有缺字
    # 报告字体由系统提供，PDF 文件嵌入了实际使用的字体子集。
    fonts = pdf_font_report(data)
    assert any("TimesNewRoman" in name or "Times New Roman" in name for name, _ in fonts)
    from gelinspect.services.reporting.renderer import ensure_fonts

    if ensure_fonts():
        assert any("SimSun" in name for name, _ in fonts)
    assert all(embedded for _, embedded in fonts)


def test_temperature_range_is_taken_from_the_real_log(signing_stack: Stack, tmp_path: Path) -> None:
    from datetime import timedelta

    from gelinspect.interfaces.storage import TemperatureSample

    stack = signing_stack
    make_completed(stack)
    base = SIGN_TIME - timedelta(hours=1)
    stack.database.telemetry.add_temperatures(
        [
            TemperatureSample(base + timedelta(minutes=i), "incubator", c, "EXP-SAMPLE-0001")
            for i, c in enumerate((36.9, 37.04, 37.2, 37.1))
        ]
    )
    service, _ = make_service(stack, tmp_path)
    preview = service.preview(stack.login("analyst"), "EXP-SAMPLE-0001")
    assert preview.document.sections[0].temperature_range == (36.9, 37.2)
    result = service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert "36.9–37.2" in flat_text(result.path.read_bytes())


def test_no_temperature_log_leaves_the_range_blank(signing_stack: Stack, tmp_path: Path) -> None:
    make_completed(signing_stack)
    service, _ = make_service(signing_stack, tmp_path)
    preview = service.preview(signing_stack.login("analyst"), "EXP-SAMPLE-0001")
    assert preview.document.sections[0].temperature_range is None


def test_wrong_password_cannot_sign_and_leaves_no_trace(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    with pytest.raises(InvalidCredentialsError):
        service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", "wrong-password")
    assert not (tmp_path / "data" / "reports").exists()
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None and stored.state is ExperimentState.COMPLETED
    assert stack.database.reports.list_for_experiment("EXP-SAMPLE-0001") == []
    assert any("密码错误" in d for d in stack.audit(AuditAction.LOGIN_FAILED))


def test_read_only_user_cannot_sign(signing_stack: Stack, tmp_path: Path) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    admin = stack.login("admin")
    experimenter = stack.database.users.get_by_username("experimenter")
    assert experimenter is not None
    from gelinspect.services.user_service import UserService

    UserService(stack.auth, stack.database).set_permission_groups(
        admin, experimenter.user_id, frozenset({PermissionGroup.VIEW})
    )
    with pytest.raises(PermissionDeniedError):
        service.sign(stack.login("experimenter"), "EXP-SAMPLE-0001", PASSWORDS["experimenter"])
    assert any("experiment_sign" in d for d in stack.audit(AuditAction.PERMISSION_DENIED))
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None and stored.state is ExperimentState.COMPLETED
    with pytest.raises(PermissionDeniedError):
        service.sign(None, "EXP-SAMPLE-0001", "x")


def test_experiment_group_user_can_review_then_sign(signing_stack: Stack, tmp_path: Path) -> None:
    stack = signing_stack
    make_completed(stack, reviewer="experimenter")
    service, _ = make_service(stack, tmp_path)
    experimenter = stack.login("experimenter")
    assert experimenter.can(Permission.RESULT_REVIEW)
    assert experimenter.can(Permission.EXPERIMENT_SIGN)
    result = service.sign(experimenter, "EXP-SAMPLE-0001", PASSWORDS["experimenter"])
    assert result.record.signed_by == "experimenter"
    from PySide6.QtPrintSupport import QPrinter

    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(tmp_path / "experimenter-print.pdf"))
    preview = service.preview(experimenter, "EXP-SAMPLE-0001")
    with pytest.raises(PermissionDeniedError):
        service.paint(experimenter, preview, printer)
    with pytest.raises(PermissionDeniedError):
        service.export_report_file(experimenter, result.record.report_id, tmp_path / "export.pdf")


def test_read_only_user_cannot_paint_to_pdf_printer(signing_stack: Stack, tmp_path: Path) -> None:
    from PySide6.QtPrintSupport import QPrinter

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    admin = stack.login("admin")
    experimenter = stack.database.users.get_by_username("experimenter")
    assert experimenter is not None
    from gelinspect.services.user_service import UserService

    UserService(stack.auth, stack.database).set_permission_groups(
        admin, experimenter.user_id, frozenset({PermissionGroup.VIEW})
    )
    reader = stack.login("experimenter")
    preview = service.preview(reader, "EXP-SAMPLE-0001")
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    output = tmp_path / "unauthorized-service-output.pdf"
    printer.setOutputFileName(str(output))
    with pytest.raises(PermissionDeniedError):
        service.paint(reader, preview, printer)
    assert not output.exists()


def test_signed_experiment_forbids_manual_review_and_direct_resigning(
    signing_stack: Stack, tmp_path: Path
) -> None:
    from gelinspect.domain.enums import Interpretation
    from gelinspect.services.review_service import ReviewService

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    result = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    with pytest.raises(ServiceError) as caught:
        ReviewService(
            stack.auth, stack.database, clock=lambda: SIGN_TIME + timedelta(days=1)
        ).review_tube(analyst, "EXP-SAMPLE-0001", 7, Interpretation.NEGATIVE, "复核后更正")
    assert caught.value.code is ServiceErrorCode.EXPERIMENT_SIGNED
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None and stored.state is ExperimentState.SIGNED
    with pytest.raises(SigningNotAllowedError):
        service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    # 原文件仍完整且可导出
    exported = service.export_report_file(analyst, result.record.report_id, tmp_path / "out1.pdf")
    assert exported.read_bytes() == result.path.read_bytes()


def test_preview_uses_the_client_language_and_blocks_direct_resigning_while_signed(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    assert service.preview(analyst, "EXP-SAMPLE-0001", ReportLanguage.EN).language is (
        ReportLanguage.EN
    )
    service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"], ReportLanguage.ZH_CN)
    preview = service.preview(analyst, "EXP-SAMPLE-0001", ReportLanguage.EN)
    assert preview.language is ReportLanguage.EN
    assert preview.record is not None and preview.document.signed
    assert not preview.can_sign
    with pytest.raises(SigningNotAllowedError):
        service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"], ReportLanguage.EN)


def test_key_file_is_private_and_nothing_secret_is_logged_or_audited(
    signing_stack: Stack, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    stack = signing_stack
    make_completed(stack)
    service, keystore = make_service(stack, tmp_path)
    with caplog.at_level(logging.DEBUG):
        service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    key_pem = keystore.key_path.read_bytes()
    body = key_pem.decode().split("\n")[1]
    assert key_pem.startswith(b"-----BEGIN PRIVATE KEY-----")
    if os.name == "posix":
        assert stat.S_IMODE(keystore.key_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(keystore.key_path.parent.stat().st_mode) == 0o700
    else:
        from gelinspect.infrastructure.security.protectors import DpapiKeyProtector

        protected = DpapiKeyProtector().protect(key_pem)
        assert key_pem not in protected
        assert DpapiKeyProtector().unprotect(protected) == key_pem
    assert body not in caplog.text
    assert "PRIVATE KEY" not in caplog.text
    everything = "\n".join(stack.audit(a) and "\n".join(stack.audit(a)) or "" for a in AuditAction)
    assert body not in everything and "PRIVATE KEY" not in everything


def test_tampering_with_one_byte_fails_verification_with_a_clear_reason(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, keystore = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    result = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert service.verify_report(analyst, result.record.report_id).ok

    original = result.path.read_bytes()
    trusted = keystore.trusted_certificate()
    # ByteRange 指定的PDF内容都受签名保护；签名值的预留填充不在摘要范围内。
    from io import BytesIO

    from pyhanko.pdf_utils.reader import PdfFileReader

    embedded = list(PdfFileReader(BytesIO(original)).embedded_regular_signatures)[0]
    start1, length1, start2, length2 = map(int, embedded.sig_object.get("/ByteRange"))
    contents_start = start1 + length1
    assert original[contents_start : contents_start + 1] == b"<"
    assert original[start2 - 1 : start2] == b">"
    cms_size = len(cms.ContentInfo.load(embedded.pkcs7_content).dump())
    padding_offset = contents_start + 1 + cms_size * 2
    assert padding_offset + 2 <= start2 - 1
    assert original[padding_offset : padding_offset + 2] == b"00"
    signed_offsets = (start1 + 20, start1 + 700, start2 + 100, start2 + length2 // 2)
    for offset in (*signed_offsets, padding_offset):
        broken = bytearray(original)
        broken[offset] ^= 0x01
        outcome = verify_pdf_bytes(bytes(broken), trusted, expected_sha256=result.record.sha256)
        assert not outcome.ok, offset
        assert VerifyFailure.FILE_HASH_MISMATCH in outcome.failures, offset
    # 不依赖整文件 SHA-256，改动签名覆盖的任意内容都应失败。
    for offset in signed_offsets:
        broken = bytearray(original)
        broken[offset] ^= 0x01
        by_signature_alone = verify_pdf_bytes(bytes(broken), trusted)
        assert not by_signature_alone.ok, offset
        assert not by_signature_alone.signature_intact, offset
    # 预留的签名容器填充不在PDF ByteRange内；只有数据库整文件哈希能发现其改变。
    padding = bytearray(original)
    padding[padding_offset] = ord("1")
    assert verify_pdf_bytes(bytes(padding), trusted).ok
    assert not verify_pdf_bytes(bytes(padding), trusted, expected_sha256=result.record.sha256).ok
    # 签名本身（/Contents 里的十六进制）被改一个字符
    start = original.rindex(b"/Contents <") + len(b"/Contents <") + 20
    broken = bytearray(original)
    broken[start] = ord("0") if broken[start] != ord("0") else ord("1")
    forged = verify_pdf_bytes(bytes(broken), trusted)
    assert not forged.ok and not forged.signature_intact
    # 通过库里入口重新验签：文件被改一个字节，原因明确
    broken = bytearray(original)
    broken[len(original) // 2] ^= 0x01
    result.path.write_bytes(bytes(broken))
    tampered = service.verify_report(analyst, result.record.report_id)
    assert not tampered.ok
    assert VerifyFailure.FILE_HASH_MISMATCH in tampered.failures
    assert VerifyFailure.CONTENT_MODIFIED in tampered.failures or (
        VerifyFailure.UNREADABLE in tampered.failures
    )
    assert any("未通过" in d for d in stack.audit(AuditAction.REPORT_VERIFIED))


def test_appended_data_is_detected_as_not_covering_the_whole_file(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, keystore = make_service(stack, tmp_path)
    result = service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    outcome = verify_pdf_bytes(
        result.path.read_bytes() + b"\n%% appended after signing\n", keystore.trusted_certificate()
    )
    assert not outcome.ok
    assert VerifyFailure.NOT_ENTIRE_FILE in outcome.failures or (
        VerifyFailure.UNREADABLE in outcome.failures
    )


def test_replacing_the_file_with_another_valid_signed_pdf_is_detected(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack, experiment_id="EXP-A")
    make_completed(stack, experiment_id="EXP-B")
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    first = service.sign(analyst, "EXP-A", PASSWORDS["analyst"])
    second = service.sign(analyst, "EXP-B", PASSWORDS["analyst"])
    # 用 B 的合法签名文件替换 A：签名本身有效，但与库里记录的 SHA-256 不符
    first.path.write_bytes(second.path.read_bytes())
    outcome = service.verify_report(analyst, first.record.report_id)
    assert not outcome.ok
    assert outcome.failures == (VerifyFailure.FILE_HASH_MISMATCH,)
    assert outcome.signature_intact  # 签名完整，但文件不是当初入库的那份


def test_missing_file_and_a_foreign_certificate_are_reported(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    result = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    # 另一台电脑（另一个密钥库）签的文件：签名完整，但证书不是本机信任的那张
    other_service, other_keys = make_service(stack, tmp_path / "other")
    foreign = other_service.sign  # noqa: F841  # 只为说明场景：下面直接用同一个 PDF 的另一份签名
    from gelinspect.services.reporting.pdf_signing import sign_pdf_bytes

    identity = other_keys.load_or_create()
    unsigned_pdf = _unsigned_pdf(stack, tmp_path)
    signed_elsewhere = sign_pdf_bytes(unsigned_pdf, identity, signer_name="外人", reason="x")
    outside = tmp_path / "elsewhere.pdf"
    outside.write_bytes(signed_elsewhere)
    outcome = service.verify_file(analyst, outside)
    assert not outcome.ok and outcome.signature_intact
    assert outcome.failures == (VerifyFailure.UNTRUSTED_CERTIFICATE,)
    # 本机签的外部文件可以通过
    assert service.verify_file(analyst, result.path).ok
    # 文件被删
    result.path.unlink()
    assert service.verify_report(analyst, result.record.report_id).failures == (
        VerifyFailure.FILE_MISSING,
    )
    # 没有签名的 PDF
    plain = tmp_path / "plain.pdf"
    plain.write_bytes(unsigned_pdf)
    assert service.verify_file(analyst, plain).failures == (VerifyFailure.NOT_SIGNED,)
    # 根本不是 PDF
    junk = tmp_path / "junk.pdf"
    junk.write_bytes(b"not a pdf")
    assert VerifyFailure.UNREADABLE in service.verify_file(analyst, junk).failures


def _unsigned_pdf(stack: Stack, tmp_path: Path) -> bytes:
    from gelinspect.services.reporting.texts import ReportTexts

    service, _ = make_service(stack, tmp_path / "unsigned")
    preview = service.preview(stack.login("analyst"), "EXP-SAMPLE-0001")
    data, _ = service._renderer.render_pdf(preview.document, ReportTexts(ReportLanguage.ZH_CN))
    return data


def test_a_review_during_rendering_cannot_be_signed_as_an_older_snapshot(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    real_storage = stack.database

    class ConcurrentReviewStorage:
        def __getattr__(self, name: str) -> object:
            return getattr(real_storage, name)

        def unit_of_work(self) -> object:
            concurrent = real_storage.experiments.get("EXP-SAMPLE-0001")
            assert concurrent is not None
            tube_no = next(iter(concurrent.results))
            previous = concurrent.results[tube_no]
            concurrent.review_tube(
                tube_no,
                interpretation=previous.final_interpretation,
                reviewed_by="other-reviewer",
                reviewed_at=SIGN_TIME + timedelta(seconds=1),
                note="签署并发竞态复核",
            )
            real_storage.experiments.save_results(
                concurrent.experiment_id, [concurrent.results[tube_no]]
            )
            return real_storage.unit_of_work()

    from gelinspect.services.reporting.report_service import ReportService

    guarded = ReportService(
        stack.auth,
        ConcurrentReviewStorage(),  # type: ignore[arg-type]
        data_dir=tmp_path / "data",
        keystore=service._keystore,
        clock=lambda: SIGN_TIME,
        zone=UTC,
    )
    analyst = stack.login("analyst")
    with pytest.raises(ServiceError) as caught:
        guarded.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert caught.value.code is ServiceErrorCode.SIGN_CONFLICT
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None and stored.state is ExperimentState.COMPLETED
    assert stack.database.reports.list_for_experiment("EXP-SAMPLE-0001") == []
    assert not (tmp_path / "data" / "reports" / "EXP-SAMPLE-0001" / "EXP-SAMPLE-0001.pdf").exists()


def test_concurrent_language_revisions_cannot_replace_the_same_revision_file(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack)
    revision_at = SIGN_TIME + timedelta(days=30)
    clock_value = [revision_at]
    service, _ = make_service(stack, tmp_path, clock=lambda: clock_value[0])
    analyst = stack.login("analyst")
    service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    clock_value[0] += timedelta(minutes=1)
    real_storage = stack.database
    raced = False

    class ConcurrentRevisionStorage:
        def __getattr__(self, name: str) -> object:
            return getattr(real_storage, name)

        def unit_of_work(self) -> object:
            nonlocal raced
            if not raced:
                raced = True
                service.sign(
                    analyst,
                    "EXP-SAMPLE-0001",
                    PASSWORDS["analyst"],
                    language=ReportLanguage.ZH_TW,
                )
            return real_storage.unit_of_work()

    from gelinspect.services.reporting.report_service import ReportService

    guarded = ReportService(
        stack.auth,
        ConcurrentRevisionStorage(),  # type: ignore[arg-type]
        data_dir=tmp_path / "data",
        keystore=service._keystore,
        clock=lambda: clock_value[0],
        zone=UTC,
    )
    with pytest.raises(SigningNotAllowedError):
        guarded.sign(
            analyst,
            "EXP-SAMPLE-0001",
            PASSWORDS["analyst"],
            language=ReportLanguage.EN,
        )


def test_stage_removes_partial_file_when_fsync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gelinspect.services.reporting.report_service import ReportService

    def fail_fsync(_descriptor: int) -> None:
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="simulated fsync failure"):
        ReportService._stage(tmp_path, "report.pdf", b"already written")
    assert not list(tmp_path.glob(".report.pdf.*.part"))


def test_a_file_created_after_preflight_is_never_overwritten(
    signing_stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    final = tmp_path / "data" / "reports" / "EXP-SAMPLE-0001" / "EXP-SAMPLE-0001.pdf"
    real_link = os.link
    raced = False

    def create_collision(source: Path, destination: Path, *, follow_symlinks: bool = True) -> None:
        nonlocal raced
        if not raced:
            raced = True
            destination.write_bytes(b"owned by another writer")
        real_link(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", create_collision)
    with pytest.raises(ServiceError) as caught:
        service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert caught.value.code is ServiceErrorCode.SIGN_CONFLICT
    assert final.read_bytes() == b"owned by another writer"
    assert stack.database.reports.list_for_experiment("EXP-SAMPLE-0001") == []


def test_unsupported_hardlinks_fail_cleanly_without_leaving_a_partial_report(
    signing_stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    final = tmp_path / "data" / "reports" / "EXP-SAMPLE-0001" / "EXP-SAMPLE-0001.pdf"

    def no_hardlinks(_source: Path, _destination: Path) -> None:
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    monkeypatch.setattr(os, "link", no_hardlinks)
    with pytest.raises(ServiceError) as caught:
        service.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert caught.value.code is ServiceErrorCode.SIGN_FAILED
    assert "不支持硬链接" in str(caught.value)
    assert not final.exists()
    assert not list(final.parent.glob("*.part"))
    assert not list(final.parent.glob(".*.part"))
    assert stack.database.reports.list_for_experiment("EXP-SAMPLE-0001") == []
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None and stored.state is ExperimentState.COMPLETED


@pytest.mark.parametrize("review_offset", [timedelta(seconds=0), timedelta(seconds=-1)])
def test_review_after_signature_is_a_revision_even_when_its_timestamp_ties_or_regresses(
    signing_stack: Stack, tmp_path: Path, review_offset: timedelta
) -> None:
    stack = signing_stack
    make_completed(stack)
    signer, _ = make_service(stack, tmp_path, clock=lambda: SIGN_TIME)
    analyst = stack.login("analyst")
    signer.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])

    experiment = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert experiment is not None
    tube_no = next(iter(experiment.results))
    interpretation = experiment.results[tube_no].final_interpretation
    assert interpretation in {Interpretation.POSITIVE, Interpretation.NEGATIVE}
    from gelinspect.services.review_service import ReviewService

    with pytest.raises(ServiceError) as caught:
        ReviewService(
            stack.auth, stack.database, clock=lambda: SIGN_TIME + review_offset
        ).review_tube(
            analyst,
            experiment.experiment_id,
            tube_no,
            interpretation,
            "签署后复核被禁止",
        )
    assert caught.value.code is ServiceErrorCode.EXPERIMENT_SIGNED


def test_unsign_requires_password_and_reason_audits_and_allows_review_then_resign(
    signing_stack: Stack, tmp_path: Path
) -> None:
    from gelinspect.domain.enums import Interpretation
    from gelinspect.services.auth import InvalidCredentialsError
    from gelinspect.services.review_service import ReviewService

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    first = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert first.record.revision == 1
    assert first.path.name == "EXP-SAMPLE-0001.pdf"

    # 空原因与错误密码均被拒绝
    with pytest.raises(ServiceError) as bad_reason:
        service.unsign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"], reason="   ")
    assert bad_reason.value.code is ServiceErrorCode.REVIEW_NOTE_REQUIRED

    with pytest.raises(InvalidCredentialsError):
        service.unsign(analyst, "EXP-SAMPLE-0001", "wrong-pw", reason="需要修改")

    # 正确密码与原因取消签署
    unsigned = service.unsign(
        analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"], reason="复核结论需调整"
    )
    assert unsigned.state is ExperimentState.COMPLETED
    assert unsigned.signed_by is None and unsigned.signed_at is None
    assert first.path.exists()  # 原 PDF 保留在磁盘
    assert stack.audit(AuditAction.EXPERIMENT_UNSIGNED)

    # 取消签署后允许重新复核，并重新签署为 _rev2.pdf
    ReviewService(
        stack.auth, stack.database, clock=lambda: SIGN_TIME + timedelta(hours=1)
    ).review_tube(analyst, "EXP-SAMPLE-0001", 7, Interpretation.NEGATIVE, "取消签署后重新复核")
    resigner, _ = make_service(stack, tmp_path, clock=lambda: SIGN_TIME + timedelta(hours=2))
    second = resigner.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert second.record.revision == 2
    assert second.record.supersedes_report_id == first.record.report_id
    assert second.path.name == "EXP-SAMPLE-0001_rev2.pdf"
    assert first.path.exists() and second.path.exists()

    # 导入旧版已撤销 PDF 验签时，明确提示该版本已取消签署
    imported = resigner.verify_imported_file(analyst, first.path)
    assert imported.signature_status == "invalid"
    assert "取消签署" in imported.message


def test_signing_requires_electronic_signature_and_preserves_historical_snapshot(
    signing_stack: Stack, tmp_path: Path
) -> None:
    from gelinspect.domain.signing import SigningBlocker
    from tests.signature_helper import make_test_signature_png

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    # 清除 analyst 的电子签名后，预览阻塞并禁止签署
    analyst = stack.login("analyst")
    stack.database.users.update_signature(
        analyst.user.user_id, path=None, sha256=None, updated_at=None
    )
    analyst = stack.login("analyst")

    preview_blocked = service.preview(analyst, "EXP-SAMPLE-0001")
    assert not preview_blocked.can_sign
    assert any(b.blocker is SigningBlocker.SIGNATURE_MISSING for b in preview_blocked.blocks)
    with pytest.raises(SigningNotAllowedError) as caught:
        service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert any(b.blocker is SigningBlocker.SIGNATURE_MISSING for b in caught.value.blocks)

    # 配置“测试员”电子签名后签署成功，报告快照锁定该签名
    from gelinspect.services.user_service import UserService

    users = UserService(stack.auth, stack.database, data_dir=tmp_path / "data")
    sig_sha = users.set_own_signature(analyst, make_test_signature_png("测试员"), source="draw")
    signed = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert signed.record.signer_signature_sha256 == sig_sha

    # 事后用户更换或清除个人签名，已签署历史报告预览仍显示原签署时刻的签名快照
    users.clear_own_signature(analyst)
    preview_signed = service.preview(analyst, "EXP-SAMPLE-0001")
    assert preview_signed.document.sections[0].signer_signature_sha256 == sig_sha
    assert preview_signed.document.sections[0].signer_signature_png is not None


def test_revoked_report_fails_verify_and_cannot_be_exported(
    signing_stack: Stack, tmp_path: Path
) -> None:
    import csv

    from gelinspect.services.reporting.verify import VerifyFailure

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    first = service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    service.unsign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"], reason="撤销重审")

    # 已撤销报告验签必须失败并包含 REVOKED
    verify_res = service.verify_report(analyst, first.record.report_id)
    assert not verify_res.ok
    assert VerifyFailure.REVOKED in verify_res.failures

    # 单份导出必须拒绝
    with pytest.raises(ServiceError) as single_err:
        service.export_report_file(analyst, first.record.report_id, tmp_path / "revoked.pdf")
    assert single_err.value.code is ServiceErrorCode.REPORT_NOT_FOUND

    # 批量导出拒绝写出已撤销 PDF，清单表头与行均为 9 列
    batch = service.export_reports(
        analyst, [first.record.report_id, "missing-id"], tmp_path / "batch"
    )
    assert batch.exported == 0
    assert [f.reason for f in batch.failures] == ["revoked", "not_found"]
    with batch.manifest.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert len(rows) == 3 and all(len(row) == 9 for row in rows)


def test_tampered_disk_signature_is_rejected_at_sign_time(
    signing_stack: Stack, tmp_path: Path
) -> None:
    from gelinspect.domain.signing import SigningBlocker
    from gelinspect.services.user_service import UserService
    from tests.signature_helper import make_test_signature_png

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    users = UserService(stack.auth, stack.database, data_dir=tmp_path / "data")
    users.set_own_signature(analyst, make_test_signature_png("测试员"), source="draw")
    fresh = stack.database.users.get(analyst.user.user_id)
    assert fresh is not None and fresh.signature_path is not None
    sig_file = tmp_path / "data" / fresh.signature_path
    sig_file.write_bytes(b"tampered-png")

    with pytest.raises(SigningNotAllowedError) as caught:
        service.sign(analyst, "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert any(b.blocker is SigningBlocker.SIGNATURE_MISSING for b in caught.value.blocks)


def test_signing_password_lockout_blocks_all_reports_without_blocking_login(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    make_completed(stack, experiment_id="EXP-A")
    make_completed(stack, experiment_id="EXP-B")
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    max_attempts = stack.auth.policy.max_attempts

    for _ in range(max_attempts - 1):
        with pytest.raises(InvalidCredentialsError):
            service.sign(analyst, "EXP-A", "wrong-password")
    with pytest.raises(SigningLockedError):
        service.sign(analyst, "EXP-A", "wrong-password")

    # Signing lockout blocks signing ANY report for this account, even with the right password.
    with pytest.raises(SigningLockedError):
        service.sign(analyst, "EXP-B", PASSWORDS["analyst"])

    # Normal login still works immediately during signing lockout.
    fresh_session = stack.login("analyst")
    assert fresh_session.user.username == "analyst"

    # After admin unlocks user, signing ANY report works again.
    from gelinspect.services.user_service import UserService

    admin = stack.login("admin")
    UserService(stack.auth, stack.database).unlock_user(admin, analyst.user.user_id)
    signed_b = service.sign(fresh_session, "EXP-B", PASSWORDS["analyst"])
    assert signed_b.record.signed_by == "analyst"


def test_corrupt_keystore_does_not_crash_info_or_verification_and_archived_cert_verifies(
    signing_stack: Stack, tmp_path: Path
) -> None:
    from gelinspect.services.reporting.keystore import LocalKeyStore

    stack = signing_stack
    make_completed(stack, experiment_id="EXP-OLD")
    ecdsa_store = LocalKeyStore(
        tmp_path / "data" / "keys",
        common_name="GelInspect Test Signing",
        organization="GelInspect",
        algorithm="ecdsa",
    )
    old_service, _ = make_service(stack, tmp_path, keystore=ecdsa_store)
    analyst = stack.login("analyst")
    old_signed = old_service.sign(analyst, "EXP-OLD", PASSWORDS["analyst"])

    # 切换为 RSA 后，旧报告依然能通过 verify_report / verify_file / verify_imported_file
    rsa_service, keystore = make_service(stack, tmp_path)
    assert rsa_service.verify_report(analyst, old_signed.record.report_id).ok
    assert rsa_service.verify_file(analyst, old_signed.path).ok
    assert rsa_service.verify_imported_file(analyst, old_signed.path).signature_status == "valid"

    # L-1: _read_signature_bytes 拒绝绝对路径和相对越界路径
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    assert rsa_service._read_signature_bytes(str(outside)) is None
    assert rsa_service._read_signature_bytes("../outside.png") is None

    # M-8: 证书损坏时不抛 KeyStoreError 崩溃
    keystore.certificate_path.write_bytes(b"corrupt-pem")
    assert rsa_service.certificate_info(analyst) is None
    rep_res = rsa_service.verify_report(analyst, old_signed.record.report_id)
    assert not rep_res.ok and VerifyFailure.NO_LOCAL_CERTIFICATE in rep_res.failures
    file_res = rsa_service.verify_file(analyst, old_signed.path)
    assert not file_res.ok and VerifyFailure.NO_LOCAL_CERTIFICATE in file_res.failures
    imp_res = rsa_service.verify_imported_file(analyst, old_signed.path)
    assert imp_res.signature_status == "invalid"


def test_c2_concurrent_assignment_edit_during_signing_raises_sign_conflict(
    signing_stack: Stack, tmp_path: Path
) -> None:
    """回归测试 C2：渲染/签署期间管位数据被并发修改时，sign() 须拒绝并报 SIGN_CONFLICT。"""
    from dataclasses import replace

    from gelinspect.services.reporting.report_service import ReportService

    stack = signing_stack
    make_completed(stack)
    service, _ = make_service(stack, tmp_path)
    real_storage = stack.database
    raced = False

    class ConcurrentEditStorage:
        def __getattr__(self, name: str) -> object:
            return getattr(real_storage, name)

        def unit_of_work(self) -> object:
            nonlocal raced
            if not raced:
                raced = True
                current = real_storage.experiments.get("EXP-SAMPLE-0001")
                assert current is not None
                first = current.assignments[0]
                edited = replace(
                    first,
                    sample=replace(first.sample, name="并发修改后的样品名"),
                )
                real_storage.experiments.update_assignments(current.experiment_id, [edited])
            return real_storage.unit_of_work()

    guarded = ReportService(
        stack.auth,
        ConcurrentEditStorage(),  # type: ignore[arg-type]
        data_dir=tmp_path / "data",
        keystore=service._keystore,
        clock=lambda: SIGN_TIME,
        zone=UTC,
    )
    with pytest.raises(ServiceError) as caught:
        guarded.sign(stack.login("analyst"), "EXP-SAMPLE-0001", PASSWORDS["analyst"])
    assert caught.value.code is ServiceErrorCode.SIGN_CONFLICT
    stored = stack.database.experiments.get("EXP-SAMPLE-0001")
    assert stored is not None and stored.state is ExperimentState.COMPLETED
    assert stack.database.reports.list_for_experiment("EXP-SAMPLE-0001") == []
