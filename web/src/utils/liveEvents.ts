/**
 * 实盘 SSE 事件格式化 —— 纯函数模块,便于单元测试。
 *
 * 与 backend `core/api/live.py` 的 `/sessions/{id}/stream` 事件 payload 对齐。
 * 事件类型:signal / order / trade / position / risk / decision / ping，
 * 以及 watchdog 的 5 类「恢复」事件（recovered，见 RECOVERY_EVENT_TYPES）。
 */

export type LiveEventType =
  | 'signal' | 'order' | 'trade' | 'position' | 'risk' | 'decision' | 'ping'
  | 'recovered' | 'notice'

export interface LiveEvent {
  id: number
  type: LiveEventType
  time: string
  text: string
  /** 连接关闭 / 会话不存在等非事件流标记,不进日志条 */
  meta?: 'stream-closed' | 'stream-open' | 'network-error'
}

export const EVENT_TYPE_LABEL: Record<string, string> = {
  signal: '信号',
  order: '委托',
  trade: '成交',
  position: '持仓',
  risk: '风控',
  decision: '拦截',
  recovered: '恢复',
  notice: '提示',
}

export const EVENT_TYPE_COLOR: Record<string, string> = {
  signal: 'blue',
  order: 'orange',
  trade: 'green',
  position: 'teal',
  risk: 'red',
  decision: 'purple',
  recovered: 'green',
  notice: 'blue',
}

/**
 * watchdog 恢复事件（engine_watchdog 转场时发出）：这些 type 直接走 SSE，
 * 不并入 risk 流——恢复是正向事件，混进红色风控条会误导；独立类型也便于
 * 一眼看出「刚才掉线，现在回来了」。
 */
export const RECOVERY_EVENT_TYPES: readonly string[] = [
  'engine_recovered',
  'execution_recovered',
  'bridge_recovered',
  'market_data_recovered',
  'client_recovered',
]

export const RECOVERY_LABEL: Record<string, string> = {
  engine_recovered: '引擎恢复',
  execution_recovered: '执行恢复',
  bridge_recovered: '交易桥恢复',
  market_data_recovered: '行情恢复',
  client_recovered: '客户端恢复',
}

