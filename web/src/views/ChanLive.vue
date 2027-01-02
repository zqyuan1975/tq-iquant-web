<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import TableToolbar from '../components/TableToolbar.vue'
import TablePager from '../components/TablePager.vue'
import ChanApprovalPanel from './ChanApprovalPanel.vue'
import ChanDrill from './ChanDrill.vue'
import { useTable } from '../composables/useTable'
import { engineLabel, chanOrderStatusLabel, chanSignalTypeLabel } from '../utils/uiLabels'
import {
  getChanSheets, buildChanSheet, executeChanSheet, retryChanSheet, getChanHoldings, fillChanSheet,
  deleteChanSheet, hideChanSheet, voidChanSheet, reconcileFrozenChanSheet,
  type ChanFrozenReconcileResult,
  getChanDataHealth, refreshChanData, runChanIntraday,
  getChanScheduler, toggleChanScheduler, toggleChanAutoTrade,
  getChanEngineStatus, probeChanEngine, listChanAccounts, bindChanAccount,
  getChanReconcile, runChanReconcile, fixChanReconcile,
  type ChanSheet, type ChanHoldingRow, type ChanDataHealth,
  type ChanIntradayRow, type ChanSchedulerStatus,
  type ChanEngineStatus, type ChanEngineState,
  type ChanAccountList, type ChanAccountCandidate,
  type ChanReconcileStatus, type ChanReconcileItem,
  getChanBlacklist, blockChanCode, releaseChanCode, liquidateChanCode,
  type ChanBlacklistStatus, type ChanBlacklistEntry,
  getChanMonitor, type ChanMonitorSnapshot,
  getChanUniverse, rebuildChanUniverse, type ChanUniverseStatus,
  getChanEntryProfile, setChanEntryProfile, type ChanEntryProfile, type ChanEntryProfileMode,
} from '../api/chan'

// ---- 自动调度器（30 分钟根收盘） ----
const sched = ref<ChanSchedulerStatus | null>(null)
const schedBusy = ref(false)
// ---- 演练 / 教程（独立全屏层，不接入实盘面板状态） ----
const drillOpen = ref(false)
const drillEverOpened = ref(false)
function openDrill() {
  drillEverOpened.value = true
  drillOpen.value = true
}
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

