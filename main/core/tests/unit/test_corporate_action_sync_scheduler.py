# -*- coding: utf-8 -*-
"""公司行为自动同步调度（2026-11-24）。

覆盖：
- 未启用 / 未到点 / 非交易日 → 不动作；
- P2 未放行 → 退避等待且零 TQ 取数（不记失败、不突破闸门）；
- 范围只取 missing_coverage_codes（已覆盖票跳过）；
- 同日成功后再跑 → 跳过（跨重启由状态文件兜底）；
- 单票失败记 failed 且本轮不重试，冷却后只补失败票。
"""
from contextlib import nullcontext
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy.orm import sessionmaker

from core.models import StockPool, StockPoolStock
from core.services import corporate_action_sync as cas


def _frame(rows):
    return pd.DataFrame(
        rows,
        columns=["Date", "Type", "Bonus", "AllotPrice", "ShareBonus", "Allotment"],
    ).set_index("Date")


class _FakeTQ:
    table = {}
    fail = set()
    calls = []

    def get_divid_factors(self, code, start="", end=""):
        _FakeTQ.calls.append(code)
        if code in _FakeTQ.fail:
            raise RuntimeError("tdx down")
        return _FakeTQ.table.get(code, pd.DataFrame())


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch, tmp_path):
    monkeypatch.setattr(cas, "coverage_path", lambda: tmp_path / "coverage.json")
    monkeypatch.setattr(cas, "sync_state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr("core.tq.data.TQData", lambda: _FakeTQ())
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: True)
    monkeypatch.setattr("core.tq.gate.evaluate_policy",
                        lambda: {"p2_allowed": True})
    monkeypatch.setattr("core.tq.gate.tdx_priority", lambda *a, **k: nullcontext())
    _FakeTQ.table = {}
    _FakeTQ.fail = set()
    _FakeTQ.calls = []


@pytest.fixture()
def scheduler(db_session):
    factory = sessionmaker(bind=db_session.get_bind())
    db_session.add_all([
        StockPool(id=1, code="TQCS", name="成长精选"),
        StockPool(id=4, code="TQ1109", name="1109池"),
        StockPoolStock(pool_id=1, stock_code="000001.SZ"),
        StockPoolStock(pool_id=1, stock_code="600211.SH"),
        StockPoolStock(pool_id=4, stock_code="300286.SZ"),
    ])
    db_session.commit()
    clock = {"now": datetime(2026, 11, 24, 15, 25)}

    def _make(**cfg):
        base = {"enabled": True, "daily_at": "15:20",
                "retry_cooldown_minutes": 30}
        base.update(cfg)
        return cas.CorporateActionSyncScheduler(
            cfg_provider=lambda: base,
            session_factory=factory,
            now_fn=lambda: clock["now"],
            interval_seconds=5,
        )

    return _make, clock


def _mark(code, status):
    data = cas._read_coverage()
    data[code] = {"status": status, "window": ["", ""],
                  "checked_at": "2026-11-24T15:00:00"}
    cas._write_coverage(data)


@pytest.fixture(autouse=True)
def _freeze_clock(monkeypatch):
    """covered 过期判定（2026-11-28 审计修复引入 checked_at 过期重同步）需要
    时钟注入：本组测试统一把「当下」钉在 2026-11-24（与既有 clock fixture 同日），
    使 _mark 写入的 checked_at 相对当下新鲜（不触发过期重同步）。"""
    monkeypatch.setattr(cas, "_CLOCK", lambda: datetime(2026, 11, 24, 16, 0, 0))


def test_skips_when_disabled_or_before_time(scheduler):
    make, clock = scheduler
    assert make(enabled=False).maybe_run() is None
    clock["now"] = datetime(2026, 11, 24, 15, 19)
    assert make().maybe_run() is None
    assert _FakeTQ.calls == []


def test_skips_non_trading_day(scheduler, monkeypatch):
    make, _ = scheduler
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: False)
    assert make().maybe_run() is None
    assert _FakeTQ.calls == []


def test_p2_blocked_defers_without_touching_tq(scheduler, monkeypatch):
    make, clock = scheduler
    monkeypatch.setattr("core.tq.gate.evaluate_policy",
                        lambda: {"p2_allowed": False})
    sched = make()
    assert sched.maybe_run()["status"] == "deferred"
    assert _FakeTQ.calls == []
    # 5 分钟退避内不再尝试，也不写失败状态
    clock["now"] += timedelta(minutes=1)
    assert sched.maybe_run() is None
    assert cas.read_sync_state().get("status") is None


def test_only_missing_codes_are_synced_and_same_day_dedup(scheduler):
    make, clock = scheduler
    _mark("000001.SZ", "covered")
    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    _mark("300286.SZ", "no_events")

    result = make().maybe_run()

    assert result["status"] == "success"
    assert _FakeTQ.calls == ["600211.SH"]  # 已覆盖/无事件票不取数
    assert result["requested"] == 1
    state = cas.read_sync_state()
    assert state["last_success_date"] == date(2026, 11, 24).isoformat()
    assert state["result"]["added"] == 1
    # 同日再跑（含重启后新实例）直接跳过
    clock["now"] += timedelta(minutes=30)
    assert make().maybe_run() is None
    assert _FakeTQ.calls == ["600211.SH"]


