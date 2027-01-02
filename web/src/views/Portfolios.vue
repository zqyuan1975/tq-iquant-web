<script setup lang="ts">
import { ref, onMounted, watch, computed } from 'vue'
import {
  getPortfolios, getPortfolioDetail, createPortfolio, updatePortfolio, deletePortfolio,
  getStockPools, getFormulas,
  getStrategies, createStrategy, updateStrategy, deleteStrategy, takeLastApiWarnings,
  type PortfolioRequest, type StrategyRequest, type StrategyDetail,
  type PortfolioItem, type StockPoolItem, type FormulaItem, type PoolSelectOption,
} from '../api'
import PageHeader from '../components/PageHeader.vue'
import PoolSelect from '../components/PoolSelect.vue'
import PoolMultiSelect from '../components/PoolMultiSelect.vue'
import FieldLabel from '../components/FieldLabel.vue'
import PitCoverageHint from '../components/PitCoverageHint.vue'
import ParameterGuide from '../components/ParameterGuide.vue'
import { BENCHMARKS, DEFAULT_BENCHMARK } from '../utils/benchmarks'
import { MARKET_GATE_ENGINES, MARKET_GATE_MODES, MARKET_GATE_VOTE_MODES } from '../utils/marketGate'

// ===== 数据 =====
const portfolios = ref<PortfolioItem[]>([])
const stockPools = ref<StockPoolItem[]>([])
const formulas = ref<FormulaItem[]>([])
const loading = ref(true)

// 展开的组合 id 集合 + 各组合子策略缓存
const expanded = ref<Set<number>>(new Set())
const strategyCache = ref<Record<number, StrategyDetail[]>>({})

// ===== 组合表单 =====
const showPortfolioForm = ref(false)
const editingPortfolioId = ref<number | null>(null)
const portfolioForm = ref<Record<string, any>>(emptyPortfolioForm())
// 推荐配置按钮点击后的“待保存”提示；真实生效仍需点「确认」
const industryRecommendationApplied = ref(false)
const showGuide = ref(false)
const showStrategyGuide = ref(false)
// 参数设定使用指南（行业门控区上方入口，内联展开）
const showParamGuide = ref(false)

// ===== 子策略表单 =====
const showStrategyForm = ref(false)
const strategyPortfolioId = ref<number | null>(null)  // 当前编辑的子策略所属组合
// 当前编辑组合内是否有子策略开启「不设持仓上限 + 动态等权」：用于标注
// max_holdings 已被新模式覆盖（只影响展示，不影响提交值）
const portfolioHasEqw = ref(false)
function strategyFieldLabel(fld: FieldMeta): string {
  if (!strategyForm.value.unlimited_equal_weight_enabled) return fld.label
  if (['max_positions', 'trend_max_positions'].includes(fld.key)) {
    return `${fld.label}（已被等权模式覆盖）`
  }
  return fld.label
}
function portfolioFieldLabel(fld: FieldMeta): string {
  if (portfolioHasEqw.value && fld.key === 'max_holdings') {
    return `${fld.label}（已被等权模式覆盖）`
  }
  return fld.label
}
/** 子策略弹窗：该字段的说明是否另起一行。
 *  switch（复选框）与 hintBelow（长说明的 select/number）都不与控件同行——
 *  同行会把说明挤成窄条并撑出横向溢出（风控评估周期此前就是这样被裁断的）。 */
function rowHasBelowHint(fld: FieldMeta): boolean {
  return !!fld.hint && (!!fld.hintBelow || fld.type === 'switch')
}
const editingStrategyId = ref<number | null>(null)
const strategyForm = ref<Record<string, any>>(emptyStrategyForm())
// 单仓占比联动：新建/编辑初次打开时处于“自动”态；用户手工改过 single_open_ratio
// 后退出自动态，避免动态计算把用户刻意设定的值覆盖掉。
const singleRatioAuto = ref(true)

// 建议单仓占比 = 资金占比 ÷ 最大持仓（表单里两者都是百分比显示值）。
// 例：资金 100% / 最大持仓 40 → 2.5%；满配时恰好用尽策略资金。
function suggestedSingleRatio(): number | null {
  const cap = num(strategyForm.value.capital_ratio)
  const n = num(strategyForm.value.max_positions)
  if (cap === null || n === null || n <= 0 || cap <= 0) return null
  return Math.round((cap / n) * 1e6) / 1e6  // 百分比数值，如 2.5
}
function applySuggestedSingleRatio() {
  const v = suggestedSingleRatio()
  if (v !== null) {
    strategyForm.value.single_open_ratio = v
    singleRatioAuto.value = true
  }
}
// 不匹配提示：number_of_positions × single_open_ratio 与 capital_ratio 不一致时说明谁生效。
// 只读提示，不拦保存、不改回测/实盘逻辑。
const positionFitHint = computed(() => {
  const cap = num(strategyForm.value.capital_ratio)
  const n = num(strategyForm.value.max_positions)
  const sr = num(strategyForm.value.single_open_ratio)
  if (cap === null || n === null || sr === null || n <= 0 || cap <= 0) return ''
  const projected = n * sr
  if (Math.abs(projected - cap) < 1e-6) {
    return `匹配：${n} 仓 × ${sr}% = ${cap}% 资金占比，满配刚好用尽策略资金。`
  }
  if (projected > cap) {
    return `不匹配：${n} 仓 × ${sr}% = ${projected}% > 资金占比 ${cap}%。回测不拦截也不提示：单仓占比决定每笔金额，最大持仓只限制只数；按 ${sr}% 定量约 ${cap / sr} 只后现金/敞口耗尽，实际到不了 ${n} 只。`
  }
  return `留有余量：${n} 仓 × ${sr}% = ${projected}% < 资金占比 ${cap}%，满配仍有 ${cap - projected}% 资金闲置；回测按单仓占比定量，不会自动放大到资金占比。`
})

// max_positions / capital_ratio 变动时自动重算单仓占比（仅自动态）
watch(
  () => [strategyForm.value.max_positions, strategyForm.value.capital_ratio],
  () => {
    if (!singleRatioAuto.value) return
    const v = suggestedSingleRatio()
    if (v !== null) strategyForm.value.single_open_ratio = v
  },
)

// ===== 枚举 =====
// 周期取 TQ 公式支持 ∩ QMT 桥 xtdata 交集（open-questions Q4）+ C6 三段式：
// 1m/5m/15m/30m/1h 走桥 BarPoller + 边界分发；1d 走 15:05 收盘落定轮次（B 开启时
// 14:50 定信号 + 14:52 bar 开盘价报单）；1w/1mon 走通达信注入（仅周期末）。
// 60m 两端都不认。
const PERIODS = ['1m', '5m', '15m', '30m', '1h', '1d', '1w', '1mon']
// 日线以下周期：实盘按 自有库→快照→原生 三级取数（默认开启）、回测用 TQ 原生 1m，两端不等价（见配置指南第四节）
const MINUTE_PERIODS = ['1m', '5m', '15m', '30m', '1h']
// 基准指数可选集（TQ 指数日线可取，与回测页基准 guard 同集合；默认上证指数）
const BENCHMARK_OPTIONS = BENCHMARKS
const ROLES = [
  { value: 'independent', label: '独立' },
  { value: 'master', label: '主策略' },
  { value: 'slave', label: '从策略' },
]
const TRADING_SESSIONS = [
  { value: 'full', label: '全天' },
  { value: 'am', label: '仅上午' },
  { value: 'pm', label: '仅下午' },
]
const SLAVE_EXIT_MODES = [
  { value: 'independent', label: '独立卖出' },
  { value: 'follow_master', label: '跟随主策略' },
]
const POSITION_SIZINGS = [
  { value: 'dynamic', label: '动态净资产（按当前总净值）' },
  { value: 'fixed', label: '固定名义（按初始资金）' },
]
const DAILY_LOSS_BASES = [
  { value: 'equity', label: '昨日收盘净值（默认，阈值随净值滚动）' },
  { value: 'initial', label: '初始资金（旧口径，阈值恒定）' },
]
// equity_cap 处理模式：cap=只封顶新开仓定量（默认）；distribute=回测日终出金
const EQUITY_CAP_MODES = [
  { value: 'cap', label: '封顶（只限制新开仓定量，默认）' },
  { value: 'distribute', label: '日终出金（仅回测，超上限部分扣现）' },
]
// 回测流动性口径（组合级默认）：same_day_bar=旧行为（成交当根 bar 量，含当日）；
// prev5d_avg=前 5 个交易日日均量（严格不含当日、无前视，与实盘同口径）。
// 回测弹窗里的同名选项为 run 级覆盖，优先于这里的组合默认。
const LIQUIDITY_CALIBERS = [
  { value: 'same_day_bar', label: '成交当日 bar（旧口径，含当日）' },
  { value: 'prev5d_avg', label: '前 5 日均量（严格不含当日，推荐）' },
]
// 自适应滑点分母口径（组合级默认）：与流动性口径独立；默认当日 bar 量
// （日线含当日 → 参与率偏大、冲击偏低），前 5 日均量严格不含当日。
const SLIPPAGE_CALIBERS = [
  { value: 'same_day_bar', label: '成交当日 bar（旧口径，含当日）' },
  { value: 'prev5d_avg', label: '前 5 日均量（严格不含当日，推荐）' },]
// 每日参与率模型的日内成交粒度：5m 读本地 .lc5（默认），1m 读 .lc1
const INTRADAY_GRANULARITIES = [
  { value: '5m', label: '5 分钟（读取 .lc5，默认）' },
  { value: '1m', label: '1 分钟（读取 .lc1）' },
]
// 缺有效分钟切片处置（组合级默认；回测弹窗 run 级显式值优先）
const ZERO_VOLUME_POLICIES = [
  { value: 'fallback_open', label: '按当日开盘价单笔兜底（默认，旧行为）' },
  { value: 'reject', label: '拒绝兜底并顺延残量（可选严格档）' },
]
// sqrt 容量模型 v3 冲击分母口径：前 5 日均量严格不含当日（无前视）
const CAPACITY_VOLUME_CALIBERS = [
  { value: 'prev5d_avg', label: '前 5 日均量（无前视，默认）' },
  { value: 'same_day_bar', label: '当日 bar 量（旧口径，含当日）' },
]
// 行业门控放行模式（默认 off=完全不读取行业数据，行为与旧版逐位一致）
const INDUSTRY_GATE_MODES = [
  { value: 'off', label: '关闭（默认，不读取行业数据）' },
  { value: 'industry_relief', label: 'relief：仅大盘空头时按行业放行多头' },
  { value: 'industry_strict', label: 'strict：常开，行业非多头一律拦' },
]

// 实盘预警调度（alert 半自动）：NULL=跟随默认；rank 与后端 validate_signal_config 同口径
const SIGNAL_FREQUENCIES = ['1m', '5m', '15m', '30m', '1h', '1d', '1w', '1mon']
const SIGNAL_FREQ_RANK: Record<string, number> = {
  '1m': 0, '5m': 1, '15m': 2, '30m': 3, '1h': 4, '1d': 5, '1w': 6, '1mon': 7,
}
const WEEKDAY_LABELS: Record<number, string> = { 1: '周一', 2: '周二', 3: '周三', 4: '周四', 5: '周五' }

// 实盘执行（批次1）：风控/信号执行时点；重下与拆单开关默认关（保守）
const RISK_TIMINGS = [
  { value: 'next_day', label: '次日执行 next_day（对齐回测，默认）' },
  { value: 'immediate', label: '当日执行 immediate（当日确认立即下单）' },
]
// 14:50 提前收盘价复核发现信号反转时的处置档（后端 VALID_REVERSAL_DISPOSITIONS）
// hold=只标记+告警；close_next_open=次日首根 bar 按开盘价减出（默认，当前后端默认值）
const REVERSAL_DISPOSITIONS = [
  { value: 'close_next_open', label: '次日开盘减出（默认）' },
  { value: 'hold', label: '仅标记告警（不自动减仓）' },
]
// 单仓上限处置（等权模式）：只有 alert 一种有效值（只告警，不削仓）。
// force_trim 从未实现（引擎不消费该值、不产生卖单），已从选项移除以免误导；
// 后端字段保留以兼容存量数据，加载时把遗留值归一为 alert。
const CAP_ENFORCEMENTS = [
  { value: 'alert', label: '仅告警（不削仓，默认）' },
]

// 百分比字段集合（后台存小数，前台输入/显示百分比，提交时 ÷100 转回小数）
const PORTFOLIO_RATIO_FIELDS = new Set([
  'max_drawdown', 'daily_loss_limit',
  'buy_commission_rate', 'sell_commission_rate', 'stamp_duty_rate', 'transfer_fee_rate', 'slippage',
  'volume_limit_ratio', 'cash_enhance_position_ratio_threshold',
  'slippage_impact_coef', 'minute_volume_limit_ratio',
  'daily_participation_ratio', 'participation_bar_share',
  // sqrt 容量模型 v3：比例字段（后台存小数，前台输入百分比）
  'capacity_daily_ratio_small', 'capacity_daily_ratio_large',
  'capacity_5d_ratio_small', 'capacity_5d_ratio_large', 'capacity_impact_cap',
  'max_single_position_pct', 'min_cash_reserve_pct',
  'target_utilization',
  'market_gate_bear_reduce_ratio',
  'industry_trail_tighten_ratio', 'industry_bear_reduce_ratio',
])
const STRATEGY_RATIO_FIELDS = new Set([
  'capital_ratio', 'single_open_ratio',
  'stop_loss_ratio', 'take_profit_ratio', 'trailing_stop_ratio',
  'add_position_threshold', 'add_position_ratio', 'reduce_position_ratio',
  'rotation_hysteresis', 'trend_trailing_stop_ratio',
  'max_order_pct_equity', 'single_position_cap_pct',
])

// 后端声明为 `X | None` 的可空数值字段：输入框清空后值为 ''，必须归一为 null，
// 否则 JSON 里是空字符串，pydantic 解析 float/int 失败 → 整个弹窗 422。
// （开关打开但阈值留空是最常见的自然操作，不能因此保存失败）
const NULLABLE_NUMERIC_FIELDS = new Set([
  'equity_cap',
  'max_single_position_pct', 'min_cash_reserve_pct',
  'target_utilization',
  'max_order_amount',
  'max_order_pct_equity',
  // H3 切片增强：笔数/子单最小量/间隔/量占比均可留空，由后端按阈值或成交量推导
  'split_order_count', 'split_order_min_qty',
  'split_order_interval_seconds', 'split_order_volume_pct',
  'cash_enhance_equity_threshold', 'cash_enhance_position_ratio_threshold',
  // 行业门控：留空=不修改（null），避免 Pydantic 422
  'industry_max_per_industry', 'industry_trail_tighten_ratio',
  'industry_bear_reduce_ratio',
  'trend_trailing_stop_ratio', 'trend_max_positions',
  'signal_weekday', 'risk_cooldown_days', 'priority',
  'market_gate_strength_threshold',
  // 实盘分钟级单次可下单量：留空=后端默认 0.10；0=关闭分钟闸门
  'minute_volume_limit_ratio',
  // 固定种子：留空=不写入，后端按默认 20261207 解释（仅 random 档生效）
  'open_rank_seed',
  // sqrt 容量模型 v3：全部可空，留空=不写入（后端按生效默认解析）
  'capacity_impact_k', 'capacity_daily_ratio_small', 'capacity_daily_ratio_large',
  'capacity_5d_ratio_small', 'capacity_5d_ratio_large', 'capacity_large_turnover',
  'capacity_impact_base', 'capacity_impact_cap', 'capacity_slice_ttl_bars',
])
// 前台按 bps 输入、后台按小数存储的字段（与回测弹窗单位保持一致）
const PORTFOLIO_BPS_FIELDS = new Set(['capacity_impact_base'])

