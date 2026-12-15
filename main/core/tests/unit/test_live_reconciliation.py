"""批次4（C1 差异台账 + C2 现金流红冲 + C3 日期边界 + I2 接受柜台为准）单测。

覆盖的硬约束：
- 差异台账同一 `(session, type, code)` 的 pending 行复用（不逐次追加噪声）；
- 状态机 pending → accepted/resolved/ignored，已处理行不能再次处理；
- `position` + accept 写合成成交改虚拟持仓，价格优先请求值、其次 detail 的 `price=`；
- `cash`/`equity` + accept 只确认口径，不改虚拟现金；
- 现金流红冲是「反向补一笔 + 原行作废」，可审计、幂等、禁止套娃红冲；
- 现金流日期边界：未来日期拒绝、早于会话起账日仅显式 allow_backfill 放行；
- 差异台账默认开启（只留痕不改账；显式 false 时不写任何行）。
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, LiveCashFlow, LiveOutOfPoolDecision, LiveReconciliationDiff,
    LiveSession, LiveSessionPortfolio, LiveTrade, PoolChangeLog,
    PortfolioStrategy, StockPool, StockPoolMembership, StockPoolStock, Strategy,
)
from core.services import live_service
from core.engine.live_engine import LiveEngine

STOCK = "600000.SH"
STARTED = datetime(2026, 11, 1, 9, 0)


# ---------------- fixtures ----------------
def _db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    return SessionLocal()


def _seed(db, created_at=STARTED):
    db.add(StockPool(id=1, code="POOL1", name="池"))
    db.add(PortfolioStrategy(id=1, name="组合", stock_pool_id=1))
    db.add(Strategy(id=1, portfolio_id=1, name="策略",
                    formula_id=1, period="1m", role="independent"))
    db.add(LiveSession(id=1, name="会话", mode="live", status="stopped",
                       created_at=created_at))
    db.add(LiveSessionPortfolio(session_id=1, portfolio_strategy_id=1))
    db.commit()


# ---------------- C1：差异台账 ----------------
def test_diff_ledger_upserts_pending_and_computes_delta():
    db = _db()
    try:
        _seed(db)
        first = live_service.record_reconciliation_diff(
            db, 1, "position", portfolio_id=1, stock_code=STOCK,
            expected=1000, actual=1200, detail="direction=increase")
        assert Decimal(first["delta"]) == Decimal("200")
        second = live_service.record_reconciliation_diff(
            db, 1, "position", portfolio_id=1, stock_code=STOCK.lower(),
            expected=1000, actual=900, detail="direction=decrease")
        assert second["id"] == first["id"]  # 复用同一 pending 行
        assert Decimal(second["delta"]) == Decimal("-100")
        assert db.query(LiveReconciliationDiff).count() == 1

        data = live_service.list_reconciliation_diffs(db, 1)
        assert data["status_counts"] == {"pending": 1}
    finally:
        db.close()


def test_diff_ledger_refreshes_expected_column_on_reuse():
    """pending 行复用时 expected 也要更新，不能与 detail 里的口径打架。

    首见值 91,615.10 留在台账、detail 里写 73,095.30 会让同一行出现两个数；
    delta 一直按本次 expected/actual 计算，因此修正 expected 不改变已有 delta。
    """
    db = _db()
    try:
        _seed(db)
        first = live_service.record_reconciliation_diff(
            db, 1, "cash", expected=Decimal("91615.10"),
            actual=Decimal("90000.00"),
            detail="virtual=1;expected=91615.10;real=90000.00;diff=-1615.10")
        assert Decimal(first["expected"]) == Decimal("91615.10")

        second = live_service.record_reconciliation_diff(
            db, 1, "cash", expected=Decimal("73095.30"),
            actual=Decimal("73500.00"),
            detail="virtual=1;expected=73095.30;real=73500.00;diff=404.70")
        assert second["id"] == first["id"]
        assert Decimal(second["expected"]) == Decimal("73095.30")   # 与 detail 一致
        assert Decimal(second["actual"]) == Decimal("73500.00")
        assert Decimal(second["delta"]) == Decimal("404.70")        # 仍按本次口径

        row = db.query(LiveReconciliationDiff).one()
        assert Decimal(row.expected) == Decimal("73095.30")         # 历史行已纠正
        assert "expected=73095.30" in row.detail
        assert db.query(LiveReconciliationDiff).count() == 1
    finally:
        db.close()


def test_diff_resolve_state_machine_rejects_second_action():
    db = _db()
    try:
        _seed(db)
        row = live_service.record_reconciliation_diff(
            db, 1, "cash", expected=10000, actual=9000, detail="diff=-1000")
        out, err = live_service.resolve_reconciliation_diff(
            db, 1, row["id"], "ignore", resolution="柜台延迟，非真实差异")
        assert err is None and out["status"] == "ignored"
        again, err2 = live_service.resolve_reconciliation_diff(
            db, 1, row["id"], "accept")
        assert again is None and "已处理" in err2
    finally:
        db.close()


def test_diff_accept_position_writes_synthetic_trade_from_price_hint():
    db = _db()
    try:
        _seed(db)
        row = live_service.record_reconciliation_diff(
            db, 1, "position", portfolio_id=1, stock_code=STOCK,
            expected=1000, actual=1200, detail="price=10.5")
        out, err = live_service.resolve_reconciliation_diff(
            db, 1, row["id"], "accept")
        assert err is None and out["status"] == "accepted"
        trade = db.query(LiveTrade).one()
        assert trade.quantity == 200 and trade.trade_type == "BUY"
        assert Decimal(str(trade.price)) == Decimal("10.5")
    finally:
        db.close()


def test_diff_accept_position_without_price_is_rejected():
    db = _db()
    try:
        _seed(db)
        row = live_service.record_reconciliation_diff(
            db, 1, "position", portfolio_id=1, stock_code=STOCK,
            expected=1000, actual=1200)
        out, err = live_service.resolve_reconciliation_diff(
            db, 1, row["id"], "accept")
        assert out is None and "无法确定改账价格" in err
        assert db.query(LiveReconciliationDiff).one().status == "pending"
    finally:
        db.close()


def test_diff_accept_cash_and_equity_do_not_touch_ledger():
    db = _db()
    try:
        _seed(db)
        for diff_type in ("cash", "equity"):
            row = live_service.record_reconciliation_diff(
                db, 1, diff_type, expected=10000, actual=9000)
            out, err = live_service.resolve_reconciliation_diff(
                db, 1, row["id"], "accept")
            assert err is None and out["status"] == "accepted"
        assert db.query(LiveTrade).count() == 0
    finally:
        db.close()


def test_diff_ledger_default_on_and_can_be_disabled(monkeypatch):
    """P1-2（2026-11-24）：差异台账默认开启（只留痕不改账），可显式关闭。"""
    from core.engine import live_engine as le

    class _Shim:
        _db_session_factory = None
        _diff_ledger_enabled = LiveEngine._diff_ledger_enabled
        _note_reconciliation_diff = LiveEngine._note_reconciliation_diff

    shim = _Shim()
    monkeypatch.setattr(le, "load_config", lambda: {"tq_trade": {}})
    assert shim._diff_ledger_enabled() is True

    monkeypatch.setattr(
        le, "load_config",
        lambda: {"tq_trade": {"reconciliation_ledger_enabled": False}})
    assert shim._diff_ledger_enabled() is False
    # 关闭时写入函数第一行返回，不触碰数据库
    shim._note_reconciliation_diff("cash", expected=1, actual=2)


# ---------------- C2：现金流红冲 ----------------
def test_cash_flow_reverse_is_append_only_and_idempotent():
    db = _db()
    try:
        _seed(db)
        row, err = live_service.record_cash_flow(db, 1, 1, "deposit", 10000)
        assert err is None
        rev, err = live_service.reverse_cash_flow(db, 1, row["id"], note="录错金额")
        assert err is None and rev["amount"] == "-10000.00"

        original = db.query(LiveCashFlow).filter_by(id=row["id"]).one()
        assert original.voided is True
        assert original.reversed_by_id == rev["id"]
        assert live_service.cash_flow_net_inflow(db, 1)[1] == Decimal("0.00")

        again, err2 = live_service.reverse_cash_flow(db, 1, row["id"])
        assert again is None and "已被红冲" in err2
        nested, err3 = live_service.reverse_cash_flow(db, 1, rev["id"])
        assert nested is None and "红冲行" in err3
    finally:
        db.close()


# ---------------- C3：现金流日期边界 ----------------
def test_cash_flow_rejects_future_date():
    db = _db()
    try:
        _seed(db)
        future = (datetime.now() + timedelta(days=1)).date()
        row, err = live_service.record_cash_flow(
            db, 1, 1, "deposit", 1000, flow_date=future)
        assert row is None and "不能晚于今天" in err
    finally:
        db.close()


def test_cash_flow_pre_start_requires_allow_backfill():
    db = _db()
    try:
        _seed(db)
        row, err = live_service.record_cash_flow(
            db, 1, 1, "deposit", 1000, flow_date="2026-10-01")
        assert row is None and "早于会话起账日" in err

        row, err = live_service.record_cash_flow(
            db, 1, 1, "deposit", 1000, flow_date="2026-10-01",
            allow_backfill=True)
        assert err is None and row["flow_date"] == "2026-10-01"
    finally:
        db.close()


# ---------------- C4：每日对账日报 ----------------
def test_report_upsert_overwrites_same_day_and_lists():
    db = _db()
    try:
        _seed(db)
        payload = {
            "report_date": date(2026, 11, 18), "engine": "tdx_tq",
            "positions_total": 3, "positions_matched": 2, "positions_diff": 1,
            "cash_expected": "1000", "cash_actual": "1100", "cash_diff": "100",
            "equity_expected": "5000", "equity_actual": "5100",
            "equity_deviation_pct": "0.02", "order_count": 4, "trade_count": 3,
            "detail": {"position_diffs": [{"stock_code": STOCK}]},
        }
        row, err = live_service.upsert_reconciliation_report(db, 1, payload)
        assert err is None
        assert row["report_date"] == "2026-11-18"
        assert row["cash_diff"] == "100.00"
        assert row["detail"]["position_diffs"][0]["stock_code"] == STOCK

        row2, err2 = live_service.upsert_reconciliation_report(
            db, 1, dict(payload, order_count=9))
        assert err2 is None
        assert row2["id"] == row["id"] and row2["order_count"] == 9
        assert len(live_service.list_reconciliation_reports(db, 1)) == 1
        assert live_service.list_reconciliation_reports(db, 999) is None
    finally:
        db.close()


def test_report_requires_existing_session():
    db = _db()
    try:
        _seed(db)
        row, err = live_service.upsert_reconciliation_report(db, 999, {})
        assert row is None and err == "资源不存在"
    finally:
        db.close()


# ---------------- I3：池外外部仓处置 ----------------
def test_out_of_pool_include_adds_pool_member_and_pit_range():
    db = _db()
    try:
        _seed(db)
        ps = db.query(PortfolioStrategy).filter_by(id=1).one()
        ps.pool_pit_enabled = True
        db.commit()

        row, err = live_service.record_out_of_pool_decision(
            db, 1, STOCK, "include", portfolio_id=1, note="纳入风控")
        assert err is None
        assert row["action"] == "include" and row["pool_id"] == 1
        assert (db.query(StockPoolStock)
                .filter_by(pool_id=1, stock_code=STOCK).count() == 1)
        ms = db.query(StockPoolMembership).filter_by(
            pool_id=1, stock_code=STOCK).one()
        assert ms.effective_to is None and ms.source == "manual"
        # 纳入也记成分变更：版本升级 + added 明细可追溯
        change = db.query(PoolChangeLog).filter_by(pool_id=1).one()
        assert change.source == "manual_include" and change.added == [STOCK]
        assert db.get(StockPool, 1).member_version == 1

        again, err2 = live_service.record_out_of_pool_decision(
            db, 1, STOCK, "include", portfolio_id=1)
        assert err2 is None and again["id"] == row["id"]
        assert db.query(LiveOutOfPoolDecision).count() == 1
        assert db.query(StockPoolStock).count() == 1
        assert db.query(StockPoolMembership).count() == 1
        assert db.query(PoolChangeLog).count() == 1  # 重复纳入零写入
    finally:
        db.close()


def test_out_of_pool_ignore_upserts_and_engine_reloads():
    db = _db()
    try:
        _seed(db)
        row, err = live_service.record_out_of_pool_decision(
            db, 1, STOCK.lower(), "ignore", note="长期不动")
        assert err is None and row["action"] == "ignore"
        again, err2 = live_service.record_out_of_pool_decision(
            db, 1, STOCK, "ignore", note="长期不动-2")
        assert err2 is None and again["id"] == row["id"]
        assert again["note"] == "长期不动-2"

        class _Shim:
            session_id = 1
            _out_of_pool_ignored: set = set()
            _out_of_pool_ignored_loaded = False
            _pool_codes_by_portfolio: dict = {}
            _out_of_pool_reported = {STOCK}

            reload_out_of_pool_decisions = LiveEngine.reload_out_of_pool_decisions
            include_pool_code = LiveEngine.include_pool_code

        shim = _Shim()
        shim.reload_out_of_pool_decisions(db)
        assert STOCK in shim._out_of_pool_ignored

        shim.include_pool_code(1, STOCK)
        assert STOCK not in shim._out_of_pool_ignored
        assert STOCK in shim._pool_codes_by_portfolio[1]
        assert shim._out_of_pool_reported == set()

        listed = live_service.list_out_of_pool_decisions(db, 1)
        assert len(listed) == 1 and listed[0]["action"] == "ignore"
        assert live_service.list_out_of_pool_decisions(db, 999) is None
    finally:
        db.close()


def test_out_of_pool_include_validates_portfolio():
    db = _db()
    try:
        _seed(db)
        row, err = live_service.record_out_of_pool_decision(
            db, 1, STOCK, "include", portfolio_id=999)
        assert row is None and err == "组合不在该会话中"
        bad, err2 = live_service.record_out_of_pool_decision(
            db, 1, STOCK, "drop")
        assert bad is None and "include / ignore" in err2
    finally:
        db.close()




def test_nested_observation_writes_reuse_ambient_session(tmp_path):
    """外层未提交事务内写台账/risk 事件：复用同连接 savepoint，不另开 session 自锁。

    回归 2026-12-15：_capture_account_snapshot 持未提交事务期间，差异台账另开
    SessionLocal 写主库 → 等 busy_timeout(5s) 后 database is locked 丢行。
    """
    from datetime import datetime
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from core.engine.live_engine import _ambient_write_session
    from core.models import LiveAccountSnapshot, LiveDecisionEvent, StockPool

    db_path = tmp_path / "ambient.db"
    eng_db = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 1},
    )
    Base.metadata.create_all(eng_db)
    SessionLocal = sessionmaker(bind=eng_db, expire_on_commit=False)

    outer = SessionLocal()
    try:
        _seed(outer)
        # 外层先写一行不提交 → 真实持有 SQLite 写锁（旧逻辑会在此自锁）
        outer.add(StockPool(id=99, code="HOLD", name="未提交写"))
        outer.flush()
        outer.add(LiveAccountSnapshot(
            live_session_id=1, engine="tdx", captured_at=datetime.now(),
            created_at=datetime.now(), total_asset=100000, available_cash=50000,
            market_value=50000))

        def _boom():
            raise AssertionError("ambient 路径不应另开数据库会话")

        class _Shim:
            session_id = 1
            _db_session_factory = staticmethod(_boom)

            def _diff_ledger_enabled(self):
                return True

        shim = _Shim()
        shim._note_reconciliation_diff = LiveEngine._note_reconciliation_diff.__get__(shim)
        shim._persist_risk_decision = LiveEngine._persist_risk_decision.__get__(shim)

        with _ambient_write_session(outer):
            shim._note_reconciliation_diff(
                "cash", expected=90000, actual=91000, detail="测试未提交")
            shim._persist_risk_decision({
                "gate": "cash_diff", "layer": "risk", "action": "notice",
                "message": "嵌套落库测试",
            })

        # 嵌套调用不得提前 commit 外层事务（另一连接此时看不到）
        reader = SessionLocal()
        try:
            assert reader.query(LiveReconciliationDiff).count() == 0
            assert reader.query(LiveDecisionEvent).filter_by(gate="cash_diff").count() == 0
        finally:
            reader.close()

        outer.commit()
        reader = SessionLocal()
        try:
            diff = reader.query(LiveReconciliationDiff).one()
            assert diff.diff_type == "cash" and diff.stock_code is None
            assert Decimal(str(diff.delta)) == Decimal("1000")
            ev = reader.query(LiveDecisionEvent).filter_by(gate="cash_diff").one()
            assert ev.message == "嵌套落库测试"
        finally:
            reader.close()
        # 外层不再登记线程会话
        assert getattr(__import__("core.engine.live_engine", fromlist=["_AMBIENT_WRITE_SESSION"])._AMBIENT_WRITE_SESSION, "session", None) is None
    finally:
        outer.close()
        eng_db.dispose()