def test_same_day_new_member_triggers_second_pass(scheduler, db_session):
    """同日手工/启动成功后新增池成员：定时任务不能因「当日已成功」漏掉。"""
    make, clock = scheduler
    _mark("000001.SZ", "covered")
    _mark("300286.SZ", "no_events")
    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    sched = make()
    assert sched.maybe_run()["status"] == "success"
    first = cas.read_sync_state()
    assert first.get("scope_digest")

    # 同一交易日随后新增一只成分（模拟指数池同步/快照刷新新增成员）
    db_session.add(StockPoolStock(pool_id=1, stock_code="600000.SH"))
    db_session.commit()
    clock["now"] += timedelta(minutes=30)

    second = sched.maybe_run()
    assert second["status"] == "success"
    assert "600000.SH" in _FakeTQ.calls
    assert cas.read_sync_state()["scope_digest"] != first["scope_digest"]


def test_failed_code_retried_after_cooldown(scheduler):
    make, clock = scheduler
    _mark("000001.SZ", "covered")
    _mark("300286.SZ", "covered")
    _FakeTQ.fail = {"600211.SH"}
    sched = make()

    result = sched.maybe_run()
    assert result["status"] == "failed"
    assert result["failed"] == ["600211.SH"]
    state = cas.read_sync_state()
    assert state["status"] == "failed"
    assert state["last_success_date"] is None

    # 冷却内不再打 TQ
    clock["now"] += timedelta(minutes=5)
    assert sched.maybe_run() is None
    assert _FakeTQ.calls == ["600211.SH"]

    # 冷却后只补失败票
    _FakeTQ.fail = set()
    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-09-15", "Type": "1", "Bonus": 11.46,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    clock["now"] += timedelta(minutes=30)
    result = sched.maybe_run()
    assert result["status"] == "success"
    assert _FakeTQ.calls == ["600211.SH", "600211.SH"]
    assert cas.read_sync_state()["last_success_date"] == "2026-11-24"


def test_scheduled_sync_dispatches_auto_audit(scheduler, monkeypatch):
    """定时补数完成后派发漏记检测；无回测/无实盘会话的交易日也能覆盖。"""
    make, _ = scheduler
    calls = []
    monkeypatch.setattr(
        "core.services.data_observability.trigger_auto_audit",
        lambda codes, **kw: calls.append((list(codes), kw)) or True)
    _mark("000001.SZ", "covered")
    _mark("300286.SZ", "no_events")
    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}

    assert make().maybe_run()["status"] == "success"
    assert len(calls) == 1
    assert calls[0][1]["reason"] == "scheduled_sync:success"
    assert set(calls[0][0]) >= {"000001.SZ", "600211.SH", "300286.SZ"}


def test_scheduled_skip_also_dispatches_auto_audit(scheduler, monkeypatch):
    """无缺失票（skipped）也要跑漏记检测，否则覆盖全的交易日反而不审计。"""
    make, _ = scheduler
    calls = []
    monkeypatch.setattr(
        "core.services.data_observability.trigger_auto_audit",
        lambda codes, **kw: calls.append((list(codes), kw)) or True)
    for code in ("000001.SZ", "600211.SH", "300286.SZ"):
        _mark(code, "covered")

    assert make().maybe_run() == {"status": "skipped", "missing": 0}
    assert len(calls) == 1
    assert calls[0][1]["reason"] == "scheduled_sync:skipped"
    assert _FakeTQ.calls == []


def test_manual_partial_failure_after_same_day_success_retries_on_schedule(scheduler):
    """当天手工成功过、随后手工同步单票失败 → 定时调度同日冷却后自动补失败票。"""
    make, clock = scheduler
    _mark("000001.SZ", "covered")
    _mark("300286.SZ", "no_events")
    cas.record_sync_state("manual", "success", now=datetime(2026, 11, 24, 15, 0))
    cas.record_sync_state(
        "manual", "failed", result={"requested": 1, "failed": ["600211.SH"]},
        now=datetime(2026, 11, 24, 15, 10))
    state = cas.read_sync_state()
    assert state["last_success_date"] == "2026-11-24"
    assert state["status"] == "failed"

    _FakeTQ.fail = {"600211.SH"}
    sched = make()
    assert sched.maybe_run()["status"] == "failed"
    assert _FakeTQ.calls == ["600211.SH"]

    clock["now"] += timedelta(minutes=5)
    assert sched.maybe_run() is None
    assert _FakeTQ.calls == ["600211.SH"]

    _FakeTQ.fail = set()
    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-09-15", "Type": "1", "Bonus": 11.46,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    clock["now"] += timedelta(minutes=30)
    assert sched.maybe_run()["status"] == "success"
    assert _FakeTQ.calls == ["600211.SH", "600211.SH"]
    assert cas.read_sync_state()["status"] == "success"


# ---------------------------------------------------------------- 启动/定时拆分

