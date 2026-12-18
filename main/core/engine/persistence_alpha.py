"""持续性检验：分年度超额/风险/交易结构 + 滚动年化。

- 疑似阿尔法衰减：最近完整自然年超额收敛、风险恶化、交易结构退化三重共振。
- 风格钟摆：策略与基准收益同步回落，超额未收敛，风险及交易结构均未恶化。
- 样本量与自然年完整性分开判断；YTD 仅展示，不参与正式判定。
- 所有结论仅限原始净值口径；固定金额封顶/现金占比上升可造成机械稀释。
"""
import bisect
import datetime
import math
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from core.engine.crisis_alpha import BENCHMARK_EXTRA_NAMES, CRISIS_BENCHMARKS

FULL_YEAR_MIN_DAYS = 200          # 样本量门槛；是否完整自然年由起止日期另行判断
ROLLING_6M_DAYS = 183
ROLLING_12M_DAYS = 365
TRADING_DAYS_YEAR = 252
MIN_SHARPE_OBS = 20
VERDICT_WINDOW_YEARS = 3          # 最近 3 个完整自然年（不足时退化为 2 年并提高阈值）

# 判定阈值（超出噪声带才算方向性变化，避免 1bp 波动触发结论）
MIN_EXCESS_DECLINE_3Y = 0.03      # 3 年窗口累计超额降幅 ≥ 3pp
MIN_EXCESS_DECLINE_2Y = 0.05      # 2 年窗口累计超额降幅 ≥ 5pp
MIN_SHARPE_DROP = 0.3             # 夏普下降 ≥ 0.3
MIN_CALMAR_REL_DROP = 0.20        # 卡玛相对下降 ≥ 20%
MIN_DD_RISE = 0.02                # 最大回撤上升 ≥ 2pp
MIN_WIN_RATE_DROP = 0.03          # 胜率下降 ≥ 3pp
MIN_PF_REL_DROP = 0.20            # 盈亏比相对下降 ≥ 20%
MIN_TURNOVER_RISE = 0.10          # 换手相对上升 ≥ 10%
MIN_COST_REL_RISE = 0.20          # 成本占比相对上升 ≥ 20%
MIN_UTILIZATION_DROP = 0.05       # 平均仓位利用率下降 ≥5pp：提示固定容量机械稀释

_CAVEAT = ("结论仅限原始净值口径，非自动交易依据：仅使用完整自然年且交易日不少于 200 的年度；"
           "疑似衰减须超额趋势性收敛 + 风险同步恶化 + 交易结构退化三重共振，"
           "风格钟摆还须有基准同步回落且风险、结构均未恶化。"
           "当前未提供固定容量口径的对应年度指标，固定金额封顶、现金占比上升等机械稀释"
           "可能影响原始净值，不能据此认定或排除真实 Alpha 衰减；滚动图仅作观察线索。")


def _f(v: Decimal) -> float:
    return float(v)


def _ratio(a: Decimal, b: Decimal) -> Optional[float]:
    if b <= 0:
        return None
    return _f(a / b - 1)


def _max_drawdown(vals: List[Decimal]) -> float:
    peak = vals[0]
    mdd = 0.0
    for v in vals:
        if v > peak:
            peak = v
        elif peak > 0:
            mdd = max(mdd, _f((peak - v) / peak))
    return round(mdd, 4)


def _sharpe(vals: List[Decimal]) -> Optional[float]:
    if len(vals) < MIN_SHARPE_OBS + 1:
        return None
    rets = []
    for i in range(1, len(vals)):
        prev = _f(vals[i - 1])
        if prev > 0:
            rets.append(_f(vals[i]) / prev - 1)
    if len(rets) < MIN_SHARPE_OBS:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    std = math.sqrt(var)
    if std <= 0:
        return None
    return round(mean / std * math.sqrt(TRADING_DAYS_YEAR), 4)


