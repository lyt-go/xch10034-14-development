"""防护服批量派发与逐工单领用配单领域工作流。

业务背景
--------
消毒灭源工单按车编组。领班在消毒灭源页多选工单批量派发防护服后，系统为
每张工单生成一张「逐工单领用配单」，配单可逐次签领、逐次归还；应急物资席
凭配单做出库登记和归还登记，库存按「物资 + 尺码」记账。

核心不变量
----------
1. 所有写操作在进程内互斥锁 + SQLite ``BEGIN IMMEDIATE`` 事务内完成，
   「读状态 → 校验 → 记账」全程原子；签字交接与退回同时到达也会被串行化，
   同一套衣服不会同时处于「已归属工单」和「已回库可用」两种状态。
2. 一张配单上成功的「领用签字」只有一条有效凭据；重复签领被拦截，
   领班变更走独立的「交接」凭据，不产生第二条领用签领。
3. 出库按配单尺码扣减；归还按实际归还尺码回补，只影响该尺码库存，
   同车其他尺码库存不变。
4. 已全部归还的配单所有权回到仓库，此时到达的交接/签领被拒绝，
   并为工单留下独立的「续领 / 改派」待办入口。
5. 事件、业务凭据、库存流水只追加不修改；领班变更后，前一班的签收、
   拆包、归还情况仍可按原配单号 / 工单号沿原凭据逐笔核对。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

MATERIAL = "防护服"
SIZES = ["S", "M", "L", "XL", "XXL"]

SHEET_STATUSES = [
    "已派发",        # 配单已生成，等待出库/签领
    "已出库",        # 库房已做出库登记，等待签领
    "已签领",        # 领用人已签字确认，归属确定
    "部分归还",      # 已归还部分数量
    "已归还",        # 全部数量已归还入库，所有权回到仓库
    "缺货待补",      # 库存不足，已生成续领/改派待办
]

FOLLOW_UP_OPEN = "待处理"
FOLLOW_UP_DONE = "已处理"


class PpeError(Exception):
    """可预期的领域错误；路由层把它转成 ``ok=False`` 的统一回执。"""

    def __init__(self, message: str, code: str = "CONFLICT", data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.data = data or {}


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_compact() -> str:
    return datetime.now().strftime("%Y%m%d")


def norm_size(value: Any) -> str:
    """尺码归一：去空白、大写（m → M）；空值返回空串由调用方校验。"""
    if value is None:
        return ""
    return str(value).strip().upper().replace("　", "")


def ok_result(message: str, data: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": True, "code": "OK", "message": message, "data": data or {}}
    result.update(extra)
    return result


def fail_result(
    message: str, code: str = "CONFLICT", data: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message, "data": data or {}}


SCHEMA = """
CREATE TABLE IF NOT EXISTS ppe_inventory (
  material   TEXT NOT NULL,
  size       TEXT NOT NULL,
  on_hand    INTEGER NOT NULL DEFAULT 0,   -- 仓库实有件数
  issued     INTEGER NOT NULL DEFAULT 0,   -- 已出库且尚未归还的件数
  returned   INTEGER NOT NULL DEFAULT 0,   -- 累计归还件数
  updated_at TEXT NOT NULL,
  PRIMARY KEY (material, size)
);

