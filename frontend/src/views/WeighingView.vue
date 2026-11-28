<template>
  <section class="page" data-module="weighing">
    <header class="page-head">
      <div>
        <h2>称重回单与运单核销</h2>
        <p class="page-desc">
          导入收货单位线下称重回单：原称重、复磅冲销、手签补签按班次和修订号分别记账，
          只有核对过的重量才能参与运单核销。
        </p>
      </div>
      <div class="page-actions">
        <RouterLink class="btn ghost" to="/discharge">返回卸货交接</RouterLink>
      </div>
    </header>

    <form class="filter-bar" @submit.prevent="loadManifest">
      <label class="filter-item">
        <span>运单 id</span>
        <input v-model="manifestIdInput" data-testid="manifest-id" placeholder="例如 1" />
      </label>
      <button class="btn" data-testid="load-manifest" type="submit">读取运单</button>
      <span v-if="manifestLoaded" class="legend-item">
        当前运单：{{ settlement?.goods }}（{{ settlement?.shipped_weight }} 吨）
      </span>
    </form>

    <p v-if="message" class="error-text" data-testid="weighing-message">{{ message }}</p>

    <div v-if="settlement" class="stat-row">
      <article class="stat-card">
        <span class="stat-label">托运重量</span>
        <strong class="stat-value">{{ settlement.shipped_weight }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已交接（已核）</span>
        <strong class="stat-value" data-testid="stat-delivered">{{ settlement['已交接吨数'] }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已核销</span>
        <strong class="stat-value" data-testid="stat-settled">{{ settlement['已核销吨数'] }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">仍待核</span>
        <strong class="stat-value" data-testid="stat-pending">{{ settlement['仍待核吨数'] }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">剩余待结</span>
        <strong class="stat-value" data-testid="stat-remaining">{{ settlement['剩余待结吨数'] }}</strong>
      </article>
    </div>

    <section class="panel" data-testid="import-panel">
      <h3>导入回单文件</h3>
      <p class="page-desc">
        支持 CSV（UTF-8 / GB18030，逗号、分号或制表符分隔）。列：
        收货单位、班次、修订号、回单类型（原称重/冲销/补签）、重量、核对状态、批次号。
        缺少运单号时使用上方运单 id。
      </p>
      <form class="filter-bar" @submit.prevent="submitImport">
        <label class="filter-item">
          <span>回单文件</span>
          <input type="file" accept=".csv,.txt" data-testid="receipt-file" @change="onFileChange" />
        </label>
        <label class="filter-item">
          <span>批次号（可空，按行内为准）</span>
          <input v-model="batchNo" data-testid="import-batch" />
        </label>
        <button class="btn primary" type="submit" data-testid="submit-import" :disabled="importing">
          {{ importing ? '导入中…' : '导入回单' }}
        </button>
      </form>
      <textarea
        v-model="csvContent"
        class="csv-input"
        data-testid="receipt-content"
        placeholder="也可以直接粘贴回单内容…"
        rows="4"
      />
      <p v-if="importResult" class="import-result" data-testid="import-result">
        {{ importResult.message }}
        <span v-if="importResult.rejected_count">
          （被拒明细可在下方「拒绝明细」查看）
        </span>
      </p>
    </section>

    <section v-if="settlement" class="panel">
      <div class="panel-head">
        <h3>计重明细</h3>
        <button class="btn primary" type="button" data-testid="reconcile" @click="doReconcile">
          办理运单核销
        </button>
      </div>
      <table class="data-table">
        <thead>
          <tr>
            <th>回单编号</th><th>收货单位</th><th>批次</th><th>班次</th><th>修订号</th>
            <th>回单类型</th><th>重量(吨)</th><th>计量方向</th><th>核对状态</th>
            <th>卸货单</th><th>核销回执</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="line in settlement.details"
            :key="line.receipt_id"
            :data-testid="`receipt-${line.receipt_id}`"
            :data-verification="line.verification_status"
          >
            <td>{{ line.receipt_no }}</td>
            <td>{{ line.receiving_unit }}</td>
            <td>{{ line.batch_no }}</td>
            <td>{{ line.shift }}</td>
            <td>{{ line.revision }}</td>
            <td>{{ line.type }}</td>
            <td>{{ line.weight }}</td>
            <td>{{ line.direction < 0 ? '冲减' : '计入' }}</td>
            <td>{{ line.verification_status }}</td>
            <td>{{ line.discharge_id ? `#${line.discharge_id}` : '—' }}</td>
            <td>{{ line.reconciliation_id ? `#${line.reconciliation_id}` : '—' }}</td>
            <td class="row-actions">
              <button
                v-if="line.verification_status === '待核'"
                class="link"
                type="button"
                :data-testid="`verify-${line.receipt_id}`"
                @click="doVerify(line)"
              >核对</button>
              <button
                v-if="line.verification_status === '待核'"
                class="link"
                type="button"
                :data-testid="`reject-${line.receipt_id}`"
                @click="doReject(line)"
              >拒绝</button>
            </td>
          </tr>
          <tr v-if="!settlement.details.length">
            <td colspan="12" class="empty-state">该运单还没有导入称重回单</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section v-if="settlement && settlement.batches.length" class="panel">
      <h3>按收货单位 / 批次核算</h3>
      <table class="data-table">
        <thead>
          <tr>
            <th>收货单位</th><th>批次号</th><th>已核净吨数</th><th>已核销吨数</th>
            <th>待核吨数</th><th>关联核销回执</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="batch in settlement.batches" :key="`${batch['收货单位']}|${batch['批次号']}`">
            <td>{{ batch['收货单位'] }}</td>
            <td>{{ batch['批次号'] }}</td>
            <td>{{ batch['已核净吨数'] }}</td>
            <td>{{ batch['已核销吨数'] }}</td>
            <td>{{ batch['待核吨数'] }}</td>
            <td>{{ batch['回执'].join('、') || '—' }}</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section v-if="settlement" class="panel">
      <h3>称重核销回执</h3>
      <table class="data-table">
        <thead>
          <tr>
            <th>回执编号</th><th>收货单位</th><th>批次</th><th>原称重</th><th>冲销</th>
            <th>补签</th><th>净核销</th><th>签发时已交接</th><th>签发时待核</th>
            <th>复算净额</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="receipt in settlement.receipts"
            :key="receipt.reconciliation_id"
            :data-testid="`reconciliation-${receipt.reconciliation_id}`"
          >
            <td>{{ receipt.reconciliation_no }}</td>
            <td>{{ receipt.receiving_unit }}</td>
            <td>{{ receipt.batch_no }}</td>
            <td>{{ receipt.original_weight }}</td>
            <td>{{ receipt.reversal_weight }}</td>
            <td>{{ receipt.supplement_weight }}</td>
            <td>{{ receipt.net_weight }}</td>
            <td>{{ receipt.settled_weight }}</td>
            <td>{{ receipt.pending_weight }}</td>
            <td>
              <span v-if="recompute[receipt.reconciliation_id] !== undefined">
                {{ recompute[receipt.reconciliation_id] }}
              </span>
              <span v-else>—</span>
            </td>
            <td class="row-actions">
              <button
                class="link"
                type="button"
                :data-testid="`recompute-${receipt.reconciliation_id}`"
                @click="doRecompute(receipt)"
              >按明细复算</button>
            </td>
          </tr>
          <tr v-if="!settlement.receipts.length">
            <td colspan="11" class="empty-state">尚未签发核销回执</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section v-if="settlement && rejected.total" class="panel">
      <h3>拒绝明细（{{ rejected.total }}）</h3>
      <table class="data-table">
        <thead>
          <tr>
            <th>来源文件</th><th>行号</th><th>收货单位</th><th>班次</th><th>修订号</th>
            <th>回单类型</th><th>重量</th><th>拒绝原因</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in rejected.items" :key="item.receipt_id" data-testid="rejected-row">
            <td>{{ item.source_file || '—' }}</td>
            <td>{{ item.line_no }}</td>
            <td>{{ item.receiving_unit || '—' }}</td>
            <td>{{ item.shift || '—' }}</td>
            <td>{{ item.revision || '—' }}</td>
            <td>{{ item.type || '—' }}</td>
            <td>{{ item.weight }}</td>
            <td>{{ item.rejected_reason }}</td>
          </tr>
        </tbody>
      </table>
    </section>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'

import {
  importReceipts,
  loadRejected,
  loadSettlement,
  reconcileManifest,
  rejectReceipt,
  verifyReceipt,
} from '@/api/backend-service'
import type {
  ImportResult,
  ReconciliationReceipt,
  Settlement,
  WeighingDetail,
} from '@/api/backend-service'

const manifestIdInput = ref('1')
const manifestLoaded = ref(false)
const settlement = ref<Settlement | null>(null)
const importResult = ref<ImportResult | null>(null)
const rejected = ref<{ total: number; items: WeighingDetail[] }>({ total: 0, items: [] })
const recompute = ref<Record<number, number>>({})
const csvContent = ref('')
const csvFilename = ref('回单.csv')
const batchNo = ref('')
const importing = ref(false)
const message = ref('')

function currentManifestId(): number | null {
  const value = Number(manifestIdInput.value)
  return Number.isFinite(value) && value > 0 ? value : null
}

async function decodeFile(file: File): Promise<string> {
  const buffer = await file.arrayBuffer()
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buffer)
  } catch {
    return new TextDecoder('gb18030').decode(buffer)
  }
}

async function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  csvFilename.value = file.name
  csvContent.value = await decodeFile(file)
}

async function loadManifest() {
  const id = currentManifestId()
  if (id === null) {
    message.value = '请先填写运单 id'
    return
  }
  message.value = ''
  try {
    settlement.value = await loadSettlement(id)
    manifestLoaded.value = settlement.value.found
    if (!settlement.value.found) message.value = `运单 ${id} 不存在`
    await refreshRejected()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '运单读取失败'
  }
}

async function refreshRejected() {
  const id = currentManifestId()
  if (id === null) return
  rejected.value = await loadRejected(id)
}

async function submitImport() {
  const id = currentManifestId()
  if (id === null) {
    message.value = '请先填写运单 id'
    return
  }
  if (!csvContent.value.trim()) {
    message.value = '请选择回单文件或粘贴回单内容'
    return
  }
  importing.value = true
  message.value = ''
  try {
    importResult.value = await importReceipts(id, csvFilename.value, csvContent.value)
    if (!importResult.value.ok) message.value = importResult.value.message
    await loadManifest()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '回单导入失败'
  } finally {
    importing.value = false
  }
}

async function doReconcile() {
  const id = currentManifestId()
  if (id === null) return
  message.value = ''
  try {
    const result = await reconcileManifest(id)
    message.value = result.message
    if (result.settlement) settlement.value = result.settlement
    recompute.value = {}
    await refreshRejected()
  } catch (error) {
    message.value = error instanceof Error ? error.message : '核销失败'
  }
}

async function doVerify(line: WeighingDetail) {
  const result = await verifyReceipt(line.receipt_id)
  message.value = result.message
  await loadManifest()
}

async function doReject(line: WeighingDetail) {
  const reason = window.prompt('拒绝原因', '手签单未核对') ?? ''
  if (!reason.trim()) return
  const result = await rejectReceipt(line.receipt_id, reason)
  message.value = result.message
  await loadManifest()
}

async function doRecompute(receipt: ReconciliationReceipt) {
  const id = currentManifestId()
  if (id === null) return
  try {
    // 后端按签发时保存的明细快照复算，不读当前回单表。
    const response = await fetch(`/api/weighing/reconciliations/${receipt.reconciliation_id}/recompute`)
    if (!response.ok) throw new Error('复算失败')
    const data = (await response.json()) as Record<string, number | boolean>
    recompute.value[receipt.reconciliation_id] = Number(data['净核销吨数'] ?? 0)
    message.value = data['与签发一致']
      ? '已按签发时的称重明细复算，与签发一致'
      : '回执复算结果与签发快照不一致，请核查'
  } catch {
    message.value = '复算失败'
  }
}

watch(manifestIdInput, () => {
  recompute.value = {}
})

onMounted(() => {
  void loadManifest()
})
</script>

<style scoped>
.panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 14px;
}
.panel h3 { margin: 0 0 8px; font-size: 15px; }
.panel-head { display: flex; justify-content: space-between; align-items: center; }
.csv-input {
  width: 100%;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px;
  font-family: monospace;
  font-size: 12px;
  resize: vertical;
}
.import-result { font-size: 13px; color: #1f6feb; margin: 8px 0 0; }
</style>
