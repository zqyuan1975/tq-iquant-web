<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import {
  getTdxPools, getTdxPoolStocks, syncStockPool, getStockPools, deleteStockPool,
  pushSelectionPoolsToTdx,
  getIndexPools, getIndexPoolStocks, syncIndexPools, refreshSnapshotPools,
  getPoolChanges, getPoolAlerts, resolvePoolAlert, runPoolDetect,
  type TdxPoolItem, type TdxPoolStockItem, type IndexPoolItem, type PoolChangeItem,
  type PoolChangeAlert,
} from '../api'
import PageHeader from '../components/PageHeader.vue'
import { gatePauseText } from '../utils/tqGatePause'

// 页面口径说明折叠条（与回测管理页提示条同形态）：默认收起不占版面，展开态落本地保存
const POOL_GUIDE_KEY = 'stockpools.guideOpen'
const guideOpen = ref(false)
try {
  guideOpen.value = localStorage.getItem(POOL_GUIDE_KEY) === '1'
} catch { /* localStorage 不可用时保持默认收起 */ }
function toggleGuide() {
  guideOpen.value = !guideOpen.value
  try {
    localStorage.setItem(POOL_GUIDE_KEY, guideOpen.value ? '1' : '0')
  } catch { /* 忽略存储异常 */ }
}

const pools = ref<TdxPoolItem[]>([])
const localIdByCode = ref<Record<string, number>>({})  // 删除用：code → 本地池 id
const loading = ref(true)
const errorMsg = ref('')
// 收盘保护窗口 / 实盘优先导致的「暂停」不是故障：用中性提示，别落到加载失败
const pausedMsg = ref('')
const showStocks = ref(false)
const stocksList = ref<TdxPoolStockItem[]>([])
const stocksPoolName = ref('')
// 成分变更历史弹窗（pool_change_v1）
const showChanges = ref(false)
const changeList = ref<PoolChangeItem[]>([])
const changesPoolName = ref('')
// 定时探测发现的待确认差异（pool_change_detect）
const alerts = ref<PoolChangeAlert[]>([])
const showAlerts = ref(false)
const detecting = ref(false)
const detectMsg = ref('')
const detectErr = ref('')
// 推送到通达信：结果面板（板块数 / 股票数 / 落盘文件 / 备份目录）
const tdxPushMsg = ref('')
const tdxPushErr = ref('')
const pushingCode = ref('')

// 市场多空状态卡与统一市场状态面板已整体迁移至「投资看板」(/investment-board)。

// 序列池 = SEL_ 开头且末段不是 8 位日期；版本池（带日期）不推送，避免板块泛滥
function isSeriesPool(code: string) {
  if (!code.startsWith('SEL_')) return false
  const tail = code.split('_').pop() || ''
  return !/^\d{8}$/.test(tail)
}

// 平台内部池（origin=internal / SEL_ 前缀）默认折叠：条件选股每跑一期就多一个
// 版本池（SEL_风格_YYYYMMDD），后端只返回每个风格的序列池一行并带最近一期日期，
// 历史期留在库里供回测按日取用。折叠只影响展示，不改动任何行操作与后端数据。
const showInternalPools = ref(false)
const tdxPools = computed(() => pools.value.filter(p => p.origin !== 'internal'))
const internalPools = computed(() => pools.value.filter(p => p.origin === 'internal'))

// 20261210 → 2026-12-10（版本池日期后缀，仅展示用）
function fmtVersionDate(day?: string | null): string {
  if (!day || day.length !== 8) return ''
  return `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6, 8)}`
}
// 内部池分组头口径：风格数 / 最近一期日期 / 不铺开的历史期数
const internalLatest = computed(() => {
  const days = internalPools.value
    .map(p => p.latest_version_date || '')
    .filter(Boolean)
    .sort()
  return days.length ? fmtVersionDate(days[days.length - 1]) : ''
})
const internalHistoryCount = computed(() => internalPools.value
  .reduce((sum, p) => sum + Math.max(0, (p.version_count || 0) - 1), 0))

// 指数成分股池（source=tq_index）：18 只宽基/主题/策略 + 8 只国证风格指数 + 3 只权重快照池，各自独立默认折叠。
// 前 26 池成分来自 TQ 免费指数块（一次扫描同时归类），查看不触发扫描；
// 同步需手动确认（独占 TQ 约 2–4 分钟）。
// 另 3 只权重快照池（本地 parquet 月末快照）：无 TQ 指数块，按 digest 增量刷新。
const indexPools = ref<IndexPoolItem[]>([])
const showIndexPools = ref(false)
const showGuozhengPools = ref(false)
const showSnapshotPools = ref(false)  // 与指数池/国证池一致，默认折叠
const syncingIndexCode = ref('')
const indexSyncMsg = ref('')
const indexSyncErr = ref('')
// 快照池刷新只读本地权重文件，不占 TQ 通道，单独管理状态
const refreshingSnapshot = ref(false)
const snapshotRefreshMsg = ref('')
const snapshotRefreshErr = ref('')
// 成分区间生效日（空缺=今天）：调样公告先于生效时填真正生效日，
// 后端按该日写快照与 stock_pool_memberships，PIT 回测/实盘才不会提前用上新成分。
const indexEffectiveDay = ref('')
// 通达信池同步中标记：与指数同步/探测/推送共用一把「前端互斥闸」，
// 避免任一 TQ 长任务进行中又发起另一个 → 后端锁超时（错译成连接失败）。
const syncingPoolCode = ref('')
// 任意同步类任务进行中（TQ 单通道，同一时刻只允许一个）
const anySyncing = computed(() => !!syncingIndexCode.value || !!syncingPoolCode.value
  || detecting.value || !!pushingCode.value)

