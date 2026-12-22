"""从本地 stock_pool_snapshots 导出内置权重快照 parquet（消除桌面外部依赖）。

导出目标：``main/core/resources/index_weight_all.parquet``，随项目源码与打包
分发，供 ``snapshot_pool_refresh.find_weight_parquet`` 默认读取。

列格式与既有桌面权重文件一致：index_code / trade_date / con_code。
仅导出 3 个无免费 TQ 指数块的快照池（930955.CSI / 000824.CSI / 000925.CSI）。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import polars as pl

MAIN = Path(__file__).resolve().parent.parent
DEST = MAIN / "core" / "resources" / "index_weight_all.parquet"
DB = MAIN / "data" / "dev.db"

SNAPSHOT_POOLS = [
    ("930955", "930955.CSI"),
    ("000824", "000824.CSI"),
    ("000925", "000925.CSI"),
]


def export(db_path: Path = DB, dest: Path = DEST) -> dict:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = []
    info = {}
    for code, dataset in SNAPSHOT_POOLS:
        hit = con.execute(
            "SELECT s.snapshot_date, s.stock_codes FROM stock_pool_snapshots s "
            "JOIN stock_pools p ON p.id = s.pool_id "
            "WHERE p.code = ? ORDER BY s.snapshot_date DESC LIMIT 1",
            (code,),
        ).fetchone()
        if not hit:
            raise RuntimeError(f"本地库缺少 {code} 的月末快照，无法导出内置权重文件")
        day, raw = hit
        payload = json.loads(raw) if isinstance(raw, str) and raw.startswith("[") else raw
        codes = sorted({str(item["stock_code"]).strip() for item in payload})
        day_key = str(day).replace("-", "")
        for c in codes:
            rows.append({"index_code": dataset, "trade_date": day_key, "con_code": c})
        info[dataset] = {"date": day_key, "count": len(codes)}
    con.close()
    dest.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, schema={"index_code": pl.Utf8, "trade_date": pl.Utf8,
                               "con_code": pl.Utf8}).write_parquet(dest)
    return {"path": str(dest), "total_rows": len(rows), "pools": info}


if __name__ == "__main__":
    print(json.dumps(export(), ensure_ascii=False, indent=2))
