import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { getCurrentInstance, reactive } from 'vue'

const routerMock = vi.hoisted(() => ({ push: vi.fn() }))

vi.mock('vue-router', () => ({
  // 还原 Vue Router 真实注入语义：useRouter() 只在 setup() 期间返回 router，
  // 事件回调里调用返回 undefined（防止「建单」深链再次把 useRouter 写进回调）。
  useRoute: () => reactive({ path: '/chan-review', name: 'chan-review' }),
  useRouter: () => getCurrentInstance() ? routerMock : undefined,
  RouterLink: { props: ['to'], template: '<a><slot /></a>' },
}))

// 按需补 1m 缺口：只替换这一个导出，其余 ../api 导出保持真实（避免影响同文件其他页面）
vi.mock('../api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api')>()),
  backfillLiveMinute: vi.fn(),
}))

// 候选对照结果（异步任务 done 状态下挂在 result 上）
const caliberPayload = vi.hoisted(() => ({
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
  counts: { buy: 13, cache_candidates: 1, vendor_candidates: 1, liquidity_kept: 1,
    diff_vendor_only: 1, diff_cache_only: 0, diff_vendor_dropped: 1 },
  thresholds: {}, market_liquidity: {}, screener: {}, no_snapshot: [],
  vendor_available: true, diff_available: true,
  note: '暴雷判据目前只有行情形态代理（仅提示，不硬排除）；妖股判据按当日行情逐日判定。',
}))

