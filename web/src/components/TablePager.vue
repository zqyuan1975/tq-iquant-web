<script setup lang="ts">
const props = defineProps<{
  page: number
  pageSize: number
  totalPages: number
  displayedCount: number
  totalCount: number
}>()
const emit = defineEmits<{ 'update:page': [number]; 'update:pageSize': [number] }>()
const SIZE_OPTIONS = [20, 50, 100, 0]
function onSize(e: Event) { emit('update:pageSize', Number((e.target as HTMLSelectElement).value)) }
</script>

<template>
  <div class="table-pager pagination">
    <select class="field-select" :value="pageSize" @change="onSize">
      <option v-for="s in SIZE_OPTIONS" :key="s" :value="s">{{ s === 0 ? '全部' : s + ' 条/页' }}</option>
    </select>
    <button class="tp-prev page-btn" :disabled="page <= 1" @click="emit('update:page', page - 1)">上一页</button>
    <span class="page-info">
      第 {{ page }} / {{ totalPages }} 页 · 共 {{ displayedCount }} 条<template
        v-if="displayedCount !== totalCount">（筛选后；全部 {{ totalCount }} 条）</template>
    </span>
    <button class="tp-next page-btn" :disabled="page >= totalPages" @click="emit('update:page', page + 1)">下一页</button>
  </div>
</template>

<style scoped>
.table-pager { display: flex; align-items: center; gap: 8px; justify-content: center; margin-top: 10px; font-size: 12px; }
.table-pager select { height: 24px; padding: 0 22px 0 8px; border: 1px solid var(--line); border-radius: 6px; background-color: var(--card-bg); color: var(--ink); font-size: 12px; }
/* 上一页/下一页：此前无任何样式（.page-btn 仅 Backtest.vue scoped 内定义），
   非回测页面渲染为原生亮色按钮——深色模式下刺眼。改用平台主题变量。 */
.page-btn {
  padding: 5px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius, 6px);
  background: var(--card-bg);
  color: var(--ink);
  font-size: 12px;
  cursor: pointer;
}
.page-btn:hover:not(:disabled) { background: var(--hover-bg); }
.page-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.page-info { font-size: 12px; color: var(--ink-soft); }
</style>