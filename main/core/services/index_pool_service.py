"""指数成分股池服务：种子补种、一次扫描批量同步、成分查询。

池以 source='tq_index' 标识，与通达信用户板块（source NULL/tdx）完全隔离：
既不会被「推送到通达信」当作 SEL_ 板块处理，也不参与 getTdxPools 的板块比对。
"""
from datetime import date, datetime
import logging
import time
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import StockPool, StockPoolSnapshot, StockPoolStock
from core.services import pool_member_guard
from core.services.index_pool_providers import (
    GUOZHENG_CODES, INDEX_POOLS, ProviderError, fetch_tq_index_constituents,
)
from core.services.pool_change_service import record_change
from core.services.stock_pool_service import sync_memberships

#: TQ 全市场扫描 / 健康观测只覆盖源码定义的 26 个指数池（18 宽基/主题/策略 + 8 国证）。
#: 其中 7 个池（含 H30269 红利低波）2026-12-14 实测有免费 TQ「指数」块，
#: 直接复用同一轮扫描；另 3 个快照池（930955/000824/000925）无对应块，
#: 仍由 ``snapshot_pool_refresh.refresh_snapshot_pools`` 从本地权重文件增量刷新。
#: 无块池虽同为 ``source='tq_index'``（进备选池、管理页只读展示、建组合默认开
#: PIT），绝不能进入 TQ 扫描路径——否则「同步全部」会因取不到成分而整批
#: ProviderError。管理列表展示全部池，靠 syncable 字段区分。
TQ_MANAGED_CODES = frozenset(m["index_code"] for m in INDEX_POOLS)

logger = logging.getLogger(__name__)


def ensure_index_pools(db: Session) -> None:
    """运行时兜底补种 26 个指数池（18 宽基/主题/策略 + 8 国证，幂等）。

    顺带回填 ``member_count``（名义成分数，2026-12-25）：老库里该列为 NULL 时
    按源码元数据补上，截断守卫才有参照值。只改池元数据，**不碰任何成分数据**。
    """
    existing = {p.code: p for p in db.query(StockPool).filter(
        StockPool.source == "tq_index").all()}
    added = False
    changed = False
    for meta in INDEX_POOLS:
        pool = existing.get(meta["index_code"])
        if pool is None:
            db.add(StockPool(
                code=meta["index_code"], name=meta["name"], source="tq_index",
                index_code=meta["index_code"], dynamic_membership=True,
                member_count=meta.get("member_count"),
            ))
            added = True
            continue
        if getattr(pool, "member_count", None) is None and meta.get("member_count"):
            pool.member_count = meta["member_count"]
            changed = True
    if added or changed:
        db.commit()


def nominal_member_count_sources() -> Dict[str, int]:
    """名义成分数的**权威来源**：指数编制口径（TQ 扫描池 + 权重快照池元数据）。

    只读源码元数据，不猜、不按现有成分数反推——截断守卫的参照值必须来自编制
    口径，否则「源端少给几只」会被当成新的名义值而永不报警。
    """
    out: Dict[str, int] = {}
    for meta in INDEX_POOLS:
        if meta.get("member_count"):
            out[str(meta["index_code"])] = int(meta["member_count"])
    try:
        from core.services.snapshot_pool_refresh import SNAPSHOT_POOLS
    except Exception:  # noqa: BLE001 — 快照模块不可用时只按 TQ 元数据回填
        logger.debug("快照池元数据不可用，本次只回填 TQ 扫描池", exc_info=True)
    else:
        for meta in SNAPSHOT_POOLS:
            if meta.get("member_count"):
                out.setdefault(str(meta["index_code"]), int(meta["member_count"]))
    return out


def backfill_member_counts(db: Session, *, commit: bool = True) -> Dict[str, Any]:
    """存量回填 ``stock_pools.member_count``：**只补 NULL、不覆盖已有值**（幂等）。

    背景（2026-12-25）：该列由迁移新增时全库为 NULL，而回填原先只挂在
    ``ensure_index_pools``（同步路径 / 管理页列表）与快照池刷新里，进程启动后
    存量池一直是 NULL，截断守卫与 CSV 逐期校验拿不到名义值 → 实际空转。

    口径：只处理 ``source='tq_index'`` 的指数池；名义值取自
    ``nominal_member_count_sources()``（编制口径）。给不出口径的池保留 NULL 并
    在 ``unresolved`` 里列明，绝不按现有成分数硬填——那会把截断固化成"正常"。
    """
    sources = nominal_member_count_sources()
    pools = (db.query(StockPool)
             .filter(StockPool.source == "tq_index",
                     StockPool.member_count.is_(None)).all())
    filled: List[dict] = []
    unresolved: List[dict] = []
    for pool in pools:
        key = str(getattr(pool, "index_code", None) or pool.code or "").strip()
        nominal = sources.get(key)
        if not nominal:
            unresolved.append({"id": pool.id, "code": pool.code,
                               "index_code": key})
            continue
        pool.member_count = int(nominal)
        filled.append({"id": pool.id, "code": pool.code,
                       "member_count": int(nominal)})
    if commit and filled:
        db.commit()
    return {"filled": len(filled), "pools": filled, "unresolved": unresolved}


