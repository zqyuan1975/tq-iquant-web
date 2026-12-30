"""回测续跑：起始日期不变、截止日期后调，只跑新增时期并接上原回测记录。

背景
----
长周期回测（如 2021-01-01 ~ 2026-12-29，2844 只 × 1451 交易日）整段重跑
耗时十几分钟；若只是把截止日推到今天，重跑历史段完全浪费。

两种接续口径
------------
1. ``checkpoint``（严格）：全量回测完成时落一份完整引擎状态检查点到
   ``data/runtime/backtest_resume_{record_id}.json``。下次续跑从检查点精确
   恢复 Portfolio + pending_orders，只喂截止日之后的 bar，结果与全量重跑
   逐位一致。
2. ``bounded_replay``（历史记录立即可用）：旧记录没有检查点。取最后一份
   组合快照日 ``cutoff``，按历史快照交易日序列向前回看 ``replay_days``
   个交易日作为回放起点 ``replay_start``；用 ``cutoff`` 之前的快照 + 全部
   历史成交重建 ``replay_start`` 前一日的账本状态（现金/持仓/成本/买日/
   T+1 分桶/移动止损峰值/风控峰值/冷静期/策略现金），让真实引擎跑过
   ``[replay_start, new_end]``，只把 ``date > cutoff`` 的快照/成交/决策
   追加落库，回放段输出全部丢弃。尾部回放自然重建期末 67 笔在途单、
   冷静期与持仓状态，无需序列化引擎全部内部对象。

硬约束（漏一项就是静默错账）
----------------------------
- **口径守卫**：策略参数/公式/池成分/复权/执行档位/成本口径/版本常量任一
  变化 → 拒绝续跑（409），要求重跑；绝不把旧接缝与新口径混算。
- **原地延长**：只追加 ``date > cutoff`` 的新数据，历史快照/成交/决策一字
  不改；追加后按全期快照重算评估、日收益/累计收益、派生分析与 OOS 门槛。
- **失败零污染**：引擎异常/取消/无新增 bar/守卫不通过时不写任何库，
  原记录保持 ``completed`` 与原 ``end_date``。
- **实盘占用 fail-closed**：与全量回测共用 ``live_tq_occupancy_reason``。
"""
import copy
import hashlib
import json
import logging
import os
import threading
import time
from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from core.config import load_config, pending_risk_close_enabled
from core.db import SessionLocal
from core.models import (
    BacktestDailySnapshot,
    BacktestDecisionEvent,
    BacktestRecord,
    BacktestTrade,
    PortfolioStrategy,
    Strategy,
)
from core.runtime import runtime_dir
from core.engine.backtest_engine import BacktestEngine, build_prev_close_by_day
from core.engine.corporate_actions import CORPORATE_ACTION_VERSION
from core.engine.event import OrderEvent, TradeEvent
from core.engine.execution_profile import (
    DEFAULT_VOLUME_LIMIT_RATIO, PROFILE_REALISTIC, expand_profile,
    overlay_effective_flags, snapshot_payload,
)
from core.engine.market_gate import GATE_FORMULA_VERSION, gate_enabled_for
from core.engine.participation import PARTICIPATION_MODEL_VERSION
from core.engine.pool_timeline import POOL_TIMELINE_VERSION
from core.engine.portfolio import Portfolio
from core.engine.position import Position
from core.engine.risk_manager import EXIT_MODES
from core.services import backtest_cancel, backtest_service as bts
from core.services.backtest_service import (
    COST_CALIBER_VERSION,
    DATA_QUALITY_VERSION,
    FEE_ROUNDING_VERSION,
    FILL_AMOUNT_CAP_VERSION,
    PRICE_CALIBER_VERSION,
    STOCHASTIC_SLIPPAGE_VERSION,
    _assemble_portfolio,
    _dedup_daily_by_date,
    _pool_stock_names,
    _pool_stocks,
    _slice_klines_from,
    _strategy_initial_capitals,
    apply_strategy_exit_mode,
    build_benchmark_data,
    build_corporate_timeline,
    build_data_fingerprint,
    build_gate_tracker,
    build_index_close_series,
    build_params_snapshot,
    build_pool_timeline,
    build_signal_cache,
    build_signal_warnings,
    build_validation_verdict,
    compute_post_backtest_analyses,
    gate_summary,
    live_tq_occupancy_reason,
    recompute_evaluation,
    resolve_capacity_effective,
    resolve_liquidity_caliber,
    resolve_participation,
    resolve_pool_pit_enabled,
    resolve_slippage_caliber,
    resolve_stochastic_slippage,
    summarize_data_quality,
    warmup_counts_by_period,
)
from core.services.industry_data import build_industry_tracker
from core.services.oos_gate import evaluate_oos_gate
from core.services.portfolio_pool_service import portfolio_pool_ids
from core.services import portfolio_settings
from tq_iquant_shared.constants import SignalType, TradeType

logger = logging.getLogger(__name__)

#: 检查点格式版本；引擎/状态语义有破坏性变化时 +1，旧检查点一律作废重走有界回放。
RESUME_SCHEMA_VERSION = 1
#: 口径/引擎版本总指纹（任一语义变化 → 旧检查点判废；历史记录续跑亦须复核）。
ENGINE_SEMANTIC_VERSION = "resume_engine_v1"
#: 历史记录默认有界回放交易日数（覆盖在途单、冷静期、T+1 分桶、风控日亏基准）。
DEFAULT_REPLAY_TRADING_DAYS = 60
#: 检查点尾部基准收盘保留天数（供 regime/gate 跟踪器跨接缝预热）。
CHECKPOINT_BENCHMARK_TAIL_DAYS = 700

# ---- 续跑分阶段进度（进程内内存态，仅供弹窗可感知等待；不入库、不影响结果）----
_RESUME_STAGE_DEFS = (
    ("guard", "口径守卫与接缝恢复"),
    ("klines", "行情取数"),
    ("signals", "信号缓存 / 基准 / 门控"),
    ("engine", "引擎回放（含新增段）"),
    ("persist", "新增结果落库"),
    ("evaluation", "全期评估与派生分析"),
)
_RESUME_PROGRESS: Dict[int, dict] = {}
_RESUME_PROGRESS_LOCK = threading.Lock()


def _progress_stages() -> List[dict]:
    return [{
        "key": key, "label": label, "status": "pending",
        "elapsed_seconds": None, "percent": None, "detail": "",
    } for key, label in _RESUME_STAGE_DEFS]


def _progress_start(record_id: int, *, mode: str, cutoff: date,
                    engine_start: date, new_end: date) -> None:
    with _RESUME_PROGRESS_LOCK:
        stages = _progress_stages()
        stages[0]["status"] = "running"
        stages[0]["_t_start"] = time.monotonic()
        _RESUME_PROGRESS[record_id] = {
            "record_id": record_id,
            "status": "running",
            "mode": mode,
            "cutoff_date": cutoff.isoformat(),
            "engine_start": engine_start.isoformat(),
            "new_end_date": new_end.isoformat(),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "elapsed_seconds": 0.0,
            "error": None,
            "stages": stages,
            "_t0": time.monotonic(),
        }


def _progress_update(record_id: int, *, status: Optional[str] = None,
                     stage: Optional[str] = None,
                     stage_status: Optional[str] = None,
                     elapsed: Optional[float] = None,
                     detail: Optional[str] = None,
                     percent: Optional[int] = None,
                     error: Optional[str] = None) -> None:
    with _RESUME_PROGRESS_LOCK:
        p = _RESUME_PROGRESS.get(record_id)
        if p is None:
            return
        if status is not None:
            p["status"] = status
        if error is not None:
            p["error"] = str(error)[:300]
        if stage is not None:
            for s in p["stages"]:
                if s["key"] == stage:
                    if stage_status == "running" and s["status"] != "running":
                        s["_t_start"] = time.monotonic()
                    if stage_status is not None:
                        s["status"] = stage_status
                    if elapsed is not None:
                        s["elapsed_seconds"] = round(elapsed, 1)
                        s.pop("_t_start", None)
                    if detail is not None:
                        s["detail"] = detail
                    if percent is not None:
                        s["percent"] = max(0, min(100, int(percent)))
                    break
        if p["status"] in ("completed", "failed"):
            p["elapsed_seconds"] = round(time.monotonic() - p["_t0"], 1)
            for s in p["stages"]:
                if s["status"] in ("pending", "running"):
                    s["status"] = "skipped"


def _progress_finalize_abnormal(record_id: int) -> None:
    """兜底：若退出时仍是 running（提前 return/未捕获终止），标 failed。"""
    with _RESUME_PROGRESS_LOCK:
        p = _RESUME_PROGRESS.get(record_id)
        if p is None or p["status"] != "running":
            return
        p["status"] = "failed"
        p["error"] = "续跑异常终止（详见后端日志）"
        p["elapsed_seconds"] = round(time.monotonic() - p["_t0"], 1)
        for s in p["stages"]:
            if s["status"] in ("pending", "running"):
                s["status"] = "skipped"


def get_resume_progress(record_id: int) -> dict:
    """读取续跑阶段进度；无进行中/已结束记录时返回 idle。"""
    with _RESUME_PROGRESS_LOCK:
        p = _RESUME_PROGRESS.get(record_id)
        if p is None:
            return {"record_id": record_id, "status": "idle",
                    "elapsed_seconds": 0.0, "error": None, "stages": []}
        out = copy.deepcopy({k: v for k, v in p.items() if not k.startswith("_")})
        out["stages"] = [{k: v for k, v in s.items() if not k.startswith("_")}
                         for s in p["stages"]]
        now = time.monotonic()
        for src, dst in zip(p["stages"], out["stages"]):
            if src["status"] == "running" and "_t_start" in src:
                dst["elapsed_seconds"] = round(now - src["_t_start"], 1)
        if p["status"] == "running":
            out["elapsed_seconds"] = round(now - p["_t0"], 1)
        return out

