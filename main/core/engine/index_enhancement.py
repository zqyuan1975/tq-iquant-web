# -*- coding: utf-8 -*-
"""指数增强核心-卫星组合的纯计算内核（ETF 核心 + hybrid 卫星）。

口径与约束：
- **无前视**：T 日收盘计算目标权重与偏离，T+1 日开盘按 ETF 开盘价执行调仓；
  首日开盘按目标权重建核心仓。
- **卫星腿独立真实回测**：卫星净值来自既有 BacktestEngine（含 TQ 公式、PIT、
  hybrid 退出、真实撮合与风控）。再平衡时在组合层按转出/转入金额等比缩放卫星
  账户（卫星持仓比例不变、资金同比变化），不伪造卫星单笔成交。
- **核心腿真实成本**：ETF 100 份整手、佣金 + 滑点、无印花税；后复权价格含分红
  再投，与全收益指数口径一致。
- **年化**：自然日 / 365.25（与平台 Evaluator 一致）；TE/IR 用交易日 252 年化。
"""
from __future__ import annotations

import json
import math
import re
from datetime import date
from typing import Optional

from core.engine.index_enhancement_catalog import (
    extract_index_code, get_category, resolve_category_defaults,
)
from core.engine.risk_manager import EXIT_MODES, is_time_stop_mode

REBALANCE_MODES = ("threshold", "daily", "weekly", "buy_hold")
LOT_SIZE = 100

#: 卫星腿允许从「指数绝对收益」回测接入的 run 级参数白名单。
#: 刻意排除 start_date/end_date/portfolio_strategy_id/name（编排层控制）、
#: exit_mode/time_stop_bars（由 satellite_exit_mode / satellite_time_stop_bars 唯一控制）、
#: pool_pit_enabled（指增 PIT 前提，恒 True，禁止关闭造成幸存偏差）以及
#: loan_model_plan / cash_outlet_plan / gate_release_plan / pairing_plan_id
#: （资金池拼盘实验链路，与核心-卫星指增口径不兼容）。
SATELLITE_OVERRIDE_FIELDS: tuple[str, ...] = (
    # 口径与采纳门槛
    "dividend_mode", "evaluation_profile", "is_oos_gate_enabled", "oos_gate_min_ratio",
    # 成本、风控与门控
    "fee_reserve_enabled", "daily_close_peak_enabled", "daily_loss_basis",
    "market_gate_enabled", "industry_settings", "max_order_amount",
    # 滑点、成交量与流动性口径
    "adaptive_slippage_enabled", "slippage_impact_coef",
    "volume_limit_enabled", "volume_limit_ratio",
    "liquidity_caliber", "slippage_caliber",
    # 执行档位与撮合
    "limit_fill_enabled", "execution_profile", "partial_fill_enabled", "first_bar_no_fill",
    # 容量模型（v1 linear / v3 sqrt）与日级参与率
    "capacity_model", "capacity_impact_k",
    "capacity_daily_ratio_small", "capacity_daily_ratio_large",
    "capacity_5d_ratio_small", "capacity_5d_ratio_large",
    "capacity_large_turnover", "capacity_impact_base", "capacity_impact_cap",
    "capacity_slice_ttl_bars", "capacity_volume_caliber",
    "equity_cap", "equity_cap_mode",
    "daily_participation_enabled", "daily_participation_ratio",
    "participation_bar_share", "participation_bar_volume_factor",
    "intraday_granularity", "participation_max_days",
    "participation_min_slice_amount", "participation_zero_volume_policy",
    # 可转债交易开关
    "bond_t0_enabled", "bond_lot_enabled",
)

#: 枚举取值约束（与 backtest_service / capacity / risk_manager 同源）
SATELLITE_OVERRIDE_ENUMS: dict[str, tuple] = {
    "dividend_mode": ("front", "back", "dual", "exact"),
    "evaluation_profile": ("absolute", "relative"),
    "daily_loss_basis": ("equity", "initial"),
    "liquidity_caliber": ("same_day_bar", "prev5d_avg"),
    "slippage_caliber": ("same_day_bar", "prev5d_avg"),
    "capacity_model": ("linear", "sqrt"),
    "capacity_volume_caliber": ("prev5d_avg", "same_day_bar"),
    "equity_cap_mode": ("cap", "distribute"),
    "execution_profile": ("legacy", "realistic"),
    "intraday_granularity": ("1m", "5m"),
    "participation_zero_volume_policy": ("fallback_open", "reject"),
}


