"""在途单不可变字段快照：OPEN 闸注入不再触碰 ORM 惰性加载。

2026-12-31 14:19:08 实证（logs/core.log）：QMT 桥不可用期间 ``_handle_bar_impl``
在途单注入读 ``lo.trade_type`` 时，对象处于 **bound + expired** 态，惰性重载与
另一线程共用同一 Session → ``InvalidRequestError: This session is provisioning a
new connection; concurrent operations are not permitted`` → 整根 bar 信号评估被打断。

既有设计要求在途集合只存「已加载的 detached 对象」（``detach_loaded``），四处在途
单遍历也都在 ``_book_lock`` 内；但 2026-11-10 与本次两次实证说明残留异常态仍会
出现，且兜底 ``except DetachedInstanceError`` 不覆盖 ``InvalidRequestError``。

修法：
1. ``detach_loaded`` 时把在途单生命周期内**不可变**的字段（trade_type /
   strategy_id / stock_code）快照到实例上；OPEN 闸注入读快照，永不触发加载——
   不会因残留态「跳过该单」而在途 BUY 少计 → 超开。
2. 三处遍历的兜底扩大为 ``SQLAlchemyError``（Detached 的父类），残留态只跳过该单。
"""
import pytest
from datetime import datetime

from core.engine.live_engine import LiveEngine
from core.engine.live.order_machine import (
    INFLIGHT_IMMUTABLE_FIELDS,
    detach_loaded,
    inflight_attr,
)
from sqlalchemy.orm.exc import DetachedInstanceError

from core.tests.unit.test_live_engine import (  # noqa: F401 — 复用既有夹具
    _bar,
    _db_factory,
    _make_dispatcher,
    _portfolio_single,
    _Recorder,
)


def _engine_with_one_inflight_buy():
    """跑一根 bar 产生 1 笔真实在途 BUY（submitted），返回 (engine, factory, port, lo)。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    stock = "600000.SH"
    bar_time = datetime(2026, 8, 5, 10, 0)
    disp, _ = _make_dispatcher(_Recorder())
    from core.engine.bar_poller import BarPoller
    poller = BarPoller(disp, [stock], period="1m", count=10)
    engine = LiveEngine(
        session_id=1, portfolios=[port], dispatcher=disp,
        bar_poller=poller, db_session_factory=factory,
    )
    engine.signal_cache = {(1, stock, bar_time): [{"name": "open_sig", "value": 1}]}
    engine._handle_bar(port, _bar(stock, "9.3", bar_time))
    assert len(engine._pending_orders) == 1
    return engine, factory, port, stock, next(iter(engine._pending_orders.values()))


def test_detach_loaded_snapshots_immutable_fields():
    _engine, _factory, _port, stock, lo = _engine_with_one_inflight_buy()
    snap = getattr(lo, "_inflight_snapshot", None)
    assert snap is not None, "detach_loaded 未写入不可变字段快照"
    assert set(snap) >= set(INFLIGHT_IMMUTABLE_FIELDS)
    assert snap["trade_type"] == "buy"
    assert snap["stock_code"] == stock
    assert snap["strategy_id"] == lo.strategy_id
    assert inflight_attr(lo, "trade_type") == "buy"


def _make_detached_expired(factory, lo):
    """用真实的 SQLAlchemy 路径复现残留态：重新绑定 → commit（expire_on_commit）
    → close，得到 detached+expired——读任何映射属性都抛 ``DetachedInstanceError``
    （若 session 仍开着则是 bound+expired，读属性触发惰性重载，即 12-31 的并发冲突点）。
    """
    db = factory()
    try:
        db.add(lo)
        db.commit()
    finally:
        db.close()
    with pytest.raises(DetachedInstanceError):
        _ = lo.trade_type  # 已复现：正常属性读取不可用


def test_inflight_attr_reads_snapshot_without_touching_orm():
    _engine, factory, _port, stock, lo = _engine_with_one_inflight_buy()
    _make_detached_expired(factory, lo)
    # 正常读取已不可用；快照读取仍返回正确值，且不触发任何加载
    assert inflight_attr(lo, "trade_type") == "buy"
    assert inflight_attr(lo, "stock_code") == stock
    assert inflight_attr(lo, "strategy_id") == lo._inflight_snapshot["strategy_id"]


def test_inflight_attr_falls_back_when_no_snapshot():
    class _Plain:  # 测试直塞 / 旧对象：无快照时回退正常读取
        trade_type = "sell"
    assert inflight_attr(_Plain(), "trade_type") == "sell"


def test_open_gate_injection_survives_unreadable_inflight_order():
    """在途单属性不可读时，OPEN 闸仍把它计入在途——不会超开。

    max_positions=1 已被 1 笔在途 BUY 占满；把该单弄成不可读后再来一个 OPEN 信号，
    若在途注入被「跳过」，闸门会误判为空位 → 再开一仓（超开）。
    """
    engine, factory, port, stock, lo = _engine_with_one_inflight_buy()
    _make_detached_expired(factory, lo)
    next_bar = datetime(2026, 8, 5, 10, 1)
    engine.signal_cache = {(1, stock, next_bar): [{"name": "open_sig", "value": 1}]}
    engine._handle_bar(port, _bar(stock, "9.3", next_bar))  # 不得抛异常
    # 在途 BUY 仍被计入 → 新 OPEN 被 OPEN 闸拦下，不会多出一笔 BUY
    new_orders = [o for o in engine._pending_orders.values()
                  if getattr(o, "_inflight_snapshot", {}).get("trade_type") == "buy"
                  and o is not lo]
    assert new_orders == [], "在途单不可读导致在途注入漏计 → 超开一仓"
    assert len(engine._pending_orders) == 1
