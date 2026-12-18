import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import PoolMultiSelect from '../components/PoolMultiSelect.vue'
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

function mountSelect(modelValue: number[] = []) {
  return mount(PoolMultiSelect, { props: { options, modelValue, field: 'stock_pool_ids' } })
}

describe('PoolMultiSelect.vue — 组合多股票池选择器', () => {
  it('默认展示「可多选」且未铺开选项', () => {
    const w = mountSelect()
    expect(w.find('[data-test="pool-multi-select"]').exists()).toBe(true)
    expect(w.text()).toContain('请选择股票池（可多选）')
    expect(w.find('[data-test="pool-multi-option"]').exists()).toBe(false)
  })

  it('多选时按点击顺序累积，弹层保持打开', async () => {
    const w = mountSelect()
    await w.find('.pool-multi-trigger').trigger('click')
    await w.find('[data-test="pool-multi-option"][data-value="2"]').trigger('click')
    expect(w.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([2])
    // 父组件未更新 modelValue 时组件仍显示 0 个；模拟父组件更新
    await w.setProps({ modelValue: [2] })
    await w.find('[data-test="pool-multi-option"][data-value="3"]').trigger('click')
    expect(w.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([2, 3])
    expect(w.find('[data-test="pool-multi-select"]').attributes('aria-expanded')).toBeUndefined()
    expect(w.find('.pool-multi-trigger').attributes('aria-expanded')).toBe('true')
  })

  it('再次点击已选池取消选择', async () => {
    const w = mountSelect([2, 3])
    await w.find('.pool-multi-trigger').trigger('click')
    await w.find('[data-test="pool-multi-option"][data-value="2"]').trigger('click')
    expect(w.emitted('update:modelValue')?.[0]?.[0]).toEqual([3])
  })

  it('已选池以 chip 展示，清空按钮发空数组', async () => {
    const w = mountSelect([1, 2])
    expect(w.text()).toContain('tq自选')
    expect(w.text()).toContain('沪深300成分股')
    expect(w.text()).toContain('2 个池')
    await w.find('.pool-multi-trigger').trigger('click')
    await w.find('[data-test="pool-multi-clear"]').trigger('click')
    expect(w.emitted('update:modelValue')?.[0]?.[0]).toEqual([])
  })

  it('搜索即时过滤，历史版本池可被搜到', async () => {
    const w = mountSelect()
    await w.find('.pool-multi-trigger').trigger('click')
    await w.find('[data-test="pool-multi-search"]').setValue('SEL_GROWTH')
    const shown = w.findAll('[data-test="pool-multi-option"]')
    expect(shown.map(o => o.attributes('data-value'))).toEqual(['3', '4'])
  })

  it('完成按钮关闭弹层', async () => {
    const w = mountSelect()
    await w.find('.pool-multi-trigger').trigger('click')
    await w.find('[data-test="pool-multi-done"]').trigger('click')
    expect(w.find('[data-test="pool-multi-option"]').exists()).toBe(false)
  })

  describe('下拉内删除股票池', () => {
    beforeEach(() => {
      vi.mocked(deleteStockPool).mockReset()
      vi.stubGlobal('confirm', vi.fn(() => true))
    })
    afterEach(() => { vi.unstubAllGlobals() })

    it('仅通达信池/内部选股池显示删除按钮，指数成分池不可删', async () => {
      const w = mountSelect()
      await w.find('.pool-multi-trigger').trigger('click')
      const vals = w.findAll('[data-test="pool-multi-delete"]').map(d => d.attributes('data-value'))
      expect(vals).toEqual(['1', '3'])
      expect(w.find('[data-test="pool-multi-delete"][data-value="2"]').exists()).toBe(false)
    })

    it('确认后删除：调接口、隐藏该选项、清理已选并通知父组件', async () => {
      vi.mocked(deleteStockPool).mockResolvedValue(undefined as never)
      const w = mountSelect([1, 3])
      await w.find('.pool-multi-trigger').trigger('click')
      await w.find('[data-test="pool-multi-delete"][data-value="3"]').trigger('click')
      await flushPromises()
      expect(deleteStockPool).toHaveBeenCalledWith(3)
      expect(w.emitted('deleted')?.[0]?.[0]).toBe(3)
      expect(w.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([1])
      expect(w.find('[data-test="pool-multi-option"][data-value="3"]').exists()).toBe(false)
    })

    it('被组合引用（409）→ 选项保留并 alert 后端原因', async () => {
      const alertMock = vi.fn()
      vi.stubGlobal('alert', alertMock)
      vi.mocked(deleteStockPool).mockRejectedValue(
        { response: { data: { message: '该股票池被组合策略引用，无法删除' } } })
      const w = mountSelect([1])
      await w.find('.pool-multi-trigger').trigger('click')
      await w.find('[data-test="pool-multi-delete"][data-value="1"]').trigger('click')
      await flushPromises()
      expect(alertMock).toHaveBeenCalledTimes(1)
      expect(String(alertMock.mock.calls[0][0])).toContain('被组合策略引用')
      expect(w.find('[data-test="pool-multi-option"][data-value="1"]').exists()).toBe(true)
      expect(w.emitted('deleted')).toBeUndefined()
    })

    it('取消确认不调删除接口', async () => {
      vi.stubGlobal('confirm', vi.fn(() => false))
      const w = mountSelect()
      await w.find('.pool-multi-trigger').trigger('click')
      await w.find('[data-test="pool-multi-delete"][data-value="1"]').trigger('click')
      expect(deleteStockPool).not.toHaveBeenCalled()
    })
  })
})
