<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import TableToolbar from '../components/TableToolbar.vue'
import TablePager from '../components/TablePager.vue'
import ChanApprovalPanel from './ChanApprovalPanel.vue'
import { useTable } from '../composables/useTable'
import {
  getChanSheets, buildChanSheet, executeChanSheet, getChanHoldings, fillChanSheet,
  deleteChanSheet, hideChanSheet,
  getChanDataHealth, refreshChanData, runChanIntraday,
  getChanScheduler, toggleChanScheduler, toggleChanAutoTrade,
  getChanEngineStatus, probeChanEngine, listChanAccounts, bindChanAccount,
  getChanReconcile, runChanReconcile, fixChanReconcile,
  type ChanSheet, type ChanHoldingRow, type ChanDataHealth,
  type ChanIntradayRow, type ChanSchedulerStatus,
  type ChanEngineStatus, type ChanEngineState,
  type ChanAccountList, type ChanAccountCandidate,
  type ChanReconcileStatus, type ChanReconcileItem,
} from '../api/chan'

// ---- 自动调度器（30 分钟根收盘） ----
const sched = ref<ChanSchedulerStatus | null>(null)
const schedBusy = ref(false)
async function loadScheduler() {
  try { sched.value = await getChanScheduler() }
  catch { sched.value = null }
}
async function toggleScheduler() {
  schedBusy.value = true
  try {
    sched.value = await toggleChanScheduler(!(sched.value?.enabled))
  } catch (e: any) {
    errorMsg.value = e?.message || '调度器开关失败'
  } finally { schedBusy.value = false }
}
async function toggleAutoTrade() {
  const next = !(sched.value?.auto_trade_enabled)
  if (next && !window.confirm(
    '开启后，调度器生成的命令单会自动「批准→执行」，不再等待人工确认。\n' +
    '纪律闸、14:30-14:50 买入窗口、栏目互斥仍生效；默认关闭，可随时关回人工确认。\n' +
    '确认开启缠论实盘自动交易？')) return
  schedBusy.value = true
  try {
    sched.value = await toggleChanAutoTrade(next)
  } catch (e: any) {
    errorMsg.value = e?.message || '自动交易开关失败'
  } finally { schedBusy.value = false }
}

// ---- 盘中 30 分钟入场确认（30分MACD金叉+底分型，vendored 判据） ----
const intraCodes = ref('')
const intraForming = ref(false)
const intraBusy = ref(false)
const intraRows = ref<ChanIntradayRow[]>([])
const intraSummary = ref('')
const intraError = ref('')

function defaultIntraCodes(): string {
  const codes = sheets.value
    .filter(s => s.status === 'draft' || s.status === 'filled')
    .map(s => s.code)
  return Array.from(new Set(codes)).join(',')
}

async function doIntraday() {
  intraBusy.value = true
  intraError.value = ''
  intraSummary.value = ''
  try {
    const codes = intraCodes.value.split(/[,\s，、]+/).map(s => s.trim()).filter(Boolean)
    const r = await runChanIntraday({ codes, include_forming: intraForming.value })
    if (!r.ok) { intraError.value = r.error || '盘中确认失败'; return }
    intraRows.value = r.rows || []
    intraSummary.value =
      `触发 ${r.n_triggered ?? 0} / 检查 ${r.n_checked ?? 0}` +
      (r.missing?.length ? ` / 数据不足 ${r.missing.length}` : '')
  } catch (e: any) {
    intraError.value = e?.response?.data?.message || e?.message || '盘中确认失败'
  } finally {
    intraBusy.value = false
  }
}

// ---- 数据连接层健康（平台 TDX 唯一通道） ----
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
    if (r.ok) notice.value = `K 线缓存已同步平台通达信（${r.message}）`
    else errorMsg.value = `数据刷新未完成：${r.message || r.reason_code || '未知原因'}`
    await loadHealth()
    await loadHoldings()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '数据刷新失败'
  } finally {
    refreshing.value = false
  }
}

const sheets = ref<ChanSheet[]>([])
const holdings = ref<ChanHoldingRow[]>([])
const holdingsMeta = ref<{ asof: string; market_drop: number | null; note?: string } | null>(null)
const holdingsAsOf = ref(new Date().toISOString().slice(0, 10))
const fillTarget = ref<ChanSheet | null>(null)
const fillForm = ref({ filled_qty: 0, filled_price: 0, broker_order_id: '' })
const errorMsg = ref('')
const notice = ref('')
const busyId = ref<number | null>(null)
const engine = ref('tdx_tq')
const mode = ref<'simulation' | 'live'>('live')
const ENGINES = [
  { value: 'iquant', label: 'QMT :8790' },
  { value: 'goldminer', label: '掘金 :7801' },
  { value: 'tdx_tq', label: '通达信 TQ' },
  { value: 'ths_ui', label: '同花顺 UI' },
]
const statusFilter = ref('')
// 「显示已隐藏」：默认只看活跃单；打开后连同隐藏归档单一起列出（后端 include_hidden）
const showHidden = ref(false)
const sheetBusyId = ref<number | null>(null)

// 真删只对草稿/被拒/已撤销开放；已提交柜台或已成交必须保留审计链，只做隐藏归档
const DELETABLE_STATUSES = ['draft', 'rejected', 'canceled']
const ARCHIVABLE_STATUSES = ['submitted', 'filled']
function canDelete(s: ChanSheet) { return DELETABLE_STATUSES.includes(s.status) }
function canArchive(s: ChanSheet) { return ARCHIVABLE_STATUSES.includes(s.status) }

async function removeSheet(s: ChanSheet) {
  if (!window.confirm(
    `确认删除命令单 #${s.id}（${s.code} ${s.signal_name} ${s.status}）？\n` +
    '删除后不可恢复（会落一条审计记录）。只有草稿/被拒/已撤销的单可删除，' +
    '已提交或已成交请改用「隐藏」。')) return
  sheetBusyId.value = s.id
  errorMsg.value = ''
  notice.value = ''
  try {
    await deleteChanSheet(s.id, { operator: '页面删除' })
    notice.value = `已删除命令单 #${s.id}`
    await load()
  } catch (e: any) {
    // 409（状态不满足）原因直接透出：已提交/已成交建议改隐藏
    errorMsg.value = e?.response?.data?.message || e?.message || '删除命令单失败'
  } finally {
    sheetBusyId.value = null
  }
}

