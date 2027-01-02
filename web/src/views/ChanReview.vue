<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { marked } from 'marked'
import { useRouter } from 'vue-router'
import * as echarts from 'echarts'
import PageHeader from '../components/PageHeader.vue'
import TableToolbar from '../components/TableToolbar.vue'
import TablePager from '../components/TablePager.vue'
import FieldLabel from '../components/FieldLabel.vue'
import { useTable } from '../composables/useTable'
import { useTheme } from '../composables/useTheme'
import { applyBase, setThemed, cssVar } from '../utils/chanChartTheme'
import { runStatusLabel, chanOrderStatusLabel } from '../utils/uiLabels'
import {
  getChanReviewDates, getChanReview, rebuildChanReview, getChanSignals,
  getChanReviewIntraday,
  getChanPools,
  getChanUniverse, rebuildChanUniverse,
  getChanChain, runChanChain,
  type ChanChainStatus, type ChanChainStage, type ChanMinute30Coverage,
  submitChanReviewCaliber, getChanReviewCaliberJob,
  getChanDiscipline, getChanBacktestRuns, runChanBacktest, getChanBacktestReportUrl,
  getChanBacktestDetail, deleteChanBacktest,
  getChanDataHealth, refreshChanData, backfillChanMin30,
  getChanHoldingsCurve,
  getChanAccountHoldings, setChanPositionScope,
  getChanEntryProfile, setChanEntryProfile,
  getChanConfirmMode, setChanConfirmMode,
  type ChanAcctHoldingsView,
  type ChanSignalRow, type ChanDiscipline,
  type ChanBacktestRun, type ChanDataHealth,
  type ChanReviewDateStatus, type ChanReviewIntradayResponse, type ChanPoolsView,
  type ChanUniverseStatus, type ChanCaliberCompare,
  type ChanEntryProfile, type ChanEntryProfileMode, type ChanConfirmMode,
} from '../api/chan'
import { backfillLiveMinute } from '../api'
import ChanPoolsCompare from '../components/ChanPoolsCompare.vue'
import ChanAccountHoldingsPanel from '../components/ChanAccountHoldings.vue'
import {
  getChanTimetable, getChanTimetableHistory, runChanPremarket, runChanHourly, runChanPostmarket,
  type ChanTimetableStatus, type ChanTimetableHistory,
} from '../api/chanTimetable'

marked.setOptions({ gfm: true, breaks: false })

const { theme } = useTheme()
// Vue Router 的 useRouter() 只能在 setup() 期间注入；事件回调里再调用会拿到
// undefined 并静默失败（「建单」深链点击无反应的根因）。在 setup 顶层取一次。
const router = useRouter()

const tab = ref<'review' | 'signals' | 'backtest'>('review')
const TABS = [
  { key: 'review', label: '复盘结果' },
  { key: 'signals', label: '信号明细' },
  { key: 'backtest', label: '策略回测' },
] as const

const dates = ref<string[]>([])
/** 逐日状态（has_report / in_cache / rebuildable），下拉文案与默认项用 */
const dateItems = ref<ChanReviewDateStatus[]>([])
const coverageFrom = ref<string | null>(null)
const mode = ref<string>('')
const selectedDate = ref('')
const markdown = ref('')
const errorMsg = ref('')
const notice = ref('')
const loading = ref(false)

// ---- 缠论票池（缠论自有筛选口径）：来源/规模/阈值 + 手动重建 ----
const universe = ref<ChanUniverseStatus | null>(null)
const universeError = ref('')
const universeBusy = ref(false)
async function loadUniverse() {
  universeError.value = ''
  try {
    universe.value = await getChanUniverse()
  } catch (e: any) {
    universe.value = null
    universeError.value = e?.response?.data?.message || e?.message || '票池现状读取失败'
  }
}

const SOURCE_LABEL: Record<string, string> = {
  cache_files: '已缓存 K 线标的（冻结，不做全市场重建）',
  tq_full_market: '全市场快照（按缠论筛选口径重建）',
}

const universeThresholdText = computed(() => {
  const t: any = universe.value?.chan_thresholds || {}
  if (!Object.keys(t).length) return '阈值未披露（读取筛选配置失败）'
  const range = Array.isArray(t['换手率区间']) && t['换手率区间'].length >= 2
    ? `${(Number(t['换手率区间'][0]) * 100).toFixed(1)}%–${(Number(t['换手率区间'][1]) * 100).toFixed(1)}%`
    : '—'
  return `总市值下限 主板 ${t['市值下限_主板亿'] ?? '—'} 亿 / 创业板 ${t['市值下限_创业板亿'] ?? '—'} 亿`
    + ` / 科创板 ${t['市值下限_科创板亿'] ?? '—'} 亿；近 20 日均额 ${t['日均成交额亿'] ?? '—'} 亿×量能系数；`
    + `换手率 ${range}；风险闸 剔 ST/退市、妖股/暴雷判据；次新不剔除`
})

const universeBuildText = computed(() => {
  const b = universe.value?.last_build
  if (!b) return '尚无重建记录（票池 = 已缓存标的）'
  const pieces = [`${b.built_at || '—'} 重建 ${b.day || '—'}`]
  if (b.requested != null) pieces.push(`全市场 ${b.requested}`)
  if (b.after_liquidity != null) pieces.push(`过流动性 ${b.after_liquidity}`)
  if (b.after_risk != null) pieces.push(`过风险 ${b.after_risk}`)
  if (b.pool_size != null) pieces.push(`入选 ${b.pool_size}`)
  if (Array.isArray(b.added)) pieces.push(`新增 ${b.added.length}`)
  return pieces.join(' · ')
})

const universeBuildNotes = computed(() => (universe.value?.last_build?.notes || []).filter(Boolean))

// 链路披露：本次走 legacy（缓存票池）还是 market_first（当日全市场筛选），池子来源与规模
const CHAIN_LABEL: Record<string, string> = {
  legacy: '缓存票池 → 三步法（非当日全市场筛选）',
  market_first: '全市场筛选 → 补日K/30分钟K → 三步法',
}
const chainText = computed(() => {
  const c = universe.value?.chain
  const mode = c?.caliber_mode || universe.value?.caliber_mode || 'market_first'
  const mf = c?.market_first
  if (mode !== 'market_first') {
    return `本次链路：${CHAIN_LABEL.legacy}（当前为缓存票池模式，仅历史回放/应急）`
  }
  if (!mf?.built_at) {
    return `本次链路：${CHAIN_LABEL.market_first}（尚未跑出当日结果：盘后自动跑或手动触发；失败不出池，不回落缓存池）`
  }
  const pieces = [`全市场 ${mf.pool_size ?? '—'}`, `过流动性 ${mf.after_liquidity ?? '—'}`,
    `过风险 ${mf.after_risk ?? '—'}`, `可判定 ${mf.available_codes ?? '—'}`,
    `出池 ${mf.candidates ?? 0}`]
  // 30 分钟缺口不再并进这一行：统一由下面的 minute30_coverage 一条口径渲染
  return `本次链路：${CHAIN_LABEL.market_first}（${pieces.join(' · ')}）`
})

// 30 分钟覆盖：后端产出的池口径一条（minute30.coverage），前端只渲染不拼算
const min30Coverage = computed<ChanMinute30Coverage | null>(
  () => chain.value?.market_first?.minute30_coverage ?? null,
)
const min30Groups = computed(() => {
  const cov = min30Coverage.value
  // not_ready==0 时一律不渲染分档（即使后端异常给了空档），避免空列表
  if (!cov || !cov.not_ready) return []
  return Object.entries(cov.by_reason || {})
    .map(([key, g]) => ({
      key,
      label: cov.by_reason_labels?.[key] || key,
      count: g?.count ?? (g?.codes?.length || 0),
      codes: g?.codes || [],
    }))
    .filter(g => g.count > 0 && g.codes.length > 0)
})
// 「达标票缺根」降级成覆盖条里的子标签，不再单独成条
const min30TargetFailed = computed(() => chain.value?.market_first?.minute30 ?? 0)

async function rebuildUniverse() {
  const u = universe.value
  const enabled = !!u?.enabled
  const text = enabled
    ? [
      '确认重建缠论候选票池？',
      '',
      '会做什么：',
      '· 拉全市场快照 → 更新本地候选池快照；',
      '· 按缠论流动性/风险判据筛选 → 达标票补日 K；',
      '· 更新本地票池留档（来源/规模/阈值/缺失统计全量披露）。',
      '',
      '耗时：全市场取数 + 筛选约 1–3 分钟；新增标的补日 K 按数量叠加，可能更久。',
      '',
      '影响：只改缠论票池与后续 30 分钟调度候选；不改持仓、不下单。',
      '重建期间请勿重复触发。',
    ].join('\n')
    : [
      '当前 chan.universe.enabled=false（默认关闭）：',
      '重建会直接返回 disabled，不取数、不覆盖任何缓存，实盘票池不变。',
      '',
      '仍要发起一次确认请求（用于验证接口与查看后端原因）吗？',
    ].join('\n')
  if (!window.confirm(text)) return
  universeBusy.value = true
  universeError.value = ''
  notice.value = ''
  errorMsg.value = ''
  try {
    const r: any = await rebuildChanUniverse()
    if (r?.ok) {
      notice.value = `候选票池已重建：全市场 ${r.requested ?? '—'} 只 → 入选 ${(r.codes || []).length} 只`
        + `（新增 ${(r.added || []).length}）`
      await loadUniverse()
      await loadDates()
    } else {
      errorMsg.value = `票池重建未完成：${r?.message || r?.reason_code || '未知原因'}`
      await loadUniverse()
    }
  } catch (e: any) {
    errorMsg.value = `票池重建失败：${e?.response?.data?.message || e?.message || '未知错误'}`
  } finally {
    universeBusy.value = false
  }
}

// ---- 全市场链路（后版口径）：legacy 缓存池 vs market_first 全市场筛选 ----
const chain = ref<ChanChainStatus | null>(null)
const chainError = ref('')
const chainRunBusy = ref(false)

async function loadChain() {
  chainError.value = ''
  try {
    chain.value = await getChanChain(selectedDate.value || undefined)
  } catch (e: any) {
    chain.value = null
    chainError.value = e?.response?.data?.message || e?.message || '链路现状读取失败'
  }
}

const chainModeLabel = computed(() => {
  const m = chain.value?.caliber_mode
  if (!m) return '—'
  return m === 'market_first' ? '全市场筛选' : '缓存票池'
})

const chainToday = computed(() => {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
})

/** 该日期没有 market_first 产物 → 主线自动回落 legacy 缓存票池。 */
const chainFallbackText = computed(() => {
  const mf = chain.value?.market_first
  if (!chain.value) return ''
  if (chain.value.day && chain.value.day !== chainToday.value) {
    return `按 ${chain.value.day} 历史回放：没有当日全市场筛选结果时，主线自动回落缓存票池。`
  }
  if (!mf?.built_at) {
    return '今日尚无全市场筛选结果：主线走缓存票池（冻结池），不是筛选失败。'
  }
  return ''
})

const chainStages = computed<ChanChainStage[]>(() => {
  const mf: any = chain.value?.market_first
  const raw: any[] = Array.isArray(mf?.stages) ? mf.stages : []
  if (raw.length) {
    // 后端字段：{stage, elapsed_s, in, out, dropped, missing, turnover_unavailable, error}
    return raw.map((s, i) => {
      const name = String(s.stage ?? s.name ?? `step_${i}`)
      const inN = s.in ?? null
      const outN = s.out ?? s.count ?? null
      const dropped = s.dropped ?? (inN != null && outN != null ? Math.max(0, inN - outN) : null)
      const elapsedMs = s.elapsed_ms
        ?? (s.elapsed_s != null ? Math.round(Number(s.elapsed_s) * 1000) : null)
      let note: string | null = null
      if (s.error) note = `失败：${s.error}`
      else if (s.turnover_unavailable) note = `换手率不可用 ${s.turnover_unavailable} 只`
      else if (s.still_stale) note = `兜底后仍未就绪 ${s.still_stale} 只（见 30 分钟覆盖分档）`
      else if (s.missing && Object.keys(s.missing).length) note = `缺失：${JSON.stringify(s.missing)}`
      return { name, label: CHAIN_STAGE_LABEL[name] ?? null, count: outN, dropped, elapsed_ms: elapsedMs, note }
    })
  }
  const t = mf?.timings || {}
  return Object.entries(t).map(([name, ms]) => ({
    name, label: CHAIN_STAGE_LABEL[name] ?? null, count: null, dropped: null,
    elapsed_ms: ms as number | null, note: null,
  }))
})

const CHAIN_STAGE_LABEL: Record<string, string> = {
  market_snapshot: '全市场快照',
  snapshot: '全市场快照',
  liquidity: '过流动性',
  'liquidity+risk': '过流动性+风险',
  risk: '过风险',
  kline: '补日K',
  minute30: '补30分钟K',
  minute30_pool: '池内30分钟兜底',
  three_step: '三步法判定',
  snapshot_blocked: '快照口径拦截',
  signals: '出池',
}

async function runChainOnce() {
  const mode = chain.value?.caliber_mode
  const enabled = mode === 'market_first'
  const text = enabled
    ? [
      '确认手动跑一次全市场链路？',
      '',
      '会做什么：拉全市场快照 → 过流动性 → 过风险 → 补日K/30分钟K → 三步法 → 出池，',
      '结果写入本地全市场链路留档（分批 + 断点续跑，中断可再点继续）。',
      '',
      '耗时：30 秒级（全市场取数占大头）。',
      '',
      '影响：只重建候选链；不改持仓、不建单、不下单，不改任何阈值。',
    ].join('\n')
    : [
      '当前未启用全市场筛选：点确认只会返回 skipped，不会取数、不改缓存、不改实盘票池。',
      '',
      '要启用请把候选链路切换为「全市场筛选」（写盘即生效，无需重启），',
      '再回到这里执行。仍要发起一次确认请求吗？',
    ].join('\n')
  if (!window.confirm(text)) return
  chainRunBusy.value = true
  chainError.value = ''
  notice.value = ''
  errorMsg.value = ''
  try {
    const r: any = await runChanChain(selectedDate.value || undefined)
    if (r?.skipped) {
      notice.value = `链路未执行：${r?.reason || '当前未启用全市场筛选'}`
    } else if (r?.running) {
      notice.value = '已有链路在跑：本次返回的是上一次结果，请稍后刷新查看进度。'
    } else if (r?.error) {
      errorMsg.value = `链路执行失败：${r.error}`
    } else {
      notice.value = `链路已完成：全市场 ${r?.pool_size ?? '—'} → 过流动性 ${r?.after_liquidity ?? '—'}`
        + ` → 过风险 ${r?.after_risk ?? '—'} → 候选 ${(r?.candidates || []).length}`
    }
    await loadChain()
  } catch (e: any) {
    errorMsg.value = `链路执行失败：${e?.response?.data?.message || e?.message || '未知错误'}`
  } finally {
    chainRunBusy.value = false
  }
}

// ---- 数据连接层健康（平台 TDX 唯一通道：免费本地 tqcenter，锚定 tdx_path） ----
const health = ref<ChanDataHealth | null>(null)
const refreshing = ref(false)
async function loadHealth() {
  try { health.value = await getChanDataHealth() }
  catch { health.value = null }
}
async function refreshData() {
  refreshing.value = true
  notice.value = ''
  errorMsg.value = ''
  try {
    const r = await refreshChanData({})
    if (r.ok) {
      notice.value = `K 线缓存已同步平台通达信（${r.message}）`
    } else {
      errorMsg.value = `数据刷新未完成：${r.message || r.reason_code || '未知原因'}`
    }
    await loadHealth()
    await loadDates()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '数据刷新失败'
  } finally {
    refreshing.value = false
  }
}

// ---- 补 1m 缺口（票池口径：缠论候选池不在实盘会话池内，需显式传 codes） ----
const minuteFixBusy = ref(false)
const minuteFixMsg = ref('')
async function fixMinuteGaps() {
  if (minuteFixBusy.value) return
  const day = selectedDate.value
  const codes = pools.value?.report_core?.codes || []
  if (!day) return
  if (!codes.length) {
    errorMsg.value = '票池代码未加载：先刷新票池再补 1m 缺口'
    return
  }
  minuteFixBusy.value = true
  minuteFixMsg.value = ''
  errorMsg.value = ''
  try {
    const r = await backfillLiveMinute({ date: day, codes, limit: 500 })
    const parts = [`补 ${Number(r.bars || 0)} 根`, `${Number(r.codes || 0)} 只`]
    if (r.truncated) parts.push('已截断')
    if (r.throttled) parts.push('已让行实盘')
    if (Number(r.still_missing || 0) > 0) parts.push(`仍缺 ${r.still_missing} 个标签`)
    minuteFixMsg.value = parts.join(' · ')
  } catch (e: any) {
    errorMsg.value = `1m 缺口补数失败：${e?.response?.data?.message || e?.message || '未知错误'}`
  } finally {
    minuteFixBusy.value = false
  }
}

// ---- 补 30 分钟K（只动 30 分钟缓存；先扩面拉当日 1m，再按已收线根数补齐） ----
const min30Busy = ref(false)
async function backfillMin30() {
  min30Busy.value = true
  notice.value = ''
  errorMsg.value = ''
  try {
    const r = await backfillChanMin30({ date: selectedDate.value || undefined, retries: 1 })
    const pull = r?.minute_pull
    const capText = pull?.truncated
      ? `（另有 ${pull.truncated} 只超出 cap=${pull.cap ?? '?'} 本轮未拉）`
      : ''
    const label = pull?.label_backfill
    const labelText = label?.ok
      ? `｜1m 缺口：补 ${label.repaired ?? 0} 根，仍缺 ${label.still_missing ?? 0} 标签`
      : (label?.reason ? `｜1m 缺口未补：${label.reason}` : '')
    const pullText = pull
      ? `｜扩面：${pull.ok ? `请求 ${pull.requested ?? 0} 只 / 入库 ${pull.bars ?? 0} 根` : (pull.reason || '未执行')}${capText}${labelText}`
      : ''
    if (r?.ok) {
      notice.value = `30 分钟K 已就绪（${r.day}）：共 ${r.requested} 只，本次补齐 ${r.done} 只，耗时 ${r.elapsed_s}s${pullText}`
    } else {
      const reasons = Object.entries(r?.by_reason_text || {})
        .map(([k, v]) => `${v} ${k}`).join('、')
      errorMsg.value = `30 分钟K 仍有 ${r?.failed_count ?? 0} 只未就绪${reasons ? `（${reasons}）` : ''}${pullText}`
    }
    await loadHealth()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '补 30 分钟K 失败'
  } finally {
    min30Busy.value = false
  }
}

