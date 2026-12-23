"""转换 worker 子进程入口函数。

本模块只包含可由 ``spawn`` 子进程重新导入的顶层函数，不导入 FastAPI
应用模块，也不访问任务目录或持久化状态。
"""

from __future__ import annotations

from .. import api
from ..converters import pdf_native


def warm_up_worker() -> dict[str, str]:
    """在 worker 子进程内加载并常驻版面模型。"""
    pdf_native.warm_up_layout_model()
    return {"layout_model": "loaded"}


def convert_worker(
    payload: bytes,
    *,
    file_name: str,
    output_format: str,
    max_pages: int | None,
    extract_seals: bool,
    pdf_mode: str,
) -> str:
    """在 worker 子进程内执行一次同步转换并返回结果字符串。"""
    return api.convert(
        payload,
        file_name=file_name,
        output_format=output_format,
        max_pages=max_pages,
        extract_seals=extract_seals,
        pdf_mode=pdf_mode,
    )
