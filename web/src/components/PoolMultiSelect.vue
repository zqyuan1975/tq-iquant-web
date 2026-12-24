<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { deleteStockPool } from '../api'
import type { PoolSelectOption as PoolOption } from '../api'

// 组合级多股票池选择器：与 PoolSelect 同样的搜索/分组/版本折叠，
// 但可多选（点击只切换选中、不关闭弹层）。用于「多个池混合成一个组合」。
const props = withDefaults(defineProps<{
  modelValue: number[] | null | undefined
  options: PoolOption[]
  field?: string
  placeholder?: string
  max?: number
}>(), { placeholder: '请选择股票池（可多选）', max: 0 })

const emit = defineEmits<{
  'update:modelValue': [value: number[]]
  /** 已成功删除某个股票池（父组件据此刷新选项/清理选中） */
  deleted: [id: number]
}>()

const open = ref(false)
const query = ref('')
const showHistory = ref(false)
const active = ref(0)
const root = ref<HTMLElement | null>(null)
const searchInput = ref<HTMLInputElement | null>(null)
const popStyle = ref<Record<string, string>>({})
// 本组件内已删除的池（父组件未刷新 options 前先本地隐藏，避免重复出现）
const removedIds = ref<Set<number>>(new Set())
const removingId = ref<number | null>(null)

const selectedIds = computed<number[]>(() =>
  (props.modelValue || []).filter(v => typeof v === 'number' && v > 0 && !removedIds.value.has(v)))

function isVersion(o: PoolOption): boolean {
  // 后端 pool_kind 为准（version=SEL_风格_YYYYMMDD）；老接口无该字段时按 code 兜底
  if (o.poolKind) return o.poolKind === 'version'
  return !!o.code?.startsWith('SEL_') && /_\d{8}$/.test(o.code)
}
function originOf(o: PoolOption): string {
  if (o.origin) return o.origin
  if (o.code?.startsWith('SEL_')) return 'internal'
  if (/^\d{6}$/.test(o.code || '')) return 'index'
  return 'tdx'
}
const filtered = computed(() => {
  const visible = props.options.filter(o => o.value === null || !removedIds.value.has(Number(o.value)))
  const q = query.value.trim().toLowerCase()
  if (!q) return visible
  return visible.filter(o => o.value !== null
    && `${o.label} ${o.code || ''}`.toLowerCase().includes(q))
})

interface Group { title: string; items: PoolOption[]; collapsible?: boolean }
const groups = computed<Group[]>(() => {
  const opts = filtered.value
  const usable = opts.filter((o): o is PoolOption => o.value !== null)
  if (query.value.trim()) return [{ title: `搜索结果 · ${usable.length}`, items: usable }]
  const version = usable.filter(o => isVersion(o))
  const normal = usable.filter(o => !isVersion(o))
  const out: Group[] = []
  const index = normal.filter(o => originOf(o) === 'index')
  const tdx = normal.filter(o => originOf(o) === 'tdx')
  const internal = normal.filter(o => originOf(o) === 'internal')
  if (index.length) out.push({ title: `指数成分池 · ${index.length}`, items: index })
  if (tdx.length) out.push({ title: `通达信用户板块 · ${tdx.length}`, items: tdx })
  if (internal.length) out.push({ title: `条件选股 · 序列池 · ${internal.length}`, items: internal })
  if (version.length) out.push({ title: `条件选股 · 历史版本 · ${version.length}`, items: version, collapsible: true })
  return out
})
const flatItems = computed(() => groups.value.flatMap(g =>
  (g.collapsible && !showHistory.value && !query.value.trim()) ? [] : g.items))
function flatIndex(o: PoolOption): number { return flatItems.value.indexOf(o) }

const selectedOptions = computed(() => selectedIds.value.map(id =>
  props.options.find(o => o.value === id)).filter((o): o is PoolOption => !!o))

function toggle(o: PoolOption) {
  if (o.value === null) return
  const id = Number(o.value)
  const next = [...selectedIds.value]
  const idx = next.indexOf(id)
  if (idx >= 0) next.splice(idx, 1)
  else {
    if (props.max && next.length >= props.max) {
      emit('update:modelValue', next)
      return
    }
    next.push(id)  // 保持选择顺序：第一项=主池
  }
  emit('update:modelValue', next)
}

function canDelete(o: PoolOption): boolean {
  // 指数成分池（tq_index）为系统内置兜底池：被删后会被 ensure_index_pools 自动补回，
  // 且是 PIT 历史成分来源，不提供下拉内删除（避免误删与「删了又回来」）。
  return o.value !== null && originOf(o) !== 'index'
}

