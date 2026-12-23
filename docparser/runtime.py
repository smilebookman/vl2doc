"""运行时设备解析：统一本地 Paddle 模型使用的设备。"""

from __future__ import annotations

import logging
import re
import threading

from .config import load_project_config

logger = logging.getLogger(__name__)
DEVICE_ENV_VAR = "VL2DOC_ENGINE__DEVICE"
_DEFAULT_DEVICE_WARNED = False
_DEFAULT_DEVICE_WARNING_LOCK = threading.Lock()
_GPU_DEVICE_PATTERN = re.compile(r"gpu(?::(\d+(?:,\d+)*))?")


def resolve_device() -> str:
    """解析本地 Paddle 模型设备；未指定时返回 cpu 并每进程提醒一次。"""
    device = load_project_config().engine.device
    if device is None or not device.strip():
        global _DEFAULT_DEVICE_WARNED
        with _DEFAULT_DEVICE_WARNING_LOCK:
            if not _DEFAULT_DEVICE_WARNED:
                logger.warning(
                    "未配置 %s，本地 Paddle 模型将使用 CPU 运行；如需 GPU 可设置 %s=gpu:0",
                    DEVICE_ENV_VAR,
                    DEVICE_ENV_VAR,
                )
                _DEFAULT_DEVICE_WARNED = True
        return "cpu"
    return device.strip()


def ensure_device_available(device: str) -> None:
    """检查显式设备是否可用；不可用时抛错，不静默回退 CPU。"""
    normalized = device.strip().lower()
    if normalized == "cpu":
        return
    match = _GPU_DEVICE_PATTERN.fullmatch(normalized)
    if match is None:
        raise RuntimeError(
            f"不支持的设备 {device!r}（配置 {DEVICE_ENV_VAR}）；仅支持 cpu、gpu、gpu:N 或 gpu:N,M"
        )
    indices = [int(part) for part in match.group(1).split(",")] if match.group(1) else []
    try:
        import paddle

        cuda_available = bool(paddle.device.is_compiled_with_cuda())
        gpu_count = int(paddle.device.cuda.device_count()) if cuda_available else 0
    except Exception as exc:
        raise RuntimeError(
            f"检查设备 {device!r} 可用性失败（配置 {DEVICE_ENV_VAR}）: {exc}"
        ) from exc
    if not cuda_available:
        raise RuntimeError(
            f"显式配置 {DEVICE_ENV_VAR}={device!r}，但当前 Paddle 未编译 CUDA 支持，无法使用 GPU"
        )
    if gpu_count <= 0:
        raise RuntimeError(
            f"显式配置 {DEVICE_ENV_VAR}={device!r}，但未检测到可用 GPU（device_count={gpu_count}）"
        )
    for index in indices:
        if index >= gpu_count:
            raise RuntimeError(
                f"显式配置 {DEVICE_ENV_VAR}={device!r}，但 GPU 索引 {index} "
                f"越界（可用 GPU 数 {gpu_count}）"
            )
