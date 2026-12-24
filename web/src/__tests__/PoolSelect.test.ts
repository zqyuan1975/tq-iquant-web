import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import PoolSelect from '../components/PoolSelect.vue'
import type { PoolSelectOption } from '../api'

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>()
  return { ...actual, deleteStockPool: vi.fn() }
})
import { deleteStockPool } from '../api'

const options: PoolSelectOption[] = [
  { value: 1, label: 'tq自选', code: 'TQCS', stockCount: 12, origin: 'tdx' },
  { value: 2, label: '沪深300成分股', code: '000300', stockCount: 300, origin: 'index', memberVersion: 1 },
  { value: 3, label: '成长选股序列', code: 'SEL_GROWTH', stockCount: 35, origin: 'internal' },
  { value: 4, label: '成长选股 2026-11-13', code: 'SEL_GROWTH_20261113', stockCount: 30, origin: 'internal' },
]

function mountSelect(opts = options, modelValue: number | null = null) {
  return mount(PoolSelect, { props: { options: opts, modelValue, field: 'stock_pool_id' } })
}

describe('PoolSelect.vue — 可搜索分组股票池选择器', () => {
  beforeEach(() => localStorage.clear())

  it('收起时只显示当前选中项，不铺开全部池', () => {
    const w = mountSelect()
    expect(w.find('[data-test="pool-select"]').exists()).toBe(true)
    expect(w.text()).toContain('请选择股票池')
    expect(w.findAll('[data-test="pool-option"]').length).toBe(0)
  })

  it('点开后按来源分组：指数 / 通达信 / 选股序列；历史版本默认折叠', async () => {
    const w = mountSelect()
    await w.find('.pool-select-trigger').trigger('click')
    const text = w.text()
    expect(text).toContain('指数成分池')
    expect(text).toContain('通达信用户板块')
    expect(text).toContain('条件选股 · 序列池')
    expect(text).toContain('条件选股 · 历史版本')
    expect(w.find('[data-test="pool-option"][data-value="3"]').exists()).toBe(true)
    expect(w.find('[data-test="pool-option"][data-value="4"]').exists()).toBe(false)
    expect(w.text()).toContain('300 只')
    expect(w.text()).toContain('v1')
  })

  it('点展开后显示历史版本；收起后隐藏', async () => {
    const w = mountSelect()
    await w.find('.pool-select-trigger').trigger('click')
    const toggle = w.find('[data-test="pool-history-toggle"]')
    await toggle.trigger('click')
    expect(w.find('[data-test="pool-option"][data-value="4"]').exists()).toBe(true)
    await toggle.trigger('click')
    expect(w.find('[data-test="pool-option"][data-value="4"]').exists()).toBe(false)
  })

  it('搜索名称或代码即时过滤，并自动展开历史版本', async () => {
    const w = mountSelect()
    await w.find('.pool-select-trigger').trigger('click')
    await w.find('[data-test="pool-search"]').setValue('SEL_GROWTH')
    const shown = w.findAll('[data-test="pool-option"]')
    expect(shown.length).toBe(2)
    expect(shown.map(o => o.attributes('data-value'))).toEqual(['3', '4'])
    expect(w.text()).not.toContain('通达信用户板块')
  })

  it('选中后回传值并写入最近使用，再次打开置顶', async () => {
    const w = mountSelect()
    await w.find('.pool-select-trigger').trigger('click')
    await w.find('[data-test="pool-option"][data-value="1"]').trigger('click')
    expect(w.emitted('update:modelValue')?.[0]).toEqual([1])
    expect(localStorage.getItem('iquant.pool-select.recent')).toContain('1')

    const again = mountSelect()
    await again.find('.pool-select-trigger').trigger('click')
    const firstGroup = again.text().indexOf('最近使用')
    const indexGroup = again.text().indexOf('指数成分池')
    expect(firstGroup).toBeGreaterThan(-1)
    expect(firstGroup).toBeLessThan(indexGroup)
  })

  it('后端未返回 origin 时按代码兜底：6 位数字归指数池', async () => {
    const w = mountSelect([{ value: 1, label: '沪深300成分股', code: '000300' }])
    await w.find('.pool-select-trigger').trigger('click')
    expect(w.text()).toContain('指数成分池')
    expect(w.text()).not.toContain('通达信用户板块')
  })

  it('池类型以后端 pool_kind 为准，不再只看 SEL_ 前缀', async () => {
    // 后端判为 version 但 code 不经前缀正则命中：仍归「历史版本」并默认折叠
    const w = mountSelect([{ value: 5, label: '成长历史期', code: 'GROWTH_V2', poolKind: 'version', origin: 'internal' }])
    await w.find('.pool-select-trigger').trigger('click')
    expect(w.text()).toContain('条件选股 · 历史版本')
    expect(w.find('[data-test="pool-option"][data-value="5"]').exists()).toBe(false)

    // 反过来：SEL_风格_日期 但后端判为 series → 落在序列池，不再折叠
    const w2 = mountSelect([{ value: 6, label: '序列池', code: 'SEL_GROWTH_20261113', poolKind: 'series', origin: 'internal' }])
    await w2.find('.pool-select-trigger').trigger('click')
    expect(w2.text()).toContain('条件选股 · 序列池')
    expect(w2.find('[data-test="pool-option"][data-value="6"]').exists()).toBe(true)
  })

  it('弹层宽度不受窄字段列限制，名称完整展示', async () => {
    const w = mountSelect()
    await w.find('.pool-select-trigger').trigger('click')
    const style = w.find('.pool-select-pop').attributes('style') || ''
    expect(style).toMatch(/\d{3}px/)
    expect(parseInt(style.match(/(\d+)px/)![1], 10)).toBeGreaterThan(300)
    expect(w.text()).toContain('沪深300成分股')
  })

  it('子策略层包含「继承组合级」空值选项', async () => {
    const w = mountSelect([{ value: null, label: '继承组合级' }, ...options])
    await w.find('.pool-select-trigger').trigger('click')
    expect(w.find('[data-test="pool-option"][data-value="null"]').exists()).toBe(true)
    await w.find('[data-test="pool-option"][data-value="null"]').trigger('click')
    expect(w.emitted('update:modelValue')?.[0]).toEqual([null])
  })

  describe('下拉内删除股票池', () => {
    beforeEach(() => {
      localStorage.clear()
      vi.mocked(deleteStockPool).mockReset()
      vi.stubGlobal('confirm', vi.fn(() => true))
    })
    afterEach(() => { vi.unstubAllGlobals() })

    it('仅非指数池显示删除按钮（含「继承组合级」空值选项也不显示）', async () => {
      const w = mountSelect([{ value: null, label: '继承组合级' }, ...options])
      await w.find('.pool-select-trigger').trigger('click')
      const vals = w.findAll('[data-test="pool-select-delete"]').map(d => d.attributes('data-value'))
      expect(vals).toEqual(['1', '3'])
      await w.find('[data-test="pool-history-toggle"]').trigger('click')
      const withHistory = w.findAll('[data-test="pool-select-delete"]').map(d => d.attributes('data-value'))
      expect(withHistory).toEqual(['1', '3', '4'])
    })

    it('确认后删除：调接口、隐藏该选项、清理已选与最近使用并通知父组件', async () => {
      vi.mocked(deleteStockPool).mockResolvedValue(undefined as never)
      localStorage.setItem('iquant.pool-select.recent', JSON.stringify([1]))
      const w = mountSelect(options, 1)
      await w.find('.pool-select-trigger').trigger('click')
      await w.find('[data-test="pool-select-delete"][data-value="1"]').trigger('click')
      await flushPromises()
      expect(deleteStockPool).toHaveBeenCalledWith(1)
      expect(w.emitted('deleted')?.[0]?.[0]).toBe(1)
      expect(w.emitted('update:modelValue')?.at(-1)?.[0]).toBeNull()
      expect(w.find('[data-test="pool-option"][data-value="1"]').exists()).toBe(false)
      expect(localStorage.getItem('iquant.pool-select.recent')).not.toContain('1')
    })

    it('被组合引用（409）→ 选项保留并 alert 后端原因', async () => {
      const alertMock = vi.fn()
      vi.stubGlobal('alert', alertMock)
      vi.mocked(deleteStockPool).mockRejectedValue(
        { response: { data: { message: '该股票池被组合策略引用，无法删除' } } })
      const w = mountSelect()
      await w.find('.pool-select-trigger').trigger('click')
      await w.find('[data-test="pool-select-delete"][data-value="1"]').trigger('click')
      await flushPromises()
      expect(alertMock).toHaveBeenCalledTimes(1)
      expect(String(alertMock.mock.calls[0][0])).toContain('被组合策略引用')
      expect(w.find('[data-test="pool-option"][data-value="1"]').exists()).toBe(true)
      expect(w.emitted('deleted')).toBeUndefined()
    })
  })
})