function errText(e: unknown): string {
  const d = (e as { response?: { data?: { message?: string; detail?: unknown } } })?.response?.data
  if (d?.message) return d.message
  if (typeof d?.detail === 'string') return d.detail
  return (e as Error)?.message || '请求失败'
}

async function removeOption(o: PoolOption) {
  const id = Number(o.value)
  if (!confirm(`确认删除股票池「${o.label}」${o.code ? `（${o.code}）` : ''}？\n删除后不可恢复；被组合引用的池会被系统阻止删除。`)) return
  removingId.value = id
  try {
    await deleteStockPool(id)
    const wasSelected = selectedIds.value.includes(id)
    removedIds.value = new Set([...removedIds.value, id])
    if (wasSelected) emit('update:modelValue', selectedIds.value.filter(x => x !== id))
    emit('deleted', id)
  } catch (e) {
    alert(`删除失败：${errText(e)}`)
  } finally {
    removingId.value = null
  }
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    active.value = Math.min(active.value + 1, flatItems.value.length - 1)
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    active.value = Math.max(active.value - 1, 0)
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const o = flatItems.value[active.value]
    if (o) toggle(o)
  } else if (e.key === 'Escape') {
    e.preventDefault()
    open.value = false
  }
}

watch(open, async v => {
  if (v) {
    query.value = ''
    active.value = 0
    await nextTick()
    searchInput.value?.focus()
    const vw = window.innerWidth || 1024
    const width = Math.min(460, Math.max(vw - 32, 280))
    const rect = root.value?.getBoundingClientRect()
    const preferRight = !!rect && (vw - rect.right) >= width + 8
    popStyle.value = preferRight
      ? { width: `${width}px`, left: '0', right: 'auto' }
      : { width: `${width}px`, left: 'auto', right: '0' }
  }
})
function onDocPointer(e: PointerEvent) {
  if (open.value && root.value && !root.value.contains(e.target as Node)) open.value = false
}
onMounted(() => document.addEventListener('pointerdown', onDocPointer))
onBeforeUnmount(() => document.removeEventListener('pointerdown', onDocPointer))
</script>

<template>
  <div ref="root" class="pool-multi" data-test="pool-multi-select">
    <button type="button" class="pool-multi-trigger" :data-field="field"
            :aria-expanded="open" @click="open = !open" @keydown.down.prevent="open = true">
      <span v-if="selectedOptions.length" class="pool-multi-chips">
        <span v-for="o in selectedOptions" :key="String(o.value)" class="pool-multi-chip">
          {{ o.label }}
        </span>
      </span>
      <span v-else class="pool-multi-value">{{ placeholder }}</span>
      <span class="pool-multi-count">{{ selectedIds.length }} 个池</span>
      <span class="pool-multi-arrow">▾</span>
    </button>
    <div v-if="open" class="pool-multi-pop" :style="popStyle">
      <input ref="searchInput" v-model="query" class="pool-multi-search" data-test="pool-multi-search"
             placeholder="搜索名称或代码" @keydown="onKeydown" />
      <div class="pool-multi-summary">
        已选 {{ selectedIds.length }} 个池 · 第一项为交易域主池
        <button v-if="selectedIds.length" type="button" class="pool-multi-clear"
                data-test="pool-multi-clear" @click="emit('update:modelValue', [])">清空</button>
      </div>
      <div class="pool-multi-list">
        <template v-for="g in groups" :key="g.title || 'group'">
          <div v-if="g.title" class="pool-multi-group-title">
            <span>{{ g.title }}</span>
            <button v-if="g.collapsible" type="button" class="pool-multi-toggle"
                    data-test="pool-multi-history-toggle" @click="showHistory = !showHistory">
              {{ showHistory || query.trim() ? '收起' : '展开' }}
            </button>
          </div>
          <template v-if="!g.collapsible || showHistory || query.trim()">
            <div v-for="o in g.items" :key="String(o.value)" class="pool-multi-row">
              <button type="button"
                      class="pool-multi-option" data-test="pool-multi-option"
                      :data-value="String(o.value)"
                      :class="{ 'is-active': flatIndex(o) === active,
                                'is-selected': selectedIds.includes(Number(o.value)) }"
                      @click="toggle(o)" @mouseenter="active = flatIndex(o)">
                <span class="pool-multi-check">{{ selectedIds.includes(Number(o.value)) ? '✓' : '' }}</span>
                <span class="pool-multi-text">
                  <span class="pool-multi-name">{{ o.label }}</span>
                  <span class="pool-multi-sub">
                    <code v-if="o.code">{{ o.code }}</code>
                    <span v-if="o.stockCount"> · {{ o.stockCount }} 只</span>
                    <span v-if="o.memberVersion"> · v{{ o.memberVersion }}</span>
                  </span>
                </span>
              </button>
              <button v-if="canDelete(o)" type="button" class="pool-multi-del"
                      data-test="pool-multi-delete" :data-value="String(o.value)"
                      :disabled="removingId === Number(o.value)"
                      title="删除该股票池（仅影响平台本地记录，指数成分池不可删）"
                      @click.stop="removeOption(o)">
                {{ removingId === Number(o.value) ? '删除中…' : '删除' }}
              </button>
            </div>
          </template>
        </template>
        <div v-if="!flatItems.length" class="pool-multi-empty">无匹配股票池</div>
      </div>
      <div class="pool-multi-footer">
        <button type="button" class="pool-multi-done" data-test="pool-multi-done"
                @click="open = false">完成</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.pool-multi { position: relative; width: 100%; }