// 表单字段元数据：key/名称/一行几个（≤2 保证不溢出）。分组用于弹窗分区。
interface FieldMeta {
  key: string
  label: string
  span?: number
  type: string
  placeholder?: string
  options?: string
  hint?: string
  hintBelow?: boolean  // select/number 也把 hint 渲染成字段下方说明（默认只在 switch/percent 显示）
  /** 消融实测结论标签（文字区分，不依赖颜色） */
  tag?: { text: string; tone: 'good' | 'warn' | 'bad' | 'neutral' }
  /** 标签对应的一句实测依据（消融数字） */
  evidence?: string
  showIf?: string | { key: string; equals: unknown } | ((form: Record<string, any>) => boolean)
}
const PORTFOLIO_GROUPS: { title: string; hint?: string; fields: FieldMeta[] }[] = [
  { title: '基本信息', fields: [
    { key: 'name', label: '名称', span: 2, type: 'text', placeholder: '例如：稳健组合' },
    { key: 'stock_pool_ids', label: '股票池（可多选）', span: 2, type: 'pool-multi-select',
      hint: '可同时选择多个池混合成一个交易域；第一项为主池。开启「时点股票池」后按各池历史成分并集判定当日能否开仓。' },
    { key: 'benchmark_index', label: '基准指数', span: 2, type: 'select', options: 'benchmarks', hint: '用于回测超额与 crisis alpha 对比，同时作为市场多空门控判别基准；默认上证指数（000001.SH），通达信可自动下载日线' },
    { key: 'initial_capital', label: '初始资金（元）', span: 1, type: 'number' },
    { key: 'priority', label: '下单优先级', span: 1, type: 'number', placeholder: '0', hint: '同一 bar 多组合并发时数值越大越先分配资金并下单；0=默认顺序' },
    { key: 'trading_session', label: '交易时段', span: 2, type: 'select', options: 'sessions' },
  ]},
  { title: '风控参数', fields: [
    { key: 'max_drawdown', label: '最大回撤', span: 1, type: 'percent', placeholder: '20' },
    { key: 'daily_loss_limit', label: '日亏损限', span: 1, type: 'percent', placeholder: '5' },
    { key: 'max_holdings', label: '最大持仓数', span: 1, type: 'number', placeholder: '20' },
    { key: 'risk_cooldown_days', label: '风控冷静期（交易日）', span: 2, type: 'number', placeholder: '1', hint: '止损/止盈/移动止损卖出成交后，同一策略同一股票在该天数内禁止新开仓（当日算第 1 天）；0=关闭' },
  ]},
  { title: '交易成本', fields: [
    { key: 'min_commission', label: '最低佣金（元）', span: 1, type: 'number', placeholder: '5' },
    { key: 'buy_commission_rate', label: '买佣金率', span: 1, type: 'percent', placeholder: '0.025' },
    { key: 'sell_commission_rate', label: '卖佣金率', span: 1, type: 'percent', placeholder: '0.025' },
    { key: 'stamp_duty_rate', label: '印花税率', span: 1, type: 'percent', placeholder: '0.05' },
    { key: 'transfer_fee_rate', label: '过户费率', span: 1, type: 'percent', placeholder: '0.001', hint: '买卖双向按成交额计收，A 股现行 0.001%' },
    { key: 'slippage', label: '滑点', span: 1, type: 'percent', placeholder: '0', hint: '按成交额比例的单边滑点成本，0 表示不模拟' },
  ]},
  { title: '执行真实感', fields: [
    { key: 'price_limit_check_enabled', label: '涨跌停校验', span: 1, type: 'switch', hint: '默认开启。回测：涨停买不进/跌停卖不出，延后重试；实盘：下单前拦截并落拒单事件（通达信 TQ / 同花顺生效，QMT/掘金桥无前收数据恒放行）' },
    { key: 'volume_limit_enabled', label: '成交量约束', span: 1, type: 'switch', hint: '默认开启。按 bar 成交量占比封顶' },
    { key: 'adaptive_slippage_enabled', label: '自适应滑点', span: 1, type: 'switch', hint: '默认开启。滑点随订单量占 bar 成交量比例上浮（市场冲击成本）' },
    { key: 'volume_limit_ratio', label: '日线流动性占比', span: 1, type: 'percent', placeholder: '5', showIf: { key: 'volume_limit_enabled', equals: true }, hint: '单笔 ≤ 流动性口径分母 × 本比例。分母口径见下方「回测流动性口径」；实盘固定用前 5 日均量（不含当日）。新建默认 5%。' },
    { key: 'liquidity_caliber', label: '回测流动性口径', span: 2, type: 'select', options: 'liquidityCalibers', hintBelow: true, showIf: { key: 'volume_limit_enabled', equals: true }, hint: '决定回测成交量闸门的分母：旧口径=成交当根 bar 量（含当日，可能与实盘偏差较大）；前 5 日均量=严格不含当日、无前视，与实盘同口径。留旧口径=不启用新口径（改动前行为）。回测弹窗里若显式选择口径，以那次选择为准（run 级覆盖组合默认）。' },
    { key: 'minute_volume_limit_ratio', label: '分钟单次可下单量', span: 1, type: 'percent', placeholder: '4', showIf: { key: 'volume_limit_enabled', equals: true }, hint: '实盘专用：单次提交 ≤ 最近完成 1m bar 成交量 × 本比例。缩掉的差额进当日补单队列，随新 bar 续发。0=关闭分钟闸门（只按日线口径）；留空=跟随日线占比（默认 4%，10% 需显式填写）。' },
    { key: 'slippage_impact_coef', label: '滑点冲击系数', span: 1, type: 'percent', placeholder: '10', showIf: { key: 'adaptive_slippage_enabled', equals: true }, hint: '订单吞掉整根 bar 成交量时冲击 10%，封顶' },
    { key: 'slippage_caliber', label: '滑点分母口径', span: 2, type: 'select', options: 'slippageCalibers', hintBelow: true, showIf: { key: 'adaptive_slippage_enabled', equals: true }, hint: '仅影响自适应滑点的冲击参与率分母，不改成交量闸门。旧口径=成交当根 bar 全天量（日线含当日，分母偏大、冲击偏低）；前 5 日均量=严格不含当日、无前视，与实盘同口径。留旧口径=不启用新口径（改动前行为）。回测弹窗显式选择时以那次为准（run 级覆盖）。' },
  ]},
  { title: '每日参与率（默认关闭）', hint: '仅回测生效，实盘会话不读（实盘按柜台成交回报记账，不走撮合模型）。开启后回测的买入不再按「次日开盘价一次性全额成交」，而是按日内分钟切片逐笔成交：日级参与率是唯一约束（当日累计 ≤ 前 5 个交易日日均量 × 参与率；当日成交量属未来信息，绝不参与当日额度），单根 bar 只吃掉当日剩余额度的一小部分（分摊比例可配）；未成交残量跨交易日累积，超出顺延天数作废并留痕。关闭时（默认）撮合与原行为逐位一致。仅支持单组合回测（多组合会直接报错）。', fields: [
    { key: 'daily_participation_enabled', label: '启用参与率模型（仅回测）', span: 2, type: 'switch', tag: { text: '默认关闭', tone: 'neutral' }, hint: '关闭=完全走原撮合路径（不读分钟文件、不产生参与率事件）。开启后买卖两侧都按参与率模型分批成交（分钟切片逐笔成交、残量跨日累积），卖出额度与买入独立。仅回测生效，实盘会话不读。' },
    { key: 'daily_participation_ratio', label: '日级参与率（仅回测）', span: 1, type: 'percent', placeholder: '10', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '唯一约束：当日累计成交上限 = 该比例 × 前 5 个交易日日均量（不含当日）。默认 10%。仅回测生效，实盘会话不读。' },
    { key: 'participation_bar_share', label: '单根 bar 分摊比例（仅回测）', span: 1, type: 'percent', placeholder: '0.4', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '单根 bar 最多吃掉「当日剩余额度」的比例（日级额度的日内分摊）。注意：实际约束是同一行的均摊项（当日剩余额度 ÷ 剩余 bar 数，5m 约 2.1%），本比例低于 2% 时基本不起作用；单切片占该 bar 自身成交量的比例约等于日级参与率（实测 ratio 10% ⇒ 约 7%~10% ⇒ 冲击约 1%）。仅回测生效，实盘会话不读。' },
    { key: 'participation_bar_volume_factor', label: '单 bar 物理上限 k（仅回测）', span: 1, type: 'number', placeholder: '1', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '单切片 ≤ k × 该 bar 自身成交量（默认 1.0 = 最多吃掉该 bar 全部成交量；0=关闭该物理上限，退回 v2 行为）。超出部分不在该 bar 成交、继续顺延，并落 participation_bar_volume_capped 事件。仅回测生效，实盘会话不读。' },
    { key: 'intraday_granularity', label: '日内成交粒度（仅回测）', span: 1, type: 'select', options: 'intradayGranularities', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '5 分钟（.lc5，默认）/ 1 分钟（.lc1）。该日缺对应分钟文件时退化为「按当日开盘价单笔成交」并在回测告警里列出日期。仅回测生效，实盘会话不读。' },
    { key: 'participation_max_days', label: '残量最大顺延（交易日，仅回测）', span: 1, type: 'number', placeholder: '2', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '按「信号产生后共成交几天」计：1=只在信号次日成交（当日没做完即作废）；2=信号次日 + 再顺延一个交易日（默认）；0=不限（仍受在途单 20 个交易日上限兜底）。只有整日零量（停牌）不计入天数；缺分钟数据的退化日与脏根日按正常交易日计入。仅回测生效，实盘会话不读。' },
    { key: 'participation_min_slice_amount', label: '单笔切片最小金额（元，仅回测）', span: 1, type: 'number', placeholder: '20000', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '低于该金额的切片不切（攒到后续 bar）；剩余量本身不足该金额时一次成交。用途：避免切片过碎被「最低佣金 5 元」把成本打爆。默认 2 万元。仅回测生效，实盘会话不读。' },
    { key: 'participation_zero_volume_policy', label: '缺分钟切片处置（仅回测）', span: 1, type: 'select', options: 'zeroVolumePolicies', showIf: { key: 'daily_participation_enabled', equals: true }, hint: '当日无有效分钟切片时：默认按当日开盘价单笔兜底（旧行为）；选「拒绝兜底」则不按开盘价名义拆单成交，落 participation_zero_volume_reject 事件并把残量顺延（超顺延天数作废）。回测弹窗 run 级显式值优先于本组合默认。仅回测生效，实盘会话不读。' },
  ]},
  { title: '仓位与现金管理', fields: [
    { key: 'position_sizing', label: '仓位模型', span: 2, type: 'select', options: 'positionSizings', hint: '动态=按组合当前总净值分配资金；固定=按初始资金（旧行为）' },
    { key: 'equity_cap', label: '容量上限（元）', span: 2, type: 'number', placeholder: '不设上限', hintBelow: true, showIf: { key: 'position_sizing', equals: 'dynamic' }, hint: '动态仓位的资金封顶：净值超上限后新开仓按 min(总资产, 上限) 定量。只影响新开仓定量，不会强制减仓；可随时改或清空（清空=不设上限）。实盘会话启动时读取一次（内存快照），改完需重启会话才生效。' },
    { key: 'equity_cap_mode', label: '上限处理模式', span: 2, type: 'select', options: 'equityCapModes', hintBelow: true, showIf: { key: 'position_sizing', equals: 'dynamic' }, hint: '封顶=只限制新开仓定量（默认，与旧行为一致）；日终出金=回测每天收盘把「总资产−上限」作为外部流出扣出现金（仅回测模拟，不卖存量持仓，不会强制减仓）。注意：本项仅在回测生效，实盘不读取。' },
    { key: 'max_single_position_pct', label: '单票上限', span: 1, type: 'percent', placeholder: '留空=不限制', hint: '按「买入后该票市值 ÷ 组合总资产」判定，留空或 0 表示不限制。仅实盘生效，回测不读。' },
    { key: 'min_cash_reserve_pct', label: '现金下限', span: 1, type: 'percent', placeholder: '留空=不限制', hint: '按「买入后剩余现金 ÷ 组合总资产」判定，留空或 0 表示不限制。仅实盘生效，回测不读。' },
    { key: 'target_utilization', label: '目标仓位上限', span: 1, type: 'percent', placeholder: '留空=默认 95', hint: '资金池额度推导的目标仓位上限（0–100%，留空=默认 95%）。只用于额度推导上限，不影响下单/回测。' },
    { key: 'daily_loss_basis', label: '日内亏损熔断口径', span: 2, type: 'select', options: 'dailyLossBases', hint: '分母：净值=上一交易日收盘净值（默认，5% 阈值随净值滚动）；初始资金=按 initial_capital 固定阈值（旧口径，净值增长后相对变严）' },
    { key: 'cash_enhance_enabled', label: '现金管理增强（预留）', span: 2, type: 'switch', hint: '命中阈值仅记录决策事件，暂不自动下单' },
    { key: 'cash_enhance_equity_threshold', label: '净资产阈值（元）', span: 1, type: 'number', showIf: { key: 'cash_enhance_enabled', equals: true } },
    { key: 'cash_enhance_position_ratio_threshold', label: '仓位占比阈值', span: 1, type: 'percent', placeholder: '30', showIf: { key: 'cash_enhance_enabled', equals: true } },
  ]},
  { title: '市场多空门控', hint: '基准指数空头时禁止开仓/加仓，持仓不强平；回测/实盘同口径（同一判别内核）。配置在实盘会话启动时读取一次，运行中修改需停止再启动。', fields: [
    { key: 'market_gate_enabled', label: '启用门控', span: 2, type: 'switch', hint: '空头状态拦截 OPEN/ADD；CLOSE/REDUCE/止损/止盈/移动止损不受影响；未定状态放行' },
    { key: 'market_gate_engine', label: '判别引擎', span: 2, type: 'select', options: 'gateEngines', showIf: (f: Record<string, any>) => !!f.market_gate_enabled, hint: 'python=内置公式（回测/实盘均可用）；tdx=通达信客户端公式库（按公式名取状态列）' },
    { key: 'market_gate_formula_name', label: '通达信公式名', span: 2, type: 'text', placeholder: '留空=TQGATE', showIf: (f: Record<string, any>) => !!f.market_gate_enabled && f.market_gate_engine === 'tdx', hint: '仅判别引擎=通达信时生效，留空使用默认公式名 TQGATE' },
    { key: 'market_gate_indices', label: '投票指数列表', span: 2, type: 'text', placeholder: '留空=仅基准指数，如 000300.SH,000985.CSI', showIf: (f: Record<string, any>) => !!f.market_gate_enabled, hint: '逗号分隔的指数代码；留空=只用组合基准指数（旧语义）。每个指数独立判 M 状态后按投票模式聚合。' },
    { key: 'market_gate_vote_mode', label: '投票模式', span: 2, type: 'select', options: 'gateVoteModes', showIf: (f: Record<string, any>) => !!f.market_gate_enabled, hint: '任一空头即拦（默认，与单指数旧语义一致）/ 过半 / 全部空头才拦' },
    { key: 'market_gate_strength_threshold', label: '空头强度门槛', span: 1, type: 'number', placeholder: '0=不设门槛', showIf: (f: Record<string, any>) => !!f.market_gate_enabled, hint: '只有空头强度 ≥ 该值（0-100）才计入空头票；0=不设门槛' },
    { key: 'market_gate_bear_reduce_ratio', label: '空头减仓比例', span: 1, type: 'percent', placeholder: '0=关闭', showIf: (f: Record<string, any>) => !!f.market_gate_enabled, hint: '空头连续段内每只持仓按该比例减仓一次（0=只拦开仓，不减仓）' },
  ]},
  { title: '行业门控（默认关闭）', hint: '基于通达信 881 二级行业日线，回测与实盘同一套内核。全部关闭时不读取行业数据，决策/委托/成交与旧版逐位一致。放行门控与上方「市场多空门控」配合：relief 只在大盘空头时生效；strict 常开。行业数据缺失（不足 300 根/取数失败）自动放行并记 WARNING 与决策事件。', fields: [
    { key: 'industry_gate_mode', label: '行业放行模式', span: 2, type: 'select', options: 'industryGateModes', tag: { text: '推荐', tone: 'good' }, hint: '关闭=不读行业数据（默认）。relief=仅大盘空头时：个股行业多头→放行多头信号，行业非多头→继续封堵；大盘多头时不影响。strict=常开：行业非多头一律拦 OPEN/ADD（大盘空头仍拦）。', evidence: '消融：相对仅大盘门控，总收益 +799.8pp、最大回撤 −3.0pp（R1 vs R0）。' },
    { key: 'open_rank_mode', label: '名额分配口径', span: 2, type: 'select', options: 'openRankModes', tag: { text: 'P0 新增', tone: 'neutral' }, hint: '同一 bar 多个 OPEN 抢有限名额时按什么顺序发：到达顺序=池内代码升序（确定性，不是真随机，默认）；随机=固定种子打散（可复现对照臂）；行业强弱=行业领先天数→强度→信号持续天数→信号时间→代码；信号强度=信号持续天数→行业领先天数→行业强度→信号时间→代码（行业仅作次级仲裁）。行业数据缺失时后两档退化为「信号天数→时间→代码」（确定性，不是随机）。本项只决定顺序；「名额不超开」「被拒回补」对全部档都生效，但不同档产出的成交集合不同，跨口径结果不可直接比较。', evidence: '修复前：20 只候选、上限 10 时可开出 20 只（max_holdings 不数同 bar 已分配）；量不足/额度不足的单也占名额不回补。' },
    { key: 'open_rank_seed', label: '随机档固定种子', span: 2, type: 'number', placeholder: '20261207', hintBelow: true,
      showIf: (f: Record<string, any>) => f.open_rank_mode === 'random', tag: { text: '仅随机档', tone: 'neutral' },
      hint: '仅「名额分配口径=随机」时生效：相同种子 + 相同代码每次打散结果一致（可复现对照臂）。范围 0~2147483647；留空=后端默认 20261207。切回其它档位后本项隐藏且提交时不携带，已保存的种子保留但不起作用。' },
    { key: 'industry_rank_enabled', label: '同行业持仓上限生效', span: 1, type: 'switch', tag: { text: '推荐', tone: 'good' }, hint: '开启后启用下方「同行业持仓上限」（含已有持仓与同 bar 在途单）。名额排序本身已由上方「名额分配口径」决定，不再依赖本开关。', evidence: '消融：在 A 之上再 +323.1pp、最大回撤 −4.2pp（R2 vs R1）。' },
    { key: 'industry_max_per_industry', label: '同行业持仓上限', span: 1, type: 'number', placeholder: '2', showIf: (f: Record<string, any>) => !!f.industry_rank_enabled, tag: { text: '维持 2', tone: 'neutral' }, hint: '含已有持仓与同 bar 在途单；0=不限制。默认 2。', evidence: '消融：上限 1 → 收益 −61.7pp；上限 3 → −84.1pp；2 最优（R9 / R8 vs R2）。' },
    { key: 'industry_weight_enabled', label: '行业强度作仓位权重', span: 1, type: 'switch', tag: { text: '中性偏负', tone: 'warn' }, hint: '多头行业开仓量 ×(0.5+强度/100)，夹取 0.5~1.5；非多头/数据缺失=1（等值）。仅影响 OPEN 定量。', evidence: '消融：−40.9pp；且开 C 前已有 40.5% 买单触 30 万单笔上限（开 C 后 43.4%），当前参数下难评估真实效果（R3 vs R2）。' },
    { key: 'industry_overbought_block', label: '行业超买停开仓', span: 1, type: 'switch', tag: { text: '中性偏负', tone: 'warn' }, hint: '行业 bias_z≥2.5 时不接受该行业新 OPEN；已有持仓不强平，止损止盈照常。', evidence: '消融：−31.4pp，最大回撤仅 −0.1pp（R6 vs R3）。' },
    { key: 'industry_trail_tighten_enabled', label: '转空收紧止损', span: 1, type: 'switch', tag: { text: '负向', tone: 'bad' }, hint: '行业处于空头时，该行业持仓的移动止损比例收紧为下方值（覆盖策略原值）；行业非空头时用原值。', evidence: '消融：−50.2pp、最大回撤 +2.0pp（R7 vs R3）。' },
    { key: 'industry_trail_tighten_ratio', label: '收紧后移动止损', span: 1, type: 'percent', placeholder: '1.5', showIf: (f: Record<string, any>) => !!f.industry_trail_tighten_enabled, tag: { text: '负向', tone: 'bad' }, hint: '默认 1.5%（比常规 3% 更紧）；仅行业空头时生效。', evidence: '所属功能 E 整体负向；1.5% 为被测默认值，不建议开启。' },
    { key: 'industry_bear_reduce_ratio', label: '行业空头减仓比例', span: 2, type: 'percent', placeholder: '0=关闭', tag: { text: '负向', tone: 'bad' }, hint: '行业转空后每只持仓按该比例减仓一次（独立开关，0=关闭）。与大盘空头减仓同时命中时取两者较大值，不叠加。', evidence: '消融：减仓 30% 使收益 −108.1pp，回撤无改善（R5 vs R4）。' },
    { key: 'industry_divergence_hint', label: '大盘-行业背离看板提示', span: 2, type: 'switch',
      tag: { text: '仅展示', tone: 'neutral' },
      hint: '仅在看板展示「大盘-行业背离」提示，不参与任何开仓/卖出决策，不改回测结果。注意：开启后引擎会按行业门控同口径取 881 行业日线（有取数开销）；行业数据缺失时只隐藏提示，交易不受影响。默认关闭。' },
  ]},
  { title: 'sqrt 容量模型参数（仅回测压测档，默认不启用）', hint: '仅在回测弹窗「容量模型」选 sqrt 时生效；linear 路径完全不读，留空=引擎默认（与每日参与率二选一、不并行）。v3 因果口径：日线预算按严格早于当日的前 5 日均量，冲击分母默认前 5 日均量，大盘按前 5 日均成交额判定，残量按交易日顺延。总冲击 = 组合滑点 + impact_base + k×√参与率（impact_base 默认 0，避免与 slippage 双计）。作为组合级默认值保存，发起回测时可在弹窗「sqrt 高级参数」按次覆盖；版本串由实际生效参数生成。', fields: [
    { key: 'capacity_impact_k', label: '冲击系数 k', span: 1, type: 'number', placeholder: '留空=默认 0.10', hint: '总冲击 = 组合滑点 + impact_base + k×√参与率；压测整定建议从 0.02~0.03 起步，0.10 压制过重。' },
    { key: 'capacity_impact_base', label: '冲击基数 impact_base', span: 1, type: 'number', placeholder: '留空=默认 0', hint: '单位 bps（1bp=0.01%）；默认 0 与组合 slippage 合并，避免双重叠加。' },
    { key: 'capacity_daily_ratio_small', label: '单日参与率·中小盘', span: 1, type: 'percent', placeholder: '留空=默认 0.5%', hint: '中小盘单日成交量预算占比（前 5 日均量为分母，无前视）；整定建议 1%~2%。' },
    { key: 'capacity_daily_ratio_large', label: '单日参与率·大盘', span: 1, type: 'percent', placeholder: '留空=默认 1%', hint: '大盘单日成交量预算占比（前 5 日均量为分母，无前视）。' },
    { key: 'capacity_5d_ratio_small', label: '5日参与率·中小盘', span: 1, type: 'percent', placeholder: '留空=默认 1.5%', hint: '5 日滚动窗口预算占比；整定建议 3%~5%。' },
    { key: 'capacity_5d_ratio_large', label: '5日参与率·大盘', span: 1, type: 'percent', placeholder: '留空=默认 2%', hint: '5 日滚动窗口预算占比（大盘）。' },
    { key: 'capacity_large_turnover', label: '大盘日均成交额门槛', span: 1, type: 'number', placeholder: '留空=默认 50 亿', hint: '单位元；用前 5 日均成交额判大盘（分钟周期不再被单 bar 成交额带偏）。' },
    { key: 'capacity_impact_cap', label: '冲击上限', span: 1, type: 'percent', placeholder: '留空=默认 5%', hint: '总冲击超过该上限时拒绝下单；单位 %。' },
    { key: 'capacity_slice_ttl_bars', label: '残量顺延 TTL', span: 1, type: 'number', placeholder: '留空=默认 3', hint: '单位交易日（同日多根分钟 bar 不重复消耗 TTL）；默认 3 个交易日。' },
    { key: 'capacity_volume_caliber', label: '冲击分母口径', span: 1, type: 'select', options: 'capacityVolumeCalibers', hint: '前 5 日均量严格不含当日（默认，无前视）；旧口径含当日仅用于对照实验。' },
  ]},
]

