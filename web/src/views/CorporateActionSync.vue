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
  reason?: string | null
  duration_seconds?: number | null
}

/** 启动只读核对：只统计缺口/新鲜度，不写业务表 */
interface StartupCheck {
  checked_at?: string
  status?: string
  scope?: { codes: number; pools: number; holdings: number }
  gap?: {
    missing: number
    never_synced: number
    stale: number
    failed_last_run: number
  }
  pending?: { codes: number }
  freshness?: {
    scope: number
    entries: number
    fresh: number
    last_checked_at: string | null
    last_sync_at: string | null
    last_success_date: string | null
  }
  error?: string | null
}

/** 写入审计（启动/定时/手工） */
interface SyncHistoryItem {
  at: string
  trigger: string
  status: string
  requested?: number
  added?: number
  updated?: number
  failed?: number
  duration_seconds?: number | null
  reason?: string | null
}

/** 覆盖边界：上游能给什么、库里到哪、还有多少票待刷新（后端只读统计） */
interface CoverageBoundary {
  upstream: {
    provider: string
    event_types: string[]
    not_provided: string[]
    paged: boolean
    per_code_call: boolean
    per_10_share: string
  }
  events: {
    total: number
    codes: number
    first_ex_date: string | null
    last_ex_date: string | null
    by_type: Record<string, number>
    first_by_type: Record<string, string | null>
    by_year: Array<{ year: string; count: number }>
  } | null
  sync: {
    scope: number
    entries: number
    never_synced: number
    stale: number
    fresh: number
    window: string[]
    window_note: string
    last_checked_at: string | null
  }
}

interface CoverageResp {
  pools: PoolCoverage[]
  holdings: HoldingsCoverage
  totals: CoverageTotals
  boundary?: CoverageBoundary | null
  last_sync: SyncState
  startup_check?: StartupCheck | null
  history?: SyncHistoryItem[]
  scheduler: {
    enabled: boolean
    daily_at: string
    on_startup?: boolean
    startup_delay_minutes?: number
    startup_throttle_ms?: number
    p2_allowed: boolean | null
    next_p2_open_at: string | null
  }
  generated_at: string
}

const coverage = ref<CoverageResp | null>(null)
/** 覆盖状态默认折叠：表格较长，需要时再展开（不改变任何取数与口径） */
const coverageCollapsed = ref(true)
const loading = ref(false)
const syncing = ref(false)
const errorMsg = ref('')
const notice = ref('')
/** 'all' = 全部池；数字 = 单个池 */
const scope = ref<'all' | number>('all')
const lastResult = ref<SyncResult | null>(null)

const scopeOptions = computed(() => coverage.value?.pools ?? [])
const boundary = computed(() => coverage.value?.boundary ?? null)
const startupCheck = computed(() => coverage.value?.startup_check ?? null)

const EVENT_TYPE_TEXT: Record<string, string> = {
  dividend: '现金分红',
  split: '送转',
  rights: '配股（不接入账）',
  suspend: '停复牌',
  delist: '退市',
  seasoned_issue: '增发',
}

function typeText(list?: string[]): string {
  return (list ?? []).map((t) => EVENT_TYPE_TEXT[t] || t).join(' / ')
}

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
  if (trigger === 'startup') return '启动补数'
  if (trigger === 'scheduled') return '定时'
  if (trigger === 'manual') return '手工'
  if (trigger === 'cli') return '命令行'
  return trigger || '—'
}

