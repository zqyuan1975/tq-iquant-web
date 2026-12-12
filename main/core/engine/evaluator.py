import math
from collections import deque
from decimal import Decimal, InvalidOperation, localcontext
from typing import List, Optional, Tuple


def _q(value) -> Optional[Decimal]:
    """量化到 4 位小数；None / NaN / Inf 一律返回 None，不抛异常。

    极短回测窗口（几个交易日翻倍）的 CAGR 可超过 1e27，零波动区间的下行偏差
    可能是 NaN——默认精度下 ``quantize`` 会抛 InvalidOperation，把整条评估和
    详情页一起打断。这里加宽精度并过滤非有限值。
    """
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    digits = len(dec.as_tuple().digits)
    with localcontext() as ctx:
        ctx.prec = max(50, digits + 6)
        try:
            return dec.quantize(Decimal("0.0001"))
        except InvalidOperation:
            # 位数仍超出上下文容量（如 4 个交易日涨 1100 倍的年化）→ 该指标没有
            # 经济含义，返回 None 而不是让整条评估失败。
            return None

# 无风险年化利率，Sharpe/Sortino 计算用。提为常量消除魔法数字（审计 #33）。
RISK_FREE_RATE = 0.02

# 基准相对指标所需最少对齐日收益样本数（< 20 不出数）
MIN_REL_SAMPLE_DAYS = 20

# FR-1 八项基准相对指标键序（evaluator/robustness 共用，Minor-5 合并）
REL_METRIC_KEYS = (
    "beta", "jensen_alpha", "excess_annual_return", "tracking_error",
    "information_ratio", "up_capture_ratio", "down_capture_ratio",
    "excess_max_drawdown",
)

# 评估落库用完整相对指标键序（REL_METRIC_KEYS + 派生：超额卡玛）
EVAL_REL_KEYS = REL_METRIC_KEYS + ("excess_calmar_ratio",)