const STRATEGY_GROUPS: { title: string; hint?: string; fields: FieldMeta[] }[] = [
  { title: '基本信息', fields: [
    { key: 'name', label: '名称', span: 2, type: 'text', placeholder: '子策略名称' },
    { key: 'formula_id', label: '公式', span: 1, type: 'select', options: 'formulas' },
    { key: 'period', label: '周期', span: 1, type: 'select', options: 'periods' },
    // A（2026-12-25）：风控评估周期与信号周期分列。默认「跟随信号周期」= 旧行为
    // （风控只在策略自身周期的 bar 上评估）；设 5m/1m 时风控在这些周期的 bar 上评估。
    { key: 'risk_eval_periods', label: '风控评估周期', span: 2, type: 'select', options: 'riskEvalPeriods', hintBelow: true,
      hint: '默认「跟随信号周期」= 旧行为（只在策略周期的 bar 上评估止损/止盈/移动止损）。设为 5m/1m 后风控在这些周期的 bar 上评估、信号仍按「周期」计算：更敏感（盘中即可触发），结果与日线口径不可比；回测需补拉对应周期 K 线（1m 数据量约为日线的 240 倍）。' },
    { key: 'role', label: '角色', span: 1, type: 'select', options: 'roles' },
    { key: 'master_strategy_id', label: '主策略', span: 1, type: 'select', options: 'masters', showIf: 'slave' },
    { key: 'stock_pool_id', label: '股票池', span: 1, type: 'pool-select', options: 'strategyPools' },
    { key: 'slave_exit_mode', label: '卖出模式', span: 1, type: 'select', options: 'slaveExitModes', showIf: 'slave' },
  ]},
  { title: '资金参数', fields: [
    { key: 'capital_ratio', label: '资金占比', span: 1, type: 'percent', placeholder: '100' },
    { key: 'max_positions', label: '最大持仓数', span: 1, type: 'number', placeholder: '20' },
    { key: 'single_open_ratio', label: '单仓占比', span: 2, type: 'percent', placeholder: '5（=资金占比100 ÷ 最大持仓20）' },
  ]},
  { title: '风控参数', fields: [
    { key: 'stop_loss_ratio', label: '止损', span: 1, type: 'percent', placeholder: '5' },
    { key: 'take_profit_ratio', label: '止盈', span: 1, type: 'percent', placeholder: '15' },
    { key: 'trailing_stop_ratio', label: '移动止损', span: 2, type: 'percent', placeholder: '3' },
  ]},
  { title: '加仓参数', fields: [
    { key: 'add_position_threshold', label: '加仓阈值', span: 1, type: 'percent', placeholder: '5（-1=任何价）' },
    { key: 'max_add_count', label: '加仓次数', span: 1, type: 'number', placeholder: '2' },
    { key: 'add_position_ratio', label: '加仓比例', span: 1, type: 'percent', placeholder: '10' },
    { key: 'reduce_position_ratio', label: '减仓比例', span: 1, type: 'percent', placeholder: '30' },
  ]},
  { title: '策略增强（默认关闭）', fields: [
    { key: 'rotation_enabled', label: 'OPEN 择优轮动', span: 1, type: 'switch', hint: '满槽时强信号轮出最弱持仓' },
    { key: 'regime_filter_enabled', label: '市场状态闸', span: 1, type: 'switch', hint: '基准周线 bull 态用趋势参数' },
    { key: 'rotation_momentum_bars', label: '轮动动量bars', span: 1, type: 'number', placeholder: '20', showIf: { key: 'rotation_enabled', equals: true } },
    { key: 'rotation_hysteresis', label: '轮动滞后', span: 1, type: 'percent', placeholder: '5', showIf: { key: 'rotation_enabled', equals: true } },
    { key: 'trend_trailing_stop_ratio', label: '趋势移动止损', span: 1, type: 'percent', placeholder: '3', showIf: { key: 'regime_filter_enabled', equals: true } },
    { key: 'trend_max_positions', label: '趋势最大持仓', span: 1, type: 'number', placeholder: '5', showIf: { key: 'regime_filter_enabled', equals: true } },
    { key: 'market_gate_mode', label: '门控覆盖', span: 1, type: 'select', options: 'gateModes', hint: 'inherit=跟随组合（默认）/ off=本策略不受门控 / on=组合未开也强制' },
    { key: 'exposure_cap_enabled', label: '策略级敞口上限', span: 2, type: 'switch', hint: '总持仓市值 ≤ capital_ratio × 初始资金' },
  ]},
  { title: '不设持仓上限 + 动态等权（默认关闭）', hint: '开启后跳过 max_positions / trend_max_positions / 组合级 max_holdings 三道人名额闸，改为在执行批次里按「可用现金 ÷ 本批可执行 OPEN 数」动态等权定量；单笔 max_order_amount / max_order_pct_equity 仍作为硬上限（整手削量，余量留现金）。旧仓不卖、不加、不参与 N，止损止盈等卖出风控照旧。注意：单日可能产生上百笔委托，且多组合回测暂不支持（会显式报错）。', fields: [
    { key: 'unlimited_equal_weight_enabled', label: '启用动态等权', span: 2, type: 'switch', hint: '开启后 max_positions / max_holdings 已被新模式覆盖（字段保留，关闭即恢复生效）；单笔金额上限仍生效' },
    { key: 'single_position_cap_pct', label: '单仓上限', span: 1, type: 'percent', placeholder: '10', showIf: { key: 'unlimited_equal_weight_enabled', equals: true }, hint: '只约束新买入：单笔 ≤ 本比例 × 有效净资产；旧仓漂移只告警' },
    { key: 'single_position_cap_enforcement', label: '超限处置', span: 1, type: 'select', options: 'capEnforcements', showIf: { key: 'unlimited_equal_weight_enabled', equals: true }, hint: '固定为「仅告警（不削仓）」：超单仓只记录事件、不产生卖单，涨出来的超仓随风控走。force_trim（强制削回上限）未实现，已从选项移除。' },
    { key: 'equal_weight_min_position_amount', label: '等权最小单笔金额（元）', span: 1, type: 'number', placeholder: '2000', showIf: { key: 'unlimited_equal_weight_enabled', equals: true }, hint: '等权目标低于该金额或不足一手 → 跳过并留痕，不跨股票合并、余数留现金' },
    { key: 'equal_weight_batch_version', label: '批次口径版本', span: 1, type: 'text', placeholder: 'eqw_v1', showIf: { key: 'unlimited_equal_weight_enabled', equals: true }, hint: '审计用：冻结进回测参数快照，便于口径追溯' },
  ]},
  { title: '实盘预警调度（信号推送时机）', hint: '实盘预警（alert 半自动）按此调度推送；每日收盘后发信号请设 15:05，次日开盘操作。注意：本组只管「什么时候推送信号」，不决定信号算出来后什么时候下单（下单时点见下方「执行控制」的风控评估时点）。', fields: [
    { key: 'signal_frequency', label: '信号频率', span: 1, type: 'select', options: 'signalFrequencies' },
    { key: 'signal_at', label: '推送时点', span: 1, type: 'text', placeholder: 'HH:MM，按频率默认（如 15:05）' },
    { key: 'signal_weekday', label: '周几推送', span: 1, type: 'number', placeholder: '1-5（仅 1w，默认周一）' },
    { key: 'signal_data_end', label: '数据口径', span: 1, type: 'select', options: 'signalDataEnds' },
  ]},
  { title: '执行控制', hint: '单笔最大金额=回测/实盘双端生效；重下/拆单/风控时点/14:50 反转处置=仅实盘生效（回测忽略）。重下=撤单后有限追价重下；拆单=TDX 大额拆单。', fields: [
    { key: 'max_order_amount', label: '单笔最大金额（元）', span: 1, type: 'number', placeholder: '留空=不限', hint: 'BUY 审批金额超此值缩量到整手股数（回测/实盘双端生效）。绝对金额，不随净值变化' },
    { key: 'max_order_pct_equity', label: '单笔权益比例上限', span: 1, type: 'percent', placeholder: '留空=不限', hint: '单笔 ≤ 本比例 × 策略资金（capital_ratio × 动态净值，受组合 equity_cap 封顶），与左项取小 → 让单笔上限随净值等比伸缩' },
    { key: 'requote_enabled', label: '撤单追价重下', span: 1, type: 'switch', hint: '超时撤单成功后剩余量按 1 个最小报价单位追价重下（买 +1 tick / 卖 −1 tick）。仅当引擎按 cancel_unfilled_minutes 主动超时撤单、且该单收敛为 canceled 才触发；GUI 手动撤单、收盘自动撤单不触发' },
    { key: 'requote_max_attempts', label: '追价重下次数', span: 1, type: 'number', placeholder: '2', hint: '对应 requote_max_attempts（0–10，默认 2）。与「撤单追价重下」是同一套参数的两个字段（开关 + 次数上限），不是「撤单重试次数」' },
    { key: 'requote_price_mode', label: '追价价源', span: 1, type: 'select', options: 'requotePriceModes', hint: 'tick=固定追 1 个最小变动价（原行为）；adaptive=按最新 1m 收盘价追，但不超过「最大追价档数」' },
    { key: 'requote_max_slippage_ticks', label: '最大追价档数', span: 1, type: 'number', placeholder: '5', hint: 'adaptive 模式下追价幅度上限（0–100 档）；0 等同 tick 行为' },
    { key: 'risk_chase_ticks', label: '风控卖单让价跳数', span: 1, type: 'number', placeholder: '0', hint: '仅止损/止盈/移动止损的卖单：相对触发价最多让出 N 跳（默认 0=不让价，与回测成交价口径一致），且不越过跌停内收 1 跳' },
    { key: 'risk_chase_max_attempts', label: '风控卖单重下次数', span: 1, type: 'number', placeholder: '0', hint: '风控卖单超时撤单后最多重下几次（默认 0=不重下，保持既有行为）；重下沿用同一让价价位并夹涨跌停' },
    { key: 'split_order_enabled', label: '大额拆单', span: 1, type: 'switch', hint: '单笔金额超阈值时拆单（TDX 通道，批次2 接线）' },
    { key: 'split_order_threshold', label: '拆单阈值（元）', span: 1, type: 'number', placeholder: '500000' },
    { key: 'split_order_count', label: '切片笔数', span: 1, type: 'number', placeholder: '留空=按阈值推导', hint: '显式指定拆单笔数；留空/0 按「成交额 ÷ 阈值」向上取整' },
    { key: 'split_order_min_qty', label: '子单最小量（股）', span: 1, type: 'number', placeholder: '留空=不限', hint: '每笔不低于该股数，超过则减少拆单笔数' },
    { key: 'split_order_interval_seconds', label: '子单间隔（秒）', span: 1, type: 'number', placeholder: '留空=成交驱动立即续发', hint: '成交后额外等待再发下一笔；受主循环 60s 粒度限制' },
    { key: 'split_order_interval_jitter', label: '间隔随机化', span: 1, type: 'switch', hint: '间隔按 0.5–1.5 倍随机，避免固定节奏被识别' },
    { key: 'split_order_volume_pct', label: '单笔量占 bar 比例', span: 1, type: 'number', placeholder: '留空=不限', hint: '0–1：单笔不超过最近完成 1m bar 成交量 × 比例；与阈值共同决定笔数（取更大）' },
    { key: 'risk_timing', label: '风控评估时点', span: 2, type: 'select', options: 'riskTimings', hintBelow: true, hint: '按子策略生效（不是全局）。只影响**公式信号单**的提交时点，止损/止盈/移动止损不走这个闸门（风控单按触发 bar 当日提交，回测在下一根 bar 开盘成交，不受本项顺延）：next_day=顺延次一交易日（盘前竞价开启时优先 09:15–09:20 报出，否则首根分钟 bar 约 09:31）；immediate=当 bar 即提交。分钟周期 bar 的 signal_bar_date 为空，两种取值没有差别。信号/风控在哪个周期的 bar 上评估见「基本信息」的「风控评估周期」。' },
    { key: 'reversal_disposition', label: '14:50 反转处置', span: 2, type: 'select', options: 'reversalDispositions', hintBelow: true,
      hint: '仅实盘生效：14:50 提前收盘价复核发现信号集合与判定时刻不一致（反转）时如何处理。默认「次日开盘减出」=次日首根 bar 按开盘价减仓（同日已有卖出单则去重）；「仅标记告警」=只落决策事件并告警，不自动减仓。不改变 1d/1w/1mon 默认信号判定与执行时点。' },
  ]},
]

