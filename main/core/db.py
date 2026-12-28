import logging
import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Dict, Optional
from sqlalchemy import create_engine, event
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from core.config import app_root, is_frozen_app, load_config, use_app_root

logger = logging.getLogger(__name__)

# 锚定到 main/ 目录（本文件位于 main/core/db.py），让 sqlite_path 无论
# 从哪个 cwd 启动都解析到同一绝对路径，消除对进程工作目录的依赖。
_MAIN_DIR = Path(__file__).resolve().parent.parent


def _pytest_db_override() -> Optional[str]:
    """pytest 进程且未显式给 ``TQ_DB_PATH`` 时，强制一个临时库路径。

    背景（2026-12-01）：生产 ``main/data/dev.db`` 里出现了
    ``chan_order_sheet id=1（000333 / 端到端测试样本 / operator=e2e-test）``——
    某次「在 pytest 里跑、但没走 core/tests/conftest.py（rootdir 不同/单文件直跑）
    且 TQ_DB_PATH 缺失」的运行按 ``database.sqlite_path`` 回落到了生产库并写入。
    这里在解析源头兜底：只要检测到 pytest 环境，就不允许落到生产库。
    显式 ``TQ_DB_PATH`` 优先，conftest 会给出每进程唯一的临时文件。
    """
    if os.environ.get("PYTEST_CURRENT_TEST") is None and "pytest" not in sys.modules:
        return None
    if os.environ.get("TQ_DB_PATH"):
        return None
    if os.environ.get("TQ_DB_ALLOW_PROD_IN_TESTS") == "1":
        return None
    return str(Path(tempfile.gettempdir()) / ("tq_test_%d.db" % os.getpid()))


def _db_path() -> Path:
    """数据库路径：优先 config.yaml，fallback 到应用根目录（可写）。

    ``TQ_DB_PATH`` 可显式覆盖（测试/演练用）：测试进程把它指到临时文件后，
    任何走 ``SessionLocal`` 的 lifespan 逻辑（含 ``init_db``）都碰不到生产 dev.db。
    相对路径锚定规则与 config.yaml 的 ``sqlite_path`` 完全一致。
    """
    override = os.environ.get("TQ_DB_PATH") or _pytest_db_override()
    if override:
        p = Path(override)
        if not p.is_absolute():
            p = (app_root() if use_app_root() else _MAIN_DIR) / p
        return p
    cfg = load_config()
    sqlite_path = cfg.get("database", {}).get("sqlite_path", "data/dev.db")
    p = Path(sqlite_path)
    if not p.is_absolute():
        # 打包版锚到 app_root()：安装目录不可写时自动落到 %LOCALAPPDATA%，
        # 避免 SQLite 在只读目录下建库失败。
        p = (app_root() if use_app_root() else _MAIN_DIR) / p
    return p


_db_file = _db_path()
SQLALCHEMY_DATABASE_URL = f"sqlite:///{_db_file.as_posix()}"


def _pool_settings() -> dict:
    """连接池参数（``database`` 段可配，默认 15 + 25 溢出 + 借出前探活）。

    2026-11-30 实盘实证：默认 5+10=15 条连接在开盘突发即被占满，实盘 tick、
    ``/api/live/*``、健康总览全部 `QueuePool limit ... reached` 超时，账户快照
    从 5s 节拍掉到十几分钟一条。上限放大到 15+25，并打开借出追踪（见
    ``pool_status``）以便下次复现能直接指到具体调用栈。
    """
    try:
        cfg = (load_config() or {}).get("database", {}) or {}
    except Exception:  # noqa: BLE001 — 配置读取失败不得阻断引擎创建
        cfg = {}

    def _int(key: str, default: int) -> int:
        try:
            val = int(cfg.get(key, default))
        except (TypeError, ValueError):
            return default
        return val if val > 0 else default

    return {
        "pool_size": _int("pool_size", 15),
        "max_overflow": _int("max_overflow", 25),
        "pool_pre_ping": bool(cfg.get("pool_pre_ping", True)),
        "track_checkouts": bool(cfg.get("track_checkouts", True)),
    }


