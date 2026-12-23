"""官方 PaddleOCR-VL 管线薄封装：懒加载单例、模型发现、predict/restructure 与提示识别。

运行配置统一通过 ``pydantic-settings`` 读取根目录 ``.env`` / ``.env.local``：

- ``VL2DOC_OCR__*`` 提供服务地址、模型、后端、管线版本、并发和 API Key；
- ``VL2DOC_ENGINE__*`` 提供文档级后处理与跨页表格合并开关。

库不修改进程的代理环境变量；如本机启用代理，请自行配置 ``NO_PROXY``/``no_proxy``。
"""

from __future__ import annotations

import importlib
import logging
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit, urlunsplit

import requests

from docparser.postprocess.table_merge import merge_tables_across_pages

from .config import load_project_config
from .runtime import DEVICE_ENV_VAR, resolve_device

logger = logging.getLogger(__name__)

_SEAL_PATH_MARKER = "img_in_seal_box"
_VL_PIPELINE_MODULE = "paddlex.inference.pipelines.paddleocr_vl.pipeline"
_ORIGINAL_TABLE_MERGE_ATTR = "_vl2doc_original_merge_tables_across_pages"
_RESTRUCTURE_PIPELINE_NAMES = {
    "v1": "PaddleOCR-VL",
    "v1.5": "PaddleOCR-VL-1.5",
    "v1.6": "PaddleOCR-VL-1.6",
    "v1.8": "PaddleOCR-VL-1.8",
}


@dataclass(frozen=True)
class ServerInfo:
    """OCR 服务发现结果。"""

    openai_base_url: str
    model_name: str


def _parse_server_parts(server_url: str) -> SplitResult:
    if not isinstance(server_url, str):
        raise ValueError(f"无效的 OCR 服务地址: {server_url!r}")
    raw = server_url.strip()
    if not raw:
        raise ValueError("OCR 服务地址不能为空")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"无效的 OCR 服务地址: {server_url!r}")
    return parts


