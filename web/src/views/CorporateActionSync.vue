<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, getCorporateActionDiagnostics, type CorporateActionDiagnostic } from '../api'

interface PoolCoverage {
  pool_id: number
  pool_name: string
  total: number
  covered: number
  no_events: number
  failed: number
  missing: number
}

interface CoverageTotals {
  total: number
  covered: number
  no_events: number
  failed: number
  missing: number
}

interface HoldingsCoverage extends CoverageTotals {
  codes: string[]
}

interface SyncResult {
  requested: number
  covered: string[]
  no_events: string[]
  failed: string[]
  added: number
  updated: number
  rights: number
}

interface SyncState {
  last_run_at?: string
  last_success_date?: string
  trigger?: string
  status?: string
  result?: {
    requested: number
    covered: number
    no_events: number
    failed: string[]
    added: number
    updated: number
    rights: number
  }
  message?: string
}

interface CoverageResp {
  pools: PoolCoverage[]
  holdings: HoldingsCoverage
  totals: CoverageTotals
  last_sync: SyncState
  scheduler: {
    enabled: boolean
    daily_at: string
    p2_allowed: boolean | null
    next_p2_open_at: string | null
  }
  generated_at: string
}

const coverage = ref<CoverageResp | null>(null)
const loading = ref(false)
const syncing = ref(false)
const errorMsg = ref('')
const notice = ref('')
/** 'all' = 全部池；数字 = 单个池 */
const scope = ref<'all' | number>('all')
const lastResult = ref<SyncResult | null>(null)

const scopeOptions = computed(() => coverage.value?.pools ?? [])

function fmtTime(raw?: string | null): string {
  if (!raw) return '—'
  return raw.replace('T', ' ').slice(0, 19)
}

function statusBadge(status?: string): string {
  if (status === 'success' || status === 'skipped') return 'badge-green'
  if (status === 'failed') return 'badge-red'
  return 'badge-gray'
}

function triggerText(trigger?: string): string {
  if (trigger === 'scheduled') return '定时'
  if (trigger === 'manual') return '手工'
  if (trigger === 'cli') return '命令行'
  return trigger || '—'
}

async function loadCoverage() {
  loading.value = true
  errorMsg.value = ''
  try {
    const res = await api.get('/corporate-actions/coverage')
    coverage.value = res.data.data as CoverageResp
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : '覆盖状态加载失败'
  } finally {
    loading.value = false
  }
}

async function syncMissing() {
  if (syncing.value) return
  syncing.value = true
  errorMsg.value = ''
  notice.value = ''
  try {
    const payload: Record<string, unknown> = { only_missing: true }
    if (scope.value === 'all') {
      const ids = (coverage.value?.pools ?? []).map((p) => p.pool_id)
      if (ids.length) payload.pool_ids = ids
    } else {
      payload.pool_ids = [scope.value]
    }
    const res = await api.post('/corporate-actions/sync', payload)
    const data = res.data.data as SyncResult & { skipped?: boolean; message?: string }
    lastResult.value = data
    notice.value = data.skipped
      ? (data.message || '当前无缺失代码')
      : `同步完成：新增 ${data.added} 条、更新 ${data.updated} 条、失败 ${data.failed.length} 只`
    await loadCoverage()
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : '同步失败'
  } finally {
    syncing.value = false
  }
}

onMounted(() => {
  loadCoverage()
  loadDiagnostics()
})

// ---- 除权事件诊断（未登记的公司行为，按「复权/原始收盘比值跳变」推测）----
const diagnostics = ref<CorporateActionDiagnostic[]>([])
const diagnosticsTotal = ref(0)
const diagnosticsBusy = ref(false)
const diagnosticsError = ref('')

async function loadDiagnostics() {
  diagnosticsBusy.value = true
  diagnosticsError.value = ''
  try {
    const data = await getCorporateActionDiagnostics({ page: 1, page_size: 100 })
    diagnostics.value = data.items || []
    diagnosticsTotal.value = data.total || 0
  } catch (e: any) {
    diagnostics.value = []
    diagnosticsError.value = e?.response?.data?.message || e?.message || '诊断加载失败'
  } finally {
    diagnosticsBusy.value = false
  }
}


// 审计诊断（2026-11-28 前端接通）
const diagBusy = ref(false)
const diagResult = ref<{ codes_checked?: number; issues?: Array<Record<string, unknown>> } | null>(null)
async function runDiagnostics() {
  diagBusy.value = true
  try {
    const { getCADiagnostics } = await import('../api/index')
    diagResult.value = await getCADiagnostics(true)
  } catch (e: any) { alert(`诊断失败: ${e?.message || e}`) }
  finally { diagBusy.value = false }
}

