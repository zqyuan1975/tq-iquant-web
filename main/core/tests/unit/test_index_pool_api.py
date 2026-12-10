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


def test_index_pools_list_seeded(client, db):
    resp = client.get("/api/stock-pools/index")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert len(body["data"]) == 19  # 11 宽基 + 8 国证风格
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
    resp = client.post("/api/stock-pools/index/sync", json={"codes": ["000300"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"][0]["stock_count"] == 1
    assert mock_fetch.call_count == 1
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    assert db.query(StockPoolStock).filter_by(pool_id=pool.id).count() == 1


@patch("core.services.index_pool_service.fetch_tq_index_constituents")
def test_index_sync_failure_returns_error_and_keeps_data(mock_fetch, client, db):
    mock_fetch.return_value = {
        "000300": [{"stock_code": "600000.SH", "stock_name": "浦发银行",
                    "sample_date": "2026-12-10"}],
    }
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