// ---- 说明书 1.02 时间表（盘前体检 / 每小时量能K线 / 盘后复盘） ----
const timetable = ref<ChanTimetableStatus | null>(null)
const ttBusy = ref('')
async function loadTimetable() {
  try { timetable.value = await getChanTimetable() }
  catch { timetable.value = null }
}
const TT_LABEL: Record<string, string> = {
  pending: '待执行', due: '可执行', done: '已完成', missed: '已错过', running: '执行中',
}
function ttLabel(status?: string) {
  return TT_LABEL[status || ''] || status || '—'
}
async function runTimetable(kind: 'premarket' | 'hourly' | 'postmarket') {
  if (ttBusy.value) return
  ttBusy.value = kind
  notice.value = ''
  errorMsg.value = ''
  try {
    if (kind === 'premarket') await runChanPremarket()
    else if (kind === 'hourly') await runChanHourly()
    else await runChanPostmarket()
    notice.value = `已执行：${kind === 'premarket' ? '盘前体检' : kind === 'hourly' ? '每小时量能/K线' : '盘后复盘'}`
    await loadTimetable()
    await loadHealth()
    if (kind === 'postmarket') await loadDates()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '时间表任务执行失败'
  } finally {
    ttBusy.value = ''
  }
}

// ---- 时间表历史回读（GET /chan/timetable/history）：指定日已落盘的盘前/每小时/盘后 ----
const ttHistoryDate = ref('')
const ttHistory = ref<ChanTimetableHistory | null>(null)
const ttHistoryLoading = ref(false)
const ttHistoryError = ref('')
async function loadTimetableHistory() {
  ttHistoryLoading.value = true
  ttHistoryError.value = ''
  try {
    ttHistory.value = await getChanTimetableHistory(ttHistoryDate.value || undefined)
    // 回读到哪一天，复盘正文就切到哪一天（同一页两块视图保持同一天；留空＝今日，
    // 后端已把空值回落成今日并回填 date）。日期不在可查询列表里时不动，
    // 避免「查询日期」下拉出现不在选项内的空值。
    const day = ttHistory.value?.date
    if (day && dates.value.includes(day)) selectedDate.value = day
  } catch (e: any) {
    ttHistory.value = null
    ttHistoryError.value = e?.response?.data?.message || e?.message || '时间表历史回读失败'
  } finally {
    ttHistoryLoading.value = false
  }
}

// ---- 回测详情（GET /chan/backtest/{id}/detail）：结构化指标/成交/口径告警 ----
const detailRunId = ref<number | null>(null)
const detailLoading = ref(false)
const detailError = ref('')
const backtestDetail = ref<Record<string, any> | null>(null)
async function toggleRunDetail(id: number) {
  if (detailRunId.value === id) { detailRunId.value = null; backtestDetail.value = null; return }
  detailRunId.value = id
  backtestDetail.value = null
  detailError.value = ''
  detailLoading.value = true
  try {
    backtestDetail.value = await getChanBacktestDetail(id)
  } catch (e: any) {
    detailError.value = e?.response?.data?.message || e?.message || '回测详情加载失败'
  } finally {
    detailLoading.value = false
  }
}

/** 详情指标取值（evaluations 里收益/回撤是小数，成交/胜率是百分数或计数）。 */
function detailEval(key: string): number | null {
  const ev = (backtestDetail.value?.evaluations || {}) as Record<string, any>
  const v = ev[key]
  return v === null || v === undefined ? null : Number(v)
}
function detailPct(key: string): string {
  const v = detailEval(key)
  return v === null || Number.isNaN(v) ? '—' : `${(v * 100).toFixed(2)}%`
}
function detailNum(key: string, digits = 2): string {
  const v = detailEval(key)
  return v === null || Number.isNaN(v) ? '—' : v.toFixed(digits)
}
const detailWarnings = computed<string[]>(() => {
  const rec = (backtestDetail.value?.record || {}) as Record<string, any>
  return Array.isArray(rec.warnings) ? rec.warnings.map((x: unknown) => String(x)) : []
})
const detailTrades = computed<any[]>(() => {
  const rows = backtestDetail.value?.trades
  return Array.isArray(rows) ? rows.slice(0, 200) : []
})

async function loadDates() {
  try {
    const d = await getChanReviewDates()
    dates.value = d.dates || []
    dateItems.value = d.items || dates.value.map((x) => ({
      date: x, has_report: false, in_cache: true, rebuildable: true,
    }))
    coverageFrom.value = d.coverage_from || null
    mode.value = d.mode || ''
    if (!selectedDate.value && dates.value.length) {
      // 默认选「最近一个有归档复盘」的日期；都没有才退到最新交易日
      const withReport = dateItems.value.filter((x) => x.has_report)
      selectedDate.value = withReport.length
        ? withReport[withReport.length - 1].date
        : dates.value[dates.value.length - 1]
    }
    if (!freeDate.value && selectedDate.value) freeDate.value = selectedDate.value
  } catch (e: any) {
    errorMsg.value = e?.message || '加载日期列表失败'
  }
}

/** 下拉文案：该日是否有归档复盘、能否用缓存重算（不伪造结果） */
function dateLabel(d: string) {
  const it = dateItems.value.find((x) => x.date === d)
  if (!it) return d
  if (it.has_report) return `${d} · 有复盘`
  if (it.rebuildable) return `${d} · 无复盘（可重算）`
  return `${d} · 无数据`
}

const selectedDateStatus = computed<ChanReviewDateStatus | null>(
  () => dateItems.value.find((x) => x.date === selectedDate.value) || null,
)

/** 自由输入日期（YYYY-MM-DD）：先判「能不能查/能不能重算」，覆盖外不给假选项 */
const freeDate = ref('')

const freeDateInfo = computed(() => {
  const raw = (freeDate.value || '').trim()
  if (!/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    return { text: '请输入 YYYY-MM-DD', jumpable: false, rebuildable: false }
  }
  const it = dateItems.value.find((x) => x.date === raw)
  if (it) {
    return {
      text: it.has_report ? '交易日 · 有归档复盘' : '交易日且有缓存 · 可重算',
      jumpable: true, rebuildable: it.rebuildable,
    }
  }
  const ds = dates.value
  const inRange = ds.length > 0 && raw >= ds[0] && raw <= ds[ds.length - 1]
  return inRange
    ? { text: '非交易日（不在交易日历内）', jumpable: false, rebuildable: false }
    : { text: '超出缓存覆盖 · 无数据', jumpable: false, rebuildable: false }
})

function jumpFreeDate(rebuildAfter = false) {
  const day = (freeDate.value || '').trim()
  if (!freeDateInfo.value.jumpable) return
  const changed = day !== selectedDate.value
  selectedDate.value = day
  if (!changed && tab.value === 'review') { loadReview(); loadIntraday() }
  if (rebuildAfter) rebuild()
}

// ---- 盘中 30 分钟信号复核（该日候选池 → 次日 14:30 收线根判定）----
const intraday = ref<ChanReviewIntradayResponse | null>(null)
const intradayLoading = ref(false)
const intradayError = ref('')

// 候选池来源说明：链路 + 产出日期 + 两种「不是刚算的」状态（沿用留档 / 此刻计时中）。
// 复盘页原先只展示 rows，看的人无法判断这批候选是不是当日口径、是不是几小时前的。
const intradayChainText = computed(() => {
  const d = intraday.value
  if (!d) return ''
  const chainLabel = d.chain === 'legacy' ? '缓存票池（legacy）'
    : d.chain === 'market_first' ? '全市场筛选（market_first）' : '来源未标注'
  const parts: string[] = [`${chainLabel} · ${d.chain_date || d.date}`]
  if (d.running) parts.push('此刻另有链路在执行，此处显示的是最近一次已完成结果')
  else if (d.fallback) parts.push('当日筛选失败，沿用最近一次成功留档，需人工确认时效')
  if (d.built_at) parts.push(`产出 ${d.built_at}`)
  return parts.join(' ｜ ')
})

// ---- 三套口径并列：报告核心池 / 报告补充自选池 / 实盘出池（只读展示）----
const pools = ref<ChanPoolsView | null>(null)
const poolsLoading = ref(false)
const poolsError = ref('')

async function loadPools() {
  if (!selectedDate.value) return
  const day = selectedDate.value
  poolsLoading.value = true
  poolsError.value = ''
  try {
    const d = await getChanPools(day)
    if (day !== selectedDate.value) return
    pools.value = d
    if (d.error) poolsError.value = d.error
  } catch (e: any) {
    if (day !== selectedDate.value) return
    pools.value = null
    poolsError.value = e?.response?.data?.message || e?.message || '口径对照加载失败'
  } finally {
    if (day === selectedDate.value) poolsLoading.value = false
  }
}

async function loadIntraday() {
  if (!selectedDate.value) return
  const day = selectedDate.value
  intradayLoading.value = true
  intradayError.value = ''
  try {
    const d = await getChanReviewIntraday(day)
    if (day !== selectedDate.value) return   // 切日期后旧响应丢弃
    intraday.value = d
    if (d.error) intradayError.value = d.error
  } catch (e: any) {
    if (day !== selectedDate.value) return
    intraday.value = null
    intradayError.value = e?.response?.data?.message || e?.message || '盘中信号复核加载失败'
  } finally {
    if (day === selectedDate.value) intradayLoading.value = false
  }
}

async function loadReview() {
  if (!selectedDate.value) return
  loading.value = true
  errorMsg.value = ''
  try {
    const d = await getChanReview(selectedDate.value)
    markdown.value = d.markdown || ''
    reviewMode.value = d.mode || ''
    if (d.error) errorMsg.value = d.error
  } catch (e: any) {
    errorMsg.value = e?.message || '加载复盘失败'
  } finally {
    loading.value = false
  }
}

// ---- 第七节：当前接入账户的真实持仓（柜台只读探测，不读 vendored 手工持仓/平台快照）----
const acctHoldings = ref<ChanAcctHoldingsView | null>(null)
const acctLoading = ref(false)
const acctError = ref('')
const acctBusyCode = ref('')
async function loadAccountHoldings(refresh = false) {
  const day = selectedDate.value
  acctLoading.value = true
  acctError.value = ''
  try {
    const d = await getChanAccountHoldings(day || undefined, refresh)
    if (day !== selectedDate.value) return   // 切日期后旧响应丢弃
    acctHoldings.value = d
  } catch (e: any) {
    if (day !== selectedDate.value) return
    acctHoldings.value = null
    acctError.value = e?.response?.data?.message || e?.message || '账户持仓读取失败'
  } finally {
    if (day === selectedDate.value) acctLoading.value = false
  }
}

async function submitScope(payload: { code: string; enabled: boolean; operator: string; reason: string }) {
  acctBusyCode.value = payload.code
  try {
    await setChanPositionScope(payload)
    await loadAccountHoldings(false)
  } catch (e: any) {
    acctError.value = e?.response?.data?.message || e?.message || '授权提交失败'
  } finally {
    acctBusyCode.value = ''
  }
}

/** 报告第七节（持仓信号监控）由平台结构化渲染，不再用归档 markdown 的持仓段 */
function isHoldingsSection(s: ReviewSection) {
  return s.title.includes('持仓信号监控')
}
const hasHoldingsSection = computed(() => reviewSections.value.some(isHoldingsSection))

// ---- 后版口径对照（只读）：缓存池候选 vs 后版 liquidity+risk 筛后候选 ----
const reviewMode = ref<'' | 'realtime' | 'replay'>('')
const caliber = ref<ChanCaliberCompare | null>(null)
const caliberError = ref('')
const caliberLoading = ref(false)
// 异步任务（2026-12-02）：冷算首次 100 秒以上，同步 HTTP 会把浏览器硬超时顶穿。
// 改为「提交任务 → 轮询状态」：页面显示已等待秒数与当前阶段；任务在后台执行，
// 停止轮询（超时/离开）不会中断计算，再点「重新对照」会复用同一任务而不是重跑。
const CALIBER_POLL_MS = 2_000
const CALIBER_POLL_MAX_MS = 15 * 60_000
const caliberElapsed = ref(0)
const caliberStage = ref('')
const caliberStatus = ref('')
const caliberCached = ref(false)
let caliberPollTimer: number | null = null
let caliberTickTimer: number | null = null
let caliberSeq = 0
function clearCaliberTimers() {
  if (caliberPollTimer != null) { window.clearTimeout(caliberPollTimer); caliberPollTimer = null }
  if (caliberTickTimer != null) { window.clearInterval(caliberTickTimer); caliberTickTimer = null }
}
const sleep = (ms: number) => new Promise(resolve => window.setTimeout(resolve, ms))
function applyCaliberJob(job: Awaited<ReturnType<typeof submitChanReviewCaliber>>) {
  caliberStatus.value = job.status
  caliberStage.value = job.stage_label || job.stage
  caliberElapsed.value = Math.max(caliberElapsed.value, Math.round(job.elapsed_s || 0))
  caliberCached.value = Boolean(job.cached)
}
async function loadCaliber(refresh = false) {
  if (!selectedDate.value) return
  clearCaliberTimers()
  const day = selectedDate.value
  const seq = ++caliberSeq
  caliberLoading.value = true
  caliberError.value = ''
  caliberElapsed.value = 0
  caliberStage.value = '排队中'
  caliberStatus.value = 'queued'
  caliberCached.value = false
  const startedAt = Date.now()
  const stale = () => seq !== caliberSeq || day !== selectedDate.value
  caliberTickTimer = window.setInterval(() => {
    if (caliberLoading.value) caliberElapsed.value = Math.round((Date.now() - startedAt) / 1000)
  }, 1000)
  try {
    let job = await submitChanReviewCaliber(day, refresh)
    if (stale()) return
    applyCaliberJob(job)
    while (job.status === 'queued' || job.status === 'running') {
      if (Date.now() - startedAt > CALIBER_POLL_MAX_MS) {
        throw new Error(
          `对照计算超时（已等待 ${caliberElapsed.value} 秒，当前阶段：${caliberStage.value}）：` +
          '任务仍在后台执行，已暂停轮询。稍后点「重新对照」会继续等待同一任务，不会重复计算；' +
          '等待期间其余区块可正常查看。')
      }
      await sleep(CALIBER_POLL_MS)
      if (stale()) return
      job = await getChanReviewCaliberJob(job.job_id)
      if (stale()) return
      applyCaliberJob(job)
    }
    if (job.status === 'failed') throw new Error(job.error || '对照计算失败')
    caliber.value = job.result || null
    caliberError.value = job.result?.error || ''
  } catch (e: any) {
    if (stale()) return
    caliber.value = null
    caliberError.value = e?.response?.data?.message || e?.message || '对照候选计算失败'
  } finally {
    clearCaliberTimers()
    if (!stale()) caliberLoading.value = false
  }
}
onBeforeUnmount(() => { caliberSeq += 1; clearCaliberTimers() })
const caliberStageText = (s: string) => ({
  liquidity: '流动性闸', risk: '妖股/暴雷闸', no_snapshot: '无选股池快照',
  three_step: '三步法闸',
} as Record<string, string>)[s] || s

async function rebuild() {
  if (!selectedDate.value) return
  loading.value = true
  notice.value = ''
  try {
    const d = await rebuildChanReview(selectedDate.value)
    notice.value = d.status === 'ok' ? '按所选日期重算完成' : `重算失败：${d.error || ''}`
    await loadReview()
    await loadDates()
  } catch (e: any) {
    errorMsg.value = e?.message || '重算失败'
  } finally {
    loading.value = false
  }
}

watch(tab, (t) => { if (t === 'signals') loadSignals() })
watch(selectedDate, () => {
  if (tab.value === 'review') {
    loadReview(); loadIntraday(); loadCaliber(); loadPools(); loadAccountHoldings()
  }
  if (tab.value === 'signals') loadSignals()
})

// ---- 信号明细 ----
// 评级排序按强弱档位（与筛选下拉一致）：强势→偏强→中性→偏弱→弱势；未知档位沉底
const MA_LEVEL_RANK: Record<string, number> = {
  强势: 1, 偏强: 2, 中性: 3, 偏弱: 4, 弱势: 5,
}
const signalRows = ref<ChanSignalRow[]>([])
const signalCacheHit = ref(false)
const signalsSlow = ref(false)
const signalsInFlight = new Map<string, Promise<void>>()
let signalsSeq = 0
let signalsSlowTimer: ReturnType<typeof setTimeout> | null = null
const { columns, filterSpecs, filterState, searchText, page, pageSize, totalPages,
        pagedRows, displayedCount, totalCount, toggleSort, setPage, setPageSize, reset } =
  useTable<ChanSignalRow>(signalRows, {
    columns: [
      { key: 'code', label: '代码', sortable: true },
      { key: 'name', label: '名称', sortable: true },
      { key: 'date', label: '日期', sortable: true },
      { key: 'close', label: '收盘', sortable: true, sortValue: r => r.close },
      { key: 'buy_signal', label: '缠论买点', sortable: true },
      { key: 'wyckoff_score', label: '威科夫', sortable: true, sortValue: r => r.wyckoff_score },
      { key: 'ma_score', label: '均线评分', sortable: true, sortValue: r => r.ma_score },
      { key: 'ma_level', label: '评级', sortable: true,
        sortValue: r => MA_LEVEL_RANK[r.ma_level ?? ''] ?? null },
      // 妖股判据展示列（2026-12-01）：数值来自 vendored 同一份 config 与同一段 df，
      // 只展示、不参与出池；日线缓存为不复权价，列头据此标注口径。
      { key: 'limit_up_count_20', label: '20日涨停次数(不复权)', sortable: true,
        sortValue: r => r.limit_up_count_20 ?? -1 },
      { key: 'amplitude_20_pct', label: '20日振幅%(不复权)', sortable: true,
        sortValue: r => r.amplitude_20_pct ?? -1e9 },
      { key: 'chg_60_pct', label: '60日涨幅%(不复权)', sortable: true,
        sortValue: r => r.chg_60_pct ?? -1e9 },
      { key: 'ma20_bias_pct', label: 'MA20乖离%(不复权)', sortable: true,
        sortValue: r => r.ma20_bias_pct ?? -1e9 },
      { key: 'demon_flags', label: '妖股判据(不复权)' },
      { key: 'volume', label: '成交量', sortable: true, sortValue: r => r.volume },
    ],
    filters: [{ kind: 'select', key: 'ma_level', label: '评级', get: r => r.ma_level || '',
                options: ['强势', '偏强', '中性', '偏弱', '弱势'].map(v => ({ value: v, label: v })) }],
    keyword: { label: '代码/名称', placeholder: '搜索代码或名称' },
    pageSize: 20,
  })

