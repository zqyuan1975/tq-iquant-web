"""原生分钟数据源（``native_minute``）单元测试。

覆盖：未完成桶丢弃、判新只看标签前进（不看 mtime）、停滞回落快照合成、
标签恢复前进后切回原生（回落/恢复均留痕）。
"""
from datetime import date, datetime

from core.engine.bar_poller import BarPoller
from core.engine.market_rules import exchange_dir_for_code
from core.engine.live.native_minute import (
    MinuteSourceHealth,
    NativeMinuteDispatcher,
    closed_bars,
    drop_frozen_tail,
    latest_closed_bar,
)

STOCK = "000001.SZ"
NOW = datetime(2026, 11, 20, 10, 33, 31)


def _bar(hhmm, close=10.0):
    t = datetime(2026, 11, 20, *hhmm)
    return {
        "stime": t.strftime("%Y%m%d%H%M%S"),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 100,
    }


def _stime_list(bars):
    return [b["stime"] for b in bars]


class _Fallback:
    """快照合成替身：返回一根已闭合的 10:32 bar。"""

    def __init__(self):
        self.calls = []

    def query_quotes_batch(self, codes, period="1m", count=10):
        self.calls.append((list(codes), period, count))
        return {c: [_bar((10, 32), 9.9)] for c in codes}


def _dispatcher(fetch, clock, health=None, fallback=None):
    health = health or MinuteSourceHealth(
        clock=clock, in_session=lambda dt: True)
    return NativeMinuteDispatcher(
        health=health, fallback=fallback, fetch_batch=fetch, clock=clock)


# --- 未完成桶 ---

def test_closed_bars_drops_unfinished_bucket():
    bars = [_bar((10, 32)), _bar((10, 33)), _bar((10, 34))]
    assert _stime_list(closed_bars(bars, NOW)) == [
        "20261120103200", "20261120103300"]
    assert latest_closed_bar(bars, NOW)["stime"] == "20261120103300"


def test_dispatcher_never_returns_forming_bar():
    fetched = {STOCK: [_bar((10, 32)), _bar((10, 33)), _bar((10, 34))]}
    calls = []

    def fetch(codes, period, count):
        calls.append((list(codes), period, count))
        return fetched

    d = _dispatcher(fetch, lambda: NOW)
    out = d.query_quotes_batch([STOCK], "1m", 10)
    assert _stime_list(out[STOCK]) == ["20261120103200", "20261120103300"]
    # 1m 多取 2 根，剔除未完成桶后仍能凑满 count
    assert calls[0][2] == 12


# --- 判新只看标签前进 ---

def test_bar_poller_triggers_only_on_label_advance():
    now = [NOW]
    bars = {STOCK: [_bar((10, 32)), _bar((10, 33)), _bar((10, 34))]}

    def fetch(codes, period, count):
        return bars

    d = _dispatcher(fetch, lambda: now[0])
    poller = BarPoller(d, [STOCK], period="1m", count=10)
    events = []
    poller.on_bar = events.append
    poller.poll()   # 建基线
    poller.poll()   # 标签未前进（mtime 即使变化也不应触发）
    assert events == []
    bars[STOCK] = [_bar((10, 33)), _bar((10, 34)), _bar((10, 35))]
    now[0] = datetime(2026, 11, 20, 10, 34, 31)
    poller.poll()
    assert len(events) == 1
    assert events[0].bar_time == datetime(2026, 11, 20, 10, 34)


# --- 停滞回落 / 恢复 ---

def test_stall_falls_back_then_recovers_on_label_advance():
    now = [datetime(2026, 11, 20, 10, 30, 0)]
    bars = {STOCK: [_bar((10, 30))]}

    def fetch(codes, period, count):
        return bars

    fallback = _Fallback()
    events = []
    health = MinuteSourceHealth(
        stall_timeout_seconds=60, clock=lambda: now[0],
        in_session=lambda dt: True)
    health.on_transition = events.append
    d = NativeMinuteDispatcher(
        health=health, fallback=fallback,
        fetch_batch=fetch, clock=lambda: now[0])

    out = d.query_quotes_batch([STOCK])
    assert out[STOCK][0]["stime"] == "20261120103000"
    assert health.in_fallback is False

    # 90s 未前进 → 回落快照合成，并留痕
    now[0] = datetime(2026, 11, 20, 10, 31, 30)
    out = d.query_quotes_batch([STOCK])
    assert fallback.calls[-1][1] == "1m"
    assert out[STOCK][0]["stime"] == "20261120103200"
    assert health.in_fallback is True
    assert events[-1]["rule"] == "fallback"
    assert events[-1]["lag_seconds"] >= 60

    # 标签前进 → 切回原生，并留痕
    bars[STOCK] = [_bar((10, 30)), _bar((10, 33))]
    now[0] = datetime(2026, 11, 20, 10, 33, 30)
    out = d.query_quotes_batch([STOCK])
    assert out[STOCK][-1]["stime"] == "20261120103300"
    assert health.in_fallback is False
    assert events[-1]["rule"] == "recovered"


