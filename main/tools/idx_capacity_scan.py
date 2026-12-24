# -*- coding: utf-8 -*-
"""指增容量梯度回测（0.3/1/3/5/10 亿五档）。

目的：用平台真实引擎（capacity_model="sqrt"：参与率预算 + sqrt 冲击 +
残量顺延切片）验证「规模放大 → 冲击成本与容量切片如何侵蚀超额」，给出
可承诺的规模上限。此前对外给出的 2.6 亿仅为静态 ADV 推算，非回测结论。

口径：
- 卫星腿：真实 run_backtest（PIT / TQ 公式 / hybrid 退出 / 真实撮合），
  资金基座通过内存改 ps.initial_capital 注入（expunge 脱管，绝不落库），
  开启 capacity_model="sqrt" + k=0.10（平台默认）。sqrt 容量模型与旧
  成交量闸门在引擎内互斥，自动以 sqrt 为准。
- 核心腿：512500 ETF，buy_hold，compose_core_satellite 合成（core=0.8）。
- 每档跑完立即删除临时回测记录（含子表），不留污历史。
- 先跑一档 baseline（1200万、linear）作为无容量约束参考。

不接实盘、不改生产配置；结果写 data/idx_enh_cache/idx_capacity_scan.json。
"""
from __future__ import annotations

import json
import sys
import time
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

MAIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN_DIR))

from sqlalchemy import text
from core.db import SessionLocal
from core.models import PortfolioStrategy
from core.api.backtest import BacktestRequest
from core.services.backtest_service import run_backtest, get_record_detail
from core.services.index_enhancement import (
    _fetch_market, _truncate_stale_index, _satellite_turnover,
)
from core.engine.index_enhancement import compose_core_satellite
from core.engine.capacity import (
    capacity_model_version, compute_capacity_curve, STATUS_CURVE_OK,
)

START = date(2025, 1, 1)
END = date(2025, 6, 30)
CACHE = MAIN_DIR / "data" / "idx_enh_cache"
SCALES = [Decimal("30000000"), Decimal("100000000"), Decimal("300000000"),
          Decimal("500000000"), Decimal("1000000000")]
BASELINE = Decimal("12000000")
CORE_WEIGHT = 0.8
CAP_K = 0.10
SUBTABLES = ("backtest_trades", "backtest_daily_snapshots",
             "backtest_evaluations", "backtest_decision_events")


def _cleanup(db, record_id):
    for table in SUBTABLES:
        db.execute(text("DELETE FROM %s WHERE backtest_record_id=:rid" % table),
                   {"rid": record_id})
    db.execute(text("DELETE FROM backtest_records WHERE id=:rid"),
               {"rid": record_id})
    db.commit()


