#!/usr/bin/env python3
"""
导出 Python 引擎信号 -> 通达信自定义序列数据(SIGNALS_USER)格式。

用途：
  通达信公式语言无法复现 find_bi/find_zhongshu 迭代笔+中枢算法,
  买点(一/二/类二/三买、一卖/二卖)无法在公式里精确算。
  本脚本用 Python 引擎逐日回放算出真实信号, 导出成通达信自定义序列数据,
  再用 SIGNALS_USER(数据号, TYPE) 在通达信公式里读取显示, 实现"所见即复盘"。

数据格式(通达信"序列(日期,数值)"约定):
  市场号|股票代码|YYYYMMDD|数值
  市场号: 0=深市, 1=沪市, 2=北交所
  数值: 买点编码(见下), 供 SIGNALS_USER 读取; 无信号=0

买点编码(可在 --scheme all/chan/buy 切换):
  0=无  1=一买  2=二买  3=类二买  4=三买  -1=一卖  -2=二卖
  同日多信号时按优先级: 二买>类二买>一买>三买>一卖>二卖(与引擎 _pick_best 一致)

用法:
  # 1) 全市场最新一日信号(快, 每票算最新一根) -> 当日导入
  python tools/export_tdx_userdata.py --mode latest --codes-file tool-results/all200.txt \
      --out tool-results/tdx_signals_latest.txt --data-id 8

  # 2) 指定票逐日回放历史(每根K线都算, 慢; 用于历史复核)
  python tools/export_tdx_userdata.py --mode history --codes 601328,600027 \
      --days 60 --out tool-results/tdx_signals_hist.txt --data-id 8

  # 3) 暗盘快线/慢线(需外部暗盘数据源 csv: code,date,value) -> 直接格式化导出
  python tools/export_tdx_userdata.py --mode custom --csv tool-results/darkpool.csv \
      --value-col dark_fast --out tool-results/tdx_dark_fast.txt --data-id 9

导入(通达信端):
  键盘精灵输入 .901 -> 自定义数据管理器 -> 新建 -> 属性选"序列(日期,数值)"
  -> 数据号填 --data-id 指定的号 -> 修改数据 -> 导入 -> 选覆盖 -> 选本脚本输出txt -> 关闭
  公式引用:  X:=SIGNALS_USER(8,0);  {0=不做平滑, 1=沿用上周期, 2=无数据补0}
"""
import argparse
import csv
import os
import sys
import time
from typing import Dict, List, Optional

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from data.tdx_client import load_kline_cache  # noqa: E402

# ---- 买点编码 ----
BUY_CODE = {
    "buy_1": 1, "buy_2": 2, "buy_2class": 3, "buy_3": 4,
    "sell_1": -1, "sell_2": -2,
}
# 同日优先级: 二买 > 类二买 > 一买 > 三买 > 一卖 > 二卖
PRIORITY = ["buy_2", "buy_2class", "buy_1", "buy_3", "sell_1", "sell_2"]


def market_of(code: str) -> int:
    """通达信市场号: 0深 1沪 2北交所"""
    c = str(code).zfill(6)
    if c.startswith(("60", "68", "51", "58")):
        return 1
    if c.startswith(("8", "4", "92")):
        return 2
    return 0


def fmt_date(d) -> str:
    return str(d).replace("-", "").replace("/", "")[:8]


def detect_signals(df, depth: int = 0) -> int:
    """对给定日K DataFrame 取最后一根做缠论买点分类, 返回编码(0=无)。

    depth=0: 用全量df; depth>0: 只回滚 depth 根(但中枢需完整历史, 故仍用全量)。
    """
    from core.chan import find_bi, find_zhongshu, classify_buy_points
    from core.indicators import macd, macd_bottom_divergence, macd_top_divergence

    if df is None or len(df) < 60:
        return 0
    m = macd(df["close"])
    bi = find_bi(df)
    zs = find_zhongshu(bi)
    div = {
        "bottom": macd_bottom_divergence(df["close"], m),
        "top": macd_top_divergence(df["close"], m),
    }
    bp = classify_buy_points(df, bi, zs, m, div)
    for k in PRIORITY:
        v = bp.get(k)
        if isinstance(v, dict) and v.get("detected"):
            return BUY_CODE[k]
    return 0


