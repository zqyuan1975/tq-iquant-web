<script setup lang="ts">
import { ref, onMounted, reactive, computed } from 'vue'
import {
  getParamPerturbRuns, getParamPerturbRun, runParamPerturb, deleteParamPerturbRun,
  type PortfolioItem, type ParamPerturbRunItem, type ParamPerturbRequest, type PerturbRound,
  type PerturbParamBlock,
} from '../api'
import { fmtPct, fmtSignedPct, fmtRatio, DASH } from '../utils/format'
import { runStatusLabel } from '../utils/uiLabels'
import { useTdxGate } from '../composables/useTdxGate'
import { gatePauseText } from '../utils/tqGatePause'

const props = withDefaults(defineProps<{ portfolios?: PortfolioItem[] }>(), { portfolios: () => [] })
const emit = defineEmits<{ done: [] }>()

const DIRECTION_LABEL: Record<string, string> = { low: '下调', high: '上调' }
function directionLabel(d?: string | null): string {
  if (!d) return '—'
  return DIRECTION_LABEL[d] || d
}

const runs = ref<ParamPerturbRunItem[]>([])
const loading = ref(false)
const errMsg = ref('')
// 闸门暂停（实盘优先）是设计让路，不是失败：走中性提示
const gatePausedMsg = ref('')
const showForm = ref(false)
const detail = ref<ParamPerturbRunItem | null>(null)
// TQ 通道闸：参数扰动属 P2 后台重任务，交易时段后端直接拒绝 → 提前置灰
const { p2Blocked: tqP2Blocked, p2Reason: tqP2Reason } = useTdxGate()

function emptyForm(): ParamPerturbRequest {
  return {
    portfolio_strategy_id: props.portfolios[0]?.id ?? 0,
    name: '',
    start_date: '',
    end_date: '',
    perturb_pct: 0.1,
    dividend_mode: 'exact',
    evaluation_profile: 'absolute',
    // 回测退出模式（run 级，透传给每轮子回测）：默认 live，天数不预填
    exit_mode: 'live',
    time_stop_bars: undefined,
    // 成本口径（2026-12-24）：与单跑弹窗默认同档（三项显式开）并透传给基准轮与
    // 每轮扰动子回测，否则敏感度差值里会混进成本口径差异。
    fee_reserve_enabled: true,
    adaptive_slippage_enabled: true,
    volume_limit_enabled: true,
  }
}
const form = reactive<ParamPerturbRequest>(emptyForm())

// 与 WalkForwardPanel / Backtest.vue 同口径：envelope 业务错误读 message，
// 真实 HTTP 错误（如并发槽 409）读 response.data.detail，避免裸出 axios 英文文案。
function errText(e: unknown): string {
  const err = e as { response?: { data?: { message?: unknown; detail?: unknown } }; message?: string }
  const d = err?.response?.data
  if (typeof d?.message === 'string' && d.message) return d.message
  if (typeof d?.detail === 'string' && d.detail) return d.detail
  return err?.message || '请求失败'
}

async function load() {
  loading.value = true
  errMsg.value = ''
  try {
    runs.value = await getParamPerturbRuns()
  } catch (e) {
    errMsg.value = errText(e)
    runs.value = []
  } finally {
    loading.value = false
  }
}

function openForm() {
  Object.assign(form, emptyForm())
  showForm.value = true
}
defineExpose({ openForm })

const submitting = ref(false)

