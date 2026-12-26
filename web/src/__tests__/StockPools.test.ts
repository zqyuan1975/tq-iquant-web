import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// Mock API 模块：组件挂载测试不发真实请求
vi.mock('../api', () => ({
  getTdxPools: vi.fn(),
  getTdxPoolStocks: vi.fn(),
  syncStockPool: vi.fn(),
  getStockPools: vi.fn(),
  deleteStockPool: vi.fn(),
  pushSelectionPoolsToTdx: vi.fn(),
  getIndexPools: vi.fn(),
  getIndexPoolStocks: vi.fn(),
  syncIndexPools: vi.fn(),
  getPoolChanges: vi.fn(),
  getPoolAlerts: vi.fn(),
  resolvePoolAlert: vi.fn(),
  runPoolDetect: vi.fn(),
}))

import StockPools from '../views/StockPools.vue'
import {
  getTdxPools, getTdxPoolStocks, syncStockPool, getStockPools, deleteStockPool,
  getIndexPools, getIndexPoolStocks, syncIndexPools, getPoolChanges,
  getPoolAlerts, resolvePoolAlert, runPoolDetect,
} from '../api'

// 通达信板块 + 本地残留合并的 mock 数据
const mockTdxPools = [
  { code: 'TQCS', name: 'tq自选', synced: true, exists_in_tdx: true, stock_count: 50, pool_id: 1, member_version: 3, last_change_at: '2026-12-10T10:00:00' },
  { code: 'DEGP', name: '第二股票', synced: false, exists_in_tdx: true, stock_count: 0 },
  { code: 'OLDBLK', name: '旧板块', synced: true, exists_in_tdx: false, stock_count: 12 },
]

// 本地已同步池（供删除取 id）：TQCS id=1，OLDBLK id=3（DEGP 未同步，无本地记录）
const mockLocalPools = [
  { id: 1, code: 'TQCS', name: 'tq自选', synced_at: '2026-07-31', stock_count: 50 },
  { id: 3, code: 'OLDBLK', name: '旧板块', synced_at: '2026-07-30', stock_count: 12 },
]

const mockStocks = [
  { stock_code: '600000.SH', stock_name: '浦发银行' },
  { stock_code: '000001.SZ', stock_name: '平安银行' },
]

beforeEach(() => {
  vi.clearAllMocks()
  ;(getTdxPools as any).mockResolvedValue(mockTdxPools)
  ;(getTdxPoolStocks as any).mockResolvedValue(mockStocks)
  ;(syncStockPool as any).mockResolvedValue({ id: 99, code: 'TQCS', name: 'tq自选' })
  ;(getStockPools as any).mockResolvedValue(mockLocalPools)
  ;(deleteStockPool as any).mockResolvedValue(null)
  ;(getIndexPools as any).mockResolvedValue([])  // 默认无指数池，保持既有测试行数不变
  ;(getIndexPoolStocks as any).mockResolvedValue(mockStocks)
  ;(syncIndexPools as any).mockResolvedValue([])
  ;(getPoolChanges as any).mockResolvedValue([])
  ;(getPoolAlerts as any).mockResolvedValue([])  // 默认无待确认告警
  ;(resolvePoolAlert as any).mockResolvedValue({ id: 1, status: 'resolved' })
  ;(runPoolDetect as any).mockResolvedValue({ probed: 0, alerts: 0 })
})

const mockIndexPools = [
  { id: 101, code: '000300', name: '沪深300成分股', index_code: '000300',
    stock_count: 300, synced_at: '2026-12-10T11:20:00', dynamic_membership: true, block_name: '沪深300', category: 'broad' },
  { id: 102, code: '000016', name: '上证50成分股', index_code: '000016',
    stock_count: 0, synced_at: null, dynamic_membership: true, block_name: '上证50', category: 'broad' },
]

const mockGuozhengPools = [
  { id: 201, code: '399370', name: '国证成长成分股', index_code: '399370',
    stock_count: 100, synced_at: '2026-12-10T11:20:00', dynamic_membership: true, block_name: '国证成长', category: 'guozheng' },
  { id: 202, code: '399371', name: '国证价值成分股', index_code: '399371',
    stock_count: 0, synced_at: null, dynamic_membership: true, block_name: '国证价值', category: 'guozheng' },
]

