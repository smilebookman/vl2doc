"""转换 worker 进程池：管理固定数量、独立预热的转换子进程。"""

from __future__ import annotations

import logging
import multiprocessing as mp
from concurrent.futures import Future, ProcessPoolExecutor

from .worker import convert_worker, warm_up_worker

logger = logging.getLogger(__name__)


class ConversionPool:
    """基于 ``spawn`` 的转换进程池；进程数等于服务并发槽位数。"""

    def __init__(self, max_workers: int) -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers <= 0:
            raise ValueError(f"max_workers 必须为正整数，收到 {max_workers!r}")
        self.max_workers = max_workers
        self._executor: ProcessPoolExecutor | None = None
        self._ready = False

    def start(self) -> None:
        """创建进程池并等待每个 worker 完成版面模型预热。"""
        if self._executor is not None or self._ready:
            raise RuntimeError("转换 worker 池已启动")
        executor: ProcessPoolExecutor | None = None
        try:
            executor = ProcessPoolExecutor(
                max_workers=self.max_workers,
                mp_context=mp.get_context("spawn"),
            )
            self._executor = executor
            futures = [executor.submit(warm_up_worker) for _ in range(self.max_workers)]
            for future in futures:
                future.result()
        except Exception as exc:
            logger.exception("转换 worker 池预热失败")
            self._ready = False
            self._executor = None
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    logger.exception("关闭预热失败的转换 worker 池时出错")
            raise RuntimeError(f"转换 worker 池预热失败: {exc}") from exc
        self._ready = True

    def submit(
        self,
        payload: bytes,
        *,
        file_name: str,
        output_format: str,
        max_pages: int | None,
        extract_seals: bool,
        pdf_mode: str,
        keep_images: bool = True,
    ) -> Future[str]:
        """提交一次转换任务；池未就绪时抛出 ``RuntimeError``。"""
        executor = self._executor
        if not self.is_ready() or executor is None:
            raise RuntimeError("转换 worker 池未就绪")
        return executor.submit(
            convert_worker,
            payload,
            file_name=file_name,
            output_format=output_format,
            max_pages=max_pages,
            extract_seals=extract_seals,
            pdf_mode=pdf_mode,
            keep_images=keep_images,
        )

    def mark_failed(self) -> None:
        """标记进程池已损坏，不再接受新任务。"""
        if self._ready:
            logger.warning("转换 worker 池已被标记为不可用")
        self._ready = False

    def is_ready(self) -> bool:
        """返回进程池是否已成功预热且未损坏。"""
        if not self._ready:
            return False
        executor = self._executor
        if executor is None:
            return False
        return not bool(getattr(executor, "_broken", False))

    def shutdown(self) -> None:
        """停止进程池并清理状态；可重复调用。"""
        executor = self._executor
        self._ready = False
        self._executor = None
        if executor is None:
            return
        try:
            executor.shutdown(wait=True, cancel_futures=True)
        except Exception:
            logger.exception("关闭转换 worker 池时出错")
