import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// Mock API 模块：组件挂载测试不发真实请求
vi.mock('../api', () => ({
  getPortfolios: vi.fn(),
  getPortfolioDetail: vi.fn(),
  createPortfolio: vi.fn(),
  updatePortfolio: vi.fn(),
  deletePortfolio: vi.fn(),
  getStockPools: vi.fn(),
  getFormulas: vi.fn(),
  getStrategies: vi.fn(),
  createStrategy: vi.fn(),
  updateStrategy: vi.fn(),
  deleteStrategy: vi.fn(),
  takeLastApiWarnings: vi.fn(() => []),
}))

import Portfolios from '../views/Portfolios.vue'
import {
  getPortfolios, getPortfolioDetail, createPortfolio, updatePortfolio, deletePortfolio,
  getStockPools, getFormulas,
  getStrategies, createStrategy, updateStrategy, deleteStrategy, takeLastApiWarnings,
} from '../api'

const mockPortfolios = [
  {
    id: 1, name: '稳健组合', stock_pool_id: 1, status: 'active',
    strategies: [{ id: 10, name: '主策略', role: 'master' }, { id: 11, name: '从策略', role: 'slave' }],
    benchmark_index: '000300.SH', initial_capital: 500000,
    max_drawdown: 0.2, daily_loss_limit: 0.05, max_holdings: 10,
    trading_session: 'full',
    min_commission: 5, buy_commission_rate: 0.00025, sell_commission_rate: 0.00025,
    stamp_duty_rate: 0.0005, slippage: 0,
  },
  {
    id: 2, name: '激进组合', stock_pool_id: 2, status: 'archived',
    strategies: [],
  },
]
const mockPools = [
  { id: 1, code: 'TQCS', name: 'tq自选' },
  { id: 2, code: 'DEGP', name: '第二股票' },
]
const mockFormulas = [
  { id: 1, name: 'OPEN_FORMULA' },
  { id: 2, name: 'MACROSS' },
]
// 组合 1 的子策略列表
const mockStrategies = [
  { id: 10, name: '主策略', role: 'master', formula_id: 1, period: '1d',
    capital_ratio: 0.6, max_positions: 5, master_strategy_id: null,
    stop_loss_ratio: 0.05, take_profit_ratio: 0.15, trailing_stop_ratio: 0.03,
    add_position_threshold: 0.05, max_add_count: 2, add_position_ratio: 0.1, reduce_position_ratio: 0.3,
    single_open_ratio: 0.1 },
  { id: 11, name: '从策略', role: 'slave', formula_id: 2, period: '1d',
    capital_ratio: 0.4, max_positions: 3, master_strategy_id: 10,
    stop_loss_ratio: 0.04, take_profit_ratio: 0.12, trailing_stop_ratio: 0.02,
    add_position_threshold: 0.05, max_add_count: 1, add_position_ratio: 0.08, reduce_position_ratio: 0.25,
    single_open_ratio: 0.08 },
]

beforeEach(() => {
  vi.clearAllMocks()
  ;(getPortfolios as any).mockResolvedValue(mockPortfolios)
  ;(getStockPools as any).mockResolvedValue(mockPools)
  ;(getFormulas as any).mockResolvedValue(mockFormulas)
  ;(getStrategies as any).mockResolvedValue(mockStrategies)
  ;(takeLastApiWarnings as any).mockReturnValue([])
})

// 组合级多股票池选择器：点触发器 → 点目标选项（第一项即主池 stock_pool_id）
async function selectPool(w: any, value = 1) {
  const trigger = w.find('[data-field="stock_pool_ids"]')
  if (!trigger.exists()) throw new Error('pool trigger not found')
  await trigger.trigger('click')
  const options = w.findAll(`[data-test="pool-multi-option"][data-value="${value}"]`)
  const option = options[options.length - 1]
  if (!option) throw new Error(`pool option ${value} not found`)
  await option.trigger('click')
}