describe('StockPools.vue', () => {
  it('挂载后渲染通达信板块列表，显名称/code/同步状态/股票数', async () => {
    const w = mount(StockPools)
    await flushPromises()

    const rows = w.findAll('tbody tr')
    expect(rows.length).toBe(3)
    expect(w.text()).toContain('tq自选')
    expect(w.text()).toContain('TQCS')
    expect(w.text()).toContain('第二股票')
    expect(w.text()).toContain('旧板块')
    expect(w.text()).toContain('已同步')
    expect(w.text()).toContain('未同步')
    expect(w.text()).toContain('50')
  })

  it('已同步且通达信存在的行：显[查看][同步][删除]；未同步行：显[查看][同步]；残留行：显[删除]', async () => {
    const w = mount(StockPools)
    await flushPromises()

    const rows = w.findAll('tbody tr')
    // 已同步+存在：3 个操作按钮
    const syncedRowBtns = rows[0].findAll('button')
    expect(syncedRowBtns.some(b => b.text().includes('查看'))).toBe(true)
    expect(syncedRowBtns.some(b => b.text().includes('同步'))).toBe(true)
    expect(syncedRowBtns.some(b => b.text().includes('删除'))).toBe(true)
    // 未同步：查看+同步，无删除
    const unsyncedRowBtns = rows[1].findAll('button')
    expect(unsyncedRowBtns.some(b => b.text().includes('查看'))).toBe(true)
    expect(unsyncedRowBtns.some(b => b.text().includes('同步'))).toBe(true)
    expect(unsyncedRowBtns.some(b => b.text().includes('删除'))).toBe(false)
    // 残留（通达信已删）：仅删除
    const orphanRowBtns = rows[2].findAll('button')
    expect(orphanRowBtns.some(b => b.text().includes('删除'))).toBe(true)
    expect(orphanRowBtns.some(b => b.text().includes('查看'))).toBe(false)
    expect(orphanRowBtns.some(b => b.text().includes('同步'))).toBe(false)
  })

  it('点某行[查看] → 调 getTdxPoolStocks(code) 并弹成分股清单', async () => {
    const w = mount(StockPools)
    await flushPromises()

    const viewBtn = w.findAll('button').find(b => b.text().includes('查看'))!
    await viewBtn.trigger('click')
    await flushPromises()

    expect(getTdxPoolStocks).toHaveBeenCalledTimes(1)
    expect((getTdxPoolStocks as any).mock.calls[0][0]).toBe('TQCS')  // 第一行 code
    // 成分股在 Modal 中显示
    expect(w.text()).toContain('600000.SH')
    expect(w.text()).toContain('浦发银行')
  })

  it('点未同步行[同步] → 调 syncStockPool({code})', async () => {
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()

    // 未同步行（第二股票 DEGP）的同步按钮
    const rows = w.findAll('tbody tr')
    const syncBtn = rows[1].findAll('button').find(b => b.text().includes('同步'))!
    await syncBtn.trigger('click')
    await flushPromises()

    expect(syncStockPool).toHaveBeenCalledTimes(1)
    expect((syncStockPool as any).mock.calls[0][0]).toEqual({ code: 'DEGP' })
    vi.unstubAllGlobals()
  })

  it('点已同步行[同步] → 重同步，调 syncStockPool({code})', async () => {
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()

    const rows = w.findAll('tbody tr')
    const syncBtn = rows[0].findAll('button').find(b => b.text().includes('同步'))!
    await syncBtn.trigger('click')
    await flushPromises()

    expect(syncStockPool).toHaveBeenCalledTimes(1)
    expect((syncStockPool as any).mock.calls[0][0]).toEqual({ code: 'TQCS' })
    vi.unstubAllGlobals()
  })

  it('点残留行[删除] → 调 deleteStockPool(id)，调本地列表取 id', async () => {
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()

    // 残留行（旧板块 OLDBLK）的删除按钮
    const rows = w.findAll('tbody tr')
    const delBtn = rows[2].findAll('button').find(b => b.text().includes('删除'))!
    await delBtn.trigger('click')
    await flushPromises()

    expect(deleteStockPool).toHaveBeenCalledTimes(1)
    // id 来自 getStockPools 本地列表（mock 未设 getStockPools，组件应能处理）
    vi.unstubAllGlobals()
  })

  it('load 失败（通达信连接失败）→ 显示错误条，列表清空', async () => {
    ;(getTdxPools as any).mockRejectedValue({ response: { data: { message: '通达信未启动' } } })
    const w = mount(StockPools)
    await flushPromises()

    expect(w.text()).toContain('加载失败')
    expect(w.text()).toContain('通达信未启动')
    expect(w.findAll('tbody tr').length).toBe(0)
    w.unmount()
  })

  it('闸门暂停（收盘保护窗口）→ 中性提示带恢复时点，不显示加载失败', async () => {
    ;(getTdxPools as any).mockRejectedValue({
      response: {
        data: {
          code: 409,
          message: '实盘收盘保护窗口（14:55–15:10）内暂停实盘辅助 TQ 任务；15:10 后恢复',
          data: {
            reason: 'protected_window',
            next_available_at: '2026-11-24T15:10:00+08:00',
          },
        },
      },
    })
    const w = mount(StockPools)
    await flushPromises()

    expect(w.text()).toContain('保护窗口内已暂停')
    expect(w.text()).toContain('15:10')
    expect(w.text()).toContain('后自动恢复')
    expect(w.text()).not.toContain('加载失败')
    expect(w.find('.tq-gate-notice').exists()).toBe(true)
    w.unmount()
  })

  it('平台内部池默认折叠：每风格只列最近一期，分组头带最新一期与历史期数；点开显示、再点收起', async () => {
    ; (getTdxPools as any).mockResolvedValue([
      ...mockTdxPools,
      // 后端已按风格收敛：只返回序列池一行，并带最近一期日期与版本总期数
      { code: 'SEL_INDUSTRY_AGRICULTURE', name: '行业_农业选股', synced: false,
        exists_in_tdx: false, stock_count: 68, origin: 'internal',
        latest_version_date: '20261210', version_count: 21 },
      { code: 'SEL_GROWTH', name: '成长选股序列', synced: false,
        exists_in_tdx: false, stock_count: 100, origin: 'internal',
        latest_version_date: '20261210', version_count: 21 },
    ])
    const w = mount(StockPools)
    await flushPromises()

    // 默认折叠：只有通达信 3 行 + 1 个分组头，内部池行不渲染
    expect(w.findAll('tbody tr').length).toBe(4)
    const toggle = w.find('[data-test="internal-pool-toggle"] button')
    expect(toggle.exists()).toBe(true)
    const headerText = toggle.text()
    expect(headerText).toContain('展开平台内部池（2 个风格')
    expect(headerText).toContain('最新一期 2026-12-10')
    expect(headerText).toContain('历史 40 期仅供回测按日取用')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(w.text()).not.toContain('SEL_INDUSTRY_AGRICULTURE')

    // 展开：内部池行出现（每风格一行），带「最新一期」标记，按钮变「收起」
    await toggle.trigger('click')
    expect(w.findAll('tbody tr').length).toBe(6)
    expect(w.text()).toContain('SEL_INDUSTRY_AGRICULTURE')
    expect(w.text()).toContain('平台内部池')
    expect(w.text()).toContain('最新一期 2026-12-10')
    expect(w.find('[data-test="internal-pool-toggle"] button').text()).toContain('收起平台内部池（2 个风格')

    // 收起：恢复 4 行
    await w.find('[data-test="internal-pool-toggle"] button').trigger('click')
    expect(w.findAll('tbody tr').length).toBe(4)
    expect(w.text()).not.toContain('SEL_INDUSTRY_AGRICULTURE')
  })

  it('平台内部池尚无版本池时只标「平台内部池」，不误标「通达信已删除」', async () => {
    ; (getTdxPools as any).mockResolvedValue([
      ...mockTdxPools,
      { code: 'SEL_EMPTY', name: '空风格选股序列', synced: true, exists_in_tdx: false,
        stock_count: 0, origin: 'internal', latest_version_date: null, version_count: 0 },
    ])
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="internal-pool-toggle"] button').trigger('click')

    const row = w.findAll('tbody tr').find(r => r.text().includes('SEL_EMPTY'))!
    expect(row.text()).toContain('平台内部池')
    expect(row.text()).not.toContain('通达信已删除')
    expect(w.find('[data-test="internal-pool-toggle"] button').text()).toContain('平台内部池（1 个风格）')
  })

  it('无内部池时不渲染分组头（向后兼容：仅通达信 3 行）', async () => {
    const w = mount(StockPools)
    await flushPromises()
    expect(w.find('[data-test="internal-pool-toggle"]').exists()).toBe(false)
    expect(w.findAll('tbody tr').length).toBe(3)
  })

  it('删除失败 → alert 提示，不崩', async () => {
    ;(deleteStockPool as any).mockRejectedValue({ response: { data: { message: '被引用，无法删除' } } })
    const alertMock = vi.fn()
    vi.stubGlobal('confirm', () => true)
    vi.stubGlobal('alert', alertMock)
    const w = mount(StockPools)
    await flushPromises()

    const rows = w.findAll('tbody tr')
    const delBtn = rows[2].findAll('button').find(b => b.text().includes('删除'))!
    await delBtn.trigger('click')
    await flushPromises()

    expect(alertMock).toHaveBeenCalled()
    expect(alertMock.mock.calls[0][0]).toContain('被引用，无法删除')
    vi.unstubAllGlobals()
  })
})

