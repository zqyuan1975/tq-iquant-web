import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// 会话 CRUD/启停 + 工作台历史查询 + 组合选单全走 ../api 客户端（import 的即 mock 的 vi.fn）
const { mockGetLiveSessions, mockCreateLiveSession, mockUpdateLiveSession, mockStartLiveSession, mockStopLiveSession, mockGetLiveChannel, mockTestLiveChannel, mockGetLiveSession, mockGetWatchdogStatus, mockGetLiveAccountPreview, mockResetLiveBaseline, mockGetLiveParamsDrift, mockGetLiveCashFlows, mockCreateLiveCashFlow, mockReverseLiveCashFlow, mockGetLiveStopAudits, mockGetLiveReports, mockGenerateLiveReport, mockGetLivePortfolioDaily, mockGetLiveDataHealth, mockGetLivePositionScopes, mockSetLivePositionScope, mockAdjustLivePosition, mockGetLiveReconciliationDiffs, mockResolveLiveReconciliationDiff, mockGetEmergencyState, mockPauseAllSessions, mockResumeAllSessions, mockSubmitManualOrder, mockGetManualActions, mockGetBridgeStatus, mockGetAccountRisk, mockUpdateAccountRisk, mockRecoverAccountRisk, mockGetChannelHealth } = vi.hoisted(() => ({
  mockGetLiveSessions: vi.fn(),
  mockCreateLiveSession: vi.fn(),
  mockUpdateLiveSession: vi.fn(),
  mockStartLiveSession: vi.fn(),
  mockStopLiveSession: vi.fn(),
  mockGetLiveChannel: vi.fn(),
  mockTestLiveChannel: vi.fn(),
  mockGetLiveSession: vi.fn(),
  mockGetWatchdogStatus: vi.fn(),
  mockGetLiveAccountPreview: vi.fn(),
  mockResetLiveBaseline: vi.fn(),
  mockGetLiveParamsDrift: vi.fn(),
  mockGetLiveCashFlows: vi.fn(),
  mockCreateLiveCashFlow: vi.fn(),
  mockReverseLiveCashFlow: vi.fn(),
  mockGetLiveStopAudits: vi.fn(),
  mockGetLiveReports: vi.fn(),
  mockGenerateLiveReport: vi.fn(),
  mockGetLivePortfolioDaily: vi.fn(),
  mockGetLiveDataHealth: vi.fn(),
  mockGetLivePositionScopes: vi.fn(),
  mockSetLivePositionScope: vi.fn(),
  mockAdjustLivePosition: vi.fn(),
  mockGetLiveReconciliationDiffs: vi.fn(),
  mockResolveLiveReconciliationDiff: vi.fn(),
  mockGetEmergencyState: vi.fn(),
  mockPauseAllSessions: vi.fn(),
  mockResumeAllSessions: vi.fn(),
  mockSubmitManualOrder: vi.fn(),
  mockGetManualActions: vi.fn(),
  mockGetBridgeStatus: vi.fn(),
  mockGetAccountRisk: vi.fn(),
  mockUpdateAccountRisk: vi.fn(),
  mockRecoverAccountRisk: vi.fn(),
  mockGetChannelHealth: vi.fn(),
}))
vi.mock('../api', () => ({
  getLiveSessions: mockGetLiveSessions,
  createLiveSession: mockCreateLiveSession,
  updateLiveSession: mockUpdateLiveSession,
  startLiveSession: mockStartLiveSession,
  stopLiveSession: mockStopLiveSession,
  getLiveChannel: mockGetLiveChannel,
  testLiveChannel: mockTestLiveChannel,
  getWatchdogStatus: mockGetWatchdogStatus,
  getLiveAccountPreview: mockGetLiveAccountPreview,
  resetLiveBaseline: mockResetLiveBaseline,
  getLiveParamsDrift: mockGetLiveParamsDrift,
  getLiveCashFlows: mockGetLiveCashFlows,
  createLiveCashFlow: mockCreateLiveCashFlow,
  reverseLiveCashFlow: mockReverseLiveCashFlow,
  getLiveStopAudits: mockGetLiveStopAudits,
  getLiveReconciliationReports: mockGetLiveReports,
  generateLiveReconciliationReport: mockGenerateLiveReport,
  getLivePortfolioDaily: mockGetLivePortfolioDaily,
  getLiveDataHealth: mockGetLiveDataHealth,
  getLivePositionScopes: mockGetLivePositionScopes,
  setLivePositionScope: mockSetLivePositionScope,
  adjustLivePosition: mockAdjustLivePosition,
  getLiveReconciliationDiffs: mockGetLiveReconciliationDiffs,
  resolveLiveReconciliationDiff: mockResolveLiveReconciliationDiff,
  getEmergencyState: mockGetEmergencyState,
  pauseAllSessions: mockPauseAllSessions,
  resumeAllSessions: mockResumeAllSessions,
  submitManualOrder: mockSubmitManualOrder,
  submitManualTrade: vi.fn(),
  manualClosePosition: vi.fn(),
  adjustLiveCash: vi.fn(),
  getManualActions: mockGetManualActions,
  getLiveSessionBridgeStatus: mockGetBridgeStatus,
  getLiveAccountRisk: mockGetAccountRisk,
  updateLiveAccountRisk: mockUpdateAccountRisk,
  recoverLiveAccountRisk: mockRecoverAccountRisk,
  getLiveSessionChannelHealth: mockGetChannelHealth,
  getLivePositions: vi.fn(),
  getLiveOrders: vi.fn(),
  getLiveTrades: vi.fn(),
  getLiveDecisions: vi.fn(),
  getDailyRiskJudgements: vi.fn(),
  getLiveSignals: vi.fn(),
  getLiveSession: mockGetLiveSession,
  getTheoryVsLive: vi.fn(),
  getBacktestRecords: vi.fn(),
  backfillLiveMinute: vi.fn(),
  getPortfolios: vi.fn(),
  getFormulas: vi.fn(),
  listPendingChanges: vi.fn(),
  discardPendingChange: vi.fn(),
  sendUserBlock: vi.fn(),
}))

// happy-dom 无 EventSource,用可手动 emit 的 fake
class FakeEventSource {
  static instances: FakeEventSource[] = []
  url: string
  close = vi.fn()
  onopen: (() => void) | null = null
  private listeners: Record<string, ((e: { data: string }) => void)[]> = {}
  constructor(url: string) {
    this.url = url
    FakeEventSource.instances.push(this)
    // 真实 EventSource 连接成功后异步触发 onopen
    queueMicrotask(() => {
      if (this.onopen) this.onopen()
    })
  }
  addEventListener(type: string, cb: (e: { data: string }) => void) {
    if (!this.listeners[type]) this.listeners[type] = []
    this.listeners[type].push(cb)
  }
  emit(type: string, data: unknown) {
    ;(this.listeners[type] || []).forEach((cb) => cb({ data: JSON.stringify(data) }))
  }
}

import LiveSessions from '../views/LiveSessions.vue'
import { getLiveSessions, createLiveSession, updateLiveSession, startLiveSession, stopLiveSession, getLivePositions, getLiveOrders, getLiveTrades, getLiveDecisions, getDailyRiskJudgements, getLiveSignals, getPortfolios, getLiveChannel, testLiveChannel, sendUserBlock, getFormulas, getLiveSession, getWatchdogStatus, getLiveAccountPreview, resetLiveBaseline, getLiveParamsDrift, getLiveCashFlows, createLiveCashFlow, reverseLiveCashFlow, getLiveStopAudits, generateLiveReconciliationReport, getLivePortfolioDaily, getLiveDataHealth, backfillLiveMinute, getTheoryVsLive, getBacktestRecords } from '../api'
import { deriveBlockCode } from '../utils/blockCode'

const runningSession = { id: 7, name: '模拟盘A', mode: 'simulation', status: 'running', started_at: null, stopped_at: null, portfolio_ids: [] }
const stoppedSession = { id: 8, name: '模拟盘B', mode: 'simulation', status: 'stopped', started_at: null, stopped_at: null, portfolio_ids: [] }