def _aligned_year_return(nav: Dict[datetime.date, Decimal],
                         closes: Dict[datetime.date, Decimal],
                         year_dates: List[datetime.date]) -> Tuple[Optional[float], Optional[float]]:
    """同一年内按「策略与基准共同交易日」对齐后计算两者收益。

    避免基准停牌/缺数据时用各自首末日，导致超额被虚增或虚减。
    """
    common = [d for d in year_dates if d in closes]
    if len(common) < 2:
        return None, None
    a, b = common[0], common[-1]
    if nav[a] <= 0 or nav[b] <= 0 or closes[a] <= 0 or closes[b] <= 0:
        return None, None
    return _ratio(nav[b], nav[a]), _ratio(closes[b], closes[a])


def _slope(vals: List[float]) -> Optional[float]:
    """最小二乘斜率（x = 0,1,2...），用于超额趋势方向。"""
    n = len(vals)
    if n < 2:
        return None
    mean_x = (n - 1) / 2
    mean_y = sum(vals) / n
    denom = sum((i - mean_x) ** 2 for i in range(n))
    if denom <= 0:
        return None
    return sum((i - mean_x) * (v - mean_y) for i, v in enumerate(vals)) / denom


def _pct_s(v: Optional[float]) -> str:
    return "—" if v is None else f"{v * 100:+.2f}%"


def _pct1(v: Optional[float]) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


def _num(v: Optional[float], nd: int = 2) -> str:
    return "—" if v is None else f"{v:.{nd}f}"


def _fifo_lots(trades: List[dict]) -> List[Tuple[float, int]]:
    """FIFO 逐笔 P&L（复用 Evaluator 口径：净 P&L 扣双边费用），按 SELL 日期归年。"""
    fifo: dict = {}
    lots: List[Tuple[float, int]] = []
    for tr in sorted(trades, key=lambda t: t["bar_time"]):
        key = (tr["strategy_id"], tr["stock_code"])
        if tr["trade_type"] == "BUY":
            cost_ps = _f((tr["commission"] + tr["stamp_duty"]
                          + tr.get("transfer_fee", 0)) / max(tr["quantity"], 1))
            fifo.setdefault(key, []).append([_f(tr["price"]), int(tr["quantity"]), cost_ps])
        elif tr["trade_type"] == "SPLIT":
            # 送转零成本批次：0 价、0 费用入队（与已实现净利 FIFO 同口径）。
            fifo.setdefault(key, []).append([0.0, int(tr["quantity"]), 0.0])
        elif tr["trade_type"] == "SELL":
            sell_cost_ps = _f((tr["commission"] + tr["stamp_duty"]
                               + tr.get("transfer_fee", 0)) / max(tr["quantity"], 1))
            remaining = int(tr["quantity"])
            queue = fifo.get(key, [])
            while remaining > 0 and queue:
                lot = queue[0]
                taken = min(remaining, lot[1])
                pnl = (_f(tr["price"]) - lot[0] - lot[2] - sell_cost_ps) * taken
                lots.append((pnl, tr["bar_time"].year))
                remaining -= taken
                if taken >= lot[1]:
                    queue.pop(0)
                else:
                    lot[1] -= taken
    return lots


def _year_turnover_cost(trades: List[dict], year: int, nav_series) -> Tuple[Optional[float], Optional[float]]:
    """（当年换手倍数, 成本/当年日均总资产）。

    口径与 Evaluator 一致：换手=当年双边成交额/日均总资产；成本=(佣金+印花税)
    /日均总资产（分母同换手，不用成交额或首日净值）。当年换手不年化（自然年）。
    """
    yr = [t for t in trades if t["bar_time"].year == year]
    if not yr:
        return None, None
    total_amount = sum(_f(t["amount"]) for t in yr)
    total_cost = sum(_f(t["commission"] + t["stamp_duty"]
                        + t.get("transfer_fee", 0)) for t in yr)
    dts = sorted(d for d in nav_series if d.year == year)
    if not dts:
        return None, None
    avg_nav = sum(_f(nav_series[d]) for d in dts) / len(dts)
    turnover = round(total_amount / avg_nav, 4) if avg_nav else None
    cost_ratio = round(total_cost / avg_nav, 6) if avg_nav else None
    return turnover, cost_ratio


def _prev_key(sorted_keys, d):
    i = bisect.bisect_right(sorted_keys, d) - 1
    return sorted_keys[i] if i >= 0 else None