describe('StockPools.vue — 指数成分股池折叠分组', () => {
  it('默认折叠：只显示分组头与数量，指数池行不渲染', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    const w = mount(StockPools)
    await flushPromises()
    const header = w.find('[data-test="index-pool-toggle"]')
    expect(header.exists()).toBe(true)
    expect(header.text()).toContain('指数成分股池（2 个）')
    expect(header.text()).toContain('展开')
    expect(w.text()).not.toContain('沪深300成分股')
  })

  it('点分组头展开 → 显示指数池名称/代码/成分数/同步状态，再点收起', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('沪深300成分股')
    expect(w.text()).toContain('000300')
    expect(w.text()).toContain('300 只')
    expect(w.text()).toContain('上证50成分股')
    expect(w.text()).toContain('未同步')
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('沪深300成分股')
  })

  it('点指数池[查看] → 调 getIndexPoolStocks 并弹已落库成分清单', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    const idxRow = w.findAll('tbody tr').find(r => r.text().includes('沪深300成分股'))!
    await idxRow.findAll('button').find(b => b.text() === '查看')!.trigger('click')
    await flushPromises()
    expect(getIndexPoolStocks).toHaveBeenCalledWith(101)
    expect(w.text()).toContain('600000.SH')
  })

  it('点指数池[同步] → 确认后调 syncIndexPools({codes:[index_code]})', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    ;(syncIndexPools as any).mockResolvedValue([
      { ...mockIndexPools[1], stock_count: 50 },
    ])
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    const idxRow = w.findAll('tbody tr').find(r => r.text().includes('上证50成分股'))!
    await idxRow.findAll('button').find(b => b.text() === '同步')!.trigger('click')
    await flushPromises()
    expect(syncIndexPools).toHaveBeenCalledWith({ codes: ['000016'] })
    expect(w.text()).toContain('已同步 上证50成分股：50 只成分股')
    vi.unstubAllGlobals()
  })

  it('取消确认 → 不触发同步', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    vi.stubGlobal('confirm', () => false)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    const idxRow = w.findAll('tbody tr').find(r => r.text().includes('上证50成分股'))!
    await idxRow.findAll('button').find(b => b.text() === '同步')!.trigger('click')
    await flushPromises()
    expect(syncIndexPools).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it('填生效日后单池同步 → 传 effective_day（成员区间按生效日写）', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    ;(syncIndexPools as any).mockResolvedValue([
      { ...mockIndexPools[1], stock_count: 50, effective_day: '2026-06-16' },
    ])
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] input[type="date"]').setValue('2026-06-16')
    const idxRow = w.findAll('tbody tr').find(r => r.text().includes('上证50成分股'))!
    await idxRow.findAll('button').find(b => b.text() === '同步')!.trigger('click')
    await flushPromises()

    expect(syncIndexPools).toHaveBeenCalledWith({
      codes: ['000016'], effective_day: '2026-06-16',
    })
    expect(w.text()).toContain('生效日 2026-06-16')
    vi.unstubAllGlobals()
  })

  it('点[同步全部指数池] → 不传 codes，一次按生效日同步全部', async () => {
    ;(getIndexPools as any).mockResolvedValue(mockIndexPools)
    ;(syncIndexPools as any).mockResolvedValue([
      { ...mockIndexPools[0], effective_day: '2026-06-16' },
      { ...mockIndexPools[1], effective_day: '2026-06-16' },
    ])
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] button').trigger('click')
    await flushPromises()
    await w.find('[data-test="index-pool-toggle"] input[type="date"]').setValue('2026-06-16')
    await w.find('[data-test="index-sync-all"]').trigger('click')
    await flushPromises()

    expect(syncIndexPools).toHaveBeenCalledWith({ effective_day: '2026-06-16' })
    expect(syncIndexPools).toHaveBeenCalledTimes(1)
    expect(w.text()).toContain('已同步 2 个指数池')
    vi.unstubAllGlobals()
  })
})

