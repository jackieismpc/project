r"""构建当前平台的发布包（Nuitka standalone 目录模式，不是 onefile）。

用法::

    uv run python scripts/build.py  # 单一发布包（含模拟/生产配置、模型与采样数据）
    uv run python scripts/build.py --demo-data-dir "C:\Users\a\Downloads\GelInspect\data"

产物放在 ``dist/``（已被 git 忽略），中间文件在 ``build/``：

* macOS：``GelInspect.app``，再打成 ``.dmg``（``hdiutil`` 不可用时打 ``.zip``）。
  只做 ad-hoc 签名；正式分发仍需 Developer ID 签名与公证。
* Windows：目录 ``GelInspect/``（内含 ``GelInspect.exe``）和同名 ``.zip``；
  可选再用 ``packaging/windows/gelinspect.iss``（Inno Setup）做安装程序。

每个包都带：字体和图标、构建时生成的 ``.qm`` 翻译、数据库迁移脚本、默认配置、
文件清单（SHA-256，Ed25519 签名，启动时校验）和第三方许可声明（``licenses/``）。

构建步骤：生成 ``gelinspect/_build_info.py``（版本、构建标识、清单公钥；构建完删除）→
``lrelease`` → Nuitka → 复制数据文件与预设配置 → 许可声明 → 检查核心模块与依赖已包含 →
清单签名 →（macOS）重新 ad-hoc 签名 → 打包 → ``dist/build-report.json``。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
PACKAGE = SRC / "gelinspect"
BUILD_INFO = PACKAGE / "_build_info.py"
TRANSLATIONS = ROOT / "translations"
PACKAGING = ROOT / "packaging"
MIGRATIONS = PACKAGE / "infrastructure" / "db" / "migrations"

sys.path.insert(0, str(SRC))

from gelinspect import __version__  # noqa: E402
from gelinspect.infrastructure.security.integrity import (  # noqa: E402
    MANIFEST_FILE,
    RUNTIME_DATA_DIRECTORY,
    SIGNATURE_FILE,
    build_manifest,
    verify_manifest,
)
from gelinspect.services.config import DEFAULT_CONFIG  # noqa: E402

NOFOLLOW = (
    "pytest",
    "_pytest",
    "pytestqt",
    "mypy",
    "mypyc",
    "nuitka",
    "setuptools",
    "pip",
    "ruff",
    "IPython",
    "matplotlib",
    "tkinter",
)
"""不跟随导入的模块：开发工具和用不到的可选依赖。"""

EXCLUDED_DISTRIBUTIONS: frozenset[str] = frozenset()
"""许可声明里不列出的依赖（没有打进包的）。pyHanko 在导入时就需要 aiohttp，所以它也在包里。"""


def log(message: str) -> None:
    """打印带时间的进度。"""
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def run(command: Sequence[str], *, env: dict[str, str] | None = None) -> None:
    """运行命令，失败时退出。"""
    log("$ " + " ".join(command))
    completed = subprocess.run(list(command), cwd=ROOT, env=env, check=False)
    if completed.returncode != 0:
        raise SystemExit(f"命令失败（返回码 {completed.returncode}）：{command[0]}")


def platform_tag() -> str:
    """平台标识，例如 ``macos-arm64``、``windows-x64``。"""
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine, machine
    )
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    return f"{system}-{arch}"


def git_revision() -> str:
    """当前提交的短哈希，没有 git 时为 ``nogit``。"""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return "nogit"
    return completed.stdout.strip() or "nogit"


# ---------------------------------------------------------------------- 清单签名密钥


def manifest_key(path: str | None) -> tuple[object, str]:
    """清单签名私钥：指定了 PEM 就读取，否则为本次构建临时生成（不落盘）。

    Returns:
        （私钥，公钥十六进制）。
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if path:
        key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise SystemExit("GELINSPECT_MANIFEST_KEY 必须是 Ed25519 私钥（PEM）")
    else:
        key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return key, public.hex()


