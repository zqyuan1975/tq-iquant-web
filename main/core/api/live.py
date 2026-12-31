import asyncio
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from core.api.response import err, ok
from core.db import SessionLocal, get_db
from core.models import LiveSession, PortfolioStrategy
from core.config import load_config
from core import runtime
from core.engine.http_bridge_dispatcher import HttpBridgeDispatcher
from core.engine.cash_allocator import CAPITAL_POOL_MODES
from core.engine.live_engine import LiveEngine
from core.engine.live.timing import today_shanghai
try:
    from core.engine.ths_ui_dispatcher import ThsUiDispatcher
except Exception:  # pragma: no cover - 依赖缺失时仍可走 QMT 桥
    ThsUiDispatcher = None  # type: ignore
# 业务逻辑已下沉到 core.services.live_service（与 backtest_service 同一范式）。
# 路由层仅留 HTTP 壳：参数校验 + asyncio 任务调度 + 调 service + ok/err 翻译。
from core.services import live_service as svc

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/live", tags=["live"])

# C1（终审）：start 的 check-then-act 竞态闸。`if session_id in _ENGINES` 检查与
# `_ENGINES[session_id]=engine` 注册之间隔了 `await run_in_threadpool(svc.start_session)`
# （heartbeat/preflight/recover，秒级窗口）——并发两次 start 都见空注册表 → 双引擎
# 并发真实下单（同 session 重复下单 / 跨 session 击穿 B6）。启动稀有，临界区串行可接受。
_START_LOCK = asyncio.Lock()

# stop 收敛的时间预算：正常几百毫秒~十几秒（等当前一只 /quote 返回）；超过则先
# 把 DB 置 stopped 释放界面与占用，engine.stop() 的清理继续在后台收敛，不能让
# 会话无限停在 stopping。
_STOP_CONVERGE_TIMEOUT_SECONDS = 120.0

# 后台 stop 任务强引用：事件循环只持弱引用，任务可能被 GC 中断（导致永远
# stopping）。收敛中的 stop 任务与超时后转后台的 engine.stop() 都必须留引用。
_STOP_TASKS: set = set()


def _on_stop_task_done(task: asyncio.Task, session_id: int) -> None:
    _STOP_TASKS.discard(task)
    try:
        task.result()
        logger.info("stop 后台收敛完成：会话 %s（%s）", session_id,
                    runtime.process_tag())
    except asyncio.CancelledError:
        logger.warning("stop 后台收敛被取消：会话 %s（%s）", session_id,
                       runtime.process_tag())
    except Exception:  # noqa: BLE001
        logger.exception("stop 后台收敛失败 (session %s)", session_id)


