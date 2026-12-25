"""优先读层批量能力转述（回归：``StoreFirstMinuteDispatcher`` 谎报批量行情）。

缺陷（实测日志）：包装层把 ``supports_batch_quote`` 硬写成 ``True``，而 QMT 内层是
``HttpBridgeDispatcher``（没有 ``query_quotes_batch``）→ BarPoller 走批量分支 →
``AttributeError`` → 一条「批量行情不可用…回退逐只」告警，每会话必撞一次。

覆盖：
- 内层无批量方法 → 包装层声明不支持、且不抛异常（逐只委托）；
- 内层有批量方法且声明支持 → 包装层代理生效，结果照旧经过 store 优先/新鲜度闸；
- 运行时批量异常 → 仍回退逐只（兜底保留），告警只记一次；
- 批量家族方法（``*_batch``）透传。
"""
import logging
from datetime import datetime

import pytest

from core.engine.bar_poller import BarPoller
from core.services.minute_download.store import MinuteStore
from core.services.minute_download.store_source import StoreFirstMinuteDispatcher

NOW = datetime(2026, 11, 20, 10, 10, 20)


def _bar(hh, mm, close=10.0, volume=100):
    return {
        "stime": "20261120%02d%02d00" % (hh, mm),
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "amount": 1000.0,
    }


class _PerCodeInner:
    """QMT ``HttpBridgeDispatcher`` 同形：只有逐只 ``query_quote``，无批量方法。

    ``per_code`` 为每 code 的响应队列（每次 query_quote 弹一条）。
    """

    def __init__(self, per_code=None):
        self.quote_calls = []
        self._per_code = {c: list(seq) for c, seq in (per_code or {}).items()}

    def query_quote(self, code, period="1m", count=10):
        self.quote_calls.append((code, period, count))
        seq = self._per_code.get(code) or []
        return list(seq.pop(0)) if seq else []


class _BatchInner:
    """支持批量的内层（TdxTq / 快照 / 本地链同形）。"""

    supports_batch_quote = True

    def __init__(self, batch_bars=None, per_code=None, batch_error=None):
        self.batch_calls = []
        self.quote_calls = []
        self._batch_bars = batch_bars or {}
        self._per_code = {c: list(seq) for c, seq in (per_code or {}).items()}
        self._batch_error = batch_error

    def query_quotes_batch(self, codes, period="1m", count=10):
        self.batch_calls.append((list(codes), period, count))
        if self._batch_error is not None:
            raise self._batch_error
        return {c: list(self._batch_bars.get(c, [])) for c in codes}

    def query_quote(self, code, period="1m", count=10):
        self.quote_calls.append((code, period, count))
        seq = self._per_code.get(code) or []
        return list(seq.pop(0)) if seq else []


def _store(tmp_path, name="minute.sqlite3"):
    return MinuteStore(tmp_path / name)


# ---------------------------------------------------------------------------
# 能力声明
# ---------------------------------------------------------------------------

def test_no_batch_inner_declares_unsupported_and_never_raises(tmp_path):
    """内层无 query_quotes_batch → 声明不支持；逐只委托不抛 AttributeError。"""
    inner = _PerCodeInner({"600000": [[_bar(10, 9)], [_bar(10, 10)]]})
    dispatcher = StoreFirstMinuteDispatcher(
        inner, _store(tmp_path), clock=lambda: NOW)

    assert dispatcher.supports_batch_quote is False

    assert [b["stime"] for b in dispatcher.query_quote("600000")] == [
        "20261120100900"]
    assert dispatcher.query_quotes_batch(["600000"], "1m", 3)["600000"][0][
        "stime"] == "20261120101000"
    assert inner.quote_calls == [
        ("600000", "1m", 10), ("600000", "1m", 3)]


def test_inner_flag_false_keeps_wrapper_unsupported(tmp_path):
    """内层有批量方法但声明不支持 → 包装层仍如实报不支持。"""

    class _Silent(_BatchInner):
        supports_batch_quote = False

    dispatcher = StoreFirstMinuteDispatcher(
        _Silent(), _store(tmp_path), clock=lambda: NOW)

    assert dispatcher.supports_batch_quote is False


