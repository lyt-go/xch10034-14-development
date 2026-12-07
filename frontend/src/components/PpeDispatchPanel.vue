<template>
  <section class="ppe-dispatch-card" data-testid="ppe-dispatch-panel">
    <header class="ppe-dispatch-head">
      <div>
        <h3>防护服批量派发 · 逐工单领用配单</h3>
        <p>
          领班勾选同一车的消毒灭源工单并逐单确认尺码，系统一次生成「一工单一张」的领用配单，
          供后续逐次签领、出库登记与按实际尺码归还。
        </p>
      </div>
      <RouterLink class="btn ghost ppe-goto" to="/ppe-allocations" data-testid="ppe-goto-allocations">
        打开防护服配单工作台 →
      </RouterLink>
    </header>

    <form class="ppe-dispatch-form" @submit.prevent="dispatch">
      <label class="ppe-field">
        <span>同车车号 / 车组</span>
        <input v-model="vehicle" data-testid="ppe-dispatch-vehicle" placeholder="例如：应急消杀车07（同车工单共用）" />
      </label>
      <label class="ppe-field">
        <span>派发领班</span>
        <input v-model="dispatcher" data-testid="ppe-dispatch-dispatcher" placeholder="批量派发的领班姓名" />
      </label>
      <div class="ppe-field ppe-field-grow">
        <span>选择工单与尺码（已选 {{ checkedIds.length }} 张）</span>
        <div class="ppe-table-scroll">
          <table class="data-table ppe-pick-table">
            <thead>
              <tr>
                <th class="ppe-check-col">
                  <input
                    type="checkbox"
                    data-testid="ppe-select-all"
                    :checked="allChecked"
                    :indeterminate.prop="indeterminate"
                    @change="toggleAll"
                  />
                </th>
                <th>工单</th>
                <th>消毒对象 / 范围</th>
                <th>操作人（默认领用人）</th>
                <th>防护服尺码</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in workOrders" :key="String(row.id)" :data-testid="`ppe-row-${row.id}`">
                <td class="ppe-check-col">
                  <input
                    type="checkbox"
                    :data-testid="`ppe-select-row-${row.id}`"
                    :value="row.id"
                    v-model="checkedIds"
                  />
                </td>
                <td>DIS-{{ row.id }}</td>
                <td>
                  <div class="ppe-object">{{ row['消毒对象'] ?? '—' }}</div>
                  <div class="ppe-sub">{{ row['消毒范围'] ?? '' }}</div>
                </td>
                <td>{{ row['操作人'] ?? '—' }}</td>
                <td>
                  <select
                    v-model="sizeMap[row.id]"
                    :data-testid="`ppe-size-${row.id}`"
                    class="ppe-size-select"
                  >
                    <option v-for="size in SIZE_OPTIONS" :key="size" :value="size">{{ size }} 码</option>
                  </select>
                </td>
              </tr>
              <tr v-if="!workOrders.length">
                <td colspan="5" class="empty-state">消毒灭源工单加载中或暂无工单</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div class="ppe-dispatch-actions">
        <button class="btn primary" type="submit" data-testid="ppe-batch-dispatch" :disabled="dispatching || !checkedIds.length">
          {{ dispatching ? '派发中…' : `批量派发防护服（${checkedIds.length} 张工单）` }}
        </button>
        <button class="btn" type="button" @click="reload" :disabled="loading">刷新工单</button>
        <span v-if="resultMessage" class="ppe-result" :class="resultOk ? 'ok' : 'error'" data-testid="ppe-dispatch-result">
          {{ resultMessage }}
        </span>
      </div>
      <div v-if="lastBatch" class="ppe-batch-result" data-testid="ppe-batch-summary">
        <p>批次号：<strong>{{ lastBatch.batch_code }}</strong>，生成配单：</p>
        <ul>
          <li v-for="sheet in lastBatch.allocations" :key="sheet.code">
            <code>{{ sheet.code }}</code> ｜ 工单 {{ sheet.work_order_code }} ｜ {{ sheet.size }} 码 ×{{ sheet.quantity }}
            <span v-if="sheet.status === '缺货待补'" class="ppe-badge shortage">缺货待补 · {{ sheet.follow_up_code }}</span>
            <span v-else class="ppe-badge ok">已派发</span>
          </li>
        </ul>
        <RouterLink class="link" to="/ppe-allocations">前往配单工作台办理出库 / 签领 / 归还 →</RouterLink>
      </div>
    </form>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import { listEntries } from '@/api/backend-service'
import { ppeApi, type DispatchItem, type PpeSheet } from '@/api/ppe'
import type { EntryRow } from '@/data/types'

const SIZE_OPTIONS = ['S', 'M', 'L', 'XL', 'XXL']

const workOrders = ref<EntryRow[]>([])
const loading = ref(false)
const dispatching = ref(false)
const vehicle = ref('')
const dispatcher = ref('')
const checkedIds = ref<number[]>([])
const sizeMap = reactive<Record<number, string>>({})
const resultMessage = ref('')
const resultOk = ref(false)
const lastBatch = ref<{ batch_code: string; allocations: PpeSheet[] } | null>(null)