const broadIndexPools = computed(() => indexPools.value.filter(
  p => p.category !== 'guozheng' && p.category !== 'snapshot'))
const guozhengIndexPools = computed(() => indexPools.value.filter(p => p.category === 'guozheng'))
const snapshotIndexPools = computed(() => indexPools.value.filter(
  p => p.category === 'snapshot' || p.managed_by === 'snapshot'))

// 单一 tbody、单一行模板：通达信池展开在先，宽基/国证/权重快照/平台内部池分组头。
type PoolRow =
  | { kind: 'pool'; pool: TdxPoolItem }
  | { kind: 'index-pool'; pool: IndexPoolItem }
  | { kind: 'snapshot-pool'; pool: IndexPoolItem }
  | { kind: 'header'; count: number }
  | { kind: 'index-header'; count: number }
  | { kind: 'guozheng-header'; count: number }
  | { kind: 'snapshot-header'; count: number }
const displayRows = computed<PoolRow[]>(() => {
  const rows: PoolRow[] = tdxPools.value.map((pool): PoolRow => ({ kind: 'pool', pool }))
  if (broadIndexPools.value.length) {
    rows.push({ kind: 'index-header', count: broadIndexPools.value.length })
    if (showIndexPools.value) {
      rows.push(...broadIndexPools.value.map((pool): PoolRow => ({ kind: 'index-pool', pool })))
    }
  }
  if (guozhengIndexPools.value.length) {
    rows.push({ kind: 'guozheng-header', count: guozhengIndexPools.value.length })
    if (showGuozhengPools.value) {
      rows.push(...guozhengIndexPools.value.map((pool): PoolRow => ({ kind: 'index-pool', pool })))
    }
  }
  if (snapshotIndexPools.value.length) {
    rows.push({ kind: 'snapshot-header', count: snapshotIndexPools.value.length })
    if (showSnapshotPools.value) {
      rows.push(...snapshotIndexPools.value.map((pool): PoolRow => ({ kind: 'snapshot-pool', pool })))
    }
  }
  const n = internalPools.value.length
  if (n) {
    rows.push({ kind: 'header', count: n })
    if (showInternalPools.value) {
      rows.push(...internalPools.value.map((pool): PoolRow => ({ kind: 'pool', pool })))
    }
  }
  return rows
})

// 从 axios 错误里提取后端错误消息（统一响应 {code,message} 或 Pydantic 422 detail）
function errMsg(e: any): string {
  const d = e?.response?.data
  if (d?.message) return d.message
  if (Array.isArray(d?.detail)) return d.detail.map((x: { loc?: unknown[]; msg?: string }) => `${(x.loc || []).join('.')}: ${x.msg}`).join('; ')
  if (typeof d?.detail === 'string') return d.detail
  return e?.message || '请求失败'
}

async function load() {
  errorMsg.value = ''
  pausedMsg.value = ''
  try {
    // 并行拉通达信板块 + 本地已同步池（取 id 供删除）
    const [tdxRes, localRes, indexRes, alertRes] = await Promise.all([
      getTdxPools(),
      getStockPools().catch(() => []),  // 本地列表失败不阻塞
      getIndexPools().catch(() => []),  // 指数池失败不阻塞通达信板块展示
      getPoolAlerts('pending').catch(() => []),  // 探测告警失败不阻塞
    ])
    pools.value = tdxRes
    indexPools.value = indexRes
    alerts.value = alertRes
    localIdByCode.value = {}
    for (const p of localRes) {
      localIdByCode.value[p.code] = p.id
    }
  } catch (e) {
    // 闸门暂停（保护窗口/实盘优先）→ 中性提示；真失败才走错误条
    const paused = gatePauseText(e)
    if (paused) {
      pausedMsg.value = paused
    } else {
      // getTdxPools 失败（拦截器 reject 或 HTTP 错误）→ 提示，清空列表
      errorMsg.value = '加载失败：' + errMsg(e)
    }
    pools.value = []
  } finally {
    loading.value = false
  }
}

async function viewStocks(p: TdxPoolItem) {
  try {
    stocksPoolName.value = p.name
    stocksList.value = await getTdxPoolStocks(p.code)
    showStocks.value = true
    pausedMsg.value = ''
  } catch (e) {
    const paused = gatePauseText(e)
    if (paused) {
      pausedMsg.value = paused
      return
    }
    alert(`查看成分股失败：${errMsg(e)}`)
  }
}

async function viewIndexStocks(p: IndexPoolItem) {
  try {
    stocksPoolName.value = p.name
    stocksList.value = await getIndexPoolStocks(p.id)
    showStocks.value = true
    pausedMsg.value = ''
  } catch (e) {
    alert(`查看成分股失败：${errMsg(e)}`)
  }
}

async function viewChanges(poolId: number | null | undefined, poolName: string) {
  if (!poolId) {
    alert('该池尚未同步到本地，没有变更历史')
    return
  }
  try {
    changesPoolName.value = poolName
    changeList.value = await getPoolChanges(poolId)
    showChanges.value = true
    pausedMsg.value = ''
  } catch (e) {
    alert(`查看变更历史失败：${errMsg(e)}`)
  }
}

