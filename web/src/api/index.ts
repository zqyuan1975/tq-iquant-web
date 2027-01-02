import axios from 'axios'

export const api = axios.create({ baseURL: '/api' })

// #14：响应拦截器 — 业务错误（HTTP 200 但 body.code !== 0）转 reject。
// 后端统一响应 {code,message,data}，code=0 成功；非 0 是业务错误，但 HTTP 仍 200，
// axios 当成功 resolve → 调用方误处理（静默 bug）。此处统一拦下，reject 一个带
// response.data 的错误（让 errMsg 能读 message）。HTTP 错误（404/409/500）由
// axios 自动 reject，不动。
// 写操作的跨字段错配提示（不拦截、仅告警）：由拦截器暂存，提交后经
// takeLastApiWarnings() 取出展示；保持各 CRUD 函数返回 data 的既有签名不变。
let lastApiWarnings: string[] = []
export function takeLastApiWarnings(): string[] {
  const w = lastApiWarnings
  lastApiWarnings = []
  return w
}

api.interceptors.response.use((response) => {
  const body = response.data as ApiResponse<unknown>
  if (body && typeof body.code === 'number' && body.code !== 0) {
    const err: Error & { response?: unknown } = new Error(body.message || '请求失败')
    err.response = response
    return Promise.reject(err)
  }
  if (body && Array.isArray(body.warnings) && body.warnings.length
      && (response.config.method === 'post' || response.config.method === 'put')) {
    lastApiWarnings = body.warnings
  }
  return response
}, (error) => {
  // 真实 HTTP 4xx/5xx：后端要么是 HTTPException(400, detail=可读原因)（如保存配置
  // 失败），要么是统一 envelope {code,message}（500 兜底）。axios 默认只给
  // "Request failed with status code 500"，页面就只剩状态码；这里把可读原因提到
  // error.message（取不到就保持 axios 原文，不吞掉原始错误对象）。
  const data = error?.response?.data
  const readable = typeof data === 'string'
    ? data
    : (data && typeof data === 'object'
        ? (typeof data.detail === 'string' ? data.detail
          : (typeof data.message === 'string' ? data.message : ''))
        : '')
  if (readable && error instanceof Error && !error.message.includes(readable)) {
    error.message = readable
  }
  return Promise.reject(error)
})

export interface ApiResponse<T> {
  code: number
  message?: string
  data: T
  warnings?: string[]
}

// ---------------------------------------------------------------------------
// 响应类型（对齐后端 serializer，审计 #26 any 清理）
// ---------------------------------------------------------------------------

// 本地已同步股票池（GET /stock-pools、POST /stock-pools/sync）— 对齐 stock_pools._serialize_pool
export interface StockPoolItem {
  id: number
  code: string
  name: string
  synced_at: string | null
  stock_count: number
  // 来源分组（pool-select 用）：index=指数池 / internal=SEL_ 条件选股池 / tdx=通达信用户板块
  source?: string | null
  origin?: 'index' | 'internal' | 'tdx'
  // 条件选股池类型：version=SEL_风格_YYYYMMDD / series=SEL_风格 / other=其它池
  pool_kind?: 'version' | 'series' | 'other'
  index_code?: string | null
  member_version?: number
  member_digest?: string | null
  last_change_at?: string | null
}

// 可搜索股票池选择器的行数据（由 StockPoolItem 映射而来）
export interface PoolSelectOption {
  value: number | null
  label: string
  code?: string
  stockCount?: number
  memberVersion?: number
  origin?: string
  poolKind?: 'version' | 'series' | 'other'
}

// 通达信用户板块 + 本地残留合并（GET /stock-pools/tdx）
export interface TdxPoolItem {
  code: string
  name: string
  synced: boolean
  exists_in_tdx: boolean
  stock_count: number
  // tdx=通达信板块/本地残留；internal=平台内部池（SEL_ 前缀，不参与通达信同步）
  origin?: 'tdx' | 'internal'
  // 成分变更检测（pool_change_v1）：未同步池 pool_id=null
  pool_id?: number | null
  member_version?: number
  last_change_at?: string | null
  // 平台内部池：列表只列序列池一行，历史版本池（SEL_风格_YYYYMMDD）不铺开，
  // 仅供回测按日取用；latest_version_date=最近一期（YYYYMMDD），version_count=总期数
  latest_version_date?: string | null
  version_count?: number
}

// 股票池成分变更历史条目（GET /stock-pools/{pool_id}/changes）
export interface PoolChangeItem {
  id: number
  version: number
  digest: string | null
  added: string[]
  removed: string[]
  count_before: number
  count_after: number
  source: string | null
  changed_at: string
}
export async function getPoolChanges(poolId: number, limit = 20) {
  const res = await api.get<ApiResponse<PoolChangeItem[]>>(`/stock-pools/${poolId}/changes`, { params: { limit } })
  return res.data.data
}

// 定时探测发现的待确认成分差异（GET /stock-pools/alerts）
export interface PoolChangeAlert {
  id: number
  pool_id: number
  pool_code: string
  pool_name: string
  source: string | null
  status: 'pending' | 'resolved'
  digest: string | null
  added: string[]
  removed: string[]
  // 文字说明（2026-12-25）：截面守卫拒绝写入时写「本次数/名义/阈值」；老告警为 null
  note?: string | null
  detected_at: string
  resolved_at: string | null
}
export async function getPoolAlerts(status?: string, limit = 50) {
  const res = await api.get<ApiResponse<PoolChangeAlert[]>>(`/stock-pools/alerts`, { params: { status, limit } })
  return res.data.data
}
export async function resolvePoolAlert(id: number) {
  const res = await api.post<ApiResponse<{ id: number; status: string }>>(`/stock-pools/alerts/${id}/resolve`)
  return res.data.data
}
export async function runPoolDetect(kind: 'tdx' | 'index' = 'tdx') {
  const res = await api.post<ApiResponse<{ probed?: number; alerts?: number; synced?: number; resolved?: number; rejected?: number }>>(
    `/stock-pools/detect/run`, { kind })
  return res.data.data
}

// 通达信板块实时成分股（GET /stock-pools/tdx/{code}/stocks）— 对齐 tq.data.get_pool_stocks
export interface TdxPoolStockItem {
  stock_code: string
  stock_name: string | null
}

// 公式信号（响应侧，含 id）— 对齐 formulas._serialize_formula signals 子项
export interface FormulaSignalItem {
  id: number
  signal_name: string
  signal_type: string  // OPEN|ADD|REDUCE|CLOSE
  trigger_value: number  // -2|-1|0|1|2
}

// 公式（GET/POST/PUT /formulas）— 对齐 formulas._serialize_formula
export interface FormulaItem {
  id: number
  name: string
  content: string
  formula_count: number
  engine: string  // tq=通达信计算（默认）/ builtin=内置公式子集解释器（仅回测）/ external=来源=外部文件
  no_leak_cross?: boolean  // 批次 9a：跨周期引用无泄露开关（默认 false=TDX 语义）
  created_at: string | null
  updated_at: string | null
  signals: FormulaSignalItem[]
}

// 行业门控（组合 JSON 侧配置，2026-11-22）：全部默认关闭
export interface IndustrySettings {
  industry_gate_mode: 'off' | 'industry_relief' | 'industry_strict'
  industry_rank_enabled: boolean
  industry_max_per_industry: number
  industry_weight_enabled: boolean
  industry_overbought_block: boolean
  industry_trail_tighten_enabled: boolean
  industry_trail_tighten_ratio: number
  industry_bear_reduce_ratio: number
  industry_divergence_hint: boolean
  open_rank_mode?: 'code_order' | 'random' | 'industry' | 'signal_strength'  // 名额分配口径（P0）
  open_rank_seed?: number  // 随机档固定种子（默认 20261207）
}

// 组合策略（GET/POST/PUT /portfolios）— 对齐 strategies._serialize_portfolio
/** 绑定该组合的指增配置摘要（只读提示用：卫星退出口径仅存在于指增配置中，
 *  实盘执行链路不读，故只用于提示实盘会话退出模式与指增回测口径不一致）。 */
export interface PortfolioIndexSatellite {
  config_id: number
  config_name: string
  /** 卫星腿退出口径（与回测四模式同枚举，默认 hybrid） */
  satellite_exit_mode: LiveExitMode
  /** 最长持有交易日（signal/hybrid 用；null=未设） */
  satellite_time_stop_bars: number | null
}

// 层 1 sqrt 容量模型可选参数（全部可空=跟随引擎默认；仅 capacity_model=sqrt 生效）
export interface SqrtCapacityParams {
  capacity_impact_k?: number | null
  capacity_daily_ratio_small?: number | null
  capacity_daily_ratio_large?: number | null
  capacity_5d_ratio_small?: number | null
  capacity_5d_ratio_large?: number | null
  capacity_large_turnover?: number | null
  capacity_impact_base?: number | null
  capacity_impact_cap?: number | null
  capacity_slice_ttl_bars?: number | null
  capacity_volume_caliber?: 'prev5d_avg' | 'same_day_bar' | null
}

export interface PortfolioItem extends SqrtCapacityParams {
  id: number
  name: string
  stock_pool_id: number
  /** 组合完整池集合（空/缺字段=仅主池的旧组合） */
  stock_pool_ids?: number[]
  benchmark_index: string | null
  initial_capital: number | null
  max_drawdown: number | null
  daily_loss_limit: number | null
  max_holdings: number | null
  priority?: number | null  // A2 跨组合下单优先级（数值越大越先处理，默认 0）
  min_commission: number | null
  buy_commission_rate: number | null
  sell_commission_rate: number | null
  stamp_duty_rate: number | null
  transfer_fee_rate: number | null  // 过户费率（买卖双向，默认 0.00001=0.001%）
  slippage: number | null
  risk_cooldown_days: number | null  // 风控冷静期（交易日，默认 1；0=关闭）
  trading_session: string  // full|am|pm
  price_limit_check_enabled: boolean  // #1 涨跌停校验（回测成交 + 实盘下单前置，默认开）
  volume_limit_enabled: boolean       // #2 成交量/流动性约束（回测，默认关）
  volume_limit_ratio: number          // 日线流动性目标：单笔 ≤ 前5日均量 × 本比例（默认 0.10）
  minute_volume_limit_ratio: number | null  // 实盘单次可下单量：≤ 最近完成 1m bar 量 × 本比例（NULL=跟随 volume_limit_ratio，默认 4%；0=关闭分钟闸门；仅实盘读）
  liquidity_caliber?: 'same_day_bar' | 'prev5d_avg'  // 组合级回测流动性口径（NULL/缺省=旧行为 same_day_bar）；回测弹窗 run 级覆盖
  slippage_caliber?: 'same_day_bar' | 'prev5d_avg'  // 组合级滑点分母口径（NULL/缺省=旧行为 same_day_bar）；回测弹窗 run 级覆盖
  adaptive_slippage_enabled: boolean  // #4 自适应滑点（回测，默认关）：冲击随订单量占成交量比例上浮
  slippage_impact_coef: number        // 滑点冲击系数（默认 0.10，封顶滑点 10%）
  // 每日参与率 + 跨日累积成交模型（2026-12-23，默认全关；关闭时撮合逐位等于旧行为）
  daily_participation_enabled?: boolean      // 总开关（默认 false）
  daily_participation_ratio?: number         // 日级参与率（默认 0.10）：当日累计上限 = 前5日均量 × 该比例
  participation_bar_share?: number           // 单 bar 可吃当日剩余额度的比例（v3 默认 0.004）
  participation_bar_volume_factor?: number   // 单切片 ≤ k × 该 bar 自身成交量（v3 默认 1.0；0=关闭）
  intraday_granularity?: '5m' | '1m'         // 日内成交粒度（默认 5m 读 .lc5）
  participation_max_days?: number            // 残量最多顺延交易日（v3 默认 2；0=不限）
  participation_min_slice_amount?: number    // 单笔切片最小金额元（默认 20000）
  participation_zero_volume_policy?: 'fallback_open' | 'reject'  // 无分钟切片处置（可选，默认 fallback_open 旧行为；reject=拒绝开盘价单笔并顺延）
  position_sizing: string             // W2 仓位模型：dynamic（默认）|fixed
  daily_loss_basis: string            // 日内亏损熔断分母：equity（默认，昨收净值）|initial（初始资金）
  cash_enhance_enabled: boolean       // W2 现金管理增强（预留，默认关）
  cash_enhance_equity_threshold: number | null
  cash_enhance_position_ratio_threshold: number | null
  equity_cap: number | null            // W3 容量上限（dynamic 仓位资金封顶，None=不设上限）
  equity_cap_mode: string              // 上限处理模式：cap（默认，只封顶定量）| distribute（回测日终出金）
  max_single_position_pct: number | null  // 单票上限（0~1 比例，null=不限制；仅实盘生效）
  min_cash_reserve_pct: number | null     // 现金下限（0~1 比例，null=不限制；仅实盘生效）
  target_utilization: number | null       // 资金池目标仓位上限（0~1 比例，null=默认 0.95；仅额度推导用）
  // 市场多空门控（默认关）：基准指数空头时禁止开仓/加仓，持仓不强平
  market_gate_enabled: boolean
  market_gate_engine: string  // python（默认）| tdx
  market_gate_formula_name: string  // 空串=默认公式名 TQGATE
  // E3 门控维度扩展（默认值=旧语义）
  market_gate_indices: string[]        // 多指数投票；空=仅 benchmark_index
  market_gate_vote_mode: string        // any（默认）| majority | all
  market_gate_strength_threshold: number  // 空头强度门槛 0-100；0=不设门槛
  market_gate_bear_reduce_ratio: number   // 空头减仓比例 0-1；0=关闭
  // 公司行为（2026-11-18，J1/J2）：总开关 + 分红再投 + 停牌处置 + 退市强平
  corporate_actions_enabled: boolean
  dividend_reinvest_enabled: boolean
  suspension_dispose_days: number
  delist_force_close_enabled: boolean
  pool_pit_enabled: boolean               // 时点股票池（按成员生效区间判定成分）
  breaker_action: string                  // notify|halt（默认）|half|liquidate
  industry_settings: IndustrySettings     // 行业门控（默认全关）
  status: string  // active|archived
  created_at: string | null
  updated_at: string | null
  /** 绑定该组合的指增配置（空/缺省=无绑定）；仅提示口径差异，不影响实盘执行 */
  index_enhancement_satellites?: PortfolioIndexSatellite[]
  strategies: StrategyDetail[]
}

// 回测记录（列表项）— 对齐 backtest._serialize_record
export interface BacktestRecordItem {
  id: number
  portfolio_strategy_id: number
  name: string
  start_date: string | null
  end_date: string | null
  status: string  // running|completed|failed
  error_message: string | null
  warnings: string[]  // 回测非致命告警（行情跳过/零信号/输出线缺失/公式报错）
  evaluation_profile: string  // absolute|relative（历史记录回落 absolute）
  is_oos_gate_enabled: boolean
  oos_gate_min_ratio: number | null
  gate_status: 'passed' | 'rejected' | null  // null=未启用或数据不足
  gate_reasons: string[]
  created_at: string | null
  completed_at: string | null
  // 验证结论（容量健康 + 危机防御 + 样本外引用），回测完成时冻结；老记录为 null
  validation: ValidationVerdict | null
  // F1 数据质量（覆盖率/缺根/被剔除假 bar），老记录为 null
  data_quality: DataQuality | null
  // 0021 E5：所属多组合回测批（拼盘成员），单组合为 null
  run_group_id: number | null
  // walk-forward / 参数扰动子回测归属；列表接口不返回子记录，
  // 显式输出 null 供续跑按钮门控（旧响应可能缺键，前端按 == null 判空）
  walk_forward_run_id?: number | null
  param_perturb_run_id?: number | null
  // 指增编排生成的卫星腿 → 关联指增运行 ID（可一键跳相对收益视图）
  index_enhancement_run_id?: number | null
  // 口径已过期（派生，不改历史数据）：非 exact 或参数快照缺 price_caliber_version
  caliber_stale?: boolean
  caliber_stale_reason?: string
  // 名额分配口径（P0，2026-12-07，派生自 params_snapshot.open_rank）：
  // code_order/random/industry/signal_strength；旧记录缺该块 → stale=true（与修复后结果不可混比）
  open_rank_version?: string | null
  open_rank_mode?: string | null
  open_rank_stale?: boolean
  // 时点股票池（PIT，派生自 params_snapshot.pool_timeline）：null=PIT 之前的记录
  pool_pit?: {
    enabled: boolean
    interval_count: number
    source?: string | null
    digest?: string | null
  } | null
  // E-14（2026-12-24）：回测冻结的退出模式（派生自 params_snapshot；旧记录=live/None）
  exit_mode?: 'live' | 'signal' | 'trailing' | 'hybrid'
  time_stop_bars?: number | null
  // 运行中进度（仅 status=running 时有值；引擎逐 bar 上报，前端轮询展示）
  progress?: {
    pct: number
    elapsed_seconds: number
    eta_seconds: number | null
    updated_at: string
    /** 引擎跑完后的收尾阶段说明（如「派生分析」）；仅在结束前短暂出现 */
    stage?: string | null
  } | null
}

// K2 多记录横向对比（对齐 backtest_service.compare_records）
export interface BacktestCompareCurvePoint {
  date: string | null
  total_value: number | null
  cumulative_return: number | null
  index_value: number | null  // 首日归一净值（各记录可叠加）
}

export interface BacktestCompareItem {
  record: BacktestRecordItem
  metrics: Record<string, number | null>
  curve: BacktestCompareCurvePoint[]
  params: Record<string, string | number | boolean | null>
  trade_summary: {
    trades_count: number
    buy_count: number
    sell_count: number
    buy_amount: number
    sell_amount: number
    stocks: Record<string, number>
  }
}

export interface BacktestCompareRow {
  key?: string
  label?: string
  stock_code?: string
  values: (number | string | null)[]
  differs: boolean
}

export interface BacktestCompareResult {
  records: BacktestCompareItem[]
  metric_rows: BacktestCompareRow[]
  param_rows: BacktestCompareRow[]
  stock_rows: BacktestCompareRow[]
  stock_rows_truncated: boolean
  trade_totals: Array<{
    trades_count: number; buy_count: number; sell_count: number
    buy_amount: number; sell_amount: number
  }>
  warnings: string[]
}

// F1 回测数据质量（对齐 backtest_service.summarize_data_quality）
export interface DataQualityPeriod {
  union_bars: number
  expected_bars: number
  kept_bars: number
  raw_bars: number
  missing_bars: number
  coverage_ratio: number
  dropped_artifact_bars: number
  dropped_no_trade_bars: number
}

export interface DataQuality {
  version: string
  window: { start: string; end: string }
  requested_stocks: number
  stocks_with_data: number
  missing_stocks: string[]
  periods: Record<string, DataQualityPeriod>
  summary: {
    coverage_ratio: number
    kept_bars: number
    missing_bars: number
    dropped_artifact_bars: number
    dropped_no_trade_bars: number
  }
}

// 回测"验证结论"（对齐 backtest_service.build_validation_verdict）
export interface CapacityMetrics {
  adv: {
    stock_code: string | null; amount: number; adv: number; ratio: number
    threshold: number; hit: boolean
    caliber?: 'prev20d_rolling'  // 成交日前 20 个交易日滚动日均成交额
    window_days?: number
  } | null
  concentration: { max_single_weight: number | null; threshold: number; hit: boolean }
  exposure: {
    ceiling: number; final_equity: number; ratio: number; threshold: number
    recent_days: number; recent_utilization: number; whole_utilization: number
    hit: boolean
  } | null
  advice: { key: string; text: string }[]
}

export interface ValidationVerdict {
  capacity: string[]
  capacity_metrics?: CapacityMetrics | null  // K7 结构化容量画像（老记录可能缺）
  crisis: { key: string; name: string; start: string; end: string;
    strategy_return: number | null; benchmark_return: number | null;
    max_drawdown: number | null; min_cash_ratio: number | null;
    verdict: string; reason: string }[]
  oos: { run_id: number; name: string; completed_at: string | null;
    windows_passed: string | null; overall_pass: boolean | null } | null
  // 每日参与率 + 跨日累积模型统计（引擎 ParticipationBook.result() 原样冻结）
  // None/缺失 = 未启用或旧记录；键集见 main/core/engine/participation.py result()
  participation?: Record<string, any> | null
}

// 组合日快照 — 对齐 backtest._serialize_snapshot
export interface BacktestSnapshotItem {
  snap_date: string | null
  total_value: number | null
  cash: number | null
  market_value: number | null
  daily_return: number | null
  cumulative_return: number | null
  benchmark_value: number | null
}

// 回测交易 — 对齐 backtest._serialize_trade_with_name（详情内嵌，含 strategy_name）
export interface BacktestTradeItem {
  id: number
  strategy_id: number
  strategy_name: string
  signal_name: string | null
  signal_type: string | null
  stock_code: string
  trade_type: string  // BUY|SELL|SPLIT（SPLIT=送转零成本批次，0 价/0 金额，只增加股数）
  price: number | null
  quantity: number
  amount: number | null
  commission: number | null
  stamp_duty: number | null
  // 过户费（双向）：后端 _serialize_trade_with_name 已返回，前端类型补齐
  transfer_fee?: number | null
  bar_time: string | null
}

// 回测评估 — 对齐 backtest._serialize_evaluation
export interface BacktestEvaluationItem {
  total_return: number | null
  annual_return: number | null
  max_drawdown: number | null
  volatility: number | null
  sharpe_ratio: number | null
  sortino_ratio: number | null
  downside_volatility: number | null
  calmar_ratio: number | null
  win_rate: number | null
  profit_factor: number | null
  total_trades: number | null
  closed_trades: number | null
  benchmark_return: number | null
  avg_holding_days: number | null
  var_95: number | null
  cvar_95: number | null
  avg_recovery_days: number | null
  max_recovery_days: number | null
  ulcer_index: number | null
  return_stability: number | null
  // 基准相对 8 指标（regime-alpha suite）
  beta: number | null
  jensen_alpha: number | null
  excess_annual_return: number | null
  tracking_error: number | null
  information_ratio: number | null
  up_capture_ratio: number | null
  down_capture_ratio: number | null
  excess_max_drawdown: number | null
  excess_calmar_ratio: number | null
  // 磨损/仓位/结构 6 指标
  annual_turnover: number | null
  total_cost_ratio: number | null
  avg_position_utilization: number | null
  empty_days_ratio: number | null
  max_single_weight: number | null
  hhi: number | null
  // 路径 6 指标
  max_consecutive_loss_days: number | null
  max_consecutive_profit_days: number | null
  worst_daily_return: number | null
  worst_weekly_return: number | null
  return_skewness: number | null
  return_kurtosis: number | null
}

// 策略评估（详情内嵌，含 strategy_id/name）— 对齐 backtest get_record strategy_evaluations
// 注意：除 contribution_* 外，其余指标来自「分账现金账」辅助口径（允许负现金=
// 跨策略无息融资），不是该策略自有资金的独立绩效，不可与组合收益直接比较。
export interface BacktestStrategyEvaluationItem extends BacktestEvaluationItem {
  strategy_id: number
  strategy_name: string
  // 区间内 0 成交且无持仓：指标全部为 null（前端渲染「—」），且不下发净值曲线
  no_equity_curve?: boolean
  // 主口径：对组合日 P&L 的贡献（Σ贡献率 = 组合总收益率）
  contribution_amount?: number | null
  contribution_rate?: number | null
  overdrawn?: boolean
  min_ledger_cash?: number | null
  ledger_caliber?: string
}

// 策略净值曲线（详情内嵌）— 对齐 backtest get_record strategy_snapshots
export interface BacktestStrategySnapshotItem {
  strategy_id: number
  strategy_name: string
  curve: { snap_date: string | null; total_value: number | null; cash?: number | null }[]
}

// 策略级收益贡献归因（2026-12-26 主口径；Σ贡献 == 组合 P&L）
export interface BacktestStrategyContributionItem {
  strategy_id: number
  strategy_name: string
  contribution_amount: number
  contribution_rate: number
  initial_allocation: number
  ending_ledger_value: number
  ending_ledger_cash: number
  min_ledger_cash: number
  peak_overdraft: number
  overdrawn: boolean
  no_equity_curve: boolean
  curve: { snap_date: string | null; contribution_amount: number; contribution_rate: number }[]
}

export interface BacktestStrategyContributionSummary {
  caliber: string
  portfolio_initial: number
  portfolio_total_return: number
  contribution_sum_rate: number
  max_daily_reconciliation_error: number
  normalized_days: number
  has_overdrawn: boolean
}

// 决策闸门事件（回测/实盘同口径）— 对齐 decision_event 序列化
// 覆盖信号→成交全链路拦截点：止损/止盈/熔断/资金不足/超仓/收盘/去重/桥拒单…
export interface DecisionEventItem {
  id?: number
  gate: string          // 闸门代码（stop_loss/max_positions_full/insufficient_funds/after_close_block…）
  layer: string         // strategy_risk|portfolio_risk|signal_gate|capital_gate|t1|live_gate
  action: string        // trigger|halt|recover|strip|block|reject|shrink|clamp
  portfolio_id: number | null
  strategy_id: number | null
  stock_code: string | null
  bar_time: string | null
  param_name: string | null   // 关联调参名（stop_loss_ratio/max_positions/max_drawdown…）
  param_value: number | null  // 阈值
  actual_value: number | null // 实际值（亏损%/回撤%/持仓数…）
  requested_qty: number | null
  final_qty: number | null
  message: string | null
  created_at?: string | null
  // 处理状态：open 未处理 / acked 人工确认 / archived 过期归档（仍可回看）
  ack_status?: 'open' | 'acked' | 'archived' | null
  ack_note?: string | null
  ack_at?: string | null
  ack_by?: string | null
  archived_at?: string | null
  archive_reason?: string | null
}

// 决策闸门聚合统计（summarize_decisions，按 gate+param_name 分组）
export interface DecisionSummaryItem {
  gate: string
  layer: string
  action: string
  param_name: string | null
  param_value: number | null
  count: number
  first_bar_time: string | null
  last_bar_time: string | null
  stock_count: number
  requested_qty_sum: number | null
  final_qty_sum: number | null
}

// 决策事件查询响应（实盘 /decisions；回测详情内嵌同构字段）
export interface DecisionData {
  summary: DecisionSummaryItem[]
  // 未处理(opened且未归档)/已确认/已归档计数（后端全量口径，不随 ack_status 过滤变化）
  ack_summary?: { open: number; acked: number; archived?: number }
  events: DecisionEventItem[]
}

// L4 关键事件检索（GET /live/decision-events，跨会话只读）
export interface DecisionEventSearchItem extends DecisionEventItem {
  session_id: number
  session_name: string | null
}

export interface DecisionEventSearchFilters {
  session_id?: number
  gate?: string
  layer?: string
  action?: string
  ack_status?: 'open' | 'acked' | 'archived'
  keyword?: string
  start?: string  // YYYY-MM-DD
  end?: string    // YYYY-MM-DD
  limit?: number
  offset?: number
}

export interface DecisionEventSearchResult {
  items: DecisionEventSearchItem[]
  total: number
  limit: number
  offset: number
}

// 月度收益热力图矩阵（年度×12月）
export interface BacktestMonthlyMatrix {
  years: number[]
  months: string[]           // ["1月", "2月", ..., "12月"]
  matrix: (number | null)[][] // matrix[yearIdx][monthIdx] = 月收益% 或 null
  text: string[][]           // 同 shape，格式 "+1.23%"
}

// 年度统计（日收益分箱 + 月收益 + 年累计）
export interface BacktestYearlyStats {
  year: number
  daily_returns: number[]    // 该年日收益（小数）
  monthly_returns: number[]  // 该年月收益（小数）
  annual_return: number | null  // 年度累计收益（小数，复利；无收益年份为 null）
}

// 收益分布桶（月度热力图 + 年度箱线图数据源）
export interface BacktestReturnsBucket {
  monthly_matrix: BacktestMonthlyMatrix
  yearly: BacktestYearlyStats[]
}

export interface CrisisAlphaQuadrant {
  n_crisis: number
  n_down: number
  n_total: number
  hit_rate: number
  up_rate: number
  alpha_ratio: number
  follow_ratio: number
  odds: number | null
  counts: Record<string, number>
  avg_ret: Record<string, number>
  down_avg_s: number
  down_avg_b: number
  win_avg: number | null
  loss_avg: number
}

export interface CrisisAlphaCondition {
  threshold: number
  n: number
  b_avg: number
  s_avg: number
  up_rate: number
}

export interface CrisisAlphaWeekRow {
  日期: string
  基准?: number
  策略?: number
  基准收益?: number
  策略收益?: number
  超额?: number
  分类: string
}

export interface CrisisAlphaEvent {
  start: string
  end: string
  benchmark_ret: number
  strategy_ret: number
  excess: number
  hedged: boolean
  verdict: string
  max_dd: number
  days: number
}

export interface CrisisAlphaPoint {
  date: string
  value: number | null
}

export interface CrisisAlphaMonthState {
  n: number
  s_avg: number
  b_avg: number
  win_rate: number
}

export interface CrisisAlphaAnnual {
  年份: number
  下跌周: number
  危机Alpha: number | null
  策略收益: number
  基准收益: number
  完整: boolean
}

export interface CrisisAlphaCost {
  drag: number
  sync_up: number
  elasticity: number
  tail_corr: number | null
  q1_corr: number | null
  n_up: number
}

export interface CrisisAlphaPerfSide {
  cum: number
  ann: number
  vol: number | null
  mdd: number
}

export interface CrisisAlphaPerformance {
  s: CrisisAlphaPerfSide
  b: CrisisAlphaPerfSide
  corr: number | null
  start: string
  end: string
}

export interface CrisisAlphaDimension {
  维度: string
  类型: string
  权重: number
  得分: number
  评级: string
  贡献: number
}

export interface CrisisAlphaScore {
  total_score: number
  rating: string
  dimensions: CrisisAlphaDimension[]
}

export interface CrisisAlphaMultiBench {
  key: string
  name: string
  code: string
  alpha_ratio: number
  n_down: number
  up_rate: number
  is_main: boolean
}

export interface CrisisAlphaNav {
  dates: string[]
  strategy: (number | null)[]
  benchmark: (number | null)[]
  shade_spans: string[][]
}

export interface CrisisAlphaData {
  strategy_name: string
  benchmark_code: string
  benchmark_name: string
  alpha_rating: string
  n_weeks: number
  quadrant: CrisisAlphaQuadrant
  conditions: CrisisAlphaCondition[]
  extreme_top: CrisisAlphaWeekRow[]
  deep_dd_events: CrisisAlphaEvent[]
  rolling_corr: CrisisAlphaPoint[]
  expanding_corr: CrisisAlphaPoint[]
  monthly: {
    states: Record<string, CrisisAlphaMonthState>
    hedge_ratio: number
    n_down_month: number
    big_down: Array<{ 日期: string; 基准: number; 策略: number }>
  }
  annual: CrisisAlphaAnnual[]
  cost: CrisisAlphaCost
  performance: CrisisAlphaPerformance
  score: CrisisAlphaScore
  weekly_detail: CrisisAlphaWeekRow[]
  down_weeks: CrisisAlphaWeekRow[]
  nav: CrisisAlphaNav
  multi_bench: CrisisAlphaMultiBench[]
}

export interface BacktestCrisisAlphaItem {
  status: 'completed' | 'insufficient' | 'failed'
  error: string | null
  skipped_benchmarks: string[]
  computed_at: string | null
  benchmark_code: string
  benchmark_name: string
  data: CrisisAlphaData | null
}

// 回测详情（GET /backtest/records/{id}）— 对齐 backtest.get_record
export interface DrawdownContributor {
  key: string | number
  realized_pnl: number
  turnover: number
  buy_count: number
  sell_count: number
}
export interface DrawdownEpisode {
  peak_date: string
  trough_date: string
  recovery_date: string | null
  depth: number
  absolute_pnl: number
  duration_days: number
  recovery_days: number | null
  attribution_basis: string
  attribution_applicable?: boolean  // false = 区间内无卖出成交，已实现归因不适用
  sell_count?: number
  contributors: DrawdownContributor[]
  strategy_contributors: DrawdownContributor[]
}
export interface ReconciliationCheck {
  key: string
  label: string
  passed: boolean | null
  max_error: number | null
  tolerance: number
  // 逐笔阈值类检查（成交额）的容差不是单一数字，给可读的阈值表达式；
  // 为空时前端回落到 tolerance 的指数表示。
  tolerance_label?: string | null
  samples: number
  severity: 'error' | 'warning' | 'info'
  note: string
}
export interface ReconciliationResult {
  version: string
  status: 'ok' | 'warning' | 'error'
  checks: ReconciliationCheck[]
}

