<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { marked } from 'marked'
import PageHeader from '../components/PageHeader.vue'
import TableToolbar from '../components/TableToolbar.vue'
import TablePager from '../components/TablePager.vue'
import FieldLabel from '../components/FieldLabel.vue'
import { useTable } from '../composables/useTable'
import { useTheme } from '../composables/useTheme'
import {
  getChanReviewDates, getChanReview, rebuildChanReview, getChanSignals,
  getChanDiscipline, getChanBacktestRuns, runChanBacktest, getChanBacktestReportUrl,
  getChanDataHealth, refreshChanData, type ChanSignalRow, type ChanDiscipline,
  type ChanBacktestRun, type ChanDataHealth,
} from '../api/chan'

marked.setOptions({ gfm: true, breaks: false })

const { theme } = useTheme()

// 选股流程静态步骤（与 vendored run_screening / run_three_step 判据一致，平台话术）
const FLOW_STEPS = [
  { title: '流动性双轨过滤', desc: '高换手轨：换手 2%–15% 且近 20 日均额 ≥ 动态门槛（随上证量能 k=MA20/MA250 缩放，夹 0.6–1.5）；低换手蓝筹轨：换手 0.5%–2% 且日均额 ≥ 3 亿、市值 ≥ 500 亿。市值分档：主板 ≥200 亿 / 创业板 ≥100 亿 / 科创板 ≥150 亿。' },
  { title: '风险过滤', desc: '排除 ST/退市预警；妖股判据（60 日涨幅 ≥100%、20 日 ≥3 次涨停、20 日振幅 ≥80%、MA20 乖离 ≥30%，命中即排）；暴雷按事件表关键词（PIT 截断，无事件数据时仅 K 线代理警告不硬排）。' },
  { title: '周线趋势过滤', desc: '5 周均线向上 + MACD 0 轴上方或金叉 + 无顶分型 + 无连续 3 周阴线；周线走弱一律不进备选池。' },
  { title: '威科夫吸筹过滤', desc: '20 日振幅 ≤20%、量能收缩（Vol5/Vol20 ≤0.70）、出现 Spring / ST / LPS / SOS 结构迹象；与缠论结构互为验证。' },
  { title: '三步法共振', desc: '① 缠论结构初筛（一买/二买/类二买/三买）→ ② 威科夫评分卡四项 ≥2 → ③ 8 条斐波那契均线评分；双通过进核心池，单通过进备选观察，宁缺毋滥（观察池 ≤5）。' },
]

const tab = ref<'review' | 'flow' | 'signals' | 'backtest'>('review')
const TABS = [
  { key: 'review', label: '复盘结果' },
  { key: 'flow', label: '选股流程' },
  { key: 'signals', label: '信号明细' },
  { key: 'backtest', label: '策略回测' },
] as const

const dates = ref<string[]>([])
const coverageFrom = ref<string | null>(null)
const mode = ref<string>('')
const selectedDate = ref('')
const markdown = ref('')
const errorMsg = ref('')
const notice = ref('')
const loading = ref(false)

// ---- 数据连接层健康（平台 TDX 唯一通道：免费本地 tqcenter，锚定 tdx_path） ----
const health = ref<ChanDataHealth | null>(null)
const refreshing = ref(false)
async function loadHealth() {
  try { health.value = await getChanDataHealth() }
  catch { health.value = null }
}
async function refreshData() {
  refreshing.value = true
  notice.value = ''
  errorMsg.value = ''
  try {
    const r = await refreshChanData({})
    if (r.ok) {
      notice.value = `K 线缓存已同步平台通达信（${r.message}）`
    } else {
      errorMsg.value = `数据刷新未完成：${r.message || r.reason_code || '未知原因'}`
    }
    await loadHealth()
    await loadDates()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '数据刷新失败'
  } finally {
    refreshing.value = false
  }
}

