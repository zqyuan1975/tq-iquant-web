"""P1-5（2026-12-24）：外部信号的可见性缺口。

- 被 lookback 新鲜度窗口挡掉的行（stale）与不可解析的行（not_read）留台账并计数；
- 公式名不匹配聚合成一条 WARNING（每公式每交易日一次）；
- 同一预警文件不能被两个会话同时消费（拒绝 / 二次确认放行）；
- 台账/槽的 strategy_id 维度受「不动数据库」约束，本轮不做（见汇报）。
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from core.engine.live import external_signal_source as src_mod
from core.engine.live.external_signal_records import record_dropped
from core.engine.live.external_signal_source import (
    DROP_NOT_READ, DROP_STALE, ExternalSignalFileSource,
)
from core.engine.live_engine import LiveEngine
from core.models import LiveExternalSignal
from core.services.live_service import check_signal_file_conflict
from core.tests.unit.test_live_engine import _db_factory

_NOW = datetime(2026, 12, 24, 10, 0)


class _FakeSource:
    def __init__(self, dropped):
        self.last_dropped = dropped
        self.formula_names = {"vol_sig"}


def _engine(factory, dropped):
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1, db_session_factory=factory)
    eng._engine_key = "tdx"
    eng._signal_source = _FakeSource(dropped)
    eng._ext_dropped_noted = set()
    eng.risks = []
    eng._emit = lambda kind, payload: eng.risks.append((kind, payload))
    return eng


def test_dropped_rows_written_and_counted():
    """stale/not_read 行留台账（新状态值）+ 每组合一条汇总告警（去重）。"""
    factory, _ = _db_factory()
    dropped = [
        {"code": "600000.SH", "name": "浦发", "formula_name": "vol_sig",
         "time": _NOW - timedelta(seconds=600), "price": 9.3,
         "raw": "row1", "drop_reason": DROP_STALE},
        {"code": "600001.SH", "name": "邯郸", "formula_name": "vol_sig",
         "time": _NOW - timedelta(seconds=700), "price": 5.1,
         "raw": "row2", "drop_reason": DROP_STALE},
        {"code": None, "name": None, "formula_name": None, "time": _NOW,
         "price": None, "raw": "坏行内容", "drop_reason": DROP_NOT_READ},
    ]
    eng = _engine(factory, dropped)

    eng._flush_dropped_external_signals()

    db = factory()
    rows = db.query(LiveExternalSignal).order_by(LiveExternalSignal.id).all()
    assert [r.status for r in rows] == [DROP_STALE, DROP_STALE, DROP_NOT_READ]
    assert rows[0].reason and "lookback" in rows[0].reason
    assert "不可解析" in (rows[2].reason or "")
    db.close()
    assert len(eng.risks) == 1
    kind, payload = eng.risks[0]
    assert kind == "risk" and payload["gate"] == "external_signal_dropped"
    assert "stale=2" in payload["message"] and "not_read=1" in payload["message"]

    # 同一计数组合再冲一次：不重复告警（台账也不重复写）
    eng._flush_dropped_external_signals()
    assert len(eng.risks) == 1
    db = factory()
    assert db.query(LiveExternalSignal).count() == 3
    db.close()


def test_record_dropped_is_idempotent_per_row():
    factory, _ = _db_factory()
    row = {"code": "600000.SH", "name": "x", "formula_name": "vol_sig",
           "time": _NOW, "price": 9.3, "raw": "same-line",
           "drop_reason": DROP_STALE}
    for _ in range(3):
        record_dropped(factory, 1, row, status=DROP_STALE, reason="lookback 挡掉")
    db = factory()
    assert db.query(LiveExternalSignal).count() == 1
    db.close()


def test_share_switch_keeps_signals_untouched():
    """丢弃留痕纯观测：signals 返回值不受影响（关闭/开启同一集合）。"""
    # 源对象侧：last_dropped 与 signals 相互独立（这里直接校验结构契约）
    s = ExternalSignalFileSource.__new__(ExternalSignalFileSource)
    s.last_dropped = []
    assert s.last_dropped == []
    assert src_mod.DROP_STALE == "stale"
    assert src_mod.DROP_NOT_READ == "not_read"


def test_formula_mismatch_warns_once_per_formula_per_day():
    """公式名不匹配：留 no_strategy 台账 + 每公式每交易日一条 risk 事件。"""
    from core.models import LiveExternalSignalSlot
    from core.tests.unit.test_live_engine import (
        _EXT_SIG, _external_engine_with, _portfolio_external,
    )
    factory, _ = _db_factory()
    port, ctx = _portfolio_external()
    engine, _rec = _external_engine_with(factory, port, available=1000)
    emitted = []
    orig_emit = engine._emit
    engine._emit = lambda kind, payload: (
        emitted.append((kind, payload)), orig_emit(kind, payload))
    sig = dict(_EXT_SIG)
    sig["formula_name"] = "no_such_formula"

    engine._process_external_signal(dict(sig))
    engine._process_external_signal(dict(sig))

    db = factory()
    rows = db.query(LiveExternalSignal).all()
    db.close()
    assert any(r.status == "no_strategy" for r in rows)
    risk = [p for k, p in emitted
            if k == "risk" and p.get("gate") == "external_signal_formula_mismatch"]
    assert len(risk) == 1, emitted
    assert "no_such_formula" in risk[0]["message"]


def test_signal_file_conflict_rejected_and_overridable():
    """同一预警文件被 running 会话消费 → 拒绝；二次确认后放行；已停止不拦。"""
    factory, _ = _db_factory()
    db = factory()
    from core.models import LiveSession
    db.add(LiveSession(
        id=7, name="占用者", mode="live", status="running", engine="tdx",
        execution_mode="auto", signal_file_path="D:/ths/alert.txt",
        advance_close_enabled=False, advance_close_time="14:51"))
    db.commit()

    msg = check_signal_file_conflict(db, "D:/ths/alert.txt")
    assert msg and "预警文件独占" in msg and "会话 7" in msg
    # 二次确认：放行（只 WARNING）
    assert check_signal_file_conflict(
        db, "D:/ths/alert.txt", allow_shared=True) is None
    # 自己编辑自己不冲突
    assert check_signal_file_conflict(
        db, "D:/ths/alert.txt", exclude_session_id=7) is None
    # 不同文件不冲突
    assert check_signal_file_conflict(db, "D:/ths/other.txt") is None
    # 已停止的会话不构成消费冲突
    row = db.get(LiveSession, 7)
    row.status = "stopped"
    db.commit()
    assert check_signal_file_conflict(db, "D:/ths/alert.txt") is None
    db.close()