def mode_latest(codes: List[str], scheme: str) -> List[tuple]:
    """每只票算最新一根信号(快)"""
    rows = []
    for code in codes:
        code = str(code).zfill(6)
        df = load_kline_cache(code, "day")
        code_val = detect_signals(df)
        if scheme == "buy" and code_val < 0:
            code_val = 0
        if scheme == "chan" and code_val in (0,):
            continue
        if df is not None and len(df):
            rows.append((market_of(code), code, fmt_date(df["date"].iloc[-1]), code_val))
    return rows


def mode_history(codes: List[str], days: int, scheme: str) -> List[tuple]:
    """逐日回放: 每根K线截断后重算(慢, 每票约0.05秒/根)"""
    rows = []
    for code in codes:
        code = str(code).zfill(6)
        df = load_kline_cache(code, "day")
        if df is None or len(df) < 60:
            continue
        start = max(60, len(df) - days)
        for t in range(start, len(df)):
            sub = df.iloc[: t + 1]
            v = detect_signals(sub)
            if scheme == "buy" and v < 0:
                v = 0
            rows.append((market_of(code), code, fmt_date(sub["date"].iloc[t]), v))
    # 按日期排序是通达信导入要求
    rows.sort(key=lambda x: (x[1], x[2]))
    return rows


def mode_custom(csv_path: str, value_col: str, date_col: str, code_col: str) -> List[tuple]:
    """从外部 csv 读 code,date,value 直接格式化(暗盘快/慢线等)"""
    rows = []
    with open(csv_path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            code = str(r[code_col]).zfill(6)
            rows.append((market_of(code), code, fmt_date(r[date_col]), r[value_col]))
    rows.sort(key=lambda x: (x[1], x[2]))
    return rows


def write_txt(rows: List[tuple], out_path: str, nonzero_only: bool = False) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    n = 0
    with open(out_path, "w", encoding="utf-8") as f:
        for mkt, code, date, val in rows:
            if nonzero_only and (val == 0 or val == "0"):
                continue
            f.write(f"{mkt}|{code}|{date}|{val}\n")
            n += 1
    return n


def load_codes(args) -> List[str]:
    if args.codes:
        return [c.strip() for c in args.codes.split(",") if c.strip()]
    if args.codes_file and os.path.exists(args.codes_file):
        # 兼容两种格式: 每行一个代码 / 单行逗号分隔(如 all200.txt)
        codes = []
        with open(args.codes_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                for part in line.replace("，", ",").split(","):
                    part = part.strip()
                    if part:
                        codes.append(part.zfill(6))
        return codes
    # 默认: 所有日K缓存标的
    from main import _load_all_day_caches
    return list(_load_all_day_caches().keys())


def main():
    ap = argparse.ArgumentParser(description="导出 Python 信号 -> 通达信自定义序列数据")
    ap.add_argument("--mode", choices=["latest", "history", "custom"], default="latest")
    ap.add_argument("--codes", help="逗号分隔代码, 如 601328,600027")
    ap.add_argument("--codes-file", help="每行一个代码的文件")
    ap.add_argument("--days", type=int, default=60, help="history 模式回放天数")
    ap.add_argument("--scheme", choices=["all", "buy", "chan"], default="all",
                    help="all=买卖全保留, buy=只要买点, chan=只输出有信号")
    ap.add_argument("--csv", help="custom 模式输入csv路径")
    ap.add_argument("--value-col", default="value", help="custom 模式数值列")
    ap.add_argument("--date-col", default="date", help="custom 模式日期列")
    ap.add_argument("--code-col", default="code", help="custom 模式代码列")
    ap.add_argument("--out", required=True, help="输出txt路径")
    ap.add_argument("--data-id", type=int, default=8, help="通达信自定义数据号(公式里 SIGNALS_USER 用)")
    ap.add_argument("--nonzero-only", action="store_true", help="只输出非0信号(买点序列推荐)")
    args = ap.parse_args()

    t0 = time.time()
    if args.mode == "latest":
        codes = load_codes(args)
        rows = mode_latest(codes, args.scheme)
    elif args.mode == "history":
        codes = load_codes(args)
        rows = mode_history(codes, args.days, args.scheme)
    else:
        if not args.csv:
            ap.error("custom 模式需 --csv")
        rows = mode_custom(args.csv, args.value_col, args.date_col, args.code_col)

    n = write_txt(rows, args.out, args.nonzero_only)
    print(f"[OK] 写出 {n} 行 -> {args.out}")
    print(f"     数据号={args.data_id}  公式引用: SIGNALS_USER({args.data_id},0)")
    print(f"     耗时 {round(time.time()-t0,1)}s  编码: 0无 1一买 2二买 3类二买 4三买 -1一卖 -2二卖")


if __name__ == "__main__":
    main()
