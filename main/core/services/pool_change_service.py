"""股票池成分变更检测（pool_change_v1）。

同步后调用 ``record_change(db, pool_id, codes, source)``：比较成分排序后的
sha256 digest，变了才升级版本号并写一条 PoolChangeLog（added/removed 明细）；
无变化零写入。digest 供实盘运行中比对触发热更新，变更历史供前端展示。

本模块不参与交易计算，也不 commit——由调用方在同步事务末尾统一提交，
保证「成分表 + 变更日志 + 版本」原子落库。
"""
import hashlib
import json
from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import PoolChangeLog, StockPool

POOL_CHANGE_VERSION = "pool_change_v1"


def compute_digest(codes) -> str:
    """成分集合的稳定指纹（排序后 json + sha1），与顺序无关。"""
    ordered = sorted({str(c).strip() for c in (codes or []) if str(c or "").strip()})
    raw = json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def record_change(
    db: Session, pool_id: int, codes, source: str = "sync",
    *, baseline: bool = False,
) -> Dict:
    """比较成分 digest：变了升级版本 + 写变更日志（不 commit）。

    返回 ``{changed, version, added, removed, count_before, count_after,
    digest}``。首次同步（member_digest 为空视为基线）算一次有效变更，
    version 从 0 → 1；内容与上次完全相同则 changed=False 且零写入。
    ``baseline=True`` 时只写指纹/版本、不写变更日志（存量池初始化用，
    避免把历史快照当成一次真实变更污染前端）。
    """
    pool = db.get(StockPool, pool_id)
    if pool is None:
        raise LookupError("股票池不存在")
    wanted = sorted({str(c).strip() for c in (codes or []) if str(c or "").strip()})
    new_digest = compute_digest(wanted)
    old_digest = getattr(pool, "member_digest", None)
    if old_digest == new_digest:
        return {
            "changed": False,
            "version": int(pool.member_version or 0),
            "added": [], "removed": [],
            "count_before": len(wanted), "count_after": len(wanted),
            "digest": new_digest,
        }

    # 变更集合：直接从 stock_pool_stocks 当前行取（调用方在全量替换前调用本函数）
    from core.models import StockPoolStock
    old_codes = {
        r[0] for r in db.query(StockPoolStock.stock_code)
        .filter(StockPoolStock.pool_id == pool_id).all()
    }
    new_set = set(wanted)
    added = sorted(new_set - old_codes)
    removed = sorted(old_codes - new_set)
    count_before = len(old_codes)
    if not old_digest and old_codes and new_set == old_codes:
        # 迁移前已有的池可能只有成分行、没有 member_digest。首次重同步同一
        # 成分时只补基线指纹，不制造 added=removed=[] 的空版本/空日志。
        pool.member_digest = new_digest
        return {
            "changed": False, "version": int(pool.member_version or 0),
            "added": [], "removed": [],
            "count_before": count_before, "count_after": len(wanted),
            "digest": new_digest,
        }
    version = int(pool.member_version or 0) + 1

    if not baseline:
        db.add(PoolChangeLog(
            pool_id=pool_id, version=version, digest=new_digest,
            added=added, removed=removed,
            count_before=count_before, count_after=len(wanted),
            source=source, changed_at=datetime.now(),
        ))
    pool.member_digest = new_digest
    pool.member_version = version
    pool.last_change_at = func.now()
    return {
        "changed": True, "version": version,
        "added": added, "removed": removed,
        "count_before": count_before, "count_after": len(wanted),
        "digest": new_digest,
    }


def get_change_history(db: Session, pool_id: int, limit: int = 20) -> List[dict]:
    """变更历史（新→旧）。"""
    rows = (db.query(PoolChangeLog)
            .filter(PoolChangeLog.pool_id == pool_id)
            .order_by(PoolChangeLog.version.desc())
            .limit(limit).all())
    return [{
        "id": r.id, "version": r.version, "digest": r.digest,
        "added": r.added or [], "removed": r.removed or [],
        "count_before": r.count_before, "count_after": r.count_after,
        "source": r.source, "changed_at": r.changed_at,
    } for r in rows]