async function runDetect(kind: 'tdx' | 'index') {
  if (anySyncing.value) {
    detectErr.value = '已有同步/探测任务在进行中（TQ 单通道），请等它完成后再试。'
    return
  }
  if (kind === 'index' && !confirm('确认探测指数池成分？将做一次全市场扫描（约 2–4 分钟，独占 TQ），发现调样自动落地。')) return
  detecting.value = true
  detectMsg.value = ''
  detectErr.value = ''
  try {
    const r = await runPoolDetect(kind)
    if (kind === 'tdx') {
      detectMsg.value = r.alerts
        ? `探测完成：${r.probed} 个池源头有变化，新增 ${r.alerts} 条待确认提示。`
        : '探测完成：未发现源头成分变化。'
    } else {
      detectMsg.value = `指数池探测完成：同步 ${r.synced ?? 0} 个池，消解 ${r.resolved ?? 0} 条提示。`
        + (r.rejected ? `另有 ${r.rejected} 个池的截面被守卫拒绝（保留旧成分，见待确认列表）。` : '')
    }
    await load()
  } catch (e) {
    const paused = gatePauseText(e)
    detectErr.value = paused || `探测失败：${errMsg(e)}`
  } finally {
    detecting.value = false
  }
}

async function dismissAlert(a: PoolChangeAlert) {
  try {
    await resolvePoolAlert(a.id)
    alerts.value = alerts.value.filter(x => x.id !== a.id)
    detectMsg.value = `已忽略「${a.pool_name}」的变更提示（成分未改动）。`
  } catch (e) {
    detectErr.value = `忽略失败：${errMsg(e)}`
  }
}

async function syncFromAlert(a: PoolChangeAlert) {
  const p = pools.value.find(x => x.code === a.pool_code)
  if (!p) {
    detectErr.value = `本地找不到池「${a.pool_name}」，请刷新后再试。`
    return
  }
  const synced = await syncPool(p)
  if (!synced) return
  // 只有同步真正成功才消解告警；取消、互斥或失败都保留待处理状态。
  try { await resolvePoolAlert(a.id) } catch { /* 消解失败不影响同步结果 */ }
  alerts.value = alerts.value.filter(x => x.id !== a.id)
}

// 截面守卫告警（source=index_guard）：走指数池同步重试，而不是通达信「同步落地」
async function resyncIndexFromAlert(a: PoolChangeAlert) {
  if (anySyncing.value) {
    detectErr.value = '已有同步/探测任务在进行中（TQ 单通道），请等它完成后再试。'
    return
  }
  syncingIndexCode.value = a.pool_code
  indexSyncErr.value = ''
  try {
    const rows = await syncIndexPools({
      codes: [a.pool_code],
      effective_day: indexEffectiveDay.value || undefined,
    })
    const hit = rows.find(r => r.index_code === a.pool_code)
    if (hit?.status === 'rejected') {
      indexSyncErr.value = `「${a.pool_name}」截面仍不可信，未写入：${hit.reason || '截面数异常'}`
    } else {
      try { await resolvePoolAlert(a.id) } catch { /* 消解失败不影响同步结果 */ }
      alerts.value = alerts.value.filter(x => x.id !== a.id)
      indexSyncMsg.value = `已重新同步「${a.pool_name}」：${hit?.stock_count ?? '—'} 只成分股`
    }
    await load()
  } catch (e) {
    indexSyncErr.value = `重新同步失败：${errMsg(e)}`
  } finally {
    syncingIndexCode.value = ''
  }
}

async function syncOneIndexPool(p: IndexPoolItem) {
  if (anySyncing.value) {
    indexSyncErr.value = '已有同步/探测任务在进行中（TQ 单通道），请等它完成后再试。'
    return
  }
  const msg = `确认同步「${p.name}」成分股？\n`
    + `生效日：${indexEffectiveDay.value || '今天'}（成员区间按该日写）\n`
    + `将独占 TQ 做一次全市场扫描（约 2–4 分钟），期间回测/实盘取数会等待；`
    + `只更新这一个池，其他 18 个池不受影响。`
  if (!confirm(msg)) return
  syncingIndexCode.value = p.index_code
  indexSyncMsg.value = ''
  indexSyncErr.value = ''
  try {
    const rows = await syncIndexPools({
      codes: [p.index_code],
      effective_day: indexEffectiveDay.value || undefined,
    })
    const hit = rows.find(r => r.index_code === p.index_code)
    if (hit?.status === 'rejected') {
      // 截面守卫拒绝：没有写库，旧成分保留；给出原因而不是「已同步 N 只」
      indexSyncErr.value = `已拒绝「${p.name}」本次截面（保留旧成分）：${hit.reason || '截面数异常'}`
      return
    }
    indexSyncMsg.value = `已同步 ${p.name}：${hit?.stock_count ?? p.stock_count} 只成分股`
      + `（生效日 ${hit?.effective_day || indexEffectiveDay.value || '今天'}）`
    await load()
  } catch (e) {
    indexSyncErr.value = `同步失败：${errMsg(e)}`
  } finally {
    syncingIndexCode.value = ''
  }
}