export interface ForwardStat {
  n: number
  mean: number | null
  median: number | null
  win_rate: number | null
}
export interface OpenRejectCounterfactuals {
  version: string
  rejected_samples: number
  effective_samples?: number  // 去重后有效样本（同一信号段 20 交易日内只留首条）
  overlap_skipped?: number
  baseline?: string           // next_open = 决策日之后首个交易日开盘价
  dedupe_window?: number
  horizons: number[]
  overall: Record<string, ForwardStat>
  by_gate: Record<string, Record<string, ForwardStat>>
}
export interface SignalFunnelResult {
  version: string
  scope: string
  candidates: number | null
  allocated: number | null
  slot_rejected: number
  open_fills: number
  allocation_rate: number | null
  fill_rate: number | null
  fill_rate_scope_mismatch?: boolean  // 旧口径记录：分母只含竞争 bar，比率不可用
  fill_rate_over_one?: boolean  // 部分成交续跑/容量切片使同一名额产生多笔成交，比率可 >100%
  blocked_by_gate: { gate: string; count: number }[]
  counterfactuals: OpenRejectCounterfactuals | null
}
export interface ExecutionAuditResult {
  version: string
  fills: number
  defer_events: number
  defer_rate: number | null
  price_limit_defer: number
  price_limit_allow?: number
  no_market_data_defer: number
  volume_cap_defer: number
  limit_not_filled: number
  limit_fill_enabled?: boolean
  limit_fill_attempts?: number | null
  limit_fill_unfilled_rate?: number | null
  limit_fill_caliber_note?: string | null
  slippage_samples?: number
  slippage_avg_bps?: number | null
  slippage_median_bps?: number | null
  slippage_p95_bps?: number | null
  slippage_buy_avg_bps?: number | null
  slippage_sell_avg_bps?: number | null
  slippage_caliber_note?: string | null
  volume_cap_shrink: number
  volume_reduction_ratio: number | null
  partial_fill_carry: number
  capacity_slice: number
  pending_order_expired: number
  buy_orders: number
  amount_cap_hits: number
  amount_cap_hit_rate: number | null
  single_open_budget_hits?: number
  single_open_budget_hit_rate?: number | null
  cap_hit_overlap_note?: string | null
  backtest_fill_caliber_note?: string | null
  open_gap_histogram: {
    labels: string[]
    counts: number[]
    samples: number
    mean: number | null
    source: string
  }
}

export interface CapitalCaliberMetric {
  total_return: number | null
  annual_return: number | null
  max_drawdown: number | null
  volatility: number | null
  sharpe_ratio: number | null
  calmar_ratio: number | null
  absolute_pnl: number | null
  annual_absolute_pnl: number | null
}
export interface CapitalCaliberPoint {
  date: string
  nav: number
  capacity_nav: number
  nav_utilization: number | null
  capacity_utilization: number | null
  capacity_return: number | null
  holdings: number
}
export interface CapitalCaliberYear {
  year: number
  trading_days: number
  nav_return: number | null
  capacity_return: number | null
  nav_max_drawdown: number | null
  capacity_max_drawdown: number | null
  capacity_pnl: number | null
  avg_capacity_utilization: number | null
  avg_holdings: number | null
  capacity_partial?: boolean   // 该年跨封顶切换日：容量项只覆盖切换日之后
}
export interface CapitalCaliberResult {
  version: string
  max_holdings: number
  portfolio_max_holdings?: number
  per_order_cap: number
  strategy_capacity?: number | null  // Σ(策略仓位上限 × 该策略单仓上限)
  portfolio_bound?: number | null    // 组合名额上限 × 最大单仓
  capacity: number
  capacity_rule: string
  capacity_note?: string     // 容量公式的人话说明（多策略时避免「N 只 × 单仓 X」误导）
  seg_start: string | null
  capacity_active: boolean
  holdings_source: string
  nav: CapitalCaliberMetric        // 同区间（切换日起）净值口径
  nav_scope?: 'since_seg_start' | 'full_period'
  nav_full?: CapitalCaliberMetric  // 全期记账口径
  capacity_metrics: CapitalCaliberMetric
  yearly: CapitalCaliberYear[]
  series: CapitalCaliberPoint[]
}

export interface BacktestDetailItem {
  record: BacktestRecordItem
  capacity_model_version: string  // 容量模型版本：v1=旧口径，v3-sqrt-…=因果参与率+冲击+残量顺延
  liquidity_caliber: string       // 流动性口径：same_day_bar=旧口径（当日 bar 量），prev5d_avg=前 5 日均量
  slippage_caliber: string        // 滑点冲击分母口径：same_day_bar=旧口径（当日 bar 量），prev5d_avg=前 5 日均量
  slippage_caliber_source: string // run / portfolio / default
  // 名额分配口径（P0，2026-12-07）：code_order/random/industry/signal_strength；旧记录 null+stale
  open_rank_version: string | null
  open_rank_mode: string | null
  open_rank_stale: boolean
  snapshots: BacktestSnapshotItem[]
  trades: BacktestTradeItem[]
  // 指增编排的卫星腿 → 关联指增运行 ID
  index_enhancement_run_id?: number | null
  // 回测退出模式（run 级）：老记录缺省 = live（与实盘逐字一致）
  exit_mode?: LiveExitMode
  time_stop_bars?: number | null
  // 退出原因统计（唯一真源 = SELL.signal_name + FIFO 拆批；现算，四模式横向对比）
  exit_reason_stats?: ExitReasonStats | null
  evaluations: BacktestEvaluationItem | null
  strategy_evaluations: BacktestStrategyEvaluationItem[]
  strategy_snapshots: BacktestStrategySnapshotItem[]
  strategy_contributions?: BacktestStrategyContributionItem[]
  strategy_contribution_summary?: BacktestStrategyContributionSummary | null
  decision_summary: DecisionSummaryItem[]  // 风控与拦截统计（调参可观测性）
  signal_funnel: SignalFunnelResult | null  // P2 OPEN 名额漏斗与反事实
  execution_audit: ExecutionAuditResult | null  // P3 成交假设审计
  decisions: DecisionEventItem[]           // 逐闸门事件（下钻）
  returns_buckets: BacktestReturnsBucket | null  // 收益分布（无快照时 null）
  crisis_alpha: BacktestCrisisAlphaItem | null
  market_regime: BacktestMarketRegimeItem | null
  robustness: BacktestRobustnessItem | null  // 稳健性检验（年度/3年滚动/集中度/样本内外）
  persistence: PersistenceAnalysis | null  // 持续性检验（阿尔法衰减 vs 风格钟摆）
  acceptance: AcceptanceResult              // B6 考核口径验收（absolute/relative）
  cost_capacity: BacktestCostCapacity | null  // K5 成本与单笔仓位（详情现算，不落库）
  capital_caliber: CapitalCaliberResult | null  // P1 净值/固定实盘容量双口径
  drawdown_episodes: DrawdownEpisode[]  // P4 峰谷回撤与已实现盈亏归因
  reconciliation: ReconciliationResult | null  // P4 净值/现金/指标勾稽
  gate_release?: GateReleaseResult | null     // 0021 D4：门控释放/召回时间轴（只读）
  // P1-5 数据指纹（params_snapshot["data"] 序列化）：老记录为 null
  data_fingerprint: DataFingerprint | null
  // 时点股票池（PIT）：enabled/source(run_override|portfolio)/digest/interval_count；PIT 之前的记录为 null
  pool_timeline: {
    version?: string
    enabled?: boolean
    digest?: string
    interval_count?: number
    source?: string
    // 覆盖起点：晚于 start_date 说明此前无历史成分（fail-open 回落当前成分）
    coverage_from?: string | null
    coverage_open?: boolean
    // 口径：complete=完整区间；tq_snapshot=TQ 同步推算（同步日开区间/消失日闭合）；
    // month_end_snapshot=月末快照反推（调样日有时滞）；in_date_only=只有纳入日
    // （已调出老成分仍按在池处理）；unknown=无法判定
    quality?: string | null
  } | null
  // 参数与口径快照（离线报告附录用；详情页不渲染）
  params_snapshot?: Record<string, any> | null
}

/** 退出原因正交统计（按 SELL signal_name 分组，FIFO 拆批；对齐 backtest_service.build_exit_reason_stats）。 */
export interface ExitReasonItem {
  reason: string
  trigger_events?: number | null     // 对应决策闸门触发次数（非闸门原因为 0）
  sell_fills?: number                // 归因 SELL 成交笔数
  closed_lots: number                // FIFO 拆批后的平仓批次
  avg_return: number | null
  avg_holding_days: number
  realized_pnl: number
  share_of_realized_pnl?: number | null
}

export interface ExitReasonStats {
  version?: string
  total_trigger_events?: number | null
  total_sell_fills?: number
  total_closed_lots: number
  total_avg_return?: number | null
  total_avg_holding_days?: number
  total_realized_pnl?: number
  reasons: ExitReasonItem[]
}

/** 数据指纹：区间窗口 + 每票每周期首根/最后一根/行数 + 区间 hash。 */
export interface DataFingerprint {
  version?: string
  window?: { start: string; end: string }
  codes?: number
  hash?: string
  per_code?: Record<string, Record<string, {
    bars?: number
    first?: string
    last?: string
    hash?: string
  }>>
}

// K5 成本与单笔仓位（对齐 backtest_service.build_cost_capacity）
export interface BacktestCostCapacity {
  explicit: {
    total_cost: number | null
    commission: number | null
    stamp_duty: number | null
    transfer_fee: number | null
    turnover: number | null
    cost_bps: number | null
    avg_equity: number | null
    cost_to_avg_equity: number | null
    // 成本拖累占比基数：initial_capital（期末总资产−初始本金+累计出金）/
    // first_snapshot（旧记录兜底：末条−首条快照）
    initial_capital?: number | null
    total_withdraw?: number | null
    withdraw_events?: number
    net_profit_basis?: 'initial_capital' | 'first_snapshot'
    net_profit: number | null
    gross_profit: number | null
    cost_drag_ratio: number | null
  }
  slippage: {
    source: 'ref_price' | 'implied_close'
    comparable_to_configured: boolean
    // amount_weighted = 成交额加权（与成交假设审计的逐笔等权均值不同）
    weighting?: 'amount_weighted'
    configured_bps: number | null
    realized_slippage_bps: number | null
    realized_deviation_bps: number | null
    excess_bps: number | null
    excess_cost_amount: number | null
    matched_trades: number
    trades_count: number
    coverage_ratio: number | null
    ref_price_missing: number
    matched_amount: number | null
  }
  capacity: {
    trades_count: number
    max_trade_amount: number | null
    max_trade_pct_equity: number | null
    max_amount_trade_pct_equity: number | null
    avg_trade_pct_equity: number | null
    large_trade_threshold_pct: number
    large_trade_count: number
    large_trade_amount_ratio: number | null
    pressure_level: string
    structure?: CapacityMetrics | null  // K7 规模约束结构指标（老记录为读取时重算）
  }
}

// B6 考核口径验收（对齐 acceptance.compute_acceptance）
export interface AcceptanceCheck {
  metric: string
  op: string
  threshold: number
  value: number | null
  pass: boolean | null
  label: string
}
export interface AcceptanceResult {
  profile: string  // absolute|relative
  pass: boolean | null  // true 全过 / false 有不过 / null 数据不足
  checks: AcceptanceCheck[]
}

export interface BacktestRobustnessItem {
  status: string
  error?: string | null
  computed_at?: string | null
  data?: {
    total_return: number | null
    benchmark_return: number | null
    years_positive: string
    annual: { year: string; return: number | null; max_drawdown: number | null;
              start_date?: string; end_date?: string }[]
    rolling_3y: { start: string; end: string; cagr: number | null; max_drawdown: number | null;
                  start_date?: string; end_date?: string; span_years?: number }[]
    concentration: {
      total_realized_pnl: number
      // 占比字段在毛利/净利 <= 0 时为 null（避免负占比误导）；旧 payload 缺这些键
      top: { code: string; pnl: number; share: number | null;
             share_gross?: number | null; share_net?: number | null }[]
      top20_share: number | null
      gross_profit?: number
      gross_loss?: number
      top20_share_gross?: number | null
      // 期末未平仓：未实现盈亏单列，不计入已实现净利
      unrealized?: {
        total_pnl: number
        cost: number
        market_value: number
        rows: { code: string; quantity: number | null; cost: number;
                market_value: number; pnl: number; share_net: number | null }[]
      }
      profitable_stocks: number
      total_stocks: number
      // 单笔（FIFO 平仓批次）贡献分布
      lots?: {
        count: number
        winners: number
        top: { rank: number; code: string; buy_date: string | null; sell_date: string | null;
               quantity: number; pnl: number;
               share_gross: number | null; share_net: number | null }[]
        cumulative: { n: number; pct_of_lots: number; pnl: number;
                      share_gross: number | null; share_net: number | null }[]
        hhi: number | null
        effective_sources: number | null
      }
    }
    oos: {
      split_year: string
      in_sample: OosSegment
      out_of_sample: OosSegment
      caveat?: string  // W5-O2 伪 OOS 明示（固定切分防时段崩塌，不防全样本调参）
    } | null
  } | null
}

// 持续性检验（阿尔法衰减 vs 风格钟摆）— 对齐 persistence_alpha.compute_persistence
export interface PersistenceYearRow {
  year: number
  is_partial: boolean
  is_calendar_year_complete?: boolean
  has_enough_sample?: boolean
  first_date?: string
  last_date?: string
  anchor_date?: string | null
  trading_days?: number
  nav_return: number | null
  max_drawdown: number | null
  sharpe: number | null
  calmar: number | null
  win_rate: number | null
  profit_factor: number | null
  turnover: number | null
  cost_ratio: number | null
  avg_position_utilization?: number | null
  excess: Record<string, number | null>
  bench_returns: Record<string, number | null>
}
export interface PersistenceRolling {
  dates: string[]
  strat_6m: (number | null)[]
  strat_12m: (number | null)[]
  bench_12m: (number | null)[]
}
export interface PersistenceBenchmarkMeta { code: string; name: string; is_main: boolean; available: boolean }
export interface PersistenceSignal {
  key: 'excess' | 'risk' | 'struct'
  label: string
  detail: string
  status: 'bad' | 'mixed' | 'good' | 'na'
  word: string
}
export interface PersistenceVerdict {
  level: 'alpha_decay' | 'style_pendulum' | 'stable' | 'mixed' | 'insufficient'
  reasons: string[]
  summary: string
  signals?: PersistenceSignal[]
  window_years?: number[]
  scope?: 'raw_nav'
  capacity_dilution?: boolean
  capacity_note?: string
  caveat: string
}
export interface PersistenceAnalysis {
  status: string
  error?: string | null
  computed_at?: string | null
  skipped_benchmarks?: string[]
  data?: {
    status: string
    error: string | null
    years: PersistenceYearRow[]
    rolling: PersistenceRolling
    benchmarks: PersistenceBenchmarkMeta[]
    verdict: PersistenceVerdict
  } | null
}
export async function recomputePersistenceAnalysis(id: number, benchmarkCode?: string) {
  const res = await api.post<ApiResponse<PersistenceAnalysis>>(
    `/backtest/records/${id}/persistence/recompute`,
    null,
    { params: benchmarkCode ? { benchmark_code: benchmarkCode } : undefined },
  )
  return res.data.data
}

export interface OosSegment {
  start: string
  end: string
  return: number | null
  cagr: number | null
  max_drawdown: number | null
  benchmark_return: number | null
}

// 市场多空状态卡（GET /market-gate/status）— 对齐 market_gate_service.fetch_gate_status
export interface MarketGateTransition {
  date: string
  state: number  // -1 空头 / 0 未定 / 1 多头 / 2 多头强势
}

export interface MarketGateStatusItem {
  code: string
  benchmark_name: string
  period: string
  as_of: string              // 最新一根 K 线日期（YYYY-MM-DD）
  direction: number          // -1 空头 / 0 未定 / 1 多头 / 2 多头强势
  direction_label: string
  strength: number           // 0–100
  since: string              // 当前状态起始日
  duration_bars: number      // 持续交易日数（含起始日与 as_of）
  transitions: MarketGateTransition[]  // 最近 N 次转折（新→旧）
  bars: number               // 参与计算的 K 线根数
  // E4 数据新鲜度：预期最新交易日 / 落后交易日数 / 是否超阈值（标黄提示）
  latest_trading_day?: string
  stale_days?: number
  stale?: boolean
  cached: boolean
}

export async function getMarketGateStatus(params: {
  code?: string
  period?: string
  count?: number
  history?: number
  refresh?: boolean
} = {}) {
  const res = await api.get<ApiResponse<MarketGateStatusItem>>('/market-gate/status', { params })
  return res.data.data
}

// E5 统一市场状态面板（GET /market-gate/overview）— 只读，聚合两套机制配置
export interface MarketGateScopeNote {
  key: string
  name: string
  scope: string
  effect: string
  timing: string
}

export interface MarketGateOverviewStrategy {
  id: number
  name: string
  regime_filter_enabled: boolean
  trend_trailing_stop_ratio: number | null
  trend_max_positions: number | null
  market_gate_mode: string
}

export interface MarketGateOverviewPortfolio {
  id: number
  name: string
  market_gate_enabled: boolean
  effective_enabled: boolean
  benchmark_index: string
  indices: string[]
  vote_mode: string
  strength_threshold: number
  bear_reduce_ratio: number
  engine: string
  formula_name: string
  strategies: MarketGateOverviewStrategy[]
}

export interface MarketGateOverview {
  scopes: MarketGateScopeNote[]
  portfolios: MarketGateOverviewPortfolio[]
}

export async function getMarketGateOverview() {
  const res = await api.get<ApiResponse<MarketGateOverview>>('/market-gate/overview')
  return res.data.data
}

// ---------------- 投资看板（只读） ----------------

export interface BoardIndustryItem {
  rank: number | null
  code: string
  name: string
  as_of: string | null
  period: string
  direction: number
  direction_label: string
  strength: number | null
  level: string
  level_label: string
  bull_dur: number | null
  bear_dur: number | null
  lead_days: number | null
  turned_at: string | null
  bias: number | null
  bias_z: number | null
  overbought: boolean
  oversold: boolean
  overbought_watch: boolean
  oversold_watch: boolean
  jd: number | null
  jd_filter: number
  channel_filter: number
  up_str: number | null
  dn_str: number | null
  bars: number | null
  stale: boolean
  bar_closed_at: string | null
  effective_from: string | null
  computed_at: string | null
  divergence: string | null
  divergence_label: string | null
}

export interface BoardStockItem {
  rank: number | null
  code: string
  name: string
  industry_code: string
  as_of: string | null
  period: string
  direction: number
  direction_label: string
  strength: number | null
  level: string
  level_label: string
  bull_dur: number | null
  bear_dur: number | null
  lead_days: number | null
  bias: number | null
  bias_z: number | null
  overbought: boolean
  oversold: boolean
  overbought_watch: boolean
  oversold_watch: boolean
  bars: number | null
  stale: boolean
  bar_closed_at: string | null
  effective_from: string | null
  computed_at: string | null
}

export interface BoardRunInfo {
  id: number
  period: string
  scope: string
  as_of: string | null
  trigger: string | null
  status: string
  started_at: string | null
  finished_at: string | null
  total: number
  ok: number
  skipped: number
  error: string | null
  stats: any
}

export interface BoardMeta {
  formula_version: string
  direction_basis: string
  min_bars: number
  bias_z: { window: number; k: number; include_today: boolean; symmetric: boolean }
  periods: string[]
  universe: { count: number; expected: number; ok: boolean; codes: string[] }
  benchmark: string
  level_labels: Record<string, string>
  caliber_note: string
}

export async function getBoardMeta() {
  const res = await api.get<ApiResponse<BoardMeta>>('/investment-board/meta')
  return res.data.data
}

export async function getBoardSummary(params: {
  period?: string
  benchmark_index?: string
  history?: number
  force?: boolean
} = {}) {
  const res = await api.get<ApiResponse<{
    gate: MarketGateStatusItem
    period: string
    as_of: string | null
    level_counts: Record<string, number>
    watch_counts: { overbought: number; oversold: number }
    benchmark_bull_dur: number | null
    formula_version: string
    latest_run: BoardRunInfo | null
  }>>('/investment-board/summary', { params })
  return res.data.data
}

export async function getBoardIndustries(params: {
  period?: string
  date?: string
  sort?: string
  order?: string
  level?: string
  limit?: number
  benchmark?: string
} = {}) {
  const res = await api.get<ApiResponse<{
    as_of: string | null
    benchmark_bull_dur: number | null
    rows: BoardIndustryItem[]
  }>>('/investment-board/industries', { params })
  return res.data.data
}

export async function getBoardIndustry(code: string, params: {
  period?: string
  date?: string
  benchmark?: string
} = {}) {
  const res = await api.get<ApiResponse<BoardIndustryItem>>(
    `/investment-board/industries/${code}`, { params })
  return res.data.data
}

export async function getBoardIndustryStocks(code: string, params: {
  period?: string
  date?: string
  sort?: string
  order?: string
  limit?: number
  compute?: boolean
} = {}) {
  const res = await api.get<ApiResponse<{
    as_of: string | null
    rows: BoardStockItem[]
    reason?: string | null
  }>>(`/investment-board/industries/${code}/stocks`, { params })
  return res.data.data
}

export interface BoardBreakdownItem {
  key: string
  label: string
  score: number | null
  max: number
}

export interface BoardBreakdown {
  available: boolean
  reason?: string
  code?: string
  period?: string
  as_of?: string
  bars?: number
  direction?: number
  direction_label?: string
  side?: 'up' | 'dn'
  strength?: number | null
  items?: BoardBreakdownItem[]
  ma_count?: number
  ma_total?: number
  volume_state?: string
}

export async function getBoardBreakdown(code: string, params: {
  period?: string
  date?: string
} = {}) {
  const res = await api.get<ApiResponse<BoardBreakdown>>(
    `/investment-board/industries/${code}/breakdown`, { params })
  return res.data.data
}

export async function getBoardLeaders(params: {
  period?: string
  date?: string
  limit?: number
  benchmark?: string
} = {}) {
  const res = await api.get<ApiResponse<{
    as_of: string | null
    benchmark_bull_dur: number | null
    sustained: BoardIndustryItem[]
    reversal: BoardIndustryItem[]
    excess: BoardIndustryItem[]
  }>>('/investment-board/leaders', { params })
  return res.data.data
}

export async function getBoardRun(id: number) {
  const res = await api.get<ApiResponse<BoardRunInfo>>(`/investment-board/runs/${id}`)
  return res.data.data
}

export async function refreshBoard(payload: { period: string; scope: string }) {
  const res = await api.post<ApiResponse<{
    run_id: number
    period: string
    scope: string
    status: string
  }>>('/investment-board/refresh', payload)
  return res.data.data
}

export async function getStockPools() {
  const res = await api.get<ApiResponse<StockPoolItem[]>>('/stock-pools')
  return res.data.data
}

// 通达信用户板块 + 本地残留合并：[{code, name, synced, exists_in_tdx, stock_count}]
export async function getTdxPools() {
  const res = await api.get<ApiResponse<TdxPoolItem[]>>('/stock-pools/tdx')
  return res.data.data
}

// 通达信板块实时成分股：[{stock_code, stock_name}]
export async function getTdxPoolStocks(code: string) {
  const res = await api.get<ApiResponse<TdxPoolStockItem[]>>(`/stock-pools/tdx/${code}/stocks`)
  return res.data.data
}

// 按 code 同步（upsert 本地池 + 全量替换成分股）；已同步的可重同步
export async function syncStockPool(req: { code: string }) {
  const res = await api.post<ApiResponse<StockPoolItem>>('/stock-pools/sync', req)
  return res.data.data
}

// 指数成分股池（source=tq_index）：清单 / 同步 / 已落库成分。
// 同步会独占 TQ 全市场扫描约 2–4 分钟，须手动触发，前端需明确提示。
export interface IndexPoolItem {
  id: number
  code: string
  name: string
  index_code: string
  stock_count: number
  synced_at: string | null
  dynamic_membership: boolean
  block_name: string
  category: 'broad' | 'guozheng' | 'snapshot'
  managed_by?: 'tq_scan' | 'snapshot'
  syncable?: boolean
  // 名义成分数（守卫参照值，2026-12-25）：与 stock_count 对比可看出截面是否被截断
  member_count?: number | null
  member_version?: number
  member_digest?: string | null
  last_change_at?: string | null
}
export async function getIndexPools() {
  const res = await api.get<ApiResponse<IndexPoolItem[]>>('/stock-pools/index')
  return res.data.data
}
export async function getIndexPoolStocks(poolId: number) {
  const res = await api.get<ApiResponse<TdxPoolStockItem[]>>(`/stock-pools/index/${poolId}/stocks`)
  return res.data.data
}
export interface IndexPoolSyncResult {
  id: number
  code: string
  name: string
  index_code: string
  stock_count: number
  /** 本次写入成员区间/快照所用的生效日（YYYY-MM-DD） */
  effective_day?: string
  /** applied=已落库；rejected=截面守卫拒绝（保留旧成分，见 reason） */
  status?: 'applied' | 'rejected'
  /** 被拒绝的原因（本次数 / 名义数 / 阈值） */
  reason?: string | null
  /** 名义成分数与当前开放区间行数（守卫判据，拒绝时便于解释） */
  nominal?: number | null
  current_open?: number
  version: number
  changed: boolean
  added: string[]
  removed: string[]
}
export async function syncIndexPools(req: { codes?: string[]; effective_day?: string }) {
  const res = await api.post<ApiResponse<IndexPoolSyncResult[]>>('/stock-pools/index/sync', req)
  return res.data.data
}
export interface SnapshotPoolRefreshResult extends IndexPoolSyncResult {
  /** 权重文件自身的月末截面日期 */
  snapshot_day?: string
  parquet?: string
}
export async function refreshSnapshotPools(req?: { codes?: string[] }) {
  const res = await api.post<ApiResponse<SnapshotPoolRefreshResult[]>>(
    '/stock-pools/snapshot/refresh', req ?? {})
  return res.data.data
}

export async function deleteStockPool(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/stock-pools/${id}`)
  return res.data.data
}

export async function getFormulas() {
  const res = await api.get<ApiResponse<FormulaItem[]>>('/formulas')
  return res.data.data
}

export interface SignalItem {
  signal_name: string
  signal_type: string  // OPEN|ADD|REDUCE|CLOSE
  trigger_value: number  // 1 或 -1
}

export interface FormulaRequest {
  name: string
  content: string
  signals: SignalItem[]
  formula_count: number  // 注入历史根数（公式级，默认 200）
  engine: string  // tq（默认，原行为）/ builtin（内置引擎，仅回测）
  no_leak_cross: boolean  // 批次 9a：跨周期引用无泄露开关（默认 false=TDX 语义）
}

// 语法预检（POST /formulas/precheck）— 对齐 tdx_formula.syntax_check 返回
export interface PrecheckIssue {
  rule: string  // future | realtime | data | index_only | unknown
  level: string  // error | warning
  name: string
  line: number
  col: number
  message: string
}

export interface PrecheckResult {
  ok: boolean
  issues: PrecheckIssue[]
  errors: string[]
  outputs: string[]  // `:` 输出线名（供信号配置对照）
}

export async function precheckFormula(content: string) {
  const res = await api.post<ApiResponse<PrecheckResult>>('/formulas/precheck', { content })
  return res.data.data
}

// ---- 0016 信号标准化向导（POST /formulas/normalize-preview）----
// 选源公式输出线 + 规则 → 生成新公式源码（`:` 线降级 `:=` + 尾部追加 ±1/±2/0 离散标识线）
export interface NormalizePlan {
  line: string
  rule: 'cross_zero' | 'above_threshold' | 'map_values'
  params: Record<string, unknown>
}

export interface NormOutputLine {
  name: string
  source_line: string
  rule: string
  expr: string
  meaning: string  // 触发含义（说明 trigger_value 取值）
}

export interface NormalizePreviewResult {
  new_content: string
  output_lines: NormOutputLine[]
  warnings: string[]
}

export async function normalizePreview(content: string, plans: NormalizePlan[]) {
  const res = await api.post<ApiResponse<NormalizePreviewResult>>(
    '/formulas/normalize-preview', { content, plans })
  return res.data.data
}

export async function getFormulaDetail(id: number) {
  const res = await api.get<ApiResponse<FormulaItem>>(`/formulas/${id}`)
  return res.data.data
}

export async function createFormula(req: FormulaRequest) {
  const res = await api.post<ApiResponse<FormulaItem>>('/formulas', req)
  return res.data.data
}

export async function updateFormula(id: number, req: FormulaRequest) {
  const res = await api.put<ApiResponse<FormulaItem>>(`/formulas/${id}`, req)
  return res.data.data
}

export async function deleteFormula(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/formulas/${id}`)
  return res.data.data
}

// 通达信公式导入三步（对齐 formulas.tdx_list / tdx_info / import）
export interface TdxFormulaListItem {
  acCode: string
  acName: string
  isSys: number | null
  imported: boolean
  formula_id: number | null
}

export interface TdxFormulaInfo {
  acCode: string
  acName?: string
  isSys?: number
  ParaNum?: number
  Para?: { ParaName: string; Min: string; Max: string; Default: string }[]
  LineNum?: number
  Line?: { LineName: string }[]
}

export async function getTdxFormulas(userOnly = true) {
  const res = await api.get<ApiResponse<TdxFormulaListItem[]>>('/formulas/tdx-list', {
    params: { user_only: userOnly },
  })
  return res.data.data
}

export async function getTdxInfo(acCode: string, formulaType = 0) {
  const res = await api.get<ApiResponse<TdxFormulaInfo>>('/formulas/tdx-info', {
    params: { ac_code: acCode, formula_type: formulaType },
  })
  return res.data.data
}

export async function importTdxFormula(acCode: string) {
  const res = await api.post<ApiResponse<FormulaItem>>('/formulas/import', { ac_code: acCode })
  return res.data.data
}

// ---- 1.3.1 公式试算（POST /formulas/test-run）：任选股票/周期/bar 数跑一遍公式 ----
// 单条输出线的统计：n=参与计算 bar 数；ones=值=1 的次数（信号触发次数）；
// last_values=末 3 根 bar 的输出值（字符串，保留原始精度）
export interface TestRunLine {
  n: number
  ones: number
  last_values: string[]
}

// 公式试算结果：按股票代码分组，每股下按输出线名给统计
export interface TestRunResult {
  results: Record<string, Record<string, TestRunLine>>
  warning?: string  // 非致命告警（如个别股票无行情数据），顶部红字提示
}

export interface TestRunRequest {
  content?: string         // 公式源码（可选——通达信导入公式平台库不存源码，留空走 formula_id 按名计算）
  formula_id?: number      // content 为空时必填：平台公式 id（按名调通达信计算，与回测/实盘同路径）
  stock_codes: string[]    // 股票代码（含后缀格式，如 000001.SZ）最多20 只
  period: string           // 1m|5m|15m|30m|1h|1d|1w|1mon
  count?: number           // bar 根数（默认 20）
  dividend_type?: number   // 复权类型（默认 1=前复权）
  formula_type?: number    // 公式类型（默认 0=技术指标）
}

export async function testRunFormula(req: TestRunRequest) {
  const res = await api.post<ApiResponse<TestRunResult>>('/formulas/test-run', req)
  return res.data.data
}

// ---- 1.3.1 通达信用户板块写入（POST /tdx/user-block）：全量替换板块成分股 ----
export interface UserBlockRequest {
  block_code: string       // 板块代码：由 block_name 确定性派生的 ASCII 码（utils/blockCode deriveBlockCode），同名同码保证幂等
  block_name: string       // 板块显示名（用户输入的中文名）
  stock_codes: string[]    // 成分股代码列表
  show?: boolean           // 是否在通达信里显示该板块
  mode?: 'replace' | 'append'  // replace=覆盖写（默认，后端先清空板块再写入）；append=追加（SDK 原生语义）
}

export interface UserBlockResult {
  block_code: string
  count: number  // 实际写入的股票数
}

export async function sendUserBlock(req: UserBlockRequest) {
  const res = await api.post<ApiResponse<UserBlockResult>>('/tdx/user-block', req)
  return res.data.data
}

export async function getPortfolios() {
  const res = await api.get<ApiResponse<PortfolioItem[]>>('/portfolios')
  return res.data.data
}

export interface StrategyItem {
  name: string
  formula_id: number
  period: string  // 1m|5m|15m|30m|1h|1d|1w|1mon
  role: string  // independent|master|slave
  master_strategy_id: number | null  // 0=本批第N个；null=无
  stock_pool_id?: number | null  // null=继承组合级
  slave_exit_mode?: string  // independent|follow_master（仅 slave 有意义）
  capital_ratio: number
  max_positions: number
  single_open_ratio: number
  stop_loss_ratio: number
  take_profit_ratio: number
  trailing_stop_ratio: number
  add_position_threshold: number
  max_add_count: number
  add_position_ratio: number
  reduce_position_ratio: number
  rotation_enabled: boolean
  rotation_momentum_bars: number
  rotation_hysteresis: number
  regime_filter_enabled: boolean
  trend_trailing_stop_ratio: number | null
  trend_max_positions: number | null
  // E3 策略级门控覆盖（inherit=跟随组合（默认）/off=不受门控/on=强制启用）
  market_gate_mode: string
  exposure_cap_enabled: boolean
  // 不设持仓上限 + 动态等权（默认关）：开启后跳过 max_positions/max_holdings
  unlimited_equal_weight_enabled?: boolean
  single_position_cap_pct?: number
  single_position_cap_enforcement?: string
  equal_weight_min_position_amount?: number
  equal_weight_batch_version?: string
  // XB-2：外部信号绑定（来源=外部文件的公式；普通公式为 null）
  formula_name?: string | null
  signal_source?: 'external_file' | 'internal_formula'
  external_binding?: {
    formula_name: string
    source: string
    direction: string
    period: string
  } | null
}

