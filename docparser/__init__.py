"""vl2doc：文件二进制流转 HTML/Markdown 语义文本。

基于 PaddleOCR 的 OCR/VL 能力与 DocVortex 0.9.0 的原生 Office/PDF 能力。
对外仅暴露 :func:`convert` 一个函数。
"""

from .api import convert

__all__ = ["convert"]