async function loadSignals() {
  const day = selectedDate.value
  if (!day) return
  // in-flight 去重：同一日期并发只发一次（复盘正文点代码 + tab watch 会撞车）
  const existing = signalsInFlight.get(day)
  if (existing) return existing
  const seq = ++signalsSeq
  signalsSlow.value = false
  if (signalsSlowTimer) clearTimeout(signalsSlowTimer)
  signalsSlowTimer = setTimeout(() => {
    if (seq === signalsSeq) signalsSlow.value = true
  }, 12000)
  loading.value = true
  const task = (async () => {
    try {
      const d = await getChanSignals(day)
      if (seq !== signalsSeq) return  // 过期响应丢弃（日期已切换）
      signalRows.value = d.rows || []
      signalCacheHit.value = !!d.cached
      if (d.coverage) {
        coverageFrom.value = d.coverage.coverage_from || coverageFrom.value
        mode.value = d.coverage.mode || mode.value
      }
    } catch (e: any) {
      if (seq === signalsSeq) {
        errorMsg.value = e?.code === 'ECONNABORTED'
          ? '信号计算超时（首次约 30 秒），请稍后重试；已算过的日期会命中缓存'
          : (e?.message || '加载信号失败')
      }
    } finally {
      if (seq === signalsSeq) {
        loading.value = false
        signalsSlow.value = false
        if (signalsSlowTimer) clearTimeout(signalsSlowTimer)
      }
      signalsInFlight.delete(day)
    }
  })()
  signalsInFlight.set(day, task)
  return task
}

// ---- 纪律参数 ----
const discipline = ref<ChanDiscipline | null>(null)
async function loadDiscipline() {
  try { discipline.value = await getChanDiscipline() }
  catch (e: any) { errorMsg.value = e?.message || '加载纪律失败' }
}

// ---- 策略回测 ----
const runs = ref<ChanBacktestRun[]>([])
const btStart = ref('')
const btEnd = ref('')
const btName = ref('')
const btBusy = ref(false)
async function loadRuns() {
  try { runs.value = await getChanBacktestRuns() }
  catch (e: any) { errorMsg.value = e?.message || '加载回测列表失败' }
}
async function startBacktest() {
  if (!btStart.value || !btEnd.value) { errorMsg.value = '请填写起止日期'; return }
  btBusy.value = true
  errorMsg.value = ''
  try {
    const r = await runChanBacktest({ start_date: btStart.value, end_date: btEnd.value, name: btName.value || undefined })
    notice.value = r.status === 'completed' ? `回测完成（#${r.run_id}）` : `回测失败：${r.error || ''}`
    await loadRuns()
  } catch (e: any) { errorMsg.value = e?.message || '回测失败' }
  finally { btBusy.value = false }
}

function runBadge(status: string): string {
  return status === 'completed' ? 'badge-green' : status === 'failed' ? 'badge-red' : 'badge-blue'
}

// 删除回测记录（级联清落盘报告 + 成交明细/指标随记录删除；二次确认，不可恢复）
const runBusyId = ref<number | null>(null)
async function removeRun(r: ChanBacktestRun) {
  const label = `#${r.id} ${r.name || ''}（${r.start_date} ~ ${r.end_date}）`
  if (!window.confirm(
    `确认删除回测 ${label}？\n` +
    '将同时删除该次回测的成交明细、指标、落盘 HTML 报告与报告缓存，' +
    '操作不可恢复（会落一条审计记录）。')) return
  runBusyId.value = r.id
  errorMsg.value = ''
  notice.value = ''
  try {
    const out = await deleteChanBacktest(r.id, { operator: '页面删除' })
    notice.value = `已删除回测 ${out.label || `#${r.id}`}` +
      (out.deleted?.files_removed?.length ? `（清理产物 ${out.deleted.files_removed.length} 个）` : '')
    // 正在看这条记录的报告/详情时一并收起，避免 iframe 指向已删除数据
    if (reportRunId.value === r.id) reportRunId.value = null
    if (detailRunId.value === r.id) { detailRunId.value = null; backtestDetail.value = null }
    await loadRuns()
  } catch (e: any) {
    // 后端 409/500 的可读原因（运行中、产物删不掉）直接透出，不套兜底文案
    errorMsg.value = e?.response?.data?.message || e?.message || '删除回测失败'
  } finally {
    runBusyId.value = null
  }
}

// 回测报告内嵌查看（同平台回测页范式：页内展示，不弹新窗口）
const reportRunId = ref<number | null>(null)
function toggleReport(runId: number) {
  reportRunId.value = reportRunId.value === runId ? null : runId
}

// 买点用红色徽章（A 股红=看多/涨），威科夫达标用蓝色，未达标灰色。
function buyBadge(r: ChanSignalRow): string {
  return r.buy_action === '买入' ? 'badge-red' : 'badge-gray'
}
function wyckoffBadge(r: ChanSignalRow): string {
  return r.wyckoff_passed ? 'badge-blue' : 'badge-gray'
}
function wyckoffTip(r: ChanSignalRow): string {
  const d = r.wyckoff_detail
  const mark = (v?: boolean) => v ? '✓' : '—'
  return `Spring ${mark(d?.spring)} / ST ${mark(d?.st)} / 努力无结果 ${mark(d?.effort)} / SOS ${mark(d?.sos)}`
}

// 成交量：0 ＝占位/停牌/数据未落定，显示「—」而不是假 0；非零千分位右对齐
function fmtVolume(v: number | null | undefined): string {
  const n = Number(v)
  if (!Number.isFinite(n) || n <= 0) return '—'
  return n.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

// 妖股判据数值列：null/缺失＝数据不足（如不足 61 根算不了 60 日涨幅），显示「—」不留假 0
function fmtPct(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  const n = Number(v)
  return Number.isFinite(n) ? n.toFixed(2) : '—'
}

// 主题跟随全局 useTheme：页面只用 CSS 变量，无内联画布需重建；
// 结构图 iframe 例外（后端产出的是亮色自包含 HTML），暗色下按需注入样式覆盖。

// ---- 复盘报告平台化分段 ----
// vendored 报告按「## 标题」分节，逐节装进平台 frame 卡片；
// 报告头部的 workbuddy 元信息行改为平台 status-chip；
// 装饰性 emoji（📍🌐 等）不属于平台视觉语言，渲染前剥离（正文文字不动）。
interface ReviewSection { num: string; title: string; html: string }
const reviewMeta = ref<string[]>([])
const reviewSections = ref<ReviewSection[]>([])

const CN_NUM = /^(一|二|三|四|五|六|七|八|九|十)[、.．]\s*/
const DECOR_EMOJI = /[🌐📍📌🎯💡🔍📊🚀]/g
// workbuddy 时代的 CLI 操作提示（fetch_min30 / main.py intraday 等）不进前端：
// 平台已把该工作流自动化（同步最新K线 + 盘中入场确认 + 自动调度），报告保留结论、剥离命令
const CLI_BLOCK = /```[\s\S]*?```/g

function stripDecor(text: string): string {
  return text.replace(DECOR_EMOJI, '')
}

// 报告底部的「仅供学习研究」免责句是外部模板遗留，与实盘平台定位不符：
// 展示前统一换成平台风险提示（只改文案，不动报告结论与数据）。
const LEGACY_DISCLAIMER_RE = /仅供学习研究[，,]\s*不构成投资建议。?/g
const PRODUCT_RISK_NOTE = '数据基于本地行情缓存计算，可能存在延迟或缺失；据此操作风险自负。'
function productNote(text: string): string {
  return text.replace(LEGACY_DISCLAIMER_RE, PRODUCT_RISK_NOTE)
}

function strip_cli_blocks(text: string): string {
  return text
    .replace(CLI_BLOCK, (block) =>
      /fetch_min30|main\.py intraday|refresh_screener|incremental_update/.test(block) ? '' : block)
    .replace(/^>\s*`?python (tools|main\.py)[^\n]*`?\s*$/gm, '')
}

// ---- 报告 markdown 表格 → 平台表格（历史仓位/候选池卡片化） ----
// 表格行首格为 6 位代码时打 data-chan-code，点击跳信号明细筛选（报告↔信号联动）；
// 「买点」列值渲染红色徽章（A 股红=看多）。数字格右对齐。
const MD_TABLE_RE = /(?:^\|.*\n)+/gm
const CODE6_RE = /^\d{6}$/
const NUM_CELL_RE = /^-?[\d,.]+%?$/

function _cells(line: string): string[] {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim())
}
function _esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}
/** 单元格内联标记：先转义再还原 **粗体**。
    表格是前端先转成 HTML 再交给 marked 的，不处理的话 `**3574点**` 会带着星号原样显示，
    风控底线的阈值也就失去强调（实测 2026-12-02 报告）。*/
function _inline(s: string): string {
  return _esc(s).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
}
function tablesToPlatformHtml(body: string): string {
  return body.replace(MD_TABLE_RE, (seg) => {
    const lines = seg.trim().split('\n').filter(l => l.trim())
    if (lines.length < 3) return seg          // 至少 表头+分隔+1 行
    const headers = _cells(lines[0])
    const bodyRows = lines.slice(2).map(_cells)
    const th = headers.map(h => `<th>${_esc(h)}</th>`).join('')
    const trs = bodyRows.map((rc) => {
      const codeAttr = rc.length && CODE6_RE.test(rc[0]) ? ` data-chan-code="${rc[0]}"` : ''
      const tds = rc.map((c, j) => {
        const num = NUM_CELL_RE.test(c.replace(/,/g, '').replace('，', '.'))
        const cls = num ? ' class="num"' : ''
        const badge = (headers[j] || '').includes('买点') && c && c !== '—' && c !== '-'
          ? `<span class="badge badge-red">${_esc(c)}</span>` : _inline(c)
        return `<td${cls}>${badge}</td>`
      }).join('')
      return `<tr${codeAttr}>${tds}</tr>`
    }).join('')
    return ('<div class="md-table-wrap"><table><thead><tr>' + th +
      '</tr></thead><tbody>' + trs + '</tbody></table></div>\n')
  })
}

function parseReview(md: string) {
  const lines = md.replace(/\r\n/g, '\n').split('\n')
  const h2Idx = lines.map((l, i) => (l.startsWith('## ') ? i : -1)).filter(i => i >= 0)
  if (!h2Idx.length) {
    // 无分节结构的短文档（测试桩/异常报告）：整体作为单节渲染
    reviewMeta.value = []
    const body = productNote(
      lines.filter(l => !l.startsWith('# ')).join('\n').trim())
    reviewSections.value = body
      ? [{ num: '01', title: '复盘报告', html: marked.parse(body) as string }]
      : []
    return
  }
  const headLines = lines.slice(0, h2Idx[0])
  const metaText = productNote(headLines.filter(l => l.startsWith('>'))
    .map(l => stripDecor(l.replace(/^>\s?/, ''))).join('\n'))
  // 顶部元信息是纯文本 chip（不走 markdown 渲染），去掉 ** 粗体标记，避免露出星号
  reviewMeta.value = metaText.split(/\n|\||｜/)
    .map(s => s.trim().replace(/\*\*/g, '')).filter(Boolean)
  reviewMeta.value = reviewMeta.value.filter(s => !s.startsWith('#'))

  const bounds = [...h2Idx, lines.length]
  const sections: ReviewSection[] = []
  for (let k = 0; k < h2Idx.length; k++) {
    const rawTitle = lines[h2Idx[k]].replace(/^##\s+/, '').trim()
    const title = stripDecor(rawTitle.replace(CN_NUM, ''))
    const bodyLines = lines.slice(h2Idx[k] + 1, bounds[k + 1])
      .filter(l => !/^---+\s*$/.test(l))
    const body = tablesToPlatformHtml(
      productNote(stripDecor(strip_cli_blocks(bodyLines.join('\n'))))).trim()
    if (!body) continue
    sections.push({
      num: String(sections.length + 1).padStart(2, '0'),
      title: title || '复盘章节',
      html: marked.parse(body) as string,
    })
  }
  reviewSections.value = sections
}

watch(markdown, (md) => parseReview(md || ''))

// 与平台「使用说明」页同款的 markdown 后处理：标题锚点 + 表格横向滚动容器。
// 复盘页按分节渲染，内容变化后对整个报告容器重跑。
const mdBodyRef = ref<HTMLElement | null>(null)
function slugify(text: string): string {
  return text.trim().toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, '').trim().replace(/\s+/g, '-')
}

// ---- 报告正文「关键信息」语义标记 ----
// 报告正文来自后端 markdown，标签不可改，强调只能靠 CSS 选择器；这里按**文本特征**
// （three_step.py 的 chan_view 固定文案、报告九/十节的固定表头与状态文案）补一层语义
// class，颜色全部在 CSS 里走主题变量，亮/暗成对生效。
// 1) 中枢区间 [a-b] 与「现价位于中枢内/已跌破/已站上」三态；
// 2) 大盘风控底线表：按行标签分档（上沿/下沿/20日线），点位数字加重；
// 3) 铁律检查 / 当日流程核对：✅通过 / ❌违反 / ⏳无法判定 / ➖不适用 四态。
const MD_KEY_RE = /中枢\[(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\]|现价已跌破中枢下沿|现价已站上中枢上沿|现价位于中枢内/g
// 状态格固定是「图标 + 状态词」（report_builder 的 _STATUS_ICON/_STATUS_TEXT），
// 图标字符集可能随编辑变动，这里剥掉前导非文字符号后按状态词精确匹配。
const MD_STATUS_CLASS: Record<string, string> = {
  '通过': 'md-st--pass', '违反': 'md-st--fail', '无法判定': 'md-st--unknown', '不适用': 'md-st--na',
}
function statusClassOf(text: string): string {
  return MD_STATUS_CLASS[text.trim().replace(/^[^\p{L}\p{N}]+/u, '')] || ''
}
const MD_KEYLEVEL_LABEL_RE = /中枢下沿|中枢上沿|20日线|上证生命线/g
const MD_KEYLEVEL_NUM_RE = /(?<==)\d+(?:\.\d+)?/g

/** 按正则把文本节点切成「文本 + 语义 span」，make 返回 null 时保留原文 */
function wrapTextNode(node: Text, re: RegExp, make: (m: RegExpMatchArray) => HTMLElement | null): boolean {
  const text = node.nodeValue || ''
  re.lastIndex = 0
  if (!re.test(text)) return false
  re.lastIndex = 0
  const frag = document.createDocumentFragment()
  let last = 0
  for (const m of text.matchAll(re)) {
    const i = m.index ?? 0
    if (i > last) frag.appendChild(document.createTextNode(text.slice(last, i)))
    frag.appendChild(make(m) ?? document.createTextNode(m[0]))
    last = i + m[0].length
  }
  if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)))
  node.replaceWith(frag)
  return true
}

function collectTextNodes(root: HTMLElement, skip: string): Text[] {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  const out: Text[] = []
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const p = (n as Text).parentElement
    if (p && !p.closest(skip)) out.push(n as Text)
  }
  return out
}

