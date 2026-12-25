"""日线批量取数（DailyCloser._fetch_1d_bars，2026-12-25）。

背景：1780 只逐只 ``query_quote(period="1d")`` 单轮 452s（每只一次加锁 + DLL
调用）。现在优先 ``query_quotes_batch``（100 只/片、片间放锁），任一片失败则该片
回退逐只（逐只语义与旧实现逐字一致），并把「批量/逐只」只数记进
``last_fetch_stats``。
"""
from datetime import date, datetime
from types import SimpleNamespace

from core.engine.http_bridge_dispatcher import BridgeUnavailableError
from core.engine.live.daily_closer import _DAILY_BARS_BATCH_SIZE, DailyCloser

_TODAY = date(2026, 12, 25)
_NOW = datetime(2026, 12, 25, 16, 5)


def _row():
    return {
        "stime": "20261225", "open": "9.0", "high": "9.3",
        "low": "8.9", "close": "9.1", "volume": "100000",
    }


class _Cal:
    def is_trading_day(self, d):
        return True

    def is_last_trading_day_of_week(self, d):
        return False

    def is_last_trading_day_of_month(self, d):
        return False


class _BatchDisp:
    """批量/逐只都走 fake：``fail_chunks`` 指定第几片批量返回空（模拟批量失败）。"""

    supports_batch_quote = True

    def __init__(self, fail_chunks=(), raise_offline=False):
        self.batch_calls = []
        self.per_code_calls = []
        self._fail = set(fail_chunks)
        self._raise_offline = raise_offline

    def query_quotes_batch(self, codes, period="1d", count=10):
        idx = len(self.batch_calls)
        self.batch_calls.append(list(codes))
        if self._raise_offline:
            raise BridgeUnavailableError("bridge down")
        if idx in self._fail:
            return {}
        return {c: [_row()] for c in codes}

    def query_quote(self, code, period="1d", count=10):
        self.per_code_calls.append(code)
        return [_row()]


class _SingleDisp:
    """不支持批量的通道（QMT/ths）：只实现逐只。"""

    def __init__(self):
        self.per_code_calls = []

    def query_quote(self, code, period="1d", count=10):
        self.per_code_calls.append(code)
        return [_row()]


class _MD:
    def __init__(self, codes):
        self._bar_poller = SimpleNamespace(stock_codes=list(codes))
        self._period_count = {"1d": 10}
        self._formula_count = 10

    def _sort_and_cap(self, bars, count):
        return bars


def _codes(n):
    return ["%06d.SZ" % (i + 1) for i in range(n)]


def _mk_closer(disp, codes):
    ctx = SimpleNamespace(
        session_id=1,
        portfolios=[],
        db_session_factory=None,
        dispatcher=disp,
        code_period_count={},
        clock=lambda: _NOW,
        stop_requested=lambda: False,
    )
    offline = []
    closer = DailyCloser(
        ctx=ctx,
        market_data=_MD(codes),
        breaker=None,
        orders=None,
        on_bar=lambda *a, **k: None,
        calendar_provider=lambda: _Cal(),
        emit=lambda *a, **k: None,
        set_bridge_offline=lambda: offline.append(1),
    )
    return closer, offline


def test_batch_success_fetches_all_codes_in_chunks():
    codes = _codes(_DAILY_BARS_BATCH_SIZE + 50)
    disp = _BatchDisp()
    closer, offline = _mk_closer(disp, codes)

    out = closer._fetch_1d_bars()

    assert len(out) == len(codes)
    assert len(disp.batch_calls) == 2          # 100 + 50，两片
    assert [len(c) for c in disp.batch_calls] == [_DAILY_BARS_BATCH_SIZE, 50]
    assert disp.per_code_calls == []           # 批量成功 → 零逐只请求
    assert offline == []
    assert closer.last_fetch_stats == {
        "codes": len(codes), "batch": len(codes), "single": 0,
        "chunks_failed": 0, "fetched": len(codes),
    }


def test_failed_chunk_falls_back_to_per_code_only_for_that_chunk():
    """任一片失败 → 该片回退逐只；成功片不重复逐只取。"""
    codes = _codes(_DAILY_BARS_BATCH_SIZE + 50)
    disp = _BatchDisp(fail_chunks=(1,))
    closer, _ = _mk_closer(disp, codes)

    out = closer._fetch_1d_bars()

    assert len(out) == len(codes)
    assert disp.per_code_calls == codes[_DAILY_BARS_BATCH_SIZE:]  # 只回退第二片
    stats = closer.last_fetch_stats
    assert stats["batch"] == _DAILY_BARS_BATCH_SIZE
    assert stats["single"] == 50
    assert stats["chunks_failed"] == 1


def test_channel_without_batch_support_uses_per_code_path():
    codes = _codes(5)
    disp = _SingleDisp()
    closer, _ = _mk_closer(disp, codes)

    out = closer._fetch_1d_bars()

    assert sorted(out) == sorted(codes)
    assert disp.per_code_calls == codes
    assert closer.last_fetch_stats["batch"] == 0
    assert closer.last_fetch_stats["single"] == len(codes)


def test_bridge_offline_on_batch_marks_offline_and_returns_empty():
    """批量取数遇桥离线 → 标记离线 + 整轮返回空（与旧逐只语义一致）。"""
    codes = _codes(5)
    disp = _BatchDisp(raise_offline=True)
    closer, offline = _mk_closer(disp, codes)

    assert closer._fetch_1d_bars() == {}
    assert offline == [1]
    assert disp.per_code_calls == []           # 不再逐只重试（桥已离线）


def test_limited_codes_only_fetch_those_codes():
    """``codes`` 限定（14:50 收盘复核）时只取这批代码。"""
    disp = _BatchDisp()
    closer, _ = _mk_closer(disp, _codes(3))
    picked = ["000001.SZ", "600000.SH"]

    out = closer._fetch_1d_bars(codes=picked)

    assert sorted(out) == sorted(picked)
    assert disp.batch_calls == [picked]
