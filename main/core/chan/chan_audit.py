"""缠论独立线审计台账写入（删除 / 隐藏 / 恢复）。

``record`` 只往 session 里 ``add``，**不 commit**：调用方把「审计行 + 业务变更
（删行/改隐藏列）」放在同一个事务里提交，任何一步失败都整体回滚，杜绝
「记录删了但查不到谁删的」。缠论线没有事件表，本模块即审计台账的唯一入口。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from core.models import ChanAuditLog

#: 台账动作取值（前端/排查按这三个前缀检索，不散落裸字符串）
ACTION_BACKTEST_DELETE = "backtest_delete"
ACTION_SHEET_DELETE = "sheet_delete"
ACTION_SHEET_HIDE = "sheet_hide"
ACTION_SHEET_UNHIDE = "sheet_unhide"

TARGET_BACKTEST = "chan_backtest_run"
TARGET_SHEET = "chan_order_sheet"


def record(db, action: str, target_type: str, target_id: int,
           label: Optional[str] = None, operator: str = "",
           reason: str = "", detail: Optional[Dict[str, Any]] = None) -> ChanAuditLog:
    """追加一条审计（未提交；与调用方业务变更同事务）。"""
    row = ChanAuditLog(
        action=str(action),
        target_type=str(target_type),
        target_id=int(target_id),
        target_label=(str(label)[:200] if label else None),
        operator=(str(operator)[:40] if operator else None),
        reason=(str(reason)[:500] if reason else None),
        detail=(json.dumps(detail, ensure_ascii=False, default=str)
                if detail else None),
    )
    db.add(row)
    return row


def list_recent(db, limit: int = 100, action: Optional[str] = None):
    """最近的审计行（只读，供排查与测试断言）。"""
    query = db.query(ChanAuditLog)
    if action:
        query = query.filter(ChanAuditLog.action == str(action))
    rows = query.order_by(ChanAuditLog.id.desc()).limit(max(1, int(limit))).all()
    return [{
        "id": r.id, "action": r.action, "target_type": r.target_type,
        "target_id": r.target_id, "target_label": r.target_label,
        "operator": r.operator, "reason": r.reason,
        "detail": json.loads(r.detail) if r.detail else None,
        "created_at": str(r.created_at) if r.created_at else None,
    } for r in rows]