describe('Portfolios.vue — 组合列表（树状）', () => {
  it('挂载后渲染组合列表，显名称/子策略数/状态', async () => {
    const w = mount(Portfolios)
    await flushPromises()

    const rows = w.findAll('tbody tr').filter(r => !r.classes('strategy-sub-row'))
    expect(rows.length).toBe(2)
    expect(w.text()).toContain('稳健组合')
    expect(w.text()).toContain('激进组合')
    expect(w.text()).toContain('2 个子策略')
    expect(w.text()).toContain('0 个子策略')
  })

  it('每行含[编辑]与展开按钮，未展开时无子策略子行', async () => {
    const w = mount(Portfolios)
    await flushPromises()

    expect(w.findAll('.strategy-sub-row').length).toBe(0)
    const firstRow = w.findAll('tbody tr').filter(r => !r.classes('strategy-sub-row'))[0]
    expect(firstRow.text()).toContain('编辑')
    expect(firstRow.find('button.toggle-expand').exists()).toBe(true)
  })

  it('点展开按钮 → 调 getStrategies(pid)，子策略子行出现', async () => {
    const w = mount(Portfolios)
    await flushPromises()

    const toggle = w.findAll('button.toggle-expand')[0]  // 组合1
    await toggle.trigger('click')
    await flushPromises()

    expect(getStrategies).toHaveBeenCalledTimes(1)
    expect((getStrategies as any).mock.calls[0][0]).toBe(1)  // pid
    // 子策略子行渲染
    const subRows = w.findAll('.strategy-sub-row')
    expect(subRows.length).toBe(2)
    expect(w.text()).toContain('主策略')
    expect(w.text()).toContain('从策略')
  })

  it('再点展开按钮 → 折叠，子策略子行消失', async () => {
    const w = mount(Portfolios)
    await flushPromises()

    const toggle = w.findAll('button.toggle-expand')[0]
    await toggle.trigger('click')
    await flushPromises()
    expect(w.findAll('.strategy-sub-row').length).toBe(2)

    await toggle.trigger('click')
    await flushPromises()
    expect(w.findAll('.strategy-sub-row').length).toBe(0)
  })

  it('点[+新建组合]弹 Modal，含名称/股票池下拉，无子策略卡片', async () => {
    const w = mount(Portfolios)
    await flushPromises()

    expect(w.find('.modal-overlay').exists()).toBe(false)
    await w.find('button.btn-primary').trigger('click')  // +新建组合
    expect(w.find('.modal-overlay').exists()).toBe(true)
    expect(w.text()).toContain('新建组合')
    expect(w.find('[data-field="stock_pool_ids"]').exists()).toBe(true)
    // 股票池改用可搜索选择器，不再把全部池平铺进原生 select
    expect(w.findAll('select').some(s => s.html().includes('tq自选'))).toBe(false)
    expect(w.text()).not.toContain('添加子策略')
    expect(w.findAll('.strategy-card').length).toBe(0)
  })

  it('组合 Modal 含交易成本字段，且每个参数显示名称（label）', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    // 参数名称以 label 显示
    expect(w.text()).toContain('最低佣金')
    expect(w.text()).toContain('买佣金率')
    expect(w.text()).toContain('卖佣金率')
    expect(w.text()).toContain('印花税率')
    expect(w.text()).toContain('过户费率')
    expect(w.text()).toContain('滑点')
  })

  it('比例字段弹窗显示百分比，提交转小数；金额字段不转', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 新建组合（取默认值）

    // 新建默认基准 = 上证指数（000001.SH），编辑/切换不影响该默认
    const benchSelect = w.find('select[data-field="benchmark_index"]')
    expect((benchSelect.element as HTMLSelectElement).value).toBe('000001.SH')

    // 默认 max_drawdown=0.2 → 显示 20（百分比）
    const drawdownInput = w.find('input[data-field="max_drawdown"]')
    expect(Number((drawdownInput.element as HTMLInputElement).value)).toBe(20)
    // buy_commission_rate=0.00025 → 显示 0.025
    const commInput = w.find('input[data-field="buy_commission_rate"]')
    expect(Number((commInput.element as HTMLInputElement).value)).toBeCloseTo(0.025, 3)
    // min_commission 是金额 → 显示 5，不转百分比
    const minCommInput = w.find('input[data-field="min_commission"]')
    expect(Number((minCommInput.element as HTMLInputElement).value)).toBe(5)
    // transfer_fee_rate=0.00001 → 显示 0.001（百分比）
    const transferInput = w.find('input[data-field="transfer_fee_rate"]')
    expect(Number((transferInput.element as HTMLInputElement).value)).toBeCloseTo(0.001, 6)
    // 新建默认最大持仓数 20（2026-12-18 与子策略 max_positions=20 对齐）
    const holdingsInput = w.find('input[data-field="max_holdings"]')
    expect(Number((holdingsInput.element as HTMLInputElement).value)).toBe(20)

    await w.find('input[data-field="name"]').setValue('ROUND_TRIP')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createPortfolio as any).mock.calls[0][0]
    // 提交体：比例转回小数
    expect(arg.max_drawdown).toBeCloseTo(0.2)
    expect(arg.buy_commission_rate).toBeCloseTo(0.00025, 6)
    expect(arg.stamp_duty_rate).toBeCloseTo(0.0005, 6)
    expect(arg.transfer_fee_rate).toBeCloseTo(0.00001, 8)
    // 金额不转
    expect(arg.min_commission).toBe(5)
    expect(arg.initial_capital).toBe(2000000)
    expect(arg.max_holdings).toBe(20)  // 数量字段不转百分比
    // 新建默认滑点 0.2%（落库为比例 0.002）
    expect(arg.slippage).toBeCloseTo(0.002, 6)
    // select 字段保持字符串/原值，不被 Number() 转成 NaN
    expect(arg.trading_session).toBe('full')
    expect(arg.stock_pool_id).toBe(1)
    expect(arg.benchmark_index).toBe('000001.SH')
  })

  it('填组合表 + 提交 → 调 createPortfolio，strategies 为空数组', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('NEW_PS')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createPortfolio).toHaveBeenCalledTimes(1)
    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.name).toBe('NEW_PS')
    expect(arg.strategies).toEqual([])
    // 执行真实感三项默认开启（2026-12-18）；可见的系数/占比随默认提交
    expect(arg.price_limit_check_enabled).toBe(true)
    expect(arg.volume_limit_enabled).toBe(true)
    expect(arg.volume_limit_ratio).toBeCloseTo(0.05)
    expect(arg.adaptive_slippage_enabled).toBe(true)
    expect(arg.slippage_impact_coef).toBeCloseTo(0.1)
  })

  it('默认开启的自适应滑点改冲击系数 25% → 提交 enabled=true / coef=0.25', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('NEW_PS')
    await selectPool(w, 1)
    await w.find('input[data-field="adaptive_slippage_enabled"]').setValue(true)
    await w.find('input[data-field="slippage_impact_coef"]').setValue('25')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.adaptive_slippage_enabled).toBe(true)
    expect(arg.slippage_impact_coef).toBeCloseTo(0.25)
  })

  it('配置指南按钮 → 打开指南弹窗（含动态仓位/容量上限说明）', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 打开新建组合
    await w.find('[data-field="guide-toggle"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('配置指南')
    expect(w.text()).toContain('容量上限')
    expect(w.text()).toContain('成交量约束')
  })

  it('新建子策略弹窗 → 配置指南按钮打开子策略指南（含轮动/主从说明）', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    // 展开第一个组合行
    await w.find('button.toggle-expand').trigger('click')
    await flushPromises()
    // 打开新建子策略
    const addBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await addBtn.trigger('click')
    await flushPromises()
    await w.find('[data-field="strategy-guide-toggle"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('子策略配置指南')
    expect(w.text()).toContain('OPEN 择优轮动')
    expect(w.text()).toContain('主从策略')
  })

  it('提交失败（422）→ alert 错误且弹窗保持打开，不静默卡死', async () => {
    ;(createPortfolio as any).mockRejectedValue({ response: { data: { message: '股票池不存在' } } })
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 新建组合
    await w.find('input[data-field="name"]').setValue('X')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')  // 确定
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(w.text()).toContain('新建组合')  // 弹窗仍打开
    vi.unstubAllGlobals()
  })

  it('点某行[编辑] → 回填（比例转百分比显示）并提交调 updatePortfolio（比例转回小数）', async () => {
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    ;(getPortfolioDetail as any).mockResolvedValue(mockPortfolios[0])
    const w = mount(Portfolios)
    await flushPromises()

    const editBtn = w.findAll('button').find(b => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('编辑组合')
    // 编辑回显组合自身保存的基准（000300.SH），不被新建默认覆盖
    const benchSelect = w.find('select[data-field="benchmark_index"]')
    expect((benchSelect.element as HTMLSelectElement).value).toBe('000300.SH')
    // 回填后 max_drawdown 显示百分比 20
    const drawdownInput = w.find('input[data-field="max_drawdown"]')
    expect(Number((drawdownInput.element as HTMLInputElement).value)).toBe(20)

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(updatePortfolio).toHaveBeenCalledTimes(1)
    expect((updatePortfolio as any).mock.calls[0][0]).toBe(1)
    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.max_drawdown).toBeCloseTo(0.2)
    expect(arg.min_commission).toBe(5)
    expect(arg.benchmark_index).toBe('000300.SH')
  })

  it('编辑回填名额分配口径（industry_settings.open_rank_mode）并原样提交', async () => {
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      industry_settings: { open_rank_mode: 'industry' },
    })
    const w = mount(Portfolios)
    await flushPromises()

    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    const sel = w.find('select[data-field="open_rank_mode"]')
    expect(sel.exists()).toBe(true)
    // 修复前表单没铺该字段 → 下拉空白，即使已保存也看不见
    expect((sel.element as HTMLSelectElement).value).toBe('industry')

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.open_rank_mode).toBe('industry')
  })

  it('新建组合名额分配口径默认 code_order：下拉有选中值且提交携带该字段（不留空白/断链）', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 新建组合
    await flushPromises()

    const sel = w.find('select[data-field="open_rank_mode"]')
    expect(sel.exists()).toBe(true)
    // 修复前空表单缺该键 → v-model=undefined → 原生 select 显示空白（首项虽渲染但无选中）
    expect((sel.element as HTMLSelectElement).value).toBe('code_order')
    // 四档齐全（含 signal_strength），否则界面能选的档位少于后端支持
    const values = sel.findAll('option').map(o => (o.element as HTMLOptionElement).value)
    expect(values).toEqual(['code_order', 'random', 'industry', 'signal_strength'])

    await w.find('input[data-field="name"]').setValue('RANK_DEFAULT')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(createPortfolio).toHaveBeenCalledTimes(1)
    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.open_rank_mode).toBe('code_order')
  })

  it('补齐固定种子/背离看板 UI：默认 20261207 与关闭，随机档可见，提交携带', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // 新建组合
    await flushPromises()

    const seed = w.find('input[data-field="open_rank_seed"]')
    expect(seed.exists()).toBe(true)
    expect((seed.element as HTMLInputElement).value).toBe('20261207')
    // v-show 加在父 .field-row 上，本版本 DOMWrapper.isVisible 不向上追溯 → 直接查父元素样式
    expect(seed.element.parentElement?.getAttribute('style') || '').toContain('display: none')
    await w.find('select[data-field="open_rank_mode"]').setValue('random')
    expect(seed.element.parentElement?.getAttribute('style') || '').not.toContain('display: none')

    const hint = w.find('input[data-field="industry_divergence_hint"]')
    expect(hint.exists()).toBe(true)
    expect((hint.element as HTMLInputElement).checked).toBe(false)

    await seed.setValue('12345')
    await hint.setValue(true)
    await w.find('input[data-field="name"]').setValue('SEED_TEST')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createPortfolio).toHaveBeenCalledTimes(1)
    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.open_rank_seed).toBe(12345)
    expect(arg.industry_divergence_hint).toBe(true)
  })

  it('编辑回显固定种子/背离开关；切回非随机档不携带 seed（不覆盖已存值）', async () => {
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      industry_settings: {
        open_rank_mode: 'random', open_rank_seed: 777,
        industry_divergence_hint: true,
      },
    })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    const seed = w.find('input[data-field="open_rank_seed"]')
    expect((seed.element as HTMLInputElement).value).toBe('777')
    const hint = w.find('input[data-field="industry_divergence_hint"]')
    expect((hint.element as HTMLInputElement).checked).toBe(true)

    await w.find('select[data-field="open_rank_mode"]').setValue('code_order')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.open_rank_mode).toBe('code_order')
    expect('open_rank_seed' in arg).toBe(false)
    expect(arg.industry_divergence_hint).toBe(true)
  })

  it('点某行[删除] → 调 deletePortfolio(id)', async () => {    ;(deletePortfolio as any).mockResolvedValue(null)
    vi.stubGlobal('confirm', () => true)
    const w = mount(Portfolios)
    await flushPromises()

    const delBtn = w.findAll('button.btn-danger').find(b => b.text().includes('删除'))!
    await delBtn.trigger('click')
    await flushPromises()

    expect(deletePortfolio).toHaveBeenCalledTimes(1)
    expect((deletePortfolio as any).mock.calls[0][0]).toBe(1)
    vi.unstubAllGlobals()
  })
})