def normalize_satellite_params(raw) -> tuple[dict, Optional[tuple[int, str]]]:
    """校验并清洗卫星腿回测覆盖参数 → (白名单 dict, (400, message) | None)。

    ``None``/``{}`` 归一为空 dict（默认口径，零行为变更）；未知键、非法枚举、
    类型错配一律 400，不允许静默忽略，避免指增卫星结果口径悄悄漂移。
    """
    if raw is None or raw == {}:
        return {}, None
    if not isinstance(raw, dict):
        return None, (400, "satellite_params 须为对象")
    unknown = sorted(set(str(k) for k in raw) - set(SATELLITE_OVERRIDE_FIELDS))
    if unknown:
        return None, (400, "satellite_params 含不支持字段：%s" % ", ".join(unknown))
    cleaned = {str(k): v for k, v in raw.items() if v is not None and v != ""}
    for key, allowed in SATELLITE_OVERRIDE_ENUMS.items():
        if key in cleaned and cleaned[key] not in allowed:
            return None, (400, "satellite_params.%s 仅支持 %s" % (key, "/".join(allowed)))
    if "industry_settings" in cleaned and not isinstance(cleaned["industry_settings"], dict):
        return None, (400, "satellite_params.industry_settings 须为对象")
    # 借用 BacktestRequest 的 pydantic 类型校验（延迟导入避免模块级循环依赖）
    from core.api.backtest import BacktestRequest
    from datetime import date as _date
    try:
        BacktestRequest.model_validate({
            "portfolio_strategy_id": 1, "name": "probe",
            "start_date": _date(2026, 1, 1), "end_date": _date(2026, 1, 2),
            **cleaned,
        })
    except Exception as exc:  # noqa: BLE001 — 校验失败转 400
        return None, (400, "satellite_params 参数非法：%s" % str(exc)[:180])
    return cleaned, None

TRADING_DAYS_PER_YEAR = 252
DAYS_PER_YEAR = 365.25
VERSION = "idx_enh_v1"

# 讨论定稿的四档「核心 ETF : 公式1动态卫星」资金配比（核心权重降序）。
# 对应 docs/plans/0024 §7.4（2021-01-04~2026-12-18，TE 1.6%~4.9%、β 0.83~0.94），
# 核心按 daily 再平衡以防权重漂移，卫星沿用公式1 + hybrid 退出。
PRESET_TIERS: tuple[tuple[str, float], ...] = (
    ("9:1", 0.90),
    ("8:2", 0.80),
    ("7.5:2.5", 0.75),
    ("7:3", 0.70),
)


def tier_label(core_weight: float) -> str:
    """核心权重 → 「核心:卫星」档位标签；非预设档返回百分比写法。"""
    for label, w in PRESET_TIERS:
        if abs(float(core_weight) - w) < 1e-6:
            return label
    sat = 1.0 - float(core_weight)
    return "%.1f:%.1f" % (float(core_weight) * 10, sat * 10)


