"""组合/股池 PIT 覆盖只读查询（回测起点辅助）。

与回测引擎 ``build_pool_timeline()`` 同源：组合维度直接调该函数；选池维度用
同一份 ``StockPoolMembership`` + ``pit_interval_rows`` 构造时间轴。口径标签、并集
规则、quality_counts 主标签算法均与 ``build_pool_pit_snapshot()`` 一致，避免
「查询说有覆盖、回测却没覆盖」的分裂。只读，不改库、不改引擎、不改回测口径。
"""
from __future__ import annotations

import calendar
from datetime import date
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.engine.pool_timeline import build_pool_timeline as build_pool_timeline_from_rows
from core.models import PortfolioStrategy, StockPool, StockPoolMembership, Strategy
from core.models.selection import SelectionPoolInterval
from core.services.backtest_service import (
    QUALITY_TIE_ORDER,
    _membership_caliber,
    build_pool_timeline,
)
from core.services.portfolio_pool_service import portfolio_pool_ids
from core.services.selection_pool_service import pit_interval_rows


def _add_months(day: date, months: int) -> date:
    """日历月缓冲（月末溢出取当月最后一天，不引入第三方库）。"""
    total = day.month - 1 + months
    year, month = day.year + total // 12, total % 12 + 1
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))


def _quality_of(db: Session, pool_ids: list[int]) -> tuple[str, dict]:
    """与 build_pool_pit_snapshot 完全同式的 quality_counts 与主标签计算。"""
    if not pool_ids:
        return "unknown", {}
    rows = (db.query(StockPoolMembership.quality, StockPoolMembership.note)
            .filter(StockPoolMembership.pool_id.in_(pool_ids)).all())
    counts: dict[str, int] = {}
    for quality, note in rows:
        key = _membership_caliber(quality, note)
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return "unknown", counts
    label = max(counts.items(), key=lambda kv: (kv[1], -QUALITY_TIE_ORDER.index(kv[0])))[0]
    return label, counts


def _pool_details(db: Session, pool_ids: list[int]) -> list[dict]:
    """每个池的覆盖起点、期次与口径，便于多池组合定位是哪个池限制了起点。"""
    if not pool_ids:
        return []
    pools = db.query(StockPool).filter(StockPool.id.in_(pool_ids)).order_by(StockPool.id).all()
    sel_from: dict[str, date] = dict(
        db.query(SelectionPoolInterval.pool_key, func.min(SelectionPoolInterval.effective_from))
        .group_by(SelectionPoolInterval.pool_key).all()
    )
    # 条件选股序列池的 pool_key 映射与 pit_interval_rows 同源
    from core.services.selection_pool_service import _selection_key_map
    keys = _selection_key_map(db, pools)
    out = []
    for pool in pools:
        row = (db.query(func.min(StockPoolMembership.effective_from),
                        func.count(func.distinct(StockPoolMembership.effective_from)),
                        func.count(StockPoolMembership.id))
               .filter(StockPoolMembership.pool_id == pool.id).first())
        cov, periods, rows = row or (None, 0, 0)
        sel = sel_from.get(keys.get(pool.code))
        if sel is not None and (cov is None or sel < cov):
            cov = sel
        label, _ = _quality_of(db, [pool.id])
        out.append({
            "pool_id": pool.id,
            "code": pool.code,
            "name": pool.name,
            "coverage_from": cov.isoformat() if cov else None,
            "periods": int(periods or 0),
            "membership_rows": int(rows or 0),
            "selection_coverage_from": sel.isoformat() if sel else None,
            "quality": label,
        })
    return out


def pool_pit_coverage(
    db: Session,
    *,
    portfolio_strategy_id: Optional[int] = None,
    pool_ids: Optional[list[int]] = None,
    start_date: Optional[date] = None,
) -> dict:
    """返回 PIT 覆盖与建议回测起点。

    - ``portfolio_strategy_id``：按组合实际池集合（含策略级独立池）算，与回测一致；
    - ``pool_ids``：建组合时未保存，按所选池并集算；
    - ``start_date``：可选，用于判定该起点是否落在未覆盖段（fail-open）。
    """
    ps = None
    if portfolio_strategy_id is not None:
        ps = db.query(PortfolioStrategy).filter(PortfolioStrategy.id == portfolio_strategy_id).first()
        if ps is None:
            raise LookupError("组合不存在")
        ids = list(portfolio_pool_ids(db, ps))
        for s in db.query(Strategy).filter(Strategy.portfolio_id == ps.id).order_by(Strategy.id).all():
            if s.stock_pool_id is not None and int(s.stock_pool_id) not in ids:
                ids.append(int(s.stock_pool_id))
        pit_enabled = bool(getattr(ps, "pool_pit_enabled", False))
        timeline = build_pool_timeline(db, ps)
        source = "portfolio"
    else:
        ids = []
        for value in pool_ids or []:
            try:
                pid = int(value)
            except (TypeError, ValueError):
                continue
            if pid > 0 and pid not in ids:
                ids.append(pid)
        pit_enabled = True
        if not ids:
            timeline = build_pool_timeline_from_rows([])
        else:
            rows = list(db.query(StockPoolMembership).filter(StockPoolMembership.pool_id.in_(ids)).all())
            rows += pit_interval_rows(db, ids)
            timeline = build_pool_timeline_from_rows(rows)
        source = "pool_query"

    quality, quality_counts = _quality_of(db, ids)
    cov = timeline.coverage_from if timeline is not None else None
    # 起点缓冲规则：精确口径不加缓冲；月末快照/TQ同步/仅纳入日 +1 个月避开调样月模糊段；
    # 条件选股 quality=unknown 按快照回放，不早于覆盖起点即可。
    if cov is None:
        recommended = None
        buffer_days = 0
    elif quality == "complete" or quality == "unknown":
        recommended = cov
        buffer_days = 0
    else:
        recommended = _add_months(cov, 1)
        buffer_days = (recommended - cov).days

    uncovered = bool(start_date is not None and cov is not None and start_date < cov)
    note = "组合未启用时点股票池；以下为开启 PIT 后的覆盖供参考" if not pit_enabled else (
        "该区间无历史成分区间，引擎会 fail-open 回落当前成分（等同旧口径）" if uncovered else
        ("覆盖起点前无成分区间，建议起点留 1 个月缓冲" if buffer_days else "起点不早于覆盖起点")
    )
    return {
        "source": source,
        "portfolio_strategy_id": portfolio_strategy_id,
        "pool_ids": ids,
        "pit_enabled": pit_enabled,
        "data_ready": cov is not None,
        "coverage_from": cov.isoformat() if cov else None,
        "earliest_safe_start": cov.isoformat() if cov else None,
        "recommended_start": recommended.isoformat() if recommended else None,
        "buffer_days": buffer_days,
        "interval_count": len(timeline) if timeline is not None else 0,
        "quality": quality,
        "quality_counts": quality_counts,
        "uncovered": uncovered,
        "note": note,
        "pools": _pool_details(db, ids),
    }
