import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { reactive } from 'vue'

vi.mock('vue-router', () => ({
  useRoute: () => reactive({ path: '/chan-review', name: 'chan-review' }),
  RouterLink: { props: ['to'], template: '<a><slot /></a>' },
}))

vi.mock('../api/chan', () => ({
  getChanReviewDates: vi.fn().mockResolvedValue({
    dates: ['2026-11-18', '2026-11-24', '2026-11-25'],
    items: [
      { date: '2026-11-18', has_report: false, in_cache: true, rebuildable: true },
      { date: '2026-11-24', has_report: false, in_cache: true, rebuildable: true },
      { date: '2026-11-25', has_report: true, in_cache: true, rebuildable: true },
    ],
    coverage_from: '2025-02-27', mode: 'restricted',
  }),
  getChanPools: vi.fn().mockResolvedValue({
    date: '2026-11-25',
    thresholds: { wyckoff_min_score: 2, ma_min_score: 5 },
    report_core: {
      label: '报告核心池', source: 'three_step.py::run_three_step（_v1.2 原包）',
      rule: '双达标 + top_n=3', trades: false, count: 1, codes: ['600027'], items: [],
    },
    report_backup: {
      label: '报告补充自选池', source: 'three_step.py::run_three_step（_v1.2 原包）',
      rule: '半达标补位', trades: false, count: 2, codes: ['600028', '600029'],
      items: [], kind: '半达标补位',
    },
    live_pool: {
      label: '实盘出池', source: 'chan_review_service.candidates_of（逐票过闸，无容量上限）',
      rule: '威科夫≥2 且 均线≥5；无上限', trades: true, count: 3,
      codes: ['600027', '600030', '600031'], items: [],
    },
    v12: {
      file: 'strategy/three_step.py', function: 'run_three_step', lines: 'L179-233',
      bytes: 14398, sha256_prefix: '8f6dec37d263c766',
      external_path: 'D:\\project\\chan-woolfolk-quant_v1.2\\scripts\\strategy\\three_step.py',
      byte_identical: true, quotes: ['L205  core_pool = passed[:top_n]'],
      notes: ['top_n 默认 3（run_three_step(top_n=3)）'],
    },
    note: '报告两池仅观察、不建单；实盘只认 live_pool。',
  }),
  getChanReviewIntraday: vi.fn().mockResolvedValue({
    date: '2026-11-25', trade_date: '2026-11-26',
    candidates: [], rows: [], note: '该日无三步选股候选',
  }),
  getChanReview: vi.fn().mockResolvedValue({ date: '2026-11-25', markdown: '# 复盘\n测试内容' }),  rebuildChanReview: vi.fn(),
  getChanReviewCaliber: vi.fn().mockResolvedValue({
    day: '2026-11-25',
    cache_candidates: [{ code: '600000', name: '浦发银行', wyckoff_score: 3, ma_score: 6 }],
    vendor_candidates: [{ code: '601939', name: '建设银行', track: '低换手蓝筹' }],
    diff: {
      cache_only: [],
      vendor_only: [{ code: '601939', name: '建设银行', stage: 'three_step',
        reason: '三步法闸未通过（威科夫 0/4、均线 7）' }],
      vendor_dropped: [{ code: '688187', name: '时代电气', stage: 'liquidity',
        reason: '蓝筹轨日均额 2.5亿 < 3.0亿' }],
    },
    counts: { buy: 13, cache_candidates: 1, vendor_candidates: 1, liquidity_kept: 1 },
    thresholds: {}, market_liquidity: {}, screener: {}, no_snapshot: [],
    note: '后版关键词暴雷判据未接入（无 event_flags 导入入口）：暴雷仅 K 线代理 warn_only，不硬排除。',
  }),
  getChanSignals: vi.fn().mockResolvedValue({
    date: '2026-11-25',
    rows: [{
      code: '000001', name: '平安银行', date: '2026-11-25', close: 11.2,
      ma_score: 6, ma_level: '强势', volume: 12345,
      wyckoff_score: 2, wyckoff_passed: true,
      wyckoff_detail: { spring: true, st: false, effort: true, sos: false },
      buy_action: '买入', buy_signal: '二买+LPS', entry_price: 11,
      stop_loss: 10.5, position_pct: 0.05, buy_reason: '测试理由',
      // 妖股判据展示字段（命中）：判据命中的票给醒目标记
      limit_up_count_20: 3, amplitude_20_pct: 85.6,
      chg_60_pct: 128.4, ma20_bias_pct: 32.1,
      demon_flags: ['20日3次涨停', '20日振幅86%'],
    }, {
      // 未命中：数值照常展示，判据列显示「—」
      code: '600000', name: '浦发银行', date: '2026-11-25', close: 9.8,
      ma_score: 4, ma_level: '中性', volume: 0,
      wyckoff_score: 1, wyckoff_passed: false,
      wyckoff_detail: { spring: false, st: false, effort: true, sos: false },
      buy_action: '观望', buy_signal: null, entry_price: null,
      stop_loss: null, position_pct: null, buy_reason: null,
      limit_up_count_20: 0, amplitude_20_pct: 9.54,
      chg_60_pct: null, ma20_bias_pct: 1.68, demon_flags: [],
    }],
  }),
  getChanDiscipline: vi.fn().mockResolvedValue({
    version: '1.2', risk_per_trade: 0.006, frozen: { position_cap: { 强势: 0.3 } },
    warnings: [], sync_ok: true,
  }),
  getChanUniverse: vi.fn().mockResolvedValue({
    enabled: false, source: 'cache_files', max_codes: 0, fetch_kline: true,
    cache_codes: 219, selected_codes: 0, effective_codes: 219, last_build: null,
    chan_thresholds: {
      市值口径: '总市值', 市值下限_主板亿: 200, 市值下限_创业板亿: 100,
      市值下限_科创板亿: 150, 换手率区间: [0.02, 0.15], 日均成交额亿: 30,
      剔除次新: false, 剔除ST: true, 剔除退市: true,
    },
    selection_thresholds: { 市值口径: '流通市值', 流通市值下限亿: 20, 次新天数: 365 },
    note: '缠论票池 ≠ 条件选股池：缠论按总市值分档，条件选股按流通市值 20 亿。',
  }),
  rebuildChanUniverse: vi.fn(),
  getChanBacktestRuns: vi.fn().mockResolvedValue([]),
  runChanBacktest: vi.fn(),
  getChanBacktestReportUrl: (id: number) => `/api/chan/backtest/${id}/report`,
  getChanBacktestDetail: vi.fn().mockResolvedValue(null),
  deleteChanBacktest: vi.fn().mockResolvedValue({
    ok: true, run_id: 8, label: '#8 组合回测',
    deleted: { files_removed: ['data/chan_reports/chan_backtest_8.html'], n_trades: 2 },
  }),
  deleteChanSheet: vi.fn().mockResolvedValue({
    ok: true, sheet_id: 11, status: 'draft', label: '#11 000001 CHAN_B2/OPEN draft 2026-11-27',
  }),
  hideChanSheet: vi.fn().mockResolvedValue({
    ok: true, sheet_id: 12, hidden: true, status: 'submitted',
  }),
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
   getChanEngineStatus: vi.fn().mockResolvedValue({
     mode: 'live', default_engine: 'tdx_tq',
     preflight: { enabled: true, position_check: true },
     engines: [{
       engine: 'tdx_tq', mode: 'live', online: true,
       checked_at: '2026-12-01T10:31:05+08:00',
       last_heartbeat_at: '2026-12-01T10:31:05+08:00',
       last_failure_at: '2026-12-01T09:40:00+08:00',
       last_error: '桥端口无监听（桥进程未启动）',
       offline_since: null, latency_ms: 18.4, age_seconds: 12,
       positions: {
         ok: true, at: '2026-12-01T10:31:05+08:00',
         last_ok_at: '2026-12-01T10:31:05+08:00', age_seconds: 12, count: 1,
         rows: [{ code: '000001', volume: 1000, available: 800, cost: 10.5 }],
         error: null,
       },
       account: {
         engine: 'tdx_tq', channel: 'tdx', account: '8899001234',
         label: '******1234', source: 'platform', shared_with_platform: null,
         platform_scope: {
           state: 'unknown', label: '无法判定是否共用', shared: null,
           platform_field: 'tq_trade.account', chan_field: 'chan.account.tdx',
           platform_configured: true, chan_configured: false,
           platform_value: '******1234', chan_value: '',
           basis: 'chan.account.tdx 为空；TQ 不提供账号枚举，读不出客户端当前登录账号',
           consequence: '判定依据不足：交易互斥只防同时下单，不隔离资金与持仓',
         },
         key: 'tdx:8899001234',
       },
     }],
   }),
   probeChanEngine: vi.fn().mockResolvedValue({ engine: 'tdx_tq', mode: 'live', online: true }),
   listChanAccounts: vi.fn().mockResolvedValue({
     engine: 'tdx_tq', channel: 'tdx',
     candidates: [
       { engine: 'tdx_tq', channel: 'tdx', account: '8899001234',
         label: '******1234', reachable: true, error: null, selected: true },
       { engine: 'tdx_tq', channel: 'tdx', account: '6611223344',
         label: '******3344', reachable: true, error: null, selected: false },
     ],
     current: { engine: 'tdx_tq', channel: 'tdx', account: '8899001234',
                label: '******1234', source: 'platform',
                shared_with_platform: null, locked: false, key: 'tdx:8899001234' },
     note: '通达信 TQ 不提供账号枚举，这里只校验已知账号',
   }),
   bindChanAccount: vi.fn().mockResolvedValue({
     engine: 'tdx_tq', channel: 'tdx', account: '6611223344', label: '******3344',
     source: 'chan', shared_with_platform: false, locked: true, key: 'tdx:6611223344',
     platform_scope: {
       state: 'different', label: '已与平台隔离', shared: false,
       platform_field: 'tq_trade.account', chan_field: 'chan.account.tdx',
       platform_configured: true, chan_configured: true,
       platform_value: '******1234', chan_value: '******3344',
       basis: '平台 tq_trade.account 为 ******1234、缠论 chan.account.tdx 为 ******3344',
       consequence: '两套系统读写不同账户，资金与持仓互不影响',
     },
   }),
  getChanDrill: vi.fn().mockResolvedValue((() => {
    const bars = (hit1430: boolean) => ['10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30', '15:00']
      .map((bar, i) => ({
        bar, label: bar === '14:30' ? '14:30（最后可交易根）' : bar, why: '测试判据',
        tradable: bar !== '15:00',
        entry_ok: (bar === '10:00' && !hit1430) || (bar === '14:30' && hit1430),
        macd_golden_cross: (bar === '10:00' && !hit1430) || (bar === '14:30' && hit1430),
        bottom_fractal: (bar === '10:00' && !hit1430) || (bar === '14:30' && hit1430),
        stale: false, volume_ratio: 1.2,
        volume_pass: (bar === '10:00' && !hit1430) || (bar === '14:30' && hit1430),
        reason: null, source: '测试', open: 100 + i, high: 101 + i,
        low: 99 + i, close: 100 + i, volume: 1000, pct_change: 0.5,
      }))
    const judgment = (hit: boolean) => ({
      available: true, day: '2026-11-30', preferred_day: '2026-12-02', fallback: true,
      fallback_note: '12-02 未收线，改用 11-30 真实样本',
      code: hit ? '000596' : '000333', name: hit ? '古井贡酒' : '美的集团',
      hit, hit_found: hit, first_signal_bar: hit ? '14:30' : '10:00',
      bar_1430: bars(hit)[6], bars: bars(hit), bar_count: 8, source: '测试', error: '',
    })
    return {
      mode: 'drill', disclaimer: '演练模式 · 不产生真实交易',
      isolation: { writes: [], live_calls: [], note: '只读测试' },
      selection_day: '2026-12-01', preferred_trade_day: '2026-12-02', samples_note: '真实样本说明',
      pool: {
        available: true, day: '2026-12-01', source: '测试',
        stages: [{ key: 'market_snapshot', label: '全市场快照', why: '先拿全市场底表',
          in: null, out: 10, dropped: null, failed: null, missing: null, elapsed_s: 1.2, error: null }],
        counts: { market: 10, after_liquidity: 8, after_risk: 6, available: 5, buy: 2, candidates: 0 },
        candidates: [],
        excluded: { detail_available: true,
          counts: { gate_failed: 1, liquidity_dropped: 2, risk_dropped: 1, no_snapshot: 0 },
          liquidity: [{ code: '000002', name: '万科A', stage: 'liquidity', reason: '成交额不足' }],
          risk: [{ code: '000003', name: '风险票', stage: 'risk', reason: '妖股判据命中' }],
          gate: [{ code: '000895', name: '双汇发展', stage: 'three_step', reason: '威科夫 0/4' }],
          failures: [], note: '测试明细' },
        notes: [], note: '当日无票通过三步法',
      },
      judgment: { hit: judgment(true), miss: judgment(false),
        bar_closes: ['10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30', '15:00'],
        tradable_bars: ['10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30'] },
      sizing: {
        available: true, code: '000596', day: '2026-11-30', total_asset: 1000000,
        atr: 5.376, entry_price: 103.1, struct_stop: 99.08,
        computed: { tier: '②', position_ratio: 0.04, quantity: 300, clipped_stop: 95.0364,
          atr_pct: 0.052, stop_pct: 0.079, trade_risk: 0.0031, raw_qty: 387.97 },
        violations: [], error: '', formula: '仓位公式', struct_stop_source: '测试结构位',
      },
      pricing: {
        available: true, code: '000596', day: '2026-11-30', bar: '14:30',
        basis_price: 103.1, tick: 0.01, raw_price: 103.11,
        limit: { prev_close: 104.66, up: 115.13, down: 94.19 },
        cage: { supported: true, base: 103.1, ratio: 0.02, upper: 105.16, board: 'main' },
        clamps: [], final_price: 103.11, amount: 30933, position_pct: 0.0309, error: '', note: '测试口径',
      },
      reference_sheet: { sheet_id: 1, trade_date: '2026-11-27', code: '000333',
        name: '美的集团', status: 'approved', quantity: 500, position_ratio: 0.05,
        tier: '①', clipped_stop: 88.0615, total_asset: 1000000 },
      routing: {
        window: '14:30–14:50', manual_steps: ['判定', '草稿', '人工确认', '执行', '发送', '认领', '回填'],
        auto_steps: ['判定', '草稿', '自动批准', '自动执行', '自动发送', '认领', '回填'],
        difference: '区别只在谁点发送',
        mock: { code: '000596', name: '古井贡酒', direction: '买入', price: 103.11,
          quantity: 300, order_ref: 'WT-DRILL-20261130-000596', note: '模拟界面' },
      },
    }
  })()),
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
import ChanDrill from '../views/ChanDrill.vue'
import { getChanReview, getChanDrill } from '../api/chan'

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

  it('后版口径对照面板并列两套候选并披露暴雷判据边界', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    const panel = w.find('[data-test="caliber-compare"]')
    expect(panel.exists()).toBe(true)
    const text = panel.text()
    // 两套口径同时可见（缓存池候选 / 后版口径候选）
    expect(text).toContain('缓存池候选')
    expect(text).toContain('后版口径候选')
    // 差异票与剔除原因
    expect(text).toContain('三步法闸')
    expect(text).toContain('蓝筹轨日均额 2.5亿')
    // 第 4 条边界：关键词暴雷判据未接入必须写在页面上
    expect(text).toContain('关键词暴雷判据未接入')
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
    // 妖股判据展示列（2026-12-01）：列头标注不复权口径，命中给红标、未命中显示数值
    expect(txt).toContain('20日涨停次数(不复权)')
    expect(txt).toContain('20日振幅%(不复权)')
    expect(txt).toContain('60日涨幅%(不复权)')
    expect(txt).toContain('MA20乖离%(不复权)')
    expect(txt).toContain('妖股判据(不复权)')
    expect(txt).toContain('85.60')
    expect(txt).toContain('128.40')
    // 未命中票的数值照常显示；缺数据（60 日涨幅 null）显示「—」
    expect(txt).toContain('9.54')
    // 命中的判据必须以醒目徽章呈现（不是普通文本）
    const hitBadges = w.findAll('.badge-red').filter(b => b.text().includes('20日3次涨停'))
    expect(hitBadges.length).toBe(1)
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
    // 12 行表被折叠包裹，2 行短表保持裸表格（只数报告正文；后版口径对照卡片
    // 有自己的表格，不属于报告 markdown 渲染范围）
    expect(w.findAll('.md-table-fold table').length).toBe(1)
    expect(w.findAll('article table').length).toBe(2)
  })

  it('三套口径并列：报告两池标「仅观察」，实盘出池标「参与建单」并给 _v1.2 指纹', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    expect(w.find('[data-test="pools-compare"]').exists()).toBe(true)
    expect(w.find('[data-test="pool-report_core"]').text()).toContain('仅观察 · 不建单')
    expect(w.find('[data-test="pool-report_backup"]').text()).toContain('仅观察 · 不建单')
    expect(w.find('[data-test="pool-report_backup"]').text()).toContain('半达标补位')
    const live = w.find('[data-test="pool-live_pool"]').text()
    expect(live).toContain('参与 14:30 建单')
    expect(live).toContain('3')
    expect(w.find('[data-test="pools-compare"]').text()).toContain('8f6dec37d263c766')
  })

  it('数据下限显式展示：日线 60 根写在复核区，排除 0 也写 0', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    const el = w.find('[data-test="data-limit"]')
    expect(el.exists()).toBe(true)
    expect(el.text()).toContain('日线 ≥60 根')
    expect(el.text()).toContain('30 分钟 ≥30 根')
    expect(w.find('[data-test="excluded-count"]').text()).toBe('0')
  })

  it('自由输入日期三分判定：交易日可查 / 非交易日 / 超出覆盖不给重算', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    const input = w.find('[data-test="review-date-input"]')
    const status = () => w.find('[data-test="review-date-status"]').text()
    const rebuildBtn = () => w.find('[data-test="review-date-rebuild"]')

    await input.setValue('2026-11-25')
    expect(status()).toContain('有归档复盘')
    expect((rebuildBtn().element as HTMLButtonElement).disabled).toBe(false)

    await input.setValue('2026-11-20')          // 区间内但不在交易日历
    expect(status()).toContain('非交易日')
    expect((rebuildBtn().element as HTMLButtonElement).disabled).toBe(true)

    await input.setValue('2024-01-02')          // 早于覆盖起点
    expect(status()).toContain('超出缓存覆盖')
    expect((rebuildBtn().element as HTMLButtonElement).disabled).toBe(true)

    await input.setValue('2026-11-18')
    expect(status()).toContain('交易日且有缓存')
    await w.find('[data-test="review-date-jump"]').trigger('click')
    await flushPromises()
    expect((w.find('select').element as HTMLSelectElement).value).toBe('2026-11-18')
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

  it('回测列表有删除入口：二次确认后调用删除接口（级联+审计由后端做）', async () => {
    const { getChanBacktestRuns, deleteChanBacktest } = await import('../api/chan')
    vi.mocked(getChanBacktestRuns).mockResolvedValue([{
      id: 8, name: '组合回测', start_date: '2026-11-01', end_date: '2026-11-27',
      status: 'completed', n_symbols: 120, coverage_from: '2025-02-28',
    }])
    const confirmMock = vi.fn((_msg?: string) => true)
    vi.stubGlobal('confirm', confirmMock)
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[2].trigger('click')
    await flushPromises()

    const btn = w.find('[data-test="chan-backtest-delete"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()

    expect(confirmMock).toHaveBeenCalled()
    // 确认文案必须讲清「级联删产物、不可恢复」
    expect(String(confirmMock.mock.calls[0][0])).toContain('不可恢复')
    expect(deleteChanBacktest).toHaveBeenCalledWith(8, { operator: '页面删除' })
    expect(w.text()).toContain('已删除回测')
    vi.unstubAllGlobals()
  })

  it('回测删除二次确认取消时不动接口', async () => {
    const { getChanBacktestRuns, deleteChanBacktest } = await import('../api/chan')
    vi.mocked(getChanBacktestRuns).mockResolvedValue([{
      id: 9, name: '组合回测', start_date: '2026-11-01', end_date: '2026-11-27',
      status: 'completed', n_symbols: 120, coverage_from: '2025-02-28',
    }])
    const confirmMock = vi.fn(() => false)
    vi.stubGlobal('confirm', confirmMock)
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[2].trigger('click')
    await flushPromises()

    await w.find('[data-test="chan-backtest-delete"]').trigger('click')
    await flushPromises()
    expect(deleteChanBacktest).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })
})

