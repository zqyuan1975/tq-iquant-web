<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import {
  getHealthOverview, getTdxGateStatus, setTdxGateOverride,
  clearTdxGateOverride, liquidateAllSessions, getLiveEngineRegistry,
  type HealthOverview, type TdxGateStatus, type LiveEngineRegistry,
} from '../api'
import { sessionStatusLabel } from '../utils/uiLabels'

interface PlaybookCheck {
  label: string
  detail: string
  to?: string
  linkText?: string
}

interface PlaybookItem {
  key: string
  title: string
  symptom: string
  checks: PlaybookCheck[]
}

const overview = ref<HealthOverview | null>(null)
const loading = ref(false)
const errorMsg = ref('')
let timer: ReturnType<typeof setInterval> | null = null

// ---- 高危与通道运维：TQ 闸覆盖 / 紧急全平（二次确认 + 后端审计）----
const opsFeedback = ref<{ ok: boolean; text: string } | null>(null)

const gate = ref<TdxGateStatus | null>(null)
const gateLoading = ref(false)
const gateError = ref('')
const gateClearing = ref(false)
const gateModal = ref(false)
const gateMinutes = ref<number | string>(30)
const gateReason = ref('')
const gateBusy = ref(false)
const gateModalError = ref('')
// 前端上限跟随后端 tq_gate.override_max_minutes（默认 120），避免文案/校验与夹紧值漂移
const gateMaxMinutes = computed(() => {
  const raw = Number(gate.value?.config?.override_max_minutes)
  return Number.isInteger(raw) && raw >= 1 ? raw : 120
})

async function loadGate() {
  gateLoading.value = true
  gateError.value = ''
  try {
    gate.value = await getTdxGateStatus()
  } catch (e) {
    gateError.value = '读取 TQ 闸状态失败：' + (e instanceof Error ? e.message : String(e))
  } finally {
    gateLoading.value = false
  }
}

function openGateModal() {
  gateMinutes.value = Math.min(30, gateMaxMinutes.value)
  gateReason.value = ''
  gateModalError.value = ''
  gateModal.value = true
}

async function submitGateOverride() {
  if (gateBusy.value) return
  const minutes = Number(gateMinutes.value)
  if (!Number.isInteger(minutes) || minutes < 1 || minutes > gateMaxMinutes.value) {
    gateModalError.value = `覆盖时长须为 1–${gateMaxMinutes.value} 分钟的整数`; return
  }
  if (!gateReason.value.trim()) {
    gateModalError.value = '必须填写覆盖原因（写审计事件）'; return
  }
  gateBusy.value = true
  gateModalError.value = ''
  try {
    const gateResp = await setTdxGateOverride({
      confirm: true, reason: gateReason.value.trim(), minutes,
    })
    gateModal.value = false
    // 回显用响应里的实际值（后端按 tq_gate.override_max_minutes 夹紧；
    // 2026-11-28 审计修复：原实现写死请求值误导操作者，前端上限也已同步该配置）
    const respMinutes = Number((gateResp?.override as any)?.minutes
      ?? (gateResp?.override as any)?.override_minutes ?? minutes)
    const effective = Number.isFinite(respMinutes) && respMinutes > 0 ? respMinutes : minutes
    opsFeedback.value = {
      ok: true,
      text: `TQ 闸已临时覆盖 ${effective} 分钟：P2 后台任务可抢占通道，到期自动恢复`,
    }
    await loadGate()
  } catch (e: any) {
    gateModalError.value = e?.response?.data?.message || e?.message || '覆盖失败'
  } finally {
    gateBusy.value = false
  }
}

async function clearGate() {
  if (gateClearing.value) return
  gateClearing.value = true
  try {
    await clearTdxGateOverride('故障向导手动解除')
    opsFeedback.value = { ok: true, text: 'TQ 闸覆盖已解除' }
    await loadGate()
  } catch (e: any) {
    opsFeedback.value = {
      ok: false,
      text: '解除覆盖失败：' + (e?.response?.data?.message || e?.message || String(e)),
    }
  } finally {
    gateClearing.value = false
  }
}

// 紧急全平 / 一键清仓（后端要求 confirm=LIQUIDATE）
const liquidateModal = ref(false)
const liquidateConfirmText = ref('')
const liquidateReason = ref('')
const liquidateOperator = ref('')
const liquidateClearMode = ref<'rules' | 'counter_available'>('rules')
// 集合竞价清仓：09:15 前提交时先挂顺延队列，09:15 以保护价报入当日集合竞价
const liquidateAuction = ref(false)
const liquidating = ref(false)
const liquidateError = ref('')
const selectedEngines = ref<number[]>([])

const ENGINE_LABELS: Record<string, string> = {
  tdx: '通达信 TQ 交易',
  ths: '同花顺独立交易',
  iquant: 'QMT / 迅投',
  goldminer: '掘金量化',
}

interface LiquidateTarget {
  sessionId: number
  name: string
  engine: string
  engineLabel: string
  online: boolean
  offlineReason: string
}

// 在线判别与健康总览同源（同一份 30s 快照，打开弹窗时再刷一次）：
// 会话必须运行中 + 主通道明确在线 + 未配置/桥心跳未报离线；离线会话不可勾选。
const liquidateTargets = computed<LiquidateTarget[]>(() =>
  (overview.value?.sessions || []).map((s) => {
    const primary = s.channel?.primary
    const bridgeOnline = s.bridge?.online
    const running = s.status === 'running'
    let offlineReason = ''
    if (!running) offlineReason = '会话未运行'
    else if (primary?.configured === false) offlineReason = '通道未配置'
    else if (bridgeOnline === false) offlineReason = '桥心跳离线'
    else if (primary?.online === false) offlineReason = '通道离线'
    else if (primary?.online !== true) offlineReason = '在线状态未知'
    return {
      sessionId: s.id,
      name: s.name,
      engine: s.engine || '—',
      engineLabel: ENGINE_LABELS[s.engine || ''] || s.engine || '未知引擎',
      online: !offlineReason,
      offlineReason,
    }
  }))

