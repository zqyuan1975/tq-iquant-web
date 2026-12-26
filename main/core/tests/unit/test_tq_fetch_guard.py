"""TQ 通道闸护栏（2026-12-25 实盘阻断修复）的回归。

背景：``incremental_backtest`` 在 15:15 触发的 P2 重取数里，``get_market_data``
单次 RPC 卡死 >12 分钟不返回，P2 一直持着不可重入的通道闸 → 全部 P0 实盘调用
等闸 30s 后 ``TDXLockTimeout``。修复后：
1) 持闸超阈值只打一条 WARNING（不强制释放），便于定位「谁把通道占住了」；
2) P2/P3 重取数每片/每段套 ``p2_fetch_timeout_seconds``（默认 120s）Python 侧
   总时限：超时后闸已释放并抛可识别的 TdxFetchTimeout（普通超时，不隔离通道）；
3) 重任务默认时刻从 15:15 挪到 18:30（挪出实盘时段）。

这些用例不连真实通达信：全部用假 ``_load_history_raw`` + 注入时钟。
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.tq import gate as g

_TZ = timezone(timedelta(hours=8))
_BASE_CFG = {
    "enabled": True,
    "pre_market_p2": ["08:00", "09:10"],
    "lunch_p2": ["11:30", "13:00"],
    "after_close_p2": ["15:15", "24:00"],
    "trading": [["09:10", "11:30"], ["13:00", "15:10"]],
    "p0_only": ["14:55", "15:10"],
    "p1_max_per_minute": 6000,
    "p2_max_per_minute": 6000,
    "p2_chunk_size": 3,
    "override_max_minutes": 120,
}


def _at(hh: int, mm: int) -> datetime:
    """2026-11-23 是周一（交易日）。"""
    return datetime(2026, 11, 23, hh, mm, tzinfo=_TZ)


@pytest.fixture(autouse=True)
def _gated(monkeypatch):
    monkeypatch.delenv("TQ_GATE_FORCE_ALLOW", raising=False)
    g.reset_for_tests(config=dict(_BASE_CFG, hold_warn_seconds=0.05,
                                  p2_fetch_timeout_seconds=0.1),
                      clock=lambda: _at(10, 0),
                      trading_day_fn=lambda d: True,
                      live_running_fn=lambda: False)
    g.clear_override()
    g.GATE.reset_state()
    yield
    g.GATE.reset_state()
    g.reset_for_tests()


# ------------------------------------------------- 持闸看门狗：只告警一次

def test_hold_over_threshold_warns_exactly_once(caplog):
    caplog.set_level(logging.WARNING, logger="core.tq.gate")
    assert g.GATE.acquire(g.P2, timeout=1)
    try:
        time.sleep(0.5)   # 阈值 0.05s，采样间隔 0.025s
        warned = [r for r in caplog.records if "持闸" in r.getMessage()]
        assert len(warned) == 1, "持闸超阈值必须且只能告警一次"
        message = warned[0].getMessage()
        # 定位要素：线程名 / time_ident / priority
        assert threading.current_thread().name in message
        assert "time_ident=" in message
        assert "priority=P2" in message
        # 只告警、不抢占：闸仍在原持有者手里
        assert g.GATE.locked() is True
        assert g.GATE.held_by_current_thread() is True
        time.sleep(0.3)
        warned = [r for r in caplog.records if "持闸" in r.getMessage()]
        assert len(warned) == 1, "同一持闸周期不得重复告警"
        hold = g.GATE.hold_info()
        assert hold["priority"] == "P2" and hold["warned"] is True
        assert hold["seconds"] >= 0.05
    finally:
        g.GATE.release()
    assert g.GATE.hold_info() is None


def test_status_exposes_hold_info_and_p0_timeouts():
    """状态接口字段：持闸时长/线程名/priority + 近 1 小时 P0 超时次数。"""
    st = g.status()
    assert st["channel_hold"] is None
    assert st["p0_timeouts_last_hour"] == 0

    holder_ready = threading.Event()
    stop = threading.Event()

    def _holder():
        g.GATE.acquire(g.P2, timeout=2)
        holder_ready.set()
        stop.wait(2)
        g.GATE.release()

    thread = threading.Thread(target=_holder, name="p2-holder")
    thread.start()
    try:
        assert holder_ready.wait(1)
        st = g.status()
        assert st["channel_hold"]["thread"] == "p2-holder"
        assert st["channel_hold"]["priority"] == "P2"
        assert st["channel_hold"]["seconds"] >= 0
        # P0 等闸超时计入近 1 小时窗口
        assert g.GATE.acquire(g.P0, timeout=0.05) is False
        assert g.status()["p0_timeouts_last_hour"] == 1
    finally:
        stop.set()
        thread.join(2)


# ------------------------- P2 单片总时限：超时抛异常且闸已释放（不隔离通道）

def test_p2_chunk_timeout_raises_and_releases_gate(monkeypatch):
    """超总时限必须：抛 ``TdxFetchTimeout``（普通超时）+ 闸已释放，通道无隔离态。"""
    from core.tq import data as data_mod

    td = data_mod.TQData()

    def slow_load(*a, **kw):
        time.sleep(0.6)          # 模拟 DLL 卡死（不可中断）
        td.skipped_stocks = []
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", slow_load)
    stocks = ["%06d.SH" % i for i in range(5)]   # > p2_chunk_size=3 → 走分片
    t0 = time.monotonic()
    with pytest.raises(g.TdxFetchTimeout) as ei:
        td.get_history_raw(stocks, ["1d"], priority="P2")
    assert time.monotonic() - t0 < 0.6, "总时限 0.1s，不得等满假卡死时长"
    assert "超过总时限" in str(ei.value)
    assert g.GATE.locked() is False, "超时后必须已释放通道闸（P0 才能继续）"
    # 回退后没有隔离态：P0 按正常准入立即拿到闸（不再快速失败）
    assert not hasattr(g.GATE, "quarantine_info")
    assert g.GATE.acquire(g.P0, timeout=1) is True
    g.GATE.release()


def test_p2_chunks_release_gate_between_chunks(monkeypatch):
    """片与片之间必须释放闸：每片各一次 acquire/release，不得跨片连着持闸。"""
    from contextlib import contextmanager

    from core.tq import data as data_mod

    real = data_mod.get_tdx_lock
    events = []

    @contextmanager
    def spy(*a, **kw):
        events.append("acquire")
        try:
            with real(*a, **kw):
                yield
        finally:
            events.append("release")

    monkeypatch.setattr(data_mod, "get_tdx_lock", spy)
    td = data_mod.TQData()

    def fake_load(*a, **kw):
        td.skipped_stocks = []
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    stocks = ["%06d.SH" % i for i in range(5)]   # chunk=3 → 3+2 两片
    td.get_history_raw(stocks, ["1d"], priority="P2")
    assert events == ["acquire", "release", "acquire", "release"]
    assert g.GATE.locked() is False


def test_chunk_budget_and_quarantine_keys_removed_from_config():
    """回退校验：闸内预算/隔离两键已从默认段、config.yaml、包装模板中清除。

    P2/P3 的时限回到单一 ``p2_fetch_timeout_seconds``（默认 120s），不再有单片
    20s 预算与隔离阈值；三处配置必须同时清干净（否则配置漂移会静默复活旧行为）。
    """
    import yaml

    from core.config import _defaults

    assert "p2_chunk_budget_seconds" not in g.DEFAULT_GATE_CONFIG
    assert "quarantine_warn_seconds" not in g.DEFAULT_GATE_CONFIG
    assert "p2_chunk_budget_seconds" not in _defaults()["tq_gate"]
    assert "quarantine_warn_seconds" not in _defaults()["tq_gate"]
    assert g.DEFAULT_GATE_CONFIG["p2_fetch_timeout_seconds"] == 120
    assert g.p2_fetch_timeout_seconds({"p2_fetch_timeout_seconds": 120}) == 120
    repo_root = Path(__file__).resolve().parents[4]
    cfg_path = repo_root / "config.yaml"
    if cfg_path.is_file():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        assert "p2_chunk_budget_seconds" not in (raw.get("tq_gate") or {})
        assert "quarantine_warn_seconds" not in (raw.get("tq_gate") or {})
    tpl = repo_root / "packaging" / "config.template.yaml"
    raw_tpl = yaml.safe_load(tpl.read_text(encoding="utf-8")) or {}
    assert "p2_chunk_budget_seconds" not in (raw_tpl.get("tq_gate") or {})
    assert "quarantine_warn_seconds" not in (raw_tpl.get("tq_gate") or {})
    # 60 只/片仍是全局上限；分钟周期在其之上再按目标 bar 数收紧
    assert g.DEFAULT_GATE_CONFIG["p2_chunk_size"] == 60


def test_minute_stock_chunk_derived_from_target_bars():
    """分钟周期股票分片按「单片目标 25,000 根」反推：1m=20 只，5m 及以上命中 60。"""
    from core.tq.data import minute_stock_chunk

    assert minute_stock_chunk("1m", 60) == 20
    assert minute_stock_chunk("5m", 60) == 60
    assert minute_stock_chunk("15m", 60) == 60
    assert minute_stock_chunk("1h", 60) == 60
    # 0/负数 = 不分片（沿用 p2_chunk_size 的关闭语义），更小的 cap 生效
    assert minute_stock_chunk("1m", 0) == 0
    assert minute_stock_chunk("1m", 10) == 10


def test_minute_fetch_chunks_stocks_and_weeks(monkeypatch):
    """1m 取数单元同时限制股票数与时间跨度：45 只 → 20/20/5 三片，周内单段。"""
    from core.tq import data as data_mod

    monkeypatch.setattr(data_mod, "gate_config", lambda: {
        "enabled": True, "p2_chunk_size": 100})
    td = data_mod.TQData()
    loads = []

    def fake_load(stocks, periods, start, end, dividend_type, count):
        loads.append((list(stocks), start, end))
        td.skipped_stocks = []
        import pandas as pd
        return {"1m": {"Close": pd.DataFrame(
            {c: [1.0] for c in stocks}, index=pd.to_datetime(["2026-01-12"]))}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    stocks = ["%06d.SH" % i for i in range(45)]
    td.get_history_raw(stocks, ["1m"], start="20260112", end="20260116",
                       priority="P2")

    assert [len(s) for s, _, _ in loads] == [20, 20, 5]
    assert all((a, b) == ("20260112", "20260116") for _, a, b in loads)
    # 5m 同一股票数：cap=60 生效 → 单次取数
    loads.clear()
    td.get_history_raw(stocks, ["5m"], start="20260112", end="20260116",
                       priority="P2")
    assert [len(s) for s, _, _ in loads] == [45]


def test_p2_minute_fetch_segments_by_natural_week(monkeypatch):
    """1m 长窗口必须按自然周分段：段间释放闸，每段窗口 ≤7 个自然日。"""
    from contextlib import contextmanager

    from core.tq import data as data_mod

    real = data_mod.get_tdx_lock
    events = []

    @contextmanager
    def spy(*a, **kw):
        events.append("acquire")
        try:
            with real(*a, **kw):
                yield
        finally:
            events.append("release")

    monkeypatch.setattr(data_mod, "get_tdx_lock", spy)
    td = data_mod.TQData()
    windows = []

    def fake_load(stocks, periods, start, end, dividend_type, count):
        windows.append((start, end))
        td.skipped_stocks = []
        import pandas as pd
        idx = pd.to_datetime(["2026-01-05", "2026-02-05", "2026-03-05"])
        return {"1m": {"Close": pd.DataFrame({c: [1.0, 2.0, 3.0]
                                              for c in stocks}, index=idx)}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    raw = td.get_history_raw(["600000.SH"], ["1m"],
                             start="20260110", end="20260320", priority="P2")

    # 2026-01-10（周六）~ 2026-03-20：按自然周（周一–周日）切，首段只含周末两天
    assert windows[0] == ("20260110", "20260111")
    assert windows[1] == ("20260112", "20260118")
    assert windows[-1] == ("20260316", "20260320")
    # 无空隙、无重叠、每段 ≤7 自然日
    from datetime import datetime as _dt
    for (s, e), (ns, _) in zip(windows, windows[1:]):
        assert (_dt.strptime(ns, "%Y%m%d") - _dt.strptime(e, "%Y%m%d")).days == 1
    for s, e in windows:
        assert (_dt.strptime(e, "%Y%m%d") - _dt.strptime(s, "%Y%m%d")).days <= 6
    assert events == ["acquire", "release"] * len(windows)
    # 时间轴合并：无重复且升序（假数据每段返回同样 3 个时间戳 → 去重后仍 3 根）
    close = raw["1m"]["Close"]
    assert close.index.is_monotonic_increasing
    assert len(close) == 3
    assert g.GATE.locked() is False


def test_multi_chunk_fetch_merges_by_columns(monkeypatch, caplog):
    """股票分片按列合并：2 片 × 2 只 → 4 只全在（2026-12-25 只落最后一片的回归）。

    事故形态：分片结果被送进 ``merge_time_axis``（按时间索引去重 keep=last），
    不同股票的分片被当成「同一批股票的不同时间段」，请求 1929 只只落末尾 9 只。
    """
    from core.tq import data as data_mod

    monkeypatch.setattr(data_mod, "gate_config", lambda: {
        "enabled": True, "p2_chunk_size": 2})
    td = data_mod.TQData()

    def fake_load(stocks, periods, start, end, dividend_type, count):
        td.skipped_stocks = []
        import pandas as pd
        return {"1d": {"Close": pd.DataFrame(
            {c: [1.0, 2.0] for c in stocks},
            index=pd.to_datetime(["2026-01-12", "2026-01-13"]))}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    stocks = ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]
    caplog.set_level(logging.INFO, logger="core.tq.data")
    raw = td.get_history_raw(stocks, ["1d"], start="20260112",
                             end="20260116", priority="P2")
    close = raw["1d"]["Close"]
    assert list(close.columns) == stocks, "分片必须按列合并，4 只缺一不可"
    assert close.shape == (2, 4)
    # 日志口径：股票= 是实际落盘列数，请求= 是入参股票数（事故日志只打请求数）
    summary = [r.getMessage() for r in caplog.records if "取数完成" in r.getMessage()]
    assert summary and "股票=4" in summary[0] and "请求=4" in summary[0]
    assert g.GATE.locked() is False


def test_multi_chunk_merge_loss_raises_instead_of_truncating(monkeypatch):
    """分片结果合并丢列 → ERROR + 抛错（不允许静默产出半截数据）。

    用「退化合并」（把 ``merge_stock_axis`` 换回 ``merge_time_axis``）复现事故：
    第二片按时间轴去重后第一片的两只整列消失 → 必须抛 ``TdxFetchIncompleteError``，
    而不是返回只剩一片的 2 只。
    """
    from core.tq import data as data_mod

    monkeypatch.setattr(data_mod, "gate_config", lambda: {
        "enabled": True, "p2_chunk_size": 2})
    monkeypatch.setattr(data_mod, "merge_stock_axis", data_mod.merge_time_axis)
    td = data_mod.TQData()

    def fake_load(stocks, periods, start, end, dividend_type, count):
        td.skipped_stocks = []
        import pandas as pd
        return {"1d": {"Close": pd.DataFrame(
            {c: [1.0, 2.0] for c in stocks},
            index=pd.to_datetime(["2026-01-12", "2026-01-13"]))}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    stocks = ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]
    with pytest.raises(data_mod.TdxFetchIncompleteError) as ei:
        td.get_history_raw(stocks, ["1d"], start="20260112", end="20260116",
                           priority="P2")
    msg = str(ei.value)
    assert "请求 4 只" in msg and "落盘 2 只" in msg


def test_slow_unit_logs_warning_over_60pct_limit(caplog):
    """单段耗时 >0.6×总时限 → WARNING（含周期/窗口/股票数/耗时）；否则只留 DEBUG。"""
    from core.tq import data as data_mod

    caplog.set_level(logging.DEBUG, logger="core.tq.data")
    td = data_mod.TQData()
    td._log_unit(g.P2, "1m", "20260112", "20260116", 20, 13.5, 20.0)
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1
    msg = warned[0].getMessage()
    assert "慢单元" in msg and "1m" in msg and "20" in msg and "13.5" in msg

    caplog.clear()
    td._log_unit(g.P2, "1m", "20260112", "20260116", 20, 5.0, 20.0)
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []


def test_daily_fetch_not_segmented(monkeypatch):
    """日线不参与分段：一次调用、窗口原样透传（避免无谓往返）。"""
    from core.tq import data as data_mod

    td = data_mod.TQData()
    windows = []

    def fake_load(stocks, periods, start, end, dividend_type, count):
        windows.append((start, end))
        td.skipped_stocks = []
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    td.get_history_raw(["600000.SH"], ["1d"],
                       start="20250101", end="20261225", priority="P2")
    assert windows == [("20250101", "20261225")]


def test_p3_batch_timeout_releases_gate(monkeypatch):
    from core.tq import data as data_mod

    g.reset_for_tests(config=dict(_BASE_CFG, p3_max_per_minute=6000,
                                  p2_fetch_timeout_seconds=0.1),
                      clock=lambda: _at(15, 0),   # 保护窗内 P3 才放行
                      trading_day_fn=lambda d: True,
                      live_running_fn=lambda: True)
    td = data_mod.TQData()

    def slow_load(*a, **kw):
        time.sleep(0.6)
        td.skipped_stocks = []
        return {"1d": {}}

    monkeypatch.setattr(td, "_load_history_raw", slow_load)
    with pytest.raises(g.TdxFetchTimeout):
        td.get_history_raw(["600000.SH"], ["1d"], priority="P3")
    assert g.GATE.locked() is False, "P3 超时同样必须释放闸（普通超时，不隔离）"


def test_p0_fetch_has_no_python_time_limit(monkeypatch):
    """P0 语义不变：不套 Python 侧总时限（仍按 30s 等闸语义同步执行）。"""
    from core.tq import data as data_mod

    td = data_mod.TQData()

    def slow_load(*a, **kw):
        time.sleep(0.3)
        td.skipped_stocks = []
        return {"1d": {"Close": None}}

    monkeypatch.setattr(td, "_load_history_raw", slow_load)
    # 总时限 0.1s 也不作用于 P0：慢调用照常返回
    assert td.get_history_raw(["600000.SH"], ["1d"], priority="P0") == {
        "1d": {"Close": None}}
    assert g.GATE.locked() is False


# --------------------------------------- 重任务默认时刻挪出实盘时段

def test_incremental_backtest_daily_at_default_moved_to_1830():
    from core.config import _defaults

    assert _defaults()["incremental_backtest"]["daily_at"] == "18:30"
    repo_root = Path(__file__).resolve().parents[4]
    repo_cfg = repo_root / "config.yaml"
    if repo_cfg.is_file():
        import yaml

        raw = yaml.safe_load(repo_cfg.read_text(encoding="utf-8")) or {}
        assert (raw.get("incremental_backtest") or {}).get("daily_at") == "18:30"


def test_long_tail_unit_warns_about_external_channel_contention(caplog):
    """多数片秒级、个别片突发长耗时 → 告警指向同机外部进程争用。"""
    from core.tq import data as data_mod

    caplog.set_level(logging.INFO, logger="core.tq.data")
    td = data_mod.TQData()
    td._log_fetch_summary(g.P2, ["1d"], 200, [1.0, 1.1, 1.2, 1.3, 42.0])
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("单段长尾" in m and "P2 为进程内闸" in m for m in warns)


def test_blank_columns_and_unreturned_stocks_never_raise_merge_loss(caplog):
    """列存在但全 NaN / 完全未返回都属「请求未返回有效数据」，不得抛硬错。

    复现 2026-12-26 11:41 事故：请求 4184、落盘 3957、227 只全空列，
    被误判为「分片合并丢数据」中断回测；真实合并丢列的形态是**合并后连列都没了**。
    """
    from core.tq import data as data_mod

    caplog.set_level(logging.INFO, logger="core.tq.data")
    requested = {f"{600000 + i}.SH" for i in range(14)}
    seen = requested - {"600012.SH", "600013.SH"}  # 2 只完全未返回
    actual = seen - {"600010.SH", "600011.SH"}     # 2 只列在但全 NaN
    data_mod.TQData._audit_fetch_completeness(
        g.P2, ["1d"], sorted(requested), actual, actual,
        multi_unit=True, seen_columns=seen, skipped=[])
    errs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert not any("分片合并丢数据" in m for m in errs)
    assert any("股票列不全" in m and "列存在但无有效数据=2" in m
               and "完全未返回=2" in m for m in errs)


def test_true_merge_column_loss_still_raises(caplog):
    """某代码在单元响应里有有效数据、合并后被整列 NaN 化 → 仍是合并口径硬错。"""
    from core.tq import data as data_mod

    caplog.set_level(logging.ERROR, logger="core.tq.data")
    requested = {f"{600000 + i}.SH" for i in range(6)}
    seen = requested
    actual = requested - {"600000.SH", "600001.SH"}
    with pytest.raises(data_mod.TdxFetchIncompleteError) as ei:
        data_mod.TQData._audit_fetch_completeness(
            g.P2, ["1d"], sorted(requested), actual, seen,
            multi_unit=True, seen_columns=requested, skipped=[])
    assert "请求 6 只" in str(ei.value) and "落盘 4 只" in str(ei.value)
    assert any("分片合并丢数据" in r.getMessage() for r in caplog.records)


def test_large_missing_triggers_single_targeted_retry(monkeypatch, caplog):
    """大面积缺失：只补取缺失股票一次，成功则并入结果，不再重取全池。"""
    import pandas as pd
    from core.tq import data as data_mod

    caplog.set_level(logging.INFO, logger="core.tq.data")
    monkeypatch.setattr(data_mod, "gate_config", lambda: {
        "enabled": True, "p2_chunk_size": 3})
    td = data_mod.TQData()
    stocks = [f"{600000 + i}.SH" for i in range(12)]
    calls = []

    def fake_load(part, periods, start, end, dividend_type, count):
        td.skipped_stocks = []
        calls.append(list(part))
        # 首轮最后 2 只全 NaN，补取轮恢复有效值
        blank = end == "20260116" and len(calls) <= 4
        cols = {}
        for c in part:
            is_blank = blank and c in stocks[-2:]
            cols[c] = [float("nan"), float("nan")] if is_blank else [1.0, 2.0]
        return {"1d": {"Close": pd.DataFrame(
            cols, index=pd.to_datetime(["2026-01-12", "2026-01-13"]))}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    raw = td.get_history_raw(stocks, ["1d"], start="20260112",
                             end="20260116", priority="P2")
    assert len(raw["1d"]["Close"].columns) == 12
    assert raw["1d"]["Close"][stocks[-1]].notna().all()
    # 主取数 4 片 + 补取 1 片（只含 2 只）
    assert len(calls) == 5 and calls[-1] == stocks[-2:]
    assert any("缺失补取" in r.getMessage() for r in caplog.records)


def test_targeted_retry_failure_does_not_break_fetch(monkeypatch, caplog):
    """补取抛 TDXLockTimeout / 仍无数据时只告警降级，不中断回测。"""
    import pandas as pd
    from core.tq import data as data_mod
    from core.tq.utils import TDXLockTimeout

    caplog.set_level(logging.INFO, logger="core.tq.data")
    monkeypatch.setattr(data_mod, "gate_config", lambda: {
        "enabled": True, "p2_chunk_size": 3})
    td = data_mod.TQData()
    stocks = [f"{600000 + i}.SH" for i in range(12)]
    calls = []

    def fake_load(part, periods, start, end, dividend_type, count):
        td.skipped_stocks = []
        calls.append(list(part))
        if len(calls) > 4:
            raise TDXLockTimeout("通道被占用")
        cols = {c: ([float("nan"), float("nan")] if c in stocks[-2:] else [1.0, 2.0])
                for c in part}
        return {"1d": {"Close": pd.DataFrame(
            cols, index=pd.to_datetime(["2026-01-12", "2026-01-13"]))}}

    monkeypatch.setattr(td, "_load_history_raw", fake_load)
    raw = td.get_history_raw(stocks, ["1d"], start="20260112",
                             end="20260116", priority="P2")
    assert int(raw["1d"]["Close"].notna().any().sum()) == 10
    assert any("缺失补取失败" in r.getMessage() for r in caplog.records)
