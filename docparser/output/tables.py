"""精简最终 Markdown 输出中的 HTML 表格标签与样式属性。"""

from __future__ import annotations

import logging
import re

from bs4 import BeautifulSoup, Comment, Tag
from markdown_it import MarkdownIt

logger = logging.getLogger(__name__)

_TABLE_SCAN_RE = re.compile(r"<table\b[^>]*>|</table\s*>", re.IGNORECASE)
_KEEP_TAGS = frozenset(
    {
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
    }
)
_DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "iframe",
        "object",
        "embed",
        "template",
        "form",
        "input",
        "button",
        "textarea",
        "select",
        "noscript",
        "svg",
        "link",
        "meta",
        "base",
    }
)
_ALLOWED_ATTRS = {
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan"}),
}


def _find_table_spans(text: str) -> list[tuple[int, int]]:
    """查找顶层 table 的源码区间，支持嵌套 table，忽略未闭合片段。"""
    spans: list[tuple[int, int]] = []
    depth = 0
    start: int | None = None
    for match in _TABLE_SCAN_RE.finditer(text):
        if match.group(0).lower().startswith("</"):
            if depth == 0:
                continue
            depth -= 1
            if depth == 0 and start is not None:
                spans.append((start, match.end()))
                start = None
        else:
            if depth == 0:
                start = match.start()
            depth += 1
    return spans


def _clean_attrs(tag: Tag) -> None:
    allowed = _ALLOWED_ATTRS.get(tag.name.lower(), frozenset())
    for attr_name in list(tag.attrs):
        if attr_name.lower() not in allowed:
            del tag.attrs[attr_name]


def _clean_table_html(table_html: str) -> str:
    soup = BeautifulSoup(table_html, "html.parser")
    table = soup.find("table")
    if table is None:
        return table_html

    def clean_children(node: Tag) -> None:
        for child in list(node.children):
            if isinstance(child, Comment):
                child.extract()
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in _DROP_TAGS:
                child.decompose()
                continue
            if name == "br":
                child.replace_with(" ")
                continue
            clean_children(child)
            if name not in _KEEP_TAGS:
                child.unwrap()
                continue
            _clean_attrs(child)

    clean_children(table)
    _clean_attrs(table)
    return str(table)


def _clean_tables_in_block(block: str) -> str:
    spans = _find_table_spans(block)
    if not spans:
        return block
    pieces: list[str] = []
    cursor = 0
    for start, end in spans:
        pieces.append(block[cursor:start])
        original = block[start:end]
        try:
            cleaned = _clean_table_html(original)
            if "<table" not in cleaned.lower():
                cleaned = original
        except Exception:
            logger.warning("清理 Markdown 表格失败，保留原始表格", exc_info=True)
            cleaned = original
        pieces.append(cleaned)
        cursor = end
    pieces.append(block[cursor:])
    return "".join(pieces)


def clean_markdown_tables(markdown: str) -> str:
    """只精简最终 Markdown 中的 HTML 表格，不改动代码块和表格外内容。"""
    if not markdown or "<table" not in markdown.lower():
        return markdown
    parser = MarkdownIt("commonmark", {"html": True})
    tokens = parser.parse(markdown)
    lines = markdown.splitlines(keepends=True)
    replacements: list[tuple[int, int, str]] = []
    for token in tokens:
        if token.type != "html_block" or not token.map:
            continue
        start, end = token.map
        block = "".join(lines[start:end])
        if "<table" not in block.lower():
            continue
        cleaned = _clean_tables_in_block(block)
        if cleaned != block:
            replacements.append((start, end, cleaned))
    for start, end, cleaned in reversed(replacements):
        lines[start:end] = [cleaned]
    return "".join(lines)