async function submit() {
  // 整轮同步执行且持全局回测并发槽：防重复点击（二次点击必 409）。
  if (submitting.value) return
  if (!form.portfolio_strategy_id) { alert('请选择组合'); return }
  if (!form.name.trim()) { alert('请填写名称'); return }
  if (!form.start_date || !form.end_date) { alert('请填写起止日期'); return }
  if (form.start_date > form.end_date) { alert('开始日期不能晚于结束日期'); return }
  if (!(form.perturb_pct > 0 && form.perturb_pct <= 0.5)) { alert('扰动幅度需在 (0, 0.5] 之间'); return }
  if ((form.exit_mode === 'signal' || form.exit_mode === 'hybrid')
      && !(Number(form.time_stop_bars) > 0)) {
    alert('signal/hybrid 必须填写最长持有交易日（正整数）'); return
  }
  submitting.value = true
  gatePausedMsg.value = ''
  try {
    const payload: ParamPerturbRequest = { ...form }
    if (form.exit_mode !== 'signal' && form.exit_mode !== 'hybrid') {
      delete payload.time_stop_bars
    } else {
      payload.time_stop_bars = Number(form.time_stop_bars)
    }
    const res = await runParamPerturb(payload)
    if (res.status === 'failed') {
      alert('执行失败：' + (res.error || ''))
    }
    showForm.value = false
    await load()
    emit('done')
  } catch (e) {
    const paused = gatePauseText(e)
    if (paused) gatePausedMsg.value = paused
    else alert(errText(e))
  } finally {
    submitting.value = false
  }
}

async function view(run: ParamPerturbRunItem) {
  try {
    detail.value = await getParamPerturbRun(run.id)
  } catch (e) {
    alert(errText(e))
  }
}

async function remove(run: ParamPerturbRunItem) {
  if (!confirm(`确认删除参数微扰「${run.name}」及其全部子回测记录？`)) return
  try {
    await deleteParamPerturbRun(run.id)
    if (detail.value?.id === run.id) detail.value = null
    await load()
  } catch (e) {
    alert(`删除失败：${errText(e)}`)
  }
}

function poolName(id: number): string {
  return props.portfolios.find((p) => p.id === id)?.name ?? `#${id}`
}

function roundPct(v: number | null): string { return v === null ? DASH : fmtPct(v) }

// 结果判读：与后端同源。后端 sensitivity = |年化变化| / 扰动幅度（每单位参数变化
// 带来的年化变化），most_sensitive 就是按它排序；对称扰动下 sensitivity × 2 × pct
// 恰好等于表中「高 − 低」差值，因此仍按 2pp / 5pp 判档，但排序与「最敏感参数」
// 以后端为准（含只有单方向可扰动的参数，其 delta_cagr 为 null）。
const readout = computed(() => {
  const summary = detail.value?.summary
  const pct = Number(detail.value?.perturb_pct) || 0
  const swingOf = (p: PerturbParamBlock): number | null => {
    if (p.sensitivity != null && pct > 0) return Math.abs(p.sensitivity) * 2 * pct
    return p.delta_cagr === null ? null : Math.abs(p.delta_cagr)
  }
  const blocks = (summary?.params ?? []).filter((p) => swingOf(p) !== null)
  const maxAbs = blocks.reduce((m, p) => Math.max(m, swingOf(p) as number), 0)
  const worst = blocks.find((p) => swingOf(p) === maxAbs) ?? null
  const mostSensitive = summary?.most_sensitive ?? worst?.param ?? null
  const baselineOk = summary?.baseline.status === 'completed'

  let level: 'good' | 'warn' | 'bad' = 'good'
  let verdict = '暂无可判读的参数（全部方向均不可扰动）'
  if (blocks.length) {
    if (maxAbs >= 0.05) {
      level = 'bad'
      verdict = `最敏感参数 ${mostSensitive} 年化摆动 ${fmtPct(maxAbs)}，超过 5pp：参数取值高度敏感，实盘前应固定该参数或缩小取值范围。`
    } else if (maxAbs >= 0.02) {
      level = 'warn'
      verdict = `最敏感参数 ${mostSensitive} 年化摆动 ${fmtPct(maxAbs)}（2~5pp）：有一定敏感性，建议优先用样本内外都稳定的取值为准。`
    } else {
      verdict = `所有参数年化摆动均小于 2pp（最大 ${fmtPct(maxAbs)}）：整体不敏感，参数稳健性较好。`
    }
  }
  if (summary && !baselineOk) {
    level = level === 'good' ? 'warn' : level
    verdict = '基准回测未成功，以下敏感性对比仅供参考。' + verdict
  }
  return { maxAbs, worst, mostSensitive, level, verdict, count: blocks.length }
})

