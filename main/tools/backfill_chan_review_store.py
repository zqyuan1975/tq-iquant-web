"""把历史复盘报告与磁盘信号缓存回灌到结果库（2026-12-19 阶段 1）。

用法（仓库根目录执行）：
    main/.venv/Scripts/python.exe main/tools/backfill_chan_review_store.py
    main/.venv/Scripts/python.exe main/tools/backfill_chan_review_store.py --dry-run

口径说明：
* 报告按日期单文件归档，没有档位标记 —— 一律按**当前档位**回灌；
* 信号缓存按 key 里的档位标签过滤，只回灌与当前档位一致的那份，
  绝不把 loose 的 rows 冒充 strict（宁缺毋滥）；
* 回灌行的 source='backfill'，可在库里与真实重算结果区分。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path

_MAIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_MAIN))

os.environ.setdefault("TQ_DB_PATH", str(_MAIN / "data" / "dev.db"))

from core.db import SessionLocal, init_db  # noqa: E402
from core.chan import chan_review_store_service as store  # noqa: E402


def _signals_cache_dir() -> Path:
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "signals_cache"
    except Exception:  # noqa: BLE001
        return _MAIN / "data" / "chan" / "signals_cache"


def _iter_signal_caches():
    """遍历历史信号缓存，产出 (日期, 原档位标签, rows)。

    key 形如 ``v4_20261217_<digest>_loose1111111111``：末段是生成时的
    ``cache_tag``（冒号已去掉）。按**原档位**回灌，不拿 loose 冒充 strict。
    """
    import re
    for path in glob.glob(str(_signals_cache_dir() / "*.json")):
        parts = Path(path).stem.split("_")
        if len(parts) < 4:
            continue
        # key 形如 v4_2026-12-18_<digest>_<tag>（历史也有无连字符的 8 位写法）
        stamp = parts[1].replace("-", "")
        if not (len(stamp) == 8 and stamp.isdigit()):
            continue
        tag = "_".join(parts[3:])
        match = re.match(r"^([a-z]+)([01]+)$", tag)
        if not match:
            continue
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = (data.get("payload") or {}).get("rows") or []
        if rows:
            yield (stamp, f"{match.group(1)}:{match.group(2)}", rows)


def _ctx_for(day: str, profile_tag: str):
    """用历史档位标签构造上下文并重算指纹。"""
    store_ctx = store.build_context(day, "replay")
    store_ctx["entry_profile"] = profile_tag.split(":")[0]
    store_ctx["profile_tag"] = profile_tag
    store_ctx["config_snapshot"] = json.dumps(
        {"entry_profile": store_ctx["entry_profile"], "profile_tag": profile_tag},
        ensure_ascii=False, sort_keys=True)
    return store.rehash_context(store_ctx)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from core.chan.adapter import vendor_path
    reports = sorted(Path(vendor_path()).glob("reports/report_*.md"))
    init_db()
    db = SessionLocal()
    stats = {"reports": 0, "signals": 0, "cache_rows": 0}
    try:
        for path in reports:
            stem = path.stem.replace("report_", "")
            if len(stem) != 8 or not stem.isdigit():
                continue
            day = f"{stem[:4]}-{stem[4:6]}-{stem[6:]}"
            if args.dry_run:
                stats["reports"] += 1
                continue
            store.save_run(
                db, store.build_context(day, "replay"),
                report_markdown=path.read_text(encoding="utf-8"),
                status="ok", source="backfill",
                generated_at=__import__("datetime").datetime.fromtimestamp(
                    path.stat().st_mtime),
            )
            stats["reports"] += 1

        for stamp, tag, rows in _iter_signal_caches():
            day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"
            stats["cache_rows"] += len(rows)
            if args.dry_run:
                stats["signals"] += len(rows)
                continue
            run = store.find_run(db, _ctx_for(day, tag))
            if run is None:
                run = store.save_run(db, _ctx_for(day, tag), source="backfill_signal")
            stats["signals"] += store.save_signal_rows(db, run.id, rows)
    finally:
        db.close()
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
