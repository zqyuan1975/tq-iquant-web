"""回测退出模式（exit_mode）回归测试。

四种有效模式：live（默认全风控）/ signal（关风控固定持有N日）/
trailing（仅移动止损）/ hybrid（全风控 + 最长持有时间止损）。
设计约束：
- StrategyRiskManager 默认 exit_mode='live' → 实盘不传参时逐字不变；
- mode 只屏蔽风控分支，不改信号/仓位层；
- time_stop 用交易日计数（trading_days_between），仅 hybrid/signal 生效。
"""
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from core.engine.risk_manager import (
    EXIT_MODES,
    TIME_STOP_EXIT_MODES,
    StrategyRiskManager,
    is_time_stop_mode,
)
from core.engine.position import Position
from tq_iquant_shared.constants import SignalType


def _rm(mode="live", time_stop_bars=None, sl="0.05", tp="0.45", trail="0.03"):
    return StrategyRiskManager(
        stop_loss_ratio=Decimal(sl), take_profit_ratio=Decimal(tp),
        trailing_stop_ratio=Decimal(trail),
        exit_mode=mode, time_stop_bars=time_stop_bars,
    )


def _pos(cost="10", qty=1000, buy_day=date(2026, 1, 5)):
    p = Position("000001.SZ")
    p.buy(qty, Decimal(cost), datetime(buy_day.year, buy_day.month, buy_day.day))
    return p


# ---------------------------------------------------------------------------
# 1. 模式常量与校验
# ---------------------------------------------------------------------------
def test_exit_modes_contains_exactly_four_valid_modes():
    assert set(EXIT_MODES) == {"live", "signal", "trailing", "hybrid"}
    assert "hard" not in EXIT_MODES  # M3 hard 已证伪，不得实现


def test_time_stop_mode_predicate_equals_legacy_literals():
    """``is_time_stop_mode`` 与旧字面量 ("signal","hybrid") 逐值等价（收口不改行为）。"""
    assert TIME_STOP_EXIT_MODES == ("signal", "hybrid")
    for mode in tuple(EXIT_MODES) + ("", None, "bogus", "hybrid ", "Signal", "SIGNAL"):
        assert is_time_stop_mode(mode) == (mode in ("signal", "hybrid")), mode


def test_allows_time_stop_matrix_matches_legacy_predicate():
    """每个模式的 allows_time_stop 与「旧字面量 + 天数非空」逐格等价。"""
    for mode in tuple(EXIT_MODES) + ("bogus",):
        for bars in (None, 0, -3, 1, 20):
            rm = _rm(mode=mode, time_stop_bars=bars)
            assert rm.allows_time_stop() == (
                rm.exit_mode in ("signal", "hybrid")
                and rm.time_stop_bars is not None), (mode, bars)


def test_exit_mode_sets_declared_only_in_risk_manager():
    """退出模式集合不得在别处再写一份字面量（第二份就是漂移来源）。"""
    core = Path(__file__).resolve().parents[2]
    offenders = []
    for sub in ("engine", "services", "api"):
        for path in sorted((core / sub).rglob("*.py")):
            if path.name == "risk_manager.py":
                continue
            text = path.read_text(encoding="utf-8")
            if '("signal", "hybrid")' in text or (
                    '"live", "signal", "trailing", "hybrid"' in text):
                offenders.append(str(path.relative_to(core)))
    assert offenders == []


def test_default_is_live_and_no_time_stop():
    rm = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.45"),
        trailing_stop_ratio=Decimal("0.03"),
    )
    assert rm.exit_mode == "live"
    assert rm.time_stop_bars is None


def test_invalid_mode_falls_back_to_live():
    rm = _rm(mode="bogus")
    assert rm.exit_mode == "live"


def test_time_stop_bars_non_positive_treated_as_disabled():
    rm = _rm(mode="hybrid", time_stop_bars=0)
    assert rm.time_stop_bars is None
    rm2 = _rm(mode="hybrid", time_stop_bars=-3)
    assert rm2.time_stop_bars is None


# ---------------------------------------------------------------------------
# 2. 分支屏蔽语义（位标志）
# ---------------------------------------------------------------------------
def test_live_enables_all_three_risk_checks():
    rm = _rm("live")
    assert rm.allows_stop_loss() and rm.allows_take_profit() and rm.allows_trailing_stop()
    assert not rm.allows_time_stop()


def test_signal_disables_all_three_risk_checks_but_enables_time_stop():
    rm = _rm("signal", time_stop_bars=5)
    assert not rm.allows_stop_loss()
    assert not rm.allows_take_profit()
    assert not rm.allows_trailing_stop()
    assert rm.allows_time_stop()


