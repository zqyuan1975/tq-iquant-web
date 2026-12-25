"""股票池成分变更定时探测（pool_change_detect）。

仿公司行为同步的 daemon 范式，按池源分两种语义：

* **通达信池**（用户主观调整）：交易日 ``daily_at`` 后只读探测 TQ 源头成分，
  与平台现成分 digest 比对；变了写一条 pending ``PoolChangeAlert``（只提示，
  **不改成分表、不改 stock_pools.digest**），由用户点「同步」确认落地后消解。
* **指数池**（客观调样）：每周 ``index_weekday`` 探测，调 ``sync_index_pools``
  自动落地（客观事件无需人工确认），落地成功即消解对应 pending 告警。
* **权重快照池**（无 TQ 指数块的 3 个池）：交易日 ``daily_at`` 后重读本地
  ``index_weight_all.parquet`` 最新截面，digest 变了才升级版本/写成员区间；
  不占 TQ 通道、不触发全市场扫描。

配置段 ``pool_change_detect``（默认全关，需显式打开才探测）：
- enabled: false
- daily_at: "16:30"
- index_enabled: false
- index_weekday: 6（0=周一…6=周日）
- snapshot_enabled: false
- snapshot_parquet: ""（空 = 自动发现桌面最新 指数权重数据_* 目录）

本模块默认不写任何业务表，只有显式 enable 且到点才动作；daemon 线程由
lifespan 挂载，任何异常都不阻断主服务。
"""
import logging
from datetime import datetime
from typing import Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from core.models import PoolChangeAlert, StockPool, StockPoolStock
from core.services.pool_change_service import compute_digest

logger = logging.getLogger(__name__)

DEFAULT_DETECT_CONFIG = {
    "enabled": False,
    "daily_at": "16:30",
    "index_enabled": False,
    "index_weekday": 6,
    # 指数池 synced_at 陈旧阈值（自然日）：周度同步下 10 天足够宽；
    # /health 与自检共用这一口径（同时给「从未同步」留独立告警）。
    "index_stale_days": 10,
    # 权重快照池：默认关，配置显式打开后按交易日 daily_at 增量刷新。
    "snapshot_enabled": False,
    "snapshot_parquet": "",
}

# 进程内当日判重（daemon 单实例）；单测用 reset_probe_state 清理。
_probe_state: Dict[str, str] = {}


def reset_probe_state() -> None:
    _probe_state.clear()


def _parse_hm(raw, default: str) -> tuple:
    try:
        hh, mm = str(raw or "").strip().split(":")
        hh, mm = int(hh), int(mm)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except (TypeError, ValueError):
        pass
    hh, mm = default.split(":")
    return int(hh), int(mm)


def detect_settings(overrides: Optional[dict] = None) -> dict:
    """读 ``pool_change_detect`` 配置；缺省/非法回退默认（enabled 默认 false）。"""
    cfg = dict(DEFAULT_DETECT_CONFIG)
    if overrides is None:
        try:
            from core.config import load_config
            section = (load_config() or {}).get("pool_change_detect")
        except Exception:  # noqa: BLE001 — 配置读不到就按默认（关闭）
            logger.debug("池变更探测配置读取失败，使用默认值", exc_info=True)
            section = None
        overrides = section if isinstance(section, dict) else {}
    cfg["enabled"] = bool(overrides.get("enabled", False))
    cfg["daily_at"] = str(overrides.get("daily_at") or "16:30")
    cfg["daily_at_hm"] = _parse_hm(cfg["daily_at"], "16:30")
    cfg["index_enabled"] = bool(overrides.get("index_enabled", False))
    try:
        cfg["index_weekday"] = int(overrides.get("index_weekday", 6))
    except (TypeError, ValueError):
        cfg["index_weekday"] = 6
    if not 0 <= cfg["index_weekday"] <= 6:
        cfg["index_weekday"] = 6
    try:
        cfg["index_stale_days"] = max(1, int(overrides.get(
            "index_stale_days", DEFAULT_DETECT_CONFIG["index_stale_days"])))
    except (TypeError, ValueError):
        cfg["index_stale_days"] = DEFAULT_DETECT_CONFIG["index_stale_days"]
    cfg["snapshot_enabled"] = bool(overrides.get("snapshot_enabled", False))
    cfg["snapshot_parquet"] = str(overrides.get("snapshot_parquet") or "")
    return cfg


# ------------------------------------------------------------------ 告警 CRUD

