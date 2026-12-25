"""外部信号单：分阶段去重 / 台账留档 / 收盘复核 / 股数预演 单测。

覆盖 2026-11-30 需求：
1. 预览逐行判定（公式不匹配、非当日、超新鲜度、已导入、坏行、表头）；
2. 信号槽分阶段口径：已注入后同槽只留档（superseded），价差超
   max(3 跳, 1%) 只告警一次；原始行与拒绝原因落库；
3. 周期映射（按子策略周期注入，日内时段外明确拒绝）；
4. 15:06 收盘复核 reconfirmed / disappeared / unverified，disappeared 不撤单；
5. 预计股数/占用资金/名额占用（与真实下单同一套参数）。
"""
import logging
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.bar_poller import BarPoller
from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher
from core.engine.live.external_signal_source import preview_signal_text
from core.engine.live.external_signal_records import (
    mark_slot_injected, record_trigger, touch_slot, trigger_status,
)
from core.engine.live_engine import LiveEngine
from core.engine.portfolio import Portfolio
from core.engine.risk_manager import PortfolioRiskManager, StrategyRiskManager
from core.engine.strategy_context import StrategyContext
from core.models import (
    Base, LiveExternalSignal, LiveExternalSignalSlot, LiveOrder, LiveSession,
)
from core.services import live_service
from tq_iquant_shared.constants import SignalType


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    return SessionLocal, engine


class _Recorder:
    requests = []

    def handler(self, request):
        path = request.url.path
        if path == "/order":
            return httpx.Response(200, json={"ok": True})
        if path == "/ping":
            return httpx.Response(200, json={"ok": True})
        if path == "/positions":
            return httpx.Response(200, json={"ok": True, "data": []})
        return httpx.Response(404, json={"ok": False, "error": "unknown"})


