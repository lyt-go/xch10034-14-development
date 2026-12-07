#!/usr/bin/env python3
"""题目「甲乙丙 M/L/M」验收脚本（仅依赖标准库 + 后端领域服务）。

运行：
    cd backend
    .venv/bin/python scripts/acceptance_jia_yi_bing.py

脚本用临时 SQLite 库完整演练：
  1. 仓库 M×2、L×1；甲要 M、乙要 L、丙要 M，三单同车；
  2. 批量派发 → 逐工单配单 → 应急物资席出库登记（核验尺码/工单）；
  3. 甲丙签领；乙由前一班签收并拆包；
  4. 乙换领用人时，「领班变更交接（签字）」与「退回一套」用两个线程
     在 Barrier 上同时提交，验证串行化后不产生同一套衣服两个归属；
  5. 另一席随后对乙的原领用重复提交出库（含同幂等键重放）；
  6. 断言：甲丙各取一套、乙只有一个有效签领、丙的 M 库存不受乙退 L 影响、
     库存/归属守恒审计全部通过。

另外以两种固定顺序再跑一遍冲突，证明无论谁先拿到锁，不变量都成立；
缺货分支验证独立的续领/改派入口。
"""
from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

# 模块级单例也落到临时库，避免在 backend/runtime 留下默认数据库。
import os  # noqa: E402

os.environ.setdefault(
    "WORKBENCH_DB",
    str(Path(tempfile.mkdtemp(prefix="ppe-accept-singleton-")) / "singleton.sqlite3"),
)

from app.ppe_workflow import PpeWorkflow  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    flag = "PASS" if condition else "FAIL"
    print(f"[{flag}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(f"{name} {detail}")


def build_fresh() -> PpeWorkflow:
    tmp = Path(tempfile.mkdtemp(prefix="ppe-accept-"))
    return PpeWorkflow(tmp / "accept.sqlite3")


def run_canonical_race(svc: PpeWorkflow, *, concurrent: bool) -> dict:
    """载入场景并对乙执行冲突；返回关键状态。"""
    loaded = svc.load_scenario()
    assert loaded["ok"], loaded["message"]
    state = loaded["data"]
    sheets = {s["work_order_code"]: s for s in state["allocations"]}
    code_a = sheets["DW-JIA-01"]["code"]
    code_b = sheets["DW-YI-02"]["code"]
    code_c = sheets["DW-BING-03"]["code"]

    hand_result: dict = {}
    return_result: dict = {}

    def do_handover() -> None:
        if concurrent:
            barrier.wait()
        hand_result["r"] = svc.change_claimant(
            code_b,
            to_claimant="乙-新领班",
            from_claimant="乙-老领班",
            actor="交接席",
            old_signature="乙-老领班 交接签字",
            new_signature="乙-新领班 交接签字",
            reason="车上第二张工单更换领班，签字交接",
        )

    def do_return() -> None:
        if concurrent:
            barrier.wait()
        return_result["r"] = svc.return_suit(
            code_b, actor="冯物资（应急物资席）", size="L",
            condition="完好退回", remark="乙换领用人同时请求退回一套",
        )

    if concurrent:
        barrier = threading.Barrier(2)
        t1 = threading.Thread(target=do_handover, name="handover")
        t2 = threading.Thread(target=do_return, name="return")
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)
        check("并发两个请求均有结构化回执", "r" in hand_result and "r" in return_result)
    else:
        # 固定顺序：交接先于退回（另一种顺序在外部再跑一次）。
        do_handover()
        do_return()

    # 另一席随后出库登记验证 + 对原领用重复提交。
    outbound_dup = svc.outbound(code_b, actor="另一席（出库核验）", size="L")
    outbound_idem_1 = svc.outbound(
        code_b, actor="另一席（出库核验）", size="L", idempotency_key="out-b-key-1"
    )
    outbound_idem_2 = svc.outbound(
        code_b, actor="另一席（出库核验）", size="L", idempotency_key="out-b-key-1"
    )

    audit = svc.audit_invariants()
    ledger = svc.stock_ledger(limit=500)
    detail_b = svc.get_sheet_detail(code_b)
    detail_a = svc.get_sheet_detail(code_a)
    detail_c = svc.get_sheet_detail(code_c)
    inv = {(i["material"], i["size"]): i for i in svc.inventory_list()}

    return {
        "code_a": code_a, "code_b": code_b, "code_c": code_c,
        "hand": hand_result.get("r"), "ret": return_result.get("r"),
        "dup": outbound_dup, "idem1": outbound_idem_1, "idem2": outbound_idem_2,
        "audit": audit, "b": detail_b, "a": detail_a, "c": detail_c, "inv": inv,
        "ledger": ledger,
    }