def normalize_server_url(server_url: str) -> str:
    """把 OpenAI 兼容地址规范化为 OpenAI base（同源路径以 ``/v1`` 结尾）。

    丢弃 query/fragment；已知后缀 ``/v1/models``、``/v1`` 归一到 ``/v1``；
    其余路径（含自定义前缀）追加 ``/v1``。无效地址抛 ``ValueError``。
    """
    parts = _parse_server_parts(server_url)
    path = parts.path.rstrip("/")
    if path.endswith("/v1/models"):
        path = path[: -len("/v1/models")] + "/v1"
    elif path.endswith("/v1"):
        pass
    else:
        path = f"{path}/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _get_json(url: str, *, timeout: float, api_key: str | None = None) -> Any:
    if api_key:
        response = requests.get(
            url,
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    else:
        response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    return response.json()


def _openai_model_ids(payload: Any) -> list[str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    ids: list[str] = []
    for entry in data:
        model_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(model_id, str) and model_id.strip():
            ids.append(model_id.strip())
    return ids


def _pick_preferred_name(names: Sequence[str]) -> str | None:
    if not names:
        return None
    for name in names:
        if "paddleocr" in name.lower():
            return name
    return names[0]


def discover_server(
    server_url: str,
    *,
    timeout: float = 3.0,
    api_key: str | None = None,
) -> ServerInfo:
    """发现 OCR 服务的 OpenAI base 与可用模型。

    只请求 ``{base}/models``（OpenAI 格式，id 含 ``paddleocr`` 者优先）。
    """
    base = normalize_server_url(server_url)
    try:
        payload = _get_json(f"{base}/models", timeout=timeout, api_key=api_key)
    except Exception as exc:
        raise RuntimeError(
            f"OCR 服务不可用（{server_url}，OpenAI base {base}）: "
            f"OpenAI 接口 {base}/models 请求失败: {exc}"
        ) from exc
    model_id = _pick_preferred_name(_openai_model_ids(payload))
    if not model_id:
        raise RuntimeError(
            f"OCR 服务不可用或无可用模型（{server_url}，OpenAI base {base}）: "
            f"OpenAI 接口 {base}/models 未返回可用模型 id"
        )
    return ServerInfo(openai_base_url=base, model_name=model_id)


def resolve_model_name(
    server_url: str,
    *,
    timeout: float = 3.0,
    api_key: str | None = None,
) -> str:
    """解析 OCR 模型 id（等价于 ``discover_server(...).model_name``）。"""
    return discover_server(server_url, timeout=timeout, api_key=api_key).model_name


def _patch_tokenize_figure_module(module: Any) -> None:
    """把官方 tokenize_figure_of_table 替换为不涂盖 seal 区域的版本（幂等）。

    官方会在表格送 Table Recognition 前把表格内 figure/seal 区域涂成 [F…] token，
    导致印章遮挡的正文看不到；覆盖后仅 seal 区域不涂盖，模型直接读取原图。
    """
    original = getattr(module, "tokenize_figure_of_table", None)
    if original is None or getattr(original, "_vl2doc_keep_seals", False):
        return

    def tokenize_figure_of_table_keep_seals(
        table_block_img: Any, table_box: Any, figures: list[Any], crop_matrix: Any = None
    ) -> Any:
        visible = [
            figure for figure in figures if _SEAL_PATH_MARKER not in str(figure.get("path", ""))
        ]
        return original(table_block_img, table_box, visible, crop_matrix=crop_matrix)

    tokenize_figure_of_table_keep_seals._vl2doc_keep_seals = True
    module.tokenize_figure_of_table = tokenize_figure_of_table_keep_seals


def _install_table_tokenize_override() -> None:
    """运行时覆盖官方 PaddleOCR-VL 管线模块的表格图块 tokenize（不改 site-packages 文件）。"""
    try:
        vl_pipeline = importlib.import_module(_VL_PIPELINE_MODULE)
    except Exception as exc:
        logger.warning("无法加载官方 PaddleOCR-VL 管线模块，跳过表格 tokenize 覆盖: %s", exc)
        return
    _patch_tokenize_figure_module(vl_pipeline)


def _patch_table_merge_module(module: Any) -> None:
    """把官方 merge_tables_across_pages 替换为本项目实现（幂等，保留原函数引用）。"""

    original = getattr(module, "merge_tables_across_pages", None)
    if original is None or getattr(original, "_vl2doc_table_merge", False):
        return
    try:
        setattr(module, _ORIGINAL_TABLE_MERGE_ATTR, original)
        module.merge_tables_across_pages = merge_tables_across_pages
    except Exception as exc:
        logger.warning("覆盖跨页表格合并函数失败: %s", exc)


def _install_table_merge_override(enabled: bool = True) -> None:
    """运行时覆盖官方 PaddleOCR-VL 管线模块的跨页表格合并（不改 site-packages 文件）。"""
    if not enabled:
        return
    try:
        vl_pipeline = importlib.import_module(_VL_PIPELINE_MODULE)
    except Exception as exc:
        logger.warning("无法加载官方 PaddleOCR-VL 管线模块，跳过跨页表格合并覆盖: %s", exc)
        return
    _patch_table_merge_module(vl_pipeline)


def _restore_official_table_merge(enabled: bool = True) -> bool:
    """恢复官方 merge_tables_across_pages；当前未启用本项目覆盖时返回 False。"""
    if not enabled:
        return False
    try:
        vl_pipeline = importlib.import_module(_VL_PIPELINE_MODULE)
    except Exception as exc:
        logger.warning("无法加载官方 PaddleOCR-VL 管线模块，无法回退官方合并: %s", exc)
        return False
    current = getattr(vl_pipeline, "merge_tables_across_pages", None)
    if not getattr(current, "_vl2doc_table_merge", False):
        return False
    original = getattr(vl_pipeline, _ORIGINAL_TABLE_MERGE_ATTR, None)
    if original is None:
        logger.warning("未找到官方跨页表格合并原始函数，无法回退官方合并")
        return False
    try:
        vl_pipeline.merge_tables_across_pages = original
    except Exception as exc:
        logger.warning("恢复官方跨页表格合并函数失败: %s", exc)
        return False
    return True


def _create_pipeline(
    pipeline_version: str,
    server_url: str,
    api_model_name: str,
    backend: str,
    *,
    device: str,
    layout_model: Any,
    max_concurrency: int | None = None,
    api_key: str | None = None,
    table_merge: bool = True,
) -> Any:
    """延迟导入 paddleocr 并创建官方 PaddleOCRVL 管线。

    创建前安装表格 seal 区域 tokenize 覆盖与跨页表格合并覆盖（均运行时替换符号）。

    ``vl_rec_max_concurrency`` 与 ``vl_rec_api_key`` 仅在非 None/非空时传入。
    """
    _install_table_tokenize_override()
    _install_table_merge_override(table_merge)
    from paddleocr import PaddleOCRVL

    options: dict[str, Any] = {
        "pipeline_version": pipeline_version,
        "vl_rec_backend": backend,
        "vl_rec_server_url": server_url,
        "vl_rec_api_model_name": api_model_name,
        "device": device,
        "use_layout_detection": False,
    }
    if max_concurrency is not None:
        options["vl_rec_max_concurrency"] = max_concurrency
    if api_key:
        options["vl_rec_api_key"] = api_key
    pipeline = PaddleOCRVL(**options)
    _bind_shared_layout_model(pipeline, layout_model)
    return pipeline


def _pipeline_config_name(pipeline_version: str) -> str:
    """把配置的管线版本映射为官方 pipeline config 名称。"""
    name = _RESTRUCTURE_PIPELINE_NAMES.get(pipeline_version)
    if name is None:
        supported = "、".join(sorted(_RESTRUCTURE_PIPELINE_NAMES))
        raise ValueError(
            f"不支持的 PaddleOCR-VL 管线版本: {pipeline_version!r}（可选: {supported}）"
        )
    return name


def _create_restructure_pipeline(pipeline_version: str) -> Any:
    """创建不含预测器的无模型 PaddleOCR-VL 多页重组管线。"""
    from paddlex.inference import load_pipeline_config
    from paddlex.inference.pipelines.paddleocr_vl.pipeline import _PaddleOCRVLPipeline

    config = load_pipeline_config(_pipeline_config_name(pipeline_version))
    return _PaddleOCRVLPipeline(config, initial_predictor=False)


def _layout_model_targets(paddlex_pipeline: Any) -> list[Any]:
    """解析实际执行预测的管线目标（解包 AutoParallel 外层包装器）。"""
    targets: list[Any] = []
    if getattr(paddlex_pipeline, "_multi_device_inference", False):
        targets.extend(getattr(paddlex_pipeline, "_pipelines", ()) or ())
    inner = getattr(paddlex_pipeline, "_pipeline", None)
    if inner is not None:
        targets.append(inner)
    if not targets:
        targets = [paddlex_pipeline]
    return targets


def _bind_shared_layout_model(pipeline: Any, layout_model: Any) -> None:
    """把已预热的共享版面模型绑定到 PaddleOCR-VL 管线并启用布局检测。

    ``pdf_native.warm_up_layout_model()`` 返回 PaddleOCR ``LayoutDetection`` wrapper，
    而 PaddleX 管线要求可调用且带 ``batch_sampler`` 的底层 predictor，因此这里解包
    ``paddlex_predictor``；测试替身没有该属性时回退到对象本身。
    ``paddlex_pipeline`` 可能是 AutoParallel 外层包装器，真正执行预测的是内部
    ``_pipeline``（多设备模式下为 ``_pipelines`` 中的每个管线），需要逐个绑定。
    PaddleOCR-VL wrapper 的私有 ``_params`` 同步仅在此处适配，避免其余代码依赖该私有接口。
    """
    predictor = getattr(layout_model, "paddlex_predictor", layout_model)
    paddlex_pipeline = pipeline.paddlex_pipeline
    targets = _layout_model_targets(paddlex_pipeline)
    for target in targets:
        target.layout_det_model = predictor
        target.use_layout_detection = True
    # 外层也同步，兼容直接读取外层属性的代码与旧测试
    if paddlex_pipeline not in targets:
        paddlex_pipeline.layout_det_model = predictor
        paddlex_pipeline.use_layout_detection = True
    params = getattr(pipeline, "_params", None)
    if isinstance(params, dict):
        params["use_layout_detection"] = True
    elif params is not None:
        try:
            params.use_layout_detection = True
        except (AttributeError, TypeError):
            logger.debug("无法同步 PaddleOCR-VL wrapper 的 use_layout_detection 参数")


class Engine:
    """官方 PaddleOCR-VL 管线的懒加载封装，predict/restructure 调用串行化。"""

    def __init__(self) -> None:
        project = load_project_config()
        ocr = project.ocr
        self._server_url = normalize_server_url(ocr.server_url)
        self._api_model_name = ocr.model_name
        self._pipeline_version = ocr.pipeline_version
        self._backend = ocr.backend
        self._max_concurrency = ocr.max_concurrency
        self._api_key = (ocr.api_key or "").strip() or None
        self._use_doc_postprocess = project.engine.use_doc_postprocess
        self._table_merge = project.engine.table_merge
        self._pipeline: Any = None
        self._restructure_pipeline: Any = None
        self._lock = threading.RLock()

    def _resolve_target(self) -> str:
        """返回模型名；调用方需持有锁。"""
        auth = {"api_key": self._api_key} if self._api_key else {}
        if self._api_model_name:
            return self._api_model_name
        return discover_server(self._server_url, **auth).model_name

    def _ensure_pipeline(self) -> Any:
        """按需初始化管线（模型名缺省时自动发现）。调用方需持有锁；失败统一抛 RuntimeError。"""
        if self._pipeline is not None:
            return self._pipeline
        device: str | None = None
        try:
            from .converters import pdf_native

            device = resolve_device()
            layout_model = pdf_native.warm_up_layout_model()
        except ValueError:
            raise
        except Exception as exc:
            raise RuntimeError(
                "无法初始化 PaddleOCR-VL 管线"
                f"（服务 {self._server_url}，后端 {self._backend}，"
                f"设备 {device or '未知'}，配置 {DEVICE_ENV_VAR}）: {exc}"
            ) from exc
        try:
            model_name = self._resolve_target()
        except ValueError:
            raise
        except Exception as exc:
            raise RuntimeError(
                "无法初始化 PaddleOCR-VL 管线"
                f"（服务 {self._server_url}，后端 {self._backend}）: {exc}"
            ) from exc
        try:
            logger.info(
                "初始化 PaddleOCR-VL 管线（服务 %s，模型 %s，并发 %s，设备 %s）",
                self._server_url,
                model_name,
                self._max_concurrency,
                device,
            )
            self._pipeline = _create_pipeline(
                self._pipeline_version,
                self._server_url,
                model_name,
                self._backend,
                device=device,
                layout_model=layout_model,
                max_concurrency=self._max_concurrency,
                api_key=self._api_key,
                table_merge=self._table_merge,
            )
        except Exception as exc:
            raise RuntimeError(
                "无法初始化 PaddleOCR-VL 管线"
                f"（服务 {self._server_url}，后端 {self._backend}，"
                f"设备 {device}，配置 {DEVICE_ENV_VAR}）: {exc}"
            ) from exc
        return self._pipeline

    def _ensure_restructure_pipeline(self) -> Any:
        """创建无模型多页重组管线。调用方需持有锁；失败统一抛 RuntimeError。"""
        if self._restructure_pipeline is not None:
            return self._restructure_pipeline
        try:
            logger.info(
                "初始化无模型 PaddleOCR-VL 多页重组管线（配置版本 %s）",
                self._pipeline_version,
            )
            # 与 _create_pipeline 一致：无模型路径也先安装项目跨页表格合并覆盖。
            _install_table_merge_override(self._table_merge)
            self._restructure_pipeline = _create_restructure_pipeline(self._pipeline_version)
        except Exception as exc:
            raise RuntimeError(
                f"无法初始化 PaddleOCR-VL 多页重组管线（配置版本 {self._pipeline_version}）: {exc}"
            ) from exc
        return self._restructure_pipeline

    def recognize(self, path: str | Path) -> list[Any]:
        """对图片或 PDF 执行官方管线识别，返回逐页官方结果对象。"""
        with self._lock:
            pipeline = self._ensure_pipeline()
            try:
                return list(pipeline.predict(str(path), use_layout_detection=True))
            except Exception as exc:
                raise RuntimeError(
                    f"PaddleOCR-VL 推理失败（服务 {self._server_url}）: {exc}"
                ) from exc

    def recognize_iter(self, path: str | Path) -> Iterator[Any]:
        """逐页流式产出官方管线结果，供服务进度日志使用。"""
        with self._lock:
            pipeline = self._ensure_pipeline()
            try:
                yield from pipeline.predict_iter(str(path), use_layout_detection=True)
            except Exception as exc:
                raise RuntimeError(
                    f"PaddleOCR-VL 推理失败（服务 {self._server_url}）: {exc}"
                ) from exc

    def recognize_prompt(self, image: Any, prompt_label: str) -> str:
        """按提示标签（如 table/formula/ocr）识别单张裁剪图，返回官方结果 content。

        接受 ``PIL.Image`` 或 numpy 数组；PIL 图像先转 RGB 再转 BGR ndarray。
        """
        if hasattr(image, "convert") and hasattr(image, "mode"):
            import numpy as np

            image = np.asarray(image.convert("RGB"))[:, :, ::-1]
        with self._lock:
            pipeline = self._ensure_pipeline()
            try:
                results = list(
                    pipeline.predict(image, use_layout_detection=False, prompt_label=prompt_label)
                )
            except Exception as exc:
                raise RuntimeError(f"VLM 提示识别失败（服务 {self._server_url}）: {exc}") from exc
        if not results or results[0] is None:
            raise RuntimeError("VLM 提示识别未返回结果")
        first = results[0]
        if isinstance(first, dict):
            parsing_res_list = first.get("parsing_res_list")
        else:
            parsing_res_list = getattr(first, "parsing_res_list", None)
        if not parsing_res_list:
            raise RuntimeError("VLM 提示识别未返回结果")
        item = parsing_res_list[0]
        content = item.get("content") if isinstance(item, dict) else getattr(item, "content", None)
        return content if isinstance(content, str) else ""

    def restructure(self, pages: Sequence[Any]) -> list[Any]:
        """官方多页重组：跨页表合并、标题分级、多页拼接。"""
        with self._lock:
            pipeline = (
                self._pipeline.paddlex_pipeline
                if self._pipeline is not None
                else self._ensure_restructure_pipeline()
            )
            try:
                restructured = pipeline.restructure_pages(
                    list(pages),
                    merge_tables=True,
                    relevel_titles=True,
                    concatenate_pages=True,
                    use_doc_postprocess=self._use_doc_postprocess,
                )
                return list(restructured)
            except Exception as exc:
                if not _restore_official_table_merge(self._table_merge):
                    raise RuntimeError(f"PaddleOCR-VL 多页重组失败: {exc}") from exc
                logger.warning("跨页表格合并覆盖执行失败，回退官方合并重试一次: %s", exc)
                try:
                    restructured = pipeline.restructure_pages(
                        list(pages),
                        merge_tables=True,
                        relevel_titles=True,
                        concatenate_pages=True,
                        use_doc_postprocess=self._use_doc_postprocess,
                    )
                    return list(restructured)
                except Exception as retry_exc:
                    logger.warning("回退官方合并后多页重组仍失败: %s", retry_exc)
                    raise RuntimeError(f"PaddleOCR-VL 多页重组失败: {retry_exc}") from retry_exc


_ENGINE: Engine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> Engine:
    """进程级单例 Engine。"""
    global _ENGINE
    if _ENGINE is None:
        with _ENGINE_LOCK:
            if _ENGINE is None:
                _ENGINE = Engine()
    return _ENGINE
