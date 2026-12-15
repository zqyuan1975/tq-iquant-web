<script setup lang="ts">
/**
 * 复盘第七节「持仓信号监控」——当前缠论接入账户的真实持仓（结构化渲染）。
 *
 * 数据来自 `GET /api/chan/holdings/account`：
 *   - 持仓 = 柜台只读探测（当前接入账户）+ 缠论已成交命令单，**不再读** vendored
 *     `state/portfolio.json`，也不读平台实盘会话持仓快照；
 *   - 来源分「缠论命令单成交」与「外部持仓（账户原有）」；
 *   - 外部持仓未授权只展示、不执行止盈止损；授权后进入缠论实盘风控，可随时撤回。
 * 本组件纯展示 + 授权表单，取数与提交由父组件负责（避免重复请求）。
 */
import { ref } from 'vue'
import type { ChanAcctHoldingsView } from '../api/chan'

const props = defineProps<{
  data: ChanAcctHoldingsView | null
  loading?: boolean
  error?: string
  /** 正在提交授权/撤回的代码（行内按钮禁用） */
  busyCode?: string
}>()

const emit = defineEmits<{
  (e: 'refresh'): void
  (e: 'authorize', payload: { code: string; enabled: boolean; operator: string; reason: string }): void
}>()

const scopeTarget = ref<{ code: string; enabled: boolean } | null>(null)
const operator = ref('')
const reason = ref('')
const formError = ref('')

function openScope(code: string, enabled: boolean) {
  scopeTarget.value = { code, enabled }
  formError.value = ''
}

function submitScope() {
  const t = scopeTarget.value
  if (!t) return
  const op = operator.value.trim()
  const rs = reason.value.trim()
  if (op.length < 2 || op.length > 40) {
    formError.value = '操作人需 2–40 字'
    return
  }
  if (rs.length < 2 || rs.length > 200) {
    formError.value = '原因需 2–200 字'
    return
  }
  emit('authorize', { code: t.code, enabled: t.enabled, operator: op, reason: rs })
  scopeTarget.value = null
}

function fmtPct(v: number | null | undefined) {
  if (v === null || v === undefined) return '—'
  return `${(v * 100).toFixed(2)}%`
}

function fmtPrice(v: number | null | undefined, digits = 2) {
  if (v === null || v === undefined) return '—'
  return v.toFixed(digits)
}

function pnlClass(v: number | null | undefined) {
  if (v === null || v === undefined) return ''
  return v >= 0 ? 'up' : 'down'
}

const ACCOUNT_ENGINE_LABEL: Record<string, string> = {
  iquant: 'QMT 通道', qmt: 'QMT 通道', goldminer: '掘金量化', gm: '掘金量化', tdx_tq: '通达信 TQ', tdx: '通达信 TQ', ths_ui: '同花顺 UI', ths: '同花顺',
}
const ACCOUNT_MODE_LABEL: Record<string, string> = {
  live: '实盘', simulation: '仿真', archive: '归档', readonly: '只读', read_only: '只读',
}
function accountEngineLabel(v?: string | null): string {
  if (!v) return '—'
  return ACCOUNT_ENGINE_LABEL[v] || v
}
function accountModeLabel(v?: string | null): string {
  if (!v) return '—'
  return ACCOUNT_MODE_LABEL[v] || v
}
const STAGE_TEXT: Record<number, string> = {
  0: '未减仓', 1: '已减50%', 2: '已再减30%（余仓移动）', 3: '余仓移动',
}
</script>

