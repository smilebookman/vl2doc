"""vl2doc 公共入口：唯一函数 ``convert``（文件二进制流 → HTML/Markdown 字符串）。"""

from __future__ import annotations

import io
import logging
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from PIL import Image

from .converters.ocr import convert_ocr, convert_pdf
from .converters.office import OFFICE_FORMATS, convert_office
from .converters.text import (
    convert_delimited,
    convert_html,
    convert_markdown_bytes,
    convert_txt,
)
from .output.html import markdown_to_html, render_html_document
from .output.markdown import (
    CancelCheck,
    ConversionCancelled,
    MarkdownResult,
    ProgressCallback,
    inline_images,
    strip_images,
)
from .output.tables import clean_markdown_tables

logger = logging.getLogger(__name__)

__all__ = ["convert"]

FileInput = bytes | bytearray | memoryview | BinaryIO

_PDF_MODES = ("auto", "native", "ocr")

_SUPPORTED_DESC = (
    "图片(png/jpg/jpeg/webp/gif/bmp/tiff)、PDF、Word(docx/doc)、Excel(xlsx/xls)、"
    "PowerPoint(pptx/ppt)、CSV/TSV、TXT、Markdown、HTML、RTF、ODT/ODS/ODP"
)

_IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp", "tiff", "tif"}
_TEXT_EXTS = {
    "txt": "txt",
    "text": "txt",
    "md": "md",
    "markdown": "md",
    "mdx": "md",
    "html": "html",
    "htm": "html",
    "shtml": "html",
    "csv": "csv",
    "tsv": "tsv",
}
_OFFICE_EXTS = {
    "docx": "docx",
    "docm": "docx",
    "dotx": "docx",
    "xlsx": "xlsx",
    "xlsm": "xlsx",
    "xltx": "xlsx",
    "xltm": "xlsx",
    "xls": "xls",
    "xlt": "xls",
    "pptx": "pptx",
    "pptm": "pptx",
    "potx": "pptx",
    "ppt": "ppt",
    "rtf": "rtf",
    "doc": "doc",
    "odt": "odt",
    "ods": "ods",
    "odp": "odp",
}


@dataclass(frozen=True)
class OutputBundle:
    """一次转换同时产出的 HTML/Markdown 与元数据。"""

    html: str
    markdown: str
    title: str
    source_format: str
    page_count: int | None


# ---------------------------------------------------------------------------
# 输入读取 / 文件名解析 / 格式判定
# ---------------------------------------------------------------------------
def _read_input(file_data: Any) -> bytes:
    """把 bytes 类对象或二进制文件流统一读成 bytes。"""
    if isinstance(file_data, (bytes, bytearray, memoryview)):
        return bytes(file_data)
    read = getattr(file_data, "read", None)
    if callable(read):
        chunk = read()
        if isinstance(chunk, str):
            raise TypeError(
                "file_data 必须是二进制流（bytes / BytesIO / 以 'rb' 打开的文件对象），不能是文本流"
            )
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("file_data.read() 必须返回 bytes")
        return bytes(chunk)
    raise TypeError(
        "file_data 需为 bytes、bytearray、memoryview，或二进制文件流（如 io.BytesIO / open(path,'rb')）"
    )


def _resolve_filename(file_data: Any, file_name: str | None) -> str:
    """优先用显式 file_name，其次取文件对象的 name 属性（basename）。"""
    if file_name:
        return str(file_name)
    name = getattr(file_data, "name", None)
    if isinstance(name, str) and name:
        return Path(name).name
    return ""


def _ext_of(filename: str) -> str:
    """取小写扩展名（不带点）；无文件名返回空串。"""
    return Path(filename).suffix.lower().lstrip(".") if filename else ""


def _looks_binary(data: bytes) -> bool:
    """按 NUL 字节与不可打印字节占比粗略判断是否为二进制内容。"""
    sample = data[:4096]
    if b"\x00" in sample:
        return True
    non_text = sum(1 for b in sample if b < 9 or (13 < b < 32) or b == 127)
    return non_text / max(1, len(sample)) > 0.15


def _image_format_of(data: bytes) -> str | None:
    """用 PIL 识别图片格式，不是支持的图片返回 None。"""
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
    except Exception:
        return None
    return fmt if fmt in ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF") else None


