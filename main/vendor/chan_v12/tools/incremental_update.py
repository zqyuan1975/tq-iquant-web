"""
增量落盘工具 — 读缓存末日期，只拉增量合并，避免每次全量重拉
============================================================
数据源：本机通达信终端自带 tqcenter MCP（127.0.0.1:17709），
        与官方 tdx-connector 同通达信源，三源对账一致（2026-11-24 验证）。

关键：本机 TQ 数值单位与项目缓存不同，落盘前必须换算：
  Volume: TQ 股   ÷ 100  → 缓存 手
  Amount: TQ 万元 × 10000 → 缓存 元
若不换算会静默污染缓存（cache_guard 不校验数值单位）。

用法：
  python tools/incremental_update.py --pool watch          # 补齐/更新观察池10只
  python tools/incremental_update.py 601328                # 单只增量
  python tools/incremental_update.py --pool watch --full   # 强制全量(130根)重建
  python tools/incremental_update.py 601328 --count 20     # 指定增量拉取根数

增量逻辑：
  读现有缓存末日期 → 拉最近 N 根(默认15) → 只取 date > 末日期 → 合并去重排序
  → 重算 pct_change → cache_guard 校验通过才落盘；末日期已是最新则跳过(零数据拉取)。
"""
import os
import sys
import json
import argparse
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from data.tdx_client import CACHE_DIR, save_kline_cache, valid_ohlcv_row
from cache_guard import check_one, WATCH

TQ_URL = "http://127.0.0.1:17709/"
FULL_COUNT = 130          # 满足 wantNum>=120 的硬约束
INCR_COUNT = 15           # 默认增量拉取根数(约3周交易日，覆盖日常缺口)


def suffix_of(code: str) -> str:
    """A股代码 → TQ 后缀。已带 .SH/.SZ/.BJ 的符号原样返回（如指数 000001.SH）。"""
    s = str(code).strip()
    if "." in s:
        return s
    c = s.zfill(6)
    if c[0] in ("6", "9") or c.startswith("68"):
        return c + ".SH"
    if c[0] in ("0", "2", "3"):
        return c + ".SZ"
    if c[0] in ("4", "8"):
        return c + ".BJ"
    return c + ".SH"