// 决策闸门代码 → 中文（调参可观测性，对齐 backend decision.py gate 词汇表）
export const GATE_LABEL: Record<string, string> = {
  // 策略风控触发
  stop_loss: '止损',
  take_profit: '止盈',
  trailing_stop: '移动止损',
  // 时间止损（exit_mode=signal/hybrid）：持有满 time_stop_bars 个交易日强制平仓
  time_stop: '最长持有到期',
  // 组合熔断
  max_drawdown: '最大回撤熔断',
  daily_loss: '日内亏损暂停',
  risk_recover: '熔断恢复',
  halted_buy_strip: '熔断期剥买单',
  // 信号闸门
  halted_bar_no_price: '停牌/无价格',
  slave_master_block: '从策略主仓限制',
  open_already_holding: '已持仓不再开仓',
  max_positions_full: '名额已满',
  reduce_qty_too_small: '减仓量过小',
  add_threshold_not_met: '加仓阈值未达',
  add_count_exceeded: '加仓次数超限',
  missing_strategy_risk: '缺风控配置',
  // 资金闸门
  open_qty_too_small: '开仓资金不足1手',
  add_qty_too_small: '加仓资金不足1手',
  insufficient_funds: '资金不足拒单',
  order_shrunk: '资金不足缩量',
  // T+1
  t1_clamp: 'T+1可用钳量',
  t1_insufficient: 'T+1可用不足',
  // 实盘专属闸门
  after_close_block: '收盘后拦单',
  non_trading_block: '非交易时段拦单',
  dup_skip: '重复单跳过',
  inflight_skip: '在途单跳过',
  bridge_unavailable: '桥离线拒单',
  bridge_rejected: '桥业务拒单',
  approval_failed: '发单兜底失败',
  // 主从策略 / 现金增强（portfolio.py）
  slave_master_selling: '主策略清仓禁开仓',
  cash_enhance_trigger: '现金增强触发',
  follow_master_sell: '跟随主策略平仓',
  // 时点股票池（PIT）：持仓被调出当日成分只留痕、不强平（卖出/风控照旧）
  pool_exit_holding: '持仓调出成分（只留痕）',
  // 人工干预（柜台被人手动动了平台账内仓，只打标不阻断）
  manual_intervention: '人工干预',
  // 盘前 / 顺延 / 价格（live_engine、order_machine）
  pre_open_auction: '盘前集合竞价',
  pre_open_price_mode: '盘前价型不支持',
  deferred_release: '顺延单放行',
  submit_price: '提交价刷新',
  // 点击『发送』已受理但柜台认领不到（180s 复检仍待发送 → 回 deferred 重排）
  order_unconfirmed: '已受理未认领',
  // 周期线 / 日线新鲜度与兜底（market_data、daily_closer）
  period_bar_freshness: '周期线不新鲜',
  period_bar_fallback: '周期线聚合兜底',
  daily_bar_freshness: '日线不新鲜',
  signal_bar_date: '信号 bar 顺延',
  bar_gap: '行情断档',
  // 持仓 / 卖出范围（portfolio、live_engine）
  inflight_sell: '在途卖单去重',
  sell_scope: '卖出范围限制',
  out_of_pool_position: '池外持仓',
  // 风控 / 估值（portfolio、live_engine）
  risk_skip_no_price: '无价格跳过风控',
  valuation_missing_price: '估值缺价',
  // 运行健康与账实核对（live_engine）
  tq_lock_timeout: '通达信锁超时',
  loop_saturation: '主循环饱和',
  equity_deviation: '真实/虚拟净值偏差',
  cash_share_scale: '资金占比缩量',
  cash_diff: '现金差异',
  cash_flow: '外部现金流',
  fill_price_deviation: '成交价偏离',
  claim_price_mismatch: '委托价认领不符',
  // 通道在线态（watchdog / 引擎心跳转场，2026-11-13）
  channel_offline: '通道离线',
  channel_recovered: '通道恢复',
  // 下单闸门里此前未登记的中文标签（工作台不再露英文 key）
  signal: '信号闸',
  trading_session: '非交易时段',
  price_limit: '涨跌停限制',
  no_market_data: '无行情数据',
  volume_cap_shrink: '量能上限缩量',
  volume_cap_defer: '量能上限顺延',
  // 资金基准对齐 / 仓位约束（2026-11-16 契约审计补齐）
  params_drift: '参数漂移',
  exposure_cap: '敞口上限',
  max_single_position: '单票上限',
  min_cash_reserve: '现金下限',
  order_amount_cap: '单笔金额上限',
  risk_sell_residual: '风控卖出余额',
  requote: '追价重下',
  insufficient_cash: '可用资金不足',
  after_close_defer: '收盘后顺延',
  keyboard_exclusive: '键鼠通道独占',
  trade_mutex: '交易互斥（实盘入口）',
  peak_seed: '峰值种入',
  // _rec 口径补齐（同轮审计扫出）
  risk_cooldown: '风控冷静期',
  add_cost_unknown: '加仓成本未知',
  max_holdings: '持仓数达上限',
  // 拆单队列（stop 时子单未清）
  split_children_lost: '拆单队列丢失',
  // 回测限价成交模型 / 实盘 T+1 聚合与周期边界补偿（2026-12-15）
  limit_not_filled: '限价未成交',
  t1_insufficient_recovered: 'T+1可用恢复',
  t1_available_fail_open: 'T+1可用量放行告警',
  t1_available_estimated: 'T+1可用量估算',
  period_boundary_abandoned: '周期边界放弃',
  period_bar_backfill: '周期线原生回补',
  // 后端全量词表补齐（2026-12-15：前端不再露英文代码）
  account_breaker_manual_recovered: '账户熔断手动恢复',
  account_breaker_recovered: '账户熔断恢复',
  account_risk: '账户风险',
  account_untrusted: '账户读取异常',
  advance_close_ignored: '提前收盘忽略',
  advance_close_judgement: '提前收盘判定',
  advance_close_recheck: '提前收盘复核',
  advance_close_skipped: '提前收盘跳过',
  approval_queue: '审批队列',
  bar_gap_daily: '日线断档',
  breaker_action: '熔断动作',
  breaker_daily_loss: '日内亏损熔断',
  breaker_daily_loss_recovered: '日内亏损熔断恢复',
  breaker_manual_recovered: '熔断手动恢复',
  breaker_max_drawdown: '最大回撤熔断',
  breaker_recover: '熔断恢复',
  breaker_recovered: '熔断恢复',
  capacity_slice: '容量切片',
  capacity_slice_expired: '容量切片过期',
  capital_baseline: '资金基准',
  capital_baseline_recalc: '资金基准重算',
  capital_enforce: '资金强控',
  capital_gate_release: '门控释放召回',
  capital_health: '资金池健康',
  capital_loan_budget: '借款额度',
  capital_loan_clamped: '借款额度钳制',
  capital_loan_due_recall: '到期借款召回',
  capital_loan_rejected: '借款被拒',
  capital_pool: '资金池',
  capital_pool_borrow: '资金池借入',
  capital_priority: '资金优先级',
  capital_reconcile: '资金对账',
  cash_outlet: '现金出口',
  channel_failover: '通道切换',
  corporate_action: '公司行为',
  daily_1m_cross_check: '日线与1m交叉校验',
  daily_open_release: '日开盘释放',
  daily_risk_final: '日终风控',
  data_cross_check: '数据交叉校验',
  data_health: '数据健康',
  deferred_backlog: '顺延单积压',
  deferred_manual: '顺延单人工处理',
  equity_cap: '净值上限',
  first_bar_no_fill: '首根K线未成交',
  incremental_backtest: '增量回测',
  incremental_checkpoint: '增量检查点',
  incremental_validation: '增量校验',
  industry_gate_missing: '行业门控缺失',
  manual_trade_recorded: '人工成交记录',
  market_gate_update: '市场门控更新',
  minute_fallback: '分钟数据兜底',
  minute_source: '分钟数据源',
  native_minute: '原生分钟',
  open_slot_allocation: '开仓名额分配',
  order_unconfirmed_exhausted: '已受理未认领耗尽',
  partial_fill: '部分成交',
  pending_order_expired: '在途单过期',
  pre_open_auction_config: '盘前集合竞价配置',
  price_gate: '价格闸门',
  replenish: '补单',
  reversal_close: '反向平仓',
  sell_scope_auth: '卖出范围授权',
  single_open_budget_guard: '单开仓预算守卫',
  snapshot_frozen: '快照冻结',
  split_children_lost_restart: '拆单子单丢失（重启）',
  split_order: '拆单',
  split_reorder: '拆单重排',
  tdx_batch_confirm: '通达信批量确认',
  engine_owner_mismatch: '引擎归属不符',
  // 第二轮全量对账补齐（2026-12-15：组合门控/资金释放/量能/拆分/应急等实际落库门类）
  approval: '审批拦截',
  awaiting_fund_release: '待资金释放',
  bar_processed: '同K线已处理',
  capital_quota_below_lot: '资金额度不足1手',
  capital_quota_exhausted: '资金额度用尽',
  capital_quota_shrink: '资金额度缩量',
  corporate_ex_dividend: '除权除息拦截',
  corporate_suspend: '公司行为停牌',
  duplicate_signal: '重复信号拦截',
  ex_dividend_data_unavailable: '除权数据缺失',
  external_covered: '外部成交已覆盖',
  fund_release: '资金释放未到',
  fund_release_deadline: '资金释放截止',
  fund_release_price_cap: '资金释放价格上限',
  fund_release_shrink: '资金释放缩量',
  industry_bear_reduce: '行业转弱减仓',
  industry_cap: '行业持仓上限',
  industry_gate: '行业门控拦截',
  industry_overbought: '行业超买拦截',
  manual_review: '待人工复核',
  market_gate: '市场门控拦截',
  market_gate_bear_reduce: '市场转弱减仓',
  market_gate_recheck: '市场门控复核',
  order_amount_cap_price: '成交价单笔金额上限',
  pool_pit_out_of_pool: '非当日成分股',
  pool_pit_uncovered: '股票池快照缺失',
  position_full: '持仓名额已满',
  risk_chase: '风控单追价',
  risk_chase_deadline: '风控追价截止',
  risk_duplicate_superseded: '风控单被替代',
  rotation_replaced: '轮动替换',
  rotation_signal_weak: '轮动信号偏弱',
  submit_error: '提交异常',
  volume_cap: '量能上限',
  volume_residual: '量能残量补单',
  account_risk_halt: '账户风控拦截',
  global_emergency: '全局应急开关',
  global_emergency_dry_run: '全局应急开关演练',
  // 不设持仓上限 + 动态等权 / 超单仓告警（2026-12-23）
  equal_weight_batch: '等权批次定量',
  equal_weight_allocate: '等权批次分配',
  single_position_over_cap: '超单仓上限（只告警不削仓）',
  // 每日参与率 + 跨日累积（2026-12-23，买卖两侧同名不同前缀）
  participation_fill: '参与率成交（买入）',
  participation_sell_fill: '参与率成交（卖出）',
  participation_defer: '参与率残量顺延（买入）',
  participation_sell_defer: '参与率残量顺延（卖出）',
  participation_expired: '参与率残量作废（买入）',
  participation_sell_expired: '参与率残量作废（卖出）',
  participation_sell_blocked: '参与率卖出不可卖',
  participation_bar_volume_capped: '单 bar 物理上限钳量',
  participation_amount_capped: '参与率单笔金额上限',
  participation_buy_cancelled_by_sell: '同日卖出取消买单',
  participation_daily_fallback: '参与率缺分钟数据兜底',
  participation_no_history: '参与率无历史量放行',
  minute_slice_rejected: '分钟脏根整根跳过',
  // 容量模型替代成交量闸（2026-12-23）
  volume_limit_ignored_by_capacity_model: '量闸被容量模型替代',
  // 2026-12-31 全局核验：与最新后端事件门类对齐，避免实时日志 / 决策表露出英文 key
  clear_linked_halt: '清仓联动停买',
  counter_position_precheck: '委托前柜台持仓核对',
  counter_position_precheck_unavailable: '柜台持仓核对不可用',
  counter_position_sync: '柜台持仓对照',
  counter_position_sync_unavailable: '柜台持仓对照不可用',
  offline_buy_blocked: '通道离线停买',
  signal_file_exclusive: '预警文件独占',
  exit_mode: '退出模式校验',
  external_signal_dropped: '外部信号丢弃',
  external_signal_dropped_rows: '外部信号行丢弃',
  external_signal_formula_mismatch: '外部信号公式不匹配',
  external_signal_unbound_formula: '外部信号未绑定公式',
  external_signal_warmup_queued: '外部信号预热排队',
  external_signal_warmup_flushed: '外部信号预热放行',
  startup_warmup_failed: '启动预热失败',
  sent_unclaimed_manual_review: '已报未认领人工复核',
  tdx_batch_ok_unclaimed: '通达信整批未认领',
  pre_open_auction_clear: '盘前竞价清仓',
  pending_risk_close: '待风控平仓',
  a4_budget_shadow: 'A4 额度影子',
  a4_budget_shadow_error: 'A4 额度影子异常',
  account_exclusive_degraded: '账户独占降级',
  advance_close_summary: '提前收盘汇总',
  advance_close_daily_summary: '提前收盘日汇总',
  advance_close_residual: '提前收盘残量',
  advance_close_residual_requeue: '提前收盘残量重排',
  advance_close_submit_deadline: '提前收盘提交截止',
  advance_close_volume_untrusted: '提前收盘量能不可信',
  cash_snapshot: '现金快照',
  cash_snapshot_missing: '现金快照缺失',
  daily_risk_final_missing: '日线终审缺失',
  external_cover_attribution: '外部仓归因',
  external_cover_query_failed: '外部仓查询失败',
  judge_price_stale: '判定价过期',
  volume_columns_partial: '量能列部分可用',
  equal_weight_add_disabled: '等权加仓禁用',
  equal_weight_limits_skipped: '等权上限跳过',
  // 真实事件表 gate 对账补齐（2026-12-31）
  risk_skip_stale_price: '过期价跳过风控',
  global_emergency_clear: '全局应急全平',
  global_emergency_clear_dry_run: '全局应急全平预演',
  tdx_link: '通达信链路',
  account_key: '账户键',
}

