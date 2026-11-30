import { mount, flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import CorporateActionSync from '../views/CorporateActionSync.vue'

const { mockApiGet, mockDiagnostics } = vi.hoisted(() => ({
  mockApiGet: vi.fn(),
  mockDiagnostics: vi.fn(),
}))

vi.mock('../api', () => ({
  api: { get: mockApiGet, post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  getCorporateActionDiagnostics: mockDiagnostics,
}))

const coverage = {
  pools: [{
    pool_id: 1, pool_name: '成长精选', total: 251, covered: 250,
    no_events: 240, failed: 0, missing: 1,
  }],
  holdings: { total: 0, covered: 0, no_events: 0, failed: 0, missing: 0, codes: [] },
  totals: { total: 251, covered: 250, no_events: 240, failed: 0, missing: 1 },
  last_sync: { last_run_at: '2026-11-29T15:20:00', status: 'success', trigger: 'scheduled' },
  scheduler: {
    enabled: true, daily_at: '15:20', p2_allowed: true, next_p2_open_at: null,
  },
  generated_at: '2026-11-30T09:00:00',
}

describe('CorporateActionSync — 除权事件诊断入口（2026-11-30 体检补齐）', () => {
  beforeEach(() => {
    mockApiGet.mockReset()
    mockDiagnostics.mockReset()
    mockApiGet.mockResolvedValue({ data: { data: coverage } })
    mockDiagnostics.mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 100,
      items: [{
        id: 12, diagnostic_type: 'corporate_action_unverified',
        code: '603187.SH', break_date: '2026-11-30', prev_trade_date: '2026-11-27',
        implied_ratio: 1.01955, implied_drop_pct: 1.9175, prev_close: 10.43,
        implied_ex_price: 10.23, suspected_event_type: 'dividend',
        window_start: '2026-03-25', window_end: '2026-11-30',
        source: 'tq:close_raw_vs_front', created_at: '2026-11-30T00:58:52',
      }],
    })
  })

  it('渲染诊断列表（代码/破口日/推算跌幅/来源）', async () => {
    const w = mount(CorporateActionSync)
    await flushPromises()

    const card = w.find('[data-test="corporate-action-diagnostics"]')
    expect(card.exists()).toBe(true)
    expect(card.text()).toContain('603187.SH')
    expect(card.text()).toContain('1.9175%')
    expect(card.text()).toContain('dividend')
    expect(card.text()).toContain('tq:close_raw_vs_front')
    expect(card.text()).toContain('共 1 条待核对')
  })

  it('刷新诊断会重新拉取', async () => {
    const w = mount(CorporateActionSync)
    await flushPromises()
    expect(mockDiagnostics).toHaveBeenCalledTimes(1)

    await w.find('[data-test="diagnostics-refresh"]').trigger('click')
    await flushPromises()
    expect(mockDiagnostics).toHaveBeenCalledTimes(2)
  })

  it('诊断接口失败时展示错误且不崩溃', async () => {
    mockDiagnostics.mockRejectedValue(new Error('boom'))
    const w = mount(CorporateActionSync)
    await flushPromises()

    const card = w.find('[data-test="corporate-action-diagnostics"]')
    expect(card.text()).toContain('boom')
    expect(card.text()).toContain('暂无待核对诊断')
  })
})
