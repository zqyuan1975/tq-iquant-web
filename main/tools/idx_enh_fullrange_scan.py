"""2021–2025 全区间指增稳健性验证（只读研究 + 一次真实编排回测）。

复用配置 #1 的卫星组合与 hybrid 退出参数，跑 2021-01-01 ~ 2025-12-31 真实卫星腿，
再以同一卫星净值扫 core_weight × rebalance_mode/阈值，检验 2025H1 参数扫描结论
是否在全区间稳健（超额、TE ≤7.5%、IR、换手、分年度翻号情况）。

输出：main/data/idx_enh_cache/idx_enh_param_scan_full.json
"""
import json
import sys
import time
from datetime import date
from pathlib import Path

MAIN_DIR = Path(__file__).resolve().parents[1]
if str(MAIN_DIR) not in sys.path:
    sys.path.insert(0, str(MAIN_DIR))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.services import backtest_service as bt_svc
from core.services import index_enhancement as svc
from core.engine.index_enhancement import compose_core_satellite, derive_relative_metrics

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "idx_enh_cache" / "idx_enh_param_scan_full.json"
START = date(2021, 1, 1)
END = date(2025, 12, 31)


def main():
    t0 = time.time()
    db = sessionmaker(bind=create_engine("sqlite:///%s" % (ROOT / "data" / "dev.db")))()
    cfg = svc.get_config(db, 1)
    if not cfg:
        raise SystemExit("指增配置 #1 不存在")
    print("[1/3] 真实编排回测 2021-01-01 ~ 2025-12-31 ...", flush=True)
    run = svc.run_index_enhancement(db, 1, START, END)
    print("    run=%s status=%s sat_record=%s 耗时=%.1fs" % (
        run.get("id"), run.get("status"), run.get("satellite_record_id"), time.time() - t0), flush=True)
    if run.get("status") != "completed":
        raise SystemExit("编排失败: %s" % run.get("error"))

    sat_id = run["satellite_record_id"]
    detail = bt_svc.get_record_detail(db, sat_id) or {}
    sat_equity = {
        date.fromisoformat(str(s["snap_date"])[:10]): float(s["total_value"])
        for s in (detail.get("snapshots") or [])
        if s.get("snap_date") and s.get("total_value") is not None
    }
    dates = sorted(sat_equity)
    years = (dates[-1] - dates[0]).days / 365.25
    sat_turn = svc._satellite_turnover(detail.get("trades") or [], sat_equity, years)
    print("[2/3] 行情与参数扫描，交易日=%d 年=%.3f 卫星单边换手=%.2fx" % (
        len(dates), years, sat_turn), flush=True)

    codes = sorted({cfg["etf_code"], cfg["benchmark_index"], cfg["total_return_index"]} - {None})
    opens, closes = svc._fetch_market(codes, START, END)
    etf_open = opens.get(cfg["etf_code"], {})
    etf_close = closes.get(cfg["etf_code"], {})
    bench_close = closes.get(cfg["benchmark_index"], {})
    tr_close = svc._truncate_stale_index(
        closes.get(cfg["total_return_index"], {}), bench_close)
    common = sorted(set(dates) & set(etf_open) & set(etf_close) & set(bench_close))
    init = float(detail.get("record", {}).get("initial_capital") or 12_000_000)

    combos = []
    for cw in (0.6, 0.7, 0.8, 0.9):
        for mode, th in (("threshold", 0.01), ("threshold", 0.02),
                         ("threshold", 0.05), ("buy_hold", 0.0), ("daily", 0.0)):
            combos.append((cw, mode, th))

    rows = []
    for cw, mode, th in combos:
        series, m = compose_core_satellite(
            common, sat_equity, etf_open, etf_close, bench_close,
            initial_capital=init, core_weight=cw,
            rebalance_mode=mode, rebalance_threshold=th,
            etf_commission_rate=float(cfg["etf_commission_rate"]),
            etf_slippage=float(cfg["etf_slippage"]),
            total_return_close=tr_close, satellite_turnover=sat_turn,
        )
        if not series or "error" in m:
            rows.append({"core_weight": cw, "mode": mode, "threshold": th, "error": m.get("error")})
            continue
        rel = derive_relative_metrics(series, initial_capital=init)
        tr = m.get("total_return_benchmark") or {}
        rows.append({
            "core_weight": cw, "mode": mode, "threshold": th,
            "ann": m["annual_return"], "bench_ann": m["benchmark_annual_return"],
            "active": m["active_annual"], "te": m["te_annual"], "ir": m["ir_annual"],
            "tr_active": tr.get("active_annual"), "tr_te": tr.get("te_annual"),
            "tr_ir": tr.get("ir_annual"),
            "active_cumulative": rel.get("active_cumulative"),
            "max_active_dd": m["max_active_drawdown"],
            "ann_turnover": m["ann_turnover"],
            "core_trade_days": m["core_trade_days"],
            "yearly": rel.get("yearly") or [],
        })

    payload = {
        "version": "idx_enh_fullrange_v1",
        "source_run_id": run["id"],
        "satellite_record_id": sat_id,
        "config_id": 1,
        "range": [START.isoformat(), END.isoformat()],
        "bars": len(common),
        "years": round(years, 4),
        "satellite_turnover": round(sat_turn, 6),
        "satellite_annual_return": round(sat_equity[common[-1]] / sat_equity[common[0]] - 1, 6)
        if common else None,
        "rows": rows,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[3/3] 已写入 %s，总耗时 %.1fs" % (OUT, time.time() - t0), flush=True)
    for r in rows:
        print("  cw=%.1f %-9s th=%.2f ann=%7.2f%% active=%+7.2f%% TE=%5.2f%% IR=%+6.3f "
              "tr_active=%+7.2f%% 调仓=%4d天" % (
                  r["core_weight"], r["mode"], r["threshold"],
                  (r.get("ann") or 0) * 100, (r.get("active") or 0) * 100,
                  (r.get("te") or 0) * 100, (r.get("ir") or 0),
                  (r.get("tr_active") or 0) * 100, r.get("core_trade_days") or 0))


if __name__ == "__main__":
    main()