// 闸门层 → 中文
export const LAYER_LABEL: Record<string, string> = {
  strategy_risk: '策略风控',
  portfolio_risk: '组合风控',
  signal_gate: '信号拦截',
  capital_gate: '资金拦截',
  t1: 'T+1',
  live_gate: '实盘闸门',
  formula: '公式计算',
  // 持久化风控事件（_emit_risk_safe(persist=True) 落 layer=risk）
  risk: '风控事件',
  // 后端全量词表补齐（2026-12-15：前端不再露英文代码）
  account_risk: '账户风险',
  capital_pool: '资金池',
  execution: '撮合执行',
  finance: '财务核算',
  global: '全局',
  portfolio: '组合',
  portfolio_capital: '组合资金',
  signal: '信号',
}

// 闸门动作 → 中文
export const ACTION_LABEL: Record<string, string> = {
  trigger: '触发',
  halt: '熔断',
  recover: '恢复',
  strip: '剥单',
  block: '拦截',
  reject: '拒单',
  shrink: '缩量',
  clamp: '钳量',
  error: '运行错误',
  notice: '提示',
  apply: '已修正',
  skip: '跳过',
  release: '放行',
  defer: '顺延',
  cancel: '撤单',
  cancel_requeue: '撤单重排',
  bias: '让价',
  fallback: '兜底',
  refresh: '刷新价格',
  replay: '补派',
  partial: '部分执行',
  unrecoverable: '不可恢复',
  timeout: '超时',
  alert: '告警',
  forced: '强制',
  requeue: '重新排队',
  scale: '缩量',
  // 契约审计补齐（2026-11-16）
  ack: '已确认',
  allow: '放行',
  carry: '沿用',
  recompute: '重算',
  approve: '审批通过',
  retry: '重试',
  // 拆单队列（stop 时子单未清）
  drop: '丢弃',
  // 后端全量词表补齐（2026-12-15：前端不再露英文代码）
  abandon: '放弃',
  activate: '激活',
  alert_only: '仅告警',
  alert_retry_exhausted: '告警重试耗尽',
  allocate: '分配',
  archive: '归档',
  block_new_lending: '禁止新借出',
  blocked: '已拦截',
  borrow: '借入',
  complete: '完成',
  copied: '已复制',
  deviation: '偏离',
  distribute: '分配',
  effective: '生效',
  fail: '失败',
  final: '终判',
  grant: '授予',
  ignored: '已忽略',
  invalidated: '已失效',
  judge: '判定',
  kept_new: '保留新值',
  manual_required: '需人工处理',
  mismatch: '不一致',
  missing_report: '缺失上报',
  notify: '通知',
  order: '排序',
  overdraft: '透支',
  override: '覆盖',
  override_clear: '清除覆盖',
  queue: '入队',
  rebalance: '再平衡',
  recalc: '重算',
  recall: '召回',
  recheck: '复核',
  record: '记录',
  resume: '恢复',
  skip_lot: '跳过零股',
  store_true: '置真',
  submit: '提交',
  unadjudicated: '未判定',
  unsupported: '不支持',
  waiting: '等待',
  warn: '告警',
  restore: '恢复',
  accepted: '已受理',
  rejected: '已拒绝',
  // 第二轮全量对账补齐（2026-12-15：组合/资金释放/量能/拆分/应急等实际动作）
  abort: '中止',
  approval_only: '仅审批',
  daily_fallback: '日线兜底',
  enqueue: '入队',
  expire: '过期',
  extend: '延期',
  fail_open: '放行',
  keep: '保留',
  protect_limit: '保护限价',
  reduce: '减仓',
  release_blocked: '释放拦截',
  release_error: '释放失败',
  rollback: '回滚',
  split: '拆单',
  // 等权 / 参与率（2026-12-23）
  fill: '成交',
  price_drift: '价格漂移',
  buy_stacking: '买入叠加',
  // 真实事件表 action 对账补齐（2026-12-31）
  liquidate_counter_available: '按柜台可卖量清仓',
  liquidate_counter_available_dry_run: '按柜台可卖量清仓预演',
  liquidate_dry_run: '清仓预演',
  missing_final: '缺少终审',
  clamp_cage: '区间钳制',
  degraded: '降级',
}

