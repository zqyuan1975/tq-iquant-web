import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import Selection from '../views/Selection.vue'

// Selection.vue 此前零测试；本文件覆盖 2026-12-05 三项修行为的回归：
//   ① gp_only 复选框真实透传；② 启动回放后必须等 job 完成才提示；
//   ③ 运维写操作需二次确认 + 因子重算只读预览入口。
const H = vi.hoisted(() => {
  const fn = (value: any = []) => vi.fn(async () => value)
  return {
    api: {
      get: vi.fn(async () => ({ data: { code: 0, data: [] } })),
      post: vi.fn(async () => ({ data: { code: 0, data: {} } })),
    },
    getSelectionMeta: fn({ fields: [], scorable_fields: [], industries: [], pool_keys: [] }),
    getSelectionSchemes: fn([]),
    getSelectionWideDbStatus: fn({ ready: false }),
    getSelectionDefaults: fn({}),
    getSelectionDataStatus: fn({}),
    getSelectionRuns: fn([]),
    getSelectionSnapshots: fn([]),
    getSelectionPools: fn([]),
    getSelectionFactorValidation: fn({ available: false, factors: {}, unvalidated: {} }),
    getSelectionFormulas: fn([]),
    getSelectionBuildStatus: fn({
      as_of: '', daily: { min_date: '', max_date: '', rows: 0 },
      run_id: '', running: false, last_build: { status: '', last_run_at: '' },
      phases: [],
    }),
    getSelectionRecalls: fn([]),
    getSelectionTqFinanceCatalog: fn({
      version: 'tq-1.3.1-manual-20261125',
      counts: { fn: 463, go: 47, gp: 52 },
      total: 562,
      builtin_used: { fn: ['FN1'], go: [], gp: ['GP16'] },
      builtin_covered: { fn: 21, go: 0, gp: 3 },
      sources: {
        fn: { api: 'get_financial_data', label: '专业财务序列（FN）', field_family: 'fn',
              pit_safe: true, params: [], note: '按报告期', catalog_key: 'fn' },
      },
      matches: [],
    }),
    fetchSelectionTqFinance: fn({ ok: true, api: 'get_financial_data',
      fields: ['FN1'], requested: 1, covered: 1, coverage: 1, row_count: 1,
      columns: ['Code', 'FN1'], rows: [{ Code: '000001.SZ', FN1: 1 }],
      elapsed_seconds: 0.1 }),
    getSelectionAsOf: fn({}),
    getSelectionGpSnapshots: fn([]),
    recomputeSelectionSchemes: fn({}),
    rebuildSelectionIntervals: fn({}),
    recomputeSelectionFactorValidation: fn({ available: true, as_of: '2026-12-04', factors: {} }),
    getSelectionReplayQuality: fn({ warnings: [] }),
    getReplayStatus: fn({ phases: [], finished: [] }),
    runReplay: vi.fn(),
    waitReplayJob: vi.fn(),
    // 组件里其余动态 import 的函数，给空桩避免真实请求
    refreshIndustry: fn({ added: 0 }),
    listMemberships: fn([]),
    addMembership: fn({}),
    deleteMembership: fn({}),
    getStockPools: fn([]),
  }
})

vi.mock('../api', () => ({ ...H }))

async function mountPage() {
  const w = mount(Selection, {
    global: { stubs: { PageHeader: true } },
    attachTo: document.body,
  })
  await flushPromises()
  return w
}

function findTab(w: any, label: string) {
  const btn = w.findAll('button').find((b: any) => b.text().trim() === label)
  if (!btn) throw new Error(`找不到页签：${label}`)
  return btn
}

