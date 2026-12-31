<script setup lang="ts">
/**
 * 外部信号单工作台：通达信条件预警文件 / 手动粘贴导入。
 *
 * 只读展示 + 显式手动导入：
 * - 来源状态（路径存在、公式名、游标、消费计数、收盘复核是否已跑）；
 * - 今日信号槽（聚合触发次数、是否已注入、注入价、收盘复核结论）；
 * - 今日逐行记录（解析/闸门处置状态 + 拒绝原因 + 关联委托 + 预计股数/资金/名额）；
 * - 粘贴/读取文件的解析预览（逐行给「会不会导入/为什么拒绝」），导入需会话运行。
 *
 * 动态 K 线风险横幅常驻：日线及以上信号盘中可能触发、收盘后条件可能消失；
 * 平台只保留记录 + 告警，不静默撤单、不追价。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  getExternalSignals, getLiveSession, previewExternalSignals, importExternalSignals,
  type ExternalSignalBoard, type ExternalSignalPreview,
  type ExternalSignalRow, type ExternalSignalSizing,
} from '../api/index'
import { tradeTypeLabel, ORDER_STATUS_LABEL } from '../utils/liveEvents'
import { sessionStatusLabel } from '../utils/uiLabels'

const props = defineProps<{
  sessionId: number | null
  sessions: any[]
}>()
const emit = defineEmits<{ (e: 'go-batch-order'): void }>()

const selectedId = ref<number | null>(props.sessionId)
const board = ref<ExternalSignalBoard | null>(null)
const loading = ref(false)
const error = ref('')
/** 会话详情里的 signal_source（链路运行态：enabled/path_exists/公式名/已消费/游标）。
 *  此前后端已返回但前端零引用 —— 运行态不可见，「文件在但一行没被消费」只能靠猜。 */
const runtime = ref<Record<string, any> | null>(null)
/** XB-4：会话详情（外部绑定摘要 + 风控评估周期/退出模式，供绑定区分开展示）。 */
const sessionDetail = ref<Record<string, any> | null>(null)
const bindings = computed(() => {
  const fromBoard = board.value?.bindings
  if (fromBoard && fromBoard.length) return fromBoard
  return (sessionDetail.value?.external_signal?.bindings as any[]) || []
})
const externalNote = computed(
  () => sessionDetail.value?.external_signal?.note || '')
const bindingPeriods = computed(() => {
  const set = new Set(bindings.value.map((b: any) => b.period).filter(Boolean))
  return set.size ? Array.from(set).join('、') : '—'
})
const riskEffectiveText = computed(() => {
  const v = sessionDetail.value?.intraday_mismatched_risk_effective
  return v === true ? '开' : (v === false ? '关' : '—')
})

const runtimeWarn = computed(() => {
  const r = runtime.value
  if (!r) return false
  if (r.enabled && r.path_exists === false) return true
  // 配置了路径但未运行（状态未知）同样标黄：不能假定链路正常
  if (!r.enabled && r.path && r.path_exists !== true) return true
  return false
})

const content = ref('')
const preview = ref<ExternalSignalPreview | null>(null)
const previewLoading = ref(false)
const previewError = ref('')
const importing = ref(false)
const importResult = ref<Record<string, any> | null>(null)
const importError = ref('')

let timer: ReturnType<typeof setInterval> | null = null

const sessionOptions = computed(() =>
  (props.sessions || []).filter((s) => s.id != null))
const selectedSession = computed(() =>
  sessionOptions.value.find((s) => Number(s.id) === Number(selectedId.value)))
const running = computed(() =>
  board.value?.status?.running === true
  || String(selectedSession.value?.status || '') === 'running')

watch(() => props.sessionId, (v) => {
  if (v != null) selectedId.value = v
})
watch(selectedId, () => {
  board.value = null
  preview.value = null
  importResult.value = null
  error.value = ''
  previewError.value = ''
  importError.value = ''
  refresh()
})