const allChecked = computed(
  () => workOrders.value.length > 0 && checkedIds.value.length === workOrders.value.length,
)
const indeterminate = computed(
  () => checkedIds.value.length > 0 && checkedIds.value.length < workOrders.value.length,
)

function toggleAll(event: Event) {
  const target = event.target as HTMLInputElement
  checkedIds.value = target.checked ? workOrders.value.map((row) => Number(row.id)) : []
}

async function reload() {
  loading.value = true
  try {
    const page = await listEntries('disinfect_work', {})
    workOrders.value = page.items
    for (const row of page.items) {
      const id = Number(row.id)
      if (!sizeMap[id]) sizeMap[id] = 'M'
    }
  } catch (error) {
    resultOk.value = false
    resultMessage.value = error instanceof Error ? error.message : '消毒工单读取失败'
  } finally {
    loading.value = false
  }
}

async function dispatch() {
  resultMessage.value = ''
  lastBatch.value = null
  if (!checkedIds.value.length) {
    resultOk.value = false
    resultMessage.value = '请先勾选至少一张消毒灭源工单'
    return
  }
  const items: DispatchItem[] = checkedIds.value
    .map((id) => workOrders.value.find((row) => Number(row.id) === id))
    .filter((row): row is EntryRow => Boolean(row))
    .map((row) => ({
      work_order_id: Number(row.id),
      work_order_code: `DIS-${row.id}`,
      title: String(row['消毒对象'] ?? ''),
      vehicle: vehicle.value.trim() || undefined,
      foreman: dispatcher.value.trim() || String(row['操作人'] ?? ''),
      claimant: String(row['操作人'] ?? ''),
      size: sizeMap[Number(row.id)] || 'M',
      quantity: 1,
    }))

  dispatching.value = true
  try {
    const result = await ppeApi.batchDispatch({
      vehicle: vehicle.value.trim() || undefined,
      dispatcher: dispatcher.value.trim() || undefined,
      source_module: 'disinfect_work',
      items,
    })
    if (!result.ok) {
      resultOk.value = false
      resultMessage.value = result.message || '批量派发失败'
      return
    }
    resultOk.value = true
    resultMessage.value = result.message
    lastBatch.value = {
      batch_code: (result.data?.batch?.code as string) ?? '',
      allocations: result.data?.allocations ?? [],
    }
  } catch (error) {
    resultOk.value = false
    resultMessage.value = error instanceof Error ? error.message : '批量派发请求失败'
  } finally {
    dispatching.value = false
  }
}

onMounted(reload)
</script>

<style scoped>
.ppe-dispatch-card {
  background: #fff;
  border: 1px solid var(--border);
  border-left: 4px solid #175849;
  border-radius: 10px;
  padding: 16px 18px;
  margin: 14px 0 18px;
}
.ppe-dispatch-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
}
.ppe-dispatch-head h3 {
  margin: 0 0 6px;
  font-size: 17px;
  color: #192e27;
}
.ppe-dispatch-head p {
  margin: 0;
  color: var(--muted);
  font-size: 13px;
  line-height: 1.6;
  max-width: 760px;
}
.ppe-goto {
  min-height: auto;
  white-space: nowrap;
  font-size: 13px;
}
.ppe-dispatch-form {
  margin-top: 14px;
  display: grid;
  grid-template-columns: minmax(220px, 1fr) minmax(160px, 0.6fr);
  gap: 12px;
}
.ppe-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
  color: var(--muted);
}
.ppe-field input,
.ppe-size-select {
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px;
  background: #fff;
  color: #192e27;
}
.ppe-field-grow {
  grid-column: 1 / -1;
}
.ppe-table-scroll {
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.ppe-pick-table {
  margin: 0;
}
.ppe-check-col {
  width: 42px;
  text-align: center;
}
.ppe-check-col input {
  width: 16px;
  height: 16px;
  accent-color: #175849;
}
.ppe-size-select {
  min-width: 84px;
  padding: 6px 8px;
}
.ppe-object {
  font-weight: 600;
  color: #192e27;
}
.ppe-sub {
  font-size: 12px;
  color: var(--muted);
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ppe-dispatch-actions {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.ppe-result {
  font-size: 13px;
  line-height: 1.5;
}
.ppe-result.ok {
  color: #175849;
}
.ppe-result.error {
  color: #b42318;
}
.ppe-batch-result {
  grid-column: 1 / -1;
  background: #f2f7f3;
  border: 1px solid #cfe0d4;
  border-radius: 8px;
  padding: 10px 14px;
  font-size: 13px;
}
.ppe-batch-result p {
  margin: 0 0 6px;
}
.ppe-batch-result ul {
  margin: 0 0 8px;
  padding-left: 18px;
  display: grid;
  gap: 4px;
}
.ppe-batch-result code {
  background: #e6ede7;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 12px;
}
.ppe-badge {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 12px;
}
.ppe-badge.ok {
  background: #dce9cc;
  color: #163e32;
}
.ppe-badge.shortage {
  background: #fde2e0;
  color: #b42318;
}
@media (max-width: 720px) {
  .ppe-dispatch-form {
    grid-template-columns: 1fr;
  }
}
</style>
