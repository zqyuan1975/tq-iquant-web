"""B（2026-12-25）T+1 待平仓状态机单元用例。

覆盖核心漏洞：风控触发的卖单被 T+1 可卖量闸整单拒掉后，引擎不再记忆「风控已
触发」，下一根 bar 重新评估；价格回升后这笔止损永远不执行。

用例：
  1. 开关关闭（默认）：不落状态、注入恒为空 → 行为与改动前一致；
  2. 当日买入触发止损 → 当日 T+1 挡下 → 落待平仓状态（触发时间/价/原因/数量）；
  3. 次一交易日无条件注入卖出（**价格回升到止损线之上也照卖**），不重新评估；
  4. 当日（同日）不注入（次一可卖时点语义）；
  5. 成交后按数量递减/清除状态；持仓归零随 note_trade 清除；
  6. 与在途卖单去重；跨重启快照恢复。
"""
from datetime import datetime
from decimal import Decimal

from core.engine.backtest_engine import BacktestEngine
from core.engine.decision import DecisionRecorder
from core.engine.event import OrderEvent, TradeEvent
from core.engine.execution_engine import (
    ExecutionEngine,
    SimulatedDispatcher,
    SimulatedT1Checker,
)
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from tq_iquant_shared.constants import SignalType, TradeType

_STOCK = "600000.SH"
_TODAY = datetime(2026, 8, 5, 10, 30)
_TOMORROW = datetime(2026, 8, 6, 9, 31)


def _portfolio(enabled: bool):
    pm = PortfolioRiskManager(max_drawdown=Decimal("0.2"),
                              daily_loss_limit=Decimal("0.05"))
    port = Portfolio(portfolio_id=1, initial_capital=Decimal("100000"),
                     risk_manager=pm)
    port.pending_risk_close_enabled = enabled
    ctx = StrategyContext(
        strategy_id=1, period="1d",
        capital_ratio=Decimal("0.6"), max_positions=5,
        single_open_ratio=Decimal("0.1"),
    )
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    pos = Position(_STOCK)
    # 当日买入：T+1 可用 = 0（SimulatedT1Checker 按日分桶）
    pos.apply_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=_STOCK,
        trade_type=TradeType.BUY, price=Decimal("10"), quantity=1000,
        amount=Decimal("10000"), commission=Decimal("0"), stamp_duty=Decimal("0"),
        trade_time=_TODAY,
    ))
    ctx.positions[_STOCK] = pos
    port.strategies.append(ctx)
    return port, ctx


def _risk_sell_order(bar_time=_TODAY):
    return OrderEvent(
        strategy_id=1, portfolio_id=1, stock_code=_STOCK,
        trade_type=TradeType.SELL, signal_type=SignalType.STOP_LOSS,
        quantity=1000, price=Decimal("9.4"), bar_time=bar_time,
        signal_name="stop_loss",
    )


def _engine():
    return ExecutionEngine(SimulatedDispatcher(), SimulatedT1Checker(),
                           recorder=DecisionRecorder())


def _price_index(t, close):
    return {(t, "1d"): {_STOCK: {"open": Decimal(str(close)),
                                 "high": Decimal(str(close)),
                                 "low": Decimal(str(close)),
                                 "close": Decimal(str(close)),
                                 "volume": 100000}}}


def _block_on_t1(port, ctx):
    """模拟回测成交步：当日买入 → 止损卖单被 T+1 整单挡下 → 落待平仓状态。"""
    engine = _engine()
    order = _risk_sell_order()
    pos = ctx.positions[_STOCK]
    assert engine.t1_sell_shortfall(order, pos) == 1000   # 当日完全不可卖
    BacktestEngine()._note_pending_risk_close_block(
        port, engine, order, pos, _TODAY, DecisionRecorder())
    return order


