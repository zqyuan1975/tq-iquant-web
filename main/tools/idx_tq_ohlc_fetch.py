# -*- coding: utf-8 -*-
"""抓取 2021 年至今 TQ 不复权(dividend_type='none', 对应回测 exact)日线 OHLC 到缓存。

与 selection_wh_daily 同口径（不复权），供 idx_dynamic_satellite_probe.py 使用。
用法: .venv/Scripts/python.exe tools/idx_tq_ohlc_fetch.py
"""
from __future__ import annotations

import pickle
import sqlite3
import sys
from pathlib import Path

MAIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN))
from core.tq.data import TQData

CACHE = MAIN / "data" / "idx_enh_cache"
DB = MAIN / "data" / "dev.db"
POOL_ID = 577
START, END = "20210101", "20261218"


def main() -> None:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    codes = sorted(r[0] for r in con.execute(
        "select distinct stock_code from stock_pool_memberships where pool_id=? "
        "and effective_from<=? and (effective_to is null or effective_to>=?)",
        (POOL_ID, END[:4] + "-" + END[4:6] + "-" + END[6:],
         END[:4] + "-" + END[4:6] + "-" + END[6:])))
    con.close()
    print(f"股票 {len(codes)} 只，区间 {START}~{END}，不复权 none", flush=True)
    raw = TQData().get_history_raw(
        stocks=codes, periods=["1d"], start=START, end=END,
        dividend_type="none", count=-1)["1d"]
    op, cl = raw["Open"], raw["Close"]
    print(f"Open {op.shape} / Close {cl.shape}，列数 {len(op.columns)}", flush=True)
    out = {"dividend_type": "none", "start": START, "end": END,
           "Open": op, "Close": cl}
    dest = CACHE / "ohlc_none_2021_2026.pkl"
    with open(dest, "wb") as f:
        pickle.dump(out, f)
    print(f"已写入 {dest}", flush=True)


if __name__ == "__main__":
    main()
