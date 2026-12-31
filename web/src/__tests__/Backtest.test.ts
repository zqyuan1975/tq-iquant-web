import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import { readFileSync } from 'node:fs'
import { useTheme } from '../composables/useTheme'
import { deriveBlockCode } from '../utils/blockCode'
import { emitNavReselect } from '../utils/navReselect'

const { CSS_VARS, SCORE_TIER_OF, stubGetComputedStyle } = vi.hoisted(() => {
  const CSS_VARS: Record<string, string> = {
    '--red': '#d6403a',
    '--green': '#1f6e4f',
    '--gold': '#f0a429',
    '--blue': '#4a7ec4',
    '--ink': '#1f3a68',
    '--ink-soft': '#6b7280',
    '--ink-faint': '#9ca3af',
    '--line': '#e5e7eb',
    '--card-bg': '#ffffff',
    '--accent': '#667eea',
    '--accent-light': '#dbeafe',
    '--score-1': '#c0392b',
    '--score-2': '#c85a10',
    '--score-3': '#8a7408',
    '--score-4': '#2c7a4b',
    '--score-5': '#14532d',
    '--overlay': 'rgba(11,11,11,.4)',
    '--chart-bg': '#123456',
  }

  const SCORE_TIER_OF: Record<string, string> = {
    '#c0392b': '卓越', '#c85a10': '优秀', '#8a7408': '良好', '#2c7a4b': '尚可', '#14532d': '偏弱',
  }

  function stubGetComputedStyle() {
    Object.defineProperty(globalThis, 'getComputedStyle', {
      value: () => ({
        getPropertyValue: (name: string) => CSS_VARS[name] ?? '',
      }),
      writable: true,
      configurable: true,
    })
  }

  stubGetComputedStyle()

  return { CSS_VARS, SCORE_TIER_OF, stubGetComputedStyle }
})

vi.mock('../api', () => ({
  getBacktestRecords: vi.fn(),
  getBacktestDetail: vi.fn(),
  runBacktest: vi.fn(),
  getBacktestRunProgress: vi.fn(),
  cancelBacktestRecord: vi.fn(),
  getPortfolios: vi.fn(),
  deleteBacktestRecord: vi.fn(),
  recomputeCrisisAlpha: vi.fn(),
  recomputeMarketRegime: vi.fn(),
  recomputeRobustness: vi.fn(),
  recomputePersistenceAnalysis: vi.fn(),
  getStockPools: vi.fn(),
  compareBacktestPools: vi.fn(),
  compareBacktestRecords: vi.fn(),
  sendUserBlock: vi.fn(),
  replaySignals: vi.fn(),
  listBacktestRunGroups: vi.fn(),
  getBacktestRunGroup: vi.fn(),
  getBacktestRunGroupAggregate: vi.fn(),
  cancelBacktestRunGroup: vi.fn(),
  deleteBacktestRunGroup: vi.fn(),
  runMultiBacktest: vi.fn(),
  precheckBacktestResume: vi.fn(),
  resumeBacktestRecord: vi.fn(),
  getBacktestResumeProgress: vi.fn(),
}))

// echarts 在 jsdom 下无真实 canvas，init 会失败 → mock 成最小桩
vi.mock('echarts', () => {
  const stub = {
    init: vi.fn(() => ({
      setOption: vi.fn(),
      resize: vi.fn(),
      dispose: vi.fn(),
    })),
    // 必须是可 new 的普通函数（组件用 new echarts.graphic.LinearGradient(...)）
    graphic: { LinearGradient: function () { return {} } },
  }
  return { default: stub, ...stub }
})

import Backtest from '../views/Backtest.vue'
import * as echarts from 'echarts'
import {
  getBacktestRecords, getBacktestDetail, runBacktest, getPortfolios,
  deleteBacktestRecord, recomputeCrisisAlpha, recomputeMarketRegime,
  recomputePersistenceAnalysis, getStockPools, compareBacktestPools,
  compareBacktestRecords, sendUserBlock, replaySignals,
  listBacktestRunGroups, getBacktestRunGroupAggregate, runMultiBacktest,
  deleteBacktestRunGroup, precheckBacktestResume, resumeBacktestRecord,
  getBacktestResumeProgress, getBacktestRunProgress,
} from '../api'

const scrollTargets: any[] = []

const mockRecords = [
  {
    id: 1, name: '回测A', portfolio_strategy_id: 1, status: 'completed',
    start_date: '2026-07-01', end_date: '2026-07-31', created_at: '2026-08-01T10:00:00',
    run_group_id: null,
  },
  {
    id: 2, name: '回测B', portfolio_strategy_id: 2, status: 'failed',
    start_date: '2026-06-01', end_date: '2026-06-30', created_at: '2026-08-02T10:00:00',
    run_group_id: null,
  },
]
const mockPortfolios = [
  { id: 1, name: '稳健组合', stock_pool_id: 1, strategies: [] },
  { id: 2, name: '激进组合', stock_pool_id: 2, strategies: [] },
]
const mockDetail = {
  record: { id: 1, name: '回测A', status: 'completed', start_date: '2026-07-01', end_date: '2026-07-31' },
  snapshots: [
    { snap_date: '2026-07-01', total_value: 100000, cash: 100000, market_value: 0, daily_return: null, cumulative_return: 0, benchmark_value: 3000 },
    { snap_date: '2026-07-02', total_value: 101000, cash: 50000, market_value: 51000, daily_return: 0.01, cumulative_return: 0.01, benchmark_value: 3060 },
    { snap_date: '2026-07-03', total_value: 99000, cash: 50000, market_value: 49000, daily_return: -0.0198, cumulative_return: -0.01, benchmark_value: 3030 },
  ],
  trades: [
    { id: 1, stock_code: '000001.SZ', trade_type: 'BUY', price: 10.0, quantity: 1000, amount: 10000, commission: 5, stamp_duty: 0, bar_time: '2026-07-02T09:30:00', signal_name: 'open_sig', signal_type: 'OPEN' },
    { id: 2, stock_code: '000001.SZ', trade_type: 'SELL', price: 10.5, quantity: 1000, amount: 10500, commission: 5, stamp_duty: 5.25, bar_time: '2026-07-03T09:30:00', signal_name: 'close_sig', signal_type: 'CLOSE' },
  ],
  evaluations: {
    total_return: 0.05, annual_return: 0.8, max_drawdown: 0.02, volatility: 0.15,
    sharpe_ratio: 1.2, sortino_ratio: 1.5, calmar_ratio: 4.0, win_rate: 0.6,
    profit_factor: 2.0, total_trades: 2, benchmark_return: 0.03, avg_holding_days: 1.5,
  },
}

beforeEach(() => {
  vi.clearAllMocks()
  stubGetComputedStyle()
  scrollTargets.length = 0
  ;(Element.prototype as any).scrollIntoView = vi.fn(function (this: any) {
    scrollTargets.push(this)
  })
  ;(getBacktestRecords as any).mockResolvedValue(mockRecords)
  ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
  ;(getBacktestDetail as any).mockResolvedValue(mockDetail)
  ;(getBacktestRunProgress as any).mockResolvedValue({
    status: 'idle', record_id: null, name: '', pct: 0, stage: '',
    elapsed_seconds: 0, eta_seconds: 0,
  })
})

describe('Backtest.vue — 列表视图', () => {
  it('挂载后渲染回测记录列表', async () => {
    const w = mount(Backtest)
    await flushPromises()

    const rows = w.findAll('tbody tr')
    expect(rows.length).toBe(2)
    expect(w.text()).toContain('回测A')
    expect(w.text()).toContain('回测B')
  })

  it('记录状态显示中文（已完成/失败）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    expect(w.text()).toContain('已完成')
    expect(w.text()).toContain('失败')
  })

  it('「回测案例」作为子栏目位于「多组合回测批」之后，可展开阅读案例文档', async () => {
    const w = mount(Backtest)
    await flushPromises()

    const groups = w.find('[data-test="run-groups"]')
    const cases = w.find('[data-test="backtest-cases-section"]')
    expect(groups.exists()).toBe(true)
    expect(cases.exists()).toBe(true)
    expect(groups.element.compareDocumentPosition(cases.element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(cases.text()).toContain('回测案例')
    expect(cases.find('[data-test="backtest-cases-page"]').exists()).toBe(false)

    await cases.find('[data-test="cases-toggle"]').trigger('click')
    await nextTick()
    expect(cases.find('[data-test="backtest-cases-page"]').exists()).toBe(true)
    expect(cases.find('.guide-md h1').text()).toContain('回测案例：中证1000容量矩阵')
    expect(cases.find('.guide-bar').exists()).toBe(false)
    w.unmount()
  })

  it('对比所选：数据返回后先退出 loading 再初始化图表（容器已挂载）', async () => {
    const completed = [
      { ...mockRecords[0], id: 1, name: '回测A', status: 'completed' },
      { ...mockRecords[0], id: 2, name: '回测B', status: 'completed' },
    ]
    ;(getBacktestRecords as any).mockResolvedValue(completed)
    const item = (id: number) => ({
      record: { ...completed[id - 1] },
      metrics: {},
      curve: [{ date: '2026-07-01', total_value: 100000, cumulative_return: 0, index_value: 1 }],
      params: { benchmark_index: '000001.SH' },
      trade_summary: {
        trades_count: 0, buy_count: 0, sell_count: 0,
        buy_amount: 0, sell_amount: 0, stocks: {},
      },
    })
    ;(compareBacktestRecords as any).mockResolvedValue({
      records: [item(1), item(2)],
      metric_rows: [], stock_rows: [], stock_rows_truncated: false,
      param_rows: [{
        key: 'strategies[1].max_positions', values: [10, 20], differs: true,
      }],
      trade_totals: [
        { trades_count: 0, buy_count: 0, sell_count: 0, buy_amount: 0, sell_amount: 0 },
        { trades_count: 0, buy_count: 0, sell_count: 0, buy_amount: 0, sell_amount: 0 },
      ],
      warnings: [],
    })

    const w = mount(Backtest)
    await flushPromises()

    const boxes = w.findAll('tbody input[type=checkbox]')
    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    const btn = w.findAll('button').find(b => b.text().startsWith('对比所选'))!
    expect(btn.attributes('disabled')).toBeUndefined()
    await btn.trigger('click')
    await flushPromises()
    await flushPromises()

    expect(w.text()).toContain('归一净值曲线（首日=1）')
    expect(w.text()).toContain('strategies[1].max_positions')
    // 回归点：init 必须拿到已挂载的图表容器；此前 loading 未结束，ref 为 null → 永不绘图
    const initArg = (echarts.init as any).mock.calls.at(-1)?.[0]
    expect(initArg).toBeInstanceOf(HTMLElement)
    expect((initArg as HTMLElement).style.height).toBe('320px')
    // 回归点：归一净值 tooltip 走 valueFormatter，浮点原始值统一显示 4 位小数
    const compareOption = (echarts.init as any).mock.results.at(-1)?.value
      .setOption.mock.calls.at(-1)?.[0]
    expect(typeof compareOption?.tooltip?.valueFormatter).toBe('function')
    expect(compareOption.tooltip.valueFormatter(10.470103833333333)).toBe('10.4701')
    expect(compareOption.tooltip.valueFormatter(null)).toBe('—')
    w.unmount()
  })

  it('每行含[查看]按钮', async () => {
    const w = mount(Backtest)
    await flushPromises()
    expect(w.findAll('button').filter(b => b.text().includes('查看')).length).toBe(2)
  })

  it('已完成单记录显示[续跑]按钮（旧响应缺子回测字段也能渲染）', async () => {
    ;(precheckBacktestResume as any).mockResolvedValue({
      ok: true, reason: null,
      info: { record_id: 1, name: '回测A', portfolio_strategy_id: 1,
        start_date: '2026-07-01', end_date: '2026-07-31', cutoff_date: '2026-07-30',
        replay_trading_days: 60, mode: 'bounded_replay', snapshot_count: 3, trade_count: 2 },
    })
    const w = mount(Backtest)
    await flushPromises()
    const btns = w.findAll('[data-test="resume-backtest"]')
    expect(btns.length).toBe(1)  // 仅 completed 的 #1，failed 的 #2 不显示
    await btns[0].trigger('click')
    await flushPromises()
    expect(precheckBacktestResume).toHaveBeenCalledWith(1)
    expect(w.find('[data-test="resume-modal"]').exists()).toBe(true)
    expect(resumeBacktestRecord).toBeDefined()
  })

  it('续跑进行中显示分阶段进度与百分比', async () => {
    ;(precheckBacktestResume as any).mockResolvedValue({
      ok: true, reason: null,
      info: { record_id: 1, name: '回测A', portfolio_strategy_id: 1,
        start_date: '2026-07-01', end_date: '2026-07-31', cutoff_date: '2026-07-30',
        replay_trading_days: 60, mode: 'bounded_replay', snapshot_count: 3, trade_count: 2 },
    })
    ;(getBacktestResumeProgress as any).mockResolvedValue({
      record_id: 1, status: 'running', mode: 'bounded_replay',
      cutoff_date: '2026-07-30', engine_start: '2026-05-06', new_end_date: '2026-08-05',
      elapsed_seconds: 12.3, error: null,
      stages: [
        { key: 'guard', label: '口径守卫与接缝恢复', status: 'done', elapsed_seconds: 0.1, percent: null, detail: 'bounded_replay' },
        { key: 'klines', label: '行情取数', status: 'done', elapsed_seconds: 8.0, percent: null, detail: '100 只' },
        { key: 'signals', label: '信号缓存 / 基准 / 门控', status: 'done', elapsed_seconds: 1.2, percent: null, detail: '' },
        { key: 'engine', label: '引擎回放（含新增段）', status: 'running', elapsed_seconds: null, percent: 42, detail: '2026-05-06 ~ 2026-08-05' },
        { key: 'persist', label: '新增结果落库', status: 'pending', elapsed_seconds: null, percent: null, detail: '' },
        { key: 'evaluation', label: '全期评估与派生分析', status: 'pending', elapsed_seconds: null, percent: null, detail: '' },
      ],
    })
    let resolveResume: (v: any) => void = () => {}
    ;(resumeBacktestRecord as any).mockImplementation(() => new Promise((r) => { resolveResume = r }))
    vi.stubGlobal('confirm', () => true)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('[data-test="resume-backtest"]').trigger('click')
    await flushPromises()
    await w.find('[data-test="confirm-resume"]').trigger('click')
    await flushPromises()
    expect(getBacktestResumeProgress).toHaveBeenCalledWith(1)
    const prog = w.find('[data-test="resume-progress"]')
    expect(prog.exists()).toBe(true)
    expect(prog.text()).toContain('42%')
    expect(prog.text()).toContain('行情取数')
    resolveResume({ status: 'completed', record_id: 1, resume_mode: 'bounded_replay',
      start_date: '2026-07-01', from_end_date: '2026-07-31', end_date: '2026-08-05',
      cutoff_date: '2026-07-30', engine_start: '2026-05-06', seed_date: null,
      appended_snapshots: 4, appended_trades: 10, elapsed_seconds: 30, warnings: [] })
    await flushPromises()
    expect(w.find('[data-test="resume-progress"]').text()).toContain('行情取数')
  })

  it('续跑完成后列表截止日同步为新日期', async () => {
    ;(precheckBacktestResume as any).mockResolvedValue({
      ok: true, reason: null,
      info: { record_id: 1, name: '回测A', portfolio_strategy_id: 1,
        start_date: '2026-07-01', end_date: '2026-07-31', cutoff_date: '2026-07-30',
        replay_trading_days: 60, mode: 'bounded_replay', snapshot_count: 3, trade_count: 2 },
    })
    ;(getBacktestResumeProgress as any).mockResolvedValue({
      record_id: 1, status: 'idle', elapsed_seconds: 0, error: null, stages: [],
    })
    ;(resumeBacktestRecord as any).mockResolvedValue({
      status: 'completed', record_id: 1, resume_mode: 'bounded_replay',
      start_date: '2026-07-01', from_end_date: '2026-07-31', end_date: '2026-08-05',
      cutoff_date: '2026-07-30', engine_start: '2026-05-06', seed_date: null,
      appended_snapshots: 4, appended_trades: 10, elapsed_seconds: 30, warnings: [],
    })
    ;(getBacktestRecords as any).mockResolvedValue(
      mockRecords.map(r => r.id === 1 ? { ...r, end_date: '2026-08-05' } : r))
    vi.stubGlobal('confirm', () => true)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('[data-test="resume-backtest"]').trigger('click')
    await flushPromises()
    await w.find('.resume-modal input[type="date"]').setValue('2026-08-05')
    await w.find('[data-test="confirm-resume"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('2026-07-01 ~ 2026-08-05')
    expect(w.text()).not.toContain('2026-07-01 ~ 2026-07-31')
  })

  it('续跑长连接断开但后端已完成时，刷新列表并按成功收尾', async () => {
    ;(precheckBacktestResume as any).mockResolvedValue({
      ok: true, reason: null,
      info: { record_id: 1, name: '回测A', portfolio_strategy_id: 1,
        start_date: '2026-07-01', end_date: '2026-07-31', cutoff_date: '2026-07-30',
        replay_trading_days: 60, mode: 'bounded_replay', snapshot_count: 3, trade_count: 2 },
    })
    ;(getBacktestResumeProgress as any).mockResolvedValue({
      record_id: 1, status: 'idle', elapsed_seconds: 0, error: null, stages: [],
    })
    ;(resumeBacktestRecord as any).mockRejectedValue(new Error('Network Error'))
    ;(getBacktestRecords as any).mockResolvedValue(
      mockRecords.map(r => r.id === 1 ? { ...r, end_date: '2026-08-05' } : r))
    vi.stubGlobal('confirm', () => true)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('[data-test="resume-backtest"]').trigger('click')
    await flushPromises()
    await w.find('.resume-modal input[type="date"]').setValue('2026-08-05')
    await w.find('[data-test="confirm-resume"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('2026-07-01 ~ 2026-08-05')
    expect(w.text()).toContain('续跑已在后端完成')
    expect(w.text()).not.toContain('续跑失败')
  })

  it('每行含[删除]按钮，点击确认后调 deleteBacktestRecord 并刷新列表', async () => {
    ;(deleteBacktestRecord as any).mockResolvedValue({})
    vi.stubGlobal('confirm', () => true)  // 用户点确认
    const w = mount(Backtest)
    await flushPromises()

    const delBtns = w.findAll('button').filter(b => b.text().includes('删除'))
    expect(delBtns.length).toBe(2)  // 每行一个
    await delBtns[0].trigger('click')
    await flushPromises()

    expect(deleteBacktestRecord).toHaveBeenCalledWith(1)  // 删第一条
    // 列表刷新：getBacktestRecords 被再次调用
    expect(getBacktestRecords).toHaveBeenCalledTimes(2)  // 初始 1 + 删除后 1
    vi.unstubAllGlobals()
  })

  it('删除点取消 → 不调 deleteBacktestRecord', async () => {
    ;(deleteBacktestRecord as any).mockClear()
    vi.stubGlobal('confirm', () => false)  // 用户点取消
    const w = mount(Backtest)
    await flushPromises()

    const delBtn = w.findAll('button').filter(b => b.text().includes('删除'))[0]
    await delBtn.trigger('click')
    await flushPromises()

    expect(deleteBacktestRecord).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('load 失败 → 显示错误条，列表清空，页面不崩', async () => {
    ;(getBacktestRecords as any).mockRejectedValue({ response: { data: { message: '网络中断' } } })
    const w = mount(Backtest)
    await flushPromises()

    expect(w.text()).toContain('加载失败')
    expect(w.text()).toContain('网络中断')
    expect(w.findAll('tbody tr').length).toBe(0)
    w.unmount()
  })

  it('查看详情失败 → alert 提示，不进详情视图', async () => {
    ;(getBacktestDetail as any).mockRejectedValue({ response: { data: { message: '记录不存在' } } })
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Backtest)
    await flushPromises()

    const viewBtn = w.findAll('button').filter(b => b.text().includes('查看'))[0]
    await viewBtn.trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(alertMock.mock.calls[0][0]).toContain('加载详情失败')
    // 仍在列表视图（未切到详情报告页）
    expect(w.find('.report-page').exists()).toBe(false)
    vi.unstubAllGlobals()
  })
})

describe('Backtest.vue — 发起回测', () => {
  it('点[+发起回测]弹 Modal，含组合下拉/名称/起止日期', async () => {
    const w = mount(Backtest)
    await flushPromises()

    expect(w.find('.modal-overlay').exists()).toBe(false)
    await w.find('button.btn-primary').trigger('click')  // +发起回测
    expect(w.find('.modal-overlay').exists()).toBe(true)
    // 组合下拉含已加载组合
    const poolSelect = w.findAll('select').find(s => s.html().includes('稳健组合'))
    expect(poolSelect).toBeTruthy()
    // 起止日期 input
    expect(w.find('input[type="date"]').exists()).toBe(true)
    const today = new Date()
    const fmt = (d: Date) => {
      const m = String(d.getMonth() + 1).padStart(2, '0')
      const day = String(d.getDate()).padStart(2, '0')
      return `${d.getFullYear()}-${m}-${day}`
    }
    const dateInputs = w.findAll('input[type="date"]')
    expect((dateInputs[0].element as HTMLInputElement).value).toBe('2021-01-01')
    expect((dateInputs[1].element as HTMLInputElement).value).toBe(fmt(today))
  })

  it('填表提交 → 调 runBacktest，参数含 portfolio_strategy_id/name/起止日期', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 99 })
    vi.stubGlobal('alert', () => {})  // 吞掉校验 alert，避免噪声
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 打开 Modal

    await w.find('input[placeholder*="回测"]').setValue('NEW_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('.modal-actions button.btn-primary').trigger('click')  // 确定
    await flushPromises()

    expect(runBacktest).toHaveBeenCalledTimes(1)
    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.name).toBe('NEW_BT')
    expect(arg.portfolio_strategy_id).toBe(1)  // 默认选第一个
    expect(arg.start_date).toBe('2026-07-01')
    expect(arg.end_date).toBe('2026-07-31')
    expect(arg.dividend_mode).toBe('exact')  // 默认不复权+显式公司行为
    expect(arg.bond_t0_enabled).toBe(false)  // 可转债 T+0 默认关
    expect(arg.bond_lot_enabled).toBe(false)  // 可转债 10 张取整默认关
    // 高级选项四项默认勾选（2026-12-18），门槛比例 0.3；其余仍默认关
    expect(arg.is_oos_gate_enabled).toBe(true)
    expect(arg.oos_gate_min_ratio).toBe(0.3)
    expect(arg.fee_reserve_enabled).toBe(true)
    expect(arg.adaptive_slippage_enabled).toBe(true)
    expect(arg.volume_limit_enabled).toBe(true)
    expect(arg.daily_close_peak_enabled).toBe(false)
    expect(arg.limit_fill_enabled).toBeUndefined()
    vi.unstubAllGlobals()
  })

  it('基础回测运行期展示进度条弹窗，POST 返回后关闭', async () => {
    let release!: (v: any) => void
    ;(runBacktest as any).mockImplementation(() => new Promise(r => { release = r }))
    ;(getBacktestRunProgress as any).mockResolvedValue({
      status: 'running', record_id: 108, name: 'PROGRESS_BT', pct: 42,
      stage: '逐日撮合', elapsed_seconds: 30, eta_seconds: 40,
    })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('PROGRESS_BT')
    const dates = w.findAll('input[type="date"]')
    await dates[0].setValue('2026-07-01')
    await dates[1].setValue('2026-07-31')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(getBacktestRunProgress).toHaveBeenCalled()
    expect(w.find('[data-test="run-progress-modal"]').exists()).toBe(true)
    // 非模态浮卡：不铺全屏遮罩，等待期仍可操作其它栏目；文案统一「取消回测」
    expect(w.find('[data-test="run-progress-modal"].modal-overlay').exists()).toBe(false)
    expect(w.find('[data-test="run-progress-modal"]').text()).toContain('取消回测')
    expect(w.find('[data-test="run-progress-modal"]').text()).toContain('42%')
    expect(w.find('[data-test="run-progress-modal"]').text()).toContain('逐日撮合')
    expect(w.find('[data-test="run-progress-modal"]').text()).toContain('已用 30.0s')
    release({ record_id: 108 })
    await flushPromises()
    expect(w.find('[data-test="run-progress-modal"]').exists()).toBe(false)
    vi.unstubAllGlobals()
  })

  it('高级选项四项默认勾选且门槛比例 0.3 → 展开面板可见、提交回落 ratio 0.3', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 106 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 打开 Modal
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    for (const key of ['is_oos_gate_enabled', 'fee_reserve_enabled', 'adaptive_slippage_enabled', 'volume_limit_enabled']) {
      expect((w.find(`input[data-field="${key}"]`).element as HTMLInputElement).checked).toBe(true)
    }
    expect((w.find('input[data-field="oos_gate_min_ratio"]').element as HTMLInputElement).value).toBe('0.3')
    expect((w.find('input[data-field="daily_close_peak_enabled"]').element as HTMLInputElement).checked).toBe(false)
    await w.find('input[placeholder*="回测"]').setValue('DEFAULT_ADV_BT')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.oos_gate_min_ratio).toBe(0.3)
    expect(arg.is_oos_gate_enabled).toBe(true)
    vi.unstubAllGlobals()
  })

  it('复权模式选 dual → 提交参数带 dividend_mode=dual', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 100 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('DUAL_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    const modeSelect = w.findAll('select').find((s) => s.text().includes('前复权'))!
    await modeSelect.setValue('dual')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.dividend_mode).toBe('dual')
    vi.unstubAllGlobals()
  })

  it('高级选项默认勾选的费用预留 + 自适应滑点 → 填写冲击系数后提交覆盖', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 101 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('ADV_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    // 展开高级选项
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('input[data-field="fee_reserve_enabled"]').setValue(true)
    await w.find('input[data-field="adaptive_slippage_enabled"]').setValue(true)
    await w.find('input[data-field="slippage_impact_coef"]').setValue('25')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.fee_reserve_enabled).toBe(true)
    expect(arg.adaptive_slippage_enabled).toBe(true)
    expect(arg.slippage_impact_coef).toBeCloseTo(0.25)
    vi.unstubAllGlobals()
  })

  it('高级选项勾选日末峰值保护 → 提交参数带 daily_close_peak_enabled=true', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 103 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('PEAK_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    const checkbox = w.find('input[data-field="daily_close_peak_enabled"]')
    expect((checkbox.element as HTMLInputElement).checked).toBe(false)
    await checkbox.setValue(true)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.daily_close_peak_enabled).toBe(true)
    vi.unstubAllGlobals()
  })

  it('高级选项日内亏损口径默认跟随组合 → 不发送 daily_loss_basis 字段', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 104 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('DL_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    const sel = w.find('select[data-field="daily_loss_basis"]')
    expect((sel.element as HTMLSelectElement).value).toBe('')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    // 空串=跟随组合（后端回落组合默认 equity）
    expect((runBacktest as any).mock.calls[0][0]).not.toHaveProperty('daily_loss_basis')
    vi.unstubAllGlobals()
  })

  it('高级选项选择初始资金口径 → 提交参数带 daily_loss_basis=initial', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 105 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('DL_BT2')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('select[data-field="daily_loss_basis"]').setValue('initial')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect((runBacktest as any).mock.calls[0][0].daily_loss_basis).toBe('initial')
    vi.unstubAllGlobals()
  })

  it('高级选项勾选可转债 T+0 + 10 张取整 → 提交参数带 bond_t0/bond_lot=true', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 102 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('BOND_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    // 展开高级选项
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('input[data-field="bond_t0_enabled"]').setValue(true)
    await w.find('input[data-field="bond_lot_enabled"]').setValue(true)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.bond_t0_enabled).toBe(true)
    expect(arg.bond_lot_enabled).toBe(true)
    vi.unstubAllGlobals()
  })

  it('高级选项成交量约束 + 容量上限 → 提交带 volume/equity run 级覆盖', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 101 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('VOL_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    // 展开高级选项
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('input[data-field="volume_limit_enabled"]').setValue(true)
    await w.find('input[data-field="volume_limit_ratio"]').setValue('0.2')
    await w.find('input[data-field="equity_cap"]').setValue('500000')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.volume_limit_enabled).toBe(true)
    expect(arg.volume_limit_ratio).toBeCloseTo(0.2)
    expect(arg.equity_cap).toBe(500000)
    vi.unstubAllGlobals()
  })

  it('容量上限量级防呆：min 提至 10000 且过小值拦截提交', async () => {
    const alerts: string[] = []
    vi.stubGlobal('alert', (msg: string) => alerts.push(msg))
    ;(runBacktest as any).mockResolvedValue({ record_id: 101 })
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[placeholder*="回测"]').setValue('CAP_GUARD')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    const capInput = w.find('input[data-field="equity_cap"]')
    expect(capInput.attributes('min')).toBe('10000')
    expect(w.text()).toContain('初始资金 × 1%')
    await capInput.setValue('1000')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(alerts.some(m => m.includes('10,000 元'))).toBe(true)
    expect((runBacktest as any).mock.calls.length).toBe(0)
    vi.unstubAllGlobals()
  })

  it('发起回测 → 配置指南按钮打开指南（含复权/IS-OOS 说明）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('[data-field="backtest-guide-toggle"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('发起回测配置指南')
    expect(w.text()).toContain('IS/OOS 采纳门槛')
    expect(w.text()).toContain('复权模式')
  })

  it('提交失败 → alert 错误且弹窗保持打开', async () => {
    ;(runBacktest as any).mockRejectedValue({ response: { data: { message: '组合不存在' } } })
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('X')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(w.text()).toContain('发起回测')  // 弹窗仍开
    vi.unstubAllGlobals()
  })

  it('开始日期晚于结束日期 → 前端拦截，不调 runBacktest', async () => {
    ;(runBacktest as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 打开 Modal
    await w.find('input[placeholder*="回测"]').setValue('RANGE_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-08-31')  // start 晚于 end
    await dateInputs[1].setValue('2026-08-01')
    await w.find('.modal-actions button.btn-primary').trigger('click')  // 确定
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(runBacktest).not.toHaveBeenCalled()  // 前端拦截，不发请求
    vi.unstubAllGlobals()
  })

  it('开始日期等于结束日期 → 前端拦截（与后端严格 start<end 对齐）', async () => {
    ;(runBacktest as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('EQ_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-08-01')
    await dateInputs[1].setValue('2026-08-01')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock).toHaveBeenCalled()
    expect(runBacktest).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('高级选项滑点冲击系数越界 → 前端拦截，不调 runBacktest', async () => {
    ;(runBacktest as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('OVR_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('input[data-field="adaptive_slippage_enabled"]').setValue(true)
    await w.find('input[data-field="slippage_impact_coef"]').setValue('150')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('滑点冲击系数')
    expect(runBacktest).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('发起回测请求包含 evaluation_profile 与 OOS 门字段', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 101, warnings: [], gate: { status: 'rejected', reasons: ['OOS 年化低于门槛'], min_ratio: 0.3 } })
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 打开 Modal
    await w.find('input[placeholder*="回测"]').setValue('PROFILE_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    // 切换评估口径为相对收益
    const profileSel = w.find('select[data-field="evaluation_profile"]')
    await profileSel.setValue('relative')
    // IS/OOS 采纳门槛默认已勾选，比例默认 0.3
    expect((w.find('input[data-field="is_oos_gate_enabled"]').element as HTMLInputElement).checked).toBe(true)
    await flushPromises()
    await w.find('.modal-actions button.btn-primary').trigger('click')  // 确定
    await flushPromises()

    expect(runBacktest).toHaveBeenCalledTimes(1)
    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.evaluation_profile).toBe('relative')
    expect(arg.is_oos_gate_enabled).toBe(true)
    expect(arg.oos_gate_min_ratio).toBe(0.3)
    vi.unstubAllGlobals()
  })
})

describe('Backtest.vue — 详情视图', () => {
  it('点[查看] → 切换详情，调 getBacktestDetail，显示指标卡/曲线/交易表', async () => {
    const w = mount(Backtest)
    await flushPromises()

    const viewBtn = w.findAll('button').find(b => b.text().includes('查看'))!
    await viewBtn.trigger('click')
    await flushPromises()

    expect(getBacktestDetail).toHaveBeenCalledTimes(1)
    expect((getBacktestDetail as any).mock.calls[0][0]).toBe(1)
    // 评估指标卡：核心指标
    expect(w.text()).toContain('总收益')
    expect(w.text()).toContain('最大回撤')
    expect(w.text()).toContain('夏普')
    // 净值曲线 echarts 容器
    expect(w.find('.chart-container').exists()).toBe(true)
    // 交易明细表（trade_type BUY → 显示"买入"）
    expect(w.text()).toContain('000001.SZ')
    expect(w.text()).toContain('买入')
  })

  it('交易明细价格/金额/数量按统一精度渲染', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      trades: [{ id: 9, stock_code: '000001.SZ', trade_type: 'BUY', price: 7.42,
        quantity: 27100, amount: 201082.35, commission: 50.27, stamp_duty: 0,
        bar_time: '2019-09-17T00:00:00', signal_name: '转强', signal_type: 'OPEN' }],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('7.420')
    expect(w.text()).toContain('27,100')
    expect(w.text()).toContain('201,082.35')
    expect(w.text()).toContain('50.27')
  })

  it('交易明细支持关键词过滤与排序', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      trades: [
        { id: 1, stock_code: '000001.SZ', trade_type: 'BUY', price: 10, quantity: 100, amount: 1000, commission: 5, stamp_duty: 0, bar_time: '2026-07-02T09:30:00', signal_name: 'a', signal_type: 'OPEN' },
        { id: 2, stock_code: '600000.SH', trade_type: 'SELL', price: 9, quantity: 200, amount: 900, commission: 5, stamp_duty: 1, bar_time: '2026-07-03T09:30:00', signal_name: 'b', signal_type: 'CLOSE' },
      ],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const kw = w.find('input[type="text"].tb-keyword')
    await kw.setValue('600000')
    await flushPromises()
    const rows = w.findAll('table.trade-table tbody tr')
    expect(rows.length).toBe(1)
    expect(rows[0].text()).toContain('600000.SH')
  })

  it('下跌周明细支持按分类筛选', async () => {
    const ca: any = JSON.parse(JSON.stringify(crisisAlphaCompleted))
    ca.data.quadrant.n_down = 10
    ca.data.down_weeks = [
      { 日期: '2024-01-01', 基准收益: -0.01, 策略收益: 0.001, 超额: 0.011, 分类: '逆势上涨' },
      { 日期: '2024-01-02', 基准收益: -0.02, 策略收益: -0.005, 超额: 0.015, 分类: '逆势上涨' },
      { 日期: '2024-01-03', 基准收益: -0.03, 策略收益: 0.002, 超额: 0.032, 分类: '逆势上涨' },
      { 日期: '2024-01-04', 基准收益: -0.04, 策略收益: -0.01, 超额: 0.03, 分类: '跌得少' },
      { 日期: '2024-01-05', 基准收益: -0.05, 策略收益: 0.0, 超额: 0.05, 分类: '跌得少' },
      { 日期: '2024-01-06', 基准收益: -0.06, 策略收益: -0.02, 超额: 0.04, 分类: '跌得少' },
      { 日期: '2024-01-07', 基准收益: -0.07, 策略收益: -0.03, 超额: 0.04, 分类: '跌得少' },
      { 日期: '2024-01-08', 基准收益: -0.08, 策略收益: -0.04, 超额: 0.04, 分类: '跌得少' },
      { 日期: '2024-01-09', 基准收益: -0.09, 策略收益: -0.08, 超额: 0.01, 分类: '跟着跌' },
      { 日期: '2024-01-10', 基准收益: -0.1, 策略收益: -0.12, 超额: -0.02, 分类: '跌更多' },
    ]
    const w = await mountDetail({ ...mockDetail, crisis_alpha: ca })
    const sel = w.findAll('select').find((s) => s.text().includes('逆势上涨'))!
    await sel.setValue('逆势上涨')
    await flushPromises()
    const rows = w.findAll('table.ca-down-table tbody tr')
    expect(rows.length).toBe(3)
  })

  it('详情页含导出 HTML 报告按钮（指向 /api/backtest/records/{id}/export/html）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const link = w.findAll('a').find(a => a.text().includes('导出 HTML 报告'))
    expect(link?.exists()).toBe(true)
    expect(link?.attributes('href')).toBe('/api/backtest/records/1/export/html')
    expect(link?.attributes('target')).toBe('_blank')
  })

  it('危机Alpha 年度表支持按危机Alpha排序', async () => {
    const ca: any = JSON.parse(JSON.stringify(crisisAlphaCompleted))
    ca.data.annual = [
      { 年份: 2024, 下跌周: 6, 危机Alpha: 0.6, 策略收益: 0.05, 基准收益: -0.08, 完整: false },
      { 年份: 2025, 下跌周: 3, 危机Alpha: 0.2, 策略收益: 0.03, 基准收益: -0.02, 完整: false },
    ]
    const w = await mountDetail({ ...mockDetail, crisis_alpha: ca })
    const table = w.find('table.ca-annual-table')
    expect(table.exists()).toBe(true)
    const firstYearCell = () => table.findAll('tbody tr')[0].findAll('td')[0].text()
    const alphaCell = (i: number) => table.findAll('tbody tr')[i].findAll('td')[2].text()
    expect(firstYearCell()).toContain('2024')
    expect(alphaCell(1)).toContain('20.0%')
    await w.findAll('table.ca-annual-table th').find((t) => t.text().includes('危机Alpha'))!.trigger('click')
    await flushPromises()
    expect(firstYearCell()).toContain('2025')
    expect(alphaCell(0)).toContain('20.0%')
  })

  it('危机Alpha 年度无下跌周显示无样本', async () => {
    const ca: any = JSON.parse(JSON.stringify(crisisAlphaCompleted))
    ca.data.annual = [
      { 年份: 2026, 下跌周: 0, 危机Alpha: null, 策略收益: 0.05, 基准收益: 0.08, 完整: false },
    ]
    const w = await mountDetail({ ...mockDetail, crisis_alpha: ca })
    const row = w.find('table.ca-annual-table tbody tr')
    expect(row.findAll('td')[2].text()).toBe('无样本')
    expect(row.text()).not.toContain('100.0%')
  })

  it('决策事件下钻明细支持关键词过滤', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      decision_summary: [{ gate: 'stop_loss', layer: 'strategy_risk', action: 'trigger',
        param_name: 'stop_loss_ratio', param_value: 0.05, count: 2, stock_count: 2,
        first_bar_time: '2026-07-02T09:30:00', last_bar_time: '2026-07-03T09:30:00',
        requested_qty_sum: 200, final_qty_sum: 200 }],
      decisions: [
        { id: 1, gate: 'stop_loss', param_name: 'stop_loss_ratio', bar_time: '2026-07-02T09:30:00', strategy_id: 1, stock_code: '000001.SZ', param_value: 0.05, actual_value: 0.06, requested_qty: 100, final_qty: 100, message: '止损：成本 7.42 现价 6.99 跌 5.81%' },
        { id: 2, gate: 'stop_loss', param_name: 'stop_loss_ratio', bar_time: '2026-07-03T09:30:00', strategy_id: 1, stock_code: '600000.SH', param_value: 0.05, actual_value: 0.07, requested_qty: 100, final_qty: 100, message: '止损：成本 9.0 现价 8.3 跌 7.2%' },
      ],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    await w.find('tr.decision-row').trigger('click')
    await flushPromises()
    expect(w.findAll('.drill-box table.trade-table tbody tr').length).toBe(2)
    const kw = w.find('.drill-box input.tb-keyword')
    await kw.setValue('600000')
    await flushPromises()
    expect(w.findAll('.drill-box table.trade-table tbody tr').length).toBe(1)
    expect(w.find('.drill-box table.trade-table tbody tr').text()).toContain('600000.SH')
  })

  it('record.warnings 非空 → 详情顶部显示回测告警条及每条告警', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      record: {
        ...mockDetail.record,
        warnings: [
          '策略「s1」(1d) 的开仓信号「最终强交易买」（触发值=2）在回测区间内从未触发，本次回测不会产生该信号的交易。',
        ],
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const banner = w.find('.signal-preflight-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('回测告警')
    expect(banner.text()).toContain('最终强交易买')
    expect(banner.text()).toContain('从未触发')
    expect(banner.findAll('.spb-list li').length).toBe(1)
  })

  it('record.warnings 为空数组 → 不渲染回测告警条', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      record: { ...mockDetail.record, warnings: [] },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    expect(w.find('.signal-preflight-banner').exists()).toBe(false)
  })

  it('详情有[←返回] → 回列表', async () => {
    const w = mount(Backtest)
    await flushPromises()
    const viewBtn = w.findAll('button').find(b => b.text().includes('查看'))!
    await viewBtn.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('总收益')  // 在详情

    const backBtn = w.findAll('button').find(b => b.text().includes('返回'))!
    await backBtn.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('回测A')  // 回到列表
    expect(w.text()).not.toContain('总收益')
  })

  it('详情页收到导航「回测管理」重选事件 → 回列表（等同顶部返回）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('总收益')

    emitNavReselect('/backtest')
    await flushPromises()

    expect(w.text()).toContain('回测A')
    expect(w.text()).not.toContain('总收益')
  })

  it('列表页收到重选事件 → 保持在列表（无副作用、不重复请求详情）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    emitNavReselect('/backtest')
    await flushPromises()

    expect(w.text()).toContain('回测A')
    expect(getBacktestDetail).not.toHaveBeenCalled()
  })

  it('其它路由的重选事件不影响回测详情', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('总收益')

    emitNavReselect('/live')
    await flushPromises()

    expect(w.text()).toContain('总收益')
  })

  it('卸载后重选事件不再作用于已销毁的视图', async () => {
    const w = mount(Backtest)
    await flushPromises()
    w.unmount()
    expect(() => emitNavReselect('/backtest')).not.toThrow()
  })

  it('评估指标百分比显示（total_return 0.05 → 5%）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    const viewBtn = w.findAll('button').find(b => b.text().includes('查看'))!
    await viewBtn.trigger('click')
    await flushPromises()

    // total_return=0.05 → 5.00%
    expect(w.text()).toContain('5.00%')
    // max_drawdown=0.02 → 2.00%
    expect(w.text()).toContain('2.00%')
  })

  it('净值曲线含基准线（snapshots 带 benchmark_value → echarts setOption legend 含"基准"）', async () => {
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    const viewBtn = w.findAll('button').find(b => b.text().includes('查看'))!
    await viewBtn.trigger('click')
    await flushPromises()

    // echarts.init 被调用，返回的实例 setOption 含基准 series
    expect(init).toHaveBeenCalled()
    const chartInstance = (init as any).mock.results[0].value
    expect(chartInstance.setOption).toHaveBeenCalled()
    const option = chartInstance.setOption.mock.calls[0][0]
    expect(option.legend.data).toContain('基准')
    const benchSeries = option.series.find((s: any) => s.name === '基准')
    expect(benchSeries).toBeTruthy()
    // 基准归一化：3000→0%，3060→2%，3030→1%
    expect(benchSeries.data).toHaveLength(3)
  })

  it('风控与拦截统计：渲染聚合闸门行，点行下钻逐笔明细', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      decision_summary: [
        { gate: 'stop_loss', layer: 'strategy_risk', action: 'trigger',
          param_name: 'stop_loss_ratio', param_value: 0.05, count: 2,
          first_bar_time: '2026-07-02T10:00:00', last_bar_time: '2026-07-03T10:00:00',
          stock_count: 1, requested_qty_sum: 1000, final_qty_sum: 1000 },
        { gate: 'insufficient_funds', layer: 'capital_gate', action: 'reject',
          param_name: 'cash', param_value: null, count: 5,
          first_bar_time: '2026-07-02T09:35:00', last_bar_time: '2026-07-03T14:00:00',
          stock_count: 2, requested_qty_sum: 3000, final_qty_sum: 0 },
      ],
      decisions: [
        { id: 101, gate: 'stop_loss', layer: 'strategy_risk', action: 'trigger',
          stock_code: '000001.SZ', strategy_id: 1, bar_time: '2026-07-02T10:00:00',
          param_name: 'stop_loss_ratio', param_value: 0.05, actual_value: 0.052,
          requested_qty: 1000, final_qty: 1000, message: '亏损 5.2% 超止损线 5%' },
        { id: 102, gate: 'insufficient_funds', layer: 'capital_gate', action: 'reject',
          stock_code: '600000.SH', strategy_id: 2, bar_time: '2026-07-02T09:35:00',
          param_name: 'cash', param_value: null, actual_value: null,
          requested_qty: 1000, final_qty: 0, message: '开仓资金不足1手' },
      ],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    // 面板标题 + 两个闸门中文名
    expect(w.text()).toContain('风控与拦截统计')
    expect(w.text()).toContain('止损')
    expect(w.text()).toContain('资金不足拒单')
    // 比率阈值转百分比
    expect(w.text()).toContain('5.00%')

    // 点「资金不足拒单」行下钻：该闸门逐笔（600000.SH）出现，止损笔（000001.SZ）不在下钻区
    const rows = w.findAll('tr.decision-row')
    const fundsRow = rows.find(r => r.text().includes('资金不足拒单'))!
    await fundsRow.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('开仓资金不足1手')
    expect(w.text()).toContain('600000.SH')
  })
})

