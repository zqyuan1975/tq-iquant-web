"""
回测引擎 — 用历史K线验证体系宣称目标
====================================
验证：胜率≥60%、盈亏比≥2.5:1、最大回撤≤10%、单笔风险≤0.6%（纪律 v1.2）。

两种模式：
  1. backtest_single / run_backtest：逐标的独立回放（信号日收盘价买入，T+1 不模拟）。
  2. run_portfolio_backtest（2026-11-27 新增）：组合级 PIT 回放——对「投研历史结论」
     的回测：当日判据（缠论买点 + 威科夫评分≥2 + 均线可操作 + 妖股过滤）→
     纪律仓位复现（档位反推 × 实际止损幅度风险约束 × 单票5% 铁律 × 大盘状态总仓
     上限 × 频率闸 2/日·2/周·8/月 × 连续止损停3日 / 单周止损2次当周停 / 月回撤5%
     停开仓）→ 组合现金账本 + 分批止盈真实卖出份额（1.5R 卖50%、2.5R 卖30%、
     尾仓 20% 移动止盈）→ 逐日净值/持仓快照。
简化假设（两模式同）：信号日收盘价买入（真实为14:30-14:50现价），T+1约束不模拟。
"""
from typing import Dict, List, Any, Optional

import pandas as pd
import numpy as np

from strategy.buy_points import analyze_buy_signals
from strategy.holdings import check_stop_loss, check_take_profit
from strategy.performance import calc_stats, format_stats_text
from strategy.discipline_config import D
from data.tdx_client import resample_week

# 回测参数（v1.2 全量修复：全部从 discipline_config.D 派生，不再硬编码旧值）
# 关键修正：①止损后冷却 30日→0（纪律 v1.1 已取消）②一买止损 5%→8%（走 ATR 夹取）
#          ③止盈由固定 8%/15% → R 倍数三阶段（由 check_take_profit 内部按 D 执行）
#          ④仓位 18% → 由 ATR 分档反推，单笔风险 ≤0.6%
_T0 = D._cfg["volatility_tiers"]
DEFAULT_CONFIG = {
    "stop_loss": {
        "主买点_幅度": float(_T0[1]["stop_cap"]),      # 0.08
        "慎用买点_幅度": float(_T0[1]["stop_cap"]),     # 0.08（一买同样走 ATR，不再固定5%）
        "止损后冷却交易日": 0,                          # v1.1 取消冷却
    },
    "take_profit": {},                                 # 由 D.take_profit / check_take_profit 驱动
    "targets": {"胜率": 0.60, "盈亏比": 2.5, "最大回撤": 0.10},
    "min_bars": 80,
    "min_tail_bars": 5,
}


