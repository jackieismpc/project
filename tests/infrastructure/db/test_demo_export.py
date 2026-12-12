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
    script = Path(__file__).resolve().parents[3] / "scripts" / "export_demo_data.py"
    export = runpy.run_path(str(script))["export_demo_bundle"]
    archive = export(data_dir=source, output_zip=tmp_path / "demo.zip", experiment_ids=["E1"])
    target = tmp_path / "target"
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target)
    assert (target / "README.txt").is_file()
    assert not (target / "relocate_paths.py").exists()
    with sqlite3.connect(target / "gelinspect.db") as conn:
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone() == (0,)
    db = open_database(target / "gelinspect.db")
    try:
        ring = AuditKeyRing(
            target / "keys" / "audit-chain.key", FileKeyProtector(target / "secret")
        )
        activate_audit_hmac(db, ring)
        assert verify_audit_chain(db).ok
    finally:
        db.close()
    with sqlite3.connect(source / "gelinspect.db") as conn:
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone() == (1,)