// --- 收益分布区块测试 ---
describe('Backtest.vue — 收益分布区块', () => {
  const mockDetailWithReturns = {
    ...mockDetail,
    returns_buckets: {
      monthly_matrix: {
        years: [2026],
        months: ['1月','2月','3月','4月','5月','6月','7月','8月','9月','10月','11月','12月'],
        matrix: [[null, null, null, null, null, null, null, 0.5, -0.2, 1.0, 0.3, 0.8]],
        text: [['','','','','','','','+0.50%','-0.20%','+1.00%','+0.30%','+0.80%']],
      },
      yearly: [{
        year: 2026,
        daily_returns: [0.01, -0.005, 0.003, 0.02, -0.01],
        monthly_returns: [0.01, -0.005],
        annual_return: 0.02,
      }],
    },
  }
  const mockDetailNoReturns = { ...mockDetail, returns_buckets: null }

  it('有 returns_buckets 时渲染收益分布标题', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailWithReturns)
    const w = mount(Backtest)
    await flushPromises()
    // 点击查看进入详情
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('收益分布')
  })

  it('returns_buckets 为 null 时不渲染收益分布区块', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailNoReturns)
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('收益分布')
  })
})

// --- 收益分布图表 A 股红涨绿跌配色 ---
describe('Backtest.vue — 收益分布 A 股红涨绿跌配色', () => {
  const mockDetailCN = {
    ...mockDetail,
    returns_buckets: {
      monthly_matrix: {
        years: [2026],
        months: ['1月','2月','3月','4月','5月','6月','7月','8月','9月','10月','11月','12月'],
        // 含正收益（0.5/1.0/0.8）与负收益（-0.2）→ 正应红、负应绿
        matrix: [[null, null, null, null, null, null, null, 0.5, -0.2, 1.0, 0.3, 0.8]],
        text: [['','','','','','','','+0.50%','-0.20%','+1.00%','+0.30%','+0.80%']],
      },
      yearly: [
        { year: 2025, daily_returns: [0.01, -0.01, 0.02, -0.02, 0.03], monthly_returns: [0.02, -0.01, 0.015, -0.03, 0.01], annual_return: -0.05 },
        { year: 2026, daily_returns: [0.01, -0.005, 0.003, 0.02, -0.01], monthly_returns: [0.01, -0.005, 0.02, -0.01, 0.004], annual_return: 0.02 },
      ],
    },
  }

  it('月度热力图 visualMap 正收益红、负收益绿（inRange 终点=红）', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailCN)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const heat = options.find((o: any) => o.series?.[0]?.type === 'heatmap')
    expect(heat).toBeTruthy()
    expect(heat.series[0].emphasis.itemStyle.shadowColor).toBe(CSS_VARS['--overlay'])
    const colors = heat.visualMap?.inRange?.color
    expect(colors).toHaveLength(3)
    // A 股惯例：涨（正值）红、跌（负值）绿 → 渐变序列负端绿、正端红
    expect(colors[0]).toBe(CSS_VARS['--green'])  // 负收益端（min）→ 绿
    expect(colors[2]).toBe(CSS_VARS['--red'])  // 正收益端（max）→ 红
  })

  it('年收益柱状图正收益红、负收益绿', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailCN)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const barOpt = options.find((o: any) => o.series?.[0]?.type === 'bar')
    expect(barOpt).toBeTruthy()
    const data = barOpt.series[0].data
    expect(data).toHaveLength(2)
    const byName = Object.fromEntries(data.map((d: any) => [d.name, d.itemStyle.color]))
    expect(byName['2025']).toBe(CSS_VARS['--green'])  // 年收益 -5% → 绿
    expect(byName['2026']).toBe(CSS_VARS['--red'])  // 年收益 +2% → 红
  })
})

// --- 图表数值精度测试（回撤曲线 / 日收益箱线 / 月收益箱线 → 4 位小数）---
describe('Backtest.vue — 图表数值精度', () => {
  // 构造含多位小数的 daily/monthly 收益，验证 ×100 后仍被 round 到 4 位
  const mockDetailPrecision = {
    ...mockDetail,
    returns_buckets: {
      monthly_matrix: {
        years: [2026],
        months: ['1月','2月','3月','4月','5月','6月','7月','8月','9月','10月','11月','12月'],
        matrix: [[null, null, null, null, null, null, null, 0.5, -0.2, 1.0, 0.3, 0.8]],
        text: [['','','','','','','','+0.50%','-0.20%','+1.00%','+0.30%','+0.80%']],
      },
      yearly: [{
        year: 2026,
        // 含 5~7 位小数 → ×100 后仍有 5 位以上，断言 boxData 值已是 4 位
        daily_returns: [0.001234567, -0.005432, 0.0033333, 0.02, -0.01],
        monthly_returns: [0.001234567, -0.005432, 0.02, -0.01, 0.004],
        annual_return: 0.02,
      }],
    },
  }
  // 回撤由 mockDetail.snapshots 算：peak=101000 时 99000 → -(2000/101000)*100 ≈ -1.980198...
  // 断言每个回撤/箱线值 round 到 4 位（值 === Number(v.toFixed(4))）
  const assert4Decimals = (values: number[]) => {
    for (const v of values) {
      expect(Number(v.toFixed(4))).toBe(v)
    }
  }

  it('回撤曲线数据 round 到 4 位小数', async () => {
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const dd = options.find((o: any) => o.yAxis?.name === '回撤(%)')
    expect(dd).toBeTruthy()
    const data = dd.series.find((s: any) => s.name === '回撤').data
    assert4Decimals(data)
    // tooltip formatter 也输出 4 位百分比（含 toFixed(4)）
    expect(String(dd.tooltip.formatter)).toContain('toFixed(4)')
  })

  it('年度日收益箱线图五数摘要 round 到 4 位小数', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailPrecision)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const box = options.find((o: any) => o.yAxis?.name === '日收益率(%)')
    expect(box).toBeTruthy()
    const boxData = box.series[0].data
    expect(Array.isArray(boxData)).toBe(true)
    expect(boxData.length).toBe(1)  // 一个年份
    for (const five of boxData) {
      assert4Decimals(five)
    }
  })

  it('各年月收益箱线图五数摘要 round 到 4 位小数', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailPrecision)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const box = options.find((o: any) => o.yAxis?.name === '月收益率(%)')
    expect(box).toBeTruthy()
    const boxData = box.series[0].data
    expect(Array.isArray(boxData)).toBe(true)
    expect(boxData.length).toBe(1)
    for (const five of boxData) {
      assert4Decimals(five)
    }
  })
})