describe('Portfolios.vue — 子策略（树状子行 + 弹窗）', () => {
  async function expandFirst(w: any) {
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
  }

  it('展开后子策略子行含[编辑]/[删除]，区域含[+新建子策略]', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)

    const subRows = w.findAll('.strategy-sub-row')
    expect(subRows[0].text()).toContain('编辑')
    expect(subRows[0].text()).toContain('删除')
    expect(w.text()).toContain('+ 新建子策略')
  })

  it('点[+新建子策略]弹 Modal，含风控/加仓参数字段且显示名称', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)

    expect(w.find('.modal-overlay').exists()).toBe(false)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')
    expect(w.find('.modal-overlay').exists()).toBe(true)

    // 参数名称 label
    expect(w.text()).toContain('止损')
    expect(w.text()).toContain('止盈')
    expect(w.text()).toContain('移动止损')
    expect(w.text()).toContain('加仓阈值')
    expect(w.text()).toContain('加仓次数')
    expect(w.text()).toContain('加仓比例')
    expect(w.text()).toContain('减仓比例')
  })

  it('子策略 Modal 比例字段显示百分比，提交转小数', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 20 })
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')

    // 新建默认 capital_ratio=100% / max_positions=20 / single_open_ratio=5%
    const capInput = w.find('input[data-field="capital_ratio"]')
    expect(Number((capInput.element as HTMLInputElement).value)).toBe(100)
    const posInput = w.find('input[data-field="max_positions"]')
    expect(Number((posInput.element as HTMLInputElement).value)).toBe(20)
    const srInput = w.find('input[data-field="single_open_ratio"]')
    expect(Number((srInput.element as HTMLInputElement).value)).toBe(5)

    await w.find('input[data-field="name"]').setValue('NEW_S')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createStrategy).toHaveBeenCalledTimes(1)
    const args = (createStrategy as any).mock.calls[0]
    expect(args[0]).toBe(1)  // pid
    expect(args[1].name).toBe('NEW_S')
    expect(args[1].capital_ratio).toBeCloseTo(1.0)  // 转回小数
    expect(args[1].max_positions).toBe(20)          // 数量不转
    expect(args[1].single_open_ratio).toBeCloseTo(0.05)
  })

  it('保存成功但后端返回跨字段错配 warning → alert 展示，不回滚保存', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 20 })
    ;(takeLastApiWarnings as any).mockReturnValue(['单仓占比为 0%，该策略将永不开仓'])
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')
    await w.find('input[data-field="name"]').setValue('WARN_S')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(createStrategy).toHaveBeenCalledTimes(1)
    expect(alertMock).toHaveBeenCalled()
    expect(alertMock.mock.calls[0][0]).toContain('参数错配')
    expect(alertMock.mock.calls[0][0]).toContain('永不开仓')
  })

  it('单仓占比动态计算：改最大持仓/资金占比自动均分，提示显示匹配与建议值', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')

    // 新建默认 100 / 20 / 5 → 三者自洽，提示匹配
    expect(w.find('[data-test="position-fit-hint"]').text()).toContain('匹配')
    expect(w.find('[data-test="position-fit-bar"]').text()).toContain('5%')

    // 改最大持仓 40 → 单仓占比自动变 2.5%（100 ÷ 40）
    await w.find('input[data-field="max_positions"]').setValue('40')
    await flushPromises()
    expect(Number((w.find('input[data-field="single_open_ratio"]').element as HTMLInputElement).value)).toBeCloseTo(2.5)
    expect(w.find('[data-test="position-fit-hint"]').text()).toContain('匹配')

    // 改资金占比 60（仍 40 仓）→ 自动变 1.5%
    await w.find('input[data-field="capital_ratio"]').setValue('60')
    await flushPromises()
    expect(Number((w.find('input[data-field="single_open_ratio"]').element as HTMLInputElement).value)).toBeCloseTo(1.5)
  })

  it('单仓占比手工设定后不再被自动覆盖；不匹配时提示谁生效且不拦保存', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 21 })
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')

    // 手工设 5%（默认已是 5%，需先改再改回以触发手工标记）
    await w.find('input[data-field="single_open_ratio"]').setValue('6')
    await w.find('input[data-field="single_open_ratio"]').setValue('5')
    await flushPromises()
    // 改持仓数为 40，手工态不应自动重算为 2.5
    await w.find('input[data-field="max_positions"]').setValue('40')
    await flushPromises()
    expect(Number((w.find('input[data-field="single_open_ratio"]').element as HTMLInputElement).value)).toBe(5)
    const hint = w.find('[data-test="position-fit-hint"]').text()
    expect(hint).toContain('不匹配')
    expect(hint).toContain('200%')       // 40 × 5% = 200% > 100%
    expect(hint).toContain('不拦截')     // 回测口径：不校验、以单仓占比定量

    // 点“按持仓数均分”恢复自动并重算为 2.5%
    await w.find('[data-action="apply-single-ratio"]').trigger('click')
    await flushPromises()
    expect(Number((w.find('input[data-field="single_open_ratio"]').element as HTMLInputElement).value)).toBeCloseTo(2.5)

    // 不匹配不拦保存：设置最大持仓 40 / 单仓 5% 后仍能提交，落库值原样
    await w.find('input[data-field="single_open_ratio"]').setValue('5')
    await w.find('input[data-field="name"]').setValue('MISMATCH_S')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(createStrategy).toHaveBeenCalledTimes(1)
    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.max_positions).toBe(40)
    expect(arg.single_open_ratio).toBeCloseTo(0.05)
  })

  it('新建子策略默认加仓阈值为 -1（任何价都加）', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')

    const input = w.find('input[data-field="add_position_threshold"]')
    expect(Number((input.element as HTMLInputElement).value)).toBe(-1)
  })

  it('加仓阈值填 -1（任何价都加）→ 提交保持 -1，不除以 100', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 20 })
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')

    await w.find('input[data-field="add_position_threshold"]').setValue('-1')
    await w.find('input[data-field="name"]').setValue('NEW_S')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createStrategy).toHaveBeenCalledTimes(1)
    const args = (createStrategy as any).mock.calls[0]
    expect(args[1].add_position_threshold).toBe(-1)
  })

  it('点子策略子行[编辑] → 回填（比例转百分比）并提交调 updateStrategy(pid, sid, req)', async () => {
    ;(updateStrategy as any).mockResolvedValue({ id: 10 })
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)

    const editBtn = w.findAll('.strategy-sub-row button').find(b => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('编辑子策略')
    // 回填 capital_ratio=0.6 → 显示 60
    const capInput = w.find('input[data-field="capital_ratio"]')
    expect(Number((capInput.element as HTMLInputElement).value)).toBe(60)

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(updateStrategy).toHaveBeenCalledTimes(1)
    const args = (updateStrategy as any).mock.calls[0]
    expect(args[0]).toBe(1)   // pid
    expect(args[1]).toBe(10)  // sid
    expect(args[2].capital_ratio).toBeCloseTo(0.6)  // 转回小数
  })

  it('补齐 14:50 反转处置：新建默认与合法两档，编辑回显 hold 并原样提交', async () => {
    ;(getStrategies as any).mockResolvedValue([
      { ...mockStrategies[0], reversal_disposition: 'hold' },
    ])
    ;(updateStrategy as any).mockResolvedValue({ id: 10 })
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)

    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')
    const sel = w.find('select[data-field="reversal_disposition"]')
    expect(sel.exists()).toBe(true)
    expect((sel.element as HTMLSelectElement).value).toBe('close_next_open')
    expect(sel.findAll('option').map(o => (o.element as HTMLOptionElement).value))
      .toEqual(['close_next_open', 'hold'])

    const cancelBtn = w.findAll('.modal-actions button').find(b => b.text() === '取消')!
    await cancelBtn.trigger('click')
    const editBtn = w.findAll('.strategy-sub-row button').find(b => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    const editSel = w.find('select[data-field="reversal_disposition"]')
    expect((editSel.element as HTMLSelectElement).value).toBe('hold')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (updateStrategy as any).mock.calls[0][2]
    expect(arg.reversal_disposition).toBe('hold')
  })

  it('点子策略子行[删除] → 调 deleteStrategy(pid, sid)', async () => {
    ;(deleteStrategy as any).mockResolvedValue({ code: 0, data: null })
    vi.stubGlobal('confirm', () => true)
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)

    const delBtn = w.findAll('.strategy-sub-row button.btn-danger').find(b => b.text() === '删除')!
    await delBtn.trigger('click')
    await flushPromises()

    expect(deleteStrategy).toHaveBeenCalledTimes(1)
    const args = (deleteStrategy as any).mock.calls[0]
    expect(args[0]).toBe(1)   // pid
    expect(args[1]).toBe(10)  // sid
    vi.unstubAllGlobals()
  })

  it('删除被引用子策略 → 拦截器/HTTP 错误 reject，前端 alert 提示且不刷新列表', async () => {
    // #42 + 拦截器后：deleteStrategy 返回 res.data.data（成功）或 reject（业务/HTTP 错误）。
    // 模拟后端 code:400 → 拦截器 reject 一个带 response.data.message 的错误。
    const err: any = new Error('请求失败')
    err.response = { data: { code: 400, message: '该子策略被回测或实盘交易记录引用，无法删除。请先删除相关的回测记录或实盘会话。' } }
    ;(deleteStrategy as any).mockRejectedValue(err)
    const alertMock = vi.fn()
    vi.stubGlobal('confirm', () => true)
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await expandFirst(w)

    const delBtn = w.findAll('.strategy-sub-row button.btn-danger').find(b => b.text() === '删除')!
    await delBtn.trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(alertMock.mock.calls[0][0]).toContain('被回测或实盘交易记录引用')
    vi.unstubAllGlobals()
  })
})

