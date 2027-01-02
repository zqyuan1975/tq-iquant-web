import { api, type ApiResponse } from './index'

// 缠论 v1.2 独立线 API（/api/chan）。纪律数值不在此处，来自 vendored FROZEN_V12。

export interface ChanCoverage {
  coverage_from: string | null
  mode: 'full' | 'restricted'
  n_symbols?: number
}

export interface ChanReviewDateStatus {
  date: string
  /** 该日有归档复盘（reports/report_YYYYMMDD.md） */
  has_report: boolean
  /** 该日在日线缓存覆盖区间内（有数据、可判定） */
  in_cache: boolean
  /** 可由缓存 PIT 重算（当前等价 in_cache） */
  rebuildable: boolean
}

export interface ChanReviewDateInfo extends ChanCoverage {
  dates: string[]
  /** 逐日状态；dates 字段保留纯字符串数组兼容旧逻辑 */
  items?: ChanReviewDateStatus[]
}

/** 候选票池披露（缠论自有筛选口径：总市值分档/换手率/近20日均额×量能系数/妖股暴雷） */
export interface ChanUniverseStatus {
  enabled: boolean
  source: 'cache_files' | 'tq_full_market' | string
  max_codes: number
  fetch_kline: boolean
  cache_codes: number
  selected_codes: number
  effective_codes: number
  /** 实盘出池上限（chan.pool.max_live_codes，0=不限） */
  max_live_codes?: number
  last_build: null | {
    built_at?: string
    day?: string
    requested?: number
    pool_size?: number
    after_liquidity?: number
    after_risk?: number
    added?: string[]
    notes?: string[]
  }
  chan_thresholds: Record<string, unknown>
  note: string
  /** 候选链路口径（legacy 缓存票池 | market_first 当日全市场筛选） */
  caliber_mode?: 'legacy' | 'market_first' | string
  chain?: ChanChainStatus
}

/** 链路现状：本次走哪条、池子来源与规模、各阶段耗时（复盘与调度共用同一候选） */
export interface ChanChainStage {
  name: string
  label?: string | null
  count?: number | null
  dropped?: number | null
  elapsed_ms?: number | null
  note?: string | null
}

/** 30 分钟覆盖（池口径一条）：分档计数 + 完整代码名单，前端只渲染不拼算 */
export interface ChanMinute30CoverageGroup {
  count: number
  codes: string[]
}

export interface ChanMinute30Coverage {
  pool_total: number
  ready: number
  not_ready: number
  by_reason: Record<string, ChanMinute30CoverageGroup>
  by_reason_labels?: Record<string, string>
  /** 后端产出的整句文案（全就绪 / 未就绪 N 只） */
  text: string
}

export interface ChanChainStatus {
  caliber_mode: 'legacy' | 'market_first' | string
  day: string
  legacy: { chain: string; pool_source: string; note: string }
  market_first: {
    chain: string
    pool_source: string
    built_at?: string | null
    ok?: boolean | null
    pool_size?: number | null
    after_liquidity?: number | null
    after_risk?: number | null
    available_codes?: number | null
    buy_count?: number | null
    candidates?: number
    passed?: string[]
    minute30?: number | null
    /** 统一 30 分钟覆盖口径（池 411 一条，取代旧的两条 note） */
    minute30_coverage?: ChanMinute30Coverage | null
    timings?: Record<string, number>
    stages?: ChanChainStage[]
    notes?: string[]
    error?: string | null
  }
  note: string
}

/** 盘中 30 分钟信号复核的一行（候选 → 次日 14:30 判定 → 建单/成交） */
export interface ChanReviewIntradayRow {
  code: string
  name: string | null
  buy_signal: string | null
  entry_price: number | null
  stop_loss: number | null
  wyckoff_score: number | null
  ma_score: number | null
  judge_date: string | null
  judge_status: string | null
  entry_ok: boolean
  bottom_fractal: boolean
  macd_golden_cross: boolean
  stale: boolean
  volume_ratio: number | null
  volume_pass: boolean | null
  volume_threshold: number | null
  judge_detail: string | null
  ordered: boolean
  filled: boolean
  order: { sheet_id: number; status: string; filled_qty?: number | null } | null
  blocked_at: string | null
  /** 记录 = 读已有判定记录；重算 = 用 30 分钟缓存按同一判据复算 */
  source: string
  /** 次日逐 bar 判定序列（10:00…15:00；15:00 只留档、不可交易） */
  sequence?: ChanReviewBarCell[]
  first_signal_bar?: string | null
}

export interface ChanReviewBarCell {
  bar: string
  tradable: boolean
  entry_ok: boolean
  macd_golden_cross: boolean
  bottom_fractal: boolean
  stale: boolean
  volume_ratio: number | null
  volume_pass: boolean | null
  reason: string | null
  source: string
}

/** 缠论数据下限（显式规则）：日线不足 daily_min_bars 根不判买点，逐票列出被排除者 */
export interface ChanReviewDataLimit {
  daily_min_bars: number
  min30_min_bars: number
  excluded_count: number
  excluded: Array<{ code: string; bars: number; required: number; first_bar: string | null }>
}

export interface ChanSignalRow {
  code: string
  name: string
  date: string
  close: number
  ma_score: number | null
  ma_level: string | null
  volume: number
  /** vendored 威科夫四项计分（Spring/ST/努力无结果/SOS），≥2 通过 */
  wyckoff_score: number
  wyckoff_passed: boolean
  wyckoff_detail: { spring: boolean; st: boolean; effort: boolean; sos: boolean }
  /** vendored analyze_buy_signals 的 recommendation */
  buy_action: string | null
  buy_signal: string | null
  entry_price: number | null
  stop_loss: number | null
  position_pct: number | null
  buy_reason: string | null
  /** 妖股判据展示字段（不复权口径，2026-12-01）：仅展示，不参与三步法闸/出池/下单 */
  /** 近 20 个交易日涨停次数（主板≥9.8%×0.97、双创≥19.8%×0.97 计一次） */
  limit_up_count_20?: number | null
  /** 20 日振幅%（(最高-最低)/最低） */
  amplitude_20_pct?: number | null
  /** 60 日涨幅%（不足 61 根为 null） */
  chg_60_pct?: number | null
  /** MA20 乖离%（收盘/MA20-1） */
  ma20_bias_pct?: number | null
  /** 命中的妖股判据（vendored demon_flags_of_frame 原文，如「20日3次涨停」） */
  demon_flags?: string[]
}

