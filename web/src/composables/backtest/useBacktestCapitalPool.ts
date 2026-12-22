import { ref, computed, type Ref } from 'vue'
import {
  getCapitalDerive, getCapitalUtilization, listCashOutlets, evaluateCashOutlet,
  type GateReleaseResult, type CapitalQuotaDerivation, type CapitalUtilizationStats,
  type CashOutletItem, type CashOutletEvaluation, type BacktestDetailItem, type BacktestRecordItem,
} from '../../api'

export function useBacktestCapitalPool({ detail, currentRecord, errMsg }: { detail: Ref<BacktestDetailItem | null>; currentRecord: Ref<BacktestRecordItem | null>; errMsg: (e: any) => string }) {

// ===== 门控释放/召回时间轴（0021 D4，只读）=====
const gateRelease = computed<GateReleaseResult | null>(
  () => detail.value?.gate_release ?? null,
)
const GATE_RELEASE_STATUS_TEXT: Record<string, string> = {
  IDLE: '空闲',
  PENDING_RELEASE: '待释放（延迟期）',
  RELEASED: '已释放',
  REOPENING: '召回中',
}
const GATE_RELEASE_REASON_TEXT: Record<string, string> = {
  gate_closed_confirmed: '门控关闭确认',
  release_delayed: '释放延迟中',
  release_done: '释放生效',
  release_held_unknown: '门控不可判定，暂缓释放',
  release_cancelled_gate_reopened: '门控恢复，未释放额作废',
  recall_issued: '恢复确认，发起召回',
  recall_complete: '召回完成',
  recall_shortfall: '召回逾期未归还',
  gate_unknown_no_release: '门控不可判定（不释放）',
  no_change: '无变化',
}
function gateReleaseStatusText(status: string): string {
  return GATE_RELEASE_STATUS_TEXT[status] || status
}
function gateReleaseReasonText(reason: string): string {
  return GATE_RELEASE_REASON_TEXT[reason] || reason
}
const GATE_RELEASE_GATE_TEXT: Record<string, string> = {
  OPEN: '门控开启',
  CLOSED: '门控关闭',
  UNKNOWN: '门控未知',
}
function gateReleaseGateText(gate: string): string {
  return GATE_RELEASE_GATE_TEXT[gate] || '门控状态'
}
const gateReleaseEvents = computed(() => {
  const events = gateRelease.value?.events || []
  // 只展示有动作的时点（no_change 日不堆表），最多保留最近 60 条
  return events
    .filter(e => (e.reasons || []).some(r => r !== 'no_change'))
    .slice(-60)
})

// ===== 资金池额度推导（0021 A4，只读；按钮触发，避免进详情即发请求）=====
const capitalDerive = ref<CapitalQuotaDerivation | null>(null)
const capitalDeriveLoading = ref(false)
const capitalDeriveError = ref('')
const capitalDeriveNotDerivable = ref('')
const CAPITAL_BINDING_LABEL: Record<string, string> = {
  sum_strategy_gross: '策略毛额度之和',
  max_holdings: '持仓数量上限',
  target_utilization: '目标仓位上限',
  equity_cap: '权益上限',
  single_open_ratio: '单仓目标',
  max_order_amount: '单笔绝对上限',
  max_order_pct_equity: '单笔权益比例上限',
  max_single_position_pct: '单票集中度上限',
}
function capitalBindingLabel(key: string): string {
  return CAPITAL_BINDING_LABEL[key] || key
}

async function loadCapitalDerive() {
  const pid = currentRecord.value?.portfolio_strategy_id
  if (!pid) {
    capitalDeriveError.value = '当前记录缺少组合信息，无法查询额度推导'
    return
  }
  capitalDeriveLoading.value = true
  capitalDeriveError.value = ''
  capitalDeriveNotDerivable.value = ''
  try {
    capitalDerive.value = await getCapitalDerive({ portfolio_id: pid })
  } catch (e) {
    capitalDerive.value = null
    const body = (e as any)?.response?.data
    if (body?.code === 422) {
      capitalDeriveNotDerivable.value = body.message || '当前配置下不可推导'
    } else {
      capitalDeriveError.value = errMsg(e)
    }
  } finally {
    capitalDeriveLoading.value = false
  }
}

// ===== 资金池 C6：历史利用率 / 容量斜率 / 现金出口候选（全部只读）=====
const utilization = ref<CapitalUtilizationStats | null>(null)
const utilizationLoading = ref(false)
const utilizationError = ref('')

async function loadUtilization() {
  const pid = currentRecord.value?.portfolio_strategy_id
  if (!pid) {
    utilizationError.value = '当前记录缺少组合信息，无法查询利用率'
    return
  }
  utilizationLoading.value = true
  utilizationError.value = ''
  try {
    utilization.value = await getCapitalUtilization({
      portfolio_id: pid,
      record_id: currentRecord.value?.id,
      source: 'backtest',
    })
  } catch (e) {
    utilization.value = null
    utilizationError.value = errMsg(e)
  } finally {
    utilizationLoading.value = false
  }
}

const outlets = ref<CashOutletItem[]>([])
const outletsLoading = ref(false)
const outletsError = ref('')
const outletsDisabled = ref(false)
const outletEvaluations = ref<Record<number, CashOutletEvaluation>>({})
const outletEvaluating = ref<number | null>(null)
const outletEvalError = ref('')

async function loadOutlets() {
  outletsLoading.value = true
  outletsError.value = ''
  try {
    const data = await listCashOutlets()
    outletsDisabled.value = data.enabled === false
    outlets.value = data.items ?? []
  } catch (e) {
    outlets.value = []
    outletsError.value = errMsg(e)
  } finally {
    outletsLoading.value = false
  }
}

async function evaluateOutlet(row: CashOutletItem) {
  outletEvaluating.value = row.id
  outletEvalError.value = ''
  try {
    const result = await evaluateCashOutlet(row.id, {})
    outletEvaluations.value = { ...outletEvaluations.value, [row.id]: result }
  } catch (e) {
    outletEvalError.value = errMsg(e)
  } finally {
    outletEvaluating.value = null
  }
}

function outletCodesText(row: CashOutletItem): string {
  const evaluation = outletEvaluations.value[row.id]
  if (!evaluation) return row.verified ? '已验证' : '未验证'
  return evaluation.status === 'READY' ? '可借（只读）' : evaluation.codes.join('、')
}

function ratioText(v: string | null | undefined): string {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v)
  return Number.isFinite(n) ? `${(n * 100).toFixed(2)}%` : String(v)
}

return {
  gateRelease,
  GATE_RELEASE_STATUS_TEXT,
  GATE_RELEASE_REASON_TEXT,
  gateReleaseStatusText,
  gateReleaseReasonText,
  GATE_RELEASE_GATE_TEXT,
  gateReleaseGateText,
  gateReleaseEvents,
  capitalDerive,
  capitalDeriveLoading,
  capitalDeriveError,
  capitalDeriveNotDerivable,
  CAPITAL_BINDING_LABEL,
  capitalBindingLabel,
  loadCapitalDerive,
  utilization,
  utilizationLoading,
  utilizationError,
  loadUtilization,
  outlets,
  outletsLoading,
  outletsError,
  outletsDisabled,
  outletEvaluations,
  outletEvaluating,
  outletEvalError,
  loadOutlets,
  evaluateOutlet,
  outletCodesText,
  ratioText,
}
}
