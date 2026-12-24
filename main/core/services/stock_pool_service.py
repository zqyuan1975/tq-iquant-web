"""股票池 Service 层（P1 #9 续块）。

承接 core.api.stock_pools 的业务逻辑：本地池序列化、通达信板块合并查询、
成分股实时查询、按 code upsert + 全量替换成分股、删除（含 RESTRICT 引用拦截）。

异常约定（路由层翻译为 HTTP 状态码）：
- TDXConnectionError：通达信不可达 → 路由 err(500)
- LookupError：板块在通达信不存在 → 路由 err(404)
- IntegrityError：池被组合策略引用（ondelete=RESTRICT）→ 路由 err(409)

路由层仅剩 HTTP 入口 + 资源校验(404) + 异常翻译 + ok/err 包装。
"""
import logging
import re
from datetime import date, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

from core.models import StockPool, StockPoolMembership, StockPoolStock
from core.tq.data import TQData
from core.tq.utils import TDXConnectionError

logger = logging.getLogger(__name__)

# 平台内部池的版本池（SEL_风格_YYYYMMDD）与序列池（SEL_风格）共用 stock_pools 表：
# 条件选股每跑一期生成一个版本池，历史期只供回测按日取用（PIT），列表不铺开。
INTERNAL_PREFIX = "SEL_"
_VERSION_SUFFIX = re.compile(r"_\d{8}$")


def pool_kind(code: str) -> str:
    """条件选股池类型（供前端分组，与内部判定 selection_pool_service._kind 同口径）：
    version=SEL_风格_YYYYMMDD / series=SEL_风格 / other=其它池。

    前端原来靠 code 前缀正则猜「历史版本池」，这里直接给出后端判定，避免两边
    口径漂移（如以后版本池命名变化）。
    """
    c = str(code or "")
    if not c.startswith(INTERNAL_PREFIX):
        return "other"
    return "version" if _VERSION_SUFFIX.search(c) else "series"


def _internal_versions(pools) -> dict[str, dict]:
    """内部池 code → {latest: 最近一期 YYYYMMDD, count: 版本池总期数}。"""
    out: dict[str, dict] = {}
    for p in pools:
        code = str(getattr(p, "code", "") or "")
        if not code.startswith(INTERNAL_PREFIX) or not _VERSION_SUFFIX.search(code):
            continue
        base, day = code[:-9], code[-8:]
        info = out.setdefault(base, {"latest": "", "count": 0})
        info["count"] += 1
        if day > info["latest"]:
            info["latest"] = day
    return out


def _today() -> date:
    """同步日/默认生效日（单测可 monkeypatch 本模块的 ``_today``）。

    「今天」按**上海**口径（``today_shanghai``）而非本机时区：同步日与成分 PIT
    区间生效日都是交易口径，UTC 部署机上 ``date.today()`` 会在 08:00 前退回前一天。
    """
    from core.engine.live.timing import today_shanghai
    return today_shanghai()


def _norm_day(value):
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        raise ValueError("日期格式应为 YYYY-MM-DD")


def serialize_pool(db: Session, p: StockPool) -> dict:
    """本地 StockPool → dict，含 stock_count（显式二次查询，模型无 relationship）。"""
    count = db.query(StockPoolStock).filter(StockPoolStock.pool_id == p.id).count()
    source = getattr(p, "source", None)
    # origin 供前端分组展示：指数池 / 条件选股内部池(SEL_) / 通达信用户板块。
    # 与 list_tdx_pools 的 origin 口径一致（那边 SEL_ 固定为 internal）。
    if source == "tq_index":
        origin = "index"
    elif str(p.code or "").startswith("SEL_"):
        origin = "internal"
    else:
        origin = "tdx"
    return {
        "id": p.id,
        "code": p.code,
        "name": p.name,
        "synced_at": p.synced_at,
        "stock_count": count,
        # 来源分组（pool-select 选择器用；老前端忽略新字段即可）
        "source": source,
        "origin": origin,
        # 条件选股池类型 version/series/other（前端「历史版本」折叠分组按此判定）
        "pool_kind": pool_kind(p.code),
        "index_code": getattr(p, "index_code", None),
        # 成分变更检测（pool_change_v1）：供前端展示池版本/最近变更
        "member_version": int(getattr(p, "member_version", 0) or 0),
        "member_digest": getattr(p, "member_digest", None),
        "last_change_at": getattr(p, "last_change_at", None),
    }