// --- 箱线图展示增强：零轴 / 均值◆ / 中位常驻标注 / 图下统计表 ---
describe('Backtest.vue — 箱线图展示增强', () => {
  // 2026 日收益 [1, -0.5, 0.3, 2, -1]（pp）：min -1 / Q1 -0.5 / 中位 0.3 / Q3 1 / max 2
  // mean = 1.8/5 = 0.36；正值占比 3/5 = 60%
  const mockDetailBox = {
    ...mockDetail,
    returns_buckets: {
      monthly_matrix: {
        years: [2025, 2026],
        months: ['1月','2月','3月','4月','5月','6月','7月','8月','9月','10月','11月','12月'],
        matrix: [
          [0.5, -0.2, 1.0, 0.3, 0.8, null, null, null, null, null, null, null],
          [null, null, null, null, null, null, null, 0.5, -0.2, 1.0, 0.3, 0.8],
        ],
        text: [
          ['+0.50%','-0.20%','+1.00%','+0.30%','+0.80%','','','','','','',''],
          ['','','','','','','','+0.50%','-0.20%','+1.00%','+0.30%','+0.80%'],
        ],
      },
      yearly: [
        // 2025 日收益仅 3 个点（<5 无法构成箱体）→ 整年剔除，验证不错位
        { year: 2025, daily_returns: [0.01, 0.02, -0.01], monthly_returns: [0.005, -0.002, 0.01, 0.003, 0.008], annual_return: 0.02 },
        { year: 2026, daily_returns: [0.01, -0.005, 0.003, 0.02, -0.01], monthly_returns: [0.005, -0.002, 0.01, 0.003, 0.008], annual_return: 0.02 },
      ],
    },
  }

  async function mountBoxDetail() {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetailBox)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    return { w, options }
  }

  it('日收益箱线含零轴虚线 markLine', async () => {
    const { options } = await mountBoxDetail()
    const box = options.find((o: any) => o.yAxis?.name === '日收益率(%)')
    expect(box).toBeTruthy()
    const ml = box.series[0].markLine
    expect(ml).toBeTruthy()
    expect(ml.data[0].yAxis).toBe(0)
    expect(ml.lineStyle.type).toBe('dashed')
  })

  it('均值◆ scatter 常驻系列，数值为年均值（pp）', async () => {
    const { options } = await mountBoxDetail()
    const box = options.find((o: any) => o.yAxis?.name === '日收益率(%)')
    const mean = box.series.find((s: any) => s.name === '均值')
    expect(mean).toBeTruthy()
    expect(mean.type).toBe('scatter')
    expect(mean.symbol).toBe('diamond')
    // 2025 被剔除后仅剩 2026：data = [['2026', 0.36]]
    expect(mean.data).toEqual([['2026', 0.36]])
    // 图例含「均值」便于识别 ◆
    expect(box.legend.data).toContain('均值')
  })

  it('中位数常驻标注：透明散点承载 label，无需 hover', async () => {
    const { options } = await mountBoxDetail()
    const box = options.find((o: any) => o.yAxis?.name === '日收益率(%)')
    const med = box.series.find((s: any) => s.name === '中位数标注')
    expect(med).toBeTruthy()
    expect(med.symbol).toBe('none')
    expect(med.label.show).toBe(true)
    expect(med.data).toEqual([['2026', 0.3]])
  })

  it('tooltip 富文案：含均值/五数/样本数/正值占比', async () => {
    const { options } = await mountBoxDetail()
    const box = options.find((o: any) => o.yAxis?.name === '日收益率(%)')
    const tip = box.tooltip.formatter({ dataIndex: 0, seriesName: '箱体' })
    expect(tip).toContain('2026年')
    expect(tip).toContain('中位: +0.30%')
    expect(tip).toContain('均值: +0.36%')
    expect(tip).toContain('Q1: -0.50%')
    expect(tip).toContain('Q3: +1.00%')
    expect(tip).toContain('最小: -1.00%')
    expect(tip).toContain('最大: +2.00%')
    expect(tip).toContain('样本 5 个')
    expect(tip).toContain('正值占比 60.0%')
  })

  it('样本<5 的年份剔除后箱体与年份轴不错位', async () => {
    const { options } = await mountBoxDetail()
    const box = options.find((o: any) => o.yAxis?.name === '日收益率(%)')
    expect(box.xAxis.data).toEqual(['2026'])
    expect(box.series[0].data).toEqual([[-1, -0.5, 0.3, 1, 2]])
  })

  it('图下常驻统计表：五数+均值+样本数+正值占比免 hover 可见', async () => {
    const { w } = await mountBoxDetail()
    const tables = w.findAll('.box-stat-table')
    expect(tables.length).toBe(2)  // 日收益表 + 月收益表
    const daily = tables[0]
    const text = daily.text()
    expect(text).toContain('样本数')
    expect(text).toContain('中位数')
    expect(text).toContain('正值占比')
    // 2025 日收益 <5 样本被剔除 → 日收益表仅 2026 一行
    const rows = daily.findAll('tbody tr')
    expect(rows.length).toBe(1)
    expect(text).toContain('+0.36%')  // 均值
    expect(text).toContain('+0.30%')  // 中位数
    expect(text).toContain('-0.50%')  // Q1
    expect(text).toContain('+1.00%')  // Q3
    expect(text).toContain('-1.00%')  // 最小
    expect(text).toContain('+2.00%')  // 最大
    expect(text).toContain('60.0%')   // 正值占比
    // 月收益表两年均有 5 个样本 → 两行
    expect(tables[1].findAll('tbody tr').length).toBe(2)
  })

  it('日收益/月收益箱线图标题附读法提示', async () => {
    const { w } = await mountBoxDetail()
    const text = w.text()
    expect(text).toContain('箱体=中间50%交易日')
    expect(text).toContain('◆=均值')
  })
})

// --- 回测报告 — 策略对比/摘要卡红涨绿跌 ---
describe('Backtest.vue — 策略对比/摘要卡红涨绿跌', () => {
  it('P3 夏普口径 tooltip：夏普比率行 title 标注日频/√252/无风险利率 2%/CAGR', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      strategy_evaluations: [
        { strategy_id: 1, strategy_name: 'S1', total_return: 0.05, annual_return: 0.08 },
      ],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    // 组合整体卡的夏普比率行带口径 title（strategy_evaluations 无 sharpe 字段时策略卡该行值显 —，title 同样存在）
    const sharpeRow = w.findAll('.portfolio-card .metric-row')
      .find(r => r.find('.metric-label').text() === '夏普比率')!
    expect(sharpeRow.attributes('title')).toContain('无风险利率 2%')
    expect(sharpeRow.attributes('title')).toContain('√252')
    expect(sharpeRow.attributes('title')).toContain('CAGR')
  })

  it('策略对比收益指标正红负绿（valueClass 反转）', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      strategy_evaluations: [
        { strategy_id: 1, strategy_name: '正收益策略', total_return: 0.05, annual_return: 0.08 },
        { strategy_id: 2, strategy_name: '负收益策略', total_return: -0.03, annual_return: -0.05 },
      ],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('策略绩效评估')
    expect(w.text()).toContain('正收益策略')
    expect(w.text()).toContain('负收益策略')

    // 组合整体卡（.portfolio-card）总收益行：总收益 5.00%（正）→ valueClass → text-red
    // 注意：不能全量 findAll('.metric-row') 后 find('5.00%')——DOM 顺序上 .strategy-card 在前，
    // 首个命中会是正收益策略卡的总收益行；且 includes('5.00%') 也会误匹配 '-5.00%'。
    // 故限定在 .portfolio-card 内按标签定位总收益行，并对值做精确断言。
    const portfolioRows = w.findAll('.portfolio-card .metric-row')
    const posRow = portfolioRows.find(r => r.find('.metric-label').text() === '总收益')!
    expect(posRow.find('span:last-child').text()).toBe('5.00%')
    expect(posRow.find('span:last-child').classes()).toContain('text-red')
    // 负收益策略卡：总收益 -3.00%（负）→ 精确匹配该值且值为 text-green
    const negCard = w.findAll('.strategy-card').find(c => c.text().includes('-3.00%'))!
    const negSpan = negCard.findAll('span').find(s => s.text() === '-3.00%')!
    expect(negSpan.classes()).toContain('text-green')
  })

  it('新增评估指标：四分组标题与值渲染，null 值显 —', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      evaluations: {
        ...mockDetail.evaluations,
        beta: 0.85, jensen_alpha: 0.062, excess_annual_return: 0.041,
        tracking_error: 0.073, information_ratio: 0.56,
        up_capture_ratio: 0.92, down_capture_ratio: 0.71,
        excess_max_drawdown: -0.032,
        annual_turnover: 3.25, total_cost_ratio: 0.002,
        avg_position_utilization: 0.64, empty_days_ratio: 0.1,
        max_single_weight: null, hhi: null,
        max_consecutive_loss_days: 4, worst_daily_return: -0.025,
        worst_weekly_return: -0.041, return_skewness: -0.3, return_kurtosis: 1.2,
      },
      strategy_evaluations: [
        { strategy_id: 1, strategy_name: '唯一策略', total_return: 0.05 },
      ],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    // 四个分组标题渲染
    for (const g of ['基准相对', '磨损与仓位', '持仓结构', '路径质量']) {
      expect(w.find('.portfolio-card').text()).toContain(g)
    }

    const rows = w.findAll('.portfolio-card .metric-row')
    const rowValue = (label: string) =>
      rows.find(r => r.find('.metric-label').text() === label)!.find('span:last-child').text()
    // 基准相对
    expect(rowValue('Beta')).toBe('0.85')
    expect(rowValue('Jensen Alpha')).toBe('+6.20%')
    expect(rowValue('年化超额收益')).toBe('+4.10%')
    expect(rowValue('跟踪误差')).toBe('7.30%')
    expect(rowValue('信息比率')).toBe('0.56')
    expect(rowValue('上行捕获率')).toBe('92.0%')
    expect(rowValue('下行捕获率')).toBe('71.0%')
    expect(rowValue('单位敞口上行效率')).toBe('1.08×')   // 0.92 / 0.85
    expect(rowValue('超额最大回撤')).toBe('-3.20%')
    // 磨损与仓位
    expect(rowValue('年化换手率（双边）')).toBe('3.25×/年')
    expect(rowValue('交易成本/日均总资产')).toBe('0.2%')
    expect(rowValue('平均仓位利用率')).toBe('64.0%')
    expect(rowValue('空仓日占比')).toBe('10.0%')
    // 结构：无持仓明细（positions_json 老记录）→ null 显 —
    expect(rowValue('最大单票权重')).toBe('—')
    expect(rowValue('HHI 集中度')).toBe('—')
    // 路径
    expect(rowValue('最长连亏天数')).toBe('4')
    expect(rowValue('最差日收益')).toBe('-2.50%')
    expect(rowValue('最差周收益')).toBe('-4.10%')
    expect(rowValue('收益偏度')).toBe('-0.30')
    expect(rowValue('收益峰度')).toBe('1.20')

    // 分组标题不是普通指标行（不占 metric-row）
    expect(w.findAll('.portfolio-card .metric-group').length).toBe(4)
  })

  it('摘要卡结构：positive（总收益/年化收益）+ danger（最大回撤）存在且各自取值', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const positive = w.find('.summary-card.positive')
    expect(positive.exists()).toBe(true)
    expect(positive.text()).toContain('总收益')
    const danger = w.find('.summary-card.danger')
    expect(danger.exists()).toBe(true)
    expect(danger.text()).toContain('最大回撤')
    // 注意：SFC scoped 样式在 vitest(happy-dom) 不注入，边框色无法经 getComputedStyle 断言；
    // 颜色改动（positive→var(--red)、danger 保持 var(--red)）由实现步骤的显式 CSS 修改 + 最终构建验证保证。
  })
})

// --- 回测报告 — 回撤曲线 A股红涨绿跌 ---
describe('Backtest.vue — 回撤曲线红涨绿跌', () => {
  it('回撤曲线（跌幅）为绿色', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetail)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const dd = options.find((o: any) => o.yAxis?.name === '回撤(%)')
    expect(dd).toBeTruthy()
    const series = dd.series.find((s: any) => s.name === '回撤')
    expect(series).toBeTruthy()
    expect(series.itemStyle.color).toBe(CSS_VARS['--green'])
  })
})

// --- 回测报告 — 净值曲线超额收益 ---
describe('Backtest.vue — 净值曲线超额收益（相对基准）', () => {
  it('有基准数据时净值曲线含超额收益线（组合%−基准%）', async () => {
    ;(getBacktestDetail as any).mockResolvedValue(mockDetail)
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const option = (init as any).mock.results[0].value.setOption.mock.calls[0][0]
    expect(option.legend.data).toContain('超额收益（相对基准）')
    const excess = option.series.find((s: any) => s.name === '超额收益（相对基准）')
    expect(excess).toBeTruthy()
    expect(excess.type).toBe('line')
    expect(excess.smooth).toBe(true)
    expect(excess.symbol).toBe('none')
    expect(excess.lineStyle).toEqual({ width: 1.5, color: CSS_VARS['--gold'] })
    expect(excess.itemStyle.color).toBe(CSS_VARS['--gold'])
    // 手算：组合收益% [0,1,-1] − 基准% [0,2,1] = [0,-1,-2]
    expect(excess.data).toEqual([0, -1, -2])
  })

  it('无基准数据（benchmark_value 全 null）时不画超额收益线', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      snapshots: mockDetail.snapshots.map((s: any) => ({ ...s, benchmark_value: null })),
    })
    const { init } = await import('echarts')
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const option = (init as any).mock.results[0].value.setOption.mock.calls[0][0]
    expect(option.legend.data).not.toContain('超额收益（相对基准）')
    expect(option.series.find((s: any) => s.name === '超额收益（相对基准）')).toBeUndefined()
  })
})

const crisisAlphaCompleted = {
  status: 'completed',
  error: null,
  skipped_benchmarks: ['中证全指', '科创50'],
  computed_at: '2026-09-25T10:00:00',
  benchmark_code: '000300.SH',
  benchmark_name: '沪深300',
  data: {
    strategy_name: '稳健组合',
    benchmark_code: '000300.SH',
    benchmark_name: '沪深300',
    alpha_rating: '优秀',
    n_weeks: 12,
    quadrant: {
      n_crisis: 6, n_down: 6, n_total: 12,
      hit_rate: 0.5, up_rate: 0.5, alpha_ratio: 0.6667, follow_ratio: 0.3333, odds: 1.2,
      counts: { 逆势上涨: 3, 跌得少: 1, 跟着跌: 1, 跌更多: 1 },
      avg_ret: { 逆势上涨: 0.02, 跌得少: -0.03, 跟着跌: -0.08, 跌更多: -0.15 },
      down_avg_s: -0.0283, down_avg_b: -0.07, win_avg: 0.02, loss_avg: 0.08,
    },
    conditions: [
      { threshold: -0.03, n: 4, b_avg: -0.06, s_avg: -0.01, up_rate: 0.5 },
      { threshold: -0.05, n: 2, b_avg: -0.09, s_avg: 0.0, up_rate: 0.5 },
    ],
    extreme_top: [
      { 日期: '2024-02-02', 基准: -0.12, 策略: 0.01, 超额: 0.13, 分类: '逆势上涨' },
      { 日期: '2024-02-09', 基准: -0.1, 策略: -0.02, 超额: 0.08, 分类: '跌得少' },
      { 日期: '2024-01-26', 基准: -0.1, 策略: -0.08, 超额: 0.02, 分类: '跌得少' },
    ],
    deep_dd_events: [
      { start: '2024-01-12', end: '2024-02-02', benchmark_ret: -0.12, strategy_ret: 0.01, excess: 0.13, hedged: true, verdict: '逆势对冲', max_dd: -0.14, days: 21 },
      { start: '2024-02-16', end: '2024-02-23', benchmark_ret: -0.08, strategy_ret: -0.09, excess: -0.01, hedged: false, verdict: '同步下跌', max_dd: -0.09, days: 7 },
    ],
    rolling_corr: [
      { date: '2024-01-05', value: 0.4 },
      { date: '2024-01-12', value: 0.3 },
      { date: '2024-01-19', value: 0.2 },
    ],
    expanding_corr: [
      { date: '2023-12-29', value: 0.6 },
      { date: '2024-01-05', value: 0.4 },
    ],
    monthly: {
      states: {
        大涨: { n: 1, s_avg: 0.03, b_avg: 0.06, win_rate: 1 },
        小涨: { n: 2, s_avg: 0.01, b_avg: 0.02, win_rate: 0.5 },
        小跌: { n: 3, s_avg: -0.01, b_avg: -0.02, win_rate: 0.3333 },
        大跌: { n: 1, s_avg: 0.005, b_avg: -0.07, win_rate: 1 },
      },
      hedge_ratio: 0.5,
      n_down_month: 4,
      big_down: [{ 日期: '2024-02-29', 基准: -0.07, 策略: 0.005 }],
    },
    annual: [
      { 年份: 2024, 下跌周: 6, 危机Alpha: 0.6667, 策略收益: 0.05, 基准收益: -0.08, 完整: false },
    ],
    cost: { drag: 0.25, sync_up: 0.75, elasticity: 0.4, tail_corr: -0.2, q1_corr: -0.15, n_up: 4 },
    performance: {
      s: { cum: 0.05, ann: 0.06, vol: 0.12, mdd: -0.05 },
      b: { cum: -0.08, ann: -0.09, vol: 0.2, mdd: -0.15 },
      corr: 0.25,
      start: '2024-01-01',
      end: '2024-03-29',
    },
    score: {
      total_score: 72.3,
      rating: '优秀',
      dimensions: [
        { 维度: '危机Alpha占比', 类型: '核心', 权重: 0.2, 得分: 92.0, 评级: '卓越', 贡献: 15.7 },
        { 维度: '深跌周抗跌性', 类型: '核心', 权重: 0.15, 得分: 65.0, 评级: '尚可', 贡献: 9.8 },
        { 维度: '下尾负相关', 类型: '对冲', 权重: 0.12, 得分: 85.0, 评级: '优秀', 贡献: 10.2 },
      ],
    },
    weekly_detail: [
      { 日期: '2024-01-05', 基准收益: -0.1, 策略收益: 0.02, 超额: 0.12, 分类: '逆势上涨' },
      { 日期: '2024-01-12', 基准收益: -0.1, 策略收益: -0.02, 超额: 0.08, 分类: '跌得少' },
      { 日期: '2024-01-19', 基准收益: -0.1, 策略收益: -0.06, 超额: 0.04, 分类: '跌得少' },
      { 日期: '2024-01-26', 基准收益: -0.1, 策略收益: -0.12, 超额: -0.02, 分类: '跌更多' },
      { 日期: '2024-02-02', 基准收益: 0.05, 策略收益: 0.03, 超额: -0.02, 分类: '跟着跌' },
      { 日期: '2024-02-09', 基准收益: 0.05, 策略收益: -0.01, 超额: -0.06, 分类: '跟着跌' },
    ],
    down_weeks: [
      { 日期: '2024-01-26', 基准收益: -0.1, 策略收益: -0.12, 超额: -0.02, 分类: '跌更多' },
      { 日期: '2024-01-19', 基准收益: -0.1, 策略收益: -0.06, 超额: 0.04, 分类: '跌得少' },
      { 日期: '2024-01-12', 基准收益: -0.1, 策略收益: -0.02, 超额: 0.08, 分类: '跌得少' },
      { 日期: '2024-01-05', 基准收益: -0.1, 策略收益: 0.02, 超额: 0.12, 分类: '逆势上涨' },
    ],
    nav: {
      dates: ['2024-01-01', '2024-02-01', '2024-03-29'],
      strategy: [1, 1.03, 1.05],
      benchmark: [1, 0.95, 0.92],
      shade_spans: [['2024-01-12', '2024-02-02']],
    },
    multi_bench: [
      { key: 'main', name: '沪深300', code: '000300.SH', alpha_ratio: 0.6667, n_down: 6, up_rate: 0.5, is_main: true },
      { key: 'csi500', name: '中证500', code: '000905.SH', alpha_ratio: 0.6, n_down: 6, up_rate: 0.45, is_main: false },
    ],
  },
}

const marketRegimeCompleted = {
  status: 'completed',
  error: null,
  computed_at: '2026-09-27T12:00:00',
  benchmark_code: '000300.SH',
  benchmark_name: '沪深300',
  data: {
    meta: {
      strategy_name: '回测A组合',
      benchmark_name: '沪深300',
      n_weeks_labeled: 50,
      n_weeks_total: 56,
      state_week_counts: { bull: 20, bear: 18, rebound: 4, range: 8 },
    },
    regime_table: {
      bull: { label: 'bull', label_cn: '趋势上涨', weeks: 20, ratio: 0.4, strategy_return: 0.25, benchmark_return: 0.2, excess_return: 0.05, win_rate: 0.7, max_drawdown: 0.08, turnover: 12.5, cost_ratio: 0.02 },
      bear: { label: 'bear', label_cn: '趋势下跌', weeks: 18, ratio: 0.36, strategy_return: -0.1, benchmark_return: -0.2, excess_return: 0.1, win_rate: 0.6, max_drawdown: 0.12, turnover: 15.0, cost_ratio: 0.03 },
      range: { label: 'range', label_cn: '震荡', weeks: 8, ratio: 0.16, strategy_return: -0.01, benchmark_return: 0.01, excess_return: -0.02, win_rate: 0.45, max_drawdown: 0.05, turnover: 8.0, cost_ratio: 0.04 },
      rebound: { label: 'rebound', label_cn: '反弹', weeks: 4, ratio: 0.08, strategy_return: 0.12, benchmark_return: 0.1, excess_return: 0.02, win_rate: 0.75, max_drawdown: 0.02, turnover: 10.0, cost_ratio: 0.02 },
    },
    opportunity: {
      n_bull_weeks: 20,
      up_capture: 0.85,
      miss_ratio: 0.1,
      big_up_tests: [
        { threshold: 0.03, n: 6, avg_strategy: 0.04, avg_benchmark: 0.045, win_rate: 0.8 },
        { threshold: 0.05, n: 2, avg_strategy: 0.05, avg_benchmark: 0.06, win_rate: 0.5 },
      ],
      cats: {
        同步涨: { count: 12, avg_strategy: 0.03 },
        涨得少: { count: 4, avg_strategy: 0.01 },
        踏空: { count: 2, avg_strategy: 0 },
        逆势跌: { count: 2, avg_strategy: -0.01 },
      },
    },
    rebound: {
      n_segments: 1,
      avg_elasticity: 1.2,
      segments: [
        {
          start_date: '2024-01-12', end_date: '2024-02-02', trough_date: '2024-01-19', weeks: 3,
          benchmark_rebound_pct: 0.08, strategy_rebound_pct: 0.096, elasticity: 1.2,
          benchmark_recover_days: null, benchmark_recovered: false,
          strategy_recover_days: null, strategy_recovered: false,
        },
      ],
    },
    neutral: {
      n_range_weeks: 8,
      range_ratio: 0.16,
      cumulative_return: -0.01,
      annualized_return: -0.12,
      win_rate: 0.45,
      n_range_days: 40,
      monthly_trades: 2.5,
      annual_turnover: 8.0,
      cost_gross_ratio: 0.35,
      whipsaw_count: 6,
      whipsaw_days: 120,
      avg_trade_pnl: { trend: 1000, trend_count: 10, range: -14.29, range_count: 7 },
    },
    style: {
      available_codes: ['000300.SH', '000905.SH', '000852.SH', '399006.SZ', '000985.CSI'],
      skipped: ['科创50'],
      weeks: [
        { date: '2024-02-02', label: '科技成长', leader_code: '399006.SZ', leader_return: 0.04 },
        { date: '2024-02-09', label: '中小盘', leader_code: '000905.SH', leader_return: 0.03 },
      ],
      matrix: {
        大盘价值: { label: '大盘价值', weeks: 5, ratio: 0.1, strategy_return: 0.08, leader_return: 0.06, excess_return: 0.02, win_rate: 0.7, max_drawdown: -0.05 },
        中小盘: { label: '中小盘', weeks: 10, ratio: 0.2, strategy_return: 0.15, leader_return: 0.12, excess_return: 0.03, win_rate: 0.65, max_drawdown: -0.07 },
        科技成长: { label: '科技成长', weeks: 20, ratio: 0.4, strategy_return: 0.3, leader_return: 0.25, excess_return: 0.05, win_rate: 0.75, max_drawdown: -0.1 },
        普涨: { label: '普涨', weeks: 8, ratio: 0.16, strategy_return: 0.05, leader_return: 0.04, excess_return: 0.01, win_rate: 0.6, max_drawdown: -0.03 },
        普跌: { label: '普跌', weeks: 5, ratio: 0.1, strategy_return: -0.02, leader_return: -0.05, excess_return: 0.03, win_rate: 0.5, max_drawdown: -0.08 },
        无主线: { label: '无主线', weeks: 2, ratio: 0.04, strategy_return: 0.01, leader_return: 0.005, excess_return: 0.005, win_rate: 0.5, max_drawdown: -0.02 },
      },
    },
    dispersion: {
      available_codes: ['000300.SH', '000905.SH', '000852.SH', '399006.SZ', '000985.CSI'],
      skipped: ['科创50'],
      series: [
        { date: '2024-01-05', dispersion: 0.02 },
        { date: '2024-01-12', dispersion: 0.015 },
        { date: '2024-01-19', dispersion: 0.025 },
      ],
      buckets: {
        low: { count: 1, mean_excess: 0.005, win_rate: 0.6, threshold: 0.018 },
        mid: { count: 1, mean_excess: 0.01, win_rate: 0.7, threshold: 0.022 },
        high: { count: 1, mean_excess: 0.02, win_rate: 0.8, threshold: null },
      },
    },
    exposure: {
      available_codes: ['000300.SH', '000905.SH', '000852.SH', '399006.SZ', '000985.CSI'],
      available_names: ['沪深300', '中证500', '中证1000', '创业板指', '中证全指'],
      skipped: ['科创50'],
      dates: ['2024-01-05', '2024-01-12', '2024-01-19'],
      corr: {
        '000300.SH': [0.3, 0.35, 0.4],
        '000905.SH': [0.5, 0.55, 0.6],
        '000852.SH': [0.4, 0.42, 0.45],
        '399006.SZ': [0.8, 0.82, 0.85],
        '000985.CSI': [0.6, 0.62, 0.65],
      },
      beta: {
        '000300.SH': [0.3, 0.32, 0.35],
        '000905.SH': [0.5, 0.52, 0.55],
        '000852.SH': [0.4, 0.42, 0.45],
        '399006.SZ': [1.1, 1.12, 1.15],
        '000985.CSI': [0.6, 0.62, 0.65],
      },
      window: 52,
    },
    // 增强A：巨潮四象限纯风格暴露
    quadrant_exposure: {
      available_codes: ['399372.SZ', '399373.SZ', '399374.SZ', '399375.SZ', '399376.SZ'],
      available_names: ['大盘成长', '大盘价值', '中盘成长', '中盘价值', '小盘成长'],
      skipped: ['小盘价值'],
      dates: ['2024-01-05', '2024-01-12', '2024-01-19'],
      corr: {
        '399372.SZ': [0.7, 0.72, 0.75],
        '399373.SZ': [0.2, 0.22, 0.25],
        '399374.SZ': [0.6, 0.62, 0.65],
        '399375.SZ': [0.1, 0.12, 0.15],
        '399376.SZ': [0.5, 0.52, 0.55],
      },
      beta: {
        '399372.SZ': [0.9, 0.92, 0.95],
        '399373.SZ': [0.2, 0.22, 0.25],
        '399374.SZ': [0.7, 0.72, 0.75],
        '399375.SZ': [0.1, 0.12, 0.15],
        '399376.SZ': [0.6, 0.62, 0.65],
      },
      window: 52,
    },
    industry_attribution: {
      status: 'ok',
      taxonomy: '通达信二级行业(881)',
      n_days: 60,
      unmapped_codes: [],
      exposure: {
        dates: ['2024-01-05', '2024-01-12'],
        series: [
          { code: '881001.SH', name: '半导体', avg_weight: 0.6, weights: [0.6, 0.6] },
          { code: '881002.SH', name: '煤炭开采', avg_weight: 0.3, weights: [0.3, 0.3] },
        ],
        cash: [0.1, 0.1],
      },
      hit_rate: {
        weekly: {
          top_n: 3, periods: 12, periods_holding: 10, hits: 7, hit_rate: 0.7,
          details: [{ period: '2024-01-05', held: ['半导体'], leaders: ['半导体', '煤炭开采', '证券'], hit: true }],
        },
        monthly: {
          top_n: 3, periods: 3, periods_holding: 3, hits: 2, hit_rate: 0.667,
          details: [],
        },
      },
      contribution: {
        available: true,
        rows: [
          { code: '881001.SH', name: '半导体', avg_weight: 0.6, index_return: 0.2, contribution: 0.12 },
          { code: '881002.SH', name: '煤炭开采', avg_weight: 0.3, index_return: 0.05, contribution: 0.015 },
        ],
        total_contribution: 0.135,
      },
    },
    robustness: {
      status: 'ok',
      n_days: 600,
      start_date: '2024-01-02',
      end_date: '2026-06-30',
      half_year_matrix: [
        { period: '2024H1', start_date: '2024-01-02', end_date: '2024-06-28',
          strategy_return: 0.08, benchmark_return: 0.05, excess_return: 0.03,
          max_drawdown: 0.04, sharpe: 1.2 },
        { period: '2024H2', start_date: '2024-07-01', end_date: '2024-12-31',
          strategy_return: -0.02, benchmark_return: -0.04, excess_return: 0.02,
          max_drawdown: 0.09, sharpe: -0.3 },
      ],
      rolling: {
        weekly_points: 130,
        windows: [
          {
            window: 26, n_samples: 80,
            returns: { median: 0.06, min: -0.08, max: 0.15, negative_ratio: 0.2 },
            sharpe: { median: 0.8, min: -0.5, max: 1.6, negative_ratio: 0.25 },
            histogram: [
              { label: '≤-20%', count: 0 }, { label: '-20%~-10%', count: 0 },
              { label: '-10%~-5%', count: 5 }, { label: '-5%~0%', count: 11 },
              { label: '0%~5%', count: 30 }, { label: '5%~10%', count: 24 },
              { label: '10%~20%', count: 10 }, { label: '>20%', count: 0 },
            ],
          },
          {
            window: 52, n_samples: 54,
            returns: { median: 0.12, min: 0.02, max: 0.22, negative_ratio: 0 },
            sharpe: { median: 1.1, min: 0.3, max: 1.8, negative_ratio: 0 },
            histogram: [
              { label: '≤-20%', count: 0 }, { label: '-20%~-10%', count: 0 },
              { label: '-10%~-5%', count: 0 }, { label: '-5%~0%', count: 0 },
              { label: '0%~5%', count: 10 }, { label: '5%~10%', count: 24 },
              { label: '10%~20%', count: 20 }, { label: '>20%', count: 0 },
            ],
          },
        ],
      },
      longest_loss_window: {
        start_date: '2024-09-10', trough_date: '2024-10-18',
        end_date: '2024-12-05', days: 86, drawdown: 0.09,
      },
      benchmark_sensitivity: [
        { code: '000300.SH', name: '沪深300', is_primary: true, available: true, n_days: 600,
          strategy_total_return: 0.25, benchmark_total_return: 0.12,
          beta: 0.72, jensen_alpha: 0.06, excess_annual_return: 0.05,
          tracking_error: 0.08, information_ratio: 0.62,
          up_capture_ratio: 0.8, down_capture_ratio: 0.5, excess_max_drawdown: 0.07 },
        { code: '399006.SZ', name: '创业板指', is_primary: false, available: false, n_days: 8,
          strategy_total_return: null, benchmark_total_return: null,
          beta: null, jensen_alpha: null, excess_annual_return: null,
          tracking_error: null, information_ratio: null,
          up_capture_ratio: null, down_capture_ratio: null, excess_max_drawdown: null },
      ],
    },
  },
}

