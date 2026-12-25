from datetime import datetime, date, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import polars as pl

from core.engine.backtest_engine import (
    BacktestEngine, build_execution_audit, build_open_reject_counterfactuals)
from core.engine.portfolio import Portfolio
from core.engine.strategy_context import StrategyContext
from core.engine.risk_manager import StrategyRiskManager, PortfolioRiskManager
from core.engine.execution_engine import SimulatedDispatcher
from core.engine.position import Position
from core.engine.event import BarEvent
from tq_iquant_shared.constants import SignalType, TradeType


def _klines(stock_code, rows):
    """构造 Mock klines：单股票单周期日线 polars DataFrame。

    rows: [(date, open, high, low, close, volume), ...]
    """
    df = pl.DataFrame({
        "datetime": [r[0] for r in rows],
        "Open": [r[1] for r in rows],
        "High": [r[2] for r in rows],
        "Low": [r[3] for r in rows],
        "Close": [r[4] for r in rows],
        "Volume": [r[5] for r in rows],
    })
    return {stock_code: {"1d": df}}


def _portfolio_with_strategy(stop_loss=Decimal("0.05"),
                             trailing=Decimal("0"),
                             exit_mode="live", time_stop_bars=None):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=stop_loss,
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=trailing,
        exit_mode=exit_mode,
        time_stop_bars=time_stop_bars,
    )
    port.strategies.append(ctx)
    return port, ctx


def test_run_minimal_buy_then_stop_loss():
    """3 根日线 bar：bar1 触发 BUY→bar2 open 成交→bar2 close 亏损触发 STOP_LOSS→bar3 open 成交 SELL。
    产出 2 笔 trades + 3 个 snapshots。"""
    stock = "000001.SZ"
    # bar1(7/29): open=10, close=10.2 → on_bar 触发 BUY(OPEN 信号)
    # bar2(7/30): open=10.2 成交 BUY；close=9.0 → 亏损 11.8% > 5% 触发 STOP_LOSS
    # bar3(7/31): open=9.0 成交 SELL（T+1 允许：7/31 > 7/30）
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
        (datetime(2026, 7, 31), Decimal("9.0"), Decimal("9.2"), Decimal("8.8"), Decimal("9.1"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()

    # signal_cache：bar1 触发 OPEN，bar2/bar3 无公式触发
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    # open 价表供 SimulatedDispatcher 成交（成交价取 price_index 的 Open 列）
    engine = BacktestEngine()
    result = engine.run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    snapshots = result["snapshots"]
    # 2 笔成交：BUY @10.2，SELL @9.0
    assert len(trades) == 2
    assert trades[0].trade_type == TradeType.BUY
    assert trades[0].price == Decimal("10.2")
    assert trades[1].trade_type == TradeType.SELL
    assert trades[1].price == Decimal("9.0")
    # 信号来源透传：BUY 来自公式 open_sig(OPEN)，SELL 来自风控 stop_loss(STOP_LOSS)
    assert trades[0].signal_name == "open_sig"
    assert trades[0].signal_type == SignalType.OPEN
    assert trades[1].signal_name == "stop_loss"
    assert trades[1].signal_type == SignalType.STOP_LOSS
    # 3 个日终快照
    assert len(snapshots) == 3
    # 末态：已清仓，cash = 100000 - 买入支出 + 卖出回款
    pos = ctx.positions[stock]
    assert pos.quantity == 0
    # 买入 1000 股 @10.2，金额 10200；卖出 1000 股 @9.0，金额 9000
    # cash = 100000 - (10200 + 买入费用) + (9000 - 卖出费用)
    assert port.account.cash < Decimal("100000")  # 亏损，现金减少


def test_run_collects_decision_events():
    """run 内建 DecisionRecorder 并注入组合/执行引擎：止损触发事件随 result['decisions'] 返回。

    复用 test_run_minimal_buy_then_stop_loss 的行情：bar2 close=9.0 亏损 11.8% > 5%
    → 记录一条 stop_loss(strategy_risk/trigger) 闸门事件，字段带策略/股票/阈值/实际。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
        (datetime(2026, 7, 31), Decimal("9.0"), Decimal("9.2"), Decimal("8.8"), Decimal("9.1"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    decisions = result["decisions"]
    stop = [d for d in decisions if d["gate"] == "stop_loss"]
    assert len(stop) == 1
    ev = stop[0]
    assert ev["layer"] == "strategy_risk" and ev["action"] == "trigger"
    assert ev["strategy_id"] == 1 and ev["stock_code"] == stock
    assert ev["param_name"] == "stop_loss_ratio" and ev["param_value"] == 0.05
    assert ev["actual_value"] is not None and ev["actual_value"] >= 0.05
    # run 结束后 recorder 已 drain 干净（结果事件即全量）
    assert isinstance(decisions, list) and len(decisions) >= 1


def test_run_no_signal_no_trade():
    """无信号触发 → 0 笔 trades，快照数 = bar 数。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
    }
    engine = BacktestEngine()
    result = engine.run(port, klines=klines, signal_cache=cache)

    assert result["trades"] == []
    assert len(result["snapshots"]) == 2
    # 全程无交易，现金不变
    assert port.account.cash == Decimal("100000")



def test_run_reports_progress_increments():
    """run 运行中通过 on_progress 上报 0–100 递增整数，末值 100（#10）。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29) + timedelta(days=k), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000)
        for k in range(5)
    ])
    port, ctx = _portfolio_with_strategy()
    seen = []
    BacktestEngine().run(port, klines=klines, signal_cache={}, on_progress=seen.append)
    assert seen and seen == sorted(seen)
    assert seen[-1] == 100


def _buy_trade(price, quantity, trade_time):
    """构造 BUY TradeEvent 用于预置持仓。"""
    from core.engine.event import TradeEvent
    return TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code="000001.SZ",
        trade_type=TradeType.BUY, price=Decimal(price), quantity=quantity,
        amount=Decimal(price) * quantity, commission=Decimal("0"),
        stamp_duty=Decimal("0"), trade_time=trade_time,
    )


def test_run_breaker_triggers_on_drawdown_and_halts_next_bar_buy():
    """预置持仓后让组合回撤破 20% → 熔断触发；次日 ADD 加仓买单被剥（无 BUY trade）。

    构造：预置 2000 股 @40（市值 80000）+ 现金 20000 = 总值 100000（峰值）。
    bar1 close=30 → 市值 60000 + 现金 20000 = 80000 → 回撤 20% → update 触发熔断。
    bar1 同时触发 ADD 信号 → 生成 bar1 BUY 订单（下一 bar open 成交）。
    bar2 open=30 执行 bar1 的 BUY 订单（熔断前已生成，仍成交）。
    bar2 close=30 → update 已熔断；bar2 ADD 信号 → on_bar 因熔断剥 BUY（无新订单）。
    最终 bar2 无新增 BUY trade（熔断生效）。

    注：加仓信号用 ADD（非 OPEN）——OPEN 只开新仓，对已持仓本票直接忽略（见 portfolio._signal_to_order）。
    """
    stock = "000001.SZ"
    # 4 根 bar，价格从 40 跌到 30 触发回撤
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("40"), Decimal("40"), Decimal("40"), Decimal("40"), 1000),
        (datetime(2026, 7, 30), Decimal("30"), Decimal("30"), Decimal("30"), Decimal("30"), 1000),
        (datetime(2026, 7, 31), Decimal("30"), Decimal("30"), Decimal("30"), Decimal("30"), 1000),
        (datetime(2026, 8, 1), Decimal("30"), Decimal("30"), Decimal("30"), Decimal("30"), 1000),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.5"))  # 止损放宽避免抢跑
    # 加仓用 ADD（OPEN 只开新仓、对已持仓本票直接忽略）：放低加仓阈值/次数，
    # 使每根 bar 都对已持仓票发出 ADD 买单，以验证熔断后 BUY 被剥。
    ctx.add_position_threshold = Decimal("0")
    ctx.max_add_count = 10
    ctx.formula_signals = [
        {"signal_name": "add_sig", "signal_type": SignalType.ADD, "trigger_value": 1},
    ]

    # 预置持仓 2000 股 @40，现金调整到 20000
    pos = ctx.positions.setdefault(stock, Position(stock))
    pos.apply_trade(_buy_trade("40", 2000, datetime(2026, 7, 28, 9, 30)))
    port.account.cash = Decimal("20000")  # 总值 80000+20000=100000

    # 每根 bar 都触发 ADD（对已持仓票加仓）
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "add_sig", "signal_type": SignalType.ADD, "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "add_sig", "signal_type": SignalType.ADD, "value": 1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "add_sig", "signal_type": SignalType.ADD, "value": 1}],
        (1, stock, datetime(2026, 8, 1)): [{"name": "add_sig", "signal_type": SignalType.ADD, "value": 1}],
    }

    engine = BacktestEngine()
    result = engine.run(port, klines=klines, signal_cache=cache)

    # bar1(7/29) 收盘价 40 → 峰值 100000，无回撤；ADD 生成 bar1 订单（bar2 open 成交 #1）。
    # bar2(7/30) 收盘价 30 → 总值 80000，回撤 20% → update 触发熔断；
    #   bar2 on_bar 的 ADD 订单在熔断前生成（update 在 on_bar 后）→ bar3 open 成交 #2。
    # bar3/bar4 on_bar：熔断已激活 → ADD BUY 被剥，无新订单 → 无第 3 笔成交。
    assert port.risk_manager.consecutive_drawdown_triggers >= 1
    assert port.risk_manager.circuit_breaker_active is True
    buy_trades = [t for t in result["trades"] if t.trade_type == TradeType.BUY]
    assert len(buy_trades) == 2  # 仅熔断生效前两笔；后续被剥


def test_daily_loss_halts_next_day_and_recovers_after():
    """daily_loss「当日暂停，次日恢复」在日线回测中正确落位（熔断 off-by-one 修复）。

    旧实现：update() 在 on_bar 之后跨日补算 daily_loss → 暂停日 B 首根 bar 的
    on_bar 未剥（日线周期整日失效），恢复日 C 首根 bar 却仍被剥。
    新实现：enter_day() 在 on_bar 之前补算 → 暂停日 B 整日剥 BUY、恢复日 C 不剥。

    场景：预置 2000 股 @40 + 现金 20000 = 总值 100000（7/30 收盘基准）。
    7/31 收盘跌到 30 → 总值 80000，日内 -20% ≥ 5% → 触发 daily_loss。
    8/1 暂停日（on_bar 剥 ADD）、8/2 恢复日（不再剥）。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 30), Decimal("40"), Decimal("40"), Decimal("40"), Decimal("40"), 1000),
        (datetime(2026, 7, 31), Decimal("40"), Decimal("40"), Decimal("30"), Decimal("30"), 1000),
        (datetime(2026, 8, 1), Decimal("30"), Decimal("30"), Decimal("30"), Decimal("30"), 1000),
        (datetime(2026, 8, 2), Decimal("30"), Decimal("30"), Decimal("30"), Decimal("30"), 1000),
    ])
    # max_drawdown 抬高到 50%，隔离 daily_loss（20% 回撤不触发熔断，避免干扰剥单归属）
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.5"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1d", capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.2"), trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    ctx.add_position_threshold = Decimal("0")
    ctx.max_add_count = 10
    ctx.formula_signals = [
        {"signal_name": "add_sig", "signal_type": SignalType.ADD, "trigger_value": 1},
    ]
    pos = ctx.positions.setdefault(stock, Position(stock))
    pos.apply_trade(_buy_trade("40", 2000, datetime(2026, 7, 29, 9, 30)))
    port.account.cash = Decimal("20000")  # 总值 80000+20000=100000

    cache = {
        (1, stock, t): [{"name": "add_sig", "signal_type": SignalType.ADD, "value": 1}]
        for t in (datetime(2026, 7, 30), datetime(2026, 7, 31),
                  datetime(2026, 8, 1), datetime(2026, 8, 2))
    }

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    # 触发日在亏损日 7/31
    assert port.risk_manager.daily_loss_trigger_date == date(2026, 7, 31)
    # 剥单只发生在暂停日 8/1（旧实现：剥在恢复日 8/2、暂停日 8/1 漏剥）
    strips = [d for d in result["decisions"] if d["gate"] == "halted_buy_strip"]
    strip_dates = {d["bar_time"].date() for d in strips}
    assert strip_dates == {date(2026, 8, 1)}, strip_dates
    # 恢复事件在恢复日 8/2（暂停日后一个交易日）
    recovers = [d for d in result["decisions"] if d["gate"] == "risk_recover"]
    assert {d["bar_time"].date() for d in recovers} == {date(2026, 8, 2)}


def _portfolio_two_strategies():
    """两策略组合：s1 capital_ratio=0.6，s2=0.4，各自有公式信号。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.5"), daily_loss_limit=Decimal("0.5"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    for sid, ratio in [(1, Decimal("0.6")), (2, Decimal("0.4"))]:
        ctx = StrategyContext(
            strategy_id=sid, period="1d",
            capital_ratio=ratio, max_positions=5,
        )
        ctx.formula_signals = [
            {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
        ]
        ctx.strategy_risk = StrategyRiskManager(
            stop_loss_ratio=Decimal("0.5"),
            take_profit_ratio=Decimal("0.5"),
            trailing_stop_ratio=Decimal("0"),
        )
        port.strategies.append(ctx)
    return port


def test_strategy_snapshots_additivity():
    """两策略快照：每日 Σ(策略总净值) == 组合总净值（现金按 ratio 归一化分摊）。
    无交易时各策略市值=0，分摊现金之和 = 组合现金，故 Σ策略净值 = 组合现金 = 组合净值。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
    ])
    port = _portfolio_two_strategies()
    # 无信号 → 无交易，全程纯现金
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
    }

    engine = BacktestEngine()
    result = engine.run(port, klines=klines, signal_cache=cache)

    strategy_snaps = result["strategy_snapshots"]
    # 两个策略各 2 个快照
    assert set(strategy_snaps.keys()) == {1, 2}
    assert len(strategy_snaps[1]) == 2 and len(strategy_snaps[2]) == 2

    # 可加性：每日 Σ策略净值 == 组合净值
    portfolio_snaps = result["snapshots"]
    for i in range(2):
        s1 = strategy_snaps[1][i]["total_value"]
        s2 = strategy_snaps[2][i]["total_value"]
        p = portfolio_snaps[i]["total_value"]
        assert s1 + s2 == p  # 纯现金 + 市值0，精确相等


