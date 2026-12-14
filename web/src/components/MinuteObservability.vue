<template>
  <div class="minute-obs" data-test="minute-obs">
    <template v-if="hasAny">
      <span class="minute-obs-label">取数路由</span>
      <template v-if="routeTotal > 0">
        <span class="badge badge-gray" data-test="route-store">自有存储 {{ route.store }}</span>
        <span class="badge badge-gray" data-test="route-inner">原生/快照 {{ route.inner }}</span>
        <span style="color:var(--ink-soft)">
          累计请求 {{ routeTotal }}（存储占比 {{ storePct }}%）
        </span>
      </template>
      <span v-else style="color:var(--ink-soft)">本轮暂无取数采样</span>

      <span class="minute-obs-label">下载线程</span>
      <template v-if="downloadEnabled">
        <span class="badge" :class="threadClass" data-test="thread-badge">{{ threadText }}</span>
        <span style="color:var(--ink-soft)" data-test="thread-age">{{ ageText }}</span>
        <span v-if="download.thread_error" class="minute-obs-error" data-test="thread-error">
          {{ download.thread_error }}
        </span>
        <span v-if="gaveUp" class="badge badge-red" data-test="gave-up">
          重建已放弃（{{ attempts }} 次）
        </span>
      </template>
      <span v-else-if="downloadKnown" style="color:var(--ink-soft)">内置下载器未启用</span>
      <span v-else style="color:var(--ink-soft)">下载线程状态不可用</span>

      <span class="minute-obs-label">覆盖缺口</span>
      <template v-if="outside !== null">
        <button
          class="btn btn-sm"
          :disabled="!codes.length"
          data-test="coverage-toggle"
          @click="showCodes = !showCodes"
        >池外 {{ outside }} 只{{ codes.length ? '（看样例）' : '' }}</button>
        <span v-if="showCodes && codes.length" class="minute-obs-codes" data-test="coverage-codes">
          {{ codes.join('、') }}
        </span>
      </template>
      <span v-else style="color:var(--ink-soft)">暂无覆盖采样</span>

      <span class="minute-obs-label">缺口台账</span>
      <template v-if="gapKnown">
        <span class="badge" :class="gapClass" data-test="gap-badge">{{ gapText }}</span>
        <span style="color:var(--ink-soft)" data-test="gap-detail">{{ gapDetailText }}</span>
        <button
          class="btn btn-sm"
          :disabled="backfilling"
          data-test="gap-backfill"
          title="按需补数：只补缺日与同日缺标签（盘中只补已闭合、早于当前分钟的标签）"
          @click="runBackfill"
        >{{ backfilling ? '补数中…' : '补数' }}</button>
        <span v-if="backfillText" style="color:var(--ink-soft)" data-test="gap-backfill-result">
          {{ backfillText }}
        </span>
        <span v-if="repairText" style="color:var(--ink-soft)" data-test="gap-repairs">
          {{ repairText }}
        </span>
      </template>
      <span v-else style="color:var(--ink-soft)" data-test="gap-na">暂无缺口台账</span>

      <span class="minute-obs-label" title="分钟下载兜底窗（14:55–14:57）：自有库失败/落后且原生停滞时的 P3 只读兜底，与 TQ 收盘保护窗（14:55–15:10）不是一回事">分钟下载兜底窗</span>
      <template v-if="fallbackEnabled">
        <span
          class="badge"
          :class="fallbackTriggered ? 'badge-red' : 'badge-gray'"
          data-test="fallback-status"
        >{{ fallbackTriggered ? '已触发' : '未触发' }}</span>
        <template v-if="fallbackTriggered">
          <span class="badge badge-gray" data-test="fallback-reason">{{ fallbackReasonText }}</span>
          <span style="color:var(--ink-soft)" data-test="fallback-detail">
            库 lag {{ fallbackLagText }} · 窗口 {{ fallback?.window_state || '—' }}
            · 最近 {{ fallback?.last_trigger_at || '—' }}
          </span>
        </template>
        <span v-else style="color:var(--ink-soft)" data-test="fallback-window">
          允许 {{ fallbackWindowText }}
        </span>
      </template>
      <span v-else-if="fallbackKnown" style="color:var(--ink-soft)" data-test="fallback-disabled">
        未启用
      </span>
      <span v-else style="color:var(--ink-soft)">状态不可用</span>

      <span class="minute-obs-label">限频利用率</span>
      <template v-if="utilKnown">
        <span class="badge" :class="utilClass" data-test="util-rps">{{ utilRpsText }}</span>
        <span class="badge badge-gray" data-test="util-round">{{ utilRoundText }}</span>
        <span style="color:var(--ink-soft)" data-test="util-streak">
          连续高负载 {{ utilization?.high_streak ?? 0 }} · 告警 {{ utilization?.alerts ?? 0 }}
        </span>
        <span class="badge" :class="raiseClass" data-test="util-raise">{{ raiseText }}</span>
      </template>
      <span v-else style="color:var(--ink-soft)" data-test="util-na">暂无采样</span>

      <span class="minute-obs-label">规模建议</span>
      <template v-if="sizingRows.length">
        <button
          class="btn btn-sm"
          data-test="sizing-toggle"
          @click="showSizing = !showSizing"
        >{{ showSizing ? '收起' : `档位建议（${sizingRows.length} 条）` }}</button>
        <span
          v-if="download.sizing?.tier"
          class="badge badge-gray"
          data-test="sizing-current"
        >当前 {{ download.sizing.tier }} 档</span>
      </template>
      <span v-else style="color:var(--ink-soft)">不可用</span>
      <div v-if="showSizing && sizingRows.length" class="minute-obs-table-wrap" data-test="sizing-table">
        <table class="minute-obs-table">
          <thead>
            <tr>
              <th>池规模</th><th>连接</th><th>rps</th><th>单主站</th><th>备注</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in sizingRows"
              :key="row.tier_index"
              :class="{ current: row.tier_index === currentTier }"
            >
              <td>{{ row.tier }}</td>
              <td>{{ row.connections }}</td>
              <td>{{ row.max_req_per_second }}</td>
              <td>{{ row.single_host_sustainable ? '可续' : '需分片' }}</td>
              <td>{{ row.note }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
    <span v-else-if="standalone" data-test="minute-obs-standalone">
      <span class="minute-obs-label">缺口台账</span>
      <span style="color:var(--ink-soft)" data-test="gap-na">暂无连通会话的观测数据</span>
      <button
        class="btn btn-sm"
        :disabled="backfilling"
        data-test="gap-backfill"
        title="按需补数：默认按目标日解析「当天在用的会话」组合池（当日无会话才退回最近会话并显式提示）；只补缺日与同日缺标签"
        @click="runBackfill"
      >{{ backfilling ? '补数中…' : '补数' }}</button>
      <span v-if="backfillText" style="color:var(--ink-soft)" data-test="gap-backfill-result">
        {{ backfillText }}
      </span>
    </span>
    <span v-else style="color:var(--ink-soft)" data-test="minute-obs-empty">
      暂无分钟下载观测数据（会话启动后可见）
    </span>
  </div>
</template>

<script setup lang="ts">
// 分钟下载观测（只读展示）：取数路由 / 下载线程 / 覆盖缺口。
// 口径是观测信息，不是故障：只有线程已死或监督 gave_up 才用警示色。
import { computed, ref } from 'vue'

import { backfillLiveMinute } from '../api'

interface RouteLike { requests?: number; store?: number; inner?: number }
interface CoverageLike {
  outside_pool?: number
  outside_codes?: string[]
  pool_known?: boolean
}
interface SupervisionLike { attempts_in_window?: number; gave_up?: boolean }
interface FallbackLike {
  enabled?: boolean
  triggered?: boolean
  reason?: string
  store_lag_minutes?: number | null
  window_state?: string
  last_trigger_at?: string | null
  window?: { start?: string; end?: string; state?: string }
}
interface UtilizationLike {
  actual_rps?: number | null
  rps_cap?: number | null
  rps_ratio?: number | null
  round_seconds?: number | null
  interval_seconds?: number | null
  elapsed_ratio?: number | null
  high_streak?: number
  saturated?: boolean
  alerts?: number
  last_alert_at?: string | null
  last_alert_reason?: string
  auto_raised_tiers?: number
  max_raise_tiers?: number
  raise_exhausted?: boolean
  explicit_override?: boolean
}
interface SizingRowLike {
  tier_index?: number
  tier?: string
  connections?: number
  max_req_per_second?: number
  single_host_sustainable?: boolean
  note?: string
}
interface SizingLike {
  tier_index?: number | null
  tier?: string
  table?: SizingRowLike[]
}
interface GapRowLike {
  code?: string
  missing_count?: number
  missing?: string[]
  affects_judgment?: boolean
}
interface GapLike {
  trade_date?: string | null
  rows?: number
  flagged?: number
  affects_judgment?: number
  missing_labels?: number
  repaired_at?: string | null
  fallback?: boolean
  sample?: GapRowLike[]
}
interface DownloadLike {
  enabled?: boolean
  alive?: boolean
  stalled?: boolean
  last_round_age_seconds?: number | null
  thread_error?: string | null
  supervision?: SupervisionLike | null
  fallback?: FallbackLike | null
  utilization?: UtilizationLike | null
  sizing?: SizingLike | null
  judgement_gaps?: GapLike | null
  label_repairs?: {
    repaired?: number
    pending?: number
    planned?: number
    gap_scan_day?: string | null
  } | null
}

const props = defineProps<{
  route?: RouteLike | null
  coverage?: CoverageLike | null
  download?: DownloadLike | null
  /** 无会话详情时也渲染「补数」入口（实盘页常驻，用于无 running 会话补历史缺口）。 */
  standalone?: boolean
}>()

const showCodes = ref(false)
const showSizing = ref(false)

const route = computed(() => props.route || {})
const routeTotal = computed(() => {
  const n = Number(route.value.requests)
  return Number.isFinite(n) && n > 0 ? n : 0
})
const storePct = computed(() => {
  if (routeTotal.value <= 0) return 0
  return Math.round((Number(route.value.store) || 0) / routeTotal.value * 100)
})

const download = computed<DownloadLike>(() => props.download || {})
const downloadKnown = computed(() => props.download != null)
const downloadEnabled = computed(() => download.value.enabled === true)
const gaveUp = computed(() => download.value.supervision?.gave_up === true)
const attempts = computed(() => Number(download.value.supervision?.attempts_in_window) || 0)
const dead = computed(
  () => downloadEnabled.value
    && (download.value.alive === false || !!download.value.thread_error),
)
// 字段缺失（alive 既非 true 也非 false）按「未知」处理，不误报红色。
const unknown = computed(
  () => downloadEnabled.value
    && download.value.alive !== true && download.value.alive !== false
    && !download.value.thread_error,
)
const stalled = computed(
  () => downloadEnabled.value && download.value.alive === true && download.value.stalled === true,
)
const threadText = computed(() => {
  if (dead.value) return '已停止'
  if (unknown.value) return '状态未知'
  if (stalled.value) return '停滞'
  return '存活'
})
// 只有「线程已死 / 监督放弃重建」用警示色；停滞与未知仍是观测项，用中性灰。
const threadClass = computed(() => {
  if (dead.value || gaveUp.value) return 'badge-red'
  if (stalled.value || unknown.value) return 'badge-gray'
  return 'badge-green'
})
const ageText = computed(() => {
  const age = download.value.last_round_age_seconds
  if (age === null || age === undefined || !Number.isFinite(Number(age))) {
    return '尚未完成一轮'
  }
  const n = Math.max(0, Math.round(Number(age)))
  if (n < 60) return `最近一轮 ${n} 秒前`
  return `最近一轮 ${Math.floor(n / 60)} 分 ${n % 60} 秒前`
})

const outside = computed(() => {
  const n = props.coverage?.outside_pool
  return typeof n === 'number' && Number.isFinite(n) ? n : null
})
const codes = computed(() => {
  const list = props.coverage?.outside_codes
  return Array.isArray(list) ? list.filter((c) => !!c) : []
})

// --- 保护窗兜底（只读、P3）：未触发也要明确展示，不空白 ---
const fallback = computed<FallbackLike | null>(() => download.value.fallback || null)
const fallbackKnown = computed(() => fallback.value != null)
const fallbackEnabled = computed(() => fallback.value?.enabled === true)
const fallbackTriggered = computed(
  () => fallbackEnabled.value && fallback.value?.triggered === true,
)
const fallbackReasonText = computed(() => {
  const raw = String(fallback.value?.reason || '')
  const labels: Record<string, string> = {
    store_read_error: '库读失败',
    store_stale: '库落后',
    native_stalled: '原生停滞',
  }
  const parts = raw.split(',').filter(Boolean).map((r) => labels[r] || r)
  return parts.length ? parts.join(' + ') : '原因未知'
})
const fallbackLagText = computed(() => {
  const lag = fallback.value?.store_lag_minutes
  if (lag === null || lag === undefined) return '未知'
  return `${lag} 分钟`
})
const fallbackWindowText = computed(() => {
  const win = fallback.value?.window
  if (win?.start && win?.end) return `${win.start}–${win.end}`
  return '—'
})

// --- 限频利用率：实际 rps / 上限、轮次耗时 / interval ---
const utilization = computed<UtilizationLike | null>(
  () => download.value.utilization || null,
)
const utilKnown = computed(
  () => utilization.value != null && utilization.value.rps_ratio != null,
)
const utilRpsText = computed(() => {
  const u = utilization.value
  const actual = Number(u?.actual_rps ?? 0)
  const cap = Number(u?.rps_cap ?? 0)
  const ratio = Number(u?.rps_ratio ?? 0)
  return `rps ${actual.toFixed(1)} / ${cap.toFixed(0)}（${Math.round(ratio * 100)}%）`
})
const utilRoundText = computed(() => {
  const u = utilization.value
  const round = Number(u?.round_seconds ?? 0)
  const interval = Number(u?.interval_seconds ?? 0)
  const ratio = Number(u?.elapsed_ratio ?? 0)
  return `轮次 ${round.toFixed(1)}s / ${interval.toFixed(0)}s（${Math.round(ratio * 100)}%）`
})
const utilClass = computed(
  () => (utilization.value?.saturated === true ? 'badge-red' : 'badge-gray'),
)
const raiseText = computed(() => {
  const u = utilization.value
  if (u?.explicit_override) return '人工配置'
  if (u?.raise_exhausted) return '已达上限，仅告警'
  const raised = Number(u?.auto_raised_tiers ?? 0)
  const limit = Number(u?.max_raise_tiers ?? 0)
  return raised > 0 ? `已抬 ${raised}/${limit} 档` : `可抬 0/${limit} 档`
})
const raiseClass = computed(() => {
  const u = utilization.value
  if (u?.raise_exhausted) return 'badge-red'
  return Number(u?.auto_raised_tiers ?? 0) > 0 ? 'badge-green' : 'badge-gray'
})

// --- 按池规模建议配置表（由后端 sizing.table 提供，前端不写死） ---
const sizingRows = computed<SizingRowLike[]>(() => {
  const rows = download.value.sizing?.table
  return Array.isArray(rows) ? rows.filter((r) => r && r.tier) : []
})
const currentTier = computed(() => download.value.sizing?.tier_index ?? null)

// --- 缺口台账（P1）：影响判定的缺口必须可见，且可一键按需补数 ---
const gaps = computed<GapLike | null>(() => download.value.judgement_gaps || null)
const gapKnown = computed(() => gaps.value != null && gaps.value.trade_date != null)
const gapAffects = computed(() => Number(gaps.value?.affects_judgment ?? 0))
const gapText = computed(() => {
  const g = gaps.value
  if (!g) return ''
  const day = g.fallback ? `${g.trade_date}（最近）` : String(g.trade_date)
  if (gapAffects.value > 0) return `${day} · ${gapAffects.value} 只影响判定`
  return `${day} · 无影响判定的缺口`
})
// 有真缺 → 黄色（业务侧数据问题）；否则中性灰，不当故障报红。
const gapClass = computed(() => (gapAffects.value > 0 ? 'badge-orange' : 'badge-gray'))
const gapDetailText = computed(() => {
  const g = gaps.value
  if (!g) return ''
  const parts = [`缺标签 ${Number(g.missing_labels ?? 0)} 个`]
  const sample = (g.sample || [])
    .slice(0, 3)
    .map((s) => `${s.code ?? ''}(${Number(s.missing_count ?? 0)})`)
    .filter(Boolean)
  if (sample.length) parts.push(`样例 ${sample.join('、')}`)
  if (g.repaired_at) parts.push(`上次补数 ${g.repaired_at}`)
  return parts.join(' · ')
})

const backfilling = ref(false)
const backfillText = ref('')

// 标签级回补统计（后端 status().label_repairs）：已补 / 待补 / 本轮计划。
const repairText = computed(() => {
  const r = download.value.label_repairs
  if (!r) return ''
  const parts = [`已补标签 ${Number(r.repaired ?? 0)}`]
  if (Number(r.pending ?? 0) > 0) parts.push(`待补 ${r.pending} 只`)
  if (Number(r.planned ?? 0) > 0) parts.push(`计划 ${r.planned} 票日`)
  return parts.join(' · ')
})
async function runBackfill() {
  if (backfilling.value) return
  backfilling.value = true
  backfillText.value = ''
  try {
    const res = await backfillLiveMinute({})
    const pool = res.pool
    const parts = [`补 ${Number(res.bars || 0)} 根`, `${Number(res.codes || 0)} 只`]
    if (pool?.session_id) {
      const who = pool.session_name || `会话#${pool.session_id}`
      parts.push(`池 ${who} ${Number(pool.pool_size ?? 0)} 只`)
    }
    if (res.truncated) parts.push('已截断')
    if (res.throttled) parts.push('已让行实盘')
    if (Number(res.still_missing || 0) > 0) parts.push(`仍缺 ${res.still_missing} 个标签`)
    backfillText.value = pool?.fallback && res.hint
      ? `⚠ ${res.hint}｜${parts.join(' · ')}`
      : parts.join(' · ')
  } catch (e) {
    backfillText.value = `补数失败：${(e as Error)?.message || '未知错误'}`
  } finally {
    backfilling.value = false
  }
}

const hasAny = computed(
  () => routeTotal.value > 0 || downloadKnown.value || outside.value !== null
    || fallbackKnown.value || utilKnown.value || sizingRows.value.length > 0
    || gapKnown.value,
)
</script>

<style scoped>
.minute-obs {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 8px;
  font-size: 12px;
}
.minute-obs-label {
  color: var(--ink-soft);
  font-weight: 600;
}
.minute-obs-codes {
  color: var(--ink-soft);
  word-break: break-all;
}
.minute-obs-error {
  color: var(--red);
  word-break: break-all;
}
.minute-obs-table-wrap {
  width: 100%;
  overflow-x: auto;
}
.minute-obs-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 11px;
}
.minute-obs-table th,
.minute-obs-table td {
  padding: 4px 6px;
  border-bottom: 1px solid var(--line, rgba(127, 127, 127, 0.2));
  text-align: left;
  white-space: nowrap;
}
.minute-obs-table tr.current {
  background: rgba(64, 158, 255, 0.12);
  font-weight: 600;
}
</style>