/** 闸门代码 → 中文标签（未知 gate 回退原代码）。 */
export function gateLabel(gate: string): string {
  return GATE_LABEL[gate] || gate
}

export const TRADE_TYPE_LABEL: Record<string, string> = {
  BUY: '买入',
  SELL: '卖出',
}

/** 通道在线态 → 中文：true=在线 / false=离线 / null|undefined=未知。 */
export function channelStateLabel(v: boolean | null | undefined): string {
  if (v === true) return '在线'
  if (v === false) return '离线'
  return '未知'
}

/**
 * watchdog 里属于「通道级掉线」的规则；engine_stale 只是引擎主循环停摆，
 * 通道本身可能仍在线，不进通道徽章。
 */
export const CHANNEL_ALARM_RULES: readonly string[] = [
  'client_offline', 'market_data_stalled', 'bridge_unreachable', 'execution_stalled',
]

/**
 * 通道徽章状态：优先看 watchdog 的通道级告警（watchdog 30s 一轮，比心跳
 * 60–90s 的 ``bridge_online`` 翻转更早），无告警再回退心跳值。
 * 返回 true=在线 / false=离线 / null=未知（无运行会话或尚未取到）。
 */
export function channelBadgeState(
  bridgeOnline: boolean | null | undefined,
  alarms: readonly { session_id: number; rule: string }[] | null | undefined,
  sessionId: number | null | undefined,
): boolean | null {
  if (sessionId === null || sessionId === undefined) return null
  const hit = (alarms || []).some(
    (a) => a.session_id === sessionId && CHANNEL_ALARM_RULES.includes(a.rule))
  if (hit) return false
  if (bridgeOnline === true || bridgeOnline === false) return bridgeOnline
  return null
}