def list_local_pools(db: Session) -> list[dict]:
    pools = db.query(StockPool).order_by(StockPool.id).all()
    return [serialize_pool(db, p) for p in pools]


def list_tdx_pools(db: Session) -> list[dict]:
    """直读通达信用户板块（get_user_sector），合并本地残留（通达信已删但本地还在的）。

    返回 [{code, name, synced, exists_in_tdx, stock_count, origin}]：
    - synced: 本地是否已同步
    - exists_in_tdx: 通达信是否还有此板块（False=本地残留）
    - stock_count: 本地成分股数（未同步为 0）
    - origin: tdx=通达信板块/残留；internal=平台内部池（SEL_ 前缀，选股发布生成，
      可经「推送到通达信」写入自定义板块；镜像板块不重复列出）

    平台内部池只列**每个风格的序列池**（SEL_风格）一行，并带 latest_version_date /
    version_count：条件选股每跑一期会多一个版本池（SEL_风格_YYYYMMDD），历史期
    只在回测中按日期取用，不在列表铺开（否则一次全量发布就是几百行）。

    抛 TDXConnectionError：通达信不可达，或**连通但未取到板块列表**（≠ 板块被删）。
    """
    tdx_pools = TQData().get_stock_pools()  # 抛 TDXConnectionError

    local_pools = db.query(StockPool).all()
    internal_prefix = INTERNAL_PREFIX
    internal_versions = _internal_versions(local_pools)
    # 通达信连通但返回空列表时，**不能当成「板块全被删」**：get_user_sector 在
    # TQ 抖动/重连窗口里会「打印型失败」返回 []（SDK 不抛异常），而下面的口径会把
    # 每个本地池判成 exists_in_tdx=False——前端显示「通达信已删除」并带删除按钮，
    # 用户照做就真删了。2026-12-10 实证：7 个池（含 500 只的 JYBX）同时显示已删除，
    # 刷新后全部恢复。因此：本地存在「通达信来源」的池却取到空列表 → 明确报
    # 「未取到、本次不做删除判定」，交由路由层返回可重试的通道错误。
    # 只统计来源为通达信的池（SEL_ 内部池/指数池本来就不一定在用户板块里）。
    tdx_origin_pools = [
        p for p in local_pools
        if getattr(p, "source", None) != "tq_index"
        and not str(p.code or "").startswith(internal_prefix)
    ]
    if not tdx_pools and tdx_origin_pools:
        raise TDXConnectionError(
            "通达信已连通，但未返回任何用户板块列表（可能是取数抖动或 TQ 重连中）。"
            "本次不做删除判定，请稍后刷新重试。")

    local_by_code = {p.code: p for p in local_pools}
    tdx_codes = {t["code"] for t in tdx_pools}
    # 平台推送产生的通达信板块（镜像）：由本地池行代表，不在通达信列表里重复出现
    from core.services.tdx_sector_sync import _block_code
    mirrored = {_block_code(p.code) for p in local_pools
                if p.code.startswith(internal_prefix)}

    result = []
    # 通达信板块
    for t in tdx_pools:
        if t["code"] in mirrored:
            continue
        p = local_by_code.get(t["code"])
        count = (
            db.query(StockPoolStock).filter(StockPoolStock.pool_id == p.id).count()
            if p else 0
        )
        result.append({
            "code": t["code"],
            "name": t["name"],
            "synced": p is not None,
            "exists_in_tdx": True,
            "stock_count": count,
            "origin": "tdx",
            # 成分变更检测（pool_change_v1）：未同步的池 id 为 None
            "pool_id": p.id if p else None,
            "member_version": int(getattr(p, "member_version", 0) or 0) if p else 0,
            "last_change_at": getattr(p, "last_change_at", None) if p else None,
        })
    # 本地残留（通达信侧已不存在）
    for p in local_pools:
        # 指数成分股池由 TQ 指数块取数、在前端独立分组展示，
        # 不能混进通达信板块比对（否则会显示成「通达信已删除」且带删除按钮）
        if getattr(p, "source", None) == "tq_index":
            continue
        if p.code not in tdx_codes:
            count = db.query(StockPoolStock).filter(StockPoolStock.pool_id == p.id).count()
            internal = p.code.startswith(internal_prefix)
            # 版本池（SEL_风格_YYYYMMDD）是历史期快照，只在回测中按日取用，
            # 列表里由所属风格的序列池一行代表（带最新一期日期），此处跳过。
            if internal and _VERSION_SUFFIX.search(p.code):
                continue
            version_info = internal_versions.get(p.code) if internal else None
            result.append({
                "code": p.code,
                "name": p.name,
                "synced": True,
                "exists_in_tdx": False,
                "stock_count": count,
                "origin": "internal" if internal else "tdx",
                "pool_id": p.id,
                "member_version": int(getattr(p, "member_version", 0) or 0),
                "last_change_at": getattr(p, "last_change_at", None),
                # 最近一期版本池日期（YYYYMMDD）与历史期数：仅供前端展示口径，
                # 历史期本身仍留在库里供回测按日取成分。
                "latest_version_date": version_info["latest"] if version_info else None,
                "version_count": version_info["count"] if version_info else 0,
            })
    return result


