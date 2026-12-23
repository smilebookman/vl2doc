"""PDF high 风格原生路径：PP-DocLayoutV4 版面 + DocVortex 0.9.0 原生文本/表格恢复。

流程（对齐 MinerU high 档思路）：
1. 用 pypdfium2 按页渲染（默认 scale 2.0），按 ``chunk_pages`` 分块；
2. 官方 ``LayoutDetection(model_name="PP-DocLayoutV4")`` 批量版面检测；
3. 文本类版面块使用 DocVortex ``PDFDocument``/``PDFPage.get_chars_with_geometry``
   与 ``get_lines_from_chars`` 生成的原生行；DocVortex 文本几何不可用时回退
   pypdfium2 字符框；
4. ``table`` 块优先用 DocVortex ``prepare_table_page`` + 内部
   ``recover_table_result`` 恢复 HTML 与单元格几何，恢复失败、HTML 无效或单元格
   没有任何可见文字时才裁剪表格图调用官方 VLM；原生成功且有单元格几何时把表内
   ``image``/``chart`` 图片插回对应 ``<td>``；VLM 仍失败时该页回退官方 OCR；
5. 公式块裁剪后调用官方 VLM 公式提示；失败保留公式图片，不阻断整页；
6. ``image``/``chart`` 直接裁剪页面图像（chart 不调用 VLM）；版面模型输出的
   ``seal``（以及 ``header_image``/``footer_image``）按图片块处理，不从框内提取
   原生文本，避免印章框与表格重叠时重复抽取表格文字；
7. 用官方 ``PaddleOCRVLBlock``/``PaddleOCRVLResult`` 组装逐页结果，交给官方
   ``Engine.restructure`` 做标题分级/跨页表合并/拼接与 Markdown 渲染。

DocVortex 只使用 PDF 原语（``PDFDocument``、``PDFPage``、``get_chars_with_geometry``、
``get_lines_from_chars``、``prepare_table_page``、``recover_table_region``）；表格单元格
几何通过隔离适配器延迟导入内部 ``NativeTableInput``/``recover_table_result``，内部接口
不可用时回退公共 ``recover_table_region``。不使用其完整 ``PdfModel``、``parse()``、
图片渲染 worker 或 ``attach_visual_block_images_from_pdf``。所有 DocVortex 导入均延迟到
函数内部，核心原语失败时整篇回退官方 OCR。

版面模型生命周期：模块导入不加载 PP-DocLayoutV4。FastAPI 服务应在进程启动阶段调用
``warm_up_layout_model()`` 显式预热并让模型常驻；库直接调用时
``convert_pdf_native()`` 会在首次进入原生路径前显式预热，后续调用复用同一进程级单例。
``_get_layout_model()`` 不再懒加载，未预热时抛 ``RuntimeError``；
``is_layout_model_loaded()`` 可供 readiness 检查使用，模型在进程生命周期内不卸载。
"""

from __future__ import annotations

import contextlib
import io
import logging
import math
import statistics
import tempfile
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from bs4 import BeautifulSoup, Tag
from PIL import Image

from ..engine import get_engine
from ..output.markdown import (
    CancelCheck,
    ConversionCancelled,
    MarkdownResult,
    ProgressCallback,
)
from ..runtime import DEVICE_ENV_VAR, ensure_device_available, resolve_device

logger = logging.getLogger(__name__)

# §5.4：原生文本标签（兼容其它版面模型的 table_title/caption）
NATIVE_TEXT_LABELS = {
    "text",
    "doc_title",
    "paragraph_title",
    "vertical_text",
    "abstract",
    "content",
    "reference",
    "reference_content",
    "figure_title",
    "footnote",
    "vision_footnote",
    "header",
    "footer",
    "number",
    "aside_text",
    "formula_number",
    "algorithm",
    "table_title",
    "caption",
}
# image/chart 按 MinerU 口径裁剪页面图像；seal/header_image/footer_image 也按图片块处理，
# 但不参与表格图片回填（避免印章框内文字被误当成正文，或把印章插入表格单元格）。
IMAGE_LABELS = {"image", "chart"}
NATIVE_TEXT_COVERAGE_MIN = 0.6
DEFAULT_CHUNK_PAGES = 16
PAGE_RENDER_SCALE = 2.0

_LAYOUT_MODEL_NAME = "PP-DocLayoutV4"
_VLM_CROP_MARGIN = 4
_MARKDOWN_IGNORE_LABELS = [
    "number",
    "footnote",
    "header",
    "header_image",
    "footer",
    "footer_image",
    "aside_text",
]

# 官方 Markdown 转换器（build_handle_funcs_dict）实际提供 handler 的标签。
# 原生块若使用官方没有 handler 的标签（如 caption、formula_number 或未知标签），
# 官方 _to_markdown 会静默丢弃该块，因此需要归一化为下面的已知标签。
_OFFICIAL_TEXT_LABELS = {
    "text",
    "doc_title",
    "paragraph_title",
    "vertical_text",
    "abstract",
    "content",
    "reference",
    "reference_content",
    "figure_title",
    "footnote",
    "vision_footnote",
    "header",
    "footer",
    "number",
    "aside_text",
    "algorithm",
    "table_title",
    # 兼容其它官方管线标签
    "abstract_title",
    "reference_title",
    "content_title",
    "chart_title",
    "ocr",
    "spotting",
}
_OFFICIAL_IMAGE_LABELS = {"image", "chart", "seal", "header_image", "footer_image"}
_OFFICIAL_FORMULA_LABELS = {"formula", "display_formula", "inline_formula"}
# 兼容标签别名：caption 是其它版面模型的通用题注标签，映射到官方题注标签
# figure_title，既保留 Markdown 文本输出，也保留跨页表格合并的题注语义。
_TEXT_LABEL_ALIASES = {"caption": "figure_title"}

# 字符：(文本, (x1, y1, x2, y2))，坐标为页面图像像素坐标（左上原点）。
Char = tuple[str, tuple[float, float, float, float]]
PdfBBox = tuple[float, float, float, float]

_LAYOUT_MODEL: Any = None
_LAYOUT_MODEL_LOCK = threading.Lock()
_LAYOUT_INFER_LOCK = threading.Lock()


class _PageFallback(Exception):
    """内部信号：当前页需要回退官方 OCR。"""


class _DocVortexUnavailable(Exception):
    """内部信号：DocVortex 0.9.0 原语不可用，需整篇回退官方 OCR。"""


def warm_up_layout_model() -> Any:
    """显式加载并常驻官方版面检测模型（PP-DocLayoutV4）。

    幂等且线程安全：多个线程/请求同时预热只会构造一次，成功后进程内常驻，
    不提供卸载路径。FastAPI 服务应在进程启动时调用；库直接调用
    ``convert_pdf_native()`` 时也会在首次进入原生路径前显式调用。
    """
    global _LAYOUT_MODEL
    model = _LAYOUT_MODEL
    if model is not None:
        return model
    with _LAYOUT_MODEL_LOCK:
        model = _LAYOUT_MODEL
        if model is None:
            from paddleocr import LayoutDetection

            device = resolve_device()
            try:
                ensure_device_available(device)
                model = LayoutDetection(
                    model_name=_LAYOUT_MODEL_NAME,
                    device=device,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"加载 PP-DocLayoutV4 失败（device={device}，配置 {DEVICE_ENV_VAR}）: {exc}"
                ) from exc
            _LAYOUT_MODEL = model
    return model


