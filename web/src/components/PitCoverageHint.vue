<template>
  <div v-if="info" class="pit-coverage-hint" :class="{ 'pit-coverage-hint--warn': warn }" data-test="pit-coverage-hint">
    <div class="pit-coverage-row">
      <span class="pit-coverage-tag" :class="displayPitEnabled ? 'on' : 'off'">
        {{ displayPitEnabled ? 'PIT 开' : 'PIT 关' }}
      </span>
      <template v-if="info.data_ready">
        <span class="pit-coverage-main">
          覆盖自 <b>{{ info.coverage_from }}</b> · 建议起点
          <b>≥ {{ info.recommended_start }}</b>
          <span class="pit-coverage-caliber">· {{ qualityLabel(info.quality) }}</span>
        </span>
        <button v-if="showApply && info.recommended_start" type="button"
                class="pit-coverage-btn" data-test="pit-coverage-apply"
                @click="emit('apply-start', info.recommended_start!)">设为起点</button>
      </template>
      <span v-else class="pit-coverage-main">暂无历史成分区间（无法判定 PIT 起点）</span>
      <button type="button" class="pit-coverage-btn pit-coverage-btn--link"
              data-test="pit-coverage-expand" @click="expanded = !expanded">
        {{ expanded ? '收起' : '明细' }}
      </button>
    </div>
    <p v-if="warn" class="pit-coverage-warn" data-test="pit-coverage-warn">{{ warnText }}</p>
    <div v-if="expanded" class="pit-coverage-detail" data-test="pit-coverage-detail">
      <div>成分区间 {{ info.interval_count }} 段 · 最早安全日 {{ info.earliest_safe_start || '—' }}
        <template v-if="info.buffer_days"> · 缓冲 {{ info.buffer_days }} 天（避开调样月时滞）</template>
      </div>
      <table v-if="info.pools.length > 1" class="pit-coverage-table">
        <thead><tr><th>股池</th><th>覆盖自</th><th>期次</th><th>口径</th></tr></thead>
        <tbody>
          <tr v-for="p in info.pools" :key="p.pool_id">
            <td>{{ p.name }}</td><td>{{ p.coverage_from || '—' }}</td>
            <td>{{ p.periods }}</td><td>{{ qualityLabel(p.quality) }}</td>
          </tr>
        </tbody>
      </table>
      <div class="pit-coverage-doc">
        <a href="#" class="pit-coverage-doc-link" data-test="pit-coverage-doc"
           @click.prevent="docOpen = !docOpen">{{ docOpen ? '收起完整 PIT 说明' : '完整 PIT 说明' }}</a>
        <span> · docs/组合PIT与回测起点设置说明.md</span>
      </div>
      <div v-if="docOpen" class="pit-coverage-doc-body" data-test="pit-coverage-doc-body" v-html="docHtml"></div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { marked } from 'marked'
import pitDocSource from '../../../docs/组合PIT与回测起点设置说明.md?raw'
import { getPitCoverage, type PitCoverageInfo } from '../api'

const props = withDefaults(defineProps<{
  portfolioStrategyId?: number | null
  poolIds?: number[]
  startDate?: string
  showApply?: boolean
  /** 表单里的 PIT 三态显式值；null/undefined=跟随组合配置 */
  pitEnabled?: boolean | null
}>(), { portfolioStrategyId: null, poolIds: () => [], startDate: '', showApply: false, pitEnabled: null })

const emit = defineEmits<{ 'apply-start': [date: string] }>()

const info = ref<PitCoverageInfo | null>(null)
const expanded = ref(false)
const docOpen = ref(false)
// 与 Guide.vue 同源：构建时打进仓库文档，不在页面内维护第二份口径副本
marked.setOptions({ gfm: true, breaks: false })
const docHtml = marked.parse(pitDocSource.replace(/^\uFEFF/, '')) as string
let seq = 0

