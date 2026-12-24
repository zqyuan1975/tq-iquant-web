"""导入股票池历史成分区间（幂等，可重复执行）。

用法：
    python scripts/import_pool_memberships.py --dir "C:\\path\\to\\out"
    python scripts/import_pool_memberships.py --file 000905_members.csv
    python scripts/import_pool_memberships.py --file x.csv --index-code 000905
    python scripts/import_pool_memberships.py --dir out --replace-snapshot

CSV 至少包含 code + in_date；out_date 为空或 2099-12-31 视为开放区间；
quality 同时写入 note（兼容）与 quality 列，批次（CSV 文件名）写 import_batch，
供详情页与报告标注口径。

行数校验（2026-12-25）：按 (index_code, in_date) 期次统计去重行数，低于名义
成分数×95% 或高于×105%（``pool_member_guard`` 可配）→ 整期拒绝并在输出
``rejected_periods`` 里给出期次/行数/原因；被拒绝的期次不写库。

``--replace-snapshot``（默认关闭）：仅删除该池的 ``index_snapshot``/``index_sync``
增量行（避免历史区间与快照段重叠），**不会删** ``manual`` / ``backfill`` /
``index_history`` 行；不给该开关时增量行原样保留。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.db import SessionLocal  # noqa: E402
from core.services.index_pool_service import ensure_index_pools  # noqa: E402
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
    parser.add_argument(
        "--replace-snapshot", action="store_true",
        help="先删除该池的 index_snapshot/index_sync 增量行（默认不删；"
             "不删 manual/backfill/index_history 行）")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        # 先回填名义成分数（只写池元数据）：没有该列值就无法做逐期行数校验
        ensure_index_pools(db)
        if args.dir:
            result = import_membership_dir(
                db, args.dir, replace_snapshot=args.replace_snapshot)
        else:
            result = [import_membership_csv(
                db, args.file, index_code=args.index_code,
                replace_snapshot=args.replace_snapshot)]
    finally:
        db.close()

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
