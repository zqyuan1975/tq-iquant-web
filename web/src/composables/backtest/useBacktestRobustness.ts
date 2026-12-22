import { ref, shallowRef, computed, nextTick, watch, type Ref } from 'vue'
import * as echarts from 'echarts'
import { BENCHMARKS } from '../../utils/benchmarks'
import { recomputePersistenceAnalysis, getBacktestDetail, type BacktestDetailItem, type BacktestRecordItem, type BacktestRobustnessItem } from '../../api'

export function useBacktestRobustness(deps: { acceptanceProfile: Ref<any>; cssVar: (name: string) => string; currentRecord: Ref<BacktestRecordItem | null>; detail: Ref<BacktestDetailItem | null>; errMsg: (e: any) => string; pctSigned: (v: number | null | undefined, digits?: number) => string }) {

  const { acceptanceProfile, cssVar, currentRecord, detail, errMsg, pctSigned } = deps

// ===== 稳健性检验（年度/3年滚动/集中度/样本内外对比）=====
const rbCollapsed = ref(true)
const robustness = computed<BacktestRobustnessItem | null>(() => detail.value?.robustness ?? null)
const rbStatus = computed(() => robustness.value?.status ?? null)
const rbData = computed(() => {
  const item = robustness.value
  if (!item || item.status !== 'completed' || !item.data) return null
  return item.data
})
const robustnessSectionEl = ref<HTMLDivElement | null>(null)
const rbRecomputing = ref(false)
const rbRecomputeMsg = ref('')
const rbRecomputeWarn = ref(false)
const rbRecomputeMsgClass = computed(() => (rbRecomputeWarn.value ? 'ca-msg ca-warn' : 'ca-msg'))

// ===== 持续性检验（阿尔法衰减 vs 风格钟摆）=====
// 计算时机与稳健性检验一致：回测完成即自动计算（结果随详情/报告一起出），
// 「重新计算」按钮保留用于换判定基准或事后补算。
const persistence = computed(() => detail.value?.persistence ?? null)
const pStatus = computed(() => persistence.value?.status ?? null)
const pData = computed(() => {
  // 重算失败时后端保留上次成功 payload（status=failed + data 仍在），
  // 因此这里不按 status 过滤，改为「有 data 就展示」，失败提示在模板内单独渲染。
  const item = persistence.value
  if (!item || !item.data) return null
  return item.data
})
// running：回测完成后的自动计算正在进行（或另一端刚点了重算）
const pRunning = computed(() => pStatus.value === 'running')
const pBusy = computed(() => pRecomputing.value || (pRunning.value && !pRefreshGaveUp.value))
// 老 payload 可能没有 benchmarks 字段（该字段是后续版本才加入 payload 的），
// 这里必须双重可选链，否则渲染期直接 TypeError 导致整块白屏。
const pMainBench = computed(() => pData.value?.benchmarks?.find(b => b.is_main) ?? null)
// 老 payload 的 name 可能存的是代码本身（如 000016.SH），前端按同一份基准字典兜底，
// 避免「上证50」在判定基准下拉与超额收益表头显示成 000016.SH。
function pBenchName(code: string, name?: string): string {
  if (name && name !== code) return name
  return BENCHMARKS.find(b => b.code === code)?.name || name || code
}
const pExcessNote = computed(() => {
  const d = pData.value
  const main = pMainBench.value
  if (!d || !main) return ''
  const full = (d.years ?? []).filter(y => (
    y.is_calendar_year_complete !== undefined || y.has_enough_sample !== undefined
      ? y.is_calendar_year_complete === true && y.has_enough_sample === true
      : !y.is_partial
  ))
  if (full.length < 2) return '完整自然年且样本量足够的年度不足 2 年；YTD/非完整年仅展示，不参与趋势判定'
  // 判定窗口与后端 decide_verdict 同源；这里只呈现描述性数值，不附加因果结论。
  const winYears = d.verdict?.window_years?.length
    ? d.verdict.window_years
    : full.slice(-2).map(y => y.year)
  const first = full.find(y => y.year === winYears[0])
  const last = full.find(y => y.year === winYears[winYears.length - 1])
  if (!first || !last) return '判定窗口年份缺失，无法对比超额趋势'
  const code = main.code
  const eFirst = first.excess?.[code]
  const eNow = last.excess?.[code]
  if (eNow == null || eFirst == null) return '主基准在判定窗口内无数据，无法对比超额趋势'
  const drop = eNow - eFirst
  const benches = d.benchmarks ?? []
  const beat = benches.filter((b) => { const ex = b.available ? last.excess?.[b.code] : null; return ex != null && ex > 0 }).length
  const avail = benches.filter((b) => { const ex = b.available ? last.excess?.[b.code] : null; return ex != null }).length
  return `主基准（${pBenchName(main.code, main.name)}）为判定口径：判定窗口 ${winYears[0]}–${winYears[winYears.length - 1]}（${winYears.length} 个完整自然年）超额 ${pctSigned(eFirst)}（${first.year}）→ ${pctSigned(eNow)}（${last.year}），累计 ${(drop * 100).toFixed(2)}pp；最近完整自然年跑赢 ${beat}/${avail} 只可用宽基。以上仅为窗口与数值描述，归因结论统一以上方判定为准。`
})
type PSignal = {
  key: string
  label: string
  detail: string
  status: 'bad' | 'mixed' | 'good' | 'na'
  word: string
}

// 判定信号由后端 decide_verdict 统一产出（阈值/口径与 HTML 报告一致），前端只负责呈现。
// 升级前计算的老记录没有 signals 字段，模板回退为展示 verdict.reasons。
const pSignals = computed<PSignal[]>(() => (pData.value?.verdict?.signals ?? []) as PSignal[])

const pCollapsed = ref(true)
const pRecomputing = ref(false)
const pRecomputeMsg = ref('')
const pRecomputeWarn = ref(false)
const pRecomputeMsgClass = computed(() => (pRecomputeWarn.value ? 'ca-msg ca-warn' : 'ca-msg'))
const persistenceSectionEl = ref<HTMLDivElement | null>(null)
const pRollingEl = ref<HTMLDivElement | null>(null)
const pRollingChart = shallowRef<echarts.ECharts | null>(null)

// 判定基准：默认继承组合基准（payload.benchmarks 里 is_main 的那只）。
// 成长类策略可切到创业板指等，避免用沪深300 衡量成长策略时把风格贝塔算进超额。
// 后端 guard 允许的基准集合（组合基准 + 宽基）兜底：老 payload 没有 benchmarks 字段时
// 仍需给出可选项，否则下拉框会因 options 为空而不显示。
const P_BENCH_FALLBACK = [
  { code: '000300.SH', name: '沪深300', is_main: true, available: true },
  { code: '000688.SH', name: '科创50', is_main: false, available: true },
  { code: '000852.SH', name: '中证1000', is_main: false, available: true },
  { code: '000905.SH', name: '中证500', is_main: false, available: true },
  { code: '000985.CSI', name: '中证全指', is_main: false, available: true },
  { code: '399006.SZ', name: '创业板指', is_main: false, available: true },
]
const pBenchSel = ref('')
const pBenchOptions = computed(() => {
  const list = pData.value?.benchmarks ?? []
  return list.length > 1
    ? list.filter((b) => b.available || b.code === pBenchSel.value)
    : P_BENCH_FALLBACK
})
watch(
  () => pData.value,
  (d) => {
    if (!d) return
    const list = d.benchmarks ?? []
    if (!list.some((b) => b.code === pBenchSel.value)) {
      pBenchSel.value = (list.find((b) => b.is_main) ?? list[0])?.code || '000300.SH'
    }
  },
  { immediate: true },
)

function verdictLabel(level: string): string {
  return { alpha_decay: '疑似阿尔法衰减', style_pendulum: '风格钟摆（观察特征）', stable: '原始净值未见三重共振', mixed: '信号混合', insufficient: '未评估（数据不足）' }[level] || level
}

async function recomputePersistence() {
  const id = currentRecord.value?.id
  if (!id || pRecomputing.value) return
  pRecomputing.value = true
  pRecomputeMsg.value = ''
  pRecomputeWarn.value = false
  try {
    const res = await recomputePersistenceAnalysis(id, pBenchSel.value || undefined)
    if (res.status === 'running') {
      // 后端已有计算在跑（自动计算/另一处触发）：不重复计算，等它算完
      pRecomputeMsg.value = '计算进行中，完成后自动刷新'
      pRecomputeWarn.value = true
      schedulePRefresh()
    } else {
      pRecomputeMsg.value = res.status === 'completed' ? '计算完成' : `计算未完成：${res.error || res.status}`
      pRecomputeWarn.value = res.status !== 'completed'
    }
    detail.value = await getBacktestDetail(id, acceptanceProfile.value)
    persistenceSectionEl.value?.scrollIntoView({ behavior: 'smooth' })
  } catch (e) {
    pRecomputeMsg.value = `计算失败：${errMsg(e)}`
    pRecomputeWarn.value = true
  } finally {
    pRecomputing.value = false
    nextTick(renderPRolling)
  }
}

// 「计算中」自动刷新：自动计算发生在回测请求内，若详情页是在计算中打开的，
// 需要自己同步到最终态（算完直接出结果 / 算失败显示原因）。最多轮询 15 次
// （4s 一次），超时后保留手动刷新与「重新计算」。
const P_REFRESH_MAX = 15
const P_REFRESH_MS = 4000
let pRefreshTimer: ReturnType<typeof setTimeout> | null = null
let pRefreshTries = 0
const pRefreshGaveUp = ref(false)

function stopPRefresh() {
  if (pRefreshTimer) {
    clearTimeout(pRefreshTimer)
    pRefreshTimer = null
  }
}

function schedulePRefresh() {
  stopPRefresh()
  const id = currentRecord.value?.id
  if (!id || !pRunning.value || pRefreshGaveUp.value) return
  pRefreshTimer = setTimeout(async () => {
    pRefreshTimer = null
    if (pRefreshTries >= P_REFRESH_MAX) {
      pRefreshGaveUp.value = true
      return
    }
    pRefreshTries += 1
    try {
      const d = await getBacktestDetail(id, acceptanceProfile.value)
      // 期间切到别的记录：不覆盖当前详情
      if (currentRecord.value?.id !== id) return
      detail.value = d
      await nextTick()
      if (!pCollapsed.value) renderPRolling()
    } catch {
      // 轮询失败不弹窗：保留当前展示，用户可手动刷新或「重新计算」
      pRefreshGaveUp.value = true
      return
    }
    schedulePRefresh()
  }, P_REFRESH_MS)
}

watch(
  pRunning,
  (v) => {
    pRefreshTries = 0
    pRefreshGaveUp.value = false
    if (v) schedulePRefresh()
    else stopPRefresh()
  },
  { immediate: true },
)

async function togglePSection() {
  pCollapsed.value = !pCollapsed.value
  if (!pCollapsed.value) nextTick(renderPRolling)
}

function renderPRolling() {
  const el = pRollingEl.value
  const d = pData.value
  // 先释放旧实例：切到「无滚动数据 / 无 payload」的记录时也不会把 canvas 留在已销毁节点上
  pRollingChart.value?.dispose()
  pRollingChart.value = null
  if (!el || !d?.rolling?.dates?.length) return
  pRollingChart.value = echarts.init(el)
  pRollingChart.value.setOption({
    tooltip: { trigger: 'axis', valueFormatter: (v: any) => (v == null ? '-' : (v * 100).toFixed(2) + '%') },
    legend: { data: ['策略 6M', '策略 12M', '基准 12M'] },
    grid: { left: 56, right: 24, bottom: 36, top: 40, containLabel: true },
    xAxis: { type: 'category', data: d.rolling.dates, axisLabel: { color: cssVar('--ink-soft') }, axisLine: { lineStyle: { color: cssVar('--line') } } },
    yAxis: { type: 'value', axisLabel: { formatter: (v: number) => (v * 100).toFixed(0) + '%', color: cssVar('--ink-soft') }, splitLine: { lineStyle: { color: cssVar('--line') } } },
    series: [
      { name: '策略 6M', type: 'line', data: d.rolling.strat_6m, symbol: 'none', lineStyle: { color: cssVar('--blue'), width: 1.2 } },
      { name: '策略 12M', type: 'line', data: d.rolling.strat_12m, symbol: 'none', lineStyle: { color: cssVar('--red'), width: 2 } },
      { name: '基准 12M', type: 'line', data: d.rolling.bench_12m, symbol: 'none', lineStyle: { color: cssVar('--gold'), width: 1.4, type: 'dashed' } },
    ],
  })
}

// 页内切记录不会卸载 Backtest.vue，pCollapsed 保持展开；此时详情 DOM 会重建，
// 但 canvas 只在「展开/重算」时初始化过一次。数据源变化后必须按当前可见状态重绘，
// 否则容器在、图表实例绑在已销毁的节点上 → 空白。
// （离开回测页再进会重新挂载组件、pCollapsed 回到折叠态，展开时重新 init，故看起来恢复了。）
watch(
  () => pData.value,
  () => {
    if (!pCollapsed.value) nextTick(renderPRolling)
  },
)

return {
  rbCollapsed,
  robustness,
  rbStatus,
  rbData,
  robustnessSectionEl,
  rbRecomputing,
  rbRecomputeMsg,
  rbRecomputeWarn,
  rbRecomputeMsgClass,
  persistence,
  pStatus,
  pData,
  pRunning,
  pBusy,
  pMainBench,
  pBenchName,
  pExcessNote,
  pSignals,
  pCollapsed,
  pRecomputing,
  pRecomputeMsg,
  pRecomputeWarn,
  pRecomputeMsgClass,
  persistenceSectionEl,
  pRollingEl,
  pRollingChart,
  P_BENCH_FALLBACK,
  pBenchSel,
  pBenchOptions,
  verdictLabel,
  recomputePersistence,
  P_REFRESH_MAX,
  P_REFRESH_MS,
  pRefreshGaveUp,
  stopPRefresh,
  togglePSection,
  renderPRolling,
}
}