#: 决定回测结果的 params_snapshot 顶层键；续跑前逐项与现行配置核对。
_GUARD_KEYS = (
    "initial_capital", "position_sizing", "dividend_mode", "price_caliber",
    "fee_reserve_enabled", "bond_t0_enabled", "bond_lot_enabled",
    "adaptive_slippage_enabled", "slippage_impact_coef",
    "volume_limit_enabled", "volume_limit_ratio", "equity_cap",
    "equity_cap_mode", "capacity_model_version",
    "liquidity_caliber", "liquidity_caliber_source",
    "slippage_caliber", "slippage_caliber_source",
    "daily_close_peak_enabled", "daily_loss_basis", "no_trade_bar_policy",
    "trading_session", "benchmark_index", "max_holdings",
    "max_drawdown", "daily_loss_limit", "risk_cooldown_days",
    "buy_commission_rate", "sell_commission_rate", "min_commission",
    "stamp_duty_rate", "stamp_duty_segments", "transfer_fee_rate", "slippage",
    "breaker_action", "cash_enhance_enabled",
    "cash_enhance_equity_threshold", "cash_enhance_position_ratio_threshold",
    "execution", "participation", "corporate_actions",
    "pool_timeline", "open_rank", "market_gate_enabled", "market_gate_indices",
    "market_gate_vote_mode", "market_gate_strength_threshold",
    "market_gate_bear_reduce_ratio", "exit_mode", "time_stop_bars",
    "stochastic_slippage_bps", "stochastic_seed",
    "stochastic_slippage_version", "fee_rounding_version",
    "fee_threshold_basis", "fill_amount_cap_version", "capital_pool",
    "strategies", "stock_pool_codes", "stock_pool_id", "stock_pool_ids",
)
#: 不参与守卫的键（续跑自身会变化 / 仅窗口元数据）。
_GUARD_IGNORED = frozenset({"data", "data_start_date", "resume", "resume_history"})
#: 历史 params_snapshot 缺省、但现行默认值与旧行为等价的新增键。
#: 仅在「冻结快照缺该键 且 现行值 == 引入时默认值」时视为等价；
#: 冻结值显式存在且与现行不同，或现行值非默认值，一律仍按口径变化拒绝。
_PARTICIPATION_COMPAT_DEFAULTS = {"zero_volume_policy": "fallback_open"}

# 与 Portfolio._register_trade 一致的风控冷静期触发信号集合
_RISK_COOLDOWN_SIGNALS = frozenset({"STOP_LOSS", "TAKE_PROFIT", "TRAILING_STOP", "TIME_STOP"})


# ---------------------------------------------------------------- 工具
def _dec(v, default="0") -> Decimal:
    if v is None:
        return Decimal(default)
    return Decimal(str(v))


def _s(v) -> Optional[str]:
    return None if v is None else str(v)


def _dt(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v)


def _pdate(v) -> Optional[date]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v))


def _pdt(v) -> Optional[datetime]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime.combine(v, datetime.min.time())
    return datetime.fromisoformat(str(v))


def _json(v) -> dict:
    if isinstance(v, dict):
        return v
    try:
        out = json.loads(v or "{}")
        return out if isinstance(out, dict) else {}
    except (TypeError, ValueError):
        return {}


def _checkpoint_path(record_id: int):
    return runtime_dir() / ("backtest_resume_%s.json" % int(record_id))


def _order_to_dict(o: OrderEvent) -> dict:
    return {
        "strategy_id": int(o.strategy_id),
        "portfolio_id": int(getattr(o, "portfolio_id", 0) or 0),
        "stock_code": o.stock_code,
        "trade_type": o.trade_type.value,
        "signal_type": o.signal_type.value,
        "quantity": int(o.quantity),
        "price": _s(o.price),
        "bar_time": _dt(o.bar_time),
        "signal_name": o.signal_name or "",
        "signal_bar_date": _dt(getattr(o, "signal_bar_date", None)),
        "period": getattr(o, "period", None),
        "pending_since": _dt(getattr(o, "pending_since", None)),
        "capacity_carry_bars": int(getattr(o, "capacity_carry_bars", 0) or 0),
        "capacity_carry_last_date": _dt(
            getattr(o, "capacity_carry_last_date", None)),
    }


def _order_from_dict(d: dict) -> OrderEvent:
    return OrderEvent(
        strategy_id=int(d["strategy_id"]),
        portfolio_id=int(d.get("portfolio_id") or 0),
        stock_code=d["stock_code"],
        trade_type=TradeType(d["trade_type"]),
        signal_type=SignalType(d["signal_type"]),
        quantity=int(d["quantity"]),
        price=Decimal(str(d["price"])) if d.get("price") is not None else None,
        bar_time=_pdt(d.get("bar_time")),
        signal_name=d.get("signal_name") or "",
        signal_bar_date=_pdate(d.get("signal_bar_date")),
        period=d.get("period"),
        pending_since=_pdate(d.get("pending_since")),
        capacity_carry_bars=int(d.get("capacity_carry_bars") or 0),
        capacity_carry_last_date=_pdate(d.get("capacity_carry_last_date")),
    )


# ---------------------------------------------------------------- 口径守卫
def guard_fingerprint(params: dict, dividend_mode: str) -> str:
    """从冻结 params_snapshot 计算「决定回测结果」的口径指纹。"""
    payload = {
        "engine_semantic": ENGINE_SEMANTIC_VERSION,
        "versions": {
            "price_caliber": PRICE_CALIBER_VERSION,
            "cost_caliber": COST_CALIBER_VERSION,
            "fee_rounding": FEE_ROUNDING_VERSION,
            "fill_amount_cap": FILL_AMOUNT_CAP_VERSION,
            "stochastic_slippage": STOCHASTIC_SLIPPAGE_VERSION,
            "participation": PARTICIPATION_MODEL_VERSION,
            "corporate_actions": CORPORATE_ACTION_VERSION,
            "pool_timeline": POOL_TIMELINE_VERSION,
            "market_gate": GATE_FORMULA_VERSION,
        },
        "sections": {
            k: params.get(k) for k in _GUARD_KEYS
            if k in params and k not in _GUARD_IGNORED
        },
        "dividend_mode": dividend_mode,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        .encode("utf-8")).hexdigest()