export interface ChanDiscipline {
  version: string
  risk_per_trade: number
  frozen: Record<string, unknown>
  warnings: string[]
  sync_ok: boolean
}

export interface ChanBacktestRun {
  id: number
  name: string | null
  start_date: string
  end_date: string
  status: string
  error_message?: string | null
  coverage_from?: string | null
  mode?: string | null
  n_symbols?: number | null
  created_at?: string | null
  detail?: Record<string, unknown> | null
}

export interface ChanSheet {
  id: number
  trade_date: string
  code: string
  name: string | null
  signal_name: string
  signal_type: string
  target_ratio: number | null
  stop_price: number | null
  tier: string | null
  status: string
  engine: string | null
  risk_checks: Record<string, unknown> | null
  snapshot: Record<string, unknown> | null
  order_ref?: string | null
  broker_order_id?: string | null
  filled_qty?: number | null
  filled_price?: number | null
  operator?: string | null
  note?: string | null
  /** true = 已隐藏/归档（默认列表不显示，可切换查看；数据与审计链保留） */
  hidden?: boolean
  hidden_at?: string | null
  hidden_by?: string | null
  hidden_reason?: string | null
  /** 人工利空阻断命中：页面标红（不改历史单状态） */
  blocked?: boolean
}

export async function getChanReviewDates() {
  const res = await api.get<ApiResponse<ChanReviewDateInfo>>('/chan/review/dates')
  return res.data.data
}

export async function getChanReview(date: string) {
  const res = await api.get<ApiResponse<{ date: string; markdown: string | null
    error?: string; mode?: 'realtime' | 'replay' }>>(
    '/chan/review', { params: { date } })
  return res.data.data
}

export async function rebuildChanReview(date: string) {
  const res = await api.post<ApiResponse<{ date: string; status: string
    error?: string; mode?: 'realtime' | 'replay' }>>(
    '/chan/review/rebuild', { date })
  return res.data.data
}

/** 后版口径对照（只读）：缓存池候选 vs 后版 liquidity+risk 筛后候选 + 差异票原因 */
export interface ChanCaliberDiffItem {
  code: string
  name?: string | null
  stage: 'liquidity' | 'risk' | 'no_snapshot' | 'three_step' | string
  reason?: string | null
  amount_source?: string | null
}

export interface ChanCaliberCompare {
  day: string
  cache_candidates: { code: string; name?: string | null
    wyckoff_score?: number | null; ma_score?: number | null }[]
  vendor_candidates: { code: string; name?: string | null; track?: string | null }[]
  diff: { cache_only: ChanCaliberDiffItem[]; vendor_only: ChanCaliberDiffItem[]
    vendor_dropped: ChanCaliberDiffItem[] }
  /** 对照组不可用时差异计数为 null（空集 ≠ 无差异） */
  counts: Record<string, number | null>
  thresholds: Record<string, unknown>
  market_liquidity: Record<string, unknown>
  screener: Record<string, unknown>
  no_snapshot: string[]
  note: string
  error?: string | null
  /** 对照组（选股池快照）是否可用；false 时页面不得展示「差异 0 只」结论 */
  vendor_available?: boolean | null
  /** 不可用原因（历史日期取不到当时的选股池快照等） */
  vendor_unavailable_reason?: string | null
  /** 差异对比是否成立（对照组确实有数据） */
  diff_available?: boolean
  /** 选股池快照的落盘时间 */
  screener_saved_at?: string | null
  /** 链路披露：本次主线走哪条链路、池子来源与规模 */
  caliber_mode?: string
  chain?: string
  pool_source?: string
  cache_chain?: Record<string, unknown>
  market_first?: ChanChainStatus['market_first']
}

/** 对照异步任务状态：冷算 1–3 分钟，前端轮询此接口而不是同步等待 */
export interface ChanCaliberJob {
  job_id: string
  day: string
  status: 'queued' | 'running' | 'done' | 'failed'
  stage: string
  stage_label: string
  /** 已等待秒数（含排队） */
  elapsed_s: number
  /** true = 命中了已有结果缓存，未重新计算 */
  cached: boolean
  /** 同日期已有任务在跑时复用同一任务，不会重复计算 */
  reused?: boolean
  error?: string | null
  result?: ChanCaliberCompare | null
}

export async function getChanReviewCaliber(date: string) {
  const res = await api.get<ApiResponse<ChanCaliberCompare>>(
    '/chan/review/caliber', { params: { date }, timeout: 300000 })
  return res.data.data
}

/** 提交对照计算任务（同日期并发只跑一份；refresh=true 强制重算） */
export async function submitChanReviewCaliber(date: string, refresh = false) {
  const res = await api.post<ApiResponse<ChanCaliberJob>>(
    '/chan/review/caliber/job', { date, refresh }, { timeout: 20000 })
  return res.data.data
}

/** 查询对照任务状态（排队/计算中/完成/失败 + 当前阶段 + 已等待秒数） */
export async function getChanReviewCaliberJob(jobId: string) {
  const res = await api.get<ApiResponse<ChanCaliberJob>>(
    `/chan/review/caliber/job/${encodeURIComponent(jobId)}`, { timeout: 20000 })
  return res.data.data
}

/** 三套口径并列：报告核心池 / 报告补充自选池 / 实盘出池（只读展示） */
export interface ChanPoolView {
  label: string
  source: string
  rule: string
  /** true = 参与 14:30 建单；false = 仅观察 */
  trades: boolean
  count: number
  codes: string[]
  items: Array<Record<string, unknown>>
  /** 实盘出池专用：本次生效上限（0=不限）、是否截断、被截掉的代码 */
  max_live_codes?: number
  truncated?: boolean
  dropped_count?: number
  dropped_codes?: string[]
  pool_size?: number
  /** 补充池来源：达标溢出 / 半达标补位 / 无 */
  kind?: string
}

export interface ChanPoolsView {
  date: string
  thresholds?: { wyckoff_min_score: number; ma_min_score: number }
  max_live_codes?: number
  truncated?: boolean
  dropped_count?: number
  dropped_codes?: string[]
  report_core: ChanPoolView
  report_backup: ChanPoolView
  live_pool: ChanPoolView
  note?: string
  error?: string
}