def test_strategy_evaluations_present():
    """有交易的策略 → strategy_evaluations 含该策略的评估（total_return 等非空）。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
        (datetime(2026, 7, 31), Decimal("9.0"), Decimal("9.2"), Decimal("8.8"), Decimal("9.1"), 1000),
    ])
    port = _portfolio_two_strategies()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    engine = BacktestEngine()
    result = engine.run(port, klines=klines, signal_cache=cache)

    # s1 有交易（BUY@10.2），其评估应存在
    sev = result["strategy_evaluations"]
    assert 1 in sev
    assert sev[1].get("total_return") is not None
    # s2 无交易，快照不足或全现金 → 评估存在但指标可能为 None/0
    assert "total_trades" in sev.get(2, {}) or 2 not in sev


def test_benchmark_filled_into_snapshots_and_evaluated():
    """传 benchmark_data={date: Decimal} → 每个 portfolio 快照带 benchmark_value，
    且 evaluations.benchmark_return 反映基准涨跌（首末日 close 之比）。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
        (datetime(2026, 7, 31), Decimal("9.0"), Decimal("9.2"), Decimal("8.8"), Decimal("9.1"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    # 基准指数：1000 → 1100（+10%）
    benchmark_data = {
        datetime(2026, 7, 29).date(): Decimal("1000"),
        datetime(2026, 7, 30).date(): Decimal("1050"),
        datetime(2026, 7, 31).date(): Decimal("1100"),
    }

    engine = BacktestEngine()
    result = engine.run(
        port, klines=klines, signal_cache=cache,
        benchmark_data=benchmark_data,
    )

    # 每个组合快照都带 benchmark_value
    snaps = result["snapshots"]
    assert len(snaps) == 3
    assert [s["benchmark_value"] for s in snaps] == [
        Decimal("1000"), Decimal("1050"), Decimal("1100"),
    ]
    # benchmark_return = (1100-1000)/1000 = 0.1
    ev = result["evaluations"]
    assert ev["benchmark_return"] == Decimal("0.1000")


def test_no_benchmark_data_no_curve():
    """不传 benchmark_data → 快照和收益均为 None，不伪装成基准收益 0%。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
    }

    engine = BacktestEngine()
    result = engine.run(
        port, klines=klines, signal_cache=cache
    )

    snaps = result["snapshots"]
    assert all(s["benchmark_value"] is None for s in snaps)
    assert result["evaluations"]["benchmark_return"] is None



def test_strategy_snapshots_additivity_with_suspended_stock():
    """停牌/缺 bar 时，策略层市值必须与组合层同口径（缺席持仓沿用昨收而非按 0），
    保证 Σ策略市值 == 组合市值。回归 2026-08-25：旧 _strategy_snapshots 对不在
    bar.stocks 的持仓 continue 当 0，与已修复的 total_value 口径分叉。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)

    def _ctx(sid, code, qty, cost):
        c = StrategyContext(
            strategy_id=sid, period="1d",
            capital_ratio=Decimal("0.5"), max_positions=5,
        )
        c.formula_signals = []
        c.strategy_risk = StrategyRiskManager(
            stop_loss_ratio=Decimal("0.2"), take_profit_ratio=Decimal("0.2"),
            trailing_stop_ratio=Decimal("0"),
        )
        p = Position(code)
        p.quantity = qty
        p.avg_cost = Decimal(str(cost))
        c.positions[code] = p
        return c

    # 策略1 持 A(1000@10)，策略2 持 B(5000@10)；现金 40000，总市值应恒为 100000
    port.strategies.append(_ctx(1, "000001.SZ", 1000, 10))
    port.strategies.append(_ctx(2, "600000.SH", 5000, 10))
    port.account.cash = Decimal("40000")

    # 先给全量 bar 建立两只票的价格快照
    full = BarEvent(stocks={
        "000001.SZ": {"open": Decimal("10"), "high": Decimal("10"),
                      "low": Decimal("10"), "close": Decimal("10"), "volume": 1},
        "600000.SH": {"open": Decimal("10"), "high": Decimal("10"),
                      "low": Decimal("10"), "close": Decimal("10"), "volume": 1},
    }, bar_time=datetime(2026, 8, 24))
    port.total_value(full)

    # 次日 B 停牌：bar 只含 A，B 缺席 → 应按昨收 10 估，策略2 市值不塌
    suspended = BarEvent(stocks={
        "000001.SZ": {"open": Decimal("10"), "high": Decimal("10"),
                      "low": Decimal("10"), "close": Decimal("10"), "volume": 1},
    }, bar_time=datetime(2026, 8, 25))

    snaps = BacktestEngine()._strategy_snapshots(port, suspended, date(2026, 8, 25))
    by_id = {s["target_id"]: s for s in snaps}
    # 两只各 10000 市值（A=1000×10，B=5000×10 沿用昨收）
    assert by_id[1]["market_value"] == Decimal("10000")
    assert by_id[2]["market_value"] == Decimal("50000")
    # 可加性：Σ策略持仓市值 == 组合层持仓市值（total_value - 现金）
    holdings_sum = sum((s["market_value"] for s in snaps), Decimal("0"))
    assert holdings_sum == port.total_value(suspended) - port.account.cash
    assert port.total_value(suspended) == Decimal("100000")


def test_strategy_equity_equals_portfolio_for_single_strategy():
    """单策略组合：策略级净值序列必须与组合级逐位相同（新口径下唯一策略拥有全部现金）。

    旧口径下这也成立，但只在「现金按比例切分」这一种情形下；本用例锁定新口径
    （策略独立现金账）不改变单策略语义。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("9.8"), Decimal("10.4"), 1000),
        (datetime(2026, 7, 31), Decimal("10.4"), Decimal("10.8"), Decimal("10.1"), Decimal("10.6"), 1000),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.5"))
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    s_snaps = result["strategy_snapshots"][1]
    p_snaps = result["snapshots"]
    assert len(s_snaps) == len(p_snaps) == 3
    for s, p in zip(s_snaps, p_snaps):
        assert s["total_value"] == p["total_value"]
        assert s["cash"] == p["cash"]
        assert s["market_value"] == p["market_value"]
    # 指标同源：策略级总收益 == 组合级总收益
    assert (result["strategy_evaluations"][1]["total_return"]
            == result["evaluations"]["total_return"])


def _portfolio_two_strategies_equal():
    """两策略组合各 50%（initial_capital=100000 → 各 50000 期初现金）。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.5"), daily_loss_limit=Decimal("0.5"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    for sid in (1, 2):
        ctx = StrategyContext(
            strategy_id=sid, period="1d",
            capital_ratio=Decimal("0.5"), max_positions=5,
        )
        ctx.formula_signals = [
            {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
        ]
        ctx.strategy_risk = StrategyRiskManager(
            stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.5"),
            trailing_stop_ratio=Decimal("0"),
        )
        port.strategies.append(ctx)
    return port


def test_two_strategy_ledger_additive_and_metrics_sane():
    """双策略各 50%：Σ策略净值 == 组合净值；有交易的策略波动率合理（非旧口径的 227%）。

    旧口径（组合现金按比例切分）在组合一买入后，50% 策略的净值从 4.7 万塌到几百元，
    波动率 227%、回撤 41.83%；新口径下 s1 用自有现金买入，净值曲线随持仓价格波动。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.2"), Decimal("9.8"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.1"), Decimal("9.7"), Decimal("9.9"), 1000),
        (datetime(2026, 7, 31), Decimal("9.9"), Decimal("10.3"), Decimal("9.8"), Decimal("10.1"), 1000),
    ])
    port = _portfolio_two_strategies_equal()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (2, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    s1 = result["strategy_snapshots"][1]
    s2 = result["strategy_snapshots"][2]
    p_snaps = result["snapshots"]
    assert len(s1) == len(s2) == len(p_snaps) == 3
    # 可加性：每日 Σ策略净值 == 组合净值（精确相等）
    for a, b, p in zip(s1, s2, p_snaps):
        assert a["total_value"] + b["total_value"] == p["total_value"]
    # 首日各策略净值 = 自有期初现金各 5 万（不再被组合买入拖到几百元）
    assert s1[0]["total_value"] == Decimal("50000")
    assert s2[0]["total_value"] == Decimal("50000")
    # 无交易的 s2 现金恒定 5 万、持仓恒 0（不会随组合现金起落）
    assert {x["cash"] for x in s2} == {Decimal("50000")}
    assert {x["market_value"] for x in s2} == {Decimal("0")}
    # 有交易的 s1：现金 + 持仓 == 策略净值；波动率在合理量级（旧口径 227%）
    for x in s1:
        assert x["cash"] + x["market_value"] == x["total_value"]
    vol = result["strategy_evaluations"][1]["volatility"]
    assert vol is not None and float(vol) < 1.0, vol


def test_strategy_cash_may_go_negative_on_cross_strategy_borrow():
    """跨策略共用组合现金：某策略花超本策略期初现金 → 本策略现金为负，如实入账。

    约束：不截断成 0（截断会破坏 Σ策略现金 == 组合现金），且策略净值仍可算
    （= 负现金 + 持仓市值），Σ策略净值仍等于组合净值。
    """
    from core.engine.event import TradeEvent

    stock = "000001.SZ"
    port = _portfolio_two_strategies_equal()
    ctx1 = port.find_strategy(1)
    # s1 买入 9000 股 @10（9 万元），但其期初现金只有 5 万 → 本策略现金透支 4 万+
    trade = TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=stock,
        trade_type=TradeType.BUY, price=Decimal("10"), quantity=9000,
        amount=Decimal("90000"), commission=Decimal("5"),
        stamp_duty=Decimal("0"), transfer_fee=Decimal("0"),
        ref_price=Decimal("10"), trade_time=datetime(2026, 7, 29, 9, 30),
        signal_type=SignalType.OPEN,
    )
    pos = Position(stock)
    pos.apply_trade(trade)
    ctx1.positions[stock] = pos
    # 与引擎成交步同序：先记组合账户，再 note_trade（内部记策略现金账）
    port.account.apply_trade(trade)
    port.note_trade(trade)

    bar = BarEvent(stocks={
        stock: {"open": Decimal("10"), "high": Decimal("10.2"),
                "low": Decimal("9.9"), "close": Decimal("10"), "volume": 1000},
    }, bar_time=datetime(2026, 7, 29))
    snaps = BacktestEngine()._strategy_snapshots(port, bar, date(2026, 7, 29))
    by_id = {s["target_id"]: s for s in snaps}

    # s1 现金 = 50000 - 90000 - 5（佣金）= -40005，不截断
    assert by_id[1]["cash"] == Decimal("-40005")
    assert by_id[1]["market_value"] == Decimal("90000")
    assert by_id[1]["total_value"] == Decimal("49995")
    # s2 未被扣现金（组合现金被 s1 借用，但账面上仍是 s2 的）
    assert by_id[2]["cash"] == Decimal("50000")
    # 可加性仍成立
    total = sum((s["total_value"] for s in snaps), Decimal("0"))
    assert total == port.total_value(bar)


def test_run_first_day_signal_burst_respects_max_positions():
    """首日 10 只股票齐发 OPEN（回测 id7 实测场景）：max_positions=5 → 次日只成交 5 笔。

    修复前：闸门 held 只算已成交持仓（首日 0 只），10 单全排队全成交 → 持仓 10
    超上限，此后 OPEN 被 max_positions_full 永久拦截，策略只卖不买。
    """
    codes = ["%06d.SZ" % i for i in range(1, 11)]
    klines = {}
    for c in codes:
        klines.update(_klines(c, [
            (datetime(2026, 1, 4), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10"), 1000),
            (datetime(2026, 1, 5), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10"), 1000),
        ]))
    port, ctx = _portfolio_with_strategy()
    cache = {
        (1, c, datetime(2026, 1, 4)): [{"name": "open_sig", "value": 1}]
        for c in codes
    }
    engine = BacktestEngine()
    result = engine.run(port, klines=klines, signal_cache=cache)

    buys = [t for t in result["trades"] if t.trade_type == TradeType.BUY]
    assert len(buys) == 5  # max_positions=5，不超开
    assert len({t.stock_code for t in buys}) == 5


def _klines_multi(stock, period_rows):
    """period_rows: {period: [(date, o,h,l,c,v), ...]} → {stock: {period: df}}"""
    out = {}
    for period, rows in period_rows.items():
        out[period] = pl.DataFrame({
            "datetime": [r[0] for r in rows],
            "Open": [r[1] for r in rows], "High": [r[2] for r in rows],
            "Low": [r[3] for r in rows], "Close": [r[4] for r in rows],
            "Volume": [r[5] for r in rows],
        })
    return {stock: out}


def test_mixed_period_daily_order_fills_next_daily_open_not_intraday():
    """#1a：日线信号在 D 收盘触发，只能在 D+1 日线 open 成交，不得在 D 盘中 1m bar 成交。"""
    stock = "000001.SZ"
    klines = _klines_multi(stock, {
        "1d": [
            (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
            (datetime(2026, 7, 30), Decimal("10.5"), Decimal("10.7"), Decimal("10.1"), Decimal("10.6"), 1000),
        ],
        "1m": [
            (datetime(2026, 7, 29, 9, 31), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 100),
            (datetime(2026, 7, 29, 9, 32), Decimal("10.2"), Decimal("10.4"), Decimal("10.1"), Decimal("10.3"), 100),
            (datetime(2026, 7, 30, 9, 31), Decimal("10.5"), Decimal("10.7"), Decimal("10.1"), Decimal("10.6"), 100),
        ],
    })
    port, ctx = _portfolio_with_strategy()
    ctx.period = "1d"
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)
    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.BUY
    # 若在 D 盘中 1m 成交，价格为 9:32 的 open=10.2；正确应等 D+1 日线 open=10.5
    assert trades[0].price == Decimal("10.5")
    assert trades[0].trade_time == datetime(2026, 7, 30)


def test_same_timestamp_multi_period_both_processed():
    """#1b：同一时间点并存 1d 与 1m bar，两周期策略都应被驱动并各自成交，不得互相覆盖。"""
    stock = "000001.SZ"
    d0, d1 = datetime(2026, 7, 29), datetime(2026, 7, 30)
    klines = _klines_multi(stock, {
        "1d": [(d0, Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
               (d1, Decimal("10.5"), Decimal("10.7"), Decimal("10.1"), Decimal("10.6"), 1000)],
        "1m": [(d0, Decimal("9.8"), Decimal("10.1"), Decimal("9.7"), Decimal("10.0"), 100),
               (d1, Decimal("11.0"), Decimal("11.3"), Decimal("10.9"), Decimal("11.1"), 100)],
    })
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("200000"), risk_manager=pm)
    # 本用例只验 #1b 周期路由（同刻两周期各自按本周期 open 成交）。本线（fix/model-fixes）
    # 的 Portfolio.price_limit_check_enabled 默认已改为 True（#1 涨跌停约束默认开），
    # 而合成数据 1m 前收 10.0 → 涨停价 11.00，d1 的 1m open 11.0 恰好贴板会被闸门延后。
    # 故此处显式关闭涨跌停闸，隔离出周期路由行为；断言与 master 逐字一致。
    port.price_limit_check_enabled = False
    for sid, period in ((1, "1d"), (2, "1m")):
        ctx = StrategyContext(strategy_id=sid, period=period, capital_ratio=Decimal("0.3"), max_positions=5)
        ctx.formula_signals = [{"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1}]
        ctx.strategy_risk = StrategyRiskManager(stop_loss_ratio=Decimal("0.9"),
                                                 take_profit_ratio=Decimal("0.9"),
                                                 trailing_stop_ratio=Decimal("0"))
        port.strategies.append(ctx)
    cache = {
        (1, stock, d0): [{"name": "open_sig", "value": 1}],
        (2, stock, d0): [{"name": "open_sig", "value": 1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)
    fills = {
        t.strategy_id: t.price
        for t in result["trades"]
        if t.trade_type == TradeType.BUY
    }
    # 同刻 d1 两周期 open 不同：1d 策略只按其 1d open 成交，1m 策略只按其 1m open 成交。
    # 旧合并索引用同一行驱动两策略 → 两笔价格必然相同 → 此断言无法通过。
    assert fills == {1: Decimal("10.5"), 2: Decimal("11.0")}


def test_daily_snapshot_once_per_trading_day():
    """#6：同一天多根 1m bar，只生成 1 条每日快照（日末最后一根）。"""
    stock = "000001.SZ"
    d0 = datetime(2026, 7, 29)
    klines = _klines_multi(stock, {"1m": [
        (d0.replace(hour=9, minute=31), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 100),
        (d0.replace(hour=9, minute=32), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10.1"), 100),
        (d0.replace(hour=9, minute=33), Decimal("10.1"), Decimal("10.3"), Decimal("10"), Decimal("10.2"), 100),
    ]})
    port, ctx = _portfolio_with_strategy()
    ctx.period = "1m"
    result = BacktestEngine().run(port, klines=klines, signal_cache={})
    assert len(result["snapshots"]) == 1
    assert result["snapshots"][0]["snap_date"] == d0.date()


def test_risk_peak_intrabar_but_daily_loss_only_at_day_end():
    """#8：峰值/回撤按每根 bar 更新，日内亏损仅日末更新一次。
    用 spy 记录 update_peak/update_daily 调用次数：3 根 1m bar 同天 → peak 3 次、daily 1 次。"""
    stock = "000001.SZ"
    d0 = datetime(2026, 7, 29)
    klines = _klines_multi(stock, {"1m": [
        (d0.replace(hour=9, minute=31), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 100),
        (d0.replace(hour=9, minute=32), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10.1"), 100),
        (d0.replace(hour=9, minute=33), Decimal("10.1"), Decimal("10.3"), Decimal("10"), Decimal("10.2"), 100),
    ]})
    port, ctx = _portfolio_with_strategy()
    ctx.period = "1m"
    rm = port.risk_manager
    orig_peak, orig_daily = rm.update_peak, rm.update_daily
    counts = {"peak": 0, "daily": 0}
    def spy_peak(v, d, **kwargs): counts["peak"] += 1; return orig_peak(v, d, **kwargs)
    def spy_daily(v, d, cap, **kwargs): counts["daily"] += 1; return orig_daily(v, d, cap, **kwargs)
    rm.update_peak, rm.update_daily = spy_peak, spy_daily
    BacktestEngine().run(port, klines=klines, signal_cache={})
    assert counts["peak"] == 3
    assert counts["daily"] == 1


def test_pending_order_retries_until_next_same_period_bar():
    """信号在 D0 触发；该股 D1 无 bar、D2 复牌 → D2 日线 open 成交（保留重试）。"""
    stock = "000001.SZ"
    d0, d2 = datetime(2026, 7, 29), datetime(2026, 7, 31)   # 缺 7/30
    klines = _klines(stock, [
        (d0, Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (d2, Decimal("10.5"), Decimal("10.7"), Decimal("10.1"), Decimal("10.6"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    cache = {(1, stock, d0): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)
    assert len(result["trades"]) == 1
    assert result["trades"][0].price == Decimal("10.5")
    assert result["trades"][0].trade_time == d2


# ===== 未来函数修复测试 =====
# 日线信号 bar_time=00:00 在混合周期时间轴中排在当日分钟 bar 之前。
# 修复：OrderEvent 携带 signal_bar_date，日线信号须在 t.date() > signal_bar_date 的下一交易日成交。

def test_daily_signal_not_filled_same_day_in_mixed_timeline():
    """混合 1d+5m 时间轴：1d 信号 D 日 00:00 生成，D 日 09:30 不可成交，
    D+1 日 09:30 才成交。防止日线信号当日开盘成交（未来函数）。"""
    stock = "000001.SZ"
    # 1d bars：7/29 和 7/30（00:00）
    df_1d = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30)],
        "Open": [Decimal("10"), Decimal("11")],
        "High": [Decimal("10.3"), Decimal("11.2")],
        "Low": [Decimal("9.9"), Decimal("10.8")],
        "Close": [Decimal("10.2"), Decimal("11.0")],
        "Volume": [1000, 1000],
    })
    # 5m bars：7/29 09:30 和 7/30 09:30
    df_5m = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29, 9, 30), datetime(2026, 7, 30, 9, 30)],
        "Open": [Decimal("10.1"), Decimal("11.0")],
        "High": [Decimal("10.5"), Decimal("11.3")],
        "Low": [Decimal("10.0"), Decimal("10.8")],
        "Close": [Decimal("10.3"), Decimal("11.1")],
        "Volume": [500, 500],
    })
    klines = {stock: {"1d": df_1d, "5m": df_5m}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("1.0"), max_positions=5,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)

    # 1d 信号在 7/29 00:00 触发
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    # 有 1 笔 BUY，成交日 = 7/30（而非 7/29 当日开盘）
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.BUY
    assert trades[0].trade_time.date() == date(2026, 7, 30)
    assert trades[0].price == Decimal("11.0")  # 7/30 次日 open 价


def test_minute_signal_filled_next_bar_no_delay():
    """分钟级信号 signal_bar_date=None，下一 bar open 立即成交（现有行为不变）。

    3 根 5m bar：7/29 09:30（信号）→ 09:35（成交）→ 7/30 09:30（无信号，
    仅为 Evaluator 提供 2 个日终行避免 ZeroDivisionError）。
    """
    stock = "000001.SZ"
    df = pl.DataFrame({
        "datetime": [
            datetime(2026, 7, 29, 9, 30),
            datetime(2026, 7, 29, 9, 35),
            datetime(2026, 7, 30, 9, 30),
        ],
        "Open": [Decimal("10"), Decimal("10.2"), Decimal("10.4")],
        "High": [Decimal("10.3"), Decimal("10.5"), Decimal("10.6")],
        "Low": [Decimal("9.9"), Decimal("10.1"), Decimal("10.2")],
        "Close": [Decimal("10.2"), Decimal("10.3"), Decimal("10.5")],
        "Volume": [1000, 1000, 1000],
    })
    klines = {stock: {"5m": df}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="5m",
        capital_ratio=Decimal("1.0"), max_positions=5,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)

    cache = {
        (1, stock, datetime(2026, 7, 29, 9, 30)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 29, 9, 35)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 30, 9, 30)): [{"name": "open_sig", "value": -1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.BUY
    # 09:30 信号 → 09:35 成交（同日，分钟信号无延迟）
    assert trades[0].trade_time == datetime(2026, 7, 29, 9, 35)


def test_daily_signal_order_carries_signal_bar_date():
    """日线策略的 _signal_to_order 生成的 OrderEvent 有 signal_bar_date。"""
    from core.engine.event import OrderEvent
    from core.engine.portfolio import _DAILY_PERIODS
    stock = "000001.SZ"
    bar = BarEvent(
        stocks={stock: {"open": Decimal("10"), "high": Decimal("10.3"),
                         "low": Decimal("9.9"), "close": Decimal("10.2"), "volume": 1000}},
        bar_time=datetime(2026, 7, 29),
    )
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("1.0"), max_positions=5,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    # 预置持仓使 signal 能走到 order（OPEN 需无持仓才能触发）
    from core.engine.event import SignalEvent
    sig = SignalEvent(
        strategy_id=1, stock_code=stock, signal_name="open_sig",
        signal_type=SignalType.OPEN, bar_time=bar.bar_time,
    )
    orders = port._signal_to_order(ctx, sig, bar)
    assert len(orders) == 1
    assert orders[0].signal_bar_date == date(2026, 7, 29)


def test_minute_signal_order_has_none_signal_bar_date():
    """分钟级策略的 OrderEvent.signal_bar_date 为 None。"""
    from core.engine.event import SignalEvent
    stock = "000001.SZ"
    bar = BarEvent(
        stocks={stock: {"open": Decimal("10"), "high": Decimal("10.3"),
                         "low": Decimal("9.9"), "close": Decimal("10.2"), "volume": 1000}},
        bar_time=datetime(2026, 7, 29, 9, 30),
    )
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="5m",
        capital_ratio=Decimal("1.0"), max_positions=5,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    sig = SignalEvent(
        strategy_id=1, stock_code=stock, signal_name="open_sig",
        signal_type=SignalType.OPEN, bar_time=bar.bar_time,
    )
    orders = port._signal_to_order(ctx, sig, bar)
    assert len(orders) == 1
    assert orders[0].signal_bar_date is None


def test_daily_strategy_risk_order_fills_next_bar_on_minute_trigger():
    """#4：分钟策略的风控单由分钟 bar 触发时 signal_bar_date=None，
    下一根同周期 bar 即成交（不再延至次日）。

    W4 周期路由后，策略只在其所属周期 bar 上被驱动：5m 策略见 5m bar。
    持仓成本 10（7/28 买入，T+1 可卖），止损 5%。
    7/30 09:30 5m bar close 9.9 未触发；09:35 close 9.4（-6%）触发止损
    → SELL 在当日 09:40 bar open 成交（signal_bar_date=None，不延至次日）。
    """
    from core.engine.event import TradeEvent
    stock = "000001.SZ"
    df_5m = pl.DataFrame({
        "datetime": [
            datetime(2026, 7, 30, 9, 30),
            datetime(2026, 7, 30, 9, 35),
            datetime(2026, 7, 30, 9, 40),
        ],
        "Open": [Decimal("9.95"), Decimal("9.85"), Decimal("9.4")],
        "High": [Decimal("10"), Decimal("9.9"), Decimal("9.45")],
        "Low": [Decimal("9.85"), Decimal("9.35"), Decimal("9.35")],
        "Close": [Decimal("9.9"), Decimal("9.4"), Decimal("9.4")],
        "Volume": [500, 500, 500],
    })
    klines = {stock: {"5m": df_5m}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="5m",
        capital_ratio=Decimal("1.0"), max_positions=5,
    )
    ctx.formula_signals = []
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    # 预置持仓：7/28 以 10 元买入 100 股（7/30 可卖）
    pos = Position(stock)
    pos.apply_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=stock,
        trade_type=TradeType.BUY, price=Decimal("10"), quantity=100,
        amount=Decimal("1000"), commission=Decimal("0"), stamp_duty=Decimal("0"),
        trade_time=datetime(2026, 7, 28, 9, 30),
    ))
    ctx.positions[stock] = pos
    port.strategies.append(ctx)

    result = BacktestEngine().run(port, klines=klines, signal_cache={})

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.SELL
    assert trades[0].signal_type == SignalType.STOP_LOSS
    # 09:35 触发 → 当日 09:40 成交（同一交易日，不延至次日）
    assert trades[0].trade_time == datetime(2026, 7, 30, 9, 40)


def test_mixed_period_only_one_snapshot_per_trading_day():
    """W4.4：混合周期同一交易日多根 bar → 组合快照仍只留一行/日。

    1d + 5m：D 有 1d 00:00 与 3 根 5m bar，D+1 有 1d + 1 根 5m。
    快照数应等于交易日数（2），而非 bar 数（6）。
    """
    stock = "000001.SZ"
    df_1d = pl.DataFrame({
        "datetime": [datetime(2026, 7, 30), datetime(2026, 7, 31)],
        "Open": [Decimal("10"), Decimal("10")],
        "High": [Decimal("10.1"), Decimal("10.1")],
        "Low": [Decimal("9.9"), Decimal("9.9")],
        "Close": [Decimal("10"), Decimal("10")],
        "Volume": [1000, 1000],
    })
    df_5m = pl.DataFrame({
        "datetime": [
            datetime(2026, 7, 30, 9, 30),
            datetime(2026, 7, 30, 9, 35),
            datetime(2026, 7, 31, 9, 30),
        ],
        "Open": [Decimal("10"), Decimal("10"), Decimal("10")],
        "High": [Decimal("10.1"), Decimal("10.1"), Decimal("10.1")],
        "Low": [Decimal("9.9"), Decimal("9.9"), Decimal("9.9")],
        "Close": [Decimal("10"), Decimal("10"), Decimal("10")],
        "Volume": [500, 500, 500],
    })
    klines = {stock: {"1d": df_1d, "5m": df_5m}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.5"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="5m",
        capital_ratio=Decimal("1.0"), max_positions=5,
    )
    ctx.formula_signals = []
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)

    result = BacktestEngine().run(port, klines=klines, signal_cache={})

    # 6 个 (t, period) 步，2 个交易日 → 每日一行
    assert len(result["snapshots"]) == 2
    assert [s["snap_date"] for s in result["snapshots"]] == [
        date(2026, 7, 30), date(2026, 7, 31),
    ]


# ===========================================================================
# #1 涨跌停约束（price_limit_check_enabled 默认开）：涨停买不进/跌停卖不出
# ===========================================================================
def _limit_klines(stock, rows):
    """单股票 1d klines（同 _klines，语义别名便于本组用例阅读）。"""
    return _klines(stock, rows)


def _limit_portfolio(enabled=True):
    port, ctx = _portfolio_with_strategy()
    port.price_limit_check_enabled = enabled
    return port, ctx


def test_price_limit_blocks_buy_at_limit_up():
    """开启涨跌停约束：BUY 在涨停 bar（open ≥ 前收×1.1）延后，下一未涨停 bar 成交。

    bar1(7/29) close=10 触发 OPEN；bar2(7/30) open=11=涨停价 → 延后；
    bar3(7/31) open=10.5（前收 10.8，涨停价 11.88）→ 成交 10.5。
    """
    stock = "000001.SZ"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("11"), Decimal("11"), Decimal("10.5"), Decimal("10.8"), 1000),
        (datetime(2026, 7, 31), Decimal("10.5"), Decimal("10.9"), Decimal("10.4"), Decimal("10.7"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=True)
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.BUY
    assert trades[0].trade_time == datetime(2026, 7, 31)
    assert trades[0].price == Decimal("10.5")
    # 决策事件：price_limit 延后 1 条（每订单只记首次）
    events = [d for d in result["decisions"] if d["gate"] == "price_limit"]
    assert len(events) == 1
    assert events[0]["action"] == "defer" and events[0]["stock_code"] == stock


def test_price_limit_st_main_board_blocks_at_five_percent_with_names():
    """涨跌停与实盘同源：ST 主板 5%，open +8% 即买不进（旧口径 10% 会放行）。

    bar2(7/30) open=10.8 较前收 10 上涨 8%（ST 涨停价 10.5）→ 延后；
    bar3(7/31) open=10.6（前收 10.7，ST 涨停价 11.235）→ 成交 10.6。
    """
    stock = "600000.SH"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10.8"), Decimal("10.8"), Decimal("10.4"), Decimal("10.7"), 1000),
        (datetime(2026, 7, 31), Decimal("10.6"), Decimal("10.9"), Decimal("10.4"), Decimal("10.8"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=True)
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
    }
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache,
        stock_names={stock: "*ST测试"})

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 31)
    assert trades[0].price == Decimal("10.6")
    events = [d for d in result["decisions"] if d["gate"] == "price_limit"]
    assert len(events) == 1 and events[0]["action"] == "defer"
    assert "name_st" in events[0]["message"]


def test_price_limit_st_without_names_uses_board_ratio():
    """未传名称：无法识别 ST，按板块 10% 放行（与旧行为一致，不误拦）。"""
    stock = "600000.SH"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10.8"), Decimal("10.8"), Decimal("10.4"), Decimal("10.7"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 30)
    assert trades[0].price == Decimal("10.8")


def test_price_limit_blocks_sell_at_limit_down():
    """开启涨跌停约束：SELL 在跌停 bar（open ≤ 前收×0.9）延后，下一未跌停 bar 成交。

    bar2(7/30) BUY 成交 @10、close=9.0 触发止损；bar3(7/31) open=8.1=跌停价 → 延后；
    bar4(8/1) open=8.5（前收 8.2，跌停价 7.38）→ 成交 8.5。
    """
    stock = "000001.SZ"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.2"), Decimal("8.9"), Decimal("9.0"), 1000),
        (datetime(2026, 7, 31), Decimal("8.1"), Decimal("8.4"), Decimal("8.0"), Decimal("8.2"), 1000),
        (datetime(2026, 8, 1), Decimal("8.5"), Decimal("8.8"), Decimal("8.4"), Decimal("8.7"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=True)
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].trade_time == datetime(2026, 8, 1)
    assert sells[0].price == Decimal("8.5")
    assert any(d["gate"] == "price_limit" for d in result["decisions"])


def test_price_limit_chinext_20pct_allows_15pct_rise():
    """创业板（300 前缀）涨停幅度 20%：open 较前收 +15% 不拦截，正常成交。"""
    stock = "300001.SZ"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("11.5"), Decimal("11.8"), Decimal("11.2"), Decimal("11.6"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 30)
    assert trades[0].price == Decimal("11.5")


def test_price_limit_skipped_when_prev_close_below_1():
    """前收 < 1 元守卫：前复权"加性压缩"早期数据比率失真，跳过涨跌停检查直接成交。"""
    stock = "000001.SZ"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("0.5"), Decimal("0.52"), Decimal("0.49"), Decimal("0.5"), 1000),
        (datetime(2026, 7, 30), Decimal("0.55"), Decimal("0.56"), Decimal("0.53"), Decimal("0.55"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 30)
    assert trades[0].price == Decimal("0.55")
    assert not any(d["gate"] == "price_limit" for d in result["decisions"])


def test_price_limit_disabled_keeps_old_behavior():
    """开关关闭（默认）：涨停 bar 的 BUY 照常成交（旧行为逐字节一致）。"""
    stock = "000001.SZ"
    klines = _limit_klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("11"), Decimal("11"), Decimal("10.5"), Decimal("10.8"), 1000),
    ])
    port, ctx = _limit_portfolio(enabled=False)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 30)
    assert trades[0].price == Decimal("11")
    assert not any(d["gate"] == "price_limit" for d in result["decisions"])


