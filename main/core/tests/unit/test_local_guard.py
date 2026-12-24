"""Host / Origin 本机防护（2026-12-24）：默认开启，关闭时与改动前逐字一致。"""
from types import SimpleNamespace

import pytest

from core import local_guard


def _h(**kwargs):
    return [(k.replace("_", "-").encode(), str(v).encode()) for k, v in kwargs.items()]


def _call(method="GET", headers=None, enabled=True):
    return local_guard.check_request(method, headers or [], enabled=enabled)


def test_local_hosts_allowed():
    for host in ("127.0.0.1:8001", "localhost:5173", "127.0.0.1", "localhost",
                 "[::1]:8888"):
        assert _call(headers=_h(host=host)) is None, host


def test_foreign_host_rejected():
    resp = _call(headers=_h(host="evil.example.com:8001"))
    assert resp is not None and resp.status_code == 403
    body = resp.body.decode("utf-8")
    assert "仅允许本机访问" in body and "evil.example.com" in body


def test_missing_host_allowed_for_plain_clients():
    """HTTP/1.0 / 部分脚本不带 Host：放行，避免破坏既有直连。"""
    assert _call(headers=[]) is None


def test_write_with_foreign_origin_rejected():
    resp = _call("POST", _h(host="127.0.0.1:8001", origin="http://evil.example.com"))
    assert resp is not None and resp.status_code == 403
    assert "跨站写请求已拒绝" in resp.body.decode("utf-8")


def test_write_with_local_origin_allowed():
    assert _call("POST", _h(host="127.0.0.1:8001",
                            origin="http://localhost:5173")) is None
    assert _call("DELETE", _h(host="127.0.0.1:8001",
                              origin="http://127.0.0.1:8877")) is None


def test_write_without_origin_allowed():
    """curl / 脚本直连不带 Origin：放行（前端同源请求也常省略）。"""
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert _call(method, _h(host="127.0.0.1:8001")) is None


def test_get_with_foreign_origin_allowed():
    """GET 不校验 Origin：只读接口不受影响（含 SSE）。"""
    assert _call("GET", _h(host="127.0.0.1:8001",
                           origin="http://evil.example.com")) is None


def test_null_origin_rejected_for_write():
    """file:// 页面发出的 Origin: null 属非本机来源，写请求拒绝。"""
    resp = _call("POST", _h(host="127.0.0.1:8001", origin="null"))
    assert resp is not None and resp.status_code == 403


def test_disabled_switch_is_noop():
    """开关关闭 → 全部放行，行为与改动前一致。"""
    assert _call("POST", _h(host="evil.example.com",
                            origin="http://evil.example.com"), enabled=False) is None


def test_guard_enabled_reads_config_with_default_on():
    assert local_guard.guard_enabled({"server": {"local_only_guard": False}}) is False
    assert local_guard.guard_enabled({"server": {}}) is True
    assert local_guard.guard_enabled({}) is True
    assert local_guard.guard_enabled({"server": None}) is True


@pytest.mark.anyio
async def test_middleware_rejects_before_app():
    """403 直接返回，不进入应用：写请求的副作用一次都不会发生。"""
    called = []

    async def app(scope, receive, send):
        called.append(scope["path"])

    mw = local_guard.LocalOnlyGuardMiddleware(app)
    messages = []

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "method": "POST", "path": "/api/live/sessions",
        "headers": _h(host="127.0.0.1:8001", origin="http://evil.example.com"),
    }
    await mw(scope, None, send)
    assert called == []
    assert messages and messages[0]["status"] == 403
