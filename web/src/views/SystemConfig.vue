<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import {
  getSystemConfigs, updateSystemConfigs, testLiveChannel,
  getBackupStatus, createBackup, listBackupRecords, verifyBackup, restoreBackup,
  getUpgradeCheck, upgradeBackup,
  type SystemConfig, type BackupStatus, type BackupRecord, type BackupVerifyResult,
  type UpgradeCheckResult,
} from '../api'
import { fmtBytes } from '../utils/format'
import PageHeader from '../components/PageHeader.vue'

// 与 core/config.py _defaults() 对齐：回测字段 tdx_path、
// max_concurrent_backtest(回测并发上限)、database.sqlite_path(数据库路径)、
// iquant_bridge.simulation/live.base_url(两个模式位当前都指 8790；该账户为 QMT 仿真账户/仿真资金，8791 信用腿未启用)
// SystemConfig 接口定义见 api/index.ts（对齐 config.py _defaults()）
const DEFAULTS: SystemConfig = {
  tdx_path: 'D:\\zd_zyb',
    max_concurrent_backtest: 1,
  database: { sqlite_path: '' },
  backup: {
    enabled: true,
    daily_at: '15:10',
    keep: 10,
    min_free_mb: 500,
    dir: 'data/backup',
    restore_enabled: false,
  },
  iquant_bridge: {
    simulation: { base_url: '' },
    live: { base_url: '' },
  },
  ths_ui: {
    enabled: false,
    window_title: '网上股票交易系统5.0',
    client_exe_path: '',
    captcha_ocr: false,
    execute_mode: 'file_builtin',
    execute_interval_seconds: 5,
    work_dir: 'data/ths',
  },
  tq_trade: {
    account: '',
    account_type: 'stock',
    price_mode: 'my',
    client_path: '',
    default_engine: 'tdx',
    cancel_unfilled_minutes: 3,
    tdx_push_mode: 'batch_row',
    pre_open_auction_enabled: true,
    pre_open_auction_end_time: '09:20',
    pre_open_auction_price_bias_pct: null,
  },
  goldminer: {
    base_url: 'http://127.0.0.1:7801',
    token: '',
    account_id: '',
  },
  corporate_action_sync: {
    enabled: true, daily_at: '16:30', on_startup: false,
    retry_cooldown_minutes: 30, startup_delay_minutes: 5, startup_throttle_ms: 200,
  },
  corporate_action_audit: {
    enabled: true, lookback_days: 250, match_tolerance_days: 5,
    min_drop_pct: 1.0, max_codes: 0,
  },
  pool_change_detect: {
    enabled: false,
    snapshot_enabled: false,
    daily_at: '16:30',
    index_enabled: true,
    index_weekday: 4,
    index_retry_minutes: 30,
    index_effective_day: '',
  },
  live: {
    t1_fail_open_max_qty: 100000,
    channel_offline: { block_buys: true, exempt_external_signals: true },
  },
}

const config = ref<SystemConfig>(JSON.parse(JSON.stringify(DEFAULTS)))
const loading = ref(true)
const saved = ref(false)
const errorMsg = ref('')

// 左侧分组导航：分组多时一屏到底难定位，改为「导航 + 单分组面板」。
// 面板用 v-show 保持 DOM 常驻（输入态由 config 持有，切换不丢）。
const GROUPS = [
  { key: 'base', label: '基础环境' },
  { key: 'ths', label: '同花顺通道' },
  { key: 'tq', label: '通达信 TQ 通道' },
  { key: 'preopen', label: '盘前集合竞价' },
  { key: 'live', label: '实盘风控' },
  { key: 'misc', label: '回测与数据' },
  { key: 'tasks', label: '数据任务' },
  { key: 'backup', label: '数据备份' },
  { key: 'upgrade', label: '升级与回滚' },
] as const
type GroupKey = (typeof GROUPS)[number]['key']
const activeGroup = ref<GroupKey>('base')