# ===========================================================================
# 修复 8：新股上市前 5 个交易日不设涨跌幅（判据只用回测数据自身）
# ===========================================================================
_WEEKDAYS_2026_07 = [
    datetime(2026, 7, d) for d in (1, 2, 3, 6, 7, 8, 9, 10, 13, 14, 15, 16, 17)
]


def _flat_row(dt, px=Decimal("10")):
    return (dt, px, px, px, px, 1000)


def _merged(bucket, stock, rows):
    bucket.update(_klines(stock, rows))
    return bucket


def test_new_listing_first_five_sessions_fail_open_at_limit_up():
    """新股（数据首根 7/8，区间起点 7/1 另有老股）第 2 个交易日涨停开盘：

    旧口径（一律板块 10%）会判 price_limit 延后；新股窗口 fail-open 直接成交，
    并记 allow 事件（limit_rule=new_listing）。
    """
    old, new = "000001.SZ", "600001.SH"
    klines = _merged({}, old, [_flat_row(dt) for dt in _WEEKDAYS_2026_07])
    new_days = _WEEKDAYS_2026_07[5:]                              # 7/8 起
    # 7/9 涨停开盘（前收 10 ×1.1 = 11）；此后维持 11，避免触发止损卖出
    new_rows = [
        _flat_row(dt, Decimal("10") if i == 0 else Decimal("11"))
        for i, dt in enumerate(new_days)
    ]
    _merged(klines, new, new_rows)
    port, _ctx = _limit_portfolio(enabled=True)
    cache = {(1, new, datetime(2026, 7, 8)): [{"name": "open_sig", "value": 1}]}

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    buys = [t for t in result["trades"]
            if t.stock_code == new and t.trade_type == TradeType.BUY]
    assert len(buys) == 1, result["trades"]
    assert buys[0].trade_time == datetime(2026, 7, 9)
    assert buys[0].price == Decimal("11")
    allow = [d for d in result["decisions"]
             if d["gate"] == "price_limit" and d["action"] == "allow"]
    assert len(allow) == 1
    assert "new_listing" in allow[0]["message"]
    # 无同票 defer 事件（旧口径会在此延后）
    assert not [d for d in result["decisions"]
                if d["gate"] == "price_limit" and d["action"] == "defer"
                and d["stock_code"] == new]


def test_new_listing_window_ends_after_five_sessions_enforced():
    """同一新股到第 6 个交易日（listed=5）恢复板块 10%：涨停开盘被延后，次日成交。"""
    old, new = "000001.SZ", "600001.SH"
    klines = _merged({}, old, [_flat_row(dt) for dt in _WEEKDAYS_2026_07])
    new_rows = [_flat_row(dt) for dt in _WEEKDAYS_2026_07[5:]]    # 7/8 起
    new_rows[5] = (datetime(2026, 7, 15), Decimal("10"), Decimal("10"),
                   Decimal("10"), Decimal("10"), 1000)            # 信号日 close=10
    new_rows[6] = (datetime(2026, 7, 16), Decimal("11"), Decimal("11"),
                   Decimal("11"), Decimal("10.5"), 1000)          # 涨停开盘
    _merged(klines, new, new_rows)
    port, _ctx = _limit_portfolio(enabled=True)
    cache = {(1, new, datetime(2026, 7, 15)): [{"name": "open_sig", "value": 1}]}

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    buys = [t for t in result["trades"]
            if t.stock_code == new and t.trade_type == TradeType.BUY]
    assert len(buys) == 1
    assert buys[0].trade_time == datetime(2026, 7, 17)            # 次日未涨停成交
    assert not [d for d in result["decisions"]
                if d["gate"] == "price_limit" and d["action"] == "allow"]


def test_price_limit_data_start_at_range_begin_not_treated_as_new_listing(caplog):
    """数据起点=区间起点 → 无法判断是否新股：不套宽松判定，仍按板块幅度拦。

    2026-12-14 降噪：该提示改为「首票 INFO + 其余 DEBUG」（原为逐票 WARNING，
    10 年区间数百只票会刷出数百行），此处断言首票仍有 INFO 留痕。
    """
    import logging
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 1), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 1000),
        (datetime(2026, 7, 2), Decimal("11"), Decimal("11"), Decimal("10.5"), Decimal("10.8"), 1000),
        (datetime(2026, 7, 3), Decimal("10.5"), Decimal("10.9"), Decimal("10.4"), Decimal("10.7"), 1000),
    ])
    port, _ctx = _limit_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 1)): [{"name": "open_sig", "value": 1}]}
    with caplog.at_level(logging.INFO, logger="core.engine.backtest_engine"):
        result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    notices = [r for r in caplog.records if "无法判断是否新股" in r.getMessage()]
    assert notices and notices[0].levelno == logging.INFO
    trades = result["trades"]
    assert len(trades) == 1 and trades[0].trade_time == datetime(2026, 7, 3)
    defer = [d for d in result["decisions"]
             if d["gate"] == "price_limit" and d["action"] == "defer"]
    assert len(defer) == 1


# ===========================================================================
# Fix2 组合级 max_holdings 接线（on_bar OPEN 路径，回测/实盘共用一处生效）
# ===========================================================================
def test_max_holdings_rejects_open_when_portfolio_full():
    """组合已持 3 只（去重计数，跨策略合并）、max_holdings=3 → 第 4 只 OPEN 被拒
    + 决策事件（gate=max_holdings、layer=portfolio、message 含「组合名额已满」）。"""
    stock = "600000.SH"  # 第 4 只：仅它有行情与信号
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    ctx.max_positions = 5  # 策略级闸不先触发，聚焦组合级 max_holdings
    port.max_holdings = 3
    from datetime import timedelta as _td
    for code in ("000001.SZ", "000002.SZ", "000004.SZ"):
        pos = Position(code)
        pos.buy(1000, Decimal("10"), datetime(2026, 7, 28))
        ctx.positions[code] = pos
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    assert result["trades"] == []  # 第 4 只 OPEN 被拒，无成交
    events = [d for d in result["decisions"] if d["gate"] == "max_holdings"]
    assert len(events) == 1
    assert events[0]["layer"] == "portfolio"
    assert events[0]["action"] == "block"
    assert events[0]["stock_code"] == stock
    assert "组合名额已满" in events[0]["message"]
    assert "持仓 3" in events[0]["message"]