def assert_canonical(tag: str, r: dict) -> None:
    print(f"\n=====  canonical run: {tag}  =====")
    hand, ret = r["hand"], r["ret"]
    print("交接回执:", hand["ok"], hand["code"], "|", hand["message"][:100])
    print("退回归还:", ret["ok"], ret["code"], "|", ret["message"][:100])
    print("重复出库:", r["dup"]["ok"], r["dup"]["code"], "|", r["dup"]["message"][:100])
    print("幂等重放:", r["idem1"]["ok"], r["idem1"].get("replayed"),
          "->", r["idem2"]["ok"], r["idem2"].get("replayed"))

    b_sheet = r["b"]["allocation"]
    a_sheet = r["a"]["allocation"]
    c_sheet = r["c"]["allocation"]
    inv = r["inv"]

    # 1) 甲丙各取一套：都有唯一有效签领、出库凭据，尺码 M。
    check(f"[{tag}] 甲(M) 已出库且恰有一个有效签领",
          a_sheet["size"] == "M" and a_sheet["outbound_record_id"]
          and a_sheet["effective_claim_count"] == 1
          and a_sheet["claim_record"]["actor"] == "甲",
          f"sheet={a_sheet['code']} count={a_sheet['effective_claim_count']}")
    check(f"[{tag}] 丙(M) 已出库且恰有一个有效签领",
          c_sheet["size"] == "M" and c_sheet["outbound_record_id"]
          and c_sheet["effective_claim_count"] == 1
          and c_sheet["claim_record"]["actor"] == "丙",
          f"sheet={c_sheet['code']} count={c_sheet['effective_claim_count']}")

    # 2) 乙只有一个有效签领（前一班乙-老领班的签收；交接不新增领用签领）。
    check(f"[{tag}] 乙(L) 只有一个有效领用签领",
          b_sheet["size"] == "L" and b_sheet["effective_claim_count"] == 1
          and b_sheet["claim_record"]["actor"] == "乙-老领班",
          f"count={b_sheet['effective_claim_count']} claimer={b_sheet['claim_record']['actor'] if b_sheet.get('claim_record') else None}")

    # 3) 重复出库被拦截；同幂等键第二次为重放，不产生第二条出库凭据。
    out_records_b = [x for x in r["b"]["records"] if x["kind"] == "outbound"]
    check(f"[{tag}] 乙配单只有一条出库凭据（重复提交未重复扣库）",
          len(out_records_b) == 1, f"outbound records={len(out_records_b)}")
    check(f"[{tag}] 无键重复出库被拒绝 DUPLICATE_OUTBOUND",
          r["dup"]["ok"] is False and r["dup"]["code"] == "DUPLICATE_OUTBOUND")
    check(f"[{tag}] 同幂等键首次调用非重放，第二次返回 replayed 且结果一致",
          r["idem1"].get("replayed") is not True
          and r["idem2"].get("replayed") is True
          and r["idem2"]["code"] == r["idem1"]["code"] == "DUPLICATE_OUTBOUND",
          f"idem1={r['idem1'].get('code')} replay={r['idem1'].get('replayed')}; "
          f"idem2={r['idem2'].get('code')} replay={r['idem2'].get('replayed')}")

    # 4) 乙的退回按实际尺码 L 回补；丙依赖的 M 库存不受乙退回影响。
    m = inv[("防护服", "M")]
    l = inv[("防护服", "L")]
    check(f"[{tag}] 乙退回 L 后 L 库存回补为 1", l["on_hand"] == 1 and l["issued"] == 0,
          f"L={l}")
    check(f"[{tag}] 丙的 M 库存不受乙退回影响：M 实有 0、在外 2（甲丙各一）",
          m["on_hand"] == 0 and m["issued"] == 2, f"M={m}")
    m_return_movements = [
        row for row in r["ledger"]
        if row["movement"] == "归还" and row["size"] == "M"
    ]
    check(f"[{tag}] M 码没有任何归还流水（乙退 L 不波及丙的 M）",
          not m_return_movements, f"M 归还流水 {len(m_return_movements)} 条")
    l_return = [row for row in r["ledger"] if row["movement"] == "归还" and row["size"] == "L"]
    check(f"[{tag}] L 码恰有一条归还流水且回补 +1",
          len(l_return) == 1 and l_return[0]["delta_on_hand"] == 1)

    # 5) 守恒审计全部通过。
    check(f"[{tag}] 归属/库存守恒审计通过", r["audit"]["ok"],
          "; ".join(c["name"] for c in r["audit"]["checks"] if not c["ok"]))

    # 6) 领班变更后原凭据链仍可核对：前班签收、拆包、归还事件都在；
    #    交接本身要么成功（领班变更交接），要么因退回先生效被拦截（交接冲突拦截）。
    actions = [e["action"] for e in r["b"]["events"]]
    for needed in ("领用签字", "拆包登记", "出库登记", "归还登记"):
        check(f"[{tag}] 乙配单事件链含「{needed}」原凭据", needed in actions,
              f"actions={actions}")
    handover_credential = "领班变更交接" if hand["ok"] else "交接冲突拦截"
    check(f"[{tag}] 乙配单事件链含交接结局凭据「{handover_credential}」",
          handover_credential in actions, f"actions={actions}")

    # 7) 冲突结局符合串行化规则：按实际先获锁的一方断言，两种顺序都不产生双归属。
    if hand["ok"]:
        check(f"[{tag}] 交接先序列化成功：当前领用人为乙-新领班",
              b_sheet["current_claimant"] == "乙-新领班")
        check(f"[{tag}] 退回随后生效：乙配单状态为已归还、活跃归属关闭",
              ret["ok"] and b_sheet["status"] == "已归还" and b_sheet["ownership_active"] == 0)
    else:
        check(f"[{tag}] 退回先序列化成功：乙配单已归还",
              ret["ok"] and b_sheet["status"] == "已归还")
        check(f"[{tag}] 交接随后被拦截并留下续领/改派入口",
              hand["ok"] is False and hand["code"] == "CONFLICT_SUIT_RETURNED"
              and bool(hand["data"].get("follow_up")),
              hand.get("message", "")[:120])