/** trade_type → 中文标签（大小写不敏感；未知值回退原值）。 */
export function tradeTypeLabel(v: unknown): string {
  const raw = fmt(v)
  return TRADE_TYPE_LABEL[raw.toUpperCase()] || raw
}

export const ORDER_STATUS_LABEL: Record<string, string> = {
  submitted: '已提交',
  filled: '成交',
  partial: '部分成交',
  rejected: '拒绝',
  canceled: '已撤单',
}

export const RISK_RULE_LABEL: Record<string, string> = {
  // 闸门表全量作为风控 rule 兜底，下方专用文案优先覆盖
  ...GATE_LABEL,
  max_drawdown: '最大回撤熔断',
  daily_loss: '日内亏损熔断',
  reconcile_mismatch: '持仓对账差异',
  manual_intervention: '人工干预',
  quote_polling_paused: '行情轮询暂停',
  quote_polling_resumed: '行情轮询恢复',
  // 行情 / 周期线健康
  bar_gap: '行情断档',
  reconnect: '断线重连',
  no_quote_capability: '行情源不可回补',
  period_bar_fallback_aggregated: '周期线聚合兜底',
  daily_bar_freshness: '日线不新鲜',
  // 运行健康
  tick_too_slow: '主循环单轮过慢',
  formula_injection: '通达信锁超时',
  // 估值 / 账实核对
  price_unavailable: '估值价缺失',
  equity_deviation: '真实/虚拟净值偏差',
  cash_diff: '现金差异',
  external_cash_flow: '外部现金流',
  fill_price_deviation: '成交价偏离',
  out_of_pool_position: '池外持仓',
  // 盘前 / 资金
  pre_open_price_capability: '盘前定价能力不足',
  real_account_insufficient: '真实可用资金不足',
  // 确认点击未生效（行仍在『发送』）后按 deferred 重排
  order_requeued: '点击未生效重排',
  // watchdog 运行健康（engine_watchdog 每 30s 扫描）
  engine_stale: '引擎主循环停摆',
  client_offline: '交易客户端离线',
  market_data_stalled: '行情停滞',
  bridge_unreachable: '交易桥不可达',
  execution_stalled: '执行通道停滞',
  stop_inflight_orders: '停止时撤在途单',
  // 2026-12-15：T+1 可用量退化与周期边界回补/放弃
  t1_available_refresh_failed: 'T+1可用量刷新失败',
  t1_available_estimated: 'T+1可用量估算',
  period_boundary_missing: '周期边界缺失',
  period_bar_native_backfill: '周期线原生回补',
  // 后端全量词表补齐（2026-12-15：前端不再露英文代码）
  account_exclusive: '账户独占',
  adaptive_relax: '自适应放宽',
  adaptive_utilization: '自适应利用率',
  advance_close_enabled: '提前收盘已启用',
  advance_close_exec_price_fallback: '提前收盘执行价兜底',
  advance_close_exec_price_missing: '提前收盘执行价缺失',
  advance_close_unavailable: '提前收盘不可用',
  approval_queue: '审批队列',
  backfill_failed: '回补失败',
  blacklist_block: '黑名单拦截',
  bridge_deals_stale: '成交回报过期',
  bridge_order_manual_review: '桥委托需人工复核',
  bridge_order_untraceable: '桥委托无法追踪',
  bridge_slow: '桥响应缓慢',
  cage_unavailable: '价格笼子不可用',
  cancel_unconfirmed: '撤单未确认',
  cancel_unfilled_timeout: '未成交撤单超时',
  channel_qty_clamped: '通道数量钳制',
  claim_price_mismatch: '认领价不符',
  close_price_mismatch: '收盘价不符',
  confirm_failed_requeue: '确认失败重排',
  confirm_failed_terminal: '确认失败终止',
  daily_1m_cross_check: '日线与1m交叉校验',
  daily_bar_not_today: '日线非当日',
  daily_missing_minutes: '当日缺失分钟',
  deal_amount_missing: '成交金额缺失',
  deal_price_fallback: '成交价兜底',
  deferred_dropped_stale: '顺延单过期丢弃',
  deferred_expired: '顺延单已过期',
  deferred_extended: '顺延单已延期',
  deferred_recover_duplicate: '顺延恢复重复',
  deferred_recover_volume: '顺延恢复数量修正',
  deferred_waiting_first_bar: '顺延待首根K线',
  dividend_reinvest: '分红再投资',
  enable: '启用',
  engine_exclusive: '引擎独占',
  engine_owner_mismatch: '引擎归属不符',
  engine_owner_recovered: '引擎归属恢复',
  external_deal_unknown_direction: '外部成交方向未知',
  external_signal_disappeared: '外部信号消失',
  external_signal_price_drift: '外部信号价格偏离',
  fallback: '兜底',
  fill_price_unavailable: '成交价不可用',
  first_bar_open_missing: '首根K线开盘价缺失',
  first_trade_check: '首笔成交校验',
  gate_recheck_blocked: '门控复核拦截',
  half_day_calendar_degraded: '半日交易日历降级',
  health_suspend: '健康度暂停',
  host_recovered: '主站恢复',
  identity_block: '身份校验拦断',
  keyboard_exclusive: '键鼠通道独占',
  kill_switch: '紧急开关',
  label_gap_ledger: '标签缺口台账',
  late_fill_after_untraceable: '无法追踪后补成交',
  limit_unavailable: '涨跌停区间不可用',
  live_capital: '实盘资金',
  manual_trade: '人工成交',
  minute_gap: '分钟行情缺口',
  mode_change: '模式切换',
  no_attributable_portfolio: '无可归属组合',
  non_cancelable_window: '不可撤单时段',
  notice: '提示',
  open_check_timeout: '开盘检查超时',
  open_crossed_limit: '开盘穿越涨跌停',
  open_price_missing: '开盘价缺失',
  params_drift: '参数漂移',
  period_bar_freshness_skip: '周期线不新鲜跳过',
  period_signal_mode: '周期信号模式',
  pool_change: '股票池变更',
  pool_exit_holding: '持仓调出成分',
  position_cost_unknown: '持仓成本未知',
  protected_window_fallback: '保护时段兜底',
  reconcile_intraday: '盘中持仓对账',
  release_deadline: '释放截止',
  session_limit: '会话数量上限',
  signal_alert_retry_max: '信号告警重试耗尽',
  skip_cash: '跳过现金',
  snapshot_frozen: '快照冻结',
  split: '送转拆分',
  split_queue_lost_on_restart: '重启拆单队列丢失',
  suspend: '停牌',
  trade_mutex: '交易互斥',
  trading_calendar_degraded: '交易日历降级',
  unclaimed_orphan_filled: '未认领孤儿成交',
  health_resume: '健康度恢复',
  native_fallback: '原生分钟兜底',
  recovered: '已恢复',
}