def test_disabled_keeps_old_behavior():
    """开关关闭：不落状态、不注入 → 与改动前逐字一致。"""
    port, ctx = _portfolio(enabled=False)
    _block_on_t1(port, ctx)
    assert port.pending_risk_close_items() == []
    assert port.pending_risk_closes_due(_TOMORROW.date()) == []
    due = BacktestEngine()._inject_pending_risk_closes(
        port, [], _TOMORROW, "1d", _price_index(_TOMORROW, "10.5"),
        DecisionRecorder())
    assert due == []


def test_mark_state_on_t1_block():
    """当日买入触发止损被 T+1 挡下 → 落待平仓状态（含时间/价/原因/数量）。"""
    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    items = port.pending_risk_close_items()
    assert len(items) == 1
    item = items[0]
    assert item["stock_code"] == _STOCK
    assert item["target_qty"] == 1000
    assert item["trigger_time"] == _TODAY
    assert item["trigger_price"] == Decimal("9.4")
    assert item["reason"] == "stop_loss"
    assert item["signal_type"] == SignalType.STOP_LOSS


def test_inject_next_day_even_if_price_recovered():
    """次一交易日无条件卖出——价格回升到止损线之上也照卖（不重新评估阈值）。"""
    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    # 当日不注入（次一可卖时点语义）
    assert BacktestEngine()._inject_pending_risk_closes(
        port, [], _TODAY, "1d", _price_index(_TODAY, "10.0"),
        DecisionRecorder()) == []
    # 次日价格已回到 10.50（远高于 9.50 止损线）→ 仍然卖出
    recorder = DecisionRecorder()
    orders = BacktestEngine()._inject_pending_risk_closes(
        port, [], _TOMORROW, "1d", _price_index(_TOMORROW, "10.5"), recorder)
    assert len(orders) == 1
    order = orders[0]
    assert order.trade_type == TradeType.SELL
    assert order.quantity == 1000
    assert order.stock_code == _STOCK
    assert getattr(order, "_pending_risk_close", False) is True
    assert order.signal_bar_date is None      # 不再顺延，本 bar 即成交
    events = [e for e in recorder.drain() if e.gate == "pending_risk_close"]
    assert events and "无条件卖出" in events[0].message


def test_inject_dedupes_with_inflight_sell():
    """同 (策略, 代码) 已有在途卖单 → 不再重复注入（交给原单）。"""
    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    inflight = [_risk_sell_order(bar_time=_TOMORROW)]
    orders = BacktestEngine()._inject_pending_risk_closes(
        port, inflight, _TOMORROW, "1d", _price_index(_TOMORROW, "10.5"),
        DecisionRecorder())
    assert orders == inflight and len(orders) == 1


def test_fill_reduces_and_clears_state():
    """成交按数量递减；减到 0 清除；持仓归零时 note_trade 兜底清除。"""
    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    # 部分成交 400 → 剩 600
    port.reduce_pending_risk_close(1, _STOCK, 400)
    assert port.pending_risk_close_items()[0]["target_qty"] == 600
    # 剩余 600 → 清除
    assert port.reduce_pending_risk_close(1, _STOCK, 600) is None
    assert port.pending_risk_close_items() == []
    # 再触发后持仓归零的卖出成交 → 状态清除
    _block_on_t1(port, ctx)
    ctx.positions[_STOCK].quantity = 0
    port.note_trade(TradeEvent(
        strategy_id=1, portfolio_id=1, stock_code=_STOCK,
        trade_type=TradeType.SELL, price=Decimal("9.4"), quantity=1000,
        amount=Decimal("9400"), commission=Decimal("0"), stamp_duty=Decimal("0"),
        trade_time=_TOMORROW,
    ))
    assert port.pending_risk_close_items() == []