def test_no_stall_outside_session():
    """午休/收盘不判停滞（11:30–13:00 不应把正常停写当故障）。"""
    now = [datetime(2026, 11, 20, 11, 31, 0)]
    health = MinuteSourceHealth(
        stall_timeout_seconds=60, clock=lambda: now[0],
        in_session=lambda dt: not (dt.hour == 11 and dt.minute >= 30))
    health.observe([datetime(2026, 11, 20, 11, 30)])
    now[0] = datetime(2026, 11, 20, 11, 45, 0)
    assert health.is_fallback() is False


def test_first_observation_stale_falls_back_immediately():
    """会话中途启动且工具已停：首轮按标签时刻起算，不等一个阈值才回落。"""
    now = [datetime(2026, 11, 20, 10, 40, 0)]
    health = MinuteSourceHealth(
        stall_timeout_seconds=60, clock=lambda: now[0],
        in_session=lambda dt: True)
    health.observe([datetime(2026, 11, 20, 10, 30)])
    assert health.is_fallback() is True


def test_never_advanced_reports_no_lag_and_no_fake_duration():
    """从未前进（本地无当日数据）：lag=None，事件不再报「已滞后 N 秒」。

    2026-12-01：参考点是本时段起点，把它当「已滞后」会把整段时间算成
    数据中断（实盘横幅曾显示「从未前进，已滞后 2416 秒」）。
    """
    now = [datetime(2026, 11, 20, 13, 40, 16)]
    health = MinuteSourceHealth(stall_timeout_seconds=180, clock=lambda: now[0])
    events = []
    health.on_transition = events.append
    d = NativeMinuteDispatcher(
        health=health, fallback=None,
        fetch_batch=lambda codes, period, count: {STOCK: []},
        clock=lambda: now[0])

    out = d.query_quotes_batch([STOCK])
    assert out == {}          # fallback=None：末级源不给数据，也不假装有
    st = health.status(now[0])
    assert st["mode"] == "fallback"
    assert st["stalled"] is True
    assert st["last_advance_at"] is None
    assert st["no_today_data"] is True
    assert st["lag_seconds"] is None
    assert events[-1]["lag_seconds"] is None
    assert "已滞后" not in events[-1]["message"]
    assert "跳过本轮" in events[-1]["message"]


def test_cross_lunch_first_round_no_false_fallback():
    """跨午休首轮：上午 11:30 标签不得把午休算成停滞；下午首根到达仍为原生。"""
    now = [datetime(2026, 11, 20, 13, 0, 5)]
    bars = {STOCK: [_bar((11, 29)), _bar((11, 30))]}

    def fetch(codes, period, count):
        return bars

    fallback = _Fallback()
    events = []
    # 默认 in_session：午休 11:30–13:00 不判，13:00 起属下午交易时段
    health = MinuteSourceHealth(stall_timeout_seconds=180, clock=lambda: now[0])
    health.on_transition = events.append
    d = NativeMinuteDispatcher(
        health=health, fallback=fallback,
        fetch_batch=fetch, clock=lambda: now[0])

    out = d.query_quotes_batch([STOCK])
    assert out[STOCK][-1]["stime"] == "20261120113000"
    assert fallback.calls == []          # 不误报回落
    assert events == []
    assert health.status(now[0])["lag_seconds"] <= 5

    # 下午首根闭合 bar 到达 → 仍为原生、滞后归零
    bars[STOCK] = [_bar((11, 30)), _bar((13, 1))]
    now[0] = datetime(2026, 11, 20, 13, 1, 20)
    out = d.query_quotes_batch([STOCK])
    assert out[STOCK][-1]["stime"] == "20261120130100"
    assert health.is_fallback() is False
    assert health.status(now[0])["mode"] == "native"
    assert events == []

