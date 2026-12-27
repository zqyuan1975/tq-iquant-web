# -*- coding: utf-8 -*-
"""指增多指数类别 + ETF 目录 + 全收益行情缺失回退 + 类别校验。"""
from datetime import date

import pytest

from core.engine.index_enhancement import normalize_config
from core.engine.index_enhancement_catalog import (
    catalog, category_of_benchmark, extract_index_code, get_category,
    resolve_category_defaults, unsupported_categories,
)
from core.models import (
    BacktestRecord, IndexEnhancementConfig, PortfolioStrategy, StockPool,
)
from core.services import index_enhancement as svc


@pytest.fixture()
def db():
    from core.models import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    yield sessionmaker(bind=eng, expire_on_commit=False)()
    eng.dispose()


def test_catalog_covers_platform_indexes_with_verified_etfs():
    cats = catalog()
    codes = {c["index_code"] for c in cats}
    assert {"000905", "000300", "000852", "000510", "000016", "000688", "399006"} <= codes
    assert len(cats) >= 12
    assert len(unsupported_categories()) >= 8
    for c in cats:
        assert c["etfs"] and c["default_etf"] in {e["code"] for e in c["etfs"]}
        assert c["benchmark_index"].startswith(c["index_code"])
        assert all(e["corr"] >= 0.98 for e in c["etfs"])


def test_extract_index_code_and_reverse_lookup():
    assert extract_index_code("000905") == "000905"
    assert extract_index_code("000905.SH") == "000905"
    assert extract_index_code("H00905.CSI") == "000905"  # 全收益码归一
    assert get_category("H00905.CSI")["name"] == "中证500"
    assert get_category("000300.SH")["name"] == "沪深300"
    assert get_category("999999") is None
    assert category_of_benchmark("000852.SH")["index_code"] == "000852"
    assert category_of_benchmark("000000.SH", "510300.SH")["index_code"] == "000300"


def test_normalize_config_accepts_index_category_and_rejects_bad():
    patch, err = normalize_config(
        {"name": "沪深300指增", "portfolio_strategy_id": 1, "index_code": "000300"})
    assert err is None
    assert patch["benchmark_index"] == "000300.SH"
    assert patch["etf_code"] == "510300.SH"
    assert patch["total_return_index"] is None

    # 显式 ETF 覆盖类别默认
    patch2, err2 = normalize_config({
        "name": "自定义", "portfolio_strategy_id": 1,
        "index_code": "000300", "etf_code": "510310.SH"})
    assert err2 is None and patch2["etf_code"] == "510310.SH"

    for bad in ({"index_code": "999999"}, {"index_code": "bad"},
                {"etf_code": ""}, {"benchmark_index": "x"},
                {"total_return_index": "H00905"}):
        _, e = normalize_config(
            {"name": "x", "portfolio_strategy_id": 1, **bad})
        assert e is not None, bad


def test_presets_by_index_category(db):
    ps = PortfolioStrategy(name="卫星", stock_pool_id=1, initial_capital=10_000_000)
    db.add(ps)
    db.commit()

    c500 = svc.ensure_preset_configs(db, ps.id, "000905")
    assert len(c500) == 4
    assert c500[0]["name"].startswith("中证500指增")
    assert c500[0]["etf_code"] == "512500.SH"

    c300 = svc.ensure_preset_configs(db, ps.id, "000300")
    assert len(c300) == 4
    assert c300[0]["name"].startswith("沪深300指增")
    assert c300[0]["etf_code"] == "510300.SH"
    assert c300[0]["benchmark_index"] == "000300.SH"
    assert c300[0]["total_return_index"] is None

    with pytest.raises(ValueError):
        svc.ensure_preset_configs(db, ps.id, "999999")


def test_catalog_api_includes_pool_match(db):
    pool = StockPool(id=9001, code="000300", index_code="000300",
                     name="沪深300成分股", dynamic_membership=1, member_count=300)
    db.add(pool)
    db.commit()
    data = svc.index_catalog(db)
    c300 = next(c for c in data["categories"] if c["index_code"] == "000300")
    assert c300["pool"]["pool_id"] == 9001
    assert c300["pool"]["member_count"] == 300


def test_missing_total_return_index_falls_back_to_price_benchmark(db, monkeypatch):
    """H00905.CSI 在本地 vipdoc 无历史行情时透明回退价格指数并留痕。"""
    ps = PortfolioStrategy(name="卫星500", stock_pool_id=1, initial_capital=10_000_000)
    db.add(ps)
    db.commit()
    cfg, err = svc.create_config(db, {
        "name": "中证500指增", "portfolio_strategy_id": ps.id, "core_weight": 0.8})
    assert err is None
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="卫星", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 9), status="completed")
    db.add(rec)
    db.commit()
    ds = [date(2026, 1, 5) + __import__("datetime").timedelta(days=i) for i in range(5)]
    monkeypatch.setattr(svc, "run_backtest", lambda *a, **kw: {"record_id": rec.id})
    monkeypatch.setattr(svc, "get_record_detail", lambda *a, **kw: {
        "record": {"warnings": []},
        "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0}
                      for d in ds],
        "trades": [],
    })

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 for d in ds} for c in codes}
        closes = {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes}
        closes["000905.SH"] = {d: 5500.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {}  # 本地 vipdoc 实测为空
        return opens, closes

    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)
    result = svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1])
    assert result["status"] == "completed", result.get("error")
    m = result["metrics"]
    assert m["benchmark_index"] == "000905.SH"
    assert m["benchmark_caliber"] == "price"
    assert m["benchmark_fallback_reason"]
    assert any("全收益基准" in w for w in m["warnings"])
    assert "股息差" in m["caliber"]
    assert m["index_category"] == "000905"


def test_pool_mismatch_warning(db, monkeypatch):
    ps = PortfolioStrategy(name="卫星300", initial_capital=10_000_000, stock_pool_id=9002)
    pool = StockPool(id=9002, code="000905", index_code="000905",
                     name="中证500成分股", dynamic_membership=1, member_count=500)
    db.add_all([pool, ps])
    db.commit()
    cfg, err = svc.create_config(db, {
        "name": "中证500指增", "portfolio_strategy_id": ps.id})
    # 人为改主基准为沪深300，模拟选错指数类别
    cfg_row = db.get(IndexEnhancementConfig, cfg["id"])
    cfg_row.benchmark_index = "000300.SH"
    cfg_row.etf_code = "510300.SH"
    cfg_row.total_return_index = None
    db.commit()
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="卫星", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 9), status="completed")
    db.add(rec)
    db.commit()
    ds = [date(2026, 1, 5) + __import__("datetime").timedelta(days=i) for i in range(5)]
    monkeypatch.setattr(svc, "run_backtest", lambda *a, **kw: {"record_id": rec.id})
    monkeypatch.setattr(svc, "get_record_detail", lambda *a, **kw: {
        "record": {"warnings": []},
        "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0}
                      for d in ds],
        "trades": [],
    })
    monkeypatch.setattr(svc, "_fetch_market", lambda codes, s, e: (
        {c: {d: 10.0 for d in ds} for c in codes},
        {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes},
    ))
    result = svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1])
    assert result["status"] == "completed", result.get("error")
    assert any("不一致" in w for w in result["metrics"]["warnings"])
    assert result["metrics"]["index_category"] == "000300"
