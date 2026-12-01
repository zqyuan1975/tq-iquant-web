"""
30分钟K线补数工具（盘中入场确认的数据底座）
=============================================
从本机 TQ (127.0.0.1:17709) 批量拉 30 分钟 K 线，落盘为 min30 缓存，
供 core/chan.py::min30_entry_check（30分MACD金叉+底分型）判定入场。

数据源：本机 TQ，与官方 tdx-connector 同源，不占官方 MCP 额度。
单位换算（与日K一致）：Volume 股 ÷100 = 手；Amount 万元 ×10000 = 元。
日期：Date=YYYYMMDD、Time=HHMMSS 分列 → date=YYYY-MM-DD、second=HHMMSS（字符串可排序）。

用法：
  python tools/fetch_min30.py                    # 默认: 核心池+备选池（含全部日K缓存标的），120根
  python tools/fetch_min30.py --count 240        # 指定根数
  python tools/fetch_min30.py --codes 002050,601328   # 指定代码
  python tools/fetch_min30.py --from-report      # 仅取当前报告第一节核心池+第六节备选池
"""
import os
import re
import sys
import json
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from data.tdx_client import save_kline_cache, load_kline_cache
from tools.incremental_update import tq_call, suffix_of


def _pct(rows: list) -> list:
    """按收盘价自算涨跌幅（百分数），不依赖 pct_change 字段避免单位歧义。"""
    for i, r in enumerate(rows):
        if i == 0:
            r["pct_change"] = 0.0
        else:
            prev = rows[i - 1]["close"]
            r["pct_change"] = round((r["close"] / prev - 1) * 100.0, 4) if prev else 0.0
    return rows


# A 股 30 分钟K的 8 个收线刻度；TQ 盘中会把「形成中/快照」行的时刻标成取数时钟
# （如 10:05、10:35），这类伪行一律丢弃，否则会污染 MACD/VOL5/分型，
# 且永远匹配不上 expected_bar="14:30"（2026-11-25/11-30 实证）。
M30_SECONDS = {"100000", "103000", "110000", "113000",
               "133000", "140000", "143000", "150000"}


def fetch_batch(symbols: list, count: int) -> dict:
    """一次拉多只30分钟K，返回 {symbol: rows}（已换算单位）。"""
    res = tq_call("get_market_data", {"stock_list": symbols, "count": count,
                                      "period": "30m"}, timeout=90)
    value = (res.get("result") or {}).get("Value", {})
    out = {}
    for sym in symbols:
        v = value.get(sym)
        if not isinstance(v, dict) or not v.get("Date"):
            continue
        n = len(v["Date"])
        times = v.get("Time") or ["000000"] * n
        rows = []
        for i in range(n):
            d = str(v["Date"][i]).strip()
            if len(d) == 8 and d.isdigit():
                d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            t = str(times[i]).strip().zfill(6)
            if t not in M30_SECONDS:
                continue
            try:
                rows.append({
                    "date": d,
                    "second": t,                       # 分钟级排序键 HHMMSS
                    "open": round(float(v["Open"][i]), 3),
                    "high": round(float(v["High"][i]), 3),
                    "low": round(float(v["Low"][i]), 3),
                    "close": round(float(v["Close"][i]), 3),
                    "volume": round(float(v["Volume"][i]) / 100.0, 2),   # 股→手
                    "amount": round(float(v["Amount"][i]) * 10000.0, 2), # 万元→元
                })
            except (ValueError, IndexError, TypeError):
                continue
        if rows:
            rows.sort(key=lambda r: (r["date"], r["second"]))
            out[sym] = _pct(rows)
    return out


def codes_from_report(path: str) -> list:
    """从报告正文提取核心池+第六节备选池的代码（6位数字，行首）。"""
    if not os.path.exists(path):
        return []
    text = open(path, "r", encoding="utf-8").read()
    core = text.split("## 六、")[0] if "## 六、" in text else text
    backup = text.split("## 六、", 1)[1].split("## 七、", 1)[0] if "## 七、" in text else ""
    codes = re.findall(r"^\|\s*(\d{6})\s*\|", core + "\n" + backup, re.M)
    return list(dict.fromkeys(codes))


