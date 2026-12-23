"""服务配置兼容导出；真实配置加载位于 :mod:`docparser.config`。"""

from __future__ import annotations

from ..config import (
    EngineConfig,
    OcrConfig,
    ProjectConfig,
    ServiceConfig,
    load_project_config,
)

__all__ = [
    "EngineConfig",
    "OcrConfig",
    "ProjectConfig",
    "ServiceConfig",
    "load_project_config",
]
