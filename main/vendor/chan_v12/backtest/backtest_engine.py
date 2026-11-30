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


# ============================================================
# 组合级 PIT 回测（2026-11-27）：对「投研历史结论」的回测 + 历史仓位复现
# ============================================================
# 与逐标的模式（backtest_single/run_backtest）的差异：
#   - 单一组合账本：现金 + 持仓市值 + 逐日净值曲线（历史仓位真实复现）
#   - 入场 = 投研结论的机器形态：缠论买点 + 威科夫≥2 + 均线可操作 + 妖股过滤
#   - 仓位 = 纪律复现：信号档位仓位 × min(单笔风险0.6%÷实际止损幅度, 单票5%铁律)
#   - 大盘总仓上限（D.position_cap_by_price PIT）+ 频率闸（2/日·7%/日·2/周·8/月）
#   - 熔断：连续止损停3日 / 单周止损2次当周停 / 月回撤5%·年回撤10% 停开仓
#   - 分批止盈真实卖出份额（1.5R→50%、2.5R→30% 原建仓股数，尾仓20%移动止盈）
# 简化假设与逐标的模式一致：信号日收盘价成交、T+1 不模拟、无滑点/费用。
PORTFOLIO_DEFAULTS = {
    "initial_cash": 1_000_000.0,
    "max_positions": 3,        # 与 config.yaml risk.持仓数量上限 同默认
    "wyckoff_min": 2,          # 三步法第二步：威科夫四项 ≥2
    "ma_min": 5,               # 三步法第三步：均线评分 ≥5（可操作）
    "risk_filter": True,       # 妖股 K 线判据过滤（PIT 安全）
    "min_bars": 80,
    "min_tail_bars": 5,
    "single_cap": 0.05,        # 铁律：单票不超 5%
    "start": None,             # 交易区间起点（此前数据仅作判据预热，不开仓）
    "analysis_window": 250,    # 开仓扫描判据窗口（根）：MA233+余量；预热历史长时
                               # 控制逐日判据成本（窗口内因果指标末根值不变）
    "wyckoff_window": 5,       # 威科夫「背景验证」回看根数（口径说明见下方实测）
                               # 1 = 严格同 bar；5 = 近 5 个交易日内出现过即计分。
                               # 2026-11-30 实测：同 bar 口径在 2026-08-03~11-27
                               # 的 17005 个 code-day 里只有 125 个可达 ≥2 分（0.73%），
                               # 与缠论买点同日共振 0 次 → 任何 ≤75 交易日回测恒为空仓。
                               # 威科夫本就是「吸筹背景」验证，故回测默认取 5 日窗口；
                               # 想复现严格口径传 1 即可，结论会标注实际口径。
}


def _portfolio_max_positions() -> int:
    """持仓数量上限（vendored config.yaml risk.持仓数量上限，缺省 3）。"""
    try:
        import os as _os
        import yaml as _yaml
        p = _os.path.join(_os.path.dirname(_os.path.dirname(
            _os.path.abspath(__file__))), "config.yaml")
        with open(p, encoding="utf-8") as f:
            cfg = (_yaml.safe_load(f) or {}).get("risk") or {}
        return max(1, int(cfg.get("持仓数量上限") or 3))
    except Exception:
        return 3


def _ma_score_of(df) -> tuple:
    from core.indicators import calc_ma_score
    m = calc_ma_score(df["close"]) or {}
    return int(m.get("score") or 0), m.get("level")


def _demon_thresholds() -> Dict[str, Any]:
    """妖股判据阈值（config.yaml screening.risk_filter.妖股判据，唯一来源）。"""
    try:
        from strategy.screening import _screening_cfg
        return ((_screening_cfg().get("risk_filter") or {}).get("妖股判据") or {})
    except Exception:
        return {}


