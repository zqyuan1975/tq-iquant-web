"""用 tushare 拉取指数历史成分，生成导入器可读的 CSV。

前置条件：tushare 账号具备 ``index_member`` 权限（2000 积分）。脚本只生成 CSV，
不直接写库；核对后可用 ``scripts/import_pool_memberships.py --dir <输出目录>`` 导入。

用法（token 只从环境变量读取，不落盘）：
    PowerShell:  $env:TUSHARE_TOKEN="xxx"; python scripts/fetch_index_members_tushare.py --out "D:\\tmp\\members"
    bash:        TUSHARE_TOKEN=xxx python scripts/fetch_index_members_tushare.py --out /tmp/members

输出：每个指数一个 ``{code}_members.csv``，列与既有导入文件一致：
    index_code,pool_name,code,name,in_date,out_date,source,quality
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

API_URL = "https://api.tushare.pro"
INDICES = [
    "000016.SH", "000300.SH", "000688.SH", "000698.SH", "000852.SH",
    "000905.SH", "000906.SH", "000510.SH", "000922.SH", "000926.SH",
    "399370.SZ", "399371.SZ", "399372.SZ", "399373.SZ", "399374.SZ",
    "399375.SZ", "399376.SZ", "399377.SZ", "399673.SZ",
]
POOL_NAMES = {
    "000016": "上证50", "000300": "沪深300", "000510": "中证A500",
    "000688": "科创50", "000698": "科创200", "000852": "中证1000",
    "000905": "中证500", "000906": "中证800", "000922": "中证红利",
    "000926": "中证300价值", "399370": "国证1000", "399371": "国证2000",
    "399372": "国证大盘", "399373": "国证中盘", "399374": "国证小盘",
    "399375": "国证成长", "399376": "国证价值", "399377": "国证红利",
    "399673": "创业板50",
}


def call(api: str, token: str, params: dict, fields: str = "") -> tuple[list, list]:
    payload = {"api_name": api, "token": token, "params": params, "fields": fields}
    req = urllib.request.Request(
        API_URL, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read())
    if body.get("code") != 0:
        raise RuntimeError(f"{api} 调用失败 [{body.get('code')}] {body.get('msg')}")
    data = body.get("data") or {}
    return data.get("fields") or [], data.get("items") or []


def _cell(item: list, pos: dict, key: str) -> str:
    idx = pos.get(key)
    return str(item[idx] or "").strip() if idx is not None else ""


def fetch_members(token: str, index_code: str) -> list[dict]:
    """index_member 直接给出 con_code + in_date/out_date（含调出日）。"""
    fields, items = call("index_member", token, {"index_code": index_code})
    pos = {name: i for i, name in enumerate(fields)}
    rows = []
    for item in items:
        code = _cell(item, pos, "con_code")
        if not code:
            continue
        rows.append({
            "code": code,
            "in_date": _cell(item, pos, "in_date"),
            "out_date": _cell(item, pos, "out_date"),
        })
    return rows


def write_csv(out_dir: Path, index_code: str, rows: list[dict]) -> Path:
    code = index_code.split(".")[0]
    path = out_dir / f"{code}_members.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "index_code", "pool_name", "code", "name",
            "in_date", "out_date", "source", "quality"])
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "index_code": code,
                "pool_name": POOL_NAMES.get(code, ""),
                "code": row["code"],
                "name": "",
                "in_date": row["in_date"],
                "out_date": row["out_date"],
                "source": "tushare index_member",
                # 有调出日才算完整区间；调出日为空表示仍在池内
                "quality": "pit_complete",
            })
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="用 tushare 拉取指数历史成分并生成 CSV")
    parser.add_argument("--out", required=True, help="输出目录")
    parser.add_argument("--index", action="append", help="只拉指定指数（可重复），默认全部")
    parser.add_argument("--sleep", type=float, default=0.4, help="每次调用间隔秒数")
    args = parser.parse_args()

    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if not token:
        print("错误：请先设置环境变量 TUSHARE_TOKEN", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    indices = args.index or INDICES

    failed = []
    for index_code in indices:
        try:
            rows = fetch_members(token, index_code)
            path = write_csv(out_dir, index_code, rows)
            print(f"{index_code} 写入 {len(rows)} 行 → {path}")
        except Exception as exc:  # noqa: BLE001 — 逐指数容错，最后汇总
            failed.append((index_code, str(exc)))
            print(f"{index_code} 失败：{exc}", file=sys.stderr)
        time.sleep(max(0.0, args.sleep))

    if failed:
        print("\n失败汇总：", file=sys.stderr)
        for code, msg in failed:
            print(f"  {code}: {msg}", file=sys.stderr)
        if all("40203" in msg for _, msg in failed):
            print("\n提示：40203 表示账号无 index_member 权限（需 2000 积分）。\n"
                  "可改用其他渠道导出含 in_date/out_date 的 CSV，再用 "
                  "scripts/import_pool_memberships.py 导入。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