// 公司行为批量录入（2026-11-28 前端接通）
const batchText = ref('')
const batchBusy = ref(false)
const batchMsg = ref('')
async function doBatch() {
  if (!batchText.value.trim()) { batchMsg.value = '请粘贴 CSV 行'; return }
  batchBusy.value = true; batchMsg.value = ''
  try {
    const lines = batchText.value.trim().split('\n').filter(l => l.trim())
    const rows = lines.map(l => {
      const [code, event_type, ex_date, cash_per_share, share_ratio, note] = l.split(',').map(s => s.trim())
      return { code, event_type, ex_date, cash_per_share: cash_per_share ? Number(cash_per_share) : undefined,
               share_ratio: share_ratio ? Number(share_ratio) : undefined, note: note || '' }
    })
    const { batchCorporateActions } = await import('../api/index')
    const r = await batchCorporateActions(rows)
    batchMsg.value = `批量录入完成（added=${r.added ?? 0}）`
    batchText.value = ''
  } catch (e: any) { batchMsg.value = e?.message || '批量录入失败' }
  finally { batchBusy.value = false }
}
</script>

<template>
  <div class="page-head">
    <div class="page-head-left">
      <span class="page-head-crumb">系统 / 公司行为</span>
      <span class="page-head-title">公司行为同步</span>
    </div>
    <div class="page-head-actions">
      <button class="btn" :disabled="loading || syncing" @click="loadCoverage">
        {{ loading ? '刷新中…' : '刷新状态' }}
      </button>
    </div>
  </div>

  <div v-if="errorMsg" class="card" style="padding:12px;color:var(--red);margin-bottom:16px">
    {{ errorMsg }}
  </div>
  <div v-if="notice" class="card" style="padding:12px;color:var(--green);margin-bottom:16px">
    {{ notice }}
  </div>

  <!-- 除权事件诊断：收盘后按「复权/原始收盘比值跳变」推测的未登记公司行为 -->
  <div class="frame" data-test="corporate-action-diagnostics">
    <div class="frame-head">
      <span class="frame-num">00</span>
      <span class="frame-title">除权事件诊断</span>
      <span class="frame-caption">
        共 {{ diagnosticsTotal }} 条待核对（最多显示 100 条）
      </span>
      <button class="btn btn-sm" style="margin-left:auto"
              :disabled="diagnosticsBusy" data-test="diagnostics-refresh"
              @click="loadDiagnostics">
        {{ diagnosticsBusy ? '检测中…' : '↻ 刷新诊断' }}
      </button>
    </div>
    <div class="frame-body">
      <p class="form-hint" style="margin:0 0 8px">
        判据：前复权/不复权收盘价比值在相邻交易日跳变超过阈值，推测存在未登记的除权除息；
        仅作提示（heuristic），核对后到「公司行为」补登记，否则该票的止损/成本基准可能失真。
      </p>
      <div v-if="diagnosticsError" style="color:var(--red);font-size:12px;margin-bottom:8px">
        {{ diagnosticsError }}
      </div>
      <div v-if="diagnosticsBusy && !diagnostics.length">加载中…</div>
      <div v-else-if="!diagnostics.length" class="empty-state">暂无待核对诊断</div>
      <div v-else class="table-wrap">
        <table>
          <thead><tr>
            <th>#</th><th>代码</th><th>破口日</th><th>前一交易日</th>
            <th>推算跌幅</th><th>昨收</th><th>推算除权价</th>
            <th>推测类型</th><th>来源</th><th>检出时间</th>
          </tr></thead>
          <tbody>
            <tr v-for="d in diagnostics" :key="d.id">
              <td>{{ d.id }}</td>
              <td>{{ d.code }}</td>
              <td>{{ d.break_date || '—' }}</td>
              <td>{{ d.prev_trade_date || '—' }}</td>
              <td>{{ d.implied_drop_pct === null ? '—' : d.implied_drop_pct + '%' }}</td>
              <td>{{ d.prev_close ?? '—' }}</td>
              <td>{{ d.implied_ex_price ?? '—' }}</td>
              <td>{{ d.suspected_event_type || '—' }}</td>
              <td>{{ d.source || '—' }}</td>
              <td>{{ fmtTime(d.created_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <div class="frame">
    <div class="frame-head">
      <span class="frame-num">01</span>
      <span class="frame-title">覆盖状态</span>
      <span class="frame-caption" v-if="coverage">
        统计时间 {{ fmtTime(coverage.generated_at) }}
      </span>
    </div>
    <div class="frame-body">
      <div v-if="loading && !coverage">加载中…</div>
      <div v-else-if="!coverage || !coverage.pools.length" class="empty-state">
        暂无股票池数据
      </div>
      <div v-else class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>股票池</th>
              <th>总数</th>
              <th>covered</th>
              <th>no_events</th>
              <th>failed</th>
              <th>missing</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="p in coverage.pools" :key="p.pool_id">
              <td>{{ p.pool_name }} <span class="ca-dim">#{{ p.pool_id }}</span></td>
              <td>{{ p.total }}</td>
              <td>{{ p.covered }}</td>
              <td>{{ p.no_events }}</td>
              <td>
                <span class="badge" :class="p.failed ? 'badge-red' : 'badge-gray'">
                  {{ p.failed }}
                </span>
              </td>
              <td>
                <span class="badge" :class="p.missing ? 'badge-orange' : 'badge-green'">
                  {{ p.missing }}
                </span>
              </td>
            </tr>
            <tr v-if="coverage.holdings.codes.length">
              <td>池外持仓 <span class="ca-dim">{{ coverage.holdings.codes.length }} 只</span></td>
              <td>{{ coverage.holdings.total }}</td>
              <td>{{ coverage.holdings.covered }}</td>
              <td>{{ coverage.holdings.no_events }}</td>
              <td>
                <span class="badge" :class="coverage.holdings.failed ? 'badge-red' : 'badge-gray'">
                  {{ coverage.holdings.failed }}
                </span>
              </td>
              <td>
                <span class="badge" :class="coverage.holdings.missing ? 'badge-orange' : 'badge-green'">
                  {{ coverage.holdings.missing }}
                </span>
              </td>
            </tr>
            <tr>
              <td><b>合计</b></td>
              <td><b>{{ coverage.totals.total }}</b></td>
              <td><b>{{ coverage.totals.covered }}</b></td>
              <td><b>{{ coverage.totals.no_events }}</b></td>
              <td><b>{{ coverage.totals.failed }}</b></td>
              <td>
                <b class="badge" :class="coverage.totals.missing ? 'badge-orange' : 'badge-green'">
                  {{ coverage.totals.missing }}
                </b>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="ca-toolbar">
        <label class="ca-label">同步范围</label>
        <select v-model="scope" class="field-select" :disabled="syncing">
          <option value="all">全部池（只补缺失）</option>
          <option v-for="p in scopeOptions" :key="p.pool_id" :value="p.pool_id">
            {{ p.pool_name }}（missing {{ p.missing }}）
          </option>
        </select>
        <button class="btn btn-primary" :disabled="syncing || loading" @click="syncMissing">
          {{ syncing ? '同步中…' : '同步公司行为' }}
        </button>
        <span class="ca-hint">
          幂等：已覆盖的票自动跳过；单票失败记 failed，下轮自动重试。
        </span>
      </div>

      <div class="ca-scheduler" v-if="coverage">
        自动同步：{{ coverage.scheduler.enabled ? '已启用' : '已关闭' }}
        · 交易日 {{ coverage.scheduler.daily_at }} 后
        · TQ 闸 P2
        {{ coverage.scheduler.p2_allowed === true ? '放行中' : coverage.scheduler.p2_allowed === false ? '未放行' : '状态未知' }}
        <template v-if="coverage.scheduler.next_p2_open_at">
          （下次可用 {{ fmtTime(coverage.scheduler.next_p2_open_at) }}）
        
<!-- 审计诊断（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>审计诊断</b>
    <button class="btn btn-sm" :disabled="diagBusy" @click="runDiagnostics">
      {{ diagBusy ? '诊断中…' : '运行诊断（dry-run）' }}</button>
  </div>
  <div v-if="diagResult" style="margin-top:8px;font-size:12px">
    核对票数: {{ diagResult.codes_checked ?? '—' }} | 发现问题: {{ (diagResult.issues ?? []).length }} 项
    <div v-for="(iss, i) in (diagResult.issues || []).slice(0, 10)" :key="i" style="color:var(--warn);margin-top:4px">
      {{ JSON.stringify(iss) }}
    </div>
  </div>
</div>

<!-- 批量录入（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <b>批量录入（CSV：code,event_type,ex_date,cash_per_share,share_ratio,note）</b>
  <textarea v-model="batchText" rows="4" style="width:100%;margin-top:6px;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card-bg);color:var(--ink);font-family:var(--font-mono,monospace);font-size:12px"
            placeholder="600011,dividend,2026-06-15,0.35,,&#10;600011,split,2026-06-15,,0.3,"></textarea>
  <div style="margin-top:6px">
    <button class="btn btn-primary btn-sm" :disabled="batchBusy" @click="doBatch">
      {{ batchBusy ? '录入中…' : '批量录入' }}</button>
    <span v-if="batchMsg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ batchMsg }}</span>
  </div>
</div>
</template>
      </div>
    </div>
  </div>

  <div class="frame">
    <div class="frame-head">
      <span class="frame-num">02</span>
      <span class="frame-title">最近一次同步</span>
    </div>
    <div class="frame-body">
      <div v-if="!coverage || !coverage.last_sync || !coverage.last_sync.last_run_at" class="empty-state">
        暂无同步记录
      </div>
      <template v-else>
        <div class="ca-summary">
          <span>
            <span class="ca-dim">时间</span>
            {{ fmtTime(coverage.last_sync.last_run_at) }}
          </span>
          <span>
            <span class="ca-dim">触发</span>
            {{ triggerText(coverage.last_sync.trigger) }}
          </span>
          <span>
            <span class="ca-dim">结果</span>
            <span class="badge" :class="statusBadge(coverage.last_sync.status)">
              {{ coverage.last_sync.status || '—' }}
            </span>
          </span>
          <template v-if="coverage.last_sync.result">
            <span><span class="ca-dim">requested</span> {{ coverage.last_sync.result.requested }}</span>
            <span><span class="ca-dim">covered</span> {{ coverage.last_sync.result.covered }}</span>
            <span><span class="ca-dim">no_events</span> {{ coverage.last_sync.result.no_events }}</span>
            <span><span class="ca-dim">failed</span> {{ coverage.last_sync.result.failed.length }}</span>
            <span><span class="ca-dim">added</span> {{ coverage.last_sync.result.added }}</span>
            <span><span class="ca-dim">updated</span> {{ coverage.last_sync.result.updated }}</span>
            <span><span class="ca-dim">rights</span> {{ coverage.last_sync.result.rights }}</span>
          
<!-- 审计诊断（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>审计诊断</b>
    <button class="btn btn-sm" :disabled="diagBusy" @click="runDiagnostics">
      {{ diagBusy ? '诊断中…' : '运行诊断（dry-run）' }}</button>
  </div>
  <div v-if="diagResult" style="margin-top:8px;font-size:12px">
    核对票数: {{ diagResult.codes_checked ?? '—' }} | 发现问题: {{ (diagResult.issues ?? []).length }} 项
    <div v-for="(iss, i) in (diagResult.issues || []).slice(0, 10)" :key="i" style="color:var(--warn);margin-top:4px">
      {{ JSON.stringify(iss) }}
    </div>
  </div>
</div>

<!-- 批量录入（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <b>批量录入（CSV：code,event_type,ex_date,cash_per_share,share_ratio,note）</b>
  <textarea v-model="batchText" rows="4" style="width:100%;margin-top:6px;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card-bg);color:var(--ink);font-family:var(--font-mono,monospace);font-size:12px"
            placeholder="600011,dividend,2026-06-15,0.35,,&#10;600011,split,2026-06-15,,0.3,"></textarea>
  <div style="margin-top:6px">
    <button class="btn btn-primary btn-sm" :disabled="batchBusy" @click="doBatch">
      {{ batchBusy ? '录入中…' : '批量录入' }}</button>
    <span v-if="batchMsg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ batchMsg }}</span>
  </div>
</div>
</template>
        </div>
        <div v-if="coverage.last_sync.result?.failed.length" class="ca-failed">
          失败代码（{{ coverage.last_sync.result.failed.length }}）：
          <code>{{ coverage.last_sync.result.failed.slice(0, 30).join(', ') }}</code>
          <template v-if="coverage.last_sync.result.failed.length > 30">…
<!-- 审计诊断（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>审计诊断</b>
    <button class="btn btn-sm" :disabled="diagBusy" @click="runDiagnostics">
      {{ diagBusy ? '诊断中…' : '运行诊断（dry-run）' }}</button>
  </div>
  <div v-if="diagResult" style="margin-top:8px;font-size:12px">
    核对票数: {{ diagResult.codes_checked ?? '—' }} | 发现问题: {{ (diagResult.issues ?? []).length }} 项
    <div v-for="(iss, i) in (diagResult.issues || []).slice(0, 10)" :key="i" style="color:var(--warn);margin-top:4px">
      {{ JSON.stringify(iss) }}
    </div>
  </div>
</div>

<!-- 批量录入（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <b>批量录入（CSV：code,event_type,ex_date,cash_per_share,share_ratio,note）</b>
  <textarea v-model="batchText" rows="4" style="width:100%;margin-top:6px;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card-bg);color:var(--ink);font-family:var(--font-mono,monospace);font-size:12px"
            placeholder="600011,dividend,2026-06-15,0.35,,&#10;600011,split,2026-06-15,,0.3,"></textarea>
  <div style="margin-top:6px">
    <button class="btn btn-primary btn-sm" :disabled="batchBusy" @click="doBatch">
      {{ batchBusy ? '录入中…' : '批量录入' }}</button>
    <span v-if="batchMsg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ batchMsg }}</span>
  </div>
</div>
</template>
        </div>
        <div v-if="lastResult" class="ca-scheduler">
          本次结果：requested {{ lastResult.requested }} · added {{ lastResult.added }}
          · updated {{ lastResult.updated }} · failed {{ lastResult.failed.length }}
        </div>
      
<!-- 审计诊断（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>审计诊断</b>
    <button class="btn btn-sm" :disabled="diagBusy" @click="runDiagnostics">
      {{ diagBusy ? '诊断中…' : '运行诊断（dry-run）' }}</button>
  </div>
  <div v-if="diagResult" style="margin-top:8px;font-size:12px">
    核对票数: {{ diagResult.codes_checked ?? '—' }} | 发现问题: {{ (diagResult.issues ?? []).length }} 项
    <div v-for="(iss, i) in (diagResult.issues || []).slice(0, 10)" :key="i" style="color:var(--warn);margin-top:4px">
      {{ JSON.stringify(iss) }}
    </div>
  </div>
</div>

<!-- 批量录入（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <b>批量录入（CSV：code,event_type,ex_date,cash_per_share,share_ratio,note）</b>
  <textarea v-model="batchText" rows="4" style="width:100%;margin-top:6px;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card-bg);color:var(--ink);font-family:var(--font-mono,monospace);font-size:12px"
            placeholder="600011,dividend,2026-06-15,0.35,,&#10;600011,split,2026-06-15,,0.3,"></textarea>
  <div style="margin-top:6px">
    <button class="btn btn-primary btn-sm" :disabled="batchBusy" @click="doBatch">
      {{ batchBusy ? '录入中…' : '批量录入' }}</button>
    <span v-if="batchMsg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ batchMsg }}</span>
  </div>
</div>
</template>
    </div>
  </div>

<!-- 审计诊断（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>审计诊断</b>
    <button class="btn btn-sm" :disabled="diagBusy" @click="runDiagnostics">
      {{ diagBusy ? '诊断中…' : '运行诊断（dry-run）' }}</button>
  </div>
  <div v-if="diagResult" style="margin-top:8px;font-size:12px">
    核对票数: {{ diagResult.codes_checked ?? '—' }} | 发现问题: {{ (diagResult.issues ?? []).length }} 项
    <div v-for="(iss, i) in (diagResult.issues || []).slice(0, 10)" :key="i" style="color:var(--warn);margin-top:4px">
      {{ JSON.stringify(iss) }}
    </div>
  </div>
</div>

<!-- 批量录入（2026-11-28 前端接通） -->
<div class="card" style="padding:12px;margin-top:12px">
  <b>批量录入（CSV：code,event_type,ex_date,cash_per_share,share_ratio,note）</b>
  <textarea v-model="batchText" rows="4" style="width:100%;margin-top:6px;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card-bg);color:var(--ink);font-family:var(--font-mono,monospace);font-size:12px"
            placeholder="600011,dividend,2026-06-15,0.35,,&#10;600011,split,2026-06-15,,0.3,"></textarea>
  <div style="margin-top:6px">
    <button class="btn btn-primary btn-sm" :disabled="batchBusy" @click="doBatch">
      {{ batchBusy ? '录入中…' : '批量录入' }}</button>
    <span v-if="batchMsg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ batchMsg }}</span>
  </div>
</div>
</template>

<style scoped>
.ca-dim {
  color: var(--ink-faint);
  font-size: 11px;
  letter-spacing: 0.04em;
}
.ca-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--line);
}
.ca-label {
  font-size: 12px;
  color: var(--ink-soft);
}
.ca-hint {
  font-size: 11px;
  color: var(--ink-faint);
}
.ca-scheduler {
  margin-top: 10px;
  font-size: 12px;
  color: var(--ink-soft);
}
.ca-summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 18px;
  font-size: 13px;
}
.ca-failed {
  margin-top: 10px;
  font-size: 12px;
  color: var(--red);
  word-break: break-all;
}
</style>