def run_shortage_branch() -> None:
    print("\n=====  shortage / 续领 / 改派 branch  =====")
    svc = build_fresh()
    svc.adjust_inventory(size="M", set_on_hand=2, actor="仓库", reason="仅 M×2，无 L")
    dispatch = svc.batch_dispatch(items=[
        {"work_order_code": "WO-A", "vehicle": "车V", "foreman": "甲", "claimant": "甲", "size": "M"},
        {"work_order_code": "WO-B", "vehicle": "车V", "foreman": "乙", "claimant": "乙", "size": "L"},
        {"work_order_code": "WO-C", "vehicle": "车V", "foreman": "丙", "claimant": "丙", "size": "M"},
    ], dispatcher="周领班", vehicle="车V")
    check("三单批量派发均生成配单", dispatch["ok"] and len(dispatch["data"]["allocations"]) == 3)
    b_sheet = next(s for s in dispatch["data"]["allocations"] if s["size"] == "L")
    check("缺 L 时乙配单标记缺货待补并生成续领待办",
          b_sheet["status"] == "缺货待补" and b_sheet["follow_up_code"],
          f"status={b_sheet['status']} fu={b_sheet['follow_up_code']}")
    fu_list = svc.list_follow_ups("待处理")
    check("待处理续领/改派入口列表可查", len(fu_list) == 1 and fu_list[0]["kind"] == "续领")

    # 缺货时出库被拒且不扣库存。
    out = svc.outbound(b_sheet["code"], size="L")
    check("缺货出库被拒绝 STOCK_SHORTAGE", not out["ok"] and out["code"] == "STOCK_SHORTAGE")

    # 补货后走单独续领入口生成新配单并完成出库签领。
    svc.adjust_inventory(size="L", delta=1, actor="仓库", reason="L 码紧急补货 1 件")
    reclaim = svc.reclaim(b_sheet["code"], size="L", reason="补货后续领", actor="乙")
    check("续领生成新配单且关联原单", reclaim["ok"]
          and reclaim["data"]["allocation"]["source_allocation_code"] == b_sheet["code"]
          and reclaim["data"]["allocation"]["status"] == "已派发",
          reclaim.get("message", "")[:120])
    new_code = reclaim["data"]["allocation"]["code"]
    out2 = svc.outbound(new_code, size="L", actor="冯物资")
    sign2 = svc.sign(new_code, signer="乙-新领班")
    check("续领配单可出库并由新领班签领", out2["ok"] and sign2["ok"])
    audit = svc.audit_invariants()
    check("缺货-续领分支守恒审计通过", audit["ok"],
          "; ".join(c["name"] for c in audit["checks"] if not c["ok"]))

    # 改派入口：另一张缺货单场景（M 也可能缺）——直接对一张已派发单做改派。
    svc2 = build_fresh()
    svc2.adjust_inventory(size="M", set_on_hand=1)
    d2 = svc2.batch_dispatch(items=[
        {"work_order_code": "WO-A2", "vehicle": "车W", "foreman": "甲", "size": "M"},
        {"work_order_code": "WO-D", "vehicle": "车W", "foreman": "丁", "size": "M"},
    ], dispatcher="领班")
    d_sheet = d2["data"]["allocations"][1]
    check("第二张 M 单派发即缺货", d_sheet["status"] == "缺货待补")
    reassign = svc2.reassign(d_sheet["code"], target_work_order_code="WO-OTHER",
                             target_claimant="戊-改派接收领班", reason="同车库存只够一张，改派至其他车组")
    check("改派登记成功并保留原工单凭据", reassign["ok"]
          and reassign["data"]["allocation"]["work_order_code"] == "WO-OTHER")
    ev = svc2.list_events(allocation_code=d_sheet["code"])
    check("改派事件记录原工单→目标工单",
          any(e["action"] == "改派" and "WO-D" in (e["detail"] or "") and "WO-OTHER" in (e["detail"] or "")
              for e in ev))


