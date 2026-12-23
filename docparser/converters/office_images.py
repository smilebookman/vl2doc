"""Word 内嵌图片的版面预判与表格图片转换。

思路对齐 MinerU/现有 PDF 路径的 layout-first 路由：先用版面模型区分
``table`` 与普通 ``image``/``chart``，只有表格图片才交给 PaddleOCR-VL 的
完整页面 OCR；普通图片继续保留原始 ImageBlock。
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from . import pdf_native

logger = logging.getLogger(__name__)

_TABLE_LABEL = "table"
_TABLE_MIN_SCORE = 0.5
_TABLE_MIN_AREA_RATIO = 0.25


@dataclass(slots=True)
class TableImageReplacement:
    """一张表格图片的 OCR Markdown 及其附带图片资源。"""

    markdown: str
    images: dict[str, bytes] = field(default_factory=dict)


def _image_body_path(block: Any) -> str | None:
    """从 ImageBlock 的子块中取出图片资源路径。"""
    for child in getattr(block, "content", ()) or ():
        if getattr(child, "type", None) == "image_body":
            path = getattr(child, "image_path", None)
            if isinstance(path, str) and path:
                return path
    return None


def _normalize_bbox(coordinate: Any, width: int, height: int) -> tuple[int, int, int, int] | None:
    try:
        x1, y1, x2, y2 = (int(round(float(value))) for value in coordinate)
    except (TypeError, ValueError):
        return None
    x1 = max(0, min(x1, width))
    x2 = max(0, min(x2, width))
    y1 = max(0, min(y1, height))
    y2 = max(0, min(y2, height))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _table_bbox(image: Image.Image) -> tuple[int, int, int, int] | None:
    """返回满足面积和置信度条件的最大 table 区域；否则返回 None。"""
    boxes = pdf_native.detect_image_layout(image)
    width, height = image.size
    image_area = width * height
    if image_area <= 0:
        return None

    best: tuple[float, tuple[int, int, int, int]] | None = None
    for box in boxes:
        if not isinstance(box, dict) or box.get("label") != _TABLE_LABEL:
            continue
        try:
            score = float(box.get("score") or 0.0)
        except (TypeError, ValueError):
            continue
        if score < _TABLE_MIN_SCORE:
            continue
        bbox = _normalize_bbox(box.get("coordinate"), width, height)
        if bbox is None:
            continue
        area_ratio = ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / image_area
        if area_ratio < _TABLE_MIN_AREA_RATIO:
            continue
        if best is None or area_ratio > best[0]:
            best = (area_ratio, bbox)
    return best[1] if best is not None else None


def _ocr_table_image(image_path: str, data: bytes) -> TableImageReplacement | None:
    """用完整图片 OCR 识别表格图片；返回可替换原图片的 Markdown。"""
    try:
        from .ocr import convert_ocr

        suffix = Path(image_path).suffix.lower() or ".png"
        result = convert_ocr(data, suffix=suffix, file_name=Path(image_path).name)
    except Exception as exc:
        logger.warning("Word 内表格图片 OCR 失败，保留原图片 %s: %s", image_path, exc)
        return None
    markdown = result.markdown.strip()
    if "<table" not in markdown.lower():
        logger.warning("Word 内表格图片 OCR 未返回表格，保留原图片 %s", image_path)
        return None
    return TableImageReplacement(markdown=markdown, images=dict(result.images))


def prepare_word_table_images(parsed: Any) -> dict[str, TableImageReplacement]:
    """预判 Word 图片块，返回 ``image_path -> OCR replacement`` 映射。"""
    middle_json = getattr(parsed, "middle_json", None)
    pages = getattr(middle_json, "pages", None)
    assets = getattr(parsed, "assets", None)
    if not pages or assets is None:
        return {}

    replacements: dict[str, TableImageReplacement] = {}
    for page in pages:
        for block in getattr(page, "blocks", None) or ():
            if getattr(block, "type", None) != "image":
                continue
            image_path = _image_body_path(block)
            if image_path is None or image_path in replacements:
                continue
            try:
                data = assets[image_path]
                with Image.open(io.BytesIO(data)) as opened:
                    image = opened.convert("RGB")
            except Exception as exc:
                logger.debug("跳过无法读取的 Word 图片 %s: %s", image_path, exc)
                continue
            try:
                bbox = _table_bbox(image)
            except Exception as exc:
                logger.warning("Word 图片版面预判失败，保留原图片 %s: %s", image_path, exc)
                continue
            if bbox is None:
                continue
            replacement = _ocr_table_image(image_path, data)
            if replacement is not None:
                replacements[image_path] = replacement
    return replacements


def replace_image_markdown(markdown: str, image_path: str, replacement: str) -> str:
    """把 DocVortex 的图片 Markdown（含其 image details）替换为 OCR 结果。"""
    pattern = re.compile(
        rf"!\[[^\]]*\]\({re.escape(image_path)}\)"
        r"(?:[ \t]+(?:\"[^\"]*\"|'[^']*'))?"
        r"(?:\s*<details>\s*<summary>[^<]*</summary>.*?</details>)?",
        re.DOTALL,
    )
    replaced, count = pattern.subn(lambda _: replacement.strip(), markdown, count=1)
    if count == 0:
        logger.warning("未在 Word Markdown 中定位图片引用，保留原图片: %s", image_path)
        return markdown
    return replaced