def _detect_format(data: bytes, ext: str) -> str:
    """按魔数/容器结构 → 扩展名 → 文本启发式识别内部格式 kind。"""
    head = data[:8]
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
                if "word/document.xml" in names:
                    return "docx"
                if "xl/workbook.xml" in names:
                    return "xlsx"
                if "ppt/presentation.xml" in names:
                    return "pptx"
                if "content.xml" in names:
                    try:
                        mime = zf.read("mimetype").decode("ascii", "ignore").lower()
                    except Exception:
                        mime = ""
                    if "opendocument.text" in mime:
                        return "odt"
                    if "opendocument.spreadsheet" in mime:
                        return "ods"
                    if "opendocument.presentation" in mime:
                        return "odp"
        except Exception:
            pass
        if ext in _OFFICE_EXTS:
            return _OFFICE_EXTS[ext]
    if head == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        if ext in ("doc", "xls", "ppt"):
            return ext
        probe = data[:65536]
        if b"WordDocument" in probe:
            return "doc"
        if b"Workbook" in probe or b"Book" in probe:
            return "xls"
        if b"PowerPoint Document" in probe:
            return "ppt"
        raise ValueError(
            "检测到旧版 Office OLE 文件，但无法判断是 .doc/.xls/.ppt；"
            "请通过 file_name 提供带后缀的文件名"
        )
    if ext in _IMAGE_EXTS:
        if _image_format_of(data) is None:
            raise ValueError(f"文件扩展名为 .{ext}，但内容不是有效的图片")
        return "image"
    if _image_format_of(data) is not None:
        return "image"
    if ext == "pdf":
        raise ValueError("文件扩展名为 .pdf，但内容不是有效的 PDF")
    if ext in _TEXT_EXTS:
        return _TEXT_EXTS[ext]
    if ext in _OFFICE_EXTS:
        return _OFFICE_EXTS[ext]
    if ext:
        raise ValueError(f"不支持的文件格式 '.{ext}'。当前支持：{_SUPPORTED_DESC}")
    if not _looks_binary(data):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = data.decode("gb18030")
            except UnicodeDecodeError:
                text = ""
        if text:
            low = text.lstrip()[:512].lower()
            if low.startswith("<!doctype html") or low.startswith("<html") or "<body" in low:
                return "html"
            return "txt"
    raise ValueError(
        "无法识别文件格式（既不是已知魔数的图片/PDF/Office 文件，也不是文本）；"
        "请通过 file_name 提供带后缀的文件名"
    )


def _image_suffix(data: bytes, ext: str) -> str:
    """给 OCR 临时文件挑一个与真实图片格式一致的扩展名。"""
    fmt = _image_format_of(data)
    mapping = {
        "JPEG": ".jpg",
        "PNG": ".png",
        "WEBP": ".webp",
        "GIF": ".gif",
        "BMP": ".bmp",
        "TIFF": ".tiff",
    }
    if fmt in mapping:
        return mapping[fmt]
    if ext in _IMAGE_EXTS:
        return "." + ("jpg" if ext == "jpeg" else ext)
    return ".png"


def _title_from_filename(filename: str) -> str:
    """HTML title 兜底：取文件名（不含后缀）。"""
    return Path(filename).stem.strip() if filename else ""


def _validate_pdf_mode(pdf_mode: str) -> None:
    """校验 ``pdf_mode`` 仅取 auto/native/ocr。"""
    if pdf_mode not in _PDF_MODES:
        raise ValueError(f"pdf_mode 仅支持 'auto'、'native' 或 'ocr'，收到 {pdf_mode!r}")


# ---------------------------------------------------------------------------
# 内部处理与唯一公共函数
# ---------------------------------------------------------------------------
def _process(
    file_data: Any,
    file_name: str | None = None,
    *,
    max_pages: int | None = None,
    extract_seals: bool = False,
    pdf_mode: str = "auto",
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    chunk_pages: int = 16,
) -> MarkdownResult:
    """读取输入并按格式路由到转换器，返回 MarkdownResult（供 convert 与验证脚本使用）。"""
    data = _read_input(file_data)
    if not data:
        raise ValueError("输入文件内容为空 (0 字节)")
    if max_pages is not None and (
        isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages <= 0
    ):
        raise ValueError("max_pages 必须为正整数或 None")
    if not isinstance(extract_seals, bool):
        raise ValueError("extract_seals 必须为 bool")
    _validate_pdf_mode(pdf_mode)
    if isinstance(chunk_pages, bool) or not isinstance(chunk_pages, int) or chunk_pages <= 0:
        raise ValueError("chunk_pages 必须为正整数")
    filename = _resolve_filename(file_data, file_name)
    ext = _ext_of(filename)
    kind = _detect_format(data, ext)
    try:
        if kind == "image":
            return convert_ocr(
                data,
                suffix=_image_suffix(data, ext),
                file_name=filename,
                max_pages=None,
                extract_seals=extract_seals,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                chunk_pages=chunk_pages,
            )
        if kind == "pdf":
            return convert_pdf(
                data,
                file_name=filename,
                max_pages=max_pages,
                extract_seals=extract_seals,
                pdf_mode=pdf_mode,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                chunk_pages=chunk_pages,
            )
        if kind in OFFICE_FORMATS:
            return convert_office(data, fmt=kind)
        if kind == "txt":
            return convert_txt(data)
        if kind in ("csv", "tsv"):
            return convert_delimited(data, suffix=kind)
        if kind == "md":
            return convert_markdown_bytes(data)
        if kind == "html":
            return convert_html(data)
        raise ValueError(f"不支持的文件格式: {kind}")
    except ConversionCancelled:
        raise
    except TimeoutError:
        raise
    except (ValueError, RuntimeError, TypeError):
        raise
    except Exception as exc:
        raise ValueError(f"解析 {kind} 文件失败: {exc}") from exc


