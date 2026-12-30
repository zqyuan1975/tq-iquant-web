<script setup lang="ts">
/** 明细列表统一折叠条：超过 preview（默认 5）笔时显示「展开全部 / 收起」。 */
withDefaults(defineProps<{
  total: number
  expanded: boolean
  preview?: number
  testId?: string
  unit?: string
}>(), {
  preview: 5,
  testId: 'list-fold-bar',
  unit: '笔',
})
defineEmits<{ toggle: [] }>()
</script>

<template>
  <div v-if="total > preview" class="list-fold-bar" :data-test="testId">
    <button
      type="button"
      class="btn btn-sm list-fold-btn"
      :data-test="`${testId}-toggle`"
      @click="$emit('toggle')"
    >
      {{ expanded
        ? `收起（仅显示前 ${preview} ${unit}）`
        : `展开全部 ${total} ${unit}（默认仅显示前 ${preview} ${unit}）` }}
    </button>
    <span class="list-fold-note">
      共 {{ total }} {{ unit }} · 当前 {{ expanded ? total : Math.min(total, preview) }} {{ unit }}
    </span>
  </div>
</template>

<style scoped>
.list-fold-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 6px 0 2px;
  font-size: 12px;
}
.list-fold-note { color: var(--ink-faint, #888); }
</style>