def startup_backfill_member_counts(session_factory=None) -> Dict[str, Any]:
    """启动期一次性补齐存量池名义成分数（幂等，只补 NULL）。

    不阻断启动：任何异常都由调用方兜住；已有值一律不动，重复启动无副作用。
    """
    factory = session_factory
    if factory is None:
        from core.db import SessionLocal
        factory = SessionLocal
    with factory() as db:
        result = backfill_member_counts(db)
    if result["filled"]:
        logger.warning(
            "启动回填：%d 个指数池补齐名义成分数 member_count（%s）",
            result["filled"],
            "、".join(f"{p['code']}={p['member_count']}" for p in result["pools"]))
    else:
        logger.info("启动回填：指数池名义成分数已就绪（无需回填）")
    if result["unresolved"]:
        logger.warning(
            "启动回填：%d 个指数池无从拿到编制口径，member_count 保留 NULL：%s",
            len(result["unresolved"]),
            "、".join(str(p["code"]) for p in result["unresolved"]))
    return result


def is_index_pool(pool: StockPool) -> bool:
    return pool.source == "tq_index"


def list_index_pools(db: Session) -> List[dict]:
    """指数池清单（含成分数/最近同步时间）。

    展示全部 ``source='tq_index'`` 池：源码定义的 26 个 TQ 扫描池 + 3 个权重
    快照增量池。后者用 ``managed_by='snapshot'`` / ``syncable=False`` 标记，
    由本地权重文件刷新；同步与健康观测仍受 TQ_MANAGED_CODES 白名单约束。
    """
    ensure_index_pools(db)
    rows = (db.query(StockPool)
            .filter(StockPool.source == "tq_index").all())
    by_code = {p.code: p for p in rows}
    order = {m["index_code"]: i for i, m in enumerate(INDEX_POOLS)}
    out = []
    for code in sorted(by_code, key=lambda c: (order.get(c, 1000), c)):
        p = by_code[code]
        count = db.query(StockPoolStock).filter(
            StockPoolStock.pool_id == p.id).count()
        syncable = code in TQ_MANAGED_CODES
        out.append({
            "id": p.id, "code": p.code, "name": p.name,
            "index_code": p.index_code, "stock_count": count,
            "synced_at": p.synced_at, "dynamic_membership": bool(p.dynamic_membership),
            "block_name": next((m["block_name"] for m in INDEX_POOLS
                                if m["index_code"] == code), "权重快照"),
            "category": ("guozheng" if code in GUOZHENG_CODES
                         else "broad" if syncable else "snapshot"),
            "managed_by": "tq_scan" if syncable else "snapshot",
            "syncable": syncable,
            # 名义成分数（守卫参照值，2026-12-25）：与 stock_count 并排即可看出
            # 「当前截面是否被截断」，前端可选择性展示。
            "member_count": getattr(p, "member_count", None),
            "member_version": int(getattr(p, "member_version", 0) or 0),
            "member_digest": getattr(p, "member_digest", None),
            "last_change_at": getattr(p, "last_change_at", None),
        })
    return out


def _effective_day(value) -> date:
    """解析生效日：``None``/空 = 今天；接受 ``date`` 或 ``YYYY-MM-DD``/``YYYYMMDD``。

    为什么需要它：指数调样是**公告先于生效**的客观事件（如 12 月公告、次月首个
    交易日生效）。同步日≠生效日时，成员区间必须按生效日写，否则 PIT 回测会把
    新成分提前用上、把旧成分提前剔除。这里只做解析与校验，不做业务裁剪。
    """
    if value is None or value == "":
        # 「今天」按上海口径：生效日写进成分 PIT 区间，UTC 部署机上 date.today()
        # 会在 08:00 前写成前一天，把新成分提前一天生效。
        from core.engine.live.timing import today_shanghai
        return today_shanghai()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("/", "-")
    digits = text.replace("-", "")
    try:
        if len(digits) == 8 and digits.isdigit():
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"effective_day 须为 YYYY-MM-DD：{value!r}") from exc


