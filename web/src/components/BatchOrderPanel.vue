<!--
  独立批量报单（平台全自动算量）：用户只给代码清单 + 计划使用资金，
  平台自动取现价、按会话绑定策略自动算股数、生成与 batch_signal.txt 完全同格式的
  GBK/CRLF/7列+行尾TAB 样本，走既有外部信号导入链与 batch_auto「全部发送」。
  不写信号源本、不填股数、不绕过任何交易闸门。
-->
<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  getBatchOrderBudget, setBatchOrderBudget, previewBatchOrder,
  submitBatchOrder, getClearHalt, resumeClearHalt,
  downloadBatchOrderSample, getCounterPositionSync,
  getIndexPools, getIndexPoolStocks, liquidateAllSessions,
  type BatchOrderPreview, type ClearHaltState,
} from '../api/index'

const props = defineProps<{
  sessionId: number | null
  sessions: any[]
}>()

const budgetInput = ref('')
const savedBudget = ref<number | null>(null)
const budgetBusy = ref(false)
const codesText = ref('')
const formulaName = ref('')
const pools = ref<Array<{ id: number; name: string; code?: string }>>([])
const poolId = ref<number | null>(null)
const poolCount = ref(50)
const poolBusy = ref(false)
const preview = ref<BatchOrderPreview | null>(null)
const previewBusy = ref(false)
const error = ref('')
const notice = ref('')
const submitting = ref(false)
const importResult = ref<Record<string, any> | null>(null)
const sync = ref<Record<string, any> | null>(null)
const clearBusy = ref(false)
const clearHalt = ref<ClearHaltState | null>(null)
const clearHaltBusy = ref(false)
const previewSnapshot = ref('')
const nowEpoch = ref(Date.now() / 1000)
let timer: ReturnType<typeof setInterval> | null = null

const currentSession = computed(() =>
  (props.sessions || []).find((s: any) => Number(s.id) === Number(props.sessionId)))
const running = computed(() =>
  String(currentSession.value?.status || '') === 'running')
const halted = computed(() => Boolean(clearHalt.value?.halted))
const previewRows = computed(() =>
  (preview.value?.rows || []).filter(r => r.status !== 'blank' && r.status !== 'header'))
const currentInputSnapshot = computed(() =>
  `${codesText.value.trim()}|${formulaName.value.trim()}|${String(budgetInput.value).trim()}`)
const previewDirty = computed(() =>
  Boolean(preview.value) && previewSnapshot.value !== currentInputSnapshot.value)
const remainingSeconds = computed(() => {
  if (!preview.value?.generated_epoch) return null
  const ttl = Number(preview.value.freshness_seconds) || 300
  return Math.max(0, Math.ceil(Number(preview.value.generated_epoch) + ttl - nowEpoch.value))
})
const previewExpired = computed(() =>
  remainingSeconds.value != null && remainingSeconds.value <= 0)

async function refreshBudget() {
  if (props.sessionId == null) return
  try {
    const r = await getBatchOrderBudget(Number(props.sessionId))
    savedBudget.value = r?.planned_capital ?? null
    budgetInput.value = savedBudget.value == null ? '' : String(savedBudget.value)
  } catch { /* 预算读取失败不阻断页面 */ }
}

async function refreshSync() {
  if (props.sessionId == null) return
  try { sync.value = await getCounterPositionSync(Number(props.sessionId)) }
  catch { sync.value = null }
}

async function refreshClearHalt() {
  if (props.sessionId == null) return
  try { clearHalt.value = await getClearHalt(Number(props.sessionId)) }
  catch { clearHalt.value = null }
}

async function resumeHalt() {
  if (props.sessionId == null) return
  clearHaltBusy.value = true
  error.value = ''
  try {
    clearHalt.value = await resumeClearHalt(
      Number(props.sessionId), '批量报单面板手动解除')
    notice.value = '已解除清仓联动停买：外部信号源与买入已恢复'
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
  } finally {
    clearHaltBusy.value = false
  }
}

async function refreshPools() {
  try { pools.value = (await getIndexPools()) || [] }
  catch { pools.value = [] }
}

watch(() => props.sessionId, () => {
  preview.value = null
  importResult.value = null
  error.value = ''
  notice.value = ''
  void refreshBudget()
  void refreshSync()
  void refreshClearHalt()
})