function emphasizeKeyInfo(root: HTMLElement) {
  // 中枢区间 / 现价相对位置
  collectTextNodes(root, 'pre, code, th, .md-central, .md-pos').forEach((node) => {
    wrapTextNode(node, MD_KEY_RE, (m) => {
      if (m[1] !== undefined) {
        const span = document.createElement('span')
        span.className = 'md-central'
        const lo = document.createElement('b')
        lo.textContent = m[1]
        const hi = document.createElement('b')
        hi.textContent = m[2]
        span.append('中枢[', lo, '-', hi, ']')
        return span
      }
      const span = document.createElement('span')
      span.className = 'md-pos ' + (m[0].includes('跌破') ? 'md-pos--below'
        : m[0].includes('站上') ? 'md-pos--above' : 'md-pos--in')
      span.textContent = m[0]
      return span
    })
  })

  // 关键位参考条：防线名称与点位分别加语义色（下沿=红线、上沿=强势线）
  root.querySelectorAll<HTMLElement>('blockquote').forEach((bq) => {
    if (bq.dataset.mdNote === '1') return
    const text = bq.textContent || ''
    if (text.includes('关键位参考')) {
      bq.dataset.mdNote = '1'
      bq.classList.add('md-keylevels')
      collectTextNodes(bq, 'pre, code, .md-level-label, .md-level-num').forEach((node) => {
        wrapTextNode(node, MD_KEYLEVEL_LABEL_RE, (m) => {
          const span = document.createElement('span')
          span.className = 'md-level-label'
            + (m[0].includes('下沿') ? ' md-level-label--lower'
              : m[0].includes('上沿') ? ' md-level-label--upper' : '')
          span.textContent = m[0]
          return span
        })
      })
      collectTextNodes(bq, 'pre, code, .md-level-num').forEach((node) => {
        wrapTextNode(node, MD_KEYLEVEL_NUM_RE, (m) => {
          const span = document.createElement('span')
          span.className = 'md-level-num'
          span.textContent = m[0]
          return span
        })
      })
    } else if (text.includes('无法判定')) {
      bq.dataset.mdNote = '1'
      bq.classList.add('md-unknown-note')
    }
  })

  // 风控底线表 / 状态表
  root.querySelectorAll<HTMLTableElement>('table').forEach((table) => {
    if (table.dataset.mdTable === '1') return
    const heads = Array.from(table.querySelectorAll('thead th'))
      .map(th => (th.textContent || '').trim())
    const risk = heads.includes('风险信号') && heads.includes('应对措施')
    const status = heads.includes('状态') && (heads.includes('铁律') || heads.includes('时段'))
    if (!risk && !status) return
    table.dataset.mdTable = '1'
    if (risk) {
      table.classList.add('md-table--risk')
      table.querySelectorAll('tbody tr').forEach((tr) => {
        const label = tr.querySelector('td')?.textContent || ''
        tr.classList.add(label.includes('中枢上沿') ? 'md-lvl--upper'
          : label.includes('中枢下沿') ? 'md-lvl--lower'
          : label.includes('20日线') ? 'md-lvl--ma' : 'md-lvl--other')
        tr.querySelectorAll('strong').forEach((s) => {
          if (/\d/.test(s.textContent || '')) s.classList.add('md-threshold')
        })
      })
    }
    if (status) {
      table.classList.add('md-table--status')
      table.querySelectorAll('tbody td').forEach((td) => {
        const text = (td.textContent || '').trim()
        const cls = statusClassOf(text)
        if (!cls) return
        td.classList.add('md-st-cell')
        const span = document.createElement('span')
        span.className = 'md-st ' + cls
        span.textContent = text
        td.textContent = ''
        td.appendChild(span)
      })
    }
  })
}
// ---- 第九节「体系铁律检查」细项：精选 + 折叠 + 对齐 ----
// 后端 report_builder 把每条铁律的子判据渲染为「**N. xxx · 细项**」+ <ul>；
// 归档 markdown 保持原样，只在展示层处理：全「不适用」组压成一句并默认收起，
// 有「违反/无法判定/通过」的组在摘要上显示计数，展开后按四列表格对齐。
const SUBCHECK_LI_RE = /^(\d+[a-z])\s+(.+?)：\s*(.+?)\s*[—–]\s*(.*)$/
type SubcheckItem = { key: string; label: string; status: string; detail: string }
function compactSubchecks(root: HTMLElement) {
  const frames = Array.from(root.querySelectorAll<HTMLElement>('.frame'))
    .filter(f => (f.querySelector('.frame-title')?.textContent || '').includes('铁律检查'))
  frames.forEach((frame) => {
    frame.querySelectorAll<HTMLElement>('p > strong').forEach((strong) => {
      const title = (strong.textContent || '').trim()
      if (!/·\s*细项$/.test(title)) return
      const p = strong.parentElement as HTMLElement | null
      const ul = p?.nextElementSibling
      if (!p || !ul || ul.tagName !== 'UL') return
      const items: SubcheckItem[] = []
      Array.from(ul.querySelectorAll('li')).forEach((li) => {
        const raw = (li.textContent || '').trim()
        const m = raw.match(SUBCHECK_LI_RE)
        if (m) items.push({ key: m[1], label: m[2].trim(), status: m[3].trim(), detail: m[4].trim() })
      })
      if (!items.length) return
      const hit = (word: string) => items.filter(x => x.status.includes(word)).length
      const nFail = hit('违反'), nUnknown = hit('无法判定'), nPass = hit('通过'), nNa = hit('不适用')
      const actionable = nFail + nUnknown + nPass
      const bits = [`细项 ${items.length} 项`]
      if (nFail) bits.push(`违反 ${nFail}`)
      if (nUnknown) bits.push(`无法判定 ${nUnknown}`)
      if (nPass) bits.push(`通过 ${nPass}`)
      if (nNa) bits.push(`不适用 ${nNa}`)
      const focus = actionable === 0 ? items
        : items.filter(x => x.status.includes('违反') || x.status.includes('无法判定'))
      const detailText = Array.from(new Set(focus.map(x => x.detail).filter(Boolean))).join('；')
      const prefix = actionable === 0
        ? items.length === 1 ? `${items[0].key} 不适用`
          : `${items[0].key}–${items[items.length - 1].key} 均不适用`
        : focus.length ? focus.map(x => x.key).join('/') : ''

      const details = document.createElement('details')
      details.className = 'md-subcheck-fold'
        + (nFail ? ' md-subcheck-fold--fail' : nUnknown ? ' md-subcheck-fold--warn' : '')
      details.setAttribute('data-test', 'md-subcheck-fold')
      const summary = document.createElement('summary')
      const titleSpan = document.createElement('span')
      titleSpan.className = 'md-subcheck-title'
      titleSpan.textContent = title
      const countSpan = document.createElement('span')
      countSpan.className = 'md-subcheck-count'
      countSpan.textContent = bits.join(' · ')
      const detailSpan = document.createElement('span')
      detailSpan.className = 'md-subcheck-detail'
      detailSpan.textContent = prefix + (detailText ? `：${detailText}` : '')
      summary.append(titleSpan, countSpan, detailSpan)
      details.appendChild(summary)

      const wrap = document.createElement('div')
      wrap.className = 'md-table-wrap md-subcheck-wrap'
      const table = document.createElement('table')
      table.className = 'md-subcheck-table'
      const thead = document.createElement('thead')
      const htr = document.createElement('tr')
      for (const h of ['编号', '子判据', '状态', '说明']) {
        const th = document.createElement('th')
        th.textContent = h
        htr.appendChild(th)
      }
      thead.appendChild(htr)
      table.appendChild(thead)
      const tbody = document.createElement('tbody')
      items.forEach((it) => {
        const tr = document.createElement('tr')
        const c1 = document.createElement('td')
        c1.textContent = it.key
        const c2 = document.createElement('td')
        c2.className = 'md-subcheck-label-cell'
        c2.textContent = it.label
        const c3 = document.createElement('td')
        c3.className = 'md-subcheck-status-cell'
        const st = document.createElement('span')
        st.className = 'md-st ' + (statusClassOf(it.status) || 'md-st--na')
        st.textContent = it.status
        c3.appendChild(st)
        const c4 = document.createElement('td')
        c4.className = 'md-subcheck-detail-cell'
        c4.textContent = it.detail
        tr.append(c1, c2, c3, c4)
        tbody.appendChild(tr)
      })
      table.appendChild(tbody)
      wrap.appendChild(table)
      details.appendChild(wrap)
      p.replaceWith(details)
      ul.remove()
    })
  })
}

async function decorateMarkdown() {
  await nextTick()
  const root = mdBodyRef.value
  if (!root) return
  const used = new Map<string, number>()
  root.querySelectorAll<HTMLElement>('h1,h2,h3,h4,h5,h6').forEach((h) => {
    const base = slugify(h.textContent || '')
    if (!base) return
    const n = used.get(base) ?? 0
    used.set(base, n + 1)
    h.id = n === 0 ? base : `${base}-${n}`
    if (!h.dataset.chanAnchor) {
      const a = document.createElement('a')
      a.className = 'md-anchor'
      a.href = `#${h.id}`
      a.textContent = '#'
      h.prepend(a)
      h.dataset.chanAnchor = '1'
    }
  })
  // 表格套一层横向滚动容器：窄屏只在表内滚动，整页不横向溢出（同 Guide.vue）
  root.querySelectorAll('table').forEach((table) => {
    if (table.parentElement?.classList.contains('md-table-wrap')) return
    const wrap = document.createElement('div')
    wrap.className = 'md-table-wrap'
    table.replaceWith(wrap)
    wrap.appendChild(table)
  })
  // 关键信息语义标记（中枢/相对位置/风控阈值/铁律四态）：必须在表格折叠前完成，
  // 折叠会把表格搬进 <details>，之后再查 DOM 仍可行但顺序更绕。
  emphasizeKeyInfo(root)
  // 铁律细项：全不适用默认压成一句收起，有违反的摘要上屏；放在长表折叠之前
  compactSubchecks(root)
  // 报告↔信号明细联动：行首格 6 位代码的表格行点击 → 跳信号明细并筛选
  root.querySelectorAll('tr[data-chan-code]').forEach((tr) => {
    const code = tr.getAttribute('data-chan-code') || ''
    if (!code) return
    tr.classList.add('chan-link-row')
    tr.addEventListener('click', () => gotoSignals(code))
  })
  // 第二节「三步法执行过程」的三张表（2026-12-02）：
  // 1) 行尾加「图」按钮 → 复用单票缠论结构查看器（点行本身仍跳信号明细）；
  // 2) 这三张表默认展开，其它长表保持折叠（只影响该节，避免整页展开）。
  const isStepSection = (title: string) => title.includes('三步法执行过程')
  root.querySelectorAll('.md-table-wrap > table').forEach((table) => {
    const title = sectionTitleOf(table)
    if (!isStepSection(title)) return
    const headRow = table.querySelector('thead tr')
    if (headRow && !headRow.querySelector('th[data-chan-chart-col]')) {
      const th = document.createElement('th')
      th.textContent = '结构图'
      th.setAttribute('data-chan-chart-col', '1')
      headRow.appendChild(th)
    }
    table.querySelectorAll('tbody tr').forEach((tr) => {
      const code = tr.getAttribute('data-chan-code') || ''
      const td = document.createElement('td')
      if (code) {
        const btn = document.createElement('button')
        btn.type = 'button'
        btn.className = 'btn btn-sm'
        btn.textContent = '图'
        btn.title = `查看 ${code} 缠论结构图`
        btn.addEventListener('click', (e) => {
          e.stopPropagation()   // 行点击仍走「跳信号明细」，两个入口并存
          openChart(code)
        })
        td.appendChild(btn)
      } else {
        td.textContent = '—'
      }
      tr.appendChild(td)
    })
  })

  // 长表格折叠（≥10 行）：复盘报告里候选池/信号表动辄上百行，默认收起，
  // summary 显示行数与前几列表头，点击展开；折叠态内仍可纵向滚动、表头吸顶。
  root.querySelectorAll('.md-table-wrap > table').forEach((table) => {
    const wrap = table.parentElement as HTMLElement
    if (!wrap || wrap.parentElement?.classList.contains('md-table-fold')) return
    const rows = table.querySelectorAll('tbody tr').length
    if (rows < 10) return
    const summary = document.createElement('summary')
    summary.className = 'md-fold-summary'
    const title = document.createElement('span')
    title.className = 'md-fold-title'
    title.textContent = `数据表（${rows} 行）`
    const hint = document.createElement('span')
    hint.className = 'md-fold-hint'
    const cols = Array.from(table.querySelectorAll('thead th'))
      .map(th => (th.textContent || '').trim()).filter(Boolean).slice(0, 3)
    hint.textContent = (cols.join(' · ') || '点击展开/收起') + ' · 点击展开/收起'
    summary.append(title, hint)
    const details = document.createElement('details')
    details.className = 'md-table-fold'
    details.appendChild(summary)
    wrap.replaceWith(details)
    details.appendChild(wrap)
    // 三步法执行过程的三张表默认展开；其余长表保持折叠
    if (isStepSection(sectionTitleOf(table))) details.open = true
    // 显式接管开合（原生 details 在部分表格滚动容器内点击 summary 不回卷——
    // preventDefault 后手动翻转，保证「展开/收起」双向确定）
    summary.addEventListener('click', (e) => {
      e.preventDefault()
      details.open = !details.open
    })
  })
}

function sectionTitleOf(el: Element): string {
  const frame = el.closest('.frame')
  const t = frame?.querySelector('.frame-title')?.textContent || ''
  return t.trim()
}
// 报告正文要等 loading 收起后才进 DOM：只监听 reviewSections 会在加载态拿到空 ref，
// 导致语义标记/细项折叠偶发不生效（生产包实测）。loading 翻起时补跑一次。
watch([reviewSections, loading], () => {
  if (!loading.value) void decorateMarkdown()
})

function gotoSignals(code: string) {
  searchText.value = code
  if (tab.value === 'signals') {
    loadSignals()  // 已在本页：手动刷新；切页场景由 watch(tab) 统一触发，避免双算
  } else {
    tab.value = 'signals'
  }
}

// ---- 单票缠论结构图（信号明细行 / 报告表格行 → 内嵌查看器） ----
// 开图是 vendored 子进程渲染：连续点击只保留最后一次（180ms 去抖），
// 同一只不重复加载；后端另有历史日期 HTML 缓存（按 code+date）。
const chartCode = ref('')
let chartTimer: number | null = null
/** 中文买点 → 命令单 signal_name：与后端 chan_scheduler._signal_name_of 同口径。
 *  「类二买」含「二买」子串，必须排在「二买」之前，否则辅助买点会被降级为主买点。 */
const BUY_SIGNAL_TO_CODE: ReadonlyArray<[string, string]> = [
  ['类二买', 'CHAN_B2C'], ['一买', 'CHAN_B1'], ['二买', 'CHAN_B2'], ['三买', 'CHAN_B3'],
]
const BUY_SIGNAL_CODES = new Set(['CHAN_B1', 'CHAN_B2', 'CHAN_B2C', 'CHAN_B3'])
function toChanSignalCode(raw: unknown): string {
  const s = String(raw || '').trim()
  if (BUY_SIGNAL_CODES.has(s.toUpperCase())) return s.toUpperCase()
  for (const [key, code] of BUY_SIGNAL_TO_CODE) {
    if (s.includes(key)) return code
  }
  return 'CHAN_B2'
}

/** 投研信号 → 实盘命令单深链：把日期/代码/买点/收盘价带到「缠论实盘」预填，
 *  执行仍走实盘侧纪律闸与引擎校验，不绕过任何风控。 */
function toChanLive(r: ChanSignalRow) {
  if (!router) return
  router.push({
    path: '/chan-live',
    query: {
      code: r.code, name: r.name || '', date: r.date,
      signal: toChanSignalCode(r.buy_signal || r.buy_action),
      close: String(r.close ?? ''),
    },
  })
}

function openChart(code: string) {
  if (chartTimer != null) window.clearTimeout(chartTimer)
  if (code === chartCode.value) return
  chartTimer = window.setTimeout(() => {
    chartCode.value = code
    chartTimer = null
  }, 180)
}
function closeChart() {
  if (chartTimer != null) { window.clearTimeout(chartTimer); chartTimer = null }
  chartCode.value = ''
}

// 浮层开合：Esc 关闭 + 锁背景滚动（关闭/卸载时还原，避免整页滚不动）
let prevBodyOverflow = ''
function onChartKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') closeChart()
}
watch(chartCode, (code) => {
  if (code) {
    prevBodyOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    document.addEventListener('keydown', onChartKeydown)
  } else {
    document.body.style.overflow = prevBodyOverflow
    document.removeEventListener('keydown', onChartKeydown)
  }
})
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onChartKeydown)
  document.body.style.overflow = prevBodyOverflow
})

// 结构图 HTML 由后端 vendored 生成，自带亮色内联样式（body/#333、svg 底 #fff）。
// 暗色下往同源 iframe 文档补一层覆盖，不侵入 vendored 产物；切主题时重注入。
// 颜色全部取自当前主题变量，避免另维护一套深色常量。
const chartFrameRef = ref<HTMLIFrameElement | null>(null)
function chartDarkCss(): string {
  const bg = cssVar('--bg'), card = cssVar('--card-bg'), ink = cssVar('--ink')
  const soft = cssVar('--ink-soft'), faint = cssVar('--ink-faint')
  const line = cssVar('--line'), link = cssVar('--link')
  return [
    `html,body{background:${bg} !important;color:${ink} !important}`,
    `h1{color:${ink} !important}`,
    `h2{color:${link} !important}`,
    `p{color:${soft} !important}`,
    `p b{color:${ink} !important}`,
    `svg{background:${card} !important;border-color:${line} !important}`,
    `[fill="#333"],[fill="#666"]{fill:${ink} !important}`,
    `[fill="#999"]{fill:${faint} !important}`,
    `[stroke="#333"]{stroke:${ink} !important}`,
    `[stroke="#eee"]{stroke:${line} !important}`,
  ].join('\n')
}
function applyChartFrameTheme() {
  const doc = chartFrameRef.value?.contentDocument
  if (!doc) return
  const existing = doc.getElementById('chan-chart-dark-theme')
  if (theme.value !== 'dark') { existing?.remove(); return }
  const css = chartDarkCss()
  if (existing) { existing.textContent = css; return }
  const style = doc.createElement('style')
  style.id = 'chan-chart-dark-theme'
  style.textContent = css
  doc.head.appendChild(style)
}
watch(theme, () => nextTick(applyChartFrameTheme))

// ---- 独立线持仓市值曲线（历史仓位复现小图） ----
const curveRef = ref<HTMLElement | null>(null)
const curveRows = ref<Array<{ date: string; market_value: number; n_positions: number }>>([])
let curveChart: echarts.ECharts | null = null
async function loadCurve() {
  try {
    const r = await getChanHoldingsCurve(60)
    curveRows.value = r.rows || []
    await nextTick()
    renderCurve()
  } catch { /* 曲线失败不影响复盘主内容 */ }
}
function renderCurve() {
  if (!curveRef.value || !curveRows.value.length) return
  try {
    if (!curveChart) curveChart = echarts.init(curveRef.value)
    const dates = curveRows.value.map(r => r.date)
    const mv = curveRows.value.map(r => r.market_value)
    const option = applyBase({
      grid: { left: 8, right: 16, top: 24, bottom: 8, containLabel: true },
      tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', data: dates, boundaryGap: false },
      yAxis: { type: 'value', scale: true, splitLine: { lineStyle: { opacity: 0.4 } } },
      series: [{
        name: '持仓市值', type: 'line', data: mv, smooth: true, showSymbol: false,
        lineStyle: { width: 1.6 }, areaStyle: { opacity: 0.18 },
      }],
    })
    setThemed(curveChart, option)
    curveChart.resize()
  } catch { /* jsdom/隐藏容器下 echarts 不可用则跳过（测试兼容） */ }
}
watch(tab, (t) => { if (t === 'review') nextTick(renderCurve) })

// ---- 两级判定口径（顺序固定：① 出池口径 → ② 30 分钟确认）----
// 两级都是**全局开关**：复盘与实盘读同一份配置，在复盘页切换＝实盘下一轮继承；
// 已有命令单按建单时口径执行。第一级决定「有没有候选」，第二级只对第一级的候选生效。
const entryProfile = ref<ChanEntryProfile | null>(null)
const confirmMode = ref<ChanConfirmMode | null>(null)
const profileBusy = ref(false)
/** b/c/d 是本次沟通对三种新确认口径的简称，a 为原默认档 */
const MODE_BADGE: Record<string, string> = {
  last_bar: 'a', any_bar: 'b', state_bar: 'c', alive_bar: 'd',
}
const ENTRY_GATE_KEYS_UI = ['weekly_trend', 'amount_min', 'structure_target_r',
                            'market_breadth', 'growth_line', 'same_sector']