export interface PortfolioRequest extends SqrtCapacityParams {
  name: string
  stock_pool_id: number
  stock_pool_ids?: number[] | null
  benchmark_index?: string
  initial_capital: number
  max_drawdown: number
  daily_loss_limit: number
  max_holdings: number
  priority?: number  // A2 跨组合下单优先级（数值越大越先处理，默认 0）
  min_commission: number
  buy_commission_rate: number
  sell_commission_rate: number
  stamp_duty_rate: number
  transfer_fee_rate?: number  // 过户费率（买卖双向，默认 0.00001=0.001%）
  slippage: number
  risk_cooldown_days?: number | null  // 风控冷静期（交易日；None=新建默认1/编辑不动；0=关）
  trading_session: string  // full|am|pm
  price_limit_check_enabled?: boolean  // #1 涨跌停校验；None=新建默认开启（实盘仅 TDX/THS 生效，QMT/掘金桥恒放行）/编辑不动
  volume_limit_enabled?: boolean
  volume_limit_ratio?: number  // (0,1]
  minute_volume_limit_ratio?: number | null  // 实盘单次可下单量；(0,1] / null=跟随日线 / 0=关分钟闸门
  adaptive_slippage_enabled?: boolean  // #4 自适应滑点（默认关）
  slippage_impact_coef?: number  // (0,1]，冲击系数，默认 0.10
  position_sizing?: string  // W2: dynamic（默认）|fixed
  liquidity_caliber?: 'same_day_bar' | 'prev5d_avg' | null  // 组合级回测流动性口径（None=不改）
  slippage_caliber?: 'same_day_bar' | 'prev5d_avg' | null  // 组合级滑点分母口径（None=不改）
  // 每日参与率 + 跨日累积（组合级，默认关；undefined/null=请求未携带，编辑不动）
  daily_participation_enabled?: boolean
  daily_participation_ratio?: number        // (0,1]，默认 0.10
  participation_bar_share?: number          // (0,1]，v3 默认 0.004
  participation_bar_volume_factor?: number  // [0,10]，v3 默认 1.0；0=关闭物理上限
  intraday_granularity?: '5m' | '1m'        // 默认 5m
  participation_max_days?: number           // ≥0，默认 2
  participation_min_slice_amount?: number   // ≥0，默认 20000
  daily_loss_basis?: string  // 日内亏损分母：equity（默认，昨收净值）|initial（初始资金）
  cash_enhance_enabled?: boolean
  cash_enhance_equity_threshold?: number | null
  cash_enhance_position_ratio_threshold?: number | null
  equity_cap?: number | null  // W3 容量上限（dynamic 仓位资金封顶，None=不设上限）
  equity_cap_mode?: 'cap' | 'distribute' | null  // cap=只封顶新开仓定量（默认）；distribute=回测日终出金（None=不改）
  max_single_position_pct?: number | null  // 单票上限（0~1 比例，null=不限制；仅实盘生效）
  min_cash_reserve_pct?: number | null     // 现金下限（0~1 比例，null=不限制；仅实盘生效）
  target_utilization?: number | null       // 资金池目标仓位上限（0~1 比例，null=默认 0.95）
  market_gate_enabled?: boolean | null         // 市场多空门控开关（null=请求未携带，编辑不动）
  market_gate_engine?: string | null           // python（默认）| tdx
  market_gate_formula_name?: string | null     // 通达信公式名，空=默认 TQGATE
  // E3 门控维度扩展（null=请求未携带，编辑不动）
  market_gate_indices?: string[] | null        // 多指数投票；空数组=仅 benchmark_index
  market_gate_vote_mode?: string | null        // any（默认）| majority | all
  market_gate_strength_threshold?: number | null // 空头强度门槛 0-100；0=不设门槛
  market_gate_bear_reduce_ratio?: number | null  // 空头减仓比例 0-1；0=关闭
  // 行业门控（组合 JSON 侧，null/undefined=请求未携带，编辑不动）
  industry_gate_mode?: IndustrySettings['industry_gate_mode'] | null
  industry_rank_enabled?: boolean | null
  industry_max_per_industry?: number | null
  industry_weight_enabled?: boolean | null
  industry_overbought_block?: boolean | null
  industry_trail_tighten_enabled?: boolean | null
  industry_trail_tighten_ratio?: number | null
  industry_bear_reduce_ratio?: number | null
  industry_divergence_hint?: boolean | null
  // 开仓名额分配口径（P0，2026-12-07；signal_strength 为 2026-12-18 新增）：
  // code_order（默认，旧行为）/ random / industry / signal_strength；null=请求未携带，编辑不动
  open_rank_mode?: 'code_order' | 'random' | 'industry' | 'signal_strength' | null
  open_rank_seed?: number | null
  // 公司行为（总开关开启才生效；null=请求未携带，编辑不动）
  corporate_actions_enabled?: boolean | null
  dividend_reinvest_enabled?: boolean | null
  suspension_dispose_days?: number | null
  delist_force_close_enabled?: boolean | null
  // 时点股票池 / 熔断处置动作（null=请求未携带，编辑不动）
  pool_pit_enabled?: boolean | null
  breaker_action?: 'notify' | 'halt' | 'half' | 'liquidate' | null
  status: string  // active|archived
  strategies?: StrategyItem[]  // 创建时携带；更新组合时后端忽略（策略单独 CRUD）
}

export async function getPortfolioDetail(id: number) {
  const res = await api.get<ApiResponse<PortfolioItem>>(`/portfolios/${id}`)
  return res.data.data
}

export async function createPortfolio(req: PortfolioRequest) {
  const res = await api.post<ApiResponse<PortfolioItem>>('/portfolios', req)
  return res.data.data
}

export async function updatePortfolio(id: number, req: PortfolioRequest) {
  const res = await api.put<ApiResponse<PortfolioItem>>(`/portfolios/${id}`, req)
  return res.data.data
}

export async function deletePortfolio(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/portfolios/${id}`)
  return res.data.data
}

export interface StrategyDetail {
  id: number
  portfolio_id: number
  name: string
  formula_id: number
  period: string  // 1m|5m|15m|30m|1h|1d|1w|1mon
  role: string  // independent|master|slave
  master_strategy_id: number | null  // 已存在的同组合 master id
  stock_pool_id?: number | null  // null=继承组合级
  slave_exit_mode?: string  // independent|follow_master（仅 slave 有意义）
  capital_ratio: number
  max_positions: number
  single_open_ratio: number
  stop_loss_ratio: number
  take_profit_ratio: number
  trailing_stop_ratio: number
  add_position_threshold: number
  max_add_count: number
  add_position_ratio: number
  reduce_position_ratio: number
  rotation_enabled: boolean
  rotation_momentum_bars: number
  rotation_hysteresis: number
  regime_filter_enabled: boolean
  trend_trailing_stop_ratio: number | null
  trend_max_positions: number | null
  // XB-2：外部信号绑定（来源=外部文件的公式；普通公式为 null）
  formula_name?: string | null
  signal_source?: 'external_file' | 'internal_formula'
  external_binding?: {
    formula_name: string
    source: string
    direction: string
    period: string
  } | null
  // E3 策略级门控覆盖（inherit=跟随组合（默认）/off=不受门控/on=强制启用）
  market_gate_mode: string
  exposure_cap_enabled: boolean
  max_order_amount?: number | null  // 单笔最大买入金额（元），null=不限
  max_order_pct_equity?: number | null  // 单笔权益比例上限（0~1），与上者取小
  // 不设持仓上限 + 动态等权（默认关）
  unlimited_equal_weight_enabled: boolean
  single_position_cap_pct: number
  single_position_cap_enforcement: string  // alert（默认）| force_trim
  equal_weight_min_position_amount: number
  equal_weight_batch_version: string
  requote_enabled: boolean
  requote_max_attempts: number
  requote_price_mode: string  // tick|adaptive（H4）
  requote_max_slippage_ticks: number  // H4 最大追价档数
  // 风控卖单追价（仅止损/止盈/移动止损的 SELL）
  risk_chase_ticks: number
  risk_chase_max_attempts: number
  split_order_enabled: boolean
  split_order_threshold: number
  // H3 切片增强（null/0 = 按阈值默认推导）
  split_order_count: number | null
  split_order_min_qty: number | null
  split_order_interval_seconds: number | null
  split_order_interval_jitter: boolean
  split_order_volume_pct: number | null
  risk_timing: string  // next_day|immediate
  reversal_disposition?: 'hold' | 'close_next_open'  // 14:50 反转处置（默认 close_next_open）
  signal_frequency?: string | null
  signal_at?: string | null
  signal_weekday?: number | null
  signal_data_end?: string | null
  // 风控评估周期集合（逗号分隔，null=跟随 period）
  risk_eval_periods?: string | null
}

export interface StrategyRequest {
  name: string
  formula_id: number
  period: string  // 1m|5m|15m|30m|1h|1d|1w|1mon
  role: string  // independent|master|slave
  master_strategy_id: number | null  // 已存在的同组合 master id
  stock_pool_id?: number | null  // null=继承组合级
  slave_exit_mode?: string  // independent|follow_master（仅 slave 有意义）
  capital_ratio: number
  max_positions: number
  single_open_ratio: number
  stop_loss_ratio: number
  take_profit_ratio: number
  trailing_stop_ratio: number
  add_position_threshold: number
  max_add_count: number
  add_position_ratio: number
  reduce_position_ratio: number
  rotation_enabled?: boolean
  rotation_momentum_bars?: number
  rotation_hysteresis?: number
  regime_filter_enabled?: boolean
  trend_trailing_stop_ratio?: number | null
  trend_max_positions?: number | null
  // E3 策略级门控覆盖（inherit/off/on；null=请求未携带）
  market_gate_mode?: string | null
  exposure_cap_enabled?: boolean
  max_order_amount?: number | null  // 单笔最大买入金额（元），null=不限
  max_order_pct_equity?: number | null  // 单笔权益比例上限（0~1），与上者取小
  // 不设持仓上限 + 动态等权（默认关；null=请求未携带，编辑不动）
  unlimited_equal_weight_enabled?: boolean | null
  single_position_cap_pct?: number | null
  single_position_cap_enforcement?: string | null
  equal_weight_min_position_amount?: number | null
  equal_weight_batch_version?: string | null
  requote_enabled?: boolean
  requote_max_attempts?: number
  requote_price_mode?: string  // tick|adaptive（H4）
  requote_max_slippage_ticks?: number
  risk_chase_ticks?: number | null
  risk_chase_max_attempts?: number | null
  split_order_enabled?: boolean
  split_order_threshold?: number
  split_order_count?: number | null
  split_order_min_qty?: number | null
  split_order_interval_seconds?: number | null
  split_order_interval_jitter?: boolean
  split_order_volume_pct?: number | null
  risk_timing?: string  // next_day|immediate
  reversal_disposition?: 'hold' | 'close_next_open'  // 14:50 反转处置（默认 close_next_open）
  signal_frequency?: string | null
  signal_at?: string | null
  signal_weekday?: number | null
  signal_data_end?: string | null
  // 风控评估周期集合（逗号分隔周期串；null/空=跟随 period，等价旧行为）
  risk_eval_periods?: string | null
}

// 独立子策略 CRUD（两层设计：组合下单独管理子策略）
export async function getStrategies(pid: number) {
  const res = await api.get<ApiResponse<StrategyDetail[]>>(`/portfolios/${pid}/strategies`)
  return res.data.data
}

export async function createStrategy(pid: number, req: StrategyRequest) {
  const res = await api.post<ApiResponse<StrategyDetail>>(`/portfolios/${pid}/strategies`, req)
  return res.data.data
}

export async function updateStrategy(pid: number, sid: number, req: StrategyRequest) {
  const res = await api.put<ApiResponse<StrategyDetail>>(`/portfolios/${pid}/strategies/${sid}`, req)
  return res.data.data
}

export async function deleteStrategy(pid: number, sid: number) {
  const res = await api.delete<ApiResponse<null>>(`/portfolios/${pid}/strategies/${sid}`)
  return res.data.data
}

export async function getBacktestRecords() {
  const res = await api.get<ApiResponse<BacktestRecordItem[]>>('/backtest/records')
  return res.data.data
}

export interface BacktestRequest extends SqrtCapacityParams {
  portfolio_strategy_id: number
  name: string
  start_date: string  // YYYY-MM-DD
  end_date: string    // YYYY-MM-DD
  dividend_mode?: 'front' | 'back' | 'dual' | 'exact'  // 复权模式：exact 不复权+公司行为(默认)/前复权/后复权/dual 历史兼容
  evaluation_profile?: 'absolute' | 'relative'  // B6 考核口径（默认 absolute）
  is_oos_gate_enabled?: boolean                 // C7 IS/OOS 采纳门槛（默认关）
  oos_gate_min_ratio?: number                   // (0,2]，默认 0.5
  fee_reserve_enabled?: boolean                 // 费用预留（默认关）：买入审批含佣金防负现金
  bond_t0_enabled?: boolean                     // 可转债 T+0 回转（默认关，仅回测）：转债当日买入当日可卖
  bond_lot_enabled?: boolean                    // 可转债 10 张取整（默认关，仅回测）：转债最小交易单位 10 张
  adaptive_slippage_enabled?: boolean           // 自适应滑点 run 级覆盖（undefined=用组合默认）
  slippage_impact_coef?: number                 // (0,1]，run 级覆盖冲击系数（undefined=用组合默认）
  volume_limit_enabled?: boolean                // 成交量约束 run 级覆盖（undefined=用组合默认）
  volume_limit_ratio?: number                   // (0,1]，run 级覆盖占比（undefined=用组合默认）
  capacity_model?: 'linear' | 'sqrt'            // 容量模型 run 级覆盖（undefined=linear 旧口径）
  capacity_impact_k?: number                    // sqrt 冲击系数（0,1]，0.05/0.10/0.20 敏感性对照
  liquidity_caliber?: 'same_day_bar' | 'prev5d_avg'  // 成交量闸门分母（undefined=same_day_bar 旧口径）
  slippage_caliber?: 'same_day_bar' | 'prev5d_avg'  // 滑点冲击分母（undefined=same_day_bar 旧口径）
  equity_cap?: number                           // 容量上限 run 级覆盖，>0（undefined=用组合默认）
  daily_close_peak_enabled?: boolean            // 日末 peak 保护（默认关）：仅当日最后一根 bar 更新峰值/回撤
  daily_loss_basis?: 'equity' | 'initial' | null   // 日内亏损分母 run 级覆盖（null/undefined=跟随组合）
  exit_mode?: 'live' | 'signal' | 'trailing' | 'hybrid'  // 回测退出模式（默认 live 与实盘一致，内存注入不落表）
  time_stop_bars?: number                          // hybrid/signal 最长持有交易日（>0 生效）
  market_gate_enabled?: boolean | null             // 市场多空门控 run 级三态覆盖（null/undefined=跟随组合）
  industry_settings?: Partial<IndustrySettings>     // 行业门控 run 级临时覆盖（undefined=跟随组合，不改配置）
  limit_fill_enabled?: boolean                  // 限价成交模型（默认关=旧行为；开启才按 low/high 穿越判成交并顺延）
  // 每日参与率 + 跨日累积成交模型 run 级覆盖（2026-12-23，默认关）：
  // undefined=跟随组合配置；显式值只对本次回测生效（弹窗传 enabled 即本次强制）
  daily_participation_enabled?: boolean
  daily_participation_ratio?: number            // (0,1]
  participation_bar_share?: number              // (0,1]，单 bar 分摊比例（v3 默认 0.004）
  participation_bar_volume_factor?: number      // [0,10]，单切片 ≤ k × 该 bar 量（默认 1.0；0=关闭）
  intraday_granularity?: '5m' | '1m'
  participation_max_days?: number               // ≥0，0=不限（默认 2=信号次日+再顺延一天）
  participation_min_slice_amount?: number       // ≥0（元）
  pool_pit_enabled?: boolean | null             // 时点股票池 run 级三态覆盖（null/undefined=跟随组合；true=按成分调整表区间判当日成分）
  max_order_amount?: number                        // 策略单笔上限 run 级覆盖（undefined=跟随组合；0=本次不限额）
  loan_model_plan?: Record<string, unknown>        // 资金池 B3：L2 拼盘借贷计划（默认不带）
  gate_release_plan?: Record<string, unknown>      // 资金池 D3/D4：门控释放/召回（默认不带）
  pairing_plan_id?: number                         // 资金池 B6：回测完成后绑定该拼盘
}

// 资金池 D4：门控释放/召回时间轴（只读；None=未启用）
export interface GateReleaseEvent {
  day: string
  gate: string          // OPEN / CLOSED / UNKNOWN
  status: string        // IDLE / PENDING_RELEASE / RELEASED / REOPENING
  release_amount: string | null
  recalled: string[]
  shortfall: string
  reasons: string[]     // 原因码（gate_closed_confirmed / release_done / ...）
  budgets?: Record<string, string>
  due_recalled?: string[]
}
export interface GateReleaseResult {
  version: string
  lender_strategy_id: number
  borrower_strategy_id: number
  events: GateReleaseEvent[]
  states: Record<string, unknown>
  final_budgets: Record<string, string>
  loan_book: Record<string, unknown>
}

// C7 IS/OOS 采纳门槛评估结果（回测完成时返回；未启用为 null）
export interface BacktestGateResult {
  status: 'passed' | 'rejected' | null
  reasons: string[]
  min_ratio: number
}
export interface BacktestRunResult {
  record_id: number
  warnings: string[]
  gate: BacktestGateResult | null
  gate_release?: GateReleaseResult | null
  canceled?: boolean
}

export async function runBacktest(req: BacktestRequest) {
  const res = await api.post<ApiResponse<BacktestRunResult>>('/backtest', req)
  return res.data.data
}

/** 基础回测进行中的进度快照（POST 同步等待期前端轮询展示进度条）。 */
export interface BacktestRunProgress {
  status: 'idle' | 'running'
  record_id: number | null
  name?: string
  pct: number
  stage?: string
  elapsed_seconds: number
  eta_seconds: number
  updated_at?: string
}

export async function getBacktestRunProgress() {
  const res = await api.get<ApiResponse<BacktestRunProgress>>('/backtest/run-progress')
  return res.data.data
}

// B6：详情可按 profile 临时切换验收口径（不改记录存储值）
export async function getBacktestDetail(id: number, profile?: 'absolute' | 'relative') {
  const res = await api.get<ApiResponse<BacktestDetailItem>>(`/backtest/records/${id}`, {
    params: profile ? { profile } : undefined,
  })
  return res.data.data
}

export async function deleteBacktestRecord(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/backtest/records/${id}`)
  return res.data.data
}

// K1 协作式取消：请求中止运行中的回测（引擎下一根 bar 前退出，记录标 canceled）
export async function cancelBacktestRecord(id: number) {
  const res = await api.post<ApiResponse<{ record_id: number; cancel_requested: boolean }>>(
    `/backtest/records/${id}/cancel`)
  return res.data.data
}

// ===== 回测续跑：起始日期不变、截止日期后调，只跑新增时期并接上原记录 =====
export interface BacktestResumePrecheck {
  ok: boolean
  reason: string | null
  info?: {
    record_id: number
    name: string
    portfolio_strategy_id: number
    start_date: string
    end_date: string
    cutoff_date: string
    replay_trading_days: number
    mode: 'checkpoint' | 'bounded_replay'
    snapshot_count: number
    trade_count: number
  }
}

export interface BacktestResumeResult {
  status: string
  record_id: number
  resume_mode: 'checkpoint' | 'bounded_replay'
  start_date: string
  from_end_date: string
  end_date: string
  cutoff_date: string
  engine_start: string
  seed_date: string | null
  appended_snapshots: number
  appended_trades: number
  elapsed_seconds: number
  warnings: string[]
}

export interface BacktestResumeStage {
  key: string
  label: string
  status: 'pending' | 'running' | 'done' | 'skipped'
  elapsed_seconds: number | null
  percent: number | null
  detail: string
}

export interface BacktestResumeProgress {
  record_id: number
  status: 'idle' | 'running' | 'completed' | 'failed'
  mode?: 'checkpoint' | 'bounded_replay'
  cutoff_date?: string
  engine_start?: string
  new_end_date?: string
  started_at?: string
  elapsed_seconds: number
  error: string | null
  stages: BacktestResumeStage[]
}

export async function precheckBacktestResume(id: number, endDate?: string) {
  const res = await api.get<ApiResponse<BacktestResumePrecheck>>(
    `/backtest/records/${id}/resume/precheck`, { params: end_date_param(endDate) })
  return res.data.data
}

function end_date_param(endDate?: string) {
  return endDate ? { end_date: endDate } : undefined
}

export async function resumeBacktestRecord(
  id: number, endDate: string, replayTradingDays?: number,
) {
  const res = await api.post<ApiResponse<BacktestResumeResult>>(
    `/backtest/records/${id}/resume`,
    { end_date: endDate, replay_trading_days: replayTradingDays },
    { timeout: 1800000 },
  )
  return res.data.data
}

export async function getBacktestResumeProgress(id: number) {
  const res = await api.get<ApiResponse<BacktestResumeProgress>>(
    `/backtest/records/${id}/resume/progress`)
  return res.data.data
}

// ===== C8 walk-forward 滚动验证 =====
export interface WalkForwardRequest {
  portfolio_strategy_id: number
  name: string
  start_date: string
  end_date: string
  train_years: number
  test_years: number
  oos_gate_min_ratio: number
  dividend_mode: 'front' | 'back' | 'dual' | 'exact'
  evaluation_profile: 'absolute' | 'relative'
  /** 回测退出模式（run 级，透传给每个窗口子回测；缺省 live）。 */
  exit_mode?: 'live' | 'signal' | 'trailing' | 'hybrid'
  /** 最长持有交易日：signal/hybrid 必填正整数。 */
  time_stop_bars?: number
  /** 成本口径（2026-12-24，undefined=跟随组合/API 缺省）：透传给每个窗口子回测，
   * 与单跑弹窗同口径，否则同一组合同一区间两入口的成绩不可比。 */
  fee_reserve_enabled?: boolean
  adaptive_slippage_enabled?: boolean
  slippage_impact_coef?: number
  volume_limit_enabled?: boolean
  volume_limit_ratio?: number
}
export interface WalkForwardWindow {
  index: number
  train: { start: string | null; end: string | null }
  test: { start: string | null; end: string | null }
  record_id: number | null
  is_cagr: number | null
  oos_cagr: number | null
  oos_return: number | null
  oos_benchmark_return: number | null
  gate: { status: 'passed' | 'rejected' | null; reasons: string[] }
  error?: string
}
export interface WalkForwardSummary {
  windows: WalkForwardWindow[]
  windows_passed: string  // "k/n"
  /** 未过门槛窗口数（gate.status === 'rejected'）。旧记录缺该键，按 windows 现算。 */
  windows_rejected?: number
  /** 数据不足未评估窗口数（gate.status === null 且未出错）。旧记录缺该键。 */
  windows_unevaluated?: number
  windows_errored: number  // W5-L5 出错窗口数
  overall_pass: boolean
}
export interface WalkForwardRunItem {
  id: number
  portfolio_strategy_id: number
  name: string
  start_date: string | null
  end_date: string | null
  train_years: number
  test_years: number
  oos_gate_min_ratio: number | null
  status: string
  error_message: string | null
  summary: WalkForwardSummary | null
  created_at: string | null
  completed_at: string | null
}
export async function runWalkForward(req: WalkForwardRequest) {
  const res = await api.post<ApiResponse<{
    run_id: number
    status: string
    windows_passed: string
    overall_pass: boolean
    error: string | null
  }>>('/backtest/walk-forward', req)
  return res.data.data
}
export async function getWalkForwardRuns() {
  const res = await api.get<ApiResponse<WalkForwardRunItem[]>>('/backtest/walk-forward')
  return res.data.data
}
export async function getWalkForwardRun(id: number) {
  const res = await api.get<ApiResponse<WalkForwardRunItem>>(`/backtest/walk-forward/${id}`)
  return res.data.data
}
export async function deleteWalkForwardRun(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/backtest/walk-forward/${id}`)
  return res.data.data
}

// ===== P2b 参数微扰敏感性分析 =====
export interface ParamPerturbRequest {
  portfolio_strategy_id: number
  name: string
  start_date: string
  end_date: string
  perturb_pct: number  // (0,0.5]
  dividend_mode: 'front' | 'back' | 'dual' | 'exact'
  evaluation_profile: 'absolute' | 'relative'
  /** 回测退出模式（run 级，透传给每轮子回测；缺省 live）。 */
  exit_mode?: 'live' | 'signal' | 'trailing' | 'hybrid'
  /** 最长持有交易日：signal/hybrid 必填正整数。 */
  time_stop_bars?: number
  /** 成本口径（2026-12-24，undefined=跟随组合/API 缺省）：基准轮与扰动轮同口径，
   * 否则「基准 vs 扰动」的差值里混进成本口径差异。 */
  fee_reserve_enabled?: boolean
  adaptive_slippage_enabled?: boolean
  slippage_impact_coef?: number
  volume_limit_enabled?: boolean
  volume_limit_ratio?: number
}
export interface PerturbRoundMetrics {
  record_id: number | null
  status: string | null
  annual_return: number | null
  total_return: number | null
  max_drawdown: number | null
  win_rate: number | null
  profit_factor: number | null
  sharpe_ratio: number | null
  total_trades: number | null
  error: string | null
}
export interface PerturbRound extends PerturbRoundMetrics {
  param: string
  direction: 'low' | 'high'
  factor: number
}
export interface PerturbParamBlock {
  param: string
  low: PerturbRound | null
  high: PerturbRound | null
  delta_cagr: number | null  // 实为年化收益差值（high − low）
  /** 后端口径敏感度 = |年化变化| / 扰动幅度（单方向可扰动时按 |单端 − 基准| / pct） */
  sensitivity: number | null
  /** 只有一个方向可扰动（delta_cagr 为 null，敏感度来自单端对比） */
  asymmetric?: boolean
}
export interface ParamPerturbSummary {
  baseline: PerturbRoundMetrics
  rounds: PerturbRound[]
  params: PerturbParamBlock[]
  most_sensitive: string | null
}
export interface ParamPerturbRunItem {
  id: number
  portfolio_strategy_id: number
  name: string
  start_date: string | null
  end_date: string | null
  perturb_pct: number | null
  status: string
  error_message: string | null
  summary: ParamPerturbSummary | null
  created_at: string | null
  completed_at: string | null
}
export async function runParamPerturb(req: ParamPerturbRequest) {
  const res = await api.post<ApiResponse<{
    run_id: number
    status: string
    rounds_run: string
    most_sensitive: string | null
    error: string | null
  }>>('/backtest/param-perturb', req)
  return res.data.data
}
export async function getParamPerturbRuns() {
  const res = await api.get<ApiResponse<ParamPerturbRunItem[]>>('/backtest/param-perturb')
  return res.data.data
}
export async function getParamPerturbRun(id: number) {
  const res = await api.get<ApiResponse<ParamPerturbRunItem>>(`/backtest/param-perturb/${id}`)
  return res.data.data
}
export async function deleteParamPerturbRun(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/backtest/param-perturb/${id}`)
  return res.data.data
}

export interface CrisisAlphaBenchmarkResolution {
  from_snapshot: boolean
  mismatch: boolean
  benchmark_code: string
  benchmark_name: string
  live_benchmark_code: string
  live_benchmark_name: string
  stored_benchmark_code: string | null
  stored_benchmark_name: string | null
}

export interface CrisisAlphaRecomputeResult {
  status: string
  error: string | null
  computed_at: string | null
  skipped_benchmarks?: string[]
  benchmark_resolution?: CrisisAlphaBenchmarkResolution
}

export async function recomputeCrisisAlpha(id: number) {
  const res = await api.post<ApiResponse<CrisisAlphaRecomputeResult>>(
    `/backtest/records/${id}/crisis-alpha/recompute`)
  return res.data.data
}

// ---- 市场状态×绩效分析（机遇/中性Alpha，regime-alpha 阶段二）----

export interface MarketRegimeStateRow {
  label: string
  label_cn: string
  weeks: number
  ratio: number | null
  strategy_return: number | null
  benchmark_return: number | null
  excess_return: number | null
  win_rate: number | null
  max_drawdown: number | null
  turnover: number | null
  cost_ratio: number | null
}

export interface MarketRegimeBigUpTest {
  threshold: number
  n: number
  avg_strategy: number | null
  avg_benchmark: number | null
  win_rate: number | null
}

export interface MarketRegimeOppCat {
  count: number
  avg_strategy: number | null
}

export interface MarketRegimeReboundSegment {
  start_date: string
  end_date: string
  trough_date: string
  weeks: number
  benchmark_rebound_pct: number | null
  strategy_rebound_pct: number | null
  elasticity: number | null
  benchmark_recover_days: number | null
  benchmark_recovered: boolean
  strategy_recover_days: number | null
  strategy_recovered: boolean
}

export interface MarketRegimeData {
  meta: {
    strategy_name: string
    benchmark_name: string
    n_weeks_labeled: number
    n_weeks_total: number
    state_week_counts: Record<string, number>
  }
  regime_table: Record<string, MarketRegimeStateRow>
  opportunity: {
    n_bull_weeks: number
    up_capture: number | null
    miss_ratio: number
    big_up_tests: MarketRegimeBigUpTest[]
    cats: Record<string, MarketRegimeOppCat>
  }
  rebound: {
    n_segments: number
    avg_elasticity: number | null
    segments: MarketRegimeReboundSegment[]
  }
  neutral: {
    n_range_weeks: number
    range_ratio: number | null
    cumulative_return: number | null
    annualized_return: number | null
    annualized_return_note?: string
    win_rate: number | null
    n_range_days: number
    monthly_trades: number | null
    annual_turnover: number | null
    cost_gross_ratio: number | null
    whipsaw_count: number
    whipsaw_days: number
    avg_trade_pnl: {
      trend: number | null
      trend_count: number
      range: number | null
      range_count: number
    }
  }
  style: StyleBlock
  dispersion: DispersionBlock
  exposure: ExposureBlock
  // 增强A：巨潮四象限纯风格暴露（规模×成长/价值，399372~399377）；老记录无此键
  quadrant_exposure?: ExposureBlock
  industry_attribution: IndustryAttributionBlock
  robustness: RobustnessBlock
}

// ---- 轻量稳健性（FR-20）----

export interface RobustHalfYearRow {
  period: string
  start_date: string
  end_date: string
  strategy_return: number
  benchmark_return: number
  excess_return: number
  max_drawdown: number
  sharpe: number | null
}

export interface RobustDist {
  median: number | null
  min: number | null
  max: number | null
  negative_ratio: number | null
}

export interface RobustWindow {
  window: number
  n_samples: number
  returns: RobustDist
  sharpe: RobustDist
  histogram: { label: string; count: number }[]
}

export interface RobustSensitivityRow {
  code: string
  name: string
  is_primary: boolean
  available: boolean
  n_days: number
  strategy_total_return: number | null
  benchmark_total_return: number | null
  beta: number | null
  jensen_alpha: number | null
  excess_annual_return: number | null
  tracking_error: number | null
  information_ratio: number | null
  up_capture_ratio: number | null
  down_capture_ratio: number | null
  excess_max_drawdown: number | null
}

export interface RobustnessBlock {
  status: 'ok' | 'insufficient' | 'failed'
  error?: string
  n_days?: number
  start_date?: string
  end_date?: string
  half_year_matrix?: RobustHalfYearRow[]
  rolling?: {
    weekly_points: number
    windows: RobustWindow[]
  }
  longest_loss_window?: {
    start_date: string | null
    trough_date: string | null
    end_date: string | null
    days: number
    drawdown: number | null
  }
  benchmark_sensitivity?: RobustSensitivityRow[]
}

// ---- 风格轮动 / 分化度 / 隐含风格暴露（FR-13 ~ FR-16）----

export interface StyleWeekRow {
  date: string
  label: string
  leader_code: string | null
  leader_return: number
  // FR-13 双窗口（Minor-2 修复）：20W 快窗口标签，老记录 payload 无此键
  fast_label?: string
  fast_leader_code?: string | null
}

