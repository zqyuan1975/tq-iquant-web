"""缠论 v1.2 持仓期止盈止损监控（独立线）。

数据源只用独立线 chan_order_sheet 的已成交单（status=filled），绝不读平台主链
live_trades / LiveEngine 持仓。判据全部跑在 vendored 子进程里（holdings.py），
本服务只做持仓聚合与结果序列化，不含任何纪律数字。

成交回执：fill_sheet 把 submitted → filled 并写回 broker_order_id / filled_qty /
filled_price，同时复用平台 FileHandoff 落一条执行回执（session_id=900001，与
主链 session 隔离），使成交有可追溯的指令/回执链。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from .chan_engine_runner import run_holdings

# 独立线专用 session，避免与主链 FileHandoff 目录串线
_HANDOFF_SESSION = 900001


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return date(1900, 1, 1)


def _handoff_write_result(sheet) -> None:
    """复用平台 FileHandoff 落一条独立线执行回执（失败不阻断主流程）。"""
    try:
        from core.engine.live.file_handoff import FileHandoff
        fh = FileHandoff("data/chan", _HANDOFF_SESSION)
        fh.write_result({
            "order_id": f"chan-{sheet.id}",
            "sheet_id": sheet.id,
            "code": str(sheet.code),
            "status": "filled",
            "filled_qty": int(sheet.filled_qty or 0),
            "filled_price": float(sheet.filled_price or 0),
            "broker_order_id": sheet.broker_order_id,
            "signal_name": sheet.signal_name,
            "trade_date": str(sheet.trade_date),
        })
    except Exception:  # noqa: BLE001
        # 回执写盘失败不改变订单状态；orders/results.jsonl 仅作审计补充
        pass


def fill_sheet(sheet_id: int, db, filled_qty: int, filled_price: float,
               broker_order_id: Optional[str] = None) -> Dict[str, Any]:
    """成交回执：submitted → filled，写入成交字段并落 FileHandoff 回执。"""
    from core.models import ChanOrderSheet
    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "error": "命令单不存在"}
    if r.status != "submitted":
        return {"ok": False, "error": f"状态 {r.status} 不可回执，须先执行（approved→submitted）"}
    qty, price = int(filled_qty or 0), float(filled_price or 0)
    if qty <= 0 or price <= 0:
        return {"ok": False, "error": "成交数量与成交价必须 > 0"}
    snap = json.loads(r.snapshot) if r.snapshot else {}
    expected = int(snap.get("quantity") or 0)
    if expected > 0 and qty > expected:
        return {"ok": False, "error": f"成交数量 {qty} 超出命令单数量 {expected}"}
    r.status = "filled"
    r.filled_qty = qty
    r.filled_price = price
    if broker_order_id:
        r.broker_order_id = str(broker_order_id)
    db.commit()
    db.refresh(r)
    _handoff_write_result(r)
    return {"ok": True, "status": "filled", "sheet_id": sheet_id,
            "filled_qty": qty, "filled_price": price}


def _positions_from_filled(db, asof: date) -> List[Dict[str, Any]]:
    """按代码聚合独立线已成交单为持仓项（净头寸 > 0 才在持）。"""
    from core.models import ChanOrderSheet
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.status == "filled")
            .filter(ChanOrderSheet.trade_date <= asof)
            .order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all())
    by_code: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = str(r.code).zfill(6)
        snap = json.loads(r.snapshot) if r.snapshot else {}
        comp = snap.get("discipline_computed") or {}
        qty = int(r.filled_qty or 0)
        price = float(r.filled_price or 0)
        is_buy = str(r.signal_type or "").upper() in ("OPEN", "ADD")
        pos = by_code.setdefault(code, {
            "code": code, "name": r.name, "quantity": 0, "entry_price": 0.0,
            "entry_date": str(r.trade_date), "initial_stop": 0.0,
            "buy_low": float(snap.get("buy_low") or 0),
            "buy_type": str(r.signal_name or ""), "tp_stage": 0, "stop_line": 0.0,
            "risk_flags": snap.get("risk_flags") or [], "stop_pct": None,
        })
        if is_buy:
            # 加权平均成本
            total = pos["quantity"] + qty
            pos["entry_price"] = ((pos["entry_price"] * pos["quantity"] + price * qty) / total
                                  if total > 0 else pos["entry_price"])
            pos["quantity"] = total
            pos["entry_date"] = str(r.trade_date)
            pos["initial_stop"] = float(r.stop_price or comp.get("clipped_stop") or 0)
            if pos["buy_low"] <= 0:
                pos["buy_low"] = float(snap.get("buy_low") or 0)
        else:
            pos["quantity"] -= qty
            sig = str(r.signal_name or "").upper()
            if sig in ("TP1", "TP2"):
                pos["tp_stage"] = 1 if sig == "TP1" else 2
            if "TAIL" in sig:
                pos["tp_stage"] = max(pos["tp_stage"], 2)
    return [p for p in by_code.values() if p["quantity"] > 0]


def evaluate(db, asof: Optional[str] = None) -> Dict[str, Any]:
    """评估独立线当前持仓的止盈止损信号（PIT 截断到 asof）。"""
    day = _as_date(asof) if asof else date.today()
    positions = _positions_from_filled(db, day)
    if not positions:
        return {"asof": str(day), "rows": [], "market_drop": None,
                "note": "独立线无已成交持仓；执行回执（submitted→filled）后出现"}
    result = run_holdings(positions, asof=str(day))
    return {
        "asof": str(day),
        "rows": result.get("rows") or [],
        "market_drop": result.get("market_drop"),
        "position_count": len(positions),
    }
