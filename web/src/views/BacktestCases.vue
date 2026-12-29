<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref } from 'vue'
import { marked } from 'marked'
// 单一来源：构建时直接把案例文档打进产物，不维护第二份副本。
import caseSource from '../../../docs/回测案例-中证1000容量矩阵.md?raw'

marked.setOptions({ gfm: true, breaks: false })

function slugify(text: string): string {
  return text
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s_-]/gu, '')
    .trim()
    .replace(/\s+/g, '-')
}

interface TocItem { id: string; num: string; title: string }

// 嵌入「回测管理」子栏目时隐藏独立页的导航条；/backtest-cases 直链仍保留完整页头。
defineProps<{ embedded?: boolean }>()

const html = marked.parse(caseSource.replace(/^\uFEFF/, '')) as string
const bodyRef = ref<HTMLElement | null>(null)
const toc = ref<TocItem[]>([])
const activeId = ref('')

let scrollEl: HTMLElement | null = null
let rafId = 0

const CARDS = [
  { heading: '4.1 A 现状基准', tag: 'A · 基线', title: '现状基准', desc: '100 槽 / 50 万硬顶，复现当前口径与失效时点' },
  { heading: '4.3 C 去硬顶、比例化单笔（主力方案）', tag: 'C · 主力', title: '去硬顶 + 1% 比例化', desc: '1 亿起步 2026 年收益 70.06%，被压买入 0%' },
  { heading: '4.4 D B + C + sqrt 容量冲击压制（风险压测档）', tag: 'D · 压测', title: 'sqrt 容量冲击压制', desc: '触顶推后约 2 年 3 个月，收益换容量边界' },
  { heading: '七、反面案例：E 组为什么被排除', tag: 'E · 排除', title: '每日参与率接管', desc: '同口径四档均为负收益，作反面识别案例' },
]

function updateActive() {
  if (!scrollEl) return
  const line = scrollEl.getBoundingClientRect().top + 32
  let current = ''
  for (const item of toc.value) {
    const el = document.getElementById(item.id)
    if (!el) continue
    if (el.getBoundingClientRect().top <= line) current = item.id
    else break
  }
  activeId.value = current
}

function onScroll() {
  if (rafId) return
  rafId = window.requestAnimationFrame(() => {
    rafId = 0
    updateActive()
  })
}

function goSection(e: MouseEvent, id: string) {
  const el = document.getElementById(id)
  if (!el) return
  e.preventDefault()
  el.scrollIntoView({ behavior: 'smooth', block: 'start' })
  activeId.value = id
  history.replaceState(null, '', `#${id}`)
}

/** 速览卡片按标题原文定位，避免中文 slug 规则漂移导致锚点失效 */
function goHeading(e: MouseEvent, heading: string) {
  const root = bodyRef.value
  if (!root) return
  const el = Array.from(root.querySelectorAll<HTMLElement>('h1,h2,h3,h4'))
    .find((h) => (h.textContent || '').trim() === heading)
  if (el?.id) goSection(e, el.id)
}

onMounted(async () => {
  await nextTick()
  const root = bodyRef.value
  if (!root) return

  const used = new Map<string, number>()
  root.querySelectorAll<HTMLElement>('h1,h2,h3,h4,h5,h6').forEach((h) => {
    const base = slugify(h.textContent || '')
    if (!base) return
    const n = used.get(base) ?? 0
    used.set(base, n + 1)
    h.id = n === 0 ? base : `${base}-${n}`
  })

  root.querySelectorAll('table').forEach((table) => {
    if (table.parentElement?.classList.contains('md-table-wrap')) return
    const wrap = document.createElement('div')
    wrap.className = 'md-table-wrap'
    table.replaceWith(wrap)
    wrap.appendChild(table)
  })

  toc.value = Array.from(root.querySelectorAll('h2'))
    .filter((h) => h.id)
    .map((h) => {
      const text = (h.textContent || '').trim()
      const m = text.match(/^([一二三四五六七八九十百]+)[、.．]\s*(.*)$/)
      return { id: h.id, num: m ? m[1] : '', title: m ? m[2] : text }
    })

  scrollEl = root.closest('.content') as HTMLElement | null
  scrollEl?.addEventListener('scroll', onScroll, { passive: true })
  updateActive()
})

onUnmounted(() => {
  if (rafId) window.cancelAnimationFrame(rafId)
  scrollEl?.removeEventListener('scroll', onScroll)
  scrollEl = null
})