const marketRegimeRbInsufficient = {
  status: 'completed',
  error: null,
  computed_at: '2026-09-27T10:00:00',
  benchmark_code: '000300.SH',
  benchmark_name: '沪深300',
  data: {
    ...marketRegimeCompleted.data,
    robustness: {
      status: 'insufficient',
      n_days: 12,
      error: '策略与基准共同交易日不足30天（12），稳健性无法分析',
    },
  },
}

const marketRegimeNeedsRerun = {
  status: 'completed',
  error: null,
  computed_at: '2026-09-27T10:00:00',
  benchmark_code: '000300.SH',
  benchmark_name: '沪深300',
  data: {
    ...marketRegimeCompleted.data,
    industry_attribution: {
      status: 'needs_rerun',
      taxonomy: '通达信二级行业(881)',
      reason: '该记录回测时未保存持仓明细，重新回测后可用',
    },
  },
}

async function mountDetail(detailPayload: any) {
  ;(getBacktestDetail as any).mockResolvedValue(detailPayload)
  const w = mount(Backtest)
  await flushPromises()
  const viewBtn = w.findAll('button').filter((b) => b.text().includes('查看'))[0]
  await viewBtn.trigger('click')
  await flushPromises()
  const caHeader = w.find('.ca-header')
  if (caHeader.exists()) {
    await caHeader.trigger('click')
    await flushPromises()
  }
  return w
}

describe('Backtest.vue — 稳健性检验 section', () => {
  it('completed 数据渲染年度/3年滚动/集中度/样本内外', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      robustness: {
        status: 'completed',
        computed_at: '2026-10-12T10:00:00',
        data: {
          total_return: 10.0847, benchmark_return: 0.8593, years_positive: '13/13',
          annual: [{ year: '2014', return: 0.814, max_drawdown: -0.079 }],
          rolling_3y: [{ start: '2014', end: '2016', cagr: 0.532, max_drawdown: -0.079 }],
          concentration: {
            total_realized_pnl: 1000000,
            top: [{ code: '000408.SZ', pnl: 338874, share: 0.036 }],
            top20_share: 0.42, profitable_stocks: 195, total_stocks: 262,
          },
          oos: {
            split_year: '2023',
            in_sample: { start: '2014-01-01', end: '2023-12-29', return: 8.145, cagr: 0.248, max_drawdown: -0.079, benchmark_return: 0.478 },
            out_of_sample: { start: '2024-01-02', end: '2026-10-09', return: 0.212, cagr: 0.066, max_drawdown: -0.008, benchmark_return: 0.275 },
          },
        },
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const rbHeader = w.findAll('.ca-header').find((h) => h.text().includes('稳健性检验'))!
    await rbHeader.trigger('click')
    await flushPromises()
    const text = w.text()
    expect(text).toContain('年度收益与年内最大回撤')
    expect(text).toContain('3年滚动窗口')
    expect(text).toContain('盈利贡献分布（已实现 / 未实现 / 单笔）')
    expect(text).toContain('样本内 / 样本外对比')
    expect(text).toContain('000408.SZ')
    expect(text).toContain('断点年份：2023')
    expect(text).toContain('13/13')
  })

  it('盈利贡献分布：未实现单列 + 单笔贡献表', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      robustness: {
        status: 'completed',
        data: {
          total_return: 11.2514, benchmark_return: 0.5, years_positive: '1/1',
          annual: [], rolling_3y: [],
          concentration: {
            total_realized_pnl: 2244555, gross_profit: 2870112, gross_loss: 625556,
            top: [{ code: '002328.SZ', pnl: 149477, share: 0.0667,
                    share_gross: 0.0521, share_net: 0.0667 }],
            top20_share: 0.8078, top20_share_gross: 0.5742,
            unrealized: {
              total_pnl: 5845.01, cost: 200404.99, market_value: 206250,
              rows: [{ code: '002230.SZ', quantity: 5500, cost: 200404.99,
                       market_value: 206250, pnl: 5845.01, share_net: 0.0026 }],
            },
            profitable_stocks: 77, total_stocks: 111,
            lots: {
              count: 314, winners: 177,
              top: [{ rank: 1, code: '002843.SZ', buy_date: '2026-02-10',
                      sell_date: '2026-03-03', quantity: 10900, pnl: 115144,
                      share_gross: 0.0401, share_net: 0.0513 }],
              cumulative: [{ n: 5, pct_of_lots: 0.0159, pnl: 495833,
                             share_gross: 0.1728, share_net: 0.2209 }],
              hhi: 0.0145, effective_sources: 68.9,
            },
          },
          oos: null,
        },
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const rbHeader = w.findAll('.ca-header').find((h) => h.text().includes('稳健性检验'))!
    await rbHeader.trigger('click')
    await flushPromises()
    const text = w.text()
    expect(text).toContain('已实现净利')
    expect(text).toContain('毛利')
    expect(text).toContain('未实现')
    expect(text).toContain('002230.SZ')          // 未平仓单列
    expect(text).toContain('单笔贡献分布（FIFO 平仓批次）')
    expect(text).toContain('前 5 笔')
    expect(text).toContain('002843.SZ')
    expect(text).toContain('等效盈利贡献批次')
    expect(text).toContain('68.9')
  })

  it('robustness 为 null：显示未计算提示', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail, robustness: null })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const rbHeader = w.findAll('.ca-header').find((h) => h.text().includes('稳健性检验'))!
    await rbHeader.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('尚未计算稳健性检验')
  })

  it('换池对比：勾选备选池提交 → 调 compareBacktestPools 并渲染对比表', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      record: { ...mockDetail.record, portfolio_strategy_id: 1 },
      robustness: {
        status: 'completed',
        data: {
          total_return: 1, benchmark_return: 0.5, years_positive: '1/1',
          annual: [], rolling_3y: [],
          concentration: { total_realized_pnl: 0, top: [], top20_share: 0, profitable_stocks: 0, total_stocks: 0 },
          oos: null,
        },
      },
    })
    ;(getStockPools as any).mockResolvedValue([
      { id: 2, code: 'JYBX', name: '交易备选' },
      { id: 3, code: 'CCJX', name: '成长精选' },
      { id: 7, code: 'HLJX', name: '红利精选' },
    ])
    ;(compareBacktestPools as any).mockResolvedValue({
      comparisons: [{
        pool_id: 3, pool_name: '成长精选', record_id: 9, status: 'completed',
        metrics: { annual_return: 0.19, max_drawdown: -0.07, sharpe_ratio: 2.68, win_rate: 0.59, profit_factor: 4.0, total_trades: 2313, avg_position_utilization: 0.17, benchmark_return: 0.86 },
        robustness: { oos: { out_of_sample: { cagr: 0.066 } } },
      }],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const rbHeader = w.findAll('.ca-header').find((h) => h.text().includes('稳健性检验'))!
    await rbHeader.trigger('click')
    await flushPromises()
    await w.findAll('button').find((b) => b.text().includes('换池对比复跑'))!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('换池稳健性对比')
    // 默认预选推荐池（成长精选/红利精选），源风格池（交易备选）不选
    const boxes = w.findAll('.compare-pool-opt input')
    expect((boxes[0].element as HTMLInputElement).checked).toBe(false)  // 交易备选
    expect((boxes[1].element as HTMLInputElement).checked).toBe(true)   // 成长精选
    expect((boxes[2].element as HTMLInputElement).checked).toBe(true)   // 红利精选
    expect(w.text()).toContain('推荐')
    await w.findAll('button').find((b) => b.text().includes('开始对比'))!.trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('请至少选择一个备选股票池')
    expect(compareBacktestPools).toHaveBeenCalledTimes(1)
    const arg = (compareBacktestPools as any).mock.calls[0][0]
    expect(arg.pool_ids).toEqual([3, 7])
    expect(arg.dividend_mode).toBe('exact')
    expect(w.text()).toContain('成长精选')
  })
})

describe('Backtest.vue — 危机Alpha 上提到整体表现指标（8 卡）', () => {
  it('crisis_alpha 为 null：共 8 张卡，危机两卡为 —', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    const cards = w.findAll('.stats-grid .stat-card')
    expect(cards.length).toBe(8)
    const labels = cards.map((c) => c.find('.label').text())
    expect(labels[6]).toBe('危机Alpha占比')
    expect(labels[7]).toBe('综合危机保护评分')
    expect(cards[6].find('.value').text()).toBe('—')
    expect(cards[7].find('.value').text()).toBe('—')
  })

  it('status=completed：显示「占比 · 评级」与「评分 · 评级」', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const cards = w.findAll('.stats-grid .stat-card')
    expect(cards[6].find('.value').text()).toBe('66.7% · 优秀')
    expect(cards[7].find('.value').text()).toBe('72.3 · 优秀')
  })

  it('status=failed：危机两卡降级为 —', async () => {
    const w = await mountDetail({
      ...mockDetail,
      crisis_alpha: {
        status: 'failed', error: '主基准指数无数据', skipped_benchmarks: [],
        computed_at: '2026-09-25T10:00:00', benchmark_code: '000300.SH',
        benchmark_name: '沪深300', data: null,
      },
    })
    const cards = w.findAll('.stats-grid .stat-card')
    expect(cards[6].find('.value').text()).toBe('—')
    expect(cards[7].find('.value').text()).toBe('—')
  })
})

describe('Backtest.vue — 危机Alpha section 骨架', () => {
  it('crisis_alpha=null：显示未计算提示 + 重新计算按钮', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    expect(w.find('.ca-section').exists()).toBe(true)
    expect(w.text()).toContain('🌪️ 危机Alpha 专题分析')
    expect(w.text()).toContain('本次回测未包含危机Alpha分析')
    const btns = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))
    expect(btns.length).toBe(1)
  })

  it('status=failed：显示失败原因 + 重新计算按钮', async () => {
    const w = await mountDetail({
      ...mockDetail,
      crisis_alpha: {
        status: 'failed', error: '主基准指数无数据（TQ 取数失败或代码不被支持）',
        skipped_benchmarks: ['中证全指', '中证500'], computed_at: '2026-09-25T10:00:00',
        benchmark_code: '000300.SH', benchmark_name: '沪深300', data: null,
      },
    })
    expect(w.text()).toContain('主基准指数无数据')
    const btns = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))
    expect(btns.length).toBe(1)
  })

  it('status=insufficient：显示样本不足说明且无重算按钮', async () => {
    const w = await mountDetail({
      ...mockDetail,
      crisis_alpha: {
        status: 'insufficient',
        error: '策略与基准共同交易日不足30天（12），无法分析',
        skipped_benchmarks: [], computed_at: '2026-09-25T10:00:00',
        benchmark_code: '000300.SH', benchmark_name: '沪深300', data: null,
      },
    })
    expect(w.text()).toContain('样本不足')
    expect(w.text()).toContain('30')
    const btns = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))
    expect(btns.length).toBe(0)
  })

  it('status=completed：4 张 KPI 卡 + 状态条（跳过基准 + 计算时间 + 重新计算）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const kpis = w.findAll('.ca-kpi')
    expect(kpis.length).toBe(4)
    expect(kpis[0].text()).toContain('危机Alpha占比')
    expect(kpis[0].text()).toContain('66.7%')
    expect(kpis[1].text()).toContain('综合危机保护评分')
    expect(kpis[1].text()).toContain('72.3')
    expect(kpis[2].text()).toContain('下跌周逆势上涨比例')
    expect(kpis[2].text()).toContain('3 / 6 周')
    expect(kpis[3].text()).toContain('策略累计收益')
    expect(kpis[3].text()).toContain('年化 6.0%')
    expect(kpis[3].text()).toContain('MDD -5.0%')
    const status = w.find('.ca-status').text()
    expect(status).toContain('已跳过基准：中证全指、科创50')
    expect(status).toContain('2026-09-25 10:00:00')
    expect(w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算')).length).toBe(1)
  })

  it('点击重新计算 → 调 recomputeCrisisAlpha → 成功后重载详情并渲染 KPI', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-25T11:00:00',
    })
    ;(getBacktestDetail as any).mockResolvedValue({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    expect(recomputeCrisisAlpha).toHaveBeenCalledWith(1)
    expect(getBacktestDetail).toHaveBeenCalledTimes(2)
    expect(w.find('.ca-msg').text()).toContain('重新计算完成')
    expect(w.findAll('.ca-kpi').length).toBe(4)
    expect(w.text()).toContain('66.7%')
  })

  it('重算返回 failed：显示失败原因，不抛错', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'failed', error: '主基准指数无数据', computed_at: null,
    })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    expect(w.find('.ca-msg').text()).toContain('主基准指数无数据')
  })

  it('重算接口抛错：显示失败提示', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockRejectedValue(new Error('boom'))
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    expect(w.find('.ca-msg').text()).toContain('重新计算失败')
  })

  it('重算返回基准不一致：消息含告警样式与新旧基准名', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-25T11:00:00',
      benchmark_resolution: {
        from_snapshot: true, mismatch: true,
        benchmark_code: '000905.SH', benchmark_name: '中证500',
        live_benchmark_code: '000300.SH', live_benchmark_name: '沪深300',
        stored_benchmark_code: '000905.SH', stored_benchmark_name: '中证500',
      },
    })
    ;(getBacktestDetail as any).mockResolvedValue({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    const msg = w.find('.ca-msg')
    expect(msg.classes()).toContain('ca-warn')
    expect(msg.text()).toContain('重新计算完成')
    expect(msg.text()).toContain('中证500')
    expect(msg.text()).toContain('沪深300')
  })

  it('重算返回无基准不一致：不加告警样式', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-25T11:00:00',
      benchmark_resolution: {
        from_snapshot: true, mismatch: false,
        benchmark_code: '000300.SH', benchmark_name: '沪深300',
        live_benchmark_code: '000300.SH', live_benchmark_name: '沪深300',
        stored_benchmark_code: '000300.SH', stored_benchmark_name: '沪深300',
      },
    })
    ;(getBacktestDetail as any).mockResolvedValue({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    const msg = w.find('.ca-msg')
    expect(msg.classes()).not.toContain('ca-warn')
    expect(msg.text()).toBe('重新计算完成')
  })

  it('重算无 benchmark_resolution 字段（老后端）：不报错', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-25T11:00:00',
    })
    ;(getBacktestDetail as any).mockResolvedValue({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    const msg = w.find('.ca-msg')
    expect(msg.classes()).not.toContain('ca-warn')
    expect(msg.text()).toBe('重新计算完成')
  })

  it('老记录无快照 + 组合基准已被改：消息提示按记录原基准重算', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: null })
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-25T11:00:00',
      benchmark_resolution: {
        from_snapshot: false, mismatch: true,
        benchmark_code: '000300.SH', benchmark_name: '沪深300',
        live_benchmark_code: '000905.SH', live_benchmark_name: '中证500',
        stored_benchmark_code: '000300.SH', stored_benchmark_name: '沪深300',
      },
    })
    ;(getBacktestDetail as any).mockResolvedValue({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    const msg = w.find('.ca-msg')
    expect(msg.classes()).toContain('ca-warn')
    expect(msg.text()).toContain('中证500')
    expect(msg.text()).toContain('沪深300')
  })

  it('点击危机卡滚动到危机Alpha section', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    await w.findAll('.stats-grid .stat-card')[6].trigger('click')
    expect(scrollTargets.length).toBe(1)
    expect(String(scrollTargets[0].className)).toContain('ca-section')
  })
})

function caTableByHeader(w: any, header: string) {
  return w.findAll('table').find((t: any) => t.find('thead').text().includes(header))!
}

describe('Backtest.vue — 危机Alpha 模块一~六', () => {
  it('渲染模块一~六标题（含 TOP 数量与下跌周数）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    for (const t of [
      '一、核心结论', '二、产品与基准走势', '三、危机Alpha四档分类',
      '四、极端下跌周 TOP3', '五、全周期四象限分布', '六、深度回撤事件独立性',
    ]) {
      expect(w.text()).toContain(t)
    }
  })

  it('核心结论段落含下跌周均值 / 相关系数 / 回撤事件对冲数 + 两个评级标签', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const text = w.text()
    expect(text).toContain('在 6 个沪深300下跌周中')
    expect(text).toContain('66.7%')
    expect(text).toContain('50.0%')
    expect(text).toContain('-2.83%')
    expect(text).toContain('-7.00%')
    expect(text).toContain('0.250')
    expect(text).toContain('最深的 2 次基准回撤中有 1 次逆势录得正收益')
    expect(text).toContain('危机Alpha 66.7% · 优秀')
    expect(text).toContain('综合评分 72.3 · 优秀')
  })

  it('二：净值走势图容器 + 绩效表（5 行，含相关系数解读）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    expect(w.findAll('.ca-chart').length).toBe(9)
    const text = w.text()
    for (const t of ['累计收益', '年化收益', '年化波动', '最大回撤', '相关系数']) {
      expect(text).toContain(t)
    }
    expect(text).toContain('低/负相关，对冲属性显著')
  })

  it('三：分类统计表（4 档 + 危机Alpha合计）与深跌周条件检验（2 行）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const text = w.text()
    for (const t of ['逆势上涨', '跌得少', '跟着跌', '跌更多', '危机Alpha合计']) {
      expect(text).toContain(t)
    }
    expect(text).toContain('深跌周条件检验（更严苛）')
    expect(text).toContain('沪深300周跌 >3%')
    expect(text).toContain('沪深300周跌 >5%')
    expect(w.findAll('.ca-cond-table tbody tr').length).toBe(2)
  })

  it('四：TOP3 说明含逆势正收益周数与跑赢周数', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const text = w.text()
    expect(text).toContain('沪深300跌幅最大的 3 周中')
    expect(text).toContain('1 周逆势录得正收益')
    // fixture 3 周 extreme_top 全部 策略>基准（0.01>-0.12 / -0.02>-0.10 / -0.08>-0.10）→ 3 周跑赢
    expect(text).toContain('3 周跑赢基准')
  })

  it('五：四象限图 4 档分类 + 四象限标注（象限文字是 chart graphic，不进 DOM）', async () => {
    const { init } = await import('echarts')
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    expect(w.text()).toContain('左上象限（股跌+策略涨）即')
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const sc = options.find((o: any) => o.xAxis?.name === '基准周收益(%)')
    expect(sc).toBeTruthy()
    expect(sc.series.map((s: any) => s.name)).toEqual(['逆势上涨', '跌得少', '跟着跌', '跌更多'])
    const texts = sc.graphic.map((g: any) => g.style.text)
    expect(texts.some((t: string) => t.includes('股跌+稳健组合涨'))).toBe(true)
    expect(texts.some((t: string) => t.includes('股涨+稳健组合跌'))).toBe(true)
    expect(texts).toContain('同涨')
    expect(texts).toContain('同跌')
  })

  it('六：事件表 2 行 + 回撤独立性说明', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const text = w.text()
    expect(w.findAll('.ca-event-table tbody tr').length).toBe(2)
    expect(text).toContain('2024-01-12')
    expect(text).toContain('2024-02-02')
    expect(text).toContain('✓ 逆势对冲')
    expect(text).toContain('✗ 同步下跌')
    expect(text).toContain('回撤独立性 50%')
  })

  it('无数据时（status=failed）不渲染 12 模块与图表容器', async () => {
    const w = await mountDetail({
      ...mockDetail,
      crisis_alpha: {
        status: 'failed', error: 'x', skipped_benchmarks: [],
        computed_at: null, benchmark_code: '000300.SH',
        benchmark_name: '沪深300', data: null,
      },
    })
    expect(w.findAll('.ca-chart').length).toBe(0)
    expect(w.findAll('.ca-kpi').length).toBe(0)
    expect(w.text()).not.toContain('一、核心结论')
  })

  it('三：分类表平均周收益按符号着色（正红负绿，合计行不着色）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const table = caTableByHeader(w, '平均周收益')
    const cell = (cat: string) => {
      const row = table.findAll('tbody tr').find((r: any) => r.findAll('td')[0].text() === cat)!
      return row.findAll('td')[3]
    }
    expect(cell('逆势上涨').text()).toBe('+2.00%')
    expect(cell('逆势上涨').classes()).toContain('text-red')
    expect(cell('跌得少').text()).toBe('-3.00%')
    expect(cell('跌得少').classes()).toContain('text-green')
    expect(cell('跟着跌').classes()).toContain('text-green')
    expect(cell('跌更多').classes()).toContain('text-green')
    expect(cell('危机Alpha合计').text()).toBe('—')
    expect(cell('危机Alpha合计').classes()).not.toContain('text-red')
    expect(cell('危机Alpha合计').classes()).not.toContain('text-green')
  })

  it('三：条件检验策略平均按符号着色（股票平均列固定绿）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const rows = w.findAll('.ca-cond-table tbody tr')
    const sAvg = (i: number) => rows[i].findAll('td')[3]
    const bAvg = (i: number) => rows[i].findAll('td')[2]
    expect(sAvg(0).text()).toBe('-1.00%')
    expect(sAvg(0).classes()).toContain('text-green')
    expect(sAvg(1).text()).toBe('+0.00%')
    expect(sAvg(1).classes()).toContain('text-red')
    expect(bAvg(0).classes()).toContain('text-green')
    expect(bAvg(1).classes()).toContain('text-green')
  })

  it('六：事件表策略/超额两列各自按符号着色（可正可负独立）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const rows = w.findAll('.ca-event-table tbody tr')
    const cell = (i: number, idx: number) => rows[i].findAll('td')[idx]
    expect(cell(0, 3).text()).toBe('+1.00%')
    expect(cell(0, 3).classes()).toContain('text-red')
    expect(cell(0, 4).text()).toBe('+13.00%')
    expect(cell(0, 4).classes()).toContain('text-red')
    expect(cell(1, 3).text()).toBe('-9.00%')
    expect(cell(1, 3).classes()).toContain('text-green')
    expect(cell(1, 4).text()).toBe('-1.00%')
    expect(cell(1, 4).classes()).toContain('text-green')
  })
})

