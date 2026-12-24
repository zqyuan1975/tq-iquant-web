<script setup lang="ts">
import { ref, onMounted } from 'vue'
import {
  getPortfolios,
  type PortfolioItem, type WalkForwardRequest,
} from '../api'
import WalkForwardPanel from './WalkForwardPanel.vue'
import ParamPerturbPanel from './ParamPerturbPanel.vue'
import PageHeader from '../components/PageHeader.vue'

const activeTab = ref<'wf' | 'pp'>('wf')
const wfPanel = ref<{ openForm: (prefill?: Partial<WalkForwardRequest>) => void } | null>(null)
const ppPanel = ref<{ openForm: () => void } | null>(null)
const portfolios = ref<PortfolioItem[]>([])
// 组合列表是发起表单的必填来源：失败必须显性提示，不能静默空数组
const portfoliosError = ref('')

function errText(e: unknown): string {
  const err = e as { response?: { data?: { message?: unknown; detail?: unknown } }; message?: string }
  const d = err?.response?.data
  if (typeof d?.message === 'string' && d.message) return d.message
  if (typeof d?.detail === 'string' && d.detail) return d.detail
  return err?.message || '请求失败'
}

// 回测详情页「样本外验证 → 立即发起验证」接力：消费 sessionStorage 预填并自动开表单
function consumeWfPrefill() {
  const raw = sessionStorage.getItem('wf_prefill')
  if (!raw) return
  sessionStorage.removeItem('wf_prefill')
  try {
    const prefill = JSON.parse(raw) as Partial<WalkForwardRequest>
    activeTab.value = 'wf'
    wfPanel.value?.openForm(prefill)
  } catch { /* 非法内容忽略 */ }
}

onMounted(async () => {
  try {
    portfolios.value = await getPortfolios()
  } catch (e) {
    portfolios.value = []
    portfoliosError.value = errText(e)
  }
  consumeWfPrefill()
})
</script>

<template>
  <div>
    <PageHeader title="回归验证">
      <button class="btn" :class="{ 'btn-primary': activeTab === 'wf' }" @click="activeTab = 'wf'">滚动前推</button>
      <button class="btn" :class="{ 'btn-primary': activeTab === 'pp' }" @click="activeTab = 'pp'" style="margin-left:6px">参数敏感度</button>
      <button v-if="activeTab === 'wf'" @click="wfPanel?.openForm()" class="btn btn-primary" style="margin-left:6px">+ 发起滚动前推</button>
      <button v-else @click="ppPanel?.openForm()" class="btn btn-primary" style="margin-left:6px">+ 发起参数敏感度</button>
    </PageHeader>

    <div v-if="portfoliosError" class="card" style="padding:12px;color:var(--red);margin-bottom:12px"
         data-test="portfolios-error">
      组合列表加载失败：{{ portfoliosError }}（发起表单暂时选不到组合，刷新页面可重试）
    </div>

    <div v-show="activeTab === 'wf'">
      <WalkForwardPanel ref="wfPanel" :portfolios="portfolios" />
    </div>
    <div v-show="activeTab === 'pp'">
      <ParamPerturbPanel ref="ppPanel" :portfolios="portfolios" />
    </div>
  </div>
</template>