def _rolling_annualized(nav, window_days):
    dates = sorted(nav)
    out_dates, out_vals = [], []
    for d in dates:
        s = _prev_key(dates, d - datetime.timedelta(days=window_days))
        if s is None or nav[s] <= 0 or nav[d] <= 0:
            out_dates.append(d.isoformat())
            out_vals.append(None)
            continue
        span = (d - s).days
        ann = (_f(nav[d]) / _f(nav[s])) ** (365.0 / span) - 1
        out_dates.append(d.isoformat())
        out_vals.append(round(ann, 4))
    return out_dates, out_vals


def _rolling_against(anchor_dates, closes, window_days):
    cs = sorted(closes)
    out = []
    for d in anchor_dates:
        s = _prev_key(cs, d - datetime.timedelta(days=window_days))
        cur = _prev_key(cs, d)
        if s is None or cur is None or s >= cur or closes[s] <= 0 or closes[cur] <= 0:
            out.append(None)
            continue
        span = (d - s).days
        ann = (_f(closes[cur]) / _f(closes[s])) ** (365.0 / span) - 1
        out.append(round(ann, 4))
    return out


def _bench_name(code: str, main_name: str, main_code: str) -> str:
    if code == main_code:
        return main_name
    for spec in CRISIS_BENCHMARKS:
        if spec["code"] == code:
            return spec["name"]
    # 组合主基准可能是宽基对比集之外的指数（如上证50 000016.SH），
    # 这里与 _crisis_benchmark_name 同源补全显示名，避免表头回退成代码。
    return BENCHMARK_EXTRA_NAMES.get(code, code)


def _signal(key: str, label: str, detail: str, status: str, word: str) -> dict:
    return {"key": key, "label": label, "detail": detail, "status": status, "word": word}


def _insufficient(reason: str) -> dict:
    return {
        "level": "insufficient",
        "reasons": [reason],
        "summary": "样本不足，仅展示分年度数据",
        "signals": [],
        "window_years": [],
        "caveat": _CAVEAT,
    }


