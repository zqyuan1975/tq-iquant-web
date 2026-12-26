"""TQFormula.compute 原始输出磁盘缓存 + 二分重试可观测（TDD）。

背景：回测公式计算占历史回测总耗时 87%，且改资金/仓位/风控参数重跑时
同一 (公式, 周期, 股票集合, 时间区间) 每次都全量重算。本测试锁定：
- 只缓存显式时间区间的成功原始返回；实盘/试算（无时间区间）绝不缓存；
- 缓存键覆盖全部计算参数与股票集合（顺序无关），闭区间长期有效、含当日 TTL；
- 缓存文件损坏/写失败只降级重算，绝不中断回测；
- 空返回 / ErrorId=19 二分重试次数与耗时可观测。
"""
import logging
import os
import time
from datetime import datetime

import pytest

from core.tq.formula import TQFormula
from core.tq.formula_cache import FormulaCache


def _patch_run(monkeypatch, side_effect=None):
    """替换 _run_formula，按调用入参生成最小可用原始返回。"""
    calls = []

    def fake_run(self, formula_name, formula_arg, stocks, period, count,
                 dividend_type, start_time="", end_time="",
                 return_count=-1, return_date=True):
        calls.append({
            "formula_name": formula_name, "formula_arg": formula_arg,
            "stocks": list(stocks), "period": period, "count": count,
            "dividend_type": dividend_type, "start_time": start_time,
            "end_time": end_time, "return_count": return_count,
            "return_date": return_date,
        })
        if side_effect is not None:
            return side_effect(self, calls, list(stocks))
        return {"ErrorId": "0", **{
            code: {"sig": [{"Date": "20261201", "Value": 1.0}]}
            for code in stocks
        }}

    monkeypatch.setattr(TQFormula, "_run_formula", fake_run)
    return calls


@pytest.fixture
def cache_dir(tmp_path):
    return str(tmp_path / "formula_cache")


@pytest.fixture
def formula(cache_dir, monkeypatch):
    """禁用真实 TQ 通道锁，缓存锚到 tmp_path。"""
    monkeypatch.setattr("core.tq.formula.get_tdx_lock", lambda *a, **kw: _NoopLock())
    return TQFormula(cache=FormulaCache(cache_dir, today_ttl_seconds=1.0))


class _NoopLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_PARAMS = dict(
    formula_name="创懿动量模型", formula_arg="",
    period="1d", count=-1, dividend_type=0,
    start_time="20250101", end_time="20251231",
)


def test_compute_reuses_raw_result_on_identical_args(formula, monkeypatch):
    """同参数第二次 compute 直接命中磁盘缓存，不再调用 TQ DLL。"""
    calls = _patch_run(monkeypatch)
    codes = ["000001.SZ", "000002.SZ", "600000.SH"]

    first = formula.compute(stocks=codes, **_PARAMS)
    second = formula.compute(stocks=codes, **_PARAMS)

    assert first == second
    assert len(calls) == 1  # 仅一次 50 只分片调用
    assert first["ErrorId"] == "0"


def test_compute_cache_key_covers_all_params(formula, monkeypatch):
    """任一影响公式输出的参数变化都必须 miss（不复用旧结果）。"""
    calls = _patch_run(monkeypatch)
    codes = ["000001.SZ", "000002.SZ"]
    formula.compute(stocks=codes, **_PARAMS)
    assert len(calls) == 1

    for change in (
        {"formula_name": "别的公式"},
        {"formula_arg": "N=10"},
        {"period": "1w"},
        {"count": 100},
        {"dividend_type": 2},
        {"start_time": "20250102"},
        {"end_time": "20251230"},
        {"return_count": 10},
        {"return_date": False},
        {"stocks": ["000001.SZ", "000003.SZ"]},
    ):
        kw = {**_PARAMS, **change}
        formula.compute(stocks=kw.pop("stocks", codes), **kw)
    assert len(calls) == 11  # 初始 1 + 参数变化 10，全部 miss