describe('Portfolios.vue — 执行真实感与策略增强', () => {
  it('组合表单含执行真实感开关并随 payload 提交', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // +新建组合

    expect(w.text()).toContain('执行真实感')
    expect(w.text()).toContain('涨跌停校验')
    expect(w.text()).toContain('默认开启')  // 说明文案同步
    // 执行真实感三项新建默认全开（2026-12-18）
    for (const key of ['price_limit_check_enabled', 'volume_limit_enabled', 'adaptive_slippage_enabled']) {
      expect((w.find(`input[data-field="${key}"]`).element as HTMLInputElement).checked).toBe(true)
    }

    // 成交量约束默认开启 → ratio 字段可见，默认 5%
    await flushPromises()
    const ratioInput = w.find('input[data-field="volume_limit_ratio"]')
    expect(Number((ratioInput.element as HTMLInputElement).value)).toBe(5)
    await w.find('input[data-field="name"]').setValue('NEW_PS')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.price_limit_check_enabled).toBe(true)
    expect(arg.volume_limit_enabled).toBe(true)
    expect(arg.volume_limit_ratio).toBeCloseTo(0.05)
  })

  it('子策略表单含策略增强组字段', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')

    expect(w.text()).toContain('策略增强')
    expect(w.find('input[data-field="rotation_enabled"]').exists()).toBe(true)
    expect(w.find('input[data-field="exposure_cap_enabled"]').exists()).toBe(true)
    expect(w.find('input[data-field="regime_filter_enabled"]').exists()).toBe(true)
  })

  it('组合表单含仓位模型与现金管理组，默认 dynamic，字段随 payload 提交', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')  // +新建组合

    expect(w.text()).toContain('仓位与现金管理')
    const psSel = w.find('select[data-field="position_sizing"]')
    expect(psSel.exists()).toBe(true)
    expect((psSel.element as HTMLSelectElement).value).toBe('dynamic')

    // 默认关闭现金管理增强 → 阈值字段隐藏（v-show 置 display:none）
    const eqRow = w.find('input[data-field="cash_enhance_equity_threshold"]').element.closest('.field-row') as HTMLElement
    expect(eqRow.style.display).toBe('none')
    await w.find('input[data-field="cash_enhance_enabled"]').setValue(true)
    await flushPromises()
    expect(eqRow.style.display).not.toBe('none')

    await w.find('input[data-field="name"]').setValue('NEW_PS')
    await selectPool(w, 1)
    await w.find('input[data-field="cash_enhance_equity_threshold"]').setValue('2000000')
    await w.find('input[data-field="cash_enhance_position_ratio_threshold"]').setValue('30')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.position_sizing).toBe('dynamic')
    expect(arg.cash_enhance_enabled).toBe(true)
    expect(arg.cash_enhance_equity_threshold).toBe(2000000)
    expect(arg.cash_enhance_position_ratio_threshold).toBeCloseTo(0.3)
  })
})

describe('Portfolios.vue — 提交前门控（快速失败）', () => {
  it('新建组合空名 → alert 且不调 createPortfolio', async () => {
    ;(createPortfolio as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock).toHaveBeenCalled()
    expect(createPortfolio).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('新建组合未选股票池 → alert 且不调 createPortfolio', async () => {
    ;(createPortfolio as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[data-field="name"]').setValue('NO_POOL')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('股票池')
    expect(createPortfolio).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('新建子策略从策略未选主策略 → alert 且不调 createStrategy', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('select[data-field="role"]').setValue('slave')
    await w.find('input[data-field="name"]').setValue('SLAVE_NO_MASTER')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('主策略')
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('新建子策略负止损比例 → alert 且不调 createStrategy', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const newSubBtn = w.findAll('button').find(b => b.text().includes('新建子策略'))!
    await newSubBtn.trigger('click')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('input[data-field="name"]').setValue('NEG')
    await w.find('input[data-field="stop_loss_ratio"]').setValue('-5')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('止损')
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })
})

describe('Portfolios.vue — 门控条件输入留空归一为 null（不再 422）', () => {
  it('开现金增强、两个阈值留空 → payload 为 null 且保存成功', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[data-field="cash_enhance_enabled"]').setValue(true)
    await flushPromises()
    await w.find('input[data-field="name"]').setValue('CASH_BLANK')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createPortfolio).toHaveBeenCalled()
    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.cash_enhance_enabled).toBe(true)
    expect(arg.cash_enhance_equity_threshold).toBeNull()
    expect(arg.cash_enhance_position_ratio_threshold).toBeNull()
  })

  it('动态仓位、容量上限留空 → equity_cap 为 null', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[data-field="name"]').setValue('CAP_BLANK')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect((createPortfolio as any).mock.calls[0][0].equity_cap).toBeNull()
  })

  it('上限处理模式默认 cap，可切 distribute 并随创建提交；说明含三条约束', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[data-field="name"]').setValue('CAP_MODE')
    await selectPool(w, 1)

    const sel = w.find('select[data-field="equity_cap_mode"]')
    expect((sel.element as HTMLSelectElement).value).toBe('cap')
    await sel.setValue('distribute')
    // 说明文案：只影响新开仓定量 / 不强制减仓 / 重启会话生效
    expect(w.text()).toContain('只影响新开仓定量')
    expect(w.text()).toContain('不会强制减仓')
    // 文案修正：上限处理模式只在回测生效，不再暗示实盘会读取
    expect(w.text()).toContain('本项仅在回测生效，实盘不读取')

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect((createPortfolio as any).mock.calls[0][0].equity_cap_mode).toBe('distribute')
  })

  it('组合级回测流动性口径默认旧口径，可切前 5 日均量并随创建提交', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[data-field="name"]').setValue('LC')
    await selectPool(w, 1)
    // 该字段在成交量约束开启时才显示
    await w.find('input[data-field="volume_limit_enabled"]').setValue(true)
    await flushPromises()

    const sel = w.find('select[data-field="liquidity_caliber"]')
    expect(sel.exists()).toBe(true)
    expect((sel.element as HTMLSelectElement).value).toBe('same_day_bar')
    await sel.setValue('prev5d_avg')
    expect(w.text()).toContain('严格不含当日')
    expect(w.text()).toContain('run 级覆盖组合默认')

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect((createPortfolio as any).mock.calls[0][0].liquidity_caliber).toBe('prev5d_avg')
  })

  it('组合级滑点分母口径默认旧口径，可切前 5 日均量并随创建提交', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')
    await w.find('input[data-field="name"]').setValue('SC')
    await selectPool(w, 1)
    await w.find('input[data-field="adaptive_slippage_enabled"]').setValue(true)
    await flushPromises()

    const sel = w.find('select[data-field="slippage_caliber"]')
    expect(sel.exists()).toBe(true)
    expect((sel.element as HTMLSelectElement).value).toBe('same_day_bar')
    await sel.setValue('prev5d_avg')
    expect(w.text()).toContain('仅影响自适应滑点的冲击参与率分母')

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect((createPortfolio as any).mock.calls[0][0].slippage_caliber).toBe('prev5d_avg')
  })

  it('开市场状态闸、趋势字段清空 → payload 为 null', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 77 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('新建子策略'))!.trigger('click')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('input[data-field="name"]').setValue('REGIME_BLANK')
    await w.find('input[data-field="regime_filter_enabled"]').setValue(true)
    await flushPromises()
    await w.find('input[data-field="trend_trailing_stop_ratio"]').setValue('3')
    await w.find('input[data-field="trend_max_positions"]').setValue('5')
    await w.find('input[data-field="trend_trailing_stop_ratio"]').setValue('')
    await w.find('input[data-field="trend_max_positions"]').setValue('')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createStrategy).toHaveBeenCalled()
    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.regime_filter_enabled).toBe(true)
    expect(arg.trend_trailing_stop_ratio).toBeNull()
    expect(arg.trend_max_positions).toBeNull()
  })

  it('开轮动但动量 bars 清空 → 明确提示且不提交', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('新建子策略'))!.trigger('click')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('input[data-field="name"]').setValue('ROT_BLANK')
    await w.find('input[data-field="rotation_enabled"]').setValue(true)
    await flushPromises()
    await w.find('input[data-field="rotation_momentum_bars"]').setValue('')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(alertMock.mock.calls[0][0]).toContain('轮动动量bars')
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })
})

