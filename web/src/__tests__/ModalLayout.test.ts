import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'

const css = readFileSync('src/style.css', 'utf-8')
const portfolios = readFileSync('src/views/Portfolios.vue', 'utf-8')
const backtest = readFileSync('src/views/Backtest.vue', 'utf-8')

describe('弹窗排版：滚动裁切边与说明对齐（全站推广）', () => {
  it('大弹窗内容区左侧留安全边距，且首子元素负 margin 归零', () => {
    const body = css.match(/\.modal-lg \.modal-body\{([^}]+)\}/)
    expect(body).toBeTruthy()
    expect(body![1]).toMatch(/padding:[^;]*0 4px 0 8px/)
    expect(css).toMatch(/\.modal-lg \.modal-body > :first-child\{margin-top:0\}/)
  })

  it('组合弹窗字段网格带 portfolio-fields，说明/证据/错误行缩进到输入框左缘', () => {
    expect(portfolios).toContain('<div class="field-grid portfolio-fields">')
    expect(portfolios).toMatch(
      /\.strategy-fields \.field-hint--below,\s*\.portfolio-fields \.field-hint--below,\s*\.portfolio-fields \.field-evidence,\s*\.portfolio-fields \.field-error\s*\{[\s\S]*?margin-left:\s*114px/,
    )
    expect(portfolios).toMatch(/@media \(max-width: 760px\)\s*\{[\s\S]*?\.portfolio-fields \.field-hint--below[\s\S]*?margin-left:\s*98px/)
  })

  it('发起回测弹窗的空标签说明行与有标签行同缩进，不贴左边缘', () => {
    const rule = css.match(/\.bt-form \.field-row:has\(> \.field-label:empty\) > \.field-hint,\s*\.bt-form \.field-row:has\(> \.field-label:empty\) > \.form-hint\{([^}]+)\}/)
    expect(rule).toBeTruthy()
    expect(rule![1]).toMatch(/margin-left:\s*102px/)
    // 内联 margin:0 会压过上面的缩进规则，导致说明贴左边缘
    expect(backtest).not.toMatch(/<span class="form-hint" style="margin:0">\s*默认 exact/)
  })
})