def run_one(db, ps, scale: Decimal, capacity_model: str):
    """跑一档：返回 (metrics, diag)。scale=组合总规模。"""
    sat_capital = float(scale * Decimal(str(1 - CORE_WEIGHT)))
    ps = db.get(PortfolioStrategy, 1)
    db.expunge(ps)                      # 脱管，内存改资金基座不落库
    ps.initial_capital = sat_capital
    req = BacktestRequest(
        portfolio_strategy_id=ps.id,
        name="容量探测·%s·%s" % (scale, capacity_model),
        start_date=START, end_date=END,
        dividend_mode="exact", pool_pit_enabled=True,
        exit_mode="hybrid", time_stop_bars=20,
        capacity_model=capacity_model,
        capacity_impact_k=CAP_K if capacity_model == "sqrt" else None,
    )
    t0 = time.time()
    result = run_backtest(db, ps, req)
    record_id = result.get("record_id")
    if not record_id:
        raise RuntimeError(result.get("error") or "卫星回测未产出记录")
    detail = get_record_detail(db, record_id) or {}
    rec = detail.get("record") or {}
    warnings = rec.get("warnings") or []
    formula_failed = [w for w in warnings if "公式执行失败" in str(w)]

    sat_equity = {
        date.fromisoformat(str(s["snap_date"])[:10]): float(s["total_value"])
        for s in (detail.get("snapshots") or [])
        if s.get("snap_date") and s.get("total_value") is not None
    }
    trades = detail.get("trades") or []
    gates = Counter(x.get("gate") for x in (detail.get("decisions") or []))
    cost_cap = detail.get("cost_capacity") or {}
    slippage = cost_cap.get("slippage") or {}
    capacity = cost_cap.get("capacity") or {}

    # 诊断先取，删除记录前完成
    diag = {
        "scale_yi": round(float(scale / Decimal("100000000")), 3),
        "sat_capital_wan": round(sat_capital / 1e4, 1),
        "capacity_model": capacity_model,
        "bars": len(sat_equity),
        "trades": len(trades),
        "capacity_slice": gates.get("capacity_slice", 0),
        "capacity_slice_expired": gates.get("capacity_slice_expired", 0),
        "order_shrunk": gates.get("order_shrunk", 0),
        "formula_failed": len(formula_failed),
        "realized_slippage_bps": slippage.get("realized_slippage_bps"),
        "excess_slippage_bps": slippage.get("excess_bps"),
        "max_trade_pct_equity": capacity.get("max_trade_pct_equity"),
        "pressure_level": capacity.get("pressure_level"),
        "elapsed_s": round(time.time() - t0, 1),
    }
    _cleanup(db, record_id)
    if formula_failed:
        raise RuntimeError("卫星公式失败: " + str(formula_failed[0]))

    years = max((END - START).days / 365.25, 1.0 / 365.25)
    sat_turn = _satellite_turnover(trades, sat_equity, years)
    codes = sorted({"512500.SH", "000905.SH", "H00905.CSI"})
    opens, closes = _fetch_market(codes, START, END)
    etf_open, etf_close = opens.get("512500.SH", {}), closes.get("512500.SH", {})
    bench_close = closes.get("000905.SH", {})
    tr_close = _truncate_stale_index(closes.get("H00905.CSI", {}), bench_close)
    dates = sorted(set(etf_open) & set(etf_close) & set(sat_equity) & set(bench_close))

    rows, metrics = compose_core_satellite(
        dates, sat_equity, etf_open, etf_close, bench_close,
        initial_capital=float(scale), core_weight=CORE_WEIGHT,
        rebalance_mode="buy_hold",
        etf_commission_rate=0.00025, etf_slippage=0.0002,
        total_return_close=tr_close, satellite_turnover=sat_turn,
    )
    return metrics, diag


def metric_row(scale: Decimal, metrics: dict) -> dict:
    return {
        "scale_yi": round(float(scale / Decimal("100000000")), 3),
        "total_return": metrics.get("total_return"),
        "annual_return": metrics.get("annual_return"),
        "benchmark_annual_return": metrics.get("benchmark_annual_return"),
        "active_annual": metrics.get("active_annual"),
        "active_cumulative": metrics.get("active_cumulative"),
        "te_annual": metrics.get("te_annual"),
        "ir_annual": metrics.get("ir_annual"),
        "beta": metrics.get("beta"),
        "max_drawdown": metrics.get("max_drawdown"),
        "max_active_drawdown": metrics.get("max_active_drawdown"),
        "ann_turnover": metrics.get("ann_turnover"),
    }