_POOL_CFG = _pool_settings()

#: 连接池观测：计数 + 「谁借出没还」的现场（线程名 + 精简调用栈）。
_STATS_LOCK = threading.Lock()
_COUNTERS = {"checkouts": 0, "checkins": 0, "timeouts": 0}
_CHECKOUTS: Dict[int, dict] = {}


class TrackedQueuePool(QueuePool):
    """QueuePool + 取连接超时计数（只计数，不改变取/还语义）。"""

    def _do_get(self):  # noqa: D401 — SQLAlchemy 内部钩子
        try:
            return super()._do_get()
        except SATimeoutError:
            with _STATS_LOCK:
                _COUNTERS["timeouts"] += 1
            raise


engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 5},
    poolclass=TrackedQueuePool,
    pool_size=_POOL_CFG["pool_size"],
    max_overflow=_POOL_CFG["max_overflow"],
    pool_pre_ping=_POOL_CFG["pool_pre_ping"],
)
SessionLocal = sessionmaker(bind=engine)

#: 进程内「长耗时库任务」互斥闸：自动备份（VACUUM INTO 长读事务）、增量回测
#: （跨计算的写事务）、宽库构建（selection_wide_build 批量写宽库）与投资看板
#: 自动刷新（board_auto_refresh 批量写行业/个股快照）均由后台调度线程触发，
#: 盘后补跑同分钟撞车时会抢 SQLite 写锁（busy_timeout 5s 超时报
#: database is locked，2026-11-20 / 2026-12-28 冒烟实测）。
#: 约定：仅在各任务的**最外层入口**（调度器 / API）非阻塞抢闸，执行体不再嵌套抢闸；
#: 抢不到就让本轮调度跳过（下轮重试）或 API 返回 busy，四类任务永不同时运行，
#: 避免等待 5s 后报 database is locked。闸只保护长耗时维护任务，不介入实盘订单/撮合路径。
MAINTENANCE_GATE = threading.Lock()


@event.listens_for(engine, "connect")
def _enable_sqlite_fk(dbapi_conn, connection_record):
    """SQLite 逐连接 PRAGMA：外键约束 + WAL 日志 + 写锁等待（#9）。

    foreign_keys=ON 让 ondelete CASCADE/RESTRICT 生效（默认关闭）；
    journal_mode=WAL 读写不互斥，SSE 推送/轮询读与回测写并发时不再互相阻塞；
    busy_timeout=5000ms 写锁冲突时等待 5s 再报 database is locked。
    """
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


_SKIP_STACK_FILES = ("db.py", "sqlalchemy", "session.py", "orm\\", "orm/")


@event.listens_for(engine, "checkout")
def _on_checkout(dbapi_conn, connection_record, connection_proxy):
    """记录每次借出：线程名 + 精简调用栈（用于定位「借出不还」）。"""
    with _STATS_LOCK:
        _COUNTERS["checkouts"] += 1
        if not _POOL_CFG["track_checkouts"] or len(_CHECKOUTS) > 400:
            return
        frames = []
        for frame in traceback.extract_stack(limit=18)[:-1]:
            name = os.path.basename(frame.filename)
            if any(key in frame.filename for key in _SKIP_STACK_FILES):
                continue
            frames.append("%s:%d in %s" % (name, frame.lineno, frame.name))
        _CHECKOUTS[id(dbapi_conn)] = {
            "at": time.time(),
            "thread": threading.current_thread().name,
            "stack": frames[-8:],
        }


@event.listens_for(engine, "checkin")
def _on_checkin(dbapi_conn, connection_record):
    with _STATS_LOCK:
        _COUNTERS["checkins"] += 1
        _CHECKOUTS.pop(id(dbapi_conn), None)