def normalize_config(data: dict) -> tuple[dict, Optional[tuple[int, str]]]:
    """组合配置字段归一与白名单校验 → (完整取值 dict, (400, message) | None)。

    返回含默认值的完整字段集，供新建配置直接落库；缺字段不报错、非法值 400。
    """
    # 指数类别可选（默认中证500，保持历史行为）；选中类别时自动带出主基准与核心 ETF
    cat_code = extract_index_code(data.get("index_code")) if "index_code" in data else None
    if "index_code" in data and not cat_code:
        return None, (400, "index_code 无法识别（如 000905 / 000300 / 000852）")
    if "index_code" in data and cat_code and get_category(cat_code) is None:
        return None, (400, "index_code=%s 暂无可核验的场内 ETF 映射，见 /api/index-enhancement/catalog" % cat_code)
    defaults = resolve_category_defaults(cat_code or "000905")
    patch: dict = {
        "etf_code": defaults["etf_code"],
        "benchmark_index": defaults["benchmark_index"],
        # 中证500 沿用历史默认 H00905.CSI（编排层无行情时透明回退价格指数）；
        # 其它指数类别默认 None，不猜测全收益代码
        "total_return_index": defaults["total_return_index"],
        "core_weight": 0.8,
        "rebalance_mode": "threshold",
        "rebalance_threshold": 0.02,
        "satellite_exit_mode": "hybrid",
        "satellite_time_stop_bars": 20,
        "etf_commission_rate": 0.00025,
        "etf_slippage": 0.0002,
        "enabled": True,
    }
    for key in ("name", "etf_code", "benchmark_index", "total_return_index"):
        if key in data:
            v = data.get(key)
            patch[key] = str(v).strip() if v is not None else (None if key == "total_return_index" else "")
    # 基础代码格式校验：避免把空串或中文写进 TQ 行情请求
    for key in ("etf_code", "benchmark_index"):
        if not patch.get(key) or extract_index_code(patch[key]) is None:
            return None, (400, "%s 格式无效（如 512500.SH / 000905.SH）" % key)
    if patch.get("total_return_index") and \
            not re.match(r"^[A-Za-z0-9]+\.(?:CSI|SH|SZ)$", patch["total_return_index"]):
        return None, (400, "total_return_index 格式无效（如 H00905.CSI，可留空）")
    if "portfolio_strategy_id" in data:
        try:
            patch["portfolio_strategy_id"] = int(data["portfolio_strategy_id"])
        except (TypeError, ValueError):
            return None, (400, "portfolio_strategy_id 须为正整数")
        if patch["portfolio_strategy_id"] <= 0:
            return None, (400, "portfolio_strategy_id 须为正整数")

    def _num(key: str, lo: float, hi: float) -> bool:
        if key not in data:
            return True
        try:
            v = float(data[key])
        except (TypeError, ValueError):
            patch[key] = None
            return False
        if not (lo <= v <= hi):
            return False
        patch[key] = v
        return True

    for key, lo, hi in (
        ("core_weight", 0.0, 1.0),
        ("rebalance_threshold", 0.0, 1.0),
        ("etf_commission_rate", 0.0, 0.01),
        ("etf_slippage", 0.0, 0.05),
    ):
        if not _num(key, lo, hi):
            return None, (400, "%s 超出合法范围 [%s, %s]" % (key, lo, hi))
    if "rebalance_mode" in data:
        mode = str(data.get("rebalance_mode") or "threshold").strip().lower()
        if mode not in REBALANCE_MODES:
            return None, (400, "rebalance_mode 仅支持 %s" % " / ".join(REBALANCE_MODES))
        patch["rebalance_mode"] = mode
    if "satellite_exit_mode" in data:
        mode = str(data.get("satellite_exit_mode") or "hybrid").strip().lower()
        if mode not in EXIT_MODES:
            return None, (400, "satellite_exit_mode 仅支持 %s" % " / ".join(EXIT_MODES))
        patch["satellite_exit_mode"] = mode
    if "satellite_time_stop_bars" in data:
        raw = data.get("satellite_time_stop_bars")
        if raw is None or str(raw).strip() == "":
            patch["satellite_time_stop_bars"] = None
        else:
            try:
                bars = int(raw)
            except (TypeError, ValueError):
                return None, (400, "satellite_time_stop_bars 须为正整数")
            if bars <= 0:
                return None, (400, "satellite_time_stop_bars 须为正整数")
            patch["satellite_time_stop_bars"] = bars
    if "enabled" in data:
        patch["enabled"] = bool(data.get("enabled"))
    if "satellite_params" in data:
        cleaned, sat_err = normalize_satellite_params(data.get("satellite_params"))
        if sat_err:
            return None, sat_err
        patch["satellite_params_json"] = (
            json.dumps(cleaned, sort_keys=True, ensure_ascii=False) if cleaned else None)
    # 卫星退出模式与最长持有天数必须成对（2026-12-22，与实盘/回测同口径）：
    # signal/hybrid 缺天数会静默退化成纯公式退出，直接 400 拒绝。
    if is_time_stop_mode(patch["satellite_exit_mode"]) and not (
            patch.get("satellite_time_stop_bars")
            and patch["satellite_time_stop_bars"] > 0):
        return None, (
            400,
            "satellite_exit_mode=%s 必须同时设置正的 satellite_time_stop_bars"
            % patch["satellite_exit_mode"])
    return patch, None