beforeEach(() => {
  vi.clearAllMocks()
  FakeEventSource.instances = []
  vi.stubGlobal('EventSource', FakeEventSource)
  // 停止二次确认默认放行（个别用例改成 false 验证取消路径）
  vi.stubGlobal('confirm', vi.fn(() => true))
  // 多账户横幅关闭状态持久化在 localStorage：用例间清掉，避免前一个用例影响后一个
  localStorage.removeItem('iquant.live.multi-account-banner.dismissed')
  // 历史查询/组合默认空
  ;(getLiveSessions as any).mockResolvedValue([])
  ;(createLiveSession as any).mockResolvedValue({ id: 99, status: 'stopped' })
  ;(updateLiveSession as any).mockResolvedValue({ effective_at: 'now', message: '已保存' })
  ;(startLiveSession as any).mockResolvedValue({ id: 7, status: 'running' })
  ;(stopLiveSession as any).mockResolvedValue({ id: 7, status: 'stopped' })
  ;(getLivePositions as any).mockResolvedValue([])
  ;(getLiveOrders as any).mockResolvedValue([])
  ;(getLiveTrades as any).mockResolvedValue([])
  ;(getLiveDecisions as any).mockResolvedValue({ summary: [], events: [] })
  ;(getDailyRiskJudgements as any).mockResolvedValue({
    start: '', end: '', items: [], warnings: [],
    summary: { triggered: 0, unauthorized: 0, ordered: 0 },
  })
  ;(getLiveSignals as any).mockResolvedValue({ items: [], total: 0 })
  ;(getLiveSession as any).mockResolvedValue({ account_snapshot: null, trading_calendar: null })
  ;(getWatchdogStatus as any).mockResolvedValue({ running: true, active_alarms: [] })
  ;(getPortfolios as any).mockResolvedValue([])
  ;(getFormulas as any).mockResolvedValue([])
  // 真实总资产预览默认取不到（null → 不做超上限拦截，按「通道未就绪」展示）
  ;(getLiveAccountPreview as any).mockResolvedValue({ total_asset: null, available: null, captured_at: null })
  ;(resetLiveBaseline as any).mockResolvedValue({ portfolio_id: 1, baseline: null })
  ;(getLiveParamsDrift as any).mockResolvedValue({
    backtest_record_id: null, checked: false, drifted: false, fields: [], block_enabled: false,
  })
  ;(getLiveCashFlows as any).mockResolvedValue({ flows: [], net_inflow: [], total_net_inflow: '0' })
  ;(createLiveCashFlow as any).mockResolvedValue({ id: 1, net_inflow: '10000' })
  ;(reverseLiveCashFlow as any).mockResolvedValue({ id: 2, reversal_of_id: 1, net_inflow: '0' })
  ;(getLiveStopAudits as any).mockResolvedValue({ items: [], path: '' })
  ;(mockGetLiveReports as any).mockResolvedValue([])
  ;(generateLiveReconciliationReport as any).mockResolvedValue({ id: 1, report_date: '2026-11-28' })
  ;(getLivePortfolioDaily as any).mockResolvedValue([])
  ;(getLiveChannel as any).mockResolvedValue({
    engine: 'iquant',
    active: 'iquant_bridge',
    label: 'QMT 通道',
    online: null,
    engines: [
      { key: 'iquant', channel: 'iquant_bridge', label: 'QMT 通道', configured: true, detail: '' },
      { key: 'tdx', channel: 'tdx_tq', label: '通达信 TQ 交易', configured: true, detail: '' },
      { key: 'ths', channel: 'ths_ui', label: '同花顺独立交易（UI 自动化）', configured: true, detail: '' },
    ],
    ths_ui: { enabled: false, available: false, window_title: '网上股票交易系统5.0', client_exe_path: '', driver: 'clipboard' },
    bridge: { simulation: 'http://127.0.0.1:8790', live: 'http://127.0.0.1:8791' },
  })
  ;(testLiveChannel as any).mockResolvedValue({ ok: true, channel: 'iquant_bridge', base_url: 'http://127.0.0.1:8790' })
  ;(mockGetLivePositionScopes as any).mockResolvedValue({ session_id: 0, enabled_codes: [], items: [] })
  ;(mockGetLiveReconciliationDiffs as any).mockResolvedValue({ session_id: 0, diffs: [], status_counts: {} })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('LiveSessions.vue SSE 事件日志面板', () => {
  it('存在运行中 session 时自动连接其 SSE 流', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession, stoppedSession])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(FakeEventSource.instances.length).toBe(1)
    expect(FakeEventSource.instances[0].url).toBe('/api/live/sessions/7/stream')
    expect(w.text()).toContain('已连接')
    w.unmount()
  })

  it('后端开机自启稍后拉起会话 → 页面轮询自动切到运行中并接上 SSE', async () => {
    vi.useFakeTimers()
    try {
      ;(getLiveSessions as any)
        .mockResolvedValueOnce([{ ...stoppedSession, id: 7, autostart: true }])
        .mockResolvedValue([runningSession])
      const w = mount(LiveSessions)
      await flushPromises()
      expect(w.text()).toContain('已停止')
      expect(FakeEventSource.instances.length).toBe(0)

      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()

      expect(w.text()).toContain('运行中')
      expect(FakeEventSource.instances.length).toBe(1)
      expect(FakeEventSource.instances[0].url).toBe('/api/live/sessions/7/stream')
      w.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('signal/order/risk 事件渲染为可读日志,ping 跳过', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    es.emit('signal', { signal_type: 'OPEN', signal_name: 'open_sig', stock_code: '600000.SH' })
    es.emit('order', { trade_type: 'BUY', stock_code: '600000.SH', status: 'submitted', quantity: 100, price: 10.5 })
    es.emit('risk', { rule: 'max_drawdown', message: '最大回撤熔断触发（累计 1 次）' })
    es.emit('ping', { time: '2026-08-05T14:30:00' })
    await flushPromises()

    expect(w.text()).toContain('[OPEN] open_sig 600000.SH')
    expect(w.text()).toContain('买入 600000.SH 100股 @ 10.5')
    expect(w.text()).toContain('最大回撤熔断: 最大回撤熔断触发（累计 1 次）')
    // ping 不进日志
    expect(w.text()).not.toContain('14:30')
    w.unmount()
  })

  it('点停止 → 关闭事件流', async () => {
    ;(getLiveSessions as any).mockResolvedValueOnce([runningSession])
    ;(stopLiveSession as any).mockResolvedValue({ id: 7, status: 'stopped' })
    // 停止后 load 返回 stopped,不再自动重连
    ;(getLiveSessions as any).mockResolvedValueOnce([stoppedSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))!
    await stopBtn.trigger('click')
    await flushPromises()

    expect(stopLiveSession).toHaveBeenCalledWith(7)
    expect(es.close).toHaveBeenCalled()
    expect(w.text()).toContain('未连接')
    w.unmount()
  })

  it('停止二次确认：取消 → 不发停止请求', async () => {
    ;(getLiveSessions as any).mockResolvedValueOnce([runningSession])
    const confirmSpy = vi.fn((_message?: string) => false)
    vi.stubGlobal('confirm', confirmSpy)
    const w = mount(LiveSessions)
    await flushPromises()

    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))!
    await stopBtn.trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalledTimes(1)
    const text = String(confirmSpy.mock.calls[0][0])
    // 文案必须写清后果：跳过当日日终/收盘清扫/风控，且需重启才能补跑
    expect(text).toContain('14:30')
    expect(text).toContain('15:05')
    expect(text).toContain('需重新启动')
    expect(stopLiveSession).not.toHaveBeenCalled()
    w.unmount()
  })

  it('卸载时关闭事件流', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    w.unmount()
    expect(es.close).toHaveBeenCalled()
  })

  it('P1-4：启用提前收盘价的会话显示状态条（今日已执行 + 判定/委托/删/跳/翻计数）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...runningSession,
      advance_close_enabled: true,
      advance_close_time: '14:52',
      advance_close_done_date: '2026-12-24',
      advance_close_today: {
        date: '2026-12-24', enabled: true, time: '14:52', done: true,
        judged: 17, ordered: 5, filled: 4, canceled: 1, skipped: 3,
        reversed: 1, supplemented: 2,
      },
    }])
    const w = mount(LiveSessions)
    await flushPromises()

    const badge = w.find('[data-test="session-advance-close-status"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('提前收盘')
    expect(badge.text()).toContain('判17')
    expect(badge.text()).toContain('单5')
    expect(badge.text()).toContain('成4')
    expect(badge.text()).toContain('撤1')
    expect(badge.text()).toContain('跳3')
    expect(badge.text()).toContain('翻1')
    // 撤单/跳过 > 0 → 橙色（需要关注的收口结果）
    expect(badge.classes()).toContain('badge-orange')
    w.unmount()
  })

  it('P1-4：未启用提前收盘价的会话不显示状态条', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    expect(w.find('[data-test="session-advance-close-status"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('LiveSessions.vue 工作台(B4b)', () => {
  it('连接运行中 session → 加载三表历史', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '600000.SH', quantity: 700, avg_cost: 10.5, market_value: 7350, portfolio_id: 1, strategy_id: 1 },
    ])
    ;(getLiveOrders as any).mockResolvedValue([
      { id: 3, stock_code: '600000.SH', trade_type: 'BUY', status: 'filled',
        quantity: 100, price: 10.5, filled_quantity: 100, filled_price: 10.5,
        error_message: null, bar_time: '2026-08-05T10:30:00' },
    ])
    ;(getLiveTrades as any).mockResolvedValue([
      { id: 1, stock_code: '600000.SH', trade_type: 'BUY', price: 10.5,
        quantity: 600, amount: 6300, trade_time: '2026-08-05T10:31:00' },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(getLivePositions).toHaveBeenCalledWith(7)
    expect(getLiveOrders).toHaveBeenCalledWith(7)
    expect(getLiveTrades).toHaveBeenCalledWith(7, expect.objectContaining({ start_date: expect.any(String) }))

    // 默认展示持仓表历史行
    expect(w.text()).toContain('600000.SH')
    expect(w.text()).toContain('700')
    w.unmount()
  })

  it('持仓 tab 切到委托 → 显示委托历史;切到成交 → 显示成交历史', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveOrders as any).mockResolvedValue([
      { id: 3, stock_code: '000001.SZ', trade_type: 'SELL', status: 'submitted',
        quantity: 200, price: null, filled_quantity: 0, filled_price: null,
        error_message: null, bar_time: null },
    ])
    ;(getLiveTrades as any).mockResolvedValue([
      { id: 2, stock_code: '000001.SZ', trade_type: 'SELL', price: 11.0,
        quantity: 100, amount: 1100, trade_time: '2026-08-05T10:35:00' },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    const ordersTab = w.findAll('button').find((b) => b.text().includes('委托'))!
    await ordersTab.trigger('click')
    expect(w.text()).toContain('000001.SZ')
    expect(w.text()).toContain('已提交')

    const tradesTab = w.findAll('button').find((b) => b.text().includes('成交'))!
    await tradesTab.trigger('click')
    expect(w.text()).toContain('1100')
    w.unmount()
  })

  it('委托 tab：deferred 等待提示走「状态说明」列，错误列留空不出红字', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    // 委托表默认只看今日：用北京今日日期，避免被日期过滤掉
    const todayCst = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)
    ;(getLiveOrders as any).mockResolvedValue([
      { id: 21, stock_code: '600000.SH', trade_type: 'BUY', status: 'deferred',
        quantity: 100, price: 10.5, filled_quantity: 0, filled_price: null,
        // 后端已剥离历史 marker，error 只剩真错误
        error_message: '',
        bar_time: `${todayCst}T00:00:00+08:00`,
        status_note: { code: 'deferred_daily_next_open', text: `等 T+1 开盘（信号日 ${todayCst}）` } },
      { id: 22, stock_code: '000001.SZ', trade_type: 'BUY', status: 'rejected',
        quantity: 100, price: 10, filled_quantity: 0, filled_price: null,
        error_message: '资金不足', bar_time: `${todayCst}T10:05:00+08:00` },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('委托'))!.trigger('click')
    await flushPromises()

    // 状态说明列：等待提示是灰/蓝角标，不是错误
    const notes = w.findAll('[data-test="order-status-note"]')
    expect(notes.length).toBe(2)
    expect(notes[0].text()).toContain(`等 T+1 开盘（信号日 ${todayCst}）`)
    expect(notes[0].find('.badge').classes()).toContain('badge-gray')
    expect(w.text()).not.toContain('waiting_first_bar')
    // 错误列：deferred 行留空，真错误行才出红字
    const errors = w.findAll('[data-test="order-error"]')
    expect(errors[0].text()).toBe('')
    expect(errors[1].text()).toContain('资金不足')
    // 日线级委托时间列不出现 00:00:00
    expect(w.text()).toContain(`${todayCst}（日线）`)
    expect(w.text()).not.toContain('00:00:00')
    w.unmount()
  })

  it('成交页签默认只看今日（时间列标日期，切「全部」可查看历史成交）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const todayIso = new Date().toISOString()
    const yestIso = new Date(Date.now() - 86400000).toISOString()
    ;(getLiveTrades as any).mockResolvedValue([
      { id: 11, stock_code: '600519.SH', trade_type: 'BUY', price: 10,
        quantity: 100, amount: 1000, trade_time: todayIso },
      { id: 12, stock_code: '601318.SH', trade_type: 'SELL', price: 20,
        quantity: 100, amount: 2000, trade_time: yestIso },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('成交'))!.trigger('click')

    // 默认今日：只显示今天的成交，且时间列带「今天」日期标注
    expect(w.text()).toContain('600519.SH')
    expect(w.text()).not.toContain('601318.SH')
    expect(w.text()).toContain('今天')
    // 默认请求带 start_date（服务端预筛；不删任何记录）
    expect(getLiveTrades).toHaveBeenCalledWith(7, expect.objectContaining({ start_date: expect.any(String) }))

    // 切「全部」→ 历史成交仍可查看，时间列标「昨天」
    await w.find('select[aria-label="成交时间范围"]').setValue('all')
    await flushPromises()
    expect(w.text()).toContain('601318.SH')
    expect(w.text()).toContain('昨天')
    w.unmount()
  })

  it('SSE position 事件 → 持仓表 upsert(新 code 追加/同 code 替换)', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    es.emit('position', { stock_code: '600000.SH', quantity: 600, avg_cost: 10.2, market_value: 6120 })
    await flushPromises()
    expect(w.text()).toContain('6120')

    // 同 code 新快照替换,不重复
    es.emit('position', { stock_code: '600000.SH', quantity: 700, avg_cost: 10.5, market_value: 7350 })
    await flushPromises()
    const cells = w.findAll('td').filter((c) => c.text() === '700')
    expect(cells.length).toBe(1)
    w.unmount()
  })

  it('持仓表显示序号 + 组合/子策略名,同票多子策略分多行', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '600000.SH', quantity: 300, avg_cost: 10, market_value: 3000, portfolio_id: 1, strategy_id: 1 },
      { stock_code: '600000.SH', quantity: 200, avg_cost: 12, market_value: 2400, portfolio_id: 1, strategy_id: 2 },
    ])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [
        { id: 1, name: '日线趋势', portfolio_id: 1 },
        { id: 2, name: '周线低吸', portfolio_id: 1 },
      ] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    // 表头含序号列
    expect(w.text()).toContain('序号')
    // 组合/子策略名
    expect(w.text()).toContain('稳健组合')
    expect(w.text()).toContain('日线趋势')
    expect(w.text()).toContain('周线低吸')
    // 同票两行：代码单元格出现两次
    const codeCells = w.findAll('td').filter((c) => c.text() === '600000.SH')
    expect(codeCells.length).toBe(2)
    w.unmount()
  })

  it('SSE 同票不同子策略 position 事件 → 两行独立 upsert', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    es.emit('position', { portfolio_id: 1, strategy_id: 1, stock_code: '600000.SH', quantity: 300, avg_cost: 10, market_value: 3000 })
    es.emit('position', { portfolio_id: 1, strategy_id: 2, stock_code: '600000.SH', quantity: 200, avg_cost: 12, market_value: 2400 })
    await flushPromises()

    const codeCells = w.findAll('td').filter((c) => c.text() === '600000.SH')
    expect(codeCells.length).toBe(2)
    expect(w.text()).toContain('3000')
    expect(w.text()).toContain('2400')
    w.unmount()
  })

  it('持仓 tab 来源列：策略持仓（蓝）/ 原有持仓（灰），外部行组合/子策略显示 —', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '600000.SH', quantity: 300, avg_cost: 10, market_value: 3000, portfolio_id: 1, strategy_id: 1, source: 'strategy' },
      { stock_code: '000001.SZ', quantity: 1000, avg_cost: 12, market_value: 13000, portfolio_id: null, strategy_id: null, source: 'external' },
    ])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [{ id: 1, name: '日线趋势', portfolio_id: 1 }] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    // 表头含「来源」列
    expect(w.text()).toContain('来源')
    const posTable = w.findAll('table').find((t) => t.text().includes('来源'))!
    const rows = posTable.findAll('tbody tr')
    expect(rows.length).toBe(2)
    // 策略行：蓝色「策略持仓」徽章 + 组合/子策略名
    const badge0 = rows[0].find('.badge')
    expect(badge0.text()).toBe('策略持仓')
    expect(badge0.classes()).toContain('badge-blue')
    expect(rows[0].text()).toContain('稳健组合')
    expect(rows[0].text()).toContain('日线趋势')
    // 外部行：灰色「原有持仓」徽章 + 组合/子策略列显示 —
    const badge1 = rows[1].find('.badge')
    expect(badge1.text()).toBe('原有持仓')
    expect(badge1.classes()).toContain('badge-gray')
    expect(rows[1].text()).toContain('000001.SZ')
    expect(rows[1].text()).toContain('—')
    w.unmount()
  })

  it('持仓 tab 名额口径说明：平台仓 / 账户全仓并排，解释 actual 不是持仓数', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '600000.SH', quantity: 300, avg_cost: 10, market_value: 3000,
        portfolio_id: 1, strategy_id: 1, source: 'strategy', platform_quantity: 300 },
      { stock_code: '000001.SZ', quantity: 1000, avg_cost: 12, market_value: 13000,
        portfolio_id: null, strategy_id: null, source: 'external', platform_quantity: 0 },
    ])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [{ id: 1, name: '日线趋势', portfolio_id: 1 }] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    // 名额口径说明：平台仓 1 只 / 账户全仓（无快照 → 0 只）
    const hint = w.find('[data-test="slot-metric-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('平台仓')
    expect(hint.text()).toContain('账户全仓')
    expect(hint.text()).toContain('已占名额')
    // 持仓表新增「平台仓/全仓」列：平台仓 300 / 全仓 300，外部仓 0 / 1000
    const posTable = w.findAll('table').find((t) => t.text().includes('平台仓/全仓'))!
    expect(posTable).toBeTruthy()
    const rows = posTable.findAll('tbody tr')
    expect(rows[0].text()).toContain('300 / 300')
    expect(rows[1].text()).toContain('0 / 1000')
    w.unmount()
  })

  it('持仓 tab 池外仓单列「池外（不参与业绩）」：池外行不再混在策略持仓表里', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '600000.SH', quantity: 300, avg_cost: 10, market_value: 3000,
        portfolio_id: 1, strategy_id: 1, source: 'strategy', out_of_pool: false },
      // 池外外部仓（后端 engine_external_positions 打 out_of_pool=true）
      { stock_code: '002745.SZ', quantity: 5300, avg_cost: 10.221, market_value: 54171,
        portfolio_id: null, strategy_id: null, source: 'external', out_of_pool: true },
      // 旧接口无 out_of_pool → 降级不显示、不报错
      { stock_code: '600888.SH', quantity: 900, avg_cost: 10.99, market_value: 7893,
        portfolio_id: 1, strategy_id: 1, source: 'strategy' },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    // 主表（参与业绩）：只剩两行，池外行不在这里
    const posTable = w.findAll('table').find((t) => t.text().includes('来源'))!
    const rows = posTable.findAll('tbody tr')
    expect(rows.length).toBe(2)
    expect(posTable.text()).not.toContain('002745.SZ')

    // 池外单表：标题 + 一行池外仓 + 橙标「池外·不参与业绩」
    expect(w.text()).toContain('池外（不参与业绩）')
    const oopTable = w.findAll('table').find((t) => t.text().includes('市值（参考）'))!
    const oopRows = oopTable.findAll('tbody tr')
    expect(oopRows.length).toBe(1)
    expect(oopRows[0].text()).toContain('002745.SZ')
    expect(oopRows[0].text()).toContain('5300')
    const badge = oopRows[0].findAll('.badge').find((b) => b.text().includes('池外'))!
    expect(badge.text()).toBe('池外·不参与业绩')
    expect(badge.classes()).toContain('badge-orange')
    expect(badge.attributes('title')).toContain('不进虚拟现金/净值/回撤分母')
    expect(badge.attributes('title')).toContain('不占槽位')
    expect(badge.attributes('title')).toContain('不代卖')
    // 说明文案点明不计入虚拟净值
    expect(w.text()).toContain('不计入虚拟净值')
    w.unmount()
  })

  it('持仓「代卖授权」：未授权→确认框展示整仓/价格/金额→确认后按代码调接口', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '002922.SZ', quantity: 2500, avg_cost: 10, market_value: 25000,
        portfolio_id: 1, strategy_id: 1, source: 'strategy', out_of_pool: false },
    ])
    ;(mockGetLivePositionScopes as any).mockResolvedValue({
      session_id: 7, enabled_codes: [], items: [],
    })
    ;(mockSetLivePositionScope as any).mockResolvedValue({
      session_id: 7, code: '002922.SZ', enabled: true, changed: true,
      updated_by: '无鉴权，无法识别操作者', effective_at: 'next_tick',
      message: '已放开代卖授权：002922.SZ',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const btn = w.find('[data-test="position-scope-toggle"]')
    expect(btn.exists()).toBe(true)
    expect(btn.text()).toContain('未授权')
    await btn.trigger('click')

    // 二次确认：展示整仓数量 / 当前价（市值÷数量）/ 预估金额；未确认不下单
    const modal = w.find('[data-test="position-scope-modal"]')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('2500 股')
    expect(modal.text()).toContain('10.000')
    expect(modal.text()).toContain('25000.00')
    expect(mockSetLivePositionScope).not.toHaveBeenCalled()

    await w.find('[data-test="position-scope-confirm"]').trigger('click')
    await flushPromises()

    expect(mockSetLivePositionScope).toHaveBeenCalledWith(7, '002922.SZ', true)
    expect(w.find('[data-test="position-scope-modal"]').exists()).toBe(false)
    expect(w.text()).toContain('已放开代卖授权：002922.SZ')
    expect(w.find('[data-test="position-scope-toggle"]').text()).toContain('已授权')
    w.unmount()
  })

  it('池外仓不显示「代卖授权」开关（与 sell_scope 无关）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '002745.SZ', quantity: 5300, avg_cost: 10.221, market_value: 54171,
        portfolio_id: null, strategy_id: null, source: 'external', out_of_pool: true },
    ])
    ;(mockGetLivePositionScopes as any).mockResolvedValue({
      session_id: 7, enabled_codes: [], items: [],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    expect(w.find('[data-test="position-scope-toggle"]').exists()).toBe(false)
    w.unmount()
  })

  it('SSE position 事件未带 attribution → 保留已有兜底徽标', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([
      { stock_code: '002745.SZ', quantity: 5300, avg_cost: 10.221, market_value: 54171,
        portfolio_id: 1, strategy_id: 1, source: 'strategy', attribution: 'fallback' },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    es.emit('position', { portfolio_id: 1, strategy_id: 1, stock_code: '002745.SZ',
      quantity: 5300, avg_cost: 10.221, market_value: 54171 })
    await flushPromises()

    expect(w.text()).toContain('池外·不参与风控')
    w.unmount()
  })

  it('持仓 tab 空态：提示原有持仓监视口径', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.text()).toContain('暂无持仓')
    // 池外仓与 sell_scope / 代卖授权无关（不进虚拟账本）
    expect(w.text()).toContain('池外仓不进虚拟账本、与卖出范围/代卖授权无关')
    expect(w.text()).toContain('未授权代卖')
    w.unmount()
  })

  it('SSE order/trade 事件 → 委托/成交表顶部插入', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    es.emit('order', { trade_type: 'BUY', stock_code: '600000.SH', status: 'submitted', quantity: 100, price: 10.5 })
    es.emit('trade', { trade_type: 'BUY', stock_code: '600000.SH', price: 10.5, quantity: 100, amount: 1050 })
    await flushPromises()

    const ordersTab = w.findAll('button').find((b) => b.text().includes('委托'))!
    await ordersTab.trigger('click')
    expect(w.text()).toContain('买入')

    const tradesTab = w.findAll('button').find((b) => b.text().includes('成交'))!
    await tradesTab.trigger('click')
    expect(w.text()).toContain('1050')
    w.unmount()
  })

  it('SSE rejected order 事件 → 委托表错误列显示 error_message', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]

    es.emit('order', {
      trade_type: 'BUY', stock_code: '600000.SH', status: 'rejected',
      quantity: 100, error_message: 'ths ui captcha_ocr disabled',
    })
    await flushPromises()

    const ordersTab = w.findAll('button').find((b) => b.text().includes('委托'))!
    await ordersTab.trigger('click')
    expect(w.text()).toContain('错误')
    expect(w.text()).toContain('ths ui captcha_ocr disabled')
    w.unmount()
  })

  it('决策/拦截 tab → 加载历史聚合+逐事件,SSE decision 实时插入', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveDecisions as any).mockResolvedValue({
      summary: [
        { gate: 'insufficient_funds', layer: 'capital_gate', action: 'reject',
          param_name: 'cash', param_value: null, count: 3,
          first_bar_time: '2026-08-28T10:00:00', last_bar_time: '2026-08-28T13:00:00',
          stock_count: 2, requested_qty_sum: 2000, final_qty_sum: 0 },
      ],
      events: [
        { id: 1, gate: 'insufficient_funds', layer: 'capital_gate', action: 'reject',
          stock_code: '000001.SZ', strategy_id: 1, bar_time: '2026-08-28T10:00:00',
          param_name: 'cash', param_value: null, actual_value: null,
          requested_qty: 1000, final_qty: 0, message: '开仓资金不足1手' },
      ],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    expect(getLiveDecisions).toHaveBeenCalledWith(7)

    const decTab = w.findAll('button').find((b) => b.text().includes('决策/拦截'))!
    await decTab.trigger('click')

    // 聚合行：闸门中文 + 次数
    expect(w.text()).toContain('资金不足拒单')
    expect(w.text()).toContain('开仓资金不足1手')
    // 历史逐事件行
    expect(w.text()).toContain('000001.SZ')
    // 原因列带 title，长文案可悬浮读全文
    expect(w.findAll('td').map((td) => td.attributes('title'))).toContain('开仓资金不足1手')

    // SSE 实时 decision 事件插入
    const es = FakeEventSource.instances[0]
    es.emit('decision', { gate: 'max_positions_full', layer: 'signal_gate', action: 'block',
      stock_code: '600000.SH', strategy_id: null, param_name: 'max_positions',
      param_value: 5, actual_value: 5, requested_qty: null, final_qty: null,
      message: '名额已满：平台仓 0 只 + 本 bar 已排队/在途 5 只 = 5 / 上限 5；账户全仓 0 只，600000.SH 不开新仓' })
    await flushPromises()
    expect(w.text()).toContain('名额已满')
    expect(w.text()).toContain('600000.SH')

    // >200 字符的池外清单：title 带完整原文（后端已不截断，前端不再二次裁剪）
    const longMsg = '柜台持有但不在任何组合股票池：' +
      Array.from({ length: 15 }, (_, i) => `00${2001 + i}.SZ×${100 * (i + 1)}`).join(', ') +
      '。这些为外部持仓，不参与策略风控与槽位、平台不代卖（仅在持仓列表展示）；如需纳入策略管理，请把代码加入对应组合股票池。'
    expect(longMsg.length).toBeGreaterThan(200)
    es.emit('decision', { gate: 'out_of_pool_position', layer: 'live_gate', action: 'notice',
      stock_code: null, strategy_id: null, param_name: 'out_of_pool_count',
      param_value: 15, actual_value: null, requested_qty: null, final_qty: null,
      message: longMsg })
    await flushPromises()
    expect(w.findAll('td').map((td) => td.attributes('title'))).toContain(longMsg)
    w.unmount()
  })

  it('决策表默认今日过滤；切到全部可见更早事件；聚合随筛选重算', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    const ev = (id: number, iso: string, code: string) => ({
      id, gate: 'stop_loss', layer: 'risk', action: 'sell', stock_code: code,
      strategy_id: 1, created_at: iso, bar_time: iso,
      param_name: 'stop_loss', param_value: 5, actual_value: 4.9,
      requested_qty: 100, final_qty: 100, message: '',
    })
    ;(getLiveDecisions as any).mockResolvedValue({
      summary: [],
      events: [
        ev(1, '2026-11-05T09:10:00+08:00', '600000.SH'),
        ev(2, '2026-11-05T09:20:00+08:00', '600888.SH'),
        ev(3, '2026-10-30T09:10:00+08:00', '000009.SZ'),
      ],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')

    // 默认今日：旧事件不可见，聚合次数=2（非全时段 3）
    expect(w.text()).not.toContain('000009.SZ')
    const sumTable = () => w.findAll('table').find((t) => t.text().includes('次数'))!
    expect(sumTable().findAll('tbody tr')[0].findAll('td')[5].text()).toBe('2')

    // 切到全部：更早事件出现，聚合次数=3
    await w.find('select[aria-label="决策时间范围"]').setValue('all')
    expect(w.text()).toContain('000009.SZ')
    expect(sumTable().findAll('tbody tr')[0].findAll('td')[5].text()).toBe('3')
    spy.mockRestore()
    w.unmount()
  })

  it('决策聚合显示成交笔数/转化率：重复触发按 order_id 只计 1 笔', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    const ev = (id: number) => ({
      id, gate: 'stop_loss', layer: 'risk', action: 'sell', stock_code: '600000.SH',
      strategy_id: 1, created_at: '2026-11-05T09:10:00+08:00',
      bar_time: '2026-11-05T09:10:00+08:00', param_name: 'stop_loss',
      param_value: 5, actual_value: 4.9, requested_qty: 100, final_qty: 100, message: '',
    })
    ;(getLiveDecisions as any).mockResolvedValue({ summary: [], events: [ev(1), ev(2)] })
    // 同一订单的 filled + partial 两条状态行 → 只算 1 笔成交
    ;(getLiveOrders as any).mockResolvedValue([
      { id: 9, stock_code: '600000.SH', trade_type: 'SELL', status: 'filled',
        quantity: 100, price: 10, filled_quantity: 100, filled_price: 10,
        error_message: null, bar_time: '2026-11-05T09:30:00+08:00' },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')

    expect(w.text()).toContain('成交笔数')
    expect(w.text()).toContain('转化率')
    const cells = w.findAll('table').find((t) => t.text().includes('次数'))!
      .findAll('tbody tr')[0].findAll('td')
    expect(cells[5].text()).toBe('2')      // 触发 2 次
    expect(cells[6].text()).toBe('1')      // 成交 1 笔（同订单去重）
    expect(cells[7].text()).toBe('50.0%')  // 1/2
    spy.mockRestore()
    w.unmount()
  })

  it('风控判定卡片：三态 + 执行结果 + 未授权代卖标记 + 日期/结果筛选', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const base = {
      strategy_id: 3, threshold: 0.05, avg_cost: 22.003, highest_price: 22.003,
    }
    ;(getDailyRiskJudgements as any).mockResolvedValue({
      start: '2026-12-01', end: '2026-12-01',
      summary: { triggered: 3, unauthorized: 1, ordered: 1 },
      warnings: [
        { trade_date: '2026-12-01', stock_code: '002922.SZ', condition: 'stop_loss',
          condition_cn: '固定止损', close_price: 19.91, avg_cost: 22.003,
          highest_price: 22.003, threshold: 0.05, trigger_pct: 9.51,
          reason: '风控已触发但未代卖：规则=stop_loss' },
      ],
      items: [
        { ...base, id: 1, trade_date: '2026-12-01', stock_code: '002922.SZ',
          phase: 'final', state: 'final', triggered: true, condition: 'stop_loss',
          condition_cn: '固定止损', close_price: 19.91, trigger_pct: 9.51,
          execution: 'scope_skip', unauthorized: true,
          skip_reason: '风控已触发但未代卖：规则=stop_loss', order: null },
        { ...base, id: 2, trade_date: '2026-12-01', stock_code: '600000.SH',
          phase: 'final', state: 'final', triggered: true, condition: 'trailing_stop',
          condition_cn: '移动止损', close_price: 10, trigger_pct: 3.2,
          execution: 'filled', unauthorized: false, skip_reason: null,
          order: { id: 9, status: 'filled', status_note: null, error_message: null,
                   quantity: 400, filled_quantity: 400, price: 10, filled_price: 10 } },
        { ...base, id: 3, trade_date: '2026-12-01', stock_code: '000001.SZ',
          phase: 'final', state: 'not_triggered', triggered: false, condition: '',
          condition_cn: '—', close_price: 11, trigger_pct: 1.1,
          execution: 'not_triggered', unauthorized: false, skip_reason: null, order: null },
        { ...base, id: 4, trade_date: '2026-12-01', stock_code: '002422.SZ',
          phase: 'preliminary', state: 'preliminary', triggered: true,
          condition: 'trailing_stop', condition_cn: '移动止损', close_price: 44.5,
          trigger_pct: 3.89, execution: 'preliminary', unauthorized: false,
          skip_reason: null, order: null },
      ],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')
    await flushPromises()

    const card = w.find('[data-test="risk-judgements"]')
    expect(card.exists()).toBe(true)
    // 三态：终审 / 未触发可见，15:05 预判默认折叠
    expect(card.text()).toContain('16:00 终审')
    expect(card.find('[data-test="risk-state-not-triggered"]').exists()).toBe(true)
    expect(card.text()).not.toContain('002422.SZ')
    // 三处标记一致：卡片行 + 预警清单（决策事件行另有同名标记）
    expect(card.find('[data-test="risk-scope-skip"]').exists()).toBe(true)
    expect(card.text()).toContain('未授权代卖·仅记录')
    expect(w.find('[data-test="risk-scope-warnings"]').text()).toContain('002922.SZ')
    expect(w.find('[data-test="risk-scope-warnings"]').text()).toContain('固定止损')
    // 执行结果：成交行
    expect(card.text()).toContain('已成交')

    // 结果筛选：只看未授权代卖 → 1 行
    await w.find('[data-test="risk-result"]').setValue('scope_skip')
    expect(card.find('[data-test="risk-rows"]').findAll('tbody tr').length).toBe(1)

    // 日期翻页 → 按 start/end 单日请求（不再用 days 区间）
    await w.find('[data-test="risk-date"]').setValue('2026-11-28')
    await flushPromises()
    const last = (getDailyRiskJudgements as any).mock.calls.at(-1)
    expect(last[1]).toEqual({ start: '2026-11-28', end: '2026-11-28' })
    w.unmount()
  })

  it('今日无决策事件 → 显示「今日暂无决策事件」而不是空白', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    ;(getLiveDecisions as any).mockResolvedValue({
      summary: [],
      events: [{
        id: 9, gate: 'stop_loss', layer: 'risk', action: 'sell', stock_code: '000009.SZ',
        strategy_id: 1, created_at: '2026-10-30T09:10:00+08:00',
        bar_time: '2026-10-30T09:10:00+08:00', param_name: 'stop_loss',
        param_value: 5, actual_value: 4.9, requested_qty: 100, final_qty: 100,
        message: '',
      }],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')
    expect(w.text()).toContain('今日暂无决策事件')
    spy.mockRestore()
    w.unmount()
  })

  it('切到决策/拦截页签 → 重拉历史；页签自带刷新按钮', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveDecisions as any).mockResolvedValue({ summary: [], events: [] })
    const w = mount(LiveSessions)
    await flushPromises()
    const callsAtMount = (getLiveDecisions as any).mock.calls.length

    // 切页签（挂载时默认在「持仓」）→ 触发一次决策历史重拉
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')
    await flushPromises()
    expect((getLiveDecisions as any).mock.calls.length).toBe(callsAtMount + 1)

    // 页签自带刷新按钮（与「刷新持仓」独立），点击再拉一次
    const refresh = w.find('[data-test="decisions-refresh"]')
    expect(refresh.exists()).toBe(true)
    expect(refresh.text()).toContain('刷新决策')
    await refresh.trigger('click')
    await flushPromises()
    expect((getLiveDecisions as any).mock.calls.length).toBe(callsAtMount + 2)
    w.unmount()
  })

  it('SSE risk 事件并入决策表，重复推送不出双行', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')

    const es = FakeEventSource.instances[0]
    const payload = {
      rule: 'cash_diff', gate: 'cash_diff', action: 'notice',
      message: '柜台现金与虚拟现金差异 1200 元（不改账）',
    }
    es.emit('risk', payload)
    es.emit('risk', payload)
    await flushPromises()

    // 进决策表（闸门中文 + 风控层），且同签名重复推送只留一行
    expect(w.text()).toContain('现金差异')
    expect(w.text()).toContain('风控事件')
    // 只看逐事件表（实时事件日志里同一条也会出现，不能按整页文本计数）
    const evTable = w.findAll('table').find((t) => t.text().includes('时间（北京时间）'))!
    expect(evTable.text().split(payload.message).length - 1).toBe(1)
    spy.mockRestore()
    w.unmount()
  })

  it('顺延待次日提交汇总：有 gate=signal_bar_date/action=defer 才显示，点击筛表', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    const ev = (id: number, gate: string, action: string, code: string) => ({
      id, gate, layer: 'live_gate', action, stock_code: code, strategy_id: 1,
      created_at: '2026-11-05T09:35:00+08:00', bar_time: '2026-11-05T09:35:00+08:00',
      param_name: null, param_value: null, actual_value: null,
      requested_qty: null, final_qty: null, message: '',
    })
    ;(getLiveDecisions as any).mockResolvedValue({
      summary: [],
      events: [
        ev(1, 'signal_bar_date', 'defer', '600000.SH'),
        ev(2, 'signal_bar_date', 'defer', '600888.SH'),
        ev(3, 'stop_loss', 'sell', '000009.SZ'),
      ],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')

    const banner = w.find('[data-test="defer-summary"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('顺延待次日提交（2 笔）')
    // 未筛选时三类事件都在
    expect(w.text()).toContain('000009.SZ')

    // 点击汇总条 → 事件表只留顺延单
    await banner.trigger('click')
    expect(w.text()).toContain('600888.SH')
    expect(w.text()).not.toContain('000009.SZ')

    // 再点取消筛选
    await w.find('[data-test="defer-summary"]').trigger('click')
    expect(w.text()).toContain('000009.SZ')
    spy.mockRestore()
    w.unmount()
  })

  it('无顺延单时汇总条不显示', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    ;(getLiveDecisions as any).mockResolvedValue({
      summary: [],
      events: [{
        id: 1, gate: 'stop_loss', layer: 'risk', action: 'sell', stock_code: '600000.SH',
        strategy_id: 1, created_at: '2026-11-05T09:35:00+08:00',
        bar_time: '2026-11-05T09:35:00+08:00', param_name: 'stop_loss',
        param_value: 5, actual_value: 4.9, requested_qty: 100, final_qty: 100, message: '',
      }],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('决策/拦截'))!.trigger('click')
    expect(w.find('[data-test="defer-summary"]').exists()).toBe(false)
    spy.mockRestore()
    w.unmount()
  })

  it('委托表默认今日过滤；切到全部可见更早委托', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const NOW = Date.parse('2026-11-05T10:00:00+08:00')
    const spy = vi.spyOn(Date, 'now').mockReturnValue(NOW)
    ;(getLiveOrders as any).mockResolvedValue([
      { id: 11, stock_code: '600000.SH', trade_type: 'BUY', status: 'filled',
        quantity: 100, price: 10.5, filled_quantity: 100, filled_price: 10.5,
        error_message: null, bar_time: '2026-11-05T09:20:00+08:00' },
      { id: 12, stock_code: '000009.SZ', trade_type: 'SELL', status: 'filled',
        quantity: 200, price: 8.0, filled_quantity: 200, filled_price: 8.0,
        error_message: null, bar_time: '2026-10-30T09:20:00+08:00' },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('委托'))!.trigger('click')

    expect(w.text()).toContain('600000.SH')
    expect(w.text()).not.toContain('000009.SZ')
    await w.find('select[aria-label="委托时间范围"]').setValue('all')
    expect(w.text()).toContain('000009.SZ')
    spy.mockRestore()
    w.unmount()
  })
})

describe('LiveSessions.vue 新建实盘选组合', () => {
  const mockPortfolios = [
    { id: 1, name: '稳健组合' },
    { id: 2, name: '进取组合' },
  ]

  it('新建实盘弹窗可多选组合策略,提交带 portfolio_ids', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    // 入口默认 live（P2-8）→ 提交前有实盘确认
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const boxes = w.findAll('input[data-portfolio-check]')
    expect(boxes.length).toBe(2)
    expect(w.text()).toContain('稳健组合')
    expect(w.text()).toContain('进取组合')
    // 默认模式＝live（本入口）
    expect((w.find('select[data-field="create-mode"]').element as HTMLSelectElement).value).toBe('live')

    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(String(confirmSpy.mock.calls[0][0])).toContain('真实委托')
    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      name: '', mode: 'live', portfolio_ids: [1, 2],
    }))
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('错周期风控默认未显式设置（提交 null），三态选项齐全', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const sel = w.find('select[data-field="intraday_mismatched_risk_enabled"]')
    expect(sel.exists()).toBe(true)
    // 语义已改为「未显式设置＝关闭」，不再沿用「跟随全局」的旧文案
    expect(sel.text()).toContain('未显式设置')
    expect(sel.text()).toContain('强制开启')
    expect(sel.text()).toContain('强制关闭')

    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      intraday_mismatched_risk_enabled: null,
    }))
    w.unmount()
  })

  it('选实盘模式提交 → 带 mode: live', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    // 切到实盘 option
    const modeSelect = w.find('select')
    await modeSelect.setValue('live')
    const boxes = w.findAll('input[data-portfolio-check]')
    await boxes[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      mode: 'live', portfolio_ids: [1],
    }))
    w.unmount()
  })

  it('未选组合直接提交 → 提示且不发请求', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    vi.stubGlobal('alert', vi.fn())
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(alert).toHaveBeenCalled()
    expect(createLiveSession).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('会话列表显示所选组合名称(由 portfolio_ids 解析)', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 9, name: '组合盘', mode: 'live', status: 'stopped', started_at: null, stopped_at: null, portfolio_ids: [1, 2] },
    ])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.text()).toContain('稳健组合')
    expect(w.text()).toContain('进取组合')
    w.unmount()
  })

  it('启动失败(桥未启动) → alert 告警且不连接流', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(startLiveSession as any).mockRejectedValue(new Error('桥未启动：仿真（http://127.0.0.1:8790）— 请先在 QMT 客户端加载并运行对应桥策略'))
    vi.stubGlobal('alert', vi.fn())
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('启动'))!.trigger('click')
    await flushPromises()

    expect(startLiveSession).toHaveBeenCalledWith(stoppedSession.id)
    expect(alert).toHaveBeenCalledWith(expect.stringContaining('桥未启动'))
    // 失败不连流
    expect(FakeEventSource.instances.length).toBe(0)
    vi.unstubAllGlobals()
    w.unmount()
  })
})

