import { computed, type Ref } from 'vue'
import type { BacktestDetailItem } from '../../api'
import { useTable } from '../../composables/useTable'
import { LAYER_LABEL, ACTION_LABEL } from '../../utils/liveEvents'

export interface BoxStatRow {
  year: number
  n: number              // 样本数
  mean: number           // 均值（百分点）
  min: number
  q1: number
  median: number
  q3: number
  max: number
  posRatio: number       // 正值占比 0~1（上涨日/月占比）
}

export interface ExitFill { qty: number; pnl: number; cost: number; split_pnl: number; price: number; strategy_id: unknown }
function fnum(v: unknown): number {
  const n = Number(v)
  return Number.isFinite(n) ? n : 0
}

export function useBacktestMetrics(deps: { detail: Ref<BacktestDetailItem | null>; ca: { value: any }; num: (v: number | null | undefined, digits?: number) => string; pct: (v: number | null | undefined) => string; pct1: (v: number | null | undefined) => string; signalTypeLabel: (t: string) => string }) {

  const { detail, ca, num, pct, pct1, signalTypeLabel } = deps

const overallStats = computed<Array<{ label: string; value: string; anchor?: string }>>(() => {
  const e = detail.value?.evaluations
  if (!e) return []
  const cd = ca.value
  return [
    { label: '总收益', value: pct(e.total_return) },
    { label: '年化收益', value: pct(e.annual_return) },
    { label: '最大回撤', value: pct(e.max_drawdown) },
    { label: '年化波动率', value: pct(e.volatility) },
    { label: '夏普比率', value: num(e.sharpe_ratio, 2) },
    { label: '卡玛比率', value: num(e.calmar_ratio, 2) },
    {
      label: '危机Alpha占比',
      value: cd ? `${pct1(cd.quadrant.alpha_ratio)} · ${cd.alpha_rating}` : '—',
      anchor: 'crisis-alpha',
    },
    {
      label: '综合危机保护评分',
      value: cd ? `${num(cd.score.total_score, 1)} · ${cd.score.rating}` : '—',
      anchor: 'crisis-alpha',
    },
  ]
})

// 副标题：交易天数
const subtitle = computed(() => {
  const snaps = detail.value?.snapshots || []
  if (snaps.length < 2) return ''
  const days = snaps.length - 1
  const years = (days / 252).toFixed(2)
  return `回测周期: ${days} 个交易日 (${years}年)`
})

// ===== 净值 / 回撤曲线数据 =====
const equityDates = computed(() => (detail.value?.snapshots || []).map((s) => s.snap_date))
const portfolioCurve = computed(() => (detail.value?.snapshots || []).map((s) => Number(s.total_value)))
const capitalCaliber = computed(() => detail.value?.capital_caliber ?? null)
const drawdownEpisodes = computed(() => detail.value?.drawdown_episodes ?? [])
const reconciliation = computed(() => detail.value?.reconciliation ?? null)

// 基准指数曲线（归一化为累计收益率%，与组合/策略同轴）。
// benchmark_value 缺失（旧记录/未配置）→ hasBenchmark=false，前端隐藏基准线。
const benchmarkRaw = computed(() => (detail.value?.snapshots || []).map((s) => s.benchmark_value))
const hasBenchmark = computed(() => benchmarkRaw.value.some((v) => v !== null && v !== undefined))
const benchmarkCurve = computed(() => {
  const vals = benchmarkRaw.value
  const base = vals.find((v) => v !== null && v !== undefined) ?? 0
  return vals.map((v) => {
    if (v === null || v === undefined) return null
    return base > 0 ? ((v - base) / base) * 100 : 0
  })
})

// 回撤由组合净值序列前端算（peak − current）
const drawdownCurve = computed(() => {
  const vals = portfolioCurve.value
  let peak = vals[0] ?? 0
  return vals.map((v) => {
    if (v > peak) peak = v
    // 用百分比表示回撤（负值），round 到 4 位小数
    return peak > 0 ? Number((-(peak - v) / peak * 100).toFixed(4)) : 0
  })
})

// 策略净值曲线（归一化到百分比收益率，便于与组合同轴比较）
// x 轴是组合的 equityDates（category），曲线作用下标贴轴；只有日期序列与组合
// 逐点完全一致的策略才能安全叠加。后端已剔除「0 成交且无持仓」的策略（其净值
// 只是组合共享现金的分摊，会画成 ±100% 锯齿），这里再兜底一次：日期对不齐
// 宁可不画，也不画一条整体平移的错位线。
const strategyCurves = computed(() => {
  const dates = equityDates.value
  const sSnaps = detail.value?.strategy_snapshots || []
  return sSnaps
    .filter((s) => {
      const curve = s.curve || []
      return curve.length > 1
        && curve.length === dates.length
        && curve.every((p, i) => p.snap_date === dates[i])
    })
    .map((s) => {
      const curve = s.curve || []
      // 用首日为基准算累计收益率%
      const base = Number(curve[0]?.total_value) || 0
      return {
        name: s.strategy_name,
        data: curve.map((p) => base > 0 ? ((Number(p.total_value) - base) / base) * 100 : 0),
        dates: curve.map((p) => p.snap_date),
      }
    })
})

// 策略级收益贡献曲线（主口径，2026-12-26）：
// 累计贡献额相对首日组合净值的增量%，逐点 Σ策略贡献线 == 组合收益率% 曲线。
// 卡片上的「贡献收益率」按初始本金计（Σ = 组合总收益率）；此处同轴按首日净值
// 归零，与 portfolioReturnPct 严格点对齐，不画「含跨策略融资」的伪策略收益率。
const strategyContributionSummary = computed(() => detail.value?.strategy_contribution_summary ?? null)
const strategyContributionCurves = computed(() => {
  const dates = equityDates.value
  const base = Number(portfolioCurve.value[0]) || 0
  const items = detail.value?.strategy_contributions || []
  return items
    .filter((s) => {
      const curve = s.curve || []
      return curve.length > 1
        && curve.length === dates.length
        && curve.every((p, i) => p.snap_date === dates[i])
    })
    .map((s) => {
      const curve = s.curve || []
      const first = Number(curve[0]?.contribution_amount || 0)
      return {
        name: `${s.strategy_name}（贡献）`,
        data: curve.map((p) => base > 0
          ? Number(((Number(p.contribution_amount || 0) - first) / base * 100).toFixed(4))
          : 0),
        dates: curve.map((p) => p.snap_date),
      }
    })
})

// 组合净值也归一化为累计收益率%，与策略曲线同轴
const portfolioReturnPct = computed(() => {
  const vals = portfolioCurve.value
  const base = vals[0] ?? 0
  return vals.map((v) => base > 0 ? ((v - base) / base) * 100 : 0)
})

// 超额收益 = 组合累计收益率% − 基准累计收益率%（逐点）；基准 null 处超额也为 null
const excessCurve = computed<Array<number | null>>(() => {
  const p = portfolioReturnPct.value
  const b = benchmarkCurve.value
  return p.map((pv, i) => {
    const bv = b[i]
    if (bv === null || bv === undefined) return null
    return Number((pv - bv).toFixed(4))
  })
})

// ===== 收益分布（月度热力图 / 年度箱线图 / 年收益柱状图）=====
const returnsBuckets = computed(() => detail.value?.returns_buckets ?? null)
const hasReturnsBuckets = computed(() => {
  const rb = returnsBuckets.value
  return rb && rb.monthly_matrix.years.length > 0 && rb.yearly.length > 0
})

// ECharts boxplot 五数摘要计算（min / Q1 / median / Q3 / max）
function boxplotData(arr: number[]): [number, number, number, number, number] | null {
  if (arr.length < 5) return null
  const sorted = [...arr].sort((a, b) => a - b)
  const q = (p: number) => {
    const idx = (sorted.length - 1) * p
    const lo = Math.floor(idx)
    const hi = Math.ceil(idx)
    return lo === hi ? sorted[lo] : sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo)
  }
  return [sorted[0], q(0.25), q(0.5), q(0.75), sorted[sorted.length - 1]]
}

