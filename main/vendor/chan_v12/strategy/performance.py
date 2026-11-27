"""
绩效统计模块 — 回测与实盘交易日志共用
======================================
统一统计口径：胜率、盈亏比(profit_factor)、最大回撤、平均持仓天数、按买点类型分组。
交易记录统一字段：
  {code, buy_date, buy_price, buy_type, sell_date, sell_price,
   sell_reason, pnl_pct, hold_days}
"""
import os
import json
from datetime import datetime
from typing import Dict, List, Any, Optional

STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
TRADE_LOG_PATH = os.path.join(STATE_DIR, "trade_log.json")


# ============================================================
# 1. 绩效统计
# ============================================================

def calc_stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    计算交易绩效统计。
    输入：已平仓交易列表（含 pnl_pct）。
    返回：{n_trades, win_rate, avg_win, avg_loss, profit_factor,
           max_drawdown, avg_hold_days, by_type, total_return}
    """
    out = {
        "n_trades": 0, "win_rate": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
        "profit_factor": 0.0, "max_drawdown": 0.0, "avg_hold_days": 0.0,
        "total_return": 0.0, "by_type": {}, "note": "",
    }
    closed = [t for t in trades if t.get("pnl_pct") is not None and t.get("sell_date")]
    if not closed:
        out["note"] = "无已平仓交易"
        return out

    pnls = [float(t["pnl_pct"]) for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    n = len(closed)
    out["n_trades"] = n
    out["win_rate"] = len(wins) / n
    out["avg_win"] = sum(wins) / len(wins) if wins else 0.0
    out["avg_loss"] = sum(losses) / len(losses) if losses else 0.0

    # 盈亏比（profit_factor）：Σ盈利 / |Σ亏损|，无亏损时取大值
    sum_win = sum(wins)
    sum_loss = abs(sum(losses))
    if sum_loss > 0:
        out["profit_factor"] = sum_win / sum_loss
    elif sum_win > 0:
        out["profit_factor"] = 999.0  # 全胜
    else:
        out["profit_factor"] = 0.0

    # 最大回撤：权益曲线（1 + 累计已平仓pnl%），峰值回撤
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for p in pnls:
        equity += p / 100.0
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
    out["max_drawdown"] = max_dd

    hold_days = [float(t.get("hold_days", 0)) for t in closed if t.get("hold_days") is not None]
    out["avg_hold_days"] = sum(hold_days) / len(hold_days) if hold_days else 0.0

    out["total_return"] = sum(pnls)  # 简单求和（未计复利）

    # 按买点类型分组
    by_type: Dict[str, Dict[str, float]] = {}
    for t in closed:
        bt = str(t.get("buy_type", "未知"))
        if bt not in by_type:
            by_type[bt] = {"n": 0, "wins": 0, "pnl_sum": 0.0}
        by_type[bt]["n"] += 1
        if float(t["pnl_pct"]) > 0:
            by_type[bt]["wins"] += 1
        by_type[bt]["pnl_sum"] += float(t["pnl_pct"])
    out["by_type"] = {
        k: {
            "n": v["n"],
            "win_rate": v["wins"] / v["n"] if v["n"] else 0.0,
            "pnl_sum_pct": round(v["pnl_sum"], 2),
        }
        for k, v in by_type.items()
    }
    return out


def format_stats_text(stats: Dict[str, Any], title: str = "绩效统计") -> str:
    """格式化绩效统计为可读文本"""
    lines = []
    lines.append(f"【{title}】")
    lines.append(f"  交易笔数：{stats.get('n_trades', 0)}")
    lines.append(f"  胜率：{stats.get('win_rate', 0)*100:.1f}%")
    lines.append(f"  平均盈利：{stats.get('avg_win', 0):.2f}% | 平均亏损：{stats.get('avg_loss', 0):.2f}%")
    pf = stats.get('profit_factor', 0)
    lines.append(f"  盈亏比：{'∞（全胜）' if pf >= 100 else f'{pf:.2f}'}")
    lines.append(f"  最大回撤：{stats.get('max_drawdown', 0)*100:.1f}%")
    lines.append(f"  平均持仓：{stats.get('avg_hold_days', 0):.1f}日")
    lines.append(f"  累计收益：{stats.get('total_return', 0):.1f}%")
    if stats.get('by_type'):
        lines.append("  按买点类型：")
        for bt, s in stats.get('by_type', {}).items():
            lines.append(f"    {bt}: {s['n']}笔 胜率{s['win_rate']*100:.0f}% 累计{s['pnl_sum_pct']:.1f}%")
    if stats.get("note"):
        lines.append(f"  ⚠️ {stats['note']}")
    return "\n".join(lines)


# ============================================================
# 2. 交易日志读写（state/trade_log.json）
# ============================================================

def _ensure_state_dir():
    os.makedirs(STATE_DIR, exist_ok=True)


def load_trade_log() -> List[Dict[str, Any]]:
    """读取交易日志（原始记录：买入/卖出事件）"""
    if not os.path.exists(TRADE_LOG_PATH):
        return []
    try:
        with open(TRADE_LOG_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("records", [])
    except (json.JSONDecodeError, KeyError, TypeError):
        return []


def save_trade_log(records: List[Dict[str, Any]]):
    """保存交易日志（全量写入）"""
    _ensure_state_dir()
    payload = {"saved_at": datetime.now().isoformat(), "records": records}
    with open(TRADE_LOG_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def add_trade_record(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """追加一条交易记录（买入/卖出事件），返回最新记录列表"""
    records = load_trade_log()
    records.append(record)
    save_trade_log(records)
    return records


def pair_trades(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    将买入/卖出事件配对为已平仓交易。
    规则：按 code 分组，同代码下按日期先后，买入事件与后续最近的卖出事件配对。
    未配对（仍持仓）的买入事件返回 sell_date=None。
    """
    buys = [r for r in records if r.get("action") == "buy"]
    sells = [r for r in records if r.get("action") == "sell"]

    closed: List[Dict[str, Any]] = []
    open_positions: Dict[str, List[Dict[str, Any]]] = {}

    for b in buys:
        code = str(b.get("code", ""))
        open_positions.setdefault(code, []).append(b)

    for s in sells:
        code = str(s.get("code", ""))
        queue = open_positions.get(code, [])
        if not queue:
            continue
        b = queue.pop(0)  # FIFO 配对
        buy_price = float(b.get("price", 0))
        sell_price = float(s.get("price", 0))
        pnl = (sell_price / buy_price - 1) * 100 if buy_price > 0 else 0.0
        hold = _days_between(b.get("date", ""), s.get("date", ""))
        closed.append({
            "code": code,
            "name": b.get("name", ""),
            "buy_date": b.get("date", ""),
            "buy_price": buy_price,
            "buy_type": b.get("type", ""),
            "sell_date": s.get("date", ""),
            "sell_price": sell_price,
            "sell_reason": s.get("reason", ""),
            "pnl_pct": round(pnl, 2),
            "hold_days": hold,
        })

    # 未配对（持仓中）
    for code, queue in open_positions.items():
        for b in queue:
            closed.append({
                "code": code,
                "name": b.get("name", ""),
                "buy_date": b.get("date", ""),
                "buy_price": float(b.get("price", 0)),
                "buy_type": b.get("type", ""),
                "sell_date": None, "sell_price": None,
                "sell_reason": "持仓中", "pnl_pct": None, "hold_days": None,
            })
    return closed


def _days_between(d1: str, d2: str) -> int:
    """两个日期字符串（YYYY-MM-DD）间的自然日差"""
    try:
        a = datetime.strptime(str(d1)[:10], "%Y-%m-%d")
        b = datetime.strptime(str(d2)[:10], "%Y-%m-%d")
        return abs((b - a).days)
    except (ValueError, TypeError):
        return 0
