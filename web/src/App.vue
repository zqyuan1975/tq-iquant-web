<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useTheme } from './composables/useTheme'
import {
  getSystemStatus, getTdxLinkStatus,
  type SystemStatus, type TdxLinkStatus,
} from './api'
import { ICONS } from './icons'
import { emitNavReselect } from './utils/navReselect'

const route = useRoute()
const { theme, toggle: toggleTheme } = useTheme()

const titles: Record<string, string> = {
  'dashboard': '状态总览', 'investment-board': '投资看板', 'selection': '条件选股', 'stock-pools': '备选股池', 'formulas': '公式管理', 'portfolios': '组合策略',
  'backtest': '回测管理', 'backtest-analysis': '回归验证', 'backtest-cases': '回测案例', 'incremental': '增量回测', 'index-enhancement': '指数增强', 'live': '实盘交易',
  'health': '健康总览', 'system': '系统配置', 'events': '关键事件检索', 'troubleshooting': '故障向导',
  'cash-outlets': '现金管理', 'guide': '使用说明', 'corporate-action': '公司行为',
  'chan-review': '缠论投研', 'chan-live': '缠论实盘', 'not-found': '页面不存在',
}

interface NavEntry { to: string; label: string; icon: string }
interface NavGroup { label: string; items: NavEntry[] }

// 「状态总览」独立于三组之外（无组标签），保持导航顺序：状态总览 → 研究 → 交易 → 系统
const NAV_STANDALONE: NavEntry = { to: '/dashboard', label: '状态总览', icon: 'dashboard' }

const NAV_GROUPS: NavGroup[] = [
  {
    label: '研究',
    items: [
      { to: '/investment-board', label: '投资看板', icon: 'board' },
      { to: '/selection', label: '条件选股', icon: 'formula' },
      { to: '/stock-pools', label: '备选股池', icon: 'pools' },
      { to: '/formulas', label: '公式管理', icon: 'formula' },
      { to: '/portfolios', label: '组合策略', icon: 'portfolio' },
      { to: '/chan-review', label: '缠论投研', icon: 'board' },
    ],
  },
  {
    label: '交易',
    items: [
      { to: '/backtest', label: '回测管理', icon: 'backtest' },
      { to: '/backtest-cases', label: '回测案例', icon: 'backtest' },
      { to: '/backtest/analysis', label: '回归验证', icon: 'backtest' },
      { to: '/incremental', label: '增量回测', icon: 'backtest' },
      { to: '/index-enhancement', label: '指数增强', icon: 'backtest' },
      { to: '/live', label: '实盘交易', icon: 'live' },
      { to: '/cash-outlets', label: '现金管理', icon: 'portfolio' },
      { to: '/chan-live', label: '缠论实盘', icon: 'live' },
    ],
  },
  {
    label: '系统',
    items: [
      { to: '/health', label: '健康总览', icon: 'health' },
      { to: '/events', label: '关键事件', icon: 'search' },
      { to: '/troubleshooting', label: '故障向导', icon: 'system' },
      { to: '/system', label: '系统配置', icon: 'system' },
      { to: '/corporate-action', label: '公司行为', icon: 'system' },
    ],
  },
]

const status = ref<SystemStatus | null>(null)
const statusFailed = ref(false)
/** 通达信链路状态（守护线程探活结果；只读接口，5s 轮询与 Core 状态同频） */
const tdx = ref<TdxLinkStatus | null>(null)
const tdxDetailOpen = ref(false)
/** 小屏（≤1100px）侧栏抽屉开关；宽屏下该状态不影响布局 */
const drawerOpen = ref(false)
let statusTimer: number | null = null
let heartbeatTimer: number | null = null

/**
 * 已停留在菜单对应路由时再次点击：同址 router-link 跳转会被 vue-router 忽略，
 * 这里派发重选事件让视图自行回到入口页（目前仅回测管理有「详情」二级视图）。
 * 其它菜单项保持原行为不变。
 */
function onNavItemClick(to: string) {
  if (to === '/backtest' && route.path === to) emitNavReselect(to)
}

function beacon(url: string) {
  try { navigator.sendBeacon?.(url) } catch { /* noop */ }
}

function onPageHide() {
  beacon('/api/system/closing')
}

function exitApp() {
  beacon('/api/system/shutdown')
  window.close()
}

async function refreshStatus() {
  try {
    status.value = await getSystemStatus()
    statusFailed.value = false
  } catch {
    statusFailed.value = true
  }
  try {
    tdx.value = await getTdxLinkStatus()
  } catch {
    tdx.value = null
  }
}

function coreLabel(): string {
  if (statusFailed.value || !status.value) return 'Core 未知'
  return status.value.core.online ? 'Core 在线' : 'Core 离线'
}

function coreDotClass(): string {
  if (statusFailed.value || !status.value) return ''
  return status.value.core.online ? 'online' : 'offline'
}

/** 通达信链路徽标文案（state 由后端链路守护线程维护）。 */
function tdxLabel(): string {
  const state = tdx.value?.state
  if (!state) return '通达信 未知'
  if (state === 'connected') return '通达信 在线'
  if (state === 'reconnecting') return '通达信 重连中'
  if (state === 'offline') return '通达信 断开'
  return '通达信 未连接'
}

function tdxDotClass(): string {
  const state = tdx.value?.state
  if (state === 'connected') return 'online'
  if (state === 'reconnecting') return 'warn'
  if (state === 'offline') return 'offline'
  return ''
}

function tdxHint(): string {
  const info = tdx.value
  if (!info) return '链路状态不可用（后端未响应）'
  if (info.state === 'connected') {
    return info.last_ok_at ? `最近探活成功：${info.last_ok_at}` : '链路正常'
  }
  if (info.state === 'idle') return '本进程尚未使用通达信（未连接）'
  return info.last_error || '链路断开，守护线程正在自动重连'
}