const onlineEngineIds = computed(() =>
  liquidateTargets.value.filter((t) => t.online).map((t) => t.sessionId))

// 在线状态轮询变化后，自动剔除已掉线的勾选，避免把指令推向离线引擎
watch(onlineEngineIds, (ids) => {
  const valid = new Set(ids)
  selectedEngines.value = selectedEngines.value.filter((id) => valid.has(id))
})

function toggleEngine(sessionId: number) {
  const target = liquidateTargets.value.find((t) => t.sessionId === sessionId)
  if (!target || !target.online) return
  selectedEngines.value = selectedEngines.value.includes(sessionId)
    ? selectedEngines.value.filter((id) => id !== sessionId)
    : [...selectedEngines.value, sessionId]
}

function selectAllOnlineEngines() {
  selectedEngines.value = [...onlineEngineIds.value]
}

function openLiquidateModal() {
  liquidateConfirmText.value = ''
  liquidateReason.value = ''
  liquidateOperator.value = ''
  liquidateClearMode.value = 'rules'
  liquidateAuction.value = false
  liquidateError.value = ''
  selectedEngines.value = [...onlineEngineIds.value]
  liquidateModal.value = true
  // 打开弹窗即刷新一次健康总览，保证「在线」判别不是 30s 前的旧快照
  void load()
  void loadRegistry()
}

async function submitLiquidate() {
  if (liquidating.value) return
  if (liquidateConfirmText.value.trim() !== 'LIQUIDATE') {
    liquidateError.value = '请输入 LIQUIDATE 以确认全平'; return
  }
  if (liquidateClearMode.value === 'counter_available') {
    if (!selectedEngines.value.length) {
      liquidateError.value = '请至少勾选一个在线交易引擎后再确认执行'; return
    }
    const stale = selectedEngines.value.filter(
      (id) => !onlineEngineIds.value.includes(id))
    if (stale.length) {
      liquidateError.value = `所选引擎已离线（会话 ${stale.join('、')}），请刷新在线状态后重选`
      return
    }
  }
  liquidating.value = true
  liquidateError.value = ''
  try {
    const reason = liquidateReason.value.trim() || undefined
    const op = liquidateOperator.value.trim() || undefined
    const clear = liquidateClearMode.value === 'counter_available'
      ? 'counter_available' : undefined
    const auction = liquidateAuction.value ? true : undefined
    // 一键清仓时把勾选的在线引擎 ID 定向下发；未选口径保持全部运行中会话
    const sessionIds = clear ? [...selectedEngines.value] : undefined
    // 按尾位按需补齐 undefined 占位，既兼容旧的两参/三参调用，
    // 又避免只勾 auction 时把 true 错放进 clearMode 槽位。
    const args: Parameters<typeof liquidateAllSessions> = ['LIQUIDATE', reason]
    if (op !== undefined || clear !== undefined || auction !== undefined || sessionIds !== undefined) {
      args.push(op)
    }
    if (clear !== undefined || auction !== undefined || sessionIds !== undefined) {
      args.push(clear)
    }
    if (auction !== undefined || sessionIds !== undefined) {
      args.push(auction)
    }
    if (sessionIds !== undefined) {
      args.push(sessionIds)
    }
    const res = await liquidateAllSessions(...args)
    liquidateModal.value = false
    const lines = (res.results || []).map((r) => {
      const sid = r.session_id
      const err = (r as Record<string, unknown>).error
      if (err) return `#${sid} 失败：${String(err)}`
      const sub = Number((r as Record<string, unknown>).submitted ?? 0)
      const blocked = Number((r as Record<string, unknown>).blocked ?? 0)
      const deferred = Number((r as Record<string, unknown>).deferred ?? 0)
      const skipped = Number((r as Record<string, unknown>).skipped ?? 0)
      const details = ((r as Record<string, unknown>).details || []) as Array<Record<string, unknown>>
      const skippedReasons = details
        .filter((d) => d.status !== 'submitted')
        .map((d) => `${String(d.code)} ${String(d.reason || d.status)}`)
        .slice(0, 3)
      return `#${sid} 受理 ${sub} 笔 / 被拦 ${blocked} 笔 / 顺延 ${deferred} 笔`
        + (skipped ? ` / 跳过 ${skipped} 笔` : '')
        + (skippedReasons.length ? `（${skippedReasons.join('；')}${details.filter((d) => d.status !== 'submitted').length > 3 ? '…' : ''}）` : '')
    })
    const auctionPending = (res.results || []).some(
      (r) => (r as Record<string, unknown>).auction_pending === true)
    opsFeedback.value = {
      ok: true,
      text: lines.length
        ? `${auctionPending ? '集合竞价清仓（已排入 09:15 集合竞价放行队列）' : '紧急全平'}：${lines.join('；')}`
        : '紧急全平：无运行中会话',
    }
  } catch (e: any) {
    liquidateError.value = e?.response?.data?.message || e?.message || '紧急全平失败'
  } finally {
    liquidating.value = false
  }
}

// 故障向导/健康总览/关键事件同源：都用 getHealthOverview() 的这一份事实。
// 只有带 fix（站内可执行、执行后该条会消失）的才进「故障」；其余是观察项。
const fixableProblems = computed(
  () => (overview.value?.problems || []).filter((p) => !!p.fix))
const observeProblems = computed(
  () => (overview.value?.problems || []).filter((p) => !p.fix))

