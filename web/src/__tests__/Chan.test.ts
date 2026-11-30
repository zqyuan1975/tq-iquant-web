import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { reactive } from 'vue'

vi.mock('vue-router', () => ({
  useRoute: () => reactive({ path: '/chan-review', name: 'chan-review' }),
  RouterLink: { props: ['to'], template: '<a><slot /></a>' },
}))

vi.mock('../api/chan', () => ({
  getChanReviewDates: vi.fn().mockResolvedValue({
    dates: ['2026-11-24', '2026-11-25'], coverage_from: '2025-02-27', mode: 'restricted',
  }),
  getChanReview: vi.fn().mockResolvedValue({ date: '2026-11-25', markdown: '# 复盘\n测试内容' }),  rebuildChanReview: vi.fn(),
  getChanSignals: vi.fn().mockResolvedValue({
    date: '2026-11-25',
    rows: [{
      code: '000001', name: '平安银行', date: '2026-11-25', close: 11.2,
      ma_score: 6, ma_level: '强势', volume: 12345,
      wyckoff_score: 2, wyckoff_passed: true,
      wyckoff_detail: { spring: true, st: false, effort: true, sos: false },
      buy_action: '买入', buy_signal: '二买+LPS', entry_price: 11,
      stop_loss: 10.5, position_pct: 0.05, buy_reason: '测试理由',
    }],
  }),
  getChanDiscipline: vi.fn().mockResolvedValue({
    version: '1.2', risk_per_trade: 0.006, frozen: { position_cap: { 强势: 0.3 } },
    warnings: [], sync_ok: true,
  }),
  getChanBacktestRuns: vi.fn().mockResolvedValue([]),
  runChanBacktest: vi.fn(),
  getChanBacktestReportUrl: (id: number) => `/api/chan/backtest/${id}/report`,
  getChanBacktestDetail: vi.fn().mockResolvedValue(null),
   getChanSheets: vi.fn().mockResolvedValue([]),
   executeChanSheet: vi.fn(),
   approveChanSheet: vi.fn(),
   buildChanSheet: vi.fn(),
   getChanDataHealth: vi.fn().mockResolvedValue({
     ok: true, reason_code: null, message: '缓存健康', target_date: '2026-11-27',
     expected_date: '2026-11-27', stale: false, stale_days: 0,
     n_files: 441, guard_ok: true, guard_output: 'OK',
   }),
   refreshChanData: vi.fn().mockResolvedValue({ ok: true, reason_code: null, message: '完成 0/0', results: [] }),
   getChanHoldingsCurve: vi.fn().mockResolvedValue({ rows: [] }),
 }))

vi.mock('../api/chanTimetable', () => ({
  getChanTimetable: vi.fn().mockResolvedValue({
    settings: {
      enabled: true, premarket_at: '09:15', premarket_end: '09:25',
      hourly_watch: ['10:30'], postmarket_at: '15:05',
      postmarket_retry_at: '15:20', postmarket_end: '16:00',
    },
    phase: '盘后', now: '2026-11-27 16:10:00', running: false,
    timetable: [{ key: 'premarket', window: '09:15', task: '盘前体检', status: 'done' }],
    today: { day: '2026-11-27', premarket: null, hourly: [], postmarket: null, core_codes: [], errors: [] },
  }),
  getChanTimetableHistory: vi.fn().mockResolvedValue({
    date: '2026-11-27', premarket: { ok: true, market: { close: 3100 } }, hourly: null, postmarket: null,
  }),
  runChanPremarket: vi.fn(),
  runChanHourly: vi.fn(),
  runChanPostmarket: vi.fn(),
}))

import ChanReview from '../views/ChanReview.vue'
import ChanLive from '../views/ChanLive.vue'
import ChanApprovalPanel from '../views/ChanApprovalPanel.vue'
import { getChanReview } from '../api/chan'

