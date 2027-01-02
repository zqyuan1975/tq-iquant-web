"""回测 5 个入口对「通达信未启动/未登录」的统一业务错误处理。

2027-01-02 实证：POST /api/backtest/records/9/resume 在通达信未打开时
溢出 TDXConnectionError → uvicorn 500 Unhandled exception（日志 13:39:43）。
TDXLockTimeout 继承 TDXConnectionError，必须先按具体子类保留 409 通道占用语义，
再由兜底分支把真正的「连接不可用」转成可读业务错误，且不掩盖异常类型。
"""
from types import SimpleNamespace

import pytest

from core.api import backtest as bt_api
from core.tq.gate import TDXLockTimeout
from core.tq.utils import TDXConnectionError


class _FakeQuery:
    def filter(self, *a, **k):
        return self

    def all(self):
        return [SimpleNamespace(id=1, portfolio_id=1, name="p1"),
                SimpleNamespace(id=2, portfolio_id=1, name="p2")]


class _FakeDb:
    def get(self, model, key):
        return SimpleNamespace(id=key, portfolio_id=1, name="stub")

    def query(self, *a, **k):
        return _FakeQuery()


def _patch_slot(monkeypatch):
    monkeypatch.setattr(bt_api, "_try_acquire_slot", lambda: True)
    monkeypatch.setattr(bt_api, "_release_slot", lambda: None)


def _routes():
    return [
        ("resume_record", lambda: (
            9, bt_api.ResumeBacktestRequest(end_date="2026-01-10"), _FakeDb())),
        ("run_backtest", lambda: (
            bt_api.BacktestRequest(portfolio_strategy_id=1, name="p1",
                                   start_date="2026-01-01", end_date="2026-01-10"),
            _FakeDb())),
        ("run_multi_backtest", lambda: (
            bt_api.MultiBacktestRequest(portfolio_strategy_ids=[1, 2], name="p1",
                                        start_date="2026-01-01", end_date="2026-01-10"),
            _FakeDb())),
        ("run_walk_forward", lambda: (
            bt_api.WalkForwardRequest(portfolio_strategy_id=1, name="wf",
                                      start_date="2026-01-01", end_date="2026-01-10"),
            _FakeDb())),
        ("run_param_perturb", lambda: (
            bt_api.ParamPerturbRequest(portfolio_strategy_id=1, name="pp",
                                       start_date="2026-01-01", end_date="2026-01-10"),
            _FakeDb())),
    ]


@pytest.mark.parametrize("fn_name,args_factory", _routes(),
                         ids=[r[0] for r in _routes()])
def test_tdx_connection_error_is_business_error_not_500(monkeypatch, fn_name,
                                                        args_factory):
    _patch_slot(monkeypatch)
    monkeypatch.setattr(bt_api, "_run_p2",
                        lambda *a, **k: (_ for _ in ()).throw(
                            TDXConnectionError("连接通达信失败，请确认通达信已启动并登录")))
    import core.services.backtest_resume as br
    monkeypatch.setattr(br, "check_resume_eligibility",
                        lambda *a, **k: {"ok": True})
    fn = getattr(bt_api, fn_name)
    result = fn(*args_factory())
    assert result["code"] != 0
    assert "通达信" in result["message"]
    assert "启动" in result["message"] or "连接" in result["message"]


@pytest.mark.parametrize("fn_name,args_factory", _routes(),
                         ids=[r[0] for r in _routes()])
def test_lock_timeout_keeps_busy_semantics(monkeypatch, fn_name, args_factory):
    _patch_slot(monkeypatch)
    monkeypatch.setattr(bt_api, "_run_p2",
                        lambda *a, **k: (_ for _ in ()).throw(
                            TDXLockTimeout("等待通达信锁超时")))
    import core.services.backtest_resume as br
    monkeypatch.setattr(br, "check_resume_eligibility",
                        lambda *a, **k: {"ok": True})
    fn = getattr(bt_api, fn_name)
    result = fn(*args_factory())
    assert result["code"] == 409
    assert "占用" in result["message"]