describe('LiveSessions.vue 实盘资金基准（live_capital）', () => {
  it('新建弹窗渲染「实盘资金基准（元）」number 输入 + 只缩不放文案', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合' }])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()

    const capInput = w.findAll('input').find((i) => (i.element as HTMLInputElement).type === 'number')
    expect(capInput).toBeTruthy()
    expect((capInput!.element as HTMLInputElement).placeholder).toContain('留空 = 以真实通道总资产为基准')
    expect(w.text()).toContain('实盘资金基准（元）')
    // 默认取真实总资产、只缩不放
    expect(w.text()).toContain('默认取真实通道总资产')
    expect(w.text()).toContain('只能小于当前真实总资产')
    // 起账口径：基准 × 占比 − 继承仓成本；池外持仓不上净值
    expect(w.text()).toContain('起账现金 = 基准 × 组合资金占比 − 该组合继承仓成本')
    expect(w.text()).toContain('池外持仓只展示/对账，不进虚拟现金与净值')
    w.unmount()
  })

  it('真实总资产预览可见（通道就绪）+ 超上限拒绝保存并给出指名文案', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合' }])
    ;(getLiveAccountPreview as any).mockResolvedValue({ total_asset: 263515.51, available: 10000, captured_at: '2026-11-16T15:00:00' })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="account-preview"]').text()).toContain('263,515.51')

    const capInput = w.findAll('input').find((i) => (i.element as HTMLInputElement).type === 'number')!
    await capInput.setValue('300000')
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).not.toHaveBeenCalled()
    expect(w.find('[data-test="baseline-error"]').text())
      .toContain('填写值 300,000.00 超过当前真实总资产 263,515.51，请填写更小的值')
    w.unmount()
  })

  it('通道未就绪 → 提示可先固定金额起账，不拦保存', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合' }])
    ;(getLiveAccountPreview as any).mockRejectedValue({
      response: { data: { code: 503, message: '通达信通道未就绪', data: null } },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="account-preview-error"]').text()).toContain('通道未就绪')

    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()
    expect(createLiveSession).toHaveBeenCalled()
    w.unmount()
  })

  it('填写 live_capital 提交 → 透传数值 + baseline_mode=manual', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合' }])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const capInput = w.findAll('input').find((i) => (i.element as HTMLInputElement).type === 'number')!
    await capInput.setValue('1000000')
    const boxes = w.findAll('input[data-portfolio-check]')
    await boxes[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      name: '', mode: 'live', portfolio_ids: [1],
      live_capital: 1000000, baseline_mode: 'manual', baseline_value: 1000000,
    }))
    w.unmount()
  })

  it('留空 live_capital 提交 → null + baseline_mode=total_asset', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合' }])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const boxes = w.findAll('input[data-portfolio-check]')
    await boxes[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      portfolio_ids: [1], live_capital: null, baseline_mode: 'total_asset', baseline_value: null,
    }))
    w.unmount()
  })
})

describe('LiveSessions.vue 资金基准重置（收盘后）', () => {
  const sessionWithPortfolios = {
    id: 9, name: '多组合盘', mode: 'live', status: 'stopped', engine: 'tdx',
    started_at: null, stopped_at: null, portfolio_ids: [1, 2],
    portfolios: [{ portfolio_id: 1, status: 'active' }, { portfolio_id: 2, status: 'active' }],
  }

  it('交易时段（周一 10:00）→ 重置按钮置灰并给出原因', async () => {
    const spy = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-11-16T02:00:00Z')) // 北京 10:00
    ;(getLiveSessions as any).mockResolvedValue([sessionWithPortfolios])
    const w = mount(LiveSessions)
    await flushPromises()

    const btn = w.find('[data-test="baseline-reset"]')
    expect((btn.element as HTMLButtonElement).disabled).toBe(true)
    expect(btn.attributes('title')).toContain('交易时段禁止重置，请 15:00 后操作')
    w.unmount()
    spy.mockRestore()
  })

  it('收盘后（周一 16:00）→ 可重置，留空按组合逐个重置为当日收盘总资产', async () => {
    const spy = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-11-16T08:00:00Z')) // 北京 16:00
    ;(getLiveSessions as any).mockResolvedValue([sessionWithPortfolios])
    const w = mount(LiveSessions)
    await flushPromises()

    const btn = w.find('[data-test="baseline-reset"]')
    expect((btn.element as HTMLButtonElement).disabled).toBe(false)
    await btn.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('重置资金基准')

    await w.findAll('button').find((b) => b.text().includes('确认重置'))!.trigger('click')
    await flushPromises()

    expect(resetLiveBaseline).toHaveBeenCalledTimes(2)
    expect(resetLiveBaseline).toHaveBeenCalledWith(
      9, 1, { value: null, preserve_peak: true, recalc_deferred: false })
    expect(resetLiveBaseline).toHaveBeenCalledWith(
      9, 2, { value: null, preserve_peak: true, recalc_deferred: false })
    w.unmount()
    spy.mockRestore()
  })

  it('取消勾选「保留峰值」→ 传 preserve_peak=false（回到完整重锚）', async () => {
    const spy = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-11-16T08:00:00Z'))
    ;(getLiveSessions as any).mockResolvedValue([sessionWithPortfolios])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="baseline-reset"]').trigger('click')
    await flushPromises()
    const checkbox = w.find('.modal-content input[type="checkbox"]')
    expect(checkbox.exists()).toBe(true)
    await checkbox.setValue(false)
    await w.findAll('button').find((b) => b.text().includes('确认重置'))!.trigger('click')
    await flushPromises()

    expect(resetLiveBaseline).toHaveBeenCalledWith(
      9, 1, { value: null, preserve_peak: false, recalc_deferred: false })
    w.unmount()
    spy.mockRestore()
  })

  it('重置弹窗可再次手动填写更小值；后端 403 文案原样展示', async () => {
    const spy = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-11-19T08:00:00Z'))
    ;(getLiveSessions as any).mockResolvedValue([sessionWithPortfolios])
    ;(resetLiveBaseline as any).mockRejectedValue({
      response: { data: { code: 403, message: '当前处于交易时段，禁止重置资金基准（请在收盘后操作）', data: null } },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="baseline-reset"]').trigger('click')
    await flushPromises()
    await w.find('input[data-field="baseline-reset-value"]').setValue('200000')
    await w.findAll('button').find((b) => b.text().includes('确认重置'))!.trigger('click')
    await flushPromises()

    expect(resetLiveBaseline).toHaveBeenCalledWith(
      9, 1, { value: 200000, preserve_peak: true, recalc_deferred: false })
    expect(w.find('[data-test="baseline-reset-error"]').text()).toContain('禁止重置资金基准')
    w.unmount()
    spy.mockRestore()
  })
})

describe('LiveSessions.vue 引擎占用（C1）与多账户横幅（C4）', () => {
  it('被占用的引擎在新建下拉置灰，并显示占用方与「先停止该会话」引导', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 3, name: 'TDX 主策略', mode: 'live', status: 'running', engine: 'tdx', started_at: '2026-11-16T09:15:00', portfolio_ids: [] },
    ])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合' }])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()

    const tdxOption = w.findAll('option').find((o) => o.text().includes('tdx'))!
    expect((tdxOption.element as HTMLOptionElement).disabled).toBe(true)
    expect(tdxOption.text()).toContain('tdx（被 会话 3「TDX 主策略」占用，09:15 起）')
    // 新会话默认引擎避开被占用项（回退到未占用的 iquant）
    const select = w.find('select[data-field="create-engine"]').element as HTMLSelectElement
    expect(select.value).toBe('iquant')

    const hint = w.find('[data-test="engine-occupied-hint"]')
    expect(hint.text()).toContain('先停止该会话')
    w.unmount()
  })

  it('多账户并行（2 个 running 且账户键不同）→ 顶部横幅，可关闭且不拦操作', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 7, name: 'A', mode: 'live', status: 'running', engine: 'tdx', account_key: 'tdx:410038214257', portfolio_ids: [] },
      { id: 8, name: 'B', mode: 'live', status: 'running', engine: 'goldminer', account_key: 'gm:0e5343aabb', portfolio_ids: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    const banner = w.find('[data-test="multi-account-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('当前同时运行 2 个实盘会话')
    expect(banner.text()).toContain('tdx:410038…')
    expect(banner.text()).toContain('gm:0e5343…')
    expect(banner.text()).toContain('多账户同时下单建议分设备操作')

    await banner.findAll('button').find((b) => b.text().includes('关闭'))!.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="multi-account-banner"]').exists()).toBe(false)
    // 不阻断：启动/停止按钮仍可用
    expect(w.text()).toContain('运行中')
    w.unmount()
  })

  it('多账户横幅关闭状态落 localStorage：刷新后保持收起', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 7, name: 'A', mode: 'live', status: 'running', engine: 'tdx', account_key: 'tdx:410038214257', portfolio_ids: [] },
      { id: 8, name: 'B', mode: 'live', status: 'running', engine: 'goldminer', account_key: 'gm:0e5343aabb', portfolio_ids: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.find('[data-test="multi-account-banner"]').findAll('button')
      .find((b) => b.text().includes('关闭'))!.trigger('click')
    await flushPromises()
    expect(localStorage.getItem('iquant.live.multi-account-banner.dismissed')).toBe('1')
    w.unmount()

    // 模拟刷新（重新挂载）：不再显示横幅
    const w2 = mount(LiveSessions)
    await flushPromises()
    expect(w2.find('[data-test="multi-account-banner"]').exists()).toBe(false)
    w2.unmount()
  })

  it('同账户双会话（account_key 相同）→ 不显示多账户横幅', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 7, name: 'A', mode: 'live', status: 'running', engine: 'tdx', account_key: 'tdx:410038214257', portfolio_ids: [] },
      { id: 8, name: 'B', mode: 'live', status: 'running', engine: 'tdx', account_key: 'tdx:410038214257', portfolio_ids: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    expect(w.find('[data-test="multi-account-banner"]').exists()).toBe(false)
    w.unmount()
  })

  it('stopping 会话显示「停止中」并继续占用引擎（禁用占位按钮）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 5, name: '停止中的盘', mode: 'live', status: 'stopping', engine: 'ths', portfolio_ids: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.text()).toContain('停止中')
    const stoppingBtn = w.findAll('button').find((b) => b.text().includes('停止中…'))!
    expect((stoppingBtn.element as HTMLButtonElement).disabled).toBe(true)
    // stopping 会话仍在订阅事件流（等待终态事件）
    expect(FakeEventSource.instances.length).toBe(1)
    w.unmount()
  })
})

describe('LiveSessions.vue 启动 409 与键鼠冲突确认（C2/C3）', () => {
  it('引擎占用 409（engine_exclusive）→ 行内红字指名占用者，不笼统报启动失败', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(startLiveSession as any).mockRejectedValue({
      response: { data: { code: 409, message: '引擎独占：会话 3「TDX 主策略」正在使用通达信通道（engine=tdx），请先停止后再启动', data: { rule: 'engine_exclusive' } } },
    })
    vi.stubGlobal('alert', vi.fn())
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('启动'))!.trigger('click')
    await flushPromises()

    expect(alert).toHaveBeenCalledWith(expect.stringContaining('引擎独占'))
    expect(w.find('[data-test="start-error"]').text()).toContain('会话 3「TDX 主策略」')
    expect(w.text()).not.toContain('启动失败')
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('账户占用 409（account_exclusive, stopping）→ 提示稍候再启动', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(startLiveSession as any).mockRejectedValue({
      response: { data: { code: 409, message: '', data: {
        rule: 'account_exclusive',
        occupied_by: { session_id: 4, name: '旧盘', engine: 'tdx', account_key: 'tdx:410038214257', status: 'stopping' },
      } } },
    })
    vi.stubGlobal('alert', vi.fn())
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('启动'))!.trigger('click')
    await flushPromises()

    expect(w.find('[data-test="start-error"]').text()).toContain('账户独占')
    expect(w.find('[data-test="start-error"]').text()).toContain('正在停止中')
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('tdx 启动时已有 ths 会话 → 弹键鼠风险确认；未勾选不可提交，勾选后带 ack 启动', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 3, name: '同花顺盘', mode: 'live', status: 'running', engine: 'ths', portfolio_ids: [] },
      { id: 8, name: '通达信盘', mode: 'live', status: 'stopped', engine: 'tdx', portfolio_ids: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('启动'))!.trigger('click')
    await flushPromises()

    // 未提交：先弹确认框
    expect(startLiveSession).not.toHaveBeenCalled()
    expect(w.find('[data-test="keyboard-risk-text"]').text()).toContain('键鼠 UI 自动化')
    expect(w.find('[data-test="keyboard-risk-text"]').text()).toContain('会话 3「同花顺盘」')

    const confirmBtn = w.find('[data-test="keyboard-risk-confirm"]')
    expect((confirmBtn.element as HTMLButtonElement).disabled).toBe(true)

    await w.find('[data-test="keyboard-risk-ack"]').setValue(true)
    expect((confirmBtn.element as HTMLButtonElement).disabled).toBe(false)
    await confirmBtn.trigger('click')
    await flushPromises()

    expect(startLiveSession).toHaveBeenCalledWith(8, { ack_keyboard_risk: true })
    w.unmount()
  })

  it('后端硬拦键鼠冲突（一次性 409）→ 勾选 ack 后直接展示拒绝文案', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 3, name: '同花顺盘', mode: 'live', status: 'running', engine: 'ths', portfolio_ids: [] },
      { id: 8, name: '通达信盘', mode: 'live', status: 'stopped', engine: 'tdx', portfolio_ids: [] },
    ])
    ;(startLiveSession as any).mockRejectedValue({
      response: { data: { code: 409, message: '键鼠冲突：通达信与同花顺不能同时启动（当前配置为硬拦）', data: { rule: 'keyboard_exclusive' } } },
    })
    vi.stubGlobal('alert', vi.fn())
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('启动'))!.trigger('click')
    await flushPromises()
    await w.find('[data-test="keyboard-risk-ack"]').setValue(true)
    await w.find('[data-test="keyboard-risk-confirm"]').trigger('click')
    await flushPromises()

    expect(startLiveSession).toHaveBeenCalledWith(8, { ack_keyboard_risk: true })
    expect(alert).toHaveBeenCalledWith(expect.stringContaining('键鼠冲突'))
    expect(w.find('[data-test="start-error"]').text()).toContain('键鼠冲突')
    vi.unstubAllGlobals()
    w.unmount()
  })
})

