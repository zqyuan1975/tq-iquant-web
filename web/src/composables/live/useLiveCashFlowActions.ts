import { ref, type Ref } from 'vue'
import { getLiveCashFlows, createLiveCashFlow, reverseLiveCashFlow, type LiveCashFlowItem, type LiveSessionItem } from '../../api'
import { beijingDayKey, formatMoney2 } from '../../utils/liveWorkbench'

export function useLiveCashFlowActions(deps: { cashFlowModal: Ref<any>; cashFlows: Ref<any>; cashFlowError: Ref<string>; cashFlowSaving: Ref<boolean>; cashFlowForm: Ref<any>; sessionPortfolioIds: (s: LiveSessionItem) => number[] }) {

  const { cashFlowModal, cashFlows, cashFlowError, cashFlowSaving, cashFlowForm, sessionPortfolioIds } = deps

// ---- 外部现金流台账（入金/出金/分红/其他）----
function openCashFlows(s: LiveSessionItem) {
  cashFlowModal.value = { session: s }
  cashFlowError.value = ''
  cashFlows.value = null
  const pids = sessionPortfolioIds(s)
  cashFlowForm.value = {
    portfolio_id: pids[0] ?? null,
    flow_type: 'deposit',
    amount: '',
    flow_date: beijingDayKey(Date.now()),
    note: '',
  }
  void loadCashFlows(s.id)
}

async function loadCashFlows(sessionId: number) {
  try {
    const d = await getLiveCashFlows(sessionId)
    if (cashFlowModal.value?.session.id !== sessionId) return
    cashFlows.value = d
  } catch (e: any) {
    cashFlowError.value = e?.response?.data?.message || e?.message || '台账加载失败'
  }
}

async function submitCashFlow() {
  if (!cashFlowModal.value) return
  const sid = cashFlowModal.value.session.id
  const pid = cashFlowForm.value.portfolio_id
  const amount = Number(cashFlowForm.value.amount)
  if (pid === null) {
    cashFlowError.value = '请选择组合策略'
    return
  }
  if (!Number.isFinite(amount) || amount === 0) {
    cashFlowError.value = '金额需为非 0 数字（入金/出金/分红传正数，其他可按正负判方向）'
    return
  }
  cashFlowSaving.value = true
  cashFlowError.value = ''
  try {
    await createLiveCashFlow(sid, {
      portfolio_id: pid,
      flow_type: cashFlowForm.value.flow_type,
      amount,
      flow_date: cashFlowForm.value.flow_date || null,
      note: cashFlowForm.value.note.trim() || null,
    })
    cashFlowForm.value.amount = ''
    cashFlowForm.value.note = ''
    await loadCashFlows(sid)
  } catch (e: any) {
    cashFlowError.value = e?.response?.data?.message || e?.message || '登记失败'
  } finally {
    cashFlowSaving.value = false
  }
}

function closeCashFlows() {
  cashFlowModal.value = null
  cashFlows.value = null
  cashFlowError.value = ''
}

/** 台账净流入（按组合；弹窗底部汇总）。 */
function netInflowOf(pid: number): string {
  const row = cashFlows.value?.net_inflow?.find((x: any) => x.portfolio_id === pid)
  return row ? formatMoney2(Number(row.net_inflow)) : '—'
}

// ---- C2 现金流红冲（2026-11-30 前端接通）：二次确认 + 强制原因留痕 ----
// 后端不做物理删除：冲正＝反向补一笔同类型流水并作废原行（Σamount 归零），
// 原因写入红冲行备注；同一笔只能冲一次，红冲行本身不可再冲。
const reverseTarget = ref<LiveCashFlowItem | null>(null)
const reverseReason = ref('')
const reverseBusy = ref(false)
const reverseError = ref('')

function openReverse(f: LiveCashFlowItem) {
  reverseTarget.value = f
  reverseReason.value = ''
  reverseError.value = ''
}

function closeReverse() {
  reverseTarget.value = null
  reverseReason.value = ''
  reverseError.value = ''
}

async function submitReverse() {
  const target = reverseTarget.value
  const sid = cashFlowModal.value?.session.id
  if (!target || sid === undefined) return
  const reason = reverseReason.value.trim()
  if (!reason) {
    reverseError.value = '必须填写冲正原因（会写入红冲行备注，作为审计留痕）'
    return
  }
  reverseBusy.value = true
  reverseError.value = ''
  try {
    await reverseLiveCashFlow(sid, target.id, reason)
    closeReverse()
    await loadCashFlows(sid)
  } catch (e: any) {
    reverseError.value = e?.response?.data?.message || e?.message || '冲正失败'
  } finally {
    reverseBusy.value = false
  }
}

/** 台账行状态：已作废（被红冲）/红冲行/正常；只有正常行可冲正。 */
function cashFlowStatus(f: LiveCashFlowItem): { text: string; cls: string } {
  if (f.reversed_by_id || f.voided) return { text: '已作废', cls: 'badge-gray' }
  if (f.reversal_of_id) return { text: '红冲行', cls: 'badge-orange' }
  return { text: '正常', cls: 'badge-green' }
}

function canReverse(f: LiveCashFlowItem): boolean {
  return !f.voided && !f.reversed_by_id && !f.reversal_of_id
}

return {
  openCashFlows,
  loadCashFlows,
  submitCashFlow,
  closeCashFlows,
  netInflowOf,
  reverseTarget,
  reverseReason,
  reverseBusy,
  reverseError,
  openReverse,
  closeReverse,
  submitReverse,
  cashFlowStatus,
  canReverse,
}
}
