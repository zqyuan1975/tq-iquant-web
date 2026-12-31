"""实盘 service 层 — 业务逻辑（从 core.api.live 提取）。

与 core.services.backtest_service 同一范式：路由层仅留 HTTP 壳（参数校验 +
守卫/调度 + 调 service + ok/err 包装），业务逻辑下沉到本模块。本模块承接：

- 引擎组装：build_engine（查 link/PS/strategy/股票池/Formula，算 code_period_count，
  建 dispatcher/poller/LiveEngine）
- 进程注册表：ENGINES（session_id -> LiveEngine）+ B6 资源互斥守卫
  （M1 多会话并行：tdx/ths 键鼠档全平台唯一、缠论实盘与本平台双向互斥，
  见 core.services.trade_mutex；掘金/QMT 桥档按引擎独占、可与键鼠档并行）
- session CRUD：list/create/get/delete + start/stop 业务体
- 熔断手动恢复：recover_breaker（运行中双写 / 未运行只改 DB）
- 历史查询 + 序列化：orders/trades/positions（运行中读内存，停止后从 live_trades 重放）

SSE 流（_sse_line/_heartbeat_stream/session_stream）是 HTTP 传输层关注点，留路由。
asyncio 任务调度（create_task(engine.start/stop)）同样留 async 路由——本模块的
start_session 只返回构造好、heartbeat 通过、recover 已执行但尚未 start() 的引擎，
由路由负责调度与注册。

纯重构，行为不变。
"""

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import sessionmaker

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from core.config import load_config
from core.db import SessionLocal
from core.runtime import process_tag, runtime_dir
from core.services import trade_mutex
# 组合池集合解析唯一出口（仅依赖 core.models，无循环导入）：build_engine 的 PIT
# 分支与 resolve_stock_codes 等多处消费点共用，放模块级避免函数内漏 import
# 触发 NameError（曾致 PIT 组合启动 500）。
from core.services.portfolio_pool_service import portfolio_pool_ids
from core.models import (
    LiveSession, LiveSessionPortfolio, PortfolioStrategy, Strategy,
    StockPoolStock, StockPoolMembership, Formula, FormulaSignal, LiveOrder, LiveTrade, LiveDecisionEvent,
    LiveDecisionAckLog,
    LiveSignal, LiveAccountSnapshot, LiveAccountPositionSnapshot,
    LiveExternalSignal, LiveExternalSignalSlot,
    LiveCashFlow, LiveBaselineReset,
    LiveManualAction, LiveReconciliationDiff, LiveReconciliationReport,
    LiveOutOfPoolDecision, LiveCorporateAction,
    LivePortfolioDaily,
    LiveGateSnapshot,
    LivePositionPeak,
    LiveDailyRiskJudgement,
    LiveSessionPendingChange,
    LiveGlobalSwitch,
    LiveAdvanceClosePair,
    IncrementalBacktestCheckpoint, BacktestRecord, BacktestDailySnapshot,
    BacktestTrade, BacktestRunGroup, CapitalPairingPlan, CapitalPairing,
)
from core.engine.portfolio_builder import assemble_portfolio
from core.engine.cash_allocator import CAPITAL_POOL_MODES
from core.engine.risk_manager import EXIT_MODES, is_time_stop_mode
try:
    from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher
except Exception:
    HttpBridgeDispatcher = None  # type: ignore
try:
    from core.engine.ths_ui_dispatcher import ThsUiDispatcher
except Exception:
    ThsUiDispatcher = None  # type: ignore
try:
    from core.engine.tdx_tq_dispatcher import TdxTqDispatcher
except Exception:
    TdxTqDispatcher = None  # type: ignore
from core.engine.bar_poller import BarPoller
from core.engine.live_engine import LiveEngine
from core.engine.live.breaker import manual_reset_reanchor_enabled
from core.engine.live.order_status import (
    order_status_note, signal_status_note, strip_status_markers)
from core.engine.position import Position
from core.engine.format import dec_money, dec_str
from core.engine.decision import summarize_decisions
from core.engine.crisis_alpha import DEFAULT_BENCHMARK_CODE
from core.engine.market_gate import gate_enabled_for
from core.engine.event import TradeEvent
from core.tq.formula import TQFormula
from core.tq.gate import P0, tdx_priority
from core.tq.alert import TQAlert
from core.engine.live.alert_dispatcher import AlertDataDispatcher
from core.engine.execution_engine import ShadowDispatcher
from core.engine.live.market_data import MarketDataService
from core.engine.live.fallback_quote import FallbackQuoteDispatcher
from core.engine.live.timing import now_shanghai
from core.engine.live.external_signal_source import (
    _decode_signal_bytes, preview_signal_text,
)
from core.engine.live.external_signal_records import list_signal_keys
from core.engine.live.external_binding import (
    DIRECTION_BUY, EXTERNAL_FORMULA_ENGINE, NO_BACKTEST_BASELINE_NOTE,
    SOURCE_EXTERNAL_FILE, alias_hint, binding_summary, is_external_formula,
    signal_source_of,
)
from core.services import portfolio_settings
from core.services import capital_inheritance
from core.engine import capital_enforce
from core.engine import period_semantics as period_sem
from core.services.pairing_service import binding_snapshot, build_loan_model_plan
from core.services.live_data_health import (
    health_summary_text,
    run_health_check,
)
from core.services.signal_schedule import (
    effective_signal_frequency, validate_signal_config,
)
from tq_iquant_shared.constants import TradeType

logger = logging.getLogger(__name__)

# 进程内运行中的 LiveEngine 注册表：session_id -> LiveEngine。
# 实盘引擎需长期持有 dispatcher/poller/portfolio 内存态，不能按请求建销，
# 故放进程级 dict（单用户系统，无需分布式协调）。
ENGINES: Dict[int, LiveEngine] = {}

# 会话级内置分钟下载器：session_id -> MinuteDownloadService。
# **只在实盘会话运行期间存在**：会话在路由侧注册进 ENGINES 并置 running 后启动，
# 停止会话时弹出并停止；daemon 线程，进程退出不阻塞。开关默认开启
# （live.minute_download.enabled=true），但「默认开」不等于「进程启动就联网」。
MINUTE_DOWNLOADERS: Dict[int, object] = {}


def minute_download_section() -> dict:
    """读 ``live.minute_download`` 配置段（缺失/类型异常一律空 dict）。"""
    try:
        cfg = load_config()
        live = cfg.get("live") if isinstance(cfg, dict) else {}
        section = (live or {}).get("minute_download") if isinstance(live, dict) else {}
    except Exception:  # pragma: no cover - 配置异常按关闭处理
        return {}
    return section if isinstance(section, dict) else {}


def wrap_store_first_minute(dispatcher, live_cfg: Optional[dict] = None,
                            pool_codes_provider=None):
    """在行情 dispatcher 外再包一层「自有分钟存储优先读」（默认关）。

    只做包装：落后 1 根/空/非 1m/异常时原样委托 inner，不改
    ``NativeMinuteDispatcher`` 语义；构建失败返回原对象。

    ``pool_codes_provider`` 仅用于覆盖缺口观测（返回下载池 6 位代码集合），
    不参与取数决策。
    """
    section = ((live_cfg or {}).get("minute_download") or {})
    try:
        from core.services.minute_download import (
            MinuteStore, StoreFirstMinuteDispatcher, store_first_enabled,
        )
    except Exception:  # pragma: no cover - 模块缺失时不影响会话
        logger.exception("分钟下载模块导入失败，沿用原 dispatcher")
        return dispatcher
    if not store_first_enabled(section):
        return dispatcher
    try:
        wrapped = StoreFirstMinuteDispatcher(
            dispatcher,
            MinuteStore(section.get("store_path") or None),
            frontier_max_lag=int(section.get("frontier_max_lag", 1) or 1),
            pool_codes_provider=pool_codes_provider,
        )
        logger.info(
            "分钟数据优先读层已启用（store=%s，落后 %s 根即回落）",
            section.get("store_path") or "data/minute_store.sqlite3",
            wrapped.frontier_max_lag)
        return wrapped
    except Exception:
        logger.exception("分钟优先读层构建失败，沿用原 dispatcher")
        return dispatcher


def build_snapshot_persist_hooks(section: Optional[dict]):
    """按开关组装快照合成 bar 落库回调（默认全关 → 返回空操作，零写入）。

    返回 ``(on_bars_completed, on_bars_dropped)`` 两个回调，由会话装配处直接挂到
    ``SnapshotBarSynthesizer`` 上（不碰 ``live_engine``）。关闭/导入失败/构建失败
    一律返回空操作：不建库、不写表，行为与未实现该功能前完全一致。
    """
    noop = lambda *_a, **_k: None  # noqa: E731 — 空操作回调
    try:
        from core.services.minute_download import (
            MinuteStore, SnapshotBarPersister, resolve_snapshot_persist_config,
        )
    except Exception:  # pragma: no cover - 模块缺失时不影响会话
        logger.exception("快照落库模块导入失败（保持关闭）")
        return noop, noop
    section = section if isinstance(section, dict) else {}
    cfg = resolve_snapshot_persist_config(section)
    if not cfg["enabled"]:
        return noop, noop
    try:
        persister = SnapshotBarPersister(
            MinuteStore(section.get("store_path") or None), **cfg)
    except Exception:
        logger.exception("快照 bar 落库器构建失败（保持关闭，零写入）")
        return noop, noop
    logger.info(
        "[snapshot-persist] 快照 bar 落库已启用（shadow_only=%s "
        "only_when_gap=%s 每 %.0fs 一批；quality=0 永不覆盖真 bar，读层不认）",
        cfg["shadow_only"], cfg["only_when_gap"], cfg["flush_interval_seconds"])
    return persister.on_bars_completed, persister.note_dropped


def _collect_position_codes(port, codes: set) -> None:
    for ctx in list(getattr(port, "strategies", None) or []):
        codes.update(list(getattr(ctx, "positions", {}) or {}))
def _portfolio_eval_periods(db: Session, portfolio_strategy_id: int) -> set:
    """某组合下全部子策略的「生效评估周期」并集。

    口径与引擎同源（``StrategyContext.effective_risk_eval_periods``）：
    ``{strategy.period} ∪ parse_risk_eval_periods(risk_eval_periods)``。
    """
    from core.engine.strategy_context import parse_risk_eval_periods

    periods: set = set()
    rows = (
        db.query(Strategy)
        .filter(Strategy.portfolio_id == portfolio_strategy_id)
        .all()
    )
    for st in rows:
        period = str(getattr(st, "period", "") or "").strip()
        if period:
            periods.add(period)
        periods.update(parse_risk_eval_periods(
            getattr(st, "risk_eval_periods", None)))
    return periods


def _external_only_periods(strategies, formula_map) -> set:
    """本会话「只被外部文件驱动策略使用」的周期集合（XB-3，2026-12-25）。

    外部文件驱动（``formulas.engine='external'``）的策略不计算公式、信号由预警
    文件注入，下单用文件价合成 bar，因此这些周期在实盘**只需为持仓个股取数**
    （风控止损用），不必全池拉（1m 全池每分钟取数是 TQ 通道的主要浪费）。

    只要有一个内部公式策略（含其 ``risk_eval_periods``）也用同一周期，该周期
    就不算 external-only：真实计算策略的既有取数范围与结果逐字不变。
    """
    from core.engine.strategy_context import parse_risk_eval_periods

    external: set = set()
    internal: set = set()
    for strat in strategies or []:
        periods = {getattr(strat, "period", None)}
        periods |= set(parse_risk_eval_periods(
            getattr(strat, "risk_eval_periods", None)))
        periods.discard(None)
        if not periods:
            continue
        formula = formula_map.get(getattr(strat, "formula_id", None))
        if formula is not None and is_external_formula(formula):
            external |= periods
        else:
            internal |= periods
    return external - internal


def _portfolio_external_only(db: Session, portfolio_strategy_id: int) -> bool:
    """该组合是否全部策略都由外部文件驱动（分钟下载只需持仓个股）。

    无公式的策略不产生内部信号，不影响判定；一个组合一个公式都没有时返回
    False（保持既有全池下载行为，不猜）。
    """
    rows = (
        db.query(Strategy)
        .filter(Strategy.portfolio_id == portfolio_strategy_id)
        .all()
    )
    formula_ids = {s.formula_id for s in rows if s.formula_id is not None}
    if not formula_ids:
        return False
    formulas = db.query(Formula).filter(Formula.id.in_(formula_ids)).all()
    if not formulas:
        return False
    return all(is_external_formula(f) for f in formulas)


def session_minute_codes_provider(session_id: int, engine):
    """每轮现取「组合股票池 ∪ 当前会话持仓」，供下载器刷新标的清单。

    池走 DB（每轮新开 Session，避免跨线程复用请求级 Session）；持仓读引擎
    内存（有 ``book_lock`` 时加锁，防遍历中变更）。

    返回值契约：DB 读取失败时返回 ``None``（而非降级成「仅持仓」）——下载器
    见到 ``None`` 会沿用上一轮清单。2026-11-30 实证：DB 连接池抖动的几轮里
    「降级为仅持仓」把下载池从 496 只缩到 2 只，并连带把自适应档位从
    6/18 降到 4/12，抖动恢复后还要多轮才爬回来。

    成功时返回 ``{"codes": [...], "tiers": {code: "t0"/"t1"/"t2"}}``：档位与
    清单同一 DB 会话内一次算完，随清单同轮刷新（最迟 1 个 interval 生效）。
    本轮拿不到策略周期（查询异常、或组合有票却读到空周期集合）时 ``tiers``
    为 ``None``：下载器沿用上一轮档位，不把 unknown 当成「必须 60 秒」。
    **不**用引擎内存的 ``ctx.stock_pool`` 推代码集——PIT 下它会被放宽成历史
    全域，分层会直接失效。
    """
    # 「全部外部文件驱动且无持仓 → 不下载分钟线」的日志去重状态（每天一条）。
    _log_state: dict = {"empty_day": None}

    def _provider():
        codes: set = set()
        # (该组合的生效评估周期集合, 该组合的 6 位代码集合)
        rows: list = []
        positions: set = set()
        db = None
        pool_ok = True
        # 本轮「策略周期是否拿得到」：拿不到（查询异常/空周期集合）时返回
        # ``tiers: None``，下载器据此沿用上一轮档位，而不是把整池算成 unknown
        # （= 必须 60 秒）。2026-12-25 14:15:57 一轮实测 unknown=506 即此类。
        periods_ok = True
        try:
            db = SessionLocal()
            links = (
                db.query(LiveSessionPortfolio)
                .filter(LiveSessionPortfolio.session_id == session_id)
                .all()
            )
            for link in links:
                pool_codes = set(resolve_stock_codes(
                    db, link.portfolio_strategy_id))
                # XB-3（2026-12-25）：组合全部由外部文件驱动 → 只需要**持仓个股**
                # 的分钟线（风控止损），池内其它票不下载；持仓在下面统一并入
                # codes（持仓无条件保留）。内部公式策略存在时行为逐字不变。
                try:
                    _ext_only = _portfolio_external_only(
                        db, link.portfolio_strategy_id)
                except Exception:  # noqa: BLE001 — 判定失败按内部口径（不缩范围）
                    _ext_only = False
                    logger.warning(
                        "分钟下载：外部文件驱动判定失败 (session %s portfolio %s)，"
                        "本轮按全池口径", session_id,
                        link.portfolio_strategy_id, exc_info=True)
                if _ext_only:
                    pool_codes = set()
                codes.update(pool_codes)
                try:
                    periods = _portfolio_eval_periods(
                        db, link.portfolio_strategy_id)
                except Exception:
                    periods = None
                    logger.warning(
                        "分钟下载：取策略周期失败 (session %s portfolio %s)，"
                        "本轮沿用上一轮档位", session_id,
                        link.portfolio_strategy_id, exc_info=True)
                if not periods and pool_codes:
                    # 组合有票却一个周期都读不到：按「本轮不可用」处理，
                    # 不能当成「所有策略都是 t0」。
                    periods_ok = False
                rows.append((periods or (), pool_codes))
        except Exception:
            pool_ok = False
            logger.warning(
                "分钟下载：取会话股票池失败 (session %s)，本轮沿用上一轮清单",
                session_id, exc_info=True)
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
        if not pool_ok:
            return None
        for port in list(getattr(engine, "portfolios", None) or []):
            lock = getattr(port, "book_lock", None)
            try:
                if lock is None:
                    _collect_position_codes(port, positions)
                else:
                    with lock:
                        _collect_position_codes(port, positions)
            except Exception:
                logger.debug(
                    "分钟下载：读会话持仓失败 (session %s)", session_id,
                    exc_info=True)
        codes.update(positions)
        if not codes:
            # 全部外部文件驱动且无持仓：该周期不发起取数，留一条可读日志（每天一次），
            # 有持仓/新增内部策略后自动恢复，不需要人工干预。
            _day = now_shanghai().date()
            if _log_state.get("empty_day") != _day:
                _log_state["empty_day"] = _day
                logger.info(
                    "分钟下载：会话 %s 的策略全部由外部文件驱动且当前无持仓，"
                    "本轮不下载分钟线（出现持仓后自动恢复）", session_id)
        if not periods_ok:
            return {"codes": sorted(codes), "tiers": None}
        try:
            from core.services.minute_download.tiers import build_tier_map
            tiers = build_tier_map(rows, positions)
        except Exception:  # noqa: BLE001 — 档位只观测，失败交给下载器沿用上一轮
            logger.warning("分钟下载：档位计算失败，本轮沿用上一轮档位",
                           exc_info=True)
            tiers = None
        return {"codes": sorted(codes), "tiers": tiers}

    return _provider


def maybe_start_minute_download(session_id: int, engine) -> None:
    """实盘会话运行中启动分钟下载 daemon（失败只告警，不阻断会话）。

    前置条件：``session_id`` 已注册进 :data:`ENGINES`（路由在「置 running 并
    commit」之后调用本函数）。未运行实盘会话时绝不启动——这是「纯净源码实例
    （不带 config.yaml）默认开启分钟链」与「不得自动联网拉数写库」之间的闸。
    """
    if session_id not in ENGINES:
        logger.info("未运行实盘会话，分钟下载不启动 (session %s)", session_id)
        return
    section = minute_download_section()
    try:
        from core.services.minute_download import build_service, is_enabled
    except Exception:  # pragma: no cover
        logger.exception("分钟下载模块导入失败，不启动下载器")
        return
    if not is_enabled(section):
        return
    # 启动顺序（2026-12-25）：预热仍在后台跑时先不启动，避免与全池预热并行抢
    # TQ 锁（实测把启动拖成行情停滞 277s）。预热完成后由引擎回调再起；延后原因
    # 打日志，实际启动时间由引擎记第 4 个启动时间戳。
    runner = getattr(engine, "run_when_warmup_done", None)
    if callable(runner) and not getattr(engine, "_warmup_completed", False):
        try:
            engine._minute_download_deferred = True
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "内置分钟下载器延后启动：预热未完成，预热完成后自动启动 (session %s)",
            session_id)
        runner(lambda: _start_minute_download_now(
            session_id, engine, section, build_service))
        return
    _start_minute_download_now(session_id, engine, section, build_service)


def _start_minute_download_now(session_id: int, engine, section,
                               build_service) -> None:
    """真正启动分钟下载 daemon（预热完成后、或通道无需预热时调用）。"""
    if session_id not in ENGINES:
        logger.info("未运行实盘会话，分钟下载不启动 (session %s)", session_id)
        return
    # 新会话启动：清空上一轮监督计数（不动仍在运行的旧服务引用）。
    _MINUTE_SUPERVISION.pop(session_id, None)
    existing = MINUTE_DOWNLOADERS.get(session_id)
    if existing is not None and getattr(existing, "running", False):
        return
    try:
        def _emit_download_event(payload: dict) -> None:
            try:
                engine._emit("risk", dict(
                    payload, session_id=session_id,
                    engine=getattr(engine, "_engine_key", None)))
            except Exception:  # noqa: BLE001 — 告警投递失败不影响下载
                logger.debug("分钟下载告警投递失败", exc_info=True)

        service = build_service(
            codes_provider=session_minute_codes_provider(session_id, engine),
            section=section,
            on_event=_emit_download_event,
        )
        if service.start():
            MINUTE_DOWNLOADERS[session_id] = service
            logger.info("内置分钟下载器已随会话启动 (session %s)", session_id)
            note = getattr(engine, "note_minute_download_started", None)
            if callable(note):
                note()
        else:
            logger.warning("内置分钟下载器未能启动 (session %s)", session_id)
    except Exception:
        logger.exception(
            "内置分钟下载器启动失败，不影响会话 (session %s)", session_id)


def stop_minute_download(session_id: int, timeout: float = 0.5) -> None:
    """停止并移除会话级下载器（幂等；join 超时短，避免阻塞 API 线程）。"""
    service = MINUTE_DOWNLOADERS.pop(session_id, None)
    _MINUTE_SUPERVISION.pop(session_id, None)
    if service is None:
        return
    try:
        service.stop(timeout=timeout)
    except Exception:
        logger.exception("内置分钟下载器停止失败 (session %s)", session_id)


#: 下载线程监督：session_id -> {"attempts": [monotonic...], "gave_up": bool}。
#: 会 tick 由引擎周期钩子调用 ``supervise_minute_download``；不新起独立线程。
_MINUTE_SUPERVISION: Dict[int, dict] = {}
_MINUTE_SUPERVISE_WINDOW_SECONDS = 600.0
_MINUTE_SUPERVISE_MAX_ATTEMPTS = 3
#: 批量报单窗口暂停内置分钟下载：错开 7709 / SQLite / CPU 争抢，不停止下载线程
#: （避免触发监督重建），仅让 downloader._loop 暂不执行新轮次。
_BATCH_PAUSE_LOCK = threading.Lock()
_BATCH_PAUSED_DOWNLOADERS: set = set()


def pause_minute_download(session_id: int) -> None:
    """批量报单开始时暂停该会话的内置分钟下载轮次（幂等）。"""
    sid = int(session_id)
    with _BATCH_PAUSE_LOCK:
        _BATCH_PAUSED_DOWNLOADERS.add(sid)
    service = MINUTE_DOWNLOADERS.get(sid)
    if service is not None:
        setattr(service, "batch_paused", True)


def resume_minute_download(session_id: int) -> None:
    """批量报单结束后恢复该会话的内置分钟下载轮次（幂等）。"""
    sid = int(session_id)
    with _BATCH_PAUSE_LOCK:
        _BATCH_PAUSED_DOWNLOADERS.discard(sid)
    service = MINUTE_DOWNLOADERS.get(sid)
    if service is not None:
        setattr(service, "batch_paused", False)


def is_minute_download_paused(session_id: int) -> bool:
    with _BATCH_PAUSE_LOCK:
        return int(session_id) in _BATCH_PAUSED_DOWNLOADERS


def supervise_minute_download(session_id: int) -> None:
    """会话周期钩子：下载线程已死则重建（10 分钟最多 3 次，之后放弃并告警）。

    只在 ``live.minute_download.enabled`` 已建服务时生效；重建失败只告警，
    绝不阻断会话主循环。线程存活时不做事（卡死由 ``status().stalled`` 暴露）。
    批量报单窗口内不重建，避免与快速通道争资源。
    """
    if is_minute_download_paused(session_id):
        return
    service = MINUTE_DOWNLOADERS.get(session_id)
    if service is None:
        return
    try:
        alive = bool(getattr(service, "running", False))
    except Exception:  # noqa: BLE001 — 监督自身不得抛异常打断 tick
        alive = False
    if alive:
        return
    state = _MINUTE_SUPERVISION.setdefault(
        session_id, {"attempts": [], "gave_up": False})
    if state.get("gave_up"):
        return
    now = time.monotonic()
    state["attempts"] = [t for t in state["attempts"]
                         if now - t < _MINUTE_SUPERVISE_WINDOW_SECONDS]
    if len(state["attempts"]) >= _MINUTE_SUPERVISE_MAX_ATTEMPTS:
        state["gave_up"] = True
        logger.warning(
            "分钟下载线程 10 分钟内已重建 %d 次仍不可用，停止自动重建"
            "（session %s，需人工排查）",
            len(state["attempts"]), session_id)
        return
    state["attempts"].append(now)
    try:
        started = bool(service.start())
    except Exception:  # noqa: BLE001 — 重建失败不阻断会话
        logger.warning("分钟下载线程重建失败 (session %s)", session_id,
                       exc_info=True)
        return
    if started:
        logger.warning(
            "分钟下载线程已退出，已重建 (session %s，10 分钟内第 %d 次)",
            session_id, len(state["attempts"]))
    else:
        logger.warning("分钟下载线程重建未成功 (session %s)", session_id)


def _minute_download_status(session_id: int) -> dict:
    """下载器运行态（含线程监督状态）；未启用 → ``{"enabled": False}``。"""
    service = MINUTE_DOWNLOADERS.get(session_id)
    if service is None:
        return {"enabled": False}
    try:
        data = dict(service.status())
    except Exception:  # noqa: BLE001 — 观测字段异常不影响会话详情
        return {"enabled": True, "error": "status unavailable"}
    data["enabled"] = True
    state = _MINUTE_SUPERVISION.get(session_id) or {}
    data["supervision"] = {
        "attempts_in_window": len(state.get("attempts") or []),
        "gave_up": bool(state.get("gave_up")),
        "window_seconds": int(_MINUTE_SUPERVISE_WINDOW_SECONDS),
        "max_attempts": _MINUTE_SUPERVISE_MAX_ATTEMPTS,
    }
    # 当日缺根台账摘要（只读）：前端按 affects_judgment 给黄色提示。
    # 缺口此前只落库不闭环（既不自动补、也不可见），这里把它带到会话详情。
    try:
        from core.services.minute_download.observability import (
            session_gap_status,
        )

        data["judgement_gaps"] = session_gap_status(
            data.get("pool_codes") or None)
    except Exception:  # noqa: BLE001 — 观测字段异常不影响会话详情
        data["judgement_gaps"] = None
    return data


def _minute_fallback_status(engine) -> dict:
    """保护窗分钟合成兜底的只读状态；未启用 → ``{"enabled": False}``。"""
    guard = (getattr(engine, "_minute_snapshot_fallback", None)
             if engine is not None else None)
    if guard is None or not hasattr(guard, "status"):
        return {"enabled": False}
    try:
        return guard.status()
    except Exception:  # noqa: BLE001 — 观测字段异常不影响会话详情
        return {"enabled": True, "error": "status unavailable"}


def _minute_store_layers(engine) -> Optional[dict]:
    """优先读层的覆盖缺口 + 实际生效层级计数（未启用优先读层 → None）。"""
    try:
        dispatcher = getattr(
            getattr(engine, "_bar_poller", None), "_dispatcher", None)
        cov = getattr(dispatcher, "coverage_status", None)
        routes = getattr(dispatcher, "route_status", None)
        if not callable(cov) and not callable(routes):
            return None
        return {
            "coverage": cov() if callable(cov) else None,
            "routes": routes() if callable(routes) else None,
        }
    except Exception:  # noqa: BLE001
        return None


#: 按需补数单次默认/上限标的数（同步接口：不常驻、不无限拉长一次请求）。
BACKFILL_DEFAULT_LIMIT = 200
BACKFILL_MAX_LIMIT = 2000


def _dedupe_codes(codes) -> List[str]:
    """代码去重成 6 位数字（保留原始顺序）。"""
    out: List[str] = []
    seen = set()
    for item in codes or []:
        digits = re.sub(r"\D", "", str(item or ""))[:6]
        if len(digits) != 6 or digits in seen:
            continue
        seen.add(digits)
        out.append(digits)
    return out


def _sessions_active_on(db: Session, day: date) -> List[int]:
    """目标日「在用」的会话 id（id 倒序）。

    判据是会话存在区间与当日相交：开始取 ``started_at``（空则 ``created_at``），
    结束取 ``stopped_at``；状态已不是 running 但 ``stopped_at`` 仍为空的历史数据
    用 ``updated_at`` 兜底（停用流程只保证 status 落库）。开始时间无法判定时按
    「一直存在」处理——宁可多匹配一个会话，也不要把当日会话漏成空池。
    """
    day_start = datetime.combine(day, datetime.min.time())
    day_end = datetime.combine(day, datetime.max.time())
    hits: List[int] = []
    for row in db.query(LiveSession).all():
        begin = row.started_at or row.created_at
        end = row.stopped_at
        if end is None and row.status != "running":
            end = row.updated_at
        if begin is not None and begin > day_end:
            continue
        if end is not None and end < day_start:
            continue
        hits.append(row.id)
    return sorted(hits, reverse=True)


def _minute_pool_session_order(db: Session, day: Optional[date],
                               today: date) -> List[tuple]:
    """默认池的会话优先级：``[(session_id, label)]``。

    - 目标日 = 今天：运行中会话优先（正在用的就是它）；
    - 目标日 < 今天：**当日会话优先**。补历史日要补「当时在用的池」，否则会补成
      最新会话的池（例如补 12-11，却补了今天中证500 的两个组合），真正有缺口的
      票一条都没补到，而接口照样返回成功；
    - 都没命中才退「最近会话」，label=``latest``，调用方据此给出显式提示。
    """
    running = sorted(ENGINES)
    day_ids: List[int] = []
    if day is not None:
        day_ids = [sid for sid in _sessions_active_on(db, day) if sid not in running]
    if day is not None and day >= today:
        ordered = [(sid, "running") for sid in running]
        ordered += [(sid, "day") for sid in day_ids]
    else:
        ordered = [(sid, "day") for sid in day_ids]
        ordered += [(sid, "running") for sid in running]
    if not ordered:
        latest = db.query(LiveSession).order_by(LiveSession.id.desc()).first()
        if latest is not None:
            ordered = [(latest.id, "latest")]
    return ordered


def _resolve_minute_backfill_codes(db: Session, payload: dict,
                                   day: Optional[date] = None,
                                   today: Optional[date] = None):
    """解析补数标的：codes > portfolio_ids > 当日/运行中会话组合 > 最近会话组合。

    默认池与下载器同源（会话绑定组合的股票池，见 ``resolve_stock_codes``），
    避免「补数用的池」和「平时下载的池」不是一套。返回 ``(codes, source, meta)``，
    ``meta`` 里带命中的会话 id/名称与 ``fallback`` 标记（供接口/页面披露）。
    """
    raw_codes = payload.get("codes")
    if isinstance(raw_codes, str):
        raw_codes = [raw_codes]
    if raw_codes:
        return _dedupe_codes(raw_codes), "codes", {"fallback": False}

    ids = payload.get("portfolio_ids")
    if isinstance(ids, (int, str)):
        ids = [ids]
    if ids:
        resolved: List[str] = []
        for pid in ids:
            try:
                resolved.extend(resolve_stock_codes(db, int(pid)))
            except (TypeError, ValueError):
                continue
        return _dedupe_codes(resolved), "portfolio_ids", {"fallback": False}

    for sid, label in _minute_pool_session_order(db, day, today or date.today()):
        links = (
            db.query(LiveSessionPortfolio)
            .filter(LiveSessionPortfolio.session_id == sid)
            .all()
        )
        resolved = []
        for link in links:
            resolved.extend(resolve_stock_codes(db, link.portfolio_strategy_id))
        codes = _dedupe_codes(resolved)
        if not codes:
            continue
        row = db.query(LiveSession).filter(LiveSession.id == sid).first()
        return codes, "session_%s:%s" % (label, sid), {
            "fallback": label == "latest",
            "session_id": sid,
            "session_name": getattr(row, "name", None),
        }
    return [], "none", {"fallback": True}


def backfill_minute_data(db: Session, payload: dict):
    """按需补数（``POST /api/live/minute/backfill``）：缺日 + 同日缺标签。

    口径（用户已确认）：

    - 池子默认 = 会话绑定的组合股票池（与下载器同源），``portfolio_ids`` /
      ``codes`` 可覆盖；
    - 盘中允许回补，但只补「已闭合且早于当前分钟」的标签，绝不碰正在形成的
      那一分钟；历史日整日可补；
    - 只在被调用时联网（不做常驻离线采集），走下载器同一套主站池/限频；
      有实盘下载器在跑时收敛成单连接低速率让行（P2 语义——7709 直连本身不进
      TQ 通道，``tdx_priority(P2)`` 只对嵌套的 TQ 调用生效）。
    """
    try:
        section = minute_download_section()
        from core.services.minute_download import build_service, is_enabled
        from core.tq.gate import P2, is_trading_day, tdx_priority
    except Exception:  # pragma: no cover - 模块缺失时明确报错
        logger.exception("分钟补数模块不可用")
        return False, (500, "分钟补数模块不可用")
    if not is_enabled(section):
        return False, (400, "分钟下载已关闭（live.minute_download.enabled=false）")

    now = now_shanghai()
    raw_day = str(payload.get("date") or "").strip()
    if raw_day:
        try:
            day = date.fromisoformat(raw_day[:10])
        except ValueError:
            return False, (400, "date 需要 YYYY-MM-DD 格式")
    else:
        day = now.date()
    if day > now.date():
        return False, (400, "不能补未来日期")
    if not is_trading_day(day):
        return False, (400, "%s 不是交易日，没有分钟数据可补" % day)

    codes, source, pool_meta = _resolve_minute_backfill_codes(
        db, payload or {}, day, now.date())
    if not codes:
        return False, (400, "未解析到标的：请指定 portfolio_ids / codes，"
                            "或先运行一个实盘会话")
    pool_size = len(codes)
    try:
        limit = int(payload.get("limit") or BACKFILL_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = BACKFILL_DEFAULT_LIMIT
    limit = min(max(limit, 1), BACKFILL_MAX_LIMIT)
    truncated = len(codes) > limit
    codes = codes[:limit]

    # 池披露：池来源 + 命中会话 + 是否退回最近会话（退回时补数范围可能不是当日
    # 那只池，必须在返回里说清楚，否则用户会以为「缺口已修完」）。
    pool = dict(pool_meta)
    pool.update({"source": source, "date": day.isoformat(),
                 "pool_size": pool_size, "used": len(codes)})
    hint = None
    if pool_meta.get("fallback"):
        hint = ("%s 没有匹配到当日会话，已退回最近会话 #%s 的组合池"
                "（%d 只）；要补当时的池请显式传 portfolio_ids / codes"
                % (day.isoformat(), pool_meta.get("session_id"), pool_size))

    # 当日只补已经闭合、且早于「当前分钟」的标签（标签=分钟终点）。
    cutoff = now.replace(second=0, microsecond=0) if day == now.date() else None
    try:
        service = build_service(section=section)
    except Exception:
        logger.exception("分钟补数服务构建失败")
        return False, (500, "分钟补数服务构建失败")

    if payload.get("dry_run"):
        planned = []
        for code in codes:
            missing = service.planned_missing_labels(
                code, day, up_to=cutoff, include_empty_day=True)
            if missing:
                planned.append({"code": code, "missing": len(missing),
                                "labels": missing[:5]})
        return True, {
            "dry_run": True,
            "date": day.isoformat(),
            "source": source,
            "pool": pool,
            "hint": hint,
            "codes": len(codes),
            "truncated": truncated,
            "cutoff": cutoff.strftime("%H:%M") if cutoff else None,
            "planned_codes": len(planned),
            "planned": planned[:50],
        }

    live_busy = any(
        getattr(item, "running", False)
        for item in list(MINUTE_DOWNLOADERS.values()))
    if live_busy:
        service.throttle_for_live()
    try:
        with tdx_priority(P2):
            result = service.backfill_on_demand(codes, [day], up_to=cutoff)
    except Exception as exc:  # noqa: BLE001 — 对外返回明确失败原因
        logger.exception("分钟按需补数失败")
        return False, (500, "分钟按需补数失败：%s" % exc)
    result.update({
        "date": day.isoformat(),
        "source": source,
        "pool": pool,
        "hint": hint,
        "truncated": truncated,
        "throttled": bool(live_busy),
        "cutoff": cutoff.strftime("%H:%M") if cutoff else None,
    })
    logger.info(
        "分钟按需补数完成：date=%s 标的=%d 请求=%d 写入=%d 仍缺=%d"
        "（池来源 %s，让行=%s）",
        day, result["codes"], result["requests"], result["bars"],
        result["still_missing"], source, "yes" if live_busy else "no")
    return True, result


# ---------------------------------------------------------------------------
# 桥配置 / 股票池 / 引擎组装
# ---------------------------------------------------------------------------

def iquant_config() -> dict:
    """读 QMT 通道桥配置（config.iquant_bridge 段）。

    simulation / live 两个模式位当前都指向 8790 的 QMT 仿真账户（410038214257 / STOCK，账户内为仿真资金），各一个
    base_url；桥绑 loopback、无鉴权。超时/慢告警阈值与掘金桥同构配置，
    缺省回退（本机 loopback 桥默认 10s / 5s / 300s），不写死在调用点。
    """
    cfg = load_config()
    br = cfg.get("iquant_bridge", {}) if isinstance(cfg, dict) else {}
    br = br if isinstance(br, dict) else {}
    sim = br.get("simulation", {}) if isinstance(br.get("simulation"), dict) else {}
    liv = br.get("live", {}) if isinstance(br.get("live"), dict) else {}
    return {
        "available": HttpBridgeDispatcher is not None,
        "simulation": (sim.get("base_url")
                       or "http://127.0.0.1:8790"),
        "live": (liv.get("base_url")
                 or "http://127.0.0.1:8791"),
        "request_timeout_seconds": _positive_float(
            br.get("request_timeout_seconds"), 15.0),
        "slow_response_seconds": _positive_float(
            br.get("slow_response_seconds"), 5.0),
        "slow_warn_interval_seconds": _positive_float(
            br.get("slow_warn_interval_seconds"), 300.0),
    }


def bridge_config() -> dict:
    """读桥地址：simulation/live 两个模式位当前都指向 8790 的 QMT 仿真账户。

    8791 信用腿（CREDIT）保留但非生产、未启用，见 live/bridge/README.md。
    模拟/实盘（信号 vs 真实下单）不由 Core 控制，由 QMT 客户端启动按钮决定。
    """
    q = iquant_config()
    return {"simulation": q["simulation"], "live": q["live"]}


def ths_ui_config() -> dict:
    """读同花顺 UI 通道配置（config.ths_ui 段），缺省值对齐 core.config._defaults()。"""
    cfg = load_config()
    ths = cfg.get("ths_ui", {}) if isinstance(cfg, dict) else {}
    ths = ths if isinstance(ths, dict) else {}
    return {
        "enabled": bool(ths.get("enabled")),
        "available": ThsUiDispatcher is not None,
        "window_title": ths.get("window_title") or "网上股票交易系统5.0",
        "client_exe_path": ths.get("client_exe_path") or "",
        "driver": ths.get("driver") or "clipboard",
        "captcha_ocr": bool(ths.get("captcha_ocr")),
        # 委托价模式（2026-11-07 修：此前该配置项从未透传给 dispatcher，
        # config.ths_ui.price_mode 是死配置；实盘恒走 approval）
        "price_mode": ths.get("price_mode") or "approval",
        # 文件交接层双模式（file_builtin=内置执行器 / direct=同步直呼）
        "execute_mode": ths.get("execute_mode") or "file_builtin",
        "execute_interval_seconds": int(ths.get("execute_interval_seconds") or 5),
        "work_dir": ths.get("work_dir") or "data/ths",
    }


def _positive_float(value, default: float) -> float:
    """配置数值安全解析：缺失/非法/<=0 一律回退默认（配置问题不得抛异常）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def goldminer_config() -> dict:
    """读掘金量化桥配置（config.goldminer 段）。

    桥策略（live/bridge/goldminer_bridge.py）跑在掘金终端内，本平台经
    HttpBridgeDispatcher 以 QMT 桥同构协议访问其本地 HTTP 服务。
    """
    cfg = load_config()
    g = cfg.get("goldminer", {}) if isinstance(cfg, dict) else {}
    g = g if isinstance(g, dict) else {}
    return {
        "available": HttpBridgeDispatcher is not None,
        "base_url": g.get("base_url") or "http://127.0.0.1:7801",
        "token_set": bool(g.get("token")),
        "account_id": g.get("account_id") or "",
        # 桥请求超时（默认 30s：≥30 且 < 主循环 60s；超时按在途处理不判拒单）
        "request_timeout_seconds": _positive_float(
            g.get("request_timeout_seconds"), 30.0),
        # 慢响应告警阈值（默认 15s，明显小于超时；超阈值 risk/bridge_slow）
        "slow_response_seconds": _positive_float(
            g.get("slow_response_seconds"), 15.0),
        # 慢告警窗口（默认 300s）：同一会话每窗口最多一条，窗口内后续慢请求
        # 累计成计数与最慢值，在窗口过期后的首条里汇总（防多端点各报一条）
        "slow_warn_interval_seconds": _positive_float(
            g.get("slow_warn_interval_seconds"), 300.0),
    }


def tq_trade_config() -> dict:
    """读通达信 TQ 交易配置（config.tq_trade 段）。"""
    cfg = load_config()
    tq = cfg.get("tq_trade", {}) if isinstance(cfg, dict) else {}
    tq = tq if isinstance(tq, dict) else {}
    # 通达信报单推送模式（2026-12-30，config.tq_trade.tdx_push_mode）：
    #   batch_auto（默认：归属去重后点底栏『全部发送』一次）/ batch_row（同批
    #   一次 OCR 批量定位+逐行点发送，支持滚动定位）/ serial（逐笔确认，保留）。
    #   非法值回落默认档 batch_auto。
    push_mode = str(tq.get("tdx_push_mode") or "batch_auto").strip().lower()
    if push_mode not in ("serial", "batch_row", "batch_auto"):
        push_mode = "batch_auto"
    return {
        "available": TdxTqDispatcher is not None,
        "account": tq.get("account") or "",
        "account_type": tq.get("account_type") or "stock",
        "price_mode": tq.get("price_mode") or "my",
        "client_path": tq.get("client_path") or "",
        "auto_confirm_dialog": bool(tq.get("auto_confirm_dialog", True)),
        # 通达信报单推送模式（serial / batch_row / batch_auto，见上注释）。
        "tdx_push_mode": push_mode,
        # 「交易信号」自动确认单笔总时限（秒）：定位窗口+OCR+点击+等委托表认领。
        "confirm_timeout": float(tq.get("confirm_timeout") or 12.0),
        # batch_auto 批合并窗口（2026-12-30）：翻页队列 50 行需一次『全部发送』，
        # quiet 容忍逐笔入队间隔，max_wait 限定整批最长汇集时间。
        "tdx_batch_quiet_seconds": float(tq.get("tdx_batch_quiet_seconds") or 1.5),
        "tdx_batch_max_wait_seconds": float(tq.get("tdx_batch_max_wait_seconds") or 30.0),
    }


#: 卖出范围合法取值：platform_only=关闭（存量/外部仓不代卖）/ full=开启。
SELL_SCOPE_VALUES = ("full", "platform_only")


def live_sell_scope() -> str:
    """全局卖出范围默认口径（config.tq_trade.live_sell_scope）。

    2026-11-19 起该值 **只作新建会话的初始档位来源**，会话级
    ``live_sessions.sell_scope`` 优先；运行中切换不反向改写配置。
    platform_only（默认，缺键/非法值回退）= 只卖平台自己买入的部分
    （Position.platform_quantity），纯外部/手工仓不代卖；full = 按整仓卖。
    回测不走本函数（assemble_portfolio 默认 full）。
    """
    cfg = load_config()
    tq = cfg.get("tq_trade", {}) if isinstance(cfg, dict) else {}
    value = str((tq.get("live_sell_scope") if isinstance(tq, dict) else "") or "").strip()
    if value in SELL_SCOPE_VALUES:
        return value
    if value:
        logger.warning(
            "config.tq_trade.live_sell_scope=%r 非法（仅支持 full/platform_only），"
            "回退 platform_only",
            value,
        )
    return "platform_only"


def resolve_session_sell_scope(session,
                               global_scope: Optional[str] = None) -> str:
    """会话生效的卖出范围：会话列优先，NULL/非法回退全局（再回退默认关闭）。

    - ``live_sessions.sell_scope`` ∈ {full, platform_only} → 直接使用（会话级优先）；
    - NULL/非法 → 用 ``global_scope``（调用方预读，避免重复读配置），非法则再调
      ``live_sell_scope()``。
    """
    raw = str(getattr(session, "sell_scope", None) or "").strip()
    if raw in SELL_SCOPE_VALUES:
        return raw
    scope = str(global_scope or "").strip()
    if scope in SELL_SCOPE_VALUES:
        return scope
    return live_sell_scope()


# ---------------------------------------------------------------------------
# 开启「存量/外部仓纳入风控」前的全量对账闸（2026-11-19）
#
# 目的：切到 full 后风控会按整仓卖出，若虚拟账本与柜台已经不一致，会直接把
# 差异变成真实卖单（错卖/漏卖）。因此开启前必须逐项比对：
#   真实现金 ↔ 虚拟现金、真实市值 ↔ 虚拟净值、逐只持仓数量。
#
# 阈值：金额沿用既有口径 max(1000 元, 1%)；逐只持仓**不设容差**（股数是离散
# 整数，任何不一致都意味着重复/漏记，不能靠金额容差掩盖）。盘中还要求柜台
# 快照足够新鲜（≤15 分钟），否则视为证据不足、拒绝开启。
# ---------------------------------------------------------------------------

#: 金额绝对容差（元）与相对容差（1%），沿用现有对账口径。
SELL_SCOPE_GATE_AMOUNT_TOLERANCE = Decimal("1000")
SELL_SCOPE_GATE_PCT_TOLERANCE = Decimal("0.01")
#: 盘中柜台快照最大可接受陈旧时长（秒）：超过即「证据不足」。
SELL_SCOPE_GATE_SNAPSHOT_MAX_AGE_SECONDS = 900


def _gate_dec(value) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return None


def _gate_tolerance(base: Optional[Decimal]) -> Decimal:
    """金额容差 = max(1000 元, |基准| × 1%)。基准缺失时取绝对容差。"""
    if base is None:
        return SELL_SCOPE_GATE_AMOUNT_TOLERANCE
    return max(SELL_SCOPE_GATE_AMOUNT_TOLERANCE,
               abs(base) * SELL_SCOPE_GATE_PCT_TOLERANCE)


def _gate_in_trading_window(now: datetime) -> bool:
    """交易日 09:15–15:05 视为盘中（仅用于要求快照新鲜；不含节假日日历）。"""
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= hm <= 15 * 60 + 5


def _gate_from_payload(payload: dict, source: str,
                       require_fresh_snapshot: bool = False) -> dict:
    """把对账日报 payload 折算成闸门结论（纯函数，便于聚焦测试）。"""
    reasons: List[str] = []
    detail = payload.get("detail") or {}
    if not isinstance(detail, dict):
        detail = {}

    # 1) 现金：柜台可用 vs 虚拟现金
    cash_expected = _gate_dec(payload.get("cash_expected"))
    cash_actual = _gate_dec(payload.get("cash_actual"))
    cash_diff = _gate_dec(payload.get("cash_diff"))
    cash_tol = _gate_tolerance(cash_actual)
    if cash_actual is None:
        reasons.append("缺少柜台现金（无账户快照），无法验证现金口径")
    elif cash_diff is None:
        reasons.append("现金差额无法计算，证据不足")
    elif abs(cash_diff) > cash_tol:
        reasons.append(
            "现金偏差 %s 元超过容差 %s 元（柜台 %s / 虚拟 %s）" % (
                cash_diff, cash_tol, cash_actual, cash_expected))

    # 2) 市值/净值：柜台总资产（已剔除池外）vs 虚拟净值
    equity_expected = _gate_dec(payload.get("equity_expected"))
    equity_actual = _gate_dec(payload.get("equity_actual"))
    equity_diff = None
    if equity_expected is not None and equity_actual is not None:
        equity_diff = equity_actual - equity_expected
    equity_tol = _gate_tolerance(equity_expected)
    if equity_expected is None or equity_actual is None:
        reasons.append("缺少虚拟净值或柜台总资产，无法验证持仓市值")
    elif abs(equity_diff) > equity_tol:
        reasons.append(
            "持仓市值/净值偏差 %s 元超过容差 %s 元（柜台 %s / 虚拟 %s）" % (
                equity_diff, equity_tol, equity_actual, equity_expected))

    # 3) 逐只持仓：只校验虚拟账本里存在的代码（池外仓按设计不归属，不影响开关）
    pos_diffs = []
    for item in (detail.get("position_diffs") or []):
        try:
            virtual_qty = int(item.get("virtual_qty") or 0)
            counter_qty = int(item.get("counter_qty") or 0)
        except (TypeError, ValueError):
            continue
        if virtual_qty <= 0:
            continue
        code = str(item.get("stock_code") or "")
        pos_diffs.append({"stock_code": code, "counter_qty": counter_qty,
                          "virtual_qty": virtual_qty})
        if counter_qty != virtual_qty:
            reasons.append("%s 柜台 %d 股 ≠ 虚拟 %d 股" % (
                code, counter_qty, virtual_qty))

    # 4) 盘中要求快照新鲜
    snap_at = detail.get("snapshot_at")
    if require_fresh_snapshot:
        fresh = False
        if snap_at:
            try:
                ts = datetime.strptime(str(snap_at), "%Y-%m-%d %H:%M:%S")
                fresh = (now_shanghai() - ts).total_seconds() <= \
                    SELL_SCOPE_GATE_SNAPSHOT_MAX_AGE_SECONDS
            except (TypeError, ValueError):
                fresh = False
        if not fresh:
            reasons.append(
                "柜台快照过期或缺失（%s，要求 %d 分钟内），证据不足" % (
                    snap_at or "无", SELL_SCOPE_GATE_SNAPSHOT_MAX_AGE_SECONDS // 60))

    return {
        "passed": not reasons,
        "source": source,
        "reasons": reasons,
        "snapshot_at": snap_at,
        "cash": {
            "expected": str(cash_expected) if cash_expected is not None else None,
            "actual": str(cash_actual) if cash_actual is not None else None,
            "diff": str(cash_diff) if cash_diff is not None else None,
            "tolerance": str(cash_tol),
        },
        "equity": {
            "expected": (str(equity_expected)
                         if equity_expected is not None else None),
            "actual": str(equity_actual) if equity_actual is not None else None,
            "diff": str(equity_diff) if equity_diff is not None else None,
            "tolerance": str(equity_tol),
        },
        "position_diffs": pos_diffs,
    }


def evaluate_sell_scope_gate(db: Session, session_id: int,
                             engine=None) -> dict:
    """开启 full 前的全量对账闸（只读，不触发任何柜台请求/改账）。

    - 会话运行中：用引擎内存态 + 最新柜台快照即时比对（要求快照 ≤15 分钟）；
    - 会话未运行：用最近一份对账日报；从未启动过的会话无仓可代卖，直接放行；
    - 证据不足或偏差超阈值 → passed=False，并给出具体差在哪。
    """
    if engine is not None and hasattr(engine, "_build_reconciliation_report"):
        try:
            payload = engine._build_reconciliation_report(db)
        except Exception as exc:  # noqa: BLE001 — 闸门失败按拒绝处理
            return {"passed": False, "source": "engine_error",
                    "reasons": ["对账计算失败：%s" % exc],
                    "snapshot_at": None, "cash": {}, "equity": {},
                    "position_diffs": []}
        return _gate_from_payload(
            payload, "engine",
            require_fresh_snapshot=_gate_in_trading_window(now_shanghai()))

    row = (db.query(LiveReconciliationReport)
           .filter(LiveReconciliationReport.live_session_id == session_id)
           .order_by(LiveReconciliationReport.report_date.desc(),
                     LiveReconciliationReport.id.desc())
           .first())
    if row is not None:
        return _gate_from_payload(serialize_reconciliation_report(row),
                                  "daily_report")
    session = (db.query(LiveSession)
               .filter(LiveSession.id == session_id).first())
    if session is not None and getattr(session, "started_at", None) is None:
        return {"passed": True, "source": "never_started", "reasons": [],
                "snapshot_at": None, "cash": {}, "equity": {},
                "position_diffs": []}
    return {"passed": False, "source": "no_evidence",
            "reasons": ["会话未运行且没有对账日报，无法验证账本一致性；"
                        "请先启动会话生成快照/日报后再开启"],
            "snapshot_at": None, "cash": {}, "equity": {},
            "position_diffs": []}


def _pct_or_none(value) -> Optional[Decimal]:
    """比例型护栏字段归一：None / 0 / 负数 / 非数字 → None（不设限）。

    ``portfolio_strategies.max_single_position_pct`` / ``min_cash_reserve_pct``
    的默认语义：「NULL 或 0 一律视为不设限」，保证未填写时与接线前行为逐字一致。
    超出 (0, 1] 的值按原值使用（>1 等价不约束，但保留用户填写值便于审计）。
    """
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec


#: 实盘交易引擎：key -> (渠道标识, 中文名)。渠道标识是 Core 状态机/前端识别的通道名。
#: 四引擎：QMT 通道 / 掘金量化桥 / 通达信 TQ / 同花顺 UI 自动化。
ENGINES_META = {
    "goldminer": ("goldminer_bridge", "掘金量化（HTTP 桥）"),
    "tdx": ("tdx_tq", "通达信 TQ 交易"),
    "ths": ("ths_ui", "同花顺独立交易（UI 自动化）"),
    "iquant": ("iquant_bridge", "QMT 通道"),
}


def default_engine() -> str:
    """未显式选引擎时的默认值：tq_trade.default_engine 优先（A-6，用户主通道 tdx）；
    未配置/空/非法值时沿用旧行为（ths_ui.enabled → ths，否则 iquant）。"""
    cfg = load_config()
    tq = cfg.get("tq_trade", {}) if isinstance(cfg, dict) else {}
    value = str((tq.get("default_engine") if isinstance(tq, dict) else "") or "").strip()
    if value in ENGINES_META:
        return value
    ths = ths_ui_config()
    return "ths" if (ths["enabled"] and ths["available"]) else "iquant"


def session_engine(session) -> str:
    """session 生效引擎：显式值优先；NULL（升级前的历史会话）回退全局默认。

    全局默认自 A-6 起为 tq_trade.default_engine（SystemConfig 可配，默认 tdx）；
    未配置时沿用旧行为（ths_ui.enabled → ths，否则 iquant）。
    qmt 通道已移除：历史 qmt 会话的显式值不再进白名单，同样回退默认引擎。
    **不自动改指 iquant**——miniQMT 与 QMT 通道是不同终端与不同账户，
    静默改指可能把委托打到非预期账户；需要切换请显式修改会话 engine。
    """
    explicit = getattr(session, "engine", None)
    return explicit if explicit in ENGINES_META else default_engine()


# ---------------------------------------------------------------------------
# 资金基准（2026-11-16 实盘资金基准对齐）
# ---------------------------------------------------------------------------

def session_baseline_value(session_row) -> Optional[float]:
    """会话资金基准：baseline_value 优先，回退旧列 live_capital。"""
    if session_row is None:
        return None
    for attr in ("baseline_value", "live_capital"):
        value = getattr(session_row, attr, None)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def latest_account_snapshot_row(db: Session, session_id: int):
    """本会话最近一次账户快照（取不到返回 None；异常按无数据处理）。"""
    try:
        return (
            db.query(LiveAccountSnapshot)
            .filter(LiveAccountSnapshot.live_session_id == session_id)
            .order_by(LiveAccountSnapshot.id.desc())
            .first()
        )
    except Exception:  # noqa: BLE001 — 取不到按无数据，不阻断启动
        return None


def latest_account_total_asset(db: Session, session_id: int) -> Optional[float]:
    """最近一次账户快照的真实总资产（供「只缩不放」的 min 截断与重置锚点）。"""
    row = latest_account_snapshot_row(db, session_id)
    if row is None:
        return None
    try:
        total = float(row.total_asset or 0)
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


def resolve_effective_baseline(db: Session, session_row, session_id: int) -> Optional[float]:
    """起账基准 = min(填写基准, 真实总资产)——只缩不放，且**只在未起账时截断一次**。

    填写值超过真实总资产时，起账按真实总资产截断（写入侧另由 API 拒绝）；
    无填写值/无真实快照时返回填写值（可能为 None → 沿用各组合 initial_capital）。

    P0（2026-11-18）：基准一经设定（``baseline_set_at`` 非空）必须冻结，后续重启
    只重读账本。旧实现每次 build_engine 都拿「当前最新账户快照总资产」重新截断，
    而快照总资产随盘中持仓市值波动 → 每次重启都把虚拟现金重新锚到当日的真实
    总资产，表现为「重启一次账本变一个数」（实测同一会话柜台可用恒 10,414.71，
    虚拟现金 7,464.19 → 7,134.19 → 8,183.19 → 6,942.19）。需要重设基准只能走
    reset_baseline（会递增 baseline_version 并重捕接缝）。
    """
    value = session_baseline_value(session_row)
    if value is None or value <= 0:
        return None
    if getattr(session_row, "baseline_set_at", None) is not None:
        return value
    total = latest_account_total_asset(db, session_id)
    if total is not None and total < value:
        return total
    return value


def split_baseline_amount(base_value, weights: List[float]) -> List[Decimal]:
    """按权重把会话基准切给各组合（最大余数法落到分，最后一组承接余数）。

    与 ``build_engine`` 起账切分同一实现——展示用的「各组合生效资金」必须与
    真正起账切出来的数逐分一致，否则页面上的基准与实际仓位口径会打架。
    """
    count = len(weights)
    if count == 0:
        return []
    base_dec = Decimal(str(base_value)).quantize(Decimal("0.01"))
    total_weight = sum(weights)
    out: List[Decimal] = []
    remaining = base_dec
    for idx, weight in enumerate(weights):
        last = idx == count - 1
        if total_weight > 0:
            if last:
                amt = remaining
            else:
                amt = (base_dec * Decimal(str(weight)) / Decimal(str(total_weight))
                       ).quantize(Decimal("0.01"))
                if amt > remaining:
                    amt = remaining
                remaining -= amt
        else:
            amt = (base_dec / Decimal(count)).quantize(Decimal("0.01"))
            if last:
                amt = remaining
            remaining -= amt
        out.append(amt)
    return out


# 资金基准来源标签（会话状态接口 / 前端横幅共用，禁止各写一份字面量）。
CAPITAL_BASELINE_SOURCE_FILLED = "live_capital"
CAPITAL_BASELINE_SOURCE_FALLBACK = "initial_capital"
# 基准变更的顺延单兜底文案（无存量顺延单/未重置时展示）。
# 有存量单时由 _deferred_recalc_notice() 按订单 baseline_version 动态生成，
# 不再用「一律不重算」的静态说法误导已勾选 recalc_deferred 的场景。
CAPITAL_BASELINE_DEFERRED_NOTE = (
    "基准变更只影响新信号；存量顺延单不会按新基准重算，需放弃或重跑")


def _deferred_recalc_notice(db: Session, session, baseline_version: int) -> str:
    """按存量顺延单的 baseline_version 生成与现状一致的提示（2026-12-14）。

    - 无 deferred → 明确「当前无存量顺延单」；
    - 会话尚未重置（v0）→ 沿用启动口径的静态兜底；
    - 所有 deferred 的 baseline_version == 会话版本 → 已对齐；再按本次重置
      （baseline_set_at 之后）是否有 ``capital_baseline_recalc`` 审计事件区分
      「已按份额比重算」与「仅打版本、数量未变」；
    - 仍有旧版本订单 → 明确笔数并提示放弃或重跑。
    """
    sid = int(session.id)
    rows = (
        db.query(LiveOrder)
        .filter(LiveOrder.live_session_id == sid,
                LiveOrder.status == "deferred")
        .all()
    )
    if not rows:
        return "当前无存量顺延单"
    if baseline_version <= 0:
        return "资金基准尚未重置；存量 %d 笔顺延单沿用启动口径" % len(rows)

    aligned = [
        o for o in rows
        if int(getattr(o, "baseline_version", 0) or 0) == baseline_version
    ]
    stale = len(rows) - len(aligned)
    set_at = getattr(session, "baseline_set_at", None)
    cutoff = str(set_at)[:19] if set_at else ""
    recalced = 0
    if cutoff:
        for ev in (
            db.query(LiveDecisionEvent)
            .filter(LiveDecisionEvent.live_session_id == sid,
                    LiveDecisionEvent.gate == "capital_baseline_recalc")
            .all()
        ):
            if str(getattr(ev, "created_at", None) or "")[:19] >= cutoff:
                recalced += 1

    parts = []
    if aligned:
        if recalced:
            parts.append(
                "存量 %d 笔顺延单已对齐基准 v%d 并按份额比重算（卖出单不动）"
                % (len(aligned), baseline_version))
        else:
            parts.append(
                "存量 %d 笔顺延单已标记基准 v%d，本轮数量未变"
                % (len(aligned), baseline_version))
    if stale:
        parts.append("另有 %d 笔仍停留在旧基准版本，需放弃或重跑" % stale)
    if not stale and not recalced:
        parts.append("如需同步放大，请在重置弹窗勾选「同步重算存量顺延买单」")
    return "；".join(parts)


def capital_baseline_status(
    db: Session,
    session_id: int,
    session_row=None,
    links=None,
    probe: bool = False,
) -> Optional[dict]:
    """资金基准来源与**实际生效值**（2026-12-01：回落不再静默）。

    口径（与 build_engine 起账同一实现）：
      * ``source=live_capital``：会话填写了基准 → ``effective_value`` =
        min(填写值, 真实总资产)（只缩不放），按各组合 initial_capital 占比切分；
      * ``source=initial_capital``：未填写 → 各组合按自身 ``initial_capital``
        起账，``fallback=True``，页面红字提示 + 引擎每日落一条 decision 事件
        （gate=capital_baseline / action=fallback）。

    账户资产：``counter_total_asset`` 优先取本会话最近账户快照；``probe=True``
    先实时探测通道（只读，不下单），失败再回退快照。**建议基准取总资产，
    不是可用现金**（可用现金只在页面上作参考，不参与基准计算）。
    """
    session = session_row
    if session is None:
        session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    if links is None:
        links = (
            db.query(LiveSessionPortfolio)
            .filter(LiveSessionPortfolio.session_id == session_id)
            .all()
        )
    pids = [int(link.portfolio_strategy_id) for link in links]
    ps_rows = {}
    if pids:
        ps_rows = {
            row.id: row for row in
            db.query(PortfolioStrategy).filter(PortfolioStrategy.id.in_(pids)).all()
        }
    filled_value = session_baseline_value(session)
    effective_value = resolve_effective_baseline(db, session, session_id)
    fallback = effective_value is None

    weights: List[float] = []
    initial_caps: List[float] = []
    for pid in pids:
        row = ps_rows.get(pid)
        try:
            cap = float(getattr(row, "initial_capital", 0) or 0) if row else 0.0
        except (TypeError, ValueError):
            cap = 0.0
        initial_caps.append(cap)
        weights.append(cap)
    split = split_baseline_amount(effective_value, weights) if not fallback else []
    portfolio_items = []
    effective_total = Decimal("0")
    for idx, pid in enumerate(pids):
        if fallback:
            amt = Decimal(str(initial_caps[idx])).quantize(Decimal("0.01"))
        else:
            amt = split[idx]
        effective_total += amt
        portfolio_items.append({
            "portfolio_id": pid,
            "initial_capital": initial_caps[idx],
            "effective_capital": float(amt),
        })

    # 柜台总资产（建议基准）：优先实时探测（probe），否则用最近快照。
    counter_total = None
    counter_cash = None
    counter_at = None
    counter_source = None
    if probe:
        preview, _error = account_preview_by_engine(
            db, session_engine(session), mode=getattr(session, "mode", None))
        if preview:
            counter_total = preview.get("total_asset")
            counter_cash = preview.get("available")
            counter_at = preview.get("captured_at")
            counter_source = preview.get("source")
    if counter_total is None:
        snap = latest_account_snapshot_row(db, session_id)
        if snap is not None:
            try:
                counter_total = (
                    float(snap.total_asset)
                    if snap.total_asset is not None else None)
                counter_cash = (
                    float(snap.available_cash)
                    if getattr(snap, "available_cash", None) is not None else None)
            except (TypeError, ValueError):
                counter_total = None
            counter_at = (
                snap.captured_at.isoformat() if snap.captured_at else None)
            counter_source = "snapshot"

    try:
        deferred_count = int(
            db.query(func.count(LiveOrder.id))
            .filter(
                LiveOrder.live_session_id == session_id,
                LiveOrder.status == "deferred",
            )
            .scalar() or 0)
    except Exception:  # noqa: BLE001 — 计数失败不影响基准展示
        deferred_count = 0
    try:
        deferred_notice = _deferred_recalc_notice(
            db, session, int(getattr(session, "baseline_version", 0) or 0))
    except Exception:  # noqa: BLE001 — 提示生成失败回退旧文案，不阻断基准展示
        deferred_notice = CAPITAL_BASELINE_DEFERRED_NOTE

    effective_total = effective_total.quantize(Decimal("0.01"))
    hint = ""
    if fallback:
        hint = ("资金基准未设置，当前按组合初始资金 %s 执行，仓位按此计算"
                % _money_text(effective_total))
    return {
        "source": (CAPITAL_BASELINE_SOURCE_FALLBACK if fallback
                   else CAPITAL_BASELINE_SOURCE_FILLED),
        "fallback": fallback,
        "filled_value": filled_value,
        "effective_value": effective_value,
        "effective_total": float(effective_total),
        "baseline_mode": getattr(session, "baseline_mode", None),
        "baseline_set_at": getattr(session, "baseline_set_at", None),
        "baseline_version": int(getattr(session, "baseline_version", 0) or 0),
        "portfolios": portfolio_items,
        "counter_total_asset": counter_total,
        "counter_available_cash": counter_cash,
        "counter_captured_at": counter_at,
        "counter_source": counter_source,
        "suggested_value": counter_total,
        "hint": hint,
        "deferred_order_count": deferred_count,
        "deferred_recalc_notice": deferred_notice,
    }


def _money_text(value) -> str:
    """金额文案（千分位两位小数）；异常回退原样字符串。"""
    try:
        return "{:,.2f}".format(float(value))
    except (TypeError, ValueError):
        return str(value)


def make_dispatcher(engine: str, mode: str = "simulation", session_id: int = 0):
    """按引擎标识构造 dispatcher（tdx/ths 两个独立通道 + QMT/掘金 HTTP 桥）。

    依赖缺失/未配置时抛 RuntimeError，由 start_session 转成 503 明确告警，
    绝不静默回退到别的通道（避免"以为在通达信下单、实际打到 QMT"）。

    QMT 双桥：mode == "live" 走真实资金桥（8791），其余一律走仿真桥
    （8790）——未知 mode 绝不落到真实资金桥。
    """
    if engine == "ths":
        if ThsUiDispatcher is None:
            raise RuntimeError("未安装同花顺 UI 自动化依赖（pywinauto/pyperclip）")
        ths = ths_ui_config()
        return ThsUiDispatcher(
            window_title=ths["window_title"], client_exe_path=ths["client_exe_path"],
            captcha_ocr=ths["captcha_ocr"],
            execute_mode=ths["execute_mode"],
            execute_interval_seconds=ths["execute_interval_seconds"],
            work_dir=ths["work_dir"],
            session_id=session_id,
            price_mode=ths["price_mode"],
        )
    if engine == "tdx":
        if TdxTqDispatcher is None:
            raise RuntimeError("通达信 TQ 交易通道不可用")
        cfg = tq_trade_config()
        dispatcher = TdxTqDispatcher(
            account=cfg["account"], account_type=cfg["account_type"],
            price_mode=cfg["price_mode"], client_path=cfg["client_path"],
            auto_confirm_dialog=cfg["auto_confirm_dialog"],
            confirm_timeout=cfg["confirm_timeout"],
            push_mode=cfg.get("tdx_push_mode", "batch_auto"),
            batch_quiet=cfg.get("tdx_batch_quiet_seconds", 1.5),
            batch_max_wait=cfg.get("tdx_batch_max_wait_seconds", 30.0),
        )
        # 确认器观测（2026-12-01）：tdx_confirm/meta.txt 记录会话号，便于定位
        # 「哪个会话/哪个入口在下单」。属性缺失时忽略（不影响下单）。
        try:
            dispatcher.session_id = session_id
        except Exception:  # noqa: BLE001
            pass
        return dispatcher
    if engine == "goldminer":
        if HttpBridgeDispatcher is None:
            raise RuntimeError("HttpBridgeDispatcher not available")
        g = goldminer_config()
        # 掘金桥 /quote 走 gm history_n（云端历史服务，首次 >10s）+ 桥内全局锁
        # 串行 → 超时/慢阈值读 config.goldminer（默认 30s / 15s）。
        return HttpBridgeDispatcher(
            base_url=g["base_url"],
            timeout=g["request_timeout_seconds"],
            slow_threshold=g["slow_response_seconds"],
            slow_warn_interval=g["slow_warn_interval_seconds"],
            channel="goldminer_bridge",
        )
    if engine == "iquant":
        q = iquant_config()
        if HttpBridgeDispatcher is None:
            raise RuntimeError("HttpBridgeDispatcher not available")
        # mode 语义显式：live=真实资金桥（8791），其余（simulation/未知）一律
        # 仿真桥（8790）——配置错误不得把请求打到真实资金桥。
        base_url = q["live"] if mode == "live" else q["simulation"]
        return HttpBridgeDispatcher(
            base_url=base_url,
            timeout=q["request_timeout_seconds"],
            slow_threshold=q["slow_response_seconds"],
            slow_warn_interval=q["slow_warn_interval_seconds"],
            channel="iquant_bridge",
        )
    # 未知引擎明确报错，绝不静默回退
    raise RuntimeError(
        "未知交易引擎：%s（可用：%s）" % (engine, "/".join(ENGINES_META)))


#: engine 标识 → 该会话主行情源在降级链中的名称（避免把同一源重复挂在链上）。
_ENGINE_QUOTE_SOURCE = {
    "tdx": "tq", "ths": "tq", "alert": "tq",
    "iquant": "iquant", "goldminer": "goldminer",
}


def build_quote_fallback(primary, engine: str):
    """J5：按 live.quote_fallback 配置包装 1m 行情源（默认关闭 → 原样返回）。

    只影响 BarPoller 的行情读取；交易/持仓/撤单仍走 ``primary``，降级不改变
    下单通道。备用源构造失败只告警并跳过，链为空时保持单源运行。
    """
    try:
        live_cfg = (load_config() or {}).get("live") or {}
    except Exception:  # noqa: BLE001 — 配置异常按未启用
        return primary
    section = live_cfg.get("quote_fallback") or {}
    if not isinstance(section, dict) or not bool(section.get("enabled", False)):
        return primary
    chain = section.get("chain") or []
    own = _ENGINE_QUOTE_SOURCE.get(str(engine or ""), "")
    providers = [("primary", primary)]
    for raw_name in chain:
        name = str(raw_name or "").strip().lower()
        if not name or name == own:
            continue
        try:
            disp = _build_quote_provider(name)
        except Exception:  # noqa: BLE001 — 备用源不可构造不影响主链路
            logger.warning("quote fallback: 备用源 %s 构造失败", name, exc_info=True)
            continue
        if disp is not None:
            providers.append((name, disp))
    if len(providers) <= 1:
        logger.warning(
            "quote fallback: 已启用但没有可用备用源（chain=%s），按单源运行", chain)
        return primary
    logger.info("quote fallback enabled: %s", [n for n, _ in providers])
    return FallbackQuoteDispatcher(providers)


def _build_quote_provider(name: str):
    """构造备用行情源（只读行情；交易方法不参与降级链）。"""
    if name == "tq":
        if TdxTqDispatcher is None:
            return None
        return TdxTqDispatcher()
    if name == "iquant":
        if HttpBridgeDispatcher is None:
            return None
        q = iquant_config()
        return HttpBridgeDispatcher(
            base_url=q["simulation"], channel="iquant_bridge")
    if name == "goldminer":
        if HttpBridgeDispatcher is None:
            return None
        g = goldminer_config()
        return HttpBridgeDispatcher(
            base_url=g["base_url"],
            timeout=g["request_timeout_seconds"],
            slow_threshold=g["slow_response_seconds"],
            slow_warn_interval=g["slow_warn_interval_seconds"],
            channel="goldminer_bridge",
        )
    logger.warning(
        "quote fallback: 未知行情源 %s（支持 tq/iquant/goldminer）", name)
    return None


def bridge_probe_message(channel: str, reason: Optional[str], base_url: str) -> str:
    """桥启动闸提示（按探测失败类型分级，避免把人误导成「策略没加载」）。

    reason 来自 HttpBridgeDispatcher.last_probe_error：
    refused=端口无监听 / timeout=已监听但无响应 / protocol=应答格式不符。
    """
    label = ("掘金桥" if channel == "goldminer_bridge"
             else "QMT 通道" if channel == "iquant_bridge" else "桥")
    if reason == "refused":
        return ("%s进程未启动（%s 端口无监听）：桥策略可能未运行，"
                "或启动时卡在 SDK 查询" % (label, base_url))
    if reason == "timeout":
        return ("%s端口已监听但无响应（%s）：桥策略可能卡在 SDK 查询"
                "（终端显示“运行中”不代表查询可用）" % (label, base_url))
    if reason == "protocol":
        return "%s应答格式不符（%s，期望 HTTP 桥协议）" % (label, base_url)
    return "%s不可达（%s）：请检查桥策略是否运行及端口配置" % (label, base_url)


#: B4：通道能力矩阵（前端据此置灰不支持的配置，后端在启动时软提示）。
#: 口径来自各 dispatcher 实现：备注精确认领仅 HTTP 桥（iquant/goldminer）支持；
#: 拆单仅通达信 TQ 通道支持；其余能力四通道一致。
CHANNEL_CAPABILITIES: Dict[str, Dict[str, bool]] = {
    "tdx": {
        "place_order": True, "cancel_order": True, "quotes": True,
        "limit_price": True, "remark_claim": False, "split_order": True,
        "premarket_limit": True,
    },
    "ths": {
        "place_order": True, "cancel_order": True, "quotes": True,
        "limit_price": True, "remark_claim": False, "split_order": False,
        "premarket_limit": True,
    },
    "iquant": {
        "place_order": True, "cancel_order": True, "quotes": True,
        "limit_price": True, "remark_claim": True, "split_order": False,
        "premarket_limit": True,
    },
    "goldminer": {
        "place_order": True, "cancel_order": True, "quotes": True,
        "limit_price": True, "remark_claim": True, "split_order": False,
        "premarket_limit": True,
    },
}

#: 能力中文名（顺序即前端展示顺序）。
CHANNEL_CAPABILITY_LABELS = {
    "place_order": "下单", "cancel_order": "撤单", "quotes": "行情",
    "limit_price": "限价", "remark_claim": "备注认领",
    "split_order": "拆单", "premarket_limit": "盘前限价",
}


def engine_status(engine: Optional[str]) -> dict:
    """引擎清单 + 已配置情况（前端下拉与通道条共用）。"""
    ths = ths_ui_config()
    tq = tq_trade_config()
    items = []
    for key, (channel, label) in ENGINES_META.items():
        configured = True
        detail = ""
        if key == "ths":
            configured = ths["available"]
            detail = "依赖未安装（pywinauto/pyperclip）" if not configured else ths["window_title"]
        elif key == "tdx":
            configured = tq["available"]
            detail = "通达信 TQ（需客户端已登录资金账号）" if configured else "通道不可用"
        elif key == "goldminer":
            g = goldminer_config()
            configured = g["available"]
            # token/账号在桥脚本（goldminer_bridge.py）内配置并注入 gm SDK；
            # 平台侧 config.goldminer.token 不参与连通性判断，留空不影响可用性，
            # 只是「平台没有单独记录」。这里不能写成「未配」制造不可用错觉。
            detail = "%s（token/账号在桥脚本内配置）" % g["base_url"]
        elif key == "iquant":
            q = iquant_config()
            configured = q["available"]
            detail = "仿真 %s / 实盘 %s" % (q["simulation"], q["live"])
        else:
            continue
        caps = dict(CHANNEL_CAPABILITIES.get(key, {}))
        items.append({
            "key": key, "channel": channel, "label": label,
            "configured": configured, "detail": detail,
            "capabilities": caps,
            "capability_limits": [CHANNEL_CAPABILITY_LABELS[k]
                                  for k, ok in caps.items() if not ok],
        })
    current = engine or default_engine()
    # 未知引擎（如历史 qmt）回退 tdx 展示，避免前端 active 为 None
    channel, label = ENGINES_META.get(current, ENGINES_META["tdx"])
    caps_key = current if current in CHANNEL_CAPABILITIES else "tdx"
    return {
        "engine": current, "active": channel, "label": label, "engines": items,
        "capabilities": dict(CHANNEL_CAPABILITIES.get(caps_key, {})),
        "capability_labels": dict(CHANNEL_CAPABILITY_LABELS),
        "ths_ui": ths, "tq_trade": tq, "bridge": bridge_config(),
    }


#: 通道探活结果 TTL：30s。理由：桥 /ping 实测 0.6–3.0s（掘金桥内全局锁串行排队），
#: 而同一页面会在数秒内重复请求同一通道（通道条 + 健康总览 + 守护清单）。
#: 30s 与引擎主循环心跳（60s）同量级但更短：既能挡住连点/多入口的重复打桥，
#: 又不会让刚启动的客户端等到下一分钟才转绿。
_PROBE_TTL_SECONDS = 30.0
#: 探活硬超时**按通道类型区分**（2026-11-19 修正）：
#: - 窗口枚举（tdx/ths）是纯 ctypes 调用，毫秒级，0.5s 足够；
#: - HTTP 桥（goldminer/iquant）的 /ping 实测 3.02s、抖动可到 5.04s（桥内全局锁
#:   + GIL 排队）。给 6s 留出抖动余量，避免「本来能成功」的慢应答被判超时。
_PROBE_TIMEOUT_WINDOW_SECONDS = 0.5
_PROBE_TIMEOUT_BRIDGE_SECONDS = 6.0
#: 超时/预算耗尽的「降级结果」同样写缓存（值=上次已知状态，标注沿用/降级）：
#: 30s 内重复刷新不再重付完整超时（此前掘金 5s 超时结果不落缓存，导致每次打开
#: 都重付一次，二次打开稳定 6.9–8.9s）。降级条目标记 ``degraded``，展示继续
#: 显示「探活超时，沿用上次结果」，不会把沿用值伪装成刚探到的实时值。
_PROBE_DEGRADED_TTL_SECONDS = 30.0
#: {通道键: {"ts": 单调时钟时点, "online": 是否在线, "degraded": 是否降级沿用,
#:           "note": 探活结论代码}}
_PROBE_CACHE: Dict[str, dict] = {}
_PROBE_CACHE_LOCK = threading.Lock()
#: {（通道键, base_url）: 复用的探针 dispatcher}。构造 HTTP 桥探针要建
#: ``httpx.Client``（Windows 加载证书链 0.77–0.83s），复用后缓存命中不再付这笔钱。
_PROBE_DISPATCHERS: Dict[Tuple[str, str], object] = {}
_PROBE_DISPATCHERS_LOCK = threading.Lock()

#: 探活结论代码 → 给用户看的说明（超预算时必须如实标注「沿用上次结果」）。
_PROBE_NOTE_TEXT = {
    "ok": "",
    "cache": "",
    "timeout": "探活超时，沿用上次结果",
    "timeout_no_baseline": "探活超时，无上次结果（暂判离线）",
    "budget": "本轮探活预算已耗尽，沿用上次结果",
    "budget_no_baseline": "本轮探活预算已耗尽，无上次结果（暂判离线）",
}


def _known_engine_online(engine) -> Optional[bool]:
    """引擎内存里最近一次已知的在线状态（不新发探针；未知返回 None）。

    ``LiveEngine._tick_main`` 每轮都调 dispatcher.heartbeat() 并写
    ``_bridge_online``，页面请求只需读这个值，避免与引擎共用慢桥排队。
    """
    for attr in ("bridge_online", "_bridge_online"):
        val = getattr(engine, attr, None)
        if val is not None:
            return bool(val)
    return None


def _live_bridge_online(engine) -> Optional[bool]:
    """运行中引擎的桥在线状态：只读引擎内存最近已知值（**不新发 /ping**）。

    2026-11-30：此前兜底会直接 ``dispatcher.heartbeat()``——TDX/TQ 通道忙时该调用
    会排到 30s 以上直至 500，前端一刷新就卡死。桥探活由引擎主循环负责写
    ``_bridge_online``，页面只读，未知就返回 None 由界面显示「未知」。
    """
    return _known_engine_online(engine)


def _iso_opt(dt: Optional[datetime]) -> Optional[str]:
    """任意 naive 时间 → 带 +08:00 的 ISO（引擎内存时间为上海墙钟）。"""
    return _iso_cst(dt) if dt is not None and dt.tzinfo is None else (
        dt.isoformat() if dt is not None else None)


def _native_minute_status(engine) -> dict:
    """原生分钟数据源运行态（未启用/未运行 → ``{"enabled": False}``）。

    数据来自 BarPoller 的 ``NativeMinuteDispatcher.minute_health``：最后前进
    时刻、滞后秒数、是否已回落快照合成及原因。工作台常驻提示据此升级告警。
    """
    if engine is None:
        return {"enabled": False}
    try:
        poller = getattr(engine, "_bar_poller", None)
        dispatcher = getattr(poller, "_dispatcher", None)
        health = getattr(dispatcher, "minute_health", None)
        if health is None:
            return {"enabled": False}
        data = dict(health.status())
        # 本地 .lc1 新鲜度（只 stat）：末级源有没有当日数据取决于外部下载工具，
        # 平台只能给「文件多久没写入」这个第三方信号（与标签停滞判定互补）。
        status_fn = getattr(dispatcher, "local_file_status", None)
        if callable(status_fn):
            try:
                local = status_fn()
            except Exception:  # noqa: BLE001
                local = None
            if local is not None:
                data["local_files"] = local
        return data
    except Exception:  # noqa: BLE001 — 观测字段异常不影响会话详情
        return {"enabled": False}


def _engine_state_freshness(engine) -> Tuple[Optional[str], bool]:
    """引擎状态新鲜度：(checked_at, stale)。

    ``checked_at`` 取引擎最近一次主循环 tick 时点（``_last_tick_at``，naive 上海
    时间）；超过 ``max(180s, 3×poll_interval)`` 未更新视为可能过期（引擎卡住/
    线程池饿死），置 ``stale=True``。取不到 tick 时点时返回 (None, False)。
    """
    last_tick = getattr(engine, "_last_tick_at", None)
    if not isinstance(last_tick, datetime):
        return None, False
    if last_tick.tzinfo is None:
        now = datetime.now(_SH_TZ).replace(tzinfo=None)
    else:
        now = datetime.now(_SH_TZ)
    try:
        poll = float(getattr(engine, "_poll_interval", 60) or 60)
    except (TypeError, ValueError):
        poll = 60.0
    stale = (now - last_tick).total_seconds() > max(180.0, 3.0 * poll)
    return last_tick.strftime("%Y-%m-%d %H:%M:%S"), stale


def _window_present(engine_key: str) -> bool:
    """该通道客户端是否有可见顶层窗口（进程映像名匹配）。失败一律判不在。

    实现已下沉到 ``win_dialog_scope.client_window_present``（watchdog 盘前判据
    共用同一套 ctypes 探测），行为不变：**刻意不碰 TQ / 同花顺 UI**。
    """
    from core.engine.live.win_dialog_scope import client_window_present
    return client_window_present(engine_key)


class _WindowProbe:
    """把「客户端窗口是否存在」包装成 heartbeat()，复用探活 TTL/超时机制。"""

    def __init__(self, engine_key: str):
        self._engine_key = engine_key

    def heartbeat(self) -> bool:
        return _window_present(self._engine_key)


def _probe_dispatcher_for(engine_key: Optional[str], mode: Optional[str] = None):
    """无运行引擎时该通道的探针对象；依赖缺失/未支持返回 None。

    - tdx / ths：本机客户端窗口存在性（不碰 TQ / UI 自动化）；
    - goldminer / iquant：对应 HTTP 桥 /ping（常驻服务，与会话无关）。

    iquant 按会话 ``mode`` 选桥：``live`` 探真实资金桥（8791），其余
    （simulation/未知）一律探仿真桥（8790）——与 ``make_dispatcher`` 同口径，
    未知 mode 绝不落到真实资金桥。

    HTTP 探针**按 (通道, base_url) 复用**：``HttpBridgeDispatcher`` 构造时建
    ``httpx.Client``，Windows 下加载证书链实测 0.77–0.83s；若每次探活都新建，
    30s 探活缓存带来的收益会被抹平（实测缓存命中后二次打开仍需 1.8s，其中
    2×0.82s 全是建 client）。桥是常驻无状态服务，复用同一个 client 不影响语义，
    /ping 的硬超时仍由 ``_probe_online_quick`` 的线程 join 兜底。
    """
    if engine_key in ("tdx", "ths"):
        return _WindowProbe(engine_key)
    if engine_key not in ("goldminer", "iquant") or HttpBridgeDispatcher is None:
        return None
    if engine_key == "goldminer":
        base_url = goldminer_config()["base_url"]
    else:
        q = iquant_config()
        base_url = (q["live"] if str(mode or "").strip().lower() == "live"
                    else q["simulation"])
    cache_key = (engine_key, base_url)
    with _PROBE_DISPATCHERS_LOCK:
        probe = _PROBE_DISPATCHERS.get(cache_key)
        if probe is None:
            probe = HttpBridgeDispatcher(base_url=base_url)
            _PROBE_DISPATCHERS[cache_key] = probe
        return probe


def _probe_timeout_for(engine_key: Optional[str]) -> float:
    """该通道单次探活的硬超时：窗口类 0.5s / HTTP 桥 6s（见常量注释）。"""
    if engine_key in ("goldminer", "iquant"):
        return _PROBE_TIMEOUT_BRIDGE_SECONDS
    return _PROBE_TIMEOUT_WINDOW_SECONDS


def _probe_online_quick(engine_key: str, dispatcher,
                        deadline: Optional[float] = None,
                        cache_key: Optional[str] = None
                        ) -> Tuple[Optional[bool], bool, str]:
    """兜底探活：TTL 缓存 + 按通道匹配的硬超时，返回 (online, stale, note)。

    仅用于没有 ``bridge_online`` 的引擎替身/旧实现；真实 LiveEngine 走引擎状态，
    不会进入这里。心跳跑在守护线程里并 ``join(timeout)``，超时/预算耗尽时**沿用
    上次已知值**（无缓存才判离线）并置 ``stale=True``，绝不阻塞调用方。

    ``deadline`` 是本轮探活的时间预算（单调时钟时点）：剩余时间不足时按剩余
    时间截断；已耗尽则直接返回上次结果，不再发探针。

    **降级也写缓存**：超时/预算耗尽的结论以 ``(上次已知值, degraded=True, note)``
    落 30s 缓存。这样慢桥（掘金 /ping 3–5s）不会被每次刷新重复付满超时；缓存命中
    时继续返回原来的 note，所以界面始终显示「探活超时，沿用上次结果」，不会把
    沿用值冒充成实时结果。

    ``note`` ∈ ok / cache / timeout / timeout_no_baseline / budget /
    budget_no_baseline，供上层如实标注「探活超时，沿用上次结果」。
    """
    def _remember(online: Optional[bool], degraded: bool, note: str) -> None:
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_id] = {
                "ts": time.monotonic(),
                "online": online,
                "degraded": degraded,
                "note": note,
            }

    cache_id = cache_key or engine_key
    now = time.monotonic()
    with _PROBE_CACHE_LOCK:
        cached = _PROBE_CACHE.get(cache_id)
    if cached is not None:
        ttl = (_PROBE_DEGRADED_TTL_SECONDS if cached.get("degraded")
               else _PROBE_TTL_SECONDS)
        if now - cached["ts"] < ttl:
            note = cached.get("note") or "cache"
            return cached.get("online"), bool(cached.get("degraded")), note

    has_baseline = cached is not None
    baseline = cached.get("online") if has_baseline else None
    timeout = _probe_timeout_for(engine_key)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            note = "budget" if has_baseline else "budget_no_baseline"
            _remember(baseline if has_baseline else False, True, note)
            return (baseline if has_baseline else False), True, note
        timeout = min(timeout, remaining)

    box: List[bool] = []

    def _run() -> None:
        try:
            box.append(bool(dispatcher.heartbeat()))
        except Exception:  # noqa: BLE001 - 探活失败只影响在线展示
            box.append(False)

    t = threading.Thread(target=_run, name="channel-probe", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        note = "timeout" if has_baseline else "timeout_no_baseline"
        _remember(baseline if has_baseline else False, True, note)
        return (baseline if has_baseline else False), True, note
    online = box[0] if box else False
    _remember(online, False, "ok")
    return online, False, "ok"


def _tdx_account_detail(engine) -> str:
    """tdx 卡片次要信息：配置账号优先，否则如实描述客户端当前登录状态。

    TQ 下单用的是客户端**当前登录**的资金账号，``config.tq_trade.account`` 留空
    并不阻断下单（2026-11-19 实测：account 为空仍有 7 笔委托、3 笔成交）。
    因此空值只能表示「未显式指定账号」，不能写成「未配置」——后者会让用户
    误以为功能不可用。只有窗口都看不到时，才是「未检测到客户端登录账号」。
    """
    account = tq_trade_config()["account"]
    if account:
        return "TQ 资金账号 %s" % account
    dispatcher = getattr(engine, "dispatcher", None) if engine is not None else None
    try:
        connected = (dispatcher is not None
                     and bool(getattr(dispatcher, "_connected", False))
                     and int(getattr(dispatcher, "_account_id", -1) or -1) >= 0)
    except (TypeError, ValueError):
        connected = False
    if connected:
        return "客户端当前登录账号"
    try:
        present = _window_present("tdx")
    except Exception:  # noqa: BLE001 - 窗口探测失败只影响文案
        present = False
    return ("客户端当前登录账号（客户端已启动）" if present
            else "未检测到客户端登录账号")


def _ths_ocr_status(running: Optional[LiveEngine] = None) -> dict:
    """同花顺验证码 OCR 只读状态（供 /channel 与 channel-health 复用）。

    - 有运行中的引擎：读实例上的 ``ocr_status()``（含最近一次识别失败）；
    - 无引擎：只探测两个后端是否就绪，不构造 UI 客户端、不弹窗、不下单。
    """
    dispatcher = getattr(running, "dispatcher", None) if running is not None else None
    getter = getattr(dispatcher, "ocr_status", None)
    if callable(getter):
        try:
            status = getter()
            if isinstance(status, dict):
                return status
        except Exception:  # noqa: BLE001 - 状态探测失败不能拖垮通道健康接口
            logger.warning("ths ocr status probe failed", exc_info=True)
    try:
        from core.engine.ths_ui_dispatcher import ths_ocr_status
        return ths_ocr_status()
    except Exception:  # noqa: BLE001
        logger.warning("ths ocr backend probe failed", exc_info=True)
        return {"ready": False,
                "backends": {"ddddocr": False, "winrt": False},
                "last_error": None}


def channel_status(engine: Optional[LiveEngine] = None,
                   engine_key: Optional[str] = None,
                   engines: Optional[Dict[int, LiveEngine]] = None,
                   probe_deadline: Optional[float] = None,
                   mode: Optional[str] = None) -> dict:
    """当前生效的下单通道 + 在线状态（实盘页顶部通道条 / 状态总览通道卡）。

    在线语义（2026-11-04 修正，2026-11-05 探活脱钩）：
    - **有运行中的 LiveEngine**（``engine`` 直接传入，或按 ``engine_key`` 在当前
      注册表中找到同通道引擎）→ ``online`` 取引擎内存里**最近一次已知**的在线
      状态（``LiveEngine.bridge_online``，由主循环每 60s 心跳刷新），**不新发
      /ping**。掘金桥单次查询 4–40s（桥内全局锁串行），页面请求里现打心跳会把
      「状态总览」整页卡住十几到几十秒（实证 2026-11-05：channel?engine=goldminer
      耗时 7.7s，其余接口 2–86ms）。
    - 引擎没有已知状态（无 ``bridge_online`` 的替身/旧实现）才回退到探活：30s
      TTL 缓存 + 1s 硬超时，超时沿用上一次已知值并置 ``stale=True``。
    - **没有运行引擎**（``engine_key`` 显式传入）→ 仍按通道真实探测，状态词只有
      在线/离线：tdx/ths 看客户端窗口是否存在（不碰 TQ/UI，避免冻结客户端），
      goldminer 探 7801、iquant 探 8790 的 HTTP 桥 /ping；探不到判离线。
      显式 ``engine_key`` 为 None（旧调用）才保留 ``online=None``。
      ``engine_running`` 单独输出，供前端说明「会话未启动」——不参与在线判定。

    新增可选字段：``online_source``（engine/probe/none）、``checked_at``（引擎
    最近一次心跳时点，未知为 None）、``stale``（状态可能已过期）。

    ``engines`` 仅供测试注入注册表，缺省全局 ``ENGINES``。
    """
    data = engine_status(engine_key)
    registry = ENGINES if engines is None else engines
    running = engine if engine is not None else _running_engine_for(registry, engine_key)
    online = None
    source = "none"
    checked_at = None
    stale = False
    probe_note = ""
    if running is not None:
        known = _known_engine_online(running)
        if known is not None:
            online = known
            source = "engine"
            checked_at, stale = _engine_state_freshness(running)
        else:
            # 兜底探活（仅无引擎状态的替身/旧实现）：TTL 缓存 + 按通道匹配硬超时。
            online, stale, probe_note = _probe_online_quick(
                engine_key or "", running.dispatcher, probe_deadline)
            source = "probe"
    elif engine_key is not None:
        # 无运行引擎也必须真实探测——「在线/离线」不能靠会话是否启动推断，更不能
        # 默认亮绿。tdx/ths 看客户端窗口是否在，goldminer/iquant 探对应 HTTP 桥；
        # 探不到（依赖缺失/异常）一律判离线。复用 30s TTL + 按通道硬超时。
        # iquant 按会话 mode 选桥（live→8791 / 其余→8790），缓存键同步隔离。
        try:
            probe = _probe_dispatcher_for(engine_key, mode=mode)
        except Exception:  # noqa: BLE001 - 配置读取失败只影响在线展示
            probe = None
        if probe is not None:
            live_mode = (engine_key == "iquant"
                         and str(mode or "").strip().lower() == "live")
            online, stale, probe_note = _probe_online_quick(
                engine_key, probe, probe_deadline,
                cache_key=("%s:live" % engine_key) if live_mode else None)
        else:
            online, stale = False, False
        source = "probe"
    data["engine_running"] = running is not None
    data["online"] = online
    data["online_source"] = source
    data["checked_at"] = checked_at
    data["stale"] = stale
    # 探活预算/超时降级：如实标注「探活超时，沿用上次结果」，接口本身照常返回。
    data["probe_note"] = _PROBE_NOTE_TEXT.get(probe_note, "")
    data["probe_degraded"] = probe_note not in ("", "ok", "cache")

    # 四通道卡片统一口径：configured + 一行次要信息（端口/账号/窗口）
    key = engine_key or data.get("engine")
    meta = next(
        (it for it in data.get("engines", []) if it.get("key") == key), None)
    data["configured"] = bool(meta.get("configured")) if meta else False
    detail = ""
    if key == "tdx":
        detail = _tdx_account_detail(running)
    elif key == "ths":
        detail = ths_ui_config()["window_title"] or "同花顺下单窗口"
    elif key == "goldminer":
        detail = goldminer_config()["base_url"]
        if running is None and online:
            # 桥能看到就说明通道可用；没有引擎只是「会话没启动」，不是通道故障。
            detail += "（桥在线，无运行引擎）"
    elif key == "iquant":
        # 默认只报生产 8790 仿真桥；显式 live 模式会话才报 8791 实盘桥
        if str(mode or "").strip().lower() == "live":
            detail = "HTTP 桥 %s（实盘模式）" % iquant_config()["live"]
        else:
            detail = "HTTP 桥 %s" % iquant_config()["simulation"]
        if running is None and online:
            detail += "（桥在线，无运行引擎）"
    data["detail"] = detail
    # P1：同花顺验证码 OCR 真实可用性（只读；字段缺省=非该通道，不伪造 False）
    if key == "ths":
        ocr = _ths_ocr_status(running)
        data["ocr_ready"] = ocr.get("ready")
        data["ocr_backends"] = ocr.get("backends")
        data["ocr_last_error"] = ocr.get("last_error")
    return data


#: 引擎键 → dispatcher.channel（用于在注册表中找同通道的运行中引擎）
_ENGINE_CHANNEL = {
    "goldminer": "goldminer_bridge",
    "tdx": "tdx_tq",
    "ths": "ths_ui",
    "iquant": "iquant_bridge",
}


def _running_engine_for(engines: Dict[int, LiveEngine],
                        engine_key: Optional[str]) -> Optional[LiveEngine]:
    """引擎注册表中该通道的运行中实例（无则 None，多个时取第一个）。"""
    target = _ENGINE_CHANNEL.get(engine_key or "")
    if not target:
        return None
    for eng in list(engines.values()):
        if getattr(getattr(eng, "dispatcher", None), "channel", None) == target:
            return eng
    return None


def real_position_count(rows: list) -> int:
    """真实持仓条数：按「持仓数量」判定，0 股残行不计。

    通达信/同花顺卖出后持仓表仍保留该行（代码+名称），只是数量归零；按
    行数计数会把残行算成持仓。字段取 ``volume``（持仓数量/股票余额），
    **不取** ``available``（可卖数量）：当日买入 T+1 锁仓 ``available=0`` 但
    ``volume>0``，属真实持仓，不能用可卖数剔除。
    """
    count = 0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            volume = int(r.get("volume") or 0)
        except (TypeError, ValueError):
            continue
        if volume > 0:
            count += 1
    return count


def test_channel(channel: str = "ths_ui", mode: str = "simulation") -> dict:
    """只读连通性探测（实盘页/系统配置页「测试连接」按钮）。

    ths_ui：连接 xiadan.exe 窗口并读一次持仓（只读，不下单）；
    iquant_bridge：请求对应模式桥的 /ping；
    tdx_tq：连通达信 TQ 交易账户并读一次持仓（只读）。
    """
    if channel == "tdx_tq":
        if TdxTqDispatcher is None:
            return {"ok": False, "channel": "tdx_tq", "error": "通达信 TQ 交易通道不可用"}
        cfg = tq_trade_config()
        dispatcher = TdxTqDispatcher(
            account=cfg["account"], account_type=cfg["account_type"],
            price_mode=cfg["price_mode"], client_path=cfg["client_path"],
            auto_confirm_dialog=cfg["auto_confirm_dialog"],
            confirm_timeout=cfg["confirm_timeout"],
            push_mode=cfg.get("tdx_push_mode", "batch_auto"),
        )
        try:
            if not dispatcher.heartbeat():
                return {"ok": False, "channel": "tdx_tq",
                        "error": dispatcher.last_error or "通达信交易未就绪"}
            try:
                rows = dispatcher.query_positions()
            except Exception as e:
                # 持仓查询失败会抛 BridgeUnavailableError（读失败≠零持仓）；
                # 探测接口必须转成 ok=False，不能漏成 500。
                return {"ok": False, "channel": "tdx_tq",
                        "error": str(e) or "通达信持仓读取失败"}
            if dispatcher.last_error:
                return {"ok": False, "channel": "tdx_tq", "error": dispatcher.last_error}
            return {"ok": True, "channel": "tdx_tq",
                    "positions": real_position_count(rows)}
        finally:
            dispatcher.close()
    if channel == "ths_ui":
        if ThsUiDispatcher is None:
            return {"ok": False, "channel": "ths_ui", "error": "未安装 UI 自动化依赖（pywinauto/pyperclip）"}
        cfg = ths_ui_config()
        dispatcher = ThsUiDispatcher(
            window_title=cfg["window_title"], client_exe_path=cfg["client_exe_path"],
            captcha_ocr=cfg["captcha_ocr"],
            # 只读探测：direct 模式不启文件交接执行器线程（否则每次「测试连接」
            # 都会在 data/ths/0 挂一个消费 orders 的后台线程）。
            execute_mode="direct",
        )
        try:
            if not dispatcher.connect():
                return {"ok": False, "channel": "ths_ui",
                        "error": dispatcher.last_error or "未找到同花顺交易客户端窗口"}
            if not cfg["captcha_ocr"]:
                return {"ok": False, "channel": "ths_ui",
                        "error": "同花顺复制表格会触发验证码，请先在系统配置启用验证码 OCR"}
            rows = dispatcher.query_positions()
            if rows is None or dispatcher.last_error:
                return {"ok": False, "channel": "ths_ui",
                        "error": dispatcher.last_error or "同花顺持仓读取失败（未登录/验证码/切页异常）"}
            return {"ok": True, "channel": "ths_ui", "window_title": cfg["window_title"],
                    "positions": real_position_count(rows)}
        finally:
            dispatcher.close()
    if channel == "goldminer_bridge":
        g = goldminer_config()
        base_url = g["base_url"]
        try:
            dispatcher = HttpBridgeDispatcher(base_url=base_url)
            online = dispatcher.heartbeat()
            if not online:
                return {"ok": False, "channel": "goldminer_bridge", "base_url": base_url,
                        "error": "掘金桥未响应（终端内桥策略未运行，日志应显示 [GM-BRIDGE] listening）"}
            return {"ok": True, "channel": "goldminer_bridge", "base_url": base_url, "error": None}
        except Exception as e:
            return {"ok": False, "channel": "goldminer_bridge", "base_url": base_url, "error": str(e)}
    q = iquant_config()
    # 与 make_dispatcher 同一 mode 语义：仅 live 走真实资金桥，其余兜底仿真桥
    base_url = q["live"] if mode == "live" else q["simulation"]
    try:
        dispatcher = HttpBridgeDispatcher(base_url=base_url)
        online = dispatcher.heartbeat()
        return {"ok": bool(online), "channel": "iquant_bridge", "base_url": base_url,
                "error": None if online else "QMT 桥未响应（客户端未启动或桥策略未加载）"}
    except Exception as e:
        return {"ok": False, "channel": "iquant_bridge", "base_url": base_url, "error": str(e)}


def resolve_stock_codes(db: Session, portfolio_strategy_id: int) -> list:
    """取某组合股票池的成分股代码列表（BarPoller 行情订阅范围）。"""
    ps = db.query(PortfolioStrategy).filter_by(id=portfolio_strategy_id).first()
    if ps is None:
        return []
    stocks = (
        db.query(StockPoolStock)
        .filter(StockPoolStock.pool_id.in_(portfolio_pool_ids(db, ps)))
        .all()
    )
    return sorted({s.stock_code for s in stocks if s.stock_code})


def _session_strategies(db: Session, session_id: int):
    """session 下全部 (组合 id, 子策略) 行。"""
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    rows = []
    for link in links:
        strategies = (
            db.query(Strategy)
            .filter(Strategy.portfolio_id == link.portfolio_strategy_id)
            .order_by(Strategy.id)
            .all()
        )
        rows.extend((link.portfolio_strategy_id, st) for st in strategies)
    return rows


MINUTE_STRATEGY_PERIODS = ("1m", "5m", "15m", "30m", "1h")


def _minute_strategy_periods(db: Session, session_id: int) -> List[str]:
    """会话内实际用到的分钟级子策略周期（去重排序；仅用于界面建议，不参与生效值）。"""
    return sorted({
        str(st.period) for _, st in _session_strategies(db, session_id)
        if str(st.period) in MINUTE_STRATEGY_PERIODS
    })


def resolve_mismatched_risk(session) -> tuple:
    """错周期逐 1m 风控的生效值与来源（会话三态，纯用户控制）。

    显式 true/false 直接生效；NULL（未显式设置）**一律视为关闭**——不因会话内
    存在分钟策略自动开启，与接入该开关前的实际行为一致。会话内是否存在分钟策略
    只用于界面建议提示（``minute_strategy_periods``），不参与本函数判定。

    返回 ``(effective, source)``；source ∈ {"explicit", "unset"}，供界面一眼区分
    「用户显式设置」与「未设置（默认关闭）」。
    """
    explicit = getattr(session, "intraday_mismatched_risk_enabled", None)
    if explicit is not None:
        return bool(explicit), "explicit"
    return False, "unset"


def _preflight_tq_alert():
    msg = TQAlert().preflight()
    return (503, msg) if msg else None


def _smoke_formula_outputs(db: Session, session_id: int):
    """alert 启动前用 1 只股票试算公式，确认输出线覆盖 FormulaSignal。"""
    formula = TQFormula()
    seen = set()
    for pid, st in _session_strategies(db, session_id):
        smoke_key = (st.formula_id, st.period)
        if st.formula_id is None or smoke_key in seen:
            continue
        seen.add(smoke_key)
        f = db.query(Formula).filter_by(id=st.formula_id).first()
        if f is None:
            return (503, "策略 %s 引用的公式不存在" % st.name)
        # 来源=外部文件的公式不参与 TQ 计算（信号由预警文件注入），跳过输出线试算：
        # 否则 alert 启动会按名 compute 一个通达信里不存在的公式而 503。
        if is_external_formula(f):
            continue
        signals = db.query(FormulaSignal).filter_by(formula_id=f.id).all()
        if not signals:
            return (503, "公式 %s 未配置信号输出线" % f.name)
        codes = resolve_stock_codes(db, pid)
        if not codes:
            continue
        code = sorted(codes)[0]
        # 至少拉 200 根，避免周线 MACD 等长周期输出线因历史不足变 NaN
        count = max(f.formula_count or 200, 200)
        try:
            # 会话启动预检属主链：14:55–15:10 保护窗内启动会话也必须能取通道，
            # 否则会被 P1 规则拒绝并让启动返回 503。
            with tdx_priority(P0):
                raw = formula.compute(
                    f.name, "", [code], period=st.period,
                    count=count, end_time=now_shanghai().strftime("%Y%m%d"),
                )
            if (not isinstance(raw, dict)
                    or str(raw.get("ErrorId", "0")) not in ("0", "19")):
                detail = raw.get("Error") if isinstance(raw, dict) else "无返回"
                return (503, "公式 %s 试算失败：%s" % (
                    f.name, detail or "无返回"))
            produced = MarketDataService._extract_latest_signal(raw, code)
            names = {o["name"] for o in produced}
        except Exception as exc:
            return (503, "公式 %s 试算失败：%s" % (f.name, exc))
        missing = [s.signal_name for s in signals if s.signal_name not in names]
        if missing:
            return (503, "公式 %s 输出缺少信号线：%s" % (
                f.name, "、".join(missing)))
    return None


def preflight_signal_config(db: Session, session_id: int, execution_mode: str):
    """启动前检查；返回 None 或 (http_status, message)。

    alert: TQ-only + 频率规则 + send_warn 可用 + 公式试算输出线。
    auto（P0 兼容）: 只查 TQ engine + 频率规则，不做 TQ 试算/告警探测，
    避免历史自动会话因客户端未就绪而无法启动。
    """
    if execution_mode not in ("alert", "auto", "manual", "shadow"):
        return (400, "execution_mode 必须为 alert/auto/manual/shadow")
    for pid, st in _session_strategies(db, session_id):
        if st.formula_id is None:
            if execution_mode == "alert":
                return (503, "策略 %s 未绑定公式" % st.name)
            continue
        f = db.query(Formula).filter_by(id=st.formula_id).first()
        if f is None:
            return (503, "策略 %s 引用的公式不存在" % st.name)
        # 实盘公式来源白名单：tq=通达信导入公式（按名计算）；external=来源=外部文件
        # （不参与 TQ 计算，只作外部信号绑定载体，信号由预警文件注入）。其余
        # engine（如 builtin=内置解释器，仅回测）仍拒绝，避免实盘跑到不存在的计算链。
        if f.engine not in ("tq", EXTERNAL_FORMULA_ENGINE):
            return (503, "实盘只支持通达信导入公式或外部文件公式（%s.engine=%s）" % (
                f.name, f.engine))
        msg = validate_signal_config(
            st.period, st.signal_frequency, st.signal_at,
            st.signal_weekday, st.signal_data_end,
        )
        if msg:
            return (503, msg)
        freq = effective_signal_frequency(st.period, st.signal_frequency)
        if execution_mode in ("auto", "shadow") and freq != st.period:
            return (503, "全自动 P0 仅支持 signal_frequency == period；"
                         "请改用 alert 或等待 P2（策略 %s）" % st.name)
    if execution_mode == "alert":
        err = _preflight_tq_alert()
        if err:
            return err
        err = _smoke_formula_outputs(db, session_id)
        if err:
            return err
    return None


def split_channel_warnings(
    db: Session, session_id: int, execution_mode: str, channel: str,
) -> List[str]:
    """H1：启用拆单但通道不支持时的启动软提示（不阻断）。

    拆单在 ``LiveEngine._maybe_split_order`` 里只对 ``tdx_tq`` 生效；alert 模式
    本身不下单，无需提示。返回空列表 = 无需提示。
    """
    if execution_mode == "alert" or channel == "tdx_tq":
        return []
    names = [
        st.name for _, st in _session_strategies(db, session_id)
        if getattr(st, "split_order_enabled", False)
    ]
    if not names:
        return []
    return [
        "通道 %s 不支持拆单：策略 %s 已启用大额拆单，启动后不会拆单"
        "（拆单仅通达信 TQ 支持）" % (channel or "-", "、".join(names))
    ]


def build_live_gate_tracker(spec, start, end):
    """实盘市场门控 tracker 构建（**显式 P0**）。

    实盘自己的门控刷新属主链：14:55–15:10 收盘保护窗内也必须能取到通道，
    否则会被自家 P1 时段规则拒绝（2026-11-23 15:05 日线轮次/门控静默失败）。
    ``raise_gate_errors=True`` 让闸拒绝/超时原样上抛，由引擎落 risk 事件区分原因；
    失败仍是 fail-open（沿用旧门控状态，不拦开仓）。
    """
    from types import SimpleNamespace
    from core.services.backtest_service import build_gate_tracker

    with tdx_priority(P0):
        return build_gate_tracker(
            SimpleNamespace(**spec), start, end, raise_gate_errors=True)


def build_engine(
    session_id: int,
    db: Session,
    mode: str = "simulation",
    db_session_factory=SessionLocal,
    dispatcher_cls=None,
    engine: Optional[str] = None,
    execution_mode: str = "auto",
    signal_file_path: Optional[str] = None,
    advance_close_enabled: Optional[bool] = None,
    advance_close_time: Optional[str] = None,
    session_mismatch_risk: Optional[bool] = None,
) -> LiveEngine:
    """组装一个 session 的 LiveEngine：各组合 Portfolio + dispatcher + BarPoller。

    公式注入（0010）：遍历各组合策略，按 Strategy.formula_id → Formula.name 预加载
    {strategy_id: formula_name}，连同 TQFormula 实例传入 LiveEngine，供 _fill_signal_cache
    逐 bar 内存注入算公式信号。无公式的策略不入映射（_fill_signal_cache 跳过）。

    dispatcher_cls：注入 dispatcher 类（测试 monkeypatch 用）；None 时按 engine 选：
    engine=None → 沿用旧行为（ths_ui.enabled → 同花顺，否则 QMT 桥）；
    engine=tdx → 通达信 TQ。

    execution_mode=alert 时固定使用 AlertDataDispatcher（TQ 行情、禁止下单），
    优先于 dispatcher_cls/engine 选择；auto 保持既有下单通道行为。

    外部信号注入（0011）：signal_file_path 参数非空 → LiveEngine 建
    ExternalSignalFileSource（通达信条件预警文件时间窗口增量读取）；None 时回退读
    session.signal_file_path（会话级配置，start_session/api 组装路径无需显式传），
    两者皆空 → 不启用，行为不变。
    """
    if execution_mode == "alert":
        dispatcher = AlertDataDispatcher()
    elif execution_mode == "shadow":
        # B5 影子模式：包裹真实通道取行情/心跳，委托本地模拟成交（不触真实柜台）
        dispatcher = ShadowDispatcher(
            make_dispatcher(engine or default_engine(), mode, session_id))
    elif dispatcher_cls is None:
        dispatcher = make_dispatcher(engine or default_engine(), mode, session_id)
    elif dispatcher_cls is ThsUiDispatcher:
        ths_cfg = load_config().get("ths_ui", {})
        ths_cfg = ths_cfg if isinstance(ths_cfg, dict) else {}
        dispatcher = dispatcher_cls(
            window_title=ths_cfg.get("window_title") or "网上股票交易系统5.0",
            client_exe_path=ths_cfg.get("client_exe_path"),
            captcha_ocr=bool(ths_cfg.get("captcha_ocr")),
            execute_mode=ths_cfg.get("execute_mode") or "file_builtin",
            execute_interval_seconds=int(ths_cfg.get("execute_interval_seconds") or 5),
            work_dir=ths_cfg.get("work_dir") or "data/ths",
            session_id=session_id,
            price_mode=ths_cfg.get("price_mode") or "approval",
        )
    elif dispatcher_cls is TdxTqDispatcher and TdxTqDispatcher is not None:
        cfg = tq_trade_config()
        dispatcher = dispatcher_cls(
            account=cfg["account"], account_type=cfg["account_type"],
            price_mode=cfg["price_mode"], client_path=cfg["client_path"],
            auto_confirm_dialog=cfg["auto_confirm_dialog"],
            push_mode=cfg.get("tdx_push_mode", "batch_auto"),
        )
    else:
        br = bridge_config()
        dispatcher = dispatcher_cls(base_url=br.get(mode, br["simulation"]))
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    # 会话级「资金基准（元）」：2026-11-16 起 = 真实账户总资产口径，只缩不放。
    # 起账时按各组合 initial_capital 占比切分给各组合（独占模型下只缩到
    # 「会话内多组合」；单组合=整额）。取不到填写值时沿用各组合 initial_capital。
    session_row = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    live_capital = getattr(session_row, "live_capital", None)
    baseline_effective = resolve_effective_baseline(db, session_row, session_id)
    # 外部信号注入（0011）：参数优先；未传回退 session.signal_file_path（会话级配置）
    if signal_file_path is None and session_row is not None:
        signal_file_path = getattr(session_row, "signal_file_path", None)
    # 14:50 提前收盘价（仅 1d）：参数优先；未传回退会话级配置（默认关/14:51）
    if advance_close_enabled is None and session_row is not None:
        advance_close_enabled = bool(getattr(session_row, "advance_close_enabled", False))
    if advance_close_time is None and session_row is not None:
        advance_close_time = getattr(session_row, "advance_close_time", None)
    portfolios = []
    stock_codes: set = set()
    # XB-3：本会话全部策略（含组合归属无关），用于算「只被外部文件驱动策略使用」
    # 的周期集合（实盘只为持仓个股取数）。
    all_strategies: List = []
    # B5 市场状态闸：组合 → 基准指数代码（供 LiveEngine 逐日算 regime）
    benchmark_codes: Dict[int, str] = {}
    # 市场多空门控（2026-11-18）：组合 → **标量配置**（不持有 ORM 实例，避免
    # build_engine 之后 commit/expire 触发 DetachedInstanceError）。
    # 只收集启用了门控的组合；未启用的组合不进 provider，零额外 TQ 取数。
    gate_specs: Dict[int, dict] = {}
    # 行业层决策（2026-11-22）：组合 → 开关字典。只收集启用了行业门控的组合；
    # 全部关闭时 provider=None、不取数，行为与接线前逐位一致。
    industry_specs: Dict[int, dict] = {}
    # 公司行为（2026-11-18，J1/J2）：组合 → 标量配置；事件内容由 provider 现读
    # 手工事件表（同一张 corporate_actions，与回测同口径）。默认空 = 未启用。
    ca_specs: Dict[int, dict] = {}
    formula_ids: set = set()
    strategy_formula: Dict[int, int] = {}  # strategy_id -> formula_id
    # 预热/分发按 (code, period) 取该股票该周期所有公式的 formula_count 最大值（跨组合跨策略）。
    # 无公式兜底 DEFAULT_COUNT(200)。预热只拉实际有策略的 (code,period)，按需不浪费。
    # 在此同一循环累加（已查 ps/strategies/股票池，不二次遍历）。
    DEFAULT_COUNT = 200
    code_period_count: Dict[tuple, int] = {}
    # 注：formula_map 在循环后批量查，此处先记 strategy_id -> period，待 formula_map 就绪再算 max。
    # 简化：先记 (code, period) -> [formula_id...]，formula_map 就绪后取 max(formula_count)。
    code_period_formula_ids: Dict[tuple, set] = {}
    pool_codes_by_portfolio: Dict[int, set] = {}
    # 卖出范围口径：会话级 live_sessions.sell_scope 优先（NULL/非法回退全局），
    # 运行中由引擎每轮 tick 重读并同步到各 Portfolio（无需重启会话）。
    sell_scope = resolve_session_sell_scope(session_row)
    # 快照陈旧价闸（2026-12-25）：阈值/开关读 ``live.risk_stale_price.*``
    # （enabled 默认 true、max_age_seconds 默认 120）。缺失/非法一律回落
    # Portfolio 类默认值——本闸只跳过"已被证明陈旧"的价，配置异常不改既有口径。
    _stale_price_cfg = ((load_config() or {}).get("live") or {}).get(
        "risk_stale_price") or {}
    # (port, 尽分权重=该组合 initial_capital)：会话基准按此占比切分
    baseline_weights: list = []
    for link in links:
        ps = db.query(PortfolioStrategy).filter_by(id=link.portfolio_strategy_id).first()
        if ps is None:
            continue
        strategies = db.query(Strategy).filter_by(portfolio_id=ps.id).order_by(Strategy.id).all()
        all_strategies.extend(strategies)
        port = assemble_portfolio(
            ps, strategies, db,
            sell_scope=sell_scope,
        )
        # 会话级退出模式（2026-12-22）：与回测 run 级注入共用同一套
        # StrategyRiskManager 开关与 Portfolio 时间止损分支，引擎本体零改动。
        # NULL/非法 → live（存量会话逐字不变）；运行中改动已在 start 前由
        # apply_pending_changes 写回会话列，不会半路改变持仓持有天数口径。
        _exit_mode, _exit_bars, _exit_source = apply_session_exit_mode(
            port, session_row)
        logger.info(
            "会话 %s 组合 %s 退出模式=%s time_stop_bars=%s source=%s",
            session_id, ps.id, _exit_mode, _exit_bars, _exit_source)
        # 单票集中度上限 / 现金留存下限（2026-11-16 接线，**仅实盘**）：
        # 两列在 portfolio_strategies 上，NULL 或 0 视为不设限（与接线前逐字一致）。
        # 回测侧口径冻结——assemble_portfolio 不读这两列，回测调用点也不注入，
        # 因此历史回测结果不会随填写值漂移。实际约束在
        # LiveEngine._allocate_batch_buys → _apply_allocation_caps 内执行。
        port.max_single_position_pct = _pct_or_none(
            getattr(ps, "max_single_position_pct", None))
        port.min_cash_reserve_pct = _pct_or_none(
            getattr(ps, "min_cash_reserve_pct", None))
        # 上限处理模式（组合 JSON 侧配置）：会话启动时一次性读入内存，
        # 改完需重启会话才生效（与 sell_scope 即时切换不同）。实盘只按 cap
        # 封顶（distribute 出金仅回测模拟，实盘不自动出金）。
        port.equity_cap_mode = portfolio_settings.get_equity_cap_mode(ps.id)
        # 行业层组合开关：会话启动时一次性读入内存；全关时零开销、行为不变。
        _industry_settings = portfolio_settings.get_industry_settings(ps.id)
        port.configure_industry(_industry_settings)
        # 快照陈旧价闸：数据源可证陈旧（平价且量不前进超阈值）时跳该票风控判定
        # 且不刷峰值；默认开 + 120s，无标记（回测/原生 bar）时零开销。
        port.configure_stale_price_guard(_stale_price_cfg)
        if portfolio_settings.industry_data_needed(_industry_settings):
            industry_specs[ps.id] = _industry_settings
        try:
            weight = float(ps.initial_capital or 0)
        except (TypeError, ValueError):
            weight = 0.0
        logger.info(
            "组合 %s 起账权重 %s（会话资金基准 %s，按占比切分）",
            ps.id, weight, baseline_effective,
        )
        portfolios.append(port)
        baseline_weights.append((port, weight))
        benchmark_codes[ps.id] = getattr(ps, "benchmark_index", None) or DEFAULT_BENCHMARK_CODE
        if gate_enabled_for(ps, strategies):
            gate_specs[ps.id] = {
                "portfolio_id": ps.id,
                "market_gate_enabled": True,
                "benchmark_index": (getattr(ps, "benchmark_index", None)
                                    or DEFAULT_BENCHMARK_CODE),
                "market_gate_engine": getattr(ps, "market_gate_engine", None) or "python",
                "market_gate_formula_name": getattr(ps, "market_gate_formula_name", None),
                # E3 多指数投票 / 强度分档 / 空头减仓（默认值=旧语义）
                "market_gate_indices": getattr(ps, "market_gate_indices", None),
                "market_gate_vote_mode": (
                    getattr(ps, "market_gate_vote_mode", None) or "any"),
                "market_gate_strength_threshold": int(
                    getattr(ps, "market_gate_strength_threshold", 0) or 0),
                "market_gate_bear_reduce_ratio": getattr(
                    ps, "market_gate_bear_reduce_ratio", 0),
            }
        # 公司行为（2026-11-18，J1/J2）：只收集启用组合的标量配置（不持有 ORM）。
        if getattr(ps, "corporate_actions_enabled", False):
            ca_specs[ps.id] = {
                "portfolio_id": ps.id,
                "dividend_reinvest_enabled": bool(
                    getattr(ps, "dividend_reinvest_enabled", False)),
                "suspension_dispose_days": int(
                    getattr(ps, "suspension_dispose_days", 0) or 0),
                "delist_force_close_enabled": bool(
                    getattr(ps, "delist_force_close_enabled", False)),
            }
        # 时点股票池（J7，默认关）：注入时间线与「历史成分并集」——
        # 当日不在池的票不开仓/加仓，但已持仓的卖出/风控不受影响；行情轮询
        # 也必须覆盖历史成分，否则日后重新入池时没有可用的价格序列。
        _pit_enabled = bool(getattr(ps, "pool_pit_enabled", False))
        if _pit_enabled:
            try:
                from core.services.backtest_service import build_pool_timeline
                _pit_timeline = build_pool_timeline(db, ps)
                if len(_pit_timeline):
                    port.pool_timeline = _pit_timeline
                    port.pool_pit_enabled = True
            except Exception:  # noqa: BLE001 — 取数失败只告警，不影响启动
                logger.exception("组合 %s 时点股票池加载失败，按当前池运行", ps.id)
        pool_codes = resolve_stock_codes(db, ps.id)
        if _pit_enabled:
            pool_codes = sorted(set(pool_codes) | set(
                row[0] for row in db.query(StockPoolMembership.stock_code)
                .filter(StockPoolMembership.pool_id.in_(
                    portfolio_pool_ids(db, ps)))
                .distinct().all()))
        stock_codes.update(pool_codes)
        pool_codes_by_portfolio[ps.id] = set(pool_codes)
        for strat in strategies:
            if strat.formula_id is not None:
                formula_ids.add(strat.formula_id)
                strategy_formula[strat.id] = strat.formula_id
            # 累加 (code, period) -> formula_id（跨组合跨策略，同 key 收集所有公式）
            for code in pool_codes:
                code_period_formula_ids.setdefault((code, strat.period), set()).add(strat.formula_id)

    # 资金基准切分（2026-11-16）：会话基准 = 各组合起账资金之和，按各自
    # initial_capital 占比分配（最大余数法落到分，最后一组承接余数）。
    # 只改内存起账，不回写 portfolio_strategies.initial_capital（那是策略配置/
    # 回测口径；实盘基准是会话级覆盖）。取不到基准时保持旧行为。
    if baseline_effective is not None and baseline_weights:
        base_dec = Decimal(str(baseline_effective)).quantize(Decimal("0.01"))
        amounts = split_baseline_amount(
            base_dec, [w for _, w in baseline_weights])
        for (port, _weight), amt in zip(baseline_weights, amounts):
            port.account.initial_capital = amt
            port.account.cash = amt
        logger.info(
            "资金基准切分：会话 #%s 基准 %s → 各组起账 %s",
            session_id, base_dec,
            [str(p.account.initial_capital) for p, _ in baseline_weights],
        )

    # 资金基准来源快照（2026-12-01）：交给引擎，供「未设置基准 → 每日一条
    # capital_baseline/fallback 事件」使用；回落不再是只写日志的静默行为。
    _capital_baseline_cfg = {
        "source": (
            CAPITAL_BASELINE_SOURCE_FILLED if baseline_effective is not None
            else CAPITAL_BASELINE_SOURCE_FALLBACK),
        "fallback": baseline_effective is None,
        "filled_value": session_baseline_value(session_row),
        "effective_value": baseline_effective,
        "effective_total": (
            float(sum((p.account.initial_capital
                       for p, _ in baseline_weights), Decimal("0")))
            if baseline_weights else None),
    }

    # 批量查 Formula，建 {strategy_id: formula_name} + {formula_name: formula_count}
    # formula_count（Q4 决策4）为公式级注入根数：实盘注入 count 来自该字段，非全局 200。
    formula_by_strategy: Dict[int, str] = {}
    formula_count_by_name: Dict[str, int] = {}
    # formula_id -> formula_count（供 code_period_count 取 max）
    formula_count_by_id: Dict[int, int] = {}
    formula_map: Dict[int, Formula] = {}
    if formula_ids:
        formula_map = {
            f.id: f
            for f in db.query(Formula).filter(Formula.id.in_(formula_ids)).all()
        }
        for sid, fid in strategy_formula.items():
            f = formula_map.get(fid)
            if f:
                formula_by_strategy[sid] = f.name
                if f.formula_count:
                    formula_count_by_name[f.name] = f.formula_count
                    formula_count_by_id[fid] = f.formula_count

    for port in portfolios:
        for ctx in port.strategies:
            ctx.formula_name = formula_by_strategy.get(ctx.strategy_id, "")
            ctx.formula_id = strategy_formula.get(ctx.strategy_id)
            # XB-2：来源=外部文件的公式在引擎侧打标（绑定识别）；未标记的公式
            # 保持 internal_formula，外部信号匹配行为与改动前逐字一致。
            _f = formula_map.get(ctx.formula_id) if ctx.formula_id else None
            ctx.signal_source = signal_source_of(_f) if _f is not None else (
                "internal_formula")

    # XB-3（2026-12-25）：「只被外部文件驱动策略使用」的周期不参与全池预热/取数。
    # 这类周期在回测零信号（回测周期已在 backtest_service._strategy_periods 排除），
    # 实盘只为持仓个股取数（风控止损；外部信号下单用文件价合成 bar，不依赖行情）。
    external_only_periods = _external_only_periods(all_strategies, formula_map)
    if external_only_periods:
        for _key in [k for k in code_period_formula_ids
                     if k[1] in external_only_periods]:
            code_period_formula_ids.pop(_key, None)
        logger.info(
            "会话 %s 外部文件驱动独占周期 %s：引擎只对持仓个股取数",
            session_id, sorted(external_only_periods))

    # (code, period) -> 该股票该周期所有公式的 formula_count 最大值（跨组合跨策略）。
    # formula_id 为 None 的策略（无公式）兜底 DEFAULT_COUNT。预热/分发按此拉，按需不浪费。
    for (code, period), fids in code_period_formula_ids.items():
        counts = [formula_count_by_id.get(fid, DEFAULT_COUNT) for fid in fids if fid is not None]
        # 无任何带公式的策略 → 兜底；有则取 max
        code_period_count[(code, period)] = max(counts) if counts else DEFAULT_COUNT

    def _regime_provider(code: str, end_date):
        """B5：拉基准收盘历史（end_date 前 ~620 天 ~ end_date），供因果 regime 跟踪。
        局部 import 避免 live_service ↔ backtest_service 模块级耦合；仅在有策略
        开启 regime_filter_enabled 时被 LiveEngine 调用（默认完全不触发）。"""
        from core.services.backtest_service import build_index_close_series
        return build_index_close_series(
            [code], end_date - timedelta(days=620), end_date,
        ).get(code, {})

    def _gate_provider(portfolio_id: int, end_date):
        """市场多空门控：按组合标量配置现算 tracker（每组合每交易日一次）。

        只捕获标量字典（不持有 ORM 实例）——build_engine 之后的 commit/expire
        不会让闭包失效。返回 None 表示该组合未启用门控（引擎据此不注入）。
        取数失败抛 MarketGateUnavailableError，由 LiveEngine._maybe_update_gate
        捕获并保留旧状态（fail-open，不做「全禁开仓」）。
        """
        spec = gate_specs.get(portfolio_id)
        if not spec:
            return None
        # build_gate_tracker 内部再前推 GATE_WARMUP_DAYS(500) 自然日，
        # 这里传 end_date-365 天 → 实际回看约 865 天（≈600 根日线），MA288 余量充足。
        return build_live_gate_tracker(
            spec, end_date - timedelta(days=365), end_date)

    def _industry_gate_provider(portfolio_id: int, end_date):
        """行业层决策数据：按需构建/命中进程内缓存（每组合每交易日一次）。

        取数窗口 = end_date 前 500 自然日（覆盖 300 交易日预热）；构建失败或
        行业不足 300 根由 industry_data 内部返回 error tracker，决策层 fail-open。
        """
        if portfolio_id not in industry_specs:
            return None
        from core.services.industry_data import (
            INDUSTRY_LIVE_SPAN_DAYS, build_industry_tracker,
        )
        return build_industry_tracker(
            end_date - timedelta(days=INDUSTRY_LIVE_SPAN_DAYS), end_date)

    def _corporate_timeline_provider(portfolio_id: int):
        """公司行为（J1/J2）：现读手工事件表返回时间线（每组合每日一次）。

        每次调用自带会话（引擎在 worker 线程里调用，不能复用请求级 Session）；
        读失败抛异常 → ``_maybe_apply_corporate_actions`` 捕获后跳过本轮，
        不影响交易主链路。
        """
        from core.services.backtest_service import build_corporate_timeline
        session = SessionLocal()
        try:
            return build_corporate_timeline(session)
        finally:
            session.close()

    # 股票池为空时给一个占位，避免空列表；首期实盘一般有成分股
    poll_codes = sorted(stock_codes) or ["000001.SZ"]
    # 盘中 1m 数据源（快照合成）：TQ 通道盘中分钟 K 线只到上一交易日
    # （实测 + 手册 refresh_kline 限制），快照通道实时——tdx/ths/alert 的
    # poller 改读快照合成 bar（deals 节拍 5s 采样，_tick_deals 驱动）；
    # iquant 桥行情自带实时 bar，保持 K 线轮询。合成器构建失败回退 K 线
    # 轮询（盘中 1m 退化，行为同旧版）。
    snapshot_synth = None
    poller = None
    # 保护窗分钟合成兜底守卫（P3 只读、窄触发、独立限频）；构建失败为 None，
    # 行为退回今天的「保护窗内快照取数被闸拒绝」。
    _snapshot_fallback = None
    # 原生分钟数据源健康态（开关 live.native_minute.enabled；None=未启用/构建失败
    # → 沿用快照合成）。引擎创建后挂 on_transition，回落/恢复写 risk 事件留痕。
    _native_minute_health = None
    # 盘中分钟取数链（自有库 → 快照 → 通达信本地）：引擎创建后挂
    # on_source_fallback，层级降级/恢复写 risk 事件留痕。
    _minute_chain = None
    # 下载池标的提供者：仅给优先读层做覆盖缺口观测（不在池内的票走 inner/快照）。
    # 下载器在 start_session 才建，这里按 session_id 延迟查注册表。
    def _minute_pool_codes_provider():
        service = MINUTE_DOWNLOADERS.get(session_id)
        if service is None:
            return None
        return getattr(service, "pool_codes", None)
    try:
        from core.tq.data import TQData
        from core.engine.live.snapshot_bars import (
            SnapshotBarSynthesizer, SnapshotQuoteDispatcher,
        )
        from core.engine.ths_ui_dispatcher import ThsUiDispatcher as _ThsDisp
        from core.engine.tdx_tq_dispatcher import TdxTqDispatcher as _TdxDisp
        _tq_quote_types = tuple(
            d for d in (_TdxDisp, _ThsDisp, AlertDataDispatcher)
            if d is not None
        )
        _live_cfg = load_config().get("live") or {}
        _md_cfg = (_live_cfg.get("minute_download") or {})
        # 守卫的状态提供者必须延迟解析：此时 native / store_first 尚未构建完。
        _snapshot_state = {"store": None, "native": None}

        def _fetch_snapshot(codes, priority=None, timeout=None):
            return TQData().get_market_snapshot_batch(
                list(codes), [], priority=priority, timeout=timeout)

        from core.services.minute_download.snapshot_fallback import (
            SnapshotFallbackGuard,
        )
        _snapshot_fallback = SnapshotFallbackGuard(
            fetch_normal=lambda codes: _fetch_snapshot(codes),
            fetch_fallback=lambda codes: _fetch_snapshot(
                codes, priority="P3",
                timeout=float(
                    _md_cfg.get("fallback_lock_timeout_seconds", 0.5) or 0.5)),
            store_state=lambda: (
                _snapshot_state["store"].store_state()
                if _snapshot_state["store"] is not None else None),
            native_state=lambda: (
                _snapshot_state["native"].status()
                if _snapshot_state["native"] is not None else None),
            config=_md_cfg,
        )
        # goldminer 引擎：交易走掘金桥，**行情走通达信快照合成**（行情与交易
        # 分离——gm history_n 单只 ~13s 云端往返，120 只全池轮询会饿死主循环）
        _goldminer_quotes = engine == "goldminer"
        if _goldminer_quotes or isinstance(dispatcher, _tq_quote_types):
            snapshot_synth = SnapshotBarSynthesizer(
                poll_codes,
                fetch_snapshot=_snapshot_fallback,
            )
            _snapshot_dispatcher = SnapshotQuoteDispatcher(snapshot_synth)
            # 快照合成 bar 保守落库（默认关）：只补缺口/影子对照，不进信号链。
            (snapshot_synth.on_bars_completed,
             snapshot_synth.on_bars_dropped) = build_snapshot_persist_hooks(_md_cfg)
            # 盘中判定用价取源顺序（2026-11-25 定案）：
            #   自有库（外层 wrap_store_first_minute）→ 盘中快照 → 通达信本地。
            # 通达信本地的新鲜度依赖外部数据下载工具（可能忘开），降为末级兜底
            # 与对账源；快照提到二级（TQ 常在线）。
            _native_dispatcher = None
            _native_cfg = _live_cfg.get("native_minute") or {}
            if bool(_native_cfg.get("enabled", False)):
                try:
                    from core.engine.live.native_minute import (
                        MinuteSourceHealth, NativeMinuteDispatcher,
                    )
                    _native_minute_health = MinuteSourceHealth(
                        stall_timeout_seconds=float(
                            _native_cfg.get("stall_timeout_seconds", 180) or 180),
                    )
                    # 不设 fallback（避免与快照链回环）：只有快照缺该票时才由
                    # 取数链调用本地源，本地源内部仍过当日过滤/冻结/停滞闸。
                    _native_dispatcher = NativeMinuteDispatcher(
                        health=_native_minute_health,
                        fallback=None,
                    )
                    logger.info(
                        "通达信本地分钟已接入（末级兜底，stall_timeout=%ss）："
                        "1m 读 .lc1，5m 读 .lc5，15m/30m/1h 走原生周期",
                        _native_minute_health.stall_timeout_seconds)
                except Exception:
                    logger.exception("原生分钟数据源构建失败，仅用快照合成")
                    _native_minute_health = None
                    _native_dispatcher = None
            from core.engine.live.minute_chain import (
                SnapshotFirstMinuteDispatcher,
            )
            _minute_chain = SnapshotFirstMinuteDispatcher(
                _snapshot_dispatcher, native=_native_dispatcher)
            _poller_dispatcher = _minute_chain
            _snapshot_state["native"] = _native_minute_health
            # 自有分钟存储优先读（默认关）：包在 native/快照外层，未命中、
            # 落后、非 1m、异常一律原样委托 inner，不改原生语义。
            _poller_dispatcher = wrap_store_first_minute(
                _poller_dispatcher, _live_cfg,
                pool_codes_provider=_minute_pool_codes_provider)
            # 仅当优先读层确实启用时才提供库状态；否则保持 None（不触发兜底）。
            _snapshot_state["store"] = (
                _poller_dispatcher
                if hasattr(_poller_dispatcher, "store_state") else None)
            poller = BarPoller(
                _poller_dispatcher, poll_codes,
                period="1m", count=10,
            )
    except Exception:
        logger.exception("快照合成器构建失败，回退 K 线轮询（盘中 1m 将不可用）")
        snapshot_synth = None
        poller = None
    if poller is None:
        # J5：行情降级链（默认关闭 → build_quote_fallback 原样返回 dispatcher）。
        # 仅包装 poller 的行情读取；dispatcher 本体仍用于下单/持仓/撤单。
        quote_dispatcher = build_quote_fallback(dispatcher, engine)
        quote_dispatcher = wrap_store_first_minute(
            quote_dispatcher, load_config().get("live") or {},
            pool_codes_provider=_minute_pool_codes_provider)
        try:
            poller = BarPoller(
                quote_dispatcher, poll_codes, period="1m", count=10)
        except Exception:
            poller = None  # type: ignore
    # 账户全貌快照采集节拍：THS UI 读表重 → 60s；goldminer 交易通道走掘金云
    # （gm RPC 每查询 ~10s）→ 60s；tdx/iquant/alert 本地快照 → 5s
    try:
        from core.engine.ths_ui_dispatcher import ThsUiDispatcher as _ThsDisp2
        from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher as _HttpDisp2
        if isinstance(dispatcher, _ThsDisp2) or engine == "goldminer":
            _snap_interval = 60.0
        elif isinstance(dispatcher, _HttpDisp2):
            _snap_interval = 60.0
        else:
            _snap_interval = 5.0
    except Exception:
        _snap_interval = 5.0
    # 引擎标识（快照表落库用）：alert 模式固定；auto 按会话解析（None → 全局默认）
    if execution_mode == "alert":
        _engine_key = "alert"
    else:
        _engine_key = engine or default_engine()
    # 交易日历多源回退链：主源=当前通道 query_calendar；非掘金会话再挂掘金桥
    # /calendar 作备用源（内置官方休市表 BUILTIN_CLOSURES 为末级兜底）。
    from core.engine.live.calendar import TradingCalendar, goldminer_calendar_provider
    _tq_cfg = load_config().get("tq_trade") or {}
    if not isinstance(_tq_cfg, dict):
        _tq_cfg = {}
    # 外部信号文件轮询间隔（秒，仅 signal_file_path 非空时生效）：默认 5s，
    # tq_trade.external_signal_poll_interval_seconds 可覆盖（夹取 1–60，防误配
    # 成 0 空转 / 数分钟延迟）。详见 LiveEngine._signal_loop。
    try:
        _sig_poll = float(
            _tq_cfg.get("external_signal_poll_interval_seconds", 5))
    except (TypeError, ValueError):
        _sig_poll = 5.0
    _sig_poll = min(60.0, max(1.0, _sig_poll))
    # 同代码 + 同日 + 同方向是否只认第一条（默认 true = 既有语义）。false 时
    # 每次预警都注入（重复加仓/重复卖出），仅特殊场景显式打开。
    _sig_dedup_raw = _tq_cfg.get("external_signal_daily_dedup", True)
    if isinstance(_sig_dedup_raw, str):
        _sig_dedup = _sig_dedup_raw.strip().lower() not in (
            "0", "false", "off", "no", "")
    else:
        _sig_dedup = bool(_sig_dedup_raw)
    # 外部信号台账「按策略分槽」开关（分槽第三步，默认关闭）：关闭时去重/槽锁
    # 仍按会话级槽（会话+代码+交易日+方向+公式/周期），台账只写 strategy_id 不读。
    _sig_slot_per_strategy_raw = _tq_cfg.get(
        "external_slot_per_strategy", False)
    if isinstance(_sig_slot_per_strategy_raw, str):
        _sig_slot_per_strategy = _sig_slot_per_strategy_raw.strip().lower() not in (
            "0", "false", "off", "no", "")
    else:
        _sig_slot_per_strategy = bool(_sig_slot_per_strategy_raw)
    # G2：会话级盘前参数覆盖（NULL=跟随全局；非空=本会话覆盖）。
    _pre_open_cfg, _pre_open_overrides = resolve_pre_open_auction_config(
        session_row, _tq_cfg)
    # 错周期 bar 风控：纯用户控制——显式 true/false 直接生效；NULL（未显式设置）
    # 一律关闭（与接入前一致），不因存在分钟策略自动开启。分钟周期只用于界面建议
    # 与日志提示，不参与生效值判定。
    _minute_periods = sorted({
        str(getattr(st, "period", "")) for port in portfolios
        for st in getattr(port, "strategies", [])
        if str(getattr(st, "period", "")) in MINUTE_STRATEGY_PERIODS
    })
    session_mismatch_risk, _mismatch_source = resolve_mismatched_risk(session_row)
    if session_mismatch_risk:
        logger.info(
            "会话 %s 逐 1m 风控已显式开启（来源=%s，分钟策略=%s）",
            session_id, _mismatch_source, ",".join(_minute_periods) or "-")
    elif _minute_periods:
        logger.info(
            "会话 %s 含分钟策略 %s，但逐 1m 风控未开启（来源=%s）：默认继承回测的"
            "次日执行；如需盘中逐 1m 评估，请在会话设置中显式开启",
            session_id, ",".join(_minute_periods), _mismatch_source)
    else:
        logger.info(
            "会话 %s 无分钟级策略：逐 1m 风控=%s（来源=%s）",
            session_id, session_mismatch_risk, _mismatch_source)
    _calendar_fallbacks = []
    if _engine_key != "goldminer":
        _calendar_fallbacks.append(("goldminer_bridge", goldminer_calendar_provider))
    trading_calendar = TradingCalendar(
        dispatcher.query_calendar, fallback_providers=_calendar_fallbacks)
    # F3 影子（默认关）：两个互不覆盖的入口——
    # 1) 绑定拼盘/运行组：沿用计划侧（原路径，优先级最高，不受会话开关影响）；
    # 2) 会话级开关 capital_shadow_enabled：仅在未绑定时生效，用会话组合的
    #    策略成员构建「无计划侧」影子（只采实际侧，仍只写 live_capital_shadow）。
    # 两条入口都不触下单路径，失败只关闭影子，不影响引擎启动与交易。
    _capital_shadow = None
    # G1 资金强制（默认关）：同一绑定计划构建借据配置；由会话开关决定是否生效，
    # 构建失败只退回原资金口径（不半强制）。
    _capital_enforce = None
    _bound_plan = bool(
        getattr(session_row, "pairing_plan_id", None)
        or getattr(session_row, "backtest_run_group_id", None))
    if _bound_plan:
        try:
            _plan = _resolve_bound_pairing_plan(db, session_row)
            if _plan is not None:
                _binding = capital_inheritance.normalize_binding(
                    _plan.binding_json)
                _members = []
                _sides = [("lender", _binding["lender"])] + [
                    ("borrowers[%d]" % i, b["binding"])
                    for i, b in enumerate(_binding["borrowers"])
                ]
                for _label, _b in _sides:
                    try:
                        _sid = int(_b.get("strategy_id"))
                    except (TypeError, ValueError):
                        continue
                    _members.append({
                        "strategy_id": _sid,
                        "side": _label,
                        "role": _b.get("role"),
                        "max_order_amount": _b.get("max_order_amount"),
                    })
                _loan_plan = None
                try:
                    _loan_plan = build_loan_model_plan(db, _plan.id)
                    _loan_plan["plan_id"] = _plan.id
                    _loan_plan["recall_notice_days"] = getattr(
                        _plan, "recall_notice_days", None)
                except Exception:  # noqa: BLE001
                    logger.info(
                        "capital shadow: loan plan unavailable (plan=%s)",
                        _plan.id, exc_info=True)
                _snapshots = {}
                for _sid in capital_inheritance.binding_strategy_ids(
                        _plan.binding_json):
                    _st = db.get(Strategy, _sid)
                    if _st is not None:
                        _snapshots[_sid] = binding_snapshot(_st)
                _report = capital_inheritance.build_report(
                    _plan.binding_json, _snapshots,
                    pairing_version=_plan.pairing_version,
                    overrides=_live_haircut_overrides())
                _capital_shadow = {
                    "plan_id": _plan.id,
                    "loan_plan": _loan_plan,
                    "members": _members,
                    "haircut": _report["haircut"],
                    "drift_fields": _report["drift_fields"],
                    "warning_codes": sorted(
                        {w["code"] for w in _report["warnings"]}),
                }
                # G1：同一借款计划落成借据额度（组合级）；开关关闭时零行为变化
                _strategy_portfolio = {}
                for _p in portfolios:
                    for _ctx in (getattr(_p, "strategies", None) or []):
                        _sid = getattr(_ctx, "strategy_id", None)
                        if _sid is not None:
                            _strategy_portfolio[int(_sid)] = _p.portfolio_id
                _capital_enforce = capital_enforce.build_enforce_config(
                    loan_plan=_loan_plan,
                    haircut=_report["haircut"],
                    strategy_portfolio=_strategy_portfolio,
                )
        except Exception:  # noqa: BLE001
            logger.exception(
                "capital shadow setup failed (session %s); 影子关闭", session_id)
            _capital_shadow = None
            _capital_enforce = None
    elif bool(getattr(session_row, "capital_shadow_enabled", False)):
        # F3 会话级入口：未绑定拼盘/运行组时，按会话组合的策略成员采样实际侧。
        # 无计划侧（loan_plan=None）→ 本金/可用本金/缺口留空，并显式打
        # no_pairing_plan 告警，避免把「没有计划」误读成「计划=实际」。
        try:
            _members = _session_shadow_members(portfolios)
            if _members:
                _capital_shadow = {
                    "plan_id": None,
                    "loan_plan": None,
                    "members": _members,
                    "haircut": None,
                    "drift_fields": [],
                    "warning_codes": ["no_pairing_plan"],
                }
                logger.info(
                    "capital shadow enabled (session %s): 未绑定拼盘，只采实际侧",
                    session_id)
        except Exception:  # noqa: BLE001
            logger.exception(
                "capital shadow setup failed (session %s); 影子关闭", session_id)
            _capital_shadow = None
    eng = LiveEngine(
        session_id=session_id,
        portfolios=portfolios,
        dispatcher=dispatcher,
        bar_poller=poller,
        db_session_factory=db_session_factory,
        # 资金基准来源（2026-12-01）：未设置基准时每日落一条 fallback 事件
        capital_baseline=_capital_baseline_cfg,
        tq_formula=TQFormula(),
        formula_by_strategy=formula_by_strategy,
        formula_count=200,
        formula_count_by_name=formula_count_by_name,
        code_period_count=code_period_count,
        external_only_periods=external_only_periods,
        trading_calendar=trading_calendar,
        regime_provider=_regime_provider,
        benchmark_codes=benchmark_codes,
        gate_provider=_gate_provider if gate_specs else None,
        gate_portfolio_ids=set(gate_specs),
        industry_gate_provider=(
            _industry_gate_provider if industry_specs else None),
        industry_gate_portfolio_ids=set(industry_specs),
        # E2：每日门控快照（带基准指数/引擎元信息）
        gate_specs=gate_specs,
        # E1（默认关）：顺延次日单/盘前竞价单提交前重判门控
        gate_recheck_on_execute=bool(
            getattr(session_row, "gate_recheck_on_execute", False)),
        corporate_action_specs=ca_specs or None,
        corporate_timeline_provider=(
            _corporate_timeline_provider if ca_specs else None),
        # D1/D2（2026-11-18）：账户级聚合风控配置（默认关闭）。
        # 阈值优先级：会话列显式值 > config.tq_trade.account_max_drawdown /
        # account_daily_loss_limit > 引擎默认 15% / 5%。
        # 「留空=不设」（2026-12-24）：显式清空的阈值记在 account_risk_state 的
        # cleared 清单里（列写 NULL 无法与「从未配置」区分），启动时按不设解释。
        account_risk_config=dict(
            {
                "enabled": bool(getattr(session_row, "account_risk_enabled", False)),
                "state": getattr(session_row, "account_risk_state", None),
                "cleared": sorted(_account_risk_cleared(
                    getattr(session_row, "account_risk_state", None))),
            },
            **_account_risk_threshold_config(session_row, _tq_cfg),
        ),
        execution_mode=execution_mode,
        signal_file_path=signal_file_path,
        signal_poll_interval=_sig_poll,
        external_signal_daily_dedup=_sig_dedup,
        external_slot_per_strategy=_sig_slot_per_strategy,
        advance_close_enabled=bool(advance_close_enabled),
        advance_close_time=advance_close_time or "14:51",
        formula_id_by_strategy=strategy_formula,
        enable_signal_monitor=True,
        snapshot_synth=snapshot_synth,
        engine_key=_engine_key,
        account_snapshot_interval=_snap_interval,
        pool_codes_by_portfolio=pool_codes_by_portfolio,
        # 行情轮询窗口（config.live.quote_polling）：缺键时引擎侧回落安全默认
        # （交易日 09:15–15:05 之外不轮询，收盘后停对桥/TQ 的行情拉取）
        quote_polling=(load_config().get("live") or {}).get("quote_polling"),
        # 次日盘前（集合竞价）执行日线级信号单：全局 config.tq_trade.pre_open_auction*
        # + 会话级覆盖（G2）。缺键 → 引擎侧 PreOpenAuctionConfig 默认开启。
        pre_open_auction=_pre_open_cfg,
        # G2：来源标记（session=至少一项被会话覆盖），启动时落一条生效事件。
        pre_open_config_source=(
            "session" if _pre_open_overrides else "global"),
        pre_open_config_overrides=tuple(_pre_open_overrides),
        # G3：顺延单积压告警阈值（0=关闭；默认全关）
        deferred_backlog_warn_count=int(
            _tq_cfg.get("deferred_backlog_warn_count") or 0),
        deferred_backlog_warn_days=int(
            _tq_cfg.get("deferred_backlog_warn_days") or 0),
        # 错周期 bar 风控（会话三态：NULL=跟随全局默认；0/1=显式覆盖）
        intraday_mismatched_risk_enabled=(
            bool(session_mismatch_risk)
        ),
        # 09:31 deferred 放行「保证成交」开关（默认关=首根 open 限价）
        deferred_release_ensure_fill=bool(
            _tq_cfg.get("deferred_release_ensure_fill", False)),
        # 真实账户总资产口径的资金基准（baseline_value/live_capital，min 截断后）：
        # 只作真实侧总闸兜底上限，不重复覆盖组合起账（起账已按占比切分）。
        account_total_capital=(
            baseline_effective if baseline_effective is not None else live_capital),
        # A1 资金池：会话级开关（默认 off/不分池），首 bar 分配一次；
        # 开启再平衡后每交易日首 bar 再平衡（只挪虚拟现金）。
        capital_pool_mode=(getattr(session_row, "capital_pool_mode", None) or "off"),
        capital_pool_rebalance_enabled=bool(
            getattr(session_row, "capital_pool_rebalance_enabled", False)),
        # F3 影子：绑定拼盘/运行组时逐 bar 追加只读记录；None=默认关闭
        capital_shadow=_capital_shadow,
        # G1 资金强制：绑定拼盘时的借据额度配置 + 会话级开关（默认关）
        capital_enforce=_capital_enforce,
        capital_enforce_enabled=bool(
            getattr(session_row, "capital_enforce_enabled", False)),
        # G4 现金出口分级模式（默认 OFF；只影响台账放行级别，不改委托路径）
        cash_outlet_mode=(
            getattr(session_row, "cash_outlet_mode", None) or "OFF"),
        # B2 主备通道：主通道心跳失败时按需写建议切换事件（不自动热切换）
        backup_engine=getattr(session_row, "backup_engine", None),
        failover_enabled=bool(getattr(session_row, "failover_enabled", False)),
    )
    # 柜台对照成功后刷新停止态持仓快照（展示缓存，不参与交易/风控）
    eng._position_snapshot_sink = save_engine_position_snapshot
    # 原生分钟数据源回落/恢复 → risk 事件留痕（回落不能静默）。引擎刚创建，
    # 回调在此挂；开关关闭时为 None，零行为变化。
    if _native_minute_health is not None:
        _native_minute_health.on_transition = lambda payload: eng._emit(
            "risk", dict(payload, session_id=session_id, engine=_engine_key))
    # 取源层级变化（快照 → 本地兜底 / 恢复快照主源）→ risk 事件留痕：
    # 判定用价换源不得静默（规范：自有库 → 盘中快照 → 通达信本地）。
    if _minute_chain is not None:
        _minute_chain.on_source_fallback = lambda payload: eng._emit(
            "risk", dict(payload, session_id=session_id, engine=_engine_key))
    # 保护窗分钟合成兜底：守卫挂到引擎上供会话详情读取；事件走 risk 流
    # （不落库——该路径要求只读）。仅在快照合成确实启用时挂载。
    if _snapshot_fallback is not None and snapshot_synth is not None:
        eng._minute_snapshot_fallback = _snapshot_fallback
        _snapshot_fallback.emit_event = lambda payload: eng._emit(
            "risk", dict(payload, session_id=session_id, engine=_engine_key))
    # 桥慢响应告警接引擎事件流（risk/bridge_slow，dispatcher 侧已按 endpoint
    # 冷却去重）；仅 HTTP 桥 dispatcher 有 on_slow 钩子，其它通道不受影响。
    if hasattr(dispatcher, "on_slow"):
        dispatcher.on_slow = eng._on_bridge_slow
    # 交易日历退化告警接引擎事件流（risk/trading_calendar_degraded，每自然年一次）
    cal = getattr(eng, "_calendar", None)
    if cal is not None and hasattr(cal, "on_degraded"):
        cal.on_degraded = lambda payload: eng._emit(
            "risk", dict(payload, session_id=session_id, engine=_engine_key))
    # 下载线程监督：引擎每轮 tick 调用（不新起线程）。未启用下载器时函数内直接返回。
    eng._minute_download_supervisor = (
        lambda: supervise_minute_download(session_id))
    return eng


# ---------------------------------------------------------------------------
# session CRUD
# ---------------------------------------------------------------------------

def _advance_close_today(db: Session, sessions) -> Dict[int, dict]:
    """P1-4（2026-12-24）：各会话「14:50 提前轮今日闭环」只读聚合。

    数据源全部是既有台账（live_decision_events + live_orders），不加模型列：
    - enabled / done / time：会话配置与 advance_close_done_date 幂等标记；
    - judged / ordered / filled / canceled / skipped / supplemented / reversed：
      当日 advance_close_* 事件与关联委托的计数（口径同
      ``DailyCloser._record_advance_summary``）。
    查询失败按空返回（观测增强不得影响会话列表）。
    """
    out: Dict[int, dict] = {}
    if not sessions:
        return out
    today = now_shanghai().date()
    start = datetime.combine(today, datetime.min.time())
    end = start + timedelta(days=1)
    ids = [int(s.id) for s in sessions]
    judged: Dict[int, int] = {}
    skipped: Dict[int, int] = {}
    reversed_n: Dict[int, int] = {}
    order_ids: Dict[int, set] = {}
    try:
        rows = (
            db.query(LiveDecisionEvent.live_session_id, LiveDecisionEvent.gate,
                     LiveDecisionEvent.message)
            .filter(
                LiveDecisionEvent.live_session_id.in_(ids),
                LiveDecisionEvent.bar_time >= start,
                LiveDecisionEvent.bar_time < end,
                LiveDecisionEvent.gate.in_((
                    "advance_close_judgement", "advance_close_skipped",
                    "advance_close_recheck", "advance_close_order",
                )),
            )
            .all()
        )
    except Exception:  # noqa: BLE001 — 聚合失败不影响列表
        return out
    for sid, gate, message in rows:
        sid = int(sid)
        msg = str(message or "")
        if gate == "advance_close_judgement":
            judged[sid] = judged.get(sid, 0) + 1
        elif gate == "advance_close_skipped":
            skipped[sid] = skipped.get(sid, 0) + 1
        elif gate == "advance_close_recheck":
            if "reversed=True" in msg:
                reversed_n[sid] = reversed_n.get(sid, 0) + 1
        elif gate == "advance_close_order":
            m = re.search(r"order_id=(\d+)", msg)
            if m:
                order_ids.setdefault(sid, set()).add(int(m.group(1)))
    status_by_id: Dict[int, str] = {}
    all_ids = sorted({oid for v in order_ids.values() for oid in v})
    if all_ids:
        try:
            status_by_id = dict(
                db.query(LiveOrder.id, LiveOrder.status)
                .filter(LiveOrder.id.in_(all_ids)).all())
        except Exception:  # noqa: BLE001
            status_by_id = {}
    for s in sessions:
        sid = int(s.id)
        oids = order_ids.get(sid) or set()
        statuses = [status_by_id.get(o) for o in oids]
        out[sid] = {
            "date": today.isoformat(),
            "enabled": bool(getattr(s, "advance_close_enabled", False)),
            "time": getattr(s, "advance_close_time", None) or "14:51",
            "done": str(getattr(s, "advance_close_done_date", "") or "")
            == today.isoformat(),
            "judged": judged.get(sid, 0),
            "ordered": len(oids),
            "filled": sum(1 for st in statuses if st == "filled"),
            "canceled": sum(1 for st in statuses if st == "canceled"),
            "skipped": skipped.get(sid, 0),
            "reversed": reversed_n.get(sid, 0),
            "supplemented": 0,
        }
    return out


def _shadow_percentile(values, pct: int):
    """最近秩百分位（升序，rank=ceil(pct/100×n)，1 起）；空集 → None。"""
    if not values:
        return None
    data = sorted(float(v) for v in values)
    n = len(data)
    rank = int(-(-pct * n // 100)) or 1
    rank = max(1, min(n, rank))
    return round(data[rank - 1], 6)


def _shadow_dist(values) -> dict:
    """价差分布：n / P50 / P90 / max（单位元/股，口径见 caliber 说明）。"""
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"n": 0, "p50": None, "p90": None, "max": None}
    return {
        "n": len(vals),
        "p50": _shadow_percentile(vals, 50),
        "p90": _shadow_percentile(vals, 90),
        "max": round(max(vals), 6),
    }


def _shadow_day_stats(rows) -> dict:
    """单日影子对照聚合（只读；口径见 ``advance_close_shadow_report``）。

    - ``judged``：当日判定落档行数（= 每只被判定的标的一行）；
    - ``reversed`` / ``reversal_rate``：收盘复核翻转数 / 翻转率（分母只算
      ``reversed`` 已知的行，``None`` 表示复核重算不可用，绝不算作「未反转」）；
    - ``judge_vs_close``：``|判定价 − 收盘价|``（元/股，**绝对值**）的 P50/P90/max；
    - ``exec_vs_next_open``：``按方向折算的不利偏差``（元/股，正=提前轮比回测
      「次日开盘成交」更差）的 P50/P90/max；
    - ``opportunity_cost``：不利偏差合计（``per_share_total`` 元/股×标的数，
      ``amount_total`` = Σ 偏差×实际成交股数，元）。
    """
    judged = len(rows)
    known = [r for r in rows if r.reversed is not None]
    reversed_n = sum(1 for r in known if r.reversed)
    judge_close = []
    exec_next = []
    costs = []
    amount = 0.0
    for r in rows:
        judge_px = r.judge_price
        close_px = r.final_close
        if judge_px is not None and close_px is not None:
            judge_close.append(abs(float(judge_px) - float(close_px)))
        cost = r.opportunity_cost
        if cost is None:
            continue
        cost = float(cost)
        costs.append(cost)
        exec_next.append(cost)
        qty = int(r.exec_filled_qty or 0)
        if qty > 0:
            amount += cost * qty
    return {
        "judged": judged,
        "reversed": reversed_n,
        "reversed_known": len(known),
        "reversal_rate": (round(reversed_n / len(known), 4) if known else None),
        "exec_missing": sum(1 for r in rows if r.exec_price is None),
        "next_open_pending": sum(
            1 for r in rows
            if r.next_trade_date is not None and r.next_open is None),
        "judge_vs_close": _shadow_dist(judge_close),
        "exec_vs_next_open": _shadow_dist(exec_next),
        "opportunity_cost": {
            "n": len(costs),
            "per_share_total": round(sum(costs), 6) if costs else None,
            "amount_total": round(amount, 2) if costs else None,
        },
    }


#: 影子对照指标口径（与 docs/分钟级实盘与回测口径差异.md §8.3 同源）。
_ADVANCE_SHADOW_CALIBER = (
    "回测恒为「信号 bar 收盘定规模、次日开盘成交」，14:50 提前价在回测里没有等价物，"
    "本表是提前轮唯一的验证途径。判定价与收盘价差=|判定价−收盘价|（元/股，绝对值）；"
    "执行价与次日开盘价差=按成交方向折算的不利偏差（元/股，买=成交价−次开，"
    "卖=次开−成交价，正=提前轮比次日开盘口径更差）；机会成本合计=Σ不利偏差"
    "（元/股，不乘手数）与 Σ(不利偏差×实际成交股数)（元）；翻转率分母只算复核结果"
    "已知的行。"
)


def advance_close_shadow_report(db: Session, session_id: int,
                                days: int = 20) -> dict:
    """14:50 提前轮「影子对照」只读聚合：当日 + 历史按日（会话详情/展开块共用）。

    读 ``live_advance_close_pairs``（只记录表，不参与任何交易决策）。开关关闭、
    表为空、表不存在或查询失败 → ``days`` 为空、``today`` 为 None，前端据此隐藏
    该块（绝不因观测聚合影响会话详情）。
    """
    try:
        days = max(1, min(int(days or 20), 120))
    except (TypeError, ValueError):
        days = 20
    enabled = True
    try:
        live_cfg = (load_config() or {}).get("live") or {}
        enabled = bool(live_cfg.get("advance_close_shadow_record", True))
    except Exception:  # noqa: BLE001 — 配置异常按默认（开启）处理
        enabled = True
    out = {
        "enabled": enabled,
        "days": [],
        "today": None,
        "caliber": _ADVANCE_SHADOW_CALIBER,
    }
    if not enabled:
        return out
    try:
        rows = (
            db.query(LiveAdvanceClosePair)
            .filter(LiveAdvanceClosePair.live_session_id == session_id)
            .order_by(LiveAdvanceClosePair.trade_date.desc(),
                      LiveAdvanceClosePair.id.desc())
            .limit(2000)
            .all()
        )
    except Exception:  # noqa: BLE001 — 表缺失/查询失败按空处理（不显示该块）
        return out
    grouped: Dict[str, list] = {}
    for r in rows:
        key = r.trade_date.isoformat() if r.trade_date else ""
        grouped.setdefault(key, []).append(r)
    for key in sorted(grouped, reverse=True)[:days]:
        stat = _shadow_day_stats(grouped[key])
        stat["date"] = key
        out["days"].append(stat)
    today_iso = now_shanghai().date().isoformat()
    out["today"] = next((d for d in out["days"] if d["date"] == today_iso), None)
    return out


def list_sessions(db: Session, engines: Optional[Dict[int, LiveEngine]] = None) -> list:
    """session 列表。engines 缺省取本模块注册表（I-7：并入引擎内存对账差异摘要）。"""
    if engines is None:
        engines = ENGINES
    sessions = db.query(LiveSession).all()
    # 一次取全部分组关系,避免 N+1(单用户规模可忽略,但分组写更干净)
    links = db.query(LiveSessionPortfolio).all()
    by_session: Dict[int, list] = {}
    for l in links:
        by_session.setdefault(l.session_id, []).append(
            {"portfolio_id": l.portfolio_strategy_id, "status": l.status}
        )
    # 各会话的分钟级子策略周期（逐 1m 风控自动推导 + 界面确认提示用）
    minute_periods_by_session: Dict[int, set] = {}
    for sid, period in (
        db.query(LiveSessionPortfolio.session_id, Strategy.period)
        .join(Strategy, Strategy.portfolio_id
              == LiveSessionPortfolio.portfolio_strategy_id)
        .filter(Strategy.period.in_(MINUTE_STRATEGY_PERIODS))
        .all()
    ):
        minute_periods_by_session.setdefault(int(sid), set()).add(str(period))

    def _risk_view(sess) -> dict:
        periods = sorted(minute_periods_by_session.get(sess.id, ()))
        effective, source = resolve_mismatched_risk(sess)
        mode, bars, exit_source = resolve_session_exit_mode(sess)
        return {
            "minute_strategy_periods": periods,
            "intraday_mismatched_risk_effective": effective,
            "intraday_mismatched_risk_source": source,
            # 会话级退出模式（NULL=live）：原始 + 生效 + 来源
            "exit_mode": getattr(sess, "exit_mode", None),
            "time_stop_bars": getattr(sess, "time_stop_bars", None),
            "exit_mode_effective": mode,
            "time_stop_bars_effective": bars,
            "exit_mode_source": exit_source,
            # 配置不完整（存量 signal/hybrid 缺天数）：前端据此打标 + 编辑时强制补齐，
            # **不自动回填**（缺值语义只能由人工确认后写入）。
            "exit_mode_incomplete": bool(
                is_time_stop_mode(mode) and bars is None),
        }
    # H2：各会话待补发拆单剩余笔数（仅 pending；列表/编辑弹窗提示用）
    split_counts: Dict[int, int] = dict(
        db.query(LiveSessionPendingChange.live_session_id,
                 func.count(LiveSessionPendingChange.id))
        .filter(
            LiveSessionPendingChange.field == "split_remainder",
            LiveSessionPendingChange.status == "pending",
        )
        .group_by(LiveSessionPendingChange.live_session_id)
        .all()
    )
    # G2：全局盘前配置只读一次（避免每个会话重复读文件）
    _tq_raw = load_config().get("tq_trade") or {}
    _tq_cfg = _tq_raw if isinstance(_tq_raw, dict) else {}
    _global_sell_scope = live_sell_scope()
    # P1-4：提前轮今日闭环（只读聚合现有台账，供会话详情状态条）
    _adv_today = _advance_close_today(db, sessions)
    return [
        {
            "id": s.id,
            "name": s.name,
            "mode": s.mode,
            "engine": session_engine(s),
            "execution_mode": s.execution_mode,
            # 会话级实盘资金基准：None=各组合用自身 initial_capital
            "live_capital": s.live_capital,
            # 外部信号注入（0011）：None=不启用
            "signal_file_path": s.signal_file_path,
            # 14:50 提前收盘价（仅 1d）：会话级开关 + 时点 + 当日幂等标记
            "advance_close_enabled": bool(s.advance_close_enabled),
            "advance_close_time": s.advance_close_time or "14:51",
            "advance_close_done_date": s.advance_close_done_date,
            # P1-4：今日闭环计数（是否启用/是否已执行/判定/委托/成交/撤单/跳过/翻转）
            "advance_close_today": _adv_today.get(int(s.id)),
            # 错周期 bar 风控（三态原始值：None=未显式设置，true/false=会话覆盖）
            "intraday_mismatched_risk_enabled":
                s.intraday_mismatched_risk_enabled,
            **_risk_view(s),
            # E1：执行前重判门控（默认关）
            "gate_recheck_on_execute": bool(
                getattr(s, "gate_recheck_on_execute", False)),
            # G2：盘前参数会话级覆盖（原始三态）+ 生效值（含来源）
            "pre_open_auction_enabled": getattr(
                s, "pre_open_auction_enabled", None),
            "pre_open_auction_end_time": getattr(
                s, "pre_open_auction_end_time", None),
            "pre_open_auction_price_bias_pct": (
                None if getattr(s, "pre_open_auction_price_bias_pct", None) is None
                else float(s.pre_open_auction_price_bias_pct)),
            "pre_open_auction_effective": pre_open_auction_effective(s, _tq_cfg),
            # 卖出范围（存量/外部仓是否代卖）：会话级优先，NULL 回退全局。
            "sell_scope": resolve_session_sell_scope(s, _global_sell_scope),
            "sell_scope_source": (
                "session"
                if str(getattr(s, "sell_scope", None) or "").strip()
                in SELL_SCOPE_VALUES else "global"),
            "sell_scope_global": _global_sell_scope,
            # A1 资金池：列表回显，编辑弹窗据此预填
            "capital_pool_mode": getattr(s, "capital_pool_mode", None) or "off",
            "capital_pool_rebalance_enabled": bool(
                getattr(s, "capital_pool_rebalance_enabled", False)),
            # G1 资金强制会话级 kill switch（默认关；关闭即释放借据）
            "capital_enforce_enabled": bool(
                getattr(s, "capital_enforce_enabled", False)),
            # F3 资金影子会话级开关（默认关；下次启动生效）
            "capital_shadow_enabled": bool(
                getattr(s, "capital_shadow_enabled", False)),
            # G4 现金出口分级模式（OFF/P1/P2/P3）
            "cash_outlet_mode": getattr(s, "cash_outlet_mode", None) or "OFF",
            # B2 主备通道
            "backup_engine": getattr(s, "backup_engine", None),
            "failover_enabled": bool(getattr(s, "failover_enabled", False)),
            # H2：待补发拆单剩余笔数（>0 时会话行显示「补发拆单剩余」入口）
            "split_remainder_count": int(split_counts.get(s.id, 0)),
            # 随系统一起启动（默认 false=保持现状，需手动启动）
            "autostart": bool(getattr(s, "autostart", False)),
            "status": s.status,
            # 引擎是否真的在本进程注册表中运行（工作台据此区分「状态陈旧」与
            # 真正运行中：status=running 但 engine_running=false = 后端重启后
            # 引擎未恢复的残留状态，见 recover_stale_running_live_sessions）。
            "engine_running": s.id in engines,
            "started_at": s.started_at,
            "stopped_at": s.stopped_at,
            # C4（2026-11-16）：账户键 + 占用起始时间，供前端做「引擎/账户占用」
            # 置灰与多账户并行横幅聚合（running/stopping 才算占用，否则 None）。
            "account_key": getattr(s, "account_key", None),
            "account_key_source": getattr(s, "account_key_source", None),
            "occupied_since": (
                _occupied_since(s).isoformat()
                if s.status in ("running", "stopping") and _occupied_since(s)
                else None
            ),
            # 资金基准（真实总资产口径）：baseline_value 优先，回退旧列 live_capital
            "baseline_mode": getattr(s, "baseline_mode", None),
            "baseline_value": (
                float(getattr(s, "baseline_value", None))
                if getattr(s, "baseline_value", None) is not None
                else (float(getattr(s, "live_capital", None))
                      if getattr(s, "live_capital", None) is not None else None)
            ),
            "baseline_version": int(getattr(s, "baseline_version", 0) or 0),
            "portfolio_ids": sorted(p["portfolio_id"] for p in by_session.get(s.id, [])),
            "backtest_record_id": getattr(s, "backtest_record_id", None),
            "backtest_run_group_id": getattr(s, "backtest_run_group_id", None),
            "pairing_plan_id": getattr(s, "pairing_plan_id", None),
            "portfolios": by_session.get(s.id, []),
            # I-7（audit）：运行中引擎最近一次对账差异摘要；未运行（无引擎）为 []
            "reconcile_mismatches": (
                list(engines[s.id].reconcile_mismatches) if s.id in engines else []
            ),
        }
        for s in sessions
    ]


def _session_audit_log(session, kind: str, old, new, caller: str,
                       reason: str = "") -> None:
    """会话级配置变更的统一留痕（old→new + 调用方 + 进程 tag + 原因）。

    与 ``set_session_status`` 共用同一条审计通道（``logs/core.log``），
    ``process_tag()`` 会带上 pid/实际端口，便于排查是谁在哪个进程改的。
    """
    logger.warning(
        "实盘会话%s变更 #%s「%s」: %s → %s（调用方=%s，%s，原因=%s）",
        kind, getattr(session, "id", "?"), getattr(session, "name", ""),
        old, new, caller, process_tag(), reason or "-")


def _status_change_log(session: LiveSession, old: Optional[str], new_status: str,
                       caller: str, reason: str = "") -> None:
    """``live_sessions.status`` 每次变化的统一留痕（old→new + 调用方 + 进程）。"""
    _session_audit_log(session, "状态", old, new_status, caller, reason)


def _sell_scope_audit_log(session, old: str, new: str, caller: str,
                          reason: str = "") -> None:
    """卖出范围（存量/外部仓是否代卖）切换留痕，复用状态变更审计通道。"""
    _session_audit_log(session, "卖出范围", old, new, caller, reason)


def set_session_status(session: LiveSession, new_status: str, *,
                       caller: str, reason: str = "") -> bool:
    """统一写 ``live_sessions.status``：所有写入点必须走这里。

    2026-11-19 事故：会话启动 0.38 秒后被写成 ``stopped``，但四处写入点各写
    各的、``finalize_stopped`` 不留痕，查不到是谁写的。本函数把 old→new、
    调用方标识、进程 tag（pid/port）一并打进日志（``logs/core.log`` 可查），
    并返回是否真的发生了变化（相同状态不写日志、不触发 updated_at）。
    """
    old = getattr(session, "status", None)
    if old == new_status:
        return False
    session.status = new_status
    _status_change_log(session, old, new_status, caller, reason)
    return True


def set_session_sell_scope(
    db: Session, session_id: int, scope: str, *,
    reason: str = "", caller: str = "api.set_sell_scope",
    engines: Optional[Dict[int, LiveEngine]] = None,
) -> Tuple[bool, dict]:
    """切换会话级卖出范围（存量/外部仓是否代卖）。

    返回 ``(ok, data_or_(status, message))``。语义：

    - 只写 ``live_sessions.sell_scope``，**不触碰**全局
      ``config.tq_trade.live_sell_scope``；
    - 会话运行中：立即调 ``engine.apply_sell_scope`` 生效（不重启会话），
      且引擎每轮 tick 也会重读本列（双保险）；
    - 每次真实切换记录 old→new / 调用方 / pid+port / 原因（复用状态变更审计通道）；
    - 已提交未成交的委托**不撤销**，仅后续新卖单按新口径。
    """
    scope = str(scope or "").strip()
    if scope not in SELL_SCOPE_VALUES:
        return False, (400, "scope 非法，仅支持 full / platform_only", None)
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在", None)
    old = resolve_session_sell_scope(session)
    raw = str(getattr(session, "sell_scope", None) or "").strip()
    engine = (engines or {}).get(session_id)
    running = engine is not None or session.status in ("running", "stopping")
    if raw == scope:
        return True, {
            "session_id": session_id,
            "old": old, "new": old, "changed": False,
            "running": running,
            "effective_at": "now" if engine is not None else "next_start",
            "message": "当前已是该档位，无需切换",
            "gate": None,
        }
    # 开启（扩大代卖范围）前强制全量对账闸：账不齐一律拒绝，指出差在哪。
    gate = None
    if scope == "full":
        gate = evaluate_sell_scope_gate(db, session_id, engine=engine)
        if not gate.get("passed"):
            detail = "；".join(gate.get("reasons") or ["对账闸未通过"])
            _session_audit_log(
                session, "卖出范围（拒绝开启）", old, scope, caller,
                "%s；对账闸：%s" % (reason or "手动切换", detail))
            return False, (409, "对账闸未通过，拒绝开启：" + detail, gate)
    session.sell_scope = scope
    _sell_scope_audit_log(session, old, scope, caller, reason or "手动切换")
    db.commit()
    applied_now = False
    if engine is not None and hasattr(engine, "apply_sell_scope"):
        engine.apply_sell_scope(scope)
        applied_now = True
        # 开启后武装「首笔存量/外部仓成交」前后对账（内存态，一次性）。
        if scope == "full" and hasattr(engine, "arm_sell_scope_first_check"):
            try:
                engine.arm_sell_scope_first_check(db)
            except Exception:  # noqa: BLE001 — 武装失败不影响开关生效
                logger.warning("arm sell_scope first-trade check failed "
                               "(session %s)", session_id, exc_info=True)
    return True, {
        "session_id": session_id,
        "old": old, "new": scope, "changed": True,
        "running": running,
        "effective_at": "now" if applied_now else "next_start",
        "message": (
            "已立即生效（下一轮 tick 起新卖单按新口径；已提交未成交委托不撤销）"
            if applied_now else
            "会话未运行：已保存本会话档位，下次启动生效"),
        "gate": gate,
    }


#: 本进程内各会话的启动序号（不落库：跨进程代际以 ``started_at`` 判定，
#: 仅有排查价值，如需持久化需新增列——先报批再加）。
_START_SEQ: Dict[int, int] = {}


def next_start_seq(session_id: int) -> int:
    """本进程内该会话的第几次启动（1 起）；仅用于日志/排障。"""
    seq = _START_SEQ.get(int(session_id), 0) + 1
    _START_SEQ[int(session_id)] = seq
    return seq


def mark_session_started(session: LiveSession, *,
                         caller: str = "api.start_session") -> int:
    """启动成功后的统一落库前处理：running + started_at + 清上一轮 stopped_at。

    返回本进程内启动序号。启动序号只进日志（不新增列）：跨进程的代际以
    ``started_at`` 判定（见 ``engine_watchdog._orphan_evidence``）。
    """
    seq = next_start_seq(int(session.id))
    changed = set_session_status(
        session, "running", caller=caller,
        reason="启动成功（本进程内第 %d 次，清空上一轮 stopped_at）" % seq)
    session.started_at = datetime.now()
    session.stopped_at = None
    if not changed:
        # 已是 running（重复启动/状态未落库）：状态未变化也要留一条启动痕迹
        logger.warning(
            "实盘会话启动 #%s「%s」: 本进程内第 %d 次（调用方=%s，%s）",
            session.id, getattr(session, "name", ""), seq, caller,
            process_tag())
    return seq


def recover_stale_running_live_sessions(
    db: Session, engines: Optional[Dict[int, LiveEngine]] = None,
) -> int:
    """启动时清理僵尸 running 实盘会话（进程崩溃/重启残留）。

    与 ``recover_stale_running_backtests`` 同思路：引擎注册表 ``ENGINES`` 是
    进程内状态，重启后必然为空；DB 若仍留 ``status="running"``，工作台会显示
    「运行中」而实际没有任何引擎在跑（下单循环/行情轮询/成交回填全部停止，
    且 UI 无从分辨）。这里统一置 ``stopped`` 并逐条记日志（可读原因），由用户
    确认后手动重新启动。

    边界：``engines``（缺省全局注册表）非空时直接返回 0——存在运行中引擎说明
    不是冷启动，绝不能误改真实运行态。幂等：只匹配 ``status="running"``，重复
    调用返回 0。返回本次被清理的会话数。
    """
    registry = ENGINES if engines is None else engines
    if registry:
        return 0
    stale = (
        db.query(LiveSession)
        .filter(LiveSession.status.in_(("running", "stopping")))
        .all()
    )
    if not stale:
        return 0
    now = datetime.now()
    for session in stale:
        set_session_status(
            session, "stopped", caller="recover_stale_running_live_sessions",
            reason="冷启动：进程内注册表为空")
        session.stopped_at = now
    db.commit()
    for session in stale:
        logger.warning(
            "启动恢复：实盘会话 #%s「%s」残留运行态（引擎未随重启恢复，实际未运行），"
            "已置 stopped；如需继续交易请在界面重新启动",
            session.id, session.name,
        )
    return len(stale)


# ---- G2 盘前集合竞价参数会话级覆盖（2026-11-18）----
# 三列均可空：NULL = 跟随 config.tq_trade.pre_open_auction_* 全局值；
# 非空 = 本会话显式覆盖。仅作用于本会话，不改全局配置。
_PRE_OPEN_OVERRIDE_FIELDS = (
    "pre_open_auction_enabled",
    "pre_open_auction_end_time",
    "pre_open_auction_price_bias_pct",
)


def _normalize_pre_open_end_time(value) -> Optional[str]:
    """HH:MM → 规范化文本；仅接受 09:15–09:30（窗口起点固定 09:15）。"""
    text = str(value or "").strip()
    try:
        hh, mm = text.split(":", 1)
        h, m = int(hh), int(mm)
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    if (h, m) < (9, 15) or (h, m) > (9, 30):
        return None
    return "%02d:%02d" % (h, m)


def normalize_pre_open_overrides(data: dict):
    """G2：校验三个覆盖字段；返回 (patch, (status, message) | None)。

    缺键 = 不改；显式 null = 清除覆盖（跟随全局）。
    """
    patch: dict = {}
    if "pre_open_auction_enabled" in data:
        raw = data.get("pre_open_auction_enabled")
        if raw is None:
            patch["pre_open_auction_enabled"] = None
        elif isinstance(raw, bool):
            patch["pre_open_auction_enabled"] = raw
        elif isinstance(raw, int) and raw in (0, 1):
            patch["pre_open_auction_enabled"] = bool(raw)
        else:
            return None, (
                400, "pre_open_auction_enabled 仅支持 null / true / false")
    if "pre_open_auction_end_time" in data:
        raw = data.get("pre_open_auction_end_time")
        if raw is None or str(raw).strip() == "":
            patch["pre_open_auction_end_time"] = None
        else:
            text = _normalize_pre_open_end_time(raw)
            if text is None:
                return None, (
                    400, "pre_open_auction_end_time 须为 09:15–09:30 的 HH:MM")
            patch["pre_open_auction_end_time"] = text
    if "pre_open_auction_price_bias_pct" in data:
        raw = data.get("pre_open_auction_price_bias_pct")
        if raw is None:
            patch["pre_open_auction_price_bias_pct"] = None
        else:
            try:
                bias = float(raw)
            except (TypeError, ValueError):
                return None, (
                    400, "pre_open_auction_price_bias_pct 须为 0–10 的数字")
            if not (0 <= bias <= 10):
                return None, (
                    400, "pre_open_auction_price_bias_pct 须在 0–10 之间")
            patch["pre_open_auction_price_bias_pct"] = (
                Decimal(str(bias)).quantize(Decimal("0.000001")))
    return patch, None


def resolve_pre_open_auction_config(session_row, tq_cfg: dict) -> tuple:
    """G2：全局 tq_trade 配置 + 会话非 NULL 覆盖 → (effective, overrides)。

    overrides 只含被会话覆盖的字段名，供启动事件/前端说明「哪些值是会话级」。
    """
    cfg = dict(tq_cfg) if isinstance(tq_cfg, dict) else {}
    overrides: List[str] = []
    if session_row is not None:
        enabled = getattr(session_row, "pre_open_auction_enabled", None)
        if enabled is not None:
            cfg["pre_open_auction_enabled"] = bool(enabled)
            overrides.append("enabled")
        end_time = getattr(session_row, "pre_open_auction_end_time", None)
        if end_time:
            cfg["pre_open_auction_end_time"] = str(end_time)
            overrides.append("end_time")
        bias = getattr(session_row, "pre_open_auction_price_bias_pct", None)
        if bias is not None:
            cfg["pre_open_auction_price_bias_pct"] = float(bias)
            overrides.append("price_bias_pct")
    return cfg, overrides


def pre_open_auction_effective(session_row, tq_cfg: Optional[dict] = None) -> dict:
    """G2：会话详情回显的生效盘前配置（含来源标记）。

    source=session 表示至少一项被会话覆盖；global 表示全部跟随全局。
    """
    if tq_cfg is None:
        raw = load_config().get("tq_trade") or {}
        tq_cfg = raw if isinstance(raw, dict) else {}
    cfg, overrides = resolve_pre_open_auction_config(session_row, tq_cfg)
    default = {"enabled": True, "end_time": "09:20", "price_bias_pct": None}
    _bias = cfg.get("pre_open_auction_price_bias_pct")
    return {
        "enabled": bool(cfg.get("pre_open_auction_enabled", default["enabled"])),
        "end_time": str(cfg.get("pre_open_auction_end_time")
                        or default["end_time"]),
        # None = 不设让价上限（涨跌停内收 1 跳）
        "price_bias_pct": None if _bias is None else float(_bias),
        "source": "session" if overrides else "global",
        "overrides": overrides,
    }


def normalize_advance_close(data: dict) -> tuple:
    """14:50 提前收盘价配置归一：开关默认 False；时点默认 14:51，限定 14:51–14:55。

    时点必须晚于 14:50 分钟 bar 闭合（stime=14:51:00）且早于 14:57 硬提交截止，
    避免「用 14:50 价执行」被配置到取不到价 / 来不及报单的窗口。非法一律回退默认值。
    """
    enabled = bool(data.get("advance_close_enabled"))
    raw = str(data.get("advance_close_time") or "14:51").strip()
    try:
        hh, mm = raw.split(":")
        minutes = int(hh) * 60 + int(mm)
        if not (14 * 60 + 51 <= minutes <= 14 * 60 + 55):
            raw = "14:51"
    except (TypeError, ValueError):
        raw = "14:51"
    return enabled, raw


def normalize_mismatched_risk(value) -> Optional[bool]:
    """错周期风控三态归一：None/auto → NULL（未显式设置，按策略周期自动推导）；
    0/1/true/false 显式覆盖。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("", "null", "none", "auto", "global"):
        return None
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def normalize_session_exit_mode(data: dict, current_mode=None,
                                current_bars=None):
    """会话退出模式归一（create / PUT 共用）；返回 (patch, (status, message) | None)。

    与回测 exit_mode 同口径，但存会话列、不落策略表：

    - exit_mode：None / 空串 = 未显式设置（DB NULL → 运行时按 live，存量逐字不变）；
      其余必须严格属于 EXIT_MODES，非法值 400 拒绝，不静默回落。
    - time_stop_bars：None / 空串 = 未设置；非正数（与回测一致）归一为 None；
      非整数 400。
    - 跨字段（2026-12-22）：signal / hybrid 必须同时有正的最长持有天数。
      校验用「本次 patch + 会话现值」的生效组合，避免只改其中一个字段绕过；
      缺天数会静默退化成纯公式退出，故直接 400。
    """
    patch: dict = {}
    if "exit_mode" in data:
        raw = data.get("exit_mode")
        if raw is None or str(raw).strip() == "":
            patch["exit_mode"] = None
        else:
            mode = str(raw).strip().lower()
            if mode not in EXIT_MODES:
                return None, (400, "exit_mode 非法，仅支持 %s" % " / ".join(EXIT_MODES))
            patch["exit_mode"] = mode
    if "time_stop_bars" in data:
        raw = data.get("time_stop_bars")
        if raw is None or str(raw).strip() == "":
            patch["time_stop_bars"] = None
        else:
            try:
                bars = int(raw)
            except (TypeError, ValueError):
                return None, (400, "time_stop_bars 须为正整数")
            patch["time_stop_bars"] = bars if bars > 0 else None
    eff_mode = patch.get("exit_mode", current_mode)
    eff_bars = patch.get("time_stop_bars", current_bars)
    if is_time_stop_mode(eff_mode) and not (
            eff_bars is not None and int(eff_bars) > 0):
        return None, (
            400,
            "exit_mode=%s 缺少 time_stop_bars：请填写最长持有交易日"
            "（time_stop_bars，正整数，单位=交易日）" % eff_mode)
    return patch, None


def resolve_session_exit_mode(session):
    """会话退出模式生效值 → (mode, bars, source)。

    NULL → live（存量会话行为不变）；**非法值**（非四模式之一）也回落 live，但
    必须留明确日志（同会话同值只告警一次，列表接口高频调用不刷屏）：否则配置
    写错只会静默按 live 跑。bars 非正数视为关闭。
    source 标记是会话显式设置还是缺省，供前端与漂移告警展示。
    """
    raw_mode = getattr(session, "exit_mode", None)
    mode = raw_mode if raw_mode in EXIT_MODES else "live"
    if raw_mode is not None and mode != raw_mode:
        _warn_illegal_exit_mode(session, raw_mode)
    raw_bars = getattr(session, "time_stop_bars", None)
    try:
        bars = int(raw_bars) if raw_bars is not None else None
    except (TypeError, ValueError):
        bars = None
    if bars is not None and bars <= 0:
        bars = None
    return mode, bars, "session" if raw_mode is not None else "default"


#: 非法 exit_mode 回落 live 的一次性告警去重键：(session_id, 原值)。
_ILLEGAL_EXIT_MODE_WARNED: set = set()


def _warn_illegal_exit_mode(session, raw_mode) -> None:
    """非法退出模式回落 live 的日志（同会话同值只打一条 WARNING）。"""
    key = (getattr(session, "id", None), str(raw_mode))
    if key in _ILLEGAL_EXIT_MODE_WARNED:
        return
    _ILLEGAL_EXIT_MODE_WARNED.add(key)
    logger.warning(
        "会话 %s 退出模式=%r 不是合法值（合法：%s）→ 已按 live 运行；"
        "请在会话设置里重新选择退出模式",
        key[0], raw_mode, "/".join(EXIT_MODES))


def validate_session_exit_mode(session) -> Optional[str]:
    """启动前校验会话退出模式：返回可读错误（None=通过）。

    signal/hybrid 缺 ``time_stop_bars`` 时**拒绝启动**，不再靠
    ``StrategyRiskManager`` 把空天数静默解释成「无时间止损」：signal 会变成
    「三段风控全关 + 没有强制平仓」，hybrid 直接退化成 live。存量会话
    （2026-12-22 前允许保存空天数）因此无法启动，错误里写明补法。
    """
    mode, bars, _source = resolve_session_exit_mode(session)
    if is_time_stop_mode(mode) and bars is None:
        return (
            "会话退出模式=%s 但未设置 time_stop_bars（最长持有交易日），启动已拒绝："
            "该模式下%s。请在会话设置里补 time_stop_bars（正整数）后重新启动"
            % (mode,
               "止损/止盈/移动止损全关且没有强制平仓"
               if mode == "signal" else "时间止损失效"))
    return None


def session_exit_mode_notice(session) -> Optional[str]:
    """启动期提示：非法退出模式已回落 live（None=无需提示）。"""
    raw_mode = getattr(session, "exit_mode", None)
    if raw_mode is None or raw_mode in EXIT_MODES:
        return None
    return (
        "会话退出模式值「%s」非法（合法：%s），本次按 live 运行；"
        "请在会话设置里重新选择退出模式"
        % (raw_mode, "/".join(EXIT_MODES)))


def apply_session_exit_mode(port, session) -> tuple:
    """把会话退出模式注入已装配的 Portfolio（回测/实盘共用同一套风控开关）。

    只改内存态 ``StrategyRiskManager.exit_mode / time_stop_bars``，不改策略表；
    返回 (mode, bars, source) 供日志与测试断言。NULL/非法 → live，因此
    存量会话与注入前逐字一致。

    signal/hybrid 缺 ``time_stop_bars`` 时抛 ``ValueError``（可读原因）：宁可让
    调用方失败，也不静默按「无时间止损」装配。
    """
    mode, bars, source = resolve_session_exit_mode(session)
    if is_time_stop_mode(mode) and bars is None:
        # 硬校验（第 4 层，2026-12-24）：启动路径已在 validate_session_exit_mode
        # 处拒绝（400），这里再兜一次「绕过 API 直接改库」的脏配置——绝不静默
        # 装成「关风控 + 无时间止损」（signal）或「退化成 live」（hybrid）。
        raise ValueError(
            "会话退出模式=%s 缺少 time_stop_bars（最长持有交易日），拒绝装配："
            "signal 下止损/止盈/移动止损全关且无强制平仓、hybrid 会退化为 live。"
            "请填写最长持有交易日（正整数）后重试" % mode)
    for ctx in getattr(port, "strategies", ()):  # type: ignore[arg-type]
        srm = getattr(ctx, "strategy_risk", None)
        if srm is not None:
            srm.exit_mode = mode
            srm.time_stop_bars = bars
    return mode, bars, source


def normalize_signal_file_path(raw) -> Optional[str]:
    """外部信号文件路径规范化（接线降本）：去首尾空白 + 去掉 Windows「复制文件
    地址」带上的成对引号 + 展开 %VAR% / ~；空串 → None（不启用）。

    路径存在性不在这里校验——通达信可能尚未产生文件，引擎启动时会明确告警并
    持续轮询（见 LiveEngine 初始化 / ExternalSignalFileSource._read_complete_lines）。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    if not text:
        return None
    text = os.path.expandvars(os.path.expanduser(text))
    return text or None


#: 会话回测绑定三选一（0021 F1）：单记录 / 多组合运行组 / L2·L3 拼盘。
SESSION_BINDING_FIELDS = ("backtest_record_id", "backtest_run_group_id",
                          "pairing_plan_id")
_BINDING_TARGETS = {
    "backtest_record_id": (BacktestRecord, "回测记录"),
    "backtest_run_group_id": (BacktestRunGroup, "回测运行组"),
    "pairing_plan_id": (CapitalPairingPlan, "拼盘"),
}


def parse_session_binding(raw, field: str):
    """解析单个绑定字段：空 → None；非整数/非正数 → (None, 400 错误)。"""
    if raw is None or str(raw).strip() == "":
        return None, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, (400, "%s 必须为整数或 null" % field)
    if value <= 0:
        return None, (400, "%s 必须为正整数" % field)
    return value, None


def validate_session_binding(db: Session, values: dict):
    """三选一 + 引用存在性校验；返回 (ok, (status, message) | None)。

    ``values`` 为三个绑定字段的生效值（缺省视为 None）。软引用只校验存在性，
    不建 FK：被引用对象删除后会话仍可读取，仅提示基准缺失。
    """
    active = [f for f in SESSION_BINDING_FIELDS if values.get(f)]
    if len(active) > 1:
        return False, (400, "回测绑定三选一，不能同时设置：%s"
                       % " / ".join(active))
    for field in active:
        model, label = _BINDING_TARGETS[field]
        if db.query(model.id).filter(model.id == values[field]).first() is None:
            return False, (400, "%s不存在：%s" % (label, values[field]))
    return True, None


def effective_session_binding(session, patch: dict) -> dict:
    """合并 patch 与会话当前值，得到三个绑定字段的生效值。"""
    return {
        field: (patch[field] if field in patch
                else getattr(session, field, None))
        for field in SESSION_BINDING_FIELDS
    }


# ---------------------------------------------------------------------------
# F2：拼盘 → 实盘继承矩阵 / live_haircut（只读）
# ---------------------------------------------------------------------------

def _resolve_bound_pairing_plan(db: Session, session: LiveSession):
    """会话绑定 → 拼盘头。优先 pairing_plan_id，其次运行组的拼盘。"""
    plan_id = getattr(session, "pairing_plan_id", None)
    if plan_id:
        try:
            return db.get(CapitalPairingPlan, int(plan_id))
        except (TypeError, ValueError):
            return None
    group_id = getattr(session, "backtest_run_group_id", None)
    if group_id:
        try:
            group = db.get(BacktestRunGroup, int(group_id))
        except (TypeError, ValueError):
            return None
        if group is not None and group.pairing_plan_id:
            return db.get(CapitalPairingPlan, int(group.pairing_plan_id))
    return None


def _live_haircut_overrides() -> dict:
    """读 ``capital_pool.live_haircut``（可选）；缺失/非法 → 全默认。"""
    cfg = load_config()
    pool = cfg.get("capital_pool") if isinstance(cfg, dict) else None
    value = pool.get("live_haircut") if isinstance(pool, dict) else None
    return value if isinstance(value, dict) else {}


def _session_shadow_members(portfolios) -> List[dict]:
    """F3 会话级影子成员表：会话组合内的全部策略（去重，side=session）。

    仅用于「未绑定拼盘/运行组 + capital_shadow_enabled」入口；绑定入口仍
    按拼盘 binding_json 生成 lender/borrowers[%d]，两条路径互不覆盖。
    影子只读 total_value/cash，不参与任何交易决策。
    """
    members: List[dict] = []
    seen = set()
    for portfolio in portfolios or []:
        for ctx in (getattr(portfolio, "strategies", None) or []):
            try:
                sid = int(getattr(ctx, "strategy_id"))
            except (TypeError, ValueError):
                continue
            if sid in seen:
                continue
            seen.add(sid)
            members.append({
                "strategy_id": sid,
                "side": "session",
                "role": None,
                "max_order_amount": None,
            })
    return members


def capital_inheritance_report(db: Session, session: LiveSession) -> dict:
    """F2：按会话绑定生成只读继承报告（未绑定 → enabled=False）。

    - 拼盘/运行组缺失：``found=False`` + ``pairing_plan_missing`` 告警；
    - 策略缺失：逐项 ``strategy_missing`` 告警，不阻断读取；
    - 参数漂移与 live_haircut 明细原样返回，供 F3 影子与前端只读展示。
    """
    plan_binding_id = getattr(session, "pairing_plan_id", None)
    group_binding_id = getattr(session, "backtest_run_group_id", None)
    if not plan_binding_id and not group_binding_id:
        return {"enabled": False, "reason": "session_not_bound"}
    source = "pairing_plan" if plan_binding_id else "backtest_run_group"
    plan = _resolve_bound_pairing_plan(db, session)
    if plan is None:
        return {
            "enabled": True, "found": False,
            "version": capital_inheritance.INHERITANCE_VERSION,
            "source": source,
            "plan_id": plan_binding_id,
            "run_group_id": group_binding_id,
            "warnings": [{"code": "pairing_plan_missing"}],
        }
    snapshots = {}
    for sid in capital_inheritance.binding_strategy_ids(plan.binding_json):
        strategy = db.get(Strategy, sid)
        if strategy is not None:
            snapshots[sid] = binding_snapshot(strategy)
    report = capital_inheritance.build_report(
        plan.binding_json, snapshots,
        pairing_version=plan.pairing_version,
        overrides=_live_haircut_overrides(),
    )
    report.update({
        "source": source,
        "plan_id": plan.id,
        "plan_status": plan.status,
        "run_group_id": group_binding_id,
        "found": True,
    })
    return report


class SessionSignalFileConflict(ValueError):
    """预警文件独占冲突（API 层映射为 409，与编辑路径同口径）。

    只用于「同一 signal_file_path 已被 running/stopping 会话消费」这一种冲突，
    不影响 create_session 里其它配置类 ValueError（那些仍按原语义处理）。
    """


def signal_file_conflict_info(
    db: Session, signal_file_path: Optional[str], *,
    exclude_session_id: Optional[int] = None,
) -> Optional[dict]:
    """返回占用该预警文件的会话最小信息（``id/name/status``）；无冲突 → None。

    校验失败按「不冲突」处理（fail-open），与 :func:`check_signal_file_conflict`
    的历史行为一致：配置读不到/表未迁移时绝不阻断会话创建与启动。
    """
    if not signal_file_path:
        return None
    try:
        q = db.query(LiveSession).filter(
            LiveSession.signal_file_path == signal_file_path,
            LiveSession.status.in_(("running", "stopping")),
        )
        if exclude_session_id:
            q = q.filter(LiveSession.id != int(exclude_session_id))
        other = q.first()
    except Exception:  # noqa: BLE001 — 校验失败不阻断（fail-open，保持旧行为）
        logger.warning("预警文件独占校验失败（按不冲突处理）", exc_info=True)
        return None
    if other is None:
        return None
    return {"id": int(other.id), "name": getattr(other, "name", ""),
            "status": getattr(other, "status", "")}


def signal_file_conflict_message(signal_file_path: str, info: dict) -> str:
    """冲突文案（创建/编辑/启动三条路径逐字一致）。"""
    return (
        "预警文件独占：%s 已被会话 %d「%s」（%s）消费；同一文件被两个会话读取"
        "会重复下单，请先停止该会话，或显式二次确认「允许共享预警文件」"
        % (signal_file_path, info["id"], info["name"], info["status"]))


def check_signal_file_conflict(
    db: Session, signal_file_path: Optional[str], *,
    exclude_session_id: Optional[int] = None, allow_shared: bool = False,
) -> Optional[str]:
    """P1-5（2026-12-24）：同一预警文件不能被两个会话同时消费。

    判定口径：同一条（已规范化）``signal_file_path`` 已被 status ∈
    (running, stopping) 的其它会话消费 → 冲突（两个会话读同一文件会重复下单）。
    - ``allow_shared=True``：用户二次确认后放行，只落 WARNING（不阻断）；
    - 返回错误文案给调用方（创建/编辑会话 → 409；服务层 create_session →
      ``SessionSignalFileConflict``；启动会话 → 409 ``signal_file_exclusive``）；
    - 只是校验，不改任何消费/注入逻辑。
    """
    if not signal_file_path:
        return None
    info = signal_file_conflict_info(
        db, signal_file_path, exclude_session_id=exclude_session_id)
    if info is None:
        return None
    message = signal_file_conflict_message(signal_file_path, info)
    if allow_shared:
        logger.warning("[external-signal] %s（已二次确认放行）", message)
        return None
    logger.warning("[external-signal] %s", message)
    return message


def create_session(db: Session, data: dict, mode: str) -> dict:
    """创建 session。新会话默认 alert；老会话由迁移保持 auto。"""
    execution_mode = data.get("execution_mode") or "alert"
    # 外部信号注入（0011）：空串/纯空白 → None（不启用）；去引号 + 展开变量
    signal_file_path = normalize_signal_file_path(data.get("signal_file_path"))
    # P1-5：同一预警文件不能被两个会话同时消费（会重复下单）；二次确认可放行。
    conflict = check_signal_file_conflict(
        db, signal_file_path,
        allow_shared=bool(data.get("allow_shared_signal_file")))
    if conflict:
        # 专用异常：API 层映射为 409（与编辑路径同口径），不再漏成 500。
        raise SessionSignalFileConflict(conflict)
    advance_close_enabled, advance_close_time = normalize_advance_close(data)
    # G2：盘前参数会话级覆盖（非法值由 API 层 400；服务层只取合法键）
    pre_open_patch, _ = normalize_pre_open_overrides(data)
    # 退出模式（NULL=live）：非法值/缺天数由 API 层 400；服务层同口径兜底拒绝
    exit_patch, exit_error = normalize_session_exit_mode(data)
    if exit_error:
        raise ValueError(exit_error[1])
    # 资金基准（2026-11-16）：live_capital 语义 = 实盘资金基准（真实总资产口径）。
    # baseline_mode：total_asset=起账即用真实总资产（默认）/ manual=显式填写；
    # 兼容旧叫法 adopt_actual（统一映射到 total_asset），不出现两套口径。
    baseline_value = data.get("live_capital")
    if baseline_value is None and data.get("baseline_value") is not None:
        baseline_value = data.get("baseline_value")
    baseline_mode = str(data.get("baseline_mode") or "").strip()
    if baseline_mode == "adopt_actual":
        baseline_mode = "total_asset"
    if baseline_mode not in ("total_asset", "manual"):
        baseline_mode = "manual" if baseline_value is not None else "total_asset"
    # H2/F1 绑定（三选一）：单记录 / 多组合运行组 / 拼盘。软引用（不设 FK）：
    # 被引用对象被删不影响会话；非法值归一为 None，冲突组合直接拒绝
    # （API 层已先行 400 校验，这里是服务层兜底，不落非法绑定）。
    binding = {}
    for field in SESSION_BINDING_FIELDS:
        value, _ = parse_session_binding(data.get(field), field)
        binding[field] = value
    binding_ok, binding_error = validate_session_binding(db, binding)
    if not binding_ok:
        raise ValueError(binding_error[1])
    # A1 资金池模式（默认 off；非法值回退 off，API 层已做 400 校验；
    # 合法集合与引擎装配/会话编辑同源：cash_allocator.CAPITAL_POOL_MODES）
    pool_mode = str(data.get("capital_pool_mode") or "off").strip()
    if pool_mode not in CAPITAL_POOL_MODES:
        pool_mode = "off"
    pool_rebalance = bool(data.get("capital_pool_rebalance_enabled"))
    session = LiveSession(
        name=data["name"], mode=mode, status="stopped",
        engine=data.get("engine") or default_engine(),
        execution_mode=execution_mode,
        # A1 资金池：off 默认（分账不分池）；其余模式首 bar 按权重分配
        capital_pool_mode=pool_mode,
        capital_pool_rebalance_enabled=pool_rebalance,
        # G1 资金强制（默认关；开启需已绑定拼盘，否则引擎侧无借据配置）
        capital_enforce_enabled=bool(data.get("capital_enforce_enabled")),
        # F3 资金影子会话级开关（默认关；仅在未绑定拼盘/运行组时生效）
        capital_shadow_enabled=bool(data.get("capital_shadow_enabled")),
        # G4 现金出口分级模式（默认 OFF；仅台账放行级别）
        cash_outlet_mode=(
            str(data.get("cash_outlet_mode") or "OFF").upper()
            if str(data.get("cash_outlet_mode") or "OFF").upper()
            in ("OFF", "P1", "P2", "P3") else "OFF"),
        live_capital=baseline_value,
        baseline_mode=baseline_mode,
        baseline_value=baseline_value,
        baseline_set_at=(datetime.now() if baseline_value is not None else None),
        baseline_version=0,
        adopt_inherited_positions=bool(data.get("adopt_inherited_positions", True)),
        # 外部信号注入（0011）：None=不启用；非空=通达信条件预警输出文件路径
        signal_file_path=signal_file_path,
        # P1-5（2026-12-25）：预警文件共享的二次确认落库（NULL=未确认，默认）。
        # 让共享会话重启/开机自启不必再被 409 拒（启动时读本列，仍落 WARNING）。
        allow_shared_signal_file=(
            True if data.get("allow_shared_signal_file") else None),
        # 14:50 提前收盘价（仅 1d）：默认关 + 14:51
        advance_close_enabled=advance_close_enabled,
        advance_close_time=advance_close_time,
        # 错周期 bar 风控（三态）：NULL=未显式设置（按子策略周期自动推导），
        # 0/1=会话显式覆盖
        intraday_mismatched_risk_enabled=normalize_mismatched_risk(
            data.get("intraday_mismatched_risk_enabled")),
        # E1：执行前重判门控（默认关）
        gate_recheck_on_execute=bool(data.get("gate_recheck_on_execute")),
        # 随系统一起启动（默认关：与升级前一致，需用户手动启动）
        autostart=bool(data.get("autostart")),
        # 会话级退出模式（NULL=live；与回测四模式同口径）
        exit_mode=exit_patch.get("exit_mode"),
        time_stop_bars=exit_patch.get("time_stop_bars"),
        # G2：盘前参数会话级覆盖（NULL=跟随全局）
        pre_open_auction_enabled=pre_open_patch.get(
            "pre_open_auction_enabled"),
        pre_open_auction_end_time=pre_open_patch.get(
            "pre_open_auction_end_time"),
        pre_open_auction_price_bias_pct=pre_open_patch.get(
            "pre_open_auction_price_bias_pct"),
        # 卖出范围：创建时把全局值固化为本会话初始档位（默认 platform_only=关闭）。
        # 之后全局配置变化不影响本会话，会话内切换也不反向改写全局。
        sell_scope=live_sell_scope(),
        backtest_record_id=binding["backtest_record_id"],
        backtest_run_group_id=binding["backtest_run_group_id"],
        pairing_plan_id=binding["pairing_plan_id"],
    )
    db.add(session)
    db.flush()
    for pid in data.get("portfolio_ids", []):
        link = LiveSessionPortfolio(session_id=session.id, portfolio_strategy_id=pid)
        db.add(link)
    db.commit()
    # A1 软校验（不阻断）：目标引擎已被其它 running/stopping 会话占用时提示
    # 「启动前需先停止」，避免用户建完才发现启动 409。
    _exit_mode, _exit_bars, _exit_source = resolve_session_exit_mode(session)
    return {"id": session.id, "status": session.status,
            "engine": session_engine(session),
            "execution_mode": session.execution_mode,
            "backtest_record_id": binding["backtest_record_id"],
            "backtest_run_group_id": binding["backtest_run_group_id"],
            "pairing_plan_id": binding["pairing_plan_id"],
            "capital_pool_mode": pool_mode,
            "capital_pool_rebalance_enabled": pool_rebalance,
            "capital_enforce_enabled": bool(
                session.capital_enforce_enabled),
            # F3 资金影子会话级开关（默认关；下次启动生效）
            "capital_shadow_enabled": bool(
                getattr(session, "capital_shadow_enabled", False)),
            # G4 现金出口分级模式（OFF/P1/P2/P3；只影响台账放行级别）
            "cash_outlet_mode": getattr(
                session, "cash_outlet_mode", None) or "OFF",
            "gate_recheck_on_execute": bool(
                session.gate_recheck_on_execute),
            # 退出模式（原始值 + 生效值/来源，NULL=live）
            "exit_mode": session.exit_mode,
            "time_stop_bars": session.time_stop_bars,
            "exit_mode_effective": _exit_mode,
            "time_stop_bars_effective": _exit_bars,
            "exit_mode_source": _exit_source,
            # G2：盘前参数（原始三态 + 生效值）
            "pre_open_auction_enabled": session.pre_open_auction_enabled,
            "pre_open_auction_end_time": session.pre_open_auction_end_time,
            "pre_open_auction_price_bias_pct": (
                None if session.pre_open_auction_price_bias_pct is None
                else float(session.pre_open_auction_price_bias_pct)),
            "pre_open_auction_effective": pre_open_auction_effective(session),
            "sell_scope": resolve_session_sell_scope(session),
            "warnings": _engine_occupancy_warnings(db, session)}


def get_session(db: Session, session_id: int, engine: Optional[LiveEngine] = None) -> Optional[dict]:
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    portfolios = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    # ③ 外部现金流累计净流入（一次查询，供各组合展示）
    net_map = cash_flow_net_inflow(db, session_id)
    # 逐 1m 错周期风控：生效值 + 来源（NULL=未设置→关闭；分钟周期仅作界面建议）
    _minute_periods = _minute_strategy_periods(db, session_id)
    _mismatch_effective, _mismatch_source = resolve_mismatched_risk(session)
    _exit_mode, _exit_bars, _exit_source = resolve_session_exit_mode(session)
    data = {
        "id": session.id,
        "name": session.name,
        "mode": session.mode,
        "engine": session_engine(session),
        "execution_mode": session.execution_mode,
        # 会话级实盘资金基准：None=各组合用自身 initial_capital
        "live_capital": session.live_capital,
        "baseline_mode": getattr(session, "baseline_mode", None),
        "baseline_value": (
            float(session.baseline_value)
            if getattr(session, "baseline_value", None) is not None else None),
        "baseline_version": int(getattr(session, "baseline_version", 0) or 0),
        "baseline_set_at": getattr(session, "baseline_set_at", None),
        # 资金基准来源与生效值（2026-12-01）：source=live_capital 填写值 /
        # initial_capital 回落；fallback=True 时前端红字提示，引擎每日落一条
        # decision 事件，避免「按组合初始资金执行」只在日志里。
        "capital_baseline": capital_baseline_status(
            db, session_id, session_row=session, links=portfolios),
        "adopt_inherited_positions": bool(
            getattr(session, "adopt_inherited_positions", True)),
        # H2 参数绑定（A7）：绑定的回测记录 + 当前参数与快照差异（None=未绑定）
        "backtest_record_id": getattr(session, "backtest_record_id", None),
        "backtest_run_group_id": getattr(
            session, "backtest_run_group_id", None),
        "pairing_plan_id": getattr(session, "pairing_plan_id", None),
        "params_drift": compute_params_drift(db, session),
        # F2：绑定拼盘/运行组时的只读继承矩阵与 live_haircut（未绑定 enabled=False）
        "capital_inheritance": capital_inheritance_report(db, session),
        # 外部信号注入（0011）：None=不启用
        "signal_file_path": session.signal_file_path,
        # A1 资金池模式与日再平衡开关（默认 off/false）
        "capital_pool_mode": getattr(session, "capital_pool_mode", None) or "off",
        "capital_pool_rebalance_enabled": bool(
            getattr(session, "capital_pool_rebalance_enabled", False)),
        # G1 资金强制会话级 kill switch（默认关；关闭即释放借据）
        "capital_enforce_enabled": bool(
            getattr(session, "capital_enforce_enabled", False)),
        # F3 资金影子会话级开关（默认关；下次启动生效）
        "capital_shadow_enabled": bool(
            getattr(session, "capital_shadow_enabled", False)),
        # G4 现金出口分级模式（OFF/P1/P2/P3）
        "cash_outlet_mode": getattr(session, "cash_outlet_mode", None) or "OFF",
        # B2 主备通道（默认 NULL / 0）
        "backup_engine": getattr(session, "backup_engine", None),
        "failover_enabled": bool(getattr(session, "failover_enabled", False)),
        # H2：待补发拆单剩余笔数
        "split_remainder_count": int(
            db.query(func.count(LiveSessionPendingChange.id))
            .filter(
                LiveSessionPendingChange.live_session_id == session_id,
                LiveSessionPendingChange.field == "split_remainder",
                LiveSessionPendingChange.status == "pending",
            )
            .scalar() or 0),
        # 14:50 提前收盘价（仅 1d）
        "advance_close_enabled": bool(session.advance_close_enabled),
        "advance_close_time": session.advance_close_time or "14:51",
        "advance_close_done_date": session.advance_close_done_date,
        # 14:50 提前轮「影子对照」只读聚合（当日 + 历史按日；只记录表，零交易影响）。
        # 开关关闭/表为空/查询失败 → days 为空、today=None（前端隐藏该块）。
        "advance_close_shadow": advance_close_shadow_report(db, session_id),
        # 错周期 bar 风控（三态原始值：None=未显式设置，true/false=会话覆盖）
        "intraday_mismatched_risk_enabled":
            session.intraday_mismatched_risk_enabled,
        # 生效值与来源：NULL=未显式设置→关闭（explicit / unset；纯用户控制）
        "intraday_mismatched_risk_effective": _mismatch_effective,
        "intraday_mismatched_risk_source": _mismatch_source,
        "minute_strategy_periods": _minute_periods,
        # E1：执行前重判门控（默认关）
        "gate_recheck_on_execute": bool(
            getattr(session, "gate_recheck_on_execute", False)),
        # 会话级退出模式（原始值 + 生效值/来源；NULL=live 保证存量不变）
        "exit_mode": getattr(session, "exit_mode", None),
        "time_stop_bars": getattr(session, "time_stop_bars", None),
        "exit_mode_effective": _exit_mode,
        "time_stop_bars_effective": _exit_bars,
        "exit_mode_source": _exit_source,
        # G2：盘前参数会话级覆盖（原始三态）+ 生效值（含来源）
        "pre_open_auction_enabled": getattr(
            session, "pre_open_auction_enabled", None),
        "pre_open_auction_end_time": getattr(
            session, "pre_open_auction_end_time", None),
        "pre_open_auction_price_bias_pct": (
            None if getattr(session, "pre_open_auction_price_bias_pct", None)
            is None else float(session.pre_open_auction_price_bias_pct)),
        "pre_open_auction_effective": pre_open_auction_effective(session),
        # 卖出范围（存量/外部仓是否代卖）：会话级优先，NULL/非法回退全局。
        "sell_scope": resolve_session_sell_scope(session),
        "sell_scope_source": (
            "session"
            if str(getattr(session, "sell_scope", None) or "").strip()
            in SELL_SCOPE_VALUES else "global"),
        "sell_scope_global": live_sell_scope(),
        # 随系统一起启动（默认 false=保持现状，需手动启动）
        "autostart": bool(getattr(session, "autostart", False)),
        "status": session.status,
        "started_at": session.started_at,
        "stopped_at": session.stopped_at,
        "portfolio_ids": sorted(p.portfolio_strategy_id for p in portfolios),
        "backtest_record_id": getattr(session, "backtest_record_id", None),
        "portfolios": [
            {
                "portfolio_id": p.portfolio_strategy_id,
                "status": p.status,
                # ③ 外部现金流累计净流入（>0 净入金）：净值/回撤按剔除该值计算
                "net_inflow": str(
                    net_map.get(p.portfolio_strategy_id, Decimal("0"))),
            }
            for p in portfolios
        ],
    }
    # XB-3：外部信号显式绑定（来源=外部文件的公式 × 专用子策略）。未配置绑定的
    # 会话不出现本组字段，行为与改动前逐字一致；有绑定时标注「无回测基准」。
    _ext_bindings = session_external_bindings(db, session_id)
    if _ext_bindings:
        _has_baseline = any(
            getattr(session, f, None)
            for f in ("backtest_record_id", "backtest_run_group_id",
                      "pairing_plan_id"))
        data["external_signal"] = {
            "source": SOURCE_EXTERNAL_FILE,
            "enabled": bool(session.signal_file_path),
            "signal_file_path": session.signal_file_path,
            "bindings": _ext_bindings,
            "has_backtest_baseline": bool(_has_baseline),
            "note": (NO_BACKTEST_BASELINE_NOTE if not _has_baseline else
                     "信号源=外部文件（回测基准仅作对照；外部公式未参与回测）"),
        }
    # G7（0011 §5.11）：桥状态并入 session API。运行中取引擎实时态：
    # bridge_online 为引擎内存最近已知心跳态（不新发 /ping，避免页面请求被慢桥阻塞），
    # pending_orders 在途单计数，last_backfill_time 最近一次成交回报回填时点；未运行返回空值。
    # I-7（audit）：reconcile_mismatches = 引擎内存最近一次对账差异摘要（未运行 []）。
    if engine is not None:
        # 引擎在册：与 /sessions 列表（s.id in engines）和 /sessions/{id}/channel-health
        # 同源（均取运行时引擎注册表），会话在跑时该字段必为 true。
        data["engine_running"] = True
        data["bridge_online"] = _live_bridge_online(engine)
        data["pending_orders"] = engine.pending_orders_count
        data["last_backfill_time"] = (
            engine.last_backfill_time.strftime("%Y-%m-%d %H:%M:%S")
            if engine.last_backfill_time is not None else None
        )
        data["reconcile_mismatches"] = list(engine.reconcile_mismatches)
        # 外部信号链路运行态（接线判据：enabled/path_exists/formula_names +
        # 消费计数/游标时间；未启用 {"enabled": False}）
        try:
            data["signal_source"] = engine.external_signal_status()
        except Exception:  # noqa: BLE001 — 观测字段异常不影响会话详情
            data["signal_source"] = None
        # 交易日历来源/退化状态（"是否在用退化日历"必须可见；未加载年份为空）
        cal = getattr(engine, "_calendar", None)
        data["trading_calendar"] = (
            cal.status() if cal is not None and hasattr(cal, "status") else None)
        # 原生分钟数据源（开关 live.native_minute.enabled）：最后前进时刻 /
        # 滞后秒数 / 是否已回落快照合成；未启用或未运行 {"enabled": False}。
        data["minute_source"] = _native_minute_status(engine)
        # 内置 7709 分钟下载器运行态（alive/stalled/轮次/监督重建次数/下载池）。
        # fallback 嵌在同一条里，前端 MinuteObservability 无需新增 props。
        _md = _minute_download_status(session_id)
        _md["fallback"] = _minute_fallback_status(engine)
        data["minute_download"] = _md
        # 优先读层：覆盖缺口（不在下载池、只能走原生/快照）+ 生效层级计数。
        _layers = _minute_store_layers(engine)
        data["minute_coverage"] = (_layers or {}).get("coverage") \
            if _layers else None
        data["minute_route"] = (_layers or {}).get("routes") \
            if _layers else None
    else:
        data["engine_running"] = False
        data["bridge_online"] = None
        data["pending_orders"] = 0
        data["last_backfill_time"] = None
        data["reconcile_mismatches"] = []
        data["minute_source"] = {"enabled": False}
        _md = _minute_download_status(session_id)
        _md["fallback"] = _minute_fallback_status(engine)
        data["minute_download"] = _md
        data["minute_coverage"] = None
        data["minute_route"] = None
        data["signal_source"] = (
            {"enabled": False, "path": session.signal_file_path,
             "note": "会话未运行：信号链路状态需启动后可见"}
            if session.signal_file_path else {"enabled": False})
        data["trading_calendar"] = None
    # 账户全貌对齐：最新真实账户快照（总资产/可用资金/市值/持仓明细）。
    # 运行中优先取引擎内存最近一次快照组装（与采集同源），否则查表最近一行。
    data["account_snapshot"] = _latest_account_snapshot(db, session_id, engine)
    # ⑥ 真实账户总资产 vs 虚拟净值：运行中由引擎在账户采集时比对（偏差 >20%
    # 每会话告警一次）；未运行无法重算虚拟净值，只回真实侧最后快照。
    check = getattr(engine, "_latest_equity_check", None) if engine is not None else None
    if check is None:
        snap_total = (data.get("account_snapshot") or {}).get("total_asset")
        check = {
            "real_total": None if snap_total is None else dec_str(snap_total),
            "out_of_pool_value": None,
            "expected_total": None,
            "virtual_total": None,
            "deviation_pct": None,
            "computed_at": None,
            "note": "会话未运行：虚拟净值需启动后计算",
        }
    data["equity_check"] = check
    # 序列化兜底：任何路径混进来的 inf/-inf/nan 在这里归一为 None，
    # 保证 GET /api/live/sessions/{id} 不会因一个脏字段整接口 500。
    return _json_safe(data)


# ---------------------------------------------------------------------------
# B1 + A4：会话配置编辑（未运行全量可改；运行中入待生效队列，下次启动生效）
# ---------------------------------------------------------------------------
#: PUT /sessions/{id} 允许编辑的字段（白名单，未知字段忽略）。
SESSION_EDIT_FIELDS = (
    "name", "engine", "backup_engine", "failover_enabled",
    "execution_mode", "signal_file_path",
    "advance_close_enabled", "advance_close_time",
    "intraday_mismatched_risk_enabled", "capital_pool_mode",
    "capital_pool_rebalance_enabled", "portfolio_ids",
    "capital_enforce_enabled",
    # F3 资金影子会话级开关（默认关；下次启动生效，仅未绑定拼盘时起作用）
    "capital_shadow_enabled",
    # G4 现金出口分级模式：运行中即时生效（只影响台账放行级别）
    "cash_outlet_mode",
    "gate_recheck_on_execute",
    # 会话级退出模式（运行中入 D3 pending，下次启动生效；NULL=live）
    "exit_mode", "time_stop_bars",
    # 理论 vs 实盘面板的回测基准绑定（纯观测字段，不影响交易语义）
    "backtest_record_id", "backtest_run_group_id", "pairing_plan_id",
    # G2：盘前参数会话级覆盖（NULL=跟随全局）
    "pre_open_auction_enabled", "pre_open_auction_end_time",
    "pre_open_auction_price_bias_pct",
    # 随系统一起启动（只影响启动时机，运行中改也不影响当前引擎）
    "autostart",
    # P1-5：预警文件共享二次确认落库（NULL=未确认）。运行中改入待生效队列
    # （下一次启动才读），不改变当前引擎的任何消费语义。
    "allow_shared_signal_file",
)
#: 运行中立即生效的字段（纯展示/观测，不影响已加载的交易配置）。
#: G1 例外：capital_enforce_enabled 是安全开关，运行中必须即时生效（关闭即释放
#: 借据并回到原资金口径），因此列入立即生效。
SESSION_IMMEDIATE_FIELDS = frozenset({
    "name", *SESSION_BINDING_FIELDS, "capital_enforce_enabled",
    "cash_outlet_mode", "autostart"})
#: 运行中只能「下次启动生效」的字段。
SESSION_NEXT_START_FIELDS = frozenset(SESSION_EDIT_FIELDS) - SESSION_IMMEDIATE_FIELDS


def _sync_session_portfolios(db: Session, session_id: int, pids: List[int]) -> None:
    """A4：把会话的组合关联同步为目标集合（保留会话与历史成交，只增删关联行）。"""
    wanted = set(pids)
    rows = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    existing = {row.portfolio_strategy_id: row for row in rows}
    for pid in sorted(wanted - set(existing)):
        db.add(LiveSessionPortfolio(
            session_id=session_id, portfolio_strategy_id=pid))
    for pid, row in existing.items():
        if pid not in wanted:
            db.delete(row)


def _apply_session_field(db: Session, session: LiveSession, field: str, value) -> None:
    """写入单个会话字段（portfolio_ids 同步关联表）；调用方保证 field 已白名单。"""
    if field == "portfolio_ids":
        _sync_session_portfolios(db, session.id, [int(p) for p in value])
        return
    setattr(session, field, value)


def _normalize_session_patch(db: Session, data: dict,
                             current_engine: Optional[str] = None,
                             session: Optional[LiveSession] = None):
    """校验并归一 PUT body；返回 (patch, (status, message) | None)。"""
    patch: dict = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return None, (400, "会话名称不能为空")
        patch["name"] = name
    if "engine" in data:
        engine = str(data.get("engine") or "").strip()
        if engine not in ENGINES_META:
            return None, (400, "engine 非法，仅支持 %s" % " / ".join(ENGINES_META))
        patch["engine"] = engine
    if "backup_engine" in data:
        raw = data.get("backup_engine")
        if raw is None or str(raw).strip() == "":
            patch["backup_engine"] = None
        else:
            backup = str(raw).strip()
            if backup not in ENGINES_META:
                return None, (400, "backup_engine 非法，仅支持 %s"
                              % " / ".join(ENGINES_META))
            if backup == patch.get("engine", current_engine):
                return None, (400, "备用引擎不能与主引擎相同")
            patch["backup_engine"] = backup
    if "failover_enabled" in data:
        patch["failover_enabled"] = bool(data.get("failover_enabled"))
    if "execution_mode" in data:
        execution_mode = str(data.get("execution_mode") or "").strip()
        if execution_mode not in ("alert", "auto", "manual", "shadow"):
            return None, (400, "execution_mode 非法，仅支持 alert / auto / manual / shadow")
        patch["execution_mode"] = execution_mode
    if "signal_file_path" in data:
        patch["signal_file_path"] = normalize_signal_file_path(
            data.get("signal_file_path"))
    if "advance_close_enabled" in data:
        patch["advance_close_enabled"] = bool(data.get("advance_close_enabled"))
    if "advance_close_time" in data:
        raw = str(data.get("advance_close_time") or "14:51").strip()
        try:
            hh, mm = raw.split(":")
            minutes = int(hh) * 60 + int(mm)
        except (TypeError, ValueError):
            return None, (400, "advance_close_time 须为 HH:MM 格式")
        if not (14 * 60 + 51 <= minutes <= 14 * 60 + 55):
            return None, (400, "advance_close_time 仅支持 14:51–14:55")
        patch["advance_close_time"] = raw
    if "intraday_mismatched_risk_enabled" in data:
        raw = data.get("intraday_mismatched_risk_enabled")
        if raw is None:
            patch["intraday_mismatched_risk_enabled"] = None
        elif isinstance(raw, bool):
            patch["intraday_mismatched_risk_enabled"] = raw
        elif isinstance(raw, int) and raw in (0, 1):
            patch["intraday_mismatched_risk_enabled"] = bool(raw)
        else:
            return None, (
                400, "intraday_mismatched_risk_enabled 仅支持 null / true / false")
    if "pre_open_auction_enabled" in data or \
            "pre_open_auction_end_time" in data or \
            "pre_open_auction_price_bias_pct" in data:
        pre_open_patch, pre_open_error = normalize_pre_open_overrides(data)
        if pre_open_error:
            return None, pre_open_error
        patch.update(pre_open_patch)
    if "capital_pool_mode" in data:
        mode = str(data.get("capital_pool_mode") or "off").strip()
        if mode not in CAPITAL_POOL_MODES:
            return None, (400, "capital_pool_mode 非法，仅支持 off/equal/risk_budget/priority")
        patch["capital_pool_mode"] = mode
    if "capital_pool_rebalance_enabled" in data:
        patch["capital_pool_rebalance_enabled"] = bool(
            data.get("capital_pool_rebalance_enabled"))
    if "capital_enforce_enabled" in data:
        # G1 kill switch：运行中也立即生效（关闭即释放借据、回到原口径）
        patch["capital_enforce_enabled"] = bool(
            data.get("capital_enforce_enabled"))
    if "capital_shadow_enabled" in data:
        # F3：影子为构建期配置，只下次启动生效（运行中改不重建引擎）
        patch["capital_shadow_enabled"] = bool(
            data.get("capital_shadow_enabled"))
    if "cash_outlet_mode" in data:
        # G4：只允许 OFF/P1/P2/P3；非法值回落 OFF
        mode = str(data.get("cash_outlet_mode") or "OFF").upper()
        patch["cash_outlet_mode"] = (
            mode if mode in ("OFF", "P1", "P2", "P3") else "OFF")
    if "gate_recheck_on_execute" in data:
        patch["gate_recheck_on_execute"] = bool(
            data.get("gate_recheck_on_execute"))
    if "exit_mode" in data or "time_stop_bars" in data:
        # 合并会话现值做跨字段校验：只改其中一个也不能把 signal/hybrid 的天数清空
        exit_patch, exit_error = normalize_session_exit_mode(
            data,
            current_mode=getattr(session, "exit_mode", None),
            current_bars=getattr(session, "time_stop_bars", None))
        if exit_error:
            return None, exit_error
        patch.update(exit_patch)
    if "autostart" in data:
        # 随系统一起启动：只影响后端启动时的自动拉起，不改交易语义
        patch["autostart"] = bool(data.get("autostart"))
    if "allow_shared_signal_file" in data:
        # P1-5：共享预警文件的二次确认落库——确认才写 True，取消确认写回 NULL
        # （列语义：NULL/False = 不允许共享，启动时仍 409）。
        patch["allow_shared_signal_file"] = (
            True if data.get("allow_shared_signal_file") else None)
    # F1 绑定三选一：单记录 / 运行组 / 拼盘（可空=解除绑定）。合并会话当前值
    # 后校验，避免「只改其中一个」绕过互斥。
    binding_patch: dict = {}
    for field in SESSION_BINDING_FIELDS:
        if field not in data:
            continue
        value, error = parse_session_binding(data.get(field), field)
        if error:
            return None, error
        patch[field] = value
        binding_patch[field] = value
    if binding_patch and session is not None:
        binding_ok, binding_error = validate_session_binding(
            db, effective_session_binding(session, binding_patch))
        if not binding_ok:
            return None, binding_error
    if "portfolio_ids" in data:
        pids = data.get("portfolio_ids")
        if not isinstance(pids, list):
            return None, (400, "portfolio_ids 必须为数组")
        try:
            pids = [int(p) for p in pids]
        except (TypeError, ValueError):
            return None, (400, "portfolio_ids 只能包含整数组合 id")
        if len(set(pids)) != len(pids):
            return None, (400, "portfolio_ids 存在重复项")
        if pids:
            existing = {
                row.id for row in
                db.query(PortfolioStrategy.id)
                .filter(PortfolioStrategy.id.in_(pids)).all()
            }
            missing = [str(p) for p in pids if p not in existing]
            if missing:
                return None, (400, "组合不存在：%s" % "、".join(missing))
        patch["portfolio_ids"] = pids
    if not patch:
        return None, (400, "没有可更新的字段（支持：%s）"
                      % " / ".join(SESSION_EDIT_FIELDS))
    return patch, None


def _enqueue_session_pending(db: Session, session: LiveSession,
                             field: str, value) -> LiveSessionPendingChange:
    """运行中会话的字段变更入待生效队列（同会话同字段只保留一条 pending）。"""
    row = (
        db.query(LiveSessionPendingChange)
        .filter(LiveSessionPendingChange.live_session_id == session.id,
                LiveSessionPendingChange.portfolio_strategy_id.is_(None),
                LiveSessionPendingChange.field == field,
                LiveSessionPendingChange.status == "pending")
        .first()
    )
    if row is None:
        row = LiveSessionPendingChange(
            live_session_id=session.id, portfolio_strategy_id=None,
            strategy_id=None, field=field)
        db.add(row)
    old_value = getattr(session, field, None)
    row.old_value = json.dumps(old_value, ensure_ascii=False, default=str)
    row.new_value = json.dumps(value, ensure_ascii=False)
    row.note = "会话配置编辑（下次启动生效）"
    row.status = "pending"
    row.applied_at = None
    return row


def update_session(db: Session, session_id: int, data: dict,
                   engines: Dict[int, LiveEngine]):
    """B1 + A4：编辑会话配置。

    - 未运行：全部字段立即写库（组合增删同步关联表，保留会话与历史成交）；
    - 运行中：`name` / `backtest_record_id` 立即生效，其余字段入 D3 待生效队列。
    返回 (ok, data_or_(status, message))。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    patch, error = _normalize_session_patch(
        db, data, session_engine(session), session)
    if error:
        return False, error
    # P1-5：同一预警文件不能被两个会话同时消费（会重复下单）。
    if "signal_file_path" in patch:
        conflict = check_signal_file_conflict(
            db, patch.get("signal_file_path"), exclude_session_id=session_id,
            allow_shared=bool(data.get("allow_shared_signal_file")))
        if conflict:
            return False, (409, conflict)
    running = (session_id in engines
               or session.status in ("running", "stopping"))
    applied: List[str] = []
    pending: List[str] = []
    for field, value in patch.items():
        if running and field not in SESSION_IMMEDIATE_FIELDS:
            _enqueue_session_pending(db, session, field, value)
            pending.append(field)
        else:
            _apply_session_field(db, session, field, value)
            applied.append(field)
    db.commit()
    # G1：kill switch 即时同步运行中的引擎（不必等 30s 节流刷新）
    if "capital_enforce_enabled" in applied:
        eng = engines.get(session_id)
        if eng is not None and hasattr(eng, "set_capital_enforce_enabled"):
            try:
                eng.set_capital_enforce_enabled(
                    bool(session.capital_enforce_enabled))
            except Exception:  # noqa: BLE001 — 内存同步失败由 30s 刷新兜底
                logger.warning(
                    "capital enforce sync to engine failed (session %s)",
                    session_id, exc_info=True)
    # G4：现金出口分级模式即时同步（只影响台账放行级别）
    if "cash_outlet_mode" in applied:
        eng = engines.get(session_id)
        if eng is not None and hasattr(eng, "set_cash_outlet_mode"):
            try:
                eng.set_cash_outlet_mode(session.cash_outlet_mode)
            except Exception:  # noqa: BLE001 — 内存同步失败由 30s 刷新兜底
                logger.warning(
                    "cash outlet mode sync to engine failed (session %s)",
                    session_id, exc_info=True)
    result = get_session(db, session_id, engines.get(session_id))
    return True, {
        "session": result,
        "applied": applied,
        "pending": pending,
        "effective_at": "next_start" if pending else "now",
        "message": ("会话运行中：%s 已加入待生效队列，下次启动生效"
                    % "、".join(pending)) if pending else "已立即生效",
    }


# ---------------------------------------------------------------------------
# B2：主备通道健康探活 + 人工确认切换
# ---------------------------------------------------------------------------

def _channel_health_one(engine_key: Optional[str],
                        engines: Optional[Dict[int, LiveEngine]],
                        probe_deadline: Optional[float] = None,
                        mode: Optional[str] = None) -> Optional[dict]:
    if not engine_key:
        return None
    kwargs = {"engine_key": engine_key, "engines": engines,
              "probe_deadline": probe_deadline}
    if str(mode or "").strip().lower() == "live":
        kwargs["mode"] = mode
    data = channel_status(**kwargs)
    out = {
        "engine": engine_key,
        "label": data.get("label") or ENGINES_META.get(engine_key, (None, engine_key))[1],
        "online": data.get("online"),
        "online_source": data.get("online_source"),
        "engine_running": bool(data.get("engine_running")),
        "configured": bool(data.get("configured")),
        "detail": data.get("detail") or "",
        "stale": bool(data.get("stale")),
        "checked_at": data.get("checked_at"),
        # 探活预算/超时降级（"探活超时，沿用上次结果"），空串=本次探活正常。
        "probe_note": data.get("probe_note") or "",
        "probe_degraded": bool(data.get("probe_degraded")),
    }
    # 同花顺：透传验证码 OCR 就绪状态与最近一次识别失败（其它通道无此字段）
    for field in ("ocr_ready", "ocr_backends", "ocr_last_error"):
        if field in data:
            out[field] = data.get(field)
    return out


def session_channel_health(db: Session, session_id: int,
                           engines: Optional[Dict[int, LiveEngine]] = None,
                           probe_deadline: Optional[float] = None):
    """B2：主/备通道健康探活（只读，不新建轮询）。

    - 主通道：会话生效引擎；运行中优先读引擎内存在线态，未运行真实探活；
    - 备用通道：未配置返回 None；配置后同样真实探活（tdx/ths 看窗口，
      iquant/goldminer 探 HTTP 桥）；
    - ``probe_deadline``：本轮探活的时间预算（单调时钟时点），超时沿用上次
      已知状态并标注 ``probe_note``，不阻塞调用方。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    primary = session_engine(session)
    backup = getattr(session, "backup_engine", None)
    mode = getattr(session, "mode", None)
    return {
        "session_id": session_id,
        "primary": _channel_health_one(primary, engines, probe_deadline,
                                       mode=mode),
        "backup": _channel_health_one(backup, engines, probe_deadline,
                                      mode=mode),
        "failover_enabled": bool(getattr(session, "failover_enabled", False)),
        "advice": ("主通道离线时可一键切换备用通道；运行中切换于下次启动生效"
                   if backup else "未配置备用通道（编辑会话可设置）"),
    }


def session_data_health(db: Session, session_id: int,
                        engines: Optional[Dict[int, LiveEngine]] = None,
                        auto_fill: bool = True,
                        now: Optional[datetime] = None,
                        max_codes: Optional[int] = None,
                        time_budget_seconds: Optional[float] = None,
                        quote_timeout_seconds: Optional[float] = None):
    """F2：会话数据体检 + 非盘中自动补齐（只读，不改交易语义）。

    - 运行中：用引擎 dispatcher/日历（与实盘同一通道口径）；
    - 未运行/已停止：与健康总览同一判据，直接返回 ``not_running``，不构造
      dispatcher、不连离线桥取数（避免直连 stopped 会话反复取价超时）；
    - 周期取会话内策略实际使用的 period（至少 1d），代码取组合股票池并集。

    **必须有预算**：默认 ``max_codes=30`` / ``time_budget_seconds=2s``，超预算置
    ``health.truncated=True``、``healthy=False`` 并提前收尾，绝不扫全池（掘金桥
    单只 /quote 18–26s，全池会跑成小时级且调用方同步线程无法取消）。

    **去重做在服务层**（本函数，而不是路由）：以 ``session_id`` 为键记录「在跑」
    标记，并发请求直接返回 ``in_progress=True``；成功后结果缓存 30s，窗口内的
    重复刷新直接复用。这样无论健康总览、数据体检路由还是其它调用方，都不会各自
    起一个不可取消的同步线程。

    **不做批量/并发取价**：``HttpBridgeDispatcher.query_quote`` 是单标的口径，
    掘金/ QMT 桥内部又各自持全局锁串行执行，并发只会把请求排到同一把锁后面、
    抬高 p99 并触发桥的 backlog 拒绝；真正批量需要改桥侧接口（一次多标的），
    属独立改造，本期先用「限只数 + 时间预算 + 结果缓存」止血。
    """
    if max_codes is None:
        max_codes = _DATA_HEALTH_MAX_CODES
    if time_budget_seconds is None:
        time_budget_seconds = _DATA_HEALTH_TIME_BUDGET_SECONDS
    sid = int(session_id)
    cache_key = (sid, bool(auto_fill))
    started = time.monotonic()
    with _HEALTH_DEDUP_LOCK:
        cached = _HEALTH_CACHE.get(cache_key)
        if cached is not None and started - cached[0] <= _DATA_HEALTH_CACHE_TTL_SECONDS:
            payload = json.loads(json.dumps(cached[1]))
            payload["cached"] = True
            payload["cached_age_seconds"] = round(started - cached[0], 1)
            return payload
        inflight_since = _HEALTH_INFLIGHT.get(sid)
        if (inflight_since is not None
                and started - inflight_since <= _DATA_HEALTH_INFLIGHT_STALE_SECONDS):
            logger.info(
                "数据体检去重：会话 %s 已有体检在执行（%.1fs），本次返回进行中",
                sid, started - inflight_since)
            return {
                "session_id": sid, "available": False, "in_progress": True,
                "reason": "同一会话已有数据体检在执行，请稍后刷新",
                "inflight_seconds": round(started - inflight_since, 1),
            }
        _HEALTH_INFLIGHT[sid] = started
    try:
        payload = _collect_session_data_health(
            db, sid, engines, auto_fill, now, max_codes, time_budget_seconds,
            quote_timeout_seconds)
    finally:
        with _HEALTH_DEDUP_LOCK:
            _HEALTH_INFLIGHT.pop(sid, None)
    if payload is not None:
        payload["cached"] = False
        with _HEALTH_DEDUP_LOCK:
            _HEALTH_CACHE[cache_key] = (time.monotonic(), json.loads(json.dumps(payload)))
    return payload


def _collect_session_data_health(db: Session, session_id: int,
                                 engines: Optional[Dict[int, LiveEngine]],
                                 auto_fill: bool,
                                 now: Optional[datetime],
                                 max_codes: int,
                                 time_budget_seconds: float,
                                 quote_timeout_seconds: Optional[float] = None):
    """``session_data_health`` 的实际取数体（预算/去重由外层负责）。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    periods = sorted({
        getattr(st, "period", None)
        for _pid, st in _session_strategies(db, session_id)
        if getattr(st, "period", None)
    }) or ["1d"]
    # 与健康总览同一判据：非 running/stopping 直接返回 not_running，不构造
    # dispatcher、不连离线桥取数（2026-11-23：UI 直连 stopped 会话导致
    # 20:02–20:09 反复「单只取价超时：会话 2/会话 3」）。
    if session.status not in ("running", "stopping"):
        return {
            "session_id": session_id,
            "available": False,
            "not_running": True,
            "engine": session_engine(session),
            "engine_running": (engines or {}).get(session_id) is not None,
            "reason": "会话未运行，跳过数据体检（不需要）",
            "periods_checked": periods,
            "codes_total": None,
            "codes_checked": 0,
            "codes_unchecked": 0,
            "timeout_count": 0,
            "timeout_codes": [],
            "status_counts": {},
            "data_missing_count": 0,
            "data_missing_codes": [],
            "truncated": False,
            "truncated_reason": None,
            "warm_retry": {"enabled": False, "attempted": 0, "resolved": 0,
                           "failed": 0, "skipped_reason": "not_running"},
            "budget": {"max_codes": max_codes,
                       "time_budget_seconds": time_budget_seconds},
            "auto_fill": {"triggered": False, "reason": "not_running"},
            "health": {
                "version": "live_data_health_v1",
                "checked_at": None,
                "healthy": False,
                "abnormal": False,
                "unavailable": False,
                "not_running": True,
                "truncated": False,
                "truncated_reason": None,
                "periods": {},
                "status_counts": {},
                "checks": [],
            },
        }
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    pool_codes: set = set()
    for link in links:
        ps = db.query(PortfolioStrategy).filter_by(
            id=link.portfolio_strategy_id).first()
        if ps is not None:
            pool_codes.update(resolve_stock_codes(db, ps.id))
    engine = (engines or {}).get(session_id)
    dispatcher = getattr(engine, "dispatcher", None) if engine is not None else None
    calendar = getattr(engine, "_calendar", None) if engine is not None else None
    if dispatcher is None:
        try:
            dispatcher = make_dispatcher(
                session_engine(session),
                getattr(session, "mode", None) or "simulation", session_id)
        except Exception as exc:  # noqa: BLE001 — 通道依赖缺失如实返回
            return {
                "session_id": session_id, "available": False,
                "engine": session_engine(session), "engine_running": False,
                "reason": str(exc) or "交易通道未就绪",
                "periods_checked": periods,
            }
    result = run_health_check(
        dispatcher, sorted(pool_codes), periods,
        auto_fill=auto_fill, now=now, calendar=calendar,
        max_codes=max_codes, time_budget_seconds=time_budget_seconds,
        quote_timeout_seconds=quote_timeout_seconds,
        session_id=session_id)
    health = result["health"]
    return {
        "session_id": session_id,
        "available": True,
        "engine": session_engine(session),
        "engine_running": engine is not None,
        "periods_checked": periods,
        "codes_total": len(pool_codes),
        "codes_checked": health.get("checked_codes"),
        "codes_unchecked": health.get("unchecked_count"),
        "timeout_count": health.get("timeout_count"),
        "timeout_codes": health.get("timeout_codes") or [],
        # 新增口径（只增不改）：把 stale/empty 与 error/timeout/未抽查分开，
        # 前端据此按原因分别提示，避免把「没验完/查询异常」误报成「需补下载」。
        "status_counts": health.get("status_counts") or {},
        "data_missing_count": health.get("data_missing_count"),
        "data_missing_codes": health.get("data_missing_codes") or [],
        "truncated": bool(health.get("truncated")),
        "truncated_reason": health.get("truncated_reason"),
        "warm_retry": health.get("warm_retry") or {},
        "budget": {"max_codes": max_codes,
                   "time_budget_seconds": time_budget_seconds},
        "health": health,
        "auto_fill": result["auto_fill"],
    }


def switch_session_channel(db: Session, session_id: int,
                           target_engine: Optional[str] = None,
                           engines: Optional[Dict[int, LiveEngine]] = None):
    """B2：人工确认后切换主通道。

    - 目标默认取会话 `backup_engine`；运行中入待生效队列（下次启动建新引擎），
      未运行立即改 engine；
    - 切换写一条 `channel_failover` 决策事件留痕（谁在何时切到哪条通道）；
    - 不做自动热切换：dispatcher 不能在持有在途委托/持仓内存态时被替换。
    """
    engines = engines or ENGINES
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    current = session_engine(session)
    target = str(target_engine or getattr(session, "backup_engine", None) or "").strip()
    if not target:
        return False, (400, "未配置备用通道，无法切换")
    if target not in ENGINES_META:
        return False, (400, "target_engine 非法，仅支持 %s"
                       % " / ".join(ENGINES_META))
    if target == current:
        return False, (400, "目标通道与当前主通道相同")
    if session.status == "stopping":
        return False, (409, "会话正在停止中，请等待停止完成后再切换")
    running = session_id in engines or session.status == "running"
    if running:
        _enqueue_session_pending(db, session, "engine", target)
        effective_at = "next_start"
        message = ("已提交切换：%s → %s，运行中会话将在下次启动生效"
                   % (current, target))
    else:
        session.engine = target
        effective_at = "now"
        message = "已切换主通道：%s → %s" % (current, target)
    db.add(LiveDecisionEvent(
        live_session_id=session_id,
        gate="channel_failover",
        layer="live_gate",
        action=("switch_pending" if running else "switch"),
        param_name="engine",
        message=("%s（操作人=人工确认，时点=%s）"
                 % (message, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))[:200],
    ))
    db.commit()
    return True, {
        "session_id": session_id,
        "from_engine": current,
        "to_engine": target,
        "effective_at": effective_at,
        "message": message,
    }


# ---------------------------------------------------------------------------
# B3：通道级守护检查清单 + 一键重新探活（不自动拉起终端）
# ---------------------------------------------------------------------------

_MANUAL_CHANNEL_HINT = {
    "tdx": "打开并登录通达信客户端，确认「交易信号」窗口可用后点「重新探活」",
    "ths": "打开并登录同花顺网上股票交易系统，确认窗口标题匹配后点「重新探活」",
    "iquant": "启动 QMT 客户端并确认 8790 桥服务可访问后点「重新探活」",
    "goldminer": "启动掘金终端并确认桥策略服务可访问后点「重新探活」",
}


def _force_channel_probe(engine_key: str,
                         mode: Optional[str] = None
                         ) -> Tuple[Optional[bool], bool, str]:
    """清掉 30s 探活缓存后强制探一次（B3「一键重新探活」）。

    iquant 按会话 ``mode`` 选桥（live→8791 / 其余→8790），两种缓存一并清。
    """
    live_mode = (engine_key == "iquant"
                 and str(mode or "").strip().lower() == "live")
    cache_key = ("%s:live" % engine_key) if live_mode else None
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.pop(engine_key, None)
        _PROBE_CACHE.pop("%s:live" % engine_key, None)
    dispatcher = _probe_dispatcher_for(engine_key, mode=mode)
    if dispatcher is None:
        return None, False, ""
    return _probe_online_quick(engine_key, dispatcher, cache_key=cache_key)


def session_channel_guard(db: Session, session_id: int,
                          engines: Optional[Dict[int, LiveEngine]] = None,
                          probe_deadline: Optional[float] = None,
                          health: Optional[dict] = None):
    """B3：前置通道检查清单（只读）。

    只提示、不自动拉起终端、不自动重启会话；每项给 ``ok`` 与人工处置建议。

    ``health`` 可由调用方（健康总览）传入**同一轮已算好的** channel-health，
    避免同一请求内对同一会话重复真实探活；未传才自行计算。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    engines = engines or ENGINES
    if health is None:
        health = session_channel_health(db, session_id, engines, probe_deadline)
    primary = health["primary"] or {}
    backup = health["backup"]
    probe_note = primary.get("probe_note") or ""
    running_status = session.status in ("running", "stopping")
    engine_key = primary.get("engine") or session_engine(session)
    registered = session_id in engines
    pending_count = (
        db.query(LiveSessionPendingChange)
        .filter(LiveSessionPendingChange.live_session_id == session_id,
                LiveSessionPendingChange.field.isnot(None),
                LiveSessionPendingChange.portfolio_strategy_id.is_(None),
                LiveSessionPendingChange.status == "pending")
        .count()
    )
    checks = [
        {"key": "primary_configured", "ok": bool(primary.get("configured")),
         "applicable": True,
         "label": "主通道已配置",
         "detail": primary.get("detail") or engine_key},
        # 未运行会话不判客户端/桥在线：没有引擎在跑就没有「在线」需求，硬判离线
        # 只会制造假告警（2026-11-23：停止会话 02/03 仍报「客户端/桥在线」未通过）。
        {"key": "client_online",
         "ok": (not running_status) or bool(primary.get("online")),
         "applicable": running_status,
         "label": "客户端/桥在线",
         "detail": ("未运行（不需要）" if not running_status else
                    (("在线" if primary.get("online") else
                      (primary.get("detail") or "离线"))
                     + ("（%s）" % probe_note if probe_note else "")))},
        {"key": "engine_registered", "ok": (not running_status) or registered,
         "applicable": running_status,
         "label": "运行态引擎已注册",
         "detail": ("未运行（不需要）" if not running_status else
                    ("已注册" if registered else "会话运行中但后端无引擎实例，需停止后重新启动"))},
        # 备用通道未配置是「配置选择」不是故障：运行中但没装备用通道只算「不适用」，
        # 只有配置了却离线才算未通过（2026-11-19 停止态误报的延续修复）。
        {"key": "backup_ready",
         "ok": (not running_status) or backup is None
               or bool(backup.get("online")),
         "applicable": running_status and backup is not None,
         "label": "备用通道可用",
         "detail": ("未运行（不需要）" if not running_status else
                    ("未配置（可选，未启用备用通道）" if backup is None else
                     ("在线" if backup.get("online") else "离线")))},
        {"key": "pending_changes", "ok": pending_count == 0,
         "applicable": True,
         "label": "无待生效配置",
         "detail": ("无" if pending_count == 0 else
                    "%d 项待下次启动生效" % pending_count)},
    ]
    actions: List[str] = []
    if not primary.get("online"):
        actions.append(_MANUAL_CHANNEL_HINT.get(
            engine_key, "确认交易终端已启动并登录后点「重新探活」"))
    if running_status and not registered:
        actions.append("后端可能重启过：先在页面停止该会话，再重新启动以恢复引擎")
    if backup is not None and not backup.get("online"):
        actions.append("备用通道当前离线，暂不建议切换")
    ready_to_switch = bool(
        not primary.get("online") and backup and backup.get("online")
        and session.status != "stopping")
    return {
        "session_id": session_id,
        "status": session.status,
        "engine": engine_key,
        "checks": checks,
        "ready_to_switch": ready_to_switch,
        "actions": actions,
        "guard_mode": "advisory",
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


def reconnect_session_channel(db: Session, session_id: int,
                              engines: Optional[Dict[int, LiveEngine]] = None):
    """B3：一键重新探活（不做危险的重启/拉起动作，结果回显人工处置建议）。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    engine_key = session_engine(session)
    session_mode = getattr(session, "mode", None)
    if str(session_mode or "").strip().lower() == "live":
        online, stale, probe_note = _force_channel_probe(
            engine_key, mode=session_mode)
    else:
        online, stale, probe_note = _force_channel_probe(engine_key)
    hint = "" if online else _MANUAL_CHANNEL_HINT.get(
        engine_key, "确认交易终端已启动并登录")
    return True, {
        "session_id": session_id,
        "engine": engine_key,
        "online": online,
        "stale": stale,
        "probe_note": _PROBE_NOTE_TEXT.get(probe_note, ""),
        "message": ("通道在线" if online else "通道仍离线"),
        "manual_action": hint,
    }


# ---------------------------------------------------------------------------
# 外部现金流台账（③）
# ---------------------------------------------------------------------------
# 入金/出金/分红/其他。金额落库为**有符号**：>0 流入，<0 流出；调用方对
# deposit/dividend/withdraw 只需给正数（符号由类型决定），other 按给定符号判向。
CASH_FLOW_TYPES = ("deposit", "withdraw", "dividend", "other")
_CASH_FLOW_SIGN = {"deposit": 1, "withdraw": -1, "dividend": 1}


def cash_flow_net_inflow(db: Session, session_id: int) -> Dict[int, Decimal]:
    """各组合累计外部净流入（正=净入金）。recover 与展示共用同一口径。

    迁移未执行（无 live_cash_flows 表）时降级返回空 dict——现金流是增量能力，
    不能让会话详情/起账因缺表整体失败。
    """
    try:
        rows = (
            db.query(LiveCashFlow)
            .filter(LiveCashFlow.live_session_id == session_id)
            .all()
        )
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.warning(
            "cash_flow_net_inflow: live_cash_flows 读取失败（是否未执行迁移？）"
            " → 按无外部现金流处理 (session %s)", session_id)
        return {}
    out: Dict[int, Decimal] = {}
    for r in rows:
        try:
            amt = Decimal(str(r.amount or 0))
        except (TypeError, ValueError):
            continue
        out[r.portfolio_strategy_id] = (
            out.get(r.portfolio_strategy_id, Decimal("0")) + amt)
    return out


def record_cash_flow(
    db: Session,
    session_id: int,
    portfolio_id: int,
    flow_type: str,
    amount,
    flow_date=None,
    note: Optional[str] = None,
    engine: Optional[LiveEngine] = None,
    allow_backfill: bool = False,
) -> Tuple[Optional[dict], Optional[str]]:
    """登记一笔外部现金流并计入虚拟账本（③）。

    虚拟现金随台账增减（入金加、出金减），同时累计净流入同增——净值/收益率/
    回撤按「总市值 − 累计净流入」计算，入金/出金不会污染业绩口径（回测无外部
    现金流，净流入恒 0，两端可比）。

    运行中引擎立即应用（内存态）；未运行只落台账，下次启动 recover 重放。
    返回 (row_dict, error)。error 非 None 时未落库。
    """
    if flow_type not in CASH_FLOW_TYPES:
        return None, "flow_type 非法，仅支持 %s" % " / ".join(CASH_FLOW_TYPES)
    try:
        raw = Decimal(str(amount))
    except (ArithmeticError, TypeError, ValueError):
        return None, "金额非法"
    sign = _CASH_FLOW_SIGN.get(flow_type)
    # deposit/dividend/withdraw：符号由类型决定（调用方给正数即可）；other 保留符号
    amt = abs(raw) * sign if sign is not None else raw
    # 台账落库是 Numeric(15,2)：先量化到分，返回/记账与库内口径一致
    amt = amt.quantize(Decimal("0.01"))
    if amt == 0:
        return None, "金额不能为 0"
    if flow_date is None:
        flow_day = now_shanghai().date()
    elif isinstance(flow_date, date):
        flow_day = flow_date
    else:
        try:
            flow_day = date.fromisoformat(str(flow_date))
        except ValueError:
            return None, "flow_date 须为 YYYY-MM-DD"

    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None, "资源不存在"
    # C3（2026-11-18）日期边界：未来日期会把外部净流入提前计进今天的净值口径；
    # 早于会话起账日的流水会改写已发生的历史净值（当日/区间收益全部变）——
    # 两者都只在显式 allow_backfill / 合法日期下才允许。
    today = now_shanghai().date()
    if flow_day > today:
        return None, "flow_date 不能晚于今天（%s）" % today.isoformat()
    started = getattr(session, "created_at", None)
    started_day = started.date() if started is not None else None
    if started_day is not None and flow_day < started_day and not allow_backfill:
        return None, ("flow_date 早于会话起账日 %s；补记历史流水需显式传 "
                      "allow_backfill=true（会改写历史净值口径）"
                      % started_day.isoformat())
    link = (
        db.query(LiveSessionPortfolio)
        .filter_by(session_id=session_id, portfolio_strategy_id=portfolio_id)
        .first()
    )
    if link is None:
        return None, "组合未关联本会话"

    row = LiveCashFlow(
        live_session_id=session_id,
        portfolio_strategy_id=portfolio_id,
        flow_type=flow_type,
        amount=amt,
        flow_date=flow_day,
        note=(note or None),
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except Exception:  # noqa: BLE001 — 多为未执行迁移（无表）
        db.rollback()
        logger.exception("record_cash_flow: 台账写入失败 (session %s)", session_id)
        return None, "现金流台账不可用：请先执行数据库迁移（alembic upgrade head）"
    applied = False
    if engine is not None:
        try:
            applied = engine.apply_cash_flow(portfolio_id, amt)
        except Exception:  # noqa: BLE001 — 账已落库，内存应用失败由重启重放兜底
            logger.exception(
                "cash flow apply to engine failed (session %s, portfolio %s)",
                session_id, portfolio_id)
    net = cash_flow_net_inflow(db, session_id).get(portfolio_id, Decimal("0"))
    logger.info(
        "cash flow: session %s 组合 %s %s %s（累计净流入 %s，engine_applied=%s）",
        session_id, portfolio_id, flow_type, amt, net, applied)
    return {
        "id": row.id,
        "session_id": session_id,
        "portfolio_id": portfolio_id,
        "flow_type": flow_type,
        "amount": str(amt),
        "flow_date": flow_day.isoformat(),
        "note": row.note,
        "net_inflow": str(net),
        "engine_applied": applied,
    }, None


#: C1 差异台账状态常量（模型层定义，service/API/引擎共用一份）
DIFF_STATUS_PENDING = "pending"
DIFF_STATUS_ACCEPTED = "accepted"
DIFF_STATUS_RESOLVED = "resolved"
DIFF_STATUS_IGNORED = "ignored"


def reverse_cash_flow(
    db: Session, session_id: int, flow_id: int,
    note: Optional[str] = None, engine: Optional[LiveEngine] = None,
) -> Tuple[Optional[dict], Optional[str]]:
    """C2（2026-11-18）红冲：反向补一笔冲销原流水，禁止物理删除/改数。

    - 冲销行 `flow_type` 与原行一致、`amount` 取反 → Σamount 口径自动归零，
      净值（总市值 − 累计净流入）无需额外处理；
    - 原行 `reversed_by_id` + `voided=1`（展示划线），同一笔只能冲销一次；
    - 红冲行本身不可再被冲销（防套娃）；
    - 运行中引擎立即应用该反向金额，停止时下次启动重放。
    """
    row = db.query(LiveCashFlow).filter_by(
        id=flow_id, live_session_id=session_id).first()
    if row is None:
        return None, "资源不存在"
    if row.reversed_by_id is not None:
        return None, "该流水已被红冲，不能重复冲销"
    if row.reversal_of_id is not None:
        return None, "红冲行不能再被红冲（如需恢复请重新登记一笔流水）"
    if row.flow_date and row.flow_date > now_shanghai().date():
        return None, "原流水日期在未来，拒绝红冲"
    amount = -Decimal(str(row.amount))
    reversal = LiveCashFlow(
        live_session_id=row.live_session_id,
        portfolio_strategy_id=row.portfolio_strategy_id,
        flow_type=row.flow_type,
        amount=amount,
        flow_date=now_shanghai().date(),
        note=(note or ("红冲 #%s" % row.id))[:200],
        reversal_of_id=row.id,
    )
    try:
        db.add(reversal)
        db.flush()
        row.reversed_by_id = reversal.id
        row.voided = True
        db.commit()
        db.refresh(reversal)
    except Exception:  # noqa: BLE001 — 多为未执行迁移（缺列）
        db.rollback()
        logger.exception("reverse_cash_flow: 红冲失败 (session %s, flow %s)",
                         session_id, flow_id)
        return None, "现金流红冲不可用：请先执行数据库迁移（alembic upgrade head）"
    applied = False
    if engine is not None:
        try:
            applied = engine.apply_cash_flow(
                row.portfolio_strategy_id, amount)
        except Exception:  # noqa: BLE001 — 已落库，内存失败由重启重放兜底
            logger.exception("reverse_cash_flow: engine apply 失败 (session %s)",
                             session_id)
    net = cash_flow_net_inflow(db, session_id).get(
        row.portfolio_strategy_id, Decimal("0"))
    logger.info(
        "cash flow reverse: session %s 组合 %s 冲销 #%s %s（累计净流入 %s）",
        session_id, row.portfolio_strategy_id, row.id, amount, net)
    return {
        "id": reversal.id,
        "session_id": session_id,
        "portfolio_id": row.portfolio_strategy_id,
        "flow_type": reversal.flow_type,
        "amount": str(reversal.amount),
        "flow_date": reversal.flow_date.isoformat(),
        "note": reversal.note,
        "reversal_of_id": row.id,
        "net_inflow": str(net),
        "engine_applied": applied,
    }, None


def record_reconciliation_diff(
    db: Session, session_id: int, diff_type: str, *,
    portfolio_id: Optional[int] = None, stock_code: Optional[str] = None,
    expected=None, actual=None, detail: Optional[str] = None,
    commit: bool = True,
) -> Optional[dict]:
    """C1 差异台账写入（默认关闭，由 `tq_trade.reconciliation_ledger_enabled` 控制）。

    同一 `(session, diff_type, stock_code)` 的 pending 行复用（更新 expected/actual/
    delta/detail），不为每次账户刷新新起一行——差异未处理期间值会来回变，逐次追加会
    把台账刷成噪声。写库失败只告警（差异告警本身已经发出，台账是补强不是主链）。

    ``commit=False``：由调用方持有未提交事务（如快照采集外层 session）时复用该连接，
    只 flush 不 commit、失败不 rollback 外层事务而向上抛，由调用方 savepoint 兜底。
    """
    try:
        q = db.query(LiveReconciliationDiff).filter(
            LiveReconciliationDiff.live_session_id == session_id,
            LiveReconciliationDiff.diff_type == diff_type,
            LiveReconciliationDiff.status == DIFF_STATUS_PENDING,
        )
        if stock_code:
            q = q.filter(LiveReconciliationDiff.stock_code == str(stock_code).upper())
        else:
            q = q.filter(LiveReconciliationDiff.stock_code.is_(None))
        row = q.order_by(LiveReconciliationDiff.id.desc()).first()
        delta = None
        try:
            if expected is not None and actual is not None:
                delta = Decimal(str(actual)) - Decimal(str(expected))
        except (ArithmeticError, TypeError, ValueError):
            delta = None
        if row is None:
            row = LiveReconciliationDiff(
                live_session_id=session_id,
                portfolio_strategy_id=portfolio_id,
                diff_type=diff_type,
                stock_code=(str(stock_code).upper() if stock_code else None),
                expected=expected, actual=actual, delta=delta,
                status=DIFF_STATUS_PENDING, detail=(detail or None),
            )
            db.add(row)
        else:
            # expected 也要随每次核对更新：pending 行被复用时，首见值留在台账里
            # 会与 detail 里最新的 expected= 打架（同一行两个数）。delta 一直按
            # 本次 expected/actual 计算，因此这次修正不改变已有行的 delta。
            if expected is not None:
                row.expected = expected
            row.actual = actual
            row.delta = delta
            row.detail = (detail or row.detail)
            if portfolio_id is not None:
                row.portfolio_strategy_id = portfolio_id
        if commit:
            db.commit()
            db.refresh(row)
        else:
            db.flush()
        return serialize_reconciliation_diff(row)
    except Exception:  # noqa: BLE001 — 多为未执行迁移（无表）
        if not commit:
            raise
        db.rollback()
        logger.warning("record_reconciliation_diff 写入失败 (session %s, %s)",
                       session_id, diff_type, exc_info=True)
        return None


def serialize_reconciliation_diff(row) -> dict:
    def _s(v):
        return None if v is None else str(v)
    return {
        "id": row.id,
        "diff_type": row.diff_type,
        "portfolio_id": row.portfolio_strategy_id,
        "stock_code": row.stock_code,
        "expected": _s(row.expected),
        "actual": _s(row.actual),
        "delta": _s(row.delta),
        "status": row.status,
        "resolution": row.resolution,
        "detail": row.detail,
        "created_at": (row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.created_at else None),
        "updated_at": (row.updated_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.updated_at else None),
    }


def list_reconciliation_diffs(
    db: Session, session_id: int, status: Optional[str] = None,
    limit: int = 200,
) -> Optional[dict]:
    """C1 差异台账列表（按 id 倒序）。session 不存在返回 None。"""
    session = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    try:
        q = db.query(LiveReconciliationDiff).filter(
            LiveReconciliationDiff.live_session_id == session_id)
        if status:
            q = q.filter(LiveReconciliationDiff.status == status)
        rows = (q.order_by(LiveReconciliationDiff.id.desc())
                .limit(max(1, min(int(limit), 1000))).all())
    except Exception:  # noqa: BLE001 — 未执行迁移 → 空列表
        db.rollback()
        rows = []
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    return {
        "diffs": [serialize_reconciliation_diff(r) for r in rows],
        "status_counts": counts,
    }


def resolve_reconciliation_diff(
    db: Session, session_id: int, diff_id: int, action: str,
    resolution: Optional[str] = None, engine=None, price=None,
) -> Tuple[Optional[dict], Optional[str]]:
    """C1/I2 差异处理：accept（以柜台为准）/ resolve（以平台为准）/ ignore。

    - `position` + accept：写合成成交把虚拟持仓改到柜台量（运行中由引擎同步
      内存，停止时重启重放生效），现金按差额×价格联动；
    - `cash` / `equity` + accept：只确认口径（既有规则明确「现金差只告警不改账」，
      这里不能借差异闭环偷偷改虚拟现金）。
    """
    if action not in ("accept", "resolve", "ignore"):
        return None, "action 仅支持 accept / resolve / ignore"
    row = db.query(LiveReconciliationDiff).filter_by(
        id=diff_id, live_session_id=session_id).first()
    if row is None:
        return None, "资源不存在"
    if row.status != DIFF_STATUS_PENDING:
        return None, "该差异已处理（status=%s）" % row.status
    note = (str(resolution)[:200] if resolution else None)
    if action == "ignore":
        row.status = DIFF_STATUS_IGNORED
        row.resolution = note or "人工忽略"
        db.commit()
        db.refresh(row)
        return serialize_reconciliation_diff(row), None
    if action == "resolve":
        row.status = DIFF_STATUS_RESOLVED
        row.resolution = note or "以平台台账为准"
        db.commit()
        db.refresh(row)
        return serialize_reconciliation_diff(row), None
    # accept
    if row.diff_type == "position":
        if row.stock_code is None or row.actual is None:
            return None, "该差异缺少代码/柜台数量，无法自动改账"
        try:
            actual_qty = int(Decimal(str(row.actual)))
            expected_qty = int(Decimal(str(row.expected or 0)))
        except (ArithmeticError, TypeError, ValueError):
            return None, "差异数量非法"
        delta = actual_qty - expected_qty
        if delta:
            px = _diff_price_hint(row, price)
            if px is None:
                return None, ("无法确定改账价格（该票已无持仓/无行情），"
                              "请改用人工持仓改账接口显式指定 price")
            if engine is not None:
                applied = engine.accept_counter_truth(
                    row.portfolio_strategy_id, row.stock_code, actual_qty,
                    price=px, note=note)
                if applied is None or applied.get("status") == "error":
                    return None, (applied or {}).get("message", "改账失败")
            else:
                strategy_id = _first_strategy_id(db, row.portfolio_strategy_id)
                if strategy_id is None:
                    return None, "组合内没有可用策略，无法归因改账成交"
                data, error = adjust_position_virtual(
                    db, session_id, row.portfolio_strategy_id, strategy_id,
                    row.stock_code, delta, px,
                    note=note or "接受柜台为准（差异台账）")
                if error is not None:
                    return None, error
        row.status = DIFF_STATUS_ACCEPTED
        row.resolution = note or "以柜台为准，虚拟账已按差额改账"
    else:
        row.status = DIFF_STATUS_ACCEPTED
        row.resolution = note or "已确认柜台口径（现金/净值差按既有规则只留痕不改账）"
    db.commit()
    db.refresh(row)
    return serialize_reconciliation_diff(row), None


def _diff_price_hint(row, price=None) -> Optional[Decimal]:
    """差异改账价格：请求显式 price 优先，其次从 detail 的 `price=` 标记解析。

    台账只存差异本身（股数/金额），价格属于「处理时」信息；调用方（API）优先
    传当前价/成本，缺省时退化为写入差异时随 detail 带上的价格提示。
    """
    if price is not None:
        try:
            value = Decimal(str(price))
        except (ArithmeticError, TypeError, ValueError):
            return None
        return value if value > 0 else None
    detail = row.detail or ""
    for marker in ("price=", "px="):
        idx = detail.find(marker)
        if idx >= 0:
            raw = detail[idx + len(marker):].split(",")[0].split(";")[0].strip()
            try:
                value = Decimal(raw)
            except (ArithmeticError, ValueError):
                continue
            if value > 0:
                return value
    return None


def _first_strategy_id(db: Session, portfolio_id: Optional[int]) -> Optional[int]:
    if portfolio_id is None:
        return None
    row = (db.query(Strategy.id)
           .filter(Strategy.portfolio_id == portfolio_id)
           .order_by(Strategy.id).first())
    return None if row is None else int(row[0])


def serialize_reconciliation_report(row) -> dict:
    """C4 日报序列化：金额统一两位小数字符串，detail 还原为对象。"""
    detail = None
    if row.detail:
        try:
            detail = json.loads(row.detail)
        except (TypeError, ValueError):
            detail = {"raw": row.detail}
    return {
        "id": row.id,
        "live_session_id": row.live_session_id,
        "report_date": row.report_date.isoformat() if row.report_date else None,
        "engine": row.engine,
        "positions_total": row.positions_total,
        "positions_matched": row.positions_matched,
        "positions_diff": row.positions_diff,
        "cash_expected": (str(row.cash_expected)
                          if row.cash_expected is not None else None),
        "cash_actual": (str(row.cash_actual)
                        if row.cash_actual is not None else None),
        "cash_diff": (str(row.cash_diff)
                      if row.cash_diff is not None else None),
        "equity_expected": (str(row.equity_expected)
                            if row.equity_expected is not None else None),
        "equity_actual": (str(row.equity_actual)
                          if row.equity_actual is not None else None),
        "equity_deviation_pct": (str(row.equity_deviation_pct)
                                 if row.equity_deviation_pct is not None else None),
        "order_count": row.order_count,
        "trade_count": row.trade_count,
        "detail": detail,
        "created_at": (row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.created_at else None),
        "updated_at": (row.updated_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.updated_at else None),
    }


_REPORT_MONEY_FIELDS = ("cash_expected", "cash_actual", "cash_diff",
                        "equity_expected", "equity_actual")
_REPORT_INT_FIELDS = ("positions_total", "positions_matched", "positions_diff",
                      "order_count", "trade_count")


def upsert_reconciliation_report(
    db: Session, session_id: int, payload: dict,
) -> Tuple[Optional[dict], Optional[str]]:
    """C4 每日对账日报：同 `(会话, 日期)` 覆盖更新，不追加重复行。

    payload 由运行中的引擎组装（柜台快照 + 虚拟内存态）；本函数只做落库。
    报表只读聚合、不改任何账，重复生成安全。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None, "资源不存在"
    report_date = payload.get("report_date") or now_shanghai().date()
    try:
        row = (
            db.query(LiveReconciliationReport)
            .filter(
                LiveReconciliationReport.live_session_id == session_id,
                LiveReconciliationReport.report_date == report_date,
            )
            .first()
        )
        if row is None:
            row = LiveReconciliationReport(
                live_session_id=session_id, report_date=report_date)
            db.add(row)
        row.engine = payload.get("engine") or session_engine(session)
        for field in _REPORT_INT_FIELDS:
            if field in payload:
                setattr(row, field, payload.get(field))
        for field in _REPORT_MONEY_FIELDS:
            value = payload.get(field)
            setattr(row, field,
                    Decimal(str(value)).quantize(Decimal("0.01"))
                    if value is not None else None)
        pct = payload.get("equity_deviation_pct")
        row.equity_deviation_pct = (
            Decimal(str(pct)).quantize(Decimal("0.0001"))
            if pct is not None else None)
        detail = payload.get("detail")
        row.detail = (json.dumps(detail, ensure_ascii=False, default=str)
                      if detail is not None else None)
        db.commit()
        db.refresh(row)
        return serialize_reconciliation_report(row), None
    except Exception:  # noqa: BLE001 — 多为未执行迁移（无表）
        db.rollback()
        logger.exception("upsert_reconciliation_report 写入失败 (session %s)",
                         session_id)
        return None, "对账日报写入失败"


def list_reconciliation_reports(
    db: Session, session_id: int, limit: int = 30,
) -> Optional[list]:
    """C4 日报列表（按报告日倒序）。会话不存在返回 None（路由层映射 404）。"""
    session = db.query(LiveSession.id).filter(
        LiveSession.id == session_id).first()
    if session is None:
        return None
    rows = (
        db.query(LiveReconciliationReport)
        .filter(LiveReconciliationReport.live_session_id == session_id)
        .order_by(LiveReconciliationReport.report_date.desc())
        .limit(max(1, min(int(limit or 30), 365)))
        .all()
    )
    return [serialize_reconciliation_report(r) for r in rows]


def serialize_out_of_pool_decision(row) -> dict:
    return {
        "id": row.id,
        "live_session_id": row.live_session_id,
        "stock_code": row.stock_code,
        "action": row.action,
        "portfolio_strategy_id": row.portfolio_strategy_id,
        "note": row.note,
        "created_at": (row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.created_at else None),
        "updated_at": (row.updated_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.updated_at else None),
    }


def record_out_of_pool_decision(
    db: Session, session_id: int, stock_code: str, action: str,
    *, portfolio_id: Optional[int] = None, note: Optional[str] = None,
    engine=None,
) -> Tuple[Optional[dict], Optional[str]]:
    """I3 池外外部仓处置：include（纳入组合池）/ ignore（永久忽略告警）。

    - include：把代码加入该组合当前股票池（`stock_pool_stocks`）；组合开启
      PIT 时同步补一条 `effective_from=今天` 的成员区间。下一轮持仓采集会
      自动按池内继承仓导入虚拟账本（并按既有规则扣减配置资金）。
    - ignore：只抑制 `out_of_pool_position` 告警；仓位仍在展示层可见、仍不
      参与风控/不代卖（默认语义不变）。
    运行中会话额外刷新引擎内存（过滤集合 / 池代码），立即生效。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None, "资源不存在"
    code = str(stock_code or "").strip().upper()
    if not code:
        return None, "stock_code 不能为空"
    act = str(action or "").strip().lower()
    if act not in ("include", "ignore"):
        return None, "action 仅支持 include / ignore"
    pool_id = None
    ps = None
    if act == "include":
        if portfolio_id is None:
            return None, "include 需要 portfolio_strategy_id"
        link = (
            db.query(LiveSessionPortfolio)
            .filter(LiveSessionPortfolio.session_id == session_id,
                    LiveSessionPortfolio.portfolio_strategy_id == portfolio_id)
            .first()
        )
        ps = (db.query(PortfolioStrategy)
              .filter(PortfolioStrategy.id == portfolio_id).first())
        if link is None or ps is None:
            return None, "组合不在该会话中"
        pool_ids = portfolio_pool_ids(db, ps)
        if not pool_ids:
            return None, "组合未绑定股票池，无法纳入"
        # 外部仓纳入写入主池（第一项），其余池仍属于交易域参与「是否已存在」判定。
        pool_id = pool_ids[0]
        exists = (
            db.query(StockPoolStock.id)
            .filter(StockPoolStock.pool_id.in_(pool_ids),
                    StockPoolStock.stock_code == code)
            .first()
        )
        if exists is None:
            # 必须在 add 之前记 diff：record_change 从当前成分表取旧集合，
            # 先 add 会被 autoflush 算进「旧集合」而丢失 added 明细。
            from core.services.pool_change_service import record_change
            current = [r[0] for r in db.query(StockPoolStock.stock_code)
                       .filter(StockPoolStock.pool_id == pool_id).all()]
            record_change(db, pool_id, sorted(set(current) | {code}),
                          source="manual_include")
            db.add(StockPoolStock(pool_id=pool_id, stock_code=code))
        if bool(getattr(ps, "pool_pit_enabled", False)):
            open_row = (
                db.query(StockPoolMembership.id)
                .filter(StockPoolMembership.pool_id == pool_id,
                        StockPoolMembership.stock_code == code,
                        StockPoolMembership.effective_to.is_(None))
                .first()
            )
            if open_row is None:
                db.add(StockPoolMembership(
                    pool_id=pool_id, stock_code=code,
                    effective_from=now_shanghai().date(),
                    effective_to=None, source="manual",
                    note=(note or "池外仓纳入")[:200]))
    try:
        row = (
            db.query(LiveOutOfPoolDecision)
            .filter(LiveOutOfPoolDecision.live_session_id == session_id,
                    LiveOutOfPoolDecision.stock_code == code)
            .first()
        )
        if row is None:
            row = LiveOutOfPoolDecision(
                live_session_id=session_id, stock_code=code)
            db.add(row)
        row.action = act
        row.portfolio_strategy_id = portfolio_id if act == "include" else None
        row.note = (str(note)[:200] if note else None)
        db.commit()
        db.refresh(row)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("out_of_pool decision 写入失败 (session %s, %s)",
                         session_id, code)
        return None, "处置记录写入失败"
    if engine is not None:
        try:
            engine.reload_out_of_pool_decisions(db)
            if act == "include":
                engine.include_pool_code(portfolio_id, code)
        except Exception:  # noqa: BLE001 — 内存刷新失败不影响落库
            logger.warning("out_of_pool engine refresh failed (session %s)",
                           session_id, exc_info=True)
    data = serialize_out_of_pool_decision(row)
    data["pool_id"] = pool_id
    return data, None


def list_out_of_pool_decisions(db: Session, session_id: int) -> Optional[list]:
    session = db.query(LiveSession.id).filter(
        LiveSession.id == session_id).first()
    if session is None:
        return None
    rows = (
        db.query(LiveOutOfPoolDecision)
        .filter(LiveOutOfPoolDecision.live_session_id == session_id)
        .order_by(LiveOutOfPoolDecision.updated_at.desc(),
                  LiveOutOfPoolDecision.id.desc())
        .all()
    )
    return [serialize_out_of_pool_decision(r) for r in rows]


def serialize_live_corporate_action(row) -> dict:
    """C5 实盘公司行为台账序列化（applied_date 升序展示由调用方决定）。"""
    return {
        "id": row.id,
        "live_session_id": row.live_session_id,
        "portfolio_strategy_id": row.portfolio_strategy_id,
        "code": row.code,
        "event_type": row.event_type,
        "ex_date": row.ex_date.isoformat() if row.ex_date else None,
        "applied_date": row.applied_date.isoformat() if row.applied_date else None,
        "amount": str(row.amount) if row.amount is not None else None,
        "qty_delta": row.qty_delta,
        "note": row.note,
        "created_at": (row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.created_at else None),
    }


def list_live_corporate_actions(
    db: Session, session_id: int, limit: int = 200,
) -> Optional[list]:
    """C5 实盘公司行为台账（手工事件 + 启发式送转识别），按生效日倒序。

    台账已应用的事件唯一键幂等；启发式识别的行 `event_type=split` 且
    `note` 标明来源，便于与回测侧逐条对照。
    """
    session = db.query(LiveSession.id).filter(
        LiveSession.id == session_id).first()
    if session is None:
        return None
    rows = (
        db.query(LiveCorporateAction)
        .filter(LiveCorporateAction.live_session_id == session_id)
        .order_by(LiveCorporateAction.applied_date.desc(),
                  LiveCorporateAction.id.desc())
        .limit(max(1, min(int(limit or 200), 1000)))
        .all()
    )
    return [serialize_live_corporate_action(r) for r in rows]


def record_manual_action(
    db: Session, session_id: int, portfolio_id: int, action_type: str, *,
    stock_code: Optional[str] = None, trade_type: Optional[str] = None,
    quantity: Optional[int] = None, price=None, result: str = "applied",
    live_order_id: Optional[int] = None, cash_delta=None,
    reason: Optional[str] = None,
) -> Optional[dict]:
    """I1 人工操作审计行（改账类动作由 service 直接写；下单类由引擎写）。

    返回行 dict；写库失败返回 None（审计失败绝不改变交易结果）。
    """
    try:
        row = LiveManualAction(
            live_session_id=session_id,
            portfolio_strategy_id=portfolio_id,
            action_type=action_type,
            stock_code=stock_code,
            trade_type=trade_type,
            quantity=quantity,
            price=price,
            result=result,
            live_order_id=live_order_id,
            cash_delta=cash_delta,
            reason=(str(reason)[:200] if reason else None),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return serialize_manual_action(row)
    except Exception:  # noqa: BLE001 — 多为未执行迁移（无表）
        db.rollback()
        logger.exception("record_manual_action 写入失败 (session %s)", session_id)
        return None


def serialize_manual_action(row) -> dict:
    return {
        "id": row.id,
        "action_type": row.action_type,
        "portfolio_id": row.portfolio_strategy_id,
        "stock_code": row.stock_code,
        "trade_type": row.trade_type,
        "quantity": row.quantity,
        "price": str(row.price) if row.price is not None else None,
        "cash_delta": (str(row.cash_delta) if row.cash_delta is not None else None),
        "result": row.result,
        "live_order_id": row.live_order_id,
        "reason": row.reason,
        "created_at": (row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                       if row.created_at else None),
    }


def list_manual_actions(db: Session, session_id: int, limit: int = 200) -> Optional[dict]:
    """I1 人工操作审计列表（倒序）。session 不存在返回 None。"""
    session = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    try:
        rows = (
            db.query(LiveManualAction)
            .filter(LiveManualAction.live_session_id == session_id)
            .order_by(LiveManualAction.id.desc())
            .limit(max(1, min(int(limit), 1000)))
            .all()
        )
    except Exception:  # noqa: BLE001 — 未执行迁移 → 空列表
        db.rollback()
        rows = []
    return {"actions": [serialize_manual_action(r) for r in rows]}


def adjust_position_virtual(
    db: Session, session_id: int, portfolio_id: int, strategy_id: int,
    stock_code: str, quantity_delta: int, price, note: Optional[str] = None,
) -> Tuple[Optional[dict], Optional[str]]:
    """I1 持仓改账（仅停止的会话）：写一笔合成成交，重启 recover 重放即生效。

    为什么用合成 `live_trades` 而不是直接改内存/另建表：虚拟持仓与虚拟现金的唯一
    权威来源就是 live_trades 重放（recover），写合成行 = 与真实成交同一条口径，
    净值/回测对账不需要新增读取路径。`live_order_id=None` + commission/stamp=0，
    方向由 quantity_delta 符号决定；BUY 扣现金、SELL 加现金（均按传入价格）。
    """
    code = str(stock_code or "").strip().upper()
    if not code:
        return None, "stock_code 不能为空"
    try:
        delta = int(quantity_delta)
    except (TypeError, ValueError):
        return None, "quantity_delta 须为整数"
    if delta == 0:
        return None, "quantity_delta 不能为 0"
    try:
        px = Decimal(str(price))
    except (ArithmeticError, TypeError, ValueError):
        return None, "price 非法"
    if not px.is_finite() or px <= 0:
        return None, "price 必须为正数"
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None, "资源不存在"
    link = (
        db.query(LiveSessionPortfolio)
        .filter_by(session_id=session_id, portfolio_strategy_id=portfolio_id)
        .first()
    )
    if link is None:
        return None, "组合未关联本会话"
    if not db.query(Strategy.id).filter(
            Strategy.id == strategy_id,
            Strategy.portfolio_id == portfolio_id).first():
        return None, "strategy_id 不属于该组合"
    qty = abs(delta)
    amount = (px * Decimal(qty)).quantize(Decimal("0.01"))
    direction = "BUY" if delta > 0 else "SELL"
    row = LiveTrade(
        live_session_id=session_id,
        live_order_id=None,
        portfolio_strategy_id=portfolio_id,
        strategy_id=strategy_id,
        stock_code=code,
        trade_type=direction,
        price=px,
        quantity=qty,
        amount=amount,
        commission=Decimal("0"),
        stamp_duty=Decimal("0"),
        trade_time=now_shanghai(),
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("adjust_position_virtual: 合成成交写入失败 (session %s)",
                         session_id)
        return None, "持仓改账写入失败：请确认已执行数据库迁移"
    cash_delta = (-amount) if delta > 0 else amount
    action = record_manual_action(
        db, session_id, portfolio_id, "position_adjust",
        stock_code=code, trade_type=direction, quantity=qty, price=px,
        result="applied", cash_delta=cash_delta,
        reason=(note or "人工持仓改账（合成成交，重启生效）"))
    logger.info(
        "position adjust: session %s 组合 %s %s %s %d 股 @ %s（合成成交 id=%s）",
        session_id, portfolio_id, code, direction, qty, px, row.id)
    return {
        "trade_id": row.id,
        "stock_code": code,
        "trade_type": direction,
        "quantity": qty,
        "price": str(px),
        "amount": str(amount),
        "cash_delta": str(cash_delta),
        "manual_action": action,
        "effective": "重启会话后由 live_trades 重放生效",
    }, None


def list_cash_flows(
    db: Session, session_id: int, portfolio_id: Optional[int] = None,
    limit: int = 200,
) -> Optional[dict]:
    """外部现金流台账（按日期倒序）+ 各组合累计净流入。session 不存在返回 None。"""
    session = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    q = db.query(LiveCashFlow).filter(LiveCashFlow.live_session_id == session_id)
    if portfolio_id is not None:
        q = q.filter(LiveCashFlow.portfolio_strategy_id == portfolio_id)
    try:
        rows = (
            q.order_by(LiveCashFlow.flow_date.desc(), LiveCashFlow.id.desc())
            .limit(max(1, min(int(limit), 1000)))
            .all()
        )
    except Exception:  # noqa: BLE001 — 未执行迁移（无表）→ 空台账 + 提示
        db.rollback()
        rows = []
        logger.warning(
            "list_cash_flows: live_cash_flows 不可读（是否未执行迁移？）(session %s)",
            session_id)
    net = cash_flow_net_inflow(db, session_id)
    return {
        "flows": [
            {
                "id": r.id,
                "portfolio_id": r.portfolio_strategy_id,
                "flow_type": r.flow_type,
                "amount": str(r.amount),
                "flow_date": r.flow_date.isoformat() if r.flow_date else None,
                "note": r.note,
                "reversal_of_id": r.reversal_of_id,
                "reversed_by_id": r.reversed_by_id,
                "voided": bool(r.voided),
                "created_at": (
                    r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if r.created_at else None),
            }
            for r in rows
        ],
        "net_inflow": [
            {"portfolio_id": pid, "net_inflow": str(amt)}
            for pid, amt in sorted(net.items())
        ],
        "total_net_inflow": str(sum(net.values(), Decimal("0"))),
    }


def _finite_or_none(value):
    """非有限浮点（inf / -inf / nan）→ None；其它类型原样返回。

    桥/引擎若混入非有限值（QMT 停牌持仓会返回 Infinity），float() 出来仍是
    inf，FastAPI 的 json.dumps 会抛 ValueError → 会话详情整接口 500。
    """
    if value is None or isinstance(value, bool):
        return value
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value
    return num if math.isfinite(num) else None


def _json_safe(value):
    """递归把非有限 float 换成 None（组装处兜底，不引入全局 JSON 编码器）。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _latest_account_snapshot(db: Session, session_id: int, engine) -> Optional[dict]:
    """最新账户快照 dict（工作台账户全貌卡）；无任何快照 → None。"""
    snap = (
        db.query(LiveAccountSnapshot)
        .filter(LiveAccountSnapshot.live_session_id == session_id)
        .order_by(LiveAccountSnapshot.captured_at.desc(),
                  LiveAccountSnapshot.id.desc())
        .first()
    )
    if snap is None:
        return None
    return {
        "engine": snap.engine,
        "captured_at": snap.captured_at.strftime("%Y-%m-%d %H:%M:%S")
        if snap.captured_at else None,
        "total_asset": _finite_or_none(snap.total_asset),
        "available_cash": _finite_or_none(snap.available_cash),
        "market_value": _finite_or_none(snap.market_value),
        "positions": [
            {
                "stock_code": p.stock_code,
                "quantity": p.quantity,
                "available_quantity": p.available_quantity,
                "cost_price": _finite_or_none(p.cost_price),
                "current_price": _finite_or_none(p.current_price),
                "market_value": _finite_or_none(p.market_value),
            }
            for p in (snap.positions or [])
        ],
    }


def delete_session(db: Session, session_id: int, engines: Dict[int, LiveEngine]) -> Tuple[bool, Optional[str]]:
    """删除 session。返回 (ok, error_message)。运行中拒绝。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return False, "资源不存在"
    if session.status == "running" or session_id in engines:
        return False, "session 运行中，请先停止再删除"
    db.query(LiveSessionPortfolio).filter(
        LiveSessionPortfolio.session_id == session_id
    ).delete()
    db.delete(session)
    db.commit()
    return True, None


# ---------------------------------------------------------------------------
# start / stop 业务体
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 并发约束（C1 引擎类型独占 / C2 账户独占 / C3 键鼠软拦 / C4 多账户并行）
# ---------------------------------------------------------------------------

#: 键鼠 UI 自动化引擎（tdx 走通达信交易窗口、ths 走 xiadan.exe）：两者都要靠
#: 同一套鼠标键盘操作同一个桌面，物理上不能同时下单——默认**硬拦**（见
#: _check_keyboard_conflict；config 可显式退回软拦 ack）。
KEYBOARD_ENGINES = ("tdx", "ths")

#: stopping 中间态的最长租约（秒）：stop 先置 stopping 并在注册表保留，引擎
#: stop() 收敛后才置 stopped；超过该时长仍未收敛视为僵尸，允许抢占。
STOPPING_STALE_SECONDS = 120

#: 平台同时运行中的实盘会话硬上限（显式常量，不再用「四引擎各一」的隐式推论）。
#: 超过即 409 rule=session_limit；停止一个即可再启。
MAX_ACTIVE_LIVE_SESSIONS = 4


def _occupied_since(session) -> Optional[datetime]:
    return getattr(session, "started_at", None) or getattr(session, "updated_at", None)


def _is_stale_stopping(session) -> bool:
    if getattr(session, "status", None) != "stopping":
        return False
    ts = getattr(session, "stopped_at", None) or getattr(session, "updated_at", None)
    if ts is None:
        return False
    try:
        return (datetime.now() - ts).total_seconds() > STOPPING_STALE_SECONDS
    except Exception:  # noqa: BLE001
        return False


def _occupied_sessions(
    db: Session,
    engines: Dict[int, LiveEngine],
    exclude_id: int,
) -> Dict[int, LiveSession]:
    """当前占用中的其它会话：内存注册表 ∪ DB status ∈ (running, stopping)。

    为什么必须并入 DB：后端重启后注册表为空，但 DB 仍可能是 running/stopping；
    以及 stop 已置 stopping、引擎正在异步收敛的窗口。只有 stopped 才释放占用。
    stopping 超过 ``STOPPING_STALE_SECONDS`` 且无引擎 → 视为僵尸，置 stopped 释放。
    """
    occupied: Dict[int, LiveSession] = {}
    rows = (
        db.query(LiveSession)
        .filter(LiveSession.status.in_(("running", "stopping")))
        .all()
    )
    for row in rows:
        if row.id == exclude_id:
            continue
        # B5 影子模式不占用真实通道/账户/键鼠，也不计入并行会话上限
        if (getattr(row, "execution_mode", None) or "auto") == "shadow":
            continue
        if row.id not in engines and _is_stale_stopping(row):
            set_session_status(
                row, "stopped", caller="_occupied_sessions",
                reason="stopping 超 %ss 未收敛，释放占用" % STOPPING_STALE_SECONDS)
            row.stopped_at = row.stopped_at or datetime.now()
            db.commit()
            logger.warning(
                "实盘会话 #%s「%s」stopping 超 %ss 未收敛，强制释放占用",
                row.id, row.name, STOPPING_STALE_SECONDS,
            )
            continue
        occupied[row.id] = row
    # 注册表里有、DB 尚未落到 running 的极短窗口也纳入占用
    for sid in engines:
        if sid == exclude_id or sid in occupied:
            continue
        row = db.query(LiveSession).filter(LiveSession.id == sid).first()
        if row is not None:
            if (getattr(row, "execution_mode", None) or "auto") == "shadow":
                continue
            occupied[sid] = row
    return occupied


def _occupied_payload(session) -> dict:
    since = _occupied_since(session)
    return {
        "session_id": session.id,
        "name": session.name,
        "engine": session_engine(session),
        "account_key": getattr(session, "account_key", None),
        "account_key_source": getattr(session, "account_key_source", None),
        "status": getattr(session, "status", None),
        "since": since.isoformat() if since is not None else None,
    }


def _record_decision_event(
    db: Session,
    session_id: int,
    *,
    gate: str,
    layer: str,
    action: str,
    param_name: Optional[str] = None,
    actual_value: Optional[float] = None,
    message: Optional[str] = None,
) -> None:
    """轻量决策事件落库（A2 键鼠 ack / A7 参数漂移）：失败只告警，绝不影响主流程。

    不单独 commit——随调用方（路由）的 commit 一并持久化；调用方回滚则该事件
    也不落库，符合「启动失败时无需留痕」的口径。
    """
    try:
        db.add(LiveDecisionEvent(
            live_session_id=session_id,
            gate=gate,
            layer=layer,
            action=action,
            param_name=param_name,
            actual_value=actual_value,
            message=(message or "")[:200] or None,
        ))
    except Exception:  # noqa: BLE001 — 观测失败不得阻断启动
        logger.warning("写入决策事件失败（gate=%s）", gate, exc_info=True)


def _record_block_event_persisted(
    db: Session,
    session_id: int,
    gate: str,
    message: str,
    action: str = "block",
) -> None:
    """启动被互斥拦下时**独立事务**落一条决策事件。

    不用请求 db：启动失败时路由不会 commit，而请求事务里可能还有
    apply_pending_changes 等不该因失败而生效的写入；独立 Session 只写事件行，
    保证「被拦了哪一次、为什么」可追溯。
    """
    try:
        bind = db.get_bind()
        tmp = Session(bind=bind)
        try:
            tmp.add(LiveDecisionEvent(
                live_session_id=int(session_id), gate=gate, layer="live_gate",
                action=action, message=(message or "")[:200] or None,
            ))
            tmp.commit()
        finally:
            tmp.close()
    except Exception:  # noqa: BLE001 — 观测失败不得改变拦截结论
        logger.warning("写入互斥拦截事件失败（gate=%s session=%s）",
                       gate, session_id, exc_info=True)


def _engine_occupancy_warnings(db: Session, session) -> list:
    """A1 建会话软校验（不阻断）：目标引擎已被其它 running/stopping 会话占用。

    仅在创建响应里提示「启动前需先停止该会话」，真正的硬拦仍在 start_session
    （C1 引擎独占）。任何异常都降级为空列表——创建会话不得因提示失败而失败。
    """
    try:
        eng = session_engine(session)
        for other in _occupied_sessions(db, ENGINES, session.id).values():
            if session_engine(other) == eng:
                return [
                    "该引擎（%s）当前被会话 %d「%s」占用，启动前需先停止该会话"
                    % (eng, other.id, other.name)
                ]
    except Exception:  # noqa: BLE001
        logger.warning("会话占用软校验失败（session %s）", getattr(session, "id", None),
                       exc_info=True)
    return []


def _check_channel_conflict(
    db: Session,
    session: LiveSession,
    engines: Dict[int, LiveEngine],
) -> Optional[Tuple[int, str, dict]]:
    """C1 引擎类型独占（硬，跨账号）：同一 engine 全平台最多一个 running。

    物理依据：每个 engine 背后只有一个本地入口——tdx=唯一通达信 TQ 客户端、
    ths=唯一 xiadan.exe、iquant=8790 唯一 QMT 终端、goldminer=7801 唯一掘金终端。
    同引擎双会话 = 两套虚拟账本交易同一真实账户（双份记账/互相吃单/快照失真），
    跨账号也不可行（当前架构无多终端实例/多桥端口支持），故一律 409。
    """
    eng = session_engine(session)
    for other in _occupied_sessions(db, engines, session.id).values():
        if session_engine(other) == eng:
            label = {
                "ths": "同花顺通道键鼠独占",
                "tdx": "通达信 TQ 通道独占",
                "iquant": "QMT 通道独占",
                "goldminer": "掘金通道独占",
            }.get(eng, "通道独占")
            return (
                409,
                "%s（同一引擎全平台只允许一个运行中会话）：会话 %d「%s」正在运行，"
                "请先停止该会话" % (label, other.id, other.name),
                {
                    "rule": "engine_exclusive",
                    "engine": eng,
                    "occupied_by": _occupied_payload(other),
                },
            )
    return None


def resolve_account_key(
    engine_key: str,
    dispatcher=None,
    session=None,
) -> Tuple[str, str]:
    """解析会话的账户身份键 (key, source)。

    - iquant/goldminer：桥 ``/ping`` 返回的 account（心跳成功时缓存到
      ``dispatcher.last_ping``）；取不到再读 config（goldminer.account_id 等）。
    - tdx：``tq_trade.account``（TQ 的 ``stock_account`` 只返回账户句柄、读不回
      资金账号，传空串即用客户端当前登录账号；平台侧能拿到真实账号的唯一来源
      就是该配置项，留空则只能降级）。ths：``ths_ui.account``（如配置）。
    - 都取不到 → 降级 ``engine:<key>``（2026-12-23 问题 H：降级后账户独占按
      fail-closed 处理——存在其它运行中会话即拒绝启动，因为无法证明不同账户；
      启动横幅与决策事件明示降级原因，不静默并行）。
    """
    source = "degraded"
    account = ""
    if engine_key in ("iquant", "goldminer"):
        body = getattr(dispatcher, "last_ping", None) if dispatcher is not None else None
        if isinstance(body, dict):
            account = str(body.get("account") or body.get("account_id") or "").strip()
        if account:
            return "%s:%s" % (engine_key, account), "bridge"
        cfg_section = "iquant_bridge" if engine_key == "iquant" else "goldminer"
        cfg = load_config().get(cfg_section) or {}
        if isinstance(cfg, dict):
            account = str(cfg.get("account_id") or "").strip()
        if account:
            return "%s:%s" % (engine_key, account), "config"
    elif engine_key == "tdx":
        account = str(tq_trade_config().get("account") or "").strip()
        if account:
            return "tdx:%s" % account, "config"
    elif engine_key == "ths":
        ths = load_config().get("ths_ui") or {}
        if isinstance(ths, dict):
            account = str(ths.get("account") or "").strip()
        if account:
            return "ths:%s" % account, "config"
    return "engine:%s" % engine_key, source


def _account_field_hint(engine_key: str) -> str:
    """降级/独占拒绝时指出「要补齐哪个账户字段、在哪填」（供 409 与启动横幅共用）。

    tdx：TQ 只返回账户句柄（``stock_account``），**读不回**资金账号，所以平台侧
    唯一可用的真实标识是 ``config.tq_trade.account``；留空即无法判定账户身份。
    ths：账户标识是 ``config.ths_ui.account``（同花顺侧资金账号/交易窗口标识）。
    """
    if engine_key == "tdx":
        return ("补齐「系统配置 → 通达信 TQ 通道 → 资金账号」"
                "（config.tq_trade.account）：填通达信客户端当前登录的资金账号"
                "（TQ 只返回账户句柄，读不回资金账号）")
    if engine_key == "ths":
        return "补齐 config.ths_ui.account（同花顺侧资金账号/交易窗口标识）"
    return "补齐该通道的账户配置（桥 /ping 的 account 或 config 账户字段）"


def _check_account_conflict(
    db: Session,
    session: LiveSession,
    engines: Dict[int, LiveEngine],
    own_key: str,
) -> Optional[Tuple[int, str, dict]]:
    """C2 账户键独占（硬，跨引擎）：同一账户最多一个 running 会话。

    其它会话的 account_key 缺失时降级为该会话的 ``engine:<key>``（宁可多拦）。

    2026-12-23（问题 H）：本会话账户身份**解析失败**时（own_key 降级为
    ``engine:<key>``）无法证明与任何在运行会话「不同账户」，故按 fail-closed
    一律 409——旧实现降级后只看键是否相同，两个引擎（如 tdx 与 iquant）各自
    降级成不同键便可并行，实际却指向同一真实账户（12-15 即降级键），
    两套虚拟账本并发交易同一账户。
    """
    if not own_key:
        return None
    own_degraded = str(own_key).startswith("engine:")
    for other in _occupied_sessions(db, engines, session.id).values():
        other_key = getattr(other, "account_key", None) or (
            "engine:%s" % session_engine(other))
        if other_key == own_key:
            return (
                409,
                "账户独占：账户 %s 已被会话 %d「%s」占用（%s），请先停止该会话"
                % (own_key, other.id, other.name, session_engine(other)),
                {
                    "rule": "account_exclusive",
                    "account_key": own_key,
                    "occupied_by": _occupied_payload(other),
                },
            )
        if own_degraded:
            return (
                409,
                "账户身份无法解析（已降级为 %s）：无法确认与会话 %d「%s」（%s，"
                "account_key=%s）不是同一真实账户，为防止两个引擎并发交易同一账户，"
                "本次启动被拒绝（fail-closed）。请先停止该会话，或%s后重试"
                % (own_key, other.id, other.name, session_engine(other), other_key,
                   _account_field_hint(session_engine(session))),
                {
                    "rule": "account_exclusive_degraded",
                    "account_key": own_key,
                    "account_key_source": "degraded",
                    "occupied_by": _occupied_payload(other),
                },
            )
    return None


def _account_key_guard(
    db: Session,
    session: LiveSession,
    engines: Dict[int, LiveEngine],
    own_key: str,
    own_source: str,
    is_shadow: bool,
) -> Tuple[Optional[Tuple[int, str, dict]], Optional[str]]:
    """C2 账户键独占 + 降级明示（问题 H，2026-12-23）。

    返回 ``(conflict, degraded_warning)``：

    - 影子模式不绑定真实账户 → 不校验、不提示（``(None, None)``）；
    - 账户身份解析失败（``own_source == "degraded"``）→ ① WARNING；② 独立事务落
      决策事件（被 409 拦下也不丢留痕）；③ 返回横幅警告；④ 独占校验按 fail-closed
      处理（见 ``_check_account_conflict``）。
    """
    if is_shadow:
        return None, None
    degraded_warning = None
    if own_source == "degraded":
        degraded_warning = (
            "账户身份无法解析：本会话账户键降级为 %s。请%s后重启会话。"
            "为避免与其它运行中会话并发交易同一真实账户，账户独占检查已按 "
            "fail-closed 处理（存在其它运行中会话时拒绝启动）"
            % (own_key, _account_field_hint(session_engine(session))))
        logger.warning(
            "session %s account key degraded → %s (fail-closed exclusivity)",
            getattr(session, "id", None), own_key)
        # 独立事务落库：被 409 拦下时请求事务会回滚，事件必须留痕。
        _record_block_event_persisted(
            db, session.id, "account_key", degraded_warning, action="degraded")
    return _check_account_conflict(db, session, engines, own_key), degraded_warning


def _check_keyboard_conflict(
    db: Session,
    session: LiveSession,
    engines: Dict[int, LiveEngine],
    ack_keyboard_risk: bool,
) -> Optional[Tuple[int, str, dict]]:
    """C3 键鼠类互斥（tdx / ths）：默认**硬拦**，配置可退回软拦（ack 确认）。

    物理依据（2026-11-30 用户决策）：通达信 TQ 与同花顺 UI 两个通道的委托最终
    都要用鼠标/键盘操作**同一个桌面**，同时运行即「两个入口抢同一套键鼠」，
    底层 ``UI_AUTO_LOCK`` 只能串行化单次操作，挡不住焦点/误点与并发下单意图，
    所以平台内按资源的默认口径是硬拦，与缠论侧的互斥同档。

    语义：
    - ``tq_trade.keyboard_conflict_hard_block`` 缺省为 **True** → 一律 409（ack 也拒）；
    - 显式配 False → 软拦：未带 ``ack_keyboard_risk`` 返回 409 要求确认，带 ack
      放行并留 WARNING + 决策事件（异常场景的临时放行通道，默认不应打开）。
    """
    eng = session_engine(session)
    if eng not in KEYBOARD_ENGINES:
        return None
    peer = None
    for other in _occupied_sessions(db, engines, session.id).values():
        other_eng = session_engine(other)
        if other_eng in KEYBOARD_ENGINES and other_eng != eng:
            peer = other
            break
    if peer is None:
        return None
    hard_block = bool(
        (load_config().get("tq_trade") or {}).get(
            "keyboard_conflict_hard_block", True))
    payload = {
        "rule": "keyboard_exclusive",
        "engine": eng,
        "peer_engine": session_engine(peer),
        "occupied_by": _occupied_payload(peer),
        "hard_block": hard_block,
        "requires_ack": not hard_block,
    }
    message = (
        "键鼠档交易互斥：会话 %d「%s」（%s）正在运行，同时启动 %s 会抢同一个"
        "鼠标键盘桌面（物理上无法同时下单），已拒绝启动"
        % (peer.id, peer.name, session_engine(peer), eng)
    )
    if hard_block:
        logger.warning("键鼠档互斥硬拦：%s", message)
        _record_block_event_persisted(
            db, session.id, "keyboard_exclusive", message)
        return 409, message, payload
    if ack_keyboard_risk:
        logger.warning("键鼠互斥已确认放行（ack_keyboard_risk）：%s", message)
        _record_decision_event(
            db, session.id,
            gate="keyboard_exclusive", layer="live_gate", action="ack",
            param_name="peer_session", actual_value=float(peer.id), message=message,
        )
        return None
    _record_block_event_persisted(
        db, session.id, "keyboard_exclusive", message)
    return (
        409,
        message + "。键鼠软拦仍在生效：如确认风险，请携带 ack_keyboard_risk=true 重试",
        payload,
    )


def recommended_channel_warnings(
    db: Session,
    session: LiveSession,
    engines: Dict[int, LiveEngine],
) -> list:
    """C4 多账户并行提醒（不阻断）：同时运行多个不同账户的会话时给出建议。"""
    occupied = _occupied_sessions(db, engines, session.id)
    accounts = set()
    for other in occupied.values():
        key = getattr(other, "account_key", None) or (
            "engine:%s" % session_engine(other))
        accounts.add(key)
    if len(accounts) <= 1:
        return []
    return [
        "当前有 %d 个不同账户的会话并行运行（%s）。建议尽量在多台设备上分别操作，"
        "避免在同一个终端窗口误操作到其它账户。"
        % (len(accounts), "、".join(sorted(accounts)))
    ]


def params_drift_block_enabled() -> bool:
    """A7 参数漂移阻断开关（默认 false）：仅显式配置才把告警升级为 409。"""
    tq = load_config().get("tq_trade") or {}
    return bool(tq.get("params_drift_block", False)) if isinstance(tq, dict) else False


#: 回测 run 级覆盖字段（只影响那一次回测的成交/费用模拟，不落组合表）：
#: 与组合配置天然不相等，比对它们会制造假漂移，必须跳过。
_RUN_LEVEL_SNAPSHOT_FIELDS = frozenset({
    "fee_reserve_enabled", "bond_t0_enabled", "bond_lot_enabled",
    "daily_close_peak_enabled", "daily_loss_basis", "dividend_mode",
    "data_start_date", "adaptive_slippage_enabled", "slippage_impact_coef",
    "volume_limit_enabled", "volume_limit_ratio", "equity_cap",
})


def _norm_param(value) -> Optional[str]:
    """参数归一：数值统一 Decimal 归一后比较（'5' 与 '5.0' 等价），其余按 str。

    回测快照里数值以 str(repr/Decimal) 形式落库，当前值是 Decimal/float/int；
    直接字符串比较会出现 '5.0' != '5' 的假漂移，故先做数值归一。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return str(Decimal(text).normalize())
    except (ArithmeticError, TypeError, ValueError):
        return text


def _snapshot_exit_mode_pair(snapshot) -> tuple:
    """从快照取 (exit_mode, time_stop_bars)：缺键/非法值按 live（历史行为）。"""
    mode_raw = snapshot.get("exit_mode")
    mode = mode_raw if mode_raw in EXIT_MODES else "live"
    bars_raw = snapshot.get("time_stop_bars")
    try:
        bars = int(bars_raw) if bars_raw is not None else None
    except (TypeError, ValueError):
        bars = None
    if bars is not None and bars <= 0:
        bars = None
    return mode, bars


def _compute_binding_exit_mode_drift(db: Session, session) -> Optional[dict]:
    """E-12：运行组/拼盘绑定的退出模式漂移比对（无单条回测记录时）。

    运行组 ``backtest_run_groups.params_snapshot`` 与拼盘成员记录快照都冻结了
    回测时的 exit_mode/time_stop_bars；停止态会话没有运行态指标可看，这条口径
    差在启动前必须可见。与单记录比对同一条告警口径（默认告警不阻塞）。
    返回 None = 既未绑运行组也未绑拼盘。
    """
    group_id = getattr(session, "backtest_run_group_id", None)
    plan_id = getattr(session, "pairing_plan_id", None)
    if not group_id and not plan_id:
        return None
    base = {"backtest_record_id": None,
            "block_enabled": params_drift_block_enabled()}
    try:
        snaps = []  # [(来源标签, 快照 dict)]
        if group_id:
            base["backtest_run_group_id"] = int(group_id)
            group = (db.query(BacktestRunGroup)
                     .filter(BacktestRunGroup.id == int(group_id)).first())
            if group is None:
                return dict(base, checked=False, drifted=False, fields=[],
                            reason="绑定的回测运行组不存在")
            snap = _load_snapshot(getattr(group, "params_snapshot", None))
            if snap is not None:
                snaps.append(("运行组 %d" % int(group_id), snap))
        else:
            base["pairing_plan_id"] = int(plan_id)
            plan = (db.query(CapitalPairingPlan)
                    .filter(CapitalPairingPlan.id == int(plan_id)).first())
            if plan is None:
                return dict(base, checked=False, drifted=False, fields=[],
                            reason="绑定的拼盘不存在")
            rec_ids = set()
            plan_rec = getattr(plan, "backtest_record_id", None)
            if plan_rec:
                rec_ids.add(int(plan_rec))
            edges = (db.query(CapitalPairing)
                     .filter(CapitalPairing.pairing_plan_id == int(plan_id))
                     .all())
            for edge in edges:
                for rid in (getattr(edge, "lender_record_id", None),
                            getattr(edge, "borrower_record_id", None)):
                    if rid:
                        rec_ids.add(int(rid))
            if not rec_ids:
                return dict(base, checked=False, drifted=False, fields=[],
                            reason="拼盘未绑定回测记录快照")
            rows = (db.query(BacktestRecord)
                    .filter(BacktestRecord.id.in_(sorted(rec_ids))).all())
            for rec in rows:
                snap = _load_snapshot(getattr(rec, "params_snapshot", None))
                if snap is not None:
                    snaps.append(("成员记录 %d" % rec.id, snap))
        if not snaps:
            return dict(base, checked=False, drifted=False, fields=[],
                        reason="回测快照缺失（运行组/拼盘未落参数快照）")
        sess_mode, sess_bars, _ = resolve_session_exit_mode(session)
        fields = []
        seen = set()
        for source, snap in snaps:
            snap_mode, snap_bars = _snapshot_exit_mode_pair(snap)
            if snap_mode != sess_mode:
                key = ("exit_mode", snap_mode)
                if key not in seen:
                    seen.add(key)
                    fields.append({
                        "field": "exit_mode",
                        "snapshot": snap_mode,
                        "current": sess_mode,
                        "source": source,
                    })
                continue
            # 同模式才比天数（跨模式比天数只会重复报漂移、掩盖真实原因）
            if is_time_stop_mode(snap_mode) and is_time_stop_mode(sess_mode) \
                    and snap_bars != sess_bars:
                key = ("time_stop_bars", snap_bars)
                if key not in seen:
                    seen.add(key)
                    fields.append({
                        "field": "time_stop_bars",
                        "snapshot": None if snap_bars is None else str(snap_bars),
                        "current": None if sess_bars is None else str(sess_bars),
                        "source": source,
                    })
        return dict(base, checked=True, drifted=bool(fields), fields=fields,
                    reason="")
    except Exception:  # noqa: BLE001 — 比对失败只降级为未检查
        logger.warning("运行组/拼盘退出模式漂移比对失败（session %s）",
                       getattr(session, "id", None), exc_info=True)
        return dict(base, checked=False, drifted=False, fields=[],
                    reason="参数漂移比对失败")


def _load_snapshot(raw) -> Optional[dict]:
    """params_snapshot 解析（str/JSON），异常或非 dict 一律 None。"""
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def compute_params_drift(db: Session, session) -> Optional[dict]:
    """A7 参数绑定：比对绑定回测记录的 params_snapshot 与当前组合参数。

    返回 None = 会话未绑定回测记录；否则返回
    ``{backtest_record_id, portfolio_strategy_id?, checked, drifted, fields,
    block_enabled, reason}``。

    只比对快照中**存在**的 portfolio 级字段（``PARAMS_SNAPSHOT_FIELDS``），
    数值归一后比较；资金基准重置只改运行时现金/基准，不改组合配置，因此不会
    造成假漂移。**run 级覆盖字段**（回测时临时覆盖、不落组合表，如
    ``adaptive_slippage_enabled`` / ``volume_limit_ratio`` / ``equity_cap`` /
    ``dividend_mode``）一律跳过——它们与组合配置天然不等，比了就是假漂移。
    任何读取异常一律降级为 checked=False（绝不阻断启动）。
    """
    rec_id = getattr(session, "backtest_record_id", None)
    if not rec_id:
        # E-12（2026-12-24）：未绑单记录时不再直接返回 None——运行组/拼盘绑定
        # 同样冻结了退出模式快照，停止态会话启动前必须能看到这条口径差。
        return _compute_binding_exit_mode_drift(db, session)
    block_enabled = params_drift_block_enabled()
    base = {"backtest_record_id": int(rec_id), "block_enabled": block_enabled}
    try:
        rec = db.query(BacktestRecord).filter(BacktestRecord.id == rec_id).first()
        if rec is None:
            return dict(base, checked=False, drifted=False, fields=[],
                        reason="绑定的回测记录不存在")
        snapshot_raw = getattr(rec, "params_snapshot", None)
        if not snapshot_raw:
            return dict(base, checked=False, drifted=False, fields=[],
                        reason="回测记录缺少参数快照")
        snapshot = (json.loads(snapshot_raw) if isinstance(snapshot_raw, str)
                    else snapshot_raw)
        if not isinstance(snapshot, dict):
            return dict(base, checked=False, drifted=False, fields=[],
                        reason="参数快照格式异常")
        ps = db.query(PortfolioStrategy).filter_by(
            id=rec.portfolio_strategy_id).first()
        if ps is None:
            return dict(base, checked=False, drifted=False, fields=[],
                        reason="回测记录关联的组合策略不存在")
        try:
            from core.services.backtest_service import PARAMS_SNAPSHOT_FIELDS
        except Exception:  # noqa: BLE001 — 常量缺失时退化为「无可比对字段」
            PARAMS_SNAPSHOT_FIELDS = ()
        fields = []
        for name in PARAMS_SNAPSHOT_FIELDS:
            if name not in snapshot or name in _RUN_LEVEL_SNAPSHOT_FIELDS:
                continue
            if not hasattr(ps, name):
                continue
            old_raw = snapshot.get(name)
            new_raw = getattr(ps, name, None)
            if _norm_param(old_raw) != _norm_param(new_raw):
                fields.append({
                    "field": name,
                    "snapshot": None if old_raw is None else str(old_raw),
                    "current": None if new_raw is None else str(new_raw),
                })
        # 名额分配口径（2026-12-18）：open_rank_mode / 同行业上限在组合 JSON 侧配置，
        # 不在 ORM 列里，原漂移比对漏掉 → 回测用 industry 排序、实盘却按 code_order
        # 开仓，选出的股票不同却无任何提示。此处补比对，缺省按旧行为解释。
        # 只读告警，绝不改订单；params_drift_block=true 时与其它字段一样升级为阻断。
        try:
            from core.services.portfolio_settings import get_industry_settings
            snap_rank = snapshot.get("open_rank")
            if isinstance(snap_rank, dict):
                cur = get_industry_settings(ps.id)
                _rank_field_pairs = (
                    ("open_rank_mode", "mode",
                     lambda v: str(v or "code_order")),
                    ("open_rank_seed", "seed",
                     lambda v: int(v or 0)),
                    ("industry_rank_enabled", "industry_rank_enabled",
                     lambda v: bool(v)),
                    ("industry_max_per_industry", "industry_max_per_industry",
                     lambda v: int(v or 0)),
                )
                for cur_key, snap_key, norm in _rank_field_pairs:
                    # 旧快照缺该键 → 按「当时默认」解释，不制造假漂移
                    if snap_key not in snap_rank:
                        continue
                    old_raw = snap_rank.get(snap_key)
                    # seed=None 表示回测时未显式设种子（跟随代码默认），与当前
                    # 默认种子天然相等，比了会制造假漂移 → 跳过。
                    if snap_key == "seed" and old_raw is None:
                        continue
                    new_raw = cur.get(cur_key)
                    if norm(old_raw) != norm(new_raw):
                        fields.append({
                            "field": "open_rank." + snap_key,
                            "snapshot": None if old_raw is None else str(old_raw),
                            "current": None if new_raw is None else str(new_raw),
                        })
        except Exception:  # noqa: BLE001 — 比对失败只降级，不影响启动
            logger.debug("名额分配口径漂移比对失败（session %s）",
                         getattr(session, "id", None), exc_info=True)
        # 退出模式是会话级字段（不在 portfolio_strategies 表里），单独比对：
        # 回测记录冻结的模式 vs 本会话选的模式。旧快照缺键 = live（历史行为），
        # 因此存量绑定不会凭空产生假漂移。只读告警，params_drift_block=true
        # 时与其它字段一样升级为启动 409（理论/实盘口径必须一致时才该开）。
        try:
            snap_mode_raw = snapshot.get("exit_mode")
            snap_mode = (snap_mode_raw
                         if snap_mode_raw in EXIT_MODES else "live")
            sess_mode, sess_bars, _ = resolve_session_exit_mode(session)
            if snap_mode != sess_mode:
                fields.append({
                    "field": "exit_mode",
                    "snapshot": None if snap_mode_raw is None else str(snap_mode_raw),
                    "current": sess_mode,
                })
            # time_stop_bars 只在两端都处于时间止损模式（signal/hybrid）时才有
            # 可比意义：模式不同时天数天然不等（如快照 live=None vs 会话 hybrid=20，
            # 或子记录恒 live 的旧快照），再比一次会重复报漂移、把真实原因（模式
            # 不一致）掩盖成两条。跨模式只报 exit_mode，同模式才比天数。
            if is_time_stop_mode(snap_mode) and is_time_stop_mode(sess_mode):
                snap_bars_raw = snapshot.get("time_stop_bars")
                try:
                    snap_bars = (int(snap_bars_raw)
                                 if snap_bars_raw is not None else None)
                except (TypeError, ValueError):
                    snap_bars = None
                if snap_bars is not None and snap_bars <= 0:
                    snap_bars = None
                if snap_bars != sess_bars:
                    fields.append({
                        "field": "time_stop_bars",
                        "snapshot": (None if snap_bars_raw is None
                                     else str(snap_bars_raw)),
                        "current": None if sess_bars is None else str(sess_bars),
                    })
        except Exception:  # noqa: BLE001 — 比对失败只降级，不影响启动
            logger.debug("退出模式漂移比对失败（session %s）",
                         getattr(session, "id", None), exc_info=True)
        return dict(base, portfolio_strategy_id=rec.portfolio_strategy_id,
                    checked=True, drifted=bool(fields), fields=fields, reason="")
    except Exception:  # noqa: BLE001 — 比对失败只降级为未检查
        logger.warning("参数漂移比对失败（session %s）",
                       getattr(session, "id", None), exc_info=True)
        return dict(base, checked=False, drifted=False, fields=[],
                    reason="参数漂移比对失败")


def _backfill_live_daily_from_account_snapshots(
    db: Session, session_id: int, engine=None,
) -> int:
    """按账户历史快照回补 ``live_portfolio_daily`` 的过去交易日。

    仅单组合会话可用（账户总资产=该组合总资产）；多组合无法在不引入误差的
    前提下拆分到各组合，直接跳过。只补「今日之前、接缝日之后」且缺失的日期，
    不覆盖引擎/日终已写入的行。
    """
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    active = [l for l in links if (l.status or "active") == "active"] or links
    if len(active) != 1:
        return 0
    link = active[0]
    today = now_shanghai().date()
    day_q = (
        db.query(
            func.date(LiveAccountSnapshot.captured_at).label("d"),
            func.max(LiveAccountSnapshot.id).label("sid"),
        )
        .filter(LiveAccountSnapshot.live_session_id == session_id)
    )
    if link.seam_date is not None:
        day_q = day_q.filter(
            func.date(LiveAccountSnapshot.captured_at) >= link.seam_date.isoformat())
    day_rows = day_q.group_by(
        func.date(LiveAccountSnapshot.captured_at)).all()
    if not day_rows:
        return 0
    snap_ids = [int(row.sid) for row in day_rows]
    snaps = {
        int(s.id): s for s in
        db.query(LiveAccountSnapshot)
        .filter(LiveAccountSnapshot.id.in_(snap_ids)).all()
    }
    # 账户快照是真实账户口径；仅当它与会话虚拟账本对得上时才回补，避免把
    # 未纳入本会话的资金写成实盘曲线。
    if engine is not None:
        try:
            latest_snap = snaps[max(snaps)] if snaps else None
            latest_total = (
                latest_snap.total_asset if latest_snap is not None else None)
            portfolio_total = sum(
                (Decimal(str(p.account.cash or 0)) + p._holdings_value()
                 for p in (engine.ctx.portfolios or [])
                 if int(p.portfolio_id) == int(link.portfolio_strategy_id)),
                Decimal("0"),
            )
            if latest_total is not None and portfolio_total > 0:
                diff = abs(Decimal(str(latest_total)) - portfolio_total)
                if diff > max(Decimal("1000"), portfolio_total * Decimal("0.02")):
                    logger.warning(
                        "skip live_portfolio_daily backfill: account snapshot %s "
                        "vs session ledger %s mismatch (session %s portfolio %s)",
                        latest_total, portfolio_total, session_id,
                        link.portfolio_strategy_id)
                    return 0
        except Exception:  # noqa: BLE001 — 对账失败时宁可不回补
            logger.warning(
                "skip live_portfolio_daily backfill: alignment check failed "
                "(session %s)", session_id, exc_info=True)
            return 0
    existing = {
        row[0] for row in
        db.query(LivePortfolioDaily.trade_date).filter_by(
            live_session_id=session_id,
            portfolio_strategy_id=link.portfolio_strategy_id,
        ).all()
    }
    flows = (
        db.query(LiveCashFlow)
        .filter(
            LiveCashFlow.live_session_id == session_id,
            LiveCashFlow.portfolio_strategy_id == link.portfolio_strategy_id,
        )
        .all()
    )
    created = 0
    for row in day_rows:
        try:
            trade_date = date.fromisoformat(str(row.d))
        except (TypeError, ValueError):
            continue
        if trade_date >= today or trade_date in existing:
            continue
        snap = snaps.get(int(row.sid))
        if snap is None or snap.total_asset is None:
            continue
        total = Decimal(str(snap.total_asset))
        market_value = Decimal(str(snap.market_value or 0))
        cash = total - market_value
        net_flow = sum(
            Decimal(str(f.amount or 0)) for f in flows
            if f.flow_date is not None and f.flow_date <= trade_date)
        positions = (
            db.query(LiveAccountPositionSnapshot)
            .filter_by(snapshot_id=snap.id).all()
        )
        detail = [{
            "stock_code": p.stock_code,
            "quantity": int(p.quantity or 0),
            "market_value": (str(p.market_value)
                             if p.market_value is not None else None),
        } for p in positions if int(p.quantity or 0) > 0]
        db.add(LivePortfolioDaily(
            live_session_id=session_id,
            portfolio_strategy_id=link.portfolio_strategy_id,
            trade_date=trade_date,
            cash=cash,
            market_value=market_value,
            total_value=total,
            risk_value=total - net_flow,
            weight=Decimal("1"),
            position_count=len(detail),
            detail=json.dumps(detail, ensure_ascii=False),
        ))
        created += 1
    if created:
        db.commit()
        logger.info(
            "live_portfolio_daily backfilled from account snapshots: session=%s "
            "portfolio=%s rows=%s",
            session_id, link.portfolio_strategy_id, created)
    return created


# 启动前数据体检限流：体检只是告警，不能把启动请求卡在同步取数上。
# 实测掘金桥单只 /quote 约 8s，496 只全池串行约 66 分钟；期间 start_session
# 持有 _START_LOCK，会让其它会话的启动请求排队且无任何返回。
_START_HEALTH_MAX_CODES = 30
_START_HEALTH_TIME_BUDGET_SECONDS = 3.0

# 只读数据体检（健康总览 / GET /sessions/{id}/data-health）同样必须有预算：
# 这条路径此前未限流，会对每个会话逐只 /quote 扫全池（掘金桥单只 18–26s），
# 把 /api/system/health-overview 拖到 200s+ 且请求超时后线程不可取消，前端每
# 刷新一次就多一个大线程。这里的预算比启动更严（总览要聚合多个会话）。
_DATA_HEALTH_MAX_CODES = 30
_DATA_HEALTH_TIME_BUDGET_SECONDS = 2.0
# 同一会话体检结果缓存 TTL：前端 15–30s 轮询，命中缓存直接返回，避免重复扫。
_DATA_HEALTH_CACHE_TTL_SECONDS = 30.0
# 在跑标记的兜底过期时间：异常退出未清标记时不至于让该会话永远「进行中」。
_DATA_HEALTH_INFLIGHT_STALE_SECONDS = 180.0
# 去重标记以 session_id 为键（auto_fill 语义不同也不并发跑，统一让后来者拿
# 「进行中」）；结果缓存按 (session_id, auto_fill) 分开，避免补齐结果被误用。
_HEALTH_DEDUP_LOCK = threading.Lock()
_HEALTH_INFLIGHT: Dict[int, float] = {}
_HEALTH_CACHE: Dict[Tuple[int, bool], Tuple[float, dict]] = {}


def _chan_live_inflight_count(db: Session) -> int:
    """缠论实盘在途真实委托数（status=submitted 且 snapshot.execution_mode=live）。"""
    from core.models import ChanOrderSheet

    try:
        rows = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.status == "submitted").all())
    except Exception:
        return 0
    count = 0
    for r in rows:
        try:
            snap = json.loads(r.snapshot) if r.snapshot else {}
        except (ValueError, TypeError):
            snap = {}
        if str((snap or {}).get("execution_mode") or "").lower() == "live":
            count += 1
    return count


def start_session(
    db: Session,
    session_id: int,
    engines: Dict[int, LiveEngine],
    mode: str,
    db_session_factory=SessionLocal,
    dispatcher_cls=None,
    ack_keyboard_risk: bool = False,
    hold_until_registered: bool = False,
    allow_shared_signal_file: bool = False,
) -> Tuple[Optional[LiveEngine], Optional[LiveSession], Optional[Tuple]]:
    """启动 session 的业务体。

    返回 (engine, session, error)：
    - error 为 None 且 engine 非 None 表示成功：engine 已构造、heartbeat 通过、
      recover 已执行但尚未 start()，**未改 session 状态/未 commit**。由路由负责
      asyncio.create_task(engine.start())、engines[session_id]=engine、
      置 session.status=running + commit（注册先于 commit，闭合 B6 窗口）。
    - error 为 None 且 engine 为 None：幂等命中（session 已在跑），路由直接返回 ok running。
    - 否则 error = (http_status, message)。

    多会话并行（M1）：B6 全局限 1 已移除，改为资源互斥——tdx/ths 两个键鼠通道
    全平台唯一（_check_channel_conflict 同引擎独占 + _check_keyboard_conflict
    跨引擎默认硬拦），并与缠论实盘双向互斥（trade_mutex 分档占位）；
    iquant/goldminer 桥档按引擎独占，可与键鼠档并行；同组合挂多会话=复制交易
    （各会话独立虚拟账本，执行偏差用户自担）。

    ``hold_until_registered``：路由在「注册 ENGINES + 置 running 落库」之后再
    release_start_guard；单测/内部演练传 False（占位立即释放，不泄漏）。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None, None, (404, "资源不存在")
    # 安全防护 preflight（2026-11-28）：critical 安全问题阻拦新会话启动
    from core.services.security_guard import security_preflight
    sec_err = security_preflight(db)
    if sec_err is not None:
        return None, None, sec_err
    if session_id in engines:
        # 幂等：已在跑，直接返回（无 engine 新建，路由据此返回 ok running）
        return None, session, None
    # B5：执行模式需在资源冲突检查前确定——影子模式只读行情、不占真实通道/账户/键鼠
    execution_mode = getattr(session, "execution_mode", None) or "auto"
    is_shadow = execution_mode == "shadow"
    # 交易互斥（2026-11-30，用户决策：按「是否占用鼠键桌面」分档，双向闭环）：
    # 键鼠档（tdx/ths）与缠论键鼠在途真单互斥；桥档（iquant/goldminer）只与
    # **同引擎**在途真单互斥（同终端同账户）；两档互不阻塞。判定与占位在同一把
    # 锁内完成，占位保留到本会话注册 running 落库后才由路由 release_start_guard
    # 释放，因此缠论入口不可能在「检查通过→注册完成」的窗口里插进真单。
    eng_key = session_engine(session)
    tier = trade_mutex.TIER_NONE if is_shadow else trade_mutex.tier_of(eng_key)
    try:
        token = trade_mutex.reserve(
            owner="live:%s" % session_id, tier=tier, engine=eng_key,
            db_check=lambda: trade_mutex.chan_live_conflict(db, tier, eng_key),
            note="平台实盘会话 #%s「%s」(%s)" % (session_id, session.name, eng_key),
        )
    except trade_mutex.TradeGateBusy as busy:
        _record_block_event_persisted(db, session_id, "trade_mutex", busy.message)
        return None, session, (409, busy.message, busy.payload)
    try:
        engine, sess, error = _start_session_locked(
            db, session, engines, mode,
            db_session_factory=db_session_factory,
            dispatcher_cls=dispatcher_cls,
            ack_keyboard_risk=ack_keyboard_risk,
            execution_mode=execution_mode, is_shadow=is_shadow,
            allow_shared_signal_file=allow_shared_signal_file,
        )
    except Exception:
        trade_mutex.release(token)
        raise
    if error is not None or engine is None:
        trade_mutex.release(token)
        return engine, sess, error
    if not hold_until_registered:
        # 非路由调用方（单测/内部演练）没有「注册+commit」这一步，直接释放，
        # 避免占位泄漏到 TTL 后误挡其它入口。
        trade_mutex.release(token)
        return engine, sess, error
    # 成功且由路由负责注册：占位随引擎带到路由，注册+commit 之后再释放
    # （release_start_guard），闭合最后一段「已建引擎但 DB 还没 running」的窗口。
    try:
        engine._trade_mutex_token = token
    except Exception:  # noqa: BLE001 — 挂不上就退回 TTL 兜底
        trade_mutex.release(token)
    return engine, sess, error


def release_start_guard(engine) -> None:
    """释放 start_session 登记的交易互斥占位（路由在「注册+commit」之后调用）。

    幂等：未带占位（影子模式/幂等路径/启动失败）直接返回。
    """
    token = getattr(engine, "_trade_mutex_token", None) if engine is not None else None
    if not token:
        return
    try:
        trade_mutex.release(token)
    finally:
        try:
            engine._trade_mutex_token = None
        except Exception:  # noqa: BLE001
            pass


def _start_session_locked(
    db: Session,
    session: LiveSession,
    engines: Dict[int, LiveEngine],
    mode: str,
    *,
    db_session_factory,
    dispatcher_cls,
    ack_keyboard_risk: bool,
    execution_mode: str,
    is_shadow: bool,
    allow_shared_signal_file: bool = False,
) -> Tuple[Optional[LiveEngine], Optional[LiveSession], Optional[Tuple]]:
    """start_session 的临界区体（互斥占位已在调用方登记，返回语义完全相同）。"""
    session_id = int(session.id)
    # D3（2026-11-18）：建引擎前应用本会话待生效风控参数变更。
    # 无 pending 时行为与改动前逐字一致；应用失败不阻断启动（只告警）。
    try:
        apply_pending_changes(db, session_id)
    except Exception:  # noqa: BLE001
        logger.warning(
            "apply_pending_changes failed before start (session %s)",
            session_id, exc_info=True)
    # 会话退出模式（2026-12-24）：signal/hybrid 缺 time_stop_bars 直接拒绝启动，
    # 不再静默降级（signal=风控全关且无强制平仓，hybrid=退化成 live）。放在最前，
    # 保证任何通道/资源检查之前就给出可读原因。
    exit_mode_error = validate_session_exit_mode(session)
    if exit_mode_error is not None:
        logger.warning(
            "会话 %s 启动被拒（退出模式配置不全）：%s", session_id, exit_mode_error)
        _record_decision_event(
            db, session_id, gate="exit_mode", layer="live_gate",
            action="block", message=exit_mode_error,
        )
        return None, session, (400, exit_mode_error, {"rule": "exit_mode"})
    # 非法值回落 live 的启动期提示（不阻断，但必须让用户看见）
    exit_mode_notice = session_exit_mode_notice(session)
    # 外部信号独占（2026-12-25）：创建/编辑时只校验了「当时是否已有 running/stopping
    # 会话消费同一预警文件」；两个 stopped 会话可以先后创建，等真正启动时占用方
    # 才确定。这里在启动前再查一次，否则两个会话同时读同一预警文件 → 同一预警被
    # 重复下单。allow_shared_signal_file=true 时放行并落 WARNING（二次确认语义）。
    # 二次确认有两个来源：本次请求显式带了 ack，或会话级已落库（创建/编辑时确认过，
    # 含开机自启这条没有请求体的路径）——只要有过确认就仍放行并落 WARNING。
    allow_shared = bool(allow_shared_signal_file) or bool(
        getattr(session, "allow_shared_signal_file", False))
    signal_path = normalize_signal_file_path(
        getattr(session, "signal_file_path", None))
    signal_info = signal_file_conflict_info(
        db, signal_path, exclude_session_id=session_id)
    if signal_info is not None and not allow_shared:
        signal_msg = signal_file_conflict_message(signal_path, signal_info)
        logger.warning("会话 %s 启动被拒（预警文件独占）：%s", session_id, signal_msg)
        _record_decision_event(
            db, session_id, gate="signal_file_exclusive", layer="live_gate",
            action="block", message=signal_msg,
        )
        return None, session, (
            409, signal_msg,
            {
                "rule": "signal_file_exclusive",
                "signal_file_path": signal_path,
                "conflict_session_id": signal_info["id"],
                "conflict_session_name": signal_info["name"],
                "conflict_status": signal_info["status"],
            },
        )
    if signal_info is not None:
        logger.warning(
            "[external-signal] 会话 %s 启动：%s（已二次确认放行）",
            session_id, signal_file_conflict_message(signal_path, signal_info))
    # A1 运行中会话总量硬上限（显式常量，不用「四引擎各一」隐式推论）：
    # 本会话之外已有 MAX_ACTIVE_LIVE_SESSIONS 个占用 → 409。
    occupied = _occupied_sessions(db, engines, session_id)
    if len(occupied) >= MAX_ACTIVE_LIVE_SESSIONS:
        return None, session, (
            409,
            "同时运行的实盘会话已达上限 %d 个：请先停止不再需要的会话"
            % MAX_ACTIVE_LIVE_SESSIONS,
            {
                "rule": "session_limit",
                "limit": MAX_ACTIVE_LIVE_SESSIONS,
                "occupied_by": [_occupied_payload(o) for o in occupied.values()],
            },
        )
    # A7 参数绑定：与回测参数快照比对。默认只告警（WARNING + 决策事件），
    # 绝不阻断启动；tq_trade.params_drift_block=true 才升级为 409。
    drift = compute_params_drift(db, session)
    if drift and drift.get("drifted"):
        drift_msg = "参数漂移：当前组合参数与回测快照 #%d 不一致（%s）" % (
            drift["backtest_record_id"],
            "、".join(f["field"] for f in drift["fields"]) or "-",
        )
        logger.warning("会话 %s %s（%s）", session_id, drift_msg,
                       "阻断" if drift.get("block_enabled") else "仅告警")
        _record_decision_event(
            db, session_id, gate="params_drift", layer="live_gate",
            action="block" if drift.get("block_enabled") else "notify",
            message=drift_msg,
        )
        if drift.get("block_enabled"):
            return None, session, (
                409,
                drift_msg + "；参数漂移阻断已开启（tq_trade.params_drift_block=true），"
                "请先对齐参数后重试",
                {"rule": "params_drift", "fields": drift["fields"],
                 "backtest_record_id": drift["backtest_record_id"]},
            )
    # B6 资源互斥（M1 多会话并行）：THS 通道键鼠独占，其余通道（tdx/iquant）
    # 可并行；组合重叠允许（复制交易语义，各会话独立虚拟账本）。
    conflict = None if is_shadow else _check_channel_conflict(db, session, engines)
    if conflict is not None:
        return None, session, conflict

    # 空股票池预检（audit ⑯）：空池会让 BarPoller 静默订阅占位 000001.SZ 空转，
    # 无任何告警；alert 与 auto 两条路径都在此拦截（位于 build_engine 之前，
    # 不依赖交易通道在线）。
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    pool_codes: set = set()
    for link in links:
        ps = db.query(PortfolioStrategy).filter_by(
            id=link.portfolio_strategy_id).first()
        if ps is not None:
            pool_codes.update(resolve_stock_codes(db, ps.id))
    if not pool_codes:
        return None, session, (
            503,
            "股票池为空：可能缺少「实盘依赖基础配置」（组合策略/策略/公式/股票池）。"
            "请重新安装并勾选该依赖组；或先在组合策略中配置股票、检查股票池同步",
        )

    try:
        # B5：周期-执行语义组合校验——dynamic 与 14:50 提前收盘价互斥；配置非法值
        # 不再静默回退，直接在启动前拒绝并给出可见原因（不建引擎、不置 running）。
        period_mode_msg = period_sem.validate_session_mode(
            period_sem.raw_configured_mode(),
            bool(getattr(session, "advance_close_enabled", False)),
        )
        if period_mode_msg:
            return None, session, (
                400, period_mode_msg, {"rule": "period_signal_mode"})
        engine = build_engine(
            session_id, db, mode,
            db_session_factory=db_session_factory, dispatcher_cls=dispatcher_cls,
            engine=session_engine(session),
            execution_mode=execution_mode,
            signal_file_path=getattr(session, "signal_file_path", None),
            advance_close_enabled=bool(
                getattr(session, "advance_close_enabled", False)),
            advance_close_time=getattr(session, "advance_close_time", None),
            session_mismatch_risk=getattr(
                session, "intraday_mismatched_risk_enabled", None),
        )
    except RuntimeError as e:
        # make_dispatcher 对未知引擎键/依赖缺失（pywinauto 等）/路径账号未配置
        # 统一抛 RuntimeError；这里必须转成 503 可操作提示，不能漏成 500。
        return None, session, (503, str(e) or "交易通道未就绪")
    # 启动前探测通道在线：客户端未起/未登录直接拒绝，不建引擎、不置 running，
    # 避免「一点就成功、通道离线却无告警」。heartbeat() 本地 loopback 瞬时失败，
    # 不阻塞事件循环。
    if not engine.dispatcher.heartbeat():
        channel = getattr(engine.dispatcher, "channel", "")
        detail = getattr(engine.dispatcher, "last_error", "") or ""
        if channel == "alert":
            return None, session, (
                503,
                "通达信行情未就绪：请先启动并登录通达信客户端（%s）"
                % (detail or "未取到行情"),
            )
        if channel == "ths_ui":
            ths = ths_ui_config()
            return None, session, (
                503,
                "同花顺交易客户端未就绪：请先启动并登录「%s」（%s）"
                % (ths["window_title"], detail or "未找到交易窗口"),
            )
        if channel == "tdx_tq":
            return None, session, (
                503,
                "通达信交易未就绪：请先启动并登录通达信交易客户端（%s）"
                % (detail or "未检测到客户端登录账号"),
            )
        channel = getattr(engine.dispatcher, "channel", "")
        base_url = getattr(engine.dispatcher, "_base_url", "") or "未知"
        if channel in ("goldminer_bridge", "iquant_bridge"):
            # 分级提示：端口无监听 / 已监听但无响应 / 应答格式不符，三档可区分，
            # 避免把「桥没跑」与「桥卡在查询」混成一句「桥未启动」误导排查方向。
            reason = getattr(engine.dispatcher, "last_probe_error", None)
            return None, session, (
                503, bridge_probe_message(channel, reason, base_url))
        return None, session, (
            503,
            "桥未启动：%s— 请先在对应客户端加载并运行对应桥策略" % base_url,
        )
    # OCR 启动闸仅 direct 模式：file_builtin 下单不做 OCR 前置拒单（OCR 守卫在
    # 执行器 _execute_via_ui 里，失败落 results rejected 回执），无需阻断启动。
    if (getattr(engine.dispatcher, "channel", "") == "ths_ui"
            and getattr(engine.dispatcher, "execute_mode", "direct") == "direct"
            and not ths_ui_config()["captcha_ocr"]):
        return None, session, (
            503,
            "同花顺复制表格会触发验证码：请先在系统配置启用「验证码 OCR」再启动实盘",
        )
    preflight_err = preflight_signal_config(db, session_id, execution_mode)
    if preflight_err is not None:
        return None, session, preflight_err
    # C2 账户键独占（硬，跨引擎）：桥心跳成功后账户号已可确定，按「C1 引擎类型
    # → C2 账户键」顺序校验（C1 已在上方完成）。取不到账号时降级 engine:<key>。
    own_key, own_source = resolve_account_key(
        session_engine(session), engine.dispatcher)
    account_conflict, degraded_warning = _account_key_guard(
        db, session, engines, own_key, own_source, is_shadow)
    if account_conflict is not None:
        return None, session, account_conflict
    # C3 键鼠类互斥（tdx/ths）：默认软拦——未带 ack 返回 409 要求确认，带
    # ack_keyboard_risk 放行并留痕；config 可升级为硬拦（409，ack 也拒）。
    keyboard_conflict = (
        None if is_shadow
        else _check_keyboard_conflict(db, session, engines, ack_keyboard_risk))
    if keyboard_conflict is not None:
        return None, session, keyboard_conflict
    # 账户键落库（路由 commit 时随 status=running 一并持久化），供后续会话判定。
    # B5 影子模式不绑定真实账户，避免占住账户键。
    session.account_key = None if is_shadow else own_key
    session.account_key_source = None if is_shadow else own_source
    # C4 多账户并行提醒（不阻断）：随启动结果回传给前端做横幅。
    try:
        start_warnings = recommended_channel_warnings(db, session, engines)
    except Exception:  # noqa: BLE001
        start_warnings = []
    if degraded_warning is not None:
        # 降级明细进启动横幅（前端 start_warnings 直出），不静默。
        start_warnings.insert(0, degraded_warning)
    if exit_mode_notice:
        # 退出模式非法已回落 live：同样进启动横幅，避免「配了 hybrid 实际跑 live」
        start_warnings.insert(0, exit_mode_notice)
    # H1 拆单能力一致性：拆单仅通达信 TQ 实现；其它通道静默不拆会让「大额单
    # 一笔打满」与预期不符，这里在启动结果里明确软提示（不阻断启动）。
    channel = getattr(engine.dispatcher, "channel", "")
    for msg in split_channel_warnings(db, session_id, execution_mode, channel):
        start_warnings.append(msg)
        _record_decision_event(
            db, session_id, gate="split_order", layer="live_gate",
            action="unsupported", message=msg,
        )
    # F2 启动前数据体检（只读，不阻断启动）：检查本次会话策略周期在本地是否有
    # 最新数据；非盘中自动重读一次已落盘数据。缺数据时明确提示「需在通达信客户端
    # 补下载」，而不是等盘中新鲜度闸静默跳过。
    try:
        health_periods = sorted({
            getattr(st, "period", None)
            for _pid, st in _session_strategies(db, session_id)
            if getattr(st, "period", None)
        }) or ["1d"]
        health = run_health_check(
            engine.dispatcher, sorted(pool_codes), health_periods,
            auto_fill=True, calendar=getattr(engine, "_calendar", None),
            max_codes=_START_HEALTH_MAX_CODES,
            time_budget_seconds=_START_HEALTH_TIME_BUDGET_SECONDS,
            session_id=session_id,
        )["health"]
        # 只有「已检查项里确有异常」才告警/外发；抽样/预算截断（池 > 抽样上限时
        # 必然发生）按「未完成/抽样」提示即可，不判异常——否则 251 只的池每次启动
        # 都误报「实盘数据体检异常」（2026-11-23 实测 30 只全 ok 仍告警）。
        if health.get("abnormal"):
            msg = health_summary_text(health)
            start_warnings.append(msg)
            _record_decision_event(
                db, session_id, gate="data_health", layer="live_gate",
                action="notify", message=msg,
            )
            try:
                from core.services.notify_service import notify as _notify
                _notify("warn", "实盘数据体检异常", msg,
                        gate="data_health", trade_date=now_shanghai().date())
            except Exception:  # noqa: BLE001 — 通知失败不影响启动
                logger.debug("data health notify failed", exc_info=True)
        elif health.get("truncated"):
            # 已检查项全 ok、只是没覆盖全池：仅作启动提示，不落告警、不外发。
            start_warnings.append(health_summary_text(health))
    except Exception:  # noqa: BLE001 — 体检失败只告警，绝不阻断启动
        logger.warning("启动前数据体检失败 (session %s)", session_id, exc_info=True)
    setattr(engine, "start_warnings", start_warnings)
    if execution_mode != "alert":
        # 重启恢复：从 live_trades 重放虚拟持仓/虚拟现金（alert 无下单/成交）
        engine.recover(db)
        # 接缝日锚定：首次启动时把该组合的起账状态（虚拟现金/存量仓）显式落库，
        # 供增量回测「同起点同分母」续跑。已写定则不覆盖；失败不阻断启动。
        try:
            from core.services.incremental_backtest import capture_seam
            capture_seam(db, session_id, engine)
        except Exception:  # noqa: BLE001
            logger.warning(
                "incremental backtest: 接缝日捕获失败 (session %s)",
                session_id, exc_info=True)
    # A3 兜底一：用账户历史快照回补过去缺失的交易日（单组合、非 alert）。
    if execution_mode != "alert":
        try:
            _backfill_live_daily_from_account_snapshots(db, session_id, engine)
        except Exception:  # noqa: BLE001 — 历史回补失败不阻断启动
            db.rollback()
            logger.warning(
                "live_portfolio_daily historical backfill failed (session %s)",
                session_id, exc_info=True)
    # A3 兜底二：启动时补写当日组合资金快照。原本只在 14:30 日终写，会话若在
    # 14:30 前被停止就永远没有日序列；此处按 recover 后的账本先落一条，
    # 14:30 日终仍会 upsert 覆盖为收盘口径。失败不阻断启动。
    try:
        engine.backfill_daily_portfolio_snapshot()
    except Exception:  # noqa: BLE001
        logger.warning(
            "daily portfolio snapshot backfill on start failed (session %s)",
            session_id, exc_info=True)
    # 内置分钟下载**不在这里启动**：此时会话尚未注册进 ENGINES、DB 也还没置
    # running。由路由在「注册 + 置 running + commit」之后调用
    # maybe_start_minute_download（未运行实盘会话一律不启动）。
    return engine, session, None


def stop_session(
    db: Session,
    session_id: int,
    engines: Dict[int, LiveEngine],
) -> Optional[LiveEngine]:
    """停止 session 业务体：从注册表弹出引擎、改状态、commit。

    返回弹出的 engine（供路由 asyncio.create_task(engine.stop())）；session 不存在返回 None。
    **引擎的异步 stop() 由路由调度**（本函数同步，不碰事件循环）。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    engine = engines.pop(session_id, None)
    # 停止瞬间落最后一次运行态虚拟持仓快照：柜台对照修正只改内存账本，
    # 停止态若回到 live_trades 纯重放会重新显示已清仓幽灵仓。
    if engine is not None:
        try:
            save_session_position_snapshot(
                session_id, engine_virtual_positions(engine))
        except Exception:  # noqa: BLE001 — 展示缓存失败不得阻断停会话
            logger.warning("停止态持仓快照写入失败（session %s）",
                           session_id, exc_info=True)
    # 内置分钟下载：会话停止即随之停止（daemon + 停止事件 + 短 join）。
    stop_minute_download(session_id)
    # stopping 中间态（2026-11-16）：有引擎时先置 stopping（仍算占用，防「刚停就
    # 启另一会话」双开），等路由 asyncio 任务里 engine.stop() 收敛后再置 stopped；
    # 无引擎（已在停止/未运行）直接 stopped。只有 stopped 才释放 C1/C2 占用。
    set_session_status(
        session, "stopping" if engine is not None else "stopped",
        caller="stop_session", reason="有引擎→stopping；无引擎→stopped")
    session.stopped_at = datetime.now()
    db.commit()
    # 会话离开 ENGINES 后 watchdog 再也扫不到它：显式清监控态，否则停止前的
    # 告警（如 client_offline）会在 active_alarms 里永久挂红灯（2026-11-13 实证）。
    try:
        from core.engine.live.engine_watchdog import current_watchdog
        watchdog = current_watchdog()
        if watchdog is not None:
            watchdog.clear_session(session_id)
    except Exception:  # noqa: BLE001 — 观测清理失败不得影响停会话
        logger.exception("clear watchdog state failed (session %s)", session_id)
    return engine


def finalize_stopped(session_id: int, db_session_factory=SessionLocal) -> None:
    """引擎 stop() 收敛后的收尾：stopping → stopped，释放 C1/C2 占用。

    由路由的 asyncio 任务在 ``await engine.stop()``（含异常）后调用；用独立
    session，避免请求线程的 Session 已关闭。幂等：只处理 stopping。
    """
    db = db_session_factory()
    try:
        session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
        if session is not None and session.status == "stopping":
            set_session_status(
                session, "stopped", caller="finalize_stopped",
                reason="engine.stop() 已收敛")
            session.stopped_at = session.stopped_at or datetime.now()
            db.commit()
    except Exception:  # noqa: BLE001 — 收尾失败不得抛给调用方（下次启动会兜底）
        logger.exception("finalize_stopped failed (session %s)", session_id)
        db.rollback()
    finally:
        db.close()


_BASELINE_RESET_CALENDAR = None


def _baseline_reset_calendar():
    """重置窗口用的交易日历（懒加载单例）：主源掘金桥 /calendar，失败回退内置休市表。

    只在手工重置基准时调用（低频），不参与主循环；`is_trading_day` 内部按年缓存，
    桥离线时退化到 `BUILTIN_CLOSURES`，未知年份工作日 fail-open。
    """
    global _BASELINE_RESET_CALENDAR
    if _BASELINE_RESET_CALENDAR is None:
        from core.engine.live.calendar import (
            TradingCalendar, goldminer_calendar_provider,
        )
        _BASELINE_RESET_CALENDAR = TradingCalendar(goldminer_calendar_provider)
    return _BASELINE_RESET_CALENDAR


def _baseline_reset_window_allowed(
    now: datetime, calendar=None,
) -> Tuple[bool, str]:
    """资金基准重置时段闸：先判交易日，再判盘中；返回 (是否允许, 拒绝原因)。

    2026-11-16 起加交易日判据：非交易日直接拒绝（此前只说「盘中禁止」，周末/节假日
    会给出误导文案）。交易日仍禁用 09:15–11:30、13:00–15:00（含集合竞价与午盘），
    收盘后/盘前允许。日历不可用（桥离线且年份未收录）时告警并退化为只看时间窗——
    绝不因日历问题把真实交易日误挡。
    """
    cal = calendar if calendar is not None else _baseline_reset_calendar()
    try:
        if not cal.is_trading_day(now.date()):
            return False, "今天不是交易日：资金基准重置仅在交易日收盘后执行"
    except Exception:  # noqa: BLE001 — 日历不可用：告警后按时间窗判定
        logger.warning("重置窗口交易日判定失败（按时间窗继续）", exc_info=True)
    minutes = now.hour * 60 + now.minute
    if (
        (9 * 60 + 15 <= minutes < 11 * 60 + 30)
        or (13 * 60 <= minutes < 15 * 60)
    ):
        return False, "盘中禁止重置资金基准：请收盘后（15:00 之后）再操作"
    return True, ""


def _sync_running_ledger_to_baseline(
    db: Session,
    session_id: int,
    portfolio_id: int,
    engine,
    new_base: Decimal,
) -> Optional[dict]:
    """把运行中组合的内存账本对齐到新资金基准（2026-12-14 P0 修复）。

    根因：``reset_baseline`` 旧实现只写 DB 的 ``session.baseline_value`` 与风控
    锚点，未同步运行中引擎的 ``port.account.cash`` / ``initial_capital``；而仓位
    分配（``capital_base`` / ``_strategy_fund`` / ``_bar_equity``）读的正是这两个
    内存值。表现：盘中按 30 万起账 → 收盘重置 100 万 → 收盘后新信号仍按 30 万。

    口径（与 ``build_engine`` 启动切分完全同款）：
    - 权重 = 会话下各组合 ``ps.initial_capital``，用 ``split_baseline_amount``
      把 ``new_base`` 切分；多组合逐个调用本函数时各自只取自己那一份，
      不会每个组合都被写满 ``new_base``。
    - ``initial_capital = 本组合份额``；``cash = 份额 − 当前持仓市值``，
      使组合总净值（cash + 持仓）恰等于新基准份额。
    - 只改内存账本：不写 ``live_cash_flows``、不动 ``external_net_inflow``
      （否则污染风控分母）、不回写 DB 的 ``portfolio_strategies.initial_capital``。
    - 立即刷新 ``_bar_equity``，使下一批信号不等下一根 bar 即按新基准算。
    """
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    if not links:
        return None
    weights: List[float] = []
    pid_list: List[int] = []
    for link in links:
        ps = (
            db.query(PortfolioStrategy)
            .filter(PortfolioStrategy.id == link.portfolio_strategy_id)
            .first()
        )
        try:
            weight = float(getattr(ps, "initial_capital", 0) or 0)
        except (TypeError, ValueError):
            weight = 0.0
        pid_list.append(int(link.portfolio_strategy_id))
        weights.append(weight)

    amounts = split_baseline_amount(new_base, weights)
    share_by_pid = dict(zip(pid_list, amounts))
    if portfolio_id not in share_by_pid:
        return None

    ports = getattr(engine, "portfolios", None) or []
    port = next((p for p in ports
                 if getattr(p, "portfolio_id", None) == portfolio_id), None)
    if port is None:
        return None

    account = getattr(port, "account", None)
    if account is None:
        return None

    share = share_by_pid[portfolio_id]
    old_initial = Decimal(str(getattr(account, "initial_capital", 0) or 0)).quantize(Decimal("0.01"))
    old_cash = Decimal(str(getattr(account, "cash", 0) or 0)).quantize(Decimal("0.01"))
    try:
        holdings_value = Decimal(str(port._holdings_value())).quantize(Decimal("0.01"))
    except Exception:  # noqa: BLE001 — 桩/异常时按零持仓处理
        holdings_value = Decimal("0")

    account.initial_capital = share
    account.cash = (share - holdings_value).quantize(Decimal("0.01"))
    # 下一根 bar 会重算 _bar_equity；这里同步刷新让收盘后信号立即用新基数。
    try:
        port._bar_equity = Decimal(str(port.current_value())).quantize(Decimal("0.01"))
    except Exception:  # noqa: BLE001
        port._bar_equity = account.cash + holdings_value

    return {
        "portfolio_id": portfolio_id,
        "share": share,
        "holdings_value": holdings_value,
        "old_initial_capital": old_initial,
        "new_initial_capital": share,
        "old_cash": old_cash,
        "new_cash": account.cash,
    }


def _recalc_deferred_orders_to_baseline(
    db: Session,
    session_id: int,
    portfolio_id: int,
    engine,
    new_base: Decimal,
    share: Decimal,
    old_share: Decimal,
) -> dict:
    """按资金份额比例重算存量 deferred 买单数量（2026-12-14，显式选项）。

    背景：收盘后按柜台资产重置基准，但重置前已生成的 deferred 单数量锁定在
    旧账本口径（如 30 万），与新信号/回测口径脱节。本函数在重置时按
    ``新份额 / 旧份额`` 等比放大这些单，使存量与新信号同源。

    口径（与 ``Portfolio._signal_to_order`` 定量公式同源，见 reset_baseline 注释）：
    - 只重算 **BUY 且 signal_type ∈ {OPEN, ADD}** 的 deferred 单；卖出/止损/
      减仓量来自持仓、与资金基准无关，绝不放大。
    - 新量 = ``orig_quantity × share / old_share``，按 100 股整手向下取整；
      ``orig_quantity`` 首次重算时锚定原量，重复重置始终基于它 → 幂等不连乘。
    - 双写：DB ``LiveOrder.quantity`` + 运行中内存 ``OrderEvent.quantity``
      （按 ``_deferred_row_id`` 匹配；放行读内存单，重启 recover 读 DB 行）。
    - 审计：每笔写一条 ``LiveDecisionEvent``（gate=capital_baseline_recalc），
      记 requested_qty（原始）/ final_qty（新量）/ actual_value（份额比）。
    - 只缩不放已在 reset_baseline 保证（new_base ≤ 柜台总资产）。
    """
    result = {"recalced": 0, "old_qty_sum": 0, "new_qty_sum": 0, "scale": None}
    if old_share <= 0 or share <= 0 or share == old_share:
        return result
    scale = share / old_share
    result["scale"] = float(scale)

    rows = (
        db.query(LiveOrder)
        .filter(
            LiveOrder.live_session_id == session_id,
            LiveOrder.portfolio_strategy_id == portfolio_id,
            LiveOrder.status == "deferred",
        )
        .all()
    )
    # 内存单按 _deferred_row_id 建索引：放行读内存 quantity，必须同步改。
    mem_by_id = {}
    if engine is not None:
        for o in (getattr(engine, "_signal_bar_deferred", None) or []):
            rid = getattr(o, "_deferred_row_id", None)
            if rid is not None:
                mem_by_id[int(rid)] = o

    for o in rows:
        trade = (o.trade_type or "").upper()
        sig = (o.signal_type or "").upper()
        if trade != "BUY" or sig not in ("OPEN", "ADD"):
            continue
        orig = int(o.orig_quantity if o.orig_quantity is not None else (o.quantity or 0))
        if orig <= 0:
            continue
        if o.orig_quantity is None:
            o.orig_quantity = orig
        new_qty = int(orig * scale // 100) * 100
        if new_qty <= 0:
            continue
        old_qty = int(o.quantity or 0)
        o.quantity = new_qty
        mem = mem_by_id.get(int(o.id))
        if mem is not None:
            mem.quantity = new_qty
        result["recalced"] += 1
        result["old_qty_sum"] += old_qty
        result["new_qty_sum"] += new_qty
        db.add(LiveDecisionEvent(
            live_session_id=session_id,
            gate="capital_baseline_recalc", layer="capital_gate", action="recalc",
            portfolio_id=portfolio_id, strategy_id=o.strategy_id,
            stock_code=o.stock_code,
            bar_time=o.bar_time,
            param_name="baseline_share_ratio",
            param_value=float(scale),
            actual_value=float(scale),
            requested_qty=orig, final_qty=new_qty,
            message=("基准重置按份额比重算顺延买单：%s × %s = %s 股"
                     "（原 %s，整手向下）"
                     % (orig, round(float(scale), 4), new_qty, old_qty)),
        ))
    return result


def reset_baseline(
    db: Session,
    session_id: int,
    portfolio_id: int,
    value,
    engines: Optional[Dict[int, LiveEngine]] = None,
    note: Optional[str] = None,
    preserve_peak: bool = False,
    bump_baseline_version: bool = True,
    baseline_mode: Optional[str] = None,
    recalc_deferred: bool = False,
    old_base_override=None,
) -> Tuple[bool, Optional[Tuple]]:
    """收盘后重置资金基准 + 成套重锚风控锚点（2026-11-16）。

    规则（方案 §3.3/§3.4）：
    - 基准 = 真实账户总资产口径，**只缩不放**：填写值 > 真实总资产 → 400 拒绝；
      未填写 → 取当日真实总资产。
    - 成套重锚 ``peak_value`` / ``prev_close_value`` / ``_last_bar_total_value`` /
      ``_last_bar_date``（DB risk_state 与运行中内存同时更新）。
    - ``preserve_peak=True``（2026-11-26 盘后对账重锚）：峰值取
      ``max(旧峰值, 当前净值)``，**不回撤**，保住多日回撤/熔断的历史锚点。
    - **不清零** ``circuit_breaker_count``、**不解锁** manual_recovery、不改暂停/
      熔断挂起标志——只换基准，不伪装成「恢复」。
    - **绝不**写 ``live_cash_flows`` / 调 ``apply_cash_flow``（会污染
      ``external_net_inflow`` 与 ``risk_equity``）；只调整基准与审计。
    - 复位真实-虚拟偏差告警（``_equity_deviation_warned``），让新基准重新比对。
    - 基准版本 +1，旧 checkpoint 删除、接缝重设，防止旧 checkpoint 覆盖新基准。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    now = now_shanghai()
    allowed, reason = _baseline_reset_window_allowed(now)
    if not allowed:
        return False, (403, reason)
    link = (
        db.query(LiveSessionPortfolio)
        .filter(
            LiveSessionPortfolio.session_id == session_id,
            LiveSessionPortfolio.portfolio_strategy_id == portfolio_id,
        )
        .first()
    )
    if link is None:
        return False, (404, "会话未关联该组合")
    total = latest_account_total_asset(db, session_id)
    if value is not None:
        try:
            new_base = Decimal(str(value)).quantize(Decimal("0.01"))
        except (ArithmeticError, TypeError, ValueError):
            return False, (400, "资金基准须为数字")
        if new_base <= 0:
            return False, (400, "资金基准须大于 0")
        if total is not None:
            cap = Decimal(str(total)).quantize(Decimal("0.01"))
            if new_base > cap:
                return False, (
                    400,
                    "资金基准只缩不放：填写值 %s 超过真实总资产 %s，请填写 ≤ %s 的金额"
                    % (new_base, cap, cap),
                )
    else:
        if total is None:
            return False, (
                400, "取不到真实总资产：请显式填写资金基准（≤ 真实总资产）")
        new_base = Decimal(str(total)).quantize(Decimal("0.01"))

    # 当前净值：运行中取组合 risk_equity；否则退真实总资产/新基准。
    engine = (engines or {}).get(session_id)
    port = None
    if engine is not None:
        for p in (getattr(engine, "portfolios", None) or []):
            if getattr(p, "portfolio_id", None) == portfolio_id:
                port = p
                break
    cur_equity = None
    if port is not None:
        try:
            cur_equity = Decimal(str(port.risk_equity())).quantize(Decimal("0.01"))
        except Exception:  # noqa: BLE001
            cur_equity = None
    if cur_equity is None and total is not None:
        cur_equity = Decimal(str(total)).quantize(Decimal("0.01"))
    if cur_equity is None:
        cur_equity = new_base

    old_base = (old_base_override if old_base_override is not None
                else session_baseline_value(session))
    old_state: dict = {}
    try:
        old_state = json.loads(link.risk_state) if link.risk_state else {}
    except (TypeError, ValueError):
        old_state = {}
    if not isinstance(old_state, dict):
        old_state = {}
    old_peak = old_state.get("peak_value")
    old_prev = old_state.get("prev_close_value")
    old_seam_date = link.seam_date

    # 顺延单重算（显式选项）所需的份额信息：运行中取同步前账本，未运行取 DB 切分。
    account_initial_before = None
    baseline_weights_for_split: List[float] = []
    baseline_pid_list_for_split: List[int] = []

    # 成套锚点：只更新四个基准值，暂停/熔断标志与触发日原样保留。
    new_peak = cur_equity
    if preserve_peak:
        try:
            prev_peak = (Decimal(str(old_peak)).quantize(Decimal("0.01"))
                         if old_peak not in (None, "") else None)
        except (ArithmeticError, TypeError, ValueError):
            prev_peak = None
        if prev_peak is not None and prev_peak > new_peak:
            new_peak = prev_peak
    new_state = dict(old_state)
    new_state.setdefault("schema", 2)
    new_state["peak_value"] = str(new_peak)
    new_state["prev_close_value"] = str(cur_equity)
    new_state["last_bar_total_value"] = str(cur_equity)
    new_state["last_bar_date"] = now.date().isoformat()
    link.risk_state = json.dumps(new_state, ensure_ascii=False)

    # 运行中同步内存锚点 + 复位偏差告警，避免重启前继续用旧峰值/旧昨收。
    if port is not None:
        rm = getattr(port, "risk_manager", None)
        if rm is not None:
            rm.peak_value = new_peak
            rm.prev_close_value = cur_equity
            rm._last_bar_total_value = cur_equity
            rm._last_bar_date = now.date()
        try:
            engine._equity_deviation_warned = False
        except Exception:  # noqa: BLE001
            pass

        # 运行中账本对齐新基准（2026-12-14 P0）：上面的 cur_equity/锚点刻意用
        # 重置前的实际净值，这里再把内存 cash/initial_capital 平移到新基准份额，
        # 使收盘后的新信号按柜台总资产分配，而不再沿用启动时的旧基准。
        # 逐组合调用（reset_baseline_from_account）各自只同步自己那一份。
        # 捕获同步前的账本起账额，作顺延单重算的「旧份额」分母（运行中口径）。
        try:
            account_initial_before = Decimal(
                str(getattr(port.account, "initial_capital", 0) or 0)).quantize(Decimal("0.01"))
        except (ArithmeticError, TypeError, ValueError):
            account_initial_before = None
        ledger_sync = _sync_running_ledger_to_baseline(
            db, session_id, portfolio_id, engine, new_base)
        if ledger_sync is not None:
            logger.info(
                "运行中账本对齐新基准：会话 #%s 组合 #%s 份额 %s → cash %s/%s，"
                "起账 %s/%s（持仓 %s）",
                session_id, portfolio_id, ledger_sync["share"],
                ledger_sync["old_cash"], ledger_sync["new_cash"],
                ledger_sync["old_initial_capital"],
                ledger_sync["new_initial_capital"],
                ledger_sync["holdings_value"],
            )

    # 会话基准（live_capital 兼容列同步写，语义 = 实盘资金基准）。
    session.baseline_value = new_base
    session.live_capital = new_base
    session.baseline_mode = (
        baseline_mode or ("manual" if value is not None else "total_asset"))
    session.baseline_set_at = now
    # 会话级重置（多组合一次性）由 reset_baseline_from_account 调多次本函数：
    # 只让第一次递增版本，保证「一次人工操作 = 版本 +1」，审计行与顺延单标记同源。
    if bump_baseline_version:
        session.baseline_version = int(session.baseline_version or 0) + 1

    # 顺延单处理：先给全部单打基准版本留痕（``live_orders.baseline_version`` 审计用）。
    # 默认（recalc_deferred=False）：数量/价格一律不动——基准变更只影响新信号，
    # 存量单需人工放弃或重跑。显式开启 recalc_deferred=True 时，再把 BUY+OPEN/ADD
    # 的存量单按「新份额/旧份额」等比放大（见 _recalc_deferred_orders_to_baseline），
    # 使存量与新信号、与回测口径同源；卖出/止损/减仓量来自持仓，一律不动。
    deferred = (
        db.query(LiveOrder)
        .filter(
            LiveOrder.live_session_id == session_id,
            LiveOrder.portfolio_strategy_id == portfolio_id,
            LiveOrder.status == "deferred",
        )
        .all()
    )
    for order in deferred:
        if order.orig_quantity is None:
            order.orig_quantity = order.quantity
        order.baseline_version = session.baseline_version

    recalc_result = None
    if recalc_deferred and deferred:
        # 新份额：运行中由 _sync_running_ledger_to_baseline 算出并写入本组合账本；
        # 未运行则从 DB 按会话权重切分。旧份额：运行中取同步前的账本 initial_capital
        # （ledger_sync 已记录），未运行取重置前的会话基准切分。
        share = None
        old_share = None
        if port is not None and account_initial_before is not None:
            try:
                share = Decimal(str(getattr(port.account, "initial_capital", 0) or 0))
            except (ArithmeticError, TypeError, ValueError):
                share = None
            old_share = account_initial_before
        if share is None or old_share is None:
            # 未运行/无账本：按会话权重切分新基准与旧基准（与启动同款）。
            all_links = (
                db.query(LiveSessionPortfolio)
                .filter(LiveSessionPortfolio.session_id == session_id).all()
            )
            for lnk in all_links:
                ps = (db.query(PortfolioStrategy)
                      .filter(PortfolioStrategy.id == lnk.portfolio_strategy_id).first())
                try:
                    w = float(getattr(ps, "initial_capital", 0) or 0)
                except (TypeError, ValueError):
                    w = 0.0
                baseline_pid_list_for_split.append(int(lnk.portfolio_strategy_id))
                baseline_weights_for_split.append(w)
            new_split = split_baseline_amount(new_base, baseline_weights_for_split)
            old_base_for_split = (
                Decimal(str(old_base)).quantize(Decimal("0.01"))
                if old_base else Decimal(str(sum(baseline_weights_for_split)))
            )
            old_split = split_baseline_amount(old_base_for_split, baseline_weights_for_split)
            if portfolio_id in baseline_pid_list_for_split:
                idx = baseline_pid_list_for_split.index(portfolio_id)
                share = new_split[idx]
                old_share = old_split[idx]
        if share is not None and old_share is not None:
            recalc_result = _recalc_deferred_orders_to_baseline(
                db, session_id, portfolio_id, engine, new_base, share, old_share)
            if recalc_result["recalced"]:
                logger.info(
                    "存量顺延买单按份额比重算：会话 #%s 组合 #%s 比例 %s，"
                    "%s 笔 %s → %s 股",
                    session_id, portfolio_id, round(float(share / old_share), 4),
                    recalc_result["recalced"], recalc_result["old_qty_sum"],
                    recalc_result["new_qty_sum"],
                )

    # 旧 checkpoint 删除 + 接缝重设：确保增量回测不会把新基准覆盖回去。
    (
        db.query(IncrementalBacktestCheckpoint)
        .filter(
            IncrementalBacktestCheckpoint.session_id == session_id,
            IncrementalBacktestCheckpoint.portfolio_strategy_id == portfolio_id,
        )
        .delete(synchronize_session=False)
    )
    new_seam_date = now.date().isoformat()
    if port is not None:
        try:
            from core.services.incremental_backtest import capture_seam
            capture_seam(db, session_id, engine, today=now.date(),
                         force=True, portfolio_id=portfolio_id)
        except Exception:  # noqa: BLE001 — 接缝失败不阻断基准重置
            logger.exception("reset_baseline capture_seam failed (session %s)", session_id)
    else:
        # 未运行：清空接缝，下次启动 recover 后由 capture_seam 重新写定。
        link.seam_date = None
        link.seam_cash = None
        link.seam_positions_json = None
        link.seam_trade_cursor = 0
        new_seam_date = None

    db.add(LiveBaselineReset(
        live_session_id=session_id,
        portfolio_strategy_id=portfolio_id,
        old_baseline=Decimal(str(old_base)).quantize(Decimal("0.01")) if old_base else None,
        new_baseline=new_base,
        old_peak=Decimal(str(old_peak)) if old_peak is not None else None,
        new_peak=new_peak,
        old_prev_close=Decimal(str(old_prev)) if old_prev is not None else None,
        new_prev_close=cur_equity,
        old_seam_date=old_seam_date,
        new_seam_date=new_seam_date,
        baseline_version=session.baseline_version,
        note=note,
    ))
    db.commit()
    logger.info(
        "资金基准重置：会话 #%s 组合 #%s 基准 %s → %s，锚点重锚到 %s（版本 %s）",
        session_id, portfolio_id, old_base, new_base, cur_equity,
        session.baseline_version,
    )
    return True, None


def reset_baseline_from_account(
    db: Session,
    session_id: int,
    value=None,
    engines: Optional[Dict[int, LiveEngine]] = None,
    note: Optional[str] = None,
    preserve_peak: bool = False,
    recalc_deferred: bool = False,
) -> Tuple[bool, Optional[dict]]:
    """按**柜台总资产**重置整会话资金基准（2026-12-01 新增入口）。

    与逐组合 ``reset_baseline`` 的区别只在「谁来决定金额」：
      * ``value=None`` → 取柜台总资产（最近账户快照；无快照时实时探测一次通道）；
      * 显式 ``value`` → 仍只缩不放（> 柜台总资产直接 400）。
    金额口径是**总资产（可用资金 + 持仓市值），不是可用现金**——可用现金只够
    买多少，而仓位大小按总资产定，用可用现金作基准会让仓位与回测口径脱节。

    一次人工操作 = 版本 +1：多组合逐个重锚时只让第一个组合递增
    ``baseline_version``（``bump_baseline_version``），审计行与顺延单标记同源。
    顺延单数量不重算（只打版本留痕），页面提示需人工放弃或重跑。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    now = now_shanghai()
    allowed, reason = _baseline_reset_window_allowed(now)
    if not allowed:
        return False, (403, reason)
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    if not links:
        return False, (400, "该会话没有可重置的组合策略")

    total = latest_account_total_asset(db, session_id)
    total_source = "snapshot" if total is not None else None
    if total is None:
        # 无快照（会话从未跑过/当轮还没采到）：实时探测一次通道，只读不下单。
        preview, _error = account_preview_by_engine(
            db, session_engine(session), mode=getattr(session, "mode", None))
        if preview and preview.get("total_asset") is not None:
            total = float(preview["total_asset"])
            total_source = preview.get("source") or "live"
    if total is not None:
        total = Decimal(str(total)).quantize(Decimal("0.01"))

    if value is not None:
        try:
            new_base = Decimal(str(value)).quantize(Decimal("0.01"))
        except (ArithmeticError, TypeError, ValueError):
            return False, (400, "资金基准须为数字")
        if new_base <= 0:
            return False, (400, "资金基准须大于 0")
        if total is not None and new_base > total:
            return False, (
                400,
                "资金基准只缩不放：填写值 %s 超过柜台总资产 %s，请填写 ≤ %s 的金额"
                % (new_base, total, total),
            )
    else:
        if total is None:
            return False, (
                400, "取不到柜台总资产：请先让会话采到一次账户快照，或显式填写资金基准")
        new_base = total

    # 旧基准快照：多组合逐组合重置时，第一次会把 session.baseline_value 改成新值；
    # 重算存量单的「旧份额」必须对所有组合用同一份重置前基准，故循环前固定。
    old_base_snapshot = session_baseline_value(session)

    for idx, link in enumerate(links):
        ok_flag, error = reset_baseline(
            db, session_id, link.portfolio_strategy_id, new_base,
            engines=engines, note=note, preserve_peak=preserve_peak,
            bump_baseline_version=(idx == 0),
            baseline_mode="total_asset", recalc_deferred=recalc_deferred,
            old_base_override=old_base_snapshot,
        )
        if not ok_flag:
            return False, error

    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    status = capital_baseline_status(db, session_id, session_row=session)
    return True, {
        "session_id": session_id,
        "baseline_value": (
            float(session.baseline_value)
            if session is not None and session.baseline_value is not None else None),
        "baseline_version": (
            int(session.baseline_version or 0) if session is not None else 0),
        "baseline_set_at": (
            session.baseline_set_at.isoformat()
            if session is not None and session.baseline_set_at else None),
        "counter_total_asset": (
            float(total) if total is not None else None),
        "counter_total_asset_source": total_source,
        "capital_baseline": status,
        "status": "reset",
        "recalc_deferred": bool(recalc_deferred),
        "message": (
            "基准已按柜台总资产重置为 %s（生效时间 %s）；%s"
            % (_money_text(new_base),
               (session.baseline_set_at.isoformat()
                if session is not None and session.baseline_set_at else "-"),
               "存量 BUY 顺延买单已按新基准份额比重算（卖出单不变）"
               if recalc_deferred else
               "只影响新信号，存量顺延单不会重算，需放弃或重跑")),
    }


def reanchor_daily_baseline(
    db: Session,
    session_id: int,
    engines: Optional[Dict[int, LiveEngine]] = None,
) -> Tuple[bool, Optional[dict]]:
    """盘后对账重锚（2026-11-26，方案 B）：把当日真实/虚拟偏差一次性归零。

    与 ``reset_baseline`` 的差别：``peak_value`` 取 ``max(旧峰值, 当前净值)``，
    **不回撤**，多日回撤/熔断口径不变。仅收盘后可执行；同一交易日同一组合
    只执行一次（按 ``live_baseline_resets.note`` 的 ``daily-reanchor:日期`` 判重）。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    now = now_shanghai()
    allowed, reason = _baseline_reset_window_allowed(now)
    if not allowed:
        return False, (403, reason)
    snap = (
        db.query(LiveAccountSnapshot)
        .filter(LiveAccountSnapshot.live_session_id == session_id)
        .order_by(LiveAccountSnapshot.id.desc())
        .first()
    )
    captured = getattr(snap, "captured_at", None) if snap is not None else None
    if isinstance(captured, str):
        try:
            captured = datetime.fromisoformat(captured)
        except ValueError:
            captured = None
    if captured is None or captured.date() != now.date():
        return False, (409, "今日尚无账户快照：需先有当日真实总资产才能对账重锚")

    marker = "daily-reanchor:%s" % now.date().isoformat()
    links = (
        db.query(LiveSessionPortfolio)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    done: list = []
    skipped: list = []
    failed: list = []
    for link in links:
        exists = (
            db.query(LiveBaselineReset.id)
            .filter(
                LiveBaselineReset.live_session_id == session_id,
                LiveBaselineReset.portfolio_strategy_id == link.portfolio_strategy_id,
                LiveBaselineReset.note == marker,
            )
            .first()
        )
        if exists is not None:
            skipped.append(link.portfolio_strategy_id)
            continue
        ok, err = reset_baseline(
            db, session_id, link.portfolio_strategy_id, None,
            engines=engines, note=marker, preserve_peak=True,
        )
        if ok:
            done.append(link.portfolio_strategy_id)
        else:
            failed.append({"portfolio_id": link.portfolio_strategy_id, "error": err})
    if failed and not done:
        return False, (500, {"message": "对账重锚失败", "failed": failed})
    logger.info(
        "盘后对账重锚：会话 #%s 完成 %s，跳过 %s，失败 %s",
        session_id, done, skipped, failed,
    )
    return True, {
        "session_id": session_id,
        "date": now.date().isoformat(),
        "done": done,
        "skipped": skipped,
        "failed": failed,
    }


def account_preview_by_engine(
    db: Session,
    engine_key: str,
    mode: Optional[str] = None,
) -> Tuple[Optional[dict], Optional[Tuple]]:
    """A7 资金基准预览（GET /api/live/account-preview?engine=&mode=）。

    优先实时探测所选通道的账户资产（桥 /account、通达信 query_stock_asset、
    同花顺资金标签）；探测失败回退该引擎最近一次账户快照。返回
    ``{engine,mode,total_asset,available,captured_at,source}``，只读、不下单、不改账。

    2026-11-16 修（A6）：mode 不再固定 ``simulation``。显式传入优先；未传时取该
    引擎最近一条会话的实际 mode（兼容 NULL/历史会话的 `session_engine` 解析）——
    live/simulation 指向不同桥地址时，预览才不会取到错账户。
    """
    if engine_key not in ENGINES_META:
        return None, (400, "engine 非法，仅支持 %s" % " / ".join(ENGINES_META))
    effective_mode = mode if mode in ("simulation", "live") else None
    sessions = (
        db.query(LiveSession).order_by(LiveSession.id.desc()).all()
    )
    if effective_mode is None:
        for s in sessions:
            if session_engine(s) == engine_key:
                effective_mode = getattr(s, "mode", None) or "simulation"
                break
        else:
            effective_mode = "simulation"
    probe_error = ""
    try:
        dispatcher = make_dispatcher(engine_key, effective_mode, 0)
        if engine_key == "ths":
            rows = dispatcher.get_account()
            row = rows[0] if isinstance(rows, list) and rows else {}
        else:
            row = dispatcher.get_asset() or {}
        total = row.get("total_asset")
        if total is not None:
            available = row.get("available")
            return {
                "engine": engine_key,
                "mode": effective_mode,
                "total_asset": float(total),
                "available": float(available) if available is not None else None,
                "captured_at": now_shanghai().isoformat(),
                "source": "live",
            }, None
        probe_error = "通道未返回账户资产（客户端未登录/桥未运行）"
    except Exception as exc:  # noqa: BLE001 — 预览失败回退快照，不抛给前端
        probe_error = str(exc) or exc.__class__.__name__

    # 回退：该引擎最近一次会话的账户快照（事后查看/盘后预览）。
    for session in sessions:
        if session_engine(session) != engine_key:
            continue
        snap = (
            db.query(LiveAccountSnapshot)
            .filter(LiveAccountSnapshot.live_session_id == session.id)
            .order_by(LiveAccountSnapshot.id.desc())
            .first()
        )
        if snap is None:
            continue
        return {
            "engine": engine_key,
            "mode": effective_mode,
            "total_asset": (
                float(snap.total_asset) if snap.total_asset is not None else None),
            "available": (
                float(snap.available_cash)
                if getattr(snap, "available_cash", None) is not None else None),
            "captured_at": (
                snap.captured_at.isoformat() if snap.captured_at else None),
            "source": "snapshot",
            "warning": probe_error,
        }, None
    return None, (503, "取不到账户资产：%s" % (probe_error or "无可用数据"))


# ---------------------------------------------------------------------------
# 熔断手动恢复 / 桥状态
# ---------------------------------------------------------------------------

def recover_breaker(
    db: Session,
    session_id: int,
    portfolio_id: int,
    engines: Dict[int, LiveEngine],
    reason: Optional[str] = None,
    confirm: bool = False,
) -> Tuple[bool, Optional[str]]:
    """手动恢复某组合熔断（3 次转手动恢复后的人工恢复入口）。

    引擎运行中：engine.recover_breaker 负责内存态 + DB 双写；
    引擎未运行：只改 DB（下次 start → recover 读回 count=0 不补挂，组合正常）。
    D5（2026-11-18）：恢复原因写入 live_decision_events；已转手动恢复
    （count>=3 或 risk_state.manual_recovery）时必须显式 confirm=true。
    返回 (ok, error_message)。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return False, "资源不存在"
    link = db.query(LiveSessionPortfolio).filter_by(
        session_id=session_id, portfolio_strategy_id=portfolio_id,
    ).first()
    if link is None:
        return False, "该组合不在此 session 中"
    manual_recovery = int(link.circuit_breaker_count or 0) >= 3
    if not manual_recovery and link.risk_state:
        try:
            manual_recovery = bool(json.loads(link.risk_state).get("manual_recovery"))
        except (TypeError, ValueError):
            manual_recovery = False
    if manual_recovery and not confirm:
        return False, "该组合已转手动恢复，需二次确认（confirm=true）"
    engine = engines.get(session_id)
    if engine is not None:
        # 运行中：引擎方法负责内存 + DB 双写
        if not engine.recover_breaker(portfolio_id):
            return False, "该组合不在此 session 引擎中"
    else:
        # 未运行：只改 DB（下次 start → recover 只在 count>=3 转手动；count=0 不补挂）
        link.circuit_breaker_count = 0
        link.status = "active"
        # ⑤ 峰值口径与运行路径一致：默认不重锚（risk_state 里 peak 原样保留，
        # 回撤基准不变）；仅当配置显式开启时把峰值重锚到最近一次估值。
        if manual_reset_reanchor_enabled() and link.risk_state:
            try:
                state = json.loads(link.risk_state)
                last = state.get("last_bar_total_value")
                if last not in (None, 0, "0"):
                    state["peak_value"] = last
                    link.risk_state = json.dumps(state, ensure_ascii=False)
            except (TypeError, ValueError):
                logger.warning(
                    "recover_breaker: risk_state 解析失败，峰值保持原值 (session %s, "
                    "portfolio %s)", session_id, portfolio_id)
    # D5：恢复留痕（原因/时间/组合），本地单用户也保留审计链
    db.add(LiveDecisionEvent(
        live_session_id=session_id, gate="breaker_recover",
        layer="portfolio_risk", action="recover", bar_time=datetime.now(),
        portfolio_id=portfolio_id, param_name="recover",
        message=("手动恢复熔断 portfolio=%s reason=%s" % (
            portfolio_id, reason or ""))[:200],
    ))
    db.commit()
    return True, None


#: 账户风控更新接口的三态哨兵：键缺失=不改（与显式 null=清空区分）。
_UNSET = object()


def _account_risk_cleared(raw_state) -> set:
    """读 account_risk_state 里显式清空的阈值名（"留空=不设"标记）。

    身份判据必须是「键缺失=不改」与「显式 null=清空」可区分；DB 列 NULL 两者
    同形，故清空时额外在既有 state JSON 里写 cleared 清单（不加列/不迁移）。
    旧状态无该键 → 空集合，行为与改动前一致。
    """
    if not raw_state:
        return set()
    try:
        data = json.loads(raw_state) if isinstance(raw_state, str) else raw_state
    except (TypeError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    value = data.get("cleared")
    return {str(x) for x in value} if isinstance(value, (list, tuple)) else set()


def _account_risk_threshold_config(session_row, tq_cfg: Optional[dict]) -> dict:
    """账户级阈值启动配置：清空的不下发，其余沿用「列值 > 全局配置」。"""
    cleared = _account_risk_cleared(
        getattr(session_row, "account_risk_state", None))
    cfg: dict = {}
    if "max_drawdown" not in cleared:
        value = (getattr(session_row, "account_max_drawdown", None)
                 or (tq_cfg or {}).get("account_max_drawdown"))
        if value is not None:
            cfg["max_drawdown"] = value
    if "daily_loss_limit" not in cleared:
        value = (getattr(session_row, "account_daily_loss_limit", None)
                 or (tq_cfg or {}).get("account_daily_loss_limit"))
        if value is not None:
            cfg["daily_loss_limit"] = value
    return cfg


def _set_account_risk_cleared(session_row, cleared: set) -> None:
    """把 cleared 清单写回会话 state JSON（保留其余运行态字段）。"""
    state = {}
    raw = getattr(session_row, "account_risk_state", None)
    if raw:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(parsed, dict):
                state = parsed
        except (TypeError, ValueError):
            state = {}
    state["cleared"] = sorted(cleared)
    session_row.account_risk_state = json.dumps(state, ensure_ascii=False)


def account_risk_status(session_id: int,
                        engine: Optional[LiveEngine]) -> Optional[dict]:
    """D1/D2 账户级风控状态；引擎存在时带内存实时态。"""
    service = getattr(engine, "_account_risk", None) if engine is not None else None
    if service is None:
        return None
    return {
        "enabled": bool(service.enabled),
        "max_drawdown": (float(service.max_drawdown)
                         if service.max_drawdown is not None else None),
        "daily_loss_limit": (float(service.daily_loss_limit)
                             if service.daily_loss_limit is not None else None),
        "halted": bool(service.halted),
        "breaker_active": bool(service.breaker_active),
        "daily_pause_active": bool(service.daily_pause_active),
        "triggers": int(service.triggers or 0),
        "manual_recovery": bool(service.manual_recovery),
        "peak_value": (float(service.peak_value)
                       if service.peak_value is not None else None),
        "prev_close_value": (float(service.prev_close_value)
                             if service.prev_close_value is not None else None),
        "last_date": (service.last_date.isoformat()
                      if service.last_date is not None else None),
        "breaker_trigger_date": (
            service.breaker_trigger_date.isoformat()
            if service.breaker_trigger_date is not None else None),
    }


def update_account_risk(
    db: Session,
    session_id: int,
    payload: dict,
    engines: Dict[int, LiveEngine],
) -> Tuple[bool, object]:
    """配置账户级风控（D1/D2）。返回 (ok, error_or_data)。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")

    def _ratio(name: str):
        """三态解析：键缺失=不改（返回哨兵）；显式 null/空串=清空（返回 None）；
        数值=更新（校验 (0,1]）。"""
        if name not in payload:
            return _UNSET, None
        raw = payload.get(name)
        if raw is None or raw == "":
            return None, None
        try:
            value = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            return None, (400, "%s 非法" % name)
        if not (Decimal("0") < value <= Decimal("1")):
            return None, (400, "%s 需在 (0, 1] 区间" % name)
        return value, None

    max_dd, error = _ratio("max_drawdown")
    if error:
        return False, error
    daily_loss, error = _ratio("daily_loss_limit")
    if error:
        return False, error
    enabled = payload.get("enabled")
    if enabled is not None:
        session.account_risk_enabled = bool(enabled)
    cleared = _account_risk_cleared(session.account_risk_state)
    if max_dd is not _UNSET:
        # 显式 null → 写 NULL（不设该条线）；同时标记 cleared，避免下次启动
        # 按「从未配置」回落默认/全局阈值又把开仓拦下来。
        session.account_max_drawdown = max_dd
        if max_dd is None:
            cleared.add("max_drawdown")
        else:
            cleared.discard("max_drawdown")
    if daily_loss is not _UNSET:
        session.account_daily_loss_limit = daily_loss
        if daily_loss is None:
            cleared.add("daily_loss_limit")
        else:
            cleared.discard("daily_loss_limit")
    if max_dd is not _UNSET or daily_loss is not _UNSET:
        _set_account_risk_cleared(session, cleared)
    db.commit()
    engine = engines.get(session_id)
    if engine is not None:
        account_risk = getattr(engine, "_account_risk", None)
        if account_risk is not None:
            # 只把「本次确实提交」的阈值下发给引擎：未提交的保持当前值，
            # 显式 null 的传 None（清空）。
            kwargs = {}
            if max_dd is not _UNSET:
                kwargs["max_drawdown"] = max_dd
            if daily_loss is not _UNSET:
                kwargs["daily_loss_limit"] = daily_loss
            account_risk.apply_config(
                enabled=None if enabled is None else bool(enabled), **kwargs)
            account_risk.persist_state()
    return True, account_risk_status(session_id, engine) or {
        "enabled": bool(session.account_risk_enabled),
        "max_drawdown": (float(session.account_max_drawdown)
                         if session.account_max_drawdown is not None else None),
        "daily_loss_limit": (float(session.account_daily_loss_limit)
                             if session.account_daily_loss_limit is not None
                             else None),
        # 未运行：内存态不存在，字段补全为零值/None（前端统一显示「—」），
        # 避免保存后状态表整片空白。
        "halted": False,
        "running": False,
        "breaker_active": False,
        "daily_pause_active": False,
        "triggers": 0,
        "manual_recovery": False,
        "peak_value": None,
        "prev_close_value": None,
        "last_date": None,
        "breaker_trigger_date": None,
    }


def recover_account_risk(
    db: Session,
    session_id: int,
    reason: Optional[str],
    engines: Dict[int, LiveEngine],
) -> Tuple[bool, object]:
    """人工恢复账户级熔断（D1）；未运行会话只清状态列。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    engine = engines.get(session_id)
    account_risk = getattr(engine, "_account_risk", None) if engine else None
    if account_risk is not None:
        account_risk.recover(reason=reason)
    else:
        session.account_risk_state = None
        db.commit()
    return True, {"status": "recovered", "reason": reason}


def list_portfolio_daily(db: Session, session_id: int, days: int = 30):
    """A3：组合资金日序列（按日倒序；附账户合计行）。会话不存在返回 None。"""
    exists = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if exists is None:
        return None
    days = max(1, min(int(days or 30), 365))
    cutoff = date.today() - timedelta(days=days)
    rows = (
        db.query(LivePortfolioDaily)
        .filter(LivePortfolioDaily.live_session_id == session_id,
                LivePortfolioDaily.trade_date >= cutoff)
        .order_by(LivePortfolioDaily.trade_date.desc(),
                  LivePortfolioDaily.portfolio_strategy_id.asc())
        .all()
    )
    items = []
    for row in rows:
        items.append({
            "trade_date": row.trade_date.isoformat(),
            "portfolio_strategy_id": row.portfolio_strategy_id,
            "cash": float(row.cash) if row.cash is not None else None,
            "market_value": (float(row.market_value)
                             if row.market_value is not None else None),
            "total_value": (float(row.total_value)
                            if row.total_value is not None else None),
            "risk_value": (float(row.risk_value)
                           if row.risk_value is not None else None),
            "weight": float(row.weight) if row.weight is not None else None,
            "position_count": row.position_count,
            "detail": _loads_or_none(row.detail),
        })
    return items


def _loads_or_none(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# D3 待生效变更队列（2026-11-18）
# ---------------------------------------------------------------------------
# 组合级参数落在 portfolio_strategies；策略级风控参数落在 strategies。
PENDING_PORTFOLIO_FIELDS = ("max_drawdown", "daily_loss_limit")
PENDING_STRATEGY_FIELDS = ("stop_loss_ratio", "take_profit_ratio",
                           "trailing_stop_ratio")


def _pending_target(db: Session, session_id: int, portfolio_id: int,
                    strategy_id: Optional[int], field: str):
    """解析变更目标对象；返回 (obj, error)。"""
    if field not in PENDING_PORTFOLIO_FIELDS + PENDING_STRATEGY_FIELDS:
        return None, (400, "不支持的风控字段：%s" % field)
    link = db.query(LiveSessionPortfolio).filter_by(
        session_id=session_id, portfolio_strategy_id=portfolio_id).first()
    if link is None:
        return None, (404, "该组合不在此 session 中")
    if field in PENDING_PORTFOLIO_FIELDS:
        obj = db.query(PortfolioStrategy).filter_by(id=portfolio_id).first()
        if obj is None:
            return None, (404, "组合不存在")
        return obj, None
    if strategy_id is None:
        return None, (400, "策略级字段需提供 strategy_id")
    obj = db.query(Strategy).filter_by(
        id=int(strategy_id), portfolio_id=portfolio_id).first()
    if obj is None:
        return None, (404, "该策略不在此组合中")
    return obj, None


def _pending_ratio(raw):
    try:
        value = Decimal(str(raw))
    except Exception:  # noqa: BLE001
        return None, (400, "value 非法")
    if not (Decimal("0") <= value <= Decimal("1")):
        return None, (400, "value 需在 [0, 1] 区间")
    return value, None


def list_pending_changes(db: Session, session_id: int):
    """D3：待生效队列（含已应用/已放弃近 100 条）；会话不存在返回 None。"""
    exists = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if exists is None:
        return None
    rows = (
        db.query(LiveSessionPendingChange)
        .filter(
            LiveSessionPendingChange.live_session_id == session_id,
            # H2 拆单补发行通过 split-remainders 接口展示，不混入参数队列
            LiveSessionPendingChange.field != "split_remainder",
        )
        .order_by(LiveSessionPendingChange.id.desc())
        .limit(100)
        .all()
    )
    return [{
        "id": row.id,
        "scope": "session" if row.portfolio_strategy_id is None else "portfolio",
        "portfolio_strategy_id": row.portfolio_strategy_id,
        "strategy_id": row.strategy_id,
        "field": row.field,
        "old_value": row.old_value,
        "new_value": row.new_value,
        "status": row.status,
        "note": row.note,
        "created_at": _iso_utc(row.created_at),
        "applied_at": _iso_utc(row.applied_at),
    } for row in rows]


def enqueue_pending_change(db: Session, session_id: int, payload: dict,
                           engines: Dict[int, LiveEngine]):
    """入队/立即应用一条风控参数变更；返回 (ok, data_or_error)。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    try:
        portfolio_id = int(payload.get("portfolio_strategy_id"))
    except (TypeError, ValueError):
        return False, (400, "portfolio_strategy_id 非法")
    field = str(payload.get("field") or "").strip()
    strategy_id = payload.get("strategy_id")
    if strategy_id is not None:
        try:
            strategy_id = int(strategy_id)
        except (TypeError, ValueError):
            return False, (400, "strategy_id 非法")
    value, error = _pending_ratio(payload.get("value"))
    if error:
        return False, error
    target, error = _pending_target(
        db, session_id, portfolio_id, strategy_id, field)
    if error:
        return False, error
    old_value = getattr(target, field, None)
    note = payload.get("note")
    running = (session_id in engines
               or session.status in ("running", "stopping"))
    if running:
        query = db.query(LiveSessionPendingChange).filter(
            LiveSessionPendingChange.live_session_id == session_id,
            LiveSessionPendingChange.portfolio_strategy_id == portfolio_id,
            LiveSessionPendingChange.field == field,
            LiveSessionPendingChange.status == "pending",
        )
        query = (query.filter(LiveSessionPendingChange.strategy_id == strategy_id)
                 if strategy_id is not None
                 else query.filter(LiveSessionPendingChange.strategy_id.is_(None)))
        row = query.first()
        if row is None:
            row = LiveSessionPendingChange(
                live_session_id=session_id,
                portfolio_strategy_id=portfolio_id,
                strategy_id=strategy_id, field=field,
            )
            db.add(row)
        row.old_value = None if old_value is None else str(old_value)
        row.new_value = str(value)
        row.note = note
        row.status = "pending"
        row.applied_at = None
        db.commit()
        return True, {
            "id": row.id, "field": field, "old_value": row.old_value,
            "new_value": row.new_value, "status": "pending",
            "effective_at": "next_start",
            "message": "会话运行中：已加入待生效队列，下次启动生效",
        }
    # 未运行：立即应用并留一条 applied 审计
    setattr(target, field, value)
    row = LiveSessionPendingChange(
        live_session_id=session_id, portfolio_strategy_id=portfolio_id,
        strategy_id=strategy_id, field=field,
        old_value=None if old_value is None else str(old_value),
        new_value=str(value), note=note, status="applied",
        applied_at=datetime.now(),
    )
    db.add(row)
    db.commit()
    logger.info("pending change applied immediately (session %s, %s=%s)",
                session_id, field, value)
    return True, {
        "id": row.id, "field": field,
        "old_value": row.old_value, "new_value": row.new_value,
        "status": "applied", "effective_at": "now",
        "message": "会话未运行：已立即生效",
    }


def discard_pending_change(db: Session, session_id: int, change_id: int,
                           engines: Dict[int, LiveEngine]):
    """放弃一条 pending 变更（不改参数，保留审计）。"""
    row = db.query(LiveSessionPendingChange).filter_by(
        id=change_id, live_session_id=session_id).first()
    if row is None:
        return False, (404, "资源不存在")
    if row.status != "pending":
        return False, (400, "仅 pending 状态可放弃")
    row.status = "discarded"
    db.commit()
    return True, {"id": row.id, "status": "discarded"}


def list_split_remainders(db: Session, session_id: int):
    """H2：待补发的拆单剩余快照（停会话时写入，逐条可补发）。"""
    exists = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if exists is None:
        return None
    rows = (
        db.query(LiveSessionPendingChange)
        .filter(
            LiveSessionPendingChange.live_session_id == session_id,
            LiveSessionPendingChange.field == "split_remainder",
            LiveSessionPendingChange.status == "pending",
        )
        .order_by(LiveSessionPendingChange.id.asc())
        .all()
    )
    items = []
    for row in rows:
        code, _, signal_name = (row.old_value or "").partition("|")
        parts = (row.new_value or "").split("|")
        if len(parts) < 2 or not code:
            continue
        try:
            qty = int(parts[1])
        except (TypeError, ValueError):
            continue
        price = None
        if len(parts) > 2 and parts[2]:
            try:
                price = float(Decimal(parts[2]))
            except (ArithmeticError, TypeError, ValueError):
                price = None
        items.append({
            "id": row.id,
            "portfolio_strategy_id": row.portfolio_strategy_id,
            "strategy_id": row.strategy_id,
            "stock_code": code,
            "trade_type": parts[0],
            "quantity": qty,
            "price": price,
            "signal_type": parts[3] if len(parts) > 3 else "",
            "period": parts[4] if len(parts) > 4 else "",
            "signal_name": signal_name,
            "created_at": _iso_utc(row.created_at),
        })
    return items


def list_gate_snapshots(db: Session, session_id: int, days: int = 30):
    """E2：每日门控快照（按日倒序）。会话不存在返回 None。"""
    exists = db.query(LiveSession.id).filter(LiveSession.id == session_id).first()
    if exists is None:
        return None
    days = max(1, min(int(days or 30), 365))
    cutoff = date.today() - timedelta(days=days)
    rows = (
        db.query(LiveGateSnapshot)
        .filter(LiveGateSnapshot.live_session_id == session_id,
                LiveGateSnapshot.snap_date >= cutoff)
        .order_by(LiveGateSnapshot.snap_date.desc(),
                  LiveGateSnapshot.portfolio_strategy_id.asc())
        .all()
    )
    items = []
    for row in rows:
        items.append({
            "id": row.id,
            "snap_date": (row.snap_date.isoformat()
                          if row.snap_date is not None else None),
            "portfolio_id": row.portfolio_strategy_id,
            "benchmark_index": row.benchmark_index,
            "gate_engine": row.gate_engine,
            "direction": row.direction,
            "strength": row.strength,
            "as_of": row.as_of.isoformat() if row.as_of is not None else None,
        })
    return items


def reorder_split_remainders(
    db: Session, session_id: int, engine: LiveEngine,
    change_ids: Optional[list] = None,
):
    """H2：一键补发拆单剩余量（须运行中引擎；逐笔重走完整提交链）。

    返回 ``(data, error)``；成功补发的行置 applied，被闸门拦截/失败的行保留
    pending 便于人工处理后重试。
    """
    items = list_split_remainders(db, session_id)
    if items is None:
        return None, (404, "资源不存在")
    if change_ids:
        try:
            wanted = {int(i) for i in change_ids}
        except (TypeError, ValueError):
            return None, (400, "change_ids 必须为整数数组")
        items = [i for i in items if i["id"] in wanted]
    if not items:
        return None, (400, "没有待补发的拆单剩余量")
    payload = engine.reorder_split_remainders([dict(i) for i in items])
    results = payload.get("results") or []
    applied_ids = [
        r["id"] for r in results
        if r.get("status") == "accepted" and r.get("id") is not None
    ]
    if applied_ids:
        (
            db.query(LiveSessionPendingChange)
            .filter(LiveSessionPendingChange.id.in_(applied_ids))
            .update(
                {LiveSessionPendingChange.status: "applied",
                 LiveSessionPendingChange.applied_at: datetime.now()},
                synchronize_session=False,
            )
        )
    accepted = len(applied_ids)
    _record_decision_event(
        db, session_id, gate="split_reorder", layer="live_gate",
        action="submit" if accepted else "skip",
        message="拆单剩余补发：提交 %d 笔，成功 %d 笔，剩余 %d 笔"
                % (len(results), accepted, len(results) - accepted),
    )
    db.commit()
    remaining = (
        db.query(func.count(LiveSessionPendingChange.id))
        .filter(
            LiveSessionPendingChange.live_session_id == session_id,
            LiveSessionPendingChange.field == "split_remainder",
            LiveSessionPendingChange.status == "pending",
        )
        .scalar() or 0
    )
    return {
        "results": results,
        "accepted": accepted,
        "remaining": int(remaining),
    }, None


def apply_pending_changes(db: Session, session_id: int) -> int:
    """启动建引擎前应用本会话全部 pending 变更；返回应用条数。

    两类行共用同一张队列表：
    - ``portfolio_strategy_id IS NULL``：B1/A4 会话配置变更（engine/execution_mode/
      portfolio_ids/资金池等），值为 JSON；先应用，保证随后建的引擎读到新配置；
    - 非空：D3 风控参数变更（Decimal 比例），沿用原逻辑。
    """
    rows = (
        db.query(LiveSessionPendingChange)
        .filter(
            LiveSessionPendingChange.live_session_id == session_id,
            LiveSessionPendingChange.status == "pending",
            # H2 拆单剩余补发行单独消费，不参与参数应用
            LiveSessionPendingChange.field != "split_remainder",
        )
        .order_by(LiveSessionPendingChange.id.asc())
        .all()
    )
    applied = 0
    session_rows = [r for r in rows if r.portfolio_strategy_id is None]
    param_rows = [r for r in rows if r.portfolio_strategy_id is not None]
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    for row in session_rows:
        if session is None or row.field not in SESSION_NEXT_START_FIELDS:
            row.status = "discarded"
            logger.warning(
                "session pending change discarded (session %s id=%s field=%s)",
                session_id, row.id, row.field)
            continue
        try:
            value = json.loads(row.new_value)
        except (TypeError, ValueError):
            row.status = "discarded"
            logger.warning(
                "session pending change invalid value (session %s id=%s field=%s)",
                session_id, row.id, row.field)
            continue
        try:
            _apply_session_field(db, session, row.field, value)
        except Exception:  # noqa: BLE001 — 单条失败不阻断启动
            row.status = "discarded"
            logger.warning(
                "session pending change apply failed (session %s id=%s field=%s)",
                session_id, row.id, row.field, exc_info=True)
            continue
        row.status = "applied"
        row.applied_at = datetime.now()
        applied += 1
    for row in param_rows:
        target, error = _pending_target(
            db, session_id, row.portfolio_strategy_id,
            row.strategy_id, row.field)
        if error or row.new_value is None:
            row.status = "discarded"
            logger.warning(
                "pending change discarded (session %s id=%s field=%s): %s",
                session_id, row.id, row.field, error)
            continue
        try:
            value = Decimal(str(row.new_value))
        except Exception:  # noqa: BLE001
            row.status = "discarded"
            continue
        setattr(target, row.field, value)
        row.status = "applied"
        row.applied_at = datetime.now()
        applied += 1
    db.commit()
    if applied:
        logger.info("pending changes applied before start (session %s): %d",
                    session_id, applied)
    return applied


# ---------------------------------------------------------------------------
# M2 全局应急开关（2026-11-18）
# ---------------------------------------------------------------------------
def get_emergency(db: Session) -> dict:
    """全局应急开关状态（表/行缺失 = 关闭）。"""
    row = db.query(LiveGlobalSwitch).filter(LiveGlobalSwitch.id == 1).first()
    if row is None:
        return {"halt_new_positions": False, "reason": None, "operator": None,
                "updated_at": None}
    return {
        "halt_new_positions": bool(row.halt_new_positions),
        "reason": row.reason,
        "operator": row.operator,
        "updated_at": _iso_utc(row.updated_at),
    }


def set_global_halt(db: Session, halted: bool, reason: Optional[str],
                    operator: Optional[str],
                    engines: Dict[int, LiveEngine]) -> dict:
    """写入全局开关并即时同步所有运行中引擎（无需等 30s 刷新）。"""
    row = db.query(LiveGlobalSwitch).filter(LiveGlobalSwitch.id == 1).first()
    if row is None:
        row = LiveGlobalSwitch(id=1)
        db.add(row)
    row.halt_new_positions = bool(halted)
    row.reason = reason
    row.operator = operator
    row.updated_at = datetime.now()
    db.commit()
    for engine in (engines or {}).values():
        setter = getattr(engine, "set_global_halt", None)
        if setter is not None:
            try:
                setter(bool(halted))
            except Exception:  # noqa: BLE001
                logger.warning("sync global halt to engine failed", exc_info=True)
    return get_emergency(db)


def liquidate_all(db: Session, confirm: Optional[str], reason: Optional[str],
                  engines: Dict[int, LiveEngine],
                  operator: Optional[str] = None,
                  dry_run: bool = False,
                  clear_mode: str = "rules",
                  auction: bool = False,
                  session_ids=None):
    """M2 一键全平 / 一键清仓：需显式 confirm=LIQUIDATE；仅运行中会话。

    `clear_mode="rules"`（默认）：既有「紧急全平」，按虚拟持仓整仓走完整闸门链；
    `clear_mode="counter_available"`：「一键清仓」，按柜台快照真实可卖量定量并
    跳过平台虚拟 T+1/在途等账本闸门（交易日历/收盘顺延/发桥/认领保留）。
    `auction=True`：盘前（交易日 09:15 前）调用时把这批清仓卖单挂成「上一交易日
    收盘后顺延的日线卖单」，由 09:15 盘前集合竞价以跌停保护价放行；09:15 后调用
    等同常规即时提交。
    `session_ids`：可选会话 ID 数组（定向推送到勾选的交易引擎）。缺省/None 保持
    原有「全部运行中会话」语义。**传数组时服务端逐一复核**：会话须在引擎注册表
    （运行中）且引擎在线态为 True（`_live_bridge_online`，只读内存心跳、不新发
    阻塞探针），离线/未知会话返回明确 error 不推送，防止前端在线状态过期后误发。
    空数组视为非法参数，绝不回退成「全平全部会话」。
    `dry_run=True` 只算不报单（不写 live_orders、不改持仓资金），返回结构不变；
    口令校验对 dry-run 同样生效，避免被当无害探针滥用。
    返回的每个会话明细含 submitted / blocked / deferred / errors / skipped /
    details，计数来自提交链三态真实返回值（闸门拦截与顺延不再算作提交成功）。
    """
    if str(confirm or "") != "LIQUIDATE":
        return False, (400, "高危操作：需 confirm=LIQUIDATE 显式确认")
    mode = str(clear_mode or "rules").strip().lower()
    # 非法清仓口径必须显式拒绝：静默回退 rules 会让拼错参数的一次点击
    # 按「按规则紧急全平」执行，与操作者意图相反且没有提示。
    if mode not in ("rules", "counter_available"):
        return False, (400, "非法 clear_mode=%r（仅支持 rules / counter_available）"
                       % clear_mode)
    selected = None
    if session_ids is not None:
        if isinstance(session_ids, (str, bytes)) or not isinstance(
                session_ids, (list, tuple, set)):
            return False, (400, "session_ids 须为会话 ID 数组")
        try:
            selected = {int(x) for x in session_ids}
        except (TypeError, ValueError):
            return False, (400, "session_ids 含非法会话 ID")
        if not selected:
            return False, (400, "请至少勾选一个在线交易引擎（session_ids 不能为空）")
    registry = engines or {}
    results = []
    if selected is not None:
        for sid in sorted(selected):
            if sid not in registry:
                results.append({
                    "session_id": sid, "submitted": 0, "blocked": 0,
                    "deferred": 0, "errors": 0, "skipped": 0,
                    "error": "会话未运行（无运行态引擎），未推送清仓指令",
                })
    for session_id, engine in list(registry.items()):
        if selected is not None:
            if session_id not in selected:
                continue
            # 定向推送必须服务端复核在线：前端 30s 轮询的在线徽章可能已过期，
            # 引擎离线时宁可显式拒绝并回报，不把清仓指令推给不可用通道。
            if _live_bridge_online(engine) is not True:
                results.append({
                    "session_id": session_id, "submitted": 0, "blocked": 0,
                    "deferred": 0, "errors": 0, "skipped": 0,
                    "error": "交易引擎离线或在线状态未知，未推送清仓指令",
                })
                continue
        fn = getattr(engine, "emergency_liquidate_all", None)
        if fn is None:
            continue
        # G1 清仓联动停买：先停信号源与所有来源 BUY，再下发清仓卖单，
        # 防止清仓过程中/清完后外部信号文件继续买入形成「清完又买」；
        # SELL/风控/成交回填照常。dry_run 零副作用，不触发联动。
        if not dry_run:
            halt_fn = getattr(engine, "set_clear_buy_halt", None)
            if halt_fn is not None:
                try:
                    halt_fn(True, reason=reason or "一键清仓联动停买")
                except Exception:  # noqa: BLE001 — 联动失败不阻断清仓卖单
                    logger.warning(
                        "clear-linked halt failed (session %s)", session_id,
                        exc_info=True)
        try:
            kwargs = dict(reason=reason, operator=operator, dry_run=dry_run)
            if mode == "counter_available":
                kwargs["clear_mode"] = mode
            if auction:
                kwargs["auction"] = True
            detail = fn(**kwargs)
        except Exception as exc:  # noqa: BLE001 — 单会话失败不影响其它会话
            logger.exception("emergency liquidate failed (session %s)",
                             session_id)
            detail = {"error": str(exc)}
        results.append(dict(detail, session_id=session_id))
    return True, {"results": results, "reason": reason,
                  "dry_run": dry_run, "clear_mode": mode,
                  "auction": bool(auction),
                  "clear_halt_linked": bool(not dry_run and results),
                  "session_ids": sorted(selected) if selected is not None else None}


def get_clear_halt(session_id: int, engines: Dict[int, LiveEngine]) -> dict:
    """G1：查询会话的清仓联动停买状态（未运行 = 未停）。"""
    eng = (engines or {}).get(int(session_id))
    status_fn = getattr(eng, "clear_halt_status", None)
    if eng is None or status_fn is None:
        return {"halted": False, "reason": None, "halted_at": None,
                "running": False}
    return dict(status_fn(), running=True)


def resume_clear_halt(session_id: int, engines: Dict[int, LiveEngine],
                      reason: Optional[str] = None) -> tuple:
    """G1：解除一键清仓联动停买，恢复外部信号源与买入。"""
    eng = (engines or {}).get(int(session_id))
    if eng is None:
        return False, (409, "会话未运行：无需解除停买")
    setter = getattr(eng, "set_clear_buy_halt", None)
    if setter is None:
        return False, (409, "当前引擎不支持清仓联动停买")
    setter(False, reason=reason)
    return True, get_clear_halt(session_id, engines)


def bridge_status(session_id: int, status: str, engine: Optional[LiveEngine]) -> dict:
    """桥在线状态（§11 切片5 并入；2026-11-30 补心跳/失败原因）。

    只读引擎内存态，不新发探针、不查库：TDX/TQ 忙时也不会把页面拖到超时。
    """
    if engine is None:
        return {
            "online": None, "status": status, "engine": None,
            "last_heartbeat_at": None, "last_failure_at": None,
            "last_error": None, "offline_since": None,
        }
    return {
        "online": _live_bridge_online(engine),
        "status": status,
        "engine": getattr(engine, "_engine_key", None)
        or getattr(engine, "engine", None),
        "last_heartbeat_at": _iso_opt(getattr(engine, "_bridge_last_ok_at", None)),
        "last_failure_at": _iso_opt(getattr(engine, "_bridge_last_fail_at", None)),
        "last_error": getattr(engine, "_bridge_last_error", None),
        "offline_since": _iso_opt(getattr(engine, "_offline_since", None)),
    }


# ---------------------------------------------------------------------------
# 历史查询 + 序列化
# ---------------------------------------------------------------------------

_SH_TZ = timezone(timedelta(hours=8))


def _iso_cst(dt: Optional[datetime]) -> Optional[str]:
    """上海墙钟 naive（bar_time/trade_time）→ 显式 +08:00。

    前端统一按 Asia/Shanghai 展示，依赖后端显式时区；naive 字符串不再猜测。
    """
    return dt.replace(tzinfo=_SH_TZ).isoformat() if dt else None


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    """UTC naive（``server_default=func.now()`` 的 created_at/updated_at）→ +00:00。"""
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


# 委托「状态说明」口径（deferred 等待提示与错误分开）由引擎侧共用模块提供，
# 见 core/engine/live/order_status.py（与 live_engine 共用，避免口径漂移）。


def serialize_order(o: LiveOrder) -> dict:
    clean_error, _ = strip_status_markers(o.error_message)
    return {
        "id": o.id,
        "live_session_id": o.live_session_id,
        "portfolio_strategy_id": o.portfolio_strategy_id,
        "strategy_id": o.strategy_id,
        "stock_code": o.stock_code,
        # 引擎写入 lower（buy/sell），统一大写对齐回测与前端标签（历史行兼容）。
        "trade_type": (o.trade_type or "").upper(),
        "order_type": o.order_type,
        "price": float(o.price) if o.price is not None else None,
        "quantity": o.quantity,
        # 达成率埋点（2026-11-19）：信号目标股数（闸门/切片前）与累计成交股数。
        # 旧行为 NULL 时回落 quantity（旧行按「提交量=目标量」解释）。
        "orig_quantity": (o.orig_quantity if o.orig_quantity is not None
                          else o.quantity),
        "filled_quantity": o.filled_quantity,
        "filled_price": float(o.filled_price) if o.filled_price is not None else None,
        "status": o.status,
        # 状态类提示（deferred 等）与错误分开：error_message 只剩真错误
        "error_message": clean_error,
        "status_note": order_status_note(o),
        "signal_name": o.signal_name,
        "signal_type": o.signal_type,
        "bar_time": _iso_cst(o.bar_time),
        "order_ref": o.order_ref,
        "bridge_order_id": o.bridge_order_id,
        # H5 进度：拆单子单 x/N、追价第 j 次；普通委托为 None
        "split_group": getattr(o, "split_group", None),
        "split_seq": getattr(o, "split_seq", None),
        "split_total": getattr(o, "split_total", None),
        "requote_attempt": getattr(o, "requote_attempt", None),
        "created_at": _iso_utc(o.created_at),
        "updated_at": _iso_utc(o.updated_at),
    }


def serialize_trade(t: LiveTrade) -> dict:
    return {
        "id": t.id,
        "live_session_id": t.live_session_id,
        "live_order_id": t.live_order_id,
        "portfolio_strategy_id": t.portfolio_strategy_id,
        "strategy_id": t.strategy_id,
        "stock_code": t.stock_code,
        "trade_type": (t.trade_type or "").upper(),
        "price": float(t.price) if t.price is not None else None,
        "quantity": t.quantity,
        "amount": float(t.amount) if t.amount is not None else None,
        "commission": float(t.commission) if t.commission is not None else None,
        "stamp_duty": float(t.stamp_duty) if t.stamp_duty is not None else None,
        "trade_time": _iso_cst(t.trade_time),
        "created_at": _iso_utc(t.created_at),
    }


_OVERSELL_WARNED: set = set()
_OVERSELL_LOCK = threading.Lock()


def _warn_replay_oversell(session_id, code, sell_qty, held_qty) -> None:
    """重放发现超卖流水告警（每 (session, code) 进程内只报一次，避免刷屏）。

    期初外部导入持仓未落 live_trades，重放时「只有卖出」会对空仓卖 ——
    ``Position.sell`` 把数量钳制为 0（不会产生负数），但账实不符必须暴露。
    """
    key = (session_id, code)
    with _OVERSELL_LOCK:
        if key in _OVERSELL_WARNED:
            return
        _OVERSELL_WARNED.add(key)
    logger.warning(
        "重放发现超卖流水（缺少买入/期初导入流水）：session=%s code=%s "
        "卖出=%s 当前持仓=%s——按 0 钳制、不展示负数",
        session_id, code, sell_qty, held_qty)


def _display_price(value) -> float:
    """成本价展示字段：收敛到 3 位小数（计算与存储仍全精度）。"""
    try:
        return float(Decimal(str(value)).quantize(Decimal("0.001")))
    except (ArithmeticError, TypeError, ValueError):
        return 0.0


def _display_money(value) -> float:
    """金额展示字段：收敛到 2 位小数（分的精度；计算与存储仍全精度）。"""
    d = dec_money(value)
    return float(d) if d is not None else 0.0


def aggregate_positions_from_trades(
        trades: List[LiveTrade], excluded_order_ids: Optional[set] = None) -> List[dict]:
    """从 live_trades 重放聚合虚拟持仓（与 recover/Position.apply_trade 同口径）。

    按 trade_time 顺序：BUY 加权累加持仓+均价，SELL 减仓均价不变。按 (组合策略, 子策略, 股票)
    分组，同票被多个子策略持有时各成一行。返回按 (股票, 组合, 子策略) 排序。

    ``excluded_order_ids``：``external_deal`` / ``bridge_unmatched`` 补记流水对应的
    LiveOrder.id。这些成交在运行时是 ``backfill_order(..., apply=False)`` 只留痕、
    不动虚拟持仓（数量/成本由柜台镜面覆盖），离线重放必须用同一口径排除。
    """
    agg: Dict[tuple, Position] = {}
    skip = excluded_order_ids or set()
    for tr in trades:
        if skip and getattr(tr, "live_order_id", None) in skip:
            continue
        key = (tr.portfolio_strategy_id, tr.strategy_id, tr.stock_code)
        pos = agg.get(key)
        if pos is None:
            pos = Position(tr.stock_code)
            agg[key] = pos
        if (TradeType(tr.trade_type.upper()) == TradeType.SELL
                and pos.quantity <= 0):
            # 无买入/期初导入流水却出现卖出 → 脏数据，告警但不制造负数
            _warn_replay_oversell(
                tr.live_session_id, tr.stock_code, tr.quantity, pos.quantity)
        pos.apply_trade(TradeEvent(
            strategy_id=tr.strategy_id,
            portfolio_id=tr.portfolio_strategy_id,
            stock_code=tr.stock_code,
            trade_type=TradeType(tr.trade_type.upper()),
            price=Decimal(str(tr.price)),
            quantity=tr.quantity,
            amount=Decimal(str(tr.amount)),
            commission=Decimal(str(tr.commission)),
            stamp_duty=Decimal(str(tr.stamp_duty)),
            trade_time=tr.trade_time,
        ))
    rows = []
    for (pid, sid, code), pos in agg.items():
        if pos.quantity <= 0:
            continue  # 已清仓（含超卖被钳制为 0），不展示负数
        rows.append({
            "portfolio_id": pid,
            "strategy_id": sid,
            "stock_code": code,
            "quantity": pos.quantity,
            "avg_cost": _display_price(pos.avg_cost),
            "market_value": _display_money(pos.market_value),
        })
    return sorted(rows, key=lambda r: (r["stock_code"], r["portfolio_id"], r["strategy_id"]))


def engine_virtual_positions(engine: LiveEngine) -> List[dict]:
    """运行中：读引擎内存态虚拟持仓，一行一个 (组合策略, 子策略, 股票)。

    只读引擎内存态，不修改 Position 对象；含当日已成交未落库的变动（更实时）。
    同票被多个子策略持有时各成一行（不再按 code 汇总净仓）。按 (股票, 组合, 子策略) 排序。
    """
    # 组合→股票池代码集（兜底归属标注用）：不在池内却被 _strategy_ctx_for_code
    # 挂到首个组合的仓位，attribution=fallback（前端显示「非池内·兜底归属」）。
    pools = getattr(engine, "_pool_codes_by_portfolio", None) or {}
    rows = []
    for port in engine.portfolios:
        pool_codes = pools.get(port.portfolio_id)
        for ctx in port.strategies:
            for code, pos in ctx.positions.items():
                if pos.quantity <= 0:
                    continue  # 已清仓；负数不应出现（sell 已钳制），防御性跳过
                row = {
                    "portfolio_id": port.portfolio_id,
                    "strategy_id": ctx.strategy_id,
                    "stock_code": code,
                    "quantity": pos.quantity,
                    "avg_cost": _display_price(pos.avg_cost),
                    "market_value": _display_money(pos.market_value),
                    # 槽位闸口径（2026-11-30）：平台自己买入且未平掉的股数。前端
                    # 持仓表用它区分「平台仓 / 账户全仓」，解释名额为何已满——
                    # 名额只数 platform_quantity>0，外部/手工导入仓不占名额。
                    "platform_quantity": int(
                        getattr(pos, "platform_quantity", 0) or 0),
                    # D6：内存态峰值（可能比峰值表更新，尚未 flush）
                    "highest_price": _display_price(
                        getattr(pos, "highest_price", None) or 0),
                }
                # 池信息缺失（旧引擎/测试）时不臆断，省略字段由前端按 pool 降级
                if pool_codes is not None:
                    row["attribution"] = "pool" if code in pool_codes else "fallback"
                rows.append(row)
    return sorted(rows, key=lambda r: (r["stock_code"], r["portfolio_id"], r["strategy_id"]))


# ---------------------------------------------------------------- 停止态持仓快照
def _session_position_snapshot_path(session_id: int) -> Path:
    """运行态最后已知虚拟持仓快照（data/runtime/，与 server.json 同目录）。"""
    return runtime_dir() / ("live_session_positions_%d.json" % int(session_id))


def save_session_position_snapshot(session_id: int,
                                   positions: List[dict]) -> None:
    """原子落盘当前运行态虚拟持仓，供停止态展示（不改 live_trades、无需迁移）。

    柜台持仓对照修正只改引擎内存账本 + 审计事件，不回写成交流水；若停止后
    从 live_trades 全量重放，已按柜台口径清零的历史买入会重新显示成幽灵仓。
    快照是「最后一次已知运行态」的展示缓存，绝不参与交易/风控/对账。
    """
    rows = [
        dict(r) for r in (positions or [])
        if isinstance(r, dict) and int(r.get("quantity") or 0) > 0
    ]
    payload = {
        "session_id": int(session_id),
        "at": datetime.now().isoformat(timespec="seconds"),
        "positions": rows,
    }
    path = _session_position_snapshot_path(session_id)
    tmp = path.with_name(path.name + ".tmp.%d" % os.getpid())
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False,
                       default=lambda o: float(o) if isinstance(o, Decimal) else str(o)),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 — 展示缓存失败不得影响运行态
        logger.warning("保存停止态持仓快照失败（session %s）", session_id, exc_info=True)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def load_session_position_snapshot(session_id: int) -> Optional[List[dict]]:
    """读停止态持仓快照；缺失/损坏/会话不匹配返回 None（由调用方降级重放）。"""
    try:
        data = json.loads(_session_position_snapshot_path(session_id).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("session_id") != int(session_id):
        return None
    rows = data.get("positions")
    if not isinstance(rows, list):
        return None
    out = []
    for r in rows:
        if (not isinstance(r, dict)
                or "stock_code" not in r or "quantity" not in r):
            return None
        out.append(dict(r))
    return out


def save_engine_position_snapshot(engine) -> None:
    """LiveEngine 柜台对照成功后的回调（引擎层不反向 import service）。"""
    try:
        save_session_position_snapshot(
            getattr(engine, "session_id"), engine_virtual_positions(engine))
    except Exception:  # noqa: BLE001 — 展示缓存失败不得影响对照写回
        logger.warning("刷新停止态持仓快照失败（session %s）",
                       getattr(engine, "session_id"), exc_info=True)


# 外部持仓（真实账户原有持仓）读回缓存 TTL：THS UI 读回慢（约 3~10s，含验证码
# 流水线），60s 内复用上次读回，避免工作台每次刷新都重走 UI 自动化。
_EXTERNAL_POS_TTL_SECONDS = 60.0


def _normalize_external_symbol(code) -> str:
    """外部持仓代码归一：带后缀走统一交易所别名（SHSE/SZSE/BJSE→SH/SZ/BJ）；
    6 位数字按首位推断交易所补后缀
    （92→BJ（北交所新股段）、6/5/9→SH、4/8→BJ、其余→SZ，与 tdx_tq_dispatcher._exchange_for 同口径）。

    掘金桥 `/positions` 行用 ``instrument=601865`` + ``exchange=SHSE``，展示层拼成
    ``601865.SHSE``；不归一会让同一笔真实持仓既进主持仓（.SH）又在「池外」表
    误报一次（2026-12-30 实证 87 笔误报），且与 `position_sync.canonical_code`
    口径不一致。无法归一（非 6 位数字且无后缀）返回空串，调用方丢弃该行。
    """
    from core.engine.live.position_sync import canonical_code

    text = str(code or "").strip()
    if "." in text:
        return canonical_code(text)
    digits = re.sub(r"\D", "", text)[:6]
    if len(digits) != 6:
        return ""
    if digits.startswith("92"):
        suffix = "BJ"
    elif digits.startswith("11"):
        suffix = "SH"  # 沪市可转债 110/113/118
    elif digits.startswith(("6", "5", "9")):
        suffix = "SH"
    elif digits.startswith(("4", "8")):
        suffix = "BJ"
    else:
        suffix = "SZ"
    return "%s.%s" % (digits, suffix)


def engine_external_positions(engine: LiveEngine) -> List[dict]:
    """运行中：读 dispatcher 真实账户持仓，剔除策略虚拟持仓已持有的代码，
    剩余即「原有持仓」（非策略买入，仅供监视，不参与策略交易）。

    读回结果（dispatcher 原始行）带 60s TTL 缓存在引擎属性 _external_pos_cache
    （(monotonic_ts, rows)）上——THS UI 读回慢，TDX SDK 读快但同样走缓存统一口径。
    dispatcher 缺 get_positions（iquant 桥）/异常/None → 无外部行，不抛错。
    行内 ``out_of_pool``：代码不在任何组合股票池 → True（池外外部仓，仅展示/对账，
    不进风控、不占槽位、不代卖；前端据此显示「池外·不参与风控」徽章）。
    """
    dispatcher = getattr(engine, "dispatcher", None)
    if dispatcher is None:
        return []
    # 组合→股票池代码集：池外外部仓打 out_of_pool=True（前端「池外·不参与风控」
    # 徽章的唯一判据）。池信息缺失（旧引擎/测试未注入）时不臆断，一律 False。
    pools = getattr(engine, "_pool_codes_by_portfolio", None) or {}
    pool_codes: set = set()
    for codes in pools.values():
        pool_codes |= set(codes or ())
    virtual_codes = {r["stock_code"] for r in engine_virtual_positions(engine)}
    now = time.monotonic()
    real = None
    cached_rows = None
    cache = getattr(engine, "_external_pos_cache", None)
    if cache is not None:
        try:
            ts, rows = cache
            if isinstance(rows, list):
                cached_rows = rows
            if cached_rows is not None and now - ts < _EXTERNAL_POS_TTL_SECONDS:
                real = cached_rows
        except Exception:
            real = None
    if real is None:
        fn = getattr(dispatcher, "get_positions", None)
        if not callable(fn):
            # 桥通道（HttpBridgeDispatcher 只有 query_positions，没有 get_positions）：
            # 用引擎每轮采集写入的外部持仓快照（已归一化 symbol/volume/cost/market_value）。
            # 不读快照的话，iquant/goldminer 的持仓页永远「暂无持仓」——池外仓既不进
            # 虚拟账本、又不在这里返回（2026-11-10 实证：账户持仓市值 30.8 万、表格为空）。
            snap = getattr(engine, "_external_positions", None)
            real = [r for r in (snap or []) if isinstance(r, dict)]
        else:
            try:
                fresh = fn()
            except Exception:
                # 读失败（如 TdxTqDispatcher 的 BridgeUnavailableError）不是「零持仓」：
                # 不刷新缓存、沿用上次成功结果，避免瞬时失败把外部持仓闪成空。
                logger.warning("外部持仓读回失败（dispatcher.get_positions）", exc_info=True)
                real = cached_rows or []
            else:
                if isinstance(fresh, list):
                    real = fresh
                    try:
                        engine._external_pos_cache = (now, real)
                    except Exception:
                        pass
                else:
                    # None（ThsUiDispatcher 读表失败契约）同样不是真空仓：
                    # 不得写成空缓存，否则 60s TTL 内外部持仓会一直闪空。
                    logger.warning("外部持仓读回失败（dispatcher.get_positions 返回 None）")
                    real = cached_rows or []
    out = []
    for r in real:
        if not isinstance(r, dict):
            continue
        code = _normalize_external_symbol(r.get("symbol"))
        if not code:
            # QMT/掘金桥 /positions 行没有 symbol，只有 instrument(601989)+exchange(SH)。
            # 之前这里只看 symbol → 桥行全部被丢弃，持仓页对 iquant/goldminer 永远是
            # 「暂无持仓」（2026-11-10 实证：账户持仓市值 30.8 万、表格为空）。
            inst = str(r.get("instrument") or "").strip()
            exch = str(r.get("exchange") or "").strip()
            if inst and exch:
                code = _normalize_external_symbol("%s.%s" % (inst, exch))
        if not code or code in virtual_codes:
            continue
        try:
            quantity = int(r.get("volume") or 0)
        except (TypeError, ValueError):
            continue
        if quantity <= 0:
            continue
        try:
            avg_cost = float(r.get("cost") or 0)
            market_value = float(r.get("market_value") or 0)
        except (TypeError, ValueError):
            avg_cost, market_value = 0.0, 0.0
        if market_value <= 0:
            # 通达信持仓明细无市值列（market_value=0）→ 按最近已知价重算，
            # 成本价只进「成本价」列、不冒充市值（2026-11-18 口径统一）。
            for port in getattr(engine, "portfolios", None) or []:
                px = (getattr(port, "_price_snapshot", None) or {}).get(code)
                try:
                    if px is not None and float(px) > 0:
                        market_value = round(float(px) * quantity, 2)
                        break
                except (TypeError, ValueError):
                    continue
        out.append({
            "portfolio_id": None,
            "strategy_id": None,
            "stock_code": code,
            "quantity": quantity,
            "avg_cost": _display_price(avg_cost),
            "market_value": _display_money(market_value),
            "source": "external",
            # 池外仓：不在任何组合股票池 → 不参与风控/不占槽位/平台不代卖
            "out_of_pool": bool(pool_codes) and code not in pool_codes,
        })
    return out


def session_orders(db: Session, session_id: int, status: Optional[str] = None) -> Optional[List[dict]]:
    """委托历史。session 不存在返回 None。可选 status 过滤。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    q = db.query(LiveOrder).filter(LiveOrder.live_session_id == session_id)
    if status:
        q = q.filter(LiveOrder.status == status)
    rows = q.order_by(LiveOrder.created_at.desc(), LiveOrder.id.desc()).all()
    items = [serialize_order(o) for o in rows]
    # H5 进度汇总：同一 split_group 的 N 笔子单 → 已成交笔数/剩余股数（组级，非单行）
    groups = {o.split_group for o in rows if getattr(o, "split_group", None)}
    if groups:
        members = (
            db.query(LiveOrder)
            .filter(LiveOrder.live_session_id == session_id,
                    LiveOrder.split_group.in_(groups))
            .all()
        )
        summary: Dict[str, dict] = {}
        for g in groups:
            group_rows = [r for r in members if r.split_group == g]
            total = max((r.split_total or 0) for r in group_rows) or len(group_rows)
            summary[g] = {
                "total": total,
                "filled_children": sum(
                    1 for r in group_rows if r.status == "filled"),
                "remaining_quantity": sum(
                    max(0, (r.quantity or 0) - (r.filled_quantity or 0))
                    for r in group_rows),
            }
        for item in items:
            if item.get("split_group"):
                item["split_summary"] = summary.get(item["split_group"])
    return items


# G1：deferred 重排次数标记（与引擎 `_RETRY_MARKER` 同格式，只读解析）
_RETRY_MARKER_TEXT = "deferred_retry:n="


def session_deferred_orders(db: Session, session_id: int) -> Optional[List[dict]]:
    """G1：待放行的顺延委托（会话停止时也可查；in_memory 恒 False）。

    会话运行中优先走引擎 `list_deferred_orders()`（能标记内存队列可达性）；
    本函数只做 DB 权威视图，供停止态/引擎缺失时回退。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    rows = (
        db.query(LiveOrder)
        .filter(LiveOrder.live_session_id == session_id,
                LiveOrder.status == "deferred")
        .order_by(LiveOrder.bar_time, LiveOrder.id)
        .all()
    )
    items = []
    for row in rows:
        msg = row.error_message or ""
        retry = 0
        if _RETRY_MARKER_TEXT in msg:
            try:
                retry = int(msg.split(_RETRY_MARKER_TEXT, 1)[1].split(";", 1)[0])
            except (ValueError, IndexError):
                retry = 0
        items.append({
            "id": row.id,
            "portfolio_strategy_id": row.portfolio_strategy_id,
            "strategy_id": row.strategy_id,
            "stock_code": row.stock_code,
            "trade_type": (row.trade_type or "").upper(),
            "price": None if row.price is None else float(row.price),
            "quantity": row.quantity,
            "signal_type": row.signal_type,
            "signal_name": row.signal_name,
            "period": None,
            "bar_time": None if row.bar_time is None else row.bar_time.isoformat(),
            "signal_bar_date": (
                None if row.bar_time is None
                else row.bar_time.date().isoformat()),
            "status": row.status,
            "retry_count": retry,
            "error_message": strip_status_markers(row.error_message)[0],
            "status_note": order_status_note(row),
            "in_memory": False,
            # 停止态没有运行实例，无法计算可用现金：字段置空而不是给「可达」。
            "required_amount": (
                float(Decimal(str(row.price)) * Decimal(int(row.quantity or 0)))
                if row.price is not None else None),
            "cash_available": None,
            "shortfall": 0.0,
            "reachable": False,
        })
    return items


# G4：盘前效果统计（只读聚合，不改任何账）
_PRE_OPEN_METRICS = (
    "reported", "filled", "cancel_crossed", "requeued", "blocked", "deferred",
)


def _pre_open_bucket_key(day: date, group_by: str) -> str:
    if group_by == "week":
        iso = day.isocalendar()
        return "%04d-W%02d" % (iso[0], iso[1])
    return day.isoformat()


def pre_open_stats(db: Session, session_id: int, start: date, end: date,
                   group_by: str = "day") -> Optional[dict]:
    """G4：按日/周聚合盘前集合竞价的报出、成交、越价撤单、重排与积压。

    数据源只读：
    - `live_decision_events`（gate=pre_open_auction）：release=报出，
      block=提交异常/拦截，cancel_requeue=开盘越价撤单后重排；
    - `live_orders`：bar_time 落在 09:15–09:25 且状态 filled=盘前成交，
      status=deferred 按信号日归桶=仍积压的顺延单。
    会话不存在返回 None；空区间返回各桶零值（不伪造行）。
    """
    if group_by not in ("day", "week"):
        raise ValueError("group_by 仅支持 day / week")
    if start > end:
        raise ValueError("start 不能晚于 end")
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    start_dt = datetime.combine(start, datetime.min.time())
    end_dt = datetime.combine(end + timedelta(days=1), datetime.min.time())

    buckets: Dict[str, dict] = {}

    def _bucket(day: date) -> dict:
        key = _pre_open_bucket_key(day, group_by)
        item = buckets.get(key)
        if item is None:
            item = {"bucket": key}
            for name in _PRE_OPEN_METRICS:
                item[name] = 0
            buckets[key] = item
        return item

    decisions = (
        db.query(LiveDecisionEvent)
        .filter(LiveDecisionEvent.live_session_id == session_id,
                LiveDecisionEvent.gate == "pre_open_auction",
                LiveDecisionEvent.bar_time >= start_dt,
                LiveDecisionEvent.bar_time < end_dt)
        .all()
    )
    for event in decisions:
        if event.bar_time is None:
            continue
        item = _bucket(event.bar_time.date())
        if event.action == "release":
            item["reported"] += 1
        elif event.action == "block":
            item["blocked"] += 1
        elif event.action == "cancel_requeue":
            # 越价撤单确认并成功重排：同一次结果同时计入两项
            item["cancel_crossed"] += 1
            item["requeued"] += 1

    orders = (
        db.query(LiveOrder)
        .filter(LiveOrder.live_session_id == session_id,
                LiveOrder.bar_time >= start_dt,
                LiveOrder.bar_time < end_dt)
        .all()
    )
    for row in orders:
        if row.bar_time is None:
            continue
        item = _bucket(row.bar_time.date())
        clock = (row.bar_time.hour, row.bar_time.minute)
        if row.status == "filled" and (9, 15) <= clock < (9, 25):
            item["filled"] += 1
        elif row.status == "deferred":
            item["deferred"] += 1

    items = [buckets[k] for k in sorted(buckets)]
    totals = {name: sum(i[name] for i in items) for name in _PRE_OPEN_METRICS}
    return {
        "session_id": session_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "group_by": group_by,
        "items": items,
        "totals": totals,
    }


def session_trades(
    db: Session, session_id: int,
    start_date: Optional[date] = None, end_date: Optional[date] = None,
) -> Optional[List[dict]]:
    """成交历史，按 trade_time 倒序。session 不存在返回 None。

    start_date/end_date（上海自然日，闭区间）只做**查询过滤**，不删除任何记录；
    缺省不过滤，与旧行为一致。trade_time 为上海墙钟 naive，故用同日 00:00 比较。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    q = db.query(LiveTrade).filter(LiveTrade.live_session_id == session_id)
    if start_date is not None:
        q = q.filter(LiveTrade.trade_time >= datetime(
            start_date.year, start_date.month, start_date.day))
    if end_date is not None:
        q = q.filter(LiveTrade.trade_time < datetime(
            end_date.year, end_date.month, end_date.day) + timedelta(days=1))
    rows = q.order_by(LiveTrade.trade_time.desc(), LiveTrade.id.desc()).all()
    return [serialize_trade(t) for t in rows]


#: D6 峰值来源中文标签（前端直接展示，避免前端再维护一份枚举）
_PEAK_SOURCE_LABELS = {
    "bar": "逐bar抬高",
    "table": "峰值表",
    "period": "策略周期补种",
    "daily": "日线补种",
    "snapshot": "快照回填",
    "cost": "成本兜底",
    "import": "导入仓起点",
}


def attach_peak_info(db: Session, session_id: int,
                     engine: Optional[LiveEngine], rows: List[dict]) -> None:
    """D6：给策略持仓行补「峰值 / 峰值日期 / 来源标记」（原地修改）。

    运行中：内存峰值（``Position.highest_price``，可含未 flush 的最新值）与
    ``live_position_peaks`` 表值取大者；停止后：只用峰值表（``live_trades``
    重放无法还原历史 bar 峰值）。两者都没有时字段留空，由前端显示「—」。
    """
    strategy_rows = [r for r in rows if r.get("source") == "strategy"]
    if not strategy_rows:
        return
    try:
        table = {
            (int(r.portfolio_strategy_id), str(r.stock_code)): r
            for r in db.query(LivePositionPeak).filter(
                LivePositionPeak.live_session_id == session_id).all()
        }
    except Exception:  # noqa: BLE001 — 观测性字段，读取失败不阻断持仓接口
        table = {}
    buffer = (dict(getattr(engine, "_peak_buffer", {}) or {})
              if engine is not None else {})
    for row in strategy_rows:
        key = (int(row.get("portfolio_id") or 0), str(row.get("stock_code") or ""))
        try:
            peak = Decimal(str(row.get("highest_price") or 0))
        except (ArithmeticError, TypeError, ValueError):
            peak = Decimal("0")
        bar_time = None
        source = None
        rec = table.get(key)
        if rec is not None:
            try:
                peak = max(peak, Decimal(str(rec.highest_price or 0)))
            except (ArithmeticError, TypeError, ValueError):
                pass
            bar_time = rec.peak_bar_time
            source = rec.peak_source
        buf = buffer.get(key)
        if buf is not None and buf[0] >= peak:
            peak, bar_time, source = buf[0], buf[1] or bar_time, buf[2] or source
        if peak <= 0:
            row["peak_bar_time"] = None
            row["peak_source"] = None
            row["peak_source_label"] = None
            continue
        row["highest_price"] = _display_price(peak)
        row["peak_bar_time"] = _iso_cst(bar_time) if bar_time else None
        if source is None:
            # 无持久化来源：峰值不高于成本 → 成本起点；否则视为持仓期逐 bar 抬高
            try:
                cost = Decimal(str(row.get("avg_cost") or 0))
            except (ArithmeticError, TypeError, ValueError):
                cost = Decimal("0")
            source = "cost" if peak <= cost else "bar"
        row["peak_source"] = source
        row["peak_source_label"] = _PEAK_SOURCE_LABELS.get(source, source)


def session_positions(db: Session, session_id: int, engine: Optional[LiveEngine]) -> Optional[List[dict]]:
    """持仓分级（策略持仓/原有持仓）。运行中读引擎内存态虚拟持仓（含未落库当日
    变动，标 source=strategy）+ dispatcher 真实持仓差集（原有持仓，source=external）；
    停止后优先显示最后一次运行态持仓快照（与停止前柜台对照后的内存账本一致），
    快照缺失才从 live_trades 重放并排除 external_deal 补记留痕流水。

    session 不存在返回 None。返回 List[dict]，前端按 source 分级渲染。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    if engine is not None:
        rows = engine_virtual_positions(engine)
        for r in rows:
            r["source"] = "strategy"
        rows.extend(engine_external_positions(engine))
        attach_peak_info(db, session_id, engine, rows)
        return rows
    snap = load_session_position_snapshot(session_id)
    if snap is not None:
        rows = snap
        for r in rows:
            r["source"] = "strategy"
        attach_peak_info(db, session_id, None, rows)
        return rows
    trades = (
        db.query(LiveTrade)
        .filter(LiveTrade.live_session_id == session_id)
        .order_by(LiveTrade.trade_time, LiveTrade.id)
        .all()
    )
    excluded_order_ids = {
        row[0] for row in db.query(LiveOrder.id).filter(
            LiveOrder.live_session_id == session_id,
            or_(
                LiveOrder.order_type == "external",
                LiveOrder.signal_name == "external_deal",
                LiveOrder.error_message.like("bridge_unmatched:%"),
            ),
        ).all()
    }
    rows = aggregate_positions_from_trades(
        trades, excluded_order_ids=excluded_order_ids)
    for r in rows:
        r["source"] = "strategy"
    attach_peak_info(db, session_id, None, rows)
    return rows


def counter_position_sync_state(session_id: int,
                                engine: Optional[LiveEngine]) -> dict:
    """投资平台 ↔ 交易引擎柜台持仓对照状态（三引擎同逻辑，仅运行中在线引擎）。"""
    if engine is None:
        return {
            "status": "offline", "at": None, "engine": None,
            "reason": "会话未运行（引擎未启动，不执行柜台持仓拉取）",
            "interval_seconds": 180, "pre_submit_precheck": False,
            "summary": {}, "positions": [],
        }
    return dict(getattr(engine, "_last_counter_position_sync", {}) or {})


def force_counter_position_sync(session_id: int, db: Session,
                                engine: Optional[LiveEngine]) -> dict:
    """立即强制拉一次柜台真实持仓（含数量/成本价）并对照镜面覆盖。"""
    if engine is None:
        return {"ok": False, "reason": "会话未运行（引擎未启动）"}
    ok = engine._counter_position_sync(db, trigger="manual")
    engine._last_counter_position_sync_at = time.monotonic()
    return {"ok": bool(ok),
            "state": counter_position_sync_state(session_id, engine)}


def serialize_decision(d: LiveDecisionEvent) -> dict:
    """决策闸门事件序列化（实盘/回测同字段口径）。"""
    return {
        "id": d.id,
        "gate": d.gate,
        "layer": d.layer,
        "action": d.action,
        "portfolio_id": d.portfolio_id,
        "strategy_id": d.strategy_id,
        "stock_code": d.stock_code,
        "bar_time": _iso_cst(d.bar_time),
        "param_name": d.param_name,
        "param_value": d.param_value,
        "actual_value": d.actual_value,
        "requested_qty": d.requested_qty,
        "final_qty": d.final_qty,
        "message": d.message,
        "created_at": _iso_utc(d.created_at),
        # 处理状态：open 未处理 / acked 人工确认 / archived 过期归档
        "ack_status": getattr(d, "ack_status", None) or "open",
        "ack_note": getattr(d, "ack_note", None),
        "ack_at": _iso_utc(getattr(d, "ack_at", None)),
        "ack_by": getattr(d, "ack_by", None),
        "archived_at": _iso_utc(getattr(d, "archived_at", None)),
        "archive_reason": getattr(d, "archive_reason", None),
    }


# 决策事件读取侧年份下限：低于此值的 bar_time 视为历史脏行（epoch 秒误解析），
# 保留在库里以备追溯，但不进列表与统计。bar_time 为 NULL 的事件（peak_seed 审计等）
# 是正常事件，不在此过滤范围内。
_MIN_DECISION_BAR_TIME = datetime(2000, 1, 1)

#: 高危门类：一确认就可能掩盖真问题，**禁止参与批量确认与自动归档**，
#: 必须逐条看内容后手动确认。值为对运营可读的理由（预览接口原样返回）。
HIGH_RISK_DECISION_GATES = {
    "cash_diff": "柜台现金与虚拟账不一致，批量确认会掩盖错账或未登记出入金",
    "equity_deviation": "市值/净值偏差，可能是漏仓或价格源错误",
    "engine_owner_mismatch": "同一账户被多个引擎持有，可能重复下单",
    "sell_scope": "存量仓代卖首笔对账，确认会掩盖账本变形",
    "split_children_lost": "停会话丢弃拆单子单，涉及未提交股数",
    "out_of_pool_position": "池外持仓需 include/ignore 处置，确认不等于处置",
}


def _utcnow_naive() -> datetime:
    """与 created_at（server_default=now()，UTC naive）同一时钟的当前时间。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _open_decision_clause():
    """统一「未处理」口径：``open``（含历史 NULL）且未归档。

    健康总览、事件检索、批量预览/提交、过期归档全部复用本谓词，
    保证「数字」与「列表条数」永远一致。
    """
    return and_(
        or_(LiveDecisionEvent.ack_status == "open",
            LiveDecisionEvent.ack_status.is_(None)),
        LiveDecisionEvent.archived_at.is_(None),
    )


def _is_open_decision(d: LiveDecisionEvent) -> bool:
    status = getattr(d, "ack_status", None) or "open"
    return status == "open" and getattr(d, "archived_at", None) is None


def _is_archived_decision(d: LiveDecisionEvent) -> bool:
    return (getattr(d, "ack_status", None) == "archived"
            or getattr(d, "archived_at", None) is not None)


def _high_risk_clause():
    return LiveDecisionEvent.gate.in_(tuple(HIGH_RISK_DECISION_GATES))


def _decision_base_query(db: Session):
    """决策事件列表/统计共用底座：过滤历史脏 bar_time。"""
    return db.query(LiveDecisionEvent).filter(
        or_(
            LiveDecisionEvent.bar_time.is_(None),
            LiveDecisionEvent.bar_time >= _MIN_DECISION_BAR_TIME,
        )
    )


def _apply_decision_filters(query, *, gate: Optional[str] = None,
                            layer: Optional[str] = None,
                            action: Optional[str] = None,
                            keyword: Optional[str] = None,
                            start: Optional[date] = None,
                            end: Optional[date] = None):
    """检索与批量确认共用筛选（created_at 自然日闭区间，keyword 四字段）。"""
    if gate:
        query = query.filter(LiveDecisionEvent.gate == str(gate))
    if layer:
        query = query.filter(LiveDecisionEvent.layer == str(layer))
    if action:
        query = query.filter(LiveDecisionEvent.action == str(action))
    text = str(keyword or "").strip()
    if text:
        like = "%%%s%%" % text
        query = query.filter(or_(
            LiveDecisionEvent.message.like(like),
            LiveDecisionEvent.stock_code.like(like),
            LiveDecisionEvent.param_name.like(like),
            LiveDecisionEvent.gate.like(like),
        ))
    if start is not None:
        # created_at 为 UTC（SQLite CURRENT_TIMESTAMP）：上海日边界先减 8 小时
        # 再比（2026-11-28 审计修复——原实现上海 00:00–08:00 的事件落前一日）
        shanghai_start = datetime.combine(start, datetime.min.time()) - timedelta(hours=8)
        query = query.filter(LiveDecisionEvent.created_at >= shanghai_start)
    if end is not None:
        shanghai_end = datetime.combine(
            end + timedelta(days=1), datetime.min.time()) - timedelta(hours=8)
        query = query.filter(LiveDecisionEvent.created_at < shanghai_end)
    return query


def _decision_filters_provided(*, gate: Optional[str] = None,
                               layer: Optional[str] = None,
                               action: Optional[str] = None,
                               keyword: Optional[str] = None,
                               start: Optional[date] = None,
                               end: Optional[date] = None) -> bool:
    """批量操作必须带门类/层级/时间范围/关键字之一，不提供「全选所有」。

    ``action`` 只能作为附加收窄条件，单独使用（如 action=block）不算有效筛选，
    防止变相全选。
    """
    del action  # 仅作附加收窄，不构成批量操作的准入筛选
    return bool(gate or layer or (keyword or "").strip() or start or end)


def session_decisions(db: Session, session_id: int,
                      ack_status: Optional[str] = None) -> Optional[dict]:
    """决策闸门事件：聚合统计 + 原始事件。session 不存在返回 None。

    summary 复用 summarize_decisions（与回测详情同口径），按 (gate, param_name)
    分组计数；events 按 bar_time 正序返回（下钻看逐次触发）。
    ``ack_status`` 可选 open/acked/archived 过滤（M4 事件关闭 + 过期归档）。

    ``ack_summary.open`` 是**唯一**未处理计数口径（open 且未归档），健康总览与
    事件检索共用；archived 单列计数，仍可查询回看。

    读取侧年份下限：历史脏行 ``bar_time = 1970-08-23 20:05:06``（旧
    ``parse_bar_time`` 把 ``20261106`` 当 epoch 秒，2026-11-06 一次性写入会话 4
    共 66 条）按约定保留在库里以备追溯，但不参与展示与统计。``bar_time`` 为
    NULL 的行（如 peak_seed 审计）是正常事件，照常返回。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return None
    rows = (
        _decision_base_query(db)
        .filter(LiveDecisionEvent.live_session_id == session_id)
        .order_by(LiveDecisionEvent.bar_time, LiveDecisionEvent.id)
        .all()
    )
    ack_summary = {"open": 0, "acked": 0, "archived": 0}
    for d in rows:
        status = getattr(d, "ack_status", None) or "open"
        if _is_archived_decision(d):
            ack_summary["archived"] += 1
        elif status == "acked":
            ack_summary["acked"] += 1
        else:
            ack_summary["open"] += 1
    if ack_status == "open":
        rows = [d for d in rows if _is_open_decision(d)]
    elif ack_status == "acked":
        rows = [d for d in rows
                if (getattr(d, "ack_status", None) or "open") == "acked"
                and not _is_archived_decision(d)]
    elif ack_status == "archived":
        rows = [d for d in rows if _is_archived_decision(d)]
    return {
        "summary": summarize_decisions(rows),
        "ack_summary": ack_summary,
        "events": [serialize_decision(d) for d in rows],
    }


_RISK_CONDITION_CN = {
    "stop_loss": "固定止损",
    "take_profit": "固定止盈",
    "trailing_stop": "移动止损",
    # 时间止损（exit_mode=signal/hybrid）：阈值口径是「最长持有交易日」而非价格
    # 比率，页面据此换文案（已持有 N 交易日 / 阈值 M）。
    "time_stop": "最长持有到期",
}

#: 委托状态 → 判定行的「执行结果」口径（成交/被撤/顺延/被拒各自可辨）。
_ORDER_EXECUTION = {
    "filled": "filled",
    "partial": "partial",
    "deferred": "deferred",
    "blocked_window": "deferred",
    "canceled": "canceled",
    "rejected": "rejected",
    "failed": "rejected",
    "submitted": "submitted",
}


def _risk_trigger_pct(condition: str, close: Optional[float],
                      avg_cost: Optional[float],
                      highest: Optional[float],
                      held_days: Optional[int] = None,
                      threshold: Optional[float] = None) -> Optional[float]:
    """按触发条件给出「离阈值还差多少」的百分比（正数=已越阈）。

    时间止损（time_stop）的阈值是交易日而非价格比率：幅度按「已持有天数 /
    阈值天数」折算成百分比，供同一列展示（100% = 刚好到期）。
    """
    try:
        if condition == "stop_loss" and avg_cost:
            return (float(avg_cost) - float(close)) / float(avg_cost) * 100.0
        if condition == "take_profit" and avg_cost:
            return (float(close) - float(avg_cost)) / float(avg_cost) * 100.0
        if condition == "trailing_stop" and highest:
            return (float(highest) - float(close)) / float(highest) * 100.0
        if condition == "time_stop" and threshold:
            if held_days is None:
                return None
            return float(held_days) / float(threshold) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return None


def daily_risk_judgements(db: Session, session_id: int,
                          start: Optional[date] = None,
                          end: Optional[date] = None) -> Optional[dict]:
    """日线风控两段式裁定（15:05 预判 / 16:00 终审）的只读视图。

    每行 = 某交易日、某组合策略某只持仓的风控判定快照，并回填「这一步到底执行了
    没有」：

    - ``state``：``preliminary``（15:05 预判触发）/ ``final``（16:00 终审触发）/
      ``not_triggered``（未触发）三态；
    - ``execution``：``filled`` / ``partial`` / ``submitted`` / ``deferred``
      （顺延）/ ``canceled``（被撤）/ ``rejected``（被拒）/ ``scope_skip``
      （未授权代卖·仅记录）/ ``no_order`` / ``not_triggered`` / ``preliminary``；
      其中 ``scope_skip`` = 卖出数量被 ``live_sell_scope=platform_only`` 夹到 0
      （平台仓=0 且该标的未授权代卖），**只记录不下单**。

    纯读：不改风控/下单语义，不新增表。session 不存在返回 None。
    """
    if not db.query(LiveSession.id).filter(LiveSession.id == session_id).first():
        return None
    end = end or date.today()
    start = start or (end - timedelta(days=9))
    if start > end:
        start, end = end, start
    rows = (
        db.query(LiveDailyRiskJudgement)
        .filter(
            LiveDailyRiskJudgement.live_session_id == session_id,
            LiveDailyRiskJudgement.trade_date >= start,
            LiveDailyRiskJudgement.trade_date <= end,
        )
        .order_by(LiveDailyRiskJudgement.trade_date.desc(),
                  LiveDailyRiskJudgement.stock_code,
                  LiveDailyRiskJudgement.phase)
        .all()
    )
    empty = {
        "start": start.isoformat(), "end": end.isoformat(),
        "items": [], "warnings": [],
        "summary": {"triggered": 0, "unauthorized": 0, "ordered": 0},
    }
    if not rows:
        return empty
    codes = {r.stock_code for r in rows}
    lo = datetime.combine(start, datetime.min.time())
    hi = datetime.combine(end + timedelta(days=1), datetime.min.time())
    orders = (
        db.query(LiveOrder)
        .filter(
            LiveOrder.live_session_id == session_id,
            func.lower(LiveOrder.trade_type) == "sell",
            LiveOrder.stock_code.in_(codes),
            LiveOrder.bar_time >= lo,
            LiveOrder.bar_time < hi,
        )
        .order_by(LiveOrder.id)
        .all()
    )
    skips = (
        db.query(LiveDecisionEvent)
        .filter(
            LiveDecisionEvent.live_session_id == session_id,
            LiveDecisionEvent.gate == "sell_scope",
            LiveDecisionEvent.action == "skip",
            LiveDecisionEvent.stock_code.in_(codes),
            LiveDecisionEvent.bar_time >= lo,
            LiveDecisionEvent.bar_time < hi,
        )
        .order_by(LiveDecisionEvent.id)
        .all()
    )
    order_by_key: dict = {}
    for o in orders:
        order_by_key.setdefault((o.bar_time.date() if o.bar_time else None,
                                 o.stock_code), o)
    skip_by_key: dict = {}
    for s in skips:
        skip_by_key.setdefault((s.bar_time.date() if s.bar_time else None,
                                s.stock_code), s)

    items = []
    summary = {"triggered": 0, "unauthorized": 0, "ordered": 0}
    # 时间止损的「已持有交易日」只落在决策事件（gate=time_stop，actual_value=held）
    # 上：裁定行只存阈值（交易日）。这里回填一份 (日期, 策略, 代码) → 持有天数，
    # 仅供展示「已持有 N 交易日 / 阈值 M」，不参与任何判定。
    held_by_key: dict = {}
    if any((r.condition or "") == "time_stop" for r in rows):
        time_stop_events = (
            db.query(LiveDecisionEvent)
            .filter(
                LiveDecisionEvent.live_session_id == session_id,
                LiveDecisionEvent.gate == "time_stop",
                LiveDecisionEvent.stock_code.in_(codes),
                LiveDecisionEvent.bar_time >= lo,
                LiveDecisionEvent.bar_time < hi,
            )
            .order_by(LiveDecisionEvent.id)
            .all()
        )
        for ev in time_stop_events:
            if ev.actual_value is None or ev.bar_time is None:
                continue
            ev_key = (ev.bar_time.date(), ev.strategy_id, ev.stock_code)
            held = int(ev.actual_value)
            if held > (held_by_key.get(ev_key) or 0):
                held_by_key[ev_key] = held
    for r in rows:
        close = float(r.close_price) if r.close_price is not None else None
        avg = float(r.avg_cost) if r.avg_cost is not None else None
        highest = float(r.highest_price) if r.highest_price is not None else None
        threshold = float(r.threshold) if r.threshold is not None else None
        order = order_by_key.get((r.trade_date, r.stock_code))
        skip = skip_by_key.get((r.trade_date, r.stock_code))
        state = ("not_triggered" if not r.triggered
                 else ("final" if r.phase == "final" else "preliminary"))
        if not r.triggered:
            execution = "not_triggered"
        elif skip is not None or (r.unauthorized and order is None):
            # 裁定行自带的 unauthorized 标记优先：15:05 预判不产单、不写
            # sell_scope 事件，靠事件判定会漏标；终审表必须以裁定为准。
            execution = "scope_skip"
        elif order is not None:
            execution = _ORDER_EXECUTION.get(str(order.status or "").lower(),
                                             "submitted")
        elif r.phase == "preliminary":
            execution = "preliminary"
        else:
            execution = "no_order"
        unauthorized = execution == "scope_skip"
        # 汇总按 16:00 终审口径（预判只留档、不可执行，不重复计数）
        if r.phase == "final":
            if r.triggered:
                summary["triggered"] += 1
            if unauthorized:
                summary["unauthorized"] += 1
            if execution in ("filled", "partial", "submitted", "deferred",
                             "canceled", "rejected"):
                summary["ordered"] += 1
        note = order_status_note(order) if order is not None else None
        held_days = held_by_key.get((r.trade_date, r.strategy_id, r.stock_code))
        items.append({
            "id": r.id,
            "trade_date": r.trade_date.isoformat(),
            "stock_code": r.stock_code,
            "strategy_id": r.strategy_id,
            "phase": r.phase,
            "state": state,
            "triggered": bool(r.triggered),
            "condition": r.condition or "",
            "condition_cn": _RISK_CONDITION_CN.get(r.condition or "", r.condition or "—"),
            "close_price": close,
            "avg_cost": avg,
            "highest_price": highest,
            "threshold": threshold,
            "held_days": held_days,
            "trigger_pct": _risk_trigger_pct(
                r.condition or "", close, avg, highest,
                held_days=held_days, threshold=threshold),
            "execution": execution,
            "unauthorized": unauthorized,
            "skip_reason": (skip.message if skip is not None else None),
            "order": ({
                "id": order.id,
                "status": order.status,
                "status_note": (note or {}).get("text") if note else None,
                "error_message": strip_status_markers(order.error_message)[0] or None,
                "quantity": int(order.quantity or 0),
                "filled_quantity": int(order.filled_quantity or 0),
                "price": float(order.price) if order.price is not None else None,
                "filled_price": (float(order.filled_price)
                                 if order.filled_price is not None else None),
            } if order is not None else None),
        })
    # 预警清单：同票同日同条件只出一条（预判+终审两行不重复刷屏）
    warnings = []
    seen = set()
    for it in items:
        if not it["unauthorized"]:
            continue
        key = (it["trade_date"], it["stock_code"], it["condition"])
        if key in seen:
            continue
        seen.add(key)
        warnings.append({
            "trade_date": it["trade_date"],
            "stock_code": it["stock_code"],
            "condition": it["condition"],
            "condition_cn": it["condition_cn"],
            "close_price": it["close_price"],
            "avg_cost": it["avg_cost"],
            "highest_price": it["highest_price"],
            "threshold": it["threshold"],
            "held_days": it["held_days"],
            "trigger_pct": it["trigger_pct"],
            "reason": it["skip_reason"],
        })
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "items": items, "warnings": warnings, "summary": summary,
    }


def ack_decision(db: Session, session_id: int, event_id: int,
                 note: Optional[str] = None,
                 operator: Optional[str] = None) -> Optional[dict]:
    """确认/关闭单条决策事件；session 或事件不存在返回 None。

    重复确认幂等覆盖（更新备注与时间），便于补记处理说明；每次操作都写审计行
    （from_status → acked），保证「谁、何时、从什么到什么、为什么」可追溯。
    """
    if not db.query(LiveSession.id).filter(LiveSession.id == session_id).first():
        return None
    event = (
        db.query(LiveDecisionEvent)
        .filter(LiveDecisionEvent.live_session_id == session_id,
                LiveDecisionEvent.id == event_id)
        .first()
    )
    if event is None:
        return None
    resolved_note = (str(note).strip()[:200]
                     if note not in (None, "") else None)
    resolved_operator = (str(operator).strip()[:64]
                         if operator not in (None, "") else None)
    prev_status = getattr(event, "ack_status", None) or "open"
    event.ack_status = "acked"
    event.ack_note = resolved_note
    event.ack_at = datetime.now()
    event.ack_by = resolved_operator
    db.add(LiveDecisionAckLog(
        batch_id=None, live_session_id=session_id, event_id=event.id,
        action="ack", from_status=prev_status, to_status="acked",
        operator=resolved_operator, reason=resolved_note))
    db.commit()
    return serialize_decision(event)


def preview_batch_ack(db: Session, session_id: int, *,
                      gate: Optional[str] = None, layer: Optional[str] = None,
                      action: Optional[str] = None,
                      keyword: Optional[str] = None,
                      start: Optional[date] = None,
                      end: Optional[date] = None) -> Optional[dict]:
    """批量确认预览：必须带筛选条件，返回「将确认 N 条」与高危排除数。

    高危门类永远不进入可批量集合（``HIGH_RISK_DECISION_GATES``），只能逐条确认。
    ``action`` 仅作附加收窄，不能单独作为筛选条件。
    """
    if not db.query(LiveSession.id).filter(LiveSession.id == session_id).first():
        return None
    if not _decision_filters_provided(
            gate=gate, layer=layer, action=action, keyword=keyword,
            start=start, end=end):
        raise ValueError("批量确认必须至少指定一个筛选条件（gate/layer/"
                         "时间范围/关键字）")
    base = _decision_base_query(db).filter(
        LiveDecisionEvent.live_session_id == session_id,
        _open_decision_clause())
    filtered = _apply_decision_filters(
        base, gate=gate, layer=layer, action=action, keyword=keyword,
        start=start, end=end)
    matched_rows = filtered.filter(~_high_risk_clause()).all()
    matched_total = filtered.count()
    by_gate: Dict[str, int] = {}
    for e in matched_rows:
        by_gate[e.gate] = by_gate.get(e.gate, 0) + 1
    return {
        "matched": len(matched_rows),
        "high_risk_excluded": max(matched_total - len(matched_rows), 0),
        "by_gate": by_gate,
        "high_risk_gates": [
            {"gate": g, "reason": r}
            for g, r in HIGH_RISK_DECISION_GATES.items()
        ],
    }


def batch_ack_decisions(db: Session, session_id: int, *,
                        gate: Optional[str] = None, layer: Optional[str] = None,
                        action: Optional[str] = None,
                        keyword: Optional[str] = None,
                        start: Optional[date] = None,
                        end: Optional[date] = None,
                        note: Optional[str] = None,
                        operator: Optional[str] = None,
                        expected_count: Optional[int] = None) -> Optional[dict]:
    """按筛选条件批量确认（不含高危门类），逐条写审计 + 一条批量汇总。

    - 必须至少一个筛选条件（不提供「全选所有」）；
    - ``note``（原因）必填；
    - ``expected_count`` 与预览数不一致时返回 ``conflict=True``，由路由转 409，
      避免预览后事件集合变化导致「确认了没看过的内容」；
    - 高危门类被排除，只在结果中报告排除条数，绝不自动确认。
    """
    if not db.query(LiveSession.id).filter(LiveSession.id == session_id).first():
        return None
    if not _decision_filters_provided(
            gate=gate, layer=layer, action=action, keyword=keyword,
            start=start, end=end):
        raise ValueError("批量确认必须至少指定一个筛选条件（gate/layer/"
                         "时间范围/关键字）")
    resolved_note = str(note or "").strip()[:200]
    if not resolved_note:
        raise ValueError("批量确认必须填写确认原因")
    resolved_operator = (str(operator).strip()[:64]
                         if operator not in (None, "") else "web")
    base = _decision_base_query(db).filter(
        LiveDecisionEvent.live_session_id == session_id,
        _open_decision_clause())
    filtered = _apply_decision_filters(
        base, gate=gate, layer=layer, action=action, keyword=keyword,
        start=start, end=end)
    rows = (filtered.filter(~_high_risk_clause())
            .order_by(LiveDecisionEvent.id).all())
    matched_total = filtered.count()
    excluded = max(matched_total - len(rows), 0)
    if expected_count is not None:
        try:
            expected = int(expected_count)
        except (TypeError, ValueError):
            raise ValueError("expected_count 须为整数")
        if expected != len(rows):
            return {"conflict": True, "matched": len(rows),
                    "high_risk_excluded": excluded}
    if not rows:
        return {"acked": 0, "batch_id": None, "matched": 0,
                "high_risk_excluded": excluded, "note": resolved_note,
                "operator": resolved_operator}
    batch_id = uuid.uuid4().hex
    now = datetime.now()
    filters_payload = {
        "gate": gate, "layer": layer, "action": action,
        "keyword": (str(keyword).strip() if keyword else None),
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    db.add(LiveDecisionAckLog(
        batch_id=batch_id, live_session_id=session_id, event_id=None,
        action="ack", from_status=None, to_status="acked",
        operator=resolved_operator, reason=resolved_note,
        filters_json=json.dumps(filters_payload, ensure_ascii=False)[:1000],
        affected_count=len(rows)))
    for event in rows:
        prev_status = getattr(event, "ack_status", None) or "open"
        event.ack_status = "acked"
        event.ack_note = resolved_note
        event.ack_at = now
        event.ack_by = resolved_operator
        db.add(LiveDecisionAckLog(
            batch_id=batch_id, live_session_id=session_id, event_id=event.id,
            action="ack", from_status=prev_status, to_status="acked",
            operator=resolved_operator, reason=resolved_note))
    db.commit()
    return {"acked": len(rows), "batch_id": batch_id, "matched": len(rows),
            "high_risk_excluded": excluded, "note": resolved_note,
            "operator": resolved_operator}


def archive_stale_decisions(db: Session, *, days: int = 7,
                            now: Optional[datetime] = None,
                            session_id: Optional[int] = None) -> dict:
    """过期归档：open 且超过 ``days`` 天未处理的事件移出「未处理」计数。

    只改状态，不删除记录：``ack_status=archived`` + ``archived_at`` +
    ``archive_reason``，仍可按 ``ack_status=archived`` 查询回看。高危门类
    （``HIGH_RISK_DECISION_GATES``）不自动归档，避免变相掩盖真问题。
    ``days <= 0`` 表示关闭，直接返回 0。
    """
    if days is None or int(days) <= 0:
        return {"archived": 0, "days": days, "batch_id": None}
    days = int(days)
    now_utc = now or _utcnow_naive()
    if now_utc.tzinfo is not None:
        now_utc = now_utc.astimezone(timezone.utc).replace(tzinfo=None)
    cutoff = now_utc - timedelta(days=days)
    query = db.query(LiveDecisionEvent).filter(
        _open_decision_clause(),
        ~_high_risk_clause(),
        LiveDecisionEvent.created_at.isnot(None),
        LiveDecisionEvent.created_at < cutoff,
    )
    if session_id is not None:
        query = query.filter(LiveDecisionEvent.live_session_id == int(session_id))
    rows = query.order_by(LiveDecisionEvent.id).all()
    if not rows:
        return {"archived": 0, "days": days, "batch_id": None}
    batch_id = uuid.uuid4().hex
    reason = ("超过 %d 天未处理自动归档（仅移出未处理计数，记录仍可查询回看）"
              % days)[:200]
    per_session: Dict[int, int] = {}
    for event in rows:
        prev_status = getattr(event, "ack_status", None) or "open"
        event.ack_status = "archived"
        event.archived_at = now_utc
        event.archive_reason = reason
        per_session[event.live_session_id] = (
            per_session.get(event.live_session_id, 0) + 1)
        db.add(LiveDecisionAckLog(
            batch_id=batch_id, live_session_id=event.live_session_id,
            event_id=event.id, action="archive", from_status=prev_status,
            to_status="archived", operator="system:auto-archive",
            reason=reason))
    for sid, count in per_session.items():
        db.add(LiveDecisionAckLog(
            batch_id=batch_id, live_session_id=sid, event_id=None,
            action="archive", from_status=None, to_status="archived",
            operator="system:auto-archive", reason=reason,
            filters_json=json.dumps(
                {"days": days, "cutoff": cutoff.isoformat()},
                ensure_ascii=False)[:1000], affected_count=count))
    db.commit()
    return {"archived": len(rows), "days": days, "batch_id": batch_id}


def serialize_ack_log(log: LiveDecisionAckLog) -> dict:
    return {
        "id": log.id,
        "batch_id": log.batch_id,
        "live_session_id": log.live_session_id,
        "event_id": log.event_id,
        "action": log.action,
        "from_status": log.from_status,
        "to_status": log.to_status,
        "operator": log.operator,
        "reason": log.reason,
        "filters_json": log.filters_json,
        "affected_count": log.affected_count,
        "created_at": _iso_utc(log.created_at),
    }


def list_decision_ack_logs(db: Session, session_id: int,
                           limit: int = 200,
                           event_id: Optional[int] = None) -> Optional[dict]:
    """处理审计回看（只读）：单条确认 / 批量确认 / 过期归档逐条可查。"""
    if not db.query(LiveSession.id).filter(LiveSession.id == session_id).first():
        return None
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 200
    limit = min(max(limit, 1), 1000)
    query = db.query(LiveDecisionAckLog).filter(
        LiveDecisionAckLog.live_session_id == session_id)
    if event_id is not None:
        query = query.filter(LiveDecisionAckLog.event_id == int(event_id))
    total = query.count()
    rows = (query.order_by(LiveDecisionAckLog.created_at.desc(),
                           LiveDecisionAckLog.id.desc())
            .limit(limit).all())
    return {"items": [serialize_ack_log(r) for r in rows], "total": total,
            "limit": limit}


class DecisionArchiveScheduler:
    """进程内过期归档调度（daemon 线程，默认每小时扫描一次）。

    只归档「open 且超过 ``live.decision_archive_days`` 天」的非高危事件；
    配置 ``<=0`` 关闭。单次失败只记日志，绝不影响实盘主链路。
    """

    def __init__(self, *, session_factory=None, cfg_provider=None,
                 interval_seconds: float = 3600.0,
                 now_fn=_utcnow_naive):
        self._factory = session_factory or SessionLocal
        self._cfg = cfg_provider or load_config
        self._interval = max(float(interval_seconds), 60.0)
        self._now = now_fn
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="decision-archive-scheduler",
                daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        # 首轮等待一个周期再扫描：避免测试/短生命周期进程一启动就写生产库。
        while not self._stop.wait(self._interval):
            try:
                self.maybe_run()
            except Exception:  # noqa: BLE001 — 归档失败不得拖垮进程
                logger.exception("决策事件过期归档异常（下轮重试）")

    def maybe_run(self) -> Optional[dict]:
        cfg = self._cfg() or {}
        live_cfg = cfg.get("live") or {}
        try:
            days = int(live_cfg.get("decision_archive_days", 7))
        except (TypeError, ValueError):
            days = 7
        if days <= 0:
            return None
        db = self._factory()
        try:
            result = archive_stale_decisions(db, days=days, now=self._now())
        finally:
            db.close()
        if result.get("archived"):
            logger.info("决策事件过期归档 %d 条（%d 天，batch=%s）",
                        result["archived"], days, result.get("batch_id"))
        return result



def search_decision_events(db: Session, *, session_id: Optional[int] = None,
                           gate: Optional[str] = None,
                           layer: Optional[str] = None,
                           action: Optional[str] = None,
                           ack_status: Optional[str] = None,
                           keyword: Optional[str] = None,
                           start: Optional[date] = None,
                           end: Optional[date] = None,
                           limit: int = 200,
                           offset: int = 0) -> dict:
    """L4 关键事件检索：跨会话只读查询 ``live_decision_events``。

    过滤维度：会话 / gate / layer / action / ack 状态 / 关键字（message、stock_code、
    param_name）/ ``created_at`` 自然日闭区间（``start``、``end`` 为 Asia/Shanghai
    日期，按数据库本地时间比较）。按 ``created_at``、``id`` 倒序，``limit`` 夹在
    1~1000；bar_time 历史脏行沿用 ``session_decisions`` 同一年份下限过滤。

    纯只读：不写库、不改 ack、不触发任何交易路径。
    ``ack_status=open`` 复用统一「open 且未归档」谓词；``acked`` 只含人工确认；
    ``archived`` 为过期归档回看。
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 200
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    limit = min(max(limit, 1), 1000)
    offset = max(offset, 0)

    query = _decision_base_query(db)
    if session_id is not None:
        query = query.filter(LiveDecisionEvent.live_session_id == int(session_id))
    if ack_status == "open":
        query = query.filter(_open_decision_clause())
    elif ack_status == "acked":
        query = query.filter(LiveDecisionEvent.ack_status == "acked",
                             LiveDecisionEvent.archived_at.is_(None))
    elif ack_status == "archived":
        query = query.filter(or_(
            LiveDecisionEvent.ack_status == "archived",
            LiveDecisionEvent.archived_at.isnot(None)))
    query = _apply_decision_filters(
        query, gate=gate, layer=layer, action=action, keyword=keyword,
        start=start, end=end)

    total = query.count()
    rows = (query.order_by(LiveDecisionEvent.created_at.desc(),
                           LiveDecisionEvent.id.desc())
            .offset(offset).limit(limit).all())
    session_ids = {int(d.live_session_id) for d in rows}
    names = {}
    if session_ids:
        names = dict(
            db.query(LiveSession.id, LiveSession.name)
            .filter(LiveSession.id.in_(session_ids)).all())
    items = []
    for d in rows:
        item = serialize_decision(d)
        item["session_id"] = d.live_session_id
        item["session_name"] = names.get(d.live_session_id)
        items.append(item)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def serialize_signal(s: LiveSignal) -> dict:
    # 保护窗拒绝不是错误：新版本 blocked_window、旧版本 failed+保护窗文案
    # 都走 status_note（前端灰/橙角标），错误列只在确有错误时显示红字。
    status_note = signal_status_note(s.status, s.alert_status, s.alert_error)
    alert_error = None if status_note is not None else s.alert_error
    status = s.status
    alert_status = s.alert_status
    if status_note is not None and status_note["code"] == "signal_blocked_window_legacy":
        # 旧版本把保护窗拒绝落成 failed：对外状态按语义归还为「暂缓」，让各版本
        # 前端都能直接显示「保护窗暂缓」而不是红色「推送失败」。DB 行不动
        # （补推仍按 failed+文案识别），原始值另给 raw_* 供审计。
        status = "blocked_window"
        alert_status = "blocked_window"
    return {
        "id": s.id,
        "portfolio_id": s.portfolio_strategy_id,
        "strategy_id": s.strategy_id,
        "stock_code": s.stock_code,
        "period": s.period,
        "bar_time": _iso_cst(s.bar_time),
        "formula_name": s.formula_name,
        "signal_name": s.signal_name,
        "signal_type": s.signal_type,
        "trigger_value": s.trigger_value,
        "price": str(s.price) if s.price is not None else None,
        "execution_mode": s.execution_mode,
        "status": status,
        "status_note": status_note,
        "alert_status": alert_status,
        "alert_error": alert_error,
        "raw_status": s.status,
        "raw_alert_status": s.alert_status,
        "tdx_run_id": s.tdx_run_id,
        "created_at": _iso_utc(s.created_at),
        # alerted_at 由 SignalMonitor 用 now_shanghai() 写入（非 server_default），
        # 按上海时区标注；标成 UTC 会让外部消费方偏移 8 小时。
        "alerted_at": _iso_cst(s.alerted_at),
    }


def session_signals(db, session_id, strategy_id=None, stock_code=None,
                    signal_type=None, execution_mode=None, alert_status=None,
                    start=None, end=None, limit=100, offset=0):
    if db.query(LiveSession).filter(LiveSession.id == session_id).first() is None:
        return None
    q = db.query(LiveSignal).filter(LiveSignal.live_session_id == session_id)
    if strategy_id is not None:
        q = q.filter(LiveSignal.strategy_id == strategy_id)
    if stock_code:
        q = q.filter(LiveSignal.stock_code == stock_code)
    if signal_type:
        q = q.filter(LiveSignal.signal_type == signal_type)
    if execution_mode:
        q = q.filter(LiveSignal.execution_mode == execution_mode)
    if alert_status:
        q = q.filter(LiveSignal.alert_status == alert_status)
    if start is not None:
        q = q.filter(LiveSignal.bar_time >= start)
    if end is not None:
        q = q.filter(LiveSignal.bar_time <= end)
    total = q.count()
    rows = (q.order_by(LiveSignal.bar_time.desc(), LiveSignal.id.desc())
            .offset(offset).limit(min(max(limit, 1), 500)).all())
    return {"items": [serialize_signal(r) for r in rows], "total": total}


# ---------------------------------------------------------------------------
# N2 / K7 理论 vs 实际对照
# ---------------------------------------------------------------------------
def _curve_points(rows) -> list:
    """[(date, total_value)] → 首点归一曲线（跨初始资金可叠加）。"""
    points = [(d, float(v)) for d, v in rows if v is not None]
    base = next((v for _, v in points if v > 0), None)
    return [
        {
            "date": d.isoformat(),
            "total_value": round(v, 2),
            "index_value": round(v / base, 6) if base else None,
        }
        for d, v in points
    ]


def _curve_metrics(curve: list) -> dict:
    """曲线口径指标：累计收益 / 最大回撤（基于归一净值，与初始资金无关）。"""
    values = [p["total_value"] for p in curve if p["total_value"] is not None]
    if len(values) < 2:
        # 单点曲线无法定义累计收益/回撤：返回空而不是假 0。
        return {"total_return": None, "max_drawdown": None}
    peak = values[0]
    max_dd = 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            max_dd = min(max_dd, v / peak - 1)
    return {
        "total_return": (round(values[-1] / values[0] - 1, 6)
                         if values[0] else None),
        "max_drawdown": round(max_dd, 6),
    }


def _session_portfolio_ids(db: Session, session_id: int) -> List[int]:
    """会话关联的组合策略 id（理论侧自动关联的候选范围）。"""
    rows = (
        db.query(LiveSessionPortfolio.portfolio_strategy_id)
        .filter(LiveSessionPortfolio.session_id == session_id)
        .all()
    )
    return [int(r[0]) for r in rows]


def _latest_portfolio_backtest_record(
    db: Session, portfolio_ids: List[int],
    portfolio_id: Optional[int] = None,
) -> Optional[BacktestRecord]:
    """按组合自动关联「最近一次已完成回测记录」。

    优先取有组合日快照的记录（否则理论侧仍是空曲线）；排除 walk-forward /
    参数扰动等派生记录，避免把辅助产物当主回测基准。
    """
    ids = [portfolio_id] if portfolio_id else list(portfolio_ids or [])
    if not ids:
        return None
    candidates = (
        db.query(BacktestRecord)
        .filter(
            BacktestRecord.portfolio_strategy_id.in_(ids),
            BacktestRecord.status == "completed",
            BacktestRecord.walk_forward_run_id.is_(None),
            BacktestRecord.param_perturb_run_id.is_(None),
        )
        .order_by(BacktestRecord.completed_at.desc(), BacktestRecord.id.desc())
        .all()
    )
    if not candidates:
        return None
    candidate_ids = [int(c.id) for c in candidates]
    with_snapshots = {
        int(r[0]) for r in
        db.query(BacktestDailySnapshot.backtest_record_id)
        .filter(
            BacktestDailySnapshot.backtest_record_id.in_(candidate_ids),
            BacktestDailySnapshot.target_type == "portfolio",
        )
        .distinct()
        .all()
    }
    for rec in candidates:
        if int(rec.id) in with_snapshots:
            return rec
    return candidates[0]


def _snapshot_dividend_mode(raw) -> Optional[str]:
    """从回测 params_snapshot 读 dividend_mode（容错：非法 JSON/缺失返回 None）。"""
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict):
        mode = data.get("dividend_mode")
        return mode if isinstance(mode, str) else None
    return None


def _pairing_role_map(plan) -> Tuple[List[int], Dict[int, str]]:
    """拼盘冻结绑定的成员顺序与角色；缺失/非法绑定返回空。"""
    order: List[int] = []
    roles: Dict[int, str] = {}
    try:
        binding = capital_inheritance.normalize_binding(plan.binding_json)
    except Exception:  # noqa: BLE001
        binding = {"lender": {}, "borrowers": [], "loan": {}}

    def _add(raw, role: str) -> None:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            return
        if sid in roles:
            return
        roles[sid] = role
        order.append(sid)

    _add(binding["lender"].get("strategy_id"), "lender")
    for borrower in binding["borrowers"]:
        _add(borrower["binding"].get("strategy_id"), "borrower")
    return order, roles


def _strategy_ps_id(db: Session, strategy_id: int,
                    allowed: set) -> Optional[int]:
    """策略所属组合 id（PortfolioStrategy.id）；不在会话组合内返回 None。"""
    row = db.query(Strategy.portfolio_id).filter(
        Strategy.id == strategy_id).first()
    if row is None:
        return None
    ps_id = int(row[0])
    return ps_id if ps_id in allowed else None


def _pairing_member_record(db: Session, plan, group_id: Optional[int],
                           strategy_id: int, ps_id: Optional[int]):
    """成员理论记录：运行组成员记录优先，其次拼盘边/头记录。"""
    if group_id and ps_id is not None:
        rec = (
            db.query(BacktestRecord)
            .filter(BacktestRecord.run_group_id == group_id,
                    BacktestRecord.portfolio_strategy_id == ps_id)
            .order_by(BacktestRecord.id.desc())
            .first()
        )
        if rec is not None:
            return rec
    if plan is None:
        return None
    if (plan.lender_strategy_id == strategy_id
            and plan.lender_record_id):
        return db.get(BacktestRecord, int(plan.lender_record_id))
    edges = (
        db.query(CapitalPairing)
        .filter(CapitalPairing.pairing_plan_id == plan.id,
                CapitalPairing.borrower_id == strategy_id)
        .all()
    )
    for edge in edges:
        if edge.borrower_record_id:
            return db.get(BacktestRecord, int(edge.borrower_record_id))
    if plan.backtest_record_id:
        return db.get(BacktestRecord, int(plan.backtest_record_id))
    return None


def _member_theory_curve(db: Session, record_id: int,
                         start_date: Optional[date],
                         end_date: Optional[date]) -> list:
    q = db.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=record_id, target_type="portfolio")
    if start_date:
        q = q.filter(BacktestDailySnapshot.snap_date >= start_date)
    if end_date:
        q = q.filter(BacktestDailySnapshot.snap_date <= end_date)
    rows = q.order_by(BacktestDailySnapshot.snap_date).all()
    return _curve_points([(r.snap_date, r.total_value) for r in rows])


def _member_live_curve(db: Session, session_id: int, ps_id: Optional[int],
                       start_date: Optional[date],
                       end_date: Optional[date]) -> list:
    if ps_id is None:
        return []
    q = db.query(LivePortfolioDaily).filter(
        LivePortfolioDaily.live_session_id == session_id,
        LivePortfolioDaily.portfolio_strategy_id == ps_id)
    if start_date:
        q = q.filter(LivePortfolioDaily.trade_date >= start_date)
    if end_date:
        q = q.filter(LivePortfolioDaily.trade_date <= end_date)
    rows = q.order_by(LivePortfolioDaily.trade_date).all()
    return _curve_points([(r.trade_date, r.total_value) for r in rows])


def _overlap_deviation(theory_curve: list, live_curve: list) -> Optional[dict]:
    """成员级偏差：只用两侧同日点，不足 2 天返回 None（不给假 0）。"""
    theory = {p["date"]: p["total_value"] for p in theory_curve}
    live = {p["date"]: p["total_value"] for p in live_curve}
    common = sorted(set(theory) & set(live))
    if len(common) < 2:
        return None
    t_metrics = _curve_metrics([{"total_value": theory[d]} for d in common])
    l_metrics = _curve_metrics([{"total_value": live[d]} for d in common])
    return {
        "common_days": len(common),
        "window_start": common[0],
        "window_end": common[-1],
        "return_gap": (
            round(l_metrics["total_return"] - t_metrics["total_return"], 6)
            if (l_metrics.get("total_return") is not None
                and t_metrics.get("total_return") is not None) else None),
        "max_drawdown_gap": (
            round(l_metrics["max_drawdown"] - t_metrics["max_drawdown"], 6)
            if (l_metrics.get("max_drawdown") is not None
                and t_metrics.get("max_drawdown") is not None) else None),
    }


def compute_pairing_theory_vs_live(
    db: Session, session, portfolio_id: Optional[int] = None,
    start_date: Optional[date] = None, end_date: Optional[date] = None,
) -> Optional[dict]:
    """F4：拼盘/运行组会话按成员对比理论 vs 实盘。

    非拼盘会话返回 ``None``（继续走 N2 单记录对照）；拼盘会话返回成员列表，
    每个成员独立给出理论曲线、实盘曲线、同日偏差与缺失提示。
    """
    plan_binding_id = getattr(session, "pairing_plan_id", None)
    group_id = getattr(session, "backtest_run_group_id", None)
    if not plan_binding_id and not group_id:
        return None
    source = "pairing_plan" if plan_binding_id else "backtest_run_group"
    plan = _resolve_bound_pairing_plan(db, session)
    if plan is None:
        return {
            "bound": True, "found": False, "source": source,
            "plan_id": plan_binding_id, "run_group_id": group_id,
            "members": [], "theory_series_status": "record_missing",
            "warnings": [{
                "code": "pairing_plan_missing",
                "message": "绑定的拼盘不存在：无法按成员对比理论侧，"
                           "实盘侧仍按会话展示",
            }],
        }

    allowed = set(_session_portfolio_ids(db, session.id))
    if portfolio_id:
        allowed = {portfolio_id} if portfolio_id in allowed else set()
    order, roles = _pairing_role_map(plan)
    warnings: List[dict] = []
    if not order:
        warnings.append({
            "code": "pairing_members_missing",
            "message": "拼盘未冻结成员绑定（binding_json 为空），无法按成员对比",
        })

    members: List[dict] = []
    for sid in order:
        ps_id = _strategy_ps_id(db, sid, allowed)
        if portfolio_id and ps_id != portfolio_id:
            continue
        name_row = db.query(Strategy.name).filter(Strategy.id == sid).first()
        name = name_row[0] if name_row else None
        member_warnings: List[dict] = []

        rec = _pairing_member_record(db, plan, group_id, sid, ps_id)
        theory_curve: list = []
        if rec is None:
            theory_status = "record_missing"
            member_warnings.append({
                "code": "member_record_missing",
                "message": f"缺少成员回测记录：策略 #{sid}（{name or '-'}），"
                           "理论侧无法生成",
            })
        else:
            theory_curve = _member_theory_curve(
                db, rec.id, start_date, end_date)
            if not theory_curve:
                theory_status = "empty"
                member_warnings.append({
                    "code": "member_theory_empty",
                    "message": f"成员回测记录 #{rec.id} 在窗口内无日快照",
                })
            elif len(theory_curve) < 2:
                theory_status = "insufficient"
            else:
                theory_status = "ok"

        live_curve = _member_live_curve(
            db, session.id, ps_id, start_date, end_date)
        live_status = "ok" if len(live_curve) >= 2 else (
            "insufficient" if live_curve else "missing")
        if not live_curve:
            member_warnings.append({
                "code": "member_live_missing",
                "message": f"成员策略 #{sid}（{name or '-'}）暂无实盘日序列",
            })

        members.append({
            "strategy_id": sid,
            "strategy_name": name,
            "role": roles.get(sid),
            "portfolio_strategy_id": ps_id,
            "theory": {
                "record_id": int(rec.id) if rec is not None else None,
                "record_name": getattr(rec, "name", None),
                "status": theory_status,
                "curve": theory_curve,
                "metrics": _curve_metrics(theory_curve),
            },
            "live": {
                "status": live_status,
                "curve": live_curve,
                "metrics": _curve_metrics(live_curve),
            },
            "deviation": _overlap_deviation(theory_curve, live_curve),
            "warnings": member_warnings,
        })
        warnings.extend(member_warnings)

    statuses = [m["theory"]["status"] for m in members]
    if not members:
        theory_status = "record_missing"
    elif any(s == "ok" for s in statuses):
        theory_status = "ok"
    elif all(s == "record_missing" for s in statuses):
        theory_status = "record_missing"
    else:
        theory_status = "empty"
    return {
        "bound": True, "found": True, "source": source,
        "plan_id": plan.id, "plan_name": plan.name,
        "plan_status": plan.status, "run_group_id": group_id,
        "members": members,
        "theory_series_status": theory_status,
        "warnings": warnings,
    }


def compute_theory_vs_live(
    db: Session, session, portfolio_id: Optional[int] = None,
    start_date: Optional[date] = None, end_date: Optional[date] = None,
) -> dict:
    """N2：绑定回测记录（理论）与实盘日序列/成交（实际）的同窗对照。

    - 理论侧：``backtest_records`` 绑定的组合日快照 + 成交
    - 实际侧：``live_portfolio_daily`` + ``live_trades`` + ``live_orders``
    - 滑移：同股票/同日/同方向的理论均价 vs 实盘均价，买贵卖贱记为正
    - 未绑定回测记录时不报错（bound=False，只回实际侧），便于实盘页常驻展示
    """
    result: dict = {
        "bound": False, "backtest_record_id": None, "backtest_name": None,
        # manual=会话显式绑定；auto=按会话组合自动关联最近已完成回测
        "binding_source": None,
        # missing=无日序列；ok=有曲线（单点也归 ok，但指标会保持为空）
        "live_series_status": "missing",
        # no_binding / record_missing / empty / ok
        "theory_series_status": "no_binding",
        "window": {"start": None, "end": None},
        "theory": {"curve": [], "metrics": {}},
        "live": {"curve": [], "metrics": {}},
        "deviation": None,
        "warnings": [],
    }

    live_q = db.query(LivePortfolioDaily).filter(
        LivePortfolioDaily.live_session_id == session.id)
    if portfolio_id:
        live_q = live_q.filter(
            LivePortfolioDaily.portfolio_strategy_id == portfolio_id)
    if start_date:
        live_q = live_q.filter(LivePortfolioDaily.trade_date >= start_date)
    if end_date:
        live_q = live_q.filter(LivePortfolioDaily.trade_date <= end_date)
    live_rows = live_q.order_by(LivePortfolioDaily.trade_date).all()
    if live_rows:
        result["live_series_status"] = "ok"
    else:
        result["warnings"].append(
            "无实盘日序列（live_portfolio_daily 尚未生成）：该表只在交易日 "
            "14:30 由运行中的 auto/shadow 会话写入，会话若在 14:30 前停止则"
            "当天不会落行；新版会在会话启动/停止时补写当日快照，重启会话后"
            "即可看到")

    live_curve = _curve_points(
        [(r.trade_date, r.total_value) for r in live_rows])

    trade_q = db.query(LiveTrade).filter(
        LiveTrade.live_session_id == session.id)
    if portfolio_id:
        trade_q = trade_q.filter(
            LiveTrade.portfolio_strategy_id == portfolio_id)
    if start_date:
        trade_q = trade_q.filter(LiveTrade.trade_time >= datetime.combine(
            start_date, datetime.min.time()))
    if end_date:
        trade_q = trade_q.filter(LiveTrade.trade_time <= datetime.combine(
            end_date, datetime.max.time()))
    live_trades = trade_q.all()

    order_q = db.query(LiveOrder).filter(
        LiveOrder.live_session_id == session.id)
    if portfolio_id:
        order_q = order_q.filter(
            LiveOrder.portfolio_strategy_id == portfolio_id)
    if start_date:
        order_q = order_q.filter(LiveOrder.created_at >= datetime.combine(
            start_date, datetime.min.time()))
    if end_date:
        order_q = order_q.filter(LiveOrder.created_at <= datetime.combine(
            end_date, datetime.max.time()))
    live_orders = order_q.all()

    filled = sum(1 for o in live_orders
                 if (o.filled_quantity or 0) >= (o.quantity or 0)
                 and (o.quantity or 0) > 0)
    partial = sum(1 for o in live_orders
                  if 0 < (o.filled_quantity or 0) < (o.quantity or 0))
    live_metrics = _curve_metrics(live_curve)
    live_metrics.update({
        "trades_count": len(live_trades),
        "orders_count": len(live_orders),
        "filled_orders": filled,
        "partial_orders": partial,
        "fill_rate": (round(filled / len(live_orders), 4)
                      if live_orders else None),
    })
    result["live"] = {"curve": live_curve, "metrics": live_metrics}

    # F4：拼盘/运行组会话按成员对比；非拼盘会话继续走 N2 单记录路径。
    pairing = compute_pairing_theory_vs_live(
        db, session, portfolio_id=portfolio_id,
        start_date=start_date, end_date=end_date)
    if pairing is not None:
        result["pairing"] = pairing
        result["bound"] = bool(pairing.get("found"))
        result["binding_source"] = pairing.get("source")
        result["backtest_record_id"] = None
        result["backtest_name"] = pairing.get("plan_name")
        result["theory_series_status"] = pairing.get("theory_series_status")
        result["warnings"].extend(
            w.get("message") for w in (pairing.get("warnings") or [])
            if w.get("message"))
        return result

    rec_id = getattr(session, "backtest_record_id", None)
    rec = None
    binding_source: Optional[str] = None
    if rec_id:
        rec = db.query(BacktestRecord).filter(BacktestRecord.id == rec_id).first()
        if rec is None:
            result["warnings"].append(
                f"绑定的回测记录 #{rec_id} 不存在，已尝试按组合自动关联")
            rec_id = None
        else:
            binding_source = "manual"
    if rec is None:
        # 继承关系未显式落库时，按会话组合自动关联最近一次已完成回测：
        # 实盘会话通常由某组合的回测起账而来，不应强迫用户先去找绑定入口。
        rec = _latest_portfolio_backtest_record(
            db, _session_portfolio_ids(db, session.id), portfolio_id)
        if rec is None:
            result["theory_series_status"] = "no_binding"
            result["warnings"].append(
                "未绑定回测记录，且该会话组合没有已完成回测：理论侧无法生成"
                "（实盘侧不受影响）。可在面板上方选择回测记录并保存绑定")
            return result
        rec_id = int(rec.id)
        binding_source = "auto"
    result["binding_source"] = binding_source
    result["binding_note"] = (
        "自动关联：会话组合最近一次已完成回测（可在面板改选后保存）"
        if binding_source == "auto" else "会话显式绑定")
    # J3：显式标注口径差异（实盘桥行情不复权 vs 回测复权），避免把除权日附近的
    # 理论/实际信号不一致误判为策略或执行缺陷。
    bt_mode = _snapshot_dividend_mode(getattr(rec, "params_snapshot", None))
    if bt_mode is not None and bt_mode not in ("none", "exact"):
        result["warnings"].append(
            "口径差异（J3）：实盘 1d/1w/1mon 桥行情不复权（adjust=0），"
            f"回测使用 {bt_mode} 复权；除权日附近理论/实际信号可能天然不一致，"
            "非执行缺陷")

    # 曲线窗口取「回测区间 ∪ 实盘区间」：绑定回测通常止于接缝日，实盘在其后
    # 续跑；只用实盘窗口会把整段理论曲线裁掉，只用回测窗口又看不到实盘。
    live_start = live_rows[0].trade_date if live_rows else None
    live_end = live_rows[-1].trade_date if live_rows else None
    starts = [d for d in (start_date, rec.start_date, live_start) if d]
    ends = [d for d in (end_date, rec.end_date, live_end) if d]
    win_start = min(starts) if starts else None
    win_end = max(ends) if ends else None
    # 指标差异只在两段区间的重叠部分计算；接缝日之后理论侧没有数据，
    # 拿全区间收益直接相减会得出误导性的「偏差」。
    cmp_start = max(rec.start_date, live_start) if (
        rec.start_date and live_start) else None
    cmp_end = min(rec.end_date, live_end) if (
        rec.end_date and live_end) else None
    if cmp_start and cmp_end and cmp_start > cmp_end:
        cmp_start = cmp_end = None
    result.update({
        "bound": True,
        "backtest_record_id": int(rec.id),
        "backtest_name": rec.name,
        "window": {
            "start": win_start.isoformat() if win_start else None,
            "end": win_end.isoformat() if win_end else None,
        },
    })

    snap_q = db.query(BacktestDailySnapshot).filter_by(
        backtest_record_id=rec.id, target_type="portfolio")
    if win_start:
        snap_q = snap_q.filter(BacktestDailySnapshot.snap_date >= win_start)
    if win_end:
        snap_q = snap_q.filter(BacktestDailySnapshot.snap_date <= win_end)
    snaps = snap_q.order_by(BacktestDailySnapshot.snap_date).all()
    theory_curve = _curve_points(
        [(s.snap_date, s.total_value) for s in snaps])

    bt_q = db.query(BacktestTrade).filter(
        BacktestTrade.backtest_record_id == rec.id)
    if win_start:
        bt_q = bt_q.filter(BacktestTrade.bar_time >= datetime.combine(
            win_start, datetime.min.time()))
    if win_end:
        bt_q = bt_q.filter(BacktestTrade.bar_time <= datetime.combine(
            win_end, datetime.max.time()))
    theory_trades = bt_q.all()

    theory_metrics = _curve_metrics(theory_curve)
    theory_metrics["trades_count"] = len(theory_trades)
    result["theory"] = {"curve": theory_curve, "metrics": theory_metrics}
    if not snaps:
        result["theory_series_status"] = "empty"
    elif len(snaps) < 2:
        result["theory_series_status"] = "insufficient"
    else:
        result["theory_series_status"] = "ok"

    # 重叠区间内的收益/回撤：只有两侧都有 >=2 个同日点时才有意义
    cmp_theory_metrics = _curve_metrics(_curve_points([
        (s.snap_date, s.total_value) for s in snaps
        if (cmp_start is None or s.snap_date >= cmp_start)
        and (cmp_end is None or s.snap_date <= cmp_end)
    ]))
    cmp_live_metrics = _curve_metrics(_curve_points([
        (r.trade_date, r.total_value) for r in live_rows
        if (cmp_start is None or r.trade_date >= cmp_start)
        and (cmp_end is None or r.trade_date <= cmp_end)
    ]))
    cmp_theory_days = sum(
        1 for s in snaps
        if (cmp_start is None or s.snap_date >= cmp_start)
        and (cmp_end is None or s.snap_date <= cmp_end))
    cmp_live_days = sum(
        1 for r in live_rows
        if (cmp_start is None or r.trade_date >= cmp_start)
        and (cmp_end is None or r.trade_date <= cmp_end))
    if live_rows and snaps and cmp_start is None:
        result["warnings"].append(
            "实盘区间与回测区间无重叠：两条曲线各自展示，"
            "收益/回撤差异不计算（请改选覆盖实盘区间的回测记录）")
    elif cmp_start and (
            cmp_theory_days < 2 or cmp_live_days < 2):
        result["warnings"].append(
            f"重叠区间 {cmp_start.isoformat()}~{cmp_end.isoformat()} 不足 2 个"
            "交易日，收益/回撤差异不计算")

    # ---- 成交滑移：同股票/同日/同方向的理论均价 vs 实盘均价 ----
    def _avg_by_key(trades, time_attr):
        acc: Dict[tuple, list] = {}
        for t in trades:
            ts = getattr(t, time_attr, None)
            if ts is None:
                continue
            key = (t.stock_code, ts.date(), t.trade_type)
            amt, qty = acc.get(key, (0.0, 0.0))
            acc[key] = (amt + float(t.amount or 0), qty + float(t.quantity or 0))
        return acc

    theory_px = _avg_by_key(theory_trades, "bar_time")
    live_px = _avg_by_key(live_trades, "trade_time")
    weighted_dev = 0.0
    weight_sum = 0.0
    pairs = []
    for key in set(theory_px) & set(live_px):
        t_amt, t_qty = theory_px[key]
        l_amt, l_qty = live_px[key]
        if t_qty <= 0 or l_qty <= 0:
            continue
        t_px, l_px = t_amt / t_qty, l_amt / l_qty
        if t_px <= 0:
            continue
        sign = 1.0 if key[2] == "BUY" else -1.0
        dev = sign * (l_px - t_px) / t_px
        weighted_dev += dev * l_amt
        weight_sum += l_amt
        pairs.append({
            "stock_code": key[0], "date": key[1].isoformat(),
            "trade_type": key[2], "theory_price": round(t_px, 4),
            "live_price": round(l_px, 4), "deviation_bps": round(dev * 10000, 2),
        })
    pairs.sort(key=lambda p: abs(p["deviation_bps"]), reverse=True)
    result["deviation"] = {
        "return_gap": (
            round(cmp_live_metrics["total_return"]
                  - cmp_theory_metrics["total_return"], 6)
            if (cmp_live_metrics.get("total_return") is not None
                and cmp_theory_metrics.get("total_return") is not None) else None),
        "max_drawdown_gap": (
            round(cmp_live_metrics["max_drawdown"]
                  - cmp_theory_metrics["max_drawdown"], 6)
            if (cmp_live_metrics.get("max_drawdown") is not None
                and cmp_theory_metrics.get("max_drawdown") is not None) else None),
        "trades_gap": len(live_trades) - len(theory_trades),
        "slippage": {
            "matched_pairs": len(pairs),
            "weighted_deviation_bps": (
                round(weighted_dev / weight_sum * 10000, 2)
                if weight_sum else None),
            "details": pairs[:20],
        },
    }
    if not snaps:
        result["warnings"].append(
            "绑定回测记录在该窗口内无日快照，理论侧曲线为空："
            f"回测区间 {_fmt_date(rec.start_date)}~{_fmt_date(rec.end_date)}，"
            f"对照窗口 {_fmt_date(win_start)}~{_fmt_date(win_end)}；"
            "请改选覆盖该区间的回测记录")
    elif len(snaps) < 2:
        result["warnings"].append(
            "理论侧在该窗口内只有 1 个日快照，无法计算累计收益/回撤；"
            "请改选覆盖实盘区间的回测记录")
    return result


def _fmt_date(value) -> str:
    return value.isoformat() if value else "-"


# ---------------------------------------------------------------------------
# 外部信号单（通达信条件预警 / 手动粘贴）：只读台账 + 预览 + 手动导入
# ---------------------------------------------------------------------------
#: 页面/文档共用的风险声明（动态 K 线）。
EXTERNAL_SIGNAL_RISK_NOTICE = (
    "日线及以上信号单来自通达信「动态 K 线」条件预警：盘中可能触发、收盘后条件"
    "可能不再成立（信号消失）。平台在 15:06 后用 TQ 在已完成日线上重算同一公式："
    "仍成立=reconfirmed；不再成立=disappeared，只保留导入记录并发告警，绝不静默"
    "撤单、绝不追价；取不到数据=unverified，需人工确认。信号单只提供代码/方向/"
    "信号时间/价格/公式名，不含股数——股数完全由会话绑定组合的策略参数（单票"
    "仓位比例、可用资金、100 股整手、名额上限）计算，与公式信号同一条 "
    "Portfolio.on_bar 路径。"
)

#: 预览/文件读取上限（与 ExternalSignalFileSource 的 4MB 尾部读取同口径）。
_EXTERNAL_SIGNAL_PREVIEW_MAX_BYTES = 4 * 1024 * 1024
_EXTERNAL_SIGNAL_LOOKBACK_SECONDS = 300


def _db_factory_for(db: Session):
    """按当前请求的 bind 造会话工厂（台账读写用，避免依赖全局 SessionLocal）。"""
    return sessionmaker(bind=db.get_bind(), expire_on_commit=False)


# ---------------------------------------------------------------------------
# XB（外部信号显式绑定）：绑定摘要 + 会话内唯一性校验
# ---------------------------------------------------------------------------
def session_external_bindings(db: Session, session_id: int) -> List[dict]:
    """会话内的外部信号绑定清单（来源=外部文件的公式 × 专用子策略）。

    只读：未配置绑定（会话内没有 engine=external 的公式）时返回 []，所有调用方
    保持改动前行为。每条绑定携带策略级风控参数（止损/止盈/移动止损），供页面
    在绑定区展示「这条绑定实际用哪套风控」。
    """
    try:
        rows = (
            db.query(Strategy, Formula)
            .join(Formula, Formula.id == Strategy.formula_id)
            .join(
                LiveSessionPortfolio,
                LiveSessionPortfolio.portfolio_strategy_id == Strategy.portfolio_id,
            )
            .filter(
                LiveSessionPortfolio.session_id == session_id,
                Formula.engine == EXTERNAL_FORMULA_ENGINE,
            )
            .order_by(Strategy.id)
            .all()
        )
    except Exception:  # noqa: BLE001 — 只读展示，查询失败不阻断会话详情
        logger.warning("外部信号绑定查询失败（按无绑定处理）", exc_info=True)
        return []
    return [
        binding_summary(
            s.id, s.name, s.portfolio_id, f.name, s.period,
            stop_loss_ratio=getattr(s, "stop_loss_ratio", None),
            take_profit_ratio=getattr(s, "take_profit_ratio", None),
            trailing_stop_ratio=getattr(s, "trailing_stop_ratio", None),
        )
        for s, f in rows
    ]


def external_binding_conflict(
    db: Session,
    portfolio_ids: Optional[List[int]] = None,
    session_id: Optional[int] = None,
) -> Optional[str]:
    """会话内绑定唯一性校验：同一公式名只允许一条外部信号绑定。

    口径：(公式名, 方向, 周期) 唯一；方向 v1 只有买入语义，故同一公式名挂在
    两个策略下即冲突 → 拒绝保存并提示用别名（如「短线突击@动量1号」）区分。
    ``portfolio_ids`` 为空且给了 ``session_id`` 时按会话现有组合关联解析。
    """
    pids = []
    for p in portfolio_ids or []:
        try:
            pids.append(int(p))
        except (TypeError, ValueError):
            continue
    if not pids and session_id is not None:
        pids = [
            row[0] for row in
            db.query(LiveSessionPortfolio.portfolio_strategy_id)
            .filter(LiveSessionPortfolio.session_id == session_id)
            .all()
        ]
    if not pids:
        return None
    try:
        rows = (
            db.query(Formula.name, Strategy.id)
            .join(Strategy, Strategy.formula_id == Formula.id)
            .filter(
                Strategy.portfolio_id.in_(pids),
                Formula.engine == EXTERNAL_FORMULA_ENGINE,
            )
            .order_by(Strategy.id)
            .all()
        )
    except Exception:  # noqa: BLE001 — 校验查询失败不阻断保存（运行期匹配仍生效）
        logger.warning("外部信号绑定唯一性校验查询失败（放行）", exc_info=True)
        return None
    seen: Dict[str, int] = {}
    for name, sid in rows:
        if not name:
            continue
        if name in seen:
            return (
                "同一会话内外部信号绑定冲突：公式「%s」同时绑定在策略 %s 与 %s 上"
                "（同一 (公式名, 方向, 周期) 只允许一条绑定）。%s"
                % (name, seen[name], sid, alias_hint(name)))
        seen[name] = sid
    return None


def _external_session_formula_names(db: Session, session_id: int) -> List[str]:
    """会话绑定组合策略用到的公式名（会话未运行时的预览口径）。"""
    try:
        rows = (
            db.query(Formula.name)
            .join(Strategy, Strategy.formula_id == Formula.id)
            .join(LiveSessionPortfolio,
                  LiveSessionPortfolio.portfolio_strategy_id == Strategy.id)
            .filter(LiveSessionPortfolio.session_id == session_id)
            .distinct()
            .all()
        )
        return sorted({r[0] for r in rows if r[0]})
    except Exception:  # noqa: BLE001 — 预览降级为空公式集（逐行显示未匹配）
        logger.warning("外部信号预览公式名查询失败", exc_info=True)
        return []


def _read_external_signal_file(path: Optional[str]) -> str:
    """读取预警文件供预览（UTF-8 优先、GBK 回落，最多 4MB 尾部；与文件源同口径）。"""
    if not path:
        return ""
    try:
        p = Path(path)
        if not p.is_file():
            return ""
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > _EXTERNAL_SIGNAL_PREVIEW_MAX_BYTES:
                f.seek(size - _EXTERNAL_SIGNAL_PREVIEW_MAX_BYTES)
                raw = f.read()
                # 丢弃被截断的首行
                raw = raw.split(b"\n", 1)[1] if b"\n" in raw else raw
            else:
                raw = f.read()
        return _decode_signal_bytes(raw)
    except Exception:  # noqa: BLE001 — 预览失败按空文本（前端显示读取失败）
        logger.warning("外部信号文件读取失败：%s", path, exc_info=True)
        return ""


def _external_order_summaries(db: Session, order_ids: List[int]) -> Dict[int, dict]:
    """台账行「关联委托」摘要（id/方向/数量/成交/状态/价格）。"""
    ids = [i for i in order_ids if i]
    if not ids:
        return {}
    try:
        rows = db.query(LiveOrder).filter(LiveOrder.id.in_(ids)).all()
        return {
            r.id: {
                "id": r.id, "trade_type": r.trade_type,
                "quantity": r.quantity,
                "filled_quantity": r.filled_quantity,
                "filled_price": (float(r.filled_price)
                                 if r.filled_price is not None else None),
                "status": r.status, "price": (float(r.price)
                                             if r.price is not None else None),
                "error_message": strip_status_markers(r.error_message)[0],
                "status_note": order_status_note(r),
            }
            for r in rows
        }
    except Exception:  # noqa: BLE001
        logger.warning("外部信号关联委托摘要查询失败", exc_info=True)
        return {}


def external_signal_board(
    db: Session, session_id: int, engines: Dict[int, LiveEngine],
    limit: int = 200,
) -> Optional[dict]:
    """工作台「外部信号单」看板数据（只读）：状态 + 今日信号槽 + 逐行记录。

    - status：文件源运行态（未运行也返回 enabled=False + 路径/说明）；
    - slots：今日信号槽（聚合：首次/末次触发、次数、是否已注入、注入价、
      收盘复核结论）；
    - rows：今日每次触发的原始行 + 处置状态/拒绝原因/关联委托；
    - sizing：运行中按组合策略参数预演「预计股数/占用资金/名额占用」；
    - summary：今日各状态计数。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    engine = engines.get(session_id)
    if engine is not None:
        try:
            status = engine.external_signal_status()
        except Exception:  # noqa: BLE001
            status = {"enabled": False, "note": "信号链路状态读取失败"}
        status["running"] = True
    else:
        status = {
            "enabled": False,
            "path": session.signal_file_path,
            "running": False,
            "note": ("会话未运行：可预览解析结果，但股数/名额与实时状态需启动后"
                     "计算；导入需会话运行且处于可导入时段"),
        }
    today = now_shanghai().date()
    day_start = datetime(today.year, today.month, today.day)
    rows = (
        db.query(LiveExternalSignal)
        .filter(LiveExternalSignal.live_session_id == session_id,
                LiveExternalSignal.signal_time >= day_start)
        .order_by(LiveExternalSignal.signal_time.desc(),
                  LiveExternalSignal.id.desc())
        .limit(limit)
        .all()
    )
    slots = (
        db.query(LiveExternalSignalSlot)
        .filter(LiveExternalSignalSlot.live_session_id == session_id,
                LiveExternalSignalSlot.trade_date == today)
        .order_by(LiveExternalSignalSlot.first_time.desc(),
                  LiveExternalSignalSlot.id.desc())
        .limit(limit)
        .all()
    )
    order_rows = _external_order_summaries(
        db, [int(i) for r in rows for i in (r.order_ids or "").split(",") if i])
    result_rows = []
    summary: Dict[str, int] = {}
    for r in rows:
        summary[r.status] = summary.get(r.status, 0) + 1
        sizing = []
        if engine is not None and r.formula_name:
            try:
                sizing = [
                    item for item in engine.preview_external_sizing({
                        "code": r.code, "formula_name": r.formula_name,
                        "price": (float(r.price) if r.price is not None else None),
                        "time": r.signal_time,
                    }) if item.get("period") == r.period
                ]
            except Exception:  # noqa: BLE001 — 预演失败不影响台账展示
                sizing = []
        ids = [int(i) for i in (r.order_ids or "").split(",") if i]
        result_rows.append({
            "id": r.id, "slot_id": r.slot_id, "source": r.source,
            "raw_line": r.raw_line, "code": r.code, "name": r.name,
            "formula_name": r.formula_name, "period": r.period,
            "signal_time": (r.signal_time.strftime("%Y-%m-%d %H:%M")
                            if r.signal_time else None),
            "price": float(r.price) if r.price is not None else None,
            "direction": r.direction, "status": r.status,
            "reason": r.reason, "order_ids": ids,
            "orders": [order_rows[i] for i in ids if i in order_rows],
            "sizing": sizing,
        })
    result_slots = [{
        "id": s.id, "code": s.code, "trade_date": s.trade_date.isoformat(),
        "direction": s.direction, "formula_name": s.formula_name,
        "period": s.period,
        "first_time": (s.first_time.strftime("%Y-%m-%d %H:%M")
                       if s.first_time else None),
        "last_time": (s.last_time.strftime("%Y-%m-%d %H:%M")
                      if s.last_time else None),
        "trigger_count": s.trigger_count,
        "latest_price": (float(s.latest_price)
                         if s.latest_price is not None else None),
        "status": s.status, "status_reason": s.status_reason,
        "injected_at": (s.injected_at.strftime("%Y-%m-%d %H:%M:%S")
                        if s.injected_at else None),
        "injected_price": (float(s.injected_price)
                           if s.injected_price is not None else None),
        "superseded_count": s.superseded_count,
        "drift_alerted": bool(s.drift_alerted),
        "verify_status": s.verify_status,
        "verify_reason": s.verify_reason,
        "verify_at": (s.verify_at.strftime("%Y-%m-%d %H:%M:%S")
                      if s.verify_at else None),
    } for s in slots]
    # P1-5（2026-12-24）：今日被丢弃的预警行计数（stale=lookback 挡掉 /
    # not_read=行不可解析）。丢弃行只进 live_external_signals、不进信号槽，
    # 故单独聚合给面板「今日丢弃 N 条」用。
    try:
        dropped_today = dict(
            db.query(LiveExternalSignal.status, func.count(LiveExternalSignal.id))
            .filter(LiveExternalSignal.live_session_id == session_id,
                    LiveExternalSignal.signal_time >= day_start,
                    LiveExternalSignal.status.in_(("stale", "not_read")))
            .group_by(LiveExternalSignal.status)
            .all())
    except Exception:  # noqa: BLE001 — 计数失败不影响看板
        dropped_today = {}
    return {
        "status": status,
        "risk_notice": EXTERNAL_SIGNAL_RISK_NOTICE,
        "date": today.isoformat(),
        # XB-3：绑定清单（来源=外部文件的公式 × 专用子策略）；无绑定为 []
        "bindings": session_external_bindings(db, session_id),
        "slots": result_slots,
        "rows": result_rows,
        "summary": summary,
        "dropped_today": {
            "stale": int(dropped_today.get("stale", 0) or 0),
            "not_read": int(dropped_today.get("not_read", 0) or 0),
            "total": int(sum(dropped_today.values())),
        },
        "limit": limit,
    }


def preview_external_signals(
    db: Session, session_id: int, engines: Dict[int, LiveEngine],
    content: Optional[str] = None,
) -> Optional[dict]:
    """只读解析预览：逐行给出「会不会导入/为什么拒绝」，不写库、不下单。

    content 为空时读取会话配置的预警文件（最多 4MB 尾部）；提供 content 时只解析
    粘贴文本。运行中额外附「预计股数/占用资金/名额占用」（与真实下单同一套参数）。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return None
    engine = engines.get(session_id)
    if engine is not None and getattr(engine, "_signal_source", None) is not None:
        names = set(engine._signal_source.formula_names)
    else:
        names = set(_external_session_formula_names(db, session_id))
    # XB-2：有绑定（来源=外部文件的公式）时预览以「是否命中绑定」判定，
    # 未命中给 unbound_formula + 可用绑定清单；无绑定时沿用旧口径。
    bindings = session_external_bindings(db, session_id)
    text = content if (content is not None and str(content).strip()) else \
        _read_external_signal_file(session.signal_file_path)
    now = now_shanghai()
    try:
        known = list_signal_keys(_db_factory_for(db), session_id, now)
    except Exception:  # noqa: BLE001
        known = set()
    parsed = preview_signal_text(
        text, names, now=now,
        lookback_seconds=_EXTERNAL_SIGNAL_LOOKBACK_SECONDS, known_keys=known,
        bindings=bindings)
    for row in parsed:
        sizing = []
        if row["status"] == "ok" and engine is not None:
            try:
                sizing = engine.preview_external_sizing({
                    "code": row["code"], "formula_name": row["formula_name"],
                    "price": (float(row["price"])
                              if row["price"] is not None else None),
                    "time": row["time"],
                })
            except Exception:  # noqa: BLE001
                sizing = []
        row["sizing"] = sizing
        row["signal_time"] = (row["time"].strftime("%Y-%m-%d %H:%M")
                              if row["time"] else None)
        row["price"] = (float(row["price"])
                        if row["price"] is not None else None)
        row["time"] = row["signal_time"]
    return {
        "date": now.strftime("%Y-%m-%d %H:%M:%S"),
        "source": ("content" if (content is not None and str(content).strip())
                   else session.signal_file_path),
        "formula_names": (
            sorted({b["formula_name"] for b in bindings if b.get("formula_name")})
            if bindings else sorted(names)),
        "bindings": bindings,
        "status": ("running" if engine is not None else "stopped"),
        "risk_notice": EXTERNAL_SIGNAL_RISK_NOTICE,
        "rows": parsed,
        "summary": {
            "total": len(parsed),
            "ok": sum(1 for r in parsed if r["status"] == "ok"),
            "rejected": sum(1 for r in parsed
                            if r["status"] not in ("ok", "blank", "header")),
        },
    }


def import_external_signals(
    db: Session, session_id: int, engines: Dict[int, LiveEngine],
    content: Optional[str] = None,
) -> tuple:
    """工作台手动导入：仅运行中 + 已启用外部信号文件 + 可导入时段。

    只导入预览为 ok 的行（公式名匹配、当日、未超新鲜度窗口、未导入过），
    逐行走与文件轮询完全相同的注入链（全部闸门不绕过）；其余行原样回传原因。
    返回 (ok_flag, data_or_(code, message))。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return False, (404, "资源不存在")
    engine = engines.get(session_id)
    if engine is None:
        return False, (409, "会话未运行：手动导入要求真实注入交易链路，请先启动会话")
    if getattr(engine, "_signal_source", None) is None:
        return False, (400, "会话未启用外部信号文件模式（signal_file_path 为空）；"
                            "手动导入会与 TQ 公式信号双触发，已拒绝")
    if getattr(engine, "_clear_buy_halt", False):
        return False, (409, "一键清仓联动停买中：外部信号源与批量报单已停止，"
                            "请先在「批量报单」页解除停买后再导入")
    now = now_shanghai()
    try:
        if not engine._quote_poll_active(now):
            return False, (400, "当前不在可导入时段（交易日 09:15–11:30 / "
                                "13:00–15:05），本次不导入")
    except Exception:  # noqa: BLE001
        pass
    text = content if (content is not None and str(content).strip()) else \
        _read_external_signal_file(session.signal_file_path)
    if not text.strip():
        return False, (400, "没有可导入的信号内容（粘贴文本或信号文件为空）")
    names = set(engine._signal_source.formula_names)
    bindings = session_external_bindings(db, session_id)
    try:
        known = list_signal_keys(_db_factory_for(db), session_id, now)
    except Exception:  # noqa: BLE001
        known = set()
    parsed = preview_signal_text(
        text, names, now=now,
        lookback_seconds=_EXTERNAL_SIGNAL_LOOKBACK_SECONDS, known_keys=known,
        bindings=bindings)
    sigs = []
    for row in parsed:
        if row["status"] != "ok":
            continue
        sigs.append({
            "code": row["code"], "name": row["name"], "time": row["time"],
            "price": row["price"], "formula_name": row["formula_name"],
            "raw": row["raw"],
        })
    outcomes = engine.import_external_signals(sigs, source="manual") if sigs else []
    for row in parsed:
        row["signal_time"] = (row["time"].strftime("%Y-%m-%d %H:%M")
                              if row["time"] else None)
        row["price"] = (float(row["price"])
                        if row["price"] is not None else None)
        row["time"] = row["signal_time"]
    return True, {
        "imported": outcomes,
        "parsed": parsed,
        "risk_notice": EXTERNAL_SIGNAL_RISK_NOTICE,
        "summary": {
            "total": len(parsed),
            "ok": len(sigs),
            "rejected": len(parsed) - len(sigs),
        },
    }
