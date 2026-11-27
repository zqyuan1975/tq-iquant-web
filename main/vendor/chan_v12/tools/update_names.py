"""
股票名称映射落盘工具 — 一次拉全市场代码→名称，供报告显示名称用
================================================================
数据源：本机通达信终端 tqcenter MCP（127.0.0.1:17709）的 get_stock_list(list_type=1)，
        一次返回全市场约 5500+ 只 {Code, Name}，同源通达信，不占官方 MCP 调用额度。

为什么需要：报告 name_map 原本只从选股池缓存(screener)与逐只行情缓存(quote)取名称，
        两者缺失时全部回退成代码显示。本工具落一份全市场名称表作为稳定兜底源，
        一次性生成后长期复用，新股可在增量更新时顺带刷新。

用法：
  python tools/update_names.py              # 拉全市场名称 → state/name_map.json
  python tools/update_names.py --force      # 强制刷新（默认已有且当天生成则跳过）

落盘格式：state/name_map.json
  {"saved_at": "...", "source": "tqcenter get_stock_list", "count": 5584,
   "names": {"600519": "贵州茅台", "000001": "平安银行", ...}}
  key 为 6 位纯数字代码（去掉 .SH/.SZ 后缀），与报告中的 code 直接对齐。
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

TQ_URL = "http://127.0.0.1:17709/"
STATE_DIR = os.path.join(SCRIPTS, "state")
NAME_MAP_PATH = os.path.join(STATE_DIR, "name_map.json")


def fetch_all_names() -> dict:
    """从本机 TQ 拉全市场 {6位代码: 名称}。"""
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "get_stock_list",
        "params": {"market": "5", "list_type": 1},
    }
    req = urllib.request.Request(
        TQ_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if "error" in data:
        raise RuntimeError(f"TQ 返回错误: {data['error']}")
    rows = (data.get("result") or {}).get("Value") or []
    names = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("Code", "")).strip()
        name = str(r.get("Name", "")).strip()
        if not code or not name:
            continue
        pure = code.split(".")[0]           # 000001.SZ → 000001
        names[pure] = name
    if not names:
        raise RuntimeError("TQ 返回空名称表")
    return names


def main():
    ap = argparse.ArgumentParser(description="拉取全市场股票名称映射并落盘")
    ap.add_argument("--force", action="store_true", help="强制刷新（默认当天已生成则跳过）")
    args = ap.parse_args()

    if os.path.exists(NAME_MAP_PATH) and not args.force:
        try:
            old = json.load(open(NAME_MAP_PATH, encoding="utf-8"))
            saved = old.get("saved_at", "")[:10]
            if saved == datetime.now().strftime("%Y-%m-%d"):
                print(f"名称表已是当天生成（{old.get('count')} 只），跳过。加 --force 强制刷新。")
                return
        except Exception:
            pass

    print("从本机通达信拉取全市场名称表...")
    names = fetch_all_names()
    os.makedirs(STATE_DIR, exist_ok=True)
    payload = {
        "saved_at": datetime.now().isoformat(),
        "source": "tqcenter get_stock_list(list_type=1) @127.0.0.1:17709",
        "count": len(names),
        "names": names,
    }
    with open(NAME_MAP_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"✅ 名称表已落盘：{NAME_MAP_PATH}（{len(names)} 只）")
    for c in ("601328", "600027", "600406", "002194"):
        print(f"   {c} → {names.get(c, '(未找到)')}")


if __name__ == "__main__":
    main()