def pool_status(top: int = 5) -> dict:
    """只读连接池状态：in_use / idle / overflow / 超时次数 / 最久借出栈。

    供 ``GET /api/system/db-pool`` 长期观测；``oldest`` 里每条都带线程名与
    调用栈，能直接回答「谁借了连接没还」。
    """
    now = time.time()
    with _STATS_LOCK:
        counters = dict(_COUNTERS)
        leased = [(now - info["at"], info) for info in _CHECKOUTS.values()]
    leased.sort(key=lambda item: -item[0])
    pool = engine.pool

    def _safe(fn_name: str):
        try:
            return getattr(pool, fn_name)()
        except Exception:  # noqa: BLE001 — 观测接口不得因池实现差异报错
            return None

    return {
        "pool_class": type(pool).__name__,
        "configured": {
            "size": _POOL_CFG["pool_size"],
            "max_overflow": _POOL_CFG["max_overflow"],
            "pre_ping": _POOL_CFG["pool_pre_ping"],
            "track_checkouts": _POOL_CFG["track_checkouts"],
        },
        "in_use": counters["checkouts"] - counters["checkins"],
        "checked_out": _safe("checkedout"),
        "idle": _safe("checkedin"),
        "overflow": _safe("overflow"),
        "timeout_errors": counters["timeouts"],
        "checkouts_total": counters["checkouts"],
        "checkins_total": counters["checkins"],
        "oldest": [
            {
                "held_seconds": round(age, 1),
                "thread": info["thread"],
                "stack": info["stack"],
            }
            for age, info in leased[:max(0, int(top))]
        ],
    }


def _current_revisions() -> list:
    """只读读取当前 alembic 版本集合（空库返回空列表）。"""
    from alembic.runtime.migration import MigrationContext

    with engine.connect() as conn:
        return sorted(MigrationContext.configure(conn).get_current_heads())


def _alembic_revisions() -> str:
    """只读读取当前 alembic 版本（多 head 用逗号拼接），供启动迁移日志取证。"""
    current = _current_revisions()
    return ",".join(current) if current else "空"


