import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { shanghaiToday } from '../utils/shanghaiDate'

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

const routeState = vi.hoisted(() => ({
  query: {} as Record<string, string>,
  push: vi.fn(),
}))
vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: routeState.push }),
}))

import IndexEnhancement from '../views/IndexEnhancement.vue'

const cfg = {
  id: 1, name: '中证500指增', portfolio_strategy_id: 1,
  etf_code: '512500.SH', benchmark_index: '000905.SH',
  total_return_index: 'H00905.CSI', core_weight: 0.8,
  rebalance_mode: 'threshold', rebalance_threshold: 0.02,
  satellite_exit_mode: 'hybrid', satellite_time_stop_bars: 20,
  etf_commission_rate: 0.00025, etf_slippage: 0.0002, enabled: true,
}
const metrics = {
  version: 'idx_enh_v1', total_return: 0.05, annual_return: 0.104584,
  benchmark_return: 0.08, benchmark_annual_return: 0.140696,
  active_annual: -0.036112, active_cumulative: -0.03,
  active_win_rate: 0.48, mean_abs_active_daily: 0.0035,
  vol_annual: 0.16, benchmark_vol_annual: 0.19, beta: 0.94,
  te_annual: 0.05699, ir_annual: 0.176423, max_active_drawdown: -0.021905,
  max_drawdown: -0.08, benchmark_max_drawdown: -0.12,
  ann_turnover: 16.63, core_turnover_annual: 2.1, satellite_turnover_annual: 14.53,
  core_weight_mean: 0.789, core_weight_max_dev: 0.03, target_core_weight: 0.8,
  core_trade_days: 3, bars: 117, years: 0.49,
  benchmark_index: '000905.SH', satellite_record_id: 11,
  yearly: [{
    year: '2025', bars: 117, total_return: 0.05, benchmark_return: 0.08,
    active_return: -0.03, te_annual: 0.05699, ir_annual: 0.176423,
    max_active_drawdown: -0.021905, active_win_rate: 0.48,
  }],
  total_return_benchmark: { active_annual: -0.05978, te_annual: 0.056845, ir_annual: -0.207288, max_active_drawdown: -0.025, valid_until: '2025-06-30' },
}
const run = {
  id: 1, config_id: 1, config_snapshot: cfg, satellite_record_id: 11,
  start_date: '2025-01-02', end_date: '2025-06-30', status: 'completed',
  error_message: null, metrics,
  daily_series: [
    { date: '2025-01-02', core_value: 9600000, satellite_value: 2400000, total_value: 12000000, core_weight_actual: 0.8, benchmark_close: 1000, etf_close: 3.5, trade_shares: 2190000, trade_amount: 7670000, fee: 1917 },
    { date: '2025-01-03', core_value: 9620000, satellite_value: 2410000, total_value: 12030000, core_weight_actual: 0.7997, benchmark_close: 1002, etf_close: 3.51, trade_shares: 0, trade_amount: 0, fee: 0 },
  ],
}

const presets = [
  { tier: '9:1', name: '中证500指增 9:1（核心:卫星）', core_weight: 0.9 },
  { tier: '8:2', name: '中证500指增 8:2（核心:卫星）', core_weight: 0.8 },
  { tier: '7.5:2.5', name: '中证500指增 7.5:2.5（核心:卫星）', core_weight: 0.75 },
  { tier: '7:3', name: '中证500指增 7:3（核心:卫星）', core_weight: 0.7 },
]

const catalog = {
  categories: [
    { index_code: '000905', name: '中证500', benchmark_index: '000905.SH',
      default_etf: '512500.SH', note: '研究定稿基准',
      etfs: [{ code: '512500.SH', name: '华夏中证500ETF', corr: 0.9945, te: 0.0207 }] },
    { index_code: '000300', name: '沪深300', benchmark_index: '000300.SH',
      default_etf: '510300.SH', note: '大盘宽基',
      etfs: [{ code: '510300.SH', name: '华泰柏瑞沪深300ETF', corr: 0.9919, te: 0.0193 }] },
  ],
  unsupported: [],
  benchmark_caliber: 'price',
  note: '价格指数基准（含股息差）',
}