onMounted(async () => {
  try {
    const data = await getSystemConfigs()
    config.value = {
      tdx_path: data.tdx_path ?? DEFAULTS.tdx_path,
            max_concurrent_backtest: data.max_concurrent_backtest ?? DEFAULTS.max_concurrent_backtest,
      database: { sqlite_path: data.database?.sqlite_path ?? DEFAULTS.database.sqlite_path },
      backup: {
        enabled: data.backup?.enabled ?? DEFAULTS.backup.enabled,
        daily_at: data.backup?.daily_at ?? DEFAULTS.backup.daily_at,
        keep: data.backup?.keep ?? DEFAULTS.backup.keep,
        min_free_mb: data.backup?.min_free_mb ?? DEFAULTS.backup.min_free_mb,
        dir: data.backup?.dir ?? DEFAULTS.backup.dir,
        restore_enabled:
          data.backup?.restore_enabled ?? DEFAULTS.backup.restore_enabled,
      },
      iquant_bridge: {
        simulation: { base_url: data.iquant_bridge?.simulation?.base_url ?? DEFAULTS.iquant_bridge.simulation.base_url },
        live: { base_url: data.iquant_bridge?.live?.base_url ?? DEFAULTS.iquant_bridge.live.base_url },
      },
      goldminer: {
        base_url: data.goldminer?.base_url ?? DEFAULTS.goldminer!.base_url,
        token: data.goldminer?.token ?? DEFAULTS.goldminer!.token,
        account_id: data.goldminer?.account_id ?? DEFAULTS.goldminer!.account_id,
      },
      ths_ui: {
        enabled: data.ths_ui?.enabled ?? DEFAULTS.ths_ui.enabled,
        window_title: data.ths_ui?.window_title ?? DEFAULTS.ths_ui.window_title,
        client_exe_path: data.ths_ui?.client_exe_path ?? DEFAULTS.ths_ui.client_exe_path,
        captcha_ocr: data.ths_ui?.captcha_ocr ?? DEFAULTS.ths_ui.captcha_ocr,
        execute_mode: data.ths_ui?.execute_mode ?? DEFAULTS.ths_ui.execute_mode,
        execute_interval_seconds:
          data.ths_ui?.execute_interval_seconds ?? DEFAULTS.ths_ui.execute_interval_seconds,
        work_dir: data.ths_ui?.work_dir ?? DEFAULTS.ths_ui.work_dir,
      },
      tq_trade: {
        account: data.tq_trade?.account ?? DEFAULTS.tq_trade!.account,
        account_type: data.tq_trade?.account_type ?? DEFAULTS.tq_trade!.account_type,
        price_mode: data.tq_trade?.price_mode ?? DEFAULTS.tq_trade!.price_mode,
        client_path: data.tq_trade?.client_path ?? DEFAULTS.tq_trade!.client_path,
        default_engine: data.tq_trade?.default_engine ?? DEFAULTS.tq_trade!.default_engine,
        cancel_unfilled_minutes:
          data.tq_trade?.cancel_unfilled_minutes ?? DEFAULTS.tq_trade!.cancel_unfilled_minutes,
        tdx_push_mode:
          data.tq_trade?.tdx_push_mode ?? DEFAULTS.tq_trade!.tdx_push_mode,
        pre_open_auction_enabled:
          data.tq_trade?.pre_open_auction_enabled
          ?? DEFAULTS.tq_trade!.pre_open_auction_enabled,
        pre_open_auction_end_time:
          data.tq_trade?.pre_open_auction_end_time
          ?? DEFAULTS.tq_trade!.pre_open_auction_end_time,
        pre_open_auction_price_bias_pct:
          data.tq_trade?.pre_open_auction_price_bias_pct
          ?? DEFAULTS.tq_trade!.pre_open_auction_price_bias_pct,
      },
      corporate_action_sync: {
        enabled:
          data.corporate_action_sync?.enabled
          ?? DEFAULTS.corporate_action_sync!.enabled,
        daily_at:
          data.corporate_action_sync?.daily_at
          ?? DEFAULTS.corporate_action_sync!.daily_at,
        on_startup:
          data.corporate_action_sync?.on_startup
          ?? DEFAULTS.corporate_action_sync!.on_startup,
        retry_cooldown_minutes:
          data.corporate_action_sync?.retry_cooldown_minutes
          ?? DEFAULTS.corporate_action_sync!.retry_cooldown_minutes,
        startup_delay_minutes:
          data.corporate_action_sync?.startup_delay_minutes
          ?? DEFAULTS.corporate_action_sync!.startup_delay_minutes,
        startup_throttle_ms:
          data.corporate_action_sync?.startup_throttle_ms
          ?? DEFAULTS.corporate_action_sync!.startup_throttle_ms,
      },
      corporate_action_audit: {
        enabled:
          data.corporate_action_audit?.enabled
          ?? DEFAULTS.corporate_action_audit!.enabled,
        lookback_days:
          data.corporate_action_audit?.lookback_days
          ?? DEFAULTS.corporate_action_audit!.lookback_days,
        match_tolerance_days:
          data.corporate_action_audit?.match_tolerance_days
          ?? DEFAULTS.corporate_action_audit!.match_tolerance_days,
        min_drop_pct:
          data.corporate_action_audit?.min_drop_pct
          ?? DEFAULTS.corporate_action_audit!.min_drop_pct,
        max_codes:
          data.corporate_action_audit?.max_codes
          ?? DEFAULTS.corporate_action_audit!.max_codes,
      },
      pool_change_detect: {
        enabled:
          data.pool_change_detect?.enabled
          ?? DEFAULTS.pool_change_detect!.enabled,
        snapshot_enabled:
          data.pool_change_detect?.snapshot_enabled
          ?? DEFAULTS.pool_change_detect!.snapshot_enabled,
        daily_at:
          data.pool_change_detect?.daily_at
          ?? DEFAULTS.pool_change_detect!.daily_at,
        index_enabled:
          data.pool_change_detect?.index_enabled
          ?? DEFAULTS.pool_change_detect!.index_enabled,
        index_weekday:
          data.pool_change_detect?.index_weekday
          ?? DEFAULTS.pool_change_detect!.index_weekday,
        index_retry_minutes:
          data.pool_change_detect?.index_retry_minutes
          ?? DEFAULTS.pool_change_detect!.index_retry_minutes,
        index_effective_day:
          data.pool_change_detect?.index_effective_day
          ?? DEFAULTS.pool_change_detect!.index_effective_day,
      },
      live: {
        t1_fail_open_max_qty:
          data.live?.t1_fail_open_max_qty
          ?? DEFAULTS.live.t1_fail_open_max_qty,
        channel_offline: {
          block_buys: data.live?.channel_offline?.block_buys
            ?? DEFAULTS.live.channel_offline!.block_buys,
          exempt_external_signals: data.live?.channel_offline?.exempt_external_signals
            ?? DEFAULTS.live.channel_offline!.exempt_external_signals,
        },
      },
    }
  } catch (e) {
    errorMsg.value = '加载配置失败: ' + (e instanceof Error ? e.message : String(e))
  } finally {
    loading.value = false
  }
  await loadBackupStatus()
  await loadBackupRecords()
  await loadUpgradeCheck()
})

// ---- 数据备份（内嵌：VACUUM INTO 一致性副本 + WAL 收敛）----
// 状态单独读取（含上次自动/手动备份记录），与配置表单互不影响；
// 备份线程在平台进程内，点击「立即备份」为同步 HTTP（后端线程池执行，不阻塞事件循环）。
const backupStatus = ref<BackupStatus | null>(null)
const backupBusy = ref(false)
const backupMsg = ref('')
const backupErr = ref('')

async function loadBackupStatus() {
  try {
    backupStatus.value = await getBackupStatus()
  } catch (e) {
    backupErr.value = '读取备份状态失败: ' + (e instanceof Error ? e.message : String(e))
  }
}

// ---- 升级与回滚（批次22 L5，只读检查 + 升级前强制备份）----
const upgrade = ref<UpgradeCheckResult | null>(null)
const upgradeBusy = ref(false)
const upgradeMsg = ref('')
const upgradeErr = ref('')

async function loadUpgradeCheck() {
  try {
    upgrade.value = await getUpgradeCheck()
  } catch (e) {
    upgradeErr.value = '读取升级检查失败: ' + (e instanceof Error ? e.message : String(e))
  }
}

function upgradeRevision(revs: string[] | null | undefined): string {
  return revs && revs.length ? revs.join(', ') : '—'
}

async function prepareUpgradeBackup() {
  if (!window.confirm('执行升级前备份？将生成一份手动备份，不会修改当前库。')) return
  upgradeBusy.value = true
  upgradeMsg.value = ''
  upgradeErr.value = ''
  try {
    const res = await upgradeBackup(true)
    upgradeMsg.value = `升级前备份完成${res.record?.filename ? '：' + res.record.filename : ''}`
    await loadUpgradeCheck()
    await loadBackupStatus()
    await loadBackupRecords()
  } catch (e) {
    upgradeErr.value = '升级前备份失败: ' + (e instanceof Error ? e.message : String(e))
  } finally {
    upgradeBusy.value = false
  }
}

