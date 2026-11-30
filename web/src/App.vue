<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useTheme } from './composables/useTheme'
import { getSystemStatus, type SystemStatus } from './api'
import { ICONS } from './icons'
import { emitNavReselect } from './utils/navReselect'

const route = useRoute()
const { theme, toggle: toggleTheme } = useTheme()

const titles: Record<string, string> = {
  'dashboard': '状态总览', 'investment-board': '投资看板', 'selection': '条件选股', 'stock-pools': '备选股池', 'formulas': '公式管理', 'portfolios': '组合策略',
  'backtest': '回测管理', 'backtest-analysis': '回归验证', 'incremental': '增量回测', 'live': '实盘交易',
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
      { to: '/backtest/analysis', label: '回归验证', icon: 'backtest' },
      { to: '/incremental', label: '增量回测', icon: 'backtest' },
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
}

function coreLabel(): string {
  if (statusFailed.value || !status.value) return 'Core 未知'
  return status.value.core.online ? 'Core 在线' : 'Core 离线'
}

function coreDotClass(): string {
  if (statusFailed.value || !status.value) return ''
  return status.value.core.online ? 'online' : 'offline'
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
  statusTimer = window.setInterval(refreshStatus, 30000)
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
        <button class="btn btn-sm theme-toggle" @click="toggleTheme" :aria-label="theme === 'dark' ? '切换到浅色模式' : '切换到暗色模式'">
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path :d="theme === 'dark' ? ICONS.sun : ICONS.moon" />
          </svg>
          <span>{{ theme === 'dark' ? '浅色' : '暗色' }}</span>
        </button>
        <button class="btn btn-sm" @click="exitApp" title="退出：关闭后台服务并释放端口">退出</button>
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
