# -*- coding: utf-8 -*-
"""
tdx_result_import.py — 从 tool-results 渲染文件解析 TDX 日线结果并落缓存
==========================================================================
v1.2 数据层（TDX 唯一入口）。两种模式：

【追加模式 add】（默认，推荐）
  原缓存已有到 T-1 的完整历史，只需从 TDX 结果提取目标日(11-19)那一根，
  追加进去。wantNum=3 即可（返回极小），完整保留历史，杜绝 5 根覆盖 250 根事故。
  用法: python tdx_result_import.py --mode add --target 2026-11-19

【重建模式 rebuild】
  缓存缺失/损坏时（如 600406 被隔离），用 TDX 完整 120 根重建，剔除未收盘根。
  用法: python tdx_result_import.py --mode rebuild --target 2026-11-19 --only 600406

准入闸门：
  - 剔除 date > target 的未收盘根（如 11-20 盘中）
  - 重建模式根数 < 60 一律跳过；追加模式必须能找到 target 那一根
  - 指数白名单判定市场，避免 000001 上证/平安银行混淆
"""
import os, sys, json, glob, argparse
from json.decoder import JSONDecoder

SK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # scripts/
CACHE = os.path.join(SK, "state", "data_cache")
TR = os.environ.get("TDX_TOOL_RESULTS", "")  # 需指定 tool-results 目录
sys.path.insert(0, SK)
from data.tdx_client import kline_to_df, save_kline_cache

MIN_BARS = 60
INDEX_CODES = {"000001", "399001", "399006", "000688", "000852",
               "000300", "399905", "399852", "000016", "000905"}
dec = JSONDecoder()


def unwrap_content(text: str) -> str:
    s = text.lstrip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and isinstance(obj.get("content"), str):
                return obj["content"]
        except Exception:
            pass
    return text


def extract_kline_json(content: str):
    pos = content.find("详细K线数据")
    seg = content[pos:] if pos >= 0 else content
    start = 0
    while True:
        b = seg.find("{", start)
        if b < 0:
            return None
        try:
            obj, _ = dec.raw_decode(seg[b:])
            if isinstance(obj, dict) and "Rows" in obj and "Code" in obj:
                return obj
        except Exception:
            pass
        start = b + 1


def collect(target_compact: str, only=None):
    """扫描 tool-results，按 Code 聚合最近的日线结果。"""
    if not TR or not os.path.isdir(TR):
        raise SystemExit("未找到 tool-results 目录：请设置环境变量 TDX_TOOL_RESULTS=<会话tool-results路径>，"
                         "或直接在对话中读数走追加脚本（见 README）。")
    results = {}
    for f in sorted(glob.glob(TR + "/*.txt")):
        content = unwrap_content(open(f, encoding="utf-8", errors="ignore").read())
        if "详细K线数据" not in content:
            continue
        obj = extract_kline_json(content)
        if not obj or str(obj.get("Period")) != "4":
            continue
        code = str(obj.get("Code", "")).zfill(6)
        rows = obj.get("Rows", [])
        if not code or not rows or (only and code != only):
            continue
        # 保留目标日及之前（剔除未收盘）
        kept = [r for r in rows if str(r.get("Data", "")) <= target_compact]
        market = "INDEX" if code in INDEX_CODES else "A"
        cand = (f, len(rows), kept, market)
        prev = results.get(code)
        # 取"含目标日且保留根数最多"的候选
        score = (1 if kept and kept[-1]["Data"] == target_compact else 0, len(kept))
        pscore = (1 if prev and prev[2] and prev[2][-1]["Data"] == target_compact else 0,
                  len(prev[2]) if prev else 0)
        if prev is None or score > pscore:
            results[code] = cand
    return results


def std_row(r, prev_close=None):
    """TDX 原始行 -> 缓存标准行（date 用 YYYY-MM-DD）。"""
    d = str(r["Data"])
    d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
    close = float(r["Close"])
    pct = round((close / prev_close - 1) * 100, 4) if prev_close else 0.0
    return {"date": d, "open": float(r["Open"]), "high": float(r["High"]),
            "low": float(r["Low"]), "close": close,
            "volume": float(r["Volume"]), "amount": float(r["Amount"]),
            "pct_change": pct}


def run(target: str, mode: str, only=None, dry=False):
    tc = target.replace("-", "")
    res = collect(tc, only)
    print(f"模式={mode} 目标={target} 扫描到 {len(res)} 个标的\n")
    print(f"{'代码':<8}{'市场':<6}{'TDX根':>6}{'末行':>12}  操作")
    ok = 0
    for code in sorted(res):
        f, nraw, kept, market = res[code]
        last = kept[-1]["Data"] if kept else "EMPTY"
        prefix = "INDEX" if market == "INDEX" else "A"
        path = os.path.join(CACHE, f"{prefix}_{code}_day.json")
        if not kept or last != tc:
            print(f"{code:<8}{market:<6}{nraw:>6}{last:>12}  跳过(无目标日数据)")
            continue
        if mode == "add":
            # 读原缓存，追加目标日一根
            if not os.path.exists(path):
                print(f"{code:<8}{market:<6}{nraw:>6}{last:>12}  跳过(原缓存不存在，请用rebuild)")
                continue
            payload = json.load(open(path, encoding="utf-8"))
            rows = payload.get("rows", [])
            dates = [r["date"] for r in rows]
            target_dash = f"{tc[:4]}-{tc[4:6]}-{tc[6:]}"
            if target_dash in dates:
                print(f"{code:<8}{market:<6}{nraw:>6}{last:>12}  已存在(覆盖该根)")
                rows = [r for r in rows if r["date"] != target_dash]
            prev_close = float(rows[-1]["close"]) if rows else None
            rows.append(std_row(kept[-1], prev_close))
            rows.sort(key=lambda r: r["date"])
            payload["rows"] = rows
            action = f"追加1根 -> {len(rows)}根"
        else:  # rebuild
            if len(kept) < MIN_BARS:
                print(f"{code:<8}{market:<6}{nraw:>6}{last:>12}  跳过(<{MIN_BARS}根，禁止落盘)")
                continue
            df = kline_to_df({"Rows": kept})
            payload = {"code": code, "period": "day", "rows": df.to_dict("records")}
            action = f"重建 -> {len(df)}根"
        print(f"{code:<8}{market:<6}{nraw:>6}{last:>12}  {action}")
        if not dry:
            with open(path, "w", encoding="utf-8") as fo:
                json.dump(payload, fo, ensure_ascii=False)
            ok += 1
    print(f"\n处理 {len(res)} 个标的，写入 {ok} 个" + ("（dry-run，未写盘）" if dry else ""))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["add", "rebuild"], default="add")
    ap.add_argument("--target", default="2026-11-19")
    ap.add_argument("--only", default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    run(a.target, a.mode, a.only, a.dry_run)
