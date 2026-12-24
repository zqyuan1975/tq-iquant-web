# -*- coding: utf-8 -*-
"""指数缓存键命名空间：全收益（H00905.CSI）不得与同号价格指数（000905）共键。

背景（2026-12-24）：``norm_code("H00905.CSI")`` 返回 ``000905``，配合缓存名
``A_{norm_code}_day.json`` / ``INDEX_{norm_code}_day.json``，全收益序列会被
写进价格指数缓存文件，后续读到的人当价格指数用。
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from core.chan import chan_index_cache as ic


class _StubTQ:
    """按请求符号返回各自收盘序列（全收益 7000 起、价格指数 6000 起）。"""

    def __init__(self):
        self.symbols = []

    def get_history_raw(self, stocks, periods, start="", end="",
                        dividend_type="front", count=-1):
        sym = stocks[0]
        self.symbols.append(sym)
        base = 7000.0 if sym.upper().startswith("H") else 6000.0
        idx = pd.to_datetime(["2026-12-21", "2026-12-22", "2026-12-23"])
        df = pd.DataFrame({sym: [base, base + 10.0, base + 20.0]}, index=idx)
        return {"1d": {n: df.copy() for n in
                       ("Open", "High", "Low", "Close", "Volume", "Amount")}}


def test_total_return_and_price_index_hit_their_own_cache(tmp_path, monkeypatch):
    """全收益代码与同号价格指数代码各自命中各自的缓存文件（互不覆盖）。"""
    monkeypatch.setattr(ic, "CACHE_DIR", str(tmp_path))
    stub = _StubTQ()
    monkeypatch.setattr("core.tq.data.TQData", lambda: stub)

    tr = ic.ensure_index_day("H00905.CSI", start="2026-12-21", end="2026-12-23")
    px = ic.ensure_index_day("000905", start="2026-12-21", end="2026-12-23")

    assert tr["ok"] is True and px["ok"] is True
    assert sorted(p.name for p in tmp_path.glob("*.json")) == [
        "INDEX_000905_day.json", "INDEX_H000905_day.json"]
    assert tr["path"].endswith("INDEX_H000905_day.json")
    assert px["path"].endswith("INDEX_000905_day.json")
    # TQ 符号各自保留：全收益取 H00905.CSI，价格指数取 000905.SH
    assert stub.symbols == ["H00905.CSI", "000905.SH"]
    assert ic._read("H00905.CSI")["rows"][0]["close"] == pytest.approx(7000.0)
    assert ic._read("000905")["rows"][0]["close"] == pytest.approx(6000.0)


def test_legacy_shared_cache_file_not_silently_reused(tmp_path, monkeypatch):
    """历史串用文件（全收益数据落在 000905 键上）按未命中处理，重取而不沿用。"""
    monkeypatch.setattr(ic, "CACHE_DIR", str(tmp_path))
    (tmp_path / "INDEX_000905_day.json").write_text(json.dumps({
        "code": "000905", "symbol": "H00905.CSI", "period": "day",
        "market": "INDEX", "rows": [{"date": "2026-12-21", "close": 7000.0}],
    }), encoding="utf-8")
    assert ic._read("000905") == {}
    # 全收益在自己的键（H000905）上，也不会读到该文件
    assert ic._read("H00905.CSI") == {}


def test_price_index_day_cache_not_read_as_total_return(tmp_path, monkeypatch):
    """``A_{norm_code}_day.json`` 读路径同样按命名空间隔离：全收益不读价格指数缓存。"""
    from core.chan import chan_universe_service as uni

    monkeypatch.setattr(uni, "_cache_dir", lambda: tmp_path)
    (tmp_path / "A_000905_day.json").write_text(
        json.dumps({"rows": [{"date": "2026-12-21"}]}), encoding="utf-8")
    assert uni.cached_last_date("000905") == "2026-12-21"
    assert uni.cached_last_date("H00905.CSI") == ""