function backToTop() {
  bodyRef.value?.closest('.content')?.scrollTo({ top: 0, behavior: 'smooth' })
}
</script>

<template>
  <div class="guide-page" data-test="backtest-cases-page">
    <div v-if="!embedded" class="guide-bar">
      <router-link class="btn btn-sm" to="/dashboard">← 返回总览</router-link>
      <div class="guide-bar-actions">
        <router-link class="btn btn-sm" to="/backtest" data-test="cases-to-backtest">去回测管理</router-link>
        <router-link class="btn btn-sm" to="/guide" data-test="cases-to-guide">完整使用说明</router-link>
        <button class="btn btn-sm" @click="backToTop">回到顶部</button>
      </div>
    </div>

    <div class="case-cards" aria-label="案例速览">
      <button
        v-for="c in CARDS"
        :key="c.heading"
        type="button"
        class="case-card"
        :data-test="`case-card-${c.tag.split(' ')[0]}`"
        @click="goHeading($event, c.heading)"
      >
        <span class="case-card-tag">{{ c.tag }}</span>
        <strong class="case-card-title">{{ c.title }}</strong>
        <span class="case-card-desc">{{ c.desc }}</span>
      </button>
    </div>

    <details class="guide-toc-inline">
      <summary>目录（{{ toc.length }} 章）</summary>
      <ol>
        <li v-for="t in toc" :key="t.id">
          <a :href="`#${t.id}`" @click="goSection($event, t.id)">{{ t.title }}</a>
        </li>
      </ol>
    </details>

    <div class="guide-layout">
      <article ref="bodyRef" class="guide-md" v-html="html" />
      <aside class="guide-toc" aria-label="案例目录">
        <div class="guide-toc-title">案例目录</div>
        <nav>
          <a
            v-for="t in toc"
            :key="t.id"
            :href="`#${t.id}`"
            :class="{ active: activeId === t.id }"
            :aria-current="activeId === t.id ? 'true' : undefined"
            @click="goSection($event, t.id)"
          >
            <span v-if="t.num" class="guide-toc-num">{{ t.num }}</span>
            <span class="guide-toc-text">{{ t.title }}</span>
          </a>
        </nav>
      </aside>
    </div>
  </div>
</template>