// 箱线图配套统计行：图上常驻标注 / 富 tooltip / 图下统计表共用同一份数据（口径唯一）。
// 收益先 ×100 转百分点并 round 4 位（与箱线数据同口径）；样本 <5 无法构成箱体，整年剔除。

function boxStatRow(year: number, returns: number[]): BoxStatRow | null {
  const vals = returns.map((r) => Number((r * 100).toFixed(4)))
  const five = boxplotData(vals)
  if (!five) return null
  const mean = Number((vals.reduce((s, v) => s + v, 0) / vals.length).toFixed(4))
  const posRatio = vals.filter((v) => v > 0).length / vals.length
  return { year, n: vals.length, mean, min: five[0], q1: five[1], median: five[2], q3: five[3], max: five[4], posRatio }
}
const dailyBoxRows = computed<BoxStatRow[]>(() =>
  (returnsBuckets.value?.yearly ?? [])
    .map((y) => boxStatRow(y.year, y.daily_returns))
    .filter((r): r is BoxStatRow => r !== null))
const monthlyBoxRows = computed<BoxStatRow[]>(() =>
  (returnsBuckets.value?.yearly ?? [])
    .map((y) => boxStatRow(y.year, y.monthly_returns))
    .filter((r): r is BoxStatRow => r !== null))
