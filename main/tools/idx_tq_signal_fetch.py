# -*- coding: utf-8 -*-
"""抓取 500 成分股在 TQ 上的创懿动量模型三信号（不复权 dividend_type=0，只读）。

严格用回测同源公式引擎 TQFormula.compute(formula_name='创懿动量模型',
dividend_type=0)，不用本地复权价自算 MACD。输出事件型信号日期表到
data/idx_enh_cache/tq_momentum_signals.json。

用法: .venv/Scripts/python.exe tools/idx_tq_signal_fetch.py [--start 2023-01-01] [--end 2026-12-22]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

MAIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN))
from core.tq.formula import TQFormula

CACHE = MAIN / "data" / "idx_enh_cache"
DB = MAIN / "data" / "dev.db"
POOL_ID = 577
LINES = ("动量1号", "动量2号", "动量3号")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", default="2026-12-22")
    ap.add_argument("--end-for-pool", default="2026-12-22")
    ap.add_argument("--out", default="tq_momentum_signals.json")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    codes = [r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, args.end_for_pool, args.start))]
    con.close()
    print(f"信号域股票 {len(codes)} 只（PIT 历史成分 ∪ 当前成分）", flush=True)

    # count=-1 + 时间范围：公式需预热，TQ 输出自上市起，日期过滤在解析阶段
    raw = TQFormula().compute(
        formula_name="创懿动量模型", formula_arg="", stocks=codes,
        period="1d", count=-1, dividend_type=0,
        start_time=args.start.replace("-", ""), end_time=args.end.replace("-", ""),
    )
    err = raw.get("ErrorId")
    print(f"TQ ErrorId={err} Error={raw.get('Error')} 返回股票 "
          f"{len([k for k in raw if k not in ('ErrorId','Error','Date','Time')])}", flush=True)
    if str(err) != "0":
        raise SystemExit("TQ 公式执行失败")

    s, e = args.start.replace("-", ""), args.end.replace("-", "")
    out = {"dividend_type": 0, "formula": "创懿动量模型",
           "start": args.start, "end": args.end, "signals": {}}
    counts = {ln: 0 for ln in LINES}
    weekdays = {ln: {} for ln in LINES}
    for code in codes:
        v = raw.get(code)
        if not isinstance(v, dict):
            continue
        per = {}
        for ln in LINES:
            pts = v.get(ln) or []
            dates = []
            for p in pts:
                d = str(p.get("Date", ""))
                if s <= d <= e and float(p.get("Value", 0) or 0) > 0:
                    dates.append(d)
                    counts[ln] += 1
                    from datetime import datetime
                    wd = datetime.strptime(d, "%Y%m%d").weekday()
                    weekdays[ln][wd] = weekdays[ln].get(wd, 0) + 1
            per[ln] = sorted(set(dates))
        out["signals"][code] = per
    out["signal_counts"] = counts
    out["weekday_dist"] = {ln: {str(k): v for k, v in d.items()} for ln, d in weekdays.items()}
    dest = CACHE / args.out
    dest.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"信号总数 {counts}", flush=True)
    print("星期分布(0=周一):", out["weekday_dist"], flush=True)
    print(f"已写入 {dest}", flush=True)


if __name__ == "__main__":
    main()