describe('Portfolios.vue — 实盘预警调度（表单）', () => {
  async function openNewStrategy(w: any) {
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    await w.findAll('button').find((b: any) => b.text().includes('新建子策略'))!.trigger('click')
  }

  it('子策略表单含「实盘预警调度」组与四个字段', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)

    expect(w.text()).toContain('实盘预警调度')
    expect(w.text()).toContain('信号频率')
    expect(w.text()).toContain('推送时点')
    expect(w.text()).toContain('周几推送')
    expect(w.text()).toContain('数据口径')
    const freqSel = w.find('select[data-field="signal_frequency"]')
    expect(freqSel.exists()).toBe(true)
    expect(freqSel.html()).toContain('跟随周期')
    expect(w.find('input[data-field="signal_at"]').exists()).toBe(true)
    expect(w.find('input[data-field="signal_weekday"]').exists()).toBe(true)
    const deSel = w.find('select[data-field="signal_data_end"]')
    expect(deSel.exists()).toBe(true)
    expect(deSel.html()).toContain('按频率默认')
  })

  it('默认不填 → payload 四字段全 null（不发空串）', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 20 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('input[data-field="name"]').setValue('ALERT_DEFAULT')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.signal_frequency).toBeNull()
    expect(arg.signal_at).toBeNull()
    expect(arg.signal_weekday).toBeNull()
    expect(arg.signal_data_end).toBeNull()
  })

  it('填写 1d@15:05 + current → payload 原样携带', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 20 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('select[data-field="signal_frequency"]').setValue('1d')
    await w.find('input[data-field="signal_at"]').setValue('15:05')
    await w.find('select[data-field="signal_data_end"]').setValue('current')
    await w.find('input[data-field="name"]').setValue('ALERT_SET')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.signal_frequency).toBe('1d')
    expect(arg.signal_at).toBe('15:05')
    expect(arg.signal_weekday).toBeNull()
    expect(arg.signal_data_end).toBe('current')
  })

  it('编辑回填 1w@09:00/周一/completed，提交 round-trip；清空 weekday → null', async () => {
    ;(updateStrategy as any).mockResolvedValue({ id: 10 })
    ;(getStrategies as any).mockResolvedValue([{
      ...mockStrategies[0],
      signal_frequency: '1w', signal_at: '09:00', signal_weekday: 1, signal_data_end: 'completed',
    }])
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const editBtn = w.findAll('.strategy-sub-row button').find((b: any) => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    expect((w.find('select[data-field="signal_frequency"]').element as HTMLSelectElement).value).toBe('1w')
    expect((w.find('input[data-field="signal_at"]').element as HTMLInputElement).value).toBe('09:00')
    expect(Number((w.find('input[data-field="signal_weekday"]').element as HTMLInputElement).value)).toBe(1)

    await w.find('input[data-field="signal_weekday"]').setValue('')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(updateStrategy).toHaveBeenCalledTimes(1)
    const arg = (updateStrategy as any).mock.calls[0][2]
    expect(arg.signal_frequency).toBe('1w')
    expect(arg.signal_at).toBe('09:00')
    expect(arg.signal_weekday).toBeNull()
    expect(arg.signal_data_end).toBe('completed')
  })
})

describe('Portfolios.vue — 实盘执行（批次1 配置分组）', () => {
  async function openNewStrategy(w: any) {
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    await w.findAll('button').find((b: any) => b.text().includes('新建子策略'))!.trigger('click')
  }

  it('子策略表单含「实盘执行」组与五个字段', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)

    expect(w.text()).toContain('执行控制')
    expect(w.text()).toContain('撤单追价重下')
    expect(w.text()).toContain('追价重下次数')
    expect(w.text()).toContain('大额拆单')
    expect(w.text()).toContain('拆单阈值')
    expect(w.text()).toContain('风控评估时点')
    expect(w.find('input[data-field="requote_enabled"]').exists() ||
           w.find('select[data-field="requote_enabled"]').exists() ||
           w.find('[data-field="requote_enabled"]').exists()).toBe(true)
    expect(w.find('input[data-field="requote_max_attempts"]').exists()).toBe(true)
    expect(w.find('[data-field="split_order_enabled"]').exists()).toBe(true)
    expect(w.find('input[data-field="split_order_threshold"]').exists()).toBe(true)
    const rtSel = w.find('select[data-field="risk_timing"]')
    expect(rtSel.exists()).toBe(true)
    expect(rtSel.html()).toContain('next_day')
    expect(rtSel.html()).toContain('immediate')
  })

  it('风控评估周期与信号周期分列：默认跟随、可选 5m 并原样提交', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 32 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)

    // 与「周期」是两个独立字段（分列）
    expect(w.find('select[data-field="period"]').exists()).toBe(true)
    const evalSel = w.find('select[data-field="risk_eval_periods"]')
    expect(evalSel.exists()).toBe(true)
    expect(evalSel.html()).toContain('跟随信号周期')
    // 提示 1m/5m 更敏感且与日线口径不可比
    expect(w.text()).toContain('不可比')

    await evalSel.setValue('5m')
    await w.find('input[data-field="name"]').setValue('RISK_EVAL_5M')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.risk_eval_periods).toBe('5m')
    expect(arg.period).toBe('1d')
  })

  it('编辑回填风控评估周期（多周期值可见且不被清空）', async () => {
    ;(updateStrategy as any).mockResolvedValue({ id: 10 })
    ;(getStrategies as any).mockResolvedValue([{
      ...mockStrategies[0],
      risk_eval_periods: '1m,5m',
    }])
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const editBtn = w.findAll('.strategy-sub-row button').find((b: any) => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    const sel = w.find('select[data-field="risk_eval_periods"]')
    expect((sel.element as HTMLSelectElement).value).toBe('1m,5m')
    // 下拉里有多周期选项（避免空白）
    expect(sel.html()).toContain('1m,5m')
  })

  it('默认 payload：重下/拆单关、重试 2、阈值 500000、时点 next_day', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 30 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('input[data-field="name"]').setValue('EXEC_DEFAULT')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.requote_enabled).toBe(false)
    expect(arg.requote_max_attempts).toBe(2)
    expect(arg.split_order_enabled).toBe(false)
    expect(arg.split_order_threshold).toBe(500000)
    expect(arg.risk_timing).toBe('next_day')
  })

  it('开启重下 + 重试 3 + 拆单阈值 600000 + immediate → payload 原样携带', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 31 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('[data-field="requote_enabled"]').setValue(true)
    await w.find('input[data-field="requote_max_attempts"]').setValue('3')
    await w.find('input[data-field="split_order_threshold"]').setValue('600000')
    await w.find('select[data-field="risk_timing"]').setValue('immediate')
    await w.find('input[data-field="name"]').setValue('EXEC_SET')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.requote_enabled).toBe(true)
    expect(arg.requote_max_attempts).toBe(3)
    expect(arg.split_order_threshold).toBe(600000)
    expect(arg.risk_timing).toBe('immediate')
  })

  it('编辑回填实盘执行配置，提交 round-trip', async () => {
    ;(updateStrategy as any).mockResolvedValue({ id: 10 })
    ;(getStrategies as any).mockResolvedValue([{
      ...mockStrategies[0],
      requote_enabled: true, requote_max_attempts: 3,
      split_order_enabled: true, split_order_threshold: 800000,
      risk_timing: 'immediate',
    }])
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const editBtn = w.findAll('.strategy-sub-row button').find((b: any) => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    expect((w.find('input[data-field="requote_max_attempts"]').element as HTMLInputElement).value).toBe('3')
    expect((w.find('input[data-field="split_order_threshold"]').element as HTMLInputElement).value).toBe('800000')
    expect((w.find('select[data-field="risk_timing"]').element as HTMLSelectElement).value).toBe('immediate')

    await w.find('input[data-field="requote_max_attempts"]').setValue('5')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(updateStrategy).toHaveBeenCalledTimes(1)
    const arg = (updateStrategy as any).mock.calls[0][2]
    expect(arg.requote_enabled).toBe(true)
    expect(arg.requote_max_attempts).toBe(5)
    expect(arg.split_order_enabled).toBe(true)
    expect(arg.split_order_threshold).toBe(800000)
    expect(arg.risk_timing).toBe('immediate')
  })
})