beforeEach(() => {
  vi.clearAllMocks()
  routeState.query = {}
  mocks.getIndexEnhanceConfigs.mockResolvedValue([cfg])
  mocks.getPortfolios.mockResolvedValue([{ id: 1, name: '卫星组合' }])
  mocks.getIndexEnhanceRuns.mockResolvedValue([run])
  mocks.getIndexEnhanceRun.mockResolvedValue(run)
  mocks.createIndexEnhanceConfig.mockResolvedValue({ ...cfg, id: 2 })
  mocks.updateIndexEnhanceConfig.mockResolvedValue(cfg)
  mocks.deleteIndexEnhanceConfig.mockResolvedValue(null)
  mocks.runIndexEnhance.mockResolvedValue({ ...run, id: 2, status: 'completed' })
  mocks.getIndexEnhancePresets.mockResolvedValue(presets)
  mocks.getIndexEnhanceCatalog.mockResolvedValue(catalog)
  mocks.ensureIndexEnhancePresets.mockResolvedValue([cfg])
  mocks.runIndexEnhanceBatch.mockResolvedValue([])
  mocks.takeLastApiWarnings.mockReturnValue([])
})

describe('IndexEnhancement — 指增配置与编排', () => {
  it('加载配置/运行后展示指增指标卡、净值曲线与日序列', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    expect(w.find('[data-test="ie-config-row"]').text()).toContain('512500.SH')
    expect(w.find('[data-test="ie-runs-table"]').text()).toContain('5.70%')
    expect(w.find('[data-test="ie-kpis"]').text()).toContain('跟踪误差 TE')
    expect(w.find('[data-test="ie-kpis"]').text()).toContain('0.176')
    expect(w.find('svg polyline').exists()).toBe(true)
    expect(w.text()).toContain('全收益指数 H00905.CSI 对照')
    w.unmount()
  })

  it('新建配置默认 hybrid + 20 日并正确提交', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-config-new"]').trigger('click')
    await w.find('[data-test="ie-cfg-name"]').setValue('新指增')
    await w.find('[data-test="ie-cfg-ps"]').setValue('1')
    await w.find('[data-test="ie-cfg-save"]').trigger('click')
    await flushPromises()
    expect(mocks.createIndexEnhanceConfig).toHaveBeenCalledWith(expect.objectContaining({
      name: '新指增', portfolio_strategy_id: 1,
      satellite_exit_mode: 'hybrid', satellite_time_stop_bars: 20,
      core_weight: 0.8,
    }))
    w.unmount()
  })

  it('发起运行传 config_id 与日期区间', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-start"]').setValue('2025-07-01')
    await w.find('[data-test="ie-end"]').setValue('2025-12-31')
    await w.find('[data-test="ie-run"]').trigger('click')
    await flushPromises()
    expect(mocks.runIndexEnhance).toHaveBeenCalledWith({
      config_id: 1, start_date: '2025-07-01', end_date: '2025-12-31',
    })
    w.unmount()
  })

  it('详情展示独立相对收益面板：三张图、分组指标表与分年度表', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    const panel = w.find('[data-test="ie-relative-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('风险收益分析 · 相对收益口径')
    expect(panel.text()).toContain('累计超额')
    expect(panel.text()).toContain('日均跟踪偏离')
    expect(panel.text()).toContain('Beta（对基准）')
    expect(panel.text()).toContain('0.94')
    expect(w.find('[data-test="ie-nav-chart"] polyline').exists()).toBe(true)
    expect(w.find('[data-test="ie-excess-chart"] polyline').exists()).toBe(true)
    expect(w.find('[data-test="ie-excess-dd-chart"] polygon').exists()).toBe(true)
    expect(w.find('[data-test="ie-metric-table"]').text()).toContain('超额最大回撤')
    expect(w.find('[data-test="ie-yearly-table"]').text()).toContain('2025')
    expect(w.find('[data-test="ie-yearly-table"]').text()).toContain('-3.00%')
    w.unmount()
  })

  it('超额净值为负时曲线按跌绿着色', async () => {
    mocks.getIndexEnhanceRuns.mockResolvedValue([{
      ...run,
      daily_series: [
        { ...run.daily_series[0] },
        { ...run.daily_series[1], total_value: 12010000, benchmark_close: 1010 },
      ],
    }])
    mocks.getIndexEnhanceRun.mockResolvedValue({
      ...run,
      daily_series: [
        { ...run.daily_series[0] },
        { ...run.daily_series[1], total_value: 12010000, benchmark_close: 1010 },
      ],
    })
    const w = mount(IndexEnhancement)
    await flushPromises()
    expect(w.find('[data-test="ie-excess-chart"] polyline').attributes('stroke')).toBe('var(--green)')
    w.unmount()
  })

  it('老运行记录缺相对指标字段时从日序列现算兜底', async () => {
    const newKeys = ['active_cumulative', 'active_win_rate', 'mean_abs_active_daily',
      'vol_annual', 'benchmark_vol_annual', 'beta', 'benchmark_max_drawdown',
      'benchmark_return', 'yearly']
    const oldMetrics = Object.fromEntries(Object.entries(metrics).filter(([k]) => !newKeys.includes(k)))
    mocks.getIndexEnhanceRun.mockResolvedValue({
      ...run, metrics: oldMetrics,
      daily_series: [
        { ...run.daily_series[0] },
        { ...run.daily_series[1], total_value: 12030000, benchmark_close: 1002 },
        { ...run.daily_series[1], date: '2025-01-06', total_value: 12060000, benchmark_close: 1006 },
      ],
    })
    const w = mount(IndexEnhancement)
    await flushPromises()
    const kpis = w.find('[data-test="ie-kpis"]').text()
    expect(kpis).not.toContain('—')
    expect(kpis).toContain('Beta（对基准）')
    w.unmount()
  })

  it('主口径基准=全收益，价格指数在对照位展示（新 run 口径）', async () => {
    const newMetrics: Record<string, any> = {
      ...metrics,
      benchmark_caliber: 'total_return',
      benchmark_index: 'H00905.CSI',
      compare_index: '000905.SH',
      compare_caliber: 'price',
      compare_benchmark: {
        active_annual: 0.02, te_annual: 0.03, ir_annual: 1.2,
        max_active_drawdown: -0.01, bars: 117, valid_until: '2025-06-30',
      },
    }
    delete newMetrics.total_return_benchmark
    mocks.getIndexEnhanceRun.mockResolvedValue({ ...run, metrics: newMetrics })
    const w = mount(IndexEnhancement)
    await flushPromises()
    expect(w.text()).toContain('全收益，含分红再投')
    expect(w.text()).toContain('价格指数 000905.SH 对照')
    w.unmount()
  })

  it('从回测详情 ?run=2 跳转时精确定位指定运行，而非默认最新运行', async () => {
    routeState.query = { run: '2' }
    const run2 = { ...run, id: 2, config_snapshot: { ...cfg, name: '指定运行' } }
    mocks.getIndexEnhanceRuns.mockResolvedValue([run, run2])
    mocks.getIndexEnhanceRun.mockImplementation(async (id: number) => id === 2 ? run2 : run)
    const w = mount(IndexEnhancement)
    await flushPromises()
    expect(mocks.getIndexEnhanceRun).toHaveBeenCalledWith(2)
    expect(w.find('[data-test="ie-detail"]').text()).toContain('指定运行')
    w.unmount()
  })

  it('展示建议四档预设并支持一键部署与权重快捷选择', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    const cards = w.findAll('[data-test="ie-preset-card"]')
    expect(cards.length).toBe(4)
    expect(cards.map((c) => c.find('strong').text())).toEqual(['9:1', '8:2', '7.5:2.5', '7:3'])
    expect(cards[1].text()).toContain('已部署') // 现有 8:2 配置
    await w.find('[data-test="ie-deploy-presets"]').trigger('click')
    await flushPromises()
    expect(mocks.ensureIndexEnhancePresets).toHaveBeenCalledWith(1, '000905')
    await w.find('[data-test="ie-config-new"]').trigger('click')
    await w.find('[data-test="ie-pick-7_3"]').trigger('click')
    expect((w.find('[data-test="ie-cfg-weight"]').element as HTMLInputElement).value).toBe('0.7')
    w.unmount()
  })

  it('批量运行四档后展示档位对比与卫星腿复用标记', async () => {
    const batch = presets.map((p, i) => ({
      ...run, id: 10 + i, config_id: 10 + i,
      config_snapshot: { ...cfg, id: 10 + i, name: p.name, core_weight: p.core_weight, tier: p.tier },
      metrics: { ...metrics, target_core_weight: p.core_weight, satellite_reused: i > 0,
        te_annual: 0.016 + 0.011 * i },
    }))
    mocks.getIndexEnhanceConfigs.mockResolvedValue(batch.map((r) => r.config_snapshot))
    mocks.runIndexEnhanceBatch.mockResolvedValue(batch)
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-run-batch"]').trigger('click')
    await flushPromises()
    expect(mocks.runIndexEnhanceBatch).toHaveBeenCalledWith({
      config_ids: [10, 11, 12, 13], start_date: '2021-01-04', end_date: shanghaiToday(),
    })
    const cmp = w.find('[data-test="ie-compare-panel"]')
    expect(cmp.exists()).toBe(true)
    expect(cmp.text()).toContain('9:1')
    expect(cmp.text()).toContain('7:3')
    expect(cmp.text()).toContain('复用')
    w.unmount()
  })

  it('自定义指增指数类别自动带出基准与 ETF，且一键部署按所选类别', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    expect(w.find('[data-test="ie-catalog-note"]').text()).toContain('价格指数基准')

    await w.find('[data-test="ie-preset-index"]').setValue('000300')
    await w.find('[data-test="ie-deploy-presets"]').trigger('click')
    await flushPromises()
    expect(mocks.ensureIndexEnhancePresets).toHaveBeenCalledWith(1, '000300')

    await w.find('[data-test="ie-config-new"]').trigger('click')
    await w.find('[data-test="ie-cfg-index"]').setValue('000300')
    expect((w.find('[data-test="ie-cfg-etf"]').element as HTMLSelectElement).value).toBe('510300.SH')
    expect(mocks.createIndexEnhanceConfig).not.toHaveBeenCalled()
    await w.find('[data-test="ie-cfg-save"]').trigger('click')
    await flushPromises()
    expect(mocks.createIndexEnhanceConfig).toHaveBeenCalledWith(expect.objectContaining({
      index_code: '000300', benchmark_index: '000300.SH',
      etf_code: '510300.SH', total_return_index: null,
    }))
    w.unmount()
  })

  it('切换指数类别后批量运行只选当前指数类别的四档，不串到旧指数配置', async () => {
    const cfg300 = { ...cfg, id: 20, name: '沪深300指增 8:2（核心:卫星）',
      etf_code: '510300.SH', benchmark_index: '000300.SH', total_return_index: null }
    const batch300 = [
      { ...cfg300, id: 21, name: '沪深300指增 9:1（核心:卫星）', core_weight: 0.9 },
      cfg300,
      { ...cfg300, id: 22, name: '沪深300指增 7.5:2.5（核心:卫星）', core_weight: 0.75 },
      { ...cfg300, id: 23, name: '沪深300指增 7:3（核心:卫星）', core_weight: 0.7 },
    ]
    const presets300 = presets.map((p) => ({
      ...p, name: `沪深300指增 ${p.tier}（核心:卫星）`,
      etf_code: '510300.SH', benchmark_index: '000300.SH', total_return_index: null,
    }))
    mocks.getIndexEnhanceConfigs.mockResolvedValue([cfg, ...batch300])
    mocks.getIndexEnhancePresets.mockImplementation(async (code: string) =>
      code === '000300' ? presets300 : presets)
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-preset-index"]').setValue('000300')
    await flushPromises()
    await w.find('[data-test="ie-run-batch"]').trigger('click')
    await flushPromises()
    expect(mocks.runIndexEnhanceBatch).toHaveBeenCalledWith({
      config_ids: [21, 20, 22, 23], start_date: '2021-01-04', end_date: shanghaiToday(),
    })
    w.unmount()
  })

  it('已有运行记录的配置可停用并在已停用区重新启用，形成闭环', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    // 停用后从活动列表移入「已停用」折叠区，可重新启用
    mocks.getIndexEnhanceConfigs.mockResolvedValue([{ ...cfg, enabled: false }])
    await w.findAll('[data-test="ie-config-row"] [data-test="ie-toggle-enabled"]')[0].trigger('click')
    await flushPromises()
    expect(mocks.updateIndexEnhanceConfig).toHaveBeenCalledWith(1, expect.objectContaining({ enabled: false }))
    await w.find('[data-test="ie-disabled-configs"] summary').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="ie-disabled-configs"]').text()).toContain('中证500指增')
    await w.find('[data-test="ie-enable-config"]').trigger('click')
    await flushPromises()
    expect(mocks.updateIndexEnhanceConfig).toHaveBeenLastCalledWith(1, expect.objectContaining({ enabled: true }))
    w.unmount()
  })

  it('卫星组合股池与所选指数不一致时在配置弹窗显式告警', async () => {
    mocks.getPortfolios.mockResolvedValue([
      { id: 1, name: '中证500卫星', benchmark_index: '000905.SH' },
    ])
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-config-new"]').trigger('click')
    await w.find('[data-test="ie-cfg-ps"]').setValue('1')
    await w.find('[data-test="ie-cfg-index"]').setValue('000300')
    expect(w.find('[data-test="ie-cfg-pool-warn"]').exists()).toBe(true)
    w.unmount()
  })

  it('运行详情可一键跳转到卫星回测记录深链', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-open-satellite"]').trigger('click')
    expect(routeState.push).toHaveBeenCalledWith({
      path: '/backtest', query: { record: '11' },
    })
    w.unmount()
  })

  it('卫星腿高级参数面板可配置自定义回测参数并在保存时下发，默认不漂移', async () => {
    const w = mount(IndexEnhancement)
    await flushPromises()
    await w.find('[data-test="ie-config-new"]').trigger('click')
    await w.find('[data-test="ie-sat-params"] summary').trigger('click')
    // 默认不传覆盖：保存的 satellite_params 为空对象
    await w.find('[data-test="ie-cfg-save"]').trigger('click')
    await flushPromises()
    expect(mocks.createIndexEnhanceConfig).toHaveBeenLastCalledWith(
      expect.objectContaining({ satellite_params: {} }))

    await w.find('[data-test="ie-config-new"]').trigger('click')
    await w.find('[data-test="ie-sat-params"] summary').trigger('click')
    await w.find('[data-test="ie-sat-capacity-model"]').setValue('sqrt')
    await w.find('[data-test="ie-sat-fee-reserve"]').setValue(true)
    await w.find('[data-test="ie-sat-oos-ratio"]').setValue('0.3')
    await w.find('[data-test="ie-cfg-save"]').trigger('click')
    await flushPromises()
    expect(mocks.createIndexEnhanceConfig).toHaveBeenLastCalledWith(
      expect.objectContaining({ satellite_params: {
        capacity_model: 'sqrt', fee_reserve_enabled: true, oos_gate_min_ratio: 0.3,
      } }))
    w.unmount()
  })

  it('运行详情显式标注卫星自定义回测参数，避免与默认四档混比', async () => {
    mocks.getIndexEnhanceRun.mockResolvedValue({
      ...run,
      metrics: { ...metrics, satellite_params_customized: true,
        satellite_params: { capacity_model: 'sqrt', fee_reserve_enabled: true } },
    })
    const w = mount(IndexEnhancement)
    await flushPromises()
    expect(w.find('[data-test="ie-sat-customized"]').exists()).toBe(true)
    expect(w.find('[data-test="ie-sat-customized"]').text()).toContain('capacity_model')
    w.unmount()
  })
})