export async function getChanPools(date: string) {
  const res = await api.get<ApiResponse<ChanPoolsView>>(
    '/chan/pools', { params: { date }, timeout: 300000 })
  return res.data.data
}

export interface ChanReviewIntradayResponse {
  date: string
  trade_date: string | null
  candidates: ChanReviewIntradayRow[]
  rows: ChanReviewIntradayRow[]
  bar_closes?: string[]
  tradable_bars?: string[]
  /** 显式数据下限：日线 ≥N 根不满足即不判买点，并逐票列出（0 也返回 0） */
  data_limit?: ChanReviewDataLimit
  buy_count?: number | null
  blocked?: string[]
  gate_failed?: Array<{ code: string; wyckoff_score?: number; ma_score?: number }>
  daily_stale?: Array<{
    code: string
    last_bar?: string | null
    target?: string
    bars?: number
    reason?: string
  }>
  chain?: 'market_first' | 'legacy' | null
  chain_date?: string | null
  fallback?: boolean
  running?: boolean
  built_at?: string | null
  chain_note?: string | null
  confirm_mode?: string
  confirm_mode_from?: 'config' | 'preview'
  sequence_errors?: Array<{ bar: string; day: string; codes: string[]; count: number; error: string }>
  sequence_error_bars?: string[]
  sources?: string[]
  note?: string | null
  error?: string | null
}

/** 盘中 30 分钟信号复核：候选池 → 次日 14:30 判定 → 建单/成交 */
export async function getChanReviewIntraday(date: string) {
  const res = await api.get<ApiResponse<ChanReviewIntradayResponse>>(
    '/chan/review/intraday', { params: { date }, timeout: 180000 })
  return res.data.data
}
export async function getChanSignals(date: string, codes?: string[]) {
  // 首次全市场 PIT 复算约 29.5s；给 90s 余量，后端按 (date,codes,数据指纹) 缓存后秒开
  const res = await api.get<ApiResponse<{
    date: string; rows: ChanSignalRow[]; coverage?: ChanCoverage
    cached?: boolean; elapsed_ms?: number
  }>>('/chan/signals', { params: { date, codes: codes?.join(',') }, timeout: 90000 })
  return res.data.data
}

export async function getChanDiscipline() {
  const res = await api.get<ApiResponse<ChanDiscipline>>('/chan/discipline')
  return res.data.data
}

/** 候选票池现状：来源/规模 + 缠论自有筛选阈值（只读） */
export async function getChanUniverse() {
  const res = await api.get<ApiResponse<ChanUniverseStatus>>('/chan/universe')
  return res.data.data
}

/** 手动触发一次盘后重建（受 chan.universe.enabled 闸门约束；关闭时直接返回 disabled） */
export async function rebuildChanUniverse(date?: string) {
  const res = await api.post<ApiResponse<Record<string, unknown>>>(
    '/chan/universe/rebuild', date ? { date } : {}, { timeout: 300000 })
  return res.data.data
}

// ---------------------------------------------------------------------------
// 全市场链路（后版口径）：legacy 缓存票池 vs market_first 全市场筛选
// ---------------------------------------------------------------------------

/** 链路现状（只读）：本次走 legacy 还是 market_first、池子来源与规模、各段耗时。 */
export async function getChanChain(date?: string) {
  const res = await api.get<ApiResponse<ChanChainStatus>>('/chan/review/chain',
    { params: date ? { date } : {} })
  return res.data.data
}

export interface ChanChainRunResult {
  ok?: boolean
  skipped?: boolean
  reason?: string
  running?: boolean
  built_at?: string | null
  pool_size?: number | null
  after_liquidity?: number | null
  after_risk?: number | null
  candidates?: Array<{ code: string }>
  error?: string | null
  notes?: string[]
}

/** 手动跑一次全市场链路（仅 caliber_mode=market_first 执行，否则 skipped）。 */
export async function runChanChain(date?: string) {
  const res = await api.post<ApiResponse<ChanChainRunResult>>(
    '/chan/review/chain/run', date ? { date } : {}, { timeout: 600000 })
  return res.data.data
}

export async function runChanBacktest(req: {
  start_date: string; end_date: string; codes?: string[]; name?: string
}) {
  const res = await api.post<ApiResponse<{ run_id: number; status: string; error?: string }>>(
    '/chan/backtest/run', req)
  return res.data.data
}

export async function getChanBacktestRuns() {
  const res = await api.get<ApiResponse<ChanBacktestRun[]>>('/chan/backtest/runs')
  return res.data.data
}

/** 单次回测的结构化 detail（成交/闸门计数/指标），用于前端展开详情而不必读 HTML 报告。 */
export async function getChanBacktestDetail(runId: number) {
  const res = await api.get<ApiResponse<Record<string, unknown> | null>>(
    `/chan/backtest/${runId}/detail`)
  return res.data.data
}

export function getChanBacktestReportUrl(runId: number): string {
  return `/api/chan/backtest/${runId}/report`
}

export async function getChanSheets(status?: string, includeHidden = false) {
  const res = await api.get<ApiResponse<ChanSheet[]>>('/chan/sheet', {
    params: { status, include_hidden: includeHidden },
  })
  return res.data.data
}

/** 删除命令单（仅 draft/rejected/canceled；已提交或已成交后端返回 409）。 */
export async function deleteChanSheet(id: number, req?: { operator?: string; reason?: string }) {
  const res = await api.delete<ApiResponse<{
    ok: boolean; sheet_id: number; status: string; label: string
  }>>(`/chan/sheet/${id}`, { params: req || {} })
  return res.data.data
}

/** 作废已批准（未提交、无 order_ref）的命令单：approved → canceled，之后可按 canceled 删除。 */
export async function voidChanSheet(id: number, req: {
  operator: string; reason: string
}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; sheet_id: number; status: string; label: string; note?: string
  }>>(`/chan/sheet/${id}/void`, req)
  return res.data.data
}

/** 冻结单核销结果：按柜台事实分流，绝非一律撤销。 */
export interface ChanFrozenReconcileResult {
  ok: boolean
  outcome: 'filled' | 'canceled' | 'still_active' | 'needs_confirm' | 'outside_session'
    | 'fill_failed' | 'fill_invalid' | string
  status: string
  reason?: string
  message?: string
  error?: string
  filled_qty?: number
  filled_price?: number
  /** still_active 分支回传柜台委托状态码（如 55=在途），供提示与审计核对 */
  status_code?: number
}