/** 备份记录一行文案：时间 / 大小（非成功状态追加标注）。 */
function backupLine(rec: BackupRecord | null | undefined): string {
  if (!rec) return '暂无'
  const t = rec.started_at ? rec.started_at.replace('T', ' ').slice(0, 19) : '—'
  const size = rec.size_bytes == null ? '—' : fmtBytes(rec.size_bytes)
  const tag = rec.status === 'success'
    ? ''
    : `（${rec.status === 'skipped' ? '已跳过' : '失败'}）`
  return `${t} / ${size}${tag}`
}

/**
 * 今日自动备份的**实际执行时间**（HH:MM），取自当日自动备份记录的 started_at。
 * 不能用配置项 backup.daily_at：启动晚于 daily_at 时由补备逻辑执行，实际时间晚于点位。
 */
const autoDoneTodayAt = computed(() => {
  const s = backupStatus.value
  if (!s?.auto_done_today) return ''
  const started = s.last_auto?.started_at
  if (!started) return ''
  const m = /T(\d{2}):(\d{2})/.exec(started)
  return m ? `${m[1]}:${m[2]}` : ''
})

async function runBackup() {
  backupBusy.value = true
  backupMsg.value = ''
  backupErr.value = ''
  try {
    const rec = await createBackup()
    backupMsg.value = `备份完成${rec?.filename ? '：' + rec.filename : ''}`
    await loadBackupStatus()
    await loadBackupRecords()
  } catch (e) {
    backupErr.value = '备份失败: ' + (e instanceof Error ? e.message : String(e))
  } finally {
    backupBusy.value = false
  }
}

// ---- 从备份恢复（批次21 L2，破坏性操作，需后端 backup.restore_enabled=true）----
// 交互锁定：先选备份 → 只读校验 → 勾选确认 → 恢复；恢复前后端会自动备份当前库。
const backupRecords = ref<BackupRecord[]>([])
const selectedRecordId = ref<number | null>(null)
const verifyResult = ref<BackupVerifyResult | null>(null)
const restoreConfirm = ref(false)
const restoreBusy = ref(false)
const restoreMsg = ref('')
const restoreErr = ref('')

const restoreEnabled = computed(() => backupStatus.value?.restore_enabled === true)
const selectedRecord = computed(
  () => backupRecords.value.find((r) => r.id === selectedRecordId.value) ?? null,
)

async function loadBackupRecords() {
  try {
    const rows = await listBackupRecords(20)
    backupRecords.value = rows.filter((r) => r.status === 'success' && !!r.path)
  } catch {
    backupRecords.value = []  // 记录读取失败不阻塞配置页其它功能
  }
}

function backupOptionLabel(r: BackupRecord): string {
  const t = r.started_at ? r.started_at.replace('T', ' ').slice(0, 19) : '—'
  const kind = r.kind === 'auto' ? '自动' : '手动'
  return `${t} / ${kind} / ${r.filename || '—'}`
}

function onSelectBackup() {
  verifyResult.value = null
  restoreConfirm.value = false
  restoreMsg.value = ''
  restoreErr.value = ''
}

async function doVerify() {
  if (!selectedRecordId.value) return
  restoreBusy.value = true
  restoreMsg.value = ''
  restoreErr.value = ''
  try {
    verifyResult.value = await verifyBackup({ record_id: selectedRecordId.value })
  } catch (e) {
    verifyResult.value = null
    restoreErr.value = '校验失败: ' + (e instanceof Error ? e.message : String(e))
  } finally {
    restoreBusy.value = false
  }
}

async function doRestore() {
  const rec = selectedRecord.value
  if (!rec?.id || !restoreConfirm.value) return
  const label = backupOptionLabel(rec)
  if (!window.confirm(`确认用以下备份覆盖当前数据库？\n${label}\n\n恢复前会自动备份当前库。`)) {
    return
  }
  restoreBusy.value = true
  restoreMsg.value = ''
  restoreErr.value = ''
  try {
    const res = await restoreBackup({ record_id: rec.id, confirm: true })
    restoreMsg.value = res.message || '恢复完成'
    restoreConfirm.value = false
    verifyResult.value = res.verify ?? verifyResult.value
    await loadBackupStatus()
    await loadBackupRecords()
  } catch (e) {
    restoreErr.value = '恢复失败: ' + (e instanceof Error ? e.message : String(e))
  } finally {
    restoreBusy.value = false
  }
}

async function save() {
  saved.value = false
  errorMsg.value = ''
  try {
    await updateSystemConfigs(config.value)
    saved.value = true
    setTimeout(() => saved.value = false, 2000)
  } catch (e) {
    errorMsg.value = '保存失败: ' + (e instanceof Error ? e.message : String(e))
  }
}

// 通道连通性探测（只读：连接窗口/账户 + 读一次持仓，不下单）。
// 后端读取已保存的 config.yaml，故修改路径/账号后需先「保存」再测试。
// 测试结果按通道分别持有，切换分组互不影响。
const testing = ref('')
const testResults = ref<Record<string, { ok: boolean; text: string }>>({})

async function testChannel(channel: 'ths_ui' | 'tdx_tq') {
  testing.value = channel
  try {
    const r = await testLiveChannel(channel)
    testResults.value[channel] = r.ok
      ? { ok: true, text: `连接成功，读到 ${r.positions ?? 0} 条持仓` }
      : { ok: false, text: r.error || '连接失败' }
  } catch (e) {
    testResults.value[channel] = { ok: false, text: e instanceof Error ? e.message : String(e) }
  } finally {
    testing.value = ''
  }
}

function testThs() { return testChannel('ths_ui') }
function testTdx() { return testChannel('tdx_tq') }
</script>

