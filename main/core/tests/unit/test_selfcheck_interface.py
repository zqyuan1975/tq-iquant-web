"""接口层自检：路径归一、前端调用抽取、前后端对账、真实路由枚举。"""
from __future__ import annotations

import pytest

from core.selfcheck.checks import interface as ib

TS_SAMPLE = """
export const listPools = () => api.get<ApiResponse<StockPoolItem[]>>('/stock-pools')
const sync = api.post<ApiResponse<null>>(
  '/stock-pools/sync', req)
const members = api.get<ApiResponse<unknown>>(`/stock-pools/tdx/${code}/stocks`)
const del = await api.delete<ApiResponse<null>>(`/stock-pools/${id}`)
const stream = new EventSource('/api/live/sessions/1/stream')
"""


def test_normalize_path_collapses_params_and_query():
    assert ib.normalize_path("/api/a/{id}/b") == "/api/a/{}/b"
    assert ib.normalize_path("/api/a/${id}/b") == "/api/a/{}/b"
    assert ib.normalize_path("/api/a/{path:path}") == "/api/a/{}"
    assert ib.normalize_path("/api/a/?x=1") == "/api/a"
    assert ib.normalize_path("/api/a/") == "/api/a"


def test_with_api_prefix_is_idempotent():
    assert ib.with_api_prefix("/stock-pools") == "/api/stock-pools"
    assert ib.with_api_prefix("/api/stock-pools") == "/api/stock-pools"
    assert ib.with_api_prefix("stock-pools") == "/api/stock-pools"


def test_extract_frontend_calls_handles_generics_and_templates():
    calls = ib.extract_frontend_calls(TS_SAMPLE, "index.ts")
    got = {(c.method, c.path) for c in calls}
    assert ("GET", "/api/stock-pools") in got
    assert ("POST", "/api/stock-pools/sync") in got
    assert ("GET", "/api/stock-pools/tdx/{}/stocks") in got
    assert ("DELETE", "/api/stock-pools/{}") in got
    assert ("GET", "/api/live/sessions/1/stream") in got
    assert len(calls) == 5


def test_extract_ignores_non_path_arguments():
    text = "const x = api.get(notAString)\nconst y = api.post({ a: 1 })"
    assert ib.extract_frontend_calls(text, "x.ts") == []


def _route(method, raw):
    return ib.RouteEntry(method=method, path=ib.normalize_path(raw),
                         raw_path=raw)


def test_diff_calls_classifies_missing_and_mismatch():
    routes = [_route("GET", "/api/a/{id}/b"), _route("GET", "/api/health")]
    calls = [
        ib.FrontendCall("GET", "/api/a/{}/b", "a", "f.ts", 1),
        ib.FrontendCall("POST", "/api/a/{}/b", "a", "f.ts", 2),
        ib.FrontendCall("GET", "/api/not-exist", "a", "f.ts", 3),
    ]
    diff = ib.diff_calls(routes, calls)
    assert len(diff["missing_backend"]) == 1
    assert diff["missing_backend"][0].path == "/api/not-exist"
    assert len(diff["method_mismatch"]) == 1
    assert diff["method_mismatch"][0].method == "POST"
    assert diff["matched_paths"] == ["/api/a/{}/b"]


def test_collect_frontend_calls_scans_api_dir_and_eventsource(tmp_path):
    api_dir = tmp_path / "web" / "src" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "index.ts").write_text(TS_SAMPLE, encoding="utf-8")
    (tmp_path / "web" / "src" / "App.vue").write_text(
        "<script>const s = new EventSource('/api/tasks/stream')</script>",
        encoding="utf-8")
    calls = ib.collect_frontend_calls(api_dir, tmp_path / "web" / "src")
    paths = {c.path for c in calls}
    assert "/api/stock-pools" in paths
    assert "/api/tasks/stream" in paths


def test_collect_frontend_calls_skips_when_dir_missing(tmp_path):
    with pytest.raises(ib.CheckSkipped):
        ib.collect_frontend_calls(tmp_path / "nope")


@pytest.mark.parametrize("raw", ["/api/{path:path}"])
def test_real_app_enumerates_routes_and_catch_all(raw):
    app = ib.load_backend_app()
    routes = ib.enumerate_backend_routes(app)
    assert len(routes) > 100
    assert any(r.raw_path == raw for r in routes)
    # include_router 的子路由 path 已含前缀，重复拼接会产生 /api/x/api/x
    assert not [r for r in routes if r.raw_path.count("/api/") > 1]
    methods = {r.method for r in routes if r.raw_path == raw}
    assert {"GET", "POST"} <= methods