describe('Portfolios.vue — 单笔最大金额（max_order_amount）', () => {
  async function openNewStrategy(w: any) {
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    await w.findAll('button').find((b: any) => b.text().includes('新建子策略'))!.trigger('click')
  }

  it('子策略表单「实盘执行」组含单笔最大金额输入（留空=不限）', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)

    expect(w.text()).toContain('单笔最大金额')
    const input = w.find('input[data-field="max_order_amount"]')
    expect(input.exists()).toBe(true)
    expect(input.attributes('placeholder')).toBe('留空=不限')
  })

  it('默认留空 → payload max_order_amount null（不限）', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 40 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('input[data-field="name"]').setValue('AMOUNT_DEFAULT')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.max_order_amount).toBeNull()
  })

  it('填 200000 → payload 原样携带数字 200000', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 41 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('input[data-field="max_order_amount"]').setValue('200000')
    await w.find('input[data-field="name"]').setValue('AMOUNT_SET')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.max_order_amount).toBe(200000)
  })

  it('非正数（-5）→ 前端拦截不提交', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('input[data-field="max_order_amount"]').setValue('-5')
    await w.find('input[data-field="name"]').setValue('AMOUNT_BAD')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('编辑回填 max_order_amount，提交 round-trip', async () => {
    ;(updateStrategy as any).mockResolvedValue({ id: 10 })
    ;(getStrategies as any).mockResolvedValue([{
      ...mockStrategies[0],
      max_order_amount: 200000,
    }])
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const editBtn = w.findAll('.strategy-sub-row button').find((b: any) => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    expect((w.find('input[data-field="max_order_amount"]').element as HTMLInputElement).value).toBe('200000')

    await w.find('input[data-field="max_order_amount"]').setValue('300000')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(updateStrategy).toHaveBeenCalledTimes(1)
    const arg = (updateStrategy as any).mock.calls[0][2]
    expect(arg.max_order_amount).toBe(300000)
  })

  // 单笔权益比例上限（2026-12-05）：与绝对金额取小，随净值等比
  it('填 2% → payload 转小数 0.02；留空 → null', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 42 })
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    expect(w.find('input[data-field="max_order_pct_equity"]').exists()).toBe(true)
    await w.find('input[data-field="max_order_pct_equity"]').setValue('2')
    await w.find('input[data-field="name"]').setValue('PCT_SET')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.max_order_pct_equity).toBeCloseTo(0.02, 10)
  })

  it('占位符与提示写明「与绝对金额取小、随净值等比」', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    const input = w.find('input[data-field="max_order_pct_equity"]')
    expect(input.attributes('placeholder')).toBe('留空=不限')
    expect(w.text()).toContain('单笔权益比例上限')
  })
})

describe('Portfolios.vue — 实盘预警调度（提交校验）', () => {
  async function openNewStrategy(w: any) {
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    await w.findAll('button').find((b: any) => b.text().includes('新建子策略'))!.trigger('click')
  }

  it('推送时点非 HH:MM（9:5）→ 拦截且不提交', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('input[data-field="signal_at"]').setValue('9:5')
    await w.find('input[data-field="name"]').setValue('BAD_AT')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('HH:MM')
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('周几 6 → 拦截且不提交', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('select[data-field="signal_frequency"]').setValue('1w')
    await w.find('input[data-field="signal_weekday"]').setValue('6')
    await w.find('input[data-field="name"]').setValue('BAD_WD')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('1-5')
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('period=1d 选频率 1m（更细）→ 拦截且不提交', async () => {
    ;(createStrategy as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('select[data-field="period"]').setValue('1d')
    await w.find('select[data-field="signal_frequency"]').setValue('1m')
    await w.find('input[data-field="name"]').setValue('BAD_FREQ')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect(alertMock.mock.calls[0][0]).toContain('不能比周期更细')
    expect(createStrategy).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('1w@09:00 周五 completed（period=1d）→ 合法提交，payload 四字段正确', async () => {
    ;(createStrategy as any).mockResolvedValue({ id: 21 })
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await openNewStrategy(w)
    await w.find('select[data-field="period"]').setValue('1d')
    await w.find('select[data-field="signal_frequency"]').setValue('1w')
    await w.find('input[data-field="signal_at"]').setValue('09:00')
    await w.find('input[data-field="signal_weekday"]').setValue('5')
    await w.find('select[data-field="signal_data_end"]').setValue('completed')
    await w.find('input[data-field="name"]').setValue('ALERT_1W_OK')
    await w.find('select[data-field="formula_id"]').setValue('1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    // 不弹 alert：weekday 边界 5 合法（同 1），1w + completed 数据口径合法
    expect(alertMock).not.toHaveBeenCalled()
    expect(createStrategy).toHaveBeenCalledTimes(1)
    const arg = (createStrategy as any).mock.calls[0][1]
    expect(arg.signal_frequency).toBe('1w')
    expect(arg.signal_at).toBe('09:00')
    expect(arg.signal_weekday).toBe(5)
    expect(arg.signal_data_end).toBe('completed')
    vi.unstubAllGlobals()
  })
})

describe('Portfolios.vue — 子策略列表行预警调度摘要', () => {
  it('展开后子行显示「信号 1d@15:05」与「信号 1w@09:00 周一 已完成」', async () => {
    ;(getStrategies as any).mockResolvedValue([
      { ...mockStrategies[0], signal_frequency: '1d', signal_at: '15:05', signal_weekday: null, signal_data_end: 'current' },
      { ...mockStrategies[1], signal_frequency: '1w', signal_at: '09:00', signal_weekday: 1, signal_data_end: 'completed' },
    ])
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    expect(w.text()).toContain('信号 1d@15:05')
    expect(w.text()).toContain('信号 1w@09:00 周一 已完成')
  })

  it('未配置调度 → 「信号 5m」（跟随周期，无 @ 标注）', async () => {
    ;(getStrategies as any).mockResolvedValue([{ ...mockStrategies[0], period: '5m' }])
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    expect(w.text()).toContain('信号 5m')
    expect(w.text()).not.toContain('信号 5m@')
  })
})

describe('Portfolios.vue — 单票上限 / 现金下限（仅实盘，默认不限制）', () => {
  it('新建弹窗默认不限制：输入留空、说明文案可见、提交两字段为 null', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    const sp = w.find('input[data-field="max_single_position_pct"]')
    const mc = w.find('input[data-field="min_cash_reserve_pct"]')
    expect(sp.exists()).toBe(true)
    expect(mc.exists()).toBe(true)
    // 默认态：不预填任何值（非 0 默认值会改变次日实际报单结果）
    expect((sp.element as HTMLInputElement).value).toBe('')
    expect((mc.element as HTMLInputElement).value).toBe('')
    expect((sp.element as HTMLInputElement).placeholder).toBe('留空=不限制')
    // 说明：判定口径 + 仅实盘生效
    expect(w.text()).toContain('买入后该票市值 ÷ 组合总资产')
    expect(w.text()).toContain('买入后剩余现金 ÷ 组合总资产')
    expect(w.text()).toContain('仅实盘生效，回测不读')

    await w.find('input[data-field="name"]').setValue('PS_NOLIMIT')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createPortfolio).toHaveBeenCalledTimes(1)
    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.max_single_position_pct).toBeNull()
    expect(arg.min_cash_reserve_pct).toBeNull()
  })

  it('填 30% → payload 小数 0.3；填 0 → 归一 null', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('PS_LIMIT')
    await selectPool(w, 1)
    await w.find('input[data-field="max_single_position_pct"]').setValue('30')
    await w.find('input[data-field="min_cash_reserve_pct"]').setValue('0')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.max_single_position_pct).toBeCloseTo(0.3)
    expect(arg.min_cash_reserve_pct).toBeNull()
  })

  it('非法值（101 / -1）→ 行内提示，不弹 alert 且不发请求', async () => {
    ;(createPortfolio as any).mockClear()
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('PS_BAD')
    await selectPool(w, 1)
    await w.find('input[data-field="max_single_position_pct"]').setValue('101')
    await w.find('input[data-field="min_cash_reserve_pct"]').setValue('-1')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const errs = w.findAll('[data-test="portfolio-field-error"]')
    expect(errs.length).toBe(2)
    expect(errs[0].text()).toContain('单票上限')
    expect(errs[1].text()).toContain('现金下限')
    expect(alertMock).not.toHaveBeenCalled()
    expect(createPortfolio).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('编辑回填：0.25 / 0.1 → 显示 25 / 10，提交仍为小数', async () => {
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0], max_single_position_pct: 0.25, min_cash_reserve_pct: 0.1,
    })
    const w = mount(Portfolios)
    await flushPromises()

    const editBtn = w.findAll('button').find(b => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    expect(Number((w.find('input[data-field="max_single_position_pct"]').element as HTMLInputElement).value)).toBe(25)
    expect(Number((w.find('input[data-field="min_cash_reserve_pct"]').element as HTMLInputElement).value)).toBe(10)

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.max_single_position_pct).toBeCloseTo(0.25)
    expect(arg.min_cash_reserve_pct).toBeCloseTo(0.1)
  })
})