def test_trailing_enables_only_trailing_stop():
    rm = _rm("trailing")
    assert not rm.allows_stop_loss()
    assert not rm.allows_take_profit()
    assert rm.allows_trailing_stop()
    assert not rm.allows_time_stop()


def test_hybrid_enables_all_three_and_time_stop():
    rm = _rm("hybrid", time_stop_bars=10)
    assert rm.allows_stop_loss() and rm.allows_take_profit() and rm.allows_trailing_stop()
    assert rm.allows_time_stop()


# ---------------------------------------------------------------------------
# 3. 时间止损判定（交易日口径）
# ---------------------------------------------------------------------------
def test_time_stop_uses_trading_days_not_calendar_days():
    """买入 2026-01-05（周一），time_stop_bars=3 →
    01-06(1) 01-07(2) 01-08(3) 触发；01-06 不触发。周末不计。"""
    rm = _rm("hybrid", time_stop_bars=3)
    pos = _pos(buy_day=date(2026, 1, 5))
    assert not rm.check_time_stop(pos, date(2026, 1, 6))   # 1 个交易日
    assert not rm.check_time_stop(pos, date(2026, 1, 7))   # 2 个交易日
    assert rm.check_time_stop(pos, date(2026, 1, 8))       # 3 个交易日


def test_time_stop_ignores_weekend():
    rm = _rm("signal", time_stop_bars=2)
    pos = _pos(buy_day=date(2026, 1, 2))  # 周五
    # 01-05 周一=1, 01-06 周二=2；周末 01-03/01-04 不计
    assert not rm.check_time_stop(pos, date(2026, 1, 5))
    assert rm.check_time_stop(pos, date(2026, 1, 6))


def test_time_stop_disabled_for_live_and_trailing():
    for mode in ("live", "trailing"):
        rm = _rm(mode, time_stop_bars=3)
        pos = _pos(buy_day=date(2026, 1, 5))
        assert not rm.check_time_stop(pos, date(2026, 1, 20))


def test_time_stop_no_buy_time_never_triggers():
    rm = _rm("hybrid", time_stop_bars=1)
    pos = Position("000001.SZ")
    pos.buy(1000, Decimal("10"))  # 无 trade_time → buy_time=None
    assert not rm.check_time_stop(pos, date(2026, 12, 31))


def test_time_stop_signal_type_value():
    """时间止损信号用 CLOSE 类型 + signal_name='time_stop'，不新增枚举（跨 py3.6/3.13）"""
    assert SignalType.CLOSE.value == "CLOSE"


# ---------------------------------------------------------------------------
# 3b. 实盘侧：账户快照镜像（mirror_bridge）不得让时间止损失效（2026-12-24）
# ---------------------------------------------------------------------------
def test_time_stop_uses_first_buy_date_across_live_mirror_snapshots():
    """跨多日快照后仍按首次建仓日计时：time_stop_bars=3 能正常触发。

    回归：实盘每轮账户快照都调 mirror_bridge 重建 _lots 并把 buy_time 改成
    「昨日/今日」，按 buy_time 计时时持有天数恒为 0~1 天（bars>=2 永不触发）。
    """
    rm = _rm("hybrid", time_stop_bars=3)
    pos = Position("000001.SZ")
    pos.buy(1000, Decimal("10"), datetime(2026, 1, 5, 10, 0))
    assert pos.first_buy_date == date(2026, 1, 5)
    for day in (6, 7):
        pos.mirror_bridge(1000, 1000, Decimal("10.1"), date(2026, 1, day))
        # 镜像只改 T+1 口径（buy_time/_lots），首次建仓日保持首笔成交日
        assert pos.first_buy_date == date(2026, 1, 5)
        assert pos.buy_time.date() == date(2026, 1, day - 1)
        assert pos.available_shares_on(date(2026, 1, day)) == 1000
    assert not rm.check_time_stop(pos, date(2026, 1, 7))   # 2 个交易日
    pos.mirror_bridge(1000, 1000, Decimal("10.1"), date(2026, 1, 8))
    assert rm.check_time_stop(pos, date(2026, 1, 8))       # 3 个交易日 → 触发


def test_time_stop_ignores_mirror_faked_buy_time_for_external_position():
    """外部/柜台导入仓（未经平台 buy，首次建仓日未知）不因镜像假日期触发。"""
    rm = _rm("signal", time_stop_bars=1)
    pos = Position("000001.SZ")
    pos.mirror_bridge(1000, 1000, Decimal("10"), date(2026, 1, 6))
    assert pos.first_buy_date is None
    assert not rm.check_time_stop(pos, date(2026, 1, 6))
    assert not rm.check_time_stop(pos, date(2026, 1, 20))


