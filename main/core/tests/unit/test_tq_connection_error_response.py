"""TQ 通道不可用的统一业务响应：全局兜底 + 增量回测入口 + 公共口径模块。

2027-01-02 实证：通达信未启动时 POST /api/backtest/records/9/resume 溢出
TDXConnectionError → 全局 Exception 处理器 → HTTP 500「服务器内部错误」
+ Unhandled exception 日志。全局处理器此前只注册 TdxTaskBlocked。本测试锁定：
1) 全局兜底按子类分流：TDXLockTimeout→409 占用，其它→503 通达信未连接；
2) incremental 两入口显式分流，不再被 except Exception 吞成 500；
3) 回测 API 与全局处理器复用同一公共口径模块（单一事实来源）。

注意：TestClient 不使用 with，因此不触发 lifespan（不初始化 DB、不启动调度器）。
"""
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from core.api import incremental as inc_api
from core.api import tq_errors
from core.main import app
from core.tq.gate import P2, TDXLockTimeout, TdxTaskBlocked
from core.tq.utils import TDXConnectionError

_client = TestClient(app)


def _probe(monkeypatch, exc):
    """在 app 上挂一个会抛指定异常的临时探针路由，请求后立即摘除。

    必须插到路由表**最前**：main 末尾的 ``mount("/")`` 静态托管会吞掉追加在
    其后的路径并经 ``api_not_found`` 返回 404，探针就走不到异常处理器。
    """
    def _boom():
        raise exc

    path = "/api/__tdx_probe_for_test__"
    route = APIRoute(path, _boom, methods=["GET"])
    app.router.routes.insert(0, route)
    try:
        return _client.get(path)
    finally:
        app.router.routes[:] = [r for r in app.router.routes
                                if getattr(r, "path", None) != path]


def test_global_handler_turns_connection_error_into_readable_503(monkeypatch):
    resp = _probe(monkeypatch, TDXConnectionError("连接通达信失败"))
    assert resp.status_code == 200  # HTTP 200 + body-code，前端拦截器读 code
    body = resp.json()
    assert body["code"] == 503
    assert "通达信" in body["message"]
    assert "启动" in body["message"] or "连接" in body["message"]


def test_global_handler_turns_lock_timeout_into_409_busy(monkeypatch):
    resp = _probe(monkeypatch, TDXLockTimeout("等待通达信锁超时"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 409
    assert "占用" in body["message"]


def test_global_handler_keeps_task_blocked_409_with_next_slot(monkeypatch):
    """TdxTaskBlocked 已有专用处理器：409 + 下次可用时刻，不得被新兜底抢走。"""
    resp = _probe(monkeypatch, TdxTaskBlocked(
        "实盘运行中，回测类任务 15:15 后可用", priority=P2, reason="live_running"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 409
    assert "实盘运行中" in body["message"]


@pytest.mark.parametrize("fn_name,svc_name", [
    ("post_rebuild", "run_incremental"),
    ("post_validate", "run_validation"),
])
@pytest.mark.parametrize("exc,expected_code,needle", [
    (TDXConnectionError("连接通达信失败"), 503, "通达信"),
    (TDXLockTimeout("等待通达信锁超时"), 409, "占用"),
])
def test_incremental_entries_branch_tdx_errors(monkeypatch, fn_name, svc_name,
                                               exc, expected_code, needle):
    def _raise(*a, **k):
        raise exc

    monkeypatch.setattr(inc_api.svc, svc_name, _raise)
    fn = getattr(inc_api, fn_name)
    body = (inc_api.RebuildRequest(session_id=1, portfolio_strategy_id=1)
            if fn_name == "post_rebuild" else
            inc_api.ValidateRequest(session_id=1, portfolio_strategy_id=1))
    result = fn(body, db=None)
    assert result["code"] == expected_code
    assert needle in result["message"]


def test_backtest_api_reuses_shared_tq_error_module():
    """回测 API 的两个转换函数必须就是公共口径模块的实现（防文案再次分叉）。"""
    from core.api import backtest as bt_api
    assert bt_api._tq_channel_busy_error is tq_errors.tq_channel_busy_error
    assert bt_api._tq_offline_error is tq_errors.tq_offline_error
