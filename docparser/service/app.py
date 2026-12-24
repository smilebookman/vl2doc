"""FastAPI 应用：同步转换端点、上传校验、鉴权与生命周期管理。"""

import asyncio
import logging
import os
import secrets
from concurrent.futures.process import BrokenProcessPool
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .. import api, engine
from ..config import OcrConfig, ServiceConfig, load_project_config
from ..pdf_classify import validate_pdf
from .pool import ConversionPool
from .schemas import FormatsResponse

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
UPLOAD_CHUNK_SIZE = 1024 * 1024
PDF_MODES = ("auto", "native", "ocr")
SUPPORTED_FORMATS = [
    "pdf",
    "png",
    "jpg",
    "jpeg",
    "webp",
    "gif",
    "bmp",
    "tiff",
    "tif",
    "docx",
    "docm",
    "dotx",
    "doc",
    "xlsx",
    "xlsm",
    "xltx",
    "xltm",
    "xls",
    "xlt",
    "pptx",
    "pptm",
    "potx",
    "ppt",
    "rtf",
    "odt",
    "ods",
    "odp",
    "csv",
    "tsv",
    "txt",
    "text",
    "md",
    "markdown",
    "mdx",
    "html",
    "htm",
    "shtml",
]
_RESULT_MEDIA_TYPES = {"html": "text/html", "md": "text/markdown"}