async function toggleSheetHidden(s: ChanSheet, hidden: boolean) {
  const tip = hidden
    ? `确认隐藏命令单 #${s.id}（${s.code} ${s.status}）？\n` +
      '隐藏后默认列表不再显示，可勾选「显示已隐藏」查看；数据与审计链完整保留。'
    : `确认恢复命令单 #${s.id}（${s.code}）到默认列表？`
  if (!window.confirm(tip)) return
  sheetBusyId.value = s.id
  errorMsg.value = ''
  notice.value = ''
  try {
    await hideChanSheet(s.id, { hidden, operator: '页面操作' })
    notice.value = `命令单 #${s.id} 已${hidden ? '隐藏（归档）' : '恢复'}`
    await load()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '操作失败'
  } finally {
    sheetBusyId.value = null
  }
}


// ---- 交易引擎在线与账户绑定（只读探活，不下单） ----
const engineStatus = ref<ChanEngineStatus | null>(null)
const probing = ref(false)
const ENGINE_LABEL: Record<string, string> = {
  iquant: 'QMT', goldminer: '掘金', tdx_tq: '通达信 TQ', ths_ui: '同花顺 UI',
}
const engineState = computed<ChanEngineState | null>(() => {
  const st = engineStatus.value
  if (!st) return null
  return st.engines.find(e => e.engine === engine.value) || null
})
const onlineText = computed(() => {
  const online = engineState.value?.online
  return online === true ? '在线' : online === false ? '离线' : '未探测'
})
const positionsText = computed(() => {
  const p = engineState.value?.positions
  if (!p || (!p.at && !p.last_ok_at)) return '账户持仓 未探测'
  if (!p.ok) return `账户持仓 读取失败${p.count != null ? `（上次 ${p.count} 只）` : ''}`
  return `账户持仓 ${p.count ?? 0} 只`
})
const accountText = computed(() => {
  const a = engineState.value?.account
  if (!a) return '账户 未知'
  if (a.locked === false) return `账户 未锁定（共用 ${a.label}）`
  if (a.shared_with_platform === null) return `账户 ${a.label}`
  return `账户 ${a.label}${a.shared_with_platform ? '（与平台共用）' : '（缠论专属）'}`
})
const accountShared = computed(() => engineState.value?.account?.shared_with_platform === true)
const accountUnlocked = computed(() => engineState.value?.account?.locked === false)

function fmtTs(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return String(iso)
  return d.toLocaleString('zh-CN', { hour12: false })
}

function ageText(seconds: number | null | undefined): string {
  if (seconds == null) return ''
  if (seconds < 60) return `${Math.round(seconds)} 秒前`
  if (seconds < 3600) return `${Math.round(seconds / 60)} 分钟前`
  return `${(seconds / 3600).toFixed(1)} 小时前`
}

async function loadEngineStatus() {
  try { engineStatus.value = await getChanEngineStatus(mode.value) }
  catch { engineStatus.value = null }
}

async function probeNow() {
  probing.value = true
  errorMsg.value = ''
  try {
    await probeChanEngine({ engine: engine.value, mode: mode.value })
    notice.value = `已探测 ${ENGINE_LABEL[engine.value] || engine.value}（${mode.value}）`
    await loadEngineStatus()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '引擎探测失败'
  } finally {
    probing.value = false
  }
}

// ---- 拉取账户 / 锁定账户（账户必须由用户显式锁定，系统不猜） ----
const accountList = ref<ChanAccountList | null>(null)
const accountErr = ref('')
const accountManual = ref('')
const bindingBusy = ref(false)

async function openAccounts() {
  accountErr.value = ''
  accountManual.value = ''
  bindingBusy.value = true
  try { accountList.value = await listChanAccounts({ engine: engine.value, mode: mode.value }) }
  catch (e: any) {
    accountErr.value = e?.response?.data?.message || e?.message || '账户枚举失败'
  } finally { bindingBusy.value = false }
}

async function _bind(account: string) {
  bindingBusy.value = true
  accountErr.value = ''
  try {
    const b = await bindChanAccount({ engine: engine.value, account, mode: mode.value })
    notice.value = `已锁定 ${ENGINE_LABEL[engine.value] || engine.value} 账户 ${b.label}（缠论专属）`
    accountList.value = null
    await loadEngineStatus()
  } catch (e: any) {
    // 校验未通过时后端 422 且不写盘，这里原样展示原因
    accountErr.value = e?.response?.data?.message || e?.message || '锁定账户失败'
  } finally { bindingBusy.value = false }
}

async function doBindAccount(c: ChanAccountCandidate) {
  await _bind(c.url || c.account)
}

async function doBindManual() {
  const v = accountManual.value.trim()
  if (v) await _bind(v)
}

// 引擎/模式切换 → 重新读台账（只读内存，不发探针）
watch([engine, mode], () => { loadEngineStatus() })

// 生成端表单：数值全部由服务端按 vendored v1.2 重算，这里只是输入采集
function shanghaiNow(): string {
  // 中国用户本机时区即上海；浏览器按 UTC 显示时按 +8 换算，与后端 now_shanghai 同口径
  const now = new Date()
  const local = new Date(now.getTime() + (now.getTimezoneOffset() + 480) * 60000)
  return local.toTimeString().slice(0, 5)
}

const form = ref({
  trade_date: new Date().toISOString().slice(0, 10),
  now_time: shanghaiNow(),  // 铁律买入时段闸：仅 OPEN/ADD 校验
  code: '', name: '',
  signal_name: 'CHAN_B2', signal_type: 'OPEN',
  entry_price: 0, stop_price: 0, atr: 0,
  sell_qty: 0,                 // REDUCE/CLOSE：卖出/减仓股数（整手 ≥100）
  total_asset: 0, market_state: '',  // 留空＝服务端从 vendored 上证缓存自动取数
  monthly_dd: 0, yearly_dd: 0,
})
const MARKET_STATES_AUTO = [{ value: '', label: '自动（上证缓存）' }]
const gateInfo = ref('')
const building = ref(false)
const SIGNAL_OPTIONS = ['CHAN_B1', 'CHAN_B2', 'CHAN_B2C', 'CHAN_B3', 'SL', 'TP1', 'TP2', 'TAIL']
const DIRECTIONS = ['OPEN', 'ADD', 'REDUCE', 'CLOSE']
const MARKET_STATES = ['强势', '震荡', '破位', '空头']
const MARKET_OPTIONS = [
  ...MARKET_STATES_AUTO,
  ...MARKET_STATES.map(v => ({ value: v, label: v })),
]

