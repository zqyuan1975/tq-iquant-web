"""组合池集合的单一解析出口（多股票池，2026-12-17）。

所有「组合的交易域是哪些池」的消费点都必须经 ``portfolio_pool_ids()``，
不要直接读 ``ps.stock_pool_id``。口径：

* 关联表 ``portfolio_pools`` 有行 → 返回其池集合（去重保序，第一项=主池）；
* 关联表无行（存量组合 / 尚未迁移）→ 回落 ``[ps.stock_pool_id]``，
  行为与改动前逐字一致；
* 主池字段始终同步为集合第一项，旧代码只读主池也拿到有效池。

PIT 不需要新字段：``core.engine.pool_timeline.PoolTimeline`` 以股票代码为键
合并区间，多个池的成员区间在 ``build_pool_timeline`` 里自然并集。
"""

from typing import Iterable, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from core.models import PortfolioPool, PortfolioStrategy, StockPool


def portfolio_pool_ids(db: Session, ps) -> List[int]:
    """组合的有效池 id 列表（去重保序）。db=None / ps=None 返回空列表。"""
    if db is None or ps is None:
        return []
    pid = getattr(ps, "id", None)
    if pid is None:
        return []
    rows = db.execute(
        select(PortfolioPool.pool_id)
        .where(PortfolioPool.portfolio_id == pid)
        .order_by(PortfolioPool.id)
    ).scalars().all()
    out: List[int] = []
    for value in rows:
        pool_id = int(value)
        if pool_id not in out:
            out.append(pool_id)
    if not out:
        primary = getattr(ps, "stock_pool_id", None)
        if primary is not None:
            out.append(int(primary))
    return out


def portfolio_pool_ids_by_id(db: Session, portfolio_id: int) -> List[int]:
    """按组合 id 取池集合（无 ORM 对象时用）。"""
    if db is None or portfolio_id is None:
        return []
    ps = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == portfolio_id).first()
    return portfolio_pool_ids(db, ps)


def normalize_pool_ids(ids: Optional[Iterable], primary: Optional[int] = None) -> List[int]:
    """归一化请求里的池 id：去空/去重保序；primary 不在其中则置于首位。"""
    out: List[int] = []
    for value in ids or ():
        if value is None or value == "":
            continue
        try:
            pool_id = int(value)
        except (TypeError, ValueError):
            continue
        if pool_id > 0 and pool_id not in out:
            out.append(pool_id)
    if primary is not None:
        try:
            p = int(primary)
        except (TypeError, ValueError):
            p = None
        if p and p > 0:
            # 主池恒置顶（即便已在列表里）→ 与「第一项=主池」快照口径一致
            out = [p] + [x for x in out if x != p]
    return out


def validate_pool_ids(db: Session, ids: Iterable[int], label: str = "") -> Optional[str]:
    """校验池全部存在。返回错误消息或 None。"""
    pool_ids = sorted(set(int(x) for x in ids))
    if not pool_ids:
        return f"{label}股票池列表不能为空"
    found = {
        row[0] for row in db.query(StockPool.id)
        .filter(StockPool.id.in_(pool_ids)).all()
    }
    missing = [pid for pid in pool_ids if pid not in found]
    if missing:
        return f"{label}股票池 id={missing} 不存在"
    return None


def replace_portfolio_pools(db: Session, portfolio_id: int, ids: Iterable[int]) -> List[int]:
    """全量替换组合池集合（调用方负责 commit）。返回最终池 id 列表。"""
    final = normalize_pool_ids(ids)
    if not final:
        raise ValueError("组合池集合不能为空")
    db.execute(delete(PortfolioPool).where(PortfolioPool.portfolio_id == portfolio_id))
    for pool_id in final:
        db.add(PortfolioPool(portfolio_id=portfolio_id, pool_id=pool_id))
    ps = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == portfolio_id).first()
    if ps is not None:
        ps.stock_pool_id = final[0]  # 主池同步，旧字段只读路径仍有效
    return final
