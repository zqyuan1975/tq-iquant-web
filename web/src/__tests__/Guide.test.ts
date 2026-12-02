import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { describe, expect, it } from 'vitest'
import Guide from '../views/Guide.vue'
import guideSource from '../../../docs/用户使用说明.md?raw'

/**
 * 不该出现在侧栏目录里的二级标题。
 * 只有「目录」一节：Guide.vue 会把它从流式正文中移除、改由侧栏渲染，
 * 若再列进侧栏就会出现「目录 → 目录」的自引用条目。
 * 其余二级标题（含常见问题、附录性质章节）都属于正文，一律进目录。
 */
const TOC_EXCLUDED_H2 = ['目录']

/** 从文档源推导目录应有多少条：二级标题数减去 TOC_EXCLUDED_H2，不写死数字。 */
function expectedTocTitles(): string[] {
  return guideSource
    .replace(/^\uFEFF/, '')
    .split(/\r?\n/)
    .filter((line) => /^##\s+\S/.test(line))
    .map((line) => line.replace(/^##\s+/, '').trim())
    .filter((title) => !TOC_EXCLUDED_H2.includes(title))
}

/** 使用说明页直接渲染 docs/用户使用说明.md：校验标题/目录锚点/表格/代码块都在。 */
describe('Guide', () => {
  it('renders markdown source with anchors, tables and code blocks', async () => {
    const wrapper = mount(Guide, { global: { stubs: { RouterLink: true } } })
    await nextTick()
    await nextTick()

    expect(wrapper.find('.guide-md h1').text()).toContain('使用说明')

    // 目录已移到右侧悬浮栏：正文不再保留「目录」章节，侧栏链接命中同名标题 id
    const tocLinks = wrapper.findAll('.guide-toc a')
    // 期望条数跟着文档结构走：文档新增章节时测试自动跟随，只有规则失配（如某节被漏进/漏出目录）才会红
    expect(tocLinks.length).toBe(expectedTocTitles().length)
    // 正文里的二级标题应与目录一一对应（「目录」一节已从正文移除）
    expect(wrapper.findAll('.guide-md h2').length).toBe(expectedTocTitles().length)
    expect(wrapper.findAll('.guide-md h2').some((h) => h.text() === '目录')).toBe(false)
    const hrefs = tocLinks.map((a) => decodeURIComponent(a.attributes('href') || ''))
    expect(hrefs).toContain('#一首次启动')
    expect(wrapper.find('#一首次启动').exists()).toBe(true)
    expect(tocLinks[0].text()).toContain('首次启动')

    expect(wrapper.findAll('.md-table-wrap > table').length).toBeGreaterThan(0)
    expect(wrapper.findAll('pre > code').length).toBeGreaterThan(0)
    expect(wrapper.findAll('.guide-md li').length).toBeGreaterThan(10)
  })
})