/** 冻结单核销（人工触发）：先查柜台再分流；无成交需 confirm=true 二次确认。 */
export async function reconcileFrozenChanSheet(id: number, req: {
  operator?: string; confirm?: boolean
} = {}) {
  const res = await api.post<ApiResponse<ChanFrozenReconcileResult>>(
    `/chan/sheet/${id}/reconcile-frozen`, req)
  return res.data.data
}

/** 隐藏/恢复命令单（只允许已提交/已成交的单；hidden=false 即恢复）。 */
export async function hideChanSheet(id: number, req: {
  hidden: boolean; operator?: string; reason?: string
}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; sheet_id: number; hidden: boolean; status: string
    already_hidden?: boolean
  }>>(`/chan/sheet/${id}/hide`, req)
  return res.data.data
}

/** 删除回测记录：级联清落盘报告 + 审计留痕（running 状态后端返回 409）。 */
export async function deleteChanBacktest(runId: number, req?: { operator?: string; reason?: string }) {
  const res = await api.delete<ApiResponse<{
    ok: boolean; run_id: number; label: string
    deleted: { files_removed: string[]; n_trades: number } & Record<string, unknown>
  }>>(`/chan/backtest/${runId}`, { params: req || {} })
  return res.data.data
}

export async function buildChanSheet(req: Record<string, unknown>) {
  const res = await api.post<ApiResponse<ChanSheet>>('/chan/sheet/build', req)
  return res.data.data
}

export async function approveChanSheet(id: number, approved: boolean, note = '', operator = '') {
  const res = await api.post<ApiResponse<ChanSheet>>(`/chan/sheet/${id}/approve`,
    { approved, note, operator })
  return res.data.data
}

export async function executeChanSheet(id: number, req: {
  engine: string; mode?: string; price?: number
}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; status?: string; error?: string; result?: string
  }>>(`/chan/sheet/${id}/execute`, req)
  return res.data.data
}

/** 重试「弹窗已填单、等人工点发送」（pending_send）的命令单。
 *  auto_send 不传 = 跟随配置（默认不点）；行已消失且柜台有单会自动转 submitted。 */
export async function retryChanSheet(id: number, req: { auto_send?: boolean } = {}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; status?: string; error?: string; order_ref?: string
  }>>(`/chan/sheet/${id}/retry`, req)
  return res.data.data
}

export interface ChanHoldingRow {
  code: string
  name: string | null
  quantity: number
  entry_price: number
  price: number
  pnl: number
  signal: string
  action: string
  detail: string
  stop_type?: string
  r_mult?: number | null
  stop_line?: number
  checks?: Array<{ name: string; triggered: boolean; reason: string }>
  /** 对账差异（只标注，不改数量）：命中时页面标红 */
  reconcile?: {
    kind: string; kind_text: string; chan_qty: number; broker_qty: number
    diff: number; days: number; allow_fix: boolean
  }
  /** 人工利空阻断：命中时提示「已阻断但仍持仓」，止损止盈仍生效 */
  blocked?: { reason: string; until_date?: string | null; created_at?: string } | null
}

export async function getChanHoldings(asof?: string) {
  const res = await api.get<ApiResponse<{
    asof: string
    rows: ChanHoldingRow[]
    market_drop: number | null
    position_count?: number
    note?: string
  }>>('/chan/holdings', { params: { asof } })
  return res.data.data
}

export interface ChanReconcileItem {
  code: string
  name?: string | null
  kind: 'qty_diff' | 'chan_only' | 'broker_only' | string
  kind_text: string
  chan_qty: number
  broker_qty: number
  broker_available?: number
  diff: number
  first_seen: string
  last_seen: string
  days: number
  allow_fix: boolean
}

export interface ChanReconcileStatus {
  last_run_at: string | null
  last_ok_at: string | null
  last_result: {
    ok: boolean
    at: string
    engine: string
    mode: string
    n_chan: number | null
    n_broker: number | null
    n_diff: number
    n_new_alert?: number
    n_resolved?: number
    error: string | null
  } | null
  n_open: number
  open: ChanReconcileItem[]
  rule: string
  threshold: number
  fix_min_days: number
  slots: Record<string, string>
}

export async function getChanReconcile() {
  const res = await api.get<ApiResponse<ChanReconcileStatus>>('/chan/reconcile')
  return res.data.data
}

export async function runChanReconcile(req: { engine?: string; mode?: string } = {}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; n_diff?: number; n_chan?: number; n_broker?: number
    n_new_alert?: number; n_resolved?: number; open?: ChanReconcileItem[]
  }>>('/chan/reconcile/run', req)
  return res.data.data
}

export async function fixChanReconcile(req: {
  code: string; operator: string; reason: string; price?: number
  engine?: string; mode?: string
}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; applied?: boolean; code?: string; sheet_id?: number
    chan_before?: number; broker_after?: number; delta?: number
    message?: string; error?: string
  }>>('/chan/reconcile/fix', req)
  return res.data.data
}

export interface ChanBlacklistEntry {
  code: string
  name?: string | null
  reason: string
  until_mode: 'today' | 'date' | 'forever' | string
  until_date?: string | null
  until_text: string
  status: 'active' | 'released' | 'expired' | string
  created_at: string
  operator: string
  released_at?: string | null
  released_by?: string | null
  release_reason?: string | null
  skipped_rounds?: string[]
}

export interface ChanBlacklistStatus {
  entries: ChanBlacklistEntry[]
  n_active: number
  today: string
  rule: string
}

export async function getChanBlacklist() {
  const res = await api.get<ApiResponse<ChanBlacklistStatus>>('/chan/blacklist')
  return res.data.data
}

export async function blockChanCode(req: {
  code: string; reason: string; operator: string; name?: string
  until_mode: 'today' | 'date' | 'forever'; until_date?: string
}) {
  const res = await api.post<ApiResponse<{
    ok?: boolean; code?: string
    entry?: ChanBlacklistEntry; voided_sheet_ids?: number[]
    canceled_sheet_ids?: number[]; unable_cancel_sheet_ids?: number[]
  }>>('/chan/blacklist/block', req)
  return res.data.data
}

