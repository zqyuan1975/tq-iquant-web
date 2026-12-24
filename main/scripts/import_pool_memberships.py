"""导入股票池历史成分区间（幂等，可重复执行）。

用法：
    python scripts/import_pool_memberships.py --dir "C:\\path\\to\\out"
    python scripts/import_pool_memberships.py --file 000905_members.csv
    python scripts/import_pool_memberships.py --file x.csv --index-code 000905

CSV 至少包含 code + in_date；out_date 为空或 2099-12-31 视为开放区间；
quality 同时写入 note（兼容）与 quality 列，批次（CSV 文件名）写 import_batch，
供详情页与报告标注口径。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.db import SessionLocal  # noqa: E402
from core.services.pool_membership_import import (  # noqa: E402
    import_membership_csv,
    import_membership_dir,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="导入股票池历史成分区间")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dir", help="目录下所有 *_members.csv 批量导入")
    group.add_argument("--file", help="单个 CSV 文件")
    parser.add_argument("--index-code", help="CSV 无 index_code 列时指定指数代码")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        if args.dir:
            result = import_membership_dir(db, args.dir)
        else:
            result = [import_membership_csv(db, args.file, index_code=args.index_code)]
    finally:
        db.close()

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