const entryProfileText = computed(() => {
  const p = entryProfile.value
  if (!p) return '读取中…'
  const sw = p.switches || {}
  const on = ENTRY_GATE_KEYS_UI.filter(k => sw[k]).length
  const base = on === 0
    ? '六道入场闸全关（仅三步法前置闸 + 风控生效）'
    : `六道入场闸 ${on}/${ENTRY_GATE_KEYS_UI.length} 开`
  if (p.entry_profile === 'doc') {
    const threeOff = [sw['wyckoff_gate'], sw['ma_gate']].filter(v => v === false).length
    return `${base}；文档档已关威科夫/均线 ${threeOff}/2 闸`
  }
  return base
})

async function loadProfiles() {
  // 逐级独立取数：任一级失败（含测试桩缺方法）都只是该级显示为空，不牵连另一级。
  try { entryProfile.value = await getChanEntryProfile() }
  catch { entryProfile.value = null }
  try { confirmMode.value = await getChanConfirmMode() }
  catch { confirmMode.value = null }
}

/** 两级串联的实际数字：① 的产出就是 ② 的输入（① 为 0 时 ② 必然无信号） */
const cascade = computed(() => {
  const d = intraday.value
  if (!d) return null
  const rows = d.rows || []
  const okRows = rows.filter(r => r.entry_ok)
  return {
    pool: (d.candidates || []).length,
    judged: rows.length,
    ok: okRows.length,
    hitBars: okRows.map(r => r.first_signal_bar).filter(Boolean).slice(0, 6) as string[],
  }
})

/** 切换口径统一走审计：先确认影响面，再收操作人与原因 */
function askAudit(title: string): { operator: string; reason: string } | null {
  if (!window.confirm(title)) return null
  const operator = (window.prompt('操作人（审计留痕，2–40 字）') || '').trim()
  if (!operator) return null
  const reason = (window.prompt('切换原因（审计留痕）') || '').trim()
  if (!reason) return null
  return { operator, reason }
}

const ENTRY_PROFILE_ORDER: ChanEntryProfileMode[] = ['strict', 'loose', 'doc']
const ENTRY_PROFILE_LABEL: Record<ChanEntryProfileMode, string> = {
  strict: '严格口径', loose: '宽松口径', doc: '文档口径',
}
const ENTRY_PROFILE_DESC: Record<ChanEntryProfileMode, string> = {
  strict: '严格口径（六道入场闸全开 + 威科夫/均线闸全开）',
  loose: '宽松口径（关闭六道入场闸与两个减半；威科夫/均线闸仍开）',
  doc: '文档口径（六道闸全开，仅关威科夫≥2 与均线≥5，复现投资纪律 v1.0 选股）',
}

async function switchEntryProfileTo(target: ChanEntryProfileMode) {
  const cur = entryProfile.value
  if (!cur || profileBusy.value || target === cur.entry_profile) return
  const label = ENTRY_PROFILE_DESC[target]
  const audit = askAudit(
    `第一级「出池口径」切换到：${label}？\n\n`
    + '这是全局开关：实盘 14:30 建单轮次立即继承；已有命令单按建单时口径执行。\n'
    + '妖股闸与风控（ATR 止损/仓位/熔断）三档都不放宽；doc 档仅关闭威科夫≥2 与均线≥5。')
  if (!audit) return
  profileBusy.value = true
  try {
    entryProfile.value = await setChanEntryProfile({ entry_profile: target, ...audit })
    notice.value = `出池口径已切到${entryProfile.value.entry_profile_label}，候选池将按新口径重算`
    await Promise.all([loadReview(), loadIntraday()])
    if (tab.value === 'signals') await loadSignals()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '出池口径切换失败'
  } finally { profileBusy.value = false }
}

async function switchConfirmMode(key: string, label: string) {
  if (!confirmMode.value || profileBusy.value) return
  if (confirmMode.value.confirm_mode === key) return
  const audit = askAudit(
    `第二级「30 分钟确认」切换到：${label}？\n\n`
    + '这是全局开关：复盘（含历史复核重算）与实盘 14:30 建单轮次读同一份配置，切换即继承。\n'
    + '只改「入场确认」，不改出池、仓位、止损止盈与熔断。')
  if (!audit) return
  profileBusy.value = true
  try {
    confirmMode.value = await setChanConfirmMode({ confirm_mode: key as any, ...audit })
    notice.value = `30 分钟确认已切到「${confirmMode.value.confirm_mode_label}」`
    await loadIntraday()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '确认口径切换失败'
  } finally { profileBusy.value = false }
}

onMounted(async () => {
  void loadUniverse()
  void loadChain()
  void loadProfiles()
  await loadHealth()
  await loadDates()
  await Promise.all([loadReview(), loadDiscipline(), loadRuns(), loadCurve()])
  void loadCaliber()
  void loadAccountHoldings()
  await loadTimetable()
})

const renderedMarkdown = computed(() => {
  if (!markdown.value) return ''
  const out = marked.parse(markdown.value)
  return typeof out === 'string' ? out : ''
})
void renderedMarkdown
</script>