describe('ChanReview.vue — 缠论投研页', () => {
  beforeEach(() => vi.clearAllMocks())

  it('三个 Tab 渲染（选股流程已取消），纪律冻结参数并入策略回测', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    const tabs = w.findAll('.tabs .btn').map(t => t.text())
    expect(tabs).toEqual(['复盘结果', '信号明细', '策略回测'])
    expect(w.find('article').exists()).toBe(true)
    expect(w.text()).toContain('测试内容')
    // 纪律冻结参数（只读）挂在策略回测 Tab
    await w.findAll('.tabs .btn')[2].trigger('click')
    expect(w.text()).toContain('纪律冻结参数')
    expect(w.text()).toContain('单笔风险上限')
  })

  it('workbuddy 时代 CLI 操作提示不进前端（工作流已自动化）', async () => {
    const md = '## 一、明日例行\n\n```bash\npython tools/fetch_min30.py --count 120 --batch 20\npython main.py intraday\n```\n\n正文保留内容。'
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()
    expect(w.text()).not.toContain('fetch_min30')
    expect(w.text()).not.toContain('intraday')
    expect(w.text()).toContain('正文保留内容')
  })

  it('标注受限回放与覆盖起点，不把缓存当全市场历史', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    expect(w.text()).toContain('受限回放')
    expect(w.text()).toContain('2025-02-27')
  })

  it('信号明细显示 vendored 买点与威科夫评分', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[1].trigger('click')
    await flushPromises()
    const txt = w.text()
    expect(txt).toContain('缠论买点')
    expect(txt).toContain('二买+LPS')
    expect(txt).toContain('威科夫')
    expect(txt).toContain('2/4')
    // 成交量格式化：非零千分位（0 显示「—」）
    expect(txt).toContain('12,345')
  })

  it('切到策略回测 Tab 显示冻结版本与同步状态', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[2].trigger('click')
    expect(w.text()).toContain('1.2')
    expect(w.text()).toContain('同步一致')
  })

  it('复盘报告 ≥10 行长表格默认折叠，可展开也可收起；短表格保持原样', async () => {    const rows = Array.from({ length: 12 }, (_, i) => `| 6000${String(i).padStart(2, '0')} | 股票${i} |`).join('\n')
    const md = '## 一、候选池\n\n| 代码 | 名称 |\n|---|---|\n' + rows
      + '\n\n## 二、短表\n\n| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n'
    // 挂载路径会触发两次 loadReview（selectedDate watch + onMounted），两次都喂长表
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()
    const folds = w.findAll('.md-table-fold')
    expect(folds.length).toBe(1)
    expect(folds[0].text()).toContain('12 行')
    // 默认收起 → 展开 → 再收起（显式接管开合，双向确定）
    expect((folds[0].element as HTMLDetailsElement).open).toBe(false)
    await folds[0].find('summary').trigger('click')
    expect((folds[0].element as HTMLDetailsElement).open).toBe(true)
    await folds[0].find('summary').trigger('click')
    expect((folds[0].element as HTMLDetailsElement).open).toBe(false)
    // 12 行表被折叠包裹，2 行短表保持裸表格
    expect(w.findAll('.md-table-fold table').length).toBe(1)
    expect(w.findAll('table').length).toBe(2)
  })

  it('报告表格卡片化：数字格右对齐 + 买点徽章 + 点击行跳信号明细筛选', async () => {
    const md = '## 一、候选池\n\n| 代码 | 名称 | 缠论买点类型 | 关键结构 |\n|---|---|---|---|\n'
      + '| 000333 | 美的集团 | 三买 | 突破中枢回踩 |\n| 600519 | 贵州茅台 | — | 中枢内 |\n'
      + '\n补充说明文字。'
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()
    const linkRows = w.findAll('tr[data-chan-code]')
    expect(linkRows.length).toBe(2)                       // 两行行首格均为 6 位代码
    expect(linkRows[0].text()).toContain('三买')
    // 买点列徽章化（红=看多）；「—」无徽章
    expect(linkRows[0].find('.badge-red').exists()).toBe(true)
    expect(linkRows[1].find('.badge-red').exists()).toBe(false)
    // 点击行 → 跳信号明细 + 关键词筛选
    await linkRows[0].trigger('click')
    expect(w.text()).toContain('缠论买点')
    expect((w.vm as any).$.setupState.searchText).toBe('000333')
  })

  it('信号明细行「图」→ 内嵌缠论结构图查看器', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[1].trigger('click')
    await flushPromises()
    expect(w.find('iframe').exists()).toBe(false)
    const btn = w.findAll('button').find(b => b.text() === '图')
    expect(btn).toBeTruthy()
    await btn!.trigger('click')
    const iframe = w.find('iframe')
    expect(iframe.exists()).toBe(true)
    expect(iframe.attributes('src')).toBe('/api/chan/chart?code=000001&date=2026-11-25')
  })

  it('回测报告内嵌展示（不弹新窗口）', async () => {
    const { getChanBacktestRuns } = await import('../api/chan')
    vi.mocked(getChanBacktestRuns).mockResolvedValue([{
      id: 3, name: '组合回测', start_date: '2026-11-10', end_date: '2026-11-27',
      status: 'completed', n_symbols: 218, coverage_from: '2025-02-28',
    }])
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[2].trigger('click')
    await flushPromises()
    const btn = w.findAll('button').find(b => b.text() === '查看报告')
    expect(btn).toBeTruthy()
    await btn!.trigger('click')
    const iframe = w.find('iframe')
    expect(iframe.exists()).toBe(true)
    expect(iframe.attributes('src')).toBe('/api/chan/backtest/3/report')
  })

  it('回测详情：展开结构化指标/成交，不必先读 HTML 报告', async () => {
    const { getChanBacktestRuns, getChanBacktestDetail } = await import('../api/chan')
    vi.mocked(getChanBacktestRuns).mockResolvedValue([{
      id: 5, name: '组合回测', start_date: '2026-11-01', end_date: '2026-11-27',
      status: 'completed', n_symbols: 120, coverage_from: '2025-02-28',
    }])
    vi.mocked(getChanBacktestDetail).mockResolvedValue({
      record: { id: 5, name: '组合回测', warnings: ['口径声明：胜率来自 v1.2 纪律引擎'] },
      evaluations: {
        total_return: 0.125, annual_return: 0.3, max_drawdown: -0.08,
        sharpe_ratio: 1.42, win_rate: 55.5, profit_factor: 1.8,
        total_trades: 9, avg_holding_days: 4.2,
      },
      trades: [
        { stock_code: '600519', stock_name: '贵州茅台', bar_time: '2026-11-20', price: 1500, pnl_pct: 3.2, signal_name: '二买' },
      ],
    })
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[2].trigger('click')
    await flushPromises()

    await w.find('[data-test="chan-backtest-detail-open"]').trigger('click')
    await flushPromises()

    expect(getChanBacktestDetail).toHaveBeenCalledWith(5)
    const detail = w.find('[data-test="chan-backtest-detail"]')
    expect(detail.exists()).toBe(true)
    expect(detail.text()).toContain('12.50%')
    expect(detail.text()).toContain('55.5%')
    expect(detail.text()).toContain('600519')
    expect(detail.text()).toContain('二买')
    expect(detail.text()).toContain('口径声明：胜率来自 v1.2 纪律引擎')
  })

  it('时间表历史回读：可查指定日已落盘的盘前/每小时/盘后结果', async () => {
    const { getChanTimetableHistory } = await import('../api/chanTimetable')
    const w = mount(ChanReview)
    await flushPromises()

    ;(w.find('input[data-field="timetable-history-date"]') as any).setValue('2026-11-27')
    await w.find('[data-test="timetable-history-load"]').trigger('click')
    await flushPromises()

    expect(getChanTimetableHistory).toHaveBeenCalledWith('2026-11-27')
    const panel = w.find('[data-test="timetable-history"]')
    expect(panel.text()).toContain('回读日期：2026-11-27')
    expect(w.find('[data-test="timetable-history-premarket"]').text()).toContain('有')
    expect(w.find('[data-test="timetable-history-hourly"]').text()).toContain('无')
  })
})

