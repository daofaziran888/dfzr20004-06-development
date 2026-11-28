import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// ── 称重回单导入与核销 ────────────────────────────────────────────────

export type WeighingDetail = {
  receipt_id: number
  receipt_no: string
  manifest_id: number
  receiving_unit: string
  batch_no: string
  shift: string
  revision: string
  type: string
  weight: number
  direction: number
  signed_weight: number
  verification_status: string
  verified: boolean
  rejected_reason: string | null
  discharge_id: number | null
  reconciliation_id: number | null
  source_file: string
  line_no: string
  [key: string]: unknown
}

export type ReconciliationReceipt = {
  reconciliation_id: number
  reconciliation_no: string
  manifest_id: number
  receiving_unit: string
  batch_no: string
  issued_at: string
  detail_count: number
  original_weight: number
  reversal_weight: number
  supplement_weight: number
  net_weight: number
  settled_weight: number
  pending_weight: number
  remaining_weight: number
  details: Record<string, unknown>[]
  recomputed?: Record<string, number | boolean>
  totals_match_snapshot?: boolean
  [key: string]: unknown
}

export type SettlementBatch = {
  '收货单位': string
  '批次号': string
  '已核净吨数': number
  '已核销吨数': number
  '待核吨数': number
  '回执': string[]
}

export type Settlement = {
  found: boolean
  manifest_id: number
  goods: string
  shipped_weight: number
  receiving_units: string[]
  batches: SettlementBatch[]
  '已交接吨数': number
  '已核销吨数': number
  '仍待核吨数': number
  '待核明细数': number
  '已核未核销吨数': number
  '剩余待结吨数': number
  receipts: ReconciliationReceipt[]
  details: WeighingDetail[]
}

export type ImportResult = {
  ok: boolean
  message: string
  imported_count: number
  rejected_count: number
  imported: WeighingDetail[]
  rejected: WeighingDetail[]
}

export async function importReceipts(
  manifestId: number | null,
  filename: string,
  content: string,
): Promise<ImportResult> {
  const response = await request('/api/weighing/receipts/import', {
    method: 'POST',
    body: JSON.stringify({ cargo_manifest_id: manifestId, filename, content }),
  })
  if (!response.ok) throw new Error('回单导入失败')
  return await response.json()
}

export async function loadSettlement(manifestId: number): Promise<Settlement> {
  const response = await request(`/api/weighing/manifest/${manifestId}/settlement`)
  if (!response.ok) throw new Error('运单核销核算读取失败')
  return await response.json()
}

export async function reconcileManifest(manifestId: number): Promise<{
  ok: boolean
  message: string
  receipt?: ReconciliationReceipt
  settlement: Settlement
}> {
  const response = await request(`/api/weighing/manifest/${manifestId}/reconcile`, {
    method: 'POST',
    body: JSON.stringify({ operator: '当前值班' }),
  })
  return await response.json()
}

export async function verifyReceipt(id: number): Promise<{ ok: boolean; message: string }> {
  const response = await request(`/api/weighing/receipts/${id}/verify`, {
    method: 'POST',
    body: JSON.stringify({}),
  })
  return await response.json()
}

export async function rejectReceipt(id: number, reason: string): Promise<{ ok: boolean; message: string }> {
  const response = await request(`/api/weighing/receipts/${id}/reject`, {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })
  return await response.json()
}

export async function loadReconciliations(
  manifestId: number,
): Promise<{ items: ReconciliationReceipt[]; total: number }> {
  const response = await request(`/api/weighing/manifest/${manifestId}/reconciliations`)
  if (!response.ok) throw new Error('核销回执读取失败')
  return await response.json()
}

export async function loadReconciliation(id: number): Promise<ReconciliationReceipt> {
  const response = await request(`/api/weighing/reconciliations/${id}`)
  if (!response.ok) throw new Error('核销回执读取失败')
  return await response.json()
}

export async function loadRejected(
  manifestId: number,
): Promise<{ total: number; items: WeighingDetail[] }> {
  const response = await request(`/api/weighing/receipts/rejected?manifest_id=${manifestId}`)
  if (!response.ok) throw new Error('拒绝明细读取失败')
  return await response.json()
}