describe('ChanLive.vue — 缠论实盘页', () => {
  beforeEach(() => vi.clearAllMocks())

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

  it('展示引擎在线状态 / 最近成功 / 账户持仓同步（只读台账，不阻塞）', async () => {
    const w = mount(ChanLive)
    await flushPromises()
    const panel = w.find('[data-test="chan-engine-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('通达信 TQ · 在线')
    expect(panel.text()).toContain('账户持仓 1 只')
    // 失败原因必须可读（不是「执行失败」这类兜底文案）
    expect(panel.text()).toContain('桥端口无监听')
    // 账户归属必须显式：不能让用户把平台账户的持仓当成缠论的（三态 unknown）
    expect(panel.text()).toContain('账户 ******1234（是否共用无法判定）')
    expect(w.find('[data-test="chan-account-shared"]').exists()).toBe(true)
    // 账户持仓明细（可卖数量单独可见，T+1 锁定能看出来）
    expect(panel.text()).toContain('000001')
    expect(panel.text()).toContain('800')
  })

  it('候选票池面板明示「缠论票池 ≠ 条件选股池」与两套市值口径', async () => {
    const w = mount(ChanLive)
    await flushPromises()
    const panel = w.find('[data-test="chan-universe-panel"]')
    expect(panel.exists()).toBe(true)
    // 默认关闭：票池 = 冻结缓存，不能让人以为已经在跑全市场重建
    expect(panel.text()).toContain('冻结缓存')
    // 两套口径必须在页面上同时可见，避免两边打架时被当成故障排查
    expect(panel.text()).toContain('缠论票池 ≠ 条件选股池')
    expect(panel.text()).toContain('总市值')
    expect(panel.text()).toContain('流通市值')
  })

  it('探测按钮触发显式探测（探活 + 持仓快照）', async () => {
    const { probeChanEngine } = await import('../api/chan')
    const w = mount(ChanLive)
    await flushPromises()
    const btn = w.findAll('button').find(b => b.text() === '探测引擎')
    expect(btn).toBeTruthy()
    await btn!.trigger('click')
    await flushPromises()
    expect(probeChanEngine).toHaveBeenCalledWith({ engine: 'tdx_tq', mode: 'live' })
  })

  it('账户未锁定：chip 明示未锁定且提示会被拦下', async () => {
    const { getChanEngineStatus } = await import('../api/chan')
    const base = await (getChanEngineStatus as any).getMockImplementation()()
    const unlocked = {
      ...base,
      engines: base.engines.map((e: any) => ({
        ...e, account: { ...e.account, locked: false, shared_with_platform: null },
      })),
    }
    ;(getChanEngineStatus as any).mockResolvedValueOnce(unlocked)
    const w = mount(ChanLive)
    await flushPromises()
    const chip = w.find('[data-test="chan-engine-account"]')
    expect(chip.text()).toContain('未锁定')
    const warn = w.find('[data-test="chan-account-shared"]')
    expect(warn.text()).toContain('下单会被拒绝')
    // 通达信不能枚举 → 必须明确引导手填 + 校验通过才写盘
    expect(warn.text()).toContain('手填资金账号')
    expect(warn.text()).toContain('校验通过才写盘')
    expect(warn.text()).toContain('无需重启')
    // 拉取账户入口必须在页面上（引导可操作）
    expect(w.find('[data-test="chan-account-fetch"]').exists()).toBe(true)
  })

  it('账户与平台同一账户：显著提示共用资金/持仓，并说明互斥不隔离', async () => {
    const { getChanEngineStatus } = await import('../api/chan')
    const base = await (getChanEngineStatus as any).getMockImplementation()()
    const same = {
      ...base,
      engines: base.engines.map((e: any) => ({
        ...e,
        account: {
          ...e.account, locked: true, source: 'chan', shared_with_platform: true,
          platform_scope: {
            ...e.account.platform_scope,
            state: 'same', label: '与平台同一账户', shared: true,
            chan_configured: true, chan_value: '******1234',
            basis: '平台 tq_trade.account 与缠论 chan.account.tdx 相同（******1234）',
            consequence: '交易互斥只防两套系统同时下单，不隔离资金与持仓',
          },
        },
      })),
    }
    ;(getChanEngineStatus as any).mockResolvedValueOnce(same)
    const w = mount(ChanLive)
    await flushPromises()
    expect(w.find('[data-test="chan-engine-account"]').text())
      .toContain('账户 ******1234（与平台同一账户）')
    const warn = w.find('[data-test="chan-account-shared"]')
    expect(warn.attributes('data-scope')).toBe('same')
    expect(warn.text()).toContain('资金与持仓共用')
    expect(warn.text()).toContain('不隔离资金与持仓')
    // 根治方法必须可操作：改平台侧账号，不是只锁 chan.account
    expect(warn.text()).toContain('tq_trade.account')
    expect(warn.text()).toContain('不能把两个系统分家')
  })

  it('账户已隔离：chip 标已隔离且不弹共用告警', async () => {
    const { getChanEngineStatus } = await import('../api/chan')
    const base = await (getChanEngineStatus as any).getMockImplementation()()
    const different = {
      ...base,
      engines: base.engines.map((e: any) => ({
        ...e,
        account: {
          ...e.account, locked: true, source: 'chan', shared_with_platform: false,
          platform_scope: {
            ...e.account.platform_scope,
            state: 'different', label: '已与平台隔离', shared: false,
            chan_configured: true, chan_value: '******3344',
            basis: '平台 tq_trade.account 为 ******1234、缠论 chan.account.tdx 为 ******3344',
            consequence: '两套系统读写不同账户，资金与持仓互不影响',
          },
        },
      })),
    }
    ;(getChanEngineStatus as any).mockResolvedValueOnce(different)
    const w = mount(ChanLive)
    await flushPromises()
    expect(w.find('[data-test="chan-engine-account"]').text())
      .toContain('账户 ******1234（已隔离）')
    expect(w.find('[data-test="chan-account-shared"]').exists()).toBe(false)
  })

  it('拉取账户：列出候选（账号/名称/可达）并可锁定该账户', async () => {
    const { listChanAccounts, bindChanAccount } = await import('../api/chan')
    const w = mount(ChanLive)
    await flushPromises()
    const fetchBtn = w.find('[data-test="chan-account-fetch"]')
    await fetchBtn.trigger('click')
    await flushPromises()
    expect(listChanAccounts).toHaveBeenCalledWith({ engine: 'tdx_tq', mode: 'live' })
    const modal = w.find('[data-test="chan-account-modal"]')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('6611223344')
    // 已生效那行的按钮禁用 → 只点未选中项对应的按钮
    const btns = modal.findAll('button')
      .filter(b => b.text() === '锁定该账户' && b.attributes('disabled') === undefined)
    expect(btns.length).toBe(1)
    await btns[0].trigger('click')
    await flushPromises()
    expect(bindChanAccount).toHaveBeenCalledWith(
      { engine: 'tdx_tq', account: '6611223344', mode: 'live' })
  })

  it('命令单：草稿可删除（二次确认），已提交/已成交只给隐藏', async () => {
    const { getChanSheets, deleteChanSheet, hideChanSheet } = await import('../api/chan')
    vi.mocked(getChanSheets).mockResolvedValue([{
      id: 11, trade_date: '2026-11-27', code: '000001', name: '平安银行',
      signal_name: 'CHAN_B2', signal_type: 'OPEN', target_ratio: 0.05,
      stop_price: 10, tier: '①', status: 'draft', engine: null,
      risk_checks: null, snapshot: { quantity: 1000 },
    }])
    const confirmMock = vi.fn((_msg?: string) => true)
    vi.stubGlobal('confirm', confirmMock)
    const w = mount(ChanLive)
    await flushPromises()

    const del = w.find('[data-test="chan-sheet-delete"]')
    expect(del.exists()).toBe(true)
    expect(w.find('[data-test="chan-sheet-hide"]').exists()).toBe(false)
    await del.trigger('click')
    await flushPromises()
    expect(String(confirmMock.mock.calls[0][0])).toContain('不可恢复')
    expect(deleteChanSheet).toHaveBeenCalledWith(11, { operator: '页面删除' })
    expect(hideChanSheet).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('已提交的单不能删，只能隐藏；隐藏后可用「显示已隐藏」切换查看并恢复', async () => {
    const { getChanSheets, deleteChanSheet, hideChanSheet } = await import('../api/chan')
    const row = {
      id: 12, trade_date: '2026-11-27', code: '600519', name: '贵州茅台',
      signal_name: 'CHAN_B2', signal_type: 'OPEN', target_ratio: 0.05,
      stop_price: 1400, tier: '②', status: 'submitted', engine: 'tdx_tq',
      risk_checks: null, snapshot: { quantity: 100 }, hidden: false,
    }
    vi.mocked(getChanSheets).mockResolvedValue([row])
    const confirmMock = vi.fn((_msg?: string) => true)
    vi.stubGlobal('confirm', confirmMock)
    const w = mount(ChanLive)
    await flushPromises()

    expect(w.find('[data-test="chan-sheet-delete"]').exists()).toBe(false)
    await w.find('[data-test="chan-sheet-hide"]').trigger('click')
    await flushPromises()
    expect(deleteChanSheet).not.toHaveBeenCalled()
    expect(hideChanSheet).toHaveBeenCalledWith(12, { hidden: true, operator: '页面操作' })

    // 勾选「显示已隐藏」→ 带 include_hidden 重新拉取，隐藏行显示徽章 + 恢复按钮
    vi.mocked(getChanSheets).mockResolvedValue([{ ...row, hidden: true }])
    await w.find('[data-test="chan-sheet-show-hidden"]').setValue(true)
    await flushPromises()
    expect(getChanSheets).toHaveBeenLastCalledWith(undefined, true)
    expect(w.text()).toContain('已隐藏')
    const undo = w.find('[data-test="chan-sheet-unhide"]')
    expect(undo.exists()).toBe(true)
    await undo.trigger('click')
    await flushPromises()
    expect(hideChanSheet).toHaveBeenLastCalledWith(12, { hidden: false, operator: '页面操作' })
    vi.unstubAllGlobals()
  })

  it('提供「演练/教程」独立入口：打开不改变实盘面板，关闭后保留已加载数据', async () => {
    const w = mount(ChanLive)
    await flushPromises()
    expect(w.find('[data-test="chan-drill-open"]').exists()).toBe(true)
    await w.find('[data-test="chan-drill-open"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('演练模式 · 不产生真实交易')
    expect(w.text()).toContain('三步流程')
    // 关闭只隐藏，不销毁；再次打开不重复请求
    await w.find('.drill-close').trigger('click')
    await flushPromises()
    expect((w.find('.drill-overlay').element as HTMLElement).style.display).toBe('none')
    const calls = vi.mocked(getChanDrill).mock.calls.length
    await w.find('[data-test="chan-drill-open"]').trigger('click')
    await flushPromises()
    expect((w.find('.drill-overlay').element as HTMLElement).style.display).not.toBe('none')
    expect(vi.mocked(getChanDrill).mock.calls.length).toBe(calls)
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

describe('ChanDrill.vue — 演练模式', () => {
  beforeEach(() => vi.clearAllMocks())

  it('显著标识演练模式，且五步（含总览）都能切换', async () => {
    const w = mount(ChanDrill)
    await flushPromises()
    expect(w.text()).toContain('演练模式 · 不产生真实交易')
    expect(w.text()).toContain('三步流程')
    const steps = w.findAll('.drill-step-btn')
    expect(steps).toHaveLength(5)
    await steps[1].trigger('click')
    expect(w.text()).toContain('第一步：收盘后选票')
    await steps[2].trigger('click')
    expect(w.text()).toContain('第二步：次日 8 根 30 分钟 bar 逐根判定')
    await steps[3].trigger('click')
    expect(w.text()).toContain('第三步：14:30 命中后')
    await steps[4].trigger('click')
    expect(w.text()).toContain('第四步：下单的两条路')
  })

  it('模拟弹窗只推进前端状态：发送 → 认领 → 成交回填，不再请求接口', async () => {
    const w = mount(ChanDrill)
    await flushPromises()
    const callsAfterLoad = vi.mocked(getChanDrill).mock.calls.length
    await w.findAll('.drill-step-btn')[4].trigger('click')

    await w.find('[data-test="drill-confirm"]').trigger('click')
    await w.find('[data-test="drill-execute"]').trigger('click')
    expect(w.text()).toContain('待发送（弹窗已填单）')

    await w.find('[data-test="drill-send"]').trigger('click')
    expect(w.text()).toContain('已发送 · 待认领')
    await w.find('[data-test="drill-claim"]').trigger('click')
    expect(w.text()).toContain('已认领委托号')
    await w.find('[data-test="drill-fill"]').trigger('click')
    expect(w.text()).toContain('已成交（模拟回填）')

    // 整个发送/认领/回填过程没有再调用后端
    expect(vi.mocked(getChanDrill).mock.calls.length).toBe(callsAfterLoad)
  })
})
