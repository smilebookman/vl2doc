"""命令行入口：``python -m docparser.service`` 启动 FastAPI 服务。"""

from __future__ import annotations

import uvicorn

from .config import load_project_config


def main() -> None:
    """读取 .env 配置并启动 uvicorn。"""
    project_config = load_project_config()
    config = project_config.service
    uvicorn.run("docparser.service.app:app", host=config.host, port=config.port)


if __name__ == "__main__":
    main()
