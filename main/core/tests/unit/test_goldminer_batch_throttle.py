"""掘金实盘单通道批量下单固化规则单测（chunk=15 / pause=30s）。

2026-12-31 真机实证：掘金桥 7801 柜台约 14s/笔、桥内 _GM_LOCK 全局串行，
40+ 笔连续清仓会触发 ReadTimeout 与桥假死；每 15 笔停顿 30s 的 15 笔实测
15/15 受理、零 SYN_SENT、心跳稳定。本规则覆盖所有走掘金通道的批量入口：
一键清仓、批量报单、外部信号批量注入；非掘金通道不受影响。
"""
from types import SimpleNamespace

import pytest

from core.engine import live_engine as le
from core.engine.live_engine import LiveEngine
from core.tests.unit.test_live_emergency_liquidate import (
    _db_factory, _engine, _portfolio, _position, _seed_counter_snapshot,
    CLOCK, STOCK_A, STOCK_B,
)


def _bare_engine(key="goldminer", session_id=7):
    eng = object.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=session_id)
    eng._engine_key = key
    eng.session_id = session_id
    return eng


def _cfg(chunk=15, pause=30.0):
    return {"live": {
        "goldminer_batch_chunk_size": chunk,
        "goldminer_batch_pause_seconds": pause,
    }}


def test_throttle_pauses_every_15_orders_on_goldminer(monkeypatch):
    monkeypatch.setattr(le, "load_config", lambda: _cfg())
    sleeps = []
    eng = _bare_engine()
    got = [eng._goldminer_batch_throttle(n, sleep_fn=sleeps.append)
           for n in range(1, 46)]
    assert got.count(30.0) == 3
    assert sleeps == [30.0, 30.0, 30.0]


def test_throttle_non_goldminer_and_zero_pause_are_noop(monkeypatch):
    monkeypatch.setattr(le, "load_config", lambda: _cfg())
    sleeps = []
    assert _bare_engine("iquant")._goldminer_batch_throttle(
        15, sleep_fn=sleeps.append) == 0.0
    assert _bare_engine("tdx")._goldminer_batch_throttle(
        30, sleep_fn=sleeps.append) == 0.0
    assert sleeps == []

    monkeypatch.setattr(le, "load_config", lambda: _cfg(pause=0))
    assert _bare_engine()._goldminer_batch_throttle(
        15, sleep_fn=sleeps.append) == 0.0
    assert sleeps == []


def test_throttle_configurable_chunk_and_invalid_values(monkeypatch):
    monkeypatch.setattr(le, "load_config", lambda: _cfg(chunk=3, pause=2.5))
    sleeps = []
    eng = _bare_engine()
    for n in range(1, 8):
        eng._goldminer_batch_throttle(n, sleep_fn=sleeps.append)
    assert sleeps == [2.5, 2.5]

    monkeypatch.setattr(le, "load_config",
                        lambda: {"live": {"goldminer_batch_chunk_size": "bad",
                                          "goldminer_batch_pause_seconds": "bad"}})
    sleeps.clear()
    eng._goldminer_batch_throttle(15, sleep_fn=sleeps.append)
    assert sleeps == [30.0]


def test_manual_batch_throttles_goldminer_by_accepted_orders(monkeypatch):
    monkeypatch.setattr(le, "load_config", lambda: _cfg())
    sleeps = []
    monkeypatch.setattr(le.time, "sleep", sleeps.append)
    from core.services import live_service
    monkeypatch.setattr(live_service, "pause_minute_download", lambda sid: None)
    monkeypatch.setattr(live_service, "resume_minute_download", lambda sid: None)

    class _Disp:
        def fast_batch(self):
            from contextlib import nullcontext
            return nullcontext()

        def claim_fast_batch(self):
            return []

    eng = _bare_engine()
    monkeypatch.setattr(eng, "_is_manual_mode", lambda: True)
    monkeypatch.setattr(eng, "_pre_submit_counter_position_check",
                        lambda items: {"reasons": ["" for _ in items],
                                       "overrides": [None for _ in items]})
    monkeypatch.setattr(eng, "_reconcile_fast_batch", lambda: 0)
    eng._dispatcher = _Disp()

    def _submit(pid, code, ttype, qty, **kw):
        return {"status": "accepted" if code != "BLOCK" else "blocked"}

    monkeypatch.setattr(eng, "submit_manual_order", _submit)
    items = [{"portfolio_strategy_id": 1, "stock_code": "BLOCK" if i == 3
              else "600000.SH", "trade_type": "BUY", "quantity": 100,
              "price": "10.00"} for i in range(18)]
    out = eng.submit_manual_batch(items)
    assert out["submitted"] == 17
    assert sleeps == [30.0]  # 17 笔成功跨过第 15 笔一次；第 4 笔被拦不计数

    # 非掘金通道完全不睡
    sleeps.clear()
    eng._engine_key = "iquant"
    eng.submit_manual_batch(items)
    assert sleeps == []


