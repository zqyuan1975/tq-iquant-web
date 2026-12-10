"""指数成分股池服务：种子补种、一次扫描批量同步、成分查询。

池以 source='tq_index' 标识，与通达信用户板块（source NULL/tdx）完全隔离：
既不会被「推送到通达信」当作 SEL_ 板块处理，也不参与 getTdxPools 的板块比对。
"""
from datetime import date
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import StockPool, StockPoolSnapshot, StockPoolStock
from core.services.index_pool_providers import (
    GUOZHENG_CODES, INDEX_POOLS, ProviderError, fetch_tq_index_constituents,
)
from core.services.pool_change_service import record_change
from core.services.stock_pool_service import sync_memberships


def ensure_index_pools(db: Session) -> None:
    """运行时兜底补种 19 个指数池（11 宽基 + 8 国证，迁移已种则零操作，幂等）。"""
    existing = {p.code for p in db.query(StockPool).filter(
        StockPool.source == "tq_index").all()}
    added = False
    for meta in INDEX_POOLS:
        if meta["index_code"] in existing:
            continue
        db.add(StockPool(
            code=meta["index_code"], name=meta["name"], source="tq_index",
            index_code=meta["index_code"], dynamic_membership=True,
        ))
        added = True
    if added:
        db.commit()


def is_index_pool(pool: StockPool) -> bool:
    return pool.source == "tq_index"


def list_index_pools(db: Session) -> List[dict]:
    """指数池清单（含成分数/最近同步时间），按 INDEX_POOLS 定义顺序。"""
    ensure_index_pools(db)
    rows = db.query(StockPool).filter(StockPool.source == "tq_index").all()
    by_code = {p.code: p for p in rows}
    order = {m["index_code"]: i for i, m in enumerate(INDEX_POOLS)}
    out = []
    for code in sorted(by_code, key=lambda c: order.get(c, 999)):
        p = by_code[code]
        count = db.query(StockPoolStock).filter(
            StockPoolStock.pool_id == p.id).count()
        out.append({
            "id": p.id, "code": p.code, "name": p.name,
            "index_code": p.index_code, "stock_count": count,
            "synced_at": p.synced_at, "dynamic_membership": bool(p.dynamic_membership),
            "block_name": next((m["block_name"] for m in INDEX_POOLS
                                if m["index_code"] == code), code),
            "category": "guozheng" if code in GUOZHENG_CODES else "broad",
            "member_version": int(getattr(p, "member_version", 0) or 0),
            "member_digest": getattr(p, "member_digest", None),
            "last_change_at": getattr(p, "last_change_at", None),
        })
    return out


def sync_index_pools(
    db: Session, index_codes: Optional[List[str]] = None,
) -> List[dict]:
    """一次 TQ 全市场扫描 → 按池落快照 + 全量替换成分，返回各池结果。

    先抓后写：抓取阶段任何池为空或 TQ 异常 → 抛 ProviderError，不动任何库数据
    （避免把已有有效成分清空）。扫描一次供全部目标池使用，不重复遍历全市场。
    """
    ensure_index_pools(db)
    pools = db.query(StockPool).filter(StockPool.source == "tq_index").all()
    if index_codes:
        pools = [p for p in pools if p.index_code in index_codes]
    if not pools:
        raise LookupError("没有匹配的指数股池")
    fetched = fetch_tq_index_constituents(
        [p.index_code for p in pools] if index_codes else None)
    today = date.today()
    results = []
    for p in pools:
        rows = fetched.get(p.index_code)
        if not rows:
            raise ProviderError(f"{p.name} 扫描结果为空，已放弃本次全部同步")
        # 快照：同日重复同步覆盖当日行，避免快照表无限膨胀
        snap = (db.query(StockPoolSnapshot)
                .filter_by(pool_id=p.id, snapshot_date=today).one_or_none())
        payload = [{"stock_code": r["stock_code"],
                    "stock_name": r.get("stock_name") or ""} for r in rows]
        if snap is None:
            db.add(StockPoolSnapshot(pool_id=p.id, snapshot_date=today,
                                     stock_codes=payload))
        else:
            snap.stock_codes = payload
        wanted_codes = [r["stock_code"] for r in payload]
        # 成分变更检测（pool_change_v1）：替换成分表前算 diff，变了写版本+日志。
        change = record_change(db, p.id, wanted_codes, source="index_sync")
        db.query(StockPoolStock).filter(StockPoolStock.pool_id == p.id).delete()
        for r in payload:
            db.add(StockPoolStock(pool_id=p.id, stock_code=r["stock_code"],
                                  stock_name=r["stock_name"] or None))
        # J7 时点成员区间：指数调样也进 memberships（原来只有通达信同步写），
        # 组合开 pool_pit_enabled 才能按调样日切成分，PIT 回测/实盘不前视。
        sync_memberships(db, p.id, wanted_codes, source="index_sync", day=today)
        p.synced_at = func.now()
        results.append({
            "id": p.id, "code": p.code, "name": p.name,
            "index_code": p.index_code, "stock_count": len(payload),
            "version": change["version"], "changed": change["changed"],
            "added": change["added"], "removed": change["removed"],
        })
    db.commit()
    return results


def get_index_pool_stocks(db: Session, pool_id: int) -> List[dict]:
    """指数池当前成分（已落库，不触发 TQ 扫描）。"""
    p = db.get(StockPool, pool_id)
    if p is None or not is_index_pool(p):
        raise LookupError("指数股池不存在")
    rows = (db.query(StockPoolStock)
            .filter_by(pool_id=pool_id).order_by(StockPoolStock.stock_code).all())
    return [{"stock_code": r.stock_code, "stock_name": r.stock_name or ""} for r in rows]