// ---- 入场口径档位（strict / loose，2026-12-02）：常驻显示，切换只影响新信号 ----
const entryProfile = ref<ChanEntryProfile | null>(null)
const profileBusy = ref(false)
const profileTitle = computed(() => {
  const p = entryProfile.value
  if (!p) return '口径档位未读取'
  const on = p.gates.filter(g => g.enabled).map(g => g.label)
  return `${p.entry_profile_label}：参与筛选的闸 ${on.length}/${p.gates.length}` +
    (on.length ? `（${on.join('、')}）` : '（六道入场闸全部关闭）') +
    '\n宽松档仍保留：ATR 止损夹取、四档仓位、单笔风险 0.6%、组合约束、' +
    '连亏/周止损/月回撤熔断、三步法前置闸、ATR 不可用不开仓。'
})
async function loadEntryProfile() {
  try { entryProfile.value = await getChanEntryProfile() }
  catch { entryProfile.value = null }
}
const ENTRY_PROFILE_ORDER: ChanEntryProfileMode[] = ['strict', 'loose', 'doc']
const ENTRY_PROFILE_LABEL: Record<ChanEntryProfileMode, string> = {
  strict: '严格口径', loose: '宽松口径', doc: '文档口径',
}
async function switchEntryProfileTo(target: ChanEntryProfileMode) {
  const cur = entryProfile.value
  if (!cur || target === cur.entry_profile) return
  const next = target
  const label = ENTRY_PROFILE_LABEL[next]
  const msg = next === 'loose'
    ? '切到宽松口径：关闭周线↑、成交额门槛、结构目标位+R、市场宽度、成长股禁买线、' +
      '同板块≤2 六道入场闸，并关闭时间止损与假突破减半（复现 11 月上线版出票行为）。\n' +
      '止损/仓位/熔断/三步法前置闸仍全部生效；在途单继续按建单时口径执行。\n确认切换？'
    : next === 'doc'
      ? '切到文档口径：六道入场闸与时间止损/假突破减半全部恢复（同严格档），' +
        '仅关闭威科夫≥2 与均线≥5 两道三步法前置闸——复现投资纪律 v1.0 文档的选股口径。\n' +
        '妖股闸/止损/仓位/熔断仍全部生效；在途单继续按建单时口径执行。\n确认切换？'
      : '切回严格口径：六道入场闸与威科夫/均线闸全部恢复（全闸），时间止损与假突破减半随之恢复。\n' +
        '在途单继续按建单时口径执行。\n确认切换？'
  if (!window.confirm(msg)) return
  const operator = (window.prompt('操作人（审计留痕，2–40 字）') || '').trim()
  if (!operator) return
  const reason = (window.prompt('切换原因（审计留痕）') || '').trim()
  if (!reason) return
  profileBusy.value = true
  try {
    entryProfile.value = await setChanEntryProfile({ entry_profile: next, operator, reason })
    notice.value = `口径已切到${label}：只对新信号生效，在途单仍按原口径执行`
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '口径切换失败'
  } finally { profileBusy.value = false }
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

// ---- 候选票池（缠论自有筛选口径） ----
const universe = ref<ChanUniverseStatus | null>(null)
const universeBusy = ref(false)
async function loadUniverse() {
  try { universe.value = await getChanUniverse() }
  catch { universe.value = null }
}
async function refreshUniverse() {
  if (!universe.value?.enabled) {
    errorMsg.value = '票池重建默认关闭（配置未启用）：'
      + '当前票池 = 已缓存 K 线标的集合，未做全市场重建'
    return
  }
  universeBusy.value = true
  notice.value = ''
  errorMsg.value = ''
  try {
    const r: any = await rebuildChanUniverse()
    if (r?.ok) notice.value = `候选票池已重建：全市场 ${r.requested ?? '—'} → 达标 ${(r.codes || []).length} 只（新增 ${(r.added || []).length}）`
    else errorMsg.value = `票池重建未完成：${r?.message || r?.reason_code || '未知原因'}`
    await loadUniverse()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '票池重建失败'
  } finally { universeBusy.value = false }
}
const universeText = computed(() => {
  const u = universe.value
  if (!u) return '票池：—'
  if (!u.enabled) return '票池：冻结缓存（重建未启用）'
  return `票池：${u.effective_codes} 只（缓存 ${u.cache_codes} + 重建 ${u.selected_codes}）`
})
const UNIVERSE_SOURCE_LABEL: Record<string, string> = {
  cache_files: '已缓存 K 线标的（冻结）',
  tq_full_market: '全市场重建',
}
const universeSourceText = computed(() =>
  UNIVERSE_SOURCE_LABEL[universe.value?.source || ''] || '—')
const chanThresholdText = computed(() => {
  const t: any = universe.value?.chan_thresholds || {}
  return `总市值 主板${t['市值下限_主板亿'] ?? '—'}亿/创业板${t['市值下限_创业板亿'] ?? '—'}亿/`
    + `科创板${t['市值下限_科创板亿'] ?? '—'}亿；换手率 ${fmtRange(t['换手率区间'])}；`
    + `近20日均额 ${t['日均成交额亿'] ?? '—'}亿×量能系数；风险闸 剔 ST/退市、妖股/暴雷判据；次新不剔除`
})
// 实盘出池容量（chan.pool.max_live_codes，默认 3，0=不限）：只约束参与建单的 live_pool
const liveCapText = computed(() => {
  const cap = universe.value?.max_live_codes
  return cap === 0 ? '实盘出池上限：不限（0=多给候选、人工筛）' : `实盘出池上限：${cap ?? 3} 只（0=不限）`
})
function fmtRange(v: any): string {
  if (!Array.isArray(v) || v.length < 2) return '—'
  return `${(Number(v[0]) * 100).toFixed(1)}%–${(Number(v[1]) * 100).toFixed(1)}%`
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

/** 上海墙上时间（Asia/Shanghai）：本机时区无关，按 +08:00 折算后用本地 get* 读取 */
function shanghaiDate(): Date {
  const now = new Date()
  return new Date(now.getTime() + (now.getTimezoneOffset() + 480) * 60000)
}
function shanghaiToday(): string {
  const d = shanghaiDate()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

const sheets = ref<ChanSheet[]>([])
const holdings = ref<ChanHoldingRow[]>([])
const holdingsMeta = ref<{ asof: string; market_drop: number | null; note?: string } | null>(null)
const holdingsAsOf = ref(shanghaiToday())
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
const MODE_LABEL: Record<string, string> = { live: '实盘', simulation: '仿真' }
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
function fmtMoney(v: number | null | undefined): string {
  if (v == null || Number.isNaN(Number(v))) return '—'
  return `¥${Number(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}
// 资产与持仓同一台账：探活成功后显示总资产/可用资金；失败显示原因（不空白）。
const assetsText = computed(() => {
  const a = engineState.value?.assets
  if (!a || (!a.at && !a.last_ok_at)) return '账户资产 未探测'
  if (!a.ok) {
    const last = a.total_asset != null ? `（上次 ${fmtMoney(a.total_asset)}）` : ''
    return `账户资产 读取失败${last}`
  }
  const parts: string[] = []
  if (a.total_asset != null) parts.push(`总资产 ${fmtMoney(a.total_asset)}`)
  if (a.available != null) parts.push(`可用 ${fmtMoney(a.available)}`)
  return parts.length ? parts.join('｜') : '账户资产 读取失败（通道无资产字段）'
})
const accountScope = computed(() => engineState.value?.account?.platform_scope || null)
// 三态：same=与平台同一账户 / different=已隔离 / unknown=无法判定（按可能共用）
const scopeState = computed<'same' | 'different' | 'unknown'>(() => {
  const s = accountScope.value?.state
  return s === 'same' || s === 'different' || s === 'unknown' ? s : 'unknown'
})
const accountText = computed(() => {
  const a = engineState.value?.account
  if (!a) return '账户 未知'
  if (a.locked === false) return `账户 未锁定（共用 ${a.label}）`
  const suffix = scopeState.value === 'different' ? '（已隔离）'
    : scopeState.value === 'same' ? '（与平台同一账户）' : '（是否共用无法判定）'
  return `账户 ${a.label}${suffix}`
})
const accountShared = computed(() => scopeState.value === 'same')
const accountMaybeShared = computed(() => scopeState.value === 'unknown')
const accountUnlocked = computed(() => engineState.value?.account?.locked === false)
const accountRisk = computed(() => accountUnlocked.value || accountShared.value || accountMaybeShared.value)
const accountScopeTitle = computed(() => {
  if (accountUnlocked.value) return '账户未锁定：实盘执行会被拦下（account_unlocked）——请点「拉取账户」选择后锁定'
  if (accountShared.value) return '平台与缠论配置的是同一个资金账号：资金与持仓共用（互斥只防同时下单）'
  if (accountMaybeShared.value) return accountScope.value?.basis || '任一侧账号为空，无法判定是否与平台共用'
  return '平台与缠论配置的账号不同：账户已隔离'
})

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

const autoProbed = new Set<string>()

async function loadEngineStatus() {
  try {
    engineStatus.value = await getChanEngineStatus(mode.value)
    // 首次打开页面（本进程台账为空）自动探一次：对齐平台引擎卡的实时资产展示。
    // 只对默认引擎做一次，避免页面加载把其它通道全部拉起来。
    const st = engineState.value
    const key = `${engine.value}:${mode.value}`
    if (st && st.online == null && !autoProbed.has(key)
        && engine.value === (engineStatus.value.default_engine || 'tdx_tq')) {
      autoProbed.add(key)
      await probeNow(true)
    }
  } catch { engineStatus.value = null }
}

async function probeNow(silent = false) {
  probing.value = true
  errorMsg.value = ''
  try {
    await probeChanEngine({ engine: engine.value, mode: mode.value })
    if (!silent) {
      notice.value = `已探测 ${ENGINE_LABEL[engine.value] || engine.value}（${MODE_LABEL[mode.value] || mode.value}）`
    }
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
    const st = b.platform_scope?.state
    const scopeText = st === 'same' ? '与平台同一账户（资金与持仓共用，未隔离）'
      : st === 'different' ? '已与平台隔离'
      : '是否与平台共用无法判定（任一侧账号为空）'
    notice.value = `已锁定 ${ENGINE_LABEL[engine.value] || engine.value} 账户 ${b.label}（${scopeText}）`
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
  return shanghaiDate().toTimeString().slice(0, 5)
}

// 投研信号 → 实盘建单深链预填（window.location.search，不依赖路由注入，兼容单测挂载）
const _prefill = Object.fromEntries(
  typeof window !== 'undefined'
    ? new URLSearchParams(window.location.search || '').entries()
    : [])
const _prefillSignal = String(_prefill.signal || '')
const form = ref({
  trade_date: String(_prefill.date || shanghaiToday()),
  now_time: shanghaiNow(),  // 铁律买入时段闸：仅 OPEN/ADD 校验
  code: String(_prefill.code || ''), name: String(_prefill.name || ''),
  signal_name: ['CHAN_B1', 'CHAN_B2', 'CHAN_B2C', 'CHAN_B3'].includes(_prefillSignal)
    ? _prefillSignal : 'CHAN_B2',
  signal_type: 'OPEN',
  entry_price: Number(_prefill.close || 0) || 0, stop_price: 0, atr: 0,
  sell_qty: 0,                 // REDUCE/CLOSE：卖出/减仓股数（整手 ≥100）
  total_asset: 0, market_state: '',  // 留空＝服务端从 vendored 上证缓存自动取数
  monthly_dd: 0, yearly_dd: 0,
})
const MARKET_STATES_AUTO = [{ value: '', label: '自动（上证缓存）' }]
const gateInfo = ref('')
const building = ref(false)

// 「下单时刻」只参与建单时的纪律判定（历史回放/补单用）；执行时服务端一律用
// 当前上海时间重新判定买入时段（chan_execution_service._execute_reserved），
// 所以窗口外建的单会被执行拒绝——这里提前给出可读提示，而不是改口径去信客户端时间。
const buyWindowHint = computed(() => {
  const t = form.value.signal_type
  if (t !== 'OPEN' && t !== 'ADD') return ''
  const bw = monitor.value?.pulse?.buy_window
  if (!bw || bw.state === 'open') return ''
  return `当前不在买入窗口（${bw.window || '铁律窗口'}·${bw.state_text || bw.state}）：`
    + '填写的下单时刻仅用于建单判定，执行时服务端会按当前上海时间重新判定买入时段，'
    + '现在执行会被拒绝。'
})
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
    // 修正必须复读「产生该差异的那次对账」所用引擎/模式，否则会读错柜台持仓
    const last = reconcile.value?.last_result as
      { engine?: string; mode?: string } | null | undefined
    const r = await fixChanReconcile({
      code: fixTarget.value.code,
      operator: fixForm.value.operator.trim(),
      reason: fixForm.value.reason.trim(),
      price: fixForm.value.price ? Number(fixForm.value.price) : undefined,
      engine: last?.engine || engine.value,
      mode: last?.mode || mode.value,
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

// ---- 人工利空阻断（只禁新建/加仓；已持仓止损止盈继续生效；清仓需二次确认） ----
const blacklist = ref<ChanBlacklistStatus | null>(null)
const blBusy = ref(false)
const blForm = ref({
  code: '', reason: '', operator: '',
  until_mode: 'today' as 'today' | 'date' | 'forever', until_date: '',
})
const releaseTarget = ref<ChanBlacklistEntry | null>(null)
const releaseForm = ref({ operator: '', reason: '' })
const liquidateTarget = ref<{ code: string; name?: string | null; quantity?: number } | null>(null)
const liquidateForm = ref({ operator: '', reason: '' })
const blockedHoldings = computed(() => holdings.value.filter(h => h.blocked))

async function loadBlacklist() {
  try { blacklist.value = await getChanBlacklist() }
  catch { blacklist.value = null }
}

// 阻断/清仓/作废的文本校验（与后端 chan_audit.text_len_error 同口径）：
// 操作人 2–20 字、原因 2–200 字；返回 null 表示通过。
function textLenError(value: string, label: string, lo: number, hi: number): string | null {
  const n = (value || '').trim().length
  if (n === 0) return `必须填写${label}`
  if (n < lo || n > hi) return `${label}需 ${lo}–${hi} 字（当前 ${n} 字）`
  return null
}
// 代码输入兼容 000001 / 000001.SZ / sh600000；这里只做前端提示，最终以后端回显为准
function normalizeCodeRaw(raw: string): string | null {
  let s = (raw || '').trim().toUpperCase().replace(/\s+/g, '')
  s = s.replace(/\.(SZ|SH|BJ|SS)$/, '')
  s = s.replace(/^(SZ|SH|BJ)/, '')
  return /^\d{6}$/.test(s) ? s : null
}

async function doBlock() {
  const f = blForm.value
  const code = normalizeCodeRaw(f.code)
  if (!code) {
    errorMsg.value = '股票代码无法识别：请填 6 位数字，可带 .SZ/.SH（如 000001、000001.SZ、sh600000）'
    return
  }
  const reasonErr = textLenError(f.reason, '利空原因', 2, 200)
  if (reasonErr) { errorMsg.value = reasonErr; return }
  const operatorErr = textLenError(f.operator, '操作人', 2, 20)
  if (operatorErr) { errorMsg.value = operatorErr; return }
  if (f.until_mode === 'date' && !f.until_date) { errorMsg.value = '请选择到期日'; return }
  blBusy.value = true
  errorMsg.value = ''
  notice.value = ''
  try {
    const r = await blockChanCode({
      code,
      reason: f.reason.trim(),
      operator: f.operator.trim(),
      until_mode: f.until_mode,
      until_date: f.until_mode === 'date' ? f.until_date : undefined,
      name: holdings.value.find(h => h.code === code)?.name || undefined,
    })
    const voided = r.voided_sheet_ids || []
    const canceled = r.canceled_sheet_ids || []
    const unable = r.unable_cancel_sheet_ids || []
    notice.value = `已阻断 ${r.code || code}：作废未提交买单 ${voided.length} 张，撤销在途买单 ${canceled.length} 张` +
      (unable.length ? `，撤不掉的 ${unable.length} 张已标注（#${unable.join('、#')}）` : '') +
      '；已持仓的止损止盈继续生效，只禁新建/加仓'
    blForm.value = { code: '', reason: '', operator: f.operator, until_mode: 'today', until_date: '' }
    await loadBlacklist()
    await load()
    await loadHoldings()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '加入阻断名单失败'
  } finally { blBusy.value = false }
}

function openRelease(entry: ChanBlacklistEntry) {
  releaseTarget.value = entry
  releaseForm.value = { operator: blForm.value.operator, reason: '' }
}

async function doRelease() {
  if (!releaseTarget.value) return
  const operatorErr = textLenError(releaseForm.value.operator, '操作人', 2, 20)
  if (operatorErr) { errorMsg.value = operatorErr; return }
  if (releaseForm.value.reason.trim()) {
    const reasonErr = textLenError(releaseForm.value.reason, '原因', 2, 200)
    if (reasonErr) { errorMsg.value = reasonErr; return }
  }
  blBusy.value = true
  errorMsg.value = ''
  try {
    const code = releaseTarget.value.code
    const r = await releaseChanCode({
      code,
      operator: releaseForm.value.operator.trim(),
      reason: releaseForm.value.reason.trim(),
    })
    const skipped = r.skipped_rounds || []
    notice.value = `已解除 ${code} 阻断（审计已留痕）` +
      (skipped.length ? `；期间跳过 ${skipped.length} 轮：${skipped.join('、')}` : '')
    releaseTarget.value = null
    await loadBlacklist()
    await loadScheduler()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '解除阻断失败'
  } finally { blBusy.value = false }
}

function openLiquidate(code: string, name?: string | null, quantity?: number) {
  liquidateTarget.value = { code, name, quantity }
  liquidateForm.value = { operator: blForm.value.operator, reason: '' }
}

async function doLiquidate() {
  if (!liquidateTarget.value) return
  const operatorErr = textLenError(liquidateForm.value.operator, '操作人', 2, 20)
  if (operatorErr) { errorMsg.value = operatorErr; return }
  const reasonErr = textLenError(liquidateForm.value.reason, '清仓原因', 2, 200)
  if (reasonErr) { errorMsg.value = reasonErr; return }
  blBusy.value = true
  errorMsg.value = ''
  try {
    const r = await liquidateChanCode({
      code: liquidateTarget.value.code,
      operator: liquidateForm.value.operator.trim(),
      reason: liquidateForm.value.reason.trim(),
      confirm: true,
    })
    notice.value = `已生成清仓草稿 #${r.sheet_id}（${r.code} ${r.quantity} 股，状态 ${chanOrderStatusLabel(r.status)}）` +
      '——不会自动下单，需在命令单列表批准并执行'
    liquidateTarget.value = null
    await loadBlacklist()
    await load()
    await loadHoldings()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '清仓单生成失败'
  } finally { blBusy.value = false }
}

// ---- approved 作废（未提交、无 order_ref）：作废后按 canceled 规则可删 ----
const voidTarget = ref<ChanSheet | null>(null)
const voidForm = ref({ operator: '', reason: '' })
const voidBusy = ref(false)

function openVoid(s: ChanSheet) {
  voidTarget.value = s
  voidForm.value = { operator: blForm.value.operator, reason: '' }
}

async function doVoid() {
  if (!voidTarget.value) return
  const operatorErr = textLenError(voidForm.value.operator, '操作人', 2, 20)
  if (operatorErr) { errorMsg.value = operatorErr; return }
  const reasonErr = textLenError(voidForm.value.reason, '作废原因', 2, 200)
  if (reasonErr) { errorMsg.value = reasonErr; return }
  voidBusy.value = true
  errorMsg.value = ''
  notice.value = ''
  try {
    const r = await voidChanSheet(voidTarget.value.id, {
      operator: voidForm.value.operator.trim(),
      reason: voidForm.value.reason.trim(),
    })
    notice.value = `已作废命令单 #${r.sheet_id}（${chanOrderStatusLabel('approved')} → ${chanOrderStatusLabel(r.status)}），现可按「删除」清理`
    voidTarget.value = null
    await load()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '作废失败'
  } finally { voidBusy.value = false }
}

// ---- 运行监控（聚合接口 + 15s 轮询；无数据一律显示「—」，绝不用 0 冒充） ----
const monitor = ref<ChanMonitorSnapshot | null>(null)
const monitorErr = ref('')
const monitorLoading = ref(false)
const monitorTickAt = ref('')
let monitorTimer: number | null = null

async function loadMonitor() {
  if (monitorLoading.value) return   // 上一次未返回就跳过本轮，避免请求堆积
  monitorLoading.value = true
  try {
    monitor.value = await getChanMonitor()
    monitorTickAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    monitorErr.value = ''
  } catch (e: any) {
    monitorErr.value = e?.response?.data?.message || e?.message || '运行监控读取失败'
  } finally { monitorLoading.value = false }
}

function startMonitorPolling() {
  loadMonitor()
  if (monitorTimer == null) monitorTimer = window.setInterval(loadMonitor, 15000)
}

const SEV_TEXT: Record<string, string> = { ok: '正常', warn: '注意', error: '异常' }
const PULSE_STATE: Record<string, string> = {
  idle: '空闲（等下一个 30m 边界）',
  retrying: '窗口内重试建单（14:30–14:50）',
  abandoned: '当日已放弃',
}

function sevClass(level: string | null | undefined): string {
  return level === 'error' ? 'chan-sev-error' : level === 'warn' ? 'chan-sev-warn' : 'chan-sev-ok'
}
function numText(v: number | null | undefined, suffix = ''): string {
  return v == null ? '—' : `${v}${suffix}`
}
function pctText(v: number | null | undefined, digits = 2): string {
  if (v == null) return '—'
  const n = Number(v)
  if (Number.isNaN(n)) return '—'
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`
}
function durText(seconds: number | null | undefined): string {
  if (seconds == null) return '—'
  return seconds < 60 ? `${Math.round(seconds)} 秒` : `${(seconds / 60).toFixed(1)} 分钟`
}
function minText(minutes: number | null | undefined): string {
  return minutes == null ? '—' : `${minutes} 分钟`
}
function onOffText(v: boolean | null | undefined, on = '开', off = '关'): string {
  return v == null ? '—' : (v ? on : off)
}
function stageText(stage: number): string {
  return stage >= 2 ? '余仓（移动止损）' : stage === 1 ? '一档止盈后' : '首档'
}
/** 买点类信号（CHAN_B1/B2/…）：命令单列表里用红色徽章标出买点类型 */
function isBuySignal(name: string | null | undefined): boolean {
  return /CHAN_B/i.test(String(name || ''))
}
function pnlColor(v: number | null | undefined): string | undefined {
  if (v == null || v === 0) return undefined
  return v > 0 ? 'var(--red)' : 'var(--green)'
}

const funnelSteps = computed(() => {
  const f = monitor.value?.funnel
  if (!f) return []
  return [
    { label: '出池', value: f.pool },
    { label: '三步法通过', value: f.three_step_pass },
    { label: '30m 确认', value: f.confirm_hit },
    { label: '建单', value: f.sheets_created },
    { label: '执行/提交', value: f.executed },
    { label: '成交', value: f.filled },
  ]
})
const sheetCountRows = computed(() =>
  Object.entries(monitor.value?.sheets?.counts || {}).map(([label, count]) => ({ label, count })))
const gateCountRows = computed(() =>
  Object.entries(monitor.value?.gates?.counts || {}).map(([label, count]) => ({ label, count })))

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
        options: ['draft', 'approved', 'pending_send', 'submitted', 'frozen', 'filled', 'rejected', 'canceled'].map(v => ({ value: v, label: chanOrderStatusLabel(v) })) },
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
            pending_send: 'badge-orange', frozen: 'badge-orange',
            filled: 'badge-green', rejected: 'badge-red', canceled: 'badge-red' } as Record<string, string>)[status] || 'badge-gray'
}

async function doExecute(s: ChanSheet) {
  busyId.value = s.id
  notice.value = ''
  try {
    const r = await executeChanSheet(s.id, { engine: engine.value, mode: mode.value })
    notice.value = r.ok ? `命令单 #${s.id} 已提交（${ENGINE_LABEL[engine.value] || engine.value} / ${MODE_LABEL[mode.value] || mode.value}）` : `失败：${r.error}`
    await load()
    await loadEngineStatus()   // 执行即探活，台账顺带刷新（只读内存）
  } catch (e: any) {
    errorMsg.value = e?.message || '执行失败'
  } finally {
    busyId.value = null
  }
}

async function doRetrySend(s: ChanSheet) {
  // 「弹窗已填单、等人工点发送」的重试：后端先核对行是否还在窗口里，
  // 已消失且柜台有单 → 自动转 submitted；仍在待发送 → 提示人工点『发送』。
  busyId.value = s.id
  notice.value = ''
  try {
    const r = await retryChanSheet(s.id)
    notice.value = r.ok
      ? `命令单 #${s.id}：${r.status === 'submitted' ? `已认领柜台委托 ${r.order_ref || ''}` : '已重新推送，请在通达信点『发送』'}`
      : `待发送：${r.error}`
    await load()
  } catch (e: any) {
    errorMsg.value = e?.message || '重试失败'
  } finally {
    busyId.value = null
  }
}

// ---- 冻结单核销（人工触发：先查柜台事实再分流，绝不一律撤销） ----
async function doReconcileFrozen(s: ChanSheet, confirm = false) {
  sheetBusyId.value = s.id
  errorMsg.value = ''
  notice.value = ''
  try {
    const r: ChanFrozenReconcileResult = await reconcileFrozenChanSheet(s.id, {
      operator: '页面核对柜台', confirm,
    })
    if (!r.ok) {
      errorMsg.value = r.error || r.message || '冻结单核销失败'
      return
    }
    if (r.outcome === 'needs_confirm') {
      const tip = `柜台核对结论：${r.reason || '无成交'}。\n\n` +
        '确认撤销后该单转 canceled、不补记持仓。\n' +
        '请先在柜台确认该委托确实无成交（含当日成交明细），再点「确定」。'
      if (!window.confirm(tip)) {
        notice.value = `命令单 #${s.id} 保持冻结（已取消撤销确认）`
        return
      }
      await doReconcileFrozen(s, true)
      return
    }
    if (r.outcome === 'still_active') {
      notice.value = `命令单 #${s.id}：${r.message || '柜台仍有在途委托，保持冻结'}`
    } else if (r.outcome === 'filled') {
      const msg = r.message || `柜台已成交，回填 ${r.filled_qty} 股`
      notice.value = `命令单 #${s.id}：${msg}` +
        (msg.includes('持仓') ? '' : '（持仓已按实际成交纳入）')
    } else {
      notice.value = `命令单 #${s.id}：${r.message || `已核销（${r.outcome}）`}`
    }
    await load()
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.message || e?.message || '冻结单核销失败'
  } finally {
    sheetBusyId.value = null
  }
}

onMounted(() => { load(); loadHealth(); loadScheduler(); loadEngineStatus(); loadReconcile(); loadBlacklist(); loadUniverse(); loadEntryProfile(); startMonitorPolling() })
onBeforeUnmount(() => {
  if (monitorTimer != null) { window.clearInterval(monitorTimer); monitorTimer = null }
})
</script>

<template>
  <div>
    <PageHeader title="缠论实盘" :crumbs="['交易', '缠论实盘']">
      <button class="btn btn-sm" data-test="chan-drill-open" title="流程演示 + 使用教程（不产生真实交易）"
        @click="openDrill">▷ 演练/教程</button>
      <span class="status-chip" data-test="chan-entry-profile"
        :class="{ 'chan-warn-chip': entryProfile && entryProfile.entry_profile !== 'strict' }"
        :title="profileTitle">
        口径 {{ entryProfile?.entry_profile_label || '—' }}
        <template v-if="entryProfile">
          · 时间止损{{ entryProfile.switches.time_stop ? '开' : '关' }}
          · 假突破减半{{ entryProfile.switches.fake_breakdown_reduce ? '开' : '关' }}
        </template>
      </span>
      <span v-if="entryProfile" class="profile-switch-group">
        <button v-for="mode in ENTRY_PROFILE_ORDER" :key="mode" class="btn btn-sm"
          :class="{ 'btn-primary': entryProfile.entry_profile === mode }"
          :disabled="profileBusy || entryProfile.entry_profile === mode"
          :title="ENTRY_PROFILE_LABEL[mode]"
          @click="switchEntryProfileTo(mode)">
          {{ ENTRY_PROFILE_LABEL[mode] }}{{ entryProfile.entry_profile === mode ? '·当前' : '' }}
        </button>
      </span>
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
    <div v-if="entryProfile?.in_flight?.count" class="card chan-msg chan-msg-error"
      data-test="chan-entry-profile-inflight">
      <b>{{ entryProfile.in_flight.count }} 张单仍按旧口径（建单时档位）执行</b>：
      本次口径切换只对新信号生效；已存在的草稿/已批准单继续按建单时口径走完。
      <template v-if="entryProfile.in_flight.items?.length">
        （{{ entryProfile.in_flight.items.slice(0, 5).map(x => `${x.code} ${x.entry_profile_label}`).join('、') }}
        <template v-if="entryProfile.in_flight.count > 5"> 等</template>）
      </template>
    </div>

    <div class="frame" data-test="chan-engine-panel">
      <div class="frame-head">
        <span class="frame-num">00</span>
        <span class="frame-title">交易引擎在线与账户绑定（实盘执行前强校验）</span>
        <div class="frame-actions">
          <span class="status-chip" :title="engineState?.last_error || ''">
            <span class="status-dot" :class="engineState?.online === true ? 'online'
              : engineState?.online === false ? 'offline' : ''" />
            {{ ENGINE_LABEL[engine] || engine }} · {{ onlineText }}
          </span>
          <span class="status-chip" data-test="chan-engine-account"
            :class="{ 'chan-warn-chip': accountRisk }"
            :title="accountScopeTitle">
            {{ accountText }}
          </span>
          <button class="btn btn-sm" data-test="chan-account-fetch" :disabled="bindingBusy"
            @click="openAccounts">拉取账户</button>
          <span class="status-chip" data-test="chan-engine-assets" :title="engineState?.assets?.error || ''">
            <span class="status-dot" :class="engineState?.assets?.ok ? 'online'
              : (engineState?.assets?.at || engineState?.assets?.error) ? 'offline' : ''" />
            {{ assetsText }}
          </span>
          <span class="status-chip" data-test="chan-engine-positions" :title="engineState?.positions?.error || ''">
            <span class="status-dot" :class="engineState?.positions?.ok ? 'online'
              : (engineState?.positions?.at || engineState?.positions?.error) ? 'offline' : ''" />
            {{ positionsText }}
          </span>
          <button class="btn btn-sm" :disabled="probing" @click="probeNow()">
            {{ probing ? '探测中…' : '探测引擎' }}</button>
        </div>
      </div>
      <div class="frame-body">
        <div v-if="accountRisk" class="chan-msg chan-msg-error"
          data-test="chan-account-shared" :data-scope="scopeState">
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
          <template v-else-if="accountShared">
            <b>缠论与平台是同一个资金账号：资金与持仓共用</b>。
            判定依据：{{ accountScope?.basis }}。{{ accountScope?.consequence }}。
            本页「账户持仓 / 已用 / 可卖」读的就是这同一个账户，平台侧任何手工或策略
            委托都会改变缠论看到的持仓。<b>要真正隔离</b>：把
            <code>{{ accountScope?.platform_field }}</code> 显式写成另一个资金账号
            （或另起一个登录另一个账号的通达信实例），再重新锁定本页账户——只锁定
            <code>{{ accountScope?.chan_field }}</code> 不能把两个系统分家。
          </template>
          <template v-else>
            <b>无法判定缠论账户是否与平台共用</b>。
            判定依据：{{ accountScope?.basis }}。{{ accountScope?.consequence }}。
            请把 <code>{{ accountScope?.platform_field || '平台账户' }}</code> 与
            <code>{{ accountScope?.chan_field || '缠论账户' }}</code>
            都显式填成资金账号（TQ 读不出客户端当前登录账号），否则只能按「可能共用」对待。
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
            账户资产：{{ engineState?.assets?.ok ? '正常' : (engineState?.assets?.at ? '读取失败（资产未知）' : '未探测') }}
            ｜探测时刻：{{ fmtTs(engineState?.checked_at) }}
            <template v-if="engineState?.age_seconds != null">（{{ ageText(engineState?.age_seconds) }}）</template>
            <template v-if="engineState?.assets?.error">｜{{ engineState.assets.error }}</template>
            <template v-if="engineState?.assets?.ok === false && engineState?.assets?.total_asset != null">
              ｜上次总资产 {{ fmtMoney(engineState.assets.total_asset) }}（非当前值，勿据此下单）</template>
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
          （不做任何猜测），并在命令单「说明」列写明原因；仿真模式不查真账户、不受影响。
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

    <div class="frame" data-test="chan-universe-panel">
      <div class="frame-head">
        <span class="frame-num">池</span>
        <span class="frame-title">候选票池（缠论自有筛选口径）</span>
        <div class="frame-actions">
          <span class="status-chip" data-test="chan-universe-summary">{{ universeText }}</span>
          <button class="btn btn-sm" data-test="chan-universe-refresh"
            :disabled="universeBusy" @click="refreshUniverse">
            {{ universeBusy ? '重建中…' : '↻ 重建票池' }}
          </button>
        </div>
      </div>
      <div class="frame-body">
        <div class="chan-msg" :class="universe?.enabled ? 'chan-msg-ok' : ''">
          <p class="chan-line">
            <b>筛选口径：</b>{{ universe?.note
              || '缠论票池按缠论自有口径筛选：总市值分档、换手率区间、'
                 + '近20日均额×量能系数、妖股/暴雷判据，不设次新剔除。' }}
          </p>
          <p class="chan-line">
            <span>来源 <b>{{ universeSourceText }}</b></span>
            <span>缓存标的 <b>{{ universe?.cache_codes ?? '—' }}</b></span>
            <span>重建选出 <b>{{ universe?.selected_codes ?? '—' }}</b></span>
            <span>当前生效 <b>{{ universe?.effective_codes ?? '—' }}</b></span>
            <span>上限 <b>{{ universe?.max_codes ? universe.max_codes : '不限' }}</b></span>
          </p>
          <p class="chan-line" v-if="universe">
            <span>缠论筛选口径（仅开启全市场重建时生效；默认关闭＝票池不设市值闸，就是已有缓存标的）：{{ chanThresholdText }}</span>
          </p>
          <p class="chan-line" v-if="universe" data-test="live-cap">
            <span>{{ liveCapText }}（只约束实盘出池；报告核心池仍按上限 3 只）</span>
          </p>
          <p class="chan-line" v-if="universe?.last_build">
            上次重建 {{ universe.last_build.built_at || '—' }}：全市场
            {{ universe.last_build.requested ?? '—' }} → 流动性后
            {{ universe.last_build.after_liquidity ?? '—' }} → 风险后
            {{ universe.last_build.after_risk ?? '—' }}，新增
            {{ (universe.last_build.added || []).length }} 只
          </p>
        </div>
      </div>
    </div>

    <div class="frame" data-test="chan-sheet-build-panel">
      <div class="frame-head"><span class="frame-num">01</span><span class="frame-title">生成命令单（服务端按 v1.2 强制计算数量与纪律闸）</span></div>
      <div class="frame-body">
        <div class="card" style="padding:12px">
          <div class="form-line">
            <label>交易日 <input v-model="form.trade_date" type="date" class="field-select" /></label>
            <label>下单时刻<input v-model="form.now_time" type="time" class="field-select"
                                 title="仅用于建单时的买入时段判定；执行按服务器当前时间重新判定" /></label>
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
          <div v-if="buyWindowHint" class="form-hint" style="color:var(--orange)"
               data-test="chan-now-iso-hint">{{ buyWindowHint }}</div>
          <div class="form-hint">「下单时刻」只用于建单时的买入时段判定（补单 / 历史回放），
            执行时服务端按当前上海时间重新判定，该值不参与执行；买入（OPEN/ADD）在窗口外
            执行会被拒绝，卖出/止损不受时段限制。
            数量按 v1.2 单票仓位 × 账户总资产 ÷ 入场价计算并取整到 100 股；
            不足 100 股、④档、空头 0 仓、频率/回撤闸触发时会被直接拒绝，调用方传值一律不采信。
            大盘状态留空时按交易日从本地上证缓存自动取数（不使用未来数据）。</div>
        </div>
      </div>
    </div>

    <div class="frame">
      <div class="frame-head"><span class="frame-num">02</span><span class="frame-title">盘中入场确认（30分钟MACD金叉＋底分型）</span></div>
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
        <p class="form-hint">核心池（=实盘出池，逐票过闸、无容量上限）与「未过闸观察名单」（买点成立但未同时满足
          威科夫≥2 与 均线≥5，展示截断 10 只）同一 30 分钟判定标准，不因「观察」降标准；两者都**不**等同
          报告里的「补充自选池（仅观察）」。触发仅代表 30 分钟入场信号成立，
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
        <div v-if="sched?.today?.blocked_candidates?.length" class="form-hint"
             style="margin-top:8px;color:var(--red)">
          因人工利空阻断剔除（不进候选池、不判定、不建单）：
          {{ sched?.today?.blocked_candidates?.join('、') }}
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
          调度默认开（只产草稿，不自动下单），此处开关仅本进程生效。
          自动交易默认关；开启后调度单自动批准+执行，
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
                <td><span v-if="r.signal_name" class="badge"
                          :class="isBuySignal(r.signal_name) ? 'badge-red sig-buy' : 'badge-gray'"
                          :title="`信号类型 ${r.signal_type ? chanSignalTypeLabel(r.signal_type) : '—'}`">{{ r.signal_name }}</span>
                  <span v-else>—</span></td>
                <td>{{ chanSignalTypeLabel(r.signal_type) }}</td>
                <td class="num">{{ r.target_ratio != null ? (Number(r.target_ratio) * 100).toFixed(1) + '%' : '—' }}</td>
                <td class="num">{{ orderQuantity(r) ?? '—' }}</td>
                <td class="num stop-price">{{ r.stop_price ?? '—' }}</td>
                <td><span class="badge" :class="statusBadge(r.status)">{{ chanOrderStatusLabel(r.status) }}</span>
                  <span v-if="r.hidden" class="badge badge-gray" style="margin-left:4px"
                        :title="`隐藏于 ${r.hidden_at || ''}${r.hidden_reason ? '：' + r.hidden_reason : ''}`">已隐藏</span>
                  <span v-if="r.blocked" class="badge badge-red" style="margin-left:4px"
                        title="人工利空阻断：该标的禁止新建/加仓（已持仓的止损止盈继续生效）">利空阻断</span></td>
                <td>{{ engineLabel(r.engine) }}</td>
                <td class="detail-cell" :title="r.note || ''">{{ r.note || '—' }}</td>
                <td>
                  <button class="btn btn-sm" :disabled="r.status !== 'approved' || busyId === r.id"
                          @click="doExecute(r)">执行</button>
                  <button v-if="r.status === 'submitted'" class="btn btn-sm"
                          style="margin-left:6px" @click="openFill(r)">回执</button>
                  <button v-if="r.status === 'pending_send'" class="btn btn-sm"
                          style="margin-left:6px" data-test="chan-sheet-retry"
                          :disabled="busyId === r.id" @click="doRetrySend(r)">重试发送</button>
                  <button v-if="r.status === 'frozen'" class="btn btn-sm"
                          style="margin-left:6px" data-test="chan-sheet-reconcile-frozen"
                          title="先查柜台事实：有成交→回填持仓；无成交→二次确认后撤销；仍在途→保持冻结"
                          :disabled="sheetBusyId === r.id" @click="doReconcileFrozen(r)">核对柜台</button>
                  <button v-if="r.status === 'approved'" class="btn btn-sm"
                          style="margin-left:6px" data-test="chan-sheet-void"
                          :disabled="sheetBusyId === r.id" @click="openVoid(r)">作废</button>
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
      <div class="frame-head"><span class="frame-num">06</span><span class="frame-title">持仓监控（止盈止损判定，仅独立线成交单）</span></div>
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
                  :style="h.reconcile ? { background: 'var(--red-wash)' } : undefined">
                <td class="num">{{ h.code }}</td>
                <td>
                  {{ h.name || '—' }}
                  <span v-if="h.reconcile" class="badge badge-red"
                        :title="`对账：${h.reconcile.kind_text}，缠论 ${h.reconcile.chan_qty} / 柜台 ${h.reconcile.broker_qty}（差 ${h.reconcile.diff}）`">对账差异</span>
                  <span v-if="h.blocked" class="badge badge-red" style="margin-left:4px"
                        :title="`利空阻断：${h.blocked.reason}（${h.blocked.until_date || '长期'}）；止损止盈继续生效，仅禁新建/加仓`">利空阻断</span>
                </td>
                <td class="num">{{ h.quantity }}</td>
                <td class="num">{{ h.entry_price?.toFixed(2) }}</td>
                <td class="num">{{ h.price?.toFixed(2) }}</td>
                <td class="num" :class="Number(h.pnl) >= 0 ? 'pnl-up' : 'pnl-down'">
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

    <div class="frame" data-test="chan-blacklist-panel">
      <div class="frame-head">
        <span class="frame-num">07</span>
        <span class="frame-title">人工利空阻断（保存即生效；只禁新建/加仓，已持仓止损止盈继续生效）</span>
        <div class="frame-actions">
          <span class="status-chip" :class="blacklist?.n_active ? 'chan-warn-chip' : ''">
            生效 {{ blacklist?.n_active ?? 0 }} 只
          </span>
          <button class="btn btn-sm" :disabled="blBusy" @click="loadBlacklist">刷新名单</button>
        </div>
      </div>
      <div class="frame-body">
        <div class="form-line">
          <label>代码
            <input v-model="blForm.code" class="field-select" style="width:88px"
                   data-test="chan-blacklist-code" placeholder="6 位数字，可带 .SZ/.SH" /></label>
          <label>有效期
            <select v-model="blForm.until_mode" class="field-select"
                    data-test="chan-blacklist-until-mode">
              <option value="today">当日有效（收盘后自动失效）</option>
              <option value="date">到指定日期</option>
              <option value="forever">长期（手动解除）</option>
            </select></label>
          <label v-if="blForm.until_mode === 'date'">到期日
            <input v-model="blForm.until_date" type="date" class="field-select" /></label>
          <label>操作人
            <input v-model="blForm.operator" class="field-select" style="width:110px"
                   placeholder="姓名或工号" /></label>
        </div>
        <div class="form-line">
          <label style="flex:1">利空原因
            <input v-model="blForm.reason" class="field-select" style="flex:1"
                   data-test="chan-blacklist-reason"
                   placeholder="2026-12-01 业绩预亏公告，预亏 3–5 亿" /></label>
          <button class="btn btn-sm btn-primary" :disabled="blBusy" @click="doBlock">
            {{ blBusy ? '处理中…' : '加入阻断（立即生效）' }}</button>
        </div>
        <div class="form-hint" style="margin:0 0 8px">{{ blacklist?.rule || '' }}</div>

        <div class="card table-wrap">
          <table>
            <thead><tr>
              <th>代码</th><th>名称</th><th>原因</th><th>有效期</th><th>状态</th>
              <th>操作人 / 时间</th><th>解除留痕</th><th>操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="e in blacklist?.entries || []" :key="e.code + e.created_at">
                <td class="num">{{ e.code }}</td>
                <td>{{ e.name || '—' }}</td>
                <td class="detail-cell" :title="e.reason">{{ e.reason }}</td>
                <td>{{ e.until_text }}
                  <span v-if="e.skipped_rounds?.length" class="form-hint" style="display:block;margin:0">
                    已跳过 {{ e.skipped_rounds.length }} 轮</span></td>
                <td>
                  <span class="badge" :class="e.status === 'active' ? 'badge-red'
                    : e.status === 'expired' ? 'badge-gray' : 'badge-green'">
                    {{ e.status === 'active' ? '阻断中' : e.status === 'expired' ? '已到期' : '已解除' }}</span>
                </td>
                <td class="num">{{ e.operator }}<br />{{ fmtTs(e.created_at) }}</td>
                <td class="detail-cell">
                  <template v-if="e.released_at">
                    {{ e.released_by || '—' }} / {{ fmtTs(e.released_at) }}<br />{{ e.release_reason || '' }}
                  </template>
                  <template v-else>—</template>
                </td>
                <td>
                  <button v-if="e.status === 'active'" class="btn btn-sm" :disabled="blBusy"
                          @click="openRelease(e)">解除</button>
                  <button v-if="e.status === 'active'" class="btn btn-sm" style="margin-left:6px"
                          :disabled="blBusy"
                          @click="openLiquidate(e.code, e.name, holdings.find(h => h.code === e.code)?.quantity)">
                    连同清仓</button>
                </td>
              </tr>
              <tr v-if="!(blacklist?.entries || []).length">
                <td colspan="8" class="empty-state">
                  阻断名单为空（出池 / 30 分钟确认 / 建单 / 存量单与在途单 四处拦截均生效）</td></tr>
            </tbody>
          </table>
        </div>

        <div v-if="blockedHoldings.length" class="card"
             data-test="chan-blocked-holdings"
             style="padding:12px;margin-top:12px;border:1px solid var(--red);background:var(--red-wash)">
          <div class="form-line" style="margin-bottom:6px">
            <span class="frame-title" style="font-size:13px;color:var(--red)">
              已阻断但仍持仓（{{ blockedHoldings.length }} 只）</span>
            <span class="form-hint" style="margin:0">
              默认口径：<b>继续持仓，止损止盈照常生效</b>，只禁止新建与加仓；
              确需清仓请用「连同清仓」（二次确认后仅生成 draft 草稿单，不自动下单）。
            </span>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr>
                <th>代码</th><th>名称</th><th class="num">持仓</th><th class="num">成本</th>
                <th class="num">现价</th><th>信号</th><th>阻断原因</th><th>操作</th>
              </tr></thead>
              <tbody>
                <tr v-for="h in blockedHoldings" :key="h.code">
                  <td class="num">{{ h.code }}</td>
                  <td>{{ h.name || '—' }}</td>
                  <td class="num">{{ h.quantity }}</td>
                  <td class="num">{{ h.entry_price?.toFixed(2) }}</td>
                  <td class="num">{{ h.price?.toFixed(2) }}</td>
                  <td>{{ h.signal }} {{ h.action }}</td>
                  <td class="detail-cell" :title="h.blocked?.reason || ''">{{ h.blocked?.reason || '—' }}</td>
                  <td>
                    <button class="btn btn-sm" :disabled="blBusy"
                            @click="openLiquidate(h.code, h.name, h.quantity)">连同清仓</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <div v-else class="form-hint" style="margin-top:8px">
          当前没有「已阻断但仍持仓」的标的。
        </div>
      </div>
    </div>

    <div class="frame" data-test="chan-monitor-panel">
      <div class="frame-head">
        <span class="frame-num">08</span>
        <span class="frame-title">运行监控（只读聚合，15 秒轮询；无数据一律显示 —）</span>
        <div class="frame-actions">
          <span class="status-chip" :class="sevClass(monitor?.severity?.level)">
            整体 {{ SEV_TEXT[monitor?.severity?.level || 'ok'] || '未知' }}
          </span>
          <span class="form-hint" style="margin:0">
            {{ monitor?.at ? `数据时刻 ${fmtTs(monitor.at)}` : '尚未取到' }}<template
              v-if="monitorTickAt">｜本轮 {{ monitorTickAt }}</template>
          </span>
          <button class="btn btn-sm" :disabled="monitorLoading" @click="loadMonitor">
            {{ monitorLoading ? '刷新中…' : '立即刷新' }}</button>
        </div>
      </div>
      <div class="frame-body">
        <div v-if="monitorErr" class="chan-msg chan-msg-error">{{ monitorErr }}</div>
        <div class="form-hint" style="margin:0 0 8px">
          只读：不触发 TQ 探针、不下单、不写库；空数据展示「—」而不是 0。
          分级：红=异常 / 黄=注意 / 中性=正常
          <template v-if="monitor?.severity?.reasons?.length">｜命中：{{ monitor.severity.reasons.join('、') }}</template>
          <template v-if="!monitor">｜尚未取到数据（15 秒后自动重试）</template>
        </div>

        <div class="monitor-grid">
          <div class="card monitor-card" data-test="chan-monitor-pulse">
            <div class="monitor-title"><span>调度脉搏</span>
              <span class="badge" :class="sevClass(monitor?.pulse?.severity)">
                {{ SEV_TEXT[monitor?.pulse?.severity || 'ok'] }}</span></div>
            <div class="monitor-row"><span>下一 30m 边界</span>
              <b>{{ monitor?.pulse?.next_bar_close || '—' }}</b></div>
            <div class="monitor-row"><span>今日已处理轮次</span>
              <b>{{ monitor?.pulse ? `${monitor.pulse.n_rounds} 轮` : '—' }}</b></div>
            <div class="monitor-row"><span>已处理 bar</span>
              <b>{{ monitor?.pulse?.rounds_done?.join('、') || '—' }}</b></div>
            <div class="monitor-row"><span>状态</span>
              <b>{{ monitor?.pulse ? (PULSE_STATE[monitor.pulse.state] || monitor.pulse.state) : '—' }}</b></div>
            <div class="monitor-row"><span>上次运行</span>
              <b>{{ fmtTs(monitor?.pulse?.last_run) }}</b></div>
            <div class="monitor-row"><span>调度器 / 自动交易</span>
              <b v-if="monitor?.pulse">{{ onOffText(monitor.pulse.scheduler_running, '运行中', '未运行') }}
                / {{ onOffText(monitor.pulse.auto_trade_enabled) }}</b>
              <b v-else>—</b></div>
            <div class="monitor-row"><span>买入窗口（14:30–14:50）</span>
              <b>{{ monitor?.pulse?.buy_window?.state_text || '—' }}</b></div>
            <div v-if="monitor?.pulse?.buy_window" class="monitor-note">
              14:50 收口：未提交作废 {{ monitor.pulse.buy_window.n_canceled }} 张｜
              在途停追价 {{ monitor.pulse.buy_window.n_closed_inflight }} 张｜
              收盘冻结 {{ monitor.pulse.buy_window.n_frozen }} 张
            </div>
            <div v-if="monitor?.pulse?.last_error?.error" class="monitor-note" style="color:var(--red)">
              上次失败（共 {{ monitor.pulse.n_errors }} 条）：{{ monitor.pulse.last_error.error }}</div>
          </div>

          <div class="card monitor-card" data-test="chan-monitor-data">
            <div class="monitor-title"><span>数据新鲜度</span>
              <span class="badge" :class="sevClass(monitor?.data?.severity)">
                {{ SEV_TEXT[monitor?.data?.severity || 'ok'] }}</span></div>
            <div class="monitor-row"><span>最后 30m 根</span>
              <b v-if="monitor?.data?.last_bar">
                {{ monitor.data.last_bar.label }}（{{ monitor.data.last_bar.code }}，{{
                  monitor.data.last_bar.closed ? '已收线' : '未收线' }}）</b>
              <b v-else>—</b></div>
            <div class="monitor-row"><span>滞后</span>
              <b>{{ minText(monitor?.data?.lag_minutes) }}</b></div>
            <div class="monitor-row"><span>日线 settled</span>
              <b>{{ monitor?.data?.day_settled == null ? '—'
                : (monitor.data.day_settled ? '已 settled' : '未 settled') }}</b></div>
            <div class="monitor-row"><span>缓存覆盖</span>
              <b v-if="monitor?.data">{{ numText(monitor.data.n_watched) }} 只关注 /
                {{ numText(monitor.data.n_files) }} 文件</b>
              <b v-else>—</b></div>
            <div class="monitor-row"><span>缓存截至 / 期望</span>
              <b v-if="monitor?.data">{{ monitor.data.target_date || '—' }} /
                {{ monitor.data.expected_date || '—' }}</b>
              <b v-else>—</b></div>
            <div v-if="monitor?.data?.stale_codes?.length" class="monitor-note" style="color:var(--orange)">
              stale {{ monitor.data.stale_codes.length }} 只：{{ monitor.data.stale_codes.join('、') }}</div>
            <div v-if="monitor?.data?.message" class="monitor-note">{{ monitor.data.message }}</div>
          </div>

          <div class="card monitor-card" data-test="chan-monitor-funnel">
            <div class="monitor-title"><span>候选漏斗</span>
              <span class="badge" :class="sevClass(monitor?.funnel?.severity)">
                {{ SEV_TEXT[monitor?.funnel?.severity || 'ok'] }}</span></div>
            <div v-if="funnelSteps.length" class="monitor-steps">
              <template v-for="(s, i) in funnelSteps" :key="s.label">
                <span><b>{{ s.value ?? '—' }}</b><i>{{ s.label }}</i></span>
                <em v-if="i < funnelSteps.length - 1">→</em>
              </template>
            </div>
            <div v-else class="monitor-note">暂无漏斗数据（调度器尚未产出候选）</div>
            <ul v-if="monitor?.funnel?.rejects_top?.length" class="monitor-list">
              <li v-for="(r, i) in monitor?.funnel?.rejects_top || []" :key="i">
                拒绝原因 Top{{ i + 1 }}：{{ r.reason }} × {{ r.count }}</li>
            </ul>
          </div>

          <div class="card monitor-card" data-test="chan-monitor-sheets">
            <div class="monitor-title"><span>命令单生命线</span>
              <span class="badge" :class="sevClass(monitor?.sheets?.severity)">
                {{ SEV_TEXT[monitor?.sheets?.severity || 'ok'] }}</span></div>
            <div class="monitor-row"><span>提交在途</span>
              <b>{{ numText(monitor?.sheets?.n_inflight, ' 张') }}</b></div>
            <div class="monitor-row"><span>在途最久</span>
              <b>{{ durText(monitor?.sheets?.oldest_inflight_seconds) }}</b></div>
            <div class="monitor-row"><span>追价次数</span>
              <b>{{ numText(monitor?.sheets?.requote_attempts, ' 次') }}</b></div>
            <div class="monitor-row"><span>超时撤单</span>
              <b>{{ numText(monitor?.sheets?.timeout_cancels, ' 张') }}</b></div>
            <div class="monitor-row"><span>平均滑点</span>
              <b>{{ pctText(monitor?.sheets?.avg_slippage_pct, 3) }}</b></div>
            <div class="monitor-row"><span>状态计数</span>
              <b v-if="sheetCountRows.length">{{ sheetCountRows.map(s => `${s.label} ${s.count}`).join('｜') }}</b>
              <b v-else>—</b></div>
          </div>

          <div class="card monitor-card" data-test="chan-monitor-gates">
            <div class="monitor-title"><span>拦截与闸门</span>
              <span class="badge" :class="sevClass(monitor?.gates?.severity)">
                {{ SEV_TEXT[monitor?.gates?.severity || 'ok'] }}</span></div>
            <div class="monitor-row"><span>命中总数</span>
              <b>{{ numText(monitor?.gates?.n_total, ' 条') }}</b></div>
            <div v-for="g in gateCountRows" :key="g.label" class="monitor-row">
              <span>{{ g.label }}</span><b>{{ g.count }}</b></div>
            <div v-if="!gateCountRows.length" class="monitor-note">今日无拦截记录</div>
            <ul v-if="monitor?.gates?.recent?.length" class="monitor-list">
              <li v-for="(g, i) in monitor?.gates?.recent || []" :key="i" :title="g">{{ g }}</li>
            </ul>
          </div>

          <div class="card monitor-card" data-test="chan-monitor-summary">
            <div class="monitor-title"><span>当日汇总</span></div>
            <div class="monitor-row"><span>信号 / 建单 / 成交</span>
              <b v-if="monitor?.summary">{{ numText(monitor.summary.signals) }} /
                {{ numText(monitor.summary.sheets) }} / {{ numText(monitor.summary.filled) }}</b>
              <b v-else>—</b></div>
            <div class="monitor-row"><span>已实现盈亏</span>
              <b :style="{ color: pnlColor(monitor?.summary?.realized_pnl) }">
                <template v-if="monitor?.summary?.realized_pnl != null">
                  {{ monitor.summary.realized_pnl > 0 ? '+' : '' }}{{ monitor.summary.realized_pnl.toFixed(2) }} 元
                </template>
                <template v-else>—</template></b></div>
            <div class="monitor-row"><span>费用</span>
              <b>{{ monitor?.summary?.fees == null ? '—' : monitor.summary.fees.toFixed(2) }}</b></div>
            <div class="monitor-row"><span>阻断中 / 告警</span>
              <b v-if="monitor?.summary">{{ numText(monitor.summary.blocked_active) }} /
                {{ numText(monitor.summary.alerts) }}</b>
              <b v-else>—</b></div>
            <div class="monitor-note">
              {{ monitor?.summary?.realized_pnl_method || '盈亏口径未知' }}<template
                v-if="monitor?.summary?.fees_note">；{{ monitor.summary.fees_note }}</template>
            </div>
          </div>

          <div class="card monitor-card monitor-card-wide" data-test="chan-monitor-holdings">
            <div class="monitor-title">
              <span>持仓守护<span v-if="monitor?.holdings"
                    class="badge" :class="sevClass(monitor.holdings.severity)"
                    style="margin-left:8px">{{ SEV_TEXT[monitor.holdings.severity] }}</span></span>
              <span class="form-hint" style="margin:0">
                下次判定 bar：{{ monitor?.holdings?.next_judge_bar || '—' }}
                ｜止损线取 max(初始止损, 移动止盈线)</span>
            </div>
            <div v-if="monitor?.holdings?.stops_broken?.length" class="monitor-note"
                 style="color:var(--red)">
              已跌破止损线（应已有止损单）：{{ monitor.holdings.stops_broken.join('、') }}</div>
            <div v-if="monitor?.holdings?.rows?.length" class="table-wrap">
              <table>
                <thead><tr>
                  <th>代码</th><th>名称</th><th class="num">持仓</th><th class="num">T+1 可卖</th>
                  <th>档位</th><th class="num">成本</th><th class="num">现价</th>
                  <th class="num">止损/移动线</th><th class="num">距止损</th>
                  <th class="num">下一档止盈</th><th class="num">距止盈</th>
                </tr></thead>
                <tbody>
                  <tr v-for="h in monitor?.holdings?.rows || []" :key="h.code"
                      :style="h.stop_broken ? { background: 'var(--red-wash)' } : undefined">
                    <td class="num">{{ h.code }}</td>
                    <td>{{ h.name || '—' }}</td>
                    <td class="num">{{ h.quantity }}</td>
                    <td class="num">{{ h.available ?? '—' }}</td>
                    <td><span class="tp-stage" :class="{ 'tp-stage--moved': h.tp_stage >= 1 }">{{ stageText(h.tp_stage) }}</span></td>
                    <td class="num">{{ h.entry_price?.toFixed(2) ?? '—' }}</td>
                    <td class="num">{{ h.price?.toFixed(2) ?? '—' }}</td>
                    <td class="num stop-line">{{ h.stop_line?.toFixed(3) ?? '—' }}</td>
                    <td class="num dist-stop" :class="{ 'is-breach': h.distance_to_stop_pct != null && h.distance_to_stop_pct <= 0 }">{{ pctText(h.distance_to_stop_pct) }}</td>
                    <td class="num">{{ h.next_tp_price?.toFixed(2) ?? '—' }}</td>
                    <td class="num">{{ pctText(h.distance_to_tp_pct) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-else class="empty-state">暂无持仓（独立线无已成交买单，或持仓查询尚未聚合）</div>
            <div v-if="monitor?.holdings?.position_snapshot_at" class="monitor-note">
              账户持仓快照：{{ fmtTs(monitor.holdings.position_snapshot_at) }}
              （超过 30 分钟则 T+1 可卖留空，不用 0 冒充）</div>
          </div>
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

    <div v-if="releaseTarget" class="modal-mask" @click.self="releaseTarget = null">
      <div class="card modal-box">
        <div class="frame-title" style="margin-bottom:10px">
          解除阻断 · {{ releaseTarget.code }} {{ releaseTarget.name || '' }}</div>
        <div class="form-hint" style="margin:0 0 10px">
          解除后该标的恢复参与出池与 30 分钟判定、可再新建/加仓。
          本次解除会写一条审计（操作人、时间、原因、阻断期间跳过的轮次）。
        </div>
        <div class="form-line">
          <label>操作人
            <input v-model="releaseForm.operator" class="field-select" placeholder="姓名或工号" /></label>
        </div>
        <div class="form-line">
          <label style="flex:1">原因
            <input v-model="releaseForm.reason" class="field-select"
                   placeholder="可选，例如：利空已澄清，公告误读" /></label>
        </div>
        <div class="form-line" style="justify-content:flex-end">
          <button class="btn btn-sm" @click="releaseTarget = null">取消</button>
          <button class="btn btn-sm btn-primary" :disabled="blBusy" @click="doRelease">确认解除</button>
        </div>
      </div>
    </div>

    <div v-if="voidTarget" class="modal-mask" @click.self="voidTarget = null">
      <div class="card modal-box" data-test="chan-sheet-void-modal">
        <div class="frame-title" style="margin-bottom:10px">
          作废命令单 #{{ voidTarget.id }} · {{ voidTarget.code }} {{ voidTarget.signal_name }}</div>
        <div class="form-hint" style="margin:0 0 10px">
          只对 <b>approved（已批准、未提交、无柜台委托号）</b> 开放：作废后状态变为
          canceled，可按「删除」清理；已提交或已成交仍只能「隐藏归档」。
          作废会写审计（操作人、时间、原因）。
        </div>
        <div class="form-line">
          <label>操作人
            <input v-model="voidForm.operator" class="field-select" placeholder="姓名或工号" /></label>
        </div>
        <div class="form-line">
          <label style="flex:1">作废原因
            <input v-model="voidForm.reason" class="field-select"
                   placeholder="2026-12-01 重复建单，作废重来" /></label>
        </div>
        <div class="form-line" style="justify-content:flex-end">
          <button class="btn btn-sm" @click="voidTarget = null">取消</button>
          <button class="btn btn-sm btn-primary" :disabled="voidBusy" @click="doVoid">确认作废</button>
        </div>
      </div>
    </div>

    <div v-if="liquidateTarget" class="modal-mask" @click.self="liquidateTarget = null">
      <div class="card modal-box" data-test="chan-blacklist-liquidate-modal" style="min-width:520px">
        <div class="frame-title" style="margin-bottom:10px">
          连同清仓 · {{ liquidateTarget.code }} {{ liquidateTarget.name || '' }}
        </div>
        <div class="form-hint" style="margin:0 0 10px">
          当前持仓 {{ liquidateTarget.quantity ?? '—' }} 股。
          <b>默认口径是继续持仓、止损止盈照常生效</b>；此处仅在二次确认后生成一张
          <b>draft 清仓草稿单</b>，<b>不会自动下单</b>——仍需回命令单列表人工批准并执行。
          清仓会写一条审计（操作人、时间、原因、影响范围）。
        </div>
        <div class="form-line">
          <label>操作人
            <input v-model="liquidateForm.operator" class="field-select" placeholder="姓名或工号" /></label>
        </div>
        <div class="form-line">
          <label style="flex:1">清仓原因
            <input v-model="liquidateForm.reason" class="field-select"
                   placeholder="2026-12-01 利空升级，主动清仓" /></label>
        </div>
        <div class="form-line" style="justify-content:flex-end">
          <button class="btn btn-sm" @click="liquidateTarget = null">取消（继续持仓）</button>
          <button class="btn btn-sm btn-primary" :disabled="blBusy" @click="doLiquidate">
            二次确认，生成清仓单</button>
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
          写盘即生效、无需重启 Core（执行链每次执行都会重新读取已锁定的账户配置）。
        </div>
        <div class="form-hint" style="margin:0 0 10px">
          注意：锁定只解决「缠论该连哪个号」，<b>不等于与平台分家</b>。锁定后页面顶部会按三态
          标注「与平台同一账户 / 已隔离 / 无法判定」——只有两侧账号都显式填写且不同，
          才是真正的账户隔离。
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
                    @click="doBindAccount(c)">锁定该账户</button>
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
    <ChanDrill v-if="drillEverOpened" v-show="drillOpen" @close="drillOpen = false" />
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
/* .form-hint 不覆盖字号：跟随平台 11px（style.css），避免缠论页与其它页面两套提示字号 */
.chan-warn-chip { color:var(--red); border-color:var(--red); background:var(--red-wash); }
.gate-ok { color:var(--green); font-size:12px; margin-top:8px; }
.detail-cell { max-width:340px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; color:var(--ink-soft); }
.chan-codes { min-width:260px; }
.form-check { cursor:pointer; }
.modal-mask { position:fixed; inset:0; background:var(--overlay); display:flex;
  align-items:center; justify-content:center; z-index:1000; }
.modal-box { padding:18px; min-width:420px; }
/* 运行监控：七块栅格 + 红/黄/中性三档（中性灰，不用红） */
.monitor-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(300px, 1fr)); gap:12px; }
.monitor-card { padding:12px; font-size:12px; }
.monitor-card-wide { grid-column:1 / -1; }
.monitor-title { display:flex; align-items:center; justify-content:space-between; gap:8px;
  font-size:13px; font-weight:600; margin-bottom:8px; }
.monitor-row { display:flex; justify-content:space-between; gap:10px; padding:2px 0;
  color:var(--ink-soft); }
.monitor-row b { color:var(--ink); font-weight:500; text-align:right; font-variant-numeric:tabular-nums; }
.monitor-note { margin-top:6px; color:var(--ink-soft); font-size:11.5px; line-height:1.5; }
.monitor-list { margin:6px 0 0; padding-left:16px; color:var(--ink-soft); font-size:11.5px;
  line-height:1.6; max-height:96px; overflow:auto; }
.monitor-list li { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.monitor-steps { display:flex; flex-wrap:wrap; gap:4px 10px; align-items:flex-start; margin:4px 0; }
.monitor-steps span { display:inline-flex; flex-direction:column; align-items:center; min-width:52px; }
/* 漏斗关键数字走平台「指标大数」规范：衬线体 + 800 + 等宽数字（同投资看板 hero 数字） */
.monitor-steps b { font-family:var(--font-serif); font-size:16px; font-weight:800; color:var(--ink);
  font-variant-numeric:tabular-nums; line-height:1.25; }
.monitor-steps i { font-style:normal; font-size:11px; color:var(--ink-soft); }
.monitor-steps em { font-style:normal; color:var(--ink-soft); align-self:center; }

/* 持仓监控（06）：浮盈亏 / 止损线 / 档位 / 距止损 的关键值强调 */
.pnl-up { color:var(--red); font-weight:700; }
.pnl-down { color:var(--green); font-weight:700; }
.stop-line { color:var(--orange); font-weight:700; }
.dist-stop.is-breach { color:var(--red); font-weight:800; }
.tp-stage { display:inline-block; padding:0 7px; border-radius:999px; font-size:11px;
  border:1px solid var(--line); color:var(--ink-soft); white-space:nowrap; }
.tp-stage--moved { color:var(--gold); border-color:var(--gold); background:var(--gold-wash); font-weight:700; }
/* 命令单（05）：买点类型与止损价 */
.sig-buy { font-weight:700; }
.stop-price { color:var(--amber); font-weight:700; }
.chan-sev-ok { color:var(--ink-soft); border-color:var(--line); background:transparent; }
.chan-sev-warn { color:var(--orange); border-color:var(--orange); background:transparent; }
.chan-sev-error { color:var(--red); border-color:var(--red); background:var(--red-wash); }
</style>