def test_live_accepted_order_keeps_state_until_filled_or_cancelled():
    """受理不清状态：受理 → 撤单未成交 → 次日仍按待平仓补卖（实盘侧）。

    旧实现「受理即清」在这里就把内存态清掉：若该笔委托随后被撤且风控条件不再
    满足（价格回升），这笔止损永久丢失。回测侧是「成交才清」，实盘必须同口径。
    """
    from core.engine.live_engine import LiveEngine

    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    stub = _LiveStub()
    accepted = LiveEngine._pending_risk_close_orders(
        stub, port, _bar(_TOMORROW, "10.5"), [])
    assert len(accepted) == 1

    # 提交链接受（旧实现在这里 clear + 标记行 done）
    LiveEngine._settle_pending_risk_closes(stub, None, port, accepted)
    assert port.pending_risk_close_items()[0]["target_qty"] == 1000

    # 受理后被撤、未成交，且价格已回到止损线之上 → 次一可卖时点仍补卖
    _next = datetime(2026, 8, 7, 9, 31)
    again = LiveEngine._pending_risk_close_orders(
        stub, port, _bar(_next, "10.8"), [])
    assert len(again) == 1 and again[0].quantity == 1000
    assert any(a == "submit" for _g, a, _m in stub.events)


def test_live_fill_reduces_pending_state():
    """实盘成交按实际数量递减待平仓状态，减到 0 即清（与回测同口径）。"""
    from types import SimpleNamespace

    from core.engine.live.order_machine import OrderStateMachine

    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    machine = OrderStateMachine(
        SimpleNamespace(session_id=1, portfolios=[port], dispatcher=None),
        lambda *a, **k: None)
    order_row = SimpleNamespace(
        id=1, portfolio_strategy_id=1, strategy_id=1, stock_code=_STOCK,
        trade_type="sell", signal_type=SignalType.STOP_LOSS.value,
        bar_time=_TOMORROW, price=Decimal("9.4"),
    )
    machine.apply_filled_trade(order_row, Decimal("9.4"), 400,
                               Decimal("3760"), Decimal("5"))
    assert port.pending_risk_close_items()[0]["target_qty"] == 600
    machine.apply_filled_trade(order_row, Decimal("9.4"), 1000,
                               Decimal("9400"), Decimal("10"))
    assert port.pending_risk_close_items() == []


def _bar(bar_time, close="10.5"):
    from core.engine.event import BarEvent
    return BarEvent(
        stocks={_STOCK: {"open": Decimal(close), "high": Decimal(close),
                         "low": Decimal(close), "close": Decimal(close),
                         "volume": 100000}},
        bar_time=bar_time, period="1d",
    )


class _LiveStub:
    """只提供待平仓相关依赖的最小对象（不启动真实实盘引擎）。"""

    def __init__(self):
        self.events = []

    def _rec_live(self, gate, action, portfolio, order, message=""):
        self.events.append((gate, action, message))

    def _sync_pending_risk_close_rows(self, db, portfolio):
        return 0


def test_live_injection_same_semantics():
    """实盘侧同口径：当日不注入、次日无条件注入，且与在途卖单去重。"""
    from core.engine.live_engine import LiveEngine

    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    stub = _LiveStub()
    inject = lambda bar, existing=None: LiveEngine._pending_risk_close_orders(  # noqa: E731
        stub, port, bar, existing)

    assert inject(_bar(_TODAY)) == []          # 当日触发当日不执行
    orders = inject(_bar(_TOMORROW, "10.5"))   # 价格已回升仍然卖
    assert len(orders) == 1
    assert orders[0].quantity == 1000
    assert getattr(orders[0], "_pending_risk_close", False) is True
    assert stub.events and stub.events[0][0] == "pending_risk_close"
    # 本批已有同票卖单 → 让位，不重复发单
    existing = [_risk_sell_order(bar_time=_TOMORROW)]
    assert inject(_bar(_TOMORROW, "10.5"), existing) == []


def test_live_injection_disabled_returns_empty():
    from core.engine.live_engine import LiveEngine

    port, ctx = _portfolio(enabled=False)
    stub = _LiveStub()
    assert LiveEngine._pending_risk_close_orders(
        stub, port, _bar(_TOMORROW), []) == []
    assert stub.events == []