def test_compute_cache_ignores_stock_order(formula, monkeypatch):
    """股票集合相同但顺序不同 → 同一缓存键命中（dict 返回与顺序无关）。"""
    calls = _patch_run(monkeypatch)
    formula.compute(stocks=["000001.SZ", "000002.SZ"], **_PARAMS)
    raw = formula.compute(stocks=["000002.SZ", "000001.SZ"], **_PARAMS)
    assert len(calls) == 1
    assert set(raw) == {"ErrorId", "000001.SZ", "000002.SZ"}


def test_compute_without_time_range_never_caches(formula, monkeypatch):
    """实盘/API 试算不传 start_time/end_time：每次都走 TQ，不写也不读缓存。"""
    calls = _patch_run(monkeypatch)
    kw = {k: v for k, v in _PARAMS.items() if k not in ("start_time", "end_time")}
    for _ in range(2):
        formula.compute(stocks=["000001.SZ"], **kw)
    assert len(calls) == 2


def test_cache_closed_range_never_expires(cache_dir, monkeypatch):
    """闭区间（end < 今天）长期有效；含当日区间超过 TTL 后失效重算。"""
    calls = _patch_run(monkeypatch)
    monkeypatch.setattr("core.tq.formula.get_tdx_lock", lambda *a, **kw: _NoopLock())
    base = datetime.now().replace(microsecond=0)
    clock = [base]
    f = TQFormula(cache=FormulaCache(cache_dir, today_ttl_seconds=0.5,
                                     clock=lambda: clock[0]))
    today = base.strftime("%Y%m%d")
    closed = {**_PARAMS, "end_time": "20251230"}
    live_day = {**_PARAMS, "end_time": today}
    f.compute(stocks=["000001.SZ"], **closed)
    f.compute(stocks=["000001.SZ"], **live_day)
    assert len(calls) == 2

    # 时间前进 1s：闭区间仍命中，含当日区间 TTL 过期 → 重算
    clock[0] = base.replace(second=base.second + 1)
    f.compute(stocks=["000001.SZ"], **closed)
    f.compute(stocks=["000001.SZ"], **live_day)
    assert len(calls) == 3  # 仅含当日过期重算 1 次


def test_error_result_is_not_cached(formula, monkeypatch):
    """ErrorId != 0 的结果不落盘，下次仍重新请求 TQ。"""
    def err_run(self, calls, stocks):
        return {"ErrorId": "1", "Error": "temporary"}

    calls = _patch_run(monkeypatch, err_run)
    first = formula.compute(stocks=["000001.SZ"], **_PARAMS)
    second = formula.compute(stocks=["000001.SZ"], **_PARAMS)
    assert str(first["ErrorId"]) != "0" and "temporary" in str(first["Error"])
    assert str(second["ErrorId"]) != "0" and "temporary" in str(second["Error"])
    assert len(calls) == 2


def test_corrupted_cache_file_falls_back_to_tq(formula, monkeypatch, cache_dir):
    """缓存文件损坏 / 反序列化失败 → 告警并按未命中重算，不抛异常。"""
    calls = _patch_run(monkeypatch)
    first = formula.compute(stocks=["000001.SZ"], **_PARAMS)
    assert len(calls) == 1
    for name in os.listdir(cache_dir):
        with open(os.path.join(cache_dir, name), "wb") as fp:
            fp.write(b"not-a-valid-cache")
    again = formula.compute(stocks=["000001.SZ"], **_PARAMS)
    assert again == first
    assert len(calls) == 2


def test_cache_write_failure_does_not_break_compute(tmp_path, monkeypatch):
    """缓存写失败（目录不可写）只告警，compute 正常返回。"""
    monkeypatch.setattr("core.tq.formula.get_tdx_lock", lambda *a, **kw: _NoopLock())
    calls = _patch_run(monkeypatch)

    class _BrokenCache(FormulaCache):
        def store(self, *a, **kw):
            raise OSError("disk full")

    f = TQFormula(cache=_BrokenCache(str(tmp_path / "cache")))
    raw = f.compute(stocks=["000001.SZ"], **_PARAMS)
    assert raw["ErrorId"] == "0"
    assert len(calls) == 1


