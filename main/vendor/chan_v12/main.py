"""
A股实战量化交易体系（缠论+威科夫）— 量化分析工具主入口
========================================================
用法：
  python main.py screen          # 盘后选股（基于缓存数据）→ watchlist.json
  python main.py reconcile       # 每日完整复盘 → 生成报告
  python main.py watch 600519    # 单票信号检测（缠论+威科夫+买卖点）
  python main.py report          # 重生成最新报告（使用已有缓存）

数据说明：
  工具依赖通达信 MCP 拉取的数据缓存（state/data_cache/）。
  需先通过通达信执行条件选股并保存 screener 缓存、个股 K 线缓存。
"""
import os
import sys
import json
import argparse
from datetime import datetime
from typing import Optional

import pandas as pd

# 保证包导入路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from data.tdx_client import (
    load_kline_cache, load_screener_cache, load_quote_cache,
    infer_setcode, market_name_of, ensure_week_from_day, ensure_month_from_day,
    set_asof_date, get_asof_date,
)
from strategy.screening import run_screening, load_watchlist
from strategy.buy_points import analyze_buy_signals
from strategy.holdings import (
    check_hold, check_caution, check_take_profit, check_stop_loss, update_stop_line,
)
from strategy.risk import (
    assess_market, check_trade_frequency, check_drawdown, iron_rules_check, position_limit,
    assess_market_v2, risk_caps_check,
)
from strategy.performance import (
    calc_stats, format_stats_text, load_trade_log, save_trade_log, add_trade_record, pair_trades,
)
from reports.report_builder import build_report

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_config() -> dict:
    """读取 config.yaml（若不存在返回空dict）"""
    try:
        import yaml
        cfg_path = os.path.join(PROJECT_DIR, "config.yaml")
        if os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
    except Exception:
        pass
    return {}


def _manual_v1_enabled() -> bool:
    """V1.0手册附加模块总开关"""
    cfg = _load_config()
    return bool(cfg.get("manual_v1", {}).get("enabled", False))


def _load_portfolio() -> list:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "portfolio.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("holdings", [])
    except (json.JSONDecodeError, KeyError):
        return []


def _save_portfolio(holdings: list):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "portfolio.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"holdings": holdings}, f, ensure_ascii=False, indent=2)