describe('Backtest.vue — 危机Alpha 模块七~十二', () => {
  it('渲染模块七~十二标题，累计 9 个图表容器', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    for (const t of [
      '七、多宽基一致性', '八、月度视角', '九、动态相关性与年度趋势',
      '十、代价检验（上涨周表现）', '十一、综合危机保护评分', '十二、全部下跌周明细（6 周）',
    ]) {
      expect(w.text()).toContain(t)
    }
    expect(w.findAll('.ca-chart').length).toBe(9)
  })

  it('12 个模块标题按源顺序渲染', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const titles = [
      '一、核心结论', '二、产品与基准走势', '三、危机Alpha四档分类', '四、极端下跌周 TOP3',
      '五、全周期四象限分布', '六、深度回撤事件独立性', '七、多宽基一致性', '八、月度视角',
      '九、动态相关性与年度趋势', '十、代价检验（上涨周表现）', '十一、综合危机保护评分',
      '十二、全部下跌周明细（6 周）',
    ]
    const text = w.text()
    let last = -1
    for (const t of titles) {
      const i = text.indexOf(t)
      expect(i, `标题缺失或顺序错误: ${t}`).toBeGreaterThan(last)
      last = i
    }
  })

  it('七：多宽基明细表含主基准标记与 2 个基准', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const text = w.text()
    expect(text).toContain('沪深300（主基准）')
    expect(text).toContain('中证500')
    expect(w.findAll('.ca-multi-table tbody tr').length).toBe(2)
  })

  it('八：月度 4 状态表 + 大跌月明细（1 行）+ 月度对冲比例', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const text = w.text()
    for (const t of ['大涨', '小涨', '小跌', '大跌']) expect(text).toContain(t)
    expect(text).toContain('大跌月明细（基准月跌 ≥5%）')
    expect(w.findAll('.ca-bigdown-table tbody tr').length).toBe(1)
    expect(text).toContain('下跌月份共 50.0% 实现危机对冲（月度口径）')
  })

  it('九：年度表带 * 标记（非完整年）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    expect(w.text()).toContain('2024*')
    expect(w.text()).toContain('标 * 的年度为数据区间首尾的非完整年度')
  })

  it('十：代价检验 5 行', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    expect(w.findAll('.ca-cost-table tbody tr').length).toBe(5)
    const text = w.text()
    for (const t of ['上涨周拖后腿比例', '上涨周同步上涨比例', '收益弹性比', '下尾相关（下跌周内）', 'Q1分位相关（最差25%周）']) {
      expect(text).toContain(t)
    }
  })

  it('十一：评分维度表 3 行 + 综合评分行', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const rows = w.findAll('.ca-dim-table tbody tr')
    expect(rows.length).toBe(4)
    expect(w.text()).toContain('综合评分')
  })

  it('十二：下跌周明细表按日期倒序（2024-01-26 在 2024-01-05 之前）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const rows = w.findAll('.ca-down-table tbody tr')
    expect(rows.length).toBe(4)
    const text = w.text()
    expect(text.indexOf('2024-01-26')).toBeLessThan(text.indexOf('2024-01-05'))
  })

  it('十二：下跌周超 20 行时分页（每页 20 条，可上下翻页）', async () => {
    const ca25: any = JSON.parse(JSON.stringify(crisisAlphaCompleted))
    ca25.data.down_weeks = Array.from({ length: 25 }, (_, i) => ({
      日期: `2024-${String(Math.floor(i / 5) + 1).padStart(2, '0')}-${String((i % 5) + 5).padStart(2, '0')}`,
      基准收益: -0.01, 策略收益: -0.005, 超额: 0.005, 分类: '跌得少',
    }))
    ca25.data.quadrant.n_down = 25
    const w = await mountDetail({ ...mockDetail, crisis_alpha: ca25 })
    expect(w.text()).toContain('十二、全部下跌周明细（25 周）')

    const pageInfo = () => w.find('.dw-pager .page-info').text()
    const pager = () => w.find('.dw-pager')
    expect(pager().exists()).toBe(true)
    expect(w.findAll('.ca-down-table tbody tr').length).toBe(20)
    expect(pageInfo()).toContain('第 1 / 2 页')

    const btns = () => w.findAll('.dw-pager button')
    expect(btns()[0].attributes('disabled')).toBeDefined()
    await btns()[1].trigger('click')
    await flushPromises()
    expect(w.findAll('.ca-down-table tbody tr').length).toBe(5)
    expect(pageInfo()).toContain('第 2 / 2 页')
    expect(btns()[1].attributes('disabled')).toBeDefined()

    await btns()[0].trigger('click')
    await flushPromises()
    expect(w.findAll('.ca-down-table tbody tr').length).toBe(20)
  })

  it('四档配色为红/橙/浅绿/深绿（与红涨绿跌一致）', async () => {
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const html = w.html()
    expect(html).toContain(CSS_VARS['--red'])
    expect(html).toContain(CSS_VARS['--gold'])
    expect(html).toContain('rgba(31, 110, 79, 0.6)')
    expect(html).toContain(CSS_VARS['--green'])
  })

  it('三：四档饼图中心数字与标签按饼心居中（title 锚点=series.center，非 graphic left）', async () => {
    const { init } = await import('echarts')
    await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const pie = options.find((o: any) => o.series?.[0]?.type === 'pie')
    expect(pie).toBeTruthy()
    const pieCenter = pie.series[0].center
    const titles = pie.title as any[]
    expect(titles).toHaveLength(2)
    expect(titles[0].text).toMatch(/%$/)
    expect(titles[1].text).toBe('危机Alpha')
    for (const t of titles) {
      expect(t.left).toBe(pieCenter[0])
      expect(t.textAlign).toBe('center')
      expect(t.textVerticalAlign).toBe('middle')
      expect(t.padding).toBe(0)
    }
    expect(pie.graphic).toBeUndefined()
  })

  const fiveTierCrisis = {
    ...crisisAlphaCompleted,
    data: {
      ...crisisAlphaCompleted.data,
      score: {
        ...crisisAlphaCompleted.data.score,
        dimensions: [
          { 维度: '危机Alpha占比', 类型: '核心', 权重: 0.2, 得分: 92.0, 评级: '卓越', 贡献: 18.4 },
          { 维度: '深跌周抗跌性', 类型: '核心', 权重: 0.15, 得分: 85.0, 评级: '优秀', 贡献: 12.8 },
          { 维度: '下尾负相关', 类型: '对冲', 权重: 0.12, 得分: 75.0, 评级: '良好', 贡献: 9.0 },
          { 维度: '回撤独立性', 类型: '对冲', 权重: 0.12, 得分: 65.0, 评级: '尚可', 贡献: 7.8 },
          { 维度: '极端事件保护', 类型: '核心', 权重: 0.1, 得分: 55.0, 评级: '偏弱', 贡献: 5.5 },
        ],
      },
    },
  }

  it('十一：评分图条块按五档评级取鲜艳色（--score-1..5，非灰）', async () => {
    const { init } = await import('echarts')
    await mountDetail({ ...mockDetail, crisis_alpha: fiveTierCrisis })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const dim = options.find((o: any) => o.yAxis?.type === 'category' && Array.isArray(o.yAxis.data)
      && o.yAxis.data.includes('回撤独立性'))
    expect(dim).toBeTruthy()
    const colors = dim.series[0].data.map((d: any) => d.itemStyle.color)
    const tiers = ['卓越', '优秀', '良好', '尚可', '偏弱']
    const scoreValues = tiers.map((_, i) => CSS_VARS[`--score-${i + 1}`])
    expect(colors.length).toBe(5)
    expect(colors.every((c: string) => scoreValues.includes(c))).toBe(true)
    expect(colors).not.toContain(CSS_VARS['--ink-faint'])
    expect(colors).not.toContain(CSS_VARS['--gold'])
    expect(new Set(colors).size).toBe(5)
  })

  it('十一：低分维度的类型标签右移，避免与得分数字堆叠', async () => {
    const { init } = await import('echarts')
    const lowScoreCrisis = {
      ...fiveTierCrisis,
      data: {
        ...fiveTierCrisis.data,
        score: {
          ...fiveTierCrisis.data.score,
          dimensions: [
            ...fiveTierCrisis.data.score.dimensions,
            { 维度: '下尾相关', 类型: '对冲', 权重: 0.05, 得分: 0.0, 评级: '偏弱', 贡献: 0 },
          ],
        },
      },
    }
    await mountDetail({ ...mockDetail, crisis_alpha: lowScoreCrisis })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const dim = [...options].reverse().find((o: any) => o.yAxis?.type === 'category'
      && Array.isArray(o.yAxis.data) && o.yAxis.data.includes('回撤独立性'))
    expect(dim).toBeTruthy()
    const lowIdx = dim.yAxis.data.indexOf('下尾相关')
    expect(lowIdx).toBeGreaterThanOrEqual(0)
    const lowLabel = dim.series[1].data[lowIdx].label
    expect(lowLabel.position).toBe('right')
    expect(lowLabel.offset[0]).toBeGreaterThanOrEqual(20)
    const highLabel = dim.series[1].data[0].label
    expect(highLabel.position).toBe('insideLeft')
  })

  it('五档评级全覆盖：卓越/优秀/良好/尚可/偏弱 各自映射唯一 --score-N', async () => {
    const expected = ['卓越', '优秀', '良好', '尚可', '偏弱']
    expected.forEach((rating, i) => {
      expect(SCORE_TIER_OF[CSS_VARS[`--score-${i + 1}`]]).toBe(rating)
    })
  })

  it('全部图表实例在卸载时 dispose（22 个，无泄漏）', async () => {
    const { init } = await import('echarts')
    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const before = (init as any).mock.results.length
    expect(before).toBeGreaterThan(0)
    const instances = (init as any).mock.results.map((r: any) => r.value)
    w.unmount()
    const alive = instances.filter((c: any) => c.dispose.mock.calls.length === 0)
    expect(alive).toHaveLength(0)
  })

  it('切换主题后图表颜色跟着变（reactive 常量不再冻结在首次主题）', async () => {
    const { init } = await import('echarts')
    const { theme: themeRef } = useTheme()
    const w = await mountDetail({ ...mockDetail, crisis_alpha: fiveTierCrisis })
    const dimOf = () => {
      const options = (init as any).mock.results
        .map((r: any) => r.value.setOption.mock.calls[0]?.[0])
        .filter(Boolean)
      return [...options].reverse().find((o: any) => o.yAxis?.type === 'category'
        && Array.isArray(o.yAxis.data) && o.yAxis.data.includes('回撤独立性'))
    }
    const lightColors = dimOf().series[0].data.map((d: any) => d.itemStyle.color)
    CSS_VARS['--score-1'] = '#ff0000'
    CSS_VARS['--ink-soft'] = '#00ff00'
    ;(w.vm as any).$forceUpdate?.()
    themeRef.value = themeRef.value === 'light' ? 'dark' : 'light'
    await new Promise((r) => setTimeout(r, 200))
    await flushPromises()
    const darkColors = dimOf().series[0].data.map((d: any) => d.itemStyle.color)
    expect(darkColors).toContain('#ff0000')
    expect(darkColors).not.toEqual(lightColors)
    CSS_VARS['--score-1'] = '#c0392b'
    CSS_VARS['--ink-soft'] = '#6b7280'
  })

  it('图表根级文字色/坐标轴/图例随主题注入（不落回 ECharts 浅色默认）', async () => {
    const { init } = await import('echarts')
    await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    expect(options.length).toBeGreaterThan(0)
    for (const o of options) {
      expect(o.textStyle.color).toBe(CSS_VARS['--ink-soft'])
      for (const ax of ['xAxis', 'yAxis']) {
        if (!o[ax]) continue
        for (const inst of ([] as any[]).concat(o[ax])) {
          if (inst.axisLabel) expect(inst.axisLabel.color).toBe(CSS_VARS['--ink-soft'])
          if (inst.splitLine) expect(inst.splitLine.lineStyle.color).toBe(CSS_VARS['--line'])
        }
      }
      if (o.legend && o.legend.textStyle) expect(o.legend.textStyle.color).toBe(CSS_VARS['--ink-soft'])
    }
  })

  it('第二章/第九章图表 tooltip 数值保留四位小数，第九章带对冲区且图例与线同色', async () => {
    const { init } = await import('echarts')
    await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const corr = options.find((o: any) =>
      (o.series || []).some((s: any) => String(s.name).includes('滚动52周相关')))
    expect(corr).toBeTruthy()
    // 原始浮点 0.8175423021818369 → 0.8175（用户反馈的 16 位小数）
    const corrTip = corr.tooltip.formatter([
      { axisValueLabel: '2025-08-15', marker: '●', seriesName: '滚动52周相关', value: 0.8175423021818369 },
    ])
    expect(corrTip).toContain('0.8175')
    expect(corrTip).not.toContain('0.8175423021818369')
    const roll = (corr.series || []).find((s: any) => String(s.name).includes('滚动52周相关'))
    expect(roll.itemStyle.color).toBe(roll.lineStyle.color)   // 图例色与线一致
    expect(roll.markArea.data.length).toBe(1)                 // 0 轴以下「反向对冲区」
    expect(roll.areaStyle.color).toBeTruthy()
    expect(roll.endLabel.formatter({ value: 0.8175423021818369 })).toBe('0.8175')
    const nav = options.find((o: any) =>
      ([] as any[]).concat(o.yAxis || [])
        .some((y: any) => String(y.name || '').includes('累计净值')))
    const navTip = nav.tooltip.formatter([
      { axisValueLabel: '2024-06-17', marker: '●', seriesName: '中证500', value: 48.386529704151656 },
    ])
    expect(navTip).toContain('48.3865')
  })

  it('第一章净值图：组合名与基准名同名时两条曲线补角色后缀，tooltip 不再同名', async () => {
    const { init } = await import('echarts')
    const same = {
      ...crisisAlphaCompleted,
      data: {
        ...crisisAlphaCompleted.data,
        strategy_name: '中证500', benchmark_name: '中证500',
      },
    }
    await mountDetail({ ...mockDetail, crisis_alpha: same })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const nav = options.find((o: any) =>
      ([] as any[]).concat(o.yAxis || [])
        .some((y: any) => String(y.name || '').includes('累计净值')))
    expect(nav.legend.data).toEqual(['中证500（策略）', '中证500（基准）'])
    const tip = nav.tooltip.formatter([
      { axisValueLabel: '2024-06-17', marker: '●', seriesName: '中证500（策略）', value: 1.4839 },
      { axisValueLabel: '2024-06-17', marker: '●', seriesName: '中证500（基准）', value: 0.7456 },
    ])
    expect(tip).toContain('中证500（策略）')
    expect(tip).toContain('中证500（基准）')
  })

  it('重算后重新初始化 9 个危机Alpha 图表', async () => {    const w = await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const before = w.findAll('.ca-chart').length
    expect(before).toBe(9)
    ;(recomputeCrisisAlpha as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-25T11:00:00',
    })
    const btn = w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算'))[0]
    await btn.trigger('click')
    await flushPromises()
    expect(w.findAll('.ca-chart').length).toBe(9)
    expect(w.text()).toContain('重新计算完成')
  })
})

describe('Backtest.vue — 危机Alpha section 折叠', () => {
  async function mountCollapsed(detailPayload: any) {
    ;(getBacktestDetail as any).mockResolvedValue(detailPayload)
    const w = mount(Backtest)
    await flushPromises()
    const viewBtn = w.findAll('button').filter((b) => b.text().includes('查看'))[0]
    await viewBtn.trigger('click')
    await flushPromises()
    return w
  }

  it('进入详情默认折叠：标题可见，KPI/图表/模块均不渲染', async () => {
    const w = await mountCollapsed({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    expect(w.find('.ca-header').exists()).toBe(true)
    expect(w.text()).toContain('🌪️ 危机Alpha 专题分析')
    expect(w.find('.ca-caret').classes()).not.toContain('open')
    expect(w.findAll('.ca-kpi').length).toBe(0)
    expect(w.findAll('.ca-chart').length).toBe(0)
    expect(w.text()).not.toContain('一、核心结论')
  })

  it('点击标题展开：渲染 KPI/9 图表/12 模块，箭头旋转', async () => {
    const w = await mountCollapsed({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    await w.find('.ca-header').trigger('click')
    await flushPromises()
    expect(w.find('.ca-caret').classes()).toContain('open')
    expect(w.findAll('.ca-kpi').length).toBe(4)
    expect(w.findAll('.ca-chart').length).toBe(9)
    expect(w.text()).toContain('十二、全部下跌周明细（6 周）')
  })

  it('展开后再次点击折叠', async () => {
    const w = await mountCollapsed({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    await w.find('.ca-header').trigger('click')
    await flushPromises()
    expect(w.findAll('.ca-chart').length).toBe(9)
    await w.find('.ca-header').trigger('click')
    await flushPromises()
    expect(w.findAll('.ca-chart').length).toBe(0)
    expect(w.find('.ca-caret').classes()).not.toContain('open')
  })

  it('折叠态点危机卡：自动展开内容并滚动到 section', async () => {
    const w = await mountCollapsed({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    expect(w.findAll('.ca-chart').length).toBe(0)
    await w.findAll('.stats-grid .stat-card')[6].trigger('click')
    await flushPromises()
    expect(w.findAll('.ca-chart').length).toBe(9)
    expect(scrollTargets.length).toBe(1)
    expect(String(scrollTargets[0].className)).toContain('ca-section')
  })

  it('crisis_alpha=null 折叠态：展开后才显示重新计算按钮', async () => {
    const w = await mountCollapsed({ ...mockDetail, crisis_alpha: null })
    expect(w.text()).not.toContain('本次回测未包含危机Alpha分析')
    await w.find('.ca-header').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('本次回测未包含危机Alpha分析')
    expect(w.findAll('.ca-section button').filter((b) => b.text().includes('重新计算')).length).toBe(1)
  })
})

describe('Backtest.vue — 市场状态×绩效（机遇/中性Alpha）section', () => {
  // 挂载详情但不点击任何折叠头（危机与市场状态 section 均保持折叠）
  async function mountMr(detailPayload: any) {
    ;(getBacktestDetail as any).mockResolvedValue(detailPayload)
    const w = mount(Backtest)
    await flushPromises()
    const viewBtn = w.findAll('button').filter((b) => b.text().includes('查看'))[0]
    await viewBtn.trigger('click')
    await flushPromises()
    return w
  }

  async function expandMr(w: any) {
    await w.find('.mr-section .ca-header').trigger('click')
    await flushPromises()
  }

  const mrBtns = (w: any) =>
    w.findAll('.mr-section button').filter((b: any) => b.text().includes('重新计算'))

  it('默认折叠：标题可见内容不渲染；market_regime=null 展开后显示未包含提示+重算按钮', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: null })
    expect(w.find('.mr-section').exists()).toBe(true)
    expect(w.text()).toContain('🚀 机遇Alpha · ⚖️ 中性Alpha 专题分析')
    expect(w.text()).not.toContain('市场状态×绩效总表')
    expect(w.find('.mr-section .ca-caret').classes()).not.toContain('open')

    await expandMr(w)
    expect(w.text()).toContain('本次回测未包含市场状态分析')
    expect(mrBtns(w).length).toBe(1)
  })

  it('failed：展开后显示错误原因+重算按钮', async () => {
    const w = await mountMr({
      ...mockDetail,
      market_regime: {
        status: 'failed', error: '主基准指数无数据', computed_at: null,
        benchmark_code: '000300.SH', benchmark_name: '沪深300', data: null,
      },
    })
    await expandMr(w)
    expect(w.text()).toContain('市场状态分析失败：主基准指数无数据')
    expect(mrBtns(w).length).toBe(1)
  })

  it('insufficient：显示样本不足，无重算按钮', async () => {
    const w = await mountMr({
      ...mockDetail,
      market_regime: {
        status: 'insufficient', error: '策略与基准共同交易日不足30天（12），无法分析',
        computed_at: null, benchmark_code: '000300.SH', benchmark_name: '沪深300', data: null,
      },
    })
    await expandMr(w)
    expect(w.text()).toContain('样本不足')
    expect(mrBtns(w).length).toBe(0)
  })

  it('completed：展开渲染 6 KPI/7 图表/九块内容，重算按钮 1 个', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    expect(w.find('.mr-section .ca-caret').classes()).toContain('open')
    // 稳健性 3 张 KPI 卡已紧凑化为一行摘要（节省纵向空间），仅剩顶部 6 卡
    expect(w.findAll('.mr-section .ca-kpi').length).toBe(6)
    for (const t of ['趋势上涨', '同步涨', '未收复', '假突破磨损']) {
      expect(w.text()).toContain(t)
    }
    expect(w.findAll('.mr-section .ca-chart').length).toBe(7)
    for (const t of [
      '一、市场状态×绩效总表', '二、机遇Alpha（上涨捕获）',
      '三、反弹弹性（下跌后反弹段）', '四、中性Alpha（震荡磨损）',
      '五、风格×绩效矩阵（结构性行情）', '六、市场分化度（宽基截面标准差）',
      '七、隐含风格暴露（滚动相关热力图）', '八、行业归因',
      '九、稳健性体检',
    ]) {
      expect(w.text()).toContain(t)
    }
    expect(mrBtns(w).length).toBe(1)
  })

  it('披露实际统计窗口：五/六/七/七-B 窗口短于回测区间时给出截断说明', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    // 夹具：meta.n_weeks_labeled=50，实际窗口 3 周 / 2 周 → 四处都应提示被截断
    expect(w.text()).toContain('实际统计窗口 2024-01-05 ~ 2024-01-19（3 周）')
    expect(w.text()).toContain('实际统计窗口 2024-02-02 ~ 2024-02-09（2 周）')
    expect(w.text()).toContain('短于回测区间 50 周')
    // 六/七/七-B 同为 3 周窗口 → 三处都披露
    const notes = w.findAll('.mr-section .ca-note').map((n) => n.text())
      .filter((t) => t.includes('实际统计窗口 2024-01-05 ~ 2024-01-19（3 周）'))
    expect(notes.length).toBe(3)
  })

  it('窗口覆盖整个回测区间时只报窗口、不误报截断', async () => {
    const full = JSON.parse(JSON.stringify(marketRegimeCompleted))
    full.data.meta.n_weeks_labeled = 3
    const w = await mountMr({ ...mockDetail, market_regime: full })
    await expandMr(w)
    const notes = w.findAll('.mr-section .ca-note').map((n) => n.text())
      .filter((t) => t.includes('实际统计窗口 2024-01-05 ~ 2024-01-19（3 周）'))
    expect(notes.length).toBe(3)
    for (const t of notes) expect(t).not.toContain('短于回测区间')
    // 五 只有 2 周 < 3 周 → 仍应报截断
    expect(w.text()).toContain('实际统计窗口 2024-02-02 ~ 2024-02-09（2 周）；短于回测区间 3 周')
  })

  it('TR-17.1 新记录：行业归因渲染暴露图/命中率卡片/贡献表', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    expect(w.text()).toContain('周度领涨命中率')
    expect(w.text()).toContain('月度领涨命中率')
    expect(w.text()).toContain('半导体')
    expect(w.text()).toContain('行业收益贡献分解')
    // 暴露图容器存在（7 个图表中的第 5 个）
    expect(w.findAll('.mr-section .ca-chart').length).toBe(7)
  })

  it('TR-17.1 老记录：行业归因仅门禁提示，不 init 图表', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeNeedsRerun })
    await expandMr(w)
    expect(w.text()).toContain('八、行业归因')
    expect(w.text()).toContain('该记录回测时未保存持仓明细，重新回测后可用')
    // 无行业暴露图（基础 4 图 + 四象限 1 + 稳健性直方图 1 个 = 6）
    expect(w.findAll('.mr-section .ca-chart').length).toBe(6)
    expect(w.text()).not.toContain('周度领涨命中率')
    expect(w.text()).not.toContain('行业收益贡献分解')
  })

  it('TR-18.3 稳健性：渲染半年矩阵/滚动分布/亏损窗口/基准敏感性', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    expect(w.text()).toContain('九、稳健性体检')
    expect(w.text()).toContain('逐半年指标矩阵')
    expect(w.text()).toContain('2024H1')
    expect(w.text()).toContain('滚动 26/52 周收益与夏普分布')
    expect(w.text()).toContain('最长亏损窗口')
    expect(w.text()).toContain('86 天')
    expect(w.text()).toContain('基准替换敏感性')
    // 主基准标记 + 不可用基准降级文案
    expect(w.text()).toContain('沪深300')
    expect(w.text()).toContain('（主）')
    expect(w.text()).toContain('对齐交易日不足（8 日），无法计算')
  })

  it('TR-18.3 稳健性不足：显示空态原因且无矩阵/图表', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeRbInsufficient })
    await expandMr(w)
    expect(w.text()).toContain('九、稳健性体检')
    expect(w.text()).toContain('策略与基准共同交易日不足30天（12），稳健性无法分析')
    expect(w.text()).not.toContain('逐半年指标矩阵')
    expect(w.text()).not.toContain('基准替换敏感性')
    // 无稳健性直方图（四象限+行业暴露图仍在，共 6 图）
    expect(w.findAll('.mr-section .ca-chart').length).toBe(6)
  })

  it('风格矩阵渲染 6 行 + 跳过指数提示 + 暴露热力图', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    // 风格矩阵 6 行
    const rows = w.findAll('.mr-section table tbody tr')
    // 前 4 块表行数较多，直接定位含风格标签的文本
    expect(w.text()).toContain('科技成长')
    expect(w.text()).toContain('中小盘')
    expect(w.text()).toContain('大盘价值')
    expect(w.text()).toContain('普涨')
    expect(w.text()).toContain('普跌')
    expect(w.text()).toContain('无主线')
    // 跳过指数提示
    expect(w.text()).toContain('科创50')
    // 分化度档位
    expect(w.text()).toContain('低分化（普涨普跌）')
    expect(w.text()).toContain('高分化（结构性）')
    // 暴露表含宽基名
    expect(w.text()).toContain('创业板指')
    expect(w.text()).toContain('最新相关')
    expect(w.text()).toContain('最新 Beta')
    void rows
  })

  it('增强A：四象限纯风格暴露渲染第二热力图 + 跳过提示；老记录无该键时空态', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    expect(w.text()).toContain('七-B、巨潮四象限·纯风格暴露')
    for (const t of ['大盘成长', '中盘价值', '小盘成长']) {
      expect(w.text()).toContain(t)
    }
    // 四象限自身的跳过提示（区别于宽基跳过的「科创50」）
    expect(w.text()).toContain('以下四象限指数不可得，已跳过：小盘价值')
    // 老记录：无 quadrant_exposure 键 → 空态且不崩
    const oldData = { ...marketRegimeCompleted.data }
    delete (oldData as any).quadrant_exposure
    const w2 = await mountMr({
      ...mockDetail,
      market_regime: { ...marketRegimeCompleted, data: oldData },
    })
    await expandMr(w2)
    expect(w2.text()).toContain('七-B、巨潮四象限·纯风格暴露')
    expect(w2.text()).toContain('该记录暂无四象限暴露数据')
    // 少 1 张四象限热力图（7 → 6）
    expect(w2.findAll('.mr-section .ca-chart').length).toBe(6)
  })

  it('点击重算 → 调 recomputeMarketRegime → 成功后显示完成提示', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    ;(recomputeMarketRegime as any).mockResolvedValue({
      status: 'completed', error: null, computed_at: '2026-09-27T12:00:00',
    })
    await mrBtns(w)[0].trigger('click')
    await flushPromises()
    expect(recomputeMarketRegime).toHaveBeenCalledWith(1)
    expect(getBacktestDetail).toHaveBeenCalledTimes(2)  // 详情重载
    expect(w.find('.mr-section .ca-msg').text()).toContain('重新计算完成')
  })

  it('重算抛错 → 显示失败提示', async () => {
    const w = await mountMr({ ...mockDetail, market_regime: marketRegimeCompleted })
    await expandMr(w)
    ;(recomputeMarketRegime as any).mockRejectedValue(new Error('boom'))
    await mrBtns(w)[0].trigger('click')
    await flushPromises()
    expect(w.find('.mr-section .ca-msg').text()).toContain('重新计算失败')
  })
})

