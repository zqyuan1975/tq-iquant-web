"""盘后对账重锚调度：默认关闭 / 到点触发 / 同一 slot 只跑一次 / 重试槽位 / 环境变量关闭。"""
from datetime import datetime

from core.services.baseline_auto_reset import BaselineAutoResetScheduler


def _mk(cfg, now):
    sched = BaselineAutoResetScheduler(
        cfg_provider=lambda: cfg,
        now_fn=lambda: now["now"],
        session_factory=lambda: None,
    )
    calls = {"n": 0}

    def _run():
        calls["n"] += 1
        return {"n": calls["n"]}

    sched._run_once = _run
    return sched, calls


def _cfg(enabled=True, time="15:05"):
    return {"live": {"baseline_auto_reset": {
        "enabled": enabled, "time": time, "retry_offsets_minutes": [5, 15]}}}


def test_disabled_by_default(monkeypatch):
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: True)
    sched, calls = _mk(_cfg(enabled=False), {"now": datetime(2026, 11, 26, 15, 30)})
    assert sched.maybe_run() is None
    assert calls["n"] == 0


def test_before_time_does_not_fire(monkeypatch):
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: True)
    sched, calls = _mk(_cfg(), {"now": datetime(2026, 11, 26, 15, 4)})
    assert sched.maybe_run() is None
    assert calls["n"] == 0


def test_fires_once_per_slot_then_retries(monkeypatch):
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: True)
    now = {"now": datetime(2026, 11, 26, 15, 5)}
    sched, calls = _mk(_cfg(), now)

    assert sched.maybe_run() == {"n": 1}
    now["now"] = datetime(2026, 11, 26, 15, 6)
    assert sched.maybe_run() is None          # 同一 slot 不重复
    now["now"] = datetime(2026, 11, 26, 15, 10)
    assert sched.maybe_run() == {"n": 2}      # 重试槽 15:10
    now["now"] = datetime(2026, 11, 26, 15, 20)
    assert sched.maybe_run() == {"n": 3}      # 重试槽 15:20
    now["now"] = datetime(2026, 11, 26, 15, 40)
    assert sched.maybe_run() is None          # 槽位用尽


def test_skips_non_trading_day(monkeypatch):
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: False)
    sched, calls = _mk(_cfg(), {"now": datetime(2026, 11, 28, 15, 30)})
    assert sched.maybe_run() is None
    assert calls["n"] == 0


def test_env_kill_switch(monkeypatch):
    monkeypatch.setenv("TQ_BASELINE_AUTO_RESET_DISABLED", "1")
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: True)
    sched, calls = _mk(_cfg(), {"now": datetime(2026, 11, 26, 15, 30)})
    assert sched.maybe_run() is None
    assert calls["n"] == 0