export async function releaseChanCode(req: { code: string; operator: string; reason?: string }) {
  const res = await api.post<ApiResponse<{
    ok?: boolean; code?: string
    entry?: ChanBlacklistEntry; skipped_rounds?: string[]
  }>>('/chan/blacklist/release', req)
  return res.data.data
}

export async function liquidateChanCode(req: {
  code: string; operator: string; reason: string; confirm: boolean
}) {
  const res = await api.post<ApiResponse<{
    sheet_id?: number; quantity?: number; status?: string; code?: string
  }>>('/chan/blacklist/liquidate', req)
  return res.data.data
}

export async function fillChanSheet(id: number, req: {
  filled_qty: number; filled_price: number; broker_order_id?: string
}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; status?: string; error?: string
  }>>(`/chan/sheet/${id}/fill`, req)
  return res.data.data
}

// ---------------- 数据连接层（平台 TDX 唯一通道） ----------------

export interface ChanDataHealth {
  ok: boolean
  reason_code: string | null
  message: string
  target_date: string | null
  expected_date: string | null
  stale: boolean
  stale_days: number | null
  n_files: number
  guard_ok: boolean
  guard_output: string
}

export async function getChanDataHealth() {
  const res = await api.get<ApiResponse<ChanDataHealth>>('/chan/data/health')
  return res.data.data
}

export async function refreshChanData(req?: { codes?: string[]; count?: number; full?: boolean }) {
  const res = await api.post<ApiResponse<{
    ok: boolean; reason_code: string | null; message: string
    results: Array<{ code: string; market: string; ok: boolean; msg: string; added: number }>
  }>>('/chan/data/refresh', req || {})
  return res.data.data
}

/** 显式补 30 分钟K（只动 30 分钟缓存；幂等，只扫未就绪的票）。
 *
 * 复盘页「补 30 分钟」按钮用它：TQ 30m 盘中只到上一交易日，当日 30m 只能靠
 * 分钟库 1m 聚合；该入口会先扩面拉当日 1m，再按「已收线根数」补齐。 */
export async function backfillChanMin30(req?: { date?: string; codes?: string[]; retries?: number }) {
  const res = await api.post<ApiResponse<{
    ok: boolean; day: string; requested: number; already_ready: number
    done: number; failed_count: number
    by_reason_text: Record<string, string>
    minute_pull?: {
      ok: boolean; requested?: number; bars?: number; reason?: string
      /** 超出 cap 未拉的标的数（不再静默丢弃） */
      truncated?: number; cap?: number
      /** 1m 标签级回补：补了多少根、仍缺多少标签（盘后/历史日才写缺口台账） */
      label_backfill?: {
        ok: boolean; repaired?: number; still_missing?: number; reason?: string
      }
    }
    elapsed_s: number
  }>>('/chan/data/min30/backfill', req || {})
  return res.data.data
}

// ---------------- 盘中 30 分钟入场确认 ----------------
export interface ChanIntradayRow {
  code: string
  name: string
  status: 'ok' | 'insufficient'
  entry_ok: boolean
  macd_golden_cross?: boolean
  bottom_fractal?: boolean
  detail: string
  bars: number
}

export interface ChanIntradayResult {
  ok: boolean
  rows: ChanIntradayRow[]
  missing: string[]
  error?: string
  n_checked?: number
  n_triggered?: number
  triggered?: string[]
}

export async function runChanIntraday(req?: { codes?: string[]; include_forming?: boolean }) {
  const res = await api.post<ApiResponse<ChanIntradayResult>>('/chan/intraday', req || {})
  return res.data.data
}

export async function getChanHoldingsCurve(days = 60) {
  const res = await api.get<ApiResponse<{
    rows: Array<{
      date: string
      n_positions: number
      market_value: number
      positions: Array<{ code: string; quantity: number; close: number; market_value: number }>
    }>
    asof?: string
    note?: string
  }>>('/chan/holdings-curve', { params: { days } })
  return res.data.data
}

// ---------------- 复盘第七节：当前接入账户的持仓（结构化） ----------------

export interface ChanAcctPosition {
  code: string
  name: string
  source: 'chan' | 'external'
  source_text: string
  quantity: number
  available: number | null
  cost: number | null
  price: number | null
  market_value: number | null
  pnl_pct: number | null
  entry_price: number | null
  entry_date: string | null
  initial_stop: number | null
  /** 建仓以来峰值（外部持仓无建仓日期时为 null，原因见 peak_basis） */
  peak: number | null
  peak_basis: string
  tp_stage: number
  stop_line: number | null
  r_mult: number | null
  judged: boolean
  signal: string | null
  action: string | null
  detail: string | null
  stop_type: string | null
  forming: boolean
  stale: boolean
  /** 外部持仓的风控授权状态（缠论持仓恒为 null） */
  scope: {
    authorized: boolean
    required: boolean
    updated_at?: string | null
    updated_by?: string | null
    reason?: string | null
  } | null
  risk: 'in' | 'display_only'
  judge_note: string | null
}

export interface ChanAcctHoldingsView {
  date: string
  today: string
  is_current: boolean
  mode: 'live' | 'archive'
  source: string
  account: {
    engine: string
    mode: string
    label: string
    channel?: string | null
    account_type?: string
    source?: string
    locked?: boolean
    platform_scope?: Record<string, unknown> | null
  } | null
  snapshot: {
    ok: boolean
    at: string | null
    age_seconds: number | null
    count: number | null
    error: string | null
    from_cache?: boolean
  } | null
  positions: ChanAcctPosition[]
  summary: {
    n_positions: number
    n_chan: number
    n_external: number
    n_authorized: number
    n_unauthorized: number
    market_value: number | null
  }
  note: string | null
  warnings: string[]
  eval_error?: string
}

/** 第七节持仓：当前接入账户真实持仓（refresh=true 显式刷新柜台，只读） */
export async function getChanAccountHoldings(date?: string, refresh = false) {
  const params: Record<string, unknown> = { refresh }
  if (date) params.date = date
  const res = await api.get<ApiResponse<ChanAcctHoldingsView>>(
    '/chan/holdings/account', { params })
  return res.data.data
}

