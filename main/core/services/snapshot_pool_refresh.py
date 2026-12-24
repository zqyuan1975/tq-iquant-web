"""权重快照池的本地文件增量刷新（digest 驱动，不碰 TQ 全市场扫描）。

背景：``930955 / 000824 / 000925`` 在免费 TQ 的个股 get_relation 中没有对应
「指数」块，不能进 ``index_pool_providers.INDEX_POOLS`` 的统一扫描。历史成分
继续用 ``index_weight_all.parquet`` 的月末快照（PIT 区间），当前成分则由本模块
定期检查同一份文件的**最新月末截面**；digest 变了才升级成员版本、写
PoolChangeLog 和成员区间，实盘运行中已有 digest 热更新会直接生效。

与 TQ 扫描完全隔离：不取 TQ 锁、不调用 get_stock_list/get_relation、不触发
全市场扫描；沪深300/中证500 等既有池不受影响。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import polars as pl
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import StockPool, StockPoolSnapshot, StockPoolStock

#: 仅这 3 个池无免费 TQ 指数块；其余 7 个新增池已接入 TQ 扫描白名单。
#: member_count（2026-12-25）：完整截面应有几只，截断守卫的参照值。
SNAPSHOT_POOLS = [
    {"index_code": "930955", "name": "红利低波100成分股", "dataset_code": "930955.CSI", "member_count": 100},
    {"index_code": "000824", "name": "中证国企红利成分股", "dataset_code": "000824.CSI", "member_count": 100},
    {"index_code": "000925", "name": "基本面50成分股", "dataset_code": "000925.CSI", "member_count": 50},
]
SNAPSHOT_CODES = frozenset(m["index_code"] for m in SNAPSHOT_POOLS)
A_SUFFIXES = ("SH", "SZ", "BJ")

#: 项目内置权重快照（由 tools/export_builtin_index_weights.py 从本地月末快照导出，
#: 随源码与打包分发）。留空配置时优先读它，不依赖桌面外部目录。
BUILTIN_WEIGHT_PARQUET = Path(__file__).resolve().parent.parent / "resources" / "index_weight_all.parquet"


class SnapshotRefreshError(Exception):
    """权重快照文件不可读/目标指数无成分（绝不静默清空旧成分）。"""


def _parse_day(raw: Any) -> date:
    text = str(raw or "").strip()
    if len(text) == 8 and text.isdigit():
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    return date.fromisoformat(text[:10])


def find_weight_parquet(explicit: Optional[str] = None) -> Path:
    """定位权重文件：显式路径 → 配置 → 项目内置 → 桌面最新 ``指数权重数据_*``。

    配置键为 ``pool_change_detect.snapshot_parquet``；留空时默认使用随项目分发的
    ``core/resources/index_weight_all.parquet``，无桌面外部依赖。仅当内置文件也
    缺失时才回退发现桌面目录（兼容旧环境）。路径只用于本地只读扫描，不通过 API
    暴露任意路径参数。
    """
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise SnapshotRefreshError(f"权重快照文件不存在：{path}")
        return path
    try:
        from core.config import load_config
        cfg = (load_config() or {}).get("pool_change_detect") or {}
    except Exception:  # noqa: BLE001 — 配置读不到就回退内置文件
        cfg = {}
    configured = str(cfg.get("snapshot_parquet") or "").strip()
    if configured:
        path = Path(configured)
        if not path.is_file():
            raise SnapshotRefreshError(f"配置指定的权重快照文件不存在：{path}")
        return path
    if BUILTIN_WEIGHT_PARQUET.is_file():
        return BUILTIN_WEIGHT_PARQUET
    base = Path.home() / "OneDrive" / "Desktop"
    candidates = sorted(base.glob("指数权重数据_*/parquet/index_weight_all.parquet"))
    if not candidates:
        raise SnapshotRefreshError(
            "未找到权重快照文件：内置 core/resources/index_weight_all.parquet 缺失，"
            "且桌面 指数权重数据_* /parquet/ 下也没有；请在 "
            "pool_change_detect.snapshot_parquet 指定或运行 "
            "tools/export_builtin_index_weights.py 重新导出")
    return candidates[-1]


def read_latest_snapshot(
    parquet_path: Path, dataset_code: str,
) -> tuple[date, List[str]]:
    """读目标指数最新月末截面：返回 ``(快照日, A股成分代码列表)``。"""
    try:
        frame = (
            pl.scan_parquet(str(parquet_path))
            .filter(pl.col("index_code") == dataset_code)
            .select("trade_date", "con_code")
            .collect()
        )
    except Exception as exc:  # noqa: BLE001 — polars/文件损坏统一翻译
        raise SnapshotRefreshError(f"权重快照读取失败：{exc}") from exc
    if frame.is_empty():
        raise SnapshotRefreshError(f"权重快照中无 {dataset_code} 的成分记录")
    mask = frame["con_code"].str.split(".").list.last().is_in(A_SUFFIXES)
    frame = frame.filter(mask)
    if frame.is_empty():
        raise SnapshotRefreshError(f"权重快照中 {dataset_code} 无 A 股成分")
    latest = frame["trade_date"].max()
    rows = frame.filter(pl.col("trade_date") == latest)["con_code"].to_list()
    codes = sorted({str(code).strip() for code in rows if str(code or "").strip()})
    if not codes:
        raise SnapshotRefreshError(f"权重快照中 {dataset_code} 最新截面为空")
    try:
        day = _parse_day(latest)
    except (TypeError, ValueError) as exc:
        raise SnapshotRefreshError(
            f"权重快照 {dataset_code} 的交易日无法解析：{latest!r}") from exc
    return day, codes


def _ensure_snapshot_pools(db: Session, selected: Sequence[dict]) -> Dict[str, StockPool]:
    """首次刷新时补种快照池；紧接着会写入成分，不留空池窗口。

    顺带回填 ``member_count``（名义成分数），老库该列为 NULL 时按元数据补上——
    只改池元数据，不动成分数据。
    """
    existing = {
        p.code: p for p in db.query(StockPool)
        .filter(StockPool.source == "tq_index").all()
    }
    for meta in selected:
        code = meta["index_code"]
        pool = existing.get(code)
        if pool is None:
            pool = StockPool(
                code=code, name=meta["name"], source="tq_index",
                index_code=code, dynamic_membership=True,
                member_count=meta.get("member_count"),
            )
            db.add(pool)
            existing[code] = pool
        elif (getattr(pool, "member_count", None) is None
                and meta.get("member_count")):
            pool.member_count = meta["member_count"]
    db.flush()
    return existing


def refresh_snapshot_pools(
    db: Session,
    *,
    codes: Optional[Sequence[str]] = None,
    parquet_path: Optional[str] = None,
    effective_day: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """按权重文件最新截面刷新 3 个快照池的当前成分与 PIT 成员区间。

    ``effective_day`` 默认取快照文件自身的月末日期；调用方显式传入时覆盖
    （例如口径切换需要按同步日生效）。digest 未变时仍更新 synced_at，但不写
    版本/变更日志，实盘 digest 热更新不会因为重复刷新被误触发。

    截面守卫（2026-12-25，``pool_member_guard``）：与 TQ 同步同一判据——本次
    截面数低于名义×95% 或比现有开放区间行数下降超 5% → 该池本次不写库（权重
    文件被截断/只含部分成分时不会把旧成分冲掉），写 WARNING + pending 告警。
    """
    from core.services import pool_member_guard
    from core.services.pool_change_detect import resolve_alerts_for_pool
    from core.services.pool_change_service import record_change
    from core.services.stock_pool_service import sync_memberships

    requested = {str(c).strip() for c in (codes or []) if str(c or "").strip()}
    unknown = requested - SNAPSHOT_CODES
    if unknown:
        raise LookupError(f"不是权重快照池：{sorted(unknown)}")
    selected = [m for m in SNAPSHOT_POOLS
                if not requested or m["index_code"] in requested]
    if not selected:
        raise LookupError("没有匹配的权重快照池")

    path = find_weight_parquet(parquet_path)
    # 先全部读成功再写库：任一目标指数缺数据时不让其它池半落地。
    prepared = [(m, *_read_target(path, m)) for m in selected]

    pools = _ensure_snapshot_pools(db, [m for m, _, _ in prepared])
    guard_cfg = pool_member_guard.guard_settings()
    results: List[Dict[str, Any]] = []
    for meta, snapshot_day, wanted in prepared:
        pool = pools[meta["index_code"]]
        day = _parse_day(effective_day) if effective_day is not None else snapshot_day
        decision = pool_member_guard.evaluate_section(
            db, pool, len(wanted), settings=guard_cfg)
        if not decision["allowed"]:
            pool_member_guard.record_guard_alert(
                db, pool, decision, incoming_codes=wanted)
            results.append({
                "id": pool.id, "code": pool.code, "name": pool.name,
                "index_code": pool.index_code, "stock_count": len(wanted),
                "snapshot_day": snapshot_day.isoformat(),
                "effective_day": day.isoformat(), "status": "rejected",
                "reason": decision["reason"],
                "nominal": decision["nominal"],
                "current_open": decision["current_open"],
                "version": int(getattr(pool, "member_version", 0) or 0),
                "changed": False, "added": [], "removed": [],
                "parquet": str(path),
            })
            continue
        change = record_change(db, pool.id, wanted, source="snapshot_refresh")
        snap = (db.query(StockPoolSnapshot)
                .filter_by(pool_id=pool.id, snapshot_date=day).one_or_none())
        payload = [{"stock_code": code, "stock_name": ""} for code in wanted]
        if snap is None:
            db.add(StockPoolSnapshot(pool_id=pool.id, snapshot_date=day,
                                     stock_codes=payload))
        else:
            snap.stock_codes = payload
        db.query(StockPoolStock).filter(StockPoolStock.pool_id == pool.id).delete()
        for code in wanted:
            db.add(StockPoolStock(pool_id=pool.id, stock_code=code,
                                  stock_name=None))
        # quality（2026-12-25）：权重文件月末截面反推 → month_end_snapshot
        # （调样日有时滞的已知口径），PIT 不再显示「口径未知」。
        sync_memberships(db, pool.id, wanted, source="index_snapshot", day=day,
                         quality="month_end_snapshot",
                         note=f"月末快照推算，生效日 {day.isoformat()}")
        resolve_alerts_for_pool(db, pool.id)
        pool.synced_at = func.now()
        results.append({
            "id": pool.id, "code": pool.code, "name": pool.name,
            "index_code": pool.index_code, "stock_count": len(wanted),
            "snapshot_day": snapshot_day.isoformat(),
            "effective_day": day.isoformat(),
            "version": change["version"], "changed": change["changed"],
            "added": change["added"], "removed": change["removed"],
            "parquet": str(path),
        })
    db.commit()
    return results


def _read_target(path: Path, meta: dict) -> tuple[date, List[str]]:
    return read_latest_snapshot(path, meta["dataset_code"])