.pool-multi-trigger {
  display: flex; align-items: center; gap: 6px; width: 100%; min-height: 34px;
  padding: 5px 8px; text-align: left; background: var(--card-bg); color: var(--ink);
  border: 1px solid var(--border); border-radius: var(--radius); box-sizing: border-box;
}
.pool-multi-trigger:hover { background: var(--hover-bg); }
.pool-multi-value { flex: 1 1 auto; color: var(--ink-soft); }
.pool-multi-chips { flex: 1 1 auto; display: flex; flex-wrap: wrap; gap: 4px; }
.pool-multi-chip {
  padding: 1px 6px; font-size: 11px; border-radius: var(--radius);
  background: var(--accent-light); color: var(--accent); white-space: nowrap;
}
.pool-multi-count, .pool-multi-arrow { font-size: 11px; color: var(--ink-soft); white-space: nowrap; }
.pool-multi-pop {
  position: absolute; z-index: 30; top: calc(100% + 2px);
  background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: var(--shadow-pop); padding: 8px; box-sizing: border-box;
}
.pool-multi-search {
  width: 100%; box-sizing: border-box; padding: 6px 8px; margin-bottom: 6px;
  background: var(--card-bg); color: var(--ink); border: 1px solid var(--border); border-radius: var(--radius);
}
.pool-multi-summary {
  display: flex; align-items: center; justify-content: space-between;
  padding: 2px 6px 6px; font-size: 11px; color: var(--ink-soft);
}
.pool-multi-clear { border: 0; background: transparent; color: var(--accent); font-size: 11px; }
.pool-multi-list { max-height: 320px; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; }
.pool-multi-group-title {
  display: flex; align-items: center; justify-content: space-between;
  padding: 6px 8px 3px; font-size: 11px; color: var(--ink-soft);
}
.pool-multi-toggle { font-size: 11px; padding: 1px 6px; border: 0; background: transparent; color: var(--accent); }
.pool-multi-row { display: flex; align-items: center; gap: 2px; }
.pool-multi-row .pool-multi-option { flex: 1 1 auto; min-width: 0; }
.pool-multi-del {
  flex: 0 0 auto; padding: 2px 6px; font-size: 11px; line-height: 1.4;
  border: 0; border-radius: var(--radius); background: transparent;
  color: var(--ink-soft); white-space: nowrap;
}
.pool-multi-del:hover:not(:disabled) { color: #c0392b; background: var(--hover-bg); }
.pool-multi-del:disabled { opacity: .5; cursor: default; }
.pool-multi-option {
  display: flex; align-items: flex-start; gap: 8px; width: 100%; text-align: left;
  padding: 6px 8px; border: 0; border-radius: var(--radius);
  background: transparent; color: var(--ink); font-size: 13px;
}
.pool-multi-option:hover, .pool-multi-option.is-active { background: var(--hover-bg); }
.pool-multi-option.is-selected { background: var(--accent-light); }
.pool-multi-check { width: 14px; flex: 0 0 14px; color: var(--accent); font-weight: 700; }
.pool-multi-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.pool-multi-name { white-space: normal; word-break: break-all; line-height: 1.35; }
.pool-multi-sub { font-size: 11px; color: var(--ink-faint); line-height: 1.35; }
.pool-multi-sub code { font-family: var(--font-mono); }
.pool-multi-empty { padding: 10px 8px; font-size: 12px; color: var(--ink-soft); }
.pool-multi-footer { display: flex; justify-content: flex-end; padding-top: 6px; }
.pool-multi-done {
  padding: 3px 12px; font-size: 12px; border: 1px solid var(--border);
  background: var(--card-bg); color: var(--ink); border-radius: var(--radius);
}
</style>