# --- 当日过滤 / 无当日数据立即降级（外部下载工具可能忘开）---

def _bar_on(day, hhmm, close=10.0):
    t = datetime(day.year, day.month, day.day, *hhmm)
    return {"stime": t.strftime("%Y%m%d%H%M%S"),
            "open": close, "high": close, "low": close, "close": close,
            "volume": 100}


def test_yesterday_only_no_today_data_falls_back_immediately():
    """只剩昨日及更早的 .lc1：丢弃、立即回落（no_today_data），绝不冒充当日。"""
    yesterday = date(2026, 11, 19)
    fetched = {STOCK: [_bar_on(yesterday, (14, 59)),
                       _bar_on(yesterday, (15, 0))]}
    events = []
    health = MinuteSourceHealth(
        stall_timeout_seconds=180, clock=lambda: NOW,
        in_session=lambda dt: True)
    health.on_transition = events.append
    d = NativeMinuteDispatcher(
        health=health, fallback=None,
        fetch_batch=lambda codes, period, count: fetched,
        clock=lambda: NOW)

    out = d.query_quotes_batch([STOCK])

    assert not out.get(STOCK)            # 不返回昨日根（空）
    assert health.in_fallback is True
    assert health.reason == "no_today_data"
    assert events and events[-1]["reason"] == "no_today_data"


def test_mixed_days_keep_today_bars_only():
    """拉回跨日数据：只保留标签日期 == 今日的根，昨日根一律丢弃。"""
    yesterday = date(2026, 11, 19)
    fetched = {STOCK: [_bar_on(yesterday, (15, 0)),
                       _bar((10, 32)), _bar((10, 33))]}
    d = _dispatcher(lambda codes, period, count: fetched, lambda: NOW)

    out = d.query_quotes_batch([STOCK])

    assert _stime_list(out[STOCK]) == [
        "20261120103200", "20261120103300"]


def test_before_first_label_time_no_immediate_fallback():
    """09:31 之前（首根本不可能闭合）不得因「无当日数据」误判降级。"""
    now = datetime(2026, 11, 20, 9, 30, 30)
    health = MinuteSourceHealth(
        stall_timeout_seconds=180, clock=lambda: now,
        in_session=lambda dt: True)
    d = NativeMinuteDispatcher(
        health=health, fallback=None,
        fetch_batch=lambda codes, period, count: {STOCK: []},
        clock=lambda: now)

    assert d.query_quotes_batch([STOCK])[STOCK] == []
    assert health.in_fallback is False


def test_fetch_error_degrades_to_fallback_silently():
    """文件缺失/读取异常 → 只告警一次、按空降级到快照，不抛错、不阻断。"""
    def fetch(codes, period, count):
        raise FileNotFoundError("vipdoc missing")

    fallback = _Fallback()
    d = _dispatcher(fetch, lambda: NOW, fallback=fallback)

    out = d.query_quotes_batch([STOCK])

    assert _stime_list(out[STOCK]) == ["20261120103200"]  # 用快照兜底
    assert d._fetch_error_logged is True
    # 再失败一轮不重复告警，仍按快照返回
    out = d.query_quotes_batch([STOCK])
    assert _stime_list(out[STOCK]) == ["20261120103200"]


def test_stale_code_in_batch_dropped_per_code():
    """同批里某票落后超过阈值 → 该票按无数据；源级健康（最快的票）不得掩盖它。"""
    stale = "600000.SH"
    fetched = {
        STOCK: [_bar((10, 32)), _bar((10, 33))],
        stale: [_bar((10, 12))],          # 落后 21 分钟 > 阈值 3 分钟
    }
    d = _dispatcher(lambda codes, period, count: fetched, lambda: NOW)

    out = d.query_quotes_batch([STOCK, stale])

    assert _stime_list(out[STOCK]) == [
        "20261120103200", "20261120103300"]
    assert out[stale] == []                # 陈旧根不得冒充当日最新


def test_stale_code_kept_outside_session():
    """午休/盘后不要求新鲜：陈旧票照常返回（下一次开盘再判）。"""
    now = datetime(2026, 11, 20, 12, 0, 0)
    fetched = {STOCK: [_bar((11, 30))]}
    health = MinuteSourceHealth(
        stall_timeout_seconds=180, clock=lambda: now)
    d = NativeMinuteDispatcher(
        health=health, fallback=None,
        fetch_batch=lambda codes, period, count: fetched,
        clock=lambda: now)

    out = d.query_quotes_batch([STOCK])

    assert _stime_list(out[STOCK]) == ["20261120113000"]