async function refresh() {
  if (selectedId.value == null) return
  loading.value = true
  error.value = ''
  try {
    board.value = await getExternalSignals(Number(selectedId.value))
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
  } finally {
    loading.value = false
  }
  // 链路运行态（只读）：独立 try，旧后端/未运行不拖垮台账读取
  try {
    const detail = await getLiveSession(Number(selectedId.value))
    sessionDetail.value = detail ?? null
    runtime.value = (detail?.signal_source as Record<string, any> | null) ?? null
  } catch {
    runtime.value = null
    sessionDetail.value = null
  }
}

async function doPreview(useContent: boolean) {
  if (selectedId.value == null) return
  previewLoading.value = true
  previewError.value = ''
  importResult.value = null
  try {
    preview.value = await previewExternalSignals(
      Number(selectedId.value), useContent ? content.value : undefined)
  } catch (e: any) {
    previewError.value = e?.response?.data?.message || String(e)
  } finally {
    previewLoading.value = false
  }
}

async function doImport() {
  if (selectedId.value == null) return
  importing.value = true
  importError.value = ''
  importResult.value = null
  try {
    importResult.value = await importExternalSignals(
      Number(selectedId.value), content.value.trim() ? content.value : undefined)
    await refresh()
  } catch (e: any) {
    importError.value = e?.response?.data?.message || String(e)
  } finally {
    importing.value = false
  }
}

