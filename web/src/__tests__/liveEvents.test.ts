import { describe, it, expect } from 'vitest'
import { formatEvent, gateLabel, GATE_LABEL, LAYER_LABEL, ACTION_LABEL, RISK_RULE_LABEL, RECOVERY_EVENT_TYPES, EVENT_TYPE_LABEL, EVENT_TYPE_COLOR, channelStateLabel, channelBadgeState } from '../utils/liveEvents'

describe('channelStateLabel', () => {
  it('maps online state to Chinese label', () => {
    expect(channelStateLabel(true)).toBe('在线')
    expect(channelStateLabel(false)).toBe('离线')
    expect(channelStateLabel(null)).toBe('未知')
    expect(channelStateLabel(undefined)).toBe('未知')
  })

  it('labels channel offline/recovered gates', () => {
    expect(gateLabel('channel_offline')).toBe('通道离线')
    expect(gateLabel('channel_recovered')).toBe('通道恢复')
  })
})

describe('channelBadgeState', () => {
  it('channel alarm wins over lagging heartbeat', () => {
    // 心跳仍 true（最长 60–90s 才翻），但 watchdog 已判客户端离线 → 立即红
    expect(channelBadgeState(true, [{ session_id: 5, rule: 'client_offline' }], 5)).toBe(false)
    expect(channelBadgeState(true, [{ session_id: 5, rule: 'market_data_stalled' }], 5)).toBe(false)
    expect(channelBadgeState(null, [{ session_id: 5, rule: 'bridge_unreachable' }], 5)).toBe(false)
  })

  it('ignores engine_stale and other sessions', () => {
    expect(channelBadgeState(true, [{ session_id: 5, rule: 'engine_stale' }], 5)).toBe(true)
    expect(channelBadgeState(null, [{ session_id: 9, rule: 'client_offline' }], 5)).toBe(null)
  })

  it('falls back to heartbeat and unknown', () => {
    expect(channelBadgeState(false, [], 5)).toBe(false)
    expect(channelBadgeState(true, [], 5)).toBe(true)
    expect(channelBadgeState(null, [], 5)).toBe(null)
    expect(channelBadgeState(null, [], null)).toBe(null)
  })
})

describe('formatEvent', () => {
  it('formats signal', () => {
    expect(formatEvent('signal', {
      signal_type: 'OPEN', signal_name: 'open_sig', stock_code: '600000.SH',
    })).toBe('[OPEN] open_sig 600000.SH')
  })

  it('formats order submitted (BUY/SELL)', () => {
    expect(formatEvent('order', {
      trade_type: 'BUY', stock_code: '600000.SH', status: 'submitted',
      quantity: 100, price: 10.5,
    })).toBe('买入 600000.SH 100股 @ 10.5')
    expect(formatEvent('order', {
      trade_type: 'SELL', stock_code: '600000.SH', status: 'submitted',
      quantity: 200, price: null,
    })).toBe('卖出 600000.SH 200股')
  })

  it('formats order filled/partial', () => {
    expect(formatEvent('order', {
      stock_code: '600000.SH', status: 'filled', filled_quantity: 100, filled_price: 10.5,
    })).toBe('成交 600000.SH 100股 @ 10.5')
    expect(formatEvent('order', {
      stock_code: '600000.SH', status: 'partial', filled_quantity: 50, filled_price: 10.5,
    })).toBe('部分成交 600000.SH 50股 @ 10.5')
  })

  it('formats order rejected with error', () => {
    expect(formatEvent('order', {
      stock_code: '600000.SH', status: 'rejected', error_message: 'bridge unavailable',
    })).toBe('拒绝 600000.SH bridge unavailable')
  })

  it('formats trade', () => {
    expect(formatEvent('trade', {
      trade_type: 'SELL', stock_code: '600000.SH', quantity: 100, price: 10.5, amount: 1050,
    })).toBe('卖出 600000.SH 100股 @ 10.5 金额1050')
  })

  it('formats position', () => {
    expect(formatEvent('position', {
      stock_code: '600000.SH', quantity: 600, avg_cost: 10.2, market_value: 6120,
    })).toBe('600000.SH 600股 成本10.200 市值6120.00')
  })

  it('formats position market_value to 2 decimals (no float tail)', () => {
    expect(formatEvent('position', {
      stock_code: '600000.SH', quantity: 600, avg_cost: 10.2,
      market_value: 30870.800010000003,
    })).toBe('600000.SH 600股 成本10.200 市值30870.80')
  })

  it('formats risk (max_drawdown / daily_loss)', () => {
    expect(formatEvent('risk', {
      rule: 'max_drawdown', message: '最大回撤熔断触发（累计 1 次）',
    })).toBe('最大回撤熔断: 最大回撤熔断触发（累计 1 次）')
    expect(formatEvent('risk', {
      rule: 'daily_loss', message: '日内亏损熔断触发，当日暂停新开仓',
    })).toBe('日内亏损熔断: 日内亏损熔断触发，当日暂停新开仓')
  })

  it('formats risk reconcile_mismatch (audit I-7 对账差异)', () => {
    expect(formatEvent('risk', {
      rule: 'reconcile_mismatch', stock_code: '600000.SH',
      message: '持仓对账差异 600000.SH：虚拟=1000 桥实际=800 差=200',
    })).toBe('持仓对账差异: 持仓对账差异 600000.SH：虚拟=1000 桥实际=800 差=200')
  })

  it('ping returns empty (skip)', () => {
    expect(formatEvent('ping', { time: '2026-08-05T14:30:00' })).toBe('')
  })
})