def test_max_holdings_unset_keeps_old_behavior():
    """max_holdings=0（未启用，直接构造 Portfolio 默认）→ 不限，OPEN 照常成交。"""
    stock = "600000.SH"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    assert port.max_holdings == 0
    from datetime import timedelta as _td
    for code in ("000001.SZ", "000002.SZ", "000004.SZ"):
        pos = Position(code)
        pos.buy(1000, Decimal("10"), datetime(2026, 7, 28))
        ctx.positions[code] = pos
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    assert len(result["trades"]) == 1
    assert not any(d["gate"] == "max_holdings" for d in result["decisions"])


def test_open_reject_counterfactual_forward_returns():
    """P2：名额拒绝样本以「决策日之后首个交易日开盘价」为基准，向后数 5/10/20 日。"""
    stock = "600000.SH"
    days = [datetime(2026, 1, 1) + timedelta(days=i) for i in range(22)]
    klines = _klines(stock, [
        (d, Decimal(10 + i), Decimal(10 + i), Decimal(10 + i),
         Decimal(10 + i), 1000) for i, d in enumerate(days)])
    decisions = [
        {"gate": "max_holdings", "action": "block", "stock_code": stock,
         "bar_time": days[0]},
        {"gate": "max_positions_full", "action": "block", "stock_code": stock,
         "bar_time": days[0]},
        {"gate": "market_gate", "action": "block", "stock_code": stock,
         "bar_time": days[0]},
    ]
    out = build_open_reject_counterfactuals(decisions, klines)
    assert out["rejected_samples"] == 2
    assert out["baseline"] == "next_open"
    # 基准 = days[1] 开盘 11；5 日后 days[6] 收盘 16 → 16/11-1
    assert round(out["overall"]["5"]["mean"], 6) == round(16 / 11 - 1, 6)
    assert round(out["overall"]["10"]["mean"], 6) == round(21 / 11 - 1, 6)
    assert round(out["overall"]["20"]["mean"], 6) == round(31 / 11 - 1, 6)
    assert out["overall"]["5"]["n"] == 2
    assert out["by_gate"]["max_holdings"]["20"]["n"] == 1


def test_open_reject_counterfactual_dedupes_overlapping_signal_runs():
    """同一 (闸门, 策略, 代码) 20 交易日内连续被拒只留首条，窗口不重叠。"""
    stock = "600000.SH"
    days = [datetime(2026, 1, 1) + timedelta(days=i) for i in range(40)]
    klines = _klines(stock, [
        (d, Decimal(10 + i), Decimal(10 + i), Decimal(10 + i),
         Decimal(10 + i), 1000) for i, d in enumerate(days)])
    decisions = [
        {"gate": "max_holdings", "action": "block", "stock_code": stock,
         "strategy_id": 1, "bar_time": days[i]} for i in (0, 1, 2, 3)
    ] + [
        # 隔开 20 个交易日以上属于新信号段，重新计入
        {"gate": "max_holdings", "action": "block", "stock_code": stock,
         "strategy_id": 1, "bar_time": days[30]},
        # 不同策略是独立样本
        {"gate": "max_holdings", "action": "block", "stock_code": stock,
         "strategy_id": 2, "bar_time": days[1]},
    ]
    out = build_open_reject_counterfactuals(decisions, klines)
    assert out["rejected_samples"] == 6
    assert out["effective_samples"] == 3
    assert out["overlap_skipped"] == 3
    assert out["overall"]["5"]["n"] == 3


def test_execution_audit_defers_shrink_cap_and_gap_histogram():
    decisions = [
        {"gate": "price_limit", "action": "defer"},
        {"gate": "volume_cap_defer", "action": "defer"},
        {"gate": "volume_cap_shrink", "requested_qty": 1000, "final_qty": 400},
        {"gate": "limit_not_filled", "action": "defer"},
    ]
    trade = SimpleNamespace(
        stock_code="600000.SH", trade_time=datetime(2026, 1, 2, 9, 30),
        ref_price=Decimal("10.4"))
    out = build_execution_audit(
        decisions, [trade], {"buy_orders": 4, "amount_cap_hits": 1},
        {("600000.SH", date(2026, 1, 2)): Decimal("10")})
    assert out["fills"] == 1
    assert out["defer_events"] == 3
    assert out["defer_rate"] == 0.75
    assert out["volume_reduction_ratio"] == 0.6
    assert out["amount_cap_hit_rate"] == 0.25
    assert out["open_gap_histogram"]["counts"] == [0, 0, 0, 0, 1, 0]


# ===========================================================================
# Fix3 trading_session（full/am/pm）接线：非允许时段的 bar 跳过组合本轮
# ===========================================================================
def _intraday_klines(stock, rows):
    """单股票 5m klines：rows = [(datetime, open, high, low, close, volume), ...]"""
    df = pl.DataFrame({
        "datetime": [r[0] for r in rows],
        "Open": [r[1] for r in rows],
        "High": [r[2] for r in rows],
        "Low": [r[3] for r in rows],
        "Close": [r[4] for r in rows],
        "Volume": [r[5] for r in rows],
    })
    return {stock: {"5m": df}}


def _pm_session_bars():
    """两股票 5m 行情：600000.SH（持有中，上午收盘触发止损）+ 000001.SZ（下午 OPEN 目标）。"""
    times = [
        datetime(2026, 7, 30, 10, 0),
        datetime(2026, 7, 30, 13, 30),
        datetime(2026, 7, 30, 13, 35),
    ]
    rows_a = [
        (times[0], Decimal("10.3"), Decimal("10.3"), Decimal("10.1"), Decimal("10.2"), 1000),
        (times[1], Decimal("10.5"), Decimal("10.7"), Decimal("10.4"), Decimal("10.6"), 1000),
        (times[2], Decimal("10.6"), Decimal("10.8"), Decimal("10.5"), Decimal("10.7"), 1000),
    ]
    rows_b = [
        (times[0], Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (times[1], Decimal("10.5"), Decimal("10.7"), Decimal("10.4"), Decimal("10.6"), 1000),
        (times[2], Decimal("10.6"), Decimal("10.8"), Decimal("10.5"), Decimal("10.7"), 1000),
    ]
    k = _intraday_klines("600000.SH", rows_a)
    k["000001.SZ"] = _intraday_klines("000001.SZ", rows_b)["000001.SZ"]
    return k


def test_trading_session_pm_skips_morning_bar():
    """pm-only 组合：上午 bar 整轮跳过（无交易/无风控动作），下午正常。

    上午收盘 10.2 较成本 11.0 亏 7.3% > 5% 止损线——full 会触发 SELL，pm 跳过；
    下午 13:30 另一只股票的 OPEN 信号 → 13:35 成交。对照组 full：止损 SELL@10.5 +
    BUY@10.6。⚠️ 行为变更注记：am/pm 组合既有回测结果会改变（历史死配置首次接线）。
    """
    held_stock = "600000.SH"
    open_stock = "000001.SZ"
    klines = _pm_session_bars()

    def _make(session):
        pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
        port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
        ctx = StrategyContext(
            strategy_id=1, period="5m",
            capital_ratio=Decimal("0.6"), max_positions=5,
        )
        ctx.formula_signals = [
            {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
        ]
        ctx.strategy_risk = StrategyRiskManager(
            stop_loss_ratio=Decimal("0.05"),
            take_profit_ratio=Decimal("0.9"),
            trailing_stop_ratio=Decimal("0"),
        )
        pos = Position(held_stock)
        pos.buy(1000, Decimal("11.0"), datetime(2026, 7, 29))
        ctx.positions[held_stock] = pos
        port.strategies.append(ctx)
        port.trading_session = session
        return port, ctx

    # pm-only：上午止损不触发、无 SELL；下午 OPEN 正常
    port_pm, _ = _make("pm")
    cache = {(1, open_stock, datetime(2026, 7, 30, 13, 30)): [{"name": "open_sig", "value": 1}]}
    result_pm = BacktestEngine().run(port_pm, klines=klines, signal_cache=cache)
    assert [t.trade_type for t in result_pm["trades"]] == [TradeType.BUY]
    assert result_pm["trades"][0].stock_code == open_stock
    assert result_pm["trades"][0].trade_time == datetime(2026, 7, 30, 13, 35)
    assert result_pm["trades"][0].price == Decimal("10.6")
    assert not any(d["gate"] == "stop_loss" for d in result_pm["decisions"])

    # 对照 full（默认）：上午止损 SELL @13:30 open 10.5 + 下午 BUY @10.6
    port_full, _ = _make("full")
    result_full = BacktestEngine().run(port_full, klines=klines, signal_cache=cache)
    assert [t.trade_type for t in result_full["trades"]] == [TradeType.SELL, TradeType.BUY]
    assert result_full["trades"][0].stock_code == held_stock
    assert result_full["trades"][0].price == Decimal("10.5")
    assert any(d["gate"] == "stop_loss" for d in result_full["decisions"])


# ===========================================================================
# #2 成交量/流动性约束（volume_limit_enabled 默认关）：单 bar 成交量占比封顶
# ===========================================================================
def _volume_portfolio(enabled=True, ratio=Decimal("0.1")):
    port, ctx = _portfolio_with_strategy()
    port.volume_limit_enabled = enabled
    port.volume_limit_ratio = ratio
    return port, ctx


def test_volume_limit_shrinks_buy_to_participation_cap():
    """显式选择 prev5d_avg：订单量 > ratio×前 5 日均量 → 缩量至整手上限成交。

    口径（2026-11-19 与实盘统一，需显式选择）：成交日之前 5 个有效交易日日均
    成交量 × ratio，严格不含成交当日（无前视）。
    bar1(7/29) 触发 OPEN：策略资金 60000 × 0.1 / 10 = 600 股；
    bar2(7/30) 的基准 = 7/29 全天量 1000 股 → 上限 int(0.1×1000)=100 股 < 600 → 成交 100 股。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 5000),
    ])
    port, ctx = _volume_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache,
        run_options={"liquidity_caliber": "prev5d_avg"})

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].quantity == 100
    events = [d for d in result["decisions"] if d["gate"] == "volume_cap_shrink"]
    assert len(events) == 1
    assert events[0]["action"] == "shrink" and events[0]["stock_code"] == stock


def test_volume_limit_default_caliber_uses_same_day_bar_volume():
    """默认口径（不传 liquidity_caliber）：分母=成交当根 bar 量，与改动前一致。

    7/30 当根量 5000 → 上限 int(0.1×5000)=500 股 < 600 → 缩量至 500 股成交，
    事件文案沿用「本 bar 上限 / 当日成交」；不因新增机制改变历史默认结果。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 5000),
    ])
    port, ctx = _volume_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].quantity == 500
    events = [d for d in result["decisions"] if d["gate"] == "volume_cap_shrink"]
    assert len(events) == 1
    assert "当日成交 5000 股" in events[0]["message"]


def test_capacity_model_sqrt_shadows_volume_gate_and_records_note():
    """2026-12-23（死链修复）：sqrt 容量模型替代成交量闸时必须留痕，不再静默。

    成交步是 ``if capacity is not None: … elif portfolio.volume_limit_enabled:``，
    开 sqrt 后 volume_limit_ratio 不参与撮合。这里断言：不再产生
    volume_cap_shrink，但有一条 volume_limit_ignored_by_capacity_model 事件 +
    结果里的 capacity_volume_gate_note（供服务层写回测告警）。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 5000),
    ])
    port, ctx = _volume_portfolio(enabled=True)
    port.capacity_model = "sqrt"
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    note = result["capacity_volume_gate_note"]
    assert note and "volume_limit_ratio" in note
    shadow = [d for d in result["decisions"]
              if d["gate"] == "volume_limit_ignored_by_capacity_model"]
    assert len(shadow) == 1
    assert shadow[0]["action"] == "ignore"
    assert shadow[0]["param_name"] == "volume_limit_ratio"
    assert not any(d["gate"] == "volume_cap_shrink" for d in result["decisions"])


def test_capacity_model_linear_keeps_volume_gate_without_shadow_event():
    """回归：linear（默认）下成交量闸照常生效，且不写"被替代"事件/告警。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 5000),
    ])
    port, ctx = _volume_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    assert result["capacity_volume_gate_note"] is None
    assert not any(d["gate"] == "volume_limit_ignored_by_capacity_model"
                   for d in result["decisions"])
    assert any(d["gate"] == "volume_cap_shrink" for d in result["decisions"])


def test_volume_limit_shrinks_buy_to_whole_lot():
    """上限非整手时按手向下取整成交（A 股买入必须整手）。

    7/29 全天量 1500 股 → 7/30 基准 int(0.1×1500)=150 股（非整手），买入也必须
    向下取整到 100 股，否则会留下非整手持仓（后续卖出按手校验会卡死）。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1500),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 1500),
    ])
    port, ctx = _volume_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache,
        run_options={"liquidity_caliber": "prev5d_avg"})

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].quantity == 100
    assert trades[0].quantity % 100 == 0
    events = [d for d in result["decisions"] if d["gate"] == "volume_cap_shrink"]
    assert len(events) == 1
    assert events[0]["final_qty"] == 100


def test_volume_limit_defers_when_cap_below_one_lot():
    """上限不足一手 → 延后至量足 bar 成交（每订单仅首次记 1 条 defer 事件）。

    口径：显式 prev5d_avg，基准 = 成交日之前的日均量。7/29 量 5 股 → 7/30 上限
    0 股 < 100 股 → 延后；7/30 放量 20000 → 7/31 基准 (5+20000)/2≈10002 →
    上限 1000 ≥ 600 → 成交 600 股。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 5),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 20000),
        (datetime(2026, 7, 31), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 10000),
    ])
    port, ctx = _volume_portfolio(enabled=True)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache,
        run_options={"liquidity_caliber": "prev5d_avg"})

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 31)
    assert trades[0].quantity == 600
    events = [d for d in result["decisions"] if d["gate"] == "volume_cap_defer"]
    assert len(events) == 1
    assert events[0]["action"] == "defer"


def test_volume_limit_disabled_keeps_old_behavior():
    """开关关闭（默认）：极小成交量下订单照常全量成交（旧行为逐字节一致）。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.1"), 5),
    ])
    port, ctx = _volume_portfolio(enabled=False)
    cache = {(1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].quantity == 600
    assert not any(d["gate"].startswith("volume_cap") for d in result["decisions"])


# ===========================================================================
# #3 策略级敞口上限（exposure_cap_enabled 默认关）：策略总持仓市值 ≤ capital_ratio × 初始资金
# ===========================================================================
def _exposure_klines():
    """双股票 1d klines：A/B 同价同量（open=close=10）。"""
    rows = [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10"), 1000),
    ]
    def _df():
        return pl.DataFrame({
            "datetime": [r[0] for r in rows],
            "Open": [r[1] for r in rows],
            "High": [r[2] for r in rows],
            "Low": [r[3] for r in rows],
            "Close": [r[4] for r in rows],
            "Volume": [r[5] for r in rows],
        })
    return {"000001.SZ": {"1d": _df()}, "000002.SZ": {"1d": _df()}}


def _exposure_portfolio(enabled):
    """capital_ratio=0.1（上限 10000）、single_open_ratio=1.0（单笔 10000=1000 股）。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.1"), max_positions=5,
        single_open_ratio=Decimal("1.0"),
        exposure_cap_enabled=enabled,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.9"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


