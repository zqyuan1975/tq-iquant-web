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
#: approved（未提交、无 order_ref）作废为 canceled（2026-12-01）
ACTION_SHEET_VOID = "sheet_void"
#: 14:50 买入窗口收口（2026-12-01）：未提交作废 / 在途冻结到次日
ACTION_WINDOW_CANCEL = "buy_window_cancel"
ACTION_WINDOW_FREEZE = "buy_window_freeze"
#: 当日不可成交（停牌 / 一字涨跌停）建单即拒
ACTION_TRADABILITY_BLOCK = "tradability_block"
#: 15:00 收盘边界建单 → 冻结到次日开盘
ACTION_DEFER_NEXT_DAY = "sheet_defer_next_day"
#: 命令单妖股/暴雷闸命中拒单（2026-12-01）：代码/判据/阈值落 detail
ACTION_RISK_BLOCK = "risk_gate_block"
#: 通达信弹窗填单（2026-12-01 缠论实盘）：推送待发送行 / 撤残留行 / 人工发送认领
ACTION_POPUP_PUSH = "tdx_popup_push"
ACTION_POPUP_CANCEL = "tdx_popup_cancel"
ACTION_POPUP_SENT = "tdx_popup_sent"
#: 弹窗链路失败（2026-12-02）：窗口空壳拒绝 / 推送后等窗口超时，留痕供事后核对
ACTION_POPUP_FAIL = "tdx_popup_fail"
#: 测试旁路执行（2026-12-02）：仅跳买入时段 + 空头 0%，记录放行原因与跳过闸
ACTION_TEST_BYPASS = "test_bypass_execute"
#: 14:50 放弃时点：在途委托未成交撤单（不留次日）
ACTION_FILL_GIVE_UP = "fill_window_give_up"
#: 成交价口径（2026-12-01）：基准价来源/加价档位/追价次数/放弃时点逐单落事件
ACTION_FILL_CALIBER = "fill_caliber"
#: 月度回撤清仓（2026-12-02）：触发汇总 + 逐只未执行/未授权原因
ACTION_MONTH_LIQUIDATE = "month_drawdown_liquidate"
#: 入场口径档位切换（2026-12-02）：操作人 / 时间 / 从哪档到哪档
ACTION_ENTRY_PROFILE = "entry_profile_change"
#: 30分钟确认口径切换（2026-12-04）：全局开关，复盘与实盘同源
ACTION_CONFIRM_MODE = "confirm_mode_change"


TARGET_BACKTEST = "chan_backtest_run"
TARGET_SHEET = "chan_order_sheet"
TARGET_CONFIG = "chan_config"


def text_len_error(value: Any, label: str, lo: int = 2, hi: int = 200) -> Optional[str]:
    """操作人/原因等自由文本的长度校验（前后端同口径）。

    返回 None 表示通过；否则返回可直接展示的中文提示。空值单独提示「必须填写」，
    避免和「2–20 字」的提示混在一起看不出是漏填还是太短。
    """
    n = len(str(value or "").strip())
    if n == 0:
        return f"必须填写{label}"
    if n < lo or n > hi:
        return f"{label}需 {lo}–{hi} 字（当前 {n} 字）"
    return None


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
