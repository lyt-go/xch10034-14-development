"""甲乙丙场景与并发/归属/尺码隔离的领域层测试。

直接驱动 :class:`PpeWorkflow`（每用例独立临时库），覆盖题目验收叙事的
全部关键不变量；HTTP 层在 test_ppe_api.py 中覆盖。
"""
from __future__ import annotations

import threading

import pytest

from app.ppe_workflow import PpeWorkflow


@pytest.fixture()
def svc(tmp_path) -> PpeWorkflow:
    return PpeWorkflow(tmp_path / "domain.sqlite3")


def _codes_by_wo(svc: PpeWorkflow) -> dict[str, str]:
    state = svc.scenario_state()
    return {s["work_order_code"]: s["code"] for s in state["allocations"]}


def test_batch_dispatch_one_sheet_per_work_order_and_cumulative_size_allocation(svc: PpeWorkflow):
    svc.adjust_inventory(size="M", set_on_hand=2)
    svc.adjust_inventory(size="L", set_on_hand=1)
    result = svc.batch_dispatch(
        items=[
            {"work_order_code": "DW-JIA-01", "vehicle": "车07", "foreman": "甲", "claimant": "甲", "size": "M"},
            {"work_order_code": "DW-YI-02", "vehicle": "车07", "foreman": "乙", "claimant": "乙", "size": "L"},
            {"work_order_code": "DW-BING-03", "vehicle": "车07", "foreman": "丙", "claimant": "丙", "size": "M"},
        ],
        vehicle="车07",
        dispatcher="周领班",
    )
    assert result["ok"], result["message"]
    data = result["data"]
    assert len(data["allocations"]) == 3
    assert len({a["code"] for a in data["allocations"]}) == 3
    assert [a["size"] for a in data["allocations"]] == ["M", "L", "M"]
    assert all(a["status"] == "已派发" for a in data["allocations"])
    assert data["batch"]["item_count"] == 3
    assert data["shortages"] == []


def test_batch_dispatch_allocates_same_size_cumulatively_with_shortage_entry(svc: PpeWorkflow):
    # M 只有 1 件，却有两张 M 工单：第一张占用，第二张必须缺货并留下续领入口。
    svc.adjust_inventory(size="M", set_on_hand=1)
    result = svc.batch_dispatch(
        items=[
            {"work_order_code": "WO-A", "size": "M", "foreman": "甲"},
            {"work_order_code": "WO-D", "size": "M", "foreman": "丁"},
        ],
        dispatcher="领班",
    )
    sheets = result["data"]["allocations"]
    assert sheets[0]["status"] == "已派发"
    assert sheets[1]["status"] == "缺货待补"
    assert sheets[1]["follow_up_code"]
    fu = svc.list_follow_ups("待处理")
    assert len(fu) == 1 and fu[0]["kind"] == "续领" and fu[0]["qty"] == 1


