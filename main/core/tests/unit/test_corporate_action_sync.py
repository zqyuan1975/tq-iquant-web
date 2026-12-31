# -*- coding: utf-8 -*-
"""公司行为自动同步（F 组，2026-11-22）。

覆盖：
- 每 10 股口径 → 每股换算（603187 06-11 派 0.25/股、600211 09-15 派 1.146/股）；
- 送转 / 配股分别落 split / rights，配股 note 带 rights_unhandled（不静默）；
- 单票取数失败只进 failed，不中断整批；覆盖清单区分「无事件」与「没回填」；
- 除权闸读库：表为空 → ok=False（fail-open + 记账），有事件 → ok=True；
- 回填范围 = 池 1 ∪ 回测记录涉及池 ∪ 各会话最新快照持仓。
"""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from core.models import (
    BacktestRecord, CorporateAction, LiveAccountPositionSnapshot,
    LiveAccountSnapshot, StockPool, StockPoolStock,
)
from core.services import corporate_action_sync as cas


def _frame(rows):
    return pd.DataFrame(
        rows,
        columns=["Date", "Type", "Bonus", "AllotPrice", "ShareBonus", "Allotment"],
    ).set_index("Date")


class _FakeTQ:
    """按代码返回固定除权表；``fail`` 里的代码抛错模拟取数失败。"""

    table = {}
    fail = set()

    def get_divid_factors(self, code, start="", end=""):
        if code in self.fail:
            raise RuntimeError("tdx down")
        return self.table.get(code, pd.DataFrame())


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch, tmp_path):
    monkeypatch.setattr(cas, "coverage_path", lambda: tmp_path / "coverage.json")
    monkeypatch.setattr("core.tq.data.TQData", lambda: _FakeTQ())
    _FakeTQ.table = {}
    _FakeTQ.fail = set()