def infer_periods_per_year(dates) -> float:
    """按快照日期间隔中位数推断年化因子（2026-11-16 P1）。

    依据：``_strategy_periods`` 只取策略自身周期，纯 1w/1mon 组合的「日快照」
    实际是周/月粒度。若仍按日频 √252 年化，Sharpe/Sortino/年化超额/跟踪误差
    会被放大 √5~√21（周 √52/√252≈0.45，月 √12/√252≈0.22）。以相邻快照日期
    间隔中位数判定：≥20 天 → 12（月）；≥5 天 → 52（周）；否则 252（日）。
    分钟级快照先经 ``_daily_rows`` 聚合到日，恒 252。CAGR/最大回撤/Calmar 用
    日历天数计算，不受该因子影响（本函数只影响波动率类年化）。
    """
    ds = sorted(d for d in (dates or []) if d is not None)
    if len(ds) < 3:
        return 252.0
    gaps = sorted((ds[i + 1] - ds[i]).days for i in range(len(ds) - 1))
    median_gap = gaps[len(gaps) // 2]
    if median_gap >= 20:
        return 12.0
    if median_gap >= 5:
        return 52.0
    return 252.0


def compute_relative_metrics_core(
    rs: List[float], rb: List[float],
    s_first: float, s_last: float, b_first: float, b_last: float,
    days: int,
    periods_per_year: float = 252.0,
) -> dict:
    """FR-1 八项基准相对指标唯一实现（Minor-5：evaluator/robustness 共用核心）。

    输入：对齐日收益序列 rs/rb（等长）、策略与基准首末净值、跨度天数。
    输出：raw float dict（None 安全）；样本 < MIN_REL_SAMPLE_DAYS → 全 None。
    periods_per_year：年化因子，默认 252（日频）。纯周/月粒度快照由调用方传
    52/12（见 Evaluator._infer_periods_per_year 的依据说明）。

    口径（固化，勿随手感改）：
    - beta：日频总体协方差 / 基准总体方差（分子分母同 ddof=0，比值精确）
    - Jensen α：对齐窗口 CAGR 口径，α = CAGR_s − rf − β(CAGR_b − rf)
    - 年化超额/跟踪误差/IR：active 日收益算术口径，IR = 年化超额 / TE
    - 上/下行捕获率：基准上涨/下跌日中双方日均收益之比；无对应日样本 → None
    - 超额回撤：几何相对净值 cumprod((1+rs)/(1+rb)) 的最大回撤（≥0）
    """
    none_result = {k: None for k in REL_METRIC_KEYS}
    n = len(rs)
    if n < MIN_REL_SAMPLE_DAYS:
        return none_result

    mean_s = sum(rs) / n
    mean_b = sum(rb) / n
    var_b = sum((r - mean_b) ** 2 for r in rb) / n
    cov = sum((s - mean_s) * (b - mean_b) for s, b in zip(rs, rb)) / n
    beta = cov / var_b if var_b > 0 else None

    years = max(days / 365.25, 1 / 365.25)
    cagr_s = (s_last / s_first) ** (1 / years) - 1
    cagr_b = (b_last / b_first) ** (1 / years) - 1
    jensen = (
        cagr_s - RISK_FREE_RATE - beta * (cagr_b - RISK_FREE_RATE)
        if beta is not None else None
    )

    active = [s - b for s, b in zip(rs, rb)]
    mean_a = sum(active) / n
    excess_annual = mean_a * periods_per_year
    te = math.sqrt(sum((a - mean_a) ** 2 for a in active) / n * periods_per_year)
    ir = excess_annual / te if te > 0 else None

    up_s = [s for s, b in zip(rs, rb) if b > 0]
    up_b = [b for b in rb if b > 0]
    down_s = [s for s, b in zip(rs, rb) if b < 0]
    down_b = [b for b in rb if b < 0]
    up_mean_b = sum(up_b) / len(up_b) if up_b else 0
    down_mean_b = sum(down_b) / len(down_b) if down_b else 0
    up_capture = (
        (sum(up_s) / len(up_s)) / up_mean_b
        if up_b and up_mean_b != 0 else None
    )
    down_capture = (
        (sum(down_s) / len(down_s)) / down_mean_b
        if down_b and down_mean_b != 0 else None
    )

    # 只有最大超额回撤切换到几何相对净值；active 仍用于年化超额/TE/IR。
    # 基准单日 <= -100% 时相对净值无定义，整项返回 None，不能跳过该日续接。
    relative = []
    for s, b in zip(rs, rb):
        if b <= -1:
            relative = []
            break
        relative.append((1 + s) / (1 + b) - 1)
    equity = 1.0
    peak = 1.0
    excess_dd = 0.0 if len(relative) == n else None
    for r in relative:
        equity *= 1 + r
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak
        if dd > excess_dd:
            excess_dd = dd

    return {
        "beta": beta,
        "jensen_alpha": jensen,
        "excess_annual_return": excess_annual,
        "tracking_error": te,
        "information_ratio": ir,
        "up_capture_ratio": up_capture,
        "down_capture_ratio": down_capture,
        "excess_max_drawdown": excess_dd,
    }


class Evaluator:
    def evaluate(
        self,
        snapshots: List[dict],
        benchmark_data: Optional[List[dict]] = None,
        trades: Optional[List] = None,
        initial_capital=None,
    ) -> dict:
        if len(snapshots) < 2:
            return {}

        # 日频聚合行（每日最后一根 bar）。生产调用传入初始权益后，在它前面
        # 增加回测开始锚点：首日交易盈亏进入收益、波动率、回撤与路径指标。
        daily_rows = self._daily_rows(snapshots)
        daily_values = [r["total_value"] for r in daily_rows]
        if initial_capital is not None:
            start_val = Decimal(str(initial_capital))
            metric_rows = [{
                "date": daily_rows[0]["date"], "total_value": start_val,
                "market_value": Decimal("0"), "positions": None,
            }] + daily_rows
        else:
            # 独立调用未提供初始权益时保持原“首个日末净值”口径。
            start_val = daily_values[0]
            metric_rows = daily_rows
        daily_returns = self._returns_from_rows(metric_rows)
        path_values = [r["total_value"] for r in metric_rows]
        daily_n = len(path_values)

        # total_return 从回测初始权益到期末；annual_return 及 sharpe/sortino/calmar
        # 同步使用该全期口径。分钟级回测仍先聚合到每日最后一个 bar。
        end_val = daily_values[-1]
        # 分母保护（2026-11-16）：首日净值为 0（极端参数/外部改动）时不得抛
        # Decimal DivisionByZero 中断整条评估，与逐日收益处 prev<=0 跳过同口径。
        total_return = (
            (end_val - start_val) / start_val if start_val > 0 else Decimal("0")
        )

        days = (snapshots[-1]["snap_date"] - snapshots[0]["snap_date"]).days
        years = max(days / 365.25, 1 / 365.25)
        annual_return = (1 + float(total_return)) ** (1 / years) - 1 if total_return > -1 else -1

        peak = path_values[0]
        max_dd = Decimal("0")
        for v in path_values:
            if v > peak:
                peak = v
            # 分母保护：峰值 <=0 时回撤无定义，跳过该点（同 total_return 口径）。
            dd = (peak - v) / peak if peak > 0 else Decimal("0")
            if dd > max_dd:
                max_dd = dd

        # 单日回测（区间内只有 1 个交易日，快照≥2 但按日聚合只有 1 行）时
        # daily_returns 为空，直接 sum/len 会除零；此时波动率按 0 处理，
        # sharpe 上层已对 volatility==0 退化，var/cvar 因样本<20 保持 None。
        # 年化因子按快照实际频率推断（2026-11-16 P1）：纯 1w/1mon 组合的「日快照」
        # 实际是周/月粒度，仍按 √252 年化会把 Sharpe/Sortino/年化超额/跟踪误差
        # 放大 √5~√21。CAGR/最大回撤/Calmar 走日历天数，不受该因子影响。
        periods_per_year = infer_periods_per_year([r["date"] for r in daily_rows])
        if daily_returns:
            mean_dr = sum(daily_returns) / len(daily_returns)
            variance = sum((r - mean_dr) ** 2 for r in daily_returns) / len(daily_returns)
            volatility = math.sqrt(variance * periods_per_year)
        else:
            volatility = 0.0

        rf = RISK_FREE_RATE
        # W5-L1 统一口径（2026-11-16）：无有效波动样本时 sharpe/sortino 与 calmar
        # 一样返回 None（「无样本/无波动」≠「极差」，避免筛选把两者混为一谈）。
        sharpe = (annual_return - rf) / volatility if volatility > 0 else None

        neg_returns = [r for r in daily_returns if r < 0]
        downside_var = sum(r ** 2 for r in neg_returns) / len(neg_returns) if neg_returns else 0
        downside_dev = math.sqrt(downside_var * periods_per_year)
        sortino = (annual_return - rf) / downside_dev if downside_dev > 0 else None

        # W5-L1：max_dd==0（区间无回撤）→ calmar_ratio=None（无意义，不填 0，
        # 避免被误读为"极差"）；acceptance 对 None 视为未知，不误拒。
        calmar = annual_return / float(max_dd) if max_dd > 0 else None

        daily_sorted = sorted(daily_returns)
        idx = max(0, int(len(daily_sorted) * 0.05) - 1)
        var_95 = daily_sorted[idx] if len(daily_sorted) >= 20 else None

        if var_95 is not None:
            cvar = sum(r for r in daily_returns if r <= var_95) / max(
                len([r for r in daily_returns if r <= var_95]), 1
            )
        else:
            cvar = None

        peak_u = path_values[0]
        dd_sq_sum = Decimal("0")
        for v in path_values:
            if v > peak_u:
                peak_u = v
            # 分母保护（同 total_return/max_drawdown）：峰值 <=0 时回撤无定义，
            # 该点按 0 计入（替代旧实现的 DivisionUndefined 中断整条评估）。
            drawdown = (peak_u - v) / peak_u if peak_u > 0 else Decimal("0")
            dd_sq_sum += drawdown ** 2
        ulcer = math.sqrt(float(dd_sq_sum) / daily_n) if daily_n > 0 else 0

        if daily_n > 2:
            xs = list(range(daily_n))
            ys = [float(v) for v in path_values]
            mean_x = sum(xs) / daily_n
            mean_y = sum(ys) / daily_n
            num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
            den = math.sqrt(sum((x - mean_x) ** 2 for x in xs) * sum((y - mean_y) ** 2 for y in ys))
            r2 = (num / den) ** 2 if den > 0 else 0
        else:
            r2 = 0

        # ---- 交易指标 ----
        trade_metrics = self._compute_trade_metrics(trades or [])

        # ---- 基准收益 ----
        benchmark_return = self._compute_benchmark_return(benchmark_data)

        # ---- 回撤恢复天数（#6: 按日聚合序列算，不被日内多 bar 污染）----
        path_snaps = [
            {"snap_date": r["date"], "total_value": r["total_value"]}
            for r in metric_rows
        ]
        recovery = self._compute_recovery_days(path_snaps, path_values)

        # ---- 基准相对指标（基于快照内 benchmark_value 按日对齐）----
        relative = self._compute_relative_metrics(snapshots)

        # ---- 交易磨损 / 仓位利用（FR-2）----
        cost_metrics = self._compute_cost_metrics(trades or [], daily_rows, years)
        utilization = self._compute_utilization(daily_rows)
        position_structure = self._compute_position_structure(daily_rows)

        # ---- 路径 / 分布（FR-3）----
        path_metrics = self._compute_path_metrics(metric_rows, daily_returns)

        # 极短窗口（3 个交易日翻倍）CAGR 可超 1e27，零波动时下行偏差又可能是 NaN：
        # 默认 quantize 会抛 InvalidOperation 把整条评估打断。统一走 _q（NaN/Inf
        # 返回 None，宽度放大到 50 位）。
        result = {
            "total_return": total_return,
            "annual_return": _q(annual_return),
            "max_drawdown": max_dd,
            "volatility": _q(volatility),
            "sharpe_ratio": _q(sharpe),
            "sortino_ratio": _q(sortino),
            # 年化下行波动率：与索提诺分母同口径（负收益日均方根 × √年化因子）
            "downside_volatility": _q(downside_dev),
            "calmar_ratio": _q(calmar),
            "win_rate": trade_metrics["win_rate"],
            "profit_factor": trade_metrics["profit_factor"],
            "total_trades": trade_metrics["total_trades"],
            "closed_trades": trade_metrics["closed_trades"],
            "benchmark_return": benchmark_return,
            "avg_holding_days": trade_metrics["avg_holding_days"],
            "var_95": _q(var_95),
            "cvar_95": _q(cvar),
            "avg_recovery_days": recovery["avg_recovery_days"],
            "max_recovery_days": recovery["max_recovery_days"],
            "ulcer_index": _q(ulcer),
            "return_stability": _q(r2),
            **relative,
            **cost_metrics,
            **utilization,
            **position_structure,
            **path_metrics,
        }
        return result

    # ========================================================================
    # 日频聚合（bar 频回测按日期统计）
    # ========================================================================
    @staticmethod
    def _daily_rows(snapshots: List[dict]) -> List[dict]:
        """按日期聚合，每日保留最后一根 bar（日收盘口径）。

        返回升序 [{date, total_value, market_value, positions}, ...]。
        - 30m 等日内周期一天多根 bar，per-bar 收益不能直接当日记收益（vol 低估
          ~√每日bar数、Sharpe 虚高，2026-09 回测"30"实测根因），故统一按日聚合。
        - positions 为该日持仓明细负载（Task 3 产出；老快照无此键 → None）。
        """
        daily: dict = {}
        for s in snapshots:
            d = s["snap_date"]
            daily[d] = {
                "date": d,
                "total_value": Decimal(str(s["total_value"])),
                "market_value": Decimal(str(s.get("market_value") or 0)),
                "positions": s.get("positions"),
            }
        return [daily[d] for d in sorted(daily)]

    @staticmethod
    def _returns_from_rows(rows: List[dict]) -> List[float]:
        returns: List[float] = []
        for i in range(1, len(rows)):
            prev = rows[i - 1]["total_value"]
            cur = rows[i]["total_value"]
            # 总资产为 0/负只可能来自退化数据（异常快照）；直接除会抛
            # ZeroDivisionError（Decimal）或给出无意义收益率，跳过该日。
            if prev <= 0:
                continue
            returns.append(float((cur - prev) / prev))
        return returns

    @staticmethod
    def _daily_returns(snapshots: List[dict], values: List[Decimal] = None) -> List[float]:
        """兼容保留：日收益序列（内部已统一走 _daily_rows）。values 入参忽略。"""
        return Evaluator._returns_from_rows(Evaluator._daily_rows(snapshots))

    # ========================================================================
    # 交易指标：FIFO 匹配计算 P&L
    # ========================================================================
    @staticmethod
    def _cost_per_share(tr) -> Decimal:
        """成交费用按股分摊（Decimal 口径）。

        2026-11-30 修复：旧实现写 ``(tr.commission or 0) + ...``，而 ``Decimal("0")``
        为假值 → 被替换成 int 0，费用于是变成 float，``tr.price - buy_price - 0.0``
        抛 TypeError（Decimal - float）。零费用成交（缠论回测的成交契约）必触发，
        表现为「一旦真有成交，指标层直接 500」。真实成交佣金非零时行为不变。
        """
        qty = Decimal(str(tr.quantity or 1))
        cost = (Decimal(str(getattr(tr, "commission", 0) or 0))
                + Decimal(str(getattr(tr, "stamp_duty", 0) or 0))
                + Decimal(str(getattr(tr, "transfer_fee", 0) or 0)))
        return cost / qty if qty else cost

    @staticmethod
    def _compute_trade_metrics(trades: List) -> dict:
        """从 TradeEvent 列表计算 win_rate / profit_factor / total_trades / avg_holding_days。

        FIFO 队列按 (strategy_id, stock_code) 分组，每笔 SELL 按先进先出消耗 BUY
        仓位，逐笔计算 P&L。部分平仓时按比例拆分。

        P&L 口径（审计修复）：扣除交易成本。买入费用（佣金+印花税）按股分摊
        随 FIFO 批次消耗，卖出费用按本次卖出量按股分摊：
        净 P&L = (卖价 − 买价 − 买入费用/股 − 卖出费用/股) × 成交股数。
        未扣费旧口径会系统性高估胜率与盈亏比（边际盈利单被记为盈利）。
        """
        # SPLIT 是送转零成本批次，不是一笔真实成交，不计入交易次数（否则笔数虚增）。
        total_trades = sum(1 for t in trades
                           if getattr(t.trade_type, "value", t.trade_type) != "SPLIT")
        if not trades:
            return {
                "total_trades": 0,
                "closed_trades": 0,
                "win_rate": None,
                "profit_factor": None,
                "avg_holding_days": None,
            }

        # FIFO 队列：{key: deque([(buy_price, qty, buy_time, buy_cost_per_share)])}
        fifo: dict = {}
        lot_pnls: List[Tuple[Decimal, int]] = []  # [(pnl, holding_days)]

        for tr in trades:
            key = (tr.strategy_id, tr.stock_code)
            if key not in fifo:
                fifo[key] = deque()

            if tr.trade_type.value == "BUY":
                buy_cost_ps = Evaluator._cost_per_share(tr)
                fifo[key].append((tr.price, tr.quantity, tr.trade_time, buy_cost_ps))
            elif tr.trade_type.value == "SPLIT":
                # 送转零成本批次：0 成本入队，卖出时按调整后股数全额计入 P&L，
                # 与已实现净利的 FIFO 口径一致（旧实现整批丢失 → 胜率/盈亏比失真）。
                fifo[key].append((Decimal("0"), tr.quantity, tr.trade_time,
                                  Decimal("0")))
            elif tr.trade_type.value == "SELL":
                sell_cost_ps = Evaluator._cost_per_share(tr)
                remaining = tr.quantity
                while remaining > 0 and fifo[key]:
                    buy_price, buy_qty, buy_time, buy_cost_ps = fifo[key][0]
                    taken = min(remaining, buy_qty)
                    # 净 P&L = 价差 − 双边费用（均按股分摊 × taken）
                    pnl = (tr.price - buy_price - buy_cost_ps - sell_cost_ps) * taken
                    holding_days = (tr.trade_time - buy_time).days
                    lot_pnls.append((pnl, holding_days))
                    remaining -= taken
                    if taken >= buy_qty:
                        fifo[key].popleft()
                    else:
                        fifo[key][0] = (buy_price, buy_qty - taken, buy_time, buy_cost_ps)
                # 剩余 unmatched（卖超了）忽略

        # win_rate
        if lot_pnls:
            winners = sum(1 for pnl, _ in lot_pnls if pnl > 0)
            win_rate = Decimal(winners) / Decimal(len(lot_pnls))
            win_rate = win_rate.quantize(Decimal("0.0001"))
        else:
            win_rate = None

        # profit_factor
        if lot_pnls:
            gross_profit = sum(pnl for pnl, _ in lot_pnls if pnl > 0)
            gross_loss = abs(sum(pnl for pnl, _ in lot_pnls if pnl < 0))
            if gross_loss > 0:
                profit_factor = (gross_profit / gross_loss).quantize(Decimal("0.0001"))
            else:
                profit_factor = None  # 从无亏损
        else:
            profit_factor = None

        # avg_holding_days
        if lot_pnls:
            holding_days = [d for _, d in lot_pnls]
            avg_hold = Decimal(sum(holding_days)) / Decimal(len(holding_days))
            avg_hold = avg_hold.quantize(Decimal("0.0001"))
        else:
            avg_hold = None

        return {
            "total_trades": total_trades,
            "closed_trades": len(lot_pnls),
            "win_rate": win_rate,
            "profit_factor": profit_factor,
            "avg_holding_days": avg_hold,
        }

    # ========================================================================
    # 基准收益
    # ========================================================================
    @staticmethod
    def _compute_benchmark_return(benchmark_data: Optional[List[dict]]) -> Optional[Decimal]:
        # 无基准/样本不足与基准真实收益 0 必须区分；前端对 None 显示“—”。
        if not benchmark_data or len(benchmark_data) < 2:
            return None
        start_val = Decimal(str(benchmark_data[0]["value"]))
        end_val = Decimal(str(benchmark_data[-1]["value"]))
        if start_val <= 0:
            return None
        result = (end_val - start_val) / start_val
        return result.quantize(Decimal("0.0001"))

    # ========================================================================
    # 基准相对指标
    # beta / Jensen α / 年化超额 / 跟踪误差 / IR / 上下行捕获率 / 超额回撤
    # ========================================================================
    @staticmethod
    def _aligned_daily_pairs(snapshots: List[dict]) -> List[tuple]:
        """按日聚合（每日取最后一根 bar）策略与基准收盘净值，仅保留两者皆有的日期。

        返回 [(date, strategy_close: float, benchmark_close: float), ...]（升序）。
        基准值取自快照自身 benchmark_value（引擎按 bar 日期与策略净值同日填充），
        故离线从 DB 快照重算时口径一致；策略层快照无 benchmark_value 自然被排除。
        """
        daily: dict = {}
        for s in snapshots:
            d = s["snap_date"]
            bv = s.get("benchmark_value")
            daily[d] = (
                float(Decimal(str(s["total_value"]))),
                float(Decimal(str(bv))) if bv is not None else None,
            )
        return [
            (d, sv, bv)
            for d, (sv, bv) in sorted(daily.items())
            if bv is not None
        ]

    @staticmethod
    def _compute_relative_metrics(snapshots: List[dict]) -> dict:
        """从快照序列计算 8 个基准相对指标（Decimal 量化输出）。

        计算核心下沉到模块级 ``compute_relative_metrics_core``（与
        robustness._relative_metrics 共用，Minor-5 消除双实现漂移）；
        此处只负责快照→日收益对齐与 Decimal 量化。
        """
        pairs = Evaluator._aligned_daily_pairs(snapshots)
        rs: List[float] = []
        rb: List[float] = []
        for i in range(1, len(pairs)):
            _, s0, b0 = pairs[i - 1]
            _, s1, b1 = pairs[i]
            if s0 > 0 and b0 > 0:
                rs.append(s1 / s0 - 1)
                rb.append(b1 / b0 - 1)

        def q(x):
            return Decimal(str(x)).quantize(Decimal("0.0001")) if x is not None else None

        if len(rs) < MIN_REL_SAMPLE_DAYS:
            return {k: None for k in EVAL_REL_KEYS}
        days = (pairs[-1][0] - pairs[0][0]).days
        core = compute_relative_metrics_core(
            rs, rb, pairs[0][1], pairs[-1][1], pairs[0][2], pairs[-1][2], days,
            periods_per_year=infer_periods_per_year([p[0] for p in pairs]))
        # 超额卡玛 = 年化超额收益 / |超额最大回撤|；超额回撤为 0 → None（无意义）
        ex_annual = core.get("excess_annual_return")
        ex_dd = core.get("excess_max_drawdown")
        core["excess_calmar_ratio"] = (
            ex_annual / ex_dd
            if ex_annual is not None and ex_dd is not None and ex_dd > 0
            else None
        )
        return {k: q(v) for k, v in core.items()}

    # ========================================================================
    # 交易磨损 / 仓位利用 / 持仓结构（FR-2）
    #
    # 口径约定（固化，勿随手感改）：
    # - 年化换手率 = 双边成交额（BUY+SELL amount 全计）/ 日均总净值 / 自然年数
    #   （双边口径，约为单边换手率 2 倍；前端标签须标「双边」）
    # - 成本占比 =（佣金 + 印花税）/ 期间日均总净值
    #   （与换手率同分母；不用首日净值，避免长周期/高增长记录被放大）
    # - 仓位利用率 = mean(market_value / total_value)，按日收盘
    # - 空仓日 = 当日 market_value <= 0
    # - 单票权重 = 个股市值 / 组合总净值（含现金口径）；HHI = 日 Σw² 再按日均值
    # ========================================================================
    @staticmethod
    def _compute_cost_metrics(trades: List, daily_rows: List[dict], years: float) -> dict:
        total_amount = Decimal("0")
        total_cost = Decimal("0")
        for t in trades:
            total_amount += Decimal(str(getattr(t, "amount", 0) or 0))
            total_cost += Decimal(str(getattr(t, "commission", 0) or 0))
            total_cost += Decimal(str(getattr(t, "stamp_duty", 0) or 0))
            total_cost += Decimal(str(getattr(t, "transfer_fee", 0) or 0))

        n_rows = len(daily_rows)
        avg_total = (
            sum((r["total_value"] for r in daily_rows), Decimal("0")) / n_rows
            if n_rows else Decimal("0")
        )

        turnover = (
            float(total_amount / avg_total) / years if avg_total > 0 else None
        )
        cost_ratio = (
            total_cost / avg_total if avg_total > 0 else None
        )
        return {
            "annual_turnover": (
                Decimal(str(turnover)).quantize(Decimal("0.0001"))
                if turnover is not None else None
            ),
            "total_cost_ratio": (
                cost_ratio.quantize(Decimal("0.000001"))
                if cost_ratio is not None else None
            ),
        }

    @staticmethod
    def _compute_utilization(daily_rows: List[dict]) -> dict:
        ratios: List[Decimal] = []
        empty = 0
        for r in daily_rows:
            tv = r["total_value"]
            mv = r["market_value"]
            if tv > 0:
                ratios.append(mv / tv)
                if mv <= 0:
                    empty += 1
        if not ratios:
            return {
                "avg_position_utilization": None,
                "empty_days_ratio": None,
            }
        return {
            "avg_position_utilization": (
                sum(ratios, Decimal("0")) / len(ratios)
            ).quantize(Decimal("0.0001")),
            "empty_days_ratio": (
                Decimal(empty) / Decimal(len(ratios))
            ).quantize(Decimal("0.0001")),
        }

    @staticmethod
    def _compute_position_structure(daily_rows: List[dict]) -> dict:
        """从每日持仓明细算最大单票权重 / HHI；全程无持仓负载 → 均 None。"""
        payload_days = [r for r in daily_rows if r.get("positions") is not None]
        if not payload_days:
            return {"max_single_weight": None, "hhi": None}

        max_weight = 0.0
        hhis: List[float] = []
        for r in payload_days:
            tv = float(r["total_value"])
            if tv <= 0:
                continue
            weights = []
            for h in r["positions"]:
                mv = h.get("market_value")
                if mv is None:
                    continue
                w = float(Decimal(str(mv))) / tv
                if w > 0:
                    weights.append(w)
            if weights:
                max_weight = max(max_weight, max(weights))
            # 空仓日 HHI=0（持仓负载为 []），计入日均值
            hhis.append(sum(w * w for w in weights))
        hhi = sum(hhis) / len(hhis) if hhis else None
        return {
            "max_single_weight": Decimal(str(max_weight)).quantize(Decimal("0.0001")),
            "hhi": Decimal(str(hhi)).quantize(Decimal("0.0001")) if hhi is not None else None,
        }

    # ========================================================================
    # 路径 / 分布指标（FR-3）
    # 最长连亏日 / 最差日 / 最差周（ISO 周桶，周末值/周首值-1）/
    # 偏度峰度（总体矩，Fisher 超额峰度，正态=0；<20 日收益不出数）
    # ========================================================================
    @staticmethod
    def _compute_path_metrics(daily_rows: List[dict], daily_returns: List[float]) -> dict:
        streak = best_streak = 0
        win_streak = best_win_streak = 0
        for r in daily_returns:
            if r < 0:
                streak += 1
                if streak > best_streak:
                    best_streak = streak
                win_streak = 0
            elif r > 0:
                win_streak += 1
                if win_streak > best_win_streak:
                    best_win_streak = win_streak
                streak = 0
            else:
                # 0 收益（空仓）日：不计入连盈，且打断连盈/连亏连续段
                streak = 0
                win_streak = 0

        worst_daily = min(daily_returns) if daily_returns else None

        weekly_returns: List[float] = []
        week_key = None
        first_v = last_v = 0.0
        for r in daily_rows:
            key = r["date"].isocalendar()[:2]  # (ISO year, ISO week)
            v = float(r["total_value"])
            if key != week_key:
                if week_key is not None and first_v > 0:
                    weekly_returns.append(last_v / first_v - 1)
                first_v = v
                week_key = key
            last_v = v
        if week_key is not None and first_v > 0:
            weekly_returns.append(last_v / first_v - 1)
        worst_weekly = min(weekly_returns) if weekly_returns else None

        n = len(daily_returns)
        skewness = kurtosis = None
        if n >= MIN_REL_SAMPLE_DAYS:
            mean_r = sum(daily_returns) / n
            m2 = sum((r - mean_r) ** 2 for r in daily_returns) / n
            if m2 > 0:
                m3 = sum((r - mean_r) ** 3 for r in daily_returns) / n
                m4 = sum((r - mean_r) ** 4 for r in daily_returns) / n
                skewness = m3 / m2 ** 1.5
                kurtosis = m4 / m2 ** 2 - 3  # Fisher 超额峰度

        return {
            "max_consecutive_loss_days": best_streak,
            "max_consecutive_profit_days": best_win_streak,
            "worst_daily_return": (
                Decimal(str(worst_daily)).quantize(Decimal("0.0001"))
                if worst_daily is not None else None
            ),
            "worst_weekly_return": (
                Decimal(str(worst_weekly)).quantize(Decimal("0.0001"))
                if worst_weekly is not None else None
            ),
            "return_skewness": (
                Decimal(str(skewness)).quantize(Decimal("0.0001"))
                if skewness is not None else None
            ),
            "return_kurtosis": (
                Decimal(str(kurtosis)).quantize(Decimal("0.0001"))
                if kurtosis is not None else None
            ),
        }

    # ========================================================================
    # 回撤恢复天数
    # ========================================================================
    @staticmethod
    def _compute_recovery_days(snapshots: List[dict], values: List[Decimal]) -> dict:
        """从快照序列计算平均/最大回撤恢复天数。

        恢复定义：价值回升至超越上一个峰值（> peak，不含等值）。
        回撤区间：[peak_date, 超越峰值的第一个日期)。
        """
        recovery_periods: List[int] = []
        peak_val = values[0]
        peak_date = snapshots[0]["snap_date"]  # 峰值对应日期
        in_drawdown = False

        for i in range(1, len(values)):
            val = values[i]
            snap_date = snapshots[i]["snap_date"]
            if val > peak_val:
                if in_drawdown:
                    # 恢复：从 peak_date 到当前日期的天数
                    recovery_days = (snap_date - peak_date).days
                    recovery_periods.append(recovery_days)
                    in_drawdown = False
                peak_val = val
                peak_date = snap_date
            elif val < peak_val:
                in_drawdown = True
            # val == peak_val: 不变状态

        if recovery_periods:
            avg_days = Decimal(sum(recovery_periods)) / Decimal(len(recovery_periods))
            avg_days = avg_days.quantize(Decimal("0.0001"))
            max_days = max(recovery_periods)
        else:
            avg_days = Decimal("0")
            max_days = 0

        return {"avg_recovery_days": avg_days, "max_recovery_days": max_days}
