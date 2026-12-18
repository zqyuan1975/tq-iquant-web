# -*- coding: utf-8 -*-
"""组合多股票池 API：创建/编辑/校验/列表回显（2026-12-17）。"""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.main import app
from core.db import get_db
from core.models import Base, Formula, PortfolioStrategy, StockPool, StockPoolStock
from core.services.portfolio_pool_service import portfolio_pool_ids_by_id


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, Session
    app.dependency_overrides.clear()


def _seed(db):
    for pid in (1, 2, 3):
        db.add(StockPool(id=pid, code=f"P{pid}", name=f"池{pid}"))
    db.add(Formula(id=1, name="F1", content="REF(CLOSE,1)"))
    db.flush()
    db.add(StockPoolStock(pool_id=1, stock_code="000001.SZ"))
    db.add(StockPoolStock(pool_id=2, stock_code="000002.SZ"))
    db.commit()
    db.close()


def _payload(**kw):
    base = {
        "name": "MULTI", "stock_pool_id": 1, "initial_capital": 100000,
        "max_drawdown": 0.2, "daily_loss_limit": 0.05, "max_holdings": 10,
        "trading_session": "full", "status": "active",
        "strategies": [
            {"name": "S1", "formula_id": 1, "period": "1d", "role": "independent",
             "capital_ratio": 0.6, "max_positions": 5},
        ],
    }
    base.update(kw)
    return base


def test_create_with_multiple_pools(client):
    c, Session = client
    _seed(Session())
    body = c.post("/api/portfolios", json=_payload(stock_pool_ids=[1, 2, 3])).json()
    assert body["code"] == 0, body
    data = body["data"]
    assert data["stock_pool_ids"] == [1, 2, 3]
    assert data["stock_pool_id"] == 1  # 主池=第一项
    with Session() as db:
        assert portfolio_pool_ids_by_id(db, data["id"]) == [1, 2, 3]


def test_create_primary_moved_to_front(client):
    c, Session = client
    _seed(Session())
    body = c.post("/api/portfolios", json=_payload(
        stock_pool_id=2, stock_pool_ids=[1, 2])).json()
    assert body["code"] == 0, body
    assert body["data"]["stock_pool_ids"] == [2, 1]
    assert body["data"]["stock_pool_id"] == 2


def test_legacy_create_without_field_keeps_single_pool(client):
    c, Session = client
    _seed(Session())
    body = c.post("/api/portfolios", json=_payload()).json()
    assert body["code"] == 0, body
    assert body["data"]["stock_pool_ids"] == [1]
    with Session() as db:
        assert db.query(PortfolioStrategy).get(body["data"]["id"]).stock_pool_id == 1


def test_create_rejects_missing_pool(client):
    c, Session = client
    _seed(Session())
    body = c.post("/api/portfolios", json=_payload(stock_pool_ids=[1, 999])).json()
    assert body["code"] == 400
    assert "999" in body["message"]


def test_update_replaces_pool_set(client):
    c, Session = client
    _seed(Session())
    created = c.post("/api/portfolios", json=_payload(stock_pool_ids=[1, 2])).json()["data"]
    # 前端提交时 stock_pool_id 恒等于 stock_pool_ids[0]（主池）
    updated = c.put(f"/api/portfolios/{created['id']}", json=_payload(
        name="MULTI2", stock_pool_id=3, stock_pool_ids=[3, 1])).json()
    assert updated["code"] == 0, updated
    assert updated["data"]["stock_pool_ids"] == [3, 1]
    assert updated["data"]["stock_pool_id"] == 3
    with Session() as db:
        assert portfolio_pool_ids_by_id(db, created["id"]) == [3, 1]


def test_list_reflects_multi_pool(client):
    c, Session = client
    _seed(Session())
    c.post("/api/portfolios", json=_payload(stock_pool_ids=[1, 2, 3]))
    items = c.get("/api/portfolios").json()["data"]
    assert any(item["stock_pool_ids"] == [1, 2, 3] for item in items)