def _render_outputs(
    file_data: Any,
    file_name: str | None = None,
    *,
    max_pages: int | None = None,
    extract_seals: bool = False,
    pdf_mode: str = "auto",
    keep_images: bool = True,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    chunk_pages: int = 16,
) -> OutputBundle:
    """调用一次 ``_process``，同时渲染 HTML 与 Markdown 并返回元数据。"""
    _validate_pdf_mode(pdf_mode)
    if not isinstance(keep_images, bool):
        raise ValueError("keep_images 必须为 bool")
    filename = _resolve_filename(file_data, file_name)
    result = _process(
        file_data,
        file_name,
        max_pages=max_pages,
        extract_seals=extract_seals,
        pdf_mode=pdf_mode,
        progress_cb=progress_cb,
        cancel_check=cancel_check,
        chunk_pages=chunk_pages,
    )
    if keep_images:
        markdown = inline_images(result.markdown, result.images)
    else:
        markdown = strip_images(result.markdown)
    title = result.title or _title_from_filename(filename) or "文档"
    html = render_html_document(markdown_to_html(markdown), title=title)
    markdown = clean_markdown_tables(markdown)
    return OutputBundle(
        html=html,
        markdown=markdown,
        title=title,
        source_format=result.source_format,
        page_count=result.page_count,
    )


def convert(
    file_data: FileInput,
    file_name: str | None = None,
    *,
    output_format: str = "html",
    max_pages: int | None = None,
    extract_seals: bool = False,
    pdf_mode: str = "auto",
    keep_images: bool = True,
) -> str:
    """把文件二进制流转换为 HTML（默认）或 Markdown 字符串。

    参数
    ----
    file_data : bytes / bytearray / memoryview，或二进制文件对象（io.BytesIO、
        open(path, "rb") 等）。
    file_name : 可选原文件名（用于扩展名判型；旧版 OLE 文件建议提供）。
    output_format : "html"（默认）或 "md"。
    max_pages : 仅 PDF 生效；正整数表示只处理前 N 页，None 表示全部页。
    extract_seals : 是否提取/保留印章图片；默认 False 隐藏官方版面标签为 seal 的印章
        图片块（含其 Markdown/HTML 引用），True 时保留（仅图片/PDF 的 OCR 路径生效）。
    pdf_mode : 仅 PDF 生效；"auto"（默认）按文本层判型在原生快速路径与官方 OCR 间
        路由并回退，"native" 走原生快速路径，"ocr" 强制官方 OCR。
    keep_images : 是否在最终 HTML/Markdown 中保留图片；默认 True。False 时移除
        所有图片引用（不影响文字、表格和公式识别）。

    返回自包含的 HTML 文档或 Markdown 字符串（图片以 data URI 内嵌）。

    异常
    ----
    ValueError
        空输入、不支持的格式、损坏或无法解析的文件、非法参数、缺少外部转换工具。
    TypeError
        file_data 不是 bytes 类对象或二进制文件流。
    RuntimeError
        OCR 服务不可用、管线初始化失败或推理失败。
    """
    if output_format not in ("html", "md"):
        raise ValueError(f"output_format 仅支持 'html' 或 'md'，收到 {output_format!r}")
    _validate_pdf_mode(pdf_mode)
    if not isinstance(keep_images, bool):
        raise ValueError("keep_images 必须为 bool")
    bundle = _render_outputs(
        file_data,
        file_name,
        max_pages=max_pages,
        extract_seals=extract_seals,
        pdf_mode=pdf_mode,
        keep_images=keep_images,
    )
    return bundle.markdown if output_format == "md" else bundle.html