def test_exposure_cap_rejects_second_full_position():
    """开启敞口上限：A 单满仓 10000 后，B 单因策略市值达上限被拒（exposure_cap 事件）。"""
    port, ctx = _exposure_portfolio(enabled=True)
    cache = {
        (1, "000001.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, "000002.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
    }
    result = BacktestEngine().run(port, klines=_exposure_klines(), signal_cache=cache)

    filled = {t.stock_code for t in result["trades"]}
    assert filled == {"000001.SZ"}
    events = [d for d in result["decisions"] if d["gate"] == "exposure_cap"]
    assert len(events) == 1
    assert events[0]["action"] == "reject" and events[0]["stock_code"] == "000002.SZ"


def test_exposure_cap_disabled_fills_both():
    """开关关闭（默认）：A/B 两单均成交（旧行为逐字节一致）。"""
    port, ctx = _exposure_portfolio(enabled=False)
    cache = {
        (1, "000001.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, "000002.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
    }
    result = BacktestEngine().run(port, klines=_exposure_klines(), signal_cache=cache)

    filled = {t.stock_code for t in result["trades"]}
    assert filled == {"000001.SZ", "000002.SZ"}
    assert not any(d["gate"] == "exposure_cap" for d in result["decisions"])


# ===========================================================================
# 策略级单笔最大买入金额（max_order_amount 默认 None 不限）：BUY 审批金额封顶
# ===========================================================================
def _amount_cap_klines():
    """单股票 1d klines：open=close=10（信号 7/29 触发，7/30 成交）。"""
    rows = [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.2"), Decimal("9.9"), Decimal("10"), 1000),
    ]
    return _klines("000001.SZ", rows)


def _amount_cap_portfolio(max_order_amount):
    """capital_ratio=0.6（策略资金 60000）、single_open_ratio=1.0（单笔 60000=6000 股）。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("1.0"),
        max_order_amount=max_order_amount,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.9"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


def test_backtest_max_order_amount_caps_buy():
    """max_order_amount=20000：6000 股请求 @10 → 缩至 2000 股 + order_amount_cap 事件。"""
    port, _ = _amount_cap_portfolio(Decimal("20000"))
    cache = {(1, "000001.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=_amount_cap_klines(), signal_cache=cache)

    assert len(result["trades"]) == 1
    assert result["trades"][0].quantity == 2000
    cap_events = [d for d in result["decisions"] if d["gate"] == "order_amount_cap"]
    assert len(cap_events) == 1
    assert cap_events[0]["action"] == "shrink"


def test_backtest_max_order_amount_none_keeps_old_behavior():
    """max_order_amount=None（默认）→ 6000 股照常全量成交，无金额事件。"""
    port, _ = _amount_cap_portfolio(None)
    cache = {(1, "000001.SZ", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=_amount_cap_klines(), signal_cache=cache)

    assert len(result["trades"]) == 1
    assert result["trades"][0].quantity == 6000
    assert not any(d["gate"] == "order_amount_cap" for d in result["decisions"])


# ===========================================================================
# #5 多周期午夜时间戳覆盖：1w/1mon 与 1d 同为 00:00，粗粒度行不得污染价格索引
# ===========================================================================
def test_weekly_bar_friday_keyed_does_not_pollute_fill_price():
    """周五键控周线：1w 行 open=周一价，若覆盖周五 1d 行 → 成交价错 4 天。

    1d 策略周四(7/30) 触发 OPEN → 周五(7/31) 成交。周五 1d open=10；
    1w 行（周五键控）open=9（周一价）。修复后成交价必须 = 1d open 10。
    """
    stock = "000001.SZ"
    df_d = pl.DataFrame({
        "datetime": [datetime(2026, 7, 27), datetime(2026, 7, 28),
                     datetime(2026, 7, 29), datetime(2026, 7, 30),
                     datetime(2026, 7, 31)],
        "Open": [Decimal("10")] * 5,
        "High": [Decimal("10.2")] * 5,
        "Low": [Decimal("9.9")] * 5,
        "Close": [Decimal("10")] * 5,
        "Volume": [1000] * 5,
    })
    df_w = pl.DataFrame({
        "datetime": [datetime(2026, 7, 31)],          # 周五键控：与 1d 周五 00:00 碰撞
        "Open": [Decimal("9")],                        # 周一价（错误价）
        "High": [Decimal("10.5")],
        "Low": [Decimal("8.9")],
        "Close": [Decimal("10.5")],
        "Volume": [5000],
    })
    # "1w" 排在后：修复前后周期覆盖前周期 → 周五行被 1w 污染
    klines = {stock: {"1d": df_d, "1w": df_w}}

    port, ctx = _portfolio_with_strategy()
    cache = {(1, stock, datetime(2026, 7, 30)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_time == datetime(2026, 7, 31)
    assert trades[0].price == Decimal("10")  # 1d open，非 1w 周一价 9


def test_weekly_bar_monday_keyed_close_is_not_future_leak():
    """周一键控周线：1w 行 close=周五收盘，若覆盖周一 1d 行 → 风管用未来价。

    持仓成本 11、止损 5%（线 10.45）。周一(7/27) 1d close=10 → 应触发止损，
    周二(7/28) 成交；1w 行（周一键控）close=12（周五收盘，未来价）→ 若污染则不触发。
    """
    from core.engine.event import TradeEvent
    stock = "000001.SZ"
    df_d = pl.DataFrame({
        "datetime": [datetime(2026, 7, 27), datetime(2026, 7, 28)],
        "Open": [Decimal("10"), Decimal("10")],
        "High": [Decimal("10.2"), Decimal("10.2")],
        "Low": [Decimal("9.9"), Decimal("9.9")],
        "Close": [Decimal("10"), Decimal("10")],
        "Volume": [1000, 1000],
    })
    df_w = pl.DataFrame({
        "datetime": [datetime(2026, 7, 27)],          # 周一键控：与 1d 周一 00:00 碰撞
        "Open": [Decimal("10")],
        "High": [Decimal("12")],
        "Low": [Decimal("9.9")],
        "Close": [Decimal("12")],                      # 周五收盘（未来价）
        "Volume": [5000],
    })
    klines = {stock: {"1d": df_d, "1w": df_w}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("1.0"), max_positions=5)
    ctx.formula_signals = []
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    pos = Position(stock)
    pos.apply_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=stock,
        trade_type=TradeType.BUY, price=Decimal("11"), quantity=100,
        amount=Decimal("1100"), commission=Decimal("0"), stamp_duty=Decimal("0"),
        trade_time=datetime(2026, 7, 24, 9, 30),
    ))
    ctx.positions[stock] = pos
    port.strategies.append(ctx)

    result = BacktestEngine().run(port, klines=klines, signal_cache={})

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].signal_type == SignalType.STOP_LOSS
    assert sells[0].trade_time == datetime(2026, 7, 28)


def test_pure_weekly_backtest_still_fills():
    """纯 1w 组合（无更细粒度数据）：1w 行保留，信号→成交链路不受影响。"""
    stock = "000001.SZ"
    df_w = pl.DataFrame({
        "datetime": [datetime(2026, 7, 24), datetime(2026, 7, 31)],
        "Open": [Decimal("10"), Decimal("10")],
        "High": [Decimal("10.2"), Decimal("10.2")],
        "Low": [Decimal("9.9"), Decimal("9.9")],
        "Close": [Decimal("10"), Decimal("10")],
        "Volume": [5000, 5000],
    })
    klines = {stock: {"1w": df_w}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1w",
                          capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.9"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    cache = {(1, stock, datetime(2026, 7, 24)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.BUY
    # 周五 00:00 触发 → 打 signal_bar_date → 下一交易日（7/31）成交
    assert trades[0].trade_time == datetime(2026, 7, 31)
    assert trades[0].price == Decimal("10")


def test_pending_signals_summary_when_short_range_never_fills():
    """D9：短区间内 1w 信号永不成交 → 收尾统计 pending_order_count/summary 可识别。"""
    stock = "000001.SZ"
    df_w = pl.DataFrame({
        "datetime": [datetime(2026, 7, 24)],
        "Open": [Decimal("10")],
        "High": [Decimal("10.2")],
        "Low": [Decimal("9.9")],
        "Close": [Decimal("10")],
        "Volume": [5000],
    })
    klines = {stock: {"1w": df_w}}

    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1w",
                          capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.9"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    cache = {(1, stock, datetime(2026, 7, 24)): [{"name": "open_sig", "value": 1}]}
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    assert result["trades"] == []
    assert result["pending_order_count"] == 1
    assert result["pending_order_summary"][0]["stock_code"] == stock
    assert result["pending_order_summary"][0]["period"] == "1w"


# ===========================================================================
# #2 静默丢弃修复：待成交订单遇停牌/无行情不丢弃，延后至下一有价 bar 重试
# ===========================================================================
def _two_stock_klines(rows_a, rows_b):
    """双股票 1d klines：A 全程有行情，B 可缺行（模拟停牌）。"""
    def _df(rows):
        return pl.DataFrame({
            "datetime": [r[0] for r in rows],
            "Open": [r[1] for r in rows],
            "High": [r[2] for r in rows],
            "Low": [r[3] for r in rows],
            "Close": [r[4] for r in rows],
            "Volume": [r[5] for r in rows],
        })
    return {
        "000001.SZ": {"1d": _df(rows_a)},
        "600001.SH": {"1d": _df(rows_b)},
    }


_ROWS_A = [  # A 全程有行情（撑起 7/30、7/31 的 bar）
    (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
    (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("10.0"), Decimal("10.4"), 1000),
    (datetime(2026, 7, 31), Decimal("10.4"), Decimal("10.6"), Decimal("10.1"), Decimal("10.5"), 1000),
    (datetime(2026, 8, 1), Decimal("10.5"), Decimal("10.8"), Decimal("10.2"), Decimal("10.6"), 1000),
]
# B：7/30、7/31 停牌缺行，8/1 复牌。7/29 close=18.5（成本 20，亏 7.5% 触发止损）
_ROWS_B_SUSPENDED = [
    (datetime(2026, 7, 29), Decimal("20"), Decimal("20.5"), Decimal("18.3"), Decimal("18.5"), 1000),
    (datetime(2026, 8, 1), Decimal("21"), Decimal("21.5"), Decimal("20.8"), Decimal("21.0"), 1000),
]


def test_run_suspended_buy_carried_until_quoted():
    """#2 BUY 遇停牌不静默丢弃：延后至复牌 bar open 成交，no_market_data 仅首 bar 记 1 条。

    7/29 B 触发 OPEN → BUY 排队；7/30、7/31 bar 存在（A 有行情）但 B 无 open 价
    → 延后重试（首 bar 记 1 条 defer 决策事件）；8/1 复牌 @21 成交。
    """
    klines = _two_stock_klines(_ROWS_A, _ROWS_B_SUSPENDED)
    port, ctx = _portfolio_with_strategy()
    # 本用例只验证停牌延后；复牌 18.5→21 的跳空会命中涨跌停门控，显式关闭隔离
    port.price_limit_check_enabled = False
    cache = {
        (1, "600001.SH", datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
    }

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    # 修复前：订单在 7/30 无价被静默丢弃，trades 为空
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.BUY
    assert trades[0].stock_code == "600001.SH"
    assert trades[0].price == Decimal("21")  # 8/1 复牌 open 成交
    assert trades[0].trade_time == datetime(2026, 8, 1)
    # 决策事件：仅首次延后记 1 条（两个停牌 bar 不刷屏）
    no_md = [d for d in result["decisions"] if d["gate"] == "no_market_data"]
    assert len(no_md) == 1
    assert no_md[0]["action"] == "defer"
    assert no_md[0]["stock_code"] == "600001.SH"


def test_run_suspended_sell_stop_loss_carried_until_quoted():
    """#2 止损 SELL 遇停牌不静默丢弃：延后至复牌 open 成交（止损不被遗忘）。

    预置 B 1000 股 @20；7/29 close=18.5 亏 7.5% > 5% 触发 STOP_LOSS → SELL 排队；
    7/30、7/31 B 停牌延后；8/1 复牌 @21 成交。
    """
    klines = _two_stock_klines(_ROWS_A, _ROWS_B_SUSPENDED)
    port, ctx = _portfolio_with_strategy()
    from core.engine.event import TradeEvent
    pos = Position("600001.SH")
    pos.apply_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code="600001.SH",
        trade_type=TradeType.BUY, price=Decimal("20"), quantity=1000,
        amount=Decimal("20000"), commission=Decimal("0"), stamp_duty=Decimal("0"),
        trade_time=datetime(2026, 7, 28, 9, 30),
    ))
    ctx.positions["600001.SH"] = pos

    result = BacktestEngine().run(port, klines=klines, signal_cache={})

    trades = result["trades"]
    # 修复前：SELL 在 7/30 无价被静默丢弃，止损永远不执行
    assert len(trades) == 1
    assert trades[0].trade_type == TradeType.SELL
    assert trades[0].stock_code == "600001.SH"
    assert trades[0].price == Decimal("21")  # 8/1 复牌 open 成交
    no_md = [d for d in result["decisions"] if d["gate"] == "no_market_data"]
    assert len(no_md) == 1


# ===========================================================================
# 主从策略端到端回测：master 建仓 → slave 次 bar 跟进建仓 → master 清仓
# → slave 按 slave_exit_mode 跟随全平。走完整 BacktestEngine（下单次 bar open
# 成交 + 日线 signal_bar_date 延迟闸门 + T+1），验证 portfolio.py 主从编排在
# 真实多 bar 时序下闭环，而非单 bar 单测。
# ===========================================================================
_FLAT_ROWS = [  # 单股 5 根日线，价格全程平稳（避开止损/止盈/移动止损）
    (datetime(2026, 7, 29), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 1000),
    (datetime(2026, 7, 30), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 1000),
    (datetime(2026, 7, 31), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 1000),
    (datetime(2026, 8, 1), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 1000),
    (datetime(2026, 8, 4), Decimal("10"), Decimal("10.1"), Decimal("9.9"), Decimal("10"), 1000),
]


def _master_slave_portfolio(slave_exit_mode="follow_master"):
    """master(id=1) + slave(id=2, master=1) 组合。
    master 配 OPEN/CLOSE 公式；slave 只配 OPEN；两者风控阈值放宽避免干扰。"""
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)

    master = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5, role="master",
    )
    master.formula_signals = [
        {"signal_name": "m_open", "signal_type": SignalType.OPEN, "trigger_value": 1},
        {"signal_name": "m_close", "signal_type": SignalType.CLOSE, "trigger_value": 1},
    ]
    master.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.5"),
        trailing_stop_ratio=Decimal("0"),
    )

    slave = StrategyContext(
        strategy_id=2, period="1d",
        capital_ratio=Decimal("0.4"), max_positions=5,
        role="slave", master_strategy_id=1, slave_exit_mode=slave_exit_mode,
    )
    slave.formula_signals = [
        {"signal_name": "s_open", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    slave.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.5"),
        trailing_stop_ratio=Decimal("0"),
    )

    port.strategies.extend([master, slave])
    return port, master, slave


def _master_slave_cache(stock):
    """信号时序：master 7/29 开仓、7/31 清仓；slave 7/29 与 7/30 各发一次 OPEN。
    7/29 slave OPEN 时 master 尚无持仓（被闸门拦）；7/30 master 已持仓 → 放行。"""
    return {
        (1, stock, datetime(2026, 7, 29)): [{"name": "m_open", "value": 1}],
        (2, stock, datetime(2026, 7, 29)): [{"name": "s_open", "value": 1}],
        (2, stock, datetime(2026, 7, 30)): [{"name": "s_open", "value": 1}],
        (1, stock, datetime(2026, 7, 31)): [{"name": "m_close", "value": 1}],
    }


def test_e2e_master_follow_buy_then_follow_sell():
    """follow_master 闭环（状态镜像语义）：5 根日线 bar。

    7/29 master OPEN + slave OPEN（master 未持仓→slave 被拦）
    7/30 master 买单成交（@10）；slave 再发 OPEN → 放行，排单
    7/31 slave 买单成交（@10）；master CLOSE → master 卖单（master 仍持仓→slave 不跟随）
    8/1  master 卖单成交（清仓）→ slave 检出 master 已清仓 → 追加跟随卖单
    8/4  slave 跟随卖成交 → 双方清仓
    期待 4 笔成交：master BUY / slave BUY / master SELL / slave follow SELL。
    """
    stock = "000001.SZ"
    port, master, slave = _master_slave_portfolio("follow_master")
    result = BacktestEngine().run(
        port, klines=_klines(stock, _FLAT_ROWS), signal_cache=_master_slave_cache(stock),
    )
    trades = result["trades"]

    assert len(trades) == 4
    m_buy, s_buy, m_sell, s_sell = trades
    # master 先建仓（7/30 成交），slave 次 bar 跟进（7/31 成交）
    assert (m_buy.strategy_id, m_buy.trade_type, m_buy.signal_name) == (1, TradeType.BUY, "m_open")
    assert (s_buy.strategy_id, s_buy.trade_type, s_buy.signal_name) == (2, TradeType.BUY, "s_open")
    assert m_buy.trade_time == datetime(2026, 7, 30)
    assert s_buy.trade_time == datetime(2026, 7, 31)
    assert s_buy.quantity == 300  # dynamic：0.1×(0.4×99995)/10=399.98→取整 300（含佣金后净值略降）
    assert m_buy.quantity == 600  # 0.1 × (0.6×100000) / 10
    # master 清仓（8/1 成交）→ slave 下一 bar 检出并全平（8/4 成交）
    assert (m_sell.strategy_id, m_sell.trade_type, m_sell.signal_name) == (1, TradeType.SELL, "m_close")
    assert m_sell.trade_time == datetime(2026, 8, 1)
    assert (s_sell.strategy_id, s_sell.trade_type) == (2, TradeType.SELL)
    assert s_sell.signal_name == "follow_master"
    assert s_sell.quantity == s_buy.quantity
    # slave 跟随发生在 master 清仓成交之后的下一 slave bar（晚一拍，非同期）
    assert s_sell.trade_time > m_sell.trade_time
    # 末态双方清仓
    assert master.positions[stock].quantity == 0
    assert slave.positions[stock].quantity == 0
    # 决策闸门：7/29 slave 被拦截 + follow_master 触发
    gates = {d["gate"] for d in result["decisions"]}
    assert "slave_master_block" in gates
    assert "follow_master_sell" in gates


def test_e2e_master_slave_independent_slave_keeps_position():
    """slave_exit_mode=independent：master 清仓 → slave 不跟随，保留存量持仓。

    同一信号/行情下只应成交 3 笔（master 买、slave 买、master 卖），
    slave 末态仍持有 300 股（dynamic 仓位含佣金后取整），且无 follow_master 决策事件。
    """
    stock = "000001.SZ"
    port, master, slave = _master_slave_portfolio("independent")
    result = BacktestEngine().run(
        port, klines=_klines(stock, _FLAT_ROWS), signal_cache=_master_slave_cache(stock),
    )
    trades = result["trades"]

    assert len(trades) == 3
    assert [t.signal_name for t in trades] == ["m_open", "s_open", "m_close"]
    assert master.positions[stock].quantity == 0
    assert slave.positions[stock].quantity == 300
    assert "follow_master_sell" not in {d["gate"] for d in result["decisions"]}


# ===========================================================================
# B4/B5 引擎集成：rotation 端到端 + regime_tracker 因果喂入
# ===========================================================================
def _rotation_klines_6d():
    """6 根日线：A 平盘 10，B 从 10 涨到 15（动量强于 A）。"""
    days = [datetime(2026, 7, 27), datetime(2026, 7, 28), datetime(2026, 7, 29),
            datetime(2026, 7, 30), datetime(2026, 7, 31), datetime(2026, 8, 3)]
    rows_a = [(d, Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 1000)
              for d in days]
    b_closes = ["10", "11", "12", "13", "14", "15"]
    rows_b = [(d, Decimal(c), Decimal(c), Decimal(c), Decimal(c), 1000)
              for d, c in zip(days, b_closes)]
    k = _klines("000001.SZ", rows_a)
    k.update(_klines("600001.SH", rows_b))
    return k, days


def _rotation_engine_portfolio():
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("1.0"), max_positions=1,
        single_open_ratio=Decimal("0.1"),
        rotation_enabled=True, rotation_momentum_bars=3,
        rotation_hysteresis=Decimal("0.05"),
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.9"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port


def test_engine_rotation_end_to_end():
    """1 槽位满 + 更强动量新信号 → 轮出 A 换入 B：trades 含 rotation_exit SELL + 新 BUY。

    时序：d1 A OPEN → d2 成交；d5 B OPEN 触发轮动 → d6 SELL A + BUY B 成交。
    """
    klines, days = _rotation_klines_6d()
    port = _rotation_engine_portfolio()
    cache = {
        (1, "000001.SZ", days[0]): [{"name": "open_sig", "value": 1}],
        (1, "600001.SH", days[4]): [{"name": "open_sig", "value": 1}],
    }

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    trades = result["trades"]
    kinds = [(t.stock_code, t.trade_type, t.signal_name) for t in trades]
    assert ("000001.SZ", TradeType.BUY, "open_sig") in kinds
    assert ("000001.SZ", TradeType.SELL, "rotation_exit") in kinds
    assert ("600001.SH", TradeType.BUY, "open_sig") in kinds
    # 轮动日：SELL 先于 BUY（同日 open 成交，现金先释放）
    sell_i = kinds.index(("000001.SZ", TradeType.SELL, "rotation_exit"))
    buy_i = kinds.index(("600001.SH", TradeType.BUY, "open_sig"))
    assert sell_i < buy_i
    # 末态：A 清空，B 持仓 700 股（订单在信号日 d5 生成，按 d5 收盘 14 算：int(0.1*100000/14/100)*100）
    ctx = port.strategies[0]
    assert ctx.positions["000001.SZ"].quantity == 0
    assert ctx.positions["600001.SH"].quantity == 700
    assert any(ev["gate"] == "rotation_replaced" for ev in result["decisions"])


def _bull_prefed_tracker():
    """预喂 30 周平台 + 30 周每周 +2%（末周 bull），截至 2026-07-24（周五）。"""
    from core.engine.regime import CausalRegimeTracker
    vals = [100.0] * 30 + [100.0 * (1.02 ** i) for i in range(1, 31)]
    last = date(2026, 7, 24)
    series = {last - timedelta(weeks=60 - 1 - i): v for i, v in enumerate(vals)}
    tracker = CausalRegimeTracker()
    assert tracker.feed_history(series) == "bull"
    return tracker, vals[-1]


def _regime_klines_5d():
    days = [datetime(2026, 7, 27), datetime(2026, 7, 28), datetime(2026, 7, 29),
            datetime(2026, 7, 30), datetime(2026, 7, 31)]
    rows = [(d, Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 1000)
            for d in days]
    k = _klines("000001.SZ", rows)
    k.update(_klines("600001.SH", rows))
    return k, days


def _regime_engine_portfolio():
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.4"), max_positions=1,
        single_open_ratio=Decimal("0.1"),
        regime_filter_enabled=True, trend_max_positions=2,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.9"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port


def test_engine_regime_tracker_bull_widens_positions():
    """B5：bull 态槽位 1→2，第 2 只 OPEN 放行；不传 tracker（默认）仍 1 槽拦截。

    同一 klines/信号两跑对照，证明接线生效且默认行为不变。
    """
    from core.engine.regime import REGIME_BULL
    klines, days = _regime_klines_5d()
    cache = {
        (1, "000001.SZ", days[0]): [{"name": "open_sig", "value": 1}],
        (1, "600001.SH", days[1]): [{"name": "open_sig", "value": 1}],
    }
    tracker, last_close = _bull_prefed_tracker()
    # 区间内基准继续缓涨（bull 持续）
    bench = {days[i].date(): Decimal(str(last_close * (1.01 ** (i + 1))))
             for i in range(len(days))}

    port = _regime_engine_portfolio()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache,
        benchmark_data=bench, regime_tracker=tracker,
    )
    assert len(result["trades"]) == 2
    assert port.current_regime == REGIME_BULL
    ctx = port.strategies[0]
    assert ctx.positions["000001.SZ"].quantity > 0
    assert ctx.positions["600001.SH"].quantity > 0

    # 对照：不传 tracker → current_regime 恒 None → 仍按 max_positions=1 拦截
    port2 = _regime_engine_portfolio()
    result2 = BacktestEngine().run(
        port2, klines=klines, signal_cache=cache, benchmark_data=bench,
    )
    assert len(result2["trades"]) == 1
    assert port2.current_regime is None
    assert any(ev["gate"] == "max_positions_full" for ev in result2["decisions"])


# ---------------- 可转债：10 张取整 + T+0 回转（可选，默认关）----------------
def _bond_portfolio(period="1d", single_open_ratio=Decimal("1")):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period=period,
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=single_open_ratio,
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
        {"signal_name": "close_sig", "signal_type": SignalType.CLOSE, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"),
        take_profit_ratio=Decimal("0.5"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


def test_bond_open_qty_rounds_to_10_lot_when_enabled():
    """转债 10 张取整开启：60000 资金 / 价 201 → 290 张（默认 100 股取整只开 200）。"""
    bond = "111024.SH"
    klines = _klines(bond, [
        (datetime(2026, 7, 29), Decimal("201"), Decimal("201"), Decimal("201"), Decimal("201"), 100000),
        (datetime(2026, 7, 30), Decimal("201"), Decimal("201"), Decimal("201"), Decimal("201"), 100000),
    ])
    cache = {(1, bond, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}]}

    port, ctx = _bond_portfolio()
    port.bond_lot_enabled = True
    BacktestEngine().run(port, klines=klines, signal_cache=cache)
    assert ctx.positions[bond].quantity == 290

    # 对照：默认关 → 维持 100 股取整 → 200 股
    port2, ctx2 = _bond_portfolio()
    BacktestEngine().run(port2, klines=klines, signal_cache=cache)
    assert ctx2.positions[bond].quantity == 200


def _bond_5m_klines(bond):
    df = pl.DataFrame({
        "datetime": [datetime(2026, 7, 30, 9, 30),
                     datetime(2026, 7, 30, 9, 35),
                     datetime(2026, 7, 30, 9, 40)],
        "Open": [Decimal("200"), Decimal("200"), Decimal("200")],
        "High": [Decimal("200"), Decimal("200"), Decimal("200")],
        "Low": [Decimal("200"), Decimal("200"), Decimal("200")],
        "Close": [Decimal("200"), Decimal("200"), Decimal("200")],
        "Volume": [100000, 100000, 100000],
    })
    return {bond: {"5m": df}}


def test_bond_t0_same_day_sell_intraday_when_enabled():
    """T+0 开启：9:30 OPEN→9:35 买入成交；9:35 CLOSE→9:40 当日卖出成交。
    默认关（T+1）：同日 SELL 被 t1 闸门拦截，仅 1 笔 BUY。"""
    bond = "111024.SH"
    klines = _bond_5m_klines(bond)
    cache = {
        (1, bond, datetime(2026, 7, 30, 9, 30)): [{"name": "open_sig", "value": 1}],
        (1, bond, datetime(2026, 7, 30, 9, 35)): [{"name": "close_sig", "value": 1}],
    }

    port, ctx = _bond_portfolio(period="5m")
    port.bond_t0_enabled = True
    port.bond_lot_enabled = True
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)
    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1  # 当日回转卖出成功
    assert ctx.positions[bond].quantity == 0

    # 对照：默认 T+1 → SELL 当日不可卖
    port2, ctx2 = _bond_portfolio(period="5m")
    result2 = BacktestEngine().run(port2, klines=klines, signal_cache=cache)
    assert len([t for t in result2["trades"] if t.trade_type == TradeType.SELL]) == 0
    assert ctx2.positions[bond].quantity == 300
    assert any(ev["gate"] == "t1_insufficient" for ev in result2["decisions"])


# ---------------------------------------------------------------------------
# 修复 10：风控卖出缩量后的残量不得重复触发风控
# ---------------------------------------------------------------------------

def _seed_trailing_position(ctx, stock, quantity, cost="10", high="40"):
    """预置一笔「成本 10 / 持仓期最高 40」的持仓，供移动止损触发。"""
    pos = ctx.positions.setdefault(stock, Position(stock))
    pos.apply_trade(_buy_trade(cost, quantity, datetime(2026, 7, 28, 9, 30)))
    pos.highest_price = Decimal(high)
    return pos


def test_trailing_stop_triggers_on_close_and_fills_next_open():
    """移动止损时点：D 日**收盘**较峰值回撤≥阈值即触发，D+1 **开盘**成交。

    禁止用 D 日收盘（更不能用由 D 日收盘推导出的止损价）在 D 日成交——那是
    前视：当日收盘才知道「该以更高价卖出」，却把成交价放回当日。回归锁定：
    触发日收盘 38、次日开盘 36 → 成交价必须是 36。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 27), Decimal("40"), Decimal("40"),
         Decimal("40"), Decimal("40"), 100000),
        (datetime(2026, 7, 28), Decimal("40"), Decimal("40"),
         Decimal("40"), Decimal("40"), 100000),
        # 收盘 38 = 相对峰值 40 回撤 5% → 触发（盘中最低 37 不参与判定）
        (datetime(2026, 7, 29), Decimal("39"), Decimal("39"),
         Decimal("37"), Decimal("38"), 100000),
        # 次日开盘 36 → 成交价只能是 36
        (datetime(2026, 7, 30), Decimal("36"), Decimal("36.5"),
         Decimal("35.5"), Decimal("36"), 100000),
        (datetime(2026, 7, 31), Decimal("36"), Decimal("36"),
         Decimal("36"), Decimal("36"), 100000),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.9"),
                                         trailing=Decimal("0.05"))
    _seed_trailing_position(ctx, stock, 1000, cost="40", high="40")
    port.account.cash = Decimal("50000")

    result = BacktestEngine().run(port, klines=klines, signal_cache={})

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].signal_type == SignalType.TRAILING_STOP
    # 触发日（7/29）收盘 38 不成交；成交发生在 7/30 开盘 36
    assert sells[0].trade_time.date().isoformat() == "2026-07-30"
    assert sells[0].price == Decimal("36")
    triggers = [d for d in result["decisions"]
                if d.get("gate") == "trailing_stop" and d.get("action") == "trigger"]
    assert len(triggers) == 1
    assert triggers[0]["bar_time"].date().isoformat() == "2026-07-29"