def _load_name_map() -> dict:
    """加载全市场名称表（state/name_map.json）作为名称兜底源。
    由 tools/update_names.py 生成，同源通达信，一次落盘长期复用。
    返回 {6位代码: 名称}；文件不存在返回空 dict。"""
    path = os.path.join(PROJECT_DIR, "state", "name_map.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("names", {}) or {}
    except (json.JSONDecodeError, KeyError, TypeError):
        return {}


def _load_trade_log_asof() -> list:
    """读取交易日志；历史回放模式下仅保留 <= 截止日 的记录，避免未来交易泄露。"""
    records = load_trade_log()
    asof = get_asof_date()
    if not asof:
        return records
    out = []
    for t in records:
        d = str(t.get("date", "") or "").strip()
        if not d:
            continue
        # 统一成 YYYY-MM-DD 比较
        ds = d.replace("/", "-")
        if len(ds) == 8 and ds.isdigit():
            ds = f"{ds[:4]}-{ds[4:6]}-{ds[6:]}"
        if ds <= asof:
            out.append(t)
    return out


# ============================================================
# 1. 大盘环境
# ============================================================

def market_review() -> dict:
    """大盘环境评估：读取上证指数缓存"""
    df_idx = load_kline_cache("000001", "day", market="INDEX")
    if df_idx is None or len(df_idx) < 2:
        # 尝试 A 市场缓存
        df_idx = load_kline_cache("000001", "day")
    if df_idx is None or len(df_idx) < 2:
        return {"state": "数据不可用", "position_limit": 0.0, "note": "无上证指数K线缓存"}

    from strategy.risk import assess_market
    idx_week = load_kline_cache("000001", "week", market="INDEX")
    if idx_week is None or len(idx_week) < 15:
        idx_week = ensure_week_from_day("000001", market="INDEX")
    if idx_week is None or len(idx_week) < 15:
        idx_week = load_kline_cache("000001", "week")
    m = assess_market(df_idx, idx_week)
    m["close"] = float(df_idx["close"].iloc[-1])
    m["change_pct"] = (float(df_idx["close"].iloc[-1]) / float(df_idx["close"].iloc[-2]) - 1) * 100
    return m


# ============================================================
# 2. 单票深度分析
# ============================================================

def analyze_single(code: str) -> dict:
    """单票信号检测：缠论+威科夫+买入信号"""
    code = str(code).zfill(6)
    dfd = load_kline_cache(code, "day")
    # 周线优先用缓存，否则从日线重采样派生
    dfw = load_kline_cache(code, "week")
    if dfw is None or len(dfw) < 15:
        dfw = ensure_week_from_day(code)
    df30 = load_kline_cache(code, "min30")

    quote = load_quote_cache(code)
    name = quote.get("name") or code

    result = {
        "code": code, "name": name,
        "market": market_name_of(code),
        "quote": quote,
        "data": {"day": len(dfd), "week": len(dfw), "min30": len(df30)},
        "errors": [],
    }

    if len(dfd) < 60:
        result["errors"].append(f"日线数据不足（{len(dfd)}<60），请先拉取K线缓存")
        return result

    # 缠论+威科夫+买入信号
    from core.chan import find_bi, find_zhongshu, classify_buy_points, week_trend, min30_entry_check
    from core.indicators import macd, macd_bottom_divergence, macd_top_divergence
    from core.wyckoff import analyze_wyckoff, count_bullish_signals, count_bearish_signals

    m = macd(dfd["close"])
    bi_list = find_bi(dfd)
    zs_list = find_zhongshu(bi_list)
    div = {"bottom": macd_bottom_divergence(dfd["close"], m), "top": macd_top_divergence(dfd["close"], m)}
    bp = classify_buy_points(dfd, bi_list, zs_list, m, div)
    wy = analyze_wyckoff(dfd)
    buy = analyze_buy_signals(dfd, dfw, df30)

    wt = week_trend(dfw) if len(dfw) >= 15 else {"trend_up": False, "detail": "周线数据不足"}

    result.update({
        "price": float(dfd["close"].iloc[-1]),
        "chan": {
            "bi_count": len(bi_list),
            "zhongshu_count": len(zs_list),
            "status": bp.get("chan_status", ""),
            "latest_fractal": bp.get("latest_fractal", ""),
            "buy_points": {k: v for k, v in bp.items() if k.startswith("buy") and isinstance(v, dict) and v.get("detected")},
            "sell_points": {k: v for k, v in bp.items() if k.startswith("sell") and isinstance(v, dict) and v.get("detected")},
        },
        "macd": {
            "dif": round(float(m["dif"].iloc[-1]), 4),
            "dea": round(float(m["dea"].iloc[-1]), 4),
            "bottom_div": div["bottom"],
            "top_div": div["top"],
        },
        "wyckoff": {
            "bullish_count": count_bullish_signals(wy),
            "bearish_count": count_bearish_signals(wy),
            "signals": {
                k: (v.get("detected"), v.get("detail", ""))
                for k, v in wy.items() if isinstance(v, dict) and "detected" in v
            },
        },
        "week_trend": wt,
        "buy": {
            "any": buy["any_detected"],
            "recommendation": buy["recommendation"],
            "entry_30m": buy["entry_30m"],
            "details": {
                k: {"detected": v.get("detected"), "reasons": v.get("reasons", []), "missing": v.get("missing", [])}
                for k, v in buy["signals"].items()
            },
        },
    })

    # ---- V1.0手册附加参考模块（默认关闭，enabled时输出） ----
    if _manual_v1_enabled():
        from core.chan import month_trend, min60_verify
        from core.indicators import calc_ma_score
        dfm = ensure_month_from_day(code)
        df60 = load_kline_cache(code, "min60")
        result["manual_v1"] = {
            "month_trend": month_trend(dfm) if len(dfm) >= 8 else {"trend_up": False, "detail": "月线数据不足"},
            "min60_verify": min60_verify(df60),
            "ma8_score": calc_ma_score(dfd["close"]),
        }
    return result


def print_single_report(r: dict):
    print("=" * 66)
    print(f"[缠论+威科夫量化分析] {r.get('name')} ({r.get('code')}) | {r.get('market')}")
    if r.get("quote"):
        q = r["quote"]
        print(f"  现价 ¥{q.get('price', 0):.2f} | 总市值 {q.get('total_mv', 0)/1e8:.0f}亿 | PE {q.get('pe', 0):.1f} | 换手 {q.get('turnover_rate', 0):.2f}% | 量比 {q.get('volume_ratio', 0):.2f}")
    if r.get("errors"):
        for e in r["errors"]:
            print(f"  ⚠️ {e}")
        return
    print("=" * 66)

    c = r.get("chan", {})
    print(f"\n[一、缠论结构]")
    print(f"  状态：{c.get('status')} | 笔数：{c.get('bi_count')} | 中枢数：{c.get('zhongshu_count')} | 最近分型：{c.get('latest_fractal')}")
    for k, v in c.get("buy_points", {}).items():
        print(f"  ✅ 买点 {k}: {v.get('reason', '')}")
    for k, v in c.get("sell_points", {}).items():
        print(f"  ⚠️ 卖点 {k}: {v.get('reason', '')}")

    md = r.get("macd", {})
    print(f"\n[二、MACD] DIF={md.get('dif')} DEA={md.get('dea')} | 底背离{'✅' if md.get('bottom_div') else '—'} 顶背离{'⚠️' if md.get('top_div') else '—'}")

    wy = r.get("wyckoff", {})
    print(f"\n[三、威科夫信号] 利多{wy.get('bullish_count')}项 / 利空{wy.get('bearish_count')}项")
    for k, (det, detail) in wy.get("signals", {}).items():
        print(f"  {'✅' if det else '—'} {k}: {detail}")

    wt = r.get("week_trend", {})
    print(f"\n[四、周线趋势] {'✅ 向上（可操作）' if wt.get('trend_up') else '❌ 未确认'}")
    print(f"  {wt.get('detail', '')}")

    b = r.get("buy", {})
    print(f"\n[五、买入信号] {'🔥 有共振买点' if b.get('any') else '⏳ 无共振买点（观望）'}")
    rec = b.get("recommendation", {})
    if rec:
        print(f"  建议：{rec.get('action')} | 类型：{rec.get('type', '-')} | 入场：{rec.get('entry_price')} | 止损：{rec.get('stop_loss')} | 仓位：{rec.get('position_pct', 0)*100:.0f}%")
        if rec.get("reason"):
            print(f"  依据：{rec['reason']}")
    e30 = b.get("entry_30m", {})
    print(f"  30分钟确认：{e30.get('detail', '')}")

    # ---- V1.0手册附加参考（enabled时显示） ----
    mv = r.get("manual_v1")
    if mv:
        print(f"\n[六、V1.0手册参考模块]")
        mt = mv.get("month_trend", {})
        print(f"  月线初筛：{'✅ 向上' if mt.get('trend_up') else '—'} {mt.get('detail', '')}")
        m60 = mv.get("min60_verify", {})
        print(f"  60分钟验证：{'✅' if m60.get('verify_ok') else '—'} {m60.get('detail', '')}")
        ma8 = mv.get("ma8_score", {})
        print(f"  8均线评分：{ma8.get('score')}/{ma8.get('max_score')} [{ma8.get('level')}] {'✅可操作' if ma8.get('operable') else ''}")
        print(f"    {ma8.get('details', '')}")

    print("=" * 66)
    print("⚠️ 以上为量化信号输出，仅供研究参考，不构成投资建议。股市有风险，投资需谨慎。")


# ============================================================
# 3. 持仓监控
# ============================================================

def _load_index_day() -> Optional[pd.DataFrame]:
    """上证指数日线（优先 INDEX 市场缓存，回退普通缓存）"""
    df = load_kline_cache("000001", "day", market="INDEX")
    if df is None or len(df) < 2:
        df = load_kline_cache("000001", "day")
    return df


def monitor_holdings(portfolio: list) -> list:
    """对持仓逐只跑持仓/止盈/止损判定"""
    results = []
    # 大盘当日跌幅只需算一次，供所有标的的"系统性风险"止损共用
    index_df = _load_index_day()
    market_drop = 0.0
    if index_df is not None and len(index_df) >= 2:
        market_drop = -(float(index_df["close"].iloc[-1]) / float(index_df["close"].iloc[-2]) - 1)

    for item in portfolio:
        code = str(item.get("code", "")).zfill(6)
        dfd = load_kline_cache(code, "day")
        dfw = load_kline_cache(code, "week")
        if dfw is None or len(dfw) < 15:
            dfw = ensure_week_from_day(code)
        if dfd is None or len(dfd) < 30:
            results.append({**item, "signal": "数据不足", "action": "检查数据", "detail": ""})
            continue

        cur = float(dfd["close"].iloc[-1])
        entry = float(item.get("entry_price", 0))
        pnl = (cur / entry - 1) if entry > 0 else 0.0

        # 止损优先（传入30分钟与指数，否则30分钟结构与大盘风险两条规则无法生效）
        df30_h = load_kline_cache(code, "min30")
        sl = check_stop_loss(item, dfd, dfw, market_drop=market_drop,
                             df30=df30_h, index_df=index_df)
        if sl.get("stop"):
            # 触发≠能卖：T+1 / 一字跌停 / 停牌 时把真实约束说清楚
            if sl.get("executable", True):
                action = "**立即清仓**"
                detail = sl["reason"]
            else:
                action = f"**次日开盘清仓**（{sl.get('block', '')}）"
                detail = sl["reason"] + f"；{sl.get('block', '')}，当日无法成交，次日开盘挂单"
            results.append({**item, "price": cur, "pnl": pnl, "signal": "止损",
                            "action": action, "detail": detail,
                            "stop_type": sl.get("type", ""),
                            "executable": sl.get("executable", True)})
            continue

        # 止盈（v1.2 R倍数三阶段）
        tp = check_take_profit(item, dfd)
        if tp.get("executed"):
            action_map = {"partial": "减仓50%", "partial_2": "再减30%", "full_clear": "**清仓止盈**"}
            # 阶段与 R 写回持仓，供下次复盘继续按阶段执行
            item["tp_stage"] = tp.get("stage", item.get("tp_stage", 0))
            if tp.get("r_mult") is not None:
                item["last_r_mult"] = tp["r_mult"]
            results.append({**item, "price": cur, "pnl": pnl, "signal": "止盈",
                            "action": action_map.get(tp["action"], "操作"), "detail": tp["detail"]})
            continue

        # 警惕（减仓50%）
        ca = check_caution(dfd)
        if ca.get("caution"):
            results.append({**item, "price": cur, "pnl": pnl, "signal": "警惕", "action": "减仓50%", "detail": ca["detail"]})
            continue

        # 持有判定
        hd = check_hold(dfd, dfw)
        if hd.get("hold"):
            # 更新移动止盈线（v1.2：MA5 / 回撤1.5ATR 取先到者）
            item["stop_line"] = update_stop_line(item, dfd)
            results.append({**item, "price": cur, "pnl": pnl, "signal": "持有", "action": "继续持有", "detail": "; ".join(hd.get("warnings", [])) or "趋势与量能健康"})
        else:
            results.append({**item, "price": cur, "pnl": pnl, "signal": "持有条件破坏", "action": "关注", "detail": "; ".join(hd.get("warnings", []))})
    return results


# ============================================================
# 4. 每日完整复盘
# ============================================================

def _load_all_day_caches() -> dict:
    """读取全部A股日线缓存（用于回测）"""
    import glob
    dfs = {}
    for path in glob.glob(os.path.join(PROJECT_DIR, "state", "data_cache", "A_*_day.json")):
        code = os.path.basename(path).split("_")[1]
        df = load_kline_cache(code, "day")
        if df is not None and len(df) > 0:
            dfs[code] = df
    return dfs


def run_backtest_cmd():
    """回测子命令：对全部缓存股票回测并输出报告"""
    from backtest.backtest_engine import run_backtest, format_backtest_report
    dfs = _load_all_day_caches()
    if not dfs:
        print("⚠️ 无日线缓存，请先通过通达信拉取K线数据")
        return
    print(f"📊 开始回测：{len(dfs)}只股票...")
    result = run_backtest(dfs)
    s = result["stats"]
    pf_str = "∞" if s["profit_factor"] >= 100 else f"{s['profit_factor']:.2f}"
    print(f"  交易{ s['n_trades'] }笔 | 胜率{s['win_rate']*100:.1f}% | 盈亏比{pf_str} | 回撤{s['max_drawdown']*100:.1f}%")
    for note in result["notes"]:
        print(f"  {'✅' if '达到' in note or '所有' in note else '⚠️'} {note}")
    # 写回测报告
    report = format_backtest_report(result)
    path = os.path.join(PROJECT_DIR, "reports", f"backtest_{datetime.now().strftime('%Y%m%d')}.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"✅ 回测报告已生成：{path}")


def trade_cmd(args):
    """trade 子命令：add/list/stats"""
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")

    if args.trade_action == "add":
        code = str(args.code).zfill(6)
        if args.buy is not None:
            rec = {"action": "buy", "code": code, "name": args.name or "",
                   "price": float(args.buy), "type": args.type or "",
                   "date": args.date or today}
            records = add_trade_record(rec)
            print(f"✅ 已记录买入：{code} @{args.buy} 类型[{rec['type']}]")
        elif args.sell is not None:
            rec = {"action": "sell", "code": code, "name": args.name or "",
                   "price": float(args.sell), "reason": args.reason or "",
                   "date": args.date or today}
            records = add_trade_record(rec)
            print(f"✅ 已记录卖出：{code} @{args.sell} 原因[{rec['reason']}]")
        else:
            print("❌ trade add 需要 --buy 或 --sell 参数")
            return
        # 配对显示最新状态
        closed = pair_trades(records)
        print(f"  当前交易记录：{len(records)}条，已平仓{len([t for t in closed if t['sell_date']])}笔")

    elif args.trade_action == "list":
        records = load_trade_log()
        if not records:
            print("暂无交易记录")
            return
        print(f"{'日期':<12} {'操作':<5} {'代码':<8} {'价格':<8} {'类型/原因'}")
        print("-" * 55)
        for r in records:
            print(f"{r.get('date',''):<12} {r.get('action',''):<5} {str(r.get('code','')):<8} "
                  f"{r.get('price',0):<8.2f} {r.get('type') or r.get('reason') or ''}")

    elif args.trade_action == "stats":
        records = load_trade_log()
        closed = pair_trades(records)
        done = [t for t in closed if t["sell_date"]]
        if not done:
            print("⚠️ 暂无已平仓交易，无法统计")
            return
        stats = calc_stats(done)
        print(format_stats_text(stats, "实盘绩效统计"))
        print("")
        print("每周/每月复盘时请对照：目标 胜率≥60% | 盈亏比≥2:1 | 最大回撤≤10%")


def _build_risk_check(portfolio: list, holdings: list, market: dict) -> dict:
    """
    真实风控校验（v1.2 全量修复）：三项均实际计算，不再写死 ok:True。
      - position: 持仓数量上限 / 单票上限 / 总仓上限 / 单笔风险
      - frequency: 交易日志驱动的周/月/日次数与连亏熔断
      - drawdown: 交易日志权益曲线 + 月/年回撤
    """
    from strategy.discipline_config import D
    T = D._cfg["volatility_tiers"]
    max_single = max(float(t["pos_max"]) for t in T)   # 0.05
    cap_total = float(market.get("position_limit", 0.20)) if market else 0.20

    # ---- 仓位 ----
    pos_v = []
    total_exposure = 0.0
    for h in portfolio:
        p = float(h.get("position_pct", 0) or 0)
        total_exposure += p
        if p > max_single + 1e-9:
            pos_v.append(f"{h.get('code')}仓位{p:.1%}>单票上限{max_single:.0%}")
    max_holdings = 6  # 持仓数上限读 config risk.持仓数量上限
    try:
        import yaml
        with open(os.path.join(PROJECT_DIR, "config.yaml"), encoding="utf-8") as f:
            max_holdings = int(((yaml.safe_load(f) or {}).get("risk") or {}).get("持仓数量上限", 6))
    except Exception:
        pass
    if len(portfolio) > max_holdings:
        pos_v.append(f"持仓{len(portfolio)}只>上限{max_holdings}只")
    if total_exposure > cap_total + 1e-9:
        pos_v.append(f"总仓位{total_exposure:.1%}>上限{cap_total:.1%}")
    # 单笔风险：仓位 × 止损幅度 ≤ 0.6%
    for h in portfolio:
        p = float(h.get("position_pct", 0) or 0)
        sp = float(h.get("stop_pct", 0) or 0)
        if p and sp and p * sp > D.risk_per_trade + 1e-9:
            pos_v.append(f"{h.get('code')}单笔风险{p*sp:.2%}>{D.risk_per_trade:.1%}")

    # ---- 交易频率 ----
    trades = []
    for t in _load_trade_log_asof():
        trades.append({"date": t.get("date"), "type": "buy" if t.get("action") == "buy" else "sell"})
    freq = check_trade_frequency(trades)

    # ---- 回撤 ----
    closed = [t for t in pair_trades(_load_trade_log_asof()) if t.get("sell_date")]
    equity = [1.0]
    for t in closed:
        equity.append(equity[-1] * (1 + float(t.get("pnl_pct", 0)) / 100))
    dd = check_drawdown(equity)

    return {
        "position": {"ok": not pos_v, "label": "仓位合规", "violations": pos_v},
        "frequency": {"ok": freq["ok"], "label": "交易频率", "violations": freq["violations"]},
        "drawdown": {"ok": dd["ok"], "label": "回撤控制", "violations": dd["violations"]},
        "iron_rules": iron_rules_check(),
    }


def reconcile() -> str:
    """每日复盘：大盘(双视角) + 选股三步法 + 持仓 + 风控 → 报告"""
    print("① 大盘环境评估（缠论+威科夫双视角）...")
    market = market_review()
    print(f"   状态：{market.get('state')} | 仓位上限：{market.get('position_limit')*100:.0f}%")

    # 大盘双视角（示例模式第一节）
    index_df = load_kline_cache("000001", "day", market="INDEX")
    if index_df is None or len(index_df) < 2:
        index_df = load_kline_cache("000001", "day")
    index_week = load_kline_cache("000001", "week", market="INDEX")
    if index_week is None or len(index_week) < 15:
        index_week = ensure_week_from_day("000001", market="INDEX")
    from strategy.three_step import analyze_index_dual
    index_dual = analyze_index_dual(index_df, index_week)
    print(f"   缠论视角：{index_dual.get('chan_view', '')[:60]}")
    print(f"   威科夫视角：{index_dual.get('wyckoff_view', '')[:60]}")
    print(f"   → {index_dual.get('state')} | 仓位 {index_dual.get('position_limit', 0)*100:.0f}%")

    print("② 执行选股三步法（基于缓存）...")
    screen_result = run_screening()
    watchlist = screen_result.get("watchlist", [])
    print(f"   流动性池{screen_result.get('pool_size', 0)}只 → 观察清单{len(watchlist)}只")
    for n in screen_result.get("notes", []):
        print(f"   ⚠️ {n}")

    # 三步法选股（示例模式第二节）
    # 2026-11-24 修正：候选源 = 全市场筛选后的达标票（而非本地日K缓存61只），
    # 真正贯通「全市场→筛选→三步法」。回放时 screener 被禁用，回退到历史K缓存标的。
    from strategy.three_step import run_three_step
    from strategy.screening import load_watchlist, filter_codes_by_risk
    filtered = screen_result.get("filtered_codes") or []
    if filtered:
        cand_codes = list(filtered)
        cand_source = f"全市场筛选达标票({len(cand_codes)}只)"
    else:
        cand_codes = [w["code"] for w in watchlist] + list(_load_all_day_caches().keys())
        cand_source = f"历史K缓存回退({len(cand_codes)}只，回放/无筛选结果)"
    cand_codes = list(dict.fromkeys(cand_codes))  # 去重保序
    # 名称映射：全市场名称表兜底 → 筛选池/行情缓存覆盖（后者优先级更高）
    name_map = _load_name_map()
    name_map.update({c: n for c, n in (screen_result.get("filtered_names") or {}).items()})
    name_map.update({str(w["code"]).zfill(6): w["name"] for w in watchlist})
    for code in cand_codes:
        q = load_quote_cache(code)
        if q and q.get("name"):
            name_map.setdefault(str(code).zfill(6), q["name"])
    # 统一风险过滤：核心池/备选池与盘后选股同口径（妖股+暴雷+PIT）
    n_before = len(cand_codes)
    cand_codes, ts_risk = filter_codes_by_risk(cand_codes, name_map=name_map)
    ts_excluded = {c: v for c, v in ts_risk.get("risk_detail", {}).items()
                   if str(v.get("判定", "")).startswith("排除")}
    print(f"   ③ 候选风险过滤：{cand_source} → {len(cand_codes)}只（排除妖股/暴雷{len(ts_excluded)}只）")
    for c, v in list(ts_excluded.items())[:5]:
        print(f"      ✗ {c} {v.get('name','')}: {v.get('判定','')}")
    three_step = run_three_step(cand_codes, name_map=name_map, top_n=3)
    core_pool = three_step.get("core_pool", [])
    print(f"   三步法：备选{len(three_step.get('step1', {}))}只 → 威科夫通过{sum(1 for v in three_step.get('step2', {}).values() if v.get('passed'))}只 → 核心池{len(core_pool)}只")
    for p in core_pool:
        print(f"   🎯 {p.get('code')} {p.get('name')}: {p.get('buy_type')} 威科夫{p.get('wyckoff_score')}分/均线{p.get('ma_score')}分")

    print("③ 持仓信号监控...")
    portfolio = _load_portfolio()
    holdings = monitor_holdings(portfolio)
    for h in holdings:
        print(f"   {h.get('code')} {h.get('name','')}: {h.get('signal')} → {h.get('action')}")

    print("④ 风控检查（真实调用，不再写死通过）...")
    risk_check = _build_risk_check(portfolio, holdings, market)

    print("⑤ 生成报告（示例模式）...")
    meta = {
        "backup_pool": screen_result.get("backup_pool", []),
        "screen_notes": screen_result.get("notes", []),
        "pool_size": screen_result.get("pool_size", 0),
        "after_liquidity": screen_result.get("after_liquidity", 0),
        "filter_diag": screen_result.get("filter_diag", {}),
        "index_dual": index_dual,
        "three_step": three_step,
        "asof": get_asof_date(),
    }
    # 实盘绩效（若有交易记录）
    live_records = _load_trade_log_asof()
    live_closed = [t for t in pair_trades(live_records) if t.get("sell_date")]
    if live_closed:
        meta["live_perf"] = calc_stats(live_closed)
    # V1.0手册附加参考（enabled时写入报告）
    if _manual_v1_enabled():
        market_v2 = assess_market_v2(index_df)
        risk_caps = risk_caps_check(portfolio)
        meta["manual_v1_enabled"] = True
        meta["market_v2"] = market_v2
        meta["risk_caps"] = risk_caps
        print(f"   [V1.0手册参考] 五档大盘：{market_v2.get('state')}→{market_v2.get('position_limit', 0)*100:.0f}% | 资金敞口：{risk_caps.get('total_risk', 0)}%")

    path = build_report(market, watchlist, holdings, risk_check, meta=meta)
    print(f"✅ 报告已生成：{path}")
    return path


# ============================================================
# 5. 盘中30分钟入场确认（半自动）
# ============================================================

def _bar_is_forming(last_row) -> bool:
    """判断最后一根30分钟K是否尚未收盘（用于默认排除，防盘中假信号）。"""
    try:
        from datetime import datetime
        d = str(last_row.get("date", ""))
        today = datetime.now().strftime("%Y-%m-%d")
        if d < today:
            return False
        t = str(last_row.get("second", "000000")).strip().zfill(6)
        if t == "000000":
            return False
        bar_end = datetime.strptime(f"{d} {t}", "%Y-%m-%d %H%M%S")
        return datetime.now() < bar_end
    except (ValueError, KeyError, AttributeError):
        return False


def intraday_cmd(args):
    """盘中确认：核心池与备选池共用同一 min30_entry_check，不因'备选'降标准。"""
    from core.chan import min30_entry_check
    from strategy.screening import load_watchlist, filter_codes_by_risk, run_screening
    from strategy.three_step import run_three_step

    # 与 reconcile/report 同口径：核心池+备选池来自全市场筛选达标票
    _screen = run_screening()
    filtered = _screen.get("filtered_codes") or []
    watchlist = load_watchlist()
    if filtered:
        cand_codes = list(filtered)
    else:
        cand_codes = [w["code"] for w in watchlist] + list(_load_all_day_caches().keys())
    cand_codes = list(dict.fromkeys(cand_codes))
    name_map = _load_name_map()
    name_map.update({c: n for c, n in (_screen.get("filtered_names") or {}).items()})
    name_map.update({str(w["code"]).zfill(6): w["name"] for w in watchlist})
    cand_codes, _ = filter_codes_by_risk(cand_codes, name_map=name_map)
    three = run_three_step(cand_codes, name_map=name_map, top_n=3)
    targets = list(three.get("core_pool", [])) + list(three.get("backup_pool", []))
    pool_tag = {p["code"]: "核心" for p in three.get("core_pool", [])}
    pool_tag.update({p["code"]: "备选" for p in three.get("backup_pool", [])})

    if args.codes:
        wanted = [c.strip().zfill(6) for c in args.codes.split(",") if c.strip()]
        matched = [t for t in targets if t["code"] in wanted]
        skipped = [c for c in wanted if c not in {t["code"] for t in matched}]
        targets = matched if matched else [
            {"code": c, "name": name_map.get(c, c)} for c in wanted]
        if skipped and matched:
            print("ℹ️ 未纳入（已被风险过滤排除或不在候选池）：" + ", ".join(skipped))
        for c in wanted:
            pool_tag.setdefault(c, "指定")

    if not targets:
        print("⚠️ 核心池与备选池均为空，无标的可确认（空仓等待）")
        return

    print("=" * 78)
    print("盘中30分钟入场确认（核心池/备选池同一判定：30分MACD金叉 + 底分型）")
    print(f"标的 {len(targets)} 只 | 模式：{'含未收盘根（信号可能变化）' if args.include_forming else '仅已收盘根（严格）'}")
    print("=" * 78)
    print(f"{'代码':<8}{'名称':<10}{'池别':<6}{'确认':<10}{'依据':<34}{'买点':<12}")
    print("-" * 78)

    triggered, missing = [], []
    for t in targets:
        code = str(t["code"]).zfill(6)
        df = load_kline_cache(code, "min30")
        if df is None or len(df) < 30:
            print(f"{code:<8}{str(t.get('name', code))[:9]:<10}{pool_tag.get(code,'—'):<6}"
                  f"{'数据不足':<10}{'先运行 tools/fetch_min30.py':<34}{'—':<12}")
            missing.append(code)
            continue
        use = df if args.include_forming else (
            df.iloc[:-1].copy() if _bar_is_forming(df.iloc[-1].to_dict()) else df)
        e = min30_entry_check(use)
        ok = bool(e.get("entry_ok"))
        if ok:
            triggered.append(code)
        print(f"{code:<8}{str(t.get('name', code))[:9]:<10}{pool_tag.get(code,'—'):<6}"
              f"{('✅触发' if ok else '✗未触发'):<10}{str(e.get('detail',''))[:33]:<34}"
              f"{str(t.get('buy_type') or '—'):<12}")

    print("-" * 78)
    print(f"结果：触发 {len(triggered)} 只 / 检查 {len(targets)} 只"
          + (f" / 数据不足 {len(missing)} 只" if missing else ""))
    if triggered:
        print("触发标的：" + ", ".join(triggered))
        print("⚠️ 触发仅代表30分钟入场信号成立，仍须按纪律执行：")
        print("   - 大盘仓位上限（破位10%/震荡20%/趋势30%）复核")
        print("   - ATR档位反推仓位 + 单笔风险≤纪律配置")
        print("   - 入场即设止损，只上不下；威科夫条件须日线级别已确认")
    else:
        print("⚠️ 无标的同时满足日线结构+30分钟入场信号 → 空仓等待，不因'备选'降标准")
    if missing:
        print("ℹ️ 补数命令：python tools/fetch_min30.py --codes " + ",".join(missing))
    if not args.include_forming:
        print("ℹ️ 默认排除未收盘的当前30分钟根；加 --include-forming 可看实时变化（信号可能反复）")


# ============================================================
# 6. 主入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="A股实战量化交易体系（缠论+威科夫）— 量化分析工具")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("screen", help="盘后选股（基于缓存数据）")
    p_rec = sub.add_parser("reconcile", help="每日完整复盘 → 生成报告")
    p_rec.add_argument("--date", default="", help="历史回放截止日 YYYYMMDD（仅用该日及之前数据重算）")
    p_rep = sub.add_parser("report", help="重生成最新报告")
    p_rep.add_argument("--date", default="", help="历史回放截止日 YYYYMMDD（仅用该日及之前数据重算）")
    sub.add_parser("backtest", help="历史回测（对全部缓存股票验证胜率/盈亏比）")
    p_watch = sub.add_parser("watch", help="单票信号检测")
    p_watch.add_argument("code", help="股票代码，如 600519")
    p_html = sub.add_parser("html", help="生成单票HTML可视化报告")
    p_html.add_argument("code", help="股票代码，如 600519")
    p_intra = sub.add_parser("intraday", help="盘中30分钟入场确认（核心池/备选池同标准）")
    p_intra.add_argument("--include-forming", action="store_true",
                         help="纳入未收盘的当前30分钟根（默认只用已收盘根，防假信号）")
    p_intra.add_argument("--codes", default="", help="只检查指定代码，逗号分隔")

    # trade 子命令
    p_trade = sub.add_parser("trade", help="交易日志管理")
    trade_sub = p_trade.add_subparsers(dest="trade_action")
    p_add = trade_sub.add_parser("add", help="记录买入/卖出")
    p_add.add_argument("--code", required=True, help="股票代码")
    p_add.add_argument("--buy", type=float, help="买入价格")
    p_add.add_argument("--sell", type=float, help="卖出价格")
    p_add.add_argument("--type", default="", help="买点类型（如 二买+LPS）")
    p_add.add_argument("--reason", default="", help="卖出原因（如 止盈/止损）")
    p_add.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认今天）")
    p_add.add_argument("--name", default="", help="股票名称")
    trade_sub.add_parser("list", help="列出全部交易记录")
    trade_sub.add_parser("stats", help="实盘绩效统计（胜率/盈亏比/回撤）")

    args = parser.parse_args()

    # 历史回放：在任何数据读取前设置全局截止日（PIT 截断）
    asof_arg = getattr(args, "date", "") or ""
    try:
        asof_norm = set_asof_date(asof_arg)
    except ValueError as e:
        parser.error(str(e))
    if asof_norm:
        print(f"🔍 历史回放模式：数据截止 {asof_norm}（仅使用该日及之前的K线重算，报告单独归档）")

    if args.cmd == "screen":
        r = run_screening()
        print(f"选股池{r.get('pool_size')}只 → 流动性后{r.get('after_liquidity')}只 → 周线通过{r.get('after_week_trend')}只 → 威科夫{r.get('after_wyckoff')}只")
        for w in r.get("watchlist", []):
            print(f"  ✅ {w.get('code')} {w.get('name')} ({w.get('market')}) ¥{w.get('price')}")
        for n in r.get("notes", []):
            print(f"  ⚠️ {n}")
    elif args.cmd == "reconcile":
        path = reconcile()
        print(f"完整复盘完成：{path}")
    elif args.cmd == "backtest":
        run_backtest_cmd()
    elif args.cmd == "report":
        market = market_review()
        portfolio = _load_portfolio()
        holdings = monitor_holdings(portfolio)
        risk_check = _build_risk_check(portfolio, holdings, market)
        # 与 reconcile 一致：三步法 + 大盘双视角
        index_df = load_kline_cache("000001", "day", market="INDEX")
        if index_df is None or len(index_df) < 2:
            index_df = load_kline_cache("000001", "day")
        index_week = load_kline_cache("000001", "week", market="INDEX")
        if index_week is None or len(index_week) < 15:
            index_week = ensure_week_from_day("000001", market="INDEX")
        from strategy.three_step import analyze_index_dual, run_three_step
        from strategy.screening import filter_codes_by_risk, run_screening
        index_dual = analyze_index_dual(index_df, index_week)
        # 与 reconcile 同口径：候选源 = 全市场筛选达标票；回放则回退缓存
        _screen = run_screening()
        filtered = _screen.get("filtered_codes") or []
        if filtered:
            cand_codes = list(filtered)
        else:
            cand_codes = [w["code"] for w in load_watchlist()] + list(_load_all_day_caches().keys())
        cand_codes = list(dict.fromkeys(cand_codes))
        name_map = _load_name_map()
        name_map.update({c: n for c, n in (_screen.get("filtered_names") or {}).items()})
        name_map.update({str(w["code"]).zfill(6): w["name"] for w in load_watchlist()})
        for code in cand_codes:
            q = load_quote_cache(code)
            if q and q.get("name"):
                name_map.setdefault(str(code).zfill(6), q["name"])
        cand_codes, _ = filter_codes_by_risk(cand_codes, name_map=name_map)
        three_step = run_three_step(cand_codes, name_map=name_map, top_n=3)
        _diag = _screen.get("filter_diag") or {}
        meta = {"index_dual": index_dual, "three_step": three_step, "asof": get_asof_date(),
                "filter_diag": _diag,
                # 与 reconcile 同口径：让报告第一步能渲染「全市场选股→达标票」来源标注
                "pool_size": _screen.get("pool_size", 0),
                "after_liquidity": _screen.get("after_liquidity", 0),
                "screen_notes": _screen.get("notes", [])}
        live_records = _load_trade_log_asof()
        live_closed = [t for t in pair_trades(live_records) if t.get("sell_date")]
        if live_closed:
            meta["live_perf"] = calc_stats(live_closed)
        if _manual_v1_enabled():
            meta["manual_v1_enabled"] = True
            meta["market_v2"] = assess_market_v2(index_df)
            meta["risk_caps"] = risk_caps_check(portfolio)
        path = build_report(market, load_watchlist(), holdings, risk_check, meta=meta)
        print(f"报告已生成：{path}")
    elif args.cmd == "intraday":
        intraday_cmd(args)
    elif args.cmd == "watch":
        r = analyze_single(args.code)
        print_single_report(r)
    elif args.cmd == "html":
        from reports.html_report import build_html_report
        code = str(args.code).zfill(6)
        dfd = load_kline_cache(code, "day")
        if dfd is None or len(dfd) < 60:
            print(f"⚠️ {code} 日线数据不足（{len(dfd) if dfd is not None else 0}），请先拉取K线缓存")
            return
        # 复用 analyze_single 的缠论结果
        r = analyze_single(code)
        chan_result = {
            "bi_list": None, "zhongshu_list": None, "bi_count": r.get("chan", {}).get("bi_count", 0),
            "zhongshu_count": r.get("chan", {}).get("zhongshu_count", 0),
            "chan_status": r.get("chan", {}).get("status", ""),
            "buy_points": r.get("chan", {}).get("buy_points", {}),
            "sell_points": r.get("chan", {}).get("sell_points", {}),
        }
        # 重新计算笔/中枢用于绘图
        from core.chan import find_bi, find_zhongshu
        from core.indicators import macd, macd_bottom_divergence, macd_top_divergence
        m = macd(dfd["close"])
        bi_list = find_bi(dfd)
        zs_list = find_zhongshu(bi_list)
        chan_result["bi_list"] = bi_list
        chan_result["zhongshu_list"] = zs_list
        quote = load_quote_cache(code)
        index_df = load_kline_cache("000001", "day", market="INDEX")
        path = build_html_report(code, dfd, chan_result, quote=quote, index_df=index_df)
        print(f"✅ HTML可视化报告已生成：{path}")
    elif args.cmd == "trade":
        trade_cmd(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
