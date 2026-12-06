# -*- coding: utf-8 -*-
"""
cache_guard.py — 缓存健康检查（锁定通达信后的强制前置步骤）
每次复盘前必跑：python cache_guard.py [目标日期 YYYY-MM-DD]

检查项（任一不通过即报错，禁止继续分析）：
  1. 行数 >= 60（引擎算笔/中枢的最低要求）
  2. 末行日期 == 目标日期
  3. 无重复日期、无乱序
  4. 无 2025 年及更早的"串年"数据混入（westock 历史故障特征）

用法：
  python cache_guard.py                    # 只扫持仓与观察池
  python cache_guard.py 2026-11-19         # 指定目标日期
  python cache_guard.py 2026-11-19 --all   # 全市场扫描（慢，约 20 秒）
"""
import json
import os
import sys

from data.tdx_client import valid_ohlcv_row

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "data_cache")
# 持仓 + 常备观察，默认只扫这些
WATCH = ["600406", "601328", "600380", "600901", "600027",
         "603606", "002270", "603225", "600995", "002194"]


def check_one(code, target=None):
    p = os.path.join(CACHE, f"A_{code}_day.json")
    if not os.path.exists(p):
        return ["文件不存在"]
    try:
        rows = json.load(open(p, encoding="utf-8")).get("rows") or []
    except Exception as e:
        return [f"JSON 损坏: {str(e)[:40]}"]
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
        problems.append(f"近 60 行跨年: {sorted(years)}（疑似串年数据）")
    return problems


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    target = args[0] if args else None
    codes = WATCH
    if "--all" in sys.argv:
        codes = [f[2:-9] for f in os.listdir(CACHE)
                 if f.startswith("A_") and f.endswith("_day.json")]
    bad = 0
    for c in codes:
        probs = check_one(c, target)
        if probs:
            bad += 1
            print(f"❌ {c}: {'; '.join(probs)}")
    print(f"\n检查 {len(codes)} 只，异常 {bad} 只" + ("（禁止继续分析，先修复）" if bad else "（通过）"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