def list_tdx_stocks(code: str) -> list[dict]:
    """实时成分股。

    抛 LookupError：板块在通达信不存在。
    抛 TDXConnectionError：通达信不可达。
    """
    tdx = TQData()
    sectors = tdx.get_stock_pools()
    if not any(s["code"] == code for s in sectors):
        raise LookupError("板块不存在")
    return tdx.get_pool_stocks(code)


def sync_pool(db: Session, code: str) -> dict:
    """按 code upsert：查通达信拿 name + 成分股，本地有则更新无则新建，全量替换成分股。

    抛 LookupError：板块在通达信不存在。
    抛 TDXConnectionError：通达信不可达。
    """
    tdx = TQData()
    sectors = tdx.get_stock_pools()
    sector = next((s for s in sectors if s["code"] == code), None)
    if sector is None:
        raise LookupError("板块不存在")
    tdx_stocks = tdx.get_pool_stocks(code)

    p = db.query(StockPool).filter(StockPool.code == code).first()
    if p is None:
        p = StockPool(code=code, name=sector["name"])
        db.add(p)
        db.flush()
    else:
        p.name = sector["name"]

    tdx_codes = [s.get("stock_code") for s in tdx_stocks if s.get("stock_code")]
    # 成分变更检测（pool_change_v1）：替换前算 diff，变了写版本+变更日志；
    # 无变化零写入。失败只告警不影响同步主链路。
    try:
        from core.services.pool_change_service import record_change
        record_change(db, p.id, tdx_codes, source="sync")
    except Exception:  # noqa: BLE001 — 观测链路，不动同步结果
        logger.warning("股票池 %s 变更检测失败（不影响同步）", code, exc_info=True)

    # 全量替换成分股
    db.query(StockPoolStock).filter(StockPoolStock.pool_id == p.id).delete()
    codes = []
    for s in tdx_stocks:
        stock_code = s.get("stock_code")
        if stock_code:
            codes.append(stock_code)
            db.add(StockPoolStock(
                pool_id=p.id,
                stock_code=stock_code,
                stock_name=s.get("stock_name"),
            ))
    # 时点成分（J7）：同步只做「新增→开区间、消失→关区间」，历史已关闭记录不重开。
    # 组合未开 pool_pit_enabled 时本表不参与选股，写它只为以后开启时点池时有据可查。
    sync_memberships(db, p.id, codes, source="sync", day=_today())
    # 探测告警闭环（2026-12-22）：同步落地即由后端消解该池 pending 告警，
    # 不再依赖前端二次调用；前端保留调用为幂等（重复消解无副作用）。
    try:
        from core.services.pool_change_detect import resolve_alerts_for_pool
        resolve_alerts_for_pool(db, p.id)
    except Exception:  # noqa: BLE001 — 告警消解失败不影响同步结果
        logger.warning("股票池 %s 同步后消解告警失败（忽略）", code, exc_info=True)
    p.synced_at = func.now()
    db.commit()
    db.refresh(p)
    return serialize_pool(db, p)


# ---------------------------------------------------------------------------
# 时点股票池成员（J7，2026-11-18）
# ---------------------------------------------------------------------------
def serialize_membership(m: StockPoolMembership) -> dict:
    return {
        "id": m.id,
        "pool_id": m.pool_id,
        "stock_code": m.stock_code,
        "effective_from": m.effective_from,
        "effective_to": m.effective_to,
        "source": m.source,
        "note": m.note,
        "is_current": m.effective_to is None,
    }


