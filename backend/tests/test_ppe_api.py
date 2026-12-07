"""HTTP 层验收：路由注册顺序、统一回执契约、批量派发与全流程、通用模块适配。

依赖 conftest 把 WORKBENCH_DB 指到临时库；每个用例前调用 /api/ppe/reset
清空防护服工作流表（不影响 18 个通用模块的种子数据）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        resp = c.post("/api/ppe/reset", json={"confirm": True})
        assert resp.status_code == 200 and resp.json()["ok"]
        yield c


def test_health_and_ppe_router_takes_precedence_over_dynamic_route(client: TestClient):
    health = client.get("/api/health")
    assert health.status_code == 200 and health.json()["ok"] is True
    # 若 ppe 路由注册在 resource 之后，/api/ppe/allocations 会被
    # /api/{module}/{entry_id}（entry_id:int）抢匹配并返回 422。
    resp = client.get("/api/ppe/allocations")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"items", "total", "page", "size"}


def test_http_canonical_jia_yi_bing_flow_and_duplicate_submission(client: TestClient):
    # 库存 M2 L1。
    assert client.post("/api/ppe/inventory/adjust",
                      json={"size": "M", "set_on_hand": 2}).json()["ok"]
    assert client.post("/api/ppe/inventory/adjust",
                      json={"size": "L", "set_on_hand": 1}).json()["ok"]

    # 领班在消毒灭源页多选三单批量派发（HTTP 契约与前端 PpeDispatchPanel 一致）。
    dispatch = client.post("/api/ppe/batch-dispatch", json={
        "vehicle": "同车三组·应急消杀车07",
        "dispatcher": "周领班",
        "items": [
            {"work_order_code": "DW-JIA-01", "foreman": "甲", "claimant": "甲", "size": "M"},
            {"work_order_code": "DW-YI-02", "foreman": "乙-老领班", "claimant": "乙-老领班", "size": "L"},
            {"work_order_code": "DW-BING-03", "foreman": "丙", "claimant": "丙", "size": "M"},
        ],
    }).json()
    assert dispatch["ok"], dispatch["message"]
    sheets = dispatch["data"]["allocations"]
    by_wo = {s["work_order_code"]: s["code"] for s in sheets}
    code_a, code_b, code_c = (by_wo["DW-JIA-01"], by_wo["DW-YI-02"], by_wo["DW-BING-03"])

    # 应急物资席逐单出库，核验尺码与关联工单。
    for code, size in ((code_a, "M"), (code_b, "L"), (code_c, "M")):
        r = client.post(f"/api/ppe/allocations/{code}/outbound",
                        json={"actor": "冯物资", "size": size})
        assert r.status_code == 200 and r.json()["ok"], r.text

    # 甲丙签领；乙由前一班签领并拆包。
    assert client.post(f"/api/ppe/allocations/{code_a}/sign", json={"signer": "甲"}).json()["ok"]
    assert client.post(f"/api/ppe/allocations/{code_c}/sign", json={"signer": "丙"}).json()["ok"]
    assert client.post(f"/api/ppe/allocations/{code_b}/sign",
                      json={"signer": "乙-老领班"}).json()["ok"]
    assert client.post(f"/api/ppe/allocations/{code_b}/unpack",
                      json={"actor": "乙-老领班"}).json()["ok"]

    # 乙换领用人：交接与退回按顺序各提交一次（并发安全由领域线程测试覆盖）。
    hand = client.post(f"/api/ppe/allocations/{code_b}/change-claimant", json={
        "to_claimant": "乙-新领班", "from_claimant": "乙-老领班",
        "new_signature": "乙新签字",
    }).json()
    assert hand["ok"], hand["message"]
    ret = client.post(f"/api/ppe/allocations/{code_b}/return",
                      json={"actor": "冯物资", "size": "L"}).json()
    assert ret["ok"], ret["message"]

    # 另一席随后对乙原领用重复提交出库：无键重复被拦截。
    dup = client.post(f"/api/ppe/allocations/{code_b}/outbound",
                      json={"actor": "另一席", "size": "L"}).json()
    assert dup["ok"] is False and dup["code"] == "DUPLICATE_OUTBOUND"

    # 同键重复提交走幂等重放，只生效一次。
    key = "http-outbound-key-1"
    # 用甲单做成功路径的幂等验证（甲已有出库，改在新单上验证更直观）：
    # 这里对乙使用新键也应重放上面的 DUPLICATE 结果。
    k1 = client.post(f"/api/ppe/allocations/{code_b}/outbound",
                     json={"actor": "另一席", "size": "L", "idempotency_key": key}).json()
    k2 = client.post(f"/api/ppe/allocations/{code_b}/outbound",
                     json={"actor": "另一席", "size": "L", "idempotency_key": key}).json()
    assert k1["code"] == "DUPLICATE_OUTBOUND" and k1.get("replayed") is not True
    assert k2["replayed"] is True and k2["code"] == "DUPLICATE_OUTBOUND"

    # 最终状态断言（题目验收口径）。
    detail_b = client.get(f"/api/ppe/allocations/{code_b}").json()["data"]
    b = detail_b["allocation"]
    assert b["effective_claim_count"] == 1
    assert b["claim_record"]["actor"] == "乙-老领班"
    assert b["status"] == "已归还"
    inv = {i["size"]: i for i in client.get("/api/ppe/inventory").json()}
    assert inv["M"]["on_hand"] == 0 and inv["M"]["issued"] == 2   # 甲丙各一套
    assert inv["L"]["on_hand"] == 1 and inv["L"]["issued"] == 0   # 乙退回 L
    audit = client.get("/api/ppe/audit/invariants").json()
    assert audit["ok"], audit["message"]

    # 凭据事件链可沿原单号核对。
    events = client.get(f"/api/ppe/allocations/{code_b}/events").json()["data"]["events"]
    actions = {e["action"] for e in events}
    assert {"批量派发", "出库登记", "领用签字", "拆包登记", "领班变更交接", "归还登记"} <= actions


def test_http_idempotent_successful_outbound_and_size_mismatch(client: TestClient):
    client.post("/api/ppe/inventory/adjust", json={"size": "M", "set_on_hand": 1})
    d = client.post("/api/ppe/batch-dispatch", json={"items": [
        {"work_order_code": "WO-1", "size": "M"},
    ]}).json()
    code = d["data"]["allocations"][0]["code"]
    payload = {"actor": "席", "size": "M", "idempotency_key": "success-k"}
    r1 = client.post(f"/api/ppe/allocations/{code}/outbound", json=payload).json()
    r2 = client.post(f"/api/ppe/allocations/{code}/outbound", json=payload).json()
    assert r1["ok"] and r2["ok"] and r2["replayed"] is True
    detail = client.get(f"/api/ppe/allocations/{code}").json()["data"]
    assert len([r for r in detail["records"] if r["kind"] == "outbound"]) == 1

    # 尺码核验失败。
    d2 = client.post("/api/ppe/batch-dispatch", json={"items": [
        {"work_order_code": "WO-2", "size": "L"},
    ]}).json()
    code2 = d2["data"]["allocations"][0]["code"]
    bad = client.post(f"/api/ppe/allocations/{code2}/outbound", json={"size": "M"}).json()
    assert bad["ok"] is False and bad["code"] == "SIZE_MISMATCH"


def test_generic_ppe_allocation_module_surface(client: TestClient):
    # 通用列表接口（WorkbenchView 与既有资源路由约定）。
    client.post("/api/ppe/scenario/load")
    resp = client.get("/api/ppe_allocation?size=200")
    assert resp.status_code == 200
    page = resp.json()
    assert page["total"] >= 3
    row = page["items"][0]
    assert "配单号" in row and "关联工单" in row and "防护服尺码" in row
    assert row["allocation_code"]

    # 通用登记：单张配单。
    created = client.post("/api/ppe_allocation", json={"values": {
        "关联工单": "DIS-999", "防护服尺码": "XL", "车号": "通用车", "派发领班": "领班",
    }}).json()
    assert created["ok"], created["message"]
    entry_id = created["entry"]["id"]

    # 通用动作：出库登记 → 签领。
    action_out = client.post(f"/api/ppe_allocation/{entry_id}/actions",
                             json={"action": "出库登记"}).json()
    # XL 无库存 → 业务失败但仍是 200 + ok=false（ house 约定）。
    assert action_out["ok"] is False and action_out["entry"] is None
    client.post("/api/ppe/inventory/adjust", json={"size": "XL", "set_on_hand": 1})
    action_out2 = client.post(f"/api/ppe_allocation/{entry_id}/actions",
                              json={"action": "出库登记"}).json()
    assert action_out2["ok"], action_out2["message"]
    action_sign = client.post(f"/api/ppe_allocation/{entry_id}/actions",
                              json={"action": "签领"}).json()
    assert action_sign["ok"], action_sign["message"]
    assert action_sign["entry"]["有效签领数"] == 1

    # 未知模块仍 404。
    assert client.get("/api/no-such-module").status_code == 404


def test_follow_up_queue_and_scenario_endpoint(client: TestClient):
    # 缺货批量派发产生待办，队列接口可见。
    client.post("/api/ppe/inventory/adjust", json={"size": "M", "set_on_hand": 0})
    d = client.post("/api/ppe/batch-dispatch", json={"items": [
        {"work_order_code": "WO-SHORT", "size": "M"},
    ]}).json()
    code = d["data"]["allocations"][0]["code"]
    assert d["data"]["allocations"][0]["status"] == "缺货待补"
    fus = client.get("/api/ppe/follow-ups?status=待处理").json()
    assert any(f["allocation_code"] == code and f["kind"] == "续领" for f in fus)

    # 场景载入幂等。
    s1 = client.post("/api/ppe/scenario/load").json()
    s2 = client.post("/api/ppe/scenario/load").json()
    assert s1["ok"] and s2["ok"]
    assert len(s2["data"]["allocations"]) == 3


def test_existing_modules_still_list_after_wiring(client: TestClient):
    resp = client.get("/api/disinfect_work?size=20")
    assert resp.status_code == 200 and resp.json()["total"] == 3
    resp2 = client.get("/api/emergency_supply?size=20")
    assert resp2.status_code == 200 and resp2.json()["total"] == 3
    overview = client.get("/api/overview").json()
    assert overview["cards"][0]["value"] == 18  # 18 个种子模块（配单走独立表+适配服务）


def test_disinfect_page_alias_batch_dispatch_and_id_shorthand(client: TestClient):
    client.post("/api/ppe/inventory/adjust", json={"size": "M", "set_on_hand": 2})
    client.post("/api/ppe/inventory/adjust", json={"size": "L", "set_on_hand": 1})
    # 消毒灭源页别名入口 + work_order_ids/size_map 简写（对应种子工单 id 1/2/3）。
    r = client.post("/api/disinfect_work/batch-dispatch", json={
        "vehicle": "同车三组",
        "dispatcher": "周领班",
        "work_order_ids": [1, 2, 3],
        "size_map": {"1": "M", "2": "L", "3": "M"},
    }).json()
    assert r["ok"], r["message"]
    codes = [a["code"] for a in r["data"]["allocations"]]
    assert len(codes) == 3
    # 配单关联到真实消毒工单记录 DIS-1/2/3。
    pages = client.get("/api/ppe/allocations?size=50").json()
    wo_codes = {s["work_order_code"] for s in pages["items"]}
    assert {"DIS-1", "DIS-2", "DIS-3"} <= wo_codes

    # 通用模块登记接口同样支持 work_order_ids 批量简写。
    created = client.post("/api/ppe_allocation", json={"values": {
        "work_order_ids": [1], "size_map": {"1": "M"}, "vehicle": "别名车",
    }}).json()
    assert created["ok"], created["message"]
    assert created["entry"]["关联工单"] == "DIS-1"
