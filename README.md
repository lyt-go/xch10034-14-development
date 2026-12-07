# 重大动物疫病防控系统

防疫员、检疫员和兽医主管共同管理养殖场免疫接种和疫情排查，记录抗体检测结果和扑杀处置，核验免疫密度后按防控方案启动应急响应。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/ppe.py       防护服配单工作流 /api/ppe/* 接口
│   ├── app/routers/disinfect_ppe.py  消毒灭源页批量派发别名入口
│   ├── app/ppe_workflow.py      防护服批量派发/配单/库存/并发/审计领域核心
│   ├── app/services/<key>.py    每个模块独立领域逻辑（含 ppe_allocation.py 适配）
│   ├── app/services/base.py     共享服务骨架
│   ├── app/store.py          SQLite 数据仓库与示例数据
│   ├── tests/               防护服场景 pytest（领域 + HTTP）
│   └── scripts/             甲乙丙验收脚本
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台（消毒页内嵌派发面板）
│   ├── src/views/PpeAllocationView.vue  防护服配单工作台
│   ├── src/components/PpeDispatchPanel.vue  消毒灭源页多选批量派发面板
│   ├── src/data/modules.ts              18个业务模块配置（含 ppe_allocation）
│   ├── src/api/              统一请求封装（含 ppe.ts）
│   └── vite.config.ts        dev server 配置（open: false）
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 养殖场登记 | `farm_register` | 场户档案 | 场户编号、场户名称、所在区域 |
| 疫苗管理 | `vaccine_manage` | 疫苗档案 | 疫苗名称、疫苗类型、生产厂家 |
| 免疫记录 | `immunity_record` | 免疫档案 | 关联场户、畜种、疫苗名称 |
| 抗体检测 | `antibody_test` | 检测报告 | 关联场户、样品编号、检测病种 |
| 疫情报告 | `outbreak_report` | 疫情档案 | 报告来源、疑似病种、发生场户 |
| 扑杀处置 | `cull_disposal` | 处置档案 | 关联疫情、扑杀畜种、扑杀数量 |
| 疫区划定 | `epidemic_zone` | 疫区档案 | 关联疫情、疫点范围、疫区范围 |
| 检疫监督 | `quarantine_check` | 检疫档案 | 检疫对象、检疫畜种、检疫数量 |
| 消毒灭源 | `disinfect_work` | 消毒记录 | 消毒对象、消毒范围、消毒药剂 |
| 流行病学调查 | `monitor_survey` | 流调档案 | 调查病种、调查区域、调查户数 |
| 应急物资 | `emergency_supply` | 物资档案 | 物资名称、物资类型、数量 |
| 人员培训 | `personnel_train` | 培训记录 | 培训主题、培训对象、培训讲师 |
| 实验室认证 | `lab_accredit` | 认证档案 | 实验室名称、认证项目、认证机构 |
| 信息报送 | `data_reporting` | 报送档案 | 报送单位、报送内容、报送时间 |
| 跨境联防 | `cross_border` | 联防档案 | 联防区域、参与单位、联防措施 |
| 扑杀补偿 | `compensation_fund` | 补偿档案 | 关联疫情、补偿对象、扑杀数量 |
| 风险评估 | `risk_assessment` | 评估报告 | 评估对象、评估病种、风险因素 |
| 年度总结 | `annual_summary` | 总结报告 | 总结年份、免疫密度、疫情次数 |

## 防护服批量派发与逐工单领用配单（新增）

消毒灭源原来只能逐条登记，缺少「同车消毒工单 → 防护服领用申请」的批量分发入口。
新增能力把**领班批量派发、逐工单配单、签领、出库登记、归还、领班变更交接、缺货续领/改派、
凭据审计**串成一条带并发保护的领域链路。

### 界面入口

- **消毒灭源页（`/disinfect_work`）**：表格上方新增「防护服批量派发 · 逐工单领用配单」面板
  （`frontend/src/components/PpeDispatchPanel.vue`）。领班勾选同车多张工单、逐单选择尺码、
  填写车号与派发领班后一键批量派发，一次生成一工单一张配单；库存不足的尺码当场标记
  「缺货待补」并生成续领/改派入口。
- **防护服配单工作台（`/ppe-allocations`，左侧导航「防护服配单」）**：
  `frontend/src/views/PpeAllocationView.vue` 提供按尺码库存、续领/改派待办队列、
  配单列表，以及出库登记、签领、拆包、归还、领班交接、续领、改派、凭据链抽屉、
  守恒审计和「载入甲乙丙演练场景」按钮。
- 配单同时注册为通用模块 `ppe_allocation`，可通过统一资源接口
  `/api/ppe_allocation` 与通用 WorkbenchView 访问（动作名仍为中文）。

### 后端实现

| 文件 | 职责 |
| --- | --- |
| `backend/app/ppe_workflow.py` | 领域核心：SQLite 表、按尺码库存与流水、配单状态机、幂等、并发串行化、事件/凭据、守恒审计、甲乙丙场景 |
| `backend/app/routers/ppe.py` | `/api/ppe/*` 工作流接口（含 `batch-dispatch` 请求体归一） |
| `backend/app/routers/disinfect_ppe.py` | 消毒灭源页别名入口 `POST /api/disinfect_work/batch-dispatch` |
| `backend/app/services/ppe_allocation.py` | 把配单适配到通用资源路由 `/api/ppe_allocation` |
| `backend/tests/test_ppe_domain.py`、`test_ppe_api.py` | 领域并发/守恒与 HTTP 契约测试（17 项） |
| `backend/scripts/acceptance_jia_yi_bing.py` | 题目「甲 M、乙 L、丙 M；库存 M2/L1」端到端验收脚本（含真实线程竞速） |

数据与主库共用 `WORKBENCH_DB`（默认 `backend/runtime/workbench.sqlite3`），
新增 `ppe_inventory / ppe_stock_ledger / ppe_work_orders / ppe_batches /
ppe_allocations / ppe_records / ppe_events / ppe_follow_ups / ppe_idempotency` 九张表。

### 主要接口（动作类接口统一返回 `{ ok, code, message, data }`，业务冲突为 HTTP 200 + `ok:false`）

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/ppe/batch-dispatch` | 批量派发； body `{vehicle, dispatcher, items:[{work_order_code, size, quantity, foreman, claimant}]}`，也支持 `{work_order_ids:[1,2,3], size_map:{"1":"M",...}}` |
| `POST /api/disinfect_work/batch-dispatch` | 消毒灭源页别名入口，参数同上 |
| `GET /api/ppe/allocations?status=&keyword=&page=&size=` | 配单分页列表（支持中文过滤字段） |
| `GET /api/ppe/allocations/{code}` / `.../events` | 配单详情 + 事件链/凭据 |
| `POST /api/ppe/allocations/{code}/outbound` | 应急物资出库登记；核验尺码与关联工单，重复提交拦截（`DUPLICATE_OUTBOUND`），支持 `idempotency_key` 重放 |
| `POST /api/ppe/allocations/{code}/sign` | 领用签字；同一配单唯一有效签领，重复签领返回 `DUPLICATE_SIGN` |
| `POST /api/ppe/allocations/{code}/unpack` | 已拆包登记 |
| `POST /api/ppe/allocations/{code}/return` | 归还登记；按**实际退回尺码**回补该尺码库存，同车其他尺码不变；超量/无出库凭据拦截 |
| `POST /api/ppe/allocations/{code}/change-claimant` | 领班变更/换领用人签字交接；前班签收等原凭据保留，不新增第二条领用签领 |
| `POST /api/ppe/allocations/{code}/reclaim` / `reassign` | 缺货工单的单独续领（生成关联新配单）/ 改派（关联到目标工单）入口 |
| `GET /api/ppe/follow-ups?status=待处理` | 续领/改派待办队列 |
| `POST /api/ppe/inventory/adjust` | 按尺码入库/盘点调整（`delta` 或 `set_on_hand`） |
| `GET /api/ppe/overview` / `GET /api/ppe/audit/invariants` | 工作台汇总 / 库存与归属守恒审计 |
| `POST /api/ppe/scenario/load` / `POST /api/ppe/reset` | 一键载入甲乙丙演练场景（幂等）/ 清空配单数据（需 `confirm:true`） |
| `POST /api/ppe_allocation/{id}/actions` | 通用模块动作：`出库登记/签领/拆包登记/归还登记/领班变更交接/续领/改派` |

### 并发与归属规则

- 所有写用例在进程内 `RLock` + SQLite `BEGIN IMMEDIATE` 事务内完成「读状态→校验→记账」，
  签字交接与退回同时到达也被串行化；同一套衣服不会同时处于「已归属工单」和「已回库可用」。
- 已领并确认的一套只归一张单：每张配单至多一条有效 `sign` 凭据；领班变更走独立 `handover`
  凭据并转移当前领用人快照，前一班的签收、拆包、归还仍沿原配单号事件链核对。
- 冲突结局按实际先序列化的一方生效：交接先通则交接成功、随后归还关闭归属；
  归还先通则交接被 `CONFLICT_SUIT_RETURNED` 拦截并自动留下续领/改派待办。
- 批次内同尺码按工单顺序累计分配（M 库存 2、M/L/M 三单恰好覆盖甲丙）；
  实际出库时再次校验库存，不足则配单转「缺货待补」并生成 `续领` 待办。
- 库存守恒由 `GET /api/ppe/audit/invariants` 逐项核对（流水累计=库存桶、
  在外数=配单未还数、已归还单无活跃归属等）。

### 验收与测试

```bash
cd backend
.venv/bin/python scripts/acceptance_jia_yi_bing.py   # 53 项断言，含 3 次重复竞速
.venv/bin/python -m pytest tests/ -q                # 17 项 pytest（领域 + HTTP）
```

前端类型检查与构建：

```bash
cd frontend
npm run typecheck
npm run build
```

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