def _demon_flags_vector(code: str, df: pd.DataFrame,
                        thr: Dict[str, Any]) -> Optional[np.ndarray]:
    """妖股判据的逐 bar 向量化版本（PIT：第 i 项只用到 df 的前 i+1 根）。

    与 ``strategy.screening.demon_flags_of_frame`` 同一批阈值与同一批条件，
    差别只在实现：这里用滚动序列一次算完，避免每个 code-day 重读一次缓存
    （旧实现 75 交易日 × 218 标的 ≈ 1.6 万次 JSON 读取，实测 250 秒）。
    """
    if not thr or df is None or len(df) < 60:
        return None
    from data.tdx_client import market_name_of
    limit_up = (float(thr.get("双创涨停幅度", 0.198))
                if market_name_of(code) in ("创业板", "科创板")
                else float(thr.get("主板涨停幅度", 0.098)))
    close = pd.to_numeric(df["close"], errors="coerce")
    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    if len(close) < 60:
        return None
    base = float(close.iloc[0]) if close.iloc[0] else None
    chg60 = close / close.shift(60) - 1.0
    if base:
        chg60 = chg60.fillna(close / base - 1.0)
    pct = close.pct_change()
    lu20 = (pct >= limit_up * 0.97).rolling(20).sum()
    l20 = low.rolling(20).min()
    amp20 = (high.rolling(20).max() - l20) / l20.where(l20 > 0)
    bias20 = close / close.rolling(20).mean() - 1.0
    hit = ((chg60 >= float(thr.get("60日涨幅阈值", 1.0)))
           | (lu20 >= int(thr.get("近20日涨停次数阈值", 3)))
           | (amp20 >= float(thr.get("20日振幅阈值", 0.8)))
           | (bias20 >= float(thr.get("MA20乖离阈值", 0.30))))
    return hit.fillna(False).to_numpy(dtype=bool)


