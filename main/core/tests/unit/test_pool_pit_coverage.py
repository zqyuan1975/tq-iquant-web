"""PIT 覆盖查询：与引擎 build_pool_timeline 同源、双查询维度、建议起点与软提示。"""
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.db import get_db
from core.main import app
from core.models import (
    Base, PortfolioPool, PortfolioStrategy, StockPool, StockPoolMembership,
)
from core.services.backtest_service import build_pool_timeline
from core.services.pool_pit_coverage import pool_pit_coverage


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


def _seed(db):
    p1 = StockPool(id=1, code="000905", name="中证500成分股", source="tq_index")
    p2 = StockPool(id=2, code="000300", name="沪深300成分股", source="tq_index")
    db.add_all([p1, p2])
    ps = PortfolioStrategy(id=10, name="测试组合", stock_pool_id=1, pool_pit_enabled=True)
    db.add(ps)
    db.add(PortfolioPool(portfolio_id=10, pool_id=1))
    db.add_all([
        StockPoolMembership(pool_id=1, stock_code="000001.SZ", effective_from=date(2014, 3, 31),
                            quality="month_end_snapshot", source="backfill"),
        StockPoolMembership(pool_id=2, stock_code="600000.SH", effective_from=date(2005, 4, 29),
                            quality="pit_complete", source="backfill"),
    ])
    db.commit()
    return ps


def test_portfolio_coverage_matches_engine_timeline(db):
    ps = _seed(db)
    out = pool_pit_coverage(db, portfolio_strategy_id=10)
    engine_tl = build_pool_timeline(db, ps)
    assert out["coverage_from"] == engine_tl.coverage_from.isoformat() == "2014-03-31"
    assert out["pit_enabled"] is True
    assert out["quality"] == "month_end_snapshot"
    assert out["recommended_start"] == "2014-04-30"  # +1 个月缓冲
    assert out["buffer_days"] == 30
    assert [p["pool_id"] for p in out["pools"]] == [1]

    uncovered = pool_pit_coverage(db, portfolio_strategy_id=10, start_date=date(2021, 1, 1))
    assert uncovered["uncovered"] is False
    early = pool_pit_coverage(db, portfolio_strategy_id=10, start_date=date(2013, 1, 1))
    assert early["uncovered"] is True


def test_pool_ids_union_and_missing_data(db):
    _seed(db)
    out = pool_pit_coverage(db, pool_ids=[1, 2])
    assert out["pool_ids"] == [1, 2]
    assert out["coverage_from"] == "2005-04-29"  # 并集取最早
    # 与 build_pool_pit_snapshot 同源：各 1 期并列时取更不确定的口径
    assert out["quality"] == "month_end_snapshot"
    assert out["quality_counts"] == {"month_end_snapshot": 1, "complete": 1}
    assert out["recommended_start"] == "2005-05-29"
    assert len(out["pools"]) == 2

    empty = pool_pit_coverage(db, pool_ids=[999])
    assert empty["data_ready"] is False
    assert empty["recommended_start"] is None
    assert empty["interval_count"] == 0


def test_pit_disabled_still_reports_reference_coverage(db):
    _seed(db)
    ps = db.query(PortfolioStrategy).filter_by(id=10).one()
    ps.pool_pit_enabled = False
    db.commit()
    out = pool_pit_coverage(db, portfolio_strategy_id=10)
    assert out["pit_enabled"] is False
    assert out["coverage_from"] == "2014-03-31"
    assert "未启用" in out["note"]


def test_api_endpoint(client, db):
    _seed(db)
    r = client.get("/api/stock-pools/pit-coverage", params={"portfolio_strategy_id": 10})
    assert r.status_code == 200
    assert r.json()["code"] == 0
    assert r.json()["data"]["coverage_from"] == "2014-03-31"

    r = client.get("/api/stock-pools/pit-coverage", params={"pool_ids": "1,2", "start_date": "2020-01-01"})
    assert r.status_code == 200
    assert r.json()["data"]["uncovered"] is False

    # 短路径别名与长路径同源同参
    alias = client.get("/api/pools/pit-coverage", params={"pool_ids": "1,2"})
    assert alias.status_code == 200 and alias.json()["data"] == r.json()["data"]

    # 统一响应格式：HTTP 200 + body.code 非 0 表示错误
    assert client.get("/api/pools/pit-coverage").json()["code"] == 400
    assert client.get("/api/stock-pools/pit-coverage").json()["code"] == 400
    assert client.get("/api/stock-pools/pit-coverage", params={"pool_ids": "1,abc"}).json()["code"] == 400
    assert client.get("/api/stock-pools/pit-coverage", params={"portfolio_strategy_id": 999}).json()["code"] == 404