const fmt = (v: unknown): string => (v === null || v === undefined ? '' : String(v))

/** 成本价展示：统一 3 位小数（后端计算/存储仍全精度）；
 *  avg_cost<=0 = 柜台成本为负/未知（B5），标注「成本未知」而非漂移现价。 */
function fmtCost(v: unknown): string {
  const n = Number(v)
  if (v === null || v === undefined || !Number.isFinite(n)) return ''
  if (n <= 0) return '未知'
  return n.toFixed(3)
}

/** 金额（市值）展示：统一 2 位小数（分为精度；后端计算/存储仍全精度）。 */
function fmtMoney(v: unknown): string {
  const n = Number(v)
  if (v === null || v === undefined || !Number.isFinite(n)) return ''
  return n.toFixed(2)
}

/** 委托:已提交/成交/部分成交/拒绝/撤单,读 trade_type + quantity/price 或 filled_*。 */
function formatOrder(data: Record<string, unknown>): string {
  const status = String(data.status || 'submitted')
  const stock = fmt(data.stock_code)
  const label = ORDER_STATUS_LABEL[status] || status
  if (status === 'rejected') {
    return `${label} ${stock} ${fmt(data.error_message)}`
  }
  if (status === 'submitted') {
    const t = tradeTypeLabel(data.trade_type)
    const price = data.price ? ` @ ${data.price}` : ''
    return `${t} ${stock} ${fmt(data.quantity)}股${price}`
  }
  // filled / partial
  return `${label} ${stock} ${fmt(data.filled_quantity)}股 @ ${fmt(data.filled_price)}`
}