async def _stop_and_finalize(engine, session_id: int) -> None:
    """stop 的收尾协程：先让引擎 stop() 收敛（含异常），再把 stopping → stopped。

    收尾用独立 DB session（请求 Session 已随响应关闭）；失败只记日志，
    由下次启动的 recover_stale_running_live_sessions / 僵尸抢占兜底。
    engine.stop() 超过时间预算时不取消它（取消会跳过撤单/持久化/通道关闭），
    而是先置 stopped 释放界面与占用，任务转后台继续收敛。
    """
    stop_task = asyncio.create_task(engine.stop())
    _STOP_TASKS.add(stop_task)
    try:
        logger.info(
            "stop 收敛开始：会话 %s engine.stop()（%s）", session_id,
            runtime.process_tag())
        try:
            await asyncio.wait_for(
                asyncio.shield(stop_task),
                timeout=_STOP_CONVERGE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.error(
                "engine.stop() 超时（%.0fs）：会话 %s 先置 stopped 释放占用，"
                "清理转后台继续收敛（%s）",
                _STOP_CONVERGE_TIMEOUT_SECONDS, session_id,
                runtime.process_tag())
            stop_task.add_done_callback(
                lambda t: _on_stop_task_done(t, session_id))
    except Exception:  # noqa: BLE001
        logger.exception("engine.stop() failed (session %s)", session_id)
    finally:
        if stop_task.done():
            _STOP_TASKS.discard(stop_task)
        try:
            await run_in_threadpool(svc.finalize_stopped, session_id)
            logger.info(
                "stop 收敛完成：会话 %s 已置 stopped（%s）", session_id,
                runtime.process_tag())
        except Exception:  # noqa: BLE001
            logger.exception("finalize_stopped failed (session %s)", session_id)


# ---------------------------------------------------------------------------
# 兼容 re-export：集成测试 test_live_engine_api.py 直接引用以下 live.py 符号
# （对齐 core.api.backtest 的 re-export 范式）。
# ---------------------------------------------------------------------------
# 进程注册表 re-export 为 service 持有的同一个 dict——
# live_api._ENGINES.clear() / `sid in live_api._ENGINES` 仍作用于同一对象。
_ENGINES: Dict[int, LiveEngine] = svc.ENGINES

from core.services.live_service import (  # noqa: E402
    bridge_config as _bridge_config,
    resolve_stock_codes as _resolve_stock_codes,
    serialize_order as _serialize_order,
    serialize_trade as _serialize_trade,
    aggregate_positions_from_trades as _aggregate_positions_from_trades,
    engine_virtual_positions as _engine_virtual_positions,
    normalize_pre_open_overrides,
    normalize_signal_file_path,
)


def _dispatcher_cls():
    """旧行为兼容：按 config.ths_ui.enabled 选通道（同花顺 UI / QMT 通道）。

    enabled=false（默认）时返回本模块的 HttpBridgeDispatcher（测试 monkeypatch 生效）；
    enabled=true 且依赖可用时返回 ThsUiDispatcher。新会话请用 session.engine 显式选择。
    """
    cfg = load_config()
    ths = cfg.get("ths_ui", {}) if isinstance(cfg, dict) else {}
    if isinstance(ths, dict) and ths.get("enabled") and ThsUiDispatcher is not None:
        return ThsUiDispatcher
    return HttpBridgeDispatcher


def _build_engine(session_id: int, db: Session, mode: str = "simulation",
                  dispatcher_cls=None) -> LiveEngine:
    """薄 wrapper：绑定 db_session_factory=SessionLocal + 当前配置选出的 dispatcher。

    dispatcher_cls 显式传入时优先（测试 monkeypatch 直调）；否则沿用旧的全局通道选择
    （ths_ui.enabled → 同花顺，否则 QMT 桥）。新会话请经 /sessions/{id}/start
    由 session 生效引擎决定通道。
    """
    return svc.build_engine(
        session_id, db, mode,
        db_session_factory=SessionLocal,
        dispatcher_cls=dispatcher_cls or _dispatcher_cls(),
    )


# ---------------------------------------------------------------------------
# 路由：分钟数据按需补数
# ---------------------------------------------------------------------------

@router.post("/minute/backfill")
def minute_backfill(data: dict, db: Session = Depends(get_db)):
    """按需补数（手动触发）：补缺日 + 同日缺标签，不再依赖「会话常开」。

    入参（全部可选）：

    - ``date``：``YYYY-MM-DD``，默认今天；只允许历史/当日，不接受未来；
    - ``portfolio_ids`` / ``codes``：二选一覆盖标的；都不传则按**目标日**解析
      「当天在用的会话」绑定的组合股票池（与内置下载器同源）：目标日=今天时
      运行中会话优先；目标日=历史日时优先当日会话，都没有才退回最近会话，
      并在返回 ``pool.fallback=true`` + ``hint`` 里显式说明（补的池可能不是
      当时那只）；
    - ``limit``：本次最多处理多少只（默认 200，上限 2000）；
    - ``dry_run``：只返回计划（缺多少标签），不联网、不写库。

    返回里的 ``pool`` 字段披露实际使用的池：``source``（codes / portfolio_ids /
    session_day:<id> / session_running:<id> / session_latest:<id>）、``session_id``、
    ``session_name``、``pool_size``、``used``、``fallback``。

    盘中只补「已闭合且早于当前分钟」的标签；有实盘下载器在跑时自动收敛成
    单连接低速率让行（P2 语义）。幂等，可重复调用。
    """
    ok_flag, result = svc.backfill_minute_data(db, data or {})
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


# ---------------------------------------------------------------------------
# 路由：session CRUD
# ---------------------------------------------------------------------------

@router.get("/sessions")
def list_sessions(db: Session = Depends(get_db)):
    return ok(svc.list_sessions(db))


@router.post("/sessions")
def create_session(data: dict, db: Session = Depends(get_db)):
    name = str(data.get("name") or "").strip()
    if not name:
        return err(400, "会话名称不能为空")
    mode = data.get("mode", "simulation")
    if mode not in ("simulation", "live"):
        return err(400, "mode 非法，仅支持 simulation(仿真) / live(实盘)")
    # A-6：未显式选引擎时用 tq_trade.default_engine（空/非法回退 ths_ui.enabled → ths
    # 否则 iquant），值域校验沿用下方白名单。
    engine = str(data.get("engine") or svc.default_engine())
    if engine not in svc.ENGINES_META:
        return err(400, "engine 非法，仅支持 %s" % " / ".join(svc.ENGINES_META))
    data["name"] = name
    data["engine"] = engine
    execution_mode = str(data.get("execution_mode") or "alert")
    if execution_mode not in ("alert", "auto", "manual", "shadow"):
        return err(400, "execution_mode 非法，仅支持 alert(信号) / auto(全自动) / manual(人工审批) / shadow(影子)")
    data["execution_mode"] = execution_mode
    # A1 资金池模式（默认 off=分账不分池）：off/equal/risk_budget/priority；
    # 开启后首 bar 按权重分配各组合虚拟现金，再平衡开关按交易日重复执行。
    pool_mode = str(data.get("capital_pool_mode") or "off").strip()
    if pool_mode not in CAPITAL_POOL_MODES:
        return err(400, "capital_pool_mode 非法，仅支持 off/equal/risk_budget/priority")
    data["capital_pool_mode"] = pool_mode
    data["capital_pool_rebalance_enabled"] = bool(
        data.get("capital_pool_rebalance_enabled"))
    # 会话级实盘资金基准（账户总资产口径）：None=各组合用自身 initial_capital；
    # 提供时须 >0。继承持仓的市值由引擎从起账现金扣除，避免重复计入。
    live_capital = data.get("live_capital")
    if live_capital is not None:
        try:
            live_capital = float(live_capital)
        except (TypeError, ValueError):
            return err(400, "实盘资金基准须大于 0")
        if not live_capital > 0:
            return err(400, "实盘资金基准须大于 0")
    data["live_capital"] = live_capital
    # H2/F1 绑定（三选一）：单记录 / 运行组 / 拼盘（软引用，须真实存在）。
    binding = {}
    for field in svc.SESSION_BINDING_FIELDS:
        value, binding_err = svc.parse_session_binding(data.get(field), field)
        if binding_err:
            return err(*binding_err)
        data[field] = value
        binding[field] = value
    binding_ok, binding_err = svc.validate_session_binding(db, binding)
    if not binding_ok:
        return err(*binding_err)
    # 外部信号注入（0011）：通达信「条件预警」输出文件路径；空串/缺省 → None（不启用，
    # 走 TQ 公式计算）。填写后该会话信号来源改为文件，停用 TQ 公式链路（二者互斥）。
    # 归一化（去引号 / 展开 %VAR% 与 ~）统一在 service 层，避免多入口各写一份。
    data["signal_file_path"] = normalize_signal_file_path(
        data.get("signal_file_path"))
    # 14:50 提前收盘价（仅 1d）：开关默认 false；时点默认 14:51，限定 14:51–14:55
    # （须晚于 14:50 分钟 bar 闭合、且留出 14:57 硬截止前的取价+报单时间）。
    # 周线/月线不提前，回测忽略。
    data["advance_close_enabled"] = bool(data.get("advance_close_enabled"))
    advance_close_time = str(data.get("advance_close_time") or "14:51").strip()
    try:
        hh, mm = advance_close_time.split(":")
        minutes = int(hh) * 60 + int(mm)
    except (TypeError, ValueError):
        return err(400, "advance_close_time 须为 HH:MM 格式")
    if not (14 * 60 + 51 <= minutes <= 14 * 60 + 55):
        return err(400, "advance_close_time 仅支持 14:51–14:55（14:50 bar 闭合后、14:57 硬截止前）")
    data["advance_close_time"] = advance_close_time
    # 错周期 bar 风控（nullable 三态）：null/缺省=未显式设置（生效＝关闭，纯用户控制）；
    # true/false=会话覆盖，永远优先。
    mismatch = data.get("intraday_mismatched_risk_enabled")
    if mismatch is None:
        data["intraday_mismatched_risk_enabled"] = None
    elif isinstance(mismatch, bool):
        pass
    elif isinstance(mismatch, int) and mismatch in (0, 1):
        data["intraday_mismatched_risk_enabled"] = bool(mismatch)
    else:
        return err(400,
                   "intraday_mismatched_risk_enabled 仅支持 null / true / false")
    # G2：盘前参数会话级覆盖（三态；NULL=跟随全局）
    pre_open_patch, pre_open_error = normalize_pre_open_overrides(data)
    if pre_open_error:
        return err(*pre_open_error)
    data.update(pre_open_patch)
    # 会话级退出模式（与回测四模式同口径）：NULL/缺省 = live；非法值直接 400。
    exit_patch, exit_error = svc.normalize_session_exit_mode(data)
    if exit_error:
        return err(*exit_error)
    data.update(exit_patch)
    # 组合关联预校验：重复/不存在的 portfolio_id 此前会由 FK/唯一约束抛
    # IntegrityError 变成 500，这里统一拦截成 400 并给出具体 id。
    pids = data.get("portfolio_ids") or []
    if not isinstance(pids, list):
        return err(400, "portfolio_ids 必须为数组")
    try:
        pids = [int(p) for p in pids]
    except (TypeError, ValueError):
        return err(400, "portfolio_ids 只能包含整数组合 id")
    if len(set(pids)) != len(pids):
        return err(400, "portfolio_ids 存在重复项")
    if pids:
        existing = {
            row.id for row in
            db.query(PortfolioStrategy.id)
            .filter(PortfolioStrategy.id.in_(pids)).all()
        }
        missing = [str(p) for p in pids if p not in existing]
        if missing:
            return err(400, "组合不存在：%s" % "、".join(missing))
    data["portfolio_ids"] = pids
    # XB-3：外部信号绑定在会话内唯一（同一公式名只允许一条绑定；同公式名挂两个
    # 策略 → 拒绝并提示用别名区分）。无绑定（无 engine=external 公式）时不触发。
    conflict = svc.external_binding_conflict(db, pids)
    if conflict:
        return err(400, conflict)
    try:
        return ok(svc.create_session(db, data, mode))
    except svc.SessionSignalFileConflict as exc:
        # P1-5：预警文件独占冲突 → 409（与编辑路径 update_session 同口径、同文案），
        # 此前漏成 500；其它配置类 ValueError 语义不变。
        return err(409, str(exc))


@router.get("/sessions/{session_id}")
def get_session(session_id: int, db: Session = Depends(get_db)):
    engine = _ENGINES.get(session_id)
    data = svc.get_session(db, session_id, engine)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.put("/sessions/{session_id}")
def update_session(session_id: int, data: dict, db: Session = Depends(get_db)):
    """B1 + A4：编辑会话配置。

    未运行：全部字段立即生效（组合增删同步关联表，不重建会话）；
    运行中：name 立即生效，其余字段入待生效队列，下次启动前应用。
    """
    # XB-3：外部信号绑定唯一性（显式传 portfolio_ids 用新集合，否则按现有组合）
    conflict = svc.external_binding_conflict(
        db, data.get("portfolio_ids"), session_id=session_id)
    if conflict:
        return err(400, conflict)
    ok_flag, result = svc.update_session(db, session_id, data, _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.post("/sessions/{session_id}/sell-scope")
def set_session_sell_scope(session_id: int, data: dict,
                           db: Session = Depends(get_db)):
    """会话级卖出范围开关：存量/外部持仓是否纳入风控代卖。

    - body: ``{"scope": "full"|"platform_only", "reason": "...", "confirm": true}``
    - 切到 ``full``（扩大代卖范围）必须显式 ``confirm=true``（前端弹二次确认）；
    - 运行中立即生效（不重启会话），已提交未成交委托不撤销；
    - 只写会话列，不反向改写全局 ``config.tq_trade.live_sell_scope``。
    """
    scope = str(data.get("scope") or "").strip()
    if scope == "full" and not data.get("confirm"):
        return err(400, "切换为 full 会扩大代卖范围，可能立刻对存量仓产生止损单，"
                        "需显式确认（confirm=true）")
    ok_flag, result = svc.set_session_sell_scope(
        db, session_id, scope,
        reason=str(data.get("reason") or ""),
        caller="api.set_session_sell_scope",
        engines=_ENGINES,
    )
    if not ok_flag:
        payload = result[2] if len(result) > 2 else None
        return err(result[0], result[1], payload)
    return ok(result)


@router.get("/sessions/{session_id}/channel-health")
def session_channel_health(session_id: int, db: Session = Depends(get_db)):
    """B2：主/备通道健康探活（只读；运行中优先读引擎在线态）。"""
    data = svc.session_channel_health(db, session_id, _ENGINES)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.get("/sessions/{session_id}/data-health")
def session_data_health(session_id: int, auto_fill: bool = True,
                        db: Session = Depends(get_db)):
    """F2：数据体检 + 非盘中自动补齐（只读，不改交易语义）。

    逐 code × 策略周期读取本地最新 bar，列出缺失/陈旧清单；非盘中（非交易日或
    <09:15 / >15:10）对缺失项重读一次已落盘数据（平台无法程序化触发通达信下载）。
    """
    data = svc.session_data_health(db, session_id, _ENGINES, auto_fill=auto_fill)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/failover")
def failover_session(session_id: int, data: dict, db: Session = Depends(get_db)):
    """B2：人工确认后切换主备通道（运行中于下次启动生效）。"""
    if not data.get("confirm"):
        return err(400, "切换主备通道需显式确认（confirm=true）")
    ok_flag, result = svc.switch_session_channel(
        db, session_id, data.get("target_engine"), _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/sessions/{session_id}/channel-guard")
def session_channel_guard(session_id: int, db: Session = Depends(get_db)):
    """B3：通道级守护检查清单（只读，不自动拉起终端/重启会话）。"""
    data = svc.session_channel_guard(db, session_id, _ENGINES)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/channel-guard/reconnect")
def reconnect_session_channel(session_id: int, db: Session = Depends(get_db)):
    """B3：一键重新探活（清 30s 缓存强制探一次，离线回人工处置建议）。"""
    ok_flag, result = svc.reconnect_session_channel(db, session_id, _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/sessions/{session_id}/split-remainders")
def session_split_remainders(session_id: int, db: Session = Depends(get_db)):
    """H2：停会话时丢失的拆单剩余量（待人工一键补发）。"""
    items = svc.list_split_remainders(db, session_id)
    if items is None:
        return err(404, "资源不存在")
    return ok({"items": items, "count": len(items)})


@router.post("/sessions/{session_id}/split-remainders/reorder")
def reorder_session_split_remainders(
    session_id: int, data: dict, db: Session = Depends(get_db),
):
    """H2：一键补发拆单剩余量（需运行中引擎 + confirm=true）。"""
    if not data.get("confirm"):
        return err(400, "补发拆单剩余需显式确认（confirm=true）")
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    result, error = svc.reorder_split_remainders(
        db, session_id, eng, data.get("change_ids"))
    if error is not None:
        return err(error[0], error[1])
    return ok(result)


@router.get("/sessions/{session_id}/signals")
def session_signals(
    session_id: int,
    strategy_id: Optional[int] = None,
    stock_code: Optional[str] = None,
    signal_type: Optional[str] = None,
    execution_mode: Optional[str] = None,
    alert_status: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    def _dt(value):
        return datetime.fromisoformat(value) if value else None

    try:
        data = svc.session_signals(
            db, session_id, strategy_id=strategy_id, stock_code=stock_code,
            signal_type=signal_type, execution_mode=execution_mode,
            alert_status=alert_status, start=_dt(start), end=_dt(end),
            limit=limit, offset=offset,
        )
    except ValueError:
        return err(400, "start/end 必须为 ISO 时间")
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


async def _start_session_impl(session_id: int, data: dict, db: Session):
    """启动会话的核心实现（HTTP 路由与开机自启共用）。

    返回 (ok_flag, payload)：ok=True 时 payload 为启动结果 dict；ok=False 时
    payload 为 ``(status, message[, extra])`` 错误元组。
    """
    ack_keyboard_risk = bool(data.get("ack_keyboard_risk"))
    # P1-5：预警文件独占的二次确认（与创建/编辑同一请求字段）；启动时占用方已确定，
    # 未带该确认即 409。缺省 False = 既有行为（不共享）。
    allow_shared_signal_file = bool(data.get("allow_shared_signal_file"))
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if not session:
        return False, (404, "资源不存在")
    # C1（终审）：整段「幂等检查 → threadpool 启动（秒级）→ 注册」持 _START_LOCK
    # 串行——并发的第二个 start 会等锁，进锁后见注册表已有引擎 → 幂等返回 running；
    # 不同 session 的并发 start 也被串行化，B6 资源互斥（M1 多会话并行：THS 通道
    # 键鼠独占，其余通道可并行）在锁内判定不再有竞态窗口。
    async with _START_LOCK:
        # 幂等：已在跑直接返回（service 检测 session_id in _ENGINES）
        if session_id in _ENGINES:
            return True, {"id": session.id, "status": "running"}

        # I-6（audit）：同步重活（建引擎 / heartbeat 通道探测 / preflight / recover 重放）
        # 经线程池执行——事件循环不被阻塞（TQ/桥探测失败要等超时，秒级冻结会拖垮 SSE）。
        # 先取齐纯值，避免 worker 线程访问 loop 线程加载的 ORM 实例属性。
        mode = session.mode
        engine = None
        try:
            engine, _session, error = await run_in_threadpool(
                lambda: svc.start_session(
                    db, session_id, _ENGINES, mode,
                    db_session_factory=SessionLocal,
                    dispatcher_cls=None,
                    ack_keyboard_risk=ack_keyboard_risk,
                    hold_until_registered=True,
                    allow_shared_signal_file=allow_shared_signal_file,
                ),
            )
            if error is not None:
                # 结构化 409：data.rule ∈ trade_mutex/engine_exclusive/account_exclusive/
                # keyboard_exclusive/signal_file_exclusive，data.occupied_by 指认占用方，
                # 供前端引导。
                if len(error) >= 3:
                    return False, (error[0], error[1], error[2])
                return False, (error[0], error[1])
            if engine is None:
                # 幂等路径（service 在锁内再查一次注册表，理论上上方已拦，兜底）
                return True, {"id": session.id, "status": "running"}

            # 起 asyncio 循环任务（async 端点内直接在 FastAPI 事件循环建任务）
            asyncio.create_task(engine.start())
            # 注册先于 commit，闭合 B6 窗口（与重构前顺序一致）；注册仍在 _START_LOCK
            # 临界区内，check-then-act 窗口已闭合（C1）。
            _ENGINES[session_id] = engine
            # 统一处理 running/started_at/清空上一轮 stopped_at + 启动序号留痕
            svc.mark_session_started(session)
            db.commit()
            # 内置分钟下载：会话已注册进 ENGINES 且 DB 已 running，才允许起下载
            # daemon（开关默认开启，但只在实盘会话运行期间真正联网下载）。
            svc.maybe_start_minute_download(session_id, engine)
            return True, {
                "id": session.id,
                "status": "running",
                "account_key": getattr(session, "account_key", None),
                "account_key_source": getattr(session, "account_key_source", None),
                "warnings": list(getattr(engine, "start_warnings", []) or []),
            }
        finally:
            # 交易互斥占位必须等「注册 + status=running 落库」之后才释放：这段窗口
            # 里缠论实盘若通过，就会与本会话同时占桌面下单（2026-11-30）。
            svc.release_start_guard(engine)


@router.post("/sessions/{session_id}/start")
async def start_session(session_id: int, data: Optional[dict] = None,
                        db: Session = Depends(get_db)):
    ok_flag, payload = await _start_session_impl(session_id, data or {}, db)
    if not ok_flag:
        return err(*payload)
    return ok(payload)


#: 开机自启前等待秒数：让 lifespan 后续调度/端口就绪后再拉起引擎（可用参数覆盖）。
LIVE_AUTOSTART_DELAY_SECONDS = 5.0

#: 自启等待交易客户端就绪（2026-11-26 事故：后台/会话 08:20 起、通达信 08:53 才起，
#: 会话缓存了旧账户句柄，09:15 竞价下单报「账户句柄不存在」）。
#: 就绪判据复用通道探针（tdx/ths = 客户端窗口存在；goldminer/iquant = 桥 /ping）；
#: 超时后 fail-open 仍启动（通道离线时引擎不下单，客户端就绪后由心跳自动恢复），
#: 只留 WARNING 便于追查。``TQ_LIVE_AUTOSTART_READY_TIMEOUT=0`` 可关闭等待。
LIVE_AUTOSTART_READY_TIMEOUT_SECONDS = 1800.0
LIVE_AUTOSTART_READY_POLL_SECONDS = 10.0


def _autostart_ready_timeout() -> float:
    raw = os.environ.get("TQ_LIVE_AUTOSTART_READY_TIMEOUT")
    if raw is None or not str(raw).strip():
        return LIVE_AUTOSTART_READY_TIMEOUT_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("TQ_LIVE_AUTOSTART_READY_TIMEOUT=%r 非法，用默认 %.0fs",
                       raw, LIVE_AUTOSTART_READY_TIMEOUT_SECONDS)
        return LIVE_AUTOSTART_READY_TIMEOUT_SECONDS


async def _wait_client_ready(session_id: int, name: str, engine_key: str,
                             timeout: Optional[float] = None) -> bool:
    """等交易客户端就绪；True=就绪/无法探活/等待被关闭，False=超时未就绪。

    只做只读探活（窗口/桥 ping），不启动客户端、不碰 TQ 交易接口。
    """
    limit = _autostart_ready_timeout() if timeout is None else timeout
    if limit <= 0:
        return True
    deadline = time.monotonic() + limit
    warned = False
    while True:
        try:
            online, _stale, note = await run_in_threadpool(
                svc._force_channel_probe, engine_key)
        except Exception:  # noqa: BLE001 — 探活异常不阻断自启（fail-open）
            logger.warning("开机自启：会话 #%s「%s」通道探活异常，按就绪处理",
                           session_id, name, exc_info=True)
            return True
        if online is None:
            # 未知/不支持的通道：无法判定就绪，直接放行（保持原行为）
            return True
        if online:
            if warned:
                logger.warning("开机自启：交易客户端已就绪（%s），继续启动会话 #%s「%s」",
                               note or engine_key, session_id, name)
            return True
        if time.monotonic() >= deadline:
            logger.warning(
                "开机自启：等待交易客户端超时（%.0fs，%s 仍离线），仍启动会话 #%s「%s」；"
                "通道离线期间引擎不下单，客户端就绪后由心跳自动恢复",
                limit, engine_key, session_id, name)
            return False
        if not warned:
            logger.warning(
                "开机自启：交易客户端尚未就绪（%s），等待中（最多 %.0fs）……",
                note or engine_key, limit)
            warned = True
        await asyncio.sleep(LIVE_AUTOSTART_READY_POLL_SECONDS)


async def autostart_live_sessions(delay: Optional[float] = None) -> int:
    """后端启动后自动拉起勾选「随系统一起启动」的会话（默认关闭语义）。

    - 只处理 ``live_sessions.autostart=1`` 的会话；未勾选仍由用户到实盘栏目手动启动；
    - 每个会话启动前先等其交易客户端就绪（见 ``_wait_client_ready``），避免
      「会话先起、客户端后起」导致缓存账户句柄在客户端重启后失效；
    - 串行逐个启动：引擎/账户/键鼠互斥由 ``svc.start_session`` 判定，单个失败只记
      日志并继续下一个，绝不阻断其它会话或主服务；
    - ``TQ_LIVE_AUTOSTART_DISABLED=1`` 可整体关闭（测试进程避免误拉起真实会话）；
    - 返回本次成功拉起的会话数。
    """
    if os.environ.get("TQ_LIVE_AUTOSTART_DISABLED") == "1":
        logger.info("开机自启已禁用（TQ_LIVE_AUTOSTART_DISABLED=1）")
        return 0
    wait = LIVE_AUTOSTART_DELAY_SECONDS if delay is None else delay
    if wait > 0:
        await asyncio.sleep(wait)
    try:
        with SessionLocal() as db:
            targets = [
                (row.id, row.name, svc.session_engine(row))
                for row in db.query(LiveSession)
                .filter(LiveSession.autostart.is_(True))
                .order_by(LiveSession.id)
                .all()
            ]
    except Exception:  # noqa: BLE001 — 读库失败只告警，不得影响主服务
        logger.exception("开机自启：读取待启动会话失败（已忽略）")
        return 0
    if not targets:
        return 0
    started = 0
    for session_id, name, engine_key in targets:
        try:
            await _wait_client_ready(session_id, name, engine_key)
            with SessionLocal() as db:
                ok_flag, payload = await _start_session_impl(session_id, {}, db)
        except Exception:  # noqa: BLE001 — 单个会话异常不得影响其它会话/主服务
            logger.exception("开机自启：实盘会话 #%s「%s」启动异常", session_id, name)
            continue
        if ok_flag:
            started += 1
            logger.warning(
                "开机自启：实盘会话 #%s「%s」已自动启动（如需停用请取消该会话的"
                "「随系统一起启动」勾选）", session_id, name)
        else:
            logger.warning(
                "开机自启：实盘会话 #%s「%s」启动失败（%s: %s），需人工处理",
                session_id, name, payload[0],
                payload[1] if len(payload) > 1 else "")
    return started


_STOP_AUDIT_OPERATOR = "无鉴权，无法识别操作者"
_STOP_AUDIT_FILENAME = "stop_audit.jsonl"
_STOP_AUDIT_LOCK = threading.Lock()


def _stop_audit_path() -> Path:
    """审计文件：与 core.log/access.log 同目录（开发态仓库 logs/，打包态可写根 logs/）。"""
    from core.logging_config import _log_dir
    return _log_dir() / _STOP_AUDIT_FILENAME


def _write_stop_audit(request: Request, session_id: int,
                      session_name: Optional[str], status_before: Optional[str],
                      status_after: Optional[str], result: str,
                      reason: str) -> None:
    """POST /stop 的结构化审计留痕（JSONL，一行一次请求；2026-11-20）。

    系统无鉴权：``operator`` 固定记录「无鉴权，无法识别操作者」，不伪造身份。
    写文件失败只告警，绝不影响停止本身（审计不得改变交易结果）。
    查询：``GET /api/live/sessions/{id}/stop-audits`` 或直接看 ``logs/stop_audit.jsonl``。
    """
    client = getattr(request, "client", None)
    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "event": "live_session_stop_request",
        "session_id": session_id,
        "session_name": session_name,
        "source_ip": getattr(client, "host", None),
        "source_port": getattr(client, "port", None),
        "operator": _STOP_AUDIT_OPERATOR,
        "result": result,
        "reason": reason,
        "status_before": status_before,
        "status_after": status_after,
        "process": runtime.process_tag(),
    }
    line = json.dumps(record, ensure_ascii=False)
    try:
        path = _stop_audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _STOP_AUDIT_LOCK:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        # 同一条记录也进 core.log（WARNING），便于与状态变更行按时间对齐排查
        logger.warning("stop 审计：%s", line)
    except Exception:  # noqa: BLE001 — 留痕失败不得影响停止
        logger.exception("stop 审计写入失败（session %s）", session_id)


@router.post("/sessions/{session_id}/stop")
async def stop_session(session_id: int, request: Request,
                       db: Session = Depends(get_db)):
    """停止会话。幂等：已停止的会话重复调用仍返回 200（此前返回 404）。

    与 start 共用 _START_LOCK：start 的建引擎/心跳在 threadpool 里是秒级的，
    若不排队，stop 会在「引擎尚未注册、DB 仍是 stopped」的窗口里直接返回 ok，
    随后 start 完成注册并把引擎跑起来——用户的停止被静默丢弃。
    """
    async with _START_LOCK:
        session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
        if not session:
            _write_stop_audit(
                request, session_id, None, None, None,
                "failed", "会话不存在")
            return err(404, "资源不存在")
        if session_id not in _ENGINES and session.status not in ("running", "stopping"):
            _write_stop_audit(
                request, session_id, session.name,
                session.status, session.status,
                "success", "已停止且本进程无引擎，幂等返回")
            logger.info(
                "stop 请求：会话 %s 已是 %s 且本进程无引擎，按幂等成功返回（%s）",
                session_id, session.status, runtime.process_tag())
            return ok({"id": session_id, "status": "stopped"})
        prev_status = session.status
        try:
            engine = svc.stop_session(db, session_id, _ENGINES)
        except Exception as exc:  # noqa: BLE001 — 先留痕再抛给上层
            _write_stop_audit(
                request, session_id, session.name, prev_status, None,
                "failed", "停止处理异常：%s" % exc)
            raise
        if engine is None:
            # 关键诊断：本进程没有该会话的引擎却仍把 DB 置 stopped——若另一进程
            # 持有引擎，它会继续写快照/可能继续交易（2026-11-18 实证形态）。
            reason = "本进程注册表未找到引擎（另一进程可能持有），仅置 DB stopped"
            logger.warning(
                "stop 请求：本进程注册表未找到会话 %s 的引擎（%s，"
                "registry_sessions=%s，db_status_before=%s）——仍置 stopped；"
                "若另一后端进程持有该引擎，快照/循环不会随之停止",
                session_id, runtime.process_tag(), sorted(_ENGINES),
                prev_status)
        else:
            reason = "本进程注册表命中引擎，已置 stopping 并调度收敛"
            logger.info(
                "stop 请求：本进程注册表命中会话 %s 的引擎（%s，"
                "db_status_before=%s），置 _running=False 并调度收敛",
                session_id, runtime.process_tag(), prev_status)
        _write_stop_audit(
            request, session_id, session.name, prev_status, session.status,
            "success", reason)
        # 先同步置 _running=False，缩小「已置 stopped 但旧循环仍在轮询」的窗口，
        # 避免用户立刻 start 后新旧引擎并存各下一笔委托。
        if engine is not None:
            if hasattr(engine, "_running"):
                engine._running = False
            # I-5：同步置拒单闸——在途 tick 的 _handle_bar 入口即刻不再发新单
            # （不等 engine.stop() 协程被调度）。
            if hasattr(engine, "_stop_requested"):
                engine._stop_requested = True
            # stopping 中间态（2026-11-16）：引擎 stop() 收敛（含异常）后才置
            # stopped 并释放 C1/C2 占用；期间另有会话启动会被 409 拦。
            task = asyncio.create_task(_stop_and_finalize(engine, session_id))
            _STOP_TASKS.add(task)
            task.add_done_callback(_STOP_TASKS.discard)
        return ok({"id": session_id, "status": session.status})


@router.get("/sessions/{session_id}/stop-audits")
def list_stop_audits(session_id: int, limit: int = 50):
    """查询该会话的 stop 请求留痕（读 ``logs/stop_audit.jsonl``，最新在前）。

    系统无鉴权，``operator`` 恒为「无鉴权，无法识别操作者」。这也是留痕的查询
    入口，等价于直接查看 ``logs/stop_audit.jsonl``（一行一条 JSON）。
    """
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 50
    path = _stop_audit_path()
    if not path.exists():
        return ok({"items": [], "path": str(path)})
    try:
        with _STOP_AUDIT_LOCK:
            lines = path.read_text(encoding="utf-8").splitlines()
        items = []
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("session_id") == session_id:
                items.append(row)
                if len(items) >= limit:
                    break
        return ok({"items": items, "path": str(path)})
    except Exception:  # noqa: BLE001 — 读审计失败按 500 语义返回，不影响其它接口
        logger.exception("stop 审计读取失败（session %s）", session_id)
        return err(500, "审计读取失败")


@router.post("/sessions/{session_id}/portfolios/{portfolio_id}/recover")
def recover_breaker(session_id: int, portfolio_id: int,
                    data: Optional[dict] = None,
                    db: Session = Depends(get_db)):
    """D5：手动恢复熔断；body 可带 reason，已转手动恢复需 confirm=true。"""
    payload = data or {}
    ok_flag, message = svc.recover_breaker(
        db, session_id, portfolio_id, _ENGINES,
        reason=payload.get("reason"),
        confirm=bool(payload.get("confirm")),
    )
    if not ok_flag:
        code = 400 if message and "二次确认" in message else 404
        return err(code, message)
    return ok({"portfolio_id": portfolio_id, "status": "active",
               "circuit_breaker_count": 0, "reason": payload.get("reason")})


@router.get("/account-preview")
def account_preview(engine: Optional[str] = None, mode: Optional[str] = None,
                    db: Session = Depends(get_db)):
    """资金基准预览（A7）：按引擎探测真实账户资产（只读，不下单、不改账）。

    返回 {engine, mode, total_asset, available, captured_at}；实时探测失败回退
    最近账户快照。``mode`` 缺省时按该引擎最近会话的实际 mode（A6），避免
    live/simulation 指向不同桥地址时预览到错账户。
    """
    if mode is not None and mode not in ("simulation", "live"):
        return err(400, "mode 非法，仅支持 simulation(仿真) / live(实盘)")
    data, error = svc.account_preview_by_engine(
        db, engine or svc.default_engine(), mode=mode)
    if error is not None:
        return err(error[0], error[1])
    return ok(data)


@router.get("/sessions/{session_id}/account-risk")
def get_account_risk(session_id: int, db: Session = Depends(get_db)):
    """D1/D2：账户级聚合风控状态（未运行会话返回库内配置 + halted=false）。"""
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return err(404, "资源不存在")
    data = svc.account_risk_status(session_id, _ENGINES.get(session_id))
    if data is None:
        # 未运行会话：账户级熔断/触发/峰值都在内存态里，库内只有配置。
        # 字段补全（2026-12-24）——此前缺 triggers/peak_value/熔断日等，
        # 前端表格恒显示空白，无法区分「未触发」与「没读到」。
        data = {
            "enabled": bool(session.account_risk_enabled),
            "max_drawdown": (float(session.account_max_drawdown)
                             if session.account_max_drawdown is not None else None),
            "daily_loss_limit": (float(session.account_daily_loss_limit)
                                 if session.account_daily_loss_limit is not None
                                 else None),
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
    else:
        data["running"] = True
    return ok(data)


@router.put("/sessions/{session_id}/account-risk")
def put_account_risk(session_id: int, data: Optional[dict] = None,
                     db: Session = Depends(get_db)):
    """D1/D2：配置账户级开关与阈值（运行中即时生效于后续 bar 判定）。"""
    ok_flag, result = svc.update_account_risk(
        db, session_id, data or {}, _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.post("/sessions/{session_id}/account-risk/recover")
def recover_account_risk(session_id: int, data: Optional[dict] = None,
                         db: Session = Depends(get_db)):
    """D1：人工恢复账户级熔断（记原因；运行中同步内存态）。"""
    ok_flag, result = svc.recover_account_risk(
        db, session_id, (data or {}).get("reason"), _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/sessions/{session_id}/portfolio-daily")
def portfolio_daily(session_id: int, days: int = 30,
                    db: Session = Depends(get_db)):
    """A3：组合资金日序列（日终 14:30 落库；按日倒序）。"""
    rows = svc.list_portfolio_daily(db, session_id, days)
    if rows is None:
        return err(404, "资源不存在")
    return ok(rows)


@router.get("/sessions/{session_id}/advance-close-shadow")
def advance_close_shadow(session_id: int, days: int = 20,
                         db: Session = Depends(get_db)):
    """14:50 提前轮「影子对照」只读聚合（当日 + 历史按日；纯记录，零交易影响）。

    数据源只有 ``live_advance_close_pairs``（开关 ``live.advance_close_shadow_record``，
    默认开）。开关关闭/表为空/未开启提前轮 → ``days`` 为空，前端隐藏该块。
    """
    return ok(svc.advance_close_shadow_report(db, session_id, days))


@router.get("/sessions/{session_id}/gate-snapshots")
def gate_snapshots(session_id: int, days: int = 30,
                   db: Session = Depends(get_db)):
    """E2：每日市场门控快照（每组合每日一条；按日倒序）。"""
    rows = svc.list_gate_snapshots(db, session_id, days)
    if rows is None:
        return err(404, "资源不存在")
    return ok(rows)


@router.get("/sessions/{session_id}/pending-changes")
def list_pending_changes(session_id: int, db: Session = Depends(get_db)):
    """D3：风控参数待生效队列（运行中变更在此排队，下次启动生效）。"""
    rows = svc.list_pending_changes(db, session_id)
    if rows is None:
        return err(404, "资源不存在")
    return ok(rows)


@router.post("/sessions/{session_id}/pending-changes")
def create_pending_change(session_id: int, data: Optional[dict] = None,
                          db: Session = Depends(get_db)):
    """D3：提交一条风控参数变更（运行中→入队；未运行→立即生效并留审计）。"""
    ok_flag, result = svc.enqueue_pending_change(
        db, session_id, data or {}, _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.delete("/sessions/{session_id}/pending-changes/{change_id}")
def delete_pending_change(session_id: int, change_id: int,
                          db: Session = Depends(get_db)):
    """D3：放弃一条 pending 变更（不改参数，保留审计）。"""
    ok_flag, result = svc.discard_pending_change(
        db, session_id, change_id, _ENGINES)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/emergency")
def get_emergency(db: Session = Depends(get_db)):
    """M2：全局应急开关状态（缺失 = 关闭）。"""
    return ok(svc.get_emergency(db))


@router.post("/emergency/pause-all")
def pause_all(data: Optional[dict] = None, db: Session = Depends(get_db)):
    """M2：一键暂停全部（停新开仓；SELL/风控/回填照常）。"""
    payload = data or {}
    return ok(svc.set_global_halt(
        db, True, payload.get("reason"), payload.get("operator"), _ENGINES))


@router.post("/emergency/resume-all")
def resume_all(data: Optional[dict] = None, db: Session = Depends(get_db)):
    """M2：解除全局暂停（恢复新开仓）。"""
    payload = data or {}
    return ok(svc.set_global_halt(
        db, False, payload.get("reason"), payload.get("operator"), _ENGINES))


@router.post("/emergency/liquidate-all")
def liquidate_all(data: Optional[dict] = None, db: Session = Depends(get_db)):
    """M2 高危：一键全平，需 body `confirm="LIQUIDATE"`；走既有提交闸门链。

    `operator` 可选，写入 live_decision_events 审计；缺省记「无鉴权，无法识别操作者」。
    `dry_run=true` 只算不报单（返回三态结构，零副作用），口令校验同样必填。
    `session_ids` 可选会话 ID 数组：指定时只向勾选的在线交易引擎推送，服务端复核
    运行态与在线心跳；缺省保持「全部运行中会话」语义。
    """
    payload = data or {}
    ok_flag, result = svc.liquidate_all(
        db, payload.get("confirm"), payload.get("reason"), _ENGINES,
        payload.get("operator"), bool(payload.get("dry_run")),
        payload.get("clear_mode") or "rules",
        auction=bool(payload.get("auction")),
        session_ids=payload.get("session_ids"))
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/sessions/{session_id}/clear-halt")
def session_clear_halt(session_id: int):
    """G1：查询一键清仓联动停买状态（停信号源 + 停 BUY，需手动解除）。"""
    return ok(svc.get_clear_halt(session_id, _ENGINES))


@router.post("/sessions/{session_id}/clear-halt/resume")
def resume_session_clear_halt(session_id: int, data: Optional[dict] = None):
    """G1：解除一键清仓联动停买，恢复外部信号源与买入。"""
    ok_flag, result = svc.resume_clear_halt(
        session_id, _ENGINES, (data or {}).get("reason"))
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/sessions/{session_id}/params-drift")
def session_params_drift(session_id: int, db: Session = Depends(get_db)):
    """H2 参数漂移（A7）：返回当前参数与回测快照的差异。

    绑定单条回测记录时比对全部组合级字段；只绑运行组 / 拼盘时用其
    ``params_snapshot`` / 成员记录快照做退出模式（exit_mode/time_stop_bars）比对。
    未绑定任何回测返回 ``{backtest_record_id: null, checked: false, drifted: false}``；
    比对失败（记录/快照缺失）返回 checked=false + reason，不报错。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return err(404, "资源不存在")
    data = svc.compute_params_drift(db, session)
    if data is None:
        return ok({
            "backtest_record_id": None, "checked": False, "drifted": False,
            "fields": [], "block_enabled": svc.params_drift_block_enabled(),
        })
    return ok(data)


@router.get("/sessions/{session_id}/theory-vs-live")
def session_theory_vs_live(
    session_id: int, portfolio_id: Optional[int] = None,
    start: Optional[str] = None, end: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """N2/K7 理论 vs 实际：绑定回测记录的净值/回撤/成交 vs 实盘。

    实盘侧来自 ``live_portfolio_daily`` / ``live_trades`` / ``live_orders``；
    未绑定回测记录时 bound=False，仍返回实际侧（实盘页可常驻展示）。
    F4：会话绑定拼盘/运行组时按成员对比，额外返回 ``pairing.members``。
    """
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    if session is None:
        return err(404, "资源不存在")
    parsed = {}
    for name, value in (("start", start), ("end", end)):
        if not value:
            parsed[name] = None
            continue
        try:
            parsed[name] = date.fromisoformat(value)
        except ValueError:
            return err(400, f"{name} 日期格式须为 YYYY-MM-DD")
    if parsed["start"] and parsed["end"] and parsed["start"] > parsed["end"]:
        return err(400, "开始日期不能晚于结束日期")
    return ok(svc.compute_theory_vs_live(
        db, session, portfolio_id=portfolio_id,
        start_date=parsed["start"], end_date=parsed["end"],
    ))


@router.post("/sessions/{session_id}/portfolios/{portfolio_id}/reset-baseline")
def reset_baseline(session_id: int, portfolio_id: int,
                   data: Optional[dict] = None,
                   db: Session = Depends(get_db)):
    """收盘后重置资金基准（按组合）+ 成套重锚风控锚点（A1d）。

    - 基准 = 真实账户总资产口径，只缩不放：> 真实总资产 → 400。
    - 盘中（09:15–11:30 / 13:00–15:00）禁用 → 403。
    - 不清零熔断累计次数、不解锁手动恢复、不写 live_cash_flows。
    - ``preserve_peak=true``：峰值取 max(旧峰值, 当前净值)，用于盘后对账重锚（方案 B）。
    - ``recalc_deferred=true``（默认 false）：把存量 BUY+OPEN/ADD 顺延买单按
      「新份额/旧份额」等比重算（卖出单不动）；默认只打版本留痕、不改数量。
    """
    data = data or {}
    value = data.get("value")
    if value is None:
        value = data.get("baseline_value")
    ok_flag, error = svc.reset_baseline(
        db, session_id, portfolio_id, value,
        engines=_ENGINES, note=data.get("note"),
        preserve_peak=bool(data.get("preserve_peak")),
        recalc_deferred=bool(data.get("recalc_deferred")),
    )
    if not ok_flag:
        return err(error[0], error[1])
    session = db.query(LiveSession).filter(LiveSession.id == session_id).first()
    return ok({
        "session_id": session_id,
        "portfolio_id": portfolio_id,
        "baseline_value": (
            float(session.baseline_value)
            if session is not None and session.baseline_value is not None else None),
        "baseline_version": int(session.baseline_version or 0) if session else 0,
        "status": "reset",
    })


@router.get("/sessions/{session_id}/capital-baseline")
def get_capital_baseline(session_id: int, probe: bool = False,
                         db: Session = Depends(get_db)):
    """资金基准来源与生效值（2026-12-01：回落不再静默）。

    - ``source=live_capital``：填写值生效（min(填写值, 真实总资产)）；
    - ``source=initial_capital``：未设置 → 回落各组合 initial_capital，
      ``fallback=true``（前端红字提示 + 引擎每日一条 decision 事件）。
    - ``probe=true``：实时探测通道账户资产（只读、不下单），取不到回退快照。
    - ``suggested_value`` = 柜台**总资产**（不是可用现金），供「按柜台总资产重置」用。
    """
    data = svc.capital_baseline_status(db, session_id, probe=probe)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/capital-baseline/reset-from-account")
def reset_capital_baseline_from_account(session_id: int,
                                        data: Optional[dict] = None,
                                        db: Session = Depends(get_db)):
    """按柜台总资产重置整会话资金基准（人工确认后）。

    - body: ``{confirm: true, value?: number, note?: string, preserve_peak?: bool,
      recalc_deferred?: bool}``
    - 未给 value → 取柜台总资产（快照优先，无快照时实时探测一次）；
      给了 value → 仍只缩不放（> 柜台总资产 400）。
    - 基准取**总资产**（可用现金 + 持仓市值），不是可用现金。
    - 递增 baseline_version（一次操作只 +1）+ 重捕接缝；默认**不重算存量顺延单**，
      响应回显新基准与生效时间，并提示顺延单需放弃或重跑。
    - ``recalc_deferred=true``：把存量 BUY+OPEN/ADD 顺延买单按新份额等比重算，
      响应 ``recalc_deferred`` 回显是否启用（卖出单不受影响）。
    """
    data = data or {}
    if not data.get("confirm"):
        return err(400, "重置资金基准会改变后续仓位计算，需显式确认（confirm=true）")
    ok_flag, result = svc.reset_baseline_from_account(
        db, session_id, data.get("value"),
        engines=_ENGINES,
        note=data.get("note") or "reset-from-account",
        preserve_peak=bool(data.get("preserve_peak")),
        recalc_deferred=bool(data.get("recalc_deferred")),
    )
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.get("/channel")
def channel_info(engine: Optional[str] = None, db: Session = Depends(get_db)):
    """交易引擎清单 + 当前生效通道与在线状态。

    engine（可选，session.engine）决定 active/label；不传沿用旧默认（ths_ui.enabled → 同花顺）。
    该通道最近会话的 mode 透传给探活：iquant live 模式探 8791 实盘桥而非 8790。
    """
    mode = None
    if engine:
        q = db.query(LiveSession).filter(LiveSession.engine == engine)
        latest = (q.filter(LiveSession.status == "running")
                  .order_by(LiveSession.id.desc()).first())
        if latest is None:
            latest = q.order_by(LiveSession.id.desc()).first()
        if latest is not None:
            mode = getattr(latest, "mode", None)
    if str(mode or "").strip().lower() == "live":
        return ok(svc.channel_status(engine_key=engine, mode=mode))
    return ok(svc.channel_status(engine_key=engine))


@router.post("/channel/test")
def channel_test(data: Optional[dict] = None):
    """只读连通性探测：读一次持仓 / ping 一次。不产生下单。"""
    data = data or {}
    channel = data.get("channel") or "ths_ui"
    if channel not in ("ths_ui", "iquant_bridge", "tdx_tq", "goldminer_bridge"):
        return err(400, "channel 非法，仅支持 goldminer_bridge / iquant_bridge / ths_ui / tdx_tq")
    return ok(svc.test_channel(channel, data.get("mode") or "simulation"))


@router.get("/sessions/{session_id}/bridge-status")
def bridge_status(session_id: int, db: Session = Depends(get_db)):
    """桥在线状态（§11 切片5 并入；2026-11-30 补心跳/失败原因，且不再阻塞）。

    运行中会话直接读引擎内存态（``_bridge_online`` 由主循环每轮写入），**不查库、
    不发探针**——此前先查库再兜底 ``heartbeat()``，SQLite 写锁竞争 + TQ 通道忙时
    实测 30s 后 500。未运行会话才查库取 status。
    """
    engine = _ENGINES.get(session_id)
    if engine is not None:
        return ok(svc.bridge_status(session_id, "running", engine))
    try:
        session = (db.query(LiveSession)
                   .filter(LiveSession.id == session_id).first())
    except OperationalError:
        # 库忙时不再 500：把状态当作未知返回，页面显示「读取失败，稍后重试」
        db.rollback()
        return ok({
            "online": None, "status": "unknown", "engine": None,
            "last_heartbeat_at": None, "last_failure_at": None,
            "last_error": "数据库忙，状态未知",
            "offline_since": None,
        })
    if not session:
        return err(404, "资源不存在")
    return ok(svc.bridge_status(session_id, session.status, None))


# ---- B4b: 历史查询端点（orders / trades / positions）----

@router.get("/sessions/{session_id}/orders")
def session_orders(session_id: int, status: Optional[str] = None, db: Session = Depends(get_db)):
    """B4b：委托历史。可选 ?status= 过滤（submitted/filled/partial/rejected/canceled）。"""
    rows = svc.session_orders(db, session_id, status)
    if rows is None:
        return err(404, "资源不存在")
    return ok(rows)


@router.get("/sessions/{session_id}/trades")
def session_trades(
    session_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """B4b：成交历史，按 trade_time 倒序。

    可选 ?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD（Asia/Shanghai 自然日，闭区间）；
    缺省不过滤，返回与旧版一致的全量列表（向后兼容，未删任何成交记录）。
    """
    try:
        start = date.fromisoformat(start_date) if start_date else None
        end = date.fromisoformat(end_date) if end_date else None
    except ValueError:
        return err(400, "start_date/end_date 需为 YYYY-MM-DD")
    rows = svc.session_trades(db, session_id, start, end)
    if rows is None:
        return err(404, "资源不存在")
    return ok(rows)


@router.get("/sessions/{session_id}/positions")
def session_positions(session_id: int, db: Session = Depends(get_db)):
    """B4b：持仓分级。运行中读引擎内存态虚拟持仓（含未落库当日变动，source=strategy）
    + dispatcher 真实持仓差集（账户原有持仓，source=external，60s TTL 缓存）；
    停止后从 live_trades 重放聚合（与 recover 同口径：BUY 加、SELL 减，均价加权）。"""
    rows = svc.session_positions(db, session_id, _ENGINES.get(session_id))
    if rows is None:
        return err(404, "资源不存在")
    return ok(rows)


@router.get("/sessions/{session_id}/counter-position-sync")
def get_counter_position_sync(session_id: int):
    """投资平台 ↔ 交易引擎柜台持仓对照状态（三引擎同逻辑，仅运行中在线引擎执行）。"""
    return ok(svc.counter_position_sync_state(session_id, _ENGINES.get(session_id)))


@router.post("/sessions/{session_id}/counter-position-sync")
def post_counter_position_sync(session_id: int, db: Session = Depends(get_db)):
    """立即强制拉一次柜台真实持仓（含真实数量/可卖/成本价）并对照镜面覆盖。"""
    return ok(svc.force_counter_position_sync(session_id, db, _ENGINES.get(session_id)))


@router.get("/sessions/{session_id}/cash-flows")
def session_cash_flows(
    session_id: int,
    portfolio_id: Optional[int] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
):
    """外部现金流台账（入金/出金/分红/其他）+ 各组合累计净流入（③）。

    虚拟现金随台账增减，但净值/收益率/回撤按「总市值 − 累计净流入」计算，
    与回测（无外部现金流）口径一致。
    """
    data = svc.list_cash_flows(db, session_id, portfolio_id=portfolio_id, limit=limit)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/cash-flows")
def create_cash_flow(session_id: int, data: dict, db: Session = Depends(get_db)):
    """登记一笔外部现金流（③）。运行中会话立即计入虚拟账本，停止时下次启动重放。

    body: portfolio_id / flow_type(deposit|withdraw|dividend|other) / amount /
          flow_date(可选 YYYY-MM-DD，默认今天) / note(可选)。
    deposit/dividend/withdraw 传正数即可（符号由类型决定）；other 按符号判方向。
    """
    raw_pid = data.get("portfolio_id", data.get("portfolio_strategy_id"))
    try:
        portfolio_id = int(raw_pid)
    except (TypeError, ValueError):
        return err(400, "portfolio_id 必填且为整数")
    row, error = svc.record_cash_flow(
        db, session_id, portfolio_id,
        str(data.get("flow_type") or ""),
        data.get("amount"),
        flow_date=data.get("flow_date"),
        note=data.get("note"),
        engine=_ENGINES.get(session_id),
        allow_backfill=bool(data.get("allow_backfill")),
    )
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(400, error)
    return ok(row)


# ---------------------------------------------------------------------------
# M1 半自动审批队列 + I1 人工补单/平仓/改账（2026-11-18）
# 默认关闭：approval 入队只在 execution_mode=manual 时发生，其它模式这些端点
# 要么返回 409（未运行/非 manual），要么不改变任何既有语义。
# ---------------------------------------------------------------------------


def _running_engine(session_id: int):
    """取运行中的引擎；返回 (engine, error_response)。"""
    eng = _ENGINES.get(session_id)
    if eng is None:
        return None, err(409, "会话未运行：该操作需要运行中的引擎")
    return eng, None


@router.get("/sessions/{session_id}/approvals")
def session_approvals(session_id: int):
    """待批 + 已决策审批单（M1）。非 manual 会话返回空列表。"""
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    return ok({
        "manual_mode": bool(eng._is_manual_mode()),
        "approvals": eng.list_approvals(),
    })


@router.post("/sessions/{session_id}/approvals/{approval_id}/approve")
def approve_session_approval(session_id: int, approval_id: int):
    """批准一条审批单：以「当下」重走完整闸门链（资金/T+1/涨跌停/在途全生效）。"""
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    try:
        return ok(eng.approve_approval(approval_id))
    except ValueError as exc:
        return err(404 if "不存在" in str(exc) else 409, str(exc))


@router.post("/sessions/{session_id}/approvals/{approval_id}/reject")
def reject_session_approval(session_id: int, approval_id: int,
                            data: Optional[dict] = None):
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    reason = (data or {}).get("reason")
    try:
        return ok(eng.reject_approval(approval_id, reason))
    except ValueError as exc:
        return err(404 if "不存在" in str(exc) else 409, str(exc))


# ---- G1：待放行顺延委托（工作台人工放行/放弃，全部写审计）----

@router.get("/sessions/{session_id}/deferred-orders")
def session_deferred_orders(session_id: int, db: Session = Depends(get_db)):
    """待放行的顺延委托。运行中走引擎（含 in_memory 标记），停止态回退 DB。"""
    eng = _ENGINES.get(session_id)
    if eng is not None:
        return ok({"running": True, "items": eng.list_deferred_orders()})
    rows = svc.session_deferred_orders(db, session_id)
    if rows is None:
        return err(404, "资源不存在")
    return ok({"running": False, "items": rows})


@router.post("/sessions/{session_id}/deferred-orders/{order_id}/release")
def release_session_deferred_order(
        session_id: int, order_id: int, data: Optional[dict] = None):
    """人工放行一条顺延委托：仅 auto，须 confirm=true，重走完整闸门链。"""
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    if not (data or {}).get("confirm"):
        return err(400, "需显式 confirm=true 确认放行")
    try:
        return ok(eng.release_deferred_order(order_id))
    except LookupError as exc:
        return err(404, str(exc))
    except ValueError as exc:
        return err(409, str(exc))


@router.post("/sessions/{session_id}/deferred-orders/{order_id}/abandon")
def abandon_session_deferred_order(
        session_id: int, order_id: int, data: Optional[dict] = None):
    """人工放弃一条顺延委托：终态 canceled，须 confirm=true，写审计。"""
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    if not (data or {}).get("confirm"):
        return err(400, "需显式 confirm=true 确认放弃")
    try:
        return ok(eng.abandon_deferred_order(
            order_id, (data or {}).get("reason")))
    except LookupError as exc:
        return err(404, str(exc))
    except ValueError as exc:
        return err(409, str(exc))


@router.get("/sessions/{session_id}/pre-open-stats")
def session_pre_open_stats(session_id: int,
                           start: Optional[date] = None,
                           end: Optional[date] = None,
                           group_by: str = "day",
                           db: Session = Depends(get_db)):
    """G4：盘前效果统计（只读）。按日/周聚合报出/成交/越价撤单/重排/积压。"""
    if end is None:
        end = today_shanghai()
    if start is None:
        start = end - timedelta(days=6)
    try:
        data = svc.pre_open_stats(db, session_id, start, end, group_by)
    except ValueError as exc:
        return err(400, str(exc))
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


def _manual_error(exc: Exception):
    """ManualActionError → envelope；其它异常交给全局 500。"""
    status = getattr(exc, "http_status", 400)
    return err(status, str(exc))


@router.post("/sessions/{session_id}/manual/orders")
def manual_order(session_id: int, data: dict):
    """I1 人工补单（仅 execution_mode=manual）：走与策略单完全相同的提交链。"""
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    try:
        portfolio_id = int(data.get("portfolio_strategy_id") or data.get("portfolio_id"))
    except (TypeError, ValueError):
        return err(400, "portfolio_strategy_id 必填且为整数")
    try:
        result = eng.submit_manual_order(
            portfolio_id,
            data.get("stock_code"),
            data.get("trade_type"),
            data.get("quantity"),
            price=data.get("price"),
            strategy_id=data.get("strategy_id"),
            note=data.get("note"),
        )
    except Exception as exc:  # noqa: BLE001 — ManualActionError 带状态码
        if hasattr(exc, "http_status"):
            return _manual_error(exc)
        raise
    return ok(result)


@router.post("/sessions/{session_id}/manual/batch-orders")
def manual_batch_order(session_id: int, data: dict):
    """显式价批量快速通道（100 单秒级推送）：连续提交 + 尾段一次对账认领。

    需 `confirm="BATCH"` 二次确认；items 最多 500 笔，每笔须带显式 `price`
    （不依赖 1m 行情推进，且只豁免 `market_data_stalled` 假警，真实离线仍停买）。
    逐笔仍走资金/T+1/去重/涨跌停与 `live_manual_actions` 审计链。
    """
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    if str(data.get("confirm") or "") != "BATCH":
        return err(400, "高危批量操作：需 confirm=BATCH 显式确认")
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return err(400, "items 须为非空数组")
    for i, it in enumerate(items):
        if not isinstance(it, dict) or it.get("price") is None:
            return err(400, "items[%d] 须给出显式 price（批量快速通道只接受显式价）" % i)
    try:
        result = eng.submit_manual_batch(items, note=data.get("note"))
    except Exception as exc:  # noqa: BLE001 — ManualActionError 带状态码
        if hasattr(exc, "http_status"):
            return _manual_error(exc)
        raise
    return ok(result)


@router.post("/sessions/{session_id}/manual/trades")
def manual_trade(session_id: int, data: dict):
    """I4 手工成交录入（manual / auto）：柜台已成交，补进虚拟账本。

    - manual：原有行为不变（不经桥、不占审批、不做买入闸门检查）；
    - auto：必须 ``confirm=true`` 二次确认（只记账、不走柜台、会占名额且让策略
      认定已持有），并额外落一条 ``manual_trade_recorded`` 决策事件；
    - ``commission`` 必填（无手续费显式传 0）：不填会让现金差异进对账；
    - 买入按虚拟可用现金校验，超现金需 ``allow_overdraft=true`` 并落现金差异事件。
    """
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    if "commission" not in data:
        return err(400, "commission 必填：请按柜台实际手续费填写（无手续费也请显式传 0）；"
                        "不填会让现金差异进对账")
    try:
        portfolio_id = int(data.get("portfolio_strategy_id") or data.get("portfolio_id"))
    except (TypeError, ValueError):
        return err(400, "portfolio_strategy_id 必填且为整数")
    try:
        result = eng.submit_manual_trade(
            portfolio_id,
            data.get("stock_code"),
            data.get("trade_type"),
            data.get("quantity"),
            price=data.get("price"),
            strategy_id=data.get("strategy_id"),
            commission=data.get("commission"),
            note=data.get("note"),
            confirm=bool(data.get("confirm")),
            allow_overdraft=bool(data.get("allow_overdraft")),
        )
    except Exception as exc:  # noqa: BLE001 — ManualActionError 带状态码
        if hasattr(exc, "http_status"):
            return _manual_error(exc)
        raise
    return ok(result)


@router.post("/sessions/{session_id}/manual/close")
def manual_close(session_id: int, data: dict):
    """I1 人工平仓：按虚拟持仓全额卖出（T+1 可用量由提交链收窄）。"""
    eng, error = _running_engine(session_id)
    if error is not None:
        return error
    try:
        portfolio_id = int(data.get("portfolio_strategy_id") or data.get("portfolio_id"))
    except (TypeError, ValueError):
        return err(400, "portfolio_strategy_id 必填且为整数")
    try:
        result = eng.force_close_position(
            portfolio_id,
            data.get("stock_code"),
            strategy_id=data.get("strategy_id"),
            price=data.get("price"),
            note=data.get("note"),
        )
    except Exception as exc:  # noqa: BLE001
        if hasattr(exc, "http_status"):
            return _manual_error(exc)
        raise
    return ok(result)


@router.post("/sessions/{session_id}/manual/cash-adjust")
def manual_cash_adjust(session_id: int, data: dict,
                       db: Session = Depends(get_db)):
    """I1 现金改账：复用外部现金流台账（运行中立即生效，停止时下次启动重放）。"""
    try:
        portfolio_id = int(data.get("portfolio_strategy_id") or data.get("portfolio_id"))
    except (TypeError, ValueError):
        return err(400, "portfolio_strategy_id 必填且为整数")
    row, error = svc.record_cash_flow(
        db, session_id, portfolio_id,
        str(data.get("flow_type") or ""),
        data.get("amount"),
        flow_date=data.get("flow_date"),
        note=data.get("note") or "人工现金改账",
        engine=_ENGINES.get(session_id),
    )
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(400, error)
    signed = data.get("amount")
    action = svc.record_manual_action(
        db, session_id, portfolio_id, "cash_adjust",
        quantity=None, price=None, result="applied",
        cash_delta=row["amount"],
        reason=(data.get("note") or ("%s %s（有符号实际入账 %s）"
                                     % (row["flow_type"], signed, row["amount"]))))
    return ok({"flow": row, "manual_action": action})


@router.post("/sessions/{session_id}/manual/position-adjust")
def manual_position_adjust(session_id: int, data: dict,
                           db: Session = Depends(get_db)):
    """I1 持仓改账（仅停止的会话）：写合成成交，重启 recover 重放生效。

    运行中会话拒绝——内存态持仓与虚拟账本正被引擎使用，直接改库会出现
    「本次运行与重启后不一致」的双口径。
    """
    if session_id in _ENGINES:
        return err(409, "会话运行中：持仓改账需先停止会话再操作")
    try:
        portfolio_id = int(data.get("portfolio_strategy_id") or data.get("portfolio_id"))
        strategy_id = int(data.get("strategy_id"))
    except (TypeError, ValueError):
        return err(400, "portfolio_strategy_id / strategy_id 必填且为整数")
    row, error = svc.adjust_position_virtual(
        db, session_id, portfolio_id, strategy_id,
        data.get("stock_code"), data.get("quantity_delta"),
        data.get("price"), note=data.get("note"),
    )
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(400, error)
    return ok(row)


@router.post("/sessions/{session_id}/cash-flows/{flow_id}/reverse")
def reverse_session_cash_flow(session_id: int, flow_id: int,
                              data: Optional[dict] = None,
                              db: Session = Depends(get_db)):
    """C2 现金流红冲（禁止物理删除）：反向补一笔并作废旧行，全程可审计。"""
    row, error = svc.reverse_cash_flow(
        db, session_id, flow_id, note=(data or {}).get("note"),
        engine=_ENGINES.get(session_id))
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(400, error)
    return ok(row)


@router.get("/sessions/{session_id}/diffs")
def session_reconciliation_diffs(session_id: int, status: Optional[str] = None,
                                 limit: int = 200,
                                 db: Session = Depends(get_db)):
    """C1 差异台账（持仓/现金/净值），按 id 倒序 + 状态计数。"""
    data = svc.list_reconciliation_diffs(db, session_id, status=status, limit=limit)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/diffs/{diff_id}/resolve")
def resolve_session_diff(session_id: int, diff_id: int, data: dict,
                         db: Session = Depends(get_db)):
    """C1/I2 差异处理：accept（以柜台为准，持仓差改账）/ resolve / ignore。

    body: action / resolution(可选备注) / price(可选，accept 持仓差时显式定价)。
    """
    row, error = svc.resolve_reconciliation_diff(
        db, session_id, diff_id, str(data.get("action") or "").strip(),
        resolution=data.get("resolution"), engine=_ENGINES.get(session_id),
        price=data.get("price"))
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(400, error)
    return ok(row)


@router.get("/sessions/{session_id}/reports")
def session_reconciliation_reports(session_id: int, limit: int = 30,
                                   db: Session = Depends(get_db)):
    """C4 每日对账日报列表（按报告日倒序）。"""
    data = svc.list_reconciliation_reports(db, session_id, limit=limit)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/reports")
def generate_session_reconciliation_report(session_id: int,
                                           db: Session = Depends(get_db)):
    """C4 立即生成当日对账日报（需会话运行中：柜台快照 + 虚拟内存态同源）。"""
    engine = _ENGINES.get(session_id)
    if engine is None:
        return err(409, "会话未运行，无法生成对账日报（需以运行中的柜台快照为准）")
    payload = engine._build_reconciliation_report(db)
    row, error = svc.upsert_reconciliation_report(db, session_id, payload)
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(500, error)
    return ok(row)


@router.get("/sessions/{session_id}/corporate-actions")
def session_corporate_actions(session_id: int, limit: int = 200,
                              db: Session = Depends(get_db)):
    """C5 实盘公司行为台账（手工事件 + 启发式送转识别）。"""
    data = svc.list_live_corporate_actions(db, session_id, limit=limit)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.get("/sessions/{session_id}/out-of-pool/actions")
def session_out_of_pool_actions(session_id: int, db: Session = Depends(get_db)):
    """I3 池外外部仓处置记录（include / ignore）。"""
    data = svc.list_out_of_pool_decisions(db, session_id)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/out-of-pool/actions")
def dispose_out_of_pool_position(session_id: int, data: dict,
                                 db: Session = Depends(get_db)):
    """I3 池外仓处置：include（纳入组合池，下一轮采集导入）/ ignore（永久忽略告警）。"""
    portfolio_id = data.get("portfolio_strategy_id") or data.get("portfolio_id")
    if portfolio_id is not None:
        try:
            portfolio_id = int(portfolio_id)
        except (TypeError, ValueError):
            return err(400, "portfolio_strategy_id 必须为整数")
    row, error = svc.record_out_of_pool_decision(
        db, session_id, data.get("stock_code"), data.get("action"),
        portfolio_id=portfolio_id, note=data.get("note"),
        engine=_ENGINES.get(session_id))
    if error == "资源不存在":
        return err(404, error)
    if error is not None:
        return err(400, error)
    return ok(row)


@router.get("/sessions/{session_id}/manual/actions")
def session_manual_actions(session_id: int, limit: int = 200,
                           db: Session = Depends(get_db)):
    """I1 人工操作审计（补单/平仓/改账，含被闸门拦下的尝试）。"""
    data = svc.list_manual_actions(db, session_id, limit=limit)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.get("/sessions/{session_id}/decisions")
def session_decisions(session_id: int, ack_status: Optional[str] = None,
                      db: Session = Depends(get_db)):
    """决策闸门事件（调参可观测性）：聚合统计 summary + 原始事件 events。

    覆盖信号→成交全链路拦截点（止损/止盈/熔断/资金不足/超仓/收盘/去重/桥拒单…），
    与回测详情的 decision_summary/decisions 同口径。ack_status=open/acked/archived
    可过滤未处理（open 且未归档）/已确认/已归档，ack_summary 返回三类计数。
    """
    if ack_status not in (None, "", "open", "acked", "archived"):
        return err(400, "ack_status 仅支持 open / acked / archived")
    data = svc.session_decisions(db, session_id, ack_status or None)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.get("/sessions/{session_id}/daily-risk-judgements")
def session_daily_risk_judgements(session_id: int,
                                  start: Optional[str] = None,
                                  end: Optional[str] = None,
                                  days: int = 10,
                                  db: Session = Depends(get_db)):
    """日线风控两段式裁定（15:05 预判 / 16:00 终审）只读视图。

    每行回填执行结果：ordered（已生成卖单）/ scope_skip（未授权代卖·仅记录）/
    not_triggered / preliminary / pending；warnings 只给未授权跳过，供预警列表用。
    """
    if days < 1 or days > 120:
        return err(400, "days 需在 1..120")
    try:
        end_date = date.fromisoformat(end) if end else today_shanghai()
        start_date = (date.fromisoformat(start) if start
                      else end_date - timedelta(days=days - 1))
    except ValueError:
        return err(400, "start/end 需为 YYYY-MM-DD")
    if start_date > end_date:
        return err(400, "start 不能晚于 end")
    data = svc.daily_risk_judgements(db, session_id, start=start_date, end=end_date)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.get("/decision-events")
def search_decision_events(session_id: Optional[int] = None,
                           gate: Optional[str] = None,
                           layer: Optional[str] = None,
                           action: Optional[str] = None,
                           ack_status: Optional[str] = None,
                           keyword: Optional[str] = None,
                           start: Optional[str] = None,
                           end: Optional[str] = None,
                           limit: int = 200,
                           offset: int = 0,
                           db: Session = Depends(get_db)):
    """L4 关键事件检索：跨会话只读查询决策事件（默认最近 200 条）。"""
    if ack_status not in (None, "", "open", "acked", "archived"):
        return err(400, "ack_status 仅支持 open / acked / archived")
    try:
        start_date = date.fromisoformat(start) if start else None
        end_date = date.fromisoformat(end) if end else None
    except ValueError:
        return err(400, "start/end 需为 YYYY-MM-DD")
    if start_date and end_date and start_date > end_date:
        return err(400, "start 不能晚于 end")
    return ok(svc.search_decision_events(
        db, session_id=session_id, gate=gate, layer=layer, action=action,
        ack_status=ack_status or None, keyword=keyword,
        start=start_date, end=end_date, limit=limit, offset=offset))


@router.post("/sessions/{session_id}/decisions/{event_id}/ack")
def ack_decision(session_id: int, event_id: int,
                 data: Optional[dict] = None,
                 db: Session = Depends(get_db)):
    """确认/关闭单条决策事件，可带处理备注与操作者（写审计日志）。"""
    data = data or {}
    result = svc.ack_decision(db, session_id, event_id,
                              note=data.get("note"),
                              operator=data.get("operator"))
    if result is None:
        return err(404, "会话或决策事件不存在")
    return ok(result)


def _parse_decision_range(start: Optional[str], end: Optional[str]):
    """批量确认的日期过滤解析（YYYY-MM-DD，created_at 自然日闭区间）。"""
    start_date = date.fromisoformat(start) if start else None
    end_date = date.fromisoformat(end) if end else None
    if start_date and end_date and start_date > end_date:
        raise ValueError("start 不能晚于 end")
    return start_date, end_date


@router.get("/sessions/{session_id}/decisions/batch-ack/preview")
def preview_batch_ack(session_id: int,
                      gate: Optional[str] = None,
                      layer: Optional[str] = None,
                      action: Optional[str] = None,
                      keyword: Optional[str] = None,
                      start: Optional[str] = None,
                      end: Optional[str] = None,
                      db: Session = Depends(get_db)):
    """批量确认预览：必须带筛选条件；返回将确认 N 条与高危排除条数。"""
    try:
        start_date, end_date = _parse_decision_range(start, end)
        data = svc.preview_batch_ack(
            db, session_id, gate=gate, layer=layer, action=action,
            keyword=keyword, start=start_date, end=end_date)
    except ValueError as exc:
        return err(400, str(exc))
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/decisions/batch-ack")
def batch_ack_decisions(session_id: int, data: Optional[dict] = None,
                        db: Session = Depends(get_db)):
    """按筛选条件批量确认（高危门类除外），逐条写审计 + 一条批量汇总。

    必须带至少一个筛选条件（gate/layer/时间范围/关键字，不提供「全选所有」），
    ``note``（原因）必填；``action`` 仅作附加收窄。
    ``expected_count`` 与当前可确认数不一致时返回 409，要求重新预览。
    """
    data = data or {}
    try:
        start_date, end_date = _parse_decision_range(
            data.get("start"), data.get("end"))
        result = svc.batch_ack_decisions(
            db, session_id,
            gate=data.get("gate"), layer=data.get("layer"),
            action=data.get("action"), keyword=data.get("keyword"),
            start=start_date, end=end_date, note=data.get("note"),
            operator=data.get("operator"),
            expected_count=data.get("expected_count"))
    except ValueError as exc:
        return err(400, str(exc))
    if result is None:
        return err(404, "资源不存在")
    if result.get("conflict"):
        return err(409, "筛选结果已变化（当前可确认 %d 条），请重新预览后再提交"
                   % int(result.get("matched") or 0), result)
    if not int(result.get("acked") or 0):
        return err(400, "没有可批量确认的事件；高危门类需逐条查看后手动确认",
                   result)
    return ok(result)


@router.get("/sessions/{session_id}/decisions/ack-logs")
def decision_ack_logs(session_id: int, limit: int = 200,
                      event_id: Optional[int] = None,
                      db: Session = Depends(get_db)):
    """处理审计回看：单条确认/批量确认/过期归档（只读）。"""
    data = svc.list_decision_ack_logs(
        db, session_id, limit=limit, event_id=event_id)
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.delete("/sessions/{session_id}")
def delete_session(session_id: int, db: Session = Depends(get_db)):
    ok_flag, message = svc.delete_session(db, session_id, _ENGINES)
    if not ok_flag:
        status = 409 if message and "运行中" in message else 404
        return err(status, message)
    return ok()


# ---------------------------------------------------------------------------
# SSE 事件流（HTTP 传输层，留路由）
# ---------------------------------------------------------------------------

def _sse_line(ev: dict) -> str:
    """把引擎事件 dict 格式化为一条 SSE：event: <type>\ndata: <json>\n\n。

    data 去掉 type 字段（type 进 event 行，design §5.6.10）；ensure_ascii=False
    让中文信号名（如 signal_name）原样下发。
    """
    ev_type = ev.get("type", "message")
    data = {k: v for k, v in ev.items() if k != "type"}
    return "event: %s\ndata: %s\n\n" % (ev_type, json.dumps(data, ensure_ascii=False))


async def _heartbeat_stream(request: Request, session_id: int,
                            ping_interval: float = 30.0):
    """未运行 session 的 /stream：仅 ping 保活心跳（默认 30s，EventSource 自动重连）。

    D-5（前端 I4）：心跳期间引擎注册（session 在别处启动/页面迟到）→ 每次 ping 前
    先查注册表，命中则发一条 `event: reconnect` 再结束流——前端收到后关闭当前
    EventSource 重连，落到真事件流（否则心跳流一直空转，用户看不到实时事件）。
    _ENGINES 是进程级 dict，.get 原子读，线程安全够用。
    """
    while True:
        if await request.is_disconnected():
            break
        if _ENGINES.get(session_id) is not None:
            yield _sse_line({"type": "reconnect", "session_id": session_id})
            return
        yield _sse_line({"type": "ping", "time": datetime.now().isoformat()})
        await asyncio.sleep(ping_interval)


@router.get("/sessions/{session_id}/stream")
async def session_stream(session_id: int, request: Request):
    """实盘 session 实时事件流（SSE，design §5.6.10）。

    运行中：转发引擎 stream_events（signal/order/trade/position/risk 五类事件，
    空闲 30s 由引擎内置 ping 心跳）；未运行：仅 ping 保活。
    每个连接绑定一个 session（无鉴权，EventSource 断线自动重连）。

    注意：本端点**不得**用 ``Depends(get_db)``。SSE 响应存活多久，请求级
    Session 就被借出多久（``get_db`` 的 close 只在响应结束后执行）；开着实盘
    页面即长期占住 1 条连接，多标签/多次刷新叠加后可耗尽连接池。2026-11-30
    开盘事故实证：池 5+10 被 15 条常驻 SSE 连接占满，实盘 tick 与全部接口
    30s 超时。此处改为「校验存在性用短会话、随即关闭」再开始推流。
    """
    db = SessionLocal()
    try:
        exists = db.query(LiveSession.id).filter(
            LiveSession.id == session_id).first() is not None
    finally:
        db.close()
    if not exists:
        # 用 HTTPException(404) 而非 body-code:EventSource 需真实 HTTP 错误码才触发 onerror,
        # body-code + HTTP 200 会让 EventSource 静默失败无提示。
        raise HTTPException(status_code=404, detail="session 不存在")

    engine = _ENGINES.get(session_id)

    async def event_generator():
        if engine is not None:
            agen = engine.stream_events()
            try:
                async for ev in agen:
                    if await request.is_disconnected():
                        break
                    yield _sse_line(ev)
            finally:
                await agen.aclose()
        else:
            async for line in _heartbeat_stream(request, session_id):
                yield line

    from fastapi.responses import StreamingResponse
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@router.get("/engine-registry")
def engine_registry(db: Session = Depends(get_db)):
    """只读诊断：本进程引擎注册表 vs DB 会话状态并排返回。

    用于排查「DB 已 stopped 但另一进程仍在写快照/交易」这类进程错配：
    ``db_active_without_engine`` 非空 = 本进程没有引擎、但 DB 认为会话在跑
    （stop 会静默成功而不停机）；``engines[*].mismatch`` = 本进程有运行中的
    引擎、DB 却已 stopped/stopping（应由 watchdog 自检报 ERROR）。
    """
    engines = []
    for session_id, engine in list(_ENGINES.items()):
        row = db.query(LiveSession).filter(LiveSession.id == session_id).first()
        db_status = row.status if row else None
        running = bool(getattr(engine, "_running", False))
        engines.append({
            "session_id": session_id,
            "running": running,
            "started_at": getattr(engine, "_started_at", None),
            "last_tick_at": getattr(engine, "_last_tick_at", None),
            "db_status": db_status,
            "mismatch": running and db_status in ("stopped", "stopping"),
        })
    db_active = db.query(LiveSession).filter(
        LiveSession.status.in_(("running", "stopping"))).all()
    return ok({
        "pid": os.getpid(),
        "port": runtime.bound_port(),
        "engines": engines,
        "db_active_without_engine": [
            {"session_id": r.id, "db_status": r.status}
            for r in db_active if r.id not in _ENGINES
        ],
    })


@router.get("/watchdog-status")
def watchdog_status():
    """进程内引擎存活监控的只读状态。

    ``last_scan_at`` 长时间不前进（> 2 个扫描周期）即说明扫描线程自身卡死/
    已退出——这是外部（前端/运维）判断「监控自己死了」的唯一可读信号。
    watchdog 未启动时返回 running=false，不报 500。
    """
    from core.engine.live.engine_watchdog import current_watchdog
    watchdog = current_watchdog()
    if watchdog is None:
        return ok({
            "running": False,
            "last_scan_at": None,
            "last_scan_duration_ms": None,
            "scan_count": 0,
            "active_alarms": [],
        })
    return ok(watchdog.status())


# ---------------------------------------------------------------------------
# 外部信号单（通达信条件预警 / 手动粘贴）：看板 + 只读预览 + 手动导入
# ---------------------------------------------------------------------------
@router.get("/sessions/{session_id}/external-signals")
def session_external_signals(session_id: int, limit: int = 200,
                             db: Session = Depends(get_db)):
    """外部信号单看板（只读）：来源状态 + 今日信号槽 + 逐行记录与拒绝原因。"""
    data = svc.external_signal_board(
        db, session_id, _ENGINES, limit=max(1, min(int(limit or 200), 500)))
    if data is None:
        return err(404, "资源不存在")
    return ok(data)


@router.post("/sessions/{session_id}/external-signals/preview")
def preview_session_external_signals(session_id: int, data: dict,
                                     db: Session = Depends(get_db)):
    """只解析不落库：逐行给出「会不会导入/为什么拒绝」+ 预计股数/资金/名额。

    body: ``{"content": "..."}``；不传 content 则读取会话配置的预警文件。
    """
    content = (data or {}).get("content")
    if content is not None and len(str(content)) > 5 * 1024 * 1024:
        return err(400, "粘贴内容过大（上限 5MB），请直接使用信号文件")
    result = svc.preview_external_signals(
        db, session_id, _ENGINES, content=content)
    if result is None:
        return err(404, "资源不存在")
    return ok(result)


@router.post("/sessions/{session_id}/external-signals/import")
def import_session_external_signals(session_id: int, data: dict,
                                    db: Session = Depends(get_db)):
    """手动导入：运行中 + 已启用外部信号 + 可导入时段；逐行走同一注入链。

    body: ``{"content": "..."}``；不传 content 则读取会话配置的预警文件。
    只导入预览为 ok 的行，其余行原样回传原因；不会绕过任何交易闸门。
    """
    content = (data or {}).get("content")
    if content is not None and len(str(content)) > 5 * 1024 * 1024:
        return err(400, "粘贴内容过大（上限 5MB），请直接使用信号文件")
    ok_flag, result = svc.import_external_signals(
        db, session_id, _ENGINES, content=content)
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


# ---- 独立批量报单（平台自动取价 + 按计划使用资金算量 + 同格式样本导出） ----

@router.get("/sessions/{session_id}/batch-order/budget")
def get_batch_order_budget(session_id: int):
    """读取会话级「计划使用资金」（None=按组合净值全额自动算量）。"""
    from core.services import batch_order
    v = batch_order.get_planned_capital(session_id)
    return ok({"session_id": session_id,
               "planned_capital": float(v) if v is not None else None})


@router.put("/sessions/{session_id}/batch-order/budget")
def put_batch_order_budget(session_id: int, data: dict):
    """设置/清除计划使用资金；运行中引擎即时生效，不改任何策略参数。"""
    from core.services import batch_order
    try:
        v = batch_order.set_planned_capital(
            session_id, (data or {}).get("planned_capital"), _ENGINES)
    except ValueError as exc:
        return err(400, str(exc))
    return ok({"session_id": session_id,
               "planned_capital": float(v) if v is not None else None})


@router.post("/sessions/{session_id}/batch-order/preview")
def preview_batch_order(session_id: int, data: dict,
                        db: Session = Depends(get_db)):
    """代码清单 → 自动取现价 → 按计划使用资金自动算股数 → 复用外部信号预览。

    不写任何文件/数据库，不覆盖 ``batch_signal.txt`` 源本；返回值含 ``content``
    可直接用于 ``POST /external-signals/import`` 或样本导出。
    """
    from core.services import batch_order
    try:
        result = batch_order.generate_batch_preview(
            db, session_id, _ENGINES, data or {})
    except ValueError as exc:
        return err(400, str(exc))
    if result is None:
        return err(404, "资源不存在")
    return ok(result)


@router.post("/sessions/{session_id}/batch-order/submit")
def submit_batch_order(session_id: int, data: dict,
                       db: Session = Depends(get_db)):
    """G2 提交前重算：按提交瞬间现价/预算重新算量后导入，保证预览股数 == 实报股数。"""
    from core.services import batch_order
    ok_flag, result = batch_order.submit_batch_order(
        db, session_id, _ENGINES, data or {})
    if not ok_flag:
        return err(result[0], result[1])
    return ok(result)


@router.post("/sessions/{session_id}/batch-order/export")
def export_batch_order_sample(session_id: int, data: dict):
    """导出与 ``batch_signal.txt`` 完全同格式的样本（GBK / CRLF / 7 列 + 行尾 TAB）。"""
    from fastapi.responses import Response
    from core.engine.live.timing import now_shanghai

    content = str((data or {}).get("content") or "")
    if not content.strip():
        return err(400, "没有可导出的信号内容")
    lines = content.replace("\r\n", "\n").split("\n")
    lines = [x for x in lines if x.strip()]
    if len(lines) > 200 or len(content) > 5 * 1024 * 1024:
        return err(400, "样本内容过大（上限 200 行 / 5MB）")
    normalized = "\r\n".join(
        (x if x.endswith("\t") else x + "\t") for x in lines) + "\r\n"
    try:
        raw = normalized.encode("gbk")
    except UnicodeEncodeError:
        return err(400, "样本含 GBK 无法编码的字符，请使用平台生成的信号文本")
    fname = "batch_signal_%s.txt" % now_shanghai().strftime("%Y%m%d_%H%M")
    return Response(
        content=raw, media_type="text/plain; charset=gbk",
        headers={"Content-Disposition": 'attachment; filename="%s"' % fname})