export interface StyleMatrixRow {
  label: string
  weeks: number
  ratio: number
  strategy_return: number | null
  leader_return: number | null
  excess_return: number | null
  win_rate: number | null
  max_drawdown: number | null
}

export interface StyleBlock {
  available_codes: string[]
  skipped: string[]
  weeks: StyleWeekRow[]
  matrix: Record<string, StyleMatrixRow>
  // FR-13 双窗口：快窗口周数与 20W/60W 标签一致周占比（老记录无此键）
  fast_window?: number
  label_agree_ratio?: number | null
}

export interface DispersionPoint {
  date: string
  dispersion: number
}

export interface DispersionBucket {
  count: number
  mean_excess: number | null
  win_rate: number | null
  threshold: number | null
}

export interface DispersionBlock {
  available_codes: string[]
  skipped: string[]
  series: DispersionPoint[]
  buckets: {
    low: DispersionBucket
    mid: DispersionBucket
    high: DispersionBucket
  }
}

export interface ExposureBlock {
  available_codes: string[]
  available_names: string[]
  skipped: string[]
  dates: string[]
  corr: Record<string, (number | null)[]>
  beta: Record<string, (number | null)[]>
  window: number
}

// ---- 行业归因（FR-17，通达信二级行业 881）----

export interface IndustryExposureSeries {
  code: string
  name: string
  avg_weight: number
  weights: number[]
}

export interface IndustryExposureBlock {
  dates: string[]
  series: IndustryExposureSeries[]
  cash: number[]
}

export interface IndustryHitRatePeriod {
  top_n: number
  periods: number
  periods_holding: number
  hits: number
  hit_rate: number | null
  details: {
    period: string
    held: string[]
    leaders: string[]
    hit: boolean
  }[]
}

export interface IndustryContributionRow {
  code: string
  name: string
  avg_weight: number
  index_return: number | null
  contribution: number
}

export interface IndustryAttributionBlock {
  status: 'ok' | 'needs_rerun' | 'failed'
  taxonomy: string
  reason?: string
  error?: string
  n_days?: number
  unmapped_codes?: string[]
  exposure?: IndustryExposureBlock
  hit_rate?: {
    weekly: IndustryHitRatePeriod
    monthly: IndustryHitRatePeriod
  }
  contribution?: {
    available: boolean
    rows: IndustryContributionRow[]
    total_contribution: number | null
  }
}

export interface BacktestMarketRegimeItem {
  status: 'completed' | 'insufficient' | 'failed'
  error: string | null
  computed_at: string | null
  skipped_benchmarks: string[]
  benchmark_code: string
  benchmark_name: string
  data: MarketRegimeData | null
}

export async function recomputeMarketRegime(id: number) {
  const res = await api.post<ApiResponse<CrisisAlphaRecomputeResult>>(
    `/backtest/records/${id}/market-regime/recompute`)
  return res.data.data
}

export interface RobustnessRecomputeResult {
  status: string
  error?: string | null
  computed_at?: string | null
}

export async function recomputeRobustness(id: number) {
  const res = await api.post<ApiResponse<RobustnessRecomputeResult>>(
    `/backtest/records/${id}/robustness/recompute`)
  return res.data.data
}

export interface ValidationRecomputeResult {
  status: string
  error?: string | null
  capacity: string[]
  capacity_metrics: Record<string, unknown>
  crisis: Array<Record<string, unknown>>
  oos: Record<string, unknown> | null
}

// 离线重算验证结论（容量/危机/样本外），保留 signal_funnel / execution_audit
export async function recomputeValidation(id: number) {
  const res = await api.post<ApiResponse<ValidationRecomputeResult>>(
    `/backtest/records/${id}/validation/recompute`)
  return res.data.data
}

export interface EvaluationRecomputeResult {
  status: string
  error?: string | null
  evaluations?: Record<string, unknown>
}

// 离线重算组合级绩效评估（老记录补算基准相对等指标）
export async function recomputeEvaluation(id: number) {
  const res = await api.post<ApiResponse<EvaluationRecomputeResult>>(
    `/backtest/records/${id}/evaluations/recompute`)
  return res.data.data
}

export interface PoolCompareRequest {
  portfolio_strategy_id: number
  pool_ids: number[]
  start_date: string
  end_date: string
  name_prefix?: string
  dividend_mode?: 'front' | 'back' | 'dual' | 'exact'
}

export interface PoolCompareItem {
  pool_id: number
  pool_name: string
  record_id: number | null
  status: string
  error?: string | null
  metrics: {
    total_return: number | null
    annual_return: number | null
    max_drawdown: number | null
    sharpe_ratio: number | null
    win_rate: number | null
    profit_factor: number | null
    total_trades: number | null
    avg_position_utilization: number | null
    benchmark_return: number | null
  } | null
  robustness: { oos?: { out_of_sample?: { cagr: number | null } | null } | null } | null
}

export async function compareBacktestPools(req: PoolCompareRequest) {
  const res = await api.post<ApiResponse<{ comparisons: PoolCompareItem[] }>>(
    '/backtest/robustness/compare', req)
  return res.data.data
}

export async function compareBacktestRecords(record_ids: number[]) {
  const res = await api.post<ApiResponse<BacktestCompareResult>>(
    '/backtest/records/compare', { record_ids })
  return res.data.data
}

// ---- B4b: 实盘历史查询（订单/成交/持仓）----

export interface LiveOrderItem {
  id: number
  stock_code: string
  trade_type: string  // BUY|SELL
  order_type: string
  price: number | null
  quantity: number
  filled_quantity: number
  filled_price: number | null
  status: string  // submitted|filled|partial|rejected|canceled|deferred|blocked_window
  error_message: string | null
  // 状态类提示（与错误分开）：deferred 单的等待说明，如「等 T+1 开盘（信号日 …）」
  // /「等待首根 1m bar」/「保护窗暂缓（15:10 后恢复）」。非 deferred 为 null。
  status_note?: { code: string; text: string; date?: string | null } | null
  signal_name: string | null
  signal_type: string | null
  bar_time: string | null
  created_at: string | null
  // H5 进度：拆单分组/序号/总数、追价次数、组级汇总（普通委托为 null）
  split_group?: string | null
  split_seq?: number | null
  split_total?: number | null
  split_summary?: {
    total: number
    filled_children: number
    remaining_quantity: number
  } | null
  requote_attempt?: number | null
}

export interface LiveTradeItem {
  id: number
  stock_code: string
  trade_type: string
  price: number
  quantity: number
  amount: number
  commission: number
  stamp_duty: number
  trade_time: string | null
}

export interface LivePositionItem {
  stock_code: string
  quantity: number
  avg_cost: number
  market_value: number
  // 归属（组合策略/子策略）；旧数据/旧接口可能缺省
  portfolio_id?: number | null
  strategy_id?: number | null
  // 来源：strategy=策略持仓（缺省按 strategy）/ external=账户原有持仓
  source?: string
  // 归属：pool=在组合股票池内 / fallback=不在池内、按兜底规则挂到首个组合；
  // 旧数据/旧接口缺省时按 pool 降级（不显示徽标）
  attribution?: 'pool' | 'fallback'
  // 池外外部仓（代码不在任何组合股票池）：true 时前端显示「池外·不参与风控」徽章；
  // 旧接口缺省/池信息未知时按 false 降级（不显示徽章）
  out_of_pool?: boolean
  // 平台自己买入且未平掉的股数（槽位闸口径）：>0 才占 max_positions 名额，
  // 账户原有/手工导入仓恒 0；旧接口缺省时前端按「—」处理
  platform_quantity?: number
  // D6 峰值（移动止损基准）：峰值价格 / 峰值日期 / 来源（bar/table/period/daily/
  // snapshot/cost/import）与中文标签；旧接口缺省时前端显示「—」
  highest_price?: number
  peak_bar_time?: string | null
  peak_source?: string | null
  peak_source_label?: string | null
}

export async function getLiveOrders(sessionId: number, status?: string) {
  const params = status ? { status } : {}
  const res = await api.get<ApiResponse<LiveOrderItem[]>>(`/live/sessions/${sessionId}/orders`, { params })
  return res.data.data
}

/** G1：待放行的顺延委托（DB 权威 + 运行中内存可达性标记）。 */
export interface LiveDeferredOrderItem {
  id: number
  portfolio_strategy_id: number | null
  strategy_id: number | null
  stock_code: string
  trade_type: string
  price: number | null
  quantity: number
  signal_type?: string | null
  signal_name?: string | null
  period?: string | null
  bar_time?: string | null
  signal_bar_date?: string | null
  status: string
  retry_count: number
  error_message?: string | null
  // 状态说明（非错误）：如「等 T+1 开盘（信号日 …）」「保护窗暂缓（15:10 后恢复）」
  status_note?: { code: string; text: string; date?: string | null } | null
  in_memory: boolean
  // 资金可达性（放行顺序逐笔扣减）：required_amount=本单金额，
  // cash_available=轮到本单时的可用现金，shortfall>0=还差多少；reachable=队列+现金都可达
  required_amount?: number | null
  cash_available?: number | null
  shortfall?: number
  reachable?: boolean
  // 资金释放补放（2026-12-08）：等卖出回款后自动补报的买单
  fund_release_waiting?: boolean
  release_state?: string | null
}

export async function getLiveDeferredOrders(sessionId: number) {
  const res = await api.get<ApiResponse<{ running: boolean; items: LiveDeferredOrderItem[] }>>(
    `/live/sessions/${sessionId}/deferred-orders`)
  return res.data.data
}

/** G1：人工放行（仅 auto，需 confirm）。 */
export async function releaseLiveDeferredOrder(sessionId: number, orderId: number) {
  const res = await api.post<ApiResponse<{
    status: string
    order_id: number
    live_order_id?: number | null
    // 资金闸拒绝时给出缺口（reason=insufficient_cash）
    reason?: string
    required?: number
    available?: number
    shortfall?: number
    message?: string
  }>>(
    `/live/sessions/${sessionId}/deferred-orders/${orderId}/release`, { confirm: true })
  return res.data.data
}

