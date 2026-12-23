"""vl2doc：文件二进制流转 HTML/Markdown 语义文本。

基于 PaddleOCR 官方能力（PaddleOCR-VL 管线与 Office doc2md）；PDF 原生路径可选
使用 DocVortex 0.9.0 的文本/表格原语。对外仅暴露 :func:`convert` 一个函数。
"""

from .api import convert

__all__ = ["convert"]