/** 外部持仓逐个授权/撤回纳入缠论实盘风控（未授权只展示，不执行止盈止损） */
export async function setChanPositionScope(req: {
  code: string; enabled: boolean; operator: string; reason: string
}) {
  const res = await api.post<ApiResponse<{
    ok: boolean; code: string; enabled: boolean; changed: boolean
  }>>('/chan/holdings/scope', req)
  return res.data.data
}

// ---------------- 自动调度器（30 分钟根收盘） ----------------

export interface ChanSchedulerStatus {
  enabled: boolean
  auto_trade_enabled: boolean
  running: boolean
  config: {
    scheduler_enabled: boolean
    auto_trade_enabled: boolean
    account_total_asset: number
    bar_closes: string[]
  }
  today: {
    candidates: Array<Record<string, unknown>>
    candidates_error: string | null
    boundaries_done: string[]
    triggers: Array<{ boundary: string; codes: string[]; detail: Record<string, string> }>
    sheets_created: Array<{ sheet_id: number; code: string; signal_name: string; quantity: number; status: string }>
    tp_created: Array<{ sheet_id: number; code: string; signal_name: string; quantity: number }>
    auto_executed: Array<{ sheet_id: number; code: string; status: string; engine: string; mode: string }>
    auto_errors: Array<{ sheet_id: number; code?: string; error: string }>
    errors: Array<Record<string, unknown>>
    forming_alerts: Array<{ code: string; level: string } & Record<string, unknown>>
    /** 本轮被人工利空阻断剔除的候选代码（出池/判定环节拦截，页面可见） */
    blocked_candidates: string[]
    last_run: string | null
  }
  next_bar_close: string | null
}

export async function getChanScheduler() {
  const res = await api.get<ApiResponse<ChanSchedulerStatus>>('/chan/scheduler')
  return res.data.data
}

export async function toggleChanScheduler(enabled: boolean) {
  const res = await api.post<ApiResponse<ChanSchedulerStatus>>('/chan/scheduler/toggle', { enabled })
  return res.data.data
}

export async function toggleChanAutoTrade(enabled: boolean) {
  const res = await api.post<ApiResponse<ChanSchedulerStatus>>('/chan/auto-trade/toggle', { enabled })
  return res.data.data
}

// ---------------- 交易引擎在线与账户持仓（下单前 fail-closed 校验） ----------------

export interface ChanAccountPosition {
  code: string
  volume: number
  available: number
  cost: number
}

export interface ChanPositionSnapshot {
  /** false = 读取失败（状态未知，绝不当空仓） */
  ok: boolean
  at: string | null
  last_ok_at: string | null
  age_seconds: number | null
  /** 从未成功读取过为 null */
  count: number | null
  rows: ChanAccountPosition[]
  error: string | null
}

/**
 * 「缠论账户是否与平台同一账户」三态判定（后端 chan_broker.platform_scope）。
 * same=两侧账号相同（共用资金与持仓）；different=两侧账号不同（已隔离）；
 * unknown=任一侧为空，TQ 读不出登录账号，按可能共用保守处理。
 */
export interface ChanPlatformScope {
  state: 'same' | 'different' | 'unknown'
  label: string
  /** 兼容字段来源：same→true / different→false / unknown→null */
  shared: boolean | null
  platform_field: string | null
  chan_field: string | null
  platform_configured: boolean | null
  chan_configured: boolean | null
  /** 脱敏后的值（通达信资金账号只留后 4 位） */
  platform_value: string
  chan_value: string
  /** 判定依据：哪个字段为空 / 两个值是否相等 */
  basis: string
  /** 后果说明：互斥只防同时下单、不隔离资金与持仓 */
  consequence: string
}

/** 缠论侧真正生效的账户/通道绑定（source=platform 表示回退平台配置）。 */
export interface ChanAccountBinding {
  engine: string
  channel: string
  account: string
  account_type?: string
  label: string
  source: 'chan' | 'platform' | 'unknown'
  /** 由 platform_scope.state 推导：true=同一账户 / false=已隔离 / null=无法判定 */
  shared_with_platform: boolean | null
  /** 三态判定（新增；undefined = 后端版本过旧，按 unknown 显示） */
  platform_scope?: ChanPlatformScope
  /** 用户是否已显式锁定该引擎账户（false = 未锁定，实盘执行会被拦） */
  locked?: boolean
  key: string | null
}

export interface ChanAccountCandidate {
  engine: string
  channel: string
  account: string
  label: string
  account_type?: string
  url?: string
  reachable: boolean | null
  error: string | null
  selected: boolean
}

export interface ChanAccountList {
  engine: string
  channel: string
  candidates: ChanAccountCandidate[]
  current: ChanAccountBinding
  note: string
}

/** 拉取账户：从柜台/桥枚举候选账户（只读，不写配置）。 */
export async function listChanAccounts(req: { engine: string; mode?: string }) {
  const res = await api.get<ApiResponse<ChanAccountList>>('/chan/accounts', {
    params: req, timeout: 60000,
  })
  return res.data.data
}

/** 锁定账户：把选中的账号写进 config.chan.account（是否与平台隔离看返回的 platform_scope）。 */
export async function bindChanAccount(req: { engine: string; account: string; mode?: string }) {
  const res = await api.post<ApiResponse<ChanAccountBinding>>('/chan/account/bind', req)
  return res.data.data
}

export interface ChanAssetSnapshot {
  ok: boolean
  at: string | null
  last_ok_at: string | null
  age_seconds: number | null
  /** 账户总资产（元）；null = 通道未返回，绝不用 0 冒充 */
  total_asset: number | null
  /** 可用资金（元） */
  available: number | null
  market_value: number | null
  balance: number | null
  frozen: number | null
  error: string | null
}

export interface ChanEngineState {
  engine: string
  mode: string
  /** null = 从未探测（未知） */
  online: boolean | null
  checked_at: string | null
  last_heartbeat_at: string | null
  last_failure_at: string | null
  last_error: string | null
  offline_since: string | null
  latency_ms: number | null
  age_seconds: number | null
  positions: ChanPositionSnapshot
  assets?: ChanAssetSnapshot
  account?: ChanAccountBinding | null
}

export interface ChanEngineStatus {
  mode: string
  default_engine: string
  engines: ChanEngineState[]
  preflight: { enabled: boolean; position_check: boolean }
}

