import { api, type ApiResponse } from './index'

// 缠论 v1.2 独立线 API（/api/chan）。纪律数值不在此处，来自 vendored FROZEN_V12。

export interface ChanCoverage {
  coverage_from: string | null
  mode: 'full' | 'restricted'
  n_symbols?: number
}

export interface ChanReviewDateInfo extends ChanCoverage {
  dates: string[]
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
}

export async function getChanReviewDates() {
  const res = await api.get<ApiResponse<ChanReviewDateInfo>>('/chan/review/dates')
  return res.data.data
}

export async function getChanReview(date: string) {
  const res = await api.get<ApiResponse<{ date: string; markdown: string | null; error?: string }>>(
    '/chan/review', { params: { date } })
  return res.data.data
}

export async function rebuildChanReview(date: string) {
  const res = await api.post<ApiResponse<{ date: string; status: string; error?: string }>>(
    '/chan/review/rebuild', { date })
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

export async function getChanSheets(status?: string) {
  const res = await api.get<ApiResponse<ChanSheet[]>>('/chan/sheet', { params: { status } })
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
