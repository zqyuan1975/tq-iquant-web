import { describe, expect, it } from 'vitest'
import { ref } from 'vue'
import { useBacktestMetrics } from '../composables/backtest/useBacktestMetrics'

const pct = (v: number | null | undefined) => (v == null ? '—' : String(v))
const num = (v: number | null | undefined) => (v == null ? '—' : String(v))

function metricsWith(detail: any) {
  return useBacktestMetrics({
    detail: ref(detail),
    ca: { value: null },
    num,
    pct,
    pct1: pct,
    signalTypeLabel: (t: string) => t,
  })
}

const snap = (d: string, tv: number) => ({ snap_date: d, total_value: tv })

describe('strategyCurves 日期对齐护栏', () => {
  it('日期与组合逐点一致的策略曲线才画，且按首日归零', () => {
    const m = metricsWith({
      snapshots: [snap('2026-06-01', 100), snap('2026-06-02', 110), snap('2026-06-03', 120)],
      strategy_snapshots: [{
        strategy_id: 1,
        strategy_name: 'S1',
        curve: [snap('2026-06-01', 50), snap('2026-06-02', 55), snap('2026-06-03', 60)],
      }],
    })
    expect(m.strategyCurves.value).toHaveLength(1)
    expect(m.strategyCurves.value[0].data).toEqual([0, 10, 20])
  })

  it('长度不等（策略少一天）时不画，避免整体平移', () => {
    const m = metricsWith({
      snapshots: [snap('2026-06-01', 100), snap('2026-06-02', 110), snap('2026-06-03', 120)],
      strategy_snapshots: [{
        strategy_id: 2,
        strategy_name: 'S2',
        curve: [snap('2026-06-01', 50), snap('2026-06-02', 55)],
      }],
    })
    expect(m.strategyCurves.value).toHaveLength(0)
  })

  it('首日错位（策略起始日晚于组合）时不画', () => {
    const m = metricsWith({
      snapshots: [snap('2026-06-01', 100), snap('2026-06-02', 110), snap('2026-06-03', 120)],
      strategy_snapshots: [{
        strategy_id: 3,
        strategy_name: 'S3',
        curve: [snap('2026-06-02', 50), snap('2026-06-03', 55), snap('2026-06-04', 60)],
      }],
    })
    expect(m.strategyCurves.value).toHaveLength(0)
  })

  it('后端已剔除的零成交策略（无 curve）不会画出任何线', () => {
    const m = metricsWith({
      snapshots: [snap('2026-06-01', 100), snap('2026-06-02', 110)],
      strategy_snapshots: [],
    })
    expect(m.strategyCurves.value).toHaveLength(0)
  })
})

describe('strategyContributionCurves 收益贡献主口径', () => {
  it('策略贡献率逐点之和等于组合收益率，且与组合日期逐点对齐', () => {
    const m = metricsWith({
      snapshots: [snap('2026-06-01', 110), snap('2026-06-02', 105)],
      strategy_contributions: [
        {
          strategy_id: 1, strategy_name: 'S1', contribution_amount: 0, contribution_rate: 0,
          curve: [
            { snap_date: '2026-06-01', contribution_amount: 6, contribution_rate: 0.06 },
            { snap_date: '2026-06-02', contribution_amount: 2, contribution_rate: 0.02 },
          ],
        },
        {
          strategy_id: 2, strategy_name: 'S2', contribution_amount: 0, contribution_rate: 0,
          curve: [
            { snap_date: '2026-06-01', contribution_amount: 4, contribution_rate: 0.04 },
            { snap_date: '2026-06-02', contribution_amount: 3, contribution_rate: 0.03 },
          ],
        },
      ],
      strategy_contribution_summary: {
        caliber: 'pnl_contribution', portfolio_initial: 100,
        portfolio_total_return: 0.05, contribution_sum_rate: 0.05,
        max_daily_reconciliation_error: 0, normalized_days: 0, has_overdrawn: true,
      },
    })
    expect(m.strategyContributionCurves.value).toHaveLength(2)
    expect(m.strategyContributionSummary.value?.has_overdrawn).toBe(true)
    const [c1, c2] = m.strategyContributionCurves.value
    // 相对首日组合净值 110 归零：策略1 累计贡献 6→2，策略2 4→3
    expect(c1.data).toEqual([0, -3.6364])
    expect(c2.data).toEqual([0, -0.9091])
    // 逐点 Σ == 组合收益率%（[0, (105-110)/110*100]）
    c1.data.forEach((v, i) => {
      expect(v + c2.data[i]).toBeCloseTo(m.portfolioReturnPct.value[i], 3)
    })
  })

  it('贡献曲线日期不齐时不画，避免整体平移', () => {
    const m = metricsWith({
      snapshots: [snap('2026-06-01', 110), snap('2026-06-02', 105)],
      strategy_contributions: [{
        strategy_id: 1, strategy_name: 'S1', contribution_amount: 0, contribution_rate: 0,
        curve: [{ snap_date: '2026-06-02', contribution_amount: 5, contribution_rate: 0.05 }],
      }],
    })
    expect(m.strategyContributionCurves.value).toHaveLength(0)
  })
})
