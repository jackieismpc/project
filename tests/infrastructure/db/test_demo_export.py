"""导出相对路径演示包后应能在新机器启用审计链。"""

import runpy
import sqlite3
import zipfile
from pathlib import Path

from gelinspect.infrastructure.db import open_database, verify_audit_chain
from gelinspect.infrastructure.security.audit_keys import AuditKeyRing, activate_audit_hmac
from gelinspect.infrastructure.security.protectors import FileKeyProtector

from .conftest import make_event, make_experiment


def test_export_can_activate_fresh_audit_chain(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    db = open_database(source / "gelinspect.db")
    db.experiments.save(make_experiment("E1"))
    db.audit.append(make_event())
    db.close()
    with sqlite3.connect(source / "gelinspect.db") as conn:
        conn.execute(
            "INSERT INTO audit_chain_segments (from_seq, key_id, algorithm, is_anchor) "
            "VALUES (2, 'deadbeef00000000', 'hmac-sha256', 1)"
        )
        conn.execute(
            "INSERT INTO audit_chain_rebuilds (rebuilt_at, actor, actor_role, reason, "
            "previous_failure, previous_first_bad_seq, sealed_through_seq, new_from_seq, "
            "new_key_id) VALUES (?, 'admin', 'admin', '历史重建', 'hash_mismatch', 1, 1, 2, "
            "'deadbeef00000000')",
            ("2026-12-19T00:00:00.000000Z",),
        )
    script = Path(__file__).resolve().parents[3] / "scripts" / "export_demo_data.py"
    export = runpy.run_path(str(script))["export_demo_bundle"]
    archive = export(data_dir=source, output_zip=tmp_path / "demo.zip", experiment_ids=["E1"])
    target = tmp_path / "target"
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target)
    assert (target / "README.txt").is_file()
    assert not (target / "relocate_paths.py").exists()
    with sqlite3.connect(target / "gelinspect.db") as conn:
        for table in ("audit_events", "audit_chain_segments", "audit_chain_rebuilds"):
            assert conn.execute(f'SELECT count(*) FROM "{table}"').fetchone() == (0,)
        assert conn.execute("SELECT id, last_seq, last_hash FROM audit_chain_head").fetchall() == [
            (1, 0, "0" * 64)
        ]
    db = open_database(target / "gelinspect.db")
    try:
        ring = AuditKeyRing(
            target / "keys" / "audit-chain.key", FileKeyProtector(target / "secret")
        )
        activate_audit_hmac(db, ring)
        verification = verify_audit_chain(db)
        assert verification.ok
        assert verification.rebuild_count == 0 and verification.last_rebuild is None
        assert verification.active_from_seq == 1
    finally:
        db.close()
    with sqlite3.connect(source / "gelinspect.db") as conn:
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone() == (1,)