// 箱线统计值已是百分点单位：带符号格式化（勿再 ×100，区别于 fmtSignedPct）
const fmtPp = (v: number): string => (v >= 0 ? '+' : '') + v.toFixed(2) + '%'
// A 股红涨绿跌：正红负绿
const signColor = (v: number): string => (v >= 0 ? 'var(--red)' : 'var(--green)')

// ===== 交易明细交互（排序/筛选/分页）=====
const tradesTable = useTable(
  computed(() => detail.value?.trades ?? []),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '代码 / 信号来源 / 策略名' },
    columns: [
      { key: 'bar_time', label: '时间', sortable: true },
      { key: 'strategy_name', label: '策略' },
      { key: 'signal_name', label: '信号来源', searchable: true },
      { key: 'trade_type', label: '买卖' },
      { key: 'stock_code', label: '代码', searchable: true },
      { key: 'quantity', label: '数量', sortable: true, sortValue: (t: any) => Number(t.quantity) },
      { key: 'price', label: '价格', sortable: true, sortValue: (t: any) => Number(t.price) },
      { key: 'amount', label: '金额', sortable: true, sortValue: (t: any) => Number(t.amount) },
      { key: 'commission', label: '佣金', sortable: true, sortValue: (t: any) => Number(t.commission) },
      { key: 'stamp_duty', label: '印花税', sortable: true, sortValue: (t: any) => Number(t.stamp_duty) },
      { key: 'transfer_fee', label: '过户费', sortable: true, sortValue: (t: any) => Number(t.transfer_fee) },
    ],
    filters: [
      { kind: 'select', key: 'trade_type', label: '买卖', get: (t: any) => t.trade_type,
        options: [{ value: 'BUY', label: '买入' }, { value: 'SELL', label: '卖出' },
          { value: 'SPLIT', label: '送转' }] },
      { kind: 'select', key: 'signal_type', label: '信号', get: (t: any) => t.signal_type,
        options: () => Array.from(new Set((detail.value?.trades ?? []).map((t: any) => t.signal_type).filter(Boolean)))
          .map((v: any) => ({ value: v, label: signalTypeLabel(v) })) },
      { kind: 'dateRange', key: 'bar_time', label: '时间', get: (t: any) => (t.bar_time || '').slice(0, 10) },
      { kind: 'numRange', key: 'amount', label: '金额', unit: '元', get: (t: any) => Number(t.amount) },
    ],
  },
)

// ===== 风控与拦截统计（决策闸门，调参可观测性）=====
// 闸门阈值/实际值：比率类（0<|v|<1）转百分比，数量类（max_positions 等）原样显示。
function fmtGateVal(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  const n = Number(v)
  if (!Number.isFinite(n)) return '—'
  if (n !== 0 && Math.abs(n) < 1) return `${(n * 100).toFixed(2)}%`
  return String(Math.round(n * 10000) / 10000)
}
// 请求/实发量对：相等表示未拦截；final=0 整单被拦；否则缩量。
function qtyPair(req: number | null | undefined, fin: number | null | undefined): string {
  if (req === null || req === undefined) return '—'
  if (fin === null || fin === undefined) return `${req}（全拦）`
  if (Number(fin) === Number(req)) return `${req}`
  if (Number(fin) === 0) return `${req}（全拦）`
  return `${req} → ${fin}`
}
function fmtBarTime(t: string | null | undefined): string {
  return t ? t.replace('T', ' ').slice(0, 16) : '—'
}
function layerLabel(l: string): string { return LAYER_LABEL[l] || l || '—' }
function actionLabel(a: string): string { return ACTION_LABEL[a] || a || '—' }

// 出货闸门 FIFO 配对：每条触发 → 其后最近一笔同标的卖出的已实现盈亏。
// 口径与离线报告第八章 / 4.3 已实现净利一致：佣金/印花税/过户费按股分摊到买卖两端。
// 含 hybrid/signal 模式的时间止损：与真实 SELL(signal_name='time_stop') 同口径，
// 否则「time_stop」下钻明细的成交时间/价/盈亏列会全部留空。
const EXIT_GATES = new Set(['stop_loss', 'take_profit', 'trailing_stop', 'time_stop'])
const EXIT_GATE_LABEL: Record<string, string> = {
  stop_loss: '止损', take_profit: '止盈', trailing_stop: '移动止损', time_stop: '时间止损',
}
// 触发 → 成交的匹配上限（交易日）：风控 T 日收盘触发、T+1 开盘成交；按交易日计数
// 才不会被春节/国庆长假误判成「未成交」（自然日 7 天口径已废弃）。
const FILL_MATCH_TRADE_DAYS = 5

