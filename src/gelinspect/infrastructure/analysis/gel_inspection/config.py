"""部署配置：模型路径、输出根目录等"""
from __future__ import annotations
import os
from pathlib import Path

import yaml

# 代码兜底常量：仅当环境变量和配置文件都没有时才用
DEFAULT_MODEL_PATH = "export/gel-seg-v1.onnx"
DEFAULT_OUTPUT_DIR = "runs/inspection"

# 配置文件位置：项目根目录下的 config.yaml，可用环境变量覆盖
CONFIG_FILE = Path(os.environ.get("GEL_CONFIG_FILE", "config.yml"))


def load_config() -> dict:
    """读取 config.yml；不存在则返回空 dict"""
    if not CONFIG_FILE.exists():
        return {}
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def resolve_model_path(explicit = None):
    """
    按优先级解析模型路径：
    显式传参 > 环境变量 > 配置文件 > 代码常量
    """
    if explicit:
        return explicit

    env = os.environ.get("GEL_MODEL_PATH")
    if env:
        return env

    cfg = load_config().get("model", {})
    if cfg.get("path"):
        return cfg["path"]

    return DEFAULT_MODEL_PATH


def resolve_output_dir(explicit: str | None = None) -> str:
    """解析输出根目录"""
    if explicit:
        return explicit

    env = os.environ.get("GEL_OUTPUT_DIR")
    if env:
        return env

    cfg = load_config().get("output", {})
    if cfg.get("dir"):
        return cfg["dir"]

    return DEFAULT_OUTPUT_DIR