async function doBuild() {
  building.value = true
  errorMsg.value = ''
  gateInfo.value = ''
  try {
    const f = form.value
    const sheet = await buildChanSheet({
      trade_date: f.trade_date, code: f.code, name: f.name,
      signal_name: f.signal_name, signal_type: f.signal_type,
      entry_price: Number(f.entry_price), stop_price: Number(f.stop_price),
      atr: Number(f.atr),
      ...(f.signal_type === 'REDUCE' || f.signal_type === 'CLOSE'
        ? { quantity: Number(f.sell_qty) } : {}),
      account: { total_asset: Number(f.total_asset) },
      ...(f.market_state ? { market_state: f.market_state } : {}),
      now_iso: `${f.trade_date}T${f.now_time || '00:00'}:00`,
      monthly_dd: Number(f.monthly_dd), yearly_dd: Number(f.yearly_dd),
      engine: engine.value,
    })
    const c = (sheet.snapshot as any)?.discipline_computed
    gateInfo.value = c
      ? `已生成 #${sheet.id}：v1.2 ${c.discipline_version}｜${c.tier}档｜数量 ${c.quantity} 股` +
        `｜仓位 ${(Number(c.position_ratio) * 100).toFixed(2)}%｜单笔风险 ${(Number(c.trade_risk) * 100).toFixed(3)}%`
      : `已生成 #${sheet.id}`
    await load()
  } catch (e: any) {
    errorMsg.value = `纪律闸未通过：${e?.response?.data?.message || e?.message || '生成失败'}`
  } finally {
    building.value = false
  }
}

async function loadHoldings() {
  try {
    const r = await getChanHoldings(holdingsAsOf.value || undefined)
    holdings.value = r.rows || []
    holdingsMeta.value = { asof: r.asof, market_drop: r.market_drop, note: r.note }
  } catch (e: any) { errorMsg.value = e?.message || '加载持仓监控失败' }
  await loadReconcile()
}

// ---- 持仓对账（缠论台账 ⇄ 柜台真实持仓；只告警不改账） ----
const reconcile = ref<ChanReconcileStatus | null>(null)
const reconcileBusy = ref(false)
const fixTarget = ref<ChanReconcileItem | null>(null)
const fixForm = ref({ operator: '', reason: '', price: '' })

async function loadReconcile() {
  try { reconcile.value = await getChanReconcile() }
  catch { reconcile.value = null }
}

async function doReconcile() {
  reconcileBusy.value = true
  try {
    const r = await runChanReconcile({ engine: engine.value, mode: mode.value })
    notice.value = `对账完成：差异 ${r.n_diff ?? 0} 条（新增告警 ${r.n_new_alert ?? 0}，消除 ${r.n_resolved ?? 0}）`
    await loadReconcile()
  } catch (e: any) {
    errorMsg.value = `对账失败：${e?.message || e}`
  } finally { reconcileBusy.value = false }
}

function openFix(item: ChanReconcileItem) {
  fixTarget.value = item
  fixForm.value = { operator: '', reason: '', price: '' }
}

async function doFix() {
  if (!fixTarget.value) return
  reconcileBusy.value = true
  try {
    const r = await fixChanReconcile({
      code: fixTarget.value.code,
      operator: fixForm.value.operator.trim(),
      reason: fixForm.value.reason.trim(),
      price: fixForm.value.price ? Number(fixForm.value.price) : undefined,
    })
    notice.value = r.applied
      ? `已按柜台为准修正 ${r.code}：${r.chan_before} → ${r.broker_after} 股（命令单 #${r.sheet_id}）`
      : (r.message || '无需修正')
    fixTarget.value = null
    await loadReconcile()
    await loadHoldings()
  } catch (e: any) {
    errorMsg.value = `修正失败：${e?.message || e}`
  } finally { reconcileBusy.value = false }
}

async function doFill() {
  if (!fillTarget.value) return
  try {
    const r = await fillChanSheet(fillTarget.value.id, {
      filled_qty: Number(fillForm.value.filled_qty),
      filled_price: Number(fillForm.value.filled_price),
      broker_order_id: fillForm.value.broker_order_id || undefined,
    })
    if (!r.ok) { errorMsg.value = `回执失败：${r.error}`; return }
    notice.value = `命令单 #${fillTarget.value.id} 已回执为成交`
    fillTarget.value = null
    await load()
    await loadHoldings()
  } catch (e: any) { errorMsg.value = e?.message || '回执失败' }
}

function openFill(s: ChanSheet) {
  fillTarget.value = s
  const snap = (s.snapshot || {}) as Record<string, any>
  const entry = Number(snap.discipline_computed?.entry_price || snap.discipline_input?.entry_price || 0)
  fillForm.value = {
    filled_qty: Number(snap.quantity || 0),
    filled_price: entry,
    broker_order_id: s.broker_order_id || '',
  }
}

async function load() {
  try {
    sheets.value = await getChanSheets(statusFilter.value || undefined, showHidden.value)
    if (!intraCodes.value) intraCodes.value = defaultIntraCodes()
    await loadHoldings()
  } catch (e: any) { errorMsg.value = e?.message || '加载命令单失败' }
}

const { columns, filterSpecs, filterState, searchText, page, pageSize, totalPages,
        pagedRows, displayedCount, totalCount, toggleSort, setPage, setPageSize, reset } =
  useTable<ChanSheet>(sheets, {
    columns: [
      { key: 'id', label: 'ID', sortable: true, sortValue: r => r.id },
      { key: 'trade_date', label: '交易日', sortable: true },
      { key: 'code', label: '代码', sortable: true },
      { key: 'name', label: '名称' },
      { key: 'signal_name', label: '信号' },
      { key: 'signal_type', label: '方向' },
      { key: 'target_ratio', label: '仓位', sortable: true, sortValue: r => r.target_ratio },
      { key: 'quantity', label: '数量', sortable: true, sortValue: r => orderQuantity(r) },
      { key: 'stop_price', label: '止损', sortable: true, sortValue: r => r.stop_price },
      { key: 'status', label: '状态', sortable: true },
      { key: 'engine', label: '引擎' },
      { key: 'note', label: '说明' },
    ],
    filters: [
      { kind: 'select', key: 'status', label: '状态', get: r => r.status,
        options: ['draft', 'approved', 'submitted', 'filled', 'rejected'].map(v => ({ value: v, label: v })) },
    ],
    keyword: { label: '代码/信号', placeholder: '搜索代码或信号' },
    pageSize: 20,
  })

function orderQuantity(s: ChanSheet): number | null {
  const q = (s.snapshot as any)?.quantity
  return q == null ? null : Number(q)
}

function statusBadge(status: string): string {
  return ({ draft: 'badge-gray', approved: 'badge-blue', submitted: 'badge-orange',
            filled: 'badge-green', rejected: 'badge-red', canceled: 'badge-red' } as Record<string, string>)[status] || 'badge-gray'
}

