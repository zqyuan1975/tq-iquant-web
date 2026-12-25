"""股票池成分区间导入（幂等，可重复执行）。

把外部历史成分（CSV）落到 ``stock_pool_memberships``，供 PIT 回测与实盘按日判定
成分。CSV 至少包含 ``code`` + ``in_date``，常用列：

    index_code,pool_name,code,name,in_date,out_date,source,quality

- ``out_date`` 为空或 2099-12-31 → 开放区间（延续至今）
- ``quality`` 同时写 ``note``（老口径兼容）与 ``quality`` 列（2026-12-24 新增，
  PIT 快照的判定依据）：``pit_complete``（纳入日 + 调出日齐全）/
  ``in_date_only``（只有纳入日，已调出的老成分仍按在池处理，历史回测偏宽松）
- ``import_batch`` 列写本次批次标识（CSV 文件名），可回溯「某行从哪份文件进来」；
  ``source`` 仍是粗粒度 ``index_history``，不改写
- 导入某池历史前可选清掉该池的快照段（``replace_snapshot=True`` 时才删
  ``source=index_snapshot/index_sync``；**默认 False**，不静默删增量行）；
  历史段按 (code, in_date) 幂等 upsert
- 非法行（缺 code/in_date、out_date 早于 in_date、同一区间重复）跳过并计数
- 逐期行数校验（2026-12-25，口径修正）：历史 CSV 是**区间表**（同一 ``in_date``
  只写当日新增），故按「该期仍在池内」的累计去重只数判定——在池 = ``in_date <=
  期次`` 且 (``out_date`` 为空或 ``>= 期次``)，与 ``selfcheck`` 的
  ``check_index_pool_coverage`` 同口径；低于名义成分数×95% 或高于×105%（默认，
  取自 ``pool_member_guard``）→ **整期拒绝**并在统计里给出 ``rejected_periods``；
  该池全部期次被拒时不删快照段
- 无名义成分数（``stock_pools.member_count`` 为空）的池不做
  行数校验，行为与改前一致（CLI 会先 ``ensure_index_pools`` 回填该列）

用法见 ``scripts/import_pool_memberships.py``。
"""

from __future__ import annotations

import csv
import logging
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sqlalchemy.orm import Session

from core.models import StockPool, StockPoolMembership
from core.services import pool_member_guard

logger = logging.getLogger(__name__)

OPEN_SENTINELS = {"", "2099-12-31", "9999-12-31", "null", "none"}
SNAPSHOT_SOURCES = ("index_snapshot", "index_sync")


def _parse_day(raw: Any) -> Optional[date]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def parse_membership_rows(
    rows: Iterable[Dict[str, Any]], *, index_code: Optional[str] = None
) -> Dict[str, List[Dict[str, Any]]]:
    """把 CSV 行解析成待入库区间；返回 ``{"rows": [...], "skipped": [...]}``。"""
    parsed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        idx = str(row.get("index_code") or index_code or "").strip()
        code = str(row.get("code") or row.get("stock_code") or "").strip()
        frm = _parse_day(row.get("in_date") or row.get("effective_from"))
        out_raw = str(row.get("out_date") or row.get("effective_to") or "").strip()
        if not idx or not code or frm is None:
            skipped.append({"row": row, "reason": "缺少 index_code/code/in_date"})
            continue
        if out_raw.lower() in OPEN_SENTINELS:
            end = None
        else:
            end = _parse_day(out_raw)
            if end is None:
                skipped.append({"row": row, "reason": "out_date 无法解析"})
                continue
        if end is not None and end < frm:
            skipped.append({"row": row, "reason": "调出日早于纳入日"})
            continue
        key = (idx, code, frm)
        if key in seen:
            skipped.append({"row": row, "reason": "重复区间"})
            continue
        seen.add(key)
        parsed.append({
            "index_code": idx,
            "code": code,
            "from": frm,
            "to": end,
            "quality": (str(row.get("quality") or "").strip() or None),
        })
    return {"rows": parsed, "skipped": skipped}


def period_in_pool_counts(
    items: Sequence[Dict[str, Any]]
) -> Dict[date, int]:
    """逐期「仍在池内」的去重只数（累计口径，与 selfcheck 同源）。

    区间表 CSV 的 ``in_date`` 只是「该期新增」——仓库自带的 ``000300_members.csv``
    首期 300 行、其余 38 期各 1~31 行，直接按「本期行数」判定会把 38/39 期当成
    截断整期拒掉（静默丢期）。这里按期次统计**该期仍在池内**的去重代码数：

        在池(期次 P) = |{code : in_date <= P 且 (out_date 为空 或 out_date >= P)}|

    ``out_date`` 为**含当日**的调出日，与 ``stock_pool_memberships.effective_to``
    及 PIT 取数 ``effective_to >= day`` 同口径，故边界取 ``>=``（与
    ``selfcheck/checks/data.py::check_index_pool_coverage`` 的判据一致）。
    """
    periods = sorted({item["from"] for item in items})
    counts: Dict[date, int] = {}
    for period in periods:
        counts[period] = len({
            str(item["code"]) for item in items
            if item["from"] <= period
            and (item["to"] is None or item["to"] >= period)
        })
    return counts


