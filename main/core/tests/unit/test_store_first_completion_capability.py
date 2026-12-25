"""优先读层「逐根闭合」能力转述（回归：包装层硬写 ``bars_explicitly_completed=True``）。

缺陷（2026-12-25）：包装层把 ``bars_explicitly_completed`` 硬写成 ``True``，而内层
QMT 掘金桥（``HttpBridgeDispatcher``）/ 通达信 TQ 返回窗口的**最后一根很可能仍在
形成中**。被谎报成「整批已闭合」后，BarPoller 把这根未闭合 bar 当已闭合，直接用
未收盘的部分数据驱动公式信号与风控判定。

覆盖：
- 内层未声明 → 包装层 False；未闭合最后一根不参与判定，但仍随事件透传、也仍可
  作为「最新价」取到（提交价刷新走 ``query_quote`` 末根 close）；
- 该 bar 真正闭合（退居第二）后照常触发——不丢数据；
- 内层声明 True（快照合成链）→ 与改动前逐字一致（最新一根立即触发）；
- 自有库路径逐根标 ``bar_closed``：整批声明为 False 时最新闭合根也不晚一根
  （收盘最后一根不会永远触发不到）。
"""
from datetime import datetime
from decimal import Decimal

from core.engine.bar_poller import BAR_CLOSED_FLAG, BarPoller
from core.services.minute_download.store import MinuteStore
from core.services.minute_download.store_source import StoreFirstMinuteDispatcher

STOCK = "600000.SH"


def _bar(hh, mm, close=10.0, volume=100):
    return {
        "stime": "20261120%02d%02d00" % (hh, mm),
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "amount": 1000.0,
    }


class _PerCodeInner:
    """QMT 桥 / TQ 同形：只有逐只 ``query_quote``，窗口最后一根是 forming bar。

    ``per_code`` 每 code 一组「逐轮返回的窗口」；取完后**停在最后一条**（同轮
    之外的取价路径——提交价刷新——仍能拿到最新价）。
    """

    def __init__(self, per_code=None):
        self.quote_calls = []
        self._per_code = {c: [list(w) for w in seq]
                          for c, seq in (per_code or {}).items()}
        self._idx = {c: 0 for c in self._per_code}

    def query_quote(self, code, period="1m", count=10):
        self.quote_calls.append((code, period, count))
        seq = self._per_code.get(code) or []
        if not seq:
            return []
        i = self._idx.get(code, 0)
        window = seq[min(i, len(seq) - 1)]
        self._idx[code] = i + 1
        return list(window)


class _DeclaredClosedInner(_PerCodeInner):
    """声明「窗口内每根都已闭合」的内层（SnapshotQuoteDispatcher 同形）。"""

    bars_explicitly_completed = True


def _store(tmp_path, name="minute.sqlite3"):
    return MinuteStore(tmp_path / name)


# ---------------------------------------------------------------------------
# 能力声明
# ---------------------------------------------------------------------------

def test_inner_without_declaration_transcribes_false(tmp_path):
    """内层没有该属性 → 包装层必须 False（旧实现硬写 True）。"""
    dispatcher = StoreFirstMinuteDispatcher(
        _PerCodeInner(), _store(tmp_path),
        clock=lambda: datetime(2026, 11, 20, 10, 10))
    assert dispatcher.bars_explicitly_completed is False


def test_inner_declaration_is_transcribed_true(tmp_path):
    """内层声明整批已闭合（快照合成链）→ 包装层如实转述 True。"""
    dispatcher = StoreFirstMinuteDispatcher(
        _DeclaredClosedInner(), _store(tmp_path),
        clock=lambda: datetime(2026, 11, 20, 10, 10))
    assert dispatcher.bars_explicitly_completed is True


# ---------------------------------------------------------------------------
# 内层未声明：forming bar 不判定，但保留为最新价来源
# ---------------------------------------------------------------------------

def _windows():
    """四轮窗口：每轮最后一根都是「本轮新出现、仍在形成中」的 bar。"""
    return {STOCK: [
        [_bar(10, 7, 9.30), _bar(10, 8, 9.31)],
        [_bar(10, 7, 9.30), _bar(10, 8, 9.31), _bar(10, 9, 9.32)],
        [_bar(10, 8, 9.31), _bar(10, 9, 9.32), _bar(10, 10, 9.40)],
        [_bar(10, 9, 9.32), _bar(10, 10, 9.40), _bar(10, 11, 9.50)],
    ]}