def sync_index_pools(
    db: Session, index_codes: Optional[List[str]] = None,
    effective_day=None,
) -> List[dict]:
    """一次 TQ 全市场扫描 → 按池落快照 + 全量替换成分，返回各池结果。

    先抓后写：抓取阶段任何池为空或 TQ 异常 → 抛 ProviderError，不动任何库数据
    （避免把已有有效成分清空）。扫描一次供全部目标池使用，不重复遍历全市场。

    ``effective_day``（默认今天）：成分**区间**的生效日，同时用于当日快照日期
    与 ``stock_pool_memberships``。公告后提前同步时传真正的生效日即可补一条
    生效区间；不传则与旧行为逐字一致（今天）。

    截面守卫（2026-12-25，``pool_member_guard``）：逐池判断本次抓到的成分数是否
    可信——低于名义成分数×95%（默认）或比现有开放区间行数下降超 5% → **该池本次
    不写库**（快照/当前成分/成员区间全部保留旧值），写 WARNING + 一条 pending
    告警 ``source='index_guard'``，结果里 ``status='rejected'``；其它池照常落地。
    数据正常（截面完整）时结论与改前一致；无名义值的池不做判定。

    告警消解：某池**落地成功**时，按池把 ``source='index_guard'`` 的 pending 告警
    标记 resolved（``guard_alerts_resolved`` 给出条数）；被拒的池不清（本次没有
    落地任何事实，待确认状态必须保留给人看）。其它来源的告警不受影响。
    """
    ensure_index_pools(db)
    pools = (db.query(StockPool)
             .filter(StockPool.source == "tq_index",
                     StockPool.code.in_(TQ_MANAGED_CODES)).all())
    if index_codes:
        pools = [p for p in pools if p.index_code in index_codes]
    if not pools:
        raise LookupError("没有匹配的指数股池")
    # 生效日先校验再取数：非法参数不该先花 ~150s 扫一遍全市场才报错
    day = _effective_day(effective_day)
    fetched = fetch_tq_index_constituents(
        [p.index_code for p in pools] if index_codes else None)
    guard_cfg = pool_member_guard.guard_settings()
    results = []
    for p in pools:
        rows = fetched.get(p.index_code)
        if not rows:
            raise ProviderError(f"{p.name} 扫描结果为空，已放弃本次全部同步")
        wanted_codes = [r["stock_code"] for r in rows]
        # 截断守卫：判定只读、不写库；拒绝时保留旧成分并落待确认告警。
        decision = pool_member_guard.evaluate_section(
            db, p, len(wanted_codes), settings=guard_cfg)
        if not decision["allowed"]:
            current_codes = [
                r[0] for r in db.query(StockPoolStock.stock_code)
                .filter(StockPoolStock.pool_id == p.id).all()
            ]
            pool_member_guard.record_guard_alert(
                db, p, decision, incoming_codes=wanted_codes)
            results.append({
                "id": p.id, "code": p.code, "name": p.name,
                "index_code": p.index_code, "stock_count": len(wanted_codes),
                "effective_day": day.isoformat(), "status": "rejected",
                "reason": decision["reason"],
                "nominal": decision["nominal"],
                "current_open": decision["current_open"],
                "current_kept": len(current_codes),
                "version": int(getattr(p, "member_version", 0) or 0),
                "changed": False, "added": [], "removed": [],
            })
            continue
        # 快照：同一生效日重复同步覆盖当日行，避免快照表无限膨胀
        snap = (db.query(StockPoolSnapshot)
                .filter_by(pool_id=p.id, snapshot_date=day).one_or_none())
        payload = [{"stock_code": r["stock_code"],
                    "stock_name": r.get("stock_name") or ""} for r in rows]
        if snap is None:
            db.add(StockPoolSnapshot(pool_id=p.id, snapshot_date=day,
                                     stock_codes=payload))
        else:
            snap.stock_codes = payload
        # 成分变更检测（pool_change_v1）：替换成分表前算 diff，变了写版本+日志。
        change = record_change(db, p.id, wanted_codes, source="index_sync")
        db.query(StockPoolStock).filter(StockPoolStock.pool_id == p.id).delete()
        for r in payload:
            db.add(StockPoolStock(pool_id=p.id, stock_code=r["stock_code"],
                                  stock_name=r["stock_name"] or None))
        # J7 时点成员区间：指数调样也进 memberships（原来只有通达信同步写），
        # 组合开 pool_pit_enabled 才能按调样日切成分，PIT 回测/实盘不前视。
        # quality（2026-12-25）：TQ 反推区间单独标注 tq_snapshot，PIT 不再一律
        # 「口径未知」，也与月末快照（month_end_snapshot）区分开。
        sync_memberships(db, p.id, wanted_codes, source="index_sync", day=day,
                         quality="tq_snapshot",
                         note=f"TQ指数同步，生效日 {day.isoformat()}")
        p.synced_at = func.now()
        # 守卫告警消解（2026-12-25）：该池本次已落地事实，此前因截面截断挂起的
        # pending 告警（source=index_guard）随之消解——与池成员守卫 docstring
        # 「下次成功同步时按池消解」一致。只消解本来源，不碰 tdx_detect 等其它告警。
        guarded = 0
        try:
            from core.services.pool_change_detect import resolve_alerts_for_pool
            guarded = resolve_alerts_for_pool(
                db, p.id, source=pool_member_guard.GUARD_ALERT_SOURCE)
        except Exception:  # noqa: BLE001 — 告警收尾失败不影响成分落地
            logger.warning("指数池 %s 守卫告警消解失败（忽略）", p.code, exc_info=True)
        entry = {
            "id": p.id, "code": p.code, "name": p.name,
            "index_code": p.index_code, "stock_count": len(payload),
            "effective_day": day.isoformat(), "status": "applied",
            "version": change["version"], "changed": change["changed"],
            "added": change["added"], "removed": change["removed"],
        }
        if guarded:
            entry["guard_alerts_resolved"] = guarded
        results.append(entry)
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