function emptyStrategyForm(): Record<string, any> {
  return {
    name: '', formula_id: 0, period: '1d', role: 'independent',
    // A：风控评估周期默认 null = 跟随信号周期（等价旧行为）
    risk_eval_periods: null,
    master_strategy_id: null, stock_pool_id: null, slave_exit_mode: 'independent',
    // 新建默认（2026-12-18 用户裁定）：资金占比 100% / 最大持仓 20 / 单仓占比 5%
    // ——三者自洽：单仓占比 = 资金占比 ÷ 最大持仓 = 100 ÷ 20 = 5%，满配恰好用尽策略资金。
    capital_ratio: 1.0, max_positions: 20,
    single_open_ratio: 0.05,
    stop_loss_ratio: 0.05, take_profit_ratio: 0.15, trailing_stop_ratio: 0.03,
    add_position_threshold: -1, max_add_count: 2,  // -1=任何价都加（页面默认即跳过回撤检查）
    add_position_ratio: 0.1, reduce_position_ratio: 0.3,
    rotation_enabled: false, rotation_momentum_bars: 20, rotation_hysteresis: 0.05,
    regime_filter_enabled: false, trend_trailing_stop_ratio: null, trend_max_positions: null,
    market_gate_mode: 'inherit',
    exposure_cap_enabled: false,
    unlimited_equal_weight_enabled: false,
    single_position_cap_pct: 0.10,
    single_position_cap_enforcement: 'alert',
    equal_weight_min_position_amount: 2000,
    equal_weight_batch_version: 'eqw_v1',
    max_order_amount: null,
    max_order_pct_equity: null,
    requote_enabled: false, requote_max_attempts: 2,
    requote_price_mode: 'tick', requote_max_slippage_ticks: 5,
    risk_chase_ticks: 0, risk_chase_max_attempts: 0,
    split_order_enabled: false, split_order_threshold: 500000,
    split_order_count: null, split_order_min_qty: null,
    split_order_interval_seconds: null, split_order_interval_jitter: false,
    split_order_volume_pct: null,
    risk_timing: 'next_day',
    reversal_disposition: 'close_next_open',  // 与后端默认一致（次日开盘减出）
    signal_frequency: null, signal_at: '', signal_weekday: null, signal_data_end: null,
  }
}

function emptyPortfolioForm(): Record<string, any> {
  return {
    name: '', stock_pool_id: 0, stock_pool_ids: [], benchmark_index: DEFAULT_BENCHMARK,
    initial_capital: 2000000, max_drawdown: 0.2, daily_loss_limit: 0.05,
    // 新建默认（2026-12-18 用户裁定）：与子策略 max_positions=20 对齐
    max_holdings: 20,
    priority: 0,
    min_commission: 5, buy_commission_rate: 0.00025, sell_commission_rate: 0.00025,
    stamp_duty_rate: 0.0005, transfer_fee_rate: 0.00001, slippage: 0.002,
    risk_cooldown_days: 1,
    trading_session: 'full', status: 'active',
    // 新建默认（2026-12-18 用户裁定）：执行真实感三项全开（涨跌停校验 / 成交量约束 / 自适应滑点）
    price_limit_check_enabled: true, volume_limit_enabled: true, volume_limit_ratio: 0.05,
    minute_volume_limit_ratio: 0.04,
    liquidity_caliber: 'same_day_bar',
    slippage_caliber: 'same_day_bar',
    adaptive_slippage_enabled: true, slippage_impact_coef: 0.1,
    // 每日参与率 + 跨日累积（默认关闭，2026-12-23）：首次创建一律关闭，避免
    // 存量口径被静默改变；参数给保守默认值，开启后即可用。
    daily_participation_enabled: false,
    daily_participation_ratio: 0.1,
    participation_bar_share: 0.004,
    participation_bar_volume_factor: 1.0,
    intraday_granularity: '5m',
    participation_max_days: 2,
    participation_min_slice_amount: 20000,
    participation_zero_volume_policy: 'fallback_open',
    // sqrt 容量模型 v3（仅回测压测档）：留空=组合不覆盖，后端按生效默认解析
    capacity_impact_k: null,
    capacity_daily_ratio_small: null,
    capacity_daily_ratio_large: null,
    capacity_5d_ratio_small: null,
    capacity_5d_ratio_large: null,
    capacity_large_turnover: null,
    capacity_impact_base: null,
    capacity_impact_cap: null,
    capacity_slice_ttl_bars: null,
    capacity_volume_caliber: null,
    position_sizing: 'dynamic', daily_loss_basis: 'equity', cash_enhance_enabled: false,
    cash_enhance_equity_threshold: null, cash_enhance_position_ratio_threshold: null,
    equity_cap: null,
    equity_cap_mode: 'cap',
    // 单票上限 / 现金下限：默认不限制（null → 输入框留空，提交 null，后端 NULL=不设限）。
    // 绝不能预填非 0 值——会立刻改变次日实际报单结果。
    max_single_position_pct: null, min_cash_reserve_pct: null,
    // 目标仓位上限：留空 = 默认 95%（提交 null，界面不预填）
    target_utilization: null,
    // 市场多空门控默认关（回测/实盘同口径）
    market_gate_enabled: false, market_gate_engine: 'python', market_gate_formula_name: '',
    // E3 门控维度扩展：默认值 = 单指数 / any / 不设门槛 / 不减仓（旧语义）
    market_gate_indices: '', market_gate_vote_mode: 'any',
    market_gate_strength_threshold: null, market_gate_bear_reduce_ratio: 0,
    // 名额分配口径（P0）：新建必须显式给默认值，否则下拉 v-model=undefined 显示空白，
    // 且 buildPortfolioPayload 会把 undefined 写进 payload（后端按未携带=不写入处理）。
    // 默认 code_order 与后端默认值一致，行为不变。
    open_rank_mode: 'code_order',
    open_rank_seed: 20261207,  // 与后端默认一致；仅 random 档显示，留空=不写入
    // 行业门控（默认全关；关闭时不读行业数据，行为与旧版逐位一致）
    industry_gate_mode: 'off',
    industry_rank_enabled: false, industry_max_per_industry: 2,
    industry_weight_enabled: false, industry_overbought_block: false,
    industry_trail_tighten_enabled: false, industry_trail_tighten_ratio: 0.015,
    industry_bear_reduce_ratio: 0,
    industry_divergence_hint: false,  // 仅看板展示，默认关
    strategies: [],
  }
}

// ===== 百分比 ↔ 小数转换 =====
// 仅对 ratio 字段做 ×100 / ÷100；其他字段原值透传。文本字段保持字符串。
function toPercent(v: string | number | null | undefined, isRatio: boolean) {
  if (!isRatio || v === null || v === undefined || v === '') return v
  const n = Number(v)
  // -1 是 add_position_threshold 的"任何价都加"特殊标记，不做 ×100
  if (n === -1) return v
  return n * 100
}
function toBps(v: string | number | null | undefined) {
  if (v === null || v === undefined || v === '') return v
  const n = Number(v)
  return Number.isFinite(n) ? Number((n * 10000).toFixed(6)) : v
}
function fromPercent(v: string | number | null | undefined, fld: { type: string; key: string }) {
  // select 字段（trading_session/period/role/stock_pool_id 等）原值透传，
  // 不做 Number() —— 字符串值如 'full' 会被转成 NaN 致后端 422。
  if (fld.type !== 'number' && fld.type !== 'percent') return v
  if (v === null || v === undefined || v === '') return v
  const num = Number(v)
  // add_position_threshold 的 -1 是"任何价都加"的特殊标记（非百分比），不除以 100
  if (fld.key === 'add_position_threshold' && num === -1) return num
  return STRATEGY_RATIO_FIELDS.has(fld.key) || PORTFOLIO_RATIO_FIELDS.has(fld.key) ? num / 100 : num
}

// ===== 加载 =====
async function loadPortfolios() {
  try {
    const [ps, pools, fs] = await Promise.all([
      getPortfolios(),
      getStockPools().catch(() => []),
      getFormulas().catch(() => []),
    ])
    portfolios.value = ps
    stockPools.value = pools
    formulas.value = fs
  } catch (e) {
    alert(`加载失败：${errMsg(e)}`)
    portfolios.value = []
  } finally {
    loading.value = false
  }
}

async function toggleExpand(p: PortfolioItem) {
  if (expanded.value.has(p.id)) {
    expanded.value.delete(p.id)
  } else {
    expanded.value.add(p.id)
    if (!strategyCache.value[p.id]) {
      try {
        strategyCache.value[p.id] = await getStrategies(p.id)
      } catch (e) {
        alert(`加载子策略失败：${errMsg(e)}`)
      }
    }
  }
}

function poolName(id: number) {
  return stockPools.value.find(p => p.id === id)?.name || `#${id}`
}
function poolNames(ids: number[] | undefined, primary?: number) {
  const list = ids && ids.length ? ids : (primary ? [primary] : [])
  if (!list.length) return '—'
  return list.map(poolName).join(' / ')
}

function formulaName(id: number) {
  return formulas.value.find(f => f.id === id)?.name || `#${id}`
}

// XB-4：当前表单选中的公式若标了「来源=外部文件」，即一条外部信号绑定
const bindingFormula = computed(() =>
  formulas.value.find(f => f.id === strategyForm.value.formula_id && f.engine === 'external') || null)

// XB-4：1m 短线模板（目标 6% / 止损 3%）；最长持有=会话级 time_stop_bars，需在会话上配
function applyOneMinuteTemplate() {
  strategyForm.value.take_profit_ratio = 6
  strategyForm.value.stop_loss_ratio = 3
  strategyForm.value.period = strategyForm.value.period || '1m'
}

// 同组合下 role=master 的子策略（供 slave 选主策略）；编辑时排除自身，避免自引用
function masterOptions(pid: number, excludeId: number | null = null) {
  return (strategyCache.value[pid] || []).filter(s => s.role === 'master' && s.id !== excludeId)
}

// 表单值 → payload 值：比例字段转小数；可空数值字段清空时发 null 而非 ''
function payloadValue(fld: FieldMeta, f: Record<string, any>) {
  const v = fromPercent(f[fld.key], fld)
  if (v === '' && NULLABLE_NUMERIC_FIELDS.has(fld.key)) return null
  if (PORTFOLIO_BPS_FIELDS.has(fld.key) && v !== null && v !== undefined && v !== '') {
    const n = Number(v)
    return Number.isFinite(n) ? Number((n / 10000).toFixed(8)) : v
  }
  return v
}

// 提交组合表单：比例字段从百分比转回小数
function buildPortfolioPayload(): PortfolioRequest {
  const f = portfolioForm.value
  const out: Record<string, unknown> = { strategies: [] }
  for (const g of PORTFOLIO_GROUPS) for (const fld of g.fields) {
    if (!fieldVisible(fld, f)) continue
    out[fld.key] = payloadValue(fld, f)
  }
  out.status = f.status
  // 组合多池：完整集合 + 主池=第一项（保持后端旧字段有效）
  const ids: number[] = (f.stock_pool_ids || []).filter((v: unknown) => typeof v === 'number' && v > 0)
  out.stock_pool_ids = ids
  if (ids.length) out.stock_pool_id = ids[0]
  // E3：投票指数列表在表单里是逗号分隔文本，提交转字符串数组（空数组=仅基准指数）
  if (typeof out.market_gate_indices === 'string') {
    out.market_gate_indices = (out.market_gate_indices as string)
      .split(/[,，\s]+/).map(s => s.trim()).filter(Boolean)
  }
  // equity_cap 容量上限：0 归一为 null（不设上限），后端校验须 >0
  if (out.equity_cap === 0) out.equity_cap = null
  // 单票上限 / 现金下限：留空或 0 一律归一 null（后端 NULL=不限制）
  for (const k of ['max_single_position_pct', 'min_cash_reserve_pct'] as const) {
    if (out[k] === 0 || out[k] === '' || out[k] === undefined) out[k] = null
  }
  return out as unknown as PortfolioRequest
}

// 提交子策略表单：比例字段从百分比转回小数
function buildStrategyPayload(): StrategyRequest {
  const f = strategyForm.value
  const out: Record<string, unknown> = {}
  for (const g of STRATEGY_GROUPS) for (const fld of g.fields) {
    if (!fieldVisible(fld, f)) continue
    out[fld.key] = payloadValue(fld, f)
  }
  // showIf 跳过 master_strategy_id 时，独立/主策略置 null
  if (f.role !== 'slave') {
    out.master_strategy_id = null
    out.slave_exit_mode = 'independent'
  }
  // 实盘预警调度：text 空串/纯空白归一 null（后端可空字段，发 '' 会 422）
  if (typeof out.signal_at === 'string') out.signal_at = (out.signal_at as string).trim()
  if (out.signal_at === '') out.signal_at = null
  return out as unknown as StrategyRequest
}

// ===== 提交前门控（快速失败：必填 + 关键数值范围，避免把坏值交给后端）=====
function num(v: unknown): number | null {
  if (v === '' || v === null || v === undefined) return null
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}

// 单票上限 / 现金下限：0–100 百分比（留空或 0 = 不限制）。非法值行内提示。
const portfolioFieldErrors = ref<Record<string, string>>({})
const OPTIONAL_PCT_LIMITS = [
  { key: 'max_single_position_pct', label: '单票上限' },
  { key: 'min_cash_reserve_pct', label: '现金下限' },
] as const

function validateOptionalPctLimits(): boolean {
  const errs: Record<string, string> = {}
  for (const { key, label } of OPTIONAL_PCT_LIMITS) {
    const raw = portfolioForm.value[key]
    if (raw === '' || raw === null || raw === undefined) continue
    const n = Number(raw)
    if (!Number.isFinite(n) || n < 0 || n > 100) {
      errs[key] = `${label}需在 0–100 之间（留空或 0 表示不限制）`
    }
  }
  // 目标仓位上限：留空=默认 95%，填写时须在 (0,100]
  const tu = portfolioForm.value.target_utilization
  if (!(tu === '' || tu === null || tu === undefined)) {
    const n = Number(tu)
    if (!Number.isFinite(n) || n <= 0 || n > 100) {
      errs.target_utilization = '目标仓位上限需在 (0,100] 之间（留空=默认 95%）'
    }
  }
  portfolioFieldErrors.value = errs
  return Object.keys(errs).length === 0
}

function clearPortfolioFieldError(key: string) {
  if (!portfolioFieldErrors.value[key]) return
  const next = { ...portfolioFieldErrors.value }
  delete next[key]
  portfolioFieldErrors.value = next
}

// 可见且必填的数值字段留空 → 明确提示，而不是把 '' 交给后端换回框架级 422
function blankNumericError(
  groups: { title: string; fields: FieldMeta[] }[], payload: Record<string, unknown>,
): string | null {
  for (const g of groups) for (const fld of g.fields) {
    if (fld.type !== 'number' && fld.type !== 'percent') continue
    if (NULLABLE_NUMERIC_FIELDS.has(fld.key)) continue
    if (!(fld.key in payload)) continue  // showIf 隐藏的字段不校验
    if (payload[fld.key] === '' || payload[fld.key] === null) {
      return `请填写「${fld.label}」`
    }
  }
  return null
}

