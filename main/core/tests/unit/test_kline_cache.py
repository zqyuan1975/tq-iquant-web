"""J6：回测 K 线全序列增量 parquet 缓存单测（2026-12-26 重构）。

锁定「按 (code, period, dividend) 存全序列、区间按需切片」：
- 不同区间 / 不同预热窗口复用同一份全序列文件，不再全 miss；
- 增量合并保留旧历史行、同 dt 新值覆盖；
- 含当日 TTL / 闭区间长期有效 / 部分缺失整体回退 / 损坏降级等不变。
"""
import os
from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest

from core.tq.kline_cache import FIELDS, KlineCache

_NOW = datetime(2026, 11, 18, 15, 30)


def _raw(codes, timestamps, values):
    """构造 TQ 原始结构：{field: DataFrame(index=时间戳, columns=代码)}。"""
    idx = pd.to_datetime(timestamps)
    return {
        field: pd.DataFrame(
            {code: values[field] for code in codes}, index=idx)
        for field in FIELDS
    }


def _sample_raw():
    return _raw(
        ["600000.SH", "000001.SZ"],
        ["2026-11-16 00:00:00", "2026-11-17 00:00:00"],
        {
            "Open": [Decimal("10.10"), Decimal("10.20")],
            "High": [Decimal("10.50"), Decimal("10.60")],
            "Low": [Decimal("9.90"), Decimal("10.00")],
            "Close": [Decimal("10.30"), float("nan")],
            "Volume": ["1000", "2000"],
            "Amount": ["1030000", "2060000"],
        },
    )


def _cache(tmp_path, *, ttl=300):
    return KlineCache(str(tmp_path), today_ttl_seconds=ttl, clock=lambda: _NOW)


def test_store_then_load_roundtrip(tmp_path):
    cache = _cache(tmp_path)
    raw = _sample_raw()
    cache.store_period(raw, ["600000.SH"], "1d", "20261101", "20261118", "front")

    loaded = cache.load_period(
        ["600000.SH"], "1d", "20261101", "20261118", "front")
    assert loaded is not None
    assert set(loaded) == set(FIELDS)
    assert list(loaded["Close"].columns) == ["600000.SH"]
    assert [str(v) for v in loaded["Close"]["600000.SH"].tolist()] == ["10.30", "nan"]
    assert [str(v) for v in loaded["Volume"]["600000.SH"].tolist()] == ["1000", "2000"]
    assert loaded["Close"].index[0] == pd.Timestamp("2026-11-16")


def test_different_range_and_warmup_reuse_same_full_series(tmp_path):
    """改查询区间/预热窗口不再全 miss：同一全序列文件按需切片。"""
    cache = _cache(tmp_path)
    cache.store_period(_sample_raw(), ["600000.SH"], "1d",
                       "20261101", "20261118", "front")
    path = cache._path("600000.SH", "1d", "front")
    assert path.is_file()

    only_17 = cache.load_period(
        ["600000.SH"], "1d", "20261117", "20261118", "front")
    assert only_17 is not None
    assert list(only_17["Close"].index) == [pd.Timestamp("2026-11-17")]
    assert path.is_file()  # 未新建第二个文件


def test_incremental_merge_keeps_history_and_overwrites_same_dt(tmp_path):
    """新区间增量合并：旧历史行保留，同 dt 以新取数覆盖。"""
    cache = _cache(tmp_path)
    cache.store_period(_sample_raw(), ["600000.SH"], "1d",
                       "20261101", "20261118", "front")
    new_raw = _raw(["600000.SH"], ["2026-11-17 00:00:00", "2026-11-18 00:00:00"],
                   {"Open": [Decimal("11.00"), Decimal("12.00")],
                    "High": [Decimal("11.50"), Decimal("12.50")],
                    "Low": [Decimal("10.50"), Decimal("11.50")],
                    "Close": [Decimal("11.20"), Decimal("12.20")],
                    "Volume": ["3000", "4000"],
                    "Amount": ["3360000", "4880000"]})
    cache.store_period(new_raw, ["600000.SH"], "1d",
                       "20261117", "20261118", "front")

    loaded = cache.load_period(
        ["600000.SH"], "1d", "20261101", "20261118", "front")
    assert loaded is not None
    assert len(loaded["Close"]) == 3
    assert [str(v) for v in loaded["Close"]["600000.SH"].tolist()] == [
        "10.30", "11.20", "12.20"]
    assert [str(v) for v in loaded["Volume"]["600000.SH"].tolist()] == [
        "1000", "3000", "4000"]


def test_unaligned_stock_timelines_are_reindexed(tmp_path):
    """不同股票时间轴不一致（停牌/上市晚）→ 向量化 reindex 补齐 NaN。"""
    cache = _cache(tmp_path)
    early = _raw(["600000.SH"], ["2026-11-16 00:00:00", "2026-11-17 00:00:00"],
                 {f: [1.0, 2.0] for f in FIELDS})
    late = _raw(["000001.SZ"], ["2026-11-17 00:00:00"],
                {f: [9.0] for f in FIELDS})
    cache.store_period(early, ["600000.SH"], "1d", "20261101", "20261118", "front")
    cache.store_period(late, ["000001.SZ"], "1d", "20261101", "20261118", "front")

    loaded = cache.load_period(
        ["600000.SH", "000001.SZ"], "1d", "20261101", "20261118", "front")
    assert loaded is not None
    assert len(loaded["Close"]) == 2
    assert str(loaded["Close"].loc["2026-11-16", "000001.SZ"]) == "nan"
    assert str(loaded["Close"].loc["2026-11-17", "000001.SZ"]) == "9.0"