/** 引擎在线台账（后端只读内存，不新发探针；页面刷新不会卡通道）。 */
export async function getChanEngineStatus(mode?: string) {
  const res = await api.get<ApiResponse<ChanEngineStatus>>('/chan/engine-status', {
    params: mode ? { mode } : {},
  })
  return res.data.data
}

/** 显式探测一次：只读探活 + 账户持仓快照（不下单）。 */
export async function probeChanEngine(req: { engine: string; mode?: string }) {
  const res = await api.post<ApiResponse<ChanEngineState>>('/chan/engine-probe', req,
    { timeout: 60000 })   // TDX/同花顺探活含一次真实连接，给足 60s
  return res.data.data
}

// ---------------- 运行监控（七块聚合；无数据一律 null，绝不用 0 冒充） ----------------

export type ChanSeverity = 'ok' | 'warn' | 'error'

export interface ChanMonitorPulse {
  next_bar_close: string | null
  rounds_done: string[]
  n_rounds: number
  last_run: string | null
  last_error: { error?: string } | null
  n_errors: number
  /** 非空表示 14:30 轮次仍挂在买入窗口内重试（"YYYY-MM-DD|14:30"） */
  pending_buy_retry: string | null
  /** idle=空闲 / retrying=窗口内重试 / abandoned=当日已放弃 */
  state: 'idle' | 'retrying' | 'abandoned' | string
  /** 14:50 窗口收口状态（open=窗口内 / closed=已收口 / outside=窗口外） */
  buy_window?: {
    window: string
    state: 'open' | 'closed' | 'outside' | string
    state_text: string
    at: string | null
    day: string | null
    n_canceled: number
    n_frozen: number
    n_closed_inflight: number
    rule: string
  } | null
  scheduler_running: boolean | null
  auto_trade_enabled: boolean | null
  severity: ChanSeverity
}

export interface ChanMonitorData {
  ok?: boolean
  error?: string
  reason_code?: string | null
  message?: string | null
  target_date?: string | null
  expected_date?: string | null
  /** 日线是否已 settled（target_date >= expected_date） */
  day_settled: boolean | null
  stale_days?: number | null
  n_files?: number | null
  guard_ok?: boolean | null
  last_bar: { code: string; label: string; closed: boolean } | null
  lag_minutes: number | null
  stale_codes: string[] | null
  n_watched?: number
  severity: ChanSeverity
}

export interface ChanMonitorFunnel {
  pool: number | null
  three_step_pass: number | null
  confirm_hit: number | null
  sheets_created: number | null
  executed: number | null
  filled: number | null
  rejects_top: Array<{ reason: string; count: number }> | null
  severity: ChanSeverity
}

export interface ChanMonitorSheets {
  counts: Record<string, number> | null
  n_inflight: number | null
  oldest_inflight_seconds: number | null
  requote_attempts: number | null
  timeout_cancels: number | null
  avg_slippage_pct: number | null
  severity: ChanSeverity
}

export interface ChanMonitorHoldingRow {
  code: string
  name: string | null
  quantity: number
  /** T+1 可卖；持仓快照缺失或过期时为 null */
  available: number | null
  tp_stage: number
  entry_price: number | null
  price: number | null
  initial_stop: number | null
  stop_line: number | null
  distance_to_stop_pct: number | null
  next_tp_price: number | null
  distance_to_tp_pct: number | null
  stop_broken: boolean
}

export interface ChanMonitorHoldings {
  rows: ChanMonitorHoldingRow[] | null
  n: number | null
  next_judge_bar: string | null
  stops_broken: string[] | null
  position_snapshot_at: string | null
  severity: ChanSeverity
}

export interface ChanMonitorGates {
  counts: Record<string, number> | null
  recent: string[] | null
  n_total: number | null
  severity: ChanSeverity
}

export interface ChanMonitorSummary {
  signals: number | null
  sheets: number | null
  filled: number | null
  realized_pnl: number | null
  realized_pnl_method: string
  fees: number | null
  fees_note: string
  blocked_active: number | null
  alerts: number | null
}

export interface ChanMonitorSnapshot {
  at: string
  trading_day: boolean | null
  pulse: ChanMonitorPulse | null
  data: ChanMonitorData | null
  funnel: ChanMonitorFunnel | null
  sheets: ChanMonitorSheets | null
  holdings: ChanMonitorHoldings | null
  gates: ChanMonitorGates | null
  summary: ChanMonitorSummary | null
  reconcile: { last_run_at: string | null; n_open: number | null; last_ok: boolean | null } | null
  severity: { level: ChanSeverity; reasons: string[] }
}

export async function getChanMonitor() {
  const res = await api.get<ApiResponse<ChanMonitorSnapshot>>('/chan/monitor')
  return res.data.data
}

// ---------------- 演练 / 教程（纯只读，不产生真实交易） ----------------

export interface ChanDrillStage {
  key: string
  label: string
  why: string
  in: number | null
  out: number | null
  dropped: number | null
  failed: number | null
  missing: Record<string, number> | null
  elapsed_s: number | null
  error?: string | null
}

export interface ChanDrillExcludedItem {
  code: string
  name: string | null
  stage: string
  reason: string | null
  amount_source?: string | null
}

export interface ChanDrillExcluded {
  detail_available: boolean
  counts: Record<string, number | null>
  liquidity: ChanDrillExcludedItem[]
  risk: ChanDrillExcludedItem[]
  gate: ChanDrillExcludedItem[]
  failures: Array<Record<string, unknown>>
  note: string
  thresholds?: Record<string, unknown>
  market_liquidity?: Record<string, unknown>
}

export interface ChanDrillPool {
  available: boolean
  day: string
  built_at?: string | null
  source: string
  pool_source?: string | null
  stages: ChanDrillStage[]
  counts: Record<string, number | null>
  candidates: Array<Record<string, unknown>>
  excluded: ChanDrillExcluded
  notes?: string[]
  note: string
  error?: string
}

export interface ChanDrillBar {
  bar: string
  label: string
  why: string
  tradable: boolean
  entry_ok: boolean
  macd_golden_cross: boolean | null
  bottom_fractal: boolean | null
  stale: boolean
  volume_ratio: number | null
  volume_pass: boolean | null
  reason: string | null
  source: string
  detail?: string | null
  saved_at?: string | null
  open?: number | null
  high?: number | null
  low?: number | null
  close?: number | null
  volume?: number | null
  pct_change?: number | null
}