def tq_call(method: str, params: dict, timeout: int = 30) -> dict:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params}).encode("utf-8")
    req = urllib.request.Request(TQ_URL, data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_kline(code: str, count: int) -> list:
    """从本机 TQ 拉日K，返回标准行 dict 列表（已换算单位）。"""
    sym = suffix_of(code)
    res = tq_call("get_market_data", {"stock_list": [sym], "count": count,
                                      "period": "1d"})
    v = (res.get("result") or {}).get("Value", {}).get(sym)
    if not isinstance(v, dict) or not v.get("Date"):
        return []
    n = len(v["Date"])
    rows = []
    for i in range(n):
        d = str(v["Date"][i]).strip()
        if len(d) == 8 and d.isdigit():
            d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        try:
            row = {
                "date": d,
                "second": 0,
                "open": round(float(v["Open"][i]), 3),
                "high": round(float(v["High"][i]), 3),
                "low": round(float(v["Low"][i]), 3),
                "close": round(float(v["Close"][i]), 3),
                "volume": round(float(v["Volume"][i]) / 100.0, 2),        # 股→手
                "amount": round(float(v["Amount"][i]) * 10000.0, 2),      # 万元→元
            }
            if valid_ohlcv_row(row):
                rows.append(row)
        except (ValueError, IndexError, TypeError):
            continue
    return rows


def recompute_pct(rows: list) -> list:
    prev = None
    for r in rows:
        r["pct_change"] = (None if prev is None or not prev
                           else round((r["close"] / prev - 1) * 100.0, 6))
        prev = r["close"]
    return rows


def load_rows(code: str, market: str = "A") -> list:
    p = os.path.join(CACHE_DIR, f"{market}_{str(code).zfill(6)}_day.json")
    if not os.path.exists(p):
        return []
    try:
        rows = json.load(open(p, encoding="utf-8")).get("rows") or []
        return [r for r in rows if isinstance(r, dict) and valid_ohlcv_row(r)]
    except Exception:
        return []


def update_one(code: str, full: bool = False, count: int = INCR_COUNT,
               market: str = "A", symbol: str = None) -> dict:
    code = str(code).zfill(6)
    old = load_rows(code, market=market)
    last_date = old[-1]["date"] if old else None
    need_full = full or len(old) < 60 or not old

    # 全量重建时取 max(130, count)：--full --count 400 可向前扩展历史到更早日期
    pull = max(FULL_COUNT, count) if need_full else count
    try:
        fresh = fetch_kline(symbol or code, pull)
    except Exception as e:
        return {"code": code, "ok": False, "msg": f"TQ拉取失败: {str(e)[:60]}"}
    if not fresh:
        return {"code": code, "ok": False, "msg": "TQ返回空"}

    if need_full:
        merged = fresh
        action = "全量重建"
    else:
        incoming = [r for r in fresh if r["date"] > last_date]
        if not incoming:
            return {"code": code, "ok": True, "msg": f"已是最新({last_date})，零拉取",
                    "added": 0, "total": len(old)}
        by_date = {r["date"]: r for r in old}
        for r in incoming:
            by_date[r["date"]] = r
        merged = [by_date[d] for d in sorted(by_date)]
        action = f"增量+{len(incoming)}"

    merged = recompute_pct(merged)
    # 校验：以合并后末日期为目标，四项硬约束全过才落盘（落盘前文件仍是旧的，故直检内存行）
    target = merged[-1]["date"]
    probs = _check_rows(code, merged, target)
    if probs:
        return {"code": code, "ok": False, "msg": f"校验失败未落盘: {'; '.join(probs)}"}

    import pandas as pd
    df = pd.DataFrame(merged)
    save_kline_cache(code, "day", df, market=market)
    return {"code": code, "ok": True, "msg": f"{action} → {len(merged)}根, 末{last_date}→{target}",
            "added": len(merged) - len(old), "total": len(merged)}


def _check_rows(code, rows, target):
    """对内存中的行做 cache_guard 等价校验（落盘前的闸门）。"""
    problems = []
    if len(rows) < 60:
        problems.append(f"行数 {len(rows)} < 60")
    if not rows:
        return problems or ["空数据"]
    invalid = [r for r in rows if not isinstance(r, dict) or not valid_ohlcv_row(r)]
    if invalid:
        problems.append(f"非法 OHLCV/amount {len(invalid)} 行")
    dates = [r["date"] for r in rows]
    if target and dates[-1] != target:
        problems.append(f"末行 {dates[-1]} ≠ 目标 {target}")
    if len(set(dates)) != len(dates):
        problems.append("存在重复日期")
    if dates != sorted(dates):
        problems.append("日期乱序")
    years = {d[:4] for d in dates[-60:]}
    if len(years) > 1:
        problems.append(f"近60行跨年 {sorted(years)}")
    return problems


def main():
    ap = argparse.ArgumentParser(description="增量更新K线缓存(本机TQ源)")
    ap.add_argument("codes", nargs="*", help="股票代码，可多个")
    ap.add_argument("--pool", choices=["watch"], help="使用 cache_guard 观察池")
    ap.add_argument("--index", action="store_true", help="更新上证指数(000001.SH→INDEX市场缓存)")
    ap.add_argument("--full", action="store_true", help="强制全量重建(默认130根；配合--count可向前扩展历史,如--full --count 400)")
    ap.add_argument("--count", type=int, default=INCR_COUNT, help=f"增量拉取根数(默认{INCR_COUNT})")
    args = ap.parse_args()

    if args.index:
        r = update_one("000001", full=args.full, count=args.count,
                       market="INDEX", symbol="000001.SH")
        flag = "OK " if r["ok"] else "ERR"
        print(f"=== 上证指数 INDEX_000001 ===")
        print(f"  [{flag}] 000001.SH: {r['msg']}")
        sys.exit(0 if r["ok"] else 1)

    codes = list(args.codes)
    if args.pool == "watch":
        codes += WATCH
    codes = list(dict.fromkeys(str(c).zfill(6) for c in codes))
    if not codes:
        print("用法: incremental_update.py <代码...> | --pool watch")
        sys.exit(1)

    print(f"=== 增量落盘 {len(codes)} 只 (本机TQ 17709，股→手/万元→元已换算) ===")
    ok = 0
    for c in codes:
        r = update_one(c, full=args.full, count=args.count)
        flag = "OK " if r["ok"] else "ERR"
        print(f"  [{flag}] {c}: {r['msg']}")
        ok += int(r["ok"])
    print(f"完成: {ok}/{len(codes)} 成功")
    sys.exit(0 if ok == len(codes) else 1)


if __name__ == "__main__":
    main()
