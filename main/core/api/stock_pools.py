from datetime import date as _date

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.api.response import err, ok
from core.db import get_db
from core.services.stock_pool_service import (
    list_local_pools as _svc_list_local_pools,
    list_tdx_pools as _svc_list_tdx_pools,
    list_tdx_stocks as _svc_list_tdx_stocks,
    sync_pool as _svc_sync_pool,
    delete_pool as _svc_delete_pool,
    list_memberships as _svc_list_memberships,
    create_membership as _svc_create_membership,
    update_membership as _svc_update_membership,
    delete_membership as _svc_delete_membership,
)
from core.services.index_pool_providers import ProviderError
from core.services.index_pool_service import (
    list_index_pools as _svc_list_index_pools,
    sync_index_pools as _svc_sync_index_pools,
    get_index_pool_stocks as _svc_get_index_pool_stocks,
)
from core.services.pool_change_service import get_change_history as _svc_get_changes
from core.services.snapshot_pool_refresh import (
    SnapshotRefreshError, refresh_snapshot_pools as _svc_refresh_snapshot_pools,
)
from core.services.pool_change_detect import (
    list_alerts as _svc_list_alerts,
    resolve_alert as _svc_resolve_alert,
    probe_tdx_pools as _svc_probe_tdx,
    probe_index_pools as _svc_probe_index,
)
from core.tq.utils import TDXConnectionError, TdxTaskBlocked, TDXLockTimeout

router = APIRouter(prefix="/api/stock-pools", tags=["stock_pools"])


def _tdx_conn_err(e: TDXConnectionError):
    """TQ 通道异常的面向用户文案：锁超时 ≠ 通达信不在线。

    TDXLockTimeout 继承 TDXConnectionError（引擎按「本轮取数失败」跳过，
    继承关系不能动），但在这里必须区分：等锁超时是「通道正被同步/回测占用」，
    不是「通达信软件没启动」。误导文案会让用户去重启通达信而白费功夫。
    """
    if isinstance(e, TDXLockTimeout):
        return err(503, "TQ 通道正被其它任务（指数/回测等）占用，请等其完成后重试")
    # 连通但取不到板块列表（SDK 打印型失败返回空）：可重试，不能说成「没启动」，
    # 更不能让前端把本地池标成「通达信已删除」（2026-12-10：7 个池同时误标）。
    message = str(e or "")
    if message.startswith("通达信已连通"):
        return err(503, message)
    return err(500, "通达信未启动或连接失败")


class SyncReq(BaseModel):
    code: str


class IndexSyncReq(BaseModel):
    # codes 为空 = 同步全部 11 个池；一次全市场扫描归类，约 150s 独占 TQ
    codes: list[str] | None = None
    # 成分区间生效日（YYYY-MM-DD，缺省=今天）：公告后提前同步时按真正生效日
    # 补一条区间，避免 PIT 回测/实盘把新成分提前用上、把旧成分提前剔除。
    effective_day: str | None = None


class DetectRunReq(BaseModel):
    kind: str = "tdx"  # tdx=只读探测通达信池源头；index=客观调样自动落地


class SnapshotRefreshReq(BaseModel):
    # codes 为空 = 刷新全部 3 个权重快照池；本地文件读，不占 TQ 通道
    codes: list[str] | None = None


class MembershipReq(BaseModel):
    stock_code: str
    effective_from: str
    effective_to: str | None = None
    source: str | None = None
    note: str | None = None


class MembershipUpdateReq(BaseModel):
    stock_code: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    note: str | None = None


# ---------------------------------------------------------------------------
# GET /api/stock-pools — 本地已同步池（供组合策略引用）
# ---------------------------------------------------------------------------
@router.get("")
def list_local_pools(db: Session = Depends(get_db)):
    return ok(_svc_list_local_pools(db))


# ---------------------------------------------------------------------------
# GET /api/stock-pools/tdx — 通达信用户板块 + 本地残留合并 + synced 标记
# ---------------------------------------------------------------------------
@router.get("/tdx")
def list_tdx_pools(db: Session = Depends(get_db)):
    """直读通达信用户板块（get_user_sector），合并本地残留（通达信已删但本地还在的）。

    返回 [{code, name, synced, exists_in_tdx, stock_count}]：
    - synced: 本地是否已同步
    - exists_in_tdx: 通达信是否还有此板块（False=本地残留）
    - stock_count: 本地成分股数（未同步为 0）
    """
    try:
        data = _svc_list_tdx_pools(db)
    except TdxTaskBlocked:
        raise  # 保护窗口内 P1 被闸拒绝 → 全局处理器返回 409
    except TDXConnectionError as e:
        return _tdx_conn_err(e)
    return ok(data)