/** 数值格式化：保留有效位，去掉多余尾零。 */
function fmtNum(v: unknown): string {
  if (v === null || v === undefined || v === '') return ''
  const n = Number(v)
  if (!Number.isFinite(n)) return fmt(v)
  // 比率类（0~1）转百分比更直观；其余保留至多 4 位有效小数。
  if (Math.abs(n) > 0 && Math.abs(n) < 1) return `${(n * 100).toFixed(2)}%`
  return String(Math.round(n * 10000) / 10000)
}

/**
 * 决策闸门事件 → 人类可读文本，例：
 * 「资金不足拒单 000001.SZ 需1000股/实发0股 阈值— 实际现金不足 — 开仓资金不足1手」
 * 调参时一眼看出：哪个闸门、哪只票、阈值 vs 实际、拦掉多少量、原因。
 */
function formatDecision(data: Record<string, unknown>): string {
  const gate = String(data.gate || '')
  // 人工干预不是「拦掉多少股」的闸门：requested/final 是虚拟/真实持仓量，
  // 直接展示后端组好的 message（含代码、虚拟、真实、差额、方向、原因），
  // 避免被渲染成「需0股/实发100股」误导。
  if (gate === 'manual_intervention') {
    return fmt(data.message) || gateLabel(gate)
  }
  const parts: string[] = [gateLabel(gate)]
  const stock = fmt(data.stock_code)
  if (stock) parts.push(stock)

  // 拦截量：请求 vs 实发（final=0 整单被拦；0<final<请求 缩量；final 缺省只报请求量）
  const req = data.requested_qty
  const fin = data.final_qty
  if (req !== null && req !== undefined && req !== '') {
    const finN = fin === null || fin === undefined || fin === '' ? null : Number(fin)
    if (finN === null) {
      parts.push(`${fmt(req)}股被拦`)
    } else if (finN === 0) {
      parts.push(`${fmt(req)}股被拦`)
    } else if (finN !== Number(req)) {
      parts.push(`需${fmt(req)}股/实发${fmt(fin)}股`)
    }
  }

  // 阈值 vs 实际（比率/数量）
  const pv = fmtNum(data.param_value)
  const av = fmtNum(data.actual_value)
  if (pv || av) {
    // max_positions_full：actual 是「已占名额（平台仓 + 在途/本 bar 排队）」，
    // 不是持仓数——空账户也会出现 actual=上限，故显式标注口径，避免误读。
    const suffix = gate === 'max_positions_full' ? '（阈值=名额上限，实际=已占名额）' : ''
    parts.push(`阈值${pv || '—'} 实际${av || '—'}${suffix}`)
  }

  const msg = fmt(data.message)
  if (msg) parts.push(msg)
  return parts.join(' ')
}