describe('Backtest.vue — 综合评分时间因子', () => {
  function snapsN(n: number) {
    return Array.from({ length: n }, (_, i) => ({
      snap_date: `2021-01-${String((i % 28) + 1).padStart(2, '0')}`,
      total_value: 100000 + i, cash: 0, market_value: 100000 + i,
      daily_return: 0, cumulative_return: 0, benchmark_value: 3000,
    }))
  }

  it('评分卡显示样本时长与置信度（满 3 年为 100%）', async () => {
    const w = await mountDetail({
      ...mockDetail, snapshots: snapsN(800),
      strategy_evaluations: [{ strategy_id: 1, strategy_name: 'S1', total_return: 0.05 }],
    })
    const conf = w.find('.score-confidence')
    expect(conf.exists()).toBe(true)
    expect(conf.text()).toContain('样本时长')
    expect(conf.text()).toContain('置信度 100%')
  })

  it('相同指标下样本越短总分越低', async () => {
    const strat = [{ strategy_id: 1, strategy_name: 'S1', total_return: 0.05 }]
    const long = await mountDetail({ ...mockDetail, snapshots: snapsN(800), strategy_evaluations: strat })
    const short = await mountDetail({ ...mockDetail, snapshots: snapsN(200), strategy_evaluations: strat })
    const longTotal = Number(long.find('.score-total').text())
    const shortTotal = Number(short.find('.score-total').text())
    expect(longTotal).toBeGreaterThan(0)
    expect(shortTotal).toBeLessThan(longTotal)
    expect(short.find('.score-confidence').text()).toContain('不足 3 年')
  })
})

describe('Backtest.vue — 饼图描边色走 --chart-bg token', () => {
  it('扇区描边色取自 --chart-bg 而非 --card-bg', async () => {
    const { init } = await import('echarts')
    await mountDetail({ ...mockDetail, crisis_alpha: crisisAlphaCompleted })
    const options = (init as any).mock.results.map((r: any) => r.value.setOption.mock.calls[0][0])
    const pie = options.find((o: any) => o.series?.[0]?.type === 'pie')
    expect(pie).toBeTruthy()
    expect(pie.series[0].itemStyle.borderColor).toBe(CSS_VARS['--chart-bg'])
  })

  it('浅色 :root 中 --chart-bg 与 --card-bg 同值（描边在浅底上可见）', () => {
    const css = readFileSync('src/style.css', 'utf-8')
    const root = css.match(/:root\s*\{([\s\S]*?)\n\}/)![1]
    const pick = (n: string) => root.match(new RegExp(`${n}:\\s*([^;]+);`))![1].trim()
    expect(pick('--chart-bg')).toBe(pick('--card-bg'))
  })
})

describe('Backtest.vue — 门状态与采纳验收', () => {
  it('记录列表渲染门状态、详情渲染采纳验收并可切换口径', async () => {
    ;(getBacktestRecords as any).mockResolvedValue([
      { ...mockRecords[0], gate_status: 'rejected', gate_reasons: ['OOS 年化低于门槛'], is_oos_gate_enabled: true, evaluation_profile: 'absolute', oos_gate_min_ratio: 0.5 },
    ])
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      acceptance: {
        profile: 'absolute', pass: false,
        checks: [{ metric: 'annual_return', op: '>=', threshold: 0.08, value: 0.05, pass: false, label: '年化收益' }],
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    // 列表门状态徽章
    expect(w.text()).toContain('未达标')

    await w.findAll('button').find((b) => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    // 详情采纳验收块
    expect(w.text()).toContain('采纳验收')
    expect(w.text()).toContain('年化收益')

    // 切换口径 → 用 relative 重拉详情
    const relBtn = w.findAll('button').find((b) => b.text() === '相对收益')
    expect(relBtn).toBeTruthy()
    // 展开验收块（v-show 隐藏时按钮仍在 DOM，但为稳妥先展开）
    await w.findAll('.section-title').find((s) => s.text().includes('采纳验收'))!.trigger('click')
    await flushPromises()
    await relBtn!.trigger('click')
    await flushPromises()
    const calls = (getBacktestDetail as any).mock.calls
    expect(calls.some((c: any[]) => c[1] === 'relative')).toBe(true)
  })
})

describe('Backtest.vue — 持续性检验 section', () => {
  it('区块渲染判定横幅与分年度表', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      persistence: {
        status: 'completed',
        data: {
          status: 'completed', error: null,
          years: [
            { year: 2024, is_partial: false, nav_return: 0.6, max_drawdown: 0.08, sharpe: 2.5, calmar: 7.0, win_rate: 0.6, profit_factor: 1.9, turnover: 2.0, cost_ratio: 0.001, avg_position_utilization: 0.633, excess: { '000300.SH': 0.3 }, bench_returns: {} },
            { year: 2025, is_partial: false, nav_return: 0.3, max_drawdown: 0.2, sharpe: 1.0, calmar: 1.5, win_rate: 0.45, profit_factor: 1.2, turnover: 3.5, cost_ratio: 0.002, avg_position_utilization: 0.356, excess: { '000300.SH': 0.05 }, bench_returns: {} },
          ],
          rolling: { dates: ['2024-06-01'], strat_6m: [0.12], strat_12m: [0.08], bench_12m: [0.06] },
          benchmarks: [{ code: '000300.SH', name: '沪深300', is_main: true, available: true }],
          verdict: {
            level: 'alpha_decay', reasons: ['超额收敛', '风险恶化', '结构退化'], summary: '疑似阿尔法衰减', caveat: '结论供参考',
            signals: [
              { key: 'excess', label: '超额 vs 沪深300', detail: '2024 +30.00% → 2025 +5.00%', status: 'bad', word: '收敛' },
              { key: 'risk', label: '风险指标', detail: '夏普 2.50→1.00 · 卡玛 7.00→1.50 · 回撤 8.0%→20.0%', status: 'bad', word: '恶化' },
              { key: 'struct', label: '交易结构', detail: '胜率 60.0%→45.0% · 盈亏比 1.90→1.20 · 换手 2.00→3.50×', status: 'bad', word: '退化' },
            ],
            window_years: [2024, 2025],
          },
        },
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    const viewBtn = w.findAll('button').filter(b => b.text().includes('查看'))[0]
    await viewBtn.trigger('click')
    await flushPromises()
    const pHeader = w.findAll('.section-title').find(h => h.text().includes('持续性检验'))
    await pHeader!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('疑似阿尔法衰减')
    // 判定卡改为三行信号，带近两年实际数值与状态色语义
    expect(w.text()).toContain('超额 vs 沪深300')
    expect(w.text()).toContain('夏普 2.50→1.00')
    expect(w.text()).toContain('收敛')
    expect(w.text()).toContain('恶化')
    expect(w.text()).toContain('退化')
    expect(w.findAll('.p-signal.st-bad').length).toBe(3)
    expect(w.text()).toContain('分年度超额收益')
    expect(w.text()).toContain('沪深300')
    // 分年度指标矩阵：仓位利用率列（容量衰减视角）
    expect(w.text()).toContain('仓位利用率')
    expect(w.text()).toContain('63.3%')
    expect(w.text()).toContain('35.6%')
    expect(w.text()).toContain('固定金额上限或现金占比上升')

    // 箭头本身必须是可点热区（历史 bug：只有点标题文字才能折叠/展开）
    const pCaret = pHeader!.find('.ca-caret')
    await pCaret.trigger('click')
    await flushPromises()
    expect(w.find('.p-verdict').exists()).toBe(false)
    await pCaret.trigger('click')
    await flushPromises()
    expect(w.find('.p-verdict').exists()).toBe(true)
  })

  it('页内切换记录（A 展开 → 返回 → B）后滚动年化图重新初始化并换用新数据', async () => {
    // 回归点：pCollapsed 不随 openDetail 重置，详情 DOM 会重建；
    // 若只在「展开/重算」时 init 一次，页内切记录后容器在、实例无 → 图空白。
    const completed = [
      { ...mockRecords[0], id: 1, name: '回测A', status: 'completed' },
      { ...mockRecords[1], id: 2, name: '回测B', status: 'completed' },
    ]
    ;(getBacktestRecords as any).mockResolvedValue(completed)
    const payloadFor = (id: number) => ({
      status: 'completed',
      data: {
        status: 'completed', error: null, years: [],
        rolling: {
          dates: [id === 1 ? '2024-06-01' : '2025-06-01'],
          strat_6m: [0.1], strat_12m: [id === 1 ? 0.08 : 0.09], bench_12m: [0.06],
        },
        benchmarks: [{ code: '000300.SH', name: '沪深300', is_main: true, available: true }],
        verdict: { level: 'stable', reasons: [], summary: '稳定', caveat: '', signals: [], window_years: [] },
      },
    })
    ;(getBacktestDetail as any).mockImplementation((id: number) => Promise.resolve({
      ...mockDetail,
      record: { ...mockDetail.record, id, name: id === 1 ? '回测A' : '回测B' },
      persistence: payloadFor(id),
    }))

    const rollingInits = () => (echarts.init as any).mock.calls
      .map((c: any[], i: number) => ({ el: c[0], inst: (echarts.init as any).mock.results[i]?.value }))
      .filter((x: any) => x.el instanceof HTMLElement && (x.el as HTMLElement).style.height === '340px')

    const w = mount(Backtest)
    await flushPromises()
    // 打开 A 并展开持续性检验
    await w.findAll('button').filter(b => b.text().includes('查看'))[0].trigger('click')
    await flushPromises()
    await w.findAll('.section-title').find(h => h.text().includes('持续性检验'))!.trigger('click')
    await flushPromises()
    expect(rollingInits().length).toBe(1)
    expect(rollingInits()[0].inst.setOption.mock.calls.at(-1)[0].xAxis.data).toEqual(['2024-06-01'])

    // 页内返回列表（组件不卸载，pCollapsed 仍为展开）→ 打开 B
    await w.findAll('button').filter(b => b.text().includes('返回'))[0].trigger('click')
    await flushPromises()
    await w.findAll('button').filter(b => b.text().includes('查看'))[1].trigger('click')
    await flushPromises()

    expect(rollingInits().length).toBe(2)
    expect(rollingInits()[1].inst.setOption.mock.calls.at(-1)[0].xAxis.data).toEqual(['2025-06-01'])
    w.unmount()
  })

  it('判定基准选择器：默认主基准，切换后带 benchmark_code 重算', async () => {
    const payload = {
      status: 'completed',
      data: {
        status: 'completed', error: null,
        years: [
          { year: 2024, is_partial: false, trading_days: 242, nav_return: 0.6, max_drawdown: 0.08, sharpe: 2.5, calmar: 7.0, win_rate: 0.6, profit_factor: 1.9, turnover: 2.0, cost_ratio: 0.001, excess: { '000300.SH': 0.3, '399006.SZ': 0.2 }, bench_returns: {} },
          { year: 2025, is_partial: false, trading_days: 243, nav_return: 0.3, max_drawdown: 0.2, sharpe: 1.0, calmar: 1.5, win_rate: 0.45, profit_factor: 1.2, turnover: 3.5, cost_ratio: 0.002, excess: { '000300.SH': 0.05, '399006.SZ': 0.01 }, bench_returns: {} },
        ],
        rolling: { dates: ['2024-06-01'], strat_6m: [0.12], strat_12m: [0.08], bench_12m: [0.06] },
        benchmarks: [
          { code: '000300.SH', name: '沪深300', is_main: true, available: true },
          { code: '399006.SZ', name: '创业板指', is_main: false, available: true },
        ],
        verdict: {
          level: 'mixed', reasons: [], summary: '信号混合', caveat: '结论供参考',
          signals: [], window_years: [2024, 2025],
        },
      },
    }
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail, persistence: payload })
    ;(recomputePersistenceAnalysis as any).mockResolvedValue({ status: 'completed', error: null })
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail, persistence: payload })

    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').filter(b => b.text().includes('查看'))[0].trigger('click')
    await flushPromises()
    await w.findAll('.section-title').find(h => h.text().includes('持续性检验'))!.trigger('click')
    await flushPromises()

    const sel = w.find('.p-bench-pick select')
    expect(sel.exists()).toBe(true)
    expect((sel.element as HTMLSelectElement).value).toBe('000300.SH')
    expect(w.text()).toContain('创业板指')
    expect(w.text()).toContain('以上仅为窗口与数值描述')
    expect(w.text()).not.toContain('收益回落主要随风格')

    await sel.setValue('399006.SZ')
    await flushPromises()
    expect((recomputePersistenceAnalysis as any).mock.calls[0][0]).toBe(1)
    expect((recomputePersistenceAnalysis as any).mock.calls[0][1]).toBe('399006.SZ')
  })

  it('老 payload 无 benchmarks 字段时仍渲染基准下拉（兜底 6 只宽基）', async () => {
    const payload = {
      status: 'completed',
      data: {
        status: 'completed', error: null, years: [], rolling: null,
        verdict: { level: 'insufficient', reasons: [], summary: '样本不足', caveat: '', signals: [], window_years: [] },
      },
    }
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail, persistence: payload })

    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').filter(b => b.text().includes('查看'))[0].trigger('click')
    await flushPromises()
    await w.findAll('.section-title').find(h => h.text().includes('持续性检验'))!.trigger('click')
    await flushPromises()

    const sel = w.find('.p-bench-pick select')
    expect(sel.exists()).toBe(true)
    expect(sel.findAll('option').length).toBe(6)
    expect((sel.element as HTMLSelectElement).value).toBe('000300.SH')
  })

  it('自动计算进行中（running）：显示计算中并禁用重算按钮', async () => {
    // 回测完成即自动计算；计算中打开详情页时必须给出「计算中」而不是「未计算」
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      persistence: { status: 'running', error: null, computed_at: null, data: null },
    })

    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').filter(b => b.text().includes('查看'))[0].trigger('click')
    await flushPromises()
    await w.findAll('.section-title').find(h => h.text().includes('持续性检验'))!.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('持续性检验正在计算')
    expect(w.text()).not.toContain('未产出持续性检验')
    const busy = w.findAll('button').filter(b => b.text().includes('计算中'))
    expect(busy.length).toBeGreaterThan(0)
    expect(busy.every(b => (b.element as HTMLButtonElement).disabled)).toBe(true)
    expect((recomputePersistenceAnalysis as any).mock.calls.length).toBe(0)
    w.unmount() // 停掉「计算中」轮询定时器
  })

  it('计算失败（failed 且无历史结果）：显示原因并可重新计算', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      persistence: { status: 'failed', error: '主基准指数无数据（TQ 取数失败）', data: null },
    })

    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').filter(b => b.text().includes('查看'))[0].trigger('click')
    await flushPromises()
    await w.findAll('.section-title').find(h => h.text().includes('持续性检验'))!.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('持续性检验失败：主基准指数无数据（TQ 取数失败）')
    const btn = w.findAll('button').find(b => b.text().includes('重新计算'))!
    expect(btn.exists()).toBe(true)
    expect((btn.element as HTMLButtonElement).disabled).toBe(false)
  })

  it('重算期间按钮禁用：重复点击不重复计算', async () => {
    const payload = {
      status: 'completed',
      data: {
        status: 'completed', error: null, years: [], rolling: null,
        benchmarks: [{ code: '000300.SH', name: '沪深300', is_main: true, available: true }],
        verdict: { level: 'stable', reasons: [], summary: '稳定', caveat: '', signals: [], window_years: [] },
      },
    }
    ;(getBacktestDetail as any).mockResolvedValue({ ...mockDetail, persistence: payload })
    let release: any
    ;(recomputePersistenceAnalysis as any).mockImplementation(
      () => new Promise((r) => { release = r }))

    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').filter(b => b.text().includes('查看'))[0].trigger('click')
    await flushPromises()
    await w.findAll('.section-title').find(h => h.text().includes('持续性检验'))!.trigger('click')
    await flushPromises()

    const btn = () => w.findAll('button').find(b => /重新计算|计算中/.test(b.text()))!
    await btn().trigger('click')
    await flushPromises()
    expect((btn().element as HTMLButtonElement).disabled).toBe(true)
    await btn().trigger('click') // 禁用态/守卫下第二次点击不得再发请求
    await flushPromises()
    expect((recomputePersistenceAnalysis as any).mock.calls.length).toBe(1)

    release({ status: 'completed', error: null })
    await flushPromises()
    expect((btn().element as HTMLButtonElement).disabled).toBe(false)
  })
})

describe('Backtest.vue — 年化换手显示口径', () => {
  it('整体表现指标：年化换手显示 ×/年 单位（避免被误读为百分比）', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      evaluations: { ...mockDetail.evaluations, annual_turnover: 34.73 },
      strategy_evaluations: [{ strategy_id: 1, strategy_name: '唯一策略', total_return: 0.05 }],
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const rows = w.findAll('.portfolio-card .metric-row')
    const rowValue = (label: string) =>
      rows.find(r => r.find('.metric-label').text() === label)!.find('span:last-child').text()
    expect(rowValue('年化换手率（双边）')).toBe('34.73×/年')
  })
})

describe('Backtest.vue — 详情页同步自选（1.3.1）', () => {
  it('详情页头部有[同步持仓股到通达信自选]按钮，prompt 确认后调 sendUserBlock（codes 来自交易明细去重）', async () => {
    ;(sendUserBlock as any).mockResolvedValue({ block_code: '创懿回测', count: 1 })
    const alertMock = vi.fn()
    vi.stubGlobal('prompt', vi.fn(() => '创懿回测'))
    vi.stubGlobal('alert', alertMock)
    // mockDetail.trades 两条都是 000001.SZ → 去重后 1 只
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const btn = w.findAll('button').find(b => b.text().includes('同步持仓股到通达信自选'))
    expect(btn).toBeTruthy()
    await btn!.trigger('click')
    await flushPromises()

    expect(prompt).toHaveBeenCalledWith('通达信自选板块名', '创懿回测')
    expect(sendUserBlock).toHaveBeenCalledWith({
      block_code: deriveBlockCode('创懿回测'), block_name: '创懿回测', stock_codes: ['000001.SZ'], mode: 'replace',
    })
    expect(alertMock).toHaveBeenCalledWith(expect.stringContaining('已写入 1 只'))
    vi.unstubAllGlobals()
  })

  it('prompt 取消 → 不调用 sendUserBlock', async () => {
    vi.stubGlobal('prompt', () => null)
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    await w.findAll('button').find(b => b.text().includes('同步持仓股到通达信自选'))!.trigger('click')
    await flushPromises()

    expect(sendUserBlock).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('交易明细为空 → 按钮禁用', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail, trades: [] })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const btn = w.findAll('button').find(b => b.text().includes('同步持仓股到通达信自选'))!
    expect((btn.element as HTMLButtonElement).disabled).toBe(true)
  })

  it('末期快照带 positions → 同步用期末真实持仓（剔除已清仓），不再用成交去重', async () => {
    ;(sendUserBlock as any).mockResolvedValue({ block_code: '创懿回测', count: 2 })
    vi.stubGlobal('prompt', vi.fn(() => '创懿回测'))
    vi.stubGlobal('alert', vi.fn())
    const snaps = [
      { snap_date: '2026-07-01', total_value: 100 },
      {
        snap_date: '2026-07-31', total_value: 110,
        positions: [
          { stock_code: '600000.SH', quantity: 100 },
          { stock_code: '000001.SZ', quantity: 0 },   // 已清仓，必须剔除
          { stock_code: '300750.SZ', quantity: 200 },
        ],
      },
    ]
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail, snapshots: snaps })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    await w.findAll('button').find(b => b.text().includes('同步持仓股到通达信自选'))!.trigger('click')
    await flushPromises()

    expect(sendUserBlock).toHaveBeenCalledWith({
      block_code: deriveBlockCode('创懿回测'), block_name: '创懿回测',
      stock_codes: ['600000.SH', '300750.SZ'], mode: 'replace',
    })
    vi.unstubAllGlobals()
  })

  it('详情页显示时点股票池口径（开 + 段数；PIT 之前的记录显示未记录）', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      pool_timeline: {
        version: 'pool_timeline_v1', enabled: true,
        digest: 'abcdef1234567890', interval_count: 12,
        source: 'run_override',
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const tag = w.find('[data-test="pool-pit-tag"]')
    expect(tag.exists()).toBe(true)
    // 老记录快照没有 quality 键：段数照常显示，但口径按「未知」标注
    expect(tag.text()).toContain('时点股票池 开（12 段')
    expect(tag.text()).toContain('口径未知')
  })

  it('PIT 开但无历史成分区间时标注「等同旧口径」', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      pool_timeline: {
        version: 'pool_timeline_v1', enabled: true, digest: null,
        interval_count: 0, source: 'run_override', coverage_from: null,
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const tag = w.find('[data-test="pool-pit-tag"]')
    expect(tag.text()).toContain('无历史成分，等同旧口径')
    expect(tag.classes()).toContain('caliber-old')
  })

  it('PIT 仅纳入日口径时在标签上标注', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      pool_timeline: {
        version: 'pool_timeline_v1', enabled: true, digest: 'abcdef12',
        interval_count: 332, source: 'portfolio', quality: 'in_date_only',
        coverage_from: null,
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    expect(w.find('[data-test="pool-pit-tag"]').text()).toContain('仅纳入日')
  })

  it('PIT complete 口径显式标注「完整区间」', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      pool_timeline: {
        version: 'pool_timeline_v1', enabled: true, digest: 'abcdef12',
        interval_count: 120, source: 'portfolio', quality: 'complete',
        coverage_from: null,
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const text = w.find('[data-test="pool-pit-tag"]').text()
    expect(text).toContain('完整区间')
    expect(text).not.toContain('口径未知')
  })

  it('PIT 月末快照推算口径单独可见（不并进「口径未知」）', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      pool_timeline: {
        version: 'pool_timeline_v1', enabled: true, digest: 'abcdef12',
        interval_count: 96, source: 'portfolio', quality: 'month_end_snapshot',
        coverage_from: null,
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const text = w.find('[data-test="pool-pit-tag"]').text()
    expect(text).toContain('月末快照推算（调样日存在时滞）')
    expect(text).not.toContain('口径未知')
  })

  it('PIT 口径未知（quality 与 note 都给不出线索）不与完整区间混同', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      pool_timeline: {
        version: 'pool_timeline_v1', enabled: true, digest: 'abcdef12',
        interval_count: 96, source: 'portfolio', quality: 'unknown',
        coverage_from: null,
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    const text = w.find('[data-test="pool-pit-tag"]').text()
    expect(text).toContain('口径未知')
    expect(text).not.toContain('完整区间')
  })

  it('列表显示 PIT 标记（开/未生效/关/未记录四态）', async () => {
    ;(getBacktestRecords as any).mockResolvedValue([
      { ...mockRecords[0], id: 9001, pool_pit: { enabled: true, interval_count: 12, source: 'run_override' } },
      // 已开启但时间线为空：引擎全程 fail-open，实际未生效（2026-12-22 新增态）
      { ...mockRecords[0], id: 9004, pool_pit: { enabled: true, interval_count: 0, source: 'portfolio' } },
      { ...mockRecords[0], id: 9002, pool_pit: { enabled: false, interval_count: 0, source: null } },
      { ...mockRecords[0], id: 9003, pool_pit: null },
    ])
    const w = mount(Backtest)
    await flushPromises()

    const rowOf = (id: number) =>
      w.findAll('tbody tr').find((r) => r.text().includes(`#${id}`))!
    expect(rowOf(9001).text()).toContain('PIT 开')
    expect(rowOf(9004).text()).toContain('PIT 未生效')
    expect(rowOf(9002).text()).toContain('PIT 关')
    expect(rowOf(9003).text()).toContain('—')
  })

  it('PDF 接口返回 JSON 错误体时提示原因，不把错误体当 PDF 下载', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: async () => ({ code: 503, message: '未找到 Microsoft Edge / Google Chrome' }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const alertFn = vi.fn()
    vi.stubGlobal('alert', alertFn)
    ;(getBacktestDetail as any).mockResolvedValueOnce({ ...mockDetail })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    await w.findAll('button').find(b => b.text().includes('导出 PDF'))!.trigger('click')
    await flushPromises()

    expect(alertFn).toHaveBeenCalledWith('未找到 Microsoft Edge / Google Chrome')
    vi.unstubAllGlobals()
  })

  it('回测未完成 → 导出入口禁用并提示（不生成空壳报告）', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      record: { ...mockDetail.record, status: 'running' },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('导出不可用（回测进行中）')
    expect(w.findAll('a').some((a) => a.text().includes('导出 HTML 报告'))).toBe(false)
  })
})