# ---------------------------------------------------------------------------
# GET /api/stock-pools/tdx/{code}/stocks — 通达信成分股实时
# ---------------------------------------------------------------------------
@router.get("/tdx/{code}/stocks")
def list_tdx_stocks(code: str):
    """实时成分股。板块在通达信不存在 → 404；通达信不可达 → 500。"""
    try:
        stocks = _svc_list_tdx_stocks(code)
    except TdxTaskBlocked:
        raise  # 保护窗口内 P1 被闸拒绝 → 全局处理器返回 409
    except TDXConnectionError as e:
        return _tdx_conn_err(e)
    except LookupError:
        return err(404, "板块不存在")
    return ok(stocks)


# ---------------------------------------------------------------------------
# POST /api/stock-pools/sync — upsert 本地池 + 全量替换成分股
# ---------------------------------------------------------------------------
@router.post("/sync")
def sync_pool(req: SyncReq, db: Session = Depends(get_db)):
    """按 code upsert：查通达信拿 name + 成分股，本地有则更新无则新建，全量替换成分股。"""
    try:
        data = _svc_sync_pool(db, req.code)
    except TdxTaskBlocked:
        raise  # 保护窗口 14:55–15:10 内 P1 被闸拒绝 → 全局处理器返回 409
    except TDXConnectionError as e:
        return _tdx_conn_err(e)
    except LookupError:
        return err(404, "板块不存在")
    return ok(data)


# ---------------------------------------------------------------------------
# 指数成分股池（source=tq_index）：独立分组，不参与通达信同步/SEL_ 推送
# ---------------------------------------------------------------------------
@router.get("/alerts")
def list_pool_alerts(status: str | None = None, limit: int = 50,
                     db: Session = Depends(get_db)):
    """定时探测发现的待确认成分差异（默认 pending），带池名/code。"""
    rows = _svc_list_alerts(db, status=status, limit=min(max(limit, 1), 200))
    return ok(rows)


@router.post("/alerts/{alert_id}/resolve")
def resolve_pool_alert(alert_id: int, db: Session = Depends(get_db)):
    """消解一条告警（用户点同步落地后，或人工忽略）。"""
    if not _svc_resolve_alert(db, alert_id):
        return err(404, "告警不存在或已消解")
    db.commit()
    return ok({"id": alert_id, "status": "resolved"})


@router.post("/detect/run")
def run_pool_detect(req: DetectRunReq, db: Session = Depends(get_db)):
    """手动触发一次探测（便于验证/按需检查，不受 enabled 开关限制）。

    kind=tdx：只读探测源头，有差异写 pending 告警（不落地，~读若干板块）；
    kind=index：调指数同步客观调样自动落地（一次全市场扫描，~150s 独占 TQ）。
    """
    try:
        if req.kind == "index":
            return ok(_svc_probe_index(db))
        return ok(_svc_probe_tdx(db))
    except TdxTaskBlocked:
        raise  # 保护窗口/实盘优先 → 全局处理器 409
    except Exception as e:  # noqa: BLE001 — TQ 不可达等翻译为 500
        return err(500, f"池成分探测失败：{e}")


@router.get("/index")
def list_index_pools(db: Session = Depends(get_db)):
    """指数池清单（18 宽基/主题/策略 + 8 国证 + 3 快照；成分数/同步时间）。"""
    return ok(_svc_list_index_pools(db))


@router.get("/index/{pool_id}/stocks")
def list_index_stocks(pool_id: int, db: Session = Depends(get_db)):
    """已落库成分股，不触发 TQ 扫描。"""
    try:
        return ok(_svc_get_index_pool_stocks(db, pool_id))
    except LookupError:
        return err(404, "指数股池不存在")


@router.get("/{pool_id}/changes")
def pool_changes(pool_id: int, limit: int = 20, db: Session = Depends(get_db)):
    """股票池成分变更历史（新→旧）：版本、added/removed、来源、时间。"""
    rows = _svc_get_changes(db, pool_id, limit=min(max(limit, 1), 100))
    return ok(rows)


@router.post("/index/sync")
def sync_index_pools(req: IndexSyncReq, db: Session = Depends(get_db)):
    """同步指数成分：一次全市场扫描归类全部池（~150s，独占 TQ，手动触发）。

    codes 为空同步全部；执行期间 TQ 锁被独占，前端需提示「可能耗时 2–3 分钟」。
    ``effective_day`` 缺省=今天；调样公告后提前同步时传真正生效日
    （快照日期与成员区间同时按该日写）。
    """
    try:
        data = _svc_sync_index_pools(db, req.codes, req.effective_day)
    except TdxTaskBlocked:
        raise  # 保护窗口/实盘优先 → 全局处理器 409
    except ValueError as e:  # effective_day 非法
        return err(422, str(e))
    except ProviderError as e:
        return err(500, f"指数成分抓取失败：{e}")
    except LookupError as e:
        return err(404, str(e))
    return ok(data)