async function doExecute(s: ChanSheet) {
  busyId.value = s.id
  notice.value = ''
  try {
    const r = await executeChanSheet(s.id, { engine: engine.value, mode: mode.value })
    notice.value = r.ok ? `命令单 #${s.id} 已提交（${engine.value} / ${mode.value}）` : `失败：${r.error}`
    await load()
    await loadEngineStatus()   // 执行即探活，台账顺带刷新（只读内存）
  } catch (e: any) {
    errorMsg.value = e?.message || '执行失败'
  } finally {
    busyId.value = null
  }
}

onMounted(() => { load(); loadHealth(); loadScheduler(); loadEngineStatus(); loadReconcile() })
</script>

<template>
  <div>
    <PageHeader title="缠论实盘" :crumbs="['交易', '缠论实盘']">
      <span class="status-chip" :title="health?.message || ''">
        <span class="status-dot" :class="health?.stale === false ? 'online' : 'offline'" />
        缓存截至 {{ health?.target_date || '—' }}
      </span>
      <button class="btn btn-sm" :disabled="refreshing" @click="refreshData">
        {{ refreshing ? '同步中…' : '↻ 同步最新K线' }}
      </button>
      <span class="status-chip">引擎（作用于下一张命令单）</span>
      <select v-model="engine" class="field-select">
        <option v-for="e in ENGINES" :key="e.value" :value="e.value">{{ e.label }}</option>
      </select>
      <select v-model="mode" class="field-select">
        <option value="simulation">仿真</option>
        <option value="live">实盘</option>
      </select>
    </PageHeader>

    <div v-if="errorMsg" class="card chan-msg chan-msg-error">{{ errorMsg }}</div>
    <div v-if="notice" class="card chan-msg chan-msg-ok">{{ notice }}</div>

    <div class="frame" data-test="chan-engine-panel">
      <div class="frame-head">
        <span class="frame-num">00</span>
        <span class="frame-title">交易引擎在线与账户绑定（实盘执行前 fail-closed 校验）</span>
        <div class="frame-actions">
          <span class="status-chip" :title="engineState?.last_error || ''">
            <span class="status-dot" :class="engineState?.online === true ? 'online'
              : engineState?.online === false ? 'offline' : ''" />
            {{ ENGINE_LABEL[engine] || engine }} · {{ onlineText }}
          </span>
          <span class="status-chip" data-test="chan-engine-account"
            :class="{ 'chan-warn-chip': accountShared || accountUnlocked }"
            :title="accountUnlocked
              ? '账户未锁定：实盘执行会被拦下（account_unlocked）——请点「拉取账户」选择后锁定'
              : accountShared
                ? '未配置 chan.account，当前读/下的就是平台那个账户——本页持仓数字属于平台账户'
                : '缠论专属账户（config.chan.account）'">
            {{ accountText }}
          </span>
          <button class="btn btn-sm" data-test="chan-account-fetch" :disabled="bindingBusy"
            @click="openAccounts">拉取账户</button>
          <span class="status-chip" data-test="chan-engine-positions" :title="engineState?.positions?.error || ''">
            <span class="status-dot" :class="engineState?.positions?.ok ? 'online'
              : (engineState?.positions?.at || engineState?.positions?.error) ? 'offline' : ''" />
            {{ positionsText }}
          </span>
          <button class="btn btn-sm" :disabled="probing" @click="probeNow">
            {{ probing ? '探测中…' : '探测引擎' }}</button>
        </div>
      </div>
      <div class="frame-body">
        <div v-if="accountUnlocked || accountShared" class="chan-msg chan-msg-error"
          data-test="chan-account-shared">
          <template v-if="accountUnlocked">
            <b>账户未锁定：下单会被拒绝</b>。缠论不会猜账户（当前会落到
            {{ engineState?.account?.label || '平台默认账号' }}），实盘执行在建连之前就会被
            「account_unlocked」拦下。请点右上角<b>「拉取账户」</b>：
            <template v-if="engine === 'tdx_tq'">
              通达信无法枚举账号，请在下单框<b>手填资金账号</b>后点「校验并锁定」——
              <b>校验通过才写盘</b>（连不上就不写配置）。
            </template>
            <template v-else>
              从柜台/桥返回的清单里选中一个即可锁定（同花顺=交易窗口标题，QMT/掘金=桥）。
            </template>
            写盘即生效、无需重启 Core。
          </template>
          <template v-else>
            当前未配置缠论专属账户（config.chan.account），下面这些持仓与「已用/可卖」数字
            <b>属于平台那个账户</b>，不是缠论独立账户——下单前请确认这是有意共用（已置
            allow_shared_platform: true，属临时逃生口，风险见《用户使用说明》14.3），
            否则锁定缠论自己的账户后再执行。
          </template>
        </div>
        <div class="form-line" style="margin-bottom:6px">
          <span class="form-hint" style="margin:0">
            最近成功：{{ fmtTs(engineState?.last_heartbeat_at) }}
            <template v-if="engineState?.age_seconds != null">（{{ ageText(engineState?.age_seconds) }}）</template>
            ｜最近失败：{{ fmtTs(engineState?.last_failure_at) }}
            <template v-if="engineState?.last_error">｜原因：{{ engineState.last_error }}</template>
            <template v-if="engineState?.offline_since">｜离线自 {{ fmtTs(engineState.offline_since) }}</template>
          </span>
        </div>
        <div class="form-line" style="margin-bottom:6px">
          <span class="form-hint" style="margin:0">
            账户持仓同步：{{ engineState?.positions?.ok ? '正常' : (engineState?.positions?.at ? '读取失败（持仓未知）' : '未探测') }}
            ｜上次成功读取：{{ fmtTs(engineState?.positions?.last_ok_at) }}
            <template v-if="engineState?.positions?.error">｜{{ engineState.positions.error }}</template>
            <template v-if="engineState?.positions?.ok === false && engineState?.positions?.count != null">
              ｜上次读到 {{ engineState.positions.count }} 只（非空仓证据，勿据此下单）</template>
          </span>
        </div>
        <span class="form-hint" style="margin:0">
          实盘执行前会再做一次同样的校验：账户未锁定 / 引擎离线 / 持仓状态未知一律拒绝下单
          （fail-closed），并在命令单「说明」列写明原因；仿真（simulation）不查真账户、不受影响。
          交易互斥按<b>引擎分档</b>：通达信、同花顺同属鼠键档（共用同一个桌面）必须互斥；
          QMT/掘金属桥档、只与同引擎互斥——所以「缠论走通达信 + 平台走 QMT」这类跨档组合
          允许并行。本卡片只读探活（心跳 + 持仓快照），不下单、不改账；不做后台定时探测——
          TDX 探活要抢 TQ 锁，定时扫会与主链实盘抢通道，所以按需点击「探测引擎」即可。
        </span>
        <div v-if="engineState?.positions?.rows?.length" class="card table-wrap" style="margin-top:8px">
          <table>
            <thead><tr><th>账户持仓代码</th><th class="num">持仓数量</th><th class="num">可卖数量</th>
              <th class="num">成本价</th></tr></thead>
            <tbody>
              <tr v-for="p in engineState.positions.rows" :key="p.code">
                <td class="num">{{ p.code }}</td><td class="num">{{ p.volume }}</td>
                <td class="num" :style="{ color: p.available > 0 ? 'inherit' : 'var(--ink-soft)' }">
                  {{ p.available }}</td>
                <td class="num">{{ p.cost ? p.cost.toFixed(2) : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <div class="frame">
      <div class="frame-head"><span class="frame-num">01</span><span class="frame-title">生成命令单（服务端按 v1.2 强制计算数量与纪律闸）</span></div>
      <div class="frame-body">
        <div class="card" style="padding:12px">
          <div class="form-line">
            <label>交易日 <input v-model="form.trade_date" type="date" class="field-select" /></label>
            <label>下单时刻 <input v-model="form.now_time" type="time" class="field-select" /></label>
            <label>代码 <input v-model="form.code" class="field-select" placeholder="6 位代码" /></label>
            <label>名称 <input v-model="form.name" class="field-select" placeholder="可选" /></label>
            <label>信号 <select v-model="form.signal_name" class="field-select">
              <option v-for="v in SIGNAL_OPTIONS" :key="v" :value="v">{{ v }}</option></select></label>
            <label>方向 <select v-model="form.signal_type" class="field-select">
              <option v-for="v in DIRECTIONS" :key="v" :value="v">{{ v }}</option></select></label>
          </div>
          <div class="form-line">
            <label>入场价 <input v-model.number="form.entry_price" type="number" step="0.01" class="field-select" /></label>
            <label>止损价 <input v-model.number="form.stop_price" type="number" step="0.01" class="field-select" /></label>
            <label>ATR14 <input v-model.number="form.atr" type="number" step="0.01" class="field-select" /></label>
            <label v-if="form.signal_type === 'REDUCE' || form.signal_type === 'CLOSE'">
              卖出数量 <input v-model.number="form.sell_qty" type="number" step="100" min="100" class="field-select" placeholder="整手 ≥100" /></label>
            <label>账户总资产 <input v-model.number="form.total_asset" type="number" step="1000" class="field-select" /></label>
            <label>大盘状态 <select v-model="form.market_state" class="field-select">
              <option v-for="o in MARKET_OPTIONS" :key="o.value" :value="o.value">{{ o.label }}</option></select></label>
          </div>
          <div class="form-line">
            <label>月回撤 <input v-model.number="form.monthly_dd" type="number" step="0.01" class="field-select" /></label>
            <label>年回撤 <input v-model.number="form.yearly_dd" type="number" step="0.01" class="field-select" /></label>
            <button class="btn btn-sm btn-primary" :disabled="building" @click="doBuild">
              {{ building ? '计算中…' : '生成命令单' }}</button>
          </div>
          <div v-if="gateInfo" class="gate-ok">{{ gateInfo }}</div>
          <div class="form-hint">数量按 v1.2 单票仓位 × 账户总资产 ÷ 入场价计算并取整到 100 股；
            不足 100 股、④档、空头 0 仓、频率/回撤闸触发时会被直接拒绝，调用方传值一律不采信。
            大盘状态留空时按交易日从 vendored 上证缓存自动取数（PIT）；下单时刻仅买入（OPEN/ADD）
            受铁律时段约束，卖出/止损不受限；执行时会按当前上海时间再次复核买入时段。</div>
        </div>
      </div>
    </div>

    <div class="frame">
      <div class="frame-head"><span class="frame-num">02</span><span class="frame-title">盘中入场确认（30分MACD金叉+底分型，vendored 判据）</span></div>
      <div class="frame-body">
        <div class="form-line">
          <label>确认代码 <input v-model="intraCodes" class="field-select chan-codes"
            placeholder="逗号分隔；留空取当日命令单代码" /></label>
          <label class="form-check"><input v-model="intraForming" type="checkbox" />
            含未收盘根（信号可能反复）</label>
          <button class="btn btn-sm btn-primary" :disabled="intraBusy" @click="doIntraday">
            {{ intraBusy ? '判定中…' : '运行入场确认' }}</button>
          <span v-if="intraSummary" class="form-hint" style="margin:0">{{ intraSummary }}</span>
        </div>
        <div v-if="intraError" class="card" style="padding:10px 12px;color:var(--red);margin-top:8px">{{ intraError }}</div>
        <div v-if="intraRows.length" class="card table-wrap" style="margin-top:8px">
          <table>
            <thead><tr>
              <th>代码</th><th>名称</th><th>确认</th><th>判定依据</th><th class="num">30分钟根数</th>
            </tr></thead>
            <tbody>
              <tr v-for="r in intraRows" :key="r.code">
                <td class="num">{{ r.code }}</td><td>{{ r.name || '—' }}</td>
                <td><span class="badge" :class="r.status === 'insufficient' ? 'badge-gray'
                  : r.entry_ok ? 'badge-red' : 'badge-blue'">
                  {{ r.status === 'insufficient' ? '数据不足' : (r.entry_ok ? '触发' : '未触发') }}</span></td>
                <td class="detail-cell" :title="r.detail">{{ r.detail }}</td>
                <td class="num">{{ r.bars }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="form-hint">核心池与备选池同一判定标准，不因「备选」降标准；触发仅代表 30 分钟入场信号成立，
          仍须按纪律复核大盘仓位上限 / ATR 档位反推仓位 / 单笔风险 ≤0.6%，入场即设止损只上不下。
          数据来自「同步最新K线」补齐的 30 分钟K（平台 TQ 通道）。</p>
      </div>
    </div>

    <div class="frame">
      <div class="frame-head">
        <span class="frame-num">03</span><span class="frame-title">自动调度（30 分钟根收盘：刷新 → 止盈建单 → 触发检测 → 14:30 自动生成 OPEN 单）</span>
        <div class="frame-actions">
          <span class="status-chip">
            <span class="status-dot" :class="sched?.enabled ? 'online' : 'offline'" />
            {{ sched?.enabled ? '调度中' : '已停用' }}
          </span>
          <span class="status-chip">
            <span class="status-dot" :class="sched?.auto_trade_enabled ? 'online' : 'offline'" />
            自动交易{{ sched?.auto_trade_enabled ? '开' : '关' }}
          </span>
          <button class="btn btn-sm" :disabled="schedBusy" @click="toggleScheduler">
            {{ sched?.enabled ? '停用调度' : '启用调度' }}</button>
          <button class="btn btn-sm" :disabled="schedBusy" @click="toggleAutoTrade">
            {{ sched?.auto_trade_enabled ? '关闭自动交易' : '开启自动交易' }}</button>
        </div>
      </div>
      <div class="frame-body">
        <div class="form-line">
          <span class="form-hint" style="margin:0">
            今日候选 {{ (sched?.today?.candidates as any[])?.length ?? 0 }} 只（三步法闸通过且缠论买点成立）｜
            已处理 bar：{{ (sched?.today?.boundaries_done as string[])?.join('、') || '—' }}｜
            下一 bar：{{ sched?.next_bar_close || '—' }}
            <template v-if="sched?.today?.candidates_error">｜{{ sched?.today?.candidates_error }}</template>
          </span>
        </div>
        <div v-if="(sched?.today?.triggers as any[])?.length" class="card table-wrap" style="margin-top:8px">
          <table>
            <thead><tr><th>bar 收盘</th><th>触发标的</th><th>判定依据</th></tr></thead>
            <tbody>
              <tr v-for="(t, i) in sched!.today.triggers" :key="i">
                <td class="num">{{ t.boundary }}</td>
                <td>{{ t.codes.join('、') }}</td>
                <td class="detail-cell">{{ Object.values(t.detail || {}).join('；') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="(sched?.today?.sheets_created as any[])?.length" class="form-hint" style="margin-top:8px">
          自动生成命令单：{{ (sched!.today.sheets_created as any[]).map(s => `#${s.sheet_id} ${s.code} ${s.signal_name} ${s.quantity}股`).join('；') }}
          （{{ sched?.auto_trade_enabled ? '自动批准/执行' : 'draft，待人工确认 + 窗口内执行' }}）</div>
        <div v-if="(sched?.today?.tp_created as any[])?.length" class="form-hint" style="margin-top:8px">
          持仓止盈/止损自动建单：{{ (sched!.today.tp_created as any[]).map(s => `#${s.sheet_id} ${s.code} ${s.signal_name} ${s.quantity}股`).join('；') }}
          （{{ sched?.auto_trade_enabled ? '自动批准/执行' : 'draft，待人工确认 + 执行' }}）</div>
        <div v-if="(sched?.today?.forming_alerts as any[])?.length" class="form-hint" style="margin-top:8px;color:var(--orange)">
          成型根告警（未收盘，仅提醒、未执行、不建单；同标的同档次当日只提醒一次）：
          {{ (sched!.today.forming_alerts as any[]).map(a => `${a.code} ${a.level}`).join('；') }}</div>
        <div v-if="(sched?.today?.auto_executed as any[])?.length" class="form-hint" style="margin-top:8px">
          自动交易已提交：{{ (sched!.today.auto_executed as any[]).map(s => `#${s.sheet_id} ${s.code} ${s.status}`).join('；') }}</div>
        <div v-if="(sched?.today?.auto_errors as any[])?.length" class="form-hint" style="margin-top:8px;color:var(--red)">
          自动交易失败：{{ (sched!.today.auto_errors as any[]).map(s => `#${s.sheet_id} ${s.code || ''} ${s.error}`).join('；') }}</div>
        <p class="form-hint">候选池 = 当日「三步法闸通过（威科夫≥2 + 均线可操作）且缠论买点成立」的标的；
          0 触发不建单（宁可空仓等待）；默认命令单停留在 draft，人工确认后窗口内执行。
          调度默认开（config chan.scheduler_enabled；只产草稿，不自动下单），此处开关仅本进程生效。
          自动交易默认关（config chan.auto_trade_enabled）；开启后调度单自动批准+执行，
          但纪律闸、14:30-14:50 买入窗口、栏目互斥（主链实盘运行中禁止缠论实盘下单）仍生效。</p>
      </div>
    </div>

    <div class="frame">
      <div class="frame-head"><span class="frame-num">04</span><span class="frame-title">待审批（独立队列，不写主链）</span></div>
      <div class="frame-body">
        <ChanApprovalPanel :sheets="sheets" :busy-id="busyId"
          @approved="load" @error="m => errorMsg = m" />
      </div>
    </div>

    <div class="frame">
      <div class="frame-head"><span class="frame-num">05</span><span class="frame-title">命令单列表</span></div>
      <div class="frame-body">
        <div class="form-line" style="margin-bottom:8px">
          <label class="form-check"><input v-model="showHidden" type="checkbox"
            data-test="chan-sheet-show-hidden" @change="load()" />
            显示已隐藏（归档）</label>
          <span class="form-hint" style="margin:0">
            已提交柜台或已成交的单不能删除（审计链要保留），只能隐藏归档；隐藏不动订单状态。
          </span>
        </div>
        <TableToolbar :filters="filterSpecs" :keyword="{ label: '代码/信号' }"
          :search-text="searchText" :filter-state="filterState"
          :displayed-count="displayedCount" :total-count="totalCount"
          @update:search-text="v => searchText = v"
          @update:filter-state="v => filterState = v" @reset="reset" />
        <div class="card table-wrap">
          <table>
            <thead><tr><th v-for="c in columns" :key="c.key" @click="toggleSort(c.key)">{{ c.label }}</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="r in pagedRows" :key="r.id">
                <td class="num">{{ r.id }}</td><td class="num">{{ r.trade_date }}</td>
                <td class="num">{{ r.code }}</td><td>{{ r.name }}</td>
                <td>{{ r.signal_name }}</td><td>{{ r.signal_type }}</td>
                <td class="num">{{ r.target_ratio != null ? (Number(r.target_ratio) * 100).toFixed(1) + '%' : '—' }}</td>
                <td class="num">{{ orderQuantity(r) ?? '—' }}</td>
                <td class="num">{{ r.stop_price ?? '—' }}</td>
                <td><span class="badge" :class="statusBadge(r.status)">{{ r.status }}</span>
                  <span v-if="r.hidden" class="badge badge-gray" style="margin-left:4px"
                        :title="`隐藏于 ${r.hidden_at || ''}${r.hidden_reason ? '：' + r.hidden_reason : ''}`">已隐藏</span></td>
                <td>{{ r.engine || '—' }}</td>
                <td class="detail-cell" :title="r.note || ''">{{ r.note || '—' }}</td>
                <td>
                  <button class="btn btn-sm" :disabled="r.status !== 'approved' || busyId === r.id"
                          @click="doExecute(r)">执行</button>
                  <button v-if="r.status === 'submitted'" class="btn btn-sm"
                          style="margin-left:6px" @click="openFill(r)">回执</button>
                  <button v-if="canDelete(r)" class="btn btn-sm"
                          style="margin-left:6px" data-test="chan-sheet-delete"
                          :disabled="sheetBusyId === r.id" @click="removeSheet(r)">删除</button>
                  <template v-else-if="canArchive(r)">
                    <button v-if="!r.hidden" class="btn btn-sm" style="margin-left:6px"
                            data-test="chan-sheet-hide"
                            :disabled="sheetBusyId === r.id" @click="toggleSheetHidden(r, true)">隐藏</button>
                    <button v-else class="btn btn-sm" style="margin-left:6px"
                            data-test="chan-sheet-unhide"
                            :disabled="sheetBusyId === r.id" @click="toggleSheetHidden(r, false)">恢复</button>
                  </template>
                </td>
              </tr>
              <tr v-if="!pagedRows.length"><td colspan="13" class="empty-state">暂无命令单</td></tr>
            </tbody>
          </table>
        </div>
        <TablePager :page="page" :page-size="pageSize" :total-pages="totalPages"
          :displayed-count="displayedCount" :total-count="totalCount"
          @update:page="setPage" @update:page-size="setPageSize" />
      </div>
    </div>

    <div class="frame">
      <div class="frame-head"><span class="frame-num">06</span><span class="frame-title">持仓监控（vendored 止盈止损判定，仅独立线成交单）</span></div>
      <div class="frame-body">
        <div class="form-line" style="margin-bottom:10px">
          <label>判定日 <input v-model="holdingsAsOf" type="date" class="field-select" /></label>
          <button class="btn btn-sm" @click="loadHoldings">刷新判定</button>
          <span class="form-hint" style="margin:0">
            {{ holdingsMeta ? `判定日 ${holdingsMeta.asof}｜大盘跌幅 ${holdingsMeta.market_drop != null ? (Number(holdingsMeta.market_drop) * 100).toFixed(2) + '%' : '—'}` : '' }}
          </span>
        </div>
        <div v-if="holdingsMeta?.note" class="card" style="padding:12px;color:var(--ink-soft);font-size:12px">{{ holdingsMeta.note }}</div>
        <div class="card table-wrap">
          <table>
            <thead><tr>
              <th>代码</th><th>名称</th><th>持仓</th><th class="num">成本</th><th class="num">现价</th>
              <th class="num">盈亏</th><th>信号</th><th>操作</th><th>判定依据</th>
            </tr></thead>
            <tbody>
              <tr v-for="h in holdings" :key="h.code"
                  :style="h.reconcile ? { background: 'rgba(196,30,58,0.06)' } : undefined">
                <td class="num">{{ h.code }}</td>
                <td>
                  {{ h.name || '—' }}
                  <span v-if="h.reconcile" class="badge badge-red"
                        :title="`对账：${h.reconcile.kind_text}，缠论 ${h.reconcile.chan_qty} / 柜台 ${h.reconcile.broker_qty}（差 ${h.reconcile.diff}）`">对账差异</span>
                </td>
                <td class="num">{{ h.quantity }}</td>
                <td class="num">{{ h.entry_price?.toFixed(2) }}</td>
                <td class="num">{{ h.price?.toFixed(2) }}</td>
                <td class="num" :style="{color: Number(h.pnl) >= 0 ? 'var(--red)' : 'var(--green)'}">
                  {{ (Number(h.pnl) * 100).toFixed(2) }}%</td>
                <td><span class="badge" :class="h.signal === '止损' ? 'badge-red' : h.signal === '止盈' ? 'badge-green' : h.signal === '成型根告警' ? 'badge-orange' : 'badge-blue'">{{ h.signal }}</span></td>
                <td>{{ h.action }}</td><td class="detail-cell" :title="h.detail">{{ h.detail }}</td>
              </tr>
              <tr v-if="!holdings.length"><td colspan="9" class="empty-state">独立线暂无已成交持仓（对 submitted 单做成交回执后出现）</td></tr>
            </tbody>
          </table>
        </div>

        <div class="card" style="padding:12px;margin-top:12px">
          <div class="form-line" style="margin-bottom:8px">
            <span class="frame-title" style="font-size:13px">持仓对账（缠论台账 ⇄ 柜台真实持仓，只告警不改账）</span>
            <button class="btn btn-sm" :disabled="reconcileBusy" @click="doReconcile">
              {{ reconcileBusy ? '对账中…' : '立即对账' }}
            </button>
            <span class="form-hint" style="margin:0">
              {{ reconcile?.last_run_at ? `最近 ${reconcile.last_run_at.replace('T', ' ')}｜` : '尚未对账｜' }}
              {{ reconcile?.last_result
                  ? (reconcile.last_result.ok
                      ? `差异 ${reconcile.n_open} 条（新增告警 ${reconcile.last_result.n_new_alert ?? 0}）`
                      : `读取失败：${reconcile.last_result.error}`)
                  : '结果未知' }}
            </span>
          </div>
          <div class="form-hint" style="margin:0 0 8px">{{ reconcile?.rule || '' }}</div>
          <div v-if="reconcile?.open?.length" class="card table-wrap">
            <table>
              <thead><tr>
                <th>代码</th><th>名称</th><th>差异类型</th><th class="num">缠论台账</th>
                <th class="num">柜台持仓</th><th class="num">可卖</th><th class="num">差额</th>
                <th class="num">连续</th><th>处理</th>
              </tr></thead>
              <tbody>
                <tr v-for="d in reconcile.open" :key="d.code + d.kind">
                  <td class="num">{{ d.code }}</td><td>{{ d.name || '—' }}</td>
                  <td><span class="badge badge-red">{{ d.kind_text }}</span></td>
                  <td class="num">{{ d.chan_qty }}</td><td class="num">{{ d.broker_qty }}</td>
                  <td class="num">{{ d.broker_available ?? '—' }}</td>
                  <td class="num" style="color:var(--red)">{{ d.diff > 0 ? '+' : '' }}{{ d.diff }}</td>
                  <td class="num">{{ d.days }} 日</td>
                  <td>
                    <button v-if="d.allow_fix" class="btn btn-sm" :disabled="reconcileBusy"
                            @click="openFix(d)">以柜台为准修正</button>
                    <span v-else class="form-hint" style="margin:0">
                      需连续 {{ reconcile.fix_min_days }} 日差异
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="empty-state">无未处理差异（盘前 09:20 / 盘后 15:10-15:30 自动对账）</div>
        </div>
      </div>
    </div>

    <div v-if="fixTarget" class="modal-mask" @click.self="fixTarget = null">
      <div class="card modal-box" style="min-width:520px">
        <div class="frame-title" style="margin-bottom:10px">
          以柜台为准修正 · {{ fixTarget.code }} {{ fixTarget.name || '' }}
        </div>
        <div class="form-hint" style="margin:0 0 10px">
          缠论台账 {{ fixTarget.chan_qty }} 股 / 柜台 {{ fixTarget.broker_qty }} 股（{{ fixTarget.kind_text }}，
          连续 {{ fixTarget.days }} 日）。修正会写一张「对账人工修正」调整单把台账对齐柜台，
          <b>不会下任何真实委托</b>，并记录操作人、时间、改前改后与原因。
        </div>
        <div class="form-line">
          <label>操作人 <input v-model="fixForm.operator" class="field-select" placeholder="必填" /></label>
          <label>修正价 <input v-model="fixForm.price" type="number" step="0.01"
                             class="field-select" placeholder="留空=柜台成本价" /></label>
        </div>
        <div class="form-line">
          <label style="flex:1">原因 <input v-model="fixForm.reason" class="field-select"
                     placeholder="必填，例如：柜台已成交但回执未回填" /></label>
        </div>
        <div class="form-line" style="justify-content:flex-end">
          <button class="btn btn-sm" @click="fixTarget = null">取消</button>
          <button class="btn btn-sm btn-primary" :disabled="reconcileBusy" @click="doFix">确认修正</button>
        </div>
      </div>
    </div>

    <div v-if="fillTarget" class="modal-mask" @click.self="fillTarget = null">
      <div class="card modal-box">
        <div class="frame-title" style="margin-bottom:12px">成交回执 · 命令单 #{{ fillTarget.id }}（{{ fillTarget.code }}）</div>
        <div class="form-line">
          <label>成交数量 <input v-model.number="fillForm.filled_qty" type="number" step="100" class="field-select" /></label>
          <label>成交价 <input v-model.number="fillForm.filled_price" type="number" step="0.01" class="field-select" /></label>
          <label>券商单号 <input v-model="fillForm.broker_order_id" class="field-select" placeholder="可选" /></label>
        </div>
        <div class="form-line" style="justify-content:flex-end">
          <button class="btn btn-sm" @click="fillTarget = null">取消</button>
          <button class="btn btn-sm btn-primary" @click="doFill">确认回执</button>
        </div>
      </div>
    </div>

    <div v-if="accountList" class="modal-mask" @click.self="accountList = null">
      <div class="card modal-box" data-test="chan-account-modal" style="min-width:560px">
        <div class="frame-title" style="margin-bottom:8px">
          拉取账户 · {{ ENGINE_LABEL[accountList.engine] || accountList.engine }}</div>
        <div class="form-hint" style="margin:0 0 10px">{{ accountList.note }}</div>
        <div class="form-hint" style="margin:0 0 10px">
          锁定前会先<b>校验</b>该账号（真连一次柜台/桥），<b>校验通过才写盘</b>；
          写盘即生效、无需重启 Core（执行链每次执行都重新解析同一份 config.chan.account）。
        </div>
        <div v-if="accountErr" class="chan-msg chan-msg-error">{{ accountErr }}</div>
        <div class="card table-wrap">
          <table>
            <thead><tr><th>引擎</th><th>账户 / 窗口</th><th>名称</th><th>可达</th>
              <th>归属</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="c in accountList.candidates" :key="c.engine + c.account">
                <td>{{ ENGINE_LABEL[c.engine] || c.engine }}</td>
                <td class="num">{{ c.account }}</td>
                <td>{{ c.label }}</td>
                <td>
                  <span class="status-dot" :class="c.reachable === true ? 'online'
                    : c.reachable === false ? 'offline' : ''" />
                  {{ c.reachable === true ? '可达' : c.reachable === false ? '不可达' : '未知' }}
                </td>
                <td>{{ c.selected ? '当前生效' : '—' }}</td>
                <td>
                  <button class="btn btn-sm" :disabled="bindingBusy || c.selected"
                    @click="doBindAccount(c)">锁定为缠论专属</button>
                </td>
              </tr>
              <tr v-if="!accountList.candidates.length">
                <td colspan="6" class="empty-state">没有枚举到候选账户（可手填后锁定）</td></tr>
            </tbody>
          </table>
        </div>
        <div class="form-line" style="margin-top:10px">
          <label>手填账号 / 窗口标题
            <input v-model="accountManual" class="field-select"
              data-test="chan-account-manual"
              :placeholder="engine === 'tdx_tq' ? '通达信资金账号，如 8899001234'
                : engine === 'ths_ui' ? '交易窗口标题，如 网上股票交易系统5.0'
                : '桥地址，如 http://127.0.0.1:8791'" /></label>
          <button class="btn btn-sm" :disabled="bindingBusy || !accountManual.trim()"
            @click="doBindManual">校验并锁定</button>
        </div>
        <div class="form-line" style="justify-content:flex-end">
          <button class="btn btn-sm" @click="accountList = null">关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.field-select { padding:4px 10px; border:1px solid var(--line); border-radius:var(--radius);
  background:var(--card-bg); color:var(--ink); font-size:12px; }
.chan-msg { padding:10px 12px; margin-bottom:12px; font-size:12.5px; border-radius:var(--radius); }
.chan-msg-error { color:var(--red); background:var(--red-wash); border:1px solid var(--red); }
.chan-msg-ok { color:var(--ink); background:var(--green-wash); border:1px solid var(--green); }
.form-line { display:flex; flex-wrap:wrap; gap:10px 16px; align-items:center; margin-bottom:10px; }
.form-line label { display:inline-flex; align-items:center; gap:6px; color:var(--ink-soft); font-size:12px; }
.form-line .field-select { width:auto; min-width:88px; }
.form-hint { color:var(--ink-soft); font-size:12px; margin-top:10px; line-height:1.6; }
.chan-warn-chip { color:var(--red); border-color:var(--red); background:var(--red-wash); }
.gate-ok { color:var(--green); font-size:12px; margin-top:8px; }
.detail-cell { max-width:340px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; color:var(--ink-soft); }
.chan-codes { min-width:260px; }
.form-check { cursor:pointer; }
.modal-mask { position:fixed; inset:0; background:rgba(0,0,0,.4); display:flex;
  align-items:center; justify-content:center; z-index:1000; }
.modal-box { padding:18px; min-width:420px; }
</style>