const QUALITY_LABEL: Record<string, string> = {
  complete: '精确区间',
  tq_snapshot: 'TQ 同步反推',
  month_end_snapshot: '月末快照',
  in_date_only: '仅纳入日',
  unknown: '口径未知',
}
function qualityLabel(q: string): string { return QUALITY_LABEL[q] || q }

const displayPitEnabled = computed(() =>
  props.pitEnabled === null || props.pitEnabled === undefined
    ? !!info.value?.pit_enabled : props.pitEnabled)
const isUncovered = computed(() =>
  !!props.startDate && !!info.value?.coverage_from && props.startDate < info.value.coverage_from)
const warn = computed(() => !displayPitEnabled.value || isUncovered.value || !info.value?.data_ready)
const warnText = computed(() => {
  if (!info.value?.data_ready) return '该股池没有历史成分区间；开启 PIT 后回测将回落当前成分（存在前视）'
  if (!displayPitEnabled.value) return '当前为静态成分（未启用时点股票池）；以上为开启 PIT 后的覆盖参考，按静态成分回测（存在前视）'
  if (isUncovered.value) return `所选起点早于覆盖起点 ${info.value.coverage_from}，该段将 fail-open 回落当前成分（等同旧口径）`
  return info.value.note
})

async function refresh() {
  const id = ++seq
  if (!props.portfolioStrategyId && !props.poolIds?.length) { info.value = null; return }
  try {
    const data = await getPitCoverage({
      portfolio_strategy_id: props.portfolioStrategyId,
      pool_ids: props.portfolioStrategyId ? undefined : props.poolIds,
    })
    if (id === seq) info.value = data
  } catch {
    if (id === seq) info.value = null
  }
}

watch(() => [props.portfolioStrategyId, (props.poolIds || []).join(',')], refresh, { immediate: true })
</script>

<style scoped>
.pit-coverage-hint {
  margin-top: 6px; padding: 6px 10px; border-left: 3px solid var(--accent);
  background: var(--accent-light);
  border-radius: 4px; font-size: 12px; line-height: 1.6;
}
.pit-coverage-hint--warn { border-left-color: var(--warn); }
.pit-coverage-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.pit-coverage-tag {
  padding: 1px 6px; border-radius: 3px; font-size: 11px; font-weight: 600;
}
.pit-coverage-tag.on { background: var(--accent-light); color: var(--accent); }
.pit-coverage-tag.off { background: var(--ink-faint); color: var(--ink-soft); }
.pit-coverage-main { color: var(--ink); }
.pit-coverage-caliber, .pit-coverage-doc { color: var(--ink-soft); }
.pit-coverage-doc-link { color: var(--accent); text-decoration: underline; cursor: pointer; }
.pit-coverage-doc-body {
  max-height: 420px; overflow: auto; margin-top: 8px; padding: 10px 12px;
  background: var(--card-bg); border: 1px solid var(--line); border-radius: 4px;
  color: var(--ink); font-size: 12px; line-height: 1.65;
}
.pit-coverage-doc-body :deep(table) { width: 100%; border-collapse: collapse; margin: 6px 0; }
.pit-coverage-doc-body :deep(th), .pit-coverage-doc-body :deep(td) {
  text-align: left; padding: 3px 6px; border-bottom: 1px solid var(--line);
}
.pit-coverage-doc-body :deep(code) { background: var(--ink-faint); padding: 0 3px; border-radius: 2px; }
.pit-coverage-btn {
  border: 1px solid var(--line); background: var(--card-bg); color: var(--accent);
  border-radius: 3px; padding: 1px 7px; font-size: 11px; cursor: pointer;
}
.pit-coverage-btn--link { margin-left: auto; color: var(--ink-soft); }
.pit-coverage-warn { margin: 4px 0 0; color: var(--warn); }
.pit-coverage-detail { margin-top: 6px; padding-top: 6px; border-top: 1px dashed var(--line); color: var(--ink-soft); }
.pit-coverage-table { width: 100%; border-collapse: collapse; margin: 5px 0; }
.pit-coverage-table th, .pit-coverage-table td { text-align: left; padding: 2px 6px; border-bottom: 1px solid var(--line); }
</style>