describe('LiveSessions.vue 启动中反馈', () => {
  it('启动请求未返回时按钮显示「启动中…」并禁用，重复点击不会二次提交', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    let resolveStart!: (v: any) => void
    ;(startLiveSession as any).mockImplementation(() => new Promise((r) => { resolveStart = r }))
    const w = mount(LiveSessions)
    await flushPromises()

    const startBtn = w.findAll('button').find((b) => b.text().trim() === '启动')!
    await startBtn.trigger('click')
    await flushPromises()

    const busyBtn = w.findAll('button').find((b) => b.text().includes('启动中…'))!
    expect(busyBtn).toBeTruthy()
    expect((busyBtn.element as HTMLButtonElement).disabled).toBe(true)

    await busyBtn.trigger('click')
    expect(startLiveSession).toHaveBeenCalledTimes(1)

    resolveStart({ id: 8, status: 'running' })
    await flushPromises()
    w.unmount()
  })
})

describe('LiveSessions.vue 执行通道条', () => {
  it('显示当前引擎并支持只读测试连接', async () => {
    ;(getLiveChannel as any).mockResolvedValue({
      engine: 'ths',
      active: 'ths_ui',
      label: '同花顺独立交易（UI 自动化）',
      online: null,
      engines: [
        { key: 'iquant', channel: 'iquant_bridge', label: 'QMT 通道', configured: true, detail: '' },
        { key: 'tdx', channel: 'tdx_tq', label: '通达信 TQ 交易', configured: true, detail: '' },
        { key: 'ths', channel: 'ths_ui', label: '同花顺独立交易（UI 自动化）', configured: true, detail: '' },
      ],
      ths_ui: { enabled: true, available: true, window_title: '网上股票交易系统5.0', client_exe_path: 'D:/xiadan.exe', driver: 'clipboard' },
      bridge: { simulation: 'http://127.0.0.1:8790', live: 'http://127.0.0.1:8791' },
    })
    ;(testLiveChannel as any).mockResolvedValue({ ok: true, channel: 'ths_ui', positions: 2 })
    const w = mount(LiveSessions)
    await flushPromises()

    expect(getLiveChannel).toHaveBeenCalled()
    expect(w.text()).toContain('同花顺独立交易（UI 自动化）')

    await w.findAll('button').find((b) => b.text().includes('测试连接'))!.trigger('click')
    await flushPromises()

    expect(testLiveChannel).toHaveBeenCalledWith('ths_ui')
    expect(w.text()).toContain('已连接，读到 2 条持仓')
    w.unmount()
  })

  it('四引擎清单全部渲染：通道条与新建下拉都不省略 QMT/掘金', async () => {
    ;(getLiveChannel as any).mockResolvedValue({
      engine: 'goldminer',
      active: 'goldminer_bridge',
      label: '掘金量化（HTTP 桥）',
      online: null,
      engine_running: false,
      engines: [
        { key: 'goldminer', channel: 'goldminer_bridge', label: '掘金量化（HTTP 桥）', configured: true, detail: '' },
        { key: 'tdx', channel: 'tdx_tq', label: '通达信 TQ 交易', configured: true, detail: '' },
        { key: 'ths', channel: 'ths_ui', label: '同花顺独立交易（UI 自动化）', configured: true, detail: '' },
        { key: 'iquant', channel: 'iquant_bridge', label: 'QMT 通道', configured: true, detail: '' },
      ],
      ths_ui: { enabled: false, available: true, window_title: '网上股票交易系统5.0', client_exe_path: '', driver: 'clipboard' },
      bridge: { simulation: 'http://127.0.0.1:8790', live: 'http://127.0.0.1:8791' },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const labels = [
      '掘金量化（HTTP 桥）', '通达信 TQ 交易', '同花顺独立交易（UI 自动化）', 'QMT 通道',
    ]
    const badges = w.find('.channel-bar').findAll('.badge').map((b) => b.text())
    labels.forEach((label) => expect(badges).toContain(label))

    // 新建实盘下拉同样包含四个引擎（顺序与后端清单一致）
    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const engineSelect = w.findAll('select').find((s) => s.html().includes('QMT 通道'))
    expect(engineSelect).toBeTruthy()
    expect(engineSelect!.findAll('option').map((o) => o.text())).toEqual(labels)
    w.unmount()
  })

  it('运行中会话按 session.engine 拉取通道状态', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, engine: 'tdx' }])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(getLiveChannel).toHaveBeenCalledWith('tdx')
    w.unmount()
  })

  it('依赖未安装时以（未配置）红标提示', async () => {
    ;(getLiveChannel as any).mockResolvedValue({
      engine: 'iquant',
      active: 'iquant_bridge',
      label: 'QMT 通道',
      online: null,
      engines: [
        { key: 'iquant', channel: 'iquant_bridge', label: 'QMT 通道', configured: true, detail: '' },
        { key: 'ths', channel: 'ths_ui', label: '同花顺独立交易（UI 自动化）', configured: false, detail: '依赖未安装（pywinauto/pyperclip）' },
      ],
      ths_ui: { enabled: true, available: false, window_title: '网上股票交易系统5.0', client_exe_path: '', driver: 'clipboard' },
      bridge: { simulation: 'http://127.0.0.1:8790', live: 'http://127.0.0.1:8791' },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.text()).toContain('QMT 通道')
    expect(w.text()).toContain('同花顺独立交易（UI 自动化）（未配置）')
    w.unmount()
  })
})

describe('LiveSessions.vue 执行模式 + 预警信号', () => {
  it('会话列表按 execution_mode 显示「预警/自动」，引擎列显示通道名', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { id: 11, name: '预警盘', mode: 'live', status: 'stopped', engine: 'iquant', execution_mode: 'alert', started_at: null, stopped_at: null, portfolio_ids: [] },
      { id: 12, name: '自动盘', mode: 'live', status: 'stopped', engine: 'tdx', execution_mode: 'auto', started_at: null, stopped_at: null, portfolio_ids: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    const rows = w.findAll('tbody tr')
    expect(rows.length).toBe(2)
    expect(rows[0].text()).toContain('预警')
    expect(rows[0].text()).toContain('QMT 通道')
    expect(rows[1].text()).toContain('自动')
    expect(rows[1].text()).toContain('通达信')
    w.unmount()
  })

  it('新建表单默认 alert，引擎 select 始终可见（决定信号计算数据源）；提交带 execution_mode', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()

    // 默认 alert：执行模式 select
    const execSelect = w.findAll('select').find((s) => s.html().includes('预警（半自动'))
    expect(execSelect).toBeTruthy()
    expect((execSelect!.element as HTMLSelectElement).value).toBe('alert')
    // alert 模式下引擎 select 也渲染（决定信号计算数据源）
    expect(w.findAll('select').some((s) => s.html().includes('QMT 通道'))).toBe(true)

    // 切到 auto：引擎 select 仍在
    await execSelect!.setValue('auto')
    await flushPromises()
    expect(w.findAll('select').some((s) => s.html().includes('QMT 通道'))).toBe(true)

    // 提交：带 execution_mode=auto
    const boxes = w.findAll('input[data-portfolio-check]')
    await boxes[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()
    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      execution_mode: 'auto', portfolio_ids: [1],
    }))
    w.unmount()
  })

  it('新建实盘切 auto：引擎默认跟随后端 default_engine（通道条 engine）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const execSelect = w.findAll('select').find((s) => s.html().includes('预警（半自动'))
    await execSelect!.setValue('auto')
    await flushPromises()

    // beforeEach mock 的 channel.engine='iquant' → 引擎 select 默认选中 QMT（而非硬编码）
    const engineSelect = w.findAll('select').find((s) => s.html().includes('QMT 通道'))
    expect((engineSelect!.element as HTMLSelectElement).value).toBe('iquant')
    w.unmount()
  })

  it('通道条消重：默认引擎徽章只出现一次，前缀为「默认引擎」', async () => {
    const w = mount(LiveSessions)
    await flushPromises()

    // beforeEach mock engine='iquant' 且 engines 清单含同名项 → 消重后首徽章唯一
    const badges = w.find('.channel-bar').findAll('.badge').map((b) => b.text())
    expect(badges.filter((t) => t === 'QMT 通道').length).toBe(1)
    expect(w.text()).toContain('默认引擎')
    w.unmount()
  })

  it('运行中会话时通道条前缀切为「运行中通道」且同样消重', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, engine: 'tdx' }])
    ;(getLiveChannel as any).mockResolvedValue({
      engine: 'tdx',
      active: 'tdx_tq',
      label: '通达信 TQ 交易',
      online: true,
      engines: [
        { key: 'tdx', channel: 'tdx_tq', label: '通达信 TQ 交易', configured: true, detail: '' },
        { key: 'iquant', channel: 'iquant_bridge', label: 'QMT 通道', configured: true, detail: '' },
      ],
      ths_ui: { enabled: false, available: false, window_title: '', client_exe_path: '', driver: 'clipboard' },
      bridge: { simulation: '', live: '' },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.text()).toContain('运行中通道')
    const badges = w.find('.channel-bar').findAll('.badge').map((b) => b.text())
    expect(badges.filter((t) => t === '通达信 TQ 交易').length).toBe(1)
    w.unmount()
  })

  it('预警信号 tab → 加载信号列表，显示 alert_status/alert_error', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { ...runningSession, execution_mode: 'alert' },
    ])
    ;(getLiveSignals as any).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 1, portfolio_id: 1, strategy_id: 10, stock_code: '600000.SH', period: '1d',
          bar_time: '2026-10-26T15:00:00', formula_name: 'MACD金叉', signal_name: 'BUY',
          signal_type: 'OPEN', trigger_value: 1, price: '10.50',
          execution_mode: 'alert', status: 'new',
          alert_status: 'sent', alert_error: null, tdx_run_id: 'R123',
          created_at: '2026-10-26T15:00:01', alerted_at: '2026-10-26T15:00:02',
        },
        {
          id: 2, portfolio_id: 1, strategy_id: 10, stock_code: '000001.SZ', period: '1d',
          bar_time: '2026-10-26T15:00:00', formula_name: 'MACD金叉', signal_name: 'SELL',
          signal_type: 'CLOSE', trigger_value: -1, price: '9.80',
          execution_mode: 'alert', status: 'new',
          alert_status: 'failed', alert_error: 'send_warn 返回 ErrorId=1001', tdx_run_id: null,
          created_at: '2026-10-26T15:00:01', alerted_at: null,
        },
      ],
    })
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [{ id: 10, name: '日线趋势' }] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    // 切到「预警信号」tab
    const tab = w.findAll('button').find((b) => b.text() === '预警信号')
    expect(tab).toBeTruthy()
    await tab!.trigger('click')
    await flushPromises()

    expect(getLiveSignals).toHaveBeenCalledWith(7, expect.objectContaining({ limit: 200 }))
    expect(w.text()).toContain('600000.SH')
    expect(w.text()).toContain('MACD金叉')
    expect(w.text()).toContain('已发送')
    expect(w.text()).toContain('发送失败')
    expect(w.text()).toContain('send_warn 返回 ErrorId=1001')
    // 组合/子策略名解析
    expect(w.text()).toContain('稳健组合')
    expect(w.text()).toContain('日线趋势')
    w.unmount()
  })

  it('预警信号 tab：保护窗暂缓（blocked_window）不显示为发送失败，且与信号状态分列', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { ...runningSession, execution_mode: 'alert' },
    ])
    ;(getLiveSignals as any).mockResolvedValue({
      items: [
        {
          id: 31, session_id: 7, portfolio_id: 1, strategy_id: 10, formula_id: 3,
          stock_code: '000858.SZ', period: '1d', signal_name: 'BUY',
          signal_type: 'OPEN', trigger_value: 1, price: '150.00',
          bar_time: '2026-11-30T15:05:00', formula_name: '日线突破',
          execution_mode: 'alert', status: 'blocked_window',
          alert_status: 'blocked_window',
          alert_error: '保护窗暂缓（15:10 后自动补推）：TQ 收盘保护窗', tdx_run_id: null,
          created_at: '2026-11-30T15:05:01', alerted_at: null,
        },
      ],
    })
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [{ id: 10, name: '日线趋势' }] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()

    // 暂缓文案：可重试语义 + 15:10 恢复，不用红色「发送失败」
    expect(w.text()).toContain('保护窗暂缓（15:10 后恢复）')
    expect(w.text()).toContain('15:10 后自动补推')
    expect(w.text()).not.toContain('发送失败')
    // 信号状态与预警推送分列：信号状态列显示「保护窗暂缓」
    expect(w.text()).toContain('信号状态')
    expect(w.text()).toContain('预警推送')
    w.unmount()
  })

  it('预警信号 tab 空态：无信号时给出口径说明（audit I3 准确文案）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { ...runningSession, execution_mode: 'alert' },
    ])
    ;(getLiveSignals as any).mockResolvedValue({ items: [], total: 0 })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('暂无预警信号')
    expect(w.text()).toContain('send_warn')
    // 准确口径：alert 落库 + send_warn 推送；auto 默认同样推送（审计旁路），均落库
    expect(w.text()).toContain('审计旁路')
    expect(w.text()).toContain('落库')
    // 旧失实文案（auto 仅记录不上送）不再出现
    expect(w.text()).not.toContain('仅记录信号不上送')
    w.unmount()
  })
})

describe('LiveSessions.vue SSE signal → 预警信号 tab 节流重拉', () => {
  afterEach(() => { vi.useRealTimers() })

  it('SSE signal 事件 → 2s 节流后重拉 getLiveSignals 更新 tab（payload 不直接映射成行）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, execution_mode: 'alert' }])
    ;(getLiveSignals as any).mockResolvedValue({ items: [], total: 0 })
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [{ id: 10, name: '日线趋势' }] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    // 初始 loadHistory 拉一次
    expect(getLiveSignals).toHaveBeenCalledTimes(1)

    // 只 fake setTimeout/clearTimeout（节流 timer）；flushPromises 走 setImmediate 不受影响
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    ;(getLiveSignals as any).mockResolvedValue({
      total: 1,
      items: [{
        id: 5, portfolio_id: 1, strategy_id: 10, stock_code: '600519.SH', period: '1d',
        bar_time: '2026-10-27T10:30:00', formula_name: 'MACD金叉', signal_name: 'BUY',
        signal_type: 'OPEN', trigger_value: 1, price: '1700.00',
        execution_mode: 'alert', status: 'new',
        alert_status: 'sent', alert_error: null, tdx_run_id: null,
        created_at: '2026-10-27T10:30:01', alerted_at: '2026-10-27T10:30:02',
      }],
    })

    // SSE payload 是精简形状（signal_id 而非 id）→ 只触发重拉，不直接进表
    const es = FakeEventSource.instances[0]
    es.emit('signal', { signal_id: 5, signal_type: 'OPEN', stock_code: '600519.SH' })
    await flushPromises()
    // 节流窗口内不重拉
    expect(getLiveSignals).toHaveBeenCalledTimes(1)

    vi.advanceTimersByTime(2000)
    await flushPromises()
    expect(getLiveSignals).toHaveBeenCalledTimes(2)
    expect(getLiveSignals).toHaveBeenLastCalledWith(7, { limit: 200 })

    // tab 数据来自重拉结果（完整列形状），非 SSE 精简 payload
    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('600519.SH')
    expect(w.text()).toContain('MACD金叉')
    w.unmount()
  })

  it('节流窗口内多条 signal 事件 → 合并为一次重拉', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const es = FakeEventSource.instances[0]
    es.emit('signal', { signal_id: 1 })
    es.emit('signal', { signal_id: 2 })
    es.emit('signal', { signal_id: 3 })
    vi.advanceTimersByTime(2000)
    await flushPromises()
    // 初始 loadHistory 1 次 + 节流合并后 1 次
    expect(getLiveSignals).toHaveBeenCalledTimes(2)
    w.unmount()
  })
})

describe('LiveSessions.vue loadHistory 与 SSE 竞态补拉（audit C1）', () => {
  /** 让 getLivePositions 首次调用挂起，返回放行函数（模拟历史请求在途窗口）。
   *  先 mockReset 清掉前一测试可能残留的 once 实现（避免 once 队列串测试），再重建默认。 */
  function deferPositions(): () => void {
    let resolve!: (v: unknown) => void
    const m = getLivePositions as any
    m.mockReset()
    m.mockResolvedValue([])
    m.mockImplementationOnce(() => new Promise((res) => { resolve = res }))
    return () => resolve([])
  }

  it('五请求在途期间 SSE 推过 position/order/trade → resolve 后补拉一次三表历史', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const resolvePositions = deferPositions()
    // 补拉（第二次调用）返回最新持仓，验证补拉结果落到工作台
    ;(getLivePositions as any).mockResolvedValueOnce([
      { stock_code: '600519.SH', quantity: 900, avg_cost: 10, market_value: 9000, portfolio_id: 1, strategy_id: 1 },
    ])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]
    es.emit('order', { trade_type: 'BUY', stock_code: '600000.SH', status: 'submitted', quantity: 100, price: 10.5 })
    es.emit('trade', { trade_type: 'BUY', stock_code: '600000.SH', price: 10.5, quantity: 100, amount: 1050 })
    es.emit('position', { stock_code: '600000.SH', quantity: 100, avg_cost: 10, market_value: 1000 })
    await flushPromises()
    resolvePositions()
    await flushPromises()

    expect(getLivePositions).toHaveBeenCalledTimes(2)
    expect(getLiveOrders).toHaveBeenCalledTimes(2)
    expect(getLiveTrades).toHaveBeenCalledTimes(2)
    expect(w.text()).toContain('600519.SH')
    w.unmount()
  })

  it('在途期间仅 decision/signal 事件 → 不补拉（计数只算 position/order/trade）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const resolvePositions = deferPositions()
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]
    es.emit('decision', { gate: 'max_positions_full', layer: 'signal_gate', action: 'block', stock_code: '600000.SH', message: 'x' })
    es.emit('signal', { signal_id: 1, signal_type: 'OPEN', stock_code: '600000.SH' })
    await flushPromises()
    resolvePositions()
    await flushPromises()

    expect(getLivePositions).toHaveBeenCalledTimes(1)
    expect(getLiveOrders).toHaveBeenCalledTimes(1)
    expect(getLiveTrades).toHaveBeenCalledTimes(1)
    w.unmount()
  })

  it('在途期间无 SSE 事件 → 不补拉', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const resolvePositions = deferPositions()
    const w = mount(LiveSessions)
    await flushPromises()
    resolvePositions()
    await flushPromises()

    expect(getLivePositions).toHaveBeenCalledTimes(1)
    expect(getLiveOrders).toHaveBeenCalledTimes(1)
    expect(getLiveTrades).toHaveBeenCalledTimes(1)
    w.unmount()
  })
})

describe('LiveSessions.vue SSE 心跳流升级重接（D-5）', () => {
  it('收到 reconnect 事件 → 关闭当前心跳流并重接同一 session 真流，历史重拉', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]
    expect(getLivePositions).toHaveBeenCalledTimes(1) // 初始 loadHistory

    es.emit('reconnect', { session_id: 7 })
    await flushPromises()

    expect(es.close).toHaveBeenCalled()
    expect(FakeEventSource.instances.length).toBe(2)
    expect(FakeEventSource.instances[1].url).toBe('/api/live/sessions/7/stream')
    // startEventStream 末尾 loadHistory 重拉
    expect(getLivePositions).toHaveBeenCalledTimes(2)
    w.unmount()
  })

  it('切换会话后旧流迟到的 reconnect → 不重接旧 session（防循环/串台）', async () => {
    ;(getLiveSessions as any).mockResolvedValueOnce([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es7 = FakeEventSource.instances[0]

    // 停止 7 → load() 切到外部已启动的 8
    ;(stopLiveSession as any).mockResolvedValue({ id: 7, status: 'stopped' })
    ;(getLiveSessions as any).mockResolvedValueOnce([
      { id: 8, name: '模拟盘B', mode: 'simulation', status: 'running', started_at: null, stopped_at: null, portfolio_ids: [] },
    ])
    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))!
    await stopBtn.trigger('click')
    await flushPromises()
    expect(FakeEventSource.instances.length).toBe(2)

    // 旧流（7）迟到的 reconnect：当前绑定已是 8 → 忽略
    es7.emit('reconnect', { session_id: 7 })
    await flushPromises()
    expect(FakeEventSource.instances.length).toBe(2)
    expect(FakeEventSource.instances[1].url).toBe('/api/live/sessions/8/stream')
    w.unmount()
  })
})

