"""防护服批量派发与逐工单领用配单接口。

统一约定（与通用资源路由一致）：
- 列表返回 ``{items, total, page, size}``；
- 动作接口返回 ``{ok, code, message, data, ...}``，业务冲突以 HTTP 200 +
  ``ok=false`` 表达（可预期的并发冲突/重复提交不是服务器错误）；
- 写接口均支持 ``idempotency_key``（或 ``request_id``）做幂等重放。

注意：本路由必须在 ``resource`` 路由之前注册，避免 ``/api/{module}/{entry_id}``
把 ``/api/ppe/...`` 动态路径抢先匹配。
"""
from __future__ import annotations

import traceback
from typing import Any

from fastapi import APIRouter, Body, Query, Request

from app.ppe_workflow import ppe_workflow

router = APIRouter(prefix="/api/ppe", tags=["防护服领用配单"])


def _call(func_name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """统一兜底：领域内可预期结果已在服务层变成 ok=false；这里只兜意外异常。"""
    try:
        return getattr(ppe_workflow, func_name)(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 任何意外都给前端/验收方一个结构化回执
        traceback.print_exc()
        return {
            "ok": False,
            "code": "ERROR",
            "message": f"防护服配单服务异常：{exc}",
            "data": {},
        }


def batch_dispatch_kwargs(body: dict[str, Any]) -> dict[str, Any]:
    """把批量派发请求体归一为 PpeWorkflow.batch_dispatch 的参数。

    支持两种形态：
    - ``items``：前端多选面板直接给出的逐工单条目（含尺码）；
    - ``work_order_ids`` + ``size_map``：按 disinfect_work 记录 id 简写，
      尺码映射的键可以是字符串或整数。
    """
    items = body.get("items")
    if not isinstance(items, list) and body.get("work_order_ids"):
        from app.store import store

        size_map = body.get("size_map") or {}
        claimant_map = body.get("claimant_map") or {}
        items = []
        for raw_id in body.get("work_order_ids") or []:
            row = store.find("disinfect_work", int(raw_id))
            if row is None:
                continue
            size = (
                size_map.get(str(raw_id))
                or size_map.get(int(raw_id))
                or body.get("default_size")
            )
            claimant = (
                claimant_map.get(str(raw_id))
                if isinstance(claimant_map, dict)
                else None
            ) or row.get("操作人")
            items.append(
                {
                    "work_order_id": row.get("id"),
                    "work_order_code": f"DIS-{row.get('id')}",
                    "title": row.get("消毒对象"),
                    "foreman": body.get("dispatcher") or row.get("操作人"),
                    "claimant": claimant,
                    "vehicle": body.get("vehicle"),
                    "size": size,
                }
            )
    return {
        "items": items,
        "vehicle": body.get("vehicle") or body.get("车号"),
        "dispatcher": body.get("dispatcher") or body.get("领班"),
        "source_module": body.get("source_module") or "disinfect_work",
        "remark": body.get("remark"),
        "idempotency_key": body.get("idempotency_key") or body.get("request_id"),
    }


@router.get("/overview")
def overview() -> dict[str, Any]:
    return ppe_workflow.overview()


@router.get("/audit/invariants")
def audit_invariants() -> dict[str, Any]:
    return ppe_workflow.audit_invariants()


@router.get("/inventory")
def inventory(material: str | None = Query(default=None)) -> list[dict[str, Any]]:
    return ppe_workflow.inventory_list(material)


@router.get("/stock-ledger")
def stock_ledger(material: str | None = Query(default=None), limit: int = Query(default=200, ge=1, le=2000)) -> list[dict[str, Any]]:
    return ppe_workflow.stock_ledger(material, limit=limit)


@router.post("/inventory/adjust")
def adjust_inventory(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "adjust_inventory",
        material=body.get("material") or "防护服",
        size=body.get("size") or body.get("尺码"),
        delta=body.get("delta"),
        set_on_hand=body.get("set_on_hand") if body.get("set_on_hand") is not None else body.get("on_hand"),
        actor=body.get("actor") or body.get("operator"),
        reason=body.get("reason") or body.get("remark"),
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/scenario/load")
def load_scenario() -> dict[str, Any]:
    return _call("load_scenario")


@router.post("/reset")
def reset(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call("reset_all", confirm=bool(body.get("confirm", False)))


@router.get("/work-orders")
def list_work_orders(vehicle: str | None = Query(default=None)) -> list[dict[str, Any]]:
    return ppe_workflow.list_work_orders(vehicle)


@router.post("/work-orders")
def create_work_order(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call("create_work_order", body)


@router.get("/batches")
def list_batches() -> list[dict[str, Any]]:
    return ppe_workflow.list_batches()


@router.post("/batch-dispatch")
def batch_dispatch(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call("batch_dispatch", **batch_dispatch_kwargs(body))


@router.get("/allocations")
def list_allocations(
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=500),
) -> dict[str, Any]:
    # 其余中文过滤字段（配单号/关联工单/车号/尺码/领用人…）透传给领域层。
    reserved = {"keyword", "status", "page", "size"}
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key not in reserved and value.strip()
    }
    return ppe_workflow.list_sheets(
        filters=filters, keyword=keyword, status=status, page=page, size=size
    )


@router.get("/follow-ups")
def list_follow_ups(status: str | None = Query(default=None)) -> list[dict[str, Any]]:
    return ppe_workflow.list_follow_ups(status)


@router.post("/follow-ups/{follow_up_code}/cancel")
def cancel_follow_up(follow_up_code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call("cancel_follow_up", follow_up_code, actor=body.get("actor"))


@router.get("/allocations/{code}")
def get_allocation(code: str) -> dict[str, Any]:
    detail = ppe_workflow.get_sheet_detail(code)
    if detail is None:
        return {"ok": False, "code": "NOT_FOUND", "message": f"领用配单 {code} 不存在", "data": {}}
    return {"ok": True, "code": "OK", "message": "配单详情", "data": detail}


@router.get("/allocations/{code}/events")
def allocation_events(code: str) -> dict[str, Any]:
    detail = ppe_workflow.get_sheet_detail(code)
    if detail is None:
        return {"ok": False, "code": "NOT_FOUND", "message": f"领用配单 {code} 不存在", "data": {}}
    return {"ok": True, "code": "OK", "message": "凭据事件链", "data": {"events": detail["events"], "records": detail["records"]}}


@router.post("/allocations/{code}/outbound")
def outbound(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "outbound",
        code,
        actor=body.get("actor") or body.get("operator") or "应急物资席",
        size=body.get("size") or body.get("actual_size") or body.get("尺码"),
        quantity=body.get("quantity") or body.get("qty"),
        remark=body.get("remark"),
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/allocations/{code}/sign")
def sign(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "sign",
        code,
        signer=body.get("signer") or body.get("claimer") or body.get("领用人") or body.get("签字人"),
        actor=body.get("actor") or body.get("operator"),
        signature=body.get("signature"),
        note=body.get("note") or body.get("remark"),
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/allocations/{code}/unpack")
def unpack(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "unpack",
        code,
        actor=body.get("actor") or body.get("operator") or "领用人",
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/allocations/{code}/return")
def return_suit(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "return_suit",
        code,
        actor=body.get("actor") or body.get("operator") or "应急物资席",
        size=body.get("size") or body.get("return_size") or body.get("actual_size") or body.get("尺码"),
        quantity=body.get("quantity") or body.get("qty"),
        condition=body.get("condition") or body.get("status_note"),
        remark=body.get("remark"),
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/allocations/{code}/change-claimant")
def change_claimant(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "change_claimant",
        code,
        to_claimant=body.get("to_claimant") or body.get("new_claimant") or body.get("new_foreman")
        or body.get("新领班") or body.get("新领用人"),
        from_claimant=body.get("from_claimant") or body.get("old_claimant") or body.get("old_foreman")
        or body.get("原领班"),
        actor=body.get("actor") or body.get("operator"),
        old_signature=body.get("old_signature"),
        new_signature=body.get("new_signature"),
        reason=body.get("reason") or body.get("remark"),
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/allocations/{code}/reclaim")
def reclaim(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "reclaim",
        code,
        size=body.get("size") or body.get("尺码"),
        quantity=body.get("quantity") or body.get("qty"),
        reason=body.get("reason") or body.get("remark"),
        actor=body.get("actor") or body.get("operator") or "领班",
        claimant=body.get("claimant") or body.get("领用人"),
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )


@router.post("/allocations/{code}/reassign")
def reassign(code: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(
        "reassign",
        code,
        target_work_order_code=body.get("target_work_order_code") or body.get("target_wo")
        or body.get("目标工单"),
        target_claimant=body.get("target_claimant") or body.get("target_foreman") or body.get("目标领用人"),
        target_vehicle=body.get("target_vehicle") or body.get("目标车号"),
        reason=body.get("reason") or body.get("remark"),
        actor=body.get("actor") or body.get("operator") or "领班",
        idempotency_key=body.get("idempotency_key") or body.get("request_id"),
    )