export interface ChanDrillJudgment {
  available: boolean
  day: string
  preferred_day: string
  fallback: boolean
  fallback_note: string
  code: string
  name: string | null
  hit: boolean
  hit_found: boolean
  confirm_mode?: ChanConfirmModeKey
  confirm_mode_label?: string
  confirm_bar?: string | null
  first_signal_bar: string | null
  bar_1430: ChanDrillBar | null
  bars: ChanDrillBar[]
  bar_count: number
  source: string
  error: string
}

export interface ChanDrillComputed {
  discipline_version?: string
  atr_pct?: number
  tier?: string
  stop_cap?: number
  clipped_stop?: number
  stop_pct?: number
  position_ratio?: number
  market_state?: string
  market_cap?: number
  trade_risk?: number
  risk_per_trade?: number
  total_asset?: number
  entry_price?: number
  raw_qty?: number
  quantity?: number
  lot_size?: number
}

export interface ChanDrillSizing {
  available: boolean
  code: string
  day: string
  total_asset: number
  atr: number
  entry_price: number | null
  struct_stop: number | null
  computed: ChanDrillComputed | null
  violations?: string[]
  error: string
  formula: string
  struct_stop_source?: string
}

export interface ChanDrillClamp {
  kind: string
  from: number
  to: number
  limit_up?: number
  limit_down?: number
  base?: number
  ratio?: number
  bound?: number
}

export interface ChanDrillPricing {
  available: boolean
  code: string
  day: string
  bar: string
  basis_price: number | null
  tick: number | null
  raw_price: number | null
  limit: { prev_close: number; up: number; down: number } | null
  cage: {
    supported: boolean
    base?: number
    base_source?: string
    base_kind?: string
    ratio?: number | null
    board?: string
    upper?: number
    reason?: string
  } | null
  clamps: ChanDrillClamp[]
  final_price: number | null
  amount: number | null
  position_pct: number | null
  error: string
  note: string
  limit_error?: string
}

export interface ChanDrillRouting {
  window: string
  manual_steps: string[]
  auto_steps: string[]
  difference: string
  mock: {
    code: string
    name: string | null
    direction: string
    price: number | null
    quantity: number | null
    order_ref: string
    note: string
  }
}

export interface ChanDrillData {
  mode: 'drill'
  disclaimer: string
  isolation: { writes: string[]; live_calls: string[]; note: string }
  selection_day: string
  preferred_trade_day: string
  samples_note: string
  entry_profile: ChanEntryProfile
  pool: ChanDrillPool
  judgment: {
    hit: ChanDrillJudgment
    miss: ChanDrillJudgment
    bar_closes: string[]
    tradable_bars: string[]
  }
  sizing: ChanDrillSizing
  pricing: ChanDrillPricing
  reference_sheet: {
    sheet_id: number
    trade_date: string
    code: string
    name: string | null
    status: string
    quantity: number
    position_ratio: number | null
    tier: string | null
    clipped_stop: number | null
    total_asset: number | null
  } | null
  routing: ChanDrillRouting
}

export async function getChanDrill(params: {
  date?: string
  total_asset?: number
  hit_code?: string
  miss_code?: string
} = {}) {
  const res = await api.get<ApiResponse<ChanDrillData>>('/chan/drill', {
    params,
    timeout: 120000,   // 首次要读链路留档 + 逐根判定，给足时间
  })
  return res.data.data
}

// ---------------- 入场口径档位（strict / loose / doc，2026-12-02；doc 2026-12-19） ----------------
// doc = 文档口径：六道入场闸与减半沿用 strict 全开，仅关闭威科夫≥2 / 均线≥5 两道三步法闸

export type ChanEntryProfileMode = 'strict' | 'loose' | 'doc'

export interface ChanEntryProfileGate {
  key: string
  label: string
  enabled: boolean
  explicit?: boolean
}

export interface ChanEntryProfileInFlight {
  known: boolean
  count: number
  items: Array<{
    sheet_id: number
    code: string
    name: string | null
    trade_date: string
    status: string
    signal_type: string
    entry_profile: string
    entry_profile_label: string
  }>
  current?: string
  note?: string
  reason?: string
}

export interface ChanEntryProfile {
  entry_profile: ChanEntryProfileMode
  entry_profile_label: string
  switches: Record<string, boolean>
  gates: ChanEntryProfileGate[]
  hold: ChanEntryProfileGate[]
  three_step?: ChanEntryProfileGate[]
  modes?: Array<{ key: string; label: string; defaults: Record<string, boolean> }>
  cache_tag?: string
  note?: string
  in_flight: ChanEntryProfileInFlight
}

export async function getChanEntryProfile() {
  const res = await api.get<ApiResponse<ChanEntryProfile>>('/chan/entry-profile')
  return res.data.data
}

export async function setChanEntryProfile(payload: {
  entry_profile: ChanEntryProfileMode
  operator: string
  reason: string
}) {
  const res = await api.post<ApiResponse<ChanEntryProfile & { changed: boolean; from: string; to: string }>>(
    '/chan/entry-profile', payload,
  )
  return res.data.data
}

// ---- 30 分钟确认口径（第二级，全局开关，复盘=实盘同源） ----

export type ChanConfirmModeKey = 'last_bar' | 'any_bar' | 'state_bar' | 'alive_bar'

export interface ChanConfirmModeOption {
  key: ChanConfirmModeKey
  label: string
  description: string
  current: boolean
}

export interface ChanConfirmMode {
  confirm_mode: ChanConfirmModeKey
  confirm_mode_label: string
  modes: ChanConfirmModeOption[]
  options: string[]
  scope_note: string
  inherited_by_live: boolean
}

export async function getChanConfirmMode() {
  const res = await api.get<ApiResponse<ChanConfirmMode>>('/chan/confirm-mode')
  return res.data.data
}

export async function setChanConfirmMode(payload: {
  confirm_mode: ChanConfirmModeKey
  operator: string
  reason: string
}) {
  const res = await api.post<ApiResponse<ChanConfirmMode & { changed: boolean; from: string; to: string }>>(
    '/chan/confirm-mode', payload,
  )
  return res.data.data
}
