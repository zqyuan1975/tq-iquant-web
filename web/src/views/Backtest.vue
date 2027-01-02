<script setup lang="ts">
import { ref, reactive, computed, onMounted, onUnmounted, nextTick, watch } from 'vue'
import * as echarts from 'echarts'
import { useRoute } from 'vue-router'
import { useTdxGate } from '../composables/useTdxGate'
import {
  getBacktestRecords, getBacktestDetail, runBacktest, getPortfolios,
  deleteBacktestRecord, recomputeCrisisAlpha, recomputeMarketRegime,
  cancelBacktestRecord, precheckBacktestResume, resumeBacktestRecord,
  getBacktestResumeProgress, getBacktestRunProgress,
  recomputeRobustness, getStockPools, compareBacktestPools,
  recomputeValidation, recomputeEvaluation,
  compareBacktestRecords,
  replaySignals,
  sendUserBlock,
  listPairingPlans, createPairingPlan, evaluatePairingPlan,
  approvePairingPlan, deletePairingPlan, getPairingPlan,
  getPairingHealth, resumePairingHealth, retirePairingHealth,
  getPairingEligibility,
  listBacktestRunGroups, getBacktestRunGroup,
  getBacktestRunGroupAggregate, cancelBacktestRunGroup,
  deleteBacktestRunGroup,
  runMultiBacktest,
} from '../api'
import type {
  BacktestResumePrecheck, BacktestResumeResult, BacktestResumeProgress,
  BacktestRunProgress,
  BacktestRecordItem, BacktestDetailItem, PortfolioItem,
  BacktestCompareResult,
  BacktestCompareItem,
  SignalReplayResult,
  BacktestEvaluationItem, DecisionSummaryItem, DecisionEventItem,
  CrisisAlphaBenchmarkResolution,
  MarketRegimeData, MarketRegimeStateRow,
  StyleBlock, DispersionBlock, ExposureBlock,
  IndustryAttributionBlock, IndustryHitRatePeriod,
  RobustnessBlock, RobustWindow, RobustSensitivityRow,
  BacktestGateResult, AcceptanceResult,
  PairingPlanSummary, PairingPlanDetail, PairingHealthHistory,
  PairingEligibility,
  BacktestRunGroupSummary, BacktestRunGroupDetail, BacktestRunGroupAggregate,
} from '../api'
import { gateLabel } from '../utils/liveEvents'
import { pairScopeLabel, pairPlanStatusLabel, pairEvalStatusLabel, pairEdgeStatusLabel, pairHealthStatusLabel, capitalQuotaStatusLabel } from '../utils/uiLabels'
import { deriveBlockCode } from '../utils/blockCode'
import { MARKET_GATE_OVERRIDES } from '../utils/marketGate'
import PageHeader from '../components/PageHeader.vue'
import BacktestCases from './BacktestCases.vue'
import ParameterGuide from '../components/ParameterGuide.vue'
import PitCoverageHint from '../components/PitCoverageHint.vue'
import { fmtMoney, fmtPrice, fmtQty, fmtPct, fmtSignedPct } from '../utils/format'
import { useTable } from '../composables/useTable'
import TableToolbar from '../components/TableToolbar.vue'
import TablePager from '../components/TablePager.vue'
import { onNavReselect } from '../utils/navReselect'
import { gatePauseText } from '../utils/tqGatePause'
import { shanghaiToday } from '../utils/shanghaiDate'
import { useBacktestTheme } from '../composables/backtest/useBacktestTheme'
import { useBacktestFormat } from '../composables/backtest/useBacktestFormat'
import { useBacktestCapitalPool } from '../composables/backtest/useBacktestCapitalPool'
import { useCrisisAlpha } from '../composables/backtest/useCrisisAlpha'
import { useBacktestRobustness } from '../composables/backtest/useBacktestRobustness'
import { useBacktestMetrics, type BoxStatRow, type ExitFill } from '../composables/backtest/useBacktestMetrics'

const { cssVar, hexToRgba, rollingMean, theme, setThemed, refreshThemeColors, scoreColor, CRISIS_COLORS, CRISIS_SCORE_COLORS, CRISIS_CATS, MONTH_STATES, MR_STATE_ORDER, MR_STATE_COLORS, STYLE_LABEL_CN, STYLE_COLORS } = useBacktestTheme()
const { pct, num, pct1, pctSigned, wan, lastVal, fmtCorr, valueClass, lossTone, fillRateTone, winRateTone, errMsg } = useBacktestFormat()
const records = ref<BacktestRecordItem[]>([])
const portfolios = ref<PortfolioItem[]>([])
const loading = ref(true)
// 分钟级口径提示只在存在分钟周期策略时显示（与 Portfolios/LiveSessions 口径一致）
const MINUTE_PERIODS = ['1m', '5m', '15m', '30m', '1h']
const hasMinutePeriod = computed(() =>
  portfolios.value.some(p => (p.strategies || []).some(s => MINUTE_PERIODS.includes(s.period))),
)
// 分钟级口径提示（2026-12-25）：与实盘页「提示」条同形态——一行摘要 + 可展开正文，
// 展开状态落 localStorage（backtest.minuteParityOpen），刷新后保持。
const MINUTE_PARITY_OPEN_KEY = 'backtest.minuteParityOpen'
function readMinuteParityOpen(): boolean {
  try { return localStorage.getItem(MINUTE_PARITY_OPEN_KEY) === '1' } catch { return false }
}
const minuteParityOpen = ref(readMinuteParityOpen())
function toggleMinuteParity(): void {
  minuteParityOpen.value = !minuteParityOpen.value
  try {
    localStorage.setItem(MINUTE_PARITY_OPEN_KEY, minuteParityOpen.value ? '1' : '0')
  } catch { /* 无痕/配额异常：仅本次会话内存生效 */ }
}

// ===== 发起弹窗 =====
const showForm = ref(false)
const showBacktestGuide = ref(false)
// 参数设定使用指南：与组合编辑弹窗内联面板同一组件、同一内容
const showParamGuide = ref(false)
const submitting = ref(false)
// 基础回测进度弹窗（POST 同步等待期轮询后端进程内进度，保留原同步返回契约）
const runProgress = ref<BacktestRunProgress | null>(null)
const runProgressCanceling = ref(false)
let runProgressTimer: ReturnType<typeof setInterval> | null = null
// TQ 通道闸：交易时段后台重任务（P2）被后端直接拒绝 → 提前置灰并说明原因
const { p2Blocked: tqP2Blocked, p2Reason: tqP2Reason, refresh: refreshTqGate } = useTdxGate()
// 高级选项默认折叠；但面板内四项默认勾选（IS/OOS 门槛 0.3 / 费用预留 / 自适应滑点 / 成交量约束）。
// 2026-12-18 用户裁定：这四项代表更贴近实盘的 run 级口径，仍可在弹窗内逐项取消。
// 注意（2026-12-24）：这里的默认值只代表「UI 默认」，与后端 BacktestRequest 的
// API 缺省不同（is_oos_gate_enabled=True/ratio=0.3 vs API False/0.5；三项成本开关
// UI 显式 True vs API None/False）。UI 每次都会显式下发这些值，脚本直连 API 时
// 不传就是 API 缺省——两入口口径不同，比较结果前先确认实际生效值（快照
// params_snapshot.cost_caliber 会写明来源）。后端默认值属产品默认语义，勿改。
const showAdvanced = ref(false)
const form = ref({ portfolio_strategy_id: 0, name: '', start_date: '', end_date: '', dividend_mode: 'exact', evaluation_profile: 'absolute', is_oos_gate_enabled: true, oos_gate_min_ratio: 0.3, fee_reserve_enabled: true, bond_t0_enabled: false, bond_lot_enabled: false, adaptive_slippage_enabled: true as boolean | undefined, slippage_impact_coef: undefined as string | undefined, volume_limit_enabled: true as boolean | undefined, volume_limit_ratio: undefined as string | undefined, equity_cap: undefined as string | undefined, capacity_model: '' as '' | 'linear' | 'sqrt', capacity_impact_k: '0.1' as string, capacity_daily_ratio_small: '' as string, capacity_daily_ratio_large: '' as string, capacity_5d_ratio_small: '' as string, capacity_5d_ratio_large: '' as string, capacity_large_turnover: '' as string, capacity_impact_base: '' as string, capacity_impact_cap: '' as string, capacity_slice_ttl_bars: '' as string, capacity_volume_caliber: '' as '' | 'prev5d_avg' | 'same_day_bar', liquidity_caliber: '' as '' | 'same_day_bar' | 'prev5d_avg', slippage_caliber: '' as '' | 'same_day_bar' | 'prev5d_avg', max_order_amount: undefined as string | undefined, daily_close_peak_enabled: false, limit_fill_enabled: false, daily_participation_enabled: '' as '' | 'on' | 'off', daily_participation_ratio: 10 as number | undefined, participation_bar_share: 0.4 as number | undefined, participation_bar_volume_factor: 1 as number | undefined, intraday_granularity: '5m' as '5m' | '1m', participation_max_days: 2, participation_min_slice_amount: 20000, participation_zero_volume_policy: '' as '' | 'fallback_open' | 'reject', pool_pit_enabled: '' as '' | 'on' | 'off', daily_loss_basis: '' as '' | 'equity' | 'initial', exit_mode: 'live' as 'live' | 'signal' | 'trailing' | 'hybrid', time_stop_bars: undefined as string | undefined, market_gate_enabled: '' as '' | 'true' | 'false', industry_override: '' as '' | 'ab' | 'off' | 'all_relief' | 'all_strict', open_rank_mode: '' as '' | 'code_order' | 'random' | 'industry' | 'signal_strength', loan_model_plan: undefined as Record<string, unknown> | undefined, pairing_plan_id: undefined as number | undefined })

// 发起弹窗内的同口径提示：只按「本次所选组合」判定，避免弹窗里看到与所选无关的告警
const formHasMinutePeriod = computed(() => {
  const p = portfolios.value.find(x => x.id === form.value.portfolio_strategy_id)
  return (p?.strategies || []).some(s => MINUTE_PERIODS.includes(s.period))
})

// 容量上限最小建议量级（防呆）：须大于初始资金 × 1%，否则单笔 1% 开仓买不起 1 手
const formEquityCapFloor = computed(() => {
  const p = portfolios.value.find(x => x.id === form.value.portfolio_strategy_id)
  const init = Number(p?.initial_capital || 0)
  return init > 0 ? Math.ceil(init * 0.01) : 0
})

// 行业门控 run 级覆盖预设（2026-11-22）：仅本次回测生效，不写组合配置。
// 组合级长期开关在「组合策略 → 编辑 → 行业门控」里配置。
const INDUSTRY_OVERRIDES = [
  { value: '', label: '跟随组合设置（默认）' },
  { value: 'ab', label: '本次 A+B（推荐）' },
  { value: 'off', label: '本次全部关闭' },
  { value: 'all_relief', label: '本次全开：relief' },
  { value: 'all_strict', label: '本次全开：strict' },
]
const INDUSTRY_PRESETS: Record<string, Record<string, unknown>> = {
  ab: {
    industry_gate_mode: 'industry_relief', industry_rank_enabled: true,
    industry_max_per_industry: 2, industry_weight_enabled: false,
    industry_overbought_block: false, industry_trail_tighten_enabled: false,
    industry_trail_tighten_ratio: 0.015, industry_bear_reduce_ratio: 0,
  },
  off: {
    industry_gate_mode: 'off', industry_rank_enabled: false,
    industry_max_per_industry: 2, industry_weight_enabled: false,
    industry_overbought_block: false, industry_trail_tighten_enabled: false,
    industry_trail_tighten_ratio: 0.015, industry_bear_reduce_ratio: 0,
  },
  all_relief: {
    industry_gate_mode: 'industry_relief', industry_rank_enabled: true,
    industry_max_per_industry: 2, industry_weight_enabled: true,
    industry_overbought_block: true, industry_trail_tighten_enabled: true,
    industry_trail_tighten_ratio: 0.015, industry_bear_reduce_ratio: 0.3,
  },
  all_strict: {
    industry_gate_mode: 'industry_strict', industry_rank_enabled: true,
    industry_max_per_industry: 2, industry_weight_enabled: true,
    industry_overbought_block: true, industry_trail_tighten_enabled: true,
    industry_trail_tighten_ratio: 0.015, industry_bear_reduce_ratio: 0.3,
  },
}

function industryOverrideHint(v: string): string {
  if (v === 'ab') return '本次 A+B：relief 放行 + 跨策略排序（同行业上限 2）；权重/超买/收紧止损/空头减仓保持关闭。仅本次回测生效。'
  if (v === 'off') return '本次全部关闭：不读取行业数据，行为与旧版一致；组合级设置保持不变。'
  if (v === 'all_relief') return '本次全开：relief 放行 + 跨策略排序（同行业上限 2）+ 强度权重 + 超买停开仓 + 转空收紧止损 1.5% + 行业空头减仓 30%。'
  if (v === 'all_strict') return '本次全开（strict）：行业非多头一律拦，其余同上。'
  return ''
}

// 开仓名额分配口径（P0，2026-12-07）：同一 bar 多个 OPEN 候选抢有限名额时按什么顺序发。
// 组合级长期设置在「组合策略 → 编辑 → 行业门控」；此处仅本次回测临时覆盖。
const OPEN_RANK_OVERRIDES = [
  { value: '', label: '跟随组合设置（默认）' },
  { value: 'code_order', label: '到达顺序（池内代码升序，确定性）' },
  { value: 'random', label: '随机（固定种子，可复现）' },
  { value: 'industry', label: '行业强弱排序' },
  { value: 'signal_strength', label: '信号强度排序（新）' },
]
function openRankHint(v: string): string {
  if (v === 'code_order') return '按池内代码升序「先到先得」：确定性口径，重跑一百次仍是同一批股票，不是真随机。它可作为对照臂，但不是「旧结果逐笔复现」——名额计数（同 bar 已分配也占名额、被拒可回补）与订单统一后置本身就会改变成交集合。'
  if (v === 'random') return '固定种子打散：同一池/同一信号下每次抽到同一批股票（可复现），适合作为「选择偏差」的随机对照臂。'
  if (v === 'industry') return '按行业领先天数 → 行业强度 → 个股信号持续天数 → 信号时间 → 代码排序；行业数据不可用时退化为「信号天数 → 代码」（确定性，不是随机）。本档会自动取行业日线。'
  if (v === 'signal_strength') return '按个股信号持续天数 → 行业领先天数 → 行业强度 → 信号时间 → 代码排序：信号越持久越优先，行业仅作次级仲裁（不决定主序）。行业数据不可用时退化为「信号天数 → 时间 → 代码」（确定性，不是随机）。本档会自动取行业日线。'
  return ''
}

// run 级 industry_settings 覆盖载荷：预设 + 名额分配口径（'' 不提交，跟随组合）
const industrySettingsPayload = computed<Record<string, unknown> | null>(() => {
  const out: Record<string, unknown> = {}
  if (form.value.industry_override) Object.assign(out, INDUSTRY_PRESETS[form.value.industry_override])
  if (form.value.open_rank_mode) out.open_rank_mode = form.value.open_rank_mode
  return Object.keys(out).length ? out : null
})
const gateBanner = ref<BacktestGateResult | null>(null)

// ===== 详情视图 =====
const currentRecord = ref<BacktestRecordItem | null>(null)
const detail = ref<BacktestDetailItem | null>(null)
const errorMsg = ref('')
const acceptanceProfile = ref<'absolute' | 'relative'>('absolute')
const acceptance = computed<AcceptanceResult | null>(() => detail.value?.acceptance ?? null)
const showAcceptance = ref(false)
// 资金池只读专题（额度推导 / 评估补充 / 门控时间轴）默认折叠
const capitalPoolCollapsed = ref(true)

// 报告头口径标记：容量模型 / 流动性 / 滑点三维度，任一为旧即提示不可混比
const caliberV1 = computed(() => (detail.value?.capacity_model_version || 'v1') === 'v1')
// 名额分配口径（P0，2026-12-07）：本条记录「同一 bar 谁拿名额」用的是哪一档。
// 旧记录没有 open_rank 块 → 显示「旧口径（未记录）」并按旧口径着色（不可混比）。
const openRankLabel = computed(() => {
  const m = detail.value?.open_rank_mode
  if (m === 'code_order') return '代码升序（原口径）'
  if (m === 'random') return '随机（固定种子）'
  if (m === 'industry') return '行业强弱排序'
  if (m === 'signal_strength') return '信号强度排序'
  return '旧口径（未记录）'
})
// 回测退出模式（run 级）：报告头显式展示，跨模式结果不可直接混比。
// 只影响个股退出风控；最大持仓、单票仓位、资金比例、组合熔断、门控、T+1 等均不变。
const EXIT_MODE_LABEL: Record<string, string> = {
  live: 'live · 完整风控（止损/止盈/移动止损，与实盘一致）',
  signal: 'signal · 关全部风控，固定持有',
  trailing: 'trailing · 仅移动止损',
  hybrid: 'hybrid · 三段风控 + 时间止损',
}
const EXIT_MODE_TIP: Record<string, string> = {
  live: '与实盘逐字一致：止损/止盈/移动止损三段个股退出风控全开，无时间止损。',
  signal: '关闭全部价格风控，仅按固定持有交易日数（时间止损）退出，用于测信号 alpha 衰减；最大持仓、单票仓位、资金比例、组合熔断、门控、T+1 等约束均不变。',
  trailing: '只保留移动止损一段个股退出风控，不含止损/止盈/时间止损。',
  hybrid: '止损/止盈/移动止损三段风控 + 固定持有交易日数（时间止损）同时生效。',
}
// 退出模式下拉的唯一选项源（发起弹窗 + 多组合弹窗共用）：两处各写一份
// <option> 时取值/文案迟早漂移，而取值漂移会静默落进 params_snapshot。
const EXIT_MODE_OPTIONS = [
  { value: 'live', label: 'live 完整风控（与实盘一致，默认）' },
  { value: 'signal', label: 'signal 关风控固定持有' },
  { value: 'trailing', label: 'trailing 仅移动止损' },
  { value: 'hybrid', label: 'hybrid 完整风控 + 时间止损' },
]
const exitMode = computed(() => detail.value?.exit_mode || 'live')
const exitModeLabel = computed(() => {
  const bars = detail.value?.time_stop_bars
  const base = EXIT_MODE_LABEL[exitMode.value] || `${exitMode.value} · 未知模式`
  return (exitMode.value === 'signal' || exitMode.value === 'hybrid') && bars
    ? `${base} ${bars} 交易日` : base
})
const exitModeTip = computed(() => EXIT_MODE_TIP[exitMode.value] || '')
const caliberOldDims = computed<string[]>(() => {
  const d = detail.value
  if (!d) return []
  const dims: string[] = []
  if (caliberV1.value) dims.push('容量模型 v1')
  if (d.liquidity_caliber !== 'prev5d_avg') dims.push('流动性旧')
  if (d.slippage_caliber !== 'prev5d_avg') dims.push('滑点旧')
  return dims
})

// 策略生效定量口径：从 params_snapshot 冻结值静态估算「实际生效单笔金额 / 逻辑最大只数」，
// 让 n×sr 与 capital_ratio 错配时用户无需从决策事件倒推。实际运行还受动态净值、
// 现金/敞口闸、单笔上限与实盘集中度约束，故仅为配置层面口径。
const strategySizingText = computed<string>(() => {
  const snap = detail.value?.params_snapshot
  const rows = snap?.strategies
  if (!Array.isArray(rows) || !rows.length) return ''
  const capital = Number(snap?.initial_capital || 0)
  if (!(capital > 0)) return ''
  const maxHold = Number(snap?.max_holdings || 0)
  return rows.map((s: any, i: number) => {
    const cr = Number(s.capital_ratio ?? 0)
    const n = Number(s.max_positions ?? 0)
    const sr = Number(s.single_open_ratio ?? 0)
    const fund = cr * capital
    let perOrder = sr * fund
    if (s.max_order_amount != null && Number(s.max_order_amount) > 0) {
      perOrder = Math.min(perOrder, Number(s.max_order_amount))
    }
    if (s.max_order_pct_equity != null && Number(s.max_order_pct_equity) > 0) {
      perOrder = Math.min(perOrder, Number(s.max_order_pct_equity) * fund)
    }
    const logic = sr > 0 ? Math.floor(cr / sr + 1e-9) : 0
    const effective = Math.min(n, logic, maxHold > 0 ? maxHold : n)
    return `策略${i + 1} 单笔≈${fmtMoney(perOrder)} / 逻辑≤${effective}只（${n}仓×${(sr * 100).toFixed(1)}%）`
  }).join('；')
})

// 时点股票池标签：开了但没历史区间 = 引擎全程 fail-open，结果等同旧口径；
// 覆盖起点晚于回测开始日 = 起点到覆盖日之间同样回落当前成分，必须显式提示。
const pitTimelineText = computed<string>(() => {
  const pit = detail.value?.pool_timeline
  if (!pit) return '未记录'
  if (!pit.enabled) return '关'
  const n = pit.interval_count || 0
  if (!n) return '未生效（无历史成分，等同旧口径）'
  const start = detail.value?.record?.start_date
  const cov = pit.coverage_from
  // 成分口径（2026-12-24/25）：complete=纳入/调出日齐全；tq_snapshot=TQ 指数块
  // 反推（同步日开区间、消失日闭合）；month_end_snapshot=月末快照反推（调样日
  // 存在时滞，是已知代价而非未知）；in_date_only=只有纳入日（已调出的老成分仍
  // 按在池处理）；其余（含老记录缺键）才是口径未知。
  const q = pit.quality === 'complete' ? '，完整区间'
    : pit.quality === 'tq_snapshot' ? '，TQ 同步推算（按同步日开区间、消失日闭合）'
    : pit.quality === 'month_end_snapshot' ? '，月末快照推算（调样日存在时滞）'
    : pit.quality === 'in_date_only' ? '，仅纳入日'
    : '，口径未知'
  if (cov && start && cov > start) return `开（${n} 段${q}，覆盖自 ${cov}）`
  return `开（${n} 段${q}）`
})

const { gateRelease, gateReleaseStatusText, gateReleaseReasonText, gateReleaseGateText, gateReleaseEvents, capitalDerive, capitalDeriveLoading, capitalDeriveError, capitalDeriveNotDerivable, capitalBindingLabel, loadCapitalDerive, utilization, utilizationLoading, utilizationError, loadUtilization, outlets, outletsLoading, outletsError, outletsDisabled, outletEvaluations, outletEvaluating, outletEvalError, loadOutlets, evaluateOutlet, outletCodesText, ratioText } = useBacktestCapitalPool({ detail, currentRecord, errMsg })
// echarts 实例（净值 + 回撤 + 资金效率双口径）
const equityChartEl = ref<HTMLDivElement | null>(null)
const drawdownChartEl = ref<HTMLDivElement | null>(null)
const capitalCaliberEl = ref<HTMLDivElement | null>(null)
let equityChart: echarts.ECharts | null = null
let drawdownChart: echarts.ECharts | null = null
let capitalCaliberChart: echarts.ECharts | null = null

// 收益分布图（heatmap + box×2 + bar）
const monthlyHeatEl = ref<HTMLDivElement | null>(null)
const dailyBoxEl = ref<HTMLDivElement | null>(null)
const monthlyBoxEl = ref<HTMLDivElement | null>(null)
const annualBarEl = ref<HTMLDivElement | null>(null)
let monthlyHeatChart: echarts.ECharts | null = null
let dailyBoxChart: echarts.ECharts | null = null
let monthlyBoxChart: echarts.ECharts | null = null
let annualBarChart: echarts.ECharts | null = null

const { crisisAlphaSectionEl, recomputing, recomputeMsg, recomputeWarn, recomputeMsgClass, valRecomputing, valMsg, valWarn, evalRecomputing, evalMsg, evalWarn, caCollapsed, crisisAlpha, caStatus, validation, dataQuality, dqPeriods, dqMissingStocks, caSkipped, ca, caKpis, caPerfRows, caCatRows, caCondRows, caPie, caTop, caTopStat, caScatter, caEventRows, caEventStat, caMultiRows, caMultiSeries, caMonthRows, caBigDownRows, caMonthSeries, caCorrRows, caAnnualRows, caAnnualSeries, caCostRows, caDimRows, caDimSeries, caDownRows } = useCrisisAlpha({ detail, currentRecord, cssVar, num, pct1, pctSigned, scoreColor, CRISIS_COLORS, CRISIS_SCORE_COLORS, CRISIS_CATS, MONTH_STATES })
// ===== 模块十二：下跌周明细交互 =====
const caDownTable = useTable(
  computed(() => caDownRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '分类' },
    columns: [
      { key: '日期', label: '日期', sortable: true },
      { key: '基准', label: '基准', sortable: true, sortValue: (r: any) => parseFloat(String(r.基准).replace('%', '')) },
      { key: '策略', label: '策略', sortable: true, sortValue: (r: any) => parseFloat(String(r.策略).replace('%', '')) },
      { key: '超额', label: '超额', sortable: true, sortValue: (r: any) => parseFloat(String(r.超额).replace('%', '')) },
      { key: '分类', label: '分类', searchable: true },
    ],
    filters: [
      { kind: 'select', key: '分类', label: '分类', get: (r: any) => r.分类,
        options: () => Array.from(new Set(caDownRows.value.map((r: any) => r.分类).filter(Boolean)))
          .map((v: any) => ({ value: v, label: v })) },
      { kind: 'dateRange', key: '日期', label: '时间', get: (r: any) => String(r.日期).slice(0, 10) },
      { kind: 'numRange', key: '超额', label: '超额%', get: (r: any) => parseFloat(String(r.超额).replace('%', '')) },
    ],
  },
)

function caBenchmarkWarnText(br: CrisisAlphaBenchmarkResolution): string {
  const used = br.benchmark_name
  const live = br.live_benchmark_name
  const stored = br.stored_benchmark_code && br.stored_benchmark_code !== br.benchmark_code
    ? `（记录原为「${br.stored_benchmark_name || br.stored_benchmark_code}」）`
    : ''
  return br.from_snapshot
    ? `⚠️ 组合策略基准现为「${live}」，本次按回测快照基准「${used}」重算${stored}`
    : `⚠️ 该记录无参数快照，组合策略基准现为「${live}」，本次按记录原基准「${used}」重算${stored}`
}

async function recomputeCa() {
  const id = currentRecord.value?.id
  if (!id) return
  recomputing.value = true
  recomputeMsg.value = ''
  recomputeWarn.value = false
  try {
    const res = await recomputeCrisisAlpha(id)
    const base = res.status === 'completed'
      ? '重新计算完成'
      : `重新计算未完成：${res.error || res.status}`
    const br = res.benchmark_resolution
    recomputeWarn.value = !!br?.mismatch
    recomputeMsg.value = recomputeWarn.value && br
      ? `${base} ｜ ${caBenchmarkWarnText(br)}`
      : base
    detail.value = await getBacktestDetail(id, acceptanceProfile.value)
    await nextTick()
    initCharts()
  } catch (e) {
    recomputeWarn.value = false
    recomputeMsg.value = `重新计算失败：${errMsg(e)}`
  } finally {
    recomputing.value = false
  }
}

async function onRecomputeValidation() {
  const id = currentRecord.value?.id
  if (!id || valRecomputing.value) return
  valRecomputing.value = true
  valMsg.value = ''
  valWarn.value = false
  try {
    const res = await recomputeValidation(id)
    valWarn.value = res.status !== 'ok'
    valMsg.value = res.status === 'ok'
      ? '验证结论已重算'
      : `重算未完成：${res.error || res.status}`
    detail.value = await getBacktestDetail(id, acceptanceProfile.value)
  } catch (e) {
    valWarn.value = true
    valMsg.value = `重算失败：${errMsg(e)}`
  } finally {
    valRecomputing.value = false
  }
}

async function onRecomputeEvaluation() {
  const id = currentRecord.value?.id
  if (!id || evalRecomputing.value) return
  evalRecomputing.value = true
  evalMsg.value = ''
  evalWarn.value = false
  try {
    const res = await recomputeEvaluation(id)
    evalWarn.value = res.status !== 'ok'
    evalMsg.value = res.status === 'ok'
      ? '评估已重算'
      : `重算未完成：${res.error || res.status}`
    detail.value = await getBacktestDetail(id, acceptanceProfile.value)
  } catch (e) {
    evalWarn.value = true
    evalMsg.value = `重算失败：${errMsg(e)}`
  } finally {
    evalRecomputing.value = false
  }
}

function initCrisisAlphaCharts() {
  if (!ca.value) return
  initCaNavChart()
  initCaPieChart()
  initCaTopChart()
  initCaScatterChart()
  initCaMultiChart()
  initCaMonthChart()
  initCaCorrChart()
  initCaAnnualChart()
  initCaDimChart()
}

function initCaNavChart() {
  if (!caNavEl.value || !ca.value) return
  const d = ca.value
  const nav = d.nav
  // 组合名与基准名可能完全相同（如组合「中证500」+ 基准也选中证500），此时两条
  // 曲线的图例与 tooltip 都显示同一名称无法区分 → 同名时补角色后缀。
  const sName = d.strategy_name === d.benchmark_name
    ? `${d.strategy_name}（策略）` : d.strategy_name
  const bName = d.strategy_name === d.benchmark_name
    ? `${d.benchmark_name}（基准）` : d.benchmark_name
  caNavChart?.dispose()
  caNavChart = echarts.init(caNavEl.value)
  const mark = nav.shade_spans.length
    ? [{
        silent: true,
        itemStyle: { color: hexToRgba(cssVar('--red'), 0.08) },
        data: nav.shade_spans.map(([s, e]) => [{ xAxis: s }, { xAxis: e }]),
      }]
    : undefined
  setThemed(caNavChart, {
    tooltip: {
      trigger: 'axis',
      // 四位小数：净值口径到 0.1bp 足够，原始浮点（15 位）不可读
      formatter: (ps: any[]) => {
        const head = ps?.[0]?.axisValueLabel ?? ps?.[0]?.name ?? ''
        const rows = (ps || []).map((p) => {
          const v = typeof p.value === 'number' ? p.value.toFixed(4) : '—'
          return `${p.marker}${p.seriesName}：<b>${v}</b>`
        })
        return [head, ...rows].join('<br/>')
      },
    },
    legend: { data: [sName, bName], bottom: 0 },
    grid: { left: 56, right: 56, bottom: 34, top: 40, containLabel: true },
    xAxis: { type: 'category', data: nav.dates, boundaryGap: false },
    // 双轴：策略累计净值左轴；基准独立右轴（策略收益水平高时基准同轴会被压平）
    yAxis: [
      {
        type: 'value', name: '累计净值(起点=1.0)', scale: true,
        axisLabel: { formatter: (v: number) => v.toFixed(2) },
        splitLine: { lineStyle: { type: 'dashed' } },
      },
      {
        type: 'value', name: d.benchmark_name, scale: true, position: 'right',
        axisLabel: { formatter: (v: number) => v.toFixed(2) },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: sName, type: 'line', data: nav.strategy, smooth: true, symbol: 'none',
        lineStyle: { color: cssVar('--red'), width: 2.2 }, itemStyle: { color: cssVar('--red') },
        markArea: mark,
        markLine: {
          silent: true, symbol: 'none', label: { show: false },
          lineStyle: { color: cssVar('--ink-faint'), type: 'dashed' },
          data: [{ yAxis: 1 }],
        },
      },
      {
        name: bName, type: 'line', data: nav.benchmark, smooth: true, symbol: 'none',
        yAxisIndex: 1,
        lineStyle: { color: cssVar('--blue'), width: 1.8 }, itemStyle: { color: cssVar('--blue') },
      },
    ],
  })
}

function initCaPieChart() {
  if (!caPieEl.value || !caPie.value) return
  const p = caPie.value
  caPieChart?.dispose()
  caPieChart = echarts.init(caPieEl.value)
  const total = p.values.reduce((a, b) => a + b, 0) || 1
  const names = p.labels.map((lb) => String(lb).split('  ')[0])
  const pctByName: Record<string, string> = {}
  names.forEach((nm, i) => {
    pctByName[nm] = `${((p.values[i] / total) * 100).toFixed(1)}%`
  })
  const center: [string, string] = ['30%', '50%']
  setThemed(caPieChart, {
    tooltip: { trigger: 'item', formatter: '{b}: {c}周' },
    legend: {
      orient: 'vertical', right: 12, top: 'center',
      icon: 'roundRect', itemWidth: 15, itemHeight: 15, itemGap: 16,
      textStyle: { fontSize: 13, color: cssVar('--ink-soft') },
      formatter: (name: string) => `${name}   ${pctByName[name] ?? ''}`,
    },
    series: [{
      type: 'pie',
      radius: ['48%', '80%'],
      center,
      sort: false,
      itemStyle: { borderColor: cssVar('--chart-bg'), borderWidth: 2 },
      label: { show: false },
      labelLine: { show: false },
      data: names.map((nm, i) => ({
        name: nm, value: p.values[i], itemStyle: { color: p.colors[i] },
      })),
    }],
    title: [
      {
        text: `${p.alpha}%`, left: center[0], top: '38%',
        textAlign: 'center', textVerticalAlign: 'middle', padding: 0,
        textStyle: { fontSize: 30, fontWeight: 800, color: cssVar('--red') },
      },
      {
        text: '危机Alpha', left: center[0], top: '56%',
        textAlign: 'center', textVerticalAlign: 'middle', padding: 0,
        textStyle: { fontSize: 13, color: cssVar('--ink') },
      },
    ],
  })
}

function initCaTopChart() {
  if (!caTopEl.value || !caTop.value) return
  const t = caTop.value
  caTopChart?.dispose()
  caTopChart = echarts.init(caTopEl.value)
  setThemed(caTopChart, {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { data: ['基准周收益', '策略周收益'], top: 0 },
    grid: { left: 52, right: 24, bottom: 40, top: 40, containLabel: true },
    xAxis: { type: 'category', data: t.labels },
    yAxis: { type: 'value', name: '周收益(%)' },
    series: [
      { name: '基准周收益', type: 'bar', data: t.b, barMaxWidth: 20, itemStyle: { color: cssVar('--green') },
        label: { show: true, position: 'bottom', fontSize: 10, formatter: (x: any) => Number(x.value).toFixed(1) },
        markLine: {
          silent: true, symbol: 'none', label: { show: false },
          lineStyle: { color: cssVar('--ink-soft'), width: 1 },
          data: [{ yAxis: 0 }],
        } },
      { name: '策略周收益', type: 'bar', data: t.s, barMaxWidth: 20, itemStyle: { color: cssVar('--red') },
        label: { show: true, position: 'top', fontSize: 10, formatter: (x: any) => Number(x.value).toFixed(2) } },
    ],
  })
}

function initCaScatterChart() {
  if (!caScatterEl.value || !caScatter.value) return
  const sc = caScatter.value
  if (!sc.length) return
  caScatterChart?.dispose()
  caScatterChart = echarts.init(caScatterEl.value)
  const shortName = ca.value && ca.value.strategy_name.length > 7
    ? `${ca.value.strategy_name.slice(0, 7)}…`
    : (ca.value?.strategy_name || '')
  setThemed(caScatterChart, {
    tooltip: {
      trigger: 'item',
      formatter: (x: any) => `${x.seriesName}<br/>基准周收益 ${x.value[0]}%<br/>策略周收益 ${x.value[1]}%`,
    },
    legend: { orient: 'vertical', right: 12, top: 40, textStyle: { fontSize: 12 } },
    grid: { left: 58, right: 110, bottom: 40, top: 40, containLabel: true },
    xAxis: { type: 'value', name: '基准周收益(%)', scale: true, splitLine: { lineStyle: { type: 'dashed' } } },
    yAxis: { type: 'value', name: '策略周收益(%)', scale: true, splitLine: { lineStyle: { type: 'dashed' } } },
    series: sc.map((s, i) => ({
      name: s.name, type: 'scatter', data: s.data, symbolSize: 8,
      itemStyle: { color: s.color, opacity: 0.78 },
      markLine: i === 0 ? {
        silent: true, symbol: 'none', label: { show: false },
        lineStyle: { color: cssVar('--ink-soft'), width: 1.2 },
        data: [{ xAxis: 0 }, { yAxis: 0 }],
      } : undefined,
    })),
    graphic: [
      { type: 'text', left: 60, top: 46, style: { text: `危机Alpha\n（股跌+${shortName}涨）`, fill: cssVar('--red'), fontSize: 12 } },
      { type: 'text', right: 150, top: 46, style: { text: '同涨', fill: cssVar('--gold'), fontSize: 12 } },
      { type: 'text', left: 60, bottom: 50, style: { text: '同跌', fill: cssVar('--blue'), fontSize: 12 } },
      { type: 'text', right: 130, bottom: 50, style: { text: `股涨+${shortName}跌`, fill: cssVar('--green'), fontSize: 12 } },
    ],
  })
}

const caNavEl = ref<HTMLDivElement | null>(null)
const caPieEl = ref<HTMLDivElement | null>(null)
const caTopEl = ref<HTMLDivElement | null>(null)
const caScatterEl = ref<HTMLDivElement | null>(null)
const caMultiEl = ref<HTMLDivElement | null>(null)
const caMonthEl = ref<HTMLDivElement | null>(null)
const caCorrEl = ref<HTMLDivElement | null>(null)
const caAnnualEl = ref<HTMLDivElement | null>(null)
const caDimEl = ref<HTMLDivElement | null>(null)
let caNavChart: echarts.ECharts | null = null
let caPieChart: echarts.ECharts | null = null
let caTopChart: echarts.ECharts | null = null
let caScatterChart: echarts.ECharts | null = null
let caMultiChart: echarts.ECharts | null = null
let caMonthChart: echarts.ECharts | null = null
let caCorrChart: echarts.ECharts | null = null
let caAnnualChart: echarts.ECharts | null = null
let caDimChart: echarts.ECharts | null = null

function initCaMultiChart() {
  if (!caMultiEl.value || !caMultiSeries.value) return
  const m = caMultiSeries.value
  caMultiChart?.dispose()
  caMultiChart = echarts.init(caMultiEl.value)
  setThemed(caMultiChart, {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 52, right: 24, bottom: 60, top: 30, containLabel: true },
    xAxis: { type: 'category', data: m.labels, axisLabel: { rotate: 20, fontSize: 11 } },
    yAxis: { type: 'value', name: '危机Alpha(%)', max: 112 },
    series: [{
      type: 'bar', barMaxWidth: 40,
      data: m.values.map((v, i) => ({ value: v, itemStyle: { color: m.colors[i] } })),
      label: { show: true, position: 'top', formatter: (x: any) => `${Number(x.value).toFixed(1)}%` },
      markLine: {
        silent: true, symbol: 'none', label: { show: false },
        lineStyle: { color: cssVar('--ink'), type: 'dashed', width: 1.4 },
        data: [{ yAxis: m.main }],
      },
    }],
  })
}

function initCaMonthChart() {
  if (!caMonthEl.value || !caMonthSeries.value) return
  const m = caMonthSeries.value
  caMonthChart?.dispose()
  caMonthChart = echarts.init(caMonthEl.value)
  setThemed(caMonthChart, {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { data: ['基准月均', '策略月均'], top: 0 },
    grid: { left: 52, right: 24, bottom: 40, top: 40, containLabel: true },
    xAxis: { type: 'category', data: m.labels },
    yAxis: { type: 'value', name: '月均收益(%)' },
    series: [
      { name: '基准月均', type: 'bar', data: m.b, barMaxWidth: 26, itemStyle: { color: hexToRgba(cssVar('--blue'), 0.5) },
        label: { show: true, position: 'top', fontSize: 11, formatter: (x: any) => Number(x.value).toFixed(1) },
        markLine: {
          silent: true, symbol: 'none', label: { show: false },
          lineStyle: { color: cssVar('--ink-soft'), width: 1 },
          data: [{ yAxis: 0 }],
        } },
      { name: '策略月均', type: 'bar', data: m.s, barMaxWidth: 26, itemStyle: { color: cssVar('--red') },
        label: { show: true, position: 'top', fontSize: 11, formatter: (x: any) => Number(x.value).toFixed(2) } },
    ],
  })
}

function initCaCorrChart() {
  if (!caCorrEl.value || !caCorrRows.value) return
  const c = caCorrRows.value
  caCorrChart?.dispose()
  caCorrChart = echarts.init(caCorrEl.value)
  const EXPANDING = '扩展窗口相关（不足52周）'
  const ROLLING = '滚动52周相关'
  const cMain = cssVar('--blue')
  const cEarly = cssVar('--ink-faint')
  const cHedge = cssVar('--green')
  setThemed(caCorrChart, {
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'line', lineStyle: { color: cssVar('--line'), type: 'dashed' } },
      // 四位小数：相关系数到 0.1bp 足够，原始浮点（16 位）不可读
      formatter: (ps: any[]) => {
        const head = ps?.[0]?.axisValueLabel ?? ps?.[0]?.name ?? ''
        const rows = (ps || [])
          .filter((p) => typeof p.value === 'number')
          .map((p) => `${p.marker}${p.seriesName}：<b>${Number(p.value).toFixed(4)}</b>`)
        return [head, ...(rows.length ? rows : ['—'])].join('<br/>')
      },
    },
    legend: {
      data: [EXPANDING, ROLLING], top: 0, itemGap: 18,
      icon: 'roundRect', itemWidth: 12, itemHeight: 3,
    },
    grid: { left: 56, right: 64, bottom: 40, top: 48, containLabel: true },
    xAxis: {
      type: 'category', data: c.dates, boundaryGap: false,
      axisTick: { show: false },
      axisLabel: {
        show: true, fontSize: 11, hideOverlap: true, margin: 10,
        formatter: (v: string) => String(v).slice(0, 7),
      },
    },
    yAxis: {
      type: 'value', name: '相关系数', min: -1, max: 1, interval: 0.25,
      nameTextStyle: { padding: [0, 0, 8, 0] },
      axisLabel: { formatter: (v: number) => v.toFixed(2) },
      splitLine: { lineStyle: { type: 'dashed', color: cssVar('--line') } },
    },
    series: [
      {
        name: EXPANDING, type: 'line', data: c.earlyData, symbol: 'none',
        connectNulls: true,
        lineStyle: { color: cEarly, width: 1.4, type: 'dashed' },
        itemStyle: { color: cEarly },
      },
      {
        name: ROLLING, type: 'line', data: c.rcData, symbol: 'none',
        connectNulls: true, z: 3,
        lineStyle: { color: cMain, width: 2.2 },
        itemStyle: { color: cMain },
        areaStyle: {
          origin: 0,
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: hexToRgba(cMain, 0.30) },
            { offset: 1, color: hexToRgba(cMain, 0.02) },
          ]),
        },
        // 末端标注最新相关系数（四位小数），右侧留白专门给它
        endLabel: {
          show: true, color: cMain, fontSize: 11, distance: 6,
          formatter: (p: any) => (typeof p.value === 'number' ? p.value.toFixed(4) : ''),
        },
        markArea: {
          silent: true,
          itemStyle: { color: hexToRgba(cHedge, 0.06) },
          label: {
            show: true, position: 'insideBottomLeft', color: hexToRgba(cHedge, 0.85),
            fontSize: 11, formatter: '0 轴以下：反向对冲区',
          },
          data: [[{ yAxis: -1 }, { yAxis: 0 }]],
        },
        markLine: {
          silent: true, symbol: 'none', label: { show: false },
          lineStyle: { color: cssVar('--ink-soft'), type: 'dashed', width: 1 },
          data: [{ yAxis: 0 }],
        },
      },
    ],
  })
}

function initCaAnnualChart() {
  if (!caAnnualEl.value || !caAnnualSeries.value) return
  const a = caAnnualSeries.value
  caAnnualChart?.dispose()
  caAnnualChart = echarts.init(caAnnualEl.value)
  setThemed(caAnnualChart, {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 52, right: 24, bottom: 30, top: 30, containLabel: true },
    xAxis: { type: 'category', data: a.labels },
    yAxis: { type: 'value', name: '危机Alpha(%)', max: 112 },
    series: [{
      type: 'bar', barMaxWidth: 40,
      data: a.values.map((v, i) => ({ value: v, itemStyle: { color: a.colors[i] } })),
      label: { show: true, position: 'top', formatter: (x: any) => Number(x.value).toFixed(0) },
      markLine: {
        silent: true, symbol: 'none', label: { show: false },
        lineStyle: { color: cssVar('--ink'), type: 'dashed' },
        data: [{ yAxis: a.main }],
      },
    }],
  })
}

function initCaDimChart() {
  if (!caDimEl.value || !caDimSeries.value) return
  const m = caDimSeries.value
  caDimChart?.dispose()
  caDimChart = echarts.init(caDimEl.value)
  setThemed(caDimChart, {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' },
      formatter: (ps: any) => `${ps[0].name}<br/>得分 ${m.raw[ps[0].dataIndex].toFixed(1)}` },
    grid: { left: 104, right: 40, bottom: 30, top: 20, containLabel: true },
    xAxis: { type: 'value', max: 105, splitNumber: 5 },
    yAxis: { type: 'category', data: m.names, inverse: true, axisTick: { show: false } },
    series: [
      {
        type: 'bar', barMaxWidth: 22,
        data: m.values.map((v, i) => ({ value: v, itemStyle: { color: m.colors[i] } })),
        label: { show: true, position: 'right', distance: 6,
          formatter: (x: any) => m.raw[x.dataIndex].toFixed(0) },
      },
      {
        type: 'bar', barMaxWidth: 22, barGap: '-100%', silent: true,
        tooltip: { show: false },
        data: m.values.map((v, i) => {
          // 低分条太短，类型标签放到条外；右移避开同侧的得分数字，防止文字堆叠。
          const outside = m.raw[i] < 10
          return {
            value: v,
            itemStyle: { color: 'transparent' },
            label: {
              show: true,
              position: outside ? 'right' : 'insideLeft',
              offset: outside ? [26, 0] : [0, 0],
              color: outside ? cssVar('--ink-soft') : cssVar('--card-bg'),
              fontSize: 12,
              formatter: m.types[i],
            },
          }
        }),
      },
    ],
  })
}

// 信号状态标签
const STATUS_LABEL: Record<string, string> = {
  completed: '已完成', running: '运行中', failed: '失败', pending: '待运行',
  canceled: '已取消',
}

// 信号类型 → 中文（公式 OPEN/ADD/REDUCE/CLOSE + 风控 STOP_LOSS/TAKE_PROFIT/TRAILING_STOP）
const SIGNAL_TYPE_LABEL: Record<string, string> = {
  OPEN: '开仓', ADD: '加仓', REDUCE: '减仓', CLOSE: '清仓',
  STOP_LOSS: '止损', TAKE_PROFIT: '止盈', TRAILING_STOP: '移动止损',
}
function signalTypeLabel(t: string): string {
  return SIGNAL_TYPE_LABEL[t] || t || ''
}


function poolName(id: number) {
  return portfolios.value.find(p => p.id === id)?.name || `#${id}`
}

let loadSeq = 0
function syncRecordRow(id: number, patch: Partial<BacktestRecordItem>) {
  const idx = records.value.findIndex((r) => r.id === id)
  if (idx >= 0) records.value[idx] = { ...records.value[idx], ...patch }
}

async function load() {
  errorMsg.value = ''
  const seq = ++loadSeq
  try {
    const [recs, ps] = await Promise.all([
      getBacktestRecords(),
      getPortfolios().catch(() => []),
    ])
    if (seq !== loadSeq) return
    records.value = [...recs]
    portfolios.value = ps
  } catch (e) {
    if (seq !== loadSeq) return
    errorMsg.value = '加载失败：' + errMsg(e)
    records.value = []
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

// 运行中进度轮询（2026-12-14）：引擎逐 bar 上报 progress，后端只在 status=running
// 时下发 → 有运行中记录时每 5s 拉一次列表，用户能看到「运行中 42% / 剩余约 90s」，
// 也能一眼分辨「在推进」还是「卡住不动」。全部结束即自动停表。
let runPollTimer: ReturnType<typeof setInterval> | null = null
function syncRunPoll() {
  const running = records.value.some(r => r.status === 'running')
  if (running && !runPollTimer) {
    runPollTimer = setInterval(() => {
      const seq = loadSeq
      getBacktestRecords().then(r => {
        if (seq === loadSeq) records.value = [...r]
      }).catch(() => {})
    }, 5000)
  } else if (!running && runPollTimer) {
    clearInterval(runPollTimer)
    runPollTimer = null
  }
}
watch(records, syncRunPoll)

// 基础回测进度条：发起 POST 期间每 1.5s 拉一次阶段/百分比/已用/预计剩余。
// POST 返回后立刻停表并关闭弹窗；轮询异常静默忽略，绝不影响回测结果。
function startRunProgressPoll() {
  stopRunProgressPoll()
  runProgress.value = {
    status: 'running', record_id: null, name: form.value.name || '', pct: 0,
    stage: '正在启动回测…', elapsed_seconds: 0, eta_seconds: 0,
  }
  const poll = () => {
    getBacktestRunProgress().then(p => {
      if (p?.status === 'running') runProgress.value = p
    }).catch(() => {})
  }
  poll()
  runProgressTimer = setInterval(poll, 1500)
}
function stopRunProgressPoll() {
  if (runProgressTimer) { clearInterval(runProgressTimer); runProgressTimer = null }
  runProgressCanceling.value = false
}
async function cancelRunningBacktest() {
  const rid = runProgress.value?.record_id
  if (!rid || runProgressCanceling.value) return
  if (!window.confirm(`确认取消回测 #${rid}？取消请求在数据准备各阶段立即检查，进入撮合后于下一根 bar 前退出；已跑部分不保留。`)) return
  runProgressCanceling.value = true
  try {
    await cancelBacktestRecord(rid)
  } catch (e) {
    alert(`取消请求失败：${errMsg(e)}`)
  } finally {
    runProgressCanceling.value = false
  }
}

// ---- K2 多记录横向对比 ----
const recordCompareSelected = ref<number[]>([])
// 0021 E5：拼盘/多组合批成员默认不参与单记录对比，避免成员与聚合重复计数
const recordCompareIncludeMembers = ref(false)
const memberRecordIds = computed(() => new Set(
  records.value.filter(r => r.run_group_id != null).map(r => r.id)))
watch(recordCompareIncludeMembers, (include) => {
  if (include) return
  recordCompareSelected.value = recordCompareSelected.value
    .filter(id => !memberRecordIds.value.has(id))
})
watch(records, () => {
  if (recordCompareIncludeMembers.value) return
  recordCompareSelected.value = recordCompareSelected.value
    .filter(id => !memberRecordIds.value.has(id))
})
const recordCompareCount = computed(() => (
  recordCompareIncludeMembers.value
    ? recordCompareSelected.value.length
    : recordCompareSelected.value.filter(id => !memberRecordIds.value.has(id)).length
))
const showRecordCompare = ref(false)
const recordCompareLoading = ref(false)
const recordCompareError = ref('')
const recordCompareData = ref<BacktestCompareResult | null>(null)
const recordCompareChartEl = ref<HTMLElement | null>(null)
let recordCompareChart: echarts.ECharts | null = null
// 曲线点位总数：为 0 时只展示提示，不初始化空图表
const recordCompareCurvePoints = computed(() =>
  (recordCompareData.value?.records ?? []).reduce(
    (n, it) => n + it.curve.filter(p => p.date && p.index_value !== null).length, 0))
const RECORD_COMPARE_PCT_KEYS = new Set([
  'total_return', 'annual_return', 'max_drawdown', 'volatility', 'win_rate',
  'benchmark_return', 'excess_annual_return', 'total_cost_ratio',
])

function recordCompareMetricText(key: string, v: number | null): string {
  if (v === null || v === undefined) return '—'
  if (RECORD_COMPARE_PCT_KEYS.has(key)) return fmtPct(v)
  if (key === 'annual_turnover') return `${v.toFixed(2)}×`
  if (key === 'total_trades') return String(Math.round(v))
  return v.toFixed(2)
}

function recordCompareParamText(v: string | number | boolean | null): string {
  if (v === null || v === undefined) return '—'
  if (typeof v === 'boolean') return v ? '开' : '关'
  return String(v)
}

function recordCompareStockText(v: number): string {
  return fmtMoney(v)
}

function recordCompareBenchmark(it: BacktestCompareItem): string {
  const b = it.params?.benchmark_index
  return b === null || b === undefined || b === '' ? '基准未记录' : `基准 ${String(b)}`
}

function renderRecordCompareChart() {
  if (!recordCompareChartEl.value || !recordCompareData.value) return
  if (recordCompareChart) { recordCompareChart.dispose(); recordCompareChart = null }
  recordCompareChart = echarts.init(recordCompareChartEl.value)
  recordCompareChart.setOption({
    color: [cssVar('--blue'), cssVar('--red'), cssVar('--green'), '#f0a429',
            '#7c3aed', '#0891b2', '#be185d', '#4d7c0f', '#a16207', '#6b7280'],
    tooltip: {
      trigger: 'axis',
      // 归一净值原始值浮点位数过长（如 10.470103833333333），统一显示 4 位小数
      valueFormatter: (value: unknown) => (
        typeof value === 'number' && Number.isFinite(value) ? value.toFixed(4) : '—'
      ),
    },
    legend: { type: 'scroll', top: 0, textStyle: { color: cssVar('--ink-soft'), fontSize: 11 } },
    grid: { left: 56, right: 20, top: 44, bottom: 36 },
    xAxis: {
      type: 'time',
      axisLabel: { color: cssVar('--ink-faint'), fontSize: 11 },
      axisLine: { lineStyle: { color: cssVar('--line') } },
    },
    yAxis: {
      type: 'value', scale: true,
      name: '归一净值',
      nameTextStyle: { color: cssVar('--ink-faint'), fontSize: 11 },
      axisLabel: { color: cssVar('--ink-faint'), fontSize: 11,
                   formatter: (v: number) => v.toFixed(2) },
      splitLine: { lineStyle: { color: cssVar('--line') } },
    },
    series: recordCompareData.value.records.map(it => ({
      name: `#${it.record.id} ${it.record.name}`,
      type: 'line',
      showSymbol: false,
      lineStyle: { width: 1.5 },
      data: it.curve.filter(p => p.date && p.index_value !== null)
        .map(p => [p.date as string, p.index_value as number]),
    })),
  })
}

async function openRecordCompare() {
  const ids = recordCompareIncludeMembers.value
    ? recordCompareSelected.value
    : recordCompareSelected.value.filter(id => !memberRecordIds.value.has(id))
  if (ids.length < 2) return
  recordCompareError.value = ''
  recordCompareData.value = null
  showRecordCompare.value = true
  recordCompareLoading.value = true
  try {
    recordCompareData.value = await compareBacktestRecords([...ids])
  } catch (e) {
    recordCompareError.value = '对比失败：' + errMsg(e)
  } finally {
    // 先结束 loading，让 v-else-if 的图表容器真正挂载，再初始化实例；
    // 否则 setOption 发生在 loading 分支期间，ref 为 null，图表永久空白。
    recordCompareLoading.value = false
  }
  await nextTick()
  if (recordCompareData.value && recordCompareCurvePoints.value > 0) {
    renderRecordCompareChart()
  }
}

function closeRecordCompare() {
  showRecordCompare.value = false
  recordCompareData.value = null
  recordCompareError.value = ''
  if (recordCompareChart) { recordCompareChart.dispose(); recordCompareChart = null }
}

// ---- N3 信号回放校验（重算信号 + 可选与实盘委托对照）----
const showReplay = ref(false)
const replayLoading = ref(false)
const replayError = ref('')
const replayResult = ref<SignalReplayResult | null>(null)
// 回放结果行数可能很多（逐 bar × 股票 × 策略），前端先截断展示
const REPLAY_ROW_LIMIT = 300
const replayForm = ref({
  portfolio_strategy_id: 0,
  start_date: '',
  end_date: '',
  dividend_mode: 'exact',
  session_id: '' as number | string,
})

/** 相对今天偏移 N 天的 ISO 日期（仅供回放默认区间）。 */
function _isoDay(offsetDays: number): string {
  const d = new Date()
  d.setDate(d.getDate() + offsetDays)
  return d.toISOString().slice(0, 10)
}

function openReplay() {
  replayError.value = ''
  replayResult.value = null
  if (!replayForm.value.start_date) replayForm.value.start_date = _isoDay(-30)
  if (!replayForm.value.end_date) replayForm.value.end_date = _isoDay(0)
  showReplay.value = true
}

async function runReplay() {
  const f = replayForm.value
  if (!f.portfolio_strategy_id) { replayError.value = '请选择组合策略'; return }
  if (!f.start_date || !f.end_date) { replayError.value = '请填写起止日期'; return }
  if (f.start_date > f.end_date) { replayError.value = '开始日期不能晚于结束日期'; return }
  replayError.value = ''
  replayResult.value = null
  replayLoading.value = true
  try {
    replayResult.value = await replaySignals({
      portfolio_strategy_id: f.portfolio_strategy_id,
      start_date: f.start_date,
      end_date: f.end_date,
      dividend_mode: f.dividend_mode,
      session_id: f.session_id === '' ? null : Number(f.session_id),
    })
  } catch (e) {
    replayError.value = '回放失败：' + errMsg(e)
  } finally {
    replayLoading.value = false
  }
}

function closeReplay() {
  showReplay.value = false
  replayResult.value = null
  replayError.value = ''
}

const replayRows = computed(() =>
  (replayResult.value?.rows ?? []).slice(0, REPLAY_ROW_LIMIT))

function replayStrategyName(id: number): string {
  for (const p of portfolios.value) {
    const s = (p.strategies || []).find(it => it.id === id)
    if (s) return s.name
  }
  return `#${id}`
}

function replayDirectionText(d: string): string {
  return d === 'BUY' ? '买入' : d === 'SELL' ? '卖出' : d
}

// ---- K5 成本与单笔仓位（详情接口现算块）----
const costCapacity = computed(() => detail.value?.cost_capacity ?? null)
const bpsText = (v: number | null | undefined) => (v === null || v === undefined ? '—' : `${v.toFixed(2)} bps`)
const clampPct = (v: number) => Math.max(0, Math.min(100, v))

/** 显性成本结构：佣金 / 印花税 / 过户费占比。 */
const costMix = computed(() => {
  const e = costCapacity.value?.explicit
  if (!e) return []
  const total = Math.max(e.total_cost ?? 0, 1e-9)
  return [
    { key: 'mix-1', label: '佣金', value: e.commission ?? 0, width: clampPct((e.commission ?? 0) / total * 100) },
    { key: 'mix-2', label: '印花税', value: e.stamp_duty ?? 0, width: clampPct((e.stamp_duty ?? 0) / total * 100) },
    { key: 'mix-3', label: '过户费', value: e.transfer_fee ?? 0, width: clampPct((e.transfer_fee ?? 0) / total * 100) },
  ]
})

const DONUT_C = 2 * Math.PI * 52
/** 成本拖累占比（成本/毛利）的环图：超过 100% 时按满环显示，数值仍精确展示。 */
const dragView = computed(() => {
  const r = costCapacity.value?.explicit.cost_drag_ratio ?? null
  const ratio = r === null ? 0 : Math.max(0, Math.min(1, r))
  const tone = r === null ? 'neutral' : r >= 0.5 ? 'bad' : r >= 0.25 ? 'warn' : 'ok'
  return { ratio, tone, dash: DONUT_C * ratio, offset: DONUT_C * (1 - ratio) }
})

/** 实现滑点（有 ref_price，可与配置滑点比较）/ 相对收盘偏离（历史兜底，不可比）。 */
const slippageView = computed(() => {
  const s = costCapacity.value?.slippage
  if (!s) return null
  const isRealized = s.comparable_to_configured === true
  const real = (isRealized ? s.realized_slippage_bps : s.realized_deviation_bps) ?? 0
  const tone = real > 0.01 ? 'bad' : real < -0.01 ? 'ok' : 'neutral'
  return { tone, isRealized, missing: s.ref_price_missing ?? 0 }
})

/** 单笔仓位集中度：仅用单笔成交额/净值，不代表容量或冲击成本。 */
const capacityView = computed(() => {
  const c = costCapacity.value?.capacity
  if (!c) return null
  const value = c.max_trade_pct_equity ?? 0
  const threshold = c.large_trade_threshold_pct ?? 0
  const scaleMax = Math.max(value * 1.15, threshold * 2, 0.01)
  const level = String(c.pressure_level ?? '')
  const tone = /高|high/i.test(level) ? 'bad'
    : /中|medium/i.test(level) ? 'warn'
      : /低|low/i.test(level) ? 'ok' : 'neutral'
  return {
    tone,
    barPct: clampPct(value / scaleMax * 100),
    thresholdPos: clampPct(threshold / scaleMax * 100),
    scaleMax,
  }
})

/** 容量结构（规模约束）：优先用验证结论冻结的结构化指标，老记录用详情重算值。 */
const capacityMetrics = computed(() => (
  validation.value?.capacity_metrics ?? costCapacity.value?.capacity.structure ?? null))

/** 规模约束卡：敞口上限/净值、仓位利用率、集中度、ADV 参与率。 */
const structureView = computed(() => {
  const m = capacityMetrics.value
  if (!m) return null
  const exposure = m.exposure
  const hits = [
    exposure?.hit === true,
    m.concentration?.hit === true,
    m.adv?.hit === true,
  ].filter(Boolean).length
  return {
    exposure,
    concentration: m.concentration,
    adv: m.adv,
    hits,
    tone: hits > 0 ? 'bad' : 'ok',
    ratioPct: exposure ? clampPct(exposure.ratio * 100) : 0,
    ratioTone: exposure ? (exposure.hit ? 'bad' : 'ok') : 'neutral',
    concentrationTone: m.concentration?.hit ? 'warn' : 'ok',
    advTone: m.adv ? (m.adv.hit ? 'bad' : 'ok') : 'neutral',
  }
})

/** 验证结论·容量健康：只给判断与建议，数值统一在「规模约束」卡。 */
const capacityVerdict = computed(() => {
  const v = validation.value
  if (!v) return null
  const m = capacityMetrics.value
  const legacy = (v.capacity || []).map(w => String(w))
  const legacyWarns = legacy.filter(w => !w.startsWith('容量建议'))
  const conclusions: string[] = []
  if (m) {
    if (m.exposure?.hit) conclusions.push('敞口上限已结构性约束仓位弹性')
    if (m.adv?.hit) conclusions.push('最大单笔成交占 ADV 过高，实盘成交可实现性存疑')
    if (m.concentration?.hit) conclusions.push('单票权重超过 25%，集中度偏高')
  } else {
    for (const w of legacyWarns) {
      if (w.includes('敞口上限预警')) conclusions.push('敞口上限已结构性约束仓位弹性')
      else if (w.includes('容量预警')) conclusions.push('最大单笔成交占 ADV 过高，实盘成交可实现性存疑')
      else if (w.includes('集中度预警')) conclusions.push('单票权重超过 25%，集中度偏高')
    }
  }
  const advice = m?.advice?.length
    ? m.advice.map(a => a.text)
    : legacy
      .filter(w => w.startsWith('容量建议'))
      .map(w => w.replace(/^容量建议：/, ''))
  const count = m
    ? [m.exposure?.hit, m.adv?.hit, m.concentration?.hit].filter(Boolean).length
    : legacyWarns.length
  return {
    healthy: count === 0,
    count,
    tone: count === 0 ? 'ok' : 'bad',
    conclusions,
    advice,
  }
})

/** 验证结论·危机防御：窗口计数 + 最差窗口，明细表保留。 */
const crisisSummary = computed(() => {
  const rows = validation.value?.crisis || []
  if (!rows.length) return null
  const total = rows.length
  const defensive = rows.filter(r => r.verdict === 'defensive').length
  const exposed = rows.filter(r => r.verdict === 'exposed').length
  const withReturn = rows.filter(r => r.strategy_return !== null)
  const worst = withReturn.length
    ? withReturn.reduce((a, b) => (a.strategy_return! <= b.strategy_return! ? a : b))
    : null
  const minCash = rows.reduce<number | null>((acc, r) => (
    r.min_cash_ratio === null ? acc
      : (acc === null ? r.min_cash_ratio : Math.min(acc, r.min_cash_ratio))), null)
  const maxDd = rows.reduce<number | null>((acc, r) => (
    r.max_drawdown === null ? acc
      : (acc === null ? r.max_drawdown : Math.max(acc, r.max_drawdown))), null)
  return {
    total,
    defensive,
    exposed,
    worst,
    minCash,
    maxDd,
    label: exposed ? `暴露 ${exposed}/${total} 窗` : `防御 ${defensive}/${total} 窗`,
    tone: exposed ? 'bad' : defensive === total ? 'ok' : 'neutral',
    conclusion: exposed
      ? `${exposed} 个危机窗口未能防御，需复核风控与现金管理`
      : '已覆盖的危机窗口均通过防御判定',
  }
})

/** 验证结论·样本外：通过状态与窗口数。 */
const oosView = computed(() => {
  const o = validation.value?.oos
  if (!o) return { tone: 'neutral', label: '未执行', detail: '' }
  return {
    tone: o.overall_pass === true ? 'ok' : o.overall_pass === false ? 'bad' : 'neutral',
    label: o.overall_pass === true ? '样本外通过'
      : o.overall_pass === false ? '样本外未通过' : '结果未知',
    detail: o.windows_passed || '',
  }
})

// ---- 成交模型统计：每日参与率 + 跨日累积 ----
// 数据源：validation.participation（引擎 ParticipationBook.result() 原样冻结）
// + params_snapshot.participation（生效参数与来源）。仅开启时展示，未开启整块隐藏。
const participationStats = computed<Record<string, any> | null>(() => {
  const st = validation.value?.participation
  return st && typeof st === 'object' ? (st as Record<string, any>) : null
})
const participationSnapshot = computed<Record<string, any> | null>(() => {
  const snap = detail.value?.params_snapshot?.participation
  return snap && typeof snap === 'object' ? (snap as Record<string, any>) : null
})
/** 开启判定：以 params_snapshot.participation.enabled 为准；老记录无快照时回落统计块。 */
const participationEnabled = computed(() => {
  const snap = participationSnapshot.value
  if (snap) return snap.enabled === true
  const st = participationStats.value
  return !!st && st.enabled !== false
})
/** 缺失/非数值一律「—」，绝不渲染 NaN/undefined。 */
function statNum(v: unknown, digits = 2): string {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v)
  if (!Number.isFinite(n)) return '—'
  return n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}
function statInt(v: unknown): string {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v)
  return Number.isFinite(n) ? Math.round(n).toLocaleString('en-US') : '—'
}
/** 数值 + 单位（整数千分位）；缺失时只给「—」，不拼单位。 */
function statOf(v: unknown, unit: string, digits = 0): string {
  const s = digits > 0 ? statNum(v, digits) : statInt(v)
  return s === '—' ? '—' : `${s} ${unit}`
}
/** 后端已是小数口径的比例（0.1 → 10.00%）。 */
function statPct(v: unknown, digits = 2): string {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v)
  return Number.isFinite(n) ? `${(n * 100).toFixed(digits)}%` : '—'
}
/** 派生比例（分子/分母）：任一缺失或分母 ≤0 → 「—」。 */
function statRatioPct(a: unknown, b: unknown, digits = 2): string {
  if (a === null || a === undefined || a === '' || b === null || b === undefined || b === '') return '—'
  const x = Number(a)
  const y = Number(b)
  if (!Number.isFinite(x) || !Number.isFinite(y) || y <= 0) return '—'
  return `${((x / y) * 100).toFixed(digits)}%`
}
const PARTICIPATION_SOURCE_LABEL: Record<string, string> = {
  run: 'run 级覆盖', portfolio: '组合参数', default: '默认值',
}
const PARTICIPATION_GRANULARITY_LABEL: Record<string, string> = { '5m': '5 分钟', '1m': '1 分钟' }
/** 引擎在买入仲裁时按订单粒度留痕的闸门（不在 book.result() 统计键内）。 */
const PARTICIPATION_SELL_CANCEL_GATE = 'participation_buy_cancelled_by_sell'

const participationView = computed(() => {
  if (!participationEnabled.value) return null
  const st = participationStats.value || {}
  const snap = participationSnapshot.value || {}
  // 生效参数优先取快照（冻结值），老记录回落统计块（两处键名不同）
  const pick = (statKey: string, snapKey: string) => (
    st[statKey] === null || st[statKey] === undefined ? snap[snapKey] : st[statKey])
  const signalsTotal = st.signals_total
  const sellSignalsTotal = st.sell_signals_total
  const gran = String(pick('intraday_granularity', 'granularity') || '')
  const source = String(snap.source || '')
  const maxDays = pick('participation_max_days', 'max_days')
  const minSlice = pick('participation_min_slice_amount', 'min_slice_amount')
  // 「被卖出撤单」只能从决策摘要聚合（每个订单一条事件，带股数）
  const summary = detail.value?.decision_summary
  const cancelledBySell = Array.isArray(summary)
    ? summary.filter(s => s.gate === PARTICIPATION_SELL_CANCEL_GATE)
      .reduce((n, s) => n + (Number(s.count) || 0), 0)
    : null
  const missing = st.missing_files
  const missingText = missing && typeof missing === 'object' && Object.keys(missing).length
    ? Object.entries(missing as Record<string, unknown>)
      .map(([g, n]) => `${g} ${statInt(n)} 只`).join('，')
    : '—'
  const priceSource = st.price_source && typeof st.price_source === 'object'
    ? st.price_source as Record<string, unknown> : null
  const cappedSlices = Number(st.bar_volume_capped_slices) || 0
  return {
    modelVersion: String(st.model_version || snap.model_version || ''),
    sourceLabel: PARTICIPATION_SOURCE_LABEL[source] || source || '—',
    params: [
      { label: '日级参与率', value: statPct(pick('daily_participation_ratio', 'ratio')) },
      { label: '日内粒度', value: PARTICIPATION_GRANULARITY_LABEL[gran] || gran || '—' },
      { label: 'bar 分摊比例', value: statPct(pick('participation_bar_share', 'bar_share')) },
      { label: '单 bar 物理上限 k', value: statNum(pick('participation_bar_volume_factor', 'bar_volume_factor')) },
      { label: '残量最大顺延', value: statOf(maxDays, '个交易日') },
      { label: '最小切片金额', value: minSlice === null || minSlice === undefined || minSlice === ''
        ? '—' : `¥${statNum(minSlice)}` },
    ],
    buy: [
      { label: '成交笔数', value: statOf(st.fill_trades, '笔'), note: '' },
      { label: '成交天数', value: statOf(st.fill_days, '天'), note: '' },
      { label: '平均成交天数', value: statOf(st.avg_fill_days, '天', 2), note: '' },
      { label: '完成信号', value: `${statInt(st.completed_signals)} / ${statInt(signalsTotal)} 笔`,
        note: `完成率 ${statRatioPct(st.completed_signals, signalsTotal)}` },
      { label: '残量过期', value: `${statOf(st.expired_signals, '笔')} / ${statOf(st.expired_qty, '股')}`,
        note: '' },
      { label: '作废（卖出/风控/清仓）', value: statOf(st.cancelled_signals, '笔'),
        note: `占请求量 ${statRatioPct(st.cancelled_signals, signalsTotal)}` },
      { label: '被卖出撤单', value: cancelledBySell === null ? '—' : statOf(cancelledBySell, '笔'),
        note: '' },
      { label: '跨日顺延信号', value: statOf(st.carried_signals, '笔'),
        note: `占信号 ${statRatioPct(st.carried_signals, signalsTotal)}` },
    ],
    sell: [
      { label: '成交笔数', value: statOf(st.sell_fill_trades, '笔'), note: '' },
      { label: '成交天数', value: statOf(st.sell_fill_days, '天'), note: '' },
      { label: '平均成交天数', value: statOf(st.sell_avg_fill_days, '天', 2), note: '' },
      { label: '完成信号', value: `${statInt(st.sell_completed_signals)} / ${statInt(sellSignalsTotal)} 笔`,
        note: `完成率 ${statRatioPct(st.sell_completed_signals, sellSignalsTotal)}` },
      { label: '完成率（股数）', value: statRatioPct(st.sell_filled_qty, st.sell_requested_qty), note: '' },
      { label: '残量过期', value: `${statOf(st.sell_expired_signals, '笔')} / ${statOf(st.sell_expired_qty, '股')}`,
        note: '' },
      { label: '不可卖（停牌/零量）', value: statOf(st.sell_blocked_days, '订单·日'), note: '' },
      { label: '成交股数', value: statOf(st.sell_filled_qty, '股'), note: '' },
    ],
    distributions: [
      { side: '买入', p50: statPct(st.daily_participation_p50, 3),
        p90: statPct(st.daily_participation_p90, 3),
        max: statPct(st.daily_participation_max, 3),
        samples: statInt(st.daily_participation_samples) },
      { side: '卖出', p50: statPct(st.sell_daily_participation_p50, 3),
        p90: statPct(st.sell_daily_participation_p90, 3),
        max: statPct(st.sell_daily_participation_max, 3),
        samples: statInt(st.sell_daily_participation_samples) },
    ],
    dirty: [
      { label: '退化成交（无分钟数据）',
        value: `${statOf(st.fallback_days, '天')} / ${statOf(st.fallback_order_days, '订单·日')}` },
      { label: '脏根跳过（minute_slice_rejected）',
        value: `${statOf(st.minute_slice_rejected_days, '天')} / ${statOf(st.minute_slice_rejected_bars, '根')}` },
      { label: '有量 bar 全脏根', value: statOf(st.minute_slice_rejected_all_days, '订单·日') },
      { label: '无前 5 日历史（fail-open）', value: statOf(st.no_history_days, '订单·日') },
      { label: '整日零量（停牌）', value: statOf(st.suspended_days, '订单·日') },
      { label: '无分钟数据日', value: statOf(st.no_data_days, '订单·日') },
      { label: '当日额度用尽（买 / 卖）',
        value: `${statOf(st.day_cap_exhausted, '单·日')} / ${statOf(st.sell_day_cap_exhausted, '单·日')}` },
      { label: '成交价来源（vwap / ohlc4 / 开盘价）',
        // 老记录只有 vwap/ohlc4 两键（退化成交当时被误记成 ohlc4），此时仍显示两段
        value: priceSource
          ? `${statInt(priceSource.vwap)} / ${statInt(priceSource.ohlc4)}`
            + (priceSource.open === undefined ? '' : ` / ${statInt(priceSource.open)}`)
          : '—' },
      { label: '缺失分钟文件', value: missingText },
      { label: '未释放预留', value: statOf(st.open_reservations, '笔') },
    ],
    barCapped: cappedSlices > 0
      ? { count: statInt(cappedSlices), qty: statInt(st.bar_volume_capped_qty) }
      : null,
  }
})

function scrollToCapacityStructure() {
  document.getElementById('capacity-structure')
    ?.scrollIntoView({ behavior: 'smooth', block: 'center' })
}

// ---- 资金池拼盘（0021 B6 L2 / E4 L3）----
const showPairing = ref(false)
const pairingPlans = ref<PairingPlanSummary[]>([])
const pairingDetail = ref<PairingPlanDetail | null>(null)
const pairingBusy = ref(false)
const pairingError = ref('')
const pairingExpandedId = ref<number | null>(null)
const pairingForm = ref({
  name: '',
  scope: 'L2' as 'L2' | 'L3',
  portfolio_strategy_id: 0,
  lender_strategy_id: 0,
  borrower_strategy_id: 0,
  borrowers: [] as Array<{
    portfolio_strategy_id: number
    strategy_id: number
    max_share: number
  }>,
  queue_policy: 'queue' as 'queue' | 'reject',
  queue_ttl_days: 20,
  principal: 100000,
  loan_term_days: 365,
  recall_notice_days: 2,
})

const PAIRING_STATUS_TEXT: Record<string, string> = {
  DRAFT: '草稿',
  APPROVED: '已批准',
  WATCH: '观察',
  SUSPENDED: '暂停',
  ARCHIVED: '已归档',
  QUEUED: '排队中',
  EXPIRED: '已过期',
  RETIRED: '已退役',
}
function pairingStatusText(status: string): string {
  return PAIRING_STATUS_TEXT[status] || pairPlanStatusLabel(status)
}

const CAPITAL_SOURCE_LABEL: Record<string, string> = {
  'strategies.max_order_amount': '策略配置 · 单笔最大金额',
  'strategies.max_order_pct_equity': '策略配置 · 单笔最大权益占比',
  'portfolio_strategies.max_single_position_pct': '组合配置 · 单票最大占比',
  'portfolio_strategies.max_holdings × max_j(U_j)': '组合配置 · 最大持仓数 × 最大单仓',
  'portfolio_strategies.equity_cap': '组合配置 · 权益上限',
  'portfolio_strategies.target_utilization': '组合配置 · 目标仓位上限',
}
function capitalSourceLabel(src: string): string {
  if (!src) return '—'
  if (src.startsWith('portfolio_strategies.target_utilization 未配置')) {
    return src.replace('portfolio_strategies.target_utilization', '组合配置·目标仓位上限')
  }
  return CAPITAL_SOURCE_LABEL[src] || src
}

const pairingStrategies = computed(() => {
  const p = portfolios.value.find(it => it.id === pairingForm.value.portfolio_strategy_id)
  return (p?.strategies || []) as Array<{ id: number; name: string }>
})

function strategiesOfPortfolio(portfolioId: number) {
  const p = portfolios.value.find(it => it.id === portfolioId)
  return (p?.strategies || []) as Array<{ id: number; name: string }>
}

function pairingStrategyName(id: number | null): string {
  if (!id) return '—'
  for (const p of portfolios.value) {
    const hit = (p.strategies || []).find(s => s.id === id)
    if (hit) return hit.name
  }
  return `#${id}`
}

function pairingStrategyPortfolioName(id: number | null): string {
  if (!id) return '—'
  for (const p of portfolios.value) {
    if ((p.strategies || []).some(s => s.id === id)) return p.name
  }
  return '—'
}

function resetPairingMembers() {
  const list = pairingStrategies.value
  pairingForm.value.lender_strategy_id = list[0]?.id || 0
  pairingForm.value.borrower_strategy_id = list[1]?.id || 0
}

function addPairingBorrower() {
  const f = pairingForm.value
  if (f.borrowers.length >= 3) return
  const used = new Set(f.borrowers.map(b => b.strategy_id))
  const first = portfolios.value[0]
  const pool = strategiesOfPortfolio(first?.id || 0)
  const pick = pool.find(s => !used.has(s.id) && s.id !== f.lender_strategy_id)
  f.borrowers.push({
    portfolio_strategy_id: first?.id || 0,
    strategy_id: pick?.id || 0,
    max_share: 1,
  })
}

function removePairingBorrower(idx: number) {
  pairingForm.value.borrowers.splice(idx, 1)
}

function initPairingBorrowers() {
  const f = pairingForm.value
  f.borrowers = []
  addPairingBorrower()
  // L3 至少 2 个借款方
  if (f.borrowers.length === 1) addPairingBorrower()
}

function openPairing() {
  const p = portfolios.value[0]
  pairingForm.value = {
    name: '',
    scope: 'L2',
    portfolio_strategy_id: p?.id || 0,
    lender_strategy_id: 0,
    borrower_strategy_id: 0,
    borrowers: [],
    queue_policy: 'queue',
    queue_ttl_days: 20,
    principal: 100000,
    loan_term_days: 365,
    recall_notice_days: 2,
  }
  resetPairingMembers()
  initPairingBorrowers()
  pairingError.value = ''
  pairingDetail.value = null
  showPairing.value = true
  loadPairingPlans()
}

async function loadPairingPlans() {
  try {
    const data = await listPairingPlans()
    if (Array.isArray(data)) {
      pairingPlans.value = data
      pairingError.value = ''
    } else {
      pairingPlans.value = []
      pairingError.value = (data as { reasons?: string[] })?.reasons?.join('；')
        || '资金池/拼盘开关未启用'
    }
  } catch (e) {
    pairingError.value = errMsg(e)
  }
}

function togglePairingPlan(plan: PairingPlanSummary) {
  pairingExpandedId.value = pairingExpandedId.value === plan.id ? null : plan.id
}

async function createPairing() {
  const f = pairingForm.value
  if (!f.portfolio_strategy_id) { alert('请选择组合'); return }
  if (!f.lender_strategy_id) { alert('请选择出借方策略'); return }
  if (!(f.principal > 0)) { alert('借出本金必须大于 0'); return }
  let payload: Parameters<typeof createPairingPlan>[0]
  if (f.scope === 'L3') {
    if (f.borrowers.length < 2 || f.borrowers.length > 3) {
      alert('L3 拼盘需要 2–3 个借款方'); return
    }
    for (const b of f.borrowers) {
      if (!b.portfolio_strategy_id || !b.strategy_id) {
        alert('请为每个借款方选择组合与策略'); return
      }
      if (b.strategy_id === f.lender_strategy_id) {
        alert('借款方不能与出借方是同一策略'); return
      }
      if (!(b.max_share > 0 && b.max_share <= 1)) {
        alert('借款方最大占比须在 (0,1]'); return
      }
    }
    if (new Set(f.borrowers.map(b => b.strategy_id)).size !== f.borrowers.length) {
      alert('借款方策略不能重复'); return
    }
    payload = {
      name: f.name.trim() || 'L3 拼盘',
      scope: 'L3',
      portfolio_strategy_id: f.portfolio_strategy_id,
      lender_strategy_id: f.lender_strategy_id,
      borrowers: f.borrowers.map(b => ({
        portfolio_strategy_id: b.portfolio_strategy_id,
        strategy_id: b.strategy_id,
        max_share: Number(b.max_share),
      })),
      queue_policy: f.queue_policy,
      queue_ttl_days: Number(f.queue_ttl_days) || 20,
      principal: Number(f.principal),
      loan_term_days: Number(f.loan_term_days) || 365,
      recall_notice_days: Number(f.recall_notice_days) || 2,
    }
  } else {
    if (!f.borrower_strategy_id) { alert('请选择借款方策略'); return }
    if (f.lender_strategy_id === f.borrower_strategy_id) {
      alert('出借方与借款方不能是同一策略'); return
    }
    payload = {
      name: f.name.trim() || 'L2 拼盘',
      scope: 'L2',
      portfolio_strategy_id: f.portfolio_strategy_id,
      lender_strategy_id: f.lender_strategy_id,
      borrower_strategy_ids: [f.borrower_strategy_id],
      principal: Number(f.principal),
      loan_term_days: Number(f.loan_term_days) || 365,
      recall_notice_days: Number(f.recall_notice_days) || 2,
    }
  }
  pairingBusy.value = true
  pairingError.value = ''
  try {
    pairingDetail.value = await createPairingPlan(payload)
    await loadPairingPlans()
  } catch (e) {
    pairingError.value = errMsg(e)
  } finally {
    pairingBusy.value = false
  }
}

async function evaluatePairing(plan: PairingPlanSummary) {
  pairingBusy.value = true
  try {
    await evaluatePairingPlan(plan.id)
    pairingDetail.value = await getPairingPlan(plan.id)
    await loadPairingPlans()
  } catch (e) {
    pairingError.value = errMsg(e)
  } finally {
    pairingBusy.value = false
  }
}

async function approvePairing(plan: PairingPlanSummary) {
  if (!confirm(`批准拼盘「${plan.name}」？批准后仍不触发实盘。`)) return
  pairingBusy.value = true
  try {
    pairingDetail.value = await approvePairingPlan(plan.id)
    await loadPairingPlans()
  } catch (e) {
    pairingError.value = errMsg(e)
  } finally {
    pairingBusy.value = false
  }
}

async function removePairing(plan: PairingPlanSummary) {
  if (!confirm(`删除草稿拼盘「${plan.name}」？`)) return
  pairingBusy.value = true
  try {
    await deletePairingPlan(plan.id)
    if (pairingDetail.value?.id === plan.id) pairingDetail.value = null
    await loadPairingPlans()
  } catch (e) {
    pairingError.value = errMsg(e)
  } finally {
    pairingBusy.value = false
  }
}

async function applyPairingToBacktest(plan: PairingPlanSummary) {
  try {
    const detail = await getPairingPlan(plan.id)
    openForm()
    form.value.portfolio_strategy_id = detail.portfolio_strategy_id
    form.value.name = `${detail.name}-合并回测`
    form.value.loan_model_plan = detail.loan_model_plan || undefined
    form.value.pairing_plan_id = detail.id
    showPairing.value = false
  } catch (e) {
    pairingError.value = errMsg(e)
  }
}

// ---- 0021 G3：健康指标、暂停/恢复/退役（恢复必须人工确认）----
const pairingHealth = ref<PairingHealthHistory | null>(null)
const pairingHealthBusy = ref(false)

async function openPairingHealth(plan: PairingPlanSummary) {
  pairingHealthBusy.value = true
  pairingError.value = ''
  try {
    pairingHealth.value = await getPairingHealth(plan.id)
  } catch (e) {
    pairingError.value = errMsg(e)
    pairingHealth.value = null
  } finally {
    pairingHealthBusy.value = false
  }
}

async function resumePairingHealthAction() {
  const detail = pairingHealth.value
  if (!detail) return
  const reason = prompt('恢复理由（必填）：')
  if (!reason || !reason.trim()) return
  const validUntil = prompt(`恢复有效期（可选，如 ${shanghaiToday().slice(0, 4)}-12-31）：`) || undefined
  pairingHealthBusy.value = true
  try {
    pairingHealth.value = await resumePairingHealth(
      detail.plan_id, reason.trim(), { valid_until: validUntil })
    await loadPairingPlans()
  } catch (e) {
    pairingError.value = errMsg(e)
  } finally {
    pairingHealthBusy.value = false
  }
}

async function retirePairingHealthAction() {
  const detail = pairingHealth.value
  if (!detail) return
  if (!confirm(`永久退役拼盘 #${detail.plan_id}？退役后不再新增借出，历史账本保留。`)) return
  const reason = prompt('退役理由（必填）：')
  if (!reason || !reason.trim()) return
  pairingHealthBusy.value = true
  try {
    pairingHealth.value = await retirePairingHealth(
      detail.plan_id, reason.trim())
    await loadPairingPlans()
  } catch (e) {
    pairingError.value = errMsg(e)
  } finally {
    pairingHealthBusy.value = false
  }
}

function healthStateText(state: string): string {
  return ({ normal: '正常', watch: '预警', suspend: '暂停', skipped: '缺观测' } as Record<string, string>)[state] || state
}

// ---- 0021 E5：多组合回测批（运行组）折叠与钻取 ----
const runGroups = ref<BacktestRunGroupSummary[]>([])
const runGroupsError = ref('')

const capacityExclusiveNotice = ref('')

/** sqrt 与每日参与率二选一：选 sqrt 时自动把本次参与率置 off。 */
function onCapacityModelChange() {
  if (form.value.capacity_model === 'sqrt' && form.value.daily_participation_enabled === 'on') {
    form.value.daily_participation_enabled = 'off'
    capacityExclusiveNotice.value = '已自动将「每日参与率」设为本次关闭：sqrt 与参与率二选一、不可叠加双预算。'
  } else {
    capacityExclusiveNotice.value = ''
  }
}

/** 选「每日参与率=开」时自动把容量模型切回默认 linear。 */
function onParticipationEnabledChange() {
  if (form.value.daily_participation_enabled === 'on' && form.value.capacity_model === 'sqrt') {
    form.value.capacity_model = ''
    capacityExclusiveNotice.value = '已自动将「容量模型」切回默认：sqrt 与参与率二选一、不可叠加双预算。'
  } else {
    capacityExclusiveNotice.value = ''
  }
}

/** 层 1 sqrt 容量模型 run 级可选参数：留空=跟随组合/引擎 v3 默认，不下发。 */
function sqrtCapacityPayload(f: Record<string, any>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  const numFields: Array<[string, string, number]> = [
    ['capacity_impact_k', 'capacity_impact_k', 1],
    ['capacity_daily_ratio_small', 'capacity_daily_ratio_small', 100],
    ['capacity_daily_ratio_large', 'capacity_daily_ratio_large', 100],
    ['capacity_5d_ratio_small', 'capacity_5d_ratio_small', 100],
    ['capacity_5d_ratio_large', 'capacity_5d_ratio_large', 100],
    ['capacity_large_turnover', 'capacity_large_turnover', 1],
    ['capacity_impact_base', 'capacity_impact_base', 10000], // bps → 小数
    ['capacity_impact_cap', 'capacity_impact_cap', 100],
    ['capacity_slice_ttl_bars', 'capacity_slice_ttl_bars', 1],
  ]
  for (const [src, dst, div] of numFields) {
    const v = f[src]
    if (v !== '' && v !== undefined && v !== null) {
      const n = Number(v)
      if (Number.isFinite(n)) out[dst] = n / div
    }
  }
  if (f.capacity_volume_caliber) out.capacity_volume_caliber = f.capacity_volume_caliber
  return out
}

// ---- N1 多组合回测表单（2026-11-28 前端接通） ----
const showMultiBt = ref(false)
const multiBtBusy = ref(false)
const multiBtStart = ref('')
const multiBtEnd = ref('')
const multiBtName = ref('')
const multiBtSelected = ref<number[]>([])
/** 多组合回测所选组合的池并集，用于 PIT 覆盖提示（与 pool_ids 查询同源） */
const multiBtPoolIds = computed<number[]>(() => {
  const ids: number[] = []
  for (const pid of multiBtSelected.value) {
    const p = portfolios.value.find(x => x.id === pid)
    for (const poolId of p?.stock_pool_ids?.length ? p.stock_pool_ids : [p?.stock_pool_id]) {
      if (typeof poolId === 'number' && poolId > 0 && !ids.includes(poolId)) ids.push(poolId)
    }
  }
  return ids
})
const multiBtMsg = ref('')
const multiBtParams = reactive({
  dividend_mode: 'exact' as '' | 'front' | 'back' | 'dual' | 'exact',
  evaluation_profile: 'absolute' as 'absolute' | 'relative',
  pool_pit_enabled: '' as '' | 'on' | 'off',
  execution_profile: '' as '' | 'legacy' | 'realistic',
  capacity_model: '' as '' | 'linear' | 'sqrt',
  capacity_impact_k: '0.1',
  capacity_daily_ratio_small: '', capacity_daily_ratio_large: '',
  capacity_5d_ratio_small: '', capacity_5d_ratio_large: '',
  capacity_large_turnover: '', capacity_impact_base: '', capacity_impact_cap: '',
  capacity_slice_ttl_bars: '', capacity_volume_caliber: '',
  liquidity_caliber: '' as '' | 'same_day_bar' | 'prev5d_avg',
  slippage_caliber: '' as '' | 'same_day_bar' | 'prev5d_avg',
  market_gate_enabled: '' as '' | 'true' | 'false',
  limit_fill_enabled: false,
  // 回测退出模式（run 级，2026-12-24）：默认 live；time_stop_bars 不预填
  exit_mode: 'live' as 'live' | 'signal' | 'trailing' | 'hybrid',
  time_stop_bars: undefined as string | undefined,
})
async function submitMultiBt() {
  if (multiBtSelected.value.length < 2) { multiBtMsg.value = '请勾选至少两个组合'; return }
  if (!multiBtStart.value || !multiBtEnd.value) { multiBtMsg.value = '请填写起止日期'; return }
  const p = multiBtParams
  // 与单组合同口径：signal/hybrid 未填正的最长持有交易日 → 后端 400，前端先拦。
  if ((p.exit_mode === 'signal' || p.exit_mode === 'hybrid')
      && !(Number(p.time_stop_bars) > 0)) {
    multiBtMsg.value = 'signal/hybrid 必须填写最长持有交易日（正整数）'
    return
  }
  multiBtBusy.value = true
  multiBtMsg.value = '多组合回测运行中（全市场 ~220 交易日约 5–15 分钟，请勿关闭页面）…'
  try {
    const r = await runMultiBacktest({
      portfolio_strategy_ids: multiBtSelected.value,
      start_date: multiBtStart.value, end_date: multiBtEnd.value,
      name: multiBtName.value || undefined,
      dividend_mode: p.dividend_mode || 'exact',
      evaluation_profile: p.evaluation_profile || 'absolute',
      ...(p.pool_pit_enabled === 'on'
        ? { pool_pit_enabled: true }
        : p.pool_pit_enabled === 'off'
          ? { pool_pit_enabled: false }
          : {}),
      ...(p.execution_profile ? { execution_profile: p.execution_profile } : {}),
      ...(p.market_gate_enabled
        ? { market_gate_enabled: p.market_gate_enabled === 'true' }
        : {}),
      ...(p.capacity_model
        ? {
            capacity_model: p.capacity_model,
            ...(p.capacity_model === 'sqrt' ? sqrtCapacityPayload(p) : {}),
          }
        : {}),
      ...(p.liquidity_caliber ? { liquidity_caliber: p.liquidity_caliber } : {}),
      ...(p.slippage_caliber ? { slippage_caliber: p.slippage_caliber } : {}),
      ...(p.limit_fill_enabled ? { limit_fill_enabled: true } : {}),
      // 退出模式恒传（默认 live）；天数仅在 signal/hybrid 且 >0 时传
      exit_mode: p.exit_mode,
      ...((p.exit_mode === 'signal' || p.exit_mode === 'hybrid')
        && Number(p.time_stop_bars) > 0
        ? { time_stop_bars: Number(p.time_stop_bars) }
        : {}),
    })
    multiBtMsg.value = r?.canceled
      ? `⚠️ 多组合回测已取消（run-group #${r.run_group_id}）`
      : `✅ 多组合回测完成（run-group #${r.run_group_id}），展开下方运行组查看聚合曲线与成员`
    await loadRunGroups()
  } catch (e: any) {
    multiBtMsg.value = `❌ ${e?.message || '多组合回测失败'}`
  } finally { multiBtBusy.value = false }
}
const runGroupOpen = ref(false)
/** 「回测案例」子栏目折叠状态（位于多组合回测批之后，默认收起以保持列表页紧凑） */
const casesOpen = ref(false)
const runGroupExpandedId = ref<number | null>(null)
const runGroupDetail = ref<BacktestRunGroupDetail | null>(null)
const runGroupDetailBusy = ref(false)

async function loadRunGroups() {
  try {
    runGroups.value = await listBacktestRunGroups()
    runGroupsError.value = ''
  } catch (e) {
    runGroups.value = []
    runGroupsError.value = errMsg(e)
  }
}

async function toggleRunGroup(group: BacktestRunGroupSummary) {
  if (runGroupExpandedId.value === group.id) {
    runGroupExpandedId.value = null
    runGroupDetail.value = null
    return
  }
  runGroupExpandedId.value = group.id
  runGroupDetail.value = null
  runGroupDetailBusy.value = true
  try {
    runGroupDetail.value = await getBacktestRunGroup(group.id)
  } catch (e) {
    runGroupsError.value = errMsg(e)
  } finally {
    runGroupDetailBusy.value = false
  }
}

async function toggleRunGroups() {
  runGroupOpen.value = !runGroupOpen.value
  if (runGroupOpen.value) await loadRunGroups()
}

// ---- 0021 E3：组级取消 / 聚合曲线（后端聚合落库后冻结，接口只读不重算） ----
const runGroupFeedback = ref('')
const runGroupCancelBusy = ref<Record<number, boolean>>({})
const runGroupDeleteBusy = ref<Record<number, boolean>>({})
const runGroupAggregate = ref<Record<number, BacktestRunGroupAggregate | null>>({})
const runGroupAggregateBusy = ref<Record<number, boolean>>({})

async function onDeleteRunGroup(g: BacktestRunGroupSummary) {
  const ok = window.confirm(
    `确认删除多组合回测批 #${g.id}「${g.name}」？\n\n`
    + '将同时删除该批内全部成员回测记录（含成交/快照/评估/派生分析），删除后不可恢复。\n'
    + '若批内有运行中的成员，请先点「取消整批」等其退出后再删除。',
  )
  if (!ok) return
  runGroupDeleteBusy.value = { ...runGroupDeleteBusy.value, [g.id]: true }
  runGroupFeedback.value = ''
  try {
    await deleteBacktestRunGroup(g.id)
    runGroupFeedback.value = `已删除多组合回测批 #${g.id}「${g.name}」及其成员记录。`
    if (runGroupExpandedId.value === g.id) {
      runGroupExpandedId.value = null
      runGroupDetail.value = null
    }
    disposeRunGroupChart(g.id)
    const nextAgg = { ...runGroupAggregate.value }
    delete nextAgg[g.id]
    runGroupAggregate.value = nextAgg
    await loadRunGroups()
    await load()
  } catch (e) {
    runGroupFeedback.value = `删除失败：${errMsg(e)}`
  } finally {
    const next = { ...runGroupDeleteBusy.value }
    delete next[g.id]
    runGroupDeleteBusy.value = next
  }
}

async function onCancelRunGroup(g: BacktestRunGroupSummary) {
  const ok = window.confirm(
    `确认取消多组合回测批 #${g.id}「${g.name}」？\n\n`
    + '影响：\n'
    + '· 组内运行中成员共享同一取消事件，任一成员取消即中止整批；\n'
    + '· 引擎在下一根 bar 前退出，已跑部分不落半截结果；\n'
    + '· 已完成的成员记录与聚合结果保留不动。',
  )
  if (!ok) return
  runGroupCancelBusy.value = { ...runGroupCancelBusy.value, [g.id]: true }
  runGroupFeedback.value = ''
  try {
    const r = await cancelBacktestRunGroup(g.id)
    runGroupFeedback.value = `已对运行组 #${r.group_id} 下发取消：`
      + `运行中成员 ${r.running_members.join('、') || '无'}；`
      + `已置位取消 ${r.cancel_requested.join('、') || '无'}（整批生效）。`
      + '成员将在下一根 bar 前退出，可稍后刷新查看状态。'
    await loadRunGroups()
    if (runGroupExpandedId.value === g.id) {
      runGroupDetail.value = await getBacktestRunGroup(g.id)
    }
  } catch (e) {
    runGroupFeedback.value = `取消失败：${errMsg(e)}`
  } finally {
    const next = { ...runGroupCancelBusy.value }
    delete next[g.id]
    runGroupCancelBusy.value = next
  }
}

const runGroupChartEls: Record<number, HTMLDivElement | null> = {}
const runGroupCharts = new Map<number, echarts.ECharts>()

function disposeRunGroupChart(id: number) {
  const c = runGroupCharts.get(id)
  if (c) { c.dispose(); runGroupCharts.delete(id) }
}

function setRunGroupChartEl(id: number, el: HTMLDivElement | null) {
  if (el) {
    if (runGroupChartEls[id] === el) return
    runGroupChartEls[id] = el
    renderRunGroupChart(id)
  } else {
    delete runGroupChartEls[id]
    disposeRunGroupChart(id)
  }
}

function renderRunGroupChart(id: number) {
  const el = runGroupChartEls[id]
  const agg = runGroupAggregate.value[id]
  if (!el || !agg || !agg.series?.length) return
  disposeRunGroupChart(id)
  const chart = echarts.init(el)
  runGroupCharts.set(id, chart)
  const dates = agg.series.map(s => s.date)
  const totalInit = Number(agg.initial_capital || 0)
  const navOf = (v: unknown, base: number): number | null => {
    const num = Number(v)
    if (!(base > 0) || v == null || !Number.isFinite(num)) return null
    return Number((num / base).toFixed(4))
  }
  const series: Record<string, unknown>[] = [{
    name: '合计净值',
    type: 'line',
    showSymbol: false,
    smooth: false,
    lineStyle: { width: 2 },
    data: agg.series.map(s => navOf(s.total_value, totalInit)),
  }]
  for (const p of agg.portfolios || []) {
    if (!p.series?.length) continue
    const base = Number(p.initial_capital || 0)
    const byDate = new Map(p.series.map(pt => [pt.date, pt.total_value]))
    series.push({
      name: poolName(p.portfolio_strategy_id),
      type: 'line',
      showSymbol: false,
      smooth: false,
      lineStyle: { width: 1 },
      connectNulls: false,
      data: dates.map(d => (byDate.has(d) ? navOf(byDate.get(d), base) : null)),
    })
  }
  setThemed(chart, {
    tooltip: {
      trigger: 'axis',
      valueFormatter: (v: unknown) => (typeof v === 'number' ? v.toFixed(4) : '—'),
    },
    legend: { data: series.map(x => x.name), top: 0 },
    grid: { left: 54, right: 20, top: 34, bottom: 30 },
    xAxis: { type: 'category', boundaryGap: false, data: dates },
    yAxis: {
      type: 'value',
      scale: true,
      name: '净值（初始=1）',
      axisLabel: { formatter: (v: number) => v.toFixed(2) },
    },
    series,
  })
  chart.resize()
}

function renderAllRunGroupCharts() {
  for (const key of Object.keys(runGroupAggregate.value)) {
    const id = Number(key)
    if (runGroupAggregate.value[id]) renderRunGroupChart(id)
  }
}

async function toggleRunGroupAggregate(g: BacktestRunGroupSummary) {
  if (runGroupAggregate.value[g.id]) {
    const next = { ...runGroupAggregate.value }
    delete next[g.id]
    runGroupAggregate.value = next
    disposeRunGroupChart(g.id)
    return
  }
  runGroupAggregateBusy.value = { ...runGroupAggregateBusy.value, [g.id]: true }
  try {
    const agg = await getBacktestRunGroupAggregate(g.id)
    runGroupAggregate.value = {
      ...runGroupAggregate.value,
      [g.id]: (agg && (agg as BacktestRunGroupAggregate).series) ? agg as BacktestRunGroupAggregate : null,
    }
    if (!runGroupAggregate.value[g.id]) {
      runGroupFeedback.value = `运行组 #${g.id} 尚无聚合曲线：成员全部完成并收尾后才会生成。`
    } else {
      await nextTick()
      renderRunGroupChart(g.id)
    }
  } catch (e) {
    runGroupFeedback.value = `聚合曲线读取失败：${errMsg(e)}`
  } finally {
    const next = { ...runGroupAggregateBusy.value }
    delete next[g.id]
    runGroupAggregateBusy.value = next
  }
}

// ---- E1–E12 策略资格（拼盘可用性）只读判定 ----
const eligPortfolioId = ref<number | null>(null)
const eligScope = ref<'L2' | 'L3'>('L2')
const eligBusy = ref(false)
const eligError = ref('')
const eligResult = ref<PairingEligibility | null>(null)
const ELIG_STATUS_LABEL: Record<string, string> = {
  ELIGIBLE: '可拼盘', WATCH: '观察（有告警）', INELIGIBLE: '不可拼盘', STALE: '参数已漂移',
}

function eligStatusClass(status: string | undefined): string {
  if (status === 'ELIGIBLE') return 'badge-green'
  if (status === 'WATCH') return 'badge-orange'
  if (status === 'INELIGIBLE' || status === 'STALE') return 'badge-red'
  return 'badge-gray'
}

async function checkEligibility() {
  const pid = eligPortfolioId.value || pairingForm.value.portfolio_strategy_id
  if (!pid) { eligError.value = '请先选择组合'; return }
  eligBusy.value = true
  eligError.value = ''
  eligResult.value = null
  try {
    const data = await getPairingEligibility(pid, { scope: eligScope.value })
    const anyData = data as any
    if (anyData?.enabled === false) {
      eligError.value = (anyData.reasons || []).join('；') || '资金池/拼盘开关未启用'
      return
    }
    eligResult.value = data as PairingEligibility
  } catch (e) {
    eligError.value = errMsg(e)
  } finally {
    eligBusy.value = false
  }
}

function openForm() {
  capacityExclusiveNotice.value = ''
  const today = new Date()
  const fmt = (d: Date) => {
    const m = String(d.getMonth() + 1).padStart(2, '0')
    const day = String(d.getDate()).padStart(2, '0')
    return `${d.getFullYear()}-${m}-${day}`
  }
  form.value = {
    portfolio_strategy_id: portfolios.value[0]?.id || 0,
    name: '',
    start_date: '2021-01-01',
    end_date: fmt(today),
    dividend_mode: 'exact',
    evaluation_profile: 'absolute',
    // 高级选项四项默认勾选（2026-12-18 用户裁定）；其余仍沿用旧默认
    is_oos_gate_enabled: true,
    oos_gate_min_ratio: 0.3,
    fee_reserve_enabled: true,
    bond_t0_enabled: false,
    bond_lot_enabled: false,
    adaptive_slippage_enabled: true,
    slippage_impact_coef: undefined,
    volume_limit_enabled: true,
    volume_limit_ratio: undefined,
    capacity_model: '',
    capacity_impact_k: '0.1',
    // sqrt 高级参数：留空=跟随组合/引擎 v3 默认（不写 run 级覆盖）
    capacity_daily_ratio_small: '',   // %（默认 0.5%）
    capacity_daily_ratio_large: '',   // %（默认 1%）
    capacity_5d_ratio_small: '',      // %（默认 1.5%）
    capacity_5d_ratio_large: '',      // %（默认 2%）
    capacity_large_turnover: '',      // 元（默认 50 亿）
    capacity_impact_base: '',         // bps（默认 0；与组合 slippage 合并）
    capacity_impact_cap: '',          // %（默认 5%）
    capacity_slice_ttl_bars: '',      // 交易日（默认 3）
    capacity_volume_caliber: '' as '' | 'prev5d_avg' | 'same_day_bar',
    liquidity_caliber: '',
    slippage_caliber: '',
    limit_fill_enabled: false,
    // 每日参与率 + 跨日累积（2026-12-23）：''=跟随组合设置（三态，与 pool_pit_enabled
    // 同款）；'on'/'off' 仅本次回测覆盖，不再静默把组合级开关改成关闭。
    daily_participation_enabled: '' as '' | 'on' | 'off',
    daily_participation_ratio: 10,
    participation_bar_share: 0.4,
    participation_bar_volume_factor: 1,
    intraday_granularity: '5m' as '5m' | '1m',
    participation_max_days: 2,
    participation_min_slice_amount: 20000,
    participation_zero_volume_policy: '',
    // 时点股票池（成分调整表）：''=跟随组合设置；'on'/'off' 仅本次回测覆盖
    pool_pit_enabled: '' as '' | 'on' | 'off',
    equity_cap: undefined,
    max_order_amount: undefined,
    daily_close_peak_enabled: false,
    daily_loss_basis: '',
    // 回测退出模式（run 级，默认 live 与实盘逐字一致）
    exit_mode: 'live' as 'live' | 'signal' | 'trailing' | 'hybrid',
    time_stop_bars: undefined as string | undefined,
    market_gate_enabled: '',
    industry_override: '',
    // 名额分配口径（P0，2026-12-07）：''=跟随组合设置
    open_rank_mode: '' as '' | 'code_order' | 'random' | 'industry' | 'signal_strength',
    // 资金池拼盘（0021 B6）：从「新建拼盘」带入；默认不带
    loan_model_plan: undefined as Record<string, unknown> | undefined,
    pairing_plan_id: undefined as number | undefined,
  }
  showForm.value = true
}

async function submit() {
  if (!form.value.portfolio_strategy_id) { alert('请选择组合'); return }
  if (!form.value.name.trim()) { alert('请填写回测名称'); return }
  if (!form.value.start_date || !form.value.end_date) { alert('请选择起止日期'); return }
  if (form.value.start_date >= form.value.end_date) {
    alert(`开始日期必须早于结束日期：${form.value.start_date} ~ ${form.value.end_date}`)
    return
  }
  // 与多组合弹窗同口径：signal/hybrid 未填正的最长持有交易日 → 后端 400，前端先拦。
  if ((form.value.exit_mode === 'signal' || form.value.exit_mode === 'hybrid')
      && !(Number(form.value.time_stop_bars) > 0)) {
    alert('signal/hybrid 必须填写最长持有交易日（正整数）')
    return
  }
  if (form.value.is_oos_gate_enabled && !(form.value.oos_gate_min_ratio >= 0.1 && form.value.oos_gate_min_ratio <= 2)) {
    alert('IS/OOS 门槛比例须在 [0.1, 2]')
    return
  }
  // 高级选项 run 级覆盖范围校验（与后端一致，快速失败）
  if (form.value.slippage_impact_coef !== undefined && form.value.slippage_impact_coef !== '') {
    const s = Number(form.value.slippage_impact_coef)
    if (!(s > 0 && s <= 100)) { alert('滑点冲击系数须在 (0,100]%（留空=用组合默认）'); return }
  }
  if (form.value.volume_limit_ratio !== undefined && form.value.volume_limit_ratio !== '') {
    const v = Number(form.value.volume_limit_ratio)
    if (!(v > 0 && v <= 1)) { alert('成交量占比须在 (0,1]（留空=用组合默认）'); return }
  }
  if (form.value.equity_cap !== undefined && form.value.equity_cap !== '') {
    const e = Number(form.value.equity_cap)
    if (!(e > 0)) { alert('容量上限必须大于 0（留空=用组合默认）'); return }
    if (e < 10000) { alert('容量上限不得低于 10,000 元（量级过小会导致单笔买不起 1 手）'); return }
    if (formEquityCapFloor.value > 0 && e <= formEquityCapFloor.value) {
      alert(`容量上限须大于初始资金 × 1%（${formEquityCapFloor.value.toLocaleString()} 元），否则单笔开仓买不起 1 手；建议留空用组合默认`)
      return
    }
  }
  if (form.value.max_order_amount !== undefined && form.value.max_order_amount !== '') {
    const m = Number(form.value.max_order_amount)
    if (!(m >= 0)) { alert('单笔上限必须 ≥ 0（留空=跟随组合；0=本次不限额）'); return }
  }
  if (form.value.capacity_model === 'sqrt') {
    const k = Number(form.value.capacity_impact_k)
    if (!(k > 0 && k <= 1)) { alert('sqrt 冲击系数 k 须在 (0,1]'); return }
  }
  submitting.value = true
  startRunProgressPoll()
  try {
    const res = await runBacktest({
      portfolio_strategy_id: form.value.portfolio_strategy_id,
      name: form.value.name,
      start_date: form.value.start_date,
      end_date: form.value.end_date,
      dividend_mode: form.value.dividend_mode as 'front' | 'back' | 'dual' | 'exact',
      evaluation_profile: form.value.evaluation_profile as 'absolute' | 'relative',
      is_oos_gate_enabled: form.value.is_oos_gate_enabled,
      oos_gate_min_ratio: Number(form.value.oos_gate_min_ratio) || 0.3,
      fee_reserve_enabled: form.value.fee_reserve_enabled,
      bond_t0_enabled: form.value.bond_t0_enabled,
      bond_lot_enabled: form.value.bond_lot_enabled,
      daily_close_peak_enabled: form.value.daily_close_peak_enabled,
      ...(form.value.daily_loss_basis
        ? { daily_loss_basis: form.value.daily_loss_basis }
        : {}),
      // exit_mode 恒传（默认 live），time_stop_bars 仅 hybrid/signal 且>0 时传
      exit_mode: form.value.exit_mode,
      ...((form.value.exit_mode === 'hybrid' || form.value.exit_mode === 'signal')
        && form.value.time_stop_bars
        && Number(form.value.time_stop_bars) > 0
        ? { time_stop_bars: Number(form.value.time_stop_bars) }
        : {}),
      ...(form.value.market_gate_enabled
        ? { market_gate_enabled: form.value.market_gate_enabled === 'true' }
        : {}),
      ...(industrySettingsPayload.value
        ? { industry_settings: industrySettingsPayload.value }
        : {}),
          ...(form.value.adaptive_slippage_enabled !== undefined
            ? {
                adaptive_slippage_enabled: form.value.adaptive_slippage_enabled,
                // 冲击系数只在自适应滑点生效时才有意义：关闭时不下发，
                // 避免快照里出现「关着自适应却写着 3%」的自相矛盾记录。
                ...(form.value.adaptive_slippage_enabled
                  && form.value.slippage_impact_coef !== undefined
                  && form.value.slippage_impact_coef !== ''
                  ? { slippage_impact_coef: Number(form.value.slippage_impact_coef) / 100 }
                  : {}),
              }
            : {}),
          ...(form.value.volume_limit_enabled !== undefined
            ? {
                volume_limit_enabled: form.value.volume_limit_enabled,
                ...(form.value.volume_limit_ratio !== undefined && form.value.volume_limit_ratio !== ''
                  ? { volume_limit_ratio: Number(form.value.volume_limit_ratio) }
                  : {}),
              }
            : {}),
          ...(form.value.equity_cap !== undefined && form.value.equity_cap !== ''
            ? { equity_cap: Number(form.value.equity_cap) }
            : {}),
          ...(form.value.max_order_amount !== undefined && form.value.max_order_amount !== ''
            ? { max_order_amount: Number(form.value.max_order_amount) }
            : {}),
          ...(form.value.capacity_model
            ? {
                capacity_model: form.value.capacity_model as 'linear' | 'sqrt',
                ...(form.value.capacity_model === 'sqrt'
                  ? sqrtCapacityPayload(form.value)
                  : {}),
              }
            : {}),
          ...(form.value.liquidity_caliber
            ? {
                liquidity_caliber: form.value.liquidity_caliber as
                  'same_day_bar' | 'prev5d_avg',
              }
            : {}),
          ...(form.value.slippage_caliber
            ? {
                slippage_caliber: form.value.slippage_caliber as
                  'same_day_bar' | 'prev5d_avg',
              }
            : {}),
          // 限价成交模型（默认关 = 旧行为；开启才按 low/high 穿越判成交）
          ...(form.value.limit_fill_enabled ? { limit_fill_enabled: true } : {}),
          // 每日参与率 + 跨日累积（三态，与 pool_pit_enabled 同款）：'' 不下发
          // = 跟随组合设置（组合开着就开着）；'on'/'off' 仅本次回测覆盖。
          // 参数只在本次开启时随开关下发，避免把弹窗默认值写进跟随组合的路径。
          ...(form.value.daily_participation_enabled === 'on'
            ? {
                daily_participation_enabled: true,
                daily_participation_ratio: Number(form.value.daily_participation_ratio) / 100,
                participation_bar_share: Number(form.value.participation_bar_share) / 100,
                participation_bar_volume_factor: Number(form.value.participation_bar_volume_factor),
                intraday_granularity: form.value.intraday_granularity,
                participation_max_days: Number(form.value.participation_max_days),
                participation_min_slice_amount: Number(form.value.participation_min_slice_amount),
                ...(form.value.participation_zero_volume_policy
                  ? { participation_zero_volume_policy: form.value.participation_zero_volume_policy }
                  : {}),
              }
            : form.value.daily_participation_enabled === 'off'
              ? { daily_participation_enabled: false }
              : {}),

          // 时点股票池：仅显式选择才覆盖，'' 保持原样（跟随组合，payload 与改动前一致）
          ...(form.value.pool_pit_enabled === 'on'
            ? { pool_pit_enabled: true }
            : form.value.pool_pit_enabled === 'off'
              ? { pool_pit_enabled: false }
              : {}),
          ...(form.value.loan_model_plan
            ? {
                loan_model_plan: form.value.loan_model_plan,
                // 0021 D3：拼盘回测默认开启门控释放/召回建模（是否真正释放
                // 仍由组合 market_gate_enabled / 策略 gate_mode 决定）
                gate_release_plan: { enabled: true },
                pairing_plan_id: form.value.pairing_plan_id,
              }
            : {}),
    })
    showForm.value = false
    gateBanner.value = res?.gate ?? null
    await load()
    if (res?.canceled) alert('回测已取消，未保留部分结果。')
    if (res?.record_id) await openDetail(res.record_id)
  } catch (e) {
    const paused = gatePauseText(e)
    if (paused) {
      // 闸门暂停是设计让路：中性文案 + 刷新闸门状态，不报「发起失败」
      void refreshTqGate()
      alert(paused)
    } else {
      alert(`发起失败：${errMsg(e)}`)
    }
  } finally {
    stopRunProgressPoll()
    runProgress.value = null
    submitting.value = false
  }
}

async function openDetail(id: number) {
  // 列表行已带 evaluation_profile，直接按正确口径取一次，避免 relative 记录
  // 先取 absolute 再取 relative 的双倍往返（长区间详情单次也要 1s+）。
  const listRec = records.value.find((r) => r.id === id)
  const profile = listRec?.evaluation_profile === 'relative' ? 'relative' : 'absolute'
  acceptanceProfile.value = profile
  try {
    detail.value = await getBacktestDetail(id, profile)
  } catch (e) {
    alert(`加载详情失败：${errMsg(e)}`)
    return
  }
  // 兜底：列表口径标记缺失/不一致时，以详情返回的实际口径为准补取一次
  const actual = detail.value?.record.evaluation_profile === 'relative' ? 'relative' : 'absolute'
  if (actual !== profile) {
    acceptanceProfile.value = actual
    try {
      detail.value = await getBacktestDetail(id, actual)
    } catch (e) {
      alert(`加载详情失败：${errMsg(e)}`)
      return
    }
  }
  currentRecord.value = detail.value?.record || null
  if (currentRecord.value?.end_date) {
    syncRecordRow(id, { end_date: currentRecord.value.end_date })
  }
  capitalDerive.value = null
  capitalDeriveError.value = ''
  capitalDeriveNotDerivable.value = ''
  utilization.value = null
  utilizationError.value = ''
  outlets.value = []
  outletsError.value = ''
  outletEvaluations.value = {}
  selectedKey.value = null
  caCollapsed.value = true
  mrCollapsed.value = true
  rbCollapsed.value = true
  // 等 DOM 渲染后初始化图表
  await nextTick()
  initCharts()
}

async function switchAcceptanceProfile(p: 'absolute' | 'relative') {
  if (!currentRecord.value) return
  acceptanceProfile.value = p
  try {
    detail.value = await getBacktestDetail(currentRecord.value.id, p)
  } catch (e) {
    alert(`切换口径失败：${errMsg(e)}`)
  }
  // 口径切换会替换 detail（主图/危机/持续性的数据源都变），需按当前展开状态重绘
  await nextTick()
  initCharts()
  if (!mrCollapsed.value) initMrCharts()
  if (!pCollapsed.value) renderPRolling()
}

// ===== 1.3.1 同步持仓股到通达信自选 =====
// 优先用末期快照的真实持仓（详情接口只在最后一条快照带 positions）；
// 老记录无持仓快照时回退「交易明细去重」兜底（按钮 title 注明口径）。
const lastSnapshotPositions = computed<any[]>(() => {
  const snaps = detail.value?.snapshots ?? []
  const last = snaps.length ? (snaps[snaps.length - 1] as any) : null
  return Array.isArray(last?.positions) ? last.positions : []
})
const detailStockCodes = computed(() => {
  const held = lastSnapshotPositions.value
    .filter((p) => Number(p?.quantity ?? 0) > 0 && p?.stock_code)
    .map((p) => String(p.stock_code))
  if (held.length) return Array.from(new Set<string>(held))
  return Array.from(new Set(
    (detail.value?.trades || []).map((t) => t.stock_code).filter(Boolean) as string[]))
})
const positionSyncBasis = computed(() =>
  detailStockCodes.value.length && lastSnapshotPositions.value.length
    ? '期末快照持仓' : '交易明细去重（无持仓快照）')

async function syncPositionsBlock() {
  if (!detailStockCodes.value.length) return
  const name = window.prompt('通达信自选板块名', '创懿回测')
  if (!name) return
  try {
    const r = await sendUserBlock({
      block_code: deriveBlockCode(name), block_name: name, stock_codes: detailStockCodes.value,
      mode: 'replace',
    })
    alert(`已写入 ${r.count} 只到「${r.block_code}」`)
  } catch (e) {
    alert(errMsg(e))
  }
}

// ===== 1.3.2 导出 PDF（blob 下载，503 给可读提示）=====
const pdfBusy = ref(false)
// 回测未完成/失败时导出的是空壳报告，直接禁用入口
const canExport = computed(() => currentRecord.value?.status === 'completed')

async function downloadPdf() {
  const id = currentRecord.value?.id
  if (!id) return
  pdfBusy.value = true
  try {
    const res = await fetch(`/api/backtest/records/${id}/export/pdf`)
    // 后端失败时可能返回 JSON 错误体：必须校验 content-type，否则会把
    // 196 字节的 {"code":503,...} 当成 PDF 下载（打开即报文件损坏）。
    const contentType = res.headers.get('content-type') || ''
    if (!res.ok || !contentType.includes('application/pdf')) {
      let msg = `导出失败（HTTP ${res.status}）`
      try {
        const j = await res.json()
        msg = j?.message || j?.detail || msg
      } catch { /* 非 JSON 响应（如代理错误页）保留默认文案 */ }
      alert(msg)
      return
    }
    const blob = await res.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `回测报告-${currentRecord.value?.name || id}.pdf`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  } catch (e) {
    alert(errMsg(e))
  } finally {
    pdfBusy.value = false
  }
}

async function expandCaSection() {
  if (!caCollapsed.value) return
  caCollapsed.value = false
  await nextTick()
  initCrisisAlphaCharts()
}

async function toggleCaSection() {
  caCollapsed.value = !caCollapsed.value
  if (!caCollapsed.value) {
    await nextTick()
    initCrisisAlphaCharts()
  }
}

const { rbCollapsed, robustness, rbStatus, rbData, robustnessSectionEl, rbRecomputing, rbRecomputeMsg, rbRecomputeWarn, rbRecomputeMsgClass, persistence, pStatus, pData, pRunning, pBusy, pBenchName, pExcessNote, pSignals, pCollapsed, pRecomputeMsg, pRecomputeWarn, pRecomputeMsgClass, persistenceSectionEl, pRollingEl, pRollingChart, pBenchSel, pBenchOptions, verdictLabel, recomputePersistence, pRefreshGaveUp, stopPRefresh, togglePSection, renderPRolling } = useBacktestRobustness({ acceptanceProfile, cssVar, currentRecord, detail, errMsg, pctSigned })
// 模板 ref 绑定（vue-tsc 不统计字符串 ref 的引用）
void persistenceSectionEl
void pRollingEl
const mrCollapsed = ref(true)
const marketRegime = computed(() => detail.value?.market_regime ?? null)
const mrStatus = computed(() => marketRegime.value?.status ?? null)
const mr = computed<MarketRegimeData | null>(() => {
  const item = marketRegime.value
  // 同危机Alpha：failed 但保留上次成功 payload 时仍展示，配提示条
  if (!item || !item.data) return null
  return item.data
})
const marketRegimeSectionEl = ref<HTMLDivElement | null>(null)
const mrRecomputing = ref(false)
const mrRecomputeMsg = ref('')
const mrRecomputeWarn = ref(false)
const mrRecomputeMsgClass = computed(() => (mrRecomputeWarn.value ? 'ca-msg ca-warn' : 'ca-msg'))


const mrStateEl = ref<HTMLDivElement | null>(null)
const mrReboundEl = ref<HTMLDivElement | null>(null)
let mrStateChart: echarts.ECharts | null = null
let mrReboundChart: echarts.ECharts | null = null

// 风格轮动 / 分化度 / 隐含暴露（FR-13 ~ FR-16）
const stDispEl = ref<HTMLDivElement | null>(null)
const stCorrEl = ref<HTMLDivElement | null>(null)
const stQuadEl = ref<HTMLDivElement | null>(null)
let stDispChart: echarts.ECharts | null = null
let stCorrChart: echarts.ECharts | null = null
let stQuadChart: echarts.ECharts | null = null

const stMatrixRows = computed(() => {
  const d: StyleBlock | undefined = mr.value?.style
  if (!d) return []
  return STYLE_LABEL_CN.map((lbl) => d.matrix[lbl]).filter((r) => r && r.weeks > 0)
    .map((r) => ({
      label: r.label,
      weeks: r.weeks,
      ratio: pct1(r.ratio),
      strategyRaw: r.strategy_return,
      strategy: r.strategy_return === null ? '—' : pctSigned(r.strategy_return),
      leader: r.leader_return === null ? '—' : pctSigned(r.leader_return),
      excessRaw: r.excess_return,
      excess: r.excess_return === null ? '—' : pctSigned(r.excess_return),
      win: r.win_rate === null ? '—' : pct1(r.win_rate),
      dd: r.max_drawdown === null ? '—' : pct(r.max_drawdown),
    }))
})

// FR-13 双窗口一致性说明（Minor-2 修复）：主 60W / 副 20W 标签一致周占比
const stAgreeText = computed(() => {
  const d: StyleBlock | undefined = mr.value?.style
  if (!d || d.fast_window == null || d.label_agree_ratio == null) return ''
  return `风格标签双窗口（60W 主窗口 / ${d.fast_window}W 快窗口近段确认）：两窗口标签一致周占比 ${pct1(d.label_agree_ratio)}（一致度高 = 主线稳定；矩阵以 60W 主窗口为准）`
})

const stDispBuckets = computed(() => {
  const d: DispersionBlock | undefined = mr.value?.dispersion
  if (!d) return []
  const order = ['low', 'mid', 'high'] as const
  const labelMap = { low: '低分化（普涨普跌）', mid: '中分化', high: '高分化（结构性）' }
  return order.map((k) => {
    const b = d.buckets[k]
    return {
      key: k, label: labelMap[k], count: b.count,
      meanRaw: b.mean_excess,
      mean: b.mean_excess === null ? '—' : pctSigned(b.mean_excess),
      win: b.win_rate === null ? '—' : pct1(b.win_rate),
    }
  })
})

const stSkipped = computed(() => {
  const d = mr.value
  if (!d) return []
  const all = new Set<string>()
  ;['style', 'dispersion', 'exposure', 'quadrant_exposure'].forEach((k) => {
    const blk = (d as any)[k]
    if (blk?.skipped) blk.skipped.forEach((s: string) => all.add(s))
  })
  return [...all]
})

// 实际统计窗口披露：五/六/七/七-B 均对「全体指数求交集」取周，科创50 等历史
// 较短的指数会把窗口截到其起始日之后，短于回测区间且用户无从判断，必须写明。
function weekWindowText(dates: string[] | undefined | null): string {
  if (!dates || dates.length === 0) return ''
  const n = dates.length
  const total = mr.value?.meta?.n_weeks_labeled ?? null
  const base = `实际统计窗口 ${dates[0]} ~ ${dates[n - 1]}（${n} 周）`
  if (total != null && n < total) {
    return `${base}；短于回测区间 ${total} 周（受宽基指数历史长度限制，仅在该窗口内计算）`
  }
  return base
}
const stStyleWindowText = computed(() =>
  weekWindowText(mr.value?.style?.weeks.map((w) => w.date)))
const stDispWindowText = computed(() =>
  weekWindowText(mr.value?.dispersion?.series.map((s) => s.date)))

const stCorrData = computed(() => {
  const d: ExposureBlock | undefined = mr.value?.exposure
  if (!d || !d.dates.length) return null
  return {
    dates: d.dates,
    codes: d.available_codes,
    names: d.available_names,
    corr: d.corr,
    beta: d.beta,
  }
})
const stCorrWindowText = computed(() => weekWindowText(stCorrData.value?.dates))

// 增强A：巨潮四象限纯风格暴露（老记录无 quadrant_exposure 键 → 不渲染）
const stQuadData = computed(() => {
  const d: ExposureBlock | undefined = mr.value?.quadrant_exposure
  if (!d || !d.dates.length) return null
  return {
    dates: d.dates,
    codes: d.available_codes,
    names: d.available_names,
    corr: d.corr,
    beta: d.beta,
    skipped: d.skipped,
  }
})
const stQuadWindowText = computed(() => weekWindowText(stQuadData.value?.dates))

// 行业归因（FR-17，Task 16/17）
const iaBlock = computed<IndustryAttributionBlock | undefined>(
  () => mr.value?.industry_attribution)
const iaOk = computed(() => iaBlock.value?.status === 'ok')
const iaExpEl = ref<HTMLDivElement | null>(null)
let iaExpChart: echarts.ECharts | null = null

const iaHitCards = computed(() => {
  const hr = iaBlock.value?.hit_rate
  if (!hr) return []
  const fmt = (p: IndustryHitRatePeriod) => ({
    periods: p.periods_holding,
    hits: p.hits,
    rate: p.hit_rate === null ? '—' : pct1(p.hit_rate),
  })
  return [
    { label: '周度领涨命中率', ...fmt(hr.weekly) },
    { label: '月度领涨命中率', ...fmt(hr.monthly) },
  ]
})

const iaContribRows = computed(() => {
  const c = iaBlock.value?.contribution
  if (!c || !c.available) return []
  return c.rows.map((r) => ({
    name: r.name,
    avg: pct1(r.avg_weight),
    index: r.index_return === null ? '—' : pctSigned(r.index_return),
    contribRaw: r.contribution,
    contrib: pctSigned(r.contribution),
  }))
})

function initIaExpChart() {
  const blk = iaBlock.value
  const exp = blk?.exposure
  if (!iaExpEl.value || !exp) return
  iaExpChart?.dispose()
  iaExpChart = echarts.init(iaExpEl.value)
  const palette = [cssVar('--blue'), cssVar('--green'), cssVar('--red'), cssVar('--gold'), cssVar('--accent'),
    cssVar('--blue'), cssVar('--gold'), cssVar('--red'), cssVar('--ink-soft'), cssVar('--ink-faint')]
  const series = exp.series.map((s, i) => ({
    name: s.name,
    type: 'line' as const,
    stack: 'ia',
    areaStyle: { opacity: 0.75 },
    symbol: 'none',
    smooth: true,
    lineStyle: { width: 0.5 },
    color: palette[i % palette.length],
    data: s.weights.map((w) => Number((w * 100).toFixed(2))),
  }))
  series.push({
    name: '现金',
    type: 'line' as const,
    stack: 'ia',
    areaStyle: { opacity: 0.5 },
    symbol: 'none',
    smooth: true,
    lineStyle: { width: 0.5 },
    color: cssVar('--line'),
    data: exp.cash.map((w) => Number((w * 100).toFixed(2))),
  })
  setThemed(iaExpChart, {
    tooltip: { trigger: 'axis' },
    legend: { bottom: 0, type: 'scroll' },
    grid: { left: 48, right: 20, bottom: 44, top: 24, containLabel: true },
    xAxis: {
      type: 'category', data: exp.dates, boundaryGap: false,
      axisLabel: { formatter: (v: string) => v.slice(0, 7) },
    },
    yAxis: {
      type: 'value', name: '仓位(%)', min: 0, max: 100,
      splitLine: { lineStyle: { type: 'dashed' } },
    },
    series,
  })
}

// 稳健性体检（FR-20，Task 18）
const rbBlock = computed<RobustnessBlock | undefined>(() => mr.value?.robustness)
const rbOk = computed(() => rbBlock.value?.status === 'ok')
const rbHistEl = ref<HTMLDivElement | null>(null)
let rbHistChart: echarts.ECharts | null = null

const rbHalfRows = computed(() => rbBlock.value?.half_year_matrix ?? [])
const rbWindows = computed<RobustWindow[]>(
  () => rbBlock.value?.rolling?.windows ?? [])
const rbSensRows = computed<RobustSensitivityRow[]>(
  () => rbBlock.value?.benchmark_sensitivity ?? [])

function rbDistCells(d: { median: number | null; min: number | null; max: number | null; negative_ratio: number | null }) {
  return {
    median: pctSigned(d.median),
    min: pctSigned(d.min),
    max: pctSigned(d.max),
    neg: pct1(d.negative_ratio),
  }
}

const rbLossText = computed(() => {
  const w = rbBlock.value?.longest_loss_window
  if (!w || w.days === 0 || !w.start_date) return '无（净值持续创新高）'
  return `${w.start_date} → ${w.end_date}（谷底 ${w.trough_date}）`
})

function initRbHistChart() {
  const wins = rbWindows.value
  if (!rbHistEl.value || wins.length === 0) return
  rbHistChart?.dispose()
  rbHistChart = echarts.init(rbHistEl.value)
  const labels = wins[0].histogram.map((b) => b.label)
  const colors = [cssVar('--blue'), cssVar('--gold')]
  setThemed(rbHistChart, {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { bottom: 0 },
    grid: { left: 40, right: 20, bottom: 40, top: 24, containLabel: true },
    xAxis: { type: 'category', data: labels, axisLabel: { interval: 0, fontSize: 10 } },
    yAxis: { type: 'value', name: '窗口数', minInterval: 1, splitLine: { lineStyle: { type: 'dashed' } } },
    series: wins.map((w, i) => ({
      name: `${w.window} 周滚动收益`,
      type: 'bar' as const,
      barMaxWidth: 26,
      color: colors[i % colors.length],
      data: w.histogram.map((b) => b.count),
    })),
  })
}

const mrKpis = computed(() => {
  const d = mr.value
  if (!d) return []
  return [
    {
      label: '上涨捕获率',
      value: d.opportunity.up_capture === null ? '—' : pct1(d.opportunity.up_capture),
      sub: `${d.opportunity.n_bull_weeks} 个上涨周`,
      color: cssVar('--red'),
    },
    {
      label: '踏空周占比',
      value: pct1(d.opportunity.miss_ratio),
      sub: '基准上涨而策略未涨',
      color: cssVar('--ink'),
    },
    {
      label: '反弹平均弹性',
      value: d.rebound.avg_elasticity === null ? '—' : `${num(d.rebound.avg_elasticity, 2)}x`,
      sub: `${d.rebound.n_segments} 个下跌反弹段`,
      color: cssVar('--gold'),
    },
    {
      label: '假突破磨损',
      value: `${d.neutral.whipsaw_count} 次`,
      sub: '5 日内同票平仓且亏损',
      color: cssVar('--red'),
    },
  ]
})

const mrStateRows = computed(() => {
  const d = mr.value
  if (!d) return []
  return MR_STATE_ORDER
    .map((k) => ({ key: k, r: d.regime_table[k] }))
    .filter((x) => !!x.r)
    .map(({ key, r }) => ({
      key,
      label: r.label_cn,
      weeks: r.weeks,
      ratio: r.ratio === null ? '—' : pct1(r.ratio),
      strategyRaw: r.strategy_return,
      strategy: r.strategy_return === null ? '—' : pctSigned(r.strategy_return),
      benchmark: r.benchmark_return === null ? '—' : pctSigned(r.benchmark_return),
      excessRaw: r.excess_return,
      excess: r.excess_return === null ? '—' : pctSigned(r.excess_return),
      win: r.win_rate === null ? '—' : pct1(r.win_rate),
      dd: r.max_drawdown === null ? '—' : pct(r.max_drawdown),
      turnover: r.turnover === null ? '—' : `${num(r.turnover, 2)}x`,
      cost: r.cost_ratio === null ? '—' : pct1(r.cost_ratio),
    }))
})

const mrBigUpRows = computed(() => {
  const d = mr.value
  if (!d) return []
  return d.opportunity.big_up_tests.map((t) => ({
    threshold: `≥ +${(t.threshold * 100).toFixed(0)}%`,
    n: t.n,
    strategyRaw: t.avg_strategy,
    strategy: t.avg_strategy === null ? '—' : pctSigned(t.avg_strategy),
    benchmark: t.avg_benchmark === null ? '—' : pctSigned(t.avg_benchmark),
    win: t.win_rate === null ? '—' : pct1(t.win_rate),
  }))
})

const mrOppCatRows = computed(() => {
  const d = mr.value
  if (!d) return []
  return Object.entries(d.opportunity.cats).map(([name, c]) => ({
    name,
    count: c.count,
    avgRaw: c.avg_strategy,
    avg: c.avg_strategy === null ? '—' : pctSigned(c.avg_strategy),
  }))
})

const mrReboundRows = computed(() => {
  const d = mr.value
  if (!d) return []
  return d.rebound.segments.map((s) => ({
    start: s.start_date,
    trough: s.trough_date,
    end: s.end_date,
    weeks: s.weeks,
    bRebound: s.benchmark_rebound_pct === null ? '—' : pctSigned(s.benchmark_rebound_pct),
    sReboundRaw: s.strategy_rebound_pct,
    sRebound: s.strategy_rebound_pct === null ? '—' : pctSigned(s.strategy_rebound_pct),
    elasticity: s.elasticity === null ? '—' : `${num(s.elasticity, 2)}x`,
    bRecover: s.benchmark_recovered
      ? (s.benchmark_recover_days === null ? '—' : `${s.benchmark_recover_days}天`)
      : '未收复',
    sRecover: s.strategy_recovered
      ? (s.strategy_recover_days === null ? '—' : `${s.strategy_recover_days}天`)
      : '未收复',
  }))
})

const mrNeutralRows = computed(() => {
  const d = mr.value
  if (!d) return []
  const n = d.neutral
  const atp = n.avg_trade_pnl
  const pnlTxt = (v: number | null, c: number) =>
    v === null ? '—' : `${num(v, 0)} 元（${c} 笔）`
  return [
    { k: '震荡周占比', v: n.range_ratio === null ? '—' : pct1(n.range_ratio), raw: 0 },
    { k: '震荡周累计收益', v: n.cumulative_return === null ? '—' : pctSigned(n.cumulative_return), raw: n.cumulative_return ?? 0 },
    { k: '震荡周拼接等效年化（52/n，非自然日历年化）', v: n.annualized_return === null ? '—' : pctSigned(n.annualized_return), raw: n.annualized_return ?? 0 },
    { k: '震荡周胜率', v: n.win_rate === null ? '—' : pct1(n.win_rate), raw: 0 },
    { k: '震荡交易日数', v: `${n.n_range_days} 天`, raw: 0 },
    { k: '月均交易次数', v: n.monthly_trades === null ? '—' : num(n.monthly_trades, 1), raw: 0 },
    { k: '年化换手率（双边）', v: n.annual_turnover === null ? '—' : `${num(n.annual_turnover, 2)}x`, raw: 0 },
    { k: '成本占盈利平仓毛利比', v: n.cost_gross_ratio === null ? '—' : pct1(n.cost_gross_ratio), raw: 0 },
    { k: '假突破磨损', v: `${n.whipsaw_count} 次（${n.whipsaw_days} 个交易日）`, raw: 0 },
    {
      k: '笔均毛PnL 趋势/震荡',
      v: `${pnlTxt(atp.trend, atp.trend_count)} / ${pnlTxt(atp.range, atp.range_count)}`,
      raw: 0,
    },
  ]
})

async function recomputeMr() {
  const id = currentRecord.value?.id
  if (!id) return
  mrRecomputing.value = true
  mrRecomputeMsg.value = ''
  mrRecomputeWarn.value = false
  try {
    const res = await recomputeMarketRegime(id)
    mrRecomputeMsg.value = res.status === 'completed'
      ? '重新计算完成'
      : `重新计算未完成：${res.error || res.status}`
    detail.value = await getBacktestDetail(id, acceptanceProfile.value)
    await nextTick()
    initCharts()
    if (!mrCollapsed.value) initMrCharts()
  } catch (e) {
    mrRecomputeMsg.value = `重新计算失败：${errMsg(e)}`
  } finally {
    mrRecomputing.value = false
  }
}

async function expandMrSection() {
  if (!mrCollapsed.value) return
  mrCollapsed.value = false
  await nextTick()
  initMrCharts()
}

async function recomputeRb() {
  const id = currentRecord.value?.id
  if (!id) return
  rbRecomputing.value = true
  rbRecomputeMsg.value = ''
  rbRecomputeWarn.value = false
  try {
    const res = await recomputeRobustness(id)
    rbRecomputeMsg.value = res.status === 'completed'
      ? '重新计算完成'
      : `重新计算未完成：${res.error || res.status}`
    rbRecomputeWarn.value = res.status !== 'completed'
    detail.value = await getBacktestDetail(id, acceptanceProfile.value)
    await nextTick()
    if (!rbCollapsed.value && rbOk.value) initRbHistChart()
    if (!pCollapsed.value) renderPRolling()
  } catch (e) {
    rbRecomputeMsg.value = `重新计算失败：${errMsg(e)}`
    rbRecomputeWarn.value = true
  } finally {
    rbRecomputing.value = false
  }
}

async function expandRbSection() {
  rbCollapsed.value = false
}

async function toggleRbSection() {
  rbCollapsed.value = !rbCollapsed.value
}

// ===== 换池稳健性对比（Tier2）=====
const showCompare = ref(false)
const pools = ref<{ id: number; code: string; name: string }[]>([])
const compareForm = ref({
  pool_ids: [] as number[],
  start_date: '',
  end_date: '',
  dividend_mode: 'exact',
})
const comparing = ref(false)
const compareResult = ref<{ comparisons: any[] } | null>(null)
const compareMsg = ref('')
// 默认推荐池：风格差异较大的备选池（成长/红利/热点），按名称匹配，改名则自动降级不预选
const RECOMMENDED_POOL_NAMES = ['成长精选', '红利精选', '热点精选']
const recommendedPoolIds = computed(() =>
  pools.value.filter((p) => RECOMMENDED_POOL_NAMES.includes(p.name)).map((p) => p.id))

async function openCompare() {
  compareResult.value = null
  compareMsg.value = ''
  compareForm.value = {
    pool_ids: [],
    start_date: currentRecord.value?.start_date || '',
    end_date: currentRecord.value?.end_date || '',
    dividend_mode: 'exact',
  }
  try {
    pools.value = await getStockPools()
  } catch { pools.value = [] }
  compareForm.value.pool_ids = recommendedPoolIds.value  // 默认预选推荐池
  showCompare.value = true
}

function selectRecommended() {
  compareForm.value.pool_ids = [...recommendedPoolIds.value]
}

async function submitCompare() {
  const psId = currentRecord.value?.portfolio_strategy_id
  if (!psId) { compareMsg.value = '缺少源组合'; return }
  if (!compareForm.value.pool_ids.length) { compareMsg.value = '请至少选择一个备选股票池'; return }
  if (!compareForm.value.start_date || !compareForm.value.end_date) { compareMsg.value = '请选择起止日期'; return }
  comparing.value = true
  compareMsg.value = ''
  try {
    const res = await compareBacktestPools({
      portfolio_strategy_id: psId,
      pool_ids: compareForm.value.pool_ids,
      start_date: compareForm.value.start_date,
      end_date: compareForm.value.end_date,
      dividend_mode: compareForm.value.dividend_mode as 'front' | 'back' | 'dual' | 'exact',
    })
    compareResult.value = res
  } catch (e) {
    compareMsg.value = `对比失败：${errMsg(e)}`
  } finally {
    comparing.value = false
  }
}

function compareOosCagr(c: any): string {
  const oos = c?.robustness?.oos?.out_of_sample
  return oos?.cagr === null || oos?.cagr === undefined ? '—' : pct(oos.cagr)
}

async function toggleMrSection() {
  mrCollapsed.value = !mrCollapsed.value
  if (!mrCollapsed.value) {
    await nextTick()
    initMrCharts()
  }
}

function initMrCharts() {
  if (!mr.value) return
  initMrStateChart()
  initMrReboundChart()
  initStDispChart()
  initStCorrChart()
  initStQuadChart()
  if (iaOk.value) initIaExpChart()
  if (rbOk.value) initRbHistChart()
}

function initMrStateChart() {
  if (!mrStateEl.value || !mr.value) return
  const d = mr.value
  const rows = MR_STATE_ORDER
    .map((k) => d.regime_table[k])
    .filter((r): r is MarketRegimeStateRow => !!r)
  const mkSeries = (name: string, pick: (r: MarketRegimeStateRow) => number | null, color: string) => ({
    name,
    type: 'bar' as const,
    data: rows.map((r) => {
      const v = pick(r)
      return v === null ? null : Number((v * 100).toFixed(2))
    }),
    itemStyle: { color },
  })
  mrStateChart?.dispose()
  mrStateChart = echarts.init(mrStateEl.value)
  setThemed(mrStateChart, {
    tooltip: { trigger: 'axis' },
    legend: { bottom: 0 },
    grid: { left: 56, right: 24, bottom: 40, top: 40, containLabel: true },
    xAxis: { type: 'category', data: rows.map((r) => r.label_cn) },
    yAxis: {
      type: 'value', name: '区间累计收益(%)', scale: true,
      splitLine: { lineStyle: { type: 'dashed' } },
    },
    series: [
      mkSeries('策略', (r) => r.strategy_return, cssVar('--red')),
      mkSeries('基准', (r) => r.benchmark_return, cssVar('--blue')),
      mkSeries('超额', (r) => r.excess_return, cssVar('--gold')),
    ],
  })
}

function initMrReboundChart() {
  if (!mrReboundEl.value || !mr.value) return
  const segs = mr.value.rebound.segments
  if (segs.length === 0) return
  mrReboundChart?.dispose()
  mrReboundChart = echarts.init(mrReboundEl.value)
  setThemed(mrReboundChart, {
    tooltip: { trigger: 'axis' },
    legend: { bottom: 0 },
    grid: { left: 56, right: 24, bottom: 40, top: 40, containLabel: true },
    xAxis: { type: 'category', data: segs.map((s, i) => `段${i + 1} ${s.start_date}~${s.end_date}`) },
    yAxis: {
      type: 'value', name: '反弹幅(%)', scale: true,
      splitLine: { lineStyle: { type: 'dashed' } },
    },
    series: [
      {
        name: '基准反弹', type: 'bar',
        data: segs.map((s) => s.benchmark_rebound_pct === null ? null : Number((s.benchmark_rebound_pct * 100).toFixed(2))),
        itemStyle: { color: cssVar('--blue') },
      },
      {
        name: '策略反弹', type: 'bar',
        data: segs.map((s) => s.strategy_rebound_pct === null ? null : Number((s.strategy_rebound_pct * 100).toFixed(2))),
        itemStyle: { color: cssVar('--red') },
      },
    ],
  })
}

function initStDispChart() {
  if (!stDispEl.value || !mr.value) return
  const disp = mr.value.dispersion
  if (!disp.series.length) return
  stDispChart?.dispose()
  stDispChart = echarts.init(stDispEl.value)
  const dates = disp.series.map((s) => s.date)
  const vals = disp.series.map((s) => Number((s.dispersion * 100).toFixed(3)))
  setThemed(stDispChart, {
    tooltip: { trigger: 'axis' },
    grid: { left: 56, right: 24, bottom: 40, top: 30, containLabel: true },
    xAxis: { type: 'category', data: dates, boundaryGap: false,
      axisLabel: { formatter: (v: string) => v.slice(0, 7) } },
    yAxis: {
      type: 'value', name: '分化度(%)', scale: true,
      splitLine: { lineStyle: { type: 'dashed' } },
    },
    series: [{
      name: '宽基截面分化度', type: 'line', data: vals, smooth: true, symbol: 'none',
      lineStyle: { color: cssVar('--accent'), width: 1.6 },
      areaStyle: { color: hexToRgba(cssVar('--accent'), 0.08) },
    }],
  })
}

function buildCorrHeatmap(
  chart: echarts.ECharts,
  cd: { dates: string[]; codes: string[]; names: string[]; corr: Record<string, (number | null)[]> },
) {
  // 热力图 data: [xIdx, yIdx, value]
  const data: [number, number, number][] = []
  cd.codes.forEach((code, yi) => {
    const arr = cd.corr[code] || []
    arr.forEach((v, xi) => {
      if (v !== null && !Number.isNaN(v)) {
        data.push([xi, yi, Number(v.toFixed(2))])
      }
    })
  })
  setThemed(chart, {
    tooltip: { position: 'top' },
    grid: { left: 80, right: 24, bottom: 60, top: 20, containLabel: true },
    xAxis: {
      // 热力图两轴必须是 band 轴（boundaryGap 默认 true）。曾误设 boundaryGap:false
      // （折线图的习惯），ECharts 抛 "Heatmap on cartesian must have two axes with
      // boundaryGap true" 并中断 initMrCharts 后续图表 → 七/七-B 空白且八/九 从未初始化。
      type: 'category', data: cd.dates,
      axisLabel: { formatter: (v: string) => v.slice(0, 7), interval: Math.floor(cd.dates.length / 8) },
    },
    yAxis: { type: 'category', data: cd.names },
    visualMap: {
      min: -1, max: 1, calculable: true, orient: 'horizontal', left: 'center', bottom: 0,
      inRange: { color: [cssVar('--green'), cssVar('--line'), cssVar('--red')] },
    },
    series: [{
      name: '滚动相关', type: 'heatmap', data,
      label: { show: false },
      emphasis: { itemStyle: { shadowBlur: 6, shadowColor: cssVar('--overlay') } },
    }],
  })
}

function initStCorrChart() {
  if (!stCorrEl.value || !stCorrData.value) return
  stCorrChart?.dispose()
  stCorrChart = echarts.init(stCorrEl.value)
  buildCorrHeatmap(stCorrChart, stCorrData.value)
}

// 增强A：巨潮四象限纯风格暴露热力图
function initStQuadChart() {
  if (!stQuadEl.value || !stQuadData.value) return
  stQuadChart?.dispose()
  stQuadChart = echarts.init(stQuadEl.value)
  buildCorrHeatmap(stQuadChart, stQuadData.value)
}

function scrollToSection(anchor: string) {
  if (anchor === 'crisis-alpha') {
    void expandCaSection().then(() => {
      crisisAlphaSectionEl.value?.scrollIntoView({ behavior: 'smooth' })
    })
  }
  if (anchor === 'market-regime') {
    void expandMrSection().then(() => {
      marketRegimeSectionEl.value?.scrollIntoView({ behavior: 'smooth' })
    })
  }
  if (anchor === 'robustness') {
    expandRbSection()
    robustnessSectionEl.value?.scrollIntoView({ behavior: 'smooth' })
  }
}

async function onDelete(id: number) {
  if (!confirm('确定删除该回测记录？删除后不可恢复。')) return
  try {
    await deleteBacktestRecord(id)
    await load()
  } catch (e) {
    alert(`删除失败：${errMsg(e)}`)
  }
}

// K1：协作式取消（引擎在下一根 bar 前退出，记录最终标「已取消」+ 进度）
const canceling = ref<Record<number, boolean>>({})
async function onCancel(id: number) {
  if (!confirm('确定取消该回测？已跑部分不会保留（不落半截结果）。')) return
  canceling.value = { ...canceling.value, [id]: true }
  try {
    await cancelBacktestRecord(id)
    // 引擎在下一根 bar 前响应；轮询一次 promptly 看到 canceled 状态
    await load()
  } catch (e) {
    alert(`取消失败：${errMsg(e)}`)
  } finally {
    const next = { ...canceling.value }
    delete next[id]
    canceling.value = next
  }
}

// ===== 回测续跑：起始日期不变、截止日期后调，只跑新增时期并接上原记录 =====
const showResumeModal = ref(false)
const resumeRecordId = ref<number | null>(null)
const resumePrecheck = ref<BacktestResumePrecheck | null>(null)
const resumePrecheckErr = ref('')
const resumeEndDate = ref('')
const resumeBusy = ref(false)
const resumeResult = ref<BacktestResumeResult | null>(null)
const resumeProgress = ref<BacktestResumeProgress | null>(null)
const resumeNotice = ref('')
const resumeErr = ref('')
let resumePollTimer: ReturnType<typeof setInterval> | null = null

function stopResumeProgressPoll() {
  if (resumePollTimer) { clearInterval(resumePollTimer); resumePollTimer = null }
}

function resumeStageText(status: string): string {
  return status === 'done' ? '完成'
    : status === 'running' ? '进行中'
      : status === 'skipped' ? '未执行' : '等待'
}

function resumeSecText(v: number | null | undefined): string {
  return v === null || v === undefined ? '' : `${Number(v).toFixed(1)}s`
}

function todayIso(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

function nextDayIso(iso: string): string {
  const d = new Date(iso + 'T00:00:00')
  d.setDate(d.getDate() + 1)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

async function openResumeModal(r: BacktestRecordItem) {
  stopResumeProgressPoll()
  showResumeModal.value = true
  resumeRecordId.value = r.id
  resumePrecheck.value = null
  resumePrecheckErr.value = ''
  resumeResult.value = null
  resumeProgress.value = null
  resumeNotice.value = ''
  resumeErr.value = ''
  const endIso = r.end_date || todayIso()
  resumeEndDate.value = todayIso() > endIso ? todayIso() : nextDayIso(endIso)
  try {
    resumePrecheck.value = await precheckBacktestResume(r.id)
  } catch (e) {
    resumePrecheckErr.value = errMsg(e)
  }
}

function closeResumeModal() {
  if (resumeBusy.value) return
  stopResumeProgressPoll()
  showResumeModal.value = false
  resumeRecordId.value = null
  resumePrecheck.value = null
  resumeResult.value = null
  resumeProgress.value = null
  resumeNotice.value = ''
}

async function submitResume() {
  if (resumeRecordId.value === null || !resumePrecheck.value?.ok) return
  const info = resumePrecheck.value.info
  if (!resumeEndDate.value || (info && resumeEndDate.value <= info.end_date)) {
    resumeErr.value = '新截止日期必须晚于原截止日期'
    return
  }
  if (!confirm(
    `确认续跑 #${resumeRecordId.value}「${info?.name || ''}」？\n\n`
    + `起始日 ${info?.start_date || ''} 不变，截止日 ${info?.end_date || ''} → ${resumeEndDate.value}。\n`
    + '只在原记录末尾追加新增日期的快照/成交/决策，并重算全期评估与派生分析；失败不改动原记录。'
  )) return
  resumeBusy.value = true
  resumeErr.value = ''
  resumeResult.value = null
  resumeProgress.value = null
  resumeNotice.value = ''
  const rid = resumeRecordId.value
  stopResumeProgressPoll()
  const pollProgress = async () => {
    try {
      const p = await getBacktestResumeProgress(rid)
      if (resumeRecordId.value === rid) resumeProgress.value = p
    } catch { /* 进度轮询失败不影响续跑主请求 */ }
  }
  void pollProgress()
  resumePollTimer = setInterval(pollProgress, 2000)
  let resumeSent = false
  try {
    resumeSent = true
    const result = await resumeBacktestRecord(rid, resumeEndDate.value)
    resumeResult.value = result
    // 先按返回结果同步列表行，再刷新全表；即便全表刷新失败，列表也立即是新的
    syncRecordRow(rid, { end_date: result.end_date, status: 'completed' })
    await load()
    if (currentRecord.value?.id === rid) {
      await openDetail(rid)
    }
  } catch (e) {
    resumeErr.value = errMsg(e)
    if (resumeSent) {
      // 长耗时 POST 可能因连接中断丢失响应，但后端往往已提交成功；
      // 主动刷新列表核对，截止日已更新则按成功收尾，避免列表/详情不一致。
      await load()
      const row = records.value.find((r) => r.id === rid)
      if (row?.end_date === resumeEndDate.value) {
        resumeErr.value = ''
        resumeNotice.value = `续跑已在后端完成：截止日已更新为 ${resumeEndDate.value}，列表已同步。`
      }
    }
  } finally {
    stopResumeProgressPoll()
    await pollProgress()
    resumeBusy.value = false
  }
}

function backToList() {
  currentRecord.value = null
  detail.value = null
  capitalDerive.value = null
  capitalDeriveError.value = ''
  capitalDeriveNotDerivable.value = ''
  // 详情页共 20+ 个图表实例，全部随详情销毁——只 dispose 两个会残留
  // 其余实例（模块级变量仍持有），反复进出详情会累积泄漏。
  disposeAllCharts()
}

// 详情页「样本外验证 未执行 → 立即发起验证」：把当前回测的组合/名称/区间/评估口径
// 带入回归验证页预填表单（经 sessionStorage 接力，BacktestAnalysis 挂载后消费）。
function prefillWalkForward() {
  const r = currentRecord.value
  if (!r) return
  sessionStorage.setItem('wf_prefill', JSON.stringify({
    portfolio_strategy_id: r.portfolio_strategy_id,
    name: `${r.name}-WF`,
    start_date: r.start_date ?? '',
    end_date: r.end_date ?? '',
    evaluation_profile: r.evaluation_profile || 'absolute',
  }))
}


// ===== 指标构建（18 项，参考 quant-cy buildMetricsList）=====
// 指标行；group 非空时为分组标题（跨两列渲染），label/value/cls 为空
interface MetricRow {
  group?: string
  label?: string
  value?: string
  cls?: string
  hint?: string
}
function _group(name: string): MetricRow { return { group: name } }
// 夏普口径标注（P3，与后端 evaluator.py 一致）：日频收益、年化×√252、rf=2%、分子 CAGR
const SHARPE_HINT = '口径：日收益按日聚合（每日收盘快照），年化波动×√252，无风险利率 2%，分子为年化收益（CAGR）'
const INITIAL_EQUITY_HINT = '从回测初始权益起算，包含首日交易盈亏；分钟快照先聚合到每日收盘'
function buildMetrics(m: BacktestEvaluationItem | null | undefined): MetricRow[] {
  if (!m) return []
  const retVolRatio = m.annual_return != null && m.volatility
    ? m.annual_return / m.volatility : null
  // 单位敞口上行效率：上行捕获率 ÷ Beta。>1 = 每 1 份市场敞口捕获的涨幅超过
  // 市场本身（持仓个股平均强于指数，选股贡献）；<1 = 弹性弱于指数。
  const upPerBeta = m.beta != null && m.beta > 0 && m.up_capture_ratio != null
    ? m.up_capture_ratio / m.beta : null
  return [
    { label: '总收益', value: pct(m.total_return), cls: valueClass(m.total_return), hint: INITIAL_EQUITY_HINT },
    { label: '年化收益', value: pct(m.annual_return), cls: valueClass(m.annual_return), hint: INITIAL_EQUITY_HINT },
    { label: '最大回撤', value: pct(m.max_drawdown), cls: 'text-red', hint: INITIAL_EQUITY_HINT },
    { label: '年化波动率', value: pct(m.volatility), cls: 'text-orange' },
    { label: '夏普比率', value: num(m.sharpe_ratio, 2), cls: 'text-blue', hint: SHARPE_HINT },
    { label: '卡玛比率', value: num(m.calmar_ratio, 2), cls: 'text-blue' },
    { label: '索提诺比率', value: num(m.sortino_ratio, 2), cls: 'text-blue' },
    {
      label: '年化下行波动率',
      value: pct(m.downside_volatility),
      cls: 'text-orange',
      hint: '口径：仅取日收益 < 0 的样本求均方根 × √252（无风险利率不参与），与索提诺比率分母同口径；越低表示下行风险越小',
    },
    { label: 'VaR (95%)', value: pct(m.var_95), cls: 'text-red' },
    { label: 'CVaR (95%)', value: pct(m.cvar_95), cls: 'text-red' },
    { label: '收益/波动比', value: num(retVolRatio, 2), cls: 'text-blue' },
    { label: '平均修复天数', value: num(m.avg_recovery_days, 0), cls: 'text-orange' },
    { label: '最大修复天数', value: num(m.max_recovery_days, 0), cls: 'text-orange' },
    { label: '胜率', value: pct(m.win_rate), cls: 'text-blue', hint: '按平仓批次（FIFO 配对）计算：盈利批次 / 总平仓批次；未平仓持仓不计入' },
    { label: '盈亏比', value: num(m.profit_factor, 2), cls: 'text-blue', hint: '总盈利额 / 总亏损额，按平仓批次（FIFO 配对）汇总' },
    { label: '成交笔数', value: String(m.total_trades ?? '—'), cls: '', hint: '买卖成交记录条数（含加仓、减仓、分批买卖）' },
    { label: '平仓批次', value: String(m.closed_trades ?? '—'), cls: '', hint: 'FIFO 配对后的完整平仓批次数量，胜率与盈亏比的分母' },
    { label: '平均持仓天数', value: num(m.avg_holding_days, 1), cls: 'text-blue' },
    { label: 'Ulcer指数', value: num(m.ulcer_index, 2), cls: 'text-orange' },
    { label: '收益稳定性', value: num(m.return_stability, 2), cls: 'text-blue' },

    // —— regime-alpha suite：基准相对 / 磨损仓位 / 持仓结构 / 路径质量 ——
    _group('基准相对'),
    { label: 'Beta', value: num(m.beta, 2), cls: 'text-blue' },
    { label: 'Jensen Alpha', value: pctSigned(m.jensen_alpha), cls: valueClass(m.jensen_alpha) },
    { label: '年化超额收益', value: pctSigned(m.excess_annual_return), cls: valueClass(m.excess_annual_return) },
    { label: '跟踪误差', value: pct(m.tracking_error), cls: 'text-blue' },
    { label: '信息比率', value: num(m.information_ratio, 2), cls: valueClass(m.information_ratio) },
    { label: '上行捕获率', value: pct1(m.up_capture_ratio), cls: 'text-blue' },
    { label: '下行捕获率', value: pct1(m.down_capture_ratio), cls: 'text-blue' },
    {
      label: '单位敞口上行效率',
      value: upPerBeta == null ? '—' : `${num(upPerBeta, 2)}×`,
      cls: 'text-blue',
      hint: '上行捕获率 ÷ Beta：每 1 份市场敞口捕获的上涨幅度倍数。>1 表示持仓个股平均强于指数（超额来自选股）；<1 表示弹性弱于指数',
    },
    { label: '超额最大回撤', value: pct(m.excess_max_drawdown), cls: valueClass(m.excess_max_drawdown), hint: '几何相对净值口径：逐日 (1+策略收益)/(1+基准收益)-1 累乘后计算最大回撤' },
    {
      label: '超额卡玛比率',
      value: num(m.excess_calmar_ratio, 2),
      cls: 'text-blue',
      hint: '口径：年化超额收益 ÷ |超额最大回撤|；超额最大回撤为 0 时无意义（显示 —）。>1 表示年化超额足以覆盖其自身回撤',
    },

    _group('磨损与仓位'),
    { label: '年化换手率（双边）', value: m.annual_turnover == null ? '—' : `${num(m.annual_turnover, 2)}×/年`, cls: 'text-blue' },
    { label: '交易成本/日均总资产', value: pct1(m.total_cost_ratio), cls: 'text-orange' },
    { label: '平均仓位利用率', value: pct1(m.avg_position_utilization), cls: 'text-blue' },
    { label: '空仓日占比', value: pct1(m.empty_days_ratio), cls: 'text-orange' },

    _group('持仓结构'),
    { label: '最大单票权重', value: pct1(m.max_single_weight), cls: 'text-orange' },
    { label: 'HHI 集中度', value: num(m.hhi, 3), cls: 'text-orange' },

    _group('路径质量'),
    { label: '最长连亏天数', value: num(m.max_consecutive_loss_days, 0), cls: 'text-orange' },
    { label: '最长连盈天数', value: num(m.max_consecutive_profit_days, 0), cls: 'text-orange' },
    { label: '最差日收益', value: pctSigned(m.worst_daily_return), cls: valueClass(m.worst_daily_return) },
    { label: '最差周收益', value: pctSigned(m.worst_weekly_return), cls: valueClass(m.worst_weekly_return) },
    { label: '收益偏度', value: num(m.return_skewness, 2), cls: 'text-blue' },
    { label: '收益峰度', value: num(m.return_kurtosis, 2), cls: 'text-blue' },
  ]
}

// 组合整体 18 项指标
const portfolioMetrics = computed(() => buildMetrics(detail.value?.evaluations))

// ===== 综合评分卡 =====
interface ScoreDimension { label: string; score: number; max: number; comment: string }
interface StrategyScore {
  total: number; rawTotal: number; timeFactor: number; confidencePct: number; sampleYears: number
  grade: 'A' | 'B' | 'C' | 'D'; gradeLabel: string
  dimensions: ScoreDimension[]; summary: string[]
}

// 综合评分时间因子：样本时长置信度，短周期按比例折扣（满该年数记 100%）
const SCORE_REFERENCE_YEARS = 3

function scoreStrategy(m: BacktestEvaluationItem | null | undefined, sampleYears = 0): StrategyScore | null {
  if (!m) return null
  const sharpe = m.sharpe_ratio ?? 0
  const calmar = m.calmar_ratio ?? 0
  const sortino = m.sortino_ratio ?? 0
  const maxDd = Math.abs(m.max_drawdown ?? 0)
  const ulcer = m.ulcer_index ?? 0
  const stability = m.return_stability ?? 0
  const costRatio = m.total_cost_ratio ?? 0
  const winRate = m.win_rate ?? 0
  const util = m.avg_position_utilization ?? 0
  const emptyDays = m.empty_days_ratio ?? 0

  const riskAdj = Math.min(sharpe / 3, 1) * 15 + Math.min(calmar / 3, 1) * 10 + Math.min(sortino / 3, 1) * 5
  const ddCtrl = Math.max(0, 15 - maxDd * 50) + Math.max(0, 5 - ulcer * 100)
  const stabScore = stability * 15
  const costScore = Math.max(0, 10 - costRatio * 20) + winRate * 5
  const utilScore = Math.min(util * 20, 20) + Math.max(0, 10 - emptyDays * 10)

  // 时间因子：样本时长置信度，短于参考年数按比例折扣；总分 = 原始分 × 时间因子
  const timeFactor = Math.min(sampleYears / SCORE_REFERENCE_YEARS, 1)
  const rawTotal = riskAdj + ddCtrl + stabScore + costScore + utilScore
  const total = Math.round(rawTotal * timeFactor)
  const grade = total >= 80 ? 'A' : total >= 60 ? 'B' : total >= 40 ? 'C' : 'D'
  const gradeLabel = { A: '优秀', B: '良好', C: '一般', D: '较差' }[grade]

  const summary: string[] = []
  const highlights: string[] = []
  const issues: string[] = []

  // 亮点
  if (sharpe >= 1.5) highlights.push(`夏普 ${sharpe.toFixed(2)} / 卡玛 ${calmar.toFixed(2)} / 索提诺 ${sortino.toFixed(2)}，风险调整收益优秀`)
  if (maxDd <= 0.1) highlights.push(`最大回撤 ${(maxDd * 100).toFixed(2)}%，回撤控制优秀`)
  if (stability >= 0.9) highlights.push(`收益稳定性 R²=${stability.toFixed(2)}，净值曲线平滑`)
  if ((m.profit_factor ?? 0) >= 2) highlights.push(`盈亏比 ${(m.profit_factor ?? 0).toFixed(2)}，胜率 ${((m.win_rate ?? 0) * 100).toFixed(1)}%，截断亏损让利润奔跑`)
  if (ulcer <= 0.05) highlights.push(`Ulcer 指数 ${ulcer.toFixed(2)}，回撤深度极浅`)

  // 问题
  if (costRatio > 0.08) issues.push(`交易成本/日均总资产 ${(costRatio * 100).toFixed(1)}%，年化换手 ${(m.annual_turnover ?? 0).toFixed(1)} 次，成本侵蚀明显`)
  if (util < 0.3) issues.push(`仓位利用率 ${(util * 100).toFixed(1)}%，空仓日 ${(emptyDays * 100).toFixed(1)}%，资金闲置较多`)
  if ((m.return_kurtosis ?? 0) > 10) issues.push(`收益峰度 ${(m.return_kurtosis ?? 0).toFixed(1)}，尾部风险大（最差日 ${((m.worst_daily_return ?? 0) * 100).toFixed(2)}%）`)
  if ((m.max_consecutive_profit_days ?? 0) > 500) issues.push(`最长连盈 ${m.max_consecutive_profit_days} 天，交易信号触发频率低`)

  // 超额回撤说明
  const beta = m.beta ?? 0
  if (beta < 0.3) issues.push(`超额回撤 ${((m.excess_max_drawdown ?? 0) * 100).toFixed(1)}% 可忽略（β=${beta.toFixed(2)}，非指数增强策略）`)

  // 优化方向
  const suggestions: string[] = []
  if (costRatio > 0.08) suggestions.push('降低换手率')
  if (util < 0.3) suggestions.push('提高仓位利用率')
  if ((m.return_kurtosis ?? 0) > 10) suggestions.push('控制尾部风险')

  if (highlights.length) summary.push(`亮点：${highlights.join('；')}`)
  if (issues.length) summary.push(`关注：${issues.join('；')}`)
  if (suggestions.length) summary.push(`优化方向：${suggestions.join(' + ')}`)

  return {
    total, rawTotal: Math.round(rawTotal), timeFactor,
    confidencePct: Math.round(timeFactor * 100), sampleYears,
    grade, gradeLabel,
    dimensions: [
      { label: '风险调整收益', score: Math.round(riskAdj), max: 30, comment: `夏普${sharpe.toFixed(2)} / 卡玛${calmar.toFixed(2)}` },
      { label: '回撤控制', score: Math.round(ddCtrl), max: 20, comment: `最大回撤${(maxDd * 100).toFixed(2)}%` },
      { label: '收益稳定性', score: Math.round(stabScore), max: 15, comment: `R²=${stability.toFixed(2)}` },
      { label: '交易效率', score: Math.round(costScore), max: 15, comment: `成本${(costRatio * 100).toFixed(1)}%` },
      { label: '仓位利用', score: Math.round(utilScore), max: 20, comment: `利用率${(util * 100).toFixed(1)}%` },
    ],
    summary,
  }
}

// 回测样本年数（按交易日估算，252 日/年），用于综合评分的时间因子
const backtestYears = computed(() => {
  const snaps = detail.value?.snapshots || []
  if (snaps.length < 2) return 0
  return (snaps.length - 1) / 252
})

const portfolioScore = computed(() => scoreStrategy(detail.value?.evaluations, backtestYears.value))

// 策略对比卡片
const strategyCards = computed(() => {
  const evals = detail.value?.strategy_evaluations || []
  return evals.map((s) => {
    const metrics = buildMetrics(s)
    // 检测缺失指标组（增强A：帮助用户理解为何显示「—」）
    const hasBenchmark = metrics.some(m => m.label === 'Beta' && m.value !== '—')
    const hasPosition = metrics.some(m => m.label === '最大单票权重' && m.value !== '—')
    // 区间内 0 成交且无持仓的策略：后端不下发指标/曲线（指标全空 = 前端「—」），
    // 此时不能套用「缺基准/缺持仓」提示，否则会误导成可重算修复。
    const noEquity = s.no_equity_curve === true
    const c = (detail.value?.strategy_contributions || []).find(x => x.strategy_id === s.strategy_id)
    return {
      strategy_id: s.strategy_id,
      strategy_name: s.strategy_name,
      metrics,
      noEquity,
      contributionRate: c?.contribution_rate ?? s.contribution_rate ?? null,
      contributionAmount: c?.contribution_amount ?? s.contribution_amount ?? null,
      initialAllocation: c?.initial_allocation ?? null,
      endingLedgerValue: c?.ending_ledger_value ?? null,
      minLedgerCash: c?.min_ledger_cash ?? s.min_ledger_cash ?? null,
      overdrawn: c?.overdrawn ?? s.overdrawn === true,
      hasMissing: !noEquity && (!hasBenchmark || !hasPosition),
      missingBenchmark: !noEquity && !hasBenchmark,
      missingPosition: !noEquity && !hasPosition,
    }
  })
})

// 组合整体缺失指标检测
const portfolioMissing = computed(() => {
  const m = detail.value?.evaluations
  if (!m) return { hasMissing: false, missingBenchmark: false, missingPosition: false }
  const metrics = buildMetrics(m)
  const hasBenchmark = metrics.some(r => r.label === 'Beta' && r.value !== '—')
  const hasPosition = metrics.some(r => r.label === '最大单票权重' && r.value !== '—')
  return {
    hasMissing: !hasBenchmark || !hasPosition,
    missingBenchmark: !hasBenchmark,
    missingPosition: !hasPosition,
  }
})

// 关键指标摘要（4 卡）
const summaryCards = computed(() => {
  const e = detail.value?.evaluations
  if (!e) return []
  return [
    { label: '总收益', value: pct(e.total_return), tone: 'positive' },
    { label: '年化收益', value: pct(e.annual_return), tone: 'positive' },
    { label: '最大回撤', value: pct(e.max_drawdown), tone: 'danger' },
    { label: '夏普比率', value: num(e.sharpe_ratio, 2), tone: 'neutral' },
  ]
})

// 整体表现 8 渐变卡
const { overallStats, subtitle, equityDates, portfolioCurve, capitalCaliber, drawdownEpisodes, reconciliation, hasBenchmark, benchmarkCurve, drawdownCurve, strategyCurves, strategyContributionCurves, strategyContributionSummary, portfolioReturnPct, excessCurve, returnsBuckets, hasReturnsBuckets, dailyBoxRows, monthlyBoxRows, fmtPp, signColor, tradesTable, fmtGateVal, qtyPair, fmtBarTime, layerLabel, actionLabel, EXIT_GATES, FILL_MATCH_TRADE_DAYS, fnum, tradeTypeLabel, reconResultLabel, reconResultTone, computeExitFills } = useBacktestMetrics({ detail, ca, num, pct, pct1, signalTypeLabel })

// 策略曲线口径：默认「收益贡献归因」（Σ贡献率 = 组合收益率）；
// 勾选后切换为「分账净值口径」（含跨策略融资，仅辅助参考）。
const showLedgerCurves = ref(false)
const activeStrategyCurves = computed(() =>
  showLedgerCurves.value || strategyContributionCurves.value.length === 0
    ? strategyCurves.value
    : strategyContributionCurves.value)
const contributionReconciled = computed(() => {
  const s = strategyContributionSummary.value
  return !!s && Math.abs(s.contribution_sum_rate - s.portfolio_total_return) < 1e-6
})
const tradingCalendar = computed<string[]>(() => {
  const d = detail.value as any
  const set = new Set<string>()
  for (const s of d?.snapshots || []) if (s?.snap_date) set.add(String(s.snap_date).slice(0, 10))
  for (const t of d?.trades || []) if (t?.bar_time) set.add(String(t.bar_time).slice(0, 10))
  for (const e of d?.decisions || []) if (e?.bar_time) set.add(String(e.bar_time).slice(0, 10))
  return [...set].sort()
})
function tradingDaysBetween(cal: string[], start: string, end: string): number {
  if (!cal.length || end <= start) return 0
  let i0 = 0
  while (i0 < cal.length && cal[i0] <= start) i0++
  let i1 = 0
  while (i1 < cal.length && cal[i1] <= end) i1++
  return Math.max(0, i1 - i0)
}
function matchExitFill(event: any, sellsByCode: Record<string, [string, ExitFill][]>, cal: string[]): [string, ExitFill] | null {
  const code = String(event?.stock_code || '')
  const t0 = new Date(String(event?.bar_time || ''))
  if (isNaN(t0.getTime())) return null
  for (const [ts, info] of sellsByCode[code] || []) {
    const t1 = new Date(ts)
    if (isNaN(t1.getTime())) continue
    if (t1.getTime() <= t0.getTime()) continue
    const sid = event?.strategy_id, tsid = info?.strategy_id
    if (sid != null && tsid != null && sid !== tsid) continue
    if (tradingDaysBetween(cal, String(event?.bar_time || '').slice(0, 10), String(ts).slice(0, 10)) > FILL_MATCH_TRADE_DAYS) return null
    return [ts, info]
  }
  return null
}
function fmtSignedMoney(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—'
  const n = Number(v)
  return (n >= 0 ? '+' : '-') + Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

// 聚合表按触发次数降序，高频闸门（最该调的参数）排最前。
const decisionSummary = computed<DecisionSummaryItem[]>(() =>
  [...(detail.value?.decision_summary || [])].sort((a, b) => b.count - a.count))
// 退出原因正交统计（与 exit_mode 无关）：后端 FIFO 现算，前端只读展示
const exitReasonStats = computed(() => detail.value?.exit_reason_stats ?? null)
const EXIT_REASON_LABEL: Record<string, string> = {
  stop_loss: '止损',
  take_profit: '止盈',
  trailing_stop: '移动止损',
  time_stop: '时间止损',
  corporate_action: '公司行为',
}
function exitReasonLabel(r: string): string { return EXIT_REASON_LABEL[r] || r }
const signalFunnel = computed(() => detail.value?.signal_funnel ?? null)
const executionAudit = computed(() => detail.value?.execution_audit ?? null)
const slippageComparable = computed(() => detail.value?.cost_capacity?.slippage?.comparable_to_configured ?? null)

// 下钻：点选某行（gate + param_name 唯一）展开该闸门逐事件明细。
const selectedKey = ref<string | null>(null)
function gateKey(s: DecisionSummaryItem): string { return `${s.gate}::${s.param_name || ''}` }
function toggleGate(s: DecisionSummaryItem) {
  const k = gateKey(s)
  selectedKey.value = selectedKey.value === k ? null : k
}
const selectedSummary = computed<DecisionSummaryItem | null>(() =>
  decisionSummary.value.find((s) => gateKey(s) === selectedKey.value) || null)
const selectedEvents = computed<DecisionEventItem[]>(() => {
  const sel = selectedSummary.value
  if (!sel) return []
  return (detail.value?.decisions || []).filter(
    (e) => e.gate === sel.gate && (e.param_name || '') === (sel.param_name || ''))
})

// 卖出成交按代码分组（时间升序），供触发事件逐笔匹配。
const exitFills = computed(() => computeExitFills(detail.value?.trades || []))
const sellsByCode = computed(() => {
  const m: Record<string, [string, ExitFill][]> = {}
  for (const [key, info] of exitFills.value) {
    const idx = key.indexOf('|')
    const code = idx < 0 ? key : key.slice(0, idx)
    const ts = idx < 0 ? '' : key.slice(idx + 1)
    ;(m[code] ||= []).push([ts, info])
  }
  for (const k of Object.keys(m)) m[k].sort((a, b) => a[0].localeCompare(b[0]))
  return m
})
// 下钻明细行：出货闸门追加成交时间/成交价/净盈亏/收益率（与离线报告第八章同口径）。
const decisionDetailRows = computed(() => selectedEvents.value.map((e) => {
  let fill_time = '—', fill_price = '—', fill_pnl = '—', fill_ret = '—'
  let fill_pnl_num: number | null = null
  if (typeof e.gate === 'string' && EXIT_GATES.has(e.gate)) {
    const m = matchExitFill(e, sellsByCode.value, tradingCalendar.value)
    if (m) {
      const [ts, info] = m
      fill_time = String(ts).replace('T', ' ').slice(0, 16)
      fill_price = fnum(info.price).toFixed(3)
      const pnl = fnum(info.pnl)
      const cost = fnum(info.cost)
      const ret = cost ? (pnl / cost) * 100 : 0
      fill_pnl_num = pnl
      fill_pnl = fmtSignedMoney(pnl)
      fill_ret = (ret >= 0 ? '+' : '-') + Math.abs(ret).toFixed(2) + '%'
    }
  }
  return { ...e, _fill_time: fill_time, _fill_price: fill_price, _fill_pnl: fill_pnl, _fill_ret: fill_ret, _fill_pnl_num: fill_pnl_num }
}))

// 老回测：闸门事件里有「送转调整股数」，但成交明细没有 SPLIT 行 → 送转收益无法单列，
// 必须显式提示（否则「0 笔 / 0.00」会被误读成「本次没有送转」）。
// 退出原因统计由后端 exit_reason_stats 现算（唯一归因真源 = SELL.signal_name + FIFO 拆批），
// 前端只读展示，不再单独做「闸门事件 → 成交」匹配聚合，避免两套表口径打架。
const splitLegacyCount = computed(() =>
  (detail.value?.decisions || []).filter((e: any) =>
    e?.gate === 'corporate_action' && String(e?.message || '').includes('送转')).length)
const hasSplitTrades = computed(() =>
  (detail.value?.trades || []).some((t: any) => t?.trade_type === 'SPLIT'))
const exitReasonShare = (v: number | null | undefined, total: number | null | undefined): string => {
  if (v == null || total == null || !Number.isFinite(total) || total === 0) return '—'
  return `${((v / total) * 100).toFixed(2)}%`
}

// ===== 风控与拦截：聚合摘要 + 下钻明细交互 =====
const decisionTable = useTable(
  computed(() => decisionSummary.value),
  {
    pageSize: 20,
    initialSort: { key: 'count', dir: 'desc' },
    keyword: { label: '搜索', placeholder: '闸门 / 参数名' },
    columns: [
      { key: 'gate', label: '闸门', searchable: true },
      { key: 'layer', label: '层' },
      { key: 'action', label: '动作' },
      { key: 'param_name', label: '参数', searchable: true },
      { key: 'param_value', label: '阈值' },
      { key: 'count', label: '触发次数', sortable: true },
      { key: 'first_bar_time', label: '首次', sortable: true },
      { key: 'last_bar_time', label: '末次', sortable: true },
      { key: 'stock_count', label: '涉及股票', sortable: true },
      { key: 'qty', label: '请求/实发' },
    ],
    filters: [
      { kind: 'select', key: 'layer', label: '层', get: (s: any) => s.layer,
        options: () => Array.from(new Set(decisionSummary.value.map((s: any) => s.layer).filter(Boolean)))
          .map((l: any) => ({ value: l, label: layerLabel(l) })) },
      { kind: 'select', key: 'action', label: '动作', get: (s: any) => s.action,
        options: () => Array.from(new Set(decisionSummary.value.map((s: any) => s.action).filter(Boolean)))
          .map((a: any) => ({ value: a, label: actionLabel(a) })) },
    ],
  },
)
const decisionDetailTable = useTable(
  computed(() => decisionDetailRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '代码 / 原因' },
    columns: [
      { key: 'bar_time', label: '时间', sortable: true, searchable: false },
      { key: 'strategy_id', label: '策略', searchable: false },
      { key: 'stock_code', label: '代码', searchable: true },
      { key: 'param_value', label: '阈值', searchable: false },
      { key: 'actual_value', label: '触发值', searchable: false },
      { key: '_fill_time', label: '成交时间', searchable: false },
      { key: '_fill_price', label: '成交价', searchable: false },
      { key: '_fill_pnl', label: '净盈亏', sortable: true, searchable: false,
        sortValue: (e: any) => e._fill_pnl_num ?? null },
      { key: '_fill_ret', label: '收益率', sortable: true, searchable: false,
        sortValue: (e: any) => e._fill_pnl_num ?? null },
      { key: 'final_qty', label: '请求/实发', searchable: false },
      { key: 'message', label: '原因', searchable: true },
    ],
    filters: [
      { kind: 'dateRange', key: 'bar_time', label: '时间', get: (e: any) => (e.bar_time || '').slice(0, 10) },
    ],
  },
)

const parsePct = (v: any) => Number.isFinite(Number(v)) ? Number(v) : parseFloat(String(v).replace(/[%,+'']/g, ''))

// ===== 危机 Alpha 动态表交互 =====
const caEventTable = useTable(
  computed(() => caEventRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '结果' },
    columns: [
      { key: '回撤起点', label: '回撤起点', sortable: true, searchable: false },
      { key: '回撤低点', label: '回撤低点', sortable: true, searchable: false },
      { key: '基准', label: '基准', sortable: true, sortValue: (r: any) => parsePct(r.基准), searchable: false },
      { key: '策略', label: '策略', sortable: true, sortValue: (r: any) => r.strategy_ret, searchable: false },
      { key: '超额', label: '超额', sortable: true, sortValue: (r: any) => r.excess, searchable: false },
      { key: '结果', label: '结果', searchable: true },
    ],
    filters: [
      { kind: 'dateRange', key: '回撤起点', label: '时间', get: (r: any) => String(r.回撤起点).slice(0, 10) },
    ],
  },
)
const caBigDownTable = useTable(
  computed(() => caBigDownRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '月份' },
    columns: [
      { key: '月份', label: '月份', sortable: true },
      { key: '基准', label: '基准', sortable: true, sortValue: (r: any) => parsePct(r.基准), searchable: false },
      { key: '策略', label: '策略', sortable: true, sortValue: (r: any) => parsePct(r.策略), searchable: false },
    ],
    filters: [
      { kind: 'dateRange', key: '月份', label: '时间', get: (r: any) => String(r.月份) },
    ],
  },
)
const caAnnualTable = useTable(
  computed(() => caAnnualRows.value),
  {
    pageSize: 20,
    columns: [
      { key: '年度', label: '年度', sortable: true, sortValue: (r: any) => parseInt(String(r.年度), 10), searchable: true },
      { key: '下跌周', label: '下跌周', sortable: true },
      { key: '危机Alpha', label: '危机Alpha', sortable: true, sortValue: (r: any) => parsePct(r.危机Alpha), searchable: false },
      { key: '策略收益', label: '策略收益', sortable: true, sortValue: (r: any) => parsePct(r.策略收益), searchable: false },
      { key: '基准收益', label: '基准收益', sortable: true, sortValue: (r: any) => parsePct(r.基准收益), searchable: false },
    ],
  },
)

// ===== 市场状态动态表交互 =====
const mrStateTable = useTable(
  computed(() => mrStateRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '市场状态' },
    columns: [
      { key: 'label', label: '市场状态', searchable: true },
      { key: 'weeks', label: '周数', sortable: true },
      { key: 'ratio', label: '占比' },
      { key: 'strategy', label: '策略累计', sortable: true, sortValue: (r: any) => r.strategyRaw },
      { key: 'benchmark', label: '基准累计', sortable: true, sortValue: (r: any) => parsePct(r.benchmark) },
      { key: 'excess', label: '超额', sortable: true, sortValue: (r: any) => r.excessRaw },
      { key: 'win', label: '胜率' },
      { key: 'dd', label: '态内最大回撤' },
      { key: 'turnover', label: '年化换手（双边）' },
      { key: 'cost', label: '成本/日均总资产' },
    ],
  },
)
const mrBigUpTable = useTable(
  computed(() => mrBigUpRows.value),
  {
    pageSize: 20,
    columns: [
      { key: 'threshold', label: '条件', sortable: true, sortValue: (r: any) => parsePct(r.threshold), searchable: true },
      { key: 'n', label: '周数', sortable: true },
      { key: 'strategy', label: '策略平均', sortable: true, sortValue: (r: any) => r.strategyRaw, searchable: false },
      { key: 'benchmark', label: '基准平均', sortable: true, sortValue: (r: any) => parsePct(r.benchmark), searchable: false },
      { key: 'win', label: '收涨比例' },
    ],
  },
)
const mrReboundTable = useTable(
  computed(() => mrReboundRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '收复情况' },
    columns: [
      { key: 'start', label: '起点', sortable: true, searchable: false },
      { key: 'trough', label: '低点', sortable: true, searchable: false },
      { key: 'end', label: '终点', sortable: true, searchable: false },
      { key: 'weeks', label: '周数', sortable: true, searchable: false },
      { key: 'bRebound', label: '基准反弹', sortable: true, sortValue: (r: any) => parsePct(r.bRebound), searchable: false },
      { key: 'sRebound', label: '策略反弹', sortable: true, sortValue: (r: any) => r.sReboundRaw, searchable: false },
      { key: 'elasticity', label: '弹性', sortable: true, searchable: false },
      { key: 'bRecover', label: '基准收复前高', searchable: true },
      { key: 'sRecover', label: '策略收复前高', searchable: true },
    ],
    filters: [
      { kind: 'dateRange', key: 'start', label: '时间', get: (r: any) => String(r.start).slice(0, 10) },
    ],
  },
)
const mrNeutralTable = useTable(
  computed(() => mrNeutralRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '指标名' },
    columns: [
      { key: 'k', label: '指标', searchable: true },
      { key: 'v', label: '数值' },
    ],
  },
)
const iaContribTable = useTable(
  computed(() => iaContribRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '行业名' },
    columns: [
      { key: 'name', label: '行业', searchable: true },
      { key: 'avg', label: '平均权重' },
      { key: 'index', label: '行业区间涨跌', sortable: true, sortValue: (r: any) => parsePct(r.index), searchable: false },
      { key: 'contrib', label: '配置贡献', sortable: true, sortValue: (r: any) => r.contribRaw, searchable: false },
    ],
  },
)
const rbSensTable = useTable(
  computed(() => rbSensRows.value),
  {
    pageSize: 20,
    keyword: { label: '搜索', placeholder: '基准名' },
    columns: [
      { key: 'name', label: '基准', searchable: true },
      { key: 'beta', label: 'β', sortable: true },
      { key: 'jensen', label: 'Jensen α(年化)', sortable: true, sortValue: (r: any) => (r.available ? r.jensen_alpha : null), searchable: false },
      { key: 'excess', label: '年化超额', sortable: true, sortValue: (r: any) => (r.available ? r.excess_annual_return : null), searchable: false },
      { key: 'tracking', label: '跟踪误差' },
      { key: 'ir', label: '信息比率', sortable: true, sortValue: (r: any) => (r.available ? r.information_ratio : null) },
      { key: 'up', label: '上行捕获' },
      { key: 'down', label: '下行捕获' },
      { key: 'excessDD', label: '超额回撤' },
    ],
  },
)

// ===== echarts 初始化 =====
function initCharts() {
  initEquityChart()
  initDrawdownChart()
  initCapitalCaliberChart()
  initMonthlyHeatChart()
  initDailyBoxChart()
  initMonthlyBoxChart()
  initAnnualBarChart()
  initCrisisAlphaCharts()
}

function initEquityChart() {
  if (!equityChartEl.value || portfolioCurve.value.length < 2) return
  equityChart?.dispose()
  equityChart = echarts.init(equityChartEl.value)

  const series: any[] = [{
    name: '组合',
    type: 'line',
    data: portfolioReturnPct.value,
    smooth: true,
    areaStyle: {
      color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
        { offset: 0, color: hexToRgba(cssVar('--accent'), 0.3) },
        { offset: 1, color: hexToRgba(cssVar('--accent'), 0.05) },
      ]),
    },
    itemStyle: { color: cssVar('--accent') },
    markLine: {
      silent: true,
      data: [{ yAxis: 0, lineStyle: { color: cssVar('--ink-faint'), type: 'dashed' } }],
      label: { show: false },
    },
  }]
  // 策略曲线（默认收益贡献归因，可切换分账净值辅助口径）
  for (const sc of activeStrategyCurves.value) {
    series.push({
      name: sc.name, type: 'line', data: sc.data, smooth: true,
      lineStyle: { width: 1.5 },
    })
  }
  // 基准曲线（灰色虚线，无面积填充）；无基准数据则不画
  if (hasBenchmark.value) {
    series.push({
      name: '基准', type: 'line', data: benchmarkCurve.value, smooth: true,
      symbol: 'none', yAxisIndex: 1,
      lineStyle: { width: 1.5, type: 'dashed', color: cssVar('--ink-faint') },
      itemStyle: { color: cssVar('--ink-faint') },
    })
  }
  // 超额收益曲线（金色，区别组合紫/策略自动色/基准灰虚线）；无基准数据则不画
  if (hasBenchmark.value) {
    series.push({
      name: '超额收益（相对基准）', type: 'line', data: excessCurve.value, smooth: true,
      symbol: 'none',
      lineStyle: { width: 1.5, color: cssVar('--gold') },
      itemStyle: { color: cssVar('--gold') },
    })
  }

  const legendData = ['组合', ...activeStrategyCurves.value.map((s) => s.name)]
  if (hasBenchmark.value) {
    legendData.push('基准')
    legendData.push('超额收益（相对基准）')
  }

  setThemed(equityChart, {
    tooltip: {
      trigger: 'axis',
      formatter: (params: any) => {
        let r = params[0].axisValue + '<br/>'
        params.forEach((p: any) => {
          // 基准在某些日期可能为 null（无数据日）→ 显示 '—'
          const val = p.value == null ? '—' : `${p.value.toFixed(2)}%`
          r += `${p.marker}${p.seriesName}: ${val}<br/>`
        })
        return r
      },
    },
    legend: { data: legendData, bottom: 0 },
    grid: { left: '3%', right: '4%', bottom: '15%', top: '10%', containLabel: true },
    xAxis: { type: 'category', data: equityDates.value, boundaryGap: false },
    // 双轴：组合/策略/超额收益用左轴；基准独立右轴——策略收益水平很高（如 13 号 11200%）
    // 时，基准（累计 +84%）若同轴会被压成贴底的平线无法比较。
    yAxis: [
      { type: 'value', name: '收益率(%)', scale: true,
        axisLabel: { formatter: '{value}%' },
        splitLine: { lineStyle: { type: 'dashed' } } },
      { type: 'value', name: '基准收益率(%)', scale: true, position: 'right',
        axisLabel: { formatter: '{value}%' },
        splitLine: { show: false } },
    ],
    series,
  })
}

function initDrawdownChart() {
  if (!drawdownChartEl.value || drawdownCurve.value.length < 2) return
  drawdownChart?.dispose()
  drawdownChart = echarts.init(drawdownChartEl.value)
  setThemed(drawdownChart, {
    tooltip: { trigger: 'axis', formatter: (p: any) => `${p[0].axisValue}<br />回撤: ${Number(p[0].value).toFixed(4)}%` },
    grid: { left: '3%', right: '4%', bottom: '3%', top: '10%', containLabel: true },
    xAxis: { type: 'category', data: equityDates.value, boundaryGap: false },
    yAxis: { type: 'value', name: '回撤(%)', max: 0 },
    series: [{
      name: '回撤', type: 'line', data: drawdownCurve.value, smooth: true,
      areaStyle: {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: hexToRgba(cssVar('--green'), 0.3) },
          { offset: 1, color: hexToRgba(cssVar('--green'), 0.05) },
        ]),
      },
      itemStyle: { color: cssVar('--green') }, // A股红涨绿跌：回撤=跌幅→绿
    }],
  })
}

function initCapitalCaliberChart() {
  const cc = capitalCaliber.value
  if (!capitalCaliberEl.value || !cc || cc.series.length < 2) return
  capitalCaliberChart?.dispose()
  capitalCaliberChart = echarts.init(capitalCaliberEl.value)
  // 只画封顶生效段：全期净值累计到 26,000%，容量口径只有 3 位数，同轴画会让
  // 容量曲线整条贴底。从切换日起两条曲线同基期归零才可比。
  const segStart = cc.seg_start
  let points = cc.series
  if (segStart) {
    const sliced = cc.series.filter(p => p.date >= segStart)
    if (sliced.length >= 2) points = sliced
  }
  const navBase = points[0].nav
  const ret = (v: number, base: number) => base > 0 ? Number(((v / base - 1) * 100).toFixed(4)) : null
  const accent = cssVar('--accent')
  const gold = cssVar('--gold')
  const green = cssVar('--green')
  const faint = cssVar('--ink-faint')
  const hasCapacity = points.some(p => p.capacity_return != null)
  const hasUtilization = points.some(p => p.capacity_utilization != null)
  const maxHold = Math.max(cc.max_holdings || 0, 1)

  const navRet = points.map(p => ret(p.nav, navBase))
  const capRet = points.map(p => p.capacity_return == null
    ? null : Number((p.capacity_return * 100).toFixed(4)))
  // 主图纵轴按实际数据收紧：默认 nice 刻度会把 -3%~210% 铺成 -50%~250%，
  // 底部留一大片空白。
  const retVals = [...navRet, ...(hasCapacity ? capRet : [])]
    .filter((v): v is number => v != null && Number.isFinite(v))
  const retLo = Math.min(0, ...retVals)
  const retHi = Math.max(0, ...retVals)
  const retPad = Math.max((retHi - retLo) * 0.06, 1)

  // 利用率与持仓数按日读都是高频锯齿（分子逐日跳动），直接画会把主图糊成一排
  // 竖线。统一改 20 日均值：主图只留两条收益线，副图放「持仓数 + 利用率」。
  const utilization = rollingMean(
    points.map(p => p.capacity_utilization == null ? null : p.capacity_utilization * 100), 20)
  const holdingsMean = rollingMean(points.map(p => p.holdings), 20)
  const utilVals = utilization.filter((v): v is number => v != null)
  const utilMean = utilVals.length
    ? utilVals.reduce((a, b) => a + b, 0) / utilVals.length : null

  // 只有两条线时图面太空：把「净值在水下」的连续区间用浅灰底色标出，但只保留
  // 有意义的回撤（深度 ≥3% 且持续 ≥5 个交易日），否则日内小回撤也会铺一层灰条，
  // 反而变成噪点。与下一节「主要回撤段与归因」同源（都是 nav 峰谷）。
  const underwater: any[][] = []
  let peakVal = -Infinity
  let openAt: number | null = null
  let lowVal = Infinity
  const closeRange = (endAt: number) => {
    if (openAt == null) return
    const depth = peakVal > 0 ? 1 - lowVal / peakVal : 0
    if (depth >= 0.03 && endAt - openAt >= 5) {
      underwater.push([{ xAxis: points[openAt].date }, { xAxis: points[endAt].date }])
    }
    openAt = null
    lowVal = Infinity
  }
  points.forEach((p, i) => {
    if (p.nav >= peakVal) {
      closeRange(i)
      peakVal = p.nav
    } else {
      if (openAt == null) openAt = i
      lowVal = Math.min(lowVal, p.nav)
    }
  })
  closeRange(points.length - 1)

  const yearLines: any[] = []
  let lastYear = ''
  points.forEach((p, i) => {
    const y = String(p.date).slice(0, 4)
    if (y !== lastYear) {
      lastYear = y
      // 首年不画分隔线：左边缘那条线会和纵轴名「累计收益(%)」叠在一起。
      if (i > 0) yearLines.push({ xAxis: p.date, label: { formatter: y } })
    }
  })

  // 主图与副图共用同一套左右边距，x 轴才能严格对齐（日期竖线不错位）。
  const grids = hasUtilization
    ? [
      { left: 8, right: 64, top: 32, bottom: '31%', containLabel: true },
      { left: 8, right: 64, top: '72.5%', bottom: 26, containLabel: true },
    ]
    : [{ left: 8, right: 64, top: 32, bottom: 40, containLabel: true }]

  const yAxis: any[] = [{
    type: 'value', name: '累计收益(%)', gridIndex: 0,
    min: Math.floor(retLo - retPad), max: Math.ceil(retHi + retPad),
    axisLabel: { formatter: '{value}%' },
    splitLine: { lineStyle: { type: 'dashed' } },
    nameTextStyle: { color: faint },
  }]
  if (!hasUtilization) {
    // 没有容量利用率时退化为单图区，持仓数仍挂在主图右轴。
    yAxis.push({
      type: 'value', gridIndex: 0, min: 0, max: maxHold, minInterval: 1,
      position: 'right', splitLine: { show: false },
      axisLabel: { formatter: '{value}', color: faint },
    })
  } else {
    yAxis.push({
      type: 'value', gridIndex: 1, min: 0, max: maxHold, minInterval: 1,
      splitNumber: 2, position: 'left', splitLine: { show: false },
      axisLabel: { formatter: '{value}', color: faint },
    })
    yAxis.push({
      type: 'value', gridIndex: 1, min: 0, max: 100, splitNumber: 2,
      position: 'right', splitLine: { show: false },
      axisLabel: { formatter: '{value}%', color: green },
      axisLine: { show: true, lineStyle: { color: green } },
      axisTick: { lineStyle: { color: green } },
    })
  }
  const xAxis: any[] = [{
    type: 'category', gridIndex: 0, boundaryGap: false,
    data: points.map(p => p.date), axisLabel: { show: !hasUtilization },
  }]
  if (hasUtilization) {
    xAxis.push({
      type: 'category', gridIndex: 1, boundaryGap: false,
      data: points.map(p => p.date),
      axisLabel: { hideOverlap: true, fontSize: 10 },
    })
  }

  const series: any[] = [{
    name: '净值口径（同区间）', type: 'line', showSymbol: false, smooth: true,
    xAxisIndex: 0, yAxisIndex: 0, data: navRet,
    itemStyle: { color: accent },
    lineStyle: { width: 2, color: accent },
    areaStyle: {
      color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
        { offset: 0, color: hexToRgba(accent, 0.16) },
        { offset: 1, color: hexToRgba(accent, 0.01) },
      ]),
    },
    markArea: {
      silent: true,
      itemStyle: { color: 'rgba(120,120,120,0.10)' },
      data: underwater,
    },
    markLine: {
      silent: true, symbol: 'none',
      lineStyle: { color: faint, type: 'dashed', width: 1, opacity: 0.55 },
      label: { position: 'insideEndTop', rotate: 0, distance: 4, fontSize: 10, color: faint },
      data: yearLines,
    },
    z: 3,
  }]
  if (hasCapacity) {
    series.push({
      name: '固定容量口径', type: 'line', showSymbol: false, smooth: true,
      xAxisIndex: 0, yAxisIndex: 0, data: capRet,
      itemStyle: { color: gold }, lineStyle: { width: 2, color: gold }, z: 4,
    })
  }
  series.push({
    name: '持仓数(20日均)', type: 'line', showSymbol: false, smooth: true,
    xAxisIndex: hasUtilization ? 1 : 0, yAxisIndex: 1, data: holdingsMean,
    itemStyle: { color: faint },
    lineStyle: { width: 1.2, color: faint, opacity: 0.6 },
    z: 1,
  })
  if (hasUtilization) {
    series.push({
      name: '利用率(20日均)', type: 'line', showSymbol: false, smooth: true,
      xAxisIndex: 1, yAxisIndex: 2, data: utilization,
      itemStyle: { color: green },
      lineStyle: { width: 1.6, color: green },
      areaStyle: {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: hexToRgba(green, 0.28) },
          { offset: 1, color: hexToRgba(green, 0.02) },
        ]),
      },
      markLine: {
        silent: true, symbol: 'none',
        lineStyle: { color: green, type: 'dotted', width: 1, opacity: 0.8 },
        label: {
          position: 'insideEndTop', fontSize: 10, color: green,
          formatter: utilMean == null ? '' : `均值 ${utilMean.toFixed(1)}%`,
        },
        data: utilMean == null ? [] : [{ yAxis: Number(utilMean.toFixed(2)) }],
      },
      z: 2,
    })
  }

  setThemed(capitalCaliberChart, {
    tooltip: {
      trigger: 'axis',
      formatter: (params: any[]) => {
        let out = `${params[0]?.axisValue ?? ''}<br/>`
        for (const p of params) {
          if (p.value == null) continue
          const isHold = String(p.seriesName).startsWith('持仓数')
          const val = isHold ? Number(p.value).toFixed(1) : Number(p.value).toFixed(2)
          out += `${p.marker}${p.seriesName}: ${val}${isHold ? ' 只' : '%'}<br/>`
        }
        return out
      },
    },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    legend: {
      top: 4, right: 8, icon: 'roundRect',
      itemWidth: 12, itemHeight: 4, itemGap: 14,
    },
    grid: grids,
    xAxis,
    yAxis,
    dataZoom: [{ type: 'inside', xAxisIndex: hasUtilization ? [0, 1] : [0] }],
    series,
  })
}

function initMonthlyHeatChart() {
  if (!monthlyHeatEl.value || !hasReturnsBuckets.value) return
  monthlyHeatChart?.dispose()
  monthlyHeatChart = echarts.init(monthlyHeatEl.value)
  const { years, months, matrix, text } = returnsBuckets.value!.monthly_matrix
  // 展开为 [rowIdx, colIdx, value] 三元组，跳过 null
  const data: [number, number, number][] = []
  matrix.forEach((row, ri) => {
    row.forEach((val, ci) => {
      if (val !== null) data.push([ci, ri, val])
    })
  })
  const absMax = Math.max(...data.map((d) => Math.abs(d[2])), 5)
  setThemed(monthlyHeatChart, {
    tooltip: {
      formatter: (params: any) => {
        const [ci, ri] = params.data
        return `${years[ri]}年${months[ci]}<br/>收益率: ${text[ri][ci]}`
      },
    },
    grid: { left: 60, right: 80, top: 30, bottom: 30 },
    xAxis: {
      type: 'category', data: months,
      axisLabel: { fontSize: 11 },
      splitArea: { show: true },
    },
    yAxis: {
      type: 'category', data: years.map(String),
      inverse: true,
      axisLabel: { fontSize: 11 },
    },
    visualMap: {
      min: -absMax, max: absMax,
      calculable: true,
      orient: 'vertical', right: 0, top: 'center',
      // A 股红涨绿跌：负收益（min）绿 → 零（中）黄 → 正收益（max）红
      inRange: { color: [cssVar('--green'), hexToRgba(cssVar('--gold'), 0.3), cssVar('--red')] },
      text: ['+', '-'],
      textStyle: { fontSize: 11, color: cssVar('--ink-soft') },
    },
    series: [{
      type: 'heatmap', data,
      label: {
        show: true,
        formatter: (params: any) => {
          const [ci, ri] = params.data
          return text[ri]?.[ci] || ''
        },
        fontSize: 10,
        color: cssVar('--ink-soft'),
      },
      emphasis: { itemStyle: { shadowBlur: 6, shadowColor: cssVar('--overlay') } },
    }],
  })
}

// 箱线图 option 构建：箱体（五数）+ 零轴虚线 + 均值菱形◆ + 中位数常驻数值标注。
// 解决「只有 hover 才能看到数值」：中位数直接标注在图上，均值以 ◆ 常驻显示，
// 完整五数 + 均值 + 样本数 + 正值占比在图下统计表常驻（与图共用 BoxStatRow，口径唯一）。
function boxChartOption(rows: BoxStatRow[], yName: string, fill: string, border: string) {
  const categories = rows.map((r) => String(r.year))
  return {
    tooltip: {
      trigger: 'item',
      formatter: (p: any) => {
        const r = rows[p.dataIndex]
        if (!r) return ''
        if (p.seriesName === '均值') return `${r.year}年 均值: ${fmtPp(r.mean)}`
        return `${r.year}年 ${yName.replace('(%)', '')}分布<br/>`
          + `中位: ${fmtPp(r.median)} · 均值: ${fmtPp(r.mean)}<br/>`
          + `Q1: ${fmtPp(r.q1)} · Q3: ${fmtPp(r.q3)}<br/>`
          + `最小: ${fmtPp(r.min)} · 最大: ${fmtPp(r.max)}<br/>`
          + `样本 ${r.n} 个 · 正值占比 ${(r.posRatio * 100).toFixed(1)}%`
      },
    },
    // 图例仅标注意义不直观的「均值 ◆」；箱体/中位标注不言自明不进图例
    legend: { show: true, top: 4, right: 8, data: ['均值'], icon: 'diamond' },
    grid: { left: 60, right: 20, top: 40, bottom: 30 },
    xAxis: { type: 'category', data: categories },
    yAxis: { type: 'value', name: yName },
    series: [
      {
        name: '箱体', type: 'boxplot',
        data: rows.map((r) => [r.min, r.q1, r.median, r.q3, r.max]),
        itemStyle: { color: fill, borderColor: border },
        // 零轴参考线：一眼区分箱体整体偏正/偏负
        markLine: {
          silent: true, symbol: 'none', animation: false,
          lineStyle: { type: 'dashed', color: cssVar('--ink-faint') },
          label: { show: false },
          data: [{ yAxis: 0 }],
        },
      },
      {
        name: '均值', type: 'scatter',
        data: rows.map((r, i) => [categories[i], r.mean]),
        symbol: 'diamond', symbolSize: 10,
        itemStyle: { color: cssVar('--gold') },
        z: 3,
      },
      {
        // 中位数常驻标注：透明散点仅承载 label，无须 hover
        name: '中位数标注', type: 'scatter',
        data: rows.map((r, i) => [categories[i], r.median]),
        symbol: 'none', silent: true,
        label: {
          show: true, position: 'top', distance: 3, fontSize: 10,
          color: cssVar('--ink'), backgroundColor: cssVar('--card-bg'),
          padding: [1, 3], borderRadius: 2,
          formatter: (p: any) => fmtPp(Number(p.value[1])),
        },
        tooltip: { show: false },
        z: 4,
      },
    ],
  }
}

function initDailyBoxChart() {
  if (!dailyBoxEl.value || !hasReturnsBuckets.value) return
  dailyBoxChart?.dispose()
  dailyBoxChart = echarts.init(dailyBoxEl.value)
  if (dailyBoxRows.value.length === 0) return
  setThemed(dailyBoxChart, boxChartOption(
    dailyBoxRows.value, '日收益率(%)', cssVar('--accent-light'), cssVar('--blue')))
}

function initMonthlyBoxChart() {
  if (!monthlyBoxEl.value || !hasReturnsBuckets.value) return
  monthlyBoxChart?.dispose()
  monthlyBoxChart = echarts.init(monthlyBoxEl.value)
  if (monthlyBoxRows.value.length === 0) return
  setThemed(monthlyBoxChart, boxChartOption(
    monthlyBoxRows.value, '月收益率(%)', hexToRgba(cssVar('--green'), 0.15), cssVar('--green')))
}

function initAnnualBarChart() {
  if (!annualBarEl.value || !hasReturnsBuckets.value) return
  annualBarChart?.dispose()
  annualBarChart = echarts.init(annualBarEl.value)
  const { yearly } = returnsBuckets.value!
  const data = yearly.map((y) => {
    const ar = y.annual_return ?? 0
    return {
      value: +(ar * 100).toFixed(2),
      name: String(y.year),
      // A 股红涨绿跌：正收益红、负收益绿
      itemStyle: { color: ar >= 0 ? cssVar('--red') : cssVar('--green') },
    }
  })
  setThemed(annualBarChart, {
    tooltip: { trigger: 'axis' },
    grid: { left: 60, right: 20, top: 40, bottom: 30 },
    xAxis: { type: 'category', data: yearly.map((y) => String(y.year)) },
    yAxis: { type: 'value', name: '年收益率(%)' },
    series: [{
      type: 'bar', data,
      label: { show: true, position: 'top', formatter: '{c}%', fontSize: 11 },
      barMaxWidth: 40,
    }],
  })
}

function handleResize() {
  equityChart?.resize()
  drawdownChart?.resize()
  monthlyHeatChart?.resize()
  dailyBoxChart?.resize()
  monthlyBoxChart?.resize()
  annualBarChart?.resize()
  caNavChart?.resize()
  caPieChart?.resize()
  caTopChart?.resize()
  caScatterChart?.resize()
  caMultiChart?.resize()
  caMonthChart?.resize()
  caCorrChart?.resize()
  caAnnualChart?.resize()
  caDimChart?.resize()
  mrStateChart?.resize()
  mrReboundChart?.resize()
  stDispChart?.resize()
  stCorrChart?.resize()
  stQuadChart?.resize()
  iaExpChart?.resize()
  rbHistChart?.resize()
  pRollingChart.value?.resize()
  recordCompareChart?.resize()
  runGroupCharts.forEach((c) => c.resize())
}

let disposeNavReselect: (() => void) | null = null
// 指增运行详情 → 卫星回测记录深链（?record=<id>）；setup 顶层取 route 保证注入上下文
const ieRoute = useRoute()

onMounted(() => {
  void load().then(() => {
    const satId = Number(ieRoute?.query?.record)
    if (Number.isInteger(satId) && satId > 0) {
      void openDetail(satId)
    }
  })
  window.addEventListener('resize', handleResize)
  // 左侧导航在当前路由重复点击「回测管理」→ 从详情回列表（顶部「返回」行为不变）
  disposeNavReselect = onNavReselect((to) => {
    if (to === '/backtest' && currentRecord.value) backToList()
  })
})
onUnmounted(() => {
  window.removeEventListener('resize', handleResize)
  disposeNavReselect?.()
  disposeNavReselect = null
  stopPRefresh()
  if (runPollTimer) { clearInterval(runPollTimer); runPollTimer = null }
  stopRunProgressPoll()
  stopResumeProgressPoll()
  disposeAllCharts()
})

function disposeAllCharts() {
  equityChart?.dispose(); equityChart = null
  drawdownChart?.dispose(); drawdownChart = null
  monthlyHeatChart?.dispose(); monthlyHeatChart = null
  dailyBoxChart?.dispose(); dailyBoxChart = null
  monthlyBoxChart?.dispose(); monthlyBoxChart = null
  annualBarChart?.dispose(); annualBarChart = null
  caNavChart?.dispose(); caNavChart = null
  caPieChart?.dispose(); caPieChart = null
  caTopChart?.dispose(); caTopChart = null
  caScatterChart?.dispose(); caScatterChart = null
  caMultiChart?.dispose(); caMultiChart = null
  caMonthChart?.dispose(); caMonthChart = null
  caCorrChart?.dispose(); caCorrChart = null
  caAnnualChart?.dispose(); caAnnualChart = null
  caDimChart?.dispose(); caDimChart = null
  mrStateChart?.dispose(); mrStateChart = null
  mrReboundChart?.dispose(); mrReboundChart = null
  stDispChart?.dispose(); stDispChart = null
  stCorrChart?.dispose(); stCorrChart = null
  stQuadChart?.dispose(); stQuadChart = null
  iaExpChart?.dispose(); iaExpChart = null
  rbHistChart?.dispose(); rbHistChart = null
  pRollingChart.value?.dispose(); pRollingChart.value = null
  runGroupCharts.forEach((c) => c.dispose())
  runGroupCharts.clear()
}

watch(theme, () => {
  setTimeout(() => {
    refreshThemeColors()
    disposeAllCharts()
    nextTick(() => {
      initCharts()
      if (!mrCollapsed.value) initMrCharts()
      if (!pCollapsed.value) renderPRolling()
      if (showRecordCompare.value && recordCompareData.value) renderRecordCompareChart()
      renderAllRunGroupCharts()
    })
  }, 60)
})
</script>

<template>
  <!-- ============ 列表视图 ============ -->
  <div v-if="!currentRecord">
    <PageHeader title="回测管理">
      <label class="btn btn-sm" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer"
             title="拼盘/多组合批成员默认不参与单记录对比，避免与聚合重复计数">
        <input type="checkbox" v-model="recordCompareIncludeMembers" style="width:auto;margin:0" />
        含拼盘成员
      </label>
      <button class="btn btn-sm" :disabled="recordCompareCount < 2" @click="openRecordCompare"
              title="勾选 2~10 条已完成记录，对比净值曲线 / 指标 / 参数 / 成交差异">
        对比所选{{ recordCompareCount ? ` (${recordCompareCount})` : '' }}
      </button>
      <button class="btn btn-sm" @click="openReplay"
              title="重算指定组合区间的公式信号，可选与实盘委托按日期/股票/方向对照">
        信号回放
      </button>
      <button class="btn btn-sm" @click="openPairing"
              title="资金池 L2 拼盘：同组合内主策略出资、搭配策略借款（默认开关关闭）">
        新建拼盘
      </button>
      <button @click="openForm" class="btn btn-primary">+ 发起回测</button>
<button @click="showMultiBt = !showMultiBt" class="btn" style="margin-left:8px">+ 多组合回测</button>
    </PageHeader>

    <!-- N1 多组合回测表单（2026-11-28 前端接通；支持 PIT 三档与基础参数覆盖） -->
    <div v-if="showMultiBt" class="card" data-test="multi-bt-form"
         style="padding:14px;margin-bottom:12px;border-left:3px solid var(--accent)">
      <strong>多组合回测（run-multi）</strong>
      <div class="form-row" style="margin-top:10px">
        <label>起始 <input v-model="multiBtStart" type="date" class="field-select" data-field="multi_start" /></label>
        <label>结束 <input v-model="multiBtEnd" type="date" class="field-select" data-field="multi_end" /></label>
        <label>名称 <input v-model="multiBtName" class="field-select" placeholder="可选" data-field="multi_name" /></label>
      </div>
      <PitCoverageHint :pool-ids="multiBtPoolIds" :start-date="multiBtStart" :show-apply="true"
                       :pit-enabled="multiBtParams.pool_pit_enabled === 'off' ? false : null"
                       @apply-start="multiBtStart = $event" />
      <div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:10px;align-items:flex-end">
        <label style="font-size:12px">复权模式
          <select v-model="multiBtParams.dividend_mode" class="field-select" data-field="multi_dividend_mode">
            <option value="exact">不复权+显式公司行为（默认）</option>
            <option value="front">前复权</option>
            <option value="back">后复权（仅对照）</option>
            <option value="dual">信号不复权+后复权记账</option>
          </select>
        </label>
        <label style="font-size:12px">评估口径
          <select v-model="multiBtParams.evaluation_profile" class="field-select" data-field="multi_evaluation_profile">
            <option value="absolute">绝对收益</option>
            <option value="relative">相对收益</option>
          </select>
        </label>
        <label style="font-size:12px">时点股票池（PIT）
          <select v-model="multiBtParams.pool_pit_enabled" class="field-select" data-field="multi_pool_pit_enabled">
            <option value="">默认（跟随各组合设置）</option>
            <option value="on">开启：按成分调整表区间判当日成分</option>
            <option value="off">关闭：全程用当前成分（旧口径，做对照）</option>
          </select>
        </label>
        <label style="font-size:12px">执行档位
          <select v-model="multiBtParams.execution_profile" class="field-select" data-field="multi_execution_profile">
            <option value="">默认（legacy 旧成交口径）</option>
            <option value="legacy">legacy</option>
            <option value="realistic">realistic</option>
          </select>
        </label>
        <label style="font-size:12px">市场多空门控
          <select v-model="multiBtParams.market_gate_enabled" class="field-select" data-field="multi_market_gate_enabled">
            <option v-for="o in MARKET_GATE_OVERRIDES" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
        </label>
        <label style="font-size:12px">容量模型
          <select v-model="multiBtParams.capacity_model" class="field-select" data-field="multi_capacity_model">
            <option value="">默认（linear 旧口径）</option>
            <option value="linear">linear</option>
            <option value="sqrt">sqrt</option>
          </select>
        </label>
        <label v-if="multiBtParams.capacity_model === 'sqrt'" style="font-size:12px">sqrt 系数 k
          <select v-model="multiBtParams.capacity_impact_k" class="field-select" data-field="multi_capacity_impact_k">
            <option value="0.02">0.02</option>
            <option value="0.05">0.05</option>
            <option value="0.1">0.10</option>
            <option value="0.2">0.20</option>
          </select>
        </label>
        <details v-if="multiBtParams.capacity_model === 'sqrt'" style="flex:1 1 100%;font-size:12px">
          <summary style="cursor:pointer;color:var(--accent)">sqrt 高级参数（可选，留空=跟随组合/引擎默认）</summary>
          <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:6px">
            <label>单日·中小盘 %<input type="number" step="0.1" v-model="multiBtParams.capacity_daily_ratio_small" placeholder="0.5" data-field="multi_capacity_daily_ratio_small" style="width:72px" /></label>
            <label>单日·大盘 %<input type="number" step="0.1" v-model="multiBtParams.capacity_daily_ratio_large" placeholder="1" data-field="multi_capacity_daily_ratio_large" style="width:72px" /></label>
            <label>5日·中小盘 %<input type="number" step="0.1" v-model="multiBtParams.capacity_5d_ratio_small" placeholder="1.5" data-field="multi_capacity_5d_ratio_small" style="width:72px" /></label>
            <label>5日·大盘 %<input type="number" step="0.1" v-model="multiBtParams.capacity_5d_ratio_large" placeholder="2" data-field="multi_capacity_5d_ratio_large" style="width:72px" /></label>
            <label>大盘日均额(元)<input type="number" step="100000000" v-model="multiBtParams.capacity_large_turnover" placeholder="5000000000" data-field="multi_capacity_large_turnover" style="width:130px" /></label>
            <label>impact_base(bps)<input type="number" step="1" v-model="multiBtParams.capacity_impact_base" placeholder="0" data-field="multi_capacity_impact_base" style="width:72px" /></label>
            <label>impact_cap %<input type="number" step="0.5" v-model="multiBtParams.capacity_impact_cap" placeholder="5" data-field="multi_capacity_impact_cap" style="width:72px" /></label>
            <label>TTL(交易日)<input type="number" step="1" v-model="multiBtParams.capacity_slice_ttl_bars" placeholder="3" data-field="multi_capacity_slice_ttl_bars" style="width:72px" /></label>
            <label>冲击分母<select v-model="multiBtParams.capacity_volume_caliber" class="field-select" data-field="multi_capacity_volume_caliber">
              <option value="">跟随组合（prev5d_avg）</option>
              <option value="prev5d_avg">prev5d_avg（无前视）</option>
              <option value="same_day_bar">same_day_bar（旧）</option>
            </select></label>
          </div>
        </details>
        <label style="font-size:12px">流动性口径
          <select v-model="multiBtParams.liquidity_caliber" class="field-select" data-field="multi_liquidity_caliber">
            <option value="">默认（当日 bar 量，含当日，旧）</option>
            <option value="prev5d_avg">前 5 日均量（不含当日，贴近实盘）</option>
          </select>
        </label>
        <label style="font-size:12px">滑点分母口径
          <select v-model="multiBtParams.slippage_caliber" class="field-select" data-field="multi_slippage_caliber">
            <option value="">默认（当日 bar 量，含当日，旧）</option>
            <option value="prev5d_avg">前 5 日均量（不含当日，贴近实盘）</option>
          </select>
        </label>
        <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px">
          <input type="checkbox" v-model="multiBtParams.limit_fill_enabled" data-field="multi_limit_fill_enabled" />
          限价成交模型
        </label>
        <label style="font-size:12px">回测退出模式
          <select v-model="multiBtParams.exit_mode" class="field-select" data-field="multi_exit_mode">
            <option v-for="opt in EXIT_MODE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
          </select>
        </label>
        <label v-if="multiBtParams.exit_mode === 'signal' || multiBtParams.exit_mode === 'hybrid'"
               style="font-size:12px">最长持有交易日
          <input type="number" min="1" max="1000" class="field-select"
                 v-model="multiBtParams.time_stop_bars" placeholder="交易日"
                 data-field="multi_time_stop_bars" />
        </label>
      </div>
      <div class="note" style="margin-top:6px;font-size:12px;color:var(--ink-soft)">
        PIT/执行档位/容量/流动性/滑点/门控均为 run 级覆盖，仅本次回测生效，不改组合配置；
        「跟随各组合」时各成员按自己的组合配置运行。退出模式为 run 级：显式下发即注入
        每个组合的每个策略（signal/hybrid 必填最长持有交易日），未选则按默认 live。
      </div>
      <div style="margin-top:8px">
        <span style="font-size:12px;color:var(--ink-soft)">勾选参与组合（{{ multiBtSelected.length }}/{{ portfolios.length }}）：</span>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px">
          <label v-for="p in portfolios" :key="p.id"
                 :data-portfolio-id="p.id"
                 style="display:inline-flex;align-items:center;gap:4px;padding:3px 8px;border:1px solid var(--line);border-radius:5px;font-size:12px;cursor:pointer">
            <input type="checkbox" :value="p.id" v-model="multiBtSelected" data-field="multi_portfolio" />
            {{ p.name }}
          </label>
        </div>
      </div>
      <div style="margin-top:10px">
        <button class="btn btn-primary btn-sm" :disabled="multiBtBusy" @click="submitMultiBt">
          {{ multiBtBusy ? '运行中…' : '运行多组合回测' }}</button>
        <span v-if="multiBtMsg" data-test="multi-bt-msg" style="font-size:12px;margin-left:8px;color:var(--ink-soft)">{{ multiBtMsg }}</span>
      </div>
    </div>

    <div v-if="errorMsg" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">
      {{ errorMsg }}
    </div>

    <!-- 分钟级口径提示：仅存在分钟策略时显示；回测用 TQ 原生，实盘按 自有库 → 快照 → 原生 三级取数（默认开启） -->
    <!-- 2026-12-25：改成「一行摘要 + 可展开正文」，与实盘页提示条同形态；正文文案原样保留 -->
    <div
      v-if="hasMinutePeriod"
      class="card minute-parity-note"
      :class="{ 'is-open': minuteParityOpen }"
      data-test="minute-parity-note"
    >
      <div class="minute-parity-bar">
        <span class="minute-parity-label">提示</span>
        <strong>分钟级（日线以下）回测 ≠ 实盘：三类结构性差异</strong>
        <span class="badge badge-gray minute-parity-tag">取数 / 成交 / 绑定 / 风控时点</span>
        <button
          class="btn btn-sm minute-parity-toggle" data-test="minute-parity-toggle"
          :aria-expanded="minuteParityOpen ? 'true' : 'false'"
          title="展开/收起三类结构性差异说明（状态本地保存，刷新后保持）"
          @click="toggleMinuteParity"
        >{{ minuteParityOpen ? '收起说明' : '展开说明' }}</button>
      </div>
      <div v-show="minuteParityOpen" class="minute-parity-body" data-test="minute-parity-body">
        <p>回测按「完整分钟 bar + 下一根开盘必成交」算，实盘受取数、限价成交、参数不继承影响，收益/回撤不能线性外推。</p>
        <ol>
          <li><b>取数</b>：回测 TQ 原生分钟线；实盘三级取数（自有库→快照→原生，默认全开，自有库与回测同源）。原生依赖外部 TDX 工具持续写盘，停写 &gt;180s 自动回落快照并留痕；快照可能丢 bar、首根不全、成交量串位。下载器仅在实盘会话运行时拉数。</li>
          <li><b>成交</b>：回测下一根开盘必成交；实盘信号 bar 收盘挂限价、默认不追价、180s 未成交撤单。<b>离线实测</b>约 7.2% 买单 / 7.9% 卖单在信号价无成交，均价偏劣。</li>
          <li><b>绑定</b>：只绑定不继承，实盘按当前策略行重建，不继承策略、周期、risk_timing、追价、单笔上限、复权；分钟策略「次日执行」不生效。</li>
        </ol>
        <p>注：风控评估时点由策略周期 + 会话「盘中逐 1m 风控」开关决定，与数据源无关。</p>
      </div>
    </div>

    <div v-if="gateBanner" class="card" :style="{ padding: '12px', marginBottom: '12px', color: gateBanner.status === 'rejected' ? 'var(--red)' : gateBanner.status === 'passed' ? 'var(--green)' : 'var(--ink-soft)' }">
      IS/OOS 门槛：{{ gateBanner.status === 'passed' ? '通过' : gateBanner.status === 'rejected' ? '未通过' : '数据不足未评估' }}
      <span v-if="gateBanner.reasons.length">（{{ gateBanner.reasons.join('；') }}）</span>
    </div>

    <!-- 0021 E5：多组合回测批（运行组）折叠；成员记录不重复计数 -->
    <div class="card" style="padding:12px;margin-bottom:12px" data-test="run-groups">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
        <strong>多组合回测批（{{ runGroups.length }}）</strong>
        <button class="btn btn-sm" @click="toggleRunGroups">
          {{ runGroupOpen ? '收起' : '展开' }}
        </button>
      </div>
      <div v-if="runGroupOpen" style="margin-top:8px">
        <div v-if="runGroupsError" style="color:var(--red);margin-bottom:6px">{{ runGroupsError }}</div>
        <div v-if="runGroupFeedback" class="note" data-test="run-group-feedback"
             style="margin-bottom:6px;color:var(--ink-soft)">{{ runGroupFeedback }}</div>
        <div v-if="!runGroups.length" class="note">暂无运行组。发起多组合回测或 L3 拼盘回测后在此出现。</div>
        <div v-for="g in runGroups" :key="g.id" style="border-top:1px solid var(--line);padding:8px 0">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <button class="btn btn-sm" @click="toggleRunGroup(g)">
              {{ runGroupExpandedId === g.id ? '▾' : '▸' }} #{{ g.id }}
            </button>
            <span>{{ g.name }}</span>
            <span class="badge" :class="g.status === 'completed' ? 'badge-green' : g.status === 'running' ? 'badge-blue' : 'badge-gray'">
              {{ STATUS_LABEL[g.status] || g.status }}
            </span>
            <span v-if="g.pairing_plan_id" class="badge badge-blue">拼盘 #{{ g.pairing_plan_id }}</span>
            <span v-if="g.aggregate_frozen" class="badge badge-gray" title="聚合指标落库后冻结，只读">聚合已冻结</span>
            <button v-if="g.status === 'running'" class="btn btn-sm" data-test="run-group-cancel"
                    :disabled="runGroupCancelBusy[g.id]" @click="onCancelRunGroup(g)">
              {{ runGroupCancelBusy[g.id] ? '取消中…' : '取消整批' }}
            </button>
            <button class="btn btn-sm" data-test="run-group-aggregate"
                    :disabled="runGroupAggregateBusy[g.id]"
                    :title="g.aggregate_frozen ? '显示已冻结的聚合曲线' : '尚未生成聚合（成员需全部完成）'"
                    @click="toggleRunGroupAggregate(g)">
              {{ runGroupAggregateBusy[g.id] ? '读取中…'
                : runGroupAggregate[g.id] ? '收起聚合' : '聚合曲线' }}
            </button>
            <button class="btn btn-sm btn-danger" data-test="run-group-delete"
                    :disabled="runGroupDeleteBusy[g.id] || g.status === 'running'"
                    :title="g.status === 'running'
                      ? '批内有运行中的成员，请先取消整批或等待完成后再删除'
                      : '删除该批及全部成员回测记录（不可恢复）'"
                    @click="onDeleteRunGroup(g)">
              {{ runGroupDeleteBusy[g.id] ? '删除中…' : '删除' }}
            </button>
          </div>
          <div v-if="runGroupAggregate[g.id]" data-test="run-group-aggregate-panel"
               style="margin:6px 0 0 18px;border-left:2px solid var(--line);padding-left:10px">
            <div style="display:flex;gap:14px;flex-wrap:wrap;font-size:12px">
              <span>成员组合 <b>{{ runGroupAggregate[g.id]!.portfolio_count }}</b></span>
              <span>初始资金 <b>{{ fmtMoney(runGroupAggregate[g.id]!.initial_capital) }}</b></span>
              <span>期末合计 <b>{{ fmtMoney(runGroupAggregate[g.id]!.final_value) }}</b></span>
              <span>合计收益
                <b :style="{ color: (runGroupAggregate[g.id]!.total_return ?? 0) >= 0 ? 'var(--green)' : 'var(--red)' }">
                  {{ runGroupAggregate[g.id]!.total_return === null ? '—'
                    : fmtSignedPct(runGroupAggregate[g.id]!.total_return! * 100) }}
                </b>
              </span>
              <span class="note">曲线 {{ runGroupAggregate[g.id]!.series.length }} 个交易日（同组合同日总市值求和，缺口日按前值携带）</span>
            </div>
            <div :ref="(el: any) => setRunGroupChartEl(g.id, el as HTMLDivElement | null)"
                 data-test="run-group-chart"
                 style="height:280px;width:100%;margin-top:8px"></div>
            <div v-if="runGroupAggregate[g.id]!.portfolios.every(p => !p.series || !p.series.length)"
                 class="note" data-test="run-group-chart-legacy-note">
              该运行组聚合由旧版本生成，仅含合计净值曲线；重新运行多组合回测可显示各成员净值叠加。
            </div>
            <table style="margin-top:6px">
              <thead><tr><th>成员组合</th><th>初始资金</th><th>期末市值</th><th>成交笔数</th><th>快照天数</th></tr></thead>
              <tbody>
                <tr v-for="p in runGroupAggregate[g.id]!.portfolios" :key="p.portfolio_strategy_id">
                  <td>{{ poolName(p.portfolio_strategy_id) }}</td>
                  <td>{{ p.initial_capital ? fmtMoney(p.initial_capital) : '—' }}</td>
                  <td>{{ fmtMoney(p.final_value) }}</td>
                  <td>{{ p.trades_count }}</td>
                  <td>{{ p.snapshots_count }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="runGroupExpandedId === g.id" style="margin:6px 0 0 18px">
            <div v-if="runGroupDetailBusy" class="note">加载成员…</div>
            <template v-else-if="runGroupDetail && runGroupDetail.id === g.id">
              <div v-if="!runGroupDetail.records.length" class="note">该批没有成员记录。</div>
              <table v-else>
                <thead><tr><th>成员记录</th><th>名称</th><th>组合</th><th>状态</th><th>操作</th></tr></thead>
                <tbody>
                  <tr v-for="m in runGroupDetail.records" :key="m.id">
                    <td>#{{ m.id }}</td>
                    <td>{{ m.name }}</td>
                    <td>{{ poolName(m.portfolio_strategy_id) }}</td>
                    <td>{{ STATUS_LABEL[m.status] || m.status }}</td>
                    <td>
                      <button class="btn btn-sm" :disabled="m.status !== 'completed'" @click="openDetail(m.id)">查看</button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </template>
          </div>
        </div>
      </div>
    </div>

    <!-- 回测案例（子栏目）：紧随多组合回测批，复用同一份 Markdown 文档源 -->
    <div class="card" style="padding:12px;margin-bottom:12px" data-test="backtest-cases-section">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
        <strong>回测案例（中证1000容量矩阵）</strong>
        <button class="btn btn-sm" data-test="cases-toggle"
                :aria-expanded="casesOpen ? 'true' : 'false'"
                @click="casesOpen = !casesOpen">
          {{ casesOpen ? '收起' : '展开' }}
        </button>
      </div>
      <div v-if="casesOpen" style="margin-top:8px">
        <BacktestCases embedded />
      </div>
    </div>

    <div v-if="loading" class="card" style="padding:12px"><p>加载中…</p></div>
    <div v-else class="card table-wrap">
      <table>
        <thead><tr><th style="width:30px"></th><th>ID</th><th>名称</th><th>组合</th><th>起止</th><th>状态</th><th>PIT</th><th>门状态</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="r in records" :key="r.id">
            <td>
              <input type="checkbox" :value="r.id" v-model="recordCompareSelected"
                     :disabled="r.status !== 'completed' || (!recordCompareIncludeMembers && r.run_group_id != null)"
                     :title="r.run_group_id != null ? '拼盘成员默认不参与对比，可勾选上方「含拼盘成员」' : '勾选参与横向对比'" />
            </td>
            <td style="color:var(--ink-faint)">#{{ r.id }}</td>
            <td>
              {{ r.name }}
              <span v-if="r.run_group_id != null" class="badge badge-blue" style="margin-left:6px"
                    :title="`所属运行组 #${r.run_group_id}`">拼盘成员</span>
              <span v-if="r.caliber_stale" class="badge badge-red" style="margin-left:6px"
                    :title="r.caliber_stale_reason || '口径已过期'">口径已过期</span>
            </td>
            <td>{{ poolName(r.portfolio_strategy_id) }}</td>
            <td style="color:var(--ink-soft);font-size:12px">{{ r.start_date }} ~ {{ r.end_date }}</td>
            <td>
              <span class="badge" :class="r.status === 'completed' ? 'badge-green' : r.status === 'running' ? 'badge-blue' : 'badge-gray'">{{ r.status === 'running' && r.progress ? `运行中 ${r.progress.pct}%${r.progress.stage ? ' · ' + r.progress.stage : ''}` : (STATUS_LABEL[r.status] || r.status) }}</span>
              <span v-if="r.status === 'running' && r.progress" style="margin-left:6px;color:var(--ink-soft);font-size:12px"
                    :title="`已用 ${Math.round(r.progress.elapsed_seconds)}s${r.progress.eta_seconds ? `，预计剩余 ${Math.round(r.progress.eta_seconds)}s` : ''}（进度更新于 ${r.progress.updated_at}）`">
                {{ r.progress.eta_seconds ? `剩余约 ${Math.round(r.progress.eta_seconds)}s` : '' }}
              </span>
            </td>
            <td>
              <!-- 三态（2026-12-22）：真正生效 / 已开启但时间线为空（实际未生效） / 未开启 -->
              <span v-if="r.pool_pit && r.pool_pit.enabled && (r.pool_pit.interval_count || 0) > 0"
                    class="badge badge-green"
                    :title="`按成分调整表区间判定当日成分（${r.pool_pit.interval_count} 段；${r.pool_pit.source === 'run_override' ? '本次回测覆盖' : '跟随组合'}）；持仓被调出只留痕、不强制卖出`">
                PIT 开
              </span>
              <span v-else-if="r.pool_pit && r.pool_pit.enabled" class="badge badge-gray"
                    title="已开启时点股票池，但没有任何历史成分区间 → 引擎全程回落到当前成分，实际未生效（等同旧口径，存在前视）">
                PIT 未生效
              </span>
              <span v-else-if="r.pool_pit" class="badge badge-gray"
                    title="按当前成分回测（未启用时点股票池，存在前视）">PIT 关</span>
              <span v-else class="badge badge-gray"
                    title="该记录生成时尚未记录 PIT 口径（PIT 功能之前）">—</span>
            </td>
            <td>
              <span v-if="r.gate_status === 'passed'" class="badge badge-green">达门槛</span>
              <span v-else-if="r.gate_status === 'rejected'" class="badge badge-red" :title="(r.gate_reasons || []).join('；')">未达标</span>
              <span v-else class="badge badge-gray" :title="r.is_oos_gate_enabled ? '数据不足' : '未启用'">{{ r.is_oos_gate_enabled ? '未评估' : '未启用' }}</span>
            </td>
            <td>
              <button @click="openDetail(r.id)" class="btn btn-sm btn-primary" :disabled="r.status !== 'completed'">查看</button>
              <button v-if="r.status === 'completed' && r.run_group_id == null && r.walk_forward_run_id == null && r.param_perturb_run_id == null"
                      @click="openResumeModal(r)" class="btn btn-sm" style="margin-left:6px"
                      data-test="resume-backtest"
                      title="起始日期不变、截止日期后调，只跑新增时期并接上原记录">续跑</button>
              <RouterLink v-if="r.index_enhancement_run_id"
                          :to="{ path: '/index-enhancement', query: { run: String(r.index_enhancement_run_id) } }"
                          class="btn btn-sm" style="margin-left:6px"
                          data-test="jump-index-enhancement"
                          title="此记录是指增编排的卫星腿，点击查看组合相对收益分析">指增结果</RouterLink>
              <button v-if="r.status === 'running'" @click="onCancel(r.id)" class="btn btn-sm" :disabled="canceling[r.id]" style="margin-left:6px">
                {{ canceling[r.id] ? '取消中…' : '取消' }}
              </button>
              <button @click="onDelete(r.id)" class="btn btn-sm" style="margin-left:6px">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-if="records.length === 0" class="empty-state"><p>暂无回测记录，点右上[+发起回测]</p></div>
    </div>

    <!-- 回测续跑 Modal -->
    <div v-if="showResumeModal" class="modal-overlay resume-modal" @click.self="closeResumeModal" data-test="resume-modal">
      <div class="modal-content">
        <div class="rs-head">
          <h3>回测续跑（延长截止日）</h3>
          <span class="rs-sub">起始日期不变，只补算新增区间</span>
        </div>
        <div class="modal-body">
          <div v-if="resumePrecheckErr" class="rs-alert rs-alert--err">预检失败：{{ resumePrecheckErr }}</div>
          <template v-else-if="resumePrecheck">
            <div v-if="!resumePrecheck.ok" class="rs-alert rs-alert--err">
              <b>不可续跑</b>：{{ resumePrecheck.reason }}
            </div>
            <template v-else-if="resumePrecheck.info">
              <div class="rs-card">
                <div class="rs-card-title">原回测信息</div>
                <table class="rs-kv">
                  <tbody>
                    <tr><th>记录</th><td>#{{ resumePrecheck.info.record_id }} {{ resumePrecheck.info.name }}</td></tr>
                    <tr><th>起始日期</th><td>{{ resumePrecheck.info.start_date }}<span class="rs-tag">锁定不变</span></td></tr>
                    <tr><th>原截止日</th><td>{{ resumePrecheck.info.end_date }}</td></tr>
                    <tr><th>末个快照日</th><td>{{ resumePrecheck.info.cutoff_date }}<span class="rs-hint">新增段从次一交易日起</span></td></tr>
                    <tr><th>接续模式</th><td>
                      {{ resumePrecheck.info.mode === 'checkpoint' ? '严格检查点（精确恢复，只跑新增段）'
                        : `有界回放（按历史快照+成交重建账本，尾部回放 ${resumePrecheck.info.replay_trading_days} 个交易日恢复在途单/风控状态，回放段不落库）` }}
                    </td></tr>
                    <tr><th>原结果</th><td>{{ resumePrecheck.info.snapshot_count }} 个交易日快照 / {{ resumePrecheck.info.trade_count }} 笔成交</td></tr>
                  </tbody>
                </table>
              </div>
              <div class="rs-end">
                <label>新截止日期</label>
                <input v-model="resumeEndDate" type="date" :min="nextDayIso(resumePrecheck.info.end_date)" :max="todayIso()" />
                <button class="btn btn-sm" @click="resumeEndDate = todayIso()">到今天</button>
              </div>
              <p class="rs-note">
                原地延长原记录：历史快照/成交/决策保持不变，只追加截止日之后的新增结果，随后按全期重算评估、日收益与派生分析。
                若策略参数、池成分或口径已变化，后端会直接拒绝续跑并要求整段重跑；异常/取消不写任何部分结果。
              </p>
              <div v-if="resumeProgress && resumeProgress.stages.length && resumeProgress.status !== 'idle'"
                   class="rs-progress" data-test="resume-progress">
                <div class="rs-progress-head">
                  <span>执行进度 · {{ resumeProgress.mode === 'checkpoint' ? '严格检查点' : '有界回放' }}</span>
                  <span class="rs-progress-elapsed">累计 {{ resumeSecText(resumeProgress.elapsed_seconds) }}</span>
                </div>
                <div v-if="resumeProgress.engine_start" class="rs-progress-sub">
                  引擎区间 {{ resumeProgress.engine_start }} ~ {{ resumeProgress.new_end_date }}（回放段不落库）
                </div>
                <ol class="rs-stages">
                  <li v-for="s in resumeProgress.stages" :key="s.key"
                      class="rs-stage" :class="'rs-stage--' + s.status">
                    <div class="rs-stage-row">
                      <span class="rs-stage-dot"></span>
                      <span class="rs-stage-label">{{ s.label }}</span>
                      <span v-if="s.percent !== null && s.status === 'running'" class="rs-stage-pct">{{ s.percent }}%</span>
                      <span v-if="s.elapsed_seconds !== null" class="rs-stage-sec">{{ resumeSecText(s.elapsed_seconds) }}</span>
                      <span class="rs-stage-state">{{ resumeStageText(s.status) }}</span>
                    </div>
                    <div v-if="s.detail && (s.status === 'running' || s.status === 'done')" class="rs-stage-detail">{{ s.detail }}</div>
                  </li>
                </ol>
              </div>
              <div v-if="resumeErr" class="rs-alert rs-alert--err">续跑失败：{{ resumeErr }}</div>
              <div v-if="resumeResult" class="rs-alert rs-alert--ok">
                续跑完成（{{ resumeResult.resume_mode }}）：新增 {{ resumeResult.appended_snapshots }} 个交易日 /
                {{ resumeResult.appended_trades }} 笔成交，耗时 {{ resumeResult.elapsed_seconds }}s；区间现已延至 {{ resumeResult.end_date }}。
              </div>
              <div v-if="resumeNotice" class="rs-alert rs-alert--ok">{{ resumeNotice }}</div>
              <div class="rs-actions">
                <button class="btn" @click="closeResumeModal" :disabled="resumeBusy">关闭</button>
                <button class="btn btn-primary" data-test="confirm-resume"
                        @click="submitResume" :disabled="resumeBusy || !resumeEndDate || resumeEndDate <= resumePrecheck.info.end_date">
                  {{ resumeBusy ? '续跑中（只算新增段，请等待）…' : '确认续跑' }}
                </button>
              </div>
            </template>
          </template>
          <div v-else class="rs-loading">正在核验口径守卫…</div>
        </div>
      </div>
    </div>

    <!-- K2 多记录横向对比 Modal -->
    <div v-if="showRecordCompare" class="modal-overlay modal-lg" @click.self="closeRecordCompare">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">多记录横向对比</h3>
          <button class="btn btn-sm" @click="closeRecordCompare">关闭</button>
        </div>
        <div class="modal-body">
          <div v-if="recordCompareLoading"><p>加载中…</p></div>
          <div v-else-if="recordCompareError" style="color:var(--red)">{{ recordCompareError }}</div>
          <template v-else-if="recordCompareData">
            <div v-if="recordCompareData.warnings.length" class="form-hint"
                 style="color:var(--red);margin-bottom:8px">
              <div v-for="(w, i) in recordCompareData.warnings" :key="i">{{ w }}</div>
            </div>

            <h4 style="margin:4px 0 8px">归一净值曲线（首日=1）</h4>
            <p class="note" style="margin:0 0 8px">
              各记录以自身首个净值 &gt; 0 的快照日归一为 1；x 轴为并集时间轴，
              区间不同处不截交集、不补点，曲线只在各自区间内延伸。
            </p>
            <div ref="recordCompareChartEl" style="width:100%;height:320px"></div>
            <p v-if="recordCompareData && !recordCompareCurvePoints" class="note">
              所选记录没有可用的组合日快照净值，无法绘制曲线（指标/成交对照仍可参考）。
            </p>

            <h4 style="margin:16px 0 8px">指标对比</h4>
            <p class="note" style="margin:0 0 8px">
              数值取各记录回测完成时冻结的组合级评估（同一评估器），本次对比不重算；
              各列区间/基准不同时，绝对水平不可直接横比。
            </p>
            <div class="table-container">
              <table>
                <thead>
                  <tr>
                    <th>指标</th>
                    <th v-for="it in recordCompareData.records" :key="it.record.id">
                      #{{ it.record.id }} {{ it.record.name }}
                      <span v-if="it.record.caliber_stale" class="badge badge-red" style="margin-left:4px"
                            :title="it.record.caliber_stale_reason || '口径已过期'">口径已过期</span>
                      <div class="note" style="font-weight:400;white-space:nowrap">
                        {{ it.record.start_date }} ~ {{ it.record.end_date }} · {{ recordCompareBenchmark(it) }}
                      </div>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in recordCompareData.metric_rows" :key="row.key">
                    <td>{{ row.label }}</td>
                    <td v-for="(v, i) in row.values" :key="i">
                      {{ recordCompareMetricText(String(row.key), v as number | null) }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <h4 style="margin:16px 0 8px">参数 diff（<span style="color:var(--red)">红点</span>=不一致）</h4>
            <p class="note" style="margin:0 0 8px">
              嵌套参数按路径展开（strategies[...] / price_caliber.* / execution.* 等），数组按完整内容比较；
              旧记录缺键显示「—」，表示口径未知，不等于取值为空。
            </p>
            <div class="table-container" style="max-height:280px;overflow:auto">
              <table>
                <thead>
                  <tr>
                    <th>参数</th>
                    <th v-for="it in recordCompareData.records" :key="it.record.id">#{{ it.record.id }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in recordCompareData.param_rows" :key="row.key">
                    <td>
                      <span v-if="row.differs" style="color:var(--red)">●</span>
                      {{ row.key }}
                    </td>
                    <td v-for="(v, i) in row.values" :key="i">{{ recordCompareParamText(v) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <h4 style="margin:16px 0 8px">成交对比（每股净买入额：买 + / 卖 −）</h4>
            <p class="note" style="margin:0 0 8px">
              金额为绝对额，未按初始资金归一；初始资金/区间不同时，规模差异不代表交易强度差异。
              明细按每股净买入额绝对值降序（同额按代码升序），最多显示 50 只。
            </p>
            <div class="table-container">
              <table>
                <thead>
                  <tr>
                    <th>记录</th><th>成交笔数</th><th>买入笔数</th><th>卖出笔数</th>
                    <th>买入金额</th><th>卖出金额</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(t, i) in recordCompareData.trade_totals" :key="i">
                    <td>#{{ recordCompareData.records[i].record.id }} {{ recordCompareData.records[i].record.name }}</td>
                    <td>{{ t.trades_count }}</td>
                    <td>{{ t.buy_count }}</td>
                    <td>{{ t.sell_count }}</td>
                    <td>{{ fmtMoney(t.buy_amount) }}</td>
                    <td>{{ fmtMoney(t.sell_amount) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="recordCompareData.stock_rows.length" class="table-container"
                 style="margin-top:8px;max-height:320px;overflow:auto">
              <table>
                <thead>
                  <tr>
                    <th>股票</th>
                    <th v-for="it in recordCompareData.records" :key="it.record.id">#{{ it.record.id }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in recordCompareData.stock_rows" :key="row.stock_code">
                    <td>{{ row.stock_code }}</td>
                    <td v-for="(v, i) in row.values" :key="i">{{ recordCompareStockText(Number(v)) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </div>
        <div class="modal-actions">
          <button class="btn" @click="closeRecordCompare">关闭</button>
        </div>
      </div>
    </div>

    <!-- N3 信号回放校验 Modal -->
    <div v-if="showReplay" class="modal-overlay modal-lg" @click.self="closeReplay">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">信号回放校验</h3>
          <button class="btn btn-sm" @click="closeReplay">关闭</button>
        </div>
        <div class="modal-body">
          <p class="note" style="margin-top:0">
            按所选组合与区间重拉行情、重算公式信号；填写实盘会话 ID 后，额外与
            `live_orders`（按 日期/股票/方向）对照，区分「疑似漏单」与「口径/人工单」。
          </p>
          <div class="field-grid">
            <div class="field-row field-span-2">
              <span class="field-label">组合</span>
              <select v-model="replayForm.portfolio_strategy_id">
                <option :value="0" disabled>请选择组合</option>
                <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
              </select>
            </div>
            <div class="field-row">
              <span class="field-label">开始日期</span>
              <input v-model="replayForm.start_date" type="date" />
            </div>
            <div class="field-row">
              <span class="field-label">结束日期</span>
              <input v-model="replayForm.end_date" type="date" />
            </div>
            <div class="field-row">
              <span class="field-label">复权模式</span>
              <select v-model="replayForm.dividend_mode">
                <option value="exact">不复权+显式公司行为（默认，对账基准）</option>
                <option value="front">前复权</option>
                <option value="back">后复权</option>
                <option value="dual">信号不复权+后复权记账（历史兼容）</option>
              </select>
            </div>
            <div class="field-row">
              <span class="field-label">实盘会话 ID</span>
              <input v-model="replayForm.session_id" type="number" min="1"
                     placeholder="可留空：只回放不对照" />
            </div>
          </div>
          <div style="display:flex;gap:8px;margin:8px 0 12px">
            <button class="btn btn-primary btn-sm" :disabled="replayLoading" @click="runReplay">
              {{ replayLoading ? '回放中…' : '开始回放' }}
            </button>
          </div>
          <div v-if="replayError" style="color:var(--red);margin-bottom:8px">{{ replayError }}</div>

          <template v-if="replayResult">
            <div v-if="replayResult.warnings.length" class="form-hint"
                 style="color:var(--orange);margin-bottom:8px">
              <div v-for="(w, i) in replayResult.warnings" :key="i">{{ w }}</div>
            </div>

            <h4 style="margin:8px 0">回放摘要</h4>
            <div class="table-container replay-summary">
              <table>
                <tbody>
                  <tr><td class="rs-label">组合</td><td>{{ replayResult.portfolio_name }}（#{{ replayResult.portfolio_strategy_id }}）</td></tr>
                  <tr><td class="rs-label">区间</td><td>{{ replayResult.start_date }} ~ {{ replayResult.end_date }}（{{ replayResult.dividend_mode }}）</td></tr>
                  <tr><td class="rs-label">信号 bar 数</td><td class="rs-num">{{ replayResult.summary.signal_bars }}</td></tr>
                  <tr><td class="rs-label">信号条数</td><td class="rs-num">{{ replayResult.summary.signals }}</td></tr>
                  <tr>
                    <td class="rs-label">按日分布</td>
                    <td>
                      <div class="rs-chips">
                        <span v-for="(d, i) in replayResult.summary.by_date" :key="i" class="rs-chip">
                          <span class="rs-key">{{ d.date }}</span><span class="rs-val">{{ d.count }}</span>
                        </span>
                        <span v-if="!replayResult.summary.by_date.length" class="rs-empty">—</span>
                      </div>
                    </td>
                  </tr>
                  <tr>
                    <td class="rs-label">按股票（前 20）</td>
                    <td>
                      <div class="rs-chips">
                        <span v-for="(s, i) in replayResult.summary.by_stock" :key="i" class="rs-chip">
                          <span class="rs-key rs-code">{{ s.stock_code }}</span><span class="rs-val">{{ s.count }}</span>
                        </span>
                        <span v-if="!replayResult.summary.by_stock.length" class="rs-empty">—</span>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <template v-if="replayResult.comparison">
              <h4 style="margin:16px 0 8px">
                与实盘委托对照（会话 #{{ replayResult.comparison.session_id }}）
              </h4>
              <div class="table-container">
                <table>
                  <thead>
                    <tr><th>回放键</th><th>实盘委托键</th><th>一致</th><th>仅回放</th><th>仅实盘</th></tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td>{{ replayResult.comparison.replay_keys }}</td>
                      <td>{{ replayResult.comparison.live_order_keys }}</td>
                      <td>{{ replayResult.comparison.matched }}</td>
                      <td>{{ replayResult.comparison.only_replay_count }}</td>
                      <td>{{ replayResult.comparison.only_live_count }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p class="note">{{ replayResult.comparison.note }}</p>
              <div style="display:flex;gap:12px;align-items:flex-start">
                <div class="table-container" style="flex:1;max-height:240px;overflow:auto">
                  <table>
                    <thead><tr><th>仅回放（疑似漏单）</th></tr></thead>
                    <tbody>
                      <tr v-for="(r, i) in replayResult.comparison.only_replay" :key="i">
                        <td>{{ r.date }} {{ r.stock_code }} {{ replayDirectionText(r.trade_type) }}</td>
                      </tr>
                      <tr v-if="!replayResult.comparison.only_replay.length"><td>无</td></tr>
                    </tbody>
                  </table>
                </div>
                <div class="table-container" style="flex:1;max-height:240px;overflow:auto">
                  <table>
                    <thead><tr><th>仅实盘（口径/人工单）</th></tr></thead>
                    <tbody>
                      <tr v-for="(r, i) in replayResult.comparison.only_live" :key="i">
                        <td>{{ r.date }} {{ r.stock_code }} {{ replayDirectionText(r.trade_type) }}</td>
                      </tr>
                      <tr v-if="!replayResult.comparison.only_live.length"><td>无</td></tr>
                    </tbody>
                  </table>
                </div>
              </div>
              <p v-if="replayResult.comparison.truncated" class="note">
                差异明细超过 200 条，仅显示前 200 条。
              </p>
            </template>

            <h4 style="margin:16px 0 8px">信号明细</h4>
            <div class="table-container" style="max-height:360px;overflow:auto">
              <table>
                <thead>
                  <tr>
                    <th>Bar 时间</th><th>日期</th><th>股票</th><th>策略</th>
                    <th>信号</th><th>方向</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(r, i) in replayRows" :key="i">
                    <td>{{ r.bar_time }}</td>
                    <td>{{ r.date || '—' }}</td>
                    <td>{{ r.stock_code }}</td>
                    <td>{{ replayStrategyName(r.strategy_id) }}</td>
                    <td>
                      <span v-for="(s, j) in r.signals" :key="j" style="margin-right:8px">
                        {{ s.name }}<span v-if="s.signal_type" style="color:var(--ink-faint)">({{ signalTypeLabel(s.signal_type) }})</span>
                      </span>
                    </td>
                    <td>
                      <span v-for="(d, j) in r.directions" :key="j" style="margin-right:6px">
                        {{ replayDirectionText(d) }}
                      </span>
                      <span v-if="!r.directions.length" style="color:var(--ink-faint)">—</span>
                    </td>
                  </tr>
                  <tr v-if="!replayRows.length"><td colspan="6">区间内无触发信号</td></tr>
                </tbody>
              </table>
            </div>
            <p v-if="replayResult.rows.length > REPLAY_ROW_LIMIT" class="note">
              共 {{ replayResult.rows.length }} 条，仅展示前 {{ REPLAY_ROW_LIMIT }} 条；
              请缩小日期区间精确定位。
            </p>
          </template>
        </div>
        <div class="modal-actions">
          <button class="btn" @click="closeReplay">关闭</button>
        </div>
      </div>
    </div>

    <!-- 发起回测 Modal -->
    <div v-if="showForm" class="modal-overlay modal-lg modal-dense" @click.self="showForm = false">
      <div class="modal-content bt-form">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">发起回测</h3>
          <button class="btn btn-sm" @click="showBacktestGuide = true" data-field="backtest-guide-toggle">📖 配置指南</button>
        </div>

        <div class="modal-body">
          <div class="form-group">
            <label class="group-label">基本信息</label>
            <div class="field-grid">
              <div class="field-row field-span-2">
                <span class="field-label">组合</span>
                <select v-model="form.portfolio_strategy_id">
                  <option :value="0" disabled>请选择组合</option>
                  <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
                </select>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">回测名称</span>
                <input v-model="form.name" placeholder="例如：稳健组合-7月回测" />
              </div>
              <div class="field-row">
                <span class="field-label">开始日期</span>
                <input v-model="form.start_date" type="date" />
              </div>
              <div class="field-row">
                <span class="field-label">结束日期</span>
                <input v-model="form.end_date" type="date" />
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">复权模式</span>
                <select v-model="form.dividend_mode">
                  <option value="exact">不复权+显式公司行为（默认，对账基准）</option>
                  <option value="front">前复权（通达信口径）</option>
                  <option value="back">后复权（含因子窗口漂移，仅作对比）</option>
                  <option value="dual">信号不复权+后复权记账（历史兼容）</option>
                </select>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <span class="form-hint">
                  默认 exact：不复权真实价 + 显式公司行为记账，与实盘信号同口径（公式不复权）；
                  长周期对账建议 exact，前复权只作历史对照。
                  回测成本为模型口径（佣金含最低 5 元、卖出印花税、双边过户费）；实盘成本取柜台
                  真实值（含费、含送转摊薄，可能为负或未知），<b>两者不可逐日对比</b>。
                </span>
              </div>
            </div>
            <PitCoverageHint :portfolio-strategy-id="form.portfolio_strategy_id || null"
                             :start-date="form.start_date" :show-apply="true"
                             @apply-start="form.start_date = $event" />
          </div>

          <!-- 分钟级口径提示（弹窗内）：仅当本次所选组合含日线以下周期策略时显示 -->
          <div v-if="formHasMinutePeriod" class="minute-parity-note minute-parity-note--form"
               data-test="minute-parity-note-form">
            <strong>所选组合含分钟级（日线以下）策略：本次回测结果 ≠ 实盘</strong>
            <p>取数：回测用 TQ 原生分钟线，实盘按「自有库 → 快照 → 原生」三级取数，快照可能丢 bar。
              成交：回测下一根开盘必成交，实盘信号收盘挂限价、默认不追价、180s 未成交撤单（离线实测约
              7.2% 买单 / 7.9% 卖单无成交）。绑定：只绑定不继承，实盘按当前策略行重建，分钟策略
              「次日执行」不生效。详见「配置指南」第五节。</p>
          </div>

          <!-- 高级选项（默认折叠）：增强前只填上面基础项即可发起 -->
          <div class="adv-toggle-row">
            <div
              class="adv-toggle"
              @click="showAdvanced = !showAdvanced"
              data-field="advanced-toggle"
            >
              {{ showAdvanced ? '▼' : '▶' }} 高级选项（评估口径 / IS-OOS 门槛 / 退出模式 / 费用预留 / 滑点 / 成交量·容量 / 日内亏损口径）
            </div>
            <button type="button" class="btn btn-sm" data-field="param-guide-toggle" @click="showParamGuide = true">
              参数怎么设？
            </button>
          </div>

          <div v-show="showAdvanced" class="form-group" style="margin-top:6px">
            <div class="field-grid">
              <div class="field-row">
                <span class="field-label">评估口径</span>
                <select v-model="form.evaluation_profile" data-field="evaluation_profile">
                  <option value="absolute">绝对收益（年化/回撤/卡玛）</option>
                  <option value="relative">相对收益（信息比率/超额/下行捕获）</option>
                </select>
              </div>
              <div class="field-row" v-if="form.is_oos_gate_enabled">
                <span class="field-label">门槛比例</span>
                <input type="number" step="0.05" min="0.1" max="2" v-model.number="form.oos_gate_min_ratio" data-field="oos_gate_min_ratio" />
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.is_oos_gate_enabled" data-field="is_oos_gate_enabled" />
                  <span class="field-hint">IS/OOS 采纳门槛（默认勾选，比例 0.3；OOS 年化 ≥ 比例 × IS 年化，且 OOS 不跑输基准）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.fee_reserve_enabled" data-field="fee_reserve_enabled" />
                  <span class="field-hint">费用预留（默认勾选：买入审批含佣金，避免现金为负）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.daily_close_peak_enabled" data-field="daily_close_peak_enabled" />
                  <span class="field-hint">日末峰值保护（混合周期时避免周/月粗 bar 的周期末收盘价污染峰值；纯 1d 无影响）</span>
                </label>
              </div>
              <div class="field-row">
                <span class="field-label">日内亏损口径</span>
                <select v-model="form.daily_loss_basis" data-field="daily_loss_basis">
                  <option value="">跟随组合</option>
                  <option value="equity">昨日收盘净值</option>
                  <option value="initial">初始资金（旧口径）</option>
                </select>
                <span class="field-suffix">run 级覆盖，不改组合配置</span>
              </div>
              <div class="field-row">
                <span class="field-label">回测退出模式</span>
                <select v-model="form.exit_mode" data-field="exit_mode">
                  <option v-for="opt in EXIT_MODE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                </select>
                <span class="field-suffix">仅本次回测；实盘恒 live</span>
              </div>
              <div class="field-row" v-if="form.exit_mode === 'hybrid' || form.exit_mode === 'signal'">
                <span class="field-label">最长持有交易日</span>
                <input type="number" min="1" max="1000" v-model="form.time_stop_bars" data-field="time_stop_bars" />
                <span class="field-suffix">满 N 个交易日强制平仓</span>
              </div>
              <div class="field-row">
                <span class="field-label">市场多空门控</span>
                <select v-model="form.market_gate_enabled" class="field-select" data-field="market_gate_enabled">
                  <option v-for="o in MARKET_GATE_OVERRIDES" :key="o.value" :value="o.value">{{ o.label }}</option>
                </select>
                <span class="field-suffix">run 级覆盖，不改组合配置</span>
              </div>
              <div class="field-row">
                <span class="field-label">行业门控</span>
                <select v-model="form.industry_override" class="field-select" data-field="industry_override">
                  <option v-for="o in INDUSTRY_OVERRIDES" :key="o.value" :value="o.value">{{ o.label }}</option>
                </select>
                <span class="field-suffix">仅本次回测生效，不改组合配置</span>
              </div>
              <div class="field-row field-span-2" v-if="form.industry_override">
                <span class="field-label"></span>
                <span class="field-hint" data-field="industry_override_hint">{{ industryOverrideHint(form.industry_override) }}</span>
              </div>
              <div class="field-row">
                <span class="field-label">名额分配口径</span>
                <select v-model="form.open_rank_mode" class="field-select" data-field="open_rank_mode">
                  <option v-for="o in OPEN_RANK_OVERRIDES" :key="o.value" :value="o.value">{{ o.label }}</option>
                </select>
                <span class="field-suffix">同一 bar 多信号抢名额的顺序</span>
              </div>
              <div class="field-row field-span-2" v-if="form.open_rank_mode">
                <span class="field-label"></span>
                <span class="field-hint" data-field="open_rank_mode_hint">{{ openRankHint(form.open_rank_mode) }}</span>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.bond_t0_enabled" data-field="bond_t0_enabled" />
                  <span class="field-hint">可转债 T+0 回转（转债当日买入当日可卖；股票仍 T+1，仅回测生效）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.bond_lot_enabled" data-field="bond_lot_enabled" />
                  <span class="field-hint">可转债 10 张取整（转债最小交易单位 10 张；股票仍 100 股/手，仅回测生效）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.adaptive_slippage_enabled" data-field="adaptive_slippage_enabled" />
                  <span class="field-hint">自适应滑点（勾选=本次强制开启；取消勾选=本次强制关闭，不会回落到组合默认）</span>
                </label>
              </div>
              <div class="field-row" v-if="form.adaptive_slippage_enabled">
                <span class="field-label">滑点冲击系数</span>
                <input type="number" step="1" min="1" max="100" v-model="form.slippage_impact_coef" placeholder="用组合默认" data-field="slippage_impact_coef" />
                <span class="field-suffix">%（留空=用组合默认）</span>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.volume_limit_enabled" data-field="volume_limit_enabled" />
                  <span class="field-hint">成交量约束（勾选=本次强制开启；取消勾选=本次强制关闭，不会回落到组合默认）</span>
                </label>
              </div>
              <div class="field-row" v-if="form.volume_limit_enabled">
                <span class="field-label">成交量占比</span>
                <input type="number" step="0.05" min="0.05" max="1" v-model="form.volume_limit_ratio" placeholder="用组合默认" data-field="volume_limit_ratio" />
                <span class="field-suffix">（0,1]，留空=用组合默认</span>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">每日参与率</span>
                <div class="field-control">
                  <select v-model="form.daily_participation_enabled" data-field="daily_participation_enabled"
                          @change="onParticipationEnabledChange">
                    <option value="">默认（跟随组合设置）</option>
                    <option value="on">本次开启：日级参与率额度 + 日内 bar 分摊</option>
                    <option value="off">本次关闭：撮合与旧口径一致</option>
                  </select>
                  <span class="field-hint">「跟随组合」不再静默覆盖组合级开关：组合里开着，
                    从新建回测跑出来就是开着的；快照 participation.source 会写明本次口径
                    来自 run 覆盖还是组合设置</span>
                </div>
              </div>
              <div class="field-row field-span-2" data-field="participation-howto">
                <span class="field-label">使用方式</span>
                <div class="participation-howto">
                  <b>发起回测 → 每日参与率选「开」→「缺分钟切片处置」选 <code>reject</code>（可选严格档）
                    → 若希望完全由分钟容量派生单笔，本次「单笔上限」填 <code>0</code>。</b>
                  <br />「单笔上限」与参与率二选一、不并行：填 0 后由「集合竞价首片 + 分钟 VWAP 参与率」唯一派生，
                  不叠加固定单笔上限；留空或正数仍按单笔上限裁剪。以上均为本次回测 run 级覆盖，不改组合与实盘；
                  详细口径见「📖 配置指南」第四节。
                </div>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">日级参与率</span>
                <input type="number" step="0.5" min="0.5" max="100" v-model="form.daily_participation_ratio" placeholder="10" data-field="daily_participation_ratio" />
                <span class="field-suffix">%（当日累计上限 = 前 5 日均量 × 该比例，唯一约束）</span>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">单根 bar 分摊</span>
                <input type="number" step="0.1" min="0.01" max="100" v-model="form.participation_bar_share" placeholder="0.4" data-field="participation_bar_share" />
                <span class="field-suffix">%（单 bar 最多吃当日剩余额度；实际约束是「剩余额度÷剩余 bar 数」≈2.1%，低于它基本不起作用）</span>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">单 bar 物理上限 k</span>
                <input type="number" step="0.1" min="0" max="10" v-model="form.participation_bar_volume_factor" placeholder="1" data-field="participation_bar_volume_factor" />
                <span class="field-suffix">倍（单切片 ≤ k × 该 bar 自身成交量；默认 1.0，0=关闭该上限）</span>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">日内成交粒度</span>
                <div class="field-control">
                  <select v-model="form.intraday_granularity" data-field="intraday_granularity">
                    <option value="5m">5 分钟（.lc5，默认）</option>
                    <option value="1m">1 分钟（.lc1）</option>
                  </select>
                </div>
                <span class="field-suffix">缺该日分钟文件时的处置见下一项；可切 1m 减少缺日</span>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">缺分钟切片处置</span>
                <div class="field-control">
                  <select v-model="form.participation_zero_volume_policy" data-field="participation_zero_volume_policy">
                    <option value="">跟随组合（默认开盘价兜底）</option>
                    <option value="fallback_open">开盘价单笔兜底（旧行为）</option>
                    <option value="reject">拒绝开盘价兜底，残量顺延（可选严格档）</option>
                  </select>
                </div>
                <span class="field-suffix">可选增强，默认不改旧行为；选「拒绝」时无有效分钟切片不按开盘价单笔成交，留痕并顺延</span>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">残量最大顺延</span>
                <input type="number" step="1" min="0" v-model="form.participation_max_days" placeholder="2" data-field="participation_max_days" />
                <span class="field-suffix">交易日（1=只在信号次日；2=次日+再顺延一天，默认；0=不限。仅整日零量/停牌不计入；缺分钟数据的退化日与脏根日按正常交易日计入）</span>
              </div>
              <div class="field-row" v-if="form.daily_participation_enabled === 'on'">
                <span class="field-label">单笔切片最小金额</span>
                <input type="number" step="1000" min="0" v-model="form.participation_min_slice_amount" placeholder="20000" data-field="participation_min_slice_amount" />
                <span class="field-suffix">元（避免切片过碎被最低佣金打爆成本）</span>
              </div>
              <div class="field-row">
                <span class="field-label">容量上限</span>
                <input type="number" step="10000" min="10000" v-model="form.equity_cap" placeholder="用组合默认" data-field="equity_cap" />
                <span class="field-suffix">元（留空=用组合默认；须 &gt; 初始资金 × 1%<template v-if="formEquityCapFloor">，当前 {{ formEquityCapFloor.toLocaleString() }} 元</template>，否则单笔买不起 1 手）</span>
              </div>
              <div class="field-row">
                <span class="field-label">单笔上限</span>
                <input type="number" step="10000" min="0" v-model="form.max_order_amount" placeholder="跟随组合" data-field="max_order_amount" />
                <span class="field-suffix">元（仅本次回测生效，不改组合与实盘；留空=跟随组合，0=本次不限额、参与率接管时由分钟容量唯一派生单笔）</span>
              </div>
              <div class="field-row field-span-2" v-if="capacityExclusiveNotice" data-field="capacity-exclusive-notice">
                <span class="field-label"></span>
                <div class="participation-howto">{{ capacityExclusiveNotice }}</div>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">容量模型</span>
                <div class="field-control">
                  <select v-model="form.capacity_model" data-field="capacity_model"
                          @change="onCapacityModelChange">
                    <option value="">默认（linear 旧口径）</option>
                    <option value="linear">linear（4% 成交量闸门）</option>
                    <option value="sqrt">sqrt（v3 因果参与率 + 冲击 + 残量顺延）</option>
                  </select>
                  <span class="field-hint">改模型会改变结果数值，写入 capacity_model_version；与「每日参与率」二选一，不可同时开启</span>
                </div>
              </div>
              <template v-if="form.capacity_model === 'sqrt'">
                <div class="field-row field-span-2">
                  <span class="field-label">sqrt 冲击系数 k</span>
                  <div class="field-control">
                    <select v-model="form.capacity_impact_k" data-field="capacity_impact_k">
                      <option value="0.02">0.02（推荐校准起点）</option>
                      <option value="0.05">0.05（低敏感）</option>
                      <option value="0.1">0.10（旧默认，偏保守）</option>
                      <option value="0.2">0.20（高敏感）</option>
                    </select>
                    <span class="field-hint">总冲击 = 组合滑点 + impact_base + k×√参与率（&gt; impact_cap 判不可成交）；默认 impact_base=0，避免双计</span>
                  </div>
                </div>
                <div class="field-row field-span-2" data-field="sqrt-howto">
                  <span class="field-label">使用方式</span>
                  <div class="participation-howto">
                    <b>sqrt 为「大资金容量风险压测档」，与「每日参与率」二选一、不并行。</b>
                    v3 因果口径：日线按前 5 日均量定预算、冲击分母取前 5 日均量、大盘按前 5 日均成交额判定、残量按交易日顺延。
                    调参建议从 <code>k=0.02~0.03</code>、<code>impact_base=0</code>、<code>单日 1%~2%</code>、<code>5日 3%~5%</code> 起步；
                    详细口径见「📖 配置指南」第七节。
                  </div>
                </div>
                <details class="field-row field-span-2" data-field="sqrt-advanced">
                  <summary class="sqrt-summary">sqrt 高级参数（可选，留空=跟随组合/引擎默认）</summary>
                  <div class="field-grid sqrt-advanced-grid">
                    <div class="field-row">
                      <span class="field-label">单日参与率·中小盘</span>
                      <input type="number" step="0.1" min="0.01" max="100" v-model="form.capacity_daily_ratio_small" placeholder="0.5" data-field="capacity_daily_ratio_small" />
                      <span class="field-suffix">%（默认 0.5）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">单日参与率·大盘</span>
                      <input type="number" step="0.1" min="0.01" max="100" v-model="form.capacity_daily_ratio_large" placeholder="1" data-field="capacity_daily_ratio_large" />
                      <span class="field-suffix">%（默认 1）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">5日参与率·中小盘</span>
                      <input type="number" step="0.1" min="0.01" max="100" v-model="form.capacity_5d_ratio_small" placeholder="1.5" data-field="capacity_5d_ratio_small" />
                      <span class="field-suffix">%（默认 1.5）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">5日参与率·大盘</span>
                      <input type="number" step="0.1" min="0.01" max="100" v-model="form.capacity_5d_ratio_large" placeholder="2" data-field="capacity_5d_ratio_large" />
                      <span class="field-suffix">%（默认 2）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">大盘日均成交额</span>
                      <input type="number" step="100000000" min="1" v-model="form.capacity_large_turnover" placeholder="5000000000" data-field="capacity_large_turnover" />
                      <span class="field-suffix">元（默认 50 亿）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">冲击基数 impact_base</span>
                      <input type="number" step="1" min="0" max="50" v-model="form.capacity_impact_base" placeholder="0" data-field="capacity_impact_base" />
                      <span class="field-suffix">bps（默认 0）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">冲击上限 impact_cap</span>
                      <input type="number" step="0.5" min="0.01" max="50" v-model="form.capacity_impact_cap" placeholder="5" data-field="capacity_impact_cap" />
                      <span class="field-suffix">%（默认 5）</span>
                    </div>
                    <div class="field-row">
                      <span class="field-label">残量顺延 TTL</span>
                      <input type="number" step="1" min="1" max="30" v-model="form.capacity_slice_ttl_bars" placeholder="3" data-field="capacity_slice_ttl_bars" />
                      <span class="field-suffix">交易日（默认 3）</span>
                    </div>
                    <div class="field-row field-span-2">
                      <span class="field-label">冲击分母口径</span>
                      <select v-model="form.capacity_volume_caliber" data-field="capacity_volume_caliber">
                        <option value="">跟随组合（默认 prev5d_avg）</option>
                        <option value="prev5d_avg">前 5 日均量（无前视，推荐）</option>
                        <option value="same_day_bar">当日 bar 量（旧口径，含当日）</option>
                      </select>
                    </div>
                  </div>
                </details>
              </template>
              <div class="field-row field-span-2">
                <span class="field-label">流动性口径</span>
                <div class="field-control">
                  <select v-model="form.liquidity_caliber" data-field="liquidity_caliber">
                    <option value="">默认（当日 bar 量，含当日，旧口径）</option>
                    <option value="prev5d_avg">前 5 日均量（不含成交当日，新口径）</option>
                  </select>
                  <span class="field-hint">仅成交量闸门生效；口径写入快照，新旧结果不可混比</span>
                </div>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">滑点分母口径</span>
                <div class="field-control">
                  <select v-model="form.slippage_caliber" data-field="slippage_caliber">
                    <option value="">默认（当日 bar 量，含当日，旧口径）</option>
                    <option value="prev5d_avg">前 5 日均量（不含成交当日，新口径）</option>
                  </select>
                  <span class="field-hint">仅自适应滑点冲击生效；不改成交量闸门。日线当日全天量分母偏大、冲击偏低；新旧结果不可混比</span>
                </div>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.limit_fill_enabled"
                         data-field="limit_fill_enabled" />
                  <span class="field-hint">限价成交模型：仅当下一根 bar 的 low（买）/high（卖）穿越委托价才成交，
                    否则顺延并记 limit_not_filled（默认关 = 开盘直接成交，与既有结果逐字一致）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">时点股票池</span>
                <div class="field-control">
                  <select v-model="form.pool_pit_enabled" data-field="pool_pit_enabled">
                    <option value="">默认（跟随组合设置）</option>
                    <option value="on">开启：按成分调整表区间判当日成分</option>
                    <option value="off">关闭：全程用当前成分（旧口径，做对照）</option>
                  </select>
                  <span class="field-hint">开启后按期取历史成分（已调出的票也能取到行情），
                    当日不在池只禁开仓/加仓；已持仓被调出时只留痕、卖出与风控照旧（不强平）。
                    历史区间需先导入成分股调整表，否则按当前成分 fail-open</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div v-if="tqP2Blocked" class="tq-gate-notice">
          {{ tqP2Reason }}
        </div>
        <div class="modal-actions">
          <button @click="submit" class="btn btn-primary"
                  :disabled="submitting || tqP2Blocked"
                  :title="tqP2Blocked ? tqP2Reason : ''">{{ submitting ? '运行中...' : (tqP2Blocked ? '实盘优先，暂不可用' : '确定') }}</button>
          <button @click="showForm = false" class="btn" :disabled="submitting">取消</button>
        </div>
      </div>
    </div>

    <!-- 基础回测执行进度浮卡：非模态、不遮挡其他栏目，等待期间可继续查看/操作 -->
    <div v-if="runProgress" class="run-progress-dock" data-test="run-progress-modal">
      <h3 style="margin:0">回测执行进度</h3>
      <div class="rp-head">
        <span>{{ runProgress.name || `回测 #${runProgress.record_id ?? '—'}` }}</span>
        <span>{{ runProgress.pct > 0 ? `${runProgress.pct}%` : '准备中' }}</span>
      </div>
      <div class="rp-bar">
        <div class="rp-bar-fill" :class="{ indeterminate: runProgress.pct <= 0 }"
             :style="runProgress.pct > 0 ? { width: Math.min(100, runProgress.pct) + '%' } : undefined"></div>
      </div>
      <div class="rp-meta">
        <span>阶段：{{ runProgress.stage || '执行中' }}</span>
        <span>已用 {{ resumeSecText(runProgress.elapsed_seconds) }}<template v-if="runProgress.eta_seconds"> · 预计剩余 {{ resumeSecText(runProgress.eta_seconds) }}</template></span>
      </div>
      <div class="modal-actions">
        <button class="btn" :disabled="!runProgress.record_id || runProgressCanceling"
                @click="cancelRunningBacktest">{{ runProgressCanceling ? '取消请求已发…' : '取消回测' }}</button>
        <span style="color:var(--ink-soft);font-size:12px">期间可继续操作其他功能；完成后自动展开结果。</span>
      </div>
    </div>

    <!-- ============ 资金池 L2 拼盘（0021 B6）Modal ============ -->
    <div v-if="showPairing" class="modal-overlay modal-lg" @click.self="showPairing = false">
      <div class="modal-content">
        <h3 style="margin:0">新建拼盘（L2 同组合 / L3 跨组合）</h3>
        <div class="modal-body">
          <div v-if="pairingError" style="color:var(--red);margin-bottom:8px">{{ pairingError }}</div>
          <p style="color:var(--ink-soft);margin:4px 0 12px">
            L2：同组合内 1 个借款方；L3：可跨组合 2–3 个借款方，第 4 个按队列/拒绝策略处理。
            评估通过只代表可进入合并回测，不会启动实盘。
          </p>

          <!-- E1–E12 资格自检：建拼盘前先看组合是否够格（只读，不写库） -->
          <div class="form-group" data-test="pairing-eligibility">
            <label class="group-label">策略资格自检（E1–E12，只读）</label>
            <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
              <div class="field-row">
                <span class="field-label">组合</span>
                <select v-model.number="eligPortfolioId">
                  <option :value="null" disabled>请选择组合</option>
                  <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
                </select>
              </div>
              <div class="field-row">
                <span class="field-label">口径</span>
                <select v-model="eligScope">
                  <option value="L2">L2 同组合</option>
                  <option value="L3">L3 跨组合</option>
                </select>
              </div>
              <button class="btn btn-sm" data-test="pairing-eligibility-check"
                      :disabled="eligBusy" @click="checkEligibility">
                {{ eligBusy ? '判定中…' : '检查资格' }}
              </button>
              <span style="color:var(--ink-faint);font-size:12px">
                缺省取该组合最近一条已完成回测；L3 口径下 E9 容量缺失按拒绝处理。
              </span>
            </div>
            <div v-if="eligError" style="color:var(--red);margin-top:8px">{{ eligError }}</div>
            <template v-if="eligResult">
              <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0 6px">
                <span class="badge" :class="eligStatusClass(eligResult.status)">
                  {{ ELIG_STATUS_LABEL[eligResult.status || ''] || eligResult.status }}
                </span>
                <span style="font-size:12px;color:var(--ink-soft)">
                  回测记录 #{{ eligResult.record_id ?? '—' }} ·
                  口径 {{ pairScopeLabel(eligResult.scope) }} ·
                  判定 {{ eligResult.decided_at }}
                </span>
                <span v-if="eligResult.codes?.length" style="font-size:12px;color:var(--red)">
                  未通过：{{ eligResult.codes.map(c => c.code).join('、') }}
                </span>
                <span v-else style="font-size:12px;color:var(--green)">全部通过</span>
              </div>
              <div class="table-wrap" style="max-height:240px;overflow:auto">
                <table>
                  <thead><tr><th>检查项</th><th>结果</th><th>说明</th></tr></thead>
                  <tbody>
                    <tr v-for="c in eligResult.checks" :key="c.code">
                      <td>{{ c.code }} {{ c.rule }}</td>
                      <td>
                        <span class="badge" :class="c.passed ? 'badge-green'
                          : (c.severity === 'reject' ? 'badge-red' : 'badge-orange')">
                          {{ c.passed ? '通过' : (c.severity === 'reject' ? '拒绝' : '告警') }}
                        </span>
                      </td>
                      <td style="color:var(--ink-soft);font-size:12px">{{ c.message }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
          </div>
          <div class="form-group">
            <label class="group-label">拼盘配置</label>
            <div class="field-grid">
              <div class="field-row field-span-2">
                <span class="field-label">名称</span>
                <input v-model="pairingForm.name" placeholder="例如：主策略 + 搭配策略" />
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">类型</span>
                <select v-model="pairingForm.scope">
                  <option value="L2">L2 同组合内拼盘</option>
                  <option value="L3">L3 跨组合拼盘（2–3 借款方）</option>
                </select>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label">出借方组合</span>
                <select v-model="pairingForm.portfolio_strategy_id" @change="resetPairingMembers">
                  <option :value="0" disabled>请选择组合</option>
                  <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
                </select>
              </div>
              <div class="field-row">
                <span class="field-label">出借方策略</span>
                <select v-model="pairingForm.lender_strategy_id">
                  <option v-for="s in pairingStrategies" :key="s.id" :value="s.id">{{ s.name }}</option>
                </select>
              </div>

              <template v-if="pairingForm.scope === 'L2'">
                <div class="field-row">
                  <span class="field-label">借款方策略</span>
                  <select v-model="pairingForm.borrower_strategy_id">
                    <option v-for="s in pairingStrategies" :key="s.id" :value="s.id">{{ s.name }}</option>
                  </select>
                </div>
              </template>

              <template v-else>
                <div class="field-row field-span-2">
                  <span class="field-label">借款方（2–3 个，可跨组合）</span>
                  <div style="width:100%">
                    <div v-for="(b, i) in pairingForm.borrowers" :key="i"
                         style="display:flex;gap:6px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
                      <select v-model="b.portfolio_strategy_id" style="flex:1 1 120px">
                        <option :value="0" disabled>组合</option>
                        <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
                      </select>
                      <select v-model="b.strategy_id" style="flex:1 1 120px">
                        <option :value="0" disabled>策略</option>
                        <option v-for="s in strategiesOfPortfolio(b.portfolio_strategy_id)" :key="s.id" :value="s.id">{{ s.name }}</option>
                      </select>
                      <input type="number" v-model.number="b.max_share" min="0.01" max="1" step="0.05"
                             style="width:90px" title="最大占比（0–1）" />
                      <button class="btn btn-sm" :disabled="pairingForm.borrowers.length <= 2"
                              @click="removePairingBorrower(i)">移除</button>
                    </div>
                    <button class="btn btn-sm" :disabled="pairingForm.borrowers.length >= 3"
                            @click="addPairingBorrower">+ 借款方</button>
                  </div>
                </div>
                <div class="field-row">
                  <span class="field-label">超额策略</span>
                  <select v-model="pairingForm.queue_policy">
                    <option value="queue">排队（第 4 个按 TTL 等待）</option>
                    <option value="reject">直接拒绝</option>
                  </select>
                </div>
                <div class="field-row">
                  <span class="field-label">排队 TTL（交易日）</span>
                  <input type="number" v-model.number="pairingForm.queue_ttl_days" min="1" />
                </div>
              </template>

              <div class="field-row">
                <span class="field-label">借出本金</span>
                <input type="number" v-model.number="pairingForm.principal" min="0" />
              </div>
              <div class="field-row">
                <span class="field-label">借期（天）</span>
                <input type="number" v-model.number="pairingForm.loan_term_days" min="1" />
              </div>
            </div>
          </div>

          <div v-if="pairingPlans.length" class="form-group">
            <label class="group-label">已建拼盘</label>
            <div class="table-wrap">
              <table>
                <thead><tr><th>ID</th><th>类型</th><th>名称</th><th>成员</th><th>状态</th><th>健康</th><th>评估</th><th>本金</th><th>操作</th></tr></thead>
                <tbody>
                  <template v-for="p in pairingPlans" :key="p.id">
                    <tr>
                      <td>{{ p.id }}</td>
                      <td><span class="badge" :class="p.scope === 'L3' ? 'badge-blue' : 'badge-gray'">{{ pairScopeLabel(p.scope) }}</span></td>
                      <td>{{ p.name }}</td>
                      <td>
                        <button class="btn btn-sm" @click="togglePairingPlan(p)"
                                :title="`借款方 ${p.borrower_count} 个（拼盘只计一次）`">
                          {{ pairingExpandedId === p.id ? '▾' : '▸' }} {{ p.borrower_count }}
                        </button>
                      </td>
                      <td>
                        {{ pairingStatusText(p.status) }}
                        <span v-if="p.status === 'QUEUED' && p.queue" class="badge badge-blue"
                              style="margin-left:4px">
                          排队 #{{ p.queue.position }}<template v-if="p.queue.expires_at"> · 至 {{ p.queue.expires_at }}</template>
                        </span>
                      </td>
                      <td>
                        <button class="btn btn-sm" :disabled="pairingHealthBusy"
                                title="健康指标与暂停/恢复/退役"
                                @click="openPairingHealth(p)">查看</button>
                      </td>
                      <td :style="{ color: p.eval?.status === 'GO' ? 'var(--green)' : p.eval?.status === 'NO_GO' ? 'var(--red)' : 'var(--ink-soft)' }">
                        {{ p.eval?.status ? pairEvalStatusLabel(p.eval.status) : '—' }}
                      </td>
                      <td>{{ p.principal || '—' }}</td>
                      <td style="white-space:nowrap">
                        <button class="btn btn-sm" :disabled="pairingBusy" @click="evaluatePairing(p)">重新评估</button>
                        <button class="btn btn-sm" :disabled="pairingBusy || p.status !== 'DRAFT'" @click="approvePairing(p)">批准</button>
                        <!-- F5：部署到实盘会话属于阶段 G，先禁用占位，避免误触强制借贷 -->
                        <button class="btn btn-sm" disabled
                                title="阶段 G 才开放：实盘强制借贷与资金池执行"
                                data-test="pairing-deploy-disabled">部署实盘（阶段 G）</button>
                        <button class="btn btn-sm" :disabled="pairingBusy" @click="applyPairingToBacktest(p)">带入回测</button>
                        <button class="btn btn-sm" :disabled="pairingBusy || p.status !== 'DRAFT'" @click="removePairing(p)">删除</button>
                      </td>
                    </tr>
                    <tr v-if="pairingExpandedId === p.id">
                      <td colspan="9" style="background:var(--bg-soft)">
                        <div v-if="!p.borrowers.length" class="note">无借款方边（排队中不建边）。</div>
                        <table v-else style="width:100%">
                          <thead><tr><th>借款方</th><th>所属组合</th><th>最大占比</th><th>边状态</th><th>评估</th></tr></thead>
                          <tbody>
                            <tr v-for="e in p.borrowers" :key="e.id">
                              <td>{{ pairingStrategyName(e.borrower_id) }}</td>
                              <td>{{ pairingStrategyPortfolioName(e.borrower_id) }}</td>
                              <td>{{ e.max_share || '—' }}</td>
                              <td>{{ pairEdgeStatusLabel(e.status) }}</td>
                              <td>{{ e.evaluation_id ? `#${e.evaluation_id}` : '—' }}</td>
                            </tr>
                          </tbody>
                        </table>
                      </td>
                    </tr>
                  </template>
                </tbody>
              </table>
            </div>
          </div>

          <div v-if="pairingDetail" class="card" style="padding:10px;margin-bottom:10px">
            <p style="margin:0 0 6px">
              拼盘 #{{ pairingDetail.id }} · {{ pairScopeLabel(pairingDetail.scope) }} ·
              {{ pairingStatusText(pairingDetail.status) }}
              <span v-if="pairingDetail.queue" class="badge badge-blue" style="margin-left:4px">
                排队 #{{ pairingDetail.queue.position }}<template v-if="pairingDetail.queue.expires_at"> · 至 {{ pairingDetail.queue.expires_at }}</template>
              </span>
            </p>
            <div v-for="e in pairingDetail.edges" :key="e.id"
                 style="border-top:1px solid var(--line);padding:6px 0">
              借款方 <b>{{ pairingStrategyName(e.borrower_id) }}</b>
              （组合 {{ pairingStrategyPortfolioName(e.borrower_id) }}，占比 {{ e.max_share || '—' }}）
              · 边状态 {{ pairEdgeStatusLabel(e.status) }}
              · 评估 {{ e.evaluation_id ? `#${e.evaluation_id}` : '—' }}
              <span v-if="e.borrower_record_id" class="note"> · 记录 #{{ e.borrower_record_id }}</span>
            </div>
          </div>

          <div v-if="pairingDetail?.eval" class="card" style="padding:10px">
            <p style="margin:0 0 6px">
              评估结论：<b>{{ pairEvalStatusLabel(pairingDetail.eval.status) }}</b>
              <span v-if="pairingDetail.eval.reasons.length">（{{ pairingDetail.eval.reasons.join('；') }}）</span>
            </p>
            <ul style="margin:0;padding-left:18px">
              <li v-for="h in pairingDetail.eval.hard" :key="h.code">
                {{ h.code }} {{ h.state === 'pass' ? '通过' : h.state === 'fail' ? '失败' : '待定' }}：{{ h.message }}
              </li>
              <li v-for="s in pairingDetail.eval.soft" :key="s.feature">
                {{ s.feature }}（{{ s.state === 'pass' ? '通过' : s.state === 'fail' ? '不通过' : s.state === 'warn' ? '警告' : '待定' }}）：{{ s.message }}
              </li>
            </ul>
          </div>

          <!-- 0021 G3：健康指标与暂停/恢复/退役 -->
          <div v-if="pairingHealth" class="card" style="padding:10px">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
              <p style="margin:0 0 6px">
                拼盘 #{{ pairingHealth.plan_id }} 健康：
                <b>{{ pairingHealth.latest ? pairHealthStatusLabel(pairingHealth.latest.status) : '无快照' }}</b>
                <span class="note">（拼盘状态 {{ pairingStatusText(pairingHealth.plan_status) }}）</span>
              </p>
              <span class="note" v-if="pairingHealth.latest">
                截至 {{ pairingHealth.latest.as_of }} · 连续正常 {{ pairingHealth.latest.normal_streak }} 日
              </span>
            </div>
            <div v-if="pairingHealth.latest" class="table-wrap">
              <table>
                <thead><tr><th>指标</th><th>数值</th><th>判定</th><th>阈值</th><th>说明</th></tr></thead>
                <tbody>
                  <tr v-for="it in pairingHealth.latest.items" :key="it.code">
                    <td>{{ it.label }}</td>
                    <td>{{ it.value === null ? '—' : it.value }}</td>
                    <td :style="{ color: it.state === 'suspend' ? 'var(--red)' : it.state === 'watch' ? 'var(--gold)' : 'var(--ink-soft)' }">
                      {{ healthStateText(it.state) }}
                    </td>
                    <td class="note">{{ it.threshold }}</td>
                    <td>{{ it.message }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-else class="note">
              暂无健康快照：需由运维按日写入观测（相关性/回撤/ADV/抢单/召回/成交率/对账）。
            </div>
            <div v-if="pairingHealth.resume" class="note" style="margin-top:6px">
              上次恢复：{{ pairingHealth.resume.reason }}
              <template v-if="pairingHealth.resume.valid_until"> · 有效期 {{ pairingHealth.resume.valid_until }}</template>
            </div>
            <div v-if="pairingHealth.retire_reason" class="note" style="margin-top:6px">
              退役：{{ pairingHealth.retire_reason.reason }}
            </div>
            <div style="display:flex;gap:6px;margin-top:8px">
              <button v-if="['WATCH', 'SUSPENDED'].includes(pairingHealth.plan_status)"
                      class="btn btn-sm" :disabled="pairingHealthBusy"
                      @click="resumePairingHealthAction">人工恢复</button>
              <button v-if="pairingHealth.plan_status !== 'RETIRED'"
                      class="btn btn-sm" :disabled="pairingHealthBusy"
                      @click="retirePairingHealthAction">退役</button>
              <button class="btn btn-sm" @click="pairingHealth = null">收起</button>
            </div>
          </div>
        </div>
        <div class="modal-actions">
          <button class="btn btn-primary" :disabled="pairingBusy" @click="createPairing">
            {{ pairingBusy ? '处理中...' : '创建草稿并评估' }}
          </button>
          <button class="btn" @click="showPairing = false">关闭</button>
        </div>
      </div>
    </div>

    <!-- ============ 发起回测配置指南 Modal ============ -->
    <div v-if="showBacktestGuide" class="modal-overlay modal-lg" @click.self="showBacktestGuide = false">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">发起回测配置指南</h3>
          <div style="display:flex;gap:8px">
            <router-link class="btn btn-sm" to="/backtest-cases" data-field="cases-link">回测案例</router-link>
            <button class="btn btn-sm" @click="showBacktestGuide = false">关闭</button>
          </div>
        </div>
        <div class="modal-body" style="margin-top:12px">
          <div class="form-group">
            <label class="group-label">一、基本参数</label>
            <div class="guide-block">
              <p class="guide-step"><b>复权模式</b>：exact=不复权真实价 + 显式公司行为（送转/分红/停牌/退市），
                <b>默认且与实盘信号同口径</b>；front=前复权（历史价被压缩）；back=后复权；
                dual=信号不复权+后复权记账（历史兼容）。</p>
              <p class="guide-step"><b>成本口径</b>：回测按模型计费（佣金含最低 5 元 / 卖出印花税 /
                买卖双向过户费），实盘成本取柜台真实成交成本（含费、含送转摊薄，可能为负或未知），
                <b>两者不可逐日对比</b>；2026-11-11 前发起的历史回测需在新过户费口径下重跑才严格可比。</p>
              <p class="guide-step"><b>评估口径</b>：absolute=绝对收益（年化/回撤/卡玛）；relative=相对收益
                （信息比率/超额/下行捕获）。仅影响验收块。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">二、高级选项（面板默认折叠，四项默认勾选）</label>
            <div class="guide-block">
              <p class="guide-step"><b>IS/OOS 采纳门槛（C7）</b>：默认勾选，比例默认 0.3；回测完成时评估样本外年化 ≥ 比例×样本内年化且不跑输基准，
                否则标记 rejected（记录保留）。防样本内过拟合。</p>
              <p class="guide-step"><b>费用预留</b>：默认勾选；买入审批含佣金，避免现金为负（run 级，单次回测生效）。</p>
              <p class="guide-step"><b>自适应滑点（临时）</b>：默认勾选：临时开启市场冲击成本；不勾=用组合默认。
                冲击系数留空=用组合默认。</p>
              <p class="guide-step"><b>成交量约束/容量上限（run 级覆盖）</b>：成交量约束默认勾选；发起回测弹窗的成交量/容量选项可
                临时覆盖组合配置做 A/B 对比，不改组合。</p>
              <p class="guide-step"><b>K 线缓存（backtest.kline_cache）</b>：enabled 默认 false，
                dir=data/kline_cache，today_ttl_seconds=300；关闭＝每次回测直连数据源，开启后复用历史 parquet，
                当日数据超过 TTL 会刷新。</p>
              <p class="guide-step"><b>风控规则</b>：信号优先级 风控（止损/止盈/移动止损）&gt; 公式信号；
                移动止损跟踪持仓最高价回撤≥阈值触发，是核心出场机制（实测贡献约 70% 利润）。</p>
              <p class="guide-step"><b>时点股票池（PIT）</b>：三档——默认（跟随组合）/ 开启（按成分调整表区间判当日成分）/
                关闭（全程用当前成分，旧口径）。开启后按期取历史成分，已调出的票仍能取到行情；当日不在池只禁开仓、加仓，
                <b>已持仓被调出只留痕（决策事件 pool_exit_holding），卖出与风控照旧，不强制清仓</b>。
                需要先导入该指数的成分调整表，缺表时按当前成分 fail-open 并在快照标注来源。
                开关、段数、digest、来源会写进 params_snapshot.pool_timeline，详情页口径行与导出报告都会显示；
                PIT 与旧口径结果不可混比。设置起始日期前可看日期框下方的一行 PIT 覆盖组件，直接查覆盖区间与建议起点
                （「设为起点」/「展开明细」/「完整 PIT 说明」，不新增侧栏栏目）。</p>
              <p class="guide-step"><b>限价成交模型</b>：勾选后仅当下一根 bar 的 low（买）/ high（卖）穿越委托价才成交，
                否则顺延并记 limit_not_filled；默认关＝开盘直接成交，与既有结果逐字一致。</p>
              <p class="guide-step"><b>日内亏损口径 / 市场多空门控 / 行业门控 / 名额分配口径</b>：均为 run 级覆盖，
                只影响本次回测、不改组合配置。名额分配决定同一根 bar 多信号抢名额的顺序；行业门控与市场门控的
                覆盖值会在详情页与报告中留痕，便于 A/B 对照。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">三、建议</label>
            <div class="guide-block">
              <p class="guide-note">· 长区间（5 年以上）建议用 dual 复权 + 开启成交量约束/自适应滑点，结果更贴近实盘。</p>
              <p class="guide-note">· 动态仓位务必设容量上限（=实盘可动用资金），否则复利后单仓可达数百万、实盘无法成交。
                实测：容量 1000 万 + 单仓 10% → 单仓封顶 100 万。</p>
              <p class="guide-note">· 成交量占比建议 1%~3%（实盘机构≤1-2%），10% 仅适合超大盘股。</p>
              <p class="guide-note">· 回测完成后详情页自动给出「🧪 验证结论」，先看容量/危机防御/样本外再判断结果可信度。</p>
              <p class="guide-note">· 收益衰减是正常的：加约束后收益下降但更真实；若收益暴跌，检查约束是否过严。</p>
              <p class="guide-note">· 做 PIT 对照时只改「时点股票池」一项，其余参数、区间、复权保持一致；
                两条记录的期末净值差异才是成分调整本身的影响。</p>
              <p class="guide-note">· 需要与他人/历史记录横向比较时，先看详情页口径摘要是否一致（容量模型、流动性、滑点、
                名额分配、PIT）；标「口径待更新」的旧记录不可直接混比。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">四、本轮补充字段（2026-11-22）</label>
            <div class="guide-block">
              <table>
                <thead><tr><th>字段</th><th>含义</th><th>取值范围</th><th>默认值</th><th>回测/实盘继承</th></tr></thead>
                <tbody>
                  <tr><td><code>max_order_amount</code>（单笔上限）</td>
                      <td>单次委托金额上限（元），0=本次不限额</td>
                      <td>≥0；留空</td><td>跟随组合（默认 300,000，定稿建议 1,000,000）</td>
                      <td>策略字段双端继承；run 级覆盖不落库，不改组合与实盘。增量回测指纹不含该字段，改后需全量重跑</td></tr>
                  <tr><td><code>capacity_model</code>（容量模型）</td>
                      <td>linear=4% 成交量闸门 + 线性冲击；sqrt（v3）=前 5 日均量因果参与率预算 + sqrt 冲击 + 残量按交易日顺延，与每日参与率二选一</td>
                      <td>默认 / linear / sqrt</td><td>跟随组合（linear）</td>
                      <td>linear 为组合默认、双端口径一致；sqrt 支持组合级 + run 级覆盖，版本串由实际生效参数生成（见第七节）</td></tr>
                  <tr><td><code>slippage_impact_coef</code>（冲击系数）</td>
                      <td>自适应滑点的冲击系数：linear 有效滑点 = 基础滑点 + 系数×订单量/当日量（封顶 10%）；sqrt（v3）总冲击 = 组合滑点 + impact_base（默认 0）+ k×√参与率</td>
                      <td>0~1（界面按 % 输入 1~100）</td><td>跟随组合（0.10）</td>
                      <td>双端继承；run 级覆盖不落库；sqrt 下与每日参与率二选一，k 建议从 0.02~0.03 起</td></tr>
                  <tr><td><code>volume_limit_ratio</code>（参与率/成交量占比）</td>
                      <td>单笔成交量 ≤ 成交量分母 × 该比例</td>
                      <td>(0, 1]</td><td>跟随组合（模型默认 0.10，本组合 0.04）</td>
                      <td>双端继承；run 级覆盖不落库</td></tr>
                  <tr><td><code>liquidity_caliber</code>（流动性口径）</td>
                      <td>成交量分母：<b>当日 bar 量</b>（same_day_bar）= 成交当根 bar 全天量（含当日，旧）；<b>前5日均量</b>（prev5d_avg）= 成交日前 5 个有效交易日均量（不含当日，推荐）</td>
                      <td>默认：当日 bar 量（旧） / 前5日均量（新）</td><td>组合级可保存默认；回测弹窗 run 级覆盖</td>
                      <td>口径写入快照，新旧结果不可混比</td></tr>
                  <tr><td><code>slippage_caliber</code>（滑点分母口径）</td>
                      <td>自适应滑点冲击参与率的分母：<b>当日 bar 量</b>（same_day_bar）= 成交当根 bar 全天量（含当日，分母偏大、冲击偏低，旧）；<b>前5日均量</b>（prev5d_avg）= 成交日前 5 个有效交易日均量（不含当日）</td>
                      <td>默认：当日 bar 量（旧） / 前5日均量（新）</td><td>组合级可保存默认；回测弹窗 run 级覆盖</td>
                      <td>只影响自适应滑点（不改成交量闸门）；口径写入快照，新旧结果不可混比</td></tr>
                  <tr><td><code>participation_zero_volume_policy</code>（缺分钟切片处置）</td>
                      <td>参与率开启后，某日无有效分钟切片但日线有量时：<code>fallback_open</code>=退化为当日开盘价单笔成交（旧行为）；<code>reject</code>=拒绝开盘价兜底、留痕并顺延残量（可选严格档）</td>
                      <td>fallback_open（默认） / reject</td><td>跟随组合（fallback_open）</td>
                      <td>仅参与率开启时生效；run 级覆盖不落库，写入参数快照</td></tr>
                  <tr><td><code>pool_pit_enabled</code>（时点股票池）</td>
                      <td>按成分调整表区间判当日成分；持仓被调出只留痕、不强制卖出</td>
                      <td>默认（跟随组合）/ 开 / 关</td><td>跟随组合</td>
                      <td>run 级覆盖不落库；写入 params_snapshot.pool_timeline（含段数与 digest）</td></tr>
                  <tr><td><code>limit_fill_enabled</code>（限价成交模型）</td>
                      <td>下一根 bar 的 low/high 穿越委托价才成交，否则顺延并记 limit_not_filled</td>
                      <td>开 / 关</td><td>关（开盘直接成交）</td>
                      <td>仅 run 级；关＝与既有结果逐字一致</td></tr>
                  <tr><td><code>open_rank_mode</code>（名额分配口径）</td>
                      <td>同一 bar 多信号争抢名额时的排序依据</td>
                      <td>跟随组合 / 代码升序 / 其它（随配置）</td><td>跟随组合</td>
                      <td>run 级覆盖不落库；详情页与报告标注实际口径</td></tr>
                </tbody>
              </table>
              <p class="guide-step"><b>使用方式（每日参与率 + 分钟容量派生单笔）</b>：
                发起回测 → 展开「高级选项」→「每日参与率」选「开」（本次开启：日级参与率额度 + 日内 bar 分摊）
                →「缺分钟切片处置」按需选 <code>reject</code>（可选严格档，拒绝开盘价兜底；默认 <code>fallback_open</code> 保持旧行为）
                → 若希望完全由分钟容量派生单笔，把本次「单笔上限」填 <code>0</code>。
                「单笔上限」与参与率<b>二选一、不并行</b>：填 0 后 <code>cap_quantity</code> 单片金额闸与
                <code>_fill_participation_day</code> 父订单累计裁剪同时失效，不叠加固定单笔上限（如 50 万）；
                留空或正数仍按单笔上限裁剪。卖出侧走同一套分钟切片（额度独立、无前视），可摊薄止盈等大额卖单冲击。
                以上均为 run 级覆盖，不改组合与实盘；写入参数快照，新旧口径不可混比。</p>
              <p class="guide-note"><b>送转零成本批次</b>：公司行为产生的送转股按 <code>SPLIT</code> 类型单独记录，
                不产生佣金/印花税，也不计入成本卡的成交笔数；成交表、报告与成交 CSV 均显示为「送转」。</p>
              <p class="guide-note"><b>成交匹配窗口</b>：决策事件与成交的匹配窗口为 5 个交易日（触发值 ≠ 交易收益，
                以成交时间/成交价/净盈亏为准）。</p>
              <p class="guide-note"><b>已知口径差异</b>：回测流动性默认「当日 bar 量」，实盘按「前 5 日均量」。
                同一标的同一天可成交量因此不同：回测分母含当日成交、更宽松；实盘分母只含此前 5 日，缩量/放量日差异可达数倍。
                需要贴近实盘时，本次回测显式选「前5日均量（prev5d_avg）」；新旧口径结果不要混比。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">五、分钟级（日线以下）周期口径</label>
            <div class="guide-block">
              <p class="guide-step"><b>结论</b>：所选组合含 1m/5m/15m/30m/1h 子策略时，本次回测结果<b>不能线性外推到实盘</b>。
                收益、回撤、胜率在两端不是同一件事，只作方向参考。</p>
              <p class="guide-step"><b>取数</b>：回测用 TQ 原生分钟线，一次取全；实盘按「自有库 → 快照 → 原生」三级取数
                （默认全开，自有库与回测同源）。原生依赖外部 TDX 工具持续写盘，停写 &gt;180s 自动回落快照并留痕；
                快照可能丢 bar、首根不全、成交量串位。下载器仅在实盘会话运行时拉数。</p>
              <p class="guide-step"><b>成交</b>：回测「完整分钟 bar + 下一根开盘必成交」；实盘信号 bar 收盘挂限价、
                默认不追价、180s 未成交撤单。<b>离线实测</b>约 7.2% 买单 / 7.9% 卖单在信号价无成交，均价偏劣。</p>
              <p class="guide-step"><b>绑定</b>：只绑定不继承。实盘按当前策略行重建，不继承策略、周期、risk_timing、
                追价、单笔上限、复权；分钟策略的「次日执行」在实盘不生效。</p>
              <p class="guide-note">· 风控评估时点由「策略周期 + 会话盘中逐 1m 风控开关」决定，与数据源无关；
                回测的日末峰值保护（daily_close_peak_enabled）只在混合周期场景有意义，纯 1d 无影响。</p>
              <p class="guide-note">· 想验证分钟策略的真实滑点与不成交率，先用小资金实盘跑一段，对比同一区间的
                回测成交均价，不要用回测收益直接定资金规模。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">六、导出与报告</label>
            <div class="guide-block">
              <p class="guide-step"><b>HTML 报告</b>：离线单文件、数字与详情接口同源，包含概览、采纳验收、净值/回撤、
                资金效率双口径、主要回撤段、勾稽、成本与单笔仓位、市场状态、稳健性、持续性、策略绩效
                （先「收益贡献（主口径）」五字段与负现金透支警示，原分账净值表标为「辅助参考，含跨策略融资」）、
                收益分布、信号漏斗、执行审计、风控拦截、门控释放/召回时间轴、交易明细与参数附录；头部口径行含时点股票池
                （段数/digest/来源）与旧口径提示。</p>
              <p class="guide-step"><b>PDF</b>：与 HTML 同源，但属<b>印刷版</b>——成交明细只列最近 300 笔、
                逐闸门下钻每类前 40 条（最多 8 类），含收益贡献主口径段，完整数据请看 HTML 或 CSV。依赖本机 Edge/Chrome
                （自动发现，含 EdgeCore 安装形态），找不到时页面会直接给出原因而不是下载一个坏文件。</p>
              <p class="guide-step"><b>CSV</b>：成交 CSV 的送转记为「送转」（不是 SPLIT）；快照 CSV 的比例列已换算成百分数；
                指标 CSV 含成本/成交额 bps、初始本金、累计出金、成本拖累占比、配置滑点、实现滑点、最大单笔成交额、最大单笔与平均单笔占当日总资产、
                大额成交笔数与占比、集中度，末尾追加策略收益贡献行与汇总（原有行不变）。</p>
              <p class="guide-step"><b>同步持仓股到通达信自选</b>：优先取期末快照的真实持仓（数量&gt;0），
                没有快照时才回退为本次成交涉及的股票去重；按钮提示会写明当前口径。</p>
              <p class="guide-note">· 回测未完成（运行中/失败）时导出入口禁用，避免生成空壳报告。
                旧记录若显示「口径待更新」，导出报告会同样标注，不要把新旧口径混在一张表里比。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">七、sqrt 容量模型（v3 因果口径，可选压测档）</label>
            <div class="guide-block">
              <p class="guide-step"><b>定位与二选一</b>：默认 <code>linear</code>（v1，旧口径逐位不变）。
                <code>sqrt</code> 是「大资金容量风险压测档」，与「每日参与率」<b>二选一、不并行</b>
                （弹窗自动互斥，服务端同时开启会直接 400），避免两套容量预算叠乘压制。</p>
              <p class="guide-step"><b>使用方式</b>：发起回测 → 高级选项 →「容量模型」选 <code>sqrt</code>
                → 选冲击系数 <code>k</code> → 需要自定义时展开「sqrt 高级参数」（留空=跟随组合/引擎默认，非 run 级覆盖）
                → 提交后参数快照 <code>capacity_model_version</code> 写入 <code>v3-sqrt-…</code>，含全部生效参数，
                任一改动即版本变化、不可与旧记录混比。</p>
              <p class="guide-step"><b>v3 口径修正（相对旧 v2）</b>：① 日线/更粗周期按<b>严格早于当日的前 5 日均量</b>
                定预算（分钟周期按时间戳因果累计），消除当日全天量前视；② 总冲击 =
                <code>组合 slippage + impact_base + k×√参与率</code>，<code>impact_base</code> 默认 0，
                消除与组合滑点双重基础计费；超过 <code>impact_cap</code>（默认 5%）判不可成交；
                ③ 残量 TTL 单位由「根 bar」改为<b>交易日</b>（同日多 bar 不重复计数）；
                ④ 大盘/中小盘由<b>前 5 日均成交额</b> ≥ <code>capacity_large_turnover</code>（默认 50 亿）判定，
                分钟周期不再恒判中小盘；⑤ 冲击参与率分母默认 <code>prev5d_avg</code>（前 5 日均量，无前视）。</p>
              <p class="guide-step"><b>默认参数与整定建议</b>：单日 0.5%/1%、5 日 1.5%/2%、k=0.10、impact_base=0、
                冲击上限 5%、TTL=3 交易日、大盘 50 亿。旧默认 k=0.10 配 0.5% 预算往返冲击约 2.2%（约 A/C 固定成本 5.5 倍），
                适合压测不宜直接当生产口径。大资金建议起点：<code>k=0.02~0.03</code>、<code>impact_base=0</code>、
                <code>单日 1%~2%</code>、<code>5 日 3%~5%</code>、<code>prev5d_avg</code>、TTL=3 交易日。
                解除 50 万单笔封顶应优先用「比例化单笔」（<code>max_order_amount=0</code> +
                策略 <code>max_order_pct_equity=1%</code>）；需要分钟级真实执行则走「每日参与率」底座。</p>
              <p class="guide-note">· 组合侧「sqrt 容量模型参数」分组可保存组合级默认；前端留空即不覆盖，
                优先级为 run 级 &gt; 组合级 &gt; 引擎默认。全部参数仅在 <code>capacity_model=sqrt</code> 时生效。</p>
            </div>
          </div>
        </div>
        <div class="modal-actions">
          <button @click="showBacktestGuide = false" class="btn btn-primary">知道了</button>
        </div>
      </div>
    </div>

    <!-- ============ 参数设定使用指南 Modal（与组合编辑内联面板同一组件）============ -->
    <div v-if="showParamGuide" class="modal-overlay modal-lg" @click.self="showParamGuide = false">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">参数设定使用指南</h3>
          <button class="btn btn-sm" @click="showParamGuide = false">关闭</button>
        </div>
        <div class="modal-body" style="margin-top:12px">
          <ParameterGuide />
        </div>
        <div class="modal-actions">
          <button @click="showParamGuide = false" class="btn btn-primary">知道了</button>
        </div>
      </div>
    </div>

  </div>

  <!-- ============ 详情报告视图 ============ -->
  <div v-else class="report-page">
    <!-- 报告头 -->
    <div class="report-header">
      <button @click="backToList" class="back-link btn btn-sm">← 返回</button>
      <RouterLink v-if="detail?.index_enhancement_run_id"
                  :to="{ path: '/index-enhancement', query: { run: String(detail.index_enhancement_run_id) } }"
                  class="btn btn-sm" style="margin-left:8px"
                  data-test="detail-jump-index-enhancement"
                  title="本记录是指增编排的卫星腿，点击查看 ETF 核心 + 卫星的相对收益分析">↗ 查看指增相对收益</RouterLink>
      <h1>{{ currentRecord.name }}
        <span v-if="currentRecord.caliber_stale" class="badge badge-red" style="margin-left:8px;vertical-align:middle"
              :title="currentRecord.caliber_stale_reason || '口径已过期'">口径已过期</span>
      </h1>
      <p class="subtitle" v-if="currentRecord.caliber_stale">
        该记录 {{ currentRecord.caliber_stale_reason }}，不可与新口径结果直接比较。
      </p>
      <p class="subtitle">{{ currentRecord.start_date }} ~ {{ currentRecord.end_date }} · {{ subtitle }}</p>
      <!-- 口径摘要：分「成交与容量」「结构与风控」两行等宽网格，避免标签混排换行错乱 -->
      <div v-if="detail" class="caliber-panel" data-test="caliber-summary">
        <div class="caliber-panel-head">
          <span class="caliber-panel-title">口径摘要</span>
          <span class="caliber-panel-sub">同色同档可比 · 悬停卡片查看口径说明</span>
        </div>
        <div class="caliber-row">
          <div class="caliber-row-label">成交与容量</div>
          <div class="caliber-row-grid caliber-row-grid--4">
            <div class="caliber-tag" :class="caliberV1 ? 'caliber-old' : 'caliber-new'"
                 title="容量模型版本：v1 为固定单笔上限线性闸门；v2 为参与率 + sqrt 冲击 + 残量顺延">
              <span class="caliber-key">容量模型版本</span> <span class="caliber-val"><code>{{ detail.capacity_model_version || 'v1' }}</code>
                <em>{{ caliberV1 ? '线性闸门 + 固定单笔上限，旧' : '参与率 + sqrt 冲击 + 残量顺延' }}</em></span>
            </div>
            <div class="caliber-tag" :class="detail.liquidity_caliber === 'prev5d_avg' ? 'caliber-new' : 'caliber-old'"
                 :title="detail.liquidity_caliber === 'prev5d_avg'
                   ? '成交量分母 = 成交日之前 5 个有效交易日日均量（无前视），与实盘同口径'
                   : '成交量分母 = 成交当根 bar 的成交量（日线含当日未来信息），旧口径'">
              <span class="caliber-key">流动性口径</span> <span class="caliber-val">{{ detail.liquidity_caliber === 'prev5d_avg' ? '前5日均量（不含当日）' : '当日 bar 量（含当日，旧）' }}</span>
            </div>
            <div class="caliber-tag" :class="detail.slippage_caliber === 'prev5d_avg' ? 'caliber-new' : 'caliber-old'"
                 :title="detail.slippage_caliber === 'prev5d_avg'
                   ? '滑点分母 = 成交日之前 5 个有效交易日日均量（无前视），与实盘同口径'
                   : '滑点分母 = 成交当根 bar 全天量（日线含当日），旧口径'">
              <span class="caliber-key">滑点口径</span> <span class="caliber-val">{{ detail.slippage_caliber === 'prev5d_avg' ? '前5日均量（不含当日）' : '当日 bar 量（含当日，旧）' }}</span>
            </div>
            <div class="caliber-tag" :class="detail.open_rank_stale ? 'caliber-old' : 'caliber-new'"
                 data-test="open-rank-tag"
                 :title="detail.open_rank_stale
                   ? '旧记录没有名额分配口径记录（P0 之前：代码升序先到先得，且 max_holdings 不数同 bar 已分配）→ 与修复后结果不可混比'
                   : '同一 bar 多个 OPEN 抢有限名额时的排序口径；名额不超开/被拒回补对三档都生效'">
              <span class="caliber-key">名额分配</span> <span class="caliber-val">{{ openRankLabel }}</span>
            </div>
          </div>
        </div>
        <div class="caliber-row">
          <div class="caliber-row-label">结构与风控</div>
          <div class="caliber-row-grid caliber-row-grid--3">
            <div class="caliber-tag" :class="exitMode === 'live' ? 'caliber-new' : 'caliber-old'"
                 data-test="exit-mode-tag" :title="exitModeTip">
              <span class="caliber-key">退出模式</span> <span class="caliber-val">{{ exitModeLabel }}</span>
            </div>
            <div v-if="detail.pool_timeline" class="caliber-tag"
                 :class="detail.pool_timeline.enabled && detail.pool_timeline.interval_count ? 'caliber-new' : 'caliber-old'"
                 data-test="pool-pit-tag"
                 :title="detail.pool_timeline.enabled
                   ? `按成分调整表区间判定当日成分（${detail.pool_timeline.interval_count || 0} 段${detail.pool_timeline.coverage_from ? `，覆盖自 ${detail.pool_timeline.coverage_from}` : ''}；source=${detail.pool_timeline.source === 'run_override' ? '本次回测覆盖' : '跟随组合'}；digest ${(detail.pool_timeline.digest || '').slice(0, 8) || '—'}）：持仓被调出只留痕、不强制卖出；无区间覆盖的日期回落到当前成分`
                   : '按当前成分回测（未启用时点股票池，存在前视）'">
              <span class="caliber-key">时点股票池</span> <span class="caliber-val">{{ pitTimelineText }}</span>
            </div>
            <div v-else class="caliber-tag caliber-old" data-test="pool-pit-tag"
                 title="该记录生成时尚未记录时点股票池口径（PIT 功能之前）">
              <span class="caliber-key">时点股票池</span> <span class="caliber-val">未记录</span>
            </div>
            <div v-if="strategySizingText" class="caliber-tag caliber-new" data-test="strategy-sizing-tag"
                 title="按 params_snapshot 冻结参数 × 初始资金静态估算；实际下单还受动态净值、现金/敞口闸、单笔上限与实盘集中度约束">
              <span class="caliber-key">生效定量</span> <span class="caliber-val">{{ strategySizingText }}</span>
            </div>
          </div>
        </div>
      </div>
      <p class="subtitle caliber-warn" v-if="detail && caliberOldDims.length" data-test="caliber-mix-warn"
         style="margin-left:0">
        口径待更新：{{ caliberOldDims.join(' / ') }}，不可与新口径结果混比；需可比请用「前5日均量」口径重跑。
      </p>
      <template v-if="currentRecord.id && canExport">
      <a :href="`/api/backtest/records/${currentRecord.id}/export/html`"
         target="_blank"
         class="btn btn-sm"
         style="margin-top:8px;display:inline-block"
         title="下载离线 HTML 单文件报告">
        📄 导出 HTML 报告
      </a>
      <a :href="`/api/backtest/records/${currentRecord.id}/export/csv?kind=trades`"
           target="_blank" class="btn btn-sm"
           style="margin-top:8px;display:inline-block;margin-left:6px"
           title="导出成交明细 CSV（UTF-8 BOM，Excel 可直接打开）">成交 CSV</a>
        <a :href="`/api/backtest/records/${currentRecord.id}/export/csv?kind=snapshots`"
           target="_blank" class="btn btn-sm"
           style="margin-top:8px;display:inline-block;margin-left:6px"
           title="导出组合日快照 CSV">快照 CSV</a>
        <a :href="`/api/backtest/records/${currentRecord.id}/export/csv?kind=metrics`"
           target="_blank" class="btn btn-sm"
           style="margin-top:8px;display:inline-block;margin-left:6px"
           title="导出指标汇总 CSV">指标 CSV</a>
        <button class="btn btn-sm" :disabled="pdfBusy" @click="downloadPdf"
                style="margin-top:8px;display:inline-block;margin-left:6px"
                title="导出 PDF（调用本机 Edge/Chrome 无头打印；无浏览器时给出提示）">
          {{ pdfBusy ? '生成中…' : '导出 PDF' }}
        </button>
      </template>
      <span v-else-if="currentRecord.id" class="btn btn-sm"
            style="margin-top:8px;display:inline-block;opacity:.5;cursor:not-allowed"
            :title="`回测${currentRecord.status === 'running' ? '进行中' : '未完成或失败'}，暂不可导出`">
        导出不可用（回测{{ currentRecord.status === 'running' ? '进行中' : '未完成' }}）
      </span>
      <button @click="syncPositionsBlock" class="btn btn-sm"
              style="margin-top:8px;display:inline-block;margin-left:6px"
              :disabled="detailStockCodes.length === 0"
              :title="`口径：${positionSyncBasis}——写入通达信自选板块；覆盖写入板块`">
        🔗 同步持仓股到通达信自选
      </button>
    </div>

    <!-- 资金池只读专题（A4 额度推导 / C6 评估补充 / D4 门控时间轴）：统一折叠，默认收起 -->
    <div class="capital-pool-section">
      <div class="section-title capital-pool-header" @click="capitalPoolCollapsed = !capitalPoolCollapsed"
           data-test="capital-pool-toggle">
        <span>💼 资金池与门控专题（只读）</span>
        <span class="capital-pool-caret" :class="{ open: !capitalPoolCollapsed }"
              @click.stop="capitalPoolCollapsed = !capitalPoolCollapsed">▶</span>
        <span class="capital-pool-hint">额度推导 · 评估补充 · 门控时间轴；查看不参与交易，默认收起</span>
      </div>
      <template v-if="!capitalPoolCollapsed">

    <!-- 资金池额度推导（0021 A4）：只读，默认关闭，仅展示不参与交易 -->
    <div class="card" style="margin-top:12px;padding:14px">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap">
        <span style="font-weight:600;font-size:14px">💰 资金池额度推导（只读）</span>
        <span style="font-size:12px;color:var(--ink-soft)">默认关闭；仅展示，不参与交易</span>
        <button class="btn btn-sm" style="margin-left:auto"
                :disabled="capitalDeriveLoading || !currentRecord.portfolio_strategy_id"
                @click="loadCapitalDerive">
          {{ capitalDeriveLoading ? '查询中…' : (capitalDerive ? '刷新' : '查询额度') }}
        </button>
      </div>

      <p v-if="capitalDeriveError" class="ca-msg ca-warn">{{ capitalDeriveError }}</p>

      <div v-if="capitalDeriveNotDerivable"
           style="padding:10px 12px;border-radius:6px;border:1px solid var(--red);font-size:13px;color:var(--red)">
        不可推导：{{ capitalDeriveNotDerivable }}
      </div>

      <p v-else-if="!capitalDerive" style="font-size:12px;color:var(--ink-soft);margin:0">
        按当前回测记录的组合展示额度推导结果（只读）。资金池开关默认关闭。
      </p>

      <p v-else-if="capitalDerive.enabled === false" style="font-size:13px;color:var(--ink-soft);margin:0">
        <b>未启用</b>：资金池开关关闭（capital_pool.enabled=false），不计算额度。
        <span v-if="capitalDerive.reasons.length">原因：{{ capitalDerive.reasons.join('；') }}</span>
      </p>

      <template v-else>
        <div style="display:flex;flex-wrap:wrap;gap:18px;font-size:13px;margin-bottom:10px">
          <span>组合额度 <b>{{ fmtMoney(capitalDerive.entitlement) }}</b></span>
          <span>目标利用率上限 <b>{{ fmtPct(capitalDerive.utilization_cap) }}</b></span>
          <span v-if="capitalDerive.headroom !== null && capitalDerive.headroom !== undefined">
            当前缺口 <b>{{ fmtMoney(capitalDerive.headroom) }}</b>
          </span>
          <span v-if="capitalDerive.binding && capitalDerive.binding.length">
            被约束卡住 <b>{{ capitalDerive.binding.map(capitalBindingLabel).join('、') }}</b>
          </span>
          <span style="color:var(--ink-soft)">状态 {{ capitalQuotaStatusLabel(capitalDerive.status) }}</span>
        </div>

        <div class="section-title" style="font-size:13px">约束项</div>
        <table v-if="capitalDerive.limits && capitalDerive.limits.length">
          <thead><tr>
            <th>约束</th><th>金额</th><th>来源</th><th>计算过程</th><th>降级</th>
          </tr></thead>
          <tbody>
            <tr v-for="l in capitalDerive.limits" :key="l.key">
              <td>{{ l.label }}<span style="color:var(--ink-soft)">（{{ l.key }}）</span></td>
              <td>{{ fmtMoney(l.amount) }}</td>
              <td>{{ capitalSourceLabel(l.source) }}</td>
              <td>{{ l.formula }}</td>
              <td>{{ l.degraded ? '是' : '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else style="font-size:12px;color:var(--ink-soft)">无约束项</p>

        <div class="section-title" style="font-size:13px">策略额度</div>
        <table v-if="capitalDerive.strategies && capitalDerive.strategies.length">
          <thead><tr>
            <th>策略</th><th>状态</th><th>策略资金</th><th>单仓上限</th><th>毛额度</th><th>被约束卡住</th>
          </tr></thead>
          <tbody>
            <tr v-for="s in capitalDerive.strategies" :key="String(s.strategy_id)">
              <td>#{{ s.strategy_id }}</td>
              <td>{{ capitalQuotaStatusLabel(s.status) }}</td>
              <td>{{ fmtMoney(s.fund) }}</td>
              <td>{{ fmtMoney(s.single_position_limit) }}</td>
              <td>{{ fmtMoney(s.gross_quota) }}</td>
              <td>{{ (s.binding || []).map(capitalBindingLabel).join('、') || '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else style="font-size:12px;color:var(--ink-soft)">无策略额度</p>

        <p v-if="capitalDerive.warnings && capitalDerive.warnings.length"
           style="font-size:12px;color:var(--ink-soft);margin:8px 0 0">
          降级：{{ capitalDerive.warnings.join('、') }}
        </p>
        <p v-if="capitalDerive.reasons && capitalDerive.reasons.length"
           style="font-size:12px;color:var(--ink-soft);margin:4px 0 0">
          说明：{{ capitalDerive.reasons.join('；') }}
        </p>
      </template>
    </div>

    <!-- 0021 C6：利用率分位 / 容量斜率 / 现金出口候选（全部只读，无执行） -->
    <div class="card" style="margin-top:12px;padding:14px">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap">
        <span style="font-weight:600;font-size:14px">🧮 资金池评估补充（只读）</span>
        <span style="font-size:12px;color:var(--ink-soft)">C 阶段：只看不执行，未接实盘</span>
      </div>

      <div class="section-title" style="font-size:13px">历史利用率分位</div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <button class="btn btn-sm" :disabled="utilizationLoading"
                @click="loadUtilization">
          {{ utilizationLoading ? '查询中…' : (utilization ? '刷新利用率' : '查询利用率') }}
        </button>
        <span v-if="utilization" style="font-size:12px;color:var(--ink-soft)">
          样本 {{ utilization.samples }} / 窗口 {{ utilization.window }}
          <span v-if="utilization.status !== 'ok'">（降级：{{ utilization.degraded.join('、') }}）</span>
        </span>
      </div>
      <p v-if="utilizationError" class="ca-msg ca-warn">{{ utilizationError }}</p>
      <div v-if="utilization && utilization.enabled !== false"
           style="display:flex;flex-wrap:wrap;gap:18px;font-size:13px">
        <span>均值 <b>{{ ratioText(utilization.u_mean) }}</b></span>
        <span>p50 <b>{{ ratioText(utilization.u_p50) }}</b></span>
        <span>p90 <b>{{ ratioText(utilization.u_p90) }}</b></span>
        <span>p95 <b>{{ ratioText(utilization.u_p95) }}</b></span>
        <span>最大 <b>{{ ratioText(utilization.u_max) }}</b></span>
        <span>当前 <b>{{ ratioText(utilization.u_current) }}</b></span>
      </div>
      <p v-else-if="utilization && utilization.enabled === false"
         style="font-size:12px;color:var(--ink-soft);margin:0">
        资金池开关未启用，不计算利用率分位。
      </p>
      <p v-if="utilization && utilization.status !== 'ok'"
         style="font-size:12px;color:var(--warn);margin:6px 0 0">
        样本不足：{{ utilization.reasons.join('；') }}
      </p>

      <div class="section-title" style="font-size:13px;margin-top:12px">容量斜率</div>
      <div v-if="validation && validation.capacity_metrics"
           style="display:flex;flex-wrap:wrap;gap:18px;font-size:13px">
        <span v-if="validation.capacity_metrics.adv">
          ADV 占比 <b>{{ ratioText(String(validation.capacity_metrics.adv.ratio)) }}</b>
          （阈值 {{ ratioText(String(validation.capacity_metrics.adv.threshold)) }}）
        </span>
        <span v-if="validation.capacity_metrics.concentration">
          单票集中 <b>{{ ratioText(String(validation.capacity_metrics.concentration.max_single_weight ?? '')) }}</b>
        </span>
        <span v-if="validation.capacity_metrics.exposure">
          资金占用 <b>{{ ratioText(String(validation.capacity_metrics.exposure.recent_utilization)) }}</b>
        </span>
      </div>
      <p style="font-size:12px;color:var(--ink-soft);margin:6px 0 0">
        容量曲线斜率与边际收益需 ≥3 个规模点的同口径联合回测，当前未提供时返回
        <b>PENDING_DATA</b>，不做猜测。
      </p>

      <div class="section-title" style="font-size:13px;margin-top:12px">现金管理候选</div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <button class="btn btn-sm" :disabled="outletsLoading" @click="loadOutlets">
          {{ outletsLoading ? '查询中…' : (outlets.length ? '刷新标的' : '查询标的') }}
        </button>
        <span style="font-size:12px;color:var(--ink-soft)">未验证/过期一律不可借；执行按钮禁用</span>
      </div>
      <p v-if="outletsError" class="ca-msg ca-warn">{{ outletsError }}</p>
      <p v-if="outletsDisabled" style="font-size:12px;color:var(--ink-soft);margin:0">
        现金管理开关未启用（capital_pool.cash_outlet_enabled=false）。
      </p>
      <p v-else-if="outletEvalError" class="ca-msg ca-warn">{{ outletEvalError }}</p>
      <table v-if="!outletsDisabled && outlets.length" style="margin-top:6px">
        <thead><tr>
          <th>代码</th><th>名称</th><th>流动性</th><th>风险</th>
          <th>验证</th><th>评估</th><th>执行</th>
        </tr></thead>
        <tbody>
          <tr v-for="o in outlets" :key="o.id">
            <td>{{ o.code }}</td>
            <td>{{ o.name }}</td>
            <td>{{ o.liquidity === 't0' ? 'T+0' : o.liquidity === 't1' ? 'T+1' : '到期' }}{{ o.term_days ? ` / ${o.term_days}天` : '' }}</td>
            <td>{{ o.risk_level || '—' }}</td>
            <td>{{ o.verified ? `已验至 ${o.verify_expires_at || '—'}` : '未验证' }}</td>
            <td>
              <button class="btn btn-sm" :disabled="outletEvaluating === o.id"
                      @click="evaluateOutlet(o)">
                {{ outletEvaluating === o.id ? '评估中…' : '评估' }}
              </button>
              <span style="margin-left:6px;font-size:12px;color:var(--ink-soft)">{{ outletCodesText(o) }}</span>
            </td>
            <td>
              <button class="btn btn-sm" disabled
                      title="阶段 G 才开放：现金管理执行需人工/半自动/自动三档与对账">执行（阶段 G）</button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!outletsDisabled && !outletsLoading" style="font-size:12px;color:var(--ink-soft);margin:0">
        暂无已登记的现金管理标的。
      </p>
    </div>

    <!-- 0021 D4：门控释放/召回时间轴（只读，不改变成交） -->
    <div class="card" style="margin-top:12px;padding:14px">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap">
        <span style="font-weight:600;font-size:14px">🔁 门控释放/召回时间轴（只读）</span>
        <span style="font-size:12px;color:var(--ink-soft)">
          D 阶段：按日快照 gate_state 推进，只调额度上限与借据，不改变成交
        </span>
      </div>
      <p v-if="!gateRelease" style="font-size:12px;color:var(--ink-soft);margin:0">
        本次回测未启用门控释放/召回建模（gate_release_plan）。
      </p>
      <template v-else>
        <div style="display:flex;flex-wrap:wrap;gap:18px;font-size:13px;margin-bottom:8px">
          <span>版本 <b>{{ gateRelease.version }}</b></span>
          <span>
            出借方 <b>{{ gateRelease.lender_strategy_id }}</b> →
            借款方 <b>{{ gateRelease.borrower_strategy_id }}</b>
          </span>
          <span v-for="(v, k) in gateRelease.final_budgets" :key="k">
            最终额度 #{{ k }} <b>{{ fmtMoney(Number(v)) }}</b>
          </span>
        </div>
        <p v-if="!gateReleaseEvents.length"
           style="font-size:12px;color:var(--ink-soft);margin:0">
          区间内没有释放/召回动作（门控未关闭或资金池未启用）。
        </p>
        <table v-else style="margin-top:6px">
          <thead><tr>
            <th>日期</th><th>门控</th><th>状态</th><th>原因码</th>
            <th>释放额</th><th>召回</th><th>缺口</th>
          </tr></thead>
          <tbody>
            <tr v-for="(e, i) in gateReleaseEvents" :key="`${e.day}-${i}`">
              <td>{{ e.day }}</td>
              <td>{{ gateReleaseGateText(e.gate) }}</td>
              <td>{{ gateReleaseStatusText(e.status) }}</td>
              <td style="font-size:12px;color:var(--ink-soft)">
                {{ (e.reasons || []).map(gateReleaseReasonText).join('、') }}
              </td>
              <td>{{ e.release_amount ? fmtMoney(Number(e.release_amount)) : '—' }}</td>
              <td style="font-size:12px">
                {{ e.recalled.length ? `${e.recalled.length} 笔` : '—' }}
                <span v-if="e.due_recalled && e.due_recalled.length"
                      style="color:var(--ink-soft)">（含到期）</span>
              </td>
              <td>{{ Number(e.shortfall) > 0 ? fmtMoney(Number(e.shortfall)) : '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p style="font-size:12px;color:var(--ink-soft);margin:8px 0 0">
          口径：T+1 确认关闭 → T+2 释放闲置额度；恢复确认后立即召回并冻结对方额度；
          已持仓不强制卖出，只禁止新增。本卡片只读，不改变既有回测结果。
        </p>
      </template>
    </div>

      </template>
    </div>

    <!-- 回测告警：completed 但存在行情跳过/公式报错/输出线缺失/区间零信号 -->
    <div v-if="currentRecord.warnings && currentRecord.warnings.length"
         class="card signal-preflight-banner">
      <div class="spb-title">
        ⚠️ 回测告警 {{ currentRecord.warnings.length }} 项
        <span>（回测已完成，但可能存在行情数据或信号问题）</span>
      </div>
      <ul class="spb-list">
        <li v-for="(w, i) in currentRecord.warnings" :key="i">{{ w }}</li>
      </ul>
    </div>

    <!-- F1 数据质量：覆盖率 / 缺根 / 被剔除假 bar（只展示，不影响回测结果） -->
    <div v-if="dataQuality" class="card" style="margin-top:12px;padding:14px">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">
        <span style="font-weight:600;font-size:14px">🧹 数据质量</span>
        <span style="font-size:12px;color:var(--ink-soft)">
          取数覆盖率 · 缺根 · 剔除假 bar（{{ dataQuality.window.start }} ~ {{ dataQuality.window.end }}，只观测不影响回测）
        </span>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:16px;font-size:13px;margin-bottom:10px">
        <span>覆盖率 <b>{{ fmtPct(dataQuality.summary.coverage_ratio) }}</b></span>
        <span>有数据股票 <b>{{ dataQuality.stocks_with_data }}/{{ dataQuality.requested_stocks }}</b></span>
        <span>缺根 <b>{{ dataQuality.summary.missing_bars }}</b> 根</span>
        <span>剔除伪影价 <b>{{ dataQuality.summary.dropped_artifact_bars }}</b> 根</span>
        <span>剔除无成交假 bar <b>{{ dataQuality.summary.dropped_no_trade_bars }}</b> 根</span>
      </div>
      <table v-if="dqPeriods.length">
        <thead><tr>
          <th>周期</th><th>池并集</th><th>应有</th><th>实有</th><th>缺根</th>
          <th>覆盖率</th><th>伪影剔除</th><th>假 bar 剔除</th>
        </tr></thead>
        <tbody>
          <tr v-for="[p, q] in dqPeriods" :key="p">
            <td>{{ p }}</td>
            <td>{{ q.union_bars }}</td>
            <td>{{ q.expected_bars }}</td>
            <td>{{ q.kept_bars }}</td>
            <td>{{ q.missing_bars }}</td>
            <td>{{ fmtPct(q.coverage_ratio) }}</td>
            <td>{{ q.dropped_artifact_bars }}</td>
            <td>{{ q.dropped_no_trade_bars }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="dqMissingStocks.length" style="margin-top:8px;font-size:12px;color:var(--ink-soft)">
        整只无行情（{{ dqMissingStocks.length }}）：{{ dqMissingStocks.slice(0, 20).join('、') }}
        <template v-if="dqMissingStocks.length > 20"> 等</template>
      </div>
    </div>

    <!-- 成交模型统计：每日参与率 + 跨日累积（仅开启时展示，未开启整块隐藏） -->
    <div v-if="participationView" class="card" data-test="participation-panel"
         style="margin-top:12px;padding:14px">
      <div class="participation-head">
        <span class="participation-title">🧮 成交模型统计</span>
        <span class="participation-sub">
          每日参与率 + 跨日累积 · {{ participationView.modelVersion || '—' }}
          · 参数来源 {{ participationView.sourceLabel }}（只观测，不改成交结果）
        </span>
      </div>
      <div class="participation-row">
        <span v-for="p in participationView.params" :key="p.label" data-test="participation-param">
          {{ p.label }} <b>{{ p.value }}</b>
        </span>
      </div>
      <div class="participation-section">买入侧</div>
      <div class="participation-row">
        <span v-for="it in participationView.buy" :key="it.label" data-test="participation-buy">
          {{ it.label }} <b>{{ it.value }}</b>
          <em v-if="it.note">{{ it.note }}</em>
        </span>
      </div>
      <div class="participation-section">卖出侧</div>
      <div class="participation-row">
        <span v-for="it in participationView.sell" :key="it.label" data-test="participation-sell">
          {{ it.label }} <b>{{ it.value }}</b>
          <em v-if="it.note">{{ it.note }}</em>
        </span>
      </div>
      <div class="participation-section">逐日参与率分布（成交股数 / 当日成交量）</div>
      <table class="participation-table">
        <thead><tr>
          <th>侧别</th><th>P50</th><th>P90</th><th>最大</th><th>样本天数</th>
        </tr></thead>
        <tbody>
          <tr v-for="d in participationView.distributions" :key="d.side">
            <td>{{ d.side }}</td>
            <td>{{ d.p50 }}</td>
            <td>{{ d.p90 }}</td>
            <td>{{ d.max }}</td>
            <td>{{ d.samples }}</td>
          </tr>
        </tbody>
      </table>
      <div class="participation-section">降级与脏数据</div>
      <div class="participation-row">
        <span v-for="it in participationView.dirty" :key="it.label" data-test="participation-dirty">
          {{ it.label }} <b>{{ it.value }}</b>
        </span>
      </div>
      <div v-if="participationView.barCapped" class="participation-row participation-row--warn"
           data-test="participation-bar-capped">
        bar 物理上限裁剪（participation_bar_volume_capped）
        触发 <b>{{ participationView.barCapped.count }}</b> 次，
        累计裁剪 <b>{{ participationView.barCapped.qty }}</b> 股
      </div>
    </div>

    <!-- 验证结论：容量健康 + 危机防御 + 样本外引用（自动流程化） -->
    <div class="card" style="margin-top:12px;padding:14px">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">
        <span style="font-weight:600;font-size:14px">🧪 验证结论</span>
        <span style="font-size:12px;color:var(--ink-soft)">
          判断与建议 · 容量数值统一在「成本与单笔仓位 → 规模约束」
        </span>
        <button class="btn btn-sm" style="margin-left:auto" :disabled="valRecomputing"
                @click="onRecomputeValidation">
          {{ valRecomputing ? '重算中…' : '重算验证结论' }}
        </button>
        <span v-if="valMsg" class="ca-msg" :class="{ 'ca-warn': valWarn }">{{ valMsg }}</span>
      </div>
      <div v-if="validation" class="metric-grid">
        <!-- 容量健康：只保留判断/建议 + 交叉引用 -->
        <div class="metric-card metric-card--wide" v-if="capacityVerdict">
          <span class="metric-kicker">容量健康</span>
          <div class="metric-headline">
            <span class="metric-pill" :class="'metric-tone--' + capacityVerdict.tone">
              {{ capacityVerdict.healthy ? '健康' : `预警 ${capacityVerdict.count} 项` }}
            </span>
            <span class="metric-sub">敞口上限 · 仓位利用率 · 集中度 · ADV</span>
          </div>
          <ul v-if="capacityVerdict.conclusions.length" class="metric-advice">
            <li v-for="(c, i) in capacityVerdict.conclusions" :key="'c' + i">{{ c }}</li>
          </ul>
          <p v-else class="metric-conclusion">未命中容量/集中度阈值。</p>
          <template v-if="capacityVerdict.advice.length">
            <span class="metric-kicker">建议</span>
            <ul class="metric-advice">
              <li v-for="(a, i) in capacityVerdict.advice" :key="'a' + i">{{ a }}</li>
            </ul>
          </template>
          <button class="btn btn-sm" style="align-self:flex-start;margin-top:auto" @click="scrollToCapacityStructure">
            查看成本与单笔仓位 · 规模约束 ↓
          </button>
        </div>

        <!-- 样本外引用 -->
        <div class="metric-card metric-card--narrow">
          <span class="metric-kicker">样本外验证</span>
          <div class="metric-headline">
            <span class="metric-pill" :class="'metric-tone--' + oosView.tone">{{ oosView.label }}</span>
            <span v-if="oosView.detail" class="metric-sub">{{ oosView.detail }}</span>
          </div>
          <p class="metric-conclusion">
            <template v-if="validation.oos">{{ validation.oos.name }}</template>
            <template v-else>尚无 Walk-Forward 运行，建议先做样本外验证再采纳。</template>
          </p>
          <RouterLink v-if="validation.oos" to="/backtest/analysis" class="btn btn-sm"
                      style="align-self:flex-start;margin-top:auto">查看</RouterLink>
          <RouterLink v-else to="/backtest/analysis" class="btn btn-sm btn-primary"
                      style="align-self:flex-start;margin-top:auto"
                      @click="prefillWalkForward">立即发起验证</RouterLink>
        </div>

        <!-- 危机防御：结论 + 最差窗口 + 明细 -->
        <div class="metric-card metric-card--full">
          <span class="metric-kicker">危机防御</span>
          <template v-if="crisisSummary">
            <div class="metric-headline">
              <span class="metric-pill" :class="'metric-tone--' + crisisSummary.tone">{{ crisisSummary.label }}</span>
              <span class="metric-sub">固定窗口 · 历史锁定 · 不随结果回填</span>
            </div>
            <p class="metric-conclusion">{{ crisisSummary.conclusion }}</p>
            <div class="metric-mini-row">
              <div v-if="crisisSummary.worst">
                <span>最差窗口</span><b>{{ crisisSummary.worst.name }}</b>
              </div>
              <div v-if="crisisSummary.worst">
                <span>策略收益</span>
                <b :class="(crisisSummary.worst.strategy_return ?? 0) >= 0 ? 'text-red' : 'text-green'">
                  {{ crisisSummary.worst.strategy_return === null ? '—' : fmtSignedPct(crisisSummary.worst.strategy_return) }}
                </b>
              </div>
              <div>
                <span>最低现金占比</span>
                <b>{{ crisisSummary.minCash === null ? '—' : fmtPct(crisisSummary.minCash) }}</b>
              </div>
              <div>
                <span>最大窗口回撤</span>
                <b class="text-green">{{ crisisSummary.maxDd === null ? '—' : fmtPct(crisisSummary.maxDd) }}</b>
              </div>
            </div>
            <table>
              <thead><tr>
                <th>危机窗口</th><th>策略收益</th><th>基准收益</th><th>窗口回撤</th><th>最低现金占比</th><th>判定</th>
              </tr></thead>
              <tbody>
                <tr v-for="c in validation.crisis" :key="c.key">
                  <td>{{ c.name }}</td>
                  <td :class="(c.strategy_return ?? 0) >= 0 ? 'text-red' : 'text-green'">{{ c.strategy_return === null ? '—' : fmtSignedPct(c.strategy_return) }}</td>
                  <td :class="(c.benchmark_return ?? 0) >= 0 ? 'text-red' : 'text-green'">{{ c.benchmark_return === null ? '—' : fmtSignedPct(c.benchmark_return) }}</td>
                  <td class="text-green">{{ c.max_drawdown === null ? '—' : fmtPct(c.max_drawdown) }}</td>
                  <td>{{ c.min_cash_ratio === null ? '—' : fmtPct(c.min_cash_ratio) }}</td>
                  <td>
                    <span class="badge" :class="c.verdict === 'defensive' ? 'badge-green' : c.verdict === 'exposed' ? 'badge-red' : 'badge-gray'"
                          :title="c.reason">{{ c.verdict === 'defensive' ? '防御 ✓' : c.verdict === 'exposed' ? '暴露 ✗' : '—' }}</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </template>
          <p v-else class="metric-conclusion">回测区间未覆盖任何固定危机窗口。</p>
        </div>
      </div>
      <p v-else class="metric-conclusion" style="color:var(--ink-soft)">
        该记录暂无验证结论，可点击「重算验证结论」按落库快照重建（容量 / 危机 / 样本外）。
      </p>
    </div>

    <!-- 采纳验收 -->
    <div class="section-title" @click="showAcceptance = !showAcceptance" style="cursor:pointer;display:flex;align-items:center;gap:8px">
      <span>采纳验收（{{ acceptanceProfile === 'absolute' ? '绝对收益' : '相对收益' }}）</span>
      <span v-if="acceptance" class="badge" :class="acceptance.pass === true ? 'badge-green' : acceptance.pass === false ? 'badge-red' : 'badge-gray'">
        {{ acceptance.pass === true ? '通过' : acceptance.pass === false ? '未通过' : '数据不足' }}
      </span>
      <span style="font-size:12px;color:var(--ink-faint)">{{ showAcceptance ? '▲' : '▼' }}</span>
    </div>
    <div v-show="showAcceptance" class="card" style="padding:12px">
      <div style="margin-bottom:8px">
        <button class="btn btn-sm" :class="{ 'btn-primary': acceptanceProfile === 'absolute' }" @click="switchAcceptanceProfile('absolute')">绝对收益</button>
        <button class="btn btn-sm" :class="{ 'btn-primary': acceptanceProfile === 'relative' }" @click="switchAcceptanceProfile('relative')" style="margin-left:6px">相对收益</button>
      </div>
      <table v-if="acceptance">
        <thead><tr><th>指标</th><th>门槛</th><th>实际</th><th>结论</th></tr></thead>
        <tbody>
          <tr v-for="c in acceptance.checks" :key="c.metric">
            <td>{{ c.label }}</td>
            <td>{{ c.op }} {{ (c.metric.includes('return') || c.metric.includes('drawdown')) ? (c.threshold * 100).toFixed(2) + '%' : c.threshold }}</td>
            <td>{{ c.value === null ? '—' : (c.metric.includes('return') || c.metric.includes('drawdown')) ? (c.value * 100).toFixed(2) + '%' : c.value.toFixed(2) }}</td>
            <td><span class="badge" :class="c.pass === true ? 'badge-green' : c.pass === false ? 'badge-red' : 'badge-gray'">{{ c.pass === true ? '过' : c.pass === false ? '未过' : '—' }}</span></td>
          </tr>
        </tbody>
      </table>
      <p v-else>无验收数据</p>
    </div>

    <!-- 关键指标摘要 -->
    <div class="section-title">关键指标摘要</div>
    <div class="summary-section">
      <div v-for="c in summaryCards" :key="c.label" class="summary-card" :class="c.tone">
        <div class="title">{{ c.label }}</div>
        <div class="value">{{ c.value }}</div>
      </div>
    </div>

    <!-- 整体表现指标 -->
    <div class="section-title">整体表现指标</div>
    <div class="stats-grid">
      <div v-for="s in overallStats" :key="s.label" class="stat-card"
           :class="{ clickable: !!s.anchor }"
           @click="s.anchor && scrollToSection(s.anchor)">
        <div class="value">{{ s.value }}</div>
        <div class="label">{{ s.label }}</div>
      </div>
    </div>

    <div ref="crisisAlphaSectionEl" class="ca-section">
      <div class="section-title ca-header" @click="toggleCaSection">
        <span>🌪️ 危机Alpha 专题分析</span>
        <span class="ca-caret" :class="{ open: !caCollapsed }" @click.stop="toggleCaSection">▶</span>
      </div>

      <template v-if="!caCollapsed">
      <div v-if="caStatus === null" class="card" style="padding:12px">
        <p style="color:var(--ink-soft);margin:0 0 8px">本次回测未包含危机Alpha分析。</p>
        <button class="btn btn-sm btn-primary" :disabled="recomputing" @click="recomputeCa">
          {{ recomputing ? '计算中…' : '重新计算' }}
        </button>
        <span v-if="recomputeMsg" :class="recomputeMsgClass">{{ recomputeMsg }}</span>
      </div>

      <div v-else-if="caStatus === 'failed' && !ca" class="card" style="padding:12px">
        <p style="color:var(--red);margin:0 0 8px">危机Alpha分析失败：{{ crisisAlpha?.error || '未知原因' }}</p>
        <button class="btn btn-sm btn-primary" :disabled="recomputing" @click="recomputeCa">
          {{ recomputing ? '计算中…' : '重新计算' }}
        </button>
        <span v-if="recomputeMsg" :class="recomputeMsgClass">{{ recomputeMsg }}</span>
      </div>

      <div v-else-if="caStatus === 'insufficient' && !ca" class="card" style="padding:12px">
        <p style="color:var(--ink-soft);margin:0">样本不足：{{ crisisAlpha?.error || '共同交易日不足 30 天' }}</p>
      </div>

      <template v-else>
        <div class="ca-banner">
          <div class="t">{{ ca?.strategy_name }} · 危机Alpha专项分析</div>
          <div class="d">
            {{ ca?.strategy_name }} 在 A 股宽基系统性下跌阶段的对冲能力评估
          </div>
          <div class="d">
            数据区间 {{ ca?.performance.start }} ~ {{ ca?.performance.end }} ｜ 主基准：{{ ca?.benchmark_name }}
            ｜ 周频 {{ ca?.n_weeks }} 个收益周 ｜ 下跌 {{ ca?.quadrant.n_down }} 周
          </div>
        </div>

        <div class="ca-kpi-grid">
          <div v-for="k in caKpis" :key="k.label" class="ca-kpi">
            <div class="v" :style="{ color: k.color }">{{ k.value }}</div>
            <div class="l">{{ k.label }}</div>
            <div class="s">{{ k.sub }}</div>
          </div>
        </div>

        <div class="ca-status">
          <span>统计口径：策略与主基准共同交易日内的周频收益</span>
          <span v-if="caSkipped.length">已跳过基准：{{ caSkipped.join('、') }}</span>
          <span v-if="crisisAlpha?.computed_at">
            计算于 {{ crisisAlpha?.computed_at?.replace('T', ' ').slice(0, 19) }}
          </span>
          <button class="btn btn-sm" :disabled="recomputing" @click="recomputeCa">
            {{ recomputing ? '计算中…' : '重新计算' }}
          </button>
          <span v-if="recomputeMsg" :class="recomputeMsgClass">{{ recomputeMsg }}</span>
        </div>

        <p v-if="caStatus !== 'completed'" class="ca-note" style="color:var(--red)">
          本次{{ caStatus === 'failed' ? '重算失败' : '计算样本不足' }}（{{ crisisAlpha?.error || '未知原因' }}），
          下方为上次成功结果（计算于 {{ crisisAlpha?.computed_at?.replace('T', ' ').slice(0, 19) }}）；可稍后重算。
        </p>

        <div class="section-title" style="font-size:14px">一、核心结论</div>
        <p class="ca-note">
          在 {{ ca?.quadrant.n_down }} 个{{ ca?.benchmark_name }}下跌周中，{{ ca?.strategy_name }}
          有 <strong>{{ pct1(ca?.quadrant.alpha_ratio) }}</strong> 的周次实现危机对冲（其中
          <strong>{{ pct1(ca?.quadrant.up_rate) }}</strong> 逆势上涨、
          <strong>{{ pct1((ca?.quadrant.counts.跌得少 ?? 0) / Math.max(ca?.quadrant.n_down ?? 1, 1)) }}</strong>
          跌幅不足股票一半），而真正“跟着跌”或“跌更多”的周次合计仅
          <strong>{{ pct1(ca?.quadrant.follow_ratio) }}</strong>。下跌周平均收益
          <strong :class="valueClass(ca?.quadrant.down_avg_s)">{{ pctSigned(ca?.quadrant.down_avg_s) }}</strong>
          （同期{{ ca?.benchmark_name }}平均 {{ pctSigned(ca?.quadrant.down_avg_b) }}），
          与基准整体相关仅 <strong>{{ num(ca?.performance.corr, 3) }}</strong>，
          且在最深的 {{ caEventStat.n }} 次基准回撤中有 {{ caEventStat.hedged }} 次逆势录得正收益。
        </p>
        <div class="ca-tags">
          <span class="ca-tag" style="background:var(--red)">
            危机Alpha {{ pct1(ca?.quadrant.alpha_ratio) }} · {{ ca?.alpha_rating }}
          </span>
          <span class="ca-tag" style="background:var(--gold)">
            综合评分 {{ num(ca?.score.total_score, 1) }} · {{ ca?.score.rating }}
          </span>
        </div>

        <div class="section-title" style="font-size:14px">二、产品与基准走势</div>
        <div class="chart-box">
          <div ref="caNavEl" class="ca-chart"></div>
        </div>
        <p class="ca-note">
          淡红色阴影为 {{ ca?.benchmark_name }} 深度回撤区间（自高点回撤超过 5%）；
          危机Alpha各项统计均在策略与基准的共同交易日内计算。
        </p>
        <div class="table-container">
          <table>
            <thead><tr><th>指标</th><th>{{ ca?.strategy_name }}</th><th>{{ ca?.benchmark_name }}</th></tr></thead>
            <tbody>
              <tr v-for="r in caPerfRows" :key="r.指标">
                <td>{{ r.指标 }}</td>
                <td :class="valueClass(0)">{{ r.策略 }}</td>
                <td>{{ r.基准 }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-title" style="font-size:14px">三、危机Alpha四档分类</div>
        <div class="chart-box">
          <div ref="caPieEl" class="ca-chart" style="min-height:440px"></div>
        </div>
        <div class="table-container">
          <table>
            <thead><tr><th>分类</th><th>周数</th><th>占比</th><th>平均周收益</th></tr></thead>
            <tbody>
              <tr v-for="r in caCatRows" :key="r.分类">
                <td :style="{ color: r.color, fontWeight: 700 }">{{ r.分类 }}</td>
                <td>{{ r.周数 }}</td>
                <td>{{ r.占比 }}</td>
                <td :class="valueClass(r.avg)">{{ r.平均周收益 }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="ca-sub">深跌周条件检验（更严苛）</div>
        <div class="table-container">
          <table class="ca-cond-table">
            <thead><tr><th>条件</th><th>周数</th><th>股票平均</th><th>策略平均</th><th>收涨比例</th></tr></thead>
            <tbody>
              <tr v-for="r in caCondRows" :key="r.条件">
                <td>{{ r.条件 }}</td>
                <td>{{ r.周数 }}</td>
                <td class="text-green">{{ r.股票平均 }}</td>
                <td :class="valueClass(r.s_avg)">{{ r.策略平均 }}</td>
                <td>{{ r.收涨比例 }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-title" style="font-size:14px">四、极端下跌周 TOP{{ caTopStat.n }}</div>
        <div class="chart-box">
          <div ref="caTopEl" class="ca-chart"></div>
        </div>
        <p class="ca-note">
          {{ ca?.benchmark_name }}跌幅最大的 {{ caTopStat.n }} 周中，{{ ca?.strategy_name }}
          有 {{ caTopStat.up }} 周逆势录得正收益，{{ caTopStat.beat }} 周跑赢基准，且整体跌幅远小于股票。
        </p>

        <div class="section-title" style="font-size:14px">五、全周期四象限分布</div>
        <div class="chart-box">
          <div ref="caScatterEl" class="ca-chart"></div>
        </div>
        <p class="ca-note">左上象限（股跌+策略涨）即“危机Alpha”区，是{{ ca?.strategy_name }}点位最密集的区域。</p>

        <div class="section-title" style="font-size:14px">六、深度回撤事件独立性</div>
        <div v-if="caEventRows.length === 0" class="table-container">
          <div class="empty-state"><p>分析区间内未触发基准深度回撤事件。</p></div>
        </div>
        <template v-else>
          <div class="table-container">
            <TableToolbar
              :filters="caEventTable.filterSpecs"
              :keyword="{ label: '搜索', placeholder: '结果' }"
              :search-text="caEventTable.searchText.value"
              :filter-state="caEventTable.filterState.value"
              :displayed-count="caEventTable.displayedCount.value"
              :total-count="caEventTable.totalCount.value"
              @update:search-text="(v: string) => (caEventTable.searchText.value = v)"
              @update:filter-state="(v: any) => (caEventTable.filterState.value = v)"
              @reset="caEventTable.reset"
            />
            <table class="ca-event-table">
              <thead><tr>
                <th v-for="c in caEventTable.columns" :key="c.key"
                    :class="{ sortable: c.sortable }"
                    @click="c.sortable && caEventTable.toggleSort(c.key)">
                  {{ c.label }}
                  <span v-if="caEventTable.sortKey.value === c.key">{{ caEventTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
                </th>
              </tr></thead>
              <tbody>
                <tr v-for="r in caEventTable.pagedRows.value" :key="r.回撤起点">
                  <td>{{ r.回撤起点 }}</td>
                  <td>{{ r.回撤低点 }}</td>
                  <td class="text-green">{{ r.基准 }}</td>
                  <td :class="valueClass(r.strategy_ret)">{{ r.策略 }}</td>
                  <td :class="valueClass(r.excess)">{{ r.超额 }}</td>
                  <td :style="{ color: r.hedged ? 'var(--red)' : 'var(--ink-soft)', fontWeight: 700 }">{{ r.结果 }}</td>
                </tr>
              </tbody>
            </table>
            <div v-if="caEventTable.displayedCount.value === 0" class="empty-state"><p>无匹配事件</p></div>
            <TablePager
              :page="caEventTable.page.value" :page-size="caEventTable.pageSize.value"
              :total-pages="caEventTable.totalPages.value"
              :displayed-count="caEventTable.displayedCount.value" :total-count="caEventTable.totalCount.value"
              @update:page="caEventTable.setPage" @update:page-size="caEventTable.setPageSize"
            />
          </div>
          <p class="ca-note">
            基准深度回撤（&gt;5%）事件共 {{ caEventStat.n }} 次，{{ ca?.strategy_name }}
            有 {{ caEventStat.hedged }} 次逆势录得正收益，回撤独立性 {{ caEventStat.pct }}%。
          </p>
        </template>

        <div class="section-title" style="font-size:14px">七、多宽基一致性</div>
        <div v-if="!caMultiSeries" class="table-container">
          <div class="empty-state"><p>可用宽基不足 2 个，跳过多宽基一致性检验。</p></div>
        </div>
        <template v-else>
          <div class="chart-box">
            <div ref="caMultiEl" class="ca-chart"></div>
          </div>
          <div class="table-container">
            <table class="ca-multi-table">
              <thead><tr><th>基准</th><th>下跌周数</th><th>危机Alpha</th><th>逆势上涨比例</th></tr></thead>
              <tbody>
                <tr v-for="r in caMultiRows" :key="r.基准">
                  <td>{{ r.基准 }}</td>
                  <td>{{ r.下跌周数 }}</td>
                  <td>{{ r.危机Alpha }}</td>
                  <td>{{ r.逆势上涨比例 }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="ca-note">各宽基均在同一时间窗口内统计；深色虚线为主基准的危机Alpha占比。</p>
        </template>

        <div class="section-title" style="font-size:14px">八、月度视角</div>
        <div class="chart-box">
          <div ref="caMonthEl" class="ca-chart"></div>
        </div>
        <div class="table-container">
          <table>
            <thead><tr><th>市场状态</th><th>月数</th><th>基准月均</th><th>策略月均</th><th>正收益比例</th></tr></thead>
            <tbody>
              <tr v-for="r in caMonthRows" :key="r.市场状态">
                <td>{{ r.市场状态 }}</td>
                <td>{{ r.月数 }}</td>
                <td class="text-green">{{ r.基准月均 }}</td>
                <td :class="valueClass(Number(r.策略月均))">{{ r.策略月均 }}</td>
                <td>{{ r.正收益比例 }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="ca-sub">大跌月明细（基准月跌 ≥5%）</div>
        <div v-if="caBigDownRows.length === 0" class="table-container">
          <div class="empty-state"><p>分析区间内无大跌月。</p></div>
        </div>
        <div v-else class="table-container">
          <TableToolbar
            :filters="caBigDownTable.filterSpecs"
            :keyword="{ label: '搜索', placeholder: '月份' }"
            :search-text="caBigDownTable.searchText.value"
            :filter-state="caBigDownTable.filterState.value"
            :displayed-count="caBigDownTable.displayedCount.value"
            :total-count="caBigDownTable.totalCount.value"
            @update:search-text="(v: string) => (caBigDownTable.searchText.value = v)"
            @update:filter-state="(v: any) => (caBigDownTable.filterState.value = v)"
            @reset="caBigDownTable.reset"
          />
          <table class="ca-bigdown-table">
            <thead><tr>
              <th v-for="c in caBigDownTable.columns" :key="c.key"
                  :class="{ sortable: c.sortable }"
                  @click="c.sortable && caBigDownTable.toggleSort(c.key)">
                {{ c.label }}
                <span v-if="caBigDownTable.sortKey.value === c.key">{{ caBigDownTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
              </th>
            </tr></thead>
            <tbody>
              <tr v-for="r in caBigDownTable.pagedRows.value" :key="r.月份">
                <td>{{ r.月份 }}</td>
                <td class="text-green">{{ r.基准 }}</td>
                <td :class="valueClass(Number(r.策略))">{{ r.策略 }}</td>
              </tr>
            </tbody>
          </table>
          <TablePager
            :page="caBigDownTable.page.value" :page-size="caBigDownTable.pageSize.value"
            :total-pages="caBigDownTable.totalPages.value"
            :displayed-count="caBigDownTable.displayedCount.value" :total-count="caBigDownTable.totalCount.value"
            @update:page="caBigDownTable.setPage" @update:page-size="caBigDownTable.setPageSize"
          />
        </div>
        <p class="ca-note">下跌月份共 {{ pct1(ca?.monthly.hedge_ratio) }} 实现危机对冲（月度口径）。</p>

        <div class="section-title" style="font-size:14px">九、动态相关性与年度趋势</div>
        <div v-if="!caCorrRows" class="table-container">
          <div class="empty-state"><p>周收益样本不足 52 周，无法计算滚动相关性。</p></div>
        </div>
        <template v-else>
          <div class="chart-box">
            <div ref="caCorrEl" class="ca-chart"></div>
          </div>
          <p class="ca-note">
            实线为 52 周滚动相关系数；数据开头不足 52 周的部分以灰色虚线（扩展窗口相关）补全。0 轴以下表示两类资产反向、具对冲性。
          </p>
        </template>
        <template v-if="caAnnualRows.length">
          <div class="chart-box">
            <div ref="caAnnualEl" class="ca-chart"></div>
          </div>
          <div class="table-container">
            <TableToolbar
              :filters="caAnnualTable.filterSpecs"
              :keyword="{ label: '搜索', placeholder: '年度' }"
              :search-text="caAnnualTable.searchText.value"
              :filter-state="caAnnualTable.filterState.value"
              :displayed-count="caAnnualTable.displayedCount.value"
              :total-count="caAnnualTable.totalCount.value"
              @update:search-text="(v: string) => (caAnnualTable.searchText.value = v)"
              @update:filter-state="(v: any) => (caAnnualTable.filterState.value = v)"
              @reset="caAnnualTable.reset"
            />
            <table class="ca-annual-table">
              <thead><tr>
                <th v-for="c in caAnnualTable.columns" :key="c.key"
                    :class="{ sortable: c.sortable }"
                    @click="c.sortable && caAnnualTable.toggleSort(c.key)">
                  {{ c.label }}
                  <span v-if="caAnnualTable.sortKey.value === c.key">{{ caAnnualTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
                </th>
              </tr></thead>
              <tbody>
                <tr v-for="r in caAnnualTable.pagedRows.value" :key="r.年度">
                  <td>{{ r.年度 }}</td>
                  <td>{{ r.下跌周 }}</td>
                  <td>{{ r.危机Alpha }}</td>
                  <td :class="valueClass(Number(r.策略收益))">{{ r.策略收益 }}</td>
                  <td :class="valueClass(Number(r.基准收益))">{{ r.基准收益 }}</td>
                </tr>
              </tbody>
            </table>
            <TablePager
              :page="caAnnualTable.page.value" :page-size="caAnnualTable.pageSize.value"
              :total-pages="caAnnualTable.totalPages.value"
              :displayed-count="caAnnualTable.displayedCount.value" :total-count="caAnnualTable.totalCount.value"
              @update:page="caAnnualTable.setPage" @update:page-size="caAnnualTable.setPageSize"
            />
          </div>
          <p v-if="caAnnualRows.some(r => !r.完整)" class="ca-note">
            注：标 * 的年度为数据区间首尾的非完整年度（有效收益周不足 40 周），指标仅供参考。
          </p>
        </template>

        <div class="section-title" style="font-size:14px">十、代价检验（上涨周表现）</div>
        <div class="table-container">
          <table class="ca-cost-table">
            <thead><tr><th>指标</th><th>数值</th><th>解读</th></tr></thead>
            <tbody>
              <tr v-for="r in caCostRows" :key="r.指标">
                <td>{{ r.指标 }}</td>
                <td>{{ r.数值 }}</td>
                <td style="color:var(--ink-soft)">{{ r.解读 }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-title" style="font-size:14px">十一、综合危机保护评分</div>
        <div class="chart-box">
          <div ref="caDimEl" class="ca-chart"></div>
        </div>
        <div class="table-container">
          <table class="ca-dim-table">
            <thead><tr><th>维度</th><th>类型</th><th>权重</th><th>得分</th><th>评级</th><th>贡献</th></tr></thead>
            <tbody>
              <tr v-for="r in caDimRows" :key="r.维度">
                <td>{{ r.维度 }}</td>
                <td>{{ r.类型 }}</td>
                <td>{{ r.权重 }}</td>
                <td>{{ r.得分 }}</td>
                <td :style="{ color: CRISIS_SCORE_COLORS[r.评级] || 'var(--red)', fontWeight: 700 }">{{ r.评级 }}</td>
                <td>{{ r.贡献 }}</td>
              </tr>
              <tr>
                <td style="font-weight:700">综合评分</td>
                <td>—</td>
                <td>100%</td>
                <td>—</td>
                <td :style="{ color: CRISIS_SCORE_COLORS[ca?.score.rating || ''] || 'var(--red)', fontWeight: 700 }">
                  {{ ca?.score.rating }}
                </td>
                <td>{{ num(ca?.score.total_score, 1) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-title" style="font-size:14px">十二、全部下跌周明细（{{ ca?.quadrant.n_down }} 周）</div>
        <div v-if="caDownRows.length === 0" class="table-container">
          <div class="empty-state"><p>分析区间内无基准下跌周。</p></div>
        </div>
        <div v-else class="table-container">
          <TableToolbar
            :filters="caDownTable.filterSpecs"
            :keyword="{ label: '搜索', placeholder: '分类' }"
            :search-text="caDownTable.searchText.value"
            :filter-state="caDownTable.filterState.value"
            :displayed-count="caDownTable.displayedCount.value"
            :total-count="caDownTable.totalCount.value"
            @update:search-text="(v: string) => (caDownTable.searchText.value = v)"
            @update:filter-state="(v: any) => (caDownTable.filterState.value = v)"
            @reset="caDownTable.reset"
          />
          <table class="ca-down-table">
            <thead><tr>
              <th v-for="c in caDownTable.columns" :key="c.key"
                  :class="{ sortable: c.sortable }"
                  @click="c.sortable && caDownTable.toggleSort(c.key)">
                {{ c.label }}
                <span v-if="caDownTable.sortKey.value === c.key">{{ caDownTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
              </th>
            </tr></thead>
            <tbody>
              <tr v-for="r in caDownTable.pagedRows.value" :key="r.日期">
                <td>{{ r.日期 }}</td>
                <td class="text-green">{{ r.基准 }}</td>
                <td :class="valueClass(Number(r.策略))">{{ r.策略 }}</td>
                <td :class="valueClass(Number(r.超额))">{{ r.超额 }}</td>
                <td :style="{ color: r.color, fontWeight: 700 }">{{ r.分类 }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="caDownTable.displayedCount.value === 0" class="empty-state"><p>无匹配下跌周</p></div>
          <TablePager class="dw-pager"
            :page="caDownTable.page.value" :page-size="caDownTable.pageSize.value"
            :total-pages="caDownTable.totalPages.value"
            :displayed-count="caDownTable.displayedCount.value" :total-count="caDownTable.totalCount.value"
            @update:page="caDownTable.setPage" @update:page-size="caDownTable.setPageSize"
          />
        </div>
      </template>
      </template>
    </div>

    <div ref="marketRegimeSectionEl" class="ca-section mr-section">
      <div class="section-title ca-header" @click="toggleMrSection">
        <span>🚀 机遇Alpha · ⚖️ 中性Alpha 专题分析</span>
        <span class="ca-caret" :class="{ open: !mrCollapsed }" @click.stop="toggleMrSection">▶</span>
      </div>

      <template v-if="!mrCollapsed">
      <div v-if="mrStatus === null" class="card" style="padding:12px">
        <p style="color:var(--ink-soft);margin:0 0 8px">本次回测未包含市场状态分析。</p>
        <button class="btn btn-sm btn-primary" :disabled="mrRecomputing" @click="recomputeMr">
          {{ mrRecomputing ? '计算中…' : '重新计算' }}
        </button>
        <span v-if="mrRecomputeMsg" :class="mrRecomputeMsgClass">{{ mrRecomputeMsg }}</span>
      </div>

      <div v-else-if="mrStatus === 'failed' && !mr" class="card" style="padding:12px">
        <p style="color:var(--red);margin:0 0 8px">市场状态分析失败：{{ marketRegime?.error || '未知原因' }}</p>
        <button class="btn btn-sm btn-primary" :disabled="mrRecomputing" @click="recomputeMr">
          {{ mrRecomputing ? '计算中…' : '重新计算' }}
        </button>
        <span v-if="mrRecomputeMsg" :class="mrRecomputeMsgClass">{{ mrRecomputeMsg }}</span>
      </div>

      <div v-else-if="mrStatus === 'insufficient' && !mr" class="card" style="padding:12px">
        <p style="color:var(--ink-soft);margin:0">样本不足：{{ marketRegime?.error || '共同交易日不足 30 天' }}</p>
      </div>

      <template v-else>
        <div class="ca-banner">
          <div class="t">{{ mr?.meta.strategy_name }} · 市场状态×绩效专项分析</div>
          <div class="d">
            机遇Alpha（上涨/反弹捕获）与中性Alpha（震荡磨损）对称评估
          </div>
          <div class="d">
            周频 {{ mr?.meta.n_weeks_labeled }} 个标签收益周 ｜ 主基准：{{ mr?.meta.benchmark_name }}
          </div>
        </div>

        <div class="ca-kpi-grid">
          <div v-for="k in mrKpis" :key="k.label" class="ca-kpi">
            <div class="v" :style="{ color: k.color }">{{ k.value }}</div>
            <div class="l">{{ k.label }}</div>
            <div class="s">{{ k.sub }}</div>
          </div>
        </div>

        <div class="ca-status">
          <span>统计口径：周频状态由均线/突破/反弹规则分段；磨损指标按平仓日归属</span>
          <span v-if="marketRegime?.computed_at">
            计算于 {{ marketRegime?.computed_at?.replace('T', ' ').slice(0, 19) }}
          </span>
          <button class="btn btn-sm" :disabled="mrRecomputing" @click="recomputeMr">
            {{ mrRecomputing ? '计算中…' : '重新计算' }}
          </button>
          <span v-if="mrRecomputeMsg" :class="mrRecomputeMsgClass">{{ mrRecomputeMsg }}</span>
        </div>

        <p v-if="mrStatus !== 'completed'" class="ca-note" style="color:var(--red)">
          本次{{ mrStatus === 'failed' ? '重算失败' : '计算样本不足' }}（{{ marketRegime?.error || '未知原因' }}），
          下方为上次成功结果（计算于 {{ marketRegime?.computed_at?.replace('T', ' ').slice(0, 19) }}）；可稍后重算。
        </p>

        <div class="section-title" style="font-size:14px">一、市场状态×绩效总表</div>
        <div class="chart-box">
          <div ref="mrStateEl" class="ca-chart mr-chart"></div>
        </div>
        <div class="table-container">
          <TableToolbar
            :filters="mrStateTable.filterSpecs"
            :keyword="{ label: '搜索', placeholder: '市场状态' }"
            :search-text="mrStateTable.searchText.value"
            :filter-state="mrStateTable.filterState.value"
            :displayed-count="mrStateTable.displayedCount.value"
            :total-count="mrStateTable.totalCount.value"
            @update:search-text="(v: string) => (mrStateTable.searchText.value = v)"
            @update:filter-state="(v: any) => (mrStateTable.filterState.value = v)"
            @reset="mrStateTable.reset"
          />
          <table>
            <thead>
              <tr>
                <th v-for="c in mrStateTable.columns" :key="c.key"
                    :class="{ sortable: c.sortable }"
                    @click="c.sortable && mrStateTable.toggleSort(c.key)">
                  {{ c.label }}
                  <span v-if="mrStateTable.sortKey.value === c.key">{{ mrStateTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in mrStateTable.pagedRows.value" :key="r.key">
                <td :style="{ color: MR_STATE_COLORS[r.key], fontWeight: 700 }">{{ r.label }}</td>
                <td>{{ r.weeks }}</td>
                <td>{{ r.ratio }}</td>
                <td :class="valueClass(r.strategyRaw)">{{ r.strategy }}</td>
                <td>{{ r.benchmark }}</td>
                <td :class="valueClass(r.excessRaw)">{{ r.excess }}</td>
                <td>{{ r.win }}</td>
                <td>{{ r.dd }}</td>
                <td>{{ r.turnover }}</td>
                <td>{{ r.cost }}</td>
              </tr>
            </tbody>
          </table>
          <TablePager
            :page="mrStateTable.page.value" :page-size="mrStateTable.pageSize.value"
            :total-pages="mrStateTable.totalPages.value"
            :displayed-count="mrStateTable.displayedCount.value" :total-count="mrStateTable.totalCount.value"
            @update:page="mrStateTable.setPage" @update:page-size="mrStateTable.setPageSize"
          />
        </div>

        <div class="section-title" style="font-size:14px">二、机遇Alpha（上涨捕获）</div>
        <div class="ca-sub">大涨周检验</div>
        <div class="table-container">
          <TableToolbar
            :filters="mrBigUpTable.filterSpecs"
            :keyword="{ label: '搜索', placeholder: '条件' }"
            :search-text="mrBigUpTable.searchText.value"
            :filter-state="mrBigUpTable.filterState.value"
            :displayed-count="mrBigUpTable.displayedCount.value"
            :total-count="mrBigUpTable.totalCount.value"
            @update:search-text="(v: string) => (mrBigUpTable.searchText.value = v)"
            @update:filter-state="(v: any) => (mrBigUpTable.filterState.value = v)"
            @reset="mrBigUpTable.reset"
          />
          <table>
            <thead><tr>
              <th v-for="c in mrBigUpTable.columns" :key="c.key"
                  :class="{ sortable: c.sortable }"
                  @click="c.sortable && mrBigUpTable.toggleSort(c.key)">
                {{ c.label }}
                <span v-if="mrBigUpTable.sortKey.value === c.key">{{ mrBigUpTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
              </th>
            </tr></thead>
            <tbody>
              <tr v-for="r in mrBigUpTable.pagedRows.value" :key="r.threshold">
                <td>{{ r.threshold }}</td>
                <td>{{ r.n }}</td>
                <td :class="valueClass(r.strategyRaw)">{{ r.strategy }}</td>
                <td>{{ r.benchmark }}</td>
                <td>{{ r.win }}</td>
              </tr>
            </tbody>
          </table>
          <TablePager
            :page="mrBigUpTable.page.value" :page-size="mrBigUpTable.pageSize.value"
            :total-pages="mrBigUpTable.totalPages.value"
            :displayed-count="mrBigUpTable.displayedCount.value" :total-count="mrBigUpTable.totalCount.value"
            @update:page="mrBigUpTable.setPage" @update:page-size="mrBigUpTable.setPageSize"
          />
        </div>
        <div class="ca-sub">上涨周四档分类</div>
        <div class="table-container">
          <table>
            <thead><tr><th>分类</th><th>周数</th><th>平均周收益</th></tr></thead>
            <tbody>
              <tr v-for="r in mrOppCatRows" :key="r.name">
                <td>{{ r.name }}</td>
                <td>{{ r.count }}</td>
                <td :class="valueClass(r.avgRaw)">{{ r.avg }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="ca-note">
          上涨周中 <strong>{{ pct1(mr?.opportunity.miss_ratio) }}</strong> 为「踏空」（基准上涨而策略未涨）；
          上涨捕获率
          <strong>{{ mr?.opportunity.up_capture == null ? '—' : pct1(mr?.opportunity.up_capture) }}</strong>。
        </p>

        <div class="section-title" style="font-size:14px">三、反弹弹性（下跌后反弹段）</div>
        <div v-if="mrReboundRows.length === 0" class="table-container">
          <div class="empty-state"><p>分析区间内无下跌反弹段。</p></div>
        </div>
        <template v-else>
          <div class="chart-box">
            <div ref="mrReboundEl" class="ca-chart"></div>
          </div>
          <div class="table-container">
            <TableToolbar
              :filters="mrReboundTable.filterSpecs"
              :keyword="{ label: '搜索', placeholder: '收复情况' }"
              :search-text="mrReboundTable.searchText.value"
              :filter-state="mrReboundTable.filterState.value"
              :displayed-count="mrReboundTable.displayedCount.value"
              :total-count="mrReboundTable.totalCount.value"
              @update:search-text="(v: string) => (mrReboundTable.searchText.value = v)"
              @update:filter-state="(v: any) => (mrReboundTable.filterState.value = v)"
              @reset="mrReboundTable.reset"
            />
            <table>
              <thead>
                <tr>
                  <th v-for="c in mrReboundTable.columns" :key="c.key"
                      :class="{ sortable: c.sortable }"
                      @click="c.sortable && mrReboundTable.toggleSort(c.key)">
                    {{ c.label }}
                    <span v-if="mrReboundTable.sortKey.value === c.key">{{ mrReboundTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in mrReboundTable.pagedRows.value" :key="r.start">
                  <td>{{ r.start }}</td>
                  <td>{{ r.trough }}</td>
                  <td>{{ r.end }}</td>
                  <td>{{ r.weeks }}</td>
                  <td>{{ r.bRebound }}</td>
                  <td :class="valueClass(r.sReboundRaw)">{{ r.sRebound }}</td>
                  <td>{{ r.elasticity }}</td>
                  <td>{{ r.bRecover }}</td>
                  <td>{{ r.sRecover }}</td>
                </tr>
              </tbody>
            </table>
            <div v-if="mrReboundTable.displayedCount.value === 0" class="empty-state"><p>无匹配反弹段</p></div>
            <TablePager
              :page="mrReboundTable.page.value" :page-size="mrReboundTable.pageSize.value"
              :total-pages="mrReboundTable.totalPages.value"
              :displayed-count="mrReboundTable.displayedCount.value" :total-count="mrReboundTable.totalCount.value"
              @update:page="mrReboundTable.setPage" @update:page-size="mrReboundTable.setPageSize"
            />
          </div>
          <p class="ca-note">
            反弹平均弹性
            <strong>{{ mr?.rebound.avg_elasticity == null ? '—' : num(mr?.rebound.avg_elasticity, 2) + 'x' }}</strong>
            （&gt;1 表示反弹段涨幅快于基准）。
          </p>
        </template>

        <div class="section-title" style="font-size:14px">四、中性Alpha（震荡磨损）</div>
        <div class="table-container">
          <TableToolbar
            :filters="mrNeutralTable.filterSpecs"
            :keyword="{ label: '搜索', placeholder: '指标名' }"
            :search-text="mrNeutralTable.searchText.value"
            :filter-state="mrNeutralTable.filterState.value"
            :displayed-count="mrNeutralTable.displayedCount.value"
            :total-count="mrNeutralTable.totalCount.value"
            @update:search-text="(v: string) => (mrNeutralTable.searchText.value = v)"
            @update:filter-state="(v: any) => (mrNeutralTable.filterState.value = v)"
            @reset="mrNeutralTable.reset"
          />
          <table>
            <thead><tr>
              <th v-for="c in mrNeutralTable.columns" :key="c.key"
                  :class="{ sortable: c.sortable }"
                  @click="c.sortable && mrNeutralTable.toggleSort(c.key)">
                {{ c.label }}
                <span v-if="mrNeutralTable.sortKey.value === c.key">{{ mrNeutralTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
              </th>
            </tr></thead>
            <tbody>
              <tr v-for="r in mrNeutralTable.pagedRows.value" :key="r.k">
                <td>{{ r.k }}</td>
                <td :class="valueClass(r.raw)">{{ r.v }}</td>
              </tr>
            </tbody>
          </table>
          <TablePager
            :page="mrNeutralTable.page.value" :page-size="mrNeutralTable.pageSize.value"
            :total-pages="mrNeutralTable.totalPages.value"
            :displayed-count="mrNeutralTable.displayedCount.value" :total-count="mrNeutralTable.totalCount.value"
            @update:page="mrNeutralTable.setPage" @update:page-size="mrNeutralTable.setPageSize"
          />
        </div>
        <p class="ca-note">
          磨损指标按交易日归属平仓日；假突破磨损 = 5 个交易日内同票平仓且毛 PnL ≤ 0（FIFO 配对）。
        </p>

        <div class="section-title" style="font-size:14px">五、风格×绩效矩阵（结构性行情）</div>
        <div v-if="stStyleWindowText" class="ca-note">{{ stStyleWindowText }}</div>
        <div v-if="stSkipped.length" class="ca-note">
          以下宽基指数不可得，已跳过：{{ stSkipped.join('、') }}
        </div>
        <div class="table-container">
          <table>
            <thead>
              <tr>
                <th>主导风格</th><th>周数</th><th>占比</th><th>策略累计</th><th>领涨指数累计</th>
                <th>超额</th><th>胜率</th><th>态内最大回撤</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in stMatrixRows" :key="r.label">
                <td :style="{ color: STYLE_COLORS[r.label], fontWeight: 700 }">{{ r.label }}</td>
                <td>{{ r.weeks }}</td>
                <td>{{ r.ratio }}</td>
                <td :class="valueClass(r.strategyRaw)">{{ r.strategy }}</td>
                <td>{{ r.leader }}</td>
                <td :class="valueClass(r.excessRaw)">{{ r.excess }}</td>
                <td>{{ r.win }}</td>
                <td>{{ r.dd }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <!-- FR-13 双窗口说明（Minor-2）：老记录无 fast_window 键 → 不渲染 -->
        <div v-if="stAgreeText" class="ca-note">{{ stAgreeText }}</div>

        <div class="section-title" style="font-size:14px">六、市场分化度（宽基截面标准差）</div>
        <div v-if="stDispWindowText" class="ca-note">{{ stDispWindowText }}</div>
        <div class="chart-box">
          <div ref="stDispEl" class="ca-chart"></div>
        </div>
        <div class="table-container">
          <table>
            <thead><tr><th>分化度档位</th><th>周数</th><th>策略平均超额</th><th>超额胜率</th></tr></thead>
            <tbody>
              <tr v-for="r in stDispBuckets" :key="r.key">
                <td>{{ r.label }}</td>
                <td>{{ r.count }}</td>
                <td :class="valueClass(r.meanRaw)">{{ r.mean }}</td>
                <td>{{ r.win }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="ca-note">
          高分化（结构性行情）下策略超额是否更显著，可验证策略的结构性捕获能力。
        </p>

        <div class="section-title" style="font-size:14px">七、隐含风格暴露（滚动相关热力图）</div>
        <div v-if="!stCorrData" class="table-container">
          <div class="empty-state"><p>宽基样本不足，无法计算风格暴露；老记录（早期计算）可点上方「重新计算」补齐。</p></div>
        </div>
        <template v-else>
          <div v-if="stCorrWindowText" class="ca-note">{{ stCorrWindowText }}</div>
          <div class="chart-box">
            <div ref="stCorrEl" class="ca-chart" style="min-height:320px"></div>
          </div>
          <div class="table-container">
            <table>
              <thead><tr><th>宽基</th><th>最新相关</th><th>最新 Beta</th></tr></thead>
              <tbody>
                <tr v-for="(name, i) in stCorrData.names" :key="stCorrData.codes[i]">
                  <td>{{ name }}</td>
                  <td :class="valueClass(lastVal(stCorrData.corr[stCorrData.codes[i]]))">
                    {{ fmtCorr(lastVal(stCorrData.corr[stCorrData.codes[i]])) }}
                  </td>
                  <td>{{ num(lastVal(stCorrData.beta[stCorrData.codes[i]]), 2) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="ca-note">
            滚动窗口 {{ stCorrData ? mr?.exposure.window : 52 }} 周；Beta 为普通 OLS（v1 不约束非负权重）。
          </p>
        </template>

        <div class="section-title" style="font-size:13px">七-B、巨潮四象限·纯风格暴露（规模×成长/价值）</div>
        <div v-if="!stQuadData" class="table-container">
          <div class="empty-state"><p>该记录暂无四象限暴露数据：老记录需重算，或四象限指数样本不足。</p></div>
        </div>
        <template v-else>
          <div v-if="stQuadWindowText" class="ca-note">{{ stQuadWindowText }}</div>
          <div class="chart-box">
            <div ref="stQuadEl" class="ca-chart" style="min-height:280px"></div>
          </div>
          <div class="table-container">
            <table>
              <thead><tr><th>风格指数</th><th>最新相关</th><th>最新 Beta</th></tr></thead>
              <tbody>
                <tr v-for="(name, i) in stQuadData.names" :key="stQuadData.codes[i]">
                  <td>{{ name }}</td>
                  <td :class="valueClass(lastVal(stQuadData.corr[stQuadData.codes[i]]))">
                    {{ fmtCorr(lastVal(stQuadData.corr[stQuadData.codes[i]])) }}
                  </td>
                  <td>{{ num(lastVal(stQuadData.beta[stQuadData.codes[i]]), 2) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="stQuadData.skipped.length" class="ca-note">
            以下四象限指数不可得，已跳过：{{ stQuadData.skipped.join('、') }}
          </p>
          <p class="ca-note">
            巨潮四象限指数（399372~399377）将规模与成长/价值两维拆开，较宽基更纯粹地刻画策略的风格跟踪。
          </p>
        </template>

        <div class="section-title" style="font-size:14px">八、行业归因（{{ iaBlock?.taxonomy || '通达信二级行业' }}）</div>
        <template v-if="iaBlock?.status === 'needs_rerun'">
          <div class="table-container">
            <div class="empty-state"><p>🏭 {{ iaBlock.reason || '该记录回测时未保存持仓明细，重新回测后可用' }}</p></div>
          </div>
        </template>
        <template v-else-if="iaBlock?.status === 'failed'">
          <div class="table-container">
            <div class="empty-state"><p>行业归因不可用：{{ iaBlock.error }}</p></div>
          </div>
        </template>
        <template v-else-if="iaOk">
          <div class="ca-hit-row">
            <div v-for="c in iaHitCards" :key="c.label" class="ca-kpi">
              <div class="ca-kpi-label">{{ c.label }}</div>
              <div class="ca-kpi-value">{{ c.rate }}</div>
              <div class="ca-kpi-sub">{{ c.hits }}/{{ c.periods }} 期命中（Top3）</div>
            </div>
          </div>
          <div class="chart-box">
            <div ref="iaExpEl" class="ca-chart"></div>
          </div>
          <p v-if="iaBlock?.unmapped_codes && iaBlock.unmapped_codes.length" class="ca-note">
            以下个股未匹配到行业，计入「未分类」：{{ iaBlock.unmapped_codes.join('、') }}
          </p>
          <div class="section-title" style="font-size:13px">行业收益贡献分解（期初权重 × 行业日收益）</div>
          <div v-if="!iaBlock?.contribution?.available" class="table-container">
            <div class="empty-state"><p>行业指数不可得，仅展示暴露与命中率。</p></div>
          </div>
          <div v-else class="table-container">
            <TableToolbar
              :filters="iaContribTable.filterSpecs"
              :keyword="{ label: '搜索', placeholder: '行业名' }"
              :search-text="iaContribTable.searchText.value"
              :filter-state="iaContribTable.filterState.value"
              :displayed-count="iaContribTable.displayedCount.value"
              :total-count="iaContribTable.totalCount.value"
              @update:search-text="(v: string) => (iaContribTable.searchText.value = v)"
              @update:filter-state="(v: any) => (iaContribTable.filterState.value = v)"
              @reset="iaContribTable.reset"
            />
            <table>
              <thead><tr>
                <th v-for="c in iaContribTable.columns" :key="c.key"
                    :class="{ sortable: c.sortable }"
                    @click="c.sortable && iaContribTable.toggleSort(c.key)">
                  {{ c.label }}
                  <span v-if="iaContribTable.sortKey.value === c.key">{{ iaContribTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
                </th>
              </tr></thead>
              <tbody>
                <tr v-for="r in iaContribTable.pagedRows.value" :key="r.name">
                  <td>{{ r.name }}</td>
                  <td>{{ r.avg }}</td>
                  <td>{{ r.index }}</td>
                  <td :class="valueClass(r.contribRaw)">{{ r.contrib }}</td>
                </tr>
              </tbody>
            </table>
            <TablePager
              :page="iaContribTable.page.value" :page-size="iaContribTable.pageSize.value"
              :total-pages="iaContribTable.totalPages.value"
              :displayed-count="iaContribTable.displayedCount.value" :total-count="iaContribTable.totalCount.value"
              @update:page="iaContribTable.setPage" @update:page-size="iaContribTable.setPageSize"
            />
          </div>
          <p class="ca-note">
            贡献为行业配置项（Σ 期初行业权重 × 行业日收益），不含行业内个股选择 alpha；合计与策略总收益之差为选股/交易/现金贡献。
          </p>
        </template>

        <div class="section-title" style="font-size:14px">九、稳健性体检 🔬（只读快照计算，不重跑回测）</div>
        <template v-if="!rbOk">
          <div class="table-container">
            <div class="empty-state"><p>{{ rbBlock?.status === 'insufficient' ? rbBlock.error : (rbBlock?.error || '稳健性分析不可用') }}</p></div>
          </div>
        </template>
        <template v-else>
          <!-- 紧凑摘要行（替代原 3 张 KPI 卡，省纵向空间） -->
          <p class="ca-note" style="margin:0 0 8px">
            分析样本 <b>{{ rbBlock?.n_days }}</b> 个交易日（{{ rbBlock?.start_date }} ~ {{ rbBlock?.end_date }}）｜
            最长亏损窗口 <b>{{ rbBlock?.longest_loss_window?.days ?? 0 }} 天</b>（{{ rbLossText }}）｜
            窗口最深回撤 <b class="text-green">{{ pct1(rbBlock?.longest_loss_window?.drawdown) }}</b>
          </p>

          <div class="rb-grid">
            <div>
              <div class="section-title" style="font-size:13px">逐半年指标矩阵</div>
              <div class="table-container">
                <table>
                  <thead><tr><th>区间</th><th>策略收益</th><th>基准收益</th><th>超额</th><th>最大回撤</th><th>夏普</th></tr></thead>
                  <tbody>
                    <tr v-for="r in rbHalfRows" :key="r.period">
                      <td>{{ r.period }}</td>
                      <td :class="valueClass(r.strategy_return)">{{ pctSigned(r.strategy_return) }}</td>
                      <td :class="valueClass(r.benchmark_return)">{{ pctSigned(r.benchmark_return) }}</td>
                      <td :class="valueClass(r.excess_return)">{{ pctSigned(r.excess_return) }}</td>
                      <td class="text-green">{{ pct1(r.max_drawdown) }}</td>
                      <td>{{ num(r.sharpe, 2) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <div>
              <div class="section-title" style="font-size:13px">滚动 26/52 周收益与夏普分布</div>
              <div class="table-container">
                <table>
                  <thead><tr><th>窗口</th><th>样本数</th><th>收益中位</th><th>最差</th><th>最好</th><th>负收益占比</th><th>夏普中位</th><th>夏普最差</th><th>夏普为负占比</th></tr></thead>
                  <tbody>
                    <tr v-for="w in rbWindows" :key="w.window">
                      <td>{{ w.window }} 周</td>
                      <td>{{ w.n_samples }}</td>
                      <template v-if="w.n_samples > 0">
                        <td :class="valueClass(w.returns.median)">{{ rbDistCells(w.returns).median }}</td>
                        <td class="text-green">{{ rbDistCells(w.returns).min }}</td>
                        <td class="text-red">{{ rbDistCells(w.returns).max }}</td>
                        <td>{{ rbDistCells(w.returns).neg }}</td>
                        <td>{{ num(w.sharpe.median, 2) }}</td>
                        <td :class="valueClass(w.sharpe.min)">{{ num(w.sharpe.min, 2) }}</td>
                        <td>{{ pct1(w.sharpe.negative_ratio) }}</td>
                      </template>
                      <template v-else>
                        <td colspan="7" class="empty-state" style="border:none">周频样本不足 {{ w.window }} 周，无法计算</td>
                      </template>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div class="chart-box">
                <div ref="rbHistEl" class="ca-chart"></div>
              </div>
            </div>
          </div>

          <div class="section-title" style="font-size:13px">基准替换敏感性（FR-1 相对指标逐基独立计算）</div>
          <div class="table-container">
            <TableToolbar
              :filters="rbSensTable.filterSpecs"
              :keyword="{ label: '搜索', placeholder: '基准名' }"
              :search-text="rbSensTable.searchText.value"
              :filter-state="rbSensTable.filterState.value"
              :displayed-count="rbSensTable.displayedCount.value"
              :total-count="rbSensTable.totalCount.value"
              @update:search-text="(v: string) => (rbSensTable.searchText.value = v)"
              @update:filter-state="(v: any) => (rbSensTable.filterState.value = v)"
              @reset="rbSensTable.reset"
            />
            <table>
              <thead><tr>
                <th v-for="c in rbSensTable.columns" :key="c.key"
                    :class="{ sortable: c.sortable }"
                    @click="c.sortable && rbSensTable.toggleSort(c.key)">
                  {{ c.label }}
                  <span v-if="rbSensTable.sortKey.value === c.key">{{ rbSensTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
                </th>
              </tr></thead>
              <tbody>
                <tr v-for="r in rbSensTable.pagedRows.value" :key="r.code">
                  <td>{{ r.name }}<span v-if="r.is_primary" class="text-orange">（主）</span></td>
                  <template v-if="r.available">
                    <td>{{ num(r.beta, 2) }}</td>
                    <td :class="valueClass(r.jensen_alpha)">{{ pctSigned(r.jensen_alpha) }}</td>
                    <td :class="valueClass(r.excess_annual_return)">{{ pctSigned(r.excess_annual_return) }}</td>
                    <td>{{ pct1(r.tracking_error) }}</td>
                    <td :class="valueClass(r.information_ratio)">{{ num(r.information_ratio, 2) }}</td>
                    <td>{{ pct1(r.up_capture_ratio) }}</td>
                    <td>{{ pct1(r.down_capture_ratio) }}</td>
                    <td class="text-green">{{ pct1(r.excess_max_drawdown) }}</td>
                  </template>
                  <template v-else>
                    <td colspan="8" class="empty-state" style="border:none">对齐交易日不足（{{ r.n_days }} 日），无法计算</td>
                  </template>
                </tr>
              </tbody>
            </table>
            <TablePager
              :page="rbSensTable.page.value" :page-size="rbSensTable.pageSize.value"
              :total-pages="rbSensTable.totalPages.value"
              :displayed-count="rbSensTable.displayedCount.value" :total-count="rbSensTable.totalCount.value"
              @update:page="rbSensTable.setPage" @update:page-size="rbSensTable.setPageSize"
            />
          </div>
          <p class="ca-note">
            全部统计仅基于本回测每日净值快照与基准日线：滚动收益按周末净值几何累乘，夏普按周收益年化（×√52）；相对指标口径同评估页 FR-1（日频、对齐日收益 ≥ 20）。
          </p>
        </template>
      </template>
      </template>
    </div>

    <!-- 稳健性检验（年度/3年滚动/集中度/样本内外对比） -->
    <div ref="robustnessSectionEl" class="ca-section rb-section">
      <div class="section-title ca-header" @click="toggleRbSection">
        <span>🔬 稳健性检验</span>
        <span class="ca-caret" :class="{ open: !rbCollapsed }" @click.stop="toggleRbSection">▶</span>
      </div>

      <template v-if="!rbCollapsed">
      <div v-if="rbStatus === null" class="card" style="padding:12px">
        <p style="color:var(--ink-soft);margin:0 0 8px">本次回测尚未计算稳健性检验（年度/3年滚动/个股集中度/样本内外对比）。</p>
        <button class="btn btn-sm btn-primary" :disabled="rbRecomputing" @click="recomputeRb">
          {{ rbRecomputing ? '计算中…' : '重新计算' }}
        </button>
        <span v-if="rbRecomputeMsg" :class="rbRecomputeMsgClass">{{ rbRecomputeMsg }}</span>
      </div>

      <div v-else-if="rbStatus === 'failed'" class="card" style="padding:12px">
        <p style="color:var(--red);margin:0 0 8px">稳健性检验失败：{{ robustness?.error || '未知原因' }}</p>
        <button class="btn btn-sm btn-primary" :disabled="rbRecomputing" @click="recomputeRb">
          {{ rbRecomputing ? '计算中…' : '重新计算' }}
        </button>
        <span v-if="rbRecomputeMsg" :class="rbRecomputeMsgClass">{{ rbRecomputeMsg }}</span>
      </div>

      <template v-else-if="rbData">
        <div class="ca-banner">
          <div class="t">回测稳健性检验</div>
          <div class="d">
            总收益 {{ pct(rbData.total_return) }} ｜ 基准 {{ pct(rbData.benchmark_return) }} ｜ 正收益年 {{ rbData.years_positive }}
          </div>
          <div class="ca-status">
            <span>口径：纯后处理（读已落库净值/成交），与复权模式无关</span>
            <span v-if="robustness?.computed_at">
              计算于 {{ robustness?.computed_at?.replace('T', ' ').slice(0, 19) }}
            </span>
            <button class="btn btn-sm" :disabled="rbRecomputing" @click="recomputeRb">
              {{ rbRecomputing ? '计算中…' : '重新计算' }}
            </button>
            <button class="btn btn-sm" @click="openCompare">换池对比复跑</button>
            <span v-if="rbRecomputeMsg" :class="rbRecomputeMsgClass">{{ rbRecomputeMsg }}</span>
          </div>
        </div>

        <div class="section-title" style="font-size:14px">一、年度收益与年内最大回撤</div>
        <div class="table-container">
          <table>
            <thead><tr><th>年度</th><th>收益</th><th>年内最大回撤</th></tr></thead>
            <tbody>
              <tr v-for="a in rbData.annual" :key="a.year">
                <td>{{ a.year }}</td>
                <td :class="valueClass(a.return)">{{ pct(a.return) }}</td>
                <td class="text-green">{{ pct(a.max_drawdown) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-title" style="font-size:14px">二、3年滚动窗口（CAGR / 窗口内最大回撤）</div>
        <div v-if="rbData.rolling_3y.length === 0" class="table-container">
          <div class="empty-state"><p>区间不足 3 年，无滚动窗口。</p></div>
        </div>
        <div v-else class="table-container">
          <table>
            <thead><tr><th>窗口</th><th>CAGR</th><th>窗口内最大回撤</th></tr></thead>
            <tbody>
              <tr v-for="w in rbData.rolling_3y" :key="w.start">
                <td>{{ w.start_date || w.start }} → {{ w.end_date || w.end }}</td>
                <td :class="valueClass(w.cagr)">{{ pct(w.cagr) }}</td>
                <td class="text-green">{{ pct(w.max_drawdown) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-title" style="font-size:14px">三、盈利贡献分布（已实现 / 未实现 / 单笔）</div>
        <div class="ca-status" style="margin-bottom:6px">
          已实现净利 {{ fmtMoney(rbData.concentration.total_realized_pnl) }}
          <template v-if="rbData.concentration.gross_profit != null">
            （毛利 {{ fmtMoney(rbData.concentration.gross_profit) }} − 毛亏 {{ fmtMoney(rbData.concentration.gross_loss) }}）
          </template>
          <template v-if="rbData.concentration.unrealized">
            ｜ 未实现 <span :class="valueClass(rbData.concentration.unrealized.total_pnl)">{{ fmtMoney(rbData.concentration.unrealized.total_pnl) }}</span>
          </template>
          ｜ 盈利个股 {{ rbData.concentration.profitable_stocks }} / {{ rbData.concentration.total_stocks }}
          <template v-if="rbData.concentration.top20_share_gross != null">
            ｜ 前20只占毛利 {{ pct(rbData.concentration.top20_share_gross) }} ／ 占净利 {{ pct(rbData.concentration.top20_share) }}
          </template>
          <template v-else>｜ 前20只占总净利 {{ pct(rbData.concentration.top20_share) }}</template>
        </div>
        <div class="table-container">
          <table>
            <thead><tr><th>#</th><th>代码</th><th>已实现净 P&amp;L</th><th>占毛利</th><th>占净利</th></tr></thead>
            <tbody>
              <tr v-for="(t, i) in rbData.concentration.top" :key="t.code">
                <td>{{ i + 1 }}</td>
                <td>{{ t.code }}</td>
                <td :class="valueClass(t.pnl)">{{ fmtMoney(t.pnl) }}</td>
                <td>{{ pct(t.share_gross ?? t.share) }}</td>
                <td>{{ pct(t.share_net ?? t.share) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <template v-if="rbData.concentration.unrealized?.rows?.length">
          <div class="ca-status" style="margin:8px 0 6px">
            期末未平仓（未实现盈亏单列，不计入已实现净利）：{{ rbData.concentration.unrealized.rows.length }} 只
            ｜ 成本 {{ fmtMoney(rbData.concentration.unrealized.cost) }}
            ｜ 市值 {{ fmtMoney(rbData.concentration.unrealized.market_value) }}
          </div>
          <div class="table-container">
            <table>
              <thead><tr><th>代码</th><th>持股数</th><th>成本</th><th>市值</th><th>浮动盈亏</th><th>占已实现净利</th></tr></thead>
              <tbody>
                <tr v-for="u in rbData.concentration.unrealized.rows" :key="u.code">
                  <td>{{ u.code }}</td>
                  <td>{{ fmtQty(u.quantity) }}</td>
                  <td>{{ fmtMoney(u.cost) }}</td>
                  <td>{{ fmtMoney(u.market_value) }}</td>
                  <td :class="valueClass(u.pnl)">{{ fmtMoney(u.pnl) }}</td>
                  <td>{{ pct(u.share_net) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>

        <template v-if="rbData.concentration.lots">
          <div class="section-title" style="font-size:14px">单笔贡献分布（FIFO 平仓批次）</div>
          <div class="ca-status" style="margin-bottom:6px">
            平仓批次 {{ rbData.concentration.lots.count }} 笔（盈利 {{ rbData.concentration.lots.winners }} 笔）
            <template v-if="rbData.concentration.lots.hhi != null">
              ｜ 盈利集中度 HHI {{ rbData.concentration.lots.hhi }}
              ｜ 等效盈利贡献批次 ≈ {{ rbData.concentration.lots.effective_sources }} 笔
            </template>
          </div>
          <div class="table-container">
            <table>
              <thead><tr><th>累计笔数</th><th>占批次</th><th>累计盈利</th><th>占毛利</th><th>占净利</th></tr></thead>
              <tbody>
                <tr v-for="k in rbData.concentration.lots.cumulative" :key="k.n">
                  <td>前 {{ k.n }} 笔</td>
                  <td>{{ pct(k.pct_of_lots) }}</td>
                  <td>{{ fmtMoney(k.pnl) }}</td>
                  <td>{{ pct(k.share_gross) }}</td>
                  <td>{{ pct(k.share_net) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="table-container" style="margin-top:8px">
            <table>
              <thead><tr><th>#</th><th>代码</th><th>买入 → 卖出</th><th>股数</th><th>盈亏</th><th>占毛利</th><th>占净利</th></tr></thead>
              <tbody>
                <tr v-for="l in rbData.concentration.lots.top" :key="`${l.rank}-${l.code}-${l.sell_date}`">
                  <td>{{ l.rank }}</td>
                  <td>{{ l.code }}</td>
                  <td>{{ (l.buy_date || '').slice(0, 10) }} → {{ (l.sell_date || '').slice(0, 10) }}</td>
                  <td>{{ fmtQty(l.quantity) }}</td>
                  <td :class="valueClass(l.pnl)">{{ fmtMoney(l.pnl) }}</td>
                  <td>{{ pct(l.share_gross) }}</td>
                  <td>{{ pct(l.share_net) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>

        <div class="section-title" style="font-size:14px">四、样本内 / 样本外对比（默认 75/25 自动切分）</div>
        <template v-if="rbData.oos">
          <div class="ca-status" style="margin-bottom:6px">断点年份：{{ rbData.oos.split_year }}（{{ rbData.oos.in_sample.end.slice(0,4) }} 及以前为样本内）</div>
          <div class="table-container">
            <table>
              <thead><tr><th>区间</th><th>累计收益</th><th>年化</th><th>最大回撤</th><th>基准</th></tr></thead>
              <tbody>
                <tr>
                  <td>样本内（{{ rbData.oos.in_sample.start.slice(0,4) }} ~ {{ rbData.oos.in_sample.end.slice(0,4) }}）</td>
                  <td :class="valueClass(rbData.oos.in_sample.return)">{{ pct(rbData.oos.in_sample.return) }}</td>
                  <td :class="valueClass(rbData.oos.in_sample.cagr)">{{ pct(rbData.oos.in_sample.cagr) }}</td>
                  <td :class="valueClass(rbData.oos.in_sample.max_drawdown)">{{ pct(rbData.oos.in_sample.max_drawdown) }}</td>
                  <td>{{ pct(rbData.oos.in_sample.benchmark_return) }}</td>
                </tr>
                <tr>
                  <td>样本外（{{ rbData.oos.out_of_sample.start.slice(0,4) }} ~ {{ rbData.oos.out_of_sample.end.slice(0,4) }}）</td>
                  <td :class="valueClass(rbData.oos.out_of_sample.return)">{{ pct(rbData.oos.out_of_sample.return) }}</td>
                  <td :class="valueClass(rbData.oos.out_of_sample.cagr)">{{ pct(rbData.oos.out_of_sample.cagr) }}</td>
                  <td :class="valueClass(rbData.oos.out_of_sample.max_drawdown)">{{ pct(rbData.oos.out_of_sample.max_drawdown) }}</td>
                  <td>{{ pct(rbData.oos.out_of_sample.benchmark_return) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="ca-note">
            样本外年化低于样本内仅作阈值化比较；低于配置门槛可触发采纳结论，但不表示统计显著，也不直接证明 Alpha 衰减。
          </p>
          <p v-if="rbData.oos.out_of_sample.benchmark_return == null" class="ca-note" style="color:var(--gold)">
            基准未覆盖 OOS 段首和段末的共同交易日，相对表现及采纳门槛未评估。
          </p>
          <p class="ca-note" style="color:var(--gold)">
            {{ rbData.oos.caveat || 'OOS 仅防时段崩塌，不防全样本调参' }}
          </p>
        </template>
        <div v-else class="table-container">
          <div class="empty-state"><p>区间不足 2 年，无法切分样本内/样本外。</p></div>
        </div>
      </template>
      </template>
    </div>

    <!-- K5 成本与单笔仓位（详情接口现算：显性成本 / 相对收盘偏离 / 单笔仓位集中度） -->
    <div class="ca-section" v-if="costCapacity">
      <div class="section-title ca-header"><span>成本与单笔仓位</span></div>
      <div class="metric-grid">
        <div class="metric-card metric-card--wide">
          <div class="metric-head">
            <span class="metric-kicker">成本规模</span>
            <span class="metric-big">{{ fmtMoney(costCapacity.explicit.total_cost) }}</span>
            <span class="metric-sub">交易成本合计 · 佣金+印花税+过户费</span>
          </div>
          <div class="metric-mix-bar">
            <i v-for="s in costMix" :key="s.key" :class="s.key" :style="{ width: s.width + '%' }"></i>
          </div>
          <div class="metric-legend">
            <span v-for="s in costMix" :key="s.key"><i :class="s.key"></i>{{ s.label }} <b>{{ fmtMoney(s.value) }}</b></span>
          </div>
          <div class="metric-mini-row">
            <div><span>成交额（双边）</span><b>{{ fmtMoney(costCapacity.explicit.turnover) }}</b></div>
            <div><span>日均总资产（平均权益）</span><b>{{ fmtMoney(costCapacity.explicit.avg_equity) }}</b></div>
            <div><span>成本 / 日均总资产</span><b>{{ pct(costCapacity.explicit.cost_to_avg_equity) }}</b></div>
          </div>
        </div>

        <div class="metric-card metric-card--narrow">
          <span class="metric-kicker">成本效率</span>
          <div class="metric-donut-wrap">
            <svg class="metric-donut" viewBox="0 0 120 120" role="img" aria-label="成本拖累占比">
              <circle class="track" cx="60" cy="60" r="52" />
              <circle class="value" :class="'metric-stroke--' + dragView.tone" cx="60" cy="60" r="52"
                      :stroke-dasharray="DONUT_C" :stroke-dashoffset="dragView.offset" />
            </svg>
            <div class="metric-donut-center">
              <b>{{ pct(costCapacity.explicit.cost_drag_ratio) }}</b>
              <span>成本拖累占比</span>
            </div>
          </div>
          <p class="metric-note">成本 / 毛利（净收益 = 期末总资产 − 初始本金 + 累计出金；毛利 = 净收益 + 成本）</p>
          <p v-if="costCapacity.explicit.total_withdraw" class="metric-note">
            已回加累计出金 {{ fmtMoney(costCapacity.explicit.total_withdraw) }}（equity_cap 出金 {{ costCapacity.explicit.withdraw_events }} 次）
          </p>
          <div class="metric-mini-row">
            <div><span>成本 / 成交额</span><b>{{ bpsText(costCapacity.explicit.cost_bps) }}</b></div>
            <div><span>口径</span><b>双边换手</b></div>
          </div>
        </div>

        <div class="metric-card" v-if="slippageView">
          <span class="metric-kicker">{{ slippageView.isRealized ? '实现滑点（成交额加权）' : '相对收盘偏离（成交额加权）' }}</span>
          <div class="metric-headline">
            <span class="metric-value" :class="'metric-tone--' + slippageView.tone">{{ bpsText(slippageView.isRealized ? costCapacity.slippage.realized_slippage_bps : costCapacity.slippage.realized_deviation_bps) }}</span>
            <span class="metric-sub">{{ slippageView.isRealized ? '成交价 vs 滑点前开盘价（买卖同源）· 按成交额加权' : '成交价 vs 持仓快照隐含收盘价 · 按成交额加权' }}</span>
          </div>
          <p class="metric-note">{{ slippageView.isRealized ? '已与配置滑点同口径，可直接比较（大额成交影响更大）' : '负值=成交价低于该参考价，不代表真实成交质量' }}</p>
          <div class="metric-mini-row">
            <div><span>配置滑点（已含在成交价）</span><b>{{ bpsText(costCapacity.slippage.configured_bps) }}</b></div>
            <div v-if="slippageView.isRealized"><span>与配置差值</span><b>{{ bpsText(costCapacity.slippage.excess_bps) }}</b></div>
            <div><span>参考价覆盖</span><b>{{ costCapacity.slippage.matched_trades }} / {{ costCapacity.slippage.trades_count }} 笔</b></div>
          </div>
          <p v-if="slippageView.missing > 0" class="metric-note">
            其余 {{ slippageView.missing }} 笔无参考价，未计入（不与有参考价样本混算）
          </p>
        </div>

        <div class="metric-card" v-if="capacityView">
          <span class="metric-kicker">单笔仓位集中度</span>
          <div class="metric-headline">
            <span class="metric-pill" :class="'metric-tone--' + capacityView.tone">{{ costCapacity.capacity.pressure_level || '—' }}</span>
            <span class="metric-sub">单笔占净值峰值 {{ fmtPct(costCapacity.capacity.max_trade_pct_equity) }}</span>
          </div>
          <div class="metric-bar">
            <i :class="'metric-fill--' + capacityView.tone" :style="{ width: capacityView.barPct + '%' }"></i>
            <span class="metric-bar-threshold" :style="{ left: capacityView.thresholdPos + '%' }"></span>
          </div>
          <div class="metric-bar-legend">
            <span>0</span>
            <span>大额阈值 {{ fmtPct(costCapacity.capacity.large_trade_threshold_pct) }}</span>
            <span>{{ fmtPct(capacityView.scaleMax) }}</span>
          </div>
          <div class="metric-mini-row">
            <div><span>最大单笔成交额 / 当日总资产</span><b>{{ fmtMoney(costCapacity.capacity.max_trade_amount) }} · {{ fmtPct(costCapacity.capacity.max_amount_trade_pct_equity) }}</b></div>
            <div><span>平均单笔 / 当日总资产</span><b>{{ fmtPct(costCapacity.capacity.avg_trade_pct_equity) }}</b></div>
            <div><span>大额成交笔数</span><b>{{ costCapacity.capacity.large_trade_count }} 笔</b></div>
            <div><span>大额成交额占比</span><b>{{ fmtPct(costCapacity.capacity.large_trade_amount_ratio) }}</b></div>
            <div><span>成交笔数</span><b>{{ costCapacity.capacity.trades_count }}</b></div>
          </div>
          <p class="metric-note">仅衡量单笔成交额占净值，不含成交量、盘口、参与率或冲击成本；占比峰值与最大单笔成交额通常不是同一笔。</p>
        </div>

        <!-- 规模约束：与单笔仓位集中度并列，敞口/ADV 另行评估 -->
        <div class="metric-card metric-card--full" id="capacity-structure" v-if="structureView">
          <span class="metric-kicker">规模约束</span>
          <div class="metric-headline">
            <span class="metric-pill" :class="'metric-tone--' + structureView.tone">
              {{ structureView.hits ? `约束 ${structureView.hits} 项` : '未触发阈值' }}
            </span>
            <span class="metric-sub">敞口上限 / 期末净值 · 仓位利用率 · 单票权重 · 前20日 ADV 参与率</span>
          </div>
          <div class="metric-subgrid">
            <div class="metric-tile">
              <span>敞口上限 / 期末净值</span>
              <b v-if="structureView.exposure" :class="'metric-tone--' + structureView.ratioTone">
                {{ fmtPct(structureView.exposure.ratio) }}
              </b>
              <b v-else>—</b>
              <i v-if="structureView.exposure">
                上限 {{ fmtMoney(structureView.exposure.ceiling) }} / 净值
                {{ fmtMoney(structureView.exposure.final_equity) }}（阈值
                {{ fmtPct(structureView.exposure.threshold) }}）
              </i>
              <i v-else>组合已删除，无法重算敞口上限</i>
            </div>
            <div class="metric-tile">
              <span>仓位利用率（近 {{ structureView.exposure?.recent_days ?? 60 }} 日 / 全期）</span>
              <b v-if="structureView.exposure">
                {{ fmtPct(structureView.exposure.recent_utilization) }} /
                {{ fmtPct(structureView.exposure.whole_utilization) }}
              </b>
              <b v-else>—</b>
              <i>持仓市值 / 组合总资产</i>
            </div>
            <div class="metric-tile">
              <span>最大单票权重</span>
              <b :class="'metric-tone--' + structureView.concentrationTone">
                {{ structureView.concentration?.max_single_weight === null
                  || structureView.concentration?.max_single_weight === undefined
                  ? '—' : fmtPct(structureView.concentration.max_single_weight) }}
              </b>
              <i>单票持仓 / 总资产 · 阈值 {{ fmtPct(structureView.concentration?.threshold ?? 0.25) }}</i>
            </div>
            <div class="metric-tile">
              <span>最大单笔 / 股票前20日 ADV</span>
              <b :class="'metric-tone--' + structureView.advTone">
                {{ structureView.adv ? fmtPct(structureView.adv.ratio) : '—' }}
              </b>
              <i v-if="structureView.adv">
                {{ structureView.adv.stock_code || '—' }} · 成交日前20个交易日均额 · 阈值
                {{ fmtPct(structureView.adv.threshold) }}
              </i>
              <i v-else>无成交日前20日行情（旧记录未冻结 ADV，需 K 线）</i>
            </div>
          </div>
        </div>
      </div>
      <p class="ca-note" v-if="slippageView?.isRealized">
        口径：实现滑点为<b>成交额加权</b>均值（每笔按成交额占匹配总额加权），= 成交价相对<b>滑点前开盘价</b>
        （买卖同一来源，New 回测成交时落库）的偏离，已包含配置的固定滑点与规模冲击，可与「配置滑点」直接相减；
        覆盖率见上方笔数。成交假设审计里的平均/中位/P95 滑点为<b>逐笔等权</b>，两者口径不同、数值可能不一致。
      </p>
      <p class="ca-note" v-else>
        口径：相对收盘偏离（<b>成交额加权</b>）是成交价相对「持仓快照隐含收盘价（市值/数量）」的偏离——买入比当日收盘，
        卖出因当日已清仓回退到前一交易日收盘；负值只表示成交价低于该参考价，不代表真实成交质量。
        <b>历史记录无参考价，不可与配置滑点比较。</b>
      </p>
    </div>

    <!-- 持续性检验（阿尔法衰减 vs 风格钟摆） -->
    <div ref="persistenceSectionEl" class="ca-section rb-section">
      <div class="section-title ca-header" @click="togglePSection">
        <span>🔬 持续性检验</span>
        <span class="ca-caret" :class="{ open: !pCollapsed }" @click.stop="togglePSection">▶</span>
      </div>
      <template v-if="!pCollapsed">
        <div v-if="pStatus === null" class="card" style="padding:12px">
          <p style="color:var(--ink-soft);margin:0 0 8px">
            本次回测未产出持续性检验（回测完成时会自动计算；分年度超额/风险/交易结构 + 滚动年化，判定阿尔法衰减 vs 风格钟摆）。若长时间为空，可手动重新计算。
          </p>
          <button class="btn btn-sm btn-primary" :disabled="pBusy" @click="recomputePersistence">
            {{ pBusy ? '计算中…' : '重新计算' }}
          </button>
          <span v-if="pRecomputeMsg" :class="pRecomputeMsgClass">{{ pRecomputeMsg }}</span>
        </div>

        <div v-else-if="pRunning && !pData" class="card" style="padding:12px">
          <p style="color:var(--ink-soft);margin:0 0 8px">
            持续性检验正在计算（回测完成即自动触发，取指数日线较耗时）。本区块会自动刷新，无需再点按钮。
          </p>
          <button v-if="!pRefreshGaveUp" class="btn btn-sm btn-primary" disabled>计算中…</button>
          <button v-else class="btn btn-sm btn-primary" @click="recomputePersistence">重新计算</button>
          <span v-if="pRefreshGaveUp" class="ca-msg ca-warn">计算耗时较长，可手动刷新页面或点「重新计算」重试</span>
        </div>

        <div v-else-if="pStatus === 'failed' && !pData" class="card" style="padding:12px">
          <p style="color:var(--red);margin:0 0 8px">持续性检验失败：{{ persistence?.error || '未知原因' }}</p>
          <button class="btn btn-sm btn-primary" :disabled="pBusy" @click="recomputePersistence">
            {{ pBusy ? '计算中…' : '重新计算' }}
          </button>
          <span v-if="pRecomputeMsg" :class="pRecomputeMsgClass">{{ pRecomputeMsg }}</span>
        </div>

        <template v-else-if="pData">
          <p v-if="pRunning" class="ca-note">
            持续性检验重算进行中，下方为上次成功结果，完成后自动刷新。
          </p>
          <p v-if="pStatus === 'failed'" class="ca-note" style="color:var(--red)">
            本次重算失败（{{ persistence?.error || '未知原因' }}），下方为上次成功结果；可稍后重试。
          </p>
          <div class="p-verdict" :class="'lv-' + pData.verdict.level">
            <div class="p-verdict-head">
              <span class="p-verdict-badge">{{ verdictLabel(pData.verdict.level) }}</span>
              <span class="p-verdict-title">{{ pData.verdict.summary }}</span>
            </div>
            <div v-if="pSignals.length" class="p-signals">
              <div v-for="s in pSignals" :key="s.key" class="p-signal" :class="'st-' + s.status">
                <span class="p-signal-dot"></span>
                <span class="p-signal-label">{{ s.label }}</span>
                <span class="p-signal-detail">{{ s.detail }}</span>
                <span class="p-signal-word">{{ s.word }}</span>
              </div>
            </div>
            <ul v-else-if="pData.verdict.reasons?.length" class="p-reasons">
              <li v-for="r in pData.verdict.reasons" :key="r">{{ r }}</li>
            </ul>
            <div v-if="pData.verdict.capacity_note" class="p-verdict-caveat">容量观察：{{ pData.verdict.capacity_note }}；该观察不替代固定容量口径指标。</div>
            <div class="p-verdict-caveat">{{ pData.verdict.caveat }}</div>
            <div class="p-verdict-foot">
              <span v-if="pData.verdict.window_years?.length">
                判定窗口 {{ pData.verdict.window_years[0] }}–{{ pData.verdict.window_years[pData.verdict.window_years.length - 1] }}（{{ pData.verdict.window_years.length }} 个完整自然年）
              </span>
              <label class="p-bench-pick">
                判定基准
                <select class="field-select" v-model="pBenchSel" :disabled="pBusy" @change="recomputePersistence">
                  <option v-for="b in pBenchOptions" :key="b.code" :value="b.code">
                    {{ pBenchName(b.code, b.name) }}（{{ b.code }}）
                  </option>
                </select>
              </label>
              <span v-if="persistence?.computed_at">
                计算于 {{ persistence?.computed_at?.replace('T', ' ').slice(0, 19) }}
              </span>
              <span v-if="persistence?.skipped_benchmarks?.length" class="p-warn">
                无数据跳过：{{ persistence?.skipped_benchmarks.join('、') }}
              </span>
              <button class="btn btn-sm" :disabled="pBusy" @click="recomputePersistence">
                {{ pBusy ? '计算中…' : '重新计算' }}
              </button>
              <span v-if="pRecomputeMsg" :class="pRecomputeWarn ? 'p-msg p-msg-warn' : 'p-msg'">{{ pRecomputeMsg }}</span>
            </div>
          </div>

          <div class="section-title" style="font-size:13px">分年度指标矩阵（非完整自然年/YTD、样本不足 200 日均不参与判定）</div>
          <div class="table-wrap">
            <table>
              <thead><tr>
                <th>年份</th><th>收益区间</th><th>交易日</th><th>收益（YTD不年化）</th><th>最大回撤</th><th>夏普</th><th>卡玛</th>
                <th>胜率</th><th>盈亏比</th><th>换手×（双边）</th><th>成本/日均总资产</th><th>仓位利用率</th>
              </tr></thead>
              <tbody>
                <tr v-for="y in (pData.years ?? [])" :key="y.year">
                  <td>{{ y.year }}<span v-if="y.is_calendar_year_complete === false || (y.is_calendar_year_complete === undefined && y.is_partial)" class="badge badge-gray" style="margin-left:4px">YTD/非完整</span><span v-if="y.has_enough_sample === false" class="badge badge-gray" style="margin-left:4px">样本不足</span></td>
                  <td>{{ y.anchor_date || y.first_date || '—' }} → {{ y.last_date || '—' }}</td>
                  <td>{{ y.trading_days ?? '-' }}</td>
                  <td :class="valueClass(y.nav_return)">{{ pctSigned(y.nav_return) }}</td>
                  <td>{{ pct1(y.max_drawdown) }}</td>
                  <td>{{ num(y.sharpe, 2) }}</td>
                  <td>{{ num(y.calmar, 2) }}</td>
                  <td>{{ y.win_rate == null ? '-' : pct1(y.win_rate) }}</td>
                  <td>{{ num(y.profit_factor, 2) }}</td>
                  <td>{{ y.turnover == null ? '-' : num(y.turnover, 2) + '×' }}</td>
                  <td>{{ pct1(y.cost_ratio) }}</td>
                  <td>{{ y.avg_position_utilization == null ? '-' : pct1(y.avg_position_utilization) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="ca-note" style="margin-top:6px;color:var(--ink-soft)">
            收益、回撤与夏普从上年最后快照起算，包含跨年首个交易日；首个年度无更早快照时从本年首个快照起算。
            仓位利用率 = 持仓市值/总净值（年均）。逐年走低可能提示固定金额上限或现金占比上升造成机械稀释，
            需用固定容量口径复核，不能仅据此认定或排除真实 Alpha 衰减。
          </p>

          <div class="section-title" style="font-size:13px">分年度超额收益（vs 组合基准 + 宽基）</div>
          <div class="table-wrap">
            <table>
              <thead><tr>
                <th>年份</th>
                <th v-for="b in (pData.benchmarks ?? [])" :key="b.code">
                  <span :class="b.is_main ? 'p-main-label' : ''">{{ pBenchName(b.code, b.name) }}</span><span v-if="b.is_main" class="badge badge-blue" style="margin-left:4px">主</span>
                  <span v-if="!b.available" class="badge badge-gray" style="margin-left:4px">无数据</span>
                </th>
              </tr></thead>
              <tbody>
                <tr v-for="y in (pData.years ?? [])" :key="y.year">
                  <td>{{ y.year }}</td>
                  <td v-for="b in (pData.benchmarks ?? [])" :key="b.code"
                      :class="[...(y.excess?.[b.code] == null ? [] : [valueClass(y.excess?.[b.code])]), b.is_main ? 'p-main-cell' : '']">
                    {{ y.excess?.[b.code] == null ? '-' : pctSigned(y.excess?.[b.code]) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="pExcessNote" class="ca-note" style="margin-top:8px;color:var(--ink-soft)">{{ pExcessNote }}</p>

          <div class="section-title" style="font-size:13px">滚动年化收益（策略 6M/12M vs 基准 12M）</div>
          <div class="chart-box"><div ref="pRollingEl" class="ca-chart" style="height:340px"></div></div>
          <p class="ca-note" style="margin-top:6px;color:var(--ink-soft)">
            观察线索（非判定规则）：策略与基准 12M <b>同步回落</b>只提示检查风格/贝塔；策略 12M <b>单独下坠</b>只提示进一步排查。
            正式结论统一由上方三条件判定，并受完整自然年、数据可得性与固定容量稀释限制；6M 波动大于 12M 属正常。
          </p>
        </template>
      </template>
    </div>

    <!-- 策略绩效评估 -->
    <div class="section-title" style="display:flex;align-items:center;gap:10px">
      <span>策略绩效评估</span>
      <button class="btn btn-sm" :disabled="evalRecomputing" @click="onRecomputeEvaluation">
        {{ evalRecomputing ? '重算中…' : '重算评估' }}
      </button>
      <span v-if="evalMsg" class="ca-msg" :class="{ 'ca-warn': evalWarn }">{{ evalMsg }}</span>
    </div>
    <div v-if="strategyCards.length === 0" class="card" style="padding:12px;color:var(--ink-soft)">
      该记录暂无绩效评估数据，可点击「重算评估」按落库快照重建。
    </div>
    <template v-if="strategyCards.length > 0">

      <!-- 综合评分卡 -->
      <div v-if="portfolioScore" class="score-card">
        <div class="score-header">
          <div class="score-grade" :class="'grade-' + portfolioScore.grade.toLowerCase()">{{ portfolioScore.grade }}</div>
          <div class="score-info">
            <div class="score-title">综合评分 <span class="score-total">{{ portfolioScore.total }}</span> / 100 — {{ portfolioScore.gradeLabel }}</div>
            <div class="score-confidence">
              样本时长 {{ portfolioScore.sampleYears.toFixed(2) }} 年 · 置信度 {{ portfolioScore.confidencePct }}%
              <span v-if="portfolioScore.timeFactor < 1" class="score-confidence-note">（不足 {{ SCORE_REFERENCE_YEARS }} 年，评分按置信度折扣；原始分 {{ portfolioScore.rawTotal }}）</span>
            </div>
            <div class="score-dims">
              <div v-for="d in portfolioScore.dimensions" :key="d.label" class="score-dim">
                <span class="dim-label">{{ d.label }}</span>
                <div class="dim-bar"><div class="dim-fill" :style="{ width: (d.score / d.max * 100) + '%' }"></div></div>
                <span class="dim-score">{{ d.score }}/{{ d.max }}</span>
              </div>
            </div>
          </div>
        </div>
        <div class="score-summary">
          <p v-for="(s, i) in portfolioScore.summary" :key="i" :class="{ 'summary-highlight': s.startsWith('亮点'), 'summary-issue': s.startsWith('关注'), 'summary-suggestion': s.startsWith('优化') }">{{ s }}</p>
        </div>
      </div>

      <div class="strategy-comparison">
        <div v-for="sc in strategyCards" :key="sc.strategy_id" class="strategy-card">
          <h3>{{ sc.strategy_name }}</h3>
          <!-- 主口径：收益贡献归因（Σ贡献率 = 组合总收益率） -->
          <div class="strategy-contrib-block" data-test="strategy-contribution">
            <div class="contrib-title">收益贡献（主口径）</div>
            <div class="metric-row">
              <span class="metric-label">贡献收益率</span>
              <span :class="valueClass(sc.contributionRate)">{{ sc.contributionRate == null ? '—' : pctSigned(sc.contributionRate) }}</span>
            </div>
            <div class="metric-row">
              <span class="metric-label">贡献金额</span>
              <span :class="valueClass(sc.contributionAmount)">{{ sc.contributionAmount == null ? '—' : wan(sc.contributionAmount) }}</span>
            </div>
            <div class="metric-row">
              <span class="metric-label">期初分账资金</span>
              <span>{{ sc.initialAllocation == null ? '—' : wan(sc.initialAllocation) }}</span>
            </div>
            <div class="metric-row">
              <span class="metric-label">期末分账净值</span>
              <span>{{ sc.endingLedgerValue == null ? '—' : wan(sc.endingLedgerValue) }}</span>
            </div>
            <div class="metric-row">
              <span class="metric-label">分账现金最低值</span>
              <span :class="sc.overdrawn ? 'text-red' : ''">{{ sc.minLedgerCash == null ? '—' : wan(sc.minLedgerCash) }}</span>
            </div>
          </div>
          <div v-if="sc.overdrawn" class="overdraft-warn">
            ⚠ 分账现金曾透支至 {{ wan(sc.minLedgerCash) }}：该策略占用了其他策略的现金（无息融资），
            已产生隐含杠杆；下方「分账净值口径」指标含杠杆放大，不可作为该策略独立绩效或与组合收益直接比较。
          </div>
          <!-- 辅助视图：分账现金账口径（默认收起） -->
          <details class="ledger-details" data-test="strategy-ledger-details">
            <summary>分账净值口径指标（辅助参考，含跨策略融资）</summary>
            <div class="risk-metrics">
              <template v-for="m in sc.metrics" :key="m.group ?? m.label">
                <div v-if="m.group" class="metric-group">{{ m.group }}</div>
                <div v-else class="metric-row" :title="m.hint">
                  <span class="metric-label">{{ m.label }}</span>
                  <span :class="m.cls">{{ m.value }}</span>
                </div>
              </template>
            </div>
          </details>
          <!-- 缺失指标提示（增强A）-->
          <div v-if="sc.noEquity" class="metric-missing-note">
            <p class="note-line">💡 该策略在回测区间内 0 成交且无持仓，对组合收益贡献为 0，不产出策略级曲线与指标。</p>
          </div>
          <div v-else-if="sc.hasMissing" class="metric-missing-note">
            <p v-if="sc.missingBenchmark" class="note-line">💡 分账口径缺少基准相对指标（Beta/Alpha/IR/捕获率等），因策略级评估未传基准数据；已修复（v1.9.2+）。</p>
            <p v-if="sc.missingPosition" class="note-line">💡 缺少持仓结构指标（最大单票权重/HHI），因回测未保存每日持仓明细（positions_json）；仅影响老记录。</p>
          </div>
        </div>
        <!-- 组合整体卡 -->
        <div class="strategy-card portfolio-card">
          <h3>组合整体</h3>
          <div class="risk-metrics">
            <template v-for="m in portfolioMetrics" :key="m.group ?? m.label">
              <div v-if="m.group" class="metric-group">{{ m.group }}</div>
              <div v-else class="metric-row" :title="m.hint">
                <span class="metric-label">{{ m.label }}</span>
                <span :class="m.cls">{{ m.value }}</span>
              </div>
            </template>
          </div>
          <!-- 缺失指标提示（增强A）-->
          <div v-if="portfolioMissing.hasMissing" class="metric-missing-note">
            <p v-if="portfolioMissing.missingBenchmark" class="note-line">💡 缺少基准相对指标，因回测未关联基准指数。</p>
            <p v-if="portfolioMissing.missingPosition" class="note-line">💡 缺少持仓结构指标，因回测未保存每日持仓明细（positions_json）；仅影响老记录。</p>
          </div>
        </div>
      </div>
    </template>

    <!-- 净值曲线 -->
    <div class="section-title">净值曲线</div>
    <div v-if="strategyContributionSummary" class="ca-note strategy-contrib-note" data-test="contribution-caliber-note">
      <span>策略线默认展示「收益贡献」（逐点 Σ策略贡献率 = 组合收益率，勾稽{{ contributionReconciled ? '通过' : '归一化' }}）；组合级风险收益统计不变。</span>
      <label class="ledger-toggle">
        <input v-model="showLedgerCurves" type="checkbox" data-test="ledger-curves-toggle" />
        切换为分账净值曲线（含跨策略融资，仅辅助参考）
      </label>
    </div>
    <div class="chart-box">
      <div ref="equityChartEl" class="chart-container"></div>
    </div>

    <!-- 回撤曲线 -->
    <div class="section-title">回撤曲线</div>
    <div class="chart-box">
      <div ref="drawdownChartEl" class="chart-container"></div>
    </div>

    <!-- P1 资金效率：净值百分比 vs 固定实盘容量 -->
    <template v-if="capitalCaliber">
      <div class="section-title" data-test="capital-caliber-title">资金效率双口径</div>
      <p class="ca-note" style="color:var(--ink-soft)">
        固定实盘容量 = {{ capitalCaliber.capacity_note || (capitalCaliber.max_holdings + ' 只 × 单仓 ' + wan(capitalCaliber.per_order_cap) + ' = ' + wan(capitalCaliber.capacity)) }}；
        本金到容量后固定，仅累计绝对盈亏。切换日：{{ capitalCaliber.seg_start || '全期未达到容量（按原净值）' }}。
        单仓上限固定，不随净值放大。容量年化 = 区间绝对盈亏 / 固定容量 ÷ 日历年数（固定本金不复利）；
        回撤 = 权益峰谷差 / 固定容量；封顶生效前不计算容量收益。
        <br />「同区间」= 切换日起的净值口径，只有它和容量列同窗口可比；「全期」是记账口径，两者不可混读。
        <span class="caliber-legend">配色：收益/盈亏/夏普为正红负绿，回撤为金色风险项</span>
      </p>
      <div class="table-wrap">
        <table>
          <thead><tr><th>指标</th><th>净值口径（全期）</th><th>净值口径（同区间）</th><th>固定容量口径（{{ wan(capitalCaliber.capacity) }}）</th></tr></thead>
          <tbody>
            <tr><td>累计收益</td><td :class="valueClass(capitalCaliber.nav_full?.total_return)">{{ pct(capitalCaliber.nav_full?.total_return) }}</td><td :class="valueClass(capitalCaliber.nav.total_return)">{{ pct(capitalCaliber.nav.total_return) }}</td><td :class="valueClass(capitalCaliber.capacity_metrics.total_return)">{{ pct(capitalCaliber.capacity_metrics.total_return) }}</td></tr>
            <tr><td>年化收益</td><td :class="valueClass(capitalCaliber.nav_full?.annual_return)">{{ pct(capitalCaliber.nav_full?.annual_return) }}</td><td :class="valueClass(capitalCaliber.nav.annual_return)">{{ pct(capitalCaliber.nav.annual_return) }}</td><td :class="valueClass(capitalCaliber.capacity_metrics.annual_return)">{{ pct(capitalCaliber.capacity_metrics.annual_return) }}</td></tr>
            <tr><td>最大回撤</td><td class="text-orange">{{ pct(capitalCaliber.nav_full?.max_drawdown) }}</td><td class="text-orange">{{ pct(capitalCaliber.nav.max_drawdown) }}</td><td class="text-orange">{{ pct(capitalCaliber.capacity_metrics.max_drawdown) }}</td></tr>
            <tr><td>夏普</td><td :class="valueClass(capitalCaliber.nav_full?.sharpe_ratio)">{{ num(capitalCaliber.nav_full?.sharpe_ratio, 2) }}</td><td :class="valueClass(capitalCaliber.nav.sharpe_ratio)">{{ num(capitalCaliber.nav.sharpe_ratio, 2) }}</td><td :class="valueClass(capitalCaliber.capacity_metrics.sharpe_ratio)">{{ num(capitalCaliber.capacity_metrics.sharpe_ratio, 2) }}</td></tr>
            <tr><td>卡玛</td><td :class="valueClass(capitalCaliber.nav_full?.calmar_ratio)">{{ num(capitalCaliber.nav_full?.calmar_ratio, 2) }}</td><td :class="valueClass(capitalCaliber.nav.calmar_ratio)">{{ num(capitalCaliber.nav.calmar_ratio, 2) }}</td><td :class="valueClass(capitalCaliber.capacity_metrics.calmar_ratio)">{{ num(capitalCaliber.capacity_metrics.calmar_ratio, 2) }}</td></tr>
            <tr><td>区间绝对盈亏</td><td :class="valueClass(capitalCaliber.nav_full?.absolute_pnl)">{{ wan(capitalCaliber.nav_full?.absolute_pnl) }}</td><td :class="valueClass(capitalCaliber.nav.absolute_pnl)">{{ wan(capitalCaliber.nav.absolute_pnl) }}</td><td :class="valueClass(capitalCaliber.capacity_metrics.absolute_pnl)">{{ wan(capitalCaliber.capacity_metrics.absolute_pnl) }}</td></tr>
            <tr><td>年均绝对盈亏</td><td :class="valueClass(capitalCaliber.nav_full?.annual_absolute_pnl)">{{ wan(capitalCaliber.nav_full?.annual_absolute_pnl) }}</td><td :class="valueClass(capitalCaliber.nav.annual_absolute_pnl)">{{ wan(capitalCaliber.nav.annual_absolute_pnl) }}</td><td :class="valueClass(capitalCaliber.capacity_metrics.annual_absolute_pnl)">{{ wan(capitalCaliber.capacity_metrics.annual_absolute_pnl) }}</td></tr>
          </tbody>
        </table>
      </div>
      <div class="chart-box">
        <div ref="capitalCaliberEl" class="chart-container" style="height:420px" data-test="capital-caliber-chart"></div>
      </div>
      <p class="ca-note" style="color:var(--ink-soft)">累计收益自封顶生效日起算，两条曲线同基期可比。灰色底纹为回撤区间，竖虚线为年度分隔；副图为持仓数与容量利用率（20 日均值），绿色虚线为区间均值。可滚轮缩放。</p>
      <div class="section-title" style="font-size:13px">分年度双口径</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>年份</th><th>交易日</th><th>净值收益</th><th>容量收益</th><th>净值回撤</th><th>容量回撤</th><th>容量绝对盈亏</th><th>容量利用率</th><th>平均持仓/上限</th></tr></thead>
          <tbody><tr v-for="y in capitalCaliber.yearly" :key="y.year">
            <td>{{ y.year }}<span v-if="y.capacity_partial" class="title-hint">（部分）</span></td><td>{{ y.trading_days }}</td>
            <td :class="valueClass(y.nav_return)">{{ pctSigned(y.nav_return) }}</td>
            <td :class="valueClass(y.capacity_return)">{{ pctSigned(y.capacity_return) }}</td>
            <td class="text-orange">{{ pct(y.nav_max_drawdown) }}</td><td class="text-orange">{{ pct(y.capacity_max_drawdown) }}</td>
            <td :class="valueClass(y.capacity_pnl)">{{ wan(y.capacity_pnl) }}</td><td>{{ y.avg_capacity_utilization == null ? '—' : pct(y.avg_capacity_utilization) }}</td>
            <td>{{ y.avg_holdings == null ? '—' : y.avg_holdings.toFixed(1) }} / {{ capitalCaliber.max_holdings }}</td>
          </tr></tbody>
        </table>
      </div>
      <p class="ca-note" style="color:var(--ink-soft)">容量利用率 = 当日持仓市值 / 固定容量；封顶生效前不计算（显示 —），跨切换日的年份标注「部分」。年度收益起点为上一交易日快照（首年用初始本金），年度回撤为年内峰谷（含上一年末净值）；持仓数由成交明细重建，仅用于历史只读分析。<span class="caliber-legend">收益/盈亏为正红负绿，回撤为金色风险项</span></p>
    </template>

    <!-- P4 回撤段归因 + 勾稽自检 -->
    <template v-if="drawdownEpisodes.length">
      <div class="section-title" data-test="drawdown-episodes-title">主要回撤段与归因</div>
      <p class="ca-note" style="color:var(--ink-soft)">按净值峰谷识别完整回撤段（持续/修复按自然日计）；个股/策略贡献仅为区间内卖出成交的 FIFO 已实现盈亏，不是浮动盈亏分解。<span class="caliber-legend">深度为金色风险项，贡献为正红负绿</span></p>
      <div class="table-wrap"><table>
        <thead><tr><th>峰值日 → 谷底日</th><th>深度 / 绝对回撤</th><th>持续 / 修复</th><th>个股已实现贡献（前 3）</th><th>策略已实现贡献</th></tr></thead>
        <tbody><tr v-for="ep in drawdownEpisodes" :key="ep.peak_date + ep.trough_date">
          <td>{{ ep.peak_date }} → {{ ep.trough_date }}</td>
          <td><span class="text-orange">{{ pct(ep.depth) }}</span> / <span :class="valueClass(ep.absolute_pnl)">{{ wan(ep.absolute_pnl) }}</span></td>
          <td>{{ ep.duration_days }} 天 / {{ ep.recovery_days == null ? '未修复' : ep.recovery_days + ' 天（' + ep.recovery_date + '）' }}</td>
          <td><div v-for="c in ep.contributors.slice(0, 3)" :key="c.key">{{ c.key }}：<span :class="valueClass(c.realized_pnl)">{{ wan(c.realized_pnl) }}</span>（卖 {{ c.sell_count }} 笔）</div><span v-if="!ep.contributors.length">{{ ep.attribution_applicable === false ? '区间内无卖出成交，已实现归因不适用' : '—' }}</span></td>
          <td><div v-for="c in ep.strategy_contributors.slice(0, 3)" :key="c.key">策略 {{ c.key }}：<span :class="valueClass(c.realized_pnl)">{{ wan(c.realized_pnl) }}</span></div><span v-if="!ep.strategy_contributors.length">{{ ep.attribution_applicable === false ? '不适用' : '—' }}</span></td>
        </tr></tbody>
      </table></div>
    </template>
    <template v-if="reconciliation">
      <div class="section-title" data-test="reconciliation-title">勾稽自检
        <span class="badge" :class="reconciliation.status === 'error' ? 'badge-red' : reconciliation.status === 'warning' ? 'badge-gray' : 'badge-blue'">
          {{ reconciliation.status === 'error' ? '异常' : reconciliation.status === 'warning' ? '有提示' : '通过' }}
        </span>
      </div>
      <div class="table-wrap"><table class="recon-table">
        <colgroup>
          <col style="width:23%"><col style="width:9%"><col style="width:12%">
          <col style="width:15%"><col style="width:7%"><col style="width:34%">
        </colgroup>
        <thead><tr><th>检查</th><th class="recon-result-th">结果</th><th>最大误差</th><th>容差</th><th>样本</th><th>说明</th></tr></thead>
        <tbody><tr v-for="c in reconciliation.checks" :key="c.key" :style="c.passed === false && c.severity === 'error' ? 'color:var(--red)' : c.passed === false && c.severity === 'warning' ? 'color:var(--gold)' : ''">
          <td>{{ c.label }}</td>
          <td class="recon-result" :class="reconResultTone(c)">{{ reconResultLabel(c) }}</td>
          <td>{{ c.max_error == null ? '—' : c.max_error.toExponential(3) }}</td><td>{{ c.tolerance_label || c.tolerance.toExponential(1) }}</td><td>{{ c.samples }}</td><td>{{ c.note || '—' }}</td>
        </tr></tbody>
      </table></div>
    </template>

    <!-- 收益分布（月度热力图 / 年度箱线图 / 年收益柱状图） -->
    <template v-if="hasReturnsBuckets">
      <div class="section-title">收益分布</div>

      <div class="section-title" style="font-size:14px">月度收益热力图</div>
      <div class="chart-box">
        <div ref="monthlyHeatEl" class="chart-container" style="min-height:240px"></div>
      </div>

      <div class="section-title" style="font-size:14px">
        年度日收益箱线图
        <span class="title-hint">箱体=中间50%交易日（Q1~Q3），箱内横线=中位数（图上常驻数值），上下须=最小/最大，◆=均值 · 中位&gt;0 则该年多数交易日盈利，箱体越窄日收益越稳定；样本&lt;5 的年份不绘制</span>
      </div>
      <div class="chart-box">
        <div ref="dailyBoxEl" class="chart-container" style="min-height:260px"></div>
      </div>
      <div class="table-container box-stat-wrap">
        <table class="box-stat-table">
          <thead>
            <tr><th>年份</th><th class="num">样本数</th><th class="num">均值</th><th class="num">中位数</th><th class="num">Q1</th><th class="num">Q3</th><th class="num">最小</th><th class="num">最大</th><th class="num">正值占比</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in dailyBoxRows" :key="r.year">
              <td>{{ r.year }}</td>
              <td class="num">{{ r.n }}</td>
              <td class="num" :style="{ color: signColor(r.mean) }">{{ fmtPp(r.mean) }}</td>
              <td class="num" :style="{ color: signColor(r.median) }">{{ fmtPp(r.median) }}</td>
              <td class="num">{{ fmtPp(r.q1) }}</td>
              <td class="num">{{ fmtPp(r.q3) }}</td>
              <td class="num" :style="{ color: signColor(r.min) }">{{ fmtPp(r.min) }}</td>
              <td class="num" :style="{ color: signColor(r.max) }">{{ fmtPp(r.max) }}</td>
              <td class="num">{{ fmtPct(r.posRatio, 1) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="section-title" style="font-size:14px">
        各年月收益箱线图
        <span class="title-hint">读法同上；月样本每年 ≤12 个，箱体形状参考意义弱于日收益，重点看中位数与均值是否持续为正</span>
      </div>
      <div class="chart-box">
        <div ref="monthlyBoxEl" class="chart-container" style="min-height:260px"></div>
      </div>
      <div class="table-container box-stat-wrap">
        <table class="box-stat-table">
          <thead>
            <tr><th>年份</th><th class="num">样本数</th><th class="num">均值</th><th class="num">中位数</th><th class="num">Q1</th><th class="num">Q3</th><th class="num">最小</th><th class="num">最大</th><th class="num">正值占比</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in monthlyBoxRows" :key="r.year">
              <td>{{ r.year }}</td>
              <td class="num">{{ r.n }}</td>
              <td class="num" :style="{ color: signColor(r.mean) }">{{ fmtPp(r.mean) }}</td>
              <td class="num" :style="{ color: signColor(r.median) }">{{ fmtPp(r.median) }}</td>
              <td class="num">{{ fmtPp(r.q1) }}</td>
              <td class="num">{{ fmtPp(r.q3) }}</td>
              <td class="num" :style="{ color: signColor(r.min) }">{{ fmtPp(r.min) }}</td>
              <td class="num" :style="{ color: signColor(r.max) }">{{ fmtPp(r.max) }}</td>
              <td class="num">{{ fmtPct(r.posRatio, 1) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="section-title" style="font-size:14px">各年年收益柱状图</div>
      <div class="chart-box">
        <div ref="annualBarEl" class="chart-container" style="min-height:260px"></div>
      </div>
    </template>

    <!-- P2 名额漏斗 + 被名额拒绝样本的反事实表现 -->
    <template v-if="signalFunnel">
      <div class="section-title" data-test="signal-funnel-title">OPEN 名额漏斗与反事实</div>
      <p class="ca-note" style="color:var(--ink-soft)">
        {{ signalFunnel.candidates == null
          ? '旧记录无名额分配事件：候选数/分配数留空；闸门拒绝与成交仍按现有明细统计。'
          : '候选与分配覆盖本 bar 至少一个 OPEN 候选的全部 bar（含单候选），因此两个比率同口径。' }}
        <span v-if="signalFunnel.fill_rate_scope_mismatch" style="color:var(--gold)">
          本记录按旧口径落事件（只记竞争 bar），「名额→成交率」跨口径，已停用。
        </span>
        <span v-if="signalFunnel.fill_rate_over_one" style="color:var(--red)">
          名额→成交率 &gt;100%：同一名额因部分成交续跑/容量切片产生多笔成交（分母名额、分子成交笔数）。
        </span>
      </p>
      <div class="table-wrap">
        <table><thead><tr><th>竞争候选</th><th>获得订单名额</th><th>被名额闸门拒绝</th><th>OPEN 买入成交</th><th>分配率</th><th>名额→成交率</th></tr></thead>
          <tbody><tr>
            <td>{{ signalFunnel.candidates ?? '—' }}</td><td>{{ signalFunnel.allocated ?? '—' }}</td>
            <td :class="signalFunnel.slot_rejected ? 'text-orange' : ''">{{ signalFunnel.slot_rejected }}</td>
            <td>{{ signalFunnel.open_fills }}</td>
            <td :class="lossTone(signalFunnel.allocation_rate)">{{ signalFunnel.allocation_rate == null ? '—' : pct(signalFunnel.allocation_rate) }}</td>
            <td :class="fillRateTone(signalFunnel.fill_rate)">{{ signalFunnel.fill_rate == null ? '—' : pct(signalFunnel.fill_rate) }}</td>
          </tr></tbody>
        </table>
      </div>
      <template v-if="signalFunnel.counterfactuals">
        <p class="ca-note" style="color:var(--ink-soft)">
          反事实仅统计 max_holdings / max_positions_full 拒绝的 OPEN；建仓基准 = 决策日之后第一个交易日的开盘价（T 日信号、T+1 开盘才是真实可成交点），终点为之后第 N 个交易日收盘。
          同一 (闸门, 策略, 代码) 在 20 个交易日内的连续拒绝只保留首条，避免前向窗口重叠：原始拒绝 {{ signalFunnel.counterfactuals.rejected_samples }} 条，去重后有效 {{ signalFunnel.counterfactuals.effective_samples ?? signalFunnel.counterfactuals.rejected_samples }} 条。只用于诊断，不改回测。
        </p>
        <div class="table-wrap">
          <table><thead><tr><th>范围</th><th>5 日：样本 / 均值 / 中位 / 胜率</th><th>10 日：样本 / 均值 / 中位 / 胜率</th><th>20 日：样本 / 均值 / 中位 / 胜率</th></tr></thead>
            <tbody>
              <tr v-for="(row, name) in { 全部: signalFunnel.counterfactuals.overall, ...signalFunnel.counterfactuals.by_gate }" :key="name">
                <td>{{ name }}</td>
                <td v-for="h in ['5', '10', '20']" :key="h">
                  {{ row[h]?.n ?? 0 }} / <span :class="valueClass(row[h]?.mean)">{{ pctSigned(row[h]?.mean) }}</span> / <span :class="valueClass(row[h]?.median)">{{ pctSigned(row[h]?.median) }}</span> / <span :class="winRateTone(row[h]?.win_rate)">{{ row[h]?.win_rate == null ? '—' : pct(row[h]?.win_rate) }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </template>

    <!-- P3 成交假设审计 -->
    <template v-if="executionAudit">
      <div class="section-title" data-test="execution-audit-title">成交假设审计</div>
      <p v-if="slippageComparable === false" class="ca-note" style="color:var(--red)">
        本记录缺少滑点前 ref_price，当前显示的是相对隐含收盘价的偏离，不可用于检验配置滑点。
      </p>
      <p v-else-if="slippageComparable === true" class="ca-note" style="color:var(--ink-soft)">实现滑点使用同源的滑点前开盘价，可与配置滑点比较；下表平均/中位/P95 为<b>逐笔等权</b>（每笔成交权重相同）。</p>
      <div class="table-wrap">
        <table><thead><tr><th>成交笔数</th><th>延期事件 / 延期率</th><th>涨跌停延期</th><th>无行情延期</th><th>成交量延期</th><th>限价未成交</th><th>限价未成交率 / 模型</th><th>平均（逐笔等权）/ 中位 / P95 滑点(bps)</th><th>成交量缩量 / 缩量率</th><th>金额上限命中订单 / 唯一买单率</th><th>预算守卫命中订单 / 唯一买单率</th><th>在途过期</th></tr></thead>
          <tbody><tr>
            <td>{{ executionAudit.fills }}</td>
            <td>{{ executionAudit.defer_events }} / {{ executionAudit.defer_rate == null ? '—' : pct(executionAudit.defer_rate) }}</td>
            <td>{{ executionAudit.price_limit_defer }}<span v-if="executionAudit.price_limit_allow" class="text-orange">（放行 {{ executionAudit.price_limit_allow }}）</span></td><td :class="executionAudit.no_market_data_defer ? 'text-orange' : ''">{{ executionAudit.no_market_data_defer }}</td>
            <td>{{ executionAudit.volume_cap_defer }}</td><td>{{ executionAudit.limit_not_filled }}</td>
            <td>{{ executionAudit.limit_fill_unfilled_rate == null ? '—' : pct(executionAudit.limit_fill_unfilled_rate) }} / {{ executionAudit.limit_fill_enabled ? '开启' : '关闭' }}</td>
            <td>{{ executionAudit.slippage_avg_bps == null ? '—' : executionAudit.slippage_avg_bps.toFixed(2) }} / {{ executionAudit.slippage_median_bps == null ? '—' : executionAudit.slippage_median_bps.toFixed(2) }} / {{ executionAudit.slippage_p95_bps == null ? '—' : executionAudit.slippage_p95_bps.toFixed(2) }}</td>
            <td :class="executionAudit.volume_cap_shrink ? 'text-orange' : ''">{{ executionAudit.volume_cap_shrink }} / {{ executionAudit.volume_reduction_ratio == null ? '—' : pct(executionAudit.volume_reduction_ratio) }}</td>
            <td :class="executionAudit.amount_cap_hits ? 'text-orange' : ''">{{ executionAudit.amount_cap_hits }} / {{ executionAudit.amount_cap_hit_rate == null ? '—' : pct(executionAudit.amount_cap_hit_rate) }}</td>
            <td :class="executionAudit.single_open_budget_hits ? 'text-orange' : ''">{{ executionAudit.single_open_budget_hits ?? 0 }} / {{ executionAudit.single_open_budget_hit_rate == null ? '—' : pct(executionAudit.single_open_budget_hit_rate) }}</td>
            <td :class="executionAudit.pending_order_expired ? 'text-orange' : ''">{{ executionAudit.pending_order_expired }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-if="executionAudit.cap_hit_overlap_note" class="ca-note" style="color:var(--ink-soft)">{{ executionAudit.cap_hit_overlap_note }}</p>
      <p v-if="executionAudit.backtest_fill_caliber_note" class="ca-note" style="color:var(--ink-soft)">{{ executionAudit.backtest_fill_caliber_note }}</p>
      <p v-if="executionAudit.slippage_caliber_note" class="ca-note" data-test="execution-slippage-note" style="color:var(--ink-soft)">{{ executionAudit.slippage_caliber_note }}</p>
      <div class="table-wrap" v-if="executionAudit.open_gap_histogram.samples">
        <table><thead><tr><th>成交日开盘跳空（ref_price / 昨收）</th><th v-for="label in executionAudit.open_gap_histogram.labels" :key="label">{{ label }}</th><th>均值</th></tr></thead>
          <tbody><tr><td>样本 {{ executionAudit.open_gap_histogram.samples }}</td>
            <td v-for="(count, i) in executionAudit.open_gap_histogram.counts" :key="i">{{ count }}</td>
            <td :class="valueClass(executionAudit.open_gap_histogram.mean)">{{ pctSigned(executionAudit.open_gap_histogram.mean) }}</td>
          </tr></tbody>
        </table>
      </div>
    </template>

    <!-- 风控与拦截统计（调参可观测性：信号→成交链路上每个闸门触发/拦截了多少次） -->
    <div class="section-title">
      风控与拦截统计
      <span class="title-hint">点行展开该闸门逐笔明细 · 按触发次数降序</span>
    </div>
    <div v-if="decisionSummary.length === 0" class="table-container">
      <div class="empty-state"><p>本次回测无闸门拦截/触发记录</p></div>
    </div>
    <template v-else>
      <div class="table-container">
        <TableToolbar
          :filters="decisionTable.filterSpecs"
          :keyword="{ label: '搜索', placeholder: '闸门 / 参数名' }"
          :search-text="decisionTable.searchText.value"
          :filter-state="decisionTable.filterState.value"
          :displayed-count="decisionTable.displayedCount.value"
          :total-count="decisionTable.totalCount.value"
          @update:search-text="(v: string) => (decisionTable.searchText.value = v)"
          @update:filter-state="(v: any) => (decisionTable.filterState.value = v)"
          @reset="decisionTable.reset"
        />
        <table class="decision-table">
          <thead>
            <tr>
              <th v-for="c in decisionTable.columns" :key="c.key"
                  :class="{ sortable: c.sortable }"
                  @click="c.sortable && decisionTable.toggleSort(c.key)">
                {{ c.label }}
                <span v-if="decisionTable.sortKey.value === c.key">{{ decisionTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="s in decisionTable.pagedRows.value" :key="gateKey(s)"
                class="decision-row" :class="{ active: gateKey(s) === selectedKey }"
                @click="toggleGate(s)">
              <td>{{ gateLabel(s.gate) }}</td>
              <td>{{ layerLabel(s.layer) }}</td>
              <td>{{ actionLabel(s.action) }}</td>
              <td class="param-name">{{ s.param_name || '—' }}</td>
              <td>{{ fmtGateVal(s.param_value) }}</td>
              <td class="num strong">{{ s.count }}</td>
              <td class="time">{{ fmtBarTime(s.first_bar_time) }}</td>
              <td class="time">{{ fmtBarTime(s.last_bar_time) }}</td>
              <td class="num">{{ s.stock_count }}</td>
              <td class="num">{{ qtyPair(s.requested_qty_sum, s.final_qty_sum) }}</td>
            </tr>
          </tbody>
        </table>
        <div v-if="decisionTable.displayedCount.value === 0" class="empty-state"><p>无匹配记录</p></div>
        <TablePager
          :page="decisionTable.page.value" :page-size="decisionTable.pageSize.value"
          :total-pages="decisionTable.totalPages.value"
          :displayed-count="decisionTable.displayedCount.value" :total-count="decisionTable.totalCount.value"
          @update:page="decisionTable.setPage" @update:page-size="decisionTable.setPageSize"
        />
      </div>

      <!-- 下钻：选中闸门的逐笔事件 -->
      <div v-if="selectedSummary" class="table-container drill-box">
        <div class="drill-head">
          「{{ gateLabel(selectedSummary.gate) }}」明细 · 共 {{ selectedEvents.length }} 条
          <span class="drill-close" @click="selectedKey = null">收起 ✕</span>
        </div>
        <TableToolbar
          :filters="decisionDetailTable.filterSpecs"
          :keyword="{ label: '搜索', placeholder: '代码 / 原因' }"
          :search-text="decisionDetailTable.searchText.value"
          :filter-state="decisionDetailTable.filterState.value"
          :displayed-count="decisionDetailTable.displayedCount.value"
          :total-count="decisionDetailTable.totalCount.value"
          @update:search-text="(v: string) => (decisionDetailTable.searchText.value = v)"
          @update:filter-state="(v: any) => (decisionDetailTable.filterState.value = v)"
          @reset="decisionDetailTable.reset"
        />
        <table class="trade-table">
          <thead>
            <tr>
              <th v-for="c in decisionDetailTable.columns" :key="c.key"
                  :class="{ sortable: c.sortable }"
                  @click="c.sortable && decisionDetailTable.toggleSort(c.key)">
                {{ c.label }}
                <span v-if="decisionDetailTable.sortKey.value === c.key">{{ decisionDetailTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="e in decisionDetailTable.pagedRows.value" :key="e.id">
              <td class="time">{{ fmtBarTime(e.bar_time) }}</td>
              <td>{{ e.strategy_id ? `#${e.strategy_id}` : '组合' }}</td>
              <td>{{ e.stock_code || '—' }}</td>
              <td>{{ fmtGateVal(e.param_value) }}</td>
              <td>{{ fmtGateVal(e.actual_value) }}</td>
              <td class="time">{{ e._fill_time }}</td>
              <td class="num">{{ e._fill_price }}</td>
              <td class="num" :class="valueClass(e._fill_pnl_num)">{{ e._fill_pnl }}</td>
              <td class="num" :class="valueClass(e._fill_pnl_num)">{{ e._fill_ret }}</td>
              <td class="num">{{ qtyPair(e.requested_qty, e.final_qty) }}</td>
              <td class="msg">{{ e.message || '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p class="metric-note" style="margin:8px 0 0">「触发值」是触发当日判据原值（止损/止盈=相对成本、移动止损=相对持仓峰值回撤），<b>不是交易收益</b>；右侧成交时间/成交价/净盈亏/收益率才是对应出货的已实现结果（费用含佣金、印花税、过户费）。触发后 {{ FILL_MATCH_TRADE_DAYS }} 个交易日内没有对应卖出显示「—」（按交易日计，跨长假不误判）。</p>
        <div v-if="decisionDetailTable.displayedCount.value === 0" class="empty-state"><p>无匹配事件</p></div>
        <TablePager
          :page="decisionDetailTable.page.value" :page-size="decisionDetailTable.pageSize.value"
          :total-pages="decisionDetailTable.totalPages.value"
          :displayed-count="decisionDetailTable.displayedCount.value" :total-count="decisionDetailTable.totalCount.value"
          @update:page="decisionDetailTable.setPage" @update:page-size="decisionDetailTable.setPageSize"
        />
      </div>
    </template>

    <!-- 退出原因统计（唯一归因真源：SELL.signal_name + FIFO 拆批；合并原三方向汇总全部字段） -->
    <template v-if="exitReasonStats && exitReasonStats.reasons && exitReasonStats.reasons.length">
      <div class="section-title">退出原因统计<span style="font-size:12px;font-weight:400;color:var(--ink-faint);margin-left:8px">共 {{ exitReasonStats.total_closed_lots }} 笔平仓<span v-if="exitReasonStats.total_sell_fills != null"> · {{ exitReasonStats.total_sell_fills }} 笔成交</span></span></div>
      <div class="table-container">
        <table class="box-stat-table" data-test="exit-reason-stats">
          <colgroup>
            <col style="width:23%"><col style="width:8%"><col style="width:11%"><col style="width:11%">
            <col style="width:16%"><col style="width:11%"><col style="width:10%"><col style="width:10%">
          </colgroup>
          <thead>
            <tr>
              <th>退出原因</th>
              <th class="num">触发次数</th>
              <th class="num">归因成交笔数</th>
              <th class="num">FIFO 平仓批次</th>
              <th class="num">已实现净利</th>
              <th class="num">占已实现净利</th>
              <th class="num">平均净收益</th>
              <th class="num">平均持仓（自然日）</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in exitReasonStats.reasons" :key="r.reason">
              <td>{{ exitReasonLabel(r.reason) }}<span v-if="EXIT_REASON_LABEL[r.reason]" style="font-size:11px;color:var(--ink-faint);margin-left:6px">{{ r.reason }}</span></td>
              <td class="num">{{ EXIT_GATES.has(r.reason) ? (r.trigger_events ?? '—') : '—' }}</td>
              <td class="num">{{ r.sell_fills ?? '—' }}</td>
              <td class="num">{{ r.closed_lots }}</td>
              <td class="num" :class="valueClass(r.realized_pnl)">{{ fmtSignedMoney(r.realized_pnl) }}</td>
              <td class="num">{{ r.share_of_realized_pnl != null ? (r.share_of_realized_pnl * 100).toFixed(2) + '%' : exitReasonShare(r.realized_pnl, exitReasonStats.total_realized_pnl) }}</td>
              <td class="num" :class="valueClass(r.avg_return)">{{ pctSigned(r.avg_return) }}</td>
              <td class="num">{{ num(r.avg_holding_days, 2) }} 天</td>
            </tr>
          </tbody>
          <tfoot>
            <tr>
              <td>合计 = 已实现净利</td>
              <td class="num">{{ exitReasonStats.total_trigger_events ?? '—' }}</td>
              <td class="num">{{ exitReasonStats.total_sell_fills ?? '—' }}</td>
              <td class="num">{{ exitReasonStats.total_closed_lots }}</td>
              <td class="num" :class="valueClass(exitReasonStats.total_realized_pnl)">{{ fmtSignedMoney(exitReasonStats.total_realized_pnl) }}</td>
              <td class="num">{{ exitReasonStats.total_realized_pnl != null ? '100.00%' : '—' }}</td>
              <td class="num" :class="valueClass(exitReasonStats.total_avg_return)">{{ pctSigned(exitReasonStats.total_avg_return) }}</td>
              <td class="num">{{ exitReasonStats.total_avg_holding_days != null ? num(exitReasonStats.total_avg_holding_days, 2) + ' 天' : '—' }}</td>
            </tr>
          </tfoot>
        </table>
        <p class="metric-note" style="margin:8px 0 0">归因以每笔卖出成交的 <b>signal_name</b> 为唯一真源（不再用闸门事件与成交做时间窗口匹配），已实现净利按 FIFO 逐笔匹配（佣金/印花税/过户费按股分摊到买卖两端），与「已实现净利」指标同源。各原因之和 = 合计 = 100.00%；<b>触发次数</b>仅统计风控闸门事件（公式 CLOSE 等退出显示「—」），<b>归因成交笔数</b>按 SELL 成交笔数计，<b>FIFO 平仓批次</b>按买入批次拆分计（一笔卖出跨多批次会拆为多笔），两者不必相等。</p>
        <p v-if="!hasSplitTrades && splitLegacyCount" class="metric-note" style="color:#c0392b;margin:4px 0 0">
          注意：本回测产生于「送转写入零成本成交批次」之前，{{ splitLegacyCount }} 次送转只改了持仓股数、没有进成交明细，送转收益已按旧口径混在上方各原因的卖出盈亏里；要单列成一行请重跑回测。
        </p>
      </div>
    </template>

    <!-- 交易明细 -->
    <div class="section-title">交易明细</div>
    <div class="table-container">
      <TableToolbar
        :filters="tradesTable.filterSpecs"
        :keyword="{ label: '搜索', placeholder: '代码 / 信号来源 / 策略名' }"
        :search-text="tradesTable.searchText.value"
        :filter-state="tradesTable.filterState.value"
        :displayed-count="tradesTable.displayedCount.value"
        :total-count="tradesTable.totalCount.value"
        @update:search-text="(v: string) => (tradesTable.searchText.value = v)"
        @update:filter-state="(v: any) => (tradesTable.filterState.value = v)"
        @reset="tradesTable.reset"
      />
      <table class="trade-table">
        <thead>
          <tr>
            <th v-for="c in tradesTable.columns" :key="c.key"
                :class="{ sortable: c.sortable }"
                @click="c.sortable && tradesTable.toggleSort(c.key)">
              {{ c.label }}
              <span v-if="tradesTable.sortKey.value === c.key">{{ tradesTable.sortDir.value === 'asc' ? '▲' : '▼' }}</span>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="t in tradesTable.pagedRows.value" :key="t.id">
            <td style="font-size:12px;color:var(--ink-faint)">{{ t.bar_time?.replace('T', ' ') }}</td>
            <td><span class="strategy-badge">{{ t.strategy_name || `#${t.strategy_id}` }}</span></td>
            <td>
              <span style="font-size:12px">{{ t.trade_type === 'SPLIT' ? '公司行为 · 送转' : (t.signal_name || '—') }}</span>
              <span v-if="t.signal_type" class="signal-badge">{{ signalTypeLabel(t.signal_type) }}</span>
            </td>
            <td :class="t.trade_type === 'BUY' ? 'text-green' : (t.trade_type === 'SELL' ? 'text-red' : '')">{{ tradeTypeLabel(t.trade_type) }}</td>
            <td>{{ t.stock_code }}</td>
            <td>{{ fmtQty(t.quantity) }}</td>
            <td>{{ fmtPrice(t.price) }}</td>
            <td>{{ fmtMoney(t.amount) }}</td>
            <td>{{ fmtMoney(t.commission) }}</td>
            <td>{{ fmtMoney(t.stamp_duty) }}</td>
            <td>{{ fmtMoney(t.transfer_fee) }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="tradesTable.displayedCount.value === 0" class="empty-state"><p>无匹配交易记录</p></div>
      <TablePager
        :page="tradesTable.page.value" :page-size="tradesTable.pageSize.value"
        :total-pages="tradesTable.totalPages.value"
        :displayed-count="tradesTable.displayedCount.value" :total-count="tradesTable.totalCount.value"
        @update:page="tradesTable.setPage" @update:page-size="tradesTable.setPageSize"
      />
    </div>
  </div>

    <!-- 换池稳健性对比 Modal -->
    <div v-if="showCompare" class="modal-overlay modal-lg" @click.self="showCompare = false">
      <div class="modal-content">
        <h3>换池稳健性对比</h3>
        <div class="modal-body">
          <p style="color:var(--ink-soft);font-size:12px;margin:0 0 8px">
            同参数（公式/风控/资金）仅换股票池逐个重跑回测，检验策略是否依赖特定股票池。每次对比分钟级，请耐心等待。
          </p>

          <label>备选股票池</label>
          <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
            <button type="button" class="btn btn-sm" @click="selectRecommended">⭐ 选推荐池</button>
            <button type="button" class="btn btn-sm" @click="compareForm.pool_ids = []">清空</button>
            <span class="form-hint" style="margin-bottom:0">推荐：成长/红利/热点精选（风格差异大，更易检验是否依赖特定池）</span>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:10px;margin-bottom:8px">
            <label v-for="p in pools" :key="p.id" class="compare-pool-opt">
              <input type="checkbox" :value="p.id" v-model="compareForm.pool_ids" />
              {{ p.name }}（{{ p.code }}）
              <span v-if="recommendedPoolIds.includes(p.id)" class="rec-tag">推荐</span>
            </label>
          </div>

          <div class="signal-row">
            <div style="flex:1">
              <label>开始日期</label>
              <input v-model="compareForm.start_date" type="date" />
            </div>
            <div style="flex:1">
              <label>结束日期</label>
              <input v-model="compareForm.end_date" type="date" />
            </div>
          </div>

          <div class="signal-row">
            <div style="flex:1">
              <label>复权模式</label>
              <select class="field-select" v-model="compareForm.dividend_mode">
                <option value="exact">不复权+显式公司行为（默认，对账基准）</option>
                <option value="front">前复权</option>
                <option value="back">后复权</option>
                <option value="dual">信号不复权+后复权记账（历史兼容）</option>
              </select>
            </div>
          </div>

          <div v-if="compareMsg" class="form-hint" style="color:var(--red)">{{ compareMsg }}</div>

          <div v-if="comparing" class="empty-state" style="padding:20px">
            <p>对比运行中（每池分钟级），请勿关闭…</p>
          </div>

          <div v-else-if="compareResult" class="table-container" style="margin-top:8px">
            <table>
              <thead>
                <tr>
                  <th>股票池</th><th>年化</th><th>最大回撤</th><th>Sharpe</th>
                  <th>胜率</th><th>盈亏比</th><th>成交笔数</th><th>仓位利用率</th><th>样本外年化</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="c in compareResult.comparisons" :key="c.pool_id">
                  <td>{{ c.pool_name }}<span v-if="c.status !== 'completed'" class="text-red">（失败）</span></td>
                  <td :class="valueClass(c.metrics?.annual_return)">{{ c.metrics ? pct(c.metrics.annual_return) : '—' }}</td>
                  <td class="text-green">{{ c.metrics ? pct(c.metrics.max_drawdown) : '—' }}</td>
                  <td>{{ c.metrics ? c.metrics.sharpe_ratio?.toFixed(2) : '—' }}</td>
                  <td>{{ c.metrics ? pct(c.metrics.win_rate) : '—' }}</td>
                  <td>{{ c.metrics ? c.metrics.profit_factor?.toFixed(2) : '—' }}</td>
                  <td>{{ c.metrics?.total_trades ?? '—' }}</td>
                  <td>{{ c.metrics ? pct(c.metrics.avg_position_utilization) : '—' }}</td>
                  <td :class="valueClass(c.robustness?.oos?.out_of_sample?.cagr)">{{ compareOosCagr(c) }}</td>
                </tr>
              </tbody>
            </table>
            <p class="ca-note">各池年化/回撤接近 → 策略不依赖特定池；差异大 → 结果需谨慎。样本外年化越低说明近期 alpha 衰减越明显。</p>
          </div>
        </div>

        <div class="modal-actions">
          <button @click="submitCompare" class="btn btn-primary" :disabled="comparing || !pools.length">
            {{ comparing ? '对比中...' : '开始对比' }}
          </button>
          <button @click="showCompare = false" class="btn" :disabled="comparing">关闭</button>
        </div>
      </div>
    </div>
</template>

<style scoped>
/* 分钟级口径提示：标注回测与实盘不等价、绑定不继承。
   2026-12-25：改为「一行摘要条 + 可展开正文」，与实盘页提示条同形态，正文默认不占版面。 */
.minute-parity-note {
  padding: 6px 12px;
  margin-bottom: 12px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--ink-soft);
  border-left: 4px solid var(--amber, #d48806);
  background: rgba(212, 136, 6, 0.08);
}
/* 摘要行：只有「提示 + 标题 + 类别 + 展开」一行，窄屏允许换行但不挤控件 */
.minute-parity-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}
.minute-parity-label { font-weight: 600; color: var(--ink-soft); }
.minute-parity-bar strong { font-weight: 600; color: var(--ink); }
.minute-parity-tag { flex: 0 0 auto; }
.minute-parity-toggle { margin-left: auto; }
/* 展开态：摘要与正文之间用一条细线分隔，收起态保持纯一行 */
.minute-parity-note.is-open .minute-parity-bar {
  padding-bottom: 6px;
  border-bottom: 1px solid var(--line);
}
.minute-parity-body { margin-top: 6px; }
.minute-parity-body p { margin: 4px 0 0; }
.minute-parity-body ol { margin: 4px 0 0; padding-left: 18px; }
.minute-parity-body li { margin-top: 2px; }
.minute-parity-note strong { color: var(--ink); }
/* 弹窗内版本：更紧凑，与表单栅格留白一致 */
.minute-parity-note--form {
  margin: 2px 0 10px;
  padding: 8px 12px;
  font-size: 11.5px;
  line-height: 1.55;
}
.minute-parity-note--form strong { display: block; margin-bottom: 4px; }
.minute-parity-note--form p { margin: 0; }
.report-page {
  max-width: 1400px;
  margin: 0 auto;
}
.report-header {
  text-align: center;
  margin-bottom: 24px;
  position: relative;
}
.back-link {
  position: absolute;
  left: 0;
  top: 0;
  text-decoration: none;
}
.signal-preflight-banner {
  margin: 0 0 20px;
  padding: 12px 16px;
  border-left: 3px solid var(--warn);
  background: var(--warn-wash);
}
.signal-preflight-banner .spb-title {
  color: var(--warn);
  font-weight: 700;
  margin-bottom: 6px;
}
.signal-preflight-banner .spb-title span {
  font-weight: 400;
  font-size: 12px;
  color: var(--ink-soft);
  margin-left: 6px;
}
.signal-preflight-banner .spb-list {
  margin: 0;
  padding-left: 20px;
  color: var(--ink);
  font-size: 13px;
  line-height: 1.7;
}
.report-header h1 {
  margin: 0;
  font-size: 22px;
  font-weight: 600;
  color: var(--ink);
}
.subtitle {
  margin: 6px 0 0;
  font-size: 13px;
  color: var(--ink-soft);
}
/* 口径摘要卡（2026-12-26 重排）：两行分组等宽网格，键/值上下分层，避免标记混排换行错乱 */
.caliber-panel {
  max-width: 1180px;
  margin: 12px auto 0;
  padding: 10px 14px;
  text-align: left;
  background: var(--bg-soft);
  border: 1px solid var(--line);
  border-radius: 6px;
}
.caliber-panel-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  margin-bottom: 8px;
}
.caliber-panel-title { font-size: 12px; font-weight: 700; color: var(--ink); }
.caliber-panel-sub { font-size: 11px; color: var(--ink-faint); }
.caliber-row { display: flex; align-items: stretch; gap: 12px; }
.caliber-row + .caliber-row {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--line);
}
.caliber-row-label {
  flex: 0 0 84px;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-soft);
  white-space: nowrap;
}
.caliber-row-grid { flex: 1; display: grid; gap: 8px; min-width: 0; }
.caliber-row-grid--4 { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.caliber-row-grid--3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
/* 新旧口径结果不可混看 */
.caliber-tag {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  padding: 6px 10px;
  border-radius: 5px;
  font-size: 12px;
  line-height: 1.45;
  border: 1px solid transparent;
  cursor: help;
}
.caliber-key { font-size: 11px; font-weight: 600; color: var(--ink-soft); }
.caliber-val { color: inherit; font-weight: 600; overflow-wrap: anywhere; }
.caliber-val em { font-style: normal; font-weight: 400; margin-left: 4px; opacity: .9; }
.caliber-tag.caliber-new {
  color: var(--green);
  background: var(--green-wash);
  border-color: var(--green);
}
.caliber-tag.caliber-old {
  color: var(--gold);
  background: var(--gold-wash);
  border-color: var(--gold);
}
.caliber-warn {
  margin: 8px auto 0;
  max-width: 1180px;
  font-size: 12px;
  color: var(--gold);
}

/* 区块标题 */
.section-title {
  font-size: 16px;
  font-weight: 600;
  color: var(--ink);
  margin: 24px 0 14px;
  padding-bottom: 8px;
  border-bottom: 2px solid var(--accent);
  display: flex;
  align-items: center;
  gap: 10px;
}
.section-title::before {
  content: '';
  width: 4px;
  height: 18px;
  background: linear-gradient(180deg, var(--accent), var(--accent));
  border-radius: 2px;
}

/* 关键指标摘要 */
.summary-section {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 16px;
  margin-bottom: 8px;
}
.summary-card {
  background: var(--card-bg);
  border-radius: 10px;
  padding: 16px;
  border-left: 4px solid var(--accent);
  box-shadow: var(--shadow-sm);
}
.summary-card .title { font-size: 12px; color: var(--ink-soft); margin-bottom: 6px; }
.summary-card .value { font-size: 22px; font-weight: 700; color: var(--ink); }
.summary-card.positive { border-left-color: var(--red); } /* 正收益 → 红（A股红涨绿跌） */
.summary-card.danger { border-left-color: var(--red); }   /* 最大回撤 → 风险警示红，保持不变 */

/* 整体表现 8 渐变卡 */
.stats-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 14px;
  margin-bottom: 8px;
}
.stat-card {
  background: linear-gradient(135deg, var(--accent) 0%, var(--accent) 100%);
  border-radius: 10px;
  padding: 18px 12px;
  color: var(--card-bg);
  text-align: center;
  transition: transform 0.25s, box-shadow 0.25s;
}
.stat-card:hover {
  transform: translateY(-2px);
  box-shadow: 0 8px 20px var(--accent-glow);
}
.stat-card .value { font-size: 22px; font-weight: 700; }
.stat-card .label { font-size: 12px; opacity: 0.9; margin-top: 6px; }
.stat-card.clickable { cursor: pointer; }

/* 策略对比 */
.strategy-comparison {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: 16px;
  margin-bottom: 8px;
}
.strategy-card {
  background: var(--chart-bg);
  border-radius: var(--radius);
  padding: 16px;
  border: 1px solid var(--line);
}
.strategy-card.portfolio-card {
  border: 2px solid var(--accent);
  background: linear-gradient(135deg, var(--chart-bg) 0%, var(--accent-light) 100%);
}
.strategy-card h3 {
  margin: 0 0 12px;
  font-size: 14px;
  color: var(--ink);
}
.risk-metrics {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 6px;
}
.metric-row {
  display: flex;
  justify-content: space-between;
  padding: 5px 10px;
  background: var(--card-bg);
  border-radius: var(--radius);
  font-size: 12px;
}
.metric-label { color: var(--ink-soft); }
.metric-row span:last-child { font-weight: 600; }
/* 指标分组标题（基准相对/磨损与仓位/持仓结构/路径质量），跨两列 */
.metric-group {
  grid-column: 1 / -1;
  margin-top: 6px;
  padding: 3px 10px;
  font-size: 12px;
  font-weight: 700;
  color: var(--ink-soft);
  border-left: 3px solid var(--accent);
  background: var(--accent-light);
  border-radius: 3px;
}
/* 增强A：缺失指标原因提示 */
.metric-missing-note {
  margin-top: 10px;
  padding: 8px 12px;
  background: var(--gold-wash);
  border-left: 3px solid var(--gold);
  border-radius: 4px;
  font-size: 12px;
}
.note-line {
  margin: 4px 0;
  color: var(--gold);
  line-height: 1.5;
}
/* 策略级收益贡献主口径（2026-12-26）与分账口径辅助视图 */
.strategy-contrib-block {
  display: grid;
  grid-template-columns: 1fr;
  gap: 5px;
  padding: 10px;
  border: 1px solid var(--line);
  border-left: 3px solid var(--accent);
  border-radius: var(--radius);
  background: var(--card-bg);
  margin-bottom: 10px;
}
.contrib-title {
  font-size: 12px;
  font-weight: 700;
  color: var(--accent);
}
.overdraft-warn {
  margin-bottom: 10px;
  padding: 8px 10px;
  background: var(--gold-wash);
  border-left: 3px solid var(--gold);
  border-radius: 4px;
  font-size: 12px;
  color: var(--gold);
  line-height: 1.5;
}
.ledger-details {
  font-size: 12px;
}
.ledger-details > summary {
  cursor: pointer;
  color: var(--ink-soft);
  padding: 4px 0;
  user-select: none;
}
.ledger-details .risk-metrics { margin-top: 8px; }
.strategy-contrib-note {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin: -4px 0 8px;
}
.ledger-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  color: var(--ink);
}

/* 稳健性体检紧凑布局：半年矩阵 + 滚动分布 两栏并排 */
.rb-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
  align-items: start;
}
@media (max-width: 1200px) {
  .rb-grid { grid-template-columns: 1fr; }
}

.text-green { color: var(--green); font-weight: 600; }
.text-red { color: var(--red); font-weight: 600; }
.text-orange { color: var(--gold); font-weight: 600; }
.text-blue { color: var(--accent); font-weight: 600; }
/* 双口径/回撤/审计表的配色图例：与表内强调色同源，说明「红=正、绿=负、金=风险/关注」 */
.caliber-legend {
  display: inline-block;
  margin-left: 8px;
  padding-left: 8px;
  border-left: 2px solid var(--line-strong);
  color: var(--ink-faint);
  font-size: 11px;
  font-weight: 400;
}

/* 图表 */
.chart-box {
  background: var(--chart-bg);
  border-radius: var(--radius);
  padding: 16px;
  margin-bottom: 8px;
}
.chart-container {
  width: 100%;
  height: 380px;
}

/* 交易明细表 */
.table-container {
  background: var(--chart-bg);
  border-radius: var(--radius);
  padding: 16px;
  overflow-x: auto;
}
/* 箱线图配套统计表：紧贴图表下方（chart-box margin-bottom 8px → 负间距视觉成组） */
.box-stat-wrap { margin: -2px 0 8px; padding: 10px 16px; }
.box-stat-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.box-stat-table th {
  padding: 6px 10px;
  text-align: left;
  color: var(--ink-faint);
  font-weight: 600;
  font-size: 11px;
  letter-spacing: .08em;
  border-bottom: 1px solid var(--line);
  white-space: nowrap;
}
.box-stat-table td {
  padding: 6px 10px;
  border-bottom: 1px solid var(--line);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.box-stat-table tbody tr:last-child td { border-bottom: none; }
.box-stat-table tfoot td { font-weight: 600; border-top: 1px solid var(--line); border-bottom: none; }
.box-stat-table .num { text-align: right; font-family: var(--font-mono); }
.trade-table {
  width: 100%;
  border-collapse: collapse;
}
.trade-table th {
  padding: 10px 12px;
  text-align: left;
  background: linear-gradient(135deg, var(--accent), var(--accent));
  color: var(--card-bg);
  font-weight: 600;
  font-size: 12px;
  white-space: nowrap;
}
.trade-table td {
  padding: 9px 12px;
  border-bottom: 1px solid var(--line);
  font-size: 12px;
}
.trade-table tr:hover { background: var(--line); }
/* 三方向汇总表：固定列宽 + 表头与数字同侧右对齐，避免表头左对齐、数字右对齐
   造成「列没对齐」的观感（本表只有 5 列，复用 11 列成交表的默认宽度会更明显）。 */
.gate-sum-table { table-layout: fixed; }
.gate-sum-table th.num { text-align: right; }
.gate-sum-table td:first-child { white-space: normal; }
/* 勾稽自检：结果列禁止换行（「需复核」「重点复核」不再被拆成两行），
   并对需要关注的结果做颜色强调；列宽固定，避免说明列挤占结果列。 */
.recon-table { table-layout: fixed; }
.recon-table th.recon-result-th { white-space: nowrap; }
.recon-table td.recon-result { white-space: nowrap; font-weight: 600; }
.recon-table td.recon-result.is-pass { color: inherit; font-weight: 500; }
.recon-table td.recon-result.is-none { color: var(--ink-soft); font-weight: 500; }
.recon-table td.recon-result.is-warn { color: var(--gold); }
.recon-table td.recon-result.is-fail { color: var(--red); }
.strategy-badge {
  display: inline-block;
  padding: 2px 10px;
  border-radius: 10px;
  font-size: 11px;
  font-weight: 600;
  background: var(--accent-light);
  color: var(--accent);
}
.signal-badge {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 8px;
  border-radius: 10px;
  font-size: 11px;
  font-weight: 600;
  background: var(--hover-bg);
  color: var(--ink-soft);
}

/* 风控与拦截统计 */
.title-hint {
  font-size: 12px;
  font-weight: 400;
  color: var(--ink-faint);
  margin-left: 6px;
}
.decision-table {
  width: 100%;
  border-collapse: collapse;
}
.decision-table th {
  padding: 10px 12px;
  text-align: left;
  background: linear-gradient(135deg, var(--accent), var(--accent));
  color: var(--card-bg);
  font-weight: 600;
  font-size: 12px;
  white-space: nowrap;
}
.decision-table td {
  padding: 9px 12px;
  border-bottom: 1px solid var(--line);
  font-size: 12px;
  white-space: nowrap;
}
.decision-row { cursor: pointer; }
.decision-row:hover { background: var(--accent-light); }
.decision-row.active { background: var(--accent-light); }
.decision-row.active td { font-weight: 600; }
.gate-code {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 4px;
  background: var(--hover-bg);
  color: var(--ink-faint);
  font-size: 11px;
  font-weight: 400;
}
.param-name { color: var(--accent); font-family: monospace; }
.decision-table .num, .trade-table .num { text-align: right; }
.strong { font-weight: 700; color: var(--red); }
.decision-table .time, .trade-table .time { color: var(--ink-soft); font-size: 11px; }
.trade-table .msg { white-space: normal; color: var(--ink-soft); min-width: 180px; }
.drill-box { margin-top: 12px; border: 2px solid var(--accent); }
.drill-head {
  font-size: 13px;
  font-weight: 600;
  color: var(--accent);
  margin-bottom: 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.drill-close { cursor: pointer; color: var(--ink-faint); font-weight: 400; font-size: 12px; }
.drill-close:hover { color: var(--red); }

.ca-section { scroll-margin-top: 16px; }
.ca-header { cursor: pointer; user-select: none; justify-content: space-between; }
.ca-header:hover { color: var(--accent); }
.ca-caret {
  font-size: 11px;
  color: var(--ink-soft);
  transition: transform .2s ease;
  margin-left: 8px;
  /* 箭头本身是独立点击热区：字形只有 ~11px，命中区过小会让用户以为"点箭头没反应"；
     position/z-index 保证它在任何滚动/图表元素之上可被命中。 */
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 4px;
  cursor: pointer;
  position: relative;
  z-index: 1;
  flex: 0 0 auto;
}
.ca-caret:hover { color: var(--accent); }
.ca-caret.open { transform: rotate(90deg); }
/* 资金池只读专题折叠头：标题+箭头靠左，说明靠右（独立类名，避免与危机Alpha 的 .ca-header 测试/样式串） */
.capital-pool-section { margin-top: 20px; }
.capital-pool-header { cursor: pointer; user-select: none; justify-content: flex-start; flex-wrap: wrap; gap: 0; }
.capital-pool-header:hover { color: var(--accent); }
.capital-pool-caret {
  font-size: 11px; color: var(--ink-soft); transition: transform .2s ease;
  margin-left: 8px; display: inline-flex; align-items: center; justify-content: center;
  width: 22px; height: 22px; border-radius: 4px; cursor: pointer;
  position: relative; z-index: 1; flex: 0 0 auto;
}
.capital-pool-caret.open { transform: rotate(90deg); }
.capital-pool-hint { margin-left: auto; font-size: 12px; font-weight: 400; color: var(--ink-soft); }
/* 摘要横幅：浅色卡 + 蓝色左边条，与持续性检验判定卡同族。原深黑横幅（#0b0b0b）
   在浅色主题下对比突兀、12px/85% 透明度让关键数字发糊，废弃深色方案后
   按钮/状态/告警直接沿用全局 .btn/.ca-status/.ca-msg/.ca-warn 主题色。 */
.ca-banner {
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
  border-radius: 12px;
  padding: 16px 20px;
  color: var(--ink);
  margin-bottom: 10px;
}
/* 持续性检验判定卡：浅底 + 分信号着色。判定色与涨跌红绿解耦（全站涨跌=正红负绿），
   蓝=原始净值未见三重共振/风格观察特征、金=信号混合、红=疑似衰减、灰=未评估。 */
.p-verdict {
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-left: 4px solid var(--ink-faint);
  border-radius: 12px;
  padding: 16px 20px;
  margin-bottom: 10px;
}
.p-verdict.lv-alpha_decay { border-left-color: var(--red); }
.p-verdict.lv-style_pendulum { border-left-color: var(--accent); }
.p-verdict.lv-mixed { border-left-color: var(--gold); }
.p-verdict.lv-stable { border-left-color: var(--accent); }
.p-verdict.lv-insufficient { border-left-color: var(--ink-faint); }
.p-verdict-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.p-verdict-badge {
  font-size: 13px;
  font-weight: 700;
  padding: 3px 12px;
  border-radius: 999px;
  border: 1px solid var(--line);
  color: var(--ink-soft);
  background: transparent;
  white-space: nowrap;
}
.lv-alpha_decay .p-verdict-badge { color: var(--red); border-color: var(--red); background: var(--red-wash); }
.lv-style_pendulum .p-verdict-badge { color: var(--accent); border-color: var(--accent); background: var(--accent-light); }
.lv-mixed .p-verdict-badge { color: var(--gold); border-color: var(--gold); background: var(--gold-wash); }
.lv-stable .p-verdict-badge { color: var(--accent); border-color: var(--accent); background: var(--accent-light); }
.p-verdict-title { font-size: 13px; font-weight: 500; color: var(--ink-soft); }
.p-signals { display: grid; gap: 6px; margin-top: 12px; }
.p-signal {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-radius: 8px;
  background: rgba(127,127,127,.07);
  font-size: 12.5px;
}
.p-signal-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ink-faint); flex: none; }
.p-signal-label { font-weight: 700; color: var(--ink); min-width: 88px; }
.p-signal-detail {
  flex: 1;
  color: var(--ink-soft);
  font-variant-numeric: tabular-nums;
  line-height: 1.5;
}
.p-signal-word {
  font-weight: 700;
  padding: 1px 10px;
  border-radius: 999px;
  background: rgba(127,127,127,.1);
  color: var(--ink-soft);
  white-space: nowrap;
}
.p-signal.st-bad .p-signal-dot { background: var(--red); }
.p-signal.st-bad .p-signal-word { color: var(--red); background: var(--red-wash); }
.p-signal.st-mixed .p-signal-dot { background: var(--gold); }
.p-signal.st-mixed .p-signal-word { color: var(--gold); background: var(--gold-wash); }
.p-signal.st-good .p-signal-dot { background: var(--accent); }
.p-signal.st-good .p-signal-word { color: var(--accent); background: var(--accent-light); }
.p-signal.st-na .p-signal-word { color: var(--ink-faint); background: var(--hover-bg); }
.p-reasons { margin: 10px 0 0 18px; font-size: 12.5px; color: var(--ink-soft); line-height: 1.6; }
.p-verdict-caveat { margin-top: 10px; font-size: 12px; color: var(--ink-faint); line-height: 1.6; }
.p-verdict-foot {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 10px;
  font-size: 12px;
  color: var(--ink-soft);
}
.p-verdict-foot .p-warn { color: var(--gold); }
.p-verdict-foot .p-msg { color: var(--ink-soft); }
.p-verdict-foot .p-msg-warn { color: var(--red); }
.p-bench-pick { display: inline-flex; align-items: center; gap: 6px; }
@media (max-width: 720px) {
  .p-signal { flex-wrap: wrap; }
  .p-signal-detail { flex-basis: 100%; }
}
/* 分年度超额矩阵：主基准列高亮（判定口径） */
.p-main-label { font-weight: 700; }
.p-main-cell { background: var(--accent-light); font-weight: 600; }
.ca-banner .t { font-size: 20px; font-weight: 800; }
.ca-banner .d { font-size: 12px; opacity: .85; margin-top: 6px; }
.score-card {
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 16px 20px;
  margin-bottom: 12px;
}
.score-header { display: flex; gap: 16px; align-items: flex-start; }
.score-grade {
  width: 56px; height: 56px; border-radius: var(--radius);
  display: flex; align-items: center; justify-content: center;
  font-size: 28px; font-weight: 800; flex-shrink: 0;
}
.score-grade.grade-a { background: var(--green-wash); color: var(--green); }
.score-grade.grade-b { background: var(--accent-light); color: var(--accent); }
.score-grade.grade-c { background: var(--gold-wash); color: var(--gold); }
.score-grade.grade-d { background: var(--red-wash); color: var(--red); }
.score-info { flex: 1; }
.score-title { font-size: 14px; font-weight: 600; color: var(--ink); }
.score-total { font-size: 20px; font-weight: 800; color: var(--accent); }
.score-confidence { margin-top: 4px; font-size: 12px; color: var(--ink-soft); }
.score-confidence-note { color: var(--gold); }
.score-dims { display: flex; flex-direction: column; flex-wrap: nowrap; gap: 4px; margin-top: 8px; }
.score-dim { display: flex; align-items: center; gap: 8px; font-size: 12px; flex-shrink: 0; }
.dim-label { width: 70px; color: var(--ink-soft); flex-shrink: 0; white-space: nowrap; }
.dim-bar { flex: 1; min-width: 60px; height: 6px; background: var(--hover-bg); border-radius: 3px; overflow: hidden; }
.dim-fill { height: 100%; background: var(--accent); border-radius: 3px; }
.dim-score { width: 48px; text-align: right; color: var(--ink-faint); font-variant-numeric: tabular-nums; flex-shrink: 0; }
.score-summary { margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--line); }
.score-summary p { margin: 3px 0; font-size: 12.5px; line-height: 1.5; }
.summary-highlight { color: var(--green); }
.summary-issue { color: var(--gold); }
.summary-suggestion { color: var(--accent); }

.ca-hit-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin: 14px 0 10px;
}
.ca-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 12px;
  margin: 14px 0 10px;
}
.ca-kpi {
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 16px 10px;
  text-align: center;
}
.ca-kpi .v { font-size: 26px; font-weight: 800; }
.ca-kpi .l { font-size: 13px; color: var(--ink-soft); margin-top: 6px; }
.ca-kpi .s { font-size: 11px; color: var(--ink-faint); margin-top: 4px; }
.ca-status {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 12px;
  color: var(--ink-soft);
  margin-bottom: 10px;
}
.ca-msg { font-size: 12px; color: var(--ink); }
.ca-warn { color: var(--red); font-weight: 700; }
.ca-sub { font-size: 14px; font-weight: 700; color: var(--ink); margin: 14px 0 8px; }
.ca-note { font-size: 12px; color: var(--ink-soft); margin: 6px 0 10px; }
.ca-tags { margin: 10px 0; }
.ca-tag {
  display: inline-block;
  border-radius: 14px;
  padding: 5px 14px;
  font-size: 13px;
  font-weight: 700;
  color: var(--card-bg);
  margin-right: 8px;
}
.ca-chart { width: 100%; min-height: 400px; }

/* 分页 */
.pagination {
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 14px;
  margin-top: 14px;
}
.page-btn {
  padding: 6px 16px;
  background: var(--accent);
  color: var(--card-bg);
  border: none;
  border-radius: 5px;
  cursor: pointer;
  font-size: 13px;
}
.page-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.page-info { font-size: 13px; color: var(--ink-soft); }

/* 响应式 */
@media (max-width: 1200px) {
  .stats-grid { grid-template-columns: repeat(3, 1fr); }
  .summary-section { grid-template-columns: repeat(2, 1fr); }
  .ca-kpi-grid { grid-template-columns: repeat(2, 1fr); }
}
/* 断点统一为 760：与 Dashboard 通道卡、全局弹窗/指标卡同一档，避免 761-767px 空档 */
@media (max-width: 760px) {
  .stats-grid { grid-template-columns: repeat(2, 1fr); }
  .summary-section { grid-template-columns: 1fr; }
  .risk-metrics { grid-template-columns: 1fr; }
  .ca-kpi-grid { grid-template-columns: 1fr; }
  .caliber-row { flex-direction: column; gap: 6px; }
  .caliber-row-label { justify-content: flex-start; flex: none; }
  .caliber-row-grid--4, .caliber-row-grid--3 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
/* 小尺寸笔记本（1366×768 / 1280×720，125% 缩放后可视宽约 1093px）：
   报告页不再限宽居中留白，标题区左对齐避免「返回」按钮压住标题 */
@media (max-width: 1180px) {
  .report-page { max-width: 100%; }
  .report-header { text-align: left; padding-top: 4px; }
  .caliber-panel, .caliber-warn { margin-left: 0; }
  .back-link { position: static; display: inline-block; margin-bottom: 8px; }
  .ca-hit-row { grid-template-columns: 1fr; }
  .chart-container { height: 320px; }
}
/* 视口高度不足时收敛图表高度，详情页首屏仍能看到指标而不是只剩一张图 */
@media (max-height: 820px) {
  .chart-container { height: 300px; }
  .ca-chart { min-height: 320px; }
  .report-header { margin-bottom: 16px; }
  .section-title { margin: 18px 0 10px; }
}
/* N3 信号回放摘要：标签列定宽右对齐，分布项用等宽统计块，避免裸 span 文本粘连。
   键（日期/代码）与值（条数）分列对齐，前 20 项按固定间距换行。 */
.replay-summary table td { vertical-align: top; padding: 6px 10px; }
.replay-summary .rs-label {
  width: 118px; min-width: 118px; text-align: right;
  color: var(--ink-soft); font-weight: 600; white-space: nowrap;
}
.replay-summary .rs-num { font-variant-numeric: tabular-nums; font-weight: 600; }
.replay-summary .rs-chips { display: flex; flex-wrap: wrap; gap: 6px 8px; }
.replay-summary .rs-chip {
  display: inline-flex; align-items: center; gap: 10px;
  padding: 3px 9px; border: 1px solid var(--line); border-radius: 5px;
  font-size: 12px; font-variant-numeric: tabular-nums; white-space: nowrap;
}
.replay-summary .rs-key { color: var(--ink-soft); }
.replay-summary .rs-code { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
.replay-summary .rs-val { min-width: 22px; text-align: right; font-weight: 700; color: var(--ink); }
.replay-summary .rs-empty { color: var(--ink-soft); }
/* 成交模型统计（每日参与率 + 跨日累积）：与数据质量/验证结论卡同风格 */
.participation-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.participation-title { font-weight: 600; font-size: 14px; }
.participation-sub { font-size: 12px; color: var(--ink-soft); }
.participation-section {
  margin: 12px 0 6px; font-size: 12px; font-weight: 600; color: var(--ink-soft);
  padding-bottom: 4px; border-bottom: 1px solid var(--line);
}
.participation-row { display: flex; flex-wrap: wrap; gap: 6px 20px; font-size: 13px; }
.participation-row > span { font-variant-numeric: tabular-nums; }
.participation-row > span em {
  font-style: normal; margin-left: 4px; font-size: 11.5px; color: var(--ink-faint);
}
.participation-row--warn { margin-top: 8px; color: var(--gold); }
.participation-table { margin-top: 4px; }
.participation-table td, .participation-table th { font-variant-numeric: tabular-nums; }
/* 回测续跑弹窗：定宽两列键值卡 + 行内日期控件。
   全局 .modal-content input{width:100%} 会把日期输入撑满整行，挤得「到今天」按钮竖排；
   独立作用域仅作用于续跑弹窗，不影响其他弹窗与回放摘要 .rs-label。 */
.resume-modal .modal-content { width: min(600px, 100%); }
.resume-modal .rs-head {
  display: flex; align-items: baseline; justify-content: space-between; gap: 10px;
  padding-bottom: 10px; border-bottom: 1px solid var(--line);
}
.resume-modal .rs-head h3 { margin: 0; }
.resume-modal .rs-sub { font-size: 12px; color: var(--ink-soft); white-space: nowrap; }
.resume-modal .rs-card {
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--hover-bg); padding: 6px 14px 10px; margin-bottom: 14px;
}
.resume-modal .rs-card-title {
  font-size: 12px; font-weight: 600; color: var(--ink-soft); padding: 4px 0 2px;
}
.resume-modal .rs-kv { width: 100%; border-collapse: collapse; font-size: 13px; }
.resume-modal .rs-kv th, .resume-modal .rs-kv td {
  padding: 7px 0; border-top: 1px solid var(--line);
  text-align: left; vertical-align: top; line-height: 1.55;
}
.resume-modal .rs-kv tr:first-child th, .resume-modal .rs-kv tr:first-child td { border-top: none; }
.resume-modal .rs-kv th {
  width: 96px; white-space: nowrap; color: var(--ink-soft);
  font-weight: 500; padding-right: 12px;
}
.resume-modal .rs-kv td { color: var(--ink); font-variant-numeric: tabular-nums; }
.resume-modal .rs-tag {
  display: inline-block; margin-left: 8px; padding: 1px 6px;
  border: 1px solid var(--line); border-radius: 4px;
  font-size: 11px; color: var(--ink-soft); vertical-align: 1px;
}
.resume-modal .rs-hint { margin-left: 8px; font-size: 12px; color: var(--ink-soft); }
.resume-modal .rs-end { display: flex; align-items: center; gap: 10px; padding: 2px 0; }
.resume-modal .rs-end > label {
  margin: 0; flex: 0 0 auto; white-space: nowrap;
  font-size: 13px; font-weight: 500; color: var(--ink-soft);
}
.resume-modal .rs-end > input[type=date] {
  flex: 1 1 auto; min-width: 0; width: auto; margin: 0;
}
.resume-modal .rs-end > .btn { flex: 0 0 auto; white-space: nowrap; }
.resume-modal .rs-note {
  margin: 12px 0; padding: 9px 12px; border-radius: var(--radius);
  background: var(--hover-bg); font-size: 12px; line-height: 1.7; color: var(--ink-soft);
}
.resume-modal .rs-alert {
  margin: 10px 0; padding: 9px 12px; border-radius: var(--radius);
  background: var(--hover-bg); font-size: 13px; line-height: 1.6;
}
.resume-modal .rs-alert--err { color: var(--red); }
.resume-modal .rs-alert--ok { color: var(--green); }
.resume-modal .rs-loading { padding: 16px 0; color: var(--ink-soft); font-size: 13px; }
.resume-modal .rs-progress {
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--hover-bg); padding: 10px 14px; margin: 12px 0;
}
.resume-modal .rs-progress-head {
  display: flex; justify-content: space-between; align-items: baseline;
  font-size: 13px; font-weight: 600; color: var(--ink);
}
.resume-modal .rs-progress-elapsed {
  font-size: 12px; font-weight: 500; color: var(--ink-soft);
  font-variant-numeric: tabular-nums;
}
.resume-modal .rs-progress-sub { margin-top: 4px; font-size: 12px; color: var(--ink-soft); }
/* 回测执行进度浮卡：不铺全屏遮罩，等待期间其它栏目/按钮均可正常点击 */
.run-progress-dock {
  position: fixed; right: 20px; bottom: 20px; z-index: 1200;
  width: 380px; max-width: calc(100vw - 32px);
  background: var(--card-bg); border: 1px solid var(--border);
  border-radius: var(--radius); padding: 16px 18px;
  box-shadow: var(--shadow-pop);
}
.run-progress-dock .rp-head {
  display: flex; justify-content: space-between; align-items: baseline; gap: 12px;
  margin: 12px 0 8px; font-size: 13px; font-weight: 600; color: var(--ink);
  font-variant-numeric: tabular-nums;
}
.run-progress-dock .rp-bar {
  height: 10px; border-radius: 6px; background: var(--hover-bg);
  border: 1px solid var(--line); overflow: hidden;
}
.run-progress-dock .rp-bar-fill {
  height: 100%; background: var(--primary, var(--blue)); transition: width .4s ease;
}
.run-progress-dock .rp-bar-fill.indeterminate {
  width: 100%; opacity: .55;
  background: linear-gradient(90deg, transparent, var(--primary, var(--blue)), transparent);
  animation: rp-sweep 1.6s linear infinite;
}
@keyframes rp-sweep {
  0% { transform: translateX(-100%); }
  100% { transform: translateX(100%); }
}
.run-progress-dock .rp-meta {
  display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  margin-top: 8px; font-size: 12px; color: var(--ink-soft);
  font-variant-numeric: tabular-nums;
}
.run-progress-dock .modal-actions {
  display: flex; flex-direction: column; align-items: flex-start; gap: 8px;
  margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--border);
}
.resume-modal .rs-stages { list-style: none; margin: 8px 0 0; padding: 0; }
.resume-modal .rs-stage { border-top: 1px solid var(--line); padding: 5px 0; }
.resume-modal .rs-stage:first-child { border-top: none; }
.resume-modal .rs-stage-row { display: flex; align-items: baseline; gap: 8px; font-size: 12px; }
.resume-modal .rs-stage-dot {
  width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto;
  background: var(--ink-soft); opacity: .45; align-self: center;
}
.resume-modal .rs-stage--running .rs-stage-dot { background: var(--accent); opacity: 1; }
.resume-modal .rs-stage--done .rs-stage-dot { background: var(--green); opacity: 1; }
.resume-modal .rs-stage-label { flex: 1 1 auto; color: var(--ink); }
.resume-modal .rs-stage--pending .rs-stage-label,
.resume-modal .rs-stage--skipped .rs-stage-label { color: var(--ink-soft); }
.resume-modal .rs-stage-pct { color: var(--accent); font-variant-numeric: tabular-nums; }
.resume-modal .rs-stage-sec {
  color: var(--ink-soft); font-variant-numeric: tabular-nums;
  min-width: 42px; text-align: right;
}
.resume-modal .rs-stage-state { color: var(--ink-soft); width: 42px; text-align: right; }
.resume-modal .rs-stage-detail { margin: 2px 0 0 15px; font-size: 11px; color: var(--ink-soft); }
.resume-modal .rs-actions {
  display: flex; justify-content: flex-end; gap: 8px;
  margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--line);
}
</style>
