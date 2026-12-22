import { ref, computed, type Ref } from 'vue'
import type {
  BacktestDetailItem, BacktestRecordItem, CrisisAlphaData,
  ValidationVerdict, DataQuality, DataQualityPeriod,
} from '../../api'

export function useCrisisAlpha(deps: {
  detail: Ref<BacktestDetailItem | null>
  currentRecord: Ref<BacktestRecordItem | null>
  cssVar: (name: string) => string
  num: (v: number | null | undefined, digits?: number) => string
  pct1: (v: number | null | undefined) => string
  pctSigned: (v: number | null | undefined, digits?: number) => string
  scoreColor: (r: string) => string
  CRISIS_COLORS: Record<string, string>
  CRISIS_SCORE_COLORS: Record<string, string>
  CRISIS_CATS: string[]
  MONTH_STATES: string[]
}) {

  const { detail, currentRecord, cssVar, num, pct1, pctSigned, scoreColor, CRISIS_COLORS, CRISIS_SCORE_COLORS, CRISIS_CATS, MONTH_STATES } = deps

const crisisAlphaSectionEl = ref<HTMLDivElement | null>(null)
const recomputing = ref(false)
const recomputeMsg = ref('')
const recomputeWarn = ref(false)
const recomputeMsgClass = computed(() => (recomputeWarn.value ? 'ca-msg ca-warn' : 'ca-msg'))
const valRecomputing = ref(false)
const valMsg = ref('')
const valWarn = ref(false)
const evalRecomputing = ref(false)
const evalMsg = ref('')
const evalWarn = ref(false)

const caCollapsed = ref(true)
const crisisAlpha = computed(() => detail.value?.crisis_alpha ?? null)
const caStatus = computed(() => crisisAlpha.value?.status ?? null)
// 验证结论（容量健康 + 危机防御 + 样本外引用），随回测完成冻结在 record.validation
const validation = computed<ValidationVerdict | null>(() => currentRecord.value?.validation ?? null)
// F1 数据质量（覆盖率/缺根/剔除假 bar），历史记录为 null → 整块隐藏
const dataQuality = computed<DataQuality | null>(() => currentRecord.value?.data_quality ?? null)
const dqPeriods = computed<[string, DataQualityPeriod][]>(() =>
  Object.entries(dataQuality.value?.periods ?? {}) as [string, DataQualityPeriod][])
const dqMissingStocks = computed(() => dataQuality.value?.missing_stocks ?? [])
const caSkipped = computed(() => crisisAlpha.value?.skipped_benchmarks || [])
// failed/insufficient 但后端保留了上次成功 payload 时仍展示（配合下方提示条），
// 避免一次取数抖动把已算好的整章分析变成空白。
const ca = computed<CrisisAlphaData | null>(() => {
  const item = crisisAlpha.value
  if (!item || !item.data) return null
  return item.data
})

const caKpis = computed(() => {
  const d = ca.value
  if (!d) return []
  const q = d.quadrant
  const s = d.performance.s
  return [
    {
      label: '危机Alpha占比',
      value: pct1(q.alpha_ratio),
      sub: `逆势上涨+跌得少 / 下跌周 · ${d.alpha_rating}`,
      color: CRISIS_COLORS.逆势上涨,
    },
    {
      label: '综合危机保护评分',
      value: num(d.score.total_score, 1),
      sub: d.score.rating,
      color: CRISIS_SCORE_COLORS[d.score.rating] || cssVar('--ink-soft'),
    },
    {
      label: '下跌周逆势上涨比例',
      value: pct1(q.up_rate),
      sub: `${q.counts.逆势上涨 ?? 0} / ${q.n_down} 周`,
      color: CRISIS_COLORS.逆势上涨,
    },
    {
      label: '策略累计收益',
      value: pct1(s.cum),
      sub: `年化 ${pct1(s.ann)} ｜ MDD ${pct1(s.mdd)}`,
      color: cssVar('--ink'),
    },
  ]
})

const caPerfRows = computed(() => {
  const d = ca.value
  if (!d) return []
  const s = d.performance.s
  const b = d.performance.b
  const corr = d.performance.corr
  return [
    { 指标: '累计收益', 策略: pct1(s.cum), 基准: pct1(b.cum) },
    { 指标: '年化收益', 策略: pct1(s.ann), 基准: pct1(b.ann) },
    { 指标: '年化波动', 策略: pct1(s.vol), 基准: pct1(b.vol) },
    { 指标: '最大回撤', 策略: pct1(s.mdd), 基准: pct1(b.mdd) },
    {
      指标: '相关系数',
      策略: '—',
      基准: corr !== null && corr < 0.3
        ? `${num(corr, 3)}（低/负相关，对冲属性显著）`
        : num(corr, 3),
    },
  ]
})

const caCatRows = computed(() => {
  const d = ca.value
  if (!d) return []
  const q = d.quadrant
  const n = Math.max(q.n_down, 1)
  const rows: Array<{
    分类: string
    周数: number
    占比: string
    平均周收益: string
    avg: number | null
    color: string
  }> = CRISIS_CATS.map((c) => ({
    分类: c,
    周数: q.counts[c] ?? 0,
    占比: pct1((q.counts[c] ?? 0) / n),
    平均周收益: pctSigned(q.avg_ret[c] ?? 0),
    avg: q.avg_ret[c] ?? 0,
    color: CRISIS_COLORS[c],
  }))
  rows.push({
    分类: '危机Alpha合计',
    周数: (q.counts.逆势上涨 ?? 0) + (q.counts.跌得少 ?? 0),
    占比: pct1(q.alpha_ratio),
    平均周收益: '—',
    avg: null,
    color: cssVar('--ink'),
  })
  return rows
})

const caCondRows = computed((): Array<{
  条件: string
  周数: number
  股票平均: string
  策略平均: string
  s_avg: number | null
  收涨比例: string
}> => {
  const d = ca.value
  if (!d) return []
  return d.conditions.map((t) => ({
    条件: `${d.benchmark_name}周跌 >${(Math.abs(t.threshold) * 100).toFixed(0)}%`,
    周数: t.n,
    股票平均: pctSigned(t.b_avg),
    策略平均: pctSigned(t.s_avg),
    s_avg: t.s_avg,
    收涨比例: pct1(t.up_rate),
  }))
})

const caPie = computed(() => {
  const d = ca.value
  if (!d) return null
  const q = d.quadrant
  const values = CRISIS_CATS.map((c) => q.counts[c] ?? 0)
  if (values.reduce((a, b) => a + b, 0) === 0) return null
  const n = Math.max(q.n_down, 1)
  return {
    labels: CRISIS_CATS.map((c, i) => `${c}  ${(values[i] / n * 100).toFixed(1)}%`),
    shortLabels: CRISIS_CATS.map((c) => `${c} ${values[CRISIS_CATS.indexOf(c)]}周`),
    values,
    colors: CRISIS_CATS.map((c) => CRISIS_COLORS[c]),
    alpha: (q.alpha_ratio * 100).toFixed(1),
  }
})

const caTop = computed(() => {
  const rows = ca.value?.extreme_top ?? []
  if (!rows.length) return null
  return {
    labels: rows.map((r) => String(r.日期).slice(2)),
    b: rows.map((r) => +((r.基准 ?? 0) * 100).toFixed(4)),
    s: rows.map((r) => +((r.策略 ?? 0) * 100).toFixed(4)),
  }
})
const caTopStat = computed(() => {
  const rows = ca.value?.extreme_top ?? []
  return {
    n: rows.length,
    up: rows.filter((r) => (r.策略 ?? 0) > 0).length,
    beat: rows.filter((r) => (r.策略 ?? 0) > (r.基准 ?? 0)).length,
  }
})

const caScatter = computed(() => {
  const d = ca.value
  if (!d) return null
  return CRISIS_CATS.map((cat) => ({
    name: cat,
    color: CRISIS_COLORS[cat],
    data: d.weekly_detail
      .filter((r) => r.分类 === cat)
      .map((r) => [
        +(((r.基准收益 ?? 0)) * 100).toFixed(4),
        +(((r.策略收益 ?? 0)) * 100).toFixed(4),
      ]),
  })).filter((s) => s.data.length > 0)
})

const caEventRows = computed((): Array<{
  回撤起点: string
  回撤低点: string
  基准: string
  策略: string
  超额: string
  strategy_ret: number | null
  excess: number | null
  结果: string
  hedged: boolean
}> => (ca.value?.deep_dd_events ?? []).map((e) => ({
  回撤起点: e.start,
  回撤低点: e.end,
  基准: pctSigned(e.benchmark_ret),
  策略: pctSigned(e.strategy_ret),
  超额: pctSigned(e.excess),
  strategy_ret: e.strategy_ret,
  excess: e.excess,
  结果: `${e.hedged ? '✓ ' : '✗ '}${e.verdict}`,
  hedged: e.hedged,
})))
const caEventStat = computed(() => {
  const ev = ca.value?.deep_dd_events ?? []
  const hedged = ev.filter((e) => e.hedged).length
  return { n: ev.length, hedged, pct: ev.length ? Math.round(hedged / ev.length * 100) : 0 }
})

const caMultiRows = computed(() => (ca.value?.multi_bench ?? []).map((m) => ({
  基准: `${m.name}${m.is_main ? '（主基准）' : ''}`,
  下跌周数: m.n_down,
  危机Alpha: pct1(m.alpha_ratio),
  逆势上涨比例: pct1(m.up_rate),
})))
const caMultiSeries = computed(() => {
  const rows = ca.value?.multi_bench ?? []
  if (rows.length < 2) return null
  return {
    labels: rows.map((m) => `${m.name}${m.is_main ? '（主基准）' : ''}`),
    values: rows.map((m) => +(m.alpha_ratio * 100).toFixed(4)),
    colors: rows.map((m) => (m.is_main ? cssVar('--red') : cssVar('--gold'))),
    main: +(((ca.value?.quadrant.alpha_ratio ?? 0)) * 100).toFixed(4),
  }
})

const caMonthRows = computed(() => {
  const d = ca.value
  if (!d) return []
  return MONTH_STATES.map((s) => {
    const st = d.monthly.states[s]
    return {
      市场状态: s,
      月数: st?.n ?? 0,
      基准月均: pctSigned(st?.b_avg ?? 0, 1),
      策略月均: pctSigned(st?.s_avg ?? 0),
      正收益比例: pct1(st?.win_rate ?? 0),
    }
  })
})
const caBigDownRows = computed(() => (ca.value?.monthly.big_down ?? []).map((r) => ({
  月份: String(r.日期).slice(0, 7),
  基准: pctSigned(r.基准, 1),
  策略: pctSigned(r.策略),
})))
const caMonthSeries = computed(() => {
  const d = ca.value
  if (!d) return null
  return {
    labels: MONTH_STATES.map((s) => `${s}（${d.monthly.states[s]?.n ?? 0}月）`),
    b: MONTH_STATES.map((s) => +(((d.monthly.states[s]?.b_avg ?? 0)) * 100).toFixed(4)),
    s: MONTH_STATES.map((s) => +(((d.monthly.states[s]?.s_avg ?? 0)) * 100).toFixed(4)),
  }
})

const caCorrRows = computed(() => {
  const d = ca.value
  if (!d) return null
  const rc = d.rolling_corr
  if (!rc.length) return null
  const first = rc[0].date
  const early = d.expanding_corr.filter((p) => p.date < first)
  const dates: string[] = []
  const seen = new Set<string>()
  for (const p of [...early, ...rc]) {
    if (!seen.has(p.date)) { seen.add(p.date); dates.push(p.date) }
  }
  const pos = new Map(dates.map((v, i) => [v, i]))
  const earlyData: (number | null)[] = new Array(dates.length).fill(null)
  for (const p of early) earlyData[pos.get(p.date)!] = p.value
  const rcData: (number | null)[] = new Array(dates.length).fill(null)
  for (const p of rc) rcData[pos.get(p.date)!] = p.value
  if (early.length) earlyData[pos.get(first)!] = rc[0].value
  return { dates, earlyData, rcData }
})
const caAnnualRows = computed(() => (ca.value?.annual ?? []).map((r) => ({
  年度: `${r.年份}${r.完整 ? '' : '*'}`,
  下跌周: r.下跌周,
  危机Alpha: r.危机Alpha == null ? '无样本' : pct1(r.危机Alpha),
  策略收益: pctSigned(r.策略收益, 1),
  基准收益: pctSigned(r.基准收益, 1),
  完整: r.完整,
})))
const caAnnualSeries = computed(() => {
  const rows = (ca.value?.annual ?? []).filter(r => r.危机Alpha != null)
  if (!rows.length) return null
  return {
    labels: rows.map((r) => `${r.年份}${r.完整 ? '' : '*'}`),
    values: rows.map((r) => +(r.危机Alpha! * 100).toFixed(4)),
    colors: rows.map((r) => (r.危机Alpha! * 100 >= 85 ? cssVar('--red') : cssVar('--gold'))),
    main: +(((ca.value?.quadrant.alpha_ratio ?? 0)) * 100).toFixed(4),
  }
})

const caCostRows = computed(() => {
  const d = ca.value
  if (!d) return []
  const c = d.cost
  const n = d.strategy_name
  const signed = (v: number | null, digits: number) =>
    v === null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(digits)}`
  return [
    { 指标: '上涨周拖后腿比例', 数值: pct1(c.drag), 解读: `股票上涨时${n}为负的周次占比，属低β配置型策略的正常代价` },
    { 指标: '上涨周同步上涨比例', 数值: pct1(c.sync_up), 解读: `股票上涨时${n}跟随上涨的周次占比` },
    { 指标: '收益弹性比', 数值: num(c.elasticity, 2), 解读: `${n}上涨周均收益 / 股票上涨周均收益，值低说明不依赖股市β` },
    { 指标: '下尾相关（下跌周内）', 数值: signed(c.tail_corr, 2), 解读: '下跌情境下相关性为负，越跌越对冲' },
    { 指标: 'Q1分位相关（最差25%周）', 数值: signed(c.q1_corr, 3), 解读: '极端下跌时相关性为负，尾部对冲有效' },
  ]
})

const caDimRows = computed(() => (ca.value?.score.dimensions ?? []).map((x) => ({
  维度: x.维度,
  类型: x.类型,
  权重: `${(x.权重 * 100).toFixed(0)}%`,
  得分: num(x.得分, 1),
  评级: x.评级,
  贡献: num(x.贡献, 1),
})))
const caDimSeries = computed(() => {
  const dims = ca.value?.score.dimensions ?? []
  if (!dims.length) return null
  const sorted = [...dims].sort((a, b) => b.得分 - a.得分)
  return {
    names: sorted.map((x) => x.维度),
    types: sorted.map((x) => x.类型),
    values: sorted.map((x) => Math.max(x.得分, 3)),
    raw: sorted.map((x) => x.得分),
    colors: sorted.map((x) => CRISIS_SCORE_COLORS[x.评级] || scoreColor(x.评级)),
  }
})

const caDownRows = computed(() => (ca.value?.down_weeks ?? []).map((r) => ({
  日期: r.日期,
  基准: pctSigned(r.基准收益 ?? 0),
  策略: pctSigned(r.策略收益 ?? 0),
  超额: pctSigned(r.超额 ?? 0),
  分类: r.分类,
  color: CRISIS_COLORS[r.分类] || cssVar('--ink'),
})))

return {
  crisisAlphaSectionEl,
  recomputing,
  recomputeMsg,
  recomputeWarn,
  recomputeMsgClass,
  valRecomputing,
  valMsg,
  valWarn,
  evalRecomputing,
  evalMsg,
  evalWarn,
  caCollapsed,
  crisisAlpha,
  caStatus,
  validation,
  dataQuality,
  dqPeriods,
  dqMissingStocks,
  caSkipped,
  ca,
  caKpis,
  caPerfRows,
  caCatRows,
  caCondRows,
  caPie,
  caTop,
  caTopStat,
  caScatter,
  caEventRows,
  caEventStat,
  caMultiRows,
  caMultiSeries,
  caMonthRows,
  caBigDownRows,
  caMonthSeries,
  caCorrRows,
  caAnnualRows,
  caAnnualSeries,
  caCostRows,
  caDimRows,
  caDimSeries,
  caDownRows,
}
}
