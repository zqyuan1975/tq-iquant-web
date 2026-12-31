import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ExternalSignalPanel from '../components/ExternalSignalPanel.vue'
import {
  getExternalSignals, getLiveSession, importExternalSignals, previewExternalSignals,
} from '../api/index'

vi.mock('../api/index', () => ({
  getExternalSignals: vi.fn(),
  getLiveSession: vi.fn(),
  previewExternalSignals: vi.fn(),
  importExternalSignals: vi.fn(),
}))

const mockBoard = vi.mocked(getExternalSignals)
const mockSession = vi.mocked(getLiveSession)
const mockPreview = vi.mocked(previewExternalSignals)
const mockImport = vi.mocked(importExternalSignals)

const RISK = '日线及以上信号单来自通达信「动态 K 线」条件预警：盘中可能触发、收盘后条件可能不再成立。'

function board(running = true) {
  return {
    status: {
      running,
      enabled: true,
      path: 'C:/tdx/T0002/export/BDXH.txt',
      path_exists: true,
      formula_names: ['创懿动量模型'],
      cursor_time: '2026-11-30 10:41:00',
      consumed_count: 3,
      verify_done_date: null,
      note: running ? '' : '会话未运行',
    },
    risk_notice: RISK,
    date: '2026-11-30',
    slots: [{
      id: 1, code: '002011', trade_date: '2026-11-30', direction: 'buy',
      formula_name: '创懿动量模型', period: '1d',
      first_time: '2026-11-30 09:15', last_time: '2026-11-30 10:41',
      trigger_count: 2, latest_price: 12.10, status: 'injected',
      status_reason: null, injected_at: '2026-11-30 09:30:05',
      injected_price: 11.78, superseded_count: 1, drift_alerted: true,
      verify_status: 'disappeared',
      verify_reason: '收盘后同公式条件不再成立（动态 K 线），记录保留、未撤单，请人工确认',
      verify_at: '2026-11-30 15:06:12',
    }],
    rows: [{
      id: 1, slot_id: 1, source: 'file',
      raw_line: '002011\t盾安环境\t2026-11-30 09:15\t11.78\t 0.00%\t0\t创懿动量模型',
      code: '002011', name: '盾安环境', formula_name: '创懿动量模型',
      period: '1d', signal_time: '2026-11-30 09:15', price: 11.78,
      direction: 'buy', status: 'injected',
      reason: '已注入交易链路（方向 buy，后续仍受资金/审批/在途/T+1 等闸门约束）',
      order_ids: [7],
      orders: [{
        id: 7, trade_type: 'buy', quantity: 600, filled_quantity: 600,
        filled_price: 11.78, status: 'filled', price: 11.78,
        error_message: null,
      }],
      sizing: [{
        strategy_id: 1, portfolio_id: 1, period: '1d', in_pool: true,
        holding: false, max_positions: 5, positions_used: 2,
        strategy_fund: 60000, buy_quantity: 600, buy_amount: 7068,
        sell_quantity: 0, sell_amount: 0, note: '',
      }],
    }],
    summary: { injected: 1, superseded: 1 },
    limit: 200,
  } as any
}

