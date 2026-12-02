<script setup lang="ts">
/**
 * 三套「备选/池」口径并列展示（纯展示，不影响任何候选集合）。
 *
 * - 报告核心池 / 报告补充自选池：_v1.2 `three_step.py` 规则，**仅观察不建单**
 * - 实盘出池：`candidates_of` 逐票过闸，**无容量上限，参与 14:30 建单**
 *
 * 数据来自 `GET /api/chan/pools?date=YYYYMMDD`（同一次 PIT 信号计算）。
 */
import type { ChanPoolsView, ChanPoolView } from '../api/chan'

defineProps<{
  pools: ChanPoolsView | null
  loading?: boolean
  error?: string
}>()

function summary(p: ChanPoolView | undefined) {
  if (!p) return '—'
  const codes = (p.codes || []).join(' ')
  return codes || '（空）'
}
</script>

<template>
  <div data-test="pools-compare">
    <div v-if="loading" class="card empty-state">口径对照加载中…</div>
    <div v-else-if="error" class="card chan-msg chan-msg-error">{{ error }}</div>
    <template v-else-if="pools">
      <p class="form-hint" style="margin:0 0 8px">
        {{ pools.date }}｜三者来自同一次信号计算，数字可直接对比（阈值：威科夫≥{{ pools.thresholds?.wyckoff_min_score }}、
        均线≥{{ pools.thresholds?.ma_min_score }}）｜{{ pools.note }}
      </p>
      <p class="form-hint" style="margin:0 0 8px" data-test="live-cap">
        实盘上限 {{ pools.live_pool?.max_live_codes ?? pools.max_live_codes ?? 3 }}（0=不限）·
        本次截断 <b>{{ pools.live_pool?.dropped_count ?? pools.dropped_count ?? 0 }}</b> 只
        <span v-if="(pools.live_pool?.dropped_codes || pools.dropped_codes || []).length">
          （被截：{{ (pools.live_pool?.dropped_codes || pools.dropped_codes || []).join('、') }}；
          未漏票，是按实盘出池上限收敛）
        </span>
      </p>
      <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px">
        <div v-for="key in (['report_core', 'report_backup', 'live_pool'] as const)"
             :key="key" class="card" :data-test="'pool-' + key"
             :style="{ borderColor: key === 'live_pool' ? 'var(--green)' : 'var(--line)' }">
          <div style="display:flex;justify-content:space-between;align-items:baseline">
            <b>{{ pools[key].label }}</b>
            <span class="status-chip"
                  :style="{ color: pools[key].trades ? 'var(--green)' : 'var(--gold)' }">
              {{ pools[key].trades ? '参与 14:30 建单' : '仅观察 · 不建单' }}
            </span>
          </div>
          <div style="font-family:var(--font-serif);font-size:20px;font-weight:800;line-height:1.25;
                      margin:4px 0;font-variant-numeric:tabular-nums">
            {{ pools[key].count }} <span style="font-family:var(--sans);font-size:12px;font-weight:400">只</span>
          </div>
          <p class="form-hint" style="margin:0 0 4px">规则来源：{{ pools[key].source }}</p>
          <p class="form-hint" style="margin:0 0 4px">判据：{{ pools[key].rule }}</p>
          <p v-if="pools[key].kind" class="form-hint" style="margin:0 0 4px">
            本次来源：{{ pools[key].kind }}
          </p>
          <p style="margin:0;font-size:12.5px;word-break:break-all">{{ summary(pools[key]) }}</p>
        </div>
      </div>
    </template>
  </div>
</template>
