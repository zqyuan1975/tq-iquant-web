import { ref, computed, watch, type Ref } from 'vue'
import {
  setLiveSessionSellScope, getLivePositionScopes, setLivePositionScope,
  getLiveSessionBridgeStatus, getLiveSessionChannelHealth,
  getLiveAccountRisk, updateLiveAccountRisk, recoverLiveAccountRisk,
  type LiveSessionItem, type LiveBridgeStatus, type LiveSessionChannelHealth, type LiveAccountRisk,
} from '../../api'
import type { PositionRow } from '../../utils/liveWorkbench'

export function useLiveScopeAndOps(deps: { capitalBaseline: Ref<any>; activeSessionId: () => number | null; watchedSessionId: Ref<number | null>; loadCapitalBaseline: () => Promise<void> }) {

  const { capitalBaseline, activeSessionId, watchedSessionId, loadCapitalBaseline } = deps

// ---- 存量/外部仓是否纳入风控（代卖）：会话级开关（运行中可切，不重启）----
const sellScopeBusy = ref<number | null>(null)
function sellScopeOf(s: LiveSessionItem): 'full' | 'platform_only' {
  return s.sell_scope === 'full' ? 'full' : 'platform_only'
}
function sellScopeTitle(s: LiveSessionItem): string {
  const cur = sellScopeOf(s)
  const src = s.sell_scope_source === 'session'
    ? '本会话已显式设置' : `本会话未设置，跟随全局默认（${s.sell_scope_global || 'platform_only'}）`
  return cur === 'full'
    ? `存量/外部持仓已纳入风控并按整仓代卖；池外仓不在虚拟账本内、与本开关无关（${src}）`
    : `存量/外部仓仍纳入风控计算、触发会落 stop_loss/trailing_stop 事件并每日首条 warn 告警，但未授权代卖时不下单（下单前数量夹到平台仓，为 0 则跳过并记 sell_scope/skip）；可在持仓表逐只开启「代卖授权」；池外仓不在虚拟账本内、与本开关无关（${src}）`
}
async function toggleSellScope(s: LiveSessionItem) {
  if (sellScopeBusy.value === s.id) return
  const next: 'full' | 'platform_only' = sellScopeOf(s) === 'full' ? 'platform_only' : 'full'
  if (next === 'full') {
    const ok = window.confirm(
      `即将把「${s.name}」的存量/外部持仓纳入风控代卖。\n\n` +
      '⚠ 开启后会扩大代卖范围，可能立刻对存量仓产生止损单。\n' +
      '• 系统会先做全量对账（真实现金 / 持仓市值 / 逐只持仓），账不齐会拒绝开启；\n' +
      '• 运行中立即生效（下一轮 tick），无需重启会话；\n' +
      '• 已提交未成交的委托不会撤销，只是后续新卖单按整仓口径。\n\n' +
      '确认开启？',
    )
    if (!ok) return
  }
  sellScopeBusy.value = s.id
  try {
    const res = await setLiveSessionSellScope(s.id, next, next === 'full' ? '界面开启存量仓纳入风控' : '界面关闭存量仓纳入风控')
    // 就地更新（列表对象与工作台同源）
    s.sell_scope = res.new
    s.sell_scope_source = 'session'
    alert(res.message)
  } catch (e: any) {
    alert(e?.response?.data?.message || e?.message || '切换失败')
  } finally {
    sellScopeBusy.value = null
  }
}

// ---- 按标的授权代卖（platform_only 下逐票放行；默认无记录 = 不代卖）----
// 与会话级 sell_scope 开关相互独立：这里不改 full/platform_only，只对单个代码
// 放开「下单前不夹到平台仓」。变更由后端写审计事件，下一轮 tick 生效。
const positionScopes = ref<Set<string>>(new Set())
const scopeModal = ref<{ row: PositionRow; sessionId: number; code: string; enabled: boolean } | null>(null)
const scopeBusy = ref(false)
const scopeFeedback = ref<{ ok: boolean; text: string } | null>(null)

function isScopeAuthorized(code: string): boolean {
  return positionScopes.value.has(code)
}

async function loadPositionScopes(id: number) {
  try {
    const data = await getLivePositionScopes(id)
    if (activeSessionId() !== id) return
    positionScopes.value = new Set(data.enabled_codes || [])
  } catch { /* 旧后端/迁移未应用 → 空集合（等价全部未授权） */ }
}

/** 打开二次确认：展示整仓数量、当前价、预估金额后再放开/收回。 */
function openScopeConfirm(p: PositionRow) {
  const sid = activeSessionId()
  if (sid === null) {
    scopeFeedback.value = { ok: false, text: '请先在工作台选择会话' }
    return
  }
  scopeModal.value = {
    row: p, sessionId: sid, code: p.stock_code,
    enabled: !isScopeAuthorized(p.stock_code),
  }
}

/** 当前价估算：市值/数量，缺失回退成本价；仅用于确认框展示。 */
function scopePrice(p: PositionRow): number {
  if (p.quantity > 0 && p.market_value > 0) return p.market_value / p.quantity
  return p.avg_cost || 0
}
function scopeAmount(p: PositionRow): number {
  if (p.market_value > 0) return p.market_value
  return scopePrice(p) * (p.quantity || 0)
}

async function confirmScopeToggle() {
  const m = scopeModal.value
  if (!m || scopeBusy.value) return
  scopeBusy.value = true
  scopeFeedback.value = null
  try {
    const res = await setLivePositionScope(m.sessionId, m.code, m.enabled)
    const next = new Set(positionScopes.value)
    if (m.enabled) next.add(m.code)
    else next.delete(m.code)
    positionScopes.value = next
    scopeModal.value = null
    scopeFeedback.value = { ok: true, text: res.message }
  } catch (e: any) {
    scopeFeedback.value = {
      ok: false,
      text: e?.response?.data?.message || e?.message || '代卖授权变更失败',
    }
  } finally {
    scopeBusy.value = false
  }
}

function scopeCellTitle(code: string): string {
  return isScopeAuthorized(code)
    ? '已授权代卖：该代码触发止损/移动止损时按整仓可卖量下单（T+1/涨跌停/审批/时点等闸门照旧）'
    : '未授权代卖：风控照常计算并落触发事件、每日首条 warn 告警，但下单前数量夹到平台仓（为 0 则不下单并记 sell_scope/skip）'
}

// ---- 运维操作：手工改账 / 差异核销（二次确认 + 后端审计）----
const opsFeedback = ref<{ ok: boolean; text: string } | null>(null)

// ---- 桥连通状态 + 账户级风控线（2026-11-30 体检补齐入口）----
const bridge = ref<LiveBridgeStatus | null>(null)
const bridgeBusy = ref(false)
const bridgeError = ref('')
const channelHealth = ref<LiveSessionChannelHealth | null>(null)
const channelHealthBusy = ref(false)

async function loadBridge() {
  const id = watchedSessionId.value
  if (id === null) { bridge.value = null; return }
  bridgeBusy.value = true
  bridgeError.value = ''
  try { bridge.value = await getLiveSessionBridgeStatus(id) }
  catch (e: any) {
    bridge.value = null
    bridgeError.value = e?.response?.data?.message || e?.message || '桥状态读取失败'
  } finally { bridgeBusy.value = false }
}

async function loadChannelHealth() {
  const id = watchedSessionId.value
  if (id === null) { channelHealth.value = null; return }
  channelHealthBusy.value = true
  try { channelHealth.value = await getLiveSessionChannelHealth(id) }
  catch { channelHealth.value = null }
  finally { channelHealthBusy.value = false }
}

const bridgeBadge = computed(() => {
  const b = bridge.value
  if (!b || b.online === null) return { cls: 'badge-gray', text: '桥状态未知' }
  return b.online
    ? { cls: 'badge-green', text: '桥在线' }
    : { cls: 'badge-red', text: '桥离线' }
})

// 会话列表异步加载完成后才有 watchedSessionId，这里跟着切会话重取桥状态
watch(watchedSessionId, (id) => {
  if (id === null) { bridge.value = null; capitalBaseline.value = null; return }
  void loadBridge()
  // 资金基准来源随聚焦会话切换（红字横幅/重置入口都按会话隔离）
  void loadCapitalBaseline()
})

const risk = ref<LiveAccountRisk | null>(null)
const riskBusy = ref(false)
const riskError = ref('')
const riskRecoverReason = ref('')
const riskForm = ref({
  enabled: false,
  max_drawdown: '' as number | string,
  daily_loss_limit: '' as number | string,
})

/** 后端阈值是比率（0.15），界面按百分数展示（15%）。 */
function _pct(v: number | null | undefined): number | string {
  return v === null || v === undefined ? '' : Number((v * 100).toFixed(4))
}

function _ratio(raw: number | string): number | null {
  if (raw === '' || raw === null || raw === undefined) return null
  const n = Number(raw)
  return Number.isFinite(n) && n > 0 ? n / 100 : null
}

function _applyRisk(data: LiveAccountRisk) {
  risk.value = data
  riskForm.value = {
    enabled: !!data.enabled,
    max_drawdown: _pct(data.max_drawdown),
    daily_loss_limit: _pct(data.daily_loss_limit),
  }
}

async function loadRisk() {
  const id = watchedSessionId.value
  if (id === null) { risk.value = null; return }
  riskBusy.value = true
  riskError.value = ''
  try { _applyRisk(await getLiveAccountRisk(id)) }
  catch (e: any) {
    risk.value = null
    riskError.value = e?.response?.data?.message || e?.message || '账户风控读取失败'
  } finally { riskBusy.value = false }
}

async function saveRisk() {
  const id = watchedSessionId.value
  if (id === null) { riskError.value = '请先聚焦一个会话'; return }
  // 三态提交（2026-12-24）：只下发「本次确实改动」的阈值——未改的键不下发
  // （后端键缺失=不改），清空字段下发 null（后端写 NULL=不设该条线）。
  const body: {
    enabled: boolean
    max_drawdown?: number | null
    daily_loss_limit?: number | null
  } = { enabled: riskForm.value.enabled }
  const mdd = _ratio(riskForm.value.max_drawdown)
  const dll = _ratio(riskForm.value.daily_loss_limit)
  if (riskForm.value.max_drawdown !== '' && mdd === null) {
    riskError.value = '最大回撤须为大于 0 的百分数'; return
  }
  if (riskForm.value.daily_loss_limit !== '' && dll === null) {
    riskError.value = '单日亏损阈值须为大于 0 的百分数'; return
  }
  const sameMdd = String(riskForm.value.max_drawdown) === String(_pct(risk.value?.max_drawdown))
  const sameDll = String(riskForm.value.daily_loss_limit) === String(_pct(risk.value?.daily_loss_limit))
  if (!sameMdd) body.max_drawdown = mdd
  if (!sameDll) body.daily_loss_limit = dll
  const shownMdd = body.max_drawdown === undefined
    ? (risk.value?.max_drawdown == null ? '不设' : `${_pct(risk.value.max_drawdown)}%（不改）`)
    : (body.max_drawdown === null ? '不设（清除该线）' : `${body.max_drawdown * 100}%`)
  const shownDll = body.daily_loss_limit === undefined
    ? (risk.value?.daily_loss_limit == null ? '不设' : `${_pct(risk.value.daily_loss_limit)}%（不改）`)
    : (body.daily_loss_limit === null ? '不设（清除该线）' : `${body.daily_loss_limit * 100}%`)
  const summary = `开关=${body.enabled ? '开' : '关'}，`
    + `最大回撤=${shownMdd}，`
    + `单日亏损=${shownDll}`
  if (!window.confirm(`确认修改会话 #${id} 的账户级风控（运行中即时生效于后续 bar 判定）？\n\n${summary}`)) return
  riskBusy.value = true
  riskError.value = ''
  try {
    _applyRisk(await updateLiveAccountRisk(id, body))
    opsFeedback.value = { ok: true, text: '账户级风控已保存' }
  } catch (e: any) {
    riskError.value = e?.response?.data?.message || e?.message || '保存失败'
  } finally { riskBusy.value = false }
}

async function recoverRisk() {
  const id = watchedSessionId.value
  if (id === null) return
  const reason = riskRecoverReason.value.trim()
  if (!window.confirm(
    `确认人工恢复会话 #${id} 的账户级熔断？\n\n`
    + `恢复后新开仓恢复，峰值基准沿用当前账户；原因会写入审计。\n`
    + `恢复原因：${reason || '（未填）'}`)) return
  riskBusy.value = true
  riskError.value = ''
  try {
    _applyRisk(await recoverLiveAccountRisk(id, reason || undefined))
    riskRecoverReason.value = ''
    opsFeedback.value = { ok: true, text: '账户级熔断已恢复' }
  } catch (e: any) {
    riskError.value = e?.response?.data?.message || e?.message || '恢复失败'
  } finally { riskBusy.value = false }
}

return {
  sellScopeBusy,
  sellScopeOf,
  sellScopeTitle,
  toggleSellScope,
  positionScopes,
  scopeModal,
  scopeBusy,
  scopeFeedback,
  isScopeAuthorized,
  loadPositionScopes,
  openScopeConfirm,
  scopePrice,
  scopeAmount,
  confirmScopeToggle,
  scopeCellTitle,
  opsFeedback,
  bridge,
  bridgeBusy,
  bridgeError,
  channelHealth,
  channelHealthBusy,
  loadBridge,
  loadChannelHealth,
  bridgeBadge,
  risk,
  riskBusy,
  riskError,
  riskRecoverReason,
  riskForm,
  _pct,
  _ratio,
  _applyRisk,
  loadRisk,
  saveRisk,
  recoverRisk,
}
}
