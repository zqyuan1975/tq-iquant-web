<script setup lang="ts">
/**
 * 缠论实盘「演练 / 教程」：全屏独立层，不接入实盘面板状态。
 *
 * 隔离红线：
 * - 只调用 GET /api/chan/drill（只读）；
 * - 「发送 / 认领 / 成交回填」全部是前端状态机，不调用任何下单接口；
 * - 页面全程显著标注「演练模式 · 不产生真实交易」。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  getChanDrill,
  type ChanDrillData,
  type ChanDrillJudgment,
} from '../api/chan'

const props = withDefaults(defineProps<{ open?: boolean }>(), { open: true })
const emit = defineEmits<{ close: [] }>()

const loading = ref(false)
const error = ref('')
const data = ref<ChanDrillData | null>(null)
const step = ref(0)
const dateInput = ref('')
const totalAsset = ref(1_000_000)
const activeJudge = ref<'hit' | 'miss'>('hit')
const expandedBar = ref('14:30')

const CLAMP_KIND_LABEL: Record<string, string> = { limit: '涨跌停限制', cage: '价格笼子' }

const STEPS = [
  { n: 0, title: '总览', sub: '口径 + 三步流程' },
  { n: 1, title: '选票', sub: '全市场 → 出池' },
  { n: 2, title: '逐根判定', sub: '8 根 30 分钟' },
  { n: 3, title: '仓位与价格', sub: '14:30 命中后' },
  { n: 4, title: '下单两条路', sub: '人工 / 自动' },
]

//: 规则速查（业务语言；数值与当前代码一致：1.5R / 0.6% / 5% / 2 只/日 / 6 只持仓）
const RULES = [
  {
    title: '月度回撤：先暂停，再谈清仓',
    lines: [
      '看什么：当月净值曲线的峰值到最近一日的回撤。',
      '数据不足（当月不足 2 个交易日、缺收盘价、还没有成交）→ 只暂停新开仓，不清仓，并明确标注「未知」，不当作 0。',
      '实测回撤 ≥5% → 触发清仓；清仓要走授权，卖不掉的（停牌、跌停、未授权）逐只列出原因，不静默跳过。',
    ],
  },
  {
    title: '卖出豁免：卖单不被买入纪律拦',
    lines: [
      '看什么：止损、止盈、减仓三类处置单。',
      '不受连亏熔断、每日买入频率、仓位上限、大盘 0% 仓、单笔风险这些买入类闸限制，也不受买入时段限制。',
      '不满足也不会被拦：原因写进命令单快照（卖出豁免），事后能看到「为什么卖得出去」。',
    ],
  },
  {
    title: '止损：按夹取后的真实幅度算',
    lines: [
      '看什么：结构止损先被 ATR 与档位上限夹取，得到真实止损价。',
      '单笔风险 0.6% 用的就是这条真实止损，与实盘真正触发止损时同一口径，不存在「算一套、触发另一套」。',
      'ATR 无法计算（缺数据或为 0）→ 不出池、不开新仓，绝不拿结构价硬顶。',
    ],
  },
  {
    title: '建单快照：把持仓要用的信息存下来',
    lines: [
      '看什么：建单时写入的买入结构低点、人工利空标记、本次口径档位与目标位实际 R 倍数。',
      '满足：这些字段随单冻结，持仓判定直接读快照，不再回查当天行情。',
      '不满足：结构低点取不到会写明原因，持仓端「结构低点破位」这条止损不参与，其余止损照常。',
    ],
  },
  {
    title: '弹窗三态：窗口不存在 / 空壳 / 就绪',
    lines: [
      '窗口不存在（客户端刚重启、还没打开「交易信号」）→ 允许推送，由本次下单触发创建窗口，再等窗口与 CEF 渲染就绪；等待超时不猜坐标，命令单保持「已批准」并回报原因。',
      '窗口是空壳（找不到「交易信号」列表或没有 CEF 渲染）→ 拒绝推送并写审计，不猜测坐标。',
      '窗口就绪 → 填单后停在「待发送」，等人点『发送』（默认不自动点）；推送后等窗口超时或点不到，记一条失败审计，14:50 撤掉未发送的残留行。',
    ],
  },
  {
    title: '复盘第 07 节：看的是真实账户持仓',
    lines: [
      '看什么：当前接入账户的真实持仓，不是台账推测。',
      '空仓时显示账号本身，避免被误读成「读取失败」。',
      '读到的外部持仓要先授权，才纳入风控与卖出处置；未授权只展示、不参与。',
    ],
  },
  {
    title: '阶段表：进 / 出 / 剔除 / 失败 / 耗时',
    lines: [
      '进：进入该阶段的只数；出：通过该阶段的只数；剔除：两者之差。',
      '失败：该阶段逐只失败数（补日 K、补 30 分钟 K 最容易出现），失败票逐只留原因。',
      '耗时：该阶段真实秒数；出池为 0 通常是三步法没票，不等于故障。',
    ],
  },
]


async function load() {
  loading.value = true
  error.value = ''
  try {
    const d = await getChanDrill({
      date: dateInput.value ? dateInput.value.replace(/-/g, '') : undefined,
      total_asset: Number(totalAsset.value) || undefined,
    })
    data.value = d
    dateInput.value = d.selection_day
    activeJudge.value = d.judgment.hit.available && d.judgment.hit.hit ? 'hit' : 'miss'
    expandedBar.value = '14:30'
    resetSim()
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '演练数据加载失败'
  } finally {
    loading.value = false
  }
}

function onKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) emit('close')
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  if (props.open && !data.value) load()
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))
watch(() => props.open, (v) => { if (v && !data.value) load() })

// ---------------- 展示辅助 ----------------
function fmtNum(v: any, digits = 2): string {
  if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) return '—'
  return Number(v).toFixed(digits)
}
function fmtPct(v: any, digits = 2, signed = false): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  const n = Number(v) * 100
  return `${signed && n > 0 ? '+' : ''}${n.toFixed(digits)}%`
}
function fmtInt(v: any): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return Number(v).toLocaleString('zh-CN')
}
function fmtMoney(v: any): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `¥${Number(v).toLocaleString('zh-CN', { maximumFractionDigits: 2 })}`
}
function boolText(v: boolean | null | undefined, yes = '成立', no = '未成立'): string {
  if (v === null || v === undefined) return '未留档'
  return v ? yes : no
}

const pool = computed(() => data.value?.pool)
const profile = computed(() => data.value?.entry_profile || null)
// 确认口径（2026-12-02）：any_bar 时「任一根成立即算数」，文案必须跟着变，
// 不允许演练固定 14:30、而实盘按 any_bar 判。
const confirmMode = computed(() => data.value?.judgment?.hit?.confirm_mode || 'last_bar')
const isAnyBar = computed(() => confirmMode.value === 'any_bar')
const gateCompare = computed(() => {
  const p = profile.value
  if (!p) return []
  const strict = p.modes?.find(m => m.key === 'strict')?.defaults || {}
  const loose = p.modes?.find(m => m.key === 'loose')?.defaults || {}
  const doc = p.modes?.find(m => m.key === 'doc')?.defaults || {}
  const rows = [...p.gates, ...(p.three_step || [])]
  return rows.map(g => ({
    label: g.label,
    strict: strict[g.key] === true,
    loose: loose[g.key] === true,
    doc: doc[g.key] === true,
  }))
})
const judge = computed<ChanDrillJudgment | null>(() =>
  data.value ? data.value.judgment[activeJudge.value] : null)

const funnel = computed(() => {
  const c = pool.value?.counts || {}
  return [
    { label: '全市场快照', value: c.market, hint: '当日全部 A 股' },
    { label: '流动性后', value: c.after_liquidity, hint: '市值 / 换手 / 成交额' },
    { label: '风险剔除后', value: c.after_risk, hint: '妖股 / 暴雷' },
    { label: '有日 K', value: c.available, hint: '能算缠论结构' },
    { label: '缠论买点', value: c.buy, hint: '一买 / 二买 / 类二买' },
    { label: '三步法出池', value: c.candidates, hint: '威科夫≥2 · 均线≥5 · 六道入场闸' },
  ]
})

const excluded = computed(() => pool.value?.excluded)

// ---------------- 下单模拟状态机（仅前端） ----------------
type Phase = 'draft' | 'approved' | 'pending_send' | 'submitted' | 'claimed' | 'filled'
const PHASE_TEXT: Record<Phase, string> = {
  draft: '草稿（未提交）',
  approved: '已人工确认',
  pending_send: '待发送（弹窗已填单）',
  submitted: '已发送 · 待认领',
  claimed: '已认领委托号',
  filled: '已成交（模拟回填）',
}
const phase = ref<Phase>('draft')
const simLog = ref<string[]>([])
const autoRunning = ref(false)
const routeMode = ref<'manual' | 'auto'>('manual')
const mockOrderRef = ref('')

const mock = computed(() => data.value?.routing.mock || null)
const routeSteps = computed(() =>
  routeMode.value === 'manual'
    ? data.value?.routing.manual_steps || []
    : data.value?.routing.auto_steps || [])

const routeStepIndex = computed(() => ({
  draft: 0, approved: 2, pending_send: 4, submitted: 5, claimed: 6, filled: 7,
}[phase.value]))

const canSend = computed(() => phase.value === 'pending_send')

function pushLog(text: string) {
  const t = new Date().toLocaleTimeString('zh-CN', { hour12: false })
  simLog.value.unshift(`${t}  ${text}`)
}
function resetSim() {
  phase.value = 'draft'
  simLog.value = []
  autoRunning.value = false
  mockOrderRef.value = ''
}
function setRoute(mode: 'manual' | 'auto') {
  routeMode.value = mode
  resetSim()
}
function manualConfirm() {
  if (phase.value !== 'draft') return
  phase.value = 'approved'
  pushLog('人工确认通过：命令单 approved（纪律闸已在生成时与服务端复核）')
}
function manualExecute() {
  if (phase.value !== 'approved') return
  phase.value = 'pending_send'
  pushLog('执行：把委托行填进通达信「交易信号」窗口，状态 pending_send（还没提交柜台）')
}
function mockSend() {
  if (!canSend.value) return
  phase.value = 'submitted'
  pushLog(`模拟点击『发送』：委托已提交柜台，状态 submitted（${mock.value?.code || ''} ${mock.value?.quantity || 0} 股）`)
}
function claimOrder() {
  if (phase.value !== 'submitted') return
  phase.value = 'claimed'
  mockOrderRef.value = mock.value?.order_ref || ''
  pushLog(`认领委托号：${mockOrderRef.value}（模拟单号，不是柜台真实单号）`)
}
function fillBack() {
  if (phase.value !== 'claimed') return
  phase.value = 'filled'
  pushLog(`成交回填：${mock.value?.quantity || 0} 股 @ ${fmtNum(mock.value?.price)}，状态 filled（模拟）`)
}
function sleep(ms: number) { return new Promise(resolve => setTimeout(resolve, ms)) }
async function runAuto() {
  if (autoRunning.value) return
  resetSim()
  autoRunning.value = true
  pushLog('自动交易开启：调度器在 14:30 收线后生成命令单')
  await sleep(500); phase.value = 'approved'; pushLog('自动批准：approved（纪律闸仍逐项生效）')
  await sleep(500); phase.value = 'pending_send'; pushLog('自动执行：弹窗填单完成，状态 pending_send')
  await sleep(700); phase.value = 'submitted'; pushLog('按配置自动点『发送』：submitted')
  await sleep(600); phase.value = 'claimed'; mockOrderRef.value = mock.value?.order_ref || ''
  pushLog(`自动认领委托号：${mockOrderRef.value}（模拟）`)
  await sleep(600); phase.value = 'filled'; pushLog('成交回填：filled（模拟）')
  autoRunning.value = false
}
</script>

<template>
  <div class="drill-overlay" role="dialog" aria-modal="true" aria-label="缠论实盘演练模式">
    <div class="drill-panel">
      <header class="drill-head">
        <div class="drill-title">
          <span class="drill-kicker">缠论实盘 · 演练 / 教程</span>
          <h2>从选票到下单，一步步看懂</h2>
        </div>
        <div class="drill-head-actions">
          <label class="drill-date">
            选票日
            <input v-model="dateInput" type="date" :disabled="loading">
          </label>
          <button class="btn btn-sm" :disabled="loading" @click="load">
            {{ loading ? '加载中…' : '重新加载' }}
          </button>
          <button class="btn btn-sm drill-close" @click="emit('close')">关闭</button>
        </div>
      </header>

      <div class="drill-banner">
        <b>{{ data?.disclaimer || '演练模式 · 不产生真实交易' }}</b>
        <span>
          本页只读链路留档与缓存；不连接实盘会话、不写 live_orders / live_trades /
          命令单表、不调用真实下单通道、不弹出真实客户端。
        </span>
      </div>

      <nav class="drill-steps">
        <button
          v-for="s in STEPS"
          :key="s.n"
          class="drill-step-btn"
          :class="{ active: step === s.n, done: step > s.n }"
          @click="step = s.n"
        >
          <i>{{ String(s.n).padStart(2, '0') }}</i>
          <span><b>{{ s.title }}</b><small>{{ s.sub }}</small></span>
        </button>
      </nav>

      <main class="drill-body">
        <div v-if="loading && !data" class="drill-empty">正在读取真实链路留档与 30 分钟缓存…</div>
        <div v-else-if="error" class="drill-error">{{ error }}</div>

        <template v-else-if="data">
          <!-- 00 总览 -->
          <section v-if="step === 0" class="drill-section">
            <!-- 口径档位：放在最前面——它是理解其它步骤的前提 -->
            <div class="drill-section-head">
              <div>
                <h3>先看口径：严格 / 宽松 / 文档三档</h3>
                <p>
                  同一套判据，区别只在「哪些条件参与筛选」。当前生效：
                  <b>{{ profile?.entry_profile_label || '—' }}</b>。
                  文档口径（doc）六道入场闸全开，仅关闭威科夫≥2 与均线≥5，复现投资纪律 v1.0 选股。
                  切换只影响新信号；已在途的草稿 / 已批准单仍按建单时口径执行。
                </p>
              </div>
              <span class="badge" :class="profile?.entry_profile === 'loose' ? 'badge-red' : 'badge-green'">
                {{ profile?.entry_profile_label || '—' }}
              </span>
            </div>

            <div v-if="profile" class="table-wrap">
              <table>
                <thead>
                  <tr><th>筛选条件</th><th>严格口径</th><th>宽松口径</th><th>文档口径</th></tr>
                </thead>
                <tbody>
                  <tr v-for="g in gateCompare" :key="g.label">
                    <td>{{ g.label }}</td>
                    <td>{{ g.strict ? '参与（不满足不买）' : '不参与' }}</td>
                    <td>{{ g.loose ? '参与（不满足不买）' : '不参与' }}</td>
                    <td>{{ g.doc ? '参与（不满足不买）' : '不参与' }}</td>
                  </tr>
                  <tr>
                    <td>时间止损 / 假突破减半</td>
                    <td>开启</td>
                    <td>关闭（可在配置里单独打开）</td>
                    <td>开启</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <div v-if="profile?.in_flight?.count" class="drill-callout drill-callout-warn">
              <b>{{ profile.in_flight.count }} 张单仍按旧口径</b>：这些草稿 / 已批准单继续按建单时
              的档位走完，切换不影响它们。
            </div>
            <div v-else-if="profile?.in_flight?.known === false" class="drill-callout">
              <b>在途单口径未能统计：</b>{{ profile.in_flight.reason || '读取失败' }}。
              这不代表没有在途单；切换前请先在实盘页核对草稿 / 已批准单。
            </div>
            <div v-if="profile?.note" class="drill-callout">
              <b>宽松档不是「关掉风控」：</b>{{ profile.note }}
            </div>
            <p class="drill-footnote">
              三档共用的数值口径不变：单日最多新开 2 只、同时最多持有 6 只、四档仓位、
              单笔风险 ≤0.6%、月回撤 5% 触发暂停/清仓；严格档与文档档另外要求结构目标位——
              第一目标 ≥1.5R（③档 ≥2.0R）且第二目标 ≥2.5R 才建仓
              （宽松档不拦，但目标位与实际 R 仍照常计算留档）。
            </p>
            <p v-if="profile?.hold?.length" class="drill-footnote">
              当前两个减半开关：{{ profile.hold.map(h => `${h.label}：${h.enabled ? '开' : '关'}${h.explicit ? '（单独设置）' : '（跟随档位）'}`).join('；') }}
            </p>

            <h4 class="drill-subtitle">规则速查：每一步看什么、怎样才往下走、不满足会怎样</h4>
            <div class="drill-excluded-grid">
              <div v-for="r in RULES" :key="r.title" class="drill-card">
                <div class="drill-card-head"><b>{{ r.title }}</b></div>
                <ul class="drill-rule-list">
                  <li v-for="(l, i) in r.lines" :key="i">{{ l }}</li>
                </ul>
              </div>
            </div>

            <div class="drill-hero">
              <div>
                <span class="badge badge-gray">流程演示 + 使用教程</span>
                <h3>整套逻辑只有三步：选票 → 盘中判定 → 下单</h3>
                <p>
                  每一步都给出「这一步在做什么、判据是什么、当前数据是什么、为什么进 / 不出局」。
                  数据全部来自真实留档；取不到的步骤会明确写「该步无数据」，不补假数据。
                </p>
              </div>
              <div class="drill-hero-tag">
                <span>数据日期</span>
                <b>{{ data.selection_day }}</b>
                <small>选票链路样本</small>
              </div>
            </div>

            <div class="drill-flow">
              <div class="drill-flow-card">
                <i>STEP 1</i>
                <h4>收盘后选票</h4>
                <p>全市场快照 → 流动性 / 风险剔除 → 补日 K 与 30 分钟 K → 缠论买点 → 三步法出池。</p>
                <span class="drill-time">D 日 15:00 之后</span>
              </div>
              <div class="drill-flow-arrow">→</div>
              <div class="drill-flow-card">
                <i>STEP 2</i>
                <h4>次日逐根判定</h4>
                <p>10:00–15:00 共 8 根 30 分钟 bar，逐根看底分型 + MACD 金叉；14:30 是最后可交易根。</p>
                <span class="drill-time">D+1 日 10:00–14:30</span>
              </div>
              <div class="drill-flow-arrow">→</div>
              <div class="drill-flow-card">
                <i>STEP 3</i>
                <h4>命中后下单</h4>
                <p>按 1.2 纪律算仓位 / 股数，14:30 收线价 +1 tick 定价；人工审批或自动交易。</p>
                <span class="drill-time">D+1 日 14:30–14:50</span>
              </div>
            </div>

            <div class="drill-note">
              <b>样本说明</b>
              <p>{{ data.samples_note }}</p>
              <p v-if="data.judgment.hit.fallback_note" class="drill-note-warn">
                判定样本：{{ data.judgment.hit.fallback_note }}
              </p>
            </div>

            <div class="drill-actions">
              <button class="btn btn-primary" @click="step = 1">开始第一步：选票 →</button>
            </div>
          </section>

          <!-- 01 选票 -->
          <section v-else-if="step === 1" class="drill-section">
            <div class="drill-section-head">
              <div>
                <h3>第一步：收盘后选票</h3>
                <p>先看全市场漏斗，再看每一步为什么筛掉这些票。</p>
              </div>
              <span class="badge badge-blue">{{ pool?.day }}</span>
            </div>

            <div v-if="!pool?.available" class="drill-empty">
              {{ pool?.error || '该日没有全市场链路留档，该步无数据。' }}
            </div>
            <template v-else>
              <div class="drill-funnel">
                <div v-for="(f, idx) in funnel" :key="f.label" class="drill-funnel-item">
                  <span>{{ f.label }}</span>
                  <b>{{ fmtInt(f.value) }}</b>
                  <small>{{ f.hint }}</small>
                  <em v-if="idx < funnel.length - 1">→</em>
                </div>
              </div>

              <div v-if="pool.note" class="drill-callout">{{ pool.note }}</div>
              <div v-if="pool.notes?.length" class="drill-callout drill-callout-warn">
                <b>数据缺口与口径提示：</b>
                <ul class="drill-notes">
                  <li v-for="(n, i) in pool.notes" :key="i">{{ n }}</li>
                </ul>
                <p class="drill-notes-foot">
                  30 分钟缺根 / 池内未覆盖的票在 14:30 会标 stale（缺根≠无信号），修好前不建单。
                </p>
              </div>

              <h4 class="drill-subtitle">链路每一段做了什么</h4>
              <div class="drill-stage-list">
                <div v-for="s in pool.stages" :key="s.key" class="drill-stage">
                  <div class="drill-stage-title">
                    <b>{{ s.label }}</b>
                    <span v-if="s.error" class="badge badge-red">失败</span>
                    <span v-else class="badge badge-gray">{{ fmtNum(s.elapsed_s, 3) }}s</span>
                  </div>
                  <p>{{ s.why }}</p>
                  <div class="drill-stage-nums">
                    <span>进 <b>{{ fmtInt(s.in) }}</b></span>
                    <span>出 <b>{{ fmtInt(s.out) }}</b></span>
                    <span>剔除 <b>{{ fmtInt(s.dropped) }}</b></span>
                    <span v-if="s.failed != null">失败 <b>{{ fmtInt(s.failed) }}</b></span>
                  </div>
                  <p v-if="s.error" class="drill-inline-error">{{ s.error }}</p>
                </div>
              </div>
              <p class="drill-footnote">
                进 = 进入该阶段的只数，出 = 通过只数，剔除 = 两者之差；失败 = 该阶段逐只失败数
                （补日 K / 补 30 分钟 K 最常见），耗时 = 该阶段真实秒数。
                出池为 0 通常是三步法没票，不是故障。
              </p>

              <h4 class="drill-subtitle">被剔除的票与原因</h4>
              <div class="drill-excluded-grid">
                <div class="drill-card">
                  <div class="drill-card-head">
                    <b>三步法剔除</b>
                    <span class="badge badge-gray">{{ fmtInt(excluded?.counts.gate_failed) }} 只</span>
                  </div>
                  <p class="drill-card-hint">
                    买点成立，但未过三步法闸：威科夫≥2、均线≥5，以及六道入场闸
                    （周线↑ / 成交额&gt;0.8 亿 / 结构目标 R / 市场宽度 / 成长股禁买线 / 同板块≤2）；
                    具体原因以表格逐票为准。
                  </p>
                  <div v-if="excluded?.gate.length" class="table-wrap">
                    <table>
                      <thead><tr><th>代码</th><th>名称</th><th>原因</th></tr></thead>
                      <tbody>
                        <tr v-for="x in excluded.gate" :key="x.code">
                          <td class="num">{{ x.code }}</td>
                          <td>{{ x.name || '—' }}</td>
                          <td class="drill-reason">{{ x.reason || '—' }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                  <div v-else class="drill-empty-sm">没有三步法剔除票。</div>
                </div>

                <div class="drill-card">
                  <div class="drill-card-head">
                    <b>流动性剔除</b>
                    <span class="badge badge-gray">
                      {{ excluded?.counts.liquidity_dropped == null ? '—' : fmtInt(excluded.counts.liquidity_dropped) + ' 只' }}
                    </span>
                  </div>
                  <p class="drill-card-hint">市值、换手率、近 20 日均额不达标；先保证买得进、卖得出。</p>
                  <div v-if="excluded?.liquidity.length" class="table-wrap">
                    <table>
                      <thead><tr><th>代码</th><th>名称</th><th>原因</th></tr></thead>
                      <tbody>
                        <tr v-for="x in excluded.liquidity" :key="x.code">
                          <td class="num">{{ x.code }}</td>
                          <td>{{ x.name || '—' }}</td>
                          <td class="drill-reason">{{ x.reason || '—' }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                  <div v-else class="drill-empty-sm">{{ excluded?.detail_available ? '没有流动性剔除票。' : '该日无逐票明细。' }}</div>
                </div>

                <div class="drill-card">
                  <div class="drill-card-head">
                    <b>风险剔除</b>
                    <span class="badge badge-gray">
                      {{ excluded?.counts.risk_dropped == null ? '—' : fmtInt(excluded.counts.risk_dropped) + ' 只' }}
                    </span>
                  </div>
                  <p class="drill-card-hint">妖股 / 暴雷判据命中；这类票即使结构好看也不碰。</p>
                  <div v-if="excluded?.risk.length" class="table-wrap">
                    <table>
                      <thead><tr><th>代码</th><th>名称</th><th>原因</th></tr></thead>
                      <tbody>
                        <tr v-for="x in excluded.risk" :key="x.code">
                          <td class="num">{{ x.code }}</td>
                          <td>{{ x.name || '—' }}</td>
                          <td class="drill-reason">{{ x.reason || '—' }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                  <div v-else class="drill-empty-sm">{{ excluded?.detail_available ? '没有风险剔除票。' : '该日无逐票明细。' }}</div>
                </div>
              </div>
              <p class="drill-footnote">{{ excluded?.note }}</p>
              <p class="drill-footnote">
                数据来源：{{ pool.source }}<span v-if="pool.built_at"> · 生成于 {{ pool.built_at }}</span>
              </p>

              <div class="drill-actions">
                <button class="btn" @click="step = 0">← 返回总览</button>
                <button class="btn btn-primary" @click="step = 2">下一步：逐根判定 →</button>
              </div>
            </template>
          </section>

          <!-- 02 逐根判定 -->
          <section v-else-if="step === 2" class="drill-section">
            <div class="drill-section-head">
              <div>
                <h3>第二步：次日 8 根 30 分钟 bar 逐根判定</h3>
                <p v-if="isAnyBar">10:00–14:30 任一根成立即算确认（首根只留档；成交仍在 14:31–14:50）；15:00 只留档，不能拿来交易。</p>
                <p v-else>只有 14:30 这根是最终建单依据；15:00 只留档，不能拿来交易。</p>
              </div>
              <div class="drill-seg">
                <button
                  class="drill-seg-btn"
                  :class="{ active: activeJudge === 'hit' }"
                  @click="activeJudge = 'hit'"
                >命中示例</button>
                <button
                  class="drill-seg-btn"
                  :class="{ active: activeJudge === 'miss' }"
                  @click="activeJudge = 'miss'"
                >未命中示例</button>
              </div>
            </div>

            <div v-if="!judge?.available" class="drill-empty">
              {{ judge?.error || '该示例没有 8 根 30 分钟数据，该步无数据。' }}
            </div>
            <template v-else>
              <div class="drill-judge-head">
                <div>
                  <b class="drill-code">{{ judge.code }}</b>
                  <span>{{ judge.name || '—' }}</span>
                  <span class="badge badge-gray">{{ judge.day }}</span>
                  <span v-if="judge.hit" class="badge badge-green">
                    {{ isAnyBar ? `${judge.confirm_bar || '14:30'} 成立` : '14:30 命中' }}
                  </span>
                  <span v-else class="badge badge-red">
                    {{ isAnyBar ? '10:00–14:30 均未成立' : '14:30 未命中' }}
                  </span>
                </div>
                <p v-if="judge.fallback_note" class="drill-note-warn">{{ judge.fallback_note }}</p>
              </div>

              <div class="drill-criteria">
                <span><b>底分型</b> 这根低点比左右两根都低，说明下跌动能衰竭。</span>
                <span><b>MACD 金叉</b> 30 分钟短周期动能转强。</span>
                <span><b>量能影子</b> 只留档、不参与判定；看确认根是否放量收阳。</span>
                <span><b>stale</b> 该根缺失就标 stale，绝不拿上一根顶替。</span>
              </div>

              <div class="table-wrap drill-bar-table">
                <table>
                  <thead>
                    <tr>
                      <th>bar</th><th class="num">收盘</th><th class="num">涨跌</th>
                      <th>底分型</th><th>MACD</th><th class="num">量比</th>
                      <th>量能影子</th><th>结论</th><th>来源</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="b in judge.bars"
                      :key="b.bar"
                      class="drill-bar-row"
                      :class="{
                        'is-1430': b.bar === '14:30',
                        'is-hit': b.entry_ok && b.tradable,
                        'is-archive': !b.tradable,
                        'is-open': expandedBar === b.bar,
                      }"
                      @click="expandedBar = expandedBar === b.bar ? '' : b.bar"
                    >
                      <td><b>{{ b.label }}</b><small v-if="!b.tradable" class="drill-tag">只留档</small></td>
                      <td class="num">{{ fmtNum(b.close) }}</td>
                      <td class="num" :class="Number(b.pct_change) >= 0 ? 'drill-up' : 'drill-down'">
                        {{ fmtPct(Number(b.pct_change) / 100, 2, true) }}
                      </td>
                      <td>{{ boolText(b.bottom_fractal, '成立', '未成立') }}</td>
                      <td>{{ boolText(b.macd_golden_cross, '金叉', '未金叉') }}</td>
                      <td class="num">{{ fmtNum(b.volume_ratio, 3) }}</td>
                      <td>
                        <span v-if="b.volume_pass === true" class="badge badge-green">配合</span>
                        <span v-else-if="b.volume_pass === false" class="badge badge-gray">不配合</span>
                        <span v-else class="badge badge-gray">—</span>
                      </td>
                      <td>
                        <span v-if="b.entry_ok && b.tradable" class="badge badge-green">触发</span>
                        <span v-else-if="b.stale" class="badge badge-red">缺根</span>
                        <span v-else class="badge badge-gray">不进</span>
                      </td>
                      <td class="drill-source">{{ b.source }}</td>
                    </tr>
                    <tr v-if="expandedBar" class="drill-bar-detail">
                      <td colspan="9">
                        <template v-for="b in judge.bars.filter(x => x.bar === expandedBar)" :key="b.bar">
                          <b>{{ b.label }}：</b>{{ b.why }}
                          <span class="drill-detail-sep">|</span>
                          开 {{ fmtNum(b.open) }} / 高 {{ fmtNum(b.high) }} /
                          低 {{ fmtNum(b.low) }} / 收 {{ fmtNum(b.close) }} / 量 {{ fmtInt(b.volume) }}
                          <template v-if="b.reason"><span class="drill-detail-sep">|</span>未触发原因：{{ b.reason }}</template>
                          <template v-if="b.detail"><span class="drill-detail-sep">|</span>判定记录：{{ b.detail }}</template>
                          <template v-if="b.saved_at"><span class="drill-detail-sep">|</span>留档时间：{{ b.saved_at }}</template>
                        </template>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div v-if="isAnyBar && judge.hit" class="drill-callout drill-callout-ok">
                {{ judge.confirm_bar }} 这根成立（当前口径：{{ judge.confirm_mode_label }}），
                进入 14:30–14:50 下单窗口。
              </div>
              <div v-else-if="isAnyBar" class="drill-callout drill-callout-warn">
                10:00–14:30 没有一根同时满足底分型 + MACD 金叉，今天不建单。
              </div>
              <div v-else-if="!judge.hit && judge.first_signal_bar" class="drill-callout drill-callout-warn">
                {{ judge.first_signal_bar }} 这根曾经触发过，但 14:30 没有再次确认。
                按 14:30 决策口径，今天不建单——这就是「为什么不进」。
              </div>
              <div v-else-if="judge.hit" class="drill-callout drill-callout-ok">
                14:30 收线根同时满足底分型 + MACD 金叉，进入 14:30–14:50 下单窗口。
                （000596 未通过当日三步法，本样本只演示「如果命中」的判定与下单口径。）
              </div>
              <div v-else class="drill-callout">14:30 未命中，流程止步，今天不产生命令单。</div>
              <p class="drill-footnote">
                判定来源：{{ judge.source }} · 样本日 {{ judge.day }}（{{ judge.code }}）
                · 确认口径：{{ judge.confirm_mode_label }}
              </p>

              <div class="drill-actions">
                <button class="btn" @click="step = 1">← 上一步</button>
                <button class="btn btn-primary" @click="step = 3">下一步：算仓位与价格 →</button>
              </div>
            </template>
          </section>

          <!-- 03 仓位与价格 -->
          <section v-else-if="step === 3" class="drill-section">
            <div class="drill-section-head">
              <div>
                <h3>第三步：14:30 命中后，算仓位 / 股数 / 委托价</h3>
                <p>仓位由 1.2 纪律按 ATR 分档决定；委托价用 14:30 收线根 +1 tick，并受涨跌停与价格笼子夹取。</p>
              </div>
              <div class="drill-asset">
                <label>演练总资产
                  <input v-model.number="totalAsset" type="number" min="10000" step="10000">
                </label>
                <button class="btn btn-sm" :disabled="loading" @click="load">
                  {{ loading ? '重算中…' : '按此资产重算' }}
                </button>
              </div>
            </div>

            <div v-if="!data.sizing.available" class="drill-empty">
              {{ data.sizing.error || '该样本无法计算仓位，该步无数据。' }}
            </div>
            <template v-else>
              <div class="drill-metrics">
                <div class="drill-metric">
                  <span>档位</span><b>{{ data.sizing.computed?.tier || '—' }}</b>
                  <small>ATR {{ fmtPct(data.sizing.computed?.atr_pct) }}</small>
                </div>
                <div class="drill-metric">
                  <span>单票仓位</span><b>{{ fmtPct(data.sizing.computed?.position_ratio, 1) }}</b>
                  <small>单笔风险 {{ fmtPct(data.sizing.computed?.trade_risk, 3) }}</small>
                </div>
                <div class="drill-metric">
                  <span>股数</span><b>{{ fmtInt(data.sizing.computed?.quantity) }}</b>
                  <small>原始 {{ fmtNum(data.sizing.computed?.raw_qty) }} → 整手向下取</small>
                </div>
                <div class="drill-metric">
                  <span>止损</span><b>{{ fmtNum(data.sizing.computed?.clipped_stop, 3) }}</b>
                  <small>{{ fmtPct(data.sizing.computed?.stop_pct) }}（clamp 后）</small>
                </div>
                <div class="drill-metric">
                  <span>入场价</span><b>{{ fmtNum(data.sizing.entry_price) }}</b>
                  <small>14:30 收线价</small>
                </div>
                <div class="drill-metric">
                  <span>总资产</span><b>{{ fmtMoney(data.sizing.total_asset) }}</b>
                  <small>演练输入</small>
                </div>
              </div>

              <div class="drill-formula">{{ data.sizing.formula }}</div>
              <p class="drill-footnote">
                仓位来源：缠论纪律闸（组合级仓位与风险约束）；
                行情来自 {{ data.sizing.day }} 的 30 分钟与日线缓存。
              </p>
              <div class="drill-callout">
                <b>演练输入说明：</b>本次演示把月度回撤按 0、无历史成交与在途持仓计入，
                因此组合级闸（月回撤暂停/清仓、持仓只数上限、当日新开频率）不参与本次演示；
                真实建单会按当日净值曲线与真实持仓逐项复核。
              </div>
              <p class="drill-footnote">
                止损结构位：{{ data.sizing.struct_stop_source }}；本次结构位 {{ fmtNum(data.sizing.struct_stop) }}，
                ATR14 {{ fmtNum(data.sizing.atr, 3) }}，最终由缠论纪律闸夹取为 {{ fmtNum(data.sizing.computed?.clipped_stop) }}。
              </p>
              <div class="drill-callout">
                <b>止损与 0.6% 单笔风险同一口径：</b>止损价先被 ATR 与档位上限夹取，
                单笔风险上限 0.6% 用的就是这条夹取后的真实幅度，与实盘真正触发止损时完全一致。
                ATR 无法计算时不出池、不开新仓。
              </div>

              <h4 class="drill-subtitle">委托价怎么来</h4>
              <div v-if="!data.pricing.available" class="drill-empty">
                {{ data.pricing.error || '该样本无法计算委托价，该步无数据。' }}
              </div>
              <template v-else>
                <div class="drill-price-chain">
                  <div><span>14:30 收线</span><b>{{ fmtNum(data.pricing.basis_price) }}</b></div>
                  <i>+{{ fmtNum(data.pricing.tick, 2) }} tick</i>
                  <div><span>原始挂价</span><b>{{ fmtNum(data.pricing.raw_price) }}</b></div>
                  <i>→ 涨跌停 / 笼子夹取</i>
                  <div class="drill-price-final"><span>最终委托价</span><b>{{ fmtNum(data.pricing.final_price) }}</b></div>
                </div>

                <div class="drill-price-bounds">
                  <div class="drill-bound">
                    <span>涨停</span><b>{{ fmtNum(data.pricing.limit?.up) }}</b>
                    <small>昨收 {{ fmtNum(data.pricing.limit?.prev_close) }}</small>
                  </div>
                  <div class="drill-bound">
                    <span>跌停</span><b>{{ fmtNum(data.pricing.limit?.down) }}</b>
                    <small>买价不追涨停</small>
                  </div>
                  <div class="drill-bound">
                    <span>笼子上界</span><b>{{ fmtNum(data.pricing.cage?.upper) }}</b>
                    <small>{{ data.pricing.cage?.supported ? `基准 14:30 收线 × (1+${fmtPct(data.pricing.cage?.ratio, 0)})` : (data.pricing.cage?.reason || '未配置') }}</small>
                  </div>
                  <div class="drill-bound">
                    <span>占用资金</span><b>{{ fmtMoney(data.pricing.amount) }}</b>
                    <small>占总资产 {{ fmtPct(data.pricing.position_pct) }}</small>
                  </div>
                </div>

                <div v-if="data.pricing.clamps.length" class="drill-callout drill-callout-warn">
                  <b>本次触发夹取：</b>
                  <span v-for="(c, i) in data.pricing.clamps" :key="i">
                    {{ CLAMP_KIND_LABEL[c.kind] || c.kind }} {{ fmtNum(c.from) }} → {{ fmtNum(c.to) }}<span v-if="i < data.pricing.clamps.length - 1">；</span>
                  </span>
                </div>
                <div v-else class="drill-callout">
                  本次没有触发夹取：挂价 {{ fmtNum(data.pricing.raw_price) }} 距涨停
                  {{ fmtNum(data.pricing.limit?.up) }}、笼子上界 {{ fmtNum(data.pricing.cage?.upper) }} 都还有空间。
                </div>
                <p class="drill-footnote">{{ data.pricing.note }}</p>
              </template>

              <div v-if="data.reference_sheet" class="drill-reference">
                <b>真实命令单对照</b>
                <p>
                  命令单 #{{ data.reference_sheet.sheet_id }}（{{ data.reference_sheet.code }}
                  {{ data.reference_sheet.name }}，{{ data.reference_sheet.trade_date }}）用同一套 1.2 纪律
                  算出 {{ data.reference_sheet.quantity }} 股 / 仓位
                  {{ fmtPct(data.reference_sheet.position_ratio, 1) }}。本页算法与实盘留档一致。
                </p>
              </div>

              <div class="drill-actions">
                <button class="btn" @click="step = 2">← 上一步</button>
                <button class="btn btn-primary" @click="step = 4">下一步：看下单两条路 →</button>
              </div>
            </template>
          </section>

          <!-- 04 下单 -->
          <section v-else-if="step === 4" class="drill-section">
            <div class="drill-section-head">
              <div>
                <h3>第四步：下单的两条路</h3>
                <p>人工审批与自动交易走同一套纪律和同一个 14:30–14:50 窗口，区别只在「谁点发送」。</p>
              </div>
              <div class="drill-seg">
                <button class="drill-seg-btn" :class="{ active: routeMode === 'manual' }" @click="setRoute('manual')">人工审批后执行</button>
                <button class="drill-seg-btn" :class="{ active: routeMode === 'auto' }" @click="setRoute('auto')">自动交易</button>
              </div>
            </div>

            <div class="drill-callout drill-callout-warn">
              教学样本：{{ data.routing.mock.code }} 未通过当日三步法，真实系统不会为它建单；
              下面用真实行情 + 真实纪律计算演示「如果命中，单是怎么发出去的」，全程不驱动真实客户端。
            </div>

            <div class="drill-route">
              <div class="drill-route-steps">
                <div
                  v-for="(s, i) in routeSteps"
                  :key="i"
                  class="drill-route-step"
                  :class="{ active: i === routeStepIndex, done: i < routeStepIndex }"
                >
                  <i>{{ i + 1 }}</i>
                  <span>{{ s }}</span>
                </div>
              </div>

              <div class="drill-route-side">
                <div class="drill-callout">
                  <b>两条路的区别：</b>{{ data.routing.difference }}
                </div>
                <div class="drill-callout">
                  <b>时间窗口：</b>{{ data.routing.window }}。
                  14:50 起：草稿 / 已批准单作废，待发送残留行撤掉；
                  已报在途只停止追价，15:00 后冻结为「窗口外待次日处理」，不等同于撤单。
                </div>

                <div v-if="routeMode === 'manual'" class="drill-action-row">
                  <button v-if="phase === 'draft'" class="btn btn-primary" data-test="drill-confirm" @click="manualConfirm">① 人工确认命令单</button>
                  <button v-else-if="phase === 'approved'" class="btn btn-primary" data-test="drill-execute" @click="manualExecute">② 执行并填单</button>
                  <button v-else-if="phase === 'pending_send'" class="btn" disabled>③ 在下方模拟窗口点『发送』</button>
                  <button v-else-if="phase === 'submitted'" class="btn btn-primary" data-test="drill-claim" @click="claimOrder">④ 认领委托号</button>
                  <button v-else-if="phase === 'claimed'" class="btn btn-primary" data-test="drill-fill" @click="fillBack">⑤ 成交回填</button>
                  <button v-else class="btn" @click="resetSim">重新演示</button>
                </div>
                <div v-else class="drill-action-row">
                  <button class="btn btn-primary" data-test="drill-auto" :disabled="autoRunning" @click="runAuto">
                    {{ autoRunning ? '自动演示中…' : '自动走完（模拟）' }}
                  </button>
                  <button class="btn" :disabled="autoRunning" @click="resetSim">重置</button>
                </div>
              </div>
            </div>

            <div class="drill-tdx" :class="{ 'is-live': canSend }">
              <div class="drill-tdx-title">
                <span>交易信号</span>
                <em>模拟界面 · 不驱动真实客户端</em>
              </div>
              <div class="drill-tdx-body">
                <div class="drill-tdx-row"><label>证券代码</label><b>{{ mock?.code || '—' }}</b></div>
                <div class="drill-tdx-row"><label>证券名称</label><b>{{ mock?.name || '—' }}</b></div>
                <div class="drill-tdx-row"><label>买卖方向</label><b>{{ mock?.direction || '—' }}</b></div>
                <div class="drill-tdx-row"><label>委托价格</label><b>{{ fmtNum(mock?.price) }}</b></div>
                <div class="drill-tdx-row"><label>委托数量</label><b>{{ fmtInt(mock?.quantity) }}</b></div>
                <div class="drill-tdx-row"><label>当前状态</label><b class="drill-tdx-status">{{ PHASE_TEXT[phase] }}</b></div>
                <div class="drill-tdx-row"><label>委托编号</label><b>{{ mockOrderRef || '—（发送后认领）' }}</b></div>
              </div>
              <div class="drill-tdx-actions">
                <button class="btn btn-primary drill-send" data-test="drill-send" :disabled="!canSend" @click="mockSend">发送</button>
                <button class="btn" disabled>撤单（模拟不执行）</button>
                <span class="drill-tdx-hint">
                  点『发送』只推进前端状态：待发送 → 已发送 → 认领 → 成交回填。
                </span>
              </div>
            </div>

            <div class="drill-callout">
              <b>弹窗三种情况分别怎么处理：</b>
              窗口不存在（客户端刚重启、还没打开「交易信号」）→ 允许推送，由本次下单触发创建窗口，
              再等窗口与 CEF 渲染就绪；等待超时不猜坐标，命令单保持「已批准」并回报原因；
              窗口是空壳（找不到「交易信号」列表或没有 CEF 渲染）→ 拒绝推送并写审计，不猜坐标；
              窗口就绪 → 填单后停在「待发送」，等人点『发送』（默认不自动点）。
              推送后等窗口超时或点不到 → 记一条失败审计；已填单的仍为「待发送」，14:50 撤掉未发送的残留行。
            </div>

            <div class="drill-log">
              <div class="drill-log-head"><b>演练日志</b><span>仅前端内存，刷新即清空</span></div>
              <ul>
                <li v-if="!simLog.length" class="drill-log-empty">还没有操作。按上面的按钮走一遍。</li>
                <li v-for="(l, i) in simLog" :key="i">{{ l }}</li>
              </ul>
            </div>

            <div class="drill-isolation">
              <b>隔离说明</b>
              <p>{{ data.isolation.note }}</p>
              <p class="drill-footnote">
                写库清单：{{ data.isolation.writes.length ? data.isolation.writes.join('、') : '无' }}；
                真实调用清单：{{ data.isolation.live_calls.length ? data.isolation.live_calls.join('、') : '无' }}。
              </p>
            </div>

            <div class="drill-actions">
              <button class="btn" @click="step = 3">← 上一步</button>
              <button class="btn" @click="step = 0">回到总览</button>
            </div>
          </section>
        </template>
      </main>

      <footer class="drill-foot">
        <span>{{ data?.disclaimer || '演练模式 · 不产生真实交易' }}</span>
        <span v-if="data">
          样本：选票 {{ data.selection_day }} · 判定 {{ data.judgment.hit.day }}（{{ data.judgment.hit.code }}）
          · 仓位/价格 {{ data.sizing.day }}（{{ data.sizing.code }}）
        </span>
      </footer>
    </div>
  </div>
</template>

<style scoped>
.drill-overlay {
  position: fixed; inset: 0; z-index: 1200;
  background: var(--overlay);
  display: flex; align-items: stretch; justify-content: center;
}
.drill-panel {
  width: min(1180px, 100%);
  margin: 16px;
  background: var(--bg);
  border: 1px solid var(--line-strong);
  border-radius: 10px;
  box-shadow: var(--shadow-pop, 0 18px 60px rgba(0,0,0,.25));
  display: flex; flex-direction: column; overflow: hidden;
}
.drill-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 16px;
  padding: 16px 20px 12px; border-bottom: 1px solid var(--line);
  background: var(--card-bg);
}
.drill-kicker { font-size: 11px; letter-spacing: .14em; color: var(--ink-soft); text-transform: uppercase; }
.drill-title h2 { margin: 4px 0 0; font-size: 20px; letter-spacing: .02em; }
.drill-head-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.drill-date { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--ink-soft); }
.drill-date input {
  padding: 5px 8px; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--card-bg); color: var(--ink); font-size: 12px;
}
.drill-close { border-color: var(--line); }
.drill-banner {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 9px 20px; background: var(--warn-wash);
  border-bottom: 1px solid var(--warn); color: var(--ink); font-size: 12.5px;
}
.drill-banner b { color: var(--warn); letter-spacing: .04em; }
.drill-banner span { color: var(--ink-soft); }
.drill-steps {
  display: flex; gap: 4px; padding: 8px 14px; overflow-x: auto;
  border-bottom: 1px solid var(--line); background: var(--card-bg);
}
.drill-step-btn {
  display: flex; align-items: center; gap: 8px; padding: 7px 12px;
  border: 1px solid transparent; border-radius: var(--radius);
  background: transparent; color: var(--ink-soft); cursor: pointer; white-space: nowrap;
  font-family: inherit; text-align: left;
}
.drill-step-btn i { font-style: normal; font-size: 11px; color: var(--ink-faint); }
.drill-step-btn span { display: flex; flex-direction: column; gap: 1px; }
.drill-step-btn b { font-size: 12.5px; font-weight: 600; color: inherit; }
.drill-step-btn small { font-size: 10.5px; color: var(--ink-faint); }
.drill-step-btn:hover { background: var(--hover-bg); }
.drill-step-btn.active { border-color: var(--accent); background: var(--accent-light); color: var(--ink); }
.drill-step-btn.done i { color: var(--green); }
.drill-body { flex: 1; overflow: auto; padding: 18px 20px 24px; }
.drill-section { max-width: 1080px; margin: 0 auto; }
.drill-section-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 14px;
  margin-bottom: 14px; flex-wrap: wrap;
}
.drill-section-head h3 { margin: 0 0 4px; font-size: 16px; }
.drill-section-head p { margin: 0; color: var(--ink-soft); font-size: 12.5px; line-height: 1.6; }
.drill-empty {
  padding: 28px 20px; text-align: center; color: var(--ink-soft);
  border: 1px dashed var(--line); border-radius: var(--radius); background: var(--card-bg);
}
.drill-empty-sm { padding: 16px 8px; color: var(--ink-soft); font-size: 12px; }
.drill-error {
  padding: 12px 14px; color: var(--red); background: var(--red-wash);
  border: 1px solid var(--red); border-radius: var(--radius); font-size: 12.5px;
}
.drill-hero {
  display: flex; justify-content: space-between; gap: 20px; padding: 18px;
  background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius);
}
.drill-hero h3 { margin: 10px 0 8px; font-size: 18px; }
.drill-hero p { margin: 0; color: var(--ink-soft); font-size: 12.5px; line-height: 1.7; max-width: 720px; }
.drill-hero-tag {
  min-width: 150px; padding: 12px; text-align: center;
  border: 1px solid var(--line); border-radius: var(--radius); background: var(--bg-soft);
}
.drill-hero-tag span { display: block; font-size: 11px; color: var(--ink-soft); }
.drill-hero-tag b { display: block; margin: 4px 0; font-size: 18px; font-variant-numeric: tabular-nums; }
.drill-hero-tag small { color: var(--ink-faint); font-size: 10.5px; }
.drill-flow { display: flex; align-items: stretch; gap: 10px; margin: 16px 0; }
.drill-flow-card {
  flex: 1; padding: 14px; background: var(--card-bg);
  border: 1px solid var(--border); border-radius: var(--radius);
}
.drill-flow-card i { font-style: normal; font-size: 10.5px; letter-spacing: .12em; color: var(--accent); }
.drill-flow-card h4 { margin: 6px 0 6px; font-size: 14px; }
.drill-flow-card p { margin: 0 0 10px; color: var(--ink-soft); font-size: 12px; line-height: 1.6; }
.drill-time { display: inline-block; padding: 2px 8px; border-radius: 99px;
  background: var(--accent-light); color: var(--accent); font-size: 10.5px; }
.drill-flow-arrow { align-self: center; color: var(--ink-faint); font-size: 18px; }
.drill-note {
  padding: 12px 14px; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--bg-soft); font-size: 12px; line-height: 1.65; color: var(--ink-soft);
}
.drill-note b { color: var(--ink); }
.drill-note p { margin: 4px 0 0; }
.drill-note-warn { color: var(--warn) !important; }
.drill-actions { display: flex; gap: 10px; justify-content: flex-end; margin-top: 18px; flex-wrap: wrap; }
.drill-funnel { display: flex; align-items: stretch; gap: 5px; margin-bottom: 12px; }
.drill-funnel-item {
  position: relative; flex: 1; min-width: 0; padding: 10px 9px;
  background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius);
  text-align: center;
}
.drill-funnel-item span { display: block; font-size: 10.5px; color: var(--ink-soft); white-space: nowrap; }
.drill-funnel-item b { display: block; margin: 3px 0; font-size: 18px; font-variant-numeric: tabular-nums; }
.drill-funnel-item small { display: block; font-size: 10px; color: var(--ink-faint); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.drill-funnel-item em { position: absolute; right: -8px; top: 50%; transform: translateY(-50%);
  font-style: normal; color: var(--ink-faint); z-index: 1; }
.drill-callout {
  padding: 9px 12px; margin: 10px 0; font-size: 12px; line-height: 1.65;
  border: 1px solid var(--line); border-radius: var(--radius); background: var(--bg-soft); color: var(--ink-soft);
}
.drill-callout b { color: var(--ink); }
.drill-callout-ok { border-color: var(--green); background: var(--green-wash); color: var(--ink); }
.drill-callout-warn { border-color: var(--warn); background: var(--warn-wash); color: var(--ink); }
.drill-subtitle { margin: 18px 0 8px; font-size: 13.5px; }
.drill-stage-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; }
.drill-stage { padding: 11px 12px; background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); }
.drill-stage-title { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.drill-stage p { margin: 5px 0 0; color: var(--ink-soft); font-size: 11.5px; line-height: 1.55; }
.drill-stage-nums { display: flex; flex-wrap: wrap; gap: 4px 12px; margin-top: 7px; font-size: 11px; color: var(--ink-faint); }
.drill-stage-nums b { color: var(--ink); font-variant-numeric: tabular-nums; }
.drill-inline-error { color: var(--red) !important; }
.drill-excluded-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 12px; }
.drill-card { background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); padding: 11px 12px; overflow: hidden; }
.drill-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.drill-card-hint { margin: 4px 0 8px; font-size: 11px; color: var(--ink-soft); line-height: 1.5; }
.drill-rule-list { margin: 4px 0 0; padding-left: 16px; font-size: 12px; line-height: 1.65; color: var(--ink-soft); }
.drill-rule-list li { margin: 2px 0; }
.drill-notes { margin: 4px 0 0; padding-left: 16px; font-size: 11.5px; line-height: 1.6; }
.drill-notes li { margin: 2px 0; }
.drill-notes-foot { margin: 6px 0 0; color: var(--warn); }
.drill-reason { max-width: 360px; font-size: 11px; color: var(--ink-soft); line-height: 1.5; }
.drill-footnote { margin: 8px 0 0; font-size: 11px; color: var(--ink-soft); line-height: 1.6; }
.drill-seg { display: inline-flex; border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
.drill-seg-btn {
  padding: 6px 12px; border: 0; background: transparent; color: var(--ink-soft);
  font-size: 12px; cursor: pointer; font-family: inherit;
}
.drill-seg-btn + .drill-seg-btn { border-left: 1px solid var(--line); }
.drill-seg-btn.active { background: var(--accent); color: var(--card-bg); }
.drill-judge-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.drill-judge-head > div { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.drill-code { font-size: 15px; font-variant-numeric: tabular-nums; }
.drill-criteria {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 6px 10px;
  margin-bottom: 10px; padding: 10px 12px; background: var(--card-bg);
  border: 1px solid var(--border); border-radius: var(--radius);
  font-size: 11.5px; color: var(--ink-soft); line-height: 1.55;
}
.drill-criteria b { color: var(--ink); }
.drill-bar-table table { min-width: 900px; }
.drill-bar-row { cursor: pointer; }
.drill-bar-row:hover { background: var(--hover-bg); }
.drill-bar-row.is-1430 td { background: var(--accent-light); }
.drill-bar-row.is-hit td { box-shadow: inset 0 -2px 0 var(--green); }
.drill-bar-row.is-archive td { color: var(--ink-faint); }
.drill-bar-row.is-open td { background: var(--hover-bg); }
.drill-tag { display: inline-block; margin-left: 6px; font-size: 10px; color: var(--ink-faint); }
.drill-source { font-size: 10.5px; color: var(--ink-faint); white-space: nowrap; }
.drill-bar-detail td { background: var(--bg-soft); font-size: 11.5px; color: var(--ink-soft); line-height: 1.7; }
.drill-detail-sep { margin: 0 6px; color: var(--line-strong); }
.drill-up { color: var(--ticker-up); }
.drill-down { color: var(--ticker-down); }
.drill-asset { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.drill-asset label { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--ink-soft); }
.drill-asset input {
  width: 130px; padding: 5px 8px; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--card-bg); color: var(--ink); font-size: 12px; font-variant-numeric: tabular-nums;
}
.drill-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
.drill-metric { padding: 11px 12px; background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); }
.drill-metric span { display: block; font-size: 11px; color: var(--ink-soft); }
.drill-metric b { display: block; margin: 3px 0; font-size: 18px; font-variant-numeric: tabular-nums; }
.drill-metric small { color: var(--ink-faint); font-size: 10.5px; }
.drill-formula {
  margin-top: 10px; padding: 9px 12px; border-left: 3px solid var(--accent);
  background: var(--accent-light); color: var(--ink); font-size: 11.5px; line-height: 1.65;
}
.drill-price-chain {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 12px; background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius);
}
.drill-price-chain div { display: flex; flex-direction: column; gap: 2px; }
.drill-price-chain span { font-size: 10.5px; color: var(--ink-soft); }
.drill-price-chain b { font-size: 17px; font-variant-numeric: tabular-nums; }
.drill-price-chain i { font-style: normal; font-size: 10.5px; color: var(--ink-faint); }
.drill-price-final b { color: var(--green); }
.drill-price-bounds { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; margin-top: 10px; }
.drill-bound { padding: 10px 12px; background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); }
.drill-bound span { display: block; font-size: 11px; color: var(--ink-soft); }
.drill-bound b { display: block; margin: 2px 0; font-size: 16px; font-variant-numeric: tabular-nums; }
.drill-bound small { font-size: 10.5px; color: var(--ink-faint); line-height: 1.4; }
.drill-reference { margin-top: 12px; padding: 10px 12px; border: 1px dashed var(--line); border-radius: var(--radius); font-size: 12px; color: var(--ink-soft); line-height: 1.6; }
.drill-reference b { color: var(--ink); }
.drill-reference p { margin: 4px 0 0; }
.drill-route { display: grid; grid-template-columns: 1.2fr 1fr; gap: 12px; margin-bottom: 12px; }
.drill-route-steps { display: flex; flex-direction: column; gap: 5px; }
.drill-route-step { display: flex; align-items: flex-start; gap: 8px; padding: 7px 10px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--card-bg); font-size: 11.5px; color: var(--ink-soft); }
.drill-route-step i { flex: 0 0 18px; height: 18px; border-radius: 50%; border: 1px solid var(--line); display: inline-flex; align-items: center; justify-content: center; font-style: normal; font-size: 10px; }
.drill-route-step.done { border-color: var(--green); color: var(--ink); }
.drill-route-step.done i { background: var(--green); border-color: var(--green); color: var(--card-bg); }
.drill-route-step.active { border-color: var(--accent); background: var(--accent-light); color: var(--ink); }
.drill-route-step.active i { background: var(--accent); border-color: var(--accent); color: var(--card-bg); }
.drill-route-side { display: flex; flex-direction: column; }
.drill-action-row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: auto; }
.drill-tdx {
  border: 1px solid var(--line-strong); border-radius: 6px; overflow: hidden;
  background: #f7f4ee; color: #1a1a1a; box-shadow: var(--shadow-md);
}
[data-theme="dark"] .drill-tdx { background: #20262c; color: #ece7df; border-color: var(--line); }
.drill-tdx.is-live { border-color: var(--warn); box-shadow: 0 0 0 2px var(--warn-wash); }
.drill-tdx-title {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 6px 10px; background: #2b5c8a; color: #fff; font-size: 12px; font-weight: 600;
}
.drill-tdx-title em { font-style: normal; font-size: 10px; font-weight: 400; opacity: .92; }
.drill-tdx-body { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 0 16px; padding: 8px 12px; }
.drill-tdx-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 5px 0; border-bottom: 1px dotted rgba(0,0,0,.14); font-size: 12px; }
[data-theme="dark"] .drill-tdx-row { border-bottom-color: rgba(255,255,255,.14); }
.drill-tdx-row label { color: inherit; opacity: .68; }
.drill-tdx-row b { font-variant-numeric: tabular-nums; }
.drill-tdx-status { color: var(--orange); }
.drill-tdx-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 8px 12px; border-top: 1px solid rgba(0,0,0,.12); }
[data-theme="dark"] .drill-tdx-actions { border-top-color: rgba(255,255,255,.12); }
.drill-send { min-width: 92px; }
.drill-tdx-hint { font-size: 10.5px; opacity: .68; }
.drill-log { margin-top: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--card-bg); }
.drill-log-head { display: flex; align-items: center; justify-content: space-between; padding: 7px 10px; border-bottom: 1px solid var(--line); font-size: 12px; }
.drill-log-head span { color: var(--ink-faint); font-size: 10.5px; }
.drill-log ul { list-style: none; margin: 0; padding: 6px 10px 8px; max-height: 130px; overflow: auto; }
.drill-log li { padding: 3px 0; font-size: 11px; color: var(--ink-soft); line-height: 1.5; border-bottom: 1px dotted var(--line); }
.drill-log li:last-child { border-bottom: 0; }
.drill-log-empty { color: var(--ink-faint) !important; }
.drill-isolation { margin-top: 12px; padding: 10px 12px; border: 1px solid var(--green); border-radius: var(--radius); background: var(--green-wash); font-size: 12px; line-height: 1.6; }
.drill-isolation b { color: var(--green); }
.drill-isolation p { margin: 4px 0 0; color: var(--ink-soft); }
.drill-foot {
  display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 8px 20px; border-top: 1px solid var(--line); background: var(--card-bg);
  font-size: 10.5px; color: var(--ink-faint);
}
.drill-foot span:first-child { color: var(--warn); font-weight: 600; letter-spacing: .04em; }

@media (max-width: 900px) {
  .drill-panel { margin: 0; border-radius: 0; border-left: 0; border-right: 0; }
  .drill-flow { flex-direction: column; }
  .drill-flow-arrow { align-self: flex-start; padding-left: 14px; }
  .drill-funnel { flex-wrap: wrap; }
  .drill-funnel-item { flex: 1 1 30%; }
  .drill-funnel-item em { display: none; }
  .drill-route { grid-template-columns: 1fr; }
  .drill-hero { flex-direction: column; }
  .drill-head { flex-direction: column; }
}
</style>