describe('LiveSessions.vue 会话切换清理 + 停止时序 + 重连状态（audit M3）', () => {
  it('停止会话：先调 stop API 成功后再关事件流（接收清扫 canceled 终态）', async () => {
    const order: string[] = []
    ;(getLiveSessions as any).mockResolvedValueOnce([runningSession])
    ;(stopLiveSession as any).mockImplementation(async () => {
      order.push('api')
      return { id: 7, status: 'stopped' }
    })
    ;(getLiveSessions as any).mockResolvedValueOnce([stoppedSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es = FakeEventSource.instances[0]
    ;(es as any).close = vi.fn(() => { order.push('close') })

    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))!
    await stopBtn.trigger('click')
    await flushPromises()

    expect(order).toEqual(['api', 'close'])
    w.unmount()
  })

  it('切换聚焦会话：工作台清空（不与上一会话混排），事件日志保留（合并流带前缀）', async () => {
    ;(getLiveSessions as any).mockResolvedValueOnce([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    const es7 = FakeEventSource.instances[0]
    es7.emit('position', { stock_code: '600000.SH', quantity: 700, avg_cost: 10.5, market_value: 7350 })
    es7.emit('order', { trade_type: 'BUY', stock_code: '600000.SH', status: 'submitted', quantity: 100, price: 10.5 })
    es7.emit('trade', { trade_type: 'BUY', stock_code: '600000.SH', price: 10.5, quantity: 100, amount: 1050 })
    es7.emit('decision', { gate: 'max_positions_full', layer: 'signal_gate', action: 'block', stock_code: '600000.SH', message: 'x' })
    await flushPromises()
    expect(w.text()).toContain('600000.SH')

    // 停止 7 → load() 发现 8 已在外部启动为 running → 聚焦切到 8
    ;(stopLiveSession as any).mockResolvedValue({ id: 7, status: 'stopped' })
    ;(getLiveSessions as any).mockResolvedValueOnce([
      { id: 8, name: '模拟盘B', mode: 'simulation', status: 'running', started_at: null, stopped_at: null, portfolio_ids: [] },
    ])
    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))!
    await stopBtn.trigger('click')
    await flushPromises()

    expect(FakeEventSource.instances.length).toBe(2)
    expect(FakeEventSource.instances[1].url).toBe('/api/live/sessions/8/stream')
    // 工作台已切到空的新会话
    expect(w.text()).toContain('暂无持仓')
    // 事件日志保留（多会话合并流）：旧事件带 [#7] 前缀可见
    expect(w.text()).toContain('[#7 模拟盘A]')
    w.unmount()
  })

  it('SSE onerror → 状态显示「连接中」（EventSource 自动重连中，非 closed）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()
    expect(w.text()).toContain('已连接')
    const es = FakeEventSource.instances[0] as any
    es.onerror()
    await flushPromises()
    expect(w.text()).toContain('连接中')
    expect(w.text()).not.toContain('未连接')
    w.unmount()
  })
})

describe('LiveSessions.vue 多会话并行监控（M1）', () => {
  const runningSession2 = { id: 8, name: '模拟盘B', mode: 'simulation', status: 'running', started_at: null, stopped_at: null, portfolio_ids: [] }

  it('存在运行中会话时启动按钮仍可点（B6 全局限 1 已移除，多会话并行）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession, { ...runningSession2, status: 'stopped' }])
    const w = mount(LiveSessions)
    await flushPromises()

    const startBtn = w.findAll('button').find((b) => b.text() === '启动')!
    expect(startBtn.attributes('disabled')).toBeUndefined()
    expect(startBtn.attributes('title')).toBeUndefined()
    w.unmount()
  })

  it('多 running 会话：并行订阅所有运行中会话的流（事件日志合并带前缀）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession, runningSession2])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(FakeEventSource.instances.length).toBe(2)
    expect(FakeEventSource.instances[0].url).toBe('/api/live/sessions/7/stream')
    expect(FakeEventSource.instances[1].url).toBe('/api/live/sessions/8/stream')
    // 首个会话标「工作台聚焦」（仅表示工作台聚焦展示哪个会话，不代表其他会话未被监控）；
    // 仅第二个 running 行显示「监控」按钮
    expect(w.text()).toContain('工作台聚焦')
    // 后端未返回 engine_running 时不显示「监控正常」，避免误报
    expect(w.text()).not.toContain('监控正常')
    const watchBtns = w.findAll('button').filter((b) => b.text() === '监控')
    expect(watchBtns.length).toBe(1)
    w.unmount()
  })

  it('「监控正常」绿标仅对 running 且 engine_running=true 的会话显示', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { ...runningSession, engine_running: true },
      { ...runningSession2, engine_running: false },
      { ...runningSession2, id: 9, name: '模拟盘C', status: 'stopped', engine_running: true },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    // 只有 running + engine_running=true 显示绿标
    const okBadges = w.findAll('.badge').filter((b) => b.text() === '监控正常')
    expect(okBadges.length).toBe(1)
    expect(okBadges[0].classes()).toContain('badge-green')
    // 与「工作台聚焦」互不排斥，可同时出现
    expect(w.findAll('.badge').filter((b) => b.text() === '工作台聚焦').length).toBe(1)
    // engine_running=false 维持原红标语义
    expect(w.text()).toContain('引擎未启动')
    w.unmount()
  })

  it('点监控 → 工作台聚焦切换（事件流保持并行，不关旧流）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession, runningSession2])
    const w = mount(LiveSessions)
    await flushPromises()
    const es7 = FakeEventSource.instances[0]

    const watchBtn = w.findAll('button').find((b) => b.text() === '监控')!
    await watchBtn.trigger('click')
    await flushPromises()

    // 事件流保持并行：不关旧流、不新建流
    expect(es7.close).not.toHaveBeenCalled()
    expect(FakeEventSource.instances.length).toBe(2)
    expect(getLivePositions).toHaveBeenLastCalledWith(8)
    // 监控中标记随切换移动：已监控行（8）不再显示监控按钮，另一 running 行（7）显示
    const watchBtns = w.findAll('button').filter((b) => b.text() === '监控')
    expect(watchBtns.length).toBe(1)
    w.unmount()
  })

  it('监控切换后旧会话在途历史不覆盖新会话工作台（防串台）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession, runningSession2])
    let resolve7!: (v: unknown) => void
    const m = getLivePositions as any
    m.mockReset()
    m.mockImplementationOnce(() => new Promise((res) => { resolve7 = res }))
    m.mockResolvedValueOnce([
      { stock_code: '000001.SZ', quantity: 500, avg_cost: 12, market_value: 6000, portfolio_id: 1, strategy_id: 1 },
    ])
    m.mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()

    const watchBtn = w.findAll('button').find((b) => b.text() === '监控')!
    await watchBtn.trigger('click')
    await flushPromises()
    // 会话 8 历史已展示
    expect(w.text()).toContain('000001.SZ')

    // 会话 7 的在途历史此刻才 resolve → 不得覆盖会话 8 的工作台
    resolve7([{ stock_code: '600000.SH', quantity: 700, avg_cost: 10.5, market_value: 7350, portfolio_id: 1, strategy_id: 1 }])
    await flushPromises()
    expect(w.text()).not.toContain('600000.SH')
    expect(w.text()).toContain('000001.SZ')
    w.unmount()
  })

  it('监控中的会话停止后，自动回退聚焦其它 running 会话（事件流按会话重整）', async () => {
    ;(getLiveSessions as any).mockResolvedValueOnce([runningSession, runningSession2])
    const w = mount(LiveSessions)
    await flushPromises()
    // 停止 7 → load()：监控中(7) 已不在 running 列表 → 回退聚焦 8
    ;(stopLiveSession as any).mockResolvedValue({ id: 7, status: 'stopped' })
    ;(getLiveSessions as any).mockResolvedValueOnce([{ ...runningSession2 }])
    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))!
    await stopBtn.trigger('click')
    await flushPromises()

    // 重整后仅剩会话 8 的流（旧的 7/8 两流已关）
    const last = FakeEventSource.instances[FakeEventSource.instances.length - 1]
    expect(last.url).toBe('/api/live/sessions/8/stream')
    expect(FakeEventSource.instances.length).toBe(3)
    w.unmount()
  })

  it('通道条提示多会话并行规则（同引擎独占 / 复制交易语义）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.text()).toContain('支持跨引擎多会话并行')
    expect(w.text()).toContain('同一引擎类型同时仅一个会话')
    expect(w.text()).toContain('同一实盘账户跨引擎也仅一个会话')
    expect(w.text()).toContain('键鼠通道')
    w.unmount()
  })
})

describe('LiveSessions.vue 预警信号同步自选（1.3.1）', () => {
  const signalTabItems = {
    total: 3,
    items: [
      { id: 1, portfolio_id: 1, strategy_id: 10, stock_code: '600000.SH', period: '1d', bar_time: null, formula_name: 'F', signal_name: 'BUY', signal_type: 'OPEN', trigger_value: 1, price: null, execution_mode: 'alert', status: 'new', alert_status: 'sent', alert_error: null, tdx_run_id: null, created_at: null, alerted_at: null },
      { id: 2, portfolio_id: 1, strategy_id: 10, stock_code: '000001.SZ', period: '1d', bar_time: null, formula_name: 'F', signal_name: 'SELL', signal_type: 'CLOSE', trigger_value: -1, price: null, execution_mode: 'alert', status: 'new', alert_status: 'sent', alert_error: null, tdx_run_id: null, created_at: null, alerted_at: null },
      { id: 3, portfolio_id: 1, strategy_id: 10, stock_code: '600000.SH', period: '1d', bar_time: null, formula_name: 'F', signal_name: 'BUY', signal_type: 'OPEN', trigger_value: 1, price: null, execution_mode: 'alert', status: 'new', alert_status: 'sent', alert_error: null, tdx_run_id: null, created_at: null, alerted_at: null },
    ],
  }

  it('信号 tab 无信号 → 点同步按钮 alert「暂无信号股票」且不调 sendUserBlock', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, execution_mode: 'alert' }])
    vi.stubGlobal('alert', vi.fn())
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()

    const btn = w.findAll('button').find((b) => b.text().includes('同步信号股到自选'))
    expect(btn).toBeTruthy()
    await btn!.trigger('click')
    await flushPromises()

    expect(alert).toHaveBeenCalledWith(expect.stringContaining('暂无信号股票'))
    expect(sendUserBlock).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('有信号 → prompt 确认后调 sendUserBlock（codes 去重），成功 alert 写入数', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, execution_mode: 'alert' }])
    ;(getLiveSignals as any).mockResolvedValue(signalTabItems)
    ;(sendUserBlock as any).mockResolvedValue({ block_code: '创懿预警', count: 2 })
    const alertMock = vi.fn()
    vi.stubGlobal('prompt', vi.fn(() => '创懿预警'))
    vi.stubGlobal('alert', alertMock)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('同步信号股到自选'))!.trigger('click')
    await flushPromises()

    expect(prompt).toHaveBeenCalledWith('通达信自选板块名', '创懿预警')
    expect(sendUserBlock).toHaveBeenCalledWith({
      block_code: deriveBlockCode('创懿预警'), block_name: '创懿预警',
      stock_codes: ['600000.SH', '000001.SZ'], mode: 'replace',
    })
    expect(alertMock).toHaveBeenCalledWith(expect.stringContaining('已写入 2 只'))
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('sendUserBlock 失败 → alert 提取后端 message（M5），不裸露网络层英文文案', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, execution_mode: 'alert' }])
    ;(getLiveSignals as any).mockResolvedValue(signalTabItems)
    ;(sendUserBlock as any).mockRejectedValue({ response: { data: { message: '通达信未启动' } } })
    const alertMock = vi.fn()
    vi.stubGlobal('prompt', vi.fn(() => '创懿预警'))
    vi.stubGlobal('alert', alertMock)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('同步信号股到自选'))!.trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalledWith('通达信未启动')
    vi.unstubAllGlobals()
    w.unmount()
  })

  it('prompt 取消 → 不调用 sendUserBlock', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, execution_mode: 'alert' }])
    ;(getLiveSignals as any).mockResolvedValue(signalTabItems)
    vi.stubGlobal('prompt', () => null)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '预警信号')!.trigger('click')
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('同步信号股到自选'))!.trigger('click')
    await flushPromises()

    expect(sendUserBlock).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
    w.unmount()
  })
})

describe('LiveSessions.vue 实盘配置指南弹窗（M2）', () => {
  it('页头「📖 配置指南」按钮 → 打开弹窗，含三引擎标题与关键词条', async () => {
    const w = mount(LiveSessions)
    await flushPromises()

    // 初始无指南弹窗
    expect(w.find('.modal-lg').exists()).toBe(false)

    await w.find('[data-field="live-guide-toggle"]').trigger('click')
    await flushPromises()

    const modal = w.find('.modal-lg')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('实盘配置指南')
    // 一、交易通道选择（三引擎对比）
    expect(modal.text()).toContain('交易通道选择')
    expect(modal.text()).toContain('通达信 TQ')
    expect(modal.text()).toContain('同花顺')
    expect(modal.text()).toContain('掘金量化')
    expect(modal.text()).toContain('无人值守首选')
    expect(modal.text()).toContain('risk_timing')
    // 二、会话与组合
    expect(modal.text()).toContain('会话与组合')
    expect(modal.text()).toContain('复制交易')
    // 三、实盘执行配置
    expect(modal.text()).toContain('requote')
    expect(modal.text()).toContain('split_order_threshold')
    expect(modal.text()).toContain('risk_timing')
    // 四、原有持仓
    expect(modal.text()).toContain('原有持仓')
    // 五、执行模式
    expect(modal.text()).toContain('执行模式')
    // 六、风险提示
    expect(modal.text()).toContain('风险提示')
    expect(modal.text()).toContain('同一资金账号禁止挂两个会话')
    w.unmount()
  })

  it('弹窗点「关闭」→ 收起', async () => {
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-field="live-guide-toggle"]').trigger('click')
    await flushPromises()
    expect(w.find('.modal-lg').exists()).toBe(true)

    await w.findAll('button').find((b) => b.text() === '关闭')!.trigger('click')
    await flushPromises()
    expect(w.find('.modal-lg').exists()).toBe(false)
    w.unmount()
  })
})

describe('LiveSessions.vue 交易日历可见性', () => {
  it('degraded=true → 显示红色「交易日历退化」徽标，title 含来源', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({
      account_snapshot: null,
      trading_calendar: {
        degraded: true,
        years: { '2026': { source: 'fail_open', degraded: true } },
        builtin_years: [],
        retry_after_seconds: 900,
      },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const badge = w.find('[data-test="calendar-degraded"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('交易日历退化')
    expect(badge.classes()).toContain('badge-red')
    expect(badge.attributes('title')).toContain('fail_open')
    expect(w.find('[data-test="calendar-info"]').exists()).toBe(false)
    w.unmount()
  })

  it('degraded=false → 显示灰色摘要行（来源/交易日数/覆盖区间）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({
      account_snapshot: null,
      trading_calendar: {
        degraded: false,
        years: {
          '2026': { source: 'primary', degraded: false, trading_days: 203, coverage: ['2026-01-05', '2026-11-06'] },
        },
        builtin_years: [],
        retry_after_seconds: 900,
      },
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const info = w.find('[data-test="calendar-info"]')
    expect(info.exists()).toBe(true)
    expect(info.text()).toContain('primary')
    expect(info.text()).toContain('203 个交易日')
    expect(info.text()).toContain('2026-01-05 ~ 2026-11-06')
    expect(w.find('[data-test="calendar-degraded"]').exists()).toBe(false)
    w.unmount()
  })

  it('trading_calendar=null → 不渲染任何日历信息', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({ account_snapshot: null, trading_calendar: null })
  ;(getWatchdogStatus as any).mockResolvedValue({ running: true, active_alarms: [] })
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.find('[data-test="calendar-degraded"]').exists()).toBe(false)
    expect(w.find('[data-test="calendar-info"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('LiveSessions — 回测记录双边口径（E-13/E-14）', () => {
  const tvlBase = {
    bound: false, binding_source: 'auto', backtest_record_id: null,
    backtest_name: '', window: { start: null, end: null },
    warnings: [], theory_series_status: 'empty', live_series_status: 'empty',
    theory: { curve: [], metrics: { total_return: null, max_drawdown: null, trades_count: 0 } },
    live: {
      curve: [],
      metrics: {
        total_return: null, max_drawdown: null, trades_count: 0,
        orders_count: 0, filled_orders: 0, partial_orders: 0, fill_rate: null,
      },
    },
    deviation: null,
    pairing: { bound: false },
  }

  it('下拉与面板并列显示回测口径与本会话口径；口径不同保存前确认', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...runningSession, portfolio_ids: [1], exit_mode: null,
      exit_mode_effective: 'live', time_stop_bars_effective: null,
    }])
    ;(getTheoryVsLive as any).mockResolvedValue(tvlBase)
    ;(getBacktestRecords as any).mockResolvedValue([{
      id: 88, name: 'r', portfolio_strategy_id: 1,
      start_date: '2026-01-01', end_date: '2026-06-30', status: 'completed',
      exit_mode: 'hybrid', time_stop_bars: 20,
    }])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('理论 vs 实盘'))!.trigger('click')
    await flushPromises()

    const sel = w.find('.tvl-bind select')
    // 选项本身直接显示回测口径（E-14），不用选完才知道
    expect(sel.text()).toContain('退出：hybrid/20日')
    await sel.setValue('88')
    await flushPromises()

    const caliber = w.find('[data-test="tvl-binding-caliber"]')
    expect(caliber.text()).toContain('回测：hybrid/20日')
    expect(caliber.text()).toContain('本会话：live')
    expect(caliber.text()).toContain('口径不同')

    await w.findAll('button').find((b) => b.text().includes('保存绑定'))!.trigger('click')
    await flushPromises()
    expect(String(confirmSpy.mock.calls[0][0])).toContain('该回测为 hybrid/20 日，本会话为 live')
    // 取消 → 不提交
    expect(updateLiveSession).not.toHaveBeenCalled()
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('口径一致 → 保存不弹确认', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...runningSession, portfolio_ids: [1], exit_mode: 'live',
      exit_mode_effective: 'live', time_stop_bars_effective: null,
    }])
    ;(getTheoryVsLive as any).mockResolvedValue(tvlBase)
    ;(getBacktestRecords as any).mockResolvedValue([{
      id: 88, name: 'r', portfolio_strategy_id: 1,
      start_date: '2026-01-01', end_date: '2026-06-30', status: 'completed',
      exit_mode: 'live', time_stop_bars: null,
    }])
    ;(updateLiveSession as any).mockResolvedValue({ session: { ...runningSession } })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('理论 vs 实盘'))!.trigger('click')
    await flushPromises()
    await w.find('.tvl-bind select').setValue('88')
    await w.findAll('button').find((b) => b.text().includes('保存绑定'))!.trigger('click')
    await flushPromises()
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(updateLiveSession).toHaveBeenCalledWith(runningSession.id, { backtest_record_id: 88 })
    confirmSpy.mockRestore()
    w.unmount()
  })
})

describe('LiveSessions — 参数漂移横幅（A7）', () => {
  it('drifted=true → 列出差异字段与阻断提示', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveParamsDrift as any).mockResolvedValue({
      backtest_record_id: 12, checked: true, drifted: true, block_enabled: true,
      fields: [
        { field: 'max_drawdown', snapshot: '0.2', current: '0.25' },
        { field: 'max_holdings', snapshot: '10', current: '8' },
      ],
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const banner = w.find('[data-test="params-drift-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('参数漂移')
    expect(banner.text()).toContain('启动将被阻断')
    expect(banner.text()).toContain('最大回撤：20% → 25%')
    expect(banner.text()).toContain('最大持仓数：10 → 8')
    w.unmount()
  })

  it('未漂移 / 未绑定回测 → 不出横幅', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveParamsDrift as any).mockResolvedValue({
      backtest_record_id: null, checked: false, drifted: false, fields: [], block_enabled: false,
    })
    const w = mount(LiveSessions)
    await flushPromises()
    expect(w.find('[data-test="params-drift-banner"]').exists()).toBe(false)
    w.unmount()
  })

  // E-12（2026-12-24）：停止态会话 / 运行组、拼盘绑定也要参与漂移比对
  it('停止态会话绑定运行组 → 仍然请求漂移并出横幅（去掉 isSessionActive 过滤）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession, backtest_record_id: null, backtest_run_group_id: 7,
    }])
    ;(getLiveParamsDrift as any).mockResolvedValue({
      backtest_record_id: null, backtest_run_group_id: 7,
      checked: true, drifted: true, block_enabled: false,
      fields: [{ field: 'exit_mode', snapshot: 'hybrid', current: 'live', source: '运行组 7' }],
    })
    const w = mount(LiveSessions)
    await flushPromises()

    expect(getLiveParamsDrift).toHaveBeenCalledWith(stoppedSession.id)
    const banner = w.find('[data-test="params-drift-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('退出模式')
    w.unmount()
  })

  it('全部会话都参与漂移比对（含未绑定回测的会话，后端返回未检查）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...runningSession, backtest_record_id: null,
      backtest_run_group_id: null, pairing_plan_id: null,
    }, { ...stoppedSession, backtest_record_id: null, pairing_plan_id: 3 }])
    ;(getLiveParamsDrift as any).mockResolvedValue({
      backtest_record_id: null, checked: false, drifted: false, fields: [],
    })
    const w = mount(LiveSessions)
    await flushPromises()
    expect(getLiveParamsDrift).toHaveBeenCalledWith(runningSession.id)
    expect(getLiveParamsDrift).toHaveBeenCalledWith(stoppedSession.id)
    expect(w.find('[data-test="params-drift-banner"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('LiveSessions — 外部现金流台账（P1）', () => {
  it('点击入口打开弹窗：展示风险说明与台账列表/净流入', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, portfolio_ids: [3] }])
    ;(getPortfolios as any).mockResolvedValue([{ id: 3, name: '稳健组合', strategies: [] }])
    ;(getLiveCashFlows as any).mockResolvedValue({
      flows: [
        { id: 1, portfolio_id: 3, flow_type: 'deposit', amount: '50000.00', flow_date: '2026-11-10', note: '追加', created_at: null },
        { id: 2, portfolio_id: 3, flow_type: 'withdraw', amount: '-20000.00', flow_date: '2026-11-12', note: null, created_at: null },
      ],
      net_inflow: [{ portfolio_id: 3, net_inflow: '30000.00' }],
      total_net_inflow: '30000.00',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="cash-flow-open"]').trigger('click')
    await flushPromises()

    expect(w.find('[data-test="cash-flow-risk"]').text()).toContain('漏记会让这些指标被外部资金扭曲')
    const text = w.text()
    expect(text).toContain('入金')
    expect(text).toContain('50,000.00')
    expect(text).toContain('流出')
    expect(text).toContain('累计净流入：30,000.00')
    w.unmount()
  })

  it('登记一笔 → POST 带 portfolio_id/类型/正数金额，成功后重拉台账', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, portfolio_ids: [3] }])
    ;(getPortfolios as any).mockResolvedValue([{ id: 3, name: '稳健组合', strategies: [] }])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="cash-flow-open"]').trigger('click')
    await flushPromises()
    ;(getLiveCashFlows as any).mockClear()

    ;(w.find('input[data-field="cash-flow-amount"]') as any).setValue('10000')
    ;(w.find('input[data-field="cash-flow-note"]') as any).setValue('追加资金')
    await w.find('.cash-flow-form button.btn-primary').trigger('click')
    await flushPromises()

    expect(createLiveCashFlow).toHaveBeenCalledTimes(1)
    const [sid, req] = (createLiveCashFlow as any).mock.calls[0]
    expect(sid).toBe(7)
    expect(req.portfolio_id).toBe(3)
    expect(req.flow_type).toBe('deposit')
    expect(req.amount).toBe(10000)
    expect(req.note).toBe('追加资金')
    // 提交成功后重拉台账（金额/备注清空）
    expect(getLiveCashFlows).toHaveBeenCalledWith(7)
    expect((w.find('input[data-field="cash-flow-amount"]').element as HTMLInputElement).value).toBe('')
    w.unmount()
  })

  it('金额为空 → 行内错误，不发请求', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, portfolio_ids: [3] }])
    ;(getPortfolios as any).mockResolvedValue([{ id: 3, name: '稳健组合', strategies: [] }])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="cash-flow-open"]').trigger('click')
    await flushPromises()
    ;(createLiveCashFlow as any).mockClear()

    await w.find('.cash-flow-form button.btn-primary').trigger('click')
    await flushPromises()

    expect(w.find('[data-test="cash-flow-error"]').text()).toContain('金额需为非 0 数字')
    expect(createLiveCashFlow).not.toHaveBeenCalled()
    w.unmount()
  })
})