def test_forming_last_bar_never_drives_judgement(tmp_path):
    inner = _PerCodeInner(_windows())
    dispatcher = StoreFirstMinuteDispatcher(
        inner, _store(tmp_path), clock=lambda: datetime(2026, 11, 20, 10, 11))
    poller = BarPoller(dispatcher, [STOCK], period="1m", count=10)
    fired = []
    poller.on_bar = lambda bar: fired.append(bar)

    poller.poll()                        # 基线：最新 10:08 未闭合 → 水位 10:07
    assert fired == []
    assert poller.last_completed_stime == datetime(2026, 11, 20, 10, 7)

    result = poller.poll()               # 10:09 出现 → 10:08 闭合触发
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 8)]

    result = poller.poll()               # 10:10 仍在形成中 → 只触发 10:09
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 9)]
    assert poller.last_completed_stime == datetime(2026, 11, 20, 10, 9)
    # 未闭合那根仍随本轮事件透传（不参与判定，但没被丢掉）
    assert fired[-1].bars_by_code[STOCK][-1]["stime"] == "20261120101000"

    result = poller.poll()               # 10:11 出现 → 10:10 闭合，补触发（不丢数据）
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 10)]


def test_forming_bar_still_serves_latest_price(tmp_path):
    """提交价/盯市用的「最新价」= query_quote 末根 close，forming bar 照样可用。"""
    window = [_bar(10, 8, 9.31), _bar(10, 9, 9.32), _bar(10, 10, 9.40)]
    dispatcher = StoreFirstMinuteDispatcher(
        _PerCodeInner({STOCK: [window]}), _store(tmp_path),
        clock=lambda: datetime(2026, 11, 20, 10, 10, 20))

    latest = dispatcher.query_quote(STOCK, period="1m", count=2)
    assert latest[-1]["stime"] == "20261120101000"
    assert latest[-1]["close"] == 9.40


# ---------------------------------------------------------------------------
# 内层声明：行为与改动前一致
# ---------------------------------------------------------------------------

def test_declared_inner_still_triggers_latest_bar_immediately(tmp_path):
    inner = _DeclaredClosedInner(_windows())
    dispatcher = StoreFirstMinuteDispatcher(
        inner, _store(tmp_path), clock=lambda: datetime(2026, 11, 20, 10, 11))
    poller = BarPoller(dispatcher, [STOCK], period="1m", count=10)
    fired = []
    poller.on_bar = lambda bar: fired.append(bar)

    poller.poll()                        # 基线：最新 10:08 已闭合 → 水位 10:08
    assert poller.last_completed_stime == datetime(2026, 11, 20, 10, 8)

    result = poller.poll()               # 10:09 已闭合 → 本轮立即触发
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 9)]


# ---------------------------------------------------------------------------
# 自有库路径：逐根标 bar_closed，最新闭合根不晚一根
# ---------------------------------------------------------------------------

def test_store_bars_are_marked_closed_and_trigger_without_delay(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [
        _bar(10, 8, 9.31), _bar(10, 9, 9.32), _bar(10, 10, 9.40),
    ])
    now_box = {"now": datetime(2026, 11, 20, 10, 9, 30)}
    dispatcher = StoreFirstMinuteDispatcher(
        _PerCodeInner(), store, clock=lambda: now_box["now"])
    assert dispatcher.bars_explicitly_completed is False

    out = dispatcher.query_quotes_batch([STOCK], "1m", 5)
    assert [b["stime"] for b in out[STOCK]][-1] == "20261120100900"
    assert all(b[BAR_CLOSED_FLAG] is True for b in out[STOCK])

    poller = BarPoller(dispatcher, [STOCK], period="1m", count=10)
    fired = []
    poller.on_bar = lambda bar: fired.append(bar)
    poller.poll()                        # 基线：库内最新闭合根 10:09
    assert poller.last_completed_stime == datetime(2026, 11, 20, 10, 9)

    now_box["now"] = datetime(2026, 11, 20, 10, 11, 0)
    result = poller.poll()               # 10:10 已闭合且是库内最新根 → 立即触发
    assert [b.bar_time for b in result] == [datetime(2026, 11, 20, 10, 10)]
    assert fired[-1].stocks[STOCK]["close"] == Decimal("9.4")