<template>
  <div>
    <PageHeader title="缠论投研" :crumbs="['研究', '缠论投研']">
      <span class="status-chip">
        <span class="status-dot" :class="mode === 'full' ? 'online' : 'offline'" />
        {{ mode === 'full' ? '全市场缓存' : '受限回放' }}
      </span>
      <span class="status-chip">覆盖起点 {{ coverageFrom || '—' }}</span>
      <span class="status-chip" :title="health?.message || ''">
        <span class="status-dot" :class="health?.stale === false ? 'online' : 'offline'" />
        缓存截至 {{ health?.target_date || '—' }}
      </span>
      <button class="btn btn-sm" :disabled="refreshing" @click="refreshData">
        {{ refreshing ? '同步中…' : '↻ 同步最新K线' }}
      </button>
      <button class="btn btn-sm" :disabled="min30Busy" data-test="chan-min30-backfill"
              title="只补 30 分钟K：先拉当日 1 分钟数据入库，再按已收线根数补齐（14:30 确认依赖它）"
              @click="backfillMin30">
        {{ min30Busy ? '补数中…' : '⤓ 补 30 分钟K' }}
      </button>
      <button class="btn btn-sm" :disabled="minuteFixBusy" data-test="chan-minute-backfill"
              title="按需补票池当日 1m 缺口（只补已闭合、早于当前分钟的标签；收盘后才写入缺口台账）"
              @click="fixMinuteGaps">
        {{ minuteFixBusy ? '补 1m 中…' : '⤓ 补 1m 缺口' }}
      </button>
      <span v-if="minuteFixMsg" class="hint" data-test="chan-minute-backfill-result">{{ minuteFixMsg }}</span>
    </PageHeader>

    <!-- 两级判定口径（顺序固定：① 出池口径 → ② 30 分钟确认｜两级均为全局开关，实盘继承） -->
    <div class="card" style="padding:12px 14px;margin-bottom:12px" data-test="chan-profile-cascade">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <strong style="font-size:13px">判定口径</strong>
        <span style="font-size:12px;color:var(--ink-faint)">
          先定①出池（有没有候选），再定②确认（候选能不能成交）；两级都是全局开关，实盘同步继承
        </span>
        <span style="flex:1" />
        <button class="btn btn-sm" :disabled="profileBusy" @click="loadProfiles">刷新</button>
      </div>

      <!-- ① 出池口径：六道入场闸开 / 关 -->
      <div style="display:flex;align-items:flex-start;gap:10px;margin-top:12px">
        <span class="status-chip" style="font-weight:600;flex:0 0 auto">① 出池口径</span>
        <div style="flex:1;min-width:0">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="status-chip" data-test="chan-entry-profile-chip">
              <span class="status-dot" :class="entryProfile && entryProfile.entry_profile !== 'strict' ? 'offline' : 'online'" />
              {{ entryProfile?.entry_profile_label || '读取中…' }}
            </span>
            <span style="font-size:12px;color:var(--ink-soft)">{{ entryProfileText }}</span>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px">
            <button v-for="mode in ENTRY_PROFILE_ORDER" :key="mode" class="btn btn-sm"
              :class="entryProfile?.entry_profile === mode ? 'btn-primary' : ''"
              :disabled="profileBusy || !entryProfile || entryProfile.entry_profile === mode"
              :title="ENTRY_PROFILE_DESC[mode]"
              @click="switchEntryProfileTo(mode)">
              {{ ENTRY_PROFILE_LABEL[mode] }}{{ entryProfile?.entry_profile === mode ? '（当前）' : '' }}
            </button>
          </div>
          <div style="margin-top:4px;font-size:12px;color:var(--ink-faint)">
            直接点选目标档位（当前档禁用）；每次切换填操作人 + 原因写审计台账。默认严格（全开）；宽松关六道闸+减半；文档六道闸全开、仅关威科夫≥2/均线≥5（复现投资纪律 v1.0 选股）。
            六道入场闸：周线↑ / 成交额 &gt;0.8 亿 / 结构目标位+R / 市场宽度 / 成长股禁买线 / 同板块≤2。
            妖股闸与风控（ATR 止损 / 四档仓位 / 三类熔断）三档都不放宽。
          </div>
        </div>
      </div>

      <div style="margin:8px 0 8px 30px;font-size:12px;color:var(--ink-faint);border-left:2px solid var(--line);padding-left:10px">
        ↓ ① 决定候选池规模；① 无候选时 ② 没有输入（确认模式不产生信号）
      </div>

      <!-- ② 30 分钟确认：a / b / c / d -->
      <div style="display:flex;align-items:flex-start;gap:10px">
        <span class="status-chip" style="font-weight:600;flex:0 0 auto">② 30分钟确认</span>
        <div style="flex:1;min-width:0">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="status-chip" data-test="chan-confirm-mode-chip">
              {{ confirmMode?.confirm_mode_label || '读取中…' }}
            </span>
            <button v-for="m in (confirmMode?.modes || [])" :key="m.key"
                    class="btn btn-sm"
                    :class="{ 'btn-primary': m.current }"
                    :title="m.description"
                    :disabled="profileBusy || m.current"
                    :data-test="`chan-confirm-mode-${m.key}`"
                    @click="switchConfirmMode(m.key, m.label)">
              {{ MODE_BADGE[m.key] || '' }} · {{ m.label }}
            </button>
          </div>
          <div style="margin-top:4px;font-size:12px;color:var(--ink-soft)">
            {{ (confirmMode?.modes || []).find(m => m.current)?.description }}
          </div>
          <div style="margin-top:4px;font-size:12px;color:var(--ink-faint)">
            {{ confirmMode?.scope_note }}
          </div>
          <!-- 两级串联的实际数字：① 的产出就是 ② 的输入 -->
          <div v-if="cascade" style="margin-top:8px;font-size:12px;line-height:1.6"
               :style="cascade.pool === 0 ? 'color:var(--warn)' : 'color:var(--ink-soft)'"
               data-test="chan-cascade-chain">
            <template v-if="cascade.pool === 0">
              ① 出池 <strong>0</strong> 只 → ② 没有候选可确认：此时无论选哪个确认模式都不会产生信号，
              应先放宽①（出池口径）或检查买点 / 30 分钟数据，而不是调②。
            </template>
            <template v-else>
              ① 出池 <strong>{{ cascade.pool }}</strong> 只 → ② 判定 {{ cascade.judged }} 只，
              确认成立 <strong>{{ cascade.ok }}</strong> 只
              <span v-if="cascade.hitBars.length">（首个成立根：{{ cascade.hitBars.join('、') }}）</span>
            </template>
          </div>
        </div>
      </div>

      <div v-if="(entryProfile?.in_flight?.count || 0) > 0"
           style="margin-top:8px;font-size:12px;color:var(--warn)">
        在途命令单 {{ entryProfile?.in_flight?.count }} 张：按建单时口径继续执行，不受本次切换影响。
      </div>
    </div>

    <!-- 缠论票池：来源/规模/缠论自有筛选阈值（底部可手动重建） -->
    <div class="card" style="padding:12px 14px;margin-bottom:12px" data-test="chan-universe">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <strong style="font-size:13px">缠论票池</strong>
        <span class="status-chip">
          <span class="status-dot" :class="universe?.enabled ? 'online' : 'offline'" />
          {{ universe ? (universe.enabled ? '重建已启用' : '未启用（冻结缓存）') : '读取中…' }}
        </span>
        <span class="status-chip" data-test="chan-universe-source">
          来源 {{ SOURCE_LABEL[universe?.source || ''] || universe?.source || '—' }}
        </span>
        <span class="status-chip" data-test="chan-universe-scale">
          生效 {{ universe?.effective_codes ?? '—' }} 只（缓存 {{ universe?.cache_codes ?? '—' }}
          + 重建 {{ universe?.selected_codes ?? '—' }}）
        </span>
        <span class="status-chip">上限 {{ universe?.max_codes ? universe.max_codes + ' 只' : '不限' }}</span>
        <span style="flex:1" />
        <button class="btn btn-sm" data-test="chan-universe-rebuild"
                :disabled="universeBusy" @click="rebuildUniverse">
          {{ universeBusy ? '重建中…' : (universe?.enabled ? '↻ 重建票池' : '↻ 发起重建（未启用）') }}
        </button>
        <button class="btn btn-sm" :disabled="universeBusy" @click="loadUniverse">刷新</button>
      </div>

      <div v-if="universeError" class="chan-msg chan-msg-error" style="margin-top:8px">
        {{ universeError }}
      </div>

      <div style="margin-top:8px;font-size:12px;color:var(--ink-soft)" data-test="chan-universe-threshold">
        当前阈值：{{ universeThresholdText }}
      </div>
      <div style="margin-top:4px;font-size:12px;color:var(--ink-soft)" data-test="chan-universe-chain">
        {{ chainText }}
      </div>
      <div style="margin-top:4px;font-size:12px;color:var(--ink-faint)" data-test="chan-universe-note">
        {{ universe?.note || '缠论票池按缠论自有口径筛选：总市值分档、换手率区间、近 20 日均额×量能系数、妖股/暴雷判据，不设次新剔除。' }}
      </div>
      <div style="margin-top:6px;font-size:12px;color:var(--ink-soft)" data-test="chan-universe-build">
        上次重建：{{ universeBuildText }}
      </div>
      <ul v-if="universeBuildNotes.length" style="margin:4px 0 0;padding-left:18px;font-size:12px;color:var(--warn)">
        <li v-for="(n, i) in universeBuildNotes" :key="i">{{ n }}</li>
      </ul>
      <div v-if="universe && !universe.enabled" data-test="chan-universe-disabled"
           style="margin-top:6px;font-size:12px;color:var(--warn)">
        未启用（chan.universe.enabled=false）：票池 = 已缓存 K 线标的，重建不会改变实盘票池，
        也不会覆盖任何缓存。
      </div>
    </div>

    <!-- 全市场链路：本次走 legacy 还是 market_first、各段筛选与耗时、可否手动触发 -->
    <div class="card" style="padding:12px 14px;margin-bottom:12px" data-test="chan-chain">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <strong style="font-size:13px">全市场链路</strong>
        <span class="status-chip" data-test="chan-chain-mode">
          <span class="status-dot" :class="chain?.caliber_mode === 'market_first' ? 'online' : 'offline'" />
          {{ chainModeLabel }}
        </span>
        <span v-if="chain" class="status-chip">日期 {{ chain.day || '今日' }}</span>
        <span style="flex:1" />
        <button class="btn btn-sm" data-test="chan-chain-run" :disabled="chainRunBusy" @click="runChainOnce">
          {{ chainRunBusy ? '执行中…' : (chain?.caliber_mode === 'market_first' ? '▶ 跑一次链路' : '▶ 跑一次链路（未启用）') }}
        </button>
        <button class="btn btn-sm" :disabled="chainRunBusy" @click="loadChain">刷新</button>
      </div>

      <div v-if="chainError" class="chan-msg chan-msg-error" style="margin-top:8px">{{ chainError }}</div>

      <template v-if="chain">
        <div style="margin-top:8px;font-size:12px;color:var(--ink-soft)" data-test="chan-chain-summary">
          本次链路：
          <template v-if="chain.market_first?.built_at">
            全市场筛选 →
            全市场 {{ chain.market_first.pool_size ?? '—' }} ·
            过流动性 {{ chain.market_first.after_liquidity ?? '—' }} ·
            过风险 {{ chain.market_first.after_risk ?? '—' }} ·
            可判定 {{ chain.market_first.available_codes ?? '—' }} ·
            出池 {{ chain.market_first.buy_count ?? '—' }}
            <span v-if="chain.market_first.candidates != null">（候选 {{ chain.market_first.candidates }}）</span>
          </template>
          <template v-else>
            缓存票池 · {{ chain.legacy?.note }}
          </template>
        </div>

        <!-- 30 分钟覆盖：池口径一条，取代旧的「30分钟K缺根 N 只」「池内仍有 N 只」两条 -->
        <div v-if="min30Coverage" data-test="chan-min30-coverage"
             style="margin-top:8px;font-size:12px;color:var(--ink-soft)">
          <span data-test="chan-min30-coverage-text">{{ min30Coverage.text }}</span>
          <span v-if="min30TargetFailed > 0" class="status-chip"
                data-test="chan-min30-target-tag" style="margin-left:8px">
            达标票口径缺根 {{ min30TargetFailed }}
          </span>
          <details v-if="min30Groups.length" data-test="chan-min30-groups"
                   style="margin-top:6px">
            <summary style="cursor:pointer">
              原因分档 {{ min30Groups.length }} 档 / {{ min30Coverage.not_ready }} 只
            </summary>
            <ul style="margin:6px 0 0 16px">
              <li v-for="g in min30Groups" :key="g.key"
                  :data-test="`chan-min30-group-${g.key}`">
                <b>{{ g.label }}</b> {{ g.count }} 只：{{ g.codes.join('、') }}
              </li>
            </ul>
          </details>
        </div>

        <div v-if="chainFallbackText" data-test="chan-chain-fallback"
             style="margin-top:6px;font-size:12px;color:var(--warn)">
          {{ chainFallbackText }}
        </div>

        <div v-if="chainStages.length" style="margin-top:8px">
          <table>
            <thead>
              <tr><th>阶段</th><th>数量</th><th>筛掉</th><th>耗时</th></tr>
            </thead>
            <tbody>
              <tr v-for="(s, i) in chainStages" :key="s.name + i">
                <td>{{ s.label || CHAIN_STAGE_LABEL[s.name] || s.name }}</td>
                <td>{{ s.count ?? '—' }}</td>
                <td>{{ s.dropped ?? '—' }}</td>
                <td>{{ s.elapsed_ms != null ? (s.elapsed_ms / 1000).toFixed(1) + ' s' : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div style="margin-top:6px;font-size:12px;color:var(--ink-faint)" data-test="chan-chain-note">
          {{ chain.note }}
        </div>
        <ul v-if="chain.market_first?.notes?.length" style="margin:4px 0 0;padding-left:18px;font-size:12px;color:var(--warn)">
          <li v-for="(n, i) in chain.market_first.notes" :key="i">{{ n }}</li>
        </ul>
        <div v-if="chain.market_first?.error" class="chan-msg chan-msg-error" style="margin-top:6px">
          {{ chain.market_first.error }}
        </div>
      </template>
    </div>

    <div class="frame">
      <div class="frame-head">
        <span class="frame-num">00</span>
        <span class="frame-title">查询日期</span>
        <div class="frame-actions">
          <select v-model="selectedDate" class="field-select">
            <option v-for="d in dates" :key="d" :value="d">{{ dateLabel(d) }}</option>
          </select>
          <button class="btn btn-sm" :disabled="loading" @click="rebuild">重算该日</button>
        </div>
      </div>
      <div class="frame-body">
        <!-- 自由输入任意日期：先给判定（交易日/非交易日/超出覆盖），再决定跳转或重算 -->
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 10px">
          <input v-model="freeDate" type="date" class="field-select" style="width:160px"
                 data-test="review-date-input" @keyup.enter="jumpFreeDate()" />
          <button class="btn btn-sm" :disabled="!freeDateInfo.jumpable"
                  data-test="review-date-jump" @click="jumpFreeDate()">确认跳转</button>
          <button class="btn btn-sm" :disabled="!freeDateInfo.rebuildable"
                  data-test="review-date-rebuild" @click="jumpFreeDate(true)">重算该日</button>
          <span class="form-hint" style="margin:0"
                :style="{ color: freeDateInfo.jumpable ? '' : 'var(--red)' }"
                data-test="review-date-status">{{ freeDateInfo.text }}</span>
        </div>
        <div v-if="errorMsg" class="card chan-msg chan-msg-error">{{ errorMsg }}</div>
        <div v-if="notice" class="card chan-msg chan-msg-ok">{{ notice }}</div>
        <p v-if="selectedDateStatus && !selectedDateStatus.has_report" class="form-hint" style="margin:0">
          该日无归档复盘{{ selectedDateStatus.rebuildable ? '；缓存有当日 K 线，可直接点「重算该日」生成' : '，且缓存未覆盖该日' }}。
        </p>
      </div>
    </div>

    <div class="frame">
      <div class="frame-head">
        <span class="frame-num">01</span>
        <span class="frame-title">今日时间表（说明书 1.02）</span>
        <div class="frame-actions">
          <button class="btn btn-sm" :disabled="!!ttBusy" @click="runTimetable('premarket')">
            {{ ttBusy === 'premarket' ? '执行中…' : '盘前体检' }}
          </button>
          <button class="btn btn-sm" :disabled="!!ttBusy" @click="runTimetable('hourly')">
            {{ ttBusy === 'hourly' ? '执行中…' : '量能/K线' }}
          </button>
          <button class="btn btn-sm" :disabled="!!ttBusy" @click="runTimetable('postmarket')">
            {{ ttBusy === 'postmarket' ? '执行中…' : '盘后复盘' }}
          </button>
        </div>
      </div>
      <div class="frame-body">
        <div v-if="!timetable" class="form-hint">时间表状态不可用（缠论计算依赖缺失，或后端尚未重启到新版本）</div>
        <template v-else>
          <div class="chan-meta-row">
            <span class="status-chip">{{ timetable.phase }}</span>
            <span class="status-chip">核心池 {{ timetable.today.core_codes.length }} 只</span>
            <span class="status-chip">{{ timetable.running ? '调度线程运行中' : '调度线程未运行' }}</span>
          </div>
          <div v-if="timetable.today.premarket?.market?.ok" class="form-hint" style="margin:6px 0 2px">
            上证 {{ timetable.today.premarket.market.close }}（{{ timetable.today.premarket.market.change_pct }}%）｜{{ timetable.today.premarket.market.state }}｜仓位上限 {{ (Number(timetable.today.premarket.market.position_cap || 0) * 100).toFixed(0) }}%
            <span v-if="timetable.today.premarket.market.risk_flags?.length">｜风险：{{ timetable.today.premarket.market.risk_flags.join('；') }}</span>
          </div>
          <div style="margin-top:6px">
            <div v-for="t in timetable.timetable" :key="t.key"
                 style="display:flex;gap:12px;align-items:center;padding:3px 0;font-size:13px">
              <span class="status-chip" style="min-width:96px;justify-content:center">{{ t.window }}</span>
              <span style="flex:1">{{ t.task }}</span>
              <span class="status-chip">{{ ttLabel(t.status) }}</span>
            </div>
          </div>
        </template>
        <div data-test="timetable-history" style="margin-top:12px;border-top:1px solid var(--line);padding-top:10px">
          <div class="chan-history-bar">
            <span class="chan-history-label">历史回读</span>
            <input v-model="ttHistoryDate" type="date" class="chan-history-date"
                   data-field="timetable-history-date" aria-label="历史回读日期" />
            <button class="btn btn-sm" :disabled="ttHistoryLoading"
                    data-test="timetable-history-load" @click="loadTimetableHistory">
              {{ ttHistoryLoading ? '读取中…' : '回读该日结果' }}
            </button>
          </div>
          <p class="form-hint" style="margin:6px 0 0">留空＝今日；只读已落盘的盘前/每小时/盘后 JSON。</p>
          <div v-if="ttHistoryError" class="chan-msg chan-msg-error" style="margin-top:8px">{{ ttHistoryError }}</div>
          <template v-if="ttHistory">
            <p class="form-hint" style="margin:8px 0 4px">回读日期：{{ ttHistory.date }}</p>
            <table class="data-table" style="width:100%;font-size:12.5px">
              <thead><tr><th style="width:90px">窗口</th><th style="width:80px">是否有结果</th><th>摘要</th></tr></thead>
              <tbody>
                <tr v-for="sec in [
                  { key: 'premarket', label: '盘前体检', val: ttHistory.premarket },
                  { key: 'hourly', label: '每小时量能/K线', val: ttHistory.hourly },
                  { key: 'postmarket', label: '盘后复盘', val: ttHistory.postmarket },
                ]" :key="sec.key" :data-test="`timetable-history-${sec.key}`">
                  <td>{{ sec.label }}</td>
                  <td>{{ sec.val ? '有' : '无' }}</td>
                  <td>
                    <pre v-if="sec.val"
                         style="margin:0;max-height:140px;overflow:auto;white-space:pre-wrap;font-size:11.5px;color:var(--ink-soft)">{{ JSON.stringify(sec.val, null, 2) }}</pre>
                    <span v-else style="color:var(--ink-soft)">该日未执行或未落盘</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </template>
        </div>
      </div>
    </div>

    <div class="tabs">
      <button v-for="t in TABS" :key="t.key" class="btn btn-sm"
              :class="{ 'btn-primary': tab === t.key }" @click="tab = t.key">{{ t.label }}</button>
    </div>

    <!-- 复盘结果：分节装进平台 frame -->
    <div v-if="tab === 'review'">
      <!-- 后版口径对照（只读）：缓存池候选 vs 后版 liquidity+risk 筛后候选 -->
      <div class="frame" data-test="caliber-compare">
        <div class="frame-head">
          <span class="frame-num">≠</span>
          <span class="frame-title">候选对照（只读，不参与建单）</span>
          <div class="frame-actions">
            <span class="status-chip" v-if="reviewMode" data-test="review-mode">
              {{ reviewMode === 'replay' ? '本次报告：历史回放' : '本次报告：实时盘后' }}
            </span>
            <button class="btn btn-sm" :disabled="caliberLoading" data-test="caliber-reload"
                    @click="loadCaliber()">
              {{ caliberLoading ? '计算中…' : '↻ 重新对照' }}
            </button>
          </div>
        </div>
        <div class="frame-body">
          <div v-if="caliberLoading" class="card empty-state" data-test="caliber-loading">
            对照计算中…（已等待 {{ caliberElapsed }} 秒）
            <span class="form-hint" style="display:block;margin-top:4px">
              当前阶段：{{ caliberStage }}。任务在后台执行，离开本页不会中断；
              再次点击「重新对照」会继续等待同一任务，不会重复计算。
            </span>
          </div>
          <div v-else-if="caliberError" class="card chan-msg chan-msg-error" data-test="caliber-error">
            {{ caliberError }}
            <span style="display:block;margin-top:6px">
              <button class="btn btn-sm" data-test="caliber-retry" @click="loadCaliber()">重试</button>
            </span>
          </div>
          <template v-else-if="caliber">
            <div v-if="caliber.vendor_available === false" class="card chan-msg caliber-warn"
                 data-test="caliber-vendor-unavailable" style="margin-bottom:10px">
              对照组无数据（历史日期取不到当时的选股池快照），本次不做差异对比。
              <span class="form-hint" style="display:block;margin-top:4px">
                {{ caliber.vendor_unavailable_reason || '选股池快照不可用' }}；
                空集不等于无差异，因此不显示差异数结论。
              </span>
            </div>
            <p class="form-hint" style="margin:0 0 8px" data-test="caliber-counts">
              当日买点 {{ caliber.counts.buy ?? 0 }} 只｜缓存池候选
              {{ caliber.counts.cache_candidates ?? 0 }} 只
              <template v-if="caliber.vendor_available !== false">
                ｜对照候选 {{ caliber.counts.vendor_candidates ?? 0 }} 只
                <span v-if="caliber.counts.liquidity_kept != null">
                  （流动性闸后 {{ caliber.counts.liquidity_kept }} 只）</span>
              </template>
              <span v-if="caliberCached" class="form-hint">｜命中缓存</span>
            </p>
            <p class="form-hint" style="margin:0 0 10px;color:var(--orange)">{{ caliber.note }}</p>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
              <div class="card" style="padding:10px">
                <b>缓存池候选（平台主线）</b>
                <p class="form-hint" style="margin:4px 0">
                  三步法闸：威科夫≥2 ＋ 均线≥5 ＋ 利空名单</p>
                <p v-if="!caliber.cache_candidates.length" class="form-hint">当日无候选</p>
                <p v-for="x in caliber.cache_candidates" :key="'cc' + x.code"
                   style="margin:4px 0;font-size:12.5px">
                  {{ x.code }} {{ x.name || '' }}
                  <span class="form-hint">（威科夫 {{ x.wyckoff_score ?? '—' }} / 均线 {{ x.ma_score ?? '—' }}）</span>
                </p>
              </div>
              <div class="card" style="padding:10px">
                <b>对照候选</b>
                <p class="form-hint" style="margin:4px 0">
                  流动性筛选（双轨换手率 / 动态量能 / 20日均额）＋ 风险筛选（妖股 / 暴雷）</p>
                <p v-if="caliber.vendor_available === false" class="form-hint caliber-empty"
                   data-test="caliber-vendor-empty">
                  对照组无数据（历史日期取不到当时的选股池快照），本次不做差异对比</p>
                <p v-else-if="!caliber.vendor_candidates.length" class="form-hint">当日无候选</p>
                <p v-for="x in caliber.vendor_candidates" :key="'vc' + x.code"
                   style="margin:4px 0;font-size:12.5px">
                  {{ x.code }} {{ x.name || '' }}
                  <span v-if="x.track" class="form-hint">｜{{ x.track }}轨</span>
                </p>
              </div>
            </div>
            <p v-if="caliber.diff_available" class="form-hint"
               style="margin:10px 0 0;font-weight:600" data-test="caliber-diff-summary">
              差异：对照可入池但平台未选出 {{ caliber.counts.diff_vendor_only ?? 0 }} 只｜
              平台候选被对照前置闸剔除 {{ caliber.counts.diff_cache_only ?? 0 }} 只｜
              买点票被对照前置闸剔除 {{ caliber.counts.diff_vendor_dropped ?? 0 }} 只
            </p>
            <table v-if="caliber.diff_available && caliber.diff.vendor_only.length" class="data-table"
                   style="width:100%;font-size:12.5px;margin-top:10px">
              <thead><tr>
                <th style="width:180px">差异票（对照可入池 · 平台未选出）</th>
                <th>卡在哪一条</th>
              </tr></thead>
              <tbody>
                <tr v-for="x in caliber.diff.vendor_only" :key="'vo' + x.code">
                  <td>{{ x.code }} {{ x.name || '' }}</td>
                  <td>{{ caliberStageText(x.stage) }}｜{{ x.reason }}</td>
                </tr>
              </tbody>
            </table>
            <table v-if="caliber.diff_available && caliber.diff.vendor_dropped.length" class="data-table"
                   style="width:100%;font-size:12.5px;margin-top:10px">
              <thead><tr>
                <th style="width:180px">差异票（买点成立但被对照前置闸剔除）</th>
                <th>剔除原因</th>
              </tr></thead>
              <tbody>
                <tr v-for="x in caliber.diff.vendor_dropped" :key="'vd' + x.code">
                  <td>{{ x.code }} {{ x.name || '' }}</td>
                  <td>{{ caliberStageText(x.stage) }}｜{{ x.reason }}</td>
                </tr>
              </tbody>
            </table>
          </template>
        </div>
      </div>

      <!-- 三套口径并列：报告核心池 / 报告补充自选池 / 实盘出池（纯展示，不改候选集合） -->
      <div class="frame" data-test="pools-frame">
        <div class="frame-head">
          <span class="frame-num">三池</span>
          <span class="frame-title">出池口径并列（报告口径仅观察 vs 实盘出池参与建单）</span>
          <div class="frame-actions">
            <button class="btn btn-sm" :disabled="poolsLoading" @click="loadPools">
              {{ poolsLoading ? '加载中…' : '↻ 刷新' }}
            </button>
          </div>
        </div>
        <div class="frame-body">
          <ChanPoolsCompare :pools="pools" :loading="poolsLoading" :error="poolsError" />
        </div>
      </div>

      <!-- 盘中 30 分钟信号复核：该日候选池 → 次日 14:30 收线根判定（与实盘同一判据） -->
      <div class="frame" data-test="intraday-review">
        <div class="frame-head">
          <span class="frame-num">30′</span>
          <span class="frame-title">盘中 30 分钟信号复核（次日 14:30 收线根）</span>
          <div class="frame-actions">
            <button class="btn btn-sm" :disabled="intradayLoading" data-test="intraday-reload"
                    @click="loadIntraday">
              {{ intradayLoading ? '判定中…' : '↻ 重新计算' }}
            </button>
          </div>
        </div>
        <div class="frame-body">
          <div v-if="intradayLoading" class="card empty-state">判定中…（无判定记录的标的需按 30 分钟缓存复算，首票约 10~30 秒）</div>
          <div v-else-if="intradayError" class="card chan-msg chan-msg-error">{{ intradayError }}</div>
          <template v-else-if="intraday">
            <div class="intraday-notes">
            <p class="form-hint">
              候选池 {{ intraday.candidates?.length || 0 }} 只（该日买点成立 ＋ 威科夫≥2 ＋ 均线≥5）
              <span v-if="intraday.gate_failed?.length">｜三步法闸未过 {{ intraday.gate_failed.length }} 只</span>
              <span v-if="intraday.trade_date">｜判定日 {{ intraday.trade_date }} 14:30</span>
              <span v-if="intraday.note">｜{{ intraday.note }}</span>
            </p>
            <p v-if="intradayChainText" class="form-hint" data-test="intraday-chain">
              候选来源：{{ intradayChainText }}
            </p>
            <p v-if="(intraday.sequence_errors || []).length"
               class="chan-msg chan-msg-error" data-test="intraday-sequence-errors">
              次日逐根重算失败 {{ intraday.sequence_errors!.length }} 次
              （{{ (intraday.sequence_error_bars || []).join('、') }} 根）：
              {{ intraday.sequence_errors![0].error }}
              <span v-if="intraday.sequence_errors!.length > 1">
                等 {{ intraday.sequence_errors!.length }} 条，详见接口返回
              </span>
              —— 这些根的结果缺失，不代表该根判定不成立
            </p>
            <p class="form-hint" data-test="data-limit">
              数据下限：日线 ≥{{ intraday.data_limit?.daily_min_bars ?? 60 }} 根
              （上市/缓存不足 {{ intraday.data_limit?.daily_min_bars ?? 60 }} 个交易日不判买点）｜
              30 分钟 ≥{{ intraday.data_limit?.min30_min_bars ?? 30 }} 根｜
              当日因日线根数不足被排除：<b data-test="excluded-count">{{ intraday.data_limit?.excluded_count ?? 0 }}</b> 只
              <span v-if="(intraday.daily_stale || []).length" data-test="stale-count">
                ｜当日日线未更新到目标日被排除：<b>{{ intraday.daily_stale!.length }}</b> 只
                （{{ (intraday.daily_stale || []).slice(0, 5).map(x => x.code).join('、') }}{{ intraday.daily_stale!.length > 5 ? ' 等' : '' }}）
              </span>
            </p>
            </div>
            <div v-if="(intraday.data_limit?.excluded || []).length" class="intraday-table-wrap">
            <table class="data-table intraday-table intraday-excluded-table" data-test="excluded-table">
              <colgroup>
                <col style="width:140px"><col style="width:150px"><col style="width:120px">
                <col style="width:120px"><col>
              </colgroup>
              <thead><tr>
                <th>代码</th>
                <th>首根日期</th>
                <th>实际根数</th>
                <th>需要根数</th>
                <th>原因</th>
              </tr></thead>
              <tbody>
                <tr v-for="x in intraday.data_limit!.excluded" :key="'ex-' + x.code" :data-code="x.code">
                  <td>{{ x.code }}</td>
                  <td>{{ x.first_bar || '—' }}</td>
                  <td>{{ x.bars }}</td>
                  <td>{{ x.required }}</td>
                  <td>日线根数不足，不判买点</td>
                </tr>
              </tbody>
            </table>
            </div>
            <div v-if="intraday.rows.length" class="intraday-table-wrap">
            <table class="data-table intraday-table intraday-main-table">
              <colgroup>
                <col style="width:136px"><col style="width:88px"><col style="width:92px">
                <col style="width:66px"><col style="width:84px"><col style="width:112px">
                <col style="width:68px"><col style="width:100px"><col><col style="width:80px">
              </colgroup>
              <thead><tr>
                <th>代码 / 名称</th>
                <th>买点</th>
                <th>威科夫/均线</th>
                <th>底分型</th>
                <th>MACD金叉</th>
                <th>量能影子</th>
                <th>判定</th>
                <th>建单/成交</th>
                <th>卡在哪一条</th>
                <th>来源</th>
              </tr></thead>
              <tbody>
                <tr v-for="r in intraday.rows" :key="r.code" :data-code="r.code">
                  <td>{{ r.code }} {{ r.name || '' }}</td>
                  <td>{{ r.buy_signal || '—' }}</td>
                  <td>{{ r.wyckoff_score ?? '—' }} / {{ r.ma_score ?? '—' }}</td>
                  <td>{{ r.bottom_fractal ? '✓' : '✗' }}</td>
                  <td>{{ r.macd_golden_cross ? '✓' : '✗' }}</td>
                  <td>
                    <span v-if="r.volume_ratio === null || r.volume_ratio === undefined">—</span>
                    <span v-else>{{ r.volume_ratio }}{{ r.volume_pass ? ' 配合' : ' 不配合' }}</span>
                  </td>
                  <td>{{ r.entry_ok ? '触发' : (r.stale ? '缺根' : '未触发') }}</td>
                  <td>
                    <template v-if="r.order">
                      {{ chanOrderStatusLabel(r.order.status) }}<span v-if="r.filled"> · 已成交</span>
                    </template>
                    <span v-else>未建单</span>
                  </td>
                  <td>{{ r.blocked_at || '—' }}</td>
                  <td><span class="status-chip">{{ r.source }}</span></td>
                </tr>
              </tbody>
            </table>
            </div>
            <div v-else class="card empty-state">该日无候选，无需复核</div>
            <div v-if="intraday.rows.length" class="intraday-sequence" data-test="intraday-sequence">
              <p class="form-hint" style="margin:0 0 6px">
                逐 bar 判定序列（次日每根 30 分钟 bar 收盘后判一次；<b>14:30 是最后一个可交易判定点</b>，
                成交窗口 14:30–14:50；15:00 根只留档、不作交易依据；悬停看未触发原因）
              </p>
              <div v-if="!(intraday.bar_closes || []).length" class="card empty-state">
                该日无可用 30 分钟 bar，未生成逐 bar 序列（判定仍以 14:30 收线根为准）
              </div>
              <div v-else class="intraday-table-wrap">
              <table class="data-table intraday-table intraday-seq-table">
                <colgroup>
                  <col style="width:136px">
                  <col v-for="b in (intraday.bar_closes || [])" :key="'cs' + b">
                  <col style="width:110px">
                </colgroup>
                <thead><tr>
                  <th>代码 / 名称</th>
                  <th v-for="b in (intraday.bar_closes || [])" :key="'h' + b"
                      class="it-center" :class="{ 'it-faint': b === '15:00' }">
                    {{ b }}<template v-if="b === '15:00'"><br />（不可交易）</template>
                  </th>
                  <th>首个成立 bar</th>
                </tr></thead>
                <tbody>
                  <tr v-for="r in intraday.rows" :key="'seq-' + r.code" :data-code="r.code">
                    <td>{{ r.code }} {{ r.name || '' }}</td>
                    <td v-for="cell in (r.sequence || [])" :key="'c' + r.code + cell.bar"
                        class="it-center it-cell"
                        :title="cell.reason || '触发（判据成立）'"
                        :style="{ color: cell.entry_ok ? 'var(--green)' : 'var(--red)',
                                  opacity: cell.tradable ? 1 : 0.45 }">
                      {{ cell.entry_ok ? '✓' : (cell.stale ? '∅' : '✗') }}
                    </td>
                    <td>{{ r.first_signal_bar || '—' }}</td>
                  </tr>
                </tbody>
              </table>
              </div>
            </div>
          </template>
        </div>
      </div>

      <div v-if="loading" class="card empty-state">加载中…</div>
      <div v-else-if="!reviewSections.length && !acctHoldings?.is_current"
           class="card empty-state">该日暂无归档报告，可点上方「重算该日」生成</div>
      <template v-else>
        <div v-if="reviewMeta.length" class="card chan-meta-row">
          <span v-for="(m, i) in reviewMeta" :key="i" class="status-chip">{{ m }}</span>
        </div>
        <div ref="mdBodyRef" class="review-body">
          <div v-for="s in reviewSections" :key="s.num" class="frame">
            <div class="frame-head">
              <span class="frame-num">{{ s.num }}</span>
              <span class="frame-title">{{ s.title }}</span>
              <span v-if="isHoldingsSection(s) && !acctHoldings?.is_current"
                    class="status-chip" data-test="acct-archive-badge">归档快照，非当前账户</span>
            </div>
            <div class="frame-body">
              <!-- 第七节：当日（或最近交易日）用当前接入账户的实时持仓，历史日期保留归档 markdown -->
              <ChanAccountHoldingsPanel
                v-if="isHoldingsSection(s) && acctHoldings?.is_current"
                :data="acctHoldings" :loading="acctLoading" :error="acctError"
                :busy-code="acctBusyCode"
                @refresh="loadAccountHoldings(true)" @authorize="submitScope" />
              <article v-else class="guide-md guide-md-embed" v-html="s.html" />
            </div>
          </div>
          <!-- 当日无归档报告（或报告未含第七节）时仍展示当前账户持仓 -->
          <div v-if="acctHoldings?.is_current && !hasHoldingsSection" class="frame"
               data-test="acct-standalone">
            <div class="frame-head">
              <span class="frame-num">07</span>
              <span class="frame-title">持仓信号监控（当前接入账户实时持仓）</span>
            </div>
            <div class="frame-body">
              <ChanAccountHoldingsPanel
                :data="acctHoldings" :loading="acctLoading" :error="acctError"
                :busy-code="acctBusyCode"
                @refresh="loadAccountHoldings(true)" @authorize="submitScope" />
            </div>
          </div>
        </div>
      </template>
      <!-- 独立线持仓市值曲线（历史仓位复现小图） -->
      <div v-if="curveRows.length" class="frame" style="margin-top:12px">
        <div class="frame-head">
          <span class="frame-num">▚</span>
          <span class="frame-title">独立线持仓市值曲线（近 {{ curveRows.length }} 个成交日，净持仓 × 当日收盘）</span>
        </div>
        <div class="frame-body">
          <div ref="curveRef" style="height:260px" />
          <p class="form-hint">数据来自独立线已成交命令单的逐日净持仓聚合（不含主链持仓）；
            点击报告表格行可跳信号明细；信号明细行内「图」查看单票缠论结构。</p>
        </div>
      </div>
    </div>

    <!-- 信号明细 -->
    <div v-else-if="tab === 'signals'">
      <div v-if="loading" class="card" style="padding:12px;margin-bottom:12px;color:var(--ink-soft)">
        正在按缠论判据计算全缓存标的（首次约 30 秒，之后命中缓存秒开）…
        <span v-if="signalsSlow"> 仍在计算（全市场复算，请稍候）…</span>
      </div>
      <div v-else-if="signalCacheHit" class="form-hint" style="margin-bottom:8px">
        本次命中信号缓存（同一日期/标的/数据指纹，30 分钟内复用）
      </div>
      <TableToolbar :filters="filterSpecs" :keyword="{ label: '代码/名称' }"
        :search-text="searchText" :filter-state="filterState"
        :displayed-count="displayedCount" :total-count="totalCount"
        @update:search-text="v => searchText = v"
        @update:filter-state="v => filterState = v" @reset="reset" />
      <div class="card table-wrap">
        <table>
          <thead><tr>
            <th v-for="c in columns" :key="c.key" @click="toggleSort(c.key)"
                :class="{ 't-right': ['close', 'ma_score', 'volume', 'limit_up_count_20',
                  'amplitude_20_pct', 'chg_60_pct', 'ma20_bias_pct'].includes(c.key) }">{{ c.label }}</th>
            <th style="width:70px">结构图</th>
            <th style="width:76px">实盘建单</th>
          </tr></thead>
          <tbody>
            <tr v-for="r in pagedRows" :key="r.code">
              <td class="num t-left">{{ r.code }}</td>
              <td>{{ r.name }}</td>
              <td class="num t-left">{{ r.date }}</td>
              <td class="num t-right">{{ r.close }}</td>
              <td><span class="badge" :class="buyBadge(r)" :title="r.buy_reason || ''">{{ r.buy_signal || r.buy_action || '观望' }}</span></td>
              <td><span class="badge" :class="wyckoffBadge(r)" :title="wyckoffTip(r)">{{ r.wyckoff_score }}/4</span></td>
              <td class="num t-right">{{ r.ma_score ?? '—' }}</td>
              <td>{{ r.ma_level || '—' }}</td>
              <td class="num t-right">{{ r.limit_up_count_20 ?? '—' }}</td>
              <td class="num t-right">{{ fmtPct(r.amplitude_20_pct) }}</td>
              <td class="num t-right">{{ fmtPct(r.chg_60_pct) }}</td>
              <td class="num t-right">{{ fmtPct(r.ma20_bias_pct) }}</td>
              <td>
                <span v-if="r.demon_flags?.length" class="badge badge-red"
                      :title="`命中妖股判据：${r.demon_flags.join('；')}（不复权口径）`">
                  {{ r.demon_flags.join(' / ') }}
                </span>
                <span v-else class="form-hint">—</span>
              </td>
              <td class="num t-right">{{ fmtVolume(r.volume) }}</td>
              <td><button class="btn btn-sm" @click="openChart(r.code)">图</button></td>
              <td><button class="btn btn-sm" data-test="chan-to-live"
                          @click="toChanLive(r)">建单</button></td>
            </tr>
            <tr v-if="!pagedRows.length"><td colspan="16" class="empty-state">该日无信号</td></tr>
          </tbody>
        </table>
      </div>
      <TablePager :page="page" :page-size="pageSize" :total-pages="totalPages"
        :displayed-count="displayedCount" :total-count="totalCount"
        @update:page="setPage" @update:page-size="setPageSize" />
    </div>

    <!-- 策略回测 -->
    <div v-else>
      <div class="frame">
        <div class="frame-head"><span class="frame-num">03</span><span class="frame-title">运行独立回测</span></div>
        <div class="frame-body">
          <div class="field-grid">
            <div class="field-row"><FieldLabel text="起始日期" />
              <input type="date" v-model="btStart" /></div>
            <div class="field-row"><FieldLabel text="结束日期" />
              <input type="date" v-model="btEnd" /></div>
            <div class="field-row field-span-2"><FieldLabel text="名称（可选）" />
              <input v-model="btName" placeholder="默认：缠论v1.2回测" /></div>
          </div>
          <p class="form-hint">纪律判据来自缠论纪律规则（组合级、按所选日期截断：三步法闸/档位仓位/大盘总仓/频率闸/熔断，
            历史仓位复现）。区间外的历史缓存只作判据预热，任意区间长度均可回测；
            0 成交＝三步法闸全拦（闸门计数见报告），属「宁缺毋滥」的正常结论。默认使用全部缓存标的。</p>
          <button class="btn btn-primary btn-sm" :disabled="btBusy" @click="startBacktest">
            {{ btBusy ? '运行中…' : '运行回测' }}
          </button>
        </div>
      </div>
      <div class="card table-wrap">
        <table>
          <thead><tr><th>ID</th><th>名称</th><th>区间</th><th>状态</th><th>标的数</th><th>覆盖起点</th><th>报告</th><th>详情</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="r in runs" :key="r.id">
              <td class="num">{{ r.id }}</td><td>{{ r.name }}</td>
              <td class="num">{{ r.start_date }} ~ {{ r.end_date }}</td>
              <td><span class="badge" :class="runBadge(r.status)">{{ runStatusLabel(r.status) }}</span></td>
              <td class="num">{{ r.n_symbols ?? '—' }}</td>
              <td class="num">{{ r.coverage_from || '—' }}</td>
              <td><button v-if="r.status === 'completed'" class="btn btn-sm"
                          @click="toggleReport(r.id)">{{ reportRunId === r.id ? '收起报告' : '查看报告' }}</button>
                  <span v-else>—</span></td>
              <td><button v-if="r.status === 'completed'" class="btn btn-sm"
                          data-test="chan-backtest-detail-open"
                          @click="toggleRunDetail(r.id)">{{ detailRunId === r.id ? '收起详情' : '查看详情' }}</button>
                  <span v-else>—</span></td>
              <td><button class="btn btn-sm" data-test="chan-backtest-delete"
                          :disabled="r.status === 'running' || runBusyId === r.id"
                          @click="removeRun(r)">{{ runBusyId === r.id ? '删除中…' : '删除' }}</button></td>
            </tr>
            <tr v-if="!runs.length"><td colspan="9" class="empty-state">暂无回测记录</td></tr>
          </tbody>
        </table>
      </div>
      <!-- 回测详情（结构化 detail：口径指标/成交/告警；与 HTML 报告同源） -->
      <div v-if="detailRunId" class="card" style="padding:12px;margin-top:12px" data-test="chan-backtest-detail">
        <div class="form-line" style="display:flex;justify-content:space-between;align-items:center">
          <b>回测详情 #{{ detailRunId }}</b>
          <button class="btn btn-sm" @click="toggleRunDetail(detailRunId)">收起</button>
        </div>
        <div v-if="detailLoading" class="empty-state">加载中…</div>
        <div v-else-if="detailError" class="chan-msg chan-msg-error">{{ detailError }}</div>
        <template v-else-if="backtestDetail">
          <div class="frozen-grid" style="margin-top:10px">
            <div class="frozen-item"><span class="frozen-label">总收益（净值曲线口径）</span>
              <span class="num frozen-value">{{ detailPct('total_return') }}</span></div>
            <div class="frozen-item"><span class="frozen-label">年化收益</span>
              <span class="num frozen-value">{{ detailPct('annual_return') }}</span></div>
            <div class="frozen-item"><span class="frozen-label">最大回撤</span>
              <span class="num frozen-value">{{ detailPct('max_drawdown') }}</span></div>
            <div class="frozen-item"><span class="frozen-label">夏普比率</span>
              <span class="num frozen-value">{{ detailNum('sharpe_ratio') }}</span></div>
            <div class="frozen-item"><span class="frozen-label">胜率（v1.2 交易层）</span>
              <span class="num frozen-value">{{ detailNum('win_rate', 1) }}%</span></div>
            <div class="frozen-item"><span class="frozen-label">盈亏比</span>
              <span class="num frozen-value">{{ detailNum('profit_factor') }}</span></div>
            <div class="frozen-item"><span class="frozen-label">成交笔数</span>
              <span class="num frozen-value">{{ detailEval('total_trades') ?? 0 }}</span></div>
            <div class="frozen-item"><span class="frozen-label">平均持仓天数</span>
              <span class="num frozen-value">{{ detailNum('avg_holding_days', 1) }}</span></div>
          </div>
          <div v-if="detailWarnings.length" class="card" style="padding:10px 12px;margin-top:10px;color:var(--ink-soft)">
            <div v-for="w in detailWarnings" :key="w" style="font-size:12.5px">· {{ w }}</div>
          </div>
          <div class="table-wrap" style="margin-top:10px;max-height:320px;overflow:auto">
            <table style="font-size:12.5px">
              <thead><tr><th>代码</th><th>名称</th><th>卖出日</th><th>价格</th><th>收益%</th><th>买点</th></tr></thead>
              <tbody>
                <tr v-for="(t, i) in detailTrades" :key="`${t.stock_code}-${t.bar_time}-${i}`">
                  <td class="num">{{ t.stock_code }}</td>
                  <td>{{ t.stock_name || '—' }}</td>
                  <td class="num">{{ t.bar_time || '—' }}</td>
                  <td class="num">{{ t.price ?? '—' }}</td>
                  <td class="num">{{ t.pnl_pct ?? '—' }}</td>
                  <td>{{ t.signal_name || '—' }}</td>
                </tr>
                <tr v-if="!detailTrades.length"><td colspan="6" class="empty-state">该次回测无成交</td></tr>
              </tbody>
            </table>
          </div>
          <p class="form-hint">成交列表最多展示前 200 笔；完整明细与图表见上方 HTML 报告。</p>
        </template>
      </div>
      <!-- 报告内嵌展示（同平台回测页范式，不弹新窗口） -->
      <div v-if="reportRunId" class="card" style="padding:8px;margin-top:12px">
        <iframe :src="getChanBacktestReportUrl(reportRunId)"
                style="width:100%;height:820px;border:1px solid var(--line);border-radius:var(--radius);background:var(--card-bg)"
                :title="`缠论回测报告 #${reportRunId}`" />
      </div>
      <div class="frame" style="margin-top:16px">
        <div class="frame-head">
          <span class="frame-num">04</span>
          <span class="frame-title">纪律冻结参数（只读）</span>
          <div class="frame-actions">
            <span class="badge" :class="discipline?.sync_ok ? 'badge-green' : 'badge-red'">
              {{ discipline?.sync_ok ? '同步一致' : '存在漂移' }}
            </span>
          </div>
        </div>
        <div class="frame-body">
          <div v-if="!discipline" class="empty-state">加载中…</div>
          <div v-else class="frozen-grid">
            <div class="frozen-item">
              <span class="frozen-label">纪律版本</span>
              <span class="num frozen-value">v{{ discipline.version }}</span>
            </div>
            <div class="frozen-item">
              <span class="frozen-label">单笔风险上限（风险%）</span>
              <span class="num frozen-value">{{ (discipline.risk_per_trade * 100).toFixed(2) }}%</span>
            </div>
            <div v-for="(v, k) in (discipline.frozen.position_cap as Record<string, number>) || {}"
                 :key="k" class="frozen-item">
              <span class="frozen-label">总仓上限（{{ k }}）</span>
              <span class="num frozen-value">{{ (Number(v) * 100).toFixed(0) }}%</span>
            </div>
          </div>
          <div v-if="discipline?.warnings?.length" class="card" style="padding:10px 12px;color:var(--warn);margin-top:10px">
            <div v-for="w in discipline.warnings" :key="w">{{ w }}</div>
          </div>
          <p class="form-hint">纪律数值以缠论纪律规则副本为准（冻结版本 v1.2），
            平台侧不设可改入口；「同步一致」＝副本与配置镜像逐项相等（漂移时校验会报错）。</p>
        </div>
      </div>
    </div>

    <!-- 单票缠论结构图（任意 Tab 共用：信号明细行 / 复盘第二节表格行「图」）。
         必须是覆盖层：此前放在 tabs 之后的内容流里，点「图」后面板出现在整页最底部、
         视口外，看起来像「点了没反应」。改为固定浮层后点击即可见，无需滚动。 -->
    <div v-if="chartCode" class="modal-overlay chan-chart-overlay"
         role="dialog" aria-modal="true" :aria-label="`缠论结构图 ${chartCode}`"
         @click.self="closeChart">
      <div class="modal-content chan-chart-modal" data-test="chan-chart">
        <div class="chan-chart-head">
          <b>缠论结构图 · {{ chartCode }}（截至 {{ selectedDate }}）</b>
          <button class="btn btn-sm" data-test="chan-chart-close" @click="closeChart">关闭（Esc）</button>
        </div>
        <div class="chan-chart-body">
          <iframe ref="chartFrameRef" :src="`/api/chan/chart?code=${chartCode}&date=${selectedDate}`"
                  :title="`缠论结构图 ${chartCode}`" @load="applyChartFrameTheme" />
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 与平台 Selection.vue 的多 Tab 范式一致：.tabs + .btn.btn-sm + btn-primary */
.tabs { display:flex; gap:8px; margin-bottom:12px; flex-wrap:wrap; }
.field-select { padding:4px 10px; border:1px solid var(--line); border-radius:var(--radius);
  background:var(--card-bg); color:var(--ink); font-size:12px; }