def is_layout_model_loaded() -> bool:
    """只读 readiness 检查：版面模型是否已完成预热并常驻内存。"""
    return _LAYOUT_MODEL is not None


def _get_layout_model() -> Any:
    """返回已预热的版面模型；未预热时抛 ``RuntimeError``，不做懒加载。"""
    model = _LAYOUT_MODEL
    if model is None:
        raise RuntimeError(
            "PP-DocLayoutV4 版面模型尚未预热；请先在进程启动阶段调用 warm_up_layout_model()"
        )
    return model


def detect_image_layout(image: Image.Image) -> list[dict[str, Any]]:
    """对单张图片执行 PP-DocLayoutV4，返回 label/score/coordinate 列表。

    供 Word 内嵌图片等非 PDF 页面复用同一套版面模型；调用方负责决定
    ``table`` 区域如何裁剪和识别，普通 ``image``/``chart`` 区域仍保留原图。
    """
    import numpy as np

    layout_model = warm_up_layout_model()
    array = np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])
    with _LAYOUT_INFER_LOCK:
        results = list(layout_model.predict([array]))
    if not results:
        return []
    detected: list[dict[str, Any]] = []
    for raw_box in _layout_boxes(results[0]):
        label = _box_field(raw_box, "label")
        if not isinstance(label, str):
            continue
        detected.append(
            {
                "label": label,
                "score": _box_field(raw_box, "score"),
                "coordinate": _box_field(raw_box, "coordinate"),
            }
        )
    return detected


# ---------------------------------------------------------------------------
# 渲染与 pypdfium2 回退字符框
# ---------------------------------------------------------------------------
def _render_page_image(page: Any, scale: float) -> Image.Image:
    bitmap = page.render(scale=scale)
    try:
        return bitmap.to_pil().convert("RGB")
    finally:
        bitmap.close()


def _extract_page_chars(page: Any, scale: float) -> list[Char]:
    """提取页面文本层字符及框，并把 PDF（左下原点）坐标翻转到图像坐标。"""
    page_height = page.get_size()[1]
    textpage = page.get_textpage()
    try:
        chars: list[Char] = []
        for index in range(textpage.count_chars()):
            try:
                char = textpage.get_text_range(index, 1)
                left, bottom, right, top = textpage.get_charbox(index)
            except TimeoutError:
                raise
            except Exception:
                logger.debug("读取第 %s 个字符失败，已跳过", index, exc_info=True)
                continue
            if not char:
                continue
            chars.append(
                (
                    char,
                    (
                        left * scale,
                        (page_height - top) * scale,
                        right * scale,
                        (page_height - bottom) * scale,
                    ),
                )
            )
        return chars
    finally:
        textpage.close()


def _filter_chars_in_bbox(chars: Sequence[Char], bbox: PdfBBox) -> list[Char]:
    x1, y1, x2, y2 = bbox
    matched: list[Char] = []
    for char, box in chars:
        center_x = (box[0] + box[2]) / 2
        center_y = (box[1] + box[3]) / 2
        if x1 <= center_x <= x2 and y1 <= center_y <= y2:
            matched.append((char, box))
    return matched


def _is_cjk(char: str) -> bool:
    if not char:
        return False
    code = ord(char[0])
    return (
        0x2E80 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
        or 0x30000 <= code <= 0x3FFFF
    )


def _group_lines(chars: Sequence[Char]) -> list[list[Char]]:
    ordered = sorted(chars, key=lambda item: ((item[1][1] + item[1][3]) / 2, item[1][0]))
    lines: list[list[Char]] = []
    centers: list[float] = []
    heights: list[float] = []
    for char, box in ordered:
        center_y = (box[1] + box[3]) / 2
        height = max(box[3] - box[1], 1.0)
        for index in range(len(lines) - 1, -1, -1):
            tolerance = max(2.0, 0.8 * max(heights[index], height))
            if abs(center_y - centers[index]) <= tolerance:
                lines[index].append((char, box))
                count = len(lines[index])
                centers[index] += (center_y - centers[index]) / count
                heights[index] = max(heights[index], height)
                break
        else:
            lines.append([(char, box)])
            centers.append(center_y)
            heights.append(height)
    return lines


def _render_pieces(pieces: Sequence[tuple[str, str]]) -> str:
    out: list[str] = []
    index = 0
    while index < len(pieces):
        text, kind = pieces[index]
        if kind == "normal":
            out.append(text)
            index += 1
            continue
        end = index
        buffer: list[str] = []
        while end < len(pieces) and pieces[end][1] == kind:
            buffer.append(pieces[end][0])
            end += 1
        out.append(f"<{kind}>{''.join(buffer)}</{kind}>")
        index = end
    return "".join(out)


def _join_line(line: Sequence[Char]) -> str:
    ordered = sorted(line, key=lambda item: (item[1][0], item[1][1]))
    if not ordered:
        return ""
    heights = [max(box[3] - box[1], 1.0) for _, box in ordered]
    median_height = statistics.median(heights)
    baseline = statistics.median(box[3] for _, box in ordered)

    pieces: list[tuple[str, str]] = []
    prev_right: float | None = None
    prev_char: str | None = None
    for char, box in ordered:
        x1, y1, x2, y2 = box
        height = max(y2 - y1, 1.0)
        kind = "normal"
        # 仅当字符明显更小、底部明显偏离基线且为字母数字时才判定为上下标，
        # 避免把逗号等落在基线以下的标点误标成下标。
        if height < median_height * 0.7 and any(ch.isalnum() for ch in char):
            if y2 > baseline + median_height * 0.12:
                kind = "sub"
            elif y2 < baseline - median_height * 0.2:
                kind = "sup"
        if kind == "normal" and prev_right is not None:
            first = char[0] if char else ""
            if (
                x1 - prev_right > median_height * 0.25
                and not _is_cjk(prev_char or "")
                and not _is_cjk(first)
            ):
                pieces.append((" ", "normal"))
        pieces.append((char, kind))
        prev_right = x2
        prev_char = char[-1] if char else prev_char
    return _render_pieces(pieces)


def _chars_to_text(chars: Sequence[Char]) -> str:
    text_chars = [(char, box) for char, box in chars if char.strip()]
    if not text_chars:
        return ""
    lines = _group_lines(text_chars)
    return "\n".join(text for text in (_join_line(line) for line in lines) if text).strip()


def _native_text_for_bbox(chars: Sequence[Char], bbox: PdfBBox) -> str:
    """按 bbox 过滤字符并重建文本（行、词间空格、基础上下标）。"""
    return _chars_to_text(_filter_chars_in_bbox(chars, bbox))


def _count_text_chars(chars: Sequence[Char]) -> int:
    return sum(sum(1 for char in text if not char.isspace()) for text, _ in chars)