def _guard_number(v):
    """把数值 / 纯十进制数串归一为 Decimal；其余返回 None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    if isinstance(v, str):
        try:
            return Decimal(v)
        except Exception:  # noqa: BLE001 - 日期/代码/公式文本不作数值归一
            return None
    return None


def _guard_equal(a, b) -> bool:
    """数值等价比较（0 == '0.0000'、'0.05' == '0.0500'），其余按原值比较。

    SQLite Numeric 列重载后 Decimal 标度会变化；按字符串逐字比会把同一数值
    误判为口径漂移，导致合法续跑被拒。日期/代码/公式文本仍严格逐字比对。
    """
    if a == b:
        return True
    na, nb = _guard_number(a), _guard_number(b)
    if na is not None and nb is not None:
        return na == nb
    if isinstance(a, dict) and isinstance(b, dict):
        return (set(a) == set(b) and
                all(_guard_equal(a[k], b[k]) for k in a))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_guard_equal(x, y) for x, y in zip(a, b))
    return False


def _guard_diff_fields(a, b, prefix="") -> List[str]:
    """列出两个快照结构的差异字段路径，供拒绝原因精确提示。"""
    if _guard_equal(a, b):
        return []
    if isinstance(a, dict) and isinstance(b, dict):
        out: List[str] = []
        for k in sorted(set(a) | set(b)):
            path = f"{prefix}.{k}" if prefix else str(k)
            if k not in a:
                out.append(path + "(新增)")
            elif k not in b:
                out.append(path + "(缺失)")
            else:
                out.extend(_guard_diff_fields(a[k], b[k], path))
        return out
    return [prefix or "值"]


def current_config_guard(db: Session, ps: PortfolioStrategy, params: dict,
                         dividend_mode: str) -> Tuple[bool, List[str]]:
    """核对冻结口径与现行组合/策略/池/公式配置是否一致。

    任何变化都拒绝续跑：旧快照与系数值混算会产出「看似完整」的错误曲线。
    """
    reasons: List[str] = []
    if guard_fingerprint(params, dividend_mode) != guard_fingerprint(
            params, params.get("dividend_mode") or dividend_mode):
        reasons.append("引擎/口径版本常量已变化")
    # 现策略行 vs 冻结策略行（除 name 外所有参与回测的字段）
    frozen_strats = params.get("strategies") or []
    live_strats = (
        db.query(Strategy).filter_by(portfolio_id=ps.id).order_by(Strategy.id).all()
    )
    live_rows = bts._strategy_snapshot_rows(live_strats)
    frozen_by_id = {str(s.get("id")): s for s in frozen_strats}
    live_by_id = {str(s.get("id")): s for s in live_rows}
    if set(frozen_by_id) != set(live_by_id):
        reasons.append("策略集合已增删")
    else:
        for sid, old in frozen_by_id.items():
            new = live_by_id[sid]
            diff = sorted(
                k for k in set(old) | set(new)
                if k != "name" and not _guard_equal(old.get(k), new.get(k))
            )
            if diff:
                reasons.append("策略 #%s 参数/公式/周期变化（%s）"
                               % (sid, "、".join(diff[:8])))
    # 池成分
    live_pool = bts.pool_composition(ps, db)
    if live_pool != (params.get("stock_pool_codes") or {}):
        reasons.append("股票池成分已变化")
    # 现行参数快照（run 级组合列 + 各类口径分项）
    try:
        cur = json.loads(build_params_snapshot(
            ps, dividend_mode=dividend_mode,
            stock_pool_ids=portfolio_pool_ids(db, ps),
            fee_reserve_enabled=bool((params.get("fee_reserve_enabled"))),
            bond_t0_enabled=bool(params.get("bond_t0_enabled")),
            bond_lot_enabled=bool(params.get("bond_lot_enabled")),
            adaptive_slippage_enabled=params.get("adaptive_slippage_enabled"),
            slippage_impact_coef=params.get("slippage_impact_coef"),
            volume_limit_enabled=params.get("volume_limit_enabled"),
            volume_limit_ratio=params.get("volume_limit_ratio"),
            equity_cap=params.get("equity_cap"),
            equity_cap_mode=params.get("equity_cap_mode") or "cap",
            capacity_model_version=params.get("capacity_model_version"),
            liquidity_caliber=params.get("liquidity_caliber") or "same_day_bar",
            liquidity_caliber_source=params.get("liquidity_caliber_source") or "default",
            slippage_caliber=params.get("slippage_caliber") or "same_day_bar",
            slippage_caliber_source=params.get("slippage_caliber_source") or "default",
            daily_close_peak_enabled=bool(params.get("daily_close_peak_enabled")),
            daily_loss_basis=params.get("daily_loss_basis") or "equity",
            strategies=live_strats,  # 必须传 ORM 行；传已序列化 dict 会被二次取字段成全 None
            stock_pool_codes=live_pool,
            market_gate_enabled=params.get("market_gate_enabled"),
            gate_summary=params.get("gate_summary"),
            corporate_actions=params.get("corporate_actions"),
            pool_timeline=params.get("pool_timeline"),
            execution=params.get("execution"),
            open_rank=params.get("open_rank"),
            exit_mode=params.get("exit_mode") or "live",
            time_stop_bars=params.get("time_stop_bars"),
            stochastic_slippage_bps=params.get("stochastic_slippage_bps"),
            stochastic_seed=params.get("stochastic_seed"),
            data_start=None,
        ) or "{}")
        # 与 run_backtest 一样，参与率块在 build_params_snapshot 之后单独注入
        from types import SimpleNamespace
        p_req = SimpleNamespace(
            daily_participation_enabled=(params.get("participation") or {}).get("enabled"),
            daily_participation_ratio=(params.get("participation") or {}).get("ratio"),
            participation_bar_share=(params.get("participation") or {}).get("bar_share"),
            participation_bar_volume_factor=(params.get("participation") or {}).get("bar_volume_factor"),
            intraday_granularity=(params.get("participation") or {}).get("granularity"),
            participation_max_days=(params.get("participation") or {}).get("max_days"),
            participation_min_slice_amount=(params.get("participation") or {}).get("min_slice_amount"),
            participation_zero_volume_policy=(params.get("participation") or {}).get("zero_volume_policy"),
            model_fields_set=set(),
        )
        p_cur = resolve_participation(p_req, ps)
        p_cur["model_version"] = PARTICIPATION_MODEL_VERSION
        p_cur["minute_root"] = (
            bts.resolve_minute_root() if p_cur["enabled"] else None)
        cur["participation"] = p_cur
        for key in _GUARD_KEYS:
            # 冻结快照没有的键（旧记录尚无该字段）无法做逐项比对，跳过；
            # 引擎版本常量变化已由 guard_fingerprint 独立覆盖。
            if key not in params or key in _GUARD_IGNORED:
                continue
            old_v, new_v = params.get(key), cur.get(key)
            # source 只是取值来源标记（run/portfolio），生效值已逐项比对
            if key == "participation" and isinstance(old_v, dict) and isinstance(new_v, dict):
                old_v = {k: v for k, v in old_v.items() if k != "source"}
                new_v = {k: v for k, v in new_v.items() if k != "source"}
                # 历史记录冻结时 participation 尚无 zero_volume_policy 键；
                # 现行默认 'fallback_open' 与旧行为等价，不得据此误判口径漂移。
                for ck, default in _PARTICIPATION_COMPAT_DEFAULTS.items():
                    if ck not in old_v and ck in new_v and _guard_equal(new_v[ck], default):
                        new_v.pop(ck)
            if not _guard_equal(old_v, new_v):
                diff = _guard_diff_fields(old_v, new_v)
                reasons.append("组合级口径 %s 已变化%s"
                               % (key, "（%s）" % "、".join(diff[:4]) if diff else ""))
    except Exception:  # noqa: BLE001 - 守卫异常按 fail-closed 处理
        logger.warning("续跑当前配置快照构建失败（按口径变化处理）", exc_info=True)
        reasons.append("当前配置无法完成口径核验")
    return (not reasons), reasons


def check_resume_eligibility(db: Session, record_id: int,
                             new_end_date: Optional[date] = None) -> dict:
    """续跑前置预检（只读）：返回 {ok, reason, info}。供前端弹窗与执行共用。"""
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return {"ok": False, "reason": "回测记录不存在"}
    if rec.status != "completed":
        return {"ok": False, "reason": "仅已完成的回测可续跑，当前状态：%s" % rec.status}
    if any(getattr(rec, k, None) is not None for k in (
            "walk_forward_run_id", "param_perturb_run_id", "run_group_id")):
        return {"ok": False, "reason": "批量任务子回测（walk-forward/参数微扰/拼盘成员）不支持原地续跑"}
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    if ps is None:
        return {"ok": False, "reason": "原组合策略已不存在"}
    params = _json(rec.params_snapshot)
    dividend_mode = params.get("dividend_mode") or "exact"
    ok_guard, reasons = current_config_guard(db, ps, params, dividend_mode)
    if not ok_guard:
        return {"ok": False, "reason": "口径/配置已变化，续跑会混算，请整段重跑：" + "；".join(reasons)}
    cutoff_row = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date.desc())
        .first()
    )
    cutoff = cutoff_row.snap_date if cutoff_row else None
    if cutoff is None:
        return {"ok": False, "reason": "原记录无组合日快照，无法接续"}
    cfg = (load_config() or {}).get("backtest") or {}
    replay_days = max(1, int(cfg.get("resume_replay_trading_days",
                                     DEFAULT_REPLAY_TRADING_DAYS) or DEFAULT_REPLAY_TRADING_DAYS))
    ckpt = load_checkpoint(record_id)
    ckpt_valid = ckpt is not None and ckpt.get("as_of_date") == cutoff.isoformat() \
        and ckpt.get("guard") == guard_fingerprint(params, dividend_mode)
    info = {
        "record_id": record_id,
        "name": rec.name,
        "portfolio_strategy_id": rec.portfolio_strategy_id,
        "start_date": rec.start_date.isoformat(),
        "end_date": rec.end_date.isoformat(),
        "cutoff_date": cutoff.isoformat(),
        "replay_trading_days": 0 if ckpt_valid else replay_days,
        "mode": "checkpoint" if ckpt_valid else "bounded_replay",
        "snapshot_count": (
            db.query(BacktestDailySnapshot)
            .filter_by(backtest_record_id=record_id, target_type="portfolio")
            .count()),
        "trade_count": (
            db.query(BacktestTrade)
            .filter_by(backtest_record_id=record_id).count()),
    }
    if new_end_date is not None:
        if new_end_date <= rec.end_date:
            return {"ok": False, "reason": "新截止日期必须晚于原截止日期 %s" % rec.end_date,
                    "info": info}
        if new_end_date > date.today():
            return {"ok": False, "reason": "截止日期不可在未来（今天 %s）" % date.today(),
                    "info": info}
    return {"ok": True, "reason": None, "info": info}


# ---------------------------------------------------------------- 检查点
def save_checkpoint(db: Session, record_id: int, portfolio: Portfolio,
                    as_of_date: date, params: dict, dividend_mode: str,
                    pending_orders: Optional[List[OrderEvent]] = None,
                    benchmark_data: Optional[dict] = None,
                    extra: Optional[dict] = None) -> None:
    """全量回测完成后落完整引擎状态检查点（原子写，失败只告警不影响主链路）。"""
    try:
        path = _checkpoint_path(record_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        rm = portfolio.risk_manager
        payload = {
            "schema": RESUME_SCHEMA_VERSION,
            "record_id": int(record_id),
            "as_of_date": as_of_date.isoformat(),
            "guard": guard_fingerprint(params, dividend_mode),
            "portfolio": _portfolio_state(portfolio),
            "pending_orders": [_order_to_dict(o) for o in (pending_orders or [])],
            "benchmark_tail": {
                d.isoformat(): _s(v) for d, v in sorted((benchmark_data or {}).items())
                if d >= as_of_date - timedelta(days=CHECKPOINT_BENCHMARK_TAIL_DAYS)
            },
            "extra": extra or {},
            "saved_at": datetime.now().isoformat(timespec="seconds"),
        }
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=str)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 — 检查点只为提速，失败不得影响已完成回测
        logger.warning("[回测#%s] 续跑检查点写入失败（不影响回测结果）",
                       record_id, exc_info=True)


def load_checkpoint(record_id: int) -> Optional[dict]:
    try:
        path = _checkpoint_path(record_id)
        if not path.is_file():
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if int((data or {}).get("schema") or 0) != RESUME_SCHEMA_VERSION:
            return None
        return data
    except (OSError, TypeError, ValueError):
        return None


def _portfolio_state(portfolio: Portfolio) -> dict:
    """序列化 Portfolio 全量内存态（漏项会让检查点续跑与全量重跑分叉）。"""
    positions: Dict[str, dict] = {}
    for ctx in portfolio.strategies:
        bucket: Dict[str, dict] = {}
        for code, pos in ctx.positions.items():
            if pos.quantity == 0 and not pos._lots:
                continue
            bucket[code] = {
                "quantity": int(pos.quantity),
                "avg_cost": _s(pos.avg_cost),
                "highest_price": _s(pos.highest_price),
                "buy_time": _dt(pos.buy_time),
                "first_buy_date": _dt(pos.first_buy_date),
                "strategy_quantity": int(pos.strategy_quantity),
                "strategy_cost": _s(pos.strategy_cost),
                "platform_quantity": int(pos.platform_quantity),
                "add_count": int(pos.add_count),
                "same_day_sellable": bool(pos.same_day_sellable),
                "lot_size": int(pos.lot_size),
                "lots": {k.isoformat(): int(v) for k, v in pos._lots.items()},
            }
        positions[str(ctx.strategy_id)] = bucket
    rm = portfolio.risk_manager

    def _set(vals):
        return sorted([v.isoformat() if isinstance(v, date) else str(v)
                       for v in (vals or [])])

    return {
        "cash": _s(portfolio.account.cash),
        "initial_capital": _s(portfolio.account.initial_capital),
        "strategy_cash": {str(k): _s(v) for k, v in portfolio._strategy_cash.items()},
        "positions": positions,
        "risk": {
            "peak_value": _s(rm.peak_value),
            "prev_close_value": _s(rm.prev_close_value),
            "manual_recovery": bool(rm.manual_recovery),
            "breaker_trigger_date": _dt(rm.breaker_trigger_date),
            "daily_pause_active": bool(rm.daily_pause_active),
            "daily_loss_trigger_date": _dt(rm.daily_loss_trigger_date),
            "consecutive_drawdown_triggers": int(rm.consecutive_drawdown_triggers),
            "circuit_breaker_active": bool(rm.circuit_breaker_active),
            "last_bar_date": _dt(getattr(rm, "_last_bar_date", None)),
            "last_bar_total_value": _s(getattr(rm, "_last_bar_total_value", None)),
            "last_daily_date": _dt(getattr(rm, "_last_daily_date", None)),
            "daily_loss_on_equity_enabled": bool(rm.daily_loss_on_equity_enabled),
        },
        "benchmark_value": _s(getattr(portfolio, "benchmark_value", None)),
        "_bar_equity": _s(getattr(portfolio, "_bar_equity", None)),
        "cash_enhance_last_date": _dt(getattr(portfolio, "_cash_enhance_last_date", None)),
        "budget_committed": {str(k): _s(v) for k, v in getattr(portfolio, "_budget_committed", {}).items()},
        "price_snapshot": {k: _s(v) for k, v in portfolio._price_snapshot.items()},
        "prev_close_snapshot": {k: _s(v) for k, v in getattr(portfolio, "_prev_close_snapshot", {}).items()},
        "valuation_date": _dt(getattr(portfolio, "_valuation_date", None)),
        "price_history": {k: [_s(x) for x in v] for k, v in portfolio._price_history.items()},
        "price_hist_last_t": {k: _dt(v) for k, v in portfolio._price_hist_last_t.items()},
        "risk_cooldown": {"%s|%s" % (sid, code): d.isoformat()
                          for (sid, code), d in (portfolio._risk_cooldown or {}).items()},
        "open_signal_first_seen": {"%s|%s|%s" % (sid, code, d.isoformat()): v.isoformat()
                                   for (sid, code, d), v in
                                   (getattr(portfolio, "_open_signal_first_seen", {}) or {}).items()},
        "open_signal_seen": _set(getattr(portfolio, "_open_signal_seen", None)),
        "ca_disposed": _set(getattr(portfolio, "_ca_disposed", None)),
        "pool_pit_noted_days": _set(getattr(portfolio, "_pool_pit_noted_days", None)),
        "pool_exit_noted": _set(getattr(portfolio, "_pool_exit_noted", None)),
        "ex_div_noted_days": _set(getattr(portfolio, "_ex_div_noted_days", None)),
        "gate_bear_episode": _set(getattr(portfolio, "_gate_bear_episode", None)),
        "suspended_codes": _set(getattr(portfolio, "suspended_codes", None)),
        "ex_dividend_codes": _set(getattr(portfolio, "ex_dividend_codes", None)),
        "ex_dividend_data_ok": getattr(portfolio, "ex_dividend_data_ok", None),
        "sell_scope_skipped": _set(getattr(portfolio, "_sell_scope_skipped", None)),
        "scope_skip_notified": _set(getattr(portfolio, "_scope_skip_notified", None)),
        "sell_scope_authorized": _set(getattr(portfolio, "sell_scope_authorized", None)),
    }


def _restore_portfolio_state(portfolio: Portfolio, state: dict) -> List[OrderEvent]:
    portfolio.account.cash = _dec(state.get("cash"))
    portfolio.account.initial_capital = _dec(state.get("initial_capital"))
    portfolio._strategy_cash = {
        int(k): _dec(v) for k, v in (state.get("strategy_cash") or {}).items()}
    by_strategy = {ctx.strategy_id: ctx for ctx in portfolio.strategies}
    for sid_str, bucket in (state.get("positions") or {}).items():
        ctx = by_strategy.get(int(sid_str))
        if ctx is None:
            continue
        for code, d in bucket.items():
            pos = Position(code, same_day_sellable=bool(d.get("same_day_sellable")),
                           lot_size=int(d.get("lot_size") or 100))
            pos.quantity = int(d.get("quantity") or 0)
            pos.avg_cost = _dec(d.get("avg_cost"))
            pos.highest_price = _dec(d.get("highest_price"))
            pos.buy_time = _pdt(d.get("buy_time"))
            pos.first_buy_date = _pdate(d.get("first_buy_date"))
            pos.strategy_quantity = int(d.get("strategy_quantity") or 0)
            pos.strategy_cost = _dec(d.get("strategy_cost"))
            pos.platform_quantity = int(d.get("platform_quantity") or 0)
            pos.add_count = int(d.get("add_count") or 0)
            pos._lots = {date.fromisoformat(k): int(v)
                         for k, v in (d.get("lots") or {}).items()}
            ctx.positions[code] = pos
        for code in list(ctx.positions):
            if code not in bucket:
                del ctx.positions[code]
    r = state.get("risk") or {}
    rm = portfolio.risk_manager
    rm.peak_value = _dec(r.get("peak_value"))
    rm.prev_close_value = (
        _dec(r["prev_close_value"]) if r.get("prev_close_value") is not None else None)
    rm.manual_recovery = bool(r.get("manual_recovery"))
    rm.breaker_trigger_date = _pdate(r.get("breaker_trigger_date"))
    rm.daily_pause_active = bool(r.get("daily_pause_active"))
    rm.daily_loss_trigger_date = _pdate(r.get("daily_loss_trigger_date"))
    rm.consecutive_drawdown_triggers = int(r.get("consecutive_drawdown_triggers") or 0)
    rm.circuit_breaker_active = bool(r.get("circuit_breaker_active"))
    rm._last_bar_date = _pdate(r.get("last_bar_date"))
    rm._last_bar_total_value = (
        _dec(r["last_bar_total_value"])
        if r.get("last_bar_total_value") is not None else None)
    rm._last_daily_date = _pdate(r.get("last_daily_date"))
    rm.daily_loss_on_equity_enabled = bool(r.get("daily_loss_on_equity_enabled"))
    portfolio.benchmark_value = (
        _dec(state["benchmark_value"]) if state.get("benchmark_value") is not None else None)
    portfolio._bar_equity = (
        _dec(state["_bar_equity"]) if state.get("_bar_equity") is not None else None)
    portfolio._cash_enhance_last_date = _pdate(state.get("cash_enhance_last_date"))
    portfolio._budget_committed = {
        int(k): _dec(v) for k, v in (state.get("budget_committed") or {}).items()}
    portfolio._price_snapshot = {
        k: _dec(v) for k, v in (state.get("price_snapshot") or {}).items()}
    portfolio._prev_close_snapshot = {
        k: _dec(v) for k, v in (state.get("prev_close_snapshot") or {}).items()}
    portfolio._valuation_date = _pdate(state.get("valuation_date"))
    portfolio._price_history = {
        k: [_dec(x) for x in v] for k, v in (state.get("price_history") or {}).items()}
    portfolio._price_hist_last_t = {
        k: _pdt(v) for k, v in (state.get("price_hist_last_t") or {}).items() if v}
    portfolio._risk_cooldown = {}
    for key, val in (state.get("risk_cooldown") or {}).items():
        sid_str, _, code = str(key).partition("|")
        d = _pdate(val)
        if code and d:
            try:
                portfolio._risk_cooldown[(int(sid_str), code)] = d
            except (TypeError, ValueError):
                continue
    portfolio._open_signal_first_seen = {}
    for key, val in (state.get("open_signal_first_seen") or {}).items():
        parts = str(key).split("|", 2)
        if len(parts) != 3:
            continue
        try:
            portfolio._open_signal_first_seen[(int(parts[0]), parts[1], date.fromisoformat(parts[2]))] = date.fromisoformat(val)
        except (TypeError, ValueError):
            continue
    portfolio._open_signal_seen = set(state.get("open_signal_seen") or [])
    portfolio._ca_disposed = set(state.get("ca_disposed") or [])
    portfolio._pool_pit_noted_days = set(state.get("pool_pit_noted_days") or [])
    portfolio._pool_exit_noted = set(state.get("pool_exit_noted") or [])
    portfolio._ex_div_noted_days = set(state.get("ex_div_noted_days") or [])
    portfolio._gate_bear_episode = set(state.get("gate_bear_episode") or [])
    portfolio.suspended_codes = frozenset(state.get("suspended_codes") or [])
    portfolio.ex_dividend_codes = frozenset(state.get("ex_dividend_codes") or [])
    portfolio.ex_dividend_data_ok = state.get("ex_dividend_data_ok")
    portfolio._sell_scope_skipped = set(state.get("sell_scope_skipped") or [])
    portfolio._scope_skip_notified = set(state.get("scope_skip_notified") or [])
    portfolio.sell_scope_authorized = set(state.get("sell_scope_authorized") or [])
    return [_order_from_dict(d) for d in (state.get("pending_orders") or [])]


# ---------------------------------------------------------------- 请求还原
def _req_from_params(rec: BacktestRecord, params: dict):
    """从 record + 冻结 params_snapshot 还原与 BacktestRequest 同属性的请求对象。"""
    from types import SimpleNamespace
    data = {
        "portfolio_strategy_id": rec.portfolio_strategy_id,
        "name": rec.name,
        "start_date": rec.start_date,
        "end_date": rec.end_date,
        "dividend_mode": params.get("dividend_mode") or "exact",
        "evaluation_profile": rec.evaluation_profile or "absolute",
        "is_oos_gate_enabled": bool(rec.is_oos_gate_enabled),
        "oos_gate_min_ratio": float(rec.oos_gate_min_ratio or 0.5),
        "fee_reserve_enabled": bool(params.get("fee_reserve_enabled")),
        "bond_t0_enabled": bool(params.get("bond_t0_enabled")),
        "bond_lot_enabled": bool(params.get("bond_lot_enabled")),
        "adaptive_slippage_enabled": params.get("adaptive_slippage_enabled"),
        "slippage_impact_coef": params.get("slippage_impact_coef"),
        "volume_limit_enabled": params.get("volume_limit_enabled"),
        "volume_limit_ratio": params.get("volume_limit_ratio"),
        "equity_cap": params.get("equity_cap"),
        "equity_cap_mode": params.get("equity_cap_mode"),
        "capacity_model": "sqrt" if str(params.get("capacity_model_version") or "").startswith("sqrt") else "linear",
        "capacity_impact_k": None,
        "capacity_daily_ratio_small": None,
        "capacity_daily_ratio_large": None,
        "capacity_5d_ratio_small": None,
        "capacity_5d_ratio_large": None,
        "capacity_large_turnover": None,
        "capacity_impact_base": None,
        "capacity_impact_cap": None,
        "capacity_slice_ttl_bars": None,
        "capacity_volume_caliber": None,
        "liquidity_caliber": params.get("liquidity_caliber"),
        "slippage_caliber": params.get("slippage_caliber"),
        "limit_fill_enabled": bool((params.get("execution") or {}).get("limit_fill_enabled")),
        "daily_participation_enabled": (params.get("participation") or {}).get("enabled"),
        "daily_participation_ratio": (params.get("participation") or {}).get("ratio"),
        "participation_bar_share": (params.get("participation") or {}).get("bar_share"),
        "participation_bar_volume_factor": (params.get("participation") or {}).get("bar_volume_factor"),
        "intraday_granularity": (params.get("participation") or {}).get("granularity"),
        "participation_max_days": (params.get("participation") or {}).get("max_days"),
        "participation_min_slice_amount": (params.get("participation") or {}).get("min_slice_amount"),
        "participation_zero_volume_policy": (params.get("participation") or {}).get("zero_volume_policy"),
        "daily_close_peak_enabled": bool(params.get("daily_close_peak_enabled")),
        "daily_loss_basis": params.get("daily_loss_basis"),
        "market_gate_enabled": params.get("market_gate_enabled"),
        "industry_settings": None,
        "max_order_amount": None,
        "execution_profile": (params.get("execution") or {}).get("profile"),
        "partial_fill_enabled": (params.get("execution") or {}).get("partial_fill_enabled"),
        "first_bar_no_fill": (params.get("execution") or {}).get("first_bar_no_fill"),
        "loan_model_plan": None,
        "cash_outlet_plan": None,
        "gate_release_plan": None,
        "pool_pit_enabled": (params.get("pool_timeline") or {}).get("enabled"),
        "pairing_plan_id": None,
        "exit_mode": params.get("exit_mode") or "live",
        "time_stop_bars": params.get("time_stop_bars"),
        "model_fields_set": set(),
    }
    return SimpleNamespace(**data)


# ---------------------------------------------------------------- 有界回放起点重建
def _historical_trading_dates(db: Session, record_id: int) -> List[date]:
    rows = (
        db.query(BacktestDailySnapshot.snap_date)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    return [r[0] for r in rows]


def _replay_start_date(trading_dates: List[date], cutoff: date,
                       replay_days: int) -> Tuple[date, Optional[date]]:
    """按历史快照交易日序列回看 N 个交易日；返回 (replay_start, seed_date)。"""
    if cutoff not in trading_dates:
        raise ValueError("截止基准日 %s 不在原记录快照序列内" % cutoff)
    idx = trading_dates.index(cutoff)
    start_idx = max(0, idx - max(1, int(replay_days)))
    replay_start = trading_dates[start_idx]
    seed_date = trading_dates[start_idx - 1] if start_idx > 0 else None
    return replay_start, seed_date


def _rebuild_seed_from_db(db: Session, record_id: int, ps: PortfolioStrategy,
                          seed_date: Optional[date]) -> dict:
    """从历史快照 + 全量成交重建 seed_date 收盘时的账本状态。

    - 现金/策略现金：直接取 seed_date 的快照列（精确到分）。
    - 持仓：用全量 backtest_trades 经 Position.apply_trade 重放至 seed_date，
      再按 seed_date 快照的 quantity/cost_value 校准数量与成本（吸收公司行为
      送转/除权带来的非成交调整），并保留重放得到的买入日/T+1 分桶/加仓次数。
    - highest_price：重放成交价 + 历史快照 close（market_value/quantity）的
      最大值；回放段会在此基础上按 bar 继续抬峰。
    - 风控峰值/昨收/冷静期：全期快照总市值峰值 + 成交信号冷静期。
    """
    if seed_date is None:
        raise ValueError("历史快照不足，无法定位回放起点前一日")
    snap = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio",
                   snap_date=seed_date)
        .first()
    )
    if snap is None:
        raise ValueError("缺失 %s 的组合快照" % seed_date)
    pos_rows = json.loads(snap.positions_json or "[]")
    strat_snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="strategy",
                   snap_date=seed_date)
        .all()
    )
    trades = (
        db.query(BacktestTrade)
        .filter_by(backtest_record_id=record_id)
        .filter(BacktestTrade.bar_time < datetime.combine(
            seed_date + timedelta(days=1), datetime.min.time()))
        .order_by(BacktestTrade.bar_time, BacktestTrade.id)
        .all()
    )
    # 1) 逐笔重放，得到买日/_lots/加仓次数/最高成交价
    rebuilt: Dict[int, Dict[str, Position]] = {}
    for t in trades:
        ctx_bucket = rebuilt.setdefault(int(t.strategy_id), {})
        pos = ctx_bucket.get(t.stock_code)
        if pos is None:
            pos = Position(t.stock_code)
            ctx_bucket[t.stock_code] = pos
        ev = TradeEvent(
            strategy_id=int(t.strategy_id),
            portfolio_id=int(ps.id),
            stock_code=t.stock_code,
            trade_type=TradeType(t.trade_type),
            signal_type=SignalType(t.signal_type) if t.signal_type else None,
            price=_dec(t.price),
            quantity=int(t.quantity),
            amount=_dec(t.amount),
            commission=_dec(t.commission),
            stamp_duty=_dec(t.stamp_duty),
            transfer_fee=_dec(getattr(t, "transfer_fee", 0) or 0),
            trade_time=t.bar_time,
        )
        pos.apply_trade(ev)

    # 2) 历史收盘价序列（只取持仓相关代码，扫描快照 JSON，成本极低）
    hist_closes: Dict[str, List[Tuple[date, Decimal]]] = {}
    all_snaps = (
        db.query(BacktestDailySnapshot.snap_date, BacktestDailySnapshot.positions_json)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    for d, raw in all_snaps:
        if d > seed_date or not raw:
            continue
        for row in json.loads(raw or "[]"):
            q = int(row.get("quantity") or 0)
            mv = row.get("market_value")
            if q > 0 and mv is not None:
                px = _dec(mv) / q
                if px > 0:
                    hist_closes.setdefault(row["stock_code"], []).append((d, px))

    positions: Dict[str, dict] = {}
    for row in pos_rows:
        code = row.get("stock_code")
        qty = int(row.get("quantity") or 0)
        if not code or qty <= 0:
            continue
        cost_value = _dec(row.get("cost_value"))
        avg_cost = cost_value / qty if qty else Decimal("0")
        sellable = int(row.get("sellable_quantity") or 0)
        # 从重放持仓挑对应策略（快照无 strategy_id：单策略取唯一桶，多策略按 code 合并）
        candidates = [
            p for bucket in rebuilt.values()
            for p in bucket.values() if p.stock_code == code
        ]
        ref = next((p for p in candidates if p.quantity > 0), None)
        highest = max(
            [avg_cost]
            + [p.highest_price for p in candidates if p.highest_price]
            + [px for _d, px in hist_closes.get(code, [])]
        )
        # T+1 分桶按快照 sellable_quantity 校准：不可卖部分归到最后买入日
        lots = dict(ref._lots) if ref is not None else {}
        total_lots = sum(lots.values())
        if total_lots != qty and lots:
            scale = Decimal(qty) / Decimal(total_lots)
            lots = {d: max(0, int(v * scale)) for d, v in lots.items()}
            diff = qty - sum(lots.values())
            if diff and lots:
                last_d = max(lots)
                lots[last_d] = max(0, lots[last_d] + diff)
        if not lots:
            lots = {seed_date: sellable}
        first_buy_date = (ref.first_buy_date if ref is not None else None) or min(lots)
        buy_dt = (ref.buy_time if ref is not None else None) or datetime.combine(
            first_buy_date, datetime.min.time())
        positions[code] = {
            "quantity": qty,
            "avg_cost": avg_cost,
            "highest_price": highest,
            "buy_time": buy_dt,
            "first_buy_date": first_buy_date,
            "strategy_quantity": qty,
            "strategy_cost": cost_value,
            "platform_quantity": qty,
            "add_count": int(ref.add_count) if ref is not None else 0,
            "same_day_sellable": True,
            "lot_size": 100,
            "lots": {d.isoformat(): int(v) for d, v in lots.items() if v > 0},
        }
    # 3) 风控/冷静期
    peak = max(
        [_dec(s.total_value) for s in (
            db.query(BacktestDailySnapshot)
            .filter_by(backtest_record_id=record_id, target_type="portfolio")
            .filter(BacktestDailySnapshot.snap_date <= seed_date)
            .all()
        )] or [_dec(snap.total_value)]
    )
    prev_close_row = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .filter(BacktestDailySnapshot.snap_date < seed_date)
        .order_by(BacktestDailySnapshot.snap_date.desc())
        .first()
    )
    cooldown = {}
    for t in trades:
        sig = getattr(t.signal_type, "value", t.signal_type) or ""
        if (t.trade_type or "").upper() == "SELL" and str(sig).upper() in _RISK_COOLDOWN_SIGNALS:
            key = "%s|%s" % (t.strategy_id, t.stock_code)
            d = t.bar_time.date()
            if key not in cooldown or d > _pdate(cooldown[key]):
                cooldown[key] = d.isoformat()
    # 策略现金：单策略按组合快照现金，多策略按 strategy 快照 cash 列
    strategy_cash = {str(s.target_id): _s(s.cash) for s in strat_snaps}
    if not strategy_cash and rebuilt:
        strategy_cash = {str(k): _s(_dec(snap.cash)) for k in rebuilt}
    return {
        "cash": _s(_dec(snap.cash)),
        "initial_capital": _s(_dec(snap.total_value)),
        "strategy_cash": strategy_cash,
        "positions": {"0": positions},  # _restore 按 strategy_id 归位
        "risk": {
            "peak_value": _s(peak),
            "prev_close_value": _s(_dec(prev_close_row.total_value)) if prev_close_row else None,
            "manual_recovery": False,
            "breaker_trigger_date": None,
            "daily_pause_active": False,
            "daily_loss_trigger_date": None,
            "consecutive_drawdown_triggers": 0,
            "circuit_breaker_active": False,
            "last_bar_date": seed_date.isoformat(),
            "last_bar_total_value": _s(_dec(snap.total_value)),
            "last_daily_date": seed_date.isoformat(),
            "daily_loss_on_equity_enabled": True,
        },
        "price_snapshot": {
            code: _s(_dec(row.get("market_value")) / qty)
            for row in pos_rows
            for code, qty in [(row.get("stock_code"), int(row.get("quantity") or 0))]
            if code and qty > 0 and row.get("market_value") is not None
        },
        "risk_cooldown": cooldown,
    }


def _apply_run_overrides(portfolio: Portfolio, req, ps: PortfolioStrategy,
                         dividend_mode: str, gate_enabled, industry_settings: dict,
                         exec_flags: dict, p_cfg: dict, capacity_model: str,
                         capacity_params: dict, ca_timeline, ca_snapshot: dict,
                         pit_timeline, exact_mode: bool, effective_flags: dict) -> None:
    """把回测 run 级配置装到 Portfolio（与 run_backtest 同口径）。"""
    if ca_timeline is not None and len(ca_timeline):
        portfolio.corporate_timeline = ca_timeline
        portfolio.corporate_actions_enabled = True
        portfolio.dividend_reinvest_enabled = ca_snapshot["dividend_reinvest_enabled"]
        portfolio.suspension_dispose_days = ca_snapshot["suspension_dispose_days"]
        portfolio.delist_force_close_enabled = ca_snapshot["delist_force_close_enabled"]
        if exact_mode:
            portfolio.corporate_action_mode = "backtest_raw"
    if pit_timeline is not None and len(pit_timeline):
        portfolio.pool_timeline = pit_timeline
        portfolio.pool_pit_enabled = True
    executive = exec_flags
    if executive.get("profile") == PROFILE_REALISTIC:
        portfolio.price_limit_check_enabled = True
        portfolio.volume_limit_enabled = bool(effective_flags["volume_limit_enabled"])
        if effective_flags.get("volume_limit_ratio") is not None:
            portfolio.volume_limit_ratio = _dec(effective_flags["volume_limit_ratio"])
        portfolio.adaptive_slippage_enabled = bool(effective_flags["adaptive_slippage_enabled"])
    portfolio.fee_reserve_enabled = bool(req.fee_reserve_enabled)
    portfolio.bond_t0_enabled = bool(req.bond_t0_enabled)
    portfolio.bond_lot_enabled = bool(req.bond_lot_enabled)
    apply_strategy_exit_mode(portfolio, req.exit_mode, req.time_stop_bars)
    portfolio.risk_manager.daily_loss_on_equity_enabled = (
        (req.daily_loss_basis or getattr(ps, "daily_loss_basis", None) or "equity") != "initial")
    if req.adaptive_slippage_enabled is not None:
        portfolio.adaptive_slippage_enabled = bool(req.adaptive_slippage_enabled)
    if req.slippage_impact_coef is not None:
        portfolio.slippage_impact_coef = _dec(req.slippage_impact_coef)
    if req.volume_limit_enabled is not None:
        portfolio.volume_limit_enabled = bool(req.volume_limit_enabled)
    if req.volume_limit_ratio is not None:
        portfolio.volume_limit_ratio = _dec(req.volume_limit_ratio)
    if req.equity_cap is not None:
        portfolio.equity_cap = _dec(req.equity_cap)
    portfolio.equity_cap_mode = req.equity_cap_mode or portfolio_settings.get_equity_cap_mode(ps.id)
    portfolio.configure_industry(industry_settings)
    portfolio.target_utilization = getattr(ps, "target_utilization", None)
    portfolio.capacity_model = capacity_model
    if capacity_model == "sqrt":
        for k, v in capacity_params.items():
            setattr(portfolio, k, v)
    portfolio.pending_risk_close_enabled = pending_risk_close_enabled()
    portfolio.daily_participation_enabled = bool(p_cfg["enabled"])
    portfolio.daily_participation_ratio = _dec(p_cfg["ratio"])
    portfolio.participation_bar_share = _dec(p_cfg["bar_share"])
    portfolio.participation_bar_volume_factor = _dec(p_cfg["bar_volume_factor"])
    portfolio.intraday_granularity = p_cfg["granularity"]
    portfolio.participation_max_days = int(p_cfg["max_days"])
    portfolio.participation_min_slice_amount = _dec(p_cfg["min_slice_amount"])
    if p_cfg["enabled"]:
        portfolio.participation_zero_volume_policy = p_cfg["zero_volume_policy"]
    portfolio.minute_root = bts.resolve_minute_root() if p_cfg["enabled"] else None


# ---------------------------------------------------------------- 续跑主流程
def run_resume(db: Session, record_id: int, new_end_date: date,
               replay_days: Optional[int] = None) -> dict:
    """原地延长一条已完成回测：只算新增时期并追加，返回续跑摘要。

    失败/取消时原记录保持 completed + 原 end_date，不写任何部分结果。
    """
    t0 = time.monotonic()
    pre = check_resume_eligibility(db, record_id, new_end_date)
    if not pre["ok"]:
        return {"status": "failed", "error": pre["reason"]}
    info = pre["info"]
    rec = db.get(BacktestRecord, record_id)
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    params = _json(rec.params_snapshot)
    req = _req_from_params(rec, params)
    dividend_mode = req.dividend_mode
    if dividend_mode == "dual":
        accounting_mode, signal_mode = "back", "none"
    else:
        accounting_mode = signal_mode = dividend_mode
    exact_mode = dividend_mode == "exact"
    cutoff = date.fromisoformat(info["cutoff_date"])
    strategies = (
        db.query(Strategy).filter_by(portfolio_id=ps.id).order_by(Strategy.id).all()
    )
    cfg = (load_config() or {}).get("backtest") or {}
    _replay_days = int(replay_days or cfg.get("resume_replay_trading_days",
                                             DEFAULT_REPLAY_TRADING_DAYS))
    ckpt = load_checkpoint(record_id)
    guard = guard_fingerprint(params, dividend_mode)
    ckpt_valid = (ckpt is not None
                  and ckpt.get("as_of_date") == cutoff.isoformat()
                  and ckpt.get("guard") == guard)
    replay_dates = _historical_trading_dates(db, record_id)
    if ckpt_valid:
        mode = "checkpoint"
        engine_start = cutoff + timedelta(days=1)
        seed_date = cutoff
        seed_payload = ckpt["portfolio"]
        initial_pending = [_order_from_dict(d) for d in (ckpt.get("pending_orders") or [])]
    else:
        mode = "bounded_replay"
        engine_start, seed_date = _replay_start_date(replay_dates, cutoff, _replay_days)
        seed_payload = _rebuild_seed_from_db(db, record_id, ps, seed_date)
        initial_pending = []
    # 数据取数起点 = engine_start（build_klines 会自动加公式预热段）
    data_start = engine_start
    _p_cfg = resolve_participation(req, ps)
    capacity_model = "sqrt" if req.capacity_model == "sqrt" else "linear"
    capacity_params = resolve_capacity_effective(req, ps)
    _industry_settings = portfolio_settings.apply_industry_overrides(
        portfolio_settings.get_industry_settings(ps.id), req.industry_settings)
    gate_enabled = gate_enabled_for(ps, strategies, req.market_gate_enabled)
    ca_enabled = bool(getattr(ps, "corporate_actions_enabled", False)) or exact_mode
    ca_timeline = build_corporate_timeline(db, rec.start_date, new_end_date) if ca_enabled else None
    ca_snapshot = {
        "version": CORPORATE_ACTION_VERSION,
        "enabled": ca_enabled,
        "forced_by_exact_mode": exact_mode,
        "dividend_reinvest_enabled": bool(getattr(ps, "dividend_reinvest_enabled", False)) if ca_enabled else False,
        "suspension_dispose_days": int(getattr(ps, "suspension_dispose_days", 0) or 0) if ca_enabled else 0,
        "delist_force_close_enabled": bool(getattr(ps, "delist_force_close_enabled", False)) if ca_enabled else False,
        "event_count": len(ca_timeline) if ca_timeline is not None else 0,
        "events_digest": ca_timeline.digest() if ca_timeline is not None and len(ca_timeline) else None,
    }
    pit_enabled = resolve_pool_pit_enabled(ps, req)
    pit_timeline = build_pool_timeline(db, ps, new_end_date) if pit_enabled else None
    _signal_universe = set(_pool_stocks(ps, db, include_historical=True)) if pit_enabled else None
    _eff_volume = (
        bool(req.volume_limit_enabled) if req.volume_limit_enabled is not None
        else bool(getattr(ps, "volume_limit_enabled", False)))
    _eff_volume_ratio = (
        req.volume_limit_ratio if req.volume_limit_ratio is not None
        else getattr(ps, "volume_limit_ratio", None))
    _eff_adaptive = (
        bool(req.adaptive_slippage_enabled) if req.adaptive_slippage_enabled is not None
        else bool(getattr(ps, "adaptive_slippage_enabled", False)))
    _eff_coef = (
        req.slippage_impact_coef if req.slippage_impact_coef is not None
        else getattr(ps, "slippage_impact_coef", None))
    exec_flags = expand_profile(req.execution_profile, {
        "partial_fill_enabled": req.partial_fill_enabled,
        "first_bar_no_fill": req.first_bar_no_fill,
    })
    liquidity_caliber, liquidity_source = resolve_liquidity_caliber(req, ps)
    slippage_caliber, slippage_source = resolve_slippage_caliber(req, ps)
    exec_flags["liquidity_caliber"] = liquidity_caliber
    exec_flags["slippage_caliber"] = slippage_caliber
    _stoch_bps, _stoch_seed = resolve_stochastic_slippage(cfg, req)
    exec_flags["stochastic_slippage_bps"] = float(_stoch_bps)
    exec_flags["stochastic_seed"] = _stoch_seed
    if req.limit_fill_enabled:
        exec_flags["limit_fill_enabled"] = True
    effective_flags = overlay_effective_flags(
        exec_flags,
        price_limit_check_enabled=bool(getattr(ps, "price_limit_check_enabled", True)),
        volume_limit_enabled=_eff_volume,
        volume_limit_ratio=_eff_volume_ratio,
        adaptive_slippage_enabled=_eff_adaptive,
        daily_close_peak_enabled=bool(req.daily_close_peak_enabled),
    )
    exec_flags["effective_flags"] = effective_flags
    # 全链路同样遵守实盘占用守卫与安全 preflight
    live_busy = live_tq_occupancy_reason()
    if live_busy:
        return {"status": "failed", "error": live_busy}
    from core.services.security_guard import security_preflight
    _sec = security_preflight(db)
    if _sec is not None:
        return {"status": "failed", "error": _sec[1]}
    cancel_event = backtest_cancel.register([record_id])

    try:
        _log = lambda m: logger.info("[续跑#%s] %s", record_id, m)
        _log("口径守卫通过，mode=%s，cutoff=%s，engine_start=%s，new_end=%s"
             % (mode, cutoff, engine_start, new_end_date))
        _progress_start(record_id, mode=mode, cutoff=cutoff,
                        engine_start=engine_start, new_end=new_end_date)
        _t_stage = time.monotonic()
        portfolio = _assemble_portfolio(
            ps, strategies, db, enable_manual_recovery=False,
            signal_universe=_signal_universe)
        _apply_run_overrides(
            portfolio, req, ps, dividend_mode, gate_enabled, _industry_settings,
            exec_flags, _p_cfg, capacity_model, capacity_params,
            ca_timeline, ca_snapshot, pit_timeline, exact_mode, effective_flags)
        # 灌回接缝状态：检查点严格恢复；有界回放用 seed_date 重建
        if mode == "checkpoint":
            restored_pending = _restore_portfolio_state(portfolio, seed_payload)
            initial_pending = restored_pending or initial_pending
        else:
            # 重建持仓按策略归位（单策略取自身 id，多策略按代码分配）
            by_sid = {ctx.strategy_id: ctx for ctx in portfolio.strategies}
            default_ctx = portfolio.strategies[0] if portfolio.strategies else None
            pos_by_sid = seed_payload.get("positions") or {}
            fallback = pos_by_sid.get("0") or {}
            for sid, ctx in by_sid.items():
                bucket = pos_by_sid.get(str(sid)) or fallback
                for code, d in bucket.items():
                    pos = Position(code, same_day_sellable=bool(d.get("same_day_sellable")),
                                   lot_size=int(d.get("lot_size") or 100))
                    pos.quantity = int(d.get("quantity") or 0)
                    pos.avg_cost = _dec(d.get("avg_cost"))
                    pos.highest_price = _dec(d.get("highest_price"))
                    pos.buy_time = _pdt(d.get("buy_time"))
                    pos.first_buy_date = _pdate(d.get("first_buy_date"))
                    pos.strategy_quantity = int(d.get("strategy_quantity") or 0)
                    pos.strategy_cost = _dec(d.get("strategy_cost"))
                    pos.platform_quantity = int(d.get("platform_quantity") or 0)
                    pos.add_count = int(d.get("add_count") or 0)
                    pos._lots = {date.fromisoformat(k): int(v)
                                 for k, v in (d.get("lots") or {}).items()}
                    ctx.positions[code] = pos
            # 灌入现金/风控/冷静期等其余状态
            rest = {k: v for k, v in seed_payload.items() if k != "positions"}
            _restore_portfolio_state(portfolio, rest)
        _log("接缝状态灌回完成（%.1fs）" % (time.monotonic() - _t_stage))
        _progress_update(record_id, stage="guard", stage_status="done",
                         elapsed=time.monotonic() - _t_stage,
                         detail="%s，起算 %s" % (mode, engine_start))
        _progress_update(record_id, stage="klines", stage_status="running")
        _t_stage = time.monotonic()
        _kl_kwargs = {"pool_codes": sorted(_signal_universe)} if pit_enabled else {}
        dq_stats: dict = {}
        klines_full = bts.build_klines(
            ps, data_start, new_end_date, db, dividend_mode=accounting_mode,
            stats=dq_stats, **_kl_kwargs)
        # 完整性闸：与全量同口径（分母为请求股票数）
        pool_codes = _pool_stocks(ps, db)
        _requested = sorted(_signal_universe) if pit_enabled else pool_codes
        _got = len(_requested) - len([c for c in _requested if c not in (klines_full or {})])
        if _requested and _got and _got / len(_requested) < bts.MIN_DATA_COMPLETENESS_RATIO:
            msg = bts.DATA_INCOMPLETE_MESSAGE % (len(_requested), _got)
            _progress_update(record_id, status="failed", error=msg)
            return {"status": "failed", "error": msg}
        _log("行情取数完成 %d 只（%.1fs）" % (len(klines_full), time.monotonic() - _t_stage))
        _progress_update(record_id, stage="klines", stage_status="done",
                         elapsed=time.monotonic() - _t_stage,
                         detail="%d 只（%s ~ %s）" % (len(klines_full), data_start, new_end_date))
        _progress_update(record_id, stage="signals", stage_status="running")
        _t_stage = time.monotonic()
        signal_diagnostics: dict = {}
        signal_cache = build_signal_cache(
            ps, klines_full, db, start=engine_start,
            diagnostics=signal_diagnostics, dividend_mode=signal_mode,
            signal_universe=_signal_universe)
        signal_warnings = build_signal_warnings(
            db, strategies, signal_cache, signal_diagnostics)
        klines = _slice_klines_from(klines_full, engine_start)
        if not klines:
            return {"status": "failed",
                    "error": "新增区间 %s ~ %s 未取到任何行情数据，原记录未改动"
                             % (engine_start, new_end_date)}
        # 基准/门控/行业/市场状态跟踪器：按取数窗口构建（含预热）
        regime_enabled = any(getattr(s, "regime_filter_enabled", False) for s in strategies)
        benchmark_code = getattr(ps, "benchmark_index", None) or bts.DEFAULT_BENCHMARK_CODE
        bench_start = engine_start - timedelta(days=620)
        if regime_enabled:
            regime_closes = build_index_close_series(
                [benchmark_code], bench_start, new_end_date,
                dividend_mode=accounting_mode).get(benchmark_code, {})
            benchmark_data = {d: c for d, c in regime_closes.items()
                              if engine_start <= d <= new_end_date}
        else:
            regime_closes = {}
            benchmark_data = build_benchmark_data(
                ps, engine_start, new_end_date, db, dividend_mode=accounting_mode)
        # 历史快照已落 benchmark_value，接缝前日期直接补入（供 gate/regime 预热）
        for s in (db.query(BacktestDailySnapshot)
                  .filter_by(backtest_record_id=record_id, target_type="portfolio")
                  .filter(BacktestDailySnapshot.snap_date >= bench_start)
                  .filter(BacktestDailySnapshot.snap_date < engine_start)
                  .all()):
            if s.benchmark_value is not None:
                benchmark_data.setdefault(s.snap_date, _dec(s.benchmark_value))
                regime_closes.setdefault(s.snap_date, _dec(s.benchmark_value))
        gate_tracker = build_gate_tracker(
            ps, bench_start if gate_enabled else engine_start,
            new_end_date, enabled=gate_enabled)
        industry_tracker = (
            build_industry_tracker(engine_start, new_end_date)
            if portfolio_settings.industry_data_needed(_industry_settings) else None)
        regime_tracker = None
        if regime_enabled:
            regime_tracker = bts.CausalRegimeTracker()
            regime_tracker.feed_history(
                {d: c for d, c in regime_closes.items() if d < engine_start})
        # prev_close_by_day 用含预热段的 klines_full 预计算，避免首根 bar 缺前收
        prev_close_by_day = build_prev_close_by_day(
            klines_full,
            corporate_timeline=getattr(portfolio, "corporate_timeline", None),
            adjust_ex_rights=(getattr(portfolio, "corporate_action_mode", "") == "backtest_raw"))
        _log("信号缓存/基准/门控完成（%.1fs）" % (time.monotonic() - _t_stage))
        _progress_update(record_id, stage="signals", stage_status="done",
                         elapsed=time.monotonic() - _t_stage,
                         detail="基准/门控/行业/前收已就绪")
        _progress_update(record_id, stage="engine", stage_status="running",
                         detail="%s ~ %s（回放段不落库）" % (engine_start, new_end_date),
                         percent=0)
        _t_stage = time.monotonic()
        engine = BacktestEngine()
        result = engine.run(
            portfolio,
            klines=klines,
            signal_cache=signal_cache,
            benchmark_data=benchmark_data,
            regime_tracker=regime_tracker,
            gate_tracker=gate_tracker,
            industry_tracker=industry_tracker,
            daily_close_peak_enabled=bool(req.daily_close_peak_enabled),
            initial_pending_orders=initial_pending,
            stock_names=_pool_stock_names(ps, db),
            prev_close_by_day=prev_close_by_day,
            pending_order_max_days=int(cfg.get("pending_order_max_days", 20)),
            run_options=exec_flags,
            on_progress=lambda pct: _progress_update(
                record_id, stage="engine", stage_status="running", percent=pct),
            cancel_check=cancel_event.is_set,
        )
        if result.get("canceled"):
            _progress_update(record_id, status="failed", error="用户取消续跑，原记录未改动")
            return {"status": "failed", "error": "用户取消续跑，原记录未改动",
                    "canceled": True}
        _log("引擎回放完成（%.1fs）" % (time.monotonic() - _t_stage))
        _progress_update(record_id, stage="engine", stage_status="done",
                         elapsed=time.monotonic() - _t_stage, percent=100,
                         detail="%s ~ %s" % (engine_start, new_end_date))
        _progress_update(record_id, stage="persist", stage_status="running")
        _t_stage = time.monotonic()
        # ---- 只保留 date > cutoff 的新增结果 ----
        delta = {
            "trades": [t for t in result.get("trades") or []
                       if t.trade_time.date() > cutoff],
            "snapshots": [s for s in result.get("snapshots") or []
                          if s["snap_date"] > cutoff],
            "strategy_snapshots": {
                sid: [s for s in snaps if s["snap_date"] > cutoff]
                for sid, snaps in (result.get("strategy_snapshots") or {}).items()
            },
            "decisions": [d for d in result.get("decisions") or []
                          if d.get("bar_time") and d["bar_time"].date() > cutoff],
        }
        if not delta["snapshots"]:
            msg = ("新增区间 %s ~ %s 无新交易日快照（行情未落盘），原记录未改动"
                   % (cutoff + timedelta(days=1), new_end_date))
            _progress_update(record_id, status="failed", error=msg)
            return {"status": "failed", "error": msg}
        # ---- 追加写库（同一事务） ----
        # _persist_result 会无条件插入 evaluations/strategy_evaluations 两行；
        # 续跑只追加新增段，评估必须留给后面按全期快照重算，绝不在这里传评估键。
        bts._persist_result(db, record_id, ps.id, delta, strategies, ps.initial_capital,
                           write_evaluations=False)
        _log("新增结果落库完成：%d 快照 / %d 成交 / %d 决策（本段 %.1fs，累计 %.1fs）"
             % (len(delta["snapshots"]), len(delta["trades"]),
                len(delta["decisions"]), time.monotonic() - _t_stage,
                time.monotonic() - t0))
        _progress_update(record_id, stage="persist", stage_status="done",
                         elapsed=time.monotonic() - _t_stage,
                         detail="%d 快照 / %d 成交 / %d 决策"
                         % (len(delta["snapshots"]), len(delta["trades"]),
                            len(delta["decisions"])))
        _progress_update(record_id, stage="evaluation", stage_status="running")
        _t_stage = time.monotonic()
        warnings = []
        already = set(json.loads(rec.warnings_json or "[]"))
        for w in (signal_warnings or []):
            if w not in already:
                warnings.append(w)
        warnings.append(
            "回测续跑（%s）：起始日 %s 不变，截止日由 %s 延至 %s；%s"
            % (mode, rec.start_date, rec.end_date, new_end_date,
               "从完整引擎检查点精确恢复" if mode == "checkpoint" else
               "由历史快照+成交重建 %s 收盘账本，并回放 %s 起 %s 个交易日恢复在途单/风控状态"
               % (seed_date, engine_start, max(1, len([d for d in replay_dates if engine_start <= d <= cutoff])))))
        rec.warnings_json = json.dumps(
            list(already) + warnings, ensure_ascii=False) if (already or warnings) else None
        # 数据质量：保留原窗口汇总，附本次续跑窗口
        try:
            dq_old = json.loads(rec.data_quality_json or "{}")
        except (TypeError, ValueError):
            dq_old = {}
        dq_old["resume_window"] = {
            "version": DATA_QUALITY_VERSION,
            "window": {"start": engine_start.isoformat(), "end": new_end_date.isoformat()},
            "mode": mode,
            "summary": summarize_data_quality(
                dq_stats, klines_full, _requested, engine_start, new_end_date),
        }
        rec.data_quality_json = json.dumps(dq_old, ensure_ascii=False, default=str)
        rec.end_date = new_end_date
        rec.error_message = None
        db.commit()
        # 全期评估 + 日收益/累计收益重算（非致命，异常不影响已提交的新增段）
        try:
            ev_res = recompute_evaluation(db, record_id)
            if isinstance(ev_res, dict) and ev_res.get("status") != "ok":
                logger.warning("[续跑#%s] 全期评估重算异常：%s", record_id, ev_res)
        except Exception:
            db.rollback()
            logger.warning("[续跑#%s] 全期评估重算异常（新增结果不受影响）",
                           record_id, exc_info=True)
        # 派生分析用全期快照（与 run_backtest 一致：异常只告警，不回滚已落地结果）
        all_snaps = (
            db.query(BacktestDailySnapshot)
            .filter_by(backtest_record_id=record_id, target_type="portfolio")
            .order_by(BacktestDailySnapshot.snap_date).all()
        )
        snap_dicts = [{
            "snap_date": s.snap_date, "total_value": s.total_value,
            "cash": s.cash, "market_value": s.market_value,
            "benchmark_value": s.benchmark_value,
            "positions": json.loads(s.positions_json) if s.positions_json else None,
        } for s in all_snaps]
        try:
            post_rows = compute_post_backtest_analyses(
                db, record_id, ps, snap_dicts, rec.start_date, new_end_date)
        except Exception:
            db.rollback()
            logger.warning("[续跑#%s] 收尾派生分析异常（新增结果不受影响）",
                           record_id, exc_info=True)
            post_rows = {}
        _log("全期评估与派生分析完成（%.1fs）" % (time.monotonic() - _t_stage))
        _progress_update(record_id, stage="evaluation", stage_status="done",
                         elapsed=time.monotonic() - _t_stage,
                         detail="按全期快照重算")
        # OOS 门槛（与 run_backtest 同口径）
        if rec.is_oos_gate_enabled:
            rb_row = post_rows.get("robustness")
            rb_payload = _json(rb_row.payload_json) if rb_row and rb_row.payload_json else {}
            verdict = evaluate_oos_gate(
                (rb_payload or {}).get("oos"), float(rec.oos_gate_min_ratio or 0.5),
                zero_trades=False)
            rec.gate_status = verdict["status"]
            rec.gate_reasons = (
                json.dumps(verdict["reasons"], ensure_ascii=False)
                if verdict["reasons"] else None)
        # 续跑审计 + 新检查点
        payload = _json(rec.params_snapshot)
        history = list(payload.get("resume_history") or [])
        history.append({
            "mode": mode,
            "cutoff_date": cutoff.isoformat(),
            "from_end_date": info["end_date"],
            "to_end_date": new_end_date.isoformat(),
            "engine_start": engine_start.isoformat(),
            "seed_date": seed_date.isoformat() if seed_date else None,
            "guard": guard,
            "appended_snapshots": len(delta["snapshots"]),
            "appended_trades": len(delta["trades"]),
            "at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
        })
        payload["resume"] = history[-1]
        payload["resume_history"] = history[-20:]
        rec.params_snapshot = json.dumps(payload, ensure_ascii=False, default=str)
        rec.status = "completed"
        rec.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        save_checkpoint(
            db, record_id, portfolio, all_snaps[-1].snap_date, params,
            dividend_mode, pending_orders=result.get("pending_orders"),
            benchmark_data=benchmark_data,
            extra={"mode": mode, "resumed_to": new_end_date.isoformat()})
        elapsed = time.monotonic() - t0
        _progress_update(record_id, status="completed")
        logger.info("[续跑#%s] 完成 mode=%s，新增 %s 个交易日 / %d 笔成交，总耗时 %.1fs",
                    record_id, mode, len(delta["snapshots"]), len(delta["trades"]), elapsed)
        return {
            "status": "completed",
            "record_id": record_id,
            "resume_mode": mode,
            "start_date": rec.start_date.isoformat(),
            "from_end_date": info["end_date"],
            "end_date": new_end_date.isoformat(),
            "cutoff_date": cutoff.isoformat(),
            "engine_start": engine_start.isoformat(),
            "seed_date": seed_date.isoformat() if seed_date else None,
            "appended_snapshots": len(delta["snapshots"]),
            "appended_trades": len(delta["trades"]),
            "elapsed_seconds": round(elapsed, 1),
            "warnings": warnings,
        }
    except Exception as exc:
        db.rollback()
        _progress_update(record_id, status="failed", error="%s: %s" % (type(exc).__name__, exc))
        logger.exception("[续跑#%s] 失败，原记录保持不变", record_id)
        raise
    finally:
        _progress_finalize_abnormal(record_id)
        backtest_cancel.release([record_id])