async function syncAllIndexPools() {
  if (anySyncing.value) {
    indexSyncErr.value = '已有同步/探测任务在进行中（TQ 单通道），请等它完成后再试。'
    return
  }
  const day = indexEffectiveDay.value || ''
  if (!confirm(`确认按生效日 ${day || '今天'} 同步全部指数池？\n`
    + `将独占 TQ 做一次全市场扫描（约 2–4 分钟），期间回测/实盘取数会等待。`)) return
  syncingIndexCode.value = '__all__'
  indexSyncMsg.value = ''
  indexSyncErr.value = ''
  try {
    const rows = await syncIndexPools({
      effective_day: day || undefined,
    })
    const rejected = rows.filter(r => r.status === 'rejected')
    if (rejected.length) {
      indexSyncErr.value = `${rejected.length} 个池的截面被守卫拒绝（保留旧成分）：`
        + rejected.map(r => `${r.name}（${r.reason || '截面数异常'}）`).join('；')
    }
    indexSyncMsg.value = `已同步 ${rows.length - rejected.length} 个指数池`
      + `（生效日 ${rows[0]?.effective_day || day || '今天'}）`
    await load()
  } catch (e) {
    indexSyncErr.value = `同步失败：${errMsg(e)}`
  } finally {
    syncingIndexCode.value = ''
  }
}

async function refreshSnapshotPoolAll() {
  if (refreshingSnapshot.value) return
  refreshingSnapshot.value = true
  snapshotRefreshMsg.value = ''
  snapshotRefreshErr.value = ''
  try {
    const rows = await refreshSnapshotPools()
    const changed = rows.filter(r => r.changed).length
    snapshotRefreshMsg.value = `已刷新 ${rows.length} 个权重快照池`
      + `（${changed} 个成分变更；快照日 ${rows[0]?.snapshot_day || '-'}）`
    await load()
  } catch (e) {
    snapshotRefreshErr.value = `刷新失败：${errMsg(e)}`
  } finally {
    refreshingSnapshot.value = false
  }
}

async function syncPool(p: TdxPoolItem): Promise<boolean> {
  if (anySyncing.value) {
    alert('已有同步/探测任务在进行中（TQ 单通道），请等它完成后再试。')
    return false
  }
  if (!confirm(`确认从通达信同步「${p.name}」的股票清单？将全量替换现有股票。`)) return false
  syncingPoolCode.value = p.code
  try {
    await syncStockPool({ code: p.code })
  } catch (e) {
    const paused = gatePauseText(e)
    if (paused) {
      pausedMsg.value = paused
      return false
    }
    alert(`同步失败：${errMsg(e)}`)
    return false
  } finally {
    syncingPoolCode.value = ''
  }
  await load()
  return true
}

async function pushTdx(p: TdxPoolItem) {
  if (anySyncing.value) {
    tdxPushErr.value = '已有同步/探测任务在进行中（TQ 单通道），请等它完成后再试。'
    return
  }
  if (!confirm(`确认把「${p.name}」（${p.stock_count} 只）写入通达信自定义板块？\n只会创建/覆盖平台自己的 SEL_ 板块，不动你的其他板块。`)) return
  pushingCode.value = p.code
  tdxPushMsg.value = ''
  tdxPushErr.value = ''
  try {
    const r = await pushSelectionPoolsToTdx({ pool_codes: [p.code] })
    const blocks = r.blocks.filter(b => b.status !== 'skipped_empty')
    const parts = blocks.map(b => `${b.name}(${b.block_code}) ${b.verified}/${b.requested} 只`)
    tdxPushMsg.value = `已写入 ${r.blocks_written} 个板块、${r.stocks_written} 只股票：${parts.join('；')}`
      + `。文件目录：${r.target_dir}；备份：${r.backup_dir}`
    if (r.blocks_partial) {
      tdxPushErr.value = `有 ${r.blocks_partial} 个板块回读数量与请求不一致，通达信可能过滤了部分代码`
    }
  } catch (e) {
    tdxPushErr.value = `推送到通达信失败：${errMsg(e)}`
  } finally {
    pushingCode.value = ''
  }
}

async function remove(p: TdxPoolItem) {
  const id = localIdByCode.value[p.code]
  if (!id) return
  if (!confirm(`确认删除股票池「${p.name}」？`)) return
  try {
    await deleteStockPool(id)
  } catch (e) {
    alert(`删除失败：${errMsg(e)}`)
    return
  }
  load()
}

onMounted(() => {
  load()
})
const POOL_SOURCE_LABEL: Record<string, string> = {
  sync: '自动同步', manual: '手工维护', tq_index: '通达信指数成分',
}
function poolSourceLabel(src?: string | null): string {
  if (!src) return '-'
  return POOL_SOURCE_LABEL[src] || src
}
</script>

