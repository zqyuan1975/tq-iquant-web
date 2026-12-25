"""指数成分池截面守卫（名义成分数 + 降幅），防止「源端截面被截断却当事实写库」。

背景（2026-12-25）：TQ/快照增量链是「当前成分截面 + 库内开放区间 diff」，原守卫
只判「空不空」；源端少给几只（如 25/166）会被当成一次大规模调出写进
``stock_pool_memberships``，PIT 回测/实盘按错误区间切成分且不报错。这里给出统一判据：

1. 本次截面数 < 名义成分数 × ``min_ratio``（默认 95%）→ 拒绝；
2. 本次截面数比该池现有开放区间行数下降超过 ``max_drop_ratio``（默认 5%）→ 拒绝。

拒绝 = **不写库**（快照/当前成分/成员区间全部保留旧值）+ WARNING 日志 + 一条
pending 告警（``source='index_guard'``，带说明）。拒绝路径不自动消解自己写的告警；
该池**下一次成功同步**（手动 ``sync_index_pools`` / 调度 ``probe_index_pools``）时
按池消解该来源的 pending 告警。

名义值取 ``stock_pools.member_count``（迁移 v1a2b3c4d5e6 新增，由
``ensure_index_pools`` / ``_ensure_snapshot_pools`` 从源码元数据回填）；列为空时
回退源码元数据，两者都给不出的池不做判定——**数据正常 / 无名义值时行为与改前一致**。

配置段 ``pool_member_guard``（缺省即下面的默认值，``enabled: false`` 可整体关闭）：

    pool_member_guard:
      enabled: true          # 默认开启
      min_ratio: 0.95        # 本次数 < 名义×0.95 → 拒绝（保守）
      max_drop_ratio: 0.05   # 本次数比现有开放行数下降 >5% → 拒绝
      csv_min_ratio: 0.95    # CSV 导出的逐期行数下限
      csv_max_ratio: 1.05    # CSV 导出的逐期行数上限
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import StockPool, StockPoolMembership

logger = logging.getLogger(__name__)

#: 守卫落库告警的 source（区别于 tdx_detect/index_detect；前端按此给专用文案）
GUARD_ALERT_SOURCE = "index_guard"

DEFAULT_GUARD_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "min_ratio": 0.95,
    "max_drop_ratio": 0.05,
    "csv_min_ratio": 0.95,
    "csv_max_ratio": 1.05,
}

_ALERT_NOTE_LIMIT = 200


def _number(value: Any, default: float, minimum: float,
            maximum: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num < minimum or num > maximum:
        return default
    return num


def guard_settings(overrides: Optional[dict] = None) -> Dict[str, Any]:
    """读 ``pool_member_guard`` 配置；缺省/非法回退默认（默认开启、阈值保守）。"""
    if overrides is None:
        try:
            from core.config import load_config
            section = (load_config() or {}).get("pool_member_guard")
        except Exception:  # noqa: BLE001 — 配置读不到按默认值（开启）
            logger.debug("成分池守卫配置读取失败，使用默认值", exc_info=True)
            section = None
        overrides = section if isinstance(section, dict) else {}
    cfg = dict(DEFAULT_GUARD_CONFIG)
    cfg["enabled"] = bool(overrides.get("enabled", True))
    cfg["min_ratio"] = _number(overrides.get("min_ratio"), 0.95, 0.01, 1.0)
    cfg["max_drop_ratio"] = _number(
        overrides.get("max_drop_ratio"), 0.05, 0.0, 0.99)
    cfg["csv_min_ratio"] = _number(
        overrides.get("csv_min_ratio"), 0.95, 0.01, 1.0)
    cfg["csv_max_ratio"] = _number(
        overrides.get("csv_max_ratio"), 1.05, 1.0, 5.0)
    return cfg


def metadata_member_count(index_code: Optional[str]) -> Optional[int]:
    """源码元数据里的名义成分数（池表列缺失/未回填时的兜底）。"""
    code = str(index_code or "").strip()
    if not code:
        return None
    from core.services.index_pool_providers import INDEX_POOLS
    for meta in INDEX_POOLS:
        if meta["index_code"] == code:
            return meta.get("member_count")
    try:
        from core.services.snapshot_pool_refresh import SNAPSHOT_POOLS
    except Exception:  # noqa: BLE001 — 快照模块不可用时只按 TQ 元数据判定
        return None
    for meta in SNAPSHOT_POOLS:
        if meta["index_code"] == code:
            return meta.get("member_count")
    return None


def nominal_member_count(pool: StockPool) -> Optional[int]:
    """池的名义成分数：``member_count`` 列优先，空则回退源码元数据。"""
    value = getattr(pool, "member_count", None)
    if value:
        try:
            return int(value)
        except (TypeError, ValueError):
            pass
    return metadata_member_count(
        getattr(pool, "index_code", None) or getattr(pool, "code", None))


def open_membership_count(db: Session, pool_id: int) -> int:
    """该池当前「仍在池内」的成员区间行数（开放区间行数）。"""
    return int(
        db.query(func.count(StockPoolMembership.id)).filter(
            StockPoolMembership.pool_id == pool_id,
            StockPoolMembership.effective_to.is_(None),
        ).scalar() or 0
    )


def evaluate_section(
    db: Session, pool: StockPool, incoming: int, *,
    settings: Optional[dict] = None,
) -> Dict[str, Any]:
    """判定本次抓到的截面能否落库；返回判定明细（``allowed`` 为最终结论）。

    只读：不写库、不 flush。无名义值 / 守卫关闭 / 池未落库时一律放行，
    保证「数据正常」时行为与改前完全一致。
    """
    cfg = settings if settings is not None else guard_settings()
    incoming = int(incoming or 0)
    nominal = nominal_member_count(pool)
    current_open = (
        open_membership_count(db, pool.id) if getattr(pool, "id", None) else 0)
    decision: Dict[str, Any] = {
        "allowed": True, "reason": None, "nominal": nominal,
        "incoming": incoming, "current_open": current_open,
        "floor": None, "drop_floor": None, "settings": cfg,
    }
    if not cfg["enabled"] or not nominal:
        return decision
    floor = nominal * cfg["min_ratio"]
    decision["floor"] = floor
    if incoming < floor:
        decision["allowed"] = False
        decision["reason"] = (
            f"本次仅 {incoming} 只 < 名义 {nominal}×{cfg['min_ratio']:.0%}"
            f"={floor:.0f}（当前开放 {current_open}）")
        return decision
    if current_open > 0:
        drop_floor = current_open * (1 - cfg["max_drop_ratio"])
        decision["drop_floor"] = drop_floor
        if incoming < drop_floor:
            decision["allowed"] = False
            decision["reason"] = (
                f"本次 {incoming} 只 < 现有开放 {current_open}×"
                f"(1-{cfg['max_drop_ratio']:.0%})={drop_floor:.0f}，降幅超阈值")
    return decision


def record_guard_alert(
    db: Session, pool: StockPool, decision: Dict[str, Any], *,
    incoming_codes: Iterable[str] = (), source: str = GUARD_ALERT_SOURCE,
) -> bool:
    """写 WARNING 日志 + 一条 pending 告警（幂等：同池同截面指纹只留一条）。

    差异列表刻意留空：截断场景下「拟剔除」动辄上千只，既不可操作又会把前端
    刷屏；一句话说明（本次数/名义/阈值/当前开放数）已足够判读。不 commit，
    由调用方统一提交。
    """
    reason = (decision or {}).get("reason") or "截面数异常"
    logger.warning(
        "指数池 %s(%s) 本次成分截面被守卫拒绝，已保留旧成分未写库：%s",
        pool.code, pool.id, reason)
    digest = None
    try:
        from core.services.pool_change_service import compute_digest
        digest = compute_digest(sorted(str(c) for c in incoming_codes))
    except Exception:  # noqa: BLE001 — 指纹仅用于告警去重
        logger.debug("守卫告警指纹计算失败（忽略）", exc_info=True)
    from core.services.pool_change_detect import record_alert
    note = f"已拒绝本次写入并保留旧成分：{reason}"
    return record_alert(db, pool.id, source, [], [], digest,
                        note=note[:_ALERT_NOTE_LIMIT])


def period_row_violation(
    nominal: Optional[int], count: int, *, settings: Optional[dict] = None,
    period: Any = None,
) -> Optional[str]:
    """CSV 逐期「在池只数」上下限判定：返回拒绝原因，``None`` = 通过。

    ``count`` 为该期次**仍在池内**的去重只数（累计口径，见
    ``pool_membership_import.period_in_pool_counts``）——历史 CSV 是区间表，
    每期只写当日新增，按「本期行数」判会把正常调样期整期拒掉。无名义值 /
    守卫关闭时不判定（老 CSV 导入行为与改前一致）。
    """
    cfg = settings if settings is not None else guard_settings()
    try:
        nominal = int(nominal) if nominal else 0
    except (TypeError, ValueError):
        nominal = 0
    if not cfg["enabled"] or not nominal:
        return None
    low = nominal * cfg["csv_min_ratio"]
    high = nominal * cfg["csv_max_ratio"]
    where = f"期次 {period}：" if period is not None else ""
    if count < low:
        return (f"{where}在池 {count} 只 < 名义 {nominal}×"
                f"{cfg['csv_min_ratio']:.0%}={low:.0f}")
    if count > high:
        return (f"{where}在池 {count} 只 > 名义 {nominal}×"
                f"{cfg['csv_max_ratio']:.0%}={high:.0f}")
    return None
