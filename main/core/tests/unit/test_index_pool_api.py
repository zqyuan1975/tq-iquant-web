"""指数成分股池 API：清单 / 同步 / 成分查询，与通达信板块路由互不干扰。

本文件自带 StaticPool fixture：TestClient 在独立线程处理请求，默认内存 SQLite
跨线程会报 ProgrammingError，不能复用 conftest 的 db_session。
"""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.db import get_db
from core.main import app
from core.models import Base, StockPool, StockPoolStock
from core.services.index_pool_providers import ProviderError


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def client(db):
    def override_get_db():
        yield db
    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


def _set_small_nominal(db, n: int = 1):
    """路由用例只关心入口/异常翻译：把名义成分数设成假截面数，守卫放行。"""
    from core.services.index_pool_service import ensure_index_pools
    ensure_index_pools(db)
    for pool in db.query(StockPool).filter_by(source="tq_index").all():
        pool.member_count = n
    db.commit()


def test_index_pools_list_seeded(client, db):
    resp = client.get("/api/stock-pools/index")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert len(body["data"]) == 26  # 18 宽基/主题/策略 + 8 国证风格
    assert body["data"][0]["name"] == "沪深300成分股"
    assert all(r["stock_count"] == 0 for r in body["data"])
    cats = {r["index_code"]: r["category"] for r in body["data"]}
    assert cats["000300"] == "broad" and cats["399377"] == "guozheng"