describe('Backtest.vue — 成本与单笔仓位滑点口径', () => {
  const ccBase = {
    explicit: {
      total_cost: 1234.5, commission: 1000, stamp_duty: 200, transfer_fee: 34.5,
      turnover: 2_000_000, cost_bps: 6.17, avg_equity: 1_000_000,
      cost_to_avg_equity: 0.001234, net_profit: 50_000, gross_profit: 51_234.5,
      cost_drag_ratio: 0.0241,
    },
    capacity: {
      trades_count: 50, max_trade_amount: 120_000, max_trade_pct_equity: 0.12,
      max_amount_trade_pct_equity: 0.044,
      avg_trade_pct_equity: 0.02, large_trade_threshold_pct: 0.02,
      large_trade_count: 12, large_trade_amount_ratio: 0.45, pressure_level: '高',
    },
  }

  it('有参考价：展示「实现滑点」、与配置差值、覆盖率与缺失说明', async () => {
    const w = await mountDetail({
      ...mockDetail,
      cost_capacity: {
        ...ccBase,
        slippage: {
          source: 'ref_price', comparable_to_configured: true,
          configured_bps: 10, realized_slippage_bps: 12.5,
          realized_deviation_bps: 12.5, excess_bps: 2.5,
          matched_trades: 40, trades_count: 50, ref_price_missing: 10,
        },
      },
    })
    const text = w.text()
    expect(text).toContain('实现滑点（成交额加权）')
    expect(text).toContain('成交价 vs 滑点前开盘价')
    expect(text).toContain('按成交额加权')
    expect(text).toContain('与配置差值')
    expect(text).toContain('12.50 bps')
    expect(text).toContain('2.50 bps')
    expect(text).toContain('40 / 50 笔')
    expect(text).toContain('其余 10 笔无参考价')
    expect(text).toContain('净收益 = 期末总资产 − 初始本金 + 累计出金')
    expect(text).toContain('逐笔等权')
    expect(text).not.toContain('历史记录无参考价')
    w.unmount()
  })

  it('成本拖累占比：展示累计出金回加与出金次数', async () => {
    const w = await mountDetail({
      ...mockDetail,
      cost_capacity: {
        ...ccBase,
        explicit: {
          ...ccBase.explicit,
          initial_capital: 1_000_000,
          total_withdraw: 5_000,
          withdraw_events: 2,
        },
        slippage: {
          source: 'ref_price', comparable_to_configured: true,
          configured_bps: 10, realized_slippage_bps: 12.5,
          realized_deviation_bps: 12.5, excess_bps: 2.5,
          matched_trades: 50, trades_count: 50, ref_price_missing: 0,
        },
      },
    })
    const text = w.text()
    expect(text).toContain('已回加累计出金')
    expect(text).toContain('equity_cap 出金 2 次')
    expect(text).toContain('日均总资产（平均权益）')
    expect(text).toContain('成本 / 日均总资产')
    w.unmount()
  })

  it('成交假设审计：滑点均值标注逐笔等权并展示口径说明', async () => {
    const w = await mountDetail({
      ...mockDetail,
      execution_audit: {
        fills: 2, defer_events: 0, defer_rate: 0,
        price_limit_defer: 0, no_market_data_defer: 0, volume_cap_defer: 0,
        limit_not_filled: 0, volume_cap_shrink: 0, volume_reduction_ratio: 0,
        amount_cap_hits: 0, amount_cap_hit_rate: 0, single_open_budget_hits: 0,
        pending_order_expired: 0, slippage_avg_bps: 12.34,
        slippage_median_bps: 10, slippage_p95_bps: 20,
        slippage_caliber_note: '此处平均/中位/P95 滑点为逐笔等权（每笔成交权重相同，不按成交额加权）',
        open_gap_histogram: { labels: [], counts: [], samples: 0, mean: null },
      },
    })
    expect(w.text()).toContain('平均（逐笔等权）')
    expect(w.find('[data-test="execution-slippage-note"]').text()).toContain('逐笔等权')
    w.unmount()
  })

  it('无参考价：保持「相对收盘偏离」并提示不可与配置滑点比较', async () => {
    const w = await mountDetail({
      ...mockDetail,
      cost_capacity: {
        ...ccBase,
        slippage: {
          source: 'implied_close', comparable_to_configured: false,
          configured_bps: 10, realized_slippage_bps: null,
          realized_deviation_bps: -26.12, matched_trades: 8,
          trades_count: 8, ref_price_missing: 0,
        },
      },
    })
    const text = w.text()
    expect(text).toContain('相对收盘偏离')
    expect(text).not.toContain('成交价 vs 滑点前开盘价')
    expect(text).toContain('-26.12 bps')
    expect(text).toContain('历史记录无参考价，不可与配置滑点比较')
    w.unmount()
  })
})

describe('Backtest.vue — N3 信号回放摘要排版', () => {
  const replayPayload = (overrides: Record<string, any> = {}) => ({
    portfolio_strategy_id: 3,
    portfolio_name: '创懿全量股池',
    start_date: '2026-11-05',
    end_date: '2026-12-05',
    dividend_mode: 'exact',
    session_id: null,
    rows: [],
    summary: {
      signal_bars: 63,
      signals: 63,
      by_date: [
        { date: '2026-11-09', count: 16 },
        { date: '2026-11-16', count: 10 },
      ],
      by_strategy: {},
      by_stock: [
        { stock_code: '002050.SZ', count: 2 },
        { stock_code: '300286.SZ', count: 2 },
      ],
    },
    comparison: null,
    warnings: [],
    ...overrides,
  })

  async function openAndRun(w: any) {
    const replayBtn = w.findAll('button').find((b: any) => b.text() === '信号回放')!
    await replayBtn.trigger('click')
    await flushPromises()
    const combo = w.findAll('select').find(
      (s: any) => s.findAll('option').some((o: any) => o.text() === '稳健组合'))!
    await combo.setValue('1')
    const runBtn = w.findAll('button').find((b: any) => b.text() === '开始回放')!
    await runBtn.trigger('click')
    await flushPromises()
  }

  it('按日分布/按股票渲染为对齐统计块，键与值分列不粘连', async () => {
    ;(replaySignals as any).mockResolvedValue(replayPayload())
    const w = mount(Backtest)
    await flushPromises()
    await openAndRun(w)

    const summary = w.find('.replay-summary')
    expect(summary.exists()).toBe(true)
    expect(summary.findAll('.rs-label').length).toBe(6)
    expect(summary.findAll('.rs-chip').length).toBe(4)
    const firstChip = summary.findAll('.rs-chip')[0]
    expect(firstChip.find('.rs-key').text()).toBe('2026-11-09')
    expect(firstChip.find('.rs-val').text()).toBe('16')
    const stockChip = summary.findAll('.rs-chip')[2]
    expect(stockChip.find('.rs-code').text()).toBe('002050.SZ')
    expect(stockChip.find('.rs-val').text()).toBe('2')
    expect(summary.text()).toContain('63')
    w.unmount()
  })

  it('分布为空时显示占位符，不渲染统计块', async () => {
    ;(replaySignals as any).mockResolvedValue(replayPayload({
      summary: {
        signal_bars: 0, signals: 0,
        by_date: [], by_strategy: {}, by_stock: [],
      },
    }))
    const w = mount(Backtest)
    await flushPromises()
    await openAndRun(w)

    const summary = w.find('.replay-summary')
    expect(summary.findAll('.rs-chip').length).toBe(0)
    expect(summary.findAll('.rs-empty').length).toBe(2)
    w.unmount()
  })
})

describe('Backtest.vue — 口径标记与资金池折叠', () => {
  async function openDetail(w: any) {
    await flushPromises()
    const btn = w.findAll('button').find((b: any) => b.text().includes('查看'))!
    await btn.trigger('click')
    await flushPromises()
  }

  it('旧口径三维度任一为旧即提示，并写明哪几项旧', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      capacity_model_version: 'v1',
      liquidity_caliber: 'same_day_bar',
      slippage_caliber: 'prev5d_avg',
    })
    const w = mount(Backtest)
    await openDetail(w)
    const warn = w.find('[data-test="caliber-mix-warn"]')
    expect(warn.exists()).toBe(true)
    expect(warn.text()).toContain('容量模型 v1')
    expect(warn.text()).toContain('流动性旧')
    expect(warn.text()).not.toContain('滑点旧')
    expect(warn.text()).toContain('需可比请用「前5日均量」口径重跑')
    w.unmount()
  })

  it('三维度全为新时不显示混比警告', async () => {
    ;(getBacktestDetail as any).mockResolvedValue({
      ...mockDetail,
      capacity_model_version: 'v3-sqrt-p0.5%/1%-5d1.5%/2%-k0.1-b0-cap5%-calprev5d_avg-ttl3d',
      liquidity_caliber: 'prev5d_avg',
      slippage_caliber: 'prev5d_avg',
    })
    const w = mount(Backtest)
    await openDetail(w)
    expect(w.find('[data-test="caliber-mix-warn"]').exists()).toBe(false)
    expect(w.text()).not.toContain('固定单笔上限')
    w.unmount()
  })

  it('资金池专题默认折叠，点击展开后显示三块只读内容', async () => {
    const w = mount(Backtest)
    await openDetail(w)
    const toggle = w.find('[data-test="capital-pool-toggle"]')
    expect(toggle.exists()).toBe(true)
    expect(w.text()).not.toContain('💰 资金池额度推导（只读）')
    await toggle.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('💰 资金池额度推导（只读）')
    expect(w.text()).toContain('🧮 资金池评估补充（只读）')
    expect(w.text()).toContain('🔁 门控释放/召回时间轴（只读）')
    w.unmount()
  })

  it('分钟级提示仅在存在分钟周期策略时显示', async () => {
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '分钟组合', strategies: [{ id: 1, name: 's', period: '30m' }] },
    ])
    const w = mount(Backtest)
    await flushPromises()
    expect(w.find('[data-test="minute-parity-note"]').exists()).toBe(true)
    expect(w.text()).toContain('回测 ≠ 实盘')
    expect(w.text()).toContain('离线实测')
    w.unmount()
  })

  it('纯日线策略不显示分钟级提示', async () => {
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '日线组合', strategies: [{ id: 1, name: 's', period: '1d' }] },
    ])
    const w = mount(Backtest)
    await flushPromises()
    expect(w.find('[data-test="minute-parity-note"]').exists()).toBe(false)
    w.unmount()
  })

  it('发起弹窗内：所选组合含分钟策略时显示口径提示', async () => {
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '分钟组合', strategies: [{ id: 1, name: 's', period: '30m' }] },
    ])
    const w = mount(Backtest)
    await flushPromises()
    expect(w.find('[data-test="minute-parity-note-form"]').exists()).toBe(false)
    await w.find('button.btn-primary').trigger('click')  // +发起回测
    const note = w.find('[data-test="minute-parity-note-form"]')
    expect(note.exists()).toBe(true)
    expect(note.text()).toContain('本次回测结果 ≠ 实盘')
    expect(note.text()).toContain('180s')
    w.unmount()
  })

  it('发起弹窗内：所选组合为日线周期时不显示口径提示', async () => {
    ;(getPortfolios as any).mockResolvedValue([
      { id: 1, name: '日线组合', strategies: [{ id: 1, name: 's', period: '1d' }] },
    ])
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    expect(w.find('[data-test="minute-parity-note-form"]').exists()).toBe(false)
    w.unmount()
  })

  it('参与率区与配置指南均给出使用方式（reject + 单笔上限填 0）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    const howto = w.find('[data-field="participation-howto"]')
    expect(howto.exists()).toBe(true)
    expect(howto.text()).toContain('每日参与率选「开」')
    expect(howto.text()).toContain('reject')
    expect(howto.text()).toContain('单笔上限」填 0')
    await w.find('[data-field="backtest-guide-toggle"]').trigger('click')
    expect(w.text()).toContain('使用方式（每日参与率 + 分钟容量派生单笔）')
    expect(w.text()).toContain('二选一、不并行')
    w.unmount()
  })

  it('配置指南含「五、分钟级周期口径」章节', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('[data-field="backtest-guide-toggle"]').trigger('click')
    expect(w.text()).toContain('五、分钟级（日线以下）周期口径')
    expect(w.text()).toContain('7.2% 买单')
    w.unmount()
  })
})

describe('Backtest.vue — P1-P4 风险收益诊断', () => {
  it('渲染双口径、回撤归因、勾稽、名额漏斗与成交审计', async () => {
    const w = await mountDetail({
      ...mockDetail,
      capital_caliber: {
        max_holdings: 20, per_order_cap: 600000, capacity: 12000000,
        seg_start: '2026-07-02', capacity_active: true,
        nav: { total_return: 0.1, annual_return: 0.2, max_drawdown: 0.02,
          sharpe_ratio: 1.2, calmar_ratio: 2, absolute_pnl: 10000,
          annual_absolute_pnl: 20000 },
        capacity_metrics: { total_return: 0.3, annual_return: 0.5963,
          max_drawdown: 0.0928, sharpe_ratio: 1.1, calmar_ratio: 3,
          absolute_pnl: 10000, annual_absolute_pnl: 20000 },
        series: [
          { date: '2026-07-01', nav: 100000, capacity_nav: 100000,
            capacity_utilization: 0.5, holdings: 10 },
          { date: '2026-07-02', nav: 101000, capacity_nav: 101000,
            capacity_utilization: 0.4, holdings: 12 },
        ],
        yearly: [{ year: 2026, trading_days: 2, nav_return: 0.01,
          capacity_return: 0.01, nav_max_drawdown: 0.01,
          capacity_max_drawdown: 0.02, capacity_pnl: 1000,
          avg_capacity_utilization: 0.45, avg_holdings: 11 }],
      },
      drawdown_episodes: [{
        peak_date: '2026-07-02', trough_date: '2026-07-03', recovery_date: null,
        depth: 0.02, absolute_pnl: -2000, duration_days: 1, recovery_days: null,
        contributors: [{ key: '000001.SZ', realized_pnl: -500, sell_count: 1 }],
        strategy_contributors: [{ key: 1, realized_pnl: -500 }],
      }],
      reconciliation: {
        status: 'error',
        checks: [{ key: 'nav_identity', label: '净值 = 现金 + 持仓市值',
          passed: false, max_error: 0.1, tolerance: 0.05, samples: 3,
          severity: 'error', note: '测试异常' },
        { key: 'cash_flow', label: '现金变化 = 成交净现金流',
          passed: false, max_error: 26278.3, tolerance: 0.05, samples: 2,
          severity: 'warning', note: '外部现金流重点复核' }],
      },
      signal_funnel: {
        candidates: 18, allocated: 10, slot_rejected: 8, open_fills: 9,
        allocation_rate: 10 / 18, fill_rate: 0.9, blocked_by_gate: [],
        counterfactuals: {
          rejected_samples: 8,
          overall: { 5: { n: 8, mean: 0.01, median: 0.008, win_rate: 0.625 } },
          by_gate: {},
        },
      },
      execution_audit: {
        fills: 2, defer_events: 1, defer_rate: 1 / 3,
        price_limit_defer: 1, no_market_data_defer: 0, volume_cap_defer: 0,
        limit_not_filled: 0, volume_cap_shrink: 1, volume_reduction_ratio: 0.25,
        amount_cap_hits: 1, amount_cap_hit_rate: 0.5, pending_order_expired: 0,
        open_gap_histogram: { labels: ['≤-5%', '-5~-2%', '-2~0%', '0~2%', '2~5%', '≥5%'],
          counts: [0, 0, 0, 2, 0, 0], samples: 2, mean: 0.01 },
      },
      cost_capacity: {
        explicit: { total_cost: 0 }, capacity: {},
        slippage: { comparable_to_configured: false },
      },
    })

    for (const testId of ['capital-caliber-title', 'capital-caliber-chart',
      'drawdown-episodes-title', 'reconciliation-title',
      'signal-funnel-title', 'execution-audit-title']) {
      expect(w.find(`[data-test="${testId}"]`).exists()).toBe(true)
    }
    expect(w.text()).toContain('59.63%')
    expect(w.text()).toContain('1,200 万')
    expect(w.text()).toContain('FIFO 已实现盈亏')
    expect(w.text()).toContain('55.56%')
    expect(w.text()).toContain('62.50%')
    expect(w.text()).toContain('不可用于检验配置滑点')
    expect(w.text()).toContain('重点复核')
    expect(w.html()).toContain('color: var(--red)')
    expect(w.html()).toContain('color: var(--gold)')
    w.unmount()
  })

  it('双口径表同区间列 + 容量公式文案 + 封顶前利用率留空', async () => {
    const w = await mountDetail({
      ...mockDetail,
      capital_caliber: {
        max_holdings: 20, portfolio_max_holdings: 30, per_order_cap: 600000,
        capacity: 12000000, seg_start: '2026-07-02', capacity_active: true,
        capacity_note: '有效名额 20（组合上限 30 只与策略 20 仓取严）× 单仓 60.00 万 = 1200.00 万',
        nav: { total_return: 0.3324, annual_return: 0.2987, max_drawdown: 0.0255,
          sharpe_ratio: 4.23, calmar_ratio: 11.7, absolute_pnl: 3988000,
          annual_absolute_pnl: 900000 },
        nav_full: { total_return: 261.2, annual_return: 0.4922, max_drawdown: 0.0632,
          sharpe_ratio: 4.34, calmar_ratio: 5.78, absolute_pnl: 31000000,
          annual_absolute_pnl: 2400000 },
        capacity_metrics: { total_return: 3.359, annual_return: 0.6011,
          max_drawdown: 0.0805, sharpe_ratio: 3.7, calmar_ratio: 7.4,
          absolute_pnl: 4000000, annual_absolute_pnl: 950000 },
        series: [
          { date: '2026-07-01', nav: 12000000, capacity_nav: 12000000,
            capacity_utilization: 1, holdings: 20 },
          { date: '2026-07-02', nav: 12100000, capacity_nav: 12100000,
            capacity_utilization: 0.9, holdings: 19 },
        ],
        yearly: [
          { year: 2025, trading_days: 2, nav_return: 0.01, capacity_return: null,
            nav_max_drawdown: 0.01, capacity_max_drawdown: null,
            capacity_pnl: null, avg_capacity_utilization: null, avg_holdings: 11 },
          { year: 2026, trading_days: 2, nav_return: 0.02, capacity_return: 0.05,
            nav_max_drawdown: 0.01, capacity_max_drawdown: 0.02,
            capacity_pnl: 1000, avg_capacity_utilization: 0.45,
            avg_holdings: 19, capacity_partial: true },
        ],
      },
    })
    expect(w.text()).toContain('净值口径（全期）')
    expect(w.text()).toContain('净值口径（同区间）')
    expect(w.text()).toContain('组合上限 30 只与策略 20 仓取严')
    // 封顶未生效的年份利用率留空，不给伪低值
    expect(w.text()).toContain('（部分）')
    const rows = w.findAll('table').find(t => t.text().includes('容量利用率'))!
    const cells = rows.findAll('tbody tr')[0].findAll('td')
    expect(cells[cells.length - 2].text()).toBe('—')
    w.unmount()
  })

  it('漏斗跨口径时停用名额→成交率并提示', async () => {
    const w = await mountDetail({
      ...mockDetail,
      signal_funnel: {
        candidates: 9, allocated: 5, slot_rejected: 2, open_fills: 6,
        allocation_rate: 5 / 9, fill_rate: null, fill_rate_scope_mismatch: true,
        blocked_by_gate: [],
        counterfactuals: {
          rejected_samples: 40, effective_samples: 12, overlap_skipped: 28,
          baseline: 'next_open',
          overall: { 5: { n: 12, mean: 0.01, median: 0.008, win_rate: 0.5 } },
          by_gate: {},
        },
      },
    })
    expect(w.text()).toContain('已停用')
    expect(w.text()).toContain('去重后有效 12 条')
    expect(w.text()).toContain('决策日之后第一个交易日的开盘价')
    w.unmount()
  })
})

describe('Backtest.vue — 持续性检验基准名称兜底', () => {
  it('payload 里 name 存成代码时，判定基准与超额收益表头都显示上证50', async () => {
    ;(getBacktestDetail as any).mockResolvedValueOnce({
      ...mockDetail,
      persistence: {
        status: 'completed',
        computed_at: '2026-12-10T10:00:00',
        skipped_benchmarks: [],
        data: {
          benchmarks: [
            { code: '000016.SH', name: '000016.SH', is_main: true, available: true },
            { code: '000300.SH', name: '沪深300', is_main: false, available: true },
            { code: '000688.SH', name: '科创50', is_main: false, available: true },
          ],
          years: [],
          verdict: { level: 'insufficient', reasons: ['样本不足'], signals: [], window_years: [], caveat: '' },
          rolling: { dates: [], strat_6m: [], strat_12m: [], bench_12m: [] },
        },
      },
    })
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('查看'))!.trigger('click')
    await flushPromises()
    const header = w.findAll('.ca-header').find(el => el.text().includes('持续性检验'))!
    await header.trigger('click')
    await flushPromises()
    const text = w.text()
    expect(text).toContain('上证50（000016.SH）')
    expect(text).toContain('上证50')
    expect(text).not.toContain('000016.SH（000016.SH）')
    w.unmount()
  })
})

describe('Backtest.vue — 多组合回测', () => {
  it('提交携带 PIT 三档与基础参数覆盖，成功后提示完成而非误报失败', async () => {
    ;(runMultiBacktest as any).mockResolvedValue({
      run_group_id: 77,
      records: [{ portfolio_strategy_id: 1, record_id: 11, trades_count: 0, snapshots_count: 1 }],
      aggregate: null,
    })
    ;(listBacktestRunGroups as any).mockResolvedValue([])
    const w = mount(Backtest)
    await flushPromises()

    await w.findAll('button').find(b => b.text().includes('多组合回测'))!.trigger('click')
    const form = w.find('[data-test="multi-bt-form"]')
    expect(form.exists()).toBe(true)

    await form.find('[data-field="multi_start"]').setValue('2026-07-01')
    await form.find('[data-field="multi_end"]').setValue('2026-07-31')
    await form.find('[data-field="multi_name"]').setValue('MULTI_BT')
    const boxes = form.findAll('input[data-field="multi_portfolio"]')
    expect(boxes.length).toBe(2)
    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    await form.find('select[data-field="multi_pool_pit_enabled"]').setValue('off')
    await form.find('select[data-field="multi_dividend_mode"]').setValue('front')
    await form.find('select[data-field="multi_evaluation_profile"]').setValue('relative')
    await form.find('select[data-field="multi_execution_profile"]').setValue('realistic')
    await form.find('select[data-field="multi_capacity_model"]').setValue('sqrt')
    await form.find('select[data-field="multi_capacity_impact_k"]').setValue('0.2')
    await form.find('select[data-field="multi_liquidity_caliber"]').setValue('prev5d_avg')
    await form.find('select[data-field="multi_slippage_caliber"]').setValue('prev5d_avg')
    await form.find('select[data-field="multi_market_gate_enabled"]').setValue('true')
    await form.find('input[data-field="multi_limit_fill_enabled"]').setValue(true)

    await form.findAll('button').find(b => b.text().includes('运行多组合回测'))!.trigger('click')
    await flushPromises()

    expect(runMultiBacktest).toHaveBeenCalledTimes(1)
    const arg = (runMultiBacktest as any).mock.calls[0][0]
    expect(arg.portfolio_strategy_ids).toEqual([1, 2])
    expect(arg.name).toBe('MULTI_BT')
    expect(arg.start_date).toBe('2026-07-01')
    expect(arg.end_date).toBe('2026-07-31')
    expect(arg.dividend_mode).toBe('front')
    expect(arg.evaluation_profile).toBe('relative')
    expect(arg.pool_pit_enabled).toBe(false)
    expect(arg.execution_profile).toBe('realistic')
    expect(arg.capacity_model).toBe('sqrt')
    expect(arg.capacity_impact_k).toBe(0.2)
    expect(arg.liquidity_caliber).toBe('prev5d_avg')
    expect(arg.slippage_caliber).toBe('prev5d_avg')
    expect(arg.market_gate_enabled).toBe(true)
    expect(arg.limit_fill_enabled).toBe(true)

    const msg = w.find('[data-test="multi-bt-msg"]').text()
    expect(msg).toContain('多组合回测完成')
    expect(msg).toContain('run-group #77')
    expect(msg).not.toContain('失败')
    w.unmount()
  })

  it('PIT 选择开启/默认时分别传 true 与省略字段', async () => {
    ;(runMultiBacktest as any).mockResolvedValue({
      run_group_id: 78, records: [], aggregate: null, canceled: true,
    })
    ;(listBacktestRunGroups as any).mockResolvedValue([])
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('多组合回测'))!.trigger('click')
    const form = w.find('[data-test="multi-bt-form"]')
    await form.find('[data-field="multi_start"]').setValue('2026-07-01')
    await form.find('[data-field="multi_end"]').setValue('2026-07-31')
    const boxes = form.findAll('input[data-field="multi_portfolio"]')
    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    await form.find('select[data-field="multi_pool_pit_enabled"]').setValue('on')
    await form.findAll('button').find(b => b.text().includes('运行多组合回测'))!.trigger('click')
    await flushPromises()
    expect((runMultiBacktest as any).mock.calls[0][0].pool_pit_enabled).toBe(true)
    // 后台取消：提示已取消而非失败
    expect(w.find('[data-test="multi-bt-msg"]').text()).toContain('已取消')

    ;(runMultiBacktest as any).mockClear()
    ;(runMultiBacktest as any).mockResolvedValue({
      run_group_id: 79, records: [], aggregate: null,
    })
    await form.find('select[data-field="multi_pool_pit_enabled"]').setValue('')
    await form.findAll('button').find(b => b.text().includes('运行多组合回测'))!.trigger('click')
    await flushPromises()
    expect('pool_pit_enabled' in (runMultiBacktest as any).mock.calls[0][0]).toBe(false)
    w.unmount()
  })

  it('展开运行组聚合 → 渲染合计净值与成员净值多曲线叠加图', async () => {
    const agg = {
      portfolio_count: 2,
      initial_capital: '300000',
      final_value: '320000',
      total_return: 0.0667,
      series: [
        { date: '2026-07-01', total_value: '300000' },
        { date: '2026-07-02', total_value: '320000' },
      ],
      portfolios: [
        {
          portfolio_strategy_id: 1, initial_capital: '100000',
          final_value: '110000', trades_count: 2, snapshots_count: 2,
          series: [
            { date: '2026-07-01', total_value: '100000' },
            { date: '2026-07-02', total_value: '110000' },
          ],
        },
        {
          portfolio_strategy_id: 2, initial_capital: '200000',
          final_value: '210000', trades_count: 1, snapshots_count: 1,
          series: [
            { date: '2026-07-01', total_value: null },
            { date: '2026-07-02', total_value: '210000' },
          ],
        },
      ],
    }
    ;(listBacktestRunGroups as any).mockResolvedValue([{
      id: 5, name: '多组合批', status: 'completed', error_message: null,
      pairing_plan_id: null, aggregate_frozen: true, params_snapshot: null,
      started_at: null, finished_at: null,
    }])
    ;(getBacktestRunGroupAggregate as any).mockResolvedValue(agg)
    const w = mount(Backtest)
    await flushPromises()

    await w.find('[data-test="run-groups"] button').trigger('click')
    await flushPromises()
    await w.find('[data-test="run-group-aggregate"]').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(getBacktestRunGroupAggregate).toHaveBeenCalledWith(5)
    expect(w.find('[data-test="run-group-aggregate-panel"]').exists()).toBe(true)
    expect(w.find('[data-test="run-group-chart"]').exists()).toBe(true)

    const initMock = echarts.init as any
    expect(initMock).toHaveBeenCalled()
    expect(initMock.mock.calls.at(-1)?.[0]).toBeInstanceOf(HTMLElement)
    const inst = initMock.mock.results.at(-1)?.value
    const opt = inst.setOption.mock.calls.at(-1)?.[0]
    const names = opt.series.map((s: any) => s.name)
    expect(names).toContain('合计净值')
    expect(names).toContain('稳健组合')
    expect(names).toContain('激进组合')
    // 合计净值归一（初始=1）：300000/300000=1；成员2首日为 null
    expect(opt.series[0].data).toEqual([1, Number((320000 / 300000).toFixed(4))])
    const member2 = opt.series.find((s: any) => s.name === '激进组合')
    expect(member2.data[0]).toBeNull()
    expect(member2.data[1]).toBe(Number((210000 / 200000).toFixed(4)))
    // 旧聚合（成员无 series）才显示旧版本提示
    expect(w.find('[data-test="run-group-chart-legacy-note"]').exists()).toBe(false)
    w.unmount()
  })

  it('运行组行有删除按钮：运行中禁用；完成后确认调用删除接口并刷新列表', async () => {
    vi.stubGlobal('confirm', () => true)
    const groups = [
      { id: 6, name: 'zh01', status: 'running', error_message: null, pairing_plan_id: null,
        aggregate_frozen: false, params_snapshot: null, started_at: null, finished_at: null },
      { id: 5, name: 'zh01', status: 'completed', error_message: null, pairing_plan_id: null,
        aggregate_frozen: true, params_snapshot: null, started_at: null, finished_at: null },
    ]
    ;(listBacktestRunGroups as any).mockResolvedValue(groups)
    ;(deleteBacktestRunGroup as any).mockResolvedValue(undefined)
    const w = mount(Backtest)
    await flushPromises()
    await w.find('[data-test="run-groups"] button').trigger('click')
    await flushPromises()

    const btns = w.findAll('[data-test="run-group-delete"]')
    expect(btns.length).toBe(2)
    // 第一个是运行中的 #6 → 禁用；第二个是已完成 #5 → 可点
    expect(btns[0].attributes('disabled')).toBeDefined()
    expect(btns[1].attributes('disabled')).toBeUndefined()

    await btns[1].trigger('click')
    await flushPromises()
    expect(deleteBacktestRunGroup).toHaveBeenCalledWith(5)
    expect(w.find('[data-test="run-group-feedback"]').text()).toContain('已删除多组合回测批 #5')
    w.unmount()
  })
})


