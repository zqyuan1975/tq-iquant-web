"""缠论 v1.2 纪律闸服务（命令单生成端强制调用）。

设计红线：
- 纪律数值只出自 vendored FROZEN_V12 / D / strategy.risk，本模块不硬编码任何阈值。
- 频率/连亏闸的历史成交只从独立线自己的 chan_order_sheet 读取，绝不碰平台
  live_trades / live_sessions，避免污染主链或引入主链会话耦合。
- 数量按 v1.2 单票仓位 × 账户总资产 / 入场价计算，向下取整到 100 股；
  不足 100 股直接拒绝，不做「兜底 100 股」（那会突破仓位上限）。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

from .chan_engine_runner import run_discipline


# 历史成交映射：signal_type / signal_name → vendored 频率闸的 type
_STOP_SIGNALS = {"SL"}


def _default_now_iso() -> str:
    """当前上海时间（与平台 live 引擎同一时区口径），用于生成端买入时段闸。"""
    from core.engine.live.timing import now_shanghai
    return now_shanghai().isoformat()


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return date(1900, 1, 1)


def history_trades(db, before: date, exclude_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """从独立线已成交命令单构造纪律闸历史成交（含当日，PIT 截断到 before）。"""
    from core.models import ChanOrderSheet

    q = (db.query(ChanOrderSheet)
         .filter(ChanOrderSheet.status == "filled")
         .filter(ChanOrderSheet.trade_date <= before))
    if exclude_id is not None:
        q = q.filter(ChanOrderSheet.id != exclude_id)
    rows = q.order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all()
    out: List[Dict[str, Any]] = []
    for r in rows:
        signal_name = str(r.signal_name or "").upper()
        signal_type = str(r.signal_type or "").upper()
        if signal_name in _STOP_SIGNALS:
            trade_type = "stop"
        elif signal_type in ("OPEN", "ADD"):
            trade_type = "buy"
        else:
            trade_type = "sell"
        out.append({
            "type": trade_type,
            "date": str(r.trade_date),
            "code": str(r.code),
            "quantity": int(r.filled_qty or 0),
        })
    return out


def evaluate(db, payload: Dict[str, Any], exclude_id: Optional[int] = None) -> Dict[str, Any]:
    """服务端强制计算纪律闸 + 数量。失败时 ok=False，调用方必须拒绝落单。"""
    required = ("entry_price", "stop_price", "atr")
    missing = [k for k in required if payload.get(k) is None]
    account = payload.get("account") or {}
    if not account.get("total_asset"):
        missing.append("account.total_asset")
    # 大盘数据不再必填：子进程按 trade_date 从 vendored 上证缓存 PIT 自动取数。
    # 下单时刻用于买入时段闸（铁律：买入只在 vendored IRON_RULES 解析出的时段）。
    if missing:
        return {
            "ok": False,
            "error": "纪律计算缺少必需字段：" + "、".join(missing),
            "violations": [],
        }

    trade_date = _as_date(payload.get("trade_date"))
    cfg: Dict[str, Any] = {
        "trade_date": trade_date.isoformat(),
        "code": str(payload["code"]),
        "entry_price": float(payload["entry_price"]),
        "stop_price": float(payload["stop_price"]),
        "atr": float(payload["atr"]),
        "account": {
            "total_asset": float(account["total_asset"]),
            "available_cash": float(account.get("available_cash") or 0),
        },
        "signal_type": str(payload.get("signal_type") or "").upper(),
        # 未显式给下单时刻时按当前上海时间（真实交易语义）；显式值用于历史回放/测试。
        "now_iso": payload.get("now_iso") or _default_now_iso(),
        "trades": payload.get("trades") if payload.get("trades") is not None
                  else history_trades(db, trade_date, exclude_id=exclude_id),
        "equity_curve": payload.get("equity_curve") or [],
        "monthly_dd": payload.get("monthly_dd") or 0,
        "yearly_dd": payload.get("yearly_dd") or 0,
    }
    for key in ("index_close", "index_ma20", "index_change_pct", "market_state"):
        if payload.get(key) is not None:
            cfg[key] = payload[key]

    try:
        result = run_discipline(cfg)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"纪律计算失败：{exc}", "violations": []}

    result["input"] = {k: v for k, v in cfg.items() if k != "trades"}
    result["trade_source"] = ("payload" if payload.get("trades") is not None
                              else "chan_order_sheet(filled)")
    return result


def risk_checks_payload(result: Dict[str, Any]) -> Dict[str, Any]:
    """落库的逐项纪律结论（含计算明细与违规清单）。"""
    return {
        "discipline_version": result.get("computed", {}).get("discipline_version"),
        "sync_ok": True,
        "ok": result.get("ok"),
        "violations": result.get("violations") or [],
        "frequency": result.get("frequency") or {},
        "drawdown": result.get("drawdown") or {},
        "risk_caps": result.get("risk_caps") or {},
        "market": result.get("market") or {},
        "time_window": result.get("time_window") or {},
        "computed": result.get("computed") or {},
        "trade_source": result.get("trade_source"),
        "error": result.get("error"),
    }