function validatePortfolioPayload(p: Record<string, unknown>): string | null {
  if (!String(p.name || '').trim()) return '组合名称不能为空'
  if (!Array.isArray(p.stock_pool_ids) || !p.stock_pool_ids.length) return '请至少选择一个股票池'
  const blank = blankNumericError(PORTFOLIO_GROUPS, p)
  if (blank) return blank
  const cap = num(p.initial_capital)
  if (cap === null || cap <= 0) return '初始资金必须大于 0'
  const holdings = num(p.max_holdings)
  if (holdings === null || holdings < 1) return '最大持仓数须 ≥ 1'
  for (const [k, label] of [['max_drawdown', '最大回撤'], ['daily_loss_limit', '单日亏损上限']] as const) {
    const n = num(p[k])
    if (n !== null && !(n > 0 && n < 1)) return `${label} 须在 (0,1)`
  }
  if ((num(p.min_commission) ?? 0) < 0) return '最低佣金不能为负'
  for (const [k, label] of [['buy_commission_rate', '买入佣金率'], ['sell_commission_rate', '卖出佣金率'],
                            ['stamp_duty_rate', '印花税率'], ['transfer_fee_rate', '过户费率'],
                            ['slippage', '滑点']] as const) {
    const n = num(p[k])
    if (n !== null && !(n >= 0 && n <= 0.5)) return `${label} 须在 [0, 0.5]`
  }
  const vlr = num(p.volume_limit_ratio)
  if (vlr !== null && !(vlr > 0 && vlr <= 1)) return '成交量占比须在 (0,1]'
  const sic = num(p.slippage_impact_coef)
  if (sic !== null && !(sic > 0 && sic <= 1)) return '滑点冲击系数须在 (0,1]'
  const dpr = num(p.daily_participation_ratio)
  if (dpr !== null && !(dpr > 0 && dpr <= 1)) return '日级参与率须在 (0,1]'
  const pbs = num(p.participation_bar_share)
  if (pbs !== null && !(pbs > 0 && pbs <= 1)) return '单根 bar 分摊比例须在 (0,1]'
  const pmd = num(p.participation_max_days)
  if (pmd !== null && !(Number.isInteger(pmd) && pmd >= 0)) return '残量最大顺延须为 ≥0 的整数（0=不限）'
  const pkv = num(p.participation_bar_volume_factor)
  if (pkv !== null && !(pkv >= 0 && pkv <= 10)) return '单 bar 物理上限 k 须在 [0,10]（0=关闭）'
  const pms = num(p.participation_min_slice_amount)
  if (pms !== null && pms < 0) return '单笔切片最小金额不能为负'
  const ec = num(p.equity_cap)
  if (ec !== null && ec <= 0) return '容量上限必须大于 0'
  const imax = num(p.industry_max_per_industry)
  if (imax !== null && !(imax >= 0 && imax <= 100)) return '同行业持仓上限须在 [0,100]（0=不限制）'
  const seed = num(p.open_rank_seed)
  if (seed !== null && !(Number.isInteger(seed) && seed >= 0 && seed <= 2 ** 31 - 1)) {
    return '随机档固定种子须为 0~2147483647 的整数（留空=默认 20261207）'
  }
  for (const [k, label] of [['industry_trail_tighten_ratio', '收紧后移动止损'],
                            ['industry_bear_reduce_ratio', '行业空头减仓比例']] as const) {
    const n = num(p[k])
    if (n !== null && !(n >= 0 && n <= 1)) return `${label} 须在 [0%, 100%]`
  }
  const b = String(p.benchmark_index || '').trim()
  if (b && !/^\d{6}\.[A-Za-z]{2,4}$/.test(b)) return '基准指数格式须为 6位代码.市场（如 000300.SH）'
  return null
}

function validateStrategyPayload(p: Record<string, unknown>): string | null {
  if (!String(p.name || '').trim()) return '策略名称不能为空'
  if (!p.formula_id) return '请选择公式'
  if (p.role === 'slave' && !p.master_strategy_id) return '从策略必须指定主策略'
  const blank = blankNumericError(STRATEGY_GROUPS, p)
  if (blank) return blank
  const mp = num(p.max_positions)
  if (mp === null || mp < 1) return '最大持仓数须 ≥ 1'
  const cr = num(p.capital_ratio)
  if (cr === null || !(cr > 0 && cr <= 1)) return '资金占比须在 (0,1]'
  for (const [k, label] of [['single_open_ratio', '单笔开仓比例'], ['stop_loss_ratio', '止损比例'],
                            ['take_profit_ratio', '止盈比例'], ['trailing_stop_ratio', '移动止损比例'],
                            ['add_position_ratio', '加仓比例'], ['reduce_position_ratio', '减仓比例']] as const) {
    const n = num(p[k])
    if (n !== null && !(n >= 0 && n <= 1)) return `${label} 须在 [0,1]`
  }
  // 实盘预警调度（与后端 validate_signal_config 同口径）
  const freq = p.signal_frequency as string | null | undefined
  if (freq) {
    if (!(freq in SIGNAL_FREQ_RANK)) return '信号频率非法'
    const periodRank = SIGNAL_FREQ_RANK[String(p.period)]
    if (periodRank !== undefined && SIGNAL_FREQ_RANK[freq] < periodRank) return '信号频率不能比周期更细'
    // 1w/1mon 只能按已完成 bar 调度（无实时 bar 可依赖 current 口径）；null=按频率默认(completed)，不拦
    if (SIGNAL_FREQ_RANK[freq] >= 6 && p.signal_data_end === 'current') return '1w/1mon 只允许 completed 数据口径'
  }
  const at = p.signal_at as string | null | undefined
  if (at && !/^\d{2}:\d{2}$/.test(String(at))) return '推送时点须为 HH:MM（如 15:05）'
  const wd = num(p.signal_weekday)
  if (wd !== null && !(wd >= 1 && wd <= 5)) return '周几推送须为 1-5'
  // 实盘执行（批次1，与后端 _validate_execution_config 同口径）
  const rma = num(p.requote_max_attempts)
  if (rma !== null && !(rma >= 0 && rma <= 10)) return '追价重下次数须在 [0,10]（requote_max_attempts）'
  const moa = num(p.max_order_amount)
  if (moa !== null && moa <= 0) return '单笔最大金额须大于 0'
  const mope = num(p.max_order_pct_equity)
  if (mope !== null && !(mope > 0 && mope <= 100)) return '单笔权益比例上限须在 (0,100]'
  // 不设持仓上限 + 动态等权（与后端 _validate_strategy_numerics 同口径）
  if (p.unlimited_equal_weight_enabled) {
    const spc = num(p.single_position_cap_pct)
    if (spc === null || !(spc > 0 && spc <= 100)) return '单仓上限须在 (0,100]'
    const ema = num(p.equal_weight_min_position_amount)
    if (ema === null || ema <= 0) return '等权最小单笔金额须大于 0'
    // 超限处置只有 alert 有效（force_trim 未实现、已从选项移除）；遗留值加载时已归一
    if (String(p.single_position_cap_enforcement) !== 'alert') {
      return '超限处置固定为「仅告警（不削仓）」'
    }
  }
  const sot = num(p.split_order_threshold)
  if (sot !== null && sot < 0) return '拆单阈值不能为负'
  // H3/H4：切片与自适应追价（与后端 _validate_execution_config 同口径）
  const soc = num(p.split_order_count)
  if (soc !== null && soc < 0) return '切片笔数不能为负'
  const somq = num(p.split_order_min_qty)
  if (somq !== null && somq < 0) return '子单最小量不能为负'
  const soi = num(p.split_order_interval_seconds)
  if (soi !== null && soi < 0) return '子单间隔不能为负'
  const sovp = num(p.split_order_volume_pct)
  if (sovp !== null && !(sovp > 0 && sovp <= 1)) return '单笔量占 bar 比例须在 (0,1]'
  if (p.requote_price_mode && !['tick', 'adaptive'].includes(String(p.requote_price_mode))) {
    return '追价价源须为 tick 或 adaptive'
  }
  const rms = num(p.requote_max_slippage_ticks)
  if (rms !== null && !(rms >= 0 && rms <= 100)) return '最大追价档数须在 [0,100]'
  const rct = num(p.risk_chase_ticks)
  if (rct !== null && !(rct >= 0 && rct <= 100)) return '风控卖单让价跳数须在 [0,100]'
  const rcma = num(p.risk_chase_max_attempts)
  if (rcma !== null && !(rcma >= 0 && rcma <= 20)) return '风控卖单重下次数须在 [0,20]'
  if (p.risk_timing && !['next_day', 'immediate'].includes(String(p.risk_timing))) {
    return '风控评估时点须为 next_day 或 immediate'
  }
  return null
}

// ===== 组合 CRUD =====
// 一键填入消融推荐组合 A+B（仅填表单，不保存、不落盘）
function applyIndustryRecommendation() {
  portfolioForm.value.industry_gate_mode = 'industry_relief'
  portfolioForm.value.industry_rank_enabled = true
  portfolioForm.value.industry_max_per_industry = 2
  portfolioForm.value.industry_weight_enabled = false
  portfolioForm.value.industry_overbought_block = false
  portfolioForm.value.industry_trail_tighten_enabled = false
  portfolioForm.value.industry_trail_tighten_ratio = 0.015
  portfolioForm.value.industry_bear_reduce_ratio = 0
  industryRecommendationApplied.value = true
}

// ===== 每日参与率：存量行的 v2 旧参数提示（只提示，不阻断、不改存量数据）=====
// portfolio_strategies 存量行保留 v2 口径（bar_share=0.1、max_days=3），新默认是
// 0.004 与 2。表单里 bar_share 是百分比口径（10 / 0.4），max_days 原值。
const PARTICIPATION_LEGACY_BAR_SHARE_PCT = 10    // 0.1 → 表单 10%
const PARTICIPATION_LEGACY_MAX_DAYS = 3
const PARTICIPATION_DEFAULT_BAR_SHARE_PCT = 0.4  // 0.004 → 表单 0.4%
const PARTICIPATION_DEFAULT_MAX_DAYS = 2

/** 开关已打开且 bar_share/max_days 仍是旧值组合（10% / 3 天）→ 提示沿用旧参数。 */
function participationLegacyHint(f: Record<string, any>): boolean {
  if (f.daily_participation_enabled !== true) return false
  if (f.participation_bar_share === '' || f.participation_bar_share === null
      || f.participation_bar_share === undefined) return false
  const share = Number(f.participation_bar_share)
  const days = Number(f.participation_max_days)
  if (!Number.isFinite(share) || !Number.isFinite(days)) return false
  return Math.abs(share - PARTICIPATION_LEGACY_BAR_SHARE_PCT) < 1e-9
    && days === PARTICIPATION_LEGACY_MAX_DAYS
}

/** 一键改用新默认（只改表单值，仍需点「确认」才保存）。 */
function applyParticipationDefaults() {
  portfolioForm.value.participation_bar_share = PARTICIPATION_DEFAULT_BAR_SHARE_PCT
  portfolioForm.value.participation_max_days = PARTICIPATION_DEFAULT_MAX_DAYS
}

function openCreatePortfolio() {
  editingPortfolioId.value = null
  portfolioForm.value = emptyPortfolioForm()
  portfolioFieldErrors.value = {}
  portfolioHasEqw.value = false
  industryRecommendationApplied.value = false
  showParamGuide.value = false
  // 把比例默认值转成百分比显示；bps 字段小数→bps
  for (const k of PORTFOLIO_RATIO_FIELDS) {
    portfolioForm.value[k] = toPercent(portfolioForm.value[k], true)
  }
  for (const k of PORTFOLIO_BPS_FIELDS) {
    portfolioForm.value[k] = toBps(portfolioForm.value[k])
  }
  showPortfolioForm.value = true
}

async function openEditPortfolio(p: PortfolioItem) {
  editingPortfolioId.value = p.id
  portfolioFieldErrors.value = {}
  industryRecommendationApplied.value = false
  showParamGuide.value = false
  let detail: PortfolioItem
  try {
    detail = await getPortfolioDetail(p.id)
  } catch (e) {
    alert(`加载组合详情失败：${errMsg(e)}`)
    return
  }
  portfolioHasEqw.value = (detail.strategies || []).some(
    s => !!s.unlimited_equal_weight_enabled)
  portfolioForm.value = {
    name: detail.name, stock_pool_id: detail.stock_pool_id,
    stock_pool_ids: detail.stock_pool_ids?.length ? [...detail.stock_pool_ids] : [detail.stock_pool_id],
    benchmark_index: detail.benchmark_index || DEFAULT_BENCHMARK,
    initial_capital: detail.initial_capital, max_drawdown: detail.max_drawdown,
    daily_loss_limit: detail.daily_loss_limit, max_holdings: detail.max_holdings,
    priority: detail.priority ?? 0,
    min_commission: detail.min_commission ?? 5,
    buy_commission_rate: detail.buy_commission_rate ?? 0.00025,
    sell_commission_rate: detail.sell_commission_rate ?? 0.00025,
    stamp_duty_rate: detail.stamp_duty_rate ?? 0.0005,
    transfer_fee_rate: detail.transfer_fee_rate ?? 0.00001,
    slippage: detail.slippage ?? 0,
    risk_cooldown_days: detail.risk_cooldown_days ?? 1,
    trading_session: detail.trading_session, status: detail.status,
    price_limit_check_enabled: detail.price_limit_check_enabled,
    volume_limit_enabled: detail.volume_limit_enabled,
    volume_limit_ratio: detail.volume_limit_ratio,
    // 分钟级单次可下单量：NULL=回落到日线占比（现存组合 4%），表单按回落值展示
    minute_volume_limit_ratio: detail.minute_volume_limit_ratio ?? detail.volume_limit_ratio ?? 0.04,
    liquidity_caliber: detail.liquidity_caliber || 'same_day_bar',
    slippage_caliber: detail.slippage_caliber || 'same_day_bar',
    adaptive_slippage_enabled: detail.adaptive_slippage_enabled ?? true,
    slippage_impact_coef: detail.slippage_impact_coef ?? 0.1,
    // 每日参与率 + 跨日累积（默认关闭）：老后端/老组合无这些列 → 一律按关闭展示
    daily_participation_enabled: detail.daily_participation_enabled ?? false,
    daily_participation_ratio: detail.daily_participation_ratio ?? 0.1,
    participation_bar_share: detail.participation_bar_share ?? 0.004,
    participation_bar_volume_factor: detail.participation_bar_volume_factor ?? 1.0,
    intraday_granularity: detail.intraday_granularity || '5m',
    participation_max_days: detail.participation_max_days ?? 2,
    participation_min_slice_amount: detail.participation_min_slice_amount ?? 20000,
    participation_zero_volume_policy: detail.participation_zero_volume_policy || 'fallback_open',
    // sqrt 容量模型 v3：NULL 原样回显为空（留空=不覆盖），老后端无字段亦为空
    capacity_impact_k: detail.capacity_impact_k ?? null,
    capacity_daily_ratio_small: detail.capacity_daily_ratio_small ?? null,
    capacity_daily_ratio_large: detail.capacity_daily_ratio_large ?? null,
    capacity_5d_ratio_small: detail.capacity_5d_ratio_small ?? null,
    capacity_5d_ratio_large: detail.capacity_5d_ratio_large ?? null,
    capacity_large_turnover: detail.capacity_large_turnover ?? null,
    capacity_impact_base: detail.capacity_impact_base ?? null,
    capacity_impact_cap: detail.capacity_impact_cap ?? null,
    capacity_slice_ttl_bars: detail.capacity_slice_ttl_bars ?? null,
    capacity_volume_caliber: detail.capacity_volume_caliber || null,
    position_sizing: detail.position_sizing || 'dynamic',
    daily_loss_basis: detail.daily_loss_basis || 'equity',
    cash_enhance_enabled: detail.cash_enhance_enabled,
    cash_enhance_equity_threshold: detail.cash_enhance_equity_threshold,
    cash_enhance_position_ratio_threshold: detail.cash_enhance_position_ratio_threshold,
    equity_cap: detail.equity_cap ?? null,
    equity_cap_mode: detail.equity_cap_mode || 'cap',
    max_single_position_pct: detail.max_single_position_pct ?? null,
    min_cash_reserve_pct: detail.min_cash_reserve_pct ?? null,
    target_utilization: detail.target_utilization ?? null,
    market_gate_enabled: detail.market_gate_enabled ?? false,
    market_gate_engine: detail.market_gate_engine || 'python',
    market_gate_formula_name: detail.market_gate_formula_name || '',
    market_gate_indices: (detail.market_gate_indices || []).join(','),
    market_gate_vote_mode: detail.market_gate_vote_mode || 'any',
    market_gate_strength_threshold: detail.market_gate_strength_threshold ?? null,
    market_gate_bear_reduce_ratio: detail.market_gate_bear_reduce_ratio ?? 0,
    // 行业门控：响应里是独立对象，平铺进表单；缺失（老后端）按全关处理
    industry_gate_mode: detail.industry_settings?.industry_gate_mode || 'off',
    industry_rank_enabled: detail.industry_settings?.industry_rank_enabled ?? false,
    industry_max_per_industry: detail.industry_settings?.industry_max_per_industry ?? 2,
    industry_weight_enabled: detail.industry_settings?.industry_weight_enabled ?? false,
    industry_overbought_block: detail.industry_settings?.industry_overbought_block ?? false,
    industry_trail_tighten_enabled: detail.industry_settings?.industry_trail_tighten_enabled ?? false,
    industry_trail_tighten_ratio: detail.industry_settings?.industry_trail_tighten_ratio ?? 0.015,
    industry_bear_reduce_ratio: detail.industry_settings?.industry_bear_reduce_ratio ?? 0,
    industry_divergence_hint: detail.industry_settings?.industry_divergence_hint ?? false,
    // 名额分配口径（P0）：接口返回 code_order/random/industry/signal_strength，表单缺失会让下拉
    // 显示空白——即使已保存也看不见，只能在发起回测时临时覆盖。
    open_rank_mode: detail.industry_settings?.open_rank_mode || 'code_order',
    open_rank_seed: detail.industry_settings?.open_rank_seed ?? 20261207,
    strategies: [],
  }
  // 比例字段转百分比显示；bps 字段小数→bps
  for (const k of PORTFOLIO_RATIO_FIELDS) {
    portfolioForm.value[k] = toPercent(portfolioForm.value[k], true)
  }
  for (const k of PORTFOLIO_BPS_FIELDS) {
    portfolioForm.value[k] = toBps(portfolioForm.value[k])
  }
  showPortfolioForm.value = true
}

// 从 axios 错误里提取后端错误消息（统一响应 {code,message} 或 Pydantic 422 detail）
function errMsg(e: any): string {
  const d = e?.response?.data
  if (d?.message) return d.message
  if (Array.isArray(d?.detail)) return d.detail.map((x: { loc?: unknown[]; msg?: string }) => `${(x.loc || []).join('.')}: ${x.msg}`).join('; ')
  if (typeof d?.detail === 'string') return d.detail
  return e?.message || '请求失败'
}