/** G1：人工放弃（终态 canceled，需 confirm，可选原因）。 */
export async function abandonLiveDeferredOrder(
  sessionId: number, orderId: number, reason?: string,
) {
  const res = await api.post<ApiResponse<{ status: string; order_id: number; reason: string }>>(
    `/live/sessions/${sessionId}/deferred-orders/${orderId}/abandon`,
    { confirm: true, ...(reason ? { reason } : {}) })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 运维操作：手工持仓改账 / 差异核销 / 紧急全平（均需二次确认，后端写审计）
// ---------------------------------------------------------------------------
export interface PositionAdjustResult {
  trade_id: number
  stock_code: string
  trade_type: string
  quantity: number
  price: string
  amount: string
  cash_delta: string
  effective: string
  manual_action?: unknown
}

/** I1 持仓改账（仅停止的会话）：写合成成交，重启 recover 后生效。 */
export async function adjustLivePosition(sessionId: number, body: {
  portfolio_strategy_id: number
  strategy_id: number
  stock_code: string
  quantity_delta: number
  price: number | string
  note?: string
}) {
  const res = await api.post<ApiResponse<PositionAdjustResult>>(
    `/live/sessions/${sessionId}/manual/position-adjust`, body)
  return res.data.data
}

export interface ReconciliationDiffItem {
  id: number
  diff_type: string
  portfolio_id: number | null
  stock_code: string | null
  expected: string | null
  actual: string | null
  delta: string | null
  status: string
  resolution: string | null
  detail?: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ReconciliationDiffList {
  session_id: number
  diffs: ReconciliationDiffItem[]
  status_counts: Record<string, number>
}

/** C1 差异台账（只读）。 */
export async function getLiveReconciliationDiffs(sessionId: number, status?: string) {
  const res = await api.get<ApiResponse<ReconciliationDiffList>>(
    `/live/sessions/${sessionId}/diffs`, { params: status ? { status } : {} })
  return res.data.data
}

/** 差异核销（accept=按实际入账 / ignore=忽略 / resolve=标记已处理）。 */
export async function resolveLiveReconciliationDiff(
  sessionId: number, diffId: number,
  body: { action: 'accept' | 'ignore' | 'resolve'; resolution?: string; price?: number | string },
) {
  const res = await api.post<ApiResponse<ReconciliationDiffItem>>(
    `/live/sessions/${sessionId}/diffs/${diffId}/resolve`, body)
  return res.data.data
}

export interface EmergencyLiquidateResult {
  results: Array<Record<string, unknown> & { session_id: number }>
  reason?: string | null
  dry_run?: boolean
  clear_mode?: 'rules' | 'counter_available'
  auction?: boolean
  clear_halt_linked?: boolean
  session_ids?: number[] | null
}

export interface ClearHaltState {
  halted: boolean
  reason?: string | null
  halted_at?: string | null
  running: boolean
}

/** M2 一键全平 / 一键清仓（需 confirm=LIQUIDATE；operator 写审计）。
 *  auction=true：盘前（交易日 09:15 前）提交时把这批卖单挂为「上一交易日收盘后
 *  顺延的日线卖单」，由 09:15 盘前集合竞价放行（保护价=跌停+2 跳）；09:15 后
 *  调用退回常规即时提交。
 *  sessionIds：定向推送到勾选的在线交易引擎；服务端复核运行态与在线心跳。 */
export async function liquidateAllSessions(
  confirm: string, reason?: string, operator?: string,
  clearMode?: 'rules' | 'counter_available',
  auction?: boolean,
  sessionIds?: number[],
) {
  const res = await api.post<ApiResponse<EmergencyLiquidateResult>>(
    '/live/emergency/liquidate-all',
    { confirm, ...(reason ? { reason } : {}), ...(operator ? { operator } : {}),
      ...(clearMode ? { clear_mode: clearMode } : {}),
      ...(auction ? { auction: true } : {}),
      ...(sessionIds && sessionIds.length ? { session_ids: sessionIds } : {}) })
  return res.data.data
}

/** M2 全局应急开关状态（halt_new_positions=true 表示已暂停新开仓）。 */
export interface EmergencyState {
  halt_new_positions: boolean
  reason: string | null
  operator: string | null
  updated_at: string | null
}

export async function getEmergencyState() {
  const res = await api.get<ApiResponse<EmergencyState>>('/live/emergency')
  return res.data.data
}

/** M2 一键暂停全部：停新开仓，卖出/风控/回填照常。 */
export async function pauseAllSessions(reason?: string, operator?: string) {
  const res = await api.post<ApiResponse<EmergencyState>>(
    '/live/emergency/pause-all',
    { ...(reason ? { reason } : {}), ...(operator ? { operator } : {}) })
  return res.data.data
}

/** M2 解除全局暂停（恢复新开仓）。 */
export async function resumeAllSessions(reason?: string, operator?: string) {
  const res = await api.post<ApiResponse<EmergencyState>>(
    '/live/emergency/resume-all',
    { ...(reason ? { reason } : {}), ...(operator ? { operator } : {}) })
  return res.data.data
}

// ---------------------------------------------------------------------------
// I1/I4 人工操作（仅 execution_mode=manual 的会话开放补单/补成交；平仓与现金改账
// 对运行中会话通用）。全部写 live_manual_actions 审计。
// ---------------------------------------------------------------------------
export interface ManualActionBody {
  portfolio_strategy_id: number
  stock_code: string
  trade_type: 'BUY' | 'SELL'
  quantity: number
  price?: number | string
  strategy_id?: number
  note?: string
}

/** I1 人工补单：走与策略单完全相同的提交链（闸门/资金/T+1 全生效）。 */
export async function submitManualOrder(sessionId: number, body: ManualActionBody) {
  const res = await api.post<ApiResponse<Record<string, unknown>>>(
    `/live/sessions/${sessionId}/manual/orders`, body)
  return res.data.data
}

/** I4 手工成交录入：柜台已成交，补进虚拟账本（不走桥、不做闸门检查）。 */
export async function submitManualTrade(
  sessionId: number,
  body: ManualActionBody & { commission?: number | string },
) {
  const res = await api.post<ApiResponse<Record<string, unknown>>>(
    `/live/sessions/${sessionId}/manual/trades`, body)
  return res.data.data
}

/** I1 人工平仓：按虚拟持仓全额生成 SELL CLOSE。 */
export async function manualClosePosition(
  sessionId: number,
  body: { portfolio_strategy_id: number; stock_code: string; strategy_id?: number; price?: number | string; note?: string },
) {
  const res = await api.post<ApiResponse<Record<string, unknown>>>(
    `/live/sessions/${sessionId}/manual/close`, body)
  return res.data.data
}

export type CashFlowType = 'deposit' | 'withdraw' | 'dividend' | 'other'

/** I1 现金改账：登记外部现金流（入金/出金/分红），运行中立即生效。 */
export async function adjustLiveCash(
  sessionId: number,
  body: {
    portfolio_strategy_id: number
    flow_type: CashFlowType
    amount: number | string
    flow_date?: string
    note?: string
  },
) {
  const res = await api.post<ApiResponse<{ flow: Record<string, unknown>; manual_action: Record<string, unknown> }>>(
    `/live/sessions/${sessionId}/manual/cash-adjust`, body)
  return res.data.data
}

export interface ManualActionRow {
  id: number
  live_session_id: number
  portfolio_strategy_id: number | null
  action_type: string
  stock_code: string | null
  quantity: number | null
  price: string | null
  cash_delta: string | null
  result: string
  reason: string | null
  created_at: string | null
}

/** I1 人工操作审计（补单/平仓/改账，含被闸门拦下的尝试）。 */
export async function getManualActions(sessionId: number, limit = 100) {
  const res = await api.get<ApiResponse<{ actions: ManualActionRow[] }>>(
    `/live/sessions/${sessionId}/manual/actions`, { params: { limit } })
  return res.data.data
}

/** I3 池外外部仓处置记录（include=纳入组合池 / ignore=永久忽略告警）。 */
export interface LiveOutOfPoolAction {
  id: number
  live_session_id: number
  stock_code: string
  action: 'include' | 'ignore' | string
  portfolio_strategy_id: number | null
  note: string | null
  created_at: string | null
  updated_at: string | null
}

export async function listLiveOutOfPoolActions(sessionId: number) {
  const res = await api.get<ApiResponse<LiveOutOfPoolAction[]>>(
    `/live/sessions/${sessionId}/out-of-pool/actions`)
  return res.data.data
}

/**
 * I3 池外仓处置（写操作，落审计 + 刷新引擎内存）。
 * include 需给 portfolio_strategy_id：把代码加进该组合当前股票池（PIT 组合补成员区间）。
 */
export async function recordLiveOutOfPoolAction(
  sessionId: number,
  payload: { stock_code: string; action: 'include' | 'ignore'
    portfolio_strategy_id?: number; note?: string },
) {
  const res = await api.post<ApiResponse<LiveOutOfPoolAction>>(
    `/live/sessions/${sessionId}/out-of-pool/actions`, payload)
  return res.data.data
}

/** C5 实盘公司行为台账（手工事件 + 启发式送转识别），按生效日倒序。 */
export interface LiveCorporateActionRow {
  id: number
  live_session_id: number
  portfolio_strategy_id: number | null
  code: string
  event_type: string
  ex_date: string | null
  applied_date: string | null
  amount: string | null
  qty_delta: number | null
  note: string | null
  created_at: string | null
}

export async function getLiveCorporateActions(sessionId: number, limit = 200) {
  const res = await api.get<ApiResponse<LiveCorporateActionRow[]>>(
    `/live/sessions/${sessionId}/corporate-actions`, { params: { limit } })
  return res.data.data
}

/** 进程内引擎注册表 vs DB 会话状态（排查「DB 已 stopped 但进程仍写」）。 */
export interface LiveEngineRegistry {
  pid: number
  port: number | null
  engines: {
    session_id: number
    running: boolean
    started_at: string | null
    last_tick_at: string | null
    db_status: string | null
    mismatch: boolean
  }[]
  db_active_without_engine: { session_id: number; db_status: string }[]
}

export async function getLiveEngineRegistry() {
  const res = await api.get<ApiResponse<LiveEngineRegistry>>('/live/engine-registry')
  return res.data.data
}

// ---------------------------------------------------------------------------
// 桥连通状态 / 账户级风控线（2026-11-30 体检补齐入口）
// ---------------------------------------------------------------------------
export interface LiveBridgeStatus {
  /** true=在线 / false=离线 / null=未知（引擎未运行或尚无心跳） */
  online: boolean | null
  /** 会话状态 running/stopped/…；引擎未注册时取库内状态 */
  status: string
  engine: string | null
  /** 最近一次心跳成功时刻（+08:00） */
  last_heartbeat_at: string | null
  /** 最近一次心跳失败时刻（+08:00） */
  last_failure_at: string | null
  /** 最近一次失败原因（heartbeat_failed / 桥异常文本） */
  last_error: string | null
  /** 本轮离线起始时刻（在线时为 null） */
  offline_since: string | null
}

export async function getLiveSessionBridgeStatus(sessionId: number) {
  const res = await api.get<ApiResponse<LiveBridgeStatus>>(
    `/live/sessions/${sessionId}/bridge-status`)
  return res.data.data
}

export interface LiveAccountRisk {
  enabled: boolean
  /** 账户级最大回撤阈值（0.15 = 15%），null=未设 */
  max_drawdown: number | null
  /** 单日亏损阈值（0.05 = 5%），null=未设 */
  daily_loss_limit: number | null
  halted: boolean
  breaker_active: boolean
  daily_pause_active: boolean
  triggers: number
  manual_recovery: boolean
  peak_value: number
  prev_close_value: number | null
  last_date: string | null
  breaker_trigger_date: string | null
  running: boolean
}

export async function getLiveAccountRisk(sessionId: number) {
  const res = await api.get<ApiResponse<LiveAccountRisk>>(
    `/live/sessions/${sessionId}/account-risk`)
  return res.data.data
}

/** 配置账户级开关与阈值（运行中即时生效于后续 bar 判定）。 */
export async function updateLiveAccountRisk(
  sessionId: number,
  body: { enabled: boolean; max_drawdown?: number | null; daily_loss_limit?: number | null },
) {
  const res = await api.put<ApiResponse<LiveAccountRisk>>(
    `/live/sessions/${sessionId}/account-risk`, body)
  return res.data.data
}

/** 人工恢复账户级熔断（记原因；运行中同步内存态）。 */
export async function recoverLiveAccountRisk(sessionId: number, reason?: string) {
  const res = await api.post<ApiResponse<LiveAccountRisk>>(
    `/live/sessions/${sessionId}/account-risk/recover`,
    { ...(reason ? { reason } : {}) })
  return res.data.data
}

/** 公司行为诊断项（收盘后按「复权/原始比值跳变」推测的未登记除权事件）。 */
export interface CorporateActionDiagnostic {
  id: number
  diagnostic_type: string
  code: string
  break_date: string | null
  prev_trade_date: string | null
  implied_ratio: number | null
  implied_drop_pct: number | null
  prev_close: number | null
  implied_ex_price: number | null
  suspected_event_type: string | null
  window_start: string | null
  window_end: string | null
  source: string | null
  created_at: string | null
}

export async function getCorporateActionDiagnostics(params?: {
  page?: number; page_size?: number; diagnostic_type?: string
}) {
  const res = await api.get<ApiResponse<{
    total: number; page: number; page_size: number
    items: CorporateActionDiagnostic[]
  }>>('/corporate-actions/diagnostics', { params })
  return res.data.data
}

/** G4：盘前效果统计（只读，按日/周）。 */
export interface LivePreOpenBucket {
  bucket: string
  reported: number
  filled: number
  cancel_crossed: number
  requeued: number
  blocked: number
  deferred: number
}

export async function getLivePreOpenStats(
  sessionId: number,
  params: { start?: string; end?: string; group_by?: 'day' | 'week' } = {},
) {
  const res = await api.get<ApiResponse<{
    session_id: number
    start: string
    end: string
    group_by: string
    items: LivePreOpenBucket[]
    totals: Omit<LivePreOpenBucket, 'bucket'>
  }>>(`/live/sessions/${sessionId}/pre-open-stats`, { params })
  return res.data.data
}

/** 分钟数据按需补数（缺日 + 同日缺标签）。全部参数可选：
 *  - date：YYYY-MM-DD，默认今天（历史日整日可补，当日只补已闭合且早于当前分钟的标签）；
 *  - portfolio_ids / codes：二选一覆盖标的；都不传则按目标日解析「当天在用的会话」
 *    绑定的组合股票池（历史日优先当日会话，都没有才退回最近会话并返回 fallback）；
 *  - limit：本次最多处理多少只（默认 200）；dry_run：只返回计划不联网。 */
export interface MinuteBackfillPool {
  source: string
  date: string
  session_id?: number | null
  session_name?: string | null
  pool_size?: number
  used?: number
  /** true = 目标日没有匹配到当日会话，池退回了「最近会话」（补数范围可能不是当时那只）。 */
  fallback?: boolean
}

export interface MinuteBackfillResult {
  date: string
  source: string
  pool?: MinuteBackfillPool
  hint?: string | null
  codes: number
  days: string[]
  requests: number
  bars: number
  repaired: number
  still_missing: number
  failures: number
  throttled?: boolean
  truncated?: boolean
  cutoff?: string | null
  dry_run?: boolean
  planned_codes?: number
}

export async function backfillLiveMinute(
  payload: {
    date?: string
    portfolio_ids?: number[]
    codes?: string[]
    limit?: number
    dry_run?: boolean
  } = {},
) {
  const res = await api.post<ApiResponse<MinuteBackfillResult>>(
    '/live/minute/backfill', payload)
  return res.data.data
}

/** 成交历史。可选 start_date/end_date（YYYY-MM-DD，北京自然日闭区间）服务端预筛；
 *  不传=全量（与旧行为一致，向后兼容）。 */
export async function getLiveTrades(
  sessionId: number,
  range?: { start_date?: string; end_date?: string },
) {
  const params = range && (range.start_date || range.end_date) ? range : {}
  const res = await api.get<ApiResponse<LiveTradeItem[]>>(
    `/live/sessions/${sessionId}/trades`, { params })
  return res.data.data
}

export async function getLivePositions(sessionId: number) {
  const res = await api.get<ApiResponse<LivePositionItem[]>>(`/live/sessions/${sessionId}/positions`)
  return res.data.data
}

/** 投资平台 ↔ 交易引擎柜台持仓对照状态（3 分钟定时 + 委托前强制比对）。 */
export interface CounterPositionSyncState {
  status: 'ok' | 'unavailable' | 'offline' | 'pending'
  at: string | null
  engine: string | null
  trigger?: 'periodic' | 'pre_submit' | 'close_forced' | 'manual' | string
  reason?: string
  interval_seconds?: number
  pre_submit_precheck?: boolean
  summary?: {
    real_count?: number
    real_quantity?: number
    real_cost_known?: number
    virtual_count?: number
    virtual_quantity?: number
    diff_count?: number
    diffs?: Array<{ code: string; real: number; virtual: number }>
  }
  positions?: Array<{ code: string; volume: number; available: number; cost: number | null; market_value: number | null }>
}

export async function getCounterPositionSync(sessionId: number) {
  const res = await api.get<ApiResponse<CounterPositionSyncState>>(
    `/live/sessions/${sessionId}/counter-position-sync`)
  return res.data.data
}

export async function forceCounterPositionSync(sessionId: number) {
  const res = await api.post<ApiResponse<{ ok: boolean; reason?: string; state?: CounterPositionSyncState }>>(
    `/live/sessions/${sessionId}/counter-position-sync`)
  return res.data.data
}

// 决策闸门事件（调参可观测性）：聚合统计 + 逐事件，对齐 live.session_decisions
export async function getLiveDecisions(
  sessionId: number, ackStatus?: 'open' | 'acked' | 'archived',
) {
  const res = await api.get<ApiResponse<DecisionData>>(
    `/live/sessions/${sessionId}/decisions`,
    { params: ackStatus ? { ack_status: ackStatus } : undefined },
  )
  return res.data.data
}

/** 日线风控两段式裁定行（15:05 预判 / 16:00 终审）执行结果。 */
export interface DailyRiskJudgementItem {
  id: number
  trade_date: string
  stock_code: string
  strategy_id: number
  phase: 'preliminary' | 'final'
  /** preliminary（15:05 预判触发）/ final（16:00 终审触发）/ not_triggered（未触发） */
  state: 'preliminary' | 'final' | 'not_triggered'
  triggered: boolean
  condition: '' | 'stop_loss' | 'take_profit' | 'trailing_stop' | 'time_stop'
  condition_cn: string
  close_price: number | null
  avg_cost: number | null
  highest_price: number | null
  /** 阈值：价格类条件为比率，time_stop 为最长持有交易日。 */
  threshold: number | null
  /** 已持有交易日（仅 time_stop 有值，取自 gate=time_stop 决策事件）。 */
  held_days: number | null
  trigger_pct: number | null
  /** filled/partial/submitted/deferred（顺延）/canceled（被撤）/rejected（被拒）/
   *  scope_skip（未授权代卖·仅记录）/no_order/not_triggered/preliminary */
  execution: 'filled' | 'partial' | 'submitted' | 'deferred' | 'canceled'
    | 'rejected' | 'scope_skip' | 'no_order' | 'not_triggered' | 'preliminary'
  unauthorized: boolean
  skip_reason: string | null
  order: {
    id: number
    status: string
    status_note: string | null
    error_message: string | null
    quantity: number
    filled_quantity: number
    price: number | null
    filled_price: number | null
  } | null
}

export interface DailyRiskJudgementData {
  start: string
  end: string
  items: DailyRiskJudgementItem[]
  warnings: Array<Pick<DailyRiskJudgementItem,
    'trade_date' | 'stock_code' | 'condition' | 'condition_cn' | 'close_price'
    | 'avg_cost' | 'highest_price' | 'threshold' | 'held_days' | 'trigger_pct'>
    & { reason: string | null }>
  summary: { triggered: number; unauthorized: number; ordered: number }
}

/** 日线风控判定只读视图（未授权代卖的「只记录」行在此显性化）。
 *  - 传 ``days``：最近 N 个自然日；
 *  - 传 ``start``/``end``（YYYY-MM-DD）：按日期翻历史（单日翻页时两者相同）。 */
export async function getDailyRiskJudgements(
  sessionId: number, params: { days?: number; start?: string; end?: string } = {},
) {
  const res = await api.get<ApiResponse<DailyRiskJudgementData>>(
    `/live/sessions/${sessionId}/daily-risk-judgements`, { params })
  return res.data.data
}

/** 确认/关闭单条决策事件（幂等，可附处理备注与操作者，后端写审计）。 */
export async function ackLiveDecision(
  sessionId: number, eventId: number, note?: string, operator?: string,
) {
  const payload: { note?: string; operator?: string } = {}
  if (note) payload.note = note
  if (operator) payload.operator = operator
  const res = await api.post<ApiResponse<DecisionEventItem>>(
    `/live/sessions/${sessionId}/decisions/${eventId}/ack`,
    payload,
  )
  return res.data.data
}

/** 批量确认筛选条件：必须至少提供一项（后端拒绝「全选所有」）。 */
export interface DecisionBatchFilters {
  gate?: string
  layer?: string
  action?: string
  keyword?: string
  start?: string  // YYYY-MM-DD
  end?: string    // YYYY-MM-DD
}

export interface DecisionBatchPreview {
  matched: number
  high_risk_excluded: number
  by_gate: Record<string, number>
  high_risk_gates: { gate: string; reason: string }[]
}

export interface DecisionBatchAckResult {
  acked: number
  batch_id: string | null
  matched: number
  high_risk_excluded: number
  note: string
  operator: string
}

/** 批量确认预览：返回「将确认 N 条」与高危排除数（高危只能逐条确认）。 */
export async function previewLiveDecisionBatch(
  sessionId: number, filters: DecisionBatchFilters,
) {
  const res = await api.get<ApiResponse<DecisionBatchPreview>>(
    `/live/sessions/${sessionId}/decisions/batch-ack/preview`,
    { params: filters },
  )
  return res.data.data
}

/** 批量确认（高危门类自动排除）；expected_count 不一致时后端返回 409。 */
export async function batchAckLiveDecisions(
  sessionId: number,
  payload: DecisionBatchFilters & {
    note: string; operator?: string; expected_count?: number
  },
) {
  const res = await api.post<ApiResponse<DecisionBatchAckResult>>(
    `/live/sessions/${sessionId}/decisions/batch-ack`,
    payload,
  )
  return res.data.data
}

export interface DecisionAckLogItem {
  id: number
  batch_id: string | null
  live_session_id: number
  event_id: number | null
  action: 'ack' | 'archive' | string
  from_status: string | null
  to_status: string | null
  operator: string | null
  reason: string | null
  filters_json: string | null
  affected_count: number | null
  created_at: string | null
}

/** 处理审计回看：单条确认/批量确认/过期归档（只读）。 */
export async function getLiveDecisionAckLogs(
  sessionId: number, opts?: { limit?: number; eventId?: number },
) {
  const params: Record<string, number> = {}
  if (opts?.limit) params.limit = opts.limit
  if (opts?.eventId) params.event_id = opts.eventId
  const res = await api.get<ApiResponse<{ items: DecisionAckLogItem[]; total: number }>>(
    `/live/sessions/${sessionId}/decisions/ack-logs`, { params },
  )
  return res.data.data
}

/** L4：关键事件检索（跨会话只读，按 created_at 倒序，limit 上限 1000）。 */
export async function searchDecisionEvents(filters: DecisionEventSearchFilters = {}) {
  const res = await api.get<ApiResponse<DecisionEventSearchResult>>(
    '/live/decision-events', { params: filters })
  return res.data.data
}

// ---- 预警信号（alert 模式）：live.session_signals ----
// 字段对齐 live_service.serialize_signal；
// alert_status: sent|failed|skipped|blocked_window（TQ 收盘保护窗暂缓，15:10 后自动补推）
export interface LiveSignalItem {
  id: number
  portfolio_id: number
  strategy_id: number
  stock_code: string
  period: string
  bar_time: string | null
  formula_name: string
  signal_name: string
  signal_type: string  // OPEN|ADD|REDUCE|CLOSE|RISK_*
  trigger_value: number
  price: string | null
  execution_mode: string
  status: string  // new|alerted|failed|blocked_window
  // 状态说明（非错误）：保护窗暂缓（含旧版 failed+保护窗文案的行），前端灰/橙显示
  status_note?: { code: string; text: string; date?: string | null } | null
  // 原始库内状态（旧版 failed+保护窗文案的行对外 status 已按语义归还为 blocked_window）
  raw_status?: string | null
  raw_alert_status?: string | null
  alert_status: string | null  // sent|failed|skipped|blocked_window
  alert_error: string | null
  tdx_run_id: string | null
  created_at: string | null
  alerted_at: string | null
}

export interface LiveSignalData {
  items: LiveSignalItem[]
  total: number
}

export interface LiveSignalFilters {
  strategy_id?: number
  stock_code?: string
  signal_type?: string
  execution_mode?: string
  alert_status?: string
  start?: string  // ISO 时间
  end?: string    // ISO 时间
  limit?: number
  offset?: number
}

export async function getLiveSignals(sessionId: number, filters: LiveSignalFilters = {}) {
  const res = await api.get<ApiResponse<LiveSignalData>>(
    `/live/sessions/${sessionId}/signals`,
    { params: filters },
  )
  return res.data.data
}

// ---- #27: 实盘会话 CRUD/启停（LiveSessions.vue 曾原生 axios 直连）----
// 列表对齐 live.py list_sessions serializer；启停/create 返回 {id, status}

export interface LiveSessionItem {
  id: number
  name: string
  mode: string  // simulation|live
  engine?: LiveEngineKey  // 交易引擎（旧数据缺省视作 iquant）
  execution_mode?: LiveExecutionMode  // 执行模式（旧数据缺省视作 auto）
  status: string  // stopped|running|stopping（stopping=引擎真正退出中，仍占用引擎/账户）
  // 随系统一起启动（默认 false=保持现状，需用户到实盘栏目手动启动）。
  // 勾选后后端启动时自动串行拉起该会话（只影响启动时机，不改交易语义）。
  autostart?: boolean
  engine_running?: boolean  // 该会话引擎是否真的在注册表中运行（status=running 但 false=重启后未启动）
  // 账户身份键（launch 成功后由后端解析写入）：qmt:<account>:<type> / gm:<id> /
  // tdx:<account> / ths:<account> / engine:<engine>（取不到账号时降级）
  account_key?: string | null
  // 账户键来源：bridge_ping|config|engine_fallback；engine_fallback 表示仅同引擎互斥
  account_key_source?: string | null
  // 占用起始时间（直接取 started_at，供引擎下拉置灰/多账户横幅展示）
  occupied_since?: string | null
  // 通道在线态（会话详情接口返回；列表接口通常不返回 → undefined=未知）
  bridge_online?: boolean | null
  live_capital?: number | null  // 实盘资金基准（元）；null=以真实通道总资产为基准（只缩不放）
  // 资金基准来源与生效值（2026-12-01）：未设置 live_capital 时回落各组合
  // initial_capital——fallback=true 时页面红字提示，且引擎每日落一条决策事件。
  capital_baseline?: LiveCapitalBaseline | null
  started_at: string | null
  stopped_at: string | null
  portfolio_ids: number[]
  // 理论 vs 实盘面板绑定的回测记录（null=未显式绑定，面板按组合自动关联）
  backtest_record_id?: number | null
  portfolios?: { portfolio_id: number; status: string }[]  // 组合级状态(active|circuit_broken)
  reconcile_mismatches?: ReconcileMismatch[]  // 最近一次虚拟持仓 vs 桥实际对账差异（未运行 []）
  advance_close_enabled?: boolean  // 14:50 提前收盘价（B 可选增强，仅 1d）是否开启
  advance_close_time?: string      // 提前收盘价轮次时点（默认 14:51，实际不早于 14:52）
  advance_close_done_date?: string | null  // 提前收盘价轮次已执行日期（幂等标记）
  // P1-4：提前轮今日闭环（只读聚合；disabled 时后端仍返回启用标记与零计数）
  advance_close_today?: {
    date: string
    enabled: boolean
    time: string
    done: boolean       // 今日是否已执行提前轮
    judged: number      // 14:50 判定留档（逐 code）
    ordered: number     // 真实产生的提前轮委托
    filled: number      // 其中已成交
    canceled: number    // 其中当日被撤（残量未成交）
    skipped: number     // 跳过留档（执行价双缺/日线陈旧/硬截止）
    reversed: number    // 收盘复核翻转
    supplemented: number // 15:05 按收盘价补跑
  } | null
  // 错周期风控三态（原始值）：null=未显式设置（生效＝关闭，纯用户控制）/ true=强制开启 / false=强制关闭
  intraday_mismatched_risk_enabled?: boolean | null
  // 逐 1m 风控生效值与来源（explicit=用户显式设置 / unset=未设置→关闭）
  intraday_mismatched_risk_effective?: boolean
  intraday_mismatched_risk_source?: 'explicit' | 'unset'
  minute_strategy_periods?: string[]
  // A1 资金池（列表/详情回显）
  capital_pool_mode?: 'off' | 'equal' | 'risk_budget' | 'priority'
  capital_pool_rebalance_enabled?: boolean
  // G1 资金强制 kill switch（默认关；需绑定已批准拼盘，运行中即时生效）
  capital_enforce_enabled?: boolean
  // 外部信号文件注入：null/空 = 走 TQ 公式计算
  signal_file_path?: string | null
  // B2 主备通道（后续批次使用；旧数据缺省）
  backup_engine?: LiveEngineKey | null
  failover_enabled?: boolean
  // H2 待补发拆单剩余笔数（>0 显示「补发拆单剩余」入口）
  split_remainder_count?: number
  // E1 执行前重判门控（默认关）：顺延次日单/盘前竞价单提交前再判一次
  gate_recheck_on_execute?: boolean
  // G2 盘前参数会话级覆盖（原始三态，null=跟随全局）
  pre_open_auction_enabled?: boolean | null
  pre_open_auction_end_time?: string | null
  pre_open_auction_price_bias_pct?: number | null
  // 生效值（含来源 source=session|global 与被覆盖字段清单）
  pre_open_auction_effective?: {
    enabled: boolean
    end_time: string
    price_bias_pct: number | null   // null=不设上限（涨跌停内收 1 跳）
    source: 'session' | 'global'
    overrides: string[]
  }
  // 存量/外部持仓是否纳入风控（代卖）会话级开关：
  //   platform_only=关闭（默认，存量/外部仓不代卖）/ full=开启（按整仓卖）
  // sell_scope_source=session 表示本会话显式设置；global 表示未设置、跟随全局默认
  sell_scope?: 'full' | 'platform_only'
  sell_scope_source?: 'session' | 'global'
  sell_scope_global?: 'full' | 'platform_only'
  // F1 拼盘/运行组绑定：与 backtest_record_id 三选一（至多一个非空）
  backtest_run_group_id?: number | null
  pairing_plan_id?: number | null
  // F2 只读继承报告（未绑定 enabled=false；不参与交易）
  capital_inheritance?: CapitalInheritanceReport | null
  // 会话级退出模式（与回测四模式同口径；NULL/缺省 = live，存量会话逐字不变）
  exit_mode?: LiveExitMode | null
  time_stop_bars?: number | null
  exit_mode_effective?: LiveExitMode
  time_stop_bars_effective?: number | null
  exit_mode_source?: 'session' | 'default'
  /** 配置不完整（2026-12-24）：signal/hybrid 缺 time_stop_bars，启动会被拒绝。
   * 列表据此打标；编辑保存时必须补齐（后端不自动回填）。 */
  exit_mode_incomplete?: boolean
  /** XB-3：外部信号绑定摘要（仅配置了来源=外部文件的公式时返回） */
  external_signal?: {
    source: 'external_file'
    enabled: boolean
    signal_file_path?: string | null
    bindings: ExternalSignalBinding[]
    has_backtest_baseline: boolean
    note: string
  }
}

/** 资金基准来源与生效值（2026-12-01）。
 *
 * source=live_capital（填写值）/ initial_capital（未设置 → 回落组合初始资金）。
 * 回落时 fallback=true：页面红字提示「资金基准未设置」，引擎每日落一条决策事件。
 */
export interface LiveCapitalBaseline {
  source: 'live_capital' | 'initial_capital'
  fallback: boolean
  filled_value: number | null
  effective_value: number | null   // 会话级生效基准（回落时为 null）
  effective_total: number          // 实际生效资金合计（回落=各组合 initial_capital 之和）
  baseline_mode: string | null
  baseline_set_at: string | null
  baseline_version: number
  portfolios: { portfolio_id: number; initial_capital: number; effective_capital: number }[]
  counter_total_asset: number | null     // 柜台总资产（建议基准口径）
  counter_available_cash: number | null  // 可用现金（仅参考，不作基准）
  counter_captured_at: string | null
  counter_source: string | null
  suggested_value: number | null
  hint: string
  deferred_order_count: number
  deferred_recalc_notice: string
}

// F2 实盘继承矩阵（计划 → 会话；只读）
export interface CapitalInheritanceItem {
  side: string
  field: string
  mode: 'inherit' | 'confirm' | 'haircut'
  plan: unknown
  live: unknown
  status: 'match' | 'drift' | 'missing' | 'confirm'
}

export interface CapitalInheritanceReport {
  enabled: boolean
  found?: boolean
  reason?: string
  version?: string
  source?: 'pairing_plan' | 'backtest_run_group'
  plan_id?: number | null
  plan_status?: string | null
  run_group_id?: number | null
  pairing_version?: string | null
  matrix?: { key: string; mode: string; note: string }[]
  items?: CapitalInheritanceItem[]
  drift_fields?: string[]
  drift_count?: number
  haircut?: {
    version: string
    composite: number
    factors: {
      key: string
      factor: number
      default: number
      overridden: boolean
      reason: string
    }[]
    warnings: { code: string; key?: string }[]
  }
  warnings?: { code: string; message?: string; side?: string; field?: string }[]
}

// H2 拆单剩余量（停会话时未提交的子单快照）
export interface LiveSplitRemainderItem {
  id: number
  portfolio_strategy_id: number | null
  strategy_id: number | null
  stock_code: string
  trade_type: string
  quantity: number
  price: number | null
  signal_type: string
  period: string
  signal_name: string
  created_at: string | null
}

export interface LiveSplitRemainderList {
  items: LiveSplitRemainderItem[]
  count: number
}

// E2 每日市场门控快照（每组合每日一条；direction 1/0/-1）
export interface LiveGateSnapshotItem {
  id: number
  snap_date: string | null
  portfolio_id: number
  benchmark_index: string | null
  gate_engine: string | null
  direction: number | null
  strength: number | null
  as_of: string | null
}

// I-7（audit）：对账差异摘要（LiveEngine._reconcile_positions 产出）
export interface ReconcileMismatch {
  code: string
  virtual: number
  real: number
  diff: number
  // 本次差异的计算时点（ISO）；旧数据/旧接口可能缺省
  computed_at?: string
}

// 实盘交易引擎：iquant(QMT 通道) / tdx(通达信TQ) / ths(同花顺UI自动化)
export type LiveEngineKey = 'iquant' | 'tdx' | 'ths' | 'goldminer'

// 执行模式：alert(半自动预警,仅 TQ 行情+send_warn,不下单) / auto(全自动,走所选引擎下单)
// / manual(人工审批) / shadow(影子：真实行情+心跳,委托本地模拟成交,不触真实柜台)
export type LiveExecutionMode = 'alert' | 'auto' | 'manual' | 'shadow'

// 退出模式（与回测一致，仅改个股退出风控开关；不改仓位/名额/组合熔断）：
// live=止损+止盈+移动止损 / signal=仅最长持有 / trailing=仅移动止损 / hybrid=三者+最长持有
export type LiveExitMode = 'live' | 'signal' | 'trailing' | 'hybrid'

export interface LiveSessionCreate {
  name: string
  mode: string
  engine?: LiveEngineKey
  execution_mode?: LiveExecutionMode
  portfolio_ids: number[]
  live_capital?: number | null  // 实盘资金基准（元）；空=null=以真实通道总资产为基准（只缩不放）
  // 基准口径（文档 §7/§6）：total_asset=以真实总资产为基准 / manual=显式填写 / initial_capital=旧行为
  baseline_mode?: 'total_asset' | 'manual' | 'initial_capital'
  baseline_value?: number | null
  signal_file_path?: string | null  // 外部信号文件路径；空=null=走 TQ 公式计算
  advance_close_enabled?: boolean  // B 可选增强，仅 1d：14:50 定信号、14:52 bar 开盘价报单、当日尾盘成交；默认 false（1d/1w/1mon 均 15:05 收盘落定后算、次日执行）
  advance_close_time?: string      // 执行时点 HH:MM；默认 14:51，限定 14:51–14:59，实际轮次不早于 14:52
  // 错周期风控三态：null=跟随全局（tq_trade.intraday_mismatched_risk_enabled，默认 False=对齐回测）/
  // true=强制开启（任意 bar 都跑风控，旧行为）/ false=强制关闭
  intraday_mismatched_risk_enabled?: boolean | null
  // E1 执行前重判门控（默认关）
  gate_recheck_on_execute?: boolean
  // G2 盘前参数会话级覆盖：null=跟随全局；显式值=本会话覆盖
  pre_open_auction_enabled?: boolean | null
  pre_open_auction_end_time?: string | null
  pre_open_auction_price_bias_pct?: number | null
  // F1 拼盘/运行组绑定（三选一；空=不绑定）
  backtest_run_group_id?: number | null
  pairing_plan_id?: number | null
  // 会话级退出模式（NULL/空 = 默认 live）；time_stop_bars 仅 hybrid/signal 生效
  exit_mode?: LiveExitMode | null
  time_stop_bars?: number | null
}

/** 真实总资产预览（GET /live/account-preview）：只读；通道未就绪时后端 503。 */
export interface LiveAccountPreview {
  total_asset: number | null
  available: number | null
  captured_at: string | null
}

export async function getLiveSession(sessionId: number) {
  const res = await api.get<ApiResponse<Record<string, any>>>(`/live/sessions/${sessionId}`)
  return res.data.data
}

// ---- 14:50 提前轮「影子对照」只读聚合（GET /live/sessions/{id}/advance-close-shadow）----
// 纯记录：回测没有 14:50 等价物，本表是提前轮唯一的验证途径（开关
// live.advance_close_shadow_record，默认 true；关闭/空表 → days 为空 → 隐藏该块）。
export interface AdvanceCloseShadowDist {
  n: number                 // 参与统计的标的数
  p50: number | null        // 中位数（元/股）
  p90: number | null        // P90（元/股）
  max: number | null        // 最大值（元/股）
}

export interface AdvanceCloseShadowDay {
  date: string              // 交易日 YYYY-MM-DD
  judged: number            // 当日判定留档数（每标的一行）
  reversed: number          // 收盘复核翻转数
  reversed_known: number    // 复核结果已知的行数（翻转率分母；None 结果不计入）
  reversal_rate: number | null
  exec_missing: number      // 执行价缺失（两处开盘价都取不到 → 当日不下单）
  next_open_pending: number // 次日开盘价待回填（次一交易日 15:05 后补齐）
  judge_vs_close: AdvanceCloseShadowDist          // |判定价−收盘价|（绝对值）
  exec_vs_next_open: AdvanceCloseShadowDist       // 按方向折算的不利偏差（正=比回测差）
  opportunity_cost: {
    n: number
    per_share_total: number | null   // Σ不利偏差（元/股，不乘手数）
    amount_total: number | null      // Σ(不利偏差×实际成交股数)，元
  }
}

export interface AdvanceCloseShadowReport {
  enabled: boolean
  days: AdvanceCloseShadowDay[]     // 按日倒序（最近在前）
  today: AdvanceCloseShadowDay | null
  caliber: string                   // 指标口径说明（后端同源文案）
}

export async function getLiveAdvanceCloseShadow(sessionId: number, days = 20) {
  const res = await api.get<ApiResponse<AdvanceCloseShadowReport>>(
    `/live/sessions/${sessionId}/advance-close-shadow`,
    { params: { days } },
  )
  return res.data.data
}

/** F2 数据体检 + 非盘中自动补齐（GET /live/sessions/{id}/data-health，只读）。 */
export async function getLiveDataHealth(sessionId: number, autoFill = true) {
  const res = await api.get<ApiResponse<Record<string, any>>>(
    `/live/sessions/${sessionId}/data-health`,
    { params: { auto_fill: autoFill } },
  )
  return res.data.data
}

// ---- 外部信号单（通达信条件预警 / 手动粘贴）：看板 + 预览 + 导入 ----
export interface ExternalSignalSizing {
  strategy_id: number
  portfolio_id: number
  period: string
  in_pool: boolean
  holding: boolean
  max_positions: number | null
  positions_used: number
  strategy_fund: number
  buy_quantity: number
  buy_amount: number
  sell_quantity: number
  sell_amount: number
  note: string
}

export interface ExternalSignalOrder {
  id: number
  trade_type: string
  quantity: number
  filled_quantity: number
  filled_price: number | null
  status: string
  price: number | null
  error_message: string | null
}

export interface ExternalSignalRow {
  id: number
  slot_id: number | null
  source: string
  raw_line: string | null
  code: string
  name: string | null
  formula_name: string
  period: string | null
  signal_time: string | null
  price: number | null
  direction: string
  status: string
  reason: string | null
  order_ids: number[]
  orders: ExternalSignalOrder[]
  sizing: ExternalSignalSizing[]
}

export interface ExternalSignalSlot {
  id: number
  code: string
  trade_date: string
  direction: string
  formula_name: string
  period: string
  first_time: string | null
  last_time: string | null
  trigger_count: number
  latest_price: number | null
  status: string
  status_reason: string | null
  injected_at: string | null
  injected_price: number | null
  superseded_count: number
  drift_alerted: boolean
  verify_status: string | null
  verify_reason: string | null
  verify_at: string | null
}

export interface ExternalSignalBoard {
  status: Record<string, any>
  risk_notice: string
  date: string
  slots: ExternalSignalSlot[]
  rows: ExternalSignalRow[]
  summary: Record<string, number>
  /** P1-5：今日被丢弃的预警行计数（stale=lookback 新鲜度窗口挡掉 / not_read=不可解析）。 */
  dropped_today?: { stale: number; not_read: number; total: number }
  /** XB-3：外部信号绑定清单（来源=外部文件的公式 × 专用子策略；无绑定为 []） */
  bindings?: ExternalSignalBinding[]
  limit: number
}

/** XB：一条外部信号绑定（公式名 / 来源=外部文件 / 方向 / 周期 + 策略级风控）。 */
export interface ExternalSignalBinding {
  strategy_id: number
  strategy_name: string
  portfolio_id: number | null
  formula_name: string
  source: 'external_file'
  direction: 'buy'
  period: string
  label: string
  risk: {
    stop_loss_ratio: number | null
    take_profit_ratio: number | null
    trailing_stop_ratio: number | null
  }
}

/** 外部信号单看板（只读）：来源状态 + 今日信号槽 + 逐行记录与拒绝原因。 */
export async function getExternalSignals(sessionId: number, limit = 200) {
  const res = await api.get<ApiResponse<ExternalSignalBoard>>(
    `/live/sessions/${sessionId}/external-signals`, { params: { limit } })
  return res.data.data
}

export interface ExternalSignalPreviewRow {
  line_no: number
  raw: string
  status: string
  reason: string
  code: string | null
  name: string | null
  signal_time: string | null
  price: number | null
  formula_name: string | null
  sizing: ExternalSignalSizing[]
}

export interface ExternalSignalPreview {
  date: string
  source: string
  formula_names: string[]
  /** XB-2：有绑定时以绑定为准（未命中 = unbound_formula，带可用绑定清单） */
  bindings?: ExternalSignalBinding[]
  status: string
  risk_notice: string
  rows: ExternalSignalPreviewRow[]
  summary: { total: number; ok: number; rejected: number }
}

/** 只读解析预览：逐行给「会不会导入/为什么拒绝」+ 预计股数/资金/名额。 */
export async function previewExternalSignals(
  sessionId: number, content?: string,
) {
  const res = await api.post<ApiResponse<ExternalSignalPreview>>(
    `/live/sessions/${sessionId}/external-signals/preview`,
    content != null ? { content } : {},
  )
  return res.data.data
}

/** 手动导入：运行中 + 已启用外部信号 + 可导入时段；逐行走同一注入链。 */
export async function importExternalSignals(
  sessionId: number, content?: string,
) {
  const res = await api.post<ApiResponse<{
    imported: Array<Record<string, any>>
    parsed: ExternalSignalPreviewRow[]
    risk_notice: string
    summary: { total: number; ok: number; rejected: number }
  }>>(
    `/live/sessions/${sessionId}/external-signals/import`,
    content != null ? { content } : {},
  )
  return res.data.data
}

// ---- 独立批量报单：自动取价 + 按计划使用资金自动算股数 ----
export interface BatchOrderPreview {
  content: string
  formula_name: string
  planned_capital: number | null
  price_source: string
  price_failed: string[]
  budget_skipped: string[]
  generated_at: string
  generated_epoch: number
  expires_at: string
  freshness_seconds: number
  signature: string
  bindings: Array<Record<string, any>>
  status: 'running' | 'stopped'
  risk_notice: string
  rows: ExternalSignalPreviewRow[]
  summary: {
    total: number
    ok: number
    rejected: number
    code_count: number
    priced: number
    estimated_amount: number
    max_single_amount: number
  }
}

export async function getBatchOrderBudget(sessionId: number) {
  const res = await api.get<ApiResponse<{
    session_id: number
    planned_capital: number | null
  }>>(`/live/sessions/${sessionId}/batch-order/budget`)
  return res.data.data
}

export async function setBatchOrderBudget(
  sessionId: number, plannedCapital: number | null,
) {
  const res = await api.put<ApiResponse<{
    session_id: number
    planned_capital: number | null
  }>>(`/live/sessions/${sessionId}/batch-order/budget`,
    { planned_capital: plannedCapital })
  return res.data.data
}

/** 代码清单 → 自动生成当日 7 列信号并复用策略自动算量预览（不落盘、不覆盖源本）。 */
export async function previewBatchOrder(
  sessionId: number, codes: string, formulaName?: string,
) {
  const res = await api.post<ApiResponse<BatchOrderPreview>>(
    `/live/sessions/${sessionId}/batch-order/preview`,
    { codes, ...(formulaName ? { formula_name: formulaName } : {}) },
  )
  return res.data.data
}

/** G2 提交前重算：按提交瞬间现价/预算重新算量后导入，避免过期预览直报。 */
export async function submitBatchOrder(
  sessionId: number, body: {
    codes: string
    formula_name?: string
    previous_prices?: Record<string, number>
  },
) {
  const res = await api.post<ApiResponse<{
    preview: BatchOrderPreview
    import: Record<string, any>
    recalculated: boolean
    price_changes: Array<{ code: string; old_price: number; new_price: number; change_pct: number }>
  }>>(`/live/sessions/${sessionId}/batch-order/submit`, body)
  return res.data.data
}

/** G1 一键清仓联动停买状态查询 / 解除。 */
export async function getClearHalt(sessionId: number) {
  const res = await api.get<ApiResponse<ClearHaltState>>(
    `/live/sessions/${sessionId}/clear-halt`)
  return res.data.data
}

export async function resumeClearHalt(sessionId: number, reason?: string) {
  const res = await api.post<ApiResponse<ClearHaltState>>(
    `/live/sessions/${sessionId}/clear-halt/resume`, { reason })
  return res.data.data
}

/** 下载与 batch_signal.txt 完全同格式的 GBK / CRLF / 7 列 + 行尾 TAB 样本。 */
export async function downloadBatchOrderSample(
  sessionId: number, content: string,
): Promise<string> {
  const res = await fetch(`/api/live/sessions/${sessionId}/batch-order/export`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
  })
  const ct = res.headers.get('content-type') || ''
  if (!res.ok || !ct.includes('text/plain')) {
    let msg = `导出失败（HTTP ${res.status}）`
    try {
      const j = await res.json()
      msg = j?.message || msg
    } catch { /* 保留默认文案 */ }
    throw new Error(msg)
  }
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  const cd = res.headers.get('content-disposition') || ''
  const fname = /filename="?([^"]+)"?/i.exec(cd)?.[1]
    || `batch_signal_${new Date().toISOString().slice(0, 10).replace(/-/g, '')}.txt`
  a.href = url
  a.download = fname
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
  return a.download
}

export async function getLiveSessions() {
  const res = await api.get<ApiResponse<LiveSessionItem[]>>('/live/sessions')
  return res.data.data
}

// ---- 存量/外部仓是否纳入风控（代卖）：会话级开关 ----
export interface SellScopePositionDiff {
  stock_code: string
  counter_qty: number
  virtual_qty: number
}

export interface SellScopeGate {
  passed: boolean
  source: string
  reasons: string[]
  snapshot_at?: string | null
  cash?: Record<string, string | null>
  equity?: Record<string, string | null>
  position_diffs?: SellScopePositionDiff[]
}

export interface SellScopeSwitchResult {
  session_id: number
  old: 'full' | 'platform_only'
  new: 'full' | 'platform_only'
  changed: boolean
  running: boolean
  effective_at: 'now' | 'next_start'
  message: string
  gate: SellScopeGate | null
}

/**
 * 切换会话级卖出范围（存量/外部仓是否代卖）。
 *
 * - 切到 full 会先在后端做全量对账，账不齐返回 409（错误 message 里带差异明细）；
 * - 运行中立即生效（下一轮 tick），不重启会话；已提交未成交委托不撤销。
 */
export async function setLiveSessionSellScope(
  sessionId: number,
  scope: 'full' | 'platform_only',
  reason = '',
) {
  const res = await api.post<ApiResponse<SellScopeSwitchResult>>(
    `/live/sessions/${sessionId}/sell-scope`,
    { scope, reason, confirm: scope === 'full' },
  )
  return res.data.data
}

// ---- 按标的授权代卖（platform_only 下的逐票放行；默认无记录 = 不代卖）----
export interface LivePositionScopeItem {
  code: string
  enabled: boolean
  updated_at: string | null
  updated_by: string | null
}

export interface LivePositionScopeList {
  session_id: number
  enabled_codes: string[]
  items: LivePositionScopeItem[]
}

export interface LivePositionScopeChangeResult {
  session_id: number
  code: string
  enabled: boolean
  changed: boolean
  updated_by: string
  effective_at: string
  message: string
}

/** 该会话的代卖授权清单（含已收回行，enabled 区分）。 */
export async function getLivePositionScopes(sessionId: number) {
  const res = await api.get<ApiResponse<LivePositionScopeList>>(
    `/live-position-scope/${sessionId}`)
  return res.data.data
}

/** 放开/收回单个标的的代卖授权（下一轮 tick 生效；后端写审计事件）。 */
export async function setLivePositionScope(
  sessionId: number, code: string, enabled: boolean,
) {
  const res = await api.put<ApiResponse<LivePositionScopeChangeResult>>(
    `/live-position-scope/${sessionId}/${encodeURIComponent(code)}`,
    { enabled })
  return res.data.data
}

/** H2 参数漂移（绑定回测记录时）：当前组合参数 vs params_snapshot 的差异。 */
export interface ParamsDriftField {
  field: string
  snapshot: string | null
  current: string | null
}

export interface ParamsDrift {
  backtest_record_id: number | null
  portfolio_strategy_id?: number
  checked: boolean
  drifted: boolean
  fields: ParamsDriftField[]
  block_enabled: boolean
  reason?: string | null
}

export async function getLiveParamsDrift(sessionId: number) {
  const res = await api.get<ApiResponse<ParamsDrift>>(`/live/sessions/${sessionId}/params-drift`)
  return res.data.data
}

// ---- N2/K7 理论 vs 实际对照 ----
export interface TheoryVsLiveCurvePoint {
  date: string
  total_value: number | null
  index_value: number | null
}

export interface TheoryVsLiveSide {
  curve: TheoryVsLiveCurvePoint[]
  metrics: Record<string, number | null>
}

export interface TheoryVsLiveSlippagePair {
  stock_code: string
  date: string
  trade_type: string
  theory_price: number
  live_price: number
  deviation_bps: number
}

export interface PairingMemberCompare {
  strategy_id: number
  strategy_name: string | null
  role: 'lender' | 'borrower' | null
  portfolio_strategy_id: number | null
  theory: {
    record_id: number | null
    record_name: string | null
    status: 'ok' | 'empty' | 'insufficient' | 'record_missing'
    curve: TheoryVsLiveCurvePoint[]
    metrics: Record<string, number | null>
  }
  live: {
    status: 'ok' | 'missing' | 'insufficient'
    curve: TheoryVsLiveCurvePoint[]
    metrics: Record<string, number | null>
  }
  deviation: null | {
    common_days: number
    window_start: string
    window_end: string
    return_gap: number | null
    max_drawdown_gap: number | null
  }
  warnings: { code: string; message?: string }[]
}

// F4 拼盘会话按成员对比
export interface PairingTheoryVsLive {
  bound: boolean
  found: boolean
  source: 'pairing_plan' | 'backtest_run_group'
  plan_id: number | null
  plan_name?: string | null
  plan_status?: string | null
  run_group_id?: number | null
  members: PairingMemberCompare[]
  theory_series_status: string
  warnings: { code: string; message?: string }[]
}

export interface TheoryVsLiveResult {
  bound: boolean
  backtest_record_id: number | null
  backtest_name: string | null
  // manual=会话显式绑定；auto=按会话组合自动关联最近一次已完成回测；
  // F4 起拼盘会话为 pairing_plan / backtest_run_group
  binding_source: 'manual' | 'auto' | 'pairing_plan' | 'backtest_run_group' | null
  binding_note: string | null
  live_series_status: 'missing' | 'ok'
  theory_series_status: 'no_binding' | 'record_missing' | 'empty' | 'insufficient' | 'ok'
  window: { start: string | null; end: string | null }
  theory: TheoryVsLiveSide
  live: TheoryVsLiveSide
  deviation: null | {
    return_gap: number | null
    max_drawdown_gap: number | null
    trades_gap: number
    slippage: {
      matched_pairs: number
      weighted_deviation_bps: number | null
      details: TheoryVsLiveSlippagePair[]
    }
  }
  warnings: string[]
  // F4：绑定拼盘/运行组时的成员对照；非拼盘会话为 null/缺省
  pairing?: PairingTheoryVsLive | null
}

export async function getTheoryVsLive(
  sessionId: number, params: { portfolio_id?: number; start?: string; end?: string } = {},
) {
  const res = await api.get<ApiResponse<TheoryVsLiveResult>>(
    `/live/sessions/${sessionId}/theory-vs-live`, { params })
  return res.data.data
}

// ---- N3 信号回放校验 ----
export interface SignalReplayRow {
  bar_time: string
  date: string | null
  strategy_id: number
  stock_code: string
  signals: Array<{ name: string; signal_type: string | null; value: number }>
  directions: string[]
}

export interface SignalReplayResult {
  portfolio_strategy_id: number
  portfolio_name: string
  start_date: string
  end_date: string
  dividend_mode: string
  session_id: number | null
  rows: SignalReplayRow[]
  summary: {
    signal_bars: number
    signals: number
    by_date: Array<{ date: string; count: number }>
    by_strategy: Record<string, number>
    by_stock: Array<{ stock_code: string; count: number }>
  }
  comparison: null | {
    session_id: number
    replay_keys: number
    live_order_keys: number
    matched: number
    only_replay_count: number
    only_live_count: number
    only_replay: Array<{ date: string; stock_code: string; trade_type: string }>
    only_live: Array<{ date: string; stock_code: string; trade_type: string }>
    truncated: boolean
    note: string
  }
  warnings: string[]
}

