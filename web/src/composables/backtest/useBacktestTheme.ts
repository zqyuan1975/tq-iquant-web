import { reactive } from 'vue'
import * as echarts from 'echarts'
import { useTheme } from '../useTheme'

/** 回测页主题色板与 echarts 主题工具（集中管理，切换主题时统一刷新色板）。 */
export function useBacktestTheme() {

function cssVar(name: string): string {
  if (typeof document === 'undefined') return '#000000'
  const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return val || '#000000'
}

function hexToRgba(hex: string, alpha: number): string {
  const r = parseInt(hex.slice(1, 3), 16)
  const g = parseInt(hex.slice(3, 5), 16)
  const b = parseInt(hex.slice(5, 7), 16)
  return `rgba(${r},${g},${b},${alpha})`
}

// 滚动均值（跳过空值，窗口按「最近 N 个有效样本」计），用于把逐日利用率锯齿
// 压成可读的趋势线。
function rollingMean(values: (number | null)[], window = 20): (number | null)[] {
  const out: (number | null)[] = []
  const buf: number[] = []
  let sum = 0
  for (const v of values) {
    if (v == null || !Number.isFinite(v)) {
      out.push(null)
      continue
    }
    buf.push(v)
    sum += v
    if (buf.length > window) sum -= buf.shift() as number
    out.push(Number((sum / buf.length).toFixed(2)))
  }
  return out
}

const { theme } = useTheme()

function deepMerge<T>(base: T, over: unknown): T {
  if (over === undefined) return base
  if (Array.isArray(over) || over === null || typeof over !== 'object') return over as T
  const out: Record<string, unknown> = Array.isArray(base)
    ? ([...(base as unknown[])] as unknown as Record<string, unknown>)
    : { ...(base as Record<string, unknown>) }
  for (const [k, v] of Object.entries(over as Record<string, unknown>)) {
    const b = out[k]
    out[k] = (b !== null && typeof b === 'object' && !Array.isArray(b)) ? deepMerge(b, v) : v
  }
  return out as T
}

function chartBase(): Record<string, unknown> {
  return {
    textStyle: { color: cssVar('--ink-soft') },
    legend: { textStyle: { color: cssVar('--ink-soft') } },
    xAxis: { axisLabel: { color: cssVar('--ink-soft') }, axisLine: { lineStyle: { color: cssVar('--line') } }, splitLine: { lineStyle: { color: cssVar('--line') } }, nameTextStyle: { color: cssVar('--ink-soft') } },
    yAxis: { axisLabel: { color: cssVar('--ink-soft') }, axisLine: { lineStyle: { color: cssVar('--line') } }, splitLine: { lineStyle: { color: cssVar('--line') } }, nameTextStyle: { color: cssVar('--ink-soft') } },
  }
}

function applyBase(option: Record<string, unknown>): Record<string, unknown> {
  const base: Record<string, unknown> = chartBase()
  const out: Record<string, unknown> = {
    ...option,
    textStyle: deepMerge(base.textStyle, option.textStyle),
  }
  for (const key of ['legend', 'xAxis', 'yAxis']) {
    if (out[key] === undefined) continue
    // 数组轴（多 yAxis 双轴/多 xAxis 网格）逐项注入主题基色；对象轴整体合并
    out[key] = Array.isArray(out[key])
      ? out[key].map((inst: unknown) => deepMerge(base[key], inst))
      : deepMerge(base[key], out[key])
  }
  return out
}

function setThemed(chart: echarts.ECharts | null, option: Record<string, unknown>) {
  chart?.setOption(applyBase(option))
}

function refreshThemeColors() {
  Object.assign(CRISIS_COLORS, crisisColors())
  SCORE_RATINGS.forEach((r) => { CRISIS_SCORE_COLORS[r] = scoreColor(r) })
  MR_STATE_COLORS.bull = cssVar('--red')
  MR_STATE_COLORS.bear = cssVar('--green')
  MR_STATE_COLORS.range = cssVar('--ink-soft')
  MR_STATE_COLORS.rebound = cssVar('--gold')
  STYLE_COLORS['大盘价值'] = cssVar('--blue')
  STYLE_COLORS['中小盘'] = cssVar('--green')
  STYLE_COLORS['科技成长'] = cssVar('--red')
  STYLE_COLORS['普涨'] = cssVar('--gold')
  STYLE_COLORS['普跌'] = cssVar('--ink-soft')
  STYLE_COLORS['无主线'] = cssVar('--ink-faint')
}

function crisisColors(): Record<string, string> {
  return {
    逆势上涨: cssVar('--red'), 跌得少: cssVar('--gold'), 跟着跌: hexToRgba(cssVar('--green'), 0.6), 跌更多: cssVar('--green'),
  }
}
const CRISIS_COLORS: Record<string, string> = reactive(crisisColors())
const SCORE_RATINGS = ['卓越', '优秀', '良好', '尚可', '偏弱']
const scoreColor = (rating: string): string => {
  const i = SCORE_RATINGS.indexOf(rating)
  return cssVar(`--score-${i >= 0 ? i + 1 : 5}`)
}
const CRISIS_SCORE_COLORS: Record<string, string> = reactive(
  Object.fromEntries(SCORE_RATINGS.map((r) => [r, scoreColor(r)]))
)
const CRISIS_CATS = ['逆势上涨', '跌得少', '跟着跌', '跌更多']
const MONTH_STATES = ['大涨', '小涨', '小跌', '大跌']


const MR_STATE_ORDER = ['bull', 'bear', 'range', 'rebound']
const MR_STATE_COLORS: Record<string, string> = reactive({
  bull: cssVar('--red'), bear: cssVar('--green'), range: cssVar('--ink-soft'), rebound: cssVar('--gold'),
})

const STYLE_LABEL_CN = ['大盘价值', '中小盘', '科技成长', '普涨', '普跌', '无主线']
const STYLE_COLORS: Record<string, string> = reactive({
  大盘价值: cssVar('--blue'), 中小盘: cssVar('--green'), 科技成长: cssVar('--red'),
  普涨: cssVar('--gold'), 普跌: cssVar('--ink-soft'), 无主线: cssVar('--ink-faint'),
})

return {
  cssVar,
  hexToRgba,
  rollingMean,
  theme,
  deepMerge,
  chartBase,
  applyBase,
  setThemed,
  refreshThemeColors,
  crisisColors,
  CRISIS_COLORS,
  SCORE_RATINGS,
  scoreColor,
  CRISIS_SCORE_COLORS,
  CRISIS_CATS,
  MONTH_STATES,
  MR_STATE_ORDER,
  MR_STATE_COLORS,
  STYLE_LABEL_CN,
  STYLE_COLORS,
}
}