def test_risk_sell_shrink_carries_residual_without_retrigger():
    """成交量上限缩量跨 3 日成交：风控只触发 1 次，成交 3 笔，最终清仓。

    对齐实盘 inflight_sell：同一 (策略, 代码, SELL) 未结清（含缩量残量）时，
    不再重复产生 trigger 事件与新订单，残量挂在原单上于后续 bar 继续成交。
    口径（2026-11-19）：上限 = 成交日之前日均量 × 10%（无前视），故前两日提供
    历史量；7/29 跌破移动止损线触发，7/29–7/31 逐日缩量成交直至清仓。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        # 触发前的历史量（价格 40 = 种子最高价，不触发移动止损/止盈）
        (datetime(2026, 7, 27), Decimal("40"), Decimal("40"), Decimal("40"), Decimal("40"), 31140),
        (datetime(2026, 7, 28), Decimal("40"), Decimal("40"), Decimal("40"), Decimal("40"), 31140),
        # 7/29 跌到 38（-5% = 阈值）→ 触发移动止损；基准 = 前两日均量 31140 → 上限 3114
        (datetime(2026, 7, 29), Decimal("38"), Decimal("38"), Decimal("38"), Decimal("38"), 31140),
        (datetime(2026, 7, 30), Decimal("38"), Decimal("38"), Decimal("38"), Decimal("38"), 44520),
        (datetime(2026, 7, 31), Decimal("38"), Decimal("38"), Decimal("38"), Decimal("38"), 2340),
        # 8/1 收尾：基准 = 前 5 日均量 28056 → 上限 2805 ≥ 剩余 1238 → 清仓
        (datetime(2026, 8, 1), Decimal("38"), Decimal("38"), Decimal("38"), Decimal("38"), 2340),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.9"),
                                         trailing=Decimal("0.05"))
    port.volume_limit_enabled = True
    port.volume_limit_ratio = Decimal("0.10")
    # 成本=最高价=40：价格持平不触发止损/止盈，7/29 跌破 5% 才触发移动止损
    _seed_trailing_position(ctx, stock, 7800, cost="40", high="40")
    port.account.cash = Decimal("22000")

    result = BacktestEngine().run(
        port, klines=klines, signal_cache={},
        run_options={"liquidity_caliber": "prev5d_avg"})

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    # 7/30: 7800→3114（基准 31140）；7/31: 4686→3448（基准 34485）；8/1: 1238 清仓
    assert [int(t.quantity) for t in sells] == [3114, 3448, 1238]
    assert ctx.positions[stock].quantity == 0

    triggers = [d for d in result["decisions"]
                if d.get("gate") == "trailing_stop" and d.get("action") == "trigger"]
    assert len(triggers) == 1
    carries = [d for d in result["decisions"] if d.get("gate") == "risk_sell_residual"]
    assert [int(d["requested_qty"]) for d in carries] == [4686, 1238]
    assert sells[0].signal_type == SignalType.TRAILING_STOP
    assert all(t.signal_type == SignalType.TRAILING_STOP for t in sells)
    # 统计口径：triggered（真实触发次数）与 fill_attempts（缩量分批成交次数）
    assert result["risk_sell_trigger_count"] == 1
    assert result["risk_sell_fill_attempts"] == 3
    # D9 收尾统计一致：残量跨日卖完后无挂单
    assert result["pending_order_count"] == 0


def test_time_stop_shrink_carries_residual_without_retrigger():
    """时间止损（hybrid）也只在缩量前触发 1 次：残量回队后不再逐 bar 全平。

    回归（2026-12-24）：time_stop 复用 SignalType.CLOSE，此前不在风控卖单类型
    集合内 → 缩量残仓回队后下一根 bar 又触发一次全平，trigger 次数/订单数虚高、
    退出原因统计偏大（实盘 _dedupe_inflight_sells 对所有卖单去重，两端不一致）。
    """
    stock = "000001.SZ"
    klines = _klines(stock, [
        # 触发前的历史量（价格 40 = 种子最高价，不动移动止损/止盈）
        (datetime(2026, 7, 27), Decimal("40"), Decimal("40"),
         Decimal("40"), Decimal("40"), 31140),
        (datetime(2026, 7, 28), Decimal("40"), Decimal("40"),
         Decimal("40"), Decimal("40"), 31140),
        # 7/29：持有 1 个交易日 ≥ time_stop_bars=1 → 时间止损全平触发
        (datetime(2026, 7, 29), Decimal("38"), Decimal("38"),
         Decimal("38"), Decimal("38"), 31140),
        (datetime(2026, 7, 30), Decimal("38"), Decimal("38"),
         Decimal("38"), Decimal("38"), 44520),
        (datetime(2026, 7, 31), Decimal("38"), Decimal("38"),
         Decimal("38"), Decimal("38"), 2340),
        (datetime(2026, 8, 1), Decimal("38"), Decimal("38"),
         Decimal("38"), Decimal("38"), 2340),
    ])
    port, ctx = _portfolio_with_strategy(
        stop_loss=Decimal("0.9"), exit_mode="hybrid", time_stop_bars=1)
    port.volume_limit_enabled = True
    port.volume_limit_ratio = Decimal("0.10")
    _seed_trailing_position(ctx, stock, 7800, cost="40", high="40")
    port.account.cash = Decimal("22000")

    result = BacktestEngine().run(
        port, klines=klines, signal_cache={},
        run_options={"liquidity_caliber": "prev5d_avg"})

    triggers = [d for d in result["decisions"]
                if d.get("gate") == "time_stop" and d.get("action") == "trigger"]
    assert len(triggers) == 1
    assert triggers[0]["bar_time"].date().isoformat() == "2026-07-29"
    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert [int(t.quantity) for t in sells] == [3114, 3448, 1238]
    assert all(t.signal_type == SignalType.CLOSE for t in sells)
    assert all(t.signal_name == "time_stop" for t in sells)
    assert ctx.positions[stock].quantity == 0
    # 统计口径：真实触发 1 次 vs 缩量分批成交 3 笔（time_stop 同属风控卖单）
    assert result["risk_sell_trigger_count"] == 1
    assert result["risk_sell_fill_attempts"] == 3
    assert result["pending_order_count"] == 0


def test_formula_close_signal_not_treated_as_risk_sell():
    """真正的公式 CLOSE（整仓调仓）不得因 signal_name='time_stop' 之外被误纳入。"""
    from core.engine.backtest_engine import _is_risk_sell_order
    from core.engine.event import OrderEvent

    def _order(signal_name, signal_type=SignalType.CLOSE):
        return OrderEvent(
            strategy_id=1, portfolio_id=1, stock_code="000001.SZ",
            trade_type=TradeType.SELL, signal_type=signal_type, quantity=100,
            signal_name=signal_name)

    assert _is_risk_sell_order(_order("time_stop")) is True
    assert _is_risk_sell_order(_order("close_sig")) is False
    assert _is_risk_sell_order(
        _order("time_stop", SignalType.OPEN)) is False


def test_risk_sell_retrigger_works_after_position_cleared():
    """先缩量清仓、再经公式 OPEN 重开：第二次风控仍能正常触发（释放状态不残留）。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 100000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 31140),
        (datetime(2026, 7, 31), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 44520),
        (datetime(2026, 8, 1), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 2340),
        # 清仓后重开：8/4 触发 OPEN（8/5 开盘买入），8/5 收盘跌破买价 5% 再次触发移动止损
        (datetime(2026, 8, 4), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 100000),
        (datetime(2026, 8, 5), Decimal("10"), Decimal("10"), Decimal("9"), Decimal("9"), 100000),
        (datetime(2026, 8, 6), Decimal("9"), Decimal("9"), Decimal("9"), Decimal("9"), 100000),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.9"),
                                         trailing=Decimal("0.05"))
    port.volume_limit_enabled = True
    port.volume_limit_ratio = Decimal("0.10")
    _seed_trailing_position(ctx, stock, 7800)
    port.account.cash = Decimal("22000")
    cache = {
        (1, stock, datetime(2026, 8, 4)): [{"name": "open_sig", "value": 1}],
    }

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    triggers = [d for d in result["decisions"]
                if d.get("gate") == "trailing_stop" and d.get("action") == "trigger"]
    assert len(triggers) == 2  # 第一次缩量清仓 + 重开后的第二次
    buys = [t for t in result["trades"] if t.trade_type == TradeType.BUY]
    assert len(buys) == 1
    assert ctx.positions[stock].quantity == 0
    assert result["pending_order_count"] == 0


