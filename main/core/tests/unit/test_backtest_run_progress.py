"""基础回测进度条缺陷回归：准备阶段读秒、阶段文案、准备期取消。

2026-12-31 回测 #17 实证：数据准备耗 788.5s（K线 243.4s + 公式 541.6s），
旧实现 `_begin_run_progress` 把 elapsed_seconds 写死 0.0，只有引擎 on_progress
才更新，导致准备期读秒恒 0.0s、取消令牌也要等 788.5s 后才被引擎检查到。
"""
import pytest

from core.models import BacktestRecord
from core.services import backtest_cancel, backtest_service as svc
from core.tests.unit.test_backtest_service import _req, _seed, db_session  # noqa: F401


def test_active_progress_ticks_during_data_prep(monkeypatch):
    """准备阶段无引擎回调也要真实读秒；阶段文案更新不得回跳 pct。"""
    clock = [1000.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: clock[0])
    try:
        svc._begin_run_progress(99, "准备测试")
        p = svc.active_run_progress()
        assert p["status"] == "running" and p["pct"] == 0
        assert p["stage"] == "数据准备与信号缓存"
        assert p["elapsed_seconds"] == 0.0

        clock[0] += 37.4
        p2 = svc.active_run_progress()
        assert p2["elapsed_seconds"] == 37.4
        assert p2["pct"] == 0

        svc._set_run_stage(99, "TQ 公式计算与信号缓存")
        p3 = svc.active_run_progress()
        assert p3["stage"] == "TQ 公式计算与信号缓存"
        assert p3["pct"] == 0
        assert p3["elapsed_seconds"] == 37.4

        # 进入引擎后共用同一起点：已用时间连续，不回跳到 0
        svc._set_run_progress(99, 42, svc._ACTIVE_STARTED, stage="逐日撮合")
        p4 = svc.active_run_progress()
        assert p4["pct"] == 42 and p4["stage"] == "逐日撮合"
        assert p4["elapsed_seconds"] == 37.4
    finally:
        svc._clear_run_progress(99)
    assert svc.active_run_progress()["status"] == "idle"


def test_prep_cancel_short_circuits_before_tq(monkeypatch, db_session):
    """准备阶段取消在重阶段边界立即生效，不进入 TQ 取数/公式计算。"""
    ps, _ = _seed(db_session)
    orig_register = backtest_cancel.register

    def _register_and_cancel(ids):
        ev = orig_register(ids)
        ev.set()
        return ev

    monkeypatch.setattr(svc.backtest_cancel, "register", _register_and_cancel)
    monkeypatch.setattr(
        svc, "build_klines",
        lambda *a, **kw: pytest.fail("取消后不应进入 TQ 取数"))

    res = svc.run_backtest(db_session, ps, _req(name="prep_cancel"))
    assert res["canceled"] is True
    rid = res["record_id"]
    rec = db_session.get(BacktestRecord, rid)
    assert rec.status == "canceled"
    assert "组合装配后" in (rec.error_message or "")
    assert svc.active_run_progress()["status"] == "idle"