// 浏览器标题
watch(
  () => route.name,
  () => { document.title = '创懿私募基金量化投资平台 · ' + (titles[route.name as string] || '创懿私募基金') },
  { immediate: true },
)

// 小屏抽屉：路由切换后自动收起，避免挡住内容
watch(
  () => route.fullPath,
  () => { drawerOpen.value = false },
)

onMounted(() => {
  refreshStatus()
  // 5s 轮询：/api/status 与 /api/system/tdx-status 都是纯内存只读接口；
  // 原先 30s 会让链路重连成功/断线后左下角徽标慢半拍（2026-12-15）。
  statusTimer = window.setInterval(refreshStatus, 5000)
  beacon('/api/system/heartbeat')
  heartbeatTimer = window.setInterval(() => beacon('/api/system/heartbeat'), 5000)
  window.addEventListener('pagehide', onPageHide)
})

onUnmounted(() => {
  if (statusTimer !== null) window.clearInterval(statusTimer)
  if (heartbeatTimer !== null) window.clearInterval(heartbeatTimer)
  window.removeEventListener('pagehide', onPageHide)
})
</script>

<template>
  <div class="app-layout">
    <aside class="sidebar" :class="{ 'drawer-open': drawerOpen }">
      <div class="sidebar-header">
        <div class="sidebar-brand">
          <h1 class="sidebar-title">创懿私募基金</h1>
          <div class="sidebar-subtitle">CHUANGYI QUANT</div>
        </div>
      </div>
      <nav class="sidebar-nav">
        <router-link
          :to="NAV_STANDALONE.to"
          class="nav-item"
          active-class="active"
          :title="NAV_STANDALONE.label"
        >
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path :d="ICONS[NAV_STANDALONE.icon]" />
          </svg>
          <span>{{ NAV_STANDALONE.label }}</span>
        </router-link>
        <template v-for="g in NAV_GROUPS" :key="g.label">
          <div class="nav-group-label">{{ g.label }}</div>
          <router-link
            v-for="item in g.items"
            :key="item.to"
            :to="item.to"
            class="nav-item"
            active-class="active"
            :title="item.label"
            @click="onNavItemClick(item.to)"
          >
            <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                 stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path :d="ICONS[item.icon]" />
            </svg>
            <span>{{ item.label }}</span>
          </router-link>
        </template>
      </nav>
      <div class="sidebar-footbar">
        <span class="status-chip">
          <span class="status-dot" :class="coreDotClass()" />
          <span>{{ coreLabel() }}</span>
          <span v-if="status">v{{ status.core.version }} · {{ status.core.uptime }}</span>
        </span>
        <button
          class="status-chip tdx-chip"
          :title="tdxHint()"
          :aria-expanded="tdxDetailOpen"
          @click="tdxDetailOpen = !tdxDetailOpen"
        >
          <span class="status-dot" :class="tdxDotClass()" />
          <span>{{ tdxLabel() }}</span>
        </button>
        <button class="btn btn-sm theme-toggle" @click="toggleTheme" :aria-label="theme === 'dark' ? '切换到浅色模式' : '切换到暗色模式'">
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path :d="theme === 'dark' ? ICONS.sun : ICONS.moon" />
          </svg>
          <span>{{ theme === 'dark' ? '浅色' : '暗色' }}</span>
        </button>
        <button class="btn btn-sm" @click="exitApp" title="退出：关闭后台服务并释放端口">退出</button>
        <div v-if="tdxDetailOpen && tdx" class="tdx-detail" role="dialog" aria-label="通达信链路详情">
          <div class="tdx-detail-row"><span>状态</span><b>{{ tdxLabel() }}</b></div>
          <div class="tdx-detail-row"><span>进程 PID</span><span>{{ tdx.pid ?? '未识别' }}</span></div>
          <div class="tdx-detail-row"><span>客户端路径</span><span class="tdx-detail-path">{{ tdx.tdx_path || '未配置' }}</span></div>
          <div class="tdx-detail-row"><span>最近成功</span><span>{{ tdx.last_ok_at || '—' }}</span></div>
          <div class="tdx-detail-row"><span>自动重连</span><span>{{ tdx.reconnect_count }} 次</span></div>
          <div class="tdx-detail-row"><span>连续失败</span><span>{{ tdx.consecutive_failures }} / {{ tdx.fail_threshold }}</span></div>
          <div class="tdx-detail-row">
            <span>探活间隔</span>
            <span>{{ tdx.interval_seconds }}s（早盘 {{ tdx.premarket_interval_seconds }}s · {{ tdx.premarket_window.join('–') }}）</span>
          </div>
          <div class="tdx-detail-row"><span>守护线程</span><span>{{ tdx.watchdog.running ? '运行中' : '未运行' }}</span></div>
          <div v-if="tdx.last_error" class="tdx-detail-error">{{ tdx.last_error }}</div>
        </div>
      </div>
    </aside>
    <div v-if="drawerOpen" class="sidebar-backdrop" @click="drawerOpen = false" />
    <div class="main-container">
      <header class="topbar">
        <button class="btn btn-sm nav-toggle" @click.stop="drawerOpen = !drawerOpen"
                :aria-label="drawerOpen ? '收起导航' : '展开导航'" :aria-expanded="drawerOpen">
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M4 6h16M4 12h16M4 18h16" />
          </svg>
        </button>
        <h1 class="app-banner"><span class="wb-1">创懿私募基金</span><span class="wb-2">量化投资平台</span></h1>
      </header>
      <main class="content"><router-view /></main>
    </div>
  </div>
</template>
