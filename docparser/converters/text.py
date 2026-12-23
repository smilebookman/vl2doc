"""官方 doc2md 未覆盖的文本类格式转换：txt/csv/tsv/md/html。"""

from __future__ import annotations

import csv
import io
import re

from bs4 import BeautifulSoup

from ..output.html import sanitize_html
from ..output.markdown import MarkdownResult

_INLINE_ESCAPE_RE = re.compile(r"([\\`*_\[\]<>])")
_LINE_PREFIX_RE = re.compile(r"^(\s*)(#+|>|[-+])")
_LINE_NUMBER_RE = re.compile(r"^(\s*\d+)(\.)")


def decode_text_bytes(data: bytes) -> str:
    """按常见中文/Unicode 编码依次尝试解码文本字节。"""
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "big5", "utf-16"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def escape_markdown_text(text: str) -> str:
    """对纯文本做 Markdown 转义（行内特殊符号与行首块级标记）。"""
    escaped = _INLINE_ESCAPE_RE.sub(r"\\\1", text)
    lines = []
    for line in escaped.split("\n"):
        line = _LINE_PREFIX_RE.sub(r"\1\\\2", line)
        line = _LINE_NUMBER_RE.sub(r"\1\\\2", line)
        lines.append(line)
    return "\n".join(lines)


def convert_txt(data: bytes) -> MarkdownResult:
    """纯文本 → 按空行分段并转义的 Markdown 段落。"""
    text = decode_text_bytes(data).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return MarkdownResult(markdown="", source_format="txt")
    paragraphs = [re.sub(r"\s+", " ", part).strip() for part in re.split(r"\n\s*\n+", text)]
    paragraphs = [escape_markdown_text(p) for p in paragraphs if p]
    return MarkdownResult(markdown="\n\n".join(paragraphs), source_format="txt")


def _detect_delimiter(text: str, suffix: str) -> str:
    """tsv 固定用制表符；csv 用第一行非空文本嗅探分隔符，失败回退逗号。"""
    if suffix == "tsv":
        return "\t"
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    try:
        return csv.Sniffer().sniff(first_line, delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _format_cell(cell: str) -> str:
    """表格单元格转义：换行变 <br>，竖线转义。"""
    cell = cell.replace("\r\n", "\n").replace("\r", "\n")
    return cell.replace("\n", "<br>").replace("|", "\\|")


def convert_delimited(data: bytes, *, suffix: str) -> MarkdownResult:
    """csv/tsv → GFM 管道表（首行作表头，列数对齐，空行丢弃）。"""
    text = decode_text_bytes(data).lstrip("\ufeff")
    delimiter = _detect_delimiter(text, suffix)
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        return MarkdownResult(markdown="", source_format=suffix)
    ncols = max(len(row) for row in rows)
    padded = [row + [""] * (ncols - len(row)) for row in rows]
    header = "| " + " | ".join(_format_cell(c) for c in padded[0]) + " |"
    separator = "| " + " | ".join("---" for _ in padded[0]) + " |"
    body = ["| " + " | ".join(_format_cell(c) for c in row) + " |" for row in padded[1:]]
    return MarkdownResult(markdown="\n".join([header, separator, *body]), source_format=suffix)


def convert_markdown_bytes(data: bytes) -> MarkdownResult:
    """Markdown 输入原样透传。"""
    return MarkdownResult(markdown=decode_text_bytes(data), source_format="md")


def convert_html(data: bytes) -> MarkdownResult:
    """HTML 输入：取 title 与 body 内部 HTML，清洗后作为 Markdown 的 HTML 块。"""
    soup = BeautifulSoup(decode_text_bytes(data), "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    inner = soup.body.decode_contents() if soup.body is not None else str(soup)
    return MarkdownResult(markdown=sanitize_html(inner), title=title, source_format="html")