const PLAYBOOK: PlaybookItem[] = [
  {
    key: 'channel',
    title: '交易通道断线 / 主备切换',
    symptom: '实盘工作台出现「通道离线」告警，下单失败或回执不再返回。',
    checks: [
      { label: '主通道状态', detail: '健康总览「通道」区确认 primary.online 与 configured；主通道不可用会亮 error。', to: '/health', linkText: '查看健康总览' },
      { label: '客户端进程', detail: '通达信/同花顺客户端是否仍在运行；ths 通道还需确认窗口标题与交接目录未被改动。', to: '/system', linkText: '核对通道配置' },
      { label: '通道守卫检查', detail: '健康总览「通道检查明细」逐项列出 5 项检查（主通道配置 / 客户端在线 / 运行态引擎注册 / 备用通道 / 无待生效配置）。停止态会话整体不判在线与备用通道，显示「不适用」；运行中未装备用通道属配置选择，也显示「不适用」而不是未通过。', to: '/health', linkText: '查看逐项明细' },
      { label: '近期通道事件', detail: '关键事件检索里 gate=channel_offline / channel_recovered，确认断线持续时间与恢复时间。', to: '/events', linkText: '检索通道事件' },
    ],
  },
  {
    key: 'market_stall',
    title: '行情停滞 / 数据陈旧',
    symptom: '引擎仍在运行，但最近 bar 很久没有推进，策略不产生新信号。',
    checks: [
      { label: '最近 bar 时间', detail: '健康总览「数据新鲜度」按周期列出 stale（落后）/empty（无 bar）数量；「未校验（抽样）」表示本次体检没覆盖到，不等于数据缺失。业务心跳开启时 /health 也带最近 bar。', to: '/health', linkText: '查看数据体检' },
      { label: '行情链路', detail: '确认行情源（TQ / 桥）在线；bridge_online=false 或客户端退出都会先表现为行情停摆。', to: '/health', linkText: '查看通道状态' },
      { label: '盘外误报', detail: '午休 11:30–13:00、盘后与非交易日不判停滞；先确认当前是否在连续竞价时段。', to: '/health', linkText: '查看当日任务' },
      { label: '关键事件', detail: '检索 gate=channel_offline，关键字填 market_data_stalled（事件 message 含「判据=market_data_stalled」；行情停滞类事件统一落在 channel_offline）。', to: '/events', linkText: '检索行情事件' },
    ],
  },
  {
    key: 'engine_stale',
    title: '引擎卡死 / 轮次不推进',
    symptom: '进程还在、/health 正常，但引擎长期没有新的 tick 或账户快照。',
    checks: [
      { label: '业务心跳', detail: '开启 health.business_probe_enabled 后，/health 的 business.sessions 会给出 last_tick_at / last_bar_at / 停滞秒数。', to: '/health', linkText: '查看健康总览' },
      { label: 'watchdog 扫描', detail: 'watchdog-status 的 last_scan_at 停止前进 = 扫描线程卡死；活跃告警明细在实盘工作台的通道/风险提示区查看（健康总览只给计数）。', to: '/live', linkText: '查看告警明细' },
      { label: '引擎层告警', detail: 'engine_stale 只进 watchdog 告警，不落决策事件；到实盘工作台看当前告警，通道类离线事件再去关键事件检索 gate=channel_offline。', to: '/live', linkText: '查看 watchdog 告警' },
      { label: '重启会话', detail: '确认无未完成委托后，在实盘工作台停止并重新启动该会话（本向导不代操作）。', to: '/live', linkText: '进入实盘工作台' },
    ],
  },
  {
    key: 'order_stuck',
    title: '委托卡住 / 待放行 / 待审批',
    symptom: '委托长期处于 deferred 或审批队列 pending，未成交也未撤销。',
    checks: [
      { label: '待放行委托', detail: '健康总览 alerts.deferred_orders 按会话计数；点进实盘工作台查看具体委托。', to: '/live', linkText: '处理委托' },
      { label: '待审批单', detail: 'alerts.pending_approvals 非 0 时到实盘工作台「待审批」页签处理：可查看标的/方向/数量/金额/策略与组合/剩余有效期，支持通过或填写原因拒绝；过期单会标记并禁用操作。超时过期只在会话运行中的引擎 tick 内执行。', to: '/live?tab=approvals', linkText: '前往审批' },
      { label: '执行为停滞', detail: '检索 gate=channel_offline，关键字填 execution_stalled（message 含「判据=execution_stalled」，ths 积压/回执未消费会触发）。', to: '/events', linkText: '检索执行事件' },
    ],
  },
  {
    key: 'data_stale',
    title: '数据缺失 / 补齐失败',
    symptom: '数据体检出现 stale/empty，策略回测或实盘选股少了股票。',
    checks: [
      { label: '按周期排查', detail: '健康总览 data.periods 逐周期给出 stale/empty/total，定位是分钟线还是日线缺口；只有 stale/empty 才算缺失，查询异常/超时/未抽查单列且不计缺失。', to: '/health', linkText: '查看数据体检' },
      { label: '行情通道', detail: '数据体检 unavailable 时先修通道（行情源不可用无法补齐）。', to: '/health', linkText: '查看通道' },
      { label: '股票池 / 数据体检', detail: '总览的体检是抽样校验（受抽样上限与时间预算限制），显示「未校验（抽样）X/Y」只代表没验完，不是缺数据；盘后可在实盘工作台重跑体检。平台无法程序化触发通达信下载，确需补下载的标的只能在通达信客户端人工补下载（属观察项，不在故障向导里放按钮）。', to: '/live', linkText: '进入实盘工作台' },
    ],
  },
  {
    key: 'corporate_action',
    title: '公司行为未补数 / 除权未登记',
    symptom: '回测提示 corporate_actions_missing，或持仓分红/送转/配股未被账务识别。',
    checks: [
      { label: '同步新鲜度', detail: '健康总览「公司行为同步」与公司行为页「覆盖边界」同口径：上次成功日早于最近收盘交易日即「待重同步」；从未同步/待刷新为 0 且诊断为空，才说明补齐了。', to: '/corporate-action', linkText: '查看覆盖边界' },
      { label: '定时补数', detail: '交易日 16:30 后自动只补缺失/过期票；交易时段 09:15–15:05 走 TQ 闸 P2 暂停写库，失败按冷却时间重试（当天手工成功过、随后手工单票失败时由定时器只补失败票）。补数后自动派发漏记检测，无回测/实盘会话的交易日也覆盖。健康总览显示最近成功日、失败数与计划时间。', to: '/corporate-action', linkText: '查看调度状态' },
      { label: '手工补数', detail: '在覆盖状态区选「全部池/指定池」后点「同步公司行为」，只补缺失、幂等 upsert；单票失败记 failed，下轮自动重试。', to: '/corporate-action', linkText: '立即补数' },
      { label: '除权诊断', detail: '「除权事件诊断」按相邻交易日价格跳变推测未登记事件；确认后到台账新增/批量导入。诊断只提示，不改账。', to: '/corporate-action', linkText: '查看诊断' },
      { label: '上游没有的事件', detail: '停复牌/退市/增发不在 TQ get_divid_factors 返回内，只能在台账手工登记；这类缺口不是同步失败。', to: '/corporate-action', linkText: '手工登记' },
    ],
  },
  {
    key: 'pool_refresh',
    title: '指数池陈旧 / 快照池未刷新',
    symptom: '实盘仍买入已剔除个股，或权重快照池成分长期不变、新增池未出现在备选池。',
    checks: [
      { label: 'TQ 指数池', detail: '26 个有 TQ 免费指数块的池共用一轮全市场扫描（约 2–4 分钟，独占 TQ）；股池管理页「同步全部指数池」后成分与调样告警才更新，查看不会触发扫描。', to: '/stock-pools', linkText: '查看指数池' },
      { label: '权重快照池', detail: '红利低波100 / 中证国企红利 / 基本面50 无 TQ 指数块，由本地 parquet 最新月末截面按 digest 刷新；交易日 16:30 自动执行，也可在管理页点「刷新快照池」。', to: '/stock-pools', linkText: '刷新快照池' },
      { label: '实盘剔除拦截', detail: '成分 digest 变化会在运行中会话下一轮热更新内存池：已持仓被剔除后不再开仓/加仓，卖出/止损/止盈照常。不要与 out_of_pool_position 混读——后者指柜台有仓但不在任何组合池的池外仓。', to: '/live', linkText: '查看持仓与告警' },
    ],
  },
  {
    key: 'backup',
    title: '备份失败 / 磁盘不足',
    symptom: '今日自动备份未完成，或备份记录显示 failed / skipped。',
    checks: [
      { label: '备份状态', detail: '系统配置「数据备份」查看上次自动/手动备份与失败原因。', to: '/system', linkText: '查看备份面板' },
      { label: '磁盘空间', detail: '健康总览 disk 区给出剩余空间与保护阈值；低于阈值备份会跳过而不是写坏库。', to: '/health', linkText: '查看磁盘' },
      { label: '手动补备', detail: '清理磁盘后在备份面板点「立即备份」，并校验备份完整性。', to: '/system', linkText: '立即备份' },
    ],
  },
  {
    key: 'upgrade',
    title: '升级前检查 / 回滚',
    symptom: '升级后启动异常，或数据库版本落后于代码 head。',
    checks: [
      { label: '版本差异', detail: '系统配置「升级与回滚」查看当前 revision、代码 head 与待执行迁移。', to: '/system', linkText: '查看升级检查' },
      { label: '升级前备份', detail: '开启 upgrade.enabled 后可用「执行升级前备份」；未开启时用数据备份面板手动备份。', to: '/system', linkText: '执行备份' },
      { label: '回滚提示', detail: '按页面「回滚与恢复」执行 alembic downgrade 或替换备份文件；本平台不会自动迁移。', to: '/system', linkText: '查看回滚步骤' },
    ],
  },
  {
    key: 'events',
    title: '告警堆积 / 事件未确认',
    symptom: '未处理决策事件持续增长，盘后无人清零。',
    checks: [
      { label: '未处理事件', detail: '健康总览 alerts.open_decisions 与事件检索「未处理」同一口径：ack_status=open 且未归档，两处数字应永远一致。', to: '/events', linkText: '检索未处理事件' },
      { label: '批量确认', detail: '在实盘工作台决策面板按门类/层级/时间/关键字筛选后先预览「将确认 N 条」再二次确认；不支持全选，原因必填并逐条留痕。', to: '/live', linkText: '批量确认事件' },
      { label: '高危门类', detail: 'cash_diff / equity_deviation / engine_owner_mismatch / sell_scope / split_children_lost / out_of_pool_position 不参与批量与自动归档，必须逐条核对后确认。', to: '/live', linkText: '逐条处理' },
      { label: '过期归档', detail: '普通事件超过 7 天未处理自动归档（config: live.decision_archive_days 可调），移出未处理计数但仍可按「已归档」查询回看，不是删除。', to: '/events', linkText: '查看已归档' },
    ],
  },
]