def list_memberships(db: Session, pool_id: int, as_of: date = None) -> list[dict]:
    """池成员区间列表。``as_of`` 非空时只返回该日有效的成员。"""
    if as_of is not None:
        day = _norm_day(as_of)
        rows = (
            db.query(StockPoolMembership)
            .filter(
                StockPoolMembership.pool_id == pool_id,
                StockPoolMembership.effective_from <= day,
                (StockPoolMembership.effective_to.is_(None))
                | (StockPoolMembership.effective_to >= day),
            )
            .order_by(StockPoolMembership.stock_code,
                      StockPoolMembership.effective_from)
            .all()
        )
        return [serialize_membership(m) for m in rows]
    rows = (
        db.query(StockPoolMembership)
        .filter(StockPoolMembership.pool_id == pool_id)
        .order_by(StockPoolMembership.stock_code,
                  StockPoolMembership.effective_from)
        .all()
    )
    return [serialize_membership(m) for m in rows]


def _overlap_query(db: Session, pool_id: int, code: str, start: date,
                   end, exclude_id: int = None):
    """既有区间 [ef, et] 与新区间 [start, end] 是否重叠（et=None 视为开区间）。"""
    q = db.query(StockPoolMembership).filter(
        StockPoolMembership.pool_id == pool_id,
        StockPoolMembership.stock_code == code,
    )
    if end is not None:
        q = q.filter(StockPoolMembership.effective_from <= end)
    q = q.filter(
        (StockPoolMembership.effective_to.is_(None))
        | (StockPoolMembership.effective_to >= start)
    )
    if exclude_id is not None:
        q = q.filter(StockPoolMembership.id != exclude_id)
    return q.first()


def _earliest_snapshot_day(db: Session, pool_id: int, code: str):
    """该票在 ``stock_pool_snapshots`` 中最早出现的快照日（无快照返回 None）。

    快照成员是「入池」的权威证据，比同步日更接近真实入池日——用同步日补区间
    会让 PIT 回测/实盘把这只票的历史判成「不在池」。
    """
    from core.models import StockPoolSnapshot
    for snap in (db.query(StockPoolSnapshot)
                 .filter(StockPoolSnapshot.pool_id == pool_id)
                 .order_by(StockPoolSnapshot.snapshot_date).all()):
        if not snap.snapshot_date:
            continue
        for item in (snap.stock_codes or []):
            row_code = item.get("stock_code") if isinstance(item, dict) else item
            if row_code == code:
                return snap.snapshot_date
    return None


def _membership_start_day(db: Session, pool_id: int, code: str, day: date) -> date:
    """新开区间起始日：快照证据优先，且不与既有已关闭区间重叠、不落到未来。"""
    start = _earliest_snapshot_day(db, pool_id, code) or day
    last_end = (
        db.query(func.max(StockPoolMembership.effective_to))
        .filter(StockPoolMembership.pool_id == pool_id,
                StockPoolMembership.stock_code == code)
        .scalar()
    )
    if last_end is not None and last_end >= start:
        start = last_end + timedelta(days=1)
    return min(start, day)


