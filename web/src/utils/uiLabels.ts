/**
 * 全平台通用枚举 → 中文标签。
 * 只收录跨页面复用的状态/类型；页面专有词表仍放在各自视图内。
 */

export const RUN_STATUS_LABEL: Record<string, string> = {
  pending: '待运行',
  queued: '排队中',
  running: '运行中',
  stopping: '停止中',
  stopped: '已停止',
  completed: '已完成',
  succeeded: '已完成',
  success: '成功',
  finished: '已完成',
  done: '已完成',
  failed: '失败',
  error: '异常',
  canceled: '已取消',
  cancelled: '已取消',
  paused: '已暂停',
  skipped: '已跳过',
}

export function runStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return RUN_STATUS_LABEL[status] || status
}

export const SESSION_STATUS_LABEL: Record<string, string> = {
  running: '运行中',
  stopping: '停止中',
  stopped: '已停止',
}

export function sessionStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return SESSION_STATUS_LABEL[status] || status
}

export const ENGINE_LABEL: Record<string, string> = {
  tdx: '通达信 TQ',
  tdx_tq: '通达信 TQ',
  ths: '同花顺',
  ths_ui: '同花顺 UI',
  iquant: 'QMT 通道',
  qmt: 'QMT 通道',
  goldminer: '掘金量化',
  gm: '掘金量化',
}

export function engineLabel(engine: string | null | undefined): string {
  if (!engine) return '—'
  return ENGINE_LABEL[engine] || engine
}

/** 资金池拼盘口径：L2 同组合 / L3 跨组合。 */
export const PAIR_SCOPE_LABEL: Record<string, string> = {
  L2: '同组合',
  L3: '跨组合',
}

export function pairScopeLabel(scope: string | null | undefined): string {
  if (!scope) return '—'
  return PAIR_SCOPE_LABEL[scope.toUpperCase()] || scope
}

export const PAIR_PLAN_STATUS_LABEL: Record<string, string> = {
  DRAFT: '草稿',
  APPROVED: '已批准',
  ACTIVE: '生效中',
  WATCH: '观察',
  SUSPENDED: '暂停',
  ARCHIVED: '已归档',
  QUEUED: '排队中',
  EXPIRED: '已过期',
  RETIRED: '已退役',
}

export function pairPlanStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return PAIR_PLAN_STATUS_LABEL[status.toUpperCase()] || status
}

export const PAIR_EVAL_STATUS_LABEL: Record<string, string> = {
  GO: '通过',
  NO_GO: '不通过',
  WATCH: '观察',
  PENDING: '待评估',
  UNKNOWN: '未知',
}

export function pairEvalStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return PAIR_EVAL_STATUS_LABEL[status.toUpperCase()] || status
}

export const PAIR_EDGE_STATUS_LABEL: Record<string, string> = {
  ACTIVE: '生效中',
  WATCH: '观察',
  SUSPENDED: '暂停',
  RETIRED: '已退役',
  INACTIVE: '已失效',
  PENDING: '待生效',
  CANCELED: '已取消',
}

export function pairEdgeStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return PAIR_EDGE_STATUS_LABEL[status.toUpperCase()] || status
}

export const PAIR_HEALTH_STATUS_LABEL: Record<string, string> = {
  ACTIVE: '正常',
  WATCH: '观察',
  SUSPENDED: '暂停',
  INSUFFICIENT: '数据不足',
}

export function pairHealthStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return PAIR_HEALTH_STATUS_LABEL[status.toUpperCase()] || status
}

export const CAPITAL_QUOTA_STATUS_LABEL: Record<string, string> = {
  ok: '正常',
  degraded: '降级',
  not_derivable: '不可推导',
  disabled: '已禁用',
  no_history: '无历史数据',
}

export function capitalQuotaStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return CAPITAL_QUOTA_STATUS_LABEL[status] || status
}

/** 缠论命令单/订单表状态（ChanOrderSheet.status）。 */
export const CHAN_ORDER_STATUS_LABEL: Record<string, string> = {
  draft: '草稿',
  approved: '已批准',
  pending_send: '待发送',
  submitted: '已报未成',
  partial: '部分成交',
  filled: '已成交',
  rejected: '被拒',
  canceled: '已撤单',
  frozen: '已冻结',
}

export function chanOrderStatusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return CHAN_ORDER_STATUS_LABEL[status] || status
}

/** 缠论信号类型（OPEN/ADD/REDUCE/CLOSE）。 */
export const CHAN_SIGNAL_TYPE_LABEL: Record<string, string> = {
  OPEN: '开仓',
  ADD: '加仓',
  REDUCE: '减仓',
  CLOSE: '清仓',
}

export function chanSignalTypeLabel(t: string | null | undefined): string {
  if (!t) return '—'
  return CHAN_SIGNAL_TYPE_LABEL[t.toUpperCase()] || t
}