def test_split_retry_stats_and_logging(formula, monkeypatch, caplog):
    """空返回 / ErrorId=19 的二分次数、DLL 调用数与耗时写入 INFO 日志。"""
    def flaky(self, calls, stocks):
        if len(calls) == 1:
            return {}  # 首批空返回 → 二分
        if len(calls) == 2:
            return {"ErrorId": "19", "Error": "too much"}  # 左半 19 → 再二分
        return {"ErrorId": "0", **{code: {"sig": []} for code in stocks}}

    _patch_run(monkeypatch, flaky)
    codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"]
    with caplog.at_level(logging.INFO, logger="core.tq.formula"):
        raw = formula.compute(stocks=codes, **_PARAMS)

    assert raw["ErrorId"] == "0"
    assert set(raw) == {"ErrorId", *codes}
    msgs = [r.message for r in caplog.records if "TQFormula.compute" in r.message]
    assert msgs, "expected INFO summary log"
    msg = msgs[-1]
    for token in ("calls=", "empty_retry=", "err19_retry=", "elapsed="):
        assert token in msg
    assert "empty_retry=1" in msg
    assert "err19_retry=1" in msg


def test_cache_stats_logged_on_hit(formula, monkeypatch, caplog):
    """命中缓存时汇总日志给出 cache=hit，便于核算节省的 DLL 调用。"""
    _patch_run(monkeypatch)
    formula.compute(stocks=["000001.SZ"], **_PARAMS)
    with caplog.at_level(logging.INFO, logger="core.tq.formula"):
        formula.compute(stocks=["000001.SZ"], **_PARAMS)
    msgs = [r.message for r in caplog.records if "TQFormula.compute" in r.message]
    assert msgs and "cache=hit" in msgs[-1]


def test_cache_roundtrip_preserves_tq_raw_types(cache_dir):
    """TQ 原始返回的 Decimal / NaN / 嵌套结构经压缩 pickle 后逐项保真。"""
    from decimal import Decimal
    c = FormulaCache(cache_dir)
    raw = {
        "ErrorId": "0",
        "000001.SZ": {
            "开仓信号": [{"Date": "20261201", "Value": Decimal("1.0")},
                        {"Date": "20261202", "Value": float("nan")}],
            "平仓信号": [{"Date": "20261201", "Value": 0.0}],
        },
    }
    args = ("创懿动量模型", "", ["000001.SZ"], "1d", -1, 0,
            "20250101", "20251230", -1, True)
    assert c.store(raw, *args) is True
    loaded = c.load(*args)
    assert loaded["000001.SZ"]["开仓信号"][0]["Value"] == Decimal("1.0")
    assert isinstance(loaded["000001.SZ"]["开仓信号"][0]["Value"], Decimal)
    assert loaded["000001.SZ"]["开仓信号"][1]["Value"] != loaded["000001.SZ"]["开仓信号"][1]["Value"]
    assert loaded["000001.SZ"]["平仓信号"] == [{"Date": "20261201", "Value": 0.0}]


def test_formula_cache_prunes_old_entries(cache_dir):
    """超过 max_entries 时按 mtime 淘汰最旧条目，避免磁盘无限膨胀。"""
    from pathlib import Path
    c = FormulaCache(cache_dir, max_entries=3)
    for i in range(5):
        c.store({"ErrorId": "0", "000001.SZ": {"sig": [{"Date": "20261201", "Value": i}]}},
                "F", "", ["000001.SZ"], "1d", -1, 0,
                "20250101", f"2025123{i}", -1, True)
        # 人为拉开 mtime 便于稳定淘汰顺序
        newest = max(Path(cache_dir).glob("*.pklz"), key=lambda p: p.stat().st_mtime)
        ts = 1_700_000_000 + i
        os.utime(newest, (ts, ts))
    files = [n for n in os.listdir(cache_dir) if n.endswith(".pklz")]
    assert len(files) <= 3
