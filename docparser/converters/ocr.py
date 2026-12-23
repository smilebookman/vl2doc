"""图片/PDF → 官方 PaddleOCR-VL 管线（predict + restructure_pages）→ MarkdownResult。"""

from __future__ import annotations

import io
import logging
import re
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image

from ..engine import get_engine
from ..output.markdown import (
    CancelCheck,
    ConversionCancelled,
    MarkdownResult,
    ProgressCallback,
)
from ..pdf_classify import classify_pdf

logger = logging.getLogger(__name__)

_SEAL_PATH_MARKER = "img_in_seal_box"


def subset_pdf_bytes(data: bytes, max_pages: int) -> bytes:
    """只保留 PDF 前 max_pages 页（页数不足时原样返回）。"""
    import pypdfium2 as pdfium

    src = pdfium.PdfDocument(data)
    try:
        if max_pages >= len(src):
            return data
        dst = pdfium.PdfDocument.new()
        try:
            dst.import_pages(src, list(range(max_pages)))
            out = io.BytesIO()
            dst.save(out)
            return out.getvalue()
        finally:
            dst.close()
    finally:
        src.close()


def _image_to_png_bytes(value: Any) -> bytes:
    """把官方结果中的图片对象（PIL.Image / bytes / ndarray）统一转成 PNG bytes。"""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, Image.Image):
        image = value
    else:
        import numpy as np

        array = np.asarray(value)
        if array.ndim == 2:
            image = Image.fromarray(array.astype("uint8"))
        elif array.ndim == 3 and array.shape[2] >= 3:
            rgb = array[:, :, :3][:, :, ::-1]
            image = Image.fromarray(rgb.astype("uint8"))
        else:
            raise ValueError("不支持的图片对象")
    if image.mode not in ("RGB", "RGBA", "L", "P"):
        image = image.convert("RGB")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _drop_seal_images(markdown: str, images: dict[str, bytes]) -> tuple[str, dict[str, bytes]]:
    """移除官方版面标签为 seal 的图片及其在 Markdown/HTML 中的引用。"""
    seal_paths = [path for path in images if _SEAL_PATH_MARKER in path]
    if not seal_paths:
        return markdown, images
    kept = {path: data for path, data in images.items() if _SEAL_PATH_MARKER not in path}
    for path in seal_paths:
        escaped = re.escape(path)
        markdown = re.sub(
            rf"""<img\b[^>]*?\bsrc=(?:"{escaped}"|'{escaped}')[^>]*?>""",
            "",
            markdown,
            flags=re.IGNORECASE,
        )
        markdown = re.sub(
            rf"""!\[[^\]]*\]\(\s*{escaped}(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)""",
            "",
            markdown,
        )
    markdown = re.sub(r"<div\b[^>]*>\s*</div>", "", markdown, flags=re.IGNORECASE)
    return markdown, kept


def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
    """取消回调为真时抛出 ``ConversionCancelled``。"""
    if cancel_check is not None and cancel_check():
        raise ConversionCancelled("OCR 转换已取消")


def _pdf_page_count(data: bytes) -> int:
    """用 pypdfium2 读取 PDF 页数。"""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(data)
    try:
        return len(document)
    finally:
        document.close()


def _extract_pdf_pages(data: bytes, start: int, end: int) -> bytes:
    """抽取 PDF 的 ``[start, end)`` 页另存为新的 PDF bytes。"""
    import pypdfium2 as pdfium

    source = pdfium.PdfDocument(data)
    try:
        target = pdfium.PdfDocument.new()
        try:
            target.import_pages(source, list(range(start, end)))
            buffer = io.BytesIO()
            target.save(buffer)
            return buffer.getvalue()
        finally:
            target.close()
    finally:
        source.close()


def _assign_page_index(target: Any, page_index: int) -> None:
    """优先按字典键、其次按属性写入 ``page_index``。"""
    try:
        target["page_index"] = page_index
        return
    except Exception:
        pass
    try:
        target.page_index = page_index
    except Exception:
        logger.debug("无法为 OCR 分块结果设置 page_index=%s", page_index)


def _normalize_page_index(page_result: Any, page_index: int) -> None:
    """把单个页结果及其块列表的 ``page_index`` 规范为全局页号。"""
    _assign_page_index(page_result, page_index)
    try:
        blocks = page_result.get("parsing_res_list") or []
    except Exception:
        blocks = getattr(page_result, "parsing_res_list", None) or []
    for block in blocks:
        _assign_page_index(block, page_index)


def convert_pdf_native(*args: Any, **kwargs: Any) -> MarkdownResult:
    """延迟导入 ``pdf_native.convert_pdf_native`` 的代理，避免模块级循环导入。"""
    from .pdf_native import convert_pdf_native as _impl

    return _impl(*args, **kwargs)


def _recognize_pages(engine: Any, path: str) -> Any:
    """优先使用逐页流式接口，兼容只提供 recognize 的旧引擎/测试替身。"""
    recognize_iter = getattr(engine, "recognize_iter", None)
    if callable(recognize_iter):
        yield from recognize_iter(path)
        return
    yield from engine.recognize(path)