function fmtMoney(v: number | null | undefined): string {
  if (v == null) return '—'
  return Number(v).toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

function fmtPrice(v: number | null | undefined): string {
  return v == null ? '—' : String(v)
}
function fmtRatio(v: number | null | undefined): string {
  return v == null ? '—' : (Number(v) * 100).toFixed(1) + '%'
}

const STATUS_LABEL: Record<string, string> = {
  injected: '已注入', superseded: '已留档(不重下)', alert_only: '仅预警',
  duplicate: '重复读取', no_strategy: '公式不匹配', out_of_scope: '池外/无持仓',
  no_position: '无持仓不卖', gate_blocked: '闸门拦截',
  period_ignored: '周期忽略', invalid: '代码无效',
  pending: '待注入', unbound: '未绑定公式',
  stale: '晚到丢弃(超新鲜度)', not_read: '坏行丢弃(不可解析)',
}
const PREVIEW_LABEL: Record<string, string> = {
  ok: '可导入', blank: '空行', header: '表头', parse_error: '解析失败',
  formula_mismatch: '公式不匹配', stale: '超新鲜度窗口', duplicate: '已导入过',
  not_today: '非当日', unbound_formula: '未绑定公式',
}
const VERIFY_LABEL: Record<string, string> = {
  reconfirmed: '收盘仍成立', disappeared: '收盘已消失', unverified: '未裁定',
}
const DIR_LABEL: Record<string, string> = {
  buy: '买', sell: '卖', both: '买卖', unknown: '—',
}

function statusClass(s: string): string {
  if (['injected', 'reconfirmed', 'ok'].includes(s)) return 'badge-green'
  if (['superseded', 'alert_only', 'pending', 'duplicate'].includes(s)) return 'badge-blue'
  if (['disappeared', 'gate_blocked', 'parse_error', 'formula_mismatch'].includes(s)) return 'badge-red'
  return 'badge-orange'
}

function statusLabel(s: string, map: Record<string, string>): string {
  return map[s] || s || '—'
}

/** 台账口径异常：写「已注入」却一笔委托都没有（资金/审批/在途闸把单全丢了）。 */
function injectedWithoutOrder(row: ExternalSignalRow): boolean {
  return row.status === 'injected' && !(row.orders || []).length
}

function sizingText(sz: ExternalSignalSizing): string {
  const dir = sz.holding && sz.sell_quantity > 0 ? '卖' : '买'
  const qty = dir === '卖' ? sz.sell_quantity : sz.buy_quantity
  const amount = dir === '卖' ? sz.sell_amount : sz.buy_amount
  if (!qty) return `预计 ${dir} 0 股${sz.note ? '（' + sz.note + '）' : ''}`
  return `预计 ${dir} ${qty} 股 / 占用 ${fmtMoney(amount)} 元 / 名额 ${sz.positions_used}`
    + (sz.max_positions != null ? `·上限 ${sz.max_positions}` : '·不限') + `（${sz.period}）`
}

function rowSizingText(row: ExternalSignalRow): string {
  if (!row.sizing?.length) return '—（会话未运行或无可匹配策略）'
  return row.sizing.map((s) => sizingText(s)).join('；')
}

function previewSizingText(row: any): string {
  if (!row.sizing?.length) return '—'
  return row.sizing.map((s: ExternalSignalSizing) => sizingText(s)).join('；')
}

/** 源本为历史日期导致整批被「非当日信号」拦下 → 明确告知原因并引导到当日批量报单。 */
const staleSignalHint = computed(() => {
  const rows = (preview.value?.rows || []).filter(
    r => r.status !== 'blank' && r.status !== 'header')
  if (!rows.length || (preview.value?.summary?.ok || 0) > 0) return ''
  const stale = rows.filter(
    r => r.status === 'stale' || String(r.reason || '').includes('非当日信号'))
  if (stale.length !== rows.length) return ''
  const firstTime = stale[0]?.signal_time || '历史日期'
  return `当前信号源时间停留在 ${firstTime}，${stale.length} 行全部被「非当日信号」新鲜度闸门拦下（这是防旧单重下的保护，不是故障）。平台不覆盖源本；如需当日批量买入，请改用「批量报单」页签自动生成当日信号。`
})

onMounted(() => {
  if (selectedId.value == null && sessionOptions.value.length) {
    selectedId.value = Number(sessionOptions.value[0].id)  // watch 触发刷新
  } else {
    refresh()
  }
  timer = setInterval(() => {
    if (!loading.value) refresh()
  }, 15000)
})
onUnmounted(() => {
  if (timer) clearInterval(timer)
  timer = null
})
</script>

<template>
  <div class="ext-panel" data-test="external-signal-panel">
    <div class="ext-head">
      <div class="ext-head-left">
        <strong>外部信号单</strong>
        <select v-if="sessionOptions.length > 1" v-model.number="selectedId" class="field-select" style="width:auto">
          <option v-for="s in sessionOptions" :key="s.id" :value="Number(s.id)">
            #{{ s.id }} {{ s.name }}（{{ sessionStatusLabel(s.status) }}）
          </option>
        </select>
        <span v-if="selectedSession" class="badge" :class="running ? 'badge-green' : 'badge-gray'">
          {{ running ? '运行中' : '未运行' }}
        </span>
      </div>
      <div>
        <button class="btn btn-sm" :disabled="loading || selectedId == null" @click="refresh">
          {{ loading ? '刷新中…' : '↻ 刷新' }}
        </button>
      </div>
    </div>

    <!-- P1-3：信号链路运行态（后端 GET 会话详情的 signal_source，只读）。
         路径不存在 / 未运行但已配置路径 → 标黄，避免「以为在注入、其实文件没读到」。 -->
    <div class="ext-runtime" :class="{ 'is-warn': runtimeWarn }" data-test="external-signal-runtime">
      <span class="ext-runtime-title">运行态</span>
      <template v-if="runtime?.enabled">
        <span>已启用</span>
        <span>路径 <code>{{ runtime.path }}</code>
          <b :class="runtime.path_exists ? 'ok' : 'warn'">
            {{ runtime.path_exists ? '存在' : '不存在（等待文件出现，不会静默失效）' }}
          </b>
        </span>
        <span>公式 {{ (runtime.formula_names || []).join('、') || '—' }}</span>
        <span>已消费 <b>{{ runtime.consumed_count ?? 0 }}</b> 行</span>
        <span>游标 <code>{{ runtime.cursor_time || '—' }}</code></span>
      </template>
      <template v-else>
        <span class="warn">
          {{ runtime?.path ? '未启用（会话未运行或未接线）' : '未启用（走 TQ 公式计算信号）' }}
        </span>
        <span v-if="runtime?.path">路径 <code>{{ runtime.path }}</code></span>
        <span v-if="runtime?.note">{{ runtime.note }}</span>
      </template>
    </div>

    <div v-if="bindings.length" class="ext-bindings" data-test="external-signal-bindings">
      <div class="ext-bindings-title">外部信号绑定（来源=外部文件）</div>
      <div v-for="b in bindings" :key="b.strategy_id" class="ext-binding-row"
           :data-test="`external-binding-${b.strategy_id}`">
        <b>{{ b.label }}</b>
        <span>策略 #{{ b.strategy_id }} {{ b.strategy_name }}</span>
        <span>止损 {{ fmtRatio(b.risk?.stop_loss_ratio) }} / 止盈 {{ fmtRatio(b.risk?.take_profit_ratio) }} / 移动止损 {{ fmtRatio(b.risk?.trailing_stop_ratio) }}</span>
      </div>
      <div class="ext-binding-note">
        一条绑定建议对应一个专用子策略，共用一个策略会共用同一套风控。
        绑定周期（<b>{{ bindingPeriods }}</b>）只决定文件信号按哪个周期注入；
        风控评估周期 = 策略周期 + 会话「盘中逐 1m 风控」<b>{{ riskEffectiveText }}</b>，
        退出模式 <b>{{ sessionDetail?.exit_mode_effective || '—' }}</b> /
        最长持有 <b>{{ sessionDetail?.time_stop_bars_effective ?? '—' }}</b> 为会话级。
      </div>
      <div v-if="externalNote" class="ext-binding-note" data-test="external-signal-source-note">
        {{ externalNote }}
      </div>
      <div class="ext-binding-note">
        文件行的公式名必须命中绑定；未命中的行按「未绑定公式」告警，不产生委托。
      </div>
    </div>

    <div class="ext-risk" data-test="external-signal-risk">
      <strong>风险声明（动态 K 线）：</strong>
      {{ board?.risk_notice || '日线及以上信号单来自通达信「动态 K 线」条件预警：盘中可能触发、收盘后条件可能不再成立。平台 15:06 后用 TQ 在已完成日线上复核：消失=只告警、不静默撤单、不追价；取不到数据=未裁定。股数完全由组合策略参数计算，信号单不含股数。' }}
    </div>

    <div v-if="error" class="ext-error">{{ error }}</div>

    <div class="ext-status" v-if="board">
      <div class="ext-kv"><span>文件</span><code>{{ board.status.path || '—' }}</code></div>
      <div class="ext-kv"><span>文件存在</span>
        <b :class="board.status.path_exists ? 'ok' : 'warn'">{{ board.status.path_exists ? '是' : '否/未启用' }}</b>
      </div>
      <div class="ext-kv"><span>公式</span><code>{{ (board.status.formula_names || []).join('、') || '—' }}</code></div>
      <div class="ext-kv"><span>今日触发</span><b>{{ board.rows.length }} 行</b></div>
      <div class="ext-kv"><span>已注入/留档</span>
        <b>{{ board.summary.injected || 0 }} / {{ board.summary.superseded || 0 }}</b>
      </div>
      <div class="ext-kv"><span>拦截/池外</span>
        <b>{{ (board.summary.gate_blocked || 0) + (board.summary.no_position || 0) + (board.summary.out_of_scope || 0) }}</b>
      </div>
      <!-- P1-5：被丢弃的行（lookback 新鲜度窗口挡掉的 stale / 不可解析的 not_read）
           此前零痕迹，现在逐行留台账并在这里显示「今日丢弃 N 条」。 -->
      <div class="ext-kv"><span>今日丢弃</span>
        <b :class="{ warn: (board.dropped_today?.total || 0) > 0 }" data-test="external-signal-dropped">
          {{ board.dropped_today?.total || 0 }} 条
          <span v-if="(board.dropped_today?.total || 0) > 0" class="ext-drop-detail">
            （stale {{ board.dropped_today?.stale || 0 }} / not_read {{ board.dropped_today?.not_read || 0 }}）
          </span>
        </b>
      </div>
      <div class="ext-kv"><span>游标</span><code>{{ board.status.cursor_time || '—' }}</code></div>
      <div class="ext-kv"><span>已消费</span><b>{{ board.status.consumed_count ?? '—' }}</b></div>
      <div class="ext-kv"><span>收盘复核</span>
        <code>{{ board.status.verify_done_date || '今日未跑' }}</code>
      </div>
    </div>
    <div v-if="board && board.status.note" class="ext-note">{{ board.status.note }}</div>

    <h4 class="ext-sub">今日信号槽（同代码+方向+公式/周期聚合）</h4>
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th>代码</th><th>方向</th><th>公式/周期</th><th>状态</th>
          <th>首次触发</th><th>末次触发</th><th>触发次数</th>
          <th>注入价</th><th>末次价</th><th>留档次数</th><th>收盘复核</th><th>原因</th>
        </tr></thead>
        <tbody>
          <tr v-for="s in board?.slots || []" :key="s.id">
            <td>{{ s.code }}</td>
            <td>{{ DIR_LABEL[s.direction] || s.direction }}</td>
            <td style="font-size:12px">{{ s.formula_name }} / {{ s.period }}</td>
            <td>
              <span class="badge" :class="statusClass(s.status)">
                {{ s.status === 'injected' ? '已注入' : '待注入' }}
              </span>
            </td>
            <td>{{ s.first_time || '—' }}</td>
            <td>{{ s.last_time || '—' }}</td>
            <td class="num">{{ s.trigger_count }}</td>
            <td>{{ fmtPrice(s.injected_price) }}</td>
            <td>{{ fmtPrice(s.latest_price) }}</td>
            <td class="num">
              {{ s.superseded_count }}
              <span v-if="s.drift_alerted" class="badge badge-orange" title="同槽新价与注入价偏离超过 max(3 跳, 1%)，已告警一次（未追价/未撤单）">漂移</span>
            </td>
            <td>
              <span v-if="s.verify_status" class="badge" :class="statusClass(s.verify_status)">
                {{ VERIFY_LABEL[s.verify_status] || s.verify_status }}
              </span>
              <span v-else style="color:var(--ink-faint)">—</span>
            </td>
            <td style="font-size:12px;color:var(--ink-soft)">
              {{ s.verify_reason || s.status_reason || '—' }}
            </td>
          </tr>
          <tr v-if="!(board?.slots || []).length">
            <td colspan="12" style="color:var(--ink-soft)">今日暂无外部信号（文件未产生新行或会话未运行）</td>
          </tr>
        </tbody>
      </table>
    </div>

    <h4 class="ext-sub">今日逐行记录（解析 + 闸门 + 拒绝原因 + 预计股数）</h4>
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th>信号时间</th><th>代码/名称</th><th>公式</th><th>周期</th>
          <th>方向</th><th>价格</th><th>处置</th><th>预计股数/资金/名额</th>
          <th>关联委托</th><th>原因 / 原始行</th>
        </tr></thead>
        <tbody>
          <tr v-for="r in board?.rows || []" :key="r.id">
            <td>{{ r.signal_time || '—' }}</td>
            <td>{{ r.code }}<span v-if="r.name" style="color:var(--ink-soft)"> {{ r.name }}</span></td>
            <td style="font-size:12px">{{ r.formula_name }}</td>
            <td>{{ r.period || '—' }}</td>
            <td>{{ DIR_LABEL[r.direction] || r.direction }}</td>
            <td>{{ fmtPrice(r.price) }}</td>
            <td>
              <span class="badge" :class="statusClass(r.status)">{{ statusLabel(r.status, STATUS_LABEL) }}</span>
              <span v-if="injectedWithoutOrder(r)" class="badge badge-red"
                    data-test="injected-no-order"
                    title="台账写「已注入」但没有任何委托：资金不足/审批/在途闸把单全拦下了，请看右侧原因（已按真实原因记录）">
                无委托异常
              </span>
            </td>
            <td style="font-size:12px">{{ rowSizingText(r) }}</td>
            <td style="font-size:12px">
              <span v-if="!r.orders.length" style="color:var(--ink-faint)">—</span>
              <div v-for="o in r.orders" :key="o.id">
                #{{ o.id }} {{ tradeTypeLabel(o.trade_type) }} {{ o.quantity }} 股
                <span class="badge" :class="o.status === 'filled' ? 'badge-green' : 'badge-gray'">{{ ORDER_STATUS_LABEL[o.status] || o.status }}</span>
                <span v-if="o.error_message" style="color:var(--red)"> {{ o.error_message }}</span>
              </div>
            </td>
            <td style="font-size:12px;color:var(--ink-soft)">
              <div>{{ r.reason || '—' }}</div>
              <code v-if="r.raw_line" style="font-size:11px">{{ r.raw_line }}</code>
            </td>
          </tr>
          <tr v-if="!(board?.rows || []).length">
            <td colspan="10" style="color:var(--ink-soft)">今日暂无逐行记录</td>
          </tr>
        </tbody>
      </table>
    </div>

    <h4 class="ext-sub">解析预览 / 手动导入</h4>
    <div class="ext-actions">
      <button class="btn btn-sm" :disabled="previewLoading || selectedId == null"
              @click="doPreview(false)">
        {{ previewLoading ? '解析中…' : '读取当前信号文件预览' }}
      </button>
      <button class="btn btn-sm" :disabled="previewLoading || selectedId == null || !content.trim()"
              @click="doPreview(true)">
        解析粘贴内容
      </button>
      <button class="btn btn-sm btn-primary"
              :disabled="importing || selectedId == null || !running"
              :title="running ? '只导入预览为「可导入」的行；逐行走同一注入链，全部闸门不绕过' : '会话未运行：导入需真实注入交易链路'"
              @click="doImport()">
        {{ importing ? '导入中…' : '导入（仅运行中）' }}
      </button>
      <span v-if="preview" class="ext-preview-summary">
        共 {{ preview.summary.total }} 行：可导入 {{ preview.summary.ok }}，
        拒绝 {{ preview.summary.rejected }}（{{ preview.date }}）
      </span>
    </div>
    <textarea v-model="content" class="ext-textarea" spellcheck="false"
              placeholder="粘贴通达信预警文件内容（Tab 分隔、GBK/UTF-8 均可）。留空时「导入」会读取会话配置的信号文件。" />
    <div v-if="previewError" class="ext-error">{{ previewError }}</div>
    <div v-if="importError" class="ext-error">{{ importError }}</div>
    <div v-if="importResult" class="ext-import-result">
      导入完成：可导入 {{ importResult.summary?.ok ?? 0 }} 行，拒绝
      {{ importResult.summary?.rejected ?? 0 }} 行；逐行结果见下方预览与今日记录。
    </div>
    <div v-if="staleSignalHint" class="ext-stale-hint" data-test="external-signal-stale-hint">
      <span>{{ staleSignalHint }}</span>
      <button class="btn btn-sm btn-primary" @click="emit('go-batch-order')">前往批量报单</button>
    </div>

    <div v-if="preview" class="table-wrap" style="margin-top:8px">
      <table>
        <thead><tr>
          <th>行号</th><th>代码/名称</th><th>信号时间</th><th>价格</th>
          <th>公式</th><th>解析结论</th><th>原因</th><th>预计股数/资金/名额</th>
        </tr></thead>
        <tbody>
          <tr v-for="p in preview.rows" :key="p.line_no">
            <td class="num">{{ p.line_no }}</td>
            <td>{{ p.code || '—' }}<span v-if="p.name" style="color:var(--ink-soft)"> {{ p.name }}</span></td>
            <td>{{ p.signal_time || '—' }}</td>
            <td>{{ fmtPrice(p.price) }}</td>
            <td style="font-size:12px">{{ p.formula_name || '—' }}</td>
            <td><span class="badge" :class="statusClass(p.status)">{{ statusLabel(p.status, PREVIEW_LABEL) }}</span></td>
            <td style="font-size:12px;color:var(--ink-soft)">{{ p.reason || '—' }}</td>
            <td style="font-size:12px">{{ previewSizingText(p) }}</td>
          </tr>
          <tr v-if="!preview.rows.length">
            <td colspan="8" style="color:var(--ink-soft)">没有可解析内容</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.ext-panel { padding: 4px 2px 8px; }
.ext-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }
.ext-head-left { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ext-risk {
  background: var(--warn-wash); color: var(--ink);
  border: 1px solid var(--warn); border-radius: 6px;
  padding: 8px 10px; font-size: 12px; line-height: 1.6; margin-bottom: 10px;
}
.ext-error { color: var(--red); font-size: 12px; margin: 6px 0; }
/* XB-4：外部信号绑定区（来源=外部文件）——绑定周期与风控评估周期分开展示 */
.ext-bindings {
  border: 1px solid var(--line); border-radius: 6px;
  padding: 8px 10px; margin-bottom: 8px; font-size: 12px;
}
.ext-bindings-title { font-weight: 600; margin-bottom: 4px; }
.ext-binding-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: baseline; margin-bottom: 2px; }
.ext-binding-note { color: var(--ink-soft); line-height: 1.6; margin-top: 4px; }
.ext-runtime {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 14px;
  border: 1px solid var(--line); border-radius: 6px;
  padding: 6px 10px; margin-bottom: 8px; font-size: 12px;
}
.ext-runtime.is-warn { border-color: var(--warn); background: var(--warn-wash); }
.ext-runtime-title { font-weight: 600; }
.ext-runtime code { font-size: 11px; word-break: break-all; }
.ext-runtime .ok { color: var(--green); }
.ext-runtime .warn { color: var(--warn); }
.ext-note { color: var(--ink-soft); font-size: 12px; margin: 4px 0 8px; }
.ext-status {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 4px 16px; margin-bottom: 8px;
}
.ext-kv { display: flex; gap: 6px; align-items: baseline; font-size: 12px; }
.ext-kv > span { color: var(--ink-soft); min-width: 64px; }
.ext-kv code { font-size: 11px; word-break: break-all; }
.ext-kv .ok { color: var(--green); }
.ext-kv .warn { color: var(--orange, #d97706); }
.ext-drop-detail { font-size: 11px; color: var(--ink-soft); font-weight: 400; }
.ext-kv .warn { color: var(--warn); }
.ext-sub { margin: 12px 0 6px; font-size: 13px; }
.ext-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
.ext-preview-summary { font-size: 12px; color: var(--ink-soft); }
.ext-textarea {
  width: 100%; min-height: 96px; resize: vertical;
  font-family: ui-monospace, Consolas, monospace; font-size: 12px;
  padding: 8px; border: 1px solid var(--line); border-radius: 6px;
  background: var(--bg); color: var(--ink);
}
.ext-import-result { margin: 6px 0; font-size: 12px; color: var(--green); }
.ext-stale-hint {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  margin: 6px 0; padding: 8px 10px; font-size: 12px; line-height: 1.5;
  color: var(--ink); border: 1px solid var(--warn); border-radius: 6px;
  background: var(--warn-wash);
}
.num { text-align: right; }
</style>
