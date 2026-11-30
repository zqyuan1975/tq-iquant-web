<script setup lang="ts">
import { onMounted, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import TableToolbar from '../components/TableToolbar.vue'
import TablePager from '../components/TablePager.vue'
import ChanApprovalPanel from './ChanApprovalPanel.vue'
import { useTable } from '../composables/useTable'
import {
  getChanSheets, buildChanSheet, executeChanSheet, getChanHoldings, fillChanSheet,
  getChanDataHealth, refreshChanData, runChanIntraday,
  getChanScheduler, toggleChanScheduler, toggleChanAutoTrade,
  type ChanSheet, type ChanHoldingRow, type ChanDataHealth,
  type ChanIntradayRow, type ChanSchedulerStatus,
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
    sheets.value = await getChanSheets(statusFilter.value || undefined)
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
  } catch (e: any) {
    errorMsg.value = e?.message || '执行失败'
  } finally {
    busyId.value = null
  }
}

onMounted(() => { load(); loadHealth(); loadScheduler() })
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
                <td><span class="badge" :class="statusBadge(r.status)">{{ r.status }}</span></td>
                <td>{{ r.engine || '—' }}</td>
                <td>
                  <button class="btn btn-sm" :disabled="r.status !== 'approved' || busyId === r.id"
                          @click="doExecute(r)">执行</button>
                  <button v-if="r.status === 'submitted'" class="btn btn-sm"
                          style="margin-left:6px" @click="openFill(r)">回执</button>
                </td>
              </tr>
              <tr v-if="!pagedRows.length"><td colspan="12" class="empty-state">暂无命令单</td></tr>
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
              <tr v-for="h in holdings" :key="h.code">
                <td class="num">{{ h.code }}</td><td>{{ h.name || '—' }}</td>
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
.gate-ok { color:var(--green); font-size:12px; margin-top:8px; }
.detail-cell { max-width:340px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; color:var(--ink-soft); }
.chan-codes { min-width:260px; }
.form-check { cursor:pointer; }
.modal-mask { position:fixed; inset:0; background:rgba(0,0,0,.4); display:flex;
  align-items:center; justify-content:center; z-index:1000; }
.modal-box { padding:18px; min-width:420px; }
</style>