async function loadDates() {
  try {
    const d = await getChanReviewDates()
    dates.value = d.dates || []
    coverageFrom.value = d.coverage_from || null
    mode.value = d.mode || ''
    if (!selectedDate.value && dates.value.length) {
      selectedDate.value = dates.value[dates.value.length - 1]
    }
  } catch (e: any) {
    errorMsg.value = e?.message || '加载日期列表失败'
  }
}

async function loadReview() {
  if (!selectedDate.value) return
  loading.value = true
  errorMsg.value = ''
  try {
    const d = await getChanReview(selectedDate.value)
    markdown.value = d.markdown || ''
    if (d.error) errorMsg.value = d.error
  } catch (e: any) {
    errorMsg.value = e?.message || '加载复盘失败'
  } finally {
    loading.value = false
  }
}

async function rebuild() {
  if (!selectedDate.value) return
  loading.value = true
  notice.value = ''
  try {
    const d = await rebuildChanReview(selectedDate.value)
    notice.value = d.status === 'ok' ? 'PIT 重算完成' : `重算失败：${d.error || ''}`
    await loadReview()
    await loadDates()
  } catch (e: any) {
    errorMsg.value = e?.message || '重算失败'
  } finally {
    loading.value = false
  }
}

watch(tab, (t) => { if (t === 'signals') loadSignals() })
watch(selectedDate, () => {
  if (tab.value === 'review') loadReview()
  if (tab.value === 'signals') loadSignals()
})

// ---- 信号明细 ----
const signalRows = ref<ChanSignalRow[]>([])
const { columns, filterSpecs, filterState, searchText, page, pageSize, totalPages,
        pagedRows, displayedCount, totalCount, toggleSort, setPage, setPageSize, reset } =
  useTable<ChanSignalRow>(signalRows, {
    columns: [
      { key: 'code', label: '代码', sortable: true },
      { key: 'name', label: '名称', sortable: true },
      { key: 'date', label: '日期', sortable: true },
      { key: 'close', label: '收盘', sortable: true, sortValue: r => r.close },
      { key: 'buy_signal', label: '缠论买点', sortable: true },
      { key: 'wyckoff_score', label: '威科夫', sortable: true, sortValue: r => r.wyckoff_score },
      { key: 'ma_score', label: '均线评分', sortable: true, sortValue: r => r.ma_score },
      { key: 'ma_level', label: '评级' },
      { key: 'volume', label: '成交量', sortable: true, sortValue: r => r.volume },
    ],
    filters: [{ kind: 'select', key: 'ma_level', label: '评级', get: r => r.ma_level || '',
                options: ['强势', '偏强', '中性', '偏弱', '弱势'].map(v => ({ value: v, label: v })) }],
    keyword: { label: '代码/名称', placeholder: '搜索代码或名称' },
    pageSize: 20,
  })

async function loadSignals() {
  if (!selectedDate.value) return
  loading.value = true
  try {
    const d = await getChanSignals(selectedDate.value)
    signalRows.value = d.rows || []
    if (d.coverage) {
      coverageFrom.value = d.coverage.coverage_from || coverageFrom.value
      mode.value = d.coverage.mode || mode.value
    }
  } catch (e: any) {
    errorMsg.value = e?.message || '加载信号失败'
  } finally {
    loading.value = false
  }
}

// ---- 纪律参数 ----
const discipline = ref<ChanDiscipline | null>(null)
async function loadDiscipline() {
  try { discipline.value = await getChanDiscipline() }
  catch (e: any) { errorMsg.value = e?.message || '加载纪律失败' }
}

// ---- 策略回测 ----
const runs = ref<ChanBacktestRun[]>([])
const btStart = ref('')
const btEnd = ref('')
const btName = ref('')
const btBusy = ref(false)
async function loadRuns() {
  try { runs.value = await getChanBacktestRuns() }
  catch (e: any) { errorMsg.value = e?.message || '加载回测列表失败' }
}
async function startBacktest() {
  if (!btStart.value || !btEnd.value) { errorMsg.value = '请填写起止日期'; return }
  btBusy.value = true
  errorMsg.value = ''
  try {
    const r = await runChanBacktest({ start_date: btStart.value, end_date: btEnd.value, name: btName.value || undefined })
    notice.value = r.status === 'completed' ? `回测完成（#${r.run_id}）` : `回测失败：${r.error || ''}`
    await loadRuns()
  } catch (e: any) { errorMsg.value = e?.message || '回测失败' }
  finally { btBusy.value = false }
}