describe('LiveSessions — 现金流冲正（C2：二次确认 + 强制原因）', () => {
  const normalFlow = { id: 11, portfolio_id: 3, flow_type: 'deposit', amount: '50000.00', flow_date: '2026-11-10', note: '追加', created_at: null }

  it('打开冲正弹窗展示原流水；未填原因不发请求', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, portfolio_ids: [3] }])
    ;(getPortfolios as any).mockResolvedValue([{ id: 3, name: '稳健组合', strategies: [] }])
    ;(getLiveCashFlows as any).mockResolvedValue({
      flows: [normalFlow], net_inflow: [{ portfolio_id: 3, net_inflow: '50000.00' }],
      total_net_inflow: '50000.00',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="cash-flow-open"]').trigger('click')
    await flushPromises()
    await w.find('[data-test="cash-flow-reverse-open"]').trigger('click')
    await flushPromises()

    const modal = w.find('[data-test="cash-flow-reverse-modal"]')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('50,000.00')

    await w.find('[data-test="cash-flow-reverse-confirm"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="cash-flow-reverse-error"]').text()).toContain('必须填写冲正原因')
    expect(reverseLiveCashFlow).not.toHaveBeenCalled()
    w.unmount()
  })

  it('填写原因 → 调冲正接口并重拉台账；已作废/红冲行不再给冲正入口', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, portfolio_ids: [3] }])
    ;(getPortfolios as any).mockResolvedValue([{ id: 3, name: '稳健组合', strategies: [] }])
    ;(getLiveCashFlows as any).mockResolvedValue({
      flows: [
        normalFlow,
        { ...normalFlow, id: 12, amount: '-10000.00', flow_type: 'withdraw', note: '录错一笔',
          reversed_by_id: 13, voided: true },
        { ...normalFlow, id: 13, amount: '10000.00', flow_type: 'withdraw', note: '红冲 #12',
          reversal_of_id: 12 },
      ],
      net_inflow: [{ portfolio_id: 3, net_inflow: '40000.00' }],
      total_net_inflow: '40000.00',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="cash-flow-open"]').trigger('click')
    await flushPromises()
    // 只有正常行可冲正：已作废行与红冲行都不给按钮
    expect(w.findAll('[data-test="cash-flow-reverse-open"]')).toHaveLength(1)
    expect(w.find('[data-test="cash-flow-row-12"]').text()).toContain('已作废')
    expect(w.find('[data-test="cash-flow-row-13"]').text()).toContain('红冲行')

    await w.find('[data-test="cash-flow-reverse-open"]').trigger('click')
    await flushPromises()
    await w.find('input[data-field="cash-flow-reverse-reason"]').setValue('金额录错 50000 → 5000')
    ;(getLiveCashFlows as any).mockClear()
    await w.find('[data-test="cash-flow-reverse-confirm"]').trigger('click')
    await flushPromises()

    expect(reverseLiveCashFlow).toHaveBeenCalledTimes(1)
    expect((reverseLiveCashFlow as any).mock.calls[0]).toEqual([7, 11, '金额录错 50000 → 5000'])
    expect(getLiveCashFlows).toHaveBeenCalledWith(7)
    expect(w.find('[data-test="cash-flow-reverse-modal"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('LiveSessions — 停止审计（谁/何时/原因 + 事件检索联动）', () => {
  it('打开弹窗展示审计行，行尾链接带会话与当日区间', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveStopAudits as any).mockResolvedValue({
      items: [{
        ts: '2026-11-28T14:59:03', event: 'live_session_stop_request', session_id: 7,
        session_name: '模拟盘A', source_ip: '127.0.0.1', source_port: 50123,
        operator: '无鉴权，无法识别操作者', result: 'success',
        reason: '本进程注册表命中引擎，已置 stopping 并调度收敛',
        status_before: 'running', status_after: 'stopping', process: 'dev#1234',
      }],
      path: 'logs/stop_audit.jsonl',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="stop-audit-open"]').trigger('click')
    await flushPromises()

    const modal = w.find('[data-test="stop-audit-modal"]')
    expect(modal.exists()).toBe(true)
    expect(getLiveStopAudits).toHaveBeenCalledWith(7, 100)
    expect(modal.text()).toContain('无鉴权，无法识别操作者')
    expect(modal.text()).toContain('本进程注册表命中引擎')
    expect(modal.text()).toContain('运行中 → 停止中')
    expect(modal.text()).toContain('logs/stop_audit.jsonl')
    const href = modal.find('a').attributes('href') || ''
    expect(href).toContain('/events?')
    expect(href).toContain('session_id=7')
    expect(href).toContain('start=2026-11-28')
    expect(href).toContain('end=2026-11-28')
    w.unmount()
  })
})

describe('LiveSessions — 对账日报 / 组合日净值（后端已有接口补入口）', () => {
  it('对账日报页签：列表展示 + 生成后刷新', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(mockGetLiveReports as any).mockResolvedValue([{
      id: 5, live_session_id: 7, report_date: '2026-11-28', engine: 'iquant',
      positions_total: 4, positions_matched: 4, positions_diff: 0,
      cash_expected: '1000.00', cash_actual: '990.00', cash_diff: '-10.00',
      equity_expected: null, equity_actual: null, equity_deviation_pct: '0.5000',
      order_count: 2, trade_count: 2, detail: null, created_at: null,
      updated_at: '2026-11-28 15:06:00',
    }])
    const w = mount(LiveSessions)
    await flushPromises()

    const tab = w.findAll('.wb-tabs button').find((b) => b.text() === '对账日报')!
    await tab.trigger('click')
    await flushPromises()

    const panel = w.find('[data-test="reports-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('2026-11-28')
    expect(panel.text()).toContain('1,000.00')
    expect(panel.text()).toContain('0.50%')

    ;(mockGetLiveReports as any).mockClear()
    await w.find('[data-test="reports-generate"]').trigger('click')
    await flushPromises()
    expect(generateLiveReconciliationReport).toHaveBeenCalledWith(7)
    expect(mockGetLiveReports).toHaveBeenCalledWith(7, 30)
    expect(w.find('[data-test="reports-notice"]').text()).toContain('已生成')
    w.unmount()
  })

  it('净值曲线页签：按日汇总总资产并渲染折线', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 3, name: '稳健组合', strategies: [] },
      { id: 4, name: '进取组合', strategies: [] },
    ])
    ;(getLivePortfolioDaily as any).mockResolvedValue([
      { trade_date: '2026-11-28', portfolio_strategy_id: 3, cash: 500, market_value: 700, total_value: 1200, risk_value: 700, weight: 0.58, position_count: 2, detail: null },
      { trade_date: '2026-11-28', portfolio_strategy_id: 4, cash: 600, market_value: 1500, total_value: 2100, risk_value: 1500, weight: 0.71, position_count: 3, detail: null },
      { trade_date: '2026-11-27', portfolio_strategy_id: 3, cash: 500, market_value: 500, total_value: 1000, risk_value: 500, weight: 0.5, position_count: 1, detail: null },
      { trade_date: '2026-11-27', portfolio_strategy_id: 4, cash: 600, market_value: 1400, total_value: 2000, risk_value: 1400, weight: 0.7, position_count: 2, detail: null },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    const tab = w.findAll('.wb-tabs button').find((b) => b.text() === '净值曲线')!
    await tab.trigger('click')
    await flushPromises()

    expect(getLivePortfolioDaily).toHaveBeenCalledWith(7, 30)
    const panel = w.find('[data-test="netvalue-panel"]')
    const chart = w.find('[data-test="netvalue-chart"]')
    expect(chart.exists()).toBe(true)
    expect(chart.text()).toContain('3,300.00')          // 最新合计 1200+2100
    expect(chart.text()).toContain('3,000.00')          // 前一日合计 1000+2000
    expect(chart.find('polyline').exists()).toBe(true)
    expect(panel.text()).toContain('稳健组合')
    expect(panel.text()).toContain('进取组合')
    w.unmount()
  })
})


describe('LiveSessions — warnings 与恢复事件（P2/P3）', () => {
  it('create 返回 warnings → 顶部软告警横幅可见且可关闭', async () => {
    ;(getLiveSessions as any).mockResolvedValue([])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '稳健组合', strategies: [] }])
    ;(createLiveSession as any).mockResolvedValue({
      id: 99, status: 'stopped', warnings: ['引擎 tdx 已被 会话 3「TDX 主策略」占用，建议先停止该会话'],
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text() === '确认')!.trigger('click')
    await flushPromises()

    const banner = w.find('[data-test="create-warnings"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('已被 会话 3')

    await banner.find('button').trigger('click')
    expect(w.find('[data-test="create-warnings"]').exists()).toBe(false)
    w.unmount()
  })

  it('start 返回 warnings → 行内提示（不阻断）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(startLiveSession as any).mockResolvedValue({
      id: 8, status: 'running', warnings: ['当前引擎非推荐通道，请确认下单账户'],
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const startBtn = w.findAll('button').find((b) => b.text() === '启动')!
    await startBtn.trigger('click')
    await flushPromises()

    expect(w.find('[data-test="start-warning"]').text()).toContain('当前引擎非推荐通道')
    w.unmount()
  })

  it('启动告警 45s 后自动收起，原文留存事件日志（不随提示消失而丢失）', async () => {
    // 只假造 setTimeout，避免影响组件里的 15s 轮询与 Date
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
      ;(startLiveSession as any).mockResolvedValue({
        id: 8, status: 'running',
        warnings: ['数据体检未完成：仅抽查 30/251 只（已到启动等待预算，未阻塞启动）；未抽查部分未校验'],
      })
      const w = mount(LiveSessions)
      await flushPromises()

      await w.findAll('button').find((b) => b.text() === '启动')!.trigger('click')
      await flushPromises()

      const msg = '数据体检未完成：仅抽查 30/251 只'
      expect(w.find('[data-test="start-warning"]').text()).toContain(msg)
      // 留档：同一段原文进实时事件日志
      expect(w.find('.event-log').text()).toContain(msg)

      vi.advanceTimersByTime(45_000)
      await flushPromises()

      expect(w.find('[data-test="start-warning"]').exists()).toBe(false)
      expect(w.find('.event-log').text()).toContain(msg)
      w.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('启动告警可手动收起，收起后事件日志仍保留原文', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(startLiveSession as any).mockResolvedValue({
      id: 8, status: 'running', warnings: ['当前引擎非推荐通道，请确认下单账户'],
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text() === '启动')!.trigger('click')
    await flushPromises()

    await w.find('[data-test="start-warning-close"]').trigger('click')
    await flushPromises()

    expect(w.find('[data-test="start-warning"]').exists()).toBe(false)
    expect(w.find('.event-log').text()).toContain('当前引擎非推荐通道')
    w.unmount()
  })

  it('watchdog 恢复事件进「恢复」日志（独立于 risk 流）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    const w = mount(LiveSessions)
    await flushPromises()

    const es = FakeEventSource.instances.find((i) => i.url.includes('/sessions/7/stream'))!
    es.emit('bridge_recovered', { type: 'bridge_recovered', rule: 'bridge_recovered', message: '交易桥已恢复' })
    await flushPromises()

    const logText = w.find('.event-log').text()
    expect(logText).toContain('恢复')
    expect(logText).toContain('交易桥恢复: 交易桥已恢复')
    w.unmount()
  })

  // ---- F2 数据体检：口径分开呈现，未验/超时/异常不得提示补下载 ----
  async function _runDataHealth(payload: Record<string, any>) {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveDataHealth as any).mockResolvedValue(payload)
    const w = mount(LiveSessions)
    await flushPromises()
    // 唯一 running 会话会被自动聚焦到工作台，数据体检按钮直接可用
    await w.findAll('button').find((b) => b.text() === '数据体检')!.trigger('click')
    await flushPromises()
    return w
  }

  function _payload(overrides: Record<string, any> = {}) {
    const { health: healthOverrides, ...rest } = overrides
    return {
      session_id: 7, available: true, periods_checked: ['1d'], codes_total: 251,
      truncated: true, truncated_reason: 'sample',
      health: {
        healthy: false, truncated: true, truncated_reason: 'sample',
        intraday: false, checked_codes: 30, requested_codes: 251,
        periods: { '1d': { total: 30, ok: 28, stale: 0, empty: 0, error: 1, timeout: 1 } },
        status_counts: { ok: 28, stale: 0, empty: 0, error: 1, timeout: 1 },
        data_missing_count: 0, data_missing_codes: [],
        warm_retry: { enabled: true, attempted: 2, resolved: 2, failed: 0 },
        ...(healthOverrides || {}),
      },
      auto_fill: { triggered: false, reason: 'truncated', requested: 0, warmed: 0, failed: 0 },
      ...rest,
    }
  }

  it('数据体检：抽样截断/超时/异常分列提示，且不出现「补下载」', async () => {
    const w = await _runDataHealth(_payload())
    const text = w.text()
    expect(text).toContain('体检未完成：已验 30/251 只')
    expect(text).toContain('查询超时 1 只')
    expect(text).toContain('查询异常 1 只')
    expect(text).not.toContain('补下载')
    w.unmount()
  })

  it('数据体检：真缺失（stale）才提示补下载，并列出代码', async () => {
    const w = await _runDataHealth(_payload({
      health: {
        healthy: false, truncated: false, truncated_reason: null,
        status_counts: { ok: 29, stale: 1, empty: 0, error: 0, timeout: 0 },
        data_missing_count: 1, data_missing_codes: ['600000.SH'],
        periods: { '1d': { total: 30, ok: 29, stale: 1, empty: 0, error: 0, timeout: 0 } },
        warm_retry: { enabled: true, attempted: 1, resolved: 0, failed: 0 },
      },
      truncated: false, truncated_reason: null,
    }))
    const text = w.text()
    expect(text).toContain('陈旧 1 只')
    expect(text).toContain('600000.SH')
    expect(text).toContain('请在通达信客户端补下载')
    w.unmount()
  })
})

// ---- 任务三：运维端点入口（手工改账 / 差异核销）----
describe('LiveSessions — 桥状态 / 账户级风控（2026-11-30 体检补齐入口）', () => {
  const running = {
    id: 4, name: '实盘B', mode: 'live', engine: 'tdx', execution_mode: 'manual',
    status: 'running', started_at: '2026-11-30T09:00:00', stopped_at: null,
    portfolio_ids: [1],
  }
  const bridgeOk = {
    online: true, status: 'running', engine: 'tdx',
    last_heartbeat_at: '2026-11-30T09:26:31+08:00',
    last_failure_at: '2026-11-30T09:20:00+08:00',
    last_error: 'heartbeat_failed', offline_since: null,
  }
  const riskNormal = {
    enabled: true, max_drawdown: 0.15, daily_loss_limit: 0.05,
    halted: false, breaker_active: false, daily_pause_active: false,
    triggers: 2, manual_recovery: false, peak_value: 250000,
    prev_close_value: 242000, last_date: '2026-11-28',
    breaker_trigger_date: null, running: true,
  }

  beforeEach(() => {
    ;(getLiveSessions as any).mockResolvedValue([running])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '组合A', strategies: [{ id: 11 }] },
    ])
    ;(getFormulas as any).mockResolvedValue([])
    ;(mockGetEmergencyState as any).mockResolvedValue({
      halt_new_positions: false, reason: null, operator: null, updated_at: null,
    })
    ;(mockGetBridgeStatus as any).mockResolvedValue(bridgeOk)
    ;(mockGetChannelHealth as any).mockResolvedValue({
      session_id: 4, advice: '主通道在线', failover_enabled: false,
      primary: {
        engine: 'tdx', label: '通达信TQ', online: true, online_source: 'snapshot',
        detail: 'ok', checked_at: '2026-11-30T09:26:40+08:00',
      },
      backup: null,
    })
    ;(mockGetAccountRisk as any).mockResolvedValue(riskNormal)
  })

  it('通道区展示桥状态徽标与最近心跳', async () => {
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.find('[data-test="bridge-badge"]').text()).toContain('桥在线')
    expect(w.find('[data-test="bridge-heartbeat"]').text()).toContain('09:26:31')
  })

  it('桥离线时徽标转红并给出失败原因', async () => {
    ;(mockGetBridgeStatus as any).mockResolvedValue({
      ...bridgeOk, online: false, offline_since: '2026-11-30T09:25:00+08:00',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    expect(w.find('[data-test="bridge-badge"]').text()).toContain('桥离线')
  })

  it('账户风控：百分数按比率保存，且需二次确认', async () => {
    ;(mockUpdateAccountRisk as any).mockResolvedValue({
      ...riskNormal, max_drawdown: 0.2, daily_loss_limit: 0.08,
    })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)

    const w = mount(LiveSessions)
    await flushPromises()
    const tabBtn = w.findAll('button').find((b) => b.text() === '桥/风控')
    expect(tabBtn).toBeTruthy()
    await tabBtn!.trigger('click')
    await flushPromises()

    // 15% / 5% 回填
    const panel = w.find('[data-test="risk-panel"]')
    expect((panel.find('[data-test="risk-save"]').exists())).toBe(true)

    const inputs = panel.findAll('input')
    await inputs[0].setValue('20')
    await inputs[1].setValue('8')
    await panel.find('[data-test="risk-save"]').trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalled()
    expect(mockUpdateAccountRisk).toHaveBeenCalledWith(4, {
      enabled: true, max_drawdown: 0.2, daily_loss_limit: 0.08,
    })
  })

  it('账户风控：停态会话的峰值/熔断日显示「—」，只改开关不下发阈值（键缺失=不改）', async () => {
    ;(mockGetAccountRisk as any).mockResolvedValue({
      enabled: true, max_drawdown: 0.15, daily_loss_limit: 0.05,
      halted: false, running: false,
      breaker_active: false, daily_pause_active: false,
      triggers: 0, manual_recovery: false, peak_value: null,
      prev_close_value: null, last_date: null, breaker_trigger_date: null,
    })
    ;(mockUpdateAccountRisk as any).mockResolvedValue({
      enabled: false, max_drawdown: 0.15, daily_loss_limit: 0.05,
      halted: false, running: false,
      breaker_active: false, daily_pause_active: false,
      triggers: 0, manual_recovery: false, peak_value: null,
      prev_close_value: null, last_date: null, breaker_trigger_date: null,
    })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '桥/风控')!.trigger('click')
    await flushPromises()

    const panel = w.find('[data-test="risk-panel"]')
    expect(panel.text()).toContain('—')
    expect(panel.text()).toContain('会话未运行')

    // 只切开关：阈值键不下发（避免把「未配置」误写成「清空」）
    const select = panel.find('select')
    await select.setValue('false')
    await panel.find('[data-test="risk-save"]').trigger('click')
    await flushPromises()
    expect(mockUpdateAccountRisk).toHaveBeenCalledWith(4, { enabled: false })
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('账户风控：清空阈值 → 提交显式 null（后端写 NULL=不设该条线）', async () => {
    ;(mockUpdateAccountRisk as any).mockResolvedValue({
      ...riskNormal, max_drawdown: null,
    })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '桥/风控')!.trigger('click')
    await flushPromises()

    const panel = w.find('[data-test="risk-panel"]')
    await panel.findAll('input')[0].setValue('')  // 最大回撤留空
    await panel.find('[data-test="risk-save"]').trigger('click')
    await flushPromises()

    expect(String(confirmSpy.mock.calls[0][0])).toContain('不设（清除该线）')
    expect(mockUpdateAccountRisk).toHaveBeenCalledWith(4, {
      enabled: true, max_drawdown: null,
    })
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('账户风控：未熔断时恢复按钮禁用，熔断后可恢复', async () => {
    ;(mockUpdateAccountRisk as any).mockResolvedValue(riskNormal)
    const w = mount(LiveSessions)
    await flushPromises()
    const tabBtn = w.findAll('button').find((b) => b.text() === '桥/风控')
    await tabBtn!.trigger('click')
    await flushPromises()

    const recoverBtn = w.find('[data-test="risk-recover"]')
    expect(recoverBtn.attributes('disabled')).toBeDefined()

    // 熔断态 → 可恢复
    ;(mockGetAccountRisk as any).mockResolvedValue({
      ...riskNormal, halted: true, breaker_active: true,
    })
    ;(mockRecoverAccountRisk as any).mockResolvedValue({ ...riskNormal, halted: false })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await w.findAll('button').find((b) => b.text() === '↻ 刷新')!.trigger('click')
    await flushPromises()
    const recoverBtn2 = w.find('[data-test="risk-recover"]')
    expect(recoverBtn2.attributes('disabled')).toBeUndefined()
  })
})

describe('LiveSessions — 实盘应急与人工操作入口（2026-11-30 体检补齐）', () => {
  const running = {
    id: 3, name: '实盘A', mode: 'live', engine: 'tdx', execution_mode: 'manual',
    status: 'running', started_at: '2026-11-30T09:00:00', stopped_at: null,
    portfolio_ids: [1],
  }

  beforeEach(() => {
    ;(getLiveSessions as any).mockResolvedValue([running])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '组合A', strategies: [{ id: 11 }] },
    ])
    ;(getFormulas as any).mockResolvedValue([])
    ;(mockGetEmergencyState as any).mockResolvedValue({
      halt_new_positions: false, reason: null, operator: null, updated_at: null,
    })
    ;(mockGetManualActions as any).mockResolvedValue({ actions: [] })
  })

  it('全局暂停/恢复：按钮调对应接口并同步徽标', async () => {
    ;(mockPauseAllSessions as any).mockResolvedValue({
      halt_new_positions: true, reason: '前端手动暂停', operator: null, updated_at: null,
    })
    ;(mockResumeAllSessions as any).mockResolvedValue({
      halt_new_positions: false, reason: '前端手动恢复', operator: null, updated_at: null,
    })
    vi.spyOn(window, 'confirm').mockReturnValue(true)

    const w = mount(LiveSessions)
    await flushPromises()
    expect(w.find('[data-test="global-halt-badge"]').text()).toContain('新开仓正常')

    await w.find('[data-test="pause-all"]').trigger('click')
    await flushPromises()
    expect(mockPauseAllSessions).toHaveBeenCalled()
    expect(w.find('[data-test="global-halt-badge"]').text()).toContain('新开仓已暂停')

    await w.find('[data-test="resume-all"]').trigger('click')
    await flushPromises()
    expect(mockResumeAllSessions).toHaveBeenCalled()
    expect(w.find('[data-test="global-halt-badge"]').text()).toContain('新开仓正常')
  })

  it('人工操作页签：补单表单提交调 manual/orders 并刷新台账', async () => {
    ;(mockSubmitManualOrder as any).mockResolvedValue({ ok: true })
    vi.spyOn(window, 'confirm').mockReturnValue(true)

    const w = mount(LiveSessions)
    await flushPromises()

    // 切到「人工操作」页签
    const tabBtn = w.findAll('button').find((b) => b.text() === '人工操作')
    expect(tabBtn).toBeTruthy()
    await tabBtn!.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="manual-panel"]').exists()).toBe(true)

    await w.find('[data-test="manual-kind-order"]').trigger('click')
    const inputs = w.find('[data-test="manual-panel"]').findAll('input')
    // 组合 ID / 子策略 ID / 代码 / 价格 / 数量 / 备注
    await inputs[0].setValue('1')
    await inputs[2].setValue('600000.SH')
    await inputs[3].setValue('10.5')
    await inputs[4].setValue('100')
    await w.find('[data-test="manual-submit"]').trigger('click')
    await flushPromises()

    expect(mockSubmitManualOrder).toHaveBeenCalledWith(3, expect.objectContaining({
      portfolio_strategy_id: 1, stock_code: '600000.SH', trade_type: 'BUY', quantity: 100,
    }))
  })
})