def run_thread_stress() -> None:
    print("\n=====  thread stress  =====")
    svc = build_fresh()
    svc.adjust_inventory(size="M", set_on_hand=50)
    svc.adjust_inventory(size="L", set_on_hand=50)
    d = svc.batch_dispatch(items=[
        {"work_order_code": f"WO-S{i}", "vehicle": "车S", "foreman": f"领班{i}",
         "claimant": f"人{i}", "size": "M" if i % 2 == 0 else "L"}
        for i in range(20)
    ], dispatcher="压力领班")
    codes = [s["code"] for s in d["data"]["allocations"]]
    errors: list[str] = []

    def worker(code: str, idx: int) -> None:
        try:
            size = "M" if idx % 2 == 0 else "L"
            r1 = svc.outbound(code, size=size, actor="席")
            r2 = svc.sign(code, signer=f"人{idx}")
            if idx % 3 == 0:
                svc.return_suit(code, size=size, actor="席")
            # 重复操作必须被安全拦截而非异常
            svc.outbound(code, size=size)
            svc.sign(code, signer=f"人{idx}-重复")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{code}: {exc!r}")

    threads = [threading.Thread(target=worker, args=(c, i)) for i, c in enumerate(codes)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    check("20 张配单并发操作无异常", not errors, "; ".join(errors[:3]))
    audit = svc.audit_invariants()
    check("压力后守恒审计通过", audit["ok"],
          "; ".join(c["name"] for c in audit["checks"] if not c["ok"]))
    inv = {(i["size"]): i for i in svc.inventory_list()}
    # 每单出库 1 件；idx%3==0 的单（0,3,...,18 共7单）归还。
    check("压力库存 M/L 均无负库存且流水守恒",
          all(i["on_hand"] >= 0 and i["issued"] >= 0 for i in inv.values()))


def main() -> int:
    # 并发竞速（真实线程 + Barrier）；结局取决于谁先拿到串行锁，断言按实际结局。
    svc = build_fresh()
    r_conc = run_canonical_race(svc, concurrent=True)
    assert_canonical("并发同时提交", r_conc)

    # 固定顺序 A：交接先、退回后（run_canonical_race 非并发分支按调用顺序执行）。
    svc1 = build_fresh()
    r1 = run_canonical_race(svc1, concurrent=False)
    assert_canonical("固定顺序：交接→退回", r1)

    # 固定顺序 B：退回先、交接后 —— 手工构造。
    svc2 = build_fresh()
    loaded = svc2.load_scenario()
    sheets = {s["work_order_code"]: s for s in loaded["data"]["allocations"]}
    cb = sheets["DW-YI-02"]["code"]
    ret_first = svc2.return_suit(cb, actor="冯物资", size="L")
    hand_after = svc2.change_claimant(cb, to_claimant="乙-新领班", from_claimant="乙-老领班")
    audit2 = svc2.audit_invariants()
    check("固定顺序：退回→交接，退回归还成功", ret_first["ok"])
    check("固定顺序：退回→交接，交接被拦截并带续领入口",
          (not hand_after["ok"]) and hand_after["code"] == "CONFLICT_SUIT_RETURNED"
          and bool(hand_after["data"].get("follow_up")), hand_after.get("message", "")[:120])
    check("固定顺序 B 审计通过", audit2["ok"],
          "; ".join(c["name"] for c in audit2["checks"] if not c["ok"]))

    run_shortage_branch()
    run_thread_stress()

    print(f"\n共 {CHECKS} 项检查，失败 {len(FAILURES)} 项。")
    if FAILURES:
        print("FAILED:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("ACCEPTANCE SCENARIO PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