describe('StockPools.vue — 国证系列组合折叠分组', () => {
  it('默认折叠：国证分组头单独显示，国证池行不渲染，且与宽基分组头并列', async () => {
    ;(getIndexPools as any).mockResolvedValue([...mockIndexPools, ...mockGuozhengPools])
    const w = mount(StockPools)
    await flushPromises()
    const broadHeader = w.find('[data-test="index-pool-toggle"]')
    const gzHeader = w.find('[data-test="guozheng-pool-toggle"]')
    expect(broadHeader.exists()).toBe(true)
    expect(broadHeader.text()).toContain('指数成分股池（2 个）')
    expect(gzHeader.exists()).toBe(true)
    expect(gzHeader.text()).toContain('国证系列组合（2 个）')
    expect(gzHeader.text()).toContain('展开')
    expect(w.text()).not.toContain('国证成长成分股')
  })

  it('点国证分组头展开 → 显示国证池名称/代码/成分数，宽基池仍不显示；再点收起', async () => {
    ;(getIndexPools as any).mockResolvedValue([...mockIndexPools, ...mockGuozhengPools])
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="guozheng-pool-toggle"] button').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('国证成长成分股')
    expect(w.text()).toContain('399370')
    expect(w.text()).toContain('100 只')
    expect(w.text()).toContain('国证价值成分股')
    expect(w.text()).not.toContain('沪深300成分股')
    await w.find('[data-test="guozheng-pool-toggle"] button').trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('国证成长成分股')
  })

  it('点国证池[查看] → 调 getIndexPoolStocks 并弹已落库成分清单', async () => {
    ;(getIndexPools as any).mockResolvedValue([...mockIndexPools, ...mockGuozhengPools])
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="guozheng-pool-toggle"] button').trigger('click')
    await flushPromises()
    const gzRow = w.findAll('tbody tr').find(r => r.text().includes('国证成长成分股'))!
    await gzRow.findAll('button').find(b => b.text() === '查看')!.trigger('click')
    await flushPromises()
    expect(getIndexPoolStocks).toHaveBeenCalledWith(201)
    expect(w.text()).toContain('600000.SH')
  })

  it('点国证池[同步] → 确认后调 syncIndexPools({codes:[399370]})', async () => {
    ;(getIndexPools as any).mockResolvedValue([...mockIndexPools, ...mockGuozhengPools])
    ;(syncIndexPools as any).mockResolvedValue([
      { ...mockGuozhengPools[0], stock_count: 120 },
    ])
    vi.stubGlobal('confirm', () => true)
    const w = mount(StockPools)
    await flushPromises()
    await w.find('[data-test="guozheng-pool-toggle"] button').trigger('click')
    await flushPromises()
    const gzRow = w.findAll('tbody tr').find(r => r.text().includes('国证成长成分股'))!
    await gzRow.findAll('button').find(b => b.text() === '同步')!.trigger('click')
    await flushPromises()
    expect(syncIndexPools).toHaveBeenCalledWith({ codes: ['399370'] })
    expect(w.text()).toContain('已同步 国证成长成分股：120 只成分股')
  })
})