@router.post("/snapshot/refresh")
def refresh_snapshot_pools(req: SnapshotRefreshReq | None = None,
                           db: Session = Depends(get_db)):
    """从本地权重文件刷新快照池（digest 驱动，无 TQ 全市场扫描）。"""
    try:
        data = _svc_refresh_snapshot_pools(db, codes=req.codes if req else None)
    except LookupError as e:
        return err(404, str(e))
    except SnapshotRefreshError as e:
        return err(500, f"权重快照刷新失败：{e}")
    except Exception as e:  # noqa: BLE001 — DB/文件异常统一翻译
        return err(500, f"权重快照刷新失败：{e}")
    return ok(data)


# ---------------------------------------------------------------------------
# DELETE /api/stock-pools/{id} — 删本地池（CASCADE 删成分股，RESTRICT 阻止被引用）
# ---------------------------------------------------------------------------
@router.delete("/{pool_id}")
def delete_pool(pool_id: int, db: Session = Depends(get_db)):
    try:
        if not _svc_delete_pool(db, pool_id):
            return err(404, "股票池不存在")
    except IntegrityError:
        db.rollback()
        return err(409, "该股票池被组合策略引用，无法删除")
    return ok()


# ---------------------------------------------------------------------------
# 时点成分区间（J7）：手工作业入口，组合 pool_pit_enabled 开启后回测按此判定
# ---------------------------------------------------------------------------
@router.get("/{pool_id}/memberships")
def list_memberships(pool_id: int, as_of: str | None = None,
                     db: Session = Depends(get_db)):
    try:
        return ok(_svc_list_memberships(db, pool_id, as_of=as_of))
    except ValueError as exc:
        return err(400, str(exc))


@router.post("/{pool_id}/memberships")
def create_membership(pool_id: int, req: MembershipReq,
                      db: Session = Depends(get_db)):
    try:
        return ok(_svc_create_membership(db, pool_id, req.model_dump()))
    except LookupError:
        return err(404, "股票池不存在")
    except ValueError as exc:
        return err(400, str(exc))


@router.put("/memberships/{membership_id}")
def update_membership(membership_id: int, req: MembershipUpdateReq,
                      db: Session = Depends(get_db)):
    payload = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        data = _svc_update_membership(db, membership_id, payload)
    except ValueError as exc:
        return err(400, str(exc))
    if data is None:
        return err(404, "成分记录不存在")
    return ok(data)


@router.delete("/memberships/{membership_id}")
def delete_membership(membership_id: int, db: Session = Depends(get_db)):
    if not _svc_delete_membership(db, membership_id):
        return err(404, "成分记录不存在")
    return ok()


# ---------------------------------------------------------------------------
# PIT 覆盖只读查询：发起回测 / 构建组合时快速定位正确起点
# ---------------------------------------------------------------------------
@router.get("/pit-coverage")
def pit_coverage(
    portfolio_strategy_id: int | None = None,
    pool_ids: str | None = None,
    start_date: _date | None = None,
    db: Session = Depends(get_db),
):
    """组合或待选股池的 PIT 覆盖起点与建议回测起点（与引擎同源，纯只读）。

    ``portfolio_strategy_id`` 与 ``pool_ids`` 二选一；``pool_ids`` 为逗号分隔整数。
    """
    from core.services.pool_pit_coverage import pool_pit_coverage as _svc_pit_coverage

    ids: list[int] | None = None
    if pool_ids:
        ids = []
        for part in pool_ids.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                ids.append(int(part))
            except ValueError:
                return err(400, f"pool_ids 含非法整数：{part}")
    if portfolio_strategy_id is None and not ids:
        return err(400, "请提供 portfolio_strategy_id 或 pool_ids")
    try:
        return ok(_svc_pit_coverage(
            db, portfolio_strategy_id=portfolio_strategy_id,
            pool_ids=ids, start_date=start_date))
    except LookupError as exc:
        return err(404, str(exc))


# 短路径别名：与 /api/stock-pools/pit-coverage 共用同一处理函数，零逻辑副本
pools_alias_router = APIRouter(prefix="/api/pools", tags=["stock_pools"])
pools_alias_router.add_api_route("/pit-coverage", pit_coverage, methods=["GET"])