<style>
.guide-bar-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.case-cards {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}
.case-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  text-align: left;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--card-bg);
  box-shadow: var(--shadow-card);
  color: var(--ink);
  cursor: pointer;
  font: inherit;
  transition: border-color .15s ease, transform .15s ease;
}
.case-card:hover { border-color: var(--red); transform: translateY(-1px); }
.case-card-tag { font-size: 11px; font-weight: 700; letter-spacing: .08em; color: var(--red); }
.case-card-title { font-size: 14px; }
.case-card-desc { font-size: 12px; color: var(--ink-soft); line-height: 1.5; }
@media (max-width: 980px) { .case-cards { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 560px) { .case-cards { grid-template-columns: minmax(0, 1fr); } }
</style>

<style scoped>
/* 正文排版与「使用说明」页逐条一致，保证两份文档观感统一 */
.guide-page { max-width: 1240px; margin: 0 auto; }
.guide-bar { display: flex; justify-content: space-between; gap: 10px; margin-bottom: 14px; }
.guide-layout { display: grid; grid-template-columns: minmax(0, 1fr) 236px; gap: 22px; align-items: start; }
.guide-toc {
  position: sticky;
  top: 12px;
  align-self: start;
  max-height: calc(100vh - 150px);
  overflow-y: auto;
  padding: 12px 8px 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--card-bg);
  box-shadow: var(--shadow-card);
  font-size: 12.5px;
}
.guide-toc-title {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: .16em;
  color: var(--ink-faint);
  padding: 0 8px 8px;
  border-bottom: 1px solid var(--line);
  margin-bottom: 6px;
}
.guide-toc nav { display: flex; flex-direction: column; }
.guide-toc a {
  display: flex;
  gap: 6px;
  align-items: baseline;
  padding: 5px 8px;
  border-left: 2px solid transparent;
  color: var(--ink-soft);
  line-height: 1.45;
  text-decoration: none;
}
.guide-toc a:hover { color: var(--ink); background: var(--hover-bg); }
.guide-toc a.active { color: var(--ink); border-left-color: var(--red); background: var(--accent-light); font-weight: 600; }
.guide-toc-num { font-family: var(--font-serif); color: var(--red); flex: 0 0 auto; }
.guide-toc-text { min-width: 0; }
.guide-toc-inline {
  display: none;
  margin-bottom: 12px;
  padding: 10px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--card-bg);
  box-shadow: var(--shadow-card);
}
.guide-toc-inline summary { cursor: pointer; font-size: 13px; font-weight: 700; color: var(--ink); }
.guide-toc-inline ol { margin: 10px 0 2px; padding-left: 20px; }
.guide-toc-inline li { margin: 4px 0; }
.guide-toc-inline a { color: var(--ink-soft); text-decoration: none; }
.guide-toc-inline a:hover { color: var(--link); text-decoration: underline; }
@media (max-width: 1199px) {
  .guide-layout { grid-template-columns: minmax(0, 1fr); }
  .guide-toc { display: none; }
  .guide-toc-inline { display: block; }
}
:deep(.guide-md) {
  background: var(--card-bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow-card);
  padding: 28px 32px 40px;
  color: var(--ink);
  font-size: 14.5px;
  line-height: 1.75;
  overflow-wrap: break-word;
  word-break: break-word;
}
:deep(.guide-md > :first-child) { margin-top: 0; }
:deep(.guide-md h1, .guide-md h2, .guide-md h3, .guide-md h4, .guide-md h5, .guide-md h6) {
  color: var(--ink);
  font-weight: 700;
  line-height: 1.35;
  scroll-margin-top: 16px;
}
:deep(.guide-md h1) {
  font-family: var(--font-serif);
  font-size: 27px;
  letter-spacing: .01em;
  margin: 0 0 18px;
  padding-bottom: 12px;
  border-bottom: 2px solid var(--line-strong);
}
:deep(.guide-md h2) {
  font-family: var(--font-serif);
  font-size: 21px;
  margin: 34px 0 14px;
  padding-left: 10px;
  border-left: 3px solid var(--red);
}
:deep(.guide-md h3) { font-size: 16.5px; margin: 24px 0 10px; color: var(--ink); }
:deep(.guide-md h4) { font-size: 15px; margin: 18px 0 8px; color: var(--ink-soft); }
:deep(.guide-md p) { margin: 10px 0; }
:deep(.guide-md strong) { font-weight: 700; color: var(--ink); }
:deep(.guide-md ul), :deep(.guide-md ol) { margin: 10px 0; padding-left: 24px; }
:deep(.guide-md li) { margin: 4px 0; }
:deep(.guide-md hr) { border: 0; border-top: 1px solid var(--line); margin: 26px 0; }
:deep(.guide-md a) { color: var(--link); text-decoration: underline; text-underline-offset: 3px; }
:deep(.guide-md blockquote) {
  margin: 14px 0;
  padding: 10px 14px;
  border-left: 3px solid var(--accent);
  background: var(--accent-light);
  color: var(--ink-soft);
}
:deep(.guide-md blockquote p) { margin: 4px 0; }
:deep(.guide-md code) {
  font-family: var(--font-mono);
  font-size: 12.5px;
  padding: 1px 5px;
  border-radius: var(--radius);
  background: var(--hover-bg);
  border: 1px solid var(--line);
  overflow-wrap: anywhere;
}
:deep(.guide-md pre) {
  margin: 12px 0;
  padding: 14px 16px;
  overflow-x: auto;
  background: var(--bg);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  line-height: 1.6;
}
:deep(.guide-md .md-table-wrap) {
  margin: 14px 0;
  overflow-x: auto;
  border: 1px solid var(--line);
  border-radius: var(--radius);
}
:deep(.guide-md table) {
  width: 100%;
  min-width: 560px;
  border-collapse: collapse;
  font-size: 13px;
}
:deep(.guide-md th), :deep(.guide-md td) {
  padding: 8px 12px;
  border-bottom: 1px solid var(--line);
  border-right: 1px solid var(--line);
  text-align: left;
  vertical-align: top;
  white-space: nowrap;
}
:deep(.guide-md th:last-child), :deep(.guide-md td:last-child) { border-right: 0; }
:deep(.guide-md tr:last-child td) { border-bottom: 0; }
:deep(.guide-md th) { background: var(--hover-bg); font-weight: 700; white-space: nowrap; }
@media (max-width: 760px) {
  :deep(.guide-md) { padding: 18px 14px 28px; font-size: 14px; }
  :deep(.guide-md h1) { font-size: 22px; }
  :deep(.guide-md h2) { font-size: 18px; }
}
</style>
