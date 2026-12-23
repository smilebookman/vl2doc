"""docx/xlsx/pptx → 官方 paddleocr.doc2md_convert → MarkdownResult。"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from ..output.markdown import MarkdownResult
from .word_tables import merge_adjacent_tables


def _doc2md_convert(path: str) -> Any:
    """延迟导入官方 doc2md_convert，便于测试 monkeypatch。"""
    from paddleocr import doc2md_convert

    return doc2md_convert(path)


def convert_office(data: bytes, *, fmt: str) -> MarkdownResult:
    """Office 文档 bytes → 官方 doc2md → MarkdownResult。"""
    if fmt not in ("docx", "xlsx", "pptx"):
        raise ValueError(f"不支持的 Office 格式: {fmt}")
    try:
        with tempfile.TemporaryDirectory(prefix="vl2doc_office_") as td:
            src = Path(td) / f"input.{fmt}"
            src.write_bytes(data)
            res = _doc2md_convert(str(src))
        markdown = str(getattr(res, "markdown", "") or "")
        images = dict(getattr(res, "images", None) or {})
        title = str(getattr(res, "title", "") or "")
        if fmt == "docx":
            markdown = merge_adjacent_tables(markdown)
        return MarkdownResult(markdown=markdown, images=images, title=title, source_format=fmt)
    except Exception as exc:
        raise ValueError(f"解析 {fmt} 文件失败: {exc}") from exc