<template>
  <PageHeader title="系统配置" />
  <div class="card cfg-card">
    <div v-if="loading" class="empty-state"><p>加载中…</p></div>

    <div v-else>
      <div v-if="errorMsg" class="card" style="padding:12px;color:var(--red);margin-bottom:16px">
        {{ errorMsg }}
      </div>

      <div class="cfg-layout">
        <nav class="cfg-nav">
          <button
            v-for="g in GROUPS" :key="g.key"
            class="cfg-nav-item" :class="{ active: activeGroup === g.key }"
            @click="activeGroup = g.key"
          >{{ g.label }}</button>
        </nav>

        <div class="cfg-pane">
          <section v-show="activeGroup === 'base'">
            <h3 class="cfg-h">通达信</h3>
            <p class="cfg-desc">
              通达信客户端安装目录，回测行情 / 日线 / 周线数据的来源（通达信规范）
            </p>
            <div class="field">
              <label>通达信目录</label>
              <input v-model="config.tdx_path" placeholder="D:\new_tdx64" />
            </div>

            <h3 class="cfg-h">掘金量化桥（goldminer）</h3>
            <p class="cfg-desc">
              桥策略（goldminer_bridge.py）跑在掘金终端内，本地 HTTP 服务供平台下单/查询。
              下方 Token / 账户 ID 仅用于核对展示，<b>不会</b>传给桥；真正生效的是桥文件顶部的
              TOKEN / ACCOUNT / STRATEGY_ID 常量。保存后新建会话生效，运行中的会话需停止再启动。
            </p>
            <div class="field">
              <label>桥服务地址</label>
              <input v-model="config.goldminer.base_url" placeholder="http://127.0.0.1:7801" />
            </div>
            <div class="field">
              <label>掘金 Token</label>
              <input v-model="config.goldminer.token" placeholder="掘金终端「账户管理」中的 token" />
            </div>
            <div class="field">
              <label>账户 ID</label>
              <input v-model="config.goldminer.account_id" placeholder="仿真账户 ID（长线法宝）" />
            </div>
          </section>

          <section v-show="activeGroup === 'ths'">
            <h3 class="cfg-h">同花顺 UI 下单通道</h3>
            <p class="cfg-desc">
              同花顺通道是每会话可选引擎：在「新建实盘」选择同花顺便由独立交易客户端（xiadan.exe）
              执行下单，投资平台只生成信号。此开关仅影响 engine 为空的历史会话在 default_engine
              未配置/非法时的回退判定（启用→ths，否则→iquant），<b>不会</b>强制切换或禁用已有会话；
              切换引擎需停止再启动会话。
            </p>
            <div class="field">
              <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
                <input v-model="config.ths_ui.enabled" type="checkbox" style="width:auto" />
                启用同花顺通道回退（仅影响 engine 为空的历史会话，不代表启用/禁用该引擎）
              </label>
            </div>
            <div class="field">
              <label>交易客户端路径</label>
              <input v-model="config.ths_ui.client_exe_path" placeholder="D:/同花顺远航版/transaction/xiadan.exe" />
            </div>
            <div class="field">
              <label>窗口标题</label>
              <input v-model="config.ths_ui.window_title" placeholder="网上股票交易系统5.0" />
            </div>
            <div class="field">
              <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
                <input v-model="config.ths_ui.captcha_ocr" type="checkbox" style="width:auto" />
                启用验证码 OCR（ddddocr 优先，Windows 内置 OCR 兜底；默认关闭）
              </label>
              <p v-if="!config.ths_ui.captcha_ocr" class="cfg-hint" style="color:var(--warn)">
                关闭即拒单：同花顺下单后必须复制委托表回查合同编号，而复制会触发验证码；
                OCR 未启用时后端按 fail-closed 直接拒绝下单，不会先发单再报错。
              </p>
              <p v-else class="cfg-hint">
                两条识别路径任一可用即可工作；ddddocr 与 Windows OCR 都未就绪时仍会 fail-closed 拒单。
              </p>
            </div>
            <div class="field">
              <label>执行模式</label>
              <select v-model="config.ths_ui.execute_mode">
                <option value="file_builtin">文件内置执行器（信号/指令落 JSONL，后台按频率执行）</option>
                <option value="direct">直接执行（同步 UI 自动化）</option>
              </select>
              <p class="cfg-hint">
                file_builtin：place_order 写入指令文件秒回，内置执行器按轮询间隔执行键鼠自动化；
                成交/持仓仍走 UI 读回回填。撤单已自动化（F3 撤单页双击委托行）；
                读后游标即推进（at-most-once），执行前崩溃的单不重复执行，超时走 expire rejected。
              </p>
            </div>
            <div class="field">
              <label>执行器轮询间隔(秒)</label>
              <input
                v-model.number="config.ths_ui.execute_interval_seconds"
                type="number" min="1" style="max-width:180px"
              />
              <p class="cfg-hint">内置执行器每 N 秒读一次指令文件（默认 5 秒）</p>
            </div>
            <div class="field">
              <label>交接文件工作目录</label>
              <input v-model="config.ths_ui.work_dir" placeholder="data/ths" />
              <p class="cfg-hint">
                相对服务进程目录解析（默认 main/data/ths），每个 session 一个子目录
                {work_dir}/{session_id}/：signals.jsonl（信号）/ risk.jsonl（风控决策）/
                orders.jsonl（下单指令）/ results.jsonl（执行回执）/ cursor.json（消费游标）
              </p>
            </div>
            <div class="cfg-test">
              <button @click="testThs" class="btn btn-sm" :disabled="testing !== ''">
                {{ testing === 'ths_ui' ? '测试中…' : '测试连接（只读）' }}
              </button>
              <span v-if="testResults.ths_ui" :style="{ color: testResults.ths_ui.ok ? 'var(--green)' : 'var(--red)', fontSize: '13px' }">
                {{ testResults.ths_ui.text }}
              </span>
            </div>
          </section>

          <section v-show="activeGroup === 'tq'">
            <h3 class="cfg-h">通达信 TQ 交易通道</h3>
            <p class="cfg-desc">
              走通达信客户端内置的 TQ 交易接口（tqcenter），与回测取数同一条连接。
              前置条件：通达信客户端已启动并登录资金账号，PYPlugins 下存在 tqcenter.py。
              下单确认面板默认自动处置（config.tq_trade.auto_confirm_dialog，默认 true）；
              若关闭该自动处置，则需在客户端关闭「下单确认」，否则会被判定为半自动模式拒单。
            </p>
            <div class="field">
              <label>资金账号</label>
              <input v-model="config.tq_trade!.account" placeholder="留空则用客户端当前登录账号" />
              <p class="cfg-desc">
                实盘会话的账户独占按这里判定（config.tq_trade.account）。TQ 只返回账户句柄、
                读不回资金账号，<b>留空会使会话账户身份降级为 engine:tdx</b>——存在其它运行中
                会话时启动会被 fail-closed 拒绝；请在客户端登录的资金账号与该值一致。
              </p>
            </div>
            <div class="field">
              <label>账号类型</label>
              <input v-model="config.tq_trade!.account_type" placeholder="stock" />
            </div>
            <div class="field">
              <label>下单价格模式</label>
              <select v-model="config.tq_trade!.price_mode">
                <option value="my">自填价（策略价，默认）</option>
                <option value="latest">最新价</option>
                <option value="ztj">涨停价</option>
                <option value="dtj">跌停价</option>
              </select>
            </div>
            <div class="field">
              <label>TQ 插件目录（留空用上方通达信目录）</label>
              <input v-model="config.tq_trade!.client_path" placeholder="D:\zd_zyb" />
            </div>
            <div class="field">
              <label>默认交易引擎</label>
              <select v-model="config.tq_trade!.default_engine">
                <option value="tdx">通达信 TQ（tdx）</option>
                <option value="goldminer">掘金量化 HTTP 桥（goldminer）</option>
                <option value="ths">同花顺 UI 自动化（ths）</option>
              </select>
              <p class="cfg-hint">engine 为空的历史会话/旧 qmt(miniQMT) 会话回退使用；未配置或非法时回退 ths_ui.enabled 且依赖可用→ths，否则 iquant</p>
            </div>
            <div class="field">
              <label>超时撤单(分钟)</label>
              <input
                v-model.number="config.tq_trade!.cancel_unfilled_minutes"
                type="number" min="0" style="max-width:180px"
              />
              <p class="cfg-hint">&gt;0：在途单超时未成交自动撤单并释放同向闸；0=禁用</p>
            </div>
            <div class="field">
              <label>报单推送确认模式</label>
              <select v-model="config.tq_trade!.tdx_push_mode">
                <option value="serial">逐笔确认（serial，旧行为）</option>
                <option value="batch_row">批量推送 · 逐行点发送（batch_row，默认）</option>
                <option value="batch_auto">批量推送 · 整批点全部发送（batch_auto）</option>
              </select>
              <p class="cfg-hint">
                serial：每笔推送后立即 OCR 定位并点该行行尾「发送」后认领；
                batch_row：同批信号先全部推入「交易信号」窗口，一轮 OCR 批量定位后逐行点各自行尾「发送」（不碰底栏「全部发送」，不连带窗口内残留行）；
                batch_auto：整批推入后只要推送前队列为空（无历史残留待发送行）就点一次底栏「全部发送」，再按队列是否清空判定整批是否发出（不要求逐行都能 OCR 定位）；基线非空/未知、底栏按钮定位不到、点击后队列未清空自动回退 batch_row。
                修改后需重启实盘会话（新配置在下一次创建调度器时生效）。
              </p>
            </div>
            <div class="cfg-test">
              <button @click="testTdx" class="btn btn-sm" :disabled="testing !== ''">
                {{ testing === 'tdx_tq' ? '测试中…' : '测试连接（只读）' }}
              </button>
              <span v-if="testResults.tdx_tq" :style="{ color: testResults.tdx_tq.ok ? 'var(--green)' : 'var(--red)', fontSize: '13px' }">
                {{ testResults.tdx_tq.text }}
              </span>
            </div>
          </section>

          <section v-show="activeGroup === 'live'">
            <h3 class="cfg-h">T+1 可用量兜底（fail-open 限幅）</h3>
            <p class="cfg-desc">
              实盘 SELL 以桥 /positions 的可用量（m_nCanUseVolume）为上限。桥刷新失败或
              某票缺可用量字段时无法确定 T+1 可卖，进入「校验式放行」
              （gate=t1_available_fail_open，券商端 T+1 兜底），但单票最多只放行下方股数，
              避免可用表失效时多策略无限放行；桥行带 volume/yesterday_volume 时优先按
              min(volume, yesterday_volume) 保守估算（等价「持仓 − 当日买入」）。
            </p>
            <div class="field">
              <label>单票 fail-open 最大放行股数</label>
              <input
                v-model.number="config.live.t1_fail_open_max_qty"
                type="number" min="0" step="100" style="max-width:180px"
              />
              <p class="cfg-hint">
                默认 100000 股/票；填 0（或负数）= 不限，保持旧的全量放行行为。
                在实盘会话创建/重启时读取（已运行会话需停止后重新启动，或重启后端生效）。
              </p>
            </div>
            <div class="field">
              <label>通道离线期间停买不停卖（live.channel_offline.block_buys）</label>
              <input v-model="config.live.channel_offline!.block_buys" type="checkbox"
                     data-test="cfg-channel-offline-block-buys" />
              <p class="cfg-hint">
                默认开：watchdog 判行情停滞 / 客户端掉线 / 桥不可达时买入（含外部文件信号）一律不提交，卖出照常；关＝只告警照常下单。
              </p>
            </div>
            <div class="field">
              <label>外部信号豁免行情停滞误判（exempt_external_signals）</label>
              <input v-model="config.live.channel_offline!.exempt_external_signals" type="checkbox"
                     data-test="cfg-channel-offline-exempt-external" />
              <p class="cfg-hint">
                默认开（XB-3）：外部预警文件自带价格与时间，不依赖 TQ 行情；「尚无已闭合 1m bar」时的启动时刻兜底停滞误判不拦截 external_file 买单，真实客户端掉线/桥不可达仍停买。
              </p>
            </div>
          </section>

          <section v-show="activeGroup === 'preopen'">
            <h3 class="cfg-h">盘前集合竞价（全引擎生效）</h3>
            <p class="cfg-desc">
              对通达信 TQ / 同花顺 / 掘金 / QMT 四条交易通道均生效，与各通道自身参数相互独立。
              默认开启；关闭后行为与旧版一致（次日首根完成 1m bar 约 09:31 放行）。
              开启后在交易日 09:15–结束时间 把「当日 due」的 deferred 日线信号单直接
              报进集合竞价，不依赖 1 分钟 bar。集合竞价是单一价撮合，成交价 =
              开盘价 = 回测的 next open；09:30 开盘价档只做「竞价未报成」的补报
              （同一单不会两次报出）。
            </p>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.tq_trade!.pre_open_auction_enabled" type="checkbox" />
                启用盘前集合竞价
              </label>
            </div>
            <div class="field">
              <label>盘前执行结束时间</label>
              <input
                v-model="config.tq_trade!.pre_open_auction_end_time"
                placeholder="09:20" style="max-width:180px"
              />
              <p class="cfg-hint">09:15 起、左闭右开；默认 09:20（之后进入不可撤单撮合段，不再新报）</p>
            </div>
            <div class="field">
              <label>让价上限(%)</label>
              <input
                v-model.number="config.tq_trade!.pre_open_auction_price_bias_pct"
                type="number" min="0" step="0.1" placeholder="留空=不设上限"
                style="max-width:180px"
              />
              <p class="cfg-hint">
                留空（null）= 不设上限：委托价直接取涨跌停内收 1 跳（买=涨停−1 跳、
                卖=跌停+1 跳）。集合竞价单一价撮合，成交价恒为开盘价，不会买贵/卖低。
                填 0–10 时作为上限：买 min(涨停−1 跳, 信号价×(1+上限))，0 = 不让价
              </p>
            </div>
          </section>

          <section v-show="activeGroup === 'misc'">
            <h3 class="cfg-h">回测</h3>
            <p class="cfg-desc">
              同一时刻最多允许运行的回测任务数，超出返回 HTTP 409
            </p>
            <div class="field">
              <label>最大并发回测</label>
              <input v-model.number="config.max_concurrent_backtest" type="number" min="1" style="max-width:180px" />
            </div>

            <h3 class="cfg-h">数据库</h3>
            <p class="cfg-desc">
              SQLite 数据库文件路径（相对 main/ 目录解析，纯单用户本地工具）
            </p>
            <div class="field">
              <label>数据库文件路径</label>
              <input v-model="config.database.sqlite_path" placeholder="data/dev.db" />
              <p class="cfg-hint">修改后需重启后端进程生效（数据库连接在进程启动时建立）</p>
            </div>
          </section>

          <section v-show="activeGroup === 'tasks'">
            <h3 class="cfg-h">公司行为自动同步</h3>
            <p class="cfg-desc">
              交易日收盘后只补「缺失/已过期」票，幂等 upsert；交易时段 09:15–15:05
              走 TQ 闸 P2 暂停写库，失败按冷却时间重试。修改后调度线程下一轮即读取新配置，无需重启。
            </p>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.corporate_action_sync.enabled" type="checkbox" />
                启用每日自动同步（交易日）
              </label>
            </div>
            <div class="field">
              <label>每日同步时间</label>
              <input v-model="config.corporate_action_sync.daily_at"
                     placeholder="16:30" style="max-width:180px" />
              <p class="cfg-hint">
                24 小时制 HH:MM（Asia/Shanghai）。收盘后上游分红/送转数据已落地，默认 16:30。
              </p>
            </div>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.corporate_action_sync.on_startup" type="checkbox" />
                启动后补缺口（默认关闭）
              </label>
              <p class="cfg-hint">
                开启后延迟启动补数并逐票限速；启动仍先做只读核对，交易时段不写库。
                缺口较大时会占用一段启动时间，通常无需开启。
              </p>
            </div>
            <div class="field">
              <label>失败重试冷却（分钟）</label>
              <input v-model.number="config.corporate_action_sync.retry_cooldown_minutes" type="number" min="1"
                     style="max-width:180px" data-test="ca-retry-cooldown" />
              <p class="cfg-hint">取数/写库失败的票在本轮标记为缺失，冷却后由定时线程再次补跑（默认 30 分钟）。</p>
            </div>
            <div class="field">
              <label>启动补数延迟 / 限速</label>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <input v-model.number="config.corporate_action_sync.startup_delay_minutes" type="number" min="0"
                       style="width:110px" data-test="ca-startup-delay" />
                <span class="cfg-hint">分钟后启动</span>
                <input v-model.number="config.corporate_action_sync.startup_throttle_ms" type="number" min="0"
                       style="width:110px" data-test="ca-startup-throttle" />
                <span class="cfg-hint">毫秒 / 票</span>
              </div>
              <p class="cfg-hint">仅 <code>on_startup=true</code> 时生效；交易时段 09:15–15:05 不写库。</p>
            </div>

            <h3 class="cfg-h">公司行为异常检测</h3>
            <p class="cfg-desc">
              按相邻交易日价格跳变推测「有除权但未登记」的事件，只写诊断、绝不入账；
              定时补数完成后（含「无缺失」跳过）在 P2 上下文之外自动派发，无回测且无实盘会话的交易日同样覆盖；
              回测启动与实盘 15:05 日终轮也会触发。
            </p>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.corporate_action_audit.enabled" type="checkbox" />
                启用自动异常检测
              </label>
            </div>
            <div class="field">
              <label>检测回看 / 容差 / 阈值</label>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <input v-model.number="config.corporate_action_audit.lookback_days" type="number" min="1"
                       style="width:96px" data-test="ca-audit-lookback" />
                <span class="cfg-hint">日回看</span>
                <input v-model.number="config.corporate_action_audit.match_tolerance_days" type="number" min="0"
                       style="width:96px" data-test="ca-audit-tolerance" />
                <span class="cfg-hint">天容差</span>
                <input v-model.number="config.corporate_action_audit.min_drop_pct" type="number" min="0" step="0.1"
                       style="width:96px" data-test="ca-audit-min-drop" />
                <span class="cfg-hint">% 隐含跌幅</span>
              </div>
              <p class="cfg-hint">以不复权/前复权收盘比值跳变反推漏记；阈值过低会把复权价舍入噪声当事件，只写诊断不入账。</p>
            </div>
            <div class="field">
              <label>单次检测上限（0 = 不限）</label>
              <input v-model.number="config.corporate_action_audit.max_codes" type="number" min="0"
                     style="max-width:180px" data-test="ca-audit-max-codes" />
              <p class="cfg-hint">控制每轮最多扫描股票数；自动触发按当前回测/日终持仓范围，诊断可手动按池补跑。</p>
            </div>

            <h3 class="cfg-h">股票池成分刷新</h3>
            <p class="cfg-desc">
              <b>总开关</b>控制交易日 16:30 后的池探测、快照刷新与指数池周度 TQ 同步；关闭后全部不动作。
              指数池按「客观调样」自动落地成分区间（写 stock_pool_memberships，受成分截面守卫保护）；
              通达信主观池只探告警、需人工在管理页确认同步。
            </p>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.pool_change_detect.enabled" type="checkbox" />
                启用股票池定时任务（总开关）
              </label>
            </div>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.pool_change_detect.index_enabled" type="checkbox"
                  data-test="pool-index-enabled" />
                启用指数池周度 TQ 自动同步
              </label>
              <p class="cfg-hint">
                开启后在交易日指定星期 16:30 后自动扫描并写成分区间；TQ 不可用或守卫拒绝时不写成功标记，
                后续交易日（含跨周首日）自动补跑。关闭则指数池仅在管理页手动同步。
              </p>
            </div>
            <div class="field">
              <label>指数池自动同步日</label>
              <select v-model.number="config.pool_change_detect.index_weekday" data-test="pool-index-weekday">
                <option :value="0">周一</option>
                <option :value="1">周二</option>
                <option :value="2">周三</option>
                <option :value="3">周四</option>
                <option :value="4">周五（推荐）</option>
              </select>
              <p class="cfg-hint">仅在交易日生效；设为周末会被后端自动归一化到周五，避免写非交易日生效区间。</p>
            </div>
            <div class="field">
              <label>失败补跑冷却（分钟）</label>
              <input v-model.number="config.pool_change_detect.index_retry_minutes" type="number" min="1"
                style="max-width:180px" data-test="pool-index-retry" />
              <p class="cfg-hint">同步失败或守卫拒绝后的重试间隔，防止 TQ 离线时逐分钟刷日志。</p>
            </div>
            <div class="field">
              <label>调样生效日覆盖（选填）</label>
              <input v-model="config.pool_change_detect.index_effective_day" placeholder="留空 = 同步当天交易日，如 2026-12-15"
                style="max-width:240px" data-test="pool-index-effective-day" />
              <p class="cfg-hint">仅当调样公告生效日与同步日不一致时填写 YYYY-MM-DD；日常留空即可，避免写错 PIT 区间。</p>
            </div>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.pool_change_detect.snapshot_enabled" type="checkbox" />
                启用权重快照池每日刷新
              </label>
              <p class="cfg-hint">
                作用于没有 TQ 指数块的快照池：交易日 16:30 后重读本地 index_weight_all.parquet，
                digest 变化才写入；不调用 TQ。关闭时只能在管理页手动「刷新快照池」。
              </p>
            </div>
            <p class="cfg-hint">以上配置随下方「保存」生效；调度线程每轮重新读取配置。</p>
          </section>

          <section v-show="activeGroup === 'backup'">
            <h3 class="cfg-h">自动备份</h3>
            <p class="cfg-desc">
              每日收盘后在平台进程内用 <code>VACUUM INTO</code> 生成一致性副本并收敛一次 WAL，
              不停服、不影响运行中的实盘会话；自动备份只保留最近 N 份，手动备份不参与自动清理。
            </p>
            <div class="field">
              <label class="cfg-check">
                <input v-model="config.backup.enabled" type="checkbox" />
                启用每日自动备份
              </label>
            </div>
            <div class="field">
              <label>每日备份时间</label>
              <input v-model="config.backup.daily_at" placeholder="15:10" style="max-width:180px" />
              <p class="cfg-hint">24 小时制 HH:MM（Asia/Shanghai），默认 15:10 收盘后</p>
            </div>
            <div class="field">
              <label>自动备份保留份数</label>
              <input v-model.number="config.backup.keep" type="number" min="1" style="max-width:180px" />
              <p class="cfg-hint">超出后删除最旧的自动备份；手动备份不参与自动清理</p>
            </div>
            <div class="field">
              <label>磁盘保护阈值(MB)</label>
              <input v-model.number="config.backup.min_free_mb" type="number" min="0" style="max-width:180px" />
              <p class="cfg-hint">备份前剩余空间低于该值则跳过本次备份并记 WARNING，不写坏库</p>
            </div>
            <p class="cfg-hint">以上配置随下方「保存」生效；「立即备份」按当前生效的配置执行。</p>

            <h3 class="cfg-h">备份记录</h3>
            <div class="backup-status">
              <div class="backup-row">
                <span class="backup-label">上次自动备份</span>
                <span>{{ backupLine(backupStatus?.last_auto) }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">上次手动备份</span>
                <span>{{ backupLine(backupStatus?.last_manual) }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">备份目录</span>
                <span>{{ backupStatus?.backup_dir || '—' }}</span>
              </div>
            </div>
            <div class="cfg-test">
              <button @click="runBackup" class="btn btn-sm" :disabled="backupBusy">
                {{ backupBusy ? '备份中…' : '立即备份' }}
              </button>
              <span v-if="autoDoneTodayAt" class="cfg-hint">
                今日已自动备份（{{ autoDoneTodayAt }}）
              </span>
              <span v-if="backupMsg" style="color:var(--green);font-size:13px">{{ backupMsg }}</span>
              <span v-if="backupErr" style="color:var(--red);font-size:13px">{{ backupErr }}</span>
            </div>

            <h3 class="cfg-h">从备份恢复</h3>
            <p class="cfg-desc">
              恢复会用所选备份<b>覆盖当前数据库</b>（破坏性）。需在 config.yaml 设置
              <code>restore_enabled: true</code>；存在运行中/停止中的实盘会话时后端直接拒绝；
              恢复前会先自动备份当前库，备份失败即中止，恢复后重开连接校验表数与行数。
            </p>
            <div class="field">
              <label>选择备份</label>
              <select v-model="selectedRecordId" @change="onSelectBackup" style="max-width:460px">
                <option :value="null">— 请选择 —</option>
                <option v-for="r in backupRecords" :key="r.id ?? r.path ?? ''" :value="r.id">
                  {{ backupOptionLabel(r) }}
                </option>
              </select>
              <p class="cfg-hint">仅列出成功且带文件路径的备份（最近 20 条）</p>
            </div>
            <div class="cfg-test">
              <button class="btn btn-sm" @click="doVerify" :disabled="!selectedRecordId || restoreBusy">
                {{ restoreBusy ? '处理中…' : '校验所选备份（只读）' }}
              </button>
            </div>
            <div v-if="verifyResult" class="backup-status">
              <div class="backup-row">
                <span class="backup-label">完整性</span>
                <span>{{ verifyResult.integrity || '—' }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">表数</span>
                <span>{{ verifyResult.table_count }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">最新备份记录</span>
                <span>{{ verifyResult.latest_record || '—' }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">行数预览</span>
                <span>
                  {{ Object.entries(verifyResult.row_counts).slice(0, 6)
                    .map(([k, v]) => `${k}=${v}`).join('，') || '—' }}
                </span>
              </div>
            </div>
            <div class="field">
              <label class="cfg-check">
                <input v-model="restoreConfirm" type="checkbox" :disabled="!restoreEnabled" />
                我已了解恢复会覆盖当前数据库（恢复前会自动备份当前库）
              </label>
            </div>
            <div class="cfg-test">
              <button
                class="btn btn-sm btn-danger" @click="doRestore"
                :disabled="!restoreEnabled || !restoreConfirm || !selectedRecordId || restoreBusy"
              >
                {{ restoreBusy ? '恢复中…' : '从所选备份恢复' }}
              </button>
              <span v-if="!restoreEnabled" class="cfg-hint">
                恢复功能未启用（config.yaml backup.restore_enabled=false）
              </span>
              <span v-if="restoreMsg" style="color:var(--green);font-size:13px">{{ restoreMsg }}</span>
              <span v-if="restoreErr" style="color:var(--red);font-size:13px">{{ restoreErr }}</span>
            </div>
          </section>

          <section v-show="activeGroup === 'upgrade'">
            <h3 class="cfg-h">升级前检查（只读）</h3>
            <p class="cfg-desc">
              对比数据库 <code>alembic_version</code> 与代码迁移 head，并检查最近备份是否新鲜。
              <b>本页不会执行任何迁移</b>；升级仍按台账人工执行 <code>alembic upgrade head</code>。
              自动启动校验与「升级前备份」需在 config.yaml 设置 <code>upgrade.enabled: true</code>。
            </p>
            <div v-if="upgradeErr" style="color:var(--red);font-size:13px;margin-bottom:8px">
              {{ upgradeErr }}
            </div>
            <div class="backup-status">
              <div class="backup-row">
                <span class="backup-label">能力开关</span>
                <span>{{ upgrade?.enabled ? '已开启' : '未开启（upgrade.enabled=false）' }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">当前版本</span>
                <span>{{ upgradeRevision(upgrade?.migrations.current) }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">代码 head</span>
                <span>{{ upgradeRevision(upgrade?.migrations.heads) }}</span>
              </div>
              <div class="backup-row">
                <span class="backup-label">版本状态</span>
                <span>
                  <template v-if="upgrade?.migrations.available === false">
                    读取失败：{{ upgrade?.migrations.error || '未知原因' }}
                  </template>
                  <template v-else-if="upgrade?.migrations.at_head">已在 head</template>
                  <template v-else>
                    待执行 {{ upgrade?.migrations.pending_count ?? 0 }} 条迁移
                  </template>
                  <span v-if="upgrade?.migrations.single_head === false" style="color:var(--red)">
                    （检测到多个 head，请先合并迁移）
                  </span>
                </span>
              </div>
              <div class="backup-row">
                <span class="backup-label">最近成功备份</span>
                <span>
                  {{ backupLine(upgrade?.backup.latest) }}
                  <template v-if="upgrade?.backup.age_hours != null">
                    （{{ upgrade?.backup.age_hours }} 小时前）
                  </template>
                  <span v-if="upgrade?.backup.required" style="color:var(--red)"> · 需先备份</span>
                </span>
              </div>
              <div class="backup-row">
                <span class="backup-label">磁盘</span>
                <span>
                  剩余 {{ upgrade?.disk.free_mb ?? '—' }} MB / 保护阈值
                  {{ upgrade?.disk.min_free_mb ?? '—' }} MB
                  <span v-if="upgrade && !upgrade.disk.ok" style="color:var(--red)"> · 不足</span>
                </span>
              </div>
            </div>
            <div v-if="upgrade?.migrations.pending.length" class="backup-status">
              <div class="backup-row">
                <span class="backup-label">待执行迁移</span>
                <span>
                  {{ upgrade.migrations.pending
                    .slice(0, 10)
                    .map((p) => `${p.revision}${p.doc ? ' ' + p.doc : ''}`)
                    .join('；') }}
                </span>
              </div>
            </div>
            <div class="cfg-test">
              <button class="btn btn-sm" @click="loadUpgradeCheck" :disabled="upgradeBusy">
                刷新检查
              </button>
              <button
                class="btn btn-sm" @click="prepareUpgradeBackup"
                :disabled="upgradeBusy || upgrade?.enabled !== true"
              >
                {{ upgradeBusy ? '备份中…' : '执行升级前备份' }}
              </button>
              <span v-if="upgrade?.enabled !== true" class="cfg-hint">
                未启用（config.yaml upgrade.enabled=false）
              </span>
              <span v-if="upgradeMsg" style="color:var(--green);font-size:13px">{{ upgradeMsg }}</span>
            </div>

            <h3 class="cfg-h">升级步骤</h3>
            <ol class="upgrade-list">
              <li v-for="(s, i) in upgrade?.steps || []" :key="i">{{ s }}</li>
            </ol>
            <h3 class="cfg-h">回滚与恢复</h3>
            <ul class="upgrade-list">
              <li v-for="(s, i) in upgrade?.rollback || []" :key="i">{{ s }}</li>
            </ul>
          </section>

          <div class="cfg-foot">
            <button @click="save" class="btn btn-primary">保存</button>
            <span v-if="saved" style="color:var(--green);font-size:13px">已保存</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.cfg-card { padding: 24px; max-width: 900px; }
.cfg-layout { display: flex; gap: 20px; align-items: flex-start; }
.cfg-nav {
  width: 150px;
  flex: none;
  display: grid;
  gap: 4px;
  position: sticky;
  top: 12px;
}
.cfg-nav-item {
  padding: 8px 12px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-soft);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}
.cfg-nav-item:hover { background: var(--hover-bg); }
.cfg-nav-item.active {
  background: var(--accent-light);
  color: var(--accent);
  font-weight: 600;
  box-shadow: inset 2px 0 0 var(--accent);
}
.cfg-pane { flex: 1; min-width: 0; }
.upgrade-list {
  margin: 0 0 8px;
  padding-left: 20px;
  color: var(--ink-soft);
  font-size: 13px;
  line-height: 1.9;
}
.cfg-h { margin: 18px 0 4px; font-size: 14px; }
.cfg-h:first-child { margin-top: 0; }
.cfg-desc { margin: 0 0 12px; font-size: 12px; color: var(--ink-soft); }
.cfg-hint { margin: 4px 0 0; font-size: 12px; color: var(--ink-soft); }
.cfg-test { display: flex; align-items: center; gap: 10px; margin: 4px 0 8px; }
.cfg-check {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
}
.cfg-check input { width: auto; }
.backup-status {
  display: grid;
  gap: 6px;
  padding: 12px 14px;
  margin-bottom: 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--hover-bg);
  font-size: 13px;
}
.backup-row { display: flex; gap: 12px; }
.backup-label { flex: none; width: 88px; color: var(--ink-soft); }
.cfg-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--line);
}
@media (max-width: 1100px) {
  /* 侧栏抽屉化后内容区变宽，但 125% 缩放机器实际可视宽仍偏窄：导航改顶部横排 */
  .cfg-layout { flex-direction: column; gap: 12px; }
  .cfg-nav { width: 100%; display: flex; flex-wrap: wrap; position: static; gap: 6px; }
  .cfg-pane { width: 100%; }
  .cfg-card { padding: 16px; }
}
@media (max-height: 820px) {
  .cfg-card { padding: 16px 18px; }
  .cfg-h { margin-top: 12px; }
}
@media (max-width: 720px) {
  .cfg-layout { flex-direction: column; }
  .cfg-nav { width: 100%; display: flex; flex-wrap: wrap; position: static; }
}
</style>
