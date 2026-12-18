"""导出业务种子（只读源库）：组合策略 + 已完成回测及关联明细。

用法（仓库根）：
  main\\.venv\\Scripts\\python.exe main\\tools\\export_business_seed.py
默认源 main/data/dev.db，输出 dist/business_seed/business_seed.sqlite3.gz 与
同名 .manifest.json。源库以 mode=ro 打开，导出不写生产库。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "main"))

from core.business.seed_export import export_business_seed, write_manifest  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="导出业务种子（组合策略+回测结果）")
    parser.add_argument("--source", default=str(REPO / "main" / "data" / "dev.db"))
    parser.add_argument("--out", default=str(
        REPO / "dist" / "business_seed" / "business_seed.sqlite3.gz"))
    parser.add_argument("--keep-raw", action="store_true")
    args = parser.parse_args()
    stats = export_business_seed(Path(args.source), Path(args.out), keep_raw=args.keep_raw)
    manifest = Path(args.out).with_suffix(".manifest.json")
    write_manifest(stats, manifest)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