async function saveBudget() {
  if (props.sessionId == null) return
  const raw = String(budgetInput.value ?? '').trim()
  if (raw && !(Number(raw) > 0)) {
    error.value = '计划使用资金须为大于 0 的数字；留空则恢复按组合净值全额算量'
    return
  }
  budgetBusy.value = true
  error.value = ''
  try {
    const r = await setBatchOrderBudget(
      Number(props.sessionId), raw ? Number(raw) : null)
    savedBudget.value = r?.planned_capital ?? null
    budgetInput.value = savedBudget.value == null ? '' : String(savedBudget.value)
    notice.value = savedBudget.value == null
      ? '已恢复按组合净值全额自动算量'
      : `计划使用资金已设为 ${Number(savedBudget.value).toLocaleString('zh-CN')} 元，预览与真实下单同口径`
    if (preview.value) await doPreview()
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
  } finally {
    budgetBusy.value = false
  }
}

async function fillFromPool() {
  if (poolId.value == null) return
  poolBusy.value = true
  error.value = ''
  try {
    const rows = (await getIndexPoolStocks(Number(poolId.value))) || []
    const codes = rows.slice(0, Math.max(1, Math.min(200, Number(poolCount.value) || 50)))
      .map((r: any) => String(r.code || r.stock_code || '').replace(/\.(SH|SZ|BJ)$/i, ''))
      .filter((c: string) => /^\d{6}$/.test(c))
    codesText.value = codes.join('\n')
    notice.value = `已从指数池填入 ${codes.length} 只代码，点「生成预览」自动取价并算股数`
    preview.value = null
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
  } finally {
    poolBusy.value = false
  }
}

async function doPreview() {
  if (props.sessionId == null) return
  previewBusy.value = true
  error.value = ''
  notice.value = ''
  importResult.value = null
  try {
    preview.value = await previewBatchOrder(
      Number(props.sessionId), codesText.value, formulaName.value || undefined)
    previewSnapshot.value = currentInputSnapshot.value
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
    preview.value = null
    previewSnapshot.value = ''
  } finally {
    previewBusy.value = false
  }
}

async function doSubmit() {
  if (props.sessionId == null || !preview.value?.content) return
  const okRows = preview.value.summary?.ok || 0
  if (!okRows) { error.value = '预览中没有可导入行，未提交'; return }
  if (halted.value) {
    error.value = '一键清仓联动停买中：请先解除停买后再报单'
    return
  }
  const recalcHint = previewExpired.value
    ? '\n（预览已超过时效，提交瞬间会自动重新取现价与算股数）'
    : previewDirty.value
      ? '\n（代码/公式/计划资金已变更，提交瞬间会自动重新取现价与算股数）'
      : ''
  if (!window.confirm(
    `确认按平台自动计算的股数提交 ${okRows} 笔买入？\n`
    + `预计金额 ${Number(preview.value.summary.estimated_amount).toLocaleString('zh-CN')} 元。\n`
    + `提交后仍走资金/槽位/审批/在途/T+1 等全部闸门，通达信 batch_auto 将点一次「全部发送」。`
    + recalcHint
  )) return
  submitting.value = true
  error.value = ''
  notice.value = ''
  try {
    const previousPrices: Record<string, number> = {}
    for (const r of previewRows.value) {
      if (r.code && r.price != null) previousPrices[r.code] = Number(r.price)
    }
    const res = await submitBatchOrder(Number(props.sessionId), {
      codes: codesText.value,
      ...(formulaName.value.trim() ? { formula_name: formulaName.value.trim() } : {}),
      previous_prices: previousPrices,
    })
    importResult.value = res.import || null
    if (res.preview) {
      preview.value = res.preview
      previewSnapshot.value = currentInputSnapshot.value
    }
    const changes = res.price_changes || []
    const changeNote = changes.length
      ? `；已按提交瞬间现价重算（${changes.length} 只价格变动：`
        + changes.slice(0, 3).map(c => `${c.code} ${Number(c.old_price).toFixed(2)}→${Number(c.new_price).toFixed(2)}`).join('、')
        + (changes.length > 3 ? ' 等' : '') + '）'
      : '；已按提交瞬间现价重算（价格无变化）'
    notice.value = `已提交 ${importResult.value?.summary?.ok || 0} 行进入交易链路${changeNote}，请在「委托」页签核对`
    await refreshSync()
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
  } finally {
    submitting.value = false
  }
}

async function doExport() {
  if (props.sessionId == null || !preview.value?.content) return
  try {
    const name = await downloadBatchOrderSample(
      Number(props.sessionId), preview.value.content)
    notice.value = `已导出同格式样本 ${name}（GBK / CRLF / 7列+行尾TAB，未覆盖源本）`
  } catch (e: any) {
    error.value = e?.message || String(e)
  }
}

async function copyText() {
  if (!preview.value?.content) return
  try {
    await navigator.clipboard.writeText(preview.value.content)
    notice.value = '已复制 7 列信号文本到剪贴板'
  } catch {
    error.value = '浏览器未授权剪贴板，请改用「下载同格式样本」'
  }
}

