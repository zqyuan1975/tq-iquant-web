<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import {
  getTdxPools, getTdxPoolStocks, syncStockPool, getStockPools, deleteStockPool,
  pushSelectionPoolsToTdx,
  getIndexPools, getIndexPoolStocks, syncIndexPools,
  type TdxPoolItem, type TdxPoolStockItem, type IndexPoolItem,
} from '../api'
import PageHeader from '../components/PageHeader.vue'
import { gatePauseText } from '../utils/tqGatePause'

const pools = ref<TdxPoolItem[]>([])
const localIdByCode = ref<Record<string, number>>({})  // 删除用：code → 本地池 id
const loading = ref(true)
const errorMsg = ref('')
// 收盘保护窗口 / 实盘优先导致的「暂停」不是故障：用中性提示，别落到加载失败
const pausedMsg = ref('')
const showStocks = ref(false)
const stocksList = ref<TdxPoolStockItem[]>([])
const stocksPoolName = ref('')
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

// 平台内部池（origin=internal / SEL_ 前缀）默认折叠：条件选股每跑一次就多一个版本池，
// 与其它通达信板块同表会让页面越来越长。折叠只影响展示，不改动任何行操作与后端数据。
const showInternalPools = ref(false)
const tdxPools = computed(() => pools.value.filter(p => p.origin !== 'internal'))
const internalPools = computed(() => pools.value.filter(p => p.origin === 'internal'))

// 指数成分股池（source=tq_index）：11 只宽基/主题 + 8 只国证风格指数，各自独立默认折叠。
// 成分来自 TQ 全市场扫描并落库（一次扫描同时归类 19 池），查看不触发扫描；
// 同步需手动确认（独占 TQ 约 2–4 分钟）。
const indexPools = ref<IndexPoolItem[]>([])
const showIndexPools = ref(false)
const showGuozhengPools = ref(false)
const syncingIndexCode = ref('')
const indexSyncMsg = ref('')
const indexSyncErr = ref('')

const broadIndexPools = computed(() => indexPools.value.filter(p => p.category !== 'guozheng'))
const guozhengIndexPools = computed(() => indexPools.value.filter(p => p.category === 'guozheng'))

// 单一 tbody、单一行模板：通达信池展开在先，宽基池/国证池/平台内部池三个分组头默认折叠。
type PoolRow =
  | { kind: 'pool'; pool: TdxPoolItem }
  | { kind: 'index-pool'; pool: IndexPoolItem }
  | { kind: 'header'; count: number }
  | { kind: 'index-header'; count: number }
  | { kind: 'guozheng-header'; count: number }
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
    const [tdxRes, localRes, indexRes] = await Promise.all([
      getTdxPools(),
      getStockPools().catch(() => []),  // 本地列表失败不阻塞
      getIndexPools().catch(() => []),  // 指数池失败不阻塞通达信板块展示
    ])
    pools.value = tdxRes
    indexPools.value = indexRes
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

async function syncOneIndexPool(p: IndexPoolItem) {
  const msg = `确认同步「${p.name}」成分股？\n`
    + `将独占 TQ 做一次全市场扫描（约 2–4 分钟），期间回测/实盘取数会等待；`
    + `只更新这一个池，其他 18 个池不受影响。`
  if (!confirm(msg)) return
  syncingIndexCode.value = p.index_code
  indexSyncMsg.value = ''
  indexSyncErr.value = ''
  try {
    const rows = await syncIndexPools({ codes: [p.index_code] })
    const hit = rows.find(r => r.index_code === p.index_code)
    indexSyncMsg.value = `已同步 ${p.name}：${hit?.stock_count ?? p.stock_count} 只成分股`
    await load()
  } catch (e) {
    indexSyncErr.value = `同步失败：${errMsg(e)}`
  } finally {
    syncingIndexCode.value = ''
  }
}

async function syncPool(p: TdxPoolItem) {
  if (!confirm(`确认从通达信同步「${p.name}」的股票清单？将全量替换现有股票。`)) return
  try {
    await syncStockPool({ code: p.code })
  } catch (e) {
    const paused = gatePauseText(e)
    if (paused) {
      pausedMsg.value = paused
      return
    }
    alert(`同步失败：${errMsg(e)}`)
    return
  }
  load()
}