function runBadge(status: string): string {
  return status === 'completed' ? 'badge-green' : status === 'failed' ? 'badge-red' : 'badge-blue'
}

// 买点用红色徽章（A 股红=看多/涨），威科夫达标用蓝色，未达标灰色。
function buyBadge(r: ChanSignalRow): string {
  return r.buy_action === '买入' ? 'badge-red' : 'badge-gray'
}
function wyckoffBadge(r: ChanSignalRow): string {
  return r.wyckoff_passed ? 'badge-blue' : 'badge-gray'
}
function wyckoffTip(r: ChanSignalRow): string {
  const d = r.wyckoff_detail
  const mark = (v?: boolean) => v ? '✓' : '—'
  return `Spring ${mark(d?.spring)} / ST ${mark(d?.st)} / 努力无结果 ${mark(d?.effort)} / SOS ${mark(d?.sos)}`
}

// 成交量：0 ＝占位/停牌/数据未落定，显示「—」而不是假 0；非零千分位右对齐
function fmtVolume(v: number | null | undefined): string {
  const n = Number(v)
  if (!Number.isFinite(n) || n <= 0) return '—'
  return n.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

// 主题跟随全局 useTheme：页面只用 CSS 变量，无内联画布需重建。
void theme

// ---- 复盘报告平台化分段 ----
// vendored 报告按「## 标题」分节，逐节装进平台 frame 卡片；
// 报告头部的 workbuddy 元信息行改为平台 status-chip；
// 装饰性 emoji（📍🌐 等）不属于平台视觉语言，渲染前剥离（正文文字不动）。
interface ReviewSection { num: string; title: string; html: string }
const reviewMeta = ref<string[]>([])
const reviewSections = ref<ReviewSection[]>([])

const CN_NUM = /^(一|二|三|四|五|六|七|八|九|十)[、.．]\s*/
const DECOR_EMOJI = /[🌐📍📌🎯💡🔍📊🚀]/g

function stripDecor(text: string): string {
  return text.replace(DECOR_EMOJI, '')
}

function parseReview(md: string) {
  const lines = md.replace(/\r\n/g, '\n').split('\n')
  const h2Idx = lines.map((l, i) => (l.startsWith('## ') ? i : -1)).filter(i => i >= 0)
  if (!h2Idx.length) {
    // 无分节结构的短文档（测试桩/异常报告）：整体作为单节渲染
    reviewMeta.value = []
    const body = lines.filter(l => !l.startsWith('# ')).join('\n').trim()
    reviewSections.value = body
      ? [{ num: '01', title: '复盘报告', html: marked.parse(body) as string }]
      : []
    return
  }
  const headLines = lines.slice(0, h2Idx[0])
  const metaText = headLines.filter(l => l.startsWith('>'))
    .map(l => stripDecor(l.replace(/^>\s?/, ''))).join('\n')
  reviewMeta.value = metaText.split(/\n|\||｜/).map(s => s.trim()).filter(Boolean)
  reviewMeta.value = reviewMeta.value.filter(s => !s.startsWith('#'))

  const bounds = [...h2Idx, lines.length]
  const sections: ReviewSection[] = []
  for (let k = 0; k < h2Idx.length; k++) {
    const rawTitle = lines[h2Idx[k]].replace(/^##\s+/, '').trim()
    const title = stripDecor(rawTitle.replace(CN_NUM, ''))
    const bodyLines = lines.slice(h2Idx[k] + 1, bounds[k + 1])
      .filter(l => !/^---+\s*$/.test(l))
    const body = stripDecor(bodyLines.join('\n')).trim()
    if (!body) continue
    sections.push({
      num: String(sections.length + 1).padStart(2, '0'),
      title: title || '复盘章节',
      html: marked.parse(body) as string,
    })
  }
  reviewSections.value = sections
}

watch(markdown, (md) => parseReview(md || ''))

// 与平台「使用说明」页同款的 markdown 后处理：标题锚点 + 表格横向滚动容器。
// 复盘页按分节渲染，内容变化后对整个报告容器重跑。
const mdBodyRef = ref<HTMLElement | null>(null)
function slugify(text: string): string {
  return text.trim().toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, '').trim().replace(/\s+/g, '-')
}
async function decorateMarkdown() {
  await nextTick()
  const root = mdBodyRef.value
  if (!root) return
  const used = new Map<string, number>()
  root.querySelectorAll<HTMLElement>('h1,h2,h3,h4,h5,h6').forEach((h) => {
    const base = slugify(h.textContent || '')
    if (!base) return
    const n = used.get(base) ?? 0
    used.set(base, n + 1)
    h.id = n === 0 ? base : `${base}-${n}`
    if (!h.dataset.chanAnchor) {
      const a = document.createElement('a')
      a.className = 'md-anchor'
      a.href = `#${h.id}`
      a.textContent = '#'
      h.prepend(a)
      h.dataset.chanAnchor = '1'
    }
  })
  // 表格套一层横向滚动容器：窄屏只在表内滚动，整页不横向溢出（同 Guide.vue）
  root.querySelectorAll('table').forEach((table) => {
    if (table.parentElement?.classList.contains('md-table-wrap')) return
    const wrap = document.createElement('div')
    wrap.className = 'md-table-wrap'
    table.replaceWith(wrap)
    wrap.appendChild(table)
  })
  // 长表格折叠（≥10 行）：复盘报告里候选池/信号表动辄上百行，默认收起，
  // summary 显示行数与前几列表头，点击展开；折叠态内仍可纵向滚动、表头吸顶。
  root.querySelectorAll('.md-table-wrap > table').forEach((table) => {
    const wrap = table.parentElement as HTMLElement
    if (!wrap || wrap.parentElement?.classList.contains('md-table-fold')) return
    const rows = table.querySelectorAll('tbody tr').length
    if (rows < 10) return
    const summary = document.createElement('summary')
    summary.className = 'md-fold-summary'
    const title = document.createElement('span')
    title.className = 'md-fold-title'
    title.textContent = `数据表（${rows} 行）`
    const hint = document.createElement('span')
    hint.className = 'md-fold-hint'
    const cols = Array.from(table.querySelectorAll('thead th'))
      .map(th => (th.textContent || '').trim()).filter(Boolean).slice(0, 3)
    hint.textContent = (cols.join(' · ') || '点击展开/收起') + ' · 点击展开/收起'
    summary.append(title, hint)
    const details = document.createElement('details')
    details.className = 'md-table-fold'
    details.appendChild(summary)
    wrap.replaceWith(details)
    details.appendChild(wrap)
  })
}
watch(reviewSections, decorateMarkdown)

onMounted(async () => {
  await loadHealth()
  await loadDates()
  await Promise.all([loadReview(), loadDiscipline(), loadRuns()])
})

const renderedMarkdown = computed(() => {
  if (!markdown.value) return ''
  const out = marked.parse(markdown.value)
  return typeof out === 'string' ? out : ''
})
void renderedMarkdown
</script>

<template>
  <div>
    <PageHeader title="缠论投研" :crumbs="['研究', '缠论投研']">
      <span class="status-chip">
        <span class="status-dot" :class="mode === 'full' ? 'online' : 'offline'" />
        {{ mode === 'full' ? '全市场缓存' : '受限回放' }}
      </span>
      <span class="status-chip">覆盖起点 {{ coverageFrom || '—' }}</span>
      <span class="status-chip" :title="health?.message || ''">
        <span class="status-dot" :class="health?.stale === false ? 'online' : 'offline'" />
        缓存截至 {{ health?.target_date || '—' }}
      </span>
      <button class="btn btn-sm" :disabled="refreshing" @click="refreshData">
        {{ refreshing ? '同步中…' : '↻ 同步最新K线' }}
      </button>
    </PageHeader>

    <div class="frame">
      <div class="frame-head">
        <span class="frame-num">00</span>
        <span class="frame-title">查询日期</span>
        <div class="frame-actions">
          <select v-model="selectedDate" class="field-select">
            <option v-for="d in dates" :key="d" :value="d">{{ d }}</option>
          </select>
          <button class="btn btn-sm" :disabled="loading" @click="rebuild">PIT 重算该日</button>
        </div>
      </div>
      <div class="frame-body">
        <div v-if="errorMsg" class="card chan-msg chan-msg-error">{{ errorMsg }}</div>
        <div v-if="notice" class="card chan-msg chan-msg-ok">{{ notice }}</div>
      </div>
    </div>

    <div class="tabs">
      <button v-for="t in TABS" :key="t.key" class="btn btn-sm"
              :class="{ 'btn-primary': tab === t.key }" @click="tab = t.key">{{ t.label }}</button>
    </div>

    <!-- 复盘结果：分节装进平台 frame -->
    <div v-if="tab === 'review'">
      <div v-if="loading" class="card empty-state">加载中…</div>
      <div v-else-if="!reviewSections.length" class="card empty-state">该日暂无归档报告，可点上方「PIT 重算该日」生成</div>
      <template v-else>
        <div v-if="reviewMeta.length" class="card chan-meta-row">
          <span v-for="(m, i) in reviewMeta" :key="i" class="status-chip">{{ m }}</span>
        </div>
        <div ref="mdBodyRef" class="review-body">
          <div v-for="s in reviewSections" :key="s.num" class="frame">
            <div class="frame-head">
              <span class="frame-num">{{ s.num }}</span>
              <span class="frame-title">{{ s.title }}</span>
            </div>
            <div class="frame-body">
              <article class="guide-md guide-md-embed" v-html="s.html" />
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 选股流程 -->
    <div v-else-if="tab === 'flow'" class="flow-wrap">
      <div class="frame">
        <div class="frame-head">
          <span class="frame-num">01</span>
          <span class="frame-title">盘后选股流水线（vendored v1.2 判据）</span>
        </div>
        <div class="frame-body">
          <div class="flow-steps">
            <div v-for="(st, i) in FLOW_STEPS" :key="st.title" class="flow-step card">
              <span class="flow-step-num">{{ String(i + 1).padStart(2, '0') }}</span>
              <div>
                <div class="flow-step-title">{{ st.title }}</div>
                <div class="flow-step-desc">{{ st.desc }}</div>
              </div>
            </div>
          </div>
          <p class="form-hint">判据全部来自 vendored v1.2（流动性双轨 / 风险过滤 / 周线趋势 / 威科夫吸筹 / 三步法共振），
            纪律数值唯一出口 FROZEN_V12。每日实际执行结果见「复盘结果」Tab 的「选股系统三步法执行过程」章节。</p>
        </div>
      </div>
      <div class="frame">
        <div class="frame-head">
          <span class="frame-num">02</span>
          <span class="frame-title">数据链</span>
        </div>
        <div class="frame-body">
          <p class="form-hint" style="margin:0">
            平台通达信（config <code>tdx_path</code>，免费本地 tqcenter SDK）→
            「同步最新K线」增量补 vendored 缓存（日线 + 30 分钟K）→ cache_guard 四项硬校验 →
            本页判据计算（PIT 截断）。不走任何第三方行情源，不接入收费版数据 API。</p>
        </div>
      </div>
      <div class="frame">
        <div class="frame-head">
          <span class="frame-num">03</span>
          <span class="frame-title">纪律冻结参数（只读）</span>
          <div class="frame-actions">
            <span class="badge" :class="discipline?.sync_ok ? 'badge-green' : 'badge-red'">
              {{ discipline?.sync_ok ? '同步一致' : '存在漂移' }}
            </span>
          </div>
        </div>
        <div class="frame-body">
          <div v-if="!discipline" class="empty-state">加载中…</div>
          <div v-else class="frozen-grid">
            <div class="frozen-item">
              <span class="frozen-label">纪律版本</span>
              <span class="num frozen-value">v{{ discipline.version }}</span>
            </div>
            <div class="frozen-item">
              <span class="frozen-label">单笔风险上限（风险%）</span>
              <span class="num frozen-value">{{ (discipline.risk_per_trade * 100).toFixed(2) }}%</span>
            </div>
            <div v-for="(v, k) in (discipline.frozen.position_cap as Record<string, number>) || {}"
                 :key="k" class="frozen-item">
              <span class="frozen-label">总仓上限（{{ k }}）</span>
              <span class="num frozen-value">{{ (Number(v) * 100).toFixed(0) }}%</span>
            </div>
          </div>
          <div v-if="discipline?.warnings?.length" class="card" style="padding:10px 12px;color:var(--warn);margin-top:10px">
            <div v-for="w in discipline.warnings" :key="w">{{ w }}</div>
          </div>
          <p class="form-hint">纪律数值唯一出口为 vendored <code>strategy/discipline_config.py::FROZEN_V12</code>，
            平台侧不设可改入口；「同步一致」＝副本与 config.yaml 镜像逐键相等（漂移时测试守卫会变红）。</p>
        </div>
      </div>
    </div>

    <!-- 信号明细 -->
    <div v-else-if="tab === 'signals'">
      <div v-if="loading" class="card" style="padding:12px;margin-bottom:12px;color:var(--ink-soft)">
        正在按 vendored v1.2 判据计算全缓存标的（约数秒）…
      </div>
      <TableToolbar :filters="filterSpecs" :keyword="{ label: '代码/名称' }"
        :search-text="searchText" :filter-state="filterState"
        :displayed-count="displayedCount" :total-count="totalCount"
        @update:search-text="v => searchText = v"
        @update:filter-state="v => filterState = v" @reset="reset" />
      <div class="card table-wrap">
        <table>
          <thead><tr>
            <th v-for="c in columns" :key="c.key" @click="toggleSort(c.key)"
                :class="{ 't-right': c.key === 'close' || c.key === 'volume' }">{{ c.label }}</th>
          </tr></thead>
          <tbody>
            <tr v-for="r in pagedRows" :key="r.code">
              <td class="num">{{ r.code }}</td>
              <td>{{ r.name }}</td>
              <td class="num">{{ r.date }}</td>
              <td class="num">{{ r.close }}</td>
              <td><span class="badge" :class="buyBadge(r)" :title="r.buy_reason || ''">{{ r.buy_signal || r.buy_action || '观望' }}</span></td>
              <td><span class="badge" :class="wyckoffBadge(r)" :title="wyckoffTip(r)">{{ r.wyckoff_score }}/4</span></td>
              <td class="num">{{ r.ma_score ?? '—' }}</td>
              <td>{{ r.ma_level || '—' }}</td>
              <td class="num">{{ fmtVolume(r.volume) }}</td>
            </tr>
            <tr v-if="!pagedRows.length"><td colspan="9" class="empty-state">该日无信号</td></tr>
          </tbody>
        </table>
      </div>
      <TablePager :page="page" :page-size="pageSize" :total-pages="totalPages"
        :displayed-count="displayedCount" :total-count="totalCount"
        @update:page="setPage" @update:page-size="setPageSize" />
    </div>

    <!-- 策略回测 -->
    <div v-else>
      <div class="frame">
        <div class="frame-head"><span class="frame-num">03</span><span class="frame-title">运行独立回测</span></div>
        <div class="frame-body">
          <div class="field-grid">
            <div class="field-row"><FieldLabel text="起始日期" />
              <input type="date" v-model="btStart" /></div>
            <div class="field-row"><FieldLabel text="结束日期" />
              <input type="date" v-model="btEnd" /></div>
            <div class="field-row field-span-2"><FieldLabel text="名称（可选）" />
              <input v-model="btName" placeholder="默认：缠论v1.2回测" /></div>
          </div>
          <p class="form-hint">引擎来自 vendored v1.2 纪律；风险收益报告直接调用平台同款报告服务。默认使用全部缓存标的。</p>
          <button class="btn btn-primary btn-sm" :disabled="btBusy" @click="startBacktest">
            {{ btBusy ? '运行中…' : '运行回测' }}
          </button>
        </div>
      </div>
      <div class="card table-wrap">
        <table>
          <thead><tr><th>ID</th><th>名称</th><th>区间</th><th>状态</th><th>标的数</th><th>覆盖起点</th><th>报告</th></tr></thead>
          <tbody>
            <tr v-for="r in runs" :key="r.id">
              <td class="num">{{ r.id }}</td><td>{{ r.name }}</td>
              <td class="num">{{ r.start_date }} ~ {{ r.end_date }}</td>
              <td><span class="badge" :class="runBadge(r.status)">{{ r.status }}</span></td>
              <td class="num">{{ r.n_symbols ?? '—' }}</td>
              <td class="num">{{ r.coverage_from || '—' }}</td>
              <td><a v-if="r.status === 'completed'" :href="getChanBacktestReportUrl(r.id)" target="_blank">查看报告</a><span v-else>—</span></td>
            </tr>
            <tr v-if="!runs.length"><td colspan="7" class="empty-state">暂无回测记录</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 与平台 Selection.vue 的多 Tab 范式一致：.tabs + .btn.btn-sm + btn-primary */
.tabs { display:flex; gap:8px; margin-bottom:12px; flex-wrap:wrap; }
.field-select { padding:4px 10px; border:1px solid var(--line); border-radius:var(--radius);
  background:var(--card-bg); color:var(--ink); font-size:12px; }
.chan-msg { padding:10px 12px; margin-bottom:12px; font-size:12.5px; border-radius:var(--radius); }
.chan-msg-error { color:var(--red); background:var(--red-wash); border:1px solid var(--red); }
.chan-msg-ok { color:var(--ink); background:var(--green-wash); border:1px solid var(--green); }
.chan-meta-row { display:flex; flex-wrap:wrap; gap:8px; padding:10px 12px; margin-bottom:12px; }
.review-body .frame-head { padding:8px 16px; }
.flow-steps { display:grid; gap:10px; }
.flow-step { display:flex; gap:12px; align-items:flex-start; padding:12px 14px; }
.flow-step-num { font-family:var(--font-serif); color:var(--red); font-size:15px;
  font-variant-numeric:tabular-nums; line-height:1.4; }
.flow-step-title { font-size:13.5px; font-weight:700; color:var(--ink); margin-bottom:4px; }
.flow-step-desc { font-size:12.5px; color:var(--ink-soft); line-height:1.7; }
.frozen-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(200px, 1fr)); gap:10px; }
.frozen-item { display:flex; flex-direction:column; gap:4px; padding:10px 12px;
  border:1px solid var(--line); border-radius:var(--radius); background:var(--hover-bg); }