def convert_ocr(
    data: bytes,
    *,
    suffix: str,
    file_name: str = "",
    max_pages: int | None = None,
    extract_seals: bool = False,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    chunk_pages: int = 16,
) -> MarkdownResult:
    """图片/PDF bytes → 官方 PaddleOCR-VL → MarkdownResult。

    默认隐藏官方版面标签为 seal 的印章图片块；extract_seals=True 时保留提取的印章。
    提供 ``progress_cb`` 且输入为 PDF 时按 ``chunk_pages`` 分块识别，逐页回调
    ``("ocr", done, total)``，汇总全部页后统一重组；否则保持单次识别行为。
    """
    suffix = suffix.lower()
    if isinstance(chunk_pages, bool) or not isinstance(chunk_pages, int) or chunk_pages <= 0:
        raise ValueError("chunk_pages 必须为正整数")
    _raise_if_cancelled(cancel_check)
    if suffix == ".pdf" and max_pages is not None:
        data = subset_pdf_bytes(data, max_pages)
    with tempfile.TemporaryDirectory(prefix="vl2doc_") as td:
        tmp_dir = Path(td)
        engine = get_engine()
        if suffix == ".pdf" and progress_cb is not None:
            total = _pdf_page_count(data)
            if total <= 0:
                raise RuntimeError("PDF 没有可处理的页面")
            pages: list[Any] = []
            for start in range(0, total, chunk_pages):
                _raise_if_cancelled(cancel_check)
                end = min(start + chunk_pages, total)
                chunk_path = tmp_dir / f"input_{start}_{end}{suffix}"
                chunk_path.write_bytes(_extract_pdf_pages(data, start, end))
                expected_pages = end - start
                chunk_count = 0
                for offset, page_result in enumerate(_recognize_pages(engine, str(chunk_path))):
                    _normalize_page_index(page_result, start + offset)
                    pages.append(page_result)
                    chunk_count += 1
                    progress_cb("ocr", len(pages), total)
                if chunk_count == 0:
                    raise RuntimeError(f"OCR 未返回任何页面结果（页 {start + 1}-{end}）")
                if chunk_count != expected_pages:
                    raise RuntimeError(
                        f"OCR 返回页数不一致（页 {start + 1}-{end}："
                        f"期望 {expected_pages}，实际 {chunk_count}）"
                    )
            if not pages:
                raise RuntimeError("OCR 未返回任何页面结果")
            _raise_if_cancelled(cancel_check)
            restructured = engine.restructure(pages)
            page_count = total
        else:
            tmp_path = tmp_dir / f"input{suffix}"
            tmp_path.write_bytes(data)
            pages = engine.recognize(str(tmp_path))
            if not pages:
                raise RuntimeError("OCR 未返回任何页面结果")
            _raise_if_cancelled(cancel_check)
            restructured = engine.restructure(pages)
            page_count = len(pages)
            if progress_cb is not None and pages:
                progress_cb("ocr", len(pages), len(pages))
    if not restructured:
        raise RuntimeError("OCR 多页重组未返回结果")
    info = restructured[0].markdown
    markdown = str(info.get("markdown_texts") or "")
    raw_images = info.get("markdown_images") or {}
    images: dict[str, bytes] = {}
    for rel_path, value in raw_images.items():
        try:
            images[str(rel_path)] = _image_to_png_bytes(value)
        except Exception as exc:
            logger.warning("OCR 图片转换失败，已跳过 %s: %s", rel_path, exc)
    if not extract_seals:
        markdown, images = _drop_seal_images(markdown, images)
    title = Path(file_name).stem.strip() if file_name else ""
    return MarkdownResult(
        markdown=markdown,
        images=images,
        title=title,
        source_format="pdf" if suffix == ".pdf" else "image",
        page_count=page_count,
    )


def convert_pdf(
    data: bytes,
    *,
    file_name: str = "",
    max_pages: int | None = None,
    extract_seals: bool = False,
    pdf_mode: str = "auto",
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    chunk_pages: int = 16,
) -> MarkdownResult:
    """PDF bytes 按 ``pdf_mode`` 路由到原生快速路径或官方 OCR。

    ``ocr`` 直接走官方 OCR；``native`` 直接走原生路径（不可用页由原生路径内部回退）；
    ``auto`` 先判型，文本层正常时尝试原生路径，非取消除外异常记录 warning 后回退
    官方 OCR，判型为扫描/乱码时直接走官方 OCR。
    """
    if pdf_mode not in ("auto", "native", "ocr"):
        raise ValueError(f"pdf_mode 仅支持 'auto'、'native' 或 'ocr'，收到 {pdf_mode!r}")
    if isinstance(chunk_pages, bool) or not isinstance(chunk_pages, int) or chunk_pages <= 0:
        raise ValueError("chunk_pages 必须为正整数")
    if pdf_mode == "ocr":
        return convert_ocr(
            data,
            suffix=".pdf",
            file_name=file_name,
            max_pages=max_pages,
            extract_seals=extract_seals,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
            chunk_pages=chunk_pages,
        )
    if pdf_mode == "native":
        return convert_pdf_native(
            data,
            file_name=file_name,
            max_pages=max_pages,
            extract_seals=extract_seals,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
            chunk_pages=chunk_pages,
        )
    if progress_cb is not None:
        progress_cb("classifying", None, None)
    classification = classify_pdf(data, max_pages=max_pages)
    if classification.mode == "txt":
        try:
            return convert_pdf_native(
                data,
                file_name=file_name,
                max_pages=max_pages,
                extract_seals=extract_seals,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                chunk_pages=chunk_pages,
            )
        except ConversionCancelled:
            raise
        except TimeoutError:
            raise
        except Exception as exc:
            logger.warning("PDF 自动模式原生路径失败，回退官方 OCR: %s", exc)
    return convert_ocr(
        data,
        suffix=".pdf",
        file_name=file_name,
        max_pages=max_pages,
        extract_seals=extract_seals,
        progress_cb=progress_cb,
        cancel_check=cancel_check,
        chunk_pages=chunk_pages,
    )
