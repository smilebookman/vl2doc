"""输出层公共数据结构与图片内联（data URI）。"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# 转换进度回调：(阶段, 已完成数量, 总数量)；阶段如 "native" / "ocr"。
ProgressCallback = Callable[[str, int | None, int | None], None]
# 取消检查回调：返回 True 表示请求取消。
CancelCheck = Callable[[], bool]


class ConversionCancelled(Exception):
    """转换被调用方取消。"""


_MD_IMAGE_RE = re.compile(
    r"""!\[(?P<alt>[^\]]*)\]\((?P<path>[^)\s]+)(?P<title>\s+(?:"[^"]*"|'[^']*'))?\)"""
)
_HTML_IMG_SRC_RE = re.compile(
    r"""(?P<pre><img\b[^>]*?\bsrc=)(?P<q>["'])(?P<path>[^"']+)(?P=q)""",
    re.IGNORECASE,
)
_HTML_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
_DOCVORTEX_IMAGE_DETAILS_RE = re.compile(
    r"<details>\s*<summary>\s*image content\s*</summary>.*?</details>",
    re.IGNORECASE | re.DOTALL,
)
_EMPTY_IMAGE_DIV_RE = re.compile(r"<div\b[^>]*>\s*</div>", re.IGNORECASE | re.DOTALL)


@dataclass
class MarkdownResult:
    """各转换器统一返回的结果。"""

    markdown: str
    images: dict[str, bytes] = field(default_factory=dict)
    title: str = ""
    source_format: str = ""
    page_count: int | None = None


def image_mime(image_bytes: bytes) -> str:
    """按字节头嗅探图片 MIME 类型，无法识别时默认 image/png。"""
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    if image_bytes.startswith(b"BM"):
        return "image/bmp"
    return "image/png"


def to_data_uri(image_bytes: bytes) -> str:
    """把图片字节编码为 data URI。"""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{image_mime(image_bytes)};base64,{encoded}"


def _should_skip_reference(path: str) -> bool:
    """data URI 与 http(s) 链接不是本地图片引用，直接跳过。"""
    low = path.strip().lower()
    return low.startswith(("data:", "http://", "https://"))


def inline_images(markdown: str, images: Mapping[str, bytes]) -> str:
    """把 Markdown 图片与 HTML <img> 引用中的本地图片替换为 data URI。"""
    if not markdown:
        return markdown

    def replace_html(match: re.Match[str]) -> str:
        path = match.group("path")
        data = images.get(path)
        if data is None:
            if not _should_skip_reference(path):
                logger.warning("图片未找到对应数据，保持原引用: %s", path)
            return match.group(0)
        return f"{match.group('pre')}{match.group('q')}{to_data_uri(data)}{match.group('q')}"

    def replace_md(match: re.Match[str]) -> str:
        path = match.group("path")
        data = images.get(path)
        if data is None:
            if not _should_skip_reference(path):
                logger.warning("图片未找到对应数据，保持原引用: %s", path)
            return match.group(0)
        title = match.group("title") or ""
        return f"![{match.group('alt')}]({to_data_uri(data)}{title})"

    text = _HTML_IMG_SRC_RE.sub(replace_html, markdown)
    return _MD_IMAGE_RE.sub(replace_md, text)


def strip_images(markdown: str) -> str:
    """移除 Markdown/HTML 图片引用及 DocVortex 图片详情块。"""
    if not markdown:
        return markdown
    text = _HTML_IMG_TAG_RE.sub("", markdown)
    text = _MD_IMAGE_RE.sub("", text)
    text = _DOCVORTEX_IMAGE_DETAILS_RE.sub("", text)
    return _EMPTY_IMAGE_DIV_RE.sub("", text)