def test_batch_inner_is_proxied_through_store_gate(tmp_path):
    """内层支持批量 → 代理生效：新票走 store，落后票交给内层批量。"""
    store = _store(tmp_path)
    store.upsert_bars("600000", "1m", [_bar(10, 8), _bar(10, 9), _bar(10, 10)])
    inner = _BatchInner({"000001": [_bar(10, 9, 18.5)]})
    dispatcher = StoreFirstMinuteDispatcher(inner, store, clock=lambda: NOW)

    assert dispatcher.supports_batch_quote is True
    out = dispatcher.query_quotes_batch(["600000", "000001"], "1m", 3)

    # store 命中的那票带 price_source=store，且根数/标签由存储层决定
    assert [b["stime"] for b in out["600000"]] == [
        "20261120100800", "20261120100900", "20261120101000"]
    assert out["600000"][-1]["price_source"] == "store"
    # store 未覆盖的票整批委托内层（不逐只拆开）
    assert [b["stime"] for b in out["000001"]] == ["20261120100900"]
    assert "price_source" not in out["000001"][0]
    assert inner.batch_calls == [(["000001"], "1m", 3)]


def test_batch_family_methods_are_proxied(tmp_path):
    """内层实现的其它 ``*_batch`` 方法同样代理下去；内层没有则照常 AttributeError。"""

    class _SnapInner(_BatchInner):
        def query_snapshots_batch(self, codes, period="1m", count=10):
            return {"codes": list(codes), "period": period, "count": count}

    dispatcher = StoreFirstMinuteDispatcher(
        _SnapInner(), _store(tmp_path), clock=lambda: NOW)
    assert dispatcher.query_snapshots_batch(["600000"], "1m", 5) == {
        "codes": ["600000"], "period": "1m", "count": 5}

    plain = StoreFirstMinuteDispatcher(
        _PerCodeInner(), _store(tmp_path, "other.sqlite3"), clock=lambda: NOW)
    with pytest.raises(AttributeError):
        plain.query_snapshots_batch(["600000"])


# ---------------------------------------------------------------------------
# BarPoller 端到端
# ---------------------------------------------------------------------------

def test_bar_poller_goes_per_code_without_batch_warning(tmp_path, caplog):
    """内层无批量 → BarPoller 直接逐只，不再产生那次异常与告警。"""
    inner = _PerCodeInner({"600000.SH": [
        [_bar(10, 8, 9.31), _bar(10, 9, 9.32)],
        [_bar(10, 8, 9.31), _bar(10, 9, 9.32), _bar(10, 10, 9.40)],
    ]})
    dispatcher = StoreFirstMinuteDispatcher(inner, _store(tmp_path))
    poller = BarPoller(dispatcher, ["600000.SH"], period="1m", count=10)
    fired = []
    poller.on_bar = lambda bar: fired.append(bar)

    with caplog.at_level(logging.WARNING, logger="core.engine.bar_poller"):
        poller.poll()                       # 基线
        result = poller.poll()              # 10:09 退居第二 → 触发

    assert dispatcher.supports_batch_quote is False
    # 包装层不再谎报「每根都已闭合」：内层最后一根（10:10）仍在形成中，
    # 按相对变化规则不参与判定，只有退居第二的 10:09 触发。
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 9)]
    assert fired == result
    assert [c[0] for c in inner.quote_calls] == ["600000.SH", "600000.SH"]
    assert not [r for r in caplog.records if "批量行情不可用" in r.getMessage()]


def test_runtime_batch_failure_still_falls_back_per_code(tmp_path, caplog):
    """真出现运行时批量失败仍回退逐只（兜底保留），告警只记一次。"""
    inner = _BatchInner(
        per_code={"600000.SH": [
            [_bar(10, 8, 9.31), _bar(10, 9, 9.32)],
            [_bar(10, 8, 9.31), _bar(10, 9, 9.32), _bar(10, 10, 9.40)],
        ]},
        batch_error=RuntimeError("batch boom"),
    )
    dispatcher = StoreFirstMinuteDispatcher(inner, _store(tmp_path))
    poller = BarPoller(dispatcher, ["600000.SH"], period="1m", count=10)
    fired = []
    poller.on_bar = lambda bar: fired.append(bar)

    with caplog.at_level(logging.WARNING, logger="core.engine.bar_poller"):
        poller.poll()
        result = poller.poll()

    # 内层未声明整批闭合 → 10:10（forming）不判定，10:09 触发
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 9)]
    assert len(fired) == 1
    # 批量先试（每轮一次），失败后逐只补齐
    assert len(inner.batch_calls) == 2
    assert [c[0] for c in inner.quote_calls] == ["600000.SH", "600000.SH"]
    warns = [r for r in caplog.records
             if r.levelno == logging.WARNING and "批量行情不可用" in r.getMessage()]
    assert len(warns) == 1