def sync_memberships(db: Session, pool_id: int, codes, source: str = "sync",
                     day: date = None, quality: str = None,
                     note: str = None) -> dict:
    """按成分 diff 写生效区间（不 commit，由调用方提交）。

    新增 → ``effective_from=day`` / ``effective_to=NULL``；消失 → 给现役记录填
    ``effective_to=day``（含当日，fail-safe：同步日不因口径变化误拦）。
    已在池内且现役的记录保持原 ``effective_from``，不重开、不改写。

    ``quality`` / ``note``（2026-12-25）：只写**新开区间**。TQ 指数同步传
    ``tq_snapshot``（按同步日开区间、消失日闭合，与月末快照区分），权重快照
    刷新传 ``month_end_snapshot``；不传则与改前一致（口径列留空）。
    """
    day = _norm_day(day) or _today()
    wanted = {str(c).strip() for c in (codes or []) if str(c or "").strip()}
    open_rows = (
        db.query(StockPoolMembership)
        .filter(
            StockPoolMembership.pool_id == pool_id,
            StockPoolMembership.effective_to.is_(None),
        )
        .all()
    )
    open_by_code = {m.stock_code: m for m in open_rows}
    added = closed = 0
    to_add = sorted(wanted - set(open_by_code))
    # 批量预取快照证据与既有区间末端：首次同步可能有数百只，逐票查库太慢。
    evidence: dict = {}
    last_ends: dict = {}
    if to_add:
        from core.models import StockPoolSnapshot
        for snap in (db.query(StockPoolSnapshot)
                     .filter(StockPoolSnapshot.pool_id == pool_id)
                     .order_by(StockPoolSnapshot.snapshot_date).all()):
            if not snap.snapshot_date:
                continue
            for item in (snap.stock_codes or []):
                code = item.get("stock_code") if isinstance(item, dict) else item
                if code in wanted and code not in evidence:
                    evidence[code] = snap.snapshot_date
        last_ends = {
            code: end for code, end in (
                db.query(StockPoolMembership.stock_code,
                         func.max(StockPoolMembership.effective_to))
                .filter(StockPoolMembership.pool_id == pool_id,
                        StockPoolMembership.stock_code.in_(to_add))
                .group_by(StockPoolMembership.stock_code).all())
            if end is not None
        }
    for code in to_add:
        # 起始日按快照证据（2026-12-22）：老库「有票无区间」补区间时不能统一按
        # 同步日，否则 PIT 会把该票的历史判成不在池；无快照证据才回落 day。
        start = evidence.get(code) or day
        last_end = last_ends.get(code)
        if last_end is not None and last_end >= start:
            start = last_end + timedelta(days=1)
        db.add(StockPoolMembership(
            pool_id=pool_id, stock_code=code,
            effective_from=min(start, day),
            effective_to=None, source=source,
            quality=quality, note=(note[:200] if note else None)))
        added += 1
    for code, row in open_by_code.items():
        if code not in wanted:
            row.effective_to = day
            closed += 1
    db.flush()
    return {"added": added, "closed": closed, "current": len(wanted)}


def backfill_open_memberships(db: Session, pool_ids=None, day: date = None,
                              source: str = "backfill") -> dict:
    """以当前成分为准补齐缺失的开放区间（不 commit，由调用方提交）。

    背景（2026-12-22）：``stock_pool_stocks`` 里有票但 ``stock_pool_memberships``
    没有任何开放区间时（实例：池 000926 的 001280.SZ），PIT 闸门按区间判定会
    把该票永久拦在门外，且无任何报错——属于静默失效。

    生效日口径：优先取 ``stock_pool_snapshots`` 里该票**最早出现**的快照日
    （快照成员是权威证据，比「同步当天」更接近真实入池日）；没有快照证据时
    取 ``day``（同步日）。同时避开既有已关闭区间，避免与历史区间重叠。

    生产路径已内建同一口径（见 ``sync_memberships``）；本函数用于存量数据
    一次性修复（数据阶段）与巡检，不参与同步主链路。
    """
    day = _norm_day(day) or _today()
    q = db.query(StockPool)
    if pool_ids is not None:
        q = q.filter(StockPool.id.in_(list(pool_ids)))
    details: dict = {}
    added = 0
    for pool in q.all():
        current = {
            r[0] for r in db.query(StockPoolStock.stock_code)
            .filter(StockPoolStock.pool_id == pool.id).all()
        }
        if not current:
            continue
        open_codes = {
            r[0] for r in db.query(StockPoolMembership.stock_code)
            .filter(StockPoolMembership.pool_id == pool.id,
                    StockPoolMembership.effective_to.is_(None)).all()
        }
        missing = sorted(current - open_codes)
        if not missing:
            continue
        for code in missing:
            db.add(StockPoolMembership(
                pool_id=pool.id, stock_code=code,
                effective_from=_membership_start_day(db, pool.id, code, day),
                effective_to=None, source=source,
                note="当前成分缺区间，按快照成员补齐"))
            added += 1
        details[pool.id] = len(missing)
    db.flush()
    return {"pools": len(details), "added": added, "details": details}


def membership_consistency_issues(db: Session, pool_ids=None) -> list:
    """只读一致性检查：当前成分有票、但没有任何开放区间的池（返回明细）。

    与 ``backfill_open_memberships`` 同判据，但**不写库**，供启动期告警与巡检。
    """
    q = db.query(StockPool)
    if pool_ids is not None:
        q = q.filter(StockPool.id.in_(list(pool_ids)))
    issues = []
    for pool in q.all():
        current = {
            r[0] for r in db.query(StockPoolStock.stock_code)
            .filter(StockPoolStock.pool_id == pool.id).all()
        }
        if not current:
            continue
        open_codes = {
            r[0] for r in db.query(StockPoolMembership.stock_code)
            .filter(StockPoolMembership.pool_id == pool.id,
                    StockPoolMembership.effective_to.is_(None)).all()
        }
        missing = sorted(current - open_codes)
        if missing:
            issues.append({
                "pool_id": pool.id, "pool_code": pool.code,
                "pool_name": pool.name, "current": len(current),
                "missing_count": len(missing), "samples": missing[:8],
            })
    return issues


