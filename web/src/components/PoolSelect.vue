<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { deleteStockPool } from '../api'
import type { PoolSelectOption as PoolOption } from '../api'

// 股票池选择器：搜索 + 按来源分组 + 历史版本折叠，替代长原生 select。
// value=null 仅子策略层使用（继承组合级）。

const props = withDefaults(defineProps<{
  modelValue: number | null | undefined
  options: PoolOption[]
  field?: string
  placeholder?: string
}>(), { placeholder: '请选择股票池' })

const emit = defineEmits<{
  'update:modelValue': [value: number | null]
  /** 已成功删除某个股票池（父组件据此刷新选项/清理选中） */
  deleted: [id: number]
}>()

const RECENT_KEY = 'iquant.pool-select.recent'
const open = ref(false)
const query = ref('')
const showHistory = ref(false)
const active = ref(0)
const root = ref<HTMLElement | null>(null)
const searchInput = ref<HTMLInputElement | null>(null)
// 弹层宽度不跟随窄字段列；按可用空间自动左对齐或右对齐，避免被弹窗裁切
const popStyle = ref<Record<string, string>>({})
const removedIds = ref<Set<number>>(new Set())
const removingId = ref<number | null>(null)

function loadRecent(): number[] {
  try {
    const raw = localStorage.getItem(RECENT_KEY)
    const parsed = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed) ? parsed.filter(x => typeof x === 'number').slice(0, 5) : []
  } catch { return [] }
}
const recentIds = ref<number[]>(loadRecent())

function saveRecent(id: number) {
  const next = [id, ...recentIds.value.filter(x => x !== id)].slice(0, 5)
  recentIds.value = next
  try { localStorage.setItem(RECENT_KEY, JSON.stringify(next)) } catch { /* 隐私模式下忽略 */ }
}

const selected = computed(() => props.options.find(o => o.value === props.modelValue))