// 链路现状：30 分钟覆盖已合并成一条池口径（分档计数 + 完整名单）
const chainCoveragePayload = vi.hoisted(() => ({
  caliber_mode: 'market_first',
  day: '2026-12-02',
  legacy: { chain: 'legacy', pool_source: 'cache_files', note: '缓存票池' },
  market_first: {
    chain: 'market_first', pool_source: 'tq_full_market',
    built_at: '2026-12-02T22:04:36', ok: true,
    pool_size: 5582, after_liquidity: 228, after_risk: 212,
    available_codes: 212, buy_count: 0, candidates: 0, passed: [],
    minute30: 2,
    minute30_coverage: {
      pool_total: 411, ready: 407, not_ready: 4,
      by_reason: {
        placeholder: { count: 2, codes: ['600415', '600438'] },
        no_day_bar: { count: 1, codes: ['688018'] },
        day_close_mismatch: { count: 1, codes: ['688019'] },
      },
      by_reason_labels: {
        placeholder: '占位行（当日 8 根 OHLCV 全同）',
        no_day_bar: '无当日根',
        day_close_mismatch: '与日线收盘不符',
      },
      text: '当日 30 分钟覆盖：池 411 只中未就绪 4 只',
    },
    timings: {}, stages: [], notes: [], error: null,
  },
  note: '默认主线＝当日全市场筛选',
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
      label: '报告核心池', source: '三步法（缠论核心规则）',
      rule: '双达标（威科夫≥2 且 均线≥5）＋ 核心池上限 3 只', trades: false, count: 1, codes: ['600027'], items: [],
    },
    report_backup: {
      label: '报告补充自选池', source: '三步法（缠论核心规则）',
      rule: '半达标补位', trades: false, count: 2, codes: ['600028', '600029'],
      items: [], kind: '半达标补位',
    },
    live_pool: {
      label: '实盘出池', source: '缠论实盘出池（逐票过闸）',
      rule: '威科夫≥2 且 均线≥5；无上限', trades: true, count: 3,
      codes: ['600027', '600030', '600031'], items: [],
    },
    note: '报告两池仅观察、不建单；实盘只认实盘出池。',
  }),
  getChanReviewIntraday: vi.fn().mockResolvedValue({
    date: '2026-11-25', trade_date: '2026-11-26',
    candidates: [], rows: [], note: '该日无三步选股候选',
  }),
  getChanReview: vi.fn().mockResolvedValue({ date: '2026-11-25', markdown: '# 复盘\n测试内容' }),  rebuildChanReview: vi.fn(),
  getChanReviewCaliber: vi.fn().mockResolvedValue(caliberPayload),
  // 异步任务化（2026-12-02）：页面提交任务后轮询状态，不再同步等待完整结果
  submitChanReviewCaliber: vi.fn().mockResolvedValue({
    job_id: '2026-11-25', day: '2026-11-25', status: 'done',
    stage: 'done', stage_label: '完成', elapsed_s: 0.2, cached: true, reused: false,
    result: caliberPayload,
  }),
  getChanReviewCaliberJob: vi.fn().mockResolvedValue({
    job_id: '2026-11-25', day: '2026-11-25', status: 'done',
    stage: 'done', stage_label: '完成', elapsed_s: 0.2, cached: true,
    result: caliberPayload,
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
      妖股判据: true, 暴雷判据: true,
    },
    note: '缠论票池按缠论自有口径筛选：总市值分档、换手率区间、'
      + '近 20 日均额×量能系数、妖股/暴雷判据，不设次新剔除。',
  }),
  rebuildChanUniverse: vi.fn(),
  // 30 分钟覆盖：默认返回部分未就绪的池口径（旧的两条 note 已合并成这一条）
  getChanChain: vi.fn().mockResolvedValue(chainCoveragePayload),
  runChanChain: vi.fn(),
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
  reconcileFrozenChanSheet: vi.fn().mockResolvedValue({
    ok: true, outcome: 'filled', status: 'filled', filled_qty: 1000,
    filled_price: 10.2, message: '柜台全成，已回填 1000 股',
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
   backfillChanMin30: vi.fn().mockResolvedValue({
     ok: true, day: '2026-11-27', requested: 3, already_ready: 3, done: 0,
     failed_count: 0, by_reason_text: {}, elapsed_s: 0.1,
   }),
   getChanHoldingsCurve: vi.fn().mockResolvedValue({ rows: [] }),
   getChanHoldings: vi.fn().mockResolvedValue({ rows: [], asof: '', note: '' }),
   getChanReconcile: vi.fn().mockResolvedValue({ last_run_at: null, open: [], fix_min_days: 2 }),
   runChanReconcile: vi.fn().mockResolvedValue({ ok: true, n_diff: 0 }),
   fixChanReconcile: vi.fn().mockResolvedValue({ ok: true, applied: false }),
   // 复盘第七节：当前接入账户持仓（默认历史口径，避免影响既有用例）
   getChanAccountHoldings: vi.fn().mockResolvedValue({
     date: '2026-11-25', today: '2026-12-02', is_current: false, mode: 'archive',
     source: '柜台持仓只读探测（chan_engine_probe）',
     account: { engine: 'tdx_tq', mode: 'live', label: '****7321' },
     snapshot: null, positions: [],
     summary: { n_positions: 0, n_chan: 0, n_external: 0, n_authorized: 0,
                n_unauthorized: 0, market_value: null },
     note: '历史日期：第七节保持归档快照（非当前账户）', warnings: [],
   }),
   setChanPositionScope: vi.fn().mockResolvedValue({
     ok: true, code: '300286', enabled: true, changed: true,
   }),
   // 两级判定口径：① 出池口径（六道闸开/关）→ ② 30 分钟确认（a/b/c/d）
   getChanEntryProfile: vi.fn().mockResolvedValue({
     entry_profile: 'strict', entry_profile_label: '严格口径',
     switches: { weekly_trend: true, amount_min: true, structure_target_r: true,
                 market_breadth: true, growth_line: true, same_sector: true,
                 time_stop: true, fake_breakdown_reduce: true },
     gates: [], hold: [], cache_tag: 'strict:11111111',
     in_flight: { known: true, count: 0, items: [] },
   }),
   setChanEntryProfile: vi.fn().mockResolvedValue({
     entry_profile: 'loose', entry_profile_label: '宽松口径',
     switches: { weekly_trend: false, amount_min: false, structure_target_r: false,
                 market_breadth: false, growth_line: false, same_sector: false,
                 time_stop: false, fake_breakdown_reduce: false },
     gates: [], hold: [], cache_tag: 'loose:00000000',
     in_flight: { known: true, count: 0, items: [] },
     changed: true, from: 'strict', to: 'loose',
   }),
   getChanConfirmMode: vi.fn().mockResolvedValue({
     confirm_mode: 'last_bar', confirm_mode_label: '只认 14:30 单根（严格）',
     modes: [
       { key: 'last_bar', label: '只认 14:30 单根（严格）', description: '只看 14:30 那根', current: true },
       { key: 'any_bar', label: '盘中任一根成立', description: '10:00–14:30 逐根判', current: false },
       { key: 'state_bar', label: '14:30 状态确认', description: '14:30 时 DIF 仍在 DEA 上方', current: false },
       { key: 'alive_bar', label: '盘中成立 + 14:30 仍在', description: '允许成立→消失→又成立', current: false },
     ],
     options: ['last_bar', 'any_bar', 'state_bar', 'alive_bar'],
     scope_note: '全局开关：复盘与实盘同源', inherited_by_live: true,
   }),
   setChanConfirmMode: vi.fn().mockResolvedValue({
     confirm_mode: 'state_bar', confirm_mode_label: '14:30 状态确认',
     modes: [], options: [], scope_note: '', inherited_by_live: true,
     changed: true, from: 'last_bar', to: 'state_bar',
   }),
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
       assets: {
         ok: true, at: '2026-12-01T10:31:05+08:00',
         last_ok_at: '2026-12-01T10:31:05+08:00', age_seconds: 12,
         total_asset: 1000000, available: 250000, market_value: 750000,
         balance: 1000000, frozen: 0, error: null,
       },
       account: {
         engine: 'tdx_tq', channel: 'tdx', account: '8899001234',
         label: '******1234', source: 'platform', shared_with_platform: null,
         platform_scope: {
           state: 'unknown', label: '无法判定是否共用', shared: null,
           platform_field: '平台账户', chan_field: '缠论账户',
           platform_configured: true, chan_configured: false,
           platform_value: '******1234', chan_value: '',
           basis: '缠论账户 为空；TQ 不提供账号枚举，读不出客户端当前登录账号',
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
       platform_field: '平台账户', chan_field: '缠论账户',
       platform_configured: true, chan_configured: true,
       platform_value: '******1234', chan_value: '******3344',
       basis: '平台账户 为 ******1234、缠论账户 为 ******3344',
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
import { getChanReview, getChanDrill, getChanAccountHoldings, setChanPositionScope,
  submitChanReviewCaliber, getChanReviewCaliberJob, getChanChain,
  getChanReviewIntraday, getChanSignals } from '../api/chan'
import { backfillLiveMinute } from '../api'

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

  it('两级判定口径按顺序渲染：①出池 → ②确认；① 为 0 时显式提示 ② 无输入', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    const card = w.find('[data-test="chan-profile-cascade"]')
    expect(card.exists()).toBe(true)
    expect(card.text()).toContain('① 出池口径')
    expect(card.text()).toContain('② 30分钟确认')
    // 第一级：默认严格口径 + 六道闸全开
    expect(w.find('[data-test="chan-entry-profile-chip"]').text()).toContain('严格口径')
    expect(card.text()).toContain('六道入场闸 6/6 开')
    // 第二级：a/b/c/d 四个模式按钮（b/c/d 即本次沟通的三种新口径）
    expect(w.find('[data-test="chan-confirm-mode-any_bar"]').text()).toContain('b')
    expect(w.find('[data-test="chan-confirm-mode-state_bar"]').text()).toContain('c')
    expect(w.find('[data-test="chan-confirm-mode-alive_bar"]').text()).toContain('d')
    // 默认 mock 出池 0 → 第二级没有输入，必须直说「调②无用」
    expect(w.find('[data-test="chan-cascade-chain"]').text()).toContain('没有候选可确认')
    expect(w.find('[data-test="chan-cascade-chain"]').text()).toContain('应先放宽①')
  })

  it('两级串联数字链：① 出池 3 只 → ② 确认成立 1 只（同一份判定的产出与输入）', async () => {
    const mkRow = (code: string, ok: boolean, bar: string | null) => ({
      code, name: code, buy_signal: '一买', entry_price: 10, stop_loss: 9,
      wyckoff_score: 2, ma_score: 5, judge_date: '2026-11-26', judge_status: 'ok',
      entry_ok: ok, bottom_fractal: ok, macd_golden_cross: ok, stale: false,
      volume_ratio: 1.2, volume_pass: true, volume_threshold: 1,
      judge_detail: null, ordered: false, filled: false, order: null,
      blocked_at: null, source: '重算', first_signal_bar: bar,
    })
    const rows = [mkRow('600000', true, '10:30'), mkRow('600001', false, null),
                  mkRow('600002', false, null)]
    vi.mocked(getChanReviewIntraday).mockResolvedValueOnce({
      date: '2026-11-25', trade_date: '2026-11-26',
      candidates: rows, rows, note: null,
    } as never)
    const w = mount(ChanReview)
    await flushPromises()
    const chain = w.find('[data-test="chan-cascade-chain"]').text()
    expect(chain).toContain('出池 3 只')
    expect(chain).toContain('确认成立 1 只')
    expect(chain).toContain('10:30')
  })

  it('30 分钟覆盖合并成一条口径：分档展开、达标票降为子标签', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    expect(w.find('[data-test="chan-min30-coverage"]').exists()).toBe(true)
    expect(w.find('[data-test="chan-min30-coverage-text"]').text())
      .toBe('当日 30 分钟覆盖：池 411 只中未就绪 4 只')
    // 旧的两条 note 文案不再出现
    expect(w.text()).not.toContain('30分钟K缺根')
    expect(w.text()).not.toContain('池内仍有')
    // 「达标票缺根」降级成覆盖条里的子标签
    expect(w.find('[data-test="chan-min30-target-tag"]').text()).toContain('达标票口径缺根 2')
    // 分档：计数与完整名单一致，前端不拼算
    expect(w.find('[data-test="chan-min30-groups"]').exists()).toBe(true)
    expect(w.find('[data-test="chan-min30-group-placeholder"]').text())
      .toContain('占位行（当日 8 根 OHLCV 全同） 2 只：600415、600438')
    expect(w.find('[data-test="chan-min30-group-no_day_bar"]').text()).toContain('无当日根 1 只：688018')
    expect(w.find('[data-test="chan-min30-group-day_close_mismatch"]').text())
      .toContain('与日线收盘不符 1 只：688019')
  })

  it('30 分钟全就绪：只显示一行「全部就绪」，无分档与达标票标签', async () => {
    const ready = JSON.parse(JSON.stringify(chainCoveragePayload))
    ready.market_first.minute30 = 0
    ready.market_first.minute30_coverage = {
      pool_total: 411, ready: 411, not_ready: 0,
      // 故意带一个空档：not_ready==0 时前端必须过滤，不得渲染空分档
      by_reason: { placeholder: { count: 0, codes: [] } },
      by_reason_labels: { placeholder: '占位行（当日 8 根 OHLCV 全同）' },
      text: '当日 30 分钟覆盖：池 411 只全部就绪',
    }
    vi.mocked(getChanChain).mockResolvedValueOnce(ready as never)
    const w = mount(ChanReview)
    await flushPromises()
    expect(w.find('[data-test="chan-min30-coverage-text"]').text())
      .toBe('当日 30 分钟覆盖：池 411 只全部就绪')
    expect(w.find('[data-test="chan-min30-groups"]').exists()).toBe(false)
    expect(w.find('[data-test^="chan-min30-group-"]').exists()).toBe(false)
    expect(w.find('[data-test="chan-min30-target-tag"]').exists()).toBe(false)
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

  it('报告底部免责句换成平台风险提示（不再出现「仅供学习研究」）', async () => {
    const md = '## 一、结论\n\n正文保留内容。\n\n> 数据来源：通达信行情　|　仅供学习研究，不构成投资建议\n'
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    vi.mocked(getChanReview).mockResolvedValueOnce({ date: '2026-11-25', markdown: md })
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()
    expect(w.text()).not.toContain('仅供学习研究')
    expect(w.text()).toContain('据此操作风险自负')
    expect(w.text()).toContain('正文保留内容')
  })

  it('标注受限回放与覆盖起点，不把缓存当全市场历史', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    expect(w.text()).toContain('受限回放')
    expect(w.text()).toContain('2025-02-27')
  })

  it('候选对照面板并列两套候选并披露暴雷判据边界', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    const panel = w.find('[data-test="caliber-compare"]')
    expect(panel.exists()).toBe(true)
    const text = panel.text()
    // 两套候选同时可见（缓存池候选 / 对照候选）
    expect(text).toContain('缓存池候选')
    expect(text).toContain('对照候选')
    // 页面不出现开发期内部词汇
    expect(text).not.toContain('后版')
    expect(text).not.toContain('liquidity_filter')
    expect(text).not.toContain('filter_codes_by_risk')
    // 差异票与剔除原因
    expect(text).toContain('三步法闸')
    expect(text).toContain('蓝筹轨日均额 2.5亿')
    // 第 4 条边界：暴雷判据的边界必须写在页面上
    expect(text).toContain('暴雷判据目前只有行情形态代理')
  })

  it('复盘第二节三步法三张表默认展开，行尾「图」打开结构图（行本身仍跳明细）', async () => {
    const rows = Array.from({ length: 11 }, (_, i) =>
      `| ${String(600000 + i)} | 初筛 | 通过 |`).join('\n')
    const table = `| 代码 | 阶段 | 结论 |\n|---|---|---|\n${rows}\n`
    vi.mocked(getChanReview).mockResolvedValue({
      date: '2026-11-25',
      markdown: `# 复盘\n\n## 二、选股系统三步法执行过程\n\n${table}\n\n## 五、候选池\n\n${table}\n`,
    } as never)
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()
    await vi.waitFor(() => {
      expect(w.findAll('details.md-table-fold').length).toBeGreaterThan(0)
    })

    const folds = w.findAll('details.md-table-fold')
    const openFolds = folds.filter(d => (d.element as HTMLDetailsElement).open)
    expect(openFolds.length).toBeGreaterThan(0)
    expect(folds.length - openFolds.length).toBeGreaterThan(0)
    const btn = openFolds[0].find('button')
    expect(btn.text()).toBe('图')

    await btn.trigger('click')            // 不应触发行跳转
    await new Promise(r => setTimeout(r, 260))
    await flushPromises()
    expect(w.find('[data-test="chan-chart"]').exists()).toBe(true)
    expect(w.find('[data-test="chan-chart"] iframe').attributes('src'))
      .toContain('code=600000')
  })

  it('候选对照任务失败时结束「计算中」并显示明确错误与重试入口', async () => {
    vi.mocked(submitChanReviewCaliber).mockRejectedValue(new Error('对照接口 500'))
    const w = mount(ChanReview)
    await flushPromises()
    const panel = w.find('[data-test="caliber-compare"]')
    expect(panel.find('[data-test="caliber-loading"]').exists()).toBe(false)
    expect(panel.find('[data-test="caliber-error"]').text()).toContain('对照接口 500')
    expect(panel.find('[data-test="caliber-retry"]').exists()).toBe(true)
  })

  it('候选对照任务长时间未完成时停止轮询并提示（阶段 + 已等待 + 不重复计算）', async () => {
    vi.useFakeTimers()
    try {
      const running = {
        job_id: '2026-11-25', day: '2026-11-25', status: 'running' as const,
        stage: 'signals', stage_label: '计算全量信号（首次 1–3 分钟）',
        elapsed_s: 5, cached: false, reused: false,
      }
      vi.mocked(submitChanReviewCaliber).mockResolvedValue(running as never)
      vi.mocked(getChanReviewCaliberJob).mockResolvedValue(running as never)
      const w = mount(ChanReview)
      await vi.advanceTimersByTimeAsync(2_000)
      const loading = w.find('[data-test="caliber-loading"]')
      expect(loading.exists()).toBe(true)
      expect(loading.text()).toContain('当前阶段：计算全量信号')
      await vi.advanceTimersByTimeAsync(16 * 60_000)
      expect(w.find('[data-test="caliber-loading"]').exists()).toBe(false)
      const err = w.find('[data-test="caliber-error"]').text()
      expect(err).toContain('超时')
      expect(err).toContain('不会重复计算')
      w.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('对照组无数据（历史日期取不到快照）时不显示 0 差异结论', async () => {
    vi.mocked(submitChanReviewCaliber).mockResolvedValue({
      job_id: '2026-11-25', day: '2026-11-25', status: 'done',
      stage: 'done', stage_label: '完成', elapsed_s: 1, cached: false, reused: false,
      result: {
        ...caliberPayload,
        vendor_candidates: [],
        diff: { cache_only: [], vendor_only: [], vendor_dropped: [] },
        counts: { buy: 13, cache_candidates: 1, vendor_candidates: null, liquidity_kept: null,
          diff_vendor_only: null, diff_cache_only: null, diff_vendor_dropped: null },
        vendor_available: false,
        vendor_unavailable_reason: '选股池快照日期 2026-12-02 ≠ 目标日 2026-11-25',
        diff_available: false,
      },
    } as never)
    const w = mount(ChanReview)
    await flushPromises()
    const panel = w.find('[data-test="caliber-compare"]')
    expect(panel.find('[data-test="caliber-vendor-unavailable"]').text())
      .toContain('对照组无数据（历史日期取不到当时的选股池快照），本次不做差异对比')
    expect(panel.find('[data-test="caliber-vendor-empty"]').exists()).toBe(true)
    // 不出现「差异 0 只」这类结论性文案
    expect(panel.find('[data-test="caliber-diff-summary"]').exists()).toBe(false)
    expect(panel.text()).not.toContain('差异：对照可入池但平台未选出 0 只')
  })

  it('信号明细显示缠论买点与威科夫评分', async () => {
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

  it('信号明细行提供「建单」入口，打通投研→实盘深链', async () => {
    routerMock.push.mockClear()
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[1].trigger('click')
    await flushPromises()
    const btn = w.find('[data-test="chan-to-live"]')
    expect(btn.exists()).toBe(true)
    expect(btn.text()).toBe('建单')
    await btn.trigger('click')
    expect(routerMock.push).toHaveBeenCalledTimes(1)
    expect(routerMock.push).toHaveBeenCalledWith(expect.objectContaining({
      path: '/chan-live',
      query: expect.objectContaining({ code: '000001', signal: 'CHAN_B2' }),
    }))
  })

  it('「建单」深链保留中文买点语义（类二买不被降级为二买）', async () => {
    const cases = [
      ['一买+Spring', 'CHAN_B1'],
      ['二买+LPS', 'CHAN_B2'],
      ['类二买+SOS', 'CHAN_B2C'],
      ['三买+突破', 'CHAN_B3'],
    ] as const
    for (const [buySignal, expected] of cases) {
      routerMock.push.mockClear()
      vi.mocked(getChanSignals).mockResolvedValueOnce({
        date: '2026-11-25',
        rows: [{ code: '000001', name: '平安银行', date: '2026-11-25', close: 11.2,
                 buy_signal: buySignal, buy_action: '买入' }],
      } as never)
      const w = mount(ChanReview)
      await flushPromises()
      await w.findAll('.tabs .btn')[1].trigger('click')
      await flushPromises()
      await w.find('[data-test="chan-to-live"]').trigger('click')
      expect(routerMock.push).toHaveBeenCalledWith(expect.objectContaining({
        path: '/chan-live',
        query: expect.objectContaining({ code: '000001', signal: expected }),
      }))
      w.unmount()
    }
  })

  it('缠论实盘页按 URL 查询参数预填投研信号', async () => {
    const orig = window.location.search
    Object.defineProperty(window, 'location', {
      value: { ...window.location, search: '?code=600000&name=测试股&date=2026-11-25&signal=CHAN_B2&close=12.34' },
      writable: true, configurable: true,
    })
    try {
      const w = mount(ChanLive)
      await flushPromises()
      const codeLabel = w.findAll('label').find(l => l.text().startsWith('代码'))
      expect((codeLabel!.find('input').element as HTMLInputElement).value).toBe('600000')
      const nameLabel = w.findAll('label').find(l => l.text().startsWith('名称'))
      expect((nameLabel!.find('input').element as HTMLInputElement).value).toBe('测试股')
      w.unmount()
    } finally {
      Object.defineProperty(window, 'location', {
        value: { ...window.location, search: orig },
        writable: true, configurable: true,
      })
    }
  })

  it('信号明细：评级列可按强弱档位排序', async () => {
    vi.mocked(getChanSignals).mockResolvedValueOnce({
      date: '2026-11-25',
      rows: [
        { code: '000001', name: '弱势票', date: '2026-11-25', ma_level: '弱势', ma_score: 1, volume: 1 },
        { code: '000002', name: '强势票', date: '2026-11-25', ma_level: '强势', ma_score: 9, volume: 2 },
        { code: '000003', name: '中性票', date: '2026-11-25', ma_level: '中性', ma_score: 5, volume: 3 },
        { code: '000004', name: '偏弱票', date: '2026-11-25', ma_level: '偏弱', ma_score: 3, volume: 4 },
      ],
    } as never)
    const w = mount(ChanReview)
    await flushPromises()
    await w.findAll('.tabs .btn')[1].trigger('click')
    await flushPromises()
    const th = w.findAll('thead th').find(h => h.text() === '评级')!
    expect(th.exists()).toBe(true)
    const codes = () => w.findAll('tbody tr').map(tr => tr.find('td').text())
    // 首次点击按档位升序：强势 → 偏强 → 中性 → 偏弱 → 弱势（不是中文字符序）
    await th.trigger('click')
    expect(codes()).toEqual(['000002', '000003', '000004', '000001'])
    // 再点降序
    await th.trigger('click')
    expect(codes()).toEqual(['000001', '000004', '000003', '000002'])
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

  it('三套口径并列：报告两池标「仅观察」，实盘出池标「参与建单」，不展示内部指纹', async () => {
    const w = mount(ChanReview)
    await flushPromises()
    expect(w.find('[data-test="pools-compare"]').exists()).toBe(true)
    expect(w.find('[data-test="pool-report_core"]').text()).toContain('仅观察 · 不建单')
    expect(w.find('[data-test="pool-report_backup"]').text()).toContain('仅观察 · 不建单')
    expect(w.find('[data-test="pool-report_backup"]').text()).toContain('半达标补位')
    const live = w.find('[data-test="pool-live_pool"]').text()
    expect(live).toContain('参与 14:30 建单')
    expect(live).toContain('3')
    // 内部实现细节（文件/函数/哈希/外部路径）不再上页面
    const poolsText = w.find('[data-test="pools-compare"]').text()
    expect(poolsText).not.toContain('three_step')
    expect(poolsText).not.toContain('sha256')
    expect(poolsText).not.toContain('8f6dec37d263c766')
    expect(w.find('[data-test="v12-definition"]').exists()).toBe(false)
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

  it('报告关键信息强调：中枢区间/相对位置/风控阈值/铁律四态（且表格粗体不再露星号）', async () => {
    const md = [
      '## 一、大盘环境判断', '',
      '**缠论视角：** 最近中枢[3574-3702]（2026-09-01~2026-11-26，现价已跌破中枢下沿）', '',
      '### 大盘风控底线', '',
      '| 风险信号 | 应对措施 |', '|---|---|',
      '| 上证指数有效跌破 **3608点**（20日线） | 上证生命线 3574.27 破位则清仓观望 |', '',
      '## 九、体系铁律检查', '',
      '| # | 铁律 | 状态 | 说明 |', '|---|---|---|---|',
      '| 1 | 无量化信号不交易 | ❌ 违反 | 当日成交 1 笔 |',
      '| 2 | 买入只在14:30-14:50 | ✅ 通过 | 窗口内建单 |',
      '| 3 | 止损无条件执行 | ⏳ 无法判定 | 缺数据 |',
      '| 4 | 不做ST股 | ➖ 不适用 | 无买入 |',
      '',   // 表格尾部留空行：MD_TABLE_RE 按「以换行结尾的行」匹配
    ].join('\n')
    vi.mocked(getChanReview).mockResolvedValue({ date: '2026-11-25', markdown: md })
    const w = mount(ChanReview)
    await flushPromises()
    await vi.waitFor(() => expect(w.find('.md-st--fail').exists()).toBe(true))

    // 中枢区间与现价相对位置（三种状态各一色，这里验破位态）
    expect(w.find('.md-central').text()).toContain('3574')
    expect(w.find('.md-pos--below').text()).toContain('已跌破中枢下沿')
    // 风控底线表：阈值数字可定位，且不与星号一起显示
    expect(w.find('.md-table--risk').exists()).toBe(true)
    expect(w.find('.md-threshold').text()).toBe('3608点')
    expect(w.text()).not.toContain('**3608点**')
    // 铁律四态
    expect(w.find('.md-st--fail').text()).toContain('违反')
    expect(w.find('.md-st--pass').text()).toContain('通过')
    expect(w.find('.md-st--unknown').text()).toContain('无法判定')
    expect(w.find('.md-st--na').text()).toContain('不适用')
  })

  it('铁律细项：全不适用默认折叠压成一句，违反项摘要上屏且展开为对齐表', async () => {
    const md = [
      '## 九、体系铁律检查', '',
      '| # | 铁律 | 状态 | 说明 |', '|---|---|---|---|',
      '| 1 | 无量化信号不交易 | ➖ 不适用 | 成交买入 0 笔 |',
      '| 5 | 每日每周每月必须复盘 | ❌ 违反 | 近20交易日缺11份 |',
      '',
      '**1. 无量化信号不交易，信号不共振不交易 · 细项**', '',
      '- 1a 无量化信号不交易：➖ 不适用 — 当日无成交买入',
      '- 1b 信号不共振不交易：➖ 不适用 — 当日无成交买入',
      '- 1c 量能不确认不交易：➖ 不适用 — 当日无成交买入',
      '',
      '**5. 每日每周每月必须复盘，不复盘不交易 · 细项**', '',
      '- 5a 每日复盘：❌ 违反 — 近20个交易日缺 11 份',
      '- 5d 不复盘不交易：➖ 不适用 — 缺 0 笔',
      '',
    ].join('\n')
    vi.mocked(getChanReview).mockResolvedValue({ date: '2026-11-25', markdown: md })
    const w = mount(ChanReview)
    await flushPromises()
    await vi.waitFor(() => expect(w.findAll('[data-test="md-subcheck-fold"]').length).toBe(2))

    const folds = w.findAll('[data-test="md-subcheck-fold"]')
    // 全不适用组：摘要一句 + 默认收起，原 bullet 已换成对齐表（展开才可见）
    expect(folds[0].attributes('open')).toBeUndefined()
    expect(folds[0].find('.md-subcheck-detail').text()).toContain('1a–1c 均不适用')
    expect(folds[0].find('.md-subcheck-detail').text()).toContain('当日无成交买入')
    expect(folds[0].find('.md-subcheck-detail').text().match(/当日无成交买入/g)).toHaveLength(1)
    // 有违反组：计数与违反项标红上屏，展开后四列对齐、原文保留
    expect(folds[1].classes()).toContain('md-subcheck-fold--fail')
    expect(folds[1].find('.md-subcheck-count').text()).toContain('违反 1')
    expect(folds[1].find('.md-subcheck-detail').text()).toContain('5a')
    expect(folds[1].find('.md-subcheck-detail').text()).toContain('近20个交易日缺 11 份')
    expect(folds[1].findAll('.md-subcheck-table th').map(th => th.text()))
      .toEqual(['编号', '子判据', '状态', '说明'])
    expect(folds[1].find('.md-subcheck-table .md-st--fail').text()).toContain('违反')
    expect(folds[1].text()).toContain('5d')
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
    await new Promise(r => setTimeout(r, 260))   // 开图去抖 180ms（连点只渲染最后一次）
    await flushPromises()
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

describe('ChanReview.vue — 按需补 1m 缺口（票池口径）', () => {
  it('点[补 1m 缺口] → 用票池代码调 backfillLiveMinute({date,codes})', async () => {
    vi.mocked(backfillLiveMinute).mockResolvedValue({
      ok: true, date: '2026-11-25', codes: 1, bars: 240,
      truncated: false, throttled: false, still_missing: 2,
    } as never)
    const w = mount(ChanReview)
    await flushPromises()

    await w.find('[data-test="chan-minute-backfill"]').trigger('click')
    await flushPromises()

    expect(backfillLiveMinute).toHaveBeenCalledWith({
      date: '2026-11-25', codes: ['600027'], limit: 500,
    })
    const msg = w.find('[data-test="chan-minute-backfill-result"]').text()
    expect(msg).toContain('补 240 根')
    expect(msg).toContain('仍缺 2 个标签')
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

  it('候选票池面板只披露缠论自有筛选口径（不并列其他选股闸门）', async () => {
    const w = mount(ChanLive)
    await flushPromises()
    const panel = w.find('[data-test="chan-universe-panel"]')
    expect(panel.exists()).toBe(true)
    // 默认关闭：票池 = 冻结缓存，不能让人以为已经在跑全市场重建
    expect(panel.text()).toContain('冻结缓存')
    // 只讲缠论自己怎么筛：总市值分档、换手率、量能系数、妖股/暴雷、不剔次新
    expect(panel.text()).toContain('总市值')
    expect(panel.text()).toContain('量能系数')
    expect(panel.text()).toContain('次新不剔除')
    // 不再出现与其他选股模块的对比口径
    expect(panel.text()).not.toContain('条件选股')
    expect(panel.text()).not.toContain('流通市值')
    expect(panel.text()).not.toContain('原包')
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

  it('探活成功后显示账户总资产与可用资金（不再空白未探测）', async () => {
    const w = mount(ChanLive)
    await flushPromises()
    const chip = w.find('[data-test="chan-engine-assets"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toContain('总资产')
    expect(chip.text()).toContain('可用')
    expect(chip.text()).not.toContain('未探测')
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
            basis: '平台账户 与 缠论账户 相同（******1234）',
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
    // 根治方法必须可操作：改平台侧账户，不是只锁缠论账户
    expect(warn.text()).toContain('平台账户')
    expect(warn.text()).toContain('缠论账户')
    expect(warn.text()).not.toContain('tq_trade')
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
            basis: '平台账户 为 ******1234、缠论账户 为 ******3344',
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

  it('冻结单提供「核对柜台」按钮：有成交直接回填并提示持仓已纳入', async () => {
    const { getChanSheets, reconcileFrozenChanSheet } = await import('../api/chan')
    vi.mocked(getChanSheets).mockResolvedValue([{
      id: 21, trade_date: '2026-12-08', code: '000333', name: '美的集团',
      signal_name: 'CHAN_B2', signal_type: 'OPEN', target_ratio: 0.05,
      stop_price: 9.5, tier: null, risk_checks: null, status: 'frozen', engine: 'tdx_tq',
      note: '收盘仍为在途：冻结为「窗口外待次日处理」', snapshot: { quantity: 1000 },
    }])
    vi.mocked(reconcileFrozenChanSheet).mockResolvedValue({
      ok: true, outcome: 'filled', status: 'filled', filled_qty: 1000,
      filled_price: 10.2, message: '柜台全成，已回填 1000 股',
    })
    const w = mount(ChanLive)
    await flushPromises()
    expect(w.text()).toContain('窗口外待次日处理')
    const btn = w.find('[data-test="chan-sheet-reconcile-frozen"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()
    expect(reconcileFrozenChanSheet).toHaveBeenCalledWith(21, {
      operator: '页面核对柜台', confirm: false,
    })
    expect(w.text()).toContain('已回填 1000 股')
    expect(w.text()).toContain('持仓已按实际成交纳入')
  })

  it('冻结单无成交须二次确认：首次只给结论，确认后才带 confirm=true 撤销', async () => {
    const { getChanSheets, reconcileFrozenChanSheet } = await import('../api/chan')
    vi.mocked(getChanSheets).mockResolvedValue([{
      id: 22, trade_date: '2026-12-08', code: '600519', name: '贵州茅台',
      signal_name: 'CHAN_B2', signal_type: 'OPEN', target_ratio: 0.05,
      stop_price: 1400, tier: null, risk_checks: null, status: 'frozen', engine: 'tdx_tq',
      snapshot: { quantity: 100 },
    }])
    vi.mocked(reconcileFrozenChanSheet)
      .mockResolvedValueOnce({ ok: true, outcome: 'needs_confirm', status: 'frozen',
        reason: '柜台查无此单（委托已失效）' })
      .mockResolvedValueOnce({ ok: true, outcome: 'canceled', status: 'canceled',
        message: '已撤销冻结单（无成交，不补记持仓）' })
    const confirmMock = vi.fn((_msg?: string) => true)
    vi.stubGlobal('confirm', confirmMock)
    const w = mount(ChanLive)
    await flushPromises()
    await w.find('[data-test="chan-sheet-reconcile-frozen"]').trigger('click')
    await flushPromises()
    expect(reconcileFrozenChanSheet).toHaveBeenNthCalledWith(1, 22, {
      operator: '页面核对柜台', confirm: false,
    })
    expect(String(confirmMock.mock.calls[0][0])).toContain('柜台核对结论')
    expect(String(confirmMock.mock.calls[0][0])).toContain('不补记持仓')
    expect(reconcileFrozenChanSheet).toHaveBeenNthCalledWith(2, 22, {
      operator: '页面核对柜台', confirm: true,
    })
    expect(w.text()).toContain('不补记持仓')
    vi.unstubAllGlobals()
  })

  it('冻结单柜台仍在途：只提示保持冻结，不二次确认、不撤销', async () => {
    const { getChanSheets, reconcileFrozenChanSheet } = await import('../api/chan')
    vi.mocked(getChanSheets).mockResolvedValue([{
      id: 23, trade_date: '2026-12-08', code: '601318', name: '中国平安',
      signal_name: 'CHAN_B2', signal_type: 'OPEN', target_ratio: 0.05,
      stop_price: 50, tier: null, risk_checks: null, status: 'frozen', engine: 'tdx_tq',
      snapshot: { quantity: 1000 },
    }])
    vi.mocked(reconcileFrozenChanSheet).mockResolvedValue({
      ok: true, outcome: 'still_active', status: 'frozen', status_code: 55,
      message: '柜台委托仍在途（status=55），已保持冻结并留审计',
    })
    const confirmMock = vi.fn((_msg?: string) => true)
    vi.stubGlobal('confirm', confirmMock)
    const w = mount(ChanLive)
    await flushPromises()
    await w.find('[data-test="chan-sheet-reconcile-frozen"]').trigger('click')
    await flushPromises()
    expect(reconcileFrozenChanSheet).toHaveBeenCalledTimes(1)
    expect(confirmMock).not.toHaveBeenCalled()
    expect(w.text()).toContain('保持冻结并留审计')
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

  it('以柜台为准修正沿用对账时的引擎与模式（不回退默认引擎）', async () => {
    const { getChanReconcile, fixChanReconcile } = await import('../api/chan')
    vi.mocked(getChanReconcile).mockResolvedValue({
      last_run_at: '2026-12-02T15:10:00', fix_min_days: 2,
      last_result: { ok: true, engine: 'iquant', mode: 'live', n_diff: 1 },
      open: [{ code: '000001', name: '平安银行', kind: 'missing_in_chan',
               kind_text: '柜台多余', chan_qty: 0, broker_qty: 500, diff: 500,
               days: 3, allow_fix: true }],
    } as never)
    vi.mocked(fixChanReconcile).mockResolvedValueOnce({
      ok: true, applied: true, code: '000001',
      chan_before: 0, broker_after: 500, sheet_id: 88,
    } as never)
    const w = mount(ChanLive)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '以柜台为准修正')!.trigger('click')
    await flushPromises()
    const inputs = w.findAll('.modal-mask input')
    await inputs[0].setValue('张三')
    await inputs[2].setValue('柜台已成交但回执未回填')
    await w.findAll('.modal-mask button').find(b => b.text() === '确认修正')!.trigger('click')
    await flushPromises()
    expect(fixChanReconcile).toHaveBeenCalledWith(expect.objectContaining({
      code: '000001', operator: '张三', reason: '柜台已成交但回执未回填',
      engine: 'iquant', mode: 'live',
    }))
    w.unmount()
  })

  it('建单默认交易日与持仓查询日按上海时间（UTC 16:30 已是次日）', async () => {
    const { getChanHoldings } = await import('../api/chan')
    vi.useFakeTimers({ shouldAdvanceTime: true })
    vi.setSystemTime(new Date('2027-01-01T16:30:00Z')) // 上海 2027-01-02 00:30
    try {
      const w = mount(ChanLive)
      await flushPromises()
      const dayLabel = w.findAll('label').find(l => l.text().startsWith('交易日'))!
      expect((dayLabel.find('input').element as HTMLInputElement).value).toBe('2027-01-02')
      expect(vi.mocked(getChanHoldings).mock.calls.some(c => c[0] === '2027-01-02')).toBe(true)
      w.unmount()
    } finally {
      vi.useRealTimers()
    }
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

describe('ChanReview.vue — 第七节持仓信号监控（当前接入账户）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    // mockResolvedValue 会跨用例残留，这里显式恢复「历史口径」默认值
    vi.mocked(getChanAccountHoldings).mockReset()
    vi.mocked(getChanAccountHoldings).mockResolvedValue(acctView({
      is_current: false, mode: 'archive', snapshot: null,
      note: '历史日期：第七节保持归档快照（非当前账户）',
    }))
  })

  const mdWithHoldings = '## 七、持仓信号监控\n\n> 当前无持仓（归档口径）。\n'

  function acctView(over: Record<string, any> = {}): any {
    return {
      date: '2026-11-25', today: '2026-12-02', is_current: true, mode: 'live',
      source: '柜台持仓只读探测（chan_engine_probe）',
      account: { engine: 'tdx_tq', mode: 'live', label: '****7321' },
      snapshot: { ok: true, at: '2026-12-02T10:04:30+08:00', age_seconds: 30,
                  count: 0, error: null },
      positions: [],
      summary: { n_positions: 0, n_chan: 0, n_external: 0, n_authorized: 0,
                 n_unauthorized: 0, market_value: null },
      note: '当前账户（****7321）无持仓',
      warnings: [],
      ...over,
    }
  }

  function externalPos(over: Record<string, any> = {}) {
    return {
      code: '300286', name: '安科瑞', source: 'external',
      source_text: '外部持仓（账户原有，非缠论买入）',
      quantity: 2900, available: 2900, cost: 10, price: 11,
      market_value: 31900, pnl_pct: 0.1, entry_price: 10, entry_date: null,
      initial_stop: null, peak: null, peak_basis: '不计算（外部持仓无建仓日期，不用历史任意高点代替）',
      tp_stage: 0, stop_line: null, r_mult: null, judged: false,
      signal: null, action: null, detail: null, stop_type: null,
      forming: false, stale: false,
      scope: { authorized: false, required: true, updated_at: null,
               updated_by: null, reason: null },
      risk: 'display_only',
      judge_note: '未授权：只展示，不执行止盈止损（不生成任何命令单）',
      ...over,
    }
  }

  it('当日空仓：显示账户号与快照来源，替换掉归档的「当前无持仓」', async () => {
    vi.mocked(getChanReview).mockResolvedValue({ date: '2026-11-25', markdown: mdWithHoldings })
    vi.mocked(getChanAccountHoldings).mockResolvedValue(acctView())
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()

    const panel = w.find('[data-test="acct-holdings"]')
    expect(panel.exists()).toBe(true)
    expect(w.find('[data-test="acct-note"]').text()).toContain('当前账户（****7321）无持仓')
    expect(w.find('[data-test="acct-label"]').text()).toContain('****7321')
    expect(w.find('[data-test="acct-snapshot"]').text()).toContain('2026-12-02T10:04:30')
    expect(panel.text()).toContain('柜台持仓只读探测')
    // 归档 markdown 的第七节正文被结构化面板替代
    expect(w.text()).not.toContain('当前无持仓（归档口径）')
    expect(w.find('[data-test="acct-archive-badge"]').exists()).toBe(false)
  })

  it('外部持仓：标注外部来源与数量可用量，未授权不判定；授权后提交并复核', async () => {
    vi.mocked(getChanReview).mockResolvedValue({ date: '2026-11-25', markdown: mdWithHoldings })
    vi.mocked(getChanAccountHoldings).mockResolvedValue(acctView({
      positions: [externalPos()],
      summary: { n_positions: 1, n_chan: 0, n_external: 1, n_authorized: 0,
                 n_unauthorized: 1, market_value: 31900 },
      note: null,
    }))
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()

    const row = w.find('[data-test="acct-row-300286"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('外部')
    expect(row.text()).toContain('外部持仓（账户原有，非缠论买入）')
    expect(row.text()).toContain('2900')
    expect(row.text()).toContain('未授权·只展示')
    expect(row.text()).toContain('未授权：只展示，不执行止盈止损')
    expect(w.find('[data-test="acct-scope-state-300286"]').text()).toContain('未授权')

    // 授权表单校验 + 提交
    await w.find('[data-test="acct-authorize-300286"]').trigger('click')
    await w.find('[data-test="acct-scope-operator"]').setValue('tester')
    await w.find('[data-test="acct-scope-reason"]').setValue('账户原有持仓，纳入止损保护')
    await w.find('[data-test="acct-scope-submit"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(setChanPositionScope)).toHaveBeenCalledWith({
      code: '300286', enabled: true, operator: 'tester',
      reason: '账户原有持仓，纳入止损保护',
    })
    // 提交后重新拉取账户持仓（授权状态以服务端为准）
    expect(vi.mocked(getChanAccountHoldings).mock.calls.length).toBeGreaterThan(1)
  })

  it('历史日期：保留归档 markdown 并标注「归档快照，非当前账户」', async () => {
    vi.mocked(getChanReview).mockResolvedValue({ date: '2026-11-25', markdown: mdWithHoldings })
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()

    expect(w.text()).toContain('当前无持仓（归档口径）')
    expect(w.find('[data-test="acct-holdings"]').exists()).toBe(false)
    const badge = w.find('[data-test="acct-archive-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('归档快照，非当前账户')
  })

  it('当日报告缺第七节时，仍单独展示当前账户持仓', async () => {
    vi.mocked(getChanReview).mockResolvedValue({ date: '2026-11-25', markdown: '## 一、结论\n\n正文。' })
    vi.mocked(getChanAccountHoldings).mockResolvedValue(acctView())
    const w = mount(ChanReview)
    await flushPromises()
    await flushPromises()

    expect(w.find('[data-test="acct-standalone"]').exists()).toBe(true)
    expect(w.find('[data-test="acct-note"]').text()).toContain('当前账户（****7321）无持仓')
  })
})