// === 回测退出模式（exit_mode） ===
describe('回测退出模式 exit_mode', () => {
  it('下拉选项来自同一份常量（四种取值齐全、文案固定）', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    const opts = w.findAll('select[data-field="exit_mode"] option')
    expect(opts.map((o) => (o.element as HTMLOptionElement).value))
      .toEqual(['live', 'signal', 'trailing', 'hybrid'])
    expect(opts.map((o) => o.text())).toEqual([
      'live 完整风控（与实盘一致，默认）',
      'signal 关风控固定持有',
      'trailing 仅移动止损',
      'hybrid 完整风控 + 时间止损',
    ])
  })

  it('高级选项退出模式默认 live → 提交参数 exit_mode=live，不带 time_stop_bars', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 201 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('EXIT_BT')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    const sel = w.find('select[data-field="exit_mode"]')
    expect((sel.element as HTMLSelectElement).value).toBe('live')
    expect(w.find('input[data-field="time_stop_bars"]').exists()).toBe(false)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    const payload = (runBacktest as any).mock.calls[0][0]
    expect(payload.exit_mode).toBe('live')
    expect(payload).not.toHaveProperty('time_stop_bars')
    vi.unstubAllGlobals()
  })

  it('选 hybrid + 最长持有 20 日 → 提交参数带 exit_mode=hybrid/time_stop_bars=20', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 202 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('EXIT_BT2')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('select[data-field="exit_mode"]').setValue('hybrid')
    expect(w.find('input[data-field="time_stop_bars"]').exists()).toBe(true)
    await w.find('input[data-field="time_stop_bars"]').setValue('20')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    const payload = (runBacktest as any).mock.calls[0][0]
    expect(payload.exit_mode).toBe('hybrid')
    expect(payload.time_stop_bars).toBe(20)
    vi.unstubAllGlobals()
  })

  it('signal 模式 + 持有天数为 0 → 前端拦截并提示，不白跑一次 400', async () => {
    const alerts: string[] = []
    vi.stubGlobal('alert', (m: string) => alerts.push(m))
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[placeholder*="回测"]').setValue('EXIT_BT3')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('[data-field="advanced-toggle"]').trigger('click')
    await w.find('select[data-field="exit_mode"]').setValue('signal')
    await w.find('input[data-field="time_stop_bars"]').setValue('0')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    // 与多组合弹窗同口径：必填校验前置，不再把非法组合发给后端换 400
    expect(alerts.some(a => a.includes('最长持有交易日'))).toBe(true)
    expect((runBacktest as any).mock.calls.length).toBe(0)
    vi.unstubAllGlobals()
  })
})

// === 退出原因统计（合并原三方向汇总 + FIFO 平仓原因表的全部字段） ===
describe('回测详情 — 合并退出原因统计', () => {
  it('后端返回 exit_reason_stats 时渲染含全部字段的单一表单与合计行', async () => {
    const w = await mountDetail({
      ...mockDetail,
      exit_reason_stats: {
        version: 'exit_reason_v1',
        total_trigger_events: 3,
        total_sell_fills: 10,
        total_closed_lots: 12,
        total_avg_return: 0.015,
        total_avg_holding_days: 10.25,
        total_realized_pnl: 105123.98,
        reasons: [
          { reason: 'trailing_stop', trigger_events: 2, sell_fills: 8, closed_lots: 10, avg_return: 0.026425, avg_holding_days: 11.35, realized_pnl: 100763.10, share_of_realized_pnl: 0.95852 },
          { reason: 'stop_loss', trigger_events: 1, sell_fills: 1, closed_lots: 1, avg_return: -0.070753, avg_holding_days: 4.6, realized_pnl: -14839.12, share_of_realized_pnl: -0.14115 },
          { reason: 'time_stop', trigger_events: 0, sell_fills: 1, closed_lots: 1, avg_return: 0.012, avg_holding_days: 20, realized_pnl: 1200, share_of_realized_pnl: 0.01141 },
          { reason: '动量2号', trigger_events: 0, sell_fills: 1, closed_lots: 1, avg_return: 0.05, avg_holding_days: 8, realized_pnl: 5000, share_of_realized_pnl: 0.04756 },
        ],
      },
    })
    const table = w.find('[data-test="exit-reason-stats"]')
    expect(table.exists()).toBe(true)
    expect(w.text()).toContain('退出原因统计')
    expect(w.text()).toContain('共 12 笔平仓')
    expect(table.findAll('thead th').map((th) => th.text().trim())).toEqual([
      '退出原因', '触发次数', '归因成交笔数', 'FIFO 平仓批次',
      '已实现净利', '占已实现净利', '平均净收益', '平均持仓（自然日）',
    ])
    expect(table.findAll('tbody tr').length).toBe(4)
    expect(table.findAll('tfoot tr').length).toBe(1)
    expect(table.text()).toContain('移动止损')
    expect(table.text()).toContain('时间止损')
    expect(table.text()).toContain('动量2号')
    expect(table.text()).toContain('11.35 天')
    expect(table.text()).toContain('+100,763.10')
    expect(table.text()).toContain('95.85%')
    expect(table.text()).toContain('合计 = 已实现净利')
    expect(table.text()).toContain('+105,123.98')
    expect(w.text()).not.toContain('三方向汇总')
    w.unmount()
  })

  it('老详情无 exit_reason_stats 时不渲染该区块且不报错', async () => {
    const w = await mountDetail({ ...mockDetail })
    expect(w.find('[data-test="exit-reason-stats"]').exists()).toBe(false)
    w.unmount()
  })
})

// === 报告头退出模式口径 + time_stop 下钻成交匹配 ===
describe('回测详情 — 退出模式说明与时间止损下钻', () => {
  it('signal 模式在报告头标注固定持有交易日与模式说明', async () => {
    const w = await mountDetail({ ...mockDetail, exit_mode: 'signal', time_stop_bars: 5 })
    const tag = w.find('[data-test="exit-mode-tag"]')
    expect(tag.exists()).toBe(true)
    expect(tag.text()).toContain('退出模式 signal')
    expect(tag.text()).toContain('5 交易日')
    expect(tag.attributes('title')).toContain('最大持仓')
    w.unmount()
  })

  it('老记录缺省 live，hybrid 标注三段风控 + 时间止损', async () => {
    const w1 = await mountDetail({ ...mockDetail })
    expect(w1.find('[data-test="exit-mode-tag"]').text()).toContain('退出模式 live')
    expect(w1.find('[data-test="exit-mode-tag"]').text()).toContain('与实盘一致')
    w1.unmount()
    const w2 = await mountDetail({ ...mockDetail, exit_mode: 'hybrid', time_stop_bars: 20 })
    expect(w2.find('[data-test="exit-mode-tag"]').text()).toContain('退出模式 hybrid')
    expect(w2.find('[data-test="exit-mode-tag"]').text()).toContain('20 交易日')
    w2.unmount()
  })

  it('口径摘要重排为两行分组等宽卡，键/值分层且全部口径与悬停说明不丢', async () => {
    const w = await mountDetail({
      ...mockDetail,
      pool_timeline: { enabled: true, interval_count: 12, source: 'portfolio', quality: 'complete' },
      params_snapshot: { initial_capital: 1000000, max_holdings: 3, strategies: [{ capital_ratio: 0.9, max_positions: 3, single_open_ratio: 0.3 }] },
    })
    const panel = w.find('[data-test="caliber-summary"]')
    expect(panel.exists()).toBe(true)
    expect(panel.findAll('.caliber-row')).toHaveLength(2)
    expect(panel.findAll('.caliber-row-grid--4')).toHaveLength(1)
    expect(panel.findAll('.caliber-row-grid--3')).toHaveLength(1)
    expect(panel.findAll('.caliber-tag')).toHaveLength(7)
    expect(panel.findAll('.caliber-row-label').map(n => n.text())).toEqual(['成交与容量', '结构与风控'])
    for (const key of ['容量模型版本', '流动性口径', '滑点口径', '名额分配', '退出模式', '时点股票池', '生效定量']) {
      expect(panel.text()).toContain(key)
    }
    expect(panel.find('[data-test="pool-pit-tag"]').text()).toContain('时点股票池 开（12 段，完整区间）')
    expect(panel.find('[data-test="exit-mode-tag"]').attributes('title')).toContain('止损')
    w.unmount()
  })

  it('time_stop 闸门下钻显示成交时间/价格/净盈亏而非全为空', async () => {
    const w = await mountDetail({
      ...mockDetail,
      exit_mode: 'signal',
      time_stop_bars: 5,
      decision_summary: [{
        gate: 'time_stop', layer: 'strategy_risk', action: 'trigger',
        param_name: 'time_stop_bars', param_value: 5, count: 1, stock_count: 1,
        first_bar_time: '2026-07-02T14:30:00', last_bar_time: '2026-07-02T14:30:00',
        requested_qty_sum: 100, final_qty_sum: 100,
      }],
      decisions: [{
        id: 91, gate: 'time_stop', layer: 'strategy_risk', action: 'trigger',
        param_name: 'time_stop_bars', bar_time: '2026-07-02T14:30:00',
        strategy_id: 1, stock_code: '000001.SZ',
        param_value: 5, actual_value: 5, requested_qty: 100, final_qty: 100,
        message: '时间止损：持有 5 个交易日 ≥ 5',
      }],
      trades: [
        {
          id: 1, strategy_id: 1, stock_code: '000001.SZ', trade_type: 'BUY',
          signal_name: '动量1号', bar_time: '2026-06-25T09:30:00', price: 10,
          quantity: 100, commission: 0, stamp_duty: 0, transfer_fee: 0,
        },
        {
          id: 2, strategy_id: 1, stock_code: '000001.SZ', trade_type: 'SELL',
          signal_name: 'time_stop', bar_time: '2026-07-03T09:30:00', price: 11,
          quantity: 100, commission: 0, stamp_duty: 0, transfer_fee: 0,
        },
      ],
    })
    expect(w.findAll('tr.decision-row').length).toBe(1)
    await w.find('tr.decision-row').trigger('click')
    await flushPromises()
    const cells = w.findAll('.drill-box table.trade-table tbody tr')[0].findAll('td')
    expect(cells[5].text().trim()).toBe('2026-07-03 09:30')
    expect(cells[6].text().trim()).toBe('11.000')
    expect(cells[7].text()).toContain('+100.00')
    w.unmount()
  })
})

describe('指增卫星腿 → 相对收益视图跳转', () => {
  it('详情带 index_enhancement_run_id 时报告头展示指增相对收益入口', async () => {
    const w = await mountDetail({ ...mockDetail, index_enhancement_run_id: 1 })
    const link = w.find('[data-test="detail-jump-index-enhancement"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toContain('指增相对收益')
    w.unmount()
  })

  it('普通回测详情不展示指增入口', async () => {
    const w = await mountDetail({ ...mockDetail })
    expect(w.find('[data-test="detail-jump-index-enhancement"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('Backtest.vue — 成交模型统计（每日参与率 + 跨日累积）', () => {
  // 键名对齐 main/core/engine/participation.py ParticipationBook.result()
  const participationStats = {
    model_version: 'daily_participation_v3',
    enabled: true,
    daily_participation_ratio: 0.1,
    intraday_granularity: '5m',
    participation_max_days: 2,
    participation_min_slice_amount: 20000,
    participation_bar_share: 0.004,
    participation_bar_volume_factor: 1.0,
    signals_total: 40,
    completed_signals: 32,
    cancelled_signals: 4,
    expired_signals: 3,
    carried_signals: 10,
    fill_trades: 1234,
    fill_days: 88,
    avg_fill_days: 1.75,
    daily_participation_p50: 0.0205,
    daily_participation_p90: 0.0612,
    daily_participation_max: 0.098,
    daily_participation_samples: 88,
    sell_signals_total: 36,
    sell_completed_signals: 30,
    sell_expired_signals: 2,
    sell_fill_trades: 987,
    sell_fill_days: 80,
    sell_avg_fill_days: 1.5,
    sell_filled_qty: 123400,
    sell_blocked_days: 2,
    sell_daily_participation_p50: 0.031,
    sell_daily_participation_p90: 0.052,
    sell_daily_participation_max: 0.0871,
    sell_daily_participation_samples: 80,
    fallback_days: 3,
    fallback_order_days: 7,
    minute_slice_rejected_days: 2,
    minute_slice_rejected_bars: 14,
    minute_slice_rejected_all_days: 1,
    no_history_days: 2,
    suspended_days: 5,
    no_data_days: 3,
    day_cap_exhausted: 9,
    sell_day_cap_exhausted: 4,
    price_source: { vwap: 900, ohlc4: 87 },
    missing_files: { '5m': 12 },
    open_reservations: 0,
    bar_volume_capped_slices: 7,
    bar_volume_capped_qty: 4200,
  }
  // params_snapshot.participation：生效参数 + 来源（resolve_participation 的短键名）
  const participationSnapshot = {
    enabled: true,
    source: 'portfolio',
    model_version: 'daily_participation_v3',
    ratio: 0.1,
    granularity: '5m',
    max_days: 2,
    min_slice_amount: 20000,
    bar_share: 0.004,
    bar_volume_factor: 1.0,
  }

  function withParticipation(stats: any, snapshot: any = participationSnapshot) {
    return {
      ...mockDetail,
      record: {
        ...mockDetail.record,
        validation: { capacity: [], crisis: [], oos: null, participation: stats },
      },
      params_snapshot: { participation: snapshot },
      decision_summary: [
        {
          gate: 'participation_buy_cancelled_by_sell', layer: 'execution', action: 'cancel',
          param_name: null, param_value: null, count: 5, first_bar_time: null,
          last_bar_time: null, stock_count: 2, requested_qty_sum: 1000, final_qty_sum: 0,
        },
      ],
    }
  }

  it('开启时渲染参数/买卖两侧/逐日分布/降级与脏数据（数字千分位、比例带小数）', async () => {
    const w = await mountDetail(withParticipation(participationStats))
    const panel = w.find('[data-test="participation-panel"]')
    expect(panel.exists()).toBe(true)
    const t = panel.text()

    // 模型与生效参数（快照来源 + 冻结值）
    expect(t).toContain('daily_participation_v3')
    expect(t).toContain('组合参数')
    expect(t).toContain('10.00%')       // 日级参与率
    expect(t).toContain('0.40%')        // bar 分摊比例
    expect(t).toContain('2 个交易日')    // 残量最大顺延
    expect(t).toContain('20,000.00')    // 最小切片金额（千分位）

    // 买入侧
    expect(t).toContain('1,234 笔')     // 成交笔数
    expect(t).toContain('88 天')        // 成交天数
    expect(t).toContain('1.75 天')      // 平均成交天数
    expect(t).toContain('32 / 40 笔')   // 完成信号 / 请求信号
    expect(t).toContain('80.00%')       // 完成率
    expect(t).toContain('5 笔')         // 被卖出撤单（决策摘要聚合）

    // 卖出侧
    expect(t).toContain('987 笔')
    expect(t).toContain('30 / 36 笔')
    expect(t).toContain('123,400 股')

    // 逐日参与率分布：P50/P90/max + 样本天数
    expect(t).toContain('2.050%')
    expect(t).toContain('9.800%')
    expect(t).toContain('8.710%')

    // 降级/脏数据
    expect(t).toContain('3 天')
    expect(t).toContain('14 根')
    expect(t).toContain('5m 12 只')      // 缺失分钟文件
    expect(t).toContain('900 / 87')      // vwap / ohlc4 切片数

    // bar 物理上限裁剪（有则显示）
    const capped = w.find('[data-test="participation-bar-capped"]')
    expect(capped.exists()).toBe(true)
    expect(capped.text()).toContain('7')
    expect(capped.text()).toContain('4,200')

    expect(t).not.toContain('NaN')
    expect(t).not.toContain('undefined')
    w.unmount()
  })

  it('统计字段缺失 → 逐项「—」，不抛错、不渲染 NaN/undefined', async () => {
    const w = await mountDetail(withParticipation({}))
    const panel = w.find('[data-test="participation-panel"]')
    expect(panel.exists()).toBe(true)
    const t = panel.text()
    // 参数仍来自 params_snapshot（统计块缺失不影响生效参数展示）
    expect(t).toContain('10.00%')
    // 指标缺字段 → 「—」
    expect(t).toContain('成交笔数')
    expect(t).toContain('—')
    expect(t).not.toContain('NaN')
    expect(t).not.toContain('undefined')
    // 无裁剪时整行隐藏（不显示 0 次空壳）
    expect(w.find('[data-test="participation-bar-capped"]').exists()).toBe(false)
    w.unmount()
  })

  it('未开启参与率 → 整块隐藏（不显示空面板）', async () => {
    const w = await mountDetail(withParticipation(
      { enabled: true }, { ...participationSnapshot, enabled: false }))
    expect(w.find('[data-test="participation-panel"]').exists()).toBe(false)
    w.unmount()

    // 旧记录（无 params_snapshot / 无 participation）同样不渲染
    const w2 = await mountDetail({ ...mockDetail })
    expect(w2.find('[data-test="participation-panel"]').exists()).toBe(false)
    w2.unmount()
  })
})

describe('Backtest.vue — 策略级收益贡献主口径与负现金警示', () => {
  it('策略卡展示贡献收益率并提示分账透支，分账指标折叠为辅助视图', async () => {
    const dates = mockDetail.snapshots.map((s) => s.snap_date)
    const w = await mountDetail({
      ...mockDetail,
      strategy_evaluations: [
        { strategy_id: 1, strategy_name: '动量策略', total_return: 0.3611, volatility: 0.2107 },
      ],
      strategy_snapshots: [{
        strategy_id: 1, strategy_name: '动量策略',
        curve: dates.map((d, i) => ({ snap_date: d, total_value: 6000000 + i * 1000, cash: -5000000 })),
      }],
      strategy_contributions: [{
        strategy_id: 1, strategy_name: '动量策略',
        contribution_rate: 0.1806, contribution_amount: 180600,
        initial_allocation: 6000000, ending_ledger_value: 6180000,
        ending_ledger_cash: -5998000, min_ledger_cash: -5998000,
        peak_overdraft: -5998000, overdrawn: true, no_equity_curve: false,
        curve: dates.map((d, i) => ({
          snap_date: d, contribution_amount: i * 90300,
          contribution_rate: i * 0.0903,
        })),
      }],
      strategy_contribution_summary: {
        caliber: 'pnl_contribution', portfolio_initial: 100000,
        portfolio_total_return: 0.1806, contribution_sum_rate: 0.1806,
        max_daily_reconciliation_error: 0, normalized_days: 0, has_overdrawn: true,
      },
    })
    const block = w.find('[data-test="strategy-contribution"]')
    expect(block.exists()).toBe(true)
    expect(block.text()).toContain('收益贡献（主口径）')
    expect(block.text()).toContain('+18.06%')
    expect(w.find('.overdraft-warn').text()).toContain('透支')
    expect(w.find('[data-test="strategy-ledger-details"]').exists()).toBe(true)
    expect(w.find('[data-test="contribution-caliber-note"]').exists()).toBe(true)
    w.unmount()
  })
})

describe('Backtest.vue — sqrt 容量模型 v3（可选压测档）', () => {
  it('弹窗显示 v3 口径/公式/使用方式，高级参数按单位换算下发且与每日参与率互斥', async () => {
    ;(runBacktest as any).mockResolvedValue({ record_id: 101 })
    vi.stubGlobal('alert', () => {})
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('select[data-field="capacity_model"]').setValue('sqrt')
    expect(w.find('[data-field="sqrt-howto"]').text()).toContain('v3 因果口径')
    expect(w.text()).toContain('总冲击 = 组合滑点 + impact_base + k×√参与率')
    expect(w.find('details[data-field="sqrt-advanced"]').exists()).toBe(true)

    // 先开参与率：自动互斥，容量模型回到默认
    await w.find('select[data-field="daily_participation_enabled"]').setValue('on')
    expect((w.find('select[data-field="capacity_model"]').element as HTMLSelectElement).value).toBe('')
    // 再选 sqrt：参与率自动关闭
    await w.find('select[data-field="capacity_model"]').setValue('sqrt')
    expect((w.find('select[data-field="daily_participation_enabled"]').element as HTMLSelectElement).value).toBe('off')

    await w.find('input[placeholder*="回测"]').setValue('SQRT_V3_TEST')
    const dateInputs = w.findAll('input[type="date"]')
    await dateInputs[0].setValue('2026-07-01')
    await dateInputs[1].setValue('2026-07-31')
    await w.find('select[data-field="capacity_impact_k"]').setValue('0.02')
    await w.find('input[data-field="capacity_daily_ratio_small"]').setValue('1.5')
    await w.find('input[data-field="capacity_daily_ratio_large"]').setValue('2')
    await w.find('input[data-field="capacity_5d_ratio_small"]').setValue('4')
    await w.find('input[data-field="capacity_5d_ratio_large"]').setValue('5')
    await w.find('input[data-field="capacity_large_turnover"]').setValue('5000000000')
    await w.find('input[data-field="capacity_impact_base"]').setValue('5')
    await w.find('input[data-field="capacity_impact_cap"]').setValue('3')
    await w.find('input[data-field="capacity_slice_ttl_bars"]').setValue('2')
    await w.find('select[data-field="capacity_volume_caliber"]').setValue('prev5d_avg')

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(runBacktest).toHaveBeenCalledTimes(1)
    const arg = (runBacktest as any).mock.calls[0][0]
    expect(arg.capacity_model).toBe('sqrt')
    expect(arg.daily_participation_enabled).toBe(false)
    expect(arg.capacity_impact_k).toBe(0.02)
    expect(arg.capacity_daily_ratio_small).toBeCloseTo(0.015)
    expect(arg.capacity_daily_ratio_large).toBeCloseTo(0.02)
    expect(arg.capacity_5d_ratio_small).toBeCloseTo(0.04)
    expect(arg.capacity_5d_ratio_large).toBeCloseTo(0.05)
    expect(arg.capacity_large_turnover).toBe(5000000000)
    expect(arg.capacity_impact_base).toBeCloseTo(0.0005)
    expect(arg.capacity_impact_cap).toBeCloseTo(0.03)
    expect(arg.capacity_slice_ttl_bars).toBe(2)
    expect(arg.capacity_volume_caliber).toBe('prev5d_avg')
    w.unmount()
  })

  it('配置指南含第七节 sqrt v3 口径与二选一说明', async () => {
    const w = mount(Backtest)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('[data-field="backtest-guide-toggle"]').trigger('click')
    const guide = w.text()
    expect(guide).toContain('七、sqrt 容量模型')
    expect(guide).toContain('v3 因果')
    expect(guide).toContain('二选一')
    expect(guide).toContain('impact_base=0')
    w.unmount()
  })

  it('多组合回测弹窗高级参数按单位换算下发', async () => {
    ;(runMultiBacktest as any).mockResolvedValue({
      run_group_id: 79, records: [], aggregate: null,
    })
    ;(listBacktestRunGroups as any).mockResolvedValue([])
    const w = mount(Backtest)
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('多组合回测'))!.trigger('click')
    const form = w.find('[data-test="multi-bt-form"]')
    await form.find('[data-field="multi_start"]').setValue('2026-07-01')
    await form.find('[data-field="multi_end"]').setValue('2026-07-31')
    await form.find('[data-field="multi_name"]').setValue('MULTI_SQRT_V3')
    const boxes = form.findAll('input[data-field="multi_portfolio"]')
    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    await form.find('select[data-field="multi_capacity_model"]').setValue('sqrt')
    await form.find('input[data-field="multi_capacity_daily_ratio_small"]').setValue('1')
    await form.find('input[data-field="multi_capacity_impact_base"]').setValue('3')
    await form.find('input[data-field="multi_capacity_slice_ttl_bars"]').setValue('4')
    await form.find('select[data-field="multi_capacity_volume_caliber"]').setValue('prev5d_avg')
    await form.findAll('button').find(b => b.text().includes('运行多组合回测'))!.trigger('click')
    await flushPromises()
    const arg = (runMultiBacktest as any).mock.calls[0][0]
    expect(arg.capacity_daily_ratio_small).toBeCloseTo(0.01)
    expect(arg.capacity_impact_base).toBeCloseTo(0.0003)
    expect(arg.capacity_slice_ttl_bars).toBe(4)
    expect(arg.capacity_volume_caliber).toBe('prev5d_avg')
    w.unmount()
  })
})