def test_canonical_jia_yi_bing_concurrent_race_invariants(svc: PpeWorkflow):
    loaded = svc.load_scenario()
    assert loaded["ok"], loaded["message"]
    codes = _codes_by_wo(svc)
    code_a, code_b, code_c = codes["DW-JIA-01"], codes["DW-YI-02"], codes["DW-BING-03"]

    barrier = threading.Barrier(2)
    outcomes: dict[str, dict] = {}

    def handover() -> None:
        barrier.wait()
        outcomes["hand"] = svc.change_claimant(
            code_b, to_claimant="乙-新领班", from_claimant="乙-老领班",
            new_signature="乙新签字",
        )

    def returned() -> None:
        barrier.wait()
        outcomes["ret"] = svc.return_suit(code_b, size="L", actor="冯物资")

    t1 = threading.Thread(target=handover)
    t2 = threading.Thread(target=returned)
    t1.start(); t2.start(); t1.join(30); t2.join(30)
    assert "hand" in outcomes and "ret" in outcomes

    # 重复出库：无键重复被拦截；同键重放返回同一结果且不新增凭据。
    dup = svc.outbound(code_b, actor="另一席", size="L")
    keyed_1 = svc.outbound(code_b, actor="另一席", size="L", idempotency_key="dup-key")
    keyed_2 = svc.outbound(code_b, actor="另一席", size="L", idempotency_key="dup-key")

    detail_a = svc.get_sheet_detail(code_a)["allocation"]
    detail_b = svc.get_sheet_detail(code_b)
    sheet_b = detail_b["allocation"]
    detail_c = svc.get_sheet_detail(code_c)["allocation"]
    inv = {(i["material"], i["size"]): i for i in svc.inventory_list()}

    # 甲丙各取一套且只有一个有效签领。
    assert detail_a["size"] == "M" and detail_a["effective_claim_count"] == 1
    assert detail_a["claim_record"]["actor"] == "甲"
    assert detail_c["size"] == "M" and detail_c["effective_claim_count"] == 1
    assert detail_c["claim_record"]["actor"] == "丙"

    # 乙只有一个有效签领（前一班），重复出库未产生第二条出库凭据。
    assert sheet_b["effective_claim_count"] == 1
    assert sheet_b["claim_record"]["actor"] == "乙-老领班"
    assert len([r for r in detail_b["records"] if r["kind"] == "outbound"]) == 1
    assert dup["ok"] is False and dup["code"] == "DUPLICATE_OUTBOUND"
    assert keyed_2.get("replayed") is True
    assert keyed_2["code"] == keyed_1["code"] == "DUPLICATE_OUTBOUND"

    # 乙退的是 L：L 回补 1；丙依赖的 M 保持在外 2、实有 0，且无 M 归还流水。
    assert inv[("防护服", "L")]["on_hand"] == 1
    assert inv[("防护服", "M")]["on_hand"] == 0
    assert inv[("防护服", "M")]["issued"] == 2
    assert not [
        row for row in svc.stock_ledger(limit=500)
        if row["movement"] == "归还" and row["size"] == "M"
    ]

    # 无论竞速谁先得锁，都不能出现双归属，审计必须通过。
    audit = svc.audit_invariants()
    assert audit["ok"], audit["message"] + str([c for c in audit["checks"] if not c["ok"]])

    if outcomes["hand"]["ok"]:
        # 交接先生效：交接凭据存在，退回后乙单所有权关闭。
        assert sheet_b["current_claimant"] == "乙-新领班"
        assert outcomes["ret"]["ok"]
        assert sheet_b["status"] == "已归还" and sheet_b["ownership_active"] == 0
        assert any(e["action"] == "领班变更交接" for e in detail_b["events"])
    else:
        # 退回先生效：交接被拦截并给出续领入口。
        assert outcomes["ret"]["ok"] and sheet_b["status"] == "已归还"
        assert outcomes["hand"]["code"] == "CONFLICT_SUIT_RETURNED"
        assert outcomes["hand"]["data"]["follow_up"]["code"]


@pytest.mark.parametrize("order", ["handover_first", "return_first"])
def test_conflict_both_serial_orders_keep_ownership_unique(svc: PpeWorkflow, order: str):
    svc.load_scenario()
    code_b = _codes_by_wo(svc)["DW-YI-02"]
    if order == "handover_first":
        h = svc.change_claimant(code_b, to_claimant="乙-新领班", from_claimant="乙-老领班")
        r = svc.return_suit(code_b, size="L")
        assert h["ok"] and r["ok"]
        sheet = svc.get_sheet_detail(code_b)["allocation"]
        assert sheet["effective_claim_count"] == 1
        assert sheet["status"] == "已归还" and sheet["ownership_active"] == 0
        # 归还后再签领/交接必须被拒。
        late = svc.change_claimant(code_b, to_claimant="乙-第三人")
        assert not late["ok"] and late["code"] == "CONFLICT_SUIT_RETURNED"
        assert late["data"]["follow_up"]
    else:
        r = svc.return_suit(code_b, size="L")
        h = svc.change_claimant(code_b, to_claimant="乙-新领班", from_claimant="乙-老领班")
        assert r["ok"]
        assert not h["ok"] and h["code"] == "CONFLICT_SUIT_RETURNED"
        assert h["data"]["follow_up"]["kind"] == "续领"
    assert svc.audit_invariants()["ok"]


