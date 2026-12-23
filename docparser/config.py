"""vl2doc 配置：基于 pydantic-settings 的 .env / .env.local 加载与校验。"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]
ENV_FILES = (ROOT / ".env", ROOT / ".env.local")


class ServiceConfig(BaseModel):
    """FastAPI 服务的监听、上传、并发与鉴权配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    max_upload_mb: int = Field(default=256, ge=1)
    max_concurrent_requests: int = Field(default=2, ge=1)
    api_key: str | None = None
    verbose_logs: bool = False


class OcrConfig(BaseModel):
    """OpenAI 兼容 OCR/VL 服务与 PaddleOCR-VL 管线配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    server_url: str = "http://127.0.0.1:1234"
    model_name: str = ""
    backend: str = "mlx-vlm-server"
    pipeline_version: str = "v1.8"
    max_concurrency: int = Field(default=8, ge=1)
    api_key: str | None = None


class EngineConfig(BaseModel):
    """OCR 管线的后处理、表格合并与本地设备配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    use_doc_postprocess: bool = False
    table_merge: bool = True
    device: str | None = None


class ProjectConfig(BaseSettings):
    """从 .env、.env.local 及环境变量加载的项目配置。"""

    model_config = SettingsConfigDict(
        env_prefix="VL2DOC_",
        env_nested_delimiter="__",
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="forbid",
        frozen=True,
    )

    service: ServiceConfig = Field(default_factory=ServiceConfig)
    ocr: OcrConfig = Field(default_factory=OcrConfig)
    engine: EngineConfig = Field(default_factory=EngineConfig)


def load_project_config() -> ProjectConfig:
    """返回当前进程使用的一份项目配置。"""
    return ProjectConfig()