<template>
  <PageHeader title="备选股池">
    <button @click="load" class="btn">刷新</button>
  </PageHeader>

  <!-- 市场多空状态卡与统一市场状态面板已迁移至「投资看板」(/investment-board) -->
  <!-- 口径说明：一行摘要 + 可展开正文，默认收起不占页面空间（参照回测管理页提示条） -->
  <div class="card pool-guide-note" :class="{ 'is-open': guideOpen }" data-test="pool-guide-note">
    <div class="pool-guide-bar">
      <span class="pool-guide-label">说明</span>
      <strong>同步方向 / 平台内部池 / PIT 与指数成分口径</strong>
      <button
        class="btn btn-sm pool-guide-toggle" data-test="pool-guide-toggle"
        :aria-expanded="guideOpen ? 'true' : 'false'"
        title="展开/收起备选股池口径说明（状态本地保存，刷新后保持）"
        @click="toggleGuide"
      >{{ guideOpen ? '收起说明' : '展开说明' }}</button>
    </div>
    <div v-show="guideOpen" class="pool-guide-body" data-test="pool-guide-body">
      <p>「同步」只把通达信用户板块<b>导入</b>到本平台，不会反向写入通达信；
        「已同步 / 未同步 / 通达信已删除」为本地与通达信板块的实时比对结果。
        SEL_ 前缀为条件选股生成的<b>平台内部池</b>，不参与通达信同步，默认<b>折叠</b>（点表格中的「展开平台内部池」查看）；
        每个选股风格<b>只列最近一期</b>（带「最新一期」日期），历史期数不铺开——回测时按日期自动取用对应的历史成分（PIT），
        保证历史信号用的是当时的股池而不是今天的成分；
        需要看盘/手工下单时点该行「推送到通达信」，只写平台自己的 SEL_ 板块（写入前自动备份，
        不动你原有的自选与板块）。</p>
      <p><b>指数成分股池</b>、<b>国证系列组合</b>与<b>权重快照指数池</b>均默认折叠，各自独立展开：
        18 只宽基/主题/策略 + 8 只国证风格指数（399370~399377）的成分来自通达信免费指数块，
        其中上证180/380、中证A100、深证成指、创业板指、国证2000、红利低波已于 2026-12-14 接入，
        一次全市场扫描同时归类 26 池（首次同步约 2–4 分钟），查看只读已落库清单，不触发扫描；
        <b>权重快照指数池</b>（3 只：红利低波100、中证国企红利、基本面50）因通达信无对应指数块，
        由本地权重月末快照回填并支持 digest 增量刷新，历史成分支持 PIT 回测，不参与 TQ 扫描。</p>
    </div>
  </div>

  <div v-if="errorMsg" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">
    {{ errorMsg }}
  </div>

  <div v-if="tdxPushMsg" class="card" style="padding:12px;color:var(--green);margin-bottom:12px">{{ tdxPushMsg }}</div>
  <div v-if="tdxPushErr" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">{{ tdxPushErr }}</div>
  <div v-if="indexSyncMsg" class="card" style="padding:12px;color:var(--green);margin-bottom:12px">{{ indexSyncMsg }}</div>
  <div v-if="indexSyncErr" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">{{ indexSyncErr }}</div>
  <div v-if="snapshotRefreshMsg" class="card" style="padding:12px;color:var(--green);margin-bottom:12px">{{ snapshotRefreshMsg }}</div>
  <div v-if="snapshotRefreshErr" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">{{ snapshotRefreshErr }}</div>

  <!-- TQ 单通道互斥：任一同步/探测进行中，所有同步入口禁用并给出说明 -->
  <div v-if="anySyncing" class="tq-gate-notice" style="margin-bottom:12px">
    同步/探测任务进行中（TQ 单通道，约 2–4 分钟）：其余同步按钮已暂停，请等当前任务完成后再操作，避免通道占用失败。
  </div>

  <!-- 定时探测发现的待确认成分差异（pool_change_detect）：只提示不落地 -->
  <div class="card" style="padding:12px;margin-bottom:12px;border-left:3px solid var(--amber,#d98600)">
    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
      <b>成分变更提示</b>
      <span v-if="alerts.length" class="badge badge-orange">{{ alerts.length }} 条待确认</span>
      <span v-else class="hint" style="margin:0">源头（通达信手工调整/指数调样）成分与平台不一致时会在此提示；需点「探测」后才会发现。</span>
      <button @click="runDetect('tdx')" class="btn btn-sm" :disabled="anySyncing" style="margin-left:auto">探测通达信池</button>
      <button @click="runDetect('index')" class="btn btn-sm" :disabled="anySyncing" title="全市场扫描约 2–4 分钟，发现调样自动落地">探测指数池</button>
      <button v-if="alerts.length" @click="showAlerts = !showAlerts" class="btn btn-sm">{{ showAlerts ? '收起' : '展开' }}</button>
    </div>
    <div v-if="detectMsg" class="hint" style="color:var(--green);margin:8px 0 0">{{ detectMsg }}</div>
    <div v-if="detectErr" class="hint" style="color:var(--red);margin:8px 0 0">{{ detectErr }}</div>
    <div v-if="showAlerts && alerts.length" style="margin-top:10px">
      <div v-for="a in alerts" :key="a.id" style="padding:8px 0;border-top:1px solid var(--line)">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <b>{{ a.pool_name }}</b>
          <code class="hint" style="margin:0">{{ a.pool_code }}</code>
          <!-- 截面守卫（source=index_guard）：源端截面疑似被截断，已拒绝写入 -->
          <span v-if="a.source === 'index_guard'" style="color:var(--amber,#d98600)">
            {{ a.note || '本次抓取截面数异常，已拒绝写入并保留旧成分' }}
          </span>
          <template v-else>
            <span v-if="a.added.length" style="color:var(--red)">新增 {{ a.added.length }}：{{ a.added.join('、') }}</span>
            <span v-if="a.removed.length" style="color:var(--green)">剔除 {{ a.removed.length }}：{{ a.removed.join('、') }}</span>
          </template>
          <span class="hint" style="margin:0">{{ new Date(a.detected_at).toLocaleString() }}</span>
          <button v-if="a.source === 'index_guard'" @click="resyncIndexFromAlert(a)" class="btn btn-sm btn-primary"
                  :disabled="anySyncing" style="margin-left:auto" title="按当前生效日重新同步该指数池；仍异常会被再次拒绝">重新同步该池</button>
          <button v-else @click="syncFromAlert(a)" class="btn btn-sm btn-primary" :disabled="anySyncing" style="margin-left:auto" title="从通达信同步该池，落地新成分并消解提示">同步落地</button>
          <button @click="dismissAlert(a)" class="btn btn-sm">忽略</button>
        </div>
      </div>
    </div>
  </div>

  <!-- 闸门暂停：中性提示（不是失败），带上恢复时点 -->
  <div v-if="pausedMsg" class="tq-gate-notice">{{ pausedMsg }}</div>

  <div v-if="loading" class="card" style="padding:12px"><p>加载中…</p></div>
  <div v-else class="card table-wrap">
    <table>
      <thead><tr><th>名称</th><th>代码</th><th>状态</th><th>股票数</th><th>操作</th></tr></thead>
      <tbody>
        <template v-for="row in displayRows" :key="row.kind === 'header' ? '__internal_header__' : row.kind === 'index-header' ? '__index_header__' : row.kind === 'guozheng-header' ? '__guozheng_header__' : row.kind === 'snapshot-header' ? '__snapshot_header__' : row.kind === 'index-pool' ? 'IDX_' + row.pool.code : row.kind === 'snapshot-pool' ? 'SNAP_' + row.pool.code : row.pool.code">
          <!-- 宽基/主题指数池分组头：默认折叠，放在通达信池之后 -->
          <tr v-if="row.kind === 'index-header'" class="pool-group-header" data-test="index-pool-toggle">
            <td colspan="5">
              <button type="button" class="pool-fold-toggle" :aria-expanded="showIndexPools"
                      @click="showIndexPools = !showIndexPools">
                <span class="pool-fold-arrow">{{ showIndexPools ? '▾' : '▸' }}</span>
                {{ showIndexPools ? '收起' : '展开' }}指数成分股池（{{ row.count }} 个）
              </button>
              <div class="pool-tool-row">
                <span class="pool-tool-label">生效日</span>
                <input v-model="indexEffectiveDay" type="date" class="field-select pool-date-input"
                       :disabled="anySyncing"
                       title="调样公告后提前同步时填真正生效日（默认今天）：快照与成员区间都按该日写，PIT 回测/实盘不会提前用上新成分" />
                <button class="btn btn-sm" :disabled="anySyncing" data-test="index-sync-all"
                        title="按上方生效日一次性同步全部 TQ 指数池（26 个，约 2–4 分钟，独占 TQ）；3 个权重快照池不参与"
                        @click="syncAllIndexPools">
                  {{ syncingIndexCode === '__all__' ? '同步中（约2–4分钟）…' : '↻ 同步全部指数池' }}
                </button>
              </div>
            </td>
          </tr>
          <!-- 国证风格指数池分组头：默认折叠，独立一行，与宽基池并列 -->
          <tr v-else-if="row.kind === 'guozheng-header'" class="pool-group-header" data-test="guozheng-pool-toggle">
            <td colspan="5">
              <button type="button" class="pool-fold-toggle" :aria-expanded="showGuozhengPools"
                      @click="showGuozhengPools = !showGuozhengPools">
                <span class="pool-fold-arrow">{{ showGuozhengPools ? '▾' : '▸' }}</span>
                {{ showGuozhengPools ? '收起' : '展开' }}国证系列组合（{{ row.count }} 个）
              </button>
            </td>
          </tr>
          <!-- 权重快照指数池分组头：本地 parquet 月末快照，digest 增量刷新、不进 TQ 扫描 -->
          <tr v-else-if="row.kind === 'snapshot-header'" class="pool-group-header" data-test="snapshot-pool-toggle">
            <td colspan="5">
              <button type="button" class="pool-fold-toggle" :aria-expanded="showSnapshotPools"
                      @click="showSnapshotPools = !showSnapshotPools">
                <span class="pool-fold-arrow">{{ showSnapshotPools ? '▾' : '▸' }}</span>
                {{ showSnapshotPools ? '收起' : '展开' }}权重快照指数池（{{ row.count }} 个）
              </button>
              <div class="pool-tool-row pool-snapshot-note">
                <span class="pool-tool-label">来源</span>
                <span class="pool-note-text">本地权重月末快照，按 digest 增量刷新；无 TQ 指数块，不参与 TQ 同步</span>
                <button class="btn btn-sm" :disabled="refreshingSnapshot" data-test="snapshot-refresh"
                        title="只读本地权重文件，按最新月末截面刷新成分；不占 TQ 通道"
                        @click="refreshSnapshotPoolAll">
                  {{ refreshingSnapshot ? '刷新中…' : '↻ 刷新快照池' }}
                </button>
              </div>
            </td>
          </tr>
          <!-- 平台内部池分组头：默认折叠；每个风格只列最近一期，历史期不在列表铺开 -->
          <tr v-else-if="row.kind === 'header'" class="pool-group-header" data-test="internal-pool-toggle">
            <td colspan="5">
              <button type="button" class="pool-fold-toggle" :aria-expanded="showInternalPools"
                      @click="showInternalPools = !showInternalPools">
                <span class="pool-fold-arrow">{{ showInternalPools ? '▾' : '▸' }}</span>
                {{ showInternalPools ? '收起' : '展开' }}平台内部池（{{ row.count }} 个风格<span
                  v-if="internalLatest"> · 最新一期 {{ internalLatest }}</span><span
                  v-if="internalHistoryCount">；历史 {{ internalHistoryCount }} 期仅供回测按日取用</span>）
              </button>
            </td>
          </tr>
          <!-- 指数池行：成分只读落库清单；同步需确认（独占 TQ 全市场扫描） -->
          <tr v-else-if="row.kind === 'index-pool'" :key="'IDX_' + row.pool.code">
            <td>{{ row.pool.name }}</td>
            <td style="color:var(--ink-soft)">{{ row.pool.code }}<span style="margin-left:4px;font-size:11px">{{ row.pool.block_name }}</span></td>
            <td>
              <span v-if="row.pool.stock_count" class="badge badge-green">已同步</span>
              <span v-else class="badge badge-gray">未同步</span>
              <span v-if="row.pool.member_version" class="badge badge-gray" style="margin-left:4px" :title="'成分版本 v' + row.pool.member_version">v{{ row.pool.member_version }}</span>
            </td>
            <td>{{ row.pool.stock_count ? row.pool.stock_count + ' 只' : '-' }}</td>
            <td>
              <button @click="viewIndexStocks(row.pool)" class="btn btn-sm" :disabled="!row.pool.stock_count">查看</button>
              <button @click="viewChanges(row.pool.id, row.pool.name)" class="btn btn-sm" style="margin-left:6px" title="查看成分变更历史（新增/剔除）">变更</button>
              <button @click="syncOneIndexPool(row.pool)" class="btn btn-sm btn-primary" style="margin-left:6px"
                      :disabled="anySyncing"
                      title="TQ 全市场扫描归类指数成分，约 2–4 分钟，期间独占 TQ">
                {{ syncingIndexCode === row.pool.index_code ? '同步中（约2–4分钟）…' : '同步' }}
              </button>
            </td>
          </tr>
          <!-- 权重快照池行：历史成分已回填，只读查看/变更，无 TQ 同步按钮 -->
          <tr v-else-if="row.kind === 'snapshot-pool'">
            <td>{{ row.pool.name }}</td>
            <td style="color:var(--ink-soft)">{{ row.pool.code }}<span style="margin-left:4px;font-size:11px">权重快照</span></td>
            <td>
              <span class="badge badge-blue">快照池</span>
              <span v-if="row.pool.member_version" class="badge badge-gray" style="margin-left:4px" :title="'成分版本 v' + row.pool.member_version">v{{ row.pool.member_version }}</span>
            </td>
            <td>{{ row.pool.stock_count ? row.pool.stock_count + ' 只' : '-' }}</td>
            <td>
              <button @click="viewIndexStocks(row.pool)" class="btn btn-sm" :disabled="!row.pool.stock_count">查看</button>
              <button @click="viewChanges(row.pool.id, row.pool.name)" class="btn btn-sm" style="margin-left:6px" title="查看成分变更历史（新增/剔除）">变更</button>
            </td>
          </tr>
          <tr v-else :key="row.pool.code">
            <td>{{ row.pool.name }}</td>
            <td style="color:var(--ink-soft)">{{ row.pool.code }}</td>
            <td>
              <template v-if="row.pool.origin === 'internal'">
                <span class="badge badge-blue" title="条件选股生成的平台内部池，可点「推送到通达信」写入自定义板块">平台内部池</span>
                <span v-if="row.pool.latest_version_date" class="badge badge-gray" style="margin-left:4px"
                      :title="'该风格当前最新一期成分（历史 ' + Math.max(0, (row.pool.version_count || 0) - 1) + ' 期不在列表展示，回测按日期自动取用对应历史成分）'">
                  最新一期 {{ fmtVersionDate(row.pool.latest_version_date) }}
                </span>
              </template>
              <span v-else-if="!row.pool.exists_in_tdx" class="badge" style="background:var(--line);color:var(--ink-soft)">通达信已删除</span>
              <span v-else-if="row.pool.synced" class="badge badge-green">已同步</span>
              <span v-else class="badge badge-gray">未同步</span>
              <span v-if="row.pool.member_version" class="badge badge-gray" style="margin-left:4px" :title="'成分版本 v' + row.pool.member_version">v{{ row.pool.member_version }}</span>
            </td>
            <td>{{ row.pool.synced ? row.pool.stock_count + ' 只' : '-' }}</td>
            <td>
              <button v-if="row.pool.exists_in_tdx" @click="viewStocks(row.pool)" class="btn btn-sm">查看</button>
              <button v-if="row.pool.exists_in_tdx" @click="syncPool(row.pool)" class="btn btn-sm btn-primary" style="margin-left:6px"
                      :disabled="anySyncing"
                      :title="syncingPoolCode === row.pool.code ? '同步中…' : '从通达信导入到本平台（不反向写入）'"
                      >{{ syncingPoolCode === row.pool.code ? '同步中…' : '同步' }}</button>
              <button v-if="row.pool.pool_id" @click="viewChanges(row.pool.pool_id, row.pool.name)" class="btn btn-sm" style="margin-left:6px" title="查看成分变更历史（新增/剔除）">变更</button>
              <button v-if="row.pool.origin === 'internal' && isSeriesPool(row.pool.code)" @click="pushTdx(row.pool)" class="btn btn-sm" :disabled="anySyncing" title="写入通达信自定义板块，看盘/手工下单可直接调用">
                {{ pushingCode === row.pool.code ? '推送中…' : '推送到通达信' }}
              </button>
              <button v-if="row.pool.synced" @click="remove(row.pool)" class="btn btn-sm btn-danger" style="margin-left:6px">删除</button>
            </td>
          </tr>
        </template>
      </tbody>
    </table>
    <div v-if="pools.length === 0 && indexPools.length === 0 && !errorMsg && !pausedMsg" class="empty-state"><p>暂无股票池</p></div>
  </div>

  <!-- 成分股清单 Modal -->
  <div v-if="showStocks" class="modal-overlay modal-lg" @click.self="showStocks = false">
    <div class="modal-content">
      <h3>{{ stocksPoolName }} 成分股（{{ stocksList.length }}）</h3>
      <div class="modal-body">
        <div class="card table-wrap" style="margin-bottom:12px">
          <table>
            <thead><tr><th>股票代码</th><th>名称</th></tr></thead>
            <tbody>
              <tr v-for="s in stocksList" :key="s.stock_code">
                <td>{{ s.stock_code }}</td>
                <td style="color:var(--ink-soft)">{{ s.stock_name || '-' }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="stocksList.length === 0" class="empty-state"><p>该板块暂无成分股</p></div>
        </div>
      </div>
      <div class="modal-actions">
        <button @click="showStocks = false" class="btn">关闭</button>
      </div>
    </div>
  </div>

  <!-- 成分变更历史 Modal（pool_change_v1） -->
  <div v-if="showChanges" class="modal-overlay modal-lg" @click.self="showChanges = false">
    <div class="modal-content">
      <h3>{{ changesPoolName }} 成分变更历史</h3>
      <p class="hint" style="margin:4px 0 12px">实盘会话运行中每轮比对成分指纹，变更后下一轮自动按新成分判定信号（新增可买、剔除只拦新开仓，已持仓卖出不受影响）。</p>
      <div class="modal-body">
        <div class="card table-wrap" style="margin-bottom:12px">
          <table>
            <thead><tr><th>版本</th><th>时间</th><th>来源</th><th>新增</th><th>剔除</th><th>成分数</th></tr></thead>
            <tbody>
              <tr v-for="c in changeList" :key="c.id">
                <td>v{{ c.version }}</td>
                <td style="color:var(--ink-soft)">{{ c.changed_at }}</td>
                <td style="color:var(--ink-soft)">{{ poolSourceLabel(c.source) }}</td>
                <td :style="c.added?.length ? 'color:var(--red)' : 'color:var(--ink-soft)'">{{ c.added?.length ? c.added.join('、') : '-' }}</td>
                <td :style="c.removed?.length ? 'color:var(--green)' : 'color:var(--ink-soft)'">{{ c.removed?.length ? c.removed.join('、') : '-' }}</td>
                <td>{{ c.count_before }} → {{ c.count_after }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="changeList.length === 0" class="empty-state"><p>暂无变更记录</p></div>
        </div>
      </div>
      <div class="modal-actions">
        <button @click="showChanges = false" class="btn">关闭</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 口径说明折叠条：与回测管理页「一行摘要 + 可展开正文」同形态，默认收起不占版面 */
.pool-guide-note {
  padding: 6px 12px;
  margin: -4px 0 12px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--ink-soft);
  border-left: 4px solid var(--amber, #d48806);
  background: rgba(212, 136, 6, 0.08);
}
.pool-guide-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
.pool-guide-label { font-weight: 600; color: var(--ink-soft); }
.pool-guide-bar strong { font-weight: 600; color: var(--ink); }
.pool-guide-toggle { margin-left: auto; }
.pool-guide-note.is-open .pool-guide-bar {
  padding-bottom: 6px;
  border-bottom: 1px solid var(--line);
}
.pool-guide-body { margin-top: 6px; }
.pool-guide-body p { margin: 4px 0 0; }
.pool-guide-note strong { color: var(--ink); }
/* 平台内部池分组头：占满整行、与表行同高，点击展开/收起（默认折叠） */
.pool-group-header td { padding: 0; background: var(--hover-bg); }
.pool-group-header:hover td { background: var(--hover-bg); }
.pool-fold-toggle {
  display: block; width: 100%; text-align: left; padding: 8px 14px; border: 0;
  background: transparent; color: var(--ink-soft); cursor: pointer;
  font-size: 12px; letter-spacing: .03em;
}
.pool-fold-toggle:hover { color: var(--ink); }
.pool-fold-arrow {
  display: inline-block; width: 14px; color: var(--ink-faint);
  font-size: 11px; transition: transform .15s ease;
}
/* 指数池分组头里的工具行：生效日 + 同步按钮，与其他表单控件同规格同间距 */
.pool-tool-row { display: inline-flex; align-items: center; gap: 8px; vertical-align: middle; padding: 0 14px 8px; }
.pool-tool-label { font-size: 12px; color: var(--ink-soft); white-space: nowrap; }
.pool-date-input { width: 150px; flex: 0 0 150px; }
/* 快照分组头说明：与工具行同规格，长文案允许换行、避免窄屏溢出 */
.pool-snapshot-note { align-items: flex-start; }
.pool-note-text { font-size: 12px; color: var(--ink-soft); white-space: normal; line-height: 1.5; }
</style>

