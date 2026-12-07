"""业务路由汇总。

路由注册顺序很重要：
1. ``ppe``（``/api/ppe`` 固定前缀的防护服配单工作流）；
2. ``disinfect_ppe``（消毒灭源页批量派发别名 ``/api/disinfect_work/batch-dispatch``）；
3. ``resource``（通用 ``/api/{module}`` 资源路由，含动态两段/三段路径）。

若 resource 先注册，``/api/ppe/allocations`` 这类两段路径可能被
``/api/{module}/{entry_id}``（entry_id:int）抢匹配并返回 422。
"""
from __future__ import annotations

from app.routers import disinfect_ppe, ppe, resource

ROUTERS = [ppe, disinfect_ppe, resource]