def record_alert(
    db: Session, pool_id: int, source: str, added, removed, digest: Optional[str],
    note: Optional[str] = None,
) -> bool:
    """幂等写 pending 告警：同池 + 同 digest + 仍 pending 不重复写。

    ``note``（2026-12-25）为可选文字说明：截面守卫拒绝写入时写「本次数/名义/
    阈值」，其它来源保持 NULL（兼容老告警）。
    返回 True 表示新增了一条。不 commit，由调用方统一提交。
    """
    exists = (db.query(PoolChangeAlert)
              .filter(PoolChangeAlert.pool_id == pool_id,
                      PoolChangeAlert.status == "pending",
                      PoolChangeAlert.digest == digest)
              .first())
    if exists is not None:
        return False
    db.add(PoolChangeAlert(
        pool_id=pool_id, source=source, digest=digest,
        added=list(added or []), removed=list(removed or []),
        status="pending", detected_at=datetime.now(), note=note,
    ))
    db.flush()
    return True


def list_alerts(db: Session, status: Optional[str] = None,
                limit: int = 50) -> List[dict]:
    """告警列表（新→旧），带池名/code 便于前端展示。"""
    q = (db.query(PoolChangeAlert, StockPool)
         .join(StockPool, PoolChangeAlert.pool_id == StockPool.id))
    if status:
        q = q.filter(PoolChangeAlert.status == status)
    rows = (q.order_by(PoolChangeAlert.detected_at.desc())
            .limit(limit).all())
    return [{
        "id": a.id, "pool_id": a.pool_id,
        "pool_code": p.code, "pool_name": p.name,
        "source": a.source, "status": a.status,
        "digest": a.digest, "added": a.added or [], "removed": a.removed or [],
        "note": a.note,
        "detected_at": a.detected_at, "resolved_at": a.resolved_at,
    } for a, p in rows]


def resolve_alert(db: Session, alert_id: int) -> bool:
    """消解一条 pending 告警（落地确认/人工忽略）。返回是否命中。"""
    a = db.get(PoolChangeAlert, alert_id)
    if a is None or a.status != "pending":
        return False
    a.status = "resolved"
    a.resolved_at = datetime.now()
    db.flush()
    return True


def resolve_alerts_for_pool(db: Session, pool_id: int,
                            *, source: Optional[str] = None) -> int:
    """落地成功后消解该池 pending 告警，返回消解条数。

    ``source``：只消解该来源的告警（``None`` = 全部来源，旧行为）。
    """
    q = db.query(PoolChangeAlert).filter(PoolChangeAlert.pool_id == pool_id,
                                        PoolChangeAlert.status == "pending")
    if source is not None:
        q = q.filter(PoolChangeAlert.source == source)
    rows = q.all()
    for a in rows:
        a.status = "resolved"
        a.resolved_at = datetime.now()
    db.flush()
    return len(rows)


# ------------------------------------------------------------------ 探测逻辑

def probe_tdx_pools(
    db: Session, *, probe: Optional[Callable[[str], List[dict]]] = None,
) -> dict:
    """只读探测所有本地已同步的通达信池源头成分，差异写 pending 告警。

    ``probe(code)`` 返回 ``[{"stock_code", "stock_name"}, ...]``；默认用 TQData。
    只写 PoolChangeAlert，不改成分表 / stock_pools.digest / 版本。
    """
    if probe is None:
        from core.tq.data import TQData
        tq = TQData()
        probe = lambda code: tq.get_pool_stocks(code)  # noqa: E731

    # 本地通达信池：source 为空（旧通达信板块）或 'tdx'，排除内部 SEL_ 池
    pools = (db.query(StockPool)
             .filter(StockPool.synced_at.isnot(None))
             .all())
    pools = [p for p in pools
             if (p.source is None or p.source == "tdx")
             and not str(p.code or "").startswith("SEL_")]
    probed = alerts = 0
    for p in pools:
        try:
            source_rows = probe(p.code) or []
            src_codes = sorted({str(s.get("stock_code")).strip()
                                for s in source_rows if s.get("stock_code")})
            src_digest = compute_digest(src_codes)
            old_codes = {
                r[0] for r in db.query(StockPoolStock.stock_code)
                .filter(StockPoolStock.pool_id == p.id).all()
            }
            if not str(p.member_digest or "").strip():
                # 老库没有指纹时，以当前已落库成分建立基线。不能拿空字符串
                # 与源头指纹比较，否则成分完全没变也会生成 added/removed
                # 都为空的 pending 告警。
                p.member_digest = compute_digest(sorted(old_codes))
                db.flush()
            if src_digest == p.member_digest:
                continue
            probed += 1
            added = sorted(set(src_codes) - old_codes)
            removed = sorted(old_codes - set(src_codes))
            if record_alert(db, p.id, "tdx_detect", added, removed, src_digest):
                alerts += 1
        except Exception:  # noqa: BLE001 — 单池探测失败不影响其它池
            logger.warning("通达信池 %s 成分探测失败（跳过）", p.code, exc_info=True)
    db.commit()
    return {"probed": probed, "alerts": alerts}