describe('ChanLive.vue — 缠论实盘页', () => {
  it('四引擎可选，初始默认通达信 TQ + 实盘', async () => {
    const w = mount(ChanLive)
    await flushPromises()
    const opts = w.findAll('select').flatMap(s => s.findAll('option').map(o => o.text()))
    expect(opts).toContain('QMT :8790')
    expect(opts).toContain('掘金 :7801')
    expect(opts).toContain('通达信 TQ')
    expect(opts).toContain('同花顺 UI')
    expect(opts).toContain('仿真')
    expect(opts).toContain('实盘')
    // 初始默认：引擎=通达信 TQ，模式=实盘（config chan.default_engine/execution_mode 同步）
    const selects = w.findAll('select')
    const engineSel = selects.find(s => s.findAll('option').some(o => o.text() === '通达信 TQ'))
    expect(engineSel?.element as HTMLSelectElement).toBeTruthy()
    expect((engineSel?.element as HTMLSelectElement).value).toBe('tdx_tq')
    const modeSel = selects.find(s => s.findAll('option').some(o => o.text() === '实盘'))
    expect((modeSel?.element as HTMLSelectElement).value).toBe('live')
  })
})

describe('ChanApprovalPanel.vue — 人工确认', () => {
  it('草稿单显示确认与驳回按钮', () => {
    const w = mount(ChanApprovalPanel, {
      props: {
        sheets: [{
          id: 1, trade_date: '2026-11-27', code: '600519', name: '贵州茅台',
          signal_name: 'CHAN_B2', signal_type: 'OPEN', target_ratio: 0.05,
          stop_price: 1500, tier: '②', status: 'draft', engine: null,
          risk_checks: null, snapshot: null,
        }],
        busyId: null,
      },
    })
    const txt = w.text()
    expect(txt).toContain('确认')
    expect(txt).toContain('驳回')
    expect(txt).toContain('CHAN_B2')
  })
})