def test_idempotent_outbound_key_replays_without_double_deduction(svc: PpeWorkflow):
    svc.adjust_inventory(size="M", set_on_hand=1)
    dispatch = svc.batch_dispatch(items=[{"work_order_code": "WO-1", "size": "M"}])
    code = dispatch["data"]["allocations"][0]["code"]
    r1 = svc.outbound(code, size="M", idempotency_key="K-1")
    r2 = svc.outbound(code, size="M", idempotency_key="K-1")
    assert r1["ok"] and r1.get("replayed") is not True
    assert r2["ok"] and r2.get("replayed") is True
    detail = svc.get_sheet_detail(code)
    assert len([x for x in detail["records"] if x["kind"] == "outbound"]) == 1
    inv = svc.inventory_list("防护服")[0]
    assert inv["on_hand"] == 0 and inv["issued"] == 1


def test_duplicate_sign_is_rejected_and_foreman_change_preserves_old_credentials(svc: PpeWorkflow):
    svc.load_scenario()
    code_b = _codes_by_wo(svc)["DW-YI-02"]
    before = svc.get_sheet_detail(code_b)
    assert before["allocation"]["claim_record"]["actor"] == "乙-老领班"

    # 对已签收的乙单再次普通签领 → 拒绝，有效签领仍为 1。
    dup_sign = svc.sign(code_b, signer="乙-新领班")
    assert not dup_sign["ok"] and dup_sign["code"] == "DUPLICATE_SIGN"

    # 正式领班变更交接成功，不新增第二条领用签领。
    hand = svc.change_claimant(
        code_b, to_claimant="乙-新领班", from_claimant="乙-老领班",
        old_signature="老签字", new_signature="新签字", reason="第二张工单更换领班",
    )
    assert hand["ok"], hand["message"]
    detail = svc.get_sheet_detail(code_b)
    sheet = detail["allocation"]
    assert sheet["effective_claim_count"] == 1
    assert sheet["claim_record"]["actor"] == "乙-老领班"  # 原凭据不动
    assert sheet["current_claimant"] == "乙-新领班"
    wo = svc.list_work_orders()
    wo_b = next(w for w in wo if w["code"] == "DW-YI-02")
    assert wo_b["foreman"] == "乙-新领班"

    actions = [(e["action"], e.get("signer"), e.get("from_party"), e.get("to_party"))
               for e in detail["events"]]
    assert ("领用签字", "乙-老领班", None, "乙-老领班") in actions
    assert any(a[0] == "拆包登记" for a in actions)
    assert any(a[0] == "出库登记" for a in actions)
    hand_events = [e for e in detail["events"] if e["action"] == "领班变更交接"]
    assert len(hand_events) == 1
    assert hand_events[0]["from_party"] == "乙-老领班"
    assert hand_events[0]["to_party"] == "乙-新领班"
    # 交接凭据本身可查。
    assert any(r["kind"] == "handover" and r["code"].startswith("HAND-") for r in detail["records"])


def test_size_mismatch_outbound_rejected(svc: PpeWorkflow):
    svc.adjust_inventory(size="L", set_on_hand=1)
    d = svc.batch_dispatch(items=[{"work_order_code": "WO-L", "size": "L"}])
    code = d["data"]["allocations"][0]["code"]
    r = svc.outbound(code, size="M")  # 故意登记错尺码
    assert not r["ok"] and r["code"] == "SIZE_MISMATCH"
    inv = {i["size"]: i for i in svc.inventory_list()}
    assert inv["L"]["on_hand"] == 1  # 未扣库
    assert inv.get("M") is None or inv["M"]["on_hand"] == 0


