import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import BatchOrderPanel from '../components/BatchOrderPanel.vue'
import {
  getBatchOrderBudget, setBatchOrderBudget, previewBatchOrder,
  submitBatchOrder, getClearHalt, resumeClearHalt,
  downloadBatchOrderSample, getCounterPositionSync,
  getIndexPools, getIndexPoolStocks, liquidateAllSessions,
} from '../api/index'

vi.mock('../api/index', () => ({
  getBatchOrderBudget: vi.fn(),
  setBatchOrderBudget: vi.fn(),
  previewBatchOrder: vi.fn(),
  submitBatchOrder: vi.fn(),
  getClearHalt: vi.fn(),
  resumeClearHalt: vi.fn(),
  downloadBatchOrderSample: vi.fn(),
  getCounterPositionSync: vi.fn(),
  getIndexPools: vi.fn(),
  getIndexPoolStocks: vi.fn(),
  liquidateAllSessions: vi.fn(),
}))

const mBudget = vi.mocked(getBatchOrderBudget)
const mSetBudget = vi.mocked(setBatchOrderBudget)
const mPreview = vi.mocked(previewBatchOrder)
const mSubmit = vi.mocked(submitBatchOrder)
const mClearHalt = vi.mocked(getClearHalt)
const mResumeHalt = vi.mocked(resumeClearHalt)
const mExport = vi.mocked(downloadBatchOrderSample)
const mSync = vi.mocked(getCounterPositionSync)
const mPools = vi.mocked(getIndexPools)
const mPoolStocks = vi.mocked(getIndexPoolStocks)
const mLiquidate = vi.mocked(liquidateAllSessions)

const CONTENT = '000009\t中国宝安\t2026-12-31 08:00\t6.10\t+0.00%\t6100\t批量测试-外部买入\t\r\n'
const PREVIEW = {
  content: CONTENT,
  formula_name: '批量测试-外部买入',
  planned_capital: 500000,
  price_source: 'tq_snapshot_now',
  price_failed: [],
  budget_skipped: [],
  generated_at: '2026-12-31 08:00:00',
  generated_epoch: Math.floor(Date.now() / 1000),
  expires_at: '2026-12-31 08:05:00',
  freshness_seconds: 300,
  signature: 'sig0001',
  bindings: [],
  status: 'running',
  risk_notice: '',
  rows: [{
    code: '000009', name: '中国宝安', status: 'ok', price: 6.10,
    signal_time: '2026-12-31 08:00', reason: '',
    sizing: [{ buy_quantity: 200, buy_amount: 1220, in_pool: true,
               positions_used: 0, max_positions: 60, note: '' }],
  }],
  summary: { total: 1, ok: 1, rejected: 0, code_count: 1, priced: 1,
             estimated_amount: 1220, max_single_amount: 1220 },
}

const SESSIONS = [{ id: 3, name: '03', status: 'running' }]

function mountPanel() {
  return mount(BatchOrderPanel, { props: { sessionId: 3, sessions: SESSIONS } })
}

afterEach(() => { vi.clearAllMocks(); vi.unstubAllGlobals() })

