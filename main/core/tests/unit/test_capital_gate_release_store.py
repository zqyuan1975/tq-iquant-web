"""D4 门控释放/召回状态持久化与日终单一推进入口（默认关闭）单测。"""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.engine.capital_gate_release import (
    GATE_CLOSED,
    R_GATE_CLOSED_CONFIRMED,
    STATUS_PENDING_RELEASE,
    ReleaseState,
)
from core.engine.capital_loan import Owner
from core.models import Base, CapitalGateReleaseState
from core.services.capital_gate_release_store import (
    advance_live_gate_release,
    deserialize_state,
    last_observed_day,
    load_states,
    save_state,
    serialize_state,
)

DAYS = [date(2026, 12, 1) + timedelta(days=i) for i in range(10)]
OWNER = Owner("strategy", 1)


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_serialize_deserialize_roundtrip_full_state():
    st = ReleaseState(
        owner=OWNER, gate=GATE_CLOSED, streak_closed=2, streak_open=0,
        status=STATUS_PENDING_RELEASE, pending_amount=Decimal("12345.67"),
        release_index=5, reopen_reserve=Decimal("500.5"),
        recall_deadline_index=7, shortfall_amount=Decimal("88"),
        recalled_loan_ids=["L1", "L2"], last_day=DAYS[1],
        last_reason=R_GATE_CLOSED_CONFIRMED,
    )
    restored = deserialize_state(serialize_state(st))
    assert restored.owner == st.owner
    assert restored.streak_closed == 2 and restored.release_index == 5
    assert restored.pending_amount == Decimal("12345.67")
    assert restored.reopen_reserve == Decimal("500.5")
    assert restored.recall_deadline_index == 7
    assert restored.shortfall_amount == Decimal("88")
    assert restored.recalled_loan_ids == ["L1", "L2"]
    assert restored.last_day == DAYS[1]
    assert restored.last_reason == R_GATE_CLOSED_CONFIRMED


def test_upsert_state_and_last_observed_day():
    db = _db()
    st = ReleaseState(owner=OWNER, last_day=DAYS[0])
    save_state(db, session_id=11, scope="L2", state=st, observed_day=DAYS[0])
    assert last_observed_day(db, session_id=11, scope="L2") == DAYS[0]
    st.status = STATUS_PENDING_RELEASE
    st.last_day = DAYS[1]
    save_state(db, session_id=11, scope="L2", state=st, observed_day=DAYS[1])
    assert db.query(CapitalGateReleaseState).count() == 1
    assert last_observed_day(db, session_id=11, scope="L2") == DAYS[1]
    assert load_states(db, session_id=11, scope="L2")[OWNER].status == STATUS_PENDING_RELEASE


def test_advance_once_per_day_and_recover_after_restart():
    db = _db()
    # T+1 首日 CLOSED 确认 → PENDING_RELEASE
    res = advance_live_gate_release(
        db, session_id=11, scope="L2", day=DAYS[0], trading_days=DAYS,
        gate_statuses={OWNER: GATE_CLOSED},
        idle_amounts={OWNER: Decimal("10000")},
    )
    assert res["status"] == "advanced" and len(res["events"]) == 1
    assert res["events"][0]["status"] == STATUS_PENDING_RELEASE
    db.commit()

    # 同日重复推进（重启/多轮调度）幂等跳过，不重复 observe
    dup = advance_live_gate_release(
        db, session_id=11, scope="L2", day=DAYS[0], trading_days=DAYS,
        gate_statuses={OWNER: GATE_CLOSED},
    )
    assert dup["status"] == "skipped" and dup["reason"] == "already_observed"
    assert dup["events"] == []

    # 新进程恢复状态后，倒退日期仍被状态机拒绝（无前视/严格递增）
    from core.engine.capital_gate_release import GateReleaseBook, GateReleaseError
    restarted = GateReleaseBook(DAYS)
    restarted.restore_states(load_states(db, session_id=11, scope="L2"))
    with pytest.raises(GateReleaseError) as exc:
        restarted.observe(OWNER, DAYS[0], GATE_CLOSED)
    assert exc.value.code == "DAY_NOT_INCREASING"

    # 次一交易日继续推进：release_delay_days=1 → 释放 10000
    nxt = advance_live_gate_release(
        db, session_id=11, scope="L2", day=DAYS[1], trading_days=DAYS,
        gate_statuses={OWNER: GATE_CLOSED},
        idle_amounts={OWNER: Decimal("10000")},
    )
    assert nxt["status"] == "advanced"
    assert nxt["events"][0]["release_amount"] == "10000"
    assert last_observed_day(db, session_id=11, scope="L2") == DAYS[1]


def test_advance_does_not_commit_caller_controls_transaction():
    db = _db()
    advance_live_gate_release(
        db, session_id=11, scope="L2", day=DAYS[0], trading_days=DAYS,
        gate_statuses={OWNER: GATE_CLOSED},
        idle_amounts={OWNER: Decimal("10000")},
    )
    db.rollback()  # 调用方整体回滚 → 状态行不落库
    assert db.query(CapitalGateReleaseState).count() == 0
