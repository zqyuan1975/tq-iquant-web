"""TQ 通道闸护栏（2026-12-25 实盘阻断修复）的回归。

背景：``incremental_backtest`` 在 15:15 触发的 P2 重取数里，``get_market_data``
单次 RPC 卡死 >12 分钟不返回，P2 一直持着不可重入的通道闸 → 全部 P0 实盘调用
等闸 30s 后 ``TDXLockTimeout``。修复后：
1) 持闸超阈值只打一条 WARNING（不强制释放），便于定位「谁把通道占住了」；
2) P2 单片闸内预算 ``p2_chunk_budget_seconds``（默认 10s）：超预算即放弃该片、
   中止本轮取数并抛 TdxFetchTimeout；**通道随即隔离**，原生调用返回前任何
   acquire（含 P0）快速失败（DLL 不可中断，不能把闸交给别人并发进 DLL）；
3) 重任务默认时刻从 15:15 挪到 18:30（挪出实盘时段）。

这些用例不连真实通达信：全部用假 ``_load_history_raw`` + 注入时钟。
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.tq import gate as g

_TZ = timezone(timedelta(hours=8))
_BASE_CFG = {
    "enabled": True,
    "pre_market_p2": ["08:00", "09:10"],
    "lunch_p2": ["11:30", "13:00"],
    "after_close_p2": ["15:15", "24:00"],
    "trading": [["09:10", "11:30"], ["13:00", "15:10"]],
    "p0_only": ["14:55", "15:10"],
    "p1_max_per_minute": 6000,
    "p2_max_per_minute": 6000,
    "p2_chunk_size": 3,
    "override_max_minutes": 120,
}


def _at(hh: int, mm: int) -> datetime:
    """2026-11-23 是周一（交易日）。"""
    return datetime(2026, 11, 23, hh, mm, tzinfo=_TZ)


@pytest.fixture(autouse=True)
def _gated(monkeypatch):
    monkeypatch.delenv("TQ_GATE_FORCE_ALLOW", raising=False)
    g.reset_for_tests(config=dict(_BASE_CFG, hold_warn_seconds=0.05,
                                  p2_fetch_timeout_seconds=0.1,
                                  p2_chunk_budget_seconds=0.1),
                      clock=lambda: _at(10, 0),
                      trading_day_fn=lambda d: True,
                      live_running_fn=lambda: False)
    g.clear_override()
    g.GATE.reset_state()
    yield
    g.GATE.reset_state()
    g.reset_for_tests()


# ------------------------------------------------- 持闸看门狗：只告警一次

def test_hold_over_threshold_warns_exactly_once(caplog):
    caplog.set_level(logging.WARNING, logger="core.tq.gate")
    assert g.GATE.acquire(g.P2, timeout=1)
    try:
        time.sleep(0.5)   # 阈值 0.05s，采样间隔 0.025s
        warned = [r for r in caplog.records if "持闸" in r.getMessage()]
        assert len(warned) == 1, "持闸超阈值必须且只能告警一次"
        message = warned[0].getMessage()
        # 定位要素：线程名 / time_ident / priority
        assert threading.current_thread().name in message
        assert "time_ident=" in message
        assert "priority=P2" in message
        # 只告警、不抢占：闸仍在原持有者手里
        assert g.GATE.locked() is True
        assert g.GATE.held_by_current_thread() is True
        time.sleep(0.3)
        warned = [r for r in caplog.records if "持闸" in r.getMessage()]
        assert len(warned) == 1, "同一持闸周期不得重复告警"
        hold = g.GATE.hold_info()
        assert hold["priority"] == "P2" and hold["warned"] is True
        assert hold["seconds"] >= 0.05
    finally:
        g.GATE.release()
    assert g.GATE.hold_info() is None


def test_status_exposes_hold_info_and_p0_timeouts():
    """状态接口字段：持闸时长/线程名/priority + 近 1 小时 P0 超时次数。"""
    st = g.status()
    assert st["channel_hold"] is None
    assert st["p0_timeouts_last_hour"] == 0

    holder_ready = threading.Event()
    stop = threading.Event()

    def _holder():
        g.GATE.acquire(g.P2, timeout=2)
        holder_ready.set()
        stop.wait(2)
        g.GATE.release()

    thread = threading.Thread(target=_holder, name="p2-holder")
    thread.start()
    try:
        assert holder_ready.wait(1)
        st = g.status()
        assert st["channel_hold"]["thread"] == "p2-holder"
        assert st["channel_hold"]["priority"] == "P2"
        assert st["channel_hold"]["seconds"] >= 0
        # P0 等闸超时计入近 1 小时窗口
        assert g.GATE.acquire(g.P0, timeout=0.05) is False
        assert g.status()["p0_timeouts_last_hour"] == 1
    finally:
        stop.set()
        thread.join(2)


# ------------------------- P2 单片预算：超预算 → 中止 + 隔离（不放行 P0）

def test_p2_chunk_timeout_raises_and_quarantines_channel(monkeypatch):
    """超预算必须：抛「取数预算超限」+ 中止本轮 + 隔离通道（闸不交给 P0）。

    2026-12-25 红线：TQ DLL 调用不可中断，``join`` 超时只是放弃等待；若把闸
    交给 P0，就会出现两个线程同时进 DLL。隔离期任何 acquire 必须快速失败。
    """
    from core.tq import data as data_mod

    td = data_mod.TQData()
    returned = threading.Event()

    def slow_load(*a, **kw):
        time.sleep(0.4)          # 模拟 DLL 卡死（不可中断）
        td.skipped_stocks = []
        returned.set()
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", slow_load)
    stocks = ["%06d.SH" % i for i in range(5)]   # > p2_chunk_size=3 → 走分片
    t0 = time.monotonic()
    with pytest.raises(g.TdxFetchTimeout) as ei:
        td.get_history_raw(stocks, ["1d"], priority="P2")
    assert time.monotonic() - t0 < 0.4, "预算 0.1s，不得等满假卡死时长"
    assert "取数预算超限" in str(ei.value)
    # 闸已 release，但通道被隔离：谁也不能拿到（含 P0，快速失败而非等 30s）
    assert g.GATE.locked() is False
    info = g.GATE.quarantine_info()
    assert info is not None and "预算" in info["reason"]
    t1 = time.monotonic()
    with pytest.raises(g.TdxChannelQuarantined):
        g.GATE.acquire(g.P0, timeout=30)
    assert time.monotonic() - t1 < 0.2, "隔离必须快速失败，不得空转等闸"
    assert g.GATE.locked() is False, "隔离期间绝不能把闸交给 P0"
    # 原生调用真正返回后隔离自动解除，P0 恢复可用
    assert returned.wait(2)
    for _ in range(100):
        if g.GATE.quarantine_info() is None:
            break
        time.sleep(0.02)
    assert g.GATE.quarantine_info() is None
    assert g.GATE.acquire(g.P0, timeout=1) is True
    g.GATE.release()


def test_p2_chunks_release_gate_between_chunks(monkeypatch):
    """片与片之间必须释放闸：每片各一次 acquire/release，不得跨片连着持闸。"""
    from contextlib import contextmanager

    from core.tq import data as data_mod

    real = data_mod.get_tdx_lock
    events = []

    @contextmanager
    def spy(*a, **kw):
        events.append("acquire")
        try:
            with real(*a, **kw):
                yield
        finally:
            events.append("release")

    monkeypatch.setattr(data_mod, "get_tdx_lock", spy)
    td = data_mod.TQData()

    def fake_load(*a, **kw):
        td.skipped_stocks = []
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    stocks = ["%06d.SH" % i for i in range(5)]   # chunk=3 → 3+2 两片
    td.get_history_raw(stocks, ["1d"], priority="P2")
    assert events == ["acquire", "release", "acquire", "release"]
    assert g.GATE.locked() is False


def test_p2_chunk_budget_default_is_10s_and_below_p0_wait():
    """默认预算 10s，且必须小于 P0 等闸上限 30s（中间才有抢占点）。"""
    from pathlib import Path

    import yaml

    from core.config import _defaults

    assert g.DEFAULT_GATE_CONFIG["p2_chunk_budget_seconds"] == 10
    assert _defaults()["tq_gate"]["p2_chunk_budget_seconds"] == 10
    assert g.p2_chunk_budget_seconds({"p2_chunk_budget_seconds": 10}) == 10
    assert _defaults()["tq_lock_timeout_seconds"] > 10, "P2 单片预算必须小于 P0 等闸上限"
    repo_root = Path(__file__).resolve().parents[4]
    cfg_path = repo_root / "config.yaml"
    if cfg_path.is_file():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        assert (raw.get("tq_gate") or {}).get("p2_chunk_budget_seconds") == 10
    tpl = repo_root / "packaging" / "config.template.yaml"
    raw_tpl = yaml.safe_load(tpl.read_text(encoding="utf-8")) or {}
    assert (raw_tpl.get("tq_gate") or {}).get("p2_chunk_budget_seconds") == 10


def test_p3_batch_timeout_releases_gate(monkeypatch):
    from core.tq import data as data_mod

    g.reset_for_tests(config=dict(_BASE_CFG, p3_max_per_minute=6000,
                                  p2_fetch_timeout_seconds=0.1),
                      clock=lambda: _at(15, 0),   # 保护窗内 P3 才放行
                      trading_day_fn=lambda d: True,
                      live_running_fn=lambda: True)
    td = data_mod.TQData()

    def slow_load(*a, **kw):
        time.sleep(0.6)
        td.skipped_stocks = []
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", slow_load)
    with pytest.raises(g.TdxFetchTimeout):
        td.get_history_raw(["600000.SH"], ["1d"], priority="P3")
    assert g.GATE.locked() is False
    # P3 超时同样进隔离（同一红线：原生调用仍在 DLL 内），返回后自动解除
    assert g.GATE.quarantine_info() is not None
    with pytest.raises(g.TdxChannelQuarantined):
        g.GATE.acquire(g.P0, timeout=5)


def test_p0_fetch_has_no_python_time_limit(monkeypatch):
    """P0 语义不变：不套 Python 侧总时限（仍按 30s 等闸语义同步执行）。"""
    from core.tq import data as data_mod

    td = data_mod.TQData()

    def slow_load(*a, **kw):
        time.sleep(0.3)
        td.skipped_stocks = []
        return {"1d": {"Close": None}}

    monkeypatch.setattr(td, "_load_history_raw", slow_load)
    # 总时限 0.1s 也不作用于 P0：慢调用照常返回
    assert td.get_history_raw(["600000.SH"], ["1d"], priority="P0") == {
        "1d": {"Close": None}}
    assert g.GATE.locked() is False


# --------------------------------------- 重任务默认时刻挪出实盘时段

def test_incremental_backtest_daily_at_default_moved_to_1830():
    from core.config import _defaults

    assert _defaults()["incremental_backtest"]["daily_at"] == "18:30"
    repo_root = Path(__file__).resolve().parents[4]
    repo_cfg = repo_root / "config.yaml"
    if repo_cfg.is_file():
        import yaml

        raw = yaml.safe_load(repo_cfg.read_text(encoding="utf-8")) or {}
        assert (raw.get("incremental_backtest") or {}).get("daily_at") == "18:30"
