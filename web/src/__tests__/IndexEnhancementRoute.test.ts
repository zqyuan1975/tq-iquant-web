/**
 * ?run= 深链必须用**真实 vue-router** 验证（不 mock useRoute）。
 *
 * 背景：页面曾在 loadAll（异步回调）里调用 useRoute() 取 query，那时已脱离
 * setup 的注入上下文，深链在真机上静默失效但 mock 用例仍会绿。本文件用
 * createRouter + createMemoryHistory 注入真实路由上下文，锁住「setup 顶层取
 * route」的实现。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'

const mocks = vi.hoisted(() => ({
  getIndexEnhanceConfigs: vi.fn(),
  createIndexEnhanceConfig: vi.fn(),
  updateIndexEnhanceConfig: vi.fn(),
  deleteIndexEnhanceConfig: vi.fn(),
  getIndexEnhanceRuns: vi.fn(),
  getIndexEnhanceRun: vi.fn(),
  runIndexEnhance: vi.fn(),
  getPortfolios: vi.fn(),
  getIndexEnhancePresets: vi.fn(),
  getIndexEnhanceCatalog: vi.fn(),
  ensureIndexEnhancePresets: vi.fn(),
  runIndexEnhanceBatch: vi.fn(),
  takeLastApiWarnings: vi.fn(),
}))

vi.mock('../api', () => mocks)

import IndexEnhancement from '../views/IndexEnhancement.vue'

const cfg = {
  id: 1, name: '中证500指增', portfolio_strategy_id: 1,
  etf_code: '512500.SH', benchmark_index: '000905.SH',
  total_return_index: 'H00905.CSI', core_weight: 0.8,
  rebalance_mode: 'threshold', rebalance_threshold: 0.02,
  satellite_exit_mode: 'hybrid', satellite_time_stop_bars: 20,
  etf_commission_rate: 0.00025, etf_slippage: 0.0002, enabled: true,
}
const baseRun = {
  id: 1, config_id: 1, config_snapshot: cfg, satellite_record_id: 11,
  start_date: '2025-01-02', end_date: '2025-06-30', status: 'completed',
  error_message: null, metrics: { bars: 2, te_annual: 0.05 },
  daily_series: [],
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.getIndexEnhanceConfigs.mockResolvedValue([cfg])
  mocks.getPortfolios.mockResolvedValue([{ id: 1, name: '卫星组合' }])
  mocks.getIndexEnhanceRuns.mockResolvedValue([
    baseRun, { ...baseRun, id: 2, config_snapshot: { ...cfg, name: '指定运行' } },
  ])
  mocks.getIndexEnhanceRun.mockImplementation(
    async (id: number) => (id === 2
      ? { ...baseRun, id: 2, config_snapshot: { ...cfg, name: '指定运行' } }
      : baseRun))
  mocks.getIndexEnhancePresets.mockResolvedValue([])
  mocks.takeLastApiWarnings.mockReturnValue([])
})

describe('IndexEnhancement — 真实 vue-router 深链', () => {
  it('?run=2 用真实路由上下文定位到指定运行（不 mock useRoute）', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/index-enhancement', component: IndexEnhancement }],
    })
    router.push('/index-enhancement?run=2')
    await router.isReady()
    const w = mount(IndexEnhancement, { global: { plugins: [router] } })
    await flushPromises()
    expect(mocks.getIndexEnhanceRun).toHaveBeenCalledWith(2)
    expect(w.find('[data-test="ie-detail"]').text()).toContain('指定运行')
    w.unmount()
  })
})
