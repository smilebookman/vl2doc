"""Word 链路 Markdown 中相邻拆分 HTML 表格的合并。"""

from __future__ import annotations

import logging
import re

from markdown_it import MarkdownIt

from ..postprocess.table_merge import (
    MAX_HEADER_ROWS,
    is_continuation_text,
    try_merge_tables,
)

logger = logging.getLogger(__name__)

_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.IGNORECASE | re.DOTALL)
_TABLE_OPEN_RE = re.compile(r"<table\b", re.IGNORECASE)
_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")

__all__ = ["MAX_HEADER_ROWS", "merge_adjacent_tables"]


def _gfm_tables_to_html(markdown: str) -> str:
    """把 Markdown 管道表转为 HTML 表，统一交给共享的表格合并规则。"""
    if "|" not in markdown:
        return markdown
    parser = MarkdownIt("commonmark").enable("table")
    tokens = parser.parse(markdown)
    ranges = [token.map for token in tokens if token.type == "table_open" and token.map]
    if not ranges:
        return markdown
    lines = markdown.splitlines(keepends=True)
    for start, end in reversed(ranges):
        block = "".join(lines[start:end])
        rendered = parser.render(block).strip()
        if not rendered:
            continue
        lines[start:end] = [rendered + ("\n" if end < len(lines) else "")]
    return "".join(lines)


def _is_merge_separator(text: str) -> bool:
    """两表之间仅空白或单个续表 caption 段落时允许尝试合并。"""
    stripped = text.strip()
    if not stripped:
        return True
    paragraphs = _PARAGRAPH_SPLIT_RE.split(stripped)
    return len(paragraphs) == 1 and is_continuation_text(paragraphs[0].strip())


def _has_nested_table(html: str) -> bool:
    """片段中是否包含嵌套表格。

    Word（doc2md）输出的是扁平 HTML 表格；共享规则按后代节点收集 ``tr``/``td``，
    遇到嵌套表会将其展开。这里保守跳过，保持原表结构不被重排。
    """
    return len(_TABLE_OPEN_RE.findall(html)) > 1


def _try_merge(prev_html: str, curr_html: str) -> str | None:
    """复用共享跨页规则尝试合并相邻两表。"""
    if _has_nested_table(prev_html) or _has_nested_table(curr_html):
        return None
    return try_merge_tables(
        prev_html,
        curr_html,
        reject_header_like_first_row=True,
    )


def merge_adjacent_tables(markdown: str) -> str:
    """合并 Markdown 中相邻（仅空白或续表 caption 分隔）的拆分 HTML 表格。

    未发生任何合并时原样返回输入字符串（不重新序列化）。
    """
    if not markdown:
        return markdown
    markdown = _gfm_tables_to_html(markdown)
    matches = list(_TABLE_RE.finditer(markdown))
    if len(matches) < 2:
        return markdown
    tokens: list[list[str]] = []
    cursor = 0
    for match in matches:
        tokens.append(["text", markdown[cursor : match.start()]])
        tokens.append(["table", match.group(0)])
        cursor = match.end()
    tokens.append(["text", markdown[cursor:]])

    out: list[list[str]] = []
    merged_any = False
    for kind, payload in tokens:
        if kind == "text":
            out.append([kind, payload])
            continue
        if (
            len(out) >= 2
            and out[-1][0] == "text"
            and out[-2][0] == "table"
            and _is_merge_separator(out[-1][1])
        ):
            merged = _try_merge(out[-2][1], payload)
            if merged is not None:
                out[-2][1] = merged
                out.pop()
                merged_any = True
                logger.debug("合并相邻拆分表格")
                continue
        out.append([kind, payload])
    if not merged_any:
        return markdown
    return "".join(payload for _kind, payload in out)
