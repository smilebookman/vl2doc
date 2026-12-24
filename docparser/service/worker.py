"""转换 worker 子进程入口函数。

本模块只包含可由 ``spawn`` 子进程重新导入的顶层函数，不导入 FastAPI
应用模块，也不访问任务目录或持久化状态。
"""

from __future__ import annotations

import logging
import sys

from tqdm import tqdm

from .. import api
from ..converters import pdf_native
from .logging_config import configure_worker_logging

_PROGRESS_LOGGER = logging.getLogger("docparser.progress")
_STAGE_LABELS = {"native": "原生解析", "ocr": "OCR识别"}
_WORKER_LOGGING_CONFIGURED = False


def _stderr_is_tty() -> bool:
    try:
        return bool(sys.stderr.isatty())
    except Exception:
        return False


class _WorkerProgress:
    """将页级进度渲染为终端进度条，非 TTY 时只输出开始和完成摘要。"""

    def __init__(self, file_label: str) -> None:
        self.file_label = file_label
        self._is_tty = _stderr_is_tty()
        self._bar = None
        self._bar_total: int | None = None
        self._start_logged = False
        self._completed = False

    def _description(self, stage: str) -> str:
        return f"[{self.file_label}] {_STAGE_LABELS.get(stage, stage)}"

    def _ensure_bar(self, stage: str, total: int) -> None:
        desc = self._description(stage)
        if self._bar is None or self._bar_total != total:
            if self._bar is not None:
                self._bar.close()
            self._bar = tqdm(
                total=total,
                desc=desc,
                unit="页",
                file=sys.stderr,
                leave=False,
                dynamic_ncols=True,
            )
            self._bar_total = total
            return
        self._bar.set_description(desc)

    def __call__(self, stage: str, done: int | None, total: int | None) -> None:
        if stage == "classifying":
            _PROGRESS_LOGGER.info("[%s] 正在判断 PDF 解析路线", self.file_label)
            return
        if done is None or total is None or total <= 0 or self._completed:
            return

        if self._is_tty and total > 1:
            self._ensure_bar(stage, total)
            if self._bar is not None:
                self._bar.n = min(max(done, 0), total)
                self._bar.refresh()
        elif not self._is_tty and total > 1 and not self._start_logged:
            _PROGRESS_LOGGER.info("[%s] 开始解析（共 %d 页）", self.file_label, total)
            self._start_logged = True

        if done >= total:
            self.close()
            _PROGRESS_LOGGER.info("[%s] 解析完成 %d/%d 页", self.file_label, done, total)
            self._completed = True

    def close(self) -> None:
        if self._bar is not None:
            self._bar.close()
            self._bar = None
            self._bar_total = None


def _ensure_worker_logging() -> None:
    global _WORKER_LOGGING_CONFIGURED
    if not _WORKER_LOGGING_CONFIGURED:
        configure_worker_logging()
        _WORKER_LOGGING_CONFIGURED = True


def warm_up_worker() -> dict[str, str]:
    """在 worker 子进程内加载并常驻版面模型。"""
    _ensure_worker_logging()
    pdf_native.warm_up_layout_model()
    return {"layout_model": "loaded"}


def convert_worker(
    payload: bytes,
    *,
    file_name: str,
    output_format: str,
    max_pages: int | None,
    extract_seals: bool,
    pdf_mode: str,
    keep_images: bool = True,
) -> str:
    """在 worker 子进程内执行一次同步转换并返回结果字符串。"""
    _ensure_worker_logging()
    if output_format not in ("html", "md"):
        raise ValueError(f"output_format 仅支持 'html' 或 'md'，收到 {output_format!r}")

    file_label = file_name or "未命名"
    progress = _WorkerProgress(file_label)
    try:
        bundle = api._render_outputs(
            payload,
            file_name=file_name,
            max_pages=max_pages,
            extract_seals=extract_seals,
            pdf_mode=pdf_mode,
            keep_images=keep_images,
            progress_cb=progress,
        )
    finally:
        progress.close()
    return bundle.markdown if output_format == "md" else bundle.html
