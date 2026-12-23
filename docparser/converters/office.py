"""Office/ODF/RTF → DocVortex 原生解析与公共 Markdown renderer → MarkdownResult。"""

from __future__ import annotations

from typing import Any

from ..output.markdown import MarkdownResult
from .word_tables import merge_adjacent_tables

OFFICE_FORMATS = frozenset(
    {
        "doc",
        "docx",
        "xls",
        "xlsx",
        "ppt",
        "pptx",
        "rtf",
        "odt",
        "ods",
        "odp",
    }
)
_WORD_FORMATS = frozenset({"doc", "docx", "rtf", "odt"})


def _parse_office(data: bytes, fmt: str) -> Any:
    """延迟导入并用 DocVortex 原生模型解析 Office/ODF/RTF。"""
    import docvortex

    return docvortex.parse(data, file_suffix=fmt)


def _render_office_markdown(parsed: Any) -> Any:
    """延迟导入 DocVortex 公共 API，把 Middle JSON 渲染为 Markdown。"""
    from docvortex.api import render as render_document
    from docvortex.render import RenderFormat

    return render_document(
        parsed.middle_json,
        RenderFormat.MARKDOWN,
        assets=parsed.assets,
    )


def convert_office(data: bytes, *, fmt: str) -> MarkdownResult:
    """Office 文档 bytes → DocVortex 原生解析与 Markdown → MarkdownResult。"""
    if fmt not in OFFICE_FORMATS:
        raise ValueError(f"不支持的 Office 格式: {fmt}")
    try:
        parsed = _parse_office(data, fmt)
        replacements = {}
        if fmt in _WORD_FORMATS:
            from .office_images import prepare_word_table_images

            replacements = prepare_word_table_images(parsed)
        artifact = _render_office_markdown(parsed)
        markdown = artifact.content.decode("utf-8")
        images = dict(artifact.assets)
        if replacements:
            from .office_images import replace_image_markdown

            for image_path, replacement in replacements.items():
                markdown = replace_image_markdown(markdown, image_path, replacement.markdown)
                images.update(replacement.images)
        if fmt in _WORD_FORMATS:
            markdown = merge_adjacent_tables(markdown)
        return MarkdownResult(
            markdown=markdown,
            images=images,
            title="",
            source_format=fmt,
            page_count=None,
        )
    except Exception as exc:
        raise ValueError(f"解析 {fmt} 文件失败: {exc}") from exc
