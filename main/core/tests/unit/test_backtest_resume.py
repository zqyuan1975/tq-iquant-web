"""回测取数层断点续跑单测（2026-12-26）。

锁定三层行为：
- get_history_raw 每成功一个「股票分片 × 周期 × 时间段」单元即增量落盘检查点；
  中途 TdxFetchTimeout 不丢已取到的股票；
- build_klines 读穿透开启时按股票粒度复用缓存、只补缺失股票；
- 超时后只针对剩余缺失补取一次，再失败则降级为部分结果交 0.9 完整性闸。
"""
from datetime import date, datetime

import pandas as pd
import pytest

from core.tq import data as data_mod
from core.tq import kline_cache as kc
from core.tq.kline_cache import FIELDS, KlineCache
from core.tq.utils import TdxFetchTimeout
from core.services import backtest_service as svc

_TS = ["2026-11-16 00:00:00", "2026-11-17 00:00:00", "2026-11-18 00:00:00"]
_NOW = datetime(2026, 11, 18, 15, 30)


def _raw(codes, value=10.0):
    idx = pd.to_datetime(_TS)
    return {
        field: pd.DataFrame(
            {c: [value + i for i in range(len(_TS))] for c in codes},
            index=idx)
        for field in FIELDS
    }


@pytest.fixture
def resume_cache(tmp_path, monkeypatch):
    cache = KlineCache(str(tmp_path), today_ttl_seconds=300,
                       clock=lambda: _NOW,
                       read_through_enabled=False, resume_enabled=True)
    kc.set_default_cache(cache)
    monkeypatch.setattr(data_mod, "gate_config",
                        lambda: {"enabled": True, "p2_chunk_size": 2})
    yield cache
    kc.set_default_cache(None)


def _patch_build_context(monkeypatch):
    monkeypatch.setattr(svc, "live_tq_occupancy_reason", lambda: None)
    monkeypatch.setattr(svc, "_strategy_periods", lambda ps, db: ["1d"])
    monkeypatch.setattr(svc, "_portfolio_strategies", lambda ps, db: [])
    monkeypatch.setattr(svc, "warmup_counts_by_period", lambda ps, db: {})
    monkeypatch.setattr(svc, "_warn_warmup_shortfall",
                        lambda *a, **kw: None)
    monkeypatch.setattr(svc, "_record_kline_ledger",
                        lambda *a, **kw: None)


def test_get_history_raw_checkpoints_each_unit_before_timeout(resume_cache, monkeypatch):
    """前两片已落盘检查点，第三片超时不丢已取到的数据。"""
    stocks = [f"60000{i}.SH" for i in range(6)]
    calls = []

    def fake_load(self, part, periods, start, end, dividend_type, count):
        calls.append(list(part))
        if len(calls) > 2:
            raise TdxFetchTimeout("P2 行情分片超时")
        return {"1d": _raw(part)}

    monkeypatch.setattr(data_mod.TQData, "_load_history_raw", fake_load)
    with pytest.raises(TdxFetchTimeout):
        data_mod.TQData().get_history_raw(
            stocks, ["1d"], start="20261101", end="20261118",
            priority="P2")

    assert calls == [stocks[:2], stocks[2:4], stocks[4:6]]
    for code in stocks[:4]:
        assert resume_cache._path(code, "1d", "none").is_file()
    for code in stocks[4:]:
        assert not resume_cache._path(code, "1d", "none").exists()


def test_build_klines_reads_cached_subset_and_fetches_only_missing(
        resume_cache, monkeypatch):
    """读穿透开启：已缓存股票直接切片复用，TQ 只补剩余缺失股票。"""
    resume_cache.read_through_enabled = True
    stocks = [f"60000{i}.SH" for i in range(4)]
    resume_cache.store_period(_raw(stocks[:2]), stocks[:2], "1d",
                              "20261101", "20261118", "none")
    _patch_build_context(monkeypatch)
    calls = []

    def fake_get(self, stocks=None, periods=None, start="", end="",
                 dividend_type="", count=-1):
        calls.append(list(stocks))
        return {"1d": _raw(stocks)}

    monkeypatch.setattr(data_mod.TQData, "get_history_raw", fake_get)
    result = svc.build_klines(
        None, date(2026, 11, 16), date(2026, 11, 18),
        pool_codes=stocks)
    assert calls == [stocks[2:]]
    assert set(result) == set(stocks)


def test_build_klines_timeout_retries_only_missing_then_degrades(
        resume_cache, monkeypatch, caplog):
    """超时 → 从检查点重建已取股票 → 只补剩余；再失败降级交 0.9 闸。"""
    stocks = [f"60000{i}.SH" for i in range(4)]
    # 模拟上一次运行已落盘前 2 只检查点
    resume_cache.store_period(_raw(stocks[:2]), stocks[:2], "1d",
                              "20261101", "20261118", "none")
    _patch_build_context(monkeypatch)
    calls = []

    def fake_get(self, stocks=None, periods=None, start="", end="",
                 dividend_type="", count=-1):
        calls.append(list(stocks))
        raise TdxFetchTimeout("P2 行情分片超时")

    monkeypatch.setattr(data_mod.TQData, "get_history_raw", fake_get)
    result = svc.build_klines(
        None, date(2026, 11, 16), date(2026, 11, 18),
        pool_codes=stocks)
    assert calls == [stocks, stocks[2:]]  # 首次全量，超时后仅补缺失
    assert set(result) == set(stocks[:2])  # 已落盘检查点保住，交完整性闸裁定
    assert any("断点续跑" in r.getMessage() for r in caplog.records)


def test_build_klines_without_cache_rethrows_timeout(monkeypatch):
    """续跑检查点关闭时保持既有行为：超时直接上抛，不静默降级。"""
    kc.set_default_cache(None)
    _patch_build_context(monkeypatch)

    def fake_get(self, **kw):
        raise TdxFetchTimeout("P2 行情分片超时")

    monkeypatch.setattr(data_mod.TQData, "get_history_raw", fake_get)
    with pytest.raises(TdxFetchTimeout):
        svc.build_klines(
            None, date(2026, 11, 16), date(2026, 11, 18),
            pool_codes=["600000.SH"])
