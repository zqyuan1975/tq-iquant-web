"""日终调度移出主循环线程 + 单步预算/埋点（2026-12-25）。

背景：``_tick_main`` 原把整段同步 tick 交给单 worker 池，``_run_daily_schedule``
在其中同步串行；2026-12-25 16:26 单轮 tick 453s（其中 daily_schedule=452s，
98% 是 1780 只逐只取日线）把心跳/行情/成交回填一起卡死。现在：
- ``_tick_main`` 只「提交」到 live_daily 独立单 worker 池；
- 在途锁 + 当日幂等标记防重复提交；
- 每步 start/end/耗时/已处理数留痕，单步超预算即收尾、剩余步骤下轮续跑。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from core.engine.live.timing import now_shanghai
from core.tests.unit.test_live_engine import (
    _Recorder, _db_factory, _make_dispatcher, _make_engine, _portfolio_single,
)


def _engine():
    factory, _ = _db_factory()
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    port, _ = _portfolio_single()
    engine = _make_engine(disp, factory, port)
    engine._running = True
    return engine


def _daily_pool(engine):
    engine._daily_executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="live-daily")
    return engine._daily_executor


def test_daily_schedule_runs_in_live_daily_pool_without_blocking_tick():
    """提交即返回（主线程毫秒级），实际执行落在 live-daily 线程。"""
    engine = _engine()
    pool = _daily_pool(engine)
    started = threading.Event()
    release = threading.Event()
    seen = {}

    def _fake_run():
        seen["thread"] = threading.current_thread().name
        seen["main"] = threading.current_thread() is threading.main_thread()
        started.set()
        release.wait(5)

    engine._run_daily_schedule = _fake_run
    t0 = time.monotonic()
    engine._maybe_submit_daily_schedule()
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0, "提交动作不得等日终重活跑完（实测 %.2fs）" % elapsed
    assert started.wait(5)
    assert seen["thread"].startswith("live-daily")
    assert seen["main"] is False
    release.set()
    pool.shutdown(wait=True)


def test_duplicate_submission_skipped_while_previous_round_running():
    """上一轮未跑完时重复提交不再入队（在途锁）。"""
    engine = _engine()
    pool = _daily_pool(engine)
    calls = []
    gate = threading.Event()

    def _fake_run():
        calls.append(threading.current_thread().name)
        gate.wait(5)

    engine._run_daily_schedule = _fake_run
    for _ in range(3):
        engine._maybe_submit_daily_schedule()

    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    assert len(calls) == 1
    gate.set()
    pool.shutdown(wait=True)


def test_settled_day_is_not_submitted_again():
    """当日六段都落了幂等标记 → 不再提交（当日幂等）。"""
    engine = _engine()
    pool = _daily_pool(engine)
    today = now_shanghai().date()
    engine._closer.last_daily_date = today
    engine._closer.last_daily_bar_date = today
    engine._daily_risk_final_done_date = today
    engine._ex_div_loaded.add(today)
    calls = []
    engine._run_daily_schedule = lambda: calls.append(1)

    engine._maybe_submit_daily_schedule()
    time.sleep(0.1)
    assert calls == []
    assert engine._daily_future is None
    pool.shutdown(wait=True)


def test_step_over_budget_breaks_and_next_round_resumes():
    """单步超预算即收尾（不跑后续步骤）；下一轮从幂等标记处续跑。"""
    engine = _engine()
    order = []

    def _step(name, delay):
        def _fn(now=None):
            order.append(name)
            time.sleep(delay)
            return 1
        return _fn

    engine._maybe_load_ex_dividend_day = _step("ex_dividend", 0.25)
    engine._maybe_apply_corporate_actions = _step("corporate_actions", 0.0)
    engine._maybe_daily_close = _step("daily_close", 0.0)
    engine._maybe_daily_bars = _step("daily_bars", 0.0)
    engine._maybe_daily_risk_final = _step("daily_risk_final", 0.0)
    engine._maybe_advance_daily_close = _step("advance_close", 0.0)
    engine._daily_step_budget_seconds = 0.1

    engine._run_daily_schedule()

    assert order == ["ex_dividend"], "超预算后不得继续跑后续步骤"
    last = engine._daily_last_run
    assert last["over_budget"] == "ex_dividend"
    assert set(last["steps"]) == {"ex_dividend"}
    assert engine._daily_step_profile["ex_dividend"] >= 200

    # 下一轮：首步已落当日标记（幂等）→ 剩余步骤续跑，全部跑完
    engine._maybe_load_ex_dividend_day = _step("ex_dividend", 0.0)
    engine._run_daily_schedule()

    assert order == [
        "ex_dividend", "ex_dividend", "corporate_actions", "daily_close",
        "daily_bars", "daily_risk_final", "advance_close",
    ]
    assert engine._daily_last_run["over_budget"] == ""
    assert engine._daily_last_run["processed"]["daily_bars"] == 1


def test_step_profile_records_processed_and_top1_for_one_line():
    """单步埋点：每步耗时/已处理数都记，且汇总能一行看出 top1 步骤。"""
    engine = _engine()

    engine._maybe_load_ex_dividend_day = lambda now=None: 3
    engine._maybe_apply_corporate_actions = lambda now=None: 0
    engine._maybe_daily_close = lambda now=None: 1
    engine._maybe_daily_bars = lambda now=None: 5
    engine._maybe_daily_risk_final = lambda now=None: 5
    engine._maybe_advance_daily_close = lambda now=None: 0

    engine._run_daily_schedule()

    last = engine._daily_last_run
    assert last["processed"]["ex_dividend"] == 3
    assert last["processed"]["daily_bars"] == 5
    assert last["over_budget"] == ""
    top_name, top_ms = max(last["steps"].items(), key=lambda kv: kv[1])
    assert top_name in {
        "ex_dividend", "corporate_actions", "daily_close", "daily_bars",
        "daily_risk_final", "advance_close"}
    assert top_ms >= 0
    assert set(last["steps"]) == {
        "ex_dividend", "corporate_actions", "daily_close", "daily_bars",
        "daily_risk_final", "advance_close"}
