"""
回测引擎 — 用历史K线验证体系宣称目标
====================================
验证：胜率≥60%、盈亏比≥2.5:1、最大回撤≤10%、单笔风险≤0.6%（纪律 v1.2）。

两种模式：
  1. backtest_single / run_backtest：逐标的独立回放（信号日收盘价买入，T+1 不模拟）。
     仅用于单票历史验证，**不是实盘可复现口径**。
  2. run_portfolio_backtest（2026-11-27 新增）：组合级 PIT 回放——对「投研历史结论」
     的回测：当日判据（缠论买点 + 威科夫评分≥2 + 均线可操作 + 妖股过滤）→
     纪律仓位复现（档位反推 × 实际止损幅度风险约束 × 单票5% 铁律 × 大盘状态总仓
     上限 × 频率闸 2/日·2/周·8/月 × 连续止损停3日 / 单周止损2次当周停 / 月回撤5%
     停开仓）→ 组合现金账本 + 分批止盈真实卖出份额（1.5R 卖50%、2.5R 卖30%、
     尾仓 20% 移动止盈）→ 逐日净值/持仓快照。
     2026-11-30 起成交口径与实盘三步法对齐（T 日盘后出池 → T+1 14:30 的 30 分钟根
     收线确认 → 14:31–14:50 的 1 分钟 VWAP 成交 + 真实成本 + T+1 止损），详见
     ``PORTFOLIO_DEFAULTS`` 与 ``backtest/minute_provider.py``。
"""
from typing import Dict, List, Any, Optional

import pandas as pd
import numpy as np

from strategy.buy_points import analyze_buy_signals
from strategy.holdings import (
    check_stop_loss, check_take_profit, update_stop_line,
    update_initial_stop, check_time_stop, check_false_breakout, check_target_invalid,
)
from strategy.entry_gates import (
    breadth_series, breadth_of, sector_gate, growth_gate, is_growth,
)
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
            clipped = D.clip_stop(cur_price, struct, atr)
            if clipped is None:      # ATR 不可用 → 不出池（不 fallback 结构止损）
                continue
            stop_price = clipped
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
# 成交口径（2026-11-30 起与实盘三步法对齐，不再是「信号日收盘价成交」）：
#   T 日盘后出池 → T+1 14:00–14:30 的 30 分钟根收线确认（底分型 + MACD 金叉，
#   只认已闭合根）→ 14:31–14:50 的 1 分钟 VWAP 成交 → 买入当日不得卖出，
#   买入当日触发的止损次日按开盘价处理。缺 1 分钟降级 30 分钟开盘，再缺回落
#   日线收盘并打 fill_fallback 标。成本按佣金万2.5(最低5元)/印花税千0.5(卖出)/
#   过户费十万分之一/滑点 10bp，全部可配置（PORTFOLIO_DEFAULTS.fill/cost）。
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
    # ---- 成交撮合（T+1 窗口）----
    "minute_root": "",         # 本地通达信 vipdoc 根（含 sh/sz/minline/*.lc1）
    "confirm_tail_bars": 0,    # 30 分钟确认取尾部根数（0=全历史，口径最严）
    "confirm_mode": "last_bar",  # last_bar=只认 14:30 那根（现状）；
                                 # any_bar=次日 10:00…14:30 任一根成立即算数
    "fill": {
        "window_start": "14:31",    # 成交窗口下界（严格晚于 14:30 那根 30m 收线）
        "window_end": "14:50",      # 成交窗口上界
        "confirm_label": "14:30",   # T+1 确认所用 30m 根标签（14:00–14:30 收线）
        "mode": "vwap",             # vwap（默认）| first_tick（14:31 首分钟开盘价）
        "allow_30m_open_fallback": True,   # 缺 1m：按下一根 30m 开盘成交
        "allow_daily_close_fallback": True,  # 再缺：回落日线收盘并打 fill_fallback
    },
    "cost": {
        "commission_rate": 0.00025,   # 佣金万 2.5
        "commission_min": 5.0,        # 单笔最低 5 元
        "stamp_duty_rate": 0.0005,    # 印花税千 0.5（仅卖出）
        "transfer_fee_rate": 0.00001,  # 过户费十万分之一（双向）
        "slippage_bps": 10.0,         # 滑点 10bp
    },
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