export async function replaySignals(payload: {
  portfolio_strategy_id: number
  start_date: string
  end_date: string
  dividend_mode?: string
  session_id?: number | null
}) {
  const res = await api.post<ApiResponse<SignalReplayResult>>(
    '/backtest/signal-replay', payload)
  return res.data.data
}

// ---- 外部现金流台账（入金/出金/分红/其他）----
export type LiveCashFlowType = 'deposit' | 'withdraw' | 'dividend' | 'other'

export interface LiveCashFlowItem {
  id: number
  portfolio_id: number
  flow_type: LiveCashFlowType
  amount: string          // 有符号：>0 流入，<0 流出
  flow_date: string | null
  note: string | null
  /** C2 红冲关系：本行冲销的原流水 id（红冲行自身不可再被冲正）。 */
  reversal_of_id?: number | null
  /** 原流水被哪条红冲行冲销（非空即已作废，界面划线）。 */
  reversed_by_id?: number | null
  voided?: boolean
  created_at: string | null
}

export interface LiveCashFlowList {
  flows: LiveCashFlowItem[]
  net_inflow: { portfolio_id: number; net_inflow: string }[]
  total_net_inflow: string
}

export async function getLiveCashFlows(sessionId: number, portfolioId?: number) {
  const res = await api.get<ApiResponse<LiveCashFlowList>>(
    `/live/sessions/${sessionId}/cash-flows`,
    { params: portfolioId !== undefined ? { portfolio_id: portfolioId } : {} })
  return res.data.data
}

/** 登记一笔外部现金流。deposit/withdraw/dividend 传正数（符号由类型决定）；other 按符号判方向。 */
export async function createLiveCashFlow(
  sessionId: number,
  req: {
    portfolio_id: number
    flow_type: LiveCashFlowType
    amount: number
    flow_date?: string | null
    note?: string | null
  },
) {
  const res = await api.post<ApiResponse<{
    id: number; session_id: number; portfolio_id: number; flow_type: string
    amount: string; flow_date: string | null; note: string | null
    net_inflow: string; engine_applied: boolean
  }>>(`/live/sessions/${sessionId}/cash-flows`, req)
  return res.data.data
}

/** C2 现金流红冲（禁止物理删除）：反向补一笔并作废旧行，note 由后端写入红冲行留痕。 */
export async function reverseLiveCashFlow(
  sessionId: number, flowId: number, note: string,
) {
  const res = await api.post<ApiResponse<{
    id: number; session_id: number; portfolio_id: number; flow_type: string
    amount: string; flow_date: string | null; note: string | null
    reversal_of_id: number; net_inflow: string; engine_applied: boolean
  }>>(`/live/sessions/${sessionId}/cash-flows/${flowId}/reverse`, { note })
  return res.data.data
}

/** 停止会话的结构化审计留痕（读 logs/stop_audit.jsonl，最新在前）。 */
export interface LiveStopAuditItem {
  ts: string
  event: string
  session_id: number
  session_name: string | null
  source_ip: string | null
  source_port: number | null
  operator: string
  result: string
  reason: string
  status_before: string | null
  status_after: string | null
  process: string
}

export async function getLiveStopAudits(sessionId: number, limit = 50) {
  const res = await api.get<ApiResponse<{ items: LiveStopAuditItem[]; path: string }>>(
    `/live/sessions/${sessionId}/stop-audits`, { params: { limit } })
  return res.data.data
}

/** C4 每日对账日报（金额为两位小数字符串；同一会话+日期覆盖更新）。 */
export interface LiveReconciliationReportItem {
  id: number
  live_session_id: number
  report_date: string | null
  engine: string | null
  positions_total: number | null
  positions_matched: number | null
  positions_diff: number | null
  cash_expected: string | null
  cash_actual: string | null
  cash_diff: string | null
  equity_expected: string | null
  equity_actual: string | null
  equity_deviation_pct: string | null
  order_count: number | null
  trade_count: number | null
  detail: Record<string, unknown> | null
  created_at: string | null
  updated_at: string | null
}

export async function getLiveReconciliationReports(sessionId: number, limit = 30) {
  const res = await api.get<ApiResponse<LiveReconciliationReportItem[]>>(
    `/live/sessions/${sessionId}/reports`, { params: { limit } })
  return res.data.data
}

/** 立即生成当日对账日报（需会话运行中：以运行中的柜台快照为准，否则后端 409）。 */
export async function generateLiveReconciliationReport(sessionId: number) {
  const res = await api.post<ApiResponse<LiveReconciliationReportItem>>(
    `/live/sessions/${sessionId}/reports`)
  return res.data.data
}

/** A3 组合资金日序列（日终 14:30 落库；按日倒序，每组合每日一条）。 */
export interface LivePortfolioDailyItem {
  trade_date: string
  portfolio_strategy_id: number
  cash: number | null
  market_value: number | null
  total_value: number | null
  risk_value: number | null
  weight: number | null
  position_count: number | null
  detail: Record<string, unknown> | null
}

export async function getLivePortfolioDaily(sessionId: number, days = 30) {
  const res = await api.get<ApiResponse<LivePortfolioDailyItem[]>>(
    `/live/sessions/${sessionId}/portfolio-daily`, { params: { days } })
  return res.data.data
}

export async function getLiveAccountPreview(engine?: LiveEngineKey) {
  const res = await api.get<ApiResponse<LiveAccountPreview>>('/live/account-preview', {
    params: engine ? { engine } : {},
  })
  return res.data.data
}

export async function createLiveSession(req: LiveSessionCreate) {
  const res = await api.post<ApiResponse<{
    id: number
    status: string
    warnings?: string[]   // A1 软校验：目标引擎已被其它 running/stopping 会话占用（不阻断）
  }>>('/live/sessions', req)
  return res.data.data
}

/** B1 + A4：编辑会话配置。运行中除 name 外进入待生效队列，下次启动生效。 */
export async function updateLiveSession(id: number, req: Record<string, unknown>) {
  const res = await api.put<ApiResponse<{
    session: LiveSessionItem
    applied: string[]
    pending: string[]
    effective_at: 'now' | 'next_start'
    message: string
  }>>(`/live/sessions/${id}`, req)
  return res.data.data
}

/** H2：停会话时未提交的拆单剩余量（待一键补发）。 */
export async function getLiveSplitRemainders(id: number) {
  const res = await api.get<ApiResponse<LiveSplitRemainderList>>(
    `/live/sessions/${id}/split-remainders`)
  return res.data.data
}

/** E2：每日市场门控快照（按日倒序）。 */
export async function getLiveGateSnapshots(id: number, days = 30) {
  const res = await api.get<ApiResponse<LiveGateSnapshotItem[]>>(
    `/live/sessions/${id}/gate-snapshots`, { params: { days } })
  return res.data.data
}

/** H2：一键补发拆单剩余量（需 confirm=true + 会话运行中）。 */
export async function reorderLiveSplitRemainders(id: number, changeIds?: number[]) {
  const res = await api.post<ApiResponse<{
    results: { id: number | null; status: string; reason?: string }[]
    accepted: number
    remaining: number
  }>>(`/live/sessions/${id}/split-remainders/reorder`,
    { confirm: true, change_ids: changeIds })
  return res.data.data
}

/** B2：主/备通道健康探活（只读）。 */
export interface LiveOcrStatus {
  ready: boolean
  backends?: { ddddocr?: boolean; winrt?: boolean }
  last_error?: { message: string; at?: string | null } | null
}

export interface LiveChannelHealth {
  engine: string
  label: string
  online: boolean | null
  online_source?: string
  engine_running?: boolean
  configured?: boolean
  detail?: string
  stale?: boolean
  checked_at?: string | null
  /** 同花顺验证码 OCR 可用性（ddddocr 或 Windows OCR 任一就绪）；缺省=未知 */
  ocr_ready?: boolean | null
  /** 结构化 OCR 诊断（后端字段落地后使用；缺省=未提供） */
  ocr_status?: LiveOcrStatus | null
  ocr?: LiveOcrStatus | null
}

export interface LiveSessionChannelHealth {
  session_id: number
  primary: LiveChannelHealth | null
  backup: LiveChannelHealth | null
  failover_enabled: boolean
  advice: string
  /** 验证码 OCR 可用性（同花顺）；缺省=后端未提供，界面显示「状态未知」 */
  ocr_ready?: boolean | null
  ocr_status?: LiveOcrStatus | null
  ocr?: LiveOcrStatus | null
}

export async function getLiveSessionChannelHealth(id: number) {
  const res = await api.get<ApiResponse<LiveSessionChannelHealth>>(
    `/live/sessions/${id}/channel-health`)
  return res.data.data
}

/** B3：通道级守护检查清单（只读提示，不自动拉起终端）。 */
export interface LiveChannelGuardCheck {
  key: string
  ok: boolean
  label: string
  detail: string
}

export interface LiveChannelGuard {
  session_id: number
  status: string
  engine: string
  checks: LiveChannelGuardCheck[]
  ready_to_switch: boolean
  actions: string[]
  guard_mode: string
  checked_at: string
}

export async function getLiveChannelGuard(id: number) {
  const res = await api.get<ApiResponse<LiveChannelGuard>>(
    `/live/sessions/${id}/channel-guard`)
  return res.data.data
}

/** B3：一键重新探活（清 30s 缓存强制探一次）。 */
export async function reconnectLiveChannel(id: number) {
  const res = await api.post<ApiResponse<{
    session_id: number
    engine: string
    online: boolean | null
    stale: boolean
    message: string
    manual_action: string
  }>>(`/live/sessions/${id}/channel-guard/reconnect`)
  return res.data.data
}

/** B2：人工确认后切换主备通道（confirm 必填；运行中下次启动生效）。 */
export async function failoverLiveSession(id: number, targetEngine?: string) {
  const res = await api.post<ApiResponse<{
    session_id: number
    from_engine: string
    to_engine: string
    effective_at: 'now' | 'next_start'
    message: string
  }>>(`/live/sessions/${id}/failover`, {
    confirm: true,
    ...(targetEngine ? { target_engine: targetEngine } : {}),
  })
  return res.data.data
}

/** 启动实盘会话；键鼠冲突（C3）软拦时带 ack_keyboard_risk=true 二次确认。 */
export async function startLiveSession(id: number, opts?: { ack_keyboard_risk?: boolean }) {
  const res = await api.post<ApiResponse<{
    id: number
    status: string
    account_key?: string | null
    account_key_source?: string | null
    warnings?: string[]   // 通道建议类告警（如推荐通道与所选引擎不一致）
  }>>(`/live/sessions/${id}/start`, opts?.ack_keyboard_risk ? { ack_keyboard_risk: true } : undefined, { timeout: 180_000 })
  return res.data.data
}

export async function stopLiveSession(id: number) {
  const res = await api.post<ApiResponse<{ id: number; status: string }>>(`/live/sessions/${id}/stop`)
  return res.data.data
}

/** 重置资金基准（收盘后）：value=null → 当日收盘总资产；仅缩不放。
 *  preserve_peak=true → 盘后对账重锚（峰值取 max(旧峰值, 当前净值)，不回撤）。 */
export async function resetLiveBaseline(
  sessionId: number,
  portfolioId: number,
  req: { value: number | null; note?: string; preserve_peak?: boolean; recalc_deferred?: boolean },
) {
  const res = await api.post<ApiResponse<{ portfolio_id: number; baseline: number | null }>>(
    `/live/sessions/${sessionId}/portfolios/${portfolioId}/reset-baseline`, req)
  return res.data.data
}

/** 资金基准来源与生效值（只读）；probe=true 时实时探测柜台账户（可能较慢）。 */
export async function getLiveCapitalBaseline(sessionId: number, probe = false) {
  const res = await api.get<ApiResponse<LiveCapitalBaseline>>(
    `/live/sessions/${sessionId}/capital-baseline`,
    { params: probe ? { probe: true } : {} })
  return res.data.data
}

/** 按柜台总资产重置整会话资金基准（人工确认；value 省略 = 取柜台总资产）。
 *  基准取总资产（可用现金 + 持仓市值），不是可用现金；只缩不放。 */
export async function resetLiveBaselineFromAccount(
  sessionId: number,
  req: { value?: number | null; confirm: true; note?: string; preserve_peak?: boolean; recalc_deferred?: boolean },
) {
  const res = await api.post<ApiResponse<{
    session_id: number
    baseline_value: number | null
    baseline_version: number
    baseline_set_at: string | null
    counter_total_asset: number | null
    counter_total_asset_source: string | null
    capital_baseline: LiveCapitalBaseline | null
    status: string
    recalc_deferred?: boolean
    message: string
  }>>(`/live/sessions/${sessionId}/capital-baseline/reset-from-account`, req)
  return res.data.data
}