def _precompute_gates(code: str, df: pd.DataFrame, lo: int, hi: int,
                      window: int, risk_filter: bool,
                      thr: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """逐 bar 预计算「廉价闸」：威科夫四项位掩码 + 妖股标记（O(1) 查表）。

    2026-11-30 性能修复：判据本身仍原样调用 vendored 信号函数（口径零改动），
    只是把「每 code-day 重算 4 个信号 + 重采样周线 + 重读缓存」改为按 bar 一次算好，
    回测逐日只查表。位掩码 4 位分别对应 Spring / ST / 努力无结果 / SOS。
    """
    from core.wyckoff import spring_signal, st_signal, effort_result, sos_signal
    fns = (spring_signal, st_signal, effort_result, sos_signal)
    mask: Dict[int, int] = {}
    for i in range(max(0, lo), hi + 1):
        sub = df.iloc[: i + 1]
        m = 0
        for bit, fn in enumerate(fns):
            try:
                r = fn(sub)
                if bool(r.get("detected") or r.get("accumulate")):
                    m |= 1 << bit
            except Exception:  # noqa: BLE001 — 单票单根判据异常不得中断回测
                pass
        mask[i] = m
    demon: Optional[Dict[int, bool]] = None
    if risk_filter:
        vec = _demon_flags_vector(code, df, thr if thr is not None else _demon_thresholds())
        demon = {i: bool(vec[i]) for i in range(max(0, lo), hi + 1)} if vec is not None else {}
    return {"mask": mask, "demon": demon}


def _wyckoff_score_at(gates: Dict[str, Any], i: int, window: int) -> int:
    """威科夫计分（同 bar 或近 window 根内任一根出现过即计 1 分）。"""
    mask = gates["mask"]
    if window <= 1:
        return bin(mask.get(i, 0)).count("1")
    m = 0
    for j in range(i - window + 1, i + 1):
        m |= mask.get(j, 0)
    return bin(m).count("1")


def _entry_plan(rec: Dict[str, Any], price: float, equity: float, cap_today: float,
                held_value: float, cash: float, max_positions: int, n_positions: int,
                entries_today: int, entry_cost_today: float,
                freq: Dict[str, Any], risk_per_trade: float,
                single_cap: float) -> tuple:
    """开仓计划（纯函数）：档位仓位 × 实际止损风险 × 单票铁律 × 各项闸门。

    返回 (ok, reason, shares, pos_size, cost)——闸门拒绝时 reason 供计数。
    """
    if n_positions >= max_positions:
        return (False, "max_pos", 0, 0.0, 0.0)
    stop_price = float(rec.get("initial_stop") or rec.get("stop_loss") or 0)
    if stop_price <= 0 or stop_price >= price:
        return (False, "bad_stop", 0, 0.0, 0.0)
    stop_pct = (price - stop_price) / price
    if stop_pct <= 0:
        return (False, "bad_stop", 0, 0.0, 0.0)
    pos = float(rec.get("position_pct") or 0)
    # 三重收敛：信号档位仓位、实际止损幅度的 0.6% 风险反推、单票 5% 铁律
    pos = min(pos, risk_per_trade / stop_pct, single_cap)
    if pos <= 0:
        return (False, "zero_size", 0, 0.0, 0.0)
    shares = int(pos * equity / price / 100) * 100
    if shares < 100:
        return (False, "lots", 0, 0.0, 0.0)
    cost = shares * price
    if entries_today >= int(freq.get("max_new_per_day", 2)):
        return (False, "freq_day", 0, 0.0, 0.0)
    if entry_cost_today + cost > float(freq.get("max_new_per_day_pct", 0.07)) * equity:
        return (False, "freq_day_pct", 0, 0.0, 0.0)
    if cash - cost < 0:
        return (False, "cash", 0, 0.0, 0.0)
    if held_value + cost > cap_today * equity:
        return (False, "market_cap", 0, 0.0, 0.0)
    return (True, "", shares, pos, cost)


def run_portfolio_backtest(dfs: Dict[str, pd.DataFrame],
                           index_df: Optional[pd.DataFrame] = None,
                           config: Optional[Dict] = None) -> Dict[str, Any]:
    """组合级 PIT 回测：投研结论逐日复现 + 历史仓位/净值重建（见头部说明）。"""
    from datetime import datetime as _dt
    cfg = _deep_merge(PORTFOLIO_DEFAULTS, config)
    initial_cash = float(cfg.get("initial_cash", 1_000_000))
    max_positions = int(cfg.get("max_positions") or _portfolio_max_positions())
    wyckoff_min = int(cfg.get("wyckoff_min", 2))
    ma_min = int(cfg.get("ma_min", 5))
    use_risk_filter = bool(cfg.get("risk_filter", True))
    min_bars = int(cfg.get("min_bars", 80))
    min_tail = int(cfg.get("min_tail_bars", 5))
    single_cap = float(cfg.get("single_cap", 0.05))
    wyckoff_window = max(1, int(cfg.get("wyckoff_window") or 1))
    risk_per_trade = float(D.risk_per_trade)
    freq = dict(D._cfg.get("frequency") or {})
    dd_cfg = dict(D._cfg.get("drawdown") or {})
    tp_cfg = dict(D._cfg.get("take_profit") or {})
    f1, f2 = float(tp_cfg.get("first_fraction", 0.5)), float(tp_cfg.get("second_fraction", 0.3))

    # 交易日轴：优先指数缓存，其次全标的日期并集。
    # 「start」之前的交易日只作判据预热（prefix 含历史），区间内才开仓——
    # 用户所选区间即使短于 min_bars 也能回测（2026-11-28 修复：此前区间内
    # 无 80 根直接判空导致「无有效日线缓存」失败）。
    trade_from = str(cfg.get("start") or "")[:10]
    if index_df is not None and len(index_df):
        all_days = [str(d)[:10] for d in index_df["date"]]
        days = [d for d in all_days if (not trade_from or d >= trade_from)]
    else:
        all_days = sorted({str(d)[:10] for df in dfs.values() for d in df["date"]})
        days = [d for d in all_days if (not trade_from or d >= trade_from)]
    # 每个 code 的 date → 行号 索引（当日无行 = 停牌，估值沿用最后已知价）
    code_idx = {c: {str(d)[:10]: i for i, d in enumerate(df["date"])}
                for c, df in dfs.items()}

    cash = initial_cash
    positions: Dict[str, Dict[str, Any]] = {}
    trades: List[Dict[str, Any]] = []
    curve: List[Dict[str, Any]] = []
    gates = {"entries": 0, "max_pos": 0, "freq_day": 0, "freq_day_pct": 0,
             "freq_week": 0, "freq_month": 0, "cash": 0, "market_cap": 0,
             "pause_streak": 0, "pause_week": 0, "month_dd": 0, "year_dd": 0,
             "demon": 0, "wyckoff": 0, "ma": 0, "lots": 0, "bad_stop": 0,
             "scanned": 0, "no_signal": 0}
    gate_cache: Dict[str, Dict[str, Any]] = {}
    demon_thr = _demon_thresholds() if use_risk_filter else {}
    cooldown: Dict[str, int] = {}
    stop_streak = 0
    entry_freeze_until = -1          # 连续止损停 N 个交易日（按交易日序号）
    week_stops: Dict[str, int] = {}
    month_peak: Dict[str, float] = {}
    year_peak: Dict[str, float] = {}
    cur_week_key = None
    week_paused = False

    def _sell(code: str, pos: Dict, shares: int, price: float, reason: str, day: str, di: int) -> None:
        nonlocal cash
        if shares <= 0 or price <= 0:
            return
        pnl = (price / pos["entry_price"] - 1) * 100 if pos["entry_price"] > 0 else 0.0
        trades.append({
            "code": code, "name": pos.get("name", ""),
            "buy_date": pos["buy_date"], "buy_price": round(pos["entry_price"], 3),
            "entry_price": round(pos["entry_price"], 3),
            "buy_type": pos["buy_type"],
            "sell_date": day, "sell_price": round(price, 3),
            "sell_reason": reason, "pnl_pct": round(pnl, 2),
            "hold_days": di - pos["buy_idx"], "shares": int(shares),
            "position_pct": pos.get("position_pct"),
        })
        cash += shares * price
        pos["shares"] -= shares
        pos["sold_cum"] += shares

    for di, day in enumerate(days):
        # ---- 1) 大盘状态（PIT）：D.position_cap_by_price ----
        cap_today, state_name = 1.0, "—"
        if index_df is not None and len(index_df):
            ip = index_df[index_df["date"].astype(str).str[:10] <= day]
            if len(ip) >= 21:
                c = float(ip["close"].iloc[-1])
                ma20 = float(ip["close"].tail(20).mean())
                prev = float(ip["close"].iloc[-2]) if len(ip) >= 2 else c
                chg = (c / prev - 1) * 100.0 if prev else 0.0
                state_name, cap_today = D.position_cap_by_price(c, ma20, None, chg)
                cap_today = float(cap_today)

        # ---- 2) 持仓更新：先止损后止盈（真实 holdings 判据，分批卖真实份额） ----
        market_value = 0.0
        for code in sorted(list(positions.keys())):
            pos = positions[code]
            dfc = dfs.get(code)
            i = code_idx.get(code, {}).get(day)
            if dfc is None or i is None:
                market_value += pos["shares"] * pos.get("last_close", pos["entry_price"])
                continue
            prefix = dfc.iloc[: i + 1]
            close = float(dfc["close"].iloc[i])
            pos["last_close"] = close
            item = {"code": code, "entry_price": pos["entry_price"],
                    "position_pct": pos["position_pct"], "stop_pct": pos["stop_pct"],
                    "initial_stop": pos["initial_stop"], "buy_low": pos["buy_low"],
                    "stop_line": pos["stop_line"], "tp_stage": pos["tp_stage"]}
            sl = check_stop_loss(item, prefix)
            if sl.get("stop"):
                _sell(code, pos, pos["shares"], close,
                      f"止损({sl.get('type', '')})", day, di)
                stop_streak += 1
                wk = day[:4] + "-" + _dt.strptime(day, "%Y-%m-%d").strftime("%W")
                week_stops[wk] = week_stops.get(wk, 0) + 1
                del positions[code]
                continue
            tp = check_take_profit(item, prefix)
            if tp.get("executed"):
                act = tp.get("action")
                if act in ("partial", "partial_2"):
                    stage = int(tp.get("stage") or (1 if act == "partial" else 2))
                    target_cum = (int(pos["orig_shares"] * f1) if stage == 1
                                  else int(pos["orig_shares"] * (f1 + f2)))
                    delta = min(max(0, target_cum - pos["sold_cum"]), pos["shares"])
                    _sell(code, pos, delta, close,
                          f"分批止盈R{tp.get('r_mult') or ''}({act})", day, di)
                    pos["tp_stage"] = stage
                else:
                    _sell(code, pos, pos["shares"], close,
                          f"清仓止盈({act})", day, di)
                    stop_streak = 0
                    del positions[code]
                    continue
            if pos["tp_stage"] >= 2:
                from strategy.holdings import update_stop_line
                pos["stop_line"] = update_stop_line(item, prefix)
            market_value += pos["shares"] * close

        equity = cash + market_value

        # ---- 3) 熔断（月/年回撤 → 停开仓至期末；连续止损 / 单周止损） ----
        ym, yr = day[:7], day[:4]
        month_peak[ym] = max(month_peak.get(ym, equity), equity)
        year_peak[yr] = max(year_peak.get(yr, equity), equity)
        month_paused = equity < month_peak[ym] * (1 - float(dd_cfg.get("month_pause", 0.05)))
        year_paused = equity < year_peak[yr] * (1 - float(dd_cfg.get("year_pause", 0.10)))
        week_key = _dt.strptime(day, "%Y-%m-%d").strftime("%G-W%V")
        if cur_week_key != week_key:
            cur_week_key = week_key
            week_paused = False
        if week_stops.get(week_key, 0) >= int(freq.get("week_stop_pause", 2)):
            week_paused = True
        if stop_streak >= int(freq.get("stop_streak_pause", 3)):
            entry_freeze_until = max(entry_freeze_until, di + int(freq.get("stop_streak_days", 3)))
            stop_streak = 0
        entries_paused = (month_paused or year_paused or week_paused
                          or di <= entry_freeze_until)
        if month_paused:
            gates["month_dd"] += 1
        if year_paused:
            gates["year_dd"] += 1

        # ---- 4) 开仓扫描（投研结论的机器形态：三步法闸 + 纪律仓位 + 全部闸门） ----
        entries_today, entry_cost_today = 0, 0.0
        held_value = sum(p["shares"] * p.get("last_close", p["entry_price"])
                         for p in positions.values())
        if not entries_paused:
            for code in sorted(dfs.keys()):
                if len(positions) >= max_positions or entries_today >= int(freq.get("max_new_per_day", 2)):
                    break
                if code in positions or cooldown.get(code, -1) >= di:
                    continue
                dfc = dfs[code]
                i = code_idx.get(code, {}).get(day)
                if i is None or i < min_bars or i > len(dfc) - min_tail:
                    continue
                gates["scanned"] += 1
                # 判据成本排序（2026-11-30）：先查「预计算好的廉价闸」
                # （威科夫背景/妖股，O(1)），只有全部通过的才付最贵的
                # analyze_buy_signals（约 45ms：分型/笔/中枢+周线重采样）。
                # 各闸是 AND 关系，重排不改变任何入场结论。
                gc = gate_cache.get(code)
                if gc is None:
                    idxs = [code_idx[code][d] for d in days if d in code_idx.get(code, {})]
                    lo = (min(idxs) if idxs else i) - wyckoff_window + 1
                    hi = max(idxs) if idxs else i
                    gc = gate_cache[code] = _precompute_gates(
                        code, dfc, lo, hi, wyckoff_window, use_risk_filter, demon_thr)
                if use_risk_filter and (gc["demon"] or {}).get(i, False):
                    gates["demon"] += 1
                    continue
                if _wyckoff_score_at(gc, i, wyckoff_window) < wyckoff_min:
                    gates["wyckoff"] += 1
                    continue
                # 判据窗口：最近 analysis_window 根（预热历史长时控成本）；
                # 窗口内因果指标（MACD/分型/笔/中枢/均线）末根值不变
                win = int(cfg.get("analysis_window") or 0)
                prefix = dfc.iloc[max(0, i - win + 1): i + 1] if win > 0 else dfc.iloc[: i + 1]
                ma_score, _ = _ma_score_of(prefix)
                if ma_score < ma_min:
                    gates["ma"] += 1
                    continue
                buy = analyze_buy_signals(prefix, resample_week(prefix), None)
                rec = buy.get("recommendation", {}) or {}
                if rec.get("action") != "买入" or not rec.get("entry_price"):
                    gates["no_signal"] += 1
                    continue
                price = float(dfc["close"].iloc[i])
                ok, reason, shares, pos_size, cost = _entry_plan(
                    rec, price, equity, cap_today, held_value, cash,
                    max_positions, len(positions), entries_today,
                    entry_cost_today, freq, risk_per_trade, single_cap)
                if not ok:
                    gates[reason] = gates.get(reason, 0) + 1
                    continue
                cash -= cost
                entry_cost_today += cost
                entries_today += 1
                gates["entries"] += 1
                positions[code] = {
                    "code": code, "name": "", "shares": shares,
                    "orig_shares": shares, "sold_cum": 0,
                    "entry_price": price, "stop_pct": (price - float(rec.get("initial_stop") or rec.get("stop_loss"))) / price,
                    "initial_stop": float(rec.get("initial_stop") or rec.get("stop_loss")),
                    "position_pct": pos_size, "buy_low": float(rec.get("initial_stop") or rec.get("stop_loss")),
                    "buy_type": str(rec.get("type", "未知")),
                    "buy_date": day, "buy_idx": di, "stop_line": 0.0,
                    "tp_stage": 0, "last_close": price,
                }
                held_value += cost

        # ---- 5) 日终快照（历史仓位/净值复现） ----
        market_value = sum(p["shares"] * p.get("last_close", p["entry_price"])
                           for p in positions.values())
        equity = cash + market_value
        curve.append({
            "date": day, "equity": round(equity, 2), "cash": round(cash, 2),
            "market_value": round(market_value, 2),
            "n_positions": len(positions),
            "market_state": state_name, "cap": cap_today,
            "paused": bool(month_paused or year_paused or week_paused),
            "positions": [{"code": c, "shares": p["shares"],
                           "close": p.get("last_close", p["entry_price"]),
                           "market_value": round(p["shares"] * p.get("last_close", p["entry_price"]), 2),
                           "position_pct": p.get("position_pct"),
                           "buy_type": p.get("buy_type")}
                          for c, p in sorted(positions.items())],
        })

    # 收尾：未平仓位按最后已知价平仓
    last_day = days[-1] if days else ""
    for code in sorted(list(positions.keys())):
        pos = positions[code]
        _sell(code, pos, pos["shares"], pos.get("last_close", pos["entry_price"]),
              "回测结束平仓", last_day, len(days) - 1)
        positions.pop(code, None)

    stats = calc_stats(trades)
    # 组合级统计：真实净值曲线回撤/收益（比逐笔 pnl 更贴近仓位复现口径）
    eqs = [c["equity"] for c in curve]
    peak_eq, max_dd = initial_cash, 0.0
    for e in eqs:
        peak_eq = max(peak_eq, e)
        if peak_eq > 0:
            max_dd = max(max_dd, (peak_eq - e) / peak_eq)
    final = eqs[-1] if eqs else initial_cash
    by_code: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        agg = by_code.setdefault(t["code"], {"n_trades": 0, "pnl_sum": 0.0, "shares_sum": 0})
        agg["n_trades"] += 1
        agg["pnl_sum"] = round(agg["pnl_sum"] + t["pnl_pct"], 2)
        agg["shares_sum"] += int(t.get("shares") or 0)
    return {
        "stats": stats,
        "portfolio_stats": {
            "initial_cash": initial_cash, "final_equity": round(final, 2),
            "total_return": round((final / initial_cash - 1) * 100, 2) if initial_cash else 0.0,
            "curve_max_drawdown": round(max_dd * 100, 2),
            "max_positions": max_positions,
            "n_days": len(days),
            "gates": gates,
        },
        "trades": trades,
        "equity_curve": curve,
        "by_code": by_code,
        "n_symbols": len(dfs),
        "skipped": [],
        "notes": ["组合级 PIT 回测：投研结论逐日复现（三步法闸/纪律仓位/大盘总仓/频率闸/熔断）+ 历史仓位与净值重建",
                  "简化假设：信号日收盘价成交、T+1 与滑点费用不模拟，结果偏乐观，仅供参考",
                  f"判据窗口：开仓扫描取最近 {int(cfg.get('analysis_window') or 0)} 根（预热历史只供结构预热）",
                  (f"威科夫背景验证：同 bar 口径（近 1 根）" if wyckoff_window <= 1 else
                   f"威科夫背景验证：近 {wyckoff_window} 个交易日内出现过即计分（回测口径，"
                   f"实盘命令单闸仍为同 bar；传 wyckoff_window=1 可回到严格口径）"),
                  f"妖股过滤：{'逐 bar PIT 判定' if use_risk_filter else '已关闭'}"],
    }