describe('Selection.vue 回放与运维交互（2026-12-05）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('alert', vi.fn())
    H.runReplay.mockResolvedValue({
      started: true, job_id: 'job-test', kind: 'full',
      as_ofs: ['2024-04-30'], note: '',
    })
    H.waitReplayJob.mockImplementation(async (_id: string, opts: any) => {
      opts?.onProgress?.({ done: 1, total: 1, failed: 0 })
      return { status: 'finished', finished: true, done: 1, total: 1, failed: 0 }
    })
  })

  it('勾选「仅 GP」后提交参数带 gp_only=true', async () => {
    const w = await mountPage()
    await findTab(w, '数据体检').trigger('click')
    await flushPromises()
    await w.find('input[placeholder*="as_of 日期"]').setValue('2024-04-30')
    const gpLabel = w.findAll('label').find((l: any) => l.text().includes('仅 GP'))!
    await gpLabel.find('input[type="checkbox"]').setValue(true)
    const runBtn = w.findAll('button').find((b: any) => b.text().includes('运行回放'))
    await runBtn!.trigger('click')
    await flushPromises()
    expect(H.runReplay).toHaveBeenCalledWith({
      as_ofs: ['2024-04-30'], gp_only: true,
    })
    w.unmount()
  })

  it('启动后等 waitReplayJob 完成才提示，期间显示进度', async () => {
    let resolveJob: ((v: any) => void) | null = null
    H.waitReplayJob.mockImplementation((_id: string, opts: any) => {
      opts?.onProgress?.({ done: 0, total: 1, failed: 0 })
      return new Promise((resolve) => { resolveJob = resolve })
    })
    const w = await mountPage()
    await findTab(w, '数据体检').trigger('click')
    await flushPromises()
    await w.find('input[placeholder*="as_of 日期"]').setValue('2024-04-30')
    const runBtn = w.findAll('button').find((b: any) => b.text().includes('运行回放'))
    await runBtn!.trigger('click')
    await flushPromises()
    expect(H.runReplay).toHaveBeenCalled()
    expect((globalThis as any).alert).not.toHaveBeenCalled()
    expect(w.find('[data-test="replay-progress"]').text()).toContain('0/1')
    resolveJob!({ status: 'finished', finished: true, done: 1, total: 1, failed: 0 })
    await flushPromises()
    expect((globalThis as any).alert).toHaveBeenCalledWith('回放完成：1 个 as_of')
    w.unmount()
  })

  it('写操作未勾选确认时被拦截，勾选后才调用 API', async () => {
    const w = await mountPage()
    await findTab(w, '数据体检').trigger('click')
    await flushPromises()
    const ops = w.find('[data-test="selection-ops"]')
    const recomputeBtn = ops.findAll('button').find((b: any) => b.text() === '按日重算选股')!
    await recomputeBtn.trigger('click')
    expect((globalThis as any).alert).toHaveBeenCalledWith('写操作需先勾选「我确认执行」')
    expect(H.recomputeSelectionSchemes).not.toHaveBeenCalled()
    await ops.find('input[type="checkbox"]').setValue(true)
    await w.find('input[placeholder*="决策日"]').setValue('2024-04-30')
    await recomputeBtn.trigger('click')
    await flushPromises()
    expect(H.recomputeSelectionSchemes).toHaveBeenCalledWith('2024-04-30')
    w.unmount()
  })

  it('因子回验提供只读重算预览入口', async () => {
    H.getSelectionFactorValidation.mockResolvedValue({
      available: true, as_of: '2026-11-13', n_periods: 8,
      horizon_days: 20, step_days: 21, factors: { roic_adj: { mean_ic: -0.0399 } },
      unvalidated: {},
    } as any)
    const w = await mountPage()
    await findTab(w, '数据体检').trigger('click')
    await flushPromises()
    const btn = w.find('[data-test="validation-recompute"]')
    expect(btn.exists()).toBe(true)
    expect(w.find('[data-test="weak-ic-warning"]').text()).toContain('1 个已回验因子')
    await btn.trigger('click')
    await flushPromises()
    expect(H.recomputeSelectionFactorValidation).toHaveBeenCalled()
    w.unmount()
  })

  it('TQ 全量财务面板展示目录覆盖并按字段/代码按需取数', async () => {
    const w = await mountPage()
    await findTab(w, '数据体检').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="tq-finance-catalog"]').text()).toContain('463 / 21')
    await w.find('[data-test="tq-finance-fields"]').setValue('FN1, FN197')
    await w.find('[data-test="tq-finance-codes"]').setValue('000001.SZ, 600519.SH')
    await w.find('[data-test="tq-finance-fetch"]').trigger('click')
    await flushPromises()
    expect(H.fetchSelectionTqFinance).toHaveBeenCalledWith(expect.objectContaining({
      source: 'fn',
      codes: ['000001.SZ', '600519.SH'],
      fields: ['FN1', 'FN197'],
    }))
    expect(w.find('[data-test="tq-finance-result"]').text()).toContain('覆盖 1 只')
    w.unmount()
  })
})
