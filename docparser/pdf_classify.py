"""PDF 文本层/扫描判型（供 ``pdf_mode=auto`` 路由使用）。

判型只读取 PDF 文本层元数据与少量文本，不渲染整页图像，也不调用 OCR：

- 每页清理后（去空白）的有效字符均值 ``< MIN_CHARS_PER_PAGE`` → ``low_chars``；
- 抽样页页面纵横比 ``> MAX_PAGE_ASPECT_RATIO`` → ``extreme_aspect_ratio``；
- 控制字符/私有区字符/替换字符占非空白字符比例
  ``>= MAX_INVALID_CHAR_RATIO`` → ``invalid_chars``；
- ``FPDFText_GetUnicode`` 返回 0（缺 ToUnicode 映射）的字符比例
  ``>= MAX_UNICODE_MAP_ERROR_RATIO`` → ``unicode_map_error``；
- 只要有一条判据命中就判为 ``ocr``，否则 ``txt``。

``reasons`` 固定按上述顺序收录（即 ``low_chars``、``extreme_aspect_ratio``、
``invalid_chars``、``unicode_map_error``）。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Literal

import pypdfium2 as pdfium

MAX_SAMPLE_PAGES = 10
MIN_CHARS_PER_PAGE = 50
MAX_PAGE_ASPECT_RATIO = 10.0
MAX_INVALID_CHAR_RATIO = 0.03
MAX_UNICODE_MAP_ERROR_RATIO = 0.04

_INVALID_CHAR_CATEGORIES = frozenset({"Cc", "Co", "Cs"})


@dataclass(frozen=True)
class PdfClassification:
    mode: Literal["txt", "ocr"]
    reasons: tuple[str, ...]
    sampled_pages: tuple[int, ...]
    avg_chars: float


def sample_page_indices(
    page_count: int,
    *,
    max_pages: int | None = None,
    max_sample: int = MAX_SAMPLE_PAGES,
) -> list[int]:
    """返回升序、不重复的抽样页下标。

    先用 ``max_pages`` 把页范围截断为前 N 页；页数不超过 ``max_sample``
    时全取，否则在范围内均匀采样（含首尾页）。
    """
    limit = page_count if max_pages is None else min(page_count, max_pages)
    if limit <= 0 or max_sample <= 0:
        return []
    if limit <= max_sample:
        return list(range(limit))
    if max_sample == 1:
        return [0]
    last = limit - 1
    step = last / (max_sample - 1)
    return [int(index * step + 0.5) for index in range(max_sample)]


def _is_invalid_char(char: str) -> bool:
    return char == "\ufffd" or unicodedata.category(char) in _INVALID_CHAR_CATEGORIES


def _analyse_page(page: pdfium.PdfPage) -> tuple[int, int, int, int, bool]:
    """返回 ``(有效字符数, 无效字符数, 字符总数, 零映射字符数, 纵横比异常)``。"""
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range()
        char_count = textpage.count_chars()
        get_unicode = pdfium.raw.FPDFText_GetUnicode
        raw_textpage = textpage.raw
        zero_mapped = sum(1 for index in range(char_count) if get_unicode(raw_textpage, index) == 0)
    finally:
        textpage.close()

    visible_chars = [char for char in text if not char.isspace()]
    invalid_chars = sum(1 for char in visible_chars if _is_invalid_char(char))

    width, height = page.get_size()
    short_side = min(width, height)
    extreme_aspect = short_side <= 0 or max(width, height) / short_side > MAX_PAGE_ASPECT_RATIO
    return (
        len(visible_chars),
        invalid_chars,
        char_count,
        zero_mapped,
        extreme_aspect,
    )


def classify_pdf(data: bytes, *, max_pages: int | None = None) -> PdfClassification:
    """按文本层判据把 PDF 判为 ``txt``（原生快速路径）或 ``ocr``。"""
    try:
        document = pdfium.PdfDocument(data)
        try:
            indices = sample_page_indices(len(document), max_pages=max_pages)
            total_chars = 0
            total_invalid = 0
            total_unicode_chars = 0
            total_zero_mapped = 0
            extreme_aspect = False
            for index in indices:
                page = document[index]
                try:
                    chars, invalid, char_count, zero_mapped, page_extreme = _analyse_page(page)
                finally:
                    page.close()
                total_chars += chars
                total_invalid += invalid
                total_unicode_chars += char_count
                total_zero_mapped += zero_mapped
                extreme_aspect = extreme_aspect or page_extreme
        finally:
            document.close()
    except Exception as exc:
        raise ValueError(f"PDF 文件无法解析: {exc}") from exc

    avg_chars = total_chars / len(indices) if indices else 0.0
    invalid_ratio = total_invalid / total_chars if total_chars else 0.0
    unicode_map_error_ratio = (
        total_zero_mapped / total_unicode_chars if total_unicode_chars else 0.0
    )

    reasons: list[str] = []
    if avg_chars < MIN_CHARS_PER_PAGE:
        reasons.append("low_chars")
    if extreme_aspect:
        reasons.append("extreme_aspect_ratio")
    if invalid_ratio >= MAX_INVALID_CHAR_RATIO:
        reasons.append("invalid_chars")
    if unicode_map_error_ratio >= MAX_UNICODE_MAP_ERROR_RATIO:
        reasons.append("unicode_map_error")

    return PdfClassification(
        mode="ocr" if reasons else "txt",
        reasons=tuple(reasons),
        sampled_pages=tuple(indices),
        avg_chars=avg_chars,
    )


def validate_pdf(data: bytes) -> None:
    """确认输入可被 pypdfium2 打开且至少包含一页；失败抛 ValueError。"""
    try:
        document = pdfium.PdfDocument(data)
    except Exception as exc:
        raise ValueError(f"PDF 文件无法解析: {exc}") from exc
    try:
        if len(document) <= 0:
            raise ValueError("PDF 文件没有页面")
    finally:
        document.close()
