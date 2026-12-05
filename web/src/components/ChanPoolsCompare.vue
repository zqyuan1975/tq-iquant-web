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

const POOL_KEYS = ['report_core', 'report_backup', 'live_pool'] as const

function codesOf(p: ChanPoolView | undefined): string[] {
  return p?.codes || []
}
</script>

<template>
  <div data-test="pools-compare">
    <div v-if="loading" class="card empty-state">口径对照加载中…</div>
    <div v-else-if="error" class="card chan-msg chan-msg-error">{{ error }}</div>
    <template v-else-if="pools">
      <div class="cpc-notes">
        <p class="form-hint">
          {{ pools.date }}｜三者来自同一次信号计算，数字可直接对比（阈值：威科夫≥{{ pools.thresholds?.wyckoff_min_score }}、
          均线≥{{ pools.thresholds?.ma_min_score }}）｜{{ pools.note }}
        </p>
        <p class="form-hint" data-test="live-cap">
          实盘上限 {{ pools.live_pool?.max_live_codes ?? pools.max_live_codes ?? 3 }}（0=不限）·
          本次截断 <b>{{ pools.live_pool?.dropped_count ?? pools.dropped_count ?? 0 }}</b> 只
          <span v-if="(pools.live_pool?.dropped_codes || pools.dropped_codes || []).length">
            （被截：{{ (pools.live_pool?.dropped_codes || pools.dropped_codes || []).join('、') }}；
            未漏票，是按实盘出池上限收敛）
          </span>
        </p>
      </div>

      <div class="cpc-grid">
        <article v-for="key in POOL_KEYS" :key="key" class="card cpc-card"
                 :class="{ 'cpc-card-live': key === 'live_pool' }"
                 :data-test="'pool-' + key">
          <header class="cpc-head">
            <b class="cpc-title">{{ pools[key].label }}</b>
            <span class="cpc-tag" :class="pools[key].trades ? 'cpc-tag-live' : 'cpc-tag-watch'">
              {{ pools[key].trades ? '参与 14:30 建单' : '仅观察 · 不建单' }}
            </span>
          </header>

          <div class="cpc-count">
            <strong>{{ pools[key].count }}</strong><span>只</span>
          </div>

          <dl class="cpc-meta">
            <div>
              <dt>规则来源</dt>
              <dd>{{ pools[key].source }}</dd>
            </div>
            <div>
              <dt>判据</dt>
              <dd>{{ pools[key].rule }}</dd>
            </div>
            <div v-if="pools[key].kind">
              <dt>本次来源</dt>
              <dd>{{ pools[key].kind }}</dd>
            </div>
          </dl>

          <footer class="cpc-codes">
            <span v-for="code in codesOf(pools[key])" :key="code" class="cpc-code">{{ code }}</span>
            <span v-if="!codesOf(pools[key]).length" class="cpc-code-empty">（空）</span>
          </footer>
        </article>
      </div>
    </template>
  </div>
</template>

<style scoped>
.cpc-notes {
  display: grid;
  gap: 4px;
  margin-bottom: 12px;
}
.cpc-notes p {
  margin: 0;
  line-height: 1.6;
}
.cpc-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  align-items: stretch;
}
.cpc-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px 18px;
  overflow: hidden;
}
.cpc-card-live {
  border-color: var(--green);
  box-shadow: inset 0 2px 0 var(--green);
}
.cpc-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
  padding-bottom: 11px;
  border-bottom: 1px solid var(--line);
}
.cpc-title {
  font-size: 14px;
  letter-spacing: .02em;
}
.cpc-tag {
  padding: 2px 9px;
  border: 1px solid var(--line);
  border-radius: 99px;
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
}
.cpc-tag-watch {
  color: var(--gold);
  background: var(--gold-wash);
}
.cpc-tag-live {
  color: var(--green);
  background: var(--green-wash);
  border-color: var(--green);
}
.cpc-count {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-family: var(--font-serif);
  font-variant-numeric: tabular-nums;
  line-height: 1;
}
.cpc-count strong {
  font-size: 30px;
  font-weight: 800;
}
.cpc-count span {
  font-family: var(--sans);
  font-size: 12px;
  font-weight: 400;
  color: var(--ink-soft);
}
.cpc-meta {
  display: grid;
  gap: 8px;
  margin: 0;
  align-content: start;
  flex: 1;
}
.cpc-meta > div {
  display: grid;
  grid-template-columns: 62px minmax(0, 1fr);
  gap: 8px;
  align-items: start;
}
.cpc-meta dt {
  font-size: 11px;
  line-height: 1.6;
  color: var(--ink-soft);
  white-space: nowrap;
}
.cpc-meta dd {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.cpc-codes {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 11px;
  border-top: 1px dashed var(--line);
}
.cpc-code {
  padding: 3px 8px;
  border: 1px solid var(--line);
  border-radius: 4px;
  background: var(--hover-bg);
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.cpc-code-empty {
  font-size: 12px;
  color: var(--ink-soft);
}
@media (max-width: 1080px) {
  .cpc-grid {
    grid-template-columns: 1fr;
  }
}
</style>
