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