def test_closed_interval_never_expires(tmp_path):
    cache = _cache(tmp_path, ttl=1)
    cache.store_period(_sample_raw(), ["600000.SH"], "1d",
                       "20261101", "20261117", "front")
    path = cache._path("600000.SH", "1d", "front")
    os.utime(path, (0, 0))  # 极旧 mtime
    assert cache.load_period(
        ["600000.SH"], "1d", "20261101", "20261117", "front") is not None


def test_today_range_expires_by_ttl(tmp_path):
    cache = _cache(tmp_path, ttl=300)
    cache.store_period(_sample_raw(), ["600000.SH"], "1d",
                       "20260101", "20261118", "front")
    path = cache._path("600000.SH", "1d", "front")
    assert cache.load_period(
        ["600000.SH"], "1d", "20260101", "20261118", "front") is not None
    os.utime(path, (0, 0))
    assert cache.load_period(
        ["600000.SH"], "1d", "20260101", "20261118", "front") is None


def test_partial_stocks_is_miss(tmp_path):
    cache = _cache(tmp_path)
    cache.store_period(_sample_raw(), ["600000.SH"], "1d",
                       "20261101", "20261118", "front")
    assert cache.load_period(
        ["600000.SH", "000001.SZ"], "1d", "20261101", "20261118", "front") is None


def test_corrupted_file_falls_back(tmp_path):
    cache = _cache(tmp_path)
    cache.store_period(_sample_raw(), ["600000.SH"], "1d",
                       "20261101", "20261118", "front")
    path = cache._path("600000.SH", "1d", "front")
    path.write_bytes(b"not parquet")
    assert cache.load_period(
        ["600000.SH"], "1d", "20261101", "20261118", "front") is None


def test_dividend_and_period_are_part_of_key(tmp_path):
    cache = _cache(tmp_path)
    raw = _sample_raw()
    cache.store_period(raw, ["600000.SH"], "1d", "20261101", "20261118", "front")
    assert cache.load_period(
        ["600000.SH"], "1d", "20261101", "20261118", "back") is None
    assert cache.load_period(
        ["600000.SH"], "5m", "20261101", "20261118", "front") is None


def test_from_config_read_through_disabled_but_resume_on_by_default(tmp_path):
    """默认关闭读穿透、开启断点续跑检查点；两项全关才返回 None。"""
    c = KlineCache.from_config({})
    assert isinstance(c, KlineCache)
    assert c.read_through_enabled is False
    assert c.resume_enabled is True
    assert KlineCache.from_config(
        {"backtest": {"kline_cache": {
            "enabled": False, "resume_enabled": False}}}) is None


def test_from_config_enabled(tmp_path):
    cache = KlineCache.from_config({
        "backtest": {"kline_cache": {
            "enabled": True, "dir": str(tmp_path), "today_ttl_seconds": 60}},
    })
    assert isinstance(cache, KlineCache)
    assert cache.today_ttl_seconds == pytest.approx(60.0)


def test_load_period_partial_returns_cached_subset_and_missing(tmp_path):
    """断点续跑：按股票粒度返回已落盘部分与待补清单，不再一缺全 miss。"""
    cache = _cache(tmp_path)
    raw = _sample_raw()
    cache.store_period(raw, ["600000.SH"], "1d", "20261101", "20261118", "front")

    loaded, missing = cache.load_period_partial(
        ["600000.SH", "000001.SZ", "600036.SH"], "1d",
        "20261101", "20261118", "front")
    assert list(loaded["Close"].columns) == ["600000.SH"]
    assert missing == ["000001.SZ", "600036.SH"]


def test_store_period_skips_all_blank_column(tmp_path):
    """通道残缺返回的全 NaN 空壳列不入缓存，避免污染续跑。"""
    cache = _cache(tmp_path)
    raw = _sample_raw()
    blank = {f: df.copy() for f, df in raw.items()}
    for f in FIELDS:
        blank[f]["000001.SZ"] = float("nan")
    cache.store_period(blank, ["000001.SZ"], "1d", "20261101", "20261118", "front")
    assert not cache._path("000001.SZ", "1d", "front").exists()
    _, missing = cache.load_period_partial(
        ["000001.SZ"], "1d", "20261101", "20261118", "front")
    assert missing == ["000001.SZ"]


def test_default_cache_singleton_and_reset(tmp_path):
    from core.tq import kline_cache as kc
    c = _cache(tmp_path)
    kc.set_default_cache(c)
    assert kc.default_cache() is c
    kc.set_default_cache(None)
    assert kc.default_cache() is None