async function pushTdx(p: TdxPoolItem) {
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
</script>

<template>
  <PageHeader title="备选股池">
    <button @click="load" class="btn">刷新</button>
  </PageHeader>

  <!-- 市场多空状态卡与统一市场状态面板已迁移至「投资看板」(/investment-board) -->
  <p class="hint" style="margin:-4px 0 12px">
    「同步」只把通达信用户板块<b>导入</b>到本平台，不会反向写入通达信；
    「已同步 / 未同步 / 通达信已删除」为本地与通达信板块的实时比对结果。
    SEL_ 前缀为条件选股生成的<b>平台内部池</b>，不参与通达信同步，默认<b>折叠</b>（点表格中的「展开平台内部池」查看）；
    需要看盘/手工下单时点该行「推送到通达信」，只写平台自己的 SEL_ 板块（写入前自动备份，
    不动你原有的自选与板块）。
    <b>指数成分股池</b>与<b>国证系列组合</b>均默认折叠：11 只宽基/主题 + 8 只国证风格指数（399370~399377）的成分来自通达信指数块，
    一次全市场扫描同时归类 19 池（首次同步约 2–4 分钟），查看只读已落库清单，不触发扫描。
  </p>

  <div v-if="errorMsg" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">
    {{ errorMsg }}
  </div>

  <div v-if="tdxPushMsg" class="card" style="padding:12px;color:var(--green);margin-bottom:12px">{{ tdxPushMsg }}</div>
  <div v-if="tdxPushErr" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">{{ tdxPushErr }}</div>
  <div v-if="indexSyncMsg" class="card" style="padding:12px;color:var(--green);margin-bottom:12px">{{ indexSyncMsg }}</div>
  <div v-if="indexSyncErr" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">{{ indexSyncErr }}</div>

  <!-- 闸门暂停：中性提示（不是失败），带上恢复时点 -->
  <div v-if="pausedMsg" class="tq-gate-notice">{{ pausedMsg }}</div>

  <div v-if="loading" class="card" style="padding:12px"><p>加载中…</p></div>
  <div v-else class="card table-wrap">
    <table>
      <thead><tr><th>名称</th><th>代码</th><th>状态</th><th>股票数</th><th>操作</th></tr></thead>
      <tbody>
        <template v-for="row in displayRows" :key="row.kind === 'header' ? '__internal_header__' : row.kind === 'index-header' ? '__index_header__' : row.kind === 'guozheng-header' ? '__guozheng_header__' : row.kind === 'index-pool' ? 'IDX_' + row.pool.code : row.pool.code">
          <!-- 宽基/主题指数池分组头：默认折叠，放在通达信池之后 -->
          <tr v-if="row.kind === 'index-header'" class="pool-group-header" data-test="index-pool-toggle">
            <td colspan="5">
              <button type="button" class="pool-fold-toggle" :aria-expanded="showIndexPools"
                      @click="showIndexPools = !showIndexPools">
                <span class="pool-fold-arrow">{{ showIndexPools ? '▾' : '▸' }}</span>
                {{ showIndexPools ? '收起' : '展开' }}指数成分股池（{{ row.count }} 个）
              </button>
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
          <!-- 平台内部池分组头：默认折叠，点击展开/收起；数量随每次选股动态变化 -->
          <tr v-else-if="row.kind === 'header'" class="pool-group-header" data-test="internal-pool-toggle">
            <td colspan="5">
              <button type="button" class="pool-fold-toggle" :aria-expanded="showInternalPools"
                      @click="showInternalPools = !showInternalPools">
                <span class="pool-fold-arrow">{{ showInternalPools ? '▾' : '▸' }}</span>
                {{ showInternalPools ? '收起' : '展开' }}平台内部池（{{ row.count }} 个）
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
            </td>
            <td>{{ row.pool.stock_count ? row.pool.stock_count + ' 只' : '-' }}</td>
            <td>
              <button @click="viewIndexStocks(row.pool)" class="btn btn-sm" :disabled="!row.pool.stock_count">查看</button>
              <button @click="syncOneIndexPool(row.pool)" class="btn btn-sm btn-primary" style="margin-left:6px"
                      :disabled="!!syncingIndexCode"
                      title="TQ 全市场扫描归类指数成分，约 2–4 分钟，期间独占 TQ">
                {{ syncingIndexCode === row.pool.index_code ? '同步中（约2–4分钟）…' : '同步' }}
              </button>
            </td>
          </tr>
          <tr v-else :key="row.pool.code">
            <td>{{ row.pool.name }}</td>
            <td style="color:var(--ink-soft)">{{ row.pool.code }}</td>
            <td>
              <span v-if="row.pool.origin === 'internal'" class="badge badge-blue" title="条件选股生成的平台内部池，可点「推送到通达信」写入自定义板块">平台内部池</span>
              <span v-else-if="!row.pool.exists_in_tdx" class="badge" style="background:var(--line);color:var(--ink-soft)">通达信已删除</span>
              <span v-else-if="row.pool.synced" class="badge badge-green">已同步</span>
              <span v-else class="badge badge-gray">未同步</span>
            </td>
            <td>{{ row.pool.synced ? row.pool.stock_count + ' 只' : '-' }}</td>
            <td>
              <button v-if="row.pool.exists_in_tdx" @click="viewStocks(row.pool)" class="btn btn-sm">查看</button>
              <button v-if="row.pool.exists_in_tdx" @click="syncPool(row.pool)" class="btn btn-sm btn-primary" style="margin-left:6px" title="从通达信导入到本平台（不反向写入）">同步</button>
              <button v-if="row.pool.origin === 'internal' && isSeriesPool(row.pool.code)" @click="pushTdx(row.pool)" class="btn btn-sm" :disabled="!!pushingCode" title="写入通达信自定义板块，看盘/手工下单可直接调用">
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
</template>

<style scoped>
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
</style>

