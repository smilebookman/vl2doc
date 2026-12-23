"""LaTeX 公式渲染：LaTeX → MathML，异常/非数学内容回退为转义文本。"""

from __future__ import annotations

import html as html_lib
import logging
import re

from bs4 import (
    BeautifulSoup,
    CData,
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    ProcessingInstruction,
)
from latex2mathml.converter import convert as _convert_latex

logger = logging.getLogger(__name__)

_MATH_MARKERS = frozenset("\\^_{}=<>≤≥±×÷→∑∫√")
_SHORT_VARIABLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,2}$")
_MATH_SPAN_RE = re.compile(
    r"(?<!\\)\$\$(?P<display>.+?)\$\$|(?<!\\)\$(?!\$)(?P<inline>[^$\n]+?)\$(?!\$)",
    re.DOTALL,
)
_SKIP_TAGS = frozenset({"code", "pre", "math", "script", "style"})
_NON_TEXT_STRINGS = (Comment, CData, Declaration, Doctype, ProcessingInstruction)


def latex_to_mathml(latex: str, *, display: bool = False) -> str:
    """调用 latex2mathml 把 LaTeX 转为 MathML；空公式抛 ValueError。"""
    if not latex or not latex.strip():
        raise ValueError("LaTeX 公式不能为空")
    return _convert_latex(latex.strip(), display="block" if display else "inline")


def _looks_like_math(latex: str) -> bool:
    """判断一段文本是否更像数学公式而非货币等普通文本。"""
    text = latex.strip()
    if not text:
        return False
    if any(marker in text for marker in _MATH_MARKERS):
        return True
    return _SHORT_VARIABLE_RE.fullmatch(text) is not None


def _fallback_text(latex: str, display: bool) -> str:
    delimiter = "$$" if display else "$"
    return html_lib.escape(f"{delimiter}{latex}{delimiter}", quote=False)


def render_math(latex: str, *, display: bool = False) -> str:
    """渲染单个公式；非数学文本或转换失败时返回带定界符的转义原文。"""
    if not display and not _looks_like_math(latex):
        return _fallback_text(latex, display)
    try:
        return latex_to_mathml(latex, display=display)
    except Exception:
        logger.warning("LaTeX 公式转换失败，保留原文: %r", latex)
        return _fallback_text(latex, display)


def _in_skipped_context(node: NavigableString) -> bool:
    """文本节点是否位于不处理公式的祖先元素内。"""
    for parent in node.parents:
        name = getattr(parent, "name", None)
        if name in _SKIP_TAGS:
            return True
        classes = getattr(parent, "get", lambda *_: None)("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        if any("math" in class_name.lower() for class_name in classes):
            return True
    return False


def _math_nodes(rendered: str) -> list:
    """把 MathML 字符串解析为可插入当前 DOM 的节点。"""
    if rendered.lstrip().startswith("<math"):
        return list(BeautifulSoup(rendered, "html.parser").children)
    # render_math 的回退结果已转义一次，交给 BeautifulSoup 重新转义序列化。
    return [NavigableString(html_lib.unescape(rendered))]


def render_math_in_text(html_fragment: str) -> str:
    """扫描 HTML 文本节点中的 `$...$` / `$$...$$` 并替换为 MathML。"""
    if not html_fragment or "$" not in html_fragment:
        return html_fragment

    soup = BeautifulSoup(html_fragment, "html.parser")
    for node in list(soup.find_all(string=True)):
        if not isinstance(node, NavigableString) or isinstance(node, _NON_TEXT_STRINGS):
            continue
        text = str(node)
        if "$" not in text or _in_skipped_context(node):
            continue
        matches = list(_MATH_SPAN_RE.finditer(text))
        if not matches:
            continue

        new_nodes: list = []
        position = 0
        for match in matches:
            if match.start() > position:
                new_nodes.append(NavigableString(text[position : match.start()]))
            display = match.group("display") is not None
            content = match.group("display") if display else match.group("inline")
            rendered = render_math(content, display=display)
            new_nodes.extend(_math_nodes(rendered))
            position = match.end()
        if position < len(text):
            new_nodes.append(NavigableString(text[position:]))
        node.replace_with(*new_nodes)
    return str(soup)