def _portfolio(period="1m", pool=None, max_positions=5):
    pm = PortfolioRiskManager(
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"))
    port = Portfolio(
        portfolio_id=1, initial_capital=Decimal("100000"), risk_manager=pm)
    ctx = StrategyContext(
        strategy_id=1, period=period,
        capital_ratio=Decimal("0.6"), max_positions=max_positions,
        single_open_ratio=Decimal("0.1"),
    )
    ctx.formula_signals = [
        {"signal_name": "open_sig", "signal_type": SignalType.OPEN,
         "trigger_value": 1},
    ]
    ctx.formula_name = "分时突击"
    ctx.stock_pool = pool
    ctx.strategy_risk = StrategyRiskManager(
        stop_loss_ratio=Decimal("0.05"),
        take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    )
    port.strategies.append(ctx)
    return port, ctx


def _row(code, name, minute, price, formula="分时突击", pct="1.00%"):
    return "\t".join([code, name, minute, price, pct, "100", formula]) + "\t"


def _engine(tmp_path, factory, port, name="BDXH.txt", now=None):
    path = tmp_path / name
    rec = _Recorder()
    disp = HttpBridgeDispatcher(
        base_url="http://127.0.0.1:8790",
        client=httpx.Client(transport=httpx.MockTransport(rec.handler)))
    eng = LiveEngine(
        session_id=1, portfolios=[port], dispatcher=disp,
        bar_poller=BarPoller(disp, ["600000.SH"], period="1m", count=10),
        db_session_factory=factory, signal_file_path=str(path),
        formula_by_strategy={1: "分时突击"})
    fixed_now = now or datetime(2026, 11, 20, 9, 50)
    eng._signal_source._clock = lambda: fixed_now
    eng._signal_source._last_read_time = fixed_now.replace(minute=45)
    return eng, path


def _append(path, line: str):
    with open(path, "ab") as f:
        f.write((line + "\r\n").encode("gbk"))


def _orders(factory):
    db = factory()
    try:
        return db.query(LiveOrder).order_by(LiveOrder.id).all()
    finally:
        db.close()


def test_zero_order_injection_is_gate_blocked_and_retryable(tmp_path):
    """P0-1 回归：注入后没有委托 → 台账非 injected、槽可重试、资金释放后能再下单。"""
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    # 资金不足：真实账户可用只有 3000 元，低于目标份额 6000 的 80% 门槛
    eng._latest_account_cash = Decimal("3000")
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:50", "9.30"))
    eng._tick_external_signals()

    assert _orders(factory) == []          # /order 一次都没打
    db = factory()
    try:
        slot = db.query(LiveExternalSignalSlot).one()
        assert slot.status == "pending", "零委托不得写 injected 占槽"
        assert "未产生委托" in slot.status_reason
        assert "资金不足" in slot.status_reason, "原因必须落到台账，不只在决策事件里"
        assert slot.injected_at is None
        row = db.query(LiveExternalSignal).one()
        assert row.status == "gate_blocked"
        assert "资金不足" in row.reason
    finally:
        db.close()

    # 资金释放后同槽新触发 → 有限次重试成功，落委托 + 台账 injected
    eng._latest_account_cash = Decimal("100000")
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:52", "9.30"))
    eng._tick_external_signals()

    orders = _orders(factory)
    assert len(orders) == 1
    db = factory()
    try:
        slot = db.query(LiveExternalSignalSlot).one()
        assert slot.status == "injected"
        assert slot.injected_at is not None
        rows = db.query(LiveExternalSignal).order_by(LiveExternalSignal.id).all()
        assert [r.status for r in rows] == ["gate_blocked", "injected"]
        assert rows[1].order_ids and str(orders[0].id) in rows[1].order_ids
    finally:
        db.close()


def test_zero_order_gate_retry_capped(tmp_path):
    """P0-1：同一槽零委托重试有上限，达到后当日不再重复驱动 _handle_bar。"""
    from core.engine import live_engine as _le

    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    port.account.cash = Decimal("1000")
    calls = []
    original = eng._handle_bar
    eng._handle_bar = lambda *a, **k: (calls.append(1), original(*a, **k))[1]

    limit = _le._EXTERNAL_GATE_RETRY_LIMIT
    for i in range(limit + 2):
        _append(path, _row("600000", "浦发银行", "2026-11-20 09:%02d" % (50 + i),
                           "9.30"))
        eng._tick_external_signals()

    # 首轮 + limit 次重试驱动 _handle_bar；之后只留台账，不再空转
    assert len(calls) == limit
    assert _orders(factory) == []
    db = factory()
    try:
        slot = db.query(LiveExternalSignalSlot).one()
        assert slot.status == "pending"
        rows = db.query(LiveExternalSignal).order_by(LiveExternalSignal.id).all()
        assert all(r.status == "gate_blocked" for r in rows)
        assert "不再重试" in rows[-1].reason
    finally:
        db.close()


def test_preview_signal_text_statuses():
    text = "\n".join([
        "代码\t名称\t时间\t价格\t涨幅\t现量\t公式",
        _row("600000", "浦发银行", "2026-11-20 09:50", "9.30"),
        _row("600001", "邯郸钢铁", "2026-11-20 09:50", "4.20", formula="别的公式"),
        _row("600002", "齐鲁石化", "2026-11-19 14:00", "5.00"),
        _row("600003", "东北高速", "2026-11-20 09:40", "3.00"),
        _row("600004", "白云机场", "2026-11-20 09:51", "8.00"),
        "60000x\t坏代码\t2026-11-20 09:50\t1.00\t0%\t0\t分时突击",
    ])
    known = {("600004", "分时突击", datetime(2026, 11, 20, 9, 51), "")}
    rows = preview_signal_text(
        text, {"分时突击"}, now=datetime(2026, 11, 20, 9, 55),
        lookback_seconds=300, known_keys=known)
    statuses = [r["status"] for r in rows]
    assert statuses == [
        "header", "ok", "formula_mismatch", "not_today", "stale", "duplicate",
        "parse_error",
    ]
    assert "已导入过" in rows[5]["reason"]
    assert rows[2]["reason"].startswith("公式名")


def test_staged_dedup_superseded_and_drift(tmp_path, caplog):
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:50", "9.30"))
    with caplog.at_level(logging.INFO):
        eng._tick_external_signals()
    assert len(_orders(factory)) == 1

    # 同槽后到，价差 0.30 > max(3 跳,1%)=max(0.03,0.093) → 不再下单 + 漂移告警一次
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:51", "9.60"))
    with caplog.at_level(logging.INFO):
        eng._tick_external_signals()
    assert len(_orders(factory)) == 1
    assert "价格漂移" in caplog.text

    db = factory()
    try:
        slot = db.query(LiveExternalSignalSlot).one()
        assert slot.status == "injected"
        assert slot.trigger_count == 2
        assert slot.superseded_count == 1
        assert slot.drift_alerted is True
        assert slot.injected_price == Decimal("9.30")
        rows = db.query(LiveExternalSignal).order_by(LiveExternalSignal.id).all()
        assert [r.status for r in rows] == ["injected", "superseded"]
        assert rows[0].raw_line and "600000" in rows[0].raw_line
        assert rows[1].reason and "只留档" in rows[1].reason
    finally:
        db.close()

    # 再晚到一条同槽：漂移告警只发一次
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:52", "9.70"))
    with caplog.at_level(logging.INFO):
        eng._tick_external_signals()
    assert caplog.text.count("价格漂移") == 1


def test_rejection_reasons_persisted(tmp_path):
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    # 池外且无持仓 → out_of_scope（文件轮询）
    _append(path, _row("300456", "赛微电子", "2026-11-20 09:50", "37.61"))
    eng._tick_external_signals()
    # 公式名不匹配只会出现在手动导入（文件源按会话公式名过滤）→ no_strategy
    eng.import_external_signals([{
        "code": "600000", "name": "浦发银行",
        "time": datetime(2026, 11, 20, 9, 50), "price": Decimal("9.30"),
        "formula_name": "别的公式", "raw": "600000\t浦发银行",
    }], source="manual")
    db = factory()
    try:
        by_code = {
            r.code: r for r in db.query(LiveExternalSignal).all()
        }
        assert by_code["300456"].status == "out_of_scope"
        assert "股票池" in by_code["300456"].reason
        assert by_code["600000"].status == "no_strategy"
    finally:
        db.close()


def test_intraday_period_outside_session_rejected(tmp_path, caplog):
    factory, _ = _db_factory()
    port, _ = _portfolio(period="30m", pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    # 时钟固定在 09:16（在新鲜度窗口内），信号 09:15 属 30m 子策略盘前时段外
    eng._signal_source._clock = lambda: datetime(2026, 11, 20, 9, 16)
    eng._signal_source._last_read_time = datetime(2026, 11, 20, 9, 15)
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:15", "9.30"))
    with caplog.at_level(logging.INFO):
        eng._tick_external_signals()
    assert _orders(factory) == []
    db = factory()
    try:
        row = db.query(LiveExternalSignal).one()
        assert row.period == "30m"
        assert row.status == "gate_blocked"
        assert "不在该周期可下单时段" in row.reason
    finally:
        db.close()


def test_close_verification_reconfirmed_disappeared_unverified(tmp_path):
    factory, _ = _db_factory()
    port, _ = _portfolio(period="1d", pool={"600000.SH"})
    eng, _path = _engine(tmp_path, factory, port)

    def _slot(code, price):
        slot = touch_slot(
            factory, 1, symbol=code, trade_date=datetime(2026, 11, 20).date(),
            direction="buy", formula_name="分时突击", period="1d",
            signal_time=datetime(2026, 11, 20, 10, 0), price=price)
        mark_slot_injected(factory, slot["id"], price,
                           datetime(2026, 11, 20, 10, 0))
        return slot["id"]

    keep = _slot("600000.SH", "9.30")
    gone = _slot("600001.SH", "4.20")
    unknown = _slot("600002.SH", "5.00")

    class _Formula:
        def compute(self, name, arg, codes, **kwargs):
            if codes[0] == "600002.SH":
                raise RuntimeError("通道不可用")
            return {"raw": codes[0]}

    eng.market_data._tq_formula = _Formula()
    eng.market_data._extract_latest_signal = lambda raw, code: (
        [{"name": "open_sig", "value": 1}] if code == "600000.SH"
        else [{"name": "open_sig", "value": 0}])

    eng._maybe_verify_external_signals(now=datetime(2026, 11, 20, 15, 6))
    db = factory()
    try:
        got = {r.id: r for r in db.query(LiveExternalSignalSlot).all()}
        assert got[keep].verify_status == "reconfirmed"
        assert got[gone].verify_status == "disappeared"
        assert "未撤单" in got[gone].verify_reason
        assert got[unknown].verify_status == "unverified"
    finally:
        db.close()
    # 复核不产生/撤销任何委托
    assert _orders(factory) == []


def test_sizing_preview_uses_strategy_parameters(tmp_path):
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, _path = _engine(tmp_path, factory, port)
    rows = eng.preview_external_sizing({
        "code": "600000", "formula_name": "分时突击", "price": 9.30,
        "time": datetime(2026, 11, 20, 9, 50),
    })
    assert len(rows) == 1
    item = rows[0]
    # capital_ratio 0.6 × 100000 = 60000；单票 0.1 → 6000 / 9.30 → 645.16
    # → 整手 600 股；占用 5580 元；名额 0/5
    assert item["buy_quantity"] == 600
    assert item["buy_amount"] == 5580.0
    assert item["positions_used"] == 0
    assert item["max_positions"] == 5
    assert "预计买入 600 股" in item["note"]


def test_external_bar_does_not_run_risk_checks(tmp_path, monkeypatch):
    """外部合成 bar 只驱动信号、不跑风控（skip_external_risk 护栏）。"""
    from core.engine.event import BarEvent
    from core.engine.position import Position

    factory, _ = _db_factory()
    port, ctx = _portfolio(pool={"600000.SH"})
    pos = Position("600000.SH")
    pos.buy(1000, Decimal("10"), trade_time=datetime(2026, 11, 19, 14, 0))
    pos.platform_quantity = 1000
    pos.highest_price = Decimal("10")
    ctx.positions["600000.SH"] = pos
    eng, path = _engine(tmp_path, factory, port)
    calls = []
    monkeypatch.setattr(
        port, "_check_risks",
        lambda *a, **k: (calls.append(1), [])[1])
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:50", "5.00"))
    eng._tick_external_signals()
    assert calls == []  # 外部合成 bar 不评估止损/止盈/移动止损

    # 对照：普通行情 bar 仍照常跑风控
    bar = BarEvent(
        stocks={"600000.SH": {"open": Decimal("5"), "high": Decimal("5"),
                              "low": Decimal("5"), "close": Decimal("5"),
                              "volume": 100}},
        bar_time=datetime(2026, 11, 20, 9, 51), period="1m",
    )
    port.on_bar(bar, signal_cache=eng.signal_cache, period="1m")
    assert calls


def test_service_preview_and_import_guards(tmp_path):
    """服务层：只读预览逐行结论；未运行/未启用外部信号模式时导入被明确拒绝。"""
    factory, _ = _db_factory()
    db = factory()
    try:
        db.add(LiveSession(
            id=1, name="外部信号会话", mode="live", engine="tdx",
            execution_mode="auto", status="stopped",
            signal_file_path=str(tmp_path / "BDXH.txt")))
        db.commit()
        recent = (datetime.now() - timedelta(minutes=1)).strftime(
            "%Y-%m-%d %H:%M")
        content = "\n".join([
            _row("600000", "浦发银行", recent, "9.30"),
            _row("600001", "邯郸钢铁", recent, "4.20", formula="别的公式"),
        ])
        preview = live_service.preview_external_signals(
            db, 1, {1: _engine(tmp_path, factory, _portfolio(
                pool={"600000.SH"})[0])[0]}, content=content)
        assert preview is not None
        assert [r["status"] for r in preview["rows"]] == [
            "ok", "formula_mismatch"]
        assert "动态 K 线" in preview["risk_notice"]
        ok_flag, payload = live_service.import_external_signals(
            db, 1, {}, content=content)
        assert ok_flag is False
        assert payload[0] == 409  # 会话未运行：要求真实注入
    finally:
        db.close()


def test_board_service_exposes_rows_and_reasons(tmp_path, monkeypatch):
    # 固定到交易日 2026-11-20（周五）09:50：真实日期落在周末/节假日时，
    # 注入闸门会判「非交易日」直接 gate_blocked；看板又按 now_shanghai()
    # 取「今日」过滤台账——两处都要固定，才能消除环境依赖。
    fixed_now = datetime(2026, 11, 20, 9, 50)
    monkeypatch.setattr("core.engine.live_engine.now_shanghai", lambda: fixed_now)
    monkeypatch.setattr("core.services.live_service.now_shanghai", lambda: fixed_now)
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port, now=fixed_now)
    eng.ctx.clock = lambda: fixed_now
    _append(path, _row("600000", "浦发银行",
                       fixed_now.strftime("%Y-%m-%d %H:%M"), "9.30"))
    eng._tick_external_signals()
    db = factory()
    try:
        db.add(LiveSession(id=1, name="外部信号会话", mode="live",
                           engine="tdx", execution_mode="auto", status="stopped",
                           signal_file_path=str(path)))
        db.commit()
        data = live_service.external_signal_board(db, 1, {1: eng})
        assert data is not None
        assert data["status"]["running"] is True
        assert data["rows"][0]["status"] == "injected"
        assert data["rows"][0]["sizing"][0]["buy_quantity"] > 0
        assert data["slots"][0]["trigger_count"] == 1
        assert "动态 K 线" in data["risk_notice"]
    finally:
        db.close()


# --------------------------------------------------------------------------
# 分槽第 1+2 步（2026-12-25）：台账写 strategy_id，但去重/槽锁仍走旧键
# --------------------------------------------------------------------------

def test_new_rows_carry_strategy_id_dedup_still_old_key(tmp_path):
    """新增槽/行带 strategy_id；判重仍按旧键，行为与改前一致。"""
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    # 开关默认关闭：读键不含 strategy_id（判重/槽锁保持旧键）
    assert eng._ext_slot_per_strategy is False
    assert eng._ext_slot_read_strategy_id(1) is None

    _append(path, _row("600000", "浦发银行", "2026-11-20 09:50", "9.30"))
    eng._tick_external_signals()
    assert len(_orders(factory)) == 1
    db = factory()
    try:
        slot = db.query(LiveExternalSignalSlot).one()
        assert slot.strategy_id == 1, "新增槽行必须带归属策略"
        row = db.query(LiveExternalSignal).one()
        assert row.strategy_id == 1, "新增触发行必须带归属策略"
    finally:
        db.close()

    # 同槽后到一条：旧键（会话+代码+交易日+方向+公式/周期）判重照旧
    _append(path, _row("600000", "浦发银行", "2026-11-20 09:51", "9.30"))
    eng._tick_external_signals()
    assert len(_orders(factory)) == 1
    db = factory()
    try:
        assert db.query(LiveExternalSignalSlot).one().superseded_count == 1
        rows = db.query(LiveExternalSignal).order_by(LiveExternalSignal.id).all()
        assert [r.status for r in rows] == ["injected", "superseded"]
        assert all(r.strategy_id == 1 for r in rows)
    finally:
        db.close()


def test_legacy_null_strategy_rows_still_dedup_on_old_key(tmp_path):
    """升级前存量行 strategy_id 为 NULL：旧键判重必须照旧命中。"""
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, path = _engine(tmp_path, factory, port)
    sig_time = datetime(2026, 11, 20, 9, 50)
    slot = touch_slot(
        factory, 1, symbol="600000.SH", trade_date=sig_time.date(),
        direction="buy", formula_name="分时突击", period="1m",
        signal_time=sig_time, price=Decimal("9.30"))
    mark_slot_injected(factory, slot["id"], Decimal("9.30"), sig_time)
    # 存量原始行：strategy_id 为 NULL（模拟升级前落库的数据）。代码按文件原文
    # 落库（未归一），与引擎写入口径一致。
    db = factory()
    try:
        db.add(LiveExternalSignal(
            live_session_id=1, slot_id=slot["id"], source="file",
            raw_line="存量行", code="600000", name="浦发银行",
            formula_name="分时突击", period="1m", signal_time=sig_time,
            price=Decimal("9.30"), direction="buy", status="injected",
            reason="存量行", order_ids=None, strategy_id=None))
        db.commit()
        assert db.query(LiveExternalSignalSlot).one().strategy_id is None
    finally:
        db.close()

    _append(path, _row("600000", "浦发银行", "2026-11-20 09:50", "9.30"))
    eng._tick_external_signals()
    # 同一物理行（旧键命中存量行）→ 判重：不再注入、不新增行、不重复计数
    assert _orders(factory) == []
    db = factory()
    try:
        rows = db.query(LiveExternalSignal).all()
        assert len(rows) == 1
        assert rows[0].status == "injected"
        assert rows[0].strategy_id is None
        slot_row = db.query(LiveExternalSignalSlot).one()
        assert slot_row.trigger_count == 1
        assert slot_row.superseded_count == 0
    finally:
        db.close()


def test_slot_read_key_only_narrows_when_switch_on(tmp_path):
    """开关关闭时任何查询结果不变；打开（第三步）才按 strategy_id 收窄。"""
    factory, _ = _db_factory()
    port, _ = _portfolio(pool={"600000.SH"})
    eng, _path = _engine(tmp_path, factory, port)
    assert eng._ext_slot_read_strategy_id(7) is None
    sig = {"code": "600000.SH", "formula_name": "分时突击",
           "time": datetime(2026, 11, 20, 9, 50)}
    record_trigger(
        factory, 1, sig, source="file", direction="buy", period="1m",
        status="injected", row_strategy_id=1)
    # 默认读口径（旧键）：带 strategy_id 的行、NULL 行都能命中
    assert trigger_status(factory, 1, sig, "1m", "buy") == "injected"
    assert trigger_status(factory, 1, sig, "1m", "buy",
                          strategy_id=1) == "injected"
    # 只有显式传了别的策略（第三步开关打开后才会发生）才查不到
    assert trigger_status(factory, 1, sig, "1m", "buy",
                          strategy_id=99) is None
    eng._ext_slot_per_strategy = True
    assert eng._ext_slot_read_strategy_id(7) == 7

