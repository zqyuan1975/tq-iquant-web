import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import PitCoverageHint from '../components/PitCoverageHint.vue'
import { getPitCoverage, type PitCoverageInfo } from '../api'

vi.mock('../api', () => ({ getPitCoverage: vi.fn() }))

const base: PitCoverageInfo = {
  source: 'portfolio', portfolio_strategy_id: 5, pool_ids: [628],
  pit_enabled: true, data_ready: true,
  coverage_from: '2014-03-31', earliest_safe_start: '2014-03-31',
  recommended_start: '2014-04-30', buffer_days: 30, interval_count: 5765,
  quality: 'month_end_snapshot', quality_counts: { month_end_snapshot: 5765 },
  uncovered: false, note: '覆盖起点前无成分区间',
  pools: [{ pool_id: 628, code: '399303', name: '国证2000成分股',
    coverage_from: '2014-03-31', periods: 75, membership_rows: 5765,
    selection_coverage_from: null, quality: 'month_end_snapshot' }],
}

describe('PitCoverageHint — PIT 起点提示', () => {
  beforeEach(() => vi.mocked(getPitCoverage).mockReset())

  it('按组合查询并支持一键设为起点', async () => {
    vi.mocked(getPitCoverage).mockResolvedValue({ ...base })
    const w = mount(PitCoverageHint, {
      props: { portfolioStrategyId: 5, startDate: '2021-01-01', showApply: true },
    })
    await flushPromises()
    expect(getPitCoverage).toHaveBeenCalledWith({ portfolio_strategy_id: 5, pool_ids: undefined })
    expect(w.text()).toContain('覆盖自 2014-03-31')
    expect(w.text()).toContain('≥ 2014-04-30')
    expect(w.find('[data-test="pit-coverage-warn"]').exists()).toBe(false)
    await w.find('[data-test="pit-coverage-apply"]').trigger('click')
    expect(w.emitted('apply-start')?.[0]).toEqual(['2014-04-30'])
  })

  it('起点早于覆盖起点时给出 fail-open 软警示', async () => {
    vi.mocked(getPitCoverage).mockResolvedValue({ ...base })
    const w = mount(PitCoverageHint, {
      props: { portfolioStrategyId: 5, startDate: '2013-01-01' },
    })
    await flushPromises()
    expect(w.find('[data-test="pit-coverage-warn"]').text()).toContain('fail-open')
  })

  it('显式 PIT 关时按静态成分提示，可展开明细', async () => {
    vi.mocked(getPitCoverage).mockResolvedValue({ ...base, source: 'pool_query' })
    const w = mount(PitCoverageHint, {
      props: { poolIds: [577, 628], pitEnabled: false },
    })
    await flushPromises()
    expect(getPitCoverage).toHaveBeenCalledWith({ portfolio_strategy_id: null, pool_ids: [577, 628] })
    expect(w.text()).toContain('PIT 关')
    expect(w.find('[data-test="pit-coverage-warn"]').text()).toContain('当前为静态成分')
    await w.find('[data-test="pit-coverage-expand"]').trigger('click')
    expect(w.find('[data-test="pit-coverage-detail"]').text()).toContain('缓冲 30 天')
    expect(w.find('[data-test="pit-coverage-doc"]').text()).toContain('完整 PIT 说明')
    await w.find('[data-test="pit-coverage-doc"]').trigger('click')
    expect(w.find('[data-test="pit-coverage-doc-body"]').text()).toContain('PIT')
  })
})