def probe_index_pools(
    db: Session, *, index_sync_fn=None,
) -> dict:
    """指数池客观调样：调同步自动落地，成功后消解该池 pending 告警。

    被截面守卫拒绝（``status='rejected'``）的池**不消解**告警：本次没有落地任何
    事实，旧成分仍在，待确认状态必须保留给人看。
    """
    if index_sync_fn is None:
        from core.services.index_pool_service import sync_index_pools
        index_sync_fn = sync_index_pools
    results = index_sync_fn(db)  # 内部已 commit
    resolved = 0
    rejected = 0
    for r in results or []:
        if r.get("status") == "rejected":
            rejected += 1
            continue
        pid = r.get("id")
        if pid:
            resolved += resolve_alerts_for_pool(db, pid)
    db.commit()
    return {"synced": len(results or []) - rejected,
            "resolved": resolved, "rejected": rejected}


# ------------------------------------------------------------------ 调度器

class PoolChangeDetectScheduler:
    """进程内 daemon（60s 轮询）：交易日 16:30 后探通达信池/刷新快照池，周日探指数池。"""

    def __init__(self, *, cfg_provider=None, session_factory=None, now_fn=None,
                 is_trading_day_fn=None, probe=None, index_sync_fn=None,
                 snapshot_refresh_fn=None, interval_seconds: float = 60.0):
        import threading
        self._cfg = cfg_provider or detect_settings
        if session_factory is None:
            from core.db import SessionLocal
            session_factory = SessionLocal
        self._session_factory = session_factory
        if now_fn is None:
            from core.engine.live.timing import now_shanghai
            now_fn = now_shanghai
        self._now = now_fn
        if is_trading_day_fn is None:
            from core.tq.gate import is_trading_day
            is_trading_day_fn = is_trading_day
        self._is_trading_day = is_trading_day_fn
        self._probe = probe
        self._index_sync_fn = index_sync_fn
        self._snapshot_refresh_fn = snapshot_refresh_fn
        self._interval = max(float(interval_seconds), 5.0)
        self._stop = __import__("threading").Event()
        self._thread = None
        self._lock = __import__("threading").Lock()

    def start(self) -> None:
        import threading
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="pool-change-detect-scheduler", daemon=True)
            self._thread.start()
            cfg = self._cfg()
            logger.info("股票池变更探测调度已启动（enabled=%s, daily_at=%s, "
                        "index_enabled=%s, snapshot_enabled=%s）",
                        cfg["enabled"], cfg["daily_at"], cfg["index_enabled"],
                        cfg["snapshot_enabled"])

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.maybe_run()
            except Exception:  # noqa: BLE001 — 调度失败不得拖垮进程
                logger.exception("股票池变更探测调度异常（下轮重试）")
            if self._stop.wait(self._interval):
                break

    def maybe_run(self) -> Optional[dict]:
        """单次检查：未启用/未到点/非交易日/当日已探 → None。"""
        cfg = detect_settings(self._cfg())
        if not cfg["enabled"]:
            return None
        now = self._now()
        out: dict = {}
        today = now.date().isoformat()

        # 通达信池：交易日 daily_at 后探测
        trading_day = self._is_trading_day(now.date())
        if ((now.hour, now.minute) >= cfg["daily_at_hm"]
                and trading_day
                and _probe_state.get("tdx") != today):
            # 各分支独立容错（2026-12-22）：任一分支异常不得中断本轮其余分支，
            # 且当日判重照常推进，避免同一异常每分钟重试刷日志。
            try:
                with self._session_factory() as db:
                    out["tdx"] = probe_tdx_pools(db, probe=self._probe)
            except Exception:  # noqa: BLE001
                logger.warning("通达信池变更探测失败（不影响指数池/快照池）",
                               exc_info=True)
            finally:
                _probe_state["tdx"] = today

        # 权重快照池：本地文件增量刷新（无 TQ 块，不占 TQ 通道）
        if (cfg["snapshot_enabled"]
                and (now.hour, now.minute) >= cfg["daily_at_hm"]
                and trading_day
                and _probe_state.get("snapshot") != today):
            refresh_fn = self._snapshot_refresh_fn
            if refresh_fn is None:
                from core.services.snapshot_pool_refresh import refresh_snapshot_pools
                refresh_fn = refresh_snapshot_pools
            try:
                with self._session_factory() as db:
                    out["snapshot"] = refresh_fn(db)
            except Exception:  # noqa: BLE001
                logger.warning("权重快照池刷新失败（不影响其它分支）", exc_info=True)
            finally:
                _probe_state["snapshot"] = today

        # 指数池：指定星期几探测（客观调样自动落地）
        if (cfg["index_enabled"]
                and now.weekday() == cfg["index_weekday"]
                and (now.hour, now.minute) >= cfg["daily_at_hm"]
                and _probe_state.get("index") != today):
            try:
                with self._session_factory() as db:
                    out["index"] = probe_index_pools(
                        db, index_sync_fn=self._index_sync_fn)
            except Exception:  # noqa: BLE001
                logger.warning("指数池变更探测失败（不影响其它分支）", exc_info=True)
            finally:
                _probe_state["index"] = today

        return out or None