def test_live_mode_risk_behavior_unchanged_after_mirror_snapshots():
    """live 模式等价性：新字段不启用时间止损，止损/止盈/移动止损判定逐位不变。"""
    rm = _rm("live", time_stop_bars=3)
    pos = _pos(buy_day=date(2026, 1, 5))
    for day in range(6, 31):
        pos.mirror_bridge(1000, 1000, Decimal("10"), date(2026, 1, day))
    assert rm.allows_stop_loss() and rm.allows_take_profit()
    assert rm.allows_trailing_stop() and not rm.allows_time_stop()
    assert rm.check_time_stop(pos, date(2026, 1, 30)) is False
    # 三段判定仍只看整仓成本/峰值（与镜像前同值）
    assert rm.check_stop_loss(pos, Decimal("9.4")) is True    # 亏 6% ≥ 5%
    assert rm.check_take_profit(pos, Decimal("15")) is True   # 盈 50% ≥ 45%
    pos.update_high(Decimal("12"))
    assert rm.check_trailing_stop(pos, Decimal("11.5")) is True  # 回撤 4.2% ≥ 3%


# ---------------------------------------------------------------------------
# 4. 引擎级：mode 对实际订单的影响 + 默认 live 逐字一致
# ---------------------------------------------------------------------------
from datetime import datetime as _dt
import polars as _pl

from core.engine.backtest_engine import BacktestEngine
from core.engine.portfolio import Portfolio
from core.engine.strategy_context import StrategyContext
from core.engine.risk_manager import PortfolioRiskManager
from core.engine.event import BarEvent as _BarEvent
from tq_iquant_shared.constants import TradeType as _TradeType


def _klines(stock, rows):
    return {stock: {"1d": _pl.DataFrame({
        "datetime": [r[0] for r in rows],
        "Open": [r[1] for r in rows], "High": [r[2] for r in rows],
        "Low": [r[3] for r in rows], "Close": [r[4] for r in rows],
        "Volume": [r[5] for r in rows],
    })}}


def _engine_port(mode="live", time_stop_bars=None, trail="0.03"):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.5"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1d",
                          capital_ratio=Decimal("0.6"), max_positions=5)
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN, "trigger_value": 1},
    ]
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.45"),
        trailing_stop_ratio=Decimal(trail),
        exit_mode=mode, time_stop_bars=time_stop_bars,
    )
    port.strategies.append(ctx)
    return port, ctx


def _loss_klines(stock):
    """bar1 买；bar2 close 跌破 3% 移动止损；bar3 开盘成交 SELL。"""
    return _klines(stock, [
        (_dt(2026, 7, 29), Decimal("10"), Decimal("10.3"), Decimal("9.9"), Decimal("10.2"), 1000),
        (_dt(2026, 7, 30), Decimal("10.2"), Decimal("10.5"), Decimal("8.9"), Decimal("9.0"), 1000),
        (_dt(2026, 7, 31), Decimal("9.0"), Decimal("9.2"), Decimal("8.8"), Decimal("9.1"), 1000),
        (_dt(2026, 8, 3), Decimal("9.1"), Decimal("9.3"), Decimal("9.0"), Decimal("9.2"), 1000),
        (_dt(2026, 8, 4), Decimal("9.2"), Decimal("9.4"), Decimal("9.1"), Decimal("9.3"), 1000),
    ])


def _cache_open_then_flat(stock):
    return {
        (1, stock, _dt(2026, 7, 29)): [{"name": "open_sig", "value": 1}],
        (1, stock, _dt(2026, 7, 30)): [{"name": "open_sig", "value": -1}],
        (1, stock, _dt(2026, 7, 31)): [{"name": "open_sig", "value": -1}],
        (1, stock, _dt(2026, 8, 3)): [{"name": "open_sig", "value": -1}],
        (1, stock, _dt(2026, 8, 4)): [{"name": "open_sig", "value": -1}],
    }


def test_live_mode_triggers_trailing_stop_as_before():
    """默认 live：bar2 close=9.0 相对峰值 10.2 回撤 11.8% > 3% → trailing_stop。"""
    stock = "000001.SZ"
    port, ctx = _engine_port("live")
    result = BacktestEngine().run(port, klines=_loss_klines(stock),
                                  signal_cache=_cache_open_then_flat(stock))
    sells = [t for t in result["trades"] if t.trade_type == _TradeType.SELL]
    assert any(t.signal_name == "trailing_stop" for t in sells)


def test_signal_mode_disables_trailing_stop():
    """signal 模式：同样行情不触发 trailing_stop，仓位继续持有。"""
    stock = "000001.SZ"
    port, ctx = _engine_port("signal", time_stop_bars=99)
    result = BacktestEngine().run(port, klines=_loss_klines(stock),
                                  signal_cache=_cache_open_then_flat(stock))
    sells = [t for t in result["trades"] if t.trade_type == _TradeType.SELL]
    assert not any(t.signal_name == "trailing_stop" for t in sells)
    assert ctx.positions[stock].quantity > 0  # 仍持仓