describe('BatchOrderPanel 独立批量报单', () => {
  it('加载会话计划使用资金与柜台对照', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: 500000 })
    mSync.mockResolvedValue({ real_count: 0, virtual_count: 0, diff_count: 0 } as any)
    mPools.mockResolvedValue([])
    const w = mountPanel()
    await flushPromises()
    expect((w.find('[data-test="batch-budget"]').element as HTMLInputElement).value).toBe('500000')
    expect(w.text()).toContain('差异 0 只')
    expect(w.find('[data-test="batch-running"]').text()).toContain('会话运行中')
  })

  it('保存计划使用资金并调用预算接口', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: null })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([])
    mSetBudget.mockResolvedValue({ session_id: 3, planned_capital: 500000 })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-test="batch-budget"]').setValue('500000')
    await w.find('[data-test="batch-save-budget"]').trigger('click')
    await flushPromises()
    expect(mSetBudget).toHaveBeenCalledWith(3, 500000)
    expect(w.find('[data-test="batch-notice"]').text()).toContain('计划使用资金已设为')
  })

  it('生成预览展示平台自动算量股数与金额', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: 500000 })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([])
    mPreview.mockResolvedValue(PREVIEW as any)
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-test="batch-codes"]').setValue('000009')
    await w.find('[data-test="batch-preview"]').trigger('click')
    await flushPromises()
    expect(mPreview).toHaveBeenCalledWith(3, '000009', undefined)
    expect(w.find('[data-test="batch-preview-result"]').text()).toContain('200')
    expect(w.find('[data-test="batch-preview-result"]').text()).toContain('1,220')
  })

  it('一键报单走提交前重算接口并展示现价变动', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: 500000 })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([])
    mClearHalt.mockResolvedValue({ halted: false, running: true })
    mPreview.mockResolvedValue(PREVIEW as any)
    mSubmit.mockResolvedValue({
      preview: PREVIEW as any,
      import: { summary: { total: 1, ok: 1, rejected: 0 }, parsed: [], risk_notice: '' },
      recalculated: true,
      price_changes: [{ code: '000009', old_price: 6.10, new_price: 6.20, change_pct: 1.639 }],
    } as any)
    vi.stubGlobal('confirm', () => true)
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-test="batch-codes"]').setValue('000009')
    await w.find('[data-test="batch-preview"]').trigger('click')
    await flushPromises()
    await w.find('[data-test="batch-submit"]').trigger('click')
    await flushPromises()
    expect(mSubmit).toHaveBeenCalledWith(3, {
      codes: '000009',
      previous_prices: { '000009': 6.10 },
    })
    expect(w.find('[data-test="batch-import-result"]').text()).toContain('进入链路 1 行')
    expect(w.find('[data-test="batch-notice"]').text()).toContain('6.10→6.20')
  })

  it('导出同格式样本不覆盖源本', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: null })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([])
    mPreview.mockResolvedValue(PREVIEW as any)
    mExport.mockResolvedValue('batch_signal_20261231.txt')
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-test="batch-codes"]').setValue('000009')
    await w.find('[data-test="batch-preview"]').trigger('click')
    await flushPromises()
    await w.find('[data-test="batch-export"]').trigger('click')
    await flushPromises()
    expect(mExport).toHaveBeenCalledWith(3, CONTENT)
    expect(w.find('[data-test="batch-notice"]').text()).toContain('未覆盖源本')
  })

  it('从指数池快填代码，且一键清仓走柜台可卖量口径', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: null })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([{ id: 1, name: '中证500' }] as any)
    mClearHalt.mockResolvedValue({ halted: false, running: true })
    mPoolStocks.mockResolvedValue([{ code: '000009.SZ' }, { code: '000021.SZ' }] as any)
    mLiquidate.mockResolvedValue({
      results: [{ session_id: 3, submitted: 2, skipped: 0 }],
      clear_halt_linked: true,
    } as any)
    vi.stubGlobal('confirm', () => true)
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-test="batch-pool"]').setValue('1')
    await w.findAll('button').find(b => b.text().includes('填入前 N 只'))!.trigger('click')
    await flushPromises()
    expect((w.find('[data-test="batch-codes"]').element as HTMLTextAreaElement).value).toBe('000009\n000021')
    await w.find('[data-test="batch-clear"]').trigger('click')
    await flushPromises()
    expect(mLiquidate).toHaveBeenCalledWith(
      'LIQUIDATE', '批量报单测试收尾', 'web', 'counter_available', false, [3])
    expect(w.find('[data-test="batch-notice"]').text()).toContain('提交 2 笔')
    expect(w.find('[data-test="batch-notice"]').text()).toContain('已联动停止外部信号源')
  })

  it('G1 清仓联动停买态展示并可一键解除恢复信号源', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: null })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([])
    mClearHalt.mockResolvedValue({
      halted: true, reason: '一键清仓联动停买', halted_at: '2026-12-31 09:30:00',
      running: true,
    })
    mResumeHalt.mockResolvedValue({ halted: false, running: true })
    const w = mountPanel()
    await flushPromises()
    expect(w.find('[data-test="batch-clear-halt"]').text()).toContain('清仓联动停买中')
    await w.find('[data-test="batch-resume-halt"]').trigger('click')
    await flushPromises()
    expect(mResumeHalt).toHaveBeenCalledWith(3, '批量报单面板手动解除')
    expect(w.find('[data-test="batch-notice"]').text()).toContain('已解除清仓联动停买')
  })

  it('G2 预览超过 300s 时效或输入变更时提示提交前重算', async () => {
    mBudget.mockResolvedValue({ session_id: 3, planned_capital: 500000 })
    mSync.mockResolvedValue({ status: 'ok', at: null, engine: null })
    mPools.mockResolvedValue([])
    mClearHalt.mockResolvedValue({ halted: false, running: true })
    mPreview.mockResolvedValue({
      ...PREVIEW, generated_epoch: Date.now() / 1000 - 400,
    } as any)
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-test="batch-codes"]').setValue('000009')
    await w.find('[data-test="batch-preview"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="batch-freshness"]').text()).toContain('已过期')
    expect(w.find('[data-test="batch-submit"]').text()).toContain('重算并一键报单')
    await w.find('[data-test="batch-codes"]').setValue('000021')
    expect(w.find('[data-test="batch-preview-result"]').text()).toContain('代码/公式/资金已变更')
  })
})