def test_sync_converts_per_10_share_and_marks_rights(db_session):
    _FakeTQ.table = {
        "603187.SH": _frame([
            {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
             "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
        ]),
        "600211.SH": _frame([
            {"Date": "2026-09-15", "Type": "1", "Bonus": 11.46,
             "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
            {"Date": "2026-09-15", "Type": "2", "Bonus": 0,
             "AllotPrice": 5.2, "ShareBonus": 3, "Allotment": 3},
        ]),
    }

    result = cas.sync_corporate_actions(db_session, ["603187.SH", "600211.SH"])

    assert result["requested"] == 2
    assert sorted(result["covered"]) == ["600211.SH", "603187.SH"]
    assert result["failed"] == []

    from decimal import Decimal

    rows = {(r.code, r.event_type): r for r in db_session.query(CorporateAction).all()}
    assert rows[("603187.SH", "dividend")].cash_per_share == Decimal("0.25")
    assert rows[("600211.SH", "dividend")].cash_per_share == Decimal("1.146")
    split = rows[("600211.SH", "split")]
    assert split.share_ratio == Decimal("0.3")
    rights = [r for (code, kind), r in rows.items()
              if code == "600211.SH" and kind == "rights"]
    assert rights and cas.RIGHTS_UNHANDLED in (rights[0].note or "")
    assert rights[0].rights_price == Decimal("5.2")

    coverage = cas._read_coverage()
    assert coverage["603187.SH"]["status"] == "covered"


def test_sync_isolates_failures_and_records_no_events(db_session):
    _FakeTQ.table = {"000001.SZ": _frame([])}
    _FakeTQ.fail = {"600000.SH"}

    result = cas.sync_corporate_actions(db_session, ["000001.SZ", "600000.SH"])

    assert result["failed"] == ["600000.SH"]
    assert result["no_events"] == ["000001.SZ"]
    assert result["requested"] == 2
    coverage = cas._read_coverage()
    assert coverage["000001.SZ"]["status"] == "no_events"
    assert coverage["600000.SH"]["status"] == "failed"


def test_missing_coverage_separates_no_events_from_absent(db_session):
    _FakeTQ.table = {"000001.SZ": _frame([])}
    cas.sync_corporate_actions(db_session, ["000001.SZ"])
    db_session.add(CorporateAction(code="600211.SH", event_type="dividend",
                                   ex_date=date(2026, 9, 15),
                                   cash_per_share=1.146))
    db_session.commit()

    missing = cas.missing_coverage_codes(
        db_session, ["000001.SZ", "600211.SH", "300286.SZ"])

    assert missing == ["300286.SZ"]


def test_load_ex_date_codes_fail_open_when_table_empty(db_session):
    assert cas.load_ex_date_codes(db_session, date(2026, 6, 11))["ok"] is False

    db_session.add(CorporateAction(code="603187.SH", event_type="dividend",
                                   ex_date=date(2026, 6, 11),
                                   cash_per_share=0.25))
    db_session.commit()

    info = cas.load_ex_date_codes(db_session, date(2026, 6, 11))
    assert info["ok"] is True
    assert info["codes"] == {"603187.SH": ["dividend"]}
    # 其它日期只返回空映射，但 ok=True（表可读，只是当天无事件）
    other = cas.load_ex_date_codes(db_session, date(2026, 6, 12))
    assert other == {"ok": True, "codes": {}}


def test_resolve_backfill_codes_unions_pool_records_and_holdings(db_session):
    db_session.add(StockPool(id=1, code="TQCS", name="成长精选"))
    db_session.add(StockPool(id=2, code="TQZT", name="题材精选"))
    db_session.add_all([
        StockPoolStock(pool_id=1, stock_code="000001.SZ"),
        StockPoolStock(pool_id=2, stock_code="000002.SZ"),
    ])
    db_session.add(BacktestRecord(
        portfolio_strategy_id=1, name="r1", start_date=date(2025, 1, 1),
        end_date=date(2025, 6, 30), status="completed",
        params_snapshot=json.dumps({"stock_pool_id": 2})))
    snapshot = LiveAccountSnapshot(live_session_id=1, engine="tdx",
                                   captured_at=datetime(2026, 11, 22, 15, 0, 0))
    db_session.add(snapshot)
    db_session.flush()
    db_session.add_all([
        LiveAccountPositionSnapshot(snapshot_id=snapshot.id,
                                    stock_code="300286.SZ", quantity=2900),
        LiveAccountPositionSnapshot(snapshot_id=snapshot.id,
                                    stock_code="600211.SH", quantity=0),
    ])
    db_session.commit()

    scope = cas.resolve_backfill_codes(db_session, pool_ids=[1])

    assert scope["codes"] == ["000001.SZ", "000002.SZ", "300286.SZ"]
    assert scope["pool_ids"] == [1, 2]
    assert scope["holdings"] == ["300286.SZ"]


def test_coverage_summary_partitions_pools_and_holdings(db_session):
    db_session.add_all([
        StockPool(id=1, code="TQCS", name="成长精选"),
        StockPool(id=2, code="TQZT", name="题材精选"),
        StockPoolStock(pool_id=1, stock_code="000001.SZ"),
        StockPoolStock(pool_id=1, stock_code="000002.SZ"),
        StockPoolStock(pool_id=1, stock_code="000003.SZ"),
        StockPoolStock(pool_id=2, stock_code="600211.SH"),
    ])
    snapshot = LiveAccountSnapshot(live_session_id=1, engine="tdx",
                                   captured_at=datetime(2026, 11, 24, 15, 0, 0))
    db_session.add(snapshot)
    db_session.flush()
    db_session.add(LiveAccountPositionSnapshot(
        snapshot_id=snapshot.id, stock_code="600000.SH", quantity=100))
    db_session.add(CorporateAction(code="600211.SH", event_type="dividend",
                                   ex_date=date(2026, 9, 15),
                                   cash_per_share=1.146))
    db_session.commit()

    cas._mark_coverage("000001.SZ", "covered")
    cas._mark_coverage("000002.SZ", "no_events")
    cas._mark_coverage("000003.SZ", "failed")

    summary = cas.coverage_summary(db_session, pool_ids=[1, 2])

    by_id = {p["pool_id"]: p for p in summary["pools"]}
    assert by_id[1] == {
        "pool_id": 1, "pool_name": "成长精选", "total": 3,
        "covered": 1, "no_events": 1, "failed": 1, "missing": 0,
    }
    assert by_id[2]["covered"] == 1 and by_id[2]["missing"] == 0

    # 池外持仓单列：未回填 → missing（不混进池合计）
    assert summary["holdings"]["codes"] == ["600000.SH"]
    assert summary["holdings"]["missing"] == 1
    assert summary["totals"] == {
        "total": 5, "covered": 2, "no_events": 1, "failed": 1, "missing": 1,
    }
    assert "last_sync" in summary and "scheduler" in summary


def test_missing_coverage_excludes_system_rights_marker_rows(db_session, monkeypatch):
    """配股标记行是系统写入，不得再当「人工已覆盖」豁免。

    2026-12-02 修复前判据是「note 不以 auto: 开头即人工」，而配股标记行
    note=rights_unhandled…，导致有配股历史的票永久免检（实测 571 只，
    除权数据停在 11-25/12-01）。
    """
    monkeypatch.setattr(cas, "_CLOCK", lambda: datetime(2026, 12, 2, 20, 0))
    db_session.add(CorporateAction(
        code="600211.SH", event_type="rights", ex_date=date(2019, 6, 12),
        share_ratio=Decimal("0.3"), rights_price=Decimal("5.2"),
        note=cas.RIGHTS_UNHANDLED + "（配股本批不接入账，仅标记）"))
    db_session.commit()

    assert cas.missing_coverage_codes(db_session, ["600211.SH"]) == ["600211.SH"]

    # 同一只票在清单里且新鲜 → 仍算已覆盖（豁免来自新鲜度，不是标记行）
    cas._write_coverage({"600211.SH": {"status": "covered", "window": ["", ""],
                                       "checked_at": "2026-12-02T16:00:00"}})
    assert cas.missing_coverage_codes(db_session, ["600211.SH"]) == []


def test_missing_coverage_keeps_manual_rows_exempt(db_session):
    """真正的人工录入行（含不带备注的历史补录）仍无条件算已覆盖。"""
    db_session.add_all([
        CorporateAction(code="600211.SH", event_type="dividend",
                        ex_date=date(2026, 9, 15),
                        cash_per_share=Decimal("1.146"), note="手工核定"),
        CorporateAction(code="000001.SZ", event_type="dividend",
                        ex_date=date(2026, 9, 24),
                        cash_per_share=Decimal("0.25"), note=None),
    ])
    db_session.commit()

    assert cas.missing_coverage_codes(
        db_session, ["600211.SH", "000001.SZ", "300286.SZ"]) == ["300286.SZ"]


def test_missing_coverage_rechecks_auto_rows_after_expiry(db_session, monkeypatch):
    """自动行不再豁免新鲜度：同步过的票次日必须重新列为缺失。

    2026-12-01 修复前「事件表里任意一行 = 已覆盖」，导致新公告的分红/送转
    永远补不进库（实测 4420 只票核对时间冻结在 11-24/11-25）。
    """
    _FakeTQ.table = {"603187.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}
    cas.sync_corporate_actions(db_session, ["603187.SH"])
    assert cas.missing_coverage_codes(db_session, ["603187.SH"]) == []

    # 跨到下一个交易日：清单过期 → 即便表里已有 auto 行也必须重同步。
    # 日期必须相对「同步发生的当天」动态推算，写死 2026-12-08 会在当天及之后
    # 变成「同一天」（_last_settled_trade_day 15:05 后含今天）而误判为未过期；
    # 同时必须复用官方休市表（is_trading_day），仅跳周末会在元旦等法定休市日
    # 落到非交易日并回退到今天，导致假阴性。
    from core.tq.gate import is_trading_day

    next_day = datetime.now() + timedelta(days=1)
    for _ in range(30):
        if is_trading_day(next_day.date()):
            break
        next_day += timedelta(days=1)
    clock = next_day.replace(hour=16, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(cas, "_CLOCK", lambda: clock)
    assert cas.missing_coverage_codes(db_session, ["603187.SH"]) == ["603187.SH"]


def test_last_settled_trade_day_uses_holiday_calendar(monkeypatch):
    """法定休市日回退到最近交易日（与定时调度同源），避免新鲜度假阳性。"""
    holidays = {date(2026, 10, 1) + timedelta(days=i) for i in range(7)}
    monkeypatch.setattr("core.tq.gate.is_trading_day",
                        lambda d: d.weekday() < 5 and d not in holidays)
    monkeypatch.setattr(cas, "_CLOCK", lambda: datetime(2026, 10, 8, 10, 0))
    assert cas._last_settled_trade_day() == date(2026, 9, 30)
    monkeypatch.setattr(cas, "_CLOCK", lambda: datetime(2026, 10, 9, 15, 10))
    assert cas._last_settled_trade_day() == date(2026, 10, 9)


def test_sync_does_not_overwrite_manual_rows(db_session):
    """手工录入/修正的事件行优先：自动同步只更新自己写过的 auto 行。"""
    db_session.add(CorporateAction(code="603187.SH", event_type="dividend",
                                   ex_date=date(2026, 6, 11),
                                   cash_per_share=Decimal("0.30"), note="手工核定"))
    db_session.commit()
    _FakeTQ.table = {"603187.SH": _frame([
        {"Date": "2026-06-11", "Type": "1", "Bonus": 2.5,
         "AllotPrice": 0, "ShareBonus": 0, "Allotment": 0},
    ])}

    result = cas.sync_corporate_actions(db_session, ["603187.SH"])

    row = db_session.query(CorporateAction).filter_by(
        code="603187.SH", event_type="dividend").one()
    assert row.cash_per_share == Decimal("0.30")
    assert row.note == "手工核定"
    assert result["updated"] == 0


def test_coverage_boundary_reports_db_range_and_sync_freshness(db_session):
    db_session.add(StockPool(id=1, code="TQCS", name="成长精选"))
    db_session.add_all([
        StockPoolStock(pool_id=1, stock_code="603187.SH"),
        StockPoolStock(pool_id=1, stock_code="600211.SH"),
    ])
    db_session.add_all([
        CorporateAction(code="603187.SH", event_type="dividend",
                        ex_date=date(2026, 6, 11), cash_per_share=Decimal("0.25")),
        CorporateAction(code="603187.SH", event_type="split",
                        ex_date=date(1991, 5, 2), share_ratio=Decimal("0.4")),
    ])
    db_session.commit()
    cas._mark_coverage("603187.SH", "covered")

    summary = cas.coverage_summary(db_session, pool_ids=[1])
    boundary = summary["boundary"]

    assert boundary["upstream"]["provider"] == "tdx:get_divid_factors"
    assert "停复牌/退市/增发" in boundary["upstream"]["not_provided_note"]
    assert "弃配" in boundary["upstream"]["rights_policy"]
    assert boundary["events"]["total"] == 2
    assert boundary["events"]["first_ex_date"] == "1991-05-02"
    assert boundary["events"]["by_type"] == {"dividend": 1, "split": 1}
    assert boundary["events"]["by_year"] == [
        {"year": "1991", "count": 1}, {"year": "2026", "count": 1}]
    assert boundary["sync"]["scope"] == 2
    assert boundary["sync"]["never_synced"] == 1
    assert boundary["sync"]["window_note"].startswith("全历史")


# ---------------------------------------------------------------- 启动只读核对

class _NoWriteSession:
    """只读守卫：任何写库动作直接失败，用于证明启动核对零业务写库。"""

    def __init__(self, inner):
        self._inner = inner

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __getattr__(self, name):
        if name in ("add", "add_all", "commit", "flush", "delete", "merge"):
            raise AssertionError("启动只读核对不得写库：%s" % name)
        return getattr(self._inner, name)


def test_startup_readonly_check_records_gap_without_writes(db_session, monkeypatch,
                                                           tmp_path):
    monkeypatch.setattr(cas, "sync_state_path", lambda: tmp_path / "state.json")
    db_session.add(StockPool(id=1, code="TQCS", name="成长精选"))
    db_session.add_all([
        StockPoolStock(pool_id=1, stock_code="000001.SZ"),
        StockPoolStock(pool_id=1, stock_code="600211.SH"),
    ])
    db_session.commit()
    cas._mark_coverage("000001.SZ", "covered")

    result = cas.startup_readonly_check(
        session_factory=lambda: _NoWriteSession(db_session),
        now=datetime(2026, 12, 2, 16, 31))

    assert result["status"] == "ok"
    assert result["scope"]["codes"] == 2
    assert result["gap"]["missing"] == 1
    assert result["pending"]["codes"] == 1
    assert result["freshness"]["last_sync_at"] is None
    saved = cas.read_startup_check()
    assert saved["checked_at"] == "2026-12-02T16:31:00"
    assert saved["status"] == "ok"


def test_startup_readonly_check_never_blocks_startup(db_session, monkeypatch,
                                                     tmp_path):
    monkeypatch.setattr(cas, "sync_state_path", lambda: tmp_path / "state.json")

    def _boom():
        raise RuntimeError("db down")

    result = cas.startup_readonly_check(session_factory=_boom,
                                        now=datetime(2026, 12, 2, 16, 31))

    assert result["status"] == "failed"
    assert "db down" in result["error"]
    assert cas.read_startup_check()["status"] == "failed"


def test_sync_lock_is_exclusive_and_releases(monkeypatch, tmp_path):
    monkeypatch.setattr(cas, "sync_state_path", lambda: tmp_path / "state.json")

    assert cas.try_acquire_sync("t1") is True
    try:
        assert cas.try_acquire_sync("t2") is False
    finally:
        cas.release_sync()
    assert cas.try_acquire_sync("t3") is True
    cas.release_sync()


def test_trading_blackout_window(monkeypatch):
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: True)
    assert cas.in_trading_blackout(datetime(2026, 11, 24, 9, 15)) is True
    assert cas.in_trading_blackout(datetime(2026, 11, 24, 15, 5)) is True
    assert cas.in_trading_blackout(datetime(2026, 11, 24, 15, 6)) is False
    assert cas.in_trading_blackout(datetime(2026, 11, 24, 9, 14)) is False
    monkeypatch.setattr("core.tq.gate.is_trading_day", lambda d: False)
    assert cas.in_trading_blackout(datetime(2026, 11, 24, 10, 0)) is False