def test_trailing_mode_keeps_trailing_but_disables_stop_loss():
    """trailing 模式：移动止损仍触发；5% 硬止损（本例 50%）不触发——逐字由 allows 位控制。"""
    rm = _rm("trailing")
    assert rm.allows_trailing_stop() and not rm.allows_stop_loss()


def test_hybrid_mode_time_stop_generates_close_signal():
    """hybrid + time_stop_bars=2：买入后满 2 交易日，用 CLOSE/time_stop 全平。"""
    stock = "000001.SZ"
    port, ctx = _engine_port("hybrid", time_stop_bars=2, trail="0.9")
    # 峰值更新用 close；trail=0.9 极高，不会因回撤触发；time_stop=2 触发
    result = BacktestEngine().run(port, klines=_loss_klines(stock),
                                  signal_cache=_cache_open_then_flat(stock))
    sells = [t for t in result["trades"] if t.trade_type == _TradeType.SELL]
    assert any(t.signal_name == "time_stop" and t.signal_type == SignalType.CLOSE
               for t in sells), [t.signal_name for t in sells]


def test_default_live_byte_identical_to_explicit_live():
    """不传 exit_mode 与显式 exit_mode='live' 的成交明细完全一致。"""
    stock = "000001.SZ"
    klines = _loss_klines(stock)
    cache = _cache_open_then_flat(stock)
    port_default, _ = _engine_port()  # 默认（构造器未传 mode）
    ctx_default = port_default.strategies[0]
    ctx_default.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.5"), take_profit_ratio=Decimal("0.45"),
        trailing_stop_ratio=Decimal("0.03"))
    r1 = BacktestEngine().run(port_default, klines=klines, signal_cache=cache)
    port_live, _ = _engine_port("live")
    r2 = BacktestEngine().run(port_live, klines=klines, signal_cache=cache)
    sig = lambda r: [(t.trade_type, t.signal_name, str(t.price), str(t.quantity))
                     for t in r["trades"]]
    assert sig(r1) == sig(r2)


# ---------------------------------------------------------------------------
# 5. 实盘链路（账户快照镜像 + Portfolio.on_bar）：hybrid 时间止损全平单
# ---------------------------------------------------------------------------
def _live_bar(code, price, bar_time):
    return _BarEvent(
        stocks={code: {"open": Decimal(price), "high": Decimal(price),
                       "low": Decimal(price), "close": Decimal(price),
                       "volume": 10000}},
        bar_time=bar_time,
    )


def test_live_hybrid_time_stop_full_close_after_mirror_snapshots():
    """实盘每轮快照镜像后，hybrid 仍按首次建仓日到点产出全平卖单。

    镜像把 buy_time 改成「昨日/今日」满足 T+1；时间止损必须以 first_buy_date
    计时，否则 bars>=2 永不触发。订单口径：SELL + CLOSE + signal_name=time_stop，
    数量 = 当前全部持仓（全平）。
    """
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.5"),
                              daily_loss_limit=Decimal("0.9"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    ctx = StrategyContext(strategy_id=1, period="1m",
                          capital_ratio=Decimal("0.5"), max_positions=5)
    ctx.strategy_risk = _rm("hybrid", time_stop_bars=3,
                            sl="0.9", tp="0.9", trail="0")
    port.strategies.append(ctx)
    stock = "000001.SZ"
    pos = _pos(cost="10", qty=1000, buy_day=date(2026, 1, 5))
    ctx.positions[stock] = pos

    for day in (6, 7):  # 1、2 个交易日：不触发
        pos.mirror_bridge(1000, 1000, Decimal("10"), date(2026, 1, day))
        orders = port.on_bar(
            _live_bar(stock, "10", datetime(2026, 1, day, 10, 0)),
            signal_cache={}, period="1m")
        assert not [o for o in orders if o.signal_name == "time_stop"]

    pos.mirror_bridge(1000, 1000, Decimal("10"), date(2026, 1, 8))
    orders = port.on_bar(
        _live_bar(stock, "10", datetime(2026, 1, 8, 10, 0)),
        signal_cache={}, period="1m")
    sells = [o for o in orders if o.signal_name == "time_stop"]
    assert len(sells) == 1
    assert sells[0].trade_type == _TradeType.SELL
    assert sells[0].signal_type == SignalType.CLOSE
    assert int(sells[0].quantity) == 1000  # 全平
    assert pos.quantity == 1000            # 发单不动账本（成交回填才减仓）

