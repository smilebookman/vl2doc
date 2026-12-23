"""FastAPI 服务的响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel


class FormatsResponse(BaseModel):
    """支持格式、pdf_mode 与结果格式列表。"""

    formats: list[str]
    pdf_modes: list[str]
    result_formats: list[str]
    max_upload_mb: int