// 后端跨字段错配提示（不拦截、只告警）：保存成功后展示，避免用户以为参数已按预期生效
function showConfigWarnings() {
  const list = (typeof takeLastApiWarnings === 'function' ? takeLastApiWarnings() : []) || []
  if (list.length) {
    alert(`已保存，但存在参数错配（运行期才生效，不拦截）：\n- ${list.join('\n- ')}`)
  }
}

async function submitPortfolio() {
  const payload = buildPortfolioPayload()
  // 单票上限/现金下限非法值走行内提示；其它门控仍走 alert。任一不通过都不发请求
  const pctOk = validateOptionalPctLimits()
  const gateMsg = validatePortfolioPayload(payload as unknown as Record<string, unknown>)
  if (gateMsg) { alert(gateMsg); return }
  if (!pctOk) return
  try {
    if (editingPortfolioId.value === null) {
      await createPortfolio(payload)
    } else {
      await updatePortfolio(editingPortfolioId.value, payload)
    }
  } catch (e) {
    alert(`保存失败：${errMsg(e)}`)
    return  // 弹窗保持打开，供用户修正
  }
  showPortfolioForm.value = false
  showConfigWarnings()
  loadPortfolios()
}

async function removePortfolio(id: number) {
  if (!confirm('确认删除该组合策略？子策略将一并删除。')) return
  try {
    await deletePortfolio(id)
  } catch (e) {
    alert(`删除失败：${errMsg(e)}`)
    return
  }
  expanded.value.delete(id)
  delete strategyCache.value[id]
  loadPortfolios()
}

// ===== 子策略 CRUD =====
function openCreateStrategy(pid: number) {
  strategyPortfolioId.value = pid
  editingStrategyId.value = null
  strategyForm.value = emptyStrategyForm()
  for (const k of STRATEGY_RATIO_FIELDS) {
    strategyForm.value[k] = toPercent(strategyForm.value[k], true)
  }
  // 新建默认 100% / 20 仓 / 5%，三者自洽 → 进入自动联动态
  singleRatioAuto.value = true
  showStrategyForm.value = true
}

function openEditStrategy(pid: number, s: StrategyDetail) {
  strategyPortfolioId.value = pid
  editingStrategyId.value = s.id
  strategyForm.value = {
    name: s.name, formula_id: s.formula_id, period: s.period, role: s.role,
    risk_eval_periods: s.risk_eval_periods ?? null,
    master_strategy_id: s.master_strategy_id,
    stock_pool_id: s.stock_pool_id ?? null,
    slave_exit_mode: s.slave_exit_mode ?? 'independent',
    capital_ratio: s.capital_ratio,
    max_positions: s.max_positions, single_open_ratio: s.single_open_ratio,
    stop_loss_ratio: s.stop_loss_ratio, take_profit_ratio: s.take_profit_ratio,
    trailing_stop_ratio: s.trailing_stop_ratio,
    add_position_threshold: s.add_position_threshold, max_add_count: s.max_add_count,
    add_position_ratio: s.add_position_ratio, reduce_position_ratio: s.reduce_position_ratio,
    rotation_enabled: s.rotation_enabled, rotation_momentum_bars: s.rotation_momentum_bars,
    rotation_hysteresis: s.rotation_hysteresis, regime_filter_enabled: s.regime_filter_enabled,
    trend_trailing_stop_ratio: s.trend_trailing_stop_ratio, trend_max_positions: s.trend_max_positions,
    market_gate_mode: s.market_gate_mode || 'inherit',
    exposure_cap_enabled: s.exposure_cap_enabled,
    unlimited_equal_weight_enabled: s.unlimited_equal_weight_enabled ?? false,
    single_position_cap_pct: s.single_position_cap_pct ?? 0.10,
    // force_trim 未实现（引擎不消费）→ 遗留值归一为 alert，避免下拉框空白
    single_position_cap_enforcement: s.single_position_cap_enforcement === 'force_trim'
      ? 'alert' : (s.single_position_cap_enforcement || 'alert'),
    equal_weight_min_position_amount: s.equal_weight_min_position_amount ?? 2000,
    equal_weight_batch_version: s.equal_weight_batch_version || 'eqw_v1',
    max_order_amount: s.max_order_amount ?? null,
    max_order_pct_equity: s.max_order_pct_equity ?? null,
    requote_enabled: s.requote_enabled ?? false,
    requote_max_attempts: s.requote_max_attempts ?? 2,
    requote_price_mode: s.requote_price_mode ?? 'tick',
    requote_max_slippage_ticks: s.requote_max_slippage_ticks ?? 5,
    risk_chase_ticks: s.risk_chase_ticks ?? 0,
    risk_chase_max_attempts: s.risk_chase_max_attempts ?? 0,
    split_order_enabled: s.split_order_enabled ?? false,
    split_order_threshold: s.split_order_threshold ?? 500000,
    split_order_count: s.split_order_count ?? null,
    split_order_min_qty: s.split_order_min_qty ?? null,
    split_order_interval_seconds: s.split_order_interval_seconds ?? null,
    split_order_interval_jitter: s.split_order_interval_jitter ?? false,
    split_order_volume_pct: s.split_order_volume_pct ?? null,
    risk_timing: s.risk_timing ?? 'next_day',
    reversal_disposition: s.reversal_disposition ?? 'close_next_open',
    signal_frequency: s.signal_frequency ?? null,
    signal_at: s.signal_at ?? '',
    signal_weekday: s.signal_weekday ?? null,
    signal_data_end: s.signal_data_end ?? null,
  }
  for (const k of STRATEGY_RATIO_FIELDS) {
    strategyForm.value[k] = toPercent(strategyForm.value[k], true)
  }
  // 编辑：已存值与「资金占比÷持仓数」一致才进自动态；刻意设过单仓占比则保留手工值
  const cap = num(strategyForm.value.capital_ratio)
  const n = num(strategyForm.value.max_positions)
  const sr = num(strategyForm.value.single_open_ratio)
  singleRatioAuto.value = cap !== null && n !== null && n > 0 && sr !== null
    && Math.abs(sr - cap / n) < 1e-6
  showStrategyForm.value = true
}

async function submitStrategy() {
  const pid = strategyPortfolioId.value!
  const payload = buildStrategyPayload()
  const gateMsg = validateStrategyPayload(payload as unknown as Record<string, unknown>)
  if (gateMsg) { alert(gateMsg); return }
  try {
    if (editingStrategyId.value === null) {
      await createStrategy(pid, payload)
    } else {
      await updateStrategy(pid, editingStrategyId.value, payload)
    }
  } catch (e) {
    alert(`保存失败：${errMsg(e)}`)
    return  // 弹窗保持打开，供用户修正
  }
  showStrategyForm.value = false
  showConfigWarnings()
  try {
    strategyCache.value[pid] = await getStrategies(pid)
  } catch (e) {
    // 刷新失败不阻塞主操作（保存已成功），清缓存让下次展开重新拉
    delete strategyCache.value[pid]
  }
  loadPortfolios()  // 刷新列表徽章（子策略计数来自组合列表数据）
}

async function removeStrategy(pid: number, s: StrategyDetail) {
  if (!confirm(`确认删除子策略「${s.name}」？`)) return
  try {
    await deleteStrategy(pid, s.id)
  } catch (e) {
    // 业务错误（如被回测交易引用）经拦截器 reject 或 HTTP 错误 → 统一 alert
    alert(`删除失败：${errMsg(e)}`)
    return
  }
  try {
    strategyCache.value[pid] = await getStrategies(pid)
  } catch (e) {
    delete strategyCache.value[pid]
  }
  loadPortfolios()  // 刷新列表徽章
}

// 表单字段是否显示（showIf 条件：函数=自定义，字符串=按 role 匹配，对象=按布尔/等值匹配）
function fieldVisible(
  fld: { showIf?: string | { key: string; equals: unknown } | ((form: Record<string, any>) => boolean) },
  form: Record<string, any>,
): boolean {
  if (!fld.showIf) return true
  if (typeof fld.showIf === 'function') return !!fld.showIf(form)
  if (typeof fld.showIf === 'string') return form.role === fld.showIf
  return form[fld.showIf.key] === fld.showIf.equals
}

// 股票池选择器行数据：来源/版本标记由后端字段给出（origin / pool_kind），
// 老接口缺字段时再按 code 兜底，避免选择器整块归错组。
function poolOptions(): PoolSelectOption[] {
  return stockPools.value.map(p => ({
    value: p.id,
    label: p.name,
    code: p.code,
    stockCount: p.stock_count || 0,
    memberVersion: p.member_version || 0,
    origin: p.origin || (p.source === 'tq_index' ? 'index'
      : p.code.startsWith('SEL_') ? 'internal'
        : /^\d{6}$/.test(p.code) ? 'index' : 'tdx'),
    poolKind: p.pool_kind,
  }))
}

// pool-select 专用选项源（保证类型与组件 props 一致）
function poolSelectOptions(src: string | undefined): PoolSelectOption[] {
  if (src === 'strategyPools') return [{ value: null, label: '继承组合级' }, ...poolOptions()]
  return poolOptions()
}

// 下拉内删除股票池成功：同步移除本地选项并清理表单里已选中的该池
function onPoolDeleted(id: number) {
  stockPools.value = stockPools.value.filter(p => p.id !== id)
  const ids = portfolioForm.value.stock_pool_ids
  if (Array.isArray(ids) && ids.includes(id)) {
    portfolioForm.value.stock_pool_ids = ids.filter((x: number) => x !== id)
  }
  if (strategyForm.value.stock_pool_id === id) strategyForm.value.stock_pool_id = null
}

/** 组合表单已选股池（用于 PIT 覆盖即时提示） */
const portfolioPoolIds = computed<number[]>(() =>
  (portfolioForm.value.stock_pool_ids || []).filter((v: unknown) => typeof v === 'number' && v > 0))

// 下拉选项源
function optionsOf(src: string | undefined, pid?: number) {
  if (!src) return []
  if (src === 'benchmarks') return BENCHMARK_OPTIONS.map(b => ({ value: b.code, label: `${b.name}（${b.code}）` }))
  if (src === 'pools') return poolOptions()
  if (src === 'strategyPools') return [
    { value: null, label: '继承组合级' },
    ...poolOptions(),
  ]
  if (src === 'sessions') return TRADING_SESSIONS.map(t => ({ value: t.value, label: `${t.label}（${t.value}）` }))
  if (src === 'formulas') return formulas.value.map(f => ({ value: f.id, label: f.name }))
  if (src === 'periods') return PERIODS.map(p => ({ value: p, label: p }))
  if (src === 'riskEvalPeriods') {
    // A（2026-12-25）：默认「跟随信号周期」（null = 后端 NULL = 等价旧行为）。
    // 已存值为多周期（如 "1m,5m"，仅经 API 配置）时追加一项，避免下拉框空白。
    const cur = strategyForm.value.risk_eval_periods
    const opts: { value: string | null; label: string }[] = [
      { value: null, label: '跟随信号周期（默认）' },
      ...PERIODS.map(p => ({ value: p as string | null, label: p })),
    ]
    if (cur && !PERIODS.includes(cur)) {
      opts.push({ value: cur, label: `${cur}（多周期）` })
    }
    return opts
  }
  if (src === 'roles') return ROLES.map(r => ({ value: r.value, label: r.label }))
  if (src === 'slaveExitModes') return SLAVE_EXIT_MODES.map(m => ({ value: m.value, label: m.label }))
  if (src === 'positionSizings') return POSITION_SIZINGS.map(s => ({ value: s.value, label: s.label }))
  if (src === 'dailyLossBases') return DAILY_LOSS_BASES.map(s => ({ value: s.value, label: s.label }))
  if (src === 'equityCapModes') return EQUITY_CAP_MODES.map(s => ({ value: s.value, label: s.label }))
  if (src === 'liquidityCalibers') return LIQUIDITY_CALIBERS.map(s => ({ value: s.value, label: s.label }))
  if (src === 'slippageCalibers') return SLIPPAGE_CALIBERS.map(s => ({ value: s.value, label: s.label }))
  if (src === 'intradayGranularities') return INTRADAY_GRANULARITIES.map(s => ({ value: s.value, label: s.label }))
  if (src === 'zeroVolumePolicies') return ZERO_VOLUME_POLICIES.map(s => ({ value: s.value, label: s.label }))
  if (src === 'capacityVolumeCalibers') return CAPACITY_VOLUME_CALIBERS.map(s => ({ value: s.value, label: s.label }))
  if (src === 'industryGateModes') return INDUSTRY_GATE_MODES.map(s => ({ value: s.value, label: s.label }))
  if (src === 'openRankModes') return [
    { value: 'code_order', label: '到达顺序（池内代码升序，确定性）' },
    { value: 'random', label: '随机（固定种子，可复现）' },
    { value: 'industry', label: '行业强弱排序' },
    { value: 'signal_strength', label: '信号强度排序（新）' },
  ]
  if (src === 'riskTimings') return RISK_TIMINGS.map(t => ({ value: t.value, label: t.label }))
  if (src === 'capEnforcements') return CAP_ENFORCEMENTS.map(t => ({ value: t.value, label: t.label }))
  if (src === 'reversalDispositions') return REVERSAL_DISPOSITIONS.map(t => ({ value: t.value, label: t.label }))
  if (src === 'requotePriceModes') return [
    { value: 'tick', label: '固定 1 档（原行为）' },
    { value: 'adaptive', label: '按最新价自适应（受最大档数限制）' },
  ]
  if (src === 'gateEngines') return MARKET_GATE_ENGINES.map(e => ({ value: e.value, label: e.label }))
  if (src === 'gateVoteModes') return MARKET_GATE_VOTE_MODES.map(e => ({ value: e.value, label: e.label }))
  if (src === 'gateModes') return MARKET_GATE_MODES.map(e => ({ value: e.value, label: e.label }))
  if (src === 'signalFrequencies') return [
    { value: null, label: '跟随周期（period）' },
    ...SIGNAL_FREQUENCIES.map(f => ({ value: f, label: f })),
  ]
  if (src === 'signalDataEnds') return [
    { value: null, label: '按频率默认（1d/日内=current，1w/1mon=completed）' },
    { value: 'current', label: 'current（当前）' },
    { value: 'completed', label: 'completed（已完成）' },
  ]
  if (src === 'masters') return (pid ? masterOptions(pid, editingStrategyId.value) : []).map(m => ({ value: m.id, label: m.name }))
  return []
}

// 子策略列表行的预警调度摘要：「信号 1d@15:05」「信号 1w@09:00 周一 已完成」；未配置=跟随周期
function signalScheduleLabel(s: {
  period: string
  signal_frequency?: string | null
  signal_at?: string | null
  signal_weekday?: number | null
  signal_data_end?: string | null
}): string {
  const freq = s.signal_frequency || s.period
  let label = `信号 ${freq}`
  if (s.signal_at) label += `@${s.signal_at}`
  if (freq === '1w' && s.signal_weekday) {
    label += ` ${WEEKDAY_LABELS[s.signal_weekday] || `周${s.signal_weekday}`}`
  }
  if (s.signal_data_end === 'completed') label += ' 已完成'
  return label
}

onMounted(loadPortfolios)
</script>