.chan-msg { padding:10px 12px; margin-bottom:12px; font-size:12.5px; border-radius:var(--radius); }
.chan-msg-error { color:var(--red); background:var(--red-wash); border:1px solid var(--red); }
.chan-msg-ok { color:var(--ink); background:var(--green-wash); border:1px solid var(--green); }
.chan-meta-row { display:flex; flex-wrap:wrap; gap:8px; padding:10px 12px; margin-bottom:12px; }
.chan-link-row { cursor:pointer; }
.chan-link-row:hover td { background:var(--hover-bg); }
.review-body .frame-head { padding:8px 16px; }
.flow-steps { display:grid; gap:10px; }
.flow-step { display:flex; gap:12px; align-items:flex-start; padding:12px 14px; }
.flow-step-num { font-family:var(--font-serif); color:var(--red); font-size:15px;
  font-variant-numeric:tabular-nums; line-height:1.4; }
.flow-step-title { font-size:14px; font-weight:700; color:var(--ink); margin-bottom:4px; }
.flow-step-desc { font-size:12.5px; color:var(--ink-soft); line-height:1.7; }
.frozen-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(200px, 1fr)); gap:10px; }
.frozen-item { display:flex; flex-direction:column; gap:4px; padding:10px 12px;
  border:1px solid var(--line); border-radius:var(--radius); background:var(--hover-bg); }