def resolve_build_key_envelope(
    *,
    secret: str | None,
    version: str | None,
    secrets_json: str | None,
    allow_dev: bool,
) -> tuple[str, dict[str, str]]:
    """读取构建时注入的应用信封密钥。

    正式构建必须提供，除非显式指定 ``--allow-dev-key-secret``。
    """
    from gelinspect.infrastructure.security.protectors import (
        APP_KEY_SECRET_ENV,
        DEV_APP_KEY_SECRET,
        DEV_APP_KEY_VERSION,
        parse_app_key_secrets,
    )
    from gelinspect.interfaces.security import KeyProtectionError

    try:
        parsed = parse_app_key_secrets(secret=secret, version=version, secrets_json=secrets_json)
    except KeyProtectionError as exc:
        raise SystemExit(f"应用信封密钥配置无效：{exc}") from exc
    if parsed is not None:
        active, table = parsed
        if len(table[active]) < 32:
            raise SystemExit(
                f"{APP_KEY_SECRET_ENV} 长度至少 32 个字符（建议用 "
                'python -c "import secrets; print(secrets.token_urlsafe(48))" 生成）'
            )
        return active, table
    if allow_dev:
        log(
            "警告：未提供应用信封密钥，已使用 --allow-dev-key-secret "
            "注入开发占位密钥（严禁用于正式发布）"
        )
        return DEV_APP_KEY_VERSION, {DEV_APP_KEY_VERSION: DEV_APP_KEY_SECRET}
    raise SystemExit(
        f"正式构建必须通过 --key-envelope-secret 或环境变量 {APP_KEY_SECRET_ENV} "
        "注入应用信封密钥（至少 32 字符），以保证跨机器拷贝 data/ 可解密审计链与签名私钥。"
        "本地试构建可加 --allow-dev-key-secret。"
    )