def test_shortage_then_reclaim_and_reassign_entries(svc: PpeWorkflow):
    svc.adjust_inventory(size="M", set_on_hand=2)
    d = svc.batch_dispatch(items=[
        {"work_order_code": "WO-A", "size": "M"},
        {"work_order_code": "WO-B", "size": "L"},
        {"work_order_code": "WO-C", "size": "M"},
    ])
    b = next(s for s in d["data"]["allocations"] if s["size"] == "L")
    assert b["status"] == "缺货待补" and b["follow_up_code"]

    # 缺货出库被拒。
    assert svc.outbound(b["code"], size="L")["code"] == "STOCK_SHORTAGE"

    # 补货 → 单独续领入口生成续领配单并走完全流程。
    svc.adjust_inventory(size="L", delta=1)
    reclaim = svc.reclaim(b["code"], size="L", reason="补货续领", actor="乙")
    assert reclaim["ok"]
    new_code = reclaim["data"]["allocation"]["code"]
    assert reclaim["data"]["allocation"]["source_allocation_code"] == b["code"]
    assert svc.outbound(new_code, size="L")["ok"]
    assert svc.sign(new_code, signer="乙-新领班")["ok"]
    # 原待办已闭环。
    fu = svc.list_follow_ups()
    assert all(f["status"] == "已处理" for f in fu if f["kind"] == "续领")

    # 改派入口：把缺货单改派到其他工单/领用人。
    svc2 = PpeWorkflow(svc._db_path.parent / "reassign.sqlite3")  # 同目录新库
    svc2.adjust_inventory(size="M", set_on_hand=1)
    d2 = svc2.batch_dispatch(items=[
        {"work_order_code": "WO-A2", "size": "M"},
        {"work_order_code": "WO-D", "size": "M"},
    ])
    d_sheet = d2["data"]["allocations"][1]
    assert d_sheet["status"] == "缺货待补"
    ra = svc2.reassign(d_sheet["code"], target_work_order_code="WO-OTHER",
                       target_claimant="戊", reason="库存只够一张，改派")
    assert ra["ok"]
    assert ra["data"]["allocation"]["work_order_code"] == "WO-OTHER"
    events = svc2.list_events(allocation_code=d_sheet["code"])
    assert any(e["action"] == "改派" and "WO-D" in (e["detail"] or "")
               and "WO-OTHER" in (e["detail"] or "") for e in events)
    assert svc2.audit_invariants()["ok"]


def test_concurrent_stress_no_exceptions_and_conservation(svc: PpeWorkflow):
    svc.adjust_inventory(size="M", set_on_hand=60)
    svc.adjust_inventory(size="L", set_on_hand=60)
    d = svc.batch_dispatch(items=[
        {"work_order_code": f"WO-S{i}", "size": "M" if i % 2 == 0 else "L"}
        for i in range(20)
    ], dispatcher="压力领班")
    codes = [s["code"] for s in d["data"]["allocations"]]
    errors: list[str] = []

    def worker(code: str, idx: int) -> None:
        try:
            size = "M" if idx % 2 == 0 else "L"
            assert svc.outbound(code, size=size)["ok"]
            assert svc.sign(code, signer=f"人{idx}")["ok"]
            if idx % 3 == 0:
                assert svc.return_suit(code, size=size)["ok"]
            svc.outbound(code, size=size)  # 重复 → 被拦截，不抛异常
            svc.sign(code, signer=f"人{idx}-重复")
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker, args=(c, i)) for i, c in enumerate(codes)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors[:3]
    audit = svc.audit_invariants()
    assert audit["ok"], str([c for c in audit["checks"] if not c["ok"]])