<template>
  <div>
    <PageHeader title="组合策略">
      <button @click="openCreatePortfolio" class="btn btn-primary">+ 新建组合</button>
    </PageHeader>

    <div v-if="loading" class="card" style="padding:12px"><p>加载中…</p></div>
    <div v-else class="card table-wrap">
      <table>
        <thead><tr><th>ID</th><th>名称</th><th>股票池</th><th>子策略</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          <template v-for="p in portfolios" :key="p.id">
            <tr>
              <td style="color:var(--ink-soft)">#{{ p.id }}</td>
              <td>
                <button class="btn btn-sm toggle-expand" @click="toggleExpand(p)">
                  {{ expanded.has(p.id) ? '▼' : '▶' }}
                </button>
                {{ p.name }}
              </td>
              <td>{{ poolNames(p.stock_pool_ids, p.stock_pool_id) }}</td>
              <td><span class="badge badge-blue">{{ p.strategies.length }} 个子策略</span></td>
              <td><span class="badge" :class="p.status === 'active' ? 'badge-green' : 'badge-gray'">{{ p.status === 'active' ? '运行中' : '已归档' }}</span></td>
              <td>
                <button @click="openEditPortfolio(p)" class="btn btn-sm btn-primary">编辑</button>
                <button @click="removePortfolio(p.id)" class="btn btn-sm btn-danger" style="margin-left:6px">删除</button>
              </td>
            </tr>
            <!-- 树状子策略子行 -->
            <tr v-for="s in (expanded.has(p.id) ? (strategyCache[p.id] || []) : [])" :key="`${p.id}-${s.id}`" class="strategy-sub-row">
              <td></td>
              <td colspan="5">
                <div class="sub-strategy-row">
                  <span class="sub-strategy-name">{{ ROLES.find(r => r.value === s.role)?.label || s.role }} · {{ s.name }}</span>
                  <span class="sub-strategy-meta">{{ formulaName(s.formula_id) }} · {{ s.period }} · 资金 {{ (s.capital_ratio * 100).toFixed(0) }}% · {{ signalScheduleLabel(s) }}</span>
                  <span v-if="s.signal_source === 'external_file'" class="badge badge-orange" data-test="external-binding-badge"
                        title="来源=外部文件：回测跳过该公式，实盘由预警文件注入">外部文件绑定</span>
                  <span class="sub-strategy-actions">
                    <button @click="openEditStrategy(p.id, s)" class="btn btn-sm btn-primary">编辑</button>
                    <button @click="removeStrategy(p.id, s)" class="btn btn-sm btn-danger" style="margin-left:6px">删除</button>
                  </span>
                </div>
              </td>
            </tr>
            <!-- 展开区域的[+新建子策略] -->
            <tr v-if="expanded.has(p.id)" class="strategy-add-row">
              <td></td>
              <td colspan="5">
                <button @click="openCreateStrategy(p.id)" class="btn btn-sm signal-add" style="margin:0">+ 新建子策略</button>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
      <div v-if="portfolios.length === 0" class="empty-state"><p>暂无组合策略</p></div>
    </div>

    <!-- ============ 组合编辑 Modal ============ -->
    <div v-if="showPortfolioForm" class="modal-overlay modal-lg modal-dense modal-dense--3col" @click.self="showPortfolioForm = false">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">{{ editingPortfolioId === null ? '新建组合' : '编辑组合' }}</h3>
          <button class="btn btn-sm" @click="showGuide = true" data-field="guide-toggle">📖 配置指南</button>
        </div>

        <div class="modal-body">
          <div v-for="g in PORTFOLIO_GROUPS" :key="g.title">
            <label class="group-label">{{ g.title }}<span v-if="g.hint" class="group-hint">{{ g.hint }}</span></label>
            <div v-if="g.title.startsWith('行业门控')" class="industry-preset-bar">
              <button type="button" class="btn btn-sm btn-primary" data-action="apply-industry-recommend" @click="applyIndustryRecommendation">应用推荐配置（A+B）</button>
              <button type="button" class="btn btn-sm" data-action="toggle-param-guide" @click="showParamGuide = !showParamGuide">
                {{ showParamGuide ? '收起参数指南' : '参数怎么设？' }}
              </button>
              <span class="industry-preset-note" data-test="industry-recommend-note">
                {{ industryRecommendationApplied
                  ? '已填入：行业放行=relief、跨策略排序=开、同行业上限=2；C/D/E/F 保持关闭。点「确认」保存后才写入组合设置并生效。'
                  : '推荐：行业放行=relief + 跨策略排序=开 + 同行业上限=2，其余关闭。点击只填入表单，仍需点「确认」保存后才生效。' }}
              </span>
            </div>
            <div v-if="g.title.startsWith('行业门控') && showParamGuide" class="industry-param-guide" data-test="industry-param-guide">
              <ParameterGuide />
            </div>
            <div class="field-grid portfolio-fields">
              <div
                v-for="fld in g.fields" :key="fld.key"
                v-show="fieldVisible(fld, portfolioForm)"
                class="field-row"
                :class="[fld.span === 2 ? 'field-span-2' : '', ((fld.type === 'percent' && fld.hint) || fld.hintBelow || fld.evidence || portfolioFieldErrors[fld.key]) ? 'field-row--hinted' : '']"
              >
                <FieldLabel :text="portfolioFieldLabel(fld)" :tag="fld.tag?.text" :tone="fld.tag?.tone" />
                <label v-if="fld.type === 'switch'" class="switch-row">
                  <input type="checkbox" :data-field="fld.key" v-model="portfolioForm[fld.key]" />
                  <span v-if="fld.hint" class="field-hint">{{ fld.hint }}</span>
                </label>
                <input
                  v-else-if="fld.type === 'text' || fld.type === 'number' || fld.type === 'percent'"
                  :type="fld.type === 'percent' ? 'number' : fld.type"
                  :data-field="fld.key"
                  v-model="portfolioForm[fld.key]"
                  :placeholder="fld.placeholder"
                  @input="clearPortfolioFieldError(fld.key)"
                />
                <PoolMultiSelect v-else-if="fld.type === 'pool-multi-select'" :field="fld.key"
                                 :options="poolSelectOptions(fld.options)" v-model="portfolioForm[fld.key]"
                                 @deleted="onPoolDeleted" />
                <PoolSelect v-else-if="fld.type === 'pool-select'" :field="fld.key"
                            :options="poolSelectOptions(fld.options)" v-model="portfolioForm[fld.key]"
                            @deleted="onPoolDeleted" />
                <select v-else class="field-select" :data-field="fld.key" v-model="portfolioForm[fld.key]">
                  <option v-for="o in optionsOf(fld.options)" :key="o.value ?? 'null'" :value="o.value">{{ o.label }}</option>
                </select>
                <span v-if="fld.type === 'percent'" class="field-suffix">%</span>
                <span v-if="(fld.type === 'percent' || fld.hintBelow) && fld.hint" class="field-hint field-hint--below">{{ fld.hint }}</span>
                <span v-if="fld.evidence" class="field-evidence" :data-evidence="fld.key">{{ fld.evidence }}</span>
                <span v-if="portfolioFieldErrors[fld.key]" class="field-error" data-test="portfolio-field-error">{{ portfolioFieldErrors[fld.key] }}</span>
              </div>
            </div>
            <PitCoverageHint v-if="g.title === '基本信息'" :pool-ids="portfolioPoolIds"
                             :pit-enabled="!!portfolioForm.pool_pit_enabled" />
            <div v-if="g.title.startsWith('每日参与率') && participationLegacyHint(portfolioForm)"
                 class="participation-legacy-hint" data-test="participation-legacy-hint">
              <span>
                当前沿用旧参数（bar_share 10%、顺延 3 天）——存量组合的 v2 口径；新默认是
                0.4% 与 2 天。不改也能正常保存。
                <b>整组参数仅回测生效，实盘会话不读。</b>
              </span>
              <button type="button" class="btn btn-sm" data-action="use-participation-defaults"
                      @click="applyParticipationDefaults">改用新默认</button>
            </div>
          </div>
        </div>

        <div class="modal-actions">
          <button @click="submitPortfolio" class="btn btn-primary">确认</button>
          <button @click="showPortfolioForm = false" class="btn">取消</button>
        </div>
      </div>
    </div>

    <!-- ============ 配置指南 Modal（动态仓位完整设置说明）============ -->
    <div v-if="showGuide" class="modal-overlay modal-lg" @click.self="showGuide = false">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">配置指南</h3>
          <button class="btn btn-sm" @click="showGuide = false">关闭</button>
        </div>
        <div class="modal-body" style="margin-top:12px">
          <div class="form-group">
            <label class="group-label">一、动态仓位模式（按步骤设置）</label>
            <div class="guide-block">
              <p class="guide-step"><b>① 仓位模型 → 「动态净资产」</b>：资金随净值滚动放大，盈利复投。</p>
              <p class="guide-step"><b>② 容量上限 equity_cap（关键）</b>：防止复利后单仓超限。
                单仓规模 = 单仓比例 × 资金占比 × 容量上限。若期望单仓 ≤ 100 万、单仓比例 15%、资金占比 0.9，
                则 <code>容量上限 = 100万 ÷ (0.15×0.9) ≈ 740万</code>。净值超上限后仓位封顶、超额现金闲置。</p>
              <p class="guide-step"><b>③ 成交量约束 → 开启，占比 1%~3%</b>：单笔不超当日成交量的该比例，
                防止大单"吃满流动性"、回测价失真。实盘机构通常 ≤1-2%；10% 仅适合超大盘股。</p>
              <p class="guide-step"><b>④ 自适应滑点 → 开启，冲击系数 10%</b>：滑点随订单量占成交量比例上浮，
                模拟真实市场冲击成本。</p>
              <p class="guide-step"><b>⑤ 发起回测 → 高级选项勾选「费用预留」</b>：买入审批含佣金，防现金为负。
                也可临时开关成交量/容量/自适应滑点做 A/B 对比（不改组合配置）。</p>
              <p class="guide-note">顺序建议：先设容量上限 + 成交量约束跑基准，再叠加自适应滑点/费用预留，
                逐层观察收益衰减是否合理。</p>
              <p class="guide-note" style="color:var(--red)"><b>⚠️ 常见坑</b>：动态仓位 + 不设容量上限 → 复利后单仓可能达数百万，
                实盘无法成交。实测：净值 5200 万时单仓 = 520 万；设容量上限 1000 万后单仓封顶 100 万。</p>
            </div>
          </div>

          <div class="form-group">
            <label class="group-label">二、各设置说明（按需查阅）</label>
            <div class="guide-block">
              <table>
                <thead><tr><th>设置</th><th>位置</th><th>默认</th><th>说明</th></tr></thead>
                <tbody>
                  <tr><td>仓位模型</td><td>仓位与现金管理</td><td>动态</td>
                      <td>动态=按当前净值分配资金（复利）；固定=按初始资金（保守）。</td></tr>
                  <tr><td>容量上限</td><td>仓位与现金管理</td><td>不设上限</td>
                      <td>动态仓位的资金封顶；净值超上限后仓位不再放大（模拟超容量撤回/封盘）。</td></tr>
                  <tr><td>涨跌停校验</td><td>执行真实感</td><td>开</td>
                      <td>默认开启。回测：涨停买不进/跌停卖不出，延后重试；实盘：下单前拦截（拒单 + 决策事件），仅通达信 TQ / 同花顺通道可校验，QMT/掘金桥无前收数据恒放行。</td></tr>
                  <tr><td>成交量约束</td><td>执行真实感</td><td>开</td>
                      <td>新建默认开启。单笔成交 ≤ 当日成交量 × 占比，超限缩量或延后。</td></tr>
                  <tr><td>自适应滑点</td><td>执行真实感</td><td>开</td>
                      <td>新建默认开启。有效滑点 = 基础滑点 + 冲击系数×订单量/(当日量×100)，封顶 10%。</td></tr>
                  <tr><td>费用预留</td><td>发起回测→高级选项</td><td>开</td>
                      <td>发起回测默认勾选。买入审批含佣金，避免现金为负（run 级，单次回测生效）。</td></tr>
                  <tr><td>IS/OOS 门槛</td><td>发起回测→高级选项</td><td>开</td>
                      <td>发起回测默认勾选、比例 0.3。回测完成时评估 OOS CAGR ≥ 比例×IS CAGR，防样本内过拟合。</td></tr>
                  <tr><td>评估口径</td><td>发起回测→高级选项</td><td>绝对</td>
                      <td>绝对=年化/回撤/卡玛；相对=信息比率/超额/下行捕获。</td></tr>
                </tbody>
              </table>
            </div>
          </div>

          <div class="form-group">
            <label class="group-label">三、风控规则（止损/止盈/移动止损）</label>
            <div class="guide-block">
              <p class="guide-step"><b>信号优先级</b>：风控信号（止损/止盈/移动止损）&gt; 公式信号（OPEN/ADD/REDUCE/CLOSE）。
                同一 bar 内风控先于开仓执行，避免刚开仓就被风控平掉。</p>
              <p class="guide-step"><b>止损 stop_loss（阈值如 5%）</b>：<code>(成本价 - 现价) / 成本价 ≥ 5%</code> 触发，
                控制单笔最大亏损。"收盘触发、次日开盘成交"，跳空低开时实际损失可能超线。</p>
              <p class="guide-step"><b>止盈 take_profit（阈值如 30%）</b>：<code>(现价 - 成本价) / 成本价 ≥ 30%</code> 触发，
                捕获极端行情的大肉。</p>
              <p class="guide-step"><b>移动止损 trailing_stop（阈值如 3%）</b>：跟踪持仓期间最高价（只升不降），
                <code>(最高价 - 现价) / 最高价 ≥ 3%</code> 触发。价格上涨时止损线上移锁盈，
                价格未超买入价时相当于 3% 止损。是策略的核心出场机制。</p>
              <p class="guide-note"><b>实测数据（精选组合 6 年回测）</b>：移动止损贡献了 <b>71.4%</b> 的总利润，
                胜率 56.5%、盈亏比 3.11；止损全亏（保险费）、止盈全赚（大肉）。
                三者配合实现"截断亏损、让利润奔跑"。</p>
            </div>
          </div>

          <div class="form-group">
            <label class="group-label">四、验证与风控提示</label>
            <div class="guide-block">
              <p class="guide-note">· 回测完成后详情页自动给出「🧪 验证结论」：容量健康、危机防御、样本外引用——若提示
                "含不可实现仓位"，请设容量上限或开启成交量约束后重跑。</p>
              <p class="guide-note">· 最大回撤受 3-5% 止损 + 移动止损 + 熔断控制，但止损按"收盘触发、次日开盘成交"，
                跳空低开时实际损失可能超过止损线。</p>
              <p class="guide-note">· 动态仓位下建议先用「回归验证」（walk-forward）做样本外检验，再决定是否实盘。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">五、本轮新增组合级开关（2026-11-18，默认关闭）</label>
            <div class="guide-block">
              <p class="guide-step"><b>下单优先级 priority</b>：默认 0。同一 bar 多组合并发时数值越大越先分配资金并下单；
                0＝按默认顺序。改后<b>需重启实盘会话</b>。</p>
              <p class="guide-step"><b>门控多指数投票</b>：market_gate_indices 默认空（只用基准指数）；vote_mode=any
                （任一空头即拦，旧语义）/ majority / all；strength_threshold=0（不设空头强度门槛）；
                bear_reduce_ratio=0（空头只拦开仓、不减仓）。改后<b>需重启实盘会话</b>。</p>
              <p class="guide-step"><b>熔断动作 breaker_action</b>：默认 halt（只停开仓，不减仓、不通知）；
                notify=仅通知、half=减半仓、liquidate=清仓，均为显式选择，改后<b>需重启实盘会话</b>。</p>
              <p class="guide-step"><b>公司行为 / 时点股票池</b>：corporate_actions_enabled、
                dividend_reinvest_enabled、suspension_dispose_days、delist_force_close_enabled、pool_pit_enabled
                均默认 0；关闭＝不应用公司行为、不处置长期停牌/退市（退市只记 notice）、按静态股票池判定。
                改后<b>需重启实盘会话</b>（回测按次生效）。</p>
              <p class="guide-step"><b>多股票池混合</b>：组合可同时选多个池，交易域＝各池成分<b>并集</b>；第一项为
                主池（兼容旧字段）。<b>PIT 已天然支持多池</b>：按 code 合并各池的成分区间，当日任一池在池即放行开仓，
                卖出/风控不受影响。回测与实盘同口径，无需额外配置。</p>
              <p class="guide-step"><b>PIT 默认策略</b>：挂指数成分池（26 个指数池，含国证系列）的组合在<b>新建或换池时
                自动开启</b>；挂选股版本池时<b>挂接即开</b>；你显式关闭后不会被再次自动打开。</p>
              <p class="guide-step"><b>pool_pit_enabled 开启后</b>：按成分调整表（stock_pool_memberships）的区间
                判当日成分；当日不在池只禁开仓/加仓，<b>已持仓被调出只留痕、不强制卖出</b>（卖出与风控照旧，
                决策事件记 pool_exit_holding）。该指数未导入成分表时按当前成分 fail-open，此时不能当 PIT 结果用。
                回测发起时可用「时点股票池」三档临时覆盖（默认跟随组合 / 开 / 关），覆盖值写入
                params_snapshot.pool_timeline 并在详情页与导出报告标注。</p>
              <p class="guide-note">· 资金池模式（capital_pool_mode=off、capital_pool_rebalance_enabled=0）
                属于会话级开关，见实盘页「配置指南」；组合级不重复配置。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">六、行业门控字段（2026-11-22 补充）</label>
            <div class="guide-block">
              <table>
                <thead><tr><th>字段</th><th>含义</th><th>取值范围</th><th>默认值</th><th>回测/实盘继承</th></tr></thead>
                <tbody>
                  <tr><td><code>industry_gate_mode</code></td>
                      <td>行业门控放行档：off 不读行业数据；relief 仅大盘空头时按行业放行；strict 常开拦非多头</td>
                      <td>off / relief / strict</td><td>off</td>
                      <td>双端继承（portfolio_settings.json，回测与实盘同读）</td></tr>
                  <tr><td><code>industry_rank_enabled</code></td>
                      <td>跨策略 OPEN 排序开关（同一 bar 内统一排序，行业强的优先）</td>
                      <td>true / false</td><td>false</td>
                      <td>双端继承</td></tr>
                  <tr><td><code>industry_max_per_industry</code></td>
                      <td>同行业持仓上限；只在跨策略排序开启时生效</td>
                      <td>整数 ≥1</td><td>2</td>
                      <td>双端继承</td></tr>
                  <tr><td><code>industry_weight_enabled</code></td>
                      <td>行业强度权重：按行业强度放大 OPEN 定量，不改选股与卖点</td>
                      <td>true / false</td><td>false</td>
                      <td>双端继承</td></tr>
                  <tr><td><code>industry_overbought_block</code></td>
                      <td>行业超买停开仓：行业强度 z≥2.5 时拦新仓</td>
                      <td>true / false</td><td>false</td>
                      <td>双端继承</td></tr>
                  <tr><td><code>industry_trail_tighten_enabled</code> / <code>industry_trail_tighten_ratio</code></td>
                      <td>行业转空收紧移动止损：与个股移动止损取更紧者</td>
                      <td>true/false；比例 0~1</td><td>false / 0.015</td>
                      <td>双端继承</td></tr>
                  <tr><td><code>industry_bear_reduce_ratio</code></td>
                      <td>行业空头减仓比例；与大盘空头档 <code>market_gate_bear_reduce_ratio</code> 取 max、不叠加</td>
                      <td>0~1（0=关）</td><td>0</td>
                      <td>双端继承</td></tr>
                  <tr><td><code>industry_divergence_hint</code></td>
                      <td>大盘-行业背离看板提示：只做展示、不进决策；开启会按行业门控同口径取 881 行业日线（有取数开销）</td>
                      <td>true / false</td><td>false</td>
                      <td>仅看板；组合弹窗「行业门控」区可勾选</td></tr>
                  <tr><td><code>open_rank_seed</code></td>
                      <td>随机档固定种子：相同种子 + 相同代码的打散结果可复现；仅 open_rank_mode=random 生效</td>
                      <td>0~2147483647 整数</td><td>20261207</td>
                      <td>双端继承；非随机档隐藏且提交时不携带（已保存值保留但不起作用）</td></tr>
                </tbody>
              </table>
              <p class="guide-note">· 行业分类数据缺失时门控 fail-open（不拦），不阻断交易；基准指数日线不足时门控状态右移一日，避免前视。</p>
              <p class="guide-note">· 怎么选、为什么、反例与实测记录 id，见「行业门控」区上方的「参数怎么设？」。</p>
            </div>
            <div class="guide-block" data-test="sqrt-capacity-guide">
              <p class="guide-step"><b>sqrt 容量模型（v3 因果口径，仅回测、可选压测档）</b>：
                本组 10 个参数留空＝不覆盖（按引擎默认），只要回测弹窗「容量模型」未选 <code>sqrt</code> 就完全不读。
                使用方式：组合表单「sqrt 容量模型参数」填默认值（可选）→ 发起回测 → 容量模型选 <code>sqrt</code>（v3）→
                如需按次调整，展开弹窗「sqrt 高级参数」覆盖；与「每日参与率」二选一、不并行。</p>
              <p class="guide-step"><b>v3 口径</b>：日线预算用严格早于当日的前 5 日均量/均成交额（分钟周期用因果累计），
                冲击分母默认 <code>prev5d_avg</code>，大盘按前 5 日均成交额判定，残量按交易日顺延（同日多 bar 不重复消耗 TTL）。
                总冲击 = <code>组合滑点 + impact_base + k×√参与率</code>，<code>impact_base</code> 默认 0 以避免与 slippage 双计。</p>
              <p class="guide-step"><b>整定起点（非生产默认）</b>：<code>k=0.02~0.03</code>、<code>impact_base=0</code>、
                单日中小盘 1%~2%、5 日中小盘 3%~5%、<code>volume_caliber=prev5d_avg</code>、TTL=3 交易日。
                版本串由实际生效参数生成（<code>v3-sqrt-…</code>），不同参数的结果不可直接混比。</p>
            </div>
          </div>
        </div>
        <div class="modal-actions">
          <button @click="showGuide = false" class="btn btn-primary">知道了</button>
        </div>
      </div>
    </div>

    <!-- ============ 子策略编辑 Modal ============ -->
    <div v-if="showStrategyForm" class="modal-overlay modal-lg modal-dense" @click.self="showStrategyForm = false">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">{{ editingStrategyId === null ? '新建子策略' : '编辑子策略' }}</h3>
          <button class="btn btn-sm" @click="showStrategyGuide = true" data-field="strategy-guide-toggle">📖 配置指南</button>
        </div>

        <div class="modal-body">
          <div v-if="MINUTE_PERIODS.includes(strategyForm.period)" class="minute-live-notice"
               data-test="minute-live-notice">
            <strong>分钟级（日线以下）回测 ≠ 实盘：三类结构性差异</strong>
            <p>回测按「完整分钟 bar + 下一根开盘必成交」算，实盘受取数、限价成交、参数不继承影响，收益/回撤不能线性外推。</p>
            <ol>
              <li><b>取数</b>：回测 TQ 原生分钟线；实盘三级取数（自有库→快照→原生，默认全开，自有库与回测同源）。原生依赖外部 TDX 工具持续写盘，停写 &gt;180s 自动回落快照并留痕；快照可能丢 bar、首根不全、成交量串位。下载器仅在实盘会话运行时拉数。</li>
              <li><b>成交</b>：回测下一根开盘必成交；实盘信号 bar 收盘挂限价、默认不追价、180s 未成交撤单。<b>离线实测</b>约 7.2% 买单 / 7.9% 卖单在信号价无成交，均价偏劣。</li>
              <li><b>绑定</b>：只绑定不继承，实盘按当前策略行重建，不继承策略、周期、risk_timing、追价、单笔上限、复权；分钟策略「次日执行」不生效。</li>
            </ol>
            <p>注：风控评估时点由策略周期 + 会话「盘中逐 1m 风控」开关决定，与数据源无关。</p>
          </div>
          <div v-for="g in STRATEGY_GROUPS" :key="g.title">
            <label class="group-label">{{ g.title }}<span v-if="g.hint" class="group-hint">{{ g.hint }}</span></label>
            <div v-if="g.title === '资金参数'" class="position-fit-bar" data-test="position-fit-bar">
              <button type="button" class="btn btn-sm" data-action="apply-single-ratio"
                      @click="applySuggestedSingleRatio">按持仓数均分单仓占比</button>
              <span class="position-fit-note" data-test="position-fit-note">
                建议单仓占比 = 资金占比 ÷ 最大持仓 =
                {{ suggestedSingleRatio() === null ? '—' : suggestedSingleRatio() + '%' }}
                <template v-if="singleRatioAuto">（自动联动中，改持仓数/资金占比会自动重算）</template>
                <template v-else>（已手工设定，不再自动覆盖）</template>
              </span>
            </div>
            <div v-if="g.title === '资金参数' && positionFitHint" class="position-fit-hint"
                 data-test="position-fit-hint">{{ positionFitHint }}</div>
            <div class="field-grid strategy-fields">
              <div
                v-for="fld in g.fields" :key="fld.key"
                v-show="fieldVisible(fld, strategyForm)"
                class="field-row"
                :class="[fld.span === 2 ? 'field-span-2' : '', rowHasBelowHint(fld) ? 'field-row--hinted' : '']"
              >
                <FieldLabel :text="strategyFieldLabel(fld)" />
                <!-- 复选框只跟一个短状态词，长说明一律另起一行（下方 field-hint--below） -->
                <label v-if="fld.type === 'switch'" class="switch-row">
                  <input type="checkbox" :data-field="fld.key" v-model="strategyForm[fld.key]" />
                  <span class="switch-text">{{ strategyForm[fld.key] ? '已开启' : '未开启' }}</span>
                </label>
                <input
                  v-else-if="fld.type === 'text' || fld.type === 'number' || fld.type === 'percent'"
                  :type="fld.type === 'percent' ? 'number' : fld.type"
                  :data-field="fld.key"
                  v-model="strategyForm[fld.key]"
                  :placeholder="fld.placeholder"
                  @input="fld.key === 'single_open_ratio' && (singleRatioAuto = false)"
                />
                <PoolSelect v-else-if="fld.type === 'pool-select'" :field="fld.key"
                            :options="poolSelectOptions(fld.options)"
                            v-model="strategyForm[fld.key]" @deleted="onPoolDeleted" />
                <select v-else class="field-select" :data-field="fld.key" v-model="strategyForm[fld.key]">
                  <option v-for="o in optionsOf(fld.options, strategyPortfolioId!)" :key="o.value ?? 'null'" :value="o.value">{{ o.label }}</option>
                </select>
                <span v-if="fld.type === 'percent'" class="field-suffix">%</span>
                <!-- 字段说明：独立一行小字（switch 与 hintBelow 都走这里），与输入框左缘对齐 -->
                <span v-if="rowHasBelowHint(fld)" class="field-hint field-hint--below">{{ fld.hint }}</span>
              </div>
            </div>
          </div>
          <div v-if="bindingFormula" class="external-binding-panel" data-test="external-binding-panel">
            <label class="group-label">外部信号绑定（来源=外部文件）</label>
            <p class="external-binding-line">
              公式 <b>{{ bindingFormula.name }}</b> · 来源 <b>外部文件</b> · 方向 <b>买入</b> ·
              绑定周期 <b>{{ strategyForm.period || '—' }}</b>
            </p>
            <p class="external-binding-line">
              风控评估周期：<b>{{ strategyForm.risk_eval_periods || strategyForm.period || '—' }}</b>
              <span class="external-binding-muted">
                （默认跟随策略周期；可设为 5m/1m 让风控更敏感——与绑定周期是两件事：
                绑定周期只决定文件信号按哪个周期注入，信号仍按策略周期计算）
              </span>
            </p>
            <p class="external-binding-hint">
              一条绑定建议对应一个专用子策略，共用一个策略会共用同一套风控。
              文件没有方向列，卖出一律走本策略风控（止损/止盈/移动止损）；
              退出模式与最长持有交易日为会话级（exit_mode / time_stop_bars）。
              回测会跳过该公式并标注「未参与回测」，会话无需先跑空回测。
            </p>
            <button type="button" class="btn btn-sm" data-action="apply-1m-template"
                    @click="applyOneMinuteTemplate">
              套用 1m 短线模板（止盈 6% / 止损 3%）
            </button>
          </div>
        </div>

        <div class="modal-actions">
          <button @click="submitStrategy" class="btn btn-primary">确认</button>
          <button @click="showStrategyForm = false" class="btn">取消</button>
        </div>
      </div>
    </div>

    <!-- ============ 子策略配置指南 Modal ============ -->
    <div v-if="showStrategyGuide" class="modal-overlay modal-lg" @click.self="showStrategyGuide = false">
      <div class="modal-content">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <h3 style="margin:0">子策略配置指南</h3>
          <button class="btn btn-sm" @click="showStrategyGuide = false">关闭</button>
        </div>
        <div class="modal-body" style="margin-top:12px">
          <div class="form-group">
            <label class="group-label">一、仓位与下单参数</label>
            <div class="guide-block">
              <p class="guide-step"><b>资金占比 capital_ratio</b>：本策略可动用的组合资金比例（持仓上限，非预分），
                多策略之和可超 100%。</p>
              <p class="guide-step"><b>最大持仓 max_positions + 单仓比例 single_open_ratio</b>：决定每次开仓量 =
                单仓比例 × 资金占比 × 仓位基座。如 6 仓 × 15% × 0.9 = 满仓 81%。</p>
              <p class="guide-step"><b>止损/止盈/移动止损</b>：止损按成本、止盈按成本、移动止损按持仓期间最高价
                （收盘触发、次日开盘成交，跳空低开实际损失可能超线）。
                信号优先级：风控 &gt; 公式信号，同一 bar 风控先于开仓执行。</p>
              <p class="guide-step"><b>移动止损是核心出场</b>：跟踪持仓期间最高价（只升不降），
                从最高价回撤 ≥ 阈值（如 3%）即卖出。价格上涨→止损线上移锁盈；
                价格未超买入价→相当于阈值比例的固定止损。实测贡献约 70% 总利润。</p>
              <p class="guide-step"><b>加仓 add_position_threshold / max_add_count / add_position_ratio</b>：
                threshold=-1=任何价格都加；max_add_count=加仓次数上限（0=禁加仓）。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">二、可选增强（默认关，开启才生效）</label>
            <div class="guide-block">
              <p class="guide-step"><b>OPEN 择优轮动（B4）</b>：满槽时新信号动量 ≥ 最弱持仓 + 滞后阈值 → 轮出最弱换入。
                轮动动量窗口=看多少根 bar 的涨幅。</p>
              <p class="guide-step"><b>市场状态闸（B5）</b>：基准周线 bull 态时用 trend_* 覆盖移动止损/最大持仓，
                其余状态回落原参数。</p>
              <p class="guide-step"><b>敞口上限</b>：回测/实盘均生效——BUY 审批卡策略总持仓市值 ≤ 资金占比 × 组合初始资金。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">三、主从策略</label>
            <div class="guide-block">
              <p class="guide-step"><b>角色 master / slave</b>：slave 只能买入 master 当前持有的同一只股票；
                master 清仓后 slave 不可新开仓但存量可自行卖出。</p>
              <p class="guide-step"><b>卖出模式 slave_exit_mode</b>：follow_master=master 清仓后 slave 同步全平；
                independent=按自身信号。</p>
            </div>
          </div>
          <div class="form-group">
            <label class="group-label">四、分钟级周期与实盘口径</label>
            <div class="guide-block">
              <p class="guide-step"><b>分钟级（日线以下）回测 ≠ 实盘：三类结构性差异</b></p>
              <p class="guide-step">回测按「完整分钟 bar + 下一根开盘必成交」算，实盘受取数、限价成交、参数不继承影响，收益/回撤不能线性外推。</p>
              <ol>
                <li><b>取数</b>：回测 TQ 原生分钟线；实盘三级取数（自有库→快照→原生，默认全开，自有库与回测同源）。原生依赖外部 TDX 工具持续写盘，停写 &gt;180s 自动回落快照并留痕；快照可能丢 bar、首根不全、成交量串位。下载器仅在实盘会话运行时拉数。</li>
                <li><b>成交</b>：回测下一根开盘必成交；实盘信号 bar 收盘挂限价、默认不追价、180s 未成交撤单。<b>离线实测</b>约 7.2% 买单 / 7.9% 卖单在信号价无成交，均价偏劣。</li>
                <li><b>绑定</b>：只绑定不继承，实盘按当前策略行重建，不继承策略、周期、risk_timing、追价、单笔上限、复权；分钟策略「次日执行」不生效。</li>
              </ol>
              <p class="guide-step">注：风控评估时点由策略周期 + 会话「盘中逐 1m 风控」开关决定，与数据源无关。</p>
            </div>
          </div>
        </div>
        <div class="modal-actions">
          <button @click="showStrategyGuide = false" class="btn btn-primary">知道了</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.group-hint { margin-left: 8px; font-size: 11px; font-weight: 400; color: var(--ink-faint); }