def write_build_info(
    build_id: str,
    public_key: str,
    *,
    key_envelope_version: str = "",
    key_envelope_secrets: Mapping[str, str] | None = None,
) -> None:
    """生成编译进程序的构建信息模块（绝不打印或写入 build-report.json）。"""
    pairs = tuple((str(k), str(v)) for k, v in (key_envelope_secrets or {}).items())
    BUILD_INFO.write_text(
        '"""构建信息（由 scripts/build.py 生成，构建结束后删除，不入库）。"""\n\n'
        f"VERSION = {json.dumps(__version__)}\n"
        f"BUILD_ID = {json.dumps(build_id)}\n"
        f"MANIFEST_PUBLIC_KEY = {json.dumps(public_key)}\n"
        f"KEY_ENVELOPE_VERSION = {json.dumps(key_envelope_version)}\n"
        f"KEY_ENVELOPE_SECRETS = {json.dumps(list(pairs))}\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------- 翻译


def lrelease_tool() -> Path:
    """PySide6 自带的 lrelease。"""
    import PySide6

    package = Path(PySide6.__file__).resolve().parent
    for name in ("lrelease.exe", "lrelease"):
        if (package / name).is_file():
            return package / name
    raise SystemExit("找不到 lrelease，请先运行 uv sync")


def build_translations(target: Path) -> None:
    """把 ``.ts`` 编译成 ``.qm``，连同 ``.ts``（报告英文文字直接读 ``.ts``）放到 ``target``。"""
    target.mkdir(parents=True, exist_ok=True)
    tool = lrelease_tool()
    for ts in sorted(TRANSLATIONS.glob("*.ts")):
        shutil.copy2(ts, target / ts.name)
        if ts.stem.endswith("_zh_CN"):
            continue  # 源语言不需要 .qm
        run([str(tool), "-silent", str(ts), "-qm", str(target / f"{ts.stem}.qm")])


# ---------------------------------------------------------------------- 许可声明


def runtime_distributions() -> list[metadata.Distribution]:
    """运行时依赖的闭包（不含开发依赖和可选依赖）。"""
    from packaging.requirements import Requirement

    seen: dict[str, metadata.Distribution] = {}
    pending = ["gelinspect"]
    while pending:
        name = pending.pop()
        key = name.lower().replace("_", "-")
        if key in seen or key in EXCLUDED_DISTRIBUTIONS:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        seen[key] = dist
        for raw in dist.requires or ():
            requirement = Requirement(raw)
            if requirement.marker is not None and not requirement.marker.evaluate({"extra": ""}):
                continue
            pending.append(requirement.name)
    seen.pop("gelinspect", None)
    return sorted(seen.values(), key=lambda d: d.metadata["Name"].lower())


def license_texts(dist: metadata.Distribution) -> list[tuple[str, str]]:
    """分发包自带的许可文件（LICENSE、COPYING、NOTICE 等）。"""
    found: list[tuple[str, str]] = []
    for file in dist.files or ():
        name = Path(str(file)).name.upper()
        if not any(word in name for word in ("LICENSE", "LICENCE", "COPYING", "NOTICE")):
            continue
        if name.endswith((".PY", ".PYC", ".J2")):
            continue
        path = Path(str(dist.locate_file(file)))
        try:
            found.append((str(file), path.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return found


def license_name(dist: metadata.Distribution) -> str:
    """分发包声明的许可证。"""
    meta = dist.metadata
    expression = meta.get("License-Expression")
    if expression:
        return str(expression)
    declared = meta.get("License")
    if declared and len(declared) < 120:
        return str(declared)
    classifiers = [
        c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if "License" in c
    ]
    return "、".join(classifiers) or "见下方许可文件"


def write_notices(target: Path) -> int:
    """写第三方许可声明目录 ``licenses/``。

    Returns:
        列出的依赖数。
    """
    target.mkdir(parents=True, exist_ok=True)
    assets = PACKAGE / "ui" / "assets"
    for source in (
        PACKAGING / "licenses" / "LGPL-3.0.txt",
        PACKAGING / "licenses" / "GPL-3.0.txt",
        PACKAGING / "licenses" / "LGPL-NOTICE.md",
        assets / "fonts" / "OFL-NotoSansSC.txt",
        assets / "icons" / "LICENSE.lucide.txt",
    ):
        shutil.copy2(source, target / source.name)
    python_license = (
        Path(sys.base_prefix)
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "LICENSE.txt"
    )
    if not python_license.is_file():
        python_license = Path(sys.base_prefix) / "LICENSE.txt"  # Windows 的布局
    if python_license.is_file():
        shutil.copy2(python_license, target / "Python-LICENSE.txt")
    nuitka_dist = metadata.distribution("nuitka")
    for file in nuitka_dist.files or ():
        if Path(str(file)).name == "LICENSE-RUNTIME.txt":
            shutil.copy2(
                Path(str(nuitka_dist.locate_file(file))), target / "Nuitka-LICENSE-RUNTIME.txt"
            )
    dists = runtime_distributions()
    lines = [
        "GelInspect 第三方组件许可声明 / Third-party notices",
        "=" * 60,
        "",
        "本软件使用下列开源组件。Qt / PySide6 / Shiboken6 以 LGPL-3.0 提供，",
        "以独立的动态库（目录模式）随软件分发，可以替换，见 LGPL-NOTICE.md。",
        "字体：Noto Sans SC（SIL Open Font License 1.1）。",
        "图标：Lucide（ISC）。编译器运行库：Nuitka Runtime Library Exception（见",
        "Nuitka-LICENSE-RUNTIME.txt）。Python 运行时：PSF License（见 Python-LICENSE.txt，",
        "其中列出了 CPython 附带的第三方组件）。",
        "",
        "组件列表 / Components",
        "-" * 60,
    ]
    for dist in dists:
        lines.append(f"{dist.metadata['Name']} {dist.version}  —  {license_name(dist)}")
    lines.append("")
    for dist in dists:
        texts = license_texts(dist)
        lines += ["", "=" * 60, f"{dist.metadata['Name']} {dist.version}", "=" * 60]
        lines.append(f"License: {license_name(dist)}")
        for name, text in texts:
            lines += ["", f"--- {name} ---", text.rstrip()]
    (target / "THIRD_PARTY_NOTICES.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(dists)


# ---------------------------------------------------------------------- Nuitka


def executable_name() -> str:
    """主程序文件名。不能与包目录 ``gelinspect`` 重名（macOS 文件系统不区分大小写）。"""
    return "GelInspect" if sys.platform == "win32" else "gelinspect-app"


def nuitka_command(work: Path, jobs: int, report: Path) -> list[str]:
    """Nuitka 命令行。"""
    command = [
        sys.executable,
        "-m",
        "nuitka",
        "--mode=app-dist",
        "--assume-yes-for-downloads",
        "--enable-plugin=pyside6",
        "--include-package=gelinspect",
        "--include-package=gelinspect.infrastructure.analysis",
        "--include-package=onnxruntime",
        "--include-module=gelinspect._build_info",
        "--include-package-data=gelinspect",
        f"--output-dir={work}",
        f"--output-filename={executable_name()}",
        f"--report={report}",
        f"--jobs={jobs}",
        "--company-name=GelInspect",
        "--product-name=GelInspect",
        f"--file-version={__version__}",
        f"--product-version={__version__}",
        "--file-description=GelInspect",
        "--windows-console-mode=attach",
        "--macos-app-name=GelInspect",
        f"--macos-app-version={__version__}",
        "--macos-signed-app-name=com.gelinspect.app",
    ]
    nofollow = list(NOFOLLOW)
    command.append("--include-package=simulation")
    command.append("--nofollow-import-to=" + ",".join(nofollow))
    if (
        sys.platform == "darwin"
        and platform.machine().lower() in {"arm64", "aarch64"}
        and shutil.which("ccache") is None
    ):
        # Nuitka 自动下载的 macOS ccache 是 x86_64 版，在 Apple 芯片上会让 xcrun 失败。
        # 其他平台保留 Nuitka 对 ccache/clcache 的自动选择，复用未变化模块的 C 编译结果。
        command.append("--disable-ccache")
    command.append(str(PACKAGING / "launcher.py"))
    return command


def locate_dist(work: Path) -> tuple[Path, Path | None]:
    """Nuitka 产物：（程序目录，macOS 的 .app；其他平台为 None）。"""
    if sys.platform == "darwin":
        apps = sorted(work.glob("*.app"))
        if not apps:
            raise SystemExit(f"{work} 下没有 .app")
        return apps[0] / "Contents" / "MacOS", apps[0]
    dists = sorted(work.glob("*.dist"))
    if not dists:
        raise SystemExit(f"{work} 下没有 .dist 目录")
    return dists[0], None


def ensure_no_runtime_data(bundle: Path) -> None:
    """拒绝覆盖包含运行期数据的旧发布目录。"""
    data_dir = bundle / RUNTIME_DATA_DIRECTORY
    if data_dir.is_symlink():
        raise SystemExit(
            f"构建已停止：发布目录包含数据目录符号链接 {data_dir}；请先备份并移出数据后重试。"
        )
    try:
        entries = tuple(data_dir.iterdir()) if data_dir.is_dir() else ()
        has_data = any(
            item.name != ".keep" or not item.is_file() or item.is_symlink() for item in entries
        )
    except OSError as error:
        raise SystemExit(f"构建已停止：无法检查旧发布目录的数据 {data_dir}：{error}") from error
    if has_data:
        raise SystemExit(
            f"构建已停止：旧发布目录包含运行期数据 {data_dir}；请先备份并移出数据后重试。"
        )


# ---------------------------------------------------------------------- 数据文件


def copy_tree(source: Path, target: Path, patterns: Iterable[str]) -> None:
    """按模式复制目录里的文件，保持相对路径。"""
    for pattern in patterns:
        for path in sorted(source.rglob(pattern)):
            if "__pycache__" in path.parts:
                continue
            destination = target / path.relative_to(source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)


def _relative_demo_path(value: str, data_dir: Path) -> Path:
    """验证演示数据库媒体路径是数据目录内的相对路径。"""
    if PureWindowsPath(value).is_absolute() or Path(value).is_absolute():
        raise SystemExit(f"演示数据库中必须使用相对媒体路径：{value}")
    path = (data_dir / value.replace("\\", "/")).resolve()
    try:
        path.relative_to(data_dir.resolve())
    except ValueError as error:
        raise SystemExit(f"演示媒体路径超出 data 目录：{value}") from error
    if not path.is_file():
        raise SystemExit(f"演示数据库引用的媒体文件不存在：{value}")
    return path


def install_demo_data(source: Path, target: Path) -> None:
    """把精选演示数据库与媒体复制到发布包的 data/，并清掉本机审计和日志。"""
    source = source.expanduser().resolve()
    database = source / "gelinspect.db"
    if not database.is_file():
        raise SystemExit(f"演示数据目录中缺少 gelinspect.db：{source}")

    try:
        with sqlite3.connect(database, timeout=15) as check:
            integrity = check.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise SystemExit(f"演示数据库完整性检查失败：{integrity}")
            experiment_ids = [
                str(row[0]) for row in check.execute("SELECT experiment_id FROM experiments")
            ]
            media_paths = [str(row[0]) for row in check.execute("SELECT path FROM media_files")]
            for value in media_paths:
                _relative_demo_path(value, source)
            feature_rows = check.execute("SELECT features FROM tube_results").fetchall()
            for (raw,) in feature_rows:
                serialized = str(raw)
                if "__GELINSPECT_DATA_DIR__" in serialized or re.search(
                    r"(?i)(?:[a-z]:[\\/]|\\\\)", serialized
                ):
                    raise SystemExit("演示数据库特征中仍有绝对路径或未替换的路径占位符")
    except sqlite3.Error as error:
        raise SystemExit(f"无法读取演示数据库：{error}") from error

    target.mkdir(parents=True, exist_ok=True)
    # sqlite backup API captures a consistent snapshot even if the source DB uses WAL.
    source_db = sqlite3.connect(database, timeout=15)
    target_db = sqlite3.connect(target / "gelinspect.db")
    try:
        source_db.backup(target_db)
    finally:
        target_db.close()
        source_db.close()
    for subdir in ("images", "videos"):
        for experiment_id in experiment_ids:
            source_media = source / subdir / experiment_id
            if source_media.is_dir():
                shutil.copytree(
                    source_media,
                    target / subdir / experiment_id,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".DS_Store", "__pycache__"),
                )

    with sqlite3.connect(target / "gelinspect.db") as bundled_db:
        bundled_db.execute("PRAGMA foreign_keys = OFF")
        for table in (
            "audit_events",
            "audit_chain_head",
            "audit_chain_segments",
            "device_log",
            "temperature_log",
            "media_purge_records",
            "reports",
            "experiment_conclusions",
        ):
            bundled_db.execute(f'DELETE FROM "{table}"')
        bundled_db.execute(
            "INSERT INTO audit_chain_head (id, last_seq, last_hash) VALUES (1, 0, ?)",
            ("0" * 64,),
        )
        bundled_db.commit()
        bundled_db.execute("VACUUM")

    # Validate the copied paths too; do not create a package that needs relocation.
    for value in media_paths:
        _relative_demo_path(value, target)


def install_data(app_dir: Path, staging: Path, demo_data_dir: Path | None = None) -> None:
    """复制发布资源，并可把可移植演示数据库与媒体放进默认 data/ 目录。"""
    # Alembic 运行时按文件加载 env.py 和 versions/*.py，只编译进主程序不够。
    copy_tree(
        MIGRATIONS,
        app_dir / "gelinspect" / "infrastructure" / "db" / "migrations",
        ("*.py", "*.mako"),
    )
    shutil.copytree(staging / "translations", app_dir / "translations", dirs_exist_ok=True)
    install_camera_sdk(app_dir)
    config_dir = app_dir / "config"
    config_dir.mkdir(exist_ok=True)
    # Windows portable builds use app_dir/data as their default runtime data directory.
    data_dir = app_dir / RUNTIME_DATA_DIRECTORY
    data_dir.mkdir(exist_ok=True)
    if demo_data_dir is None:
        (data_dir / ".keep").touch()
    else:
        (data_dir / ".keep").unlink(missing_ok=True)
        install_demo_data(demo_data_dir, data_dir)
    config = {key: value for key, value in DEFAULT_CONFIG.items() if key != "data_dir"}
    if sys.platform == "win32":
        # Resolve the default from the executable bundle location at runtime so
        # a portable folder can be moved without retaining the build machine path.
        config["data_dir"] = RUNTIME_DATA_DIRECTORY
    config["security"] = {"key_protection": "app", "integrity_check": True}
    import yaml

    text = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    (config_dir / "gelinspect.yaml").write_text(text, encoding="utf-8")
    (config_dir / "config.example.yaml").write_text(text, encoding="utf-8")
    simulation_dir = app_dir / "simulation"
    simulation_dir.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "simulation" / "analyzer.example.yaml", simulation_dir)

    analyzer_onnx_src = PACKAGING / "config" / "analyzer.yolo_onnx.yaml"
    if analyzer_onnx_src.is_file():
        shutil.copy2(analyzer_onnx_src, config_dir / "analyzer.yolo_onnx.yaml")
    prod_src = PACKAGING / "config" / "production.yaml"
    if prod_src.is_file():
        prod_raw = yaml.safe_load(prod_src.read_text(encoding="utf-8"))
        if isinstance(prod_raw, dict):
            prod_cfg = {k: v for k, v in prod_raw.items() if k != "data_dir"}
            analysis_sec = prod_cfg.get("analysis")
            if isinstance(analysis_sec, dict):
                analysis_sec["config_path"] = "config/analyzer.yolo_onnx.yaml"
            prod_cfg["security"] = {"key_protection": "app", "integrity_check": True}
            prod_text = yaml.safe_dump(prod_cfg, allow_unicode=True, sort_keys=False)
            (config_dir / "production.yaml").write_text(prod_text, encoding="utf-8")

    ckpt_src = ROOT / "ckpt"
    if ckpt_src.is_dir():
        onnx_files = sorted(p for p in ckpt_src.glob("*.onnx") if p.is_file())
        if onnx_files:
            ckpt_dst = app_dir / "ckpt"
            ckpt_dst.mkdir(exist_ok=True)
            for onnx_file in onnx_files:
                shutil.copy2(onnx_file, ckpt_dst / onnx_file.name)


def install_camera_sdk(app_dir: Path) -> None:
    """随 Windows 发布包复制当前架构的本地 MVS 运行库及其依赖。"""
    if sys.platform != "win32":
        return
    arch = "Win64_x64" if sys.maxsize > 2**32 else "Win32_i86"
    source = ROOT / "sdk" / arch
    if not (source / "MvCameraControl.dll").is_file():
        raise SystemExit(f"缺少本地海康 SDK：{source}；请按 sdk/README.md 复制运行库后重试")
    shutil.copytree(source, app_dir / "sdk" / arch, dirs_exist_ok=True)


def check_backend_included(app_dir: Path, report: Path) -> None:
    """确认单一发布包内包含固定替代后端。"""
    text = report.read_text(encoding="utf-8")
    if not ('name="simulation' in text or "name='simulation" in text):
        raise SystemExit("编译报告里没有固定替代后端模块")
    if not (app_dir / "simulation").exists():
        raise SystemExit("发布包缺少固定替代后端资源")


# ---------------------------------------------------------------------- 签名与打包


def adhoc_sign(app: Path, added: Sequence[Path]) -> None:
    """macOS：给构建后加入的数据文件补 ad-hoc 签名，再重新封装整个包。

    Nuitka 把数据文件放在 ``Contents/MacOS`` 里，并逐个签名（非 Mach-O 文件的签名存在扩展属性里，
    不改文件内容，所以不影响清单里的哈希）。我们后加的迁移脚本、翻译、配置、许可声明和清单
    也要这样签，否则外层签名会报“code object is not signed at all”。
    """
    for start in range(0, len(added), 200):
        run(["codesign", "--force", "--sign", "-", *map(str, added[start : start + 200])])
    run(["codesign", "--force", "--sign", "-", "--identifier", "com.gelinspect.app", str(app)])
    run(["codesign", "--verify", "--deep", "--strict", str(app)])


def regular_files(root: Path) -> set[Path]:
    """目录里的普通文件（不跟随符号链接）。"""
    return {p for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


def make_archive(dist_dir: Path, bundle: Path, base_name: str) -> Path:
    """打包：macOS 先试 .dmg，失败用 .zip；其他平台 .zip。"""
    if sys.platform == "darwin":
        dmg = dist_dir / f"{base_name}.dmg"
        dmg.unlink(missing_ok=True)
        completed = subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                bundle.stem,
                "-srcfolder",
                str(bundle),
                "-ov",
                "-format",
                "UDZO",
                str(dmg),
            ],
            check=False,
        )
        if completed.returncode == 0 and dmg.is_file():
            return dmg
        log("hdiutil 打包失败，改用 zip")
        archive = dist_dir / f"{base_name}.zip"
        archive.unlink(missing_ok=True)
        run(["ditto", "-c", "-k", "--keepParent", str(bundle), str(archive)])
        return archive
    archive = shutil.make_archive(str(dist_dir / base_name), "zip", bundle.parent, bundle.name)
    return Path(archive)


def tree_size(path: Path) -> int:
    """目录的总字节数。"""
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def sha256(path: Path) -> str:
    """文件的 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------- 主流程


def build(args: argparse.Namespace) -> dict[str, object]:
    """执行一次构建，返回构建报告。"""
    started = time.monotonic()
    tag = platform_tag()
    base_name = f"GelInspect-{__version__}-{tag}"
    work = ROOT / "build" / "release"
    dist_dir = ROOT / "dist"
    bundle = dist_dir / "GelInspect.app" if sys.platform == "darwin" else dist_dir / "GelInspect"
    dist_dir.mkdir(exist_ok=True)
    ensure_no_runtime_data(bundle)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    build_id = f"{datetime.now(UTC):%Y%m%d%H%M%S}-{git_revision()}"
    private_key, public_hex = manifest_key(
        args.manifest_key or os.environ.get("GELINSPECT_MANIFEST_KEY")
    )
    envelope_version, envelope_secrets = resolve_build_key_envelope(
        secret=args.key_envelope_secret or os.environ.get("GELINSPECT_KEY_ENVELOPE_SECRET"),
        version=args.key_envelope_version or os.environ.get("GELINSPECT_KEY_ENVELOPE_VERSION"),
        secrets_json=args.key_envelope_secrets or os.environ.get("GELINSPECT_KEY_ENVELOPE_SECRETS"),
        allow_dev=args.allow_dev_key_secret,
    )
    staging = work / "staging"
    log(f"单一构建，平台 {tag}，构建 {build_id}")
    build_translations(staging / "translations")
    write_build_info(
        build_id,
        public_hex,
        key_envelope_version=envelope_version,
        key_envelope_secrets=envelope_secrets,
    )
    report = work / "compilation-report.xml"
    env = dict(os.environ)
    env.setdefault("NUITKA_CACHE_DIR", str(ROOT / "build" / "nuitka-cache"))
    try:
        compile_started = time.monotonic()
        run(nuitka_command(work / "nuitka", args.jobs, report), env=env)
        compile_s = time.monotonic() - compile_started
    finally:
        BUILD_INFO.unlink(missing_ok=True)
    app_dir, app_bundle = locate_dist(work / "nuitka")
    nuitka_files = regular_files(app_dir)
    install_data(app_dir, staging, demo_data_dir=args.demo_data_dir)
    components = write_notices(app_dir / "licenses")
    check_backend_included(app_dir, report)
    if args.demo_data_dir is None:
        ensure_no_runtime_data(app_dir)

    # 产物改名并移到 dist/
    if bundle.exists():
        # 编译期间旧程序仍可能被启动；删除前复核，避免误删新写入的数据。
        ensure_no_runtime_data(bundle)
        shutil.rmtree(bundle)
    shutil.move(str(app_bundle or app_dir), str(bundle))
    previous_dir = app_dir
    app_dir = bundle / "Contents" / "MacOS" if app_bundle is not None else bundle
    nuitka_files = {app_dir / p.relative_to(previous_dir) for p in nuitka_files}

    exclude = [RUNTIME_DATA_DIRECTORY]
    if sys.platform == "darwin":
        exclude.append(executable_name())
    count = build_manifest(
        app_dir,
        private_key,  # type: ignore[arg-type]
        version=__version__,
        build_id=build_id,
        exclude=exclude,
    )
    if sys.platform == "darwin":
        adhoc_sign(bundle, sorted(regular_files(app_dir) - nuitka_files))
    check = verify_manifest(app_dir, public_hex)
    if not check.ok:
        raise SystemExit(f"清单自检失败：{check.summary()}")
    archive = None if args.no_archive else make_archive(dist_dir, bundle, base_name)
    elapsed = time.monotonic() - started
    result: dict[str, object] = {
        "platform": tag,
        "version": __version__,
        "build_id": build_id,
        "bundle": str(bundle.relative_to(ROOT)),
        "bundle_bytes": tree_size(bundle),
        "archive": None if archive is None else str(archive.relative_to(ROOT)),
        "archive_bytes": None if archive is None else archive.stat().st_size,
        "archive_sha256": None if archive is None else sha256(archive),
        "manifest_files": count,
        "manifest": [MANIFEST_FILE, SIGNATURE_FILE],
        "third_party_components": components,
        "compile_seconds": round(compile_s, 1),
        "total_seconds": round(elapsed, 1),
        "python": platform.python_version(),
    }
    (dist_dir / "build-report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="构建 GelInspect 当前平台的发布包")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4, help="并行编译数")
    parser.add_argument(
        "--manifest-key",
        help="清单签名用的 Ed25519 私钥 PEM（默认每次构建临时生成；"
        "也可用环境变量 GELINSPECT_MANIFEST_KEY）",
    )
    parser.add_argument(
        "--key-envelope-secret",
        help="编译进程序的应用信封密钥（至少 32 字符，用于跨机解密 data/keys/；"
        "也可用环境变量 GELINSPECT_KEY_ENVELOPE_SECRET）",
    )
    parser.add_argument(
        "--key-envelope-version",
        help="应用信封密钥生效版本号（默认 v1；也可用环境变量 GELINSPECT_KEY_ENVELOPE_VERSION）",
    )
    parser.add_argument(
        "--key-envelope-secrets",
        help='多版本应用信封密钥表 JSON（如 {"v1":"...","v2":"..."}，用于轮换；'
        "也可用环境变量 GELINSPECT_KEY_ENVELOPE_SECRETS）",
    )
    parser.add_argument(
        "--allow-dev-key-secret",
        action="store_true",
        help="未提供应用信封密钥时允许注入开发占位密钥（仅用于本地试构建，严禁正式发布）",
    )
    parser.add_argument("--no-archive", action="store_true", help="只生成目录或 .app，不打包")
    parser.add_argument(
        "--demo-data-dir",
        type=Path,
        help="将指定的可移植演示 data/（数据库和相对路径媒体）内置到 Windows 发布包",
    )
    args = parser.parse_args(argv)
    if args.demo_data_dir is not None and sys.platform != "win32":
        parser.error("--demo-data-dir 目前只用于 Windows 发布包；macOS 默认数据目录位于用户目录")
    build(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