def decide_verdict(years: List[dict], benchmark_code: str,
                   benchmark_name: Optional[str] = None) -> dict:
    """基于完整自然年输出描述性信号；关键维度未知时不作稳定或因果判定。"""
    bench_label = benchmark_name or benchmark_code

    def is_full_year(row: dict) -> bool:
        if "is_calendar_year_complete" in row or "has_enough_sample" in row:
            return bool(row.get("is_calendar_year_complete")) and bool(row.get("has_enough_sample"))
        # 兼容直接传入旧结构；compute_persistence 新结果始终显式提供两个字段。
        return not row.get("is_partial")

    full = sorted((y for y in years if is_full_year(y)), key=lambda y: y["year"])
    if len(full) < 2:
        return _insufficient("完整自然年且样本量足够的年度不足 2 年；YTD/非完整年仅展示，不参与判定")

    window = full[-VERDICT_WINDOW_YEARS:]
    win_years = [y["year"] for y in window]
    excess = [(y.get("excess") or {}).get(benchmark_code) for y in window]
    if any(v is None for v in excess):
        missing = [str(y["year"]) for y, v in zip(window, excess) if v is None]
        return _insufficient(
            f"主基准 {bench_label}({benchmark_code}) 在判定窗口 {win_years[0]}–{win_years[-1]} "
            f"缺数据（{'、'.join(missing)}），无法计算超额；请先重算或更换主基准")
    ex = [float(v) for v in excess]
    drop = ex[0] - ex[-1]
    slope = _slope(ex)
    min_drop = MIN_EXCESS_DECLINE_3Y if len(ex) >= 3 else MIN_EXCESS_DECLINE_2Y
    conv = slope is not None and slope < 0 and drop >= min_drop
    ex_status = "bad" if conv else ("mixed" if drop > 0 else "good")
    ex_word = "收敛" if conv else ("轻微收敛" if drop > 0 else "未收敛")
    ex_detail = " → ".join(f"{y['year']} {_pct_s(v)}" for y, v in zip(window, excess))

    last, prev = full[-1], full[-2]
    s_now, s_prev = last.get("sharpe"), prev.get("sharpe")
    c_now, c_prev = last.get("calmar"), prev.get("calmar")
    dd_now, dd_prev = last.get("max_drawdown"), prev.get("max_drawdown")

    risk_flags: List[bool] = []
    if s_now is not None and s_prev is not None:
        risk_flags.append(s_prev - s_now >= MIN_SHARPE_DROP)
    if c_now is not None and c_prev is not None and c_prev > 0:
        risk_flags.append((c_prev - c_now) / c_prev >= MIN_CALMAR_REL_DROP)
    if dd_now is not None and dd_prev is not None:
        risk_flags.append(dd_now - dd_prev >= MIN_DD_RISE)
    risk_known = len(risk_flags) >= 2
    risk = risk_known and all(risk_flags)
    risk_any = any(risk_flags) if risk_flags else False
    if not risk_known:
        risk_status, risk_word = "na", "不可评估"
    else:
        risk_status = "bad" if risk else ("mixed" if risk_any else "good")
        risk_word = "恶化" if risk else ("轻度恶化" if risk_any else "平稳")
    risk_detail = (f"夏普 {_num(s_prev)}→{_num(s_now)} · 卡玛 {_num(c_prev)}→{_num(c_now)}"
                   f" · 回撤 {_pct1(dd_prev)}→{_pct1(dd_now)}")

    wr_now, wr_prev = last.get("win_rate"), prev.get("win_rate")
    pf_now, pf_prev = last.get("profit_factor"), prev.get("profit_factor")
    tn_now, tn_prev = last.get("turnover"), prev.get("turnover")
    cs_now, cs_prev = last.get("cost_ratio"), prev.get("cost_ratio")

    wr_pair = wr_now is not None and wr_prev is not None
    pf_pair = pf_now is not None and pf_prev is not None
    tn_pair = tn_now is not None and tn_prev is not None
    cs_pair = cs_now is not None and cs_prev is not None
    quality_known = wr_pair or pf_pair
    activity_known = tn_pair or cs_pair
    struct_known = quality_known and activity_known
    wr_bad = wr_pair and wr_prev - wr_now >= MIN_WIN_RATE_DROP
    pf_bad = pf_pair and pf_prev > 0 and (pf_prev - pf_now) / pf_prev >= MIN_PF_REL_DROP
    quality_bad = wr_bad or pf_bad
    turnover_up = tn_pair and tn_prev > 0 and tn_now >= tn_prev * (1 + MIN_TURNOVER_RISE)
    cost_up = cs_pair and cs_prev > 0 and cs_now >= cs_prev * (1 + MIN_COST_REL_RISE)
    activity_up = turnover_up or cost_up
    struct = struct_known and quality_bad and activity_up
    struct_any = quality_bad or activity_up
    if not struct_known:
        struct_status, struct_word = "na", "不可评估"
    else:
        struct_status = "bad" if struct else ("mixed" if struct_any else "good")
        struct_word = "退化" if struct else ("结构性波动" if struct_any else "平稳")
    struct_detail = (f"胜率 {_pct1(wr_prev)}→{_pct1(wr_now)} · 盈亏比 {_num(pf_prev)}→{_num(pf_now)}"
                     f" · 换手 {_num(tn_prev)}→{_num(tn_now)}× · 成本/日均总资产 {_pct1(cs_prev)}→{_pct1(cs_now)}")

    signals = [
        _signal("excess", f"超额 vs {bench_label}", ex_detail, ex_status, ex_word),
        _signal("risk", "风险指标", risk_detail, risk_status, risk_word),
        _signal("struct", "交易结构", struct_detail, struct_status, struct_word),
    ]
    reasons = [
        f"超额(vs {benchmark_code}) 近 {len(ex)} 个完整自然年{ex_word}"
        f"（累计变化 {(ex[-1] - ex[0]) * 100:+.2f}pp，收敛门槛 {min_drop * 100:.0f}pp）",
        f"风险指标（夏普/卡玛/回撤）近两年{risk_word}",
        f"交易结构（胜率/盈亏比/换手/成本）近两年{struct_word}",
    ]

    util_now, util_prev = last.get("avg_position_utilization"), prev.get("avg_position_utilization")
    utilization_known = util_now is not None and util_prev is not None
    capacity_dilution = (utilization_known
                         and util_prev - util_now >= MIN_UTILIZATION_DROP)
    if utilization_known:
        capacity_note = (f"平均仓位利用率 {_pct1(util_prev)}→{_pct1(util_now)}"
                         + ("，下降达到 5pp，存在固定容量机械稀释迹象" if capacity_dilution
                            else "，未触发 5pp 的机械稀释提示"))
    else:
        capacity_note = "平均仓位利用率缺失，无法用仓位变化辅助识别固定容量机械稀释"

    if not risk_known or not struct_known:
        level = "insufficient"
        summary = "风险或交易结构关键数据不足，维度不可评估；不作稳定、风格钟摆或 Alpha 衰减判定"
        reasons.append("风险至少需两项可比指标；交易结构需质量指标与活跃度/成本各至少一项可比指标")
    else:
        total_down = (last.get("nav_return") is not None and prev.get("nav_return") is not None
                      and last["nav_return"] < prev["nav_return"])
        bench_now = (last.get("bench_returns") or {}).get(benchmark_code)
        bench_prev = (prev.get("bench_returns") or {}).get(benchmark_code)
        benchmark_down = (bench_now is not None and bench_prev is not None
                          and bench_now < bench_prev)
        reasons.append(
            f"主基准年度收益 {_pct_s(bench_prev)}→{_pct_s(bench_now)}，"
            + ("同步回落证据成立" if benchmark_down else "未形成同步回落证据")
        )
        if capacity_dilution and (conv or total_down or risk or struct):
            level = "mixed"
            summary = ("原始净值口径出现持续性变化信号，但平均仓位利用率明显下降，"
                       "存在固定金额封顶/现金占比上升的机械稀释；固定容量口径未计算，"
                       "暂不作 Alpha 衰减或风格钟摆的因果判定")
        elif conv and risk and struct:
            level = "alpha_decay"
            summary = ("原始净值口径出现疑似阿尔法衰减的三重共振信号；"
                       "固定容量口径未计算，不能据此认定真实 Alpha 已衰减")
        elif (total_down and not conv and risk_status == "good"
              and struct_status == "good" and benchmark_down):
            level = "style_pendulum"
            summary = ("原始净值与基准同步回落，且超额未收敛、风险与交易结构均平稳，"
                       "符合风格钟摆观察特征；仍需固定容量口径复核，不作确定因果断言")
        elif total_down and not conv and not risk and not struct and not benchmark_down:
            level = "mixed"
            summary = "原始净值收益回落，但未形成三重共振，也缺少基准/风格指数同步回落证据，不作因果归因"
        elif risk or struct or conv or risk_any or struct_any or ex_status == "mixed" or total_down:
            level = "mixed"
            summary = "原始净值口径信号混合：部分维度变化但未形成三重共振，不作 Alpha 衰减或风格钟摆归因"
        else:
            level = "stable"
            summary = "原始净值口径未见超额收敛、风险恶化和结构退化的三重共振；不等同于固定容量口径已证明稳定"

    return {
        "level": level,
        "scope": "raw_nav",
        "reasons": reasons,
        "summary": summary,
        "signals": signals,
        "window_years": win_years,
        "capacity_dilution": capacity_dilution,
        "capacity_note": capacity_note,
        "caveat": _CAVEAT,
    }