# ---------------------------------------------------------------------------
# /health 观测（指数池同步新鲜度）
# ---------------------------------------------------------------------------

#: /health 轮询频繁：按 TTL 复用，避免每次探活都扫 19 行池表
_HEALTH_TTL_SECONDS = 10.0
_health_cache: Dict[str, Any] = {"at": 0.0, "payload": None}


def health_snapshot(use_cache: bool = True,
                    now: Optional[datetime] = None) -> Dict[str, Any]:
    """``/health`` 的 ``index_pools`` 段（只读、带 TTL、不改 ok 语义）。

    指数池「同步过没有、多久没同步」此前只在手动点「同步」时才知道：每周自动
    落地一旦失败（TQ 不可用/调度关闭），成分会静默停在旧快照上，而 PIT 回测与
    实盘都按旧成分切区间。这里给出可判定字段：``stale``（超阈值只数）、
    ``never_synced``、``max_synced_days`` 与 ``warnings``。

    阈值与自检同源：``pool_change_detect.index_stale_days``（默认 10 天）。
    """
    if use_cache:
        age = time.monotonic() - float(_health_cache.get("at") or 0.0)
        if _health_cache.get("payload") is not None and age < _HEALTH_TTL_SECONDS:
            return dict(_health_cache["payload"])
    payload: Dict[str, Any] = {"ok": False}
    db = None
    try:
        from core.config import load_config
        from core.engine.live.timing import now_shanghai
        from core.services.pool_change_detect import detect_settings

        settings = detect_settings(
            ((load_config() or {}).get("pool_change_detect") or {}))
        from core.db import SessionLocal

        db = SessionLocal()
        rows = (db.query(StockPool)
                .filter(StockPool.source == "tq_index",
                        StockPool.code.in_(TQ_MANAGED_CODES)).all())
        today = (now or now_shanghai()).date()
        threshold = int(settings["index_stale_days"])
        never_synced = [p.code for p in rows if p.synced_at is None]
        aged = []
        for p in rows:
            if p.synced_at is None:
                continue
            aged.append(((today - p.synced_at.date()).days, p.code,
                         p.synced_at))
        aged.sort(reverse=True)
        stale = [x for x in aged if x[0] > threshold]
        warnings: List[str] = []
        if rows and len(never_synced) == len(rows):
            warnings.append("index_pool_never_synced")
        elif never_synced:
            warnings.append("index_pool_partially_unsynced")
        if stale:
            warnings.append("index_pool_stale")
        payload = {
            "ok": True,
            "enabled": bool(settings["enabled"]),
            "index_enabled": bool(settings["index_enabled"]),
            "index_weekday": int(settings["index_weekday"]),
            "stale_threshold_days": threshold,
            "pools": len(rows),
            "synced": len(aged),
            "never_synced": len(never_synced),
            "stale": len(stale),
            "max_synced_days": aged[0][0] if aged else None,
            "oldest": ({"code": aged[0][1],
                        "synced_at": aged[0][2].isoformat(timespec="seconds")}
                       if aged else None),
            "warnings": warnings,
        }
    except Exception:  # noqa: BLE001 — 观测失败不得让 /health 500
        payload = {"ok": False}
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
    _health_cache["at"] = time.monotonic()
    _health_cache["payload"] = payload
    return dict(payload)
