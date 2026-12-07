<template>
  <section class="page ppe-page" data-testid="ppe-allocation-page">
    <header class="page-head">
      <div>
        <h2>防护服配单工作台</h2>
        <p class="page-desc">
          消毒灭源领班批量派发后，这里按「逐工单领用配单」办理出库、签领、拆包与按实际尺码归还；
          领班变更走签字交接，缺货工单保留单独的续领 / 改派入口，全部动作沿原配单号留痕可核对。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" type="button" data-testid="ppe-load-scenario" @click="loadScenario">
          载入甲乙丙演练场景
        </button>
        <button class="btn" type="button" data-testid="ppe-audit" @click="runAudit">守恒审计</button>
        <button class="btn" type="button" data-testid="ppe-reload" @click="reloadAll">刷新</button>
        <button class="btn ghost" type="button" data-testid="ppe-reset" @click="resetAll">重置数据</button>
      </div>
    </header>

    <div v-if="banner" class="ppe-banner" :class="banner.ok ? 'ok' : 'error'" data-testid="ppe-banner">
      {{ banner.message }}
    </div>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">领用配单总数</span>
        <strong class="stat-value">{{ overview?.total_allocations ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">待处理续领/改派</span>
        <strong class="stat-value" :class="{ 'ppe-warn': (overview?.open_follow_ups ?? 0) > 0 }">
          {{ overview?.open_follow_ups ?? 0 }}
        </strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已签领</span>
        <strong class="stat-value">{{ overview?.sheet_counts['已签领'] ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已归还 / 部分归还</span>
        <strong class="stat-value">
          {{ (overview?.sheet_counts['已归还'] ?? 0) + (overview?.sheet_counts['部分归还'] ?? 0) }}
        </strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">缺货待补</span>
        <strong class="stat-value" :class="{ 'ppe-warn': (overview?.sheet_counts['缺货待补'] ?? 0) > 0 }">
          {{ overview?.sheet_counts['缺货待补'] ?? 0 }}
        </strong>
      </article>
    </div>

    <!-- 库存（按尺码） -->
    <div class="ppe-panel">
      <div class="ppe-panel-head">
        <h3>应急物资库存（防护服 · 按尺码记账）</h3>
        <button class="btn" type="button" data-testid="ppe-open-inventory" @click="openDialog('inventory')">
          入库 / 盘点调整
        </button>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>物资</th><th>尺码</th><th>仓库实有</th><th>已出库在外</th><th>累计归还</th><th>最近更新</th></tr>
          </thead>
          <tbody>
            <tr v-for="row in overview?.inventory ?? []" :key="`${row.material}-${row.size}`"
                :data-testid="`ppe-stock-${row.size}`">
              <td>{{ row.material }}</td>
              <td><strong>{{ row.size }}</strong></td>
              <td>{{ row.on_hand }}</td>
              <td>{{ row.issued }}</td>
              <td>{{ row.returned }}</td>
              <td>{{ row.updated_at ?? '—' }}</td>
            </tr>
            <tr v-if="!(overview?.inventory.length)"><td colspan="6" class="empty-state">尚无库存登记，可先载入演练场景或入库</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 续领 / 改派待办入口 -->
    <div class="ppe-panel">
      <div class="ppe-panel-head">
        <h3>缺货 / 冲突工单的单独入口（续领 · 改派）</h3>
        <select v-model="fuStatus" class="ppe-filter-select" data-testid="ppe-fu-status" @change="loadFollowUps">
          <option value="待处理">待处理</option>
          <option value="">全部</option>
          <option value="已处理">已处理</option>
          <option value="已取消">已取消</option>
        </select>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>入口号</th><th>类型</th><th>状态</th><th>工单</th><th>配单</th><th>尺码/数量</th><th>原因</th><th>处理</th></tr>
          </thead>
          <tbody>
            <tr v-for="fu in followUps" :key="fu.code" :data-testid="`ppe-fu-row-${fu.code}`">
              <td><code>{{ fu.code }}</code></td>
              <td><span class="ppe-badge" :class="fu.kind === '续领' ? 'shortage' : 'reassign'">{{ fu.kind }}</span></td>
              <td>{{ fu.status }}</td>
              <td>{{ fu.work_order_code }}</td>
              <td>
                <button class="link" type="button" :data-testid="`ppe-fu-sheet-${fu.code}`"
                        @click="openCredentialByCode(fu.allocation_code)">
                  {{ fu.allocation_code }}
                </button>
              </td>
              <td>{{ fu.size }} ×{{ fu.qty }}</td>
              <td class="ppe-reason-cell">{{ fu.reason }}</td>
              <td class="row-actions">
                <button v-if="fu.status === '待处理' && fu.allocation_code" class="link" type="button"
                        :data-testid="`ppe-fu-reclaim-${fu.code}`"
                        @click="openDialog('reclaim', sheetByCode(fu.allocation_code))">续领</button>
                <button v-if="fu.status === '待处理' && fu.allocation_code" class="link" type="button"
                        :data-testid="`ppe-fu-reassign-${fu.code}`"
                        @click="openDialog('reassign', sheetByCode(fu.allocation_code))">改派</button>
                <button v-if="fu.status === '待处理'" class="link" type="button"
                        :data-testid="`ppe-fu-cancel-${fu.code}`" @click="cancelFu(fu.code)">取消</button>
                <span v-else class="ppe-muted">{{ fu.resolution ?? '—' }}</span>
              </td>
            </tr>
            <tr v-if="!followUps.length"><td colspan="8" class="empty-state">没有待处理的续领 / 改派入口</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 配单列表 -->
    <form class="filter-bar" @submit.prevent="loadSheets">
      <label class="filter-item">
        <span>状态</span>
        <select v-model="filterStatus" data-testid="ppe-filter-status">
          <option value="">全部状态</option>
          <option v-for="status in overview?.statuses ?? []" :key="status" :value="status">{{ status }}</option>
        </select>
      </label>
      <label class="filter-item">
        <span>关键词（配单号/工单/车号/领用人）</span>
        <input v-model="keyword" data-testid="ppe-filter-keyword" placeholder="例如 DW-YI 或 乙" />
      </label>
      <button class="btn" type="submit" data-testid="ppe-query">查询</button>
      <button class="btn ghost" type="button" @click="resetFilters">重置</button>
    </form>

    <div class="table-scroll">
      <table class="data-table ppe-sheet-table">
        <thead>
          <tr>
            <th>配单号</th>
            <th>关联工单 / 车号</th>
            <th>尺码</th>
            <th>状态</th>
            <th>派发领班 / 当前领用人</th>
            <th>出库凭据</th>
            <th>签领 / 拆包 / 归还</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="sheet in sheets" :key="sheet.id" :data-testid="`ppe-sheet-row-${sheet.id}`" :data-status="sheet.status">
            <td><code>{{ sheet.code }}</code><div v-if="sheet.source_allocation_code" class="ppe-sub">续领自 {{ sheet.source_allocation_code }}</div></td>
            <td>
              <strong>{{ sheet.work_order_code }}</strong>
              <div class="ppe-sub">{{ sheet.vehicle ?? '—' }}</div>
            </td>
            <td><strong>{{ sheet.size }}</strong> ×{{ sheet.quantity }}</td>
            <td><span class="ppe-badge" :class="statusClass(sheet.status)">{{ sheet.status }}</span>
              <div v-if="sheet.follow_up_code" class="ppe-sub">{{ sheet.follow_up_code }}</div>
            </td>
            <td>
              <div>{{ sheet.dispatch_foreman ?? '—' }}</div>
              <div class="ppe-sub">当前：{{ sheet.current_claimant ?? '未签领' }}</div>
            </td>
            <td>
              <span v-if="sheet.outbound_record" class="ppe-ok-text">{{ sheet.outbound_record.code }}</span>
              <span v-else class="ppe-muted">未出库</span>
            </td>
            <td>
              有效签领 {{ sheet.effective_claim_count }}<br />
              <span :class="sheet.unpacked ? 'ppe-ok-text' : 'ppe-muted'">拆包{{ sheet.unpacked ? '已登记' : '否' }}</span>
              ／ 已还 {{ sheet.returned_qty }}
            </td>
            <td class="row-actions ppe-action-cell">
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-outbound`"
                      @click="openDialog('outbound', sheet)">出库登记</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-sign`"
                      @click="openDialog('sign', sheet)">签领</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-unpack`"
                      @click="quickUnpack(sheet)">拆包</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-return`"
                      @click="openDialog('return', sheet)">归还</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-handover`"
                      @click="openDialog('handover', sheet)">领班交接</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-reclaim`"
                      @click="openDialog('reclaim', sheet)">续领</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-reassign`"
                      @click="openDialog('reassign', sheet)">改派</button>
              <button class="link" type="button" :data-testid="`ppe-action-${sheet.id}-credential`"
                      @click="openCredential(sheet)">凭据链</button>
            </td>
          </tr>
          <tr v-if="!sheets.length"><td colspan="8" class="empty-state">暂无配单，请先在「消毒灭源」页多选工单批量派发</td></tr>
        </tbody>
      </table>
    </div>
    <footer class="page-foot">
      <span>共 {{ total }} 张配单（当前加载 {{ sheets.length }}）</span>
      <span v-if="audit" :class="audit.ok ? 'ppe-ok-text' : 'error-text'" data-testid="ppe-audit-summary">
        守恒审计：{{ audit.ok ? '全部通过' : '存在违规' }}
      </span>
    </footer>

    <!-- 通用动作弹窗 -->
    <div v-if="dialog" class="modal-backdrop" data-testid="ppe-action-modal" @click.self="closeDialog">
      <form class="modal ppe-modal" @submit.prevent="submitDialog">
        <h3>{{ dialogTitle }}</h3>
        <p v-if="dialogSheet" class="ppe-modal-context">
          配单 <code>{{ dialogSheet.code }}</code> ｜ 工单 {{ dialogSheet.work_order_code }} ｜
          {{ dialogSheet.size }} ×{{ dialogSheet.quantity }} ｜ 当前状态 {{ dialogSheet.status }}
        </p>

        <template v-if="dialog.kind === 'inventory'">
          <label class="create-field"><span>尺码</span>
            <select v-model="form.size" data-testid="ppe-field-size">
              <option v-for="s in SIZE_OPTIONS" :key="s" :value="s">{{ s }} 码</option>
            </select>
          </label>
          <label class="create-field"><span>盘点后实有数量（与“变动量”二选一）</span>
            <input v-model="form.set_on_hand" type="number" min="0" data-testid="ppe-field-set_on_hand" placeholder="例如 2" />
          </label>
          <label class="create-field"><span>入库 / 调整变动量（正数入库，负数调出）</span>
            <input v-model="form.delta" type="number" data-testid="ppe-field-delta" placeholder="例如 1" />
          </label>
          <label class="create-field"><span>经办人 / 原因</span>
            <input v-model="form.actor" data-testid="ppe-field-actor" placeholder="仓库管理员" />
          </label>
        </template>

        <template v-else>
          <label v-for="field in dialogFields" :key="field.key" class="create-field">
            <span>{{ field.label }}</span>
            <select v-if="field.type === 'size'" v-model="form[field.key]" :data-testid="`ppe-field-${field.key}`">
              <option v-for="s in SIZE_OPTIONS" :key="s" :value="s">{{ s }} 码</option>
            </select>
            <textarea v-else-if="field.type === 'textarea'" v-model="form[field.key]" rows="2"
                      :data-testid="`ppe-field-${field.key}`" :placeholder="field.placeholder" />
            <input v-else v-model="form[field.key]" :type="field.type === 'number' ? 'number' : 'text'"
                   :data-testid="`ppe-field-${field.key}`" :placeholder="field.placeholder" />
          </label>
        </template>

        <p v-if="modalError" class="error-text" data-testid="ppe-modal-error">{{ modalError }}</p>
        <div class="page-actions">
          <button class="btn" type="button" data-testid="ppe-modal-cancel" @click="closeDialog">取消</button>
          <button class="btn primary" type="submit" data-testid="ppe-modal-submit" :disabled="submitting">
            {{ submitting ? '提交中…' : '确认提交' }}
          </button>
        </div>
      </form>
    </div>

    <!-- 凭据链抽屉 -->
    <div v-if="credential" class="modal-backdrop ppe-drawer-backdrop" data-testid="ppe-credential-modal" @click.self="credential = null">
      <div class="modal ppe-drawer">
        <div class="ppe-drawer-head">
          <h3>配单凭据链 · {{ credential.allocation.code }}</h3>
          <button class="btn" type="button" data-testid="ppe-credential-close" @click="credential = null">关闭</button>
        </div>
        <p class="ppe-modal-context">
          实际工单 {{ credential.allocation.work_order_code }}（{{ credential.work_order?.vehicle ?? '无车号' }}）
          ｜ 申请尺码 {{ credential.allocation.size }} ｜ 当前领用人 {{ credential.allocation.current_claimant ?? '—' }}
          ｜ 有效签领 {{ credential.allocation.effective_claim_count }} 条
        </p>
        <div class="ppe-timeline">
          <div v-for="event in credential.events" :key="event.id" class="ppe-timeline-item" :data-testid="`ppe-event-${event.id}`">
            <div class="ppe-timeline-dot" :class="event.result === 'rejected' ? 'rejected' : 'ok'"></div>
            <div class="ppe-timeline-body">
              <div class="ppe-timeline-title">
                <strong>{{ event.action }}</strong>
                <span class="ppe-badge" :class="event.result === 'rejected' ? 'shortage' : 'ok'">
                  {{ event.result === 'rejected' ? '拦截/拒绝' : '成功' }}
                </span>
                <span class="ppe-muted">{{ event.code }}</span>
                <span class="ppe-muted">{{ event.created_at }}</span>
              </div>
              <div class="ppe-timeline-meta">
                <span v-if="event.actor">经办人：{{ event.actor }}</span>
                <span v-if="event.signer">签字人：{{ event.signer }}</span>
                <span v-if="event.from_party || event.to_party">
                  交接：{{ event.from_party ?? '—' }} → {{ event.to_party ?? '—' }}
                </span>
                <span v-if="event.size">尺码：{{ event.size }}<template v-if="event.qty"> ×{{ event.qty }}</template></span>
              </div>
              <pre v-if="event.detail" class="ppe-detail-json">{{ pretty(event.detail) }}</pre>
            </div>
          </div>
          <div v-if="!credential.events.length" class="empty-state">暂无事件</div>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import {
  ppeApi,
  type PpeDetail,
  type PpeFollowUp,
  type PpeOverview,
  type PpeSheet,
} from '@/api/ppe'

const SIZE_OPTIONS = ['S', 'M', 'L', 'XL', 'XXL']

type DialogKind = 'inventory' | 'outbound' | 'sign' | 'unpack' | 'return' | 'handover' | 'reclaim' | 'reassign'
type FieldDef = { key: string; label: string; type?: 'text' | 'number' | 'size' | 'textarea'; placeholder?: string }

const overview = ref<PpeOverview | null>(null)
const sheets = ref<PpeSheet[]>([])
const total = ref(0)
const followUps = ref<PpeFollowUp[]>([])
const fuStatus = ref('待处理')
const filterStatus = ref('')
const keyword = ref('')
const banner = ref<{ ok: boolean; message: string } | null>(null)
const audit = ref<{ ok: boolean; message: string } | null>(null)
const credential = ref<PpeDetail | null>(null)

const dialog = ref<{ kind: DialogKind; sheet?: PpeSheet } | null>(null)
const form = reactive<Record<string, string>>({})
const modalError = ref('')
const submitting = ref(false)

const DIALOG_TITLES: Record<DialogKind, string> = {
  inventory: '防护服库存入库 / 盘点调整',
  outbound: '应急物资出库登记（核验尺码与关联工单）',
  sign: '领用签字（签领确认归属）',
  unpack: '拆包登记',
  return: '归还登记（按实际退回尺码回补库存）',
  handover: '领班变更 · 签字交接',
  reclaim: '缺货工单单独续领',
  reassign: '缺货 / 工单改派',
}
const dialogTitle = computed(() => (dialog.value ? DIALOG_TITLES[dialog.value.kind] : ''))
const dialogSheet = computed(() => dialog.value?.sheet ?? null)

const dialogFields = computed<FieldDef[]>(() => {
  const kind = dialog.value?.kind
  const sheet = dialog.value?.sheet
  switch (kind) {
    case 'outbound':
      return [
        { key: 'actor', label: '出库经办人（应急物资席）' },
        { key: 'size', label: '登记尺码（须与配单一致）', type: 'size' },
        { key: 'remark', label: '备注', type: 'textarea', placeholder: '核验尺码与关联工单后登记' },
      ]
    case 'sign':
      return [
        { key: 'signer', label: '签字领用人' },
        { key: 'signature', label: '签字内容（可留空用姓名电子签）' },
        { key: 'note', label: '备注', type: 'textarea' },
      ]
    case 'return':
      return [
        { key: 'actor', label: '归还经办人（应急物资席）' },
        { key: 'size', label: '实际退回尺码（只回补该尺码库存）', type: 'size' },
        { key: 'quantity', label: '归还数量', type: 'number' },
        { key: 'condition', label: '衣物状况', placeholder: '完好 / 已使用 / 污损' },
        { key: 'remark', label: '备注', type: 'textarea' },
      ]
    case 'handover':
      return [
        { key: 'from_claimant', label: '原领班 / 原领用人' },
        { key: 'to_claimant', label: '新领班 / 新领用人（必填）' },
        { key: 'old_signature', label: '原班交接签字' },
        { key: 'new_signature', label: '接班签字' },
        { key: 'reason', label: '交接原因', type: 'textarea' },
      ]
    case 'reclaim':
      return [
        { key: 'size', label: '续领尺码', type: 'size' },
        { key: 'quantity', label: '续领数量', type: 'number' },
        { key: 'claimant', label: '续领领用人' },
        { key: 'reason', label: '续领原因', type: 'textarea' },
      ]
    case 'reassign':
      return [
        { key: 'target_work_order_code', label: '目标工单编号（实际改派到的工单）', placeholder: '例如 DIS-2 或 WO-OTHER' },
        { key: 'target_claimant', label: '目标领班 / 领用人' },
        { key: 'target_vehicle', label: '目标车号 / 车组' },
        { key: 'reason', label: '改派原因', type: 'textarea' },
      ]
    default:
      return []
  }
})

function statusClass(status: string): string {
  if (status === '已归还') return 'ok'
  if (status === '缺货待补') return 'shortage'
  if (status === '部分归还') return 'reassign'
  if (status === '已签领') return 'ok'
  return 'muted-badge'
}

function pretty(raw: string): string {
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}

function sheetByCode(code: string | null | undefined): PpeSheet | undefined {
  if (!code) return undefined
  return sheets.value.find((sheet) => sheet.code === code)
}

function showBanner(ok: boolean, message: string) {
  banner.value = { ok, message }
}

async function loadOverview() {
  overview.value = await ppeApi.overview()
}

async function loadSheets() {
  const page = await ppeApi.allocations({
    page: 1,
    size: 200,
    status: filterStatus.value,
    keyword: keyword.value,
  })
  sheets.value = page.items
  total.value = page.total
}

async function loadFollowUps() {
  followUps.value = await ppeApi.followUps(fuStatus.value || undefined)
}

async function reloadAll() {
  try {
    await Promise.all([loadOverview(), loadSheets(), loadFollowUps()])
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '配单数据加载失败')
  }
}

function resetFilters() {
  filterStatus.value = ''
  keyword.value = ''
  void loadSheets()
}

function openDialog(kind: DialogKind, sheet?: PpeSheet) {
  modalError.value = ''
  dialog.value = { kind, sheet }
  Object.keys(form).forEach((key) => delete form[key])
  if (kind === 'inventory') {
    form.size = 'M'
    form.set_on_hand = ''
    form.delta = ''
    form.actor = '仓库管理员'
    return
  }
  if (!sheet) return
  if (kind === 'outbound') {
    form.actor = '应急物资席'
    form.size = sheet.size
    form.remark = ''
  } else if (kind === 'sign') {
    form.signer = sheet.current_claimant && sheet.current_claimant !== '未签领' ? sheet.current_claimant : ''
    form.signature = ''
    form.note = ''
  } else if (kind === 'return') {
    form.actor = '应急物资席'
    form.size = sheet.size
    form.quantity = String(sheet.quantity - sheet.returned_qty || 1)
    form.condition = '完好'
    form.remark = ''
  } else if (kind === 'handover') {
    form.from_claimant = sheet.current_claimant || sheet.dispatch_foreman || ''
    form.to_claimant = ''
    form.old_signature = ''
    form.new_signature = ''
    form.reason = '车上工单更换领班，签字交接'
  } else if (kind === 'reclaim') {
    form.size = sheet.size
    form.quantity = String(sheet.quantity)
    form.claimant = sheet.current_claimant || ''
    form.reason = ''
  } else if (kind === 'reassign') {
    form.target_work_order_code = ''
    form.target_claimant = ''
    form.target_vehicle = sheet.vehicle ?? ''
    form.reason = ''
  }
}

function closeDialog() {
  if (submitting.value) return
  dialog.value = null
  modalError.value = ''
}

async function submitDialog() {
  if (!dialog.value) return
  const { kind, sheet } = dialog.value
  if (kind === 'handover' && !form.to_claimant.trim()) {
    modalError.value = '请填写新领班 / 新领用人'
    return
  }
  if (kind === 'reassign' && !form.target_work_order_code.trim() && !form.target_claimant.trim() && !form.target_vehicle.trim()) {
    modalError.value = '改派至少填写目标工单、目标领用人或目标车号之一'
    return
  }
  submitting.value = true
  modalError.value = ''
  try {
    let result
    if (kind === 'inventory') {
      const body: Record<string, unknown> = {
        size: form.size,
        actor: form.actor || '仓库管理员',
      }
      if (form.set_on_hand.trim() !== '') body.set_on_hand = Number(form.set_on_hand)
      if (form.delta.trim() !== '') body.delta = Number(form.delta)
      result = await ppeApi.adjustInventory(body)
    } else if (sheet) {
      const code = sheet.code
      if (kind === 'outbound') {
        result = await ppeApi.outbound(code, {
          actor: form.actor || '应急物资席', size: form.size, remark: form.remark,
        })
      } else if (kind === 'sign') {
        result = await ppeApi.sign(code, {
          signer: form.signer, signature: form.signature || undefined, note: form.note,
        })
      } else if (kind === 'return') {
        result = await ppeApi.returnSuit(code, {
          actor: form.actor || '应急物资席', size: form.size,
          quantity: Number(form.quantity || 1), condition: form.condition, remark: form.remark,
        })
      } else if (kind === 'handover') {
        result = await ppeApi.changeClaimant(code, {
          to_claimant: form.to_claimant, from_claimant: form.from_claimant,
          old_signature: form.old_signature || undefined, new_signature: form.new_signature || undefined,
          reason: form.reason,
        })
      } else if (kind === 'reclaim') {
        result = await ppeApi.reclaim(code, {
          size: form.size, quantity: Number(form.quantity || 1),
          claimant: form.claimant || undefined, reason: form.reason,
        })
      } else {
        result = await ppeApi.reassign(code, {
          target_work_order_code: form.target_work_order_code || undefined,
          target_claimant: form.target_claimant || undefined,
          target_vehicle: form.target_vehicle || undefined, reason: form.reason,
        })
      }
    } else {
      throw new Error('缺少配单上下文')
    }

    if (!result.ok) {
      modalError.value = result.message || '操作被拦截'
      showBanner(false, result.message || '操作被拦截')
    } else {
      showBanner(true, result.message || '操作成功')
      dialog.value = null
      await reloadAll()
    }
  } catch (error) {
    modalError.value = error instanceof Error ? error.message : '提交失败'
  } finally {
    submitting.value = false
  }
}

async function quickUnpack(sheet: PpeSheet) {
  try {
    const result = await ppeApi.unpack(sheet.code, { actor: sheet.current_claimant ?? '领用人' })
    showBanner(result.ok, result.message)
    await reloadAll()
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '拆包登记失败')
  }
}

async function cancelFu(code: string) {
  try {
    const result = await ppeApi.cancelFollowUp(code)
    showBanner(result.ok, result.message)
    await loadFollowUps()
    await loadOverview()
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '取消待办失败')
  }
}

async function openCredential(sheet: PpeSheet) {
  try {
    const response = await ppeApi.detail(sheet.code)
    if (!response.ok || !response.data) throw new Error(response.message || '凭据读取失败')
    credential.value = response.data
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '凭据读取失败')
  }
}

async function openCredentialByCode(code: string | null | undefined) {
  if (!code) return
  try {
    const response = await ppeApi.detail(code)
    if (!response.ok || !response.data) throw new Error(response.message || '凭据读取失败')
    credential.value = response.data
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '凭据读取失败')
  }
}

async function loadScenario() {
  try {
    const result = await ppeApi.loadScenario()
    showBanner(result.ok, result.message)
    await reloadAll()
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '演练场景载入失败')
  }
}

async function runAudit() {
  try {
    const result = await ppeApi.audit()
    audit.value = result
    showBanner(result.ok, result.message)
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '审计失败')
  }
}

async function resetAll() {
  if (!window.confirm('确认清空防护服配单工作流的全部演练数据？（不影响其他 18 个业务模块）')) return
  try {
    await ppeApi.reset()
    audit.value = null
    credential.value = null
    showBanner(true, '防护服配单数据已重置')
    await reloadAll()
  } catch (error) {
    showBanner(false, error instanceof Error ? error.message : '重置失败')
  }
}

onMounted(reloadAll)
</script>

<style scoped>
.ppe-banner {
  border-radius: 8px;
  padding: 10px 14px;
  margin: 10px 0 14px;
  font-size: 13px;
  line-height: 1.6;
  border: 1px solid;
}
.ppe-banner.ok {
  background: #f2f7f3;
  border-color: #cfe0d4;
  color: #163e32;
}
.ppe-banner.error {
  background: #fde2e0;
  border-color: #f3b6b0;
  color: #b42318;
}
.ppe-warn {
  color: #b42318;
}
.ppe-panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px 16px;
  margin-bottom: 16px;
}
.ppe-panel-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.ppe-panel-head h3 {
  margin: 0;
  font-size: 15px;
  color: #192e27;
}
.ppe-filter-select {
  padding: 6px 10px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  font: inherit;
  font-size: 13px;
  background: #fff;
}
.ppe-badge {
  display: inline-block;
  padding: 1px 9px;
  border-radius: 999px;
  font-size: 12px;
  white-space: nowrap;
}
.ppe-badge.ok {
  background: #dce9cc;
  color: #163e32;
}
.ppe-badge.shortage {
  background: #fde2e0;
  color: #b42318;
}
.ppe-badge.reassign {
  background: #fdf0d9;
  color: #8a5a12;
}
.ppe-badge.muted-badge {
  background: #e6ede7;
  color: #50665e;
}
.ppe-muted {
  color: var(--muted);
  font-size: 12px;
}
.ppe-ok-text {
  color: #175849;
  font-size: 12px;
}
.ppe-sub {
  font-size: 12px;
  color: var(--muted);
}
.ppe-reason-cell {
  max-width: 320px;
  font-size: 12px;
  line-height: 1.5;
}
.ppe-action-cell {
  min-width: 230px;
}
.ppe-sheet-table code {
  font-size: 12px;
  background: #e6ede7;
  padding: 1px 6px;
  border-radius: 4px;
}
.ppe-modal {
  width: min(620px, 100%);
}
.ppe-modal-context {
  font-size: 12px;
  color: var(--muted);
  background: #f2f5f0;
  border-radius: 6px;
  padding: 8px 10px;
  margin: 0 0 12px;
  line-height: 1.7;
}
.ppe-modal-context code {
  background: #e6ede7;
  padding: 0 5px;
  border-radius: 4px;
}
.ppe-drawer-backdrop {
  justify-content: flex-end;
  padding: 0;
}
.ppe-drawer {
  width: min(720px, 100%);
  height: 100dvh;
  max-height: 100dvh;
  border-radius: 0;
  padding: 20px 22px;
  overflow-y: auto;
}
.ppe-drawer-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.ppe-drawer-head h3 {
  margin: 0;
  font-size: 18px;
}
.ppe-timeline {
  margin-top: 8px;
}
.ppe-timeline-item {
  display: flex;
  gap: 12px;
  padding-bottom: 14px;
  position: relative;
}
.ppe-timeline-item::before {
  content: '';
  position: absolute;
  left: 7px;
  top: 18px;
  bottom: -2px;
  width: 2px;
  background: var(--border);
}
.ppe-timeline-item:last-child::before {
  display: none;
}
.ppe-timeline-dot {
  width: 16px;
  height: 16px;
  border-radius: 50%;
  margin-top: 3px;
  flex-shrink: 0;
  border: 3px solid #fff;
  box-shadow: 0 0 0 2px var(--border);
  z-index: 1;
}
.ppe-timeline-dot.ok {
  background: #2f8f5b;
  box-shadow: 0 0 0 2px #bfe0cc;
}
.ppe-timeline-dot.rejected {
  background: #d92d20;
  box-shadow: 0 0 0 2px #f3b6b0;
}
.ppe-timeline-body {
  flex: 1;
  min-width: 0;
}
.ppe-timeline-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 13px;
}
.ppe-timeline-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  color: var(--muted);
  font-size: 12px;
  margin: 4px 0;
}
.ppe-detail-json {
  background: #1e293b;
  color: #d5e4db;
  border-radius: 6px;
  padding: 8px 10px;
  font-size: 11px;
  line-height: 1.5;
  max-height: 180px;
  overflow: auto;
  margin: 6px 0 0;
  white-space: pre-wrap;
  word-break: break-all;
}
@media (max-width: 720px) {
  .ppe-drawer {
    padding: 14px;
  }
  .ppe-action-cell {
    min-width: 0;
  }
}
</style>