async function load() {
  loading.value = true
  errorMsg.value = ''
  try {
    overview.value = await getHealthOverview()
  } catch (e) {
    errorMsg.value = '读取健康总览失败: ' + (e instanceof Error ? e.message : String(e))
  } finally {
    loading.value = false
  }
}

// ---- 引擎注册表（进程 vs DB）：排查「DB 已 stopped 但进程仍在写」 ----
const registry = ref<LiveEngineRegistry | null>(null)
const registryLoading = ref(false)
const registryError = ref('')

const registryMismatches = computed(() => {
  const r = registry.value
  if (!r) return [] as string[]
  const out: string[] = []
  for (const e of r.engines || []) {
    if (e.mismatch) {
      out.push(`会话 #${e.session_id}：本进程引擎仍在跑，DB 状态为 ${e.db_status}`)
    }
  }
  for (const e of r.db_active_without_engine || []) {
    out.push(`会话 #${e.session_id}：DB 认为在跑（${e.db_status}），但本进程没有该引擎`)
  }
  return out
})

async function loadRegistry() {
  registryLoading.value = true
  registryError.value = ''
  try {
    registry.value = await getLiveEngineRegistry()
  } catch (e) {
    const raw = e instanceof Error ? e.message : String(e)
    // 后端重启/短暂不可达时 axios 只给 "Network Error"；清掉上一轮 pid，
    // 避免旧进程号与红色报错同时显示让人误以为当前进程异常。
    registry.value = null
    registryError.value = raw === 'Network Error'
      ? '读取引擎注册表失败：Network Error（后端可能正在重启或短暂不可达，下一轮自动重试；可点击「刷新」立即重读）'
      : '读取引擎注册表失败：' + raw
  } finally {
    registryLoading.value = false
  }
}

