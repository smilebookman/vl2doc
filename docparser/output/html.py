"""HTML 输出层：安全清洗、Markdown→HTML、独立 HTML 文档包装。"""

from __future__ import annotations

import html as html_lib
import re

from bs4 import BeautifulSoup, Tag
from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin

from .css import DOC_CSS
from .math import render_math, render_math_in_text

_DANGEROUS_TAGS = (
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "template",
    "link",
    "meta",
    "base",
    "form",
    "input",
    "button",
    "textarea",
    "select",
    "noscript",
    "svg",
    "annotation",
    "annotation-xml",
    "maction",
    "mglyph",
    "malignmark",
    "semantics",
)
_DANGEROUS_ATTRS = {"srcdoc", "formaction"}
_MATHML_TAGS = frozenset(
    {
        "math",
        "mrow",
        "mi",
        "mn",
        "mo",
        "mtext",
        "mspace",
        "ms",
        "msup",
        "msub",
        "msubsup",
        "mfrac",
        "msqrt",
        "mroot",
        "munder",
        "mover",
        "munderover",
        "mtable",
        "mtr",
        "mtd",
        "mstyle",
        "mpadded",
        "mphantom",
        "menclose",
        "mfenced",
    }
)
_MATHML_ATTRS = frozenset(
    {
        "xmlns",
        "display",
        "class",
        "dir",
        "mathvariant",
        "mathsize",
        "mathcolor",
        "mathbackground",
        "scriptlevel",
        "displaystyle",
        "stretchy",
        "fence",
        "separator",
        "lspace",
        "rspace",
        "accent",
        "accentunder",
        "movablelimits",
        "largeop",
        "symmetric",
        "linethickness",
        "columnalign",
        "columnlines",
        "columnspacing",
        "columnspan",
        "rowalign",
        "rowlines",
        "rowspacing",
        "rowspan",
        "frame",
        "framespacing",
        "equalrows",
        "equalcolumns",
        "side",
        "minlabelspacing",
        "width",
        "height",
        "depth",
        "voffset",
        "maxsize",
        "minsize",
        "form",
        "notation",
        "open",
        "close",
        "separators",
        "maxwidth",
        "minwidth",
    }
)
_URL_ATTRS = {
    "href",
    "src",
    "xlink:href",
    "action",
    "data",
    "poster",
    "background",
    "srcset",
}
_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "mailto", "tel"})
_ALLOWED_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpe?g|webp|gif|bmp|tiff?);base64,",
    re.IGNORECASE,
)
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]*):")
_URL_OBFUSCATION_RE = re.compile(r"[\x00-\x20\x7f]+")
_ESCAPED_DOLLAR_SENTINEL = "\ue000"


def _is_dangerous_url(value: str) -> bool:
    """只允许常见安全协议、相对地址和位图 data URI。"""
    compact = _URL_OBFUSCATION_RE.sub("", value).lower()
    if not compact:
        return False
    if compact.startswith("data:"):
        return not bool(_ALLOWED_DATA_IMAGE_RE.match(compact))
    scheme = _SCHEME_RE.match(compact)
    if scheme is not None:
        return scheme.group(1) not in _ALLOWED_URL_SCHEMES
    return False


def _has_dangerous_url(attr_name: str, value: str) -> bool:
    """属性值是否含危险 URL（srcset 逐个候选检查）。"""
    if attr_name == "srcset":
        return any(
            _is_dangerous_url(candidate.strip().split()[0])
            for candidate in value.split(",")
            if candidate.strip()
        )
    return _is_dangerous_url(value)


def _sanitize_mathml_attrs(tag: Tag) -> None:
    """MathML 标签只保留白名单属性（删除 href/xlink:href/on*/style 等）。"""
    for attr_name in list(tag.attrs.keys()):
        if attr_name.lower() not in _MATHML_ATTRS:
            del tag.attrs[attr_name]


def _sanitize_mathml_children(node: Tag) -> None:
    """递归移除不在 MathML 白名单内的子元素并过滤其属性。"""
    for child in list(node.children):
        if getattr(child, "name", None) is None:
            continue
        if child.name not in _MATHML_TAGS:
            child.decompose()
            continue
        _sanitize_mathml_attrs(child)
        _sanitize_mathml_children(child)


def sanitize_html(fragment: str) -> str:
    """移除危险标签、事件属性与危险 URL，返回清洗后的 HTML 片段。"""
    soup = BeautifulSoup(fragment, "html.parser")
    for tag in soup.find_all(_DANGEROUS_TAGS):
        tag.decompose()
    for tag in soup.find_all(True):
        for attr_name in list(tag.attrs.keys()):
            low = attr_name.lower()
            if low.startswith("on") or low in _DANGEROUS_ATTRS or low == "style":
                del tag.attrs[attr_name]
                continue
            value = tag.attrs.get(attr_name)
            if low in _URL_ATTRS and isinstance(value, str) and _has_dangerous_url(low, value):
                del tag.attrs[attr_name]
    for math_tag in soup.find_all("math"):
        _sanitize_mathml_attrs(math_tag)
        _sanitize_mathml_children(math_tag)
    return str(soup)


def _render_math_inline(self, tokens, idx, options, env) -> str:
    """用未裁剪的 token 内容渲染行内公式，保留货币文本的空格。"""
    return _protect_math_output(render_math(str(tokens[idx].content), display=False))


def _render_math_block(self, tokens, idx, options, env) -> str:
    return _protect_math_output(render_math(str(tokens[idx].content), display=True))


def _protect_math_output(rendered: str) -> str:
    """避免 DOM 文本扫描重复处理 Markdown 数学 token 的回退文本。"""
    if rendered.lstrip().startswith("<math"):
        return rendered
    return rendered.replace("$", _ESCAPED_DOLLAR_SENTINEL)


def _protect_escaped_dollar(state, silent) -> bool:
    """把 Markdown 的 `\\$` 转成公式扫描不会处理的占位符。"""
    if state.src[state.pos] != "\\" or state.pos + 1 >= state.posMax:
        return False
    if state.src[state.pos + 1] != "$":
        return False
    if not silent:
        token = state.push("text", "", 0)
        token.content = _ESCAPED_DOLLAR_SENTINEL
    state.pos += 2
    return True


def markdown_to_html(markdown_text: str) -> str:
    """把 Markdown 文本渲染为经安全清洗的 HTML 片段。"""
    md = (
        MarkdownIt("commonmark", {"html": True, "linkify": False})
        .enable("table")
        .enable("strikethrough")
        .use(
            dollarmath_plugin,
            allow_labels=False,
            allow_space=True,
            allow_digits=True,
        )
    )
    md.inline.ruler.before("escape", "escaped_dollar", _protect_escaped_dollar)
    # 覆盖插件的渲染规则，避免其 strip() 丢失 `$100 和 $200` 中定界符旁的空格。
    md.add_render_rule("math_inline", _render_math_inline)
    md.add_render_rule("math_block", _render_math_block)
    rendered = render_math_in_text(md.render(markdown_text))
    return sanitize_html(rendered.replace(_ESCAPED_DOLLAR_SENTINEL, "$"))


def render_html_document(body_html: str, *, title: str = "文档") -> str:
    """把 HTML 片段包装为完整独立的 HTML 文档。"""
    safe_title = html_lib.escape(title or "文档")
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        f"<style>\n{DOC_CSS}\n</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="doc">\n'
        f"{body_html}\n"
        "</main>\n"
        "</body>\n"
        "</html>"
    )