def test_started_after_daily_at_still_runs_when_today_not_done(scheduler):
    """启动时已过当日补数时点、但当日尚未成功 → 定时线程仍补跑（不吞当日任务）。"""
    make, clock = scheduler
    clock["now"] = datetime(2026, 11, 24, 16, 31)
    sched = make(daily_at="16:30")
    sched.note_process_start()

    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    result = sched.maybe_run()
    assert result["status"] == "success"
    assert _FakeTQ.calls == ["000001.SZ", "300286.SZ", "600211.SH"]
    assert cas.read_sync_state()["last_success_date"] == "2026-11-24"

    # 当日已成功后，再重启（新实例）也不会重复补
    clock["now"] += timedelta(minutes=5)
    assert make(daily_at="16:30").maybe_run() is None
    assert _FakeTQ.calls == ["000001.SZ", "300286.SZ", "600211.SH"]


def test_started_before_daily_at_runs_when_time_crosses(scheduler):
    make, clock = scheduler
    clock["now"] = datetime(2026, 11, 24, 16, 0)
    sched = make(daily_at="16:30")
    sched.note_process_start()
    assert sched.maybe_run() is None  # 未到点

    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    clock["now"] = datetime(2026, 11, 24, 16, 31)
    result = sched.maybe_run()

    assert result["status"] == "success"
    assert _FakeTQ.calls == ["000001.SZ", "300286.SZ", "600211.SH"]
    state = cas.read_sync_state()
    assert state["trigger"] == "scheduled"
    assert state["duration_seconds"] is not None


def test_failed_today_still_retries_after_restart(scheduler):
    make, clock = scheduler
    cas.record_sync_state(
        "scheduled", "failed", result={"requested": 1, "failed": ["600211.SH"]},
        now=datetime(2026, 11, 24, 16, 20))
    clock["now"] = datetime(2026, 11, 24, 16, 40)
    sched = make(daily_at="16:30")
    sched.note_process_start()

    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-09-15", "Type": "1", "Bonus": 11.46,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    result = sched.maybe_run()

    assert result["status"] == "success"
    assert "600211.SH" in _FakeTQ.calls


def test_unexpected_error_also_backs_off_with_cooldown(scheduler, monkeypatch):
    """范围解析/DB 等基础设施异常同样要按 retry_cooldown_minutes 退避。

    旧实现这类异常直接冒到 _loop，下一轮 60s 又重撞（等于没有冷却）。
    """
    make, clock = scheduler
    sched = make()
    calls = {"n": 0}

    def _boom(db, pool_ids=()):
        calls["n"] += 1
        raise RuntimeError("db locked")

    monkeypatch.setattr(cas, "resolve_backfill_codes", _boom)

    result = sched.maybe_run()
    assert result["status"] == "failed" and "db locked" in result["reason"]
    assert calls["n"] == 1
    assert cas.read_sync_state()["status"] == "failed"

    # 冷却内（5 分钟）不再重撞
    clock["now"] += timedelta(minutes=5)
    assert sched.maybe_run() is None
    assert calls["n"] == 1

    # 冷却到点后才重试
    clock["now"] += timedelta(minutes=30)
    assert sched.maybe_run()["status"] == "failed"
    assert calls["n"] == 2


def test_startup_backfill_disabled_by_default(scheduler):
    make, clock = scheduler
    clock["now"] = datetime(2026, 11, 24, 16, 35)
    assert make().run_startup_backfill() is None
    assert _FakeTQ.calls == []
    assert cas.read_sync_state() == {}


def test_startup_backfill_skips_trading_blackout(scheduler):
    make, clock = scheduler
    clock["now"] = datetime(2026, 11, 24, 10, 0)  # 交易时段 + 交易日
    result = make(on_startup=True, startup_delay_minutes=0).run_startup_backfill()

    assert result["reason"] == "trading_blackout"
    assert _FakeTQ.calls == []
    assert cas.read_sync_state() == {}


def test_startup_backfill_only_missing_and_leaves_audit(scheduler):
    make, clock = scheduler
    _mark("000001.SZ", "covered")
    _mark("300286.SZ", "no_events")
    _FakeTQ.table = {"600211.SH": _frame([
        {"Date": "2026-09-15", "Type": "1", "Bonus": 11.46,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    clock["now"] = datetime(2026, 11, 24, 16, 35)

    result = make(on_startup=True, startup_delay_minutes=0,
                  startup_throttle_ms=0).run_startup_backfill()

    assert result["status"] == "success"
    assert _FakeTQ.calls == ["600211.SH"]
    state = cas.read_sync_state()
    assert state["trigger"] == "startup"
    assert state["result"]["added"] == 1
    assert state["duration_seconds"] is not None
    history = cas.read_sync_history()
    assert history and history[0]["trigger"] == "startup"
    assert history[0]["duration_seconds"] is not None


def test_startup_backfill_yields_when_sync_running(scheduler):
    make, clock = scheduler
    clock["now"] = datetime(2026, 11, 24, 16, 35)
    assert cas.try_acquire_sync("other") is True
    try:
        result = make(on_startup=True, startup_delay_minutes=0).run_startup_backfill()
    finally:
        cas.release_sync()

    assert result["reason"] == "busy"
    assert _FakeTQ.calls == []