def compute_persistence(
    nav_series: Dict[datetime.date, Decimal],
    trades: List[dict],
    benchmark_closes: Dict[str, Dict[datetime.date, Decimal]],
    benchmark_code: str,
    benchmark_name: str,
    utilization_series: Optional[Dict[datetime.date, Decimal]] = None,
) -> dict:
    """持续性检验。

    utilization_series（可选）：每日仓位利用率（market_value/total_value，仅
    total_value>0 的交易日），口径与 Evaluator._compute_utilization 一致；
    分年平均仓位利用率用于观察敞口上限随净值膨胀的收紧趋势（容量衰减视角）。
    未传（老调用）→ 各年该字段 None。
    """
    dates = sorted(nav_series)
    if not dates:
        return {"status": "failed", "error": "组合日净值为空，无法计算持续性检验"}
    by_year: Dict[int, List[datetime.date]] = {}
    for d in dates:
        by_year.setdefault(d.year, []).append(d)
    all_codes = [benchmark_code] + sorted(c for c in benchmark_closes if c != benchmark_code)
    lots = _fifo_lots(trades)
    years = []
    previous_last = None
    for y in sorted(by_year):
        dts = by_year[y]
        has_enough_sample = len(dts) >= FULL_YEAR_MIN_DAYS
        # 自然年完整性与样本量独立：225 日的 12 月 YTD 仍是 YTD，不能当作满年。
        calendar_complete = (
            dts[0].month == 1 and dts[0].day <= 7
            and dts[-1].month == 12 and dts[-1].day >= 25
        )
        full = has_enough_sample and calendar_complete
        period_dates = ([previous_last] if previous_last is not None else []) + dts
        vals = [nav_series[d] for d in period_dates]
        nav_return = _ratio(vals[-1], vals[0])
        mdd = _max_drawdown(vals)
        sharpe = _sharpe(vals)
        calmar = round(nav_return / mdd, 4) if mdd > 0 and nav_return is not None else None
        yr_lots = [pnl for pnl, ly in lots if ly == y]
        win_rate = profit_factor = None
        if yr_lots:
            winners = sum(1 for pnl in yr_lots if pnl > 0)
            win_rate = round(winners / len(yr_lots), 4)
            gross_profit = sum(p for p in yr_lots if p > 0)
            gross_loss = abs(sum(p for p in yr_lots if p < 0))
            if gross_loss > 0:
                profit_factor = round(gross_profit / gross_loss, 4)
        turnover, cost_ratio = _year_turnover_cost(trades, y, nav_series)
        # 分年平均仓位利用率：仅统计有值日（缺值/停牌日不按 0 摊入）
        utils = ([utilization_series[d] for d in dts
                  if d in utilization_series and nav_series[d] > 0]
                 if utilization_series else [])
        avg_util = round(_f(sum(utils) / len(utils)), 4) if utils else None
        excess, bench_returns = {}, {}
        for code in all_codes:
            closes = benchmark_closes.get(code)
            if closes and previous_last is not None and (
                    previous_last not in closes or dts[-1] not in closes):
                nav_aligned, r = None, None
            else:
                nav_aligned, r = (_aligned_year_return(nav_series, closes, period_dates)
                                  if closes else (None, None))
            if r is not None:
                bench_returns[code] = r
                if nav_aligned is not None:
                    excess[code] = round(nav_aligned - r, 4)
        years.append({
            "year": y, "is_partial": not full,
            "is_calendar_year_complete": calendar_complete,
            "has_enough_sample": has_enough_sample,
            "trading_days": len(dts),
            "first_date": dts[0].isoformat(), "last_date": dts[-1].isoformat(),
            "anchor_date": previous_last.isoformat() if previous_last is not None else None,
            "nav_return": nav_return, "max_drawdown": mdd,
            "sharpe": sharpe, "calmar": calmar,
            "win_rate": win_rate, "profit_factor": profit_factor,
            "turnover": turnover, "cost_ratio": cost_ratio,
            "avg_position_utilization": avg_util,
            "excess": excess, "bench_returns": bench_returns,
        })
        previous_last = dts[-1]
    d6, v6 = _rolling_annualized(nav_series, ROLLING_6M_DAYS)
    _d12, v12 = _rolling_annualized(nav_series, ROLLING_12M_DAYS)
    bench_closes_main = benchmark_closes.get(benchmark_code)
    b12 = _rolling_against(dates, bench_closes_main, ROLLING_12M_DAYS) if bench_closes_main else [None] * len(d6)
    rolling = {"dates": d6, "strat_6m": v6, "strat_12m": v12, "bench_12m": b12}
    verdict = decide_verdict(years, benchmark_code, benchmark_name)
    benchmarks = [{
        "code": c, "name": _bench_name(c, benchmark_name, benchmark_code),
        "is_main": c == benchmark_code, "available": c in benchmark_closes,
    } for c in all_codes]
    return {
        "status": "completed", "error": None,
        "years": years, "rolling": rolling,
        "benchmarks": benchmarks, "verdict": verdict,
    }