describe('formatEvent decision', () => {
  it('maps decision type to label/color', () => {
    expect(EVENT_TYPE_LABEL.decision).toBe('拦截')
    expect(EVENT_TYPE_COLOR.decision).toBe('purple')
  })

  it('gateLabel maps known gates and falls back to raw code', () => {
    expect(gateLabel('stop_loss')).toBe('止损')
    expect(gateLabel('insufficient_funds')).toBe('资金不足拒单')
    expect(gateLabel('max_positions_full')).toBe('名额已满')
    expect(gateLabel('some_unknown_gate')).toBe('some_unknown_gate')
  })

  it('GATE_LABEL covers the core backend gate vocabulary（含主从/现金增强，非穷举）', () => {
    const gates = [
      'stop_loss', 'take_profit', 'trailing_stop',
      'max_drawdown', 'daily_loss', 'risk_recover', 'halted_buy_strip',
      'halted_bar_no_price', 'slave_master_block', 'open_already_holding',
      'max_positions_full', 'reduce_qty_too_small', 'add_threshold_not_met',
      'add_count_exceeded', 'missing_strategy_risk',
      'open_qty_too_small', 'add_qty_too_small', 'insufficient_funds', 'order_shrunk',
      't1_clamp', 't1_insufficient',
      'after_close_block', 'non_trading_block', 'dup_skip', 'inflight_skip',
      'bridge_unavailable', 'bridge_rejected', 'approval_failed',
      // 主从策略 / 现金增强（portfolio.py）
      'slave_master_selling', 'cash_enhance_trigger', 'follow_master_sell',
    ]
    for (const g of gates) {
      expect(GATE_LABEL[g], `missing label for ${g}`).toBeTruthy()
    }
  })

  it('2026-12-15 前端词表全覆盖：gate/rule/layer/action 均返回中文，不露英文代码', () => {
    expect(gateLabel('engine_owner_mismatch')).toBe('引擎归属不符')
    expect(gateLabel('capital_pool')).toBe('资金池')
    expect(gateLabel('tdx_batch_confirm')).toBe('通达信批量确认')
    expect(gateLabel('some_new_gate')).toBe('some_new_gate')
    expect(RISK_RULE_LABEL.engine_owner_mismatch).toBe('引擎归属不符')
    expect(RISK_RULE_LABEL.kill_switch).toBe('紧急开关')
    expect(RISK_RULE_LABEL.deferred_expired).toBe('顺延单已过期')
    expect(LAYER_LABEL.execution).toBe('撮合执行')
    expect(LAYER_LABEL.finance).toBe('财务核算')
    expect(ACTION_LABEL.abandon).toBe('放弃')
    expect(ACTION_LABEL.rebalance).toBe('再平衡')
    expect(ACTION_LABEL.unadjudicated).toBe('未判定')
  })

  it('2026-12-15 新增 T+1 聚合/可用量退化/周期边界回补 gate 与 risk rule 均有中文标签', () => {
    expect(GATE_LABEL.limit_not_filled).toBe('限价未成交')
    expect(GATE_LABEL.t1_insufficient_recovered).toBe('T+1可用恢复')
    expect(GATE_LABEL.t1_available_fail_open).toBe('T+1可用量放行告警')
    expect(GATE_LABEL.t1_available_estimated).toBe('T+1可用量估算')
    expect(GATE_LABEL.period_boundary_abandoned).toBe('周期边界放弃')
    expect(GATE_LABEL.period_bar_backfill).toBe('周期线原生回补')
    expect(RISK_RULE_LABEL.t1_available_refresh_failed).toBeTruthy()
    expect(RISK_RULE_LABEL.t1_available_estimated).toBeTruthy()
    expect(RISK_RULE_LABEL.period_boundary_missing).toBeTruthy()
    expect(RISK_RULE_LABEL.period_bar_native_backfill).toBeTruthy()
  })

  it('补齐词汇：主从清仓/现金增强/跟随平仓 gate + formula 层 + error 动作（audit M1）', () => {
    // portfolio.py:246 从策略 OPEN 拦截：主策略本 bar 同步清仓，禁止同 bar 买入
    expect(GATE_LABEL.slave_master_selling).toBe('主策略清仓禁开仓')
    // portfolio.py:432 现金管理增强触发（预留接口）
    expect(GATE_LABEL.cash_enhance_trigger).toBe('现金增强触发')
    // portfolio.py:821 follow_master：master 已不再持有，slave 同步全平
    expect(GATE_LABEL.follow_master_sell).toBe('跟随主策略平仓')
    // signal_monitor.py:184 公式运行错误的层
    expect(LAYER_LABEL.formula).toBe('公式计算')
    // signal_monitor.py:185 公式运行报错动作
    expect(ACTION_LABEL.error).toBe('运行错误')
  })

  it('formats insufficient_funds with blocked qty and message', () => {
    const text = formatEvent('decision', {
      gate: 'insufficient_funds', layer: 'capital_gate', action: 'reject',
      stock_code: '000001.SZ', requested_qty: 1000, final_qty: 0,
      message: '开仓资金不足1手',
    })
    expect(text).toBe('资金不足拒单 000001.SZ 1000股被拦 开仓资金不足1手')
  })

  it('formats order_shrunk with requested vs final qty', () => {
    const text = formatEvent('decision', {
      gate: 'order_shrunk', layer: 'capital_gate', action: 'shrink',
      stock_code: '600000.SH', requested_qty: 1000, final_qty: 300,
    })
    expect(text).toContain('资金不足缩量 600000.SH 需1000股/实发300股')
  })

  it('formats threshold vs actual as percentage for ratio params', () => {
    const text = formatEvent('decision', {
      gate: 'stop_loss', layer: 'strategy_risk', action: 'trigger',
      stock_code: '000001.SZ', param_name: 'stop_loss_ratio',
      param_value: 0.05, actual_value: 0.052,
      message: '亏损 5.2% 超止损线 5%',
    })
    expect(text).toContain('止损 000001.SZ')
    expect(text).toContain('阈值5.00% 实际5.20%')
    expect(text).toContain('亏损 5.2% 超止损线 5%')
  })

  it('formats max_drawdown halt without qty', () => {
    const text = formatEvent('decision', {
      gate: 'max_drawdown', layer: 'portfolio_risk', action: 'halt',
      param_name: 'max_drawdown', param_value: 0.2, actual_value: 0.21,
      message: '回撤 21.0% 超熔断线 20.0%',
    })
    expect(text).toBe('最大回撤熔断 阈值20.00% 实际21.00% 回撤 21.0% 超熔断线 20.0%')
  })

  it('formats max_positions_full with count threshold (non-ratio number)', () => {
    const text = formatEvent('decision', {
      gate: 'max_positions_full', layer: 'signal_gate', action: 'block',
      stock_code: '600000.SH', param_name: 'max_positions',
      param_value: 5, actual_value: 5,
    })
    expect(text).toContain('名额已满 600000.SH')
    // actual 是「已占名额」而非持仓数：文案必须显式标注口径
    expect(text).toContain('阈值5 实际5（阈值=名额上限，实际=已占名额）')
  })

  it('formats manual_intervention (人工干预) as backend message, not blocked qty', () => {
    const message = '人工干预：600000.SH 虚拟=1000 真实=600 差额=-400 方向=减少'
      + ' 原因=柜台少于虚拟台账（人工卖出/转出）（bridge_mirror）'
    expect(gateLabel('manual_intervention')).toBe('人工干预')
    const text = formatEvent('decision', {
      gate: 'manual_intervention', layer: 'live_gate', action: 'notice',
      stock_code: '600000.SH', requested_qty: 1000, final_qty: 600, message,
    })
    // 不得渲染成「需1000股/实发600股」（那不是被拦的委托量）
    expect(text).toBe(message)
    expect(text).not.toContain('股被拦')
  })
})

