"""
MCP 结果导入工具 — 将通达信 MCP 返回文件转换为标准缓存
========================================================
用途：AI 会话中调用 tdx_kline / tdx_quotes / tdx_screener 后，
      结果会以文件形式保存到 tool-results 目录。本脚本将其解析为
      项目标准缓存（state/data_cache/*.json），供分析引擎读取。

用法：
  python tools/import_mcp.py --file <MCP结果文件> --code 600519 --period day
  python tools/import_mcp.py --file <screener结果文件> --type screener --tag default
"""
import os
import sys
import json
import re
import argparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data.tdx_client import (
    kline_to_df, save_kline_cache, screener_to_df, save_screener_cache,
    quote_to_dict, save_quote_cache,
)

PERIOD_MAP = {
    "day": "4", "week": "5", "min30": "2", "min5": "0", "min15": "1",
    "min60": "3", "month": "6",
}
PERIOD_REV = {"4": "day", "5": "week", "2": "min30", "0": "min5", "1": "min15", "3": "min60", "6": "month"}


def extract_json(text: str) -> dict:
    """从 MCP 结果文本中提取第一个完整 JSON 对象。

    官方 tdx-connector 的落盘文件在数据 JSON 之后还附带 MCP App 候选元数据
    （presentationContextId / dataCard 等），用「第一个 { 到最后一个 }」会把
    多段 JSON 一起吞入导致 Extra data 报错。改用 raw_decode 只取第一个完整对象。
    """
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        start = text.find("{", pos)
        if start == -1:
            break
        try:
            obj, _ = decoder.raw_decode(text[start:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        pos = start + 1
    raise ValueError("未找到 JSON 数据")


def import_kline_file(path: str, code: str, period_key: str, market: str = "A") -> str:
    """导入K线结果文件"""
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    raw = extract_json(text)
    df = kline_to_df(raw)
    if df.empty:
        print(f"⚠️ {code} {period_key}: 解析后无数据")
        return ""
    p = save_kline_cache(code, period_key, df, market=market)
    print(f"✅ {code} {period_key}: {len(df)}根K线 → {p}")
    return p


def import_screener_file(path: str, tag: str = "default") -> str:
    """导入选股结果文件"""
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    raw = extract_json(text)
    df = screener_to_df(raw)
    if df.empty:
        print(f"⚠️ screener: 解析后无数据")
        return ""
    p = save_screener_cache("imported", df, tag=tag)
    print(f"✅ screener: {len(df)}条结果 → {p}")
    return p


def import_quote_file(path: str, code: str) -> str:
    """导入行情文件"""
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    raw = extract_json(text)
    q = quote_to_dict(raw)
    if not q:
        print(f"⚠️ {code}: 行情解析为空")
        return ""
    p = save_quote_cache(code, q)
    print(f"✅ {code} 行情: 现价{q.get('price')} 市值{q.get('total_mv',0)/1e8:.0f}亿 → {p}")
    return p


def main():
    parser = argparse.ArgumentParser(description="导入MCP结果文件为缓存")
    parser.add_argument("--file", required=True, help="MCP结果文件路径")
    parser.add_argument("--type", default="kline", choices=["kline", "screener", "quote"], help="数据类型")
    parser.add_argument("--code", default="", help="股票代码")
    parser.add_argument("--period", default="day", choices=list(PERIOD_MAP.keys()), help="K线周期")
    parser.add_argument("--tag", default="default", help="screener缓存标签")
    parser.add_argument("--market", default="A", help="市场标识(缓存文件名用)")
    args = parser.parse_args()

    if args.type == "kline":
        if not args.code:
            print("❌ kline类型需要 --code")
            sys.exit(1)
        import_kline_file(args.file, str(args.code).zfill(6), args.period, args.market)
    elif args.type == "screener":
        import_screener_file(args.file, args.tag)
    elif args.type == "quote":
        if not args.code:
            print("❌ quote类型需要 --code")
            sys.exit(1)
        import_quote_file(args.file, str(args.code).zfill(6))


if __name__ == "__main__":
    main()
