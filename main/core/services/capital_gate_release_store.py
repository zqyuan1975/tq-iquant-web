"""D4 门控释放/召回状态的持久化与日终单一推进入口（默认关闭，未接实盘调度）。

本模块只在调用方显式启用 D4 时起作用；现有回测 ``_GateReleaseRunner`` 与
实盘日终轮均不引用它，默认路径零行为变化。

**联动顺序约定**（调用方负责遵守，入口内做幂等与状态保护）：

1. G2 资金对账通过（``capital_enforce_mode`` 的阻断已解除）；
2. kill switch 未触发（无全局/会话暂停、无健康 SUSPENDED/RETIRED）；
3. 调用 ``advance_live_gate_release``：加载持久化 ``ReleaseState`` →
   当日只 ``observe`` 一次 → 同步执行 ``LoanBook`` 释放/召回；
4. 由调用方在**同一个 DB 事务**内提交台账与状态快照；任一异常整体回滚。

状态与交易日序列同源：``ReleaseState.last_day`` 严格递增的语义由
``GateReleaseBook`` 保证，持久化的 ``last_observed_day`` 用于防同日重复推进。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from core.engine.capital_contracts import dec_str, to_decimal
from core.engine.capital_gate_release import (
    GATE_RELEASE_VERSION,
    GateReleaseBook,
    ReleaseState,
)
from core.engine.capital_loan import LoanBook, Owner
from core.models import CapitalGateReleaseState

logger = logging.getLogger(__name__)


def serialize_state(state: ReleaseState) -> str:
    """完整序列化 ``ReleaseState``（含 to_dict 未暴露的连续计数与索引）。"""
    payload = {
        "version": GATE_RELEASE_VERSION,
        "owner": state.owner.to_dict(),
        "gate": state.gate,
        "streak_closed": state.streak_closed,
        "streak_open": state.streak_open,
        "status": state.status,
        "pending_amount": dec_str(state.pending_amount),
        "release_index": state.release_index,
        "reopen_reserve": dec_str(state.reopen_reserve),
        "recall_deadline_index": state.recall_deadline_index,
        "shortfall_amount": dec_str(state.shortfall_amount),
        "recalled_loan_ids": list(state.recalled_loan_ids),
        "last_day": state.last_day.isoformat() if state.last_day else None,
        "last_reason": state.last_reason,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def deserialize_state(raw: str, owner: Optional[Owner] = None) -> ReleaseState:
    """从 JSON 恢复 ``ReleaseState``；金额还原为 Decimal，日期还原为 date。"""
    payload = json.loads(raw)
    raw_owner = payload.get("owner") or {}
    resolved = owner or Owner(str(raw_owner["type"]), int(raw_owner["id"]))
    return ReleaseState(
        owner=resolved,
        gate=str(payload.get("gate") or "OPEN"),
        streak_closed=int(payload.get("streak_closed") or 0),
        streak_open=int(payload.get("streak_open") or 0),
        status=str(payload.get("status") or "IDLE"),
        pending_amount=to_decimal(payload.get("pending_amount")) or Decimal(0),
        release_index=payload.get("release_index"),
        reopen_reserve=to_decimal(payload.get("reopen_reserve")) or Decimal(0),
        recall_deadline_index=payload.get("recall_deadline_index"),
        shortfall_amount=to_decimal(payload.get("shortfall_amount")) or Decimal(0),
        recalled_loan_ids=list(payload.get("recalled_loan_ids") or []),
        last_day=(date.fromisoformat(payload["last_day"])
                  if payload.get("last_day") else None),
        last_reason=str(payload.get("last_reason") or ""),
    )


def load_states(db, *, session_id: int, scope: str) -> Dict[Owner, ReleaseState]:
    """加载某会话/范围的持久化状态（只读）。"""
    rows = (db.query(CapitalGateReleaseState)
            .filter(CapitalGateReleaseState.live_session_id == session_id,
                    CapitalGateReleaseState.scope == scope)
            .all())
    out: Dict[Owner, ReleaseState] = {}
    for row in rows:
        if not row.state_json:
            continue
        owner = Owner(row.owner_type, int(row.owner_id))
        out[owner] = deserialize_state(row.state_json, owner)
    return out


def save_state(db, *, session_id: int, scope: str, state: ReleaseState,
               observed_day: Optional[date] = None) -> CapitalGateReleaseState:
    """按唯一键 upsert 单个出借人状态；**不 commit**，由调用方控制事务边界。"""
    row = (db.query(CapitalGateReleaseState)
           .filter(CapitalGateReleaseState.live_session_id == session_id,
                   CapitalGateReleaseState.scope == scope,
                   CapitalGateReleaseState.owner_type == state.owner.owner_type,
                   CapitalGateReleaseState.owner_id == int(state.owner.owner_id))
           .first())
    day = observed_day or state.last_day
    if row is None:
        row = CapitalGateReleaseState(
            live_session_id=session_id, scope=scope,
            owner_type=state.owner.owner_type,
            owner_id=int(state.owner.owner_id),
        )
        db.add(row)
    row.last_observed_day = day
    row.state_json = serialize_state(state)
    row.version = GATE_RELEASE_VERSION
    return row


def last_observed_day(db, *, session_id: int, scope: str) -> Optional[date]:
    """该会话/范围最近一次成功推进的交易日；无记录返回 None。"""
    rows = (db.query(CapitalGateReleaseState.last_observed_day)
            .filter(CapitalGateReleaseState.live_session_id == session_id,
                    CapitalGateReleaseState.scope == scope,
                    CapitalGateReleaseState.last_observed_day.isnot(None))
            .all())
    days = [r[0] for r in rows if r[0] is not None]
    return max(days) if days else None


def advance_live_gate_release(
    db, *, session_id: int, scope: str, day: date,
    trading_days: Sequence[date],
    gate_statuses: Dict[Owner, str],
    idle_amounts: Optional[Dict[Owner, Any]] = None,
    loan_book: Optional[LoanBook] = None,
    release_confirm_days: int = 1,
    release_delay_days: int = 1,
    reopen_confirm_days: int = 1,
    recall_notice_days: int = 1,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """日终单一推进入口：同日幂等 + 跨重启恢复 + 状态/账本同事务（不 commit）。

    调用前置：G2 对账通过、kill switch 未触发；调用方在同一个 DB 事务内
    提交 ``LoanBook`` 变更与本入口写入的状态行，异常整体 rollback。

    返回 ``{"status": "skipped"|"advanced", "day": ..., "events": [...]}``。
    """
    prev = last_observed_day(db, session_id=session_id, scope=scope)
    if prev is not None and prev >= day:
        return {"status": "skipped", "day": day.isoformat(),
                "reason": "already_observed", "last_observed_day": prev.isoformat(),
                "events": []}

    book = GateReleaseBook(
        trading_days,
        release_confirm_days=release_confirm_days,
        release_delay_days=release_delay_days,
        reopen_confirm_days=reopen_confirm_days,
        recall_notice_days=recall_notice_days,
    )
    book.restore_states(load_states(db, session_id=session_id, scope=scope))
    idle_amounts = idle_amounts or {}
    events: List[dict] = []
    for owner, gate in gate_statuses.items():
        ev = book.observe(
            owner, day, gate,
            idle_amount=idle_amounts.get(owner, 0),
            loan_book=loan_book, now=now, scope=scope,
        )
        events.append(ev)
        save_state(db, session_id=session_id, scope=scope,
                   state=book.state(owner), observed_day=day)
    logger.info("D4 gate release advanced: session=%s scope=%s day=%s owners=%d",
                session_id, scope, day, len(events))
    return {"status": "advanced", "day": day.isoformat(),
            "events": events, "states": book.snapshot()}