# ---------------------------------------------------------------------------
# DocVortex 0.9.0 原生 PDF 原语（全部延迟导入）
# ---------------------------------------------------------------------------
def _load_docvortex_api() -> tuple[Any, Any, Any, Any]:
    """延迟导入 DocVortex 0.9.0 PDF 原语；失败抛 ``_DocVortexUnavailable``。"""
    try:
        from docvortex.analyzers.pdf import prepare_table_page, recover_table_region
        from docvortex.document.pdf import PDFDocument
        from docvortex.document.pdf.text import get_lines_from_chars
    except Exception as exc:
        raise _DocVortexUnavailable(f"无法导入 DocVortex 0.9.0 原语: {exc}") from exc
    return PDFDocument, get_lines_from_chars, prepare_table_page, recover_table_region


def _open_docvortex_document(data: bytes) -> Any:
    try:
        pdf_document_cls, _, _, _ = _load_docvortex_api()
    except _DocVortexUnavailable:
        raise
    except Exception as exc:
        raise _DocVortexUnavailable(f"无法加载 DocVortex 原语: {exc}") from exc
    try:
        return pdf_document_cls(data)
    except Exception as exc:
        raise _DocVortexUnavailable(f"无法打开 DocVortex PDFDocument: {exc}") from exc


def _docvortex_get_lines_from_chars(chars: Any) -> list[Any]:
    _, get_lines, _, _ = _load_docvortex_api()
    return get_lines(chars)


def _docvortex_prepare_table_page(
    page: Any, *, geometry: Any = None, vector_geometry: Any = None
) -> Any:
    _, _, prepare, _ = _load_docvortex_api()
    return prepare(page, geometry=geometry, vector_geometry=vector_geometry)


def _docvortex_recover_table_region(table_page: Any, bbox: Any, *, angle: int = 0) -> Any:
    _, _, _, recover = _load_docvortex_api()
    return recover(table_page, bbox, angle=angle)


def _docvortex_recover_table_region_with_cells(
    table_page: Any, bbox: Any, *, angle: int = 0
) -> tuple[str, tuple[Any, ...]] | None:
    """用 DocVortex 0.9.0 内部入口恢复表格 HTML 与单元格几何。

    内部接口（固定版本）不可用或调用异常时回退公共 ``recover_table_region``；
    回退路径没有单元格几何，返回 ``(html, ())``。无有效表格 HTML 返回 ``None``。
    """
    try:
        from docvortex.analyzers.native.pdf._table_recovery.contracts import NativeTableInput
        from docvortex.analyzers.native.pdf.table_materialization import recover_table_result

        geometry = table_page.geometry
        table_input = NativeTableInput(
            table_bbox=bbox,
            page_size=tuple(float(value) for value in table_page.page_size),
            angle=angle,
            chars=tuple(geometry.chars),
            drawing_lines=tuple(table_page.drawing_lines),
            rectangles=tuple(table_page.rectangles),
        )
        recovered = recover_table_result(
            table_input,
            getattr(geometry, "tight_bboxes", None) or {},
            getattr(geometry, "origins", None) or {},
        )
        if recovered is None:
            return None
        html, native_result = recovered
    except TimeoutError:
        raise
    except Exception as exc:
        logger.warning("DocVortex 内部表格恢复不可用，回退公共 recover_table_region: %s", exc)
        result = _docvortex_recover_table_region(table_page, bbox, angle=angle)
        fallback_html = _table_result_html(result)
        if fallback_html is None:
            return None
        return fallback_html, ()
    valid_html = _valid_table_html(html)
    if valid_html is None:
        return None
    cells = getattr(native_result, "cells", ()) or ()
    return valid_html, tuple(cells)