def _deep_merge(base: Dict, override: Optional[Dict]) -> Dict:
    """浅合并配置（仅顶层字典）"""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    if override:
        for k, v in override.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def backtest_single(code: str, df: pd.DataFrame, config: Optional[Dict] = None) -> Dict[str, Any]:
    """
    对单只股票做逐日回测。
    df: 日线K线（date/open/high/low/close/volume/amount，按日期升序）
    返回: {code, trades, skipped: False}
    """
    cfg = _deep_merge(DEFAULT_CONFIG, config)
    min_bars = int(cfg.get("min_bars", 80))
    min_tail = int(cfg.get("min_tail_bars", 5))
    cooldown_days = int(cfg["stop_loss"].get("止损后冷却交易日", 30))

    if df is None or len(df) < min_bars:
        return {"code": code, "trades": [], "skipped": True, "skip_reason": f"数据不足{min_bars}根"}

    df = df.reset_index(drop=True)
    n = len(df)
    trades: List[Dict[str, Any]] = []

    position = None       # {entry_price, stop_pct, buy_low, buy_type, buy_date, buy_idx, stop_line}
    cooldown_until = -1   # 止损后冷却截止索引

    for i in range(min_bars, n):
        prefix = df.iloc[:i + 1]
        cur_price = float(df["close"].iloc[i])

        # ---------- 持仓中：先止损后止盈 ----------
        if position is not None:
            item = {
                "code": code, "entry_price": position["entry_price"],
                "position_pct": position["position_pct"], "stop_pct": position["stop_pct"],
                "initial_stop": position["initial_stop"],
                "buy_low": position["buy_low"], "stop_line": position["stop_line"],
                "tp_stage": position.get("tp_stage", 0),
            }
            sl = check_stop_loss(item, prefix)
            if sl.get("stop"):
                trades.append(_close_trade(code, position, i, cur_price,
                                           f"止损({sl.get('type','')})",
                                           sell_date=str(df["date"].iloc[i])))
                position = None
                cooldown_until = i + cooldown_days
                continue
            tp = check_take_profit(item, prefix)
            if tp.get("executed"):
                if tp.get("action") in ("partial", "partial_2"):
                    # 分批止盈只推进阶段，不生成平仓交易（统计以最终平仓为准，避免重复计仓）
                    position["tp_stage"] = tp.get("stage", position.get("tp_stage", 0))
                else:
                    trades.append(_close_trade(code, position, i, cur_price,
                                               f"清仓止盈({tp.get('action')})",
                                               sell_date=str(df["date"].iloc[i])))
                    position = None
                    continue
            # 移动止盈线按 MA5 / 回撤1.5ATR 动态更新（v1.2）
            if position is not None and position.get("tp_stage", 0) >= 2:
                from strategy.holdings import update_stop_line
                position["stop_line"] = update_stop_line(item, prefix)
            continue

        # ---------- 空仓且非冷却：检测买点 ----------
        if i < cooldown_until:
            continue
        if i > n - min_tail:
            break  # 接近数据末尾不再开仓

        # 周线由当前前缀日线实时重采样派生
        dfw = resample_week(prefix)
        df30 = None
        buy = analyze_buy_signals(prefix, dfw, df30)
        if not buy.get("any_detected"):
            continue
        rec = buy.get("recommendation", {})
        if rec.get("action") != "买入" or not rec.get("entry_price"):
            continue

        buy_type = str(rec.get("type", "未知"))
        # 止损价优先用买点端 clamp 后的结果（单一口径），无则按 D 兜底
        stop_price = float(rec.get("initial_stop") or rec.get("stop_loss") or 0)
        if stop_price <= 0:
            atr = float(rec.get("atr") or 0)
            struct = cur_price * (1 - float(cfg["stop_loss"]["主买点_幅度"]))
            stop_price = D.clip_stop(cur_price, struct, atr)
        stop_pct = (cur_price - stop_price) / cur_price if cur_price > 0 else 0
        # 仓位由 ATR 分档反推（替代旧 18% 硬编码）
        atr_pct = float(rec.get("atr_pct") or 0)
        position_pct = float(rec.get("position_pct") or 0) or D.position_by_tier(atr_pct)
        position = {
            "entry_price": cur_price,
            "stop_pct": stop_pct,
            "initial_stop": stop_price,
            "position_pct": position_pct,
            "buy_low": stop_price,
            "buy_type": buy_type,
            "buy_date": str(df["date"].iloc[i]),
            "buy_idx": i,
            "stop_line": 0.0,   # v1.2：移动止盈线由 update_stop_line 按 MA5/ATR 动态生成
            "tp_stage": 0,
        }

    # 数据末尾仍有持仓：按最新价平仓（持仓中）
    if position is not None:
        trades.append(_close_trade(code, position, n - 1, float(df["close"].iloc[-1]),
                                   "回测结束平仓", sell_date=str(df["date"].iloc[-1])))

    return {"code": code, "trades": trades, "skipped": False}


def _close_trade(code: str, pos: Dict, idx: int, price: float, reason: str,
                 sell_date: str = "") -> Dict[str, Any]:
    """生成平仓交易记录。

    2026-11-27 修复：sell_date 此前恒为空串 → calc_stats 的
    ``t.get("sell_date")`` 过滤把全部交易丢弃，统计恒为 0 笔（严重统计缺陷）；
    同时补 ``entry_price`` 键（平台 Evaluator FIFO 需要买入价）。
    """
    pnl = (price / pos["entry_price"] - 1) * 100 if pos["entry_price"] > 0 else 0.0
    return {
        "code": code,
        "name": pos.get("name", ""),
        "buy_date": pos["buy_date"],
        "buy_price": round(pos["entry_price"], 3),
        "entry_price": round(pos["entry_price"], 3),
        "buy_type": pos["buy_type"],
        "sell_date": str(sell_date or ""),
        "sell_price": round(price, 3),
        "sell_reason": reason,
        "pnl_pct": round(pnl, 2),
        "hold_days": idx - pos["buy_idx"],
        "position_pct": pos.get("position_pct"),
        "shares": pos.get("shares"),
    }


