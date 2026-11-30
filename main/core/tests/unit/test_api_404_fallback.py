"""未注册的 /api 路径统一返回 404 envelope（2026-11-30 体检修复）。

背景：静态托管的 mount("/") 只对 GET 生效，未知路径的 POST/PUT/DELETE 会被
StaticFiles 以 405 拒绝，把「接口不存在」伪装成「方法不对」；GET 分支虽 404 但
body 为空、非统一 envelope。现由 main.api_not_found 统一兜底。

注意：TestClient 不使用 with，因此不触发 lifespan（不初始化 DB、不启动调度器）。
"""
from fastapi.testclient import TestClient

from core.main import app

_client = TestClient(app)


def test_unknown_api_get_returns_404_envelope():
    resp = _client.get("/api/definitely-not-exist")
    assert resp.status_code == 404
    body = resp.json()
    assert body["code"] == 404
    assert "接口不存在" in body["message"]


def test_unknown_api_post_returns_404_not_405():
    resp = _client.post("/api/definitely-not-exist", json={})
    assert resp.status_code == 404
    assert resp.json()["code"] == 404


def test_unknown_api_put_deep_path_returns_404():
    resp = _client.put("/api/nope/deep/path", json={})
    assert resp.status_code == 404
    assert resp.json()["code"] == 404


def test_known_routes_not_swallowed():
    assert _client.get("/api/health").status_code == 200
    assert _client.post("/api/system/heartbeat").status_code == 200


def test_frontend_paths_still_fall_back_to_spa():
    resp = _client.get("/nonexistent-page")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
