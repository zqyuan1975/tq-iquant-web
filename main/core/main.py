from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from contextlib import asynccontextmanager
import asyncio
import logging
import os

from core.db import init_db, SessionLocal
from core.config import ensure_shanghai_timezone, load_config
from core.version import APP_VERSION
from core.api.stock_pools import pools_alias_router, router as stock_pools_router
from core.api.corporate_actions import router as corporate_actions_router
from core.api.formulas import router as formulas_router
from core.api.strategies import router as strategies_router
from core.api.backtest import router as backtest_router
from core.api.live import router as live_router
from core.api.live import autostart_live_sessions as _autostart_live_sessions
from core.api.system import router as system_router
from core.api.status import router as status_router
from core.api.tdx import router as tdx_router
from core.api.incremental import router as incremental_router
from core.api.market_gate import router as market_gate_router
from core.api.capital import router as capital_router
from core.api.pairing import router as pairing_router
from core.api.investment_board import router as investment_board_router
from core.api.selection import router as selection_router
from core.api.tdx_gate import router as tdx_gate_router
from core.api.kline_coverage import router as kline_coverage_router
from core.api.data_observability import router as data_observability_router
from core.api.live_position_scope import router as live_position_scope_router
from core.api.chan import router as chan_router
from core.api.chan_timetable import router as chan_timetable_router
from core.api.index_enhancement import router as index_enhancement_router
from core.tq.gate import TDXConnectionError, TDXLockTimeout, TdxTaskBlocked
from core.logging_config import setup_logging
from core.services.backtest_service import (
    recover_stale_running_backtests, recover_stale_running_batch_runs,
)
from core.services.live_service import (
    ENGINES, DecisionArchiveScheduler, recover_stale_running_live_sessions,
)
from core.engine.live.engine_watchdog import (
    EngineWatchdog, record_channel_decision,
)
from core.services.backup_service import BackupScheduler
from core.services.corporate_action_sync import CorporateActionSyncScheduler
from core.services.pool_change_detect import PoolChangeDetectScheduler
from core.services.board_auto_refresh import BoardAutoRefreshScheduler
from core.services.baseline_auto_reset import BaselineAutoResetScheduler
from core.services.incremental_backtest import IncrementalBacktestScheduler
from core.selection.wide_build import SelectionWideBuildScheduler
from core.services.auto_shutdown import arm as arm_auto_shutdown
from core import runtime


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    # 时区口径收口：启动期把进程时区钉到 Asia/Shanghai（tzset 可用时真正生效），
    # 并把结果写进启动日志。系统时区非上海只告警、不阻止启动——边界判定另有
    # now_shanghai()/today_shanghai() 兜底（不依赖本机时区）。
    try:
        _tz = ensure_shanghai_timezone()
        logger.info(
            "时区口径：边界按 %s 计算，进程时区 %s（applied=%s）",
            _tz["effective"]["label"], _tz["process"]["label"], _tz["applied"])
        if _tz.get("warning"):
            logger.warning("%s", _tz["warning"])
    except Exception:  # noqa: BLE001 — 时区设置失败不得阻断启动
        logger.warning("启动期时区设置异常（已忽略，边界仍按 now_shanghai 计算）",
                       exc_info=True)
    # 记录本次进程的实际监听端口 / pid / 版本到 data/runtime/server.json：
    # 打包版端口动态（8888~8898），自愈父进程与第二次双击都靠它找到本实例。
    runtime.mark_serving(runtime.resolve_bound_port())
    init_db()
    # 条件选股种子：仅封装版、仅宽库为空的首次启动导入一次；已有数据绝不覆盖，
    # 单事务失败整体回滚。导入失败只告警，不阻断交易主服务。
    try:
        from core.selection.seed_import import ensure_seed_imported
        seed_result = ensure_seed_imported()
        if seed_result.get("status") == "no_seed":
            logger.info("条件选股种子：未随包提供（跳过）")
    except Exception:  # noqa: BLE001 — 种子导入失败不得阻断启动
        logger.warning("条件选股种子导入失败（已回滚，忽略）", exc_info=True)
    # 业务种子（组合策略 + 已完成回测）：仅封装版、仅业务主表为空的首次启动导入；
    # 依赖上一步选股种子已按 code 建好股票池（池 id 重映射）。已有数据绝不覆盖，
    # 单事务失败整体回滚。导入失败只告警，不阻断交易主服务。
    try:
        from core.business.seed_import import ensure_business_seed_imported
        biz_result = ensure_business_seed_imported()
        if biz_result.get("status") == "no_seed":
            logger.info("业务种子：未随包提供（跳过）")
    except Exception:  # noqa: BLE001 — 业务种子导入失败不得阻断启动
        logger.warning("业务种子导入失败（已回滚，忽略）", exc_info=True)
    # 源码模式运行期数据目录统一（一次性）：旧仓库根 data/ 下的体检游标等
    # 持久 runtime 文件迁到 main/data（与 DB 同目录），原文件留 .bak。打包/
    # TQ_APP_ROOT 模式新旧同目录，自动 no-op。失败只告警，不阻断启动。
    if os.environ.get("TQ_DATA_DIR_MIGRATION_DISABLED") == "1":
        logger.info("runtime 数据目录迁移已禁用（TQ_DATA_DIR_MIGRATION_DISABLED=1）")
    else:
        try:
            moved = runtime.migrate_legacy_data_files()
            if moved:
                logger.warning("runtime 数据目录迁移完成：%s", moved)
        except Exception:  # noqa: BLE001 — 迁移失败不得阻断启动
            logger.warning("runtime 数据目录迁移失败（忽略，不影响启动）",
                           exc_info=True)
    # P1-3：桥地址启动校验（不阻断）。live 腿端口与配置声明的现网端口（simulation
    # 腿，缺省 8790）不一致时记一条显式告警——历史默认给的是 8791 信用账户腿，
    # 实盘会持续连不上 QMT 桥。
    try:
        from core.config import iquant_live_port_mismatch
        _endpoint_warn = iquant_live_port_mismatch()
        if _endpoint_warn:
            logger.warning("%s", _endpoint_warn)
    except Exception:  # noqa: BLE001 — 校验失败不得阻断启动
        logger.warning("iquant_bridge live 端点校验异常（已忽略）", exc_info=True)
    # P2-10：告警待发队列恢复（未启用 notify 时零副作用）。上次进程遇到飞书限频
    # 落盘的告警在这里继续投递，不依赖下一条新告警触发发送线程。
    try:
        from core.services.notify_service import get_notifier
        get_notifier().start()
    except Exception:  # noqa: BLE001 — 告警恢复失败不得阻断启动
        logger.warning("notify 待发队列恢复异常（已忽略）", exc_info=True)
    # L5：启动版本校验（默认关闭）。只读比对 alembic_version 与代码 head，
    # 不执行任何迁移；开关关闭时无日志、零副作用。
    try:
        from core.services import upgrade_service
        upgrade_service.startup_check()
    except Exception:  # noqa: BLE001 — 版本校验失败不得阻断启动
        logger.warning("启动版本校验异常（已忽略）", exc_info=True)
    # 打包版启用自动退出：浏览器标签页全部关闭后自动退出进程，避免残留占用端口。
    # 自愈子进程（--serve）必须常驻，不做「关标签页即退出」，否则父进程会反复重启。
    if _is_frozen() and not runtime.auto_shutdown_suppressed():
        arm_auto_shutdown()
        logger.info("打包模式：已启用自动退出（全部标签页关闭后自动退出）")
    # #5: 清理上次进程崩溃/重启残留的僵尸 running 回测记录（同步内联执行，
    # 正常退出不残留 running；残留即崩溃）。统一标 failed + 附说明，避免前端
    # 永久显示"运行中"且无法重新发起（_BACKTEST_LOCK 是进程内锁，重启已释放）。
    with SessionLocal() as db:
        n = recover_stale_running_backtests(db)
        if n:
            logger.warning("启动恢复：%d 条僵尸 running 回测已标记 failed", n)
        # 批量任务 run（walk-forward / 参数微扰）同理：崩溃残留 running 会导致
        # 面板永久"运行中"且删除被 409 守卫拦截。
        n2 = recover_stale_running_batch_runs(db)
        if n2:
            logger.warning("启动恢复：%d 条僵尸 running 批量任务（walk-forward/参数微扰）已标记 failed", n2)
        # 选股 run / 看板 run 僵尸恢复（2026-11-28 审计修复：同步计算进程中断
        # 会永久停留 running，前端"运行记录"恒显示刷新中）
        try:
            from core.services.selection_run_service import recover_stale_runs as _rec_sel
            from core.services.board_service import recover_stale_runs as _rec_board
            _ns = _rec_sel(db)
            if _ns:
                logger.warning("启动恢复：%d 条僵尸 running 选股 run 已标记 failed", _ns)
            _nb = _rec_board(db)
            if _nb:
                logger.warning("启动恢复：%d 条僵尸 running 看板 run 已标记 failed", _nb)
        except Exception:  # noqa: BLE001
            logger.warning("启动恢复：选股/看板僵尸 run 清理失败（忽略）", exc_info=True)
        # 实盘同类缺陷（2026-11-04 实证）：后端重启不会自动恢复引擎，但 DB 仍留
        # status=running → 工作台显示「运行中」而 bridge-status=not_running。
        # 冷启动时引擎注册表必为空，安全统一置 stopped（逐条日志留原因），
        # 由用户手动重新启动。
        if os.environ.get("TQ_LIVE_STALE_RECOVERY_DISABLED") == "1":
            # 测试进程专用开关：lifespan 走真实 SessionLocal，测试触发 lifespan
            # 会误把正在运行的实盘会话置 stopped（2026-11-19 09:45:27 实证）。
            logger.info(
                "僵尸实盘会话清理已禁用（TQ_LIVE_STALE_RECOVERY_DISABLED=1）")
        else:
            n3 = recover_stale_running_live_sessions(db)
            if n3:
                logger.warning("启动恢复：%d 个僵尸 running 实盘会话已置 stopped", n3)
        # L1 旧交接目录清理（2026-11-16）：把 ths_ui.work_dir 下非活跃会话的数字
        # 目录移入 {work_dir}/_archive/<日期>/（空目录删除）。当前 running/stopping
        # 会话目录与引擎注册表键一律保留（cursor 仍在被消费的目录绝不动）；
        # 失败只告警，不得阻断启动。
        if os.environ.get("TQ_HANDOFF_ARCHIVE_DISABLED") == "1":
            # 测试进程专用：conftest 把库切到临时文件后，这里读不到真实 running
            # 会话，会把正在消费的会话目录误判为陈旧并归档（cursor 断供）。
            logger.info("旧交接目录清理已禁用（TQ_HANDOFF_ARCHIVE_DISABLED=1）")
        else:
            try:
                from core.engine.live.file_handoff import archive_stale_session_dirs
                from core.services.live_service import ths_ui_config
                from core.models import LiveSession as _LiveSession
                active_ids = {
                    row.id for row in db.query(_LiveSession)
                    .filter(_LiveSession.status.in_(("running", "stopping"))).all()
                } | set(ENGINES.keys())
                archive_stale_session_dirs(ths_ui_config()["work_dir"], active_ids)
            except Exception:  # noqa: BLE001 — 清理失败只告警
                logger.warning("旧交接目录清理失败（忽略，不影响启动）", exc_info=True)
    # 进程内引擎存活监控（daemon 线程，30s 扫描）：只做「通道停摆 / 轮次卡住」
    # 的检测与告警（logger / SSE / live_decision_events），**不重启进程**——它随
    # 进程一起消失，没法救自己。进程级崩溃/无响应的自愈由 `--supervise` 父进程
    # （core/supervisor.py）负责，两者职责不重叠。
    watchdog = None
    try:
        # 通道类故障单次判定即落 live_decision_events（gate=channel_offline/
        # channel_recovered），几分钟闪断也能在库里查到（2026-11-13）。
        # unregister_fn：DB 已 stopped/stopping 而本进程引擎仍在跑（另一进程
        # 收到 stop 的错配，2026-11-18 实证）时，自愈把孤儿引擎移出注册表。
        # 仅异常分支触发；正常 stop 由路由同步置 _running=False，不会走到这里。
        watchdog = EngineWatchdog(
            lambda: ENGINES, persist_fn=record_channel_decision,
            unregister_fn=lambda sid: ENGINES.pop(sid, None))
        watchdog.start()
        logger.info("实盘引擎存活监控已启动（进程内，30s 扫描）")
    except Exception:  # noqa: BLE001 — 监控启动失败不得阻断主服务
        logger.exception("实盘引擎存活监控启动失败（主服务继续运行）")
        watchdog = None
    # 内嵌数据备份调度（daemon 线程，每日 backup.daily_at 默认 15:10）：
    # VACUUM INTO 一致性副本 + WAL 收敛；独立线程，不占用事件循环、不碰实盘锁。
    backup_scheduler = None
    if os.environ.get("TQ_BACKUP_SCHEDULER_DISABLED") == "1":
        logger.info("数据备份调度已禁用（TQ_BACKUP_SCHEDULER_DISABLED=1）")
    else:
        try:
            backup_scheduler = BackupScheduler()
            backup_scheduler.start()
            logger.info("数据备份调度已启动（进程内，每日定时）")
        except Exception:  # noqa: BLE001 — 备份调度失败不得阻断交易主服务
            logger.exception("数据备份调度启动失败（主服务继续运行）")
            backup_scheduler = None
    # 接缝续跑增量回测调度（daemon 线程，每日 15:10 续跑 + 每周双跑校验）：
    # 复用 DailyCloser 15:05 已取到的日线，不进 _BACKTEST_LOCK 队列。
    incr_scheduler = None
    if os.environ.get("TQ_INCREMENTAL_SCHEDULER_DISABLED") == "1":
        logger.info("增量回测调度已禁用（TQ_INCREMENTAL_SCHEDULER_DISABLED=1）")
    else:
        try:
            incr_scheduler = IncrementalBacktestScheduler()
            incr_scheduler.start()
            logger.info("增量回测调度已启动（进程内，每日续跑 + 每周双跑校验）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("增量回测调度启动失败（主服务继续运行）")
            incr_scheduler = None
    # 公司行为启动只读核对（2026-12-02）：只统计缺口/新鲜度并写独立状态文件
    # 与日志，零 TQ 调用、零业务写库。真正的补数在交易日 16:30 定时执行；
    # 启动补数由默认关闭的 corporate_action_sync.on_startup 显式开启。
    if os.environ.get("TQ_CORPORATE_ACTION_STARTUP_CHECK_DISABLED") == "1":
        logger.info("公司行为启动只读核对已禁用"
                    "（TQ_CORPORATE_ACTION_STARTUP_CHECK_DISABLED=1）")
    else:
        try:
            from core.services.corporate_action_sync import startup_readonly_check
            startup_readonly_check()
        except Exception:  # noqa: BLE001 — 核对失败不得阻断启动
            logger.warning("公司行为启动只读核对异常（已忽略，不影响启动）",
                           exc_info=True)
    # 名义成分数启动回填（2026-12-25）：``stock_pools.member_count`` 是由迁移新增
    # 的列，老库全为 NULL；回填原先只挂在同步路径与管理页列表里，启动后存量池一直
    # 是 NULL → 成分截面守卫/CSV 逐期校验拿不到参照值而空转。这里启动即幂等补齐
    # （只补 NULL、不覆盖已有值），口径取自源码元数据，无口径的池保留 NULL。
    if os.environ.get("TQ_POOL_MEMBER_COUNT_BACKFILL_DISABLED") == "1":
        logger.info("指数池名义成分数启动回填已禁用"
                    "（TQ_POOL_MEMBER_COUNT_BACKFILL_DISABLED=1）")
    else:
        try:
            from core.services.index_pool_service import (
                startup_backfill_member_counts)
            startup_backfill_member_counts()
        except Exception:  # noqa: BLE001 — 回填失败不得阻断启动
            logger.warning("指数池名义成分数启动回填异常（已忽略，不影响启动）",
                           exc_info=True)
    # 股票池成分/PIT 区间只读一致性检查（2026-12-22）：池里有票却没有任何
    # 开放区间时，PIT 闸门会永久拦住该票且无报错（静默失效）。这里只读 +
    # WARNING，不改库；修复由池同步路径 backfill_open_memberships 或数据阶段重导。
    if os.environ.get("TQ_POOL_MEMBERSHIP_CHECK_DISABLED") == "1":
        logger.info("股票池成分/PIT 区间一致性检查已禁用"
                    "（TQ_POOL_MEMBERSHIP_CHECK_DISABLED=1）")
    else:
        try:
            from core.services.stock_pool_service import (
                startup_membership_consistency_check)
            startup_membership_consistency_check()
        except Exception:  # noqa: BLE001 — 核对失败不得阻断启动
            logger.warning("股票池成分/PIT 区间一致性检查异常（已忽略，不影响启动）",
                           exc_info=True)
    # 公司行为自动同步（daemon 线程，交易日 16:30 后 P2 窗内只补缺失票）：
    # 复用覆盖清单做幂等，单票/基础设施失败都按 retry_cooldown_minutes 冷却重试；
    # 被 TQ 闸拒绝只退避不突破。启动只读核对不写库，也不会吞掉当日定时任务
    # （16:30 后重启且当日未成功时，定时线程下一轮仍补跑）。
    ca_sync_scheduler = None
    if os.environ.get("TQ_CORPORATE_ACTION_SYNC_SCHEDULER_DISABLED") == "1":
        logger.info("公司行为同步调度已禁用"
                    "（TQ_CORPORATE_ACTION_SYNC_SCHEDULER_DISABLED=1）")
    else:
        try:
            ca_sync_scheduler = CorporateActionSyncScheduler()
            ca_sync_scheduler.start()
            logger.info("公司行为同步调度已启动（进程内，交易日 16:30 后补缺失）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("公司行为同步调度启动失败（主服务继续运行）")
            ca_sync_scheduler = None
    # 股票池成分变更定时探测（daemon 线程，60s 轮询）：默认关闭，须在
    # config.yaml 的 pool_change_detect.enabled=true 才动作。开启后交易日 16:30
    # 只读探通达信池源头差异写 pending 告警（不落地，等用户确认）；指定星期
    # 探指数池客观调样自动落地。enabled=false 时线程空转、零副作用。
    pool_detect_scheduler = None
    if os.environ.get("TQ_POOL_CHANGE_DETECT_DISABLED") == "1":
        logger.info("股票池变更探测调度已禁用"
                    "（TQ_POOL_CHANGE_DETECT_DISABLED=1）")
    else:
        try:
            pool_detect_scheduler = PoolChangeDetectScheduler()
            pool_detect_scheduler.start()
            logger.info("股票池变更探测调度已挂载（默认关闭，"
                        "pool_change_detect.enabled=true 才动作）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("股票池变更探测调度启动失败（主服务继续运行）")
            pool_detect_scheduler = None
    # 决策事件过期归档调度（daemon 线程，每小时）：把超过
    # live.decision_archive_days（默认 7 天）仍 open 的非高危事件标为 archived，
    # 只移出「未处理」计数，不删除；<=0 时调度自身空转（maybe_run 直接返回）。
    archive_scheduler = None
    if os.environ.get("TQ_DECISION_ARCHIVE_SCHEDULER_DISABLED") == "1":
        logger.info("决策事件归档调度已禁用（TQ_DECISION_ARCHIVE_SCHEDULER_DISABLED=1）")
    else:
        try:
            archive_scheduler = DecisionArchiveScheduler()
            archive_scheduler.start()
            logger.info("决策事件归档调度已启动（进程内，每小时）")
        except Exception:  # noqa: BLE001 — 归档调度失败不得阻断交易主服务
            logger.exception("决策事件归档调度启动失败（主服务继续运行）")
            archive_scheduler = None
    # 投资看板自动刷新（daemon 线程，时点见 config.investment_board.auto_refresh：
    # 现网默认日线 09:05/16:10、30m 11:35/16:10）：只写 board_* 表，不碰实盘取数/
    # 下单/风控/回测主链；时点与开关见 config（日志按实际配置打印，避免文案漂移）。
    board_scheduler = None
    if os.environ.get("TQ_BOARD_AUTO_REFRESH_DISABLED") == "1":
        logger.info("投资看板自动刷新调度已禁用（TQ_BOARD_AUTO_REFRESH_DISABLED=1）")
    else:
        try:
            board_scheduler = BoardAutoRefreshScheduler()
            board_scheduler.start()
            _board_times = ", ".join(
                str(x) for x in (
                    load_config().get("investment_board", {})
                    .get("auto_refresh", {}) or {}
                ).get("times", []) or []) or "配置未设置"
            _board_times_30m = ", ".join(
                str(x) for x in (
                    load_config().get("investment_board", {})
                    .get("auto_refresh", {}) or {}
                ).get("times_30m", []) or []) or "配置未设置"
            logger.info("投资看板自动刷新调度已启动"
                        "（进程内，交易日日线 %s、30m %s）",
                        _board_times, _board_times_30m)
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("投资看板自动刷新调度启动失败（主服务继续运行）")
            board_scheduler = None
    # 选股内置宽库构建（daemon 线程）：交易日 15:30，P2 未放行则按配置退避；
    # run_id=wide-YYYYMMDD 跨重启判重；开关见 config.selection_wide_build.enabled。
    wide_build_scheduler = None
    if os.environ.get("TQ_SELECTION_WIDE_BUILD_SCHEDULER_DISABLED") == "1":
        logger.info("选股宽库构建调度已禁用"
                    "（TQ_SELECTION_WIDE_BUILD_SCHEDULER_DISABLED=1）")
    else:
        try:
            wide_build_scheduler = SelectionWideBuildScheduler()
            wide_build_scheduler.start()
            logger.info("选股宽库构建调度已启动（进程内，交易日 15:30）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("选股宽库构建调度启动失败（主服务继续运行）")
            wide_build_scheduler = None
    # 盘后对账重锚（daemon 线程，方案 B，默认关闭）：交易日 15:05 把基准/昨收/末值
    # 对齐到当日真实总资产，峰值 max(旧峰值, 当前净值) 不回撤；失败按配置退避重试，
    # 同一交易日同一组合只成功执行一次。开关见 config.live.baseline_auto_reset。
    baseline_scheduler = None
    if os.environ.get("TQ_BASELINE_AUTO_RESET_DISABLED") == "1":
        logger.info("盘后对账重锚调度已禁用（TQ_BASELINE_AUTO_RESET_DISABLED=1）")
    else:
        try:
            baseline_scheduler = BaselineAutoResetScheduler()
            baseline_scheduler.start()
            logger.info("盘后对账重锚调度已启动（进程内，默认关闭，见 config）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("盘后对账重锚调度启动失败（主服务继续运行）")
            baseline_scheduler = None
    # 缠论投研自动调度（daemon 线程，30 分钟 bar 收盘）：数据刷新 + 持仓止盈自动
    # 建单 + 盘中触发检测；14:30 bar 自动生成 OPEN 命令单（draft），人工确认/
    # 执行闸保留。开关见 config chan.scheduler_enabled（默认开；只产草稿，不自动下单）。
    if os.environ.get("TQ_CHAN_SCHEDULER_DISABLED") == "1":
        logger.info("缠论投研自动调度已禁用（TQ_CHAN_SCHEDULER_DISABLED=1）")
    else:
        try:
            from core.chan.chan_scheduler import ensure_started as _chan_sched_start
            _chan_sched_start()
            logger.info("缠论投研自动调度线程已拉起（enabled 见 chan.scheduler_enabled）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("缠论投研自动调度启动失败（主服务继续运行）")
    # 缠论在途单守护（2026-12-01）：submitted 单的回填/撤单/追价。此前只在「本
    # 进程执行过一笔单」时惰性启动 → 进程重启后在途单无人接管（不回填、不撤单、
    # 缠论持仓不更新，止损线跟着丢）。改为随主服务启动；非交易时段由
    # worker.in_live_session 闸住，不建 dispatcher、不碰柜台。
    try:
        from core.chan.chan_order_worker import ensure_started as _chan_worker_start
        _chan_worker_start()
        logger.info("缠论在途单守护线程已拉起（仅交易时段核对柜台）")
    except Exception:  # noqa: BLE001 — 守护失败不得阻断交易主服务
        logger.exception("缠论在途单守护启动失败（主服务继续运行）")
    # 缠论说明书 1.02 时间表（daemon 线程）：09:15-09:30 盘前体检、09:30-14:30
    # 每小时量能/K线查看、15:00-15:30 盘后复盘。只读/复盘，不生成/执行委托；
    # 开关见 config chan.timetable.enabled（默认开）。
    if os.environ.get("TQ_CHAN_TIMETABLE_DISABLED") == "1":
        logger.info("缠论时间表调度已禁用（TQ_CHAN_TIMETABLE_DISABLED=1）")
    else:
        try:
            from core.chan import chan_timetable_service as _chan_timetable
            _chan_timetable.ensure_started()
            logger.info("缠论时间表调度线程已拉起（盘前/每小时量能/盘后复盘）")
        except Exception:  # noqa: BLE001 — 调度失败不得阻断交易主服务
            logger.exception("缠论时间表调度启动失败（主服务继续运行）")
    # 通达信链路守护（daemon 线程）：09:00 前后客户端初始化/重启、盘中断网重连后
    # tqcenter 会静默断连（返回 None/空而不抛异常）→ 前端表现为「通达信未登录」。
    # 本线程常态 15s、早盘 08:45–09:15 加密到 5s 探活（只读、校验返回值），连续
    # 失败达阈值即失效单例并自动重连；不重启任何进程、不驱动客户端 UI。
    tdx_link_watchdog = None
    if os.environ.get("TQ_TDX_LINK_WATCHDOG_DISABLED") == "1":
        logger.info("通达信链路守护已禁用（TQ_TDX_LINK_WATCHDOG_DISABLED=1）")
    else:
        try:
            from core.tq import link_watchdog as _link_watchdog
            tdx_link_watchdog = _link_watchdog.start()
        except Exception:  # noqa: BLE001 — 守护失败不得阻断交易主服务
            logger.exception("通达信链路守护启动失败（主服务继续运行）")
            tdx_link_watchdog = None
    # 开机自启（2026-11-25）：只拉起用户显式勾选「随系统一起启动」的会话（默认关）。
    # 后台任务、串行启动、单个失败只告警；TQ_LIVE_AUTOSTART_DISABLED=1 可整体关闭。
    # 与上方僵尸清理的顺序：先置 stopped（冷启动），再由本任务按勾选重新拉起。
    autostart_task = asyncio.create_task(_autostart_live_sessions())
    yield
    if not autostart_task.done():
        autostart_task.cancel()
    if baseline_scheduler is not None:
        baseline_scheduler.stop()
    if wide_build_scheduler is not None:
        wide_build_scheduler.stop()
    if board_scheduler is not None:
        board_scheduler.stop()
    if ca_sync_scheduler is not None:
        ca_sync_scheduler.stop()
    if pool_detect_scheduler is not None:
        pool_detect_scheduler.stop()
    if archive_scheduler is not None:
        archive_scheduler.stop()
    if incr_scheduler is not None:
        incr_scheduler.stop()
    try:
        from core.chan import chan_timetable_service as _chan_timetable
        _chan_timetable.shutdown()
    except Exception:  # noqa: BLE001
        pass
    if backup_scheduler is not None:
        backup_scheduler.stop()
    if watchdog is not None:
        watchdog.stop()
    if tdx_link_watchdog is not None:
        tdx_link_watchdog.stop()
    # 正常退出清理 server.json（只删属于本进程的那份）；被强杀时由父进程/下次启动覆盖
    runtime.mark_stopped()


app = FastAPI(title="创懿私募基金量化投资平台", version=APP_VERSION, lifespan=lifespan)

# 本机访问防护（2026-12-24，默认开启）：Host 只允许本机；写方法带非本机 Origin
# 直接 403。开关 config.server.local_only_guard（false 时行为与改动前逐字一致）。
# 前端同源请求（127.0.0.1/localhost + 同源 Origin）与既有直连脚本均不受影响。
from core.local_guard import LocalOnlyGuardMiddleware  # noqa: E402

app.add_middleware(LocalOnlyGuardMiddleware)

app.include_router(stock_pools_router)
app.include_router(pools_alias_router)
app.include_router(formulas_router)
app.include_router(strategies_router)
app.include_router(backtest_router)
app.include_router(live_router)
app.include_router(system_router)
app.include_router(status_router)
app.include_router(tdx_router)
app.include_router(incremental_router)
app.include_router(market_gate_router)
app.include_router(corporate_actions_router)
app.include_router(capital_router)
app.include_router(pairing_router)
app.include_router(investment_board_router)
app.include_router(selection_router)
app.include_router(tdx_gate_router)
app.include_router(kline_coverage_router)
app.include_router(data_observability_router)
app.include_router(live_position_scope_router)
app.include_router(chan_router)
app.include_router(chan_timetable_router)
app.include_router(index_enhancement_router)


@app.exception_handler(TdxTaskBlocked)
async def tdx_task_blocked_handler(request: Request, exc: TdxTaskBlocked):
    """后台重任务被 TQ 通道闸拒绝 → 明确原因 + 下次可用时刻（HTTP 200 + code 409）。

    不用长时间转圈或 30s 超时：闸在发起任何 TQ 调用前就拒绝，前端据此提示
    「实盘运行中，回测类任务 15:15 后可用」。
    """
    from core.api.response import err as _err

    return JSONResponse(status_code=200, content=_err(409, str(exc), exc.to_dict()))


@app.exception_handler(TDXConnectionError)
async def tdx_connection_error_handler(request: Request, exc: TDXConnectionError):
    """TQ 通道不可用的全局兜底（HTTP 200 + body-code），口径见 ``core.api.tq_errors``。

    2027-01-02 实证：此前只注册 TdxTaskBlocked，通达信未启动时的
    TDXConnectionError 落入下方 Exception 处理器 → HTTP 500「服务器内部错误」
    + ``Unhandled exception`` 日志，对用户无信息量。按子类分流：
    ``TDXLockTimeout`` → 409 通道占用；其它 → 503 通达信未连接。
    路由层已显式捕获的入口（回测五入口、增量回测）优先，不受本兜底影响；
    ``TdxTaskBlocked`` 有专用处理器（409 + 下次可用时刻），同样不被抢走。
    """
    from core.api.tq_errors import tq_channel_busy_error, tq_offline_error

    if isinstance(exc, TDXLockTimeout):
        return JSONResponse(status_code=200, content=tq_channel_busy_error(exc))
    return JSONResponse(status_code=200, content=tq_offline_error(exc))


@app.exception_handler(Exception)
async def uncaught_exception_handler(request: Request, exc: Exception):
    """#13：未捕获异常 → 统一 envelope + HTTP 500（非 FastAPI 默认空 body）。

    仅注册 Exception，不注册 HTTPException → HTTPException 走 FastAPI 默认 handler
    （pass-through：真实 HTTP 状态码 + {"detail":...}），SSE 404 / backtest 409 行为不变。
    不暴露 str(exc) 给前端（内部细节不外泄），仅记日志。
    """
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"code": 500, "message": "服务器内部错误", "data": None},
    )


def _health_payload() -> dict:
    """``/health`` 与 ``/api/health`` 共用的 JSON 载荷（字段/行为完全一致）。"""
    payload = runtime.health_payload()
    try:
        from core.services import business_health

        if business_health.probe_enabled():
            payload["business"] = business_health.snapshot()
    except Exception:  # noqa: BLE001 — 业务探针失败不得让 /health 500
        logger.warning("业务级心跳采集失败（已忽略）", exc_info=True)
    # 通达信链路自愈观测（只读内存态，零 TQ 调用）：**不改 ok 语义**——
    # supervisor 只看 ok/端口判活，通达信断线属于业务侧事件，不能让父进程误杀
    # 整个后端（那会把回测/选股一起重启）。
    try:
        from core.tq import link_watchdog

        payload["tdx"] = link_watchdog.snapshot()
    except Exception:  # noqa: BLE001 — 观测失败不得让 /health 500
        logger.debug("通达信链路状态采集失败（已忽略）", exc_info=True)
    # 分钟数据链（自有库当日行数 / 缺口台账 / 下载器线程）：只读、秒级缓存、
    # 失败只降级为 {"ok": false}。同样**不改 ok 语义**——缺数据是业务侧问题。
    try:
        from core.services.minute_download import observability as minute_obs

        payload["minute_data"] = minute_obs.health_snapshot()
    except Exception:  # noqa: BLE001 — 观测失败不得让 /health 500
        logger.debug("分钟数据链状态采集失败（已忽略）", exc_info=True)
    # 条件选股宽库（外部产物）：只给 ready/as_of/stale_days/needs_recalc 这类
    # 可判定字段，带 10s TTL、单行主键查询。**不改 ok 语义**——宽库停更是业务侧
    # 问题，不能让外部探针把整个后端判死（那会连回测/实盘一起重启）。
    try:
        from core.services import selection_run_service

        payload["selection_warehouse"] = selection_run_service.warehouse_health()
    except Exception:  # noqa: BLE001 — 观测失败不得让 /health 500
        logger.debug("选股宽库状态采集失败（已忽略）", exc_info=True)
    # 指数成分池同步新鲜度（只读、10s TTL、19 行）：每周自动落地一旦失败，
    # 成分会静默停在旧快照上，PIT 回测/实盘按旧成分切区间。不改 ok 语义。
    try:
        from core.services import index_pool_service

        payload["index_pools"] = index_pool_service.health_snapshot()
    except Exception:  # noqa: BLE001 — 观测失败不得让 /health 500
        logger.debug("指数池同步状态采集失败（已忽略）", exc_info=True)
    return payload


def _spa_index_file():
    """前端 SPA 的 index.html 路径；未构建（dev/测试环境）时返回 None。"""
    frozen = hasattr(_sys, "frozen") or bool(_sys.argv[0] and _sys.argv[0].endswith(".exe"))
    base = _Path(_sys.argv[0]).resolve().parent
    dist = (base / "_internal" / "web" / "dist") if frozen else (
        _Path(__file__).resolve().parent.parent.parent / "web" / "dist")
    index = dist / "index.html"
    return index if index.exists() else None


@app.get("/health")
async def health(request: Request):
    """轻量探活（无鉴权）：版本 / 运行时长 / 实际端口 / pid。

    自愈父进程（``--supervise``）、桌面壳与外部监控都靠它判断后端是否真的在服务；
    端口动态，以 ``data/runtime/server.json`` 记录的端口为准。

    与前端「健康总览」页同路径（``/health``），按 ``Accept`` 内容协商分流：
    浏览器地址栏访问（``Accept`` 含 ``text/html``）回退前端 SPA 的 index.html；
    探针 / curl / 程序调用（``Accept: */*``、``application/json`` 或缺省）仍返回
    原来的 JSON 探活，响应体、状态码、字段一律不变。稳定的纯 JSON 冗余入口是
    ``GET /api/health``（两者等价）。

    L6：``health.business_probe_enabled=true`` 时附加 ``business`` 业务心跳
    （最近 bar / 轮次推进 / watchdog 扫描）；默认关闭时响应体与旧行为逐字一致。
    """
    if "text/html" in (request.headers.get("accept") or "").lower():
        index = _spa_index_file()
        if index is not None:
            return FileResponse(index, media_type="text/html")
    return _health_payload()


@app.get("/api/health")
async def api_health():
    """纯 JSON 探活（``/health`` 的冗余稳定入口）：字段与 ``/health`` 完全一致。

    供外部监控 / 探针长期引用；不受 ``Accept`` 内容协商影响，永远返回 JSON。
    """
    return _health_payload()


def debug_routes_enabled() -> bool:
    """诊断路由是否注册：读 ``config.debug``（默认关，打包版不暴露路径信息）。

    ``/debug-path`` 会回显 argv0 / 安装目录 / 前端 dist 路径，属于装机环境信息；
    源码排障需要，正式部署不需要，故只在显式开启 debug 时挂载。
    """
    try:
        return bool((load_config() or {}).get("debug"))
    except Exception:  # noqa: BLE001 — 配置读失败按关闭处理（宁可少暴露）
        return False


def register_debug_routes(app) -> bool:
    """按配置挂载诊断路由，返回是否挂载（测试直接调用它验证开关）。"""
    if not debug_routes_enabled():
        return False

    @app.get("/debug-path")
    async def debug_path():
        import sys
        from pathlib import Path
        base = Path(sys.argv[0]).resolve().parent
        dist = base / "_internal" / "web" / "dist"
        if not dist.exists():
            dist = Path(__file__).resolve().parent.parent.parent / "web" / "dist"
        return {
            "frozen": hasattr(sys, 'frozen'),
            "argv0": sys.argv[0],
            "base": str(base),
            "dist": str(dist),
            "exists": dist.exists(),
        }

    return True


register_debug_routes(app)


from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as _StarletteHTTPException
from pathlib import Path as _Path
import sys as _sys

class SPAStaticFiles(StaticFiles):
    """SPA 前端托管：未知前端路由（如 /dashboard）回退 index.html，
    浏览器直接刷新不再返回 {"detail":"Not Found"}。

    ``/api`` 未知路径不在此类处理：由上游 ``api_not_found`` catch-all 统一返回
    404 envelope（本类只兜 GET，未知 POST 会被 StaticFiles 判成 405）。
    """

    async def get_response(self, path: str, scope):
        # Windows 下 Starlette 会把路径分隔符转成反斜杠 → 归一化后再判断
        normalized = path.replace("\\", "/").lstrip("/")
        served_index = False
        try:
            response = await super().get_response(path, scope)
        except _StarletteHTTPException as exc:
            if exc.status_code == 404 and not normalized.startswith("api/"):
                response = await super().get_response("index.html", scope)
                served_index = True
            else:
                raise
        # 入口 HTML 不缓存（否则改了文案/资源哈希后浏览器仍拿旧入口）；
        # 带内容哈希的 assets/* 长缓存 + immutable，内容变化必然换文件名。
        if served_index or normalized in ("", ".", "index.html"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate, max-age=0"
        elif normalized.startswith("assets/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

def _is_frozen() -> bool:
    return hasattr(_sys, 'frozen') or (_sys.argv[0] and _sys.argv[0].endswith('.exe'))


# 未注册的 /api 路径统一返回 404 envelope。
# 为什么不放在 SPAStaticFiles 里：静态托管的 mount("/") 只对 GET 生效，未知路径的
# POST/PUT/DELETE 会被 StaticFiles 以「方法不允许」405 拒绝——把「接口不存在」
# 伪装成「方法不对」（2026-11-30 体检：缺失的 /api/chan/auto-trade/toggle 正是被
# 兜成 405，排障走错方向）；GET 分支虽然 404，但 body 为空、不是统一 envelope。
# 该 catch-all 注册在全部业务路由之后、静态 mount 之前，只吃掉没人认领的 /api/*。
@app.api_route(
    "/api/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
    include_in_schema=False,
)
async def api_not_found(path: str):
    from core.api.response import err as _err

    return JSONResponse(
        status_code=404,
        content=_err(404, f"接口不存在：/api/{path}"),
    )


if _is_frozen():
    _base = _Path(_sys.argv[0]).resolve().parent
    _dist = _base / "_internal" / "web" / "dist"
else:
    _dist = _Path(__file__).resolve().parent.parent.parent / "web" / "dist"
logger.info("Static dist path: %s (exists=%s)", _dist, _dist.exists())
if _dist.exists():
    app.mount("/", SPAStaticFiles(directory=str(_dist), html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8888)
