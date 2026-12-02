# -*- coding: utf-8 -*-
"""同板块 ≤2 的行业映射来源：投资看板 ``board_stock_snapshots``（PIT）。

设计要点
--------
* **唯一来源**：投资看板刷新落库的 ``board_stock_snapshots``（period='1d'，
  每行 股票→881 二级行业），不再依赖手写 ``state/sector_map.json``。
* **历史口径**：按查询日取 ``as_of <= day`` 的最近一条快照（右移口径，绝不使用
  未来快照）；若查询日早于库内最早快照（当前为 2026-11-20），判「未知」并计入
  ``sector_unknown``，不回填、不拿最新映射套历史。
* **多板块**：一只票在同一快照下可映射多个行业时全部保留，任一行业相同即视为
  同板块（更严格、可解释）；``multi_sector`` 计数供审计。
* **缓存**：进程内缓存，键为 (行数, 最早 as_of, 最晚 as_of, 最新 computed_at)，
  任一变化自动重建；``meta`` 带 source / generated_at / used_as_of / 覆盖数。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import func

from core.models import BoardStockSnapshot

_PERIOD = "1d"
_SOURCE = "board_stock_snapshots"
_CACHE: Dict[str, Any] = {"sig": None, "built_at": None, "history": [], "meta": {}}


def _norm(code: Any) -> str:
    """统一成 6 位代码：去掉 .SZ/.SH 后缀后 zfill(6)。"""
    s = str(code or "").strip().upper()
    if "." in s:
        s = s.split(".", 1)[0]
    return s.zfill(6)


def _signature(db) -> Tuple[Any, ...]:
    row = db.query(func.count(BoardStockSnapshot.id),
                   func.min(BoardStockSnapshot.as_of),
                   func.max(BoardStockSnapshot.as_of),
                   func.max(BoardStockSnapshot.computed_at)) \
        .filter(BoardStockSnapshot.period == _PERIOD).one()
    return tuple(row)


def invalidate() -> None:
    """强制下次重建（看板刷新完成/测试隔离用）。"""
    _CACHE.update(sig=None, built_at=None, history=[], meta={})


def history(db, force: bool = False) -> Dict[str, Any]:
    """按 as_of 升序的 PIT 映射历史：[{as_of, map:{code: [industry,...]}}]。"""
    sig = _signature(db)
    if not force and _CACHE["sig"] == sig and _CACHE["history"]:
        return _CACHE
    rows = db.query(BoardStockSnapshot.as_of, BoardStockSnapshot.stock_code,
                    BoardStockSnapshot.industry_code) \
        .filter(BoardStockSnapshot.period == _PERIOD) \
        .order_by(BoardStockSnapshot.as_of).all()
    by_day: Dict[str, Dict[str, List[str]]] = {}
    for as_of, code, ind in rows:
        if not code or not ind:
            continue
        day = str(as_of)[:10]
        c, i = _norm(code), str(ind).strip()
        bucket = by_day.setdefault(day, {}).setdefault(c, [])
        if i and i not in bucket:
            bucket.append(i)
    hist = [{"as_of": d, "map": m} for d, m in sorted(by_day.items())]
    multi = sum(1 for m in by_day.values() for v in m.values() if len(v) > 1)
    days = sorted(by_day)
    meta = {
        "source": _SOURCE,
        "period": _PERIOD,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "signature": list(sig),
        "snapshots": len(days),
        "min_as_of": days[0] if days else None,
        "max_as_of": days[-1] if days else None,
        "stocks_latest": len(by_day.get(days[-1], {})) if days else 0,
        "multi_sector_stocks": multi,
    }
    _CACHE.update(sig=sig, built_at=meta["generated_at"], history=hist, meta=meta)
    return _CACHE


def _pick(day: Any, hist: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    target = str(day)[:10]
    best = None
    for h in hist:
        if h["as_of"] <= target:
            best = h
        else:
            break
    return best


def mapping_for_day(db, day: Any) -> Tuple[Optional[Dict[str, List[str]]], Dict[str, Any]]:
    """返回 (当日生效映射, meta)。早于最早快照 → (None, meta.pit=False)。"""
    c = history(db)
    h = _pick(day, c["history"])
    meta = dict(c["meta"])
    meta.update({"requested_day": str(day)[:10],
                 "used_as_of": h["as_of"] if h else None,
                 "pit": bool(h)})
    if not h:
        meta["reason"] = (f"查询日 {meta['requested_day']} 早于最早快照 "
                          f"{meta.get('min_as_of')}，无 PIT 行业映射（不回填、不用最新映射）")
    return (h["map"] if h else None), meta


def gate_for_day(db, code: str, held: Iterable[str], day: Any) -> Dict[str, Any]:
    """同板块 ≤2 门控（回测/实盘同一份 PIT 映射 + 同一份 vendored 判据）。"""
    from .adapter import chan_module
    sm, meta = mapping_for_day(db, day)
    out = chan_module("strategy.entry_gates").sector_gate(code, list(held or []), sm)
    out["mapping"] = {k: meta.get(k) for k in
                      ("source", "generated_at", "used_as_of", "pit",
                       "stocks_latest", "multi_sector_stocks", "reason")}
    return out


def coverage(db, day: Any, codes: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """映射覆盖报数：能取到板块/取不到各多少；多板块归属计数。"""
    sm, meta = mapping_for_day(db, day)
    if sm is None:
        return {"known": False, "covered": 0,
                "missing": len(list(codes)) if codes is not None else None,
                "multi_sector": 0, "mapping": meta}
    if codes is not None:
        total = covered = 0
        for c in codes:
            total += 1
            if _norm(c) in sm:
                covered += 1
        missing = total - covered
    else:
        total, covered, missing = len(sm), len(sm), 0
    multi = sum(1 for v in sm.values() if len(v) > 1)
    return {"known": True, "total": total, "covered": covered, "missing": missing,
            "multi_sector": multi, "mapping": meta}