describe('Portfolios.vue — 目标仓位上限（target_utilization）', () => {
  it('填 80 → 提交小数 0.8', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    const input = w.find('input[data-field="target_utilization"]')
    expect(input.exists()).toBe(true)
    expect((input.element as HTMLInputElement).value).toBe('')

    await w.find('input[data-field="name"]').setValue('TARGET_80')
    await selectPool(w, 1)
    await input.setValue('80')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(createPortfolio).toHaveBeenCalledTimes(1)
    expect((createPortfolio as any).mock.calls[0][0].target_utilization).toBeCloseTo(0.8)
  })

  it('留空 → 提交 null 且不报错', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('TARGET_BLANK')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(alertMock).not.toHaveBeenCalled()
    expect(createPortfolio).toHaveBeenCalledTimes(1)
    expect((createPortfolio as any).mock.calls[0][0].target_utilization).toBeNull()
    vi.unstubAllGlobals()
  })

  it('编辑回填 0.9 → 显示 90，提交仍为小数', async () => {
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    ;(getPortfolioDetail as any).mockResolvedValue({ ...mockPortfolios[0], target_utilization: 0.9 })
    const w = mount(Portfolios)
    await flushPromises()

    const editBtn = w.findAll('button').find(b => b.text() === '编辑')!
    await editBtn.trigger('click')
    await flushPromises()

    const input = w.find('input[data-field="target_utilization"]')
    expect(Number((input.element as HTMLInputElement).value)).toBe(90)

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect((updatePortfolio as any).mock.calls[0][1].target_utilization).toBeCloseTo(0.9)
  })

  it('越界（0 / 101）→ 行内提示，不发请求', async () => {
    ;(createPortfolio as any).mockClear()
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('TARGET_BAD')
    await selectPool(w, 1)
    await w.find('input[data-field="target_utilization"]').setValue('101')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(w.findAll('[data-test="portfolio-field-error"]').length).toBe(1)
    expect(createPortfolio).not.toHaveBeenCalled()
  })
})

// 回归：组合数量超过一屏时，最后几行（用户实测序号 11/12）的[编辑]仍能触发编辑动作。
// 现象曾报「条目少时正常，排到 11、12 号后点[编辑]无反应」；此处用 12 个组合 + 每个组合
// 展开 1 条子策略，覆盖「列表远超一屏」+「末尾行」两个条件，分别校验子策略行与组合行。
describe('Portfolios.vue — 长列表（超过一屏）末尾行[编辑]仍可触发', () => {
  function makePortfolios() {
    return Array.from({ length: 12 }, (_, i) => ({
      ...mockPortfolios[0],
      id: i + 1,
      name: `组合${i + 1}`,
      strategies: [{ id: 100 + i, name: `子策略${i + 1}`, role: 'master' }],
    }))
  }
  function makeStrategies(pid: number) {
    return [{
      ...mockStrategies[0],
      id: 99 + pid,
      name: `子策略${pid}`,
    }]
  }
  function setup() {
    const list = makePortfolios()
    ;(getPortfolios as any).mockResolvedValue(list)
    ;(getStrategies as any).mockImplementation((pid: number) => Promise.resolve(makeStrategies(pid)))
    ;(getPortfolioDetail as any).mockImplementation(
      (id: number) => Promise.resolve(list.find(p => p.id === id)),
    )
    return list
  }

  it('12 个组合全部展开后，最后一条子策略的[编辑]打开「编辑子策略」', async () => {
    setup()
    const w = mount(Portfolios)
    await flushPromises()

    const toggles = w.findAll('button.toggle-expand')
    expect(toggles.length).toBe(12)
    for (const t of toggles) await t.trigger('click')
    await flushPromises()

    const subRows = w.findAll('.strategy-sub-row')
    expect(subRows.length).toBe(12)

    const lastSubRow = subRows[subRows.length - 1]
    expect(lastSubRow.text()).toContain('子策略12')
    const lastEdit = lastSubRow.findAll('button').find(b => b.text() === '编辑')!
    expect(lastEdit.exists()).toBe(true)
    await lastEdit.trigger('click')
    await flushPromises()

    expect(w.text()).toContain('编辑子策略')
    expect((w.find('input[data-field="name"]').element as HTMLInputElement).value).toBe('子策略12')
  })

  it('12 个组合时，最后一个组合行（#12）的[编辑]打开「编辑组合」', async () => {
    setup()
    const w = mount(Portfolios)
    await flushPromises()

    const mainRows = w.findAll('tbody tr').filter(
      r => !r.classes('strategy-sub-row') && !r.classes('strategy-add-row'),
    )
    expect(mainRows.length).toBe(12)

    const lastRow = mainRows[mainRows.length - 1]
    expect(lastRow.text()).toContain('#12')
    const lastEdit = lastRow.findAll('button').find(b => b.text() === '编辑')!
    await lastEdit.trigger('click')
    await flushPromises()

    expect(getPortfolioDetail).toHaveBeenCalledWith(12)
    expect(w.text()).toContain('编辑组合')
    expect((w.find('input[data-field="name"]').element as HTMLInputElement).value).toBe('组合12')
  })
})

describe('Portfolios.vue — 每日参与率：存量 v2 旧参数提示', () => {
  // 存量行（v2 口径）：bar_share=0.1、max_days=3；新默认 0.004 与 2
  const legacyDetail = {
    ...mockPortfolios[0],
    daily_participation_enabled: true,
    participation_bar_share: 0.1,
    participation_max_days: 3,
  }

  it('开关为开且仍是旧值组合（10% / 3 天）→ 显示提示，说明新旧口径', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue(legacyDetail)
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    const hint = w.find('[data-test="participation-legacy-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('旧参数')
    expect(hint.text()).toContain('bar_share 10%')
    expect(hint.text()).toContain('顺延 3 天')
    expect(hint.text()).toContain('0.4%')
    expect(hint.text()).toContain('2 天')
    expect(hint.find('[data-action="use-participation-defaults"]').exists()).toBe(true)
  })

  it('点「改用新默认」→ 表单改成 0.4% / 2 天，提示消失，提交为 0.004 / 2', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue(legacyDetail)
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    await w.find('[data-action="use-participation-defaults"]').trigger('click')
    await flushPromises()

    expect(Number((w.find('input[data-field="participation_bar_share"]')
      .element as HTMLInputElement).value)).toBeCloseTo(0.4, 6)
    expect(Number((w.find('input[data-field="participation_max_days"]')
      .element as HTMLInputElement).value)).toBe(2)
    expect(w.find('[data-test="participation-legacy-hint"]').exists()).toBe(false)

    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.participation_bar_share).toBeCloseTo(0.004, 6)
    expect(arg.participation_max_days).toBe(2)
  })

  it('不改旧值也能正常保存（不阻断）：提交原样回写 0.1 / 3', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue(legacyDetail)
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    expect(w.find('[data-test="participation-legacy-hint"]').exists()).toBe(true)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    expect(updatePortfolio).toHaveBeenCalledTimes(1)
    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.daily_participation_enabled).toBe(true)
    expect(arg.participation_bar_share).toBeCloseTo(0.1, 6)
    expect(arg.participation_max_days).toBe(3)
  })

  it('新默认值（0.4% / 2 天）不提示；开关关闭也不提示', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      daily_participation_enabled: true,
      participation_bar_share: 0.004,
      participation_max_days: 2,
    })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()
    expect(w.find('[data-test="participation-legacy-hint"]').exists()).toBe(false)
    w.unmount()

    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      daily_participation_enabled: false,
      participation_bar_share: 0.1,
      participation_max_days: 3,
    })
    const w2 = mount(Portfolios)
    await flushPromises()
    await w2.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()
    expect(w2.find('[data-test="participation-legacy-hint"]').exists()).toBe(false)
  })
})