def create_app() -> FastAPI:
    """创建同步 FastAPI 应用，配置来自 ``pydantic-settings``。"""
    project_config = load_project_config()
    config: ServiceConfig = project_config.service
    ocr_config: OcrConfig = project_config.ocr

    request_semaphore = asyncio.Semaphore(config.max_concurrent_requests)

    def _require_api_key(
        authorization: Annotated[str | None, Header()] = None,
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> None:
        """校验可选 API Key：支持 Authorization Bearer 或 X-API-Key。"""
        expected = config.api_key
        if not expected:
            return
        supplied: list[str] = []
        if x_api_key:
            supplied.append(x_api_key.strip())
        if authorization:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                supplied.append(token.strip())
        expected_bytes = expected.encode("utf-8")
        if not any(
            secrets.compare_digest(item.encode("utf-8"), expected_bytes) for item in supplied
        ):
            raise HTTPException(
                status_code=401,
                detail="缺少或错误的 API Key",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """启动转换 worker 池；不创建数据库、任务目录或后台线程。"""
        pool = ConversionPool(config.max_concurrent_requests)
        try:
            pool.start()
        except Exception as exc:
            logger.exception("转换 worker 池启动失败，服务拒绝启动")
            raise RuntimeError(f"转换 worker 池启动失败: {exc}") from exc
        app.state.conversion_pool = pool
        try:
            yield
        finally:
            pool.shutdown()

    app = FastAPI(title="vl2doc 服务", lifespan=lifespan)
    app.state.config = config
    app.state.ocr_config = ocr_config
    app.state.conversion_pool = None

    @app.middleware("http")
    async def limit_upload_content_length(request: Request, call_next):
        """在 multipart 解析前拒绝明显超限的请求，减少无效大请求进入解析。"""
        if request.url.path == f"{API_PREFIX}/convert":
            raw_length = request.headers.get("content-length")
            if raw_length and raw_length.isdigit():
                multipart_overhead = 1024 * 1024
                if int(raw_length) > config.max_upload_mb * 1024 * 1024 + multipart_overhead:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": f"上传文件超过大小限制（{config.max_upload_mb} MiB）"},
                    )
        return await call_next(request)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        """返回简单上传前端页面。"""
        return FileResponse(_STATIC_DIR / "index.html", media_type="text/html")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """进程存活检查。"""
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        """就绪检查：转换 worker 池已预热且 OCR 服务可发现。"""
        pool = app.state.conversion_pool
        try:
            pool_ready = pool is not None and bool(pool.is_ready())
        except Exception:
            logger.exception("检查转换 worker 池状态失败")
            pool_ready = False
        if not pool_ready:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unavailable",
                    "layout_model": "not_loaded",
                    "ocr": "unknown",
                    "detail": "转换 worker 池未就绪",
                },
            )
        ocr_config = app.state.ocr_config
        server_url = ocr_config.server_url
        ocr_api_key = ocr_config.api_key or ""
        try:
            discover_kwargs = {"api_key": ocr_api_key} if ocr_api_key else {}
            info = engine.discover_server(server_url, timeout=2, **discover_kwargs)
        except Exception as exc:
            logger.warning("readiness 探测 OCR 服务失败: %s", exc)
            info = None
        if info is None:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unavailable",
                    "layout_model": "loaded",
                    "ocr": "unavailable",
                    "detail": "OCR 服务不可用",
                },
            )
        return {"status": "ok", "layout_model": "loaded", "ocr": "ok"}

    @app.get(f"{API_PREFIX}/formats", response_model=FormatsResponse)
    async def formats(
        _auth: Annotated[Any, Depends(_require_api_key)],
    ) -> FormatsResponse:
        """返回支持的输入格式、pdf_mode 与结果格式。"""
        return FormatsResponse(
            formats=list(SUPPORTED_FORMATS),
            pdf_modes=list(PDF_MODES),
            result_formats=["html", "md"],
            max_upload_mb=config.max_upload_mb,
        )

    @app.post(f"{API_PREFIX}/convert")
    async def convert_file(
        _auth: Annotated[Any, Depends(_require_api_key)],
        file: Annotated[UploadFile, File()],
        pdf_mode: Annotated[Literal["auto", "native", "ocr"], Form()] = "auto",
        max_pages: Annotated[int | None, Form()] = None,
        extract_seals: Annotated[bool, Form()] = False,
        keep_images: Annotated[bool, Form()] = True,
        output_format: Annotated[Literal["html", "md"], Query()] = "html",
    ) -> Response:
        """读取上传到内存并同步转换，直接返回 HTML/Markdown 字符串。"""
        file_name = os.path.basename(file.filename or "")
        max_bytes = config.max_upload_mb * 1024 * 1024
        if max_pages is not None and max_pages <= 0:
            raise HTTPException(status_code=422, detail="max_pages 必须为正整数")
        ext = api._ext_of(file_name)
        pool = app.state.conversion_pool
        if pool is None:
            raise HTTPException(status_code=503, detail="转换 worker 池未就绪")
        async with request_semaphore:
            data = bytearray()
            try:
                while True:
                    chunk = await file.read(UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"上传文件超过大小限制（{config.max_upload_mb} MiB）",
                        )
            finally:
                await file.close()
            if not data:
                raise HTTPException(status_code=400, detail="上传文件为空")
            payload = bytes(data)
            del data
            try:
                kind = await run_in_threadpool(api._detect_format, payload, ext)
            except ValueError as exc:
                raise HTTPException(status_code=415, detail=str(exc)) from exc
            if kind == "pdf":
                try:
                    await run_in_threadpool(validate_pdf, payload)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                future = pool.submit(
                    payload,
                    file_name=file_name,
                    output_format=output_format,
                    max_pages=max_pages,
                    extract_seals=extract_seals,
                    pdf_mode=pdf_mode,
                    keep_images=keep_images,
                )
                content = await asyncio.wrap_future(future)
            except BrokenProcessPool as exc:
                pool.mark_failed()
                logger.exception("转换 worker 进程池已损坏")
                raise HTTPException(status_code=503, detail="转换 worker 池不可用") from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                logger.exception("转换失败（运行环境不可用）")
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except Exception as exc:
                logger.exception("转换失败（服务内部错误）")
                raise HTTPException(status_code=500, detail="转换失败，请查看服务日志") from exc
        return Response(content=content, media_type=_RESULT_MEDIA_TYPES[output_format])

    return app


app = create_app()
