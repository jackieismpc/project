"""批量导出独立实验报告。"""

from __future__ import annotations

import csv
import hashlib
import io
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from gelinspect.domain.enums import AuditAction
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.interfaces.storage import ReportRecord
from gelinspect.services.auth import PermissionDeniedError
from gelinspect.services.encrypted_zip import read_encrypted_zip
from gelinspect.services.errors import ServiceError, ServiceErrorCode
from gelinspect.services.export_service import ExportPolicy
from gelinspect.services.reporting.report_service import ExportResult, ReportService
from tests.services.conftest import PASSWORDS, Stack

from .conftest import SIGN_TIME, make_completed, make_service


def read_manifest(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def sign_one(
    stack: Stack, service: ReportService, experiment_id: str, **kwargs: object
) -> ReportRecord:
    make_completed(stack, experiment_id=experiment_id, **kwargs)  # type: ignore[arg-type]
    return service.sign(stack.login("analyst"), experiment_id, PASSWORDS["analyst"]).record


# ---------------------------------------------------------------------------- 独立报告批量导出


def test_batch_export_copies_signed_files_and_writes_a_manifest(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    records = [sign_one(stack, service, f"EXP-{n}") for n in "ABC"]
    result = service.export_reports(analyst, [r.report_id for r in records], tmp_path / "out")
    assert isinstance(result, ExportResult)
    assert result.exported == 3 and result.failures == ()
    for record in records:
        copied = tmp_path / "out" / f"{record.experiment_id}.pdf"
        assert hashlib.sha256(copied.read_bytes()).hexdigest() == record.sha256
    rows = read_manifest(result.manifest)
    assert [r["status"] for r in rows] == ["ok"] * 3
    assert {r["experiment_id"] for r in rows} == {"EXP-A", "EXP-B", "EXP-C"}
    assert rows[0]["sha256"] == records[0].sha256 and rows[0]["signed_by"] == "analyst"
    assert any("批量导出" in d for d in stack.audit(AuditAction.REPORT_EXPORTED))


def test_export_refuses_a_tampered_or_missing_file_and_says_why(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    good, tampered, gone = (sign_one(stack, service, f"EXP-{n}") for n in "ABC")
    path = service.resolve(tampered)
    path.write_bytes(path.read_bytes() + b"x")
    service.resolve(gone).unlink()
    result = service.export_reports(
        analyst, [good.report_id, tampered.report_id, gone.report_id, "no-such-id"], tmp_path / "o"
    )
    assert result.exported == 1
    reasons = {f.report_id: f.reason for f in result.failures}
    assert reasons == {
        tampered.report_id: "hash_mismatch",
        gone.report_id: "missing",
        "no-such-id": "not_found",
    }
    assert not (tmp_path / "o" / "EXP-B.pdf").exists()  # 被改动的文件不导出
    statuses = {r["report_id"]: r["status"] for r in read_manifest(result.manifest)}
    assert statuses[tampered.report_id] == "hash_mismatch"
    # 单个导出也拒绝被改动的文件
    with pytest.raises(ServiceError) as caught:
        service.export_report_file(analyst, tampered.report_id, tmp_path / "x.pdf")
    assert caught.value.code is ServiceErrorCode.REPORT_HASH_MISMATCH


def test_export_needs_the_export_permission_and_a_selection(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    record = sign_one(stack, service, "EXP-A")
    with pytest.raises(PermissionDeniedError):
        service.export_reports(stack.login("experimenter"), [record.report_id], tmp_path / "o")
    with pytest.raises(PermissionDeniedError):
        service.export_report_file(stack.login("experimenter"), record.report_id, tmp_path / "x")
    assert not (tmp_path / "o").exists()
    # 管理员可以导出（data_export）。
    service.export_reports(stack.login("admin"), [record.report_id], tmp_path / "o")
    with pytest.raises(ServiceError) as caught:
        service.export_reports(stack.login("analyst"), [], tmp_path / "empty")
    assert caught.value.code is ServiceErrorCode.EXPORT_EMPTY


def test_export_twice_to_the_same_directory_keeps_both_manifests(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    record = sign_one(stack, service, "EXP-A")
    first = service.export_reports(analyst, [record.report_id], tmp_path / "o")
    second = service.export_reports(analyst, [record.report_id], tmp_path / "o")
    assert first.manifest != second.manifest and first.manifest.is_file()


# ---------------------------------------------------------------------------- 性能


@pytest.mark.perf
def test_exporting_100_signed_reports_takes_under_10_seconds(
    signing_stack: Stack, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """指标：批量导出 <10 秒。100 份各有试验和报告记录，文件是一份真实签名 PDF 的副本。"""
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    base = sign_one(stack, service, "EXP-BASE")
    source = service.resolve(base)
    original = stack.database.experiments.get("EXP-BASE")
    assert original is not None
    ids: list[str] = []
    for n in range(100):
        experiment_id = f"EXP-{n:04d}"
        copy = original
        copy.experiment_id = experiment_id
        copy.state = ExperimentState.SIGNED
        stack.database.experiments.save(copy)
        folder = tmp_path / "data" / "reports" / experiment_id
        folder.mkdir(parents=True)
        shutil.copyfile(source, folder / f"{experiment_id}.pdf")
        record = ReportRecord(
            report_id=f"r{n:04d}",
            experiment_id=experiment_id,
            path=f"reports/{experiment_id}/{experiment_id}.pdf",
            sha256=base.sha256,
            created_by="analyst",
            created_at=SIGN_TIME + timedelta(seconds=n),
            signed=True,
            signed_by="analyst",
            signed_at=SIGN_TIME,
        )
        stack.database.reports.add(record)
        ids.append(record.report_id)
    result = service.export_reports(stack.login("analyst"), ids, tmp_path / "export")
    assert result.exported == 100 and result.failures == ()
    assert len(list((tmp_path / "export").glob("*.pdf"))) == 100
    size_kb = source.stat().st_size / 1024
    with capsys.disabled():
        print(f"\n批量导出 100 份已签署报告（每份约 {size_kb:.0f} KB）：{result.elapsed_s:.3f} 秒")
    assert result.elapsed_s < 10.0


def test_encrypted_report_export(signing_stack: Stack, tmp_path: Path) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path, export_policy=ExportPolicy(True))
    analyst = stack.login("analyst")
    make_completed(stack, experiment_id="EXP-A")
    record = service.sign(analyst, "EXP-A", PASSWORDS["analyst"]).record
    with pytest.raises(ServiceError) as missing:
        service.export_reports(analyst, [record.report_id], tmp_path / "o")
    assert missing.value.code is ServiceErrorCode.EXPORT_PASSWORD_REQUIRED
    result = service.export_reports(
        analyst, [record.report_id], tmp_path / "o", password="Export#2026"
    )
    assert result.archive is not None and result.manifest == result.archive
    assert [p.name for p in (tmp_path / "o").iterdir()] == [result.archive.name]
    content = read_encrypted_zip(result.archive, "Export#2026")
    assert hashlib.sha256(content["EXP-A.pdf"]).hexdigest() == record.sha256
    rows = list(csv.DictReader(io.StringIO(content["manifest.csv"].decode("utf-8-sig"))))
    assert rows[0]["status"] == "ok" and rows[0]["experiment_id"] == "EXP-A"
    assert any("已加密" in d for d in stack.audit(AuditAction.REPORT_EXPORTED))


def test_single_report_export_uses_atomic_replace_and_wraps_oserror_and_resolve_blocks_traversal(
    signing_stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")
    record = sign_one(stack, service, "EXP-A")
    make_completed(stack, experiment_id="EXP-UNSIGNED")

    def fail_replace(_src: object, _dst: object) -> None:
        raise PermissionError("disk read-only")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(ServiceError) as err1:
        service.export_report_file(analyst, record.report_id, tmp_path / "dest1.pdf")
    assert err1.value.code is ServiceErrorCode.EXPORT_FAILED
    assert not list(tmp_path.glob(".*.part"))

    with pytest.raises(ServiceError) as err2:
        service.export_experiment_pdf(analyst, "EXP-UNSIGNED", tmp_path / "dest2.pdf")
    assert err2.value.code is ServiceErrorCode.EXPORT_FAILED
    assert not list(tmp_path.glob(".*.part"))

    # L-1: 相对路径穿越必须被拒绝
    bad_record = ReportRecord(
        report_id="bad",
        experiment_id="EXP-A",
        path="../../etc/passwd",
        sha256=record.sha256,
        created_by="analyst",
        created_at=SIGN_TIME,
    )
    with pytest.raises(ServiceError) as bad_path:
        service.resolve(bad_record)
    assert bad_path.value.code is ServiceErrorCode.REPORT_FILE_MISSING


def test_export_signing_certificate_der_and_pem_without_private_key(
    signing_stack: Stack, tmp_path: Path
) -> None:
    from gelinspect.domain.enums import Role
    from gelinspect.services.reporting.keystore import certificate_fingerprint

    from .conftest import add_user

    stack = signing_stack
    service, keystore = make_service(stack, tmp_path)
    add_user(stack, "no_perm", "无权限用户", Role.USER)
    no_perm = stack.auth.login("no_perm", "no_perm-Pass1")
    analyst = stack.login("analyst")
    experimenter = stack.login("experimenter")  # 仅含实验组（含 report_view，不含 data_export）

    with pytest.raises(PermissionDeniedError):
        service.export_signing_certificate(None, tmp_path / "no-session.cer")
    with pytest.raises(PermissionDeniedError):
        service.export_signing_certificate(no_perm, tmp_path / "denied.cer")

    # 尚未生成证书时自动创建，再导出 DER (.cer)
    assert keystore.trusted_certificate() is None
    cer_path = tmp_path / "cert.cer"
    written = service.export_signing_certificate(experimenter, cer_path)
    assert written == cer_path
    cer_bytes = cer_path.read_bytes()
    loaded_der = x509.load_der_x509_certificate(cer_bytes)
    active_cert = keystore.trusted_certificate()
    assert active_cert is not None
    assert certificate_fingerprint(loaded_der) == certificate_fingerprint(active_cert)
    assert b"PRIVATE" not in cer_bytes

    # 再导出 PEM (.pem)，且绝不含私钥内容
    pem_path = tmp_path / "cert.pem"
    service.export_signing_certificate(analyst, pem_path)
    pem_bytes = pem_path.read_bytes()
    loaded_pem = x509.load_pem_x509_certificate(pem_bytes)
    assert certificate_fingerprint(loaded_pem) == certificate_fingerprint(active_cert)
    assert b"PRIVATE KEY" not in pem_bytes
    assert pem_bytes == active_cert.public_bytes(serialization.Encoding.PEM)

    assert any("导出签名证书：cert.cer" in d for d in stack.audit(AuditAction.DATA_EXPORTED))


def test_export_experiment_reports_handles_signed_unsigned_and_failures(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")

    signed = sign_one(stack, service, "EXP-SIGNED")
    tampered = sign_one(stack, service, "EXP-TAMPERED")
    missing = sign_one(stack, service, "EXP-MISSING")
    make_completed(stack, experiment_id="EXP-UNSIGNED")

    tampered_path = service.resolve(tampered)
    tampered_path.write_bytes(tampered_path.read_bytes() + b"x")
    service.resolve(missing).unlink()

    with pytest.raises(PermissionDeniedError):
        service.export_experiment_reports(
            stack.login("experimenter"), ["EXP-SIGNED"], tmp_path / "denied"
        )
    with pytest.raises(ServiceError) as empty_err:
        service.export_experiment_reports(analyst, [], tmp_path / "empty")
    assert empty_err.value.code is ServiceErrorCode.EXPORT_EMPTY

    out_dir = tmp_path / "mixed"
    result = service.export_experiment_reports(
        analyst,
        ["EXP-SIGNED", "EXP-UNSIGNED", "EXP-TAMPERED", "EXP-MISSING", "EXP-NOPE", "EXP-SIGNED"],
        out_dir,
    )
    assert result.exported == 2
    assert {f.report_id: f.reason for f in result.failures} == {
        "EXP-TAMPERED": "hash_mismatch",
        "EXP-MISSING": "missing",
        "EXP-NOPE": "not_found",
    }
    assert hashlib.sha256((out_dir / "EXP-SIGNED.pdf").read_bytes()).hexdigest() == signed.sha256
    assert (out_dir / "EXP-UNSIGNED.pdf").read_bytes().startswith(b"%PDF")
    assert not (out_dir / "EXP-TAMPERED.pdf").exists()

    rows = {r["experiment_id"]: r for r in read_manifest(result.manifest)}
    assert rows["EXP-SIGNED"]["status"] == "ok"
    assert rows["EXP-SIGNED"]["signed_by"] == "analyst"
    assert rows["EXP-UNSIGNED"]["status"] == "unsigned"
    assert rows["EXP-UNSIGNED"]["signed_by"] == ""
    assert rows["EXP-TAMPERED"]["status"] == "hash_mismatch"
    assert rows["EXP-MISSING"]["status"] == "missing"
    assert rows["EXP-NOPE"]["status"] == "not_found"


def test_export_experiment_reports_supports_encrypted_zip(
    signing_stack: Stack, tmp_path: Path
) -> None:
    stack = signing_stack
    service, _ = make_service(stack, tmp_path, export_policy=ExportPolicy(True))
    analyst = stack.login("analyst")

    signed = sign_one(stack, service, "EXP-S1")
    make_completed(stack, experiment_id="EXP-U1")

    result = service.export_experiment_reports(
        analyst,
        ["EXP-S1", "EXP-U1"],
        tmp_path / "enc_out",
        password="ExportPass#1",
    )
    assert result.exported == 2 and result.failures == ()
    assert result.archive is not None and result.archive.is_file()
    files = read_encrypted_zip(result.archive, "ExportPass#1")
    assert set(files) == {"EXP-S1.pdf", "EXP-U1.pdf", "manifest.csv"}
    assert hashlib.sha256(files["EXP-S1.pdf"]).hexdigest() == signed.sha256
    assert files["EXP-U1.pdf"].startswith(b"%PDF")
    manifest_rows = list(csv.DictReader(io.StringIO(files["manifest.csv"].decode("utf-8-sig"))))
    assert {r["experiment_id"]: r["status"] for r in manifest_rows} == {
        "EXP-S1": "ok",
        "EXP-U1": "unsigned",
    }


def test_m5_export_experiment_reports_catches_render_runtime_error(
    signing_stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归测试 M5：render_pdf() 抛出 RuntimeError 时记录 render_failed 且不中断整批导出。"""
    stack = signing_stack
    service, _ = make_service(stack, tmp_path)
    analyst = stack.login("analyst")

    signed = sign_one(stack, service, "EXP-GOOD")
    make_completed(stack, experiment_id="EXP-BOOM")

    def boom(_doc: object, _texts: object) -> tuple[bytes, int]:
        raise RuntimeError("simulated renderer failure")

    monkeypatch.setattr(service._renderer, "render_pdf", boom)

    out_dir = tmp_path / "m5_out"
    result = service.export_experiment_reports(analyst, ["EXP-BOOM", "EXP-GOOD"], out_dir)
    assert result.exported == 1
    assert [(f.report_id, f.reason) for f in result.failures] == [("EXP-BOOM", "render_failed")]
    assert hashlib.sha256((out_dir / "EXP-GOOD.pdf").read_bytes()).hexdigest() == signed.sha256
    assert not (out_dir / "EXP-BOOM.pdf").exists()
    rows = {r["experiment_id"]: r for r in read_manifest(result.manifest)}
    assert rows["EXP-BOOM"]["status"] == "render_failed"
    assert rows["EXP-GOOD"]["status"] == "ok"
