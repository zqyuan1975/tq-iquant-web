import { mount, flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import CorporateActionSync from '../views/CorporateActionSync.vue'

const { mockApiGet, mockApiPut, mockApiDelete, mockDiagnostics } = vi.hoisted(() => ({
  mockApiGet: vi.fn(),
  mockApiPut: vi.fn(),
  mockApiDelete: vi.fn(),
  mockDiagnostics: vi.fn(),
}))

vi.mock('../api', () => ({
  api: { get: mockApiGet, post: vi.fn(), put: mockApiPut, delete: mockApiDelete },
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

  it('覆盖状态默认折叠，点击表头后展开', async () => {
    const w = mount(CorporateActionSync)
    await flushPromises()

    expect(w.find('[data-test="ca-coverage-body"]').exists()).toBe(false)
    const toggle = w.find('[data-test="coverage-toggle"]')
    expect(toggle.text()).toContain('展开')

    await toggle.trigger('click')
    await flushPromises()

    expect(w.find('[data-test="ca-coverage-body"]').exists()).toBe(true)
    expect(w.find('[data-test="ca-coverage-body"]').text()).toContain('成长精选')
    expect(w.find('[data-test="coverage-toggle"]').text()).toContain('收起')
    w.unmount()
  })

  it('事件台账渲染已录事件，行内编辑走 PUT', async () => {
    const ledger = {
      total: 1,
      page: 1,
      items: [{
        id: 7, code: '600011', event_type: 'dividend', ex_date: '2026-06-15',
        end_date: null, cash_per_share: 0.35, cash_pct: null, share_ratio: null,
        rights_price: null, note: '年度分红', created_at: null,
      }],
    }
    mockApiGet.mockImplementation((url: string) => Promise.resolve({
      data: { data: url.includes('/corporate-actions') ? ledger : coverage },
    }))
    mockApiPut.mockResolvedValue({ data: { data: {} } })

    const w = mount(CorporateActionSync)
    await flushPromises()
    const card = w.find('[data-test="ca-ledger"]')
    expect(card.text()).toContain('600011')
    expect(card.text()).toContain('年度分红')

    const row = w.findAll('[data-test="ledger-row"]')[0]
    const editBtn = row.findAll('button').find(b => b.text() === '编辑')
    expect(editBtn).toBeTruthy()
    await editBtn!.trigger('click')
    const saveBtn = row.findAll('button').find(b => b.text() === '保存')
    expect(saveBtn).toBeTruthy()
    await saveBtn!.trigger('click')
    await flushPromises()

    expect(mockApiPut).toHaveBeenCalledTimes(1)
    expect(mockApiPut.mock.calls[0][0]).toBe('/corporate-actions/7')
    expect((mockApiPut.mock.calls[0][1] as Record<string, unknown>).cash_per_share).toBe(0.35)
    expect(w.find('[data-test="ca-ledger"]').text()).toContain('已保存')
  })

  it('删除需二次确认，取消则不调用 DELETE', async () => {
    const ledger = {
      total: 1,
      page: 1,
      items: [{
        id: 9, code: '600011', event_type: 'split', ex_date: '2026-06-15',
        end_date: null, cash_per_share: null, cash_pct: null, share_ratio: 0.3,
        rights_price: null, note: '', created_at: null,
      }],
    }
    mockApiGet.mockImplementation((url: string) => Promise.resolve({
      data: { data: url.includes('/corporate-actions') ? ledger : coverage },
    }))
    mockApiDelete.mockResolvedValue({ data: { data: {} } })
    const confirmSpy = vi.fn(() => false)
    vi.stubGlobal('confirm', confirmSpy)

    const w = mount(CorporateActionSync)
    await flushPromises()
    const row = w.findAll('[data-test="ledger-row"]')[0]
    const delBtn = row.findAll('button').find(b => b.text() === '删除')
    await delBtn!.trigger('click')
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(mockApiDelete).not.toHaveBeenCalled()

    confirmSpy.mockReturnValue(true)
    await delBtn!.trigger('click')
    await flushPromises()
    expect(mockApiDelete).toHaveBeenCalledWith('/corporate-actions/9')
    vi.unstubAllGlobals()
  })

  it('覆盖边界按年条数改为网格展示', async () => {
    mockApiGet.mockResolvedValue({
      data: {
        data: {
          ...coverage,
          boundary: {
            upstream: {
              provider: 'tq', paged: false, event_types: ['dividend'],
              not_provided: ['suspend'], per_10_share: '每 10 股',
            },
            events: {
              first_ex_date: '2024-01-01', last_ex_date: '2025-12-31',
              total: 7, codes: 3, by_type: { dividend: 7 },
              first_by_type: { dividend: '2024-01-01' },
              by_year: [{ year: 2024, count: 2 }, { year: 2025, count: 5 }],
            },
            sync: {
              scope: 251, never_synced: 0, stale: 0, fresh: 251,
              window_note: '近 60 日', last_checked_at: '2026-11-30T09:00:00',
            },
          },
        },
      },
    })
    const w = mount(CorporateActionSync)
    await flushPromises()

    const years = w.find('[data-test="ca-years"]')
    expect(years.exists()).toBe(true)
    expect(years.text()).toContain('按年条数')
    expect(years.text()).toContain('共 2 个年度')
    expect(years.findAll('.ca-year-cell').length).toBe(2)
    expect(years.text()).toContain('2025')
    expect(years.text()).toContain('5')
    w.unmount()
  })
})
