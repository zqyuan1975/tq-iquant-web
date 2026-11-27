"""
候选池批量补 K 线工具
====================
从 state/data_cache/screener_{tag}.json 读取候选代码，按流动性过滤后的结果，
用本机 TQ (127.0.0.1:17709) 一次批量拉多只日K并落盘，供周线趋势/威科夫过滤使用。

数据源与单位换算复用 incremental_update.py（与官方 tdx-connector 同源，已三源对账）。

用法：
  python tools/fetch_candidates.py                    # 默认: 读 screener_default，流动性过滤后候选，拉400根
  python tools/fetch_candidates.py --count 250        # 指定拉取根数
  python tools/fetch_candidates.py --tag default --include-all   # 不过滤，拉全部100只
"""
import os
import sys
import json
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from data.tdx_client import CACHE_DIR, save_kline_cache, load_screener_cache
from strategy.screening import liquidity_filter, risk_filter
from tools.incremental_update import tq_call, suffix_of, recompute_pct


def fetch_batch(symbols: list, count: int) -> dict:
    """一次拉多只日K，返回 {symbol: rows}（已换算单位）。"""
    res = tq_call("get_market_data", {"stock_list": symbols, "count": count,
                                      "period": "1d"}, timeout=90)
    value = (res.get("result") or {}).get("Value", {})
    out = {}
    for sym in symbols:
        v = value.get(sym)
        if not isinstance(v, dict) or not v.get("Date"):
            continue
        n = len(v["Date"])
        rows = []
        for i in range(n):
            d = str(v["Date"][i]).strip()
            if len(d) == 8 and d.isdigit():
                d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            try:
                rows.append({
                    "date": d,
                    "second": 0,
                    "open": round(float(v["Open"][i]), 3),
                    "high": round(float(v["High"][i]), 3),
                    "low": round(float(v["Low"][i]), 3),
                    "close": round(float(v["Close"][i]), 3),
                    "volume": round(float(v["Volume"][i]) / 100.0, 2),
                    "amount": round(float(v["Amount"][i]) * 10000.0, 2),
                })
            except (ValueError, IndexError, TypeError):
                continue
        if rows:
            out[sym] = recompute_pct(rows)
    return out


def main():
    ap = argparse.ArgumentParser(description="候选池批量补日K缓存")
    ap.add_argument("--tag", default="default", help="screener缓存标签")
    ap.add_argument("--count", type=int, default=400, help="拉取根数(默认400,支持历史回放)")
    ap.add_argument("--batch", type=int, default=20, help="每批拉取只数(默认20)")
    ap.add_argument("--include-all", action="store_true", help="不过滤,拉全部候选")
    args = ap.parse_args()

    df = load_screener_cache(args.tag)
    if df.empty:
        print("❌ 无 screener 缓存，请先导入选股池")
        return
    if not args.include_all:
        df = risk_filter(liquidity_filter(df))
    codes = [str(c).zfill(6) for c in df["sec_code"].tolist()]
    print(f"候选 {len(codes)} 只, 每只拉取 {args.count} 根")

    ok, fail = 0, []
    for i in range(0, len(codes), args.batch):
        chunk = codes[i:i + args.batch]
        syms = [suffix_of(c) for c in chunk]
        try:
            data = fetch_batch(syms, args.count)
        except Exception as e:
            print(f"  批次 {i//args.batch+1} 失败: {str(e)[:80]}")
            fail.extend(chunk)
            continue
        for c, sym in zip(chunk, syms):
            rows = data.get(sym)
            if not rows:
                fail.append(c)
                continue
            import pandas as pd
            save_kline_cache(c, "day", pd.DataFrame(rows), market="A")
            ok += 1
        print(f"  批次 {i//args.batch+1}: 成功 {sum(1 for s in syms if s in data)}/{len(chunk)}")

    print(f"✅ 完成: 成功 {ok} 只, 失败 {len(fail)} 只")
    if fail:
        print("  失败代码:", " ".join(fail))


if __name__ == "__main__":
    main()