.frozen-label { font-size:11.5px; color:var(--ink-soft); }
.frozen-value { font-size:15px; font-weight:700; color:var(--ink); font-variant-numeric:tabular-nums; }
/* .form-hint 不在此处覆盖字号：平台统一 11px（style.css），缠论页跟随平台规范，
   避免同一提示样式在不同页面出现 11/12px 两套。 */
/* 候选对照：对照组无数据是「不能下结论」的告警，不是普通说明文字 */
.caliber-warn { border:1px solid var(--amber); background:var(--warn-wash); color:var(--ink); font-weight:600; }
.caliber-warn .form-hint { color:var(--ink-soft); font-weight:400; }
.caliber-empty { color:var(--warn); font-weight:600; }
/* 历史回读：与上方「查询日期」同一排布（标题 + 控件 + 右侧按钮），提示语另起一行。
   日期用原生 type=date（自带日历选择器），不套 .field-select——那条规则带
   appearance:none，会把日历按钮一并抹掉，只剩一个看不出能点的空框。 */
.chan-history-bar { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.chan-history-label { font-size:13px; font-weight:600; color:var(--ink); }
.chan-history-date {
  height:26px; min-width:170px; padding:0 8px; box-sizing:border-box;
  border:1px solid var(--line); border-radius:var(--radius);
  background:var(--card-bg); color:var(--ink); font-size:12px;
}
.chan-history-date:hover { border-color:var(--line-strong); }
.chan-history-date:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 2px var(--accent-light); }
/* 单票结构图浮层：固定覆盖当前视图，不受页面滚动位置影响 */
.chan-chart-overlay { z-index:120; padding:12px; }
.chan-chart-modal {
  width:min(1180px, 96vw); max-width:96vw; height:calc(100vh - 24px); max-height:calc(100vh - 24px);
  padding:12px; display:flex; flex-direction:column; overflow:hidden;
}
.chan-chart-head {
  display:flex; align-items:center; justify-content:space-between; gap:12px;
  margin-bottom:8px; flex:0 0 auto; font-size:13px;
}
.chan-chart-body { flex:1 1 auto; min-height:0; }
.chan-chart-body iframe {
  display:block; width:100%; height:100%;
  border:1px solid var(--line); border-radius:var(--radius); background:var(--card-bg);
}
/* 盘中 30 分钟复核：固定列宽 + 容器横向滚动。原实现把宽度写在 <th> 上且
   「来源」仅 60px，长文本列会把窄列挤到竖排；改为 colgroup 定宽、表格定版，
   窄列不参与压缩，超宽时整表滚动而不是破坏行列对齐。 */
.intraday-notes { display:grid; gap:6px; margin-bottom:12px; }
.intraday-notes p { margin:0; line-height:1.65; }
.intraday-table-wrap { overflow-x:auto; margin-bottom:12px; }
.intraday-table { width:100%; table-layout:fixed; border-collapse:collapse; font-size:12.5px; }
.intraday-table th, .intraday-table td {
  padding:8px 10px; vertical-align:middle; overflow-wrap:anywhere;
}
.intraday-table th { text-align:left; white-space:nowrap; }
.intraday-main-table { min-width:1060px; }
.intraday-excluded-table { min-width:640px; margin-bottom:0; font-size:12px; }
.intraday-seq-table { min-width:860px; font-size:12px; }
.intraday-sequence { margin-top:12px; }
.intraday-table .status-chip { white-space:nowrap; }
.intraday-table .it-center { text-align:center; }
.intraday-table .it-cell { font-weight:600; font-variant-numeric:tabular-nums; }
.intraday-table .it-faint { color:var(--ink-faint); }
@media (max-width:720px) {
  .chan-chart-overlay { padding:0; }
  .chan-chart-modal {
    width:100vw; max-width:100vw; height:100vh; max-height:100vh; border-radius:0; padding:8px;
  }
  .chan-chart-head { font-size:12px; }
}
</style>

<!-- 复盘报告正文：与平台「使用说明」页的 .guide-md 逐条一致（分节内嵌紧凑版）。
     必须非 scoped，否则 v-html 生成的节点不会带上本组件的 data-v 属性，样式不生效。 -->
<style>
.guide-md {
  background: var(--card-bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow-card);
  padding: 28px 32px 40px;
  color: var(--ink);
  font-size: 14.5px;
  line-height: 1.75;
  overflow-wrap: break-word;
  word-break: break-word;
}
.guide-md-embed { border: 0; box-shadow: none; padding: 0; background: transparent; }
.guide-md > :first-child { margin-top: 0; }
.guide-md h1, .guide-md h2, .guide-md h3, .guide-md h4, .guide-md h5, .guide-md h6 {
  color: var(--ink); font-weight: 700; line-height: 1.35; scroll-margin-top: 16px;
}
.guide-md h1 {
  font-family: var(--font-serif); font-size: 27px; letter-spacing: .01em;
  margin: 0 0 18px; padding-bottom: 12px; border-bottom: 2px solid var(--line-strong);
}
.guide-md h2 {
  font-family: var(--font-serif); font-size: 21px; margin: 34px 0 14px;
  padding-left: 10px; border-left: 3px solid var(--red);
}
.guide-md h3 { font-size: 16.5px; margin: 24px 0 10px; color: var(--ink); }
.guide-md h4 { font-size: 15px; margin: 18px 0 8px; color: var(--ink-soft); }
.guide-md h5, .guide-md h6 { font-size: 14px; margin: 16px 0 8px; color: var(--ink-soft); }
.guide-md p { margin: 10px 0; }
.guide-md strong { font-weight: 700; color: var(--ink); }
.guide-md ul, .guide-md ol { margin: 10px 0; padding-left: 24px; }
.guide-md li { margin: 4px 0; }
.guide-md li > ul, .guide-md li > ol { margin: 4px 0; }
.guide-md hr { border: 0; border-top: 1px solid var(--line); margin: 26px 0; }
.guide-md a { color: var(--link); text-decoration: underline; text-underline-offset: 3px; }
.guide-md a:hover { color: var(--link-hover); }
.guide-md blockquote {
  margin: 14px 0; padding: 10px 14px; border-left: 3px solid var(--accent);
  background: var(--accent-light); color: var(--ink-soft);
}
.guide-md blockquote p { margin: 4px 0; }
.guide-md code {
  font-family: var(--font-mono); font-size: 12.5px; padding: 1px 5px;
  border-radius: var(--radius); background: var(--hover-bg); border: 1px solid var(--line);
  overflow-wrap: anywhere;
}
.guide-md pre {
  margin: 12px 0; padding: 14px 16px; overflow-x: auto;
  background: var(--bg); border: 1px solid var(--line); border-radius: var(--radius); line-height: 1.6;
}
.guide-md pre code {
  padding: 0; border: 0; background: transparent; font-size: 12.5px;
  white-space: pre; overflow-wrap: normal;
}
.guide-md .md-table-wrap {
  margin: 14px 0; overflow-x: auto; border: 1px solid var(--line); border-radius: var(--radius);
}
/* 长表格折叠容器（复盘报告 ≥10 行默认收起） */
.md-table-fold {
  margin: 14px 0; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--card-bg); overflow: hidden;
}
.md-table-fold > summary {
  display: flex; align-items: center; gap: 8px; padding: 8px 12px; cursor: pointer;
  font-size: 12.5px; color: var(--ink-soft); background: var(--hover-bg);
  user-select: none; list-style: none;
}
.md-table-fold > summary::-webkit-details-marker { display: none; }
.md-table-fold > summary::before {
  content: '▸'; color: var(--ink-faint); transition: transform .15s ease; flex: 0 0 auto;
}
.md-table-fold[open] > summary::before { transform: rotate(90deg); }
.md-table-fold > summary:hover { color: var(--ink); }
.md-fold-title { color: var(--ink); font-weight: 600; }
.md-fold-hint {
  margin-left: auto; font-size: 11px; color: var(--ink-faint);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 62%;
}
.md-table-fold .md-table-wrap {
  margin: 0; border: 0; border-radius: 0; max-height: 420px; overflow-y: auto;
}
/* 吸顶表头（威科夫评分 / 均线评分 / 单项达标观察等长表，口径统一）：
   1) 必须实底——.guide-md th 的 --hover-bg 是半透明，滚动中的正文行会从表头背后透上来，
      看起来像表头被正文压掉一半；
   2) 层级必须高于内容行——正文行不定位，sticky 表头给 z-index 才稳定压在内容之上；
   3) border-collapse 下 sticky 单元格的 border 会随内容一起滚走（露缝/重影），
      改用内阴影补一条细分隔线，底边 border 透明避免双线。 */
.review-body .guide-md .md-table-wrap table thead th {
  position: sticky; top: 0; z-index: 3;
  background-color: var(--card-bg);
  background-image: linear-gradient(var(--hover-bg), var(--hover-bg));
  border-bottom-color: transparent;
  box-shadow: inset 0 -1px 0 var(--line);
}
.guide-md table { width: 100%; min-width: 560px; border-collapse: collapse; font-size: 13px; }
.guide-md th, .guide-md td {
  padding: 8px 12px; border-bottom: 1px solid var(--line); border-right: 1px solid var(--line);
  text-align: left; vertical-align: top; white-space: nowrap;
}
.guide-md th:last-child, .guide-md td:last-child { border-right: 0; }
.guide-md tr:last-child td { border-bottom: 0; }
.guide-md th { background: var(--hover-bg); font-weight: 700; white-space: nowrap; }
.guide-md img { max-width: 100%; height: auto; }

/* ===== 铁律细项：精选摘要 + 默认折叠 + 展开四列对齐 ===== */
.md-subcheck-fold {
  margin: 10px 0; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--card-bg); overflow: hidden;
}
.md-subcheck-fold > summary {
  display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap;
  padding: 8px 12px; cursor: pointer; list-style: none;
  font-size: 12.5px; line-height: 1.55; background: var(--hover-bg);
}
.md-subcheck-fold > summary::-webkit-details-marker { display: none; }
.md-subcheck-fold > summary::before {
  content: '▸'; color: var(--ink-faint); flex: 0 0 auto; transition: transform .15s ease;
}
.md-subcheck-fold[open] > summary::before { transform: rotate(90deg); }
.md-subcheck-title { color: var(--ink); font-weight: 600; }
.md-subcheck-count {
  color: var(--ink-soft); font-size: 11.5px; white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.md-subcheck-detail {
  color: var(--ink-faint); font-size: 11.5px; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.md-subcheck-fold--fail > summary .md-subcheck-count,
.md-subcheck-fold--fail > summary .md-subcheck-detail { color: var(--red); }
.md-subcheck-fold--warn > summary .md-subcheck-detail { color: var(--orange); }
.md-subcheck-wrap {
  margin: 0; border: 0; border-top: 1px solid var(--line); border-radius: 0;
  overflow-x: auto;
}
.md-subcheck-table { min-width: 620px; }
.md-subcheck-table td.md-subcheck-label-cell,
.md-subcheck-table td.md-subcheck-detail-cell { white-space: normal; }
.md-subcheck-table td:first-child,
.md-subcheck-table td.md-subcheck-status-cell { white-space: nowrap; font-variant-numeric: tabular-nums; }

/* ===== 报告关键信息强调 =====
   正文由后端 markdown 生成（标签不可改），语义 class 由 decorateMarkdown 里的
   emphasizeKeyInfo 按文本特征打上；颜色全部取主题变量，亮/暗成对生效。 */
.guide-md .md-central {
  display: inline-block; padding: 0 5px; border-radius: 3px;
  background: var(--bg-soft); border: 1px solid var(--line);
  color: var(--ink); font-weight: 700; font-variant-numeric: tabular-nums;
}
.guide-md .md-central b { font-weight: 800; font-variant-numeric: tabular-nums; }
/* 现价相对中枢三态：震荡=金 / 破位=红 / 走强=绿（沿用平台 badge 的语义色，非涨跌色） */
.guide-md .md-pos {
  display: inline-block; padding: 0 7px; border-radius: 999px;
  border: 1px solid currentColor; font-size: .92em; font-weight: 700; line-height: 1.55;
}
.guide-md .md-pos--in { color: var(--orange); background: var(--warn-wash); }
.guide-md .md-pos--below { color: var(--red); background: var(--red-wash); }
.guide-md .md-pos--above { color: var(--green); background: var(--green-wash); }

/* 大盘风控底线表：触发点位是决策阈值，最重一档；行首色条标防线档位 */
.guide-md .md-table--risk td { font-variant-numeric: tabular-nums; }
.guide-md .md-table--risk .md-threshold {
  display: inline-block; padding: 0 5px; border-radius: 3px;
  font-size: 1.05em; font-weight: 800; font-variant-numeric: tabular-nums;
}
.guide-md tr.md-lvl--upper .md-threshold { color: var(--orange); background: var(--warn-wash); }
.guide-md tr.md-lvl--lower .md-threshold { color: var(--red); background: var(--red-wash); }
.guide-md tr.md-lvl--ma .md-threshold { color: var(--red); background: var(--red-wash); }
.guide-md tr.md-lvl--upper td:first-child { box-shadow: inset 3px 0 0 var(--orange); }
.guide-md tr.md-lvl--lower td:first-child { box-shadow: inset 3px 0 0 var(--red); }
/* 20 日线（上证生命线）是最后一道防线：色条加宽一档，与「降仓」区分 */
.guide-md tr.md-lvl--ma td:first-child { box-shadow: inset 4px 0 0 var(--red); }

/* 铁律检查 / 当日流程核对四态：违反最重，无法判定次之，不适用最轻 */
.guide-md .md-st {
  display: inline-block; padding: 0 8px; border-radius: 999px;
  border: 1px solid currentColor; font-size: .92em; font-weight: 700; white-space: nowrap;
}
.guide-md .md-st--pass { color: var(--green); background: var(--green-wash); }
.guide-md .md-st--fail { color: var(--red); background: var(--red-wash); font-weight: 800; }
.guide-md .md-st--unknown { color: var(--orange); background: var(--warn-wash); }
.guide-md .md-st--na { color: var(--ink-soft); background: transparent; border-style: dashed; }

/* 关键位参考条（防线名 + 点位）与「无法判定」提示条 */
.guide-md blockquote.md-keylevels { color: var(--ink); font-variant-numeric: tabular-nums; }
.guide-md blockquote.md-keylevels .md-level-label { font-weight: 700; }
.guide-md blockquote.md-keylevels .md-level-label--lower { color: var(--red); }
.guide-md blockquote.md-keylevels .md-level-label--upper { color: var(--green); }
.guide-md blockquote.md-keylevels .md-level-num { font-weight: 800; color: var(--ink); }
.guide-md blockquote.md-unknown-note {
  border-left-color: var(--amber); background: var(--warn-wash); color: var(--ink);
}
@media (max-width: 760px) {
  .guide-md { padding: 18px 14px 28px; font-size: 14px; }
  .guide-md h1 { font-size: 22px; }
  .guide-md h2 { font-size: 18px; }
}
</style>