export async function deleteLiveSession(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/live/sessions/${id}`)
  return res.data.data
}

export async function recoverLiveBreaker(sessionId: number, portfolioId: number) {
  const res = await api.post<ApiResponse<{ portfolio_id: number; status: string; circuit_breaker_count: number }>>(
    `/live/sessions/${sessionId}/portfolios/${portfolioId}/recover`,
  )
  return res.data.data
}

// ---- #27: 系统配置（SystemConfig.vue 曾原生 axios 直连）----
// 对齐 core/config.py _defaults()；GET 全量返回、PUT 全量覆盖写

export interface ThsUiConfig {
  enabled: boolean
  window_title: string
  client_exe_path: string
  /** @deprecated 引擎不使用该配置（UI 自动化固定走键盘/控件读表），界面已移除该项。 */
  driver?: string
  captcha_ocr: boolean
  execute_mode: string             // file_builtin=文件内置执行器 | direct=直接执行
  execute_interval_seconds: number // 内置执行器轮询指令文件间隔（秒）
  work_dir: string                 // 交接目录（相对 main/ 解析），实际文件在 {work_dir}/{session_id}/
  available?: boolean
}

/** 通达信报单弹窗确认推送模式（config.tq_trade.tdx_push_mode）：
 *  serial     = 逐笔推送后立即确认（旧行为）
 *  batch_row  = 同批全部推入后一次 OCR 批量定位、逐行点行尾「发送」（默认）
 *  batch_auto = 整批推入 + 推送前队列为空 → 点一次底栏「全部发送」，按队列清空判定成功
 */
export type TdxPushMode = 'serial' | 'batch_row' | 'batch_auto'

export interface TqTradeConfig {
  account: string
  account_type: string
  price_mode: string   // my|cage|latest|ztj|dtj
  client_path: string
  default_engine: string       // tdx|iquant|ths：新建实盘会话未显式选引擎时使用
  cancel_unfilled_minutes: number  // >0：在途单超时未成交自动撤单；0=禁用
  tdx_push_mode: TdxPushMode       // 通达信报单弹窗确认推送模式（默认 batch_row；改后重启会话生效）
  pre_open_auction_enabled: boolean       // 次日盘前（集合竞价）执行日线信号单，默认 true
  pre_open_auction_end_time: string       // 盘前执行窗口结束时间（默认 09:20，左闭右开）
  pre_open_auction_price_bias_pct: number | null // 让价上限（%）；null=不设上限，取涨跌停内收 1 跳
}

export interface BackupConfig {
  enabled: boolean      // 每日自动备份开关
  daily_at: string      // 执行时点 HH:MM（Asia/Shanghai，默认 15:10）
  keep: number          // 自动备份保留份数（手动备份不参与自动清理）
  min_free_mb: number   // 磁盘保护阈值：剩余空间低于该值跳过备份
  dir: string           // 备份目录（相对 main/ 解析，默认 data/backup）
  restore_enabled?: boolean  // 批次21 L2：从备份恢复（破坏性，默认关闭）
}

export interface SystemConfig {
  tdx_path: string
  max_concurrent_backtest: number
  database: { sqlite_path: string }
  backup: BackupConfig
  iquant_bridge: {
    simulation: { base_url: string }
    live: { base_url: string }
  }
  goldminer: {
    base_url: string
    token: string
    account_id: string
  }
  ths_ui: ThsUiConfig
  tq_trade: TqTradeConfig
  // 实盘风控（config.yaml live 段；页面只暴露该键，其余键由后端深合并保留）
  live: {
    /** 桥 /positions 刷新失败/缺 available 时单票最大放行股数；<=0=不限 */
    t1_fail_open_max_qty: number
    /** 通道离线期间「停买不停卖」及外部信号行情停滞误判豁免 */
    channel_offline?: {
      block_buys: boolean
      exempt_external_signals: boolean
    }
  }
  incremental_backtest?: IncrementalBacktestConfig
  // 数据任务（config.yaml 同名字段；页面只暴露这几项，其余键深合并保留）
  corporate_action_sync: {
    enabled: boolean
    daily_at: string
    on_startup: boolean
    /** 失败冷却分钟（定时补数）；默认 30 */
    retry_cooldown_minutes?: number
    /** 启动补数延迟分钟（on_startup=true 时生效）；默认 5 */
    startup_delay_minutes?: number
    /** 启动补数逐票限速毫秒；默认 200 */
    startup_throttle_ms?: number
  }
  corporate_action_audit: {
    enabled: boolean
    /** 漏记检测回看天数；默认 250 */
    lookback_days?: number
    /** 断点与已登记事件的匹配容差天数；默认 5 */
    match_tolerance_days?: number
    /** 触发诊断的隐含跌幅阈值 %；默认 1.0 */
    min_drop_pct?: number
    /** 单次最多扫描票数，0=不限；默认 0 */
    max_codes?: number
  }
  pool_change_detect: {
    enabled: boolean
    snapshot_enabled: boolean
    daily_at?: string
    /** 指数池客观调样自动落地开关 */
    index_enabled?: boolean
    /** 指数池自动同步星期（0=周一…4=周五；周末值由后端归一化到 4） */
    index_weekday?: number
    /** 同步失败或守卫拒绝后的补跑冷却分钟（防刷日志） */
    index_retry_minutes?: number
    /** 调样生效日覆盖 YYYY-MM-DD；空 = 同步当天交易日 */
    index_effective_day?: string
  }
}

export interface BackupRecord {
  id: number | null
  kind: 'auto' | 'manual'
  status: 'success' | 'skipped' | 'failed'
  filename: string | null
  path: string | null
  size_bytes: number | null
  message: string | null
  started_at: string | null   // Asia/Shanghai naive ISO
  finished_at: string | null
}

export interface BackupStatus {
  enabled: boolean
  daily_at: string
  keep: number
  min_free_mb: number
  backup_dir: string
  restore_enabled: boolean   // 恢复功能开关（config.backup.restore_enabled，默认 false）
  last_auto: BackupRecord | null
  last_manual: BackupRecord | null
  auto_done_today: boolean
}

/** 备份文件只读校验结果（POST /system/backup/verify）。 */
export interface BackupVerifyResult {
  ok: boolean
  path: string
  exists: boolean
  size_bytes: number | null
  integrity: string
  table_count: number
  tables: string[]
  row_counts: Record<string, number>
  latest_record: string | null
  message: string
}

/** 恢复结果（POST /system/backup/restore）。 */
export interface BackupRestoreResult {
  ok: boolean
  message: string
  restored_from: string | null
  safety_backup: {
    id: number | null
    filename: string | null
    path: string | null
    status: string | null
  } | null
  verify: BackupVerifyResult | null
  matched: boolean
}

// 下单通道类型：ths_ui / iquant_bridge / tdx_tq 为老三类；goldminer_bridge 为掘金桥，
// alert 为预警模式（只推送不下单）。后端会返回全部取值，类型不得窄化。
export type LiveChannelKind =
  | 'ths_ui' | 'iquant_bridge' | 'tdx_tq' | 'goldminer_bridge' | 'alert'

export interface LiveChannelEngine {
  key: LiveEngineKey
  channel: LiveChannelKind
  label: string
  configured: boolean
  detail: string
  // B4 能力矩阵（下单/撤单/行情/限价/备注认领/拆单/盘前限价）
  capabilities?: Record<string, boolean>
  capability_limits?: string[]
}

export interface LiveChannelInfo {
  engine: LiveEngineKey
  active: LiveChannelKind
  label: string
  online: boolean | null
  engine_running?: boolean  // 无运行引擎时为 false（此时 online=null，不做在线判定）
  online_source?: 'engine' | 'probe' | 'none'
  checked_at?: string | null
  stale?: boolean
  configured?: boolean
  detail?: string
  engines: LiveChannelEngine[]
  // B4 当前引擎能力矩阵与中文标签
  capabilities?: Record<string, boolean>
  capability_labels?: Record<string, string>
  ths_ui: ThsUiConfig
  bridge: { simulation: string; live: string }
  tq_trade?: { available: boolean; account: string; account_type: string; price_mode: string; client_path: string }
}

export interface ChannelTestResult {
  ok: boolean
  channel: LiveChannelKind
  error?: string | null
  window_title?: string
  positions?: number
  base_url?: string
}

export async function getLiveChannel(engine?: LiveEngineKey) {
  const res = await api.get<ApiResponse<LiveChannelInfo>>('/live/channel', { params: engine ? { engine } : {} })
  return res.data.data
}

/** watchdog 活跃告警（通道级在线态；engine_stale 属引擎层，不算通道离线）。 */
export interface WatchdogAlarm {
  session_id: number
  rule: string
  channel?: string | null
}

export interface WatchdogStatus {
  running: boolean
  last_scan_at: string | null
  scan_count: number
  last_scan_duration_ms: number | null
  active_alarms: WatchdogAlarm[]
}

export async function getWatchdogStatus() {
  const res = await api.get<ApiResponse<WatchdogStatus>>('/live/watchdog-status')
  return res.data.data
}

export async function testLiveChannel(
  channel: LiveChannelKind, mode = 'simulation',
) {
  const res = await api.post<ApiResponse<ChannelTestResult>>('/live/channel/test', { channel, mode })
  return res.data.data
}

export interface SystemStatus {
  core: { online: boolean; version: string; uptime: string }
}

export async function getSystemStatus() {
  const res = await api.get<ApiResponse<SystemStatus>>('/status')
  return res.data.data
}

// ---------------------------------------------------------------------------
// 通达信链路自愈状态（GET /system/tdx-status，只读内存态）
// ---------------------------------------------------------------------------
export type TdxLinkState = 'idle' | 'connected' | 'reconnecting' | 'offline'

export interface TdxLinkStatus {
  enabled: boolean
  /** idle=本进程还没连过；connected=在线；reconnecting=重连中；offline=断开 */
  state: TdxLinkState
  connected: boolean
  initialized: boolean
  pid: number | null
  generation: number
  tdx_path: string
  last_ok_at: string | null
  last_error: string
  reconnect_count: number
  consecutive_failures: number
  fail_threshold: number
  interval_seconds: number
  premarket_interval_seconds: number
  premarket_window: string[]
  in_premarket: boolean
  watchdog: {
    running: boolean
    scans?: number
    last_scan_at?: string | null
    last_result?: string
    backoff_seconds?: number
  }
}

export async function getTdxLinkStatus() {
  const res = await api.get<ApiResponse<TdxLinkStatus>>('/system/tdx-status')
  return res.data.data
}

// ---------------------------------------------------------------------------
// 统一健康总览（批次21 L3，GET /system/health-overview）
// ---------------------------------------------------------------------------
export interface HealthChannelInfo {
  configured?: boolean
  online?: boolean | null
  engine?: string
  detail?: string
}

export interface HealthSessionItem {
  id: number
  name: string
  mode: string
  status: string
  engine: string | null
  backup_engine: string | null
  registered: boolean
  bridge: { online: boolean | null; status: string }
  channel: { primary: HealthChannelInfo | null; backup: HealthChannelInfo | null }
  channel_ok: boolean
  channel_guard: { available: boolean; ok: boolean; failed: string[] }
  data: {
    available: boolean
    healthy?: boolean
    unavailable?: boolean
    reason?: string | null
    codes_total?: number | null
    codes_checked?: number | null
    periods?: Record<string, { stale: number; empty: number; total: number }>
    bad_total?: number
    // stale+empty 才是真缺失；error/timeout/未抽查单列，未运行会话不适用
    data_missing_count?: number
    status_counts?: Record<string, number>
    truncated?: boolean
    in_progress?: boolean
    incomplete?: boolean
    not_running?: boolean
  }
  today: { orders: number; trades: number }
  alerts: { open_decisions: number; deferred_orders: number; pending_approvals: number }
}

export interface HealthProblem {
  level: 'warn' | 'error'
  text: string
  // 三类视角同源：问题也带定位与处置元数据，供向导/总览/事件互相跳转。
  kind?: string | null
  session_id?: number | null
  // 影响说明（原因看 text，影响看 impact）
  impact?: string | null
  // 本平台内可执行、执行后该条会消失的动作；为空则看 observe
  fix?: { label: string; to: string } | null
  // 平台无法代执行的外部处理方式（观察项）
  observe?: string | null
}

export interface HealthOverview {
  generated_at: string
  level: 'ok' | 'warn' | 'error'
  problems: HealthProblem[]
  core: { online: boolean; version: string | null; uptime: string | null }
  watchdog: {
    running: boolean
    last_scan_at: string | null
    active_alarms: unknown[]
  }
  channels: Record<string, unknown>
  sessions: HealthSessionItem[]
  tasks: {
    trade_date: string
    running_sessions: number
    backup_at: string | null
    backup_done_today: boolean
  }
  backup: Partial<BackupStatus>
  disk: { free_mb: number | null; min_free_mb: number; ok: boolean; path: string }
  notify: { enabled: boolean; usable: boolean; channels: string[]; min_level: string }
  alert_totals: { open_decisions: number; deferred_orders: number; pending_approvals: number }
}

/** 统一健康总览：Core / 通道 / 数据新鲜度 / 当日任务 / 磁盘 / 待处理告警（只读）。 */
export async function getHealthOverview() {
  const res = await api.get<ApiResponse<HealthOverview>>('/system/health-overview')
  return res.data.data
}

// ---------------------------------------------------------------------------
// 数据与口径观测汇总（P0-1，GET /data-observability/summary）
// 公司行为未验证数 + 口径过期标记数 + K 线覆盖摘要，只读。
// ---------------------------------------------------------------------------
export interface DataObservabilityAudit {
  at?: string
  reason?: string
  window?: { start: string; end: string }
  requested?: number | null
  unverified?: number | null
  written?: number | null
  resolved?: number | null
}

export interface DataObservabilityCaSync {
  enabled: boolean
  daily_at: string
  on_startup: boolean
  last_run_at: string | null
  last_success_date: string | null
  trigger: string | null
  status: string | null
  requested: number
  failed: number
  never_synced: boolean
  stale: boolean
  last_settled_trade_day: string
}

export interface DataObservabilitySnapshotPool {
  code: string
  name: string
  stock_count: number
  synced_at: string | null
}

export interface DataObservabilitySummary {
  generated_at: string
  corporate_actions: {
    enabled: boolean
    unverified: number
    codes: string[]
    last_audit: DataObservabilityAudit | null
    sync?: DataObservabilityCaSync
  }
  snapshot_pools?: {
    enabled: boolean
    daily_at: string | null
    pools: DataObservabilitySnapshotPool[]
    latest_synced_at: string | null
  }
  caliber: { records: number; stale: number; reasons: Record<string, number> }
  kline_coverage: {
    enabled: boolean
    ledger_path: string
    exists: boolean
    coverage: number
    empty_days: number
    stamps: number
    latest_updated_at: string | null
  }
}

export async function getDataObservabilitySummary() {
  const res = await api.get<ApiResponse<DataObservabilitySummary>>('/data-observability/summary')
  return res.data.data
}

// ---------------------------------------------------------------------------
// K 线覆盖台账详情（只读，GET /kline-coverage*）
// 查看不会开启台账：写入口只受 backtest.kline_ledger.enabled 控制。
// ---------------------------------------------------------------------------
export interface KlineCoverageStatus {
  enabled: boolean
  ledger_path: string
  exists: boolean
  coverage: number
  empty_days: number
  stamps: number
  latest_updated_at: string | null
}

export interface KlineCoverageRecord {
  code: string
  period: string
  field: string
  source: string
  ranges: [string, string][]
  empty_days: string[]
  stamp: { path?: string | null; mtime_ns?: number | null; size?: number | null } | null
  stamp_valid: boolean
  updated_at: string | null
}

export interface KlineCoverageList {
  ledger_path: string
  enabled: boolean
  records: KlineCoverageRecord[]
  count: number
}

export interface KlineCoveragePlan {
  code: string
  period: string
  field: string
  source: string
  requested?: [string, string]
  ranges: [string, string][]
  empty_days: string[]
  stamp_valid: boolean
  trusted: boolean
  reason: string
  missing_days: string[]
  tail_gap: boolean
  expected_days: number
  covered_days: number
}

export async function getKlineCoverageStatus() {
  const res = await api.get<ApiResponse<KlineCoverageStatus>>('/kline-coverage/status')
  return res.data.data
}

export async function listKlineCoverage(params?: {
  code?: string; period?: string; source?: string; field?: string; limit?: number
}) {
  const res = await api.get<ApiResponse<KlineCoverageList>>('/kline-coverage', { params })
  return res.data.data
}

export async function getKlineCoveragePlan(params: {
  code: string; period: string; start: string; end: string;
  source?: string; field?: string;
}) {
  const res = await api.get<ApiResponse<KlineCoveragePlan>>('/kline-coverage/plan', { params })
  return res.data.data
}

export async function getSystemConfigs() {
  const res = await api.get<ApiResponse<SystemConfig>>('/system/configs')
  return res.data.data
}

export async function updateSystemConfigs(cfg: SystemConfig) {
  const res = await api.put<ApiResponse<null>>('/system/configs', cfg)
  return res.data.data
}

export async function getBackupStatus() {
  const res = await api.get<ApiResponse<BackupStatus>>('/system/backup')
  return res.data.data
}

/** 立即备份（手动）。失败时后端返回非 0 code，前端拦截器会 reject。 */
export async function createBackup() {
  const res = await api.post<ApiResponse<BackupRecord>>('/system/backup')
  return res.data.data
}

/** 最近备份记录（恢复入口的选择列表）。 */
export async function listBackupRecords(limit = 20) {
  const res = await api.get<ApiResponse<BackupRecord[]>>('/system/backup/records', {
    params: { limit },
  })
  return res.data.data
}

/** 只读校验备份文件（完整性 + 表数 + 行数），不触碰当前库。 */
export async function verifyBackup(payload: { record_id?: number; path?: string }) {
  const res = await api.post<ApiResponse<BackupVerifyResult>>('/system/backup/verify', payload)
  return res.data.data
}

/** 从备份恢复当前库：需 confirm=true 且后端 backup.restore_enabled=true。 */
export async function restoreBackup(payload: { record_id?: number; path?: string; confirm: boolean }) {
  const res = await api.post<ApiResponse<BackupRestoreResult>>('/system/backup/restore', payload)
  return res.data.data
}

// ---------------------------------------------------------------------------
// 升级 / 回滚路径（批次22 L5）
// ---------------------------------------------------------------------------

export interface UpgradeMigrationPending {
  revision: string
  doc: string | null
  down_revision: string | string[] | null
}

export interface UpgradeCheckResult {
  enabled: boolean
  checked_at: string
  migrations: {
    available: boolean
    error: string | null
    current: string[]
    heads: string[]
    pending: UpgradeMigrationPending[]
    pending_count: number
    single_head: boolean | null
    at_head: boolean | null
  }
  backup: {
    latest: BackupRecord | null
    age_hours: number | null
    max_age_hours: number
    fresh: boolean
    required: boolean
    dir: string
  }
  disk: { free_mb: number; min_free_mb: number; ok: boolean }
  steps: string[]
  rollback: string[]
}

/** L5 升级前只读检查：版本差异 / 备份新鲜度 / 回滚提示（不执行迁移）。 */
export async function getUpgradeCheck() {
  const res = await api.get<ApiResponse<UpgradeCheckResult>>('/system/upgrade-check')
  return res.data.data
}

/** L5 升级前强制备份：需后端 upgrade.enabled=true 且显式 confirm=true。 */
export async function upgradeBackup(confirm: boolean) {
  const res = await api.post<ApiResponse<{
    ok: boolean; status: string; message?: string | null; record: BackupRecord
  }>>('/system/upgrade/backup', { confirm })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 接缝续跑式增量回测（GET /incremental/summary、POST /incremental/validate）
// ---------------------------------------------------------------------------

export interface IncrementalBacktestConfig {
  enabled: boolean
  daily_at: string              // 每日续跑时点（Asia/Shanghai），默认 15:10
  max_catchup_days: number      // 补跑上限（交易日），超过标「断档」
  anchor_on_live_start: boolean // 接缝锚定：用实盘起账状态重锚回测
  validate_weekday: number      // 双跑校验星期（0=周一 … 5=周六）
  validate_at: string           // 双跑校验时点
  dividend_mode: string         // exact（默认）|front|back|dual
  tolerances: {
    max_net_dev_pct: number
    mean_net_dev_pct: number
    trade_count_match_ratio: number
    direction_match_ratio: number
    max_drawdown_dev_pct: number
  }
}

export interface IncrementalDayRow {
  trade_date: string
  inc_total_value: string | null
  inc_cash: string | null
  inc_market_value: string | null
  live_total_value: string | null
  live_cash: string | null
  live_market_value: string | null
  net_dev_pct: number | null
  inc_trades_count: number | null
  live_trades_count: number | null
  direction_match: boolean | null
  status: 'ok' | 'warn' | 'gap'
  tags: string[]
}

export interface IncrementalCheckpointInfo {
  seam_date: string
  as_of_date: string
  params_hash: string
  schema_version: number
  updated_at: string | null
}

export interface IncrementalValidationInfo {
  id: number
  from_date: string
  to_date: string
  status: 'pass' | 'fail' | 'error'
  max_net_dev_pct: number | null
  mean_net_dev_pct: number | null
  trade_count_match_ratio: number | null
  direction_match_ratio: number | null
  max_drawdown_dev_pct: number | null
  first_divergence_date: string | null
  criteria: Record<string, any>
  created_at: string | null
}

export interface IncrementalSummary {
  supported: boolean
  reason: string
  seam_date: string | null
  seam_cash: string | null
  checkpoint: IncrementalCheckpointInfo | null
  // K3：最近一次接缝判废（null=从未判废）
  last_invalidation: { at: string | null; message: string } | null
  days: IncrementalDayRow[]
  latest_validation: IncrementalValidationInfo | null
  config: {
    enabled: boolean
    daily_at: string
    max_catchup_days: number
    tolerances: IncrementalBacktestConfig['tolerances']
  }
}

export async function getIncrementalSummary(sessionId: number, portfolioStrategyId: number) {
  const res = await api.get<ApiResponse<IncrementalSummary>>('/incremental/summary', {
    params: { session_id: sessionId, portfolio_strategy_id: portfolioStrategyId },
  })
  return res.data.data
}

export async function runIncrementalValidation(
  sessionId: number, portfolioStrategyId: number,
  fromDate?: string | null, toDate?: string | null,
) {
  const res = await api.post<ApiResponse<{
    status: 'pass' | 'fail' | 'error'
    max_net_dev_pct: number | null
    mean_net_dev_pct: number | null
    trade_count_match_ratio: number | null
    direction_match_ratio: number | null
    max_drawdown_dev_pct: number | null
    first_divergence_date: string | null
    dates_count: number
    from_date: string
    to_date: string
  }>>('/incremental/validate', {
    session_id: sessionId,
    portfolio_strategy_id: portfolioStrategyId,
    from_date: fromDate ?? null,
    to_date: toDate ?? null,
  })
  return res.data.data
}

// K3：一键重建接缝（丢弃 checkpoint 后从接缝日全量重建）
export async function rebuildIncremental(
  sessionId: number, portfolioStrategyId: number,
) {
  const res = await api.post<ApiResponse<{
    status: string
    as_of_date?: string | null
    days?: number
    reason?: string
    checkpoint_invalidated?: { categories: string[]; from_as_of: string | null } | null
  }>>('/incremental/rebuild', {
    session_id: sessionId,
    portfolio_strategy_id: portfolioStrategyId,
  })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 资金池额度推导（0021 A4，GET /capital/derive）— 只读，默认关闭
// ---------------------------------------------------------------------------
export interface CapitalVersionInfo {
  capital_pool_version: string
  quota_algo_version: string
  defaults: Record<string, unknown>
}

// 单条额度约束：金额为 Decimal 序列化字符串（可能为 null）
export interface CapitalLimitItem {
  key: string
  label: string
  amount: string | null
  source: string
  formula: string
  degraded: boolean
}

export interface CapitalStrategyQuota {
  strategy_id: number | null
  status: string  // ok|degraded|not_derivable|disabled
  fund: string | null
  single_position_limit: string | null
  gross_quota: string | null
  entitlement: string | null
  risk_factor: string | null
  limits: CapitalLimitItem[]
  binding: string[]
  degraded: string[]
  warnings: string[]
  reasons: string[]
}

export interface CapitalQuotaDerivation {
  enabled: boolean
  status: string  // disabled|ok|degraded|not_derivable
  portfolio_id?: number
  equity?: string | null
  effective_equity?: string | null
  gross_limit?: string | null
  entitlement?: string | null
  headroom?: string | null
  risk_factor?: string | null
  utilization_cap?: string | null
  binding?: string[]
  limits?: CapitalLimitItem[]
  strategies?: CapitalStrategyQuota[]
  warnings?: string[]
  reasons: string[]
  version: CapitalVersionInfo
}

export async function getCapitalDerive(params: {
  portfolio_id: number
  equity?: number
  gross_exposure?: number
}) {
  const res = await api.get<ApiResponse<CapitalQuotaDerivation>>('/capital/derive', { params })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 资金池拼盘（0021 B6，L2 草稿/评估/批准；默认开关关闭时返回 enabled=false）
// ---------------------------------------------------------------------------
export interface PairingSelectOption {
  id: number
  label: string
  detail?: string
}

export interface PairingHardCheck {
  code: string
  rule: string
  state: string        // pass|fail|pending
  message: string
  detail: Record<string, unknown>
}

export interface PairingSoftFeature {
  feature: string
  state: string        // pass|warn|fail|pending
  value: number | null
  message: string
  detail?: Record<string, unknown>
}

export interface PairingEvalResult {
  id: number
  status: string       // GO|WATCH|NO_GO
  eval_kind: string
  eval_version: string | null
  threshold_version: string | null
  decided_at: string | null
  reasons: string[]
  hard: PairingHardCheck[]
  soft: PairingSoftFeature[]
  metrics: Record<string, number | null>
  counts: Record<string, number>
}

export interface PairingBorrowerEdge {
  id: number
  lender_id: number
  borrower_id: number
  status: string
  borrower_record_id: number | null
  max_share: string | null
  evaluation_id: number | null
}

export interface PairingQueueMeta {
  position: number
  expires_at?: string | null
  expired_at?: string | null
  [key: string]: unknown
}

export interface PairingPlanSummary {
  id: number
  name: string
  scope: string        // L2（同组合）| L3（跨组合）
  status: string       // DRAFT|APPROVED|WATCH|SUSPENDED|ARCHIVED|QUEUED|EXPIRED
  portfolio_strategy_id: number
  lender_strategy_id: number | null
  borrower_strategy_id: number | null
  borrower_count: number
  borrowers: PairingBorrowerEdge[]
  queue: PairingQueueMeta | null
  principal: string | null
  loan_term_days: number
  pairing_version: string | null
  backtest_record_id: number | null
  created_at: string | null
  approved_at: string | null
  eval: PairingEvalResult | null
}

export interface PairingPlanDetail extends PairingPlanSummary {
  binding: Record<string, unknown>
  evidence: Record<string, unknown>
  edge: PairingBorrowerEdge | null
  edges: PairingBorrowerEdge[]
  loan_model_plan: Record<string, unknown> | null
}

export interface PairingBorrowerInput {
  portfolio_strategy_id: number
  strategy_id: number
  max_share?: number
}

export async function createPairingPlan(payload: {
  name: string
  portfolio_strategy_id: number
  lender_strategy_id: number
  borrower_strategy_ids?: number[]
  borrowers?: PairingBorrowerInput[]
  queue_policy?: 'queue' | 'reject'
  queue_ttl_days?: number
  principal: number
  loan_term_days?: number
  recall_notice_days?: number
  release_delay_days?: number
  max_share?: number
  scope?: string
}) {
  const res = await api.post<ApiResponse<PairingPlanDetail>>('/pairing/plans', payload)
  return res.data.data
}

export async function listPairingPlans(params?: { scope?: string; status?: string }) {
  const res = await api.get<ApiResponse<PairingPlanSummary[] | { enabled: boolean }>>(
    '/pairing/plans', { params })
  return res.data.data
}

// ---------------------------------------------------------------------------
// E1–E12 策略资格只读判定（拼盘可用性）
// ---------------------------------------------------------------------------
export interface PairingEligibilityCheck {
  code: string
  rule: string
  passed: boolean
  severity: 'reject' | 'warn' | string
  message: string
  detail?: Record<string, unknown> | null
}

export interface PairingEligibility {
  enabled?: boolean
  status?: string
  reasons?: string[]
  portfolio_strategy_id: number
  record_id: number | null
  scope: 'L2' | 'L3' | string
  decided_at: string
  codes: { code: string; severity: string; message: string }[]
  checks: PairingEligibilityCheck[]
  metrics: Record<string, unknown>
  fingerprint: Record<string, unknown>
}

/** 组合策略的拼盘资格（只读）：缺省取该组合最近一条已完成回测。 */
export async function getPairingEligibility(
  portfolioStrategyId: number,
  params?: { record_id?: number; scope?: 'L2' | 'L3' },
) {
  const res = await api.get<ApiResponse<PairingEligibility | { enabled: false; status: string; reasons: string[] }>>(
    `/pairing/eligibility/${portfolioStrategyId}`, { params })
  return res.data.data
}

export async function getPairingPlan(planId: number) {
  const res = await api.get<ApiResponse<PairingPlanDetail>>(`/pairing/plans/${planId}`)
  return res.data.data
}

export async function evaluatePairingPlan(planId: number) {
  const res = await api.post<ApiResponse<PairingEvalResult>>(`/pairing/plans/${planId}/evaluate`)
  return res.data.data
}

export async function approvePairingPlan(planId: number) {
  const res = await api.post<ApiResponse<PairingPlanDetail>>(`/pairing/plans/${planId}/approve`)
  return res.data.data
}

export async function deletePairingPlan(planId: number) {
  const res = await api.delete<ApiResponse<{ deleted: number }>>(`/pairing/plans/${planId}`)
  return res.data.data
}

export async function getPairingLoanModelPlan(planId: number) {
  const res = await api.get<ApiResponse<Record<string, unknown>>>(`/pairing/plans/${planId}/loan-model-plan`)
  return res.data.data
}

// ---------------------------------------------------------------------------
// G3 拼盘健康指标（0020 §5.5；开关关闭时返回 enabled=false）
// ---------------------------------------------------------------------------
export interface PairingHealthItem {
  code: string
  label: string
  value: number | boolean | null
  state: string        // normal|watch|suspend|skipped
  message: string
  threshold: string
}

export interface PairingHealthRecord {
  id: number
  pairing_plan_id: number
  pairing_id: number | null
  as_of: string
  status: string      // ACTIVE|WATCH|SUSPENDED|INSUFFICIENT
  health_version: string | null
  metrics: Record<string, unknown>
  items: PairingHealthItem[]
  streaks: Record<string, number>
  reasons: string[]
  normal_streak: number
  evaluated_at: string | null
}

export interface PairingHealthHistory {
  plan_id: number
  plan_status: string
  latest: PairingHealthRecord | null
  history: PairingHealthRecord[]
  retire_reason?: Record<string, unknown> | null
  resume?: Record<string, unknown> | null
}

export interface PairingHealthEntry {
  plan_id: number
  name: string
  scope: string
  plan_status: string
  latest: PairingHealthRecord | null
}

export async function listPairingHealth() {
  const res = await api.get<ApiResponse<PairingHealthEntry[] | { enabled: boolean }>>('/pairing/health')
  return res.data.data
}

export async function getPairingHealth(planId: number, limit = 30) {
  const res = await api.get<ApiResponse<PairingHealthHistory>>(
    `/pairing/plans/${planId}/health`, { params: { limit } })
  return res.data.data
}

export async function recordPairingHealth(
  planId: number,
  metrics: Record<string, unknown>,
  options?: { as_of?: string; pairing_id?: number },
) {
  const res = await api.post<ApiResponse<PairingHealthRecord>>(
    `/pairing/plans/${planId}/health`, { metrics, ...(options || {}) })
  return res.data.data
}

export async function resumePairingHealth(
  planId: number, reason: string,
  options?: { valid_until?: string; operator?: string },
) {
  const res = await api.post<ApiResponse<PairingHealthHistory>>(
    `/pairing/plans/${planId}/health/resume`, { reason, ...(options || {}) })
  return res.data.data
}

export async function retirePairingHealth(
  planId: number, reason: string, operator?: string,
) {
  const res = await api.post<ApiResponse<PairingHealthHistory>>(
    `/pairing/plans/${planId}/health/retire`, { reason, operator })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 多组合回测批（0021 E3/E5，只读；聚合落库后冻结）
// ---------------------------------------------------------------------------

export interface BacktestRunGroupSummary {
  id: number
  name: string
  status: string       // running|completed|failed|canceled
  error_message: string | null
  pairing_plan_id: number | null
  aggregate_frozen: boolean
  params_snapshot: Record<string, unknown> | null
  started_at: string | null
  finished_at: string | null
}

export interface BacktestRunGroupDetail extends BacktestRunGroupSummary {
  aggregate: Record<string, unknown> | null
  records: BacktestRecordItem[]
}

export async function listBacktestRunGroups() {
  const res = await api.get<ApiResponse<BacktestRunGroupSummary[]>>('/backtest/run-groups')
  return res.data.data
}

export async function getBacktestRunGroup(groupId: number) {
  const res = await api.get<ApiResponse<BacktestRunGroupDetail>>(`/backtest/run-groups/${groupId}`)
  return res.data.data
}

/** 多组合回测批聚合曲线（各组合同日总市值求和；落库后冻结只读）。 */
export interface BacktestRunGroupAggregate {
  portfolio_count: number
  initial_capital: string
  final_value: string
  total_return: number | null
  /** 合计市值曲线（同组合同日总市值求和，缺口日前值携带）。 */
  series: { date: string; total_value: string }[]
  portfolios: {
    portfolio_strategy_id: number
    /** 成员初始资金（用于成员净值归一）。旧版聚合可能缺省。 */
    initial_capital?: string
    final_value: string
    trades_count: number
    snapshots_count: number
    /** 成员对齐全局日期轴的市值曲线；首次快照前为 null。旧版聚合无此字段。 */
    series?: { date: string; total_value: string | null }[]
  }[]
}

export async function getBacktestRunGroupAggregate(groupId: number) {
  const res = await api.get<ApiResponse<Partial<BacktestRunGroupAggregate>>>(
    `/backtest/run-groups/${groupId}/aggregate`)
  return res.data.data
}

export interface BacktestRunGroupCancelResult {
  group_id: number
  status: string
  running_members: number[]
  cancel_requested: number[]
  all_batch: boolean
}

/** 组级取消：取消组内任一成员即中止整批（成员共享取消事件）。 */
export async function cancelBacktestRunGroup(groupId: number) {
  const res = await api.post<ApiResponse<BacktestRunGroupCancelResult>>(
    `/backtest/run-groups/${groupId}/cancel`, {})
  return res.data.data
}

/** 删除多组合回测批：同时删除组内全部成员回测记录（运行中 409）。 */
export async function deleteBacktestRunGroup(groupId: number) {
  const res = await api.delete<ApiResponse<null>>(`/backtest/run-groups/${groupId}`)
  return res.data.data
}

// ---------------------------------------------------------------------------
// 现金出口（0021 C4，只读影子；未验证一律 OUTLET_NOT_VERIFIED）
// ---------------------------------------------------------------------------

export interface CashOutletItem {
  id: number
  code: string
  name: string
  category: string
  channel: string
  channel_order_enabled: boolean
  yield_source: string | null
  yield_freq: string | null
  yield_history_days: number | null
  liquidity: string
  term_days: number | null
  settlement_max_days: number
  holiday_postpone: boolean
  min_amount: string | null
  max_single_amount: string | null
  max_daily_amount: string | null
  min_increment: string | null
  redeemable_early: boolean
  early_redeem_penalty: string | null
  auto_mature_return: boolean
  fast_redeem_limit: string | null
  risk_level: string | null
  principal_guaranteed: boolean
  arrival_buffer_days: number
  inflow_certainty: string | null
  verified: boolean
  verified_at: string | null
  verify_amount: string | null
  verify_result: string | null
  verify_expires_at: string | null
  status: string
  notes: string | null
  created_at: string | null
  updated_at: string | null
}

export interface CashOutletCheck {
  code: string
  name: string
  state: 'pass' | 'warn' | 'fail'
  detail: string
}

export interface CashOutletEvaluation {
  enabled?: boolean
  version: string
  outlet_id: number
  code: string
  name: string
  status: 'READY' | 'BLOCKED'
  codes: string[]
  checks: CashOutletCheck[]
  warnings: string[]
  yield_backtestable: boolean
  needed_amount: string | null
  need_date: string | null
  decided_at: string
}

export async function listCashOutlets(params?: { category?: string; status?: string }) {
  const res = await api.get<ApiResponse<{ enabled: boolean; items?: CashOutletItem[]; status?: string }>>(
    '/capital/outlets', { params })
  return res.data.data
}

export async function registerCashOutlet(payload: {
  code: string
  name?: string
  category?: string
  channel?: string
  channel_order_enabled?: boolean
  liquidity?: string
  term_days?: number
  risk_level?: string
  inflow_certainty?: string
  notes?: string
}) {
  const res = await api.post<ApiResponse<{
    enabled: boolean; item: CashOutletItem; warnings?: string[]
  }>>('/capital/outlets/register', payload)
  return res.data.data
}

export async function evaluateCashOutlet(
  outletId: number, payload: { need_date?: string; required_amount?: string } = {},
) {
  const res = await api.post<ApiResponse<CashOutletEvaluation>>(
    `/capital/outlets/${outletId}/evaluate`, payload)
  return res.data.data
}

export async function getCashOutlet(outletId: number) {
  const res = await api.get<ApiResponse<{ enabled: boolean; item: CashOutletItem }>>(
    `/capital/outlets/${outletId}`)
  return res.data.data
}

/** 只改配置：不产生台账、不影响已有验证证据以外的状态。 */
export type CashOutletUpdatePayload = Partial<{
  name: string
  category: string
  channel: string
  channel_order_enabled: boolean
  liquidity: string
  term_days: number
  settlement_max_days: number
  min_amount: string
  max_single_amount: string
  max_daily_amount: string
  min_increment: string
  risk_level: string
  inflow_certainty: string
  status: string
  notes: string
}>

export async function updateCashOutlet(outletId: number, payload: CashOutletUpdatePayload) {
  const res = await api.put<ApiResponse<{ enabled: boolean; item: CashOutletItem }>>(
    `/capital/outlets/${outletId}`, payload)
  return res.data.data
}

/** C8 通道验证证据登记：只记录小额实盘结果，不发起任何交易。 */
export async function verifyCashOutlet(
  outletId: number,
  payload: { amount: string; result: string; valid_days?: number; verified_at?: string },
) {
  const res = await api.post<ApiResponse<{ enabled: boolean; item: CashOutletItem }>>(
    `/capital/outlets/${outletId}/verify`, payload)
  return res.data.data
}

// 0021 G4：现金出口执行台账（只记账，不划转、不改策略归因）
export interface CashOutletOp {
  id: number
  outlet_id: number
  live_session_id: number | null
  mode: string
  amount: string
  status: string
  idempotency_key: string | null
  executed_at: string | null
  expected_return_date: string | null
  returned_at: string | null
  principal_returned: string | null
  yield_amount: string
  shortfall_amount: string
  shortfall_reason: string | null
  approved_by: string | null
  notes: string | null
  created_at: string | null
}

export interface CashOutletOpsSummary {
  outstanding_principal: string
  returned_principal: string
  yield_contribution: string
  shortfall_total: string
  pending_count: number
  executed_count: number
  returned_count: number
}

export interface CashOutletOpsList {
  enabled?: boolean
  items: CashOutletOp[]
  summary: CashOutletOpsSummary
}

export async function listCashOutletOps(params?: {
  outlet_id?: number; live_session_id?: number; status?: string; limit?: number
}) {
  const res = await api.get<ApiResponse<CashOutletOpsList | { enabled: boolean }>>(
    '/capital/outlet-ops', { params })
  return res.data.data
}

export async function createCashOutletOp(payload: {
  outlet_id: number; amount: string; mode?: string
  live_session_id?: number; need_date?: string
  idempotency_key?: string; notes?: string
}) {
  const res = await api.post<ApiResponse<CashOutletOp & { auto?: boolean; auto_blocked_reasons?: string[] }>>(
    '/capital/outlet-ops', payload)
  return res.data.data
}

export async function confirmCashOutletOp(opId: number, approvedBy: string) {
  const res = await api.post<ApiResponse<CashOutletOp>>(
    `/capital/outlet-ops/${opId}/confirm`, { approved_by: approvedBy })
  return res.data.data
}

export async function rejectCashOutletOp(opId: number, reason: string) {
  const res = await api.post<ApiResponse<CashOutletOp>>(
    `/capital/outlet-ops/${opId}/reject`, { reason })
  return res.data.data
}

export async function returnCashOutletOp(
  opId: number,
  payload: { principal_returned: string; yield_amount?: string; shortfall_reason?: string },
) {
  const res = await api.post<ApiResponse<CashOutletOp>>(
    `/capital/outlet-ops/${opId}/return`, payload)
  return res.data.data
}

export async function reconcileCashOutletOps() {
  const res = await api.get<ApiResponse<Record<string, unknown>>>(
    '/capital/outlet-ops/reconcile')
  return res.data.data
}

// G4 只读核对：台账在途本金 vs 实盘会话最新账户可用现金快照（不下单、不划转）
export async function reconcileCashOutletAccount(liveSessionId: number) {
  const res = await api.get<ApiResponse<Record<string, unknown>>>(
    '/capital/outlet-ops/reconcile-account',
    { params: { live_session_id: liveSessionId } })
  return res.data.data
}

// 0021 C2：历史利用率分位（只读，可复算）
export interface CapitalUtilizationSeriesPoint {
  date: string | null
  utilization: string
  equity?: string | null
  drawdown?: string | null
}

export interface CapitalUtilizationStats {
  enabled?: boolean
  status: string
  samples: number
  window: number
  u_mean: string | null
  u_p50: string | null
  u_p90: string | null
  u_p95: string | null
  u_max: string | null
  u_min: string | null
  u_current: string | null
  excluded: Record<string, number>
  degraded: string[]
  reasons: string[]
  series?: CapitalUtilizationSeriesPoint[]
  source: string
  portfolio_id: number
  record_id: number | null
  session_id: number | null
}

export async function getCapitalUtilization(params: {
  portfolio_id: number
  source?: 'backtest' | 'live'
  record_id?: number
  window?: number
}) {
  const res = await api.get<ApiResponse<CapitalUtilizationStats>>(
    '/capital/utilization', { params })
  return res.data.data
}

// ---------------- TQ 通道闸（tq_gate，GET /system/tdx-gate） ----------------
// 通达信单机只能一个实例：实盘(P0)/实盘辅助(P1)/后台重任务(P2) 在 TQ 调用层统一排队。
// 前端据此把回测类按钮置灰，并显示「实盘优先，XX 后可用」。
export interface TdxGatePolicy {
  now: string
  trading_day: boolean
  /** 是否有运行中的实盘引擎；false 时后端不做时段限制（window=no_live_engine） */
  live_running?: boolean
  window: string
  override: boolean
  protected: boolean
  p1_allowed: boolean
  p2_allowed: boolean
  p2_quota_active: boolean
  p1_quota_active: boolean
  next_p2_open_at: string | null
}

export interface TdxGateStatus {
  enabled: boolean
  config?: { override_max_minutes?: number; [key: string]: unknown }
  policy: TdxGatePolicy
  override: {
    minutes: number
    reason: string
    operator: string
    started_at: string
    expires_at: string
    active: boolean
  } | null
  channel_held: boolean
  stats: Record<string, unknown>
}

export async function getTdxGateStatus() {
  const res = await api.get<ApiResponse<TdxGateStatus>>('/system/tdx-gate')
  return res.data.data
}

export async function setTdxGateOverride(req: {
  confirm: boolean
  reason: string
  minutes?: number
  operator?: string
}) {
  const res = await api.post<ApiResponse<{ override: unknown; decision_event_id: number | null }>>(
    '/system/tdx-gate/override', req)
  return res.data.data
}

export async function clearTdxGateOverride(reason?: string) {
  const res = await api.post<ApiResponse<{ cleared: boolean; decision_event_id: number | null }>>(
    '/system/tdx-gate/override/clear', { reason })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 条件选股（/api/selection）— 方案 / 版本 / 字段字典 / 宽库状态 / GP16
// ---------------------------------------------------------------------------

export interface SelectionFieldSpec {
  key: string
  source: string
  column: string
  unit: string
  zero_is_missing: boolean
  pit_safe: boolean
  pools: string[]
  note: string
}

export interface SelectionMeta {
  field_set_version: string
  pools: string[]
  industry_prefix: string
  industry_pools?: SelectionIndustryPool[]
  industry_membership?: Record<string, number>
  scorable_fields: string[]
  fields: SelectionFieldSpec[]
}

export interface SelectionIndustryPool {
  key: string
  code: string
  label: string
  kind: 'l1' | 'l2'
  l1: string | null
  l2_tag: string | null
  group_only: boolean
  no_truncate: boolean
  top_n: number
}

export interface SelectionSchemeItem {
  id: number
  code: string
  name: string
  pool_key: string
  description: string | null
  status: string
  latest_version: number | null
  latest_status: string | null
}

export interface SelectionVersionItem {
  id: number
  scheme_id: number
  version: number
  spec: SelectionSpec
  spec_hash: string
  field_set_version: string
  field_fingerprint: string
  weight_sum: number | null
  uncalibrated: boolean
  status: string
  note: string | null
  created_at: string | null
}

export interface SelectionSchemeDetail extends SelectionSchemeItem {
  versions: SelectionVersionItem[]
}

export interface WideDbTableInfo {
  name: string
  columns: number
  has_rows: boolean
  rows_estimate: number | null
}

export interface WideDbStatus {
  path: string
  ready: boolean
  readonly: boolean
  size_mb: number | null
  tables: WideDbTableInfo[]
  error: string | null
}

export async function getSelectionMeta() {
  const res = await api.get<ApiResponse<SelectionMeta>>('/selection/meta')
  return res.data.data
}

export async function getSelectionSchemes(includeArchived = false) {
  const res = await api.get<ApiResponse<SelectionSchemeItem[]>>('/selection/schemes', {
    params: { include_archived: includeArchived },
  })
  return res.data.data
}

export async function createSelectionScheme(req: {
  code: string; name: string; pool_key: string; description?: string
}) {
  const res = await api.post<ApiResponse<{ id: number; code: string; name: string }>>(
    '/selection/schemes', req)
  return res.data.data
}

export async function getSelectionScheme(id: number) {
  const res = await api.get<ApiResponse<SelectionSchemeDetail>>(`/selection/schemes/${id}`)
  return res.data.data
}

/** 方案元信息编辑（名称/描述/启用状态）；修订版本仍通过版本接口新建，历史不可改写。 */
export async function updateSelectionScheme(
  id: number,
  req: { name?: string; description?: string; status?: 'active' | 'archived' },
) {
  const res = await api.put<ApiResponse<{
    id: number; name: string; pool_key: string; status: string
  }>>(`/selection/schemes/${id}`, req)
  return res.data.data
}

/** 方案版本历史（新→旧）；用于独立刷新/回看，回滚目标通过 activateSelectionVersion 启用。 */
export async function getSelectionSchemeVersions(schemeId: number) {
  const res = await api.get<ApiResponse<SelectionVersionItem[]>>(
    `/selection/schemes/${schemeId}/versions`)
  return res.data.data
}

export async function createSelectionVersion(
  schemeId: number,
  req: { spec: SelectionSpec; note?: string; uncalibrated?: boolean },
) {
  const res = await api.post<ApiResponse<SelectionVersionItem>>(
    `/selection/schemes/${schemeId}/versions`, req)
  return res.data.data
}

export async function activateSelectionVersion(schemeId: number, versionId: number) {
  const res = await api.post<ApiResponse<SelectionVersionItem>>(
    `/selection/schemes/${schemeId}/versions/${versionId}/activate`)
  return res.data.data
}

export async function getSelectionWideDbStatus() {
  const res = await api.get<ApiResponse<WideDbStatus>>('/selection/wide-db/status')
  return res.data.data
}

export async function ingestSelectionGp(day: string, codes?: string[]) {
  const res = await api.post<ApiResponse<{
    requested: number; written: number; as_of: string
  }>>('/selection/gp/ingest', { day, codes })
  return res.data.data
}

export async function getSelectionGpAudit(day: string, thresholdPct = 5) {
  const res = await api.get<ApiResponse<Record<string, unknown>>>('/selection/gp/audit', {
    params: { day, threshold_pct: thresholdPct },
  })
  return res.data.data
}

// --- 运行 / 快照 / 发布 / 导入仓 -------------------------------------------

/** 方案参数树（与后端 spec_json 一一对应）。 */
export interface SelectionSpec {
  pool_key: string
  weights: Record<string, number>
  weights_hist?: Record<string, number>
  gates?: Record<string, number>
  track?: 'both' | 'forward' | 'historical'
  top_n?: number
  fields?: string[]
  /** PE 处理口径：strict=PE<=0 全挡；loss_discount=亏损股进候选但按亏损幅度降权 */
  pe_mode?: 'strict' | 'loss_discount'
}

export interface SelectionStats {
  pool_key?: string
  universe?: number
  universe_total?: number
  gate_passed?: number
  eligible?: number
  selected?: number
  top_n?: number
  top_n_total?: number
  track_mode?: string | null
  gate_drops?: Record<string, number>
  factor_coverage?: Record<string, number>
  /** 逐轨（forward/historical 或行业池标签）的可打分/配额/入选只数 */
  tracks?: Record<string, { eligible: number; selected: number; quota?: number }>
  /** 行业池：top_n 截断后是否真的截断（false=全量入选） */
  truncated?: boolean
  /** 行业池元信息（仅行业池池型有值） */
  sector_pool?: {
    key: string
    label: string
    kind: 'l1' | 'l2'
    group_only: boolean
    no_truncate: boolean
    truncated: boolean
    member_count: number
    universe_total: number
  } | null
  /** 本次生效的附加闸门（min_div_streak / max_payout 等） */
  extra_gates?: Record<string, number>
  pe_mode_by_track?: Record<string, string>
  financial_exempt?: boolean
  pit_mode?: string
  factors_dropped?: string[]
  neutralization?: { applied?: boolean; method?: string; reason?: string }
  high_corr_pairs?: { a: string; b: string; spearman: number }[]
  corr_threshold?: number
  rows_kept?: number
  rows_dropped_detail?: number
  rows_dropped_detail_omitted?: number
  rows_total?: number
  capped?: boolean
  pe_mode?: string
  loss_candidates?: number
  loss_selected?: number
}

export interface SelectionQuality {
  field_set_version?: string
  field_fingerprint?: string
  fields?: string[]
  warehouse_as_of?: string
  warehouse_imported_at?: string | null
  is_financial_source?: string
  valuation_source?: string
  kline_source?: string
  missing_policy?: string
  survivorship?: string
  uncalibrated?: string
  notes?: string[]
  factor_validation?: {
    available?: boolean
    reason?: string
    as_of?: string
    n_periods?: number
    horizon_days?: number
    factors?: Record<string, {
      n_periods?: number
      insufficient?: boolean
      reason?: string
      mean_ic?: number
      icir?: number | null
      positive_ratio?: number
      monotonic?: boolean
      monotonic_rho?: number | null
      quintile_means_pct?: (number | null)[]
    }>
    unvalidated_used?: string[]
  }
}

export interface SelectionStockRow {
  code: string
  name: string | null
  sector: string | null
  track: string | null
  score: number | null
  coverage: number | null
  rank: number | null
  selected: boolean
  exclude_reason: string | null
  gate: string | null
  pool_key?: string
  factors?: Record<string, number>
  pcts?: Record<string, number>
  raw_pcts?: Record<string, number>
  explain?: {
    factor: string
    value: number
    pct: number
    weight: number
    contribution: number
  }[]
}

export interface SelectionRunItem {
  id: number
  scheme_version_id: number
  scheme_id: number | null
  scheme_code: string | null
  scheme_name: string | null
  pool_key: string | null
  version: number | null
  as_of: string | null
  status: string
  stock_count: number
  params_hash: string | null
  error: string | null
  started_at: string | null
  finished_at: string | null
  created_at: string | null
  snapshot_id: number | null
  frozen: boolean
  published_pool_id: number | null
}

export interface SelectionRunDetail extends SelectionRunItem {
  stats?: SelectionStats
  quality?: SelectionQuality
  stocks?: SelectionStockRow[]
}

export interface SelectionSkippedItem {
  scheme_id: number
  scheme_code: string
  scheme_name: string
  pool_key: string
  status: string
  error: string
  as_of: string
}

export interface SelectionRunResult {
  as_of: string
  warehouse_as_of: string | null
  runs: SelectionRunItem[]
  skipped: SelectionSkippedItem[]
}

export interface SelectionSnapshotItem {
  id: number
  run_id: number
  scheme_version_id: number
  scheme_id: number | null
  scheme_code: string | null
  scheme_name: string | null
  pool_key: string | null
  version: number | null
  as_of: string | null
  fingerprint: string
  field_set_version: string
  spec_hash: string
  config_fingerprint: string
  frozen: boolean
  published_pool_id: number | null
  published_pool_code: string | null
  published_pool_name: string | null
  stock_count: number | null
  stats: SelectionStats
  quality: SelectionQuality
  created_at: string | null
}

export interface SelectionSnapshotDetail extends SelectionSnapshotItem {
  stocks?: SelectionStockRow[]
}

export interface SelectionWarehouseCounts {
  universe?: number
  fin?: number
  dividend?: number
  kline?: number
  gp16?: number
  more_info?: number
  stock_info?: number
  go?: number
  gp?: number
  sector_missing?: number
  is_financial_marked?: number
  fin_history_lt8?: number
  notes?: string[]
}

export interface SelectionDataStatus {
  ready: boolean
  message?: string
  as_of?: string
  imported_at?: string | null
  source_path?: string
  source_size_mb?: number | null
  stale_days?: number
  /** 是否超过陈旧阈值（后端 WAREHOUSE_STALE_DAYS），进 /health 与自检同一口径 */
  stale_risk?: boolean
  stale_threshold_days?: number
  needs_recalc?: boolean
  fin_max_tag?: string | null
  /** 关键列空值率（0~1）：整列为空时选股照跑但因子已失效 */
  column_null_rates?: Record<string, { null: number; rate: number }>
  stock_count?: number
  fin_count?: number
  dividend_count?: number
  counts?: SelectionWarehouseCounts
  wide_db?: WideDbStatus | null
}

export interface SelectionImportResult {
  as_of: string
  source_path: string
  counts: SelectionWarehouseCounts
  imported_at: string
}

export async function seedSelectionSchemes() {
  const res = await api.post<ApiResponse<{ created: number }>>('/selection/schemes/seed')
  return res.data.data
}

export async function getSelectionDefaults() {
  const res = await api.get<ApiResponse<Record<string, SelectionSpec>>>('/selection/defaults')
  return res.data.data
}

export async function getSelectionDataStatus() {
  const res = await api.get<ApiResponse<SelectionDataStatus>>('/selection/data-status')
  return res.data.data
}

export async function importSelectionWarehouse() {
  const res = await api.post<ApiResponse<SelectionImportResult>>('/selection/warehouse/import')
  return res.data.data
}

// 内置宽库构建（阶段二）：增量默认，full 仅灾备
export interface SelectionBuildPhase {
  phase: string
  batches: number
  done_batches: number
  failed_batches: number
  running_batches: number
  rows_done: number
  errors: string[]
  percent: number
}

export interface SelectionBuildStatus {
  ready: boolean
  as_of: string | null
  source_path: string | null
  imported_at: string | null
  stock_count: number
  fin_count: number
  dividend_count: number
  counts: {
    stock_count: number
    fin_count: number
    dividend_count: number
    daily_count: number
  }
  daily: { min_date: string | null; max_date: string | null; rows: number }
  running: boolean
  run_id: string
  latest_run_id: string | null
  phases: SelectionBuildPhase[]
  last_build: Record<string, any>
}

export async function getSelectionBuildStatus() {
  const res = await api.get<ApiResponse<SelectionBuildStatus>>(
    '/selection/warehouse/build/status')
  return res.data.data
}

// TQ 全量财务字段目录与按需取数（只读，不写宽库、不改打分）
export interface TqFinanceSourceSpec {
  api: string
  field_family: 'fn' | 'go' | 'gp'
  label: string
  pit_safe: boolean
  params: string[]
  note: string
  catalog_key: string
}

export interface TqFinanceCatalog {
  version: string | null
  source_manual: string | null
  counts: Record<string, number>
  total: number
  builtin_used: Record<string, string[]>
  builtin_covered: Record<string, number>
  sources: Record<string, TqFinanceSourceSpec>
  matches?: { family: string; code: string; name: string; type: string }[]
}

export interface TqFinanceFetchResult {
  ok: boolean
  source: string
  api: string
  fields: string[]
  requested: number
  covered?: number
  coverage?: number
  missing_codes?: string[]
  missing_count?: number
  row_count?: number
  columns?: string[]
  rows?: Record<string, unknown>[]
  preview_truncated?: boolean
  truncated_codes?: boolean
  elapsed_seconds?: number
  error?: string
}

export async function getSelectionTqFinanceCatalog(keyword = '', family = '') {
  const res = await api.get<ApiResponse<TqFinanceCatalog>>(
    '/selection/tq-finance/catalog', { params: { keyword, family, limit: 60 } })
  return res.data.data
}

export async function fetchSelectionTqFinance(req: {
  source: string
  codes: string[]
  fields: string[]
  start_time?: string
  end_time?: string
  report_type?: string
  year?: number
  mmdd?: number
}) {
  const res = await api.post<ApiResponse<TqFinanceFetchResult>>(
    '/selection/tq-finance/fetch', req)
  return res.data.data
}

export async function startSelectionBuild(
  req: { mode?: 'incremental' | 'full'; as_of?: string; daily_start?: string } = {},
) {
  const res = await api.post<ApiResponse<{
    status: string; running: boolean; run_id: string; mode?: string
  }>>('/selection/warehouse/build', req)
  return res.data.data
}

export async function createSelectionRuns(req: { as_of?: string; scheme_ids?: number[] } = {}) {
  const res = await api.post<ApiResponse<SelectionRunResult>>('/selection/runs', req)
  return res.data.data
}

export async function getSelectionRuns(limit = 50, schemeId?: number) {
  const res = await api.get<ApiResponse<SelectionRunItem[]>>('/selection/runs', {
    params: { limit, scheme_id: schemeId },
  })
  return res.data.data
}

export async function getSelectionRun(
  runId: number,
  opts: { includeStocks?: boolean; selectedOnly?: boolean; limit?: number } = {},
) {
  const res = await api.get<ApiResponse<SelectionRunDetail>>(`/selection/runs/${runId}`, {
    params: {
      include_stocks: opts.includeStocks ?? true,
      selected_only: opts.selectedOnly ?? false,
      limit: opts.limit ?? 500,
    },
  })
  return res.data.data
}

export async function getSelectionSnapshots(limit = 50) {
  const res = await api.get<ApiResponse<SelectionSnapshotItem[]>>('/selection/snapshots', {
    params: { limit },
  })
  return res.data.data
}

export async function getSelectionSnapshot(
  snapshotId: number,
  opts: { includeStocks?: boolean; selectedOnly?: boolean; limit?: number } = {},
) {
  const res = await api.get<ApiResponse<SelectionSnapshotDetail>>(
    `/selection/snapshots/${snapshotId}`, {
      params: {
        include_stocks: opts.includeStocks ?? false,
        selected_only: opts.selectedOnly ?? true,
        limit: opts.limit ?? 500,
      },
    })
  return res.data.data
}

export async function freezeSelectionSnapshot(snapshotId: number) {
  const res = await api.post<ApiResponse<SelectionSnapshotItem>>(
    `/selection/snapshots/${snapshotId}/freeze`)
  return res.data.data
}

export async function publishSelectionSnapshot(
  snapshotId: number,
  req: { code?: string; name?: string; series?: boolean } = {},
) {
  const res = await api.post<ApiResponse<{
    snapshot_id: number
    pool_id: number
    pool_code: string
    pool_name: string
    stock_count: number
    kind?: string
  }>>(`/selection/snapshots/${snapshotId}/publish`, req)
  return res.data.data
}

export interface SelectionDeliverItem {
  run_id: number
  snapshot_id: number
  pool_key: string
  scheme_name: string
  stock_count: number
  version_pool: { pool_id: number; pool_code: string; pool_name: string }
  series_pool: { pool_id: number; pool_code: string; pool_name: string }
}

export interface SelectionDeliverResult extends SelectionRunResult {
  delivered: SelectionDeliverItem[]
}

export async function deliverSelection(asOf?: string) {
  const res = await api.post<ApiResponse<SelectionDeliverResult>>(
    '/selection/deliver', { as_of: asOf })
  return res.data.data
}

export interface SelectionPoolItem {
  pool_id: number
  code: string
  name: string
  kind: 'series' | 'version'
  snapshot_id: number | null
  as_of: string | null
  frozen: boolean
  stock_count: number
  // PIT 区间条数：有 membership 按 membership，否则用回放补建的区间
  interval_count: number
  // 仅 stock_pool_memberships 的条数（与 interval_count 分开口径）
  membership_count: number
  synced_at: string | null
}

export interface SelectionPoolResolve {
  pool_id: number
  code: string
  kind: string
  day: string
  available: boolean
  covered: boolean
  codes: string[]
  source: string
  note: string | null
}

export interface SelectionSessionBindingItem {
  portfolio_strategy_id: number
  portfolio_name: string
  stock_pool_id: number | null
  pool_code: string | null
  pool_kind: string | null
  snapshot_id: number | null
  as_of: string | null
  frozen: boolean | null
  pool_pit_enabled: boolean
  // 同风格最新一期版本池：stale=true 表示会话还挂着旧一期，可换池
  latest_version_pool_id?: number | null
  latest_version_code?: string | null
  latest_version_as_of?: string | null
  latest_version_stale?: boolean
}

export interface SelectionSessionBinding {
  session_id: number
  session_name: string
  items: SelectionSessionBindingItem[]
}

export interface SelectionBindResult {
  session_id: number
  session_name: string
  pool_id: number
  pool_code: string
  pool_name: string
  snapshot_id: number | null
  as_of: string | null
  frozen: boolean | null
  stock_count: number
  portfolios: { portfolio_strategy_id: number; stock_pool_id: number | null; pool_pit_enabled: boolean }[]
}

export interface SelectionFactorValidation {
  available: boolean
  reason?: string
  as_of?: string
  horizon_days?: number
  step_days?: number
  n_periods?: number
  computed_at?: string
  factors?: Record<string, {
    n_periods?: number
    insufficient?: boolean
    reason?: string
    mean_ic?: number
    ic_std?: number
    icir?: number | null
    positive_ratio?: number
    quintile_means_pct?: (number | null)[]
    monotonic_rho?: number | null
    monotonic?: boolean
  }>
  unvalidated?: Record<string, string>
  method?: Record<string, string>
}

export async function getSelectionPools() {
  const res = await api.get<ApiResponse<SelectionPoolItem[]>>('/selection/pools')
  return res.data.data
}

export async function resolveSelectionPool(poolId: number, day?: string) {
  const res = await api.get<ApiResponse<SelectionPoolResolve>>(
    `/selection/pools/${poolId}/resolve`, { params: { day } })
  return res.data.data
}

export interface PushTdxBlock {
  pool_code: string
  block_code: string
  name: string
  requested: number
  verified: number
  status: 'ok' | 'partial' | 'skipped_empty'
}

export interface PushTdxResult {
  blocks: PushTdxBlock[]
  blocks_written: number
  blocks_partial: number
  blocks_skipped: number
  stocks_written: number
  target_dir: string
  target_files: string[]
  backup_dir: string
}

export async function pushSelectionPoolsToTdx(params: { pool_codes?: string[]; all_series?: boolean }) {
  const res = await api.post<ApiResponse<PushTdxResult>>('/selection/push-tdx', params)
  return res.data.data
}

export async function getSelectionSessionBinding(sessionId: number) {
  const res = await api.get<ApiResponse<SelectionSessionBinding>>(
    `/selection/sessions/${sessionId}/binding`)
  return res.data.data
}

export async function bindSelectionSession(
  sessionId: number,
  req: { pool_id?: number; snapshot_id?: number },
) {
  const res = await api.post<ApiResponse<SelectionBindResult>>(
    `/selection/sessions/${sessionId}/bind`, req)
  return res.data.data
}

export async function unbindSelectionSession(
  sessionId: number,
  bindings: SelectionBindResult['portfolios'],
) {
  const res = await api.post<ApiResponse<{ session_id: number; restored: unknown[] }>>(
    `/selection/sessions/${sessionId}/unbind`, { bindings })
  return res.data.data
}

export async function getSelectionFactorValidation() {
  const res = await api.get<ApiResponse<SelectionFactorValidation>>(
    '/selection/factor-validation')
  return res.data.data
}
/** 只读重算预览：不覆盖导入期冻结的验证行。 */
export async function recomputeSelectionFactorValidation(asOf?: string) {
  const res = await api.post<ApiResponse<Record<string, unknown>>>(
    '/selection/factor-validation/recompute', { as_of: asOf || null })
  return res.data.data
}

export interface SelectionFormulaSignal {
  signal_name: string
  signal_type: string
  trigger_value: string
}

export interface SelectionFormulaItem {
  formula_id: number
  name: string
  engine: string
  signals: SelectionFormulaSignal[]
  open_signals: string[]
}

export interface SelectionRecallMissed {
  code: string
  cause: string
  forward_return_pct: number | null
  horizon_days: number
  rank?: number | null
  score?: number | null
  raw_pcts?: Record<string, number>
  top_factors?: Array<{
    factor: string
    pct?: number
    weight?: number
    contribution?: number
  }>
  last_fire?: string | null
  note?: string
}

export interface SelectionPoolRecall {
  snapshot_id: number
  as_of: string
  formula: { id: number; name: string; engine: string; open_signals: Record<string, number> }
  horizon_days: number
  signal_window_days?: number
  universe_size: number
  pool_size: number
  formula_selected_market: number
  formula_selected_pool: number
  recall: number | null
  in_pool_hit: string[]
  missed_count: number
  cause_counts: Record<string, number>
  missed: SelectionRecallMissed[]
  eval_error_count: number
  eval_error_sample: string[]
  method: string
  notes: string[]
  computed_at: string
  cached?: boolean
}

export interface SelectionPoolRecallSummary {
  id: number
  as_of: string
  snapshot_id: number
  formula_id: number
  horizon_days: number
  recall: number | null
  formula_selected_market: number | null
  formula_selected_pool: number | null
  missed_count: number | null
  cause_counts: Record<string, number>
  computed_at: string | null
}

export async function getSelectionFormulas() {
  const res = await api.get<ApiResponse<SelectionFormulaItem[]>>('/selection/formulas')
  return res.data.data
}

export async function computeSelectionRecall(req: {
  snapshot_id: number
  formula_id: number
  horizon_days?: number
  signal_window_days?: number
  refresh?: boolean
}) {
  const res = await api.post<ApiResponse<SelectionPoolRecall>>('/selection/pool-recall', req)
  return res.data.data
}

export async function getSelectionRecalls(snapshotId?: number) {
  const res = await api.get<ApiResponse<SelectionPoolRecallSummary[]>>(
    '/selection/pool-recall', { params: { snapshot_id: snapshotId } })
  return res.data.data
}

// ---- 选股：运维/补数入口（2026-12-05；只读查询 + 需确认的写操作）----
export async function getSelectionAsOf(day: string, poolKey?: string, includeCodes = true) {
  const res = await api.get<ApiResponse<Record<string, unknown>>>('/selection/asof', {
    params: { day, pool_key: poolKey || undefined, include_codes: includeCodes },
  })
  return res.data.data
}
export async function getSelectionGpSnapshots(start?: string, end?: string, codes?: string) {
  const res = await api.get<ApiResponse<unknown[]>>('/selection/gp/snapshots', {
    params: { start: start || undefined, end: end || undefined, codes: codes || undefined },
  })
  return res.data.data
}
export async function recomputeSelectionSchemes(day: string, force = false) {
  const res = await api.post<ApiResponse<Record<string, unknown>>>('/selection/recompute', {
    as_of: day, force,
  })
  return res.data.data
}
export async function rebuildSelectionIntervals() {
  const res = await api.post<ApiResponse<Record<string, unknown>>>('/selection/replay/intervals')
  return res.data.data
}

// ==================== 全平台审计补齐（2026-11-28） ====================

// ---- D3 风控参数待生效队列 ----
export interface PendingChange {
  id: number
  session_id: number
  portfolio_strategy_id: number | null
  changes: Record<string, unknown>
  status: string
  created_at: string
}
export async function listPendingChanges(sessionId: number) {
  const res = await api.get<ApiResponse<{ items: PendingChange[] }>>(
    `/live/sessions/${sessionId}/pending-changes`)
  return res.data.data
}
export async function discardPendingChange(sessionId: number, changeId: number) {
  const res = await api.delete<ApiResponse<null>>(
    `/live/sessions/${sessionId}/pending-changes/${changeId}`)
  return res.data.data
}

// ---- N1 多组合回测（与运行组统一类型，旧 RunGroupSummary/Detail 已移除） ----
export interface MultiBacktestRequestPayload extends SqrtCapacityParams {
  portfolio_strategy_ids: number[]
  name?: string
  start_date: string
  end_date: string
  dividend_mode?: 'front' | 'back' | 'dual' | 'exact'
  evaluation_profile?: 'absolute' | 'relative'
  daily_loss_basis?: 'equity' | 'initial'
  market_gate_enabled?: boolean
  execution_profile?: 'legacy' | 'realistic'
  partial_fill_enabled?: boolean
  first_bar_no_fill?: boolean
  capacity_model?: 'linear' | 'sqrt'
  capacity_impact_k?: number
  liquidity_caliber?: 'same_day_bar' | 'prev5d_avg'
  slippage_caliber?: 'same_day_bar' | 'prev5d_avg'
  limit_fill_enabled?: boolean
  industry_settings?: Record<string, unknown>
  stochastic_slippage_bps?: number
  stochastic_seed?: number
  capital_pool_plan?: Record<string, unknown> | null
  pairing_plan_id?: number | null
  /** 时点股票池三态覆盖：不传=跟随各组合；true=强制开；false=强制关。 */
  pool_pit_enabled?: boolean
  /** 回测退出模式（run 级，注入每个组合的每个策略；缺省 live）。 */
  exit_mode?: 'live' | 'signal' | 'trailing' | 'hybrid'
  /** 最长持有交易日：signal/hybrid 必填正整数。 */
  time_stop_bars?: number
}
export interface MultiBacktestResult {
  run_group_id: number
  records: {
    portfolio_strategy_id: number
    record_id: number
    trades_count: number
    snapshots_count: number
  }[]
  aggregate: BacktestRunGroupAggregate | null
  canceled?: boolean
}
export async function runMultiBacktest(req: MultiBacktestRequestPayload) {
  // 多组合回测同步运行可达 5–15 分钟，超时 30 分钟（与单组合回测同等待遇）
  const res = await api.post<ApiResponse<MultiBacktestResult>>(
    '/backtest/run-multi', req, { timeout: 1800000 })
  return res.data.data
}

// ---- 公司行为诊断 + 批量 ----
/** 审计诊断范围：留空 = 后端自动范围（同同步：池1 ∪ 回测池 ∪ 会话最新持仓）。 */
export interface CAAuditScope {
  codes?: string[]
  pool_ids?: number[]
  start?: string
  end?: string
  lookback_days?: number
  dry_run?: boolean
}
export interface CAAuditResult {
  enabled?: boolean
  skipped?: boolean
  reason?: string
  /** 本次请求/实际扫描票数（后端字段：requested / scanned） */
  requested?: number
  scanned?: number
  breakpoints?: number
  matched?: number
  unverified?: number
  written?: number
  resolved?: number
  /** 发现的问题清单（后端字段 diagnostics；旧口径 issues） */
  diagnostics?: Array<Record<string, unknown>>
  codes_checked?: number
  issues?: Array<Record<string, unknown>>
  scope?: {
    pool_ids?: number[]
    pool_counts?: Record<string, number>
    holdings?: number
  }
}
export async function getCADiagnostics(scope: CAAuditScope = {}) {
  const { dry_run, ...rest } = scope
  const body: Record<string, unknown> = { ...rest, dry_run: dry_run !== false }
  const res = await api.post<ApiResponse<CAAuditResult>>(
    '/corporate-actions/audit', body)
  return res.data.data
}
export async function batchCorporateActions(rows: Array<Record<string, unknown>>) {
  // 后端 BatchReq 字段是 items（main/core/api/corporate_actions.py），返回 {created}
  const res = await api.post<ApiResponse<{ created: number }>>(
    '/corporate-actions/batch', { items: rows })
  return res.data.data
}

// ---- 选股：行业归属刷新 ----
export async function refreshIndustry() {
  const res = await api.post<ApiResponse<{ added: number }>>('/selection/industry/refresh')
  return res.data.data
}

// ---- 选股：历史回放 ----
export interface ReplayStartResp {
  started: boolean
  job_id: string
  kind: 'gp_only' | 'full'
  as_ofs: string[]
  note: string
}
export interface ReplayJob {
  job_id: string
  kind: 'gp_only' | 'full'
  status: 'running' | 'finished' | 'failed'
  finished: boolean
  total: number
  done: number
  failed: number
  errors: string[]
  as_ofs: string[]
  started_at: string
  finished_at: string | null
}
export async function runReplay(req: {
  as_ofs: string[]; gp_only?: boolean; force?: boolean; publish_version?: boolean
}) {
  const res = await api.post<ApiResponse<ReplayStartResp>>('/selection/replay/run', req)
  return res.data.data
}
/** 按 job_id 轮询本次回放进度（/replay/status 是历史累计批次，不能判断本次是否完成）。 */
export async function getReplayJob(jobId: string) {
  const res = await api.get<ApiResponse<ReplayJob>>('/selection/replay/job', {
    params: { job_id: jobId },
  })
  return res.data.data
}
/** 等本次回放结束：按 job_id 轮询，失败批次或超时抛错。sleep 可注入以便测试。 */
export async function waitReplayJob(
  jobId: string,
  opts: {
    intervalMs?: number
    maxTicks?: number
    onProgress?: (job: ReplayJob) => void
    sleep?: (ms: number) => Promise<void>
  } = {},
): Promise<ReplayJob> {
  const intervalMs = opts.intervalMs ?? 2000
  const maxTicks = opts.maxTicks ?? 600
  const sleep = opts.sleep ?? ((ms: number) => new Promise<void>(r => setTimeout(r, ms)))
  for (let i = 0; i < maxTicks; i++) {
    const job = await getReplayJob(jobId)
    opts.onProgress?.(job)
    if (job.finished) {
      if (job.status === 'failed' || job.failed > 0) {
        throw new Error(job.errors.join('; ') || '存在失败批次')
      }
      return job
    }
    await sleep(intervalMs)
  }
  throw new Error('轮询超时，回放可能仍在后台运行，请稍后重试')
}

export async function getReplayStatus() {
  const res = await api.get<ApiResponse<{
    run_id: string
    phases: Array<{
      as_of: string
      batches: number
      done: number
      failed: number
      warnings: string[]
      counts: Record<string, unknown> | null
    }>
    finished: string[]
  }>>('/selection/replay/status')
  return res.data.data
}
/** 历史 as_of 的 PIT 质量警告按需核对（只读重建 context）。 */
export async function getSelectionReplayQuality(asOf: string) {
  const res = await api.get<ApiResponse<Record<string, unknown>>>(
    '/selection/replay/quality', { params: { as_of: asOf } })
  return res.data.data
}

// ---- 选股：PIT 股池成员编辑 ----
export interface PoolMembership {
  id: number; pool_id: number; stock_code: string
  effective_from: string; effective_to: string | null
}
export async function listMemberships(poolId: number) {
  const res = await api.get<ApiResponse<PoolMembership[]>>(
    `/stock-pools/${poolId}/memberships`)
  return res.data.data
}
export async function addMembership(poolId: number, req: {
  stock_code: string; effective_from: string; effective_to?: string
}) {
  const res = await api.post<ApiResponse<PoolMembership>>(
    `/stock-pools/${poolId}/memberships`, req)
  return res.data.data
}
export async function updateMembership(mid: number, req: {
  effective_from?: string; effective_to?: string | null
}) {
  const res = await api.put<ApiResponse<PoolMembership>>(
    `/stock-pools/memberships/${mid}`, req)
  return res.data.data
}
export async function deleteMembership(mid: number) {
  const res = await api.delete<ApiResponse<null>>(`/stock-pools/memberships/${mid}`)
  return res.data.data
}

// ---- PIT 覆盖查询（发起回测 / 构建组合时快速定位正确起点，与引擎同源） ----
export interface PitCoveragePoolItem {
  pool_id: number; code: string; name: string
  coverage_from: string | null; periods: number; membership_rows: number
  selection_coverage_from: string | null; quality: string
}
export interface PitCoverageInfo {
  source: 'portfolio' | 'pool_query'
  portfolio_strategy_id: number | null
  pool_ids: number[]
  pit_enabled: boolean
  data_ready: boolean
  coverage_from: string | null
  earliest_safe_start: string | null
  recommended_start: string | null
  buffer_days: number
  interval_count: number
  quality: string
  quality_counts: Record<string, number>
  uncovered: boolean
  note: string
  pools: PitCoveragePoolItem[]
}
export async function getPitCoverage(params: {
  portfolio_strategy_id?: number | null
  pool_ids?: number[]
  start_date?: string
}): Promise<PitCoverageInfo> {
  const query: Record<string, string | number> = {}
  if (params.portfolio_strategy_id) query.portfolio_strategy_id = params.portfolio_strategy_id
  if (params.pool_ids?.length) query.pool_ids = params.pool_ids.join(',')
  if (params.start_date) query.start_date = params.start_date
  const res = await api.get<ApiResponse<PitCoverageInfo>>('/stock-pools/pit-coverage', { params: query })
  return res.data.data
}

// ---- 指数增强：ETF 核心 + hybrid 卫星组合配置与回测编排 ----
export type IndexEnhanceRebalanceMode = 'threshold' | 'daily' | 'weekly' | 'buy_hold'

export interface IndexEnhanceConfig {
  id: number
  name: string
  portfolio_strategy_id: number
  etf_code: string
  benchmark_index: string
  total_return_index: string | null
  core_weight: number
  tier?: string
  rebalance_mode: IndexEnhanceRebalanceMode
  rebalance_threshold: number
  satellite_exit_mode: LiveExitMode
  satellite_time_stop_bars: number | null
  satellite_params?: Record<string, unknown> | null
  etf_commission_rate: number
  etf_slippage: number
  enabled: boolean
  created_at?: string | null
  updated_at?: string | null
}

export interface IndexEnhanceConfigInput {
  name: string
  portfolio_strategy_id: number
  index_code?: string | null
  etf_code?: string
  benchmark_index?: string
  total_return_index?: string | null
  core_weight?: number
  rebalance_mode?: IndexEnhanceRebalanceMode
  rebalance_threshold?: number
  satellite_exit_mode?: LiveExitMode
  satellite_time_stop_bars?: number | null
  satellite_params?: Record<string, unknown> | null
  etf_commission_rate?: number
  etf_slippage?: number
  enabled?: boolean
}

export interface IndexEnhanceMetrics {
  version?: string
  start_date?: string
  end_date?: string
  bars?: number
  years?: number
  total_return?: number
  annual_return?: number
  benchmark_return?: number
  benchmark_annual_return?: number
  active_annual?: number
  active_cumulative?: number
  active_win_rate?: number | null
  mean_abs_active_daily?: number | null
  vol_annual?: number | null
  benchmark_vol_annual?: number | null
  beta?: number | null
  te_annual?: number | null
  ir_annual?: number | null
  max_active_drawdown?: number
  max_drawdown?: number
  benchmark_max_drawdown?: number | null
  yearly?: IndexEnhanceYearly[]
  ann_turnover?: number
  core_turnover_annual?: number
  satellite_turnover_annual?: number
  target_core_weight?: number
  core_weight_mean?: number
  core_weight_max_dev?: number
  core_weight_last?: number
  core_trade_days?: number
  total_return_benchmark?: {
    active_annual?: number | null
    te_annual?: number | null
    ir_annual?: number | null
    max_active_drawdown?: number
    bars?: number
    valid_until?: string
  } | null
  // 价格指数对照（2026-12-22 起主口径基准=全收益，价格指数只作对照）
  compare_benchmark?: {
    active_annual?: number | null
    te_annual?: number | null
    ir_annual?: number | null
    max_active_drawdown?: number
    bars?: number
    valid_until?: string
  } | null
  /** 主口径基准类型：total_return（新 run）/ 缺省=price（老 run） */
  benchmark_caliber?: 'total_return' | 'price'
  benchmark_valid_until?: string
  compare_index?: string | null
  compare_caliber?: string
  etf_code?: string
  benchmark_index?: string
  satellite_record_id?: number | null
  tier?: string
  satellite_reused?: boolean
  caliber?: string
  index_category?: string | null
  index_category_name?: string | null
  benchmark_fallback_reason?: string | null
  warnings?: string[]
  /** 卫星腿自定义回测参数（白名单 run 级覆盖；空=默认口径不漂移） */
  satellite_params?: Record<string, unknown>
  satellite_params_customized?: boolean
}

export interface IndexEnhanceCatalog {
  categories: IndexEnhanceCategory[]
  unsupported: { index_code: string; name: string; reason: string }[]
  benchmark_caliber: 'price' | 'total_return'
  note: string
}

export interface IndexEnhanceCategory {
  index_code: string
  name: string
  benchmark_index: string
  default_etf: string
  note: string
  etfs: { code: string; name: string; corr: number; te: number }[]
  pool?: { pool_id: number; pool_name: string; member_count: number | null; synced_at: string | null } | null
}

export interface IndexEnhancePreset {
  tier: string
  name: string
  index_code?: string
  core_weight: number
  etf_code: string
  benchmark_index: string
  total_return_index: string | null
  rebalance_mode: IndexEnhanceRebalanceMode
  rebalance_threshold: number
  satellite_exit_mode: LiveExitMode
  satellite_time_stop_bars: number
  etf_commission_rate: number
  etf_slippage: number
}

export interface IndexEnhanceYearly {
  year: string
  bars: number
  total_return: number
  benchmark_return: number
  active_return: number
  te_annual: number | null
  ir_annual: number | null
  max_active_drawdown: number | null
  active_win_rate: number | null
}

export interface IndexEnhanceDailyRow {
  date: string
  core_value: number
  satellite_value: number
  total_value: number
  core_weight_actual: number
  benchmark_close: number
  etf_close: number
  trade_shares: number
  trade_amount: number
  fee: number
}

export interface IndexEnhanceRun {
  id: number
  config_id: number
  config_snapshot: IndexEnhanceConfig | null
  satellite_record_id: number | null
  start_date: string
  end_date: string
  status: string
  /** 失败原因统一键（与批量内联失败项同契约；error_message 为列名兼容） */
  error?: string | null
  error_message: string | null
  metrics: IndexEnhanceMetrics | null
  daily_series?: IndexEnhanceDailyRow[] | null
  created_at?: string | null
}

export async function getIndexEnhanceConfigs() {
  const res = await api.get<ApiResponse<IndexEnhanceConfig[]>>('/index-enhancement/configs')
  return res.data.data
}
export async function createIndexEnhanceConfig(req: IndexEnhanceConfigInput) {
  const res = await api.post<ApiResponse<IndexEnhanceConfig>>('/index-enhancement/configs', req)
  return res.data.data
}
export async function updateIndexEnhanceConfig(id: number, req: IndexEnhanceConfigInput) {
  const res = await api.put<ApiResponse<IndexEnhanceConfig>>(`/index-enhancement/configs/${id}`, req)
  return res.data.data
}
export async function deleteIndexEnhanceConfig(id: number) {
  const res = await api.delete<ApiResponse<null>>(`/index-enhancement/configs/${id}`)
  return res.data.data
}
export async function getIndexEnhanceRuns(configId?: number) {
  const res = await api.get<ApiResponse<IndexEnhanceRun[]>>('/index-enhancement/runs',
    { params: configId ? { config_id: configId } : undefined })
  return res.data.data
}
export async function getIndexEnhanceRun(id: number) {
  const res = await api.get<ApiResponse<IndexEnhanceRun>>(`/index-enhancement/runs/${id}`)
  return res.data.data
}
export async function runIndexEnhance(req: { config_id: number; start_date: string; end_date: string }) {
  // 编排内部跑一次完整卫星回测，可能持续数分钟；与 /backtest/run-multi 同超时口径
  const res = await api.post<ApiResponse<IndexEnhanceRun>>('/index-enhancement/runs', req,
    { timeout: 1800000 })
  return res.data.data
}
export async function getIndexEnhanceCatalog() {
  const res = await api.get<ApiResponse<IndexEnhanceCatalog>>('/index-enhancement/catalog')
  return res.data.data
}
export async function getIndexEnhancePresets(index_code?: string) {
  const res = await api.get<ApiResponse<IndexEnhancePreset[]>>('/index-enhancement/presets',
    { params: index_code ? { index_code } : undefined })
  return res.data.data
}
export async function ensureIndexEnhancePresets(portfolio_strategy_id?: number, index_code?: string) {
  const res = await api.post<ApiResponse<IndexEnhanceConfig[]>>('/index-enhancement/presets/ensure',
    { portfolio_strategy_id, index_code })
  return res.data.data
}
export async function runIndexEnhanceBatch(req: {
  config_ids: number[]; start_date: string; end_date: string
}) {
  const res = await api.post<ApiResponse<{ runs: IndexEnhanceRun[] }>>('/index-enhancement/runs/batch',
    req, { timeout: 1800000 })
  return res.data.data.runs
}