describe('StockPools.vue — 成分变更历史', () => {
  it('已同步池行显示版本徽标与[变更]按钮，点开弹历史（新增红/剔除绿）', async () => {
    ;(getPoolChanges as any).mockResolvedValue([
      { id: 1, version: 3, digest: 'abc', added: ['600000.SH'], removed: ['000001.SZ'],
        count_before: 50, count_after: 50, source: 'sync', changed_at: '2026-12-10T10:00:00' },
    ])
    const w = mount(StockPools)
    await flushPromises()
    expect(w.text()).toContain('v3')
    const tqRow = w.findAll('tbody tr').find(r => r.text().includes('tq自选'))!
    const changeBtn = tqRow.findAll('button').find(b => b.text() === '变更')!
    await changeBtn.trigger('click')
    await flushPromises()
    expect(getPoolChanges).toHaveBeenCalledWith(1)
    expect(w.text()).toContain('成分变更历史')
    expect(w.text()).toContain('600000.SH')
    expect(w.text()).toContain('000001.SZ')
  })

  it('未同步池（无 pool_id）无[变更]按钮', async () => {
    const w = mount(StockPools)
    await flushPromises()
    const degpRow = w.findAll('tbody tr').find(r => r.text().includes('第二股票'))!
    expect(degpRow.findAll('button').some(b => b.text() === '变更')).toBe(false)
  })
})