def _close_docvortex_document(document: Any) -> None:
    close = getattr(document, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:
        logger.warning("关闭 DocVortex PDFDocument 失败: %s", exc)


def _object_field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _coerce_bbox(value: Any) -> PdfBBox | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("bbox")
        if value is None:
            return None
    try:
        x1, y1, x2, y2 = (float(value[index]) for index in range(4))
    except (TypeError, ValueError, IndexError, KeyError):
        raw = getattr(value, "bbox", None)
        if raw is None:
            return None
        try:
            x1, y1, x2, y2 = (float(raw[index]) for index in range(4))
        except (TypeError, ValueError, IndexError, KeyError):
            return None
    if not all(math.isfinite(coord) for coord in (x1, y1, x2, y2)):
        return None
    return (x1, y1, x2, y2)


def _line_bbox(line: Any) -> PdfBBox | None:
    """行内容框：仅合并可见文本/字符，忽略 DocVortex 的生成换行 span。

    ``get_lines_from_chars`` 可能为换行生成零宽 ``\\r\\n`` span 并放在行尾很远
    的位置，导致整条 ``line["bbox"]`` 远超真实文字（例如跨到页边），使按行中心
    落入布局框的过滤全部失效。优先使用非空、非空白 span（若有字符则进一步只取
    非空白且非生成的字符框）的并集；无有效 span/字符时回退原始 ``line["bbox"]``。
    """

    def visible_char_union(chars: Any) -> PdfBBox | None:
        if not isinstance(chars, (list, tuple)) or not chars:
            return None
        boxes: list[PdfBBox] = []
        for record in chars:
            text = _object_field(record, "char")
            if not isinstance(text, str):
                text = _object_field(record, "text")
            if not isinstance(text, str) or not text.strip():
                continue
            if _object_field(record, "is_generated"):
                continue
            box = _coerce_bbox(_object_field(record, "bbox"))
            if box is not None:
                boxes.append(box)
        if not boxes:
            return None
        return (
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        )

    def span_visible_bbox(span: Any) -> PdfBBox | None:
        text = _object_field(span, "text")
        if isinstance(text, str) and not text.strip():
            return None
        char_box = visible_char_union(_object_field(span, "chars"))
        if char_box is not None:
            return char_box
        if isinstance(text, str) and text.strip():
            return _coerce_bbox(_object_field(span, "bbox"))
        return None

    spans = _object_field(line, "spans")
    span_boxes: list[PdfBBox] = []
    if isinstance(spans, (list, tuple)):
        for span in spans:
            box = span_visible_bbox(span)
            if box is not None:
                span_boxes.append(box)
    if span_boxes:
        return (
            min(box[0] for box in span_boxes),
            min(box[1] for box in span_boxes),
            max(box[2] for box in span_boxes),
            max(box[3] for box in span_boxes),
        )
    line_char_box = visible_char_union(_object_field(line, "chars"))
    if line_char_box is not None:
        return line_char_box
    return _coerce_bbox(_object_field(line, "bbox"))


def _center_in_bbox(bbox: PdfBBox, container: PdfBBox) -> bool:
    center_x = (bbox[0] + bbox[2]) / 2
    center_y = (bbox[1] + bbox[3]) / 2
    return container[0] <= center_x <= container[2] and container[1] <= center_y <= container[3]


def _line_reading_key(line: Any) -> tuple[float, float]:
    bbox = _line_bbox(line)
    if bbox is None:
        return (math.inf, math.inf)
    return ((bbox[1] + bbox[3]) / 2, bbox[0])


def _docvortex_line_text(line: Any) -> str:
    spans = _object_field(line, "spans")
    if isinstance(spans, (list, tuple)) and spans:
        pieces: list[str] = []
        for span in spans:
            text = _object_field(span, "text")
            if not isinstance(text, str):
                continue
            if _object_field(span, "superscript"):
                pieces.append(f"<sup>{text}</sup>")
            elif _object_field(span, "subscript"):
                pieces.append(f"<sub>{text}</sub>")
            else:
                pieces.append(text)
        return "".join(pieces).strip()
    text = _object_field(line, "text")
    return text.strip() if isinstance(text, str) else ""


class _NativePageContext:
    """单页 DocVortex 原语缓存：字符几何/矢量几何/原生行按页复用。"""

    def __init__(self, page: Any) -> None:
        self.page = page
        self._geometry: Any = None
        self._geometry_error: Exception | None = None
        self._vector_geometry: Any = None
        self._vector_error: Exception | None = None
        self._lines: list[Any] | None = None
        self._lines_error: Exception | None = None

    def geometry(self) -> Any:
        if self._geometry is not None:
            return self._geometry
        if self._geometry_error is not None:
            raise self._geometry_error
        try:
            geometry = self.page.get_chars_with_geometry()
        except _DocVortexUnavailable:
            raise
        except Exception as exc:
            self._geometry_error = exc
            raise
        if geometry is None:
            error = RuntimeError("DocVortex get_chars_with_geometry 返回空")
            self._geometry_error = error
            raise error
        self._geometry = geometry
        return self._geometry

    def vector_geometry(self) -> Any:
        if self._vector_geometry is not None:
            return self._vector_geometry
        if self._vector_error is not None:
            raise self._vector_error
        try:
            vector_geometry = self.page.get_vector_geometry()
        except _DocVortexUnavailable:
            raise
        except Exception as exc:
            self._vector_error = exc
            raise
        if vector_geometry is None:
            error = RuntimeError("DocVortex get_vector_geometry 返回空")
            self._vector_error = error
            raise error
        self._vector_geometry = vector_geometry
        return self._vector_geometry

    def lines(self) -> list[Any]:
        if self._lines is not None:
            return self._lines
        if self._lines_error is not None:
            raise self._lines_error
        try:
            geometry = self.geometry()
            chars = getattr(geometry, "chars", None)
            if chars is None:
                chars = []
            elif not isinstance(chars, list):
                chars = list(chars)
            lines = _docvortex_get_lines_from_chars(chars) if chars else []
            self._lines = list(lines)
        except _DocVortexUnavailable:
            raise
        except Exception as exc:
            self._lines_error = exc
            raise
        return self._lines


def _as_page_context(page: Any) -> _NativePageContext:
    if isinstance(page, _NativePageContext):
        return page
    return _NativePageContext(page)


def _raw_page_size(page: Any) -> tuple[float, float]:
    raw = page.page if isinstance(page, _NativePageContext) else page
    size = getattr(raw, "size", None)
    if callable(size):
        size = size()
    try:
        width, height = float(size[0]), float(size[1])
    except (TypeError, ValueError, IndexError) as exc:
        raise ValueError("DocVortex 页面尺寸不可用") from exc
    if width <= 0 or height <= 0:
        raise ValueError("DocVortex 页面尺寸无效")
    return width, height


def _px_bbox_to_pdf_bbox(page: Any, bbox: PdfBBox) -> PdfBBox:
    """布局/渲染图像像素框（左上原点）→ DocVortex 页面 point 框（左上原点）。"""
    width, height = _raw_page_size(page)
    scale = PAGE_RENDER_SCALE
    x1 = float(bbox[0]) / scale
    y1 = float(bbox[1]) / scale
    x2 = float(bbox[2]) / scale
    y2 = float(bbox[3]) / scale
    x1 = max(0.0, min(x1, width))
    x2 = max(0.0, min(x2, width))
    y1 = max(0.0, min(y1, height))
    y2 = max(0.0, min(y2, height))
    return (x1, y1, x2, y2)


def _native_lines_for_bbox(page: Any, bbox: PdfBBox) -> str:
    """用 DocVortex 原生行重建 bbox 内文本（bbox 为页面图像像素坐标）。"""
    context = _as_page_context(page)
    pdf_bbox = _px_bbox_to_pdf_bbox(context, bbox)
    matched: list[tuple[Any, PdfBBox]] = []
    for line in context.lines():
        line_bbox = _line_bbox(line)
        if line_bbox is not None and _center_in_bbox(line_bbox, pdf_bbox):
            matched.append((line, line_bbox))
    matched.sort(key=lambda item: _line_reading_key(item[0]))
    texts = [_docvortex_line_text(line) for line, _ in matched]
    return "\n".join(text for text in texts if text).strip()


def _count_docvortex_chars(chars: Sequence[Any]) -> int:
    count = 0
    for char_record in chars:
        text = _object_field(char_record, "char")
        if isinstance(text, str):
            count += sum(1 for char in text if not char.isspace())
    return count


def _count_docvortex_chars_in_bbox(chars: Sequence[Any], pdf_bbox: PdfBBox) -> int:
    count = 0
    for char_record in chars:
        text = _object_field(char_record, "char")
        if not isinstance(text, str) or not text.strip():
            continue
        bbox = _coerce_bbox(_object_field(char_record, "bbox"))
        if bbox is not None and _center_in_bbox(bbox, pdf_bbox):
            count += sum(1 for char in text if not char.isspace())
    return count


def _valid_table_html(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or "<table" not in text.lower():
        return None
    return text


def _table_html_has_text(html: str) -> bool:
    """检查表格 HTML 的 ``<td>``/``<th>`` 中是否存在非空白文字。"""
    if not isinstance(html, str) or not html.strip():
        return False
    try:
        soup = BeautifulSoup(html, "html.parser")
        for cell in soup.find_all(["td", "th"]):
            if cell.get_text("", strip=True):
                return True
    except Exception:
        logger.debug("解析表格 HTML 失败，按无有效文字处理", exc_info=True)
        return False
    return False


def _parse_table_span(value: Any) -> int | None:
    if value is None:
        return 1
    try:
        span = int(value)
    except (TypeError, ValueError):
        return None
    return span if span >= 1 else None


def _table_cell_spec(cell: Any) -> tuple[int, int, int, int] | None:
    raw_rowspan = _object_field(cell, "rowspan")
    raw_colspan = _object_field(cell, "colspan")
    try:
        row = int(_object_field(cell, "row"))
        col = int(_object_field(cell, "col"))
        rowspan = int(raw_rowspan) if raw_rowspan is not None else 1
        colspan = int(raw_colspan) if raw_colspan is not None else 1
    except (TypeError, ValueError):
        return None
    if row < 0 or col < 0 or rowspan < 1 or colspan < 1:
        return None
    return row, col, rowspan, colspan


def _html_table_cell_map(
    soup: BeautifulSoup, cells: Sequence[Any]
) -> dict[tuple[int, int], Tag] | None:
    """按 row/col 与 rowspan/colspan 拓扑把 DocVortex cells 映射到 HTML 单元格。"""
    table = soup.find("table")
    if table is None:
        return None
    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    if not rows:
        return None
    occupied: set[tuple[int, int]] = set()
    origins: dict[tuple[int, int], tuple[Tag, int, int]] = {}
    for row_index, tr in enumerate(rows):
        col_index = 0
        for cell_tag in tr.find_all(["td", "th"]):
            if cell_tag.find_parent("tr") is not tr:
                continue
            while (row_index, col_index) in occupied:
                col_index += 1
            rowspan = _parse_table_span(cell_tag.get("rowspan"))
            colspan = _parse_table_span(cell_tag.get("colspan"))
            if rowspan is None or colspan is None:
                return None
            if row_index + rowspan > len(rows):
                return None
            for spanned_row in range(row_index, row_index + rowspan):
                for spanned_col in range(col_index, col_index + colspan):
                    position = (spanned_row, spanned_col)
                    if position in occupied:
                        return None
                    occupied.add(position)
            origins[(row_index, col_index)] = (cell_tag, rowspan, colspan)
            col_index += colspan
    if len(origins) != len(cells):
        return None
    mapping: dict[tuple[int, int], Tag] = {}
    for cell in cells:
        spec = _table_cell_spec(cell)
        if spec is None:
            return None
        row, col, rowspan, colspan = spec
        origin = origins.get((row, col))
        if origin is None:
            return None
        cell_tag, html_rowspan, html_colspan = origin
        if html_rowspan != rowspan or html_colspan != colspan:
            return None
        mapping[(row, col)] = cell_tag
    if len(mapping) != len(origins):
        return None
    return mapping


def _bbox_intersection_area(a: PdfBBox, b: PdfBBox) -> float:
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return 0.0
    return width * height


def _select_table_cell(local_bbox: PdfBBox, cells: Sequence[Any]) -> Any | None:
    center_cell: tuple[float, Any] | None = None
    overlap_cell: tuple[float, Any] | None = None
    for cell in cells:
        cell_bbox = _coerce_bbox(_object_field(cell, "bbox"))
        if cell_bbox is None:
            continue
        if _center_in_bbox(local_bbox, cell_bbox):
            area = max(0.0, cell_bbox[2] - cell_bbox[0]) * max(0.0, cell_bbox[3] - cell_bbox[1])
            if center_cell is None or area < center_cell[0]:
                center_cell = (area, cell)
            continue
        overlap = _bbox_intersection_area(local_bbox, cell_bbox)
        if overlap > 0.0 and (overlap_cell is None or overlap > overlap_cell[0]):
            overlap_cell = (overlap, cell)
    if center_cell is not None:
        return center_cell[1]
    if overlap_cell is not None:
        return overlap_cell[1]
    return None


def _insert_table_images(
    *,
    html: str,
    cells: Sequence[Any],
    page_context: _NativePageContext,
    page_image: Image.Image,
    table_bbox: tuple[int, int, int, int],
    candidates: Sequence[tuple[int, str, tuple[int, int, int, int]]],
    page_index: int,
) -> tuple[str, list[tuple[int, dict[str, Any]]]]:
    """把落在表格内的图片插入对应 HTML 单元格，返回新 HTML 与已插入图片。"""
    if not html or not cells or not candidates:
        return html, []
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:
        logger.warning("第 %d 页表格 HTML 解析失败，保留独立图片块: %s", page_index + 1, exc)
        return html, []
    cell_map = _html_table_cell_map(soup, cells)
    if cell_map is None:
        logger.warning(
            "第 %d 页表格 HTML 单元格结构与 DocVortex cells 不匹配，保留独立图片块",
            page_index + 1,
        )
        return html, []
    table_pdf_bbox = _px_bbox_to_pdf_bbox(page_context, table_bbox)
    inserted: list[tuple[int, dict[str, Any]]] = []
    for box_index, label, image_bbox in candidates:
        image_pdf_bbox = _px_bbox_to_pdf_bbox(page_context, image_bbox)
        local_bbox = (
            image_pdf_bbox[0] - table_pdf_bbox[0],
            image_pdf_bbox[1] - table_pdf_bbox[1],
            image_pdf_bbox[2] - table_pdf_bbox[0],
            image_pdf_bbox[3] - table_pdf_bbox[1],
        )
        cell = _select_table_cell(local_bbox, cells)
        if cell is None:
            logger.debug(
                "第 %d 页表格内图片 %s 未匹配到单元格，保留独立图片块",
                page_index + 1,
                image_bbox,
            )
            continue
        spec = _table_cell_spec(cell)
        if spec is None:
            continue
        cell_tag = cell_map.get((spec[0], spec[1]))
        if cell_tag is None:
            logger.debug(
                "第 %d 页表格内图片 %s 对应单元格缺少 HTML 单元格，保留独立图片块",
                page_index + 1,
                image_bbox,
            )
            continue
        crop = _crop_image(page_image, image_bbox)
        if crop is None:
            logger.debug(
                "第 %d 页表格内图片 %s 无法裁剪，保留独立图片块",
                page_index + 1,
                image_bbox,
            )
            continue
        path = _image_block_path(label, image_bbox)
        cell_tag.append(soup.new_tag("img", src=path, alt=label))
        inserted.append((box_index, {"path": path, "img": crop}))
    if not inserted:
        return html, []
    return str(soup), inserted


def _table_result_html(result: Any) -> str | None:
    if result is None:
        return None
    return _valid_table_html(_object_field(result, "html"))


def _recover_native_table_with_cells(
    page: Any, bbox: PdfBBox
) -> tuple[str | None, tuple[Any, ...]]:
    """用 DocVortex 原语恢复 bbox（页面图像像素坐标）内表格 HTML 与单元格几何。

    表格恢复失败/无高置信结果返回 ``None``，由调用方回退 VLM；DocVortex API
    本身不可用时向上抛 ``_DocVortexUnavailable`` 触发整篇 OCR 回退。
    """
    context = _as_page_context(page)
    try:
        pdf_bbox = _px_bbox_to_pdf_bbox(context, bbox)
        geometry = context.geometry()
        vector_geometry = context.vector_geometry()
        table_page = _docvortex_prepare_table_page(
            context.page, geometry=geometry, vector_geometry=vector_geometry
        )
        result = _docvortex_recover_table_region_with_cells(table_page, pdf_bbox, angle=0)
    except _DocVortexUnavailable:
        raise
    except TimeoutError:
        raise
    except Exception as exc:
        logger.warning("DocVortex 原生表格恢复失败，转 VLM: %s", exc)
        return None, ()
    if result is None:
        return None, ()
    html, cells = result
    valid_html = _valid_table_html(html)
    if valid_html is None:
        return None, ()
    return valid_html, tuple(cells or ())


def _recover_native_table(page: Any, bbox: PdfBBox) -> str | None:
    """兼容包装：仅返回 DocVortex 原生表格 HTML。"""
    html, _ = _recover_native_table_with_cells(page, bbox)
    return html


# ---------------------------------------------------------------------------
# 版面框与页面块
# ---------------------------------------------------------------------------
def _box_field(box: Any, name: str) -> Any:
    if isinstance(box, dict):
        return box.get(name)
    return getattr(box, name, None)


def _layout_boxes(result: Any) -> list[Any]:
    boxes = _box_field(result, "boxes")
    return list(boxes) if boxes else []


def _box_reading_key(box: Any) -> tuple[float, float]:
    """几何阅读顺序键 (y1, x1)；坐标无效时排在最后。"""
    coordinate = _box_field(box, "coordinate")
    try:
        x1 = float(coordinate[0])
        y1 = float(coordinate[1])
    except (TypeError, ValueError, IndexError):
        return (math.inf, math.inf)
    return (y1, x1)


def _sorted_layout_boxes(boxes: Sequence[Any]) -> list[Any]:
    """有 order 的按 order；缺失 order 的按 (y, x) 插入有序序列的几何位置。

    PP-DocLayoutV4 对 table/image/chart/figure_title/footnote 等标签不输出 order
    （为 None）。这些块不能再简单追加到末尾，而应按几何位置插入，避免图表/表格
    被移动到正文之后、破坏阅读顺序与跨页表边界。
    """
    ordered: list[tuple[float, int, Any, tuple[float, float]]] = []
    unordered: list[tuple[tuple[float, float], int, Any]] = []
    for index, box in enumerate(boxes):
        key = _box_reading_key(box)
        order = _box_field(box, "order")
        if isinstance(order, (int, float)) and not isinstance(order, bool):
            ordered.append((float(order), index, box, key))
        else:
            unordered.append((key, index, box))
    ordered.sort(key=lambda item: (item[0], item[1]))
    unordered.sort(key=lambda item: (item[0], item[1]))

    merged: list[tuple[Any, tuple[float, float], bool]] = [
        (box, key, True) for _, _, box, key in ordered
    ]
    for key, _, box in unordered:
        insert_at = len(merged)
        for position, (_, ordered_key, is_ordered) in enumerate(merged):
            if is_ordered and ordered_key > key:
                insert_at = position
                break
        merged.insert(insert_at, (box, key, False))
    return [box for box, _, _ in merged]


def _text_block_label(label: str) -> str:
    """官方 Markdown 没有 handler 的文本标签统一落到 text，避免内容被丢弃。"""
    label = _TEXT_LABEL_ALIASES.get(label, label)
    return label if label in _OFFICIAL_TEXT_LABELS else "text"


def _image_block_label(label: str) -> str:
    return label if label in _OFFICIAL_IMAGE_LABELS else "image"


def _formula_block_label(label: str) -> str:
    return label if label in _OFFICIAL_FORMULA_LABELS else "formula"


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
    return (x1, y1, x2, y2)


def _crop_image(
    image: Image.Image, bbox: tuple[int, int, int, int], *, margin: int = 0
) -> Image.Image | None:
    x1, y1, x2, y2 = bbox
    if margin:
        x1 = max(0, x1 - margin)
        y1 = max(0, y1 - margin)
        x2 = min(image.width, x2 + margin)
        y2 = min(image.height, y2 + margin)
    if x2 <= x1 or y2 <= y1:
        return None
    return image.crop((x1, y1, x2, y2))


def _image_block_path(label: str, bbox: tuple[int, int, int, int]) -> str:
    x1, y1, x2, y2 = bbox
    return f"imgs/img_in_{label}_box_{x1}_{y1}_{x2}_{y2}.png"


def _result_classes() -> tuple[Any, Any]:
    from paddlex.inference.pipelines.paddleocr_vl.result import (
        PaddleOCRVLBlock,
        PaddleOCRVLResult,
    )

    return PaddleOCRVLBlock, PaddleOCRVLResult


def _recognize_crop(
    engine: Any, crop: Image.Image, prompt_label: str, page_index: int, label: str
) -> str:
    import numpy as np

    crop_bgr = np.ascontiguousarray(np.asarray(crop.convert("RGB"))[:, :, ::-1])
    try:
        content = engine.recognize_prompt(crop_bgr, prompt_label)
    except TimeoutError:
        raise
    except Exception as exc:
        raise _PageFallback(f"第 {page_index + 1} 页 {label} 块 VLM 识别失败: {exc}") from exc
    if not isinstance(content, str) or not content.strip():
        raise _PageFallback(f"第 {page_index + 1} 页 {label} 块 VLM 返回空结果")
    return content


def _make_image_block(
    block_cls: Any,
    image: Image.Image,
    bbox: tuple[int, int, int, int],
    label: str,
    *,
    block_label: str | None = None,
) -> Any | None:
    crop = _crop_image(image, bbox)
    if crop is None:
        return None
    block = block_cls(label=block_label or label, bbox=bbox, content="")
    block.image = {
        "path": _image_block_path(label, bbox),
        "img": crop,
    }
    return block


def _legacy_chars_loader(document: Any, page_index: int) -> Callable[[], list[Char]]:
    def load() -> list[Char]:
        page = document[page_index]
        try:
            return _extract_page_chars(page, PAGE_RENDER_SCALE)
        finally:
            page.close()

    return load


def _build_native_page(
    *,
    layout_result: Any,
    page_image: Image.Image,
    page_context: _NativePageContext,
    page_index: int,
    page_count: int,
    file_name: str,
    engine: Any,
    legacy_chars_loader: Callable[[], list[Char]],
) -> Any:
    block_cls, result_cls = _result_classes()
    width, height = page_image.size
    blocks: list[Any] = []
    covered_chars = 0
    imgs_in_doc: list[dict[str, Any]] = []
    consumed_image_indices: set[int] = set()
    emitted_image_blocks: dict[int, Any] = {}

    dv_chars: list[Any] | None = None
    try:
        geometry = page_context.geometry()
        raw_chars = getattr(geometry, "chars", None)
        if raw_chars is None:
            dv_chars = []
        elif isinstance(raw_chars, list):
            dv_chars = raw_chars
        else:
            dv_chars = list(raw_chars)
    except _DocVortexUnavailable:
        raise
    except TimeoutError:
        raise
    except Exception as exc:
        logger.warning(
            "第 %d 页 DocVortex 文本几何不可用，回退 pypdfium2 字符框: %s",
            page_index + 1,
            exc,
        )

    legacy_chars: list[Char] | None = None if dv_chars is not None else legacy_chars_loader()
    use_docvortex_text = dv_chars is not None

    def count_bbox_chars(bbox: tuple[int, int, int, int]) -> int:
        if dv_chars is not None:
            return _count_docvortex_chars_in_bbox(
                dv_chars, _px_bbox_to_pdf_bbox(page_context, bbox)
            )
        return _count_text_chars(_filter_chars_in_bbox(legacy_chars or [], bbox))

    total_chars = (
        _count_docvortex_chars(dv_chars)
        if dv_chars is not None
        else _count_text_chars(legacy_chars or [])
    )

    def native_text_for_bbox(bbox: tuple[int, int, int, int]) -> str:
        nonlocal use_docvortex_text, legacy_chars
        if use_docvortex_text:
            try:
                return _native_lines_for_bbox(page_context, bbox)
            except _DocVortexUnavailable:
                raise
            except TimeoutError:
                raise
            except Exception as exc:
                logger.warning(
                    "第 %d 页 DocVortex 原生行生成失败，回退 pypdfium2 字符框: %s",
                    page_index + 1,
                    exc,
                )
                use_docvortex_text = False
                legacy_chars = legacy_chars_loader()
        if legacy_chars is None:
            legacy_chars = legacy_chars_loader()
        return _native_text_for_bbox(legacy_chars, bbox)

    layout_boxes = _sorted_layout_boxes(_layout_boxes(layout_result))
    image_candidates: list[tuple[int, str, tuple[int, int, int, int]]] = []
    for box_index, raw_box in enumerate(layout_boxes):
        image_label = _box_field(raw_box, "label")
        if not isinstance(image_label, str) or image_label not in IMAGE_LABELS:
            continue
        image_bbox = _normalize_bbox(_box_field(raw_box, "coordinate"), width, height)
        if image_bbox is not None:
            image_candidates.append((box_index, image_label, image_bbox))

    for box_index, raw_box in enumerate(layout_boxes):
        label = _box_field(raw_box, "label")
        if not isinstance(label, str) or not label:
            continue
        bbox = _normalize_bbox(_box_field(raw_box, "coordinate"), width, height)
        if bbox is None:
            logger.debug("第 %d 页版面框无效，已跳过: label=%s", page_index + 1, label)
            continue

        if label == "table":
            content, cells = _recover_native_table_with_cells(page_context, bbox)
            if not content or not _table_html_has_text(content):
                crop = _crop_image(page_image, bbox, margin=_VLM_CROP_MARGIN)
                if crop is None:
                    raise _PageFallback(f"表格块无法裁剪（{bbox}）")
                content = _recognize_crop(engine, crop, "table", page_index, label)
            elif cells:
                candidates = [
                    (candidate_index, candidate_label, candidate_bbox)
                    for candidate_index, candidate_label, candidate_bbox in image_candidates
                    if candidate_index not in consumed_image_indices
                    and _center_in_bbox(candidate_bbox, bbox)
                ]
                if candidates:
                    content, inserted_images = _insert_table_images(
                        html=content,
                        cells=cells,
                        page_context=page_context,
                        page_image=page_image,
                        table_bbox=bbox,
                        candidates=candidates,
                        page_index=page_index,
                    )
                    for image_index, image_entry in inserted_images:
                        consumed_image_indices.add(image_index)
                        imgs_in_doc.append(image_entry)
                        existing_block = emitted_image_blocks.pop(image_index, None)
                        if existing_block is not None:
                            with contextlib.suppress(ValueError):
                                blocks.remove(existing_block)
            blocks.append(block_cls(label=label, bbox=bbox, content=content))
            covered_chars += count_bbox_chars(bbox)
        elif "formula" in label and label != "formula_number":
            crop = _crop_image(page_image, bbox, margin=_VLM_CROP_MARGIN)
            if crop is None:
                raise _PageFallback(f"公式块无法裁剪（{bbox}）")
            try:
                content = _recognize_crop(engine, crop, "formula", page_index, label)
            except _PageFallback as exc:
                logger.warning(
                    "第 %d 页公式块 VLM 识别失败，保留公式图片: %s",
                    page_index + 1,
                    exc,
                )
                block = _make_image_block(block_cls, page_image, bbox, label, block_label="image")
                if block is not None:
                    blocks.append(block)
            else:
                blocks.append(
                    block_cls(label=_formula_block_label(label), bbox=bbox, content=content)
                )
            covered_chars += count_bbox_chars(bbox)
        elif label in NATIVE_TEXT_LABELS:
            content = native_text_for_bbox(bbox)
            if content:
                blocks.append(block_cls(label=_text_block_label(label), bbox=bbox, content=content))
                covered_chars += count_bbox_chars(bbox)
        elif label in IMAGE_LABELS or label in _OFFICIAL_IMAGE_LABELS:
            if box_index in consumed_image_indices:
                continue
            block = _make_image_block(
                block_cls,
                page_image,
                bbox,
                label,
                block_label=_image_block_label(label),
            )
            if block is not None:
                blocks.append(block)
                emitted_image_blocks[box_index] = block
        else:
            content = native_text_for_bbox(bbox)
            if content:
                blocks.append(block_cls(label=_text_block_label(label), bbox=bbox, content=content))
                covered_chars += count_bbox_chars(bbox)
                continue
            block = _make_image_block(
                block_cls,
                page_image,
                bbox,
                label,
                block_label=_image_block_label(label),
            )
            if block is not None:
                logger.warning("第 %d 页未知版面标签 %s，按图片块处理", page_index + 1, label)
                blocks.append(block)
            else:
                logger.warning(
                    "第 %d 页未知版面标签 %s，无法生成文本或图片块，已跳过",
                    page_index + 1,
                    label,
                )

    coverage = covered_chars / total_chars if total_chars else 0.0
    if not blocks or coverage < NATIVE_TEXT_COVERAGE_MIN:
        raise _PageFallback(
            f"第 {page_index + 1} 页原生文本覆盖率 {coverage:.2f}"
            f"（阈值 {NATIVE_TEXT_COVERAGE_MIN}）"
        )

    return result_cls(
        {
            "input_path": file_name,
            "page_index": page_index,
            "page_count": page_count,
            "width": width,
            "height": height,
            "model_settings": {
                "use_doc_preprocessor": False,
                "use_layout_detection": True,
                "use_ocr_for_image_block": False,
                "use_seal_recognition": False,
                "use_chart_recognition": False,
                "markdown_ignore_labels": list(_MARKDOWN_IGNORE_LABELS),
            },
            "parsing_res_list": blocks,
            "imgs_in_doc": imgs_in_doc,
            "layout_det_res": None,
            "doc_preprocessor_res": None,
            "table_res_list": [],
            "spotting_res": {},
        }
    )


# ---------------------------------------------------------------------------
# 逐页回退、整篇回退与主流程
# ---------------------------------------------------------------------------
def _single_page_pdf_bytes(document: Any, page_index: int) -> bytes:
    subset = pdfium.PdfDocument.new()
    try:
        subset.import_pages(document, [page_index])
        buffer = io.BytesIO()
        subset.save(buffer)
        return buffer.getvalue()
    finally:
        subset.close()


def _subset_pdf_bytes(data: bytes, max_pages: int | None) -> bytes:
    if max_pages is None:
        return data
    source = pdfium.PdfDocument(data)
    try:
        if max_pages >= len(source):
            return data
        target = pdfium.PdfDocument.new()
        try:
            target.import_pages(source, list(range(max_pages)))
            buffer = io.BytesIO()
            target.save(buffer)
            return buffer.getvalue()
        finally:
            target.close()
    finally:
        source.close()


def _set_page_positions(page_result: Any, page_index: int, page_count: int) -> None:
    for key, value in (("page_index", page_index), ("page_count", page_count)):
        try:
            page_result[key] = value
            continue
        except Exception:
            pass
        if hasattr(page_result, key):
            try:
                setattr(page_result, key, value)
                continue
            except Exception:
                pass
        logger.warning(
            "无法为第 %d 页 OCR 回退结果设置 %s=%s",
            page_index + 1,
            key,
            value,
        )


def _fallback_page(
    document: Any,
    engine: Any,
    *,
    page_index: int,
    page_count: int,
    reason: str,
) -> Any:
    logger.warning(
        "PDF 第 %d/%d 页原生路径不可用，回退官方 OCR: %s",
        page_index + 1,
        page_count,
        reason,
    )
    data = _single_page_pdf_bytes(document, page_index)
    with tempfile.TemporaryDirectory(prefix="vl2doc_native_") as tmp_dir:
        path = Path(tmp_dir) / f"page_{page_index + 1}.pdf"
        path.write_bytes(data)
        pages = engine.recognize(str(path))
    if not pages:
        raise RuntimeError(f"PDF 第 {page_index + 1} 页 OCR 回退未返回结果")
    result = pages[0]
    _set_page_positions(result, page_index, page_count)
    return result


def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None and cancel_check():
        raise ConversionCancelled("PDF 原生转换已取消")


def _report_progress(
    progress_cb: ProgressCallback | None, stage: str, done: int, total: int
) -> None:
    if progress_cb is not None:
        progress_cb(stage, done, total)


def _render_markdown_result(
    restructured: Any,
    *,
    file_name: str,
    page_count: int,
    extract_seals: bool,
) -> MarkdownResult:
    if not restructured:
        raise RuntimeError("PDF 原生路径多页重组未返回结果")
    try:
        info = restructured[0].markdown
    except Exception as exc:
        raise RuntimeError(f"PDF 原生路径 Markdown 渲染失败: {exc}") from exc
    if not isinstance(info, dict):
        raise RuntimeError("PDF 原生路径 Markdown 结果为非预期类型")
    markdown = str(info.get("markdown_texts") or "")
    raw_images = info.get("markdown_images") or {}
    # 延迟导入，避免与 ocr.py（Task 8 的 convert_pdf 延迟导入本模块）形成循环依赖。
    from .ocr import _drop_seal_images, _image_to_png_bytes

    images: dict[str, bytes] = {}
    for rel_path, value in raw_images.items():
        try:
            images[str(rel_path)] = _image_to_png_bytes(value)
        except Exception as exc:
            logger.warning("PDF 原生路径图片转换失败，已跳过 %s: %s", rel_path, exc)
    if not extract_seals:
        markdown, images = _drop_seal_images(markdown, images)
    title = Path(file_name).stem.strip() if file_name else ""
    return MarkdownResult(
        markdown=markdown,
        images=images,
        title=title,
        source_format="pdf",
        page_count=page_count,
    )


def _convert_with_official_ocr(
    engine: Any,
    data: bytes,
    *,
    file_name: str,
    max_pages: int | None,
    extract_seals: bool,
    progress_cb: ProgressCallback | None,
    cancel_check: CancelCheck | None,
) -> MarkdownResult:
    """整篇回退官方 OCR（DocVortex 不可用或原生路径整篇异常）。"""
    _raise_if_cancelled(cancel_check)
    ocr_data = _subset_pdf_bytes(data, max_pages)
    with tempfile.TemporaryDirectory(prefix="vl2doc_native_ocr_") as tmp_dir:
        path = Path(tmp_dir) / "input.pdf"
        path.write_bytes(ocr_data)
        pages = engine.recognize(str(path))
    if not pages:
        raise RuntimeError("PDF 原生路径回退官方 OCR 未返回页面结果")
    _raise_if_cancelled(cancel_check)
    restructured = engine.restructure(pages)
    if not restructured:
        raise RuntimeError("PDF 原生路径回退官方 OCR 多页重组未返回结果")
    page_count = len(pages)
    result = _render_markdown_result(
        restructured,
        file_name=file_name,
        page_count=page_count,
        extract_seals=extract_seals,
    )
    _report_progress(progress_cb, "ocr", page_count, page_count)
    return result


def convert_pdf_native(
    data: bytes,
    *,
    file_name: str = "",
    max_pages: int | None = None,
    extract_seals: bool = False,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    chunk_pages: int = DEFAULT_CHUNK_PAGES,
) -> MarkdownResult:
    """PDF bytes → high 风格原生快速路径 → MarkdownResult（图片为 PNG bytes）。"""
    if max_pages is not None and (
        isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages <= 0
    ):
        raise ValueError("max_pages 必须为正整数或 None")
    if isinstance(chunk_pages, bool) or not isinstance(chunk_pages, int) or chunk_pages <= 0:
        raise ValueError("chunk_pages 必须为正整数")

    _raise_if_cancelled(cancel_check)
    document = pdfium.PdfDocument(bytes(data))
    try:
        total = len(document)
        if max_pages is not None:
            total = min(total, max_pages)
        if total <= 0:
            raise RuntimeError("PDF 没有可处理的页面")

        engine = get_engine()
        try:
            dv_document = _open_docvortex_document(data)
        except _DocVortexUnavailable as exc:
            logger.warning("PDF 原生路径 DocVortex 不可用，整篇回退官方 OCR: %s", exc)
            return _convert_with_official_ocr(
                engine,
                data,
                file_name=file_name,
                max_pages=max_pages,
                extract_seals=extract_seals,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        try:
            layout_model = warm_up_layout_model()
            page_results: list[Any] = []
            for chunk_start in range(0, total, chunk_pages):
                _raise_if_cancelled(cancel_check)
                chunk_indices = range(chunk_start, min(chunk_start + chunk_pages, total))
                chunk_images: list[tuple[int, Image.Image]] = []
                for page_index in chunk_indices:
                    _raise_if_cancelled(cancel_check)
                    page = document[page_index]
                    try:
                        image = _render_page_image(page, PAGE_RENDER_SCALE)
                    finally:
                        page.close()
                    chunk_images.append((page_index, image))

                import numpy as np

                layout_images = [
                    np.ascontiguousarray(np.asarray(image)[:, :, ::-1]) for _, image in chunk_images
                ]
                with _LAYOUT_INFER_LOCK:
                    detections = list(layout_model.predict(layout_images))
                if len(detections) != len(chunk_images):
                    raise RuntimeError(
                        f"版面检测返回页面数不一致（期望 {len(chunk_images)}，"
                        f"实际 {len(detections)}）"
                    )
                for (page_index, image), detection in zip(chunk_images, detections, strict=True):
                    _raise_if_cancelled(cancel_check)
                    page_context = _NativePageContext(dv_document[page_index])
                    try:
                        page_result = _build_native_page(
                            layout_result=detection,
                            page_image=image,
                            page_context=page_context,
                            page_index=page_index,
                            page_count=total,
                            file_name=file_name,
                            engine=engine,
                            legacy_chars_loader=_legacy_chars_loader(document, page_index),
                        )
                        stage = "native"
                    except _PageFallback as exc:
                        page_result = _fallback_page(
                            document,
                            engine,
                            page_index=page_index,
                            page_count=total,
                            reason=str(exc),
                        )
                        stage = "ocr"
                    page_results.append(page_result)
                    _report_progress(progress_cb, stage, len(page_results), total)

            restructured = engine.restructure(page_results)
            return _render_markdown_result(
                restructured,
                file_name=file_name,
                page_count=total,
                extract_seals=extract_seals,
            )
        except ConversionCancelled:
            raise
        except TimeoutError:
            raise
        except _DocVortexUnavailable as exc:
            logger.warning("PDF 原生路径 DocVortex API 不可用，整篇回退官方 OCR: %s", exc)
        except Exception as exc:
            logger.warning("PDF 原生路径整篇失败，回退官方 OCR: %s", exc)
        finally:
            _close_docvortex_document(dv_document)

        return _convert_with_official_ocr(
            engine,
            data,
            file_name=file_name,
            max_pages=max_pages,
            extract_seals=extract_seals,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )
    finally:
        document.close()
