"""消毒灭源页面上的防护服批量派发别名入口。

业务入口在「消毒灭源」页多选工单，因此除了规范的 ``/api/ppe/batch-dispatch``
外，再在消毒模块路径下提供 ``POST /api/disinfect_work/batch-dispatch``，
两者复用同一个领域用例与并发控制。该路径是两段式 POST，与通用资源路由的
``POST /api/{module}``（一段）和 ``POST /api/{module}/{id}/actions``（三段）
都不冲突。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body

from app.routers.ppe import batch_dispatch_kwargs, _call

router = APIRouter(prefix="/api/disinfect_work", tags=["消毒灭源-防护服批量派发"])


@router.post("/batch-dispatch")
def disinfect_batch_dispatch(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call("batch_dispatch", **batch_dispatch_kwargs(body))