describe('LiveSessions — 运维入口（二次确认 + 结果反馈）', () => {
  const stoppedWithPortfolio = {
    id: 8, name: '模拟盘B', mode: 'simulation', status: 'stopped',
    started_at: null, stopped_at: null, portfolio_ids: [1],
  }

  it('持仓改账：两步确认展示方向/数量/金额，确认后按数量差调接口', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession, stoppedWithPortfolio])
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '组合A', strategies: [{ id: 11 }, { id: 12 }] },
    ])
    ;(mockAdjustLivePosition as any).mockResolvedValue({
      trade_id: 5, stock_code: '600211', trade_type: 'SELL', quantity: 1300,
      price: '10.50', amount: '13650.00', cash_delta: '13650.00',
      effective: '重启会话后生效',
    })
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="adjust-open"]').trigger('click')
    expect(w.find('[data-test="adjust-modal"]').exists()).toBe(true)
    // 会话下拉只列已停止会话
    const sessionOpts = w.find('[data-test="adjust-session"]').findAll('option')
    expect(sessionOpts).toHaveLength(1)
    expect(sessionOpts[0].text()).toContain('模拟盘B')

    await w.find('[data-test="adjust-portfolio"]').setValue('1')
    await w.find('[data-test="adjust-strategy"]').setValue('11')
    await w.find('[data-test="adjust-code"]').setValue('600211')
    await w.find('[data-test="adjust-delta"]').setValue('-1300')
    await w.find('[data-test="adjust-price"]').setValue('10.5')
    await w.find('[data-test="adjust-next"]').trigger('click')
    await flushPromises()

    // 确认页展示具体动作/数量/金额；此时仍未调接口
    const confirmText = w.find('[data-test="adjust-modal"]').text()
    expect(confirmText).toContain('卖出（扣除）')
    expect(confirmText).toContain('1300 股')
    expect(confirmText).toContain('13650.00')
    expect(mockAdjustLivePosition).not.toHaveBeenCalled()

    await w.find('[data-test="adjust-confirm"]').trigger('click')
    await flushPromises()
    expect(mockAdjustLivePosition).toHaveBeenCalledWith(8, {
      portfolio_strategy_id: 1, strategy_id: 11, stock_code: '600211',
      quantity_delta: -1300, price: 10.5,
    })
    expect(w.find('[data-test="adjust-modal"]').exists()).toBe(false)
    expect(w.text()).toContain('改账已写入合成成交：600211 SELL 1300 股')
    w.unmount()
  })

  it('差异核销：接受差异弹确认框（可填入账价），确认后调接口并刷新', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(mockGetLiveReconciliationDiffs as any).mockResolvedValue({
      session_id: 7,
      diffs: [{
        id: 3, diff_type: 'position', portfolio_id: 1, stock_code: '002922.SZ',
        expected: '2500', actual: '2400', delta: '-100',
        status: 'open', resolution: null, created_at: '2026-11-23T15:05:00+08:00',
      }],
      status_counts: { open: 1 },
    })
    ;(mockResolveLiveReconciliationDiff as any).mockResolvedValue({})
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text() === '差异核销')!.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="diffs-panel"]').text()).toContain('002922.SZ')

    await w.find('[data-test="diff-accept"]').trigger('click')
    const modal = w.find('[data-test="diff-modal"]')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('接受：以柜台为准按实际入账')

    await w.find('[data-test="diff-price"]').setValue('9.9')
    await w.find('[data-test="diff-resolution"]').setValue('柜台对账')
    await w.find('[data-test="diff-confirm"]').trigger('click')
    await flushPromises()

    expect(mockResolveLiveReconciliationDiff).toHaveBeenCalledWith(7, 3, {
      action: 'accept', resolution: '柜台对账', price: 9.9,
    })
    expect(w.find('[data-test="diff-modal"]').exists()).toBe(false)
    expect(w.text()).toContain('差异 #3 已处理（按实际入账）')
    w.unmount()
  })

  it('差异核销失败：错误原因显示在确认框内', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(mockGetLiveReconciliationDiffs as any).mockResolvedValue({
      session_id: 7,
      diffs: [{
        id: 4, diff_type: 'cash', portfolio_id: 1, stock_code: null,
        expected: '1000', actual: '900', delta: '-100',
        status: 'open', resolution: null, created_at: null,
      }],
      status_counts: { open: 1 },
    })
    ;(mockResolveLiveReconciliationDiff as any).mockRejectedValue(
      new Error('差异不存在或已处理'))
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text() === '差异核销')!.trigger('click')
    await flushPromises()

    await w.find('[data-test="diff-accept"]').trigger('click')
    await w.find('[data-test="diff-confirm"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="diff-modal"]').exists()).toBe(true)
    expect(w.find('[data-test="diff-error"]').text()).toContain('差异不存在或已处理')
    w.unmount()
  })
})

describe('LiveSessions — 末级本地分钟源横幅（2026-12-01）', () => {
  const baseDetail = {
    account_snapshot: null,
    trading_calendar: null,
    minute_download: { enabled: true, alive: true, codes: 496 },
  }

  async function mountWithDetail(detail: Record<string, unknown>) {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue(detail)
    vi.useFakeTimers()
    const w = mount(LiveSessions)
    // refreshBridgeOnline 挂在 15s 轮询上（首轮也走这个定时器）
    await vi.advanceTimersByTimeAsync(15000)
    await flushPromises()
    return w
  }

  afterEach(() => {
    vi.useRealTimers()
  })

  it('末级源无数据 + 自有库覆盖低 → 红色，且文案不再说「回退快照合成」', async () => {
    const w = await mountWithDetail({
      ...baseDetail,
      minute_source: {
        enabled: true, stalled: true, participating: true,
        last_advance_at: '2026-11-30 11:29:00', lag_seconds: 2007,
      },
      minute_route: { requests: 100, store: 10, inner: 90 },
    })

    const banner = w.find('[data-test="minute-source-banner"]')
    expect(banner.classes()).toContain('minute-source-alert')
    expect(banner.text()).toContain('末级本地源不可用')
    expect(banner.text()).toContain('本轮跳过')
    expect(banner.text()).toContain('自有库当前只承担')
    expect(banner.text()).toContain('10%')
    expect(banner.text()).toContain('496 只')          // 实时池数，非硬编码
    expect(banner.text()).toContain('盘中分钟数据轮询（自有库 → 快照 → 通达信本地）')
    expect(banner.text()).not.toContain('请确认已启用数据下载工具')
    expect(banner.text()).not.toContain('已自动回落快照合成')
    w.unmount()
  })

  it('末级源无数据但自有库覆盖正常 → 黄色观测项，不亮红', async () => {
    const w = await mountWithDetail({
      ...baseDetail,
      minute_source: {
        enabled: true, stalled: true, participating: true,
        last_advance_at: '2026-11-30 11:29:00', lag_seconds: 2007,
      },
      minute_route: { requests: 100, store: 97, inner: 3 },
    })

    const banner = w.find('[data-test="minute-source-banner"]')
    expect(banner.classes()).toContain('minute-source-warn')
    expect(banner.classes()).not.toContain('minute-source-alert')
    expect(banner.text()).toContain('自有库/快照不受影响')
    w.unmount()
  })

  it('从未前进（lag=null）→ 说「本时段至今没有当日分钟数据」，不报滞后秒数', async () => {
    const w = await mountWithDetail({
      ...baseDetail,
      minute_source: {
        enabled: true, stalled: true, participating: true,
        last_advance_at: null, lag_seconds: null, no_today_data: true,
      },
      minute_route: { requests: 100, store: 20, inner: 80 },
    })

    const banner = w.find('[data-test="minute-source-banner"]')
    expect(banner.text()).toContain('本时段无数据')
    expect(banner.text()).not.toContain('已滞后')
    w.unmount()
  })

  it('无运行会话（minute_source 为 null）→ 只给短提示，不塌成启用说明长文', async () => {
    ;(getLiveSessions as any).mockResolvedValue([])
    ;(getLiveSession as any).mockResolvedValue({ ...baseDetail })
    vi.useFakeTimers()
    const w = mount(LiveSessions)
    await vi.advanceTimersByTimeAsync(15000)
    await flushPromises()

    const banner = w.find('[data-test="minute-source-banner"]')
    expect(banner.text()).toContain('会话未运行，启动会话后可见实时观测')
    expect(banner.text()).not.toContain('取数顺序固定为')
    expect(banner.text()).not.toContain('TDX数据工具.exe')
    w.unmount()
  })

  it('末级源未启用（enabled=false）→ 仍保留启用说明长文', async () => {
    const w = await mountWithDetail({
      ...baseDetail,
      minute_source: { enabled: false },
      minute_route: null,
    })

    const banner = w.find('[data-test="minute-source-banner"]')
    expect(banner.text()).toContain('取数顺序固定为')
    expect(banner.text()).toContain('native_minute.enabled')
    expect(banner.text()).not.toContain('会话未运行，启动会话后可见实时观测')
    w.unmount()
  })
})

describe('LiveSessions — 逐 1m 风控建议卡默认折叠（2026-12-25）', () => {
  const minuteSession = {
    id: 12, name: '分钟盘', mode: 'live', status: 'stopped', engine: 'tdx',
    started_at: null, stopped_at: null, portfolio_ids: [],
    minute_strategy_periods: ['1m'],
    intraday_mismatched_risk_enabled: null,
    intraday_mismatched_risk_effective: false,
  }

  it('默认折叠长说明，但「启用并固化 / 保持关闭并固化」按钮仍可见', async () => {
    ;(getLiveSessions as any).mockResolvedValue([minuteSession])
    const w = mount(LiveSessions)
    await flushPromises()

    const banner = w.find('[data-test="risk-auto-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).not.toContain('未点击按钮不会写入数据库')
    expect(banner.text()).toContain('启用并固化')
    expect(banner.text()).toContain('保持关闭并固化')

    await w.find('[data-test="risk-auto-toggle"]').trigger('click')
    await flushPromises()
    expect(banner.text()).toContain('未点击按钮不会写入数据库')
    expect(banner.text()).toContain('启用并固化')
    w.unmount()
  })
})

describe('LiveSessions.vue 工作台深链页签', () => {
  const originalSearch = window.location.search

  afterEach(() => {
    window.history.replaceState({}, '', '/live' + originalSearch)
  })

  /** 挂载后当前高亮的工作台页签（btn-primary 的按钮文本）。 */
  function activeTab(w: any): string {
    const tabs = ['持仓', '委托', '待审批', '成交', '决策/拦截', '预警信号', '门控快照',
      '差异核销', '待生效', '人工操作', '桥/风控', '对账日报', '净值曲线', '外部信号单']
    return w.findAll('button.btn-primary.btn-sm')
      .map((b: any) => b.text().trim())
      .find((t: string) => tabs.includes(t)) || ''
  }

  it.each([
    ['pending', '待生效'],
    ['extsignal', '外部信号单'],
    ['approvals', '待审批'],
    ['decisions', '决策/拦截'],
    ['netvalue', '净值曲线'],
  ])('?tab=%s 深链落到「%s」页签', async (tab, label) => {
    window.history.replaceState({}, '', `/live?tab=${tab}`)
    const w = mount(LiveSessions)
    await flushPromises()
    expect(activeTab(w)).toBe(label)
    w.unmount()
  })

  it('非法 tab 回落默认持仓页签', async () => {
    window.history.replaceState({}, '', '/live?tab=not_a_tab')
    const w = mount(LiveSessions)
    await flushPromises()
    expect(activeTab(w)).toBe('持仓')
    w.unmount()
  })
})

describe('LiveSessions — 分钟缺口台账与按需补数', () => {
  async function mountWithGaps(gaps: Record<string, unknown> | null) {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({
      account_snapshot: null,
      trading_calendar: null,
      minute_download: {
        enabled: true, alive: true, codes: 496, judgement_gaps: gaps,
      },
    })
    vi.useFakeTimers()
    const w = mount(LiveSessions)
    await vi.advanceTimersByTimeAsync(15000)
    await flushPromises()
    return w
  }

  afterEach(() => {
    vi.useRealTimers()
  })

  it('影响判定的缺口用黄色徽标展示，并给出样例', async () => {
    const w = await mountWithGaps({
      trade_date: '2026-12-11', rows: 3, flagged: 3, affects_judgment: 2,
      missing_labels: 12, repaired_at: null,
      sample: [
        { code: '600000', missing_count: 10 },
        { code: '000001', missing_count: 2 },
      ],
    })

    const badge = w.find('[data-test="gap-badge"]')
    expect(badge.classes()).toContain('badge-orange')
    expect(badge.text()).toContain('2 只影响判定')
    expect(w.find('[data-test="gap-detail"]').text()).toContain('600000(10)')
    w.unmount()
  })

  it('无缺口时保持中性灰，不误报红色', async () => {
    const w = await mountWithGaps({
      trade_date: '2026-12-14', rows: 0, flagged: 0, affects_judgment: 0,
      missing_labels: 0, sample: [],
    })

    const badge = w.find('[data-test="gap-badge"]')
    expect(badge.classes()).toContain('badge-gray')
    expect(badge.text()).toContain('无影响判定的缺口')
    w.unmount()
  })

  it('点击「补数」调用按需补数接口并显示结果', async () => {
    ;(backfillLiveMinute as any).mockResolvedValue({
      date: '2026-12-11', source: 'running_sessions', codes: 2,
      days: ['2026-12-11'], requests: 2, bars: 5, repaired: 5,
      still_missing: 1, failures: 0, throttled: true, truncated: false,
    })
    const w = await mountWithGaps({
      trade_date: '2026-12-11', affects_judgment: 1, missing_labels: 6,
      sample: [],
    })

    await w.find('[data-test="gap-backfill"]').trigger('click')
    await flushPromises()

    expect(backfillLiveMinute).toHaveBeenCalled()
    const text = w.find('[data-test="gap-backfill-result"]').text()
    expect(text).toContain('补 5 根')
    expect(text).toContain('已让行实盘')
    expect(text).toContain('仍缺 1 个标签')
    w.unmount()
  })

  it('补数结果披露实际池；退回最近会话时给出 ⚠ 提示（避免以为缺口已修完）', async () => {
    ;(backfillLiveMinute as any).mockResolvedValue({
      date: '2026-12-11', source: 'session_latest:3', codes: 2,
      pool: { source: 'session_latest:3', date: '2026-12-11', session_id: 3,
        session_name: '中证500', pool_size: 577, used: 2, fallback: true },
      hint: '2026-12-11 没有匹配到当日会话，已退回最近会话 #3 的组合池（577 只）；要补当时的池请显式传 portfolio_ids / codes',
      days: ['2026-12-11'], requests: 2, bars: 5, repaired: 5,
      still_missing: 1, failures: 0, throttled: false, truncated: false,
    })
    const w = await mountWithGaps({
      trade_date: '2026-12-11', affects_judgment: 1, missing_labels: 6,
      sample: [],
    })

    await w.find('[data-test="gap-backfill"]').trigger('click')
    await flushPromises()

    const text = w.find('[data-test="gap-backfill-result"]').text()
    expect(text).toContain('⚠')
    expect(text).toContain('已退回最近会话')
    expect(text).toContain('池 中证500 577 只')
    w.unmount()
  })

  it('没有运行中会话时仍能从实盘页发起补数（standalone 入口）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([])
    ;(backfillLiveMinute as any).mockResolvedValue({
      date: '2026-12-11', source: 'latest_session', codes: 1,
      days: ['2026-12-11'], requests: 1, bars: 2, repaired: 2,
      still_missing: 0, failures: 0,
    })
    vi.useFakeTimers()
    const w = mount(LiveSessions)
    await vi.advanceTimersByTimeAsync(15000)
    await flushPromises()

    // 无会话详情：观测区退回 standalone，但补数入口必须在
    expect(w.find('[data-test="minute-obs-empty"]').exists()).toBe(false)
    expect(w.find('[data-test="minute-obs-standalone"]').exists()).toBe(true)
    const btn = w.find('[data-test="gap-backfill"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()
    expect(backfillLiveMinute).toHaveBeenCalled()
    expect(w.find('[data-test="gap-backfill-result"]').text()).toContain('补 2 根')
    w.unmount()
  })

  it('本地 .lc1 落后时给出黄色提示（P2 字段前端可见）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({
      account_snapshot: null,
      trading_calendar: null,
      minute_download: { enabled: true, alive: true, codes: 496 },
      minute_source: {
        enabled: true, participating: true, stalled: false,
        local_files: {
          enabled: true, checked: 12, newest_at: '2026-12-03 15:00',
          age_days: 11, stale: true,
        },
      },
    })
    vi.useFakeTimers()
    const w = mount(LiveSessions)
    await vi.advanceTimersByTimeAsync(15000)
    await flushPromises()

    const line = w.find('[data-test="local-minute-files"]')
    expect(line.exists()).toBe(true)
    expect(line.text()).toContain('落后 11 天')
    expect(w.find('[data-test="local-minute-stale"]').exists()).toBe(true)
    w.unmount()
  })
})