def test_risk_sell_full_fill_unchanged_without_residual_event():
    """未触发缩量的整仓风控卖出与改动前一致：1 次触发 + 1 笔成交 + 无残量事件。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 100000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), 100000),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.9"),
                                         trailing=Decimal("0.05"))
    port.volume_limit_enabled = True
    port.volume_limit_ratio = Decimal("0.10")
    _seed_trailing_position(ctx, stock, 1000)
    port.account.cash = Decimal("90000")

    result = BacktestEngine().run(port, klines=klines, signal_cache={})

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert [int(t.quantity) for t in sells] == [1000]
    assert ctx.positions[stock].quantity == 0
    assert not [d for d in result["decisions"] if d.get("gate") == "risk_sell_residual"]
    assert result["risk_sell_trigger_count"] == 1
    assert result["risk_sell_fill_attempts"] == 1


# ===========================================================================
# 2026-11-16 核查修复（P1）：涨跌停前收按「(代码, 交易日)」、在途单最大存活期
# ===========================================================================
def test_build_prev_close_by_day_is_previous_trading_day_last_close():
    """前收 = 上一交易日**最后一根 bar（任意周期）**收盘，同一天内恒定。

    修复前键为 (code, period) 且每根 bar 覆写：5m 策略当日第二根起前收变成上一根
    5m 收盘，涨停价≈1.1×5 分钟前收盘（封板买/跌停卖都能成交）。
    """
    from core.engine.backtest_engine import build_prev_close_by_day
    code = "000001.SZ"
    d1, d2 = date(2026, 7, 29), date(2026, 7, 30)
    five_min = pl.DataFrame({
        "datetime": [
            datetime(2026, 7, 29, 14, 55), datetime(2026, 7, 29, 15, 0),
            datetime(2026, 7, 30, 9, 35), datetime(2026, 7, 30, 10, 0),
        ],
        "Open": [Decimal("10"), Decimal("10.2"), Decimal("10.5"), Decimal("10.6")],
        "High": [Decimal("10.3"), Decimal("10.6"), Decimal("10.8"), Decimal("10.9")],
        "Low": [Decimal("9.9"), Decimal("10.1"), Decimal("10.4"), Decimal("10.5")],
        "Close": [Decimal("10.2"), Decimal("10.5"), Decimal("10.6"), Decimal("10.7")],
        "Volume": [100, 200, 300, 400],
    })
    table = build_prev_close_by_day({code: {"5m": five_min}})
    # 7/29 是首日 → 无前收；7/30 的前收取 7/29 收盘（15:00 = 10.5），不是 10.2/10.6
    assert (code, d1) not in table
    assert table[(code, d2)] == Decimal("10.5")


def test_build_prev_close_by_day_mixed_period_prefers_latest_timestamp():
    """同日有日线与分钟线时，取最晚时间戳的收盘（分钟线 15:00 覆盖日线 00:00）。"""
    from core.engine.backtest_engine import build_prev_close_by_day
    code = "600000.SH"
    klines = {code: {
        "1d": pl.DataFrame({
            "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30)],
            "Close": [Decimal("10.1"), Decimal("10.3")],
        }),
        "5m": pl.DataFrame({
            "datetime": [datetime(2026, 7, 29, 15, 0),
                         datetime(2026, 7, 30, 9, 35)],
            "Close": [Decimal("10.9"), Decimal("11.0")],
        }),
    }}
    table = build_prev_close_by_day(klines)
    # 7/30 的前收取 7/29 最晚时间戳（5m 15:00 的 10.9），不是日线的 10.1
    assert table[(code, date(2026, 7, 30))] == Decimal("10.9")


def test_build_volume_ref_by_day_uses_prev_days_only_no_lookahead():
    """成交量基准 = 成交日之前 5 个有效交易日日均量，**绝不含当日**。

    旧口径直接用成交当根 bar 的 Volume（日线即当日全天量），属于未来信息；
    新口径与实盘 `_daily_reference_volume` 统一为 prev5d_avg。
    """
    from core.engine.backtest_engine import build_volume_ref_by_day
    code = "600000.SH"
    days = [date(2026, 7, 27) + timedelta(days=i) for i in range(6)]
    daily = pl.DataFrame({
        "datetime": [datetime(d.year, d.month, d.day) for d in days],
        # 最后一天 9,000 是当日巨量：若被计入分母即为前视
        "Volume": [100, 200, 300, 400, 500, 9000],
    })
    table = build_volume_ref_by_day({code: {"1d": daily}})

    assert (code, days[0]) not in table          # 首日无历史
    assert table[(code, days[1])] == 100         # 不足 5 日按已有天数均值
    assert table[(code, days[5])] == 300         # (100+200+300+400+500)/5，不含 9000


def test_build_volume_ref_by_day_falls_back_to_intraday_sum():
    """无日线时用最细分钟周期按日累加（不重复计多周期）。"""
    from core.engine.backtest_engine import build_volume_ref_by_day
    code = "000001.SZ"
    five_min = pl.DataFrame({
        "datetime": [datetime(2026, 7, 29, 9, 35),
                     datetime(2026, 7, 29, 9, 40),
                     datetime(2026, 7, 30, 9, 35)],
        "Volume": [100, 150, 9999],
    })
    table = build_volume_ref_by_day({code: {"5m": five_min}})
    # 7/30 的基准 = 7/29 全天累加 250，不含 7/30 的 9999
    assert table[(code, date(2026, 7, 30))] == 250


def test_build_volume_ref_by_day_weekly_only_gives_no_key():
    """纯周线无法还原日量 → 不给键（调用方 fail-open），不猜当日量。"""
    from core.engine.backtest_engine import build_volume_ref_by_day
    code = "000001.SZ"
    weekly = pl.DataFrame({
        "datetime": [datetime(2026, 7, 27), datetime(2026, 8, 3)],
        "Volume": [700, 800],
    })
    table = build_volume_ref_by_day({code: {"1w": weekly}})
    assert not table


# ===========================================================================
# 2026-11-25：除权日涨跌停基准（不复权口径按交易所除权参考价）
# ===========================================================================
def test_build_prev_close_by_day_ex_cash_dividend_uses_reference_price():
    """除息日前收 = (上一交易日收盘 - 每股现金)；派生的涨停/跌停价同基准。

    真实样本 600256.SH：2025-07-18 除息 0.622，7/17 收 6.08。
    交易所除权参考价 = 6.08 - 0.622 = 5.458。旧口径仍用 6.08：
    - 跌停价 5.47（真实 4.91）→ 除息日开盘 5.48 被误判「跌停卖不出」；
    - 涨停价 6.69（真实 6.00）→ 开盘 6.20 的买单被误放行，高估成交。
    """
    from core.engine.backtest_engine import build_prev_close_by_day
    from core.engine.corporate_actions import (
        CorporateActionEvent, CorporateActionTimeline)
    code = "600256.SH"
    ex_date = date(2025, 7, 18)
    klines = {code: {"1d": pl.DataFrame({
        "datetime": [datetime(2025, 7, 17), datetime(2025, 7, 18)],
        "Open": [Decimal("6.10"), Decimal("5.48")],
        "High": [Decimal("6.12"), Decimal("5.50")],
        "Low": [Decimal("6.05"), Decimal("5.40")],
        "Close": [Decimal("6.08"), Decimal("5.45")],
        "Volume": [1000, 2000],
    })}}
    tl = CorporateActionTimeline([
        CorporateActionEvent(code=code, event_type="dividend",
                             ex_date=ex_date,
                             cash_per_share=Decimal("0.622")),
    ])

    raw = build_prev_close_by_day(klines)
    assert raw[(code, ex_date)] == Decimal("6.08")   # 默认口径：旧行为逐字不变

    adjusted = build_prev_close_by_day(
        klines, corporate_timeline=tl, adjust_ex_rights=True)
    assert adjusted[(code, ex_date)] == Decimal("5.458")

    # 引擎内涨跌停价公式（front 主板 10%，量化到分）：按除权参考价派生
    def _limits(pc):
        return ((pc * Decimal("1.1")).quantize(Decimal("0.01")),
                (pc * Decimal("0.9")).quantize(Decimal("0.01")))

    assert _limits(raw[(code, ex_date)]) == (Decimal("6.69"), Decimal("5.47"))
    assert _limits(adjusted[(code, ex_date)]) == (Decimal("6.00"), Decimal("4.91"))
    # 旧口径 5.48 > 跌停 5.47（卖得出），但 6.20 的买单 6.20 < 6.69 被放行，
    # 而真实涨停只有 6.00 → 正是「偏激进高估成交」。
    assert Decimal("5.48") > Decimal("5.47")
    assert Decimal("6.20") < Decimal("6.69")
    assert Decimal("6.20") >= Decimal("6.00")


def test_build_prev_close_by_day_ex_split_uses_reference_price():
    """10 送 10（share_ratio=1）：前收 20 → 除权参考价 10，跌停 9.00 而非 18.00。"""
    from core.engine.backtest_engine import build_prev_close_by_day
    from core.engine.corporate_actions import (
        CorporateActionEvent, CorporateActionTimeline)
    code = "600001.SH"
    ex_date = date(2026, 7, 30)
    klines = {code: {"1d": pl.DataFrame({
        "datetime": [datetime(2026, 7, 29), datetime(2026, 7, 30)],
        "Close": [Decimal("20"), Decimal("10.5")],
    })}}
    tl = CorporateActionTimeline([
        CorporateActionEvent(code=code, event_type="split", ex_date=ex_date,
                             share_ratio=Decimal("1")),
    ])
    assert build_prev_close_by_day(klines)[(code, ex_date)] == Decimal("20")
    table = build_prev_close_by_day(
        klines, corporate_timeline=tl, adjust_ex_rights=True)
    assert table[(code, ex_date)] == Decimal("10")
    limit_down = (table[(code, ex_date)] * Decimal("0.9")).quantize(
        Decimal("0.01"))
    assert limit_down == Decimal("9.00")     # 旧口径 18.00：开盘 10.5 会被误判跌停


def test_run_ex_rights_prev_close_wired_for_backtest_raw():
    """端到端接线：backtest_raw 组合的除息日，挂单卖出不再被旧前收误判跌停。

    7/29 收 10.00 → 触发 CLOSE；7/30 除息 0.6 元，open 8.80。
    除权参考前收 9.40 → 跌停 8.46 → 8.80 卖得出（旧前收 10.00 → 9.00 → 被延后）。
    """
    from core.engine.corporate_actions import (
        CorporateActionEvent, CorporateActionTimeline)
    stock = "600001.SH"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10.0"), Decimal("10.1"), Decimal("9.9"),
         Decimal("10.0"), 1000),
        (datetime(2026, 7, 30), Decimal("8.8"), Decimal("8.9"), Decimal("8.7"),
         Decimal("8.8"), 1000),
    ])
    port, ctx = _portfolio_with_strategy(stop_loss=Decimal("0.5"))
    ctx.formula_signals = [
        {"signal_name": "close_sig", "signal_type": SignalType.CLOSE,
         "trigger_value": 1},
    ]
    pos = ctx.positions.setdefault(stock, Position(stock))
    pos.apply_trade(_buy_trade("10", 1000, datetime(2026, 6, 1, 9, 30)))
    port.corporate_action_mode = "backtest_raw"
    port.corporate_timeline = CorporateActionTimeline([
        CorporateActionEvent(code=stock, event_type="dividend",
                             ex_date=date(2026, 7, 30),
                             cash_per_share=Decimal("0.6")),
    ])
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "close_sig", "value": 1}],
    }
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].trade_time.date() == date(2026, 7, 30)
    assert sells[0].price == Decimal("8.8")
    assert not [d for d in result["decisions"] if d["gate"] == "price_limit"]


# ===========================================================================
# 2026-11-25：限价成交模型（limit_fill_enabled，默认关）
# ===========================================================================
def _limit_fill_scenario():
    """止损单 7/30 触发（委托价 9.0），7/31 区间 8.5–8.8 未穿越，8/3 穿越。"""
    stock = "000001.SZ"
    klines = _klines(stock, [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"),
         Decimal("10.2"), 1000),
        (datetime(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"),
         Decimal("9.0"), 1000),
        (datetime(2026, 7, 31), Decimal("8.6"), Decimal("8.8"), Decimal("8.5"),
         Decimal("8.6"), 1000),
        (datetime(2026, 8, 3), Decimal("9.1"), Decimal("9.2"), Decimal("9.0"),
         Decimal("9.1"), 1000),
    ])
    port, ctx = _portfolio_with_strategy()
    cache = {
        (1, stock, datetime(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
    }
    return stock, klines, port, ctx, cache


def test_limit_fill_enabled_defers_until_price_crosses():
    """开启后：7/31 high 8.8 < 委托价 9.0 未成交 → 顺延并记 limit_not_filled；
    8/3 high 9.2 ≥ 9.0 成交（价取当日 open 9.1）。"""
    stock, klines, port, ctx, cache = _limit_fill_scenario()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache,
        run_options={"limit_fill_enabled": True})

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].trade_time.date() == date(2026, 8, 3)
    assert sells[0].price == Decimal("9.1")
    unfilled = [d for d in result["decisions"] if d["gate"] == "limit_not_filled"]
    assert len(unfilled) == 1
    assert unfilled[0]["bar_time"] == datetime(2026, 7, 31)
    assert unfilled[0]["action"] == "defer"


def test_limit_fill_disabled_keeps_next_bar_open_fill():
    """默认关：7/31 开盘 8.6 直接成交（旧行为逐字不变），不产生 limit_not_filled。"""
    stock, klines, port, ctx, cache = _limit_fill_scenario()
    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    sells = [t for t in result["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].trade_time.date() == date(2026, 7, 31)
    assert sells[0].price == Decimal("8.6")
    assert not [d for d in result["decisions"] if d["gate"] == "limit_not_filled"]


def _weekday_dates(start: date, n: int):
    out = []
    cur = start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def test_pending_order_expires_after_max_trading_days():
    """停牌导致在途买单一再顺延 → 超过 20 个交易日后作废，不再按复牌价成交。

    修复前 deferred 单无限期留在队列，几个月后复牌仍按当日 open 成交（等于凭空
    补做一笔早已过期的决策）。B 全程无行情，A 提供 25 个交易日 bar 推进时间。
    """
    days = _weekday_dates(date(2026, 7, 1), 25)
    rows_a = [
        (datetime(d.year, d.month, d.day), Decimal("10"), Decimal("10.2"),
         Decimal("9.8"), Decimal("10"), 1000)
        for d in days
    ]
    rows_b = [(datetime(2026, 7, 1), Decimal("5"), Decimal("5.1"),
               Decimal("4.9"), Decimal("5"), 1000)]
    klines = _two_stock_klines(rows_a, rows_b)
    port, ctx = _portfolio_with_strategy()
    port.price_limit_check_enabled = False
    cache = {(1, "600001.SH", datetime(2026, 7, 1)): [{"name": "open_sig", "value": 1}]}

    result = BacktestEngine().run(port, klines=klines, signal_cache=cache)

    assert not result["trades"], "停牌全程不应有成交"
    expired = [d for d in result["decisions"] if d["gate"] == "pending_order_expired"]
    assert len(expired) == 1
    assert expired[0]["action"] == "cancel"
    # 第 21 个交易日（下标 20）触发作废
    assert expired[0]["bar_time"].date() == days[20]


def test_pending_order_max_days_zero_disables_expiry():
    """pending_order_max_days<=0 = 保留旧行为（无限顺延），供回归对比。"""
    days = _weekday_dates(date(2026, 7, 1), 25)
    rows_a = [
        (datetime(d.year, d.month, d.day), Decimal("10"), Decimal("10.2"),
         Decimal("9.8"), Decimal("10"), 1000)
        for d in days
    ]
    rows_b = [(datetime(2026, 7, 1), Decimal("5"), Decimal("5.1"),
               Decimal("4.9"), Decimal("5"), 1000)]
    klines = _two_stock_klines(rows_a, rows_b)
    port, ctx = _portfolio_with_strategy()
    port.price_limit_check_enabled = False
    cache = {(1, "600001.SH", datetime(2026, 7, 1)): [{"name": "open_sig", "value": 1}]}

    result = BacktestEngine().run(
        port, klines=klines, signal_cache=cache, pending_order_max_days=0)

    assert not [d for d in result["decisions"] if d["gate"] == "pending_order_expired"]


# ===========================================================================
# 资金池 L2 借据建模（0021 B3，loan_model_plan 默认关闭）
# ===========================================================================

_LOAN_MAIN_CODE = "600000.SH"
_LOAN_BORROW_CODES = ["%06d.SZ" % i for i in range(2, 10)]  # 8 只借款方标的
_LOAN_DAYS = [datetime(2026, 8, 3 + i) for i in range(9)]


def _loan_setup(conc=Decimal("0.02")):
    """A（出借方）与 B（借款方）同组合；单票集中度 2% 使双方额度由 r×F 压到 2000。

    双方 capital_ratio=0.5、单仓 10%、8 槽 → 各自 Entitlement = 8×2000 = 16000；
    单笔下单量仍按 r×F = 5000（集中度只压额度，不改下单量）。
    """
    pm = PortfolioRiskManager(
        max_drawdown=Decimal("0.9"), daily_loss_limit=Decimal("0.9"))
    port = Portfolio(
        portfolio_id=7, initial_capital=Decimal("100000"), risk_manager=pm)
    port.max_single_position_pct = conc
    lender = StrategyContext(
        strategy_id=1, period="1d", capital_ratio=Decimal("0.5"),
        max_positions=8, single_open_ratio=Decimal("0.1"))
    borrower = StrategyContext(
        strategy_id=2, period="1d", capital_ratio=Decimal("0.5"),
        max_positions=8, single_open_ratio=Decimal("0.1"))
    for ctx in (lender, borrower):
        ctx.formula_signals = [
            {"signal_name": "open_sig", "signal_type": SignalType.OPEN,
             "trigger_value": 1},
        ]
        port.strategies.append(ctx)
    return port, lender, borrower


def _loan_klines_and_cache():
    """9 个交易日、9 只标的、恒定价 10（无容量/涨跌停干扰）。

    出借方第 1 日 1 个信号；借款方第 1–8 日每天 1 个新标的信号（次日开盘成交，
    持仓逐日累积，额度闸才能逐次生效；同 bar 多单不计在途，故错开）。
    """
    codes = [_LOAN_MAIN_CODE] + _LOAN_BORROW_CODES
    klines = {}
    for code in codes:
        klines[code] = {"1d": pl.DataFrame({
            "datetime": _LOAN_DAYS,
            "Open": [Decimal("10")] * len(_LOAN_DAYS),
            "High": [Decimal("10.1")] * len(_LOAN_DAYS),
            "Low": [Decimal("9.9")] * len(_LOAN_DAYS),
            "Close": [Decimal("10")] * len(_LOAN_DAYS),
            "Volume": [1_000_000] * len(_LOAN_DAYS),
        })}
    cache = {(1, _LOAN_MAIN_CODE, _LOAN_DAYS[0]): [{"name": "open_sig", "value": 1}]}
    for i, code in enumerate(_LOAN_BORROW_CODES):
        cache[(2, code, _LOAN_DAYS[i])] = [{"name": "open_sig", "value": 1}]
    return klines, cache


def _loan_fills(result, strategy_id):
    return [t for t in result["trades"]
            if t.strategy_id == strategy_id and t.trade_type == TradeType.BUY]


def _loan_trade_key(t):
    return (t.strategy_id, t.stock_code, t.trade_type, t.price, t.quantity)


def test_loan_model_default_off_keeps_results_identical():
    """plan=None 与 enabled=False 逐位一致；快照不出现 loan_model_version。"""
    klines, cache = _loan_klines_and_cache()
    port_a, _, _ = _loan_setup()
    res_a = BacktestEngine().run(port_a, klines=klines, signal_cache=dict(cache))

    port_b, _, _ = _loan_setup()
    res_b = BacktestEngine().run(
        port_b, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"enabled": False, "lender_strategy_id": 1,
                         "borrower_strategy_id": 2, "principal": 10000})

    assert res_a["loan_model"] is None
    assert res_b["loan_model"] is None
    assert [_loan_trade_key(t) for t in res_a["trades"]] == \
           [_loan_trade_key(t) for t in res_b["trades"]]
    assert res_a["snapshots"] == res_b["snapshots"]
    assert all("loan_model_version" not in s for s in res_a["snapshots"])


def test_loan_model_l2_extends_borrower_quota():
    """L2：出借方让出 1 万额度，借款方可部署超过自身 Entitlement，且现金不为负。"""
    klines, cache = _loan_klines_and_cache()
    port, lender, borrower = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000, "due_days": 30})

    state = result["loan_model"]
    assert state["status"] == "applied"
    assert state["budgets"] == {"1": "6000.00", "2": "26000.00"}
    assert state["entitlements"] == {"1": "16000.00", "2": "16000.00"}
    assert state["violations"] == []

    main_filled = sum(t.amount for t in _loan_fills(result, 1))
    borrow_filled = sum(t.amount for t in _loan_fills(result, 2))
    # 出借方受让出后额度 6000 约束（1 笔 5000）；借款方 26000 > 自身 16000
    assert main_filled == Decimal("5000")
    assert Decimal("16000") < borrow_filled <= Decimal("26000")
    assert lender.capital_budget == Decimal("6000")
    assert borrower.capital_budget == Decimal("26000")
    assert port.account.cash >= 0
    # 未借出时借款方无额度上限（8 笔全成），借出后受 26000 约束 → 成交更少
    port2, _, _ = _loan_setup()
    res2 = BacktestEngine().run(port2, klines=klines, signal_cache=dict(cache))
    assert sum(t.amount for t in _loan_fills(res2, 2)) > borrow_filled
    assert borrow_filled < Decimal("40000")


def test_loan_model_snapshot_carries_version_and_quota():
    """快照写 loan_model_version / capital_pool_version / entitlement_json。"""
    klines, cache = _loan_klines_and_cache()
    port, _, _ = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000})

    snaps = result["snapshots"]
    assert snaps and all(s["loan_model_version"] == "loan-model-b3" for s in snaps)
    assert all(s["capital_pool_version"] == "capital-pool-a1" for s in snaps)
    payload = json.loads(snaps[-1]["entitlement_json"])
    assert payload["loan_model_version"] == "loan-model-b3"
    assert payload["budgets"] == {"1": "6000.00", "2": "26000.00"}
    assert payload["loan_book"]["lots"][0]["principal"] == "10000"


def test_loan_model_rejects_strategy_outside_portfolio():
    """跨组合/不存在的策略 → rejected，且不改变任何交易结果。"""
    klines, cache = _loan_klines_and_cache()
    port, lender, borrower = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 99,
                         "principal": 10000})

    assert result["loan_model"]["status"] == "rejected"
    assert result["loan_model"]["reason"] == "strategy_not_in_portfolio"
    assert lender.capital_budget is None and borrower.capital_budget is None
    assert all("loan_model_version" not in s for s in result["snapshots"])
    assert any(d["gate"] == "capital_loan_rejected" for d in result["decisions"])


def test_loan_model_rejects_self_lending():
    klines, cache = _loan_klines_and_cache()
    port, lender, _ = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 1,
                         "principal": 10000})
    assert result["loan_model"]["reason"] == "self_lending"
    assert lender.capital_budget is None


def test_loan_model_clamps_principal_to_lendable():
    """本金超出出借方可用额度 → 夹取并记 capital_loan_clamped。"""
    klines, cache = _loan_klines_and_cache()
    port, lender, _ = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 100000})

    state = result["loan_model"]
    assert state["status"] == "applied"
    assert state["clamped"] is True
    assert state["principal"] == "16000.00"
    assert state["budgets"] == {"1": "0.00", "2": "32000.00"}
    assert lender.capital_budget == Decimal("0")
    assert any(d["gate"] == "capital_loan_clamped" for d in result["decisions"])


# ---------------------------------------------------------------------------
# 资金池 D3 门控释放/召回接入（gate_release_plan 默认关闭）
# ---------------------------------------------------------------------------

class _StubGateTracker:
    """最小门控桩：只在指定日期返回关闭（-1），其余多头（1）。"""

    def __init__(self, closed_days=()):
        self.closed = {d for d in closed_days}

    def state_for(self, day):
        return -1 if day in self.closed else 1

    def strength_for(self, day):
        return -50.0 if day in self.closed else 50.0

    def blocks(self, day):
        return day in self.closed


def _release_plan(**overrides):
    plan = {"enabled": True, "portfolio_gate_enabled": True,
            "release_confirm_days": 1, "release_delay_days": 1,
            "reopen_confirm_days": 1, "recall_notice_days": 1}
    plan.update(overrides)
    return plan


def test_gate_release_default_off_keeps_results_identical():
    """gate_release_plan=None 与 enabled=False 一致，结果无 gate_release 键。"""
    klines, cache = _loan_klines_and_cache()
    closed = {_LOAN_DAYS[1].date(), _LOAN_DAYS[2].date()}
    port_a, _, _ = _loan_setup()
    res_a = BacktestEngine().run(
        port_a, klines=klines, signal_cache=dict(cache),
        gate_tracker=_StubGateTracker(closed),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000})

    port_b, _, _ = _loan_setup()
    res_b = BacktestEngine().run(
        port_b, klines=klines, signal_cache=dict(cache),
        gate_tracker=_StubGateTracker(closed),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000},
        gate_release_plan={"enabled": False})

    assert res_a["gate_release"] is None and res_b["gate_release"] is None
    assert all("gate_release" not in s for s in res_a["snapshots"])
    assert res_a["snapshots"] == res_b["snapshots"]
    assert res_a["loan_model"] == res_b["loan_model"]


def test_gate_release_closed_then_reopen_recalls():
    """关闭 → T+2 释放闲置额度 → 恢复确认立即召回，上限回到 B3 起点。"""
    klines, cache = _loan_klines_and_cache()
    closed = {_LOAN_DAYS[1].date(), _LOAN_DAYS[2].date()}
    port, lender, borrower = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        gate_tracker=_StubGateTracker(closed),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000, "due_days": 30},
        gate_release_plan=_release_plan())

    release = result["gate_release"]
    assert release["version"] == "gate-release-d3"
    assert "_ledger" not in result["loan_model"]     # 账本对象不进入结果

    events = {e["day"]: e for e in release["events"]}
    d0, d1, d2, d3 = (x.date().isoformat() for x in _LOAN_DAYS[:4])
    assert events[d0]["gate"] == "OPEN"              # 无前视：后续关闭不影响首日
    assert events[d1]["status"] == "PENDING_RELEASE"
    assert "gate_closed_confirmed" in events[d1]["reasons"]
    assert events[d2]["status"] == "RELEASED"
    assert events[d2]["release_amount"] == "1000.00"  # 16000 − 持仓 5000 − 已借 10000
    assert events[d2]["budgets"] == {"1": "5000.00", "2": "27000.00"}
    assert d3 in events and events[d3]["recalled"]

    # 恢复后上限回到 B3 起点（已持仓不强制卖出）
    assert release["final_budgets"] == {"1": "6000.00", "2": "26000.00"}
    assert lender.capital_budget == Decimal("6000")
    assert borrower.capital_budget == Decimal("26000")
    # 借据全部进入召回，恢复预留归原策略
    lots = release["loan_book"]["lots"]
    assert len(lots) == 2
    assert all(x["status"] == "recall_pending" for x in lots)
    state = release["states"]["strategy:1"]
    assert Decimal(state["reopen_reserve"]) > 0
    assert port.account.cash >= 0
    assert any(d["gate"] == "capital_gate_release"
               for d in result["decisions"])


def test_gate_release_snapshot_carries_daily_summary():
    klines, cache = _loan_klines_and_cache()
    closed = {_LOAN_DAYS[1].date(), _LOAN_DAYS[2].date()}
    port, _, _ = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        gate_tracker=_StubGateTracker(closed),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000},
        gate_release_plan=_release_plan())

    snaps = result["snapshots"]
    assert snaps[0]["gate_release"]["status"] == "IDLE"
    statuses = [s["gate_release"]["status"] for s in snaps]
    assert "PENDING_RELEASE" in statuses and "RELEASED" in statuses
    assert all("pending_release" in s["gate_release"] for s in snaps)


def test_gate_release_unknown_gate_never_releases():
    """取不到门控 → UNKNOWN：交易侧不报错，但资金上不释放。"""
    klines, cache = _loan_klines_and_cache()
    port, lender, _ = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000},
        gate_release_plan=_release_plan())

    release = result["gate_release"]
    assert all(e["gate"] == "UNKNOWN" for e in release["events"])
    assert all(e["release_amount"] is None for e in release["events"])
    assert all(e["status"] == "IDLE" for e in release["events"])
    assert release["final_budgets"] == {"1": "6000.00", "2": "26000.00"}


def test_gate_release_due_loan_is_recalled():
    """借期约束：到期借据发起召回并收回释放上限。"""
    klines, cache = _loan_klines_and_cache()
    port, _, _ = _loan_setup()
    result = BacktestEngine().run(
        port, klines=klines, signal_cache=dict(cache),
        gate_tracker=_StubGateTracker(),
        loan_model_plan={"lender_strategy_id": 1, "borrower_strategy_id": 2,
                         "principal": 10000, "due_days": 1},
        gate_release_plan=_release_plan())

    release = result["gate_release"]
    due_events = [e for e in release["events"] if e.get("due_recalled")]
    assert due_events and _LOAN_DAYS[1].date().isoformat() == due_events[0]["day"]
    assert release["final_budgets"] == {"1": "6000.00", "2": "26000.00"}
    assert any(d["gate"] == "capital_loan_due_recall"
               for d in result["decisions"])
    assert all(x["status"] == "recall_pending"
               for x in release["loan_book"]["lots"])


# ===========================================================================
# #4 自适应滑点分母口径（2026-12-05）：默认当根 bar 全天量；显式前 5 日均量
# ===========================================================================
def _slippage_portfolio():
    port, ctx = _portfolio_with_strategy()
    port.adaptive_slippage_enabled = True
    port.slippage_impact_coef = Decimal("0.10")
    return port, ctx


def _slippage_klines():
    # 7/29 量 1000（前 5 日均量基准）；7/30 量 100000（成交当日全天量）。
    return _klines("000001.SZ", [
        (datetime(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 1000),
        (datetime(2026, 7, 30), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10"), 100000),
    ])


def _slippage_cache():
    return {(1, "000001.SZ", datetime(2026, 7, 29)): [
        {"name": "open_sig", "value": 1}]}


def test_slippage_caliber_default_uses_current_bar_volume():
    """默认（不传口径）：参与率 = 订单股数 / 成交当根 bar 量，旧行为逐字不变。"""
    port, _ = _slippage_portfolio()
    result = BacktestEngine().run(
        port, klines=_slippage_klines(), signal_cache=_slippage_cache())
    trade = result["trades"][0]
    expected = Decimal("10") * (
        Decimal("1") + Decimal("0.10") * Decimal(trade.quantity) / Decimal(100000))
    assert abs(float(trade.price) - float(expected)) < 1e-9


def test_slippage_caliber_prev5d_uses_history_without_current_day():
    """显式 prev5d_avg：分母换成成交日前 5 日均量（严格不含当日），冲击显著变大。"""
    port, _ = _slippage_portfolio()
    result = BacktestEngine().run(
        port, klines=_slippage_klines(), signal_cache=_slippage_cache(),
        run_options={"slippage_caliber": "prev5d_avg"})
    trade = result["trades"][0]
    expected = Decimal("10") * (
        Decimal("1") + Decimal("0.10") * Decimal(trade.quantity) / Decimal(1000))
    assert abs(float(trade.price) - float(expected)) < 1e-9


def test_slippage_caliber_prev5d_also_works_in_multi_engine():
    """多组合共享现金引擎同样读取 run 级滑点口径（第二处 dispatcher）。"""
    port, _ = _slippage_portfolio()
    result = BacktestEngine().run_multi(
        [port], klines=_slippage_klines(), signal_cache=_slippage_cache(),
        run_options={"slippage_caliber": "prev5d_avg"})
    trade = result[1]["trades"][0]
    expected = Decimal("10") * (
        Decimal("1") + Decimal("0.10") * Decimal(trade.quantity) / Decimal(1000))
    assert abs(float(trade.price) - float(expected)) < 1e-9


def test_execution_audit_limit_fill_rate_and_slippage():
    """限价成交模型未成交率与滑点 bps 统计（只读评估口径，不改交易）。"""
    from core.engine.event import TradeEvent

    def _trade(tt, price, ref):
        return TradeEvent(
            strategy_id=1, portfolio_id=1, stock_code="600000.SH",
            trade_type=tt, price=Decimal(price), quantity=100,
            amount=Decimal(price) * 100, commission=Decimal("5"),
            stamp_duty=Decimal("0"), trade_time=datetime(2026, 8, 5, 9, 31),
            ref_price=Decimal(ref),
        )

    trades = [_trade(TradeType.BUY, "10.10", "10.00"),
              _trade(TradeType.SELL, "9.90", "10.00")]
    decisions = [{
        "gate": "limit_not_filled", "action": "defer", "stock_code": "600000.SH",
        "bar_time": datetime(2026, 8, 5, 9, 30), "param_name": None,
    }]
    audit = build_execution_audit(
        decisions, trades, {"limit_fill_enabled": True}, {})
    assert audit["limit_fill_enabled"] is True
    assert audit["limit_not_filled"] == 1
    assert audit["limit_fill_attempts"] == 3
    assert abs(audit["limit_fill_unfilled_rate"] - 1 / 3) < 1e-6
    assert audit["slippage_samples"] == 2
    assert abs(audit["slippage_avg_bps"] - 100.0) < 1e-6
    assert abs(audit["slippage_median_bps"] - 100.0) < 1e-6
    assert abs(audit["slippage_p95_bps"] - 100.0) < 1e-6
    assert abs(audit["slippage_buy_avg_bps"] - 100.0) < 1e-6
    assert abs(audit["slippage_sell_avg_bps"] - 100.0) < 1e-6
    assert audit["limit_fill_caliber_note"]
    # 滑点均值口径：逐笔等权（每笔成交权重相同），并在口径说明中标注
    assert audit["slippage_weighting"] == "equal_weight"
    assert "逐笔等权" in audit["slippage_caliber_note"]
    # 未启用且无未成交事件 → 未成交率 None
    audit2 = build_execution_audit([], trades, {}, {})
    assert audit2["limit_fill_enabled"] is False
    assert audit2["limit_fill_unfilled_rate"] is None


def test_execution_audit_slippage_is_equal_weighted_not_amount_weighted():
    """两笔金额相差约 10 倍：平均滑点取逐笔等权 55bps，不是成交额加权 ~18.26bps。"""
    from core.engine.event import TradeEvent

    def _trade(tt, price, ref, qty):
        return TradeEvent(
            strategy_id=1, portfolio_id=1, stock_code="600000.SH",
            trade_type=tt, price=Decimal(price), quantity=qty,
            amount=Decimal(price) * qty, commission=Decimal("5"),
            stamp_duty=Decimal("0"), trade_time=datetime(2026, 8, 5, 9, 31),
            ref_price=Decimal(ref),
        )

    trades = [_trade(TradeType.BUY, "10.10", "10.00", 100),    # 100bps，金额 1010
              _trade(TradeType.SELL, "9.99", "10.00", 1000)]   # 10bps，金额 9990
    audit = build_execution_audit([], trades, {}, {})
    assert abs(audit["slippage_avg_bps"] - 55.0) < 1e-6