def import_memberships(
    db: Session,
    rows: Sequence[Dict[str, Any]],
    *,
    replace_snapshot: bool = False,
    import_batch: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """按指数代码定位股票池并写库；返回每个池的导入统计。

    ``quality`` 同时落 ``note``（老口径兼容）与 ``quality`` 列；``import_batch``
    落本次批次标识（CSV 文件名），两列都不改 ``source``。（2026-12-24）

    ``replace_snapshot`` **默认 False**（2026-12-25）：True 时才先删该池的
    ``source in (index_snapshot, index_sync)`` 增量行，避免历史区间与快照段重叠；
    ``manual`` / ``backfill`` / ``index_history`` 行任何时候都不删。

    逐期行数校验（2026-12-25）：同一 ``(index_code, effective_from)`` 期次按
    **该期仍在池内**的累计去重只数判定（区间表口径，见
    :func:`period_in_pool_counts`），越界（名义×95%~105%，见
    ``pool_member_guard``）→ 整期拒绝，不写库。
    """
    settings = pool_member_guard.guard_settings()
    pools = {
        p.index_code: p
        for p in db.query(StockPool).filter(StockPool.source == "tq_index").all()
    }
    by_index: Dict[str, List[Dict[str, Any]]] = {}
    for item in rows:
        by_index.setdefault(item["index_code"], []).append(item)

    stats: Dict[str, Dict[str, Any]] = {}
    for idx, items in by_index.items():
        pool = pools.get(idx)
        if pool is None:
            stats[idx] = {"imported": 0, "updated": 0, "error": "无可对应的指数池"}
            continue
        nominal = getattr(pool, "member_count", None)
        try:
            nominal = int(nominal) if nominal else None
        except (TypeError, ValueError):
            nominal = None
        by_period: Dict[date, List[Dict[str, Any]]] = {}
        for item in items:
            by_period.setdefault(item["from"], []).append(item)
        # 逐期行数校验口径：**该期仍在池内**的累计去重只数（不是本期新增行数）。
        # 区间表 CSV 每期只写当日新增，按行数判定会把正常调样期整期拒掉。
        in_pool = period_in_pool_counts(items)
        accepted: Dict[date, List[Dict[str, Any]]] = {}
        rejected: List[Dict[str, Any]] = []
        for period, group in sorted(by_period.items()):
            count = int(in_pool.get(period, 0))
            reason = pool_member_guard.period_row_violation(
                nominal, count, settings=settings, period=period.isoformat())
            if reason:
                rejected.append({"period": period.isoformat(),
                                 "rows": count, "reason": reason})
                logger.warning(
                    "股票池 %s 导入期次行数校验未通过，整期拒绝（未写库）：%s",
                    idx, reason)
                continue
            accepted[period] = group
        entry: Dict[str, Any] = {"pool_id": pool.id, "imported": 0,
                                 "updated": 0}
        if rejected:
            entry["rejected_periods"] = rejected
        if not accepted:
            entry["rejected"] = True
            stats[idx] = entry
            continue
        if replace_snapshot:
            db.query(StockPoolMembership).filter(
                StockPoolMembership.pool_id == pool.id,
                StockPoolMembership.source.in_(SNAPSHOT_SOURCES),
            ).delete(synchronize_session=False)
        existing = {
            (m.stock_code, m.effective_from): m
            for m in db.query(StockPoolMembership)
            .filter(StockPoolMembership.pool_id == pool.id)
            .all()
        }
        added = updated = 0
        for period in sorted(accepted):
            for item in accepted[period]:
                row = existing.get((item["code"], item["from"]))
                if row is None:
                    db.add(StockPoolMembership(
                        pool_id=pool.id,
                        stock_code=item["code"],
                        effective_from=item["from"],
                        effective_to=item["to"],
                        source="index_history",
                        note=item["quality"],
                        quality=item["quality"],
                        import_batch=import_batch,
                    ))
                    added += 1
                else:
                    row.effective_to = item["to"]
                    if item["quality"]:
                        row.note = item["quality"]
                        row.quality = item["quality"]
                    if import_batch:
                        row.import_batch = import_batch
                    updated += 1
        db.commit()
        entry["imported"] = added
        entry["updated"] = updated
        stats[idx] = entry
    return stats


def import_membership_csv(
    db: Session, path: str, *, index_code: Optional[str] = None,
    replace_snapshot: bool = False,
) -> Dict[str, Any]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    parsed = parse_membership_rows(rows, index_code=index_code)
    # 批次标识用文件名：同一份 CSV 重复导入可追溯到同一批次
    stats = import_memberships(db, parsed["rows"],
                               import_batch=Path(path).name,
                               replace_snapshot=replace_snapshot)
    return {
        "file": str(path),
        "parsed": len(parsed["rows"]),
        "skipped": len(parsed["skipped"]),
        "pools": stats,
    }


def import_membership_dir(
    db: Session, dir_path: str, *, replace_snapshot: bool = False,
) -> List[Dict[str, Any]]:
    results = []
    for path in sorted(Path(dir_path).glob("*_members.csv")):
        results.append(import_membership_csv(
            db, str(path), replace_snapshot=replace_snapshot))
    return results
