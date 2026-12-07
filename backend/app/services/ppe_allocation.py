"""防护服领用配单的通用资源模块适配。

让配单数据同时挂到统一资源接口 ``/api/ppe_allocation`` 下：
- 列表/详情/登记走 :class:`PpeWorkflow` 的配单聚合；
- 通用动作按钮（签领、出库登记、归还登记、拆包登记、续领、改派）
  分派到同一套带并发控制的领域用例，不另写业务判断。

复杂的批量派发与并发交接使用 ``/api/ppe/*`` 专用接口和专用工作台页面。
"""
from __future__ import annotations

from typing import Any

from app.ppe_workflow import SHEET_STATUSES, ppe_workflow
from app.services.base import BaseModuleService


class PpeAllocationService(BaseModuleService):
    MODULE = "ppe_allocation"
    ENTITY = "防护服领用配单"
    LIST_FIELDS = [
        "配单号",
        "关联工单",
        "车号",
        "防护服尺码",
        "数量",
        "派发领班",
        "当前领用人",
        "状态",
        "出库凭据",
        "有效签领数",
        "已归还数量",
        "已拆包",
    ]
    REQUIRED_FIELDS = ["关联工单", "防护服尺码"]
    STATUS_ORDER = SHEET_STATUSES
    ACTION_RULES: dict[str, str] = {}

    # 通用动作名 → 工作流方法与参数构造
    ACTION_ALIASES = {
        "出库登记": "outbound",
        "签领": "sign",
        "领用签字": "sign",
        "拆包登记": "unpack",
        "拆包": "unpack",
        "归还登记": "return_suit",
        "归还": "return_suit",
        "领班变更交接": "change_claimant",
        "换领用人": "change_claimant",
        "续领": "reclaim",
        "改派": "reassign",
    }

    @staticmethod
    def _to_row(sheet: dict[str, Any]) -> dict[str, Any]:
        status = sheet.get("status") or "已派发"
        return {
            "id": int(sheet["id"]),
            "配单号": sheet.get("code"),
            "关联工单": sheet.get("work_order_code"),
            "车号": sheet.get("vehicle") or "—",
            "物资": sheet.get("material") or "防护服",
            "防护服尺码": sheet.get("size"),
            "数量": sheet.get("quantity"),
            "派发领班": sheet.get("dispatch_foreman") or "—",
            "当前领用人": sheet.get("current_claimant") or "—",
            "状态": status,
            "出库凭据": (sheet.get("outbound_record") or {}).get("code") or "未出库",
            "有效签领数": sheet.get("effective_claim_count", 0),
            "已归还数量": sheet.get("returned_qty", 0),
            "已拆包": "是" if sheet.get("unpacked") else "否",
            "pending": status in ("已派发", "已出库", "缺货待补", "部分归还"),
            "abnormal": status == "缺货待补",
            # 保留原始聚合，便于前端/验收方直接取用
            "allocation_code": sheet.get("code"),
            "follow_up_code": sheet.get("follow_up_code"),
        }

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        result = ppe_workflow.list_sheets(
            filters=filters, keyword=keyword, status=status, page=page, size=size
        )
        return [self._to_row(item) for item in result["items"]], result["total"]

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        sheet = ppe_workflow.get_sheet_row_by_id(entry_id)
        return self._to_row(sheet) if sheet else None

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 批量派发兼容入口：values 里带 items / work_order_ids 时走批量用例。
        if isinstance(values.get("items"), list) or values.get("work_order_ids"):
            items = values.get("items")
            if not isinstance(items, list) and values.get("work_order_ids"):
                from app.store import store

                size_map = values.get("size_map") or {}
                items = []
                for raw_id in values.get("work_order_ids") or []:
                    row = store.find("disinfect_work", int(raw_id))
                    if row is None:
                        continue
                    size = (
                        size_map.get(str(raw_id))
                        or size_map.get(int(raw_id))
                        or values.get("default_size")
                    )
                    items.append(
                        {
                            "work_order_id": row.get("id"),
                            "work_order_code": f"DIS-{row.get('id')}",
                            "title": row.get("消毒对象"),
                            "foreman": values.get("dispatcher") or row.get("操作人"),
                            "claimant": row.get("操作人"),
                            "vehicle": values.get("vehicle") or values.get("车号"),
                            "size": size,
                        }
                    )
            result = ppe_workflow.batch_dispatch(
                items=items,
                vehicle=values.get("vehicle") or values.get("车号"),
                dispatcher=values.get("dispatcher") or values.get("领班"),
                source_module=values.get("source_module") or "disinfect_work",
                remark=values.get("remark"),
                idempotency_key=values.get("idempotency_key"),
            )
            if not result["ok"]:
                return None, [result["message"]]
            allocations = result["data"].get("allocations", [])
            if not allocations:
                return None, ["批量派发未生成配单"]
            return self._to_row(allocations[0]), []

        missing = [
            field
            for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or values.get({"关联工单": "work_order_code", "防护服尺码": "size"}[field]) or "").strip()
        ]
        if missing:
            return None, missing

        wo_code = str(values.get("关联工单") or values.get("work_order_code")).strip()
        size = str(values.get("防护服尺码") or values.get("size")).strip()
        result = ppe_workflow.batch_dispatch(
            items=[
                {
                    "work_order_code": wo_code,
                    "vehicle": values.get("车号") or values.get("vehicle"),
                    "title": values.get("工单名称") or values.get("备注说明"),
                    "foreman": values.get("派发领班") or values.get("领班"),
                    "claimant": values.get("当前领用人") or values.get("领用人"),
                    "size": size,
                    "quantity": values.get("数量") or 1,
                }
            ],
            vehicle=values.get("车号") or values.get("vehicle"),
            dispatcher=values.get("派发领班") or values.get("领班"),
            remark=values.get("备注说明"),
        )
        if not result["ok"]:
            return None, [result["message"]]
        return self._to_row(result["data"]["allocations"][0]), []

    def run_action(
        self, entry_id: int, action: str, remark: str | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        sheet = ppe_workflow.get_sheet_row_by_id(entry_id)
        if sheet is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        method_name = self.ACTION_ALIASES.get(action.strip())
        if method_name is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        code = sheet["code"]
        current = sheet.get("current_claimant") or "领用人"
        if method_name == "outbound":
            result = ppe_workflow.outbound(code, actor="应急物资席", remark=remark)
        elif method_name == "sign":
            result = ppe_workflow.sign(code, signer=current, actor=current, note=remark)
        elif method_name == "unpack":
            result = ppe_workflow.unpack(code, actor=current)
        elif method_name == "return_suit":
            result = ppe_workflow.return_suit(
                code, actor="应急物资席", size=sheet.get("size"), remark=remark
            )
        elif method_name == "change_claimant":
            # 通用按钮没有表单上下文：以当前领用人为原方，新方取备注或“接班领班”。
            result = ppe_workflow.change_claimant(
                code,
                to_claimant=(remark or "接班领班").strip(),
                from_claimant=current,
                actor="工作台",
                reason=remark or "工作台发起领班变更交接",
            )
        elif method_name == "reclaim":
            result = ppe_workflow.reclaim(code, reason=remark, actor=current, claimant=current)
        elif method_name == "reassign":
            result = ppe_workflow.reassign(
                code, target_claimant=remark or None, actor=current, reason=remark
            )
        else:  # pragma: no cover
            return None, f"动作「{action}」未实现"

        if not result.get("ok"):
            return None, result.get("message", f"动作「{action}」被拦截")
        fresh = ppe_workflow.get_sheet_row_by_id(entry_id)
        return self._to_row(fresh) if fresh else None, result["message"]