def test_afternoon_first_label_missing_drops_morning_only():
    """13:01 过后仍只有上午数据 → 该票按无数据（不得把上午末根当下午最新）。"""
    now = datetime(2026, 11, 20, 13, 2, 0)
    fetched = {STOCK: [_bar((11, 29)), _bar((11, 30))]}
    health = MinuteSourceHealth(stall_timeout_seconds=180, clock=lambda: now)
    d = NativeMinuteDispatcher(
        health=health, fallback=None,
        fetch_batch=lambda codes, period, count: fetched,
        clock=lambda: now)

    assert d.query_quotes_batch([STOCK])[STOCK] == []


# --- 尾部冻结/填充段 ---

def _frozen(hhmm, close=6.26, volume=546900):
    t = datetime(2026, 11, 20, *hhmm)
    return {"stime": t.strftime("%Y%m%d%H%M%S"),
            "open": close, "high": close, "low": close, "close": close,
            "volume": volume}


def test_frozen_tail_not_judged_and_health_not_advanced():
    """尾部填充段（标签前进、内容重复）不得进入判定，也不得骗过停滞判定。"""
    now = datetime(2026, 11, 20, 10, 40, 30)
    bars = [_bar((10, 32), 6.24), _bar((10, 33), 6.25)] + [
        _frozen((10, m)) for m in range(34, 40)]
    health = MinuteSourceHealth(
        clock=lambda: now, in_session=lambda dt: True,
        stall_timeout_seconds=900)
    d = _dispatcher(lambda c, p, n: {STOCK: bars}, lambda: now, health=health)
    out = d.query_quotes_batch([STOCK], "1m", 20)
    assert _stime_list(out[STOCK]) == ["20261120103200", "20261120103300"]
    assert health.last_label == datetime(2026, 11, 20, 10, 33)


def test_zero_volume_repeats_are_kept():
    """零成交分钟允许相邻重复（停牌/无成交形态），不得被当成填充段截掉。"""
    bars = [_frozen((10, m), volume=0) for m in range(32, 39)]
    assert len(drop_frozen_tail(bars)) == len(bars)


def test_varying_volume_same_price_is_kept():
    """价格相同但成交量不同（涨停等）不是填充，必须保留。"""
    bars = [_frozen((10, m), volume=1000 + i)
            for i, m in enumerate(range(32, 39))]
    assert len(drop_frozen_tail(bars)) == len(bars)


# --- vipdoc 交易所归属（北交所 92xxxx 修复，2026-12-23） ---

def test_exchange_dir_puts_bse_92x_in_bj():
    """北交所 920xxx/921xxx 必须落 bj：此前「首位 9 → sh」导致 .lc1/.lc5 静默缺失。"""
    for code in ("920270", "920418", "920735", "920879", "920978", "921001"):
        assert exchange_dir_for_code(code) == "bj", code
    # 4xxxxx/8xxxxx 老北交所段不变
    assert exchange_dir_for_code("830799") == "bj"
    assert exchange_dir_for_code("430047") == "bj"


def test_exchange_dir_keeps_sh_sz_and_shanghai_b():
    """修复不得波及沪市：900xxx（沪 B）/6xxxxx/688 → sh，0xxxxx/3xxxxx → sz。"""
    assert exchange_dir_for_code("900901") == "sh"
    assert exchange_dir_for_code("600000") == "sh"
    assert exchange_dir_for_code("688111") == "sh"
    assert exchange_dir_for_code("000001") == "sz"
    assert exchange_dir_for_code("300750") == "sz"
    assert exchange_dir_for_code("300750.SZ") == "sz"
    assert exchange_dir_for_code("") is None
    assert exchange_dir_for_code("92027") is None      # 非 6 位不猜


def test_native_minute_uses_shared_exchange_mapping():
    """实盘本地分钟新鲜度检查复用同一口径（920xxx 不再去 sh/minline 找文件）。"""
    from core.engine.live.native_minute import _exchange_dir

    assert _exchange_dir("920270") == "bj"
    assert _exchange_dir("600000") == "sh"
    assert _exchange_dir("000001") == "sz"
    assert _exchange_dir("") is None
