"""资金快照缺失超时告警（问题 F，2026-12-23）。

背景（2026-12-22 日志）：柜台持续返回「资金账户未登录或不存在」，
``_capture_account_snapshot`` 反复跳过快照，但只有首条 WARNING（之后降 DEBUG），
工作台无任何可见提示；直到账户可信度闸（120s）静默停掉新开仓才间接暴露。

本文件锁定：连续缺失 ≥ 60s 起可见告警（risk 事件落库 + WARNING），10 分钟节流，
恢复后清零；不改账、不改任何交易判定。
"""
import time

from core.models import LiveDecisionEvent
from core.tests.unit.test_live_engine import (
    _db_factory,
    _make_dispatcher,
    _make_engine,
    _portfolio_single,
    _Recorder,
)


def _engine(factory, port):
    rec = _Recorder()
    disp, _ = _make_dispatcher(rec)
    return _make_engine(disp, factory, port), disp


def test_no_alert_before_timeout():
    """缺失不足 60s → 只有内部计时，不告警（避免正常抖动刷屏）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    engine, _ = _engine(factory, port)
    risks = []
    engine._emit = lambda kind, payload: risks.append((kind, payload))

    engine._note_cash_snapshot_missing("资金账户未登录或不存在")

    assert risks == []
    assert engine._cash_snapshot_missing_since is not None


def test_alert_after_timeout_persisted_and_throttled():
    """连续缺失超过 60s → 一条 risk 事件（落库）+ WARNING；10 分钟内不重复。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    engine, _ = _engine(factory, port)
    risks = []
    engine._emit = lambda kind, payload: risks.append((kind, payload))
    # 模拟「已经缺失 61 秒」
    engine._cash_snapshot_missing_since = time.monotonic() - 61

    engine._note_cash_snapshot_missing("资金账户未登录或不存在")
    engine._note_cash_snapshot_missing("资金账户未登录或不存在")

    cash_risks = [p for _k, p in risks if p.get("rule") == "cash_snapshot_missing"]
    assert len(cash_risks) == 1                       # 节流生效
    assert "资金快照缺失" in cash_risks[0]["message"]
    assert "不改" in cash_risks[0]["message"]          # 明示不改账
    db = factory()
    rows = db.query(LiveDecisionEvent).filter_by(gate="cash_snapshot").all()
    db.close()
    assert len(rows) == 1


def test_alert_does_not_touch_cash_or_block():
    """告警不改账：虚拟现金/持仓与告警前后一致。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    engine, _ = _engine(factory, port)
    engine._emit = lambda kind, payload: None
    engine._cash_snapshot_missing_since = time.monotonic() - 100
    before = port.account.cash

    engine._note_cash_snapshot_missing("资金账户未登录或不存在")

    assert port.account.cash == before
    assert engine._account_trust_gate() is None        # 从未成功过 → 不拦


def test_successful_capture_resets_missing_window():
    """成功采集一轮 → 缺失窗口与告警节流一起清零（下次缺失重新计时）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    engine, _ = _engine(factory, port)
    engine._emit = lambda kind, payload: None
    engine._cash_snapshot_missing_since = time.monotonic() - 120
    engine._cash_snapshot_alerted_at = time.monotonic()

    # 直接复用一个真快照路径：读账户成功（持仓/资产齐备）
    engine._read_account_overview = lambda: (
        {"total_asset": 100000, "market_value": 0, "available": 100000}, [])
    db = factory()
    try:
        engine._capture_account_snapshot(db)
    finally:
        db.close()

    assert engine._cash_snapshot_missing_since is None
    assert engine._cash_snapshot_alerted_at == 0.0


def test_read_none_triggers_missing_timer():
    """读账户整体失败（返回 None）也要进入缺失计时（过去直接 return，静默）。"""
    factory, _ = _db_factory()
    port, _ = _portfolio_single()
    engine, _ = _engine(factory, port)
    engine._read_account_overview = lambda: None
    calls = []
    engine._note_cash_snapshot_missing = lambda reason: calls.append(reason)
    db = factory()
    try:
        engine._capture_account_snapshot(db)
    finally:
        db.close()

    assert calls and "读账户返回空" in calls[0]
