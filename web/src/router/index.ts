import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/dashboard' },
    { path: '/dashboard', name: 'dashboard', component: () => import('../views/Dashboard.vue') },
    { path: '/stock-pools', name: 'stock-pools', component: () => import('../views/StockPools.vue') },
    { path: '/investment-board', name: 'investment-board', component: () => import('../views/InvestmentBoard.vue') },
    { path: '/selection', name: 'selection', component: () => import('../views/Selection.vue') },
    { path: '/formulas', name: 'formulas', component: () => import('../views/Formulas.vue') },
    { path: '/portfolios', name: 'portfolios', component: () => import('../views/Portfolios.vue') },
    { path: '/backtest', name: 'backtest', component: () => import('../views/Backtest.vue') },
    { path: '/backtest/analysis', name: 'backtest-analysis', component: () => import('../views/BacktestAnalysis.vue') },
    { path: '/backtest-cases', name: 'backtest-cases', component: () => import('../views/BacktestCases.vue') },
    { path: '/incremental', name: 'incremental', component: () => import('../views/IncrementalBacktest.vue') },
    { path: '/index-enhancement', name: 'index-enhancement', component: () => import('../views/IndexEnhancement.vue') },
    { path: '/live', name: 'live', component: () => import('../views/LiveSessions.vue') },
    { path: '/health', name: 'health', component: () => import('../views/HealthOverview.vue') },
    { path: '/cash-outlets', name: 'cash-outlets', component: () => import('../views/CashOutlets.vue') },
    { path: '/events', name: 'events', component: () => import('../views/EventSearch.vue') },
    { path: '/troubleshooting', name: 'troubleshooting', component: () => import('../views/Troubleshooting.vue') },
    { path: '/system', name: 'system', component: () => import('../views/SystemConfig.vue') },
    { path: '/corporate-action', name: 'corporate-action', component: () => import('../views/CorporateActionSync.vue') },
    { path: '/guide', name: 'guide', component: () => import('../views/Guide.vue') },
    { path: '/chan-review', name: 'chan-review', component: () => import('../views/ChanReview.vue') },
    { path: '/chan-live', name: 'chan-live', component: () => import('../views/ChanLive.vue') },
    // 兜底：未知路径不再渲染空白内容区（后端 SPA 回退会把 index.html 发回来，
    // 没有这条则 router-view 为空，只看到侧栏）。放最后，具名路由优先匹配。
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: () => import('../views/NotFound.vue'),
    },
  ],
})

export default router