// ===== 契约守护：后端实际会发的 token 必须在前端有中文标签 =====
// 后端新增 token 却没补标签 → 工作台会直接露英文 key。新增后端 token 时同步补这里。
const BACKEND_RISK_RULES = [
  'max_drawdown', 'daily_loss', 'reconcile_mismatch', 'manual_intervention',
  'quote_polling_paused', 'quote_polling_resumed',
  'bar_gap', 'period_bar_fallback_aggregated', 'daily_bar_freshness',
  'tick_too_slow', 'formula_injection',
  'price_unavailable', 'equity_deviation', 'cash_diff', 'external_cash_flow',
  'fill_price_deviation', 'out_of_pool_position',
  'pre_open_price_capability', 'real_account_insufficient',
  'engine_stale', 'client_offline', 'market_data_stalled',
  'bridge_unreachable', 'execution_stalled', 'stop_inflight_orders',
]
// 后端 gate 字面量（"gate": "x" / gate="x"）与 _rec("x", ...) 口径的并集
const BACKEND_GATES = [
  'stop_loss', 'take_profit', 'trailing_stop', 'risk_recover', 'halted_buy_strip',
  'halted_bar_no_price', 'slave_master_block', 'open_already_holding', 'max_positions_full',
  'max_holdings', 'reduce_qty_too_small', 'add_threshold_not_met', 'add_count_exceeded',
  'add_cost_unknown', 'risk_cooldown', 'missing_strategy_risk',
  'open_qty_too_small', 'add_qty_too_small', 'insufficient_funds', 'order_shrunk',
  'after_close_block', 'non_trading_block', 'dup_skip', 'inflight_skip',
  'bridge_unavailable', 'bridge_rejected', 'approval_failed',
  'slave_master_selling', 'cash_enhance_trigger', 'follow_master_sell',
  'manual_intervention',
  'pre_open_auction', 'pre_open_price_mode', 'deferred_release', 'submit_price',
  'period_bar_freshness', 'period_bar_fallback', 'daily_bar_freshness',
  'signal_bar_date', 'bar_gap', 'out_of_pool_position', 'inflight_sell', 'sell_scope',
  'valuation_missing_price', 'tq_lock_timeout', 'loop_saturation',
  'equity_deviation', 'cash_share_scale', 'cash_diff', 'cash_flow',
  'fill_price_deviation', 'claim_price_mismatch', 'channel_offline', 'channel_recovered',
  'signal', 'trading_session', 'price_limit', 'no_market_data',
  'volume_cap_shrink', 'volume_cap_defer',
  'params_drift', 'exposure_cap', 'max_single_position', 'min_cash_reserve',
  'order_amount_cap', 'risk_sell_residual', 'requote', 'insufficient_cash',
  'after_close_defer', 'keyboard_exclusive', 'trade_mutex', 'peak_seed', 'split_children_lost',
  // 组合门控 / 资金释放 / 量能 / 拆分 / 应急（第二轮全量对账）
  'approval', 'awaiting_fund_release', 'bar_processed',
  'capital_quota_below_lot', 'capital_quota_exhausted', 'capital_quota_shrink',
  'corporate_ex_dividend', 'corporate_suspend', 'duplicate_signal',
  'ex_dividend_data_unavailable', 'external_covered',
  'fund_release', 'fund_release_deadline', 'fund_release_price_cap', 'fund_release_shrink',
  'industry_bear_reduce', 'industry_cap', 'industry_gate', 'industry_overbought',
  'manual_review', 'market_gate', 'market_gate_bear_reduce', 'market_gate_recheck',
  'order_amount_cap_price', 'pool_pit_out_of_pool', 'pool_pit_uncovered',
  'position_full', 'risk_chase', 'risk_chase_deadline', 'risk_duplicate_superseded',
  'rotation_replaced', 'rotation_signal_weak', 'submit_error',
  'volume_cap', 'volume_residual',
  'account_risk_halt', 'global_emergency', 'global_emergency_dry_run',
  // 等权 / 参与率 / 容量模型（2026-12-23）
  'equal_weight_batch', 'equal_weight_allocate', 'single_position_over_cap',
  'participation_fill', 'participation_sell_fill',
  'participation_defer', 'participation_sell_defer',
  'participation_expired', 'participation_sell_expired',
  'participation_sell_blocked', 'participation_bar_volume_capped',
  'participation_amount_capped', 'participation_buy_cancelled_by_sell',
  'participation_daily_fallback', 'participation_no_history',
  'minute_slice_rejected', 'volume_limit_ignored_by_capacity_model',
]
const BACKEND_ACTIONS = [
  'alert', 'apply', 'approve', 'block', 'cancel', 'cancel_requeue', 'error',
  'fallback', 'forced', 'reject', 'requeue', 'retry', 'scale', 'skip', 'trigger',
  'ack', 'allow', 'carry', 'defer', 'halt', 'refresh', 'release', 'replay',
  'shrink', 'strip', 'unrecoverable', 'recompute', 'bias', 'recover', 'partial',
  'timeout', 'clamp', 'notice', 'drop',
  // 第二轮全量对账
  'abort', 'approval_only', 'daily_fallback', 'enqueue', 'expire', 'extend',
  'fail_open', 'keep', 'protect_limit', 'reduce', 'release_blocked',
  'release_error', 'rollback', 'split',
]