def capacity_verdict(baseline_active: float, rows: list,
                     decay_limit: float = 0.5) -> dict:
    """可承诺规模判定（纯函数，复用平台 C3 容量曲线）。

    - 用各档「主动年化相对无约束基线的保留率」作曲线点（1x=最小档）；
    - 找保留率首次跌破 (1-decay_limit) 的档 → 容量上限候选；
    - 全部达标则取最大档，并标注需外推验证。
    """
    if not rows or baseline_active in (None, 0):
        return {"status": "PENDING_DATA", "reason": "无有效档位或基线为 0"}
    points = []
    for r in rows:
        act = r.get("active_annual")
        if act is None:
            continue
        scale_yi = float(r["scale_yi"])
        points.append((scale_yi, act / baseline_active))
    if len(points) < 3:
        return {"status": "PENDING_DATA", "reason": "有效档位不足 3"}
    # compute_capacity_curve 要求相邻间隔 <= max_gap；规模比最大 3.3 倍，放宽
    curve = compute_capacity_curve(points, max_gap=None)
    verdict = {
        "status": "ok" if curve.status == STATUS_CURVE_OK else curve.status,
        "retention_curve": [{"scale_yi": s, "retention": round(ret, 4)}
                            for s, ret in points],
        "slope_per_yi": float(curve.slope) if curve.slope is not None else None,
        "decay_limit": decay_limit,
    }
    breached = [s for s, ret in points if ret < (1 - decay_limit)]
    if breached:
        verdict["capacity_limit_yi"] = min(breached)
        verdict["conclusion"] = "超额保留率跌破 %.0f%% 的首个规模档" % (
            (1 - decay_limit) * 100)
    else:
        verdict["capacity_limit_yi"] = max(points)[0]
        verdict["conclusion"] = "全档达标，上限需向更大规模外推验证"
    return verdict


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    out = {
        "config_id": 1, "start": str(START), "end": str(END),
        "core_weight": CORE_WEIGHT, "capacity_k": CAP_K,
        "capacity_model_version": capacity_model_version(
            "sqrt", daily_small=Decimal("0.005"), daily_large=Decimal("0.01"),
            five_day_small=Decimal("0.015"), five_day_large=Decimal("0.02"),
            impact_k=Decimal(str(CAP_K))),
        "baseline": None, "scales": [], "diagnostics": [],
    }
    db = SessionLocal()
    try:
        # 基线：1200万、linear（无容量约束），作为超额衰减参照
        m, d = run_one(db, None, BASELINE, "linear")
        out["baseline"] = metric_row(BASELINE, m)
        out["baseline_diag"] = d
        print("BASE active=%+.4f TE=%.4f IR=%.3f slip=%s bps trades=%d (%.0fs)" % (
            m.get("active_annual") or 0, m.get("te_annual") or 0,
            m.get("ir_annual") or 0, d["realized_slippage_bps"],
            d["trades"], d["elapsed_s"]), flush=True)

        for scale in SCALES:
            m, d = run_one(db, None, scale, "sqrt")
            row = metric_row(scale, m)
            out["scales"].append(row)
            out["diagnostics"].append(d)
            base_active = out["baseline"].get("active_annual") or 0
            decay = ((row["active_annual"] - base_active) / abs(base_active)
                     if base_active and row["active_annual"] is not None else None)
            row["active_decay_vs_base"] = round(decay, 4) if decay is not None else None
            print("scale=%5.1f亿 sat=%6.0f万 active=%+.4f(decay %+.1f%%) TE=%.4f IR=%+.3f "
                  "slip=%s bps(slice=%d exp=%d shrunk=%d) trades=%d (%.0fs)" % (
                      d["scale_yi"], d["sat_capital_wan"],
                      row["active_annual"] or 0, (decay or 0) * 100,
                      row["te_annual"] or 0, row["ir_annual"] or 0,
                      d["realized_slippage_bps"], d["capacity_slice"],
                      d["capacity_slice_expired"], d["order_shrunk"],
                      d["trades"], d["elapsed_s"]), flush=True)
    finally:
        db.close()
    out["verdict"] = capacity_verdict(
        out["baseline"].get("active_annual") if out["baseline"] else None,
        out["scales"], decay_limit=0.5)
    (CACHE / "idx_capacity_scan.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("verdict", json.dumps(out["verdict"], ensure_ascii=False), flush=True)
    print("saved", CACHE / "idx_capacity_scan.json", flush=True)


if __name__ == "__main__":
    main()
