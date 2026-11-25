"""盘中取数链（快照优先、通达信本地末级）单元测试。

规范（2026-11-25）：判定用价取源顺序 =「自有库 → 盘中快照 → 通达信本地」。
本文件覆盖中间层 ``SnapshotFirstMinuteDispatcher``：

- 快照有数据 → 不问本地，来源标 ``snapshot``；
- 快照缺某票 → 该票用本地，来源标 ``tdx_local``，层级变化留一次事件；
- 快照恢复覆盖 → 留一次恢复事件；
- 任一源异常/为空都不得抛错、不得阻断；
- ``minute_health`` / ``synthesizer`` / ``source_chain`` 透传给下游；
- 外层自有库命中时来源标 ``store``，且不触达内层。
"""
from datetime import datetime

from core.engine.live.minute_chain import SnapshotFirstMinuteDispatcher
from core.services.minute_download.store_source import StoreFirstMinuteDispatcher

STOCK = "000001.SZ"
OTHER = "600000.SH"
NOW = datetime(2026, 11, 20, 10, 33, 31)


def _bar(hhmm, close=10.0):
    t = datetime(2026, 11, 20, *hhmm)
    return {
        "stime": t.strftime("%Y%m%d%H%M%S"),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 100,
    }


class _Snap:
    """快照合成适配器替身（``SnapshotQuoteDispatcher``）。"""

    supports_batch_quote = True
    bars_explicitly_completed = True

    def __init__(self, bars=None, error=False):
        self.bars = bars or {}
        self.error = error
        self.calls = []
        self.synth_marker = object()

    @property
    def synthesizer(self):
        return self.synth_marker

    def query_quotes_batch(self, codes, period="1m", count=10):
        self.calls.append((list(codes), period, count))
        if self.error:
            raise RuntimeError("snapshot down")
        return {c: [dict(b) for b in self.bars.get(c) or []] for c in codes}


class _Native:
    """通达信本地适配器替身（``NativeMinuteDispatcher``）。"""

    def __init__(self, bars=None, health=None):
        self.bars = bars or {}
        self.calls = []
        self.minute_health = health

    def query_quotes_batch(self, codes, period="1m", count=10):
        self.calls.append((list(codes), period, count))
        return {c: [dict(b) for b in self.bars.get(c) or []] for c in codes}


class _Health:
    def is_fallback(self, now=None):
        return False


def _chain(snap, native=None):
    events = []
    d = SnapshotFirstMinuteDispatcher(snap, native=native, clock=lambda: NOW)
    d.on_source_fallback = events.append
    return d, events


# --- 快照优先 ---

def test_snapshot_covers_all_and_native_not_called():
    snap = _Snap({STOCK: [_bar((10, 32)), _bar((10, 33))]})
    native = _Native({STOCK: [_bar((10, 33), 9.9)]})
    d, events = _chain(snap, native)

    out = d.query_quotes_batch([STOCK])

    assert [b["stime"] for b in out[STOCK]] == [
        "20261120103200", "20261120103300"]
    assert all(b["price_source"] == "snapshot" for b in out[STOCK])
    assert native.calls == []          # 快照有位 → 不问本地
    assert events == []


def test_missing_code_falls_back_to_tdx_local_and_emits_once():
    snap = _Snap({STOCK: [_bar((10, 33))]})
    native = _Native({OTHER: [_bar((10, 33), 8.8)]})
    d, events = _chain(snap, native)

    out = d.query_quotes_batch([STOCK, OTHER])

    assert out[STOCK][0]["price_source"] == "snapshot"
    assert out[OTHER][0]["price_source"] == "tdx_local"
    # 只问缺的那一只，不重复问快照已覆盖的票
    assert native.calls == [([OTHER], "1m", 10)]
    assert len(events) == 1
    assert events[0]["rule"] == "native_fallback"
    assert events[0]["gate"] == "minute_source"
    assert events[0]["sample"] == [OTHER]

    # 快照恢复覆盖 → 一次恢复事件，且不再问本地
    snap.bars[OTHER] = [_bar((10, 34), 8.9)]
    out = d.query_quotes_batch([STOCK, OTHER])
    assert out[OTHER][0]["price_source"] == "snapshot"
    assert events[-1]["rule"] == "snapshot_primary"
    assert len(events) == 2


def test_snapshot_error_degrades_to_native_without_raising():
    snap = _Snap(error=True)
    native = _Native({STOCK: [_bar((10, 33), 9.9)]})
    d, events = _chain(snap, native)

    out = d.query_quotes_batch([STOCK])

    assert out[STOCK][0]["price_source"] == "tdx_local"
    assert events[-1]["rule"] == "native_fallback"


def test_both_sources_empty_returns_empty_without_error():
    d, events = _chain(_Snap({}), _Native({}))

    out = d.query_quotes_batch([STOCK])

    assert out == {STOCK: []}
    assert events == []


def test_native_disabled_snapshot_empty_returns_empty():
    d, _events = _chain(_Snap({}), None)

    assert d.query_quotes_batch([STOCK]) == {STOCK: []}


# --- 透传 ---

def test_passthrough_health_synthesizer_and_chain():
    snap = _Snap({})
    health = _Health()
    native = _Native({}, health=health)
    d, _events = _chain(snap, native)

    assert d.minute_health is health
    assert d.synthesizer is snap.synth_marker
    assert d.source_chain == ("snapshot", "tdx_local")
    assert d.supports_batch_quote is True
    assert d.bars_explicitly_completed is True


# --- 外层自有库 ---

class _Store:
    path = ":memory:"

    def __init__(self, bars):
        self._bars = bars

    def recent_bars(self, code, period, count, with_meta=False):
        return [dict(b) for b in self._bars.get(code, [])][-count:]


def test_store_layer_is_first_and_skips_inner():
    store_bars = {
        STOCK: [
            {"stime": "20261120103300", "open": 10.1, "high": 10.1,
             "low": 10.1, "close": 10.1, "volume": 100,
             "updated_at": "2026-11-20T10:34:00"},
        ],
    }
    snap = _Snap({STOCK: [_bar((10, 33), 9.9)]})
    native = _Native({STOCK: [_bar((10, 33), 9.8)]})
    chain, _events = _chain(snap, native)
    d = StoreFirstMinuteDispatcher(
        chain, _Store(store_bars), clock=lambda: NOW)

    out = d.query_quotes_batch([STOCK])

    assert out[STOCK][0]["price_source"] == "store"
    assert snap.calls == []
    assert native.calls == []
    # 外层把自有库前置到完整优先级
    assert d.source_chain == ("store", "snapshot", "tdx_local")
    # 聚合兜底自动发现需经优先读层透传合成器
    assert d.synthesizer is snap.synth_marker