def init_db():
    """启动期数据库门禁 + 迁移（Alembic upgrade head），替代原 create_all。

    - **版本门禁**：库版本是本地迁移图祖先 → 迁移；等于 head → 直接启动；
      不属于本地迁移图（更新版本迁移过）→ 抛 ``DatabaseVersionError`` 拒绝启动，
      绝不自动 downgrade（见 ``core.db_upgrade``）。
    - **升级快照校验**：安装器数据处置页勾选数据组后会写
      ``data/upgrade/pending.json``（整库快照）。迁移前从快照读基线（用户表数 +
      五张实盘表行数），勾选实盘组时迁移后行数必须与安装前一致，否则原子还原
      快照并报错；迁移后再按勾选清理未保留的数据组（不删表、不删库）。

    审计 #22：schema 变更必须全部走迁移链而非旁路建表，避免 create_all 与迁移链漂移。
    已迁移到 head 的库是 no-op；迁移失败则抛异常阻止应用启动（fail fast）。

    测试进程必须设置 ``TQ_INIT_DB_DISABLED=1`` 跳过——否则 ``with TestClient(app)``
    的 lifespan 会把真实 dev.db 静默升级（2026-11-20 12:35 实证：测试进程把生产库
    从 g4a5b6c7d8e9 迁到 h5b6c7d8e9f0）。

    注意：刻意不加载 alembic.ini —— 否则 env.py 会执行 fileConfig()，其默认
    disable_existing_loggers=True 会禁用 core.* 等业务 logger，污染运行期日志与测试 caplog。
    用无参 Config + 绝对路径显式指定 script_location/prepend_sys_path；
    url 由 alembic/env.py 的 _db_url() 从 config.yaml / TQ_DB_PATH 读取并锚定 main/
    （与 db.py 同源），因此无需 ini 的其余配置。
    """
    if os.environ.get("TQ_INIT_DB_DISABLED") == "1":
        return

    import sys

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from core import db_upgrade

    # 手动把 main/ 加入 sys.path：不依赖 alembic 的 prepend_sys_path（无 ini 时其
    # legacy 分割会把 Windows 盘符 D: 误切，见 alembic DeprecationWarning）。
    if str(_MAIN_DIR) not in sys.path:
        sys.path.insert(0, str(_MAIN_DIR))

    cfg = Config()
    script_dir = _MAIN_DIR / "alembic"
    if is_frozen_app():
        # 打包版：迁移脚本随安装目录分发（不是数据目录），优先取 exe 同级 alembic/
        packaged = Path(sys.argv[0]).resolve().parent / "alembic"
        if (packaged / "env.py").exists():
            script_dir = packaged
    cfg.set_main_option("script_location", str(script_dir))

    # 安装器标记必须先处理：目标数据根为空时用旧库快照接入，绝不能静默建空库。
    marker = db_upgrade.read_pending_marker()
    if marker is not None:
        db_upgrade.prepare_target_database(_db_file, marker)

    current = _current_revisions()
    script = ScriptDirectory.from_config(cfg)
    status = db_upgrade.classify_revisions(script, current)
    if status == "newer":
        message = db_upgrade.version_mismatch_message(current, script.get_heads())
        logger.error("init_db：%s", message)
        raise db_upgrade.DatabaseVersionError(message)

    baseline = None
    if marker is not None:
        baseline = db_upgrade.baseline_from_marker(marker)
        logger.warning(
            "init_db：检测到安装器升级快照 %s（用户表 %s，实盘行数 %s）；"
            "迁移后将按勾选组校验/清理",
            marker.get("snapshot"), baseline.get("table_count"),
            baseline.get("rows"))

    before = ",".join(current) if current else "空"
    if status == "ancestor":
        try:
            command.upgrade(cfg, "head")
        except Exception:
            if marker is not None:
                db_upgrade.restore_snapshot(_db_file, str(marker.get("snapshot") or ""))
                logger.error(
                    "init_db：迁移失败，已原子还原升级前快照 %s",
                    marker.get("snapshot"))
            raise
        after = _alembic_revisions()
        # 自动迁移必须留痕：否则「库怎么变了」只能靠 alembic 的 console 日志
        # （pytest 下没有 FileHandler，真实迁移会完全无痕）。
        logger.warning("init_db：启动自动迁移 %s → %s（已对齐 head）", before, after)
    else:
        logger.info("init_db：数据库已在 head（%s），直接启动", before)

    if marker is not None and baseline is not None:
        db_upgrade.verify_and_restore(_db_file, marker, baseline)
        logger.info(
            "init_db：升级后校验通过（用户表 %s；实盘五表 %s）",
            baseline.get("table_count"), baseline.get("rows"))
        from core import base_data, data_groups

        checked = data_groups.normalize_groups(marker.get("groups"))
        try:
            source = base_data.apply_seed_priority(
                _db_file, Path(_db_file).parent.parent, "selection" in checked)
            logger.warning("init_db：随包基础数据处置：%s", source)
            base_data.record_applied(Path(_db_file).parent.parent, source)
        except Exception:  # noqa: BLE001 — 基础数据补齐失败不阻断启动（本地会重算）
            logger.exception("init_db：随包基础数据处置失败，继续启动")
        try:
            summary = db_upgrade.apply_group_selection(_db_file, marker)
            logger.warning(
                "init_db：数据组处置完成（保留 %s；清空表 %s；归档 %d 项）",
                summary.get("checked"),
                {k: len(v) for k, v in (summary.get("deleted_tables") or {}).items()},
                len(summary.get("archived") or []))
        except db_upgrade.UpgradeVerificationError:
            # 依赖缺失已还原快照：保留标记，拒绝启动（不能清标记继续跑）
            logger.exception("init_db：数据组依赖校验失败，已还原升级前快照")
            raise
        except Exception:  # noqa: BLE001 — 清理失败保留标记，下次启动重试
            logger.exception(
                "init_db：数据组清理失败，保留升级标记 %s 待下次启动重试",
                marker.get("_marker_path"))
        else:
            db_upgrade.clear_pending_marker(marker)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