describe('StockPools.vue — 待确认成分变更提示（pool_change_detect）', () => {
  it('显示待确认告警条数，展开列出新增/剔除并提供同步落地与忽略', async () => {
    ;(getPoolAlerts as any).mockResolvedValue([
      { id: 5, pool_id: 1, pool_code: 'TQCS', pool_name: 'tq自选', source: 'tdx_detect',
        status: 'pending', digest: 'abc', added: ['600000.SH'], removed: ['000001.SZ'],
        detected_at: '2026-12-10T09:00:00', resolved_at: null },
    ])
    const w = mount(StockPools)
    await flushPromises()
    expect(getPoolAlerts).toHaveBeenCalledWith('pending')
    expect(w.text()).toContain('1 条待确认')
    // 展开
    const expandBtn = w.findAll('button').find(b => b.text() === '展开')!
    await expandBtn.trigger('click')
    expect(w.text()).toContain('tq自选')
    expect(w.text()).toContain('新增 1')
    expect(w.text()).toContain('剔除 1')
    expect(w.text()).toContain('600000.SH')
    // 忽略消解
    ;(resolvePoolAlert as any).mockResolvedValue({ id: 5, status: 'resolved' })
    const dismissBtn = w.findAll('button').find(b => b.text() === '忽略')!
    await dismissBtn.trigger('click')
    await flushPromises()
    expect(resolvePoolAlert).toHaveBeenCalledWith(5)
    expect(w.text()).toContain('已忽略')
  })

  it('探测通达信池按钮触发 runDetect(tdx) 并展示结果', async () => {
    ;(runPoolDetect as any).mockResolvedValue({ probed: 2, alerts: 1 })
    const w = mount(StockPools)
    await flushPromises()
    const btn = w.findAll('button').find(b => b.text() === '探测通达信池')!
    await btn.trigger('click')
    await flushPromises()
    expect(runPoolDetect).toHaveBeenCalledWith('tdx')
    expect(w.text()).toContain('新增 1 条待确认提示')
  })

  it('无告警时不显示待确认徽标', async () => {
    const w = mount(StockPools)
    await flushPromises()
    expect(w.text()).not.toContain('条待确认')
  })

  it('同步落地取消或失败时保留告警，只有成功才消解', async () => {
    const pending = { id: 5, pool_id: 1, pool_code: 'TQCS', pool_name: 'tq自选', source: 'tdx_detect',
      status: 'pending', digest: 'abc', added: ['600000.SH'], removed: [], detected_at: '2026-12-10T09:00:00', resolved_at: null }
    ;(getPoolAlerts as any).mockResolvedValue([pending])
    vi.stubGlobal('confirm', () => false)
    const w = mount(StockPools)
    await flushPromises()
    const vm = w.vm as any

    await vm.syncFromAlert(pending)
    expect(syncStockPool).not.toHaveBeenCalled()
    expect(resolvePoolAlert).not.toHaveBeenCalled()

    vi.stubGlobal('confirm', () => true)
    vi.stubGlobal('alert', vi.fn())
    ;(syncStockPool as any).mockRejectedValueOnce(new Error('TQ 断线'))
    await vm.syncFromAlert(pending)
    expect(resolvePoolAlert).not.toHaveBeenCalled()

    ;(syncStockPool as any).mockResolvedValueOnce({ id: 1, code: 'TQCS' })
    await vm.syncFromAlert(pending)
    expect(resolvePoolAlert).toHaveBeenCalledWith(5)
  })
})