def startup_membership_consistency_check(session_factory=None) -> list:
    """启动期只读核对：写 WARNING 日志列出「有成分但无开放区间」的池。

    只读、不阻断启动；修复由池同步（``backfill_open_memberships``）或数据
    阶段重导完成。返回问题明细供测试断言。
    """
    factory = session_factory
    if factory is None:
        from core.db import SessionLocal
        factory = SessionLocal
    with factory() as db:
        issues = membership_consistency_issues(db)
    for item in issues:
        logger.warning(
            "股票池成分与 PIT 区间不一致：%s(%s) 当前 %d 只成分中 %d 只无开放区间"
            "（示例 %s）——PIT 闸门会拦住这些票，需同步补齐区间",
            item["pool_code"], item["pool_id"], item["current"],
            item["missing_count"], "、".join(item["samples"]))
    if not issues:
        logger.info("股票池成分/PIT 区间一致性检查通过")
    return issues


def create_membership(db: Session, pool_id: int, payload: dict) -> dict:
    """手工新增区间。校验：code 非空、from 必填、to>=from、同代码区间不重叠。"""
    pool = db.query(StockPool).filter(StockPool.id == pool_id).first()
    if pool is None:
        raise LookupError("股票池不存在")
    code = str(payload.get("stock_code") or "").strip()
    if not code:
        raise ValueError("stock_code 不能为空")
    start = _norm_day(payload.get("effective_from"))
    if start is None:
        raise ValueError("effective_from 不能为空")
    end = _norm_day(payload.get("effective_to"))
    if end is not None and end < start:
        raise ValueError("effective_to 不能早于 effective_from")
    if _overlap_query(db, pool_id, code, start, end) is not None:
        raise ValueError("该股票在此区间与既有生效记录重叠")
    row = StockPoolMembership(
        pool_id=pool_id, stock_code=code, effective_from=start,
        effective_to=end, source=str(payload.get("source") or "manual"),
        note=payload.get("note"))
    db.add(row)
    db.commit()
    db.refresh(row)
    return serialize_membership(row)


def update_membership(db: Session, membership_id: int, payload: dict):
    """改区间（None 不动）。重叠校验排除自身；不存在返回 None。"""
    row = (
        db.query(StockPoolMembership)
        .filter(StockPoolMembership.id == membership_id)
        .first()
    )
    if row is None:
        return None
    code = str(payload.get("stock_code") or row.stock_code).strip()
    start = (_norm_day(payload["effective_from"])
             if "effective_from" in payload else row.effective_from)
    end = (_norm_day(payload["effective_to"])
           if "effective_to" in payload else row.effective_to)
    if not code:
        raise ValueError("stock_code 不能为空")
    if start is None:
        raise ValueError("effective_from 不能为空")
    if end is not None and end < start:
        raise ValueError("effective_to 不能早于 effective_from")
    if _overlap_query(db, row.pool_id, code, start, end,
                      exclude_id=row.id) is not None:
        raise ValueError("该股票在此区间与既有生效记录重叠")
    row.stock_code = code
    row.effective_from = start
    row.effective_to = end
    if "note" in payload:
        row.note = payload.get("note")
    db.commit()
    db.refresh(row)
    return serialize_membership(row)


def delete_membership(db: Session, membership_id: int) -> bool:
    row = (
        db.query(StockPoolMembership)
        .filter(StockPoolMembership.id == membership_id)
        .first()
    )
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def delete_pool(db: Session, pool_id: int) -> bool:
    """删本地池（StockPoolStock 随 ondelete=CASCADE 删）。

    False=不存在；被组合策略引用时 ondelete=RESTRICT 抛 IntegrityError（路由 catch→409）。
    """
    p = db.query(StockPool).filter(StockPool.id == pool_id).first()
    if p is None:
        return False
    db.delete(p)
    db.commit()
    return True
