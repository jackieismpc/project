"""导出指定实验记录为不含机器绝对路径的演示数据包。

用法::

    uv run python scripts/export_demo_data.py --data-dir data --output output/demo-records.zip EXP-1
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath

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
_PATH_FEATURES = frozenset({"mask_path", "vis_path", "result_json_path"})
_MAPPING_PATH_FEATURES = frozenset({"crop_paths", "tube_mask_paths"})
_README = """GelInspect 演示数据目录
========================

数据库媒体路径相对本目录保存，不需要路径重定位脚本。
Windows 发布包构建时可直接用作 --demo-data-dir，内容会内置到程序旁的 data/。

演示包不包含审计事件、审计链分段与重建记录、设备日志、温度日志、
报告、密钥或其他实验的媒体。
"""


def _relative_path(value: str, data_dir: Path, experiment_id: str) -> str:
    """将媒体引用验证并转换为 data_dir 下的 POSIX 相对路径。"""
    normalized = value.replace("\\", "/")
    placeholder = "__GELINSPECT_DATA_DIR__/"
    if normalized.startswith(placeholder):
        normalized = normalized[len(placeholder) :]

    raw_path = PurePosixPath(normalized)
    relative: PurePosixPath | None = None
    if raw_path.is_absolute() or PureWindowsPath(value).is_absolute():
        parts = raw_path.parts
        for index in range(len(parts) - 1):
            if parts[index] in {"images", "videos"} and parts[index + 1] == experiment_id:
                relative = PurePosixPath(*parts[index:])
                break
        if relative is None:
            try:
                relative = PurePosixPath(Path(value).resolve().relative_to(data_dir).as_posix())
            except ValueError as error:
                raise ValueError(f"无法将媒体路径转换为相对 data/ 路径：{value}") from error
    else:
        relative = raw_path

    if not relative.parts or ".." in relative.parts:
        raise ValueError(f"媒体路径超出 data/ 目录：{value}")
    candidate = data_dir.joinpath(*relative.parts).resolve()
    try:
        candidate.relative_to(data_dir.resolve())
    except ValueError as error:
        raise ValueError(f"媒体路径超出 data/ 目录：{value}") from error
    if not candidate.is_file():
        raise FileNotFoundError(f"数据库引用的媒体文件不存在：{candidate}")
    return relative.as_posix()


def _normalize_features(raw: str, data_dir: Path, experiment_id: str) -> str:
    """清理单管特征中视频、掩码和裁剪图的路径。"""
    features = json.loads(raw)
    for key in _PATH_FEATURES:
        value = features.get(key)
        if isinstance(value, str) and value:
            features[key] = _relative_path(value, data_dir, experiment_id)
    for key in _MAPPING_PATH_FEATURES:
        value = features.get(key)
        mapping = json.loads(value) if isinstance(value, str) and value else value
        if isinstance(mapping, dict):
            features[key] = json.dumps(
                {
                    name: _relative_path(path, data_dir, experiment_id)
                    if isinstance(path, str) and path
                    else path
                    for name, path in mapping.items()
                },
                ensure_ascii=False,
            )
    return json.dumps(features, ensure_ascii=False)


def _prune_and_normalize_db(
    src_db: Path,
    dst_db: Path,
    experiment_ids: Sequence[str],
    source_data_dir: Path,
) -> None:
    """复制指定实验，清空演示无关记录，并将媒体路径改成相对路径。"""
    source_db = sqlite3.connect(src_db, timeout=15)
    target_db = sqlite3.connect(dst_db)
    try:
        source_db.backup(target_db)
    finally:
        target_db.close()
        source_db.close()

    keep = tuple(experiment_ids)
    placeholders = ",".join("?" for _ in keep)
    data_dir = source_data_dir.resolve()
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
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
            if "experiment_id" in columns:
                conn.execute(
                    f'DELETE FROM "{table}" '
                    f"WHERE experiment_id IS NOT NULL AND experiment_id NOT IN ({placeholders})",
                    keep,
                )

        existing_tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        for table in (
            "audit_events",
            "audit_chain_segments",
            "audit_chain_rebuilds",
            "audit_chain_head",
            "device_log",
            "temperature_log",
            "media_purge_records",
            "reports",
            "experiment_conclusions",
        ):
            if table in existing_tables:
                conn.execute(f'DELETE FROM "{table}"')

        media_rows = conn.execute("SELECT file_id, experiment_id, path FROM media_files").fetchall()
        for file_id, experiment_id, path in media_rows:
            relative = _relative_path(str(path), data_dir, str(experiment_id))
            conn.execute("UPDATE media_files SET path=? WHERE file_id=?", (relative, file_id))

        result_rows = conn.execute(
            "SELECT experiment_id, tube_no, features FROM tube_results"
        ).fetchall()
        for experiment_id, tube_no, raw in result_rows:
            normalized = _normalize_features(str(raw), data_dir, str(experiment_id))
            conn.execute(
                "UPDATE tube_results SET features=? WHERE experiment_id=? AND tube_no=?",
                (normalized, experiment_id, tube_no),
            )

        # Keep a valid empty chain; the packaged application creates its own local key.
        conn.execute(
            "INSERT INTO audit_chain_head (id, last_seq, last_hash) VALUES (1, 0, ?)",
            ("0" * 64,),
        )
        for table in ("audit_events", "audit_chain_segments", "audit_chain_rebuilds"):
            if (
                table in existing_tables
                and conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            ):
                raise RuntimeError(f"演示数据库清理后仍残留 {table} 记录")
        conn.commit()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if integrity is None or integrity[0] != "ok" or violations:
            raise RuntimeError(
                f"演示数据库校验失败：integrity={integrity}, foreign_keys={violations}"
            )
        conn.execute("VACUUM")
    finally:
        conn.close()


def export_demo_bundle(
    *,
    data_dir: Path,
    output_zip: Path,
    experiment_ids: Sequence[str],
) -> Path:
    """导出指定实验的数据库、图片和视频，数据库路径均为相对路径。"""
    data_dir = data_dir.expanduser().resolve()
    src_db = data_dir / "gelinspect.db"
    if not src_db.is_file():
        raise FileNotFoundError(f"未找到数据库：{src_db}")
    if not experiment_ids:
        raise ValueError("至少需要指定一个 experiment_id")
    if len(set(experiment_ids)) != len(experiment_ids):
        raise ValueError("experiment_id 不能重复")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gelinspect_demo_export_") as tmp:
        stage = Path(tmp)
        _prune_and_normalize_db(src_db, stage / "gelinspect.db", experiment_ids, data_dir)
        (stage / "README.txt").write_text(_README, encoding="utf-8")

        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in ("gelinspect.db", "README.txt"):
                archive.write(stage / name, arcname=name)
            for experiment_id in experiment_ids:
                for subdir in ("images", "videos"):
                    experiment_dir = data_dir / subdir / experiment_id
                    if not experiment_dir.is_dir():
                        continue
                    for file_path in sorted(experiment_dir.rglob("*")):
                        if file_path.is_file():
                            relative = file_path.relative_to(data_dir).as_posix()
                            archive.write(file_path, arcname=relative)
    return output_zip


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="导出指定真实实验记录为相对路径演示数据 ZIP")
    parser.add_argument("--data-dir", type=Path, default=Path("data"), help="源数据目录")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("output/demo-records.zip"),
        help="输出 ZIP 文件路径",
    )
    parser.add_argument("experiment_ids", nargs="+", help="要导出的实验 ID 列表")
    args = parser.parse_args(argv)

    output = export_demo_bundle(
        data_dir=args.data_dir,
        output_zip=args.output,
        experiment_ids=args.experiment_ids,
    )
    size_mb = output.stat().st_size / (1024 * 1024)
    print(f"已生成演示数据包：{output.resolve()} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