describe('后端 token 的中文标签契约', () => {
  it('RISK_RULE_LABEL 覆盖后端全部 risk rule', () => {
    for (const rule of BACKEND_RISK_RULES) {
      expect(RISK_RULE_LABEL[rule], `缺 risk rule 标签: ${rule}`).toBeTruthy()
    }
  })

  it('GATE_LABEL 覆盖后端全部 gate', () => {
    for (const gate of BACKEND_GATES) {
      expect(GATE_LABEL[gate], `缺 gate 标签: ${gate}`).toBeTruthy()
    }
  })

  it('ACTION_LABEL 覆盖后端全部 action', () => {
    for (const action of BACKEND_ACTIONS) {
      expect(ACTION_LABEL[action], `缺 action 标签: ${action}`).toBeTruthy()
    }
  })

  // 等权 / 参与率 / 容量模型（2026-12-23）：事件表不得露出英文 key
  it('等权与参与率事件的中文标签', () => {
    expect(gateLabel('equal_weight_batch')).toBe('等权批次定量')
    expect(gateLabel('equal_weight_allocate')).toBe('等权批次分配')
    expect(gateLabel('single_position_over_cap')).toBe('超单仓上限（只告警不削仓）')
    expect(ACTION_LABEL.price_drift).toBe('价格漂移')
    expect(ACTION_LABEL.buy_stacking).toBe('买入叠加')
    expect(gateLabel('participation_fill')).toBe('参与率成交（买入）')
    expect(gateLabel('participation_sell_fill')).toBe('参与率成交（卖出）')
    expect(gateLabel('participation_defer')).toBe('参与率残量顺延（买入）')
    expect(gateLabel('participation_sell_defer')).toBe('参与率残量顺延（卖出）')
    expect(gateLabel('participation_expired')).toBe('参与率残量作废（买入）')
    expect(gateLabel('participation_sell_expired')).toBe('参与率残量作废（卖出）')
    expect(gateLabel('participation_sell_blocked')).toBe('参与率卖出不可卖')
    expect(gateLabel('participation_bar_volume_capped')).toBe('单 bar 物理上限钳量')
    expect(gateLabel('minute_slice_rejected')).toBe('分钟脏根整根跳过')
    expect(gateLabel('participation_buy_cancelled_by_sell')).toBe('同日卖出取消买单')
    expect(gateLabel('volume_limit_ignored_by_capacity_model')).toBe('量闸被容量模型替代')
    expect(ACTION_LABEL.fill).toBe('成交')
    // 未登记 gate 仍回退原始 key
    expect(gateLabel('participation_unknown_x')).toBe('participation_unknown_x')
  })
})

describe('watchdog 恢复事件', () => {
  it('5 类恢复事件都注册为独立 recovered 日志类型', () => {
    expect(RECOVERY_EVENT_TYPES).toEqual([
      'engine_recovered', 'execution_recovered', 'bridge_recovered',
      'market_data_recovered', 'client_recovered',
    ])
    expect(EVENT_TYPE_LABEL.recovered).toBe('恢复')
    expect(EVENT_TYPE_COLOR.recovered).toBe('green')
  })

  it('formatEvent 把恢复事件翻译成中文（无 message 只出标签）', () => {
    expect(formatEvent('recovered', { rule: 'engine_recovered', message: '主循环恢复' }))
      .toBe('引擎恢复: 主循环恢复')
    expect(formatEvent('recovered', { rule: 'bridge_recovered' })).toBe('交易桥恢复')
    expect(formatEvent('recovered', { rule: 'market_data_recovered' })).toBe('行情恢复')
    expect(formatEvent('recovered', { rule: 'client_recovered' })).toBe('客户端恢复')
    expect(formatEvent('recovered', { rule: 'execution_recovered' })).toBe('执行恢复')
    expect(formatEvent('recovered', { rule: 'unknown_recovered' })).toBe('恢复')
  })
})