describe('StockPools.vue — TQ 单通道同步互斥', () => {
  it('通达信池同步进行中：互斥横幅出现，其它同步/探测按钮均禁用', async () => {
    vi.stubGlobal('confirm', () => true)
    let release!: () => void
    ;(syncStockPool as any).mockReturnValue(new Promise<void>(r => { release = r }))
    const w = mount(StockPools)
    await flushPromises()
    const rows = w.findAll('tbody tr')
    const tdxRow = rows.find(r => r.text().includes('第二股票'))!
    const syncBtn = tdxRow.findAll('button').find(b => b.text().includes('同步'))!
    await syncBtn.trigger('click')  // 发起同步，Promise 挂起
    await flushPromises()
    // 互斥横幅
    expect(w.text()).toContain('同步/探测任务进行中')
    // 该行按钮变「同步中…」，且 disabled
    const busyBtn = w.findAll('tbody tr').find(r => r.text().includes('第二股票'))!
      .findAll('button').find(b => b.text().includes('同步中'))!
    expect(busyBtn.attributes('disabled')).toBeDefined()
    // 探测按钮也禁用
    const detectBtn = w.findAll('button').find(b => b.text() === '探测通达信池')!
    expect(detectBtn.attributes('disabled')).toBeDefined()
    // 释放同步完成
    release()
    await flushPromises()
    expect(w.text()).not.toContain('同步/探测任务进行中')
  })

  it('已有同步进行时再点其它池同步会被函数守卫拦截（不发第二次请求）', async () => {
    vi.stubGlobal('confirm', () => true)
    const alertMock = vi.fn()
    vi.stubGlobal('alert', alertMock)
    let release!: () => void
    ;(syncStockPool as any).mockReturnValue(new Promise<void>(r => { release = r }))
    const w = mount(StockPools)
    await flushPromises()
    const rows = w.findAll('tbody tr')
    const first = rows.find(r => r.text().includes('第二股票'))!
      .findAll('button').find(b => b.text().includes('同步'))!
    await first.trigger('click')
    await flushPromises()
    expect(syncStockPool).toHaveBeenCalledTimes(1)
    // 强行再次调用组件内 syncPool（按钮 disabled 时 Vue 不触发，这里测函数守卫兜底）
    const vm = w.vm as any
    await vm.syncPool({ code: 'TQCS', name: 'tq自选' })
    expect(syncStockPool).toHaveBeenCalledTimes(1)
    expect(alertMock).toHaveBeenCalled()
    release()
    await flushPromises()
  })
})

describe('备选股池 — 口径说明折叠条', () => {
  it('默认收起不占版面，点击展开后显示完整口径并保存状态', async () => {
    localStorage.removeItem('stockpools.guideOpen')
    const w = mount(StockPools)
    await flushPromises()
    const toggle = w.find('[data-test="pool-guide-toggle"]')
    expect(toggle.text()).toBe('展开说明')
    const body = w.find('[data-test="pool-guide-body"]')
    expect(body.attributes('style') || '').toContain('display: none')
    await toggle.trigger('click')
    expect(toggle.text()).toBe('收起说明')
    expect(body.attributes('style') || '').not.toContain('display: none')
    expect(body.text()).toContain('SEL_ 前缀')
    expect(body.text()).toContain('权重快照指数池')
    expect(localStorage.getItem('stockpools.guideOpen')).toBe('1')
    await toggle.trigger('click')
    expect(body.attributes('style') || '').toContain('display: none')
    w.unmount()
  })
})
