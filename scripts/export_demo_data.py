"""导出指定真实实验记录为跨平台演示包（含相对路径重定位脚本，便于拷贝至 Windows 展示）。

用法::

    uv run python scripts/export_demo_data.py --data-dir data --output output/demo-records.zip EXP-1
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path

PLACEHOLDER = "__GELINSPECT_DATA_DIR__"

_EXPERIMENT_TABLES = (
    "tube_results",
    "tube_assignments",
    "media_files",
    "reagent_batches",
    "reagent_checks",
    "temperature_log",
    "device_log",
    "experiment_conclusions",
    "reports",
    "experiments",
)

_RELOCATE_PY = '''"""将解压目录中的 gelinspect.db 媒体路径重定位为当前目录（纯相对路径）。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

PLACEHOLDER = "__GELINSPECT_DATA_DIR__"
MARKER_FILE = ".relocated_root"


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    db_path = base_dir / "gelinspect.db"
    if not db_path.is_file():
        print(f"[错误] 未找到数据库文件：{db_path}", file=sys.stderr)
        return 1

    marker = base_dir / MARKER_FILE
    old_prefixes = [PLACEHOLDER]
    if marker.is_file():
        prev = marker.read_text(encoding="utf-8").strip()
        if prev:
            old_prefixes.append(prev)
            old_prefixes.append(prev.replace("/", "\\\\"))

    new_prefix = base_dir.as_posix().rstrip("/")
    conn = sqlite3.connect(db_path)
    try:
        for old in dict.fromkeys(old_prefixes):
            if old == new_prefix:
                continue
            conn.execute(
                "UPDATE media_files SET path = REPLACE(path, ?, ?)",
                (old, new_prefix),
            )
            conn.execute(
                "UPDATE tube_results SET features = REPLACE(features, ?, ?)",
                (old, new_prefix),
            )
        conn.commit()
        rows = conn.execute("SELECT path FROM media_files").fetchall()
    finally:
        conn.close()

    marker.write_text(new_prefix, encoding="utf-8")

    missing = [p for (p,) in rows if not Path(p).is_file()]
    print(f"重定位完成：{base_dir}")
    print(f"媒体文件校验：共 {len(rows)} 条，缺失 {len(missing)} 条")
    if missing:
        for item in missing[:5]:
            print(f"  缺失：{item}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

_RELOCATE_BAT = """@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 relocate_paths.py
) else (
    python relocate_paths.py
)
echo.
pause
"""

_DEMO_README = """GelInspect 演示数据包使用说明（Windows / macOS 通用）
====================================================

1. 将本压缩包解压到目标机器任意目录（例如 D:\\GelInspect\\demo_data）。
2. 在解压后的目录内执行路径重定位脚本（支持反复移动目录后重新执行）：
   - Windows：双击运行 relocate_paths.bat，或在终端执行：
       python relocate_paths.py
   - macOS / Linux：在解压目录执行：
       python3 relocate_paths.py
   看到“缺失 0 条”即表示所有图片、掩码与录像路径已就绪。
3. 启动 GelInspect 时通过 --data-dir 指向本解压目录，例如：
   Windows:
       & "C:\\...\\GelInspect.exe" --data-dir "D:\\GelInspect\\demo_data"
   或在软件“设置 → 启动配置与数据目录”中选择本目录并重启。

说明：本演示包已重置审计链（首次在新机器启动时自动生成本机密钥），
仅保留导出的指定真实实验记录，适合演示与回放。
"""


def _prune_and_normalize_db(
    src_db: Path,
    dst_db: Path,
    experiment_ids: Sequence[str],
    source_data_dir: Path,
) -> None:
    shutil.copy2(src_db, dst_db)
    keep = tuple(experiment_ids)
    placeholders = ",".join("?" for _ in keep)

    old_prefixes = [
        source_data_dir.resolve().as_posix().rstrip("/"),
        str(source_data_dir.resolve()).rstrip("/\\"),
    ]

    conn = sqlite3.connect(dst_db)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        existing = {
            row[0] for row in conn.execute("SELECT experiment_id FROM experiments").fetchall()
        }
        missing = [eid for eid in keep if eid not in existing]
        if missing:
            raise ValueError(f"数据库中不存在实验：{', '.join(missing)}")

        for table in _EXPERIMENT_TABLES:
            cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
            if "experiment_id" in cols:
                conn.execute(
                    f'DELETE FROM "{table}" '
                    f"WHERE experiment_id IS NOT NULL AND experiment_id NOT IN ({placeholders})",
                    keep,
                )

        # 重置审计链，避免跨平台（macOS Keychain → Windows DPAPI）密钥无法解封
        for audit_table in ("audit_events", "audit_chain_head", "audit_chain_segments"):
            conn.execute(f'DELETE FROM "{audit_table}"')
        # 迁移版本已是最新，启动不会再次执行初始化迁移；空链仍必须有链头。
        conn.execute(
            "INSERT INTO audit_chain_head (id, last_seq, last_hash) VALUES (1, 0, ?)",
            ("0" * 64,),
        )

        for old in dict.fromkeys(old_prefixes):
            conn.execute(
                "UPDATE media_files SET path = REPLACE(REPLACE(path, '\\', '/'), ?, ?)",
                (old.replace("\\", "/"), PLACEHOLDER),
            )
            conn.execute(
                "UPDATE tube_results SET features = REPLACE(REPLACE(features, '\\\\', '/'), ?, ?)",
                (old.replace("\\", "/"), PLACEHOLDER),
            )

        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()


def export_demo_bundle(
    *,
    data_dir: Path,
    output_zip: Path,
    experiment_ids: Sequence[str],
) -> Path:
    """将指定实验的数据库子集、图像、录像及相对路径重定位脚本打包为 ZIP。"""
    src_db = data_dir / "gelinspect.db"
    if not src_db.is_file():
        raise FileNotFoundError(f"未找到数据库：{src_db}")
    if not experiment_ids:
        raise ValueError("至少需要指定一个 experiment_id")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gelinspect_demo_export_") as tmp:
        stage = Path(tmp)
        _prune_and_normalize_db(src_db, stage / "gelinspect.db", experiment_ids, data_dir)
        (stage / "relocate_paths.py").write_text(_RELOCATE_PY, encoding="utf-8")
        (stage / "relocate_paths.bat").write_text(_RELOCATE_BAT, encoding="utf-8")
        (stage / "README.txt").write_text(_DEMO_README, encoding="utf-8")

        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in ("gelinspect.db", "relocate_paths.py", "relocate_paths.bat", "README.txt"):
                zf.write(stage / name, arcname=name)
            for exp_id in experiment_ids:
                for sub in ("images", "videos", "reports"):
                    exp_dir = data_dir / sub / exp_id
                    if not exp_dir.is_dir():
                        continue
                    for file_path in sorted(exp_dir.rglob("*")):
                        if file_path.is_file():
                            rel = file_path.relative_to(data_dir).as_posix()
                            zf.write(file_path, arcname=rel)
            sig_dir = data_dir / "signatures"
            if sig_dir.is_dir():
                for file_path in sorted(sig_dir.rglob("*")):
                    if file_path.is_file():
                        rel = file_path.relative_to(data_dir).as_posix()
                        zf.write(file_path, arcname=rel)
    return output_zip


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="导出指定真实实验记录为跨平台演示包 ZIP")
    parser.add_argument("--data-dir", type=Path, default=Path("data"), help="源数据目录")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("output/demo-records.zip"),
        help="输出 ZIP 文件路径",
    )
    parser.add_argument("experiment_ids", nargs="+", help="要导出的实验 ID 列表")
    args = parser.parse_args(argv)

    out = export_demo_bundle(
        data_dir=args.data_dir,
        output_zip=args.output,
        experiment_ids=args.experiment_ids,
    )
    size_mb = out.stat().st_size / (1024 * 1024)
    print(f"已生成演示包：{out.resolve()} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
