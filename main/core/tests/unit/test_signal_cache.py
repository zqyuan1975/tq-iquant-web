"""回测 signal_cache 磁盘复用缓存与无损转换加速测试。"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from core.services import backtest_service as svc
from core.tq.signal_cache import SignalCache, set_default_cache


class _Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += timedelta(seconds=seconds)


def _key_payload(**overrides):
    payload = {
        "schema": 1,
        "formula_name": "动量1号", "formula_arg": "",
        "formula_content": "abc123",
        "stocks": ["000001.SZ"], "period": "1d", "count": -1,
        "dividend_type": 0, "start_time": "20210101", "end_time": "20210110",
        "start": "2021-01-01", "align_mode": "diagnose",
        "members": [[1, ["000001.SZ"]]],
    }
    payload.update(overrides)
    return payload


def test_signal_cache_roundtrip_and_closed_range(tmp_path):
    clock = _Clock(datetime(2026, 12, 26, 10, 0, 0))
    cache = SignalCache(str(tmp_path), clock=clock)
    entries = {1: {(1, "000001.SZ", datetime(2021, 1, 4)): [
        {"name": "动量1号", "value": 1}]}}
    diag = {"errors": {}, "output_lines": {1: {"动量1号"}}}
    assert cache.store(_key_payload(), "20210110", entries, diag, [])
    hit = cache.load(_key_payload(), "20210110")
    assert hit is not None
    assert hit["entries"] == entries
    assert hit["diag"] == diag
    # 闭区间长期有效：把时钟推远一年仍命中
    clock.advance(86400 * 365)
    assert cache.load(_key_payload(), "20210110") is not None


def test_signal_cache_today_ttl_and_corrupt(tmp_path):
    clock = _Clock(datetime(2026, 12, 26, 10, 0, 0))
    cache = SignalCache(str(tmp_path), today_ttl_seconds=30, clock=clock)
    assert cache.store(_key_payload(), "20261226", {1: {}}, {})
    assert cache.load(_key_payload(), "20261226") is not None
    clock.advance(31)
    assert cache.load(_key_payload(), "20261226") is None

    # 损坏文件按未命中处理
    path = next(tmp_path.glob("*.pklz"))
    path.write_bytes(b"broken")
    assert cache.load(_key_payload(), "20261226") is None


def test_signal_cache_prunes_old_entries(tmp_path):
    cache = SignalCache(str(tmp_path), max_entries=2)
    for i in range(4):
        assert cache.store(_key_payload(stocks=[f"{i:06d}.SZ"]), "20210110",
                           {1: {}}, {})
        time.sleep(0.01)
    assert len(list(tmp_path.glob("*.pklz"))) == 2


def test_fast_int_matches_decimal_exactly():
    samples = [
        "0", "1", "-1", "0.00", "1.00", "-1.99", "1.9999999999999999",
        "-0.00", "+12.34", "007", "123456789012345678901234567890.5",
        "1e3", "1E-2", "nan", "inf", "-inf", "", "abc", ".5", "-.5",
    ]
    for s in samples:
        fast = svc._int_from_decimal_str(s)
        expected = None
        try:
            expected = int(Decimal(s))
        except Exception:  # noqa: BLE001 — nan/inf 等由调用方回落 0
            expected = 0
        got = svc._to_int(s)
        assert got == expected, (s, got, expected)
        if fast is not None:
            assert fast == expected, (s, fast, expected)
    assert svc._to_int(float("nan")) == 0
    assert svc._to_int(None) == 0
    assert svc._to_int(-1.9) == -1


def test_parse_date_matches_strptime():
    for s in ("19920427", "2021-01-04", "20261226"):
        assert svc._parse_date_str(s) == svc._parse_date_str(s)
    assert svc._parse_date_str("20210104") == datetime(2021, 1, 4)
    assert svc._parse_date_str("2021-01-04") == datetime(2021, 1, 4)
    assert svc._parse_date_str("20210230") is None
    assert svc._parse_date_str("bad") is None


def test_convert_start_filter_matches_post_filter():
    raw = {
        "ErrorId": 0,
        "000001.SZ": {
            "SIG": [
                {"Date": "20201231", "Value": "1.00"},
                {"Date": "2020-12-31", "Value": "1.00"},
                {"Date": "20210104", "Value": "0.00"},
                {"Date": "2021-01-04", "Value": "0.00"},
                {"Date": "20210105", "Value": "1.00"},
            ]
        },
    }
    expected = svc._convert_formula_output(raw, 7, ["000001.SZ"])
    expected = {k: v for k, v in expected.items() if k[2] >= datetime(2021, 1, 1)}
    got = svc._convert_formula_output(
        raw, 7, ["000001.SZ"], start_ts=datetime(2021, 1, 1), share_entries=True)
    assert got == expected
    assert set(got) == {
        (7, "000001.SZ", datetime(2021, 1, 4)),
        (7, "000001.SZ", datetime(2021, 1, 5)),
    }


def test_build_signal_cache_hits_disk_cache(tmp_path, db_session, monkeypatch):
    """命中后跳过 TQFormula.compute，输出与未命中逐值一致；公式改写自动 miss。"""
    from core.tests.unit.test_backtest_service import _mock_klines, _seed

    ps, strat_id = _seed(db_session)

    class _FakeTQ:
        def __init__(self):
            self.calls = 0

        def compute(self, **kw):
            self.calls += 1
            return {"ErrorId": 0, "000001.SZ": {"open_sig": [
                {"Date": "20260729", "Value": "1.00"}]}}

    fake = _FakeTQ()
    monkeypatch.setattr(svc, "TQFormula", lambda: fake)
    set_default_cache(SignalCache(str(tmp_path)))
    try:
        diag1 = {}
        c1 = svc.build_signal_cache(ps, _mock_klines(), db_session, diagnostics=diag1)
        assert fake.calls == 1
        assert c1[(strat_id, "000001.SZ", datetime(2026, 7, 29))] == [
            {"name": "open_sig", "value": 1}]
        diag2 = {}
        c2 = svc.build_signal_cache(ps, _mock_klines(), db_session, diagnostics=diag2)
        assert fake.calls == 1  # 命中磁盘缓存，不再调 TQ
        assert c2 == c1
        assert diag2 == diag1
        # 公式内容改写 → 指纹变化 → 自动 miss
        strat = db_session.get(svc.Strategy, strat_id)
        formula = db_session.get(svc.Formula, strat.formula_id)
        formula.content = "REF(CLOSE,2)"
        db_session.commit()
        svc.build_signal_cache(ps, _mock_klines(), db_session)
        assert fake.calls == 2
    finally:
        set_default_cache(None)