def _std(values: list[float]) -> Optional[float]:
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    return math.sqrt(sum((x - mean) ** 2 for x in values) / (n - 1))


def _max_drawdown(values: list[float]) -> float:
    peak = -1e30
    mdd = 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, v / peak - 1.0)
    return mdd


def _bench_metrics(active: list[float], ann_active: float) -> dict:
    sd = _std(active)
    return {
        "active_annual": round(ann_active, 6),
        "te_annual": round(sd * math.sqrt(TRADING_DAYS_PER_YEAR), 6) if sd is not None else None,
        "ir_annual": round((sum(active) / len(active)) / sd * math.sqrt(TRADING_DAYS_PER_YEAR), 6)
        if sd else None,
        "max_active_drawdown": round(_max_drawdown(
            [1.0] + [x for x in _cumprod(active)]), 6),
    }


def _cumprod(values: list[float]) -> list[float]:
    out, cur = [], 1.0
    for v in values:
        cur *= (1.0 + v)
        out.append(cur)
    return out


def derive_relative_metrics(rows: list[dict], initial_capital: Optional[float] = None) -> dict:
    """从日序列现算相对收益指标（指数增强标准口径），新算与老 run 回看共用同一公式。

    initial_capital 为 None 时以首日总值为基期（与前端老 run 兜底口径一致）。
    """
    if len(rows) < 2:
        return {}
    base = float(initial_capital) if initial_capital is not None else float(rows[0]["total_value"])
    daily_ret: list[float] = []
    bench_ret: list[float] = []
    prev_total, prev_bench = base, None
    for r in rows:
        cur_total, b = float(r["total_value"]), float(r["benchmark_close"])
        daily_ret.append(cur_total / prev_total - 1.0)
        bench_ret.append(0.0 if prev_bench is None else b / prev_bench - 1.0)
        prev_total, prev_bench = cur_total, b
    port_daily, bench_daily = daily_ret[1:], bench_ret[1:]
    active = [a - b for a, b in zip(port_daily, bench_daily)]
    sd_port, sd_bench, sd_active = _std(port_daily), _std(bench_daily), _std(active)
    te_annual = sd_active * math.sqrt(TRADING_DAYS_PER_YEAR) if sd_active is not None else None
    ir_annual = ((sum(active) / len(active)) / sd_active * math.sqrt(TRADING_DAYS_PER_YEAR)
                 if sd_active else None)
    mean_abs_active = sum(abs(a) for a in active) / len(active)
    active_win_rate = sum(1 for a in active if a > 0) / len(active)
    beta = None
    if sd_port and sd_bench and len(port_daily) > 1:
        mp = sum(port_daily) / len(port_daily)
        mb = sum(bench_daily) / len(bench_daily)
        cov = sum((p - mp) * (b - mb) for p, b in zip(port_daily, bench_daily)) / (len(port_daily) - 1)
        var_b = sum((b - mb) ** 2 for b in bench_daily) / (len(bench_daily) - 1)
        beta = cov / var_b if var_b > 0 else None

    # 分年度相对收益：首年含建仓日，其余年度以前一交易日收盘为基期
    by_year: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        by_year.setdefault(str(r["date"])[:4], []).append(i)
    yearly = []
    for yr, idxs in sorted(by_year.items()):
        first_i, last_i = idxs[0], idxs[-1]
        base_total = base if first_i == 0 else float(rows[first_i - 1]["total_value"])
        base_bench = (float(rows[first_i]["benchmark_close"]) if first_i == 0
                      else float(rows[first_i - 1]["benchmark_close"]))
        r_port = [daily_ret[i] for i in range(max(1, first_i), last_i + 1)]
        r_bench = [bench_ret[i] for i in range(max(1, first_i), last_i + 1)]
        r_act = [p - b for p, b in zip(r_port, r_bench)]
        y_total = float(rows[last_i]["total_value"]) / base_total - 1.0
        y_bench = float(rows[last_i]["benchmark_close"]) / base_bench - 1.0
        sd_y = _std(r_act)
        yearly.append({
            "year": yr,
            "bars": len(idxs),
            "total_return": round(y_total, 6),
            "benchmark_return": round(y_bench, 6),
            "active_return": round(y_total - y_bench, 6),
            "te_annual": round(sd_y * math.sqrt(TRADING_DAYS_PER_YEAR), 6) if sd_y is not None else None,
            "ir_annual": (round((sum(r_act) / len(r_act)) / sd_y * math.sqrt(TRADING_DAYS_PER_YEAR), 6)
                          if sd_y else None),
            "max_active_drawdown": round(_max_drawdown([1.0] + _cumprod(r_act)), 6) if r_act else None,
            "active_win_rate": round(sum(1 for a in r_act if a > 0) / len(r_act), 6) if r_act else None,
        })

    total_return = float(rows[-1]["total_value"]) / base - 1.0
    bench_return = float(rows[-1]["benchmark_close"]) / float(rows[0]["benchmark_close"]) - 1.0
    return {
        "active_cumulative": round(total_return - bench_return, 6),
        "active_win_rate": round(active_win_rate, 6),
        "mean_abs_active_daily": round(mean_abs_active, 6),
        "vol_annual": round(sd_port * math.sqrt(TRADING_DAYS_PER_YEAR), 6) if sd_port is not None else None,
        "benchmark_vol_annual": round(sd_bench * math.sqrt(TRADING_DAYS_PER_YEAR), 6) if sd_bench is not None else None,
        "beta": round(beta, 6) if beta is not None else None,
        "te_annual": round(te_annual, 6) if te_annual is not None else None,
        "ir_annual": round(ir_annual, 6) if ir_annual is not None else None,
        "max_active_drawdown": round(_max_drawdown([1.0] + _cumprod(active)), 6),
        "benchmark_max_drawdown": round(_max_drawdown([1.0] + _cumprod(bench_daily)), 6),
        "yearly": yearly,
    }


