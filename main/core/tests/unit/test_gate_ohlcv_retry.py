# -*- coding: utf-8 -*-
"""门控基准取数：通道忙 / 通道不可用 / 真无 K 线 三种原因必须分开（2026-12-10）。

原实现把取数失败一律翻译成「无 K 线，请确认该指数已在通达信中下载」：实测同一
时刻 ``/market-gate/status`` 能取到 550 根，用户却被指去下载数据。这里锁定新口径：
锁超时=通道占用（不重试）、连接抖动=退避重试一次、真空表才提示下载，且
``raise_gate_errors=True``（实盘）保持原样上抛。
"""
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from core.engine.market_gate import MarketGateUnavailableError
from core.services import backtest_service as bt
from core.tq.utils import TDXConnectionError, TDXLockTimeout


def _ohlcv(n=5):
    return pl.DataFrame({
        "datetime": [datetime(2026, 1, 1) + timedelta(days=i) for i in range(n)],
        "Open": [1.0] * n, "High": [1.0] * n, "Low": [1.0] * n,
        "Close": [1.0] * n, "Volume": [1.0] * n,
    })


START, END = date(2026, 1, 1), date(2026, 2, 1)


def test_lock_timeout_reports_channel_busy_not_missing_data(monkeypatch):
    def boom(*a, **kw):
        raise TDXLockTimeout("等待通达信锁超时（30.0s），TQ 通道正被其它任务占用")
    monkeypatch.setattr(bt, "build_gate_ohlcv", boom)

    with pytest.raises(MarketGateUnavailableError) as exc:
        bt._gate_ohlcv_with_retry("000001.SH", START, END, backoff=0)
    msg = str(exc.value)
    assert "通道正被其它任务占用" in msg
    assert "不是指数数据缺失" in msg
    assert "已下载" not in msg          # 不能把冲突说成数据缺失


def test_connection_error_retries_once_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TDXConnectionError("连接通达信失败")
        return _ohlcv()

    monkeypatch.setattr(bt, "build_gate_ohlcv", flaky)
    df = bt._gate_ohlcv_with_retry("000001.SH", START, END, backoff=0)
    assert calls["n"] == 2
    assert not df.is_empty()


def test_connection_error_twice_reports_channel_unavailable(monkeypatch):
    calls = {"n": 0}

    def boom(*a, **kw):
        calls["n"] += 1
        raise TDXConnectionError("连接通达信失败")

    monkeypatch.setattr(bt, "build_gate_ohlcv", boom)
    with pytest.raises(MarketGateUnavailableError) as exc:
        bt._gate_ohlcv_with_retry("000001.SH", START, END, backoff=0)
    assert calls["n"] == 2            # 只重试一次
    assert "通道不可用" in str(exc.value)


def test_empty_frame_still_hints_download(monkeypatch):
    """取数成功但无数据：这才是「需要下载/换基准」的原因，文案保持不变。"""
    monkeypatch.setattr(bt, "build_gate_ohlcv", lambda *a, **kw: pl.DataFrame())
    df = bt._gate_ohlcv_with_retry("000001.SH", START, END, backoff=0)
    assert df.is_empty()


def test_raise_gate_errors_passes_exception_through_without_retry(monkeypatch):
    """实盘/看板路径：异常原样上抛（上层按闸拒绝/超时/不可用分别处理），不重试。"""
    calls = {"n": 0}

    def boom(*a, **kw):
        calls["n"] += 1
        raise TDXLockTimeout("通道被占")

    monkeypatch.setattr(bt, "build_gate_ohlcv", boom)
    with pytest.raises(TDXLockTimeout):
        bt._gate_ohlcv_with_retry(
            "000001.SH", START, END, raise_gate_errors=True, backoff=0)
    assert calls["n"] == 1