onMounted(() => {
  load()
  void loadGate()
  void loadRegistry()
  timer = setInterval(() => {
    load()
    void loadGate()
    void loadRegistry()
  }, 30000)
})

onUnmounted(() => {
  if (timer) clearInterval(timer)
})
</script>

<template>
  <PageHeader title="故障处置向导" />

  <div class="card" style="padding:14px;margin-bottom:12px">
    <div class="ts-head">
      <div>
        <b>当前总体状态：</b>
        <span
          class="badge"
          :class="overview?.level === 'error' ? 'badge-red'
            : overview?.level === 'warn' ? 'badge-orange' : 'badge-green'"
        >
          {{ loading ? '读取中…' : overview?.level === 'error' ? '存在故障'
            : overview?.level === 'warn' ? '有告警' : '正常' }}
        </span>
        <span v-if="overview?.generated_at" class="ts-time">
          更新于 {{ overview.generated_at.replace('T', ' ').slice(0, 19) }}
        </span>
      </div>
      <button class="btn btn-sm" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新状态' }}
      </button>
    </div>
    <div v-if="errorMsg" style="color:var(--red);font-size:13px;margin-top:8px">{{ errorMsg }}</div>
    <template v-else-if="overview">
      <p class="ts-src">
        本页与健康总览、关键事件同源（同一份健康总览快照），不各自计算；
        「故障」仅列本平台内可执行修复的项，执行后该条会自动消失。
      </p>
      <div v-if="fixableProblems.length" class="ts-section">
        <div class="ts-section-title">可修复故障（{{ fixableProblems.length }}）</div>
        <ul class="ts-problems">
          <li v-for="(p, i) in fixableProblems" :key="'fix' + i" :class="p.level">
            <span class="badge" :class="p.level === 'error' ? 'badge-red' : 'badge-orange'">
              {{ p.level === 'error' ? '故障' : '告警' }}
            </span>
            <span>
              {{ p.text }}
              <i v-if="p.impact" class="ts-impact">影响：{{ p.impact }}</i>
              <RouterLink v-if="p.fix" :to="p.fix.to" class="ts-link">
                {{ p.fix.label }} →
              </RouterLink>
            </span>
          </li>
        </ul>
      </div>
      <div v-if="observeProblems.length" class="ts-section">
        <div class="ts-section-title">
          观察项（{{ observeProblems.length }}，需外部处理或无需操作，不列入故障）
        </div>
        <ul class="ts-problems">
          <li v-for="(p, i) in observeProblems" :key="'obs' + i" class="warn">
            <span class="badge badge-gray">观察</span>
            <span>
              {{ p.text }}
              <i v-if="p.impact" class="ts-impact">影响：{{ p.impact }}</i>
              <i v-if="p.observe" class="ts-impact">外部处理：{{ p.observe }}</i>
            </span>
          </li>
        </ul>
      </div>
      <p v-if="!overview.problems.length" class="ts-ok">
        当前没有检测到异常，按下方手册进行预防性巡检。
      </p>
    </template>
  </div>

  <!-- 高危与通道运维：TQ 闸覆盖（临时放开 P2）/ 紧急全平 -->
  <div class="card" style="padding:14px;margin-bottom:12px" data-test="ops-card">
    <div class="ts-head">
      <b>高危与通道运维</b>
      <button class="btn btn-sm" :disabled="gateLoading" @click="loadGate">
        {{ gateLoading ? '刷新中…' : '刷新 TQ 闸状态' }}
      </button>
    </div>
    <p class="ts-src">
      TQ 通道单实例：实盘（P0）优先，回测类后台任务（P2）在交易时段被拦。
      临时覆盖会让 P2 抢占通道，仅在确需盘后补算时使用；所有变更写审计事件。
    </p>

    <div class="ts-section">
      <div class="ts-section-title">TQ 通道闸覆盖</div>
      <template v-if="gate">
        <div class="gate-line">
          <span class="badge" :class="gate.enabled ? 'badge-green' : 'badge-gray'">
            {{ gate.enabled ? '闸门启用' : '闸门关闭' }}
          </span>
          <span>时段：{{ gate.policy.window }}</span>
          <span>P1：{{ gate.policy.p1_allowed ? '可执行' : '被拦' }}</span>
          <span>P2：{{ gate.policy.p2_allowed ? '可执行' : '被拦' }}</span>
          <span v-if="gate.channel_held">通道占用中</span>
        </div>
        <p v-if="gate.override && gate.override.active" class="ts-impact" data-test="gate-override-active">
          覆盖生效至 {{ gate.override.expires_at }}（{{ gate.override.minutes }} 分钟 ·
          操作者：{{ gate.override.operator || '—' }} · 原因：{{ gate.override.reason }}）
        </p>
        <p v-else class="ts-impact">当前无覆盖。</p>
        <div class="gate-actions">
          <button class="btn btn-sm" data-test="gate-override-open" @click="openGateModal">临时覆盖…</button>
          <button
            v-if="gate.override && gate.override.active"
            class="btn btn-sm" data-test="gate-clear" :disabled="gateClearing"
            @click="clearGate"
          >{{ gateClearing ? '解除中…' : '立即解除覆盖' }}</button>
        </div>
      </template>
      <p v-else-if="gateError" class="ts-impact" style="color:var(--red)" data-test="gate-error">{{ gateError }}</p>
      <p v-else class="ts-impact">读取中…</p>
    </div>

    <div class="ts-section">
      <div class="ts-section-title" style="color:var(--red)">紧急全平</div>
      <p class="ts-src">
        对<b>全部运行中会话</b>的持仓按整仓提交卖单（不受 sell_scope / 代卖授权限制）。
        「按规则提交」仍走既有 T+1 / 在途 / 时点闸门；「一键清仓」改按<b>柜台真实可卖量</b>定量，
        跳过平台虚拟 T+1 与在途门，能卖的全部报出且不产生当日买入废单（真实可卖性由柜台兜底），
        并可勾选<b>在线交易引擎</b>定向推送。非交易时段按既有顺延规则处理；盘前 09:15 前
        可勾选「集合竞价清仓」以保护价报入当日集合竞价。需输入 LIQUIDATE 确认，动作写审计事件。
      </p>
      <button
        class="btn btn-sm" style="color:var(--red);border-color:var(--red)"
        data-test="liquidate-open" @click="openLiquidateModal"
      >紧急全平…</button>
    </div>

    <p v-if="opsFeedback" style="margin:10px 0 0;font-size:12px"
       :style="{ color: opsFeedback.ok ? 'var(--ink-soft)' : 'var(--red)' }"
       data-test="ops-feedback">{{ opsFeedback.text }}</p>
  </div>

  <!-- TQ 闸覆盖：二次确认（展示时长与后果） -->
  <div v-if="gateModal" class="modal-overlay" data-test="gate-modal" @click.self="gateModal = false">
    <div class="modal-content">
      <h3>临时覆盖 TQ 通道闸</h3>
      <div class="modal-body">
        <p class="ts-src">
          覆盖期间回测类后台任务（P2）可抢占通达信通道，可能与实盘（P0）争用。
          到期自动恢复；变更写审计事件。
        </p>
        <div class="form-group">
          <label>覆盖时长（分钟，1–{{ gateMaxMinutes }}）</label>
          <input v-model="gateMinutes" type="number" min="1" :max="gateMaxMinutes" data-test="gate-minutes" />
        </div>
        <div class="form-group">
          <label>原因（必填，写审计）</label>
          <input v-model="gateReason" type="text" placeholder="如：盘后补算需放开 P2" data-test="gate-reason" />
        </div>
        <p v-if="gateModalError" class="form-error" data-test="gate-modal-error">{{ gateModalError }}</p>
      </div>
      <div class="modal-actions">
        <button class="btn btn-primary" :disabled="gateBusy" data-test="gate-confirm" @click="submitGateOverride">
          {{ gateBusy ? '提交中…' : '确认覆盖' }}
        </button>
        <button class="btn" :disabled="gateBusy" @click="gateModal = false">取消</button>
      </div>
    </div>
  </div>

  <!-- 紧急全平：必须键入 LIQUIDATE -->
  <div v-if="liquidateModal" class="modal-overlay" data-test="liquidate-modal" @click.self="liquidateModal = false">
    <div class="modal-content">
      <h3 style="color:var(--red)">紧急全平</h3>
      <div class="modal-body">
        <p class="ts-src" style="color:var(--red)">
          按交易规则对<b>全部运行中会话</b>的持仓提交卖单；选「一键清仓」则按<b>柜台当日可卖量</b>
          仅向勾选的<b>在线交易引擎</b>推送全平指令（不受 sell_scope / 代卖授权限制）。
          非交易时段按既有顺延规则处理，盘前亦可勾选集合竞价清仓；均不保证立即成交，后端写审计事件。
        </p>
        <div class="form-group">
          <label>清仓口径</label>
          <label style="display:flex;align-items:center;gap:8px;font-weight:400;margin-bottom:6px">
            <input v-model="liquidateClearMode" type="radio" value="rules"
                   data-test="liquidate-mode-rules" />
            按交易规则提交（紧急全平：走 T+1 / 在途 / 时点闸门）
          </label>
          <label style="display:flex;align-items:center;gap:8px;font-weight:400">
            <input v-model="liquidateClearMode" type="radio" value="counter_available"
                   data-test="liquidate-mode-counter" />
            一键清仓（按柜台可卖量：跳过虚拟 T+1 / 在途门，不报废单）
          </label>
          <div class="liquidate-mode-help" data-test="liquidate-mode-help">
            <div class="liquidate-mode-current" data-test="liquidate-mode-current">
              当前选择：{{ liquidateClearMode === 'counter_available'
                ? '一键清仓（柜台可卖量口径）' : '按交易规则提交（紧急全平口径）' }}
            </div>
            <div><b>如何选：</b>常规风控紧急降险用默认「按交易规则提交」；通道异常、或需按柜台真实可卖量立刻降险时用「一键清仓」。</div>
            <div><b>按交易规则提交：</b>走日常卖出完整闸门（虚拟 T+1 / 在途单 / 二次审批 / 幂等），当日买入会被平台拦下并计入「被拦」。</div>
            <div><b>一键清仓：</b>按最近一次账户快照的柜台可卖量定量，跳过虚拟 T+1 / 在途 / 审批门，避免对当日买入或账本虚增持仓报出废单；可卖量 = 0 或无快照的票计入「跳过」。</div>
            <div><b>共同边界：</b>均保留交易日历、非交易时段顺延、发桥与成交认领，逐票写审计；<b>不保证成交</b>，以柜台回报为准，提交后请核对「受理 / 被拦 / 顺延 / 跳过」清单。</div>
          </div>
        </div>
        <div class="form-group">
          <label style="display:flex;align-items:center;gap:8px;font-weight:400">
            <input v-model="liquidateAuction" type="checkbox"
                   data-test="liquidate-auction" />
            集合竞价清仓（交易日 09:15 前提交：先挂顺延队列，09:15 以保护价报入当日集合竞价）
          </label>
          <div class="liquidate-mode-help" data-test="liquidate-auction-help">
            勾选后盘前提交不立即报单（柜台尚未开始接收集合竞价申报），而是排入 09:15
            集合竞价放行队列（保护价 = 跌停 + 2 跳）；集合竞价单一价撮合，成交价 = 开盘价。
            09:15 窗口结束后提交等同常规即时报单。
          </div>
        </div>
        <div v-if="liquidateClearMode === 'counter_available'" class="form-group"
             data-test="liquidate-engines">
          <div class="liquidate-engine-head">
            <label>勾选交易引擎（仅在线可勾选）</label>
            <div class="liquidate-engine-actions">
              <button class="btn btn-sm" :disabled="loading" @click="load">
                {{ loading ? '刷新中…' : '刷新在线状态' }}
              </button>
              <button class="btn btn-sm" :disabled="!onlineEngineIds.length"
                      data-test="liquidate-select-all" @click="selectAllOnlineEngines">
                全选在线（{{ onlineEngineIds.length }}）
              </button>
            </div>
          </div>
          <div v-if="!liquidateTargets.length" class="liquidate-mode-help" data-test="liquidate-engine-empty">
            当前没有可清仓的会话，请先启动交易会话。
          </div>
          <div v-else class="liquidate-engine-list">
            <label v-for="t in liquidateTargets" :key="t.sessionId"
                   class="liquidate-engine-item" :class="{ offline: !t.online }"
                   :data-test="'liquidate-engine-' + t.sessionId">
              <input type="checkbox" :checked="selectedEngines.includes(t.sessionId)"
                     :disabled="!t.online || liquidating"
                     :data-test="'liquidate-engine-check-' + t.sessionId"
                     @change="toggleEngine(t.sessionId)" />
              <span class="liquidate-engine-name">#{{ t.sessionId }} {{ t.name }} · {{ t.engineLabel }}</span>
              <span class="badge" :class="t.online ? 'badge-green' : 'badge-gray'">
                {{ t.online ? '在线' : t.offlineReason }}
              </span>
            </label>
          </div>
          <div class="liquidate-mode-help" data-test="liquidate-engine-help">
            在线判据与健康总览同源：会话运行中 + 主通道明确在线（且桥心跳未报离线）。
            一键清仓按各引擎柜台快照的当日可卖量定量，跳过平台虚拟 T+1 / 在途门，
            把当日可卖个股全部推送报出；推送前服务端再次复核在线心跳，离线会话拒发。
          </div>
        </div>
        <div class="form-group">
          <label>确认口令</label>
          <input v-model="liquidateConfirmText" type="text" placeholder="键入 LIQUIDATE 以确认"
                 data-test="liquidate-confirm-text" />
        </div>
        <div class="form-group">
          <label>原因（可选）</label>
          <input v-model="liquidateReason" type="text" placeholder="如：通道异常 / 风控紧急降险"
                 data-test="liquidate-reason" />
        </div>
        <div class="form-group">
          <label>操作者（可选，写审计）</label>
          <input v-model="liquidateOperator" type="text" placeholder="缺省记「无鉴权，无法识别操作者」"
                 data-test="liquidate-operator" />
        </div>
        <p v-if="liquidateError" class="form-error" data-test="liquidate-error">{{ liquidateError }}</p>
      </div>
      <div class="modal-actions">
        <button v-if="liquidateClearMode === 'rules'" class="btn btn-primary"
                style="background:var(--red);border-color:var(--red)"
                :disabled="liquidating" data-test="liquidate-confirm" @click="submitLiquidate">
          {{ liquidating ? '提交中…' : '确认全平' }}
        </button>
        <button v-else class="btn btn-primary"
                style="background:var(--red);border-color:var(--red)"
                :disabled="liquidating || !selectedEngines.length"
                data-test="liquidate-execute" @click="submitLiquidate">
          {{ liquidating ? '推送中…' : `确认执行（推送 ${selectedEngines.length} 个在线引擎）` }}
        </button>
        <button class="btn" :disabled="liquidating" @click="liquidateModal = false">取消</button>
      </div>
    </div>
  </div>

  <!-- 引擎注册表：进程内引擎 vs DB 会话状态（错配会导致「stop 静默成功却不停机」） -->
  <div class="card" style="padding:14px;margin-bottom:12px" data-test="engine-registry">
    <div class="ts-head">
      <div>
        <b>引擎注册表（进程 vs DB）</b>
        <span v-if="registry" class="ts-time">
          pid {{ registry.pid }} · 端口 {{ registry.port ?? '—' }} ·
          注册引擎 {{ registry.engines.length }} 个
        </span>
      </div>
      <button class="btn btn-sm" :disabled="registryLoading" @click="loadRegistry">
        {{ registryLoading ? '读取中…' : '刷新' }}
      </button>
    </div>
    <div v-if="registryError" style="color:var(--red);font-size:13px;margin-top:8px">{{ registryError }}</div>
    <template v-else-if="registry">
      <div v-if="registryMismatches.length" style="margin-top:8px">
        <div v-for="(m, i) in registryMismatches" :key="i" style="color:var(--red);font-size:12px">
          {{ m }}
        </div>
      </div>
      <p v-else class="ts-src" style="margin:8px 0 0">
        进程内引擎与 DB 会话状态一致，无错配。
      </p>
      <div class="ts-section">
        <div class="ts-section-title">本进程已注册引擎</div>
        <div v-if="!registry.engines.length" class="ts-src">本进程没有注册任何引擎（未运行会话，或引擎在其他进程）。</div>
        <div v-else class="table-wrap">
          <table>
            <thead><tr><th>会话</th><th>引擎运行</th><th>DB 状态</th><th>启动时刻</th><th>最近 tick</th><th>诊断</th></tr></thead>
            <tbody>
              <tr v-for="e in registry.engines" :key="e.session_id">
                <td>#{{ e.session_id }}</td>
                <td>{{ e.running ? '运行中' : '已停止' }}</td>
                <td>{{ e.db_status ? sessionStatusLabel(e.db_status) : '—' }}</td>
                <td>{{ e.started_at || '—' }}</td>
                <td>{{ e.last_tick_at || '—' }}</td>
                <td>
                  <span class="badge" :class="e.mismatch ? 'badge-red' : 'badge-green'">
                    {{ e.mismatch ? '进程在跑 / DB 已停' : '一致' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div v-if="registry.db_active_without_engine.length" class="ts-section">
        <div class="ts-section-title" style="color:var(--red)">DB 认为在跑但本进程无引擎</div>
        <ul class="ts-problems">
          <li v-for="e in registry.db_active_without_engine" :key="e.session_id" class="error">
            会话 #{{ e.session_id }}：DB 状态 {{ sessionStatusLabel(e.db_status) }}，停机会静默成功但不会真的停止
            —— 实例可能在其他进程运行，请先确认是否多开。
          </li>
        </ul>
      </div>
    </template>
  </div>

  <div class="ts-grid">
    <details v-for="item in PLAYBOOK" :key="item.key" class="card ts-item">
      <summary>
        <span class="ts-title">{{ item.title }}</span>
        <span class="ts-symptom">{{ item.symptom }}</span>
      </summary>
      <ol class="ts-checks">
        <li v-for="(c, i) in item.checks" :key="i">
          <div class="ts-check-label">{{ c.label }}</div>
          <div class="ts-check-detail">{{ c.detail }}</div>
          <RouterLink v-if="c.to" :to="c.to" class="ts-link">{{ c.linkText || '前往处理' }} →</RouterLink>
        </li>
      </ol>
    </details>
  </div>
</template>

<style scoped>
.ts-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.ts-time { margin-left: 10px; font-size: 12px; color: var(--ink-soft); }
.ts-problems { margin: 10px 0 0; padding: 0; list-style: none; display: grid; gap: 6px; }
.ts-problems li { font-size: 13px; line-height: 1.6; }
.ts-problems li.error { color: var(--red); }
.ts-problems li.warn { color: var(--ink); }
.ts-ok { margin: 8px 0 0; font-size: 13px; color: var(--ink-soft); }
.ts-src { margin: 8px 0 0; font-size: 12px; color: var(--ink-soft); line-height: 1.6; }
.ts-section { margin-top: 12px; }
.ts-section-title { font-size: 13px; font-weight: 600; margin-bottom: 6px; }
.ts-impact { display: block; margin-top: 2px; font-size: 12px; color: var(--ink-soft); font-style: normal; }
.ts-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; }
.ts-item { padding: 12px 14px; }
.ts-item summary { cursor: pointer; list-style: none; }
.ts-item summary::-webkit-details-marker { display: none; }
.ts-title { display: block; font-size: 14px; font-weight: 600; }
.ts-title::before { content: '▸ '; color: var(--accent); }
.ts-item[open] .ts-title::before { content: '▾ '; }
.ts-symptom { display: block; margin-top: 4px; font-size: 12px; color: var(--ink-soft); line-height: 1.6; }
.ts-checks { margin: 10px 0 0; padding-left: 18px; display: grid; gap: 10px; }
.ts-checks li { font-size: 13px; line-height: 1.6; }
.ts-check-label { font-weight: 600; }
.ts-check-detail { color: var(--ink-soft); }
.ts-link { font-size: 12px; color: var(--link); text-decoration: none; }
.ts-link:hover { color: var(--link-hover); text-decoration: underline; }
.gate-line { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; font-size: 12px; color: var(--ink-soft); }
.gate-actions { display: flex; gap: 8px; margin-top: 8px; }
.liquidate-mode-help {
  margin-top: 8px; padding: 8px 10px; border-left: 2px solid var(--accent);
  background: var(--bg-soft);
  border-radius: 4px; display: grid; gap: 4px;
  font-size: 12px; line-height: 1.6; color: var(--ink-soft);
}
.liquidate-mode-help b { color: var(--ink); }
.liquidate-mode-current { color: var(--ink); font-weight: 600; }
.liquidate-engine-head {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
}
.liquidate-engine-actions { display: flex; gap: 8px; align-items: center; }
.liquidate-engine-list {
  margin-top: 8px; display: grid; gap: 6px;
  max-height: 180px; overflow-y: auto;
  border: 1px solid var(--border); border-radius: 4px; padding: 8px;
}
.liquidate-engine-item {
  display: flex; align-items: center; gap: 8px; font-weight: 400;
  font-size: 13px; cursor: pointer;
}
.liquidate-engine-item.offline { color: var(--ink-soft); cursor: not-allowed; }
.liquidate-engine-name { flex: 1; }
</style>
