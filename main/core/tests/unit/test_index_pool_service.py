"""指数成分股池：种子幂等、一次扫描批量落库、失败不污染旧数据。"""
from contextlib import nullcontext

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import Base, StockPool, StockPoolSnapshot, StockPoolStock
from core.services import index_pool_service as svc
from core.services.index_pool_providers import INDEX_POOLS, ProviderError


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    s = session()
    yield s
    s.close()


def _fake_fetch(codes=None):
    """模拟一次扫描返回多个池的成分（每池 2 只）。"""
    selected = [m for m in INDEX_POOLS if codes is None or m["index_code"] in codes]

    def fetch(arg=None):
        fetch.calls += 1
        return {
            m["index_code"]: [
                {"stock_code": "600000.SH", "stock_name": "浦发银行", "sample_date": "2026-12-10"},
                {"stock_code": "000001.SZ", "stock_name": "平安银行", "sample_date": "2026-12-10"},
            ] for m in selected
        }
    fetch.calls = 0
    return fetch


def test_ensure_index_pools_seeds_19_and_is_idempotent(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    n = len(INDEX_POOLS)
    svc.ensure_index_pools(db)
    first = db.query(StockPool).filter_by(source="tq_index").count()
    assert first == n == 19, "11 宽基 + 8 国证风格"
    svc.ensure_index_pools(db)
    assert db.query(StockPool).filter_by(source="tq_index").count() == n


def test_list_index_pools_keeps_definition_order(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    rows = svc.list_index_pools(db)
    assert [r["index_code"] for r in rows] == [m["index_code"] for m in INDEX_POOLS]
    assert rows[0]["block_name"] == "沪深300"
    assert all(r["stock_count"] == 0 for r in rows)  # 未同步前为空
    cats = {r["index_code"]: r["category"] for r in rows}
    assert cats["000300"] == "broad" and cats["399370"] == "guozheng"


def test_sync_fetches_once_for_all_pools(db, monkeypatch):
    fake = _fake_fetch()
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", fake)
    result = svc.sync_index_pools(db)
    n = len(INDEX_POOLS)
    assert fake.calls == 1, "19 个池必须共用一轮全市场扫描，不能每个池扫一遍"
    assert len(result) == n
    assert all(r["stock_count"] == 2 for r in result)
    assert db.query(StockPoolStock).count() == n * 2
    assert db.query(StockPoolSnapshot).count() == n


def test_sync_resync_same_day_overwrites_snapshot(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    svc.sync_index_pools(db)
    svc.sync_index_pools(db)
    assert db.query(StockPoolSnapshot).count() == len(INDEX_POOLS)  # 同日不重复插快照
    assert db.query(StockPoolStock).count() == len(INDEX_POOLS) * 2


def test_sync_failure_keeps_old_members(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    svc.sync_index_pools(db)
    before = db.query(StockPoolStock).count()

    def boom(arg=None):
        raise ProviderError("TQ 断线")
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", boom)
    with pytest.raises(ProviderError):
        svc.sync_index_pools(db)
    assert db.query(StockPoolStock).count() == before, "抓取失败不得清空旧成分"


def test_provider_aborts_partial_scan_on_any_relation_error(monkeypatch):
    """单票 relation 失败必须整批失败，不能把缺失票误判为指数调出。"""
    from core.services import index_pool_providers as providers
    from core.tq import utils as tq_utils

    class FakeTQ:
        def get_stock_list(self, market="5"):
            return ["600000.SH", "000001.SZ"]

        def get_relation(self, code):
            if code == "000001.SZ":
                raise RuntimeError("relation timeout")
            return [{"BlockType": "指数", "BlockName": "沪深300"}]

    monkeypatch.setattr(tq_utils, "get_tq", lambda: FakeTQ())
    monkeypatch.setattr(tq_utils, "get_tdx_lock", lambda timeout=30: nullcontext())
    with pytest.raises(ProviderError, match="000001.SZ.*本次同步已中止"):
        providers.fetch_tq_index_constituents(["000300"])


def test_get_index_pool_stocks(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    svc.sync_index_pools(db)
    pool = db.query(StockPool).filter_by(source="tq_index").first()
    rows = svc.get_index_pool_stocks(db, pool.id)
    assert [r["stock_code"] for r in rows] == ["000001.SZ", "600000.SH"]
    tdx = StockPool(code="TDX1", name="通达信池")
    db.add(tdx)
    db.commit()
    with pytest.raises(LookupError):
        svc.get_index_pool_stocks(db, tdx.id)
