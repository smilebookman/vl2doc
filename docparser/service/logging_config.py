"""服务控制台日志配置与设备提示。

只由 ``python -m docparser.service`` 及其 worker 子进程调用；库调用
``docparser.convert()`` 不修改全局 logging / warnings 状态。
"""

from __future__ import annotations

import logging
import os
import sys
import warnings

from ..config import ProjectConfig, load_project_config
from ..runtime import DEVICE_ENV_VAR, resolve_device

logger = logging.getLogger("docparser.service")

_HANDLER_ATTR = "_vl2doc_service_handler"
_PADDLEX_FILTER_ATTR = "_vl2doc_paddlex_filter"
_DEVICE_FILTER_ATTR = "_vl2doc_suppress_device_warning"
_IGNORED_WARNING_PATTERNS = (
    r"No ccache found\. Please be aware that recompiling all source files may be required\..*",
    r".*does not support `min_pixels`\.",
    r".*does not support `max_pixels`\.",
)
_PROGRESS_LOGGER_NAME = "docparser.progress"


class _PaddleXInfoFilter(logging.Filter):
    """保留 PaddleX 的模型创建提示，压掉其余 INFO 噪声。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        return record.getMessage().startswith("Creating model:")


class _SuppressDefaultDeviceWarning(logging.Filter):
    """worker 进程不再重复父进程已输出的默认 CPU 提醒。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "docparser.runtime":
            return True
        return "未配置 VL2DOC_ENGINE__DEVICE" not in record.getMessage()


def _remove_marked_handlers(root: logging.Logger) -> None:
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_ATTR, False):
            root.removeHandler(handler)


def _install_warning_filters() -> None:
    for pattern in _IGNORED_WARNING_PATTERNS:
        warnings.filterwarnings("ignore", message=pattern, category=UserWarning)


def _remove_warning_filters() -> None:
    """移除本模块安装的 warnings filter，保留用户/测试自己的过滤规则。"""
    patterns = set(_IGNORED_WARNING_PATTERNS)
    warnings.filters[:] = [
        item
        for item in warnings.filters
        if not (
            item[0] == "ignore"
            and item[2] is UserWarning
            and hasattr(item[1], "pattern")
            and item[1].pattern in patterns
        )
    ]


def _configure_paddlex_logger(verbose: bool) -> None:
    paddlex_logger = logging.getLogger("paddlex")
    paddlex_logger.setLevel(logging.INFO)
    for filter_ in list(paddlex_logger.filters):
        if getattr(filter_, _PADDLEX_FILTER_ATTR, False):
            paddlex_logger.removeFilter(filter_)
    if not verbose:
        noise_filter = _PaddleXInfoFilter()
        setattr(noise_filter, _PADDLEX_FILTER_ATTR, True)
        paddlex_logger.addFilter(noise_filter)

    for name in ("paddleocr", "paddle"):
        logging.getLogger(name).setLevel(logging.INFO if verbose else logging.ERROR)


def _configure_runtime_warning_filter(suppress: bool) -> None:
    runtime_logger = logging.getLogger("docparser.runtime")
    for filter_ in list(runtime_logger.filters):
        if getattr(filter_, _DEVICE_FILTER_ATTR, False):
            runtime_logger.removeFilter(filter_)
    if suppress:
        device_filter = _SuppressDefaultDeviceWarning()
        setattr(device_filter, _DEVICE_FILTER_ATTR, True)
        runtime_logger.addFilter(device_filter)


def configure_service_logging(
    *,
    verbose: bool = False,
    suppress_device_warning: bool = False,
) -> None:
    """配置服务/worker 的控制台日志、第三方噪声过滤和 Paddle glog 级别。

    重复调用是幂等的：会替换本模块安装的 handler 和 filter，不会叠加。
    """
    root = logging.getLogger()
    _remove_marked_handlers(root)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    handler.setLevel(logging.DEBUG)
    setattr(handler, _HANDLER_ATTR, True)
    root.addHandler(handler)
    root.setLevel(logging.INFO if verbose else logging.WARNING)

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.setLevel(logging.INFO)
        uvicorn_logger.propagate = True

    # 项目服务提示与逐页进度固定为 INFO，即使默认根级别是 WARNING 也保留。
    logging.getLogger("docparser.service").setLevel(logging.INFO)
    logging.getLogger(_PROGRESS_LOGGER_NAME).setLevel(logging.INFO)

    _configure_paddlex_logger(verbose)

    if verbose:
        _remove_warning_filters()
    else:
        _remove_warning_filters()
        _install_warning_filters()
        os.environ.setdefault("GLOG_minloglevel", "2")
        os.environ.setdefault("FLAGS_minloglevel", "2")

    _configure_runtime_warning_filter(suppress_device_warning)


def configure_worker_logging() -> None:
    """worker 子进程的日志入口：读取项目 verbose 设置，并抑制重复设备提醒。"""
    project = load_project_config()
    configure_service_logging(
        verbose=project.service.verbose_logs,
        suppress_device_warning=True,
    )


def log_service_device(project: ProjectConfig) -> None:
    """主进程启动时输出唯一一条本地模型设备提示。"""
    raw = project.engine.device
    if raw is None or not str(raw).strip():
        resolve_device()
        return
    device = str(raw).strip()
    if device.lower() == "cpu":
        logger.info("本地模型设备：CPU（%s=cpu）", DEVICE_ENV_VAR)
    else:
        logger.info("本地模型设备：GPU %s（%s=%s）", device, DEVICE_ENV_VAR, device)