describe('ExternalSignalPanel', () => {
  afterEach(() => {
    vi.clearAllMocks()
  })

  it('历史日期源本全被拒时给出明确提示并可跳转批量报单', async () => {
    mockBoard.mockResolvedValue(board())
    mockPreview.mockResolvedValue({
      summary: { total: 2, ok: 0, rejected: 2 },
      rows: [
        { line_no: 1, code: '000009', status: 'stale',
          signal_time: '2026-12-28 13:50', reason: '非当日信号（2026-12-28），不导入' },
        { line_no: 2, code: '000021', status: 'stale',
          signal_time: '2026-12-28 13:50', reason: '非当日信号（2026-12-28），不导入' },
      ],
    } as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 3, sessions: [{ id: 3, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const btn = w.findAll('button')
      .find(b => b.text() === '读取当前信号文件预览')
    await btn!.trigger('click')
    await flushPromises()
    const hint = w.find('[data-test="external-signal-stale-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('2026-12-28 13:50')
    expect(hint.text()).toContain('不覆盖源本')
    await hint.find('button').trigger('click')
    expect(w.emitted('go-batch-order')).toBeTruthy()
    w.unmount()
  })

  it('展示风险声明、信号槽、逐行原因与预计股数/名额', async () => {
    mockBoard.mockResolvedValue(board())
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const text = w.text()
    expect(text).toContain('风险声明（动态 K 线）')
    expect(text).toContain('动态 K 线')
    expect(text).toContain('已注入')
    expect(text).toContain('收盘已消失')
    expect(text).toContain('预计 买 600 股')
    expect(text).toContain('名额 2·上限 5')
    expect(text).toContain('同公式条件不再成立')
    expect(text).toContain('#7 买入 600 股')
    w.unmount()
  })

  it('未运行时导入按钮禁用；运行时可点击并回传结果', async () => {
    mockBoard.mockResolvedValue(board(false))
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'stopped' }] },
    })
    await flushPromises()
    const importBtn = w.findAll('button').find((b) => b.text().includes('导入'))
    expect(importBtn?.attributes('disabled')).toBeDefined()
    w.unmount()
  })

  it('运行中导入按钮可点击并回传结果', async () => {
    mockBoard.mockResolvedValue(board(true))
    mockImport.mockResolvedValue({
      imported: [{ status: 'injected', code: '002011' }],
      parsed: [],
      risk_notice: RISK,
      summary: { total: 0, ok: 1, rejected: 0 },
    } as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const importBtn = w.findAll('button').find((b) => b.text().includes('导入'))
    expect(importBtn?.attributes('disabled')).toBeUndefined()
    await importBtn!.trigger('click')
    await flushPromises()
    expect(mockImport).toHaveBeenCalledWith(1, undefined)
    expect(w.text()).toContain('导入完成')
    w.unmount()
  })

  it('「已注入」但零委托单独标红（P0-1 台账异常）', async () => {
    const b = board()
    b.rows[0].order_ids = []
    b.rows[0].orders = []
    mockBoard.mockResolvedValue(b)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const badge = w.find('[data-test="injected-no-order"]')
    expect(badge.exists()).toBe(true)
    expect(badge.classes()).toContain('badge-red')
    expect(badge.text()).toContain('无委托异常')
    w.unmount()
  })

  it('有委托时不标红', async () => {
    mockBoard.mockResolvedValue(board())
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    expect(w.find('[data-test="injected-no-order"]').exists()).toBe(false)
    w.unmount()
  })

  it('预览逐行展示结论与拒绝原因', async () => {
    mockBoard.mockResolvedValue(board())
    mockPreview.mockResolvedValue({
      date: '2026-11-30 10:50:00',
      source: 'content',
      formula_names: ['创懿动量模型'],
      status: 'running',
      risk_notice: RISK,
      summary: { total: 2, ok: 1, rejected: 1 },
      rows: [
        {
          line_no: 1, raw: '002011\t盾安环境', status: 'ok', reason: '',
          code: '002011', name: '盾安环境',
          signal_time: '2026-11-30 10:48', price: 12.1,
          formula_name: '创懿动量模型',
          sizing: [{
            strategy_id: 1, portfolio_id: 1, period: '1d', in_pool: true,
            holding: false, max_positions: 5, positions_used: 2,
            strategy_fund: 60000, buy_quantity: 400, buy_amount: 4840,
            sell_quantity: 0, sell_amount: 0, note: '',
          }],
        },
        {
          line_no: 2, raw: '600000\t浦发银行', status: 'formula_mismatch',
          reason: '公式名「别的公式」不在本会话任何策略的公式中',
          code: '600000', name: '浦发银行', signal_time: '2026-11-30 10:48',
          price: 9.3, formula_name: '别的公式', sizing: [],
        },
      ],
    } as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const btn = w.findAll('button')
      .find((b) => b.text() === '读取当前信号文件预览')
    await btn!.trigger('click')
    await flushPromises()
    expect(mockPreview).toHaveBeenCalledWith(1, undefined)
    const text = w.text()
    expect(text).toContain('可导入')
    expect(text).toContain('公式不匹配')
    expect(text).toContain('不在本会话任何策略的公式中')
    expect(text).toContain('预计 买 400 股')
    w.unmount()
  })

  // P1-3（2026-12-24）：signal_source 此前前端零引用 → 运行态不可见
  it('顶部展示 signal_source 运行态（启用/路径存在/公式/已消费/游标）', async () => {
    mockBoard.mockResolvedValue(board())
    mockSession.mockResolvedValue({
      signal_source: {
        enabled: true, path: 'C:/tdx/T0002/export/BDXH.txt', path_exists: true,
        formula_names: ['创懿动量模型'], consumed_count: 12,
        cursor_time: '2026-11-30 10:41',
      },
    } as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const row = w.find('[data-test="external-signal-runtime"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('已启用')
    expect(row.text()).toContain('存在')
    expect(row.text()).toContain('创懿动量模型')
    expect(row.text()).toContain('12')
    expect(row.text()).toContain('2026-11-30 10:41')
    expect(row.classes()).not.toContain('is-warn')
    w.unmount()
  })

  it('signal_source 路径不存在 → 运行态标黄', async () => {
    mockBoard.mockResolvedValue(board())
    mockSession.mockResolvedValue({
      signal_source: {
        enabled: true, path: 'D:/missing/BDXH.txt', path_exists: false,
        formula_names: ['创懿动量模型'], consumed_count: 0, cursor_time: null,
      },
    } as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    const row = w.find('[data-test="external-signal-runtime"]')
    expect(row.classes()).toContain('is-warn')
    expect(row.text()).toContain('不存在')
    w.unmount()
  })
})

describe('ExternalSignalPanel XB 绑定区', () => {
  afterEach(() => {
    vi.clearAllMocks()
  })

  it('展示绑定清单、绑定周期/风控评估周期分离与无回测基准标注', async () => {
    const b = board()
    b.bindings = [{
      strategy_id: 11, strategy_name: '短线突击策略', portfolio_id: 3,
      formula_name: '短线突击', source: 'external_file', direction: 'buy',
      period: '1m', label: '短线突击[买/1m]',
      risk: { stop_loss_ratio: 0.03, take_profit_ratio: 0.06, trailing_stop_ratio: 0 },
    }]
    mockBoard.mockResolvedValue(b)
    mockSession.mockResolvedValue({
      exit_mode_effective: 'signal', time_stop_bars_effective: 1,
      intraday_mismatched_risk_effective: true,
      external_signal: {
        source: 'external_file', enabled: true,
        bindings: b.bindings,
        has_backtest_baseline: false,
        note: '信号源=外部文件、无回测基准',
      },
    } as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 3, sessions: [{ id: 3, name: '外部会话', status: 'running' }] },
    })
    await flushPromises()
    const text = w.text()
    expect(text).toContain('外部信号绑定（来源=外部文件）')
    expect(text).toContain('短线突击[买/1m]')
    expect(text).toContain('止损 3.0%')
    expect(text).toContain('止盈 6.0%')
    expect(text).toContain('绑定周期（1m）')
    expect(text).toContain('风控评估周期')
    expect(text).toContain('信号源=外部文件、无回测基准')
    expect(text).toContain('未绑定公式')
    w.unmount()
  })

  it('无绑定时不显示绑定区（关闭态与改前一致）', async () => {
    mockBoard.mockResolvedValue(board())
    mockSession.mockResolvedValue(null as any)
    const w = mount(ExternalSignalPanel, {
      props: { sessionId: 1, sessions: [{ id: 1, name: '实盘A', status: 'running' }] },
    })
    await flushPromises()
    expect(w.text()).not.toContain('外部信号绑定（来源=外部文件）')
    w.unmount()
  })
})