@patch("core.services.index_pool_service.fetch_tq_index_constituents")
def test_index_sync_route(mock_fetch, client, db):
    mock_fetch.return_value = {
        "000300": [{"stock_code": "600000.SH", "stock_name": "浦发银行",
                    "sample_date": "2026-12-10"}],
    }
    _set_small_nominal(db)
    resp = client.post("/api/stock-pools/index/sync", json={"codes": ["000300"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"][0]["stock_count"] == 1
    assert mock_fetch.call_count == 1
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    assert db.query(StockPoolStock).filter_by(pool_id=pool.id).count() == 1


@patch("core.api.stock_pools._svc_refresh_snapshot_pools")
def test_snapshot_refresh_route(mock_refresh, client):
    mock_refresh.return_value = [{"index_code": "930955", "stock_count": 2,
                                  "changed": True, "version": 2}]
    resp = client.post("/api/stock-pools/snapshot/refresh",
                       json={"codes": ["930955"]})
    assert resp.status_code == 200
    assert resp.json()["data"][0]["changed"] is True
    assert mock_refresh.call_args.kwargs["codes"] == ["930955"]


@patch("core.services.index_pool_service.fetch_tq_index_constituents")
def test_index_sync_failure_returns_error_and_keeps_data(mock_fetch, client, db):
    mock_fetch.return_value = {
        "000300": [{"stock_code": "600000.SH", "stock_name": "浦发银行",
                    "sample_date": "2026-12-10"}],
    }
    _set_small_nominal(db)
    assert client.post("/api/stock-pools/index/sync",
                       json={"codes": ["000300"]}).json()["code"] == 0
    mock_fetch.side_effect = ProviderError("TQ 断线")
    body = client.post("/api/stock-pools/index/sync",
                       json={"codes": ["000300"]}).json()
    assert body["code"] != 0
    assert "TQ 断线" in body["message"]
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    assert db.query(StockPoolStock).filter_by(pool_id=pool.id).count() == 1


def test_index_stocks_route(client, db):
    pools = client.get("/api/stock-pools/index").json()["data"]
    pid = pools[0]["id"]
    resp = client.get(f"/api/stock-pools/index/{pid}/stocks")
    assert resp.status_code == 200
    assert resp.json()["data"] == []
    resp2 = client.get("/api/stock-pools/index/999999/stocks")
    assert resp2.json()["code"] != 0


def test_index_pools_not_returned_by_stock_pools_list(client, db):
    """指数池虽在 stock_pools 表，但不能被通达信板块列表当成「已删除」残留。"""
    client.get("/api/stock-pools/index")  # 触发种子补种（每个测试独立 db）
    codes = [r["code"] for r in client.get("/api/stock-pools").json()["data"]]
    assert "000300" in codes   # 本地池清单可见（供组合引用）

    # 真实场景：通达信用户板块列表不含指数代码 → 残留循环必须跳过它们
    with patch("core.services.stock_pool_service.TQData") as mock_tq:
        mock_tq.return_value.get_stock_pools.return_value = [
            {"code": "TQCS", "name": "通达信自选"},
        ]
        resp = client.get("/api/stock-pools/tdx")
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert [r["code"] for r in rows] == ["TQCS"]
    assert all(r["name"] != "沪深300成分股" for r in rows)


def test_pool_changes_route_returns_history(client, db):
    from core.models import StockPool, StockPoolStock
    from core.services.pool_change_service import record_change
    p = StockPool(code="TQCS", name="成长精选")
    db.add(p)
    db.flush()
    for codes in (["600000.SH"], ["600000.SH", "000001.SZ"]):
        record_change(db, p.id, codes, source="sync")
        db.query(StockPoolStock).filter_by(pool_id=p.id).delete()
        for c in codes:
            db.add(StockPoolStock(pool_id=p.id, stock_code=c))
        db.commit()
    resp = client.get("/api/stock-pools/%d/changes" % p.id)
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert len(body["data"]) == 2
    assert body["data"][0]["version"] == 2
    assert body["data"][0]["added"] == ["000001.SZ"]


def test_pool_list_includes_version_fields(client, db):
    db.add(StockPool(code="TQCS", name="成长精选"))
    db.commit()
    resp = client.get("/api/stock-pools")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data and "member_version" in data[0]
    assert "member_digest" in data[0]


def test_pool_alerts_route_lists_pending(client, db):
    from core.services.pool_change_detect import record_alert
    p = StockPool(code="TQCS", name="成长精选")
    db.add(p); db.flush()
    record_alert(db, p.id, "tdx_detect", ["000001.SZ"], [], "d1")
    db.commit()
    resp = client.get("/api/stock-pools/alerts")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) == 1
    assert data[0]["pool_code"] == "TQCS"
    assert data[0]["status"] == "pending"
    assert data[0]["added"] == ["000001.SZ"]
    # status 过滤
    assert client.get("/api/stock-pools/alerts?status=resolved").json()["data"] == []


def test_pool_alert_resolve_route(client, db):
    from core.services.pool_change_detect import record_alert
    p = StockPool(code="TQCS", name="成长精选")
    db.add(p); db.flush()
    record_alert(db, p.id, "tdx_detect", ["000001.SZ"], [], "d1")
    db.commit()
    aid = client.get("/api/stock-pools/alerts").json()["data"][0]["id"]
    resp = client.post("/api/stock-pools/alerts/%d/resolve" % aid)
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "resolved"
    assert client.get("/api/stock-pools/alerts?status=pending").json()["data"] == []
    # 落库持久化确认（跨线程共享 session 下不重复走 HTTP）
    db.expire_all()
    from core.models import PoolChangeAlert
    assert db.get(PoolChangeAlert, aid).status == "resolved"


def test_detect_run_route_uses_probe(client, db):
    """手动探测走注入的 probe，不连真实 TQ。"""
    import core.api.stock_pools as api
    p = StockPool(code="TQCS", name="成长精选",
                  synced_at=__import__("datetime").datetime.now())
    db.add(p); db.flush()
    from core.services.pool_change_service import record_change
    record_change(db, p.id, ["600000.SH"], source="baseline", baseline=True)
    db.commit()
    with patch.object(api, "_svc_probe_tdx", return_value={"probed": 1, "alerts": 1}) as m:
        resp = client.post("/api/stock-pools/detect/run", json={"kind": "tdx"})
        assert resp.status_code == 200
        assert resp.json()["data"]["alerts"] == 1
        assert m.called


def test_sync_pool_lock_timeout_message_differs_from_offline(client, db):
    """锁超时必须提示「通道被占用」，不能误译成「通达信不在线」。"""
    import core.api.stock_pools as api
    from core.tq.utils import TDXLockTimeout, TDXConnectionError
    req = {"code": "TQCS"}
    # 锁超时 → 503 + 占用文案
    with patch.object(api, "_svc_sync_pool", side_effect=TDXLockTimeout("等待通达信锁超时（30.0s）")):
        r = client.post("/api/stock-pools/sync", json=req)
        assert r.status_code == 200
        body = r.json()
        assert body["code"] == 503
        assert "占用" in body["message"]
        assert "未启动" not in body["message"]
    # 真连接失败 → 500 + 不在线文案
    with patch.object(api, "_svc_sync_pool", side_effect=TDXConnectionError("连接失败")):
        r = client.post("/api/stock-pools/sync", json=req)
        body = r.json()
        assert body["code"] == 500
        assert "未启动或连接失败" in body["message"]


def test_tdx_pools_list_lock_timeout_message(client, db):
    """列表接口同样区分锁超时。"""
    import core.api.stock_pools as api
    from core.tq.utils import TDXLockTimeout
    with patch.object(api, "_svc_list_tdx_pools", side_effect=TDXLockTimeout("超时")):
        body = client.get("/api/stock-pools/tdx").json()
        assert body["code"] == 503
        assert "占用" in body["message"]