onMounted(load)
</script>

<template>
  <div>
    <p class="hint" style="color:var(--ink-soft);font-size:12px;margin:0 0 12px 0">
      参数敏感度：对每个数值参数按「扰动幅度」在基准值上下各做一次微扰并重跑回测，与基准成绩对比。
      参数小幅变动就导致年化大幅变化的，是最需要固定或谨慎调参的地方（也是过拟合的高发点）；
      年化摆动越小，策略对该参数越不挑取值。
    </p>

    <div v-if="errMsg" class="card" style="padding:12px;color:var(--red);margin-bottom:12px">{{ errMsg }}</div>

    <div v-if="loading" class="card" style="padding:12px"><p>加载中…</p></div>
    <div v-else-if="errMsg" class="card"><div class="empty-state">
      <p>记录加载失败（上方为接口错误），不是「暂无记录」；可稍后重试</p></div></div>
    <div v-else-if="runs.length === 0" class="card"><div class="empty-state"><p>暂无参数敏感度记录</p></div></div>
    <div v-else class="card table-wrap">
      <table>
        <thead>
          <tr><th>ID</th><th>名称</th><th>组合</th><th>区间</th><th>扰动幅度</th><th>最敏感参数</th><th>状态</th><th>操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in runs" :key="r.id">
            <td style="color:var(--ink-faint)">#{{ r.id }}</td>
            <td>{{ r.name }}</td>
            <td>{{ poolName(r.portfolio_strategy_id) }}</td>
            <td style="color:var(--ink-soft);font-size:12px">{{ r.start_date }} ~ {{ r.end_date }}</td>
            <td>{{ r.perturb_pct === null ? DASH : fmtPct(r.perturb_pct) }}</td>
            <td>{{ r.summary?.most_sensitive || DASH }}</td>
            <td><span class="badge" :class="r.status === 'completed' ? 'badge-green' : r.status === 'running' ? 'badge-blue' : 'badge-gray'">{{ runStatusLabel(r.status) }}</span></td>
            <td style="white-space:nowrap">
              <button @click="view(r)" class="btn btn-sm btn-primary">查看</button>
              <button @click="remove(r)" class="btn btn-sm btn-danger" :disabled="r.status === 'running'">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 详情 -->
    <div v-if="detail" class="card" style="margin-top:16px;padding:16px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
        <h3 style="margin:0">{{ detail.name }} · 敏感性详情</h3>
        <button @click="detail = null" class="btn btn-sm">关闭</button>
      </div>
      <div v-if="detail.error_message" style="color:var(--red);margin-bottom:8px">{{ detail.error_message }}</div>

      <template v-if="detail.summary">
        <div style="background:var(--card-bg);border:1px solid var(--border);border-left:3px solid var(--ink-faint);border-radius:6px;padding:10px 12px;margin-bottom:12px"
             :style="{ borderLeftColor: readout.level === 'good' ? 'var(--green)' : readout.level === 'bad' ? 'var(--red)' : 'var(--gold)' }">
          <div style="font-weight:600;font-size:13px;margin-bottom:4px">结果判读</div>
          <p style="margin:0 0 8px 0;font-size:12px;line-height:1.6">{{ readout.verdict }}</p>
          <div style="display:flex;flex-wrap:wrap;gap:14px;font-size:12px;color:var(--ink-soft);margin-bottom:8px">
            <span>可判读参数 <b style="color:var(--ink)">{{ readout.count }} 个</b></span>
            <span>最大年化摆动 <b style="color:var(--ink)">{{ fmtPct(readout.maxAbs) }}</b></span>
            <span>最敏感参数 <b style="color:var(--ink)">{{ readout.mostSensitive ?? DASH }}</b></span>
          </div>
          <ul style="margin:0;padding-left:16px;font-size:12px;line-height:1.7;color:var(--ink-soft)">
            <li><b>基准行</b>：用原始参数跑出的成绩，是所有对比的参照线。</li>
            <li><b>低 / 高方向年化</b>：参数下调、上调后各自的年化；与基准差异越大，该参数越关键。</li>
            <li><b>年化收益差值（高 − 低）</b>：对称扰动下 = 低/高两端的年化差，绝对值越大越敏感。</li>
            <li><b>敏感度</b>：后端口径 = 年化变化 ÷ 扰动幅度（每单位参数变化的年化变化），
              判读与「最敏感」按它排序；单方向可扰动的参数也计入。</li>
            <li><b>年化摆动</b>：把敏感度按本次扰动幅度折算成 ±扰动下的摆动，判定档位 2pp / 5pp。</li>
            <li><b>不可扰动</b>：该方向无法有效扰动（值为 0 或特殊值 -1），不代表参数不重要。</li>
          </ul>
        </div>

        <h4 style="margin:4px 0">基准</h4>
        <div class="table-wrap" style="margin-bottom:16px">
          <table>
            <thead>
              <tr><th>年化</th><th>总收益</th><th>最大回撤</th><th>胜率</th><th>盈亏比</th><th>夏普</th><th>交易数</th><th>状态</th></tr>
            </thead>
            <tbody>
              <tr>
                <td>{{ roundPct(detail.summary.baseline.annual_return) }}</td>
                <td>{{ roundPct(detail.summary.baseline.total_return) }}</td>
                <td>{{ roundPct(detail.summary.baseline.max_drawdown) }}</td>
                <td>{{ detail.summary.baseline.win_rate === null ? DASH : fmtPct(detail.summary.baseline.win_rate) }}</td>
                <td>{{ fmtRatio(detail.summary.baseline.profit_factor) }}</td>
                <td>{{ fmtRatio(detail.summary.baseline.sharpe_ratio) }}</td>
                <td>{{ detail.summary.baseline.total_trades ?? DASH }}</td>
                <td>{{ detail.summary.baseline.status ? runStatusLabel(detail.summary.baseline.status) : DASH }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <h4 style="margin:4px 0">参数敏感性（年化收益差值 = 高方向 − 低方向；敏感度 = 年化变化 ÷ 扰动幅度）</h4>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>参数</th><th>低方向年化</th><th>高方向年化</th><th>年化收益差值（高−低）</th><th>敏感度（每单位扰动）</th><th>最敏感</th></tr>
            </thead>
            <tbody>
              <tr v-for="p in detail.summary.params" :key="p.param">
                <td>{{ p.param }}<span v-if="p.asymmetric" style="font-size:11px;color:var(--ink-faint);margin-left:6px">单方向</span></td>
                <td>{{ p.low ? roundPct(p.low.annual_return) : '不可扰动' }}</td>
                <td>{{ p.high ? roundPct(p.high.annual_return) : '不可扰动' }}</td>
                <td>{{ p.delta_cagr === null ? DASH : fmtSignedPct(p.delta_cagr) }}</td>
                <td>{{ p.sensitivity === null ? DASH : fmtPct(p.sensitivity) }}</td>
                <td><span v-if="p.param === detail.summary.most_sensitive" class="badge badge-gold">★ 最敏感</span></td>
              </tr>
            </tbody>
          </table>
        </div>

        <template v-if="detail.summary.rounds.some((r: PerturbRound) => r.error)">
          <h4 style="margin:16px 0 4px 0;color:var(--red)">错误轮次</h4>
          <div class="table-wrap">
            <table>
              <thead><tr><th>参数</th><th>方向</th><th>系数</th><th>错误</th></tr></thead>
              <tbody>
                <tr v-for="(r, i) in detail.summary.rounds.filter((x: PerturbRound) => x.error)" :key="i" class="row-error">
                  <td>{{ r.param }}</td>
                  <td>{{ directionLabel(r.direction) }}</td>
                  <td>{{ fmtRatio(r.factor) }}</td>
                  <td style="color:var(--red)">{{ r.error }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
      </template>
    </div>

    <!-- 发起 Modal -->
    <div v-if="showForm" class="modal-overlay modal-lg" @click.self="showForm = false">
      <div class="modal-content">
        <h3>发起参数敏感度</h3>
        <div class="modal-body">
          <div class="form-group">
            <label class="group-label">基本信息</label>
            <div class="field-grid">
              <div class="field-row field-span-2">
                <span class="field-label">组合</span>
                <select v-model.number="form.portfolio_strategy_id">
                  <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option>
                </select>
              </div>
              <div class="field-row"><span class="field-label">名称</span><input v-model="form.name" placeholder="如 PP-A" /></div>
              <div class="field-row">
                <span class="field-label">评估口径</span>
                <select v-model="form.evaluation_profile">
                  <option value="absolute">绝对</option><option value="relative">相对</option>
                </select>
              </div>
              <div class="field-row"><span class="field-label">开始日期</span><input type="date" v-model="form.start_date" /></div>
              <div class="field-row"><span class="field-label">结束日期</span><input type="date" v-model="form.end_date" /></div>
              <div class="field-row"><span class="field-label">扰动幅度</span><input type="number" step="0.01" min="0.01" max="0.5" v-model.number="form.perturb_pct" /><span class="field-suffix">（0~0.5）</span></div>
              <div class="field-row">
                <span class="field-label">复权模式</span>
                <select v-model="form.dividend_mode">
                  <option value="front">前复权</option><option value="back">后复权</option><option value="dual">前复权+后复权记账（推荐）</option><option value="exact">不复权+显式公司行为（对账基准，默认）</option>
                </select>
              </div>
              <div class="field-row">
                <span class="field-label">退出模式</span>
                <select v-model="form.exit_mode" data-field="pp_exit_mode">
                  <option value="live">live 完整风控（与实盘一致，默认）</option>
                  <option value="signal">signal 关风控固定持有</option>
                  <option value="trailing">trailing 仅移动止损</option>
                  <option value="hybrid">hybrid 完整风控 + 时间止损</option>
                </select>
              </div>
              <div class="field-row" v-if="form.exit_mode === 'signal' || form.exit_mode === 'hybrid'">
                <span class="field-label">最长持有交易日</span>
                <input type="number" min="1" max="1000" v-model.number="form.time_stop_bars"
                       placeholder="交易日" data-field="pp_time_stop_bars" />
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.fee_reserve_enabled"
                         data-field="pp_fee_reserve_enabled" />
                  <span class="field-hint">成本口径：费用预留（与单跑弹窗默认同档，基准轮与扰动轮同口径）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.adaptive_slippage_enabled"
                         data-field="pp_adaptive_slippage_enabled" />
                  <span class="field-hint">成本口径：自适应滑点（同上；冲击系数/占比留空=跟随组合）</span>
                </label>
              </div>
              <div class="field-row field-span-2">
                <span class="field-label"></span>
                <label class="switch-row">
                  <input type="checkbox" v-model="form.volume_limit_enabled"
                         data-field="pp_volume_limit_enabled" />
                  <span class="field-hint">成本口径：成交量约束（同上；占比留空=跟随组合）</span>
                </label>
              </div>
            </div>
          </div>
        </div>
        <div v-if="tqP2Blocked" class="tq-gate-notice">{{ tqP2Reason }}</div>
        <div v-if="gatePausedMsg" class="tq-gate-notice">{{ gatePausedMsg }}</div>
        <div class="modal-actions">
          <button @click="submit" class="btn btn-primary" :disabled="submitting || tqP2Blocked"
                  :title="tqP2Blocked ? tqP2Reason : ''">
            {{ submitting ? '执行中…' : (tqP2Blocked ? '实盘优先，暂不可执行' : '确认') }}
          </button>
          <button @click="showForm = false" class="btn" :disabled="submitting">取消</button>
        </div>
      </div>
    </div>
  </div>
</template>