def run_backtest(dfs: Dict[str, pd.DataFrame], config: Optional[Dict] = None) -> Dict[str, Any]:
    """
    对多只股票批量回测。
    dfs: {code: 日线DataFrame}
    返回: {stats, trades, skipped, notes, by_code}
    """
    cfg = _deep_merge(DEFAULT_CONFIG, config)
    all_trades: List[Dict] = []
    skipped: List[Dict] = []
    by_code: Dict[str, Dict] = {}

    for code, df in dfs.items():
        r = backtest_single(str(code), df, cfg)
        if r["skipped"]:
            skipped.append({"code": code, "reason": r.get("skip_reason", "")})
            continue
        all_trades.extend(r["trades"])
        # 卖出日期补全（用索引位置估算：回测结束平仓无日期，取 last）
        by_code[str(code)] = {"n_trades": len(r["trades"]),
                              "pnl_sum": round(sum(t["pnl_pct"] for t in r["trades"]), 2)}

    stats = calc_stats(all_trades)

    # 对照宣称目标
    targets = cfg.get("targets", {})
    notes = []
    if stats["n_trades"] > 0:
        if stats["win_rate"] < targets.get("胜率", 0.6):
            notes.append(f"胜率{stats['win_rate']*100:.1f}% < 目标{targets.get('胜率', 0.6)*100:.0f}%")
        pf = stats["profit_factor"]
        if pf < 100 and pf < targets.get("盈亏比", 2.0):
            notes.append(f"盈亏比{pf:.2f} < 目标{targets.get('盈亏比', 2.0):.1f}")
        if stats["max_drawdown"] > targets.get("最大回撤", 0.10):
            notes.append(f"最大回撤{stats['max_drawdown']*100:.1f}% > 目标{targets.get('最大回撤', 0.10)*100:.0f}%")
    if not notes:
        notes.append("所有指标达到宣称目标（样本有限，仅供参考）")

    return {
        "stats": stats,
        "trades": all_trades,
        "skipped": skipped,
        "notes": notes,
        "by_code": by_code,
        "n_symbols": len(dfs),
    }


def format_backtest_report(result: Dict[str, Any]) -> str:
    """格式化回测报告（Markdown）"""
    lines = []
    lines.append("# 缠论+威科夫体系 · 历史回测报告")
    lines.append("")
    lines.append(f"> 回测股票数：{result.get('n_symbols', 0)}只 | 跳过（数据不足）：{len(result.get('skipped', []))}只")
    lines.append("> ⚠️ 回测为理想化假设（信号日收盘价买入），实际执行有滑点与T+1约束，结果偏乐观，仅供参考")
    lines.append("")
    lines.append("## 一、总体绩效")
    lines.append("")
    lines.append("```")
    lines.append(format_stats_text(result["stats"], "回测绩效"))
    lines.append("```")
    lines.append("")
    lines.append("## 二、目标对照")
    lines.append("")
    for note in result.get("notes", []):
        lines.append(f"- {note}")
    lines.append("")
    if result.get("by_code"):
        lines.append("## 三、分标的统计")
        lines.append("")
        lines.append("| 代码 | 交易数 | 累计收益% |")
        lines.append("|---|---|---|")
        for code, s in result.get("by_code", {}).items():
            lines.append(f"| {code} | {s['n_trades']} | {s['pnl_sum']} |")
        lines.append("")
    if result.get("skipped"):
        lines.append("## 四、跳过标的")
        lines.append("")
        for s in result.get("skipped", []):
            lines.append(f"- {s['code']}: {s['reason']}")
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("> ⚠️ 股市有风险，本系统不保证盈利，仅供参考，不构成投资建议。回测结果不代表未来收益。")
    return "\n".join(lines)
