import { ref, computed, type Ref } from 'vue'
import {
  stopLiveSession, getLiveStopAudits, getLiveReconciliationReports, generateLiveReconciliationReport, getLivePortfolioDaily,
  type LiveSessionItem, type LiveStopAuditItem, type LiveReconciliationReportItem, type LivePortfolioDailyItem,
} from '../../api'

export function useLiveAuditReports(deps: { sessions: Ref<LiveSessionItem[]>; watchedSessionId: Ref<any>; load: () => Promise<void> }) {

  const { sessions, watchedSessionId, load } = deps

const stopAuditModal = ref<{ session: LiveSessionItem } | null>(null)
const stopAudits = ref<LiveStopAuditItem[]>([])
const stopAuditPath = ref('')
const stopAuditLoading = ref(false)
const stopAuditError = ref('')

async function openStopAudits(s: LiveSessionItem) {
  stopAuditModal.value = { session: s }
  stopAudits.value = []
  stopAuditPath.value = ''
  stopAuditError.value = ''
  void loadStopAudits(s.id)
}

async function loadStopAudits(sessionId: number) {
  stopAuditLoading.value = true
  stopAuditError.value = ''
  try {
    const d = await getLiveStopAudits(sessionId, 100)
    if (stopAuditModal.value?.session.id !== sessionId) return
    stopAudits.value = d?.items || []
    stopAuditPath.value = d?.path || ''
  } catch (e: any) {
    stopAuditError.value = e?.response?.data?.message || e?.message || '停止审计加载失败'
  } finally {
    stopAuditLoading.value = false
  }
}

function closeStopAudits() {
  stopAuditModal.value = null
  stopAudits.value = []
  stopAuditPath.value = ''
  stopAuditError.value = ''
}

/** 停止审计 ↔ 关键事件检索联动：按会话 + 审计当日落到同一批决策事件。 */
function stopAuditEventUrl(a: LiveStopAuditItem): string {
  const day = (a.ts || '').slice(0, 10)
  const q = new URLSearchParams({ session_id: String(a.session_id) })
  if (day) { q.set('start', day); q.set('end', day) }
  return `/events?${q.toString()}`
}

function stopAuditResultBadge(a: LiveStopAuditItem): string {
  return a.result === 'success' ? 'badge-green' : 'badge-red'
}

// ---- C4 每日对账日报：列表 + 立即生成（需运行中）----
// 日报/净值属于「历史可回看」数据：无运行中会话时回退到列表首个会话，
// 停止后仍可查看，不必等重新启动。
const wbTargetSessionId = computed<number | null>(
  () => watchedSessionId.value ?? sessions.value[0]?.id ?? null,
)
const reports = ref<LiveReconciliationReportItem[]>([])
const reportsLoading = ref(false)
const reportsGenerating = ref(false)
const reportsError = ref('')
const reportsNotice = ref('')

async function loadReports() {
  const id = wbTargetSessionId.value
  if (id === null) return
  reportsLoading.value = true
  reportsError.value = ''
  try {
    const rows = await getLiveReconciliationReports(id, 30)
    if (wbTargetSessionId.value !== id) return
    reports.value = rows || []
  } catch (e: any) {
    reportsError.value = e?.response?.data?.message || e?.message || '日报加载失败'
  } finally {
    reportsLoading.value = false
  }
}

async function generateReport() {
  const id = wbTargetSessionId.value
  if (id === null) return
  reportsGenerating.value = true
  reportsError.value = ''
  reportsNotice.value = ''
  try {
    const row = await generateLiveReconciliationReport(id)
    reportsNotice.value = `已生成 ${row?.report_date || '当日'} 对账日报`
    await loadReports()
  } catch (e: any) {
    reportsError.value = e?.response?.data?.message || e?.message || '生成失败'
  } finally {
    reportsGenerating.value = false
  }
}

// ---- A3 组合资金日序列：净值曲线（按日汇总各组合总资产）----
const portfolioDaily = ref<LivePortfolioDailyItem[]>([])
const portfolioDailyLoading = ref(false)
const portfolioDailyDays = ref(30)
const portfolioDailyError = ref('')

async function loadPortfolioDaily() {
  const id = wbTargetSessionId.value
  if (id === null) return
  portfolioDailyLoading.value = true
  portfolioDailyError.value = ''
  try {
    const rows = await getLivePortfolioDaily(id, portfolioDailyDays.value)
    if (wbTargetSessionId.value !== id) return
    portfolioDaily.value = rows || []
  } catch (e: any) {
    portfolioDailyError.value = e?.response?.data?.message || e?.message || '净值序列加载失败'
  } finally {
    portfolioDailyLoading.value = false
  }
}

/** 按日汇总全部组合的总资产（升序），供 SVG 曲线使用。 */
const equitySeries = computed(() => {
  const byDay = new Map<string, number>()
  for (const r of portfolioDaily.value) {
    if (r.total_value === null || r.total_value === undefined) continue
    byDay.set(r.trade_date, (byDay.get(r.trade_date) || 0) + Number(r.total_value))
  }
  return Array.from(byDay.entries())
    .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))
    .map(([date, value]) => ({ date, value }))
})

/** SVG 折线几何（无图表库依赖；首尾等距铺满 600×160 视口）。 */
const equityChart = computed(() => {
  const rows = equitySeries.value
  if (rows.length === 0) return null
  const W = 600
  const H = 160
  const values = rows.map((r) => r.value)
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = max - min || 1
  const pts = rows.map((r, i) => {
    const x = rows.length === 1 ? W / 2 : (i / (rows.length - 1)) * W
    const y = H - ((r.value - min) / span) * (H - 16) - 8
    return { x, y, ...r }
  })
  const points = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')
  return { width: W, height: H, points, min, max, pts }
})

async function stopSession(id: number) {
  // 二次确认（2026-11-20）：停止按钮紧挨会话行、一点就停，且停止会跳过当日日终，
  // 必须先让操作者看到后果再发请求；取消则不发任何请求。
  const name = sessions.value.find((s) => s.id === id)?.name
  const label = name ? `「${name}」` : ` #${id}`
  if (!window.confirm(
    `确定停止会话${label}？\n\n`
    + '停止后当日 14:30 日终估值与 15:05 收盘清扫、风控都不再执行；\n'
    + '需重新启动该会话才能补跑。\n\n确认停止？'
  )) return
  // 先停后端成功再关流（audit M3）：stop 后端会经流推 canceled 终态事件，
  // 先关流会错过清扫；API 失败则保持流开着（会话实际仍在运行）。
  try {
    await stopLiveSession(id)
    load() // 多会话并行：load 会重开所有 running 流、关停已停会话的流
  } catch (e: any) {
    alert(e?.message || '停止失败')
  }

}

return {
  stopAuditModal,
  stopAudits,
  stopAuditPath,
  stopAuditLoading,
  stopAuditError,
  openStopAudits,
  loadStopAudits,
  closeStopAudits,
  stopAuditEventUrl,
  stopAuditResultBadge,
  wbTargetSessionId,
  reports,
  reportsLoading,
  reportsGenerating,
  reportsError,
  reportsNotice,
  loadReports,
  generateReport,
  portfolioDaily,
  portfolioDailyLoading,
  portfolioDailyDays,
  portfolioDailyError,
  loadPortfolioDaily,
  equitySeries,
  equityChart,
  stopSession,
}
}