def test_external_signal_batch_throttles_by_real_order_count(monkeypatch):
    monkeypatch.setattr(le, "load_config", lambda: _cfg())
    sleeps = []
    monkeypatch.setattr(le.time, "sleep", sleeps.append)
    eng = _bare_engine()
    eng._ext_consumed_count = 0
    eng._ext_last_consumed_at = None
    monkeypatch.setattr(le, "now_shanghai", lambda: CLOCK)
    monkeypatch.setattr(eng, "_process_external_signal",
                        lambda sig: {"order_ids": ["O-%s" % sig["i"]]})
    eng._process_external_signal_batch([{"i": i} for i in range(31)])
    assert eng._ext_consumed_count == 31
    assert sleeps == [30.0, 30.0]


def test_emergency_liquidate_dry_run_never_sleeps(monkeypatch):
    """dry-run 零副作用：不得因批量停顿阻塞，也不得调用节流器。"""
    factory = _db_factory()
    port, ctx = _portfolio()
    ctx.positions[STOCK_A] = _position(STOCK_A, 100)
    ctx.positions[STOCK_B] = _position(STOCK_B, 100)
    engine, _disp = _engine(factory, port, clock=CLOCK)
    engine._engine_key = "goldminer"
    calls = []
    monkeypatch.setattr(engine, "_goldminer_batch_throttle",
                        lambda attempted: calls.append(attempted))
    res = engine.emergency_liquidate_all(dry_run=True)
    assert res["submitted"] == 2
    assert res["errors"] == 0
    assert calls == []


def test_emergency_liquidate_all_throttles_goldminer_real_submits(monkeypatch):
    """真实一键清仓按发桥成功笔数触发节流：17 笔在第 15 笔后停顿一次。"""
    factory = _db_factory()
    codes = ["%06d.SH" % (600000 + i) for i in range(17)]
    _seed_counter_snapshot(factory, [(c, 100, 100, 10.5) for c in codes])
    port, ctx = _portfolio()
    for c in codes:
        ctx.positions[c] = _position(c, 100)
    engine, _disp = _engine(factory, port)
    engine._engine_key = "goldminer"
    calls = []
    monkeypatch.setattr(engine, "_goldminer_batch_throttle", calls.append)
    res = engine.emergency_liquidate_all(clear_mode="counter_available")
    assert res["submitted"] == 17
    assert res["errors"] == 0
    assert calls == list(range(1, 18))  # 仅按真实发桥成功笔数累计

    # 非掘金通道不触发节流（独立库避免上一轮 bar 幂等去重）
    factory2 = _db_factory()
    _seed_counter_snapshot(factory2, [(c, 100, 100, 10.5) for c in codes])
    port2, ctx2 = _portfolio()
    for c in codes:
        ctx2.positions[c] = _position(c, 100)
    engine2, _disp2 = _engine(factory2, port2)
    engine2._engine_key = "iquant"
    monkeypatch.setattr(le, "load_config", lambda: _cfg())
    sleeps2 = []
    monkeypatch.setattr(le.time, "sleep", sleeps2.append)
    res2 = engine2.emergency_liquidate_all(clear_mode="counter_available")
    assert res2["submitted"] == 17
    assert sleeps2 == []


def test_emergency_liquidate_all_real_pause_every_15(monkeypatch):
    """一键清仓 32 笔真实节拍：在第 15、30 笔后各停 30s。"""
    factory = _db_factory()
    codes = ["%06d.SH" % (600000 + i) for i in range(32)]
    _seed_counter_snapshot(factory, [(c, 100, 100, 10.5) for c in codes])
    port, ctx = _portfolio()
    for c in codes:
        ctx.positions[c] = _position(c, 100)
    engine, _disp = _engine(factory, port)
    engine._engine_key = "goldminer"
    monkeypatch.setattr(le, "load_config", lambda: _cfg())
    sleeps = []
    monkeypatch.setattr(le.time, "sleep", sleeps.append)
    res = engine.emergency_liquidate_all(clear_mode="counter_available")
    assert res["submitted"] == 32
    assert sleeps == [30.0, 30.0]