function fmtDuration(raw?: number | null): string {
  if (raw === null || raw === undefined) return '—'
  return `${Number(raw).toFixed(1)}s`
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

// 审计诊断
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

// 公司行为批量录入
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

  <!-- 00 覆盖边界：把「上游没有」与「我们漏了」分开，避免误读为补不齐 -->
  <div class="frame" data-test="ca-boundary">
    <div class="frame-head">
      <span class="frame-num">00</span>
      <span class="frame-title">覆盖边界</span>
      <span class="frame-caption">上游能给什么 / 库里到哪 / 还有多少票待刷新</span>
    </div>
    <div class="frame-body">
      <div v-if="!boundary" class="empty-state">暂无边界数据</div>
      <template v-else>
        <div class="ca-boundary">
          <div class="ca-boundary-item">
            <div class="ca-boundary-label">上游 · 通达信</div>
            <div>接口 <code>{{ boundary.upstream.provider }}</code>，逐票调用{{ boundary.upstream.paged ? '、有分页' : '、无分页' }}</div>
            <div>可提供：{{ typeText(boundary.upstream.event_types) }}</div>
            <div class="ca-warn">不提供：{{ typeText(boundary.upstream.not_provided) }}（这类事件只能手工登记）</div>
            <div class="ca-dim">{{ boundary.upstream.per_10_share }}</div>
          </div>
          <div class="ca-boundary-item">
            <div class="ca-boundary-label">库内已落库</div>
            <template v-if="boundary.events">
              <div>区间 {{ boundary.events.first_ex_date || '—' }} ~ {{ boundary.events.last_ex_date || '—' }}</div>
              <div>共 {{ boundary.events.total }} 条 / {{ boundary.events.codes }} 只票</div>
              <div>
                按类型：
                <span v-for="(cnt, kind) in boundary.events.by_type" :key="kind" class="ca-chip">
                  {{ EVENT_TYPE_TEXT[kind] || kind }} {{ cnt }}
                </span>
              </div>
              <div class="ca-dim">
                各类型最早：{{ Object.entries(boundary.events.first_by_type).map(([k, v]) => `${EVENT_TYPE_TEXT[k] || k} ${v || '—'}`).join(' · ') }}
              </div>
            </template>
            <div v-else class="ca-dim">统计不可用</div>
          </div>
          <div class="ca-boundary-item">
            <div class="ca-boundary-label">同步新鲜度</div>
            <div>
              范围 {{ boundary.sync.scope }} 只 · 从未同步
              <b :class="{ 'ca-warn': boundary.sync.never_synced > 0 }">{{ boundary.sync.never_synced }}</b>
              · 待刷新
              <b :class="{ 'ca-warn': boundary.sync.stale > 0 }">{{ boundary.sync.stale }}</b>
              · 新鲜 {{ boundary.sync.fresh }}
            </div>
            <div>取数窗口：{{ boundary.sync.window_note }}</div>
            <div class="ca-dim">最近核对：{{ fmtTime(boundary.sync.last_checked_at) }}</div>
          </div>
          <div class="ca-boundary-item" data-test="ca-startup-check">
            <div class="ca-boundary-label">启动只读核对（不写库）</div>
            <div v-if="!startupCheck" class="ca-dim">本次启动暂无核对记录</div>
            <template v-else>
              <div>
                核对时间 {{ fmtTime(startupCheck.checked_at) }} ·
                <span class="badge" :class="startupCheck.status === 'ok' ? 'badge-green' : 'badge-red'">
                  {{ startupCheck.status === 'ok' ? '完成' : '失败' }}
                </span>
              </div>
              <template v-if="startupCheck.status === 'ok'">
                <div>
                  范围 {{ startupCheck.scope?.codes ?? '—' }} 只 · 本次核对缺口
                  <b :class="{ 'ca-warn': (startupCheck.gap?.missing ?? 0) > 0 }">
                    {{ startupCheck.gap?.missing ?? '—' }}
                  </b>
                </div>
                <div class="ca-dim">
                  从未同步 {{ startupCheck.gap?.never_synced ?? '—' }} ·
                  已过期 {{ startupCheck.gap?.stale ?? '—' }} ·
                  上次失败 {{ startupCheck.gap?.failed_last_run ?? '—' }}
                </div>
                <div class="ca-dim">
                  上次同步 {{ fmtTime(startupCheck.freshness?.last_sync_at) }} ·
                  最近成功日 {{ startupCheck.freshness?.last_success_date || '—' }} ·
                  新鲜 {{ startupCheck.freshness?.fresh ?? '—' }}/{{ startupCheck.freshness?.scope ?? '—' }}
                </div>
              </template>
              <div v-else class="ca-warn">{{ startupCheck.error || '核对失败' }}</div>
            </template>
          </div>
        </div>
        <div v-if="boundary.events?.by_year?.length" class="ca-years" data-test="ca-years">
          <div class="ca-years-head">
            <span class="ca-dim">按年条数</span>
            <span class="ca-dim">共 {{ boundary.events.by_year.length }} 个年度 · 单位：条</span>
          </div>
          <div class="ca-years-grid">
            <span v-for="item in boundary.events.by_year" :key="item.year" class="ca-year-cell">
              <b>{{ item.year }}</b><span>{{ item.count }}</span>
            </span>
          </div>
        </div>
        <p class="form-hint" style="margin:8px 0 0">
          「待刷新」= 上次核对早于最近一个收盘交易日，只有重同步才能把新公告的分红/送转补进来；
          从未同步/待刷新为 0 且诊断为空，才说明「补齐了」。同步范围 = 全部股票池 ∪ 回测涉及池 ∪
          各会话最新持仓，范围外的票不会被同步；上游不提供的停复牌/退市/增发也不在此列。
        </p>
      </template>
    </div>
  </div>

  <!-- 01 除权事件诊断 -->
  <div class="frame" data-test="corporate-action-diagnostics">
    <div class="frame-head">
      <span class="frame-num">01</span>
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

  <!-- 02 覆盖状态（默认折叠：表格较高，按需展开） -->
  <div class="frame" data-test="ca-coverage">
    <div class="frame-head coverage-head" data-test="coverage-toggle"
         @click="coverageCollapsed = !coverageCollapsed">
      <span class="frame-num">02</span>
      <span class="frame-title">覆盖状态</span>
      <span class="frame-caption" v-if="coverage">
        统计时间 {{ fmtTime(coverage.generated_at) }}
      </span>
      <span class="frame-actions ca-cov-toggle">
        <span class="ca-cov-caret" :class="{ open: !coverageCollapsed }">▶</span>
        <span>{{ coverageCollapsed ? '展开' : '收起' }}</span>
      </span>
    </div>
    <div class="frame-body" v-if="!coverageCollapsed" data-test="ca-coverage-body">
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
          幂等：清单新鲜且无变更的票跳过；单票失败记 failed，下轮自动重试。
        </span>
      </div>

      <div class="ca-scheduler" v-if="coverage">
        自动同步：{{ coverage.scheduler.enabled ? '已启用' : '已关闭' }}
        · 交易日 {{ coverage.scheduler.daily_at }} 后
        · 启动补数
        {{ coverage.scheduler.on_startup
          ? `开启（延迟 ${coverage.scheduler.startup_delay_minutes ?? 0} 分钟）`
          : '关闭（启动只读核对）' }}
        · TQ 闸 P2
        {{ coverage.scheduler.p2_allowed === true ? '放行中' : coverage.scheduler.p2_allowed === false ? '未放行' : '状态未知' }}
        <template v-if="coverage.scheduler.next_p2_open_at">
          （下次可用 {{ fmtTime(coverage.scheduler.next_p2_open_at) }}）
        </template>
      </div>
    </div>
  </div>

  <!-- 03 最近一次同步 -->
  <div class="frame">
    <div class="frame-head">
      <span class="frame-num">03</span>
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
          </template>
        </div>
        <div v-if="coverage.last_sync.result?.failed.length" class="ca-failed">
          失败代码（{{ coverage.last_sync.result.failed.length }}）：
          <code>{{ coverage.last_sync.result.failed.slice(0, 30).join(', ') }}</code>
          <template v-if="coverage.last_sync.result.failed.length > 30">…</template>
        </div>
        <div v-if="lastResult" class="ca-scheduler">
          本次结果：requested {{ lastResult.requested }} · added {{ lastResult.added }}
          · updated {{ lastResult.updated }} · failed {{ lastResult.failed.length }}
        </div>
      </template>
      <div v-if="coverage?.history?.length" class="ca-history" data-test="ca-history">
        <div class="ca-dim" style="margin:10px 0 4px">写入审计（最近 {{ coverage.history.length }} 次，启动/定时/手工）</div>
        <div v-for="(h, i) in coverage.history" :key="`${h.at}-${h.trigger}-${i}`" class="ca-history-row">
          <span>{{ fmtTime(h.at) }}</span>
          <span>{{ triggerText(h.trigger) }}</span>
          <span class="badge" :class="statusBadge(h.status)">{{ h.status }}</span>
          <span>新增 {{ h.added ?? 0 }} · 更新 {{ h.updated ?? 0 }} · 失败 {{ h.failed ?? 0 }}</span>
          <span class="ca-dim">耗时 {{ fmtDuration(h.duration_seconds) }}</span>
          <span v-if="h.reason" class="ca-warn">{{ h.reason }}</span>
        </div>
      </div>
      <p class="form-hint" style="margin:8px 0 0">
        requested = 本次实际打 TQ 的票数（只补缺失时已过滤）；covered / no_events = 取到事件 /
        取数成功但无事件；added / updated = 新增 / 变更的事件行数；rights = 其中的配股行数（只标记不接入账）。
      </p>
    </div>
  </div>

  <!-- 04 审计诊断 -->
  <div class="frame">
    <div class="frame-head">
      <span class="frame-num">04</span>
      <span class="frame-title">审计诊断</span>
    </div>
    <div class="frame-body">
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <button class="btn btn-sm" :disabled="diagBusy" @click="runDiagnostics">
          {{ diagBusy ? '诊断中…' : '运行诊断（dry-run）' }}
        </button>
      </div>
      <div v-if="diagResult" style="margin-top:8px;font-size:12px">
        核对票数: {{ diagResult.codes_checked ?? '—' }} | 发现问题: {{ (diagResult.issues ?? []).length }} 项
        <div v-for="(iss, i) in (diagResult.issues || []).slice(0, 10)" :key="i"
             style="color:var(--warn);margin-top:4px">
          {{ JSON.stringify(iss) }}
        </div>
      </div>
    </div>
  </div>

  <!-- 05 批量录入 -->
  <div class="frame">
    <div class="frame-head">
      <span class="frame-num">05</span>
      <span class="frame-title">批量录入</span>
      <span class="frame-caption">CSV：code,event_type,ex_date,cash_per_share,share_ratio,note</span>
    </div>
    <div class="frame-body">
      <textarea v-model="batchText" rows="4" style="width:100%;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card-bg);color:var(--ink);font-family:var(--font-mono,monospace);font-size:12px"
                placeholder="600011,dividend,2026-06-15,0.35,,&#10;600011,split,2026-06-15,,0.3,"></textarea>
      <div style="margin-top:6px">
        <button class="btn btn-primary btn-sm" :disabled="batchBusy" @click="doBatch">
          {{ batchBusy ? '录入中…' : '批量录入' }}
        </button>
        <span v-if="batchMsg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ batchMsg }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ca-dim {
  color: var(--ink-faint);
  font-size: 11px;
  letter-spacing: 0.04em;
}
.ca-warn {
  color: var(--warn);
}
.ca-boundary {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 12px;
}
.ca-boundary-item {
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: 6px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--ink-soft);
}
.ca-boundary-label {
  font-size: 11px;
  letter-spacing: 0.06em;
  color: var(--ink-faint);
  margin-bottom: 4px;
}
.ca-chip {
  display: inline-block;
  margin-right: 6px;
  padding: 0 6px;
  border: 1px solid var(--line);
  border-radius: 4px;
  font-size: 11px;
  color: var(--ink-soft);
}
/* 按年条数：标题行 + 自适应网格，避免年份多时挤成一行 */
.ca-years { margin-top: 10px; }
.ca-years-head {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 6px;
}
.ca-years-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(88px, 1fr));
  gap: 6px;
}
.ca-year-cell {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px;
  padding: 4px 8px;
  border: 1px solid var(--line);
  border-radius: 4px;
  font-size: 11px;
  color: var(--ink-soft);
  font-variant-numeric: tabular-nums;
}
.ca-year-cell b { color: var(--ink); font-weight: 600; }
/* 覆盖状态折叠头 */
.coverage-head { cursor: pointer; user-select: none; }
.ca-cov-toggle { font-size: 11px; font-weight: 400; color: var(--ink-soft); }
.ca-cov-caret {
  display: inline-block;
  font-size: 9px;
  transition: transform 0.15s ease;
}
.ca-cov-caret.open { transform: rotate(90deg); }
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
.ca-history {
  margin-top: 6px;
  padding-top: 8px;
  border-top: 1px dashed var(--line);
}
.ca-history-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 14px;
  font-size: 12px;
  color: var(--ink-soft);
  padding: 3px 0;
}
</style>