/* XB-4：外部信号绑定区（来源=外部文件的公式）；与风控参数分区展示 */
.external-binding-panel {
  margin-top: 10px; padding: 10px 12px; border-radius: 6px;
  border: 1px solid var(--border); background: var(--surface-2, rgba(0,0,0,0.02));
}
.external-binding-line { margin: 4px 0 0; font-size: 12px; color: var(--ink-soft); }
.external-binding-muted { color: var(--ink-faint); }
.external-binding-hint { margin: 6px 0; font-size: 12px; line-height: 1.6; color: var(--ink-soft); }
.minute-live-notice {
  margin-bottom: 12px; padding: 10px 12px; border-radius: 6px;
  border: 1px solid var(--amber, #d48806); background: rgba(212, 136, 6, 0.08);
  font-size: 12px; line-height: 1.6; color: var(--ink-soft);
}
.minute-live-notice strong { display: block; margin-bottom: 4px; color: var(--ink); }
.minute-live-notice p { margin: 4px 0 0; }
/* 带说明/行内错误的字段：说明与错误各占一行，避免挤占输入框宽度 */
.field-row--hinted { flex-wrap: wrap; }
.field-hint--below { flex: 1 0 100%; margin-top: -2px; }
/* 组合/子策略弹窗：说明行与字段证据/行内错误统一缩进到输入框左缘
   （标签列 108 + 间距 6；≤760px 时 92 + 6），避免长灰字贴左淹没表单。
   宽度用 calc 扣掉缩进量，避免 flex-basis:100% + margin 造成横向溢出。 */
.strategy-fields .field-hint--below,
.portfolio-fields .field-hint--below,
.portfolio-fields .field-evidence,
.portfolio-fields .field-error {
  flex: 0 0 auto;
  width: calc(100% - 114px);
  margin-left: 114px;
}
@media (max-width: 760px) {
  .strategy-fields .field-hint--below,
  .portfolio-fields .field-hint--below,
  .portfolio-fields .field-evidence,
  .portfolio-fields .field-error {
    width: calc(100% - 98px);
    margin-left: 98px;
  }
}
/* 开关字段只跟一个短状态词，长说明走下方说明行 */
.switch-text { font-size: 12px; color: var(--ink-soft); white-space: nowrap; }
.field-error { flex: 1 0 100%; font-size: 11px; color: var(--red); line-height: 1.3; }
/* 单仓占比联动提示：不改参数，仅说明 Dynamically-computed 值与不匹配时的双端口径 */
.position-fit-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 4px; }
.position-fit-note { font-size: 11px; color: var(--ink-soft); }
.position-fit-hint {
  margin-bottom: 6px; padding: 5px 8px; border-radius: 4px;
  background: rgba(212, 136, 6, 0.08); border: 1px solid var(--amber, #d48806);
  font-size: 11px; line-height: 1.5; color: var(--ink-soft);
}
/* 存量组合沿用 v2 参与率旧参数时的提示：不改参数、仅提示 + 一键改新默认 */
.participation-legacy-hint {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin: 6px 0 4px; padding: 6px 10px; border-radius: 4px;
  background: rgba(212, 136, 6, 0.08); border: 1px solid var(--amber, #d48806);
  font-size: 11.5px; line-height: 1.5; color: var(--ink-soft);
}
.participation-legacy-hint button { margin-left: auto; }
/* 小屏：子策略行内容与操作按钮换行，避免按钮被行内长文本挤出可视区 */
@media (max-width: 1100px) {
  .sub-strategy-row { flex-wrap: wrap; row-gap: 4px; }
  .sub-strategy-actions { margin-left: 0; width: 100%; justify-content: flex-end; }
}
</style>
