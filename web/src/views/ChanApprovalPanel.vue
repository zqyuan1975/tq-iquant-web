<script setup lang="ts">
/** 缠论命令单审批面板：视觉照抄平台 ApprovalPanel（表格布局 + wash 提示条），逻辑独立（不碰主链 approvals API）。 */
import { computed, ref } from 'vue'
import { approveChanSheet, type ChanSheet } from '../api/chan'

const props = defineProps<{ sheets: ChanSheet[]; busyId: number | null }>()
const emit = defineEmits<{ approved: []; error: [string] }>()

const rejectingId = ref<number | null>(null)
const rejectReason = ref('')
const notice = ref('')
const actionError = ref('')

const pending = computed(() => props.sheets.filter(s => s.status === 'draft'))

function dirText(v: string): string {
  if (v === 'OPEN' || v === 'BUY') return '买入'
  if (v === 'ADD') return '加仓'
  if (v === 'REDUCE') return '减仓'
  if (v === 'CLOSE' || v === 'SELL') return '卖出'
  return v
}

async function doApprove(id: number) {
  actionError.value = ''
  try {
    await approveChanSheet(id, true)
    notice.value = `命令单 #${id} 已确认，可在列表中执行`
    emit('approved')
  } catch (e: any) {
    actionError.value = e?.message || '确认失败'
    emit('error', actionError.value)
  }
}

async function doReject(id: number) {
  actionError.value = ''
  try {
    await approveChanSheet(id, false, rejectReason.value)
    rejectingId.value = null
    rejectReason.value = ''
    notice.value = `命令单 #${id} 已驳回`
    emit('approved')
  } catch (e: any) {
    actionError.value = e?.message || '驳回失败'
    emit('error', actionError.value)
  }
}
</script>

<template>
  <div class="table-wrap">
    <div class="approval-head">
      <strong>人工确认队列</strong>
      <span class="badge badge-gray">待批 {{ pending.length }} 单</span>
      <span class="approval-hint">确认 = 以当下行情重走全部 v1.2 纪律闸门；驳回会留审计原因。</span>
    </div>

    <p v-if="notice" class="approval-notice">{{ notice }}</p>
    <p v-if="actionError" class="approval-error">{{ actionError }}</p>

    <div v-if="!pending.length" class="empty-state">
      <p>无待确认命令单。生成命令单后先在这里人工确认，再回列表执行。</p>
    </div>

    <table v-else>
      <thead>
        <tr>
          <th>标的</th>
          <th>信号</th>
          <th>方向</th>
          <th>仓位</th>
          <th>止损</th>
          <th>档位</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="s in pending" :key="s.id">
          <td>
            <b class="num">{{ s.code }}</b>
            <div class="approval-sub">{{ s.name || '—' }}</div>
          </td>
          <td><span class="badge badge-blue">{{ s.signal_name }}</span></td>
          <td>{{ dirText(s.signal_type) }}</td>
          <td class="num">{{ s.target_ratio != null ? (Number(s.target_ratio) * 100).toFixed(1) + '%' : '—' }}</td>
          <td class="num">{{ s.stop_price ?? '—' }}</td>
          <td>{{ s.tier || '—' }}</td>
          <td class="approval-actions">
            <template v-if="rejectingId === s.id">
              <input
                v-model="rejectReason"
                class="approval-reason"
                maxlength="200"
                placeholder="驳回原因（可选）"
                @keyup.enter="doReject(s.id)"
              >
              <button class="btn btn-sm btn-danger" :disabled="busyId === s.id" @click="doReject(s.id)">确认驳回</button>
              <button class="btn btn-sm" @click="rejectingId = null">取消</button>
            </template>
            <template v-else>
              <button class="btn btn-sm btn-primary" :disabled="busyId === s.id" @click="doApprove(s.id)">确认</button>
              <button class="btn btn-sm" :disabled="busyId === s.id" @click="rejectingId = s.id">驳回</button>
            </template>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.approval-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 0 0 8px;
}
.approval-hint { font-size: 12px; color: var(--ink-soft) }
.approval-sub { font-size: 11px; color: var(--ink-soft); margin-top: 2px }
.approval-notice {
  margin: 0 0 8px;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--ink);
  background: var(--green-wash);
  border: 1px solid var(--green);
  border-radius: 6px;
}
.approval-error {
  margin: 0 0 8px;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--red);
  background: var(--red-wash);
  border: 1px solid var(--red);
  border-radius: 6px;
}
.approval-actions { white-space: nowrap }
.approval-actions .btn + .btn { margin-left: 6px }
.approval-reason {
  width: 130px;
  margin-right: 6px;
  padding: 3px 6px;
  font-size: 12px;
  border: 1px solid var(--line);
  border-radius: 5px;
  background: var(--card-bg);
  color: var(--ink);
}
</style>