def compose_core_satellite(
    dates: list[date],
    satellite_equity: dict[date, float],
    etf_open: dict[date, float],
    etf_close: dict[date, float],
    benchmark_close: dict[date, float],
    initial_capital: float,
    core_weight: float = 0.8,
    rebalance_mode: str = "threshold",
    rebalance_threshold: float = 0.02,
    etf_commission_rate: float = 0.00025,
    etf_slippage: float = 0.0002,
    total_return_close: Optional[dict[date, float]] = None,
    satellite_turnover: float = 0.0,
    compare_close: Optional[dict[date, float]] = None,
) -> tuple[list[dict], dict]:
    """合成 ETF 核心 + 卫星日净值，并计算指增指标。

    所有价格 dict 按 date 索引；dates 为三者（ETF 开盘/收盘、卫星净值）与基准的
    共同交易日交集，已升序。缺失日直接跳过，不前向填充（避免伪横盘失真）。
    """
    if core_weight < 0 or core_weight > 1:
        raise ValueError("core_weight 须在 [0, 1]")
    if rebalance_mode not in REBALANCE_MODES:
        raise ValueError("rebalance_mode 非法")
    valid = [
        d for d in dates
        if d in satellite_equity and d in etf_open and d in etf_close
        and etf_open[d] > 0 and etf_close[d] > 0
        and d in benchmark_close and benchmark_close[d] > 0
    ]
    if len(valid) < 2 or initial_capital <= 0:
        return [], {"version": VERSION, "error": "交易日不足或初始资金非法"}

    sat_first = float(satellite_equity[valid[0]])
    if sat_first <= 0:
        return [], {"version": VERSION, "error": "卫星首日净值为非正数"}
    sat_init = initial_capital * (1.0 - core_weight)
    sat_base = {
        d: sat_init * (float(satellite_equity[d]) / sat_first)
        for d in valid
    }

    # 首日开盘建核心仓（100 份整手）
    core_target = initial_capital * core_weight
    first_px = float(etf_open[valid[0]]) * (1.0 + etf_slippage)
    core_shares = float((math.floor(core_target / (first_px * LOT_SIZE))) * LOT_SIZE)
    first_cost = core_shares * first_px
    first_fee = first_cost * etf_commission_rate
    # 注意：核心现金只含分配给核心的 core_target，剩余 (1-core_weight) 归卫星账户，
    # 避免与 sat_base 重复计入同一笔初始资金。
    core_cash = core_target - first_cost - first_fee
    sat_scale = 1.0
    pending_delta = 0.0  # >0 = 次日开盘买核心（从卫星转入），<0 = 卖核心

    rows: list[dict] = []
    trade_days = 1 if core_shares > 0 else 0
    trade_amount_sum = first_cost
    for idx, d in enumerate(valid):
        # 首日建仓在开盘价成交，记入首日行以保证换手与成交归因完整
        trade_shares = core_shares if idx == 0 else 0.0
        trade_amount = first_cost if idx == 0 else 0.0
        fee = first_fee if idx == 0 else 0.0
        sat_before = sat_base[d] * sat_scale
        if idx > 0 and abs(pending_delta) > 1e-9:
            opx = float(etf_open[d])
            if pending_delta > 0 and sat_before > 0:
                buy_px = opx * (1.0 + etf_slippage)
                max_buy = min(pending_delta, sat_before / (1.0 + etf_commission_rate))
                lots = math.floor(max_buy / (buy_px * LOT_SIZE))
                trade_shares = lots * LOT_SIZE
                if trade_shares > 0:
                    trade_amount = trade_shares * buy_px
                    fee = trade_amount * etf_commission_rate
                    # 资金只从卫星划出（sat_scale 缩小即扣减卫星净值），核心现金
                    # 不重复扣减：同一笔钱若同时减卫星与减核心现金 = 双重计价，
                    # 单笔调仓会让总资产凭空少掉一个成交额（历史指增 run 偏低）。
                    sat_scale *= max(0.0, (sat_before - trade_amount - fee) / sat_before)
            elif pending_delta < 0 and core_shares > 0:
                sell_px = opx * (1.0 - etf_slippage)
                max_sell = min(-pending_delta / sell_px, core_shares)
                lots = math.floor(max_sell / LOT_SIZE)
                trade_shares = -lots * LOT_SIZE
                if trade_shares < 0:
                    trade_amount = -trade_shares * sell_px
                    fee = trade_amount * etf_commission_rate
                    # 卖出所得只转入卫星（sat_scale 放大即增加卫星净值），核心现金
                    # 不再同步加一次；否则总资产会凭空多出一个成交额。
                    sat_scale *= max(0.0, (sat_before + trade_amount - fee) / sat_before)
            core_shares += trade_shares
            if trade_shares != 0:
                trade_days += 1
                trade_amount_sum += abs(trade_amount)

        core_mv = core_shares * float(etf_close[d])
        core_value = core_mv + core_cash
        sat_value = sat_base[d] * sat_scale
        total = core_value + sat_value
        core_w = core_value / total if total > 0 else 0.0

        rows.append({
            "date": d.isoformat(),
            "core_value": round(core_value, 4),
            "satellite_value": round(sat_value, 4),
            "total_value": round(total, 4),
            "core_weight_actual": round(core_w, 6),
            "benchmark_close": round(float(benchmark_close[d]), 6),
            "etf_close": round(float(etf_close[d]), 6),
            "trade_shares": trade_shares,
            "trade_amount": round(trade_amount, 4),
            "fee": round(fee, 4),
        })

        # 收盘决定次日开盘调仓额（无前视）
        pending_delta = 0.0
        if rebalance_mode == "daily":
            pending_delta = core_weight * total - core_value
        elif rebalance_mode == "threshold":
            if abs(core_w - core_weight) >= rebalance_threshold:
                pending_delta = core_weight * total - core_value
        elif rebalance_mode == "weekly":
            is_last = idx == len(valid) - 1 or valid[idx + 1].isocalendar()[1] != d.isocalendar()[1] or valid[idx + 1].year != d.year
            if is_last:
                pending_delta = core_weight * total - core_value

    years = (valid[-1] - valid[0]).days / DAYS_PER_YEAR
    years = max(years, 1.0 / DAYS_PER_YEAR)
    total_return = rows[-1]["total_value"] / initial_capital - 1.0
    ann_return = (rows[-1]["total_value"] / initial_capital) ** (1.0 / years) - 1.0
    bench_return = rows[-1]["benchmark_close"] / rows[0]["benchmark_close"] - 1.0
    ann_bench = (rows[-1]["benchmark_close"] / rows[0]["benchmark_close"]) ** (1.0 / years) - 1.0
    # 相对收益风险维度统一由 derive_relative_metrics 现算（与老 run 回看同源）
    relative = derive_relative_metrics(rows, initial_capital=initial_capital)
    avg_total = sum(r["total_value"] for r in rows) / len(rows)
    core_turnover = trade_amount_sum / avg_total / years if avg_total > 0 else 0.0
    weights = [r["core_weight_actual"] for r in rows]

    metrics = {
        "version": VERSION,
        "initial_capital": initial_capital,
        "start_date": valid[0].isoformat(),
        "end_date": valid[-1].isoformat(),
        "bars": len(rows),
        "years": round(years, 4),
        "total_return": round(total_return, 6),
        "annual_return": round(ann_return, 6),
        "benchmark_return": round(bench_return, 6),
        "benchmark_annual_return": round(ann_bench, 6),
        "active_annual": round(ann_return - ann_bench, 6),
        **relative,
        "max_drawdown": round(_max_drawdown([initial_capital] + [r["total_value"] for r in rows]), 6),
        "ann_turnover": round(core_turnover + float(satellite_turnover or 0.0), 6),
        "core_turnover_annual": round(core_turnover, 6),
        "satellite_turnover_annual": round(float(satellite_turnover or 0.0), 6),
        "core_weight_mean": round(sum(weights) / len(weights), 6),
        "core_weight_max_dev": round(max(abs(w - core_weight) for w in weights), 6),
        "core_weight_last": round(weights[-1], 6),
        "core_trade_days": trade_days,
        "total_closed_days": len(rows),
        "rebalance_mode": rebalance_mode,
        "target_core_weight": core_weight,
    }
    # 对照口径（2026-12-22）：主口径基准改为全收益后，价格指数改走对照位
    # （``compare_close``）；历史调用仍可用 ``total_return_close``，键名保持
    # ``total_return_benchmark`` 以兼容老 run 与离线工具，不静默改语义。
    compare_src = compare_close if compare_close is not None else total_return_close
    if compare_src:
        tr_days = [d for d in valid if d in compare_src and compare_src[d] > 0]
        if len(tr_days) >= 2:
            tr_years = max((tr_days[-1] - tr_days[0]).days / DAYS_PER_YEAR, 1.0 / DAYS_PER_YEAR)
            tr_ann = (compare_src[tr_days[-1]] / compare_src[tr_days[0]]) ** (
                1.0 / tr_years) - 1.0
            tr_active = []
            port_daily = [rows[i]["total_value"] / rows[i - 1]["total_value"] - 1.0
                          for i in range(1, len(rows))]
            for a in port_daily:
                i = valid[1 + len(tr_active)]
                if i in compare_src:
                    prev_i = valid[len(tr_active)]
                    if prev_i in compare_src and compare_src[prev_i] > 0:
                        tr_active.append(a - (compare_src[i] / compare_src[prev_i] - 1.0))
                    else:
                        break
                else:
                    break
            metrics["compare_benchmark" if compare_close is not None
                    else "total_return_benchmark"] = dict(
                _bench_metrics(tr_active, ann_return - tr_ann),
                bars=len(tr_days),
                valid_until=tr_days[-1].isoformat(),
            )
    return rows, metrics