def main():
    ap = argparse.ArgumentParser(description="30分钟K线批量补数（本机TQ，不占MCP额度）")
    ap.add_argument("--count", type=int, default=120, help="拉取根数（默认120≈15个交易日）")
    ap.add_argument("--batch", type=int, default=20, help="每批拉取只数（默认20）")
    ap.add_argument("--codes", default="", help="指定代码，逗号分隔")
    ap.add_argument("--from-report", action="store_true", help="仅取报告中的核心池+备选池")
    ap.add_argument("--from-screening", action="store_true",
                    help="取全市场筛选后的达标票（推荐，与三步法同口径）")
    ap.add_argument("--with-day", action="store_true",
                    help="同时补日K（默认只补30分钟K；日K缺口时用此选项）")
    args = ap.parse_args()

    if args.codes:
        codes = [c.strip().zfill(6) for c in args.codes.split(",") if c.strip()]
    elif args.from_screening:
        from strategy.screening import run_screening
        r = run_screening()
        codes = list(r.get("filtered_codes") or [])
        print(f"从全市场筛选读取达标票：{len(codes)}只" +
              (f"（{r.get('notes',[''])[0]}）" if r.get("notes") else ""))
    elif args.from_report:
        p = os.path.join(SCRIPTS, "reports", "report_latest.md")
        if not os.path.exists(p):
            import glob
            fs = sorted(glob.glob(os.path.join(SCRIPTS, "reports", "report_*.md")))
            p = fs[-1] if fs else ""
        codes = codes_from_report(p)
        print(f"从报告读取候选：{len(codes)}只（{os.path.basename(p)}）")
    else:
        import glob
        codes = sorted({os.path.basename(f).split("_")[1]
                        for f in glob.glob(os.path.join(SCRIPTS, "state", "data_cache", "A_*_day.json"))})

    if not codes:
        print("❌ 无候选代码")
        return
    print(f"待补 30分钟K：{len(codes)}只 × {args.count}根（本机TQ 127.0.0.1:17709）")

    # 可选：先补日K（复用 fetch_candidates 的批量逻辑，单位换算一致）
    if args.with_day:
        from tools.fetch_candidates import fetch_batch as fetch_day_batch
        import pandas as pd
        day_ok, short = 0, []
        for j in range(0, len(codes), args.batch):
            b = codes[j:j + args.batch]
            syms = [f"{c}.{suffix_of(c)}" for c in b]
            try:
                days = fetch_day_batch(syms, 400)
            except Exception as e:
                print(f"  日K批次 {j//args.batch+1} 失败：{type(e).__name__} {str(e)[:60]}")
                continue
            for c in b:
                rows = days.get(f"{c}.{suffix_of(c)}")
                if rows and len(rows) >= 120:
                    save_kline_cache(c, "day", pd.DataFrame(rows))
                    day_ok += 1
                elif rows and 30 <= len(rows) < 120:
                    # 次新股：上市不足120交易日，属正常，按实际根数落盘
                    save_kline_cache(c, "day", pd.DataFrame(rows))
                    day_ok += 1
                    short.append((c, len(rows)))
        print(f"日K补齐：{day_ok}/{len(codes)}只（400根，支持历史回放）"
              + (f"；次新股{len(short)}只：" + ",".join(f"{c}({n}根)" for c, n in short) if short else ""))

    ok = fail = 0
    for i in range(0, len(codes), args.batch):
        batch = codes[i:i + args.batch]
        symbols = [f"{c}.{suffix_of(c)}" for c in batch]
        try:
            got = fetch_batch(symbols, args.count)
        except Exception as e:
            print(f"  批次 {i//args.batch+1} 失败：{type(e).__name__} {str(e)[:80]}")
            fail += len(batch)
            continue
        for code in batch:
            sym = f"{code}.{suffix_of(code)}"
            rows = got.get(sym)
            if not rows or len(rows) < 30:
                print(f"  ✗ {code} 数据不足（{len(rows) if rows else 0}根）")
                fail += 1
                continue
            save_kline_cache(code, "min30", __import__("pandas").DataFrame(rows))
            ok += 1
        print(f"  批次 {i//args.batch+1}：成功{sum(1 for c in batch if len(load_kline_cache(c,'min30'))>=30)}/{len(batch)}")

    print(f"完成：成功 {ok} / 失败 {fail}")
    print("提示：盘中运行 python main.py intraday 做30分钟入场确认")


if __name__ == "__main__":
    main()