// 成交类型中文：SPLIT = 送转股零成本批次（0 价/0 金额，只增加股数）。
function tradeTypeLabel(v: unknown): string {
  const k = String(v || '').toUpperCase()
  return k === 'BUY' ? '买入' : k === 'SELL' ? '卖出' : k === 'SPLIT' ? '送转' : k || '—'
}
// 勾稽自检「结果」列：文案与强调色（通过=常规，需复核=金色，重点复核/失败=红色）。
function reconResultLabel(c: any): string {
  if (c?.passed == null) return '无样本'
  if (c.passed) return '通过'
  return c.severity === 'info' ? '需复核' : c.severity === 'warning' ? '重点复核' : '失败'
}
function reconResultTone(c: any): string {
  if (c?.passed == null) return 'is-none'
  if (c.passed) return 'is-pass'
  // 只有 error 才是失败色；warning=「重点复核」用与行色一致的金色（2026-12-24）
  return c.severity === 'error' ? 'is-fail' : 'is-warn'
}
function computeExitFills(trades: any[]): Map<string, ExitFill> {
  // 批次 = [买价, 股数, 费用/股, 是否送转零成本批次]
  const fifo: Record<string, [number, number, number, boolean][]> = {}
  const out = new Map<string, ExitFill>()
  const sorted = [...(trades || [])].sort((a, b) =>
    String(a?.bar_time || '').localeCompare(String(b?.bar_time || '')))
  for (const t of sorted) {
    const code = String(t?.stock_code || '')
    const qty = fnum(t?.quantity)
    const ttype = t?.trade_type
    // 送转批次：0 价/0 费用入队，卖出时这部分收益全额计入（调整后股数口径）。
    if (ttype === 'SPLIT') {
      if (code && qty > 0) (fifo[code] ||= []).push([0, qty, 0, true])
      continue
    }
    const price = fnum(t?.price)
    if (!code || qty <= 0 || price <= 0) continue
    const fee_ps = (fnum(t?.commission) + fnum(t?.stamp_duty) + fnum(t?.transfer_fee)) / qty
    if (ttype === 'BUY') { (fifo[code] ||= []).push([price, qty, fee_ps, false]); continue }
    if (ttype !== 'SELL') continue
    let remaining = qty, pnl = 0, cost = 0, splitPnl = 0
    while (remaining > 0 && fifo[code]?.length) {
      const lot = fifo[code][0]
      const [bp, bq, bcp, fromSplit] = lot
      const taken = Math.min(remaining, bq)
      const lotPnl = (price - bp - bcp - fee_ps) * taken
      pnl += lotPnl
      if (fromSplit) splitPnl += lotPnl
      cost += (bp + bcp) * taken
      remaining -= taken
      if (taken >= bq) fifo[code].shift()
      else lot[1] = bq - taken
    }
    const key = `${code}|${String(t?.bar_time || '')}`
    const agg = out.get(key) || { qty: 0, pnl: 0, cost: 0, split_pnl: 0, price, strategy_id: t?.strategy_id }
    agg.qty += qty; agg.pnl += pnl; agg.cost += cost; agg.split_pnl += splitPnl
    out.set(key, agg)
  }
  return out
}

return {
  overallStats,
  subtitle,
  equityDates,
  portfolioCurve,
  capitalCaliber,
  drawdownEpisodes,
  reconciliation,
  benchmarkRaw,
  hasBenchmark,
  benchmarkCurve,
  drawdownCurve,
  strategyCurves,
  strategyContributionCurves,
  strategyContributionSummary,
  portfolioReturnPct,
  excessCurve,
  returnsBuckets,
  hasReturnsBuckets,
  boxplotData,
  boxStatRow,
  dailyBoxRows,
  monthlyBoxRows,
  fmtPp,
  signColor,
  tradesTable,
  fmtGateVal,
  qtyPair,
  fmtBarTime,
  layerLabel,
  actionLabel,
  EXIT_GATES,
  EXIT_GATE_LABEL,
  FILL_MATCH_TRADE_DAYS,
  fnum,
  tradeTypeLabel,
  reconResultLabel,
  reconResultTone,
  computeExitFills,
}
}