def _atr_available(rec: Dict[str, Any]) -> bool:
    """ATR 是否可用于建仓：``atr`` / ``atr_pct`` 缺失、为 0、NaN 或非数值 → False。

    fail-closed：ATR 不可用时不 fallback 到结构止损、也不静默跳过（池侧单独计数）。
    """
    try:
        atr = float(rec.get("atr") or 0)
        atr_pct = float(rec.get("atr_pct") or 0)
    except (TypeError, ValueError):
        return False
    return atr > 0 and atr_pct > 0 and atr == atr and atr_pct == atr_pct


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
                single_cap: float, buys_week: int = 0, buys_month: int = 0,
                tier_name: Optional[str] = None, tier3_ratio: float = 0.0) -> tuple:
    """开仓计划（纯函数）：档位仓位 × 实际止损风险 × 单票铁律 × 各项闸门。

    返回 (ok, reason, shares, pos_size, cost)——闸门拒绝时 reason 供计数。
    频率口径（2026-12-02 与文档对齐）：单日 ≤2、单周 ≤2、单月 ≤8，
    **达到上限即拒**（不再允许多出第 3/3/9 笔）；单日新开金额 ≤7%。
    档③ 同档合计 ≤4%（文档 4.3-3）：``tier3_ratio`` 为当前档③持仓仓位合计。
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
    if tier_name == "③" and (float(tier3_ratio) + pos
                             > float(D.entry.get("tier3_ratio_cap", 0.04)) + 1e-9):
        return (False, "tier3_cap", 0, 0.0, 0.0)
    shares = int(pos * equity / price / 100) * 100
    if shares < 100:
        return (False, "lots", 0, 0.0, 0.0)
    cost = shares * price
    if entries_today >= int(freq.get("max_new_per_day", 2)):
        return (False, "freq_day", 0, 0.0, 0.0)
    if buys_week >= int(freq.get("max_per_week", 2)):
        return (False, "freq_week", 0, 0.0, 0.0)
    if buys_month >= int(freq.get("max_per_month", 8)):
        return (False, "freq_month", 0, 0.0, 0.0)
    if entry_cost_today + cost > float(freq.get("max_new_per_day_pct", 0.07)) * equity:
        return (False, "freq_day_pct", 0, 0.0, 0.0)
    if cash - cost < 0:
        return (False, "cash", 0, 0.0, 0.0)
    if held_value + cost > cap_today * equity:
        return (False, "market_cap", 0, 0.0, 0.0)
    # 组合级约束（与实盘同一函数）：总仓 / 持仓数 / 单日新开（金额口径再兜一次）
    from strategy.risk import check_portfolio_limits
    pl = check_portfolio_limits(
        held_value / equity if equity > 0 else 0.0,
        cost / equity if equity > 0 else 0.0,
        n_positions, max_positions,
        entry_cost_today / equity if equity > 0 else 0.0,
        cap_today)
    if not pl["ok"]:
        return (False, "portfolio:" + "|".join(pl["violations"]), 0, 0.0, 0.0)
    return (True, "", shares, pos, cost)


def trade_fees(amount: float, side: str, cost_cfg: Optional[Dict[str, Any]] = None) -> float:
    """单边费用（佣金万 2.5 最低 5 元 + 过户费双向 + 印花税仅卖出）。

    默认值与 PORTFOLIO_DEFAULTS.cost 同口径，独立成模块函数以便对账测试。
    """
    c = dict(PORTFOLIO_DEFAULTS["cost"])
    c.update(cost_cfg or {})
    if amount <= 0:
        return 0.0
    commission = max(amount * float(c.get("commission_rate", 0.00025)),
                     float(c.get("commission_min", 5.0)))
    transfer = amount * float(c.get("transfer_fee_rate", 0.00001))
    stamp = amount * float(c.get("stamp_duty_rate", 0.0005)) if side == "sell" else 0.0
    return round(commission + transfer + stamp, 2)


def apply_slippage(price: float, side: str,
                   cost_cfg: Optional[Dict[str, Any]] = None) -> float:
    """成交价滑点：买入上浮、卖出下压（默认 10bp）。"""
    c = dict(PORTFOLIO_DEFAULTS["cost"])
    c.update(cost_cfg or {})
    bps = float(c.get("slippage_bps", 10.0)) / 10000.0
    return float(price) * (1.0 + bps) if side == "buy" else float(price) * (1.0 - bps)


def _growth_index_series() -> Dict[str, float]:
    """创业板指（399006）日线收盘序列，供 growth_line 禁买线使用。

    缓存缺失 → 返回空字典（调用方按「未知」显式标注，不伪造指数）。
    """
    try:
        from data.tdx_client import load_kline_cache
        df = load_kline_cache("399006", "day", market="INDEX")
        if df is None or len(df) == 0:
            df = load_kline_cache("399006", "day")
        if df is None or len(df) == 0:
            return {}
        return {str(d)[:10]: float(c) for d, c in zip(df["date"], df["close"])}
    except Exception:  # noqa: BLE001 缺指数数据不影响回测主流程
        return {}


def _last_le(series: Dict[str, float], day: str) -> Optional[float]:
    """取 date ≤ day 的最近值（PIT）。"""
    keys = [d for d in series if d <= day]
    return series[max(keys)] if keys else None


def _sector_map_on(history: List[Dict[str, Any]], day: str) -> Optional[Dict[str, Any]]:
    """按 PIT 取 day 生效的行业映射（as_of ≤ day 的最近一份）；早于最早快照返回 None。"""
    best = None
    for h in history or []:
        if str(h.get("as_of") or "")[:10] <= str(day)[:10]:
            best = h
        else:
            break
    return best.get("map") if best else None



def run_portfolio_backtest(dfs: Dict[str, pd.DataFrame],
                           index_df: Optional[pd.DataFrame] = None,
                           config: Optional[Dict] = None) -> Dict[str, Any]:
    """组合级 PIT 回测：三步法时序 + T+1 窗口成交 + 真实成本 + T+1 止损。

    时序（与实盘可复现口径一致，见模块头部）：
      T 日盘后：三步法闸 + 缠论买点 → 只把候选压入 ``pending[T+1]``，不当日成交；
      T+1 14:30：读 14:00–14:30 那根 30 分钟根（已收线）做底分型 + MACD 金叉确认；
      T+1 14:31–14:50：按 1 分钟成交窗口 VWAP 成交（逐级降级见 ``fill`` 配置）；
      T+1 当日不卖（T+1 铁律），当日触发的止损顺延到下一交易日开盘处理。

    无未来函数：信号只读 ≤ T 日收盘（日线）+ T+1 14:30 及以前的 30 分钟根；
    成交只读 14:31–14:50 的 1 分钟根；15:00 根只用于收盘一致性校验与持仓估值。

    ``confirm_mode``（与实盘 ``chan.confirm_mode`` 同一开关，默认 ``last_bar``）：
      * ``last_bar``：只有 14:30 那根 30 分钟根成立才算（现状）；
      * ``any_bar``：10:00…14:30 任一根成立即算数（首个成立的根记在
        ``confirm.hit_bar``，成交记录同名字段），成交窗口仍是 14:31–14:50。
    两种口径都只读 ≤14:30 的根，15:00 根永不参与判定。
    """
    from datetime import datetime as _dt
    from backtest.minute_provider import MinuteProvider

    cfg = _deep_merge(PORTFOLIO_DEFAULTS, config)
    fill_cfg = dict(PORTFOLIO_DEFAULTS["fill"])
    fill_cfg.update(cfg.get("fill") or {})
    cost_cfg = dict(PORTFOLIO_DEFAULTS["cost"])
    cost_cfg.update(cfg.get("cost") or {})
    confirm_label = str(fill_cfg.get("confirm_label") or "14:30")
    confirm_tail = int(cfg.get("confirm_tail_bars") or 0)
    #: 30 分钟确认口径：last_bar（默认，现状）| any_bar（10:00…14:30 任一根成立）
    #: | state_bar（14:30 那根按「金叉状态」判）| alive_bar（盘中曾成立且 14:30
    #: 仍是金叉状态）。与实盘同一开关（平台 config.yaml chan.confirm_mode），
    #: 判据同一份 ``min30_entry_check`` / ``min30_state_check``；成交窗口都是
    #: 14:31–14:50。
    confirm_mode = str(cfg.get("confirm_mode") or "last_bar")
    if confirm_mode not in ("last_bar", "any_bar", "state_bar", "alive_bar"):
        confirm_mode = "last_bar"
    allow_30m_open = bool(fill_cfg.get("allow_30m_open_fallback", True))
    allow_daily_close = bool(fill_cfg.get("allow_daily_close_fallback", True))
    #: 成交价口径（2026-12-01）：vwap（默认）| first_tick（14:31 首分钟开盘价，
    #: 用于对照实盘「基准价 +1 tick」能挂到的价）。未知值一律回落 vwap。
    fill_mode = str(fill_cfg.get("mode") or "vwap").strip().lower()
    if fill_mode not in ("vwap", "first_tick"):
        fill_mode = "vwap"
    provider = MinuteProvider(cfg.get("minute_root"), fill_cfg["window_start"],
                              fill_cfg["window_end"], confirm_label)

    initial_cash = float(cfg.get("initial_cash", 1_000_000))
    max_positions = int(cfg.get("max_positions") or _portfolio_max_positions())
    wyckoff_min = int(cfg.get("wyckoff_min", 2))
    ma_min = int(cfg.get("ma_min", 5))
    # 三步法前置闸开关（doc 档关闭威科夫/均线；缺省 true = 历史行为逐字不变）
    wyckoff_gate_on = bool(cfg.get("wyckoff_gate", True))
    ma_gate_on = bool(cfg.get("ma_gate", True))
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
             "month_dd_clear": 0,
             "demon": 0, "wyckoff": 0, "ma": 0, "lots": 0, "bad_stop": 0,
             "scanned": 0, "no_signal": 0,
             # 文档缺口闸（2026-12-02）：逐项计数，便于对照「哪一条把样本筛掉」
             "gate_week": 0, "gate_amount": 0, "gate_targets": 0,
             "breadth_block": 0, "growth_block": 0, "growth_unknown": 0,
             "sector_block": 0, "sector_unknown": 0, "sector_known": 0,
             "breadth_skipped": 0, "sector_skipped": 0,
             "sector_held_unknown": 0, "tier3_disabled": 0,             "tier3_cap": 0, "time_stop": 0, "false_breakout": 0,
             "stop_raise": 0, "target_invalid": 0,
             # 入场门槛通过数 + 被目标位挡下的买点 R 倍数分布（诊断门槛 vs 结构位取法）
             "entry_pass": 0,
             "r_bins": {"<0.5R": 0, "0.5-1R": 0, "1-1.5R": 0, ">=1.5R": 0},
             # 成交链漏斗（T+1 窗口口径）
             "pending": 0, "no_minute": 0, "no_confirm": 0, "data_mismatch": 0,
             "data_mismatch_entry": 0, "skip_held": 0, "no_session": 0,
             "atr_unavailable": 0,
             "fill_1m": 0, "fill_first_tick": 0, "fill_30m": 0,
             "fill_daily": 0, "sell_blocked": 0,
             "tp_not_touched": 0, "entry_any_bar": 0}
    gate_cache: Dict[str, Dict[str, Any]] = {}
    demon_thr = _demon_thresholds() if use_risk_filter else {}
    cooldown: Dict[str, int] = {}
    stop_streak = 0
    entry_freeze_until = -1          # 连续止损停 N 个交易日（按交易日序号）
    week_stops: Dict[str, int] = {}
    #: 买入计数（周/月按自然周/月重置；与 D.frequency 的 max_per_week/month 对齐）
    buys_week, buys_month = 0, 0
    cur_week_buy_key: Optional[str] = None
    cur_month_buy_key: Optional[str] = None
    month_peak: Dict[str, float] = {}
    year_peak: Dict[str, float] = {}
    cur_week_key = None
    week_paused = False
    #: T 日盘后出的池 → 次日执行（key = 执行日）
    pending: Dict[str, List[Dict[str, Any]]] = {}
    #: 日线/分钟不一致的标注（最多保留 20 条，避免 detail_json 膨胀）
    audits: List[Dict[str, Any]] = []
    #: 市场宽度（逐日 MA20 上方占比，PIT）与创业板指（growth_line）序列
    breadth_by_day = breadth_series(dfs)
    growth_close = _growth_index_series()
    breadth_notes: List[str] = []
    sector_history = list(cfg.get("sector_history") or [])
    sector_meta = dict(cfg.get("sector_meta") or {})
    # 入场口径档位（2026-12-02）：回测与实盘同一开关（平台热读后经 config 传入）。
    # 缺省 = 全开（严格口径历史行为）；显式 false 的闸只计数不拦截。
    entry_profile_name = str(cfg.get("entry_profile") or "strict")
    _gates_cfg = cfg.get("entry_gates")

    def _gate_on(key: str) -> bool:
        if _gates_cfg is None:
            return True
        return bool(dict(_gates_cfg).get(key, True))

    # 两个持仓期减半开关同样跟随档位（缺省 true = 历史行为）
    time_stop_on = bool(cfg.get("time_stop_enabled", True))
    fake_breakout_on = bool(cfg.get("fake_breakdown_reduce_enabled", True))

    def _fees(amount: float, side: str) -> float:
        """佣金（万 2.5，最低 5 元）+ 过户费（双向）+ 印花税（仅卖出）。"""
        return trade_fees(amount, side, cost_cfg)

    def _note_audit(bad: Optional[Dict[str, Any]]) -> None:
        if not bad:
            return
        if len(audits) < 20 and bad not in audits:
            audits.append(bad)

    def _audit(code: str, day: str, i: Optional[int]) -> Optional[Dict[str, Any]]:
        """日线 vs 1 分钟一致性校验（只读；不一致即视为该日判据/成交不可信）。"""
        dfc = dfs.get(code)
        if dfc is None or i is None:
            return None
        return provider.audit_day(code, day, float(dfc["close"].iloc[i]),
                                  float(dfc["volume"].iloc[i]))

    def _sell(code: str, pos: Dict, shares: int, raw_price: float, reason: str,
              day: str, di: int, source: str = "close") -> None:
        """按原始成交价卖出（含滑点与费用），pnl 为净收益（成本后）。"""
        nonlocal cash
        if shares <= 0 or raw_price <= 0:
            return
        px = apply_slippage(raw_price, "sell", cost_cfg)
        gross = shares * px
        fee = _fees(gross, "sell")
        net = gross - fee
        unit_cost = ((float(pos["entry_net"]) / float(pos["orig_shares"]))
                     if pos.get("orig_shares") else float(pos["entry_price"]))
        cost = unit_cost * shares
        pnl = (net / cost - 1.0) * 100 if cost > 0 else 0.0
        trades.append({
            "code": code, "name": pos.get("name", ""),
            "signal_date": pos.get("signal_date"), "buy_date": pos["buy_date"],
            "buy_price": round(float(pos.get("entry_fill") or pos["entry_price"]), 3),
            "entry_price": round(float(pos["entry_price"]), 3),
            "entry_fee": round(float(pos.get("entry_fee") or 0.0), 2),
            "buy_type": pos["buy_type"],
            "sell_date": day, "sell_price": round(px, 3),
            "sell_fill": round(float(raw_price), 3),
            "sell_fee": round(fee, 2),
            "fill_source": pos.get("fill_source"),
            "exit_source": source,
            "sell_reason": reason, "pnl_pct": round(pnl, 2),
            "hold_days": di - pos["buy_idx"], "shares": int(shares),
            "position_pct": pos.get("position_pct"),
            # 确认口径留档（any_bar 下「首个成立 bar」用于事后核对这一笔为何入场）
            "confirm_mode": (pos.get("confirm") or {}).get("mode"),
            "confirm_bar": (pos.get("confirm") or {}).get("hit_bar"),
        })
        cash += net
        pos["shares"] -= shares
        pos["sold_cum"] += shares

    def _exit_blocked(code: str, i: int, dfc: pd.DataFrame) -> bool:
        """当日无法卖出（一字板/停牌）：止损只能顺延，不得按理论价成交。"""
        if float(dfc["volume"].iloc[i]) <= 0:
            return True
        return (float(dfc["high"].iloc[i]) == float(dfc["low"].iloc[i]))

    def _mark(code: str, day: str, i: Optional[int], close: float) -> float:
        """持仓估值价：日线为盘中残缺根时改用 1 分钟 15:00 收盘。"""
        bad = _audit(code, day, i)
        if bad and bad.get("minute_close"):
            _note_audit(bad)
            return float(bad["minute_close"])
        return float(close)

    for di, day in enumerate(days):
        # ---- 0) 周/月买入计数滚动（频率闸按自然周/自然月；先滚动再成交） ----
        week_key_buy = pd.Timestamp(day).strftime("%G-W%V")
        month_key_buy = day[:7]
        if cur_week_buy_key != week_key_buy:
            cur_week_buy_key, buys_week = week_key_buy, 0
        if cur_month_buy_key != month_key_buy:
            cur_month_buy_key, buys_month = month_key_buy, 0

        # ---- 1) 大盘状态（PIT）：D.position_cap_by_price ----
        cap_today, state_name = 1.0, "—"
        idx_close_today, idx_ma20_today = None, None
        if index_df is not None and len(index_df):
            ip = index_df[index_df["date"].astype(str).str[:10] <= day]
            if len(ip) >= 21:
                c = float(ip["close"].iloc[-1])
                ma20 = float(ip["close"].tail(20).mean())
                prev = float(ip["close"].iloc[-2]) if len(ip) >= 2 else c
                # 2026-12-02 口径统一：D.position_cap_by_price 只认**比例**，
                # 语义严格为「跌幅 > 3%」（-3.00% 不触发），与实盘同一入口。
                chg = (c / prev - 1.0) if prev else 0.0
                state_name, cap_today = D.position_cap_by_price(c, ma20, None, chg)
                cap_today = float(cap_today)
                idx_close_today, idx_ma20_today = c, ma20

        # ---- 1.5) 上一交易日收盘判定的处置：今日开盘执行 ----
        # pending_exit=清仓（止损/清仓止盈/目标失效/月度回撤）；
        # pending_reduce=减半（时间止损/假突破），只卖一半、余仓继续受止损保护。
        for code in sorted(list(positions.keys())):
            pos = positions[code]
            pend = pos.get("pending_exit")
            red = pos.get("pending_reduce")
            if not pend and not red:
                continue
            dfc = dfs.get(code)
            i = code_idx.get(code, {}).get(day)
            if dfc is None or i is None:
                continue                      # 停牌：继续顺延
            if _exit_blocked(code, i, dfc):
                gates["sell_blocked"] += 1
                continue
            if red and not pend:
                _kind, _ratio, _reason = red
                target = int(pos["orig_shares"] * float(_ratio)) // 100 * 100
                delta = min(max(0, target - int(pos.get("reduced_cum") or 0)),
                            pos["shares"])
                if delta >= 100 and pos["shares"] - delta >= 100:
                    _sell(code, pos, delta, float(dfc["open"].iloc[i]), _reason,
                          day, di, source="next_open")
                    pos["reduced_cum"] = int(pos.get("reduced_cum") or 0) + delta
                    pos.pop("pending_reduce", None)
                    continue
                if delta < 100:
                    pos.pop("pending_reduce", None)
                    continue
                # 只剩一手可卖 → 并入清仓处理
                pend = _reason
            pend_kind = str(pos.get("pending_kind") or "stop")
            _sell(code, pos, pos["shares"], float(dfc["open"].iloc[i]), pend, day, di,
                  source="next_open")
            pos.pop("pending_exit", None)
            pos.pop("pending_kind", None)
            if pend_kind == "stop":
                stop_streak += 1
                wk = day[:4] + "-" + _dt.strptime(day, "%Y-%m-%d").strftime("%W")
                week_stops[wk] = week_stops.get(wk, 0) + 1
            else:
                stop_streak = 0
            del positions[code]

        # ---- 2) 持仓更新：先止损后止盈（买入当日不得卖出） ----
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
            mark = _mark(code, day, i, close)
            pos["last_close"] = mark
            bought_today = pos["buy_idx"] == di
            item = {"code": code, "entry_price": pos["entry_price"],
                    "position_pct": pos["position_pct"], "stop_pct": pos["stop_pct"],
                    "initial_stop": pos["initial_stop"], "buy_low": pos["buy_low"],
                    "stop_line": pos["stop_line"], "tp_stage": pos["tp_stage"],
                    "tier": pos.get("tier"), "entry_date": pos.get("buy_date"),
                    "target_invalid_below": pos.get("target_invalid_below"),
                    "risk_flags": pos.get("risk_flags") or []}
            # 止损判定必须用「上一交易日收盘后」确定的止损位：移动止损/长上影收紧
            # 是收盘信号，只能在收盘后对次日生效。若先上移再判定，就会用当日收盘
            # （甚至当日最低）证明当日该以更高价止损，构成前视偏差。
            sl = check_stop_loss(item, prefix)
            if sl.get("stop") and not bought_today:
                cat = str(sl.get("type") or "")
                stop_price = float(pos["initial_stop"] or 0) or (
                    pos["entry_price"] * (1 - float(pos["stop_pct"] or 0)))
                if _exit_blocked(code, i, dfc):
                    gates["sell_blocked"] += 1
                elif cat == "幅度" and stop_price > 0:
                    # 幅度止损是价格触发（盘中挂单）：当日按 min(开盘, 止损价) 成交
                    o = float(dfc["open"].iloc[i])
                    _sell(code, pos, pos["shares"], min(o, stop_price),
                          f"止损({cat})", day, di, source="stop_price")
                    stop_streak += 1
                    wk = day[:4] + "-" + _dt.strptime(day, "%Y-%m-%d").strftime("%W")
                    week_stops[wk] = week_stops.get(wk, 0) + 1
                    del positions[code]
                    continue
                else:
                    # 结构/量能/突发止损收盘才判定 → 次日开盘成交（当日不虚构成交价）
                    pos["pending_exit"] = f"止损({cat})"
                    pos["pending_kind"] = "stop"
                    market_value += pos["shares"] * mark
                    continue
            # 止损「只上不下」+ 长上影收紧 + 档③ 浮盈1R移成本（文档一③④/4.3-2）
            # 收盘后更新，次日判定生效（仓位已在本轮止损分支 continue 掉的不再更新）。
            if not bought_today and not pos.get("pending_exit"):
                raised = update_initial_stop(item, prefix)
                if raised > float(item["initial_stop"] or 0):
                    pos["initial_stop"] = raised
                    item["initial_stop"] = raised
                    gates["stop_raise"] += 1
            if bought_today:
                market_value += pos["shares"] * mark
                continue
            # 目标失效：跌破中枢上沿 → 目标作废、按止损处理（文档二）
            ti = check_target_invalid(item, prefix)
            if ti.get("invalid"):
                gates["target_invalid"] += 1
                pos["pending_exit"] = "目标失效(跌破中枢上沿)"
                pos["pending_kind"] = "stop"
                market_value += pos["shares"] * mark
                continue
            tp = check_take_profit(item, prefix)
            if tp.get("executed"):
                act = tp.get("action")
                if act in ("partial", "partial_2"):
                    # R 倍数目标是价格触发（盘中可挂单）：按 max(开盘, 目标价) 成交，
                    # 即「可实现价」——开盘已跳空高于目标就取开盘（更好），否则挂在
                    # 目标价成交；不再按当日收盘价虚拟成交。
                    stage = int(tp.get("stage") or (1 if act == "partial" else 2))
                    plan = D.take_profit_plan(float(pos["entry_price"]),
                                              float(pos["initial_stop"] or 0), close)
                    tgt = plan.get("t2_price") if stage >= 2 else plan.get("t1_price")
                    hi = float(dfc["high"].iloc[i])
                    if _exit_blocked(code, i, dfc):
                        gates["sell_blocked"] += 1
                    elif tgt and float(tgt) <= hi:
                        target_cum = (int(pos["orig_shares"] * f1) if stage == 1
                                      else int(pos["orig_shares"] * (f1 + f2)))
                        delta = min(max(0, target_cum - pos["sold_cum"]), pos["shares"])
                        _sell(code, pos, delta,
                              max(float(dfc["open"].iloc[i]), float(tgt)),
                              f"分批止盈R{tp.get('r_mult') or ''}({act})", day, di,
                              source="tp_target")
                        pos["tp_stage"] = stage
                    elif tgt:
                        # 目标价当日未被触及：挂单未成交，等后续交易日再触发
                        gates["tp_not_touched"] += 1
                else:
                    # 清仓止盈（量能预警/一卖二卖/移动止盈线）收盘才判定 →
                    # 与止损同口径：次日开盘成交，不再用当日收盘价
                    pos["pending_exit"] = f"止盈({act})"
                    pos["pending_kind"] = "tp"
                    market_value += pos["shares"] * mark
                    continue
            # 时间止损（文档七 / 4.3-1）与假突破减半（文档二）：收盘判定 → 次日开盘减半
            # 两个开关跟随档位（loose 默认关闭）；关掉时只跳过减半动作，
            # 止损/止盈/目标失效等铁律判据不受影响。
            if time_stop_on or fake_breakout_on:
                if not pos.get("pending_reduce") and not pos.get("pending_exit") \
                        and int(pos.get("tp_stage") or 0) == 0:
                    ts = (check_time_stop(item, prefix) if time_stop_on
                          else {"executed": False})
                    if ts.get("executed") and not pos.get("ts_half_done"):
                        gates["time_stop"] += 1
                        pos["ts_half_done"] = True
                        pos["pending_reduce"] = ("half", 0.5,
                                                 f"时间止损({ts.get('days')}日)")
                    elif fake_breakout_on and not pos.get("fb_half_done"):
                        fb = check_false_breakout(item, prefix)
                        if fb.get("executed"):
                            gates["false_breakout"] += 1
                            pos["fb_half_done"] = True
                            pos["pending_reduce"] = ("half", 0.5, "假突破减半")
            if pos["tp_stage"] >= 2:
                pos["stop_line"] = update_stop_line(item, prefix)
            market_value += pos["shares"] * pos.get("last_close", close)

        equity = cash + market_value

        # ---- 2.5) T+1 窗口成交：14:30 确认 → 14:31–14:50 VWAP ----
        entries_today, entry_cost_today = 0, 0.0
        for cand in pending.pop(day, []) or []:
            code = cand["code"]
            rec = cand["rec"]
            if code in positions or cooldown.get(code, -1) >= di:
                gates["skip_held"] += 1
                continue
            dfc = dfs[code]
            i = code_idx.get(code, {}).get(day)
            if i is None:
                gates["no_session"] += 1      # 停牌/当日无日线：该信号作废
                continue
            cm = provider.get(code)
            if cm is None:
                gates["no_minute"] += 1
                continue
            audit = _audit(code, day, i)
            if audit:
                _note_audit(audit)
                gates["data_mismatch_entry"] += 1
                continue
            conf = cm.confirm(day, confirm_label, tail=confirm_tail, mode=confirm_mode)
            if not conf.get("entry_ok"):
                gates["no_confirm"] += 1
                continue
            fill = provider.fill(code, day, daily_close=float(dfc["close"].iloc[i]),
                                 allow_30m_open=allow_30m_open,
                                 allow_daily_close=allow_daily_close,
                                 mode=fill_mode)
            price = float(fill.get("price") or 0)
            if price <= 0:
                gates["no_minute"] += 1
                continue
            held_value = sum(p["shares"] * p.get("last_close", p["entry_price"])
                             for p in positions.values())
            tier_name = str(D.tier_of(float(rec.get("atr_pct") or 0)).get("name") or "")
            tier3_ratio = sum(float(p.get("position_pct") or 0)
                              for p in positions.values() if p.get("tier") == "③")
            ok, reason, shares, pos_size, _ = _entry_plan(
                rec, price, equity, cap_today, held_value, cash,
                max_positions, len(positions), entries_today,
                entry_cost_today, freq, risk_per_trade, single_cap,
                buys_week, buys_month, tier_name, tier3_ratio)
            if not ok:
                gates[reason] = gates.get(reason, 0) + 1
                continue
            # 含滑点与买入费用的真实资金占用（现金不足则按手数收敛）
            while shares >= 100:
                px_in = apply_slippage(price, "buy", cost_cfg)
                gross_in = shares * px_in
                fee_in = _fees(gross_in, "buy")
                cost_in = gross_in + fee_in
                if cost_in <= cash:
                    break
                shares -= 100
            if shares < 100:
                gates["cash"] += 1
                continue
            cash -= cost_in
            entry_cost_today += cost_in
            entries_today += 1
            buys_week += 1
            buys_month += 1
            gates["entries"] += 1
            gates[{"1m_vwap": "fill_1m", "1m_first_tick": "fill_first_tick",
                   "30m_open": "fill_30m",
                   "daily_close": "fill_daily"}.get(fill["source"], "fill_daily")] += 1
            # any_bar 口径下「确认根不是 14:30 那根」的入场数（新增的那批）
            if conf.get("hit_bar") and str(conf.get("hit_bar")) != confirm_label:
                gates["entry_any_bar"] += 1
            stop_price = float(rec.get("initial_stop") or rec.get("stop_loss") or 0)
            positions[code] = {
                "code": code, "name": "", "shares": shares,
                "orig_shares": shares, "sold_cum": 0,
                "entry_price": price, "entry_fill": price, "entry_fee": fee_in,
                "entry_net": cost_in,
                "stop_pct": (price - stop_price) / price if price > 0 else 0.0,
                "initial_stop": stop_price,
                "position_pct": pos_size, "buy_low": stop_price,
                "buy_type": str(rec.get("type", "未知")),
                "tier": tier_name,
                "target_invalid_below": rec.get("target_invalid_below"),
                "target1": rec.get("target1"), "target2": rec.get("target2"),
                "r1": rec.get("r1"), "r2": rec.get("r2"),
                "signal_date": cand.get("signal_day"),
                "buy_date": day, "buy_idx": di, "stop_line": 0.0,
                "tp_stage": 0, "last_close": price,
                "fill_source": fill["source"], "fill_fallback": bool(fill.get("fallback")),
                "confirm": {"bars": conf.get("bars"), "last_label": conf.get("last_label"),
                            "detail": conf.get("detail"), "mode": confirm_mode,
                            "hit_bar": conf.get("hit_bar"),
                            "hits": conf.get("hits"),
                            "checked_bars": conf.get("checked_bars"),
                            "end_state_ok": conf.get("end_state_ok"),
                            "end_golden_state": conf.get("end_golden_state"),
                            "end_bottom_fractal": conf.get("end_bottom_fractal")},
            }
            held_value += cost_in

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
            # 月度回撤 ≥5%：按文档**真清仓**（逐票），次日开盘执行（与其它
            # 收盘判据同口径：不虚构成交价）。清仓后净值走平，月内持续暂停开仓。
            cleared = []
            for _code in sorted(list(positions.keys())):
                _pos = positions[_code]
                if _pos.get("pending_exit"):
                    continue
                _pos["pending_exit"] = "月度回撤清仓"
                _pos["pending_kind"] = "tp"   # 非止损，不打断连亏计数
                cleared.append(_code)
            if cleared:
                gates["month_dd_clear"] = gates.get("month_dd_clear", 0) + len(cleared)
                if len(gates.setdefault("month_dd_clear_days", [])) < 30:
                    gates["month_dd_clear_days"].append({"day": day, "codes": cleared})
        if year_paused:
            gates["year_dd"] += 1

        # ---- 4) 盘后出池（T 日结论 → 次日 pending；当日不成交） ----
        next_day = days[di + 1] if di + 1 < len(days) else None
        queued = len(pending.get(next_day, [])) if next_day else 0
        if next_day and not entries_paused:
            for code in sorted(dfs.keys()):
                if len(positions) + queued >= max_positions:
                    break
                if queued >= int(freq.get("max_new_per_day", 2)):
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
                if wyckoff_gate_on and _wyckoff_score_at(gc, i, wyckoff_window) < wyckoff_min:
                    gates["wyckoff"] += 1
                    continue
                # 判据窗口：最近 analysis_window 根（预热历史长时控成本）；
                # 窗口内因果指标（MACD/分型/笔/中枢/均线）末根值不变
                win = int(cfg.get("analysis_window") or 0)
                prefix = dfc.iloc[max(0, i - win + 1): i + 1] if win > 0 else dfc.iloc[: i + 1]
                ma_score, _ = _ma_score_of(prefix)
                if ma_gate_on and ma_score < ma_min:
                    gates["ma"] += 1
                    continue
                buy = analyze_buy_signals(
                    prefix, resample_week(prefix), None,
                    {"week": _gate_on("week"), "amount": _gate_on("amount"),
                     "targets": _gate_on("targets")})
                rec = buy.get("recommendation", {}) or {}
                if rec.get("action") != "买入" or not rec.get("entry_price"):
                    failed = rec.get("gates_failed") or []
                    if failed:
                        for f in failed:
                            gates["gate_" + str(f)] = gates.get("gate_" + str(f), 0) + 1
                        if "targets" in failed:
                            try:
                                rv = float(rec.get("r1"))
                                key = ("<0.5R" if rv < 0.5 else
                                       "0.5-1R" if rv < 1 else
                                       "1-1.5R" if rv < 1.5 else ">=1.5R")
                                gates["r_bins"][key] += 1
                            except (TypeError, ValueError):
                                pass
                    else:
                        gates["no_signal"] += 1
                    continue
                for f in (rec.get("entry_gates_skipped") or []):
                    gates["gate_%s_skipped" % f] = gates.get("gate_%s_skipped" % f, 0) + 1
                # ATR 不可用（缺失/0/NaN）：不出池，单独计数；不 fallback 结构止损
                if not _atr_available(rec):
                    gates["atr_unavailable"] += 1
                    continue
                # 市场宽度（文档五）：>60% 强势（回踩+突破）；30–60% 只做回踩；
                # <30% 不开新仓；样本不足 → 未知按保守档（禁突破、允许回踩）并标注。
                if _gate_on("breadth"):
                    bg = breadth_of(dfs, day, breadth_by_day)
                    is_breakout = "类二买" in str(rec.get("type") or "")
                    if ((is_breakout and not bg.get("allow_breakout"))
                            or (not is_breakout and not bg.get("allow_pullback"))):
                        gates["breadth_block"] += 1
                        if len(breadth_notes) < 10 and not bg.get("known"):
                            breadth_notes.append(f"{day} {bg.get('detail')}")
                        continue
                else:
                    gates["breadth_skipped"] += 1
                # 成长股禁买线 growth_line（创业板指缓存缺失 → 显式未知，不伪造）
                if _gate_on("growth"):
                    gg = growth_gate(code, _last_le(growth_close, day))
                    if gg.get("applicable"):
                        if not gg.get("known"):
                            gates["growth_unknown"] += 1
                        elif not gg.get("ok"):
                            gates["growth_block"] += 1
                            continue
                # 同板块 ≤2（投资看板 PIT 行业映射；早于最早快照 → 未知计数不误拦）
                if _gate_on("sector"):
                    _sm = _sector_map_on(sector_history, day)
                    sg = sector_gate(code, list(positions.keys()), _sm)
                    if not sg.get("known"):
                        gates["sector_unknown"] += 1
                    else:
                        gates["sector_known"] += 1
                        gates["sector_held_unknown"] += int(sg.get("held_unknown") or 0)
                        if not sg.get("ok"):
                            gates["sector_block"] += 1
                            continue
                else:
                    gates["sector_skipped"] += 1
                # 档③ 启用前提：上证站上 MA20（文档 4.3 / 4.4）
                if str(D.tier_of(float(rec.get("atr_pct") or 0)).get("name")) == "③" \
                        and not D.tier3_enabled(idx_close_today, idx_ma20_today):
                    gates["tier3_disabled"] += 1
                    continue
                gates["entry_pass"] += 1
                # 出池当日日线必须可信（盘中残缺根会把判据整体带偏）
                audit = _audit(code, day, i)
                if audit:
                    _note_audit(audit)
                    gates["data_mismatch"] += 1
                    continue
                pending.setdefault(next_day, []).append(
                    {"code": code, "rec": dict(rec), "signal_day": day})
                queued += 1
                gates["pending"] += 1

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
    win = f"{fill_cfg['window_start']}-{fill_cfg['window_end']}"
    notes = [
        "组合级 PIT 回测：投研结论逐日复现（三步法闸/纪律仓位/大盘总仓/频率闸/熔断）"
        " + 历史仓位与净值重建",
        f"成交口径（与实盘对齐）：T 日盘后出池 → T+1 {confirm_label} 的 30 分钟根收线确认"
        f"（底分型 + MACD 金叉，只认已闭合根）→ {win} 的 "
        + ("1 分钟成交量加权均价成交；" if fill_mode == "vwap" else
           "14:31 首分钟开盘价成交（first_tick：等价 14:30 那根 30 分钟收盘）；")
        + "买入当日不卖（T+1 铁律），当日触发的止损顺延到下一交易日开盘处理",
        (f"成交价口径：fill_mode={fill_mode}"
         + ("（默认 VWAP）" if fill_mode == "vwap" else
            "（first_tick：14:31 首分钟开盘价 + 滑点，用于对照实盘「基准价+1 tick」）")),
        (f"30分钟确认口径：{confirm_mode}"
         + {"last_bar": "（默认：只认 14:30 那根收线根，金叉须在该根当根上穿）",
            "any_bar": "（10:00…14:30 任一根成立即算数，首个成立的根记在 confirm_bar；"
                       "15:00 根不参与）",
            "state_bar": "（只认 14:30 收线根，金叉按「状态」判：DIF>DEA 未死叉即算，"
                         "不要求当根上穿）",
            "alive_bar": "（盘中 10:00…14:30 出现过「金叉当根+底分型」，且 14:30 收线"
                         "仍是 DIF>DEA + 底分型即算数）",
            }.get(confirm_mode, "（未知口径已回落默认）")),
        f"降级链：缺 1 分钟 → 30 分钟下一根开盘（{'启用' if allow_30m_open else '关闭'}）"
        f" → 日线收盘并打 fill_fallback 标（{'启用' if allow_daily_close else '关闭'}）",
        f"成本：佣金{float(cost_cfg['commission_rate']) * 10000:.1f}‱（最低"
        f"{float(cost_cfg['commission_min']):.0f}元）+ 印花税"
        f"{float(cost_cfg['stamp_duty_rate']) * 1000:.1f}‰（卖出）+ 过户费"
        f"{float(cost_cfg['transfer_fee_rate']) * 10000:.1f}‱ + 滑点"
        f"{float(cost_cfg['slippage_bps']):.0f}bp；pnl 为费用后净收益",
        "止损成交：幅度止损按 min(当日开盘, 止损价)，结构/量能/突发止损按次日开盘；"
        "一字板/停牌顺延（sell_blocked）",
        "止盈成交：R 倍数分批按 max(当日开盘, 目标价)（价格触发，可实现价），"
        "清仓类（量能/一卖二卖/移动止盈线，收盘才判定）按次日开盘；不再按当日收盘价成交",
        f"判据窗口：开仓扫描取最近 {int(cfg.get('analysis_window') or 0)} 根（预热历史只供结构预热）",
        (f"威科夫背景验证：同 bar 口径（近 1 根）" if wyckoff_window <= 1 else
         f"威科夫背景验证：近 {wyckoff_window} 个交易日内出现过即计分（回测口径，"
         f"实盘命令单闸仍为同 bar；传 wyckoff_window=1 可回到严格口径）"),
        f"妖股过滤：{'逐 bar PIT 判定' if use_risk_filter else '已关闭'}",
        ("分钟数据源：本地通达信 .lc1（" + str(provider.root) + "）"
         if provider.available else
         "⚠️ 未配置 minute_root：1 分钟/30 分钟取数不可用，T+1 确认与窗口成交全部拒单"
         "（fail-closed，回测不会退回收盘价成交）"),
    ]
    if audits:
        notes.append("数据一致性标注（日线 vs 1 分钟，最多 20 条）：" + "；".join(
            f"{a['code']} {a['day']} close{a.get('close_diff_pct')}% vol"
            f"{a.get('volume_ratio')}" for a in audits[:20]))
    # ---- 文档缺口闸的可观测统计（2026-12-02） ----
    notes.append(
        "入场纪律补口：周线↑ 为必要条件（gate_week %d）；当日成交额>0.8亿（gate_amount %d）；"
        "目标位取结构位且第一目标≥1.5R（gate_targets %d）；"
        "通过周线/额/目标三道门槛买点 entry_pass %d；"
        "市场宽度闸 breadth_block %d；档③ 上证未站上MA20 拒 tier3_disabled %d、"
        "同档≤4%% 拒 tier3_cap %d"
        % (gates.get("gate_week", 0), gates.get("gate_amount", 0),
           gates.get("gate_targets", 0), gates.get("entry_pass", 0),
           gates.get("breadth_block", 0), gates.get("tier3_disabled", 0),
           gates.get("tier3_cap", 0)))
    rb = gates.get("r_bins") or {}
    notes.append(
        "被目标位挡下的买点 R 倍数分布（按实际第一目标）：<0.5R %d、0.5–1R %d、"
        "1–1.5R %d、≥1.5R(仍被其它闸挡) %d"
        % (rb.get("<0.5R", 0), rb.get("0.5-1R", 0), rb.get("1-1.5R", 0),
           rb.get(">=1.5R", 0)))
    notes.append(
        "持仓纪律补口：止损只上不下/长上影收紧 stop_raise %d；时间止损 time_stop %d；"
        "假突破减半 false_breakout %d；目标失效 target_invalid %d"
        % (gates.get("stop_raise", 0), gates.get("time_stop", 0),
           gates.get("false_breakout", 0), gates.get("target_invalid", 0)))
    _sm_last = _sector_map_on(sector_history, str(days[-1]) if days else "")
    _cov = (sum(1 for c in dfs if c in _sm_last) if _sm_last else 0)
    notes.append(
        "同板块≤2（投资看板 board_stock_snapshots，PIT）：sector_block %d、"
        "映射命中 %d、未知 %d、持仓未映射 %d；来源 %s，快照 %s~%s，"
        "区间末日可映射 %d/%d 只（早于最早快照的日期按未知、不拿最新映射套历史）"
        % (gates.get("sector_block", 0), gates.get("sector_known", 0),
           gates.get("sector_unknown", 0), gates.get("sector_held_unknown", 0),
           sector_meta.get("source") or "未提供",
           sector_meta.get("min_as_of"), sector_meta.get("max_as_of"),
           _cov, len(dfs)))
    notes.append(
        "创业板禁买线 growth_line：growth_block %d；创业板指(399006)缓存缺失 "
        "growth_unknown %d（显式未知，不伪造指数；补 399006 日线缓存后自动生效）"
        % (gates.get("growth_block", 0), gates.get("growth_unknown", 0)))
    notes.append(
        "市场宽度口径：本地缓存全样本 MA20 上方占比（PIT）；样本<%d 只判未知并按保守档"
        "（禁突破、允许回踩）处理"
        % int(D.entry.get("breadth_min_sample", 30)))
    if breadth_notes:
        notes.append("宽度未知日期（最多 10 条）：" + "；".join(breadth_notes))
    return {
        "stats": stats,
        "portfolio_stats": {
            "initial_cash": initial_cash, "final_equity": round(final, 2),
            "total_return": round((final / initial_cash - 1) * 100, 2) if initial_cash else 0.0,
            "curve_max_drawdown": round(max_dd * 100, 2),
            "max_positions": max_positions,
            "n_days": len(days),
            "gates": gates,
            "entry_profile": entry_profile_name,
            "entry_gates": {"weekly_trend": _gate_on("week"),
                            "amount_min": _gate_on("amount"),
                            "structure_target_r": _gate_on("targets"),
                            "market_breadth": _gate_on("breadth"),
                            "growth_line": _gate_on("growth"),
                            "same_sector": _gate_on("sector")},
            "hold_switches": {"time_stop": time_stop_on,
                              "fake_breakdown_reduce": fake_breakout_on},
            "three_step_gates": {"wyckoff_gate": wyckoff_gate_on,
                                 "ma_gate": ma_gate_on},
            "fill": {"window": win, "confirm_label": confirm_label,
                     "confirm_mode": confirm_mode,
                     "slippage_bps": float(cost_cfg.get("slippage_bps", 0.0)),
                     "cost": dict(cost_cfg)},
            "audits": audits,
        },
        "trades": trades,
        "equity_curve": curve,
        "by_code": by_code,
        "n_symbols": len(dfs),
        "skipped": [],
        "notes": notes,
    }