.frozen-label { font-size:11.5px; color:var(--ink-soft); }
.frozen-value { font-size:15px; font-weight:700; color:var(--ink); }
.form-hint { color:var(--ink-soft); font-size:12px; margin-top:10px; line-height:1.7; }
</style>

<!-- 复盘报告正文：与平台「使用说明」页的 .guide-md 逐条一致（分节内嵌紧凑版）。
     必须非 scoped，否则 v-html 生成的节点不会带上本组件的 data-v 属性，样式不生效。 -->
<style>
.guide-md {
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
.guide-md-embed { border: 0; box-shadow: none; padding: 0; background: transparent; }
.guide-md > :first-child { margin-top: 0; }
.guide-md h1, .guide-md h2, .guide-md h3, .guide-md h4, .guide-md h5, .guide-md h6 {
  color: var(--ink); font-weight: 700; line-height: 1.35; scroll-margin-top: 16px;
}
.guide-md h1 {
  font-family: var(--font-serif); font-size: 27px; letter-spacing: .01em;
  margin: 0 0 18px; padding-bottom: 12px; border-bottom: 2px solid var(--line-strong);
}
.guide-md h2 {
  font-family: var(--font-serif); font-size: 21px; margin: 34px 0 14px;
  padding-left: 10px; border-left: 3px solid var(--red);
}
.guide-md h3 { font-size: 16.5px; margin: 24px 0 10px; color: var(--ink); }
.guide-md h4 { font-size: 15px; margin: 18px 0 8px; color: var(--ink-soft); }
.guide-md h5, .guide-md h6 { font-size: 14px; margin: 16px 0 8px; color: var(--ink-soft); }
.guide-md p { margin: 10px 0; }
.guide-md strong { font-weight: 700; color: var(--ink); }
.guide-md ul, .guide-md ol { margin: 10px 0; padding-left: 24px; }
.guide-md li { margin: 4px 0; }
.guide-md li > ul, .guide-md li > ol { margin: 4px 0; }
.guide-md hr { border: 0; border-top: 1px solid var(--line); margin: 26px 0; }
.guide-md a { color: var(--link); text-decoration: underline; text-underline-offset: 3px; }
.guide-md a:hover { color: var(--link-hover); }
.guide-md blockquote {
  margin: 14px 0; padding: 10px 14px; border-left: 3px solid var(--accent);
  background: var(--accent-light); color: var(--ink-soft);
}
.guide-md blockquote p { margin: 4px 0; }
.guide-md code {
  font-family: var(--font-mono); font-size: 12.5px; padding: 1px 5px;
  border-radius: var(--radius); background: var(--hover-bg); border: 1px solid var(--line);
  overflow-wrap: anywhere;
}
.guide-md pre {
  margin: 12px 0; padding: 14px 16px; overflow-x: auto;
  background: var(--bg); border: 1px solid var(--line); border-radius: var(--radius); line-height: 1.6;
}
.guide-md pre code {
  padding: 0; border: 0; background: transparent; font-size: 12.5px;
  white-space: pre; overflow-wrap: normal;
}
.guide-md .md-table-wrap {
  margin: 14px 0; overflow-x: auto; border: 1px solid var(--line); border-radius: var(--radius);
}
/* 长表格折叠容器（复盘报告 ≥10 行默认收起） */
.md-table-fold {
  margin: 14px 0; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--card-bg); overflow: hidden;
}
.md-table-fold > summary {
  display: flex; align-items: center; gap: 8px; padding: 8px 12px; cursor: pointer;
  font-size: 12.5px; color: var(--ink-soft); background: var(--hover-bg);
  user-select: none; list-style: none;
}
.md-table-fold > summary::-webkit-details-marker { display: none; }
.md-table-fold > summary::before {
  content: '▸'; color: var(--ink-faint); transition: transform .15s ease; flex: 0 0 auto;
}
.md-table-fold[open] > summary::before { transform: rotate(90deg); }
.md-table-fold > summary:hover { color: var(--ink); }
.md-fold-title { color: var(--ink); font-weight: 600; }
.md-fold-hint {
  margin-left: auto; font-size: 11px; color: var(--ink-faint);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 62%;
}
.md-table-fold .md-table-wrap {
  margin: 0; border: 0; border-radius: 0; max-height: 420px; overflow-y: auto;
}
.md-table-fold .md-table-wrap table th { position: sticky; top: 0; z-index: 1; }
.guide-md table { width: 100%; min-width: 560px; border-collapse: collapse; font-size: 13px; }
.guide-md th, .guide-md td {
  padding: 8px 12px; border-bottom: 1px solid var(--line); border-right: 1px solid var(--line);
  text-align: left; vertical-align: top; white-space: nowrap;
}
.guide-md th:last-child, .guide-md td:last-child { border-right: 0; }
.guide-md tr:last-child td { border-bottom: 0; }
.guide-md th { background: var(--hover-bg); font-weight: 700; white-space: nowrap; }
.guide-md img { max-width: 100%; height: auto; }
@media (max-width: 760px) {
  .guide-md { padding: 18px 14px 28px; font-size: 14px; }
  .guide-md h1 { font-size: 22px; }
  .guide-md h2 { font-size: 18px; }
}
</style>