<template>
  <div data-test="acct-holdings">
    <div v-if="loading && !data" class="empty-state">持仓读取中（只读探测当前接入账户）…</div>
    <div v-else-if="error" class="chan-msg chan-msg-error">{{ error }}</div>
    <template v-else-if="data">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px">
        <span class="status-chip" data-test="acct-label">
          接入账户 {{ data.account?.label || '未知' }}（{{ accountEngineLabel(data.account?.engine) }}/{{ accountModeLabel(data.account?.mode) }}）
        </span>
        <span class="status-chip" data-test="acct-snapshot">
          <span class="status-dot" :class="data.snapshot?.ok ? 'online' : 'offline'" />
          快照 {{ data.snapshot?.ok ? (data.snapshot?.at || '—') : '读取失败' }}
          <template v-if="data.snapshot?.age_seconds !== null && data.snapshot?.age_seconds !== undefined">
            （{{ Math.round(Number(data.snapshot?.age_seconds)) }} 秒前）
          </template>
        </span>
        <span class="status-chip">来源：{{ data.source }}</span>
        <span v-if="data.account?.platform_scope?.label" class="status-chip"
              :title="String(data.account?.platform_scope?.consequence || '')">
          平台账户：{{ data.account?.platform_scope?.label }}
        </span>
        <span class="status-chip">持仓 {{ data.summary.n_positions }} 只
          （缠论 {{ data.summary.n_chan }} / 外部 {{ data.summary.n_external }}）
        </span>
        <span style="flex:1" />
        <button class="btn btn-sm" data-test="acct-refresh" :disabled="loading" @click="emit('refresh')">
          {{ loading ? '刷新中…' : '↻ 刷新账户持仓' }}
        </button>
      </div>

      <div v-if="data.note" class="chan-msg" data-test="acct-note"
           :class="data.snapshot?.ok ? '' : 'chan-msg-error'">{{ data.note }}</div>
      <div v-for="(w, i) in data.warnings" :key="'w' + i" class="chan-msg chan-msg-error"
           style="margin-top:4px">{{ w }}</div>

      <div v-if="data.positions.length" class="md-table-wrap" style="margin-top:8px">
        <table class="data-table" style="width:100%;font-size:12.5px" data-test="acct-table">
          <thead><tr>
            <th style="width:130px">代码 / 名称</th>
            <th style="width:120px">来源</th>
            <th class="num">持仓</th>
            <th class="num">可用</th>
            <th class="num">成本</th>
            <th class="num">现价</th>
            <th class="num">浮动盈亏</th>
            <th class="num">峰值</th>
            <th style="width:110px">档位</th>
            <th class="num">移动止盈线</th>
            <th style="width:150px">信号 / 操作</th>
            <th style="width:170px">风控授权</th>
          </tr></thead>
          <tbody>
            <tr v-for="p in data.positions" :key="p.code" :data-test="'acct-row-' + p.code">
              <td>{{ p.code }} {{ p.name || '' }}</td>
              <td>
                <span class="status-chip" :style="{ color: p.source === 'chan' ? 'var(--green)' : 'var(--gold)' }">
                  {{ p.source === 'chan' ? '缠论' : '外部' }}
                </span>
                <div class="form-hint" style="margin:2px 0 0">{{ p.source_text }}</div>
              </td>
              <td class="num">{{ p.quantity }}</td>
              <td class="num">{{ p.available ?? '—' }}</td>
              <td class="num">{{ fmtPrice(p.cost) }}</td>
              <td class="num">{{ fmtPrice(p.price) }}</td>
              <td class="num pnl" :class="pnlClass(p.pnl_pct)">{{ fmtPct(p.pnl_pct) }}</td>
              <td class="num" :title="p.peak_basis">{{ fmtPrice(p.peak) }}</td>
              <td><span class="tp-stage" :class="{ 'tp-stage--moved': p.tp_stage >= 1 }">{{ STAGE_TEXT[p.tp_stage] || p.tp_stage }}</span></td>
              <td class="num stop-line">{{ fmtPrice(p.stop_line, 3) }}</td>
              <td>
                <template v-if="p.judged">
                  {{ p.signal }} → <b>{{ p.action }}</b>
                  <div v-if="p.forming" class="form-hint" style="margin:2px 0 0;color:var(--warn)">
                    成型根告警（仅提醒，未执行）
                  </div>
                </template>
                <span v-else class="form-hint">{{ p.judge_note || '—' }}</span>
              </td>
              <td>
                <template v-if="p.source === 'chan'">
                  <span class="status-chip">随命令单纳入风控</span>
                </template>
                <template v-else>
                  <span class="status-chip" :style="{ color: p.scope?.authorized ? 'var(--green)' : 'var(--gold)' }"
                        :data-test="'acct-scope-state-' + p.code">
                    {{ p.scope?.authorized ? '已授权·纳入风控' : '未授权·只展示' }}
                  </span>
                  <div class="form-hint" style="margin:2px 0 0"
                       v-if="p.scope?.updated_at">
                    {{ p.scope.updated_at }} {{ p.scope.updated_by || '' }}
                  </div>
                  <button v-if="!p.scope?.authorized" class="btn btn-sm" style="margin-top:4px"
                          :data-test="'acct-authorize-' + p.code"
                          :disabled="busyCode === p.code"
                          @click="openScope(p.code, true)">授权纳入风控</button>
                  <button v-else class="btn btn-sm" style="margin-top:4px"
                          :data-test="'acct-revoke-' + p.code"
                          :disabled="busyCode === p.code"
                          @click="openScope(p.code, false)">撤回授权</button>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="scopeTarget" class="card" style="margin-top:8px;padding:10px" data-test="acct-scope-form">
        <div class="form-line">
          <b style="margin-right:8px">
            {{ scopeTarget.enabled ? '授权' : '撤回' }} {{ scopeTarget.code }} 纳入缠论实盘风控
          </b>
          <label>操作人
            <input v-model="operator" class="field-select" data-test="acct-scope-operator"
                   placeholder="2–40 字" />
          </label>
          <label style="flex:1">原因
            <input v-model="reason" class="field-select" data-test="acct-scope-reason"
                   placeholder="2–200 字，例如：账户原有持仓，纳入止损保护" />
          </label>
          <button class="btn btn-sm" data-test="acct-scope-submit" @click="submitScope">确认</button>
          <button class="btn btn-sm" @click="scopeTarget = null">取消</button>
        </div>
        <div v-if="formError" class="chan-msg chan-msg-error">{{ formError }}</div>
        <div class="form-hint" style="margin-top:4px">
          授权后该票进入缠论持仓判定与分批止盈/止损自动化（下单仍需人工确认，
          执行前校验可卖数量）；撤回后只展示、不执行止盈止损。操作留痕（操作人/时间/原因）。
        </div>
      </div>

      <p class="form-hint" style="margin:8px 0 0" data-test="acct-panel-note">
        判定复用独立线持仓判据（止损 → 止盈 → 警惕 → 持有）；外部持仓无建仓日期与初始止损价，
        峰值不可算、R 倍数分批止盈不可算（只保留幅度兜底/20日线/量能/结构等止损判据）。
        本区不读取 vendored 手工持仓文件，也不读取平台实盘会话持仓快照。
      </p>
    </template>
    <div v-else class="empty-state">暂无持仓数据</div>
  </div>
</template>

<style scoped>
/* 浮盈亏：红涨绿跌（平台 A 股口径），加重一档让盈亏从数字列里跳出来 */
.up { color: var(--red); font-weight: 700; }
.down { color: var(--green); font-weight: 700; }
/* 移动止盈线（= 当前止损线）是决策阈值，走预警色而不是正文色 */
.stop-line { color: var(--orange); font-weight: 700; }
.tp-stage { display: inline-block; padding: 0 7px; border-radius: 999px; font-size: 11px;
  border: 1px solid var(--line); color: var(--ink-soft); white-space: nowrap; }
.tp-stage--moved { color: var(--gold); border-color: var(--gold); background: var(--gold-wash); font-weight: 700; }
</style>