describe('Portfolios.vue — 外部信号绑定区（XB）', () => {
  async function openFirstSubEdit(w: any) {
    await w.findAll('button.toggle-expand')[0].trigger('click')
    await flushPromises()
    const row = w.findAll('.strategy-sub-row')[0]
    const btn = row.findAll('button').find((b: any) => b.text().includes('编辑'))!
    await btn.trigger('click')
    await flushPromises()
  }

  it('子策略公式=来源外部文件 → 绑定区显示绑定周期/风控评估周期，可套用 1m 模板', async () => {
    ;(getFormulas as any).mockResolvedValue([
      { id: 1, name: 'OPEN_FORMULA', engine: 'tq' },
      { id: 3, name: '短线突击', engine: 'external' },
    ])
    ;(getStrategies as any).mockResolvedValue([{
      id: 10, name: '短线突击@动量1号', role: 'independent', formula_id: 3,
      period: '1m', capital_ratio: 0.6, max_positions: 1,
      master_strategy_id: null, stop_loss_ratio: 0.05,
      take_profit_ratio: 0.15, trailing_stop_ratio: 0.03,
      add_position_threshold: 0.05, max_add_count: 2,
      add_position_ratio: 0.1, reduce_position_ratio: 0.3,
      single_open_ratio: 0.1, signal_source: 'external_file',
    }])
    const w = mount(Portfolios)
    await flushPromises()
    await openFirstSubEdit(w)

    const panel = w.find('[data-test="external-binding-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('短线突击')
    expect(panel.text()).toContain('来源')
    expect(panel.text()).toContain('绑定周期')
    expect(panel.text()).toContain('风控评估周期')
    expect(panel.text()).toContain('专用子策略')
    expect(panel.text()).toContain('共用一个策略会共用同一套风控')

    await w.find('[data-action="apply-1m-template"]').trigger('click')
    expect(Number((w.find('input[data-field="stop_loss_ratio"]').element as HTMLInputElement).value)).toBe(3)
    expect(Number((w.find('input[data-field="take_profit_ratio"]').element as HTMLInputElement).value)).toBe(6)
    w.unmount()
  })

  it('普通公式不显示绑定区（关闭态与改前一致）', async () => {
    const w = mount(Portfolios)
    await flushPromises()
    await openFirstSubEdit(w)
    expect(w.find('[data-test="external-binding-panel"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('Portfolios.vue — sqrt 容量模型参数（组合级默认，可选）', () => {
  it('新建默认全部留空 → payload 全为 null；填写后按百分比/bps 换算并下发', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 99 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    expect(w.text()).toContain('总冲击 = 组合滑点 + impact_base + k×√参与率')
    for (const key of [
      'capacity_impact_k', 'capacity_daily_ratio_small', 'capacity_daily_ratio_large',
      'capacity_5d_ratio_small', 'capacity_5d_ratio_large', 'capacity_large_turnover',
      'capacity_impact_base', 'capacity_impact_cap', 'capacity_slice_ttl_bars',
      'capacity_volume_caliber',
    ]) {
      expect(w.find(`[data-field="${key}"]`).exists()).toBe(true)
    }

    await w.find('input[data-field="name"]').setValue('SQRT_PORT')
    await selectPool(w, 1)
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const baseArg = (createPortfolio as any).mock.calls[0][0]
    for (const key of [
      'capacity_impact_k', 'capacity_daily_ratio_small', 'capacity_daily_ratio_large',
      'capacity_5d_ratio_small', 'capacity_5d_ratio_large', 'capacity_large_turnover',
      'capacity_impact_base', 'capacity_impact_cap', 'capacity_slice_ttl_bars',
    ]) {
      expect(baseArg[key]).toBeNull()
    }
    expect(baseArg.capacity_volume_caliber).toBeNull()
    w.unmount()
  })

  it('百分比/bps 换算正确，配置指南含 v3 口径', async () => {
    ;(createPortfolio as any).mockResolvedValue({ id: 100 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.find('button.btn-primary').trigger('click')

    await w.find('input[data-field="name"]').setValue('SQRT_PORT_2')
    await selectPool(w, 1)
    await w.find('input[data-field="capacity_impact_k"]').setValue('0.02')
    await w.find('input[data-field="capacity_daily_ratio_small"]').setValue('1.5')
    await w.find('input[data-field="capacity_5d_ratio_small"]').setValue('4')
    await w.find('input[data-field="capacity_impact_base"]').setValue('5')
    await w.find('input[data-field="capacity_impact_cap"]').setValue('3')
    await w.find('input[data-field="capacity_slice_ttl_bars"]').setValue('2')
    await w.find('select[data-field="capacity_volume_caliber"]').setValue('prev5d_avg')
    await w.find('[data-field="guide-toggle"]').trigger('click')
    expect(w.find('[data-test="sqrt-capacity-guide"]').text()).toContain('v3 因果')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()

    const arg = (createPortfolio as any).mock.calls[0][0]
    expect(arg.capacity_impact_k).toBe(0.02)
    expect(arg.capacity_daily_ratio_small).toBeCloseTo(0.015)
    expect(arg.capacity_5d_ratio_small).toBeCloseTo(0.04)
    expect(arg.capacity_impact_base).toBeCloseTo(0.0005)
    expect(arg.capacity_impact_cap).toBeCloseTo(0.03)
    expect(arg.capacity_slice_ttl_bars).toBe(2)
    expect(arg.capacity_volume_caliber).toBe('prev5d_avg')
    w.unmount()
  })

  it('编辑回显：小数→百分比/bps，NULL 保持留空', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      capacity_impact_k: 0.03,
      capacity_daily_ratio_small: 0.01,
      capacity_impact_base: 0.0005,
      capacity_slice_ttl_bars: 4,
      capacity_volume_caliber: 'prev5d_avg',
    })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button.btn-sm').find(b => b.text().includes('编辑'))!.trigger('click')
    await flushPromises()

    expect((w.find('input[data-field="capacity_impact_k"]').element as HTMLInputElement).value).toBe('0.03')
    expect((w.find('input[data-field="capacity_daily_ratio_small"]').element as HTMLInputElement).value).toBe('1')
    expect((w.find('input[data-field="capacity_impact_base"]').element as HTMLInputElement).value).toBe('5')
    expect((w.find('input[data-field="capacity_slice_ttl_bars"]').element as HTMLInputElement).value).toBe('4')
    expect((w.find('input[data-field="capacity_daily_ratio_large"]').element as HTMLInputElement).value).toBe('')
    expect((w.find('select[data-field="capacity_volume_caliber"]').element as HTMLSelectElement).value).toBe('prev5d_avg')
    w.unmount()
  })
})

describe('Portfolios.vue — 组合级缺分钟切片处置（严格档）', () => {
  it('参与率开启时展示组合级默认下拉，选择 reject 后提交落库', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      daily_participation_enabled: true,
      participation_zero_volume_policy: 'reject',
    })
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    const sel = w.find('select[data-field="participation_zero_volume_policy"]')
    expect(sel.exists()).toBe(true)
    expect((sel.element as HTMLSelectElement).value).toBe('reject')

    await sel.setValue('fallback_open')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    const arg = (updatePortfolio as any).mock.calls[0][1]
    expect(arg.participation_zero_volume_policy).toBe('fallback_open')
    w.unmount()
  })

  it('老组合无该列时按默认 fallback_open 展示并回写', async () => {
    ;(getPortfolioDetail as any).mockResolvedValue({
      ...mockPortfolios[0],
      daily_participation_enabled: true,
      participation_zero_volume_policy: null,
    })
    ;(updatePortfolio as any).mockResolvedValue({ id: 1 })
    const w = mount(Portfolios)
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    await flushPromises()

    expect((w.find('select[data-field="participation_zero_volume_policy"]')
      .element as HTMLSelectElement).value).toBe('fallback_open')
    await w.find('.modal-actions button.btn-primary').trigger('click')
    await flushPromises()
    expect((updatePortfolio as any).mock.calls[0][1].participation_zero_volume_policy)
      .toBe('fallback_open')
    w.unmount()
  })
})
