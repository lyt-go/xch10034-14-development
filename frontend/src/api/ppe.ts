/** 防护服批量派发 / 逐工单领用配单工作流接口封装。 */
import { request } from './client'

export type PpeActionResult<T = Record<string, unknown>> = {
  ok: boolean
  code?: string
  message: string
  data?: T
  replayed?: boolean
}

export type PpeInventoryRow = {
  material: string
  size: string
  on_hand: number
  issued: number
  returned: number
  updated_at?: string
}

export type PpeRecord = {
  id: number
  code: string
  kind: 'outbound' | 'return' | 'sign' | 'handover' | 'unpack' | 'reassign' | string
  allocation_code: string
  work_order_code: string | null
  size: string | null
  qty: number
  actor: string | null
  payload: string | null
  created_at: string
}

export type PpeEvent = {
  id: number
  code: string | null
  allocation_code: string | null
  work_order_code: string | null
  batch_code: string | null
  action: string
  actor: string | null
  signer: string | null
  from_party: string | null
  to_party: string | null
  size: string | null
  qty: number | null
  result: string
  detail: string | null
  created_at: string
}

export type PpeFollowUp = {
  id: number
  code: string
  kind: '续领' | '改派' | string
  status: string
  work_order_code: string | null
  allocation_code: string | null
  vehicle: string | null
  size: string | null
  qty: number
  reason: string | null
  assignee: string | null
  resolution: string | null
  created_at: string
  resolved_at: string | null
}

export type PpeSheet = {
  id: number
  code: string
  batch_code: string | null
  work_order_id: number | null
  work_order_code: string
  vehicle: string | null
  material: string
  size: string
  quantity: number
  outbound_record_id: number | null
  claim_record_id: number | null
  handover_count: number
  unpacked: number
  returned_qty: number
  ownership_active: number
  status: string
  dispatch_foreman: string | null
  current_claimant: string | null
  follow_up_code: string | null
  source_allocation_code: string | null
  remark: string | null
  created_at: string
  updated_at: string
  effective_claim_count: number
  outbound_record: PpeRecord | null
  claim_record: PpeRecord | null
}

export type PpeSheetPage = {
  items: PpeSheet[]
  total: number
  page: number
  size: number
}

export type PpeDetail = {
  allocation: PpeSheet
  work_order: Record<string, unknown> | null
  events: PpeEvent[]
  records: PpeRecord[]
  follow_ups: PpeFollowUp[]
}

export type PpeOverview = {
  inventory: PpeInventoryRow[]
  sheet_counts: Record<string, number>
  total_allocations: number
  total_batches: number
  open_follow_ups: number
  recent_events: PpeEvent[]
  statuses: string[]
}

export type DispatchItem = {
  work_order_id?: number
  work_order_code?: string
  title?: string
  vehicle?: string
  foreman?: string
  claimant?: string
  size: string
  quantity?: number
}

export type DispatchPayload = {
  vehicle?: string
  dispatcher?: string
  source_module?: string
  remark?: string
  idempotency_key?: string
  items: DispatchItem[]
}

async function ppeGet<T>(path: string): Promise<T> {
  const response = await request(`/api/ppe${path}`)
  if (!response.ok) throw new Error(`防护服配单接口返回 ${response.status}`)
  return (await response.json()) as T
}

async function ppePost<T = Record<string, unknown>>(
  path: string,
  body: Record<string, unknown> = {},
): Promise<PpeActionResult<T>> {
  const response = await request(`/api/ppe${path}`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  return (await response.json()) as PpeActionResult<T>
}

export const ppeApi = {
  overview: () => ppeGet<PpeOverview>('/overview'),
  audit: () =>
    ppeGet<{ ok: boolean; message: string; checks: { name: string; ok: boolean; detail: unknown }[] }>(
      '/audit/invariants',
    ),
  inventory: () => ppeGet<PpeInventoryRow[]>('/inventory'),
  followUps: (status?: string) =>
    ppeGet<PpeFollowUp[]>(`/follow-ups${status ? `?status=${encodeURIComponent(status)}` : ''}`),
  allocations: (params: Record<string, string | number> = {}) => {
    const query = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) {
      if (value !== '' && value !== undefined && value !== null) query.set(key, String(value))
    }
    const qs = query.toString()
    return ppeGet<PpeSheetPage>(`/allocations${qs ? `?${qs}` : ''}`)
  },
  detail: (code: string) =>
    ppeGet<{ ok: boolean; message: string; data: PpeDetail }>(`/allocations/${encodeURIComponent(code)}`),
  batchDispatch: (payload: DispatchPayload) =>
    ppePost<{ batch: Record<string, unknown>; allocations: PpeSheet[]; shortages: string[]; follow_ups: PpeFollowUp[] }>(
      '/batch-dispatch',
      payload as unknown as Record<string, unknown>,
    ),
  outbound: (code: string, body: Record<string, unknown>) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/outbound`, body),
  sign: (code: string, body: Record<string, unknown>) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/sign`, body),
  unpack: (code: string, body: Record<string, unknown> = {}) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/unpack`, body),
  returnSuit: (code: string, body: Record<string, unknown>) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/return`, body),
  changeClaimant: (code: string, body: Record<string, unknown>) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/change-claimant`, body),
  reclaim: (code: string, body: Record<string, unknown>) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/reclaim`, body),
  reassign: (code: string, body: Record<string, unknown>) =>
    ppePost(`/allocations/${encodeURIComponent(code)}/reassign`, body),
  adjustInventory: (body: Record<string, unknown>) => ppePost('/inventory/adjust', body),
  loadScenario: () => ppePost('/scenario/load', {}),
  reset: () => ppePost('/reset', { confirm: true }),
  cancelFollowUp: (code: string) => ppePost(`/follow-ups/${encodeURIComponent(code)}/cancel`, {}),
}
