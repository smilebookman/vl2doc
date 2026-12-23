"""命令行入口：``python -m docparser.service`` 启动 FastAPI 服务。"""

from __future__ import annotations

import uvicorn

from .config import load_project_config
from .logging_config import configure_service_logging, log_service_device


def main() -> None:
    """读取 .env 配置并启动 uvicorn。"""
    project_config = load_project_config()
    config = project_config.service
    configure_service_logging(verbose=config.verbose_logs)
    log_service_device(project_config)
    uvicorn.run(
        "docparser.service.app:app",
        host=config.host,
        port=config.port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