function isVersion(o: PoolOption): boolean {
  // 后端 pool_kind 为准（version=SEL_风格_YYYYMMDD）；老接口无该字段时按 code 兜底
  if (o.poolKind) return o.poolKind === 'version'
  return !!o.code?.startsWith('SEL_') && /_\d{8}$/.test(o.code)
}
function originOf(o: PoolOption): string {
  // 后端未重启/老接口无 source 字段时的兜底：6 位数字代码为指数池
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
  const inherit = opts.filter(o => o.value === null)
  const usable = opts.filter(o => o.value !== null)
  if (query.value.trim()) {
    const out: Group[] = []
    if (inherit.length) out.push({ title: '', items: inherit })
    if (usable.length) out.push({ title: `搜索结果 · ${usable.length}`, items: usable })
    return out
  }
  const recent = recentIds.value
    .map(id => usable.find(o => o.value === id))
    .filter((o): o is PoolOption => !!o)
  const rest = usable.filter(o => !recentIds.value.includes(o.value as number))
  const version = rest.filter(o => isVersion(o))
  const normal = rest.filter(o => !isVersion(o))
  const out: Group[] = []
  if (inherit.length) out.push({ title: '', items: inherit })
  if (recent.length) out.push({ title: '最近使用', items: recent })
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

function choose(o: PoolOption) {
  emit('update:modelValue', o.value)
  if (o.value !== null) saveRecent(o.value)
  open.value = false
  query.value = ''
  active.value = 0
}

function canDelete(o: PoolOption): boolean {
  // 指数成分池（tq_index）为系统内置兜底池：被删后会被 ensure_index_pools 自动补回，
  // 且是 PIT 历史成分来源，不提供下拉内删除。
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
    removedIds.value = new Set([...removedIds.value, id])
    // 已选中该池时清空，并把 id 从「最近使用」里摘掉
    if (props.modelValue === id) emit('update:modelValue', null)
    if (recentIds.value.includes(id)) {
      recentIds.value = recentIds.value.filter(x => x !== id)
      try { localStorage.setItem(RECENT_KEY, JSON.stringify(recentIds.value)) } catch { /* 隐私模式下忽略 */ }
    }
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
    if (o) choose(o)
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
    // 右侧空间够就向左展开，否则向右展开；窄屏按视口收缩
    const vw = window.innerWidth || 1024
    const width = Math.min(420, Math.max(vw - 32, 240))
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
  <div ref="root" class="pool-select" data-test="pool-select">
    <button type="button" class="pool-select-trigger" :data-field="field"
            :aria-expanded="open" @click="open = !open" @keydown.down.prevent="open = true">
      <span class="pool-select-value">{{ selected?.label || placeholder }}</span>
      <span v-if="selected?.stockCount" class="pool-select-count">{{ selected.stockCount }} 只</span>
      <span class="pool-select-arrow">▾</span>
    </button>
    <div v-if="open" class="pool-select-pop" :style="popStyle">
      <input ref="searchInput" v-model="query" class="pool-select-search" data-test="pool-search"
             placeholder="搜索名称或代码" @keydown="onKeydown" />
      <div class="pool-select-list">
        <template v-for="g in groups" :key="g.title || 'inherit'">
          <div v-if="g.title" class="pool-select-group-title">
            <span>{{ g.title }}</span>
            <button v-if="g.collapsible" type="button" class="pool-select-toggle"
                    data-test="pool-history-toggle" @click="showHistory = !showHistory">
              {{ showHistory || query.trim() ? '收起' : '展开' }}
            </button>
          </div>
          <template v-if="!g.collapsible || showHistory || query.trim()">
            <div v-for="o in g.items" :key="String(o.value)" class="pool-select-row">
              <button type="button"
                      class="pool-select-option" data-test="pool-option"
                      :data-value="o.value === null ? 'null' : String(o.value)"
                      :class="{ 'is-active': flatIndex(o) === active, 'is-selected': o.value === modelValue }"
                      @click="choose(o)" @mouseenter="active = flatIndex(o)">
                <span class="pool-select-text">
                  <span class="pool-select-name">{{ o.label }}</span>
                  <span class="pool-select-sub">
                    <code v-if="o.code">{{ o.code }}</code>
                    <span v-if="o.stockCount"> · {{ o.stockCount }} 只</span>
                    <span v-if="o.memberVersion"> · v{{ o.memberVersion }}</span>
                  </span>
                </span>
              </button>
              <button v-if="canDelete(o)" type="button" class="pool-select-del"
                      data-test="pool-select-delete" :data-value="String(o.value)"
                      :disabled="removingId === Number(o.value)"
                      title="删除该股票池（仅影响平台本地记录，指数成分池不可删）"
                      @click.stop="removeOption(o)">
                {{ removingId === Number(o.value) ? '删除中…' : '删除' }}
              </button>
            </div>
          </template>
        </template>
        <div v-if="!flatItems.length" class="pool-select-empty">无匹配股票池</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.pool-select { position: relative; width: 100%; }
.pool-select-trigger {
  display: flex; align-items: center; gap: 8px; width: 100%; min-height: 34px;
  padding: 6px 10px; text-align: left; background: var(--card-bg); color: var(--ink);
  border: 1px solid var(--border); border-radius: var(--radius); box-sizing: border-box;
}
.pool-select-trigger:hover { background: var(--hover-bg); }
.pool-select-value { flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pool-select-arrow { color: var(--ink-soft); font-size: 11px; }
.pool-select-code { font-family: var(--font-mono); font-size: 11px; color: var(--ink-faint); }
.pool-select-count, .pool-select-meta { font-size: 11px; color: var(--ink-soft); white-space: nowrap; }
.pool-select-pop {
  position: absolute; z-index: 30; top: calc(100% + 2px);
  background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: var(--shadow-pop); padding: 8px; box-sizing: border-box;
}
.pool-select-search {
  width: 100%; box-sizing: border-box; padding: 6px 8px; margin-bottom: 6px;
  background: var(--card-bg); color: var(--ink); border: 1px solid var(--border); border-radius: var(--radius);
}
.pool-select-list { max-height: 340px; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; }
.pool-select-group-title {
  display: flex; align-items: center; justify-content: space-between;
  padding: 6px 8px 3px; font-size: 11px; color: var(--ink-soft);
}
.pool-select-toggle { font-size: 11px; padding: 1px 6px; border: 0; background: transparent; color: var(--accent); }
.pool-select-row { display: flex; align-items: center; gap: 2px; }
.pool-select-row .pool-select-option { flex: 1 1 auto; min-width: 0; }
.pool-select-del {
  flex: 0 0 auto; padding: 2px 6px; font-size: 11px; line-height: 1.4;
  border: 0; border-radius: var(--radius); background: transparent;
  color: var(--ink-soft); white-space: nowrap;
}
.pool-select-del:hover:not(:disabled) { color: #c0392b; background: var(--hover-bg); }
.pool-select-del:disabled { opacity: .5; cursor: default; }
.pool-select-option {
  display: flex; align-items: flex-start; width: 100%; text-align: left;
  padding: 6px 8px; border: 0; border-radius: var(--radius);
  background: transparent; color: var(--ink); font-size: 13px;
}
.pool-select-option:hover, .pool-select-option.is-active { background: var(--hover-bg); }
.pool-select-option.is-selected { background: var(--accent-light); }
.pool-select-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.pool-select-name { white-space: normal; word-break: break-all; line-height: 1.35; }
.pool-select-sub { font-size: 11px; color: var(--ink-faint); line-height: 1.35; }
.pool-select-sub code { font-family: var(--font-mono); }
.pool-select-empty { padding: 10px 8px; font-size: 12px; color: var(--ink-soft); }
</style>