describe('LiveSessions — 会话级退出模式（与回测四模式同口径）', () => {
  const mockPortfolios = [{ id: 1, name: '稳健组合' }]

  it('新建默认未显式设置 → 提交 exit_mode=null、time_stop_bars=null，四模式选项齐全', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    const sel = w.find('select[data-field="exit_mode"]')
    expect(sel.exists()).toBe(true)
    expect(sel.text()).toContain('live')
    expect(sel.text()).toContain('signal')
    expect(sel.text()).toContain('trailing')
    expect(sel.text()).toContain('hybrid')
    expect((sel.element as HTMLSelectElement).value).toBe('')
    expect(w.find('input[data-field="time_stop_bars"]').exists()).toBe(false)

    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      exit_mode: null, time_stop_bars: null,
    }))
    w.unmount()
  })

  it('新建选 hybrid + 最长持有 20 日 → 提交 exit_mode=hybrid / time_stop_bars=20', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    await w.find('select[data-field="exit_mode"]').setValue('hybrid')
    const barsInput = w.find('input[data-field="time_stop_bars"]')
    expect(barsInput.exists()).toBe(true)
    await barsInput.setValue('20')
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      exit_mode: 'hybrid', time_stop_bars: 20,
    }))
    w.unmount()
  })

  it('新建选 signal 但不填天数 → 拦截提交并提示必填（不再提交 null）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    await w.find('select[data-field="exit_mode"]').setValue('signal')
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(createLiveSession).not.toHaveBeenCalled()
    expect(w.find('[data-test="baseline-error"]').text()).toContain('最长持有交易日')
    w.unmount()
  })

  it('编辑切到 hybrid 但清空天数 → 拦截保存并提示', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      exit_mode: 'hybrid', time_stop_bars: 15,
      exit_mode_effective: 'hybrid', time_stop_bars_effective: 15,
      exit_mode_source: 'session',
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    await w.find('input[data-field="edit-time-stop-bars"]').setValue('')
    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()

    expect(updateLiveSession).not.toHaveBeenCalled()
    expect(w.find('[data-test="session-edit-error"]').text()).toContain('最长持有交易日')
    w.unmount()
  })

  it('列表高亮非 live 生效模式；编辑弹窗回填并保存修改', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      exit_mode: 'hybrid', time_stop_bars: 15,
      exit_mode_effective: 'hybrid', time_stop_bars_effective: 15,
      exit_mode_source: 'session',
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    const badge = w.find('[data-test="session-exit-mode-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('hybrid')
    expect(badge.text()).toContain('15日')

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    expect((w.find('select[data-field="edit-exit-mode"]').element as HTMLSelectElement).value).toBe('hybrid')
    expect((w.find('input[data-field="edit-time-stop-bars"]').element as HTMLInputElement).value).toBe('15')
    expect(w.find('[data-test="edit-exit-mode-effective"]').text()).toContain('本会话显式设置')

    await w.find('select[data-field="edit-exit-mode"]').setValue('trailing')
    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()

    expect(updateLiveSession).toHaveBeenCalledWith(stoppedSession.id, expect.objectContaining({
      exit_mode: 'trailing', time_stop_bars: null,
    }))
    w.unmount()
  })

  it('新建选 signal → 保存前二次确认（取消不提交，确认才提交）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    await w.find('select[data-field="exit_mode"]').setValue('signal')
    await w.find('input[data-field="time_stop_bars"]').setValue('20')
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    // 取消 → 不提交，且提示文案明确「价格风控全关，只剩最长持有到期」
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(String(confirmSpy.mock.calls[0][0])).toContain('只剩')
    expect(createLiveSession).not.toHaveBeenCalled()

    confirmSpy.mockReturnValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()
    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      exit_mode: 'signal', time_stop_bars: 20,
    }))
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('signal 模式列表红标「仅时间止损」，启动前二次确认', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      exit_mode: 'signal', time_stop_bars: 20,
      exit_mode_effective: 'signal', time_stop_bars_effective: 20,
      exit_mode_source: 'session',
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const w = mount(LiveSessions)
    await flushPromises()

    const badge = w.find('[data-test="session-exit-mode-badge"]')
    expect(badge.text()).toContain('signal')
    expect(badge.text()).toContain('仅时间止损')
    expect(badge.classes()).toContain('badge-red')

    await w.findAll('button').find((b) => b.text().includes('启动'))!.trigger('click')
    await flushPromises()
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(startLiveSession).not.toHaveBeenCalled()
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('存量会话缺 time_stop_bars → 列表标记「配置不完整」，不自动回填', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      exit_mode: 'hybrid', time_stop_bars: null,
      exit_mode_effective: 'hybrid', time_stop_bars_effective: null,
      exit_mode_source: 'session', exit_mode_incomplete: true,
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    const flag = w.find('[data-test="session-exit-mode-incomplete"]')
    expect(flag.exists()).toBe(true)
    expect(flag.text()).toContain('配置不完整')

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    // 不自动回填：输入框仍为空，且没有触发保存
    expect((w.find('input[data-field="edit-time-stop-bars"]').element as HTMLInputElement).value).toBe('')
    expect(w.find('[data-test="edit-exit-mode-incomplete"]').exists()).toBe(true)
    expect(updateLiveSession).not.toHaveBeenCalled()
    w.unmount()
  })

  it('编辑弹窗「填入示例 20 天」只在点击后写值，仍需手动保存', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      exit_mode: 'signal', time_stop_bars: null,
      exit_mode_effective: 'signal', time_stop_bars_effective: null,
      exit_mode_source: 'session', exit_mode_incomplete: true,
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    const exampleBtn = w.find('[data-test="edit-time-stop-bars-example"]')
    expect(exampleBtn.text()).toContain('示例')
    expect((w.find('input[data-field="edit-time-stop-bars"]').element as HTMLInputElement).value).toBe('')

    await exampleBtn.trigger('click')
    await flushPromises()
    expect((w.find('input[data-field="edit-time-stop-bars"]').element as HTMLInputElement).value).toBe('20')
    expect(updateLiveSession).not.toHaveBeenCalled()

    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()
    expect(updateLiveSession).toHaveBeenCalledWith(stoppedSession.id, expect.objectContaining({
      exit_mode: 'signal', time_stop_bars: 20,
    }))
    w.unmount()
  })

  // P1-2（2026-12-24）：提前收盘价此前只能在新建时设置（编辑弹窗缺字段），
  // 而它控制真实下单 —— 编辑弹窗必须能改并能保存。
  it('编辑弹窗回填并可保存提前收盘价开关与时点', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      advance_close_enabled: true,
      advance_close_time: '14:52',
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    const enabled = w.find('input[data-field="edit-advance-close-enabled"]')
    expect((enabled.element as HTMLInputElement).checked).toBe(true)
    const timeSel = w.find('select[data-field="edit-advance-close-time"]')
    expect((timeSel.element as HTMLSelectElement).value).toBe('14:52')
    // 时点范围只有 14:51–14:55 三档（与后端校验一致）
    const values = timeSel.findAll('option').map((o) => (o.element as HTMLOptionElement).value)
    expect(values).toEqual(['14:51', '14:52', '14:55'])

    await timeSel.setValue('14:55')
    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()
    expect(updateLiveSession).toHaveBeenCalledWith(stoppedSession.id, expect.objectContaining({
      advance_close_enabled: true, advance_close_time: '14:55',
    }))
    w.unmount()
  })

  it('编辑弹窗给出系统级「报单推送确认模式」入口，且勾选行统一排版', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions, {
      global: { stubs: { RouterLink: { template: '<a :href="to"><slot /></a>', props: ['to'] } } },
    })
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    const hint = w.find('[data-test="edit-push-mode-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('系统配置')
    expect(hint.text()).toContain('batch_auto')
    expect(hint.find('a').attributes('href')).toBe('/system')
    // 三个普通勾选行统一用 .edit-check-row（避免勾选框贴滚动裁切边被吃左边框）
    expect(w.findAll('[data-test="session-edit-modal"] .edit-check-row').length).toBeGreaterThanOrEqual(3)
    expect(w.find('[data-test="session-edit-modal"] .opt-check').exists()).toBe(true)
    w.unmount()
  })

  it('编辑弹窗回填并可保存 G1 资金池强制约束开关（原仅 PUT API）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      capital_enforce_enabled: false,
    }])
    ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    const enforce = w.find('input[data-test="edit-capital-enforce"]')
    expect(enforce.exists()).toBe(true)
    expect((enforce.element as HTMLInputElement).checked).toBe(false)
    await enforce.setValue(true)
    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()
    expect(updateLiveSession).toHaveBeenCalledWith(stoppedSession.id, expect.objectContaining({
      capital_enforce_enabled: true,
    }))
    w.unmount()
  })
})

describe('LiveSessions — 盘前参数生效值可见性（P2-7）', () => {
  it('编辑弹窗显示 pre_open_auction_effective 与来源（session/global）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      pre_open_auction_enabled: true,
      pre_open_auction_end_time: '09:18',
      pre_open_auction_price_bias_pct: 1.5,
      pre_open_auction_effective: {
        enabled: true, end_time: '09:18', price_bias_pct: 1.5,
        source: 'session', overrides: ['enabled', 'end_time'],
      },
    }])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    const p = w.find('[data-test="edit-pre-open-effective"]')
    expect(p.exists()).toBe(true)
    expect(p.text()).toContain('开启')
    expect(p.text()).toContain('09:18')
    expect(p.text()).toContain('1.5%')
    expect(p.text()).toContain('本会话覆盖')
    expect(p.text()).toContain('enabled、end_time')
    w.unmount()
  })

  it('跟随全局时显示「全局默认」，让价上限为空显示不设', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      pre_open_auction_effective: {
        enabled: false, end_time: '09:20', price_bias_pct: null,
        source: 'global', overrides: [],
      },
    }])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    const p = w.find('[data-test="edit-pre-open-effective"]')
    expect(p.text()).toContain('关闭')
    expect(p.text()).toContain('不设')
    expect(p.text()).toContain('全局默认')
    w.unmount()
  })
})

describe('LiveSessions — 指增卫星口径提示（只提示，不硬拒绝）', () => {
  // 一个组合挂多档指增配置：徽标逐档显示，口径比对也逐档做
  const satellitePortfolio = {
    id: 1, name: '卫星组合',
    index_enhancement_satellites: [
      { config_id: 11, config_name: '指增8:2', satellite_exit_mode: 'hybrid', satellite_time_stop_bars: 20 },
      { config_id: 12, config_name: '指增9:1', satellite_exit_mode: 'signal', satellite_time_stop_bars: 5 },
    ],
  }
  const plainPortfolio = { id: 2, name: '普通组合' }

  async function openCreate(w: any) {
    await w.findAll('button').find((b: any) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
  }

  it('组合选项显示指增卫星徽标（hybrid 20 日 / signal 5 日）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([satellitePortfolio, plainPortfolio])
    const w = mount(LiveSessions)
    await flushPromises()
    await openCreate(w)

    const badges = w.findAll('[data-test="satellite-badge"]')
    expect(badges.length).toBe(2)
    expect(badges[0].text()).toBe('指增卫星 · hybrid 20 日')
    expect(badges[1].text()).toBe('指增卫星 · signal 5 日')
    // 无绑定组合不出徽标
    const plainLabel = w.findAll('label.portfolio-check')
      .find((l) => l.text().includes('普通组合'))!
    expect(plainLabel.find('[data-test="satellite-badge"]').exists()).toBe(false)
    w.unmount()
  })

  it('选中指增卫星组合 → 即便退出模式一致也提示资金口径（实盘不按核心:卫星分账），确认后照常保存', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{
      id: 1, name: '卫星组合',
      index_enhancement_satellites: [
        { config_id: 11, config_name: '指增8:2', satellite_exit_mode: 'hybrid', satellite_time_stop_bars: 20 },
      ],
    }])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()
    await openCreate(w)

    await w.find('select[data-field="exit_mode"]').setValue('hybrid')
    await w.find('input[data-field="time_stop_bars"]').setValue('20')
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    // 退出模式一致 → 不再列模式差异，但资金口径必须讲清（非阻塞，确认后照常提交）；
    // 本入口默认 live，提交前另有实盘确认 → 共 2 次确认
    expect(confirmSpy).toHaveBeenCalledTimes(2)
    const text = String(confirmSpy.mock.calls[0][0])
    expect(text).toContain('实盘不按核心:卫星比例分账')
    expect(text).toContain('会话基准 × 该组合权重')
    expect(text).not.toContain('指增回测中按')
    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      exit_mode: 'hybrid', time_stop_bars: 20,
    }))
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('未选指增卫星组合 → 不弹口径确认（仿真模式无实盘确认）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([plainPortfolio])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()
    await openCreate(w)

    await w.find('select[data-field="create-mode"]').setValue('simulation')
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(confirmSpy).not.toHaveBeenCalled()
    expect(createLiveSession).toHaveBeenCalled()
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('会话模式未显式设置（按 live）与卫星 hybrid 不一致 → 弹一次确认，确认后照常提交', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([satellitePortfolio])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()
    await openCreate(w)

    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    // 两档配置都与 live 不一致 → 一次口径确认里列全，不重复弹（之后另有实盘确认）
    expect(confirmSpy).toHaveBeenCalledTimes(2)
    const text = String(confirmSpy.mock.calls[0][0])
    expect(text).toContain('指增回测中按 hybrid 20 日 执行')
    expect(text).toContain('指增回测中按 signal 5 日 执行')
    expect(text).toContain('当前会话按 live')
    expect(text).toContain('资金口径')
    expect(text).toContain('继续保存')
    // 非阻塞：确认后正常提交（exit_mode 仍未显式设置 → null）
    expect(createLiveSession).toHaveBeenCalledWith(expect.objectContaining({
      exit_mode: null, time_stop_bars: null,
    }))
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('确认框点取消 → 本次不提交（可再次提交，不写任何后端强校验）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([satellitePortfolio])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const w = mount(LiveSessions)
    await flushPromises()
    await openCreate(w)

    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()
    expect(createLiveSession).not.toHaveBeenCalled()

    confirmSpy.mockReturnValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()
    expect(createLiveSession).toHaveBeenCalled()
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('编辑弹窗显示徽标；会话 trailing ≠ 卫星 hybrid → 确认后照常保存', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession,
      exit_mode: 'trailing', time_stop_bars: null,
      exit_mode_effective: 'trailing', time_stop_bars_effective: null,
      exit_mode_source: 'session',
      portfolio_ids: [1],
    }])
    ;(getPortfolios as any).mockResolvedValue([satellitePortfolio])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const w = mount(LiveSessions)
    await flushPromises()

    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    expect(w.findAll('[data-test="edit-satellite-badge"]').length).toBe(2)

    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(String(confirmSpy.mock.calls[0][0])).toContain('当前会话按 trailing')
    expect(updateLiveSession).toHaveBeenCalledWith(stoppedSession.id, expect.objectContaining({
      exit_mode: 'trailing', time_stop_bars: null,
    }))
    confirmSpy.mockRestore()
    w.unmount()
  })
})

describe('LiveSessions — 退出模式徽标恒显示（E-11）', () => {
  it('live 会话也渲染灰色「退出：live」；signal 用红色', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { ...runningSession, exit_mode: null, exit_mode_effective: 'live' },
      { ...stoppedSession, exit_mode: 'signal', exit_mode_effective: 'signal', time_stop_bars: 20 },
    ])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    const badges = w.findAll('[data-test="session-exit-mode-badge"]')
    expect(badges.length).toBe(2)
    expect(badges[0].text()).toContain('退出：live')
    expect(badges[0].classes()).toContain('badge-gray')
    expect(badges[1].text()).toContain('退出：signal')
    expect(badges[1].classes()).toContain('badge-red')
    w.unmount()
  })
})

describe('LiveSessions — 存量非法 exit_mode 归一（P2-10）', () => {
  it('回显归一为空并提示原值非法已回落 live，保存不发非法值', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession, exit_mode: 'weird_legacy', time_stop_bars: null,
    }])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()

    const notice = w.find('[data-test="edit-exit-mode-illegal"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('weird_legacy')
    expect(notice.text()).toContain('已回落 live')
    expect((w.find('select[data-field="edit-exit-mode"]').element as HTMLSelectElement).value).toBe('')

    await w.find('[data-test="session-edit-save"]').trigger('click')
    await flushPromises()
    expect(updateLiveSession).toHaveBeenCalledWith(stoppedSession.id, expect.objectContaining({
      exit_mode: null,
    }))
    w.unmount()
  })

  it('合法 exit_mode 不显示提示', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{
      ...stoppedSession, exit_mode: 'trailing', time_stop_bars: null,
    }])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.find('[data-test="session-edit-open"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="edit-exit-mode-illegal"]').exists()).toBe(false)
    expect((w.find('select[data-field="edit-exit-mode"]').element as HTMLSelectElement).value).toBe('trailing')
    w.unmount()
  })
})

describe('LiveSessions — 模式可见性（P2-8）', () => {
  it('列表模式徽标恒显示（live 红 / simulation 灰），不只在非 live 时渲染', async () => {
    ;(getLiveSessions as any).mockResolvedValue([
      { ...runningSession, mode: 'live' },
      { ...stoppedSession, mode: 'simulation' },
    ])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    const badges = w.findAll('[data-test="session-mode-badge"]')
    expect(badges.length).toBe(2)
    expect(badges[0].text()).toContain('实盘')
    expect(badges[0].classes()).toContain('badge-red')
    expect(badges[1].text()).toContain('仿真')
    expect(badges[1].classes()).toContain('badge-gray')
    w.unmount()
  })

  it('工作台聚焦标题同样显示模式徽标（详情常显）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([{ ...runningSession, mode: 'live' }])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    const badge = w.find('[data-test="workbench-mode-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('实盘')
    w.unmount()
  })

  it('实盘模式提交前确认：取消则不创建；文案写明真实委托/真实资金', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([{ id: 1, name: '组合A' }])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()
    await w.findAll('input[data-portfolio-check]')[0].setValue(true)
    await w.findAll('button').find((b) => b.text().includes('确认'))!.trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalledTimes(1)
    const text = String(confirmSpy.mock.calls[0][0])
    expect(text).toContain('实盘')
    expect(text).toContain('真实委托')
    expect(text).toContain('真实资金')
    expect(createLiveSession).not.toHaveBeenCalled()
    confirmSpy.mockRestore()
    w.unmount()
  })

  it('新建实盘弹窗长说明折叠排版：表单控件直达、说明可按需展开', async () => {
    ;(getLiveSessions as any).mockResolvedValue([stoppedSession])
    ;(getPortfolios as any).mockResolvedValue([])
    const w = mount(LiveSessions)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('新建实盘'))!.trigger('click')
    await flushPromises()

    const modal = w.find('[data-test="session-create-modal"]')
    expect(modal.exists()).toBe(true)
    const details = modal.findAll('details.form-help-details')
    expect(details.length).toBeGreaterThanOrEqual(3)
    // 默认折叠，避免长段技术说明淹没表单控件
    expect(details.every((d) => !d.attributes('open'))).toBe(true)
    expect(details.map((d) => d.find('summary').text()).join(' | ')).toContain('买卖方向')
    expect(modal.find('select[data-field="intraday_mismatched_risk_enabled"]').exists()).toBe(true)
    expect(modal.find('select[data-field="exit_mode"]').exists()).toBe(true)
    expect(modal.find('input[data-field="gate_recheck_on_execute"]').exists()).toBe(true)
    await details[0].find('summary').trigger('click')
    expect(details[0].attributes('open')).toBeDefined()
    w.unmount()
  })
})

describe('LiveSessions.vue 账户全貌金额展示', () => {
  it('虚拟净值等 Decimal 字符串去尾零并按分格式展示（不裸露 28 位小尾）', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({
      account_snapshot: {
        total_asset: 976418.59,
        available_cash: 456087.59,
        market_value: 520331,
        captured_at: '2026-12-30 08:00:40',
      },
      equity_check: {
        virtual_total: '954742.5100000000000000000000',
        real_total: '976418.59',
        deviation_pct: '-0.35957136',
        out_of_pool_value: '364964.00',
      },
      trading_calendar: null,
    })
    const w = mount(LiveSessions)
    await flushPromises()

    const box = w.find('[data-test="equity-check"]')
    expect(box.exists()).toBe(true)
    expect(box.text()).toContain('954,742.51')
    expect(box.text()).not.toContain('954742.5100000000000000000000')
    expect(box.text()).toContain('976,418.59')
    expect(box.text()).toContain('364,964.00')
    expect(box.text()).toContain('-35.96%')
    w.unmount()
  })
})

describe('LiveSessions.vue 实盘工作台明细列表统一折叠（默认 5 笔）', () => {
  it('持仓超过 5 笔时默认只渲染前 5 行，展开/收起切换不丢数据', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLivePositions as any).mockResolvedValue(
      Array.from({ length: 8 }, (_, i) => ({
        stock_code: `60000${i}.SH`, quantity: 100, avg_cost: 10,
        market_value: 1000, portfolio_id: 1, strategy_id: 1, source: 'strategy',
      })),
    )
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '稳健组合', strategies: [{ id: 1, name: '日线趋势', portfolio_id: 1 }] },
    ])
    const w = mount(LiveSessions)
    await flushPromises()

    const posTable = w.findAll('table').find((t) => t.text().includes('来源'))!
    expect(posTable.findAll('tbody tr').length).toBe(5)
    const bar = w.find('[data-test="fold-positions-pool"]')
    expect(bar.exists()).toBe(true)
    expect(bar.text()).toContain('展开全部 8 笔')
    expect(bar.text()).toContain('默认仅显示前 5 笔')

    await bar.find('button').trigger('click')
    expect(posTable.findAll('tbody tr').length).toBe(8)
    expect(w.find('[data-test="fold-positions-pool"]').text()).toContain('收起')

    await w.find('[data-test="fold-positions-pool-toggle"]').trigger('click')
    expect(posTable.findAll('tbody tr').length).toBe(5)
    w.unmount()
  })

  it('委托子栏目同样默认折叠到 5 笔，可展开查看全部', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveOrders as any).mockResolvedValue(
      Array.from({ length: 7 }, (_, i) => ({
        id: i + 1, created_at: '2026-12-30 10:00:00', trade_type: 'BUY',
        stock_code: `00000${i}.SZ`, status: 'filled', quantity: 100, price: 10,
      })),
    )
    const w = mount(LiveSessions)
    await flushPromises()
    const tab = w.findAll('button').find((b) => b.text() === '委托')!
    await tab.trigger('click')
    await flushPromises()

    const bar = w.find('[data-test="fold-orders-list"]')
    expect(bar.exists()).toBe(true)
    expect(bar.text()).toContain('展开全部 7 笔')
    expect(w.find('[data-test="order-progress"]').exists()).toBe(true)
    const orderRows = () => w.findAll('[data-test="order-progress"]').length
    expect(orderRows()).toBe(5)
    await w.find('[data-test="fold-orders-list-toggle"]').trigger('click')
    expect(orderRows()).toBe(7)
    w.unmount()
  })

  it('配置指南风险提示按后端内置休市表年份动态展示，不误报 2027 无权威日历', async () => {
    ;(getLiveSessions as any).mockResolvedValue([runningSession])
    ;(getLiveSession as any).mockResolvedValue({
      account_snapshot: null,
      trading_calendar: {
        degraded: false,
        builtin_years: [2026, 2027],
        builtin_half_day_years: [2026, 2027],
        years: {},
      },
    })
    const w = mount(LiveSessions)
    await flushPromises()
    await w.find('[data-field="live-guide-toggle"]').trigger('click')
    await flushPromises()
    const guide = w.text()
    expect(guide).not.toContain('内置休市表目前只覆盖 2026 年')
    expect(guide).not.toContain('2027 年及以后无权威日历')
    expect(guide).toContain('已收录 2026、2027 年')
    w.unmount()
  })
})