/** SSE 事件 → 人类可读日志文本。ping 返回空串(心跳不进日志)。 */
export function formatEvent(type: string, data: Record<string, unknown>): string {
  switch (type) {
    case 'signal':
      return `[${fmt(data.signal_type)}] ${fmt(data.signal_name)} ${fmt(data.stock_code)}`
    case 'order':
      return formatOrder(data)
    case 'trade': {
      const t = tradeTypeLabel(data.trade_type)
      const amount = data.amount ? ` 金额${data.amount}` : ''
      return `${t} ${fmt(data.stock_code)} ${fmt(data.quantity)}股 @ ${fmt(data.price)}${amount}`
    }
    case 'position':
      return `${fmt(data.stock_code)} ${fmt(data.quantity)}股 成本${fmtCost(data.avg_cost)} 市值${fmtMoney(data.market_value)}`
    case 'risk': {
      // rule 优先；rule 未登记时退回 gate 标签（同一批新增闸门的 rule 取值不唯一，
      // 例如 bar_gap 的 rule 是断线原因），最后才显示原始 key。
      const rule = fmt(data.rule)
      const label =
        RISK_RULE_LABEL[rule] ||
        (data.gate ? gateLabel(fmt(data.gate)) : '') ||
        rule
      return `${label}: ${fmt(data.message)}`
    }
    case 'decision':
      return formatDecision(data)
    case 'recovered': {
      // watchdog 恢复：rule 即事件名（engine_recovered / bridge_recovered …）
      const rule = fmt(data.rule)
      const label = RECOVERY_LABEL[rule] || '恢复'
      const msg = fmt(data.message)
      return msg ? `${label}: ${msg}` : label
    }
    case 'ping':
      return ''
    case 'notice':
      // 前端本地提示（如启动返回的非阻断告警）：原文进事件日志留档
      return fmt(data.message)
    default:
      return `${type}: ${JSON.stringify(data)}`
  }
}

let _id = 0

/** 生成全局递增日志条 id(SSE 事件本身无 id 字段,前端自增)。 */
export function nextEventId(): number {
  _id += 1
  return _id
}