CREATE TABLE IF NOT EXISTS ppe_stock_ledger (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  material        TEXT NOT NULL,
  size            TEXT NOT NULL,
  movement        TEXT NOT NULL,           -- 场景初始化/入库/出库/归还/库存调整
  delta_on_hand   INTEGER NOT NULL DEFAULT 0,
  delta_issued    INTEGER NOT NULL DEFAULT 0,
  delta_returned  INTEGER NOT NULL DEFAULT 0,
  ref_code        TEXT,
  actor           TEXT,
  remark          TEXT,
  created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ppe_work_orders (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  code          TEXT NOT NULL UNIQUE,      -- 实际消毒工单编号
  source_module TEXT NOT NULL DEFAULT 'disinfect_work',
  source_id     INTEGER,                   -- 对应 disinfect_work 记录 id（可空）
  vehicle       TEXT,                      -- 同车车号/车组
  title         TEXT,
  foreman       TEXT,                      -- 当前领班
  claimant      TEXT,                      -- 当前领用人
  status        TEXT NOT NULL DEFAULT '发车前',
  extra         TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ppe_batches (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  code         TEXT NOT NULL UNIQUE,       -- 批量派发批次号
  vehicle      TEXT,
  dispatcher   TEXT,                       -- 派发领班
  source_module TEXT NOT NULL DEFAULT 'disinfect_work',
  item_count   INTEGER NOT NULL DEFAULT 0,
  remark       TEXT,
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ppe_allocations (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  code                  TEXT NOT NULL UNIQUE,  -- 逐工单领用配单号（原凭据）
  batch_code            TEXT,
  work_order_id         INTEGER,
  work_order_code       TEXT NOT NULL,         -- 实际关联工单
  vehicle               TEXT,                  -- 同车标识
  material              TEXT NOT NULL DEFAULT '防护服',
  size                  TEXT NOT NULL,         -- 申请/核准尺码
  quantity              INTEGER NOT NULL DEFAULT 1,
  outbound_record_id    INTEGER,              -- 当前有效出库凭据 ppe_records.id
  claim_record_id       INTEGER,              -- 唯一有效领用签领凭据 ppe_records.id
  handover_count        INTEGER NOT NULL DEFAULT 0,
  unpacked              INTEGER NOT NULL DEFAULT 0,
  returned_qty          INTEGER NOT NULL DEFAULT 0,
  ownership_active      INTEGER NOT NULL DEFAULT 0,  -- 1=归属当前工单/领用人
  status                TEXT NOT NULL,
  dispatch_foreman      TEXT,                  -- 派发时领班快照
  current_claimant      TEXT,                  -- 当前有效领用人
  follow_up_code        TEXT,                  -- 关联续领/改派待办
  source_allocation_code TEXT,                 -- 续领来源配单
  remark                TEXT,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ppe_alloc_wo ON ppe_allocations(work_order_code);
CREATE INDEX IF NOT EXISTS idx_ppe_alloc_batch ON ppe_allocations(batch_code);
CREATE INDEX IF NOT EXISTS idx_ppe_alloc_status ON ppe_allocations(status);

CREATE TABLE IF NOT EXISTS ppe_records (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  code              TEXT NOT NULL UNIQUE,  -- OUT-/RET-/SIGN-/HAND-/UNPACK-/REASSIGN-
  kind              TEXT NOT NULL,
  allocation_code   TEXT NOT NULL,
  work_order_code   TEXT,
  size              TEXT,                   -- 登记时实际尺码（归还可为实际退回尺码）
  qty               INTEGER NOT NULL DEFAULT 1,
  actor             TEXT,
  payload           TEXT,
  idempotency_key   TEXT,
  created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ppe_records_alloc ON ppe_records(allocation_code, id);

CREATE TABLE IF NOT EXISTS ppe_events (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  code             TEXT UNIQUE,            -- EVT- 凭据事件号
  allocation_code  TEXT,
  work_order_code  TEXT,
  batch_code       TEXT,
  action           TEXT NOT NULL,
  actor            TEXT,
  signer           TEXT,
  from_party       TEXT,
  to_party         TEXT,
  size             TEXT,
  qty              INTEGER,
  result           TEXT NOT NULL DEFAULT 'success',  -- success/rejected/replayed
  detail           TEXT,
  idempotency_key  TEXT,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ppe_events_alloc ON ppe_events(allocation_code, id);
CREATE INDEX IF NOT EXISTS idx_ppe_events_wo ON ppe_events(work_order_code, id);

CREATE TABLE IF NOT EXISTS ppe_follow_ups (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  code             TEXT NOT NULL UNIQUE,   -- FU- 续领/改派入口号
  kind             TEXT NOT NULL,          -- 续领 / 改派
  status           TEXT NOT NULL DEFAULT '待处理',
  work_order_code  TEXT,
  allocation_code   TEXT,
  vehicle          TEXT,
  size             TEXT,
  qty              INTEGER NOT NULL DEFAULT 1,
  reason           TEXT,
  assignee         TEXT,
  resolution       TEXT,
  created_at       TEXT NOT NULL,
  resolved_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ppe_fu_status ON ppe_follow_ups(status, id);

CREATE TABLE IF NOT EXISTS ppe_idempotency (
  key         TEXT PRIMARY KEY,
  scope       TEXT,
  response    TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
"""

RECORD_PREFIX = {
    "outbound": "OUT",
    "return": "RET",
    "sign": "SIGN",
    "handover": "HAND",
    "unpack": "UNPACK",
    "reassign": "REASSIGN",
}

SHEET_FILTER_COLUMNS = {
    "配单号": "code",
    "code": "code",
    "关联工单": "work_order_code",
    "工单编号": "work_order_code",
    "work_order_code": "work_order_code",
    "车号": "vehicle",
    "车辆": "vehicle",
    "vehicle": "vehicle",
    "防护服尺码": "size",
    "尺码": "size",
    "size": "size",
    "数量": "quantity",
    "派发领班": "dispatch_foreman",
    "领班": "dispatch_foreman",
    "当前领用人": "current_claimant",
    "领用人": "current_claimant",
    "状态": "status",
    "status": "status",
    "批次号": "batch_code",
}


class PpeWorkflow:
    """防护服配单领域服务；单例 ``ppe_workflow`` 供路由与通用模块适配共用。"""

    def __init__(self, db_path: str | Path | None = None):
        self._lock = threading.RLock()
        if db_path is not None:
            self._db_path = Path(db_path)
        else:
            self._db_path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    # ── 基础设施 ──────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _transaction(self) -> Any:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _mutate(
        self,
        producer: Callable[[sqlite3.Connection], dict[str, Any]],
        *,
        idempotency_key: str | None = None,
        scope: str = "operation",
    ) -> dict[str, Any]:
        """进程锁 + 立即事务串行化所有写用例，并支持幂等键重放。"""
        with self._lock:
            with self._transaction() as conn:
                if idempotency_key:
                    cached = conn.execute(
                        "SELECT response FROM ppe_idempotency WHERE key=?", (idempotency_key,)
                    ).fetchone()
                    if cached is not None:
                        replayed = json.loads(cached["response"])
                        replayed["replayed"] = True
                        return replayed
                result = producer(conn)
                if idempotency_key and isinstance(result, dict):
                    conn.execute(
                        "INSERT INTO ppe_idempotency(key, scope, response, created_at) "
                        "VALUES(?,?,?,?)",
                        (
                            idempotency_key,
                            scope,
                            json.dumps(result, ensure_ascii=False, default=str),
                            now_str(),
                        ),
                    )
                return result

    @staticmethod
    def _dumps(value: Any) -> str | None:
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=False, default=str)

    def _add_event(
        self,
        conn: sqlite3.Connection,
        *,
        action: str,
        allocation_code: str | None = None,
        work_order_code: str | None = None,
        batch_code: str | None = None,
        actor: str | None = None,
        signer: str | None = None,
        from_party: str | None = None,
        to_party: str | None = None,
        size: str | None = None,
        qty: int | None = None,
        detail: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        result: str = "success",
    ) -> str:
        cur = conn.execute(
            "INSERT INTO ppe_events(code, allocation_code, work_order_code, batch_code, action, "
            "actor, signer, from_party, to_party, size, qty, result, detail, idempotency_key, "
            "created_at) VALUES('', ?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                allocation_code,
                work_order_code,
                batch_code,
                action,
                actor,
                signer,
                from_party,
                to_party,
                size,
                qty,
                result,
                self._dumps(detail),
                idempotency_key,
                now_str(),
            ),
        )
        event_id = cur.lastrowid
        code = f"EVT-{today_compact()}-{event_id:05d}"
        conn.execute("UPDATE ppe_events SET code=? WHERE id=?", (code, event_id))
        return code

    def _add_record(
        self,
        conn: sqlite3.Connection,
        *,
        kind: str,
        allocation_code: str,
        work_order_code: str | None = None,
        size: str | None = None,
        qty: int = 1,
        actor: str | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        cur = conn.execute(
            "INSERT INTO ppe_records(code, kind, allocation_code, work_order_code, size, qty, "
            "actor, payload, idempotency_key, created_at) "
            "VALUES('', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                allocation_code,
                work_order_code,
                size,
                qty,
                actor,
                self._dumps(payload),
                idempotency_key,
                now_str(),
            ),
        )
        record_id = cur.lastrowid
        prefix = RECORD_PREFIX.get(kind, "REC")
        code = f"{prefix}-{today_compact()}-{record_id:04d}"
        conn.execute("UPDATE ppe_records SET code=? WHERE id=?", (code, record_id))
        return code

    @staticmethod
    def _ensure_stock(conn: sqlite3.Connection, material: str, size: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO ppe_inventory(material, size, on_hand, issued, returned, "
            "updated_at) VALUES(?,?,0,0,0,?)",
            (material, size, now_str()),
        )

    def _stock_row(self, conn: sqlite3.Connection, material: str, size: str) -> dict[str, Any]:
        self._ensure_stock(conn, material, size)
        row = conn.execute(
            "SELECT * FROM ppe_inventory WHERE material=? AND size=?", (material, size)
        ).fetchone()
        return dict(row)

    def _ledger(
        self,
        conn: sqlite3.Connection,
        *,
        material: str,
        size: str,
        movement: str,
        d_on_hand: int = 0,
        d_issued: int = 0,
        d_returned: int = 0,
        ref_code: str | None = None,
        actor: str | None = None,
        remark: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO ppe_stock_ledger(material, size, movement, delta_on_hand, delta_issued, "
            "delta_returned, ref_code, actor, remark, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                material,
                size,
                movement,
                d_on_hand,
                d_issued,
                d_returned,
                ref_code,
                actor,
                remark,
                now_str(),
            ),
        )

    def _ensure_follow_up(
        self,
        conn: sqlite3.Connection,
        *,
        kind: str,
        work_order_code: str,
        allocation_code: str,
        vehicle: str | None,
        size: str,
        qty: int,
        reason: str,
        assignee: str | None = None,
    ) -> dict[str, Any]:
        """同一配单同类型的待办只保留一条，避免重复入口。"""
        existing = conn.execute(
            "SELECT * FROM ppe_follow_ups WHERE allocation_code=? AND kind=? AND status=? "
            "ORDER BY id DESC LIMIT 1",
            (allocation_code, kind, FOLLOW_UP_OPEN),
        ).fetchone()
        if existing is not None:
            return dict(existing)
        cur = conn.execute(
            "INSERT INTO ppe_follow_ups(code, kind, status, work_order_code, allocation_code, "
            "vehicle, size, qty, reason, assignee, created_at) "
            "VALUES('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                FOLLOW_UP_OPEN,
                work_order_code,
                allocation_code,
                vehicle,
                size,
                qty,
                reason,
                assignee,
                now_str(),
            ),
        )
        fu_id = cur.lastrowid
        code = f"FU-{today_compact()}-{fu_id:04d}"
        conn.execute("UPDATE ppe_follow_ups SET code=? WHERE id=?", (code, fu_id))
        return dict(conn.execute("SELECT * FROM ppe_follow_ups WHERE id=?", (fu_id,)).fetchone())

    @staticmethod
    def _get_sheet(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM ppe_allocations WHERE code=?", (str(code).strip(),)
        ).fetchone()

    @staticmethod
    def _get_sheet_by_id(conn: sqlite3.Connection, sheet_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM ppe_allocations WHERE id=?", (int(sheet_id),)
        ).fetchone()

    def _sheet_view(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        sheet = dict(row)
        sheet["effective_claim_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM ppe_records WHERE allocation_code=? AND kind='sign'",
            (sheet["code"],),
        ).fetchone()["c"]
        if sheet.get("outbound_record_id"):
            rec = conn.execute(
                "SELECT * FROM ppe_records WHERE id=?", (sheet["outbound_record_id"],)
            ).fetchone()
            sheet["outbound_record"] = dict(rec) if rec else None
        else:
            sheet["outbound_record"] = None
        if sheet.get("claim_record_id"):
            rec = conn.execute(
                "SELECT * FROM ppe_records WHERE id=?", (sheet["claim_record_id"],)
            ).fetchone()
            sheet["claim_record"] = dict(rec) if rec else None
        else:
            sheet["claim_record"] = None
        return sheet

    def _upsert_work_order(
        self,
        conn: sqlite3.Connection,
        *,
        code: str,
        vehicle: str | None = None,
        title: str | None = None,
        foreman: str | None = None,
        claimant: str | None = None,
        source_id: int | None = None,
        source_module: str = "disinfect_work",
        status: str = "发车前",
    ) -> dict[str, Any]:
        ts = now_str()
        row = conn.execute("SELECT * FROM ppe_work_orders WHERE code=?", (code,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO ppe_work_orders(code, source_module, source_id, vehicle, title, "
                "foreman, claimant, status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    code,
                    source_module,
                    source_id,
                    vehicle,
                    title,
                    foreman,
                    claimant or foreman,
                    status,
                    ts,
                    ts,
                ),
            )
            wo_id = cur.lastrowid
        else:
            wo_id = row["id"]
            conn.execute(
                "UPDATE ppe_work_orders SET vehicle=COALESCE(?, vehicle), title=COALESCE(?, title), "
                "foreman=COALESCE(?, foreman), claimant=COALESCE(?, claimant), "
                "source_id=COALESCE(?, source_id), updated_at=? WHERE id=?",
                (vehicle, title, foreman, claimant or foreman, source_id, ts, wo_id),
            )
        return dict(conn.execute("SELECT * FROM ppe_work_orders WHERE id=?", (wo_id,)).fetchone())

    def _insert_sheet(
        self,
        conn: sqlite3.Connection,
        *,
        batch_code: str,
        work_order: dict[str, Any],
        size: str,
        quantity: int,
        dispatch_foreman: str | None,
        claimant: str | None,
        material: str = MATERIAL,
        status: str = "已派发",
        source_allocation_code: str | None = None,
        remark: str | None = None,
    ) -> dict[str, Any]:
        ts = now_str()
        cur = conn.execute(
            "INSERT INTO ppe_allocations(code, batch_code, work_order_id, work_order_code, "
            "vehicle, material, size, quantity, status, dispatch_foreman, current_claimant, "
            "source_allocation_code, remark, created_at, updated_at) "
            "VALUES('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_code,
                work_order["id"],
                work_order["code"],
                work_order.get("vehicle"),
                material,
                size,
                quantity,
                status,
                dispatch_foreman,
                claimant or work_order.get("claimant") or work_order.get("foreman"),
                source_allocation_code,
                remark,
                ts,
                ts,
            ),
        )
        sheet_id = cur.lastrowid
        code = f"ALLOC-{today_compact()}-{sheet_id:04d}"
        conn.execute("UPDATE ppe_allocations SET code=? WHERE id=?", (code, sheet_id))
        row = self._get_sheet_by_id(conn, sheet_id)
        return self._sheet_view(conn, row)

    # ── 库存管理 ──────────────────────────────────────────────────────────

    def adjust_inventory(
        self,
        *,
        material: str = MATERIAL,
        size: str,
        delta: int | None = None,
        set_on_hand: int | None = None,
        actor: str | None = "仓库管理员",
        reason: str | None = "库存调整",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        size = norm_size(size)
        if not size:
            return fail_result("缺少防护服尺码", "VALIDATION")

        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            stock = self._stock_row(conn, material, size)
            if set_on_hand is not None:
                try:
                    target = int(set_on_hand)
                except (TypeError, ValueError):
                    return fail_result("库存数量必须是整数", "VALIDATION")
                if target < 0:
                    return fail_result("库存数量不能为负", "VALIDATION")
                change = target - stock["on_hand"]
                new_on_hand = target
                movement = "库存调整" if change == 0 else ("入库" if change > 0 else "库存调整")
            else:
                try:
                    change = int(delta if delta is not None else 0)
                except (TypeError, ValueError):
                    return fail_result("库存变动数量必须是整数", "VALIDATION")
                new_on_hand = stock["on_hand"] + change
                if new_on_hand < 0:
                    return fail_result(
                        f"{material} {size} 码库存不足：当前 {stock['on_hand']} 件，"
                        f"不能调出 {abs(change)} 件",
                        "STOCK_SHORTAGE",
                        {"inventory": stock},
                    )
                movement = "入库" if change >= 0 else "库存调整"
            conn.execute(
                "UPDATE ppe_inventory SET on_hand=?, updated_at=? WHERE material=? AND size=?",
                (new_on_hand, now_str(), material, size),
            )
            self._ledger(
                conn,
                material=material,
                size=size,
                movement=movement,
                d_on_hand=change,
                ref_code=None,
                actor=actor,
                remark=reason,
            )
            fresh = self._stock_row(conn, material, size)
            self._add_event(
                conn,
                action="库存登记",
                size=size,
                qty=abs(change),
                actor=actor,
                detail={"material": material, "delta": change, "on_hand": new_on_hand, "reason": reason},
            )
            return ok_result(
                f"{material} {size} 码库存已更新：现有 {new_on_hand} 件",
                {"inventory": fresh},
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="inventory-adjust")

    # ── 工单与批量派发 ────────────────────────────────────────────────────

    def create_work_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        code = str(payload.get("code") or payload.get("work_order_code") or "").strip()
        if not code:
            return fail_result("缺少工单编号 code", "VALIDATION")

        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            wo = self._upsert_work_order(
                conn,
                code=code,
                vehicle=payload.get("vehicle") or payload.get("车号"),
                title=payload.get("title") or payload.get("title"),
                foreman=payload.get("foreman") or payload.get("领班"),
                claimant=payload.get("claimant") or payload.get("领用人"),
                source_id=payload.get("source_id"),
                source_module=payload.get("source_module") or "disinfect_work",
                status=payload.get("status") or "发车前",
            )
            self._add_event(
                conn,
                action="工单建档",
                work_order_code=code,
                actor=payload.get("actor"),
                to_party=wo.get("foreman"),
                detail={"vehicle": wo.get("vehicle"), "title": wo.get("title")},
            )
            return ok_result(f"消毒工单 {code} 已登记到防护服派发范围", {"work_order": wo})

        return self._mutate(produce, scope="work-order-create")

    def batch_dispatch(
        self,
        *,
        items: list[dict[str, Any]] | None,
        vehicle: str | None = None,
        dispatcher: str | None = None,
        source_module: str = "disinfect_work",
        remark: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """领班在消毒灭源页多选工单后的批量派发：一工单一张配单。"""
        if not isinstance(items, list) or not items:
            return fail_result("批量派发至少需要选择一张消毒工单", "VALIDATION")

        normalized: list[dict[str, Any]] = []
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                return fail_result(f"第 {index} 个工单条目格式不正确", "VALIDATION")
            wo_code = str(
                item.get("work_order_code")
                or item.get("wo_code")
                or item.get("工单编号")
                or ""
            ).strip()
            source_id = item.get("work_order_id") or item.get("id") or item.get("source_id")
            if not wo_code and source_id is not None:
                wo_code = f"DIS-{source_id}"
            size = norm_size(item.get("size") or item.get("尺码"))
            if not wo_code:
                return fail_result(f"第 {index} 张工单缺少工单编号", "VALIDATION")
            if not size:
                return fail_result(f"工单 {wo_code} 缺少防护服尺码", "VALIDATION")
            try:
                qty = int(item.get("quantity") or item.get("数量") or 1)
            except (TypeError, ValueError):
                return fail_result(f"工单 {wo_code} 防护服数量必须是整数", "VALIDATION")
            if qty <= 0:
                return fail_result(f"工单 {wo_code} 防护服数量必须大于 0", "VALIDATION")
            normalized.append(
                {
                    "wo_code": wo_code,
                    "source_id": int(source_id) if source_id is not None and str(source_id).isdigit() else source_id,
                    "vehicle": (item.get("vehicle") or vehicle or item.get("车号") or "").strip() or None,
                    "title": item.get("title") or item.get("消毒对象") or item.get("工单名称"),
                    "foreman": (item.get("foreman") or item.get("领班") or dispatcher or "").strip() or None,
                    "claimant": (item.get("claimant") or item.get("领用人") or item.get("操作人") or "").strip() or None,
                    "size": size,
                    "qty": qty,
                }
            )

        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            ts = now_str()
            cur = conn.execute(
                "INSERT INTO ppe_batches(code, vehicle, dispatcher, source_module, item_count, "
                "remark, created_at) VALUES('', ?,?,?,?,?,?)",
                (vehicle, dispatcher, source_module, len(normalized), remark, ts),
            )
            batch_id = cur.lastrowid
            batch_code = f"BATCH-{today_compact()}-{batch_id:04d}"
            conn.execute("UPDATE ppe_batches SET code=? WHERE id=?", (batch_code, batch_id))
            batch = dict(
                conn.execute("SELECT * FROM ppe_batches WHERE id=?", (batch_id,)).fetchone()
            )

            allocations: list[dict[str, Any]] = []
            shortages: list[str] = []
            follow_ups: list[dict[str, Any]] = []
            # 同一批次内按尺码累计分配：先选的工单先占可用量，
            # 例如 M 库存 2、三张单需求 M/L/M 时，两张 M 单各得一件。
            remaining_by_size: dict[str, int] = {}
            for item in normalized:
                wo = self._upsert_work_order(
                    conn,
                    code=item["wo_code"],
                    vehicle=item["vehicle"],
                    title=item["title"],
                    foreman=item["foreman"],
                    claimant=item["claimant"],
                    source_id=item["source_id"] if isinstance(item["source_id"], int) else None,
                    source_module=source_module,
                )
                stock = self._stock_row(conn, MATERIAL, item["size"])
                if item["size"] not in remaining_by_size:
                    remaining_by_size[item["size"]] = int(stock["on_hand"])
                available = remaining_by_size[item["size"]]
                gap = max(0, item["qty"] - available)
                shortage = gap > 0
                if shortage:
                    remaining_by_size[item["size"]] = 0
                else:
                    remaining_by_size[item["size"]] = available - item["qty"]
                status = "缺货待补" if shortage else "已派发"
                sheet = self._insert_sheet(
                    conn,
                    batch_code=batch_code,
                    work_order=wo,
                    size=item["size"],
                    quantity=item["qty"],
                    dispatch_foreman=item["foreman"] or dispatcher,
                    claimant=item["claimant"],
                    status=status,
                    remark=remark,
                )
                fu = None
                if shortage:
                    fu = self._ensure_follow_up(
                        conn,
                        kind="续领",
                        work_order_code=wo["code"],
                        allocation_code=sheet["code"],
                        vehicle=wo.get("vehicle"),
                        size=item["size"],
                        qty=gap,
                        reason=(
                            f"批量派发时 {item['size']} 码可用库存不足：工单 {wo['code']} 申请 "
                            f"{item['qty']} 件，本批次该尺码可分配余量 {available} 件"
                            f"（仓库实有 {stock['on_hand']} 件，含同批次其他工单占用），"
                            f"缺口 {gap} 件"
                        ),
                        assignee=dispatcher,
                    )
                    conn.execute(
                        "UPDATE ppe_allocations SET follow_up_code=? WHERE id=?",
                        (fu["code"], sheet["id"]),
                    )
                    sheet["follow_up_code"] = fu["code"]
                    shortages.append(sheet["code"])
                    follow_ups.append(fu)
                self._add_event(
                    conn,
                    action="批量派发",
                    allocation_code=sheet["code"],
                    work_order_code=wo["code"],
                    batch_code=batch_code,
                    actor=dispatcher,
                    to_party=sheet.get("current_claimant"),
                    size=item["size"],
                    qty=item["qty"],
                    detail={
                        "source_module": source_module,
                        "source_id": wo.get("source_id"),
                        "vehicle": wo.get("vehicle"),
                        "dispatch_foreman": sheet.get("dispatch_foreman"),
                        "shortage": shortage,
                        "follow_up_code": fu["code"] if fu else None,
                    },
                )
                allocations.append(sheet)

            message = (
                f"批量派发完成：批次 {batch_code}，共生成 {len(allocations)} 张逐工单领用配单"
            )
            if shortages:
                message += (
                    f"；其中 {len(shortages)} 张尺码库存不足（{ '、'.join(shortages) }），"
                    "已留下单独续领/改派入口"
                )
            return ok_result(
                message,
                {
                    "batch": batch,
                    "allocations": allocations,
                    "shortages": shortages,
                    "follow_ups": follow_ups,
                },
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="batch-dispatch")

    # ── 出库登记（应急物资席） ────────────────────────────────────────────

    def outbound(
        self,
        allocation_code: str,
        *,
        actor: str | None = "应急物资席",
        size: str | None = None,
        quantity: int | None = None,
        remark: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            sheet_row = self._get_sheet(conn, allocation_code)
            if sheet_row is None:
                return fail_result(f"领用配单 {allocation_code} 不存在", "NOT_FOUND")
            return self._do_outbound(
                conn, sheet_row, actor=actor, size=size, quantity=quantity, remark=remark
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="outbound")

    def _do_outbound(
        self,
        conn: sqlite3.Connection,
        sheet_row: sqlite3.Row,
        *,
        actor: str | None,
        size: str | None,
        quantity: int | None,
        remark: str | None,
    ) -> dict[str, Any]:
        sheet = self._sheet_view(conn, sheet_row)
        code = sheet["code"]
        material = sheet["material"] or MATERIAL
        try:
            qty = int(quantity) if quantity not in (None, "") else int(sheet["quantity"])
        except (TypeError, ValueError):
            return fail_result("出库数量必须是整数", "VALIDATION")
        if qty <= 0:
            return fail_result("出库数量必须大于 0", "VALIDATION")

        requested_size = norm_size(sheet["size"])
        submitted_size = norm_size(size) if size not in (None, "") else requested_size
        if submitted_size != requested_size:
            self._add_event(
                conn,
                action="出库核验拒绝",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                size=submitted_size,
                qty=qty,
                result="rejected",
                detail={
                    "expected_size": requested_size,
                    "submitted_size": submitted_size,
                    "reason": "登记尺码与配单尺码及关联工单不一致",
                },
            )
            return fail_result(
                f"出库核验未通过：配单 {code} 关联工单 {sheet['work_order_code']} 核准尺码为 "
                f"{requested_size}，本次登记尺码为 {submitted_size}；请核对尺码与工单后重新提交",
                "SIZE_MISMATCH",
                {"allocation": sheet, "expected_size": requested_size, "submitted_size": submitted_size},
            )

        wo = conn.execute(
            "SELECT * FROM ppe_work_orders WHERE code=?", (sheet["work_order_code"],)
        ).fetchone()
        if wo is None:
            return fail_result(
                f"配单 {code} 未关联有效工单 {sheet['work_order_code']}，不能办理出库",
                "WORK_ORDER_MISSING",
                {"allocation": sheet},
            )

        if sheet["outbound_record_id"]:
            existing = conn.execute(
                "SELECT * FROM ppe_records WHERE id=?", (sheet["outbound_record_id"],)
            ).fetchone()
            self._add_event(
                conn,
                action="出库重复提交拦截",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                size=submitted_size,
                qty=qty,
                result="rejected",
                detail={
                    "existing_outbound_code": existing["code"] if existing else None,
                    "reason": "同一配单对原领用重复提交出库",
                },
            )
            return fail_result(
                f"配单 {code} 已凭出库单 {existing['code'] if existing else sheet['outbound_record_id']} "
                "完成出库登记；对原领用的重复提交已拦截，库存不会重复扣减",
                "DUPLICATE_OUTBOUND",
                {
                    "allocation": sheet,
                    "existing_record": dict(existing) if existing else None,
                },
            )

        stock = self._stock_row(conn, material, submitted_size)
        if stock["on_hand"] < qty:
            fu = self._ensure_follow_up(
                conn,
                kind="续领",
                work_order_code=wo["code"],
                allocation_code=code,
                vehicle=sheet.get("vehicle"),
                size=submitted_size,
                qty=qty - stock["on_hand"],
                reason=(
                    f"出库登记时 {submitted_size} 码库存不足：工单 {wo['code']} 需 {qty} 件，"
                    f"仓库实有 {stock['on_hand']} 件"
                ),
            )
            conn.execute(
                "UPDATE ppe_allocations SET status='缺货待补', follow_up_code=?, updated_at=? "
                "WHERE id=?",
                (fu["code"], now_str(), sheet["id"]),
            )
            self._add_event(
                conn,
                action="出库缺货",
                allocation_code=code,
                work_order_code=wo["code"],
                actor=actor,
                size=submitted_size,
                qty=qty,
                result="rejected",
                detail={"stock_on_hand": stock["on_hand"], "follow_up_code": fu["code"]},
            )
            return fail_result(
                f"{submitted_size} 码防护服库存不足（需 {qty} 件，实有 {stock['on_hand']} 件）；"
                f"工单 {wo['code']} 已保留单独续领入口 {fu['code']}，也可改派其他工单",
                "STOCK_SHORTAGE",
                {"follow_up": fu, "inventory": stock, "allocation": sheet},
            )

        ts = now_str()
        conn.execute(
            "UPDATE ppe_inventory SET on_hand=on_hand-?, issued=issued+?, updated_at=? "
            "WHERE material=? AND size=?",
            (qty, qty, ts, material, submitted_size),
        )
        self._ledger(
            conn,
            material=material,
            size=submitted_size,
            movement="出库",
            d_on_hand=-qty,
            d_issued=qty,
            ref_code=code,
            actor=actor,
            remark=remark or f"配单 {code} 出库至工单 {wo['code']}",
        )
        record_code = self._add_record(
            conn,
            kind="outbound",
            allocation_code=code,
            work_order_code=wo["code"],
            size=submitted_size,
            qty=qty,
            actor=actor,
            payload={
                "verified_size": submitted_size,
                "verified_work_order": wo["code"],
                "vehicle": sheet.get("vehicle"),
                "remark": remark,
            },
        )
        record = conn.execute("SELECT * FROM ppe_records WHERE code=?", (record_code,)).fetchone()
        new_status = "已签领" if sheet["claim_record_id"] else "已出库"
        conn.execute(
            "UPDATE ppe_allocations SET outbound_record_id=?, status=?, updated_at=? WHERE id=?",
            (record["id"], new_status, ts, sheet["id"]),
        )
        self._add_event(
            conn,
            action="出库登记",
            allocation_code=code,
            work_order_code=wo["code"],
            batch_code=sheet.get("batch_code"),
            actor=actor,
            size=submitted_size,
            qty=qty,
            detail={
                "outbound_code": record_code,
                "verified_work_order": wo["code"],
                "verified_size": submitted_size,
                "vehicle": sheet.get("vehicle"),
            },
        )
        fresh = self._sheet_view(conn, self._get_sheet(conn, code))
        fresh_stock = self._stock_row(conn, material, submitted_size)
        return ok_result(
            f"出库登记成功：{material} {submitted_size}×{qty}，出库单 {record_code}；"
            f"已核验尺码与关联工单 {wo['code']}",
            {"allocation": fresh, "record": dict(record), "inventory": fresh_stock},
        )

    # ── 领用签字 / 签领 ──────────────────────────────────────────────────

    def sign(
        self,
        allocation_code: str,
        *,
        signer: str | None = None,
        actor: str | None = None,
        signature: str | None = None,
        note: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            sheet_row = self._get_sheet(conn, allocation_code)
            if sheet_row is None:
                return fail_result(f"领用配单 {allocation_code} 不存在", "NOT_FOUND")
            return self._do_sign(
                conn, sheet_row, signer=signer, actor=actor or signer,
                signature=signature, note=note,
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="sign")

    def _do_sign(
        self,
        conn: sqlite3.Connection,
        sheet_row: sqlite3.Row,
        *,
        signer: str | None,
        actor: str | None,
        signature: str | None = None,
        note: str | None = None,
        via_handover_code: str | None = None,
    ) -> dict[str, Any]:
        sheet = self._sheet_view(conn, sheet_row)
        code = sheet["code"]
        signer = (signer or "").strip()
        if not signer:
            return fail_result("领用签字缺少签字人姓名", "VALIDATION")

        fully_returned = sheet["returned_qty"] >= sheet["quantity"] and sheet["returned_qty"] > 0
        if sheet["status"] == "已归还" or fully_returned:
            fu = self._ensure_follow_up(
                conn,
                kind="续领",
                work_order_code=sheet["work_order_code"],
                allocation_code=code,
                vehicle=sheet.get("vehicle"),
                size=sheet["size"],
                qty=sheet["quantity"] - sheet["returned_qty"],
                reason=f"配单 {code} 的防护服已归还入库，工单 {sheet['work_order_code']} 仍需防护，需续领或改派",
            )
            conn.execute(
                "UPDATE ppe_allocations SET follow_up_code=? WHERE id=?", (fu["code"], sheet["id"])
            )
            self._add_event(
                conn,
                action="签领冲突拦截",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                signer=signer,
                result="rejected",
                detail={"reason": "配单已归还，不能再产生归属", "follow_up_code": fu["code"]},
            )
            return fail_result(
                f"配单 {code} 的防护服已归还入库，同一套衣服不能再次签领归属；"
                f"已为工单 {sheet['work_order_code']} 留下续领入口 {fu['code']}（也可改派）",
                "CONFLICT_RETURNED",
                {"follow_up": fu, "allocation": sheet},
            )

        if sheet["status"] == "缺货待补":
            fu_code = sheet.get("follow_up_code")
            return fail_result(
                f"配单 {code} 处于缺货待补状态，尚无可用防护服签领；请先处理续领/改派入口"
                f"（{fu_code or '待生成'}）",
                "STOCK_SHORTAGE",
                {"allocation": sheet},
            )

        if sheet["claim_record_id"]:
            existing = conn.execute(
                "SELECT * FROM ppe_records WHERE id=?", (sheet["claim_record_id"],)
            ).fetchone()
            self._add_event(
                conn,
                action="重复签领拦截",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                signer=signer,
                result="rejected",
                detail={
                    "existing_sign_code": existing["code"] if existing else None,
                    "existing_signer": existing["actor"] if existing else None,
                    "reason": "同一配单已有唯一有效领用签领",
                },
            )
            return fail_result(
                f"配单 {code} 已有有效领用签字（{existing['code'] if existing else ''}，"
                f"签字人 {existing['actor'] if existing else sheet.get('current_claimant')}）；"
                "同一套衣服只有一个有效签领，重复签字已拦截。领班变更请走「领班变更交接」",
                "DUPLICATE_SIGN",
                {"allocation": sheet, "existing_sign": dict(existing) if existing else None},
            )

        record_code = self._add_record(
            conn,
            kind="sign",
            allocation_code=code,
            work_order_code=sheet["work_order_code"],
            size=sheet["size"],
            qty=sheet["quantity"],
            actor=signer,
            payload={
                "signature": signature or f"{signer} 电子签字",
                "note": note,
                "via_handover_code": via_handover_code,
                "dispatch_foreman": sheet.get("dispatch_foreman"),
            },
        )
        record = conn.execute("SELECT * FROM ppe_records WHERE code=?", (record_code,)).fetchone()
        ts = now_str()
        conn.execute(
            "UPDATE ppe_allocations SET claim_record_id=?, current_claimant=?, "
            "ownership_active=1, status='已签领', updated_at=? WHERE id=?",
            (record["id"], signer, ts, sheet["id"]),
        )
        conn.execute(
            "UPDATE ppe_work_orders SET claimant=COALESCE(claimant, ?), updated_at=? WHERE code=?",
            (signer, ts, sheet["work_order_code"]),
        )
        self._add_event(
            conn,
            action="领用签字",
            allocation_code=code,
            work_order_code=sheet["work_order_code"],
            batch_code=sheet.get("batch_code"),
            actor=actor or signer,
            signer=signer,
            to_party=signer,
            size=sheet["size"],
            qty=sheet["quantity"],
            detail={
                "sign_code": record_code,
                "signature": signature or f"{signer} 电子签字",
                "via_handover_code": via_handover_code,
                "note": note,
            },
        )
        fresh = self._sheet_view(conn, self._get_sheet(conn, code))
        return ok_result(
            f"签领成功：配单 {code}（{sheet['size']} 码）已由 {signer} 签字确认，"
            f"归属工单 {sheet['work_order_code']}，签领凭据 {record_code}",
            {"allocation": fresh, "record": dict(record)},
        )

    # ── 拆包登记（已拆包状态可沿凭据核对） ───────────────────────────────

    def unpack(
        self,
        allocation_code: str,
        *,
        actor: str | None = "领用人",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            sheet_row = self._get_sheet(conn, allocation_code)
            if sheet_row is None:
                return fail_result(f"领用配单 {allocation_code} 不存在", "NOT_FOUND")
            sheet = self._sheet_view(conn, sheet_row)
            if sheet["unpacked"]:
                prior = conn.execute(
                    "SELECT * FROM ppe_records WHERE allocation_code=? AND kind='unpack' "
                    "ORDER BY id DESC LIMIT 1",
                    (allocation_code,),
                ).fetchone()
                return ok_result(
                    f"配单 {allocation_code} 已登记拆包（{prior['code'] if prior else ''}），"
                    "不重复登记",
                    {"allocation": sheet, "record": dict(prior) if prior else None, "already": True},
                )
            record_code = self._add_record(
                conn,
                kind="unpack",
                allocation_code=allocation_code,
                work_order_code=sheet["work_order_code"],
                size=sheet["size"],
                qty=sheet["quantity"],
                actor=actor,
                payload={"note": "防护服包装已拆封检查"},
            )
            conn.execute(
                "UPDATE ppe_allocations SET unpacked=1, updated_at=? WHERE id=?",
                (now_str(), sheet["id"]),
            )
            self._add_event(
                conn,
                action="拆包登记",
                allocation_code=allocation_code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                size=sheet["size"],
                qty=sheet["quantity"],
                detail={"unpack_code": record_code},
            )
            fresh = self._sheet_view(conn, self._get_sheet(conn, allocation_code))
            return ok_result(
                f"拆包已登记：配单 {allocation_code} 的 {sheet['size']} 码防护服已拆包，"
                f"凭据 {record_code}",
                {"allocation": fresh, "record": dict(
                    conn.execute("SELECT * FROM ppe_records WHERE code=?", (record_code,)).fetchone()
                )},
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="unpack")

    # ── 归还登记（按实际尺码回补，尺码隔离） ──────────────────────────────

    def return_suit(
        self,
        allocation_code: str,
        *,
        actor: str | None = "应急物资席",
        size: str | None = None,
        quantity: int | None = None,
        condition: str | None = None,
        remark: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            sheet_row = self._get_sheet(conn, allocation_code)
            if sheet_row is None:
                return fail_result(f"领用配单 {allocation_code} 不存在", "NOT_FOUND")
            return self._do_return(
                conn, sheet_row, actor=actor, size=size, quantity=quantity,
                condition=condition, remark=remark,
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="return")

    def _do_return(
        self,
        conn: sqlite3.Connection,
        sheet_row: sqlite3.Row,
        *,
        actor: str | None,
        size: str | None,
        quantity: int | None,
        condition: str | None,
        remark: str | None,
    ) -> dict[str, Any]:
        sheet = self._sheet_view(conn, sheet_row)
        code = sheet["code"]
        material = sheet["material"] or MATERIAL
        try:
            qty = int(quantity) if quantity not in (None, "") else 1
        except (TypeError, ValueError):
            return fail_result("归还数量必须是整数", "VALIDATION")
        if qty <= 0:
            return fail_result("归还数量必须大于 0", "VALIDATION")

        actual_size = norm_size(size) if size not in (None, "") else norm_size(sheet["size"])
        if not actual_size:
            return fail_result("归还缺少实际尺码", "VALIDATION")

        if not sheet["outbound_record_id"]:
            self._add_event(
                conn,
                action="归还拦截",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                size=actual_size,
                qty=qty,
                result="rejected",
                detail={"reason": "配单尚无出库凭据，不能登记归还（防止虚增库存）"},
            )
            return fail_result(
                f"归还登记须凭出库凭据：配单 {code} 尚未完成出库登记，不能办理归还；"
                "请先由应急物资席完成出库登记",
                "RETURN_WITHOUT_OUTBOUND",
                {"allocation": sheet},
            )

        already_returned = int(sheet["returned_qty"])
        if already_returned + qty > int(sheet["quantity"]):
            self._add_event(
                conn,
                action="归还超量拦截",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                size=actual_size,
                qty=qty,
                result="rejected",
                detail={"quantity": sheet["quantity"], "already_returned": already_returned},
            )
            return fail_result(
                f"归还数量超出配单范围：配单 {code} 共 {sheet['quantity']} 件，"
                f"已归还 {already_returned} 件，本次最多可还 "
                f"{int(sheet['quantity']) - already_returned} 件",
                "RETURN_OVER_QTY",
                {"allocation": sheet},
            )

        stock = self._stock_row(conn, material, actual_size)
        ts = now_str()
        conn.execute(
            "UPDATE ppe_inventory SET on_hand=on_hand+?, issued=issued-?, returned=returned+?, "
            "updated_at=? WHERE material=? AND size=?",
            (qty, qty, qty, ts, material, actual_size),
        )
        refreshed = self._stock_row(conn, material, actual_size)
        if refreshed["issued"] < 0:
            # 理论上由配单归还上限保证不会发生；发生则回滚由事务处理。
            raise PpeError(f"{actual_size} 码在外数量异常，归还已中止", "LEDGER_ERROR")
        self._ledger(
            conn,
            material=material,
            size=actual_size,
            movement="归还",
            d_on_hand=qty,
            d_issued=-qty,
            d_returned=qty,
            ref_code=code,
            actor=actor,
            remark=remark or f"工单 {sheet['work_order_code']} 实际退回 {actual_size} 码",
        )
        record_code = self._add_record(
            conn,
            kind="return",
            allocation_code=code,
            work_order_code=sheet["work_order_code"],
            size=actual_size,
            qty=qty,
            actor=actor,
            payload={
                "requested_size": sheet["size"],
                "actual_return_size": actual_size,
                "condition": condition,
                "remark": remark,
                "vehicle": sheet.get("vehicle"),
            },
        )
        record = conn.execute("SELECT * FROM ppe_records WHERE code=?", (record_code,)).fetchone()
        new_returned = already_returned + qty
        full = new_returned >= int(sheet["quantity"])
        new_status = "已归还" if full else "部分归还"
        ownership_active = 0 if full else int(sheet["ownership_active"])
        conn.execute(
            "UPDATE ppe_allocations SET returned_qty=?, status=?, ownership_active=?, "
            "updated_at=? WHERE id=?",
            (new_returned, new_status, ownership_active, ts, sheet["id"]),
        )
        self._add_event(
            conn,
            action="归还登记",
            allocation_code=code,
            work_order_code=sheet["work_order_code"],
            batch_code=sheet.get("batch_code"),
            actor=actor,
            size=actual_size,
            qty=qty,
            result="success",
            detail={
                "return_code": record_code,
                "actual_size": actual_size,
                "requested_size": sheet["size"],
                "condition": condition,
                "full_return": full,
                "size_isolation": f"仅回补 {actual_size} 码库存，同车其他尺码库存不变",
            },
        )
        fresh = self._sheet_view(conn, self._get_sheet(conn, code))
        fresh_stock = self._stock_row(conn, material, actual_size)
        return ok_result(
            f"归还登记完成：工单 {sheet['work_order_code']} 凭配单 {code} 实际退回 "
            f"{material} {actual_size}×{qty}（归还单 {record_code}），{actual_size} 码库存已回补；"
            "同车其他尺码库存不受影响",
            {"allocation": fresh, "record": dict(record), "inventory": fresh_stock},
        )

    # ── 领班变更 / 换领用人：签字交接 ─────────────────────────────────────

    def change_claimant(
        self,
        allocation_code: str,
        *,
        to_claimant: str | None = None,
        from_claimant: str | None = None,
        actor: str | None = None,
        old_signature: str | None = None,
        new_signature: str | None = None,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            sheet_row = self._get_sheet(conn, allocation_code)
            if sheet_row is None:
                return fail_result(f"领用配单 {allocation_code} 不存在", "NOT_FOUND")
            return self._do_change_claimant(
                conn,
                sheet_row,
                to_claimant=to_claimant,
                from_claimant=from_claimant,
                actor=actor,
                old_signature=old_signature,
                new_signature=new_signature,
                reason=reason,
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="change-claimant")

    def _do_change_claimant(
        self,
        conn: sqlite3.Connection,
        sheet_row: sqlite3.Row,
        *,
        to_claimant: str | None,
        from_claimant: str | None,
        actor: str | None,
        old_signature: str | None,
        new_signature: str | None,
        reason: str | None,
    ) -> dict[str, Any]:
        sheet = self._sheet_view(conn, sheet_row)
        code = sheet["code"]
        new_party = (to_claimant or "").strip()
        if not new_party:
            return fail_result("领班变更交接缺少新领用人/新领班姓名", "VALIDATION")
        old_party = (
            (from_claimant or "").strip()
            or sheet.get("current_claimant")
            or sheet.get("dispatch_foreman")
            or "原领班"
        )

        fully_returned = sheet["returned_qty"] >= sheet["quantity"] and sheet["returned_qty"] > 0
        if sheet["status"] == "已归还" or fully_returned:
            fu = self._ensure_follow_up(
                conn,
                kind="续领",
                work_order_code=sheet["work_order_code"],
                allocation_code=code,
                vehicle=sheet.get("vehicle"),
                size=sheet["size"],
                qty=max(1, sheet["quantity"] - sheet["returned_qty"]),
                reason=(
                    f"工单 {sheet['work_order_code']} 更换领班（{old_party} → {new_party}）时，"
                    f"配单 {code} 的防护服已归还入库，交接不能成立，需为新领班续领或改派"
                ),
                assignee=new_party,
            )
            conn.execute(
                "UPDATE ppe_allocations SET follow_up_code=? WHERE id=?", (fu["code"], sheet["id"])
            )
            self._add_event(
                conn,
                action="交接冲突拦截",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor,
                signer=new_party,
                from_party=old_party,
                to_party=new_party,
                result="rejected",
                detail={"reason": "争议防护服已归还，不能产生第二个归属", "follow_up_code": fu["code"]},
            )
            return fail_result(
                f"签字交接被拦截：配单 {code} 的防护服已归还入库，若同时交接会让同一套衣服"
                f"出现两个归属；已为工单 {sheet['work_order_code']}（新领班 {new_party}）"
                f"留下续领入口 {fu['code']}，也可改派",
                "CONFLICT_SUIT_RETURNED",
                {"follow_up": fu, "allocation": sheet},
            )

        if sheet["status"] == "缺货待补":
            return fail_result(
                f"配单 {code} 缺货待补，领班交接前请先通过续领/改派入口补齐防护服",
                "STOCK_SHORTAGE",
                {"allocation": sheet},
            )

        hand_code = self._add_record(
            conn,
            kind="handover",
            allocation_code=code,
            work_order_code=sheet["work_order_code"],
            size=sheet["size"],
            qty=sheet["quantity"],
            actor=actor or old_party,
            payload={
                "from_claimant": old_party,
                "to_claimant": new_party,
                "old_signature": old_signature or f"{old_party} 交接签字",
                "new_signature": new_signature or f"{new_party} 交接签字",
                "reason": reason or "工单更换领班，签字交接",
            },
        )
        hand_record = conn.execute(
            "SELECT * FROM ppe_records WHERE code=?", (hand_code,)
        ).fetchone()
        ts = now_str()

        # 若此前没有有效领用签领（交接即首次认领），交接新签字同时确立唯一签领；
        # 若前一班已签收，则原 SIGN 凭据保持唯一有效，交接只转移当前归属快照。
        sign_code: str | None = None
        if not sheet["claim_record_id"]:
            sign_code = self._add_record(
                conn,
                kind="sign",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                size=sheet["size"],
                qty=sheet["quantity"],
                actor=new_party,
                payload={
                    "signature": new_signature or f"{new_party} 电子签字",
                    "via_handover_code": hand_code,
                },
            )
            sign_record = conn.execute(
                "SELECT * FROM ppe_records WHERE code=?", (sign_code,)
            ).fetchone()
            conn.execute(
                "UPDATE ppe_allocations SET claim_record_id=?, ownership_active=1, status='已签领' "
                "WHERE id=?",
                (sign_record["id"], sheet["id"]),
            )
            self._add_event(
                conn,
                action="领用签字",
                allocation_code=code,
                work_order_code=sheet["work_order_code"],
                actor=actor or new_party,
                signer=new_party,
                to_party=new_party,
                size=sheet["size"],
                qty=sheet["quantity"],
                detail={"sign_code": sign_code, "via_handover_code": hand_code, "via": "handover"},
            )

        conn.execute(
            "UPDATE ppe_allocations SET current_claimant=?, handover_count=handover_count+1, "
            "updated_at=? WHERE id=?",
            (new_party, ts, sheet["id"]),
        )
        conn.execute(
            "UPDATE ppe_work_orders SET foreman=?, claimant=?, updated_at=? WHERE code=?",
            (new_party, new_party, ts, sheet["work_order_code"]),
        )
        self._add_event(
            conn,
            action="领班变更交接",
            allocation_code=code,
            work_order_code=sheet["work_order_code"],
            batch_code=sheet.get("batch_code"),
            actor=actor,
            signer=new_party,
            from_party=old_party,
            to_party=new_party,
            size=sheet["size"],
            qty=sheet["quantity"],
            detail={
                "handover_code": hand_code,
                "old_signature": old_signature or f"{old_party} 交接签字",
                "new_signature": new_signature or f"{new_party} 交接签字",
                "reason": reason or "工单更换领班，签字交接",
                "original_claim_code": (
                    conn.execute(
                        "SELECT code FROM ppe_records WHERE id=?", (sheet["claim_record_id"],)
                    ).fetchone()["code"]
                    if sheet["claim_record_id"]
                    else sign_code
                ),
                "prior_unpacked": bool(sheet["unpacked"]),
                "prior_returned_qty": sheet["returned_qty"],
            },
        )
        fresh = self._sheet_view(conn, self._get_sheet(conn, code))
        return ok_result(
            f"领班变更交接已登记：工单 {sheet['work_order_code']} 领用人由 {old_party} 变更为 "
            f"{new_party}（交接凭据 {hand_code}）；前一班的签收、拆包与归还记录仍可沿原配单 "
            f"{code} 的凭据逐笔核对，本单有效领用签领仍为 {fresh['effective_claim_count']} 条",
            {"allocation": fresh, "handover_record": dict(hand_record), "sign_code": sign_code},
        )

    # ── 续领 / 改派（缺货工单的单独入口） ────────────────────────────────

    def reclaim(
        self,
        allocation_code: str,
        *,
        size: str | None = None,
        quantity: int | None = None,
        reason: str | None = None,
        actor: str | None = "领班",
        claimant: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            source_row = self._get_sheet(conn, allocation_code)
            if source_row is None:
                return fail_result(f"来源配单 {allocation_code} 不存在", "NOT_FOUND")
            source = self._sheet_view(conn, source_row)
            new_size = norm_size(size) or source["size"]
            try:
                qty = int(quantity) if quantity not in (None, "") else int(source["quantity"])
            except (TypeError, ValueError):
                return fail_result("续领数量必须是整数", "VALIDATION")
            if qty <= 0:
                return fail_result("续领数量必须大于 0", "VALIDATION")

            ts = now_str()
            cur = conn.execute(
                "INSERT INTO ppe_batches(code, vehicle, dispatcher, source_module, item_count, "
                "remark, created_at) VALUES('', ?,?,?,1,?,?)",
                (
                    source.get("vehicle"),
                    actor,
                    "disinfect_work",
                    f"续领批次，来源配单 {allocation_code}；{reason or ''}",
                    ts,
                ),
            )
            batch_id = cur.lastrowid
            batch_code = f"BATCH-{today_compact()}-{batch_id:04d}"
            conn.execute("UPDATE ppe_batches SET code=? WHERE id=?", (batch_code, batch_id))

            wo = dict(
                conn.execute(
                    "SELECT * FROM ppe_work_orders WHERE code=?", (source["work_order_code"],)
                ).fetchone()
            )
            stock = self._stock_row(conn, source["material"] or MATERIAL, new_size)
            shortage = stock["on_hand"] < qty
            new_sheet = self._insert_sheet(
                conn,
                batch_code=batch_code,
                work_order=wo,
                size=new_size,
                quantity=qty,
                dispatch_foreman=source.get("dispatch_foreman"),
                claimant=claimant or source.get("current_claimant"),
                material=source["material"] or MATERIAL,
                status="缺货待补" if shortage else "已派发",
                source_allocation_code=allocation_code,
                remark=f"续领配单，来源 {allocation_code}；{reason or ''}",
            )
            fu = None
            if shortage:
                fu = self._ensure_follow_up(
                    conn,
                    kind="续领",
                    work_order_code=wo["code"],
                    allocation_code=new_sheet["code"],
                    vehicle=wo.get("vehicle"),
                    size=new_size,
                    qty=qty - stock["on_hand"],
                    reason=f"续领 {new_size} 码仍库存不足：需 {qty}，实有 {stock['on_hand']}",
                    assignee=claimant,
                )
                conn.execute(
                    "UPDATE ppe_allocations SET follow_up_code=? WHERE id=?",
                    (fu["code"], new_sheet["id"]),
                )
                new_sheet["follow_up_code"] = fu["code"]

            if source.get("follow_up_code"):
                conn.execute(
                    "UPDATE ppe_follow_ups SET status=?, resolution=?, resolved_at=? WHERE code=? "
                    "AND status=?",
                    (
                        FOLLOW_UP_DONE,
                        f"已发起续领配单 {new_sheet['code']}",
                        ts,
                        source["follow_up_code"],
                        FOLLOW_UP_OPEN,
                    ),
                )
            self._add_event(
                conn,
                action="续领发起",
                allocation_code=allocation_code,
                work_order_code=wo["code"],
                actor=actor,
                size=new_size,
                qty=qty,
                detail={"new_allocation_code": new_sheet["code"], "reason": reason},
            )
            self._add_event(
                conn,
                action="批量派发",
                allocation_code=new_sheet["code"],
                work_order_code=wo["code"],
                batch_code=batch_code,
                actor=actor,
                to_party=new_sheet.get("current_claimant"),
                size=new_size,
                qty=qty,
                detail={"source_allocation_code": allocation_code, "via": "续领"},
            )
            return ok_result(
                f"续领入口已处理：工单 {wo['code']} 生成续领配单 {new_sheet['code']}"
                f"（{new_size}×{qty}），与原配单 {allocation_code} 关联可追溯",
                {
                    "allocation": new_sheet,
                    "source_allocation": source,
                    "batch_code": batch_code,
                    "follow_up": fu,
                },
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="reclaim")

    def reassign(
        self,
        allocation_code: str,
        *,
        target_work_order_code: str | None = None,
        target_claimant: str | None = None,
        target_vehicle: str | None = None,
        reason: str | None = None,
        actor: str | None = "领班",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            source_row = self._get_sheet(conn, allocation_code)
            if source_row is None:
                return fail_result(f"配单 {allocation_code} 不存在", "NOT_FOUND")
            sheet = self._sheet_view(conn, source_row)
            target_code = (target_work_order_code or "").strip()
            new_party = (target_claimant or "").strip()
            new_vehicle = (target_vehicle or "").strip() or None
            if not target_code and not new_party and not new_vehicle:
                return fail_result(
                    "改派需要指定目标工单、目标领用人或目标车号中的至少一项", "VALIDATION"
                )

            origin_wo = sheet["work_order_code"]
            if target_code and target_code != origin_wo:
                self._upsert_work_order(
                    conn,
                    code=target_code,
                    vehicle=new_vehicle or sheet.get("vehicle"),
                    foreman=new_party,
                    claimant=new_party,
                )
                conn.execute(
                    "UPDATE ppe_allocations SET work_order_code=?, work_order_id="
                    "(SELECT id FROM ppe_work_orders WHERE code=?), vehicle=COALESCE(?, vehicle), "
                    "current_claimant=COALESCE(?, current_claimant), updated_at=? WHERE id=?",
                    (target_code, target_code, new_vehicle, new_party or None, now_str(), sheet["id"]),
                )
            else:
                conn.execute(
                    "UPDATE ppe_allocations SET vehicle=COALESCE(?, vehicle), "
                    "current_claimant=COALESCE(?, current_claimant), updated_at=? WHERE id=?",
                    (new_vehicle, new_party or None, now_str(), sheet["id"]),
                )
                if new_party:
                    conn.execute(
                        "UPDATE ppe_work_orders SET foreman=?, claimant=?, updated_at=? WHERE code=?",
                        (new_party, new_party, now_str(), origin_wo),
                    )

            record_code = self._add_record(
                conn,
                kind="reassign",
                allocation_code=allocation_code,
                work_order_code=target_code or origin_wo,
                size=sheet["size"],
                qty=sheet["quantity"],
                actor=actor,
                payload={
                    "from_work_order": origin_wo,
                    "to_work_order": target_code or origin_wo,
                    "from_vehicle": sheet.get("vehicle"),
                    "to_vehicle": new_vehicle or sheet.get("vehicle"),
                    "target_claimant": new_party,
                    "reason": reason,
                },
            )
            if sheet.get("follow_up_code"):
                conn.execute(
                    "UPDATE ppe_follow_ups SET status=?, resolution=?, resolved_at=? WHERE code=? "
                    "AND status=?",
                    (
                        FOLLOW_UP_DONE,
                        f"已改派至工单 {target_code or origin_wo}"
                        + (f" / {new_party}" if new_party else ""),
                        now_str(),
                        sheet["follow_up_code"],
                        FOLLOW_UP_OPEN,
                    ),
                )
            self._add_event(
                conn,
                action="改派",
                allocation_code=allocation_code,
                work_order_code=target_code or origin_wo,
                actor=actor,
                to_party=new_party,
                size=sheet["size"],
                qty=sheet["quantity"],
                detail={
                    "reassign_code": record_code,
                    "from_work_order": origin_wo,
                    "to_work_order": target_code or origin_wo,
                    "to_vehicle": new_vehicle,
                    "target_claimant": new_party,
                    "reason": reason,
                },
            )
            fresh = self._sheet_view(conn, self._get_sheet(conn, allocation_code))
            return ok_result(
                f"改派已登记：配单 {allocation_code} 由工单 {origin_wo} 改派至 "
                f"{target_code or origin_wo}"
                + (f"（领用人 {new_party}）" if new_party else "")
                + f"，改派凭据 {record_code}，原工单凭据链保留",
                {"allocation": fresh, "reassign_code": record_code},
            )

        return self._mutate(produce, idempotency_key=idempotency_key, scope="reassign")

    def cancel_follow_up(self, follow_up_code: str, *, actor: str | None = None) -> dict[str, Any]:
        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM ppe_follow_ups WHERE code=?", (follow_up_code,)
            ).fetchone()
            if row is None:
                return fail_result(f"待办 {follow_up_code} 不存在", "NOT_FOUND")
            if row["status"] != FOLLOW_UP_OPEN:
                return ok_result(f"待办 {follow_up_code} 已处理，无需取消", {"follow_up": dict(row)})
            conn.execute(
                "UPDATE ppe_follow_ups SET status='已取消', resolution='人工取消', resolved_at=? "
                "WHERE id=?",
                (now_str(), row["id"]),
            )
            self._add_event(
                conn,
                action="待办取消",
                allocation_code=row["allocation_code"],
                work_order_code=row["work_order_code"],
                actor=actor,
                detail={"follow_up_code": follow_up_code},
            )
            return ok_result(
                f"续领/改派待办 {follow_up_code} 已取消",
                {"follow_up": dict(conn.execute(
                    "SELECT * FROM ppe_follow_ups WHERE id=?", (row["id"],)
                ).fetchone())},
            )

        return self._mutate(produce, scope="follow-up-cancel")

    # ── 演练场景：甲乙丙 M/L/M ────────────────────────────────────────────

    SCENARIO_BATCH_CODE = "BATCH-JIAYIBING-SCENARIO"

    def load_scenario(self) -> dict[str, Any]:
        """一键载入题目中的甲乙丙演练场景（幂等）。

        仓库 M 码 2 件、L 码 1 件；甲工单要 M、乙工单要 L、丙工单要 M，
        三单同车。载入后完成：三单批量派发、三单出库登记、甲/丙签领、
        乙由前一班（乙-老领班）签收并拆包，停在「乙更换领班、交接与退回
        同时到达」之前，供验收脚本/页面按钮继续演练。
        """

        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            existing_batch = conn.execute(
                "SELECT * FROM ppe_batches WHERE code=?", (self.SCENARIO_BATCH_CODE,)
            ).fetchone()
            if existing_batch is not None:
                return ok_result("甲乙丙演练场景已存在，直接返回当前状态", self.scenario_state(conn))

            ts = now_str()
            for size, qty in (("M", 2), ("L", 1)):
                self._ensure_stock(conn, MATERIAL, size)
                conn.execute(
                    "UPDATE ppe_inventory SET on_hand=?, issued=0, returned=0, updated_at=? "
                    "WHERE material=? AND size=?",
                    (qty, ts, MATERIAL, size),
                )
                self._ledger(
                    conn,
                    material=MATERIAL,
                    size=size,
                    movement="场景初始化",
                    d_on_hand=qty,
                    ref_code=self.SCENARIO_BATCH_CODE,
                    actor="演练系统",
                    remark=f"甲乙丙场景初始库存：{size} 码 {qty} 件",
                )

            wo_a = self._upsert_work_order(
                conn, code="DW-JIA-01", vehicle="同车三组·应急消杀车07",
                title="甲工单：疫点A消毒作业（申请 M 码）", foreman="甲", claimant="甲",
                source_module="disinfect_work",
            )
            wo_b = self._upsert_work_order(
                conn, code="DW-YI-02", vehicle="同车三组·应急消杀车07",
                title="乙工单：疫点B消毒作业（申请 L 码，第二张工单）",
                foreman="乙-老领班", claimant="乙-老领班",
                source_module="disinfect_work",
            )
            wo_c = self._upsert_work_order(
                conn, code="DW-BING-03", vehicle="同车三组·应急消杀车07",
                title="丙工单：疫点C消毒作业（申请 M 码）", foreman="丙", claimant="丙",
                source_module="disinfect_work",
            )

            conn.execute(
                "INSERT INTO ppe_batches(code, vehicle, dispatcher, source_module, item_count, "
                "remark, created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    self.SCENARIO_BATCH_CODE,
                    "同车三组·应急消杀车07",
                    "周领班",
                    "disinfect_work",
                    3,
                    "甲乙丙 M/L/M 批量派发演练",
                    ts,
                ),
            )

            sheet_a = self._insert_sheet(
                conn, batch_code=self.SCENARIO_BATCH_CODE, work_order=wo_a, size="M",
                quantity=1, dispatch_foreman="周领班", claimant="甲",
                remark="甲要M",
            )
            sheet_b = self._insert_sheet(
                conn, batch_code=self.SCENARIO_BATCH_CODE, work_order=wo_b, size="L",
                quantity=1, dispatch_foreman="周领班", claimant="乙-老领班",
                remark="乙要L（车上第二张工单，即将更换领班）",
            )
            sheet_c = self._insert_sheet(
                conn, batch_code=self.SCENARIO_BATCH_CODE, work_order=wo_c, size="M",
                quantity=1, dispatch_foreman="周领班", claimant="丙",
                remark="丙要M",
            )
            for sheet, party in ((sheet_a, "甲"), (sheet_b, "乙"), (sheet_c, "丙")):
                self._add_event(
                    conn,
                    action="批量派发",
                    allocation_code=sheet["code"],
                    work_order_code=sheet["work_order_code"],
                    batch_code=self.SCENARIO_BATCH_CODE,
                    actor="周领班",
                    to_party=party,
                    size=sheet["size"],
                    qty=1,
                    detail={"scenario": "甲乙丙"},
                )

            # 应急物资席凭配单出库，逐单核验尺码与关联工单。
            for sheet, actor in (
                (sheet_a, "冯物资（应急物资席）"),
                (sheet_b, "冯物资（应急物资席）"),
                (sheet_c, "冯物资（应急物资席）"),
            ):
                row = self._get_sheet(conn, sheet["code"])
                r = self._do_outbound(
                    conn, row, actor=actor, size=sheet["size"], quantity=1,
                    remark="演练出库登记",
                )
                if not r["ok"]:
                    raise PpeError(f"场景初始化出库失败：{r['message']}", r["code"])

            # 甲、丙当场签领确认。
            for code, signer in (
                (sheet_a["code"], "甲"),
                (sheet_c["code"], "丙"),
            ):
                row = self._get_sheet(conn, code)
                r = self._do_sign(
                    conn, row, signer=signer, actor=signer,
                    signature=f"{signer} 手写签名（演练）",
                )
                if not r["ok"]:
                    raise PpeError(f"场景初始化签领失败：{r['message']}", r["code"])

            # 乙由前一班领班签收并已拆包；随后才发生换领班与退回的并发冲突。
            row_b = self._get_sheet(conn, sheet_b["code"])
            r = self._do_sign(
                conn, row_b, signer="乙-老领班", actor="乙-老领班",
                signature="乙-老领班 手写签名（前一班签收）",
            )
            if not r["ok"]:
                raise PpeError(f"场景乙前班签收失败：{r['message']}", r["code"])
            row_b = self._get_sheet(conn, sheet_b["code"])
            r = self._unpack_core(conn, row_b, actor="乙-老领班")
            if not r["ok"]:
                raise PpeError(f"场景乙拆包登记失败：{r['message']}", r["code"])

            return ok_result(
                "甲乙丙演练场景已就绪：库存 M×2、L×1；甲(M)、乙(L)、丙(M) 三单已派发并出库，"
                "甲丙已签领，乙由前一班签收且已拆包。可对乙配单并发提交「领班变更交接」与"
                "「退回一套」，随后重复提交乙的出库验证幂等拦截",
                self.scenario_state(conn),
            )

        return self._mutate(produce, scope="scenario-load")

    def _unpack_core(
        self, conn: sqlite3.Connection, sheet_row: sqlite3.Row, *, actor: str | None
    ) -> dict[str, Any]:
        """供场景初始化在同一事务内复用的拆包逻辑。"""
        sheet = self._sheet_view(conn, sheet_row)
        if sheet["unpacked"]:
            return ok_result("已拆包", {"allocation": sheet, "already": True})
        record_code = self._add_record(
            conn, kind="unpack", allocation_code=sheet["code"],
            work_order_code=sheet["work_order_code"], size=sheet["size"],
            qty=sheet["quantity"], actor=actor,
            payload={"note": "防护服包装已拆封检查"},
        )
        conn.execute(
            "UPDATE ppe_allocations SET unpacked=1, updated_at=? WHERE id=?",
            (now_str(), sheet["id"]),
        )
        self._add_event(
            conn, action="拆包登记", allocation_code=sheet["code"],
            work_order_code=sheet["work_order_code"], actor=actor,
            size=sheet["size"], qty=sheet["quantity"],
            detail={"unpack_code": record_code, "scenario": "乙前一班已拆包"},
        )
        fresh = self._sheet_view(conn, self._get_sheet(conn, sheet["code"]))
        return ok_result("拆包已登记", {"allocation": fresh})

    def scenario_state(self, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        own_conn = conn is None
        if own_conn:
            conn = self._connect()
        try:
            inventory = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_inventory ORDER BY material, size"
            ).fetchall()]
            sheets = [
                self._sheet_view(conn, r)
                for r in conn.execute(
                    "SELECT * FROM ppe_allocations WHERE batch_code=? ORDER BY id",
                    (self.SCENARIO_BATCH_CODE,),
                ).fetchall()
            ]
            wos = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_work_orders WHERE code IN ('DW-JIA-01','DW-YI-02','DW-BING-03') "
                "ORDER BY id"
            ).fetchall()]
            follow_ups = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_follow_ups ORDER BY id DESC"
            ).fetchall()]
            return {
                "scenario": "jia-yi-bing",
                "inventory": inventory,
                "work_orders": wos,
                "allocations": sheets,
                "follow_ups": follow_ups,
            }
        finally:
            if own_conn:
                conn.close()

    # ── 查询与审计 ────────────────────────────────────────────────────────

    def overview(self) -> dict[str, Any]:
        with self._connect() as conn:
            inventory = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_inventory ORDER BY material, size"
            ).fetchall()]
            sheet_counts = {status: 0 for status in SHEET_STATUSES}
            for row in conn.execute("SELECT status, COUNT(*) AS c FROM ppe_allocations GROUP BY status"):
                sheet_counts[row["status"]] = row["c"]
            total = conn.execute("SELECT COUNT(*) AS c FROM ppe_allocations").fetchone()["c"]
            open_fu = conn.execute(
                "SELECT COUNT(*) AS c FROM ppe_follow_ups WHERE status=?", (FOLLOW_UP_OPEN,)
            ).fetchone()["c"]
            recent = [dict(r) for r in conn.execute(
                "SELECT code, action, allocation_code, work_order_code, actor, signer, "
                "from_party, to_party, size, qty, result, created_at FROM ppe_events "
                "ORDER BY id DESC LIMIT 20"
            ).fetchall()]
            batches = conn.execute("SELECT COUNT(*) AS c FROM ppe_batches").fetchone()["c"]
        return {
            "inventory": inventory,
            "sheet_counts": sheet_counts,
            "total_allocations": total,
            "total_batches": batches,
            "open_follow_ups": open_fu,
            "recent_events": recent,
            "statuses": SHEET_STATUSES,
        }

    def inventory_list(self, material: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if material:
                rows = conn.execute(
                    "SELECT * FROM ppe_inventory WHERE material=? ORDER BY size", (material,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ppe_inventory ORDER BY material, size").fetchall()
            return [dict(r) for r in rows]

    def stock_ledger(self, material: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if material:
                rows = conn.execute(
                    "SELECT * FROM ppe_stock_ledger WHERE material=? ORDER BY id DESC LIMIT ?",
                    (material, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ppe_stock_ledger ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def list_work_orders(self, vehicle: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if vehicle:
                rows = conn.execute(
                    "SELECT * FROM ppe_work_orders WHERE vehicle LIKE ? ORDER BY id",
                    (f"%{vehicle}%",),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ppe_work_orders ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def list_batches(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_batches ORDER BY id DESC"
            ).fetchall()]

    def list_sheets(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> dict[str, Any]:
        page = max(1, int(page or 1))
        size = min(500, max(1, int(size or 20)))
        where: list[str] = []
        params: list[Any] = []
        for raw_key, raw_value in (filters or {}).items():
            key = str(raw_key).strip()
            value = str(raw_value or "").strip()
            column = SHEET_FILTER_COLUMNS.get(key) or SHEET_FILTER_COLUMNS.get(key.lower())
            if column and value:
                where.append(f"{column} LIKE ?")
                params.append(f"%{value}%")
        if status:
            where.append("status=?")
            params.append(str(status).strip())
        if keyword:
            kw = f"%{str(keyword).strip()}%"
            where.append(
                "(code LIKE ? OR work_order_code LIKE ? OR vehicle LIKE ? OR "
                "current_claimant LIKE ? OR dispatch_foreman LIKE ?)"
            )
            params.extend([kw, kw, kw, kw, kw])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS c FROM ppe_allocations{clause}", params
            ).fetchone()["c"]
            rows = conn.execute(
                f"SELECT * FROM ppe_allocations{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, size, (page - 1) * size],
            ).fetchall()
            items = [self._sheet_view(conn, r) for r in rows]
        return {"items": items, "total": total, "page": page, "size": size}

    def get_sheet_detail(self, code: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = self._get_sheet(conn, code)
            if row is None:
                return None
            allocation = self._sheet_view(conn, row)
            wo = conn.execute(
                "SELECT * FROM ppe_work_orders WHERE code=?", (allocation["work_order_code"],)
            ).fetchone()
            events = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_events WHERE allocation_code=? ORDER BY id", (code,)
            ).fetchall()]
            records = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_records WHERE allocation_code=? ORDER BY id", (code,)
            ).fetchall()]
            follow_ups = [dict(r) for r in conn.execute(
                "SELECT * FROM ppe_follow_ups WHERE allocation_code=? ORDER BY id", (code,)
            ).fetchall()]
        return {
            "allocation": allocation,
            "work_order": dict(wo) if wo else None,
            "events": events,
            "records": records,
            "follow_ups": follow_ups,
        }

    def get_sheet_row_by_id(self, sheet_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = self._get_sheet_by_id(conn, sheet_id)
            return self._sheet_view(conn, row) if row else None

    def list_events(
        self, *, allocation_code: str | None = None, work_order_code: str | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if allocation_code:
            clauses.append("allocation_code=?")
            params.append(allocation_code)
        if work_order_code:
            clauses.append("work_order_code=?")
            params.append(work_order_code)
        clause = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM ppe_events{clause} ORDER BY id DESC LIMIT ?", [*params, limit]
            ).fetchall()
            return [dict(r) for r in rows]

    def list_follow_ups(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM ppe_follow_ups WHERE status=? ORDER BY id DESC", (status,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ppe_follow_ups ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def audit_invariants(self) -> dict[str, Any]:
        """核对库存流水、归属唯一性与配单/凭据一致性，返回逐项检查结果。"""
        checks: list[dict[str, Any]] = []

        def add(name: str, ok: bool, detail: Any) -> None:
            checks.append({"name": name, "ok": bool(ok), "detail": detail})

        with self._connect() as conn:
            # 1. 库存桶与流水累计一致、不为负。
            ledger = {
                (r["material"], r["size"]): r
                for r in conn.execute(
                    "SELECT material, size, COALESCE(SUM(delta_on_hand),0) AS doh, "
                    "COALESCE(SUM(delta_issued),0) AS dis, COALESCE(SUM(delta_returned),0) AS dret "
                    "FROM ppe_stock_ledger GROUP BY material, size"
                ).fetchall()
            }
            stock_ok = True
            stock_detail = []
            for s in conn.execute("SELECT * FROM ppe_inventory").fetchall():
                key = (s["material"], s["size"])
                agg = ledger.get(key)
                exp_hand = agg["doh"] if agg else 0
                exp_issued = agg["dis"] if agg else 0
                exp_returned = agg["dret"] if agg else 0
                good = (
                    s["on_hand"] == exp_hand
                    and s["issued"] == exp_issued
                    and s["returned"] == exp_returned
                    and s["on_hand"] >= 0
                    and s["issued"] >= 0
                )
                stock_ok = stock_ok and good
                stock_detail.append({
                    "material": s["material"], "size": s["size"],
                    "on_hand": s["on_hand"], "ledger_on_hand": exp_hand,
                    "issued": s["issued"], "ledger_issued": exp_issued,
                    "returned": s["returned"], "ledger_returned": exp_returned,
                    "ok": good,
                })
            add("库存桶与流水一致且无负库存", stock_ok, stock_detail)

            # 2. 每张配单至多一条有效领用签领凭据、至多一条出库凭据。
            sign_counts = {
                r["allocation_code"]: r["c"]
                for r in conn.execute(
                    "SELECT allocation_code, COUNT(*) AS c FROM ppe_records WHERE kind='sign' "
                    "GROUP BY allocation_code"
                ).fetchall()
            }
            out_counts = {
                r["allocation_code"]: r["c"]
                for r in conn.execute(
                    "SELECT allocation_code, COUNT(*) AS c FROM ppe_records WHERE kind='outbound' "
                    "GROUP BY allocation_code"
                ).fetchall()
            }
            dup_sign = {k: v for k, v in sign_counts.items() if v > 1}
            dup_out = {k: v for k, v in out_counts.items() if v > 1}
            add("每张配单至多一条有效签领", not dup_sign, {"duplicates": dup_sign})
            add("每张配单至多一条出库凭据", not dup_out, {"duplicates": dup_out})

            # 3. 在外数量 == 各配单（数量-已还）之和（仅有出库凭据的配单）。
            expected_issued = conn.execute(
                "SELECT COALESCE(SUM(quantity - returned_qty),0) AS c FROM ppe_allocations "
                "WHERE outbound_record_id IS NOT NULL"
            ).fetchone()["c"]
            actual_issued = conn.execute(
                "SELECT COALESCE(SUM(issued),0) AS c FROM ppe_inventory"
            ).fetchone()["c"]
            add("在外件数与配单未还数量守恒", expected_issued == actual_issued,
                {"allocation_outstanding": expected_issued, "inventory_issued": actual_issued})

            # 4. 已全部归还的配单不得仍持有活跃归属。
            bad_owner = [
                r["code"] for r in conn.execute(
                    "SELECT code FROM ppe_allocations WHERE status='已归还' AND ownership_active=1"
                ).fetchall()
            ]
            add("已归还配单无活跃归属（一套衣服不出现两个归属）", not bad_owner,
                {"violations": bad_owner})

            # 5. 归还数量不超过配单数量。
            over_return = [
                r["code"] for r in conn.execute(
                    "SELECT code FROM ppe_allocations WHERE returned_qty > quantity"
                ).fetchall()
            ]
            add("归还数量不超过配单数量", not over_return, {"violations": over_return})

            # 6. 事件链完整：每张配单至少有派发事件。
            missing_event = [
                r["code"] for r in conn.execute(
                    "SELECT a.code AS code FROM ppe_allocations a LEFT JOIN ppe_events e "
                    "ON e.allocation_code=a.code AND e.action='批量派发' "
                    "WHERE e.id IS NULL"
                ).fetchall()
            ]
            add("每张配单都有派发凭据事件", not missing_event, {"violations": missing_event})

        all_ok = all(c["ok"] for c in checks)
        return {"ok": all_ok, "message": "全部归属与库存守恒检查通过" if all_ok else "存在守恒违规",
                "checks": checks}

    def reset_all(self, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            return fail_result("重置防护服工作流数据需要 confirm=true", "VALIDATION")

        def produce(conn: sqlite3.Connection) -> dict[str, Any]:
            for table in (
                "ppe_idempotency", "ppe_follow_ups", "ppe_events", "ppe_records",
                "ppe_allocations", "ppe_batches", "ppe_work_orders", "ppe_stock_ledger",
                "ppe_inventory",
            ):
                conn.execute(f"DELETE FROM {table}")
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ("
                "'ppe_inventory','ppe_stock_ledger','ppe_work_orders','ppe_batches',"
                "'ppe_allocations','ppe_records','ppe_events','ppe_follow_ups')"
            )
            return ok_result("防护服配单工作流数据已全部重置", {"reset": True})

        return self._mutate(produce, scope="reset")


# 进程级单例：路由、通用模块适配与验收脚本共用同一把锁和同一个库。
ppe_workflow = PpeWorkflow()
