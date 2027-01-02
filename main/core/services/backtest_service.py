"""回测 service 层 — 业务逻辑（从 core.api.backtest 提取）。

P1 #9（审计）第一块：把回测路由的业务逻辑下沉到 service，路由层仅留 HTTP 壳
（参数校验 + 并发锁 + 调 service + 响应包装）。本模块承接：

- 数据获取层：TQ 行情/公式/基准对接（build_klines / build_signal_cache / ...）
- 持久化：回测结果写库（_persist_result）
- 序列化：record/snapshot/trade/evaluation → dict
- 查询：list / get detail / delete
- 主链路：run_backtest（assemble → 数据准备 → engine.run → 持久化）

兼容：core.api.backtest 顶部 re-export 本模块被测试引用的符号（bt_api.xxx），
故测试零改动。纯重构，行为不变。
"""

import hashlib
import json
import logging
import math
import struct
import threading
import time
from bisect import bisect_left
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Union

import pandas as pd
import polars as pl
from sqlalchemy.orm import Session

from core.config import load_config, pending_risk_close_enabled
from core.engine import period_semantics as period_sem
from core.models import (
    StockPool, StockPoolStock, StockPoolMembership, Strategy, Formula, FormulaSignal, PortfolioStrategy,
    BacktestRecord, BacktestTrade, BacktestDailySnapshot, BacktestEvaluation,
    BacktestDecisionEvent, BacktestCrisisAlpha, BacktestMarketRegimeAnalysis,
    BacktestRobustnessAnalysis, BacktestPersistenceAnalysis, WalkForwardRun,
    ParamPerturbRun, CorporateAction,
)
from core.services.portfolio_pool_service import portfolio_pool_ids
from core.engine.backtest_engine import BacktestEngine, build_execution_audit
# 退出模式合法集合/时间止损判定唯一来源（core.engine.risk_manager），
# 本模块不再自写 ("live","signal","trailing","hybrid") / ("signal","hybrid")。
from core.engine.risk_manager import EXIT_MODES, is_time_stop_mode
from core.engine.live.external_binding import (
    BACKTEST_SKIP_NOTE, is_external_formula,
)
from core.engine.corporate_actions import (
    CORPORATE_ACTION_VERSION, build_timeline_from_rows,
)
from core.engine.pool_timeline import (
    POOL_TIMELINE_VERSION, build_pool_timeline as build_pool_timeline_from_rows,
)
from core.engine.execution_profile import (
    DEFAULT_VOLUME_LIMIT_RATIO, PROFILE_REALISTIC, expand_profile,
    overlay_effective_flags, snapshot_payload,
)
from core.engine.execution_engine import (
    FEE_ROUNDING_VERSION,
    FILL_AMOUNT_CAP_VERSION,
    STAMP_DUTY_SEGMENTS_VERSION,
    STOCHASTIC_SLIPPAGE_VERSION,
)
from core.engine.capacity import capacity_model_version as capacity_version_of
from core.engine.participation import PARTICIPATION_MODEL_VERSION
from core.engine.evaluator import Evaluator, RISK_FREE_RATE
from core.engine.crisis_alpha import (
    BENCHMARK_EXTRA_NAMES, CRISIS_BENCHMARKS, DEFAULT_BENCHMARK_CODE,
    build_crisis_alpha_payload,
)
from core.engine.persistence_alpha import compute_persistence
from core.engine.backtest_robustness import analyze_robustness
from core.engine.regime import segment_regime, CausalRegimeTracker
from core.engine.market_gate import (
    GATE_FORMULA_NAME_DEFAULT,
    GATE_FORMULA_VERSION,
    GATE_WARMUP_DAYS,
    CompositeGateTracker,
    MarketGateTracker,
    MarketGateUnavailableError,
    compute_gate_states,
    gate_enabled_for,
    parse_gate_indices,
    parse_tdx_gate_outputs,
)
from core.services.acceptance import ACCEPTANCE_PROFILES, compute_acceptance
from core.services import backtest_cancel
from core.services import portfolio_settings
from core.services.industry_data import build_industry_tracker
from core.engine.regime_alpha import (
    QUADRANT_STYLE_INDICES,
    RegimeAlphaAnalyzer,
)
from core.engine.industry_attribution import (
    compute_industry_attribution, needs_rerun_block, TAXONOMY as INDUSTRY_TAXONOMY,
)
from core.engine.robustness import compute_robustness
from core.engine.decision import summarize_decisions, summarize_decisions_yearly
from core.engine.capital_contracts import (
    CapitalPoolSwitches,
    build_capital_pool_version,
)
from core.services.oos_gate import evaluate_oos_gate
from core.engine.portfolio_builder import (
    assemble_portfolio as _assemble_portfolio,
)
from core.engine.strategy_context import parse_risk_eval_periods
from core.tq.data import TQData, no_trade_bar_mask
from core.tq.kline_cache import default_cache
from core.tq.formula import TQFormula
from core.tq.signal_cache import default_signal_cache
from core.tq.utils import (
    P2, TDXConnectionError, TDXLockTimeout, TdxFetchTimeout, TdxTaskBlocked,
)
from core.engine.tdx_formula import (
    FormulaEvalError,
    cross_periods_of,
    evaluate_outputs,
    xref_names_of,
)

logger = logging.getLogger(__name__)


logger = logging.getLogger(__name__)


#: 回测数据完整性闸（2026-12-25）：落盘股票数 / 请求股票数 低于该比例即判 failed。
#: 阈值与文案集中在此，便于日后调（不新增配置键，避免 config.yaml /
#: core/config.py::_defaults() / packaging/config.template.yaml 三处对齐）。
MIN_DATA_COMPLETENESS_RATIO = 0.9
#: 完整性闸失败文案（口径固定：请求 N 只 / 落盘 M 只 / 勿用于对比）。
DATA_INCOMPLETE_MESSAGE = "行情数据不完整（请求 %d 只，落盘 %d 只），请勿用于对比"


def tdx_connection_failed_message(exc: BaseException) -> str:
    """通达信通道故障的回测失败文案：明确指向通道，不误导用户查股票池/日期。

    2026-12-13 实证：通达信重启窗口取数失败被误译成「未取到任何行情数据，
    请检查日期区间与股票池成分」，用户被引导去核对正确的股票池和日期。
    """
    detail = str(exc) or exc.__class__.__name__
    if isinstance(exc, TdxTaskBlocked):
        # 通道闸策略拒绝（实盘占用/时段/保护窗）：原因本身就是给用户看的文案，
        # 不能再套「通道不可用/正在重启」的帽子。
        return detail
    return (
        f"通达信行情通道不可用/正在重启，本次回测未能取数（{detail}）。"
        f"这不是股票池或日期区间问题：请确认通达信已启动并登录行情后重试。"
    )


def live_tq_occupancy_reason() -> Optional[str]:
    """实盘会话运行中时返回可读原因（None = 无占用，可正常跑回测）。

    判据是**进程内实盘引擎注册表** ``live_service.ENGINES``（只在会话 running 期间
    有值），不是「闸是否被锁」：实盘启动预热 / 分钟下载 / 日终调度也会短暂用闸，
    那是正常的通道轮转，不能当成「实盘占用」把盘后回测挡掉。

    2026-12-25 18:23 实证：实盘会话 3 在 18:23 运行中发起回测，回测 P2 分片取数
    单次持闸 >120s，P0 全线等闸超时 → 判 ``channel_offline`` 停买。故实盘 running
    期间直接拒绝回测，不进入取数。
    """
    try:
        from core.services import live_service

        registry = getattr(live_service, "ENGINES", None) or {}
        ids = sorted(registry)
    except Exception:  # noqa: BLE001 — 判定失败不阻断回测（闸的时段策略仍兜底）
        return None
    if not ids:
        return None
    return (
        "实盘占用 TQ 通道：实盘会话 #%s 正在运行，回测历史取数会与实盘争用同一"
        "通达信通道并可能拖垮下单/快照。请先停止实盘会话，或盘后（无 running "
        "会话）再执行" % "、".join(str(i) for i in ids)
    )


def child_preflight_error(result) -> Optional[str]:
    """子回测在写 record 之前被拒绝（安全防护 / 实盘占用）→ 返回可读原因。

    ``run_backtest`` 的 preflight 拒绝以 ``{"status": "failed", "error": ...}``
    返回且**不含 record_id**。批量入口（walk-forward / 参数微扰）必须据此整轮
    中止并如实把 run 标 failed；若当成「单窗异常」吞掉，会白跑完 N 个窗口并显示
    「全窗出错」，既掩盖真实原因（实盘占用 TQ 通道）又浪费通道时间。
    """
    if isinstance(result, dict) and result.get("status") == "failed" \
            and result.get("error") and not result.get("record_id"):
        return str(result["error"])
    return None


# ---------------------------------------------------------------------------
# 数据获取层 — TQ 对接
# 拆为「TQ 调用（依赖通达信进程，不可单测）」+「纯转换（可单测）」两层。
# ---------------------------------------------------------------------------
# TQ 行情字段（首字母大写）→ 引擎 polars 列
_OHLCV_FIELDS = ("Open", "High", "Low", "Close", "Volume", "Amount")


def _ts_in_window(ts, window) -> bool:
    """统计窗口判定：window=(start,end) 为 date；无 window 时全部计入。"""
    if window is None:
        return True
    try:
        d = ts.date() if hasattr(ts, "date") else ts
    except Exception:  # noqa: BLE001 — 非法时间戳不参与统计，避免脏数据中断回测
        return False
    return window[0] <= d <= window[1]


def _convert_market_data(
    raw: dict, stocks: list, periods: list,
    stats: Optional[dict] = None, window: Optional[tuple] = None,
) -> dict:
    """单周期 TQ 原始行情 → 引擎 klines（单周期入口）。

    raw: {field: pandas.DataFrame}，field ∈ Open/High/Low/Close/Volume/Amount，
         DataFrame.index=时间戳，columns=股票代码。
    返回: {stock_code: {period: pl.DataFrame}}（列 datetime + 6 行情列，Decimal 价）。
    缺失股票静默跳过。
    """
    if not isinstance(raw, dict):
        return {}
    # 以 Close 的 index 为时间轴基准
    close_df = raw.get("Close")
    if close_df is None:
        return {}
    timestamps = list(close_df.index)
    result: dict = {}
    for code in stocks:
        per_period: dict = {}
        for period in periods:
            df = _build_polars_kline(
                raw, code, timestamps, stats=stats, period=period, window=window)
            if df is not None:
                per_period[period] = df
        if per_period:
            result[code] = per_period
    return result


def _build_polars_kline(raw: dict, code: str, timestamps: list,
                        stats: Optional[dict] = None, period: Optional[str] = None,
                        window: Optional[tuple] = None):
    """从 TQ raw 抽取单股票 polars DataFrame；该股票无数据返回 None。

    TQ 真机返回的 Volume/Amount 可能是 str（如 "1000"），polars 构造时若混入
    str 会 panic。故数值列统一规整：价/金额→Decimal，成交量→int。

    性能：按列一次取值（`df.loc[timestamps, code]` → list），不再逐格索引——原逐格
    `.loc` 在 52 只标的约 2.69s（占回测总耗时 1/3），是纯 CPU 的取数后转换瓶颈。
    伪影过滤改为对整列做掩码，输出仍与原实现逐值等价（见 test_backtest_data.py）。
    """
    frames: dict = {}
    for field in _OHLCV_FIELDS:
        df = raw.get(field)
        # 任一字段缺失该股票 → 整只股票都无有效 bar（原逐行实现的结果一致）
        if df is None or code not in getattr(df, "columns", []):
            return None
        frames[field] = df
    if not timestamps:
        return None
    # 按列一次取值：保持按 timestamps 对齐的口径（原实现逐格 .loc[ts, code] 同义）
    cols = {
        field: frames[field].loc[timestamps, code].tolist()
        for field in _OHLCV_FIELDS
    }
    # 数值规整：价/金额→Decimal，成交量→int（TQ 可能返回 str）
    converted = {
        field: [
            _to_int(v) if field == "Volume" else _to_decimal(v)
            for v in cols[field]
        ]
        for field in _OHLCV_FIELDS
    }
    # 伪影过滤：Open/Close ≤0（负价/零价）或 Close 近零（<1分）——前复权加性压缩产物，
    # 会放大收益/巨量股数，直接丢弃该 bar（不进信号/成交/估值）。
    price_ok = [
        o > 0 and c > 0 and c >= _MIN_TRADE_PRICE
        for o, c in zip(converted["Open"], converted["Close"])
    ]
    # 无成交 bar 过滤（2026-11-16 P0）：fill_data=True 用上一根收盘补出的停牌/上市前
    # 假 bar（OHLC 全等于前收、Volume=0、价格>0）不会被上面的伪影规则拦下，若进入
    # 价格索引会让停牌日照成交/照估值/照推进日快照。判据与依据见
    # core.tq.data.no_trade_bar_mask；真实一字板/低成交日 Volume>0 不受影响。
    no_trade = no_trade_bar_mask(
        converted["Open"], converted["High"], converted["Low"],
        converted["Close"], converted["Volume"],
    )
    keep = [k and not nt for k, nt in zip(price_ok, no_trade)]
    # F1 数据质量统计（只观测）：主区间内原始根数 / 保留根数 / 两类剔除数分开计。
    if stats is not None and period:
        bucket = stats.setdefault(code, {}).setdefault(period, {
            "raw_bars": 0, "kept_bars": 0,
            "dropped_artifact_bars": 0, "dropped_no_trade_bars": 0,
        })
        for ts, p_ok, nt, k in zip(timestamps, price_ok, no_trade, keep):
            if not _ts_in_window(ts, window):
                continue
            bucket["raw_bars"] += 1
            if k:
                bucket["kept_bars"] += 1
            elif not p_ok:
                bucket["dropped_artifact_bars"] += 1
            elif nt:
                bucket["dropped_no_trade_bars"] += 1
    if not any(keep):
        return None
    col_data: dict = {"datetime": [ts for ts, k in zip(timestamps, keep) if k]}
    for field in _OHLCV_FIELDS:
        col_data[field] = [v for v, k in zip(converted[field], keep) if k]
    return pl.DataFrame(col_data)


def _is_nan(val) -> bool:
    """识别 NaN/None/空（TQ 停牌/无交易日返回 NaN float 或 None）。"""
    if val is None:
        return True
    if isinstance(val, float) and val != val:  # NaN 唯一不等于自身的特性
        return True
    return False


# 最低可交易价：A股无低于 1 分钱的真实成交价，前复权"加性压缩"产物可能逼近 0/转负，
# 用于在取数层过滤伪影行（防近零价 → 巨量股数 / 负价成交现金倒增）。
_MIN_TRADE_PRICE = Decimal("0.01")

# 无成交假 bar 剔除口径版本（2026-11-16 P0）：Volume==0 且 OHLC 全等于相邻有效
# 收盘的「停牌/上市前」补行整行剔除，不参与成交/估值/日快照。写入 params_snapshot，
# 旧结果（含假 bar）不与新结果混比。
NO_TRADE_BAR_POLICY = "drop_volume0_carryforward_v1"
# 成交量闸门流动性口径（2026-11-19）：旧口径 same_day_bar = 成交当根 bar 的
# Volume × ratio（含当日未来信息，日线回测里等价于「当日全天量」）；新口径
# prev5d_avg = 成交日之前 5 个有效交易日日均量 × ratio（严格不含当日、无前视，
# 与实盘 _daily_reference_volume 同口径）。改口径会改变缩量后的成交量与收益，
# 旧记录（缺该键）一律按 same_day_bar 解释，禁止与新结果混看。
# 默认值为 same_day_bar：不显式选新口径时与改动前逐字一致。
LIQUIDITY_CALIBER_DEFAULT = "same_day_bar"
LIQUIDITY_CALIBER_PREV5D = "prev5d_avg"
LIQUIDITY_CALIBERS = (LIQUIDITY_CALIBER_DEFAULT, LIQUIDITY_CALIBER_PREV5D)
LIQUIDITY_CALIBER_VERSION = LIQUIDITY_CALIBER_PREV5D
# 自适应滑点分母口径（2026-12-05）：默认 same_day_bar = 成交当根 bar 全天量，
# 日线含当日 → 参与率分母偏大、冲击偏低（旧行为）；prev5d_avg = 成交日之前
# 5 个有效交易日日均量（严格不含当日、无前视）。仅影响自适应滑点的冲击，
# 不改成交量闸门（后者由 liquidity_caliber 独立控制）。旧快照缺该键一律按
# same_day_bar 解释，禁止与新结果混看。
SLIPPAGE_CALIBER_DEFAULT = "same_day_bar"
SLIPPAGE_CALIBER_PREV5D = "prev5d_avg"
SLIPPAGE_CALIBERS = (SLIPPAGE_CALIBER_DEFAULT, SLIPPAGE_CALIBER_PREV5D)
SLIPPAGE_CALIBER_VERSION = SLIPPAGE_CALIBER_PREV5D
# 成本口径来源块（2026-12-24）：费用预留 / 自适应滑点 / 成交量约束的生效值与
# 来源（run/portfolio/default）+ 入口（single/walk_forward/param_perturb）。
# 只描述口径、不改撮合；旧记录缺该键=口径未标注（不推断）。
COST_CALIBER_VERSION = "cost_caliber_v1"


def resolve_slippage_caliber(req, ps=None) -> tuple[str, str]:
    """滑点分母口径优先级：run 级显式 > 组合级默认 > 旧行为默认。

    返回 ``(生效口径, 来源)``，来源 ∈ run / portfolio / default，写进快照
    便于审计。组合级字段是 2026-12-05 新增，NULL 的旧组合回落 same_day_bar。
    """
    raw_run = getattr(req, "slippage_caliber", None)
    if raw_run in SLIPPAGE_CALIBERS:
        return raw_run, "run"
    raw_ps = getattr(ps, "slippage_caliber", None) if ps is not None else None
    if raw_ps in SLIPPAGE_CALIBERS:
        return raw_ps, "portfolio"
    return SLIPPAGE_CALIBER_DEFAULT, "default"


def resolve_stochastic_slippage(bt_cfg: dict, req=None) -> tuple[Decimal, int]:
    """随机滑点（可选压力测试增量）：从 config.yaml backtest.cost 读一次。

    默认 0bps = 关闭，撮合逐字走原确定性路径；run 级 ``stochastic_slippage_bps``
    显式值 > config（便于单次压力测试不改配置）。seed 同理，默认 20261209。
    非法值一律回落关闭，绝不因压力测试配置写错而污染正常回测。
    """
    cost = (bt_cfg or {}).get("cost") or {}
    try:
        bps = Decimal(str(getattr(req, "stochastic_slippage_bps", None)
                          if getattr(req, "stochastic_slippage_bps", None) is not None
                          else cost.get("stochastic_slippage_bps", 0) or 0))
        if bps < 0 or bps > 10000:
            bps = Decimal("0")
    except (ValueError, TypeError, ArithmeticError):
        bps = Decimal("0")
    try:
        seed = int(getattr(req, "stochastic_seed", None)
                   if getattr(req, "stochastic_seed", None) is not None
                   else cost.get("stochastic_seed", 20261209) or 20261209)
    except (ValueError, TypeError):
        seed = 20261209
    return bps, seed


def resolve_liquidity_caliber(req, ps=None) -> tuple[str, str]:
    """流动性口径优先级：run 级显式 > 组合级默认 > 旧行为默认。

    返回 ``(生效口径, 来源)``：来源 ∈ ``run`` / ``portfolio`` / ``default``，
    写进快照便于审计「为什么这次用这个口径」。组合级字段是 2026-12-05 新增，
    NULL 的旧组合一律回落 same_day_bar，旧结果逐字不变。
    """
    raw_run = getattr(req, "liquidity_caliber", None)
    if raw_run in LIQUIDITY_CALIBERS:
        return raw_run, "run"
    raw_ps = getattr(ps, "liquidity_caliber", None) if ps is not None else None
    if raw_ps in LIQUIDITY_CALIBERS:
        return raw_ps, "portfolio"
    return LIQUIDITY_CALIBER_DEFAULT, "default"


# ---------------------------------------------------------------------------
# 每日参与率 + 跨日累积成交模型（2026-12-23，全部默认关闭）
# ---------------------------------------------------------------------------
PARTICIPATION_GRANULARITIES = ("5m", "1m")
PARTICIPATION_DEFAULT_RATIO = 0.10
#: v3：残量最多顺延几天（2 = 信号次日 + 再顺延一个交易日；1 = 只在信号次日）
PARTICIPATION_DEFAULT_MAX_DAYS = 2
PARTICIPATION_DEFAULT_MIN_SLICE_AMOUNT = 20000.0
#: v3 分层：单根 bar 可吃「当日剩余额度」的比例（原 0.10 → 0.004）
PARTICIPATION_DEFAULT_BAR_SHARE = 0.004
#: v3 物理上限：单切片 ≤ k × 该 bar 自身成交量（0=关闭）
PARTICIPATION_DEFAULT_BAR_VOLUME_FACTOR = 1.0

# 层 1 sqrt 容量模型生效默认值（v3 因果口径，仅 capacity_model=sqrt 使用）
CAPACITY_DEFAULTS = {
    "capacity_impact_k": Decimal("0.10"),
    "capacity_daily_ratio_small": Decimal("0.005"),
    "capacity_daily_ratio_large": Decimal("0.01"),
    "capacity_5d_ratio_small": Decimal("0.015"),
    "capacity_5d_ratio_large": Decimal("0.02"),
    "capacity_large_turnover": Decimal("5000000000"),
    "capacity_impact_base": Decimal("0"),
    "capacity_impact_cap": Decimal("0.05"),
    "capacity_slice_ttl_bars": 3,
    "capacity_volume_caliber": "prev5d_avg",
}
_CAPACITY_DECIMAL_FIELDS = frozenset(k for k, v in CAPACITY_DEFAULTS.items()
                                     if isinstance(v, Decimal))


def resolve_capacity_effective(req, ps=None) -> dict:
    """sqrt 容量模型生效参数：run 级显式 > 组合级列 > v3 默认。

    仅 ``capacity_model == "sqrt"`` 时作用于 Portfolio；linear 路径完全不读。
    """
    def _get(name):
        rv = getattr(req, name, None)
        if rv is not None:
            return rv
        return getattr(ps, name, None) if ps is not None else None

    out = {}
    for name, default in CAPACITY_DEFAULTS.items():
        val = _get(name)
        if name in _CAPACITY_DECIMAL_FIELDS:
            try:
                dec = Decimal(str(val)) if val is not None else default
            except (TypeError, ValueError, ArithmeticError):
                dec = default
            if not dec.is_finite():
                dec = default
            out[name] = dec
        elif name == "capacity_slice_ttl_bars":
            try:
                out[name] = max(1, min(30, int(val))) if val is not None else default
            except (TypeError, ValueError):
                out[name] = default
        else:
            cal = str(val or "").strip().lower()
            out[name] = cal if cal in ("prev5d_avg", "same_day_bar") else default
    return out


def resolve_participation(req, ps=None) -> dict:
    """参与率模型生效参数：run 级显式 > 组合级新列 > 关闭。

    关闭（enabled=False）时引擎不创建 book、不读分钟文件，撮合与改动前逐位一致。
    非法值一律回落默认（合法区间：ratio∈(0,1]、粒度∈{5m,1m}、天数≥0、金额≥0）。
    """
    def _f(value, default):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _i(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    enabled = bool(getattr(ps, "daily_participation_enabled", False)) if ps is not None else False
    source = "portfolio" if ps is not None else "default"
    raw_run = getattr(req, "daily_participation_enabled", None)
    if raw_run is not None:
        enabled = bool(raw_run)
        source = "run"

    ratio = _f(getattr(req, "daily_participation_ratio", None)
               if getattr(req, "daily_participation_ratio", None) is not None
               else getattr(ps, "daily_participation_ratio", None),
               PARTICIPATION_DEFAULT_RATIO)
    if not (0 < ratio <= 1):
        ratio = PARTICIPATION_DEFAULT_RATIO

    gran = (getattr(req, "intraday_granularity", None)
            or getattr(ps, "intraday_granularity", None) or "5m")
    gran = str(gran).lower()
    if gran not in PARTICIPATION_GRANULARITIES:
        gran = "5m"

    max_days = _i(getattr(req, "participation_max_days", None)
                  if getattr(req, "participation_max_days", None) is not None
                  else getattr(ps, "participation_max_days", None),
                  PARTICIPATION_DEFAULT_MAX_DAYS)
    min_slice = _f(getattr(req, "participation_min_slice_amount", None)
                   if getattr(req, "participation_min_slice_amount", None) is not None
                   else getattr(ps, "participation_min_slice_amount", None),
                   PARTICIPATION_DEFAULT_MIN_SLICE_AMOUNT)
    bar_share = _f(getattr(req, "participation_bar_share", None)
                   if getattr(req, "participation_bar_share", None) is not None
                   else getattr(ps, "participation_bar_share", None),
                   PARTICIPATION_DEFAULT_BAR_SHARE)
    if not (0 < bar_share <= 1):
        bar_share = PARTICIPATION_DEFAULT_BAR_SHARE
    bar_volume_factor = _f(
        getattr(req, "participation_bar_volume_factor", None)
        if getattr(req, "participation_bar_volume_factor", None) is not None
        else getattr(ps, "participation_bar_volume_factor", None),
        PARTICIPATION_DEFAULT_BAR_VOLUME_FACTOR)
    if not (0 <= bar_volume_factor <= 10):
        bar_volume_factor = PARTICIPATION_DEFAULT_BAR_VOLUME_FACTOR
    policy_raw = (getattr(req, "participation_zero_volume_policy", None)
                  if getattr(req, "participation_zero_volume_policy", None) is not None
                  else getattr(ps, "participation_zero_volume_policy", None))
    zero_volume_policy = str(policy_raw or "fallback_open").strip().lower()
    if zero_volume_policy not in ("fallback_open", "reject"):
        zero_volume_policy = "fallback_open"
    return {
        "enabled": enabled,
        "source": source,
        "ratio": ratio,
        "granularity": gran,
        "max_days": max(0, max_days),
        "min_slice_amount": max(0.0, min_slice),
        "bar_share": bar_share,
        "bar_volume_factor": bar_volume_factor,
        "zero_volume_policy": zero_volume_policy,
    }


def resolve_minute_root() -> Optional[str]:
    """本地分钟根目录（``vipdoc``）：config.chan.backtest.minute_root > tdx_path/vipdoc。

    参与率模型只读该目录（``.lc5``/``.lc1``），不发起任何网络/接口取数。取不到
    返回 None —— 引擎会把全部成交退化为「按当日开盘价单笔成交」并留痕（不静默）。
    """
    try:
        from pathlib import Path as _Path

        cfg = load_config() or {}
    except Exception:  # noqa: BLE001 — 配置异常不得影响回测
        return None
    root = ((cfg.get("chan") or {}).get("backtest") or {}).get("minute_root")
    if not root:
        tdx = str(cfg.get("tdx_path") or "").strip()
        root = str(_Path(tdx) / "vipdoc") if tdx else ""
    if not root:
        return None
    p = _Path(str(root))
    if p.name.lower() != "vipdoc" and (p / "vipdoc").is_dir():
        p = p / "vipdoc"
    return str(p)


# N1 多组合回测口径版本：共用「资金审批内核」（cash_allocator，80% 门槛、不做等比
# 缩量），各组合虚拟现金独立、不跨组合划转。分配语义一变必须改版本号并判废旧结果。
MULTI_PORTFOLIO_VERSION = "shared_cash_allocator_v1"


def _to_decimal(val) -> Decimal:
    """数值转 Decimal，容忍 float/int/str/Decimal；NaN/None → Decimal("0")。
    NaN 会毒化下游金额计算（Decimal('nan') 参与运算全 NaN），故规整为 0。"""
    if _is_nan(val):
        return Decimal("0")
    if isinstance(val, Decimal):
        return val
    if isinstance(val, (int, float)):
        return Decimal(str(val))
    if isinstance(val, str):
        return Decimal(val)
    return Decimal(str(val))


# 公式输出转换的无损加速缓存（TQ 返回中 Date/Value 高重复、str 值占绝大多数）
_DATE_PARSE_CACHE: Dict[str, datetime] = {}
_INT_STR_CACHE: Dict[str, int] = {}
_ENTRY_INTERN_CACHE: Dict[tuple, dict] = {}


def _int_from_decimal_str(s: str) -> Optional[int]:
    """严格等价于 int(Decimal(s)) 的十进制字符串快速路径；非定点十进制返回 None。"""
    sign = 1
    body = s
    if body[:1] in ("+", "-"):
        if body[0] == "-":
            sign = -1
        body = body[1:]
    if "." in body:
        head, frac = body.split(".", 1)
        if not (head.isascii() and head.isdigit()) or not (frac.isascii() and frac.isdigit()):
            return None
        return sign * (int(head) if head else 0)
    if body.isascii() and body.isdigit():
        return sign * int(body)
    return None


def _to_int(val) -> int:
    """数值转 int（Volume/公式 trigger_value）；NaN/None/无法解析 → 0。
    注意：int(NaN) 直接抛 ValueError，故先 _is_nan 拦截。
    TQ 公式输出 Value 为定点十进制字符串（如 '0.00'/'1.00'），走无损快路径
    避免每条目构造 Decimal；科学计数/非法串仍回落 Decimal 原逻辑。"""
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        hit = _INT_STR_CACHE.get(s)
        if hit is not None:
            return hit
        fast = _int_from_decimal_str(s)
        if fast is None:
            try:
                fast = int(Decimal(s))
            except (ValueError, ArithmeticError):
                return 0
        if len(_INT_STR_CACHE) < 8192:
            _INT_STR_CACHE[s] = fast
        return fast
    if _is_nan(val):
        return 0
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return int(val)
    try:
        return int(Decimal(str(val)))
    except (ValueError, ArithmeticError):
        return 0


def _shared_entry(var_name: str, value: int) -> dict:
    """只读输出条目的有界驻留：公式输出中 99%+ 条目为 (线名, 0)，
    共享同一只读 dict 可省去千万级小对象分配。调用方不得修改返回 dict。"""
    key = (var_name, value)
    entry = _ENTRY_INTERN_CACHE.get(key)
    if entry is None:
        entry = {"name": var_name, "value": value}
        if len(_ENTRY_INTERN_CACHE) < 4096:
            _ENTRY_INTERN_CACHE[key] = entry
    return entry


def _convert_market_data_multi(raw_by_period: dict, stocks: list,
                               stats: Optional[dict] = None,
                               window: Optional[tuple] = None) -> dict:
    """多周期 TQ 原始行情 → 引擎 klines。

    raw_by_period: {period: {field: pandas.DataFrame}}（每个周期一次 TQ 调用）。
    返回: {stock_code: {period: pl.DataFrame}}。
    stats/window：F1 数据质量统计累计（可选，不传时行为与改动前一致）。
    """
    result: dict = {}
    for period, raw in raw_by_period.items():
        single = _convert_market_data(
            raw, stocks, [period], stats=stats, window=window)
        for code, per_period in single.items():
            if code not in result:
                result[code] = {}
            result[code].update(per_period)
    return result


# F1 数据质量口径版本：缺根按「池内并集 ∩ 个股首末 bar 区间」统计。口径变化必须改
# 版本号，避免新旧结果混比。
DATA_QUALITY_VERSION = "data_quality_v1"


def _mark_partial_period_tails(klines: dict) -> List[str]:
    """B1：复核 1w/1mon 末根是否为周期末交易日，非周期末则打 partial_period。

    只标记与告警，**不改 bar 选择/成交/信号判定**。周期末判定复用
    ``period_semantics.is_period_end_day``；日历用 ``TradingCalendar`` 的内置
    官方休市表（provider 置空 → 已收录年份按真实交易日，未收录年份 fail-open），
    不依赖本次取数末根，避免「数据截断到周三→误判周三为周期末」。
    返回 warnings 文案（无异常返回空列表）。
    """
    periods = [p for p in ("1w", "1mon")
               if any(p in (per or {}) for per in (klines or {}).values())]
    if not periods:
        return []
    from core.engine.live.calendar import TradingCalendar
    cal = TradingCalendar(lambda: [])
    touched = set()
    for per_period in (klines or {}).values():
        for p in periods:
            df = (per_period or {}).get(p)
            if df is None or "datetime" not in df.columns or df.height == 0:
                continue
            last = _normalize_ts(df["datetime"].to_list()[-1])
            last_day = last.date() if hasattr(last, "date") else last
            if not isinstance(last_day, date):
                continue
            if period_sem.is_period_end_day(cal, p, last_day):
                continue
            (per_period)[p] = df.with_columns(
                pl.when(pl.int_range(0, pl.len(), dtype=pl.Int64)
                        == pl.len() - 1)
                .then(pl.lit(True))
                .otherwise(pl.lit(False))
                .alias("partial_period")
            )
            touched.add(p)
    if not touched:
        return []
    # 文案与引擎行为对齐：这里只给末根打 partial_period 标记，**不剔除**该根
    # （周期信号照算照显示）；区间末端没有后续 bar 可以成交，因此实际不产生成交。
    return [
        "区间末端周期未完成：已标记，未剔除（末端无后续 bar 不成交）（%s）"
        % "、".join(sorted(touched))
    ]


def summarize_data_quality(per_stock: dict, klines: dict, stocks: list,
                           start: date, end: date) -> dict:
    """汇总回测取数质量（只观测，不参与回测判定）。

    - per_stock: {code: {period: {raw_bars/kept_bars/dropped_artifact_bars/
      dropped_no_trade_bars}}}，由 _build_polars_kline 在**主区间内**累计；
    - klines: 转换后的 klines（可含预热段，这里按 [start, end] 过滤）；
    - 缺根口径：同一周期下，池内各股 bar 时间戳并集 ∩ 该股自身首末 bar 区间；
      新股上市前/退市后不算缺根（区间外），整只无数据的股票计入 missing_stocks。

    返回可直接 JSON 序列化的 dict。
    """
    stocks = list(dict.fromkeys(stocks or []))
    periods = sorted({p for ps in (per_stock or {}).values() for p in ps})
    if not periods:
        periods = sorted({p for per in (klines or {}).values() for p in per})
    # P1-7b：无权威上市日时用「首根 bar」推导，仅诊断、不裁剪。
    listing_inferred: Dict[str, str] = {}
    for code in stocks:
        firsts: List[datetime] = []
        for df in ((klines or {}).get(code) or {}).values():
            if df is None or "datetime" not in df.columns:
                continue
            for ts in df["datetime"].to_list():
                if _ts_in_window(ts, (start, end)):
                    firsts.append(_normalize_ts(ts))
        if firsts:
            listing_inferred[code] = min(firsts).date().isoformat()
    # P1-7a：空日三分类用内置交易日历判「非交易日」，其余再用是否有数据区分。
    try:
        from core.engine.live.calendar import TradingCalendar
        _cal = TradingCalendar(lambda: [])
    except Exception:  # noqa: BLE001 — 日历不可用时只跳过该诊断
        _cal = None
    per_period: dict = {}
    total_kept = 0
    total_expected = 0
    total_missing = 0
    total_dropped_artifact = 0
    total_dropped_no_trade = 0
    for period in periods:
        by_code: dict = {}
        for code in stocks:
            df = ((klines or {}).get(code) or {}).get(period)
            if df is None or "datetime" not in df.columns:
                continue
            by_code[code] = {
                _normalize_ts(ts) for ts in df["datetime"].to_list()
                if _ts_in_window(ts, (start, end))
            }
        union: set = set()
        for own in by_code.values():
            union |= own
        # P1-7a：窗口内「没有任何股票有 bar」的日期三分类（只诊断，不改 bar 选择）。
        empty_cls = {"non_trading_days": 0, "all_halted_days": 0,
                     "not_published_days": 0, "samples": []}
        if _cal is not None:
            union_dates = {_normalize_ts(t).date() for t in union}
            last_data = max(union_dates) if union_dates else None
            day = start
            while day <= end:
                if not _cal.is_trading_day(day):
                    empty_cls["non_trading_days"] += 1
                elif day not in union_dates:
                    if last_data is not None and day > last_data:
                        empty_cls["not_published_days"] += 1
                        kind = "not_published"
                    else:
                        empty_cls["all_halted_days"] += 1
                        kind = "all_halted"
                    if len(empty_cls["samples"]) < 10:
                        empty_cls["samples"].append(
                            {"day": day.isoformat(), "kind": kind})
                day += timedelta(days=1)
        kept = 0
        missing = 0
        for own in by_code.values():
            kept += len(own)
            if own:
                lo, hi = min(own), max(own)
                missing += len([t for t in union if lo <= t <= hi and t not in own])
        expected = len(union) * len(stocks)
        coverage = (kept / expected) if expected else (1.0 if not stocks else 0.0)
        raw_bars = sum(
            int(((per_stock or {}).get(c) or {}).get(period, {}).get("raw_bars", 0))
            for c in stocks)
        dropped_artifact = sum(
            int(((per_stock or {}).get(c) or {}).get(period, {}).get(
                "dropped_artifact_bars", 0)) for c in stocks)
        dropped_no_trade = sum(
            int(((per_stock or {}).get(c) or {}).get(period, {}).get(
                "dropped_no_trade_bars", 0)) for c in stocks)
        per_period[period] = {
            "union_bars": len(union),
            "expected_bars": expected,
            "kept_bars": kept,
            "raw_bars": raw_bars,
            "missing_bars": missing,
            "coverage_ratio": round(coverage, 4),
            "dropped_artifact_bars": dropped_artifact,
            "dropped_no_trade_bars": dropped_no_trade,
            "empty_day_classification": empty_cls,
        }
        total_kept += kept
        total_expected += expected
        total_missing += missing
        total_dropped_artifact += dropped_artifact
        total_dropped_no_trade += dropped_no_trade
    stocks_with_data = sum(1 for c in stocks if (klines or {}).get(c))
    coverage_all = (total_kept / total_expected) if total_expected else (
        1.0 if not stocks else 0.0)
    return {
        "version": DATA_QUALITY_VERSION,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "requested_stocks": len(stocks),
        "stocks_with_data": stocks_with_data,
        "missing_stocks": [c for c in stocks if not (klines or {}).get(c)],
        # P1-7b：首根 bar 推导的「上市日」仅作诊断，不参与裁剪/信号。
        "listing_inferred": {
            "source": "first_bar",
            "note": "无权威上市日来源；仅诊断，不裁剪行情",
            "dates": listing_inferred,
        },
        "periods": per_period,
        "summary": {
            "coverage_ratio": round(coverage_all, 4),
            "kept_bars": total_kept,
            "missing_bars": total_missing,
            "dropped_artifact_bars": total_dropped_artifact,
            "dropped_no_trade_bars": total_dropped_no_trade,
        },
    }


def _normalize_ts(ts):
    """时间戳归一（pandas Timestamp/date/datetime 统一为 datetime 可比较对象）。"""
    return ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts


def warmup_counts_by_period(ps, db: Session = None) -> Dict[str, int]:
    """各周期公式预热根数：{period: max(formula_count)}。

    取该周期所有策略引用公式的 formula_count 最大值（与实盘 code_period_count
    同语义：凑满 formula_count 根数据，公式输出有效值）。formula_count<=0 或
    公式缺失的策略跳过。返回空 dict 表示无需预热。

    回测主区间首根 bar 前需 formula_count-1 根历史即可让公式生效
    （有效值条件含当前 bar 本身），按 formula_count 拉取多 1 根富余。
    """
    if db is None:
        return {}
    counts: Dict[str, int] = {}
    for strat in _portfolio_strategies(ps, db):
        if strat.formula_id is None:
            continue
        formula = db.get(Formula, strat.formula_id)
        if formula is None:
            continue
        cnt = formula.formula_count or 0
        if cnt <= 0:
            continue
        prev = counts.get(strat.period, 0)
        counts[strat.period] = max(prev, cnt)
    return counts


# W-A：预热窗口周期→自然日换算（bar/交易日近似，含缓冲）。取保守上限，
# 宁多拉勿少（覆盖停牌/节假日导致 bar 数不足），start 前推只多取几根预热 bar。
_PERIOD_BARS_PER_TRADING_DAY = {
    "1m": 240, "5m": 48, "15m": 16, "30m": 8, "1h": 4, "1d": 1,
    "1w": 1 / 5, "1mon": 1 / 22,
}


#: 预热窗口缓冲系数默认 1.5（1d 300 根 → 640 自然日 ≈ 426 交易日）。
#: 1.1 仅 472 天 ≈ 314 交易日，余量不足 5%，遇长假/停牌易扩大预热不足面；
#: 因此保持 1.5 默认，可通过 config.yaml 的 backtest.warmup_buffer_ratio 试验，
#: 任何下调都会由 _warn_warmup_shortfall 按股票计数告警留痕。
_DEFAULT_WARMUP_BUFFER_RATIO = 1.5


def _warmup_buffer_ratio() -> float:
    """读 backtest.warmup_buffer_ratio；缺失/非法回落 1.5，夹取 [1.0, 3.0]。"""
    try:
        raw = ((load_config() or {}).get("backtest") or {}).get(
            "warmup_buffer_ratio", _DEFAULT_WARMUP_BUFFER_RATIO)
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_WARMUP_BUFFER_RATIO
    return min(3.0, max(1.0, value))


def _warmup_span_days(period: str, count: int,
                      buffer_ratio: float = _DEFAULT_WARMUP_BUFFER_RATIO) -> int:
    """估算覆盖 count 根该周期 bar 所需自然日（交易日→自然日 ×7/5，加缓冲）。"""
    per_day = _PERIOD_BARS_PER_TRADING_DAY.get(period, 1)
    trading_days = count / per_day if per_day else count
    calendar_days = trading_days * 7 / 5
    return int(calendar_days * buffer_ratio) + 10


def _merge_raw_by_period(main_raw: dict, warm_raw: dict) -> dict:
    """预热段 + 主段原始行情合并：{period: {field: pandas.DataFrame}}。

    逐周期逐字段 pandas.concat → index 去重（保留主段值）→ 按时间升序。
    预热段缺周期/缺字段/非 dict 时退化为仅主段。
    """
    if not isinstance(main_raw, dict):
        return main_raw
    if not isinstance(warm_raw, dict):
        return main_raw
    merged: dict = {}
    for period, fields in main_raw.items():
        warm_fields = warm_raw.get(period)
        if not isinstance(fields, dict) or not isinstance(warm_fields, dict):
            merged[period] = fields
            continue
        mf: dict = {}
        for field, df in fields.items():
            wdf = warm_fields.get(field)
            if not isinstance(df, pd.DataFrame) or not isinstance(wdf, pd.DataFrame):
                mf[field] = df
                continue
            comb = pd.concat([wdf, df])
            # 去重保留后出现的（= 主段值），再按时间升序
            comb = comb[~comb.index.duplicated(keep="last")]
            mf[field] = comb.sort_index()
        merged[period] = mf
    return merged


def _slice_klines_from(klines: dict, start: date) -> dict:
    """引擎视野切片：只保留 datetime >= start 的 bar（预热段不进引擎时间轴）。

    预热 bar 只喂公式（build_signal_cache 用全量 klines），引擎的
    时间轴/成交/快照/熔断/评估全部只看 [start, end]。
    """
    start_ts = datetime(start.year, start.month, start.day)
    result: dict = {}
    for code, periods in klines.items():
        per: dict = {}
        for period, df in periods.items():
            if "datetime" not in df.columns:
                continue
            sliced = df.filter(pl.col("datetime") >= start_ts)
            if sliced.height > 0:
                per[period] = sliced
        if per:
            result[code] = per
    return result


def build_klines(ps, start: date, end: date, db: Session = None,
                 dividend_mode: str = "exact",
                 pool_codes: Optional[list] = None,
                 stats: Optional[dict] = None) -> dict:
    """从 TQ 取历史 K 线：{stock_code: {period: pl.DataFrame}}（含公式预热段）。

    股票来自 ps.stock_pool_id 对应的 stock_pool_stocks；周期取所有策略的 period 去重。
    需要 db 查股票池；若未传 db，返回空（无法定位股票）。
    流程：主段 start 前推覆盖公式预热窗口 → 一次 get_history_raw(count=-1) 取全量
    （含预热 bar）→ _convert_market_data_multi（转引擎 polars）。

    W-A：预热段不再单独逐周期拉取（原 1+N 次往返），改为把主段 start 前推一个
    覆盖 max(formula_count) 的自然日窗口，一次取全量后由调用方 _slice_klines_from
    切回主区间（预热 bar 只喂 build_signal_cache，不进引擎时间轴）。
    dividend_mode：复权模式（"front" 前复权 / "back" 后复权），K线取数透传给 TQ。
    stats：F1 数据质量累计容器（可选）；传入后按主区间 [start, end] 统计原始/保留/
        剔除根数，不传时取数行为与改动前逐字一致。
    """
    # 实盘占用再判一次（2026-12-25）：发起回测到取数之间可能刚启动实盘会话；
    # 此时闸的时段策略挡不住（收盘后 P2 是放行的），必须在这里直接失败。
    _live_busy = live_tq_occupancy_reason()
    if _live_busy:
        raise TdxTaskBlocked(
            _live_busy, priority=P2, reason="live_session_running")
    stocks = pool_codes if pool_codes is not None else _pool_stocks(ps, db)
    if not stocks:
        return {}
    periods = _strategy_periods(ps, db)
    # 批次 9a：engine=builtin 公式含 FIELD#PERIOD 跨周期引用（如 C#WEEK）→
    # 附加拉取缺失的上级周期 K 线（公式未引用时零改动）；上级周期与 base 同
    # 窗口取数，对齐器按区间归属折算，预热语义与 TQ 一致（前端少量 null 无信号）
    extra_periods: set = set()
    for strat in _portfolio_strategies(ps, db):
        if strat.formula_id is None:
            continue
        formula = db.get(Formula, strat.formula_id)
        if formula is None or formula.engine != "builtin":
            continue
        extra_periods |= cross_periods_of(formula.content)
    for p in sorted(extra_periods - set(periods)):
        periods.append(p)
    warmup_counts = warmup_counts_by_period(ps, db)
    # 预热窗口**按周期分别前推**（2026-12-25 修正）：旧实现取
    # max(_warmup_span_days(p, cnt)) 套给所有周期，日线 300 根的预热窗口（640 天）
    # 被套到了 1m 上 → get_market_data(period="1m", count=-1, 848 天, 60 只) 实测
    # 单次 317–342s（8.4M 根 bar），P2 每片都超时 → 通道隔离、回测必失败。
    # 每个周期只前推自己需要的天数（1m 约 11 天、1d 约 640 天）。
    fetch_start_by_period: Dict[str, date] = {}
    warmup_ratio = _warmup_buffer_ratio()
    if warmup_ratio < _DEFAULT_WARMUP_BUFFER_RATIO:
        logger.warning(
            "[warmup] 预热缓冲系数下调为 %.2f（默认 %.2f）：取数窗口收窄，"
            "预热不足股票数可能上升，请关注后续 [warmup] 预热不足告警",
            warmup_ratio, _DEFAULT_WARMUP_BUFFER_RATIO)
    for period in periods:
        cnt = int(warmup_counts.get(period) or 0)
        span = _warmup_span_days(period, cnt, warmup_ratio) if cnt > 0 else 0
        fetch_start_by_period[period] = (
            start - timedelta(days=span)) if span > 0 else start
    # 同一前推起点的周期合并为一次取数（减少 TQ 往返）；不同起点的周期分开取，
    # 由 TQData 内部按票分片、分钟周期再按自然月分段（片/段间必释放闸）。
    fetch_groups: Dict[date, List[str]] = {}
    for period in periods:
        fetch_groups.setdefault(fetch_start_by_period[period], []).append(period)
    end_str = end.strftime("%Y%m%d")
    # J4 exact 档：不复权取数（公司行为由 corporate_actions 显式记账）
    fetch_mode = _fetch_adjust_mode(dividend_mode)
    cache = default_cache()
    read_through = cache is not None and cache.read_through_enabled
    resume_on = cache is not None and cache.resume_enabled
    raw_by_period: Dict[str, dict] = {}
    missing_by_period: Dict[str, List[str]] = {p: list(stocks) for p in periods}

    def _merge_columns(cur: dict, addition: dict) -> None:
        """按股票列合并同一周期的原始字段，不覆盖已有列、不产生重复列。"""
        for field, df in (addition or {}).items():
            if not isinstance(df, pd.DataFrame):
                cur.setdefault(field, None)
                continue
            prev = cur.get(field)
            if not isinstance(prev, pd.DataFrame):
                cur[field] = df
                continue
            extra = [c for c in df.columns if c not in prev.columns]
            if extra:
                cur[field] = pd.concat([prev, df[extra]], axis=1)

    def _load_cached() -> None:
        """按股票粒度从检查点重建已取数据并刷新待补清单。"""
        assert cache is not None
        for period in periods:
            start_str = fetch_start_by_period[period].strftime("%Y%m%d")
            cached, miss = cache.load_period_partial(
                stocks, period, start_str, end_str, fetch_mode)
            _merge_columns(raw_by_period.setdefault(period, {}), cached)
            missing_by_period[period] = miss

    def _fetch_missing(client: TQData) -> None:
        for group_start in sorted(fetch_groups):
            group_periods = fetch_groups[group_start]
            group_stocks = sorted({
                c for p in group_periods for c in missing_by_period.get(p, [])})
            if not group_stocks:
                continue
            start_str = group_start.strftime("%Y%m%d")
            raw_group = client.get_history_raw(
                stocks=group_stocks, periods=group_periods,
                start=start_str, end=end_str, dividend_type=fetch_mode, count=-1,
            )
            for period, raw in (raw_group or {}).items():
                _merge_columns(raw_by_period.setdefault(period, {}), raw)

    if read_through:
        _load_cached()
        logger.info(
            "[回测] K线读穿透：请求=%d 已缓存=%d 待补=%d periods=%s",
            len(stocks), len(stocks) - len(missing_by_period.get(periods[0], [])),
            len(missing_by_period.get(periods[0], [])), ",".join(periods))
    tq = TQData()
    try:
        _fetch_missing(tq)
    except TdxFetchTimeout as e:
        if not resume_on:
            raise
        logger.warning(
            "[回测] 取数超时，每成功单元已落盘检查点，按股票粒度只补缺失：%s", e)
        # 超时前成功的分片已由 get_history_raw 增量写入 KlineCache
        _load_cached()
        try:
            _fetch_missing(tq)
        except (TdxFetchTimeout, TdxTaskBlocked, TDXConnectionError) as e2:
            logger.error(
                "[回测] 断点续跑补取仍失败，按已取到数据交 0.9 完整性闸裁定：%s", e2)
    result = _convert_market_data_multi(
        raw_by_period, stocks, stats=stats, window=(start, end))
    # 预热覆盖计数：不足只告警留痕，不补拉（补拉会把窗口重新拉长，见上）
    _warn_warmup_shortfall(raw_by_period, fetch_start_by_period, start, warmup_counts)
    # P1-4：取数成功后的旁路台账登记。默认关闭（backtest.kline_ledger.enabled），
    # 关闭时此处直接 return，取数行为/返回结构与改动前逐字一致；失败只告警。
    _record_kline_ledger(
        raw_by_period, stocks, periods,
        min(fetch_start_by_period.values()), end)
    return result


def _warn_warmup_shortfall(
    raw_by_period: dict, fetch_start_by_period: Dict[str, date], start: date,
    warmup_counts: Dict[str, int],
) -> None:
    """预热覆盖可观测计数：某周期在 ``start`` 之前取到的 bar 少于公式需要根数时告警。

    只告警不改行为（补拉会再次把窗口拉长，正是本次要禁掉的形态）：公式预热不足
    会让首根 bar 的公式值无效，属于「静默错信号」风险，必须留痕。停牌/次新股
    常见，所以按股票计数而不是直接失败。
    """
    for period, need in (warmup_counts or {}).items():
        if not need or period not in (raw_by_period or {}):
            continue
        close = ((raw_by_period or {}).get(period) or {}).get("Close")
        if not isinstance(close, pd.DataFrame) or close.empty:
            continue
        start_ts = pd.Timestamp(datetime(start.year, start.month, start.day))
        before = close.loc[close.index < start_ts]
        counts = before.notna().sum()
        counts = counts[counts > 0]
        if counts.empty:
            logger.warning(
                "[warmup] 预热不足：period=%s 需要 %d 根，全部 %d 只股票在 %s 之前"
                " 都没有 bar（窗口起点=%s）；公式首根值可能无效",
                period, need, int(close.shape[1]), start.strftime("%Y%m%d"),
                fetch_start_by_period.get(period, start).strftime("%Y%m%d"))
            continue
        short = int((counts < need).sum())
        logger.info(
            "[warmup] 预热覆盖 period=%s 需要=%d 根 达标=%d/%d 只 最短=%d 根"
            "（窗口起点=%s）",
            period, need, int(len(counts) - short), int(counts.size),
            int(counts.min()), fetch_start_by_period.get(period, start).strftime("%Y%m%d"))
        if short:
            logger.warning(
                "[warmup] 预热不足：period=%s 需要 %d 根，%d/%d 只不足（最短 %d 根）；"
                "相关股票首根 bar 的公式值可能无效，如需完整预热请加大公式预热根数"
                "或检查该周期停牌/上市日",
                period, need, short, int(counts.size), int(counts.min()))


_KLINE_LEDGER_FIELDS = ("Open", "High", "Low", "Close", "Volume", "Amount")


def _record_kline_ledger(raw_by_period: dict, stocks: list, periods: list,
                         fetch_start: date, end: date) -> None:
    """把本次取数结果登记进 K 线覆盖台账（只读接入，默认关闭）。

    台账是旁路能力：只记录实际取到的日期、内部缺日与来源文件指纹，不跳过
    取数、不裁剪区间、不改 ``build_klines`` 的返回值。任何异常都吞掉并告警，
    绝不影响回测主链路。
    """
    try:
        from core.services import kline_coverage_ledger as ledger

        if not ledger.is_enabled():
            return
        try:
            tdx_root = (load_config().get("tdx_path") or "").strip() or None
        except Exception:  # pragma: no cover - 配置异常时退化为不登记指纹
            tdx_root = None
        items = []
        path_cache = {}
        for period in periods:
            raw = (raw_by_period or {}).get(period) or {}
            close_df = raw.get("Close")
            for field in _KLINE_LEDGER_FIELDS:
                df = raw.get(field)
                if df is None:
                    continue
                columns = set(getattr(df, "columns", []))
                for code in stocks:
                    if code not in columns:
                        continue
                    series = df[code]
                    dates = [ts for ts, value in series.items() if pd.notna(value)]
                    if not dates:
                        continue
                    key = (code, period)
                    if key not in path_cache:
                        path_cache[key] = ledger.tdx_source_path(
                            code, period, tdx_root=tdx_root)
                    items.append({
                        "code": code,
                        "period": period,
                        "field": field,
                        "dates": dates,
                        "source": ledger.SOURCE_TDX,
                        "source_path": path_cache[key],
                    })
            # 额外登记整根 bar 的覆盖（以 Close 为准），供默认查询/信任判定使用
            if close_df is not None:
                columns = set(getattr(close_df, "columns", []))
                for code in stocks:
                    if code not in columns:
                        continue
                    dates = [ts for ts, value in close_df[code].items()
                             if pd.notna(value)]
                    if not dates:
                        continue
                    key = (code, period)
                    if key not in path_cache:
                        path_cache[key] = ledger.tdx_source_path(
                            code, period, tdx_root=tdx_root)
                    items.append({
                        "code": code,
                        "period": period,
                        "field": ledger.FIELD_ALL,
                        "dates": dates,
                        "source": ledger.SOURCE_TDX,
                        "source_path": path_cache[key],
                    })
        if items:
            ledger.record_observations(
                items, requested_start=fetch_start, requested_end=end)
    except Exception:  # noqa: BLE001 台账是旁路，失败不得影响回测
        logger.warning("K 线覆盖台账登记失败（忽略，不影响回测）", exc_info=True)


def build_index_close_series(
    codes: List[str], start: date, end: date, batch_size: int = 0,
    dividend_mode: str = "exact", diag: Optional[dict] = None,
) -> Dict[str, Dict[date, Decimal]]:
    """取指数日线收盘价。batch_size>0 时分批取数（行业指数 128 个用）。

    ``diag``（可选）：诊断出口。本函数为避免整批失败拖垮调用方，异常与空返回
    都是 ``continue``；不传 diag 时行为逐字不变，传了则回填：

    - ``errors``：TQ 调用异常摘要（通道不可用/超时/桥拒绝等真实原因）；
    - ``empty_batches``：TQ 返回空结构（无 raw / 无 1d / 无 Close）的批次数；
    - ``got``：实际取到的代码；``missing_columns``：入参里没取到的代码。

    调用方据此区分「通道不可用」与「代码不被支持」，不再统一报同一句话。
    """
    wanted = [c for c in dict.fromkeys(codes) if c]
    if not wanted:
        return {}
    start_str = start.strftime("%Y%m%d")
    end_str = end.strftime("%Y%m%d")
    # J4 exact 档：指数同样按不复权取（无公司行为，仅口径统一）
    fetch_mode = _fetch_adjust_mode(dividend_mode)
    chunks = ([wanted[i:i + batch_size]
               for i in range(0, len(wanted), batch_size)]
              if batch_size else [wanted])
    out: Dict[str, Dict[date, Decimal]] = {}
    errors: List[str] = []
    empty_batches = 0
    for chunk in chunks:
        try:
            raw = TQData().get_history_raw(
                stocks=chunk,
                periods=["1d"],
                start=start_str,
                end=end_str,
                dividend_type=fetch_mode,
                count=-1,
            )
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        if not isinstance(raw, dict) or not raw:
            empty_batches += 1
            continue
        period = raw.get("1d")
        if not isinstance(period, dict):
            empty_batches += 1
            continue
        close_df = period.get("Close")
        if close_df is None:
            empty_batches += 1
            continue
        columns = getattr(close_df, "columns", [])
        for code in chunk:
            if code not in columns or code in out:
                continue
            series: Dict[date, Decimal] = {}
            for ts in close_df.index:
                val = close_df.loc[ts, code]
                if _is_nan(val):
                    continue
                d = ts.date() if hasattr(ts, "date") else ts
                if isinstance(d, datetime):
                    d = d.date()
                series[d] = _to_decimal(val)
            if series:
                out[code] = series
    if diag is not None:
        diag["errors"] = errors
        diag["empty_batches"] = empty_batches
        diag["got"] = sorted(out)
        diag["missing_columns"] = [c for c in wanted if c not in out]
    return out


def index_fetch_error_hint(code: str, diag: Optional[dict] = None) -> str:
    """指数取数失败原因的人话描述（区分通道故障 / 返回空 / 代码不支持）。

    此前三处分析块（危机Alpha/市场状态/持续性）把取数异常吞成同一句
    「TQ 取数失败或代码不被支持」，真实原因（闸拒绝/超时/连接断开）看不到，
    排查时容易跑偏；这里按 diag 给出可执行的判断。
    """
    d = diag or {}
    errors = d.get("errors") or []
    got = d.get("got") or []
    if errors:
        return (f"TQ 取数异常（{errors[0]}），行情通道可能不可用；"
                "通道恢复后点「重新计算」即可，无需重跑回测")
    if not got:
        return "TQ 返回空数据（行情通道无响应），通道恢复后点「重新计算」即可"
    return f"TQ 返回数据中不含 {code}，该指数代码可能不被支持"


def build_benchmark_data(
    ps, start: date, end: date, db: Session = None, dividend_mode: str = "exact"
) -> Dict[date, Decimal]:
    index_code = getattr(ps, "benchmark_index", None) or DEFAULT_BENCHMARK_CODE
    return build_index_close_series(
        [index_code], start, end, dividend_mode=dividend_mode,
    ).get(index_code, {})


def build_gate_ohlcv(code: str, start: date, end: date,
                     period: str = "1d", *,
                     raise_gate_errors: bool = False) -> pl.DataFrame:
    """取门控基准指数的 OHLCV（默认前复权日线）供内置公式计算。

    与 build_index_close_series 分开：门控公式需要 High/Low/Open/Volume
    （角度线/形态/量能分都用得上），单收 close 不足以复现状态机。
    取数失败或列缺失 → 返回空 DataFrame（由调用方统一报错）。

    ``raise_gate_errors=True``：TQ 通道类异常（闸拒绝 / 等待超时 / 通道不可用）
    原样上抛，供实盘与看板区分「闸拒绝 / 超时 / 真无数据」三种原因；默认 False
    保持回测既有「空表 + 统一报错」语义不变。
    """
    try:
        raw = TQData().get_history_raw(
            stocks=[code],
            periods=[period],
            start=start.strftime("%Y%m%d"),
            end=end.strftime("%Y%m%d"),
            dividend_type="front",
            count=-1,
        )
    except TDXConnectionError:
        if raise_gate_errors:
            raise
        logger.exception("门控基准 %s 取数异常", code)
        return pl.DataFrame()
    except Exception:
        logger.exception("门控基准 %s 取数异常", code)
        return pl.DataFrame()
    frame = (raw or {}).get(period) or {}
    close_df = frame.get("Close")
    if close_df is None or getattr(close_df, "empty", True):
        return pl.DataFrame()
    cols = {}
    for name in ("Open", "High", "Low", "Close", "Volume"):
        col = frame.get(name)
        if col is None or code not in getattr(col, "columns", []):
            return pl.DataFrame()
        cols[name] = [None if _is_nan(v) else float(v) for v in col[code].to_list()]
    df = pl.DataFrame({"datetime": list(close_df.index), **cols})
    return df.drop_nulls().sort("datetime")


def _gate_ohlcv_with_retry(code: str, start: date, end: date, *,
                           raise_gate_errors: bool = False,
                           attempts: int = 2,
                           backoff: float = 1.5) -> pl.DataFrame:
    """门控基准取数：区分「通道忙 / 通道不可用 / 真无 K 线」，并对抖动重试一次。

    2026-12-10 实证：通达信抖动/重连窗口里 ``get_history_raw`` 返回空，原实现把
    空表一律翻译成「无 K 线，请确认该指数已在通达信中下载」——同一时刻
    ``/market-gate/status`` 却能取到 550 根，用户被误导去下载数据。因此：

    - ``TDXLockTimeout``：通道被其它任务占用，重试只会在同一把锁上再等一个超时
      周期，直接按「通道忙」报错，文案点明**不是数据缺失**；
    - 其它 ``TDXConnectionError``：连接抖动（进程重启/DLL 重连，通常 1–2s 完成），
      退避 1.5s 重试一次；
    - 重试仍失败：按「通道不可用」报错并附原因；
    - 返回空表（取数成功但无数据）：调用方按「真无 K 线」提示下载。

    ``raise_gate_errors=True``（实盘/看板）保持原有语义：TDX 异常原样上抛，不重试
    ——P0 轮询有自己的下一轮节奏，上层要按闸拒绝/超时/不可用分别处理。
    """
    if raise_gate_errors:
        return build_gate_ohlcv(code, start, end, raise_gate_errors=True)
    rounds = max(int(attempts), 1)
    last_exc: Optional[BaseException] = None
    for attempt in range(rounds):
        try:
            return build_gate_ohlcv(code, start, end, raise_gate_errors=True)
        except TDXLockTimeout:
            raise MarketGateUnavailableError(
                f"门控基准 {code} 取数失败：TQ 通道正被其它任务占用。"
                f"这是通道占用，不是指数数据缺失，请稍后重试。"
            ) from None
        except TDXConnectionError as exc:
            last_exc = exc
            if attempt + 1 < rounds:
                time.sleep(max(float(backoff), 0.0))
    raise MarketGateUnavailableError(
        f"门控基准 {code} 取数失败：TQ 通道不可用（{last_exc}）。"
        f"请确认通达信已启动并登录行情后重试。"
    ) from last_exc


def build_single_gate_tracker(code: str, engine: str, formula_name: str | None,
                              start: date, end: date, *,
                              raise_gate_errors: bool = False):
    """单指数门控 tracker（python=内置 M 状态机 / tdx=客户端公式库）。

    取数/公式无结果一律抛 ValueError——门控开启却静默放行等于没开，
    宁可让本轮失败并给出可操作提示（路由层转 HTTP 400）。
    ``raise_gate_errors=True`` 透传给取数层：闸拒绝/超时原样上抛（实盘用）。
    """
    fetch_start = start - timedelta(days=GATE_WARMUP_DAYS)
    if (engine or "python").lower() == "tdx":
        fname = formula_name or GATE_FORMULA_NAME_DEFAULT
        raw = TQFormula().compute(
            fname, "", [code], period="1d", count=-1,
            start_time=fetch_start.strftime("%Y%m%d"),
            end_time=end.strftime("%Y%m%d"),
        )
        states, strengths = parse_tdx_gate_outputs(raw or {}, code)
    else:
        ohlcv = _gate_ohlcv_with_retry(
            code, fetch_start, end, raise_gate_errors=raise_gate_errors)
        if ohlcv.is_empty():
            raise MarketGateUnavailableError(
                f"门控基准 {code} 取数成功但无 K 线。请确认该指数在通达信中已下载，"
                f"或在组合配置中改用其它基准指数。"
            )
        states, strengths = compute_gate_states(ohlcv)
    if not states:
        raise MarketGateUnavailableError(
            f"门控基准 {code} 历史不足或公式无输出（区间 {fetch_start}~{end}），"
            f"无法判定多空状态。请加长回测区间或补齐指数日线数据。"
        )
    tracker = MarketGateTracker()
    tracker.feed_history(states, strengths)
    return tracker


def build_gate_tracker(ps, start: date, end: date, enabled: bool | None = None,
                       *, raise_gate_errors: bool = False):
    """构建市场多空门控跟踪器（None=未启用）。

    enabled=None 跟随组合 market_gate_enabled；显式 bool 为 run 级覆盖。
    E3：market_gate_indices 非空时按列表逐指数构建并投票；单指数 + any +
    threshold=0 时返回原 MarketGateTracker（旧语义逐字一致）。
    ``raise_gate_errors=True`` 透传给取数层（实盘门控用：闸拒绝/超时要可见）。
    """
    if enabled is None:
        enabled = bool(getattr(ps, "market_gate_enabled", False))
    if not enabled:
        return None
    codes = parse_gate_indices(getattr(ps, "market_gate_indices", None))
    if not codes:
        codes = [getattr(ps, "benchmark_index", None) or DEFAULT_BENCHMARK_CODE]
    engine = (getattr(ps, "market_gate_engine", None) or "python").lower()
    fname = getattr(ps, "market_gate_formula_name", None)
    vote_mode = (getattr(ps, "market_gate_vote_mode", None) or "any").lower()
    threshold = int(getattr(ps, "market_gate_strength_threshold", 0) or 0)
    if len(codes) == 1 and vote_mode == "any" and threshold <= 0:
        return build_single_gate_tracker(
            codes[0], engine, fname, start, end,
            raise_gate_errors=raise_gate_errors)
    trackers = [
        build_single_gate_tracker(
            code, engine, fname, start, end,
            raise_gate_errors=raise_gate_errors)
        for code in codes
    ]
    return CompositeGateTracker(
        trackers, vote_mode=vote_mode, strength_threshold=threshold)


def gate_summary(tracker, ps) -> dict | None:
    """门控摘要（冻结入 params_snapshot，供跨记录口径核对）。"""
    if tracker is None:
        return None
    span = tracker.span()
    codes = parse_gate_indices(getattr(ps, "market_gate_indices", None))
    return {
        "index": getattr(ps, "benchmark_index", None) or DEFAULT_BENCHMARK_CODE,
        "indices": codes or [getattr(ps, "benchmark_index", None)
                             or DEFAULT_BENCHMARK_CODE],
        "vote_mode": (getattr(ps, "market_gate_vote_mode", None) or "any"),
        "strength_threshold": int(
            getattr(ps, "market_gate_strength_threshold", 0) or 0),
        "engine": (getattr(ps, "market_gate_engine", None) or "python"),
        "formula_version": GATE_FORMULA_VERSION,
        "switches": tracker.switches(),
        "span": [str(span[0]), str(span[1])] if span else None,
    }


def _crisis_benchmark_code(ps) -> str:
    return getattr(ps, "benchmark_index", None) or DEFAULT_BENCHMARK_CODE


def _crisis_benchmark_name(code: str) -> str:
    for spec in CRISIS_BENCHMARKS:
        if spec["code"] == code:
            return spec["name"]
    return BENCHMARK_EXTRA_NAMES.get(code, code)


PARAMS_SNAPSHOT_FIELDS = (
    "benchmark_index",
    "initial_capital",
    "max_drawdown",
    "daily_loss_limit",
    "max_holdings",
    "min_commission",
    "buy_commission_rate",
    "sell_commission_rate",
    "stamp_duty_rate",
    # 过户费（双向，2026-11-11）：影响成本/盈亏，必须冻结进快照才可复现
    "transfer_fee_rate",
    "slippage",
    "trading_session",
    "stock_pool_id",
    "position_sizing",
    # #1/#2/W2 新执行约束：影响回测成交/资金行为，冻结以保证结果可复现。
    # （此前缺失——11-fair 的成交量约束仅存于组合表、未进快照，无法仅凭记录复现）
    "price_limit_check_enabled",
    "volume_limit_enabled",
    "volume_limit_ratio",
    "adaptive_slippage_enabled",
    "slippage_impact_coef",
    "cash_enhance_enabled",
    "cash_enhance_equity_threshold",
    "cash_enhance_position_ratio_threshold",
    "equity_cap",
    # 风控冷静期（默认 1）：影响开仓时点 → 必须冻结，否则续跑 checkpoint 不因该列
    # 变化作废（params_fingerprint 的 params 分项直接来自本列表）。
    "risk_cooldown_days",
    # 熔断处置动作（D4，2026-11-18）：notify/halt/half/liquidate 影响触发后的
    # 卖出行为 → 必须冻结，否则新旧结果不可混比。
    "breaker_action",
    # E3 门控维度扩展（2026-11-18，默认值=旧语义）：多指数投票/强度门槛/
    # 空头减仓都会改变判定或卖出行为 → 必须冻结进快照。
    "market_gate_indices",
    "market_gate_vote_mode",
    "market_gate_strength_threshold",
    "market_gate_bear_reduce_ratio",
)

# 复权模式（2026-11-22 口径切换后的语义）：
#   - exact（**默认**）= 不复权取数 + 显式公司行为记账（分红入现金、送转改股数）。
#     不复权历史价永不改变 → 跨日增量回测时间稳定、可复现，与实盘信号口径一致。
#   - front = 前复权取数 + 前复权信号（保留为「展示/对照」档；因子随请求窗口变化，
#     不得再作生产默认，也不用于跨日持久化的记账）。
#   - back  = 后复权（仅供与历史记录对照；长区间价格失真，费用阈值口径已知偏差）。
#   - dual  = 历史兼容档：信号已改为不复权（原「前复权信号」作废），记账仍后复权；
#     保留枚举只为旧记录可读，新跑请用 exact。
DIVIDEND_MODES = ("front", "back", "dual", "exact")
_FORMULA_DIVIDEND_TYPE = {"front": 1, "back": 2, "exact": 0, "dual": 0, "none": 0}

# J3（2026-11-18）口径显式标记：实盘 1d/1w/1mon 桥 /quote 固定 adjust=0（不复权），
# 回测按 dividend_mode 复权 → 除权日附近同一日线公式可能给出不同信号。这是已知
# 口径差异（非缺陷），把两侧口径冻结进 params_snapshot，对照面板据此提示。
LIVE_BRIDGE_ADJUST_MODE = "none"
#: v2（2026-11-22）：默认档由 front 改为 exact，公式信号统一不复权。
#: 版本号进 params_snapshot → 旧记录与新记录天然不可混比（显式可见）。
PRICE_CALIBER_VERSION = "price_caliber_v2"
#: 开仓名额分配口径版本（P0，2026-12-07）：max_holdings 计入同 bar 已分配/在途、
#: 名额被拒可回补、普通路径与行业排序合并为单一分配入口。以上都改变「哪几只
#: 股票拿到名额」→ 结果数值变化；旧记录缺该键即口径未知，不得与新结果混比。
#: 2026-12-18 补齐 industry_rank_enabled / industry_max_per_industry 两项
#: 「同行业持仓上限」口径：只增字段、**不升版本号**——历史 v1 记录缺这两键时按
#: 「未启用」解释（与当时默认行为一致），不因补字段而把旧记录判为 stale。
OPEN_RANK_VERSION = "open_rank_v1"


def _fetch_adjust_mode(dividend_mode: str) -> str:
    """回测复权模式 → 实际取数口径（J4 的 exact 档取不复权）。"""
    return "none" if dividend_mode == "exact" else dividend_mode


# W5-O1b(M4) 扰动值域：策略数值参数的有效区间，越界钳制（装配入口统一生效）。
# capital_ratio 为持仓上限占比 ≤1；比率类 (0,1]；整型 ≥1 在装配处 max(1,·) 已保。
PERTURB_BOUNDS: dict = {
    "capital_ratio": (None, 1.0),
    "single_open_ratio": (0.0, 1.0),
    "add_position_ratio": (0.0, 1.0),
    "reduce_position_ratio": (0.0, 1.0),
    "stop_loss_ratio": (0.0, 1.0),
    "take_profit_ratio": (0.0, 1.0),
    "trailing_stop_ratio": (0.0, 1.0),
}


def clamp_perturbed_value(field: str, value):
    """按 PERTURB_BOUNDS 钳制扰动后的参数值；越界取边界值（丢弃越界方向由
    微扰层 build_perturb_rounds 判定）。无界字段原样返回。"""
    if value is None:
        return value
    lo, hi = PERTURB_BOUNDS.get(field, (None, None))
    try:
        v = float(value)
    except (TypeError, ValueError):
        return value
    if lo is not None and v < lo:
        return lo
    if hi is not None and v > hi:
        return hi
    return value


def _snapshot_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _json_safe(obj):
    """递归清洗分析 payload：NaN/±Inf 浮点 → None。

    分析器在样本不足或零方差场景可能产出非有限浮点（如相关系数 0/0），
    落库用 allow_nan=False 严格 JSON，故在序列化边界统一转 null（与前端
    「安全空值」约定一致），不逐个分析点特判。非 float 类型原样返回。
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# 策略级可复现字段（2026-11-16 P1）：params_snapshot 与增量 checkpoint 指纹共用
# 同一取值口径（incremental_backtest._FP_STRATEGY_FIELDS 直接复用本元组），
# 避免两处对「哪些字段影响结果」态度不一致。
STRATEGY_SNAPSHOT_FIELDS = (
    "id", "name", "formula_id", "period",
    # 风控评估周期（2026-12-25，``strategies.risk_eval_periods``）：NULL=跟随本策略
    # period（＝改动前行为），非空=风控在这些周期的 bar 上评估（信号仍按 period）。
    # 它改变取数周期与风控触发时点 → 进快照与增量指纹；NULL 与显式值必须可区分。
    "risk_eval_periods",
    "signal_frequency", "signal_at", "signal_weekday", "signal_data_end",
    "role", "master_strategy_id", "stock_pool_id", "slave_exit_mode",
    "capital_ratio", "max_positions", "single_open_ratio",
    "stop_loss_ratio", "take_profit_ratio", "trailing_stop_ratio",
    "add_position_threshold", "max_add_count", "add_position_ratio",
    "reduce_position_ratio",
    # 不设持仓上限 + 动态等权（默认关）：开关/上限/最小金额/批次版本均改变
    # 开仓定量与名额 → 全部进快照与增量指纹
    "unlimited_equal_weight_enabled", "single_position_cap_pct",
    "single_position_cap_enforcement", "equal_weight_min_position_amount",
    "equal_weight_batch_version",
    "rotation_enabled", "rotation_momentum_bars", "rotation_hysteresis",
    "regime_filter_enabled", "trend_trailing_stop_ratio", "trend_max_positions",
    # E3 策略级门控覆盖（默认 inherit=跟随组合）：改变开仓拦截 → 进指纹
    "market_gate_mode",
    "exposure_cap_enabled", "risk_timing",
    "max_order_amount", "requote_enabled", "requote_max_attempts",
    "requote_price_mode", "requote_max_slippage_ticks",
    "split_order_enabled", "split_order_threshold",
    "split_order_count", "split_order_min_qty", "split_order_interval_seconds",
    "split_order_interval_jitter", "split_order_volume_pct",
)


def _strategy_snapshot_rows(strategies) -> List[dict]:
    """策略对象 → 纯 JSON 行（Decimal/日期经 _snapshot_value 归一，按 id 排序）。"""
    rows = [
        {field: _snapshot_value(getattr(s, field, None))
         for field in STRATEGY_SNAPSHOT_FIELDS}
        for s in (strategies or [])
    ]
    rows.sort(key=lambda r: (r.get("id") is None, r.get("id") or 0))
    return rows


def build_corporate_timeline(db: Session, start: Optional[date] = None,
                             end: Optional[date] = None):
    """读取手工事件表 → ``CorporateActionTimeline``（None 语义由调用方决定）。

    - ``end``：只取 ``ex_date <= end``（未来事件不能提前生效）；
    - ``start``：过滤掉起点之前的一次性事件（否则首日会补发历史分红），
      但保留「起点前开始、起点后仍在停牌」的 suspend 事件（停牌闸需要它）。
    """
    query = db.query(CorporateAction)
    if end is not None:
        query = query.filter(CorporateAction.ex_date <= end)
    rows = query.order_by(
        CorporateAction.ex_date, CorporateAction.code).all()
    if start is not None:
        rows = [
            r for r in rows
            if r.ex_date >= start
            or (r.event_type == "suspend"
                and (r.end_date is None or r.end_date >= start))
        ]
    return build_timeline_from_rows(rows)


DATA_FINGERPRINT_VERSION = "data_fingerprint_v1"


def build_data_fingerprint(klines: dict, start: date, end: date) -> dict:
    """回测数据指纹（P1-5）：每票「首根/最后一根/行数」+ 区间摘要 hash。

    只读快照元数据，**不参与任何计算**，也不改动 bar 选择。用于事后判断
    「两次回测结果差异是否来自行情数据本身」。
    """
    per_code: Dict[str, Dict[str, dict]] = {}
    digest = hashlib.sha256()
    for code in sorted((klines or {}).keys()):
        per_period = klines[code] or {}
        for period in sorted(per_period.keys()):
            df = per_period.get(period)
            if df is None or len(df) == 0 or "datetime" not in df.columns:
                continue
            stamps = [_normalize_ts(x) for x in df["datetime"].to_list()]
            if not stamps:
                continue
            first = min(stamps).date().isoformat()
            last = max(stamps).date().isoformat()
            n = len(stamps)
            per_code.setdefault(code, {})[period] = {
                "bars": n, "first": first, "last": last,
            }
            digest.update(f"{code}|{period}|{n}|{first}|{last};".encode("utf-8"))
    return {
        "version": DATA_FINGERPRINT_VERSION,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "codes": len(per_code),
        "hash": digest.hexdigest()[:16],
        "per_code": per_code,
        "note": "每票首根/最后一根/行数；仅快照元数据，不参与计算",
    }


def attach_data_fingerprint(rec, fingerprint: dict) -> None:
    """把数据指纹并入 ``params_snapshot['data']``（不清空已有键）。"""
    if rec is None or not fingerprint:
        return
    payload = json.loads(rec.params_snapshot or "{}")
    payload["data"] = fingerprint
    rec.params_snapshot = json.dumps(payload, ensure_ascii=False, sort_keys=True)


def validate_exit_mode_fields(exit_mode, time_stop_bars) -> Optional[str]:
    """回测退出模式统一校验（单组合/多组合/walk-forward/参数微扰共用）。

    返回可读错误或 None；非法值一律拒绝（不静默回落 live），signal/hybrid
    必须配正的最长持有交易日，否则会静默退化成纯公式退出/等同 live。
    """
    mode = exit_mode or "live"
    if mode not in EXIT_MODES:
        return f"exit_mode 仅支持 {'/'.join(EXIT_MODES)}，收到 {exit_mode!r}"
    if is_time_stop_mode(mode) and not (
            time_stop_bars is not None and int(time_stop_bars) > 0):
        return (f"exit_mode={mode} 必须同时提供正的 time_stop_bars"
                f"（最长持有交易日），收到 {time_stop_bars!r}")
    return None


def apply_strategy_exit_mode(portfolio, exit_mode: str,
                             time_stop_bars=None) -> None:
    """把 run 级退出模式注入已装配 Portfolio 的各策略内存态风控。

    只改 ``StrategyRiskManager`` 实例，不写策略表；实盘装配不经过这里，
    因此实盘恒 live、订单/净值逐字不变。单组合与多组合共用同一实现。
    """
    bars = (
        int(time_stop_bars)
        if time_stop_bars is not None and int(time_stop_bars) > 0
        else None)
    for ctx in getattr(portfolio, "strategies", None) or []:
        srm = getattr(ctx, "strategy_risk", None)
        if srm is not None:
            srm.exit_mode = exit_mode
            srm.time_stop_bars = bars


def build_params_snapshot(ps, dividend_mode: str = "exact",
                          fee_reserve_enabled: bool = False,
                          bond_t0_enabled: bool = False,
                          bond_lot_enabled: bool = False,
                          adaptive_slippage_enabled: bool | None = None,
                          slippage_impact_coef=None,
                          volume_limit_enabled: bool | None = None,
                          volume_limit_ratio=None,
                          equity_cap=None,
                          equity_cap_mode: str = "cap",
                          capacity_model_version: str | None = None,
                          liquidity_caliber: str = "same_day_bar",
                          liquidity_caliber_source: str = "default",
                          slippage_caliber: str = "same_day_bar",
                          slippage_caliber_source: str = "default",
                          daily_close_peak_enabled: bool = False,
                          daily_loss_basis: str = "equity",
                          data_start: str | None = None,
                          strategies: Optional[list] = None,
                          stock_pool_codes: Optional[dict] = None,
                          market_gate_enabled: bool | None = None,
                          gate_summary: dict | None = None,
                          corporate_actions: dict | None = None,
                          pool_timeline: dict | None = None,
                          execution: dict | None = None,
                          open_rank: dict | None = None,
                          stochastic_slippage_bps=None,
                          stochastic_seed: int = 20261209,
                          stock_pool_ids: Optional[list] = None,
                          exit_mode: str = "live",
                          time_stop_bars: Optional[int] = None,
                          exit_mode_source: Optional[str] = None,
                          cost_caliber: Optional[dict] = None,
                          profile_defaults_applied: Optional[list] = None) -> str:
    # 门控开关未显式传入时跟随组合配置（指纹/快照共用同一口径）
    if market_gate_enabled is None:
        market_gate_enabled = bool(getattr(ps, "market_gate_enabled", False))
    payload = {
        field: _snapshot_value(getattr(ps, field, None))
        for field in PARAMS_SNAPSHOT_FIELDS
    }
    payload["dividend_mode"] = dividend_mode
    # 组合多池（2026-12-17）：冻结完整池集合，老记录缺键=单主池口径。
    payload["stock_pool_ids"] = (
        list(stock_pool_ids) if stock_pool_ids else
        ([int(ps.stock_pool_id)] if getattr(ps, "stock_pool_id", None) else []))
    # 口径版本标记（2026-11-16 P1 核查）：
    #   - no_trade_bar_policy：无成交假 bar（Volume=0 且 OHLC=前收）整行剔除；
    #   - stamp_duty_segments：卖出印花税分段表（2023-08-28 前 0.1%）；
    # 两者都会改变历史回测的成本/成交结果，旧快照缺这两项即不可与新结果混比。
    payload["no_trade_bar_policy"] = NO_TRADE_BAR_POLICY
    payload["stamp_duty_segments"] = STAMP_DUTY_SEGMENTS_VERSION
    # 成交端金额复核口径（2026-12-08）：单笔上限/单仓预算改按**实际成交价**重算
    # 整手股数（此前只按信号 bar 价审批）。会改变跳空/顺延单的成交股数，
    # 旧快照缺该键即旧口径（成交额可越上限），禁止与新结果混比。
    payload["fill_amount_cap_version"] = FILL_AMOUNT_CAP_VERSION
    # 随机滑点（可选压力测试增量，2026-12-09）：写入口径版本与 bps/seed。
    # 0bps=关闭（默认，旧行为）；正数=单边不利抖动 + 金额收敛复核，结果不可与
    # 确定性滑点混比。快照始终写键，旧记录缺键按 0bps 解释。
    payload["stochastic_slippage_version"] = STOCHASTIC_SLIPPAGE_VERSION
    payload["stochastic_slippage_bps"] = float(
        stochastic_slippage_bps if stochastic_slippage_bps is not None else 0)
    payload["stochastic_seed"] = int(stochastic_seed or 20261209)
    # 成交金额/费用按分入账（2026-12-14）：引擎现金扣减与交易明细落库逐字段同值，
    # 消除 cash_flow / cash_cumulative 的分以下残差。旧记录缺键=未舍入口径，
    # 两者数值不可混比（会影响现金边界单与净值末位）。
    payload["fee_rounding_version"] = FEE_ROUNDING_VERSION
    # 成交量闸门流动性口径（2026-11-19，默认关闭不改历史结果）：
    #   same_day_bar=成交当根 bar 量（旧口径，缺省/不选新选项即此值）；
    #   prev5d_avg=前 5 个交易日日均量（显式选择才生效）。
    # 详情页据此显示口径标记、禁止两批结果混看；旧记录缺该键视为 same_day_bar。
    payload["liquidity_caliber"] = (
        liquidity_caliber if liquidity_caliber in LIQUIDITY_CALIBERS
        else "same_day_bar")
    # 口径来源（2026-12-05）：run=回测弹窗显式覆盖 / portfolio=组合级默认 /
    # default=旧行为兜底。老记录缺键一律按 default 解释，不改历史结果。
    payload["liquidity_caliber_source"] = (
        liquidity_caliber_source if liquidity_caliber_source in
        ("run", "portfolio", "default") else "default")
    # 自适应滑点分母口径（2026-12-05）：与流动性口径独立，旧记录缺键视为
    # same_day_bar（成交当根 bar 全天量）。详情页据此标注，禁止混比。
    payload["slippage_caliber"] = (
        slippage_caliber if slippage_caliber in SLIPPAGE_CALIBERS
        else "same_day_bar")
    payload["slippage_caliber_source"] = (
        slippage_caliber_source if slippage_caliber_source in
        ("run", "portfolio", "default") else "default")
    # 费用阈值币种口径（2026-11-16 B3，已知限制）：min_commission（最低 5 元）/
    # max_order_amount / equity_cap 都以「元」为单位，而成交额 = 价格×数量；back/
    # dual 模式下记账价是**后复权价**，长区间可把价格放大数倍 → 按缩放后的金额
    # 判「最低佣金」和「单笔上限」：5 元最低佣金实际几乎不触发，单笔上限等效收紧。
    # 两种修法（按复权因子还原到未复权空间 / 直接改用未复权价判定）都需新增
    # 复权因子或原始价数据源，改动面大（取数层 + 引擎 + 校验），本轮不硬改，
    # 只冻结口径标记，跨记录比较/解释费用时先看这一项。
    payload["fee_threshold_basis"] = (
        "adjusted_price_space_v1"
        if dividend_mode in ("back", "dual") else "raw_price_space_v1")
    # J3 口径显式声明：回测取数口径 vs 实盘桥行情口径一并冻结，供对照面板/复盘
    # 判断「除权日附近信号不一致」是口径差异还是策略缺陷。
    payload["price_caliber"] = {
        "version": PRICE_CALIBER_VERSION,
        "backtest_adjust": dividend_mode,
        "backtest_fetch_adjust": _fetch_adjust_mode(dividend_mode),
        # 公式信号口径：exact/dual 为 none（与实盘桥 /quote 一致），front/back 随档位
        "signal_adjust": (
            "none" if dividend_mode in ("exact", "dual") else dividend_mode),
        "live_bridge_adjust": LIVE_BRIDGE_ADJUST_MODE,
        "aligned_with_live": (
            _fetch_adjust_mode(dividend_mode) == LIVE_BRIDGE_ADJUST_MODE),
    }
    # 复权基准随取数窗口变化（同一票同日，2015 起取数 vs 2023 起取数的后复权价
    # 比值可达 0.3154，最大 25.7 倍）——不是缺陷，但跨记录比价必须确认同源。
    # 落「本次取数起始日期 + 复权模式」，日后比对先看这两项是否一致。
    if data_start:
        payload["data_start_date"] = str(data_start)
    # run 级可选开关/覆盖冻结入快照，保证结果可复现：
    # 费用预留/可转债 T+0/转债 10 张（均默认关）；自适应滑点/成交量/容量 run 级覆盖（None=用组合默认）
    payload["fee_reserve_enabled"] = bool(fee_reserve_enabled)
    payload["bond_t0_enabled"] = bool(bond_t0_enabled)
    payload["bond_lot_enabled"] = bool(bond_lot_enabled)
    payload["daily_close_peak_enabled"] = bool(daily_close_peak_enabled)
    payload["daily_loss_basis"] = daily_loss_basis
    # 回测退出模式（run 级）：老记录缺 exit_mode 键 = live（与实盘逐字一致），
    # 新记录显式写 mode + time_stop_bars，跨模式比较先看此项。
    payload["exit_mode"] = exit_mode if exit_mode in EXIT_MODES else "live"
    payload["time_stop_bars"] = (
        int(time_stop_bars) if time_stop_bars is not None and int(time_stop_bars) > 0 else None
    )
    # 模式来源（多组合 run 级）：run=本次回测显式下发 / default=未下发按 live。
    # 单组合不写该键（老记录与多组合老记录缺键时按「未标注」解释，不做推断）。
    if exit_mode_source in ("run", "default"):
        payload["exit_mode_source"] = exit_mode_source
    # equity_cap 处理模式（2026-11-19 层 2）：cap=只封顶新开仓定量（旧行为）；
    # distribute=日终把超上限部分作为外部流出扣现。显式写入（老记录缺该键即 cap），
    # 与 equity_cap 一起决定结果可比性。
    payload["equity_cap_mode"] = (
        equity_cap_mode if equity_cap_mode in ("cap", "distribute") else "cap")
    # 容量模型版本（2026-11-19 层 1）：v1=旧口径（4% 成交量闸门/固定单笔上限）；
    # v3-sqrt-…=因果预算 + sqrt 冲击 + 残量按交易日顺延（含全部生效参数）。
    # 改模型/改任一 sqrt 参数都会改变结果数值，
    # 老记录缺该键即 v1，跨记录比较先看此项。
    payload["capacity_model_version"] = capacity_model_version or "v1"
    for name, val in (
        ("adaptive_slippage_enabled", adaptive_slippage_enabled),
        ("slippage_impact_coef", slippage_impact_coef),
        ("volume_limit_enabled", volume_limit_enabled),
        ("volume_limit_ratio", volume_limit_ratio),
        ("equity_cap", equity_cap),
    ):
        if val is not None:
            payload[name] = _snapshot_value(val)
    # 成本口径来源块（2026-12-24）：只描述「哪个入口、哪一档」，不改撮合。
    # 老记录缺该键=未标注，需按 fee_reserve_enabled 等散键推断。
    if cost_caliber:
        payload["cost_caliber"] = cost_caliber
    # 2026-12-23（死链修复）：execution_profile 只对调用方未显式下发的字段补默认值，
    # 这里冻结「哪些字段是 profile 补的」，否则审计分不清 3% 是用户设的还是被覆盖的。
    if profile_defaults_applied:
        payload["profile_defaults_applied"] = sorted(profile_defaults_applied)
    # 策略级参数与股票池成分（2026-11-16 P1）：此前只冻结组合级字段 + stock_pool_id，
    # 策略公式/周期/风控阈值/轮动/主从关系与池内成分全部缺失，bool/数值改动后旧记录
    # 无法解释也无法复现。纯 JSON 字段落库，不新增表列。
    if strategies:
        payload["strategies"] = _strategy_snapshot_rows(strategies)
    if stock_pool_codes:
        payload["stock_pool_codes"] = {
            str(k): sorted(v) for k, v in stock_pool_codes.items()
        }
    # 市场多空门控（2026-11-18）：开关 + 基准指数 + 摘要（含公式版本）。
    # 只在启用时写 gate_index；关闭记录也写 market_gate_enabled=False（显式否定），
    # 与"旧记录缺该键"（口径未知）区分。
    payload["market_gate_enabled"] = bool(market_gate_enabled)
    if market_gate_enabled:
        payload["gate_index"] = getattr(ps, "benchmark_index", None)
        payload["gate_formula_version"] = GATE_FORMULA_VERSION
        # E3 门控扩展口径（默认值 = 单指数 / any / 不设门槛 / 不减仓）
        payload["gate_config"] = {
            "indices": parse_gate_indices(getattr(ps, "market_gate_indices", None)),
            "vote_mode": (getattr(ps, "market_gate_vote_mode", None) or "any"),
            "strength_threshold": int(
                getattr(ps, "market_gate_strength_threshold", 0) or 0),
            "bear_reduce_ratio": float(
                getattr(ps, "market_gate_bear_reduce_ratio", 0) or 0),
        }
    if gate_summary:
        payload["gate_summary"] = gate_summary
    # 公司行为（J1/J2，2026-11-18）：显式写否定值，区分「功能关闭」与「旧记录缺键」。
    # 事件集合摘要 digest 进快照 → 事件内容变更后旧记录不可与新记录混比。
    payload["corporate_actions"] = corporate_actions or {
        "version": CORPORATE_ACTION_VERSION,
        "enabled": False,
        "dividend_reinvest_enabled": False,
        "suspension_dispose_days": 0,
        "delist_force_close_enabled": False,
        "event_count": 0,
        "events_digest": None,
    }
    # 时点股票池（J7，2026-11-18）：显式否定值兜底；digest 随成员区间变动。
    payload["pool_timeline"] = pool_timeline or {
        "version": POOL_TIMELINE_VERSION,
        "enabled": False,
        "digest": None,
        "interval_count": 0,
    }
    # 执行档位（N1，2026-11-18）：legacy = 显式维持旧成交口径（不是"缺键"）。
    payload["execution"] = execution or {
        "profile": "legacy",
        "partial_fill_enabled": False,
        "first_bar_no_fill": False,
        "price_limit_check_enabled": True,
        "volume_limit_enabled": False,
        "adaptive_slippage_enabled": False,
        "daily_close_peak_enabled": False,
    }
    # 开仓名额分配口径（P0，2026-12-07）：mode=code_order/random/industry/signal_strength，
    # 决定同一 bar 多个 OPEN 候选里「谁拿名额」→ 直接改变成交明细与收益曲线。
    # 版本号恒定写入（旧记录缺该键 = 旧口径，口径未知 → 不可混比）。
    _open_rank = dict(open_rank or {})
    # 同行业持仓上限（2026-12-18）：与 mode 一样改变「谁拿名额」，此前未冻结 →
    # 实盘绑定回测时无法核对。新记录显式写 False/0（=当时默认行为），旧记录缺键
    # 由一致性校验按默认解释，不会误判为漂移。
    try:
        _ind_cap = max(0, int(_open_rank.get("industry_max_per_industry") or 0))
    except (TypeError, ValueError):
        _ind_cap = 0
    payload["open_rank"] = {
        "version": OPEN_RANK_VERSION,
        "mode": str(_open_rank.get("mode") or "code_order"),
        "seed": _open_rank.get("seed"),
        "industry_rank_enabled": bool(_open_rank.get("industry_rank_enabled", False)),
        "industry_max_per_industry": _ind_cap,
    }
    # 资金池（0021 A5）：开关开启才冻结版本口径；关闭（默认）不写该键，
    # 保证旧快照逐位一致。额度快照 entitlement_json 由 B3 接入后随快照写入。
    if CapitalPoolSwitches.from_config(load_config() or {}).capital_pool_enabled:
        payload["capital_pool"] = build_capital_pool_version()
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def snapshot_benchmark_code(params_snapshot) -> Optional[str]:
    if not params_snapshot or not isinstance(params_snapshot, (str, bytes, bytearray)):
        return None
    try:
        data = json.loads(params_snapshot)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    code = data.get("benchmark_index")
    if isinstance(code, str) and code:
        return code
    return None


def resolve_crisis_benchmark(rec, row, ps) -> dict:
    live_code = _crisis_benchmark_code(ps)
    stored_code = getattr(row, "benchmark_code", None) if row is not None else None
    stored_name = getattr(row, "benchmark_name", None) if row is not None else None
    snap_code = snapshot_benchmark_code(getattr(rec, "params_snapshot", None))
    from_snapshot = snap_code is not None
    if from_snapshot:
        used_code = snap_code
    elif stored_code:
        used_code = stored_code
    else:
        used_code = live_code
    return {
        "from_snapshot": from_snapshot,
        "mismatch": used_code != live_code,
        "benchmark_code": used_code,
        "benchmark_name": _crisis_benchmark_name(used_code),
        "live_benchmark_code": live_code,
        "live_benchmark_name": _crisis_benchmark_name(live_code),
        "stored_benchmark_code": stored_code,
        "stored_benchmark_name": stored_name,
    }


def _crisis_nav_from_snapshots(snapshots: List[dict]) -> pd.Series:
    points = {}
    for snap in snapshots:
        d = snap.get("snap_date")
        v = snap.get("total_value")
        if d is None or v is None:
            continue
        if isinstance(d, datetime):
            d = d.date()
        points[d] = float(v)
    if not points:
        return pd.Series(dtype=float)
    return pd.Series(points, dtype=float).sort_index()


def _to_close_series(points: Dict[date, Decimal]) -> pd.Series:
    return pd.Series(
        {d: float(v) for d, v in points.items()}, dtype=float
    ).sort_index()


def _upsert_crisis_alpha(
    db: Session,
    record_id: int,
    benchmark_code: str,
    benchmark_name: str,
    status: str,
    error: Optional[str] = None,
    skipped: Optional[List[str]] = None,
    payload: Optional[dict] = None,
) -> BacktestCrisisAlpha:
    row = (
        db.query(BacktestCrisisAlpha)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    if row is None:
        row = BacktestCrisisAlpha(backtest_record_id=record_id)
        db.add(row)
    row.benchmark_code = benchmark_code
    row.benchmark_name = benchmark_name
    row.status = status
    row.error = error
    row.skipped_benchmarks_json = json.dumps(skipped or [], ensure_ascii=False)
    if payload is not None:
        row.payload_json = json.dumps(
            _json_safe(payload), ensure_ascii=False, allow_nan=False)
    elif status == "completed":
        # 成功但无 payload：异常路径，显式清空，避免旧结果冒充新结果
        row.payload_json = None
    # status=failed/insufficient 且未传 payload（TQ 取数失败/样本不足）：
    # 保留上次成功结果，前端回退展示并标注「本次失败」，用户可稍后重算。
    row.computed_at = datetime.now()
    db.commit()
    return row


def _merge_crisis_skipped(base: List[str], extra: List[str]) -> List[str]:
    out = list(base)
    for name in extra:
        if name not in out:
            out.append(name)
    return out


def compute_and_store_crisis_alpha(
    db: Session,
    record_id: int,
    ps: PortfolioStrategy,
    snapshots: List[dict],
    start: date,
    end: date,
    benchmark_code: Optional[str] = None,
) -> BacktestCrisisAlpha:
    benchmark_code = benchmark_code or _crisis_benchmark_code(ps)
    benchmark_name = _crisis_benchmark_name(benchmark_code)
    codes = [benchmark_code] + [spec["code"] for spec in CRISIS_BENCHMARKS]
    diag: dict = {}
    closes = build_index_close_series(codes, start, end, diag=diag)
    skipped = [
        spec["name"] for spec in CRISIS_BENCHMARKS if spec["code"] not in closes
    ]
    main_closes = closes.get(benchmark_code) or {}
    payload_skipped: List[str] = []
    if not main_closes:
        return _upsert_crisis_alpha(
            db, record_id, benchmark_code, benchmark_name,
            status="failed",
            error="主基准指数无数据：" + index_fetch_error_hint(benchmark_code, diag),
            skipped=_merge_crisis_skipped(skipped, payload_skipped),
        )
    benchmark_closes = {}
    for spec in CRISIS_BENCHMARKS:
        got = closes.get(spec["code"])
        if got:
            benchmark_closes[spec["code"]] = _to_close_series(got)
    try:
        payload, payload_skipped = build_crisis_alpha_payload(
            _crisis_nav_from_snapshots(snapshots),
            benchmark_code,
            benchmark_name,
            _to_close_series(main_closes),
            benchmark_closes,
            getattr(ps, "name", "组合"),
        )
    except ValueError as exc:
        return _upsert_crisis_alpha(
            db, record_id, benchmark_code, benchmark_name,
            status="insufficient", error=str(exc),
            skipped=_merge_crisis_skipped(skipped, payload_skipped),
        )
    return _upsert_crisis_alpha(
        db, record_id, benchmark_code, benchmark_name,
        status="completed", payload=payload,
        skipped=_merge_crisis_skipped(skipped, payload_skipped),
    )


def safe_compute_crisis_alpha(
    db: Session,
    record_id: int,
    ps: PortfolioStrategy,
    snapshots: List[dict],
    start: date,
    end: date,
    benchmark_code: Optional[str] = None,
) -> Optional[BacktestCrisisAlpha]:
    try:
        return compute_and_store_crisis_alpha(
            db, record_id, ps, snapshots, start, end,
            benchmark_code=benchmark_code,
        )
    except Exception as exc:
        db.rollback()
        code = benchmark_code or _crisis_benchmark_code(ps)
        try:
            return _upsert_crisis_alpha(
                db, record_id, code, _crisis_benchmark_name(code),
                status="failed", error=str(exc),
            )
        except Exception:
            db.rollback()
            return None


def recompute_crisis_alpha(db: Session, record_id: int) -> Optional[dict]:
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    if not snaps:
        return {"status": "failed", "error": "该回测无组合日快照，无法计算", "computed_at": None, "skipped_benchmarks": []}
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    if ps is None:
        return {"status": "failed", "error": "组合策略已删除，无法确定基准指数", "computed_at": None, "skipped_benchmarks": []}
    existing = (
        db.query(BacktestCrisisAlpha)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    resolution = resolve_crisis_benchmark(rec, existing, ps)
    row = safe_compute_crisis_alpha(
        db, record_id, ps,
        [{"snap_date": s.snap_date, "total_value": s.total_value} for s in snaps],
        rec.start_date, rec.end_date,
        benchmark_code=resolution["benchmark_code"],
    )
    if row is None:
        return {"status": "failed", "error": "危机Alpha 结果落库失败", "computed_at": None, "skipped_benchmarks": []}
    return {
        "status": row.status,
        "error": row.error,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
        "skipped_benchmarks": (
            json.loads(row.skipped_benchmarks_json)
            if row.skipped_benchmarks_json else []
        ),
        "benchmark_resolution": resolution,
    }


# ---------------------------------------------------------------------------
# 市场状态×绩效分析（FR-11）：regime 分段 + RegimeAlphaAnalyzer，沿用危机模式
# ---------------------------------------------------------------------------
def _upsert_market_regime(
    db: Session,
    record_id: int,
    benchmark_code: str,
    benchmark_name: str,
    status: str,
    error: Optional[str] = None,
    skipped: Optional[List[str]] = None,
    payload: Optional[dict] = None,
) -> BacktestMarketRegimeAnalysis:
    row = (
        db.query(BacktestMarketRegimeAnalysis)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    if row is None:
        row = BacktestMarketRegimeAnalysis(backtest_record_id=record_id)
        db.add(row)
    row.benchmark_code = benchmark_code
    row.benchmark_name = benchmark_name
    row.status = status
    row.error = error
    row.skipped_benchmarks_json = json.dumps(skipped or [], ensure_ascii=False)
    if payload is not None:
        row.payload_json = json.dumps(
            _json_safe(payload), ensure_ascii=False, allow_nan=False)
    elif status == "completed":
        # 成功但无 payload：异常路径，显式清空
        row.payload_json = None
    # status=failed/insufficient 且未传 payload：保留上次成功结果（同危机Alpha口径）
    row.computed_at = datetime.now()
    db.commit()
    return row


# 与危机一致的共同交易日下限（不足标 insufficient，不落 payload）。
# 2026-11-16：由 30 提到 210 —— 市场状态用 MA30W 慢均线（约 150 个交易日）+
# 26 周突破窗口，30 天样本连一周标签都凑不齐，产出的四态统计无意义。
_MARKET_REGIME_MIN_DAYS = 210
# 预热窗口：MA_SLOW_WEEKS=30 周 + 余量，向前多取 40 周仅用于打标预热（标签裁剪到区间）
_MARKET_REGIME_WARMUP_DAYS = 40 * 7
_INDUSTRY_FETCH_BATCH = 40


def _build_industry_attribution(
    snapshots: List[dict], start: date, end: date
) -> dict:
    """行业归因块（TQ I/O 层）。任何异常不影响市场态主链路。

    老记录（快照无 positions_json）→ needs_rerun；
    TQ 行业数据整体不可得 → failed 块；部分不可得则按可得集合计算。
    """
    if not any(s.get("positions") is not None for s in snapshots):
        return needs_rerun_block()
    try:
        tq_data = TQData()
        industries = tq_data.get_industry_list()
        names = {ind["code"]: ind["name"] for ind in industries}
        held_codes = set()
        for snap in snapshots:
            for pos in snap.get("positions") or []:
                code = pos.get("stock_code")
                if code:
                    held_codes.add(code)
        stock_industry: Dict[str, Optional[dict]] = {}
        for code in held_codes:
            try:
                stock_industry[code] = tq_data.get_stock_industry(code)
            except Exception:
                stock_industry[code] = None
        # 命中率排名需要全量行业指数；分批取数
        all_codes = [ind["code"] for ind in industries]
        raw_closes = (build_index_close_series(
            all_codes, start, end, batch_size=_INDUSTRY_FETCH_BATCH)
            if all_codes else {})
        industry_closes = {code: _to_close_series(pts)
                           for code, pts in raw_closes.items()}
        return compute_industry_attribution(
            snapshots, stock_industry, names, industry_closes)
    except Exception as exc:
        return {
            "status": "failed",
            "taxonomy": INDUSTRY_TAXONOMY,
            "error": f"行业归因取数失败：{exc}",
        }


def compute_and_store_market_regime(
    db: Session,
    record_id: int,
    ps: PortfolioStrategy,
    snapshots: List[dict],
    trades: List[BacktestTrade],
    start: date,
    end: date,
    benchmark_code: Optional[str] = None,
) -> BacktestMarketRegimeAnalysis:
    benchmark_code = benchmark_code or _crisis_benchmark_code(ps)
    benchmark_name = _crisis_benchmark_name(benchmark_code)
    # 主基准 + 6 宽基 + 巨潮四象限（风格轮动/分化度/隐含暴露复用 crisis 取数）
    codes = ([benchmark_code]
             + [spec["code"] for spec in CRISIS_BENCHMARKS]
             + [spec["code"] for spec in QUADRANT_STYLE_INDICES])
    # 预热（2026-11-16 P1）：MA30W 慢均线前 30 周恒 range，若只取 [start, end]，
    # 回测前 30 周市场状态全部失真。向前多取 40 周只用于打标，标签再裁回区间；
    # 净值/成交仍只用 [start, end]（nav 索引），不影响指标口径。
    warm_start = start - timedelta(days=_MARKET_REGIME_WARMUP_DAYS)
    diag: dict = {}
    closes = build_index_close_series(codes, warm_start, end, diag=diag)
    main_closes = closes.get(benchmark_code) or {}
    if not main_closes:
        return _upsert_market_regime(
            db, record_id, benchmark_code, benchmark_name,
            status="failed",
            error="主基准指数无数据：" + index_fetch_error_hint(benchmark_code, diag),
        )
    benchmark = _to_close_series(main_closes)
    benchmark_closes: Dict[str, pd.Series] = {}
    for spec in CRISIS_BENCHMARKS:
        got = closes.get(spec["code"])
        if got:
            benchmark_closes[spec["code"]] = _to_close_series(got)
    quadrant_closes: Dict[str, pd.Series] = {}
    for spec in QUADRANT_STYLE_INDICES:
        got = closes.get(spec["code"])
        if got:
            quadrant_closes[spec["code"]] = _to_close_series(got)
    nav = _crisis_nav_from_snapshots(snapshots)
    common = nav.index.intersection(benchmark.index)
    if len(common) < _MARKET_REGIME_MIN_DAYS:
        return _upsert_market_regime(
            db, record_id, benchmark_code, benchmark_name,
            status="insufficient",
            error=(f"策略与基准共同交易日不足{_MARKET_REGIME_MIN_DAYS}天"
                   f"（{len(common)}），无法分析"),
        )
    regime = segment_regime(benchmark, trim_start=start, trim_end=end)
    analyzer = RegimeAlphaAnalyzer(
        nav, benchmark,
        trades=trades, regime_weeks=regime,
        strategy_name=getattr(ps, "name", "组合"),
        benchmark_name=benchmark_name,
        benchmark_closes=benchmark_closes,
        quadrant_closes=quadrant_closes,
    )
    payload = analyzer.analyze()
    payload["industry_attribution"] = _build_industry_attribution(
        snapshots, start, end)
    # FR-20 稳健性：纯快照+基准计算，不触发回测重跑；失败隔离不影响主链路
    names = {spec["code"]: spec["name"] for spec in CRISIS_BENCHMARKS}
    names[benchmark_code] = benchmark_name
    try:
        payload["robustness"] = compute_robustness(
            nav, benchmark,
            benchmark_closes=benchmark_closes,
            benchmark_names=names, primary_code=benchmark_code)
    except Exception as exc:
        payload["robustness"] = {
            "status": "failed", "error": f"稳健性分析计算失败：{exc}"}
    return _upsert_market_regime(
        db, record_id, benchmark_code, benchmark_name,
        status="completed", payload=payload,
    )


def safe_compute_market_regime(
    db: Session,
    record_id: int,
    ps: PortfolioStrategy,
    snapshots: List[dict],
    trades: List[BacktestTrade],
    start: date,
    end: date,
    benchmark_code: Optional[str] = None,
) -> Optional[BacktestMarketRegimeAnalysis]:
    try:
        return compute_and_store_market_regime(
            db, record_id, ps, snapshots, trades, start, end,
            benchmark_code=benchmark_code,
        )
    except Exception as exc:
        db.rollback()
        code = benchmark_code or _crisis_benchmark_code(ps)
        try:
            return _upsert_market_regime(
                db, record_id, code, _crisis_benchmark_name(code),
                status="failed", error=str(exc),
            )
        except Exception:
            db.rollback()
            return None


def recompute_market_regime(db: Session, record_id: int) -> Optional[dict]:
    """离线重算市场状态分析（不重跑回测）：组合快照净值 + 主基准日线 +
    成交流水 → regime 分段 + RegimeAlphaAnalyzer → upsert。"""
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    if not snaps:
        return {"status": "failed", "error": "该回测无组合日快照，无法计算", "computed_at": None, "skipped_benchmarks": []}
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    if ps is None:
        return {"status": "failed", "error": "组合策略已删除，无法确定基准指数", "computed_at": None, "skipped_benchmarks": []}
    existing = (
        db.query(BacktestMarketRegimeAnalysis)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    resolution = resolve_crisis_benchmark(rec, existing, ps)
    trades = (
        db.query(BacktestTrade)
        .filter_by(backtest_record_id=record_id)
        .order_by(BacktestTrade.bar_time, BacktestTrade.id)
        .all()
    )
    row = safe_compute_market_regime(
        db, record_id, ps,
        [{"snap_date": s.snap_date, "total_value": s.total_value,
          "positions": (json.loads(s.positions_json)
                        if s.positions_json is not None else None)}
         for s in snaps],
        trades,
        rec.start_date, rec.end_date,
        benchmark_code=resolution["benchmark_code"],
    )
    if row is None:
        return {"status": "failed", "error": "市场状态分析结果落库失败", "computed_at": None, "skipped_benchmarks": []}
    return {
        "status": row.status,
        "error": row.error,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
        "skipped_benchmarks": (
            json.loads(row.skipped_benchmarks_json)
            if row.skipped_benchmarks_json else []
        ),
        "benchmark_resolution": resolution,
    }


# ---------------------------------------------------------------------------
# 回测稳健性检验（年度/3年滚动/个股集中度/样本内外对比，纯后处理不重跑）
# ---------------------------------------------------------------------------
def _upsert_robustness(
    db: Session, record_id: int, status: str,
    error: Optional[str] = None, payload: Optional[dict] = None,
) -> BacktestRobustnessAnalysis:
    row = (
        db.query(BacktestRobustnessAnalysis)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    if row is None:
        row = BacktestRobustnessAnalysis(backtest_record_id=record_id)
        db.add(row)
    row.status = status
    row.error = error
    if payload is not None:
        row.payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    elif status == "completed":
        # 成功但无 payload：异常路径，显式清空
        row.payload_json = None
    # failed/insufficient 且未传 payload：保留上次成功结果（前端回退展示）
    # 重算要刷新「计算于」：server_default 只在 INSERT 生效，复用旧行会显示过时时间
    row.computed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    db.refresh(row)
    return row


def compute_and_store_robustness(
    db: Session, record_id: int, oos_ratio: float = 0.25,
) -> BacktestRobustnessAnalysis:
    """读已落库快照+成交 → analyze_robustness → upsert。

    纯后处理：直接消费 DB 数据（与复权模式无关），不重跑回测。
    """
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    trades = (
        db.query(BacktestTrade)
        .filter_by(backtest_record_id=record_id)
        .all()
    )
    payload = analyze_robustness(
        snaps=[
            {"snap_date": s.snap_date, "total_value": s.total_value,
             "benchmark_value": s.benchmark_value,
             # 仅末期快照带持仓明细：未实现盈亏需要它（其余快照无需解析）
             "positions": (json.loads(s.positions_json)
                           if i == len(snaps) - 1 and s.positions_json
                           else None)}
            for i, s in enumerate(snaps)
        ],
        trades=[
            {"stock_code": t.stock_code, "trade_type": t.trade_type, "amount": t.amount,
             "commission": t.commission, "stamp_duty": t.stamp_duty,
             "transfer_fee": t.transfer_fee,
             "price": t.price, "quantity": t.quantity, "bar_time": t.bar_time}
            for t in trades
        ],
        oos_ratio=oos_ratio,
    )
    return _upsert_robustness(db, record_id, status="completed", payload=payload)


def safe_compute_robustness(
    db: Session, record_id: int, oos_ratio: float = 0.25,
) -> Optional[BacktestRobustnessAnalysis]:
    """回测完成后的自动稳健性分析：异常不中断主链路，落 status=failed。"""
    try:
        return compute_and_store_robustness(db, record_id, oos_ratio=oos_ratio)
    except Exception as exc:
        db.rollback()
        try:
            return _upsert_robustness(db, record_id, status="failed", error=str(exc))
        except Exception:
            db.rollback()
            return None


def recompute_robustness(db: Session, record_id: int, oos_ratio: float = 0.25) -> Optional[dict]:
    """离线重算稳健性检验（详情页手动触发）。记录不存在返回 None（路由 404）。"""
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    if not snaps:
        return {"status": "failed", "error": "该回测无组合日快照，无法计算", "computed_at": None}
    row = safe_compute_robustness(db, record_id, oos_ratio=oos_ratio)
    if row is None:
        return {"status": "failed", "error": "稳健性分析结果落库失败", "computed_at": None}
    return {
        "status": row.status,
        "error": row.error,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
    }


def recompute_validation(db: Session, record_id: int) -> Optional[dict]:
    """离线重算验证结论全量（capacity + crisis + oos，不重跑回测）。

    与 build_validation_verdict 的差异：数据源全部来自落库（快照/评估/策略配置），
    无 klines → ADV 容量预警无法复算（需逐股日线成交额），静默跳过；
    concentration 从落库 evaluation 取 max_single_weight，敞口上限维度
    （Σ持仓数上限×单仓上限 vs 期末净值）用快照+策略配置重算。
    记录不存在返回 None（路由 404）。
    """
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    if ps is None:
        return {"status": "failed", "error": "组合策略已删除，无法重算"}
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    if not snaps:
        return {"status": "failed", "error": "该回测无组合日快照，无法重算"}
    ev_row = (
        db.query(BacktestEvaluation)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .one_or_none()
    )
    evaluations = {}
    if ev_row is not None and ev_row.max_single_weight is not None:
        evaluations = {"max_single_weight": float(ev_row.max_single_weight)}
    capacity_profile = build_capacity_profile(
        [], None, evaluations,
        getattr(ps, "position_sizing", "dynamic"),
        getattr(ps, "equity_cap", None),
        snapshots=snaps,
        exposure_ceiling=_exposure_ceiling_for_ps(db, ps.id),
    )
    capacity = _format_capacity_warnings(capacity_profile)
    crisis = build_crisis_verification([
        {"snap_date": s.snap_date, "total_value": s.total_value,
         "cash": s.cash, "benchmark_value": s.benchmark_value}
        for s in snaps
    ])
    oos: Optional[dict] = None
    wf = (
        db.query(WalkForwardRun)
        .filter(WalkForwardRun.portfolio_strategy_id == ps.id)
        .order_by(WalkForwardRun.id.desc())
        .first()
    )
    if wf is not None:
        oos = {
            "run_id": wf.id, "name": wf.name,
            "completed_at": wf.completed_at,
            "windows_passed": (json.loads(wf.summary_json or "{}")
                               .get("windows_passed")),
            "overall_pass": (json.loads(wf.summary_json or "{}")
                             .get("overall_pass")),
        }
    payload: dict = {}
    try:
        loaded = json.loads(rec.validation_json) if rec.validation_json else None
    except (TypeError, ValueError):
        loaded = None
    if isinstance(loaded, dict):
        payload = dict(loaded)
    payload.update({
        "capacity": capacity,
        "capacity_metrics": capacity_profile,
        "crisis": crisis,
        "oos": oos,
    })
    # P2/P3 诊断块不在本次重算范围：已有冻结结果原样保留；老记录
    # （validation=null 或早期版本）缺块时用落库决策/成交重建，避免重算把
    # signal_funnel / execution_audit 抹掉（2026-12-07 修复）。
    need_funnel = not isinstance(payload.get("signal_funnel"), dict)
    need_audit = not isinstance(payload.get("execution_audit"), dict)
    if need_funnel or need_audit:
        decisions = (
            db.query(BacktestDecisionEvent)
            .filter_by(backtest_record_id=record_id)
            .order_by(BacktestDecisionEvent.bar_time, BacktestDecisionEvent.id)
            .all()
        )
        trades = (
            db.query(BacktestTrade)
            .filter_by(backtest_record_id=record_id)
            .order_by(BacktestTrade.bar_time, BacktestTrade.id)
            .all()
        )
        decision_payload = [_serialize_decision(d) for d in decisions]
        trade_payload = [_serialize_trade(t) for t in trades]
        if need_funnel:
            payload["signal_funnel"] = build_signal_funnel(
                decision_payload, trade_payload)
        if need_audit:
            # 与详情页同口径：老记录 prev_close 不可得 → 跳空样本 0。
            buy_orders = sum(
                1 for t in trade_payload
                if str(t.get("trade_type")).upper() == "BUY")
            payload["execution_audit"] = build_execution_audit(
                decision_payload, trade_payload, {"buy_orders": buy_orders}, {})
    rec.validation_json = json.dumps(payload, ensure_ascii=False, default=str)
    db.commit()
    return {"status": "ok", "capacity": capacity, "capacity_metrics": capacity_profile,
            "crisis": crisis, "oos": oos,
            "signal_funnel": payload.get("signal_funnel"),
            "execution_audit": payload.get("execution_audit")}


# ---------------------------------------------------------------------------
# 持续性检验（阿尔法衰减 vs 风格钟摆）：分年度超额/风险/交易结构 + 滚动年化
# ---------------------------------------------------------------------------
def _upsert_persistence(
    db, record_id, status, error=None, skipped=None, payload=None,
):
    row = (
        db.query(BacktestPersistenceAnalysis)
        .filter_by(backtest_record_id=record_id).one_or_none()
    )
    if row is None:
        row = BacktestPersistenceAnalysis(backtest_record_id=record_id, status=status)
        db.add(row)
    row.status = status
    row.error = error
    row.skipped_benchmarks_json = json.dumps(skipped or [], ensure_ascii=False) if skipped else None
    if payload is not None:
        # NaN/Inf 会写出非标准 JSON（Python json 默认 allow_nan=True），前端/复核侧
        # JSON.parse 直接失败。与其它落库点同口径：先 _json_safe 再 allow_nan=False。
        row.payload_json = json.dumps(
            _json_safe(payload), ensure_ascii=False, allow_nan=False)
    elif status == "completed":
        # 成功但 payload 为空：显式清空（异常路径）
        row.payload_json = None
    # status=failed 且未传 payload（TQ 取数失败/主基准缺失）：保留上次成功结果，
    # 不得把已有分析清空（前端据此回退展示，用户可稍后重算）。
    row.computed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    db.refresh(row)
    return row


def _serialize_persistence(row) -> dict:
    return {
        "status": row.status,
        "error": row.error,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
        "skipped_benchmarks": (
            json.loads(row.skipped_benchmarks_json) if row.skipped_benchmarks_json else []
        ),
        "data": json.loads(row.payload_json) if row.payload_json else None,
    }


#: 正在计算持续性检验的回测记录（进程内）：自动触发与手动重算共用，
#: 重复触发直接回现状，不重复取指数、不重复算。
_persistence_inflight: set = set()
_persistence_inflight_lock = threading.Lock()


def _persistence_try_begin(record_id: int) -> bool:
    """占用该回测的持续性计算权；已有计算在跑返回 False。"""
    with _persistence_inflight_lock:
        if record_id in _persistence_inflight:
            return False
        _persistence_inflight.add(record_id)
        return True


def _persistence_end(record_id: int) -> None:
    with _persistence_inflight_lock:
        _persistence_inflight.discard(record_id)


def _persistence_running_payload() -> dict:
    """计算进行中且还没有任何落库行时的占位（前端据此显示「计算中」）。"""
    return {"status": "running", "error": None, "computed_at": None,
            "skipped_benchmarks": [], "data": None}


def recompute_persistence(
    db: Session, record_id: int, benchmark_code: Optional[str] = None,
) -> Optional[dict]:
    """计算并落库持续性检验。回测完成自动触发与详情页手动重算共用此实现。

    记录不存在返回 None（路由 404）。
    benchmark_code：可选「判定基准」覆盖。默认用组合基准（resolve_crisis_benchmark
    的解析结果，即组合配置的 benchmark_index）；成长类策略可切到创业板指等，避免用
    沪深300 衡量成长策略时把风格贝塔算进超额。仅作用于本模块，不改组合配置。
    """
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date).all()
    )
    if not snaps:
        return {"status": "failed", "error": "该回测无组合日快照，无法计算",
                "computed_at": None, "skipped_benchmarks": []}
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    if ps is None:
        return {"status": "failed", "error": "组合策略已删除，无法确定基准指数",
                "computed_at": None, "skipped_benchmarks": []}
    resolution = resolve_crisis_benchmark(rec, None, ps)
    if benchmark_code:
        allowed = {ps.benchmark_index} | {spec["code"] for spec in CRISIS_BENCHMARKS}
        if benchmark_code not in allowed:
            raise ValueError(f"判定基准 {benchmark_code} 不受支持，可选：{'、'.join(sorted(allowed))}")
        if benchmark_code != resolution["benchmark_code"]:
            # 与解析主基准同源：宽基集之外的组合基准（如上证50 000016.SH）也要有中文名
            benchmark_name = _crisis_benchmark_name(benchmark_code)
        else:
            benchmark_name = resolution["benchmark_name"]
    else:
        benchmark_code = resolution["benchmark_code"]
        benchmark_name = resolution["benchmark_name"]
    codes = [benchmark_code] + [spec["code"] for spec in CRISIS_BENCHMARKS]
    diag: dict = {}
    if not _persistence_try_begin(record_id):
        # 已有计算在跑（回测刚完成自动触发 / 另一端点了重算）：不重复取数、不重复算
        row = (
            db.query(BacktestPersistenceAnalysis)
            .filter_by(backtest_record_id=record_id).one_or_none()
        )
        return _serialize_persistence(row) if row is not None else _persistence_running_payload()
    try:
        # 状态先行落库：取指数日线是最耗时的环节，详情页/离线报告应能看到「计算中」
        _upsert_persistence(db, record_id, "running")
        closes = build_index_close_series(codes, rec.start_date, rec.end_date, diag=diag)
        skipped = [spec["name"] for spec in CRISIS_BENCHMARKS if spec["code"] not in closes]
        main_closes = closes.get(benchmark_code)
        if not main_closes:
            row = _upsert_persistence(
                db, record_id, "failed",
                error="主基准指数无数据：" + index_fetch_error_hint(benchmark_code, diag),
                skipped=skipped,
            )
            return _serialize_persistence(row)
        nav_series = {s.snap_date: s.total_value for s in snaps}
        utilization_series = {
            s.snap_date: Decimal(str(s.market_value)) / Decimal(str(s.total_value))
            for s in snaps
            if s.total_value is not None and Decimal(str(s.total_value)) > 0
            and s.market_value is not None
        }
        trades = [{
            "bar_time": t.bar_time.date(),
            "trade_type": t.trade_type,
            "amount": t.amount, "commission": t.commission, "stamp_duty": t.stamp_duty,
            "transfer_fee": t.transfer_fee,
            "price": t.price, "quantity": t.quantity,
            "strategy_id": t.strategy_id, "stock_code": t.stock_code,
        } for t in db.query(BacktestTrade).filter_by(backtest_record_id=record_id).all()]
        payload = compute_persistence(
            nav_series, trades,
            {c: closes[c] for c in codes if c in closes},
            benchmark_code, benchmark_name,
            utilization_series=utilization_series,
        )
        if payload.get("status") == "failed":
            row = _upsert_persistence(db, record_id, "failed", error=payload.get("error"), skipped=skipped)
        else:
            row = _upsert_persistence(db, record_id, "completed", skipped=skipped, payload=payload)
        return _serialize_persistence(row)
    except Exception as exc:
        # 计算异常只标本模块 failed（保留上次成功 payload），不能把状态停在 running
        db.rollback()
        try:
            row = _upsert_persistence(db, record_id, "failed", error=str(exc) or repr(exc))
        except Exception:
            db.rollback()
            return {"status": "failed", "error": str(exc) or repr(exc),
                    "computed_at": None, "skipped_benchmarks": [], "data": None}
        return _serialize_persistence(row)
    finally:
        _persistence_end(record_id)


def safe_compute_persistence(
    db: Session, record_id: int, benchmark_code: Optional[str] = None,
) -> Optional[dict]:
    """回测完成后的自动持续性检验（与 safe_compute_robustness 同款安全包装）。

    计算复用 recompute_persistence（详情页手动重算走同一条路径，口径必须一致）；
    任何异常都只把本模块状态落 failed，不中断回测主链路、不改回测记录状态。
    """
    try:
        return recompute_persistence(db, record_id, benchmark_code=benchmark_code)
    except Exception as exc:
        db.rollback()
        try:
            row = _upsert_persistence(db, record_id, "failed", error=str(exc) or repr(exc))
            return _serialize_persistence(row)
        except Exception:
            db.rollback()
            return None


def compute_post_backtest_analyses(
    db: Session, record_id: int, ps: PortfolioStrategy,
    snapshots: List[dict], start: date, end: date,
) -> dict:
    """回测完成后的派生分析：危机 Alpha / 稳健性 / 市场状态×绩效 / 持续性检验。

    单组合 ``run_backtest`` 与多组合 ``run_multi_backtest`` 共用这一条收尾链路
    （同一触发点、同一实现），避免两条路径口径分叉。每块都由 safe_ 包装执行：
    失败只把该块标 failed（含原因），不中断回测主链路、不改回测记录状态。
    返回各块分析行（稳健性的行供 OOS 采纳门槛复用）。
    """
    out = {}
    out["crisis_alpha"] = safe_compute_crisis_alpha(
        db, record_id, ps, snapshots, start, end)
    out["robustness"] = safe_compute_robustness(db, record_id)
    trades_orm = (
        db.query(BacktestTrade)
        .filter_by(backtest_record_id=record_id)
        .order_by(BacktestTrade.bar_time, BacktestTrade.id)
        .all()
    )
    out["market_regime"] = safe_compute_market_regime(
        db, record_id, ps, snapshots, trades_orm, start, end)
    out["persistence"] = safe_compute_persistence(db, record_id)
    return out


# ---------------------------------------------------------------------------
# 换池稳健性对比（Tier2）：克隆组合（同参数仅换池）逐个重跑回测并对比
# ---------------------------------------------------------------------------
def ensure_pool_clone(
    db: Session, source_ps_id: int, pool_id: int, name: str,
) -> PortfolioStrategy:
    """克隆组合：照抄源组合全部字段 + 逐策略克隆（参数一致），仅把组合级/策略级
    股票池都指向目标池。已存在同名组合则复用（幂等）。"""
    existing = db.query(PortfolioStrategy).filter_by(name=name).one_or_none()
    if existing is not None:
        return existing
    src = db.get(PortfolioStrategy, source_ps_id)
    if src is None:
        raise ValueError(f"源组合策略不存在（id={source_ps_id}）")
    clone = PortfolioStrategy(
        name=name, stock_pool_id=pool_id,
        benchmark_index=src.benchmark_index,
        initial_capital=src.initial_capital, max_drawdown=src.max_drawdown,
        daily_loss_limit=src.daily_loss_limit, max_holdings=src.max_holdings,
        min_commission=src.min_commission, buy_commission_rate=src.buy_commission_rate,
        sell_commission_rate=src.sell_commission_rate, stamp_duty_rate=src.stamp_duty_rate,
        transfer_fee_rate=getattr(src, "transfer_fee_rate", None),
        slippage=src.slippage, trading_session=src.trading_session,
    )
    # 可选项/容量/滑点/口径等其余字段逐项照抄 —— 换池对比必须"只有股票池不同"，
    # 否则克隆组合落库默认值会让对比结果失真。
    for _f in (
        "price_limit_check_enabled", "volume_limit_enabled", "volume_limit_ratio",
        "adaptive_slippage_enabled", "slippage_impact_coef", "position_sizing",
        "daily_loss_basis", "equity_cap", "cash_enhance_enabled",
        "cash_enhance_equity_threshold", "cash_enhance_position_ratio_threshold",
        "risk_cooldown_days",
    ):
        _v = getattr(src, _f, None)
        if _v is not None:
            setattr(clone, _f, _v)
    db.add(clone)
    db.flush()
    for s in _portfolio_strategies(src, db):
        db.add(Strategy(
            portfolio_id=clone.id, name=s.name, formula_id=s.formula_id,
            period=s.period, role=s.role, master_strategy_id=s.master_strategy_id,
            capital_ratio=s.capital_ratio, max_positions=s.max_positions,
            single_open_ratio=s.single_open_ratio,
            stop_loss_ratio=s.stop_loss_ratio, take_profit_ratio=s.take_profit_ratio,
            trailing_stop_ratio=s.trailing_stop_ratio,
            add_position_threshold=s.add_position_threshold,
            max_add_count=s.max_add_count, add_position_ratio=s.add_position_ratio,
            reduce_position_ratio=s.reduce_position_ratio,
            stock_pool_id=pool_id, slave_exit_mode=s.slave_exit_mode,
        ))
    db.commit()
    db.refresh(clone)
    return clone


class _PoolCompareReq:
    """run_backtest 请求替身（只读 name/start_date/end_date/dividend_mode）。"""

    def __init__(self, name, start, end, dividend_mode):
        self.name = name
        self.start_date = start
        self.end_date = end
        self.dividend_mode = dividend_mode


def run_pool_comparison(
    db: Session, source_ps_id: int, pool_ids: List[int],
    start: date, end: date, name_prefix: str = "换池对比",
    dividend_mode: str = "exact",
) -> list:
    """为每个备选池克隆组合并跑一遍回测（同参数仅换池），返回可并排比较的结果。

    逐个同步执行（路由层应持有回测并发锁）；每次 run_backtest 会自动算
    稳健性检验，故每个对比记录带 metrics + robustness。"""
    pools = {
        p.id: p.name for p in db.query(StockPool).filter(StockPool.id.in_(pool_ids)).all()
    }
    results = []
    for pid in pool_ids:
        pname = pools.get(pid, f"pool-{pid}")
        clone = ensure_pool_clone(db, source_ps_id, pid, f"{name_prefix}-{pname}")
        try:
            r = run_backtest(
                db, clone,
                _PoolCompareReq(
                    f"{name_prefix}-{pname}-{start.year}-{end.year}",
                    start, end, dividend_mode,
                ),
            )
            rid = r["record_id"]
            ev = db.query(BacktestEvaluation).filter_by(
                backtest_record_id=rid, target_type="portfolio").first()
            metrics = None
            if ev is not None:
                metrics = {
                    "total_return": _f_val(ev.total_return),
                    "annual_return": _f_val(ev.annual_return),
                    "max_drawdown": _f_val(ev.max_drawdown),
                    "sharpe_ratio": _f_val(ev.sharpe_ratio),
                    "win_rate": _f_val(ev.win_rate),
                    "profit_factor": _f_val(ev.profit_factor),
                    "total_trades": ev.total_trades,
                    "avg_position_utilization": _f_val(ev.avg_position_utilization),
                    "benchmark_return": _f_val(ev.benchmark_return),
                }
            rb = db.query(BacktestRobustnessAnalysis).filter_by(
                backtest_record_id=rid).one_or_none()
            robustness = json.loads(rb.payload_json) if (rb and rb.payload_json) else None
            results.append({
                "pool_id": pid, "pool_name": pname,
                "record_id": rid, "status": "completed",
                "metrics": metrics, "robustness": robustness,
            })
        except Exception as exc:
            db.rollback()
            results.append({
                "pool_id": pid, "pool_name": pname,
                "record_id": None, "status": "failed", "error": str(exc),
            })
    return results


def _f_val(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# 评估指标落库字段（运行落库与离线重算共用，避免两处漂移）
_EVALUATION_FIELDS = (
    "total_return", "annual_return", "max_drawdown", "volatility",
    "sharpe_ratio", "sortino_ratio", "downside_volatility", "calmar_ratio", "win_rate",
    "profit_factor", "total_trades", "closed_trades", "benchmark_return", "avg_holding_days",
    "var_95", "cvar_95", "avg_recovery_days", "max_recovery_days",
    "ulcer_index", "return_stability",
    "beta", "jensen_alpha", "excess_annual_return", "tracking_error",
    "information_ratio", "up_capture_ratio", "down_capture_ratio",
    "excess_max_drawdown", "excess_calmar_ratio",
    "annual_turnover", "total_cost_ratio", "avg_position_utilization",
    "empty_days_ratio", "max_single_weight", "hhi",
    "max_consecutive_loss_days", "max_consecutive_profit_days",
    "worst_daily_return", "worst_weekly_return",
    "return_skewness", "return_kurtosis",
)


def recompute_evaluation(db: Session, record_id: int) -> Union[None, str, dict]:
    """从 DB 快照 + 成交离线重算评估并 upsert（老记录补新增指标用）。

    不重跑回测、不触碰行情；相对指标依赖快照 benchmark_value（老记录已落该列）。
    组合级：直接重算。策略级：策略快照未落 benchmark_value（历史），按日注入组合
    快照的基准值后重算——相对/磨损/路径指标可补；持仓结构仍依赖 positions_json，
    老快照无此列时保持 None（前端提示「仅影响老记录」）。
    记录不存在返回 None（路由 404）；running 返回字符串 "running"（路由 409）；
    快照不足返回 failed 状态。
    """
    from types import SimpleNamespace
    from collections import defaultdict

    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    if rec.status == "running":
        return "running"

    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    if len(snaps) < 2:
        return {"status": "failed", "error": "组合日快照不足 2 条，无法重算评估"}

    snap_dicts = [
        {
            "snap_date": s.snap_date,
            "total_value": s.total_value,
            "cash": s.cash,
            "market_value": s.market_value,
            "benchmark_value": s.benchmark_value,
            # 仅新回测有 positions_json；"[]" 也是有效负载（空仓日计入 HHI）
            "positions": json.loads(s.positions_json) if s.positions_json else None,
        }
        for s in snaps
    ]
    trades = (
        db.query(BacktestTrade)
        .filter_by(backtest_record_id=record_id)
        .order_by(BacktestTrade.bar_time)
        .all()
    )
    trade_objs = [
        SimpleNamespace(
            strategy_id=t.strategy_id,
            stock_code=t.stock_code,
            # Evaluator FIFO 只读 trade_type.value
            trade_type=SimpleNamespace(value=t.trade_type),
            price=t.price,
            quantity=t.quantity,
            amount=t.amount,
            commission=t.commission,
            stamp_duty=t.stamp_duty,
            transfer_fee=getattr(t, "transfer_fee", 0),
            trade_time=t.bar_time,
        )
        for t in trades
    ]
    # 基准序列：口径与回测运行期一致（backtest_engine 用快照 benchmark_value
    # 组成 [{"value": ...}]）；不传则 _compute_benchmark_return 返回 None，
    # 重算后会把原记录的无基准状态保留为 NULL，而不是误写成收益 0。
    bench_series = (
        [{"value": s.benchmark_value} for s in snaps if s.benchmark_value is not None]
        or None
    )
    try:
        rec_params = (json.loads(rec.params_snapshot)
                      if isinstance(rec.params_snapshot, str) else (rec.params_snapshot or {}))
    except (TypeError, ValueError):
        rec_params = {}
    ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
    initial_capital = rec_params.get("initial_capital") or getattr(ps, "initial_capital", None)
    strategy_initials = _strategy_initial_capitals(
        getattr(ps, "strategies", []) if ps is not None else [], initial_capital)
    ev = Evaluator().evaluate(
        snap_dicts, benchmark_data=bench_series, trades=trade_objs,
        initial_capital=initial_capital)
    if not ev:
        return {"status": "failed", "error": "快照序列无法产出评估结果"}
    # 显式重算同时迁移旧快照的首日收益/累计收益，避免评估已切换而落库仍旧口径。
    for stored, valued in zip(snaps, _with_returns(snap_dicts, initial_capital)):
        stored.daily_return = valued["daily_return"]
        stored.cumulative_return = valued["cumulative_return"]

    row = (
        db.query(BacktestEvaluation)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestEvaluation.id)
        .first()
    )
    if row is None:
        row = BacktestEvaluation(
            backtest_record_id=record_id,
            target_type="portfolio",
            target_id=rec.portfolio_strategy_id,
        )
        db.add(row)
    for f in _EVALUATION_FIELDS:
        setattr(row, f, ev.get(f))
    db.commit()

    # ---- 策略层离线重算（注入组合基准值后补相对/磨损/路径指标） ----
    strat_snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="strategy")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    # 按 (date, strategy_id) 索引，合并时注入 portfolio 基准值
    benchmark_by_date = {s.snap_date: s.benchmark_value for s in snaps}
    strategy_snap_groups: dict = defaultdict(list)
    for s in strat_snaps:
        strategy_snap_groups[s.target_id].append(s)
    for sid, srows in strategy_snap_groups.items():
        s_dicts = [
            {
                "snap_date": s.snap_date,
                "total_value": s.total_value,
                "cash": s.cash,
                "market_value": s.market_value,
                "benchmark_value": benchmark_by_date.get(s.snap_date),
                "positions": json.loads(s.positions_json) if s.positions_json else None,
            }
            for s in srows
        ]
        s_trades = [t for t in trade_objs if t.strategy_id == sid]
        # 策略层注入组合基准及按 capital_ratio 分摊的初始权益，与运行期一致。
        sev = Evaluator().evaluate(
            s_dicts, benchmark_data=bench_series, trades=s_trades,
            initial_capital=strategy_initials.get(sid))
        if not sev:
            continue
        for stored, valued in zip(
                srows, _with_returns(s_dicts, strategy_initials.get(sid))):
            stored.daily_return = valued["daily_return"]
            stored.cumulative_return = valued["cumulative_return"]
        ser = (
            db.query(BacktestEvaluation)
            .filter_by(backtest_record_id=record_id, target_type="strategy", target_id=sid)
            .order_by(BacktestEvaluation.id)
            .first()
        )
        if ser is None:
            ser = BacktestEvaluation(
                backtest_record_id=record_id,
                target_type="strategy",
                target_id=sid,
            )
            db.add(ser)
        for f in _EVALUATION_FIELDS:
            setattr(ser, f, sev.get(f))
    db.commit()

    return {"status": "ok", "evaluations": _serialize_evaluation(row)}



# --- 公式信号 ---
# TQ 公式输出中需跳过的非变量键
_FORMULA_META_KEYS = ("Date", "ErrorId", "Error", "Time")


def _new_entry(var_name: str, value: int) -> dict:
    return {"name": var_name, "value": value}


def _convert_formula_output(
    raw: dict, strategy_id: int, stocks: list,
    bar_times_by_code: Optional[Dict[str, List[datetime]]] = None,
    align_sink: Optional[List[dict]] = None,
    start_ts: Optional[datetime] = None,
    share_entries: bool = False,
) -> dict:
    """TQ 公式输出（formula_process_mul_zb）→ signal_cache 条目。

    raw: {stock_code: {var_name: [{"Date":"YYYYMMDD","Value":float}, ...]}}，
         顶层可能有 ErrorId。
    返回: {(strategy_id, stock_code, bar_time): [{"name": str, "value": int}]}。
    ErrorId 非 0 → 视为出错，返回空（19 表示只加载了部分股票，不能使用）。

    时间轴对齐（两种模式）：
    - 日线（bar_times_by_code=None）：公式输出 Date=YYYYMMDD 转午夜 datetime 作 key。
      日线 bar 也是日粒度，1:1 对齐。
    - 分钟级（bar_times_by_code 传入）：TQ 输出 Date 只标到日（丢时分），但输出条目
      按 bar 顺序排列。**按 Date 逐日对齐**：公式某日的第 j 条 → 该日 klines 第 j 根 bar
      （bar_times_by_code[code] 中同一 date 的有序子集）。不能用全局索引——批量取数
      fill_data=True 会给新股上市前/停牌日也补 carry-forward bar，全局索引会把公式
      输出整体前移（漂移=上市前/停牌日多余的 klines bar 数，实测新股 688808.SH 漂 784 根）。
      某日 klines 无真实 bar（停牌/上市前）→ 该日公式输出直接丢弃；输出条数超过
      该日 bar 数 → 多余输出丢弃。
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    err = raw.get("ErrorId")
    if err is not None and str(err) != "0":
        return {}
    entries: dict = {}
    entry_builder = _shared_entry if share_entries else _new_entry
    start_day = start_ts.date() if start_ts is not None else None
    # 常见 YYYYMMDD 格式用字符串比较先滤掉预热段，省去绝大多数条目的解析与建键
    start_str8 = start_ts.strftime("%Y%m%d") if start_ts is not None else None
    for code in stocks:
        stock_data = raw.get(code)
        if not isinstance(stock_data, dict):
            continue
        bar_times = bar_times_by_code.get(code) if bar_times_by_code else None
        if bar_times is not None and align_sink is not None:
            # P1-1：逐根日期对齐诊断（默认只诊断，不影响下面实际采用哪些条目）。
            _diag = align_formula_bars(
                stock_data, bar_times, code=code, strategy_id=strategy_id)
            if _diag is not None:
                align_sink.append(_diag)
        # 按 bar_time 聚合该股票所有变量
        by_time: dict = {}
        if bar_times is not None:
            # 分钟级：预构建 date → [当日 bar 时间（升序）]
            bars_by_date: Dict[date, List[datetime]] = {}
            for bt in bar_times:
                bars_by_date.setdefault(bt.date(), []).append(bt)
            for var_name, val_list in stock_data.items():
                if var_name in _FORMULA_META_KEYS or not isinstance(val_list, list):
                    continue
                if len(val_list) != len(bar_times):
                    logger.warning(
                        "公式 %s 输出长度 %d != bar 数 %d（code=%s），"
                        "按日期+日内索引对齐，多余输出丢弃",
                        var_name, len(val_list), len(bar_times), code,
                    )
                day_counter: Dict[date, int] = {}
                for entry in val_list:
                    if not isinstance(entry, dict):
                        continue
                    v = entry.get("Value")
                    if v is None:
                        continue
                    d_raw = entry.get("Date")
                    if (start_str8 is not None and isinstance(d_raw, str)
                            and len(d_raw) == 8 and d_raw.isascii() and d_raw < start_str8):
                        continue
                    d = _parse_date_str(d_raw)
                    if d is None:
                        continue
                    day = d.date()
                    if start_day is not None and day < start_day:
                        continue
                    bars = bars_by_date.get(day)
                    if not bars:
                        # 该日 klines 无真实 bar（停牌/新股上市前）→ 公式输出丢弃
                        continue
                    j = day_counter.get(day, 0)
                    day_counter[day] = j + 1
                    if j >= len(bars):
                        # 输出条数超过该日 bar 数 → 多余丢弃
                        continue
                    key = (strategy_id, code, bars[j])
                    by_time.setdefault(key, []).append(
                        entry_builder(var_name, _to_int(v)))
        else:
            # 日线：按 Date 转午夜 datetime；预热段条目直接跳过（与 build_signal_cache
            # 末尾 start 过滤逐值等价），避免千万级无效日期解析与 dict 构造。
            for var_name, val_list in stock_data.items():
                if var_name in _FORMULA_META_KEYS or not isinstance(val_list, list):
                    continue
                for entry in val_list:
                    if not isinstance(entry, dict):
                        continue
                    v = entry.get("Value")
                    if v is None:
                        continue
                    d = entry.get("Date")
                    if not d:
                        continue
                    if (start_str8 is not None and isinstance(d, str)
                            and len(d) == 8 and d.isascii() and d < start_str8):
                        continue
                    bar_time = _parse_date_str(d)
                    if bar_time is None:
                        continue
                    if start_ts is not None and bar_time < start_ts:
                        continue
                    key = (strategy_id, code, bar_time)
                    by_time.setdefault(key, []).append(
                        entry_builder(var_name, _to_int(v)))
        entries.update(by_time)
    return entries


def _parse_date_str(d: str):
    """YYYYMMDD 或 YYYY-MM-DD → datetime。无法解析返回 None。
    全历史公式输出中日期仅数千个、条目千万级，按字符串有界缓存 + 8 位快速构造。"""
    s = str(d).strip()
    hit = _DATE_PARSE_CACHE.get(s)
    if hit is not None:
        return hit
    res = None
    if len(s) == 8 and s.isascii() and s.isdigit():
        try:
            res = datetime(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            res = None
    if res is None:
        for fmt in ("%Y%m%d", "%Y-%m-%d"):
            try:
                res = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if res is not None and len(_DATE_PARSE_CACHE) < 16384:
        _DATE_PARSE_CACHE[s] = res
    return res


def formula_align_mode() -> str:
    """逐根对齐守卫档位（P1-1）。

    ``backtest.formula_align.mode``：

    - ``off``：不检查；
    - ``diagnose``（默认）：只写诊断/警告，不阻断信号；
    - ``block``：该 code 对齐失败时丢弃该批公式信号（默认关闭，需显式开启）。
    """
    try:
        cfg = (load_config().get("backtest") or {}).get("formula_align") or {}
        mode = str(cfg.get("mode") or "diagnose").strip().lower()
    except Exception:  # noqa: BLE001 — 配置不可读按默认档
        mode = "diagnose"
    return mode if mode in ("off", "diagnose", "block") else "diagnose"


def align_formula_bars(stock_data: dict, bar_times: List[datetime], *,
                       code: str, strategy_id: int) -> Optional[dict]:
    """逐根日期对齐诊断（P1-1，复用判定价的「标签严格相等」范式）。

    分钟级公式输出的 ``Date`` 只到日（丢时分），因此只能做到「按日严格相等 +
    日内根数相等」：

    - 公式出现的日期必须是真实 K 线日期（否则 ``date_not_in_klines``）；
    - 同一日期公式输出根数必须等于该日真实 bar 数（否则
      ``bar_count_mismatch``），这正是全局索引对齐会漂移的那类问题。

    只返回诊断，不修改入参、不丢弃信号；是否升级为阻断由调用方按档位决定。
    """
    if not bar_times:
        return None
    bars_by_date: Dict[date, List[datetime]] = {}
    for bt in bar_times:
        bars_by_date.setdefault(bt.date(), []).append(bt)
    problems: List[dict] = []
    seen_days: set = set()
    checked_days = 0
    for var_name, val_list in (stock_data or {}).items():
        if var_name in _FORMULA_META_KEYS or not isinstance(val_list, list):
            continue
        counts: Dict[date, int] = {}
        for entry in val_list:
            if not isinstance(entry, dict) or entry.get("Value") is None:
                continue
            d = _parse_date_str(entry.get("Date"))
            if d is None:
                continue
            counts[d.date()] = counts.get(d.date(), 0) + 1
        for day, n in counts.items():
            if day in seen_days:
                continue
            seen_days.add(day)
            checked_days += 1
            bars = bars_by_date.get(day)
            if not bars:
                problems.append({"day": day.isoformat(),
                                 "kind": "date_not_in_klines",
                                 "formula": n, "bars": 0})
            elif n != len(bars):
                problems.append({"day": day.isoformat(),
                                 "kind": "bar_count_mismatch",
                                 "formula": n, "bars": len(bars)})
    if not problems:
        return None
    return {
        "strategy_id": strategy_id,
        "code": code,
        "checked_days": checked_days,
        "problem_count": len(problems),
        "problems": problems[:10],
    }


# 索引对齐周期：TQ 公式输出 Date 只标到日（丢时分），但 bar 时间带时分，
# 无法按 Date 1:1 匹配，须按 bar_times 索引对齐（第 i 条输出 → bar_times[i]）。
# 含 1h（小时级 bar 时间带时分，与分钟级同需索引对齐）；1d bar 是日粒度走 Date 匹配。
# 取值与 VALID_PERIODS 的「带时分 bar」子集一致（open-questions Q4）。
_MINUTE_PERIODS = {"1m", "5m", "15m", "30m", "1h"}


# 通达信系统公式兜底：内置引擎只解析库内 engine=builtin 的公式，但用户公式常直接
# 引用系统公式（如 "MACD.DIF#WEEK"）。库内未建同名公式时回退到这里，避免必须手工
# 复制一份系统公式才能回测。库内同名 builtin 公式优先级更高（见 _make_xref_resolver）。
# 内容用字面量参数（内置引擎不接受未定义变量 SHORT/LONG/MID）。
_SYSTEM_FORMULA_SOURCES = {
    "MACD": "DIF:EMA(CLOSE,12)-EMA(CLOSE,26);DEA:EMA(DIF,9);MACD:(DIF-DEA)*2;",
}


class _SystemFormula:
    """系统公式的轻量 Formula 替身（resolver 只读 id/name/content/engine/no_leak_cross）。"""

    engine = "builtin"
    no_leak_cross = False

    def __init__(self, name: str, content: str):
        self.id = -1  # 负 id：与库内公式主键区分，同时用于 xref memo
        self.name = name
        self.content = content


def _system_formula(name: str):
    src = _SYSTEM_FORMULA_SOURCES.get(name.upper())
    return _SystemFormula(name.upper(), src) if src else None


def _bar_times_by_code(klines: dict) -> Dict[str, List[datetime]]:
    """从 klines 提取每只股票的时间轴（升序去重），供分钟级公式输出按索引对齐。

    注意：此函数合并所有周期的时间戳。多周期组合回测时，5m 策略的公式输出
    会与 1d 午夜时间戳混合对齐导致串位。新代码应改用 _bar_times_by_period。
    """
    result: Dict[str, List[datetime]] = {}
    for code, periods in klines.items():
        times: List[datetime] = []
        for df in periods.values():
            if "datetime" in df.columns:
                times.extend(df["datetime"].to_list())
        if times:
            # 去重保序（多周期合并时可能重复）
            seen = set()
            uniq = []
            for t in sorted(times):
                if t not in seen:
                    seen.add(t)
                    uniq.append(t)
            result[code] = uniq
    return result


def _bar_times_by_period(klines: dict, period: str) -> Dict[str, List[datetime]]:
    """从 klines 提取每只股票指定周期的时间轴（升序），供分钟级公式输出按索引对齐。

    与 _bar_times_by_code 的区别：只取本策略周期的时间戳，避免多周期并集导致
    索引串位（5m 输出对齐到 [1d 00:00, 5m 09:30, ...] 混合时间轴）。
    """
    result: Dict[str, List[datetime]] = {}
    for code, periods in klines.items():
        df = periods.get(period)
        if df is not None and "datetime" in df.columns:
            result[code] = sorted(df["datetime"].to_list())
    return result


def _make_xref_resolver(code: str, base_period: str, klines: dict,
                        xref_formulas: dict, xref_memo: dict):
    """批次 9b：构造单 code 的跨公式引用 resolver 闭包。

    resolver(form_name, period_key|None) -> {线名: Series}：
    - period_key=None → 在 base 周期上求值被引公式（序列与 base df 1:1 对齐）；
    - period_key 非 None → 在该上级周期上求值（折回对齐由 _xref_series 负责）；
    - memo {(formula_id, period, code)}：同组多策略/多输出线共享一次求值；
    - 被引公式自身的跨周期/跨公式引用递归解析（静态检查已保证无环）；
    - 被引公式不存在或非 builtin → FormulaEvalError（进 diagnostics.errors）。
    """

    def resolver(form_name: str, period_key):
        # 库内 builtin 公式优先；未建同名公式时回退到通达信系统公式（如 MACD）。
        f = xref_formulas.get(form_name) or _system_formula(form_name)
        if f is None:
            raise FormulaEvalError(
                f"跨公式引用 {form_name}：被引公式不存在或未启用内置引擎")
        tgt = period_key if period_key is not None else base_period
        memo_key = (f.id, tgt, code)
        if memo_key in xref_memo:
            return xref_memo[memo_key]
        tdf = klines.get(code, {}).get(tgt)
        if tdf is None or tdf.height == 0:
            raise FormulaEvalError(
                f"跨公式引用 {form_name}：代码 {code} 缺少 {tgt} 周期 K 线")
        # 被引公式自身的 FIELD#PERIOD / 公式名.线名#周期 引用同样注入上级周期 df
        tpf: dict = {}
        for p in cross_periods_of(f.content):
            pdf = klines.get(code, {}).get(p)
            if pdf is not None and pdf.height > 0:
                tpf[p] = pdf
        outs = evaluate_outputs(
            f.content, tdf, period=tgt, period_frames=tpf or None,
            no_leak=bool(getattr(f, "no_leak_cross", False)),
            xref_resolver=resolver)
        xref_memo[memo_key] = outs
        return outs

    return resolver


def _xref_static_check(formula, fmap: dict):
    """批次 9b：跨公式引用静态校验（DFS 三色标记环检测）。

    返回错误消息（被引公式缺失/非 builtin/引用环），None=通过。
    公式内容解析失败容错（求值层才报错）；no_leak 等运行时问题不在此检查。
    """
    state: dict = {}  # formula.id -> 0 访问中 / 1 完成

    def dfs(f) -> Optional[str]:
        mark = state.get(f.id)
        if mark == 1:
            return None
        if mark == 0:
            return f"跨公式引用存在环：{f.name}"
        state[f.id] = 0
        try:
            names = xref_names_of(f.content)
        except Exception:
            state[f.id] = 1
            return None
        for n in sorted(names):
            ref = fmap.get(n) or _system_formula(n)
            if ref is None:
                state[f.id] = 1
                return f"跨公式引用 {n}：被引公式不存在或未启用内置引擎"
            err = dfs(ref)
            if err:
                return err
        state[f.id] = 1
        return None

    return dfs(formula)


def _builtin_formula_entries(
    content: str, period: str, members: list, klines: dict,
    cache: dict, diagnostics: Optional[dict],
    cross_periods: Optional[list] = None, no_leak: bool = False,
    xref_formulas: Optional[dict] = None, xref_memo: Optional[dict] = None,
) -> None:
    """engine=builtin 分支：内置公式子集解释器对喂入 klines 逐 bar 求值 → cache。

    members: 同 (formula_id, period) 组的 [(strat, strat_stocks)]，组内共享求值。
    与 TQ 路径差异：
    - df 行序即 bar 序列，key 直接用 df datetime（与引擎 _build_timeline 同源同型），
      无需 Date 字符串对齐；
    - 复权口径与喂入 klines 一致（由 build_klines 的 dividend_mode 决定；dual 模式
      下喂入为后复权，与 TQ 版"前复权信号"存在口径差异）。
    求值报错 → diagnostics.errors 每策略记录根因（该组策略零信号）。

    批次 9a 跨周期：cross_periods（公式 FIELD#PERIOD 引用的周期键，含 base 自身
    周期）非空时，从 klines 取上级周期 df 组装 period_frames 注入求值；no_leak
    透传公式级无泄露开关（默认 false=TDX 语义，行为与历史一致）。

    批次 9b 跨公式引用：xref_formulas（{大写公式名: Formula}，全部 builtin）非空时
    逐 code 构造 resolver 闭包注入求值；xref_memo 由调用方持有（build_signal_cache
    级共享）。公式无 公式名.线名 引用时零改动。
    """
    codes: List[str] = []
    seen: set = set()
    for _, ss in members:
        for c in ss:
            if c not in seen:
                seen.add(c)
                codes.append(c)
    try:
        outs_by_code: dict = {}
        for code in codes:
            df = klines.get(code, {}).get(period)
            if df is None or df.height == 0:
                continue
            pf: dict = {}
            for p in (cross_periods or []):
                pdf = klines.get(code, {}).get(p)
                if pdf is not None and pdf.height > 0:
                    pf[p] = pdf
            resolver = None
            if xref_formulas:
                resolver = _make_xref_resolver(
                    code, period, klines, xref_formulas, xref_memo or {})
            outs_by_code[code] = evaluate_outputs(
                content, df, period=period, period_frames=pf or None,
                no_leak=no_leak, xref_resolver=resolver)
    except FormulaEvalError as e:
        if diagnostics is not None:
            for strat, _ in members:
                diagnostics["errors"].setdefault(strat.id, str(e))
        return
    for strat, strat_stocks in members:
        lines: set = set()
        for code in strat_stocks:
            outs = outs_by_code.get(code)
            if outs is None:
                continue
            lines.update(outs)
            bar_times = klines[code][period]["datetime"].to_list()
            for name, series in outs.items():
                for j, v in enumerate(series.to_list()):
                    if v is None or v != v:  # null/NaN → 无信号常态，与 TQ 口径一致
                        continue
                    cache.setdefault((strat.id, code, bar_times[j]), []).append(
                        {"name": name, "value": _to_int(v)})
        if diagnostics is not None:
            diagnostics["output_lines"][strat.id] = lines


def _formula_diagnostics(raw, stocks: list):
    """从 TQ 原始返回提取诊断：(error_msg|None, output_lines:set)。

    ErrorId 非 0 → 公式执行错误（语法错误/引用公式缺失等）；19 表示数据过多
    只返回了部分股票，同样视为错误，不能静默使用部分结果。
    正常时收集所有股票的输出线名并集（过滤 ErrorId 等元信息键）。
    """
    if not isinstance(raw, dict) or not raw:
        return "公式执行无返回（通达信未返回数据，请确认公式名与通达信内一致）", set()
    err = raw.get("ErrorId")
    if err is not None and str(err) != "0":
        if str(err) == "19":
            # 19 是 TQ 分批合并后的统一错误码，底层原因可能是「数据过多」
            # 也可能是整批空返回/单票无数据。带上原始 Error 避免误导排障。
            detail = str(raw.get("Error") or "").strip()
            return (
                "ErrorId=19 公式执行未能加载全部股票，已拒绝部分结果"
                + (f"：{detail}" if detail else "（请减小股票池或分批回测）")
            ), set()
        return f"ErrorId={err} Error={raw.get('Error')}", set()
    lines: set = set()
    for code in stocks:
        stock_data = raw.get(code)
        if isinstance(stock_data, dict):
            lines.update(k for k in stock_data.keys() if k not in _FORMULA_META_KEYS)
    return None, lines


def build_signal_cache(
    ps, klines: dict, db: Session = None, start: date = None,
    diagnostics: Optional[dict] = None, dividend_mode: str = "front",
    signal_universe: Optional[set] = None,
) -> dict:
    """预计算公式信号：{(strategy_id, stock_code, bar_time): [{name, value}]}。

    对每个策略：读 Formula（公式名）+ FormulaSignal（信号配置），
    调 TQFormula.compute 跑公式，转 signal_cache。cache-first，TQ 兜底。

    分钟级（5m/15m/30m/60m）：TQ 公式输出 Date 只标到日（丢时分），按输出条目顺序
    对齐 klines 时间轴（_convert_formula_output 的 bar_times_by_code）。
    日线：按 Date 匹配（1:1 对齐）。

    start（回测开始日期）：klines 若含公式预热段（早于 start 的 bar），分钟级
    索引对齐必须基于全量时间轴（先对齐再过滤，否则索引串位）；转换完成后过滤掉
    bar_time < start 的预热条目，cache 只留主区间。start=None 不过滤（兼容单测）。

    diagnostics（可选，调用方传入的 dict）：回填每策略公式执行诊断——
    {"errors": {strategy_id: msg}, "output_lines": {strategy_id: set(线名)}}，
    供 build_signal_warnings 做回测前信号预检（零信号/线名错误/公式报错）。

    signal_universe（可选，PIT 时点池开启时传入）：策略信号域覆盖的历史全量成分
    （当前成分 ∪ 成员表历史成分 ∪ 序列池历史期）。默认 None 时仍按各策略当前池
    成分算公式（PIT 关闭路径逐字不变）。PIT 开启若不传此参数，「当日历史成分但
    当前已调出」的票有行情却永不产生信号，可交易域退化为「当前∩当日」小交集。
    """
    if db is None:
        return {}
    stocks = list(klines.keys())
    if not stocks:
        return {}
    strategies = _portfolio_strategies(ps, db)
    tq_formula = TQFormula()
    cache: dict = {}
    if diagnostics is not None:
        # 两键始终初始化，消费方可直接索引（成功时 errors 为空 dict）
        diagnostics.setdefault("errors", {})
        diagnostics.setdefault("output_lines", {})
        # XB-1：来源=外部文件的公式（engine=external）不计算、不产生信号，
        # 只记 {strategy_id: formula_name} 供回测详情标注「未参与回测」。
        diagnostics.setdefault("external_skipped", {})
    # P1-1：逐根对齐守卫档位（默认 diagnose 只写诊断；block 才丢该 code 信号）
    _align_mode = formula_align_mode()
    _align_sink: List[dict] = []

    # W-C 按 (formula_id, period) 分组：同组一次 compute（stocks=并集），
    # 转换/诊断按策略拆分——多策略共享公式+周期时把 N 次 TQ 往返降为 1 次
    # （formula_process_mul_zb 的 stock_list 批量与逐策略调用等价）。
    start_str, end_str = _kline_time_range(klines)
    groups: Dict[tuple, List[tuple]] = {}
    for strat in strategies:
        formula = db.get(Formula, strat.formula_id)
        if formula is None:
            continue
        period = strat.period
        # 策略级股票池：非空 → 仅本池股票跑公式；空 → 全部 klines 股票（继承组合级）
        # PIT 开启时 signal_universe 覆盖历史全域，让「当日历史成分但当前已调出」的
        # 票也能产生信号（PIT 闸门在下单层按当日成分精确拦截，不会前视）。
        if signal_universe is not None:
            strat_stocks = [code for code in stocks if code in signal_universe]
        elif strat.stock_pool_id is not None:
            strat_stocks = [
                code for code in stocks
                if code in _pool_stock_set(db, strat.stock_pool_id)
            ]
        else:
            strat_stocks = list(stocks)
        if not strat_stocks:
            continue
        groups.setdefault((strat.formula_id, period), []).append(
            (strat, strat_stocks)
        )
    # 批次 9a：公式 → 跨周期引用周期键 memo（同公式多周期组共享一次解析）
    _cross_memo: Dict[int, list] = {}
    # 批次 9b：跨公式引用——builtin 公式名表（大小写不敏感，TDX 公式名同义）+
    # 求值 memo（build_signal_cache 级共享）。仅 builtin 公式参与解析；
    # db 桩无 query（测试旁路）时跳过名表（engine=tq 路径不使用）。
    _xref_formulas: Dict[str, Formula] = {
        f.name.upper(): f for f in db.query(Formula).all()
        if f.engine == "builtin"} if hasattr(db, "query") else {}
    _xref_memo: Dict[tuple, dict] = {}
    start_ts = datetime(start.year, start.month, start.day) if start is not None else None
    _diag_memo: Dict[tuple, tuple] = {}
    for (formula_id, period), members in groups.items():
        formula = db.get(Formula, formula_id)
        if formula is None:
            continue
        # engine=builtin：内置公式子集解释器对喂入 klines 求值（仅回测接线，
        # 默认 tq 不走此分支，行为不变）
        # XB-1：engine=external（来源=外部文件）——回测不调用 TQ、不产生信号，
        # 只在诊断里记下策略/公式名，结果 warnings 标注「该公式由外部文件驱动，
        # 未参与回测」。未配置该来源的公式（tq/builtin）逐字不变。
        if is_external_formula(formula):
            if diagnostics is not None:
                for strat, _ in members:
                    diagnostics["external_skipped"][strat.id] = formula.name
            continue
        if formula.engine == "builtin":
            # 批次 9b：跨公式引用静态校验（被引公式存在性 + 环检测），失败零信号
            xref_err = _xref_static_check(formula, _xref_formulas)
            if xref_err is not None:
                if diagnostics is not None:
                    for strat, _ in members:
                        diagnostics["errors"].setdefault(strat.id, xref_err)
                continue
            # 批次 9a：公式含 FIELD#PERIOD 跨周期引用时注入上级周期数据 +
            # 无泄露开关（默认关=TDX 语义，不含 # 引用的公式行为不变）
            if formula.id not in _cross_memo:
                _cross_memo[formula.id] = sorted(cross_periods_of(formula.content))
            _builtin_formula_entries(
                formula.content, period, members, klines, cache, diagnostics,
                cross_periods=_cross_memo[formula.id],
                no_leak=bool(getattr(formula, "no_leak_cross", False)),
                xref_formulas=_xref_formulas, xref_memo=_xref_memo)
            continue
        # 并集股票（保序去重）
        union: List[str] = []
        seen: set = set()
        for _, ss in members:
            for code in ss:
                if code not in seen:
                    seen.add(code)
                    union.append(code)
        _sig_cache = default_signal_cache()
        _div_type = _FORMULA_DIVIDEND_TYPE.get(dividend_mode, 0)
        _key_payload = None
        if _sig_cache is not None:
            # 公式内容指纹入键：同名公式改写后自动失效，不误命中旧信号
            _key_payload = {
                "schema": 1,
                "formula_name": formula.name, "formula_arg": "",
                "formula_content": hashlib.sha1(
                    str(getattr(formula, "content", "") or "").encode("utf-8")
                ).hexdigest(),
                "stocks": union, "period": period, "count": -1,
                "dividend_type": _div_type,
                "start_time": start_str, "end_time": end_str,
                "start": str(start) if start is not None else None,
                "align_mode": _align_mode,
                "members": [[int(strat.id), list(ss)] for strat, ss in members],
            }
            _hit = _sig_cache.load(_key_payload, end_str)
            if _hit is not None:
                _entries_by_strat = _hit["entries"]
                _diag_by_strat = _hit["diag"]
                _align_sink.extend(_hit["align_sink"])
                if diagnostics is not None:
                    for _sid, _msg in (_diag_by_strat.get("errors") or {}).items():
                        diagnostics.setdefault("errors", {})[int(_sid)] = _msg
                    for _sid, _lines in (_diag_by_strat.get("output_lines") or {}).items():
                        diagnostics.setdefault("output_lines", {})[int(_sid)] = set(_lines)
                for strat, _ in members:
                    entries = _entries_by_strat.get(strat.id) or {}
                    if _align_mode == "block" and _align_sink:
                        bad_codes = {d["code"] for d in _align_sink
                                     if d.get("strategy_id") == strat.id}
                        if bad_codes:
                            entries = {k: v for k, v in entries.items()
                                       if k[1] not in bad_codes}
                    cache.update(entries)
                logger.info(
                    "signal cache: hit formula=%s period=%s stocks=%d",
                    formula.name, period, len(union))
                continue
        raw = tq_formula.compute(
            formula_name=formula.name, formula_arg="",
            stocks=union, period=period,
            count=-1, dividend_type=_div_type,
            start_time=start_str, end_time=end_str,
        )
        # 分钟级传 bar_times 按索引对齐；日线不传走 Date 匹配
        # 按策略周期过滤时间轴，避免多周期并集导致索引串位
        bt = _bar_times_by_period(klines, period) if period in _MINUTE_PERIODS else None
        _group_align_start = len(_align_sink)
        _entries_by_strat: Dict[int, dict] = {}
        _group_diag: Dict[str, dict] = {"errors": {}, "output_lines": {}}
        for strat, strat_stocks in members:
            _dk = tuple(strat_stocks)
            if _dk not in _diag_memo:
                _diag_memo[_dk] = _formula_diagnostics(raw, strat_stocks)
            err_msg, lines = _diag_memo[_dk]
            if err_msg:
                _group_diag["errors"][strat.id] = err_msg
                if diagnostics is not None:
                    diagnostics.setdefault("errors", {})[strat.id] = err_msg
            else:
                _group_diag["output_lines"][strat.id] = lines
                if diagnostics is not None:
                    diagnostics.setdefault("output_lines", {})[strat.id] = lines
            entries = _convert_formula_output(
                raw, strat.id, strat_stocks, bar_times_by_code=bt,
                align_sink=_align_sink if _align_mode != "off" else None,
                start_ts=start_ts, share_entries=True,
            )
            if _align_mode == "block" and _align_sink:
                bad_codes = {d["code"] for d in _align_sink
                             if d.get("strategy_id") == strat.id}
                if bad_codes:
                    entries = {k: v for k, v in entries.items()
                               if k[1] not in bad_codes}
            _entries_by_strat[strat.id] = entries
            cache.update(entries)
        if _sig_cache is not None and _key_payload is not None and not _group_diag["errors"]:
            _sig_cache.store(
                _key_payload, end_str, _entries_by_strat, _group_diag,
                _align_sink[_group_align_start:])
    if diagnostics is not None and _align_sink:
        diagnostics["align_errors"] = _align_sink
    if start_ts is not None:
        cache = {k: v for k, v in cache.items() if k[2] >= start_ts}
    return cache


# 信号类型 → 中文标签（预检警告文案用）
_SIGNAL_TYPE_LABELS = {"OPEN": "开仓", "ADD": "加仓", "REDUCE": "减仓", "CLOSE": "清仓"}


def _external_skip_warning(strategy, formula_name: str) -> str:
    """XB-1：来源=外部文件的公式未参与回测的标注文案（单组合与运行组同源）。"""
    return (
        f"策略「{getattr(strategy, 'name', '?')}」"
        f"({getattr(strategy, 'period', '?')}) 的公式「{formula_name}」"
        f"{BACKTEST_SKIP_NOTE}：来源=外部文件，回测不调用通达信、不产生信号；"
        f"实盘由预警文件注入。"
    )


def build_signal_warnings(
    db: Session, strategies: list, signal_cache: dict, diagnostics: Optional[dict]
) -> List[str]:
    """回测信号预检：返回非致命警告列表（空列表=一切正常）。

    三类问题（公式能编译不代表信号有效，典型坑：30 分钟主图公式挂到日线策略上，
    ErrorId=0 但区间内零信号，回测静默 completed）：
    1. 公式执行报错（ErrorId 异常）——直接给根因，不再逐信号重复报；
    2. 配置的信号输出线名在公式真实输出中不存在（线名写错/通达信公式版本不同）；
    3. 输出线存在但回测区间内从未等于触发值（周期不匹配/触发值配错/市场无信号）。

    diagnostics 为空/缺键（build_signal_cache 被旁路，如旧调用方）时不产生警告。
    """
    if not diagnostics or not strategies:
        return []
    errors = diagnostics.get("errors") or {}
    output_lines = diagnostics.get("output_lines") or {}
    warnings: List[str] = []
    # XB-1：来源=外部文件的公式（engine=external）不参与回测——逐策略显式标注，
    # 不产生「零信号」等空信号噪音（这些策略不进 output_lines）。
    external_skipped = diagnostics.get("external_skipped") or {}
    for strat in strategies:
        formula_name = external_skipped.get(strat.id)
        if not formula_name:
            continue
        warnings.append(_external_skip_warning(strat, formula_name))
    # P1-1：逐根对齐诊断（默认档只提示，不阻断；block 档也在此提示被丢信号）
    align_errors = diagnostics.get("align_errors") or []
    for strat in strategies:
        items = [d for d in align_errors if d.get("strategy_id") == strat.id]
        if not items:
            continue
        period = getattr(strat, "period", "?")
        total = sum(int(d.get("problem_count") or 0) for d in items)
        sample = items[0]
        first = (sample.get("problems") or [{}])[0]
        warnings.append(
            f"策略「{strat.name}」({period}) 的分钟级公式输出与 K 线日期未严格对齐："
            f"{len(items)} 个代码、共 {total} 处"
            f"（示例 {sample.get('code')} {first.get('day')}：{first.get('kind')}，"
            f"公式 {first.get('formula')} 根 / K线 {first.get('bars')} 根）。"
            f"当前档位={formula_align_mode()}，默认只诊断不阻断信号。"
        )
    for strat in strategies:
        period = getattr(strat, "period", "?")
        if strat.id in errors:
            warnings.append(
                f"策略「{strat.name}」({period}) 公式执行失败：{errors[strat.id]}。"
                f"请检查通达信公式语法及其引用的副图公式是否存在。"
            )
            continue
        lines = output_lines.get(strat.id)
        if lines is None:
            # 该策略未产生诊断信息（非错误，可能被测试桩旁路）——跳过避免误报
            continue
        formula = db.get(Formula, strat.formula_id) if db is not None else None
        formula_name = formula.name if formula is not None else f"id={strat.formula_id}"
        sigs = (
            db.query(FormulaSignal).filter_by(formula_id=strat.formula_id).all()
            if db is not None else []
        )
        for sig in sigs:
            type_label = _SIGNAL_TYPE_LABELS.get(sig.signal_type, sig.signal_type)
            if sig.signal_name not in lines:
                warnings.append(
                    f"策略「{strat.name}」({period}) 的{type_label}信号"
                    f"「{sig.signal_name}」在公式「{formula_name}」的输出线中不存在。"
                    f"请检查信号名称是否与通达信公式输出线完全一致（当前输出线："
                    f"{'、'.join(sorted(lines)) or '无'}）。"
                )
                continue
            triggered = any(
                key[0] == strat.id
                and any(
                    o.get("name") == sig.signal_name
                    and o.get("value") == sig.trigger_value
                    for o in outs
                )
                for key, outs in signal_cache.items()
            )
            if not triggered:
                warnings.append(
                    f"策略「{strat.name}」({period}) 的{type_label}信号"
                    f"「{sig.signal_name}」（触发值={sig.trigger_value}）"
                    f"在回测区间内从未触发，本次回测不会产生该信号的交易。"
                    f"请检查策略周期是否与公式主图周期一致、触发值配置是否正确。"
                )
    return warnings


# --- 辅助：从 DB 读组装所需数据 ---


def _pool_stock_set(db: Session, pool_id: int) -> set:
    """股票池成分集合（每次实时查库）。

    原实现用进程级 dict 缓存且无失效入口：服务运行期内经接口增删池成分后，
    此处仍返回旧集合，而股票清单侧（_pool_stocks）实时查库 → 新增成分有行情
    无信号、删除成分仍出「幽灵信号」，回测静默失真且不可复现。改为实时查询
    （每策略一次，量级极小）。
    """
    return {
        row.stock_code
        for row in db.query(StockPoolStock).filter_by(pool_id=pool_id).all()
    }


def _pool_stocks(ps, db: Session, include_historical: bool = False) -> list:
    """回测所需全部股票：组合级池 ∪ 各策略级独立池（去重保序）。

    策略 stock_pool_id 为空的继承组合级（已在组合级中），非空才并入并集。
    ``include_historical=True``（J7 时点池开启）时再并入成员表出现过的全部代码
    ——历史成分必须能取到行情，否则「当时在池、现在已剔除」的票无法产生信号。
    db 为 None 时返回空。
    """
    if db is None:
        return []
    pool_ids = set(portfolio_pool_ids(db, ps))
    for s in _portfolio_strategies(ps, db):
        if s.stock_pool_id is not None:
            pool_ids.add(s.stock_pool_id)
    if not pool_ids:
        return []
    # ORDER BY：候选股票顺序稳定可复现（与增量侧 _pool_fp 的 code 排序口径一致；
    # 否则 SQLite 物理顺序抖动会让统一买入排序/资金分配顺序漂移）。
    rows = db.query(StockPoolStock).filter(
        StockPoolStock.pool_id.in_(pool_ids)
    ).order_by(StockPoolStock.pool_id, StockPoolStock.stock_code).all()
    seen: list = []
    for r in rows:
        if r.stock_code not in seen:
            seen.append(r.stock_code)
    if include_historical:
        hist = db.query(StockPoolMembership.stock_code).filter(
            StockPoolMembership.pool_id.in_(pool_ids)
        ).distinct().order_by(StockPoolMembership.stock_code).all()
        for (code,) in hist:
            if code and code not in seen:
                seen.append(code)
        # 序列池的历史期（回放补建在 selection_pool_intervals）：当时在池、现已
        # 剔除的票也必须取到行情，否则按日取成分后它们仍然产不出信号。
        from core.services.selection_pool_service import pit_interval_codes
        for code in pit_interval_codes(db, sorted(pool_ids)):
            if code not in seen:
                seen.append(code)
    return seen


def resolve_pool_pit_enabled(ps, req=None) -> bool:
    """回测时点股票池开关：run 级显式 > 组合默认。

    ``req.pool_pit_enabled`` 为 None（默认）时跟随组合 ``pool_pit_enabled``，
    行为与改动前逐字一致；显式 True/False 只作用于本次回测，不改组合配置
    ——实盘与增量续跑仍按组合默认（它们拿不到 req），避免一次对照回测把
    实盘切成 PIT 口径。
    """
    override = getattr(req, "pool_pit_enabled", None)
    if override is not None:
        return bool(override)
    return bool(getattr(ps, "pool_pit_enabled", False))


#: 成分口径四态（互不合并）：完整区间 / 月末快照推算 / 仅纳入日 / 无法判定
QUALITY_CALIBERS = ("complete", "tq_snapshot", "month_end_snapshot",
                    "in_date_only", "unknown")
#: 混合池期次数并列时的定标签顺序：越不确定越靠前（不把混合池说满）
#: ``tq_snapshot``（2026-12-25）：TQ 指数块按同步日开区间、消失日闭合的反推口径，
#: 比月末快照更细但仍有时滞；存量数据无此值，老池定标签结果不变。
QUALITY_TIE_ORDER = ("unknown", "in_date_only", "month_end_snapshot",
                     "tq_snapshot", "complete")


def _membership_caliber(quality, note) -> str:
    """单行成分口径：quality 列优先，NULL/空时回退 note 文本（存量行兼容）。

    口径（互不合并）：complete（公告/精确到日的完整区间）、tq_snapshot（TQ 指数块
    反推，按同步日开区间、消失日闭合）、month_end_snapshot（拿不到调样日，用相邻
    月末成分差反推——时滞是当初明确接受的已知代价，不能算口径未知）、
    in_date_only（只有纳入日）、unknown（无法判定）。
    """
    q = str(quality or "").strip()
    if q:
        if q == "pit_complete":
            return "complete"
        return q if q in QUALITY_CALIBERS else "unknown"
    text = str(note or "")
    if "month_end_snapshot" in text:
        return "month_end_snapshot"
    if "pit_complete" in text:
        return "complete"
    if "in_date_only" in text:
        return "in_date_only"
    if "tq_snapshot" in text:
        return "tq_snapshot"
    return "unknown"


def build_pool_pit_snapshot(db: Session, ps, req, pit_enabled: bool,
                            pit_timeline, signal_universe) -> dict:
    """构造 pool_timeline 参数快照（单组合与多组合共用，字段口径一致）。

    含 source（run_override/portfolio）、覆盖起点、区间是否开放及成分区间
    完整度（quality = complete/tq_snapshot/month_end_snapshot/in_date_only/unknown，
    读 memberships.quality 列，NULL 时回退 note 文本兼容存量行，附
    quality_counts 期次分布），供详情页/报告提示「等同旧口径 / TQ 同步推算 /
    月末快照 / 仅纳入日 / 口径未知」。
    """
    _pit_override = getattr(req, "pool_pit_enabled", None)
    # 成分口径（2026-12-24，二次修正）：quality 列优先，NULL 时回退 note 文本
    # （存量 19 万行只有 note）。四态互不合并——month_end_snapshot 是「月末快照
    # 反推调样日」的已知口径，不能算 unknown；只有 quality 与 note 都给不出线索
    # （或取值无法识别）才算 unknown，且**不回退成 complete**。
    # 混合池按「期次最多的口径」定标签，并列时取更不确定的一方（unknown >
    # in_date_only > month_end_snapshot > complete），避免把混合池说满。
    pit_quality = None
    quality_counts: Dict[str, int] = {}
    if pit_enabled and pit_timeline is not None and len(pit_timeline):
        _pit_pool_ids = portfolio_pool_ids(db, ps)
        _rows = db.query(StockPoolMembership.quality,
                         StockPoolMembership.note).filter(
            StockPoolMembership.pool_id.in_(_pit_pool_ids)).all()
        for quality, note in _rows:
            _key = _membership_caliber(quality, note)
            quality_counts[_key] = quality_counts.get(_key, 0) + 1
        if quality_counts:
            pit_quality = max(
                quality_counts.items(),
                key=lambda kv: (kv[1], -QUALITY_TIE_ORDER.index(kv[0])))[0]
        else:
            pit_quality = "unknown"
    return {
        "version": POOL_TIMELINE_VERSION,
        "enabled": pit_enabled,
        "source": "run_override" if _pit_override is not None else "portfolio",
        "digest": (pit_timeline.digest() if pit_enabled and len(pit_timeline) else None),
        "interval_count": len(pit_timeline) if pit_timeline is not None else 0,
        # 覆盖起点：晚于回测开始日说明「此前段无历史成分」，引擎会 fail-open
        # （回落当前成分），结果等同旧口径——详情页/报告据此给出提示。
        "coverage_from": (pit_timeline.coverage_from.isoformat()
                          if pit_timeline is not None and pit_timeline.coverage_from
                          else None),
        "coverage_open": bool(pit_timeline is not None and pit_timeline.coverage_open),
        "quality": pit_quality,
        # 各口径期次数（mixed pool 解释用）：quality=unknown 时据此说明「多少期
        # 来自月末快照 / 多少期完整」，前端与离线报告不必再反查库。
        "quality_counts": quality_counts,
        # 信号域口径（2026-12-14 修复）：PIT 开启时信号/取数/闸门统一用历史全域，
        # 旧记录缺此键=旧口径（只按当前成分算信号，可交易域退化为交集），不可混比。
        "signal_universe_count": (len(signal_universe)
                                  if signal_universe is not None else 0),
    }


def build_pool_timeline(db: Session, ps, end: Optional[date] = None):
    """读取时点成分区间 → ``PoolTimeline``（开关关闭时调用方不调用本函数）。

    只取组合级池 ∪ 策略级独立池的成员；``end`` 非空时剔除起点晚于回测终点的
    区间（未来成分不影响历史，纯剪枝）。
    """
    pool_ids = set(portfolio_pool_ids(db, ps))
    for s in _portfolio_strategies(ps, db):
        if s.stock_pool_id is not None:
            pool_ids.add(s.stock_pool_id)
    pool_ids.discard(None)
    if not pool_ids:
        return build_pool_timeline_from_rows([])
    query = db.query(StockPoolMembership).filter(
        StockPoolMembership.pool_id.in_(pool_ids))
    if end is not None:
        query = query.filter(StockPoolMembership.effective_from <= end)
    rows = query.order_by(
        StockPoolMembership.stock_code,
        StockPoolMembership.effective_from).all()
    # 序列池的历史期（2024-04-30 起，由回放补建在 selection_pool_intervals）也并入
    # 时间轴：memberships 只累积最近几期，缺了这段就会「无覆盖 → fail-open 回落
    # 当前成分」，历史回测于是用今天的股池判定信号。
    from core.services.selection_pool_service import pit_interval_rows
    rows = list(rows) + pit_interval_rows(db, sorted(pool_ids), end)
    return build_pool_timeline_from_rows(rows)


def pool_composition(ps, db: Session) -> Dict[str, List[str]]:
    """股票池成分快照：{pool_id(str): [stock_code 已排序]}。

    覆盖组合级池 ∪ 各策略级独立池；用于 params_snapshot 冻结「当时池里有哪些票」
    （仅存 stock_pool_id 无法复现，池成分后续可被编辑）。db 为 None 返回空。
    """
    if db is None:
        return {}
    pool_ids = set(portfolio_pool_ids(db, ps))
    for s in _portfolio_strategies(ps, db):
        if s.stock_pool_id is not None:
            pool_ids.add(s.stock_pool_id)
    pool_ids.discard(None)
    if not pool_ids:
        return {}
    rows = db.query(StockPoolStock.pool_id, StockPoolStock.stock_code).filter(
        StockPoolStock.pool_id.in_(pool_ids)
    ).order_by(StockPoolStock.pool_id, StockPoolStock.stock_code).all()
    out: Dict[str, List[str]] = {}
    for pool_id, code in rows:
        bucket = out.setdefault(str(pool_id), [])
        if code not in bucket:
            bucket.append(code)
    return out


def _corporate_missing_codes(ps, db: Session, ca_enabled: bool) -> List[str]:
    """exact 档：池内「公司行为未回填」的代码（回测结果显式标记用）。

    ``corporate_actions`` 表里没有行既可能代表「无除权事件」，也可能代表
    「没同步过」——两者必须区分。区分依据是 F 组同步写的覆盖清单
    （``corporate_actions_coverage.json``）：只有清单里 covered/no_events
    或事件表有行才算已覆盖，其余一律标 ``corporate_actions_missing``。
    """
    if not ca_enabled:
        return []
    try:
        from core.services.corporate_action_sync import missing_coverage_codes
        pool = pool_composition(ps, db)
        codes = sorted({code for bucket in pool.values() for code in bucket})
        return missing_coverage_codes(db, codes)
    except Exception:  # noqa: BLE001 — 覆盖核对失败只能留空（不阻断回测）
        return []


def _pool_stock_names(ps, db: Session) -> dict:
    """回测股票池的 {stock_code: stock_name}（供涨跌停规则识别 ST）。

    与 `_pool_stocks` 同一池并集口径（组合级 ∪ 策略级）；名称缺失的标的不进
    字典，引擎按板块常规幅度兜底（偏宽）。db 为 None 时返回空。
    """
    if db is None:
        return {}
    pool_ids = set(portfolio_pool_ids(db, ps))
    for s in _portfolio_strategies(ps, db):
        if s.stock_pool_id is not None:
            pool_ids.add(s.stock_pool_id)
    if not pool_ids:
        return {}
    rows = db.query(StockPoolStock).filter(
        StockPoolStock.pool_id.in_(pool_ids)
    ).order_by(StockPoolStock.pool_id, StockPoolStock.stock_code).all()
    names: dict = {}
    for r in rows:
        if r.stock_name and r.stock_code not in names:
            names[r.stock_code] = r.stock_name
    return names


def _backtest_signal_excluded_ids(strategies, db: Session) -> set:
    """回测中必然不产生信号的策略 id 集合（唯一判据：公式来源=外部文件）。

    XB-1：``formulas.engine == 'external'`` 的公式由实盘预警文件注入信号，
    回测在 ``build_signal_cache`` 里直接跳过其信号计算（零信号/零成交），
    因此它的 period / risk_eval_periods 不应驱动取数——否则分钟周期会把整个
    回测区间（数百天 × 上百只）拉一遍，白跑且单片超 P2 预算。
    db 无 ``get``（测试桩）或缺公式时一律不排除，行为与改动前一致。
    """
    excluded: set = set()
    get_formula = getattr(db, "get", None)
    if get_formula is None:
        return excluded
    for s in strategies or []:
        sid = getattr(s, "id", None)
        formula_id = getattr(s, "formula_id", None)
        if sid is None or formula_id is None:
            continue
        formula = get_formula(Formula, formula_id)
        if formula is not None and is_external_formula(formula):
            excluded.add(sid)
    return excluded


def _strategy_periods(ps, db: Session) -> list:
    """所有策略的 period 去重（保持顺序）。

    A（2026-12-25）：把各策略的 ``risk_eval_periods``（风控评估周期集合，NULL=跟随
    period）一并并入取数周期——否则日线策略设 5m/1m 风控时时间轴上没有对应 bar，
    风控永远等不到评估时点。**默认（全部 NULL）返回与改动前逐字一致**。
    注意 1m 数据量约为日线的 240 倍：只有显式配置时才扩容取数。

    XB-2（2026-12-25）：来源=外部文件的策略在回测中零信号（见
    ``_backtest_signal_excluded_ids``），其周期不驱动取数；全部策略都是外部
    文件驱动时兜底为 1d（引擎照常跑、结果 warnings 仍逐策略标注「未参与回测」）。
    """
    if db is None:
        return ["1d"]
    strats = _portfolio_strategies(ps, db)
    excluded = _backtest_signal_excluded_ids(strats, db)
    seen: list = []
    for s in strats:
        if getattr(s, "id", None) in excluded:
            continue
        for p in [s.period, *parse_risk_eval_periods(
                getattr(s, "risk_eval_periods", None))]:
            if p not in seen:
                seen.append(p)
    if not seen and excluded:
        logger.warning(
            "[回测] 组合 %s 的全部策略均由外部文件驱动（engine=external），"
            "回测不产生任何信号；取数周期兜底为 1d，避免空周期导致回测崩溃。",
            getattr(ps, "id", "?"))
    return seen or ["1d"]


def _portfolio_strategies(ps, db: Session) -> list:
    if db is None:
        return []
    # ORDER BY id：策略处理顺序确定化（master/slave 同 bar 现金审批与 follow_master
    # 镜像依赖遍历顺序，未排序会被 SQLite 物理顺序抖动导致非确定性）。
    return db.query(Strategy).filter_by(portfolio_id=ps.id).order_by(Strategy.id).all()


def _kline_time_range(klines: dict):
    """从 klines 取最早/最晚时间，返回 (start_str, end_str) YYYYMMDD。"""
    times = []
    for periods in klines.values():
        for df in periods.values():
            if "datetime" in df.columns:
                times.extend(df["datetime"].to_list())
    if not times:
        return "", ""
    t_min, t_max = min(times), max(times)
    return t_min.strftime("%Y%m%d"), t_max.strftime("%Y%m%d")


# ---------------------------------------------------------------------------
# 持久化引擎产出
# ---------------------------------------------------------------------------
def _dedup_daily_by_date(snaps: list) -> list:
    """bar 级快照 → 日级：每日只保留最后一根 bar（日收盘）。

    引擎快照按 30m 等周期逐 bar 生成（一天多行）。落库/计数统一按日去重，
    与 Evaluator._daily_rows / build_return_buckets 口径一致（否则前端
    净值曲线一天多个点、逐行算"日收益"会混入日内收益）。快照按时间有序，
    同日覆盖即可取到最后一根 bar，返回结果保持日期升序。
    """
    by_date: dict = {}
    for snap in snaps:
        by_date[snap["snap_date"]] = snap
    return list(by_date.values())


def _strategy_initial_capitals(strategies: list, initial_capital) -> dict:
    """与引擎共享现金分摊一致，计算每个策略的初始权益。"""
    if initial_capital is None:
        return {}
    rows = list(strategies or [])
    total = Decimal(str(initial_capital))
    ratios = {
        getattr(s, "id", getattr(s, "strategy_id", None)): Decimal(str(
            getattr(s, "capital_ratio", 0) or 0))
        for s in rows
    }
    sum_ratio = sum(ratios.values(), Decimal("0"))
    n = max(len(rows), 1)
    return {
        sid: total * (ratio / sum_ratio) if sum_ratio > 0 else total / n
        for sid, ratio in ratios.items()
    }


def _with_returns(snaps: list, initial_capital=None) -> list:
    """按初始权益回填 daily_return / cumulative_return，包含首日盈亏。

    未提供初始权益的独立调用保留首个日末为基期；生产落库与重算必须显式传入。
    prev/base 为 0 时防御为 0，不产生除零。
    """
    out = []
    base = Decimal(str(initial_capital)) if initial_capital is not None else None
    prev = base
    for snap in snaps:
        v = snap["total_value"]
        if base is None:
            base = v
            prev = v
            dr, cum = 0.0, 0.0
        else:
            dr = float((v - prev) / prev) if prev else 0.0
            cum = float(v / base - 1) if base else 0.0
        out.append({**snap, "daily_return": dr, "cumulative_return": cum})
        prev = v
    return out


def _persist_result(
    db: Session, record_id: int, ps_id: int, result: dict, strategies: list,
    initial_capital=None, write_evaluations: bool = True,
) -> None:
    strategy_initials = _strategy_initial_capitals(strategies, initial_capital)
    for trade in result["trades"]:
        db.add(BacktestTrade(
            backtest_record_id=record_id,
            strategy_id=trade.strategy_id,
            formula_signal_id=None,
            signal_name=trade.signal_name or "",
            # 送转零成本批次没有信号类型（SPLIT 不是信号成交），落空串；
            # 其余成交照旧写枚举值。
            signal_type=(trade.signal_type.value if trade.signal_type else ""),
            stock_code=trade.stock_code,
            trade_type=trade.trade_type.value,
            price=trade.price,
            ref_price=getattr(trade, "ref_price", None),
            quantity=trade.quantity,
            amount=trade.amount,
            commission=trade.commission,
            stamp_duty=trade.stamp_duty,
            transfer_fee=trade.transfer_fee,
            bar_time=trade.trade_time,
        ))
    for snap in _with_returns(
            _dedup_daily_by_date(result["snapshots"]), initial_capital):
        db.add(BacktestDailySnapshot(
            backtest_record_id=record_id,
            target_type="portfolio",
            target_id=ps_id,
            snap_date=snap["snap_date"],
            total_value=snap["total_value"],
            cash=snap["cash"],
            market_value=snap.get("market_value", Decimal("0")),
            daily_return=snap.get("daily_return"),
            cumulative_return=snap.get("cumulative_return"),
            benchmark_value=snap.get("benchmark_value"),
            # 市场多空门控当日生效状态/强度（仅启用门控的 run 有值，其余 NULL）
            gate_state=snap.get("gate_state"),
            gate_strength=snap.get("gate_strength"),
            # 新回测才有 positions 键；空仓写 "[]"（有效负载），老引擎结果为 None
            positions_json=(
                json.dumps(snap["positions"], default=str)
                if snap.get("positions") is not None else None
            ),
            # 资金池（0021 A5）：引擎未接入时为 None（列可空），默认路径不变
            capital_pool_version=snap.get("capital_pool_version"),
            entitlement_json=snap.get("entitlement_json"),
            # 资金池 L2 借据（0021 B3）：未建模的 run 为 NULL，默认路径不变
            loan_model_version=snap.get("loan_model_version"),
        ))
    ev = result.get("evaluations") or {}
    if write_evaluations:
        db.add(BacktestEvaluation(
            backtest_record_id=record_id,
            target_type="portfolio",
            target_id=ps_id,
            **{f: ev.get(f) for f in _EVALUATION_FIELDS},
        ))

    # ---- 策略层快照 + 评估 ----
    strategy_snaps = result.get("strategy_snapshots") or {}
    strategy_evals = result.get("strategy_evaluations") or {}
    for sid, snaps in strategy_snaps.items():
        for snap in _with_returns(
                _dedup_daily_by_date(snaps), strategy_initials.get(sid)):
            db.add(BacktestDailySnapshot(
                backtest_record_id=record_id,
                target_type="strategy",
                target_id=sid,
                snap_date=snap["snap_date"],
                total_value=snap["total_value"],
                cash=snap.get("cash", Decimal("0")),
                market_value=snap.get("market_value", Decimal("0")),
                daily_return=snap.get("daily_return"),
                cumulative_return=snap.get("cumulative_return"),
                # 引擎已注入与组合同日的基准值（FR-1 策略层相对指标数据源）
                benchmark_value=snap.get("benchmark_value"),
                positions_json=(
                    json.dumps(snap["positions"], default=str)
                    if snap.get("positions") is not None else None
                ),
            ))
    if write_evaluations:
        for sid, sev in strategy_evals.items():
            db.add(BacktestEvaluation(
                backtest_record_id=record_id,
                target_type="strategy",
                target_id=sid,
                **{f: sev.get(f) for f in _EVALUATION_FIELDS},
            ))

    # ---- 决策闸门事件（止损/止盈/熔断/资金不足/超仓…逐触发一条，调参可观测性）----
    for d in result.get("decisions") or []:
        # message 是纯自由文本（标的/门槛/数值/方向都在独立列），列宽 String(200)。
        # 实测 9.7 万条决策事件最长 74 字，从未触顶；这里只在超限时截断并留省略号，
        # 避免静默丢尾巴（扩列宽需迁移，暂不为此改表）。
        msg = d.get("message") or ""
        db.add(BacktestDecisionEvent(
            backtest_record_id=record_id,
            gate=d["gate"],
            layer=d["layer"],
            action=d["action"],
            portfolio_id=d.get("portfolio_id"),
            strategy_id=d.get("strategy_id"),
            stock_code=d.get("stock_code"),
            bar_time=d.get("bar_time"),
            param_name=d.get("param_name"),
            param_value=d.get("param_value"),
            actual_value=d.get("actual_value"),
            requested_qty=d.get("requested_qty"),
            final_qty=d.get("final_qty"),
            message=msg if len(msg) <= 200 else msg[:199] + "…",
            # 资金池（0021 A5）：引擎未接入时为 None（列可空）
            capital_pool_version=d.get("capital_pool_version"),
            entitlement_json=d.get("entitlement_json"),
        ))

    # params_snapshot 落策略级参数（2026-11-16 P1）：此前本函数收了 strategies 却未落库，
    # 记录只有组合级字段 → 策略公式/周期/风控阈值/主从/轮动改动后无法解释与复现。
    # 以本轮回测实际装配（含 param_overrides 微扰）的策略对象为准补齐，纯 JSON 字段
    # （不加表列），并保持 sort_keys 与创建时同口径。
    rec = db.get(BacktestRecord, record_id)
    if rec is not None and strategies:
        try:
            payload = json.loads(rec.params_snapshot or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        payload["strategies"] = _strategy_snapshot_rows(strategies)
        rec.params_snapshot = json.dumps(payload, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------
def caliber_stale_from_snapshot(raw) -> Tuple[bool, Optional[str]]:
    """纯函数版「口径已过期」判据（供记录序列化与观测汇总共用）。

    ``raw`` 为 ``params_snapshot`` 原值（dict 或 JSON 字符串）。不读库、不写库。
    """
    if not raw:
        return True, "params_snapshot 缺失"
    snap = raw
    if isinstance(raw, str):
        try:
            snap = json.loads(raw)
        except (TypeError, ValueError):
            return True, "params_snapshot 无法解析"
    if not isinstance(snap, dict):
        return True, "params_snapshot 结构非法"
    caliber = snap.get("price_caliber")
    caliber = caliber if isinstance(caliber, dict) else {}
    reasons: List[str] = []
    dividend_mode = snap.get("dividend_mode") or caliber.get("backtest_adjust")
    if dividend_mode != "exact":
        reasons.append("复权口径=%s，非 exact" % (dividend_mode or "缺省"))
    version = snap.get("price_caliber_version") or caliber.get("version")
    if not version:
        reasons.append("缺少 price_caliber_version")
    if not reasons:
        return False, None
    return True, "；".join(reasons)


def _caliber_stale(record) -> Tuple[bool, Optional[str]]:
    """记录级包装：口径过期判据见 ``caliber_stale_from_snapshot``。"""
    return caliber_stale_from_snapshot(getattr(record, "params_snapshot", None))


def build_open_rank_snapshot(settings: dict | None) -> dict:
    """从组合行业层设置构造 ``params_snapshot['open_rank']`` 的可比口径。

    单一构造点供单回测 / 多组合批 / walk-forward 共用，避免三处字段漂移。
    ``settings`` 为 ``portfolio_settings.get_industry_settings`` 的返回值（已含
    apply_industry_overrides 的 run 级覆盖）；缺省按「code_order + 无行业上限」
    解释，与补齐字段之前的默认行为一致。
    """
    cfg = dict(settings or {})
    try:
        cap = max(0, int(cfg.get("industry_max_per_industry") or 0))
    except (TypeError, ValueError):
        cap = 0
    return {
        "mode": str(cfg.get("open_rank_mode") or "code_order"),
        "seed": cfg.get("open_rank_seed"),
        "industry_rank_enabled": bool(cfg.get("industry_rank_enabled", False)),
        "industry_max_per_industry": cap,
    }


def open_rank_from_snapshot(raw) -> Tuple[Optional[str], Optional[str], bool]:
    """(version, mode, 是否旧口径)：名额分配口径只读解析。

    旧记录没有 ``open_rank`` 键（P0 之前的名额分配是「代码升序先到先得 +
    max_holdings 不数同 bar 已分配」）→ version/mode 为 None 且 stale=True，
    供前端标注「与修复后结果不可混比」。不写库、不抛异常。
    """
    if not raw:
        return None, None, True
    snap = raw
    if isinstance(raw, str):
        try:
            snap = json.loads(raw)
        except (TypeError, ValueError):
            return None, None, True
    if not isinstance(snap, dict):
        return None, None, True
    block = snap.get("open_rank")
    if not isinstance(block, dict):
        return None, None, True
    version = block.get("version") or None
    mode = block.get("mode") or None
    stale = version != OPEN_RANK_VERSION
    return version, mode, stale


def pool_pit_from_snapshot(raw) -> Optional[dict]:
    """时点股票池（PIT）标记：从 params_snapshot 只读提取，列表页用。

    ``raw`` 可为 JSON 字符串或已解析 dict；缺 ``pool_timeline`` 键 → None
    （PIT 功能之前的老记录，前端显示「—」而不是「关」，避免误读为主动关闭）。
    """
    if not raw:
        return None
    snap = raw
    if isinstance(raw, str):
        try:
            snap = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(snap, dict):
        return None
    block = snap.get("pool_timeline")
    if not isinstance(block, dict):
        return None
    return {
        "enabled": bool(block.get("enabled")),
        "interval_count": int(block.get("interval_count") or 0),
        "source": block.get("source"),
        "digest": block.get("digest"),
        "coverage_from": block.get("coverage_from"),
        "coverage_open": bool(block.get("coverage_open")),
        "quality": block.get("quality"),
    }


def _serialize_record(r: BacktestRecord) -> dict:
    out = {
        "id": r.id,
        "portfolio_strategy_id": r.portfolio_strategy_id,
        "name": r.name,
        "start_date": r.start_date.isoformat() if r.start_date else None,
        "end_date": r.end_date.isoformat() if r.end_date else None,
        "status": r.status,
        "error_message": r.error_message,
        "warnings": json.loads(r.warnings_json) if r.warnings_json else [],
        # B6 考核口径（历史记录无该列值时回落 absolute）
        "evaluation_profile": getattr(r, "evaluation_profile", None) or "absolute",
        # C7 IS/OOS 门槛（默认关；gate_status None=未启用/未评估）
        "is_oos_gate_enabled": bool(getattr(r, "is_oos_gate_enabled", False)),
        "oos_gate_min_ratio": _f(getattr(r, "oos_gate_min_ratio", None)),
        "gate_status": getattr(r, "gate_status", None),
        "gate_reasons": (
            json.loads(r.gate_reasons) if getattr(r, "gate_reasons", None) else []
        ),
        "validation": (
            json.loads(r.validation_json) if getattr(r, "validation_json", None) else None
        ),
        # F1 数据质量（历史记录无该列值为 None，前端整块隐藏）
        "data_quality": (
            json.loads(r.data_quality_json)
            if getattr(r, "data_quality_json", None) else None
        ),
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        # 0021 E5：拼盘/多组合批成员标记，供前端折叠与对比默认排除
        "run_group_id": getattr(r, "run_group_id", None),
        # 回测续跑按钮门控：显式输出子回测归属（列表接口已过滤非空，
        # 仍输出 None 以保持前后端字段契约稳定，避免前端 undefined === null 失配）
        "walk_forward_run_id": getattr(r, "walk_forward_run_id", None),
        "param_perturb_run_id": getattr(r, "param_perturb_run_id", None),
    }
    # 运行中进度（2026-12-14）：引擎逐 bar 上报 → 进程内表；仅 running 时输出，
    # 供前端显示「运行中 42%」。无进度（刚启动/非本进程发起的运行）时不出该键。
    if r.status == "running":
        _prog = run_progress(r.id)
        if _prog:
            out["progress"] = _prog
    stale, stale_reason = _caliber_stale(r)
    out["caliber_stale"] = stale
    out["caliber_stale_reason"] = stale_reason
    # 名额分配口径（P0，2026-12-07）：旧记录缺键 → stale=True，不参与混比
    # 快照只解析一次，open_rank 与 PIT 共用（params_snapshot 含数据指纹，体积较大）
    snap_obj = None
    if getattr(r, "params_snapshot", None):
        try:
            parsed = json.loads(r.params_snapshot)
            snap_obj = parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError):
            snap_obj = None
    rank_version, rank_mode, rank_stale = open_rank_from_snapshot(snap_obj)
    out["open_rank_version"] = rank_version
    out["open_rank_mode"] = rank_mode
    out["open_rank_stale"] = rank_stale
    # 时点股票池（PIT）：列表页标记，None/PIT 之前的记录前端显示「—」
    out["pool_pit"] = pool_pit_from_snapshot(snap_obj)
    # E-14（2026-12-24）：绑定会话时下拉需要直接显示回测口径的退出模式/最长持有，
    # 否则只能看到区间/状态，选完才知道和当前会话口径不一致。快照只解析一次。
    out["exit_mode"], out["time_stop_bars"] = _exit_mode_from_snapshot(snap_obj)
    return out


def _exit_mode_from_snapshot(snap_obj) -> tuple:
    """从已解析的 params_snapshot 取 (exit_mode, time_stop_bars)。

    旧快照缺键/非法值 → live + None（历史行为：回测恒按 live 执行）。
    """
    if not isinstance(snap_obj, dict):
        return "live", None
    raw_mode = snap_obj.get("exit_mode")
    mode = raw_mode if raw_mode in EXIT_MODES else "live"
    raw_bars = snap_obj.get("time_stop_bars")
    try:
        bars = int(raw_bars) if raw_bars is not None else None
    except (TypeError, ValueError):
        bars = None
    if bars is not None and bars <= 0:
        bars = None
    return mode, bars


def _f(v) -> float | None:
    """Decimal → float，None 透传（沿用 _serialize_strategy 模式）。"""
    return float(v) if v is not None else None


def _serialize_snapshot(s: BacktestDailySnapshot, include_positions: bool = False) -> dict:
    d = {
        "snap_date": s.snap_date.isoformat() if s.snap_date else None,
        "total_value": _f(s.total_value),
        "cash": _f(s.cash),
        "market_value": _f(s.market_value),
        "daily_return": _f(s.daily_return),
        "cumulative_return": _f(s.cumulative_return),
        "benchmark_value": _f(s.benchmark_value),
        "gate_state": s.gate_state,
        "gate_strength": s.gate_strength,
    }
    if include_positions:
        # 仅末期快照带持仓明细（供「同步持仓股到通达信自选」等期末用途）：
        # 全量快照都带会让详情 payload 暴涨（数千条 × 持仓数）。
        try:
            d["positions"] = json.loads(s.positions_json) if s.positions_json else []
        except (TypeError, ValueError):
            d["positions"] = []
    return d


def _serialize_trade(t: BacktestTrade) -> dict:
    return {
        "id": t.id,
        "strategy_id": t.strategy_id,
        "signal_name": t.signal_name,
        "signal_type": t.signal_type,
        "stock_code": t.stock_code,
        "trade_type": t.trade_type,
        "price": _f(t.price),
        "quantity": t.quantity,
        "amount": _f(t.amount),
        "commission": _f(t.commission),
        "stamp_duty": _f(t.stamp_duty),
        "transfer_fee": _f(t.transfer_fee),
        "bar_time": t.bar_time.isoformat() if t.bar_time else None,
    }


def _serialize_trade_with_name(t: BacktestTrade, name_map: dict) -> dict:
    """带策略名的交易序列化（详情页策略列展示）。"""
    d = _serialize_trade(t)
    d["strategy_name"] = name_map.get(t.strategy_id, f"策略{t.strategy_id}")
    return d


#: 有「出货方向」语义、且每次触发都对应一笔卖出的四个闸门（时间止损按实际开启计）。
#: 合计行触发次数只累加这四类；其余闸门（成交量/名额/拦截等）计入 all_gate_events。
_EXIT_DIRECTION_GATES = ("stop_loss", "take_profit", "trailing_stop", "time_stop")


def build_exit_reason_stats(trades: list, decisions: list | None = None) -> dict:
    """退出原因统计（每次回测都算，与 exit_mode 无关，供四模式横向对比）。

    唯一归因真源 = 每笔 SELL 成交自身的 signal_name；用 FIFO 把卖出拆到对应
    买入批次，避免「闸门事件 → 成交」时间窗口匹配带来的漏归因/重复归因。
    统计各退出原因的：闸门触发次数、归因成交笔数、FIFO 平仓批次、
    已实现净利/占比、平均净收益率、平均持仓天数。
    - 净收益 = (卖出成交金额 − 卖出费用) − (买入成交金额 + 买入费用)，按 FIFO
      批次股数比例分摊；成交金额取库内 amount，不用 NUMERIC(10,3) 的 price
      （ORM 读回已量化，乘股数会二次舍入压低已实现净利）。
      收益率分母 = 买入成本额（含买入费用）。
    - 持仓天数 = (卖出时间 − 买入时间).days，与自然日一致（Evaluator 同口径）。
    - 公式 CLOSE 退出记为 signal_name（如「动量2号」）；风控退出记为
      stop_loss / take_profit / trailing_stop / time_stop / corporate_action。
    只读现算，不改落库结构；FIFO 拆批与 evaluator._compute_trade_metrics 对齐。
    """
    from collections import deque

    def _fees(tr) -> Decimal:
        return ((getattr(tr, "commission", None) or Decimal("0"))
                + (getattr(tr, "stamp_duty", None) or Decimal("0"))
                + (getattr(tr, "transfer_fee", None) or Decimal("0")))

    def _gross(tr, qty: int) -> Decimal:
        """成交金额（不含费用）：优先用库内 amount，缺列才退回 price × 股数。

        backtest_trades.price 是 NUMERIC(10,3)，ORM 读回已被量化到 3 位小数；
        用它乘股数会把每笔成交额再舍入一次（1100+ 笔累计偏低数百元）。
        amount 是 Numeric(15,2) 的成交额，成交时按未量化价格 × 股数一次取整，
        用它反推净额可避免二次舍入。
        """
        amt = getattr(tr, "amount", None)
        if amt is not None:
            amt = Decimal(str(amt))
            if amt != 0:
                return amt
        price = getattr(tr, "price", None)
        return Decimal(str(price)) * Decimal(qty) if price is not None else Decimal("0")

    def _fill_id(tr) -> object:
        tid = getattr(tr, "id", None)
        if tid is not None:
            return tid
        return (getattr(tr, "strategy_id", 0), getattr(tr, "stock_code", ""),
                getattr(tr, "bar_time", None), tr.price, getattr(tr, "quantity", 0))

    fifo: dict = {}
    buckets: dict = {}
    all_sell_ids: set = set()
    total_pnl = Decimal("0")
    total_ret_sum = Decimal("0")
    total_ret_n = 0
    total_hold_sum = 0

    def _tt(tr):
        return getattr(getattr(tr, "trade_type", None), "value",
                       getattr(tr, "trade_type", None))

    for tr in trades:
        key = (getattr(tr, "strategy_id", 0), getattr(tr, "stock_code", ""))
        fifo.setdefault(key, deque())
        tt = _tt(tr)
        if tt in ("BUY", "SPLIT"):
            buy_qty = int(tr.quantity or 0)
            # SPLIT 是零成本送转批次；其余成交按「成交金额 + 买入费用」记成本。
            cost = Decimal("0") if tt == "SPLIT" else _gross(tr, buy_qty) + _fees(tr)
            fifo[key].append((cost, buy_qty, tr.bar_time))
        elif tt == "SELL":
            reason = getattr(tr, "signal_name", None) or "unknown"
            sell_qty = int(tr.quantity or 0)
            # 卖出净额 = 成交金额 − 卖出费用；按成交额（而非量化单价×股数）计算，
            # 避免 3 位小数价格二次舍入把已实现净利压低。
            proceeds = _gross(tr, sell_qty) - _fees(tr)
            sell_id = _fill_id(tr)
            all_sell_ids.add(sell_id)
            b = buckets.setdefault(reason, {"count": 0, "pnl": Decimal("0"),
                                            "ret_sum": Decimal("0"), "ret_n": 0,
                                            "hold_sum": 0, "sell_ids": set()})
            b["sell_ids"].add(sell_id)
            remaining = sell_qty
            while remaining > 0 and fifo[key]:
                lot_cost, bq, bt = fifo[key][0]
                taken = min(remaining, bq)
                cost_taken = (lot_cost * Decimal(taken) / Decimal(bq)
                              if bq > 0 else Decimal("0"))
                proceeds_taken = (proceeds * Decimal(taken) / Decimal(sell_qty)
                                  if sell_qty > 0 else Decimal("0"))
                pnl = proceeds_taken - cost_taken
                basis = cost_taken
                ret = pnl / basis if basis > 0 else None
                hold = ((tr.bar_time - bt).days
                        if tr.bar_time is not None and bt is not None else 0)
                b["count"] += 1
                b["pnl"] += pnl
                b["hold_sum"] += hold
                total_pnl += pnl
                total_hold_sum += hold
                if ret is not None:
                    b["ret_sum"] += ret
                    b["ret_n"] += 1
                    total_ret_sum += ret
                    total_ret_n += 1
                remaining -= taken
                if taken >= bq:
                    fifo[key].popleft()
                else:
                    fifo[key][0] = (lot_cost - cost_taken, bq - taken, bt)

    trigger_counts: dict = {}
    if decisions is not None:
        for d in decisions:
            gate = (d.get("gate") if isinstance(d, dict)
                    else getattr(d, "gate", None))
            if gate is not None:
                trigger_counts[gate] = trigger_counts.get(gate, 0) + 1

    reasons = []
    for reason, b in buckets.items():
        reasons.append({
            "reason": reason,
            "trigger_events": trigger_counts.get(reason, 0) if decisions is not None else None,
            "sell_fills": len(b["sell_ids"]),
            "closed_lots": b["count"],
            "avg_return": round(float(b["ret_sum"] / b["ret_n"]), 6) if b["ret_n"] else None,
            "avg_holding_days": round(b["hold_sum"] / b["count"], 2),
            "realized_pnl": round(float(b["pnl"]), 2),
            "share_of_realized_pnl": round(float(b["pnl"] / total_pnl), 6) if total_pnl else None,
        })
    reasons.sort(key=lambda r: r["closed_lots"], reverse=True)
    # 合计行触发次数只累加四个「出货方向」闸门（止损/止盈/移动止损/时间止损），
    # 与上面各行可列相加；全部闸门事件（含成交量/拦截/名额等非退出事件）单列
    # all_gate_events，避免读者把拦截类事件当成退出触发次数。
    exit_trigger_total = (
        sum(trigger_counts.get(r, 0) for r in _EXIT_DIRECTION_GATES)
        if decisions is not None else None)
    all_gate_events = sum(trigger_counts.values()) if decisions is not None else None
    return {
        "version": "exit_reason_v1",
        "total_trigger_events": exit_trigger_total,
        "all_gate_events": all_gate_events,
        "exit_direction_gates": list(_EXIT_DIRECTION_GATES),
        "total_sell_fills": len(all_sell_ids),
        "total_closed_lots": sum(r["closed_lots"] for r in reasons),
        "total_avg_return": round(float(total_ret_sum / total_ret_n), 6) if total_ret_n else None,
        "total_avg_holding_days": round(total_hold_sum / sum(r["closed_lots"] for r in reasons), 2)
        if reasons else 0,
        "total_realized_pnl": round(float(total_pnl), 2),
        "reasons": reasons,
    }


def _serialize_decision(d: BacktestDecisionEvent) -> dict:
    """决策闸门事件 → dict（详情页下钻明细）。"""
    return {
        "id": d.id,
        "gate": d.gate,
        "layer": d.layer,
        "action": d.action,
        "portfolio_id": d.portfolio_id,
        "strategy_id": d.strategy_id,
        "stock_code": d.stock_code,
        "bar_time": d.bar_time.isoformat() if d.bar_time else None,
        "param_name": d.param_name,
        "param_value": d.param_value,
        "actual_value": d.actual_value,
        "requested_qty": d.requested_qty,
        "final_qty": d.final_qty,
        "message": d.message,
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


def _serialize_decision_summary(s: dict) -> dict:
    """聚合统计行 → dict（bar_time 转 ISO 字符串）。"""
    return {
        "gate": s["gate"],
        "layer": s["layer"],
        "action": s["action"],
        "param_name": s["param_name"],
        "param_value": s["param_value"],
        "count": s["count"],
        "first_bar_time": s["first_bar_time"].isoformat() if s.get("first_bar_time") else None,
        "last_bar_time": s["last_bar_time"].isoformat() if s.get("last_bar_time") else None,
        "stock_count": s["stock_count"],
        "requested_qty_sum": s["requested_qty_sum"],
        "final_qty_sum": s["final_qty_sum"],
    }


def _serialize_evaluation(e: BacktestEvaluation) -> dict:
    return {
        "total_return": _f(e.total_return),
        "annual_return": _f(e.annual_return),
        "max_drawdown": _f(e.max_drawdown),
        "volatility": _f(e.volatility),
        "sharpe_ratio": _f(e.sharpe_ratio),
        "sortino_ratio": _f(e.sortino_ratio),
        "downside_volatility": _f(e.downside_volatility),
        "calmar_ratio": _f(e.calmar_ratio),
        "win_rate": _f(e.win_rate),
        "profit_factor": _f(e.profit_factor),
        "total_trades": e.total_trades,
        "closed_trades": e.closed_trades,
        "benchmark_return": _f(e.benchmark_return),
        "avg_holding_days": _f(e.avg_holding_days),
        "var_95": _f(e.var_95),
        "cvar_95": _f(e.cvar_95),
        "avg_recovery_days": _f(e.avg_recovery_days),
        "max_recovery_days": e.max_recovery_days,
        "ulcer_index": _f(e.ulcer_index),
        "return_stability": _f(e.return_stability),
        "beta": _f(e.beta),
        "jensen_alpha": _f(e.jensen_alpha),
        "excess_annual_return": _f(e.excess_annual_return),
        "tracking_error": _f(e.tracking_error),
        "information_ratio": _f(e.information_ratio),
        "up_capture_ratio": _f(e.up_capture_ratio),
        "down_capture_ratio": _f(e.down_capture_ratio),
        "excess_max_drawdown": _f(e.excess_max_drawdown),
        "excess_calmar_ratio": _f(e.excess_calmar_ratio),
        "annual_turnover": _f(e.annual_turnover),
        "total_cost_ratio": _f(e.total_cost_ratio),
        "avg_position_utilization": _f(e.avg_position_utilization),
        "empty_days_ratio": _f(e.empty_days_ratio),
        "max_single_weight": _f(e.max_single_weight),
        "hhi": _f(e.hhi),
        "max_consecutive_loss_days": e.max_consecutive_loss_days,
        "max_consecutive_profit_days": e.max_consecutive_profit_days,
        "worst_daily_return": _f(e.worst_daily_return),
        "worst_weekly_return": _f(e.worst_weekly_return),
        "return_skewness": _f(e.return_skewness),
        "return_kurtosis": _f(e.return_kurtosis),
    }


def build_return_buckets(snaps: list) -> dict:
    """从组合级每日快照构建月度矩阵 + 年度统计，供热力图/箱线图/年柱使用。

    snaps: BacktestDailySnapshot ORM 列表（按 snap_date 升序）。
    返回: {
        "monthly_matrix": {"years": [...], "months": [...], "matrix": [[...]], "text": [[...]]},
        "yearly": [{"year": int, "daily_returns": [...], "monthly_returns": [...], "annual_return": float}, ...],
    }
    每日净值取同日最后一条（日内多 bar 回测取日收盘），与 Evaluator._daily_returns 口径一致。
    """
    from collections import OrderedDict

    # --- 日净值序列（同日末条去重）---
    daily_map: OrderedDict = OrderedDict()
    for s in snaps:
        d = s.snap_date
        v = float(s.total_value) if s.total_value is not None else 0.0
        daily_map[d] = v  # 同日覆盖，保留最后一条
    dates = list(daily_map.keys())
    values = list(daily_map.values())
    if len(dates) < 2:
        return {"monthly_matrix": {"years": [], "months": [], "matrix": [], "text": []}, "yearly": []}

    # --- 日收益序列 ---
    daily_returns = []
    for i in range(1, len(values)):
        prev = values[i - 1]
        daily_returns.append((values[i] - prev) / prev if prev != 0 else 0.0)
    daily_dates = dates[1:]

    # --- 月度收益：按月末净值 pct_change ---
    # 按 (year, month) 分组，取组内最后一个日净值
    monthly_vals: OrderedDict = OrderedDict()  # (year, month) → 日净值
    for d, v in daily_map.items():
        key = (d.year, d.month)
        monthly_vals[key] = v  # 同月覆盖，保留月末最后一条
    month_keys = list(monthly_vals.keys())
    month_vals = list(monthly_vals.values())
    monthly_returns = {}
    for i in range(1, len(month_keys)):
        key = month_keys[i]
        prev_val = month_vals[i - 1]
        cur_val = month_vals[i]
        monthly_returns[key] = (cur_val - prev_val) / prev_val if prev_val != 0 else 0.0

    # 构建年/月矩阵
    all_years = sorted(set(k[0] for k in month_keys))
    all_months = list(range(1, 13))
    matrix = []  # matrix[i][j] = 百分比数值或 None
    text = []
    for y in all_years:
        row_z = []
        row_t = []
        for m in all_months:
            val = monthly_returns.get((y, m))
            if val is not None:
                row_z.append(round(val * 100, 2))
                row_t.append(f"{val * 100:+.2f}%")
            else:
                row_z.append(None)
                row_t.append("")
        matrix.append(row_z)
        text.append(row_t)

    monthly_matrix = {
        "years": all_years,
        "months": [f"{m}月" for m in all_months],
        "matrix": matrix,
        "text": text,
    }

    # --- 年度统计：日收益按年分组（覆盖净值存在的每一年，含无收益的起点/残年）---
    yearly_map: OrderedDict = OrderedDict()
    for d in dates:
        yearly_map.setdefault(d.year, [])
    for d, dr in zip(daily_dates, daily_returns):
        yearly_map[d.year].append(dr)

    yearly = []
    for year in sorted(yearly_map.keys()):
        rets = yearly_map[year]
        # 月收益按月分组（从 daily_returns + dates）
        monthly_by_year: dict = {}
        for d, dr in zip(daily_dates, daily_returns):
            if d.year == year:
                monthly_by_year.setdefault(d.month, []).append(dr)
        monthly_rets = []
        for m in sorted(monthly_by_year.keys()):
            mr = 1.0
            for r in monthly_by_year[m]:
                mr *= (1 + r)
            monthly_rets.append(mr - 1.0)
        # 年度累计收益（复利）
        annual = 1.0
        for r in rets:
            annual *= (1 + r)
        annual_return = annual - 1.0 if rets else None
        yearly.append({
            "year": year,
            "daily_returns": rets,
            "monthly_returns": monthly_rets,
            "annual_return": annual_return,
        })

    return {"monthly_matrix": monthly_matrix, "yearly": yearly}


# ---------------------------------------------------------------------------
# 查询（路由层调，返回纯 dict；不存在返回 None / False 由路由转 err(404)）
# ---------------------------------------------------------------------------
def _index_enhancement_run_map(db: Session, record_ids: list) -> dict:
    """回测记录 ID → 关联指增运行 ID（指增编排的卫星腿，供跳转相对收益视图）。"""
    if not record_ids:
        return {}
    from core.models.index_enhancement import IndexEnhancementRun
    rows = (db.query(IndexEnhancementRun.id, IndexEnhancementRun.satellite_record_id)
            .filter(IndexEnhancementRun.satellite_record_id.in_(record_ids))
            .all())
    return {sat: run_id for run_id, sat in rows if sat is not None}


def list_records(db: Session) -> list:
    """列出全部回测记录（按创建时间倒序），序列化为 dict 列表。
    C8：过滤 walk-forward 窗口子回测（walk_forward_run_id 非空），
    P2b：过滤参数微扰子回测（param_perturb_run_id 非空），
    子记录仅在各自 run 详情内可见；普通回测（NULL）行为不变。"""
    recs = (
        db.query(BacktestRecord)
        .filter(BacktestRecord.walk_forward_run_id.is_(None))
        .filter(BacktestRecord.param_perturb_run_id.is_(None))
        .order_by(BacktestRecord.created_at.desc())
        .all()
    )
    idx_map = _index_enhancement_run_map(db, [r.id for r in recs])
    out = []
    for r in recs:
        item = _serialize_record(r)
        item["index_enhancement_run_id"] = idx_map.get(r.id)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# K2 多记录横向对比：曲线叠加 + 指标表 + 参数 diff + 成交 diff
# 只读既有 trades/snapshots/evaluations，不新增落库字段。
# ---------------------------------------------------------------------------
_COMPARE_METRICS = [
    ("total_return", "总收益"), ("annual_return", "年化收益"),
    ("max_drawdown", "最大回撤"), ("volatility", "年化波动率"),
    ("sharpe_ratio", "夏普比率"), ("calmar_ratio", "卡玛比率"),
    ("win_rate", "胜率"), ("profit_factor", "盈亏比"),
    ("total_trades", "成交笔数"), ("benchmark_return", "基准收益"),
    ("excess_annual_return", "年化超额"), ("annual_turnover", "年化换手（双边）"),
    ("total_cost_ratio", "交易成本/日均总资产"),
]

_COMPARE_MAX_RECORDS = 10
_COMPARE_MAX_STOCK_ROWS = 50


def _compare_scalar_params(raw: Optional[str]) -> dict:
    """params_snapshot → 标量键值（dict/list 值跳过，供成本与单笔仓位等只读取标量的场景）。"""
    try:
        params = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(params, dict):
        return {}
    return {
        k: v for k, v in params.items()
        if v is None or isinstance(v, (str, int, float, bool))
    }


def _flatten_param_value(prefix: str, value, out: dict) -> None:
    """把嵌套参数展开成 path→值：dict 用 ``.`` 递归，dict 列表（strategies）
    用 ``[id=N]`` 分组；标量/标量列表保持原值，diff 仍按完整值比较。"""
    if isinstance(value, dict):
        if not value:
            out[prefix] = value
            return
        for k, v in value.items():
            _flatten_param_value(f"{prefix}.{k}", v, out)
    elif isinstance(value, list):
        if value and all(isinstance(it, dict) for it in value):
            for idx, item in enumerate(value):
                label = item.get("id", idx)
                for k, v in item.items():
                    _flatten_param_value(f"{prefix}[{label}].{k}", v, out)
        else:
            out[prefix] = value
    else:
        out[prefix] = value


def _compare_params_flat(raw: Optional[str]) -> dict:
    """params_snapshot → 扁平参数（含嵌套 JSON/数组），避免只比标量漏掉关键差异。

    顶层字段沿用原键名，嵌套 dict 展开为 ``a.b``，策略数组展开为
    ``strategies[id=3].max_positions``；数组值整体保留，diff 按 JSON 全量比较。
    """
    try:
        params = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(params, dict):
        return {}
    out: dict = {}
    for k, v in params.items():
        _flatten_param_value(k, v, out)
    return out


def _compare_param_display(value):
    """对比表展示值：标量原样；数组截断到前 8 项并标注总数；空 dict 转 JSON。"""
    if isinstance(value, list):
        shown = ", ".join(str(x) for x in value[:8])
        if len(value) > 8:
            shown += f" …（共 {len(value)} 项）"
        return shown
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def _compare_trade_summary(trades: list) -> dict:
    """单记录成交概览：笔数 + 买卖金额 + 每股净买入额（成交 diff 的行值）。"""
    stocks: Dict[str, float] = {}
    buy_amount = 0.0
    sell_amount = 0.0
    buy_count = 0
    sell_count = 0
    for t in trades:
        amt = float(t.amount or 0)
        code = t.stock_code
        if t.trade_type == "SPLIT":
            # 送转零成本批次：不产生买卖金额，不参与买卖笔数对账。
            continue
        if t.trade_type == "BUY":
            buy_count += 1
            buy_amount += amt
            stocks[code] = stocks.get(code, 0.0) + amt
        else:
            sell_count += 1
            sell_amount += amt
            stocks[code] = stocks.get(code, 0.0) - amt
    return {
        "trades_count": len(trades),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "buy_amount": round(buy_amount, 2),
        "sell_amount": round(sell_amount, 2),
        "stocks": {k: round(v, 2) for k, v in stocks.items()},
    }


def compare_records(
    db: Session, record_ids: List[int],
) -> Tuple[Optional[dict], Optional[str]]:
    """K2：N 条回测记录横向对比。

    返回 (payload, error)。error 非空时由路由层转 400/404。
    曲线做首日归一（index_value = total_value / 首日净值），不同初始资金的记录
    可直接叠加；指标/参数/成交 diff 仅做同源只读汇总，不改变任何落库数据。
    """
    ids = list(dict.fromkeys(int(i) for i in (record_ids or [])))
    if len(ids) < 2:
        return None, "请至少选择 2 条回测记录进行对比"
    if len(ids) > _COMPARE_MAX_RECORDS:
        return None, f"一次最多对比 {_COMPARE_MAX_RECORDS} 条记录"
    recs = {
        r.id: r for r in db.query(BacktestRecord).filter(BacktestRecord.id.in_(ids)).all()
    }
    missing = [i for i in ids if i not in recs]
    if missing:
        return None, "回测记录不存在：" + ", ".join(f"#{i}" for i in missing)

    items: list = []
    warnings: list = []
    for rid in ids:
        rec = recs[rid]
        if rec.status != "completed":
            warnings.append(f"记录 #{rid} 状态为 {rec.status}，曲线与指标可能为空")
        stale, stale_reason = _caliber_stale(rec)
        if stale:
            warnings.append(
                f"记录 #{rid} 口径已过期（{stale_reason}），不可与其他记录直接比较")
        snaps = (
            db.query(BacktestDailySnapshot)
            .filter_by(backtest_record_id=rid, target_type="portfolio")
            .order_by(BacktestDailySnapshot.snap_date)
            .all()
        )
        trades = (
            db.query(BacktestTrade)
            .filter_by(backtest_record_id=rid)
            .order_by(BacktestTrade.bar_time)
            .all()
        )
        ev = (
            db.query(BacktestEvaluation)
            .filter_by(backtest_record_id=rid, target_type="portfolio")
            .first()
        )
        ev_dict = _serialize_evaluation(ev) if ev is not None else {}
        base = next(
            (float(s.total_value) for s in snaps
             if s.total_value is not None and float(s.total_value) > 0),
            None,
        )
        curve = []
        for s in snaps:
            tv = _f(s.total_value)
            curve.append({
                "date": s.snap_date.isoformat() if s.snap_date else None,
                "total_value": tv,
                "cumulative_return": _f(s.cumulative_return),
                "index_value": (tv / base) if (tv is not None and base) else None,
            })
        if not curve:
            warnings.append(f"记录 #{rid} 没有组合日快照，归一净值曲线为空")
        items.append({
            "record": _serialize_record(rec),
            "metrics": {k: ev_dict.get(k) for k, _ in _COMPARE_METRICS},
            "curve": curve,
            "params": _compare_params_flat(rec.params_snapshot),
            "trade_summary": _compare_trade_summary(trades),
        })

    # 指标表（列顺序 = 请求顺序）
    metric_rows = []
    for key, label in _COMPARE_METRICS:
        values = [it["metrics"].get(key) for it in items]
        present = [v for v in values if v is not None]
        metric_rows.append({
            "key": key, "label": label, "values": values,
            "differs": len({round(v, 6) for v in present}) > 1 if present else False,
        })

    # 参数 diff：并集键（含嵌套 JSON/数组展开），值不齐/不等均标 differs
    param_keys = sorted({k for it in items for k in it["params"]})
    param_rows = []
    for k in param_keys:
        raw_values = [it["params"].get(k) for it in items]
        param_rows.append({
            "key": k, "values": [_compare_param_display(v) for v in raw_values],
            "differs": len({json.dumps(v, ensure_ascii=False, sort_keys=True)
                             for v in raw_values}) > 1,
        })

    # 成交 diff：每股净买入额（买 +、卖 −），按绝对值降序取前 N 只
    all_codes = sorted({
        code for it in items for code in it["trade_summary"]["stocks"]
    })
    stock_rows = []
    for code in all_codes:
        values = [it["trade_summary"]["stocks"].get(code, 0.0) for it in items]
        if not any(abs(v) > 0 for v in values):
            continue
        stock_rows.append({"stock_code": code, "values": values,
                           "differs": len({round(v, 2) for v in values}) > 1})
    stock_rows.sort(key=lambda r: max(abs(v) for v in r["values"]), reverse=True)

    return {
        "records": items,
        "metric_rows": metric_rows,
        "param_rows": param_rows,
        "stock_rows": stock_rows[:_COMPARE_MAX_STOCK_ROWS],
        "stock_rows_truncated": len(stock_rows) > _COMPARE_MAX_STOCK_ROWS,
        "trade_totals": [
            {k: v for k, v in it["trade_summary"].items() if k != "stocks"}
            for it in items
        ],
        "warnings": warnings,
    }, None


def _refresh_oos_from_latest_wf(db: Session, record: dict) -> None:
    """详情读取时用最新一次「已完成」的 walk-forward 覆盖冻结的样本外引用。

    validation_json 在回测完成瞬间冻结，此时尚无 WF 的记录永远停在"未执行"，
    即使之后补跑了 WF。详情页需要反映当前事实：按组合取最新 completed run；
    该组合从未跑过 WF 时保留原值（None → 前端展示"未执行"）。
    """
    ps_id = record.get("portfolio_strategy_id")
    if ps_id is None:
        return
    wf = (
        db.query(WalkForwardRun)
        .filter(
            WalkForwardRun.portfolio_strategy_id == ps_id,
            WalkForwardRun.status == "completed",
        )
        .order_by(WalkForwardRun.id.desc())
        .first()
    )
    if wf is None:
        return
    summary = json.loads(wf.summary_json or "{}")
    validation = record.get("validation")
    if validation is None:
        validation = {"capacity": [], "crisis": [], "oos": None}
        record["validation"] = validation
    validation["oos"] = {
        "run_id": wf.id,
        "name": wf.name,
        "completed_at": wf.completed_at.isoformat() if wf.completed_at else None,
        "windows_passed": summary.get("windows_passed"),
        "overall_pass": summary.get("overall_pass"),
    }


# ---------------------------------------------------------------------------
# K5 成本与单笔仓位（详情序列化时按 trades + snapshots 现算，不新增 DB 列）
# ---------------------------------------------------------------------------
_COST_CAPACITY_LARGE_PCT = 0.02   # 单笔成交额 ≥ 当日总资产 2%：单笔仓位集中度「中」
_COST_CAPACITY_HIGH_PCT = 0.05    # 单笔最大 ≥ 5% 净值：单笔仓位集中度「高」


def _implied_close_prices(snaps: list) -> Dict[str, list]:
    """从每日快照 positions_json 反推收盘价：market_value / quantity。

    回测未落库行情，这是唯一可复现的「当日价格」来源；用于估算成交价相对
    收盘价的实现偏差（含滑点/择时/冲击，口径见下方注释）。
    """
    out: Dict[str, list] = {}
    for s in snaps:
        if not s.positions_json or s.snap_date is None:
            continue
        try:
            rows = json.loads(s.positions_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(rows, list):
            continue
        for p in rows:
            if not isinstance(p, dict):
                continue
            try:
                qty = float(p.get("quantity") or 0)
                mv = float(p.get("market_value") or 0)
            except (TypeError, ValueError):
                continue
            code = p.get("stock_code")
            if code and qty > 0 and mv > 0:
                out.setdefault(code, []).append((s.snap_date, mv / qty))
    return out


def build_cost_capacity(
    snaps: list, trades: list, params: Optional[dict] = None,
    decisions: Optional[list] = None,
) -> Optional[dict]:
    """K5 成本与单笔仓位分析：显性成本拖累 / 相对收盘偏离 / 单笔仓位集中度。

    - 显性成本：佣金 + 印花税 + 过户费（成本拖累占比 = 成本 / 毛利，
      毛利 = 净收益 + 成本；毛利 ≤ 0 时占比无意义，返回 None）
    - 净收益基数：优先用 params.initial_capital（期末总资产 − 初始本金 +
      equity_cap distribute 累计出金），覆盖首日成交只有 1 条快照、以及
      distribute 出金把期末总资产压低两类失真；缺 initial_capital（旧记录）
      才回退「末条快照 − 首条快照」（要求 ≥2 条快照）。
      出金金额由决策事件（gate=equity_cap / action=distribute / actual_value
      = 出金前总资产）与当日快照总资产之差回推，不新增落库列。
    - 实现滑点/相对收盘偏离为**成交额加权**（每笔按成交额占匹配总额加权，
      大额成交影响更大），与成交假设审计里的逐笔等权滑点均值口径不同。
    - 实现滑点（新回测）：成交价 vs 写入 `backtest_trades.ref_price` 的
      「滑点前开盘价」（买卖同源），可与配置滑点直接相减。
    - 相对收盘偏离（历史兜底）：ref_price 全为 NULL 时回退「持仓快照隐含收盘价」
      （市值/数量，缺失时取最近快照）。买卖两侧参考日不同（买入=当日收盘；
      卖出当日已清仓→回退前一交易日收盘），负值只表示成交价低于参考价，
      **不是真实滑点**。该形态标记 comparable_to_configured=false。
    - 混合记录（部分有 ref_price）不混算：只用有参考价的样本，缺失笔数单列。
    - 单笔仓位集中度：仅统计单笔成交额占当日总资产比例的分位数/大额占比；
      不含成交量、盘口、参与率或冲击成本，不据此声称容量与冲击已评估。

    无 trades 且无 snapshots 时返回 None（前端/报告整块隐藏）。
    """
    if not snaps and not trades:
        return None
    # 送转（SPLIT）是零成本记账批次，不是真实成交：计入会让「成交笔数」比成交
    # 审计（只算 BUY/SELL）多出送转笔数、覆盖率被误算成 8385/8400。
    trades = [t for t in trades
              if str(getattr(t, "trade_type", "") or "").upper() in ("BUY", "SELL")]
    params = params or {}
    eq_by_date = {}
    for s in snaps:
        v = _f(s.total_value)
        if v is not None and s.snap_date is not None:
            eq_by_date[s.snap_date] = v
    eq_dates = sorted(eq_by_date)
    eq_values = [eq_by_date[d] for d in eq_dates]
    avg_equity = (sum(eq_values) / len(eq_values)) if eq_values else None

    commission = stamp_duty = transfer_fee = turnover = 0.0
    for t in trades:
        commission += float(t.commission or 0)
        stamp_duty += float(t.stamp_duty or 0)
        transfer_fee += float(t.transfer_fee or 0)
        turnover += abs(float(t.amount or 0))
    total_cost = commission + stamp_duty + transfer_fee

    # ---- 成本拖累占比：净收益 = 期末总资产 − 初始本金 + 累计出金 ----
    # 出金（equity_cap distribute）日终先扣现金再落快照：事件 actual_value=出金前
    # 总资产，当日快照 total_value=出金后总资产，二者之差即当日出金金额。
    try:
        initial_capital = (
            float(params["initial_capital"])
            if params.get("initial_capital") is not None else None)
    except (TypeError, ValueError):
        initial_capital = None
    total_withdraw = 0.0
    withdraw_events = 0
    for d in decisions or []:
        is_dict = isinstance(d, dict)
        gate = d.get("gate") if is_dict else getattr(d, "gate", None)
        action = d.get("action") if is_dict else getattr(d, "action", None)
        if str(gate or "") != "equity_cap" or str(action or "") != "distribute":
            continue
        bar_time = d.get("bar_time") if is_dict else getattr(d, "bar_time", None)
        actual = d.get("actual_value") if is_dict else getattr(d, "actual_value", None)
        day = (bar_time.date() if hasattr(bar_time, "date") else bar_time)
        if day is None or day not in eq_by_date or actual is None:
            continue
        try:
            withdraw = float(actual) - eq_by_date[day]
        except (TypeError, ValueError):
            continue
        if withdraw > 0:
            total_withdraw += withdraw
            withdraw_events += 1

    use_initial = (
        initial_capital is not None and initial_capital > 0 and bool(eq_values))
    if use_initial:
        net_profit = eq_values[-1] - initial_capital + total_withdraw
    else:
        net_profit = (
            eq_values[-1] - eq_values[0] if len(eq_values) >= 2 else None)
    gross_profit = (
        net_profit + total_cost if net_profit is not None else None)
    cost_drag_ratio = (
        total_cost / gross_profit
        if gross_profit is not None and gross_profit > 0 else None)

    # ---- 实现滑点（新回测，有 ref_price）/ 相对收盘偏离（历史兜底） ----
    # 新回测成交写入「滑点前开盘价」ref_price，买卖同源，可与配置滑点直接比较；
    # 历史记录该列为 NULL → 回退持仓快照隐含收盘价，标记不可比。
    # 混合记录不混算：只用有 ref_price 的样本，缺失笔数单列并给出覆盖率。
    implied = _implied_close_prices(snaps)

    def _ref_price_of(t) -> float:
        try:
            return float(getattr(t, "ref_price", None) or 0)
        except (TypeError, ValueError):
            return 0.0

    ref_available = sum(1 for t in trades if _ref_price_of(t) > 0)
    use_ref = ref_available > 0

    deviation_amount = 0.0      # 正 = 对己不利
    matched_amount = 0.0
    matched = 0
    ref_missing = 0
    for t in trades:
        price = float(t.price or 0)
        amt = abs(float(t.amount or 0))
        if price <= 0 or amt <= 0:
            continue
        if use_ref:
            ref_price = _ref_price_of(t)
            if ref_price <= 0:
                # 混合记录：无参考价的成交不参与加权，只计数（不混算）
                if t.trade_type in ("BUY", "SELL"):
                    ref_missing += 1
                continue
        else:
            series = implied.get(t.stock_code) or []
            if not series:
                continue
            trade_date = t.bar_time.date() if t.bar_time else None
            ref_date, ref_price = (
                min(series, key=lambda x: abs((x[0] - trade_date).days))
                if trade_date else series[-1])
        if ref_price <= 0:
            continue
        dev = (price - ref_price) / ref_price
        sign = 1.0 if t.trade_type == "BUY" else -1.0
        deviation_amount += sign * dev * amt
        matched_amount += amt
        matched += 1
    realized_bps = (
        deviation_amount / matched_amount * 10000 if matched_amount else None)
    try:
        configured_slippage = float(params["slippage"])
    except (KeyError, TypeError, ValueError):
        configured_slippage = None
    configured_bps = (
        configured_slippage * 10000 if configured_slippage is not None else None)
    excess_bps = (
        realized_bps - configured_bps
        if realized_bps is not None and configured_bps is not None else None)
    excess_cost_amount = (
        deviation_amount - (configured_bps / 10000) * matched_amount
        if excess_bps is not None else None)

    # ---- 容量 ----
    max_amount = 0.0
    max_amount_pct = None   # 最大成交额那一笔自己的占比（与「占比峰值」常不是同一笔）
    max_pct = None
    pct_sum = 0.0
    pct_n = 0
    large_amount = 0.0
    large_count = 0
    for t in trades:
        amt = abs(float(t.amount or 0))
        trade_date = t.bar_time.date() if t.bar_time else None
        equity = eq_by_date.get(trade_date) if trade_date else None
        if equity is None:
            equity = avg_equity
        pct = (amt / equity) if equity and equity > 0 else None
        if amt > max_amount:
            max_amount = amt
            max_amount_pct = pct
        elif amt == max_amount and max_amount_pct is None:
            max_amount_pct = pct
        if pct is None:
            continue
        pct_sum += pct
        pct_n += 1
        max_pct = pct if max_pct is None else max(max_pct, pct)
        if pct >= _COST_CAPACITY_LARGE_PCT:
            large_count += 1
            large_amount += amt
    pressure_level = (
        "高" if (max_pct or 0) >= _COST_CAPACITY_HIGH_PCT
        else "中" if (max_pct or 0) >= _COST_CAPACITY_LARGE_PCT
        else "低")

    def _r(x, n=2):
        return None if x is None else round(x, n)

    return {
        "explicit": {
            "total_cost": _r(total_cost),
            "commission": _r(commission),
            "stamp_duty": _r(stamp_duty),
            "transfer_fee": _r(transfer_fee),
            "turnover": _r(turnover),
            "cost_bps": _r(total_cost / turnover * 10000 if turnover else None),
            "avg_equity": _r(avg_equity),
            "cost_to_avg_equity": _r(
                total_cost / avg_equity if avg_equity else None, 6),
            "initial_capital": _r(initial_capital),
            "total_withdraw": _r(total_withdraw),
            "withdraw_events": withdraw_events,
            "net_profit_basis": (
                "initial_capital" if use_initial else "first_snapshot"),
            "net_profit": _r(net_profit),
            "gross_profit": _r(gross_profit),
            "cost_drag_ratio": _r(cost_drag_ratio, 4),
        },
        "slippage": {
            "source": "ref_price" if use_ref else "implied_close",
            "comparable_to_configured": use_ref,
            # 成本栏滑点口径：按成交额加权（与成交假设审计的逐笔等权均值不同）。
            "weighting": "amount_weighted",
            "configured_bps": _r(configured_bps),
            # 有 ref_price = 实现滑点（真滑点）；无 = 相对收盘偏离
            "realized_slippage_bps": _r(realized_bps) if use_ref else None,
            "realized_deviation_bps": _r(realized_bps),
            "excess_bps": _r(excess_bps),
            "excess_cost_amount": _r(excess_cost_amount),
            "matched_trades": matched,
            "trades_count": len(trades),
            # 覆盖率：混合记录里无 ref_price 的成交不参与加权（不混算）
            "coverage_ratio": (
                _r(matched / len(trades), 4) if trades else None),
            "ref_price_missing": ref_missing,
            "matched_amount": _r(matched_amount),
        },
        "capacity": {
            "trades_count": len(trades),
            "max_trade_amount": _r(max_amount),
            "max_trade_pct_equity": _r(max_pct, 4),
            # 最大成交额那一笔的占比：与「占比峰值」通常不是同一笔（峰值多发生在
            # 早期低净值阶段），单列避免把两个数读成同一笔。
            "max_amount_trade_pct_equity": _r(max_amount_pct, 4),
            "avg_trade_pct_equity": _r(pct_sum / pct_n if pct_n else None, 4),
            "large_trade_threshold_pct": _COST_CAPACITY_LARGE_PCT,
            "large_trade_count": large_count,
            "large_trade_amount_ratio": _r(
                large_amount / turnover if turnover else None, 4),
            "pressure_level": pressure_level,
        },
    }


def _capital_metric_row(snaps: list, values: List[float], initial_capital=None) -> dict:
    """统一走 Evaluator；全期传初始权益，区间窗口由其首个净值自行起算。"""
    if len(values) < 2:
        return {}
    ev = Evaluator().evaluate([
        {"snap_date": s.snap_date, "total_value": v, "market_value": 0}
        for s, v in zip(snaps, values)
    ], initial_capital=initial_capital)
    days = max((snaps[-1].snap_date - snaps[0].snap_date).days, 1)
    years = max(days / 365.25, 1 / 365.25)
    absolute_base = float(initial_capital) if initial_capital is not None else values[0]
    absolute_pnl = values[-1] - absolute_base
    return {
        "total_return": _f(ev.get("total_return")),
        "annual_return": _f(ev.get("annual_return")),
        "max_drawdown": _f(ev.get("max_drawdown")),
        "volatility": _f(ev.get("volatility")),
        "sharpe_ratio": _f(ev.get("sharpe_ratio")),
        "calmar_ratio": _f(ev.get("calmar_ratio")),
        "absolute_pnl": round(absolute_pnl, 2),
        "annual_absolute_pnl": round(absolute_pnl / years, 2),
    }


def _fixed_capital_drawdown(values: List[float], capacity: float) -> Optional[float]:
    """固定本金风险口径：权益峰谷绝对差始终除以固定容量 C。"""
    if not values or capacity <= 0:
        return None
    peak = values[0]
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        worst = max(worst, (peak - value) / capacity)
    return worst


def _fixed_capital_metric_row(snaps: list, nav: List[float], capacity: float,
                              seg_start: Optional[int]) -> dict:
    """封顶生效后的固定本金指标，不将改造净值误交给 CAGR 评估器。"""
    if seg_start is None:
        return {key: None for key in (
            "total_return", "annual_return", "max_drawdown", "volatility",
            "sharpe_ratio", "calmar_ratio", "absolute_pnl", "annual_absolute_pnl")}
    nav_ref = nav[seg_start]
    values = [capacity + (value - nav_ref) for value in nav[seg_start:]]
    returns = [(nav[i] - nav[i - 1]) / capacity
               for i in range(seg_start + 1, len(nav))]
    days = max((snaps[-1].snap_date - snaps[seg_start].snap_date).days, 1)
    years = max(days / 365.25, 1 / 365.25)
    total_return = (values[-1] - capacity) / capacity
    # 固定本金不复利，不能用 CAGR；按实际日历跨度做简单年化。
    annual_return = total_return / years
    volatility = None
    if len(returns) >= 2:
        mean = sum(returns) / len(returns)
        volatility = math.sqrt(
            sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
        ) * math.sqrt(252)
    max_drawdown = _fixed_capital_drawdown(values, capacity)
    absolute_pnl = values[-1] - capacity
    return {
        "total_return": round(total_return, 6),
        "annual_return": round(annual_return, 6) if annual_return is not None else None,
        "max_drawdown": round(max_drawdown, 6) if max_drawdown is not None else None,
        "volatility": round(volatility, 6) if volatility is not None else None,
        "sharpe_ratio": (round((annual_return - RISK_FREE_RATE) / volatility, 4)
                         if volatility and volatility > 0 else None),
        "calmar_ratio": (round(annual_return / max_drawdown, 4)
                         if annual_return is not None and max_drawdown else None),
        "absolute_pnl": round(absolute_pnl, 2),
        "annual_absolute_pnl": round(absolute_pnl / years, 2),
    }


def _max_drawdown_of(values: List[float]) -> Optional[float]:
    if not values:
        return None
    peak = values[0]
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, (peak - value) / peak)
    return worst


def _rebuild_daily_holdings(snaps: list, trades: list) -> List[int]:
    """按成交数量重建每日持仓代码数（旧记录没有 positions_json 的只读近似）。

    只用于「持仓数 vs 上限」展示，不参与任何回测/成交决策。送转不改变代码是否
    仍持有；极端的公司行为数量缺口由 ``source`` 字段显式标注，避免冒充实盘持仓。
    """
    by_day: Dict[date, list] = {}
    for t in trades or []:
        if t.bar_time is not None:
            by_day.setdefault(t.bar_time.date(), []).append(t)
    quantities: Dict[str, float] = {}
    result = []
    for snap in snaps:
        day = snap.snap_date
        for t in by_day.get(day, []):
            qty = float(t.quantity or 0)
            # 送转批次是「加股」而不是卖出，否则持仓数会被抹掉。
            if t.trade_type == "SPLIT":
                quantities[t.stock_code] = quantities.get(t.stock_code, 0.0) + qty
                continue
            sign = 1.0 if t.trade_type == "BUY" else -1.0
            quantities[t.stock_code] = quantities.get(t.stock_code, 0.0) + sign * qty
            if abs(quantities[t.stock_code]) < 1e-8:
                quantities.pop(t.stock_code, None)
        result.append(sum(1 for qty in quantities.values() if qty > 1e-8))
    return result


def _wan_text(value) -> str:
    """容量文案用的 万元 缩写（保持两位小数，不引入千分位以避免与前端格式冲突）。"""
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        return "—"
    if abs(amount) >= 1e8:
        return "%.2f 亿" % (amount / 1e8)
    return "%.2f 万" % (amount / 1e4)


def _capacity_note(max_holdings: int, portfolio_max_holdings: int,
                   per_order_cap: float, capacity: float,
                   strategy_capacity: Optional[float],
                   portfolio_bound: float, strategy_slots: list) -> str:
    """把容量公式写成一句人话，避免多策略时「N 只 × 单仓 X」误导。"""
    if strategy_capacity is not None and len(strategy_slots) > 1:
        parts = " + ".join("%d 仓 × %s" % (positions, _wan_text(cap))
                           for positions, cap in strategy_slots)
        return ("策略级可部署 %s（%s），组合名额上界 %d 只 × %s = %s，取严 = %s"
                % (_wan_text(strategy_capacity), parts, portfolio_max_holdings,
                   _wan_text(max(cap for _, cap in strategy_slots)),
                   _wan_text(portfolio_bound), _wan_text(capacity)))
    if strategy_slots:
        positions, cap = strategy_slots[0]
        return ("有效名额 %d（组合上限 %d 只与策略 %d 仓取严）× 单仓 %s = %s"
                % (max_holdings, portfolio_max_holdings, positions,
                   _wan_text(cap), _wan_text(capacity)))
    return ("有效名额 %d（组合上限 %d 只）× 最小单仓 %s = %s；策略未配置仓位上限时"
            "按最保守口径估算"
            % (max_holdings, portfolio_max_holdings, _wan_text(per_order_cap),
               _wan_text(capacity)))


def build_capital_caliber(snaps: list, trades: list, params_snapshot) -> Optional[dict]:
    """P1：净值口径 vs 固定实盘容量口径（只读分析，不改回测结果）。

    有效名额取组合 max_holdings 与策略 max_positions 合计的严格上限；容量 C =
    min(Σ 策略仓位上限×该策略单仓上限, 组合名额上限×最大单仓)，多策略不再用
    最小单仓一刀切。净值首次达到 C 的日记为 seg_start：此前不计算固定本金收益；
    此后 E=C+(NAV-NAV_ref)，日收益=日盈亏/C，年化=区间收益×365.25/日历天数
    （固定本金不复利），波动率=日收益样本标准差×√252，回撤=权益峰谷差/C。
    夏普与净值口径同样扣除 2% 无风险利率。单仓上限固定是刻意的实盘约束。

    两个口径必须同区间才可比：``nav`` 指 seg_start 起的净值口径（与容量口径同
    窗口），``nav_full`` 保留全期记账口径。混用会把「稀释」说小。
    """
    if len(snaps or []) < 2:
        return None
    try:
        params = (json.loads(params_snapshot)
                  if isinstance(params_snapshot, str) else (params_snapshot or {}))
    except (TypeError, ValueError):
        params = {}
    portfolio_max_holdings = int(params.get("max_holdings") or 0)
    strategy_rows = params.get("strategies") or []
    caps = []
    position_limits = []
    strategy_slots = []          # [(max_positions, max_order_amount)] 两者均 >0 才计入
    for row in strategy_rows:
        try:
            cap = float(row.get("max_order_amount") or 0)
            positions = int(row.get("max_positions") or 0)
        except (TypeError, ValueError, AttributeError):
            cap, positions = 0.0, 0
        if cap > 0:
            caps.append(cap)
            if positions > 0:
                strategy_slots.append((positions, cap))
        position_limits.append(positions)
    if portfolio_max_holdings <= 0 or not caps:
        return None
    max_holdings = portfolio_max_holdings
    if position_limits and all(value > 0 for value in position_limits):
        max_holdings = min(max_holdings, sum(position_limits))
    per_order_cap = min(caps)
    # 容量口径：策略级可部署资金 Σ(仓位上限 × 该策略单仓上限)，再与组合名额上界
    # (组合持仓上限 × 最大单仓) 取严。旧实现用「有效名额 × 最小单仓」：单策略时
    # 与 Σ 等价，多策略（A 10仓×60万 + B 10仓×30万）会少算 33%，年化被虚高。
    strategy_capacity = (sum(positions * cap for positions, cap in strategy_slots)
                         or None)
    portfolio_bound = float(portfolio_max_holdings * max(caps))
    if strategy_capacity is not None:
        capacity = float(min(strategy_capacity, portfolio_bound))
        capacity_rule = ("min(Σ strategy.max_positions×max_order_amount, "
                         "portfolio.max_holdings×max(max_order_amount))")
    else:
        # 无 max_positions 配置时无法做策略级加总，退回旧口径（偏保守）
        capacity = float(max_holdings * per_order_cap)
        capacity_rule = "effective_max_holdings × min(strategy.max_order_amount)"
    if capacity <= 0:
        return None

    snaps = sorted(snaps, key=lambda s: s.snap_date)
    nav = [float(s.total_value or 0) for s in snaps]
    seg_start = next((i for i, value in enumerate(nav) if value >= capacity), None)
    capacity_nav = list(nav)
    if seg_start is not None:
        nav_ref = nav[seg_start]
        capacity_nav[seg_start:] = [capacity + (v - nav_ref) for v in nav[seg_start:]]

    holdings = _rebuild_daily_holdings(snaps, trades)
    series = []
    for i, snap in enumerate(snaps):
        mv = float(snap.market_value or 0)
        series.append({
            "date": snap.snap_date.isoformat(),
            "nav": round(nav[i], 2),
            "capacity_nav": round(capacity_nav[i], 2),
            "nav_utilization": round(mv / nav[i], 6) if nav[i] > 0 else None,
            "capacity_utilization": round(mv / capacity, 6),
            "capacity_return": (
                round((capacity_nav[i] - capacity) / capacity, 6)
                if seg_start is not None and i >= seg_start else None),
            "holdings": holdings[i],
        })

    yearly = []
    years = sorted({s.snap_date.year for s in snaps})
    initial_capital = float(params.get("initial_capital") or 0)
    for year in years:
        indices = [i for i, s in enumerate(snaps) if s.snap_date.year == year]
        if not indices:
            continue
        first, last = indices[0], indices[-1]
        prev = max(0, first - 1)
        # 首年若首快照就是全期第一个点，收益基数必须用初始本金：快照是「日末」，
        # 用 nav[0] 起算会吞掉首日盈亏，与全期/累计收益（基准=初始本金）不一致。
        if first == 0 and initial_capital > 0:
            nav_base = initial_capital
            nav_window = [initial_capital] + nav[0:last + 1]
        else:
            nav_base = nav[prev]
            nav_window = nav[prev:last + 1]
        cap_active = seg_start is not None and last >= seg_start
        cap_prev = max(first - 1, seg_start) if cap_active else prev
        cap_window = capacity_nav[cap_prev:last + 1]
        cap_pnl = (capacity_nav[last] - capacity_nav[cap_prev]
                   if cap_active else None)
        # 容量利用率只在封顶生效后有意义：封顶前资金随净值缩放，除以固定容量
        # 会得到一个「0.7%」的伪低值，容易被读成「利用率极低」。
        active_indices = [i for i in indices
                          if seg_start is not None and i >= seg_start]
        yearly.append({
            "year": year,
            "trading_days": len(indices),
            "nav_return": (nav[last] / nav_base - 1) if nav_base > 0 else None,
            "capacity_return": cap_pnl / capacity if cap_pnl is not None else None,
            "nav_max_drawdown": _max_drawdown_of(nav_window),
            "capacity_max_drawdown": (
                _fixed_capital_drawdown(cap_window, capacity) if cap_active else None),
            "capacity_pnl": round(cap_pnl, 2) if cap_pnl is not None else None,
            "avg_capacity_utilization": (
                sum(series[i]["capacity_utilization"] for i in active_indices)
                / len(active_indices) if active_indices else None),
            "avg_holdings": sum(holdings[i] for i in indices) / len(indices),
            "capacity_partial": bool(cap_active and first < seg_start),
        })

    seg_snaps = snaps[seg_start:] if seg_start is not None else snaps
    seg_nav = nav[seg_start:] if seg_start is not None else nav
    return _json_safe({
        "version": "capital_caliber_v3",
        "max_holdings": max_holdings,
        "portfolio_max_holdings": portfolio_max_holdings,
        "per_order_cap": per_order_cap,
        "strategy_capacity": strategy_capacity,
        "portfolio_bound": portfolio_bound,
        "capacity": capacity,
        "capacity_rule": capacity_rule,
        "capacity_note": _capacity_note(
            max_holdings, portfolio_max_holdings, per_order_cap, capacity,
            strategy_capacity, portfolio_bound, strategy_slots),
        "annualization_days": 365.25,
        "return_method": "total_pnl_over_fixed_capacity_annualized_by_calendar_span",
        "drawdown_method": "peak_to_trough_over_fixed_capacity",
        "seg_start": snaps[seg_start].snap_date.isoformat() if seg_start is not None else None,
        "capacity_active": seg_start is not None,
        "holdings_source": "rebuilt_from_trades",
        # 同区间（seg_start 起）净值口径：与容量列可比
        "nav": _capital_metric_row(seg_snaps, seg_nav),
        "nav_scope": "since_seg_start" if seg_start is not None else "full_period",
        # 全期记账口径：仍保留，供报告头与「稀释」对照
        "nav_full": _capital_metric_row(snaps, nav, params.get("initial_capital")),
        "capacity_metrics": _fixed_capital_metric_row(
            snaps, nav, capacity, seg_start),
        "yearly": yearly,
        "series": series,
    })


def _trade_number(trade, key) -> float:
    value = _event_field(trade, key)
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _realized_contributions(trades: list, start: date, end: date) -> dict:
    """区间内卖出成交的 FIFO 已实现盈亏，按股票/策略归因。

    不是个股浮动盈亏归因：历史快照没有逐日持仓价格，不能把现金流当贡献。
    """
    lots: Dict[str, List[List[float]]] = {}
    by_stock: Dict[str, dict] = {}
    by_strategy: Dict[int, dict] = {}
    total_sells = 0

    def bucket(table, key):
        return table.setdefault(key, {"realized_pnl": 0.0, "turnover": 0.0,
                                      "buy_count": 0, "sell_count": 0})
    ordered = sorted(trades or [], key=lambda t: (_event_field(t, "bar_time")
                                                or datetime.min))
    for t in ordered:
        trade_day = _event_field(t, "bar_time")
        trade_day = trade_day.date() if isinstance(trade_day, datetime) else trade_day
        code = _event_field(t, "stock_code")
        kind = str(getattr(_event_field(t, "trade_type"), "value",
                           _event_field(t, "trade_type"))).upper()
        qty = max(0.0, _trade_number(t, "quantity"))
        amount = abs(_trade_number(t, "amount"))
        fees = (_trade_number(t, "commission") + _trade_number(t, "stamp_duty")
                + _trade_number(t, "transfer_fee"))
        in_window = trade_day is not None and start <= trade_day <= end
        strategy_id = _event_field(t, "strategy_id")
        if kind == "BUY":
            if qty > 0:
                lots.setdefault(code, []).append([qty, (amount + fees) / qty])
            if in_window:
                for table, key in ((by_stock, code), (by_strategy, strategy_id)):
                    row = bucket(table, key)
                    row["buy_count"] += 1
                    row["turnover"] += amount
            continue
        if kind == "SPLIT":
            # 送转零成本批次：单位成本 0，卖出时这部分收入全额计入已实现盈亏
            # （与「成本按摊薄后均价、股数按调整后」一套口径一致）。
            if qty > 0:
                lots.setdefault(code, []).append([qty, 0.0])
            continue
        if kind != "SELL" or qty <= 0:
            continue
        remaining = qty
        realized = 0.0
        matched_qty = 0.0
        code_lots = lots.setdefault(code, [])
        while remaining > 1e-8 and code_lots:
            lot = code_lots[0]
            take = min(remaining, lot[0])
            # 卖出净收入按本次实际卖出占比分摊；成本按 FIFO 单位成本
            realized += (amount - fees) * (take / qty) - take * lot[1]
            matched_qty += take
            lot[0] -= take
            remaining -= take
            if lot[0] <= 1e-8:
                code_lots.pop(0)
        if in_window:
            total_sells += 1
            for table, key in ((by_stock, code), (by_strategy, strategy_id)):
                row = bucket(table, key)
                row["sell_count"] += 1
                row["turnover"] += amount
                if matched_qty > 0:
                    row["realized_pnl"] += realized
    def rows(table):
        return [
            {"key": key, **{k: round(v, 4) if isinstance(v, float) else v
                           for k, v in row.items()}}
            for key, row in sorted(table.items(),
                                   key=lambda item: item[1]["realized_pnl"])
            if row["buy_count"] or row["sell_count"]
        ]
    return {"by_stock": rows(by_stock)[:10], "by_strategy": rows(by_strategy)[:10],
            "sell_count": total_sells}


def build_drawdown_episodes(snaps: list, trades: list, limit: int = 5) -> list:
    """P4：完整峰谷回撤段 + 成交 FIFO 实现盈亏归因（只读）。"""
    snaps = sorted(snaps or [], key=lambda s: s.snap_date)
    if len(snaps) < 2:
        return []
    values = [float(s.total_value or 0) for s in snaps]
    episodes = []
    peak_idx = 0
    active = None
    for i, value in enumerate(values[1:], start=1):
        if value >= values[peak_idx]:
            if active is not None:
                active["recovery_index"] = i
                episodes.append(active)
                active = None
            peak_idx = i
            continue
        if active is None:
            active = {"peak_index": peak_idx, "trough_index": i,
                      "recovery_index": None}
        elif value < values[active["trough_index"]]:
            active["trough_index"] = i
    if active is not None:
        episodes.append(active)

    # 第一遍：只算深度/日期等廉价字段，过滤无效段，按深度取前 limit 名。
    # 归因 _realized_contributions 要对全量成交排序 + FIFO 扫描，单段成本不低；
    # 长区间（十年级）会产生上百个候选段，逐段归因再丢弃是「查看」卡顿的主因。
    # 只对最终展示的前 limit 段计算归因，结果与逐段算完再截断完全一致。
    candidates = []
    for ep in episodes:
        p, t = ep["peak_index"], ep["trough_index"]
        peak_value, trough_value = values[p], values[t]
        if peak_value <= 0 or trough_value >= peak_value:
            continue
        candidates.append({
            "peak_index": p, "trough_index": t,
            "recovery_index": ep["recovery_index"],
            "peak_value": peak_value, "trough_value": trough_value,
            "depth": (peak_value - trough_value) / peak_value,
        })
    candidates.sort(key=lambda x: x["depth"], reverse=True)

    result = []
    for c in candidates[:limit]:
        p, t = c["peak_index"], c["trough_index"]
        peak_value, trough_value = c["peak_value"], c["trough_value"]
        peak_day, trough_day = snaps[p].snap_date, snaps[t].snap_date
        recovery_idx = c["recovery_index"]
        contrib = _realized_contributions(trades, peak_day, trough_day)
        # 用真实卖出笔数判定可解释性：by_stock 只保留前 10 名，求和会截断。
        sell_count = int(contrib.get("sell_count") or 0)
        # 区间内几乎没有卖出成交时（2~3 天的急跌回撤），FIFO 已实现盈亏解释不了
        # 净值下跌，显式标注「不适用」而不是给出 −26 元的伪贡献。
        explainable = sell_count > 0
        result.append({
            "peak_date": peak_day.isoformat(),
            "trough_date": trough_day.isoformat(),
            "recovery_date": (snaps[recovery_idx].snap_date.isoformat()
                              if recovery_idx is not None else None),
            "depth": c["depth"],
            "absolute_pnl": round(trough_value - peak_value, 2),
            "duration_days": (trough_day - peak_day).days,
            "recovery_days": ((snaps[recovery_idx].snap_date - trough_day).days
                              if recovery_idx is not None else None),
            "attribution_basis": "trade_fifo_realized_only",
            "attribution_applicable": explainable,
            "sell_count": sell_count,
            "contributors": contrib["by_stock"] if explainable else [],
            "strategy_contributors": contrib["by_strategy"] if explainable else [],
        })
    # candidates 已按深度降序，这里再排一次保持原语义（稳定排序不改变同深度的段序）
    result.sort(key=lambda x: x["depth"], reverse=True)
    return _json_safe(result)


def build_reconciliation(snaps: list, trades: list, params_snapshot,
                         evaluations: Optional[dict] = None,
                         strategy_snapshots: Optional[list] = None,
                         decisions: Optional[list] = None) -> dict:
    """P4：净值/收益/成交/现金勾稽自检；异常由前端标红。

    外部现金流（分红、equity_cap distribute、资金池）存在时，小额残差为“需复核”，
    超过 max(1 元, 初始本金百万分之一) 为“重点复核”；无法仅凭差额断言合法出金
    就是引擎错账。另做累计现金勾稽，避免逐日滚动基准吞掉同向小额漂移。

    ``decisions``（决策事件，可选）：现金分红不走成交明细、直接改账户现金，金额
    落在 ``corporate_action / cash_dividend`` 事件的 param_value 上（2026-12-08
    补齐）。传入后按日汇总并从期望现金里剔除，避免把分红永久算成错账。
    """
    snaps = sorted(snaps or [], key=lambda s: s.snap_date)
    try:
        params = (json.loads(params_snapshot)
                  if isinstance(params_snapshot, str) else (params_snapshot or {}))
    except (TypeError, ValueError):
        params = {}
    checks = []

    def add(key, label, max_error, tolerance, samples, note="", severity="error",
            result: Optional[bool] = None, tolerance_label: str = ""):
        passed = (None if not samples else max_error <= tolerance) if result is None else result
        checks.append({"key": key, "label": label, "passed": passed,
                       "max_error": max_error if samples else None,
                       "tolerance": tolerance, "tolerance_label": tolerance_label or None,
                       "samples": samples, "severity": severity, "note": note})

    identity_errors = [abs(float(s.total_value or 0) - float(s.cash or 0)
                           - float(s.market_value or 0)) for s in snaps]
    # total_value/cash/market_value 均落库为两位小数，三项舍入误差上界为 0.015。
    add("nav_identity", "净值 = 现金 + 持仓市值",
        max(identity_errors, default=0.0), 0.02, len(identity_errors))

    daily_errors = []
    cumulative_errors = []
    initial = float(params.get("initial_capital") or 0)
    # 与 _with_returns / Evaluator 一致：生产回测从初始权益起算，包含首日盈亏。
    # 老记录若仍按首个日末落库，重算/重新回测后才会切换到新口径。
    cumulative_base = initial
    for i, snap in enumerate(snaps):
        current = float(snap.total_value or 0)
        if i > 0 and _f(snap.daily_return) is not None:
            prev = float(snaps[i - 1].total_value or 0)
            if prev > 0:
                daily_errors.append(abs(float(snap.daily_return) - (current / prev - 1)))
        if cumulative_base > 0 and _f(snap.cumulative_return) is not None:
            cumulative_errors.append(abs(float(snap.cumulative_return) - (current / cumulative_base - 1)))
    add("daily_return", "日收益与相邻净值一致", max(daily_errors, default=0.0),
        1e-5, len(daily_errors))
    add("cumulative_return", "累计收益与初始本金一致",
        max(cumulative_errors, default=0.0), 1e-5, len(cumulative_errors))

    amount_errors = []
    amount_within_precision = []
    for t in trades or []:
        quantity = _trade_number(t, "quantity")
        expected = _trade_number(t, "price") * quantity
        error = abs(abs(_trade_number(t, "amount")) - expected)
        amount_errors.append(error)
        # price 落库为 Numeric(10,3)，amount 为 Numeric(15,2)：价格末位最多带来
        # 0.0005 × 数量，金额自身最多舍入 0.005；判定必须使用各笔自身阈值。
        tolerance = 0.005 + 0.0005 * quantity
        amount_within_precision.append(error <= tolerance)
    amount_failures = amount_within_precision.count(False)
    add("trade_amount", "成交额 = 成交价 × 数量", max(amount_errors, default=0.0),
        0.005, len(amount_errors),
        tolerance_label="逐笔：0.005 + 0.0005 × 数量",
        note=("最大误差列为逐笔绝对误差最大值，结果按各笔自身阈值判定"
              + (f"；超阈 {amount_failures} 笔" if amount_failures else "")),
        result=all(amount_within_precision) if amount_errors else None)

    cash_errors = []
    by_day: Dict[date, list] = {}
    for t in trades or []:
        if t.bar_time is not None:
            by_day.setdefault(t.bar_time.date(), []).append(t)
    # 公司行为现金流（2026-12-08）：分红现金直接进账户、不产生成交明细；逐笔金额
    # 落在 corporate_action/cash_dividend 事件上，按日汇总后并入期望现金。
    corporate_cash: Dict[date, float] = {}
    for d in decisions or []:
        if (d.get("gate") != "corporate_action"
                or d.get("action") != "apply"
                or d.get("param_name") != "cash_dividend"):
            continue
        raw_day = d.get("bar_time")
        try:
            day = date.fromisoformat(str(raw_day)[:10]) if raw_day else None
        except ValueError:
            day = None
        cash = _f(d.get("param_value"))
        if day is not None and cash:
            corporate_cash[day] = corporate_cash.get(day, 0.0) + float(cash)
    flow_by_day: Dict[date, float] = {}
    for day, day_trades in by_day.items():
        flow = 0.0
        for t in day_trades:
            kind = str(getattr(t.trade_type, "value", t.trade_type)).upper()
            amount = abs(_trade_number(t, "amount"))
            fees = (_trade_number(t, "commission") + _trade_number(t, "stamp_duty")
                    + _trade_number(t, "transfer_fee"))
            flow += (amount - fees) if kind == "SELL" else -(amount + fees)
        flow_by_day[day] = flow
    for i in range(1, len(snaps)):
        day = snaps[i].snap_date
        expected_cash = (float(snaps[i - 1].cash or 0) + flow_by_day.get(day, 0.0)
                         + corporate_cash.get(day, 0.0))
        cash_errors.append(abs(float(snaps[i].cash or 0) - expected_cash))
    if snaps and initial > 0:
        day = snaps[0].snap_date
        cash_errors.append(abs(
            float(snaps[0].cash or 0)
            - (initial + flow_by_day.get(day, 0.0) + corporate_cash.get(day, 0.0))))
    external_flows = bool((params.get("corporate_actions") or {}).get("enabled")) or \
        params.get("equity_cap_mode") == "distribute" or bool(params.get("capital_pool"))
    # 外部现金流可能未逐笔落库：小额残差为“需复核”，大额为“重点复核”。
    # 合法出金与错账仅凭净值差无法区分，不能直接把大额外部现金流判为 error。
    cash_review_threshold = max(1.0, initial * 1e-6)

    def cash_severity(error: float) -> str:
        if not external_flows:
            return "error"
        return "info" if error <= cash_review_threshold else "warning"

    _ca_total = sum(corporate_cash.values())
    _ca_note = (
        ("；已按 corporate_action 事件逐笔抵扣现金分红 %s 元（%d 天）"
         % (f"{_ca_total:,.2f}", len(corporate_cash)))
        if corporate_cash else "")
    cash_max_error = max(cash_errors, default=0.0)
    add("cash_flow", "现金变化 = 成交净现金流", cash_max_error,
        0.05, len(cash_errors),
        note=(f"外部现金流残差不超过 {cash_review_threshold:.2f} 元时需复核，超过时重点复核"
              if external_flows else "") + _ca_note,
        severity=cash_severity(cash_max_error))
    if snaps and initial > 0:
        total_flow = sum(flow_by_day.get(s.snap_date, 0.0) for s in snaps)
        total_corporate = sum(corporate_cash.get(s.snap_date, 0.0) for s in snaps)
        cumulative_cash_error = abs(
            float(snaps[-1].cash or 0) - (initial + total_flow + total_corporate))
        add("cash_cumulative", "累计现金变化 = 累计成交净现金流",
            cumulative_cash_error, 0.05, 1,
            note="捕捉逐日低于容差但同向累计的现金漂移",
            severity=cash_severity(cumulative_cash_error))
    else:
        add("cash_cumulative", "累计现金变化 = 累计成交净现金流", 0.0, 0.05, 0)

    if evaluations:
        nav_metrics = _capital_metric_row(
            snaps, [float(s.total_value or 0) for s in snaps], initial)
        for key, label in (("total_return", "评估总收益 vs 净值重算"),
                           ("max_drawdown", "评估最大回撤 vs 净值重算")):
            actual = evaluations.get(key)
            expected = nav_metrics.get(key)
            errors = [abs(float(actual) - float(expected))] if actual is not None and expected is not None else []
            add("evaluation_" + key, label, max(errors, default=0.0), 2e-4, len(errors))

    strategy_errors = []
    duplicate_strategy_points = 0
    if strategy_snapshots:
        by_date: Dict[str, float] = {}
        seen_points = set()
        for strategy in strategy_snapshots:
            for point in strategy.get("curve") or []:
                if point.get("snap_date") and point.get("total_value") is not None:
                    point_key = (strategy.get("strategy_id"), point["snap_date"])
                    if point_key in seen_points:
                        duplicate_strategy_points += 1
                        continue
                    seen_points.add(point_key)
                    day = point["snap_date"]
                    by_date[day] = by_date.get(day, 0.0) + float(point["total_value"])
        for snap in snaps:
            key = snap.snap_date.isoformat()
            if key in by_date:
                strategy_errors.append(abs(by_date[key] - float(snap.total_value or 0)))
    add("strategy_sum", "策略净值之和 = 组合净值", max(strategy_errors, default=0.0),
        0.05, len(strategy_errors),
        note=(f"同一策略同日存在 {duplicate_strategy_points} 条重复快照，已去重"
              if duplicate_strategy_points else ""),
        result=False if duplicate_strategy_points else None)

    hard_failed = any(c["passed"] is False and c["severity"] == "error" for c in checks)
    info_failed = any(
        c["passed"] is False and c["severity"] in ("info", "warning") for c in checks)
    return _json_safe({
        "version": "reconciliation_v1",
        "status": "error" if hard_failed else "warning" if info_failed else "ok",
        "checks": checks,
    })


def build_strategy_contributions(
    portfolio_snaps: list,
    strategy_snaps_rows: list,
    initial_capital=None,
    strategy_params: Optional[list] = None,
    stateless_sids: Optional[set] = None,
    strat_name_map: Optional[dict] = None,
) -> Tuple[list, dict]:
    """策略级**收益贡献归因**（2026-12-26 主口径；组合级统计零改动）。

    账务背景：``613bac0`` 的策略分账现金账只做事后记账、不参与下单审批（组合
    层 ``account.cash`` 才是唯一购买力闸门），因此允许负现金 = 向其他策略的
    无息借款。分账净值可加（``Σ策略净值 == 组合净值``），但其收益率因借入资金
    被杠杆放大，不能作为「该策略自有资金的独立绩效」。

    本函数把组合每日 P&L 精确分解到各策略：
    - 每日 ``contribution_i(t) = V_i(t) - V_i(t-1)``（首日相对期初分账资金，
      与 ``Portfolio.strategy_initial_cash`` 同式）；
    - 正常无外部流时 ``Σ_i contribution_i(t) == 组合当日 P&L`` 逐日成立；
    - 有 equity_cap 出金/资金池拆借等非 P&L 现金流时，分账残差按 ratio 分摊
      会混入 ``ΔV_i``，此时按各策略 ``ΔV_i`` 比例归一到组合当日 P&L，
      保证 ``Σ贡献 == 组合 P&L``、``Σ累计贡献率 == 组合总收益率``；
    - 0 成交且无持仓的策略贡献恒为 0（``no_equity_curve=True``）。

    分账净值、现金余额、最低现金（负现金/透支额）作为**辅助视图字段**一并下发，
    供前端标注「含跨策略融资，不可作为独立绩效」。不改库、不改引擎、不改组合级。
    """
    p_snaps = sorted(portfolio_snaps or [], key=lambda s: s.snap_date)
    stateless = set(stateless_sids or ())
    names = strat_name_map or {}
    if not p_snaps:
        return [], {"caliber": "pnl_contribution", "portfolio_initial": 0.0,
                    "portfolio_total_return": 0.0, "contribution_sum_rate": 0.0,
                    "max_daily_reconciliation_error": 0.0, "normalized_days": 0,
                    "has_overdrawn": False}

    dates = [s.snap_date for s in p_snaps]
    p_values = [float(s.total_value or 0) for s in p_snaps]
    initial = float(initial_capital) if initial_capital and float(initial_capital) > 0 else p_values[0]

    # 期初分账资金（与 Portfolio.strategy_initial_cash / _strategy_initial_capitals 同式）
    params = [p for p in (strategy_params or []) if p and p.get("strategy_id") is not None]
    sids = sorted({r.target_id for r in (strategy_snaps_rows or [])} | {p["strategy_id"] for p in params})
    ratios = {}
    for p in params:
        try:
            ratios[int(p["strategy_id"])] = max(float(p.get("capital_ratio") or 0), 0.0)
        except (TypeError, ValueError):
            ratios[int(p["strategy_id"])] = 0.0
    sum_ratio = sum(ratios.get(sid, 0.0) for sid in sids)
    init_by_sid = {}
    for sid in sids:
        if sum_ratio > 0:
            init_by_sid[sid] = initial * (ratios.get(sid, 0.0) / sum_ratio)
        else:
            init_by_sid[sid] = initial / max(len(sids), 1)

    by_sid_date = {}
    for r in (strategy_snaps_rows or []):
        by_sid_date[(r.target_id, r.snap_date)] = r

    # 每策略逐日值（缺失日沿用前值，保证曲线与组合日期逐点对齐）
    series: dict = {}
    for sid in sids:
        vals, last = [], init_by_sid.get(sid, 0.0)
        for d in dates:
            row = by_sid_date.get((sid, d))
            if row is not None:
                last = float(row.total_value or 0)
            vals.append(last)
        series[sid] = vals

    cum = {sid: 0.0 for sid in sids}
    curves = {sid: [] for sid in sids}
    active = [sid for sid in sids if sid not in stateless]
    max_err = 0.0
    normalized_days = 0
    for i, d in enumerate(dates):
        pnl = p_values[i] - (initial if i == 0 else p_values[i - 1])
        delta = {}
        for sid in sids:
            prev = init_by_sid.get(sid, 0.0) if i == 0 else series[sid][i - 1]
            delta[sid] = 0.0 if sid in stateless else series[sid][i] - prev
        raw_sum = sum(delta.get(sid, 0.0) for sid in active)
        # 落库金额保留两位小数：Σ策略与组合的舍入上界约 0.01 × 策略数；
        # 超过该上界才认为是外部现金流/缺日，按比例归一到组合 P&L。
        round_tol = max(0.02, 0.01 * max(len(active), 1))
        if active and abs(raw_sum - pnl) > round_tol:
            normalized_days += 1
            if abs(raw_sum) > 1e-9:
                alloc = {sid: pnl * (delta[sid] / raw_sum) for sid in active}
            else:
                act_init = sum(init_by_sid.get(sid, 0.0) for sid in active)
                alloc = {sid: pnl * (init_by_sid.get(sid, 0.0) / act_init) if act_init > 0
                         else pnl / len(active) for sid in active}
        else:
            alloc = {sid: delta.get(sid, 0.0) for sid in active}
        max_err = max(max_err, abs(sum(alloc.values()) - pnl))
        for sid in sids:
            c = alloc.get(sid, 0.0)
            cum[sid] += c
            curves[sid].append({
                "snap_date": d.isoformat() if hasattr(d, "isoformat") else str(d),
                "contribution_amount": cum[sid],
                "contribution_rate": (cum[sid] / initial) if initial > 0 else 0.0,
            })

    out = []
    for sid in sids:
        rows = [by_sid_date[(sid, d)] for d in dates if (sid, d) in by_sid_date]
        cashes = [float(r.cash or 0) for r in rows]
        min_cash = min(cashes) if cashes else init_by_sid.get(sid, 0.0)
        last_row = rows[-1] if rows else None
        out.append({
            "strategy_id": sid,
            "strategy_name": names.get(sid, f"策略{sid}"),
            "contribution_amount": cum[sid],
            "contribution_rate": (cum[sid] / initial) if initial > 0 else 0.0,
            "initial_allocation": init_by_sid.get(sid, 0.0),
            "ending_ledger_value": series[sid][-1],
            "ending_ledger_cash": float(last_row.cash or 0) if last_row else init_by_sid.get(sid, 0.0),
            "min_ledger_cash": min_cash,
            "peak_overdraft": min(0.0, min_cash),
            "overdrawn": min_cash < -0.005,
            "no_equity_curve": sid in stateless,
            "curve": curves[sid],
        })
    summary = {
        "caliber": "pnl_contribution",
        "portfolio_initial": initial,
        "portfolio_total_return": ((p_values[-1] - initial) / initial) if initial > 0 else 0.0,
        "contribution_sum_rate": sum(c["contribution_rate"] for c in out),
        "max_daily_reconciliation_error": max_err,
        "normalized_days": normalized_days,
        "has_overdrawn": any(c["overdrawn"] for c in out),
    }
    return out, summary


def get_record_detail(
    db: Session, record_id: int, profile_override: Optional[str] = None,
) -> Optional[dict]:
    """回测记录详情：record + snapshots + trades + evaluations + 策略层。
    不存在返回 None（路由层据此 err(404)）。
    profile_override：B6 验收口径临时切换（?profile=relative），仅影响
    acceptance 块，不改记录存储的 evaluation_profile。"""
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return None
    snaps = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .order_by(BacktestDailySnapshot.snap_date)
        .all()
    )
    trades = (
        db.query(BacktestTrade)
        .filter_by(backtest_record_id=record_id)
        .order_by(BacktestTrade.bar_time)
        .all()
    )
    evals = (
        db.query(BacktestEvaluation)
        .filter_by(backtest_record_id=record_id, target_type="portfolio")
        .first()
    )

    # ---- 策略层 ----
    strategy_evals_rows = (
        db.query(BacktestEvaluation)
        .filter_by(backtest_record_id=record_id, target_type="strategy")
        .all()
    )
    strategy_snaps_rows = (
        db.query(BacktestDailySnapshot)
        .filter_by(backtest_record_id=record_id, target_type="strategy")
        .order_by(BacktestDailySnapshot.target_id, BacktestDailySnapshot.snap_date)
        .all()
    )
    # strategy_id → name 映射（trades/snapshots 都带 strategy_id，前端展示需名字）
    strat_ids = {t.strategy_id for t in trades} | {r.target_id for r in strategy_evals_rows}
    strat_name_map = {
        s.id: s.name for s in db.query(Strategy).filter(Strategy.id.in_(strat_ids)).all()
    } if strat_ids else {}

    # 按策略聚合快照曲线
    curves_by_sid: dict = {}
    held_sids: set = set()
    for s in strategy_snaps_rows:
        curves_by_sid.setdefault(s.target_id, []).append({
            "snap_date": s.snap_date.isoformat() if s.snap_date else None,
            "total_value": _f(s.total_value),
            "cash": _f(s.cash),  # 辅助视图：负值 = 跨策略融资透支
        })
        # 有任意一天持仓市值非 0 → 该策略确有持仓（停牌日市值沿用昨收，不会误判）
        if s.market_value is not None and float(s.market_value) != 0:
            held_sids.add(s.target_id)

    # 区间内 0 成交且全程无持仓的策略：没有自己的资金流，其净值只是期初现金的
    # 水平线（2026-12-26 前是「组合共享现金按 capital_ratio 分摊」的锯齿），既不是
    # 策略权益曲线，也不能派生任何指标。这类策略曲线不下发、指标统一置空（前端
    # 显示「—」）；有真实成交的策略口径完全不变。
    trade_count_by_sid: dict = {}
    for t in trades:
        if t.strategy_id is not None:
            trade_count_by_sid[t.strategy_id] = trade_count_by_sid.get(t.strategy_id, 0) + 1
    stateless_sids = {
        sid for sid in (set(curves_by_sid) | {r.target_id for r in strategy_evals_rows})
        if trade_count_by_sid.get(sid, 0) == 0 and sid not in held_sids
    }

    strategy_evaluations = []
    for r in strategy_evals_rows:
        entry = {
            "strategy_id": r.target_id,
            "strategy_name": strat_name_map.get(r.target_id, f"策略{r.target_id}"),
            **_serialize_evaluation(r),
        }
        if r.target_id in stateless_sids:
            for f in _EVALUATION_FIELDS:
                entry[f] = None
            entry["no_equity_curve"] = True
        strategy_evaluations.append(entry)
    strategy_snapshots_all = [
        {"strategy_id": sid, "strategy_name": strat_name_map.get(sid, f"策略{sid}"), "curve": curve}
        for sid, curve in curves_by_sid.items()
    ]
    # 展示用清单剔除无权益曲线的策略；勾稽自检仍用全量（Σ策略 == 组合）不变。
    strategy_snapshots = [
        s for s in strategy_snapshots_all if s["strategy_id"] not in stateless_sids
    ]

    # 策略级收益贡献归因（主口径；组合级统计与落库零改动）：
    # Σ贡献 == 组合日 P&L、Σ累计贡献率 == 组合总收益率；分账净值与负现金
    # 仅作辅助视图，避免把「含跨策略融资的分账收益率」误读成独立绩效。
    try:
        _detail_params = json.loads(rec.params_snapshot or "{}")
    except (TypeError, ValueError):
        _detail_params = {}
    if not isinstance(_detail_params, dict):
        _detail_params = {}
    _init_cap = _detail_params.get("initial_capital")
    if _init_cap is None and snaps:
        _init_cap = snaps[0].total_value
    strategy_contributions, strategy_contribution_summary = build_strategy_contributions(
        snaps, strategy_snaps_rows,
        initial_capital=_init_cap,
        strategy_params=_detail_params.get("strategies") or [],
        stateless_sids=stateless_sids,
        strat_name_map=strat_name_map,
    )
    _contrib_by_sid = {c["strategy_id"]: c for c in strategy_contributions}
    for entry in strategy_evaluations:
        _c = _contrib_by_sid.get(entry["strategy_id"])
        if _c is not None:
            entry["contribution_amount"] = _c["contribution_amount"]
            entry["contribution_rate"] = _c["contribution_rate"]
            entry["overdrawn"] = _c["overdrawn"]
            entry["min_ledger_cash"] = _c["min_ledger_cash"]
            entry["ledger_caliber"] = "notional_cash_ledger"

    # ---- 决策闸门事件（调参可观测性）：聚合统计 + 原始明细 ----
    decision_rows = (
        db.query(BacktestDecisionEvent)
        .filter_by(backtest_record_id=record_id)
        .order_by(BacktestDecisionEvent.bar_time, BacktestDecisionEvent.id)
        .all()
    )
    # summarize_decisions 吃 ORM 行（getattr 取字段），bar_time 按 datetime 比较
    decision_summary = [
        _serialize_decision_summary(s) for s in summarize_decisions(decision_rows)
    ]
    # C9 年度归因：按年聚合风控触发率与槽位拦截量（纯展示块，不改任何行为）
    decision_yearly = summarize_decisions_yearly(decision_rows)

    # ---- 收益分布桶（月度热力图 / 年度箱线图）----
    returns_buckets = build_return_buckets(snaps)

    ca = (
        db.query(BacktestCrisisAlpha)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    crisis_alpha = None
    if ca is not None:
        crisis_alpha = {
            "status": ca.status,
            "error": ca.error,
            "skipped_benchmarks": (
                json.loads(ca.skipped_benchmarks_json)
                if ca.skipped_benchmarks_json else []
            ),
            "computed_at": ca.computed_at.isoformat() if ca.computed_at else None,
            "benchmark_code": ca.benchmark_code,
            "benchmark_name": ca.benchmark_name,
            "data": json.loads(ca.payload_json) if ca.payload_json else None,
        }

    mr = (
        db.query(BacktestMarketRegimeAnalysis)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    market_regime = None
    if mr is not None:
        market_regime = {
            "status": mr.status,
            "error": mr.error,
            "computed_at": mr.computed_at.isoformat() if mr.computed_at else None,
            "skipped_benchmarks": (
                json.loads(mr.skipped_benchmarks_json)
                if mr.skipped_benchmarks_json else []
            ),
            "benchmark_code": mr.benchmark_code,
            "benchmark_name": mr.benchmark_name,
            "data": json.loads(mr.payload_json) if mr.payload_json else None,
        }

    rb = (
        db.query(BacktestRobustnessAnalysis)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    robustness = None
    if rb is not None:
        robustness = {
            "status": rb.status,
            "error": rb.error,
            "computed_at": rb.computed_at.isoformat() if rb.computed_at else None,
            "data": json.loads(rb.payload_json) if rb.payload_json else None,
        }

    pp = (
        db.query(BacktestPersistenceAnalysis)
        .filter_by(backtest_record_id=record_id)
        .one_or_none()
    )
    persistence = None
    if pp is not None:
        persistence = _serialize_persistence(pp)

    # ---- B6 考核口径验收（默认 absolute；?profile= 可临时切换查看另一口径）----
    evals_dict = _serialize_evaluation(evals) if evals else None
    profile = profile_override or rec.evaluation_profile or "absolute"
    if profile not in ACCEPTANCE_PROFILES:
        profile = "absolute"
    acceptance = compute_acceptance(evals_dict, profile)

    record_payload = _serialize_record(rec)
    # 样本外引用刷新：冻结快照可能早于后来补跑的 walk-forward
    _refresh_oos_from_latest_wf(db, record_payload)

    cost_capacity = build_cost_capacity(
        snaps, trades, _compare_scalar_params(rec.params_snapshot),
        decisions=decision_rows)
    if cost_capacity is not None:
        # 容量结构：优先用回测完成时冻结的结构化指标（含 ADV）；老记录缺该块
        # 时按落库快照/评估/当前策略配置重算（ADV 依赖 K 线，显示为空）。
        frozen_capacity = (
            (record_payload.get("validation") or {}).get("capacity_metrics")
        )
        if frozen_capacity:
            cost_capacity["capacity"]["structure"] = frozen_capacity
        else:
            ps = db.get(PortfolioStrategy, rec.portfolio_strategy_id)
            evaluations = {}
            if evals is not None and evals.max_single_weight is not None:
                evaluations = {"max_single_weight": float(evals.max_single_weight)}
            cost_capacity["capacity"]["structure"] = build_capacity_profile(
                [], None, evaluations,
                getattr(ps, "position_sizing", "dynamic") if ps else "dynamic",
                getattr(ps, "equity_cap", None) if ps else None,
                snapshots=snaps,
                exposure_ceiling=(
                    _exposure_ceiling_for_ps(db, ps.id) if ps else None),
            )

    _snapshot_data = {}
    try:
        _snapshot_data = json.loads(rec.params_snapshot or "{}")
    except (TypeError, ValueError):
        _snapshot_data = {}
    _rank_triple = open_rank_from_snapshot(_snapshot_data)
    decision_payload = [_serialize_decision(d) for d in decision_rows]
    _validation_payload = record_payload.get("validation") or {}
    signal_funnel = _validation_payload.get("signal_funnel") or build_signal_funnel(
        decision_payload, trades)
    execution_audit = _validation_payload.get("execution_audit")
    if execution_audit is None:
        # 老记录/多组合成员无冻结块：仍给出事件审计；prev_close 不可得 → 跳空样本 0
        buy_orders = sum(1 for t in trades if str(t.trade_type).upper() == "BUY")
        execution_audit = build_execution_audit(
            decision_payload, trades, {"buy_orders": buy_orders}, {})
    return {
        "record": record_payload,
        # 指增编排的卫星腿 → 关联指增运行 ID（供一键跳相对收益视图）
        "index_enhancement_run_id": _index_enhancement_run_map(db, [record_id]).get(record_id),
        # 回测退出模式（run 级）：老记录缺键 = live（与实盘逐字一致）
        "exit_mode": (_snapshot_data or {}).get("exit_mode") or "live",
        "time_stop_bars": (_snapshot_data or {}).get("time_stop_bars"),
        # 层 1 容量模型版本：老记录缺键即 v1（4% 闸门/固定单笔上限口径）
        "capacity_model_version": (
            (_snapshot_data or {}).get("capacity_model_version") or "v1"),
        # 流动性口径：老记录缺键即 same_day_bar（当日当根 bar 量，含未来信息），
        # 新记录 prev5d_avg（前 5 日均量，无前视）。详情页据此打口径标记。
        "liquidity_caliber": (
            (_snapshot_data or {}).get("liquidity_caliber") or "same_day_bar"),
        # 自适应滑点分母口径：老记录缺键即 same_day_bar（旧行为）
        "slippage_caliber": (
            (_snapshot_data or {}).get("slippage_caliber") or "same_day_bar"),
        "slippage_caliber_source": (
            (_snapshot_data or {}).get("slippage_caliber_source") or "default"),
        # 名额分配口径（P0，2026-12-07）：详情页报告头打标；老记录缺块 → None+stale
        "open_rank_version": _rank_triple[0],
        "open_rank_mode": _rank_triple[1],
        "open_rank_stale": _rank_triple[2],
        # P1-5 数据指纹（每票首根/最后一根/行数 + 区间 hash）：只读快照元数据，
        # 不参与计算；老记录缺该键 → None（前端隐藏对比视图），不改历史行。
        "data_fingerprint": (_snapshot_data or {}).get("data") or None,
        # 时点股票池（PIT）：报告/详情口径行需要（老记录缺键 → None=未记录）
        "pool_timeline": (_snapshot_data or {}).get("pool_timeline") or None,
        # 完整参数快照（离线报告「参数与口径」附录用，只读）
        "params_snapshot": _snapshot_data or None,
        # 仅末期快照带 positions（期末真实持仓，供通达信自选同步）
        "snapshots": [
            _serialize_snapshot(s, include_positions=(i == len(snaps) - 1))
            for i, s in enumerate(snaps)
        ],
        "trades": [_serialize_trade_with_name(t, strat_name_map) for t in trades],
        # 退出原因统计（现算，四模式横向对比；与 exit_mode 无关，唯一归因真源）
        "exit_reason_stats": build_exit_reason_stats(trades, decision_rows),
        "evaluations": evals_dict,
        "strategy_evaluations": strategy_evaluations,
        "strategy_snapshots": strategy_snapshots,
        "strategy_contributions": strategy_contributions,
        "strategy_contribution_summary": strategy_contribution_summary,
        "decision_summary": decision_summary,
        "decision_yearly": decision_yearly,
        "decisions": decision_payload,
        "signal_funnel": signal_funnel,
        "execution_audit": execution_audit,
        "returns_buckets": returns_buckets,
        "crisis_alpha": crisis_alpha,
        "market_regime": market_regime,
        "robustness": robustness,
        "persistence": persistence,
        "acceptance": acceptance,
        # K5 成本与单笔仓位：按 trades+snapshots 现算，不改落库结构
        "cost_capacity": cost_capacity,
        # P1 资金效率双口径：净值百分比 vs 固定实盘容量（12M 等）对照
        "capital_caliber": build_capital_caliber(
            snaps, trades, rec.params_snapshot),
        # P4 回撤段归因与资金/指标勾稽（现算，只读）
        "drawdown_episodes": build_drawdown_episodes(snaps, trades),
        "reconciliation": build_reconciliation(
            snaps, trades, rec.params_snapshot, evals_dict, strategy_snapshots_all,
            decision_payload),
        # 0021 D4：门控释放/召回时间轴（None=未启用），只读
        "gate_release": (
            json.loads(rec.gate_release_json) if rec.gate_release_json else None
        ),
    }


def delete_record(db: Session, record_id: int) -> Tuple[bool, Optional[str]]:
    """删除回测记录 + 级联子表（trades/snapshots/evaluations/decisions）。
    子表 FK 虽配 ondelete=CASCADE，但显式删更稳妥（不依赖连接级 PRAGMA）。

    返回 (ok, error_message)：
    - 不存在 → (False, "回测记录不存在")，路由据此 404
    - status=running → (False, "回测运行中，请先停止再删除")，路由据此 409
      （#4: 回测同步内联执行，运行中即代表另一请求正在跑回测；并发删除会引发
      FK IntegrityError 500 或破坏其写入——对照 live_service.delete_session 守卫）
    - 删除成功 → (True, None)
    """
    rec = db.get(BacktestRecord, record_id)
    if rec is None:
        return False, "回测记录不存在"
    if rec.status == "running":
        return False, "回测运行中，请先停止再删除"
    db.query(BacktestTrade).filter_by(backtest_record_id=record_id).delete()
    db.query(BacktestDailySnapshot).filter_by(backtest_record_id=record_id).delete()
    db.query(BacktestEvaluation).filter_by(backtest_record_id=record_id).delete()
    db.query(BacktestDecisionEvent).filter_by(backtest_record_id=record_id).delete()
    db.delete(rec)
    db.commit()
    return True, None


def recover_stale_running_backtests(db: Session) -> int:
    """#5: 应用启动时清理僵尸 running 回测记录。

    回测是同步内联执行，正常运行时 status=running 只在请求线程内短暂存在，
    进程正常退出时不可能残留 running。残留即意味着上次进程崩溃/被强杀——
    前端会永久显示"运行中"且无法重新发起回测（_BACKTEST_LOCK 是进程内锁，
    重启后已释放，但 DB 状态仍是 running 误导用户）。

    扫描所有 status=running 的记录，统一标记 failed 并附 error_message 说明，
    让用户识别后重新发起。返回受影响记录数。
    """
    stale = db.query(BacktestRecord).filter_by(status="running").all()
    if not stale:
        return 0
    msg = "应用启动时检测到中断状态（进程崩溃/重启），已自动标记为失败"
    for rec in stale:
        rec.status = "failed"
        rec.error_message = msg
    db.commit()
    return len(stale)


def recover_stale_running_batch_runs(db: Session) -> int:
    """#5 扩展：启动时清理僵尸 running 的批量任务 run（walk-forward / 参数微扰）。

    与 recover_stale_running_backtests 同因：进程崩溃/重启后 run 表残留
    status=running——面板永久显示"运行中"，且删除被 running 守卫拦截（409），
    用户永远无法删除也无法辨识。统一标 failed 并附说明。返回受影响记录数。
    """
    stale: list = []
    stale += db.query(WalkForwardRun).filter_by(status="running").all()
    stale += db.query(ParamPerturbRun).filter_by(status="running").all()
    # N1 多组合回测批：同样会残留 running（子记录已被上面回收，批自身也要收）
    from core.models import BacktestRunGroup

    stale += db.query(BacktestRunGroup).filter_by(status="running").all()
    if not stale:
        return 0
    msg = "应用启动时检测到中断状态（进程崩溃/重启），已自动标记为失败"
    for run in stale:
        run.status = "failed"
        run.error_message = msg
    db.commit()
    return len(stale)


# ---------------------------------------------------------------------------
# 主链路
# ---------------------------------------------------------------------------
def _log_timing(msg: str) -> None:
    """打印耗时日志（2026-12-14：改走 logger.info，落 core.log 可事后核查）。

    旧实现用 ``print`` 只到 stdout：源码版/打包版的控制台一关就永久丢失，
    回测慢时无法回溯「数据准备各阶段各花多久」，只能靠猜。
    """
    logger.info("%s", msg)


def _log_kline_summary(record_id: int, klines: dict) -> None:
    """打印 K 线数据量摘要：股票数、各周期 bar 数。"""
    if not klines:
        _log_timing(f"[回测#{record_id}] K线数据为空")
        return
    stock_count = len(klines)
    first_code = next(iter(klines))
    period_bars = {}
    for period, df in klines[first_code].items():
        period_bars[period] = len(df) if df is not None else 0
    _log_timing(
        f"[回测#{record_id}] K线: {stock_count}只股票, "
        + ", ".join(f"{p}={n}bar" for p, n in period_bars.items())
    )


# 容量预警阈值：单笔成交 ≥ 该股前20日日均成交额的 30% → 提示不可成交风险（默认无限
# 流动性假设下，实盘按回测价成交不现实）；最大单票权重 > 25% → 集中度/权重膨胀。
_CAP_PARTICIPATION_WARN = 0.30
_CAP_MAX_WEIGHT_WARN = 0.25
# 敞口上限预警：Σ(持仓数上限×单仓上限) < 期末净值 50% → 上限已结构性约束仓位部署
_CAP_CEILING_RATIO_WARN = 0.50
# 近端利用率窗口（交易日，取利用率序列末段均值 vs 全期均值对照）
_CAP_RECENT_UTIL_DAYS = 60
# ADV 滚动窗口：取成交日**之前**最近 N 个有效交易日的日均成交额（严格不含成交
# 当日，避免前视；也不做全期静态均值，避免用未来放量/缩量稀释当日可成交性）。
_ADV_ROLLING_DAYS = 20


def _fmt_yuan(v: float) -> str:
    """金额人读格式化：按量级选单位（亿/万/元），避免小金额被 /1e8 显示成
    '0.00亿' 无法分辨来源（如单笔 20 万 + 日均成交额 1.4 万 → 1420%）。"""
    if v >= 1e8:
        return f"{v / 1e8:.2f} 亿"
    if v >= 1e4:
        return f"{v / 1e4:.1f} 万"
    return f"{v:,.0f} 元"

# 危机期窗口（历史锁定、未来定义标准）：固定常量，非按策略表现回填，
# 保证"危机防御判定"的标准先于结果确定（无前视）。key 用于稳定标识。
# 窗口按"急跌段"定界，不含随后的修复/反弹期（否则基准收益被稀释成顺风窗）。
CRISIS_WINDOWS: tuple = (
    {"key": "2008_gfc", "name": "2008 金融危机", "start": "2008-01-01", "end": "2008-12-31"},
    {"key": "2010_eurozone", "name": "2010 欧债/地产调控", "start": "2010-04-01", "end": "2010-07-31"},
    {"key": "2013_cash_squeeze", "name": "2013 钱荒", "start": "2013-06-01", "end": "2013-07-31"},
    {"key": "2015_crash", "name": "2015 股灾", "start": "2015-06-01", "end": "2015-09-30"},
    {"key": "2016_circuit_breaker", "name": "2016 熔断", "start": "2016-01-01", "end": "2016-02-29"},
    {"key": "2018_tradewar", "name": "2018 贸易战/去杠杆", "start": "2018-01-01", "end": "2018-12-31"},
    {"key": "2020_covid", "name": "2020 疫情", "start": "2020-01-01", "end": "2020-03-31"},
    {"key": "2021_crowded_unwind", "name": "2021 抱团瓦解", "start": "2021-02-18", "end": "2021-03-31"},
    {"key": "2022_multi_shock", "name": "2022 俄乌/加息/封控", "start": "2022-01-01", "end": "2022-04-30"},
    {"key": "2024_liquidity", "name": "2023底-24初流动性危机", "start": "2024-01-01", "end": "2024-02-29"},
    {"key": "2025_tradewar", "name": "2025 贸易战", "start": "2025-04-01", "end": "2025-04-30"},
    {"key": "2026_techcrash", "name": "2026-07 科技崩盘", "start": "2026-07-01", "end": "2026-07-31"},
)

# 危机防御判定（三条规则，按序优先）：
# ① 危机期正收益/持平 → 防御；
# ② 负收益但最低现金占比 ≥70%（高现金避险）→ 防御；
# ③ 负收益但跑赢基准 ≥5pp（显著抗跌；benchmark_return 为窗口内首末日比值）→ 防御。
# 三条皆不满足 → exposed。
_CRISIS_DEFENSIVE_CASH = 0.70
_CRISIS_OUTPERFORM_PP = 0.05


def build_crisis_verification(snapshots: list) -> list:
    """危机防御机制自动验证：对固定危机窗口逐窗计算
    策略收益/基准收益/窗口最大回撤/最低现金占比 → 防御✓ / 暴露✗ 判定。

    snapshots：回测组合日快照（snap_date/total_value/cash/benchmark_value）。
    窗口未覆盖（回测区间未触及）→ 跳过；数据不足 → verdict=n/a。
    """
    if not snapshots:
        return []
    by_date = {}
    for s in snapshots:
        d = s.get("snap_date")
        if d is not None:
            by_date[d] = s
    sorted_dates = sorted(by_date)
    if not sorted_dates:
        return []
    result: list = []
    for w in CRISIS_WINDOWS:
        try:
            w_start = date.fromisoformat(w["start"])
            w_end = date.fromisoformat(w["end"])
        except ValueError:
            continue
        in_window = [d for d in sorted_dates if w_start <= d <= w_end]
        if not in_window:
            continue
        # 基准：窗口前一日 last value，否则窗口首日
        prior = [d for d in sorted_dates if d < w_start]
        base_day = prior[-1] if prior else in_window[0]
        base_total = float(by_date[base_day]["total_value"])
        end_total = float(by_date[in_window[-1]]["total_value"])
        strategy_return = (end_total / base_total - 1.0) if base_total else None
        # 基准收益：与策略侧**同一起点**——窗口前一日有基准值优先，否则窗口
        # 首日（原实现只在窗口内取，两侧相差一个交易日收益，窗口首日大涨/大跌
        # 时会系统性偏移超额，足以翻转 5pp 阈值的 defensive/exposed 判定）。
        base_bv = by_date[base_day].get("benchmark_value")
        end_bv = by_date[in_window[-1]].get("benchmark_value")
        # 任一侧端点缺基准都不能用“剩余首末值”拼接，否则与策略窗口错位。
        benchmark_return = (
            float(end_bv) / float(base_bv) - 1.0
            if base_bv is not None and end_bv is not None and float(base_bv) != 0
            else None
        )
        # 窗口内最大回撤（total_value 峰谷）
        peak = None
        max_dd = None
        for d in in_window:
            v = float(by_date[d]["total_value"])
            if peak is None or v > peak:
                peak = v
            if peak:
                dd = (peak - v) / peak
                if max_dd is None or dd > max_dd:
                    max_dd = dd
        # 最低现金占比
        cash_ratios = []
        for d in in_window:
            cash = by_date[d].get("cash")
            tv = by_date[d].get("total_value")
            if cash is not None and tv and float(tv) > 0:
                cash_ratios.append(float(cash) / float(tv))
        min_cash_ratio = min(cash_ratios) if cash_ratios else None
        # 判定
        if strategy_return is None:
            verdict, reason = "n/a", "窗口内净值数据不足"
        elif strategy_return >= 0:
            verdict, reason = "defensive", "危机期仍取得正收益/持平"
        elif min_cash_ratio is not None and min_cash_ratio >= _CRISIS_DEFENSIVE_CASH:
            verdict, reason = "defensive", f"高现金避险（最低现金占比 {min_cash_ratio:.0%}）"
        elif benchmark_return is not None and (
                strategy_return - benchmark_return) >= _CRISIS_OUTPERFORM_PP:
            out = strategy_return - benchmark_return
            verdict, reason = "defensive", (
                f"危机期受损但跑赢基准 {out:.0%}"
                f"（策略 {strategy_return:.1%} vs 基准 {benchmark_return:.1%}）"
            )
        else:
            verdict, reason = "exposed", f"危机期受损且现金占比低（最低 {min_cash_ratio:.0%}）"
        result.append({
            "key": w["key"], "name": w["name"],
            "start": w["start"], "end": w["end"],
            "strategy_return": strategy_return,
            "benchmark_return": benchmark_return,
            "max_drawdown": max_dd,
            "min_cash_ratio": min_cash_ratio,
            "verdict": verdict, "reason": reason,
        })
    return result


def _event_field(event, key):
    return event.get(key) if isinstance(event, dict) else getattr(event, key, None)


def build_signal_funnel(decisions: list, trades: list,
                        counterfactuals: Optional[dict] = None) -> dict:
    """P2：OPEN 名额竞争漏斗 + 闸门分布（只读聚合）。

    candidates/allocated 来自 P0 的 open_slot_allocation 事件，覆盖「本 bar 至少
    一个 OPEN 候选」的全部 bar（含单候选），因此 candidates ≥ allocated ≥ 成交，
    两个比率同口径。旧记录（v1 只在竞争 bar 落事件）会因 ``allocated`` 只含竞争
    样本而与全量 ``open_fills`` 跨口径，此时用 ``scope`` 标出并停用 fill_rate。
    """
    allocation = [d for d in decisions or []
                  if _event_field(d, "gate") == "open_slot_allocation"]
    candidates = (sum(int(_event_field(d, "requested_qty") or 0) for d in allocation)
                  if allocation else None)
    allocated = (sum(int(_event_field(d, "final_qty") or 0) for d in allocation)
                 if allocation else None)
    open_block_gates = {
        "max_holdings", "max_positions_full", "industry_cap", "industry_gate",
        "industry_overbought", "market_gate", "daily_loss", "open_qty_too_small",
        "min_cash_reserve", "capital_budget", "exposure_cap", "insufficient_funds",
        "order_amount_cap", "open_already_holding", "risk_cooldown", "pool_pit",
        "slave_master_selling", "master_not_holding",
    }
    gate_counts: Dict[str, int] = {}
    for d in decisions or []:
        gate = _event_field(d, "gate")
        action = _event_field(d, "action")
        if gate in open_block_gates and action in ("block", "reject"):
            gate_counts[gate] = gate_counts.get(gate, 0) + 1
    slot_rejected = gate_counts.get("max_holdings", 0) + gate_counts.get(
        "max_positions_full", 0)
    open_fills = 0
    for t in trades or []:
        trade_type = _event_field(t, "trade_type")
        signal_type = _event_field(t, "signal_type")
        trade_type = getattr(trade_type, "value", trade_type)
        signal_type = getattr(signal_type, "value", signal_type)
        if str(trade_type).upper() == "BUY" and str(signal_type).upper() == "OPEN":
            open_fills += 1
    # 单候选 bar 没有名额竞争，旧口径（v1）不落事件；只有全部 bar 都落事件时，
    # allocated 才能和全量 open_fills 相除。
    scope = ("all_open_bars" if allocation else "legacy_decisions_only")
    same_scope = scope == "all_open_bars"
    fill_rate = (open_fills / allocated if allocated and same_scope else None)
    return {
        "version": "signal_funnel_v2",
        "scope": scope,
        "candidates": candidates,
        "allocated": allocated,
        "slot_rejected": slot_rejected,
        "open_fills": open_fills,
        "allocation_rate": (allocated / candidates if candidates else None),
        # 名额→成交：分子是「全部 OPEN 买入成交」，分母必须是「全部 OPEN 订单」；
        # 旧记录分母只含竞争 bar，会让该比率 >100%（#5 曾出现 2335/2330）。
        "fill_rate": fill_rate,
        # 一个名额可因部分成交续跑/容量切片产生多笔成交，比率理论上可 >100%。
        # 显式标注，避免被读成「分配多于名额」。
        "fill_rate_over_one": bool(fill_rate is not None and fill_rate > 1.0000001),
        "fill_rate_scope_mismatch": bool(allocated and not same_scope),
        "blocked_by_gate": [
            {"gate": gate, "count": count}
            for gate, count in sorted(gate_counts.items(), key=lambda x: (-x[1], x[0]))
        ],
        "counterfactuals": counterfactuals,
    }


def build_validation_verdict(result: dict, klines: dict, ps, db: Session) -> dict:
    """回测"验证结论"聚合：容量健康 + 危机防御 + 样本外引用，随结果冻结落库。

    - capacity：build_capacity_warnings 的告警列表（空=健康），含集中度/ADV/
      敞口上限（Σ持仓数上限×单仓上限 vs 期末净值）维度；
    - crisis：固定窗口危机防御验证（build_crisis_verification）；
    - oos：该组合最近的 walk-forward 运行摘要（None=未做过样本外验证）。
    """
    snapshots = result.get("snapshots") or []
    trades = result.get("trades") or []
    ceiling = _exposure_ceiling_for_ps(db, ps.id) if db is not None else None
    capacity_profile = build_capacity_profile(
        trades, klines,
        result.get("evaluations") or {},
        getattr(ps, "position_sizing", "dynamic"),
        getattr(ps, "equity_cap", None),
        snapshots=snapshots,
        exposure_ceiling=ceiling,
    )
    warnings = _format_capacity_warnings(capacity_profile)
    crisis = build_crisis_verification(snapshots)
    oos: Optional[dict] = None
    if db is not None:
        wf = (
            db.query(WalkForwardRun)
            .filter(WalkForwardRun.portfolio_strategy_id == ps.id)
            .order_by(WalkForwardRun.id.desc())
            .first()
        )
        if wf is not None:
            oos = {
                "run_id": wf.id, "name": wf.name,
                "completed_at": wf.completed_at,
                "windows_passed": (json.loads(wf.summary_json or "{}")
                                   .get("windows_passed")),
                "overall_pass": (json.loads(wf.summary_json or "{}")
                                 .get("overall_pass")),
            }
    return {
        "capacity": warnings,
        "capacity_metrics": capacity_profile,
        "crisis": crisis,
        "oos": oos,
        # P2/P3：随记录冻结，详情页不必重取全量 K 线
        "signal_funnel": build_signal_funnel(
            result.get("decisions") or [], trades,
            result.get("open_reject_counterfactuals")),
        "execution_audit": result.get("execution_audit"),
    }


def _snap_field(s, key):
    """快照字段读取：dict（引擎 result）与 ORM 行（DB 查询）双兼容。"""
    if isinstance(s, dict):
        return s.get(key)
    return getattr(s, key, None)


def _exposure_ceiling_for_ps(db: Session, ps_id: int) -> Optional[Decimal]:
    """组合级策略敞口上限 = Σ(策略 max_positions × max_order_amount)。

    仅统计两者都有效配置（>0）的策略；全部未配置单仓上限 → None（无法归因，
    不预警，宁缺勿假）。"""
    total = Decimal("0")
    found = False
    for s in db.query(Strategy).filter_by(portfolio_id=ps_id).all():
        mp = getattr(s, "max_positions", None)
        moa = getattr(s, "max_order_amount", None)
        if mp and moa:
            total += Decimal(str(mp)) * Decimal(str(moa))
            found = True
    return total if found else None


def build_capacity_profile(
    trades: list,
    klines: Optional[dict],
    evaluations: Optional[dict] = None,
    position_sizing: str = "dynamic",
    equity_cap=None,
    snapshots: Optional[list] = None,
    exposure_ceiling=None,
) -> dict:
    """容量健康结构化画像（验证结论与成本与单笔仓位共用同一口径）。

    原先 build_capacity_warnings 只产出文案，前端无法把关键数值前置。
    这里把同一套判定拆成可展示指标 + 建议，文案层仍由
    build_capacity_warnings 从本结构格式化，保证既有文字/HTML 报告不变。

    返回键：
    - adv：最大单笔成交 vs 该股成交日前20个交易日的滚动日均成交额（klines 缺失时为 None）
    - concentration：最大单票权重
    - exposure：敞口上限 vs 期末净值 + 近端/全期仓位利用率
    - advice：结构化建议（raise_exposure / equity_cap）
    """
    adv = None
    # 每股日均成交额（元）。TQ 单位已实测确认：Volume=股、Amount=万元。
    # 故优先用 量(股)×价(元) 直接得元口径；Amount(万元)×10000 兜底。
    # 口径：成交日**之前**最近 _ADV_ROLLING_DAYS 个有效交易日的滚动日均成交额
    # （严格不含成交当日，无前视，也不用全期静态均值）；成交日无历史（首日成交）
    # → 该笔跳过；无日期列/无成交日期（旧数据兜底）退回全期均值。
    if trades and klines:
        adv_series: Dict[str, List[Tuple[date, float]]] = {}
        adv_flat: Dict[str, float] = {}
        for code, periods in (klines or {}).items():
            df = periods.get("1d") if isinstance(periods, dict) else None
            if df is None:
                continue
            try:
                cols = df.columns
                amounts = df["Amount"].to_list() if "Amount" in cols else None
                vols = df["Volume"].to_list() if "Volume" in cols else None
                closes = df["Close"].to_list() if "Close" in cols else None
                times = df["datetime"].to_list() if "datetime" in cols else None
            except Exception:
                continue
            pairs: List[Tuple[object, float]] = []
            if vols is not None and closes is not None:
                for idx, (v, c) in enumerate(zip(vols, closes)):
                    if v is None or c is None:
                        continue
                    try:
                        vf, cf = float(v), float(c)
                    except (TypeError, ValueError):
                        continue
                    if vf <= 0 or cf <= 0:
                        continue
                    ts = (times[idx] if times is not None and idx < len(times)
                          else None)
                    pairs.append((ts, vf * cf))
            if not pairs and amounts is not None:
                for idx, a in enumerate(amounts):
                    if a is None:
                        continue
                    try:
                        af = float(a)
                    except (TypeError, ValueError):
                        continue
                    if af <= 0:
                        continue
                    ts = (times[idx] if times is not None and idx < len(times)
                          else None)
                    pairs.append((ts, af * 10000.0))
            if not pairs:
                continue
            dated: List[Tuple[date, float]] = []
            for ts, amt in pairs:
                day = ts.date() if hasattr(ts, "date") else ts
                if isinstance(day, date):
                    dated.append((day, amt))
            if len(dated) == len(pairs) and dated:
                dated.sort(key=lambda x: x[0])
                adv_series[code] = dated
            else:
                adv_flat[code] = sum(a for _, a in pairs) / len(pairs)

        def _adv_for(code: str, trade_date) -> Optional[float]:
            series = adv_series.get(code)
            if series:
                if trade_date is None:
                    # 旧数据/无成交日期：退回全期均值（无日期可切窗口）
                    return sum(a for _, a in series) / len(series)
                idx = bisect_left([d for d, _ in series], trade_date)
                window = series[max(0, idx - _ADV_ROLLING_DAYS):idx]
                if not window:
                    # 首日成交/无历史行情：不使用未来数据，该笔不参与 ADV
                    return None
                return sum(a for _, a in window) / len(window)
            return adv_flat.get(code)

        worst = None  # (amount, code, adv, ratio)
        for t in trades:
            code = getattr(t, "stock_code", None)
            bar_time = getattr(t, "bar_time", None)
            trade_date = (
                bar_time.date() if hasattr(bar_time, "date") else bar_time)
            if not isinstance(trade_date, date):
                trade_date = None
            adv_value = _adv_for(code, trade_date)
            if not adv_value or adv_value <= 0:
                continue
            amt = float(getattr(t, "amount", 0) or 0)
            if amt <= 0:
                continue
            ratio = amt / adv_value
            if worst is None or ratio > worst[3]:
                worst = (amt, code, adv_value, ratio)
        if worst is not None:
            amt, code, adv_value, ratio = worst
            adv = {
                "stock_code": code,
                "amount": amt,
                "adv": adv_value,
                "ratio": ratio,
                "threshold": _CAP_PARTICIPATION_WARN,
                "hit": ratio >= _CAP_PARTICIPATION_WARN,
                "caliber": "prev20d_rolling",
                "window_days": _ADV_ROLLING_DAYS,
            }

    msw = (evaluations or {}).get("max_single_weight")
    msw_f = float(msw) if msw is not None else None
    concentration = {
        "max_single_weight": msw_f,
        "threshold": _CAP_MAX_WEIGHT_WARN,
        "hit": msw_f is not None and msw_f > _CAP_MAX_WEIGHT_WARN,
    }

    exposure = None
    if exposure_ceiling and snapshots:
        utils: list = []
        final_tv = Decimal("0")
        for s in snapshots:
            tv = _snap_field(s, "total_value")
            mv = _snap_field(s, "market_value")
            if tv is None or Decimal(str(tv)) <= 0:
                continue
            tv_d = Decimal(str(tv))
            final_tv = tv_d
            utils.append(Decimal(str(mv)) / tv_d if mv else Decimal("0"))
        if final_tv > 0:
            cap_ratio = float(exposure_ceiling) / float(final_tv)
            whole = float(sum(utils) / len(utils)) if utils else 0.0
            recent_n = min(len(utils), _CAP_RECENT_UTIL_DAYS)
            recent = (
                float(sum(utils[-recent_n:]) / recent_n) if recent_n else 0.0
            )
            exposure = {
                "ceiling": float(exposure_ceiling),
                "final_equity": float(final_tv),
                "ratio": cap_ratio,
                "threshold": _CAP_CEILING_RATIO_WARN,
                "recent_days": _CAP_RECENT_UTIL_DAYS,
                "recent_utilization": recent,
                "whole_utilization": whole,
                "hit": cap_ratio < _CAP_CEILING_RATIO_WARN,
            }

    advice: list = []
    if exposure is not None and exposure["hit"]:
        advice.append({
            "key": "raise_exposure",
            "text": "资金规模扩大前建议上调 max_order_amount/持仓数并重测容量",
        })
    any_hit = bool(
        (adv is not None and adv["hit"])
        or concentration["hit"]
        or (exposure is not None and exposure["hit"])
    )
    if any_hit and position_sizing == "dynamic" and not equity_cap:
        advice.append({
            "key": "equity_cap",
            "text": (
                "为组合设置 equity_cap（容量上限，仓位封顶）或开启 "
                "volume_limit 成交量约束，让仓位落在真实可成交规模；"
                "否则本结果仅作上界参考"
            ),
        })
    return {
        "adv": adv,
        "concentration": concentration,
        "exposure": exposure,
        "advice": advice,
    }


def _format_capacity_warnings(profile: dict) -> list:
    """把结构化容量画像格式化为既有告警文案（文本逐字保持不变）。"""
    warns: list = []
    adv = profile.get("adv")
    if adv is not None and adv.get("hit"):
        warns.append(
            f"容量预警：最大单笔成交 {_fmt_yuan(adv['amount'])}（{adv['stock_code']}）≈ 该股前20日日均成交额 "
            f"{_fmt_yuan(adv['adv'])}的 {adv['ratio']:.0%}（≥30%）。回测按无限流动性成交，"
            f"实盘按此价成交不现实，该结果可能含不可实现仓位"
        )
    concentration = profile.get("concentration") or {}
    if concentration.get("hit"):
        warns.append(
            f"集中度预警：最大单票权重 {concentration['max_single_weight']:.1%} 超过 "
            f"{concentration['threshold']:.0%}，组合过度集中于单只股票（仓位随涨幅膨胀）"
        )
    exposure = profile.get("exposure")
    if exposure is not None and exposure.get("hit"):
        raise_text = next(
            (a["text"] for a in profile.get("advice") or []
             if a.get("key") == "raise_exposure"),
            "资金规模扩大前建议上调 max_order_amount/持仓数并重测容量",
        )
        warns.append(
            f"敞口上限预警：策略敞口上限（Σ 持仓数上限×单仓上限）"
            f"{_fmt_yuan(exposure['ceiling'])}，仅为期末净值 "
            f"{_fmt_yuan(exposure['final_equity'])} 的 {exposure['ratio']:.0%}"
            f"（<{exposure['threshold']:.0%}），"
            f"近 {exposure['recent_days']} 日平均仓位利用率 "
            f"{exposure['recent_utilization']:.1%}（全期 {exposure['whole_utilization']:.1%}）"
            f"——仓位上限已开始约束策略弹性；{raise_text}"
        )
    for item in profile.get("advice") or []:
        if item.get("key") == "equity_cap":
            warns.append("容量建议：" + item["text"])
    return warns


def build_capacity_warnings(
    trades: list,
    klines: dict,
    evaluations: Optional[dict] = None,
    position_sizing: str = "dynamic",
    equity_cap=None,
    snapshots: Optional[list] = None,
    exposure_ceiling=None,
) -> list:
    """容量健康度告警（自动）：即使未设 equity_cap，也在结果里明确提示
    "该结果是否含不可实现仓位"。

    - 单笔成交 vs 该股前20日日均成交额（ADV = 成交日之前 20 个交易日
      mean(Volume_股×Close)，严格不含成交当日以免前视；首日成交无历史跳过）：
      最大占比 ≥ 30% → 该笔实盘按回测价成交不现实；
    - 最大单票权重 max_single_weight > 25% → 集中度/权重随涨幅过度膨胀；
    - 敞口上限（snapshots + exposure_ceiling 均传入时）：Σ(持仓数上限×单仓上限)
      < 期末净值 50% → 仓位上限已结构性约束策略弹性，附近端/全期利用率对照；
    - dynamic 且未设 equity_cap 时命中任一 → 附设置容量上限/成交量约束的建议。

    仅在有成交且可估算 ADV 时生效；无数据静默跳过（不误报）。
    """
    return _format_capacity_warnings(build_capacity_profile(
        trades, klines, evaluations, position_sizing, equity_cap,
        snapshots=snapshots, exposure_ceiling=exposure_ceiling,
    ))


# ---------------------------------------------------------------------------
# 单笔金额上限（异常保护）：参数一致性校验 + 带数字的成因说明。
# 只做诊断，不放开上限、不改 shrink 语义、不影响回测数值。
# ---------------------------------------------------------------------------
#: 被金额上限缩量的买入占比超过该值才提示（与历史 5% 口径一致）。
AMOUNT_CAP_WARN_RATIO = 0.05


def _fmt_cap_yuan(value) -> str:
    try:
        return format(float(value), ",.0f")
    except (TypeError, ValueError):
        return str(value)


def _fmt_pct(value, digits: int = 1) -> str:
    try:
        return "%.*f%%" % (digits, float(value))
    except (TypeError, ValueError):
        return str(value)


def _amount_cap_thresholds(strategies) -> list:
    """每策略的「阈值权益」= max_order_amount / (single_open_ratio × capital_ratio)。

    与引擎开仓口径一致（单仓目标 = single_open_ratio × capital_ratio × 权益）；
    capital_ratio=1 时即 max_order_amount / single_open_ratio。按阈值升序返回，
    第一项是「最先越线」的约束来源。
    """
    out = []
    for s in strategies or []:
        try:
            moa = float(getattr(s, "max_order_amount", 0) or 0)
            ratio = float(getattr(s, "single_open_ratio", 0) or 0)
            capital = float(getattr(s, "capital_ratio", 1) or 1)
        except (TypeError, ValueError):
            continue
        if moa <= 0 or ratio <= 0 or capital <= 0:
            continue
        out.append({
            "threshold": moa / (ratio * capital),
            "name": getattr(s, "name", "") or "",
            "max_order_amount": moa,
            "single_open_ratio": ratio,
            "capital_ratio": capital,
        })
    out.sort(key=lambda item: item["threshold"])
    return out


def _first_equity_crossing(snapshots, threshold):
    """日级快照中首个 total_value > threshold 的 (日期, 权益)。"""
    for snap in _dedup_daily_by_date(list(snapshots or [])):
        try:
            value = float(snap.get("total_value"))
        except (TypeError, ValueError):
            continue
        if value > threshold:
            raw = snap.get("snap_date")
            return (str(raw)[:10] if raw else "", value)
    return None


def _floor_cap_amount(value: float) -> int:
    """建议 equity_cap 向下取整到万元，避免建议值本身仍略高于阈值。"""
    if value <= 0:
        return 0
    if value < 10000:
        return int(value)
    return int(value // 10000) * 10000


def _cap_advice(binding: dict, max_equity, position_sizing: str,
                initial_capital) -> List[str]:
    suggestions: List[str] = []
    if position_sizing == "fixed":
        try:
            fund = binding["capital_ratio"] * float(initial_capital or 0)
        except (TypeError, ValueError):
            fund = 0.0
        if fund > 0 and binding["single_open_ratio"] * fund > binding["max_order_amount"]:
            new_ratio = binding["max_order_amount"] / fund
            suggestions.append(
                "把 single_open_ratio 降到 ≤ %s（按固定策略资金 %s 元计）"
                % (_fmt_pct(new_ratio * 100, 2), _fmt_cap_yuan(fund)))
        return suggestions
    suggestions.append("把 equity_cap 设为 ≤ %s 元"
                       % _fmt_cap_yuan(_floor_cap_amount(binding["threshold"])))
    if max_equity and max_equity > 0:
        new_ratio = binding["max_order_amount"] / max_equity
        if new_ratio < binding["single_open_ratio"]:
            suggestions.append(
                "或把 single_open_ratio 降到 ≤ %s（按区间最高权益 %s 元计）"
                % (_fmt_pct(new_ratio * 100, 2), _fmt_cap_yuan(max_equity)))
    suggestions.append(
        "可选：启用参与率模型并把本次 max_order_amount 置 0，"
        "由分钟 VWAP 参与率派生单笔容量（不再按固定金额封顶）")
    return suggestions


_MINUTE_TAIL_DIRS = {"5m": ("fzline", ".lc5"), "1m": ("minline", ".lc1")}


def minute_file_tail_date(minute_root, granularity="5m"):
    """本地 ``vipdoc`` 分钟文件的最大数据日（逐文件只读最后 32 字节，秒级）。

    参与率模型只读该目录且平台不写、无自动更新入口（通达信客户端/外部工具负责
    落盘），尾部日期即「本地分钟数据实际覆盖到哪里」。取不到返回 None。
    """
    from pathlib import Path as _Path

    if not minute_root:
        return None
    sub, ext = _MINUTE_TAIL_DIRS.get(str(granularity or "5m").lower(),
                                     _MINUTE_TAIL_DIRS["5m"])
    root = _Path(str(minute_root))
    best = None
    for mkt in ("sh", "sz", "bj"):
        d = root / mkt / sub
        if not d.is_dir():
            continue
        for f in d.glob("*" + ext):
            try:
                size = f.stat().st_size
                if size < 32:
                    continue
                with open(f, "rb") as fh:
                    fh.seek(((size - 1) // 32) * 32)
                    raw = struct.unpack_from("<H", fh.read(32), 0)[0]
                md = raw % 2048  # 低 11 位 = 月*100 + 日
                day = date(raw // 2048 + 2004, md // 100, md % 100)
            except (OSError, struct.error, ValueError):
                continue  # 损坏文件/非法日期：跳过该文件
            if best is None or day > best:
                best = day
    return best


def build_participation_minute_precheck(enabled, end_date, granularity="5m",
                                        minute_root=None):
    """参与率启用时的本地分钟数据覆盖预检（只返回提示文本，不改参数与结果）。

    与单笔金额上限预检同一管道：启动即比对「本地分钟数据尾部日期」与回测截止日，
    缺失即提示先补数据或调整区间——避免白跑几小时后才发现尾部时段全部退化。
    """
    if not enabled:
        return None
    tail = minute_file_tail_date(minute_root, granularity)
    if tail is None:
        return (
            "每日参与率已启用，但未在本地分钟根目录（%s）找到 %s 分钟数据文件"
            "（%s）；区间内全部交易日将按「缺分钟切片处置」执行"
            "（fallback_open=开盘价单笔成交 / reject=顺延不成交）。"
            "请先在通达信客户端补下分钟数据，或核对 chan.backtest.minute_root 配置。"
            % (minute_root or "<未配置>", granularity,
               _MINUTE_TAIL_DIRS.get(granularity, _MINUTE_TAIL_DIRS["5m"])[0]))
    try:
        end = date.fromisoformat(str(end_date))
    except (TypeError, ValueError):
        return None  # 截止日非法另有校验管，此处不重复报
    if end <= tail:
        return None
    return (
        "每日参与率已启用，但本地通达信分钟数据（%s，%s）最新仅到 %s，"
        "晚于该日的交易日（含回测截止日 %s）将按「缺分钟切片处置」执行："
        "fallback_open=按开盘价单笔成交（旧行为）/ reject=顺延不成交。"
        "建议先用通达信客户端补下分钟数据后再跑，或将回测截止日提前至 %s。"
        % (minute_root, granularity, tail.isoformat(), end.isoformat(),
           tail.isoformat()))


def build_amount_cap_precheck(strategies, position_sizing="dynamic",
                              equity_cap=None, initial_capital=None):
    """回测启动时的参数一致性校验（只返回提示文本，不改任何参数）。"""
    thresholds = _amount_cap_thresholds(strategies)
    if not thresholds:
        return None
    binding = thresholds[0]
    thr = binding["threshold"]
    issues = []
    try:
        cap = float(equity_cap) if equity_cap not in (None, "") else None
    except (TypeError, ValueError):
        cap = None
    if cap is not None and cap > thr:
        per_order = (cap * binding["single_open_ratio"]
                     * binding["capital_ratio"])
        issues.append(
            "equity_cap %s 元 × 单仓比例 %s × 资金占比 %s = %s 元，"
            "已高于 max_order_amount %s 元（阈值权益 %s 元）"
            % (_fmt_cap_yuan(cap),
               _fmt_pct(binding["single_open_ratio"] * 100),
               _fmt_pct(binding["capital_ratio"] * 100),
               _fmt_cap_yuan(per_order),
               _fmt_cap_yuan(binding["max_order_amount"]), _fmt_cap_yuan(thr)))
    try:
        init = float(initial_capital or 0)
    except (TypeError, ValueError):
        init = 0.0
    fund = init * binding["capital_ratio"]
    if position_sizing == "fixed":
        if binding["single_open_ratio"] * fund > binding["max_order_amount"]:
            issues.append(
                "fixed 口径策略资金固定为 %s 元，单仓目标 %s 元已超过上限 %s 元"
                % (_fmt_cap_yuan(fund),
                   _fmt_cap_yuan(binding["single_open_ratio"] * fund),
                   _fmt_cap_yuan(binding["max_order_amount"])))
    elif fund > thr:
        issues.append("起始权益 %s 元已超过阈值权益 %s 元"
                      % (_fmt_cap_yuan(fund), _fmt_cap_yuan(thr)))
    if not issues:
        return None
    advice = _cap_advice(binding, fund, position_sizing, init)
    return ("单笔金额上限参数校验：" + "；".join(issues) + "。"
            + ("建议" + "，".join(advice) + "。" if advice else ""))


def _eqw_amount_cap(strategies, initial_capital):
    """等权模式的单笔硬上限（各策略取最紧）：min(max_order_amount, 比例×资金)。"""
    caps = []
    for s in strategies or []:
        raw = getattr(s, "max_order_amount", None)
        try:
            moa = float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            moa = None
        raw_pct = getattr(s, "max_order_pct_equity", None)
        try:
            pct = float(raw_pct) if raw_pct not in (None, "") else None
        except (TypeError, ValueError):
            pct = None
        try:
            fund = float(getattr(s, "capital_ratio", 1) or 1) * float(
                initial_capital or 0)
        except (TypeError, ValueError):
            fund = 0.0
        cand = moa
        if pct is not None and pct > 0 and fund > 0:
            eq_cap = pct * fund
            cand = eq_cap if cand is None else min(cand, eq_cap)
        if cand is not None and cand > 0:
            caps.append(cand)
    return min(caps) if caps else None


def _build_eqw_amount_cap_warning(strategies, execution_stats, snapshots,
                                  decisions, trades, initial_capital):
    """等权模式独立文案：只报可核对的量，不套固定名额/单仓比例推导。"""
    stats = execution_stats or {}
    buy = int(stats.get("buy_orders") or 0)
    cap = _eqw_amount_cap(strategies, initial_capital)
    if buy <= 0 or cap is None:
        return None
    evs = [d for d in decisions or [] if d.get("gate") == "order_amount_cap"]
    if not evs:
        return None
    hits = len({(d.get("bar_time"), d.get("strategy_id"), d.get("stock_code"))
                for d in evs})
    trimmed = 0.0
    for d in evs:
        msg = str(d.get("message") or "")
        actual = float(d.get("actual_value") or 0)
        if msg.startswith("等权批次"):
            trimmed += actual
            continue
        final = int(d.get("final_qty") or 0)
        requested = int(d.get("requested_qty") or 0)
        if final > 0 and requested > final:
            trimmed += (requested - final) * actual / final
    daily = _dedup_daily_by_date(list(snapshots)) if snapshots else []
    equities = []
    for snap in daily:
        try:
            equities.append(float(snap.get("total_value")))
        except (TypeError, ValueError):
            pass
    eq_first = equities[0] if equities else None
    eq_last = equities[-1] if equities else None

    def _weight(equity):
        return (cap / equity * 100.0) if equity and equity > 0 else None

    w_first, w_last = _weight(eq_first), _weight(eq_last)
    buys = []
    for t in trades or []:
        kind = getattr(getattr(t, "trade_type", None), "value",
                       getattr(t, "trade_type", None))
        if str(kind).upper() != "BUY":
            continue
        try:
            buys.append(float(getattr(t, "amount", 0) or 0))
        except (TypeError, ValueError):
            pass
    avg = (sum(buys) / len(buys)) if buys else None
    pcts = []
    for s in strategies or []:
        try:
            pcts.append(float(getattr(s, "single_position_cap_pct", 0.10)))
        except (TypeError, ValueError):
            pass
    pct_cap = max(pcts) if pcts else 0.10
    if w_first is None and w_last is None:
        binding = "权益快照缺失，无法判断单仓比例上限是否更紧"
    else:
        weights = [w for w in (w_first, w_last) if w is not None]
        binding = ("金额上限在区间两端都低于单仓上限 %.2f%%（金额上限更紧）"
                   % (pct_cap * 100)) if all(w < pct_cap * 100 for w in weights) \
            else ("单仓上限 %.2f%% 在权益低于 %s 元时更紧（此时 80 万口径不生效）"
                  % (pct_cap * 100, _fmt_cap_yuan(cap / pct_cap)))
    parts = ["等权模式单笔金额上限（%s 元）削量 %d/%d 笔买入（%.1f%%），"
             "累计削掉 %s 元"
             % (_fmt_cap_yuan(cap), hits, buy, hits * 100.0 / buy,
                _fmt_cap_yuan(trimmed))]
    if avg is not None:
        parts.append("削量后平均单笔金额 %s 元" % _fmt_cap_yuan(avg))
    if w_first is not None:
        parts.append("该上限对应最大可达到权重：首日 %.2f%%（权益 %s 元）"
                     % (w_first, _fmt_cap_yuan(eq_first)))
    if w_last is not None:
        parts.append("期末 %.2f%%（权益 %s 元）"
                     % (w_last, _fmt_cap_yuan(eq_last)))
    parts.append("单仓上限 %.2f%% 是否同时构成约束：%s" % (pct_cap * 100, binding))
    parts.append("等权模式下 cap 削量为预期行为，建议提高 max_order_amount，"
                 "或接受该上限为主要约束")
    return "；".join(parts) + "。"


def build_amount_cap_warning(strategies, execution_stats, snapshots=None,
                             position_sizing="dynamic", equity_cap=None,
                             initial_capital=None, decisions=None, trades=None):
    """把「单笔金额上限」告警变成带数字、可判断成因的说明。

    固定仓位模式（以下两种成因）：
    - 区间内权益越过阈值权益 → 固定上限 vs 复利后权益错配（复利越过）；
    - 权益从未越过阈值却高频缩量 → 订单金额本身异常。
    等权模式（``unlimited_equal_weight_enabled``）：单仓为「可用资金 ÷ N」再由
    ``single_position_cap_pct`` 封顶，``single_open_ratio`` 不参与定量，改走独立
    文案（削量笔数/占比、累计削量、削后均单、cap 对应最大权重、10% 是否更紧），
    不使用阈值权益/单仓比例推导。
    仅说明，不改变 shrink/拒单语义与回测数值。
    """
    stats = execution_stats or {}
    if any(bool(getattr(s, "unlimited_equal_weight_enabled", False))
           for s in strategies or []):
        return _build_eqw_amount_cap_warning(
            strategies, stats, snapshots, decisions, trades, initial_capital)
    buy = int(stats.get("buy_orders") or 0)
    hits = int(stats.get("amount_cap_hits") or 0)
    thresholds = _amount_cap_thresholds(strategies)
    if buy <= 0 or not thresholds:
        return None
    binding = thresholds[0]
    thr = binding["threshold"]
    pct = hits * 100.0 / buy
    try:
        cap = float(equity_cap) if equity_cap not in (None, "") else None
    except (TypeError, ValueError):
        cap = None
    inconsistent = cap is not None and cap > thr
    daily = _dedup_daily_by_date(list(snapshots)) if snapshots else []
    crossing = _first_equity_crossing(daily, thr) if daily else None
    max_equity = None
    first_date = ""
    if daily:
        values = []
        for snap in daily:
            try:
                values.append(float(snap.get("total_value")))
            except (TypeError, ValueError):
                pass
        max_equity = max(values) if values else None
        first_raw = daily[0].get("snap_date")
        first_date = str(first_raw)[:10] if first_raw else ""
    # 无缩量且参数一致 → 无需告警；有缩量但占比很低且未越线 → 保持原静默。
    if hits <= 0 and not inconsistent:
        return None
    if not (inconsistent or crossing or hits / buy > AMOUNT_CAP_WARN_RATIO):
        return None

    if hits > 0:
        head = ("单笔金额上限（异常保护）触发 %d/%d 笔买入（%.1f%% > %.1f%%）"
                % (hits, buy, pct, AMOUNT_CAP_WARN_RATIO * 100))
    else:
        head = "单笔金额上限参数不一致（本轮未实际触发缩量）"
    params = ("%s：max_order_amount %s 元 ÷ (单仓比例 %s × 资金占比 %s) = "
              "阈值权益 %s 元"
              % (head, _fmt_cap_yuan(binding["max_order_amount"]),
                 _fmt_pct(binding["single_open_ratio"] * 100),
                 _fmt_pct(binding["capital_ratio"] * 100), _fmt_cap_yuan(thr)))

    try:
        init = float(initial_capital or 0)
    except (TypeError, ValueError):
        init = 0.0
    fixed_fund = binding["capital_ratio"] * init
    if hits <= 0:
        cause = ("本轮没有订单实际被缩量（可能受现金/持仓约束），但按当前参数，"
                 "任何超过阈值权益的开仓都会先被压到上限")
        advice = _cap_advice(binding, max_equity, position_sizing, init)
    elif position_sizing == "fixed":
        cause = ("fixed 口径下策略资金固定为 %s 元，单仓目标 %s 元超过上限，"
                 "属参数本身超限（不随权益增长）"
                 % (_fmt_cap_yuan(fixed_fund),
                    _fmt_cap_yuan(fixed_fund * binding["single_open_ratio"])))
        advice = _cap_advice(binding, None, position_sizing, init)
    elif crossing:
        date_text, value = crossing
        if first_date and date_text == first_date:
            cause = ("区间起始权益 %s 元已超过阈值（起始即越线），"
                     "此后开仓目标持续被压缩到上限" % _fmt_cap_yuan(value))
        else:
            cause = ("区间内权益 %s 首次达到 %s 元越过阈值（复利增长），"
                     "此后开仓目标持续被压缩到上限"
                     % (date_text or "（日期缺失）", _fmt_cap_yuan(value)))
        advice = _cap_advice(binding, max_equity, position_sizing, init)
    else:
        if max_equity is not None:
            cause = ("区间内权益最高仅 %s 元、未越过阈值，说明订单金额本身异常"
                     "（价格/数量或公式下单价异常），请检查数据与下单参数，"
                     "而非上调 max_order_amount" % _fmt_cap_yuan(max_equity))
        else:
            cause = ("区间内无权益快照可判断，但上限高频触发，"
                     "请检查订单金额（价格/数量）与参数口径")
        advice = ["检查订单金额（价格/数量）与公式下单价是否异常"]

    cap_note = ""
    if cap is not None and cap > thr:
        per_order = cap * binding["single_open_ratio"] * binding["capital_ratio"]
        cap_note = ("；当前 equity_cap %s 元 × 单仓比例 %s × 资金占比 %s = %s 元，"
                    "仍高于上限（参数不一致）"
                    % (_fmt_cap_yuan(cap),
                       _fmt_pct(binding["single_open_ratio"] * 100),
                       _fmt_pct(binding["capital_ratio"] * 100),
                       _fmt_cap_yuan(per_order)))
    tail = ("建议" + "，".join(advice) + "。") if advice else ""
    return params + "；" + cause + cap_note + "。" + tail


#: 运行中回测的进度表（record_id → {pct, elapsed_seconds, eta_seconds, updated_at}）。
#: 只服务「进行中」展示：``_serialize_record`` 仅在 status=running 时输出该字段，
#: 回测结束即不再可见，因此不落库（旧 progress 列已随迁移 f7a8b9c0d1e2 删除）。
_RUN_PROGRESS: dict = {}
_RUN_PROGRESS_LOCK = threading.Lock()
#: 当前主链路正在运行的 record_id 与起始单调时钟（供「基础回测进度条」独立轮询）。
_ACTIVE_RUN_ID: Optional[int] = None
_ACTIVE_STARTED: Optional[float] = None


def _begin_run_progress(record_id, name: str = "") -> None:
    """回测记录落库即登记进度，引擎启动前的取数/缓存阶段也有进度可看。

    首次登记即记下 ``_ACTIVE_STARTED``：数据准备阶段（K 线拉取 / 公式计算，
    真机曾耗 788.5s）尚无引擎 on_progress 回调，读秒由 ``active_run_progress``
    按该时钟实时计算，不再恒显 0.0s 造成「卡住」误判。
    """
    global _ACTIVE_RUN_ID, _ACTIVE_STARTED
    now = datetime.now()
    with _RUN_PROGRESS_LOCK:
        _ACTIVE_RUN_ID = int(record_id)
        _ACTIVE_STARTED = time.monotonic()
        _RUN_PROGRESS[int(record_id)] = {
            "record_id": int(record_id),
            "name": str(name or ""),
            "pct": 0,
            "stage": "数据准备与信号缓存",
            "elapsed_seconds": 0.0,
            "eta_seconds": 0.0,
            "updated_at": now.isoformat(timespec="seconds"),
        }


def _set_run_stage(record_id, stage: str) -> None:
    """仅更新准备阶段文案（不改 pct，避免进入引擎后百分比回跳）。"""
    with _RUN_PROGRESS_LOCK:
        payload = _RUN_PROGRESS.get(int(record_id))
        if payload is None:
            return
        payload["stage"] = str(stage)
        if _ACTIVE_STARTED is not None:
            payload["elapsed_seconds"] = round(
                time.monotonic() - _ACTIVE_STARTED, 1)
        payload["updated_at"] = datetime.now().isoformat(timespec="seconds")


def _set_run_progress(record_id, pct: int, started: float,
                      stage: Optional[str] = None) -> None:
    """更新进程内进度（引擎 on_progress 回调，约 100 次/回测）。"""
    elapsed = time.monotonic() - started
    now = datetime.now()
    payload = {
        "pct": int(pct),
        "elapsed_seconds": round(elapsed, 1),
        "eta_seconds": (
            round(elapsed / pct * (100 - pct), 1) if pct > 0 and pct < 100 else 0.0
        ),
        "updated_at": now.isoformat(timespec="seconds"),
    }
    if stage:
        payload["stage"] = stage
    with _RUN_PROGRESS_LOCK:
        old = _RUN_PROGRESS.get(int(record_id)) or {}
        payload.setdefault("record_id", int(record_id))
        payload.setdefault("name", old.get("name", ""))
        payload.setdefault("stage", old.get("stage", ""))
        _RUN_PROGRESS[int(record_id)] = payload


def _clear_run_progress(record_id) -> None:
    """回测结束清理进程内进度，避免下一次轮询读到过期状态。"""
    global _ACTIVE_RUN_ID, _ACTIVE_STARTED
    rid = int(record_id)
    with _RUN_PROGRESS_LOCK:
        _RUN_PROGRESS.pop(rid, None)
        if _ACTIVE_RUN_ID == rid:
            _ACTIVE_RUN_ID = None
            _ACTIVE_STARTED = None


def active_run_progress() -> dict:
    """当前运行中的基础回测进度快照（供 POST 同步等待时的进度弹窗轮询）。

    与续跑进度 ``get_resume_progress`` 分离：基础回测 POST 保持同步返回契约，
    前端在等待 POST 期间轮询本接口即可获得阶段/百分比/已用/预计剩余。
    读秒按 ``_ACTIVE_STARTED`` 实时计算，与是否有引擎回调解耦。
    """
    with _RUN_PROGRESS_LOCK:
        rid = _ACTIVE_RUN_ID
        payload = dict(_RUN_PROGRESS.get(int(rid))) if rid is not None else None
        started = _ACTIVE_STARTED
    if not payload:
        return {"status": "idle", "record_id": None, "name": "", "pct": 0,
                "stage": "", "elapsed_seconds": 0.0, "eta_seconds": 0.0}
    if started is not None:
        payload["elapsed_seconds"] = round(
            max(float(payload.get("elapsed_seconds") or 0.0),
                time.monotonic() - started), 1)
    return {"status": "running", **payload}


def _mark_run_stage(record_id, stage: str) -> None:
    """回测引擎跑完进入收尾派生分析：进度条保持 100%，附加阶段说明。

    状态仍为 running（尚未翻 completed），前端据此显示「运行中 100% · 派生分析」，
    不会出现记录先变已完成、分析结果后到的空窗。
    """
    now = datetime.now()
    with _RUN_PROGRESS_LOCK:
        payload = dict(_RUN_PROGRESS.get(int(record_id)) or {
            "pct": 100, "elapsed_seconds": 0.0, "eta_seconds": 0.0,
        })
        payload["pct"] = 100
        payload["eta_seconds"] = 0.0
        payload["stage"] = stage
        payload["updated_at"] = now.isoformat(timespec="seconds")
        _RUN_PROGRESS[int(record_id)] = payload


def run_progress(record_id) -> Optional[dict]:
    """取运行中回测的进度快照（无记录返回 None）。"""
    with _RUN_PROGRESS_LOCK:
        payload = _RUN_PROGRESS.get(int(record_id))
        return dict(payload) if payload else None


def run_backtest(db: Session, ps: PortfolioStrategy, req,
                 param_overrides: Optional[dict] = None,
                 walk_forward_run_id: Optional[int] = None,
                 param_perturb_run_id: Optional[int] = None) -> dict:
    """回测主链路（从路由 _run_backtest_locked 迁入）。

    安全防护 preflight（2026-11-28）：critical 安全问题阻拦新回测启动。
    前置：路由层已保证 ps 非 None、日期合法、已持并发锁。
    内部：写 record(running) → assemble → build_klines → build_signal_cache →
          build_benchmark_data → 空行情保护 → engine.run →
          _persist_result → 标 completed → 返回 {record_id, trades_count,
          snapshots_count, evaluations}。
    异常：标 record(failed) + re-raise（路由层全局异常处理器兜底转 {code:500}，
          与现状一致——原 _run_backtest_locked 也是 raise 出去）。

    param_overrides（P2b 参数微扰，可选，默认 None 行为不变）：
    {子策略数值字段: 乘性因子}，各子策略按自身基准值缩放（int 字段按因子
    方向 floor/ceil 且 ≥1）。先 expunge 脱管再改值——db.commit() 不会把
    扰动值 flush 回 strategies 表，扰动仅作用于本轮内存装配。

    返回纯 dict（不经 ok() 包装，由路由层统一 ok()）。
    """
    # 实盘占用（2026-12-25 18:23 事故）：会话 running 期间禁止回测抢 TQ 取数。
    # 必须在写 record / 任何 TQ 调用之前拒绝，返回可读原因（路由转 409），
    # 不落一条注定失败的记录，也不进入取数。
    _live_busy = live_tq_occupancy_reason()
    if _live_busy:
        logger.warning("回测被实盘占用拒绝：%s", _live_busy)
        return {"status": "failed", "error": _live_busy}
    # 安全防护 preflight（2026-11-28）：critical 安全问题阻拦新回测
    from core.services.security_guard import security_preflight
    _sec_err = security_preflight(db)
    if _sec_err is not None:
        # 必须落日志：本分支不写 record，若只回 dict 使用者会看到「点发起后毫无反应」
        logger.warning("回测被安全防护 preflight 拒绝：%s", _sec_err[1])
        return {"status": "failed", "error": _sec_err[1]}
    # 退出模式校验提前到取数/写库之前（2026-12-22）：非法值或 signal/hybrid 缺
    # time_stop_bars 一律 ValueError（路由层转 400），不落 running 记录。
    # 与多组合/walk-forward/参数微扰共用同一份校验，错误文案保持一致。
    _exit_mode_req = getattr(req, "exit_mode", "live") or "live"
    _req_bars = getattr(req, "time_stop_bars", None)
    _exit_mode_err = validate_exit_mode_fields(_exit_mode_req, _req_bars)
    if _exit_mode_err:
        raise ValueError(_exit_mode_err)
    strategies = (
        db.query(Strategy)
        .filter_by(portfolio_id=ps.id)
        .order_by(Strategy.id)
        .all()
    )
    if param_overrides:
        for s in strategies:
            db.expunge(s)
            for field, factor in param_overrides.items():
                base = getattr(s, field, None)
                if base is None:
                    continue
                if isinstance(base, bool):
                    continue
                if isinstance(base, int):
                    scaled = base * factor
                    v = math.floor(scaled) if factor < 1 else math.ceil(scaled)
                    setattr(s, field, max(1, int(v)))
                elif isinstance(base, Decimal):
                    setattr(s, field, clamp_perturbed_value(field, base * Decimal(str(factor))))
                else:
                    setattr(s, field, clamp_perturbed_value(field, base * factor))

    # P0-1（2026-11-23）：回测启动触发一次公司行为漏记检测。后台线程执行、
    # 只写 corporate_action_diagnostics，失败只告警，绝不阻断/拖慢主链路。
    try:
        from core.services.data_observability import trigger_auto_audit
        from core.services.corporate_action_sync import resolve_backfill_codes

        pool_ids = sorted(set(portfolio_pool_ids(db, ps))
                          | {s.stock_pool_id for s in strategies if s.stock_pool_id})
        if pool_ids:
            scope = resolve_backfill_codes(db, pool_ids=pool_ids)
            trigger_auto_audit(scope.get("codes") or [], reason="backtest_start")
    except Exception:  # noqa: BLE001 — 观测触发失败不影响回测
        logger.warning("回测启动自动审计触发失败（忽略，不影响回测）", exc_info=True)

    # 策略级单笔最大买入金额 run 级覆盖（None=跟随各策略配置）：
    # 仅在内存里改策略对象的 max_order_amount，先脱管再赋值（后续 db.commit()
    # 不会把覆盖值 flush 回 strategies 表）。仅本次回测生效，不落任何持久配置。
    # 0=本次不限额（引擎按 >0 才封顶，0 等价于 None 的旧行为）。
    _moa_override = getattr(req, "max_order_amount", None)
    if _moa_override is not None:
        try:
            _moa_value = float(_moa_override)
        except (TypeError, ValueError):
            _moa_value = None
        if _moa_value is not None:
            for s in strategies:
                if s in db:
                    db.expunge(s)
                s.max_order_amount = _moa_value

    # 复权模式：读请求参数，非法值回退 exact（2026-11-22 起的生产默认）
    dividend_mode = getattr(req, "dividend_mode", "exact") or "exact"
    if dividend_mode not in DIVIDEND_MODES:
        dividend_mode = "exact"
    # dual：信号统一不复权（与实盘/桥 /quote 同口径），引擎执行/记账走后复权
    # （历史兼容档，只为旧记录可读；新跑请用 exact）。
    if dividend_mode == "dual":
        accounting_mode, signal_mode = "back", "none"
    else:
        accounting_mode = signal_mode = dividend_mode

    # 每日参与率 × 复权口径互斥（2026-12-25）：参与率的切片价来自**原始分钟文件**
    # （.lc1/.lc5 恒为不复权），而 prev_close 来自本次回测的复权 K 线；front/back/
    # dual 会把「前收」与「成交价」放进两个价格空间——脏根上下限（前收×0.5、
    # 前收×(1+涨跌停)）、涨跌停夹取、冲击成本参与率全部错配且不会报错。
    # 故参与率开启时只允许 exact；非 exact 在取数/落库之前直接拒绝（路由层转 400），
    # 绝不静默按错配口径跑出一份看似正常的账面结果。
    _p_cfg = resolve_participation(req, ps)
    if _p_cfg["enabled"] and getattr(req, "capacity_model", None) == "sqrt":
        raise ValueError(
            "capacity_model=sqrt 与每日参与率二选一，不可同时开启："
            "请关闭每日参与率（本次 daily_participation_enabled=false），"
            "或把容量模型设为 linear")
    if _p_cfg["enabled"] and dividend_mode != "exact":
        raise ValueError(
            "每日参与率模型只支持 dividend_mode=exact（不复权真实价 + 公司行为记账）："
            "参与率按原始分钟成交价切片，而 %s 复权 K 线给出的前收不在同一价格空间，"
            "脏根过滤/涨跌停校验/冲击成本会全部错配。请改用 exact 重跑，"
            "或关闭「每日参与率」开关（回退常规成交）" % dividend_mode)

    # B6 考核口径：读请求参数，非法值回退 absolute（保持默认行为 + 防脏数据）
    evaluation_profile = getattr(req, "evaluation_profile", "absolute") or "absolute"
    if evaluation_profile not in ACCEPTANCE_PROFILES:
        evaluation_profile = "absolute"

    # C7 IS/OOS 采纳门槛（默认关）：读请求参数，非法 ratio 回退 0.5
    is_oos_gate_enabled = bool(getattr(req, "is_oos_gate_enabled", False))
    try:
        oos_gate_min_ratio = float(getattr(req, "oos_gate_min_ratio", 0.5) or 0.5)
    except (TypeError, ValueError):
        oos_gate_min_ratio = 0.5
    # 费用预留（run 级可选，默认关）：买入审批含佣金防现金为负
    # 原始值单独留存：None=调用方未下发（API 缺省 False），用于快照口径来源
    _fee_reserve_req = getattr(req, "fee_reserve_enabled", None)
    fee_reserve_enabled = bool(_fee_reserve_req)
    # 可转债 run 级开关（默认关，仅回测生效）：T+0 回转 / 10 张取整
    bond_t0_enabled = bool(getattr(req, "bond_t0_enabled", False))
    bond_lot_enabled = bool(getattr(req, "bond_lot_enabled", False))
    # 自适应滑点 run 级覆盖（None=用组合默认；显式 bool/coef 临时覆盖不改组合）
    adaptive_slippage_enabled = getattr(req, "adaptive_slippage_enabled", None)
    slippage_impact_coef = getattr(req, "slippage_impact_coef", None)
    # 成交量约束 run 级覆盖（None=用组合默认）
    volume_limit_enabled = getattr(req, "volume_limit_enabled", None)
    volume_limit_ratio = getattr(req, "volume_limit_ratio", None)
    # 容量上限 run 级覆盖（None=用组合默认）
    equity_cap = getattr(req, "equity_cap", None)
    # 上限处理模式 run 级覆盖（None=跟随组合 JSON 配置；组合侧缺省 cap，旧行为）
    _ec_mode_req = getattr(req, "equity_cap_mode", None)
    equity_cap_mode = (
        _ec_mode_req if _ec_mode_req in ("cap", "distribute")
        else portfolio_settings.get_equity_cap_mode(ps.id)
    )
    # 层 1 容量模型 run 级覆盖（None/非法 → linear=旧口径，结果逐位一致）。
    # 版本串写入 params_snapshot；k 变化也会改变结果数值。
    _cap_model_req = getattr(req, "capacity_model", None)
    capacity_model = _cap_model_req if _cap_model_req in ("linear", "sqrt") else "linear"
    capacity_params = resolve_capacity_effective(req, ps)
    capacity_version = "v1"
    if capacity_model == "sqrt":
        capacity_version = capacity_version_of(
            "sqrt",
            daily_small=capacity_params["capacity_daily_ratio_small"],
            daily_large=capacity_params["capacity_daily_ratio_large"],
            five_day_small=capacity_params["capacity_5d_ratio_small"],
            five_day_large=capacity_params["capacity_5d_ratio_large"],
            impact_k=capacity_params["capacity_impact_k"],
            impact_base=capacity_params["capacity_impact_base"],
            impact_cap=capacity_params["capacity_impact_cap"],
            ttl_days=capacity_params["capacity_slice_ttl_bars"],
            volume_caliber=capacity_params["capacity_volume_caliber"],
        )
    # 日末 peak 保护（默认关；纯 1d 行为不变）
    daily_close_peak_enabled = bool(
        getattr(req, "daily_close_peak_enabled", False)
    )
    # 日内亏损熔断分母口径（run 级覆盖，None=跟随组合；组合默认 equity）
    _basis_req = getattr(req, "daily_loss_basis", None)
    daily_loss_basis = _basis_req if _basis_req in ("equity", "initial") else (
        getattr(ps, "daily_loss_basis", None) or "equity"
    )
    # 回测退出模式（run 级，默认 live）：合法性已在入口处校验，这里只取生效值。
    exit_mode = _exit_mode_req
    time_stop_bars = _req_bars
    # 快照用的生效值：组合默认 or run 级覆盖（fee_reserve 仅 run 级）
    eff_adaptive = (
        bool(adaptive_slippage_enabled)
        if adaptive_slippage_enabled is not None
        else bool(getattr(ps, "adaptive_slippage_enabled", False))
    )
    eff_impact_coef = (
        slippage_impact_coef
        if slippage_impact_coef is not None
        else getattr(ps, "slippage_impact_coef", None)
    )

    # 市场多空门控（2026-11-18）：run 级三态覆盖（None=跟随组合配置）。
    # 语义只禁开仓/加仓，持仓不强平（CLOSE/REDUCE/风控卖出不受影响）。
    # 在写 record 之前构建：取数/公式失败 → ValueError（路由层转 HTTP 400），
    # 不产生一条"已创建但必然失败"的 running 记录。
    _gate_req = getattr(req, "market_gate_enabled", None)
    gate_enabled = gate_enabled_for(ps, strategies, _gate_req)
    gate_tracker = build_gate_tracker(
        ps, req.start_date, req.end_date, enabled=gate_enabled)
    gate_snapshot = gate_summary(gate_tracker, ps)

    # 行业层决策数据（2026-11-22）：组合开关全关时不取数、不注入 → 行为逐位不变。
    # 取数失败/行业不足 300 根由 build_industry_tracker 内部 fail-open（error tracker），
    # 门控查询返回 None → 放行并留 WARNING + 决策事件。
    _industry_settings = portfolio_settings.get_industry_settings(ps.id)
    # run 级临时覆盖（仅本次回测生效，不落盘；None=跟随组合配置）
    _industry_settings = portfolio_settings.apply_industry_overrides(
        _industry_settings, getattr(req, "industry_settings", None))
    industry_tracker = (
        build_industry_tracker(req.start_date, req.end_date)
        if portfolio_settings.industry_data_needed(_industry_settings) else None
    )

    # 公司行为（J1/J2，2026-11-18）：组合开关默认关。关闭时不读事件表、不注入
    # timeline、只写显式否定值——回测执行路径与改动前逐字一致。
    # J4 exact 档（opt-in）：不复权价空间必须配显式公司行为，故强制启用事件表
    # （事件为空时等价于纯不复权，快照 event_count=0 可辨识）。
    exact_mode = dividend_mode == "exact"
    ca_enabled = bool(getattr(ps, "corporate_actions_enabled", False)) or exact_mode
    ca_timeline = (
        build_corporate_timeline(db, req.start_date, req.end_date)
        if ca_enabled else None
    )
    ca_snapshot = {
        "version": CORPORATE_ACTION_VERSION,
        "enabled": ca_enabled,
        "forced_by_exact_mode": exact_mode,
        "dividend_reinvest_enabled": (
            bool(getattr(ps, "dividend_reinvest_enabled", False)) if ca_enabled else False),
        "suspension_dispose_days": (
            int(getattr(ps, "suspension_dispose_days", 0) or 0) if ca_enabled else 0),
        "delist_force_close_enabled": (
            bool(getattr(ps, "delist_force_close_enabled", False)) if ca_enabled else False),
        "event_count": len(ca_timeline) if ca_timeline is not None else 0,
        "events_digest": (
            ca_timeline.digest() if ca_timeline is not None and len(ca_timeline) else None),
    }
    # 回填缺口显式标记（2026-11-22）：池内未同步过的票不得静默按「无除权」处理。
    ca_missing = _corporate_missing_codes(ps, db, ca_enabled)
    ca_snapshot["missing_count"] = len(ca_missing)
    ca_snapshot["missing_codes"] = ca_missing[:50]
    ca_snapshot["coverage_status"] = (
        "corporate_actions_missing" if ca_missing else "complete")

    # 时点股票池（J7，默认关）：关闭时 timeline=None、选股范围仍是当前成分，
    # 引擎侧 portfolio.pool_timeline 不注入 → 闸门第一行返回，行为逐字不变。
    # run 级显式覆盖优先（None=跟随组合），快照记来源便于对照。
    pit_enabled = resolve_pool_pit_enabled(ps, req)
    pit_timeline = build_pool_timeline(db, ps, req.end_date) if pit_enabled else None
    # PIT 信号域：历史全域（当前成分 ∪ 成员表历史 ∪ 序列池历史期）。装配层用它
    # 放宽 ctx.stock_pool、信号层用它算公式、取数层用它拉行情，三处同口径。
    # 默认 None（PIT 关闭）时三处行为逐字不变。
    _signal_universe = (
        set(_pool_stocks(ps, db, include_historical=True))
        if pit_enabled else None)
    pit_snapshot = build_pool_pit_snapshot(
        db, ps, req, pit_enabled, pit_timeline, _signal_universe)

    # 执行档位（N1，默认 legacy = 旧成交口径）：展开为逐开关并写入快照/指纹。
    _exec_overrides = {
        "partial_fill_enabled": getattr(req, "partial_fill_enabled", None),
        "first_bar_no_fill": getattr(req, "first_bar_no_fill", None),
    }
    exec_flags = expand_profile(
        getattr(req, "execution_profile", None), _exec_overrides)
    # 流动性口径（2026-12-05）：run 级显式 > 组合级默认 > same_day_bar（旧行为）。
    # 展开进 run_options 与快照同口径，来源写快照便于审计。
    liquidity_caliber, liquidity_caliber_source = resolve_liquidity_caliber(req, ps)
    exec_flags["liquidity_caliber"] = liquidity_caliber
    exec_flags["liquidity_caliber_source"] = liquidity_caliber_source
    # 滑点分母口径（2026-12-05）：与流动性口径独立，run 级显式 > 组合级 > 旧行为。
    slippage_caliber, slippage_caliber_source = resolve_slippage_caliber(req, ps)
    exec_flags["slippage_caliber"] = slippage_caliber
    exec_flags["slippage_caliber_source"] = slippage_caliber_source
    # 随机滑点（可选压力测试增量，2026-12-09）：默认 0bps=关闭，写入 0 不改变
    # 撮合行为；显式正数才启用单边不利抖动 + 金额收敛复核。
    _stoch_bps, _stoch_seed = resolve_stochastic_slippage(
        (load_config() or {}).get("backtest") or {}, req)
    exec_flags["stochastic_slippage_bps"] = float(_stoch_bps)
    exec_flags["stochastic_seed"] = _stoch_seed
    # 限价成交模型（2026-11-25）：默认不写入 → run_options 与改动前逐字一致；
    # 显式开启才让下一根 bar 的 low/high 穿越委托价才成交，否则顺延。
    if bool(getattr(req, "limit_fill_enabled", False)):
        exec_flags["limit_fill_enabled"] = True
    _exec_realistic = exec_flags["profile"] == PROFILE_REALISTIC
    # 2026-12-23（死链修复）：profile 只对「调用方未显式下发」的字段补默认值。
    # 原实现无条件把 run 级 volume/adaptive 改成 True/0.10，导致弹窗显式下发的
    # 3% 或关闭态被静默丢弃。显式值现在优先；补了哪些字段写快照供审计。
    # 只影响新发起回测：历史记录已落库，不回放。
    _profile_defaults_applied: List[str] = []
    if _exec_realistic:
        if adaptive_slippage_enabled is None:
            eff_adaptive = True
            _profile_defaults_applied.append("adaptive_slippage_enabled")
        if volume_limit_enabled is None:
            volume_limit_enabled = True
            _profile_defaults_applied.append("volume_limit_enabled")
        if volume_limit_ratio is None:
            volume_limit_ratio = DEFAULT_VOLUME_LIMIT_RATIO
            _profile_defaults_applied.append("volume_limit_ratio")
        daily_close_peak_enabled = True
    # 2026-12-18 口径对齐：单条回测的 run 级覆盖/组合生效值写回执行快照展开字典，
    # 避免 profile=legacy 但 volume/adaptive 实际已开时快照仍显示全关。仅动快照，
    # 不改撮合（run_options 里这几键引擎本就不消费）。
    _eff_volume = (
        bool(volume_limit_enabled)
        if volume_limit_enabled is not None
        else bool(getattr(ps, "volume_limit_enabled", False))
    )
    _eff_volume_ratio = (
        volume_limit_ratio
        if volume_limit_ratio is not None
        else getattr(ps, "volume_limit_ratio", None)
    )
    # 2026-12-24：自适应滑点关闭时该系数不被引擎消费（订单/净值不变），快照
    # 恒记 None，避免「自适应已关却写着 3% 冲击系数」误导跨记录比较。
    # 闸门放在 realistic 档补默认之后，档位强制开启时系数仍照实冻结。
    if not eff_adaptive:
        eff_impact_coef = None
    # 成本口径来源冻结（2026-12-24）：费用预留 / 自适应滑点 / 成交量约束三项决定
    # 成交与费用，是最容易在入口之间静默分叉的一组开关（单跑弹窗恒显式下发，
    # WF/PP 子回测曾经不带 → fee_reserve 回落 False、另两项回落组合）。这里把
    # 「哪个入口（single/walk_forward/param_perturb）+ 每项生效值与来源」写进快照，
    # 使跨入口对照时可判定差异是参数造成的还是成本口径造成的。
    _cost_fields = getattr(req, "model_fields_set", None)

    def _cost_source(name: str, value) -> str:
        # None=未下发：fee_reserve 无组合级列（API 缺省 False），其余跟随组合
        if value is None:
            return "default" if name == "fee_reserve_enabled" else "portfolio"
        if isinstance(_cost_fields, (set, frozenset)) and name not in _cost_fields:
            return "default"  # pydantic 未显式下发 → 走 API 缺省值
        return "run"

    cost_caliber = {
        "version": COST_CALIBER_VERSION,
        "entry_point": getattr(req, "entry_point", "single"),
        "fee_reserve_enabled": {
            "value": fee_reserve_enabled,
            "source": _cost_source("fee_reserve_enabled", _fee_reserve_req),
        },
        "adaptive_slippage_enabled": {
            "value": eff_adaptive,
            "source": _cost_source("adaptive_slippage_enabled", adaptive_slippage_enabled),
        },
        "slippage_impact_coef": {
            "value": float(eff_impact_coef) if eff_impact_coef is not None else None,
            "source": _cost_source("slippage_impact_coef", slippage_impact_coef),
        },
        "volume_limit_enabled": {
            "value": _eff_volume,
            "source": _cost_source("volume_limit_enabled", volume_limit_enabled),
        },
        "volume_limit_ratio": {
            "value": float(_eff_volume_ratio) if _eff_volume_ratio is not None else None,
            "source": _cost_source("volume_limit_ratio", volume_limit_ratio),
        },
    }
    exec_flags = overlay_effective_flags(
        exec_flags,
        price_limit_check_enabled=bool(getattr(ps, "price_limit_check_enabled", True)),
        volume_limit_enabled=_eff_volume,
        volume_limit_ratio=_eff_volume_ratio,
        adaptive_slippage_enabled=eff_adaptive,
        daily_close_peak_enabled=daily_close_peak_enabled,
    )
    exec_snapshot = snapshot_payload(exec_flags)
    # 每日参与率模型参数冻结（2026-12-23，默认关闭）：与旧快照的唯一差别是多一个
    # "participation" 键；关闭时 enabled=False 且指明「撮合未使用」，便于审计对照。
    _p_snapshot = resolve_participation(req, ps)
    _p_snapshot["model_version"] = PARTICIPATION_MODEL_VERSION
    _p_snapshot["minute_root"] = (
        resolve_minute_root() if _p_snapshot["enabled"] else None)

    # 写 record（running）
    _params_snapshot_text = build_params_snapshot(
        ps, dividend_mode=dividend_mode,
            stock_pool_ids=portfolio_pool_ids(db, ps),
            fee_reserve_enabled=fee_reserve_enabled,
            bond_t0_enabled=bond_t0_enabled,
            bond_lot_enabled=bond_lot_enabled,
            adaptive_slippage_enabled=eff_adaptive,
            slippage_impact_coef=eff_impact_coef,
            volume_limit_enabled=volume_limit_enabled,
            volume_limit_ratio=volume_limit_ratio,
            equity_cap=equity_cap,
            equity_cap_mode=equity_cap_mode,
            capacity_model_version=capacity_version,
            liquidity_caliber=liquidity_caliber,
            liquidity_caliber_source=liquidity_caliber_source,
            slippage_caliber=slippage_caliber,
            slippage_caliber_source=slippage_caliber_source,
            daily_close_peak_enabled=daily_close_peak_enabled,
            daily_loss_basis=daily_loss_basis,
            exit_mode=exit_mode,
            time_stop_bars=time_stop_bars,
            cost_caliber=cost_caliber,
            stochastic_slippage_bps=_stoch_bps,
            stochastic_seed=_stoch_seed,
            data_start=req.start_date,
            # 策略级参数（含 param_overrides 微扰后的实际生效值）与池成分一并冻结：
            # 仅凭组合级字段无法复现/解释本记录。
            strategies=strategies,
            stock_pool_codes=pool_composition(ps, db),
            market_gate_enabled=gate_enabled,
            gate_summary=gate_snapshot,
            corporate_actions=ca_snapshot,
            pool_timeline=pit_snapshot,
            execution=exec_snapshot,
            open_rank=build_open_rank_snapshot(_industry_settings),
            # 2026-12-23：realistic 档补默认的字段清单（空=无补齐，全部来自调用方/组合）
            profile_defaults_applied=_profile_defaults_applied,
    )
    # build_params_snapshot 返回 JSON 字符串（列是 JSON 文本）→ 解析后补参与率块再序列化
    try:
        _params_dict = json.loads(_params_snapshot_text) or {}
    except (TypeError, ValueError):
        _params_dict = {}
    _params_dict["participation"] = _p_snapshot
    _params_snapshot = json.dumps(_params_dict, ensure_ascii=False, default=str)
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id,
        name=req.name,
        start_date=req.start_date,
        end_date=req.end_date,
        status="running",
        params_snapshot=_params_snapshot,
        evaluation_profile=evaluation_profile,
        is_oos_gate_enabled=is_oos_gate_enabled,
        oos_gate_min_ratio=oos_gate_min_ratio,
        # 批量任务子回测归属在创建时写入（而非事后关联）：run_backtest 内部多次
        # commit，事后关联存在崩溃窗口——一旦中断，record 关联字段恒 NULL，
        # 主列表过滤失效（孤儿子回测泄漏到主列表）。
        walk_forward_run_id=walk_forward_run_id,
        param_perturb_run_id=param_perturb_run_id,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    record_id = rec.id
    # 基础回测进度条：落库即登记 0%「数据准备与信号缓存」，POST 等待期可轮询
    _begin_run_progress(record_id, req.name)
    # K1 协作式取消：登记取消令牌（API 取消接口按 record_id 置位，
    # 数据准备各重阶段与引擎逐 bar 均检查）
    cancel_event = backtest_cancel.register([record_id])

    def _check_prep_cancel(stage_name: str) -> bool:
        """数据准备阶段协作式取消：避免取消请求一直等到 13 分钟取数/公式算完才生效。

        与引擎内取消同口径：只标 canceled、不落部分成交/快照/评估；
        finally 负责释放取消令牌与清理进度表。
        """
        if not cancel_event.is_set():
            return False
        rec.status = "canceled"
        rec.error_message = "用户取消：%s（尚未进入逐bar撮合）" % stage_name
        rec.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        _log_timing(f"[回测#{record_id}] 用户取消（{stage_name}），已中止")
        return True

    # 单笔金额上限参数一致性校验（启动即告警；只写日志，不改参数与结果）。
    try:
        _cap_precheck = build_amount_cap_precheck(
            strategies, getattr(ps, "position_sizing", "dynamic"),
            equity_cap, getattr(ps, "initial_capital", None))
        if _cap_precheck:
            logger.warning("[回测#%s] %s", record_id, _cap_precheck)
    except Exception:  # noqa: BLE001 — 预检失败不得影响回测
        logger.debug("单笔金额上限预检失败（忽略，不影响回测）", exc_info=True)

    # 参与率分钟数据覆盖预检（2027-01-02）：本地 vipdoc 分钟文件（参与率唯一输入，
    # 平台只读不写、无自动更新入口）尾部早于回测截止日时，启动即告警——避免跑完
    # 才发现尾部时段全部按「缺分钟切片处置」。同一管道：只写日志，不改参数与结果。
    try:
        _pm_precheck = build_participation_minute_precheck(
            _p_cfg.get("enabled"), req.end_date,
            _p_cfg.get("granularity", "5m"),
            minute_root=resolve_minute_root())
        if _pm_precheck:
            logger.warning("[回测#%s] %s", record_id, _pm_precheck)
    except Exception:  # noqa: BLE001 — 预检失败不得影响回测
        logger.debug("参与率分钟覆盖预检失败（忽略，不影响回测）", exc_info=True)

    try:
        t0 = datetime.now()
        portfolio = _assemble_portfolio(
            ps, strategies, db, enable_manual_recovery=False,
            signal_universe=_signal_universe)
        # 公司行为（J1/J2，默认关）：timeline=None 时引擎整段跳过，行为不变。
        if ca_timeline is not None and len(ca_timeline):
            portfolio.corporate_timeline = ca_timeline
            portfolio.corporate_actions_enabled = True
            portfolio.dividend_reinvest_enabled = ca_snapshot["dividend_reinvest_enabled"]
            portfolio.suspension_dispose_days = ca_snapshot["suspension_dispose_days"]
            portfolio.delist_force_close_enabled = ca_snapshot["delist_force_close_enabled"]
            # J4：exact 档价格是未复权原始价 → 现金分红按每股派息入账（无每股
            # 派息时才回落到比例口径），其余模式保持既有口径。
            if exact_mode:
                portfolio.corporate_action_mode = "backtest_raw"
        # 时点股票池（J7，默认关）：timeline 仅在有区间时注入；未注入时
        # Portfolio.pool_timeline=None → _signal_to_order 闸门整段跳过。
        if pit_timeline is not None and len(pit_timeline):
            portfolio.pool_timeline = pit_timeline
            portfolio.pool_pit_enabled = True
        # 执行档位 realistic：把「现实约束」一次性打开（legacy 不改任何既有开关）。
        # 2026-12-23（死链修复）：只补调用方未显式下发的值——上面已把显式 run 级
        # 参数解成 _eff_volume / _eff_volume_ratio / eff_adaptive，这里不能再硬写
        # True/0.10，否则弹窗显式下发的 3% 或关闭态会被静默丢弃。
        if _exec_realistic:
            portfolio.price_limit_check_enabled = True
            portfolio.volume_limit_enabled = bool(_eff_volume)
            portfolio.volume_limit_ratio = (
                Decimal(str(_eff_volume_ratio))
                if _eff_volume_ratio is not None
                else portfolio.volume_limit_ratio)
            portfolio.adaptive_slippage_enabled = bool(eff_adaptive)
            daily_close_peak_enabled = True
        # run 级覆盖装配：费用预留 + 可转债开关 + 自适应滑点 + 成交量约束 + 容量上限（不改组合表，仅本轮内存生效）
        portfolio.fee_reserve_enabled = fee_reserve_enabled
        portfolio.bond_t0_enabled = bond_t0_enabled
        portfolio.bond_lot_enabled = bond_lot_enabled
        # 回测退出模式：逐策略把 run 级 exit_mode/time_stop_bars 注入内存态风控。
        # 实盘 assemble_portfolio 不经此处 → 恒为 live，订单/净值逐字不变。
        apply_strategy_exit_mode(portfolio, exit_mode, time_stop_bars)
        # 日内亏损熔断分母口径（equity=昨收净值；initial=初始资金）
        portfolio.risk_manager.daily_loss_on_equity_enabled = (daily_loss_basis != "initial")
        if adaptive_slippage_enabled is not None:
            portfolio.adaptive_slippage_enabled = bool(adaptive_slippage_enabled)
        if slippage_impact_coef is not None:
            portfolio.slippage_impact_coef = Decimal(str(slippage_impact_coef))
        if volume_limit_enabled is not None:
            portfolio.volume_limit_enabled = bool(volume_limit_enabled)
        if volume_limit_ratio is not None:
            portfolio.volume_limit_ratio = Decimal(str(volume_limit_ratio))
        if equity_cap is not None:
            portfolio.equity_cap = Decimal(str(equity_cap))
        portfolio.equity_cap_mode = equity_cap_mode
        # 行业层组合开关（默认全关；关闭时不改变任何既有行为）
        portfolio.configure_industry(_industry_settings)
        # 资金池 L2 借据（0021 B3，默认 None=不启用）：额度推导用组合级目标利用率；
        # NULL 表示按 0.95 缺省（A2），不改变任何既有回测结果。
        portfolio.target_utilization = getattr(ps, "target_utilization", None)
        _loan_plan = getattr(req, "loan_model_plan", None)
        # 门控释放/召回（0021 D3/D4，默认 None=不启用）：需 L2 借据已成立
        _gate_release_plan = getattr(req, "gate_release_plan", None)
        # 现金出口收益率（0021 C5，默认 None=不启用）：只读日终现金，单列返回
        _cash_outlet_plan = getattr(req, "cash_outlet_plan", None)
        # 层 1 容量模型（run 级，仅本轮内存生效）：sqrt 时启用参与率预算 +
        # sqrt 冲击 + 残量顺延，并停用旧 4% 成交量闸门的双重约束（引擎内互斥）。
        portfolio.capacity_model = capacity_model
        if capacity_model == "sqrt":
            for _k, _v in capacity_params.items():
                setattr(portfolio, _k, _v)
        # 每日参与率 + 跨日累积（2026-12-23，默认关）：run 级显式 > 组合级新列。
        # 关闭时不改任何字段 → 引擎不建 book、不读分钟文件，撮合逐位等于旧行为。
        # ``_p_cfg`` 已在取数前算好（参与率 × 复权口径互斥校验），此处直接复用。
        portfolio.daily_participation_enabled = bool(_p_cfg["enabled"])
        # B（2026-12-25，默认关）：T+1 待平仓状态机（config.tq_trade.
        # pending_risk_close_enabled）。关闭时引擎不写不读状态，逐字等于旧行为。
        portfolio.pending_risk_close_enabled = pending_risk_close_enabled()
        portfolio.daily_participation_ratio = Decimal(str(_p_cfg["ratio"]))
        portfolio.participation_bar_share = Decimal(str(_p_cfg["bar_share"]))
        portfolio.participation_bar_volume_factor = Decimal(
            str(_p_cfg["bar_volume_factor"]))
        portfolio.intraday_granularity = _p_cfg["granularity"]
        portfolio.participation_max_days = int(_p_cfg["max_days"])
        portfolio.participation_min_slice_amount = Decimal(
            str(_p_cfg["min_slice_amount"]))
        if _p_cfg["enabled"]:
            portfolio.participation_zero_volume_policy = _p_cfg["zero_volume_policy"]
        _minute_root = resolve_minute_root() if _p_cfg["enabled"] else None
        portfolio.minute_root = _minute_root
        if _p_cfg["enabled"]:
            exec_flags["minute_root"] = _minute_root
        t1 = datetime.now()
        _set_run_stage(record_id, "TQ K线拉取")
        if _check_prep_cancel("组合装配后"):
            return {"record_id": record_id, "trades_count": 0,
                    "snapshots_count": 0, "evaluations": {}, "canceled": True}
        # 请求股票口径（完整性闸的分母）：时点池开则用历史全域，否则用池成分
        pool_codes = _pool_stocks(ps, db)
        _requested_stocks = sorted(_signal_universe) if pit_enabled else pool_codes
        # klines 含公式预热段（早于 start，保证首根 bar 公式有效值）
        # 时点池关闭（默认）时不传 pool_codes：取数口径与改动前逐字一致
        _kl_kwargs = {}
        if pit_enabled:
            _kl_kwargs["pool_codes"] = sorted(_signal_universe)
        # F1 数据质量：取数/转换阶段累计，最终写入 data_quality_json（只观测）
        dq_stats: dict = {}
        klines_full = build_klines(
            ps, req.start_date, req.end_date, db, dividend_mode=accounting_mode,
            stats=dq_stats,
            **_kl_kwargs,
        )
        # 数据完整性闸（2026-12-25 回测#2 事故：请求 1929 只、落盘仅 9 只，并以
        # completed 落库产出「看似可用」的收益曲线）。取数占比不足即判 failed；
        # 完全无数据（落盘 0 只）交给下方既有「空行情保护」给更准确的文案。
        _missing_sample = [c for c in _requested_stocks
                           if c not in (klines_full or {})]
        _got_count = len(_requested_stocks) - len(_missing_sample)
        if _requested_stocks and _got_count and \
                _got_count / len(_requested_stocks) < MIN_DATA_COMPLETENESS_RATIO:
            _msg = DATA_INCOMPLETE_MESSAGE % (len(_requested_stocks), _got_count)
            if _missing_sample:
                _shown = "、".join(_missing_sample[:20])
                _more = (f" 等 {len(_missing_sample)} 只"
                         if len(_missing_sample) > 20 else "")
                _msg += f"；缺失样例：{_shown}{_more}"
            logger.error("[回测#%s] %s", record_id, _msg)
            rec.status = "failed"
            rec.error_message = _msg
            db.commit()
            return {"record_id": record_id, "trades_count": 0,
                    "snapshots_count": 0, "evaluations": {}}
        t2 = datetime.now()
        _set_run_stage(record_id, "TQ 公式计算与信号缓存")
        if _check_prep_cancel("K线拉取后"):
            return {"record_id": record_id, "trades_count": 0,
                    "snapshots_count": 0, "evaluations": {}, "canceled": True}
        # P1-5：把数据指纹并入快照['data']（只写元数据，不参与计算）。
        try:
            attach_data_fingerprint(
                rec, build_data_fingerprint(
                    klines_full, req.start_date, req.end_date))
            db.commit()
        except Exception:  # noqa: BLE001 — 指纹写入失败不影响回测
            logger.warning("数据指纹写入快照失败（忽略，不影响回测）", exc_info=True)
        # B1：1w/1mon 末根周期完整性复核（只打标 + 告警，不改 bar 选择/成交）
        period_warnings = _mark_partial_period_tails(klines_full)
        # 数据量摘要：各周期多少根 bar、多少只股票，帮助判断瓶颈
        _log_kline_summary(record_id, klines_full)
        # 信号计算喂全量（含预热段，分钟级索引对齐与喂入数据同源），start 起的条目才进 cache
        # diagnostics 收集公式执行错误与真实输出线名，供信号预检（零信号静默坑）
        signal_diagnostics: dict = {}
        signal_cache = build_signal_cache(
            ps, klines_full, db, start=req.start_date, diagnostics=signal_diagnostics,
            dividend_mode=signal_mode, signal_universe=_signal_universe,
        )
        signal_warnings = build_signal_warnings(
            db, strategies, signal_cache, signal_diagnostics,
        )
        # 数据告警：个别股票行情取不到（通达信返回非法日期被逐股兜底跳过）→
        # 该股票不会出现在 klines_full 中。非致命，回测仍 completed 并落库告警。
        skipped_stocks = [c for c in pool_codes if c not in klines_full]
        data_warnings: List[str] = []
        if skipped_stocks:
            shown = "、".join(skipped_stocks[:20])
            more = f" 等 {len(skipped_stocks)} 只" if len(skipped_stocks) > 20 else ""
            data_warnings.append(
                f"股票池中 {len(skipped_stocks)} 只股票行情数据异常或缺失，已跳过："
                f"{shown}{more}。请在通达信中补齐数据后重跑。"
            )
        warnings = data_warnings + signal_warnings + period_warnings
        if ca_missing:
            shown_missing = "、".join(ca_missing[:20])
            more_missing = (f" 等 {len(ca_missing)} 只"
                            if len(ca_missing) > 20 else "")
            warnings.append(
                f"公司行为未回填 {len(ca_missing)} 只（corporate_actions_missing）："
                f"{shown_missing}{more_missing}。exact 档对这批票的除权日附近结果"
                f"可能偏差，请补跑公司行为同步后重跑。")
        t3 = datetime.now()
        _set_run_stage(record_id, "基准数据构建与数据校验")
        if _check_prep_cancel("公式计算后"):
            return {"record_id": record_id, "trades_count": 0,
                    "snapshots_count": 0, "evaluations": {}, "canceled": True}
        # 引擎视野切回主区间：预热段不进时间轴/成交/快照/熔断
        klines = _slice_klines_from(klines_full, req.start_date)
        # W-B 基准取数去重：任一策略启用 regime_filter_enabled 时，本就会拉取
        # [start-620d, end] 全区间基准收盘（regime_closes）；benchmark_data 直接
        # 从其中切片主区间，不再单独调 build_benchmark_data（同一指数、区间重叠，
        # 避免二次 TQ 往返）。未启用 regime 维持原 build_benchmark_data。
        regime_enabled = any(
            getattr(s, "regime_filter_enabled", False) for s in strategies
        )
        benchmark_code = getattr(ps, "benchmark_index", None) or DEFAULT_BENCHMARK_CODE
        regime_closes: Dict[date, Decimal] = {}
        if regime_enabled:
            regime_closes = build_index_close_series(
                [benchmark_code],
                req.start_date - timedelta(days=620),
                req.end_date,
                dividend_mode=accounting_mode,
            ).get(benchmark_code, {})
            benchmark_data = {
                d: c for d, c in regime_closes.items()
                if req.start_date <= d <= req.end_date
            }
        else:
            benchmark_data = build_benchmark_data(
                ps, req.start_date, req.end_date, db, dividend_mode=accounting_mode,
            )
        t4 = datetime.now()

        # 各阶段耗时日志（定位回测慢的根因）
        _log_timing(f"[回测#{record_id}] 组装组合: {(t1-t0).total_seconds():.1f}s")
        _log_timing(f"[回测#{record_id}] TQ K线拉取: {(t2-t1).total_seconds():.1f}s")
        _log_timing(f"[回测#{record_id}] TQ 公式计算: {(t3-t2).total_seconds():.1f}s")
        _log_timing(f"[回测#{record_id}] TQ 基准指数: {(t4-t3).total_seconds():.1f}s")
        _log_timing(f"[回测#{record_id}] 数据准备合计: {(t4-t0).total_seconds():.1f}s")
        _set_run_stage(record_id, "逐日撮合（准备完成）")
        if _check_prep_cancel("基准数据后"):
            return {"record_id": record_id, "trades_count": 0,
                    "snapshots_count": 0, "evaluations": {}, "canceled": True}

        # 空行情保护：TQ 在该区间/股票池拉不到任何 K 线 → 标 failed 而非静默 completed。
        # 这正是"启动了但没运行直接完成"的根因（日期填反/未来日/股票池空等）。
        if not klines:
            rec.status = "failed"
            rec.error_message = (
                f"未取到任何行情数据：区间 {req.start_date}~{req.end_date}，"
                f"股票池 id={ps.stock_pool_id}。请检查日期区间与股票池成分。"
            )
            db.commit()
            return {"record_id": record_id, "trades_count": 0,
                    "snapshots_count": 0, "evaluations": {}}

        t6 = datetime.now()
        # B5 市场状态闸（默认关）：任一策略开启 regime_filter_enabled 时构建因果
        # 状态跟踪器。regime_closes 已在上面（W-B 基准去重处）一次拉取 [start-620d, end]
        # 全区间基准收盘；这里只用 start 前的历史预喂（区间内由引擎逐 bar 喂入，
        # 纯因果，禁未来函数）。未开启传 None。
        regime_tracker = None
        if regime_enabled:
            regime_tracker = CausalRegimeTracker()
            regime_tracker.feed_history(
                {d: c for d, c in regime_closes.items() if d < req.start_date}
            )
        engine = BacktestEngine()
        # 在途单最大存活期（交易日，2026-11-16 B1）：config.backtest
        # .pending_order_max_days，缺键=20（引擎常量同值），<=0 不限。停牌/连板时
        # 防止 deferred 单无限顺延、几个月后按恢复日开盘价补做早已过期的决策。
        _bt_cfg = (load_config() or {}).get("backtest") or {}

        # 进度可见（2026-12-14）：旧 progress 列已随迁移删除（无读者），改为
        # ① INFO 日志（每 ≥10% 一条，含已用/预计剩余，节流不刷屏）；
        # ② 进程内进度表 → GET /api/backtest/records[/{id}] 的 progress 字段，
        #    前端据此显示「运行中 42%」。两者都零 commit、零 DB 写。
        # 与数据准备共享同一起点：进入逐日撮合后「已用」连续，不回跳到 0
        with _RUN_PROGRESS_LOCK:
            _prog_started = _ACTIVE_STARTED or time.monotonic()
        _prog_last = {"pct": -10}

        def _on_progress(pct):
            _set_run_progress(record_id, pct, _prog_started, stage="逐日撮合")
            if pct >= 100 or pct - _prog_last["pct"] >= 10:
                _prog_last["pct"] = pct
                elapsed = time.monotonic() - _prog_started
                if pct > 0 and pct < 100:
                    eta = "，预计剩余 %.0fs" % (elapsed / pct * (100 - pct))
                else:
                    eta = ""
                logger.info("[回测#%s] 进度 %s%%（已用 %.0fs%s）",
                            record_id, pct, elapsed, eta)

        result = engine.run(
            portfolio,
            klines=klines,
            signal_cache=signal_cache,
            benchmark_data=benchmark_data,
            on_progress=_on_progress,
            regime_tracker=regime_tracker,
            gate_tracker=gate_tracker,
            industry_tracker=industry_tracker,
            daily_close_peak_enabled=daily_close_peak_enabled,
            stock_names=_pool_stock_names(ps, db),
            pending_order_max_days=int(
                _bt_cfg.get("pending_order_max_days", 20)),
            run_options=exec_flags,
            cancel_check=cancel_event.is_set,
            loan_model_plan=_loan_plan,
            cash_outlet_plan=_cash_outlet_plan,
            gate_release_plan=_gate_release_plan,
        )
        t7 = datetime.now()
        _log_timing(f"[回测#{record_id}] 引擎逐bar回测: {(t7-t6).total_seconds():.1f}s")
        # 2026-12-23（死链修复）：capacity_model=sqrt 时成交量闸被替代 → 显式告警，
        # 避免「设了 3% 却完全没生效」只能靠翻决策事件才发现。
        _cap_vol_note = result.get("capacity_volume_gate_note")
        if _cap_vol_note:
            warnings.append(_cap_vol_note)

        # K1 用户取消：不落部分成交/快照/评估（半截结果会被误当完整回测），
        # 仅落 canceled 状态 + 进度。
        if result.get("canceled"):
            progress = result.get("progress") or {}
            rec.status = "canceled"
            rec.error_message = (
                "用户取消：已跑 %s/%s 根 bar"
                % (progress.get("done_bars", 0), progress.get("total_bars", 0)))
            rec.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            _log_timing(f"[回测#{record_id}] 用户取消，已中止")
            return {
                "record_id": record_id,
                "trades_count": 0,
                "snapshots_count": 0,
                "evaluations": {},
                "canceled": True,
            }

        # W5-O5：样本不足一年（< 252 交易日）→ 告警年化收益仅供参考
        n_trading_days = len(_dedup_daily_by_date(result.get("snapshots") or []))
        if n_trading_days < 252:
            warnings.append(
                f"回测区间仅 {n_trading_days} 个交易日（< 252），"
                f"年化收益基于不足一年样本，仅供参考"
            )

        # D9：回测结束时仍有未成交信号（1w/1mon 等长周期信号需要下一根同周期 bar
        # 才能成交，短区间内可能永不触发）。显式提示，避免把「信号没做进去」误读成
        # 「策略没出信号」。
        pending_count = int(result.get("pending_order_count") or 0)
        if pending_count > 0:
            pending_summary = result.get("pending_order_summary") or []
            detail = "、".join(
                f"{row.get('stock_code')}({row.get('period')})"
                for row in pending_summary[:10]
            )
            if len(pending_summary) > 10:
                detail += f" 等 {len(pending_summary)} 笔"
            warnings.append(
                f"回测结束时仍有 {pending_count} 笔信号未成交（长周期信号需后续同周期"
                f" bar 才能成交，短区间/末根 bar 可能永不触发）：{detail}"
            )

        # 容量健康度自动预警：即使未设 equity_cap，命中"单笔>30%日均成交额 /
        # 单票权重>25%"时，在结果里明确提示"该结果含不可实现仓位"并附修复建议。
        warnings.extend(build_capacity_warnings(
            result.get("trades") or [],
            klines,
            result.get("evaluations") or {},
            getattr(ps, "position_sizing", "dynamic"),
            getattr(ps, "equity_cap", None),
        ))
        # 层 1：单笔金额上限只作异常保护；带数字说明阈值权益与成因（不改语义）。
        _cap_warning = build_amount_cap_warning(
            strategies, result.get("execution_stats") or {},
            result.get("snapshots") or [],
            getattr(ps, "position_sizing", "dynamic"),
            equity_cap,
            getattr(ps, "initial_capital", None),
            decisions=result.get("decisions") or [],
            trades=result.get("trades") or [],
        )
        if _cap_warning:
            warnings.append(_cap_warning)

        # 参与率模型的可观测性告警（不静默）：缺该日分钟数据而退化为「当日开盘价
        # 单笔成交」的交易日必须显式列出（例如本地 .lc5 起点 2021-01-11 → 区间前段
        # 2021-01-04~01-08 必然退化）；残量过期/信号失效作废同样给出计数。
        _p_run = result.get("participation") or {}
        if _p_run:
            _fb_days = _p_run.get("fallback_days") or 0
            if _fb_days:
                _fb_list = "、".join((_p_run.get("fallback_days_list") or [])[:10])
                warnings.append(
                    "参与率模型：%d 个交易日无 %s 分钟数据（涉及 %s 个订单·日），"
                    "成交退化为「按当日开盘价单笔成交」（当日累计上限仍按前 5 日"
                    "均量）：%s%s"
                    % (_fb_days, _p_run.get("intraday_granularity"),
                       _p_run.get("fallback_order_days"), _fb_list,
                       " 等" if _fb_days > 10 else ""))
            if _p_run.get("expired_signals"):
                warnings.append(
                    "参与率模型：%d 笔买入残量顺延满 %s 个交易日仍未完成，已作废"
                    % (_p_run.get("expired_signals"),
                       _p_run.get("participation_max_days")))
            if _p_run.get("cancelled_signals"):
                warnings.append(
                    "参与率模型：%d 笔买入残量因卖出信号/风控/清仓而作废"
                    % _p_run.get("cancelled_signals"))

        _persist_result(db, record_id, ps.id, result, strategies, ps.initial_capital)
        t8 = datetime.now()
        _log_timing(f"[回测#{record_id}] 结果持久化: {(t8-t7).total_seconds():.1f}s")
        _log_timing(f"[回测#{record_id}] 总耗时: {(t8-t0).total_seconds():.1f}s")

        # 回测数据先以 running 态落库：派生分析的 safe_ 包装异常时会
        # db.rollback()，若成交/快照/记录字段尚未提交会被一并回滚掉。
        rec.error_message = None
        # 告警：行情跳过 + 信号预检（公式报错/输出线缺失/区间零信号）：非致命，回测仍 completed
        if not result.get("trades"):
            warnings.append(
                "本次回测 0 笔成交（全程空仓）：请检查容量上限 equity_cap、"
                "单笔金额上限与初始资金是否过小（单笔目标不足 1 手会被拒单），"
                "或股票池/信号在区间内无有效买入信号。")
        rec.warnings_json = (
            json.dumps(warnings, ensure_ascii=False) if warnings else None
        )
        # F1 数据质量冻结（覆盖率/缺根/剔除假 bar）：只展示，不参与回测判定。
        rec.data_quality_json = json.dumps(
            summarize_data_quality(
                dq_stats, klines_full,
                _kl_kwargs.get("pool_codes") or pool_codes,
                req.start_date, req.end_date,
            ),
            ensure_ascii=False, default=str,
        )
        # 验证结论冻结：容量健康 + 危机防御 + 样本外引用（随记录审计）
        _validation = build_validation_verdict(result, klines, ps, db)
        # 每日参与率模型统计（None=未启用）：只观测，不改任何既有指标。
        _p_stats = result.get("participation")
        if _p_stats is not None:
            _validation["participation"] = _p_stats
        rec.validation_json = json.dumps(
            _validation,
            ensure_ascii=False, default=str,
        )
        # 门控释放/召回时间轴（0021 D4）：仅启用时冻结，只读展示
        _gate_release = result.get("gate_release")
        rec.gate_release_json = (
            json.dumps(_gate_release, ensure_ascii=False, default=str)
            if _gate_release else None
        )
        db.commit()

        # 派生分析（危机 Alpha → 稳健性 → 市场状态×绩效 → 持续性检验）在
        # 标记 completed 之前同步算完：外部只在分析就绪（completed 或 failed+
        # 原因）后才看到「已完成」，不会出现记录已完成但持续性检验空白/计算中
        # 的空窗（持续性排最后，此前窗口最长 → 看似回测完成后才开始算）。
        _mark_run_stage(record_id, "派生分析")
        try:
            post_rows = compute_post_backtest_analyses(
                db, record_id, ps, result["snapshots"],
                req.start_date, req.end_date)
        except Exception:
            db.rollback()
            logger.warning("[回测#%s] 收尾派生分析异常（回测结果不受影响）",
                           record_id, exc_info=True)
            post_rows = {}

        rec = db.get(BacktestRecord, record_id)
        if rec is not None:
            rec.status = "completed"
            # 清掉可能残留的失败原因：长回测跨进程运行时，应用启动恢复
            # （recover_stale_running_backtests）会把仍在 running 的记录先标 failed，
            # 本进程随后成功完成 → 不清空就会留下「已完成但带失败原因」的矛盾记录。
            rec.error_message = None
            rec.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC，与原 utcnow() 语义一致（Python 3.13 已弃用 utcnow）
            db.commit()
    except TDXConnectionError as e:
        # 通道故障单独文案：明确告诉用户是通达信通道问题，不是股票池/日期。
        db.rollback()
        rec = db.get(BacktestRecord, record_id)
        if rec is not None:
            rec.status = "failed"
            rec.error_message = tdx_connection_failed_message(e)
            db.commit()
        raise
    except Exception as e:
        # 异常时把 record 标 failed 并落库。session 可能因异常处于脏状态，
        # 先 rollback 再改字段重提交，确保状态写进去（否则前端会看到永久 running）。
        db.rollback()
        rec = db.get(BacktestRecord, record_id)
        if rec is not None:
            rec.status = "failed"
            rec.error_message = str(e) or repr(e)
            db.commit()
        raise
    finally:
        backtest_cancel.release([record_id])
        _clear_run_progress(record_id)

    # 派生分析已在上方「翻 completed 之前」同步完成（post_rows）；此处只复用
    # 稳健性行做 OOS 门槛，不再补算（否则又落回「已完成才开始算」的旧时序）。
    rec = db.get(BacktestRecord, record_id) or rec
    rb_row = post_rows.get("robustness")

    # C7 IS/OOS 采纳门槛（默认关）：仅启用时按稳健性 oos 块评估并落库；
    # rejected 只标记不删记录（审计友好）；数据不足 gate_status=None。
    gate = None
    if rec.is_oos_gate_enabled:
        payload = json.loads(rb_row.payload_json) if rb_row and rb_row.payload_json else None
        verdict = evaluate_oos_gate(
            (payload or {}).get("oos"), float(rec.oos_gate_min_ratio or 0.5),
            zero_trades=not bool(result.get("trades")),
        )
        rec.gate_status = verdict["status"]
        rec.gate_reasons = (
            json.dumps(verdict["reasons"], ensure_ascii=False)
            if verdict["reasons"] else None
        )
        db.commit()
        gate = {
            "status": verdict["status"],
            "reasons": verdict["reasons"],
            "min_ratio": float(rec.oos_gate_min_ratio),
        }

    # 回测续跑检查点（2026-12-30）：落完整引擎状态，供下次「回测续跑」精确恢复，
    # 只跑新增日期。失败只告警，绝不影响已完成回测结果。
    try:
        from core.services.backtest_resume import save_checkpoint
        _last_snap = _dedup_daily_by_date(result.get("snapshots") or [])
        if _last_snap:
            _ckpt_params = json.loads(rec.params_snapshot or "{}")
            save_checkpoint(
                db, record_id, portfolio, _last_snap[-1]["snap_date"],
                _ckpt_params, dividend_mode,
                pending_orders=result.get("pending_orders"),
                benchmark_data=benchmark_data)
    except Exception:  # noqa: BLE001 - 检查点只为续跑提速，不影响结果
        logger.warning("[回测#%s] 续跑检查点落盘失败（忽略）", record_id, exc_info=True)

    return {
        "record_id": record_id,
        "trades_count": len(result["trades"]),
        "snapshots_count": len(_dedup_daily_by_date(result["snapshots"])),
        "evaluations": result.get("evaluations") or {},
        "warnings": warnings,
        "gate": gate,
        # 0021 C5：现金出口利息（None=未启用），与策略指标分离
        "cash_yield_contribution": result.get("cash_yield_contribution"),
        # 0021 D4：门控释放/召回时间轴（None=未启用），只读
        "gate_release": result.get("gate_release"),
    }


# ---------------------------------------------------------------------------
# N1 多组合共享现金回测（2026-11-18）
# ---------------------------------------------------------------------------
def _sum_final_value(snaps: list) -> Decimal:
    """单组合日快照序列 → 末个交易日的总市值（无快照返回 0）。"""
    dedup = _dedup_daily_by_date(snaps or [])
    if not dedup:
        return Decimal("0")
    return Decimal(str(dedup[-1].get("total_value") or 0))


def aggregate_run_group(per_portfolio: dict, initial_total: Decimal,
                        initial_by_portfolio: Optional[dict] = None) -> dict:
    """多组合结果 → 聚合 JSON（曲线 = 各组合同日总市值求和；缺口日按前值携带）。

    ``per_portfolio``: ``{portfolio_id: run_multi 单组合结果}``。
    ``initial_by_portfolio``: ``{portfolio_id: 初始资金}``（可选；用于成员净值归一）。
    聚合口径与单组合日快照同义：市值之和（不是资金之和），所以曲线可比
    「若把这些组合放在同一个账户里跑」的净值形状。仅作展示/对照，不落
    backtest_daily_snapshots（逐组合记录里已有原始快照）。

    除合计 ``series`` 外，``portfolios[].series`` 返回每个成员对齐全局日期轴的
    市值曲线（首次快照前为 null，之后按前值携带），并带 ``initial_capital``，
    前端据此绘制「合计净值 + 成员各自净值」多曲线叠加图。
    """
    initial_by_portfolio = initial_by_portfolio or {}
    # 先保留每个组合自己的日序列，再在全局日期轴上逐组合前值携带。
    # 直接汇总“当天恰好有快照的成员”会在成员缺口日凭空丢掉其全部市值。
    by_portfolio: Dict[int, Dict[date, Decimal]] = {}
    all_dates = set()
    for portfolio_id, res in per_portfolio.items():
        curve = {
            snap["snap_date"]: Decimal(str(snap.get("total_value") or 0))
            for snap in _dedup_daily_by_date(res.get("snapshots") or [])
        }
        by_portfolio[portfolio_id] = curve
        all_dates.update(curve)
    dates_sorted = sorted(all_dates)
    series: List[dict] = []
    member_series: Dict[int, List[dict]] = {pid: [] for pid in by_portfolio}
    last_by_portfolio: Dict[int, Decimal] = {}
    started: Dict[int, bool] = {}
    for d in dates_sorted:
        total = Decimal("0")
        for portfolio_id, curve in by_portfolio.items():
            if d in curve:
                last_by_portfolio[portfolio_id] = curve[d]
                started[portfolio_id] = True
            if started.get(portfolio_id):
                member_series[portfolio_id].append(
                    {"date": d.isoformat(),
                     "total_value": str(last_by_portfolio[portfolio_id])})
            else:
                member_series[portfolio_id].append(
                    {"date": d.isoformat(), "total_value": None})
            total += last_by_portfolio.get(portfolio_id, Decimal("0"))
        series.append({"date": d.isoformat(), "total_value": str(total)})
    final = Decimal(series[-1]["total_value"]) if series else Decimal("0")
    try:
        # 组合级合计收益直接对初始总资金负责，包含首日盈亏。
        total_return = (
            float(final / initial_total - 1) if initial_total and initial_total > 0 else None
        )
    except (ArithmeticError, ValueError):
        total_return = None

    def _member_initial(pid: int, curve: Dict[date, Decimal]) -> Decimal:
        init = initial_by_portfolio.get(pid)
        if init is not None:
            return Decimal(str(init))
        # 未显式给初始资金时（旧调用/单测）退回首个快照市值，避免前端除 0。
        if curve:
            return curve[min(curve)]
        return Decimal("0")

    portfolios_out = []
    for pid, res in per_portfolio.items():
        curve = by_portfolio.get(pid) or {}
        portfolios_out.append({
            "portfolio_strategy_id": pid,
            "initial_capital": str(_member_initial(pid, curve)),
            "final_value": str(_sum_final_value(res.get("snapshots") or [])),
            "trades_count": len(res.get("trades") or []),
            "snapshots_count": len(
                _dedup_daily_by_date(res.get("snapshots") or [])),
            "series": member_series.get(pid) or [],
        })
    return {
        "portfolio_count": len(per_portfolio),
        "initial_capital": str(initial_total),
        "final_value": str(final),
        "total_return": total_return,
        "series": series,
        "portfolios": portfolios_out,
    }


def run_multi_backtest(db: Session, portfolios: list, req) -> dict:
    """多组合组合回测（N1，2026-11-18）：单时间轴多组合 + 统一资金审批内核。

    与 ``run_backtest`` 的关系：单组合路径**完全不走这里**（``run`` 与
    ``run_backtest`` 未改默认行为）。差异只有「资金」一层：
    ``BacktestEngine.run_multi`` 在同一时间轴上驱动多个 Portfolio，各组合保留
    自己的 ``Account``（虚拟现金独立、**不跨组合划转**——划转会让出资组合的
    虚拟净值凭空下跌，构成假回撤），买单统一过
    ``cash_allocator.allocate_batch_buys``（按请求顺序串行审批、80% 门槛、
    不做等比缩量），与实盘共用同一份资金审批内核。

    落库：一个 ``backtest_run_group`` + 每组合一条 ``backtest_records``
    （``run_group_id`` 关联），聚合曲线写 ``aggregate_json``。

    退出模式（2026-12-24）：各组合无 exit_mode 配置，优先级只有「run 级显式 >
    默认 live」；run 级模式对**每个组合的每个策略**注入同一份内存态风控，
    来源写入快照 ``exit_mode_source``（run / default）。
    """
    from core.models import BacktestRunGroup

    # 退出模式与单组合同口径校验（共用 validate_exit_mode_fields，文案逐字一致）
    _exit_mode = getattr(req, "exit_mode", "live") or "live"
    _req_bars = getattr(req, "time_stop_bars", None)
    _exit_err = validate_exit_mode_fields(_exit_mode, _req_bars)
    if _exit_err:
        raise ValueError(_exit_err)
    _time_stop_bars = (
        int(_req_bars) if _req_bars is not None and int(_req_bars) > 0 else None)
    # 来源：Pydantic 请求用 model_fields_set 判断是否显式下发；无该属性的调用方
    # （测试替身/内部直接调用）按值判断——只有非 live 或带天数才算 run 级。
    _fields_set = getattr(req, "model_fields_set", None)
    if isinstance(_fields_set, (set, frozenset)):
        _exit_explicit = bool({"exit_mode", "time_stop_bars"} & set(_fields_set))
    else:
        _exit_explicit = _exit_mode != "live" or _time_stop_bars is not None
    _exit_mode_source = "run" if _exit_explicit else "default"

    # 每日参与率 + 跨日累积（2026-12-23）：本次只做单组合。多组合共享一条时间轴
    # 与同一份成交实现，残量账本/现金预留会跨组合串味（谁占的现金归谁），且现有
    # 等权模式同样拒绝多组合 → 这里**显式报错**而不是静默忽略开关。
    if (any(bool(getattr(ps, "daily_participation_enabled", False)) for ps in portfolios)
            or bool(getattr(req, "daily_participation_enabled", None))):
        raise ValueError(
            "每日参与率 + 跨日累积成交模型暂只支持单组合回测："
            "请关闭参与率开关后重跑，或改用单组合回测")

    start_date, end_date = req.start_date, req.end_date
    dividend_mode = getattr(req, "dividend_mode", "exact") or "exact"
    if dividend_mode not in DIVIDEND_MODES:
        dividend_mode = "exact"
    # 信号口径统一不复权（2026-11-22）；dual 仅保留「后复权记账」差异以便对照旧记录。
    accounting_mode, signal_mode = (
        ("back", "none") if dividend_mode == "dual" else (dividend_mode, dividend_mode))
    evaluation_profile = getattr(req, "evaluation_profile", "absolute") or "absolute"
    if evaluation_profile not in ACCEPTANCE_PROFILES:
        evaluation_profile = "absolute"
    daily_loss_basis = getattr(req, "daily_loss_basis", None)
    _exec_overrides = {
        "partial_fill_enabled": getattr(req, "partial_fill_enabled", None),
        "first_bar_no_fill": getattr(req, "first_bar_no_fill", None),
    }
    exec_flags = expand_profile(
        getattr(req, "execution_profile", None), _exec_overrides)
    # 流动性口径（2026-12-05）：run 级显式 > 组合级默认 > same_day_bar（旧行为）。
    # 多组合共享一份 run_options：仅当所有组合口径一致时才用组合口径，否则回退
    # 默认（避免某个组合的 prev5d_avg 静默改变其他组合的成交）。
    liquidity_caliber, liquidity_caliber_source = resolve_liquidity_caliber(req)
    if liquidity_caliber_source != "run":
        _ps_calibers = {
            getattr(ps, "liquidity_caliber", None) for ps in portfolios
        } - {None}
        if len(_ps_calibers) == 1:
            _only = next(iter(_ps_calibers))
            if _only in LIQUIDITY_CALIBERS:
                liquidity_caliber, liquidity_caliber_source = _only, "portfolio"
    exec_flags["liquidity_caliber"] = liquidity_caliber
    exec_flags["liquidity_caliber_source"] = liquidity_caliber_source
    # 滑点分母口径：与流动性同规则——run 级显式优先；否则仅当所有组合一致
    # 才用组合级默认，避免某个组合的选择静默改变其他组合的冲击成本。
    slippage_caliber, slippage_caliber_source = resolve_slippage_caliber(req)
    if slippage_caliber_source != "run":
        _ps_slip_calibers = {
            getattr(ps, "slippage_caliber", None) for ps in portfolios
        } - {None}
        if len(_ps_slip_calibers) == 1:
            _only = next(iter(_ps_slip_calibers))
            if _only in SLIPPAGE_CALIBERS:
                slippage_caliber, slippage_caliber_source = _only, "portfolio"
    exec_flags["slippage_caliber"] = slippage_caliber
    exec_flags["slippage_caliber_source"] = slippage_caliber_source
    # 随机滑点（可选压力测试增量，2026-12-09）：默认 0bps=关闭，写入 0 不改变
    # 撮合行为；显式正数才启用单边不利抖动 + 金额收敛复核。
    _stoch_bps, _stoch_seed = resolve_stochastic_slippage(
        (load_config() or {}).get("backtest") or {}, req)
    exec_flags["stochastic_slippage_bps"] = float(_stoch_bps)
    exec_flags["stochastic_seed"] = _stoch_seed
    # 限价成交模型（2026-11-25）：默认不写入 → run_options 与改动前逐字一致；
    # 显式开启才让下一根 bar 的 low/high 穿越委托价才成交，否则顺延。
    if bool(getattr(req, "limit_fill_enabled", False)):
        exec_flags["limit_fill_enabled"] = True
    _exec_realistic = exec_flags["profile"] == PROFILE_REALISTIC

    def _shared_exec_value(values) -> object:
        """全批一致才取值；不一致留 None（档位默认值），不静默代表某个组合。"""
        uniq = set(values)
        return next(iter(uniq)) if len(uniq) == 1 else None

    if _exec_realistic:
        _shared_price, _shared_volume = True, True
        _shared_ratio = DEFAULT_VOLUME_LIMIT_RATIO
        _shared_adaptive, _shared_peak = True, True
    else:
        _shared_price = _shared_exec_value(
            bool(getattr(ps, "price_limit_check_enabled", True)) for ps in portfolios)
        _shared_volume = _shared_exec_value(
            bool(getattr(ps, "volume_limit_enabled", False)) for ps in portfolios)
        _shared_ratio = (
            _shared_exec_value(
                getattr(ps, "volume_limit_ratio", None) for ps in portfolios)
            if _shared_volume else None)
        _shared_adaptive = _shared_exec_value(
            bool(getattr(ps, "adaptive_slippage_enabled", False)) for ps in portfolios)
        # 多组合批表单没有日末峰值覆盖项，沿用档位默认（legacy=False）
        _shared_peak = None
    exec_flags = overlay_effective_flags(
        exec_flags,
        price_limit_check_enabled=_shared_price,
        volume_limit_enabled=_shared_volume,
        volume_limit_ratio=_shared_ratio,
        adaptive_slippage_enabled=_shared_adaptive,
        daily_close_peak_enabled=_shared_peak,
    )
    exec_snapshot = snapshot_payload(exec_flags)
    # 层 1 容量模型 run 级覆盖（None/非法 → linear=旧口径）
    _cap_model_req = getattr(req, "capacity_model", None)
    capacity_model = _cap_model_req if _cap_model_req in ("linear", "sqrt") else "linear"
    capacity_params = resolve_capacity_effective(req, portfolios[0] if portfolios else None)
    capacity_version = "v1"
    if capacity_model == "sqrt":
        capacity_version = capacity_version_of(
            "sqrt",
            daily_small=capacity_params["capacity_daily_ratio_small"],
            daily_large=capacity_params["capacity_daily_ratio_large"],
            five_day_small=capacity_params["capacity_5d_ratio_small"],
            five_day_large=capacity_params["capacity_5d_ratio_large"],
            impact_k=capacity_params["capacity_impact_k"],
            impact_base=capacity_params["capacity_impact_base"],
            impact_cap=capacity_params["capacity_impact_cap"],
            ttl_days=capacity_params["capacity_slice_ttl_bars"],
            volume_caliber=capacity_params["capacity_volume_caliber"],
        )

    # 每个组合的策略列表 / 装配 / 口径组件（全在写库前完成：取数或门控失败
    # 抛 ValueError → 路由 400，不产生一条必然失败的 running 记录）
    entries = []
    gate_trackers: Dict[int, object] = {}
    industry_tracker = None
    _industry_enabled = False
    ca_timeline = None
    # 参与率分钟数据覆盖预检（2027-01-02）：任一组合启用参与率即检查一次本地
    # vipdoc 分钟尾部（逐组合告警会重复扫同一目录，取「任一启用」口径）。
    # 同一管道：只写日志，不改参数与结果。
    try:
        _multi_p_enabled = (
            any(bool(getattr(p, "daily_participation_enabled", False))
                for p in portfolios)
            or bool(getattr(req, "daily_participation_enabled", None)))
        if _multi_p_enabled:
            _multi_gran = (getattr(req, "intraday_granularity", None)
                           or getattr(portfolios[0], "intraday_granularity", None)
                           or "5m")
            _multi_precheck = build_participation_minute_precheck(
                True, req.end_date, _multi_gran, minute_root=resolve_minute_root())
            if _multi_precheck:
                logger.warning("[回测组合x%d] %s", len(portfolios), _multi_precheck)
    except Exception:  # noqa: BLE001 — 预检失败不得影响回测
        logger.debug("参与率分钟覆盖预检失败（忽略，不影响回测）", exc_info=True)
    for ps in portfolios:
        strategies = (
            db.query(Strategy).filter_by(portfolio_id=ps.id)
            .order_by(Strategy.id).all()
        )
        # 单笔金额上限参数一致性校验（启动即告警；只写日志，不改参数与结果）。
        try:
            _cap_precheck = build_amount_cap_precheck(
                strategies, getattr(ps, "position_sizing", "dynamic"),
                getattr(ps, "equity_cap", None),
                getattr(ps, "initial_capital", None))
            if _cap_precheck:
                logger.warning("[回测组合#%s] %s", ps.id, _cap_precheck)
        except Exception:  # noqa: BLE001 — 预检失败不得影响回测
            logger.debug("单笔金额上限预检失败（忽略，不影响回测）", exc_info=True)
        # PIT 信号域先于装配计算：装配层要用它放宽 ctx.stock_pool，让当日历史成分
        # （当前已调出）也能产生信号；PIT 闸门仍在下单层按当日成分精确拦截。
        _entry_pit_enabled = resolve_pool_pit_enabled(ps, req)
        _entry_signal_universe = (
            set(_pool_stocks(ps, db, include_historical=True))
            if _entry_pit_enabled else None)
        portfolio = _assemble_portfolio(
            ps, strategies, db, enable_manual_recovery=False,
            signal_universe=_entry_signal_universe)
        # run 级退出模式：对**本组合的每个策略**注入同一份内存态风控（不改
        # 策略表）。各组合原有退出配置（策略风控阈值）仍按 live 口径被模式
        # 屏蔽/启用，模式本身无组合级默认 → 只有 run 级显式与默认 live 两级。
        apply_strategy_exit_mode(portfolio, _exit_mode, _time_stop_bars)
        exact_mode = dividend_mode == "exact"
        ca_enabled = (
            bool(getattr(ps, "corporate_actions_enabled", False)) or exact_mode)
        ca_missing = _corporate_missing_codes(ps, db, ca_enabled)
        if ca_enabled and ca_timeline is None:
            # 事件表是全局的（按 code/ex_date 索引），一个组合启用即构建一次，
            # 各组合只作用于自己持仓的代码，共享同一 timeline 安全。
            ca_timeline = build_corporate_timeline(db, start_date, end_date)
        if ca_timeline is not None and len(ca_timeline):
            portfolio.corporate_timeline = ca_timeline
            portfolio.corporate_actions_enabled = True
            portfolio.dividend_reinvest_enabled = bool(
                getattr(ps, "dividend_reinvest_enabled", False))
            portfolio.suspension_dispose_days = int(
                getattr(ps, "suspension_dispose_days", 0) or 0)
            portfolio.delist_force_close_enabled = bool(
                getattr(ps, "delist_force_close_enabled", False))
            if exact_mode:
                portfolio.corporate_action_mode = "backtest_raw"
        # 复用装配前已算出的 PIT 判定（同一 ps/req，避免重复解析）
        pit_enabled = _entry_pit_enabled
        pit_timeline = build_pool_timeline(db, ps, end_date) if pit_enabled else None
        if pit_timeline is not None and len(pit_timeline):
            portfolio.pool_timeline = pit_timeline
            portfolio.pool_pit_enabled = True
        # 执行档位 realistic：与单组合路径同一套开关展开
        if _exec_realistic:
            portfolio.price_limit_check_enabled = True
            portfolio.volume_limit_enabled = True
            portfolio.volume_limit_ratio = DEFAULT_VOLUME_LIMIT_RATIO
            portfolio.adaptive_slippage_enabled = True
        _basis = daily_loss_basis if daily_loss_basis in ("equity", "initial") else (
            getattr(ps, "daily_loss_basis", None) or "equity")
        portfolio.risk_manager.daily_loss_on_equity_enabled = (_basis != "initial")
        # 上限处理模式（组合 JSON 侧配置；缺省 cap=旧行为）
        portfolio.equity_cap_mode = portfolio_settings.get_equity_cap_mode(ps.id)
        # 行业层组合开关（默认全关）：任一组合开启即整批构建一份共享行业轴
        _industry_settings = portfolio_settings.get_industry_settings(ps.id)
        _industry_settings = portfolio_settings.apply_industry_overrides(
            _industry_settings, getattr(req, "industry_settings", None))
        portfolio.configure_industry(_industry_settings)
        if portfolio_settings.industry_data_needed(_industry_settings):
            _industry_enabled = True
        # 层 1 容量模型（run 级；各组合共享同一 CapacityBudget 实现跨策略聚合）
        portfolio.capacity_model = capacity_model
        if capacity_model == "sqrt":
            for _k, _v in resolve_capacity_effective(req, ps).items():
                setattr(portfolio, _k, _v)
        # 市场多空门控：run 级三态覆盖（None=跟随组合；策略 on 可单独启用）
        _gate_req = getattr(req, "market_gate_enabled", None)
        gate_enabled = gate_enabled_for(ps, strategies, _gate_req)
        tracker = build_gate_tracker(
            ps, start_date, end_date, enabled=gate_enabled)
        gate_trackers[ps.id] = tracker
        entries.append({
            "ps": ps, "strategies": strategies, "portfolio": portfolio,
            "gate_enabled": gate_enabled, "gate_summary": gate_summary(tracker, ps),
            "ca_missing": ca_missing,
            "pit_enabled": pit_enabled,
            "signal_universe": _entry_signal_universe,
            # 名额分配口径（P0）：整批各组合可能不同（组合 JSON 各自配置）
            "open_rank": build_open_rank_snapshot(_industry_settings),
            "pit_snapshot": build_pool_pit_snapshot(
                db, ps, req, pit_enabled, pit_timeline, _entry_signal_universe),
        })

    if _industry_enabled:
        # 整批共享一份行业轴（同一运行区间）；取数失败内部 fail-open。
        industry_tracker = build_industry_tracker(start_date, end_date)

    klines_by_ps: Dict[int, dict] = {}
    signal_by_ps: Dict[int, dict] = {}
    # XB-1：成员组合的信号诊断（只取 external_skipped，用于「未参与回测」标注；
    # 无外部文件公式时为空 → 不改任何既有告警）
    external_skip_by_ps: Dict[int, dict] = {}
    dq_by_ps: Dict[int, dict] = {}
    period_warnings_by_ps: Dict[int, List[str]] = {}
    names: Dict[str, str] = {}
    for e in entries:
        ps = e["ps"]
        # 与装配层共用同一历史全域集合（PIT 开启时），保证取数/信号/闸门三处同口径
        _universe = e.get("signal_universe")
        pool_for_kl = sorted(_universe) if _universe is not None else _pool_stocks(ps, db)
        # F1 数据质量：每个成员组合独立统计（池/口径可能不同）
        dq_stats: dict = {}
        full = build_klines(
            ps, start_date, end_date, db, dividend_mode=accounting_mode,
            pool_codes=pool_for_kl, stats=dq_stats,
        )
        dq_by_ps[ps.id] = summarize_data_quality(
            dq_stats, full, pool_for_kl, start_date, end_date)
        klines_by_ps[ps.id] = full
        # B1：逐成员复核 1w/1mon 末根周期完整性（只打标 + 告警）
        period_warnings_by_ps[ps.id] = _mark_partial_period_tails(full)
        _sig_diag: dict = {}
        signal_by_ps[ps.id] = build_signal_cache(
            ps, full, db, start=start_date, dividend_mode=signal_mode,
            signal_universe=_universe, diagnostics=_sig_diag)
        external_skip_by_ps[ps.id] = _sig_diag.get("external_skipped") or {}
        names.update(_pool_stock_names(ps, db))

    # 共享时间轴：各组合行情按 code 合并（同一 code 复权口径相同，先到先得）
    merged: dict = {}
    for full in klines_by_ps.values():
        for code, periods in (full or {}).items():
            merged.setdefault(code, periods)
    klines_full = _slice_klines_from(merged, start_date)
    # P1-5：整批共享同一份行情，指纹只需算一次，写入每条子记录快照。
    _data_fp = build_data_fingerprint(klines_full, start_date, end_date)
    if not klines_full:
        raise ValueError(
            f"未取到任何行情数据：区间 {start_date}~{end_date}，"
            f"组合 {'、'.join(str(e['ps'].id) for e in entries)}")
    signal_cache: dict = {}
    for cache in signal_by_ps.values():
        signal_cache.update(cache or {})

    benchmark_data = build_benchmark_data(
        entries[0]["ps"], start_date, end_date, db, dividend_mode=accounting_mode)

    initial_total = sum(
        (Decimal(str(e["ps"].initial_capital or 0)) for e in entries), Decimal("0"))
    group = BacktestRunGroup(
        name=getattr(req, "name", "") or "多组合回测",
        status="running",
        pairing_plan_id=getattr(req, "pairing_plan_id", None),
        params_snapshot=json.dumps({
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "dividend_mode": dividend_mode,
            "execution": exec_snapshot,
            "portfolios": [e["ps"].id for e in entries],
            "initial_capital": str(initial_total),
            # N1 口径标记：多组合共用「资金审批内核」（cash_allocator），但各组合
            # 虚拟现金独立、不跨组合划转；算法语义一变必须改版本号。
            "multi_portfolio": True,
            "multi_portfolio_version": MULTI_PORTFOLIO_VERSION,
            # 流动性口径（2026-11-19）：组内各记录同口径，缺键=旧口径 same_day_bar。
            "liquidity_caliber": liquidity_caliber,
            # 滑点分母口径（2026-12-05）：同上，缺键=旧口径 same_day_bar。
            "slippage_caliber": slippage_caliber,
            "slippage_caliber_source": slippage_caliber_source,
            # 0021 E2：会话池动态额度（缺键/None=旧行为）。
            "capital_pool_plan": getattr(req, "capital_pool_plan", None),
            # 时点股票池 run 级覆盖（None=跟随各组合）；成员记录各自快照记 source。
            "pool_pit_enabled": getattr(req, "pool_pit_enabled", None),
            # 退出模式（2026-12-24，run 级）：组级记录一份，成员记录各自写同一
            # 组值；各组合无退出模式配置 → source 只有 run（显式下发）/ default。
            "exit_mode": _exit_mode,
            "time_stop_bars": _time_stop_bars,
            "exit_mode_source": _exit_mode_source,
        }, ensure_ascii=False, sort_keys=True),
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    group_id = group.id

    records: Dict[int, int] = {}
    try:
        for e in entries:
            ps = e["ps"]
            rec = BacktestRecord(
                portfolio_strategy_id=ps.id,
                run_group_id=group_id,
                name=f"{group.name} / {ps.name}",
                start_date=start_date,
                end_date=end_date,
                status="running",
                params_snapshot=build_params_snapshot(
                    ps, dividend_mode=dividend_mode,
                    stock_pool_ids=portfolio_pool_ids(db, ps),
                    equity_cap_mode=portfolio_settings.get_equity_cap_mode(ps.id),
                    capacity_model_version=capacity_version,
                    liquidity_caliber=liquidity_caliber,
                    liquidity_caliber_source=liquidity_caliber_source,
                    slippage_caliber=slippage_caliber,
                    slippage_caliber_source=slippage_caliber_source,
                    daily_loss_basis=(daily_loss_basis if daily_loss_basis in
                                      ("equity", "initial") else
                                      (getattr(ps, "daily_loss_basis", None) or "equity")),
                    # 退出模式随 run 级注入同步冻结进成员快照（params_snapshot
                    # 与增量指纹共用本构造，故两处口径一致）。
                    exit_mode=_exit_mode,
                    time_stop_bars=_time_stop_bars,
                    exit_mode_source=_exit_mode_source,
                    stochastic_slippage_bps=_stoch_bps,
                    stochastic_seed=_stoch_seed,
                    data_start=start_date,
                    strategies=e["strategies"],
                    stock_pool_codes=pool_composition(ps, db),
                    market_gate_enabled=e["gate_enabled"],
                    gate_summary=e["gate_summary"],
                    corporate_actions={
                        "version": CORPORATE_ACTION_VERSION,
                        "enabled": (
                            bool(getattr(ps, "corporate_actions_enabled", False))
                            or dividend_mode == "exact"),
                        "forced_by_exact_mode": dividend_mode == "exact",
                        "dividend_reinvest_enabled": bool(
                            getattr(ps, "dividend_reinvest_enabled", False)),
                        "suspension_dispose_days": int(
                            getattr(ps, "suspension_dispose_days", 0) or 0),
                        "delist_force_close_enabled": bool(
                            getattr(ps, "delist_force_close_enabled", False)),
                        "event_count": len(ca_timeline) if ca_timeline is not None else 0,
                        "events_digest": (
                            ca_timeline.digest()
                            if ca_timeline is not None and len(ca_timeline) else None),
                        "missing_count": len(e.get("ca_missing") or []),
                        "missing_codes": list(e.get("ca_missing") or [])[:50],
                        "coverage_status": (
                            "corporate_actions_missing"
                            if e.get("ca_missing") else "complete"),
                    },
                    pool_timeline=e["pit_snapshot"],
                    execution=exec_snapshot,
                    open_rank=e.get("open_rank"),
                ),
                evaluation_profile=evaluation_profile,
            )
            attach_data_fingerprint(rec, _data_fp)
            db.add(rec)
            db.commit()
            db.refresh(rec)
            records[ps.id] = rec.id

        _bt_cfg = (load_config() or {}).get("backtest") or {}
        # K1 协作式取消：整批子记录共享同一令牌（取消任一子记录即中止整批）
        cancel_event = backtest_cancel.register(list(records.values()))
        results = BacktestEngine().run_multi(
            [e["portfolio"] for e in entries],
            klines=klines_full,
            signal_cache=signal_cache,
            benchmark_data=benchmark_data,
            stock_names=names,
            gate_trackers=gate_trackers,
            industry_tracker=industry_tracker,
            pending_order_max_days=int(_bt_cfg.get("pending_order_max_days", 20)),
            run_options=exec_flags,
            cancel_check=cancel_event.is_set,
            capital_pool_plan=getattr(req, "capital_pool_plan", None),
        )
        if results.get("_canceled"):
            progress = results.get("_progress") or {}
            msg = ("用户取消：已跑 %s/%s 根 bar"
                   % (progress.get("done_bars", 0), progress.get("total_bars", 0)))
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            for rid in records.values():
                _rec = db.get(BacktestRecord, rid)
                if _rec is not None and _rec.status == "running":
                    _rec.status = "canceled"
                    _rec.error_message = msg
                    _rec.completed_at = now_utc
            _grp = db.get(BacktestRunGroup, group_id)
            if _grp is not None:
                _grp.status = "canceled"
                _grp.error_message = msg
                _grp.finished_at = now_utc
            db.commit()
            return {
                "run_group_id": group_id,
                "records": [],
                "aggregate": None,
                "canceled": True,
            }
        decisions = results.pop("_decisions", []) if isinstance(results, dict) else []
        _exec_stats = results.pop("execution_stats", {}) if isinstance(results, dict) else {}
        # 2026-12-23（死链修复）：sqrt 容量模型替代成交量闸的汇总说明（None=未发生）
        _cap_vol_note = (
            results.pop("_capacity_volume_gate_note", None)
            if isinstance(results, dict) else None)
        per_portfolio: Dict[int, dict] = {}
        for e in entries:
            ps = e["ps"]
            res = results.get(ps.id) or {
                "trades": [], "snapshots": [], "strategy_snapshots": {},
                "evaluations": {}, "strategy_evaluations": {},
                "pending_orders": [], "pending_order_count": 0,
            }
            # 决策事件按 portfolio_id 归属（引擎只用全局 recorder 收集一次）
            res["decisions"] = [
                d for d in decisions
                if d.get("portfolio_id") in (None, ps.id)
            ]
            per_portfolio[ps.id] = res
            _persist_result(db, records[ps.id], ps.id, res, e["strategies"], ps.initial_capital)
            rec = db.get(BacktestRecord, records[ps.id])
            if rec is not None:
                # 先保持 running：等下面各成员派生分析同步完成后再统一翻 completed，
                # 否则列表/详情会先看到已完成、持续性检验等仍空白/计算中。
                # 同上：成功完成即清空启动恢复可能写入的失败原因
                rec.error_message = None
                # F1 数据质量冻结（只观测）：成员记录各自保存自己的取数质量。
                rec.data_quality_json = json.dumps(
                    dq_by_ps.get(ps.id), ensure_ascii=False, default=str)
                _cap_warning = build_amount_cap_warning(
                    e.get("strategies") or [], _exec_stats,
                    res.get("snapshots") or [],
                    getattr(ps, "position_sizing", "dynamic"),
                    getattr(ps, "equity_cap", None),
                    getattr(ps, "initial_capital", None),
                    decisions=res.get("decisions") or [],
                    trades=res.get("trades") or [],
                )
                _rec_warnings: List[str] = []
                _rec_warnings.extend(period_warnings_by_ps.get(ps.id) or [])
                # XB-1：该成员的外置公式未参与回测（无外部文件公式时为空）
                _ext_skipped = external_skip_by_ps.get(ps.id) or {}
                for _strat in (e.get("strategies") or []):
                    if _strat.id in _ext_skipped:
                        _rec_warnings.append(
                            _external_skip_warning(
                                _strat, _ext_skipped[_strat.id]))
                if _cap_vol_note:
                    _rec_warnings.append(_cap_vol_note)
                if res.get("pending_order_count"):
                    _rec_warnings.append(
                        f"回测结束时仍有 {res['pending_order_count']} 笔信号未成交")
                if _cap_warning:
                    _rec_warnings.append(_cap_warning)
                if not res.get("trades"):
                    _rec_warnings.append(
                        "本次回测 0 笔成交（全程空仓）：请检查容量上限 equity_cap、"
                        "单笔金额上限与初始资金是否过小（单笔目标不足 1 手会被拒单），"
                        "或股票池/信号在区间内无有效买入信号。")
                _missing = e.get("ca_missing") or []
                if _missing:
                    _rec_warnings.append(
                        f"公司行为未回填 {len(_missing)} 只"
                        f"（corporate_actions_missing）："
                        f"{'、'.join(_missing[:20])}"
                        f"{f' 等 {len(_missing)} 只' if len(_missing) > 20 else ''}。"
                        f"exact 档对这批票的除权日附近结果可能偏差，请补跑同步后重跑。")
                rec.warnings_json = (
                    json.dumps(_rec_warnings, ensure_ascii=False)
                    if _rec_warnings else None)
                # 与单组合同源冻结 P2/P3，成员详情无需重取 K 线重建反事实。
                rec.validation_json = json.dumps(
                    build_validation_verdict(
                        res, klines_by_ps.get(ps.id) or {}, ps, db),
                    ensure_ascii=False, default=str,
                )
            db.commit()

        aggregate = aggregate_run_group(
            per_portfolio, initial_total,
            {e["ps"].id: Decimal(str(e["ps"].initial_capital or 0))
             for e in entries})

        # 与单组合 run_backtest 同一收尾链路（compute_post_backtest_analyses）：
        # 危机 Alpha / 稳健性 / 市场状态×绩效 / 持续性检验在各成员/组仍 running
        # 时同步算完，再统一翻 completed——避免外界先看到「已完成」而持续性检验
        # 等仍空白（导出报告「本次回测未计算」占位）。单成员异常不影响其它成员。
        for e in entries:
            ps = e["ps"]
            rid = records.get(ps.id)
            if rid is None:
                continue
            _mark_run_stage(rid, "派生分析")
            res = per_portfolio.get(ps.id) or {}
            try:
                compute_post_backtest_analyses(
                    db, rid, ps, res.get("snapshots") or [],
                    start_date, end_date)
            except Exception:
                db.rollback()
                logger.warning(
                    "多组合回测成员 #%s 收尾分析失败（回测结果不受影响）",
                    rid, exc_info=True)

        _done_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        for rid in records.values():
            rec = db.get(BacktestRecord, rid)
            if rec is not None and rec.status == "running":
                rec.status = "completed"
                rec.error_message = None
                rec.completed_at = _done_utc
        group = db.get(BacktestRunGroup, group_id)
        if group is not None:
            group.status = "completed"
            group.error_message = None
            group.aggregate_json = json.dumps(
                aggregate, ensure_ascii=False, default=str)
            group.finished_at = _done_utc
        db.commit()

        return {
            "run_group_id": group_id,
            "records": [
                {
                    "portfolio_strategy_id": pid,
                    "record_id": rid,
                    "trades_count": len(per_portfolio[pid].get("trades") or []),
                    "snapshots_count": len(
                        _dedup_daily_by_date(per_portfolio[pid].get("snapshots") or [])),
                }
                for pid, rid in records.items()
            ],
            "aggregate": aggregate,
        }
    except TDXConnectionError as exc:
        # 通道故障单独文案：组与所有成员记录都点明是通达信通道问题。
        db.rollback()
        msg = tdx_connection_failed_message(exc)
        g = db.get(BacktestRunGroup, group_id)
        if g is not None:
            g.status = "failed"
            g.error_message = msg
        for rid in records.values():
            rec = db.get(BacktestRecord, rid)
            if rec is not None and rec.status == "running":
                rec.status = "failed"
                rec.error_message = msg
        db.commit()
        raise
    except Exception as exc:
        db.rollback()
        g = db.get(BacktestRunGroup, group_id)
        if g is not None:
            g.status = "failed"
            g.error_message = str(exc) or repr(exc)
        for rid in records.values():
            rec = db.get(BacktestRecord, rid)
            if rec is not None and rec.status == "running":
                rec.status = "failed"
                rec.error_message = str(exc) or repr(exc)
        db.commit()
        raise
    finally:
        backtest_cancel.release(list(records.values()))


def _serialize_run_group(g) -> dict:
    return {
        "id": g.id,
        "name": g.name,
        "status": g.status,
        "error_message": g.error_message,
        "pairing_plan_id": getattr(g, "pairing_plan_id", None),
        # 0021 E3：聚合曲线一旦落库即为冻结只读，接口不再重算。
        "aggregate_frozen": bool(g.aggregate_json),
        "params_snapshot": json.loads(g.params_snapshot) if g.params_snapshot else None,
        "started_at": g.started_at,
        "finished_at": g.finished_at,
    }


def cancel_run_group(db: Session, group_id: int) -> Optional[dict]:
    """组级取消（0021 E3）：对组内所有运行中成员置位取消令牌。

    成员共享同一个取消事件，任一成员取消都会中止整批；本函数把「组级入口」
    显式化。返回 ``None``=组不存在；``cancel_requested=[]``=没有可取消成员。
    """
    from core.models import BacktestRunGroup

    g = db.get(BacktestRunGroup, group_id)
    if g is None:
        return None
    rows = (
        db.query(BacktestRecord)
        .filter(BacktestRecord.run_group_id == group_id,
                BacktestRecord.status == "running")
        .order_by(BacktestRecord.id)
        .all()
    )
    requested = [r.id for r in rows if backtest_cancel.cancel(r.id)]
    return {
        "group_id": group_id,
        "status": g.status,
        "running_members": [r.id for r in rows],
        "cancel_requested": requested,
        "all_batch": True,
    }


def delete_run_group(db: Session, group_id: int) -> Tuple[bool, Optional[str]]:
    """删除多组合回测批（run group）+ 全部成员记录及其子表。

    返回 (ok, error_message)：
    - 不存在 → (False, "多组合回测批不存在")，路由据此 404
    - 组或任一成员 status=running → (False, "多组合回测批运行中，请先取消或等待完成再删除")，路由据此 409
      （运行中成员仍在写库，并发删除会破坏其写入；请先「取消整批」等引擎退出）
    - 成功 → (True, None)
    """
    from core.models import BacktestRunGroup

    g = db.get(BacktestRunGroup, group_id)
    if g is None:
        return False, "多组合回测批不存在"
    members = (
        db.query(BacktestRecord)
        .filter(BacktestRecord.run_group_id == group_id)
        .all()
    )
    if g.status == "running" or any(r.status == "running" for r in members):
        return False, "多组合回测批运行中，请先取消或等待完成再删除"
    for rec in members:
        for model in (
            BacktestTrade, BacktestDailySnapshot, BacktestEvaluation,
            BacktestDecisionEvent, BacktestCrisisAlpha,
            BacktestMarketRegimeAnalysis, BacktestRobustnessAnalysis,
            BacktestPersistenceAnalysis,
        ):
            db.query(model).filter_by(backtest_record_id=rec.id).delete()
        db.delete(rec)
    db.delete(g)
    db.commit()
    return True, None


def list_run_groups(db: Session) -> list:
    """多组合回测批（run group）列表，按 id 倒序。"""
    from core.models import BacktestRunGroup

    rows = db.query(BacktestRunGroup).order_by(BacktestRunGroup.id.desc()).all()
    return [_serialize_run_group(g) for g in rows]


def get_run_group(db: Session, group_id: int) -> Optional[dict]:
    """批详情：组信息 + 子记录列表 + 聚合曲线。None=不存在。"""
    from core.models import BacktestRunGroup

    g = db.get(BacktestRunGroup, group_id)
    if g is None:
        return None
    payload = _serialize_run_group(g)
    payload["aggregate"] = (
        json.loads(g.aggregate_json) if g.aggregate_json else None)
    rows = (
        db.query(BacktestRecord)
        .filter(BacktestRecord.run_group_id == group_id)
        .order_by(BacktestRecord.id)
        .all()
    )
    payload["records"] = [_serialize_record(r) for r in rows]
    return payload


def recover_stale_running(db: Session, max_age_minutes: int = 30) -> int:
    """启动时把超时仍 running 的记录置 failed（进程崩溃/重启恢复，#5）。"""
    cutoff = datetime.now() - timedelta(minutes=max_age_minutes)
    rows = db.query(BacktestRecord).filter(
        BacktestRecord.status == "running", BacktestRecord.created_at < cutoff
    ).all()
    for r in rows:
        r.status = "failed"
    db.commit()
    return len(rows)
