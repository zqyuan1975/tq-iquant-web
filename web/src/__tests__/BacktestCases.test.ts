import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import BacktestCases from '../views/BacktestCases.vue'
import caseSource from '../../../docs/回测案例-中证1000容量矩阵.md?raw'

function expectedH2(): string[] {
  return caseSource
    .replace(/^\uFEFF/, '')
    .split(/\r?\n/)
    .filter((line) => /^##\s+\S/.test(line))
    .map((line) => line.replace(/^##\s+/, '').trim())
}

describe('BacktestCases — 回测案例文档', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('从单一 Markdown 源渲染章节、目录锚点与全部实测表格', async () => {
    const wrapper = mount(BacktestCases, {
      attachTo: document.body,
      global: { stubs: { RouterLink: true } },
    })
    await nextTick()
    await nextTick()

    expect(wrapper.find('.guide-md h1').text()).toContain('回测案例：中证1000容量矩阵')
    expect(wrapper.findAll('.guide-md h2')).toHaveLength(expectedH2().length)

    const tocLinks = wrapper.findAll('.guide-toc a')
    expect(tocLinks).toHaveLength(expectedH2().length)
    for (const a of tocLinks) {
      const href = decodeURIComponent(a.attributes('href') || '').slice(1)
      expect(document.getElementById(href)).not.toBeNull()
    }
    wrapper.unmount()

    // 条件设置 + 32 组结果 + v3 敏感性 + E 反面对照
    expect(wrapper.findAll('.md-table-wrap > table').length).toBeGreaterThanOrEqual(12)
    const text = wrapper.text()
    expect(text).toContain('1654.21')
    expect(text).toContain('70.06')
    expect(text).toContain('404.494')
    expect(text).toContain('单笔金额上限')
    expect(text).toContain('按目标选条件')
  })

  it('速览卡片按标题原文定位章节，且双向入口可回到使用说明与回测管理', async () => {
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    const wrapper = mount(BacktestCases, {
      attachTo: document.body,
      global: { stubs: { RouterLink: true } },
    })
    await nextTick()
    await nextTick()

    expect(wrapper.findAll('.case-card')).toHaveLength(4)
    await wrapper.find('[data-test="case-card-C"]').trigger('click')
    expect(scroll).toHaveBeenCalled()
    expect(location.hash).toContain('43-c-')

    expect(wrapper.find('[data-test="cases-to-guide"]').attributes('to')).toBe('/guide')
    expect(wrapper.find('[data-test="cases-to-backtest"]').attributes('to')).toBe('/backtest')
    wrapper.unmount()
  })
})