async function doClear() {
  if (props.sessionId == null) return
  if (!window.confirm(
    '确认对当前会话执行一键清仓（按柜台可卖量）？将向柜台提交卖单，'
    + '并联动停止外部信号源与全部买入；下次报单前需点「解除停买」。')) return
  clearBusy.value = true
  error.value = ''
  try {
    const r = await liquidateAllSessions(
      'LIQUIDATE', '批量报单测试收尾', 'web', 'counter_available', false,
      [Number(props.sessionId)])
    const mine = (r?.results || []).find(
      (x: any) => Number(x.session_id) === Number(props.sessionId)) || ({} as any)
    notice.value = mine.error
      ? `一键清仓未下发：${mine.error}`
      : `一键清仓已下发：提交 ${mine.submitted ?? '—'} 笔，跳过 ${mine.skipped ?? '—'} 笔；`
        + '已联动停止外部信号源与买入，再次报单前请先点「解除停买」'
    await refreshSync()
    await refreshClearHalt()
  } catch (e: any) {
    error.value = e?.response?.data?.message || String(e)
  } finally {
    clearBusy.value = false
  }
}

function fmtNum(v: any): string {
  return v == null || v === '' ? '—' : Number(v).toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

onMounted(() => {
  void refreshBudget()
  void refreshSync()
  void refreshClearHalt()
  void refreshPools()
  let ticks = 0
  timer = setInterval(() => {
    nowEpoch.value = Date.now() / 1000
    if (++ticks % 10 === 0) void refreshSync()
    if (ticks % 30 === 0) void refreshClearHalt()
  }, 1000)
})
onUnmounted(() => { if (timer) clearInterval(timer) })
</script>

<template>
  <div class="card" data-test="batch-order-panel" style="padding:14px 16px">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
      <div>
        <strong>独立批量报单</strong>
        <span style="color:var(--ink-soft);font-size:12px;margin-left:10px">
          只填代码清单与计划使用资金；平台自动取现价、按策略自动算股数，不覆盖 batch_signal.txt 源本
        </span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <span :class="running ? 'badge-green' : 'badge-gray'" data-test="batch-running">
          {{ running ? '会话运行中' : '会话未运行（仅可预览预算）' }}
        </span>
        <span v-if="halted" class="badge badge-red" data-test="batch-clear-halt"
              :title="clearHalt?.reason || ''">清仓联动停买中（信号源已停）</span>
        <button v-if="halted" class="btn btn-sm" data-test="batch-resume-halt"
                :disabled="clearHaltBusy" @click="resumeHalt">
          {{ clearHaltBusy ? '解除中…' : '解除停买并恢复信号源' }}</button>
      </div>
    </div>

    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:12px;padding:10px 12px;background:var(--bg-soft);border-radius:6px">
      <label style="font-size:13px;font-weight:600">计划使用资金（元）</label>
      <input v-model="budgetInput" data-test="batch-budget" type="number" min="1" step="1000"
             placeholder="留空=按组合净值全额" style="width:190px;padding:5px 8px" />
      <button class="btn btn-sm" data-test="batch-save-budget" :disabled="budgetBusy || sessionId == null"
              @click="saveBudget">{{ budgetBusy ? '保存中…' : '保存计划资金' }}</button>
      <span style="font-size:12px;color:var(--ink-soft)">
        当前：{{ savedBudget == null ? '未设置（全额自动算量）' : fmtNum(savedBudget) + ' 元' }}
        · 作为算量基数，预览与真实下单同口径
      </span>
    </div>

    <div style="margin-top:14px">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px">
        <label style="font-size:13px;font-weight:600">代码清单（每行一个 6 位代码，或逗号分隔）</label>
        <select v-model="poolId" style="padding:4px 6px" data-test="batch-pool">
          <option :value="null">从指数池快填…</option>
          <option v-for="p in pools" :key="p.id" :value="p.id">{{ p.name || p.code || p.id }}</option>
        </select>
        <input v-model.number="poolCount" type="number" min="1" max="200" style="width:74px;padding:4px 6px" title="取前 N 只" />
        <button class="btn btn-sm" :disabled="poolId == null || poolBusy" @click="fillFromPool">
          {{ poolBusy ? '读取中…' : '填入前 N 只' }}</button>
        <input v-model="formulaName" placeholder="公式名（留空用绑定公式）"
               style="width:210px;padding:4px 8px" data-test="batch-formula" />
      </div>
      <textarea v-model="codesText" data-test="batch-codes" rows="5"
                placeholder="000009&#10;000021&#10;600841"
                style="width:100%;box-sizing:border-box;padding:8px;font-family:monospace;font-size:12px"></textarea>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
        <button class="btn btn-sm btn-primary" data-test="batch-preview"
                :disabled="previewBusy || sessionId == null || !codesText.trim()"
                @click="doPreview">{{ previewBusy ? '取价算量中…' : '生成预览（自动取价 + 自动算股数）' }}</button>
        <button class="btn btn-sm btn-primary" data-test="batch-submit"
                :disabled="submitting || !preview?.content || !running || halted"
                @click="doSubmit">{{ submitting ? '重算并提交中…'
                  : (previewExpired || previewDirty ? '重算并一键报单' : '一键报单（走批量发送）') }}</button>
        <button class="btn btn-sm" data-test="batch-export"
                :disabled="!preview?.content" @click="doExport">下载同格式样本</button>
        <button class="btn btn-sm" :disabled="!preview?.content" @click="copyText">复制文本</button>
      </div>
    </div>

    <div v-if="error" class="rs-alert rs-alert--err" data-test="batch-error" style="margin-top:10px">{{ error }}</div>
    <div v-if="notice" class="rs-alert rs-alert--ok" data-test="batch-notice" style="margin-top:10px">{{ notice }}</div>

    <div v-if="preview" style="margin-top:14px" data-test="batch-preview-result">
      <div style="font-size:12px;color:var(--ink-soft);margin-bottom:6px">
        公式：<b>{{ preview.formula_name }}</b>
        · 计划资金：{{ preview.planned_capital == null ? '未设置' : fmtNum(preview.planned_capital) + ' 元' }}
        · 代码 {{ preview.summary.code_count }} 只 / 取价成功 {{ preview.summary.priced }} 只
        · 可导入 {{ preview.summary.ok }} 行
        · 预计合计 <b>{{ fmtNum(preview.summary.estimated_amount) }} 元</b>
        · 单笔最大 {{ fmtNum(preview.summary.max_single_amount) }} 元
        <span data-test="batch-freshness">
          · 预览时效：{{ previewExpired ? '已过期（提交时自动重算）'
            : remainingSeconds == null ? '—' : '剩余 ' + remainingSeconds + 's' }}
          <template v-if="previewDirty"> · 代码/公式/资金已变更，提交时自动重算</template>
        </span>
        <span v-if="preview.price_failed.length"> · 取价失败：{{ preview.price_failed.join('、') }}</span>
        <span v-if="preview.budget_skipped.length"> · 超计划资金跳过：{{ preview.budget_skipped.join('、') }}</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>代码</th><th>名称</th><th>现价</th><th>预计股数</th><th>预计金额</th><th>名额</th><th>状态</th><th>说明</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in previewRows" :key="r.code + (r.signal_time || '')">
              <td>{{ r.code }}</td>
              <td>{{ r.name || '—' }}</td>
              <td>{{ fmtNum(r.price) }}</td>
              <td>{{ r.sizing?.[0]?.buy_quantity ?? '—' }}</td>
              <td>{{ fmtNum(r.sizing?.[0]?.buy_amount) }}</td>
              <td>{{ r.sizing?.[0]?.positions_used ?? '—' }}/{{ r.sizing?.[0]?.max_positions ?? '—' }}</td>
              <td>{{ r.status }}</td>
              <td style="font-size:12px;color:var(--ink-soft)">
                {{ r.sizing?.[0]?.note || r.reason || '—' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div style="font-size:12px;color:var(--ink-soft);margin-top:6px">
        样本格式与 D:\tq_test\batch_signal.txt 一致：GBK / CRLF / 7 列（代码、名称、时间、价格、涨跌幅、展示手数、公式名）+ 行尾 TAB；
        展示手数不参与交易，股数全部由平台按计划使用资金与策略参数自动计算。
      </div>
    </div>

    <div v-if="importResult" style="margin-top:12px;font-size:12px" data-test="batch-import-result">
      导入结果：共 {{ importResult.summary?.total }} 行，进入链路 {{ importResult.summary?.ok }} 行，拒绝 {{ importResult.summary?.rejected }} 行；
      <span v-if="importResult.risk_notice">{{ importResult.risk_notice }}</span>
    </div>

    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:14px;padding-top:10px;border-top:1px solid var(--line)">
      <span style="font-size:12px;color:var(--ink-soft)">
        柜台持仓对照：真实 {{ sync?.real_count ?? '—' }} 只 / 虚拟 {{ sync?.virtual_count ?? '—' }} 只 /
        差异 {{ sync?.diff_count ?? '—' }} 只
      </span>
      <button class="btn btn-sm" @click="refreshSync">刷新对照</button>
      <button class="btn btn-sm" data-test="batch-clear" :disabled="clearBusy || !running"
              @click="doClear">{{ clearBusy ? '清仓中…' : '一键清仓（联动停买，柜台可卖量）' }}</button>
    </div>
  </div>
</template>