def test_end_to_end_buy_today_stop_today_sell_next_open():
    """回测端到端：当日买入当日触发止损（T+1 挡下）→ 次日开盘无条件卖出。

    时间线（5m）：
      D1 09:30 开仓信号 → 09:35 开盘 10.00 买入 1000 股（当日不可卖）；
      D1 09:40 收盘 9.40 触发 -5% 止损 → 09:45 开盘报单被 T+1 整单拒；
      D1 09:45 收盘 9.60（价格回升，止损条件不再满足）；
      D2 09:30 开盘 10.50 —— 开关开 → 待平仓无条件卖出；开关关 → 永不卖出（旧漏洞）。
    """
    import polars as pl

    stock = _STOCK
    bars = {
        datetime(2026, 8, 5, 9, 30): ("10.0", "10.0"),
        datetime(2026, 8, 5, 9, 35): ("10.0", "10.0"),
        datetime(2026, 8, 5, 9, 40): ("9.8", "9.4"),
        datetime(2026, 8, 5, 9, 45): ("9.4", "9.6"),
        datetime(2026, 8, 6, 9, 30): ("10.5", "10.5"),
        datetime(2026, 8, 6, 9, 35): ("10.5", "10.5"),
    }
    df = pl.DataFrame({
        "datetime": list(bars.keys()),
        "Open": [Decimal(v[0]) for v in bars.values()],
        "High": [Decimal(v[0]) for v in bars.values()],
        "Low": [Decimal(v[0]) for v in bars.values()],
        "Close": [Decimal(v[1]) for v in bars.values()],
        "Volume": [100000 for _ in bars],
    })

    def _run(enabled):
        port, ctx = _portfolio(enabled=enabled)
        ctx.period = "5m"
        # 满仓预算 → 10 万 × 10% / 10 元 = 1000 股
        ctx.capital_ratio = Decimal("1.0")
        ctx.formula_signals = [{
            "signal_name": "open_sig", "signal_type": SignalType.OPEN,
            "trigger_value": 1}]
        # 当日 09:30 之前无持仓/无成交（_portfolio 里那笔当日买入需剔除）
        ctx.positions.clear()
        cache = {(ctx.strategy_id, stock, datetime(2026, 8, 5, 9, 30)): [
            {"name": "open_sig", "value": 1}]}
        return BacktestEngine().run(
            port, klines={stock: {"5m": df}}, signal_cache=cache)

    on = _run(True)
    sells = [t for t in on["trades"] if t.trade_type == TradeType.SELL]
    assert len(sells) == 1
    assert sells[0].quantity == 1000
    assert sells[0].price == Decimal("10.5")   # 次日开盘价，价格已回升仍照卖

    off = _run(False)
    assert [t for t in off["trades"] if t.trade_type == TradeType.SELL] == []


def test_snapshot_restore_across_restart():
    """跨重启：恢复后仍能按原触发信息在次一可卖时点无条件卖出。"""
    port, ctx = _portfolio(enabled=True)
    _block_on_t1(port, ctx)
    items = port.pending_risk_close_items()
    # 新进程：空组合 + 同一持仓 → 恢复
    port2, ctx2 = _portfolio(enabled=True)
    assert port2.restore_pending_risk_close(items) == 1
    assert port2.pending_risk_close_items()[0]["trigger_time"] == _TODAY
    orders = BacktestEngine()._inject_pending_risk_closes(
        port2, [], _TOMORROW, "1d", _price_index(_TOMORROW, "10.5"),
        DecisionRecorder())
    assert len(orders) == 1 and orders[0].quantity == 1000
    # 关闭时恢复是 no-op（不写状态）
    port3, _ = _portfolio(enabled=False)
    assert port3.restore_pending_risk_close(items) == 0
    assert port3.pending_risk_close_items() == []
