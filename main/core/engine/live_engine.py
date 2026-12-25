"""LiveEngine — 实盘端到端引擎（0009 切片4）。

定时拉 Bar（BarPoller）→ Portfolio.on_bar 取信号/风控 → HttpBridgeDispatcher 真实下单
→ 落 live_orders/live_trades。引擎核心（Portfolio/ExecutionEngine）复用回测逻辑，
仅注入 HttpBridgeDispatcher + LiveT1Checker 替换 Simulated*。

成交时机：当根 bar 立即成交（实盘无「下一 bar」可等），桥受理即视为成交，
成交价首期用 bar.close（OrderEvent.price），真实价切片5 /deals 回填。

持仓恢复（recover）：Core 重启后从 live_trades 重放，重建 StrategyContext.positions
与 Account.cash，保证恢复后的持仓结构与在线时一致。虚拟现金以成本计（§93）。
"""
import asyncio
import functools
import json
import logging
import math
import os
import random
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from typing import (
    AsyncIterator, Callable, Dict, List, Optional, Set, Tuple,
)
from uuid import uuid4

from sqlalchemy import case, func, or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import DetachedInstanceError

from .portfolio import Portfolio
from .position import Position
from core.runtime import process_tag
from .format import dec_money, dec_price, fmt_money, fmt_pct, fmt_price
from .execution_engine import ExecutionEngine, LiveT1Checker
from .cash_allocator import (
    REASON_INSUFFICIENT_CASH,
    allocate_batch_buys,
    compute_capital_pool_weights,
    normalize_capital_pool_mode,
)
from .equal_weight import (
    REASON_BELOW_LOT,
    REASON_BELOW_MIN,
    cap_qty_by_amount,
    compute_equity_eff,
    over_cap_positions,
    plan_equal_weight_batch,
    resolve_order_amount_cap,
)
from .corporate_actions import (
    apply_day as apply_corporate_day,
    CorporateActionTimeline,
    KIND_DELIST_CLOSE,
    KIND_REINVEST,
    KIND_SPLIT,
    KIND_SKIP_CASH,
)
from .event import BarEvent, OrderEvent, TradeEvent
try:
    from .http_bridge_dispatcher import (
        HttpBridgeDispatcher,
        BridgeUnavailableError,
        BridgeOrderRejected,
        BridgeOrderIdError,
    )
except Exception:
    class BridgeUnavailableError(RuntimeError):
        pass

    class BridgeOrderRejected(RuntimeError):
        pass

    class BridgeOrderIdError(BridgeOrderRejected):  # type: ignore
        pass

    HttpBridgeDispatcher = object  # type: ignore
from .bar_poller import (
    BarPoller,
    QuotePollingWindow,
    latest_completed_bar,
    parse_bar_time,
    to_ohlcv,
)
# TradingCalendar 为 live 专属（仅实盘引擎及其协作者使用，回测不依赖），
# 0010 后续迁入 live 子包；旧路径 core.engine.trading_calendar 保留 re-export shim。
from .live.calendar import TradingCalendar
from .live.snapshot_bars import SnapshotBarSynthesizer
from .live.tq_minute_probe import TqMinuteProbe, DEFAULT_INTERVAL_SECONDS as _TQ_PROBE_INTERVAL
# 时间/周期/数值工具归 live 协作者子包（core.engine.live.timing，0010 步骤 0）；
# re-export 其中被测试直接 import 的符号（now_shanghai/periods_on_boundary/_CST），
# 保持 core.engine.live_engine 命名空间可见。
from .live.timing import (
    _CST,
    _parse_insert_utc,
    now_shanghai,
    periods_on_boundary,
)
from .live.event_bus import EventBus
from .live.gap_report import compress_missing_segments
from .live.cross_check import (
    compare_closes, format_report, pick_sample, positive_price,
)
# 外部信号注入源（通达信条件预警文件 → 公式名匹配策略 → 注入 signal_cache）
from .live.external_signal_source import (
    ExternalSignalFileSource,
    normalize_external_symbol,
    DROP_REASON_TEXT,
)
# 外部信号单台账（只读观测：写入失败绝不影响交易链路）
from .live.external_signal_records import (
    claim_drift_alert,
    latest_block_reasons,
    load_verifiable_slots,
    mark_slot_injected,
    mark_slot_status,
    mark_slot_verified,
    query_orders_for_signal,
    record_trigger,
    record_dropped,
    touch_slot,
    trigger_status,
)
# XB-2：外部信号显式绑定（来源=外部文件的公式 → 绑定策略）
from .live.external_binding import (
    SOURCE_EXTERNAL_FILE as EXTERNAL_SOURCE, bindings_text,
)
from ..models.live_external_signal import (
    SLOT_INJECTED,
    STATUS_ALERT_ONLY,
    STATUS_DISAPPEARED,
    STATUS_GATE_BLOCKED,
    STATUS_INJECTED,
    STATUS_INVALID,
    STATUS_NO_POSITION,
    STATUS_NO_STRATEGY,
    STATUS_OUT_OF_SCOPE,
    STATUS_PERIOD_IGNORED,
    STATUS_RECONFIRMED,
    STATUS_SUPERSEDED,
    STATUS_UNBOUND,
    STATUS_UNVERIFIED,
)
from .live.context import EngineContext
from .live.market_data import (
    MarketDataService,
    _FORMULA_META_KEYS,
    _STARTUP_ONLY_PERIODS,
)
from .live.order_machine import (
    OrderStateMachine,
    detach_loaded,
    _ORDER_REF_MATCH_TIMEOUT,
    _ORDER_INSERT_TOLERANCE,
    _ORDER_STATUS_FILLED,
    _ORDER_STATUS_PARTIAL_CANCELED,
    _ORDER_STATUS_CANCELED,
    _ORDER_STATUS_JUNK,
    _ORDER_STATUS_TERMINAL_CANCELED,
    _ORDER_STATUS_TERMINAL_REJECTED,
    _UNTRACEABLE_MARKER,
    _MANUAL_REVIEW_MARKER,
)
from .live.breaker import BreakerService
from .live.account_risk import AccountRiskService
from .live.daily_closer import DailyCloser
from . import period_semantics as ps
from .market_rules import session_allows_bar, tick_size
from .decision import DecisionRecorder
from .capital_shadow import build_shadow_payload
from .capital_enforce import portfolio_delta, release_all
from .capital_reconcile import reconcile as reconcile_capital
from .regime import CausalRegimeTracker
from ..config import load_config, pending_risk_close_enabled, channel_offline_block_buys
from ..services.notify_service import notify
from core.models import (
    LiveAccountPositionSnapshot, LiveAccountSnapshot, LiveCashFlow,
    LiveDailyRiskJudgement,
    LiveDecisionEvent, LiveBarOrderMark, LiveOrder, LivePositionPeak,
    LivePositionScope,
    LiveSession, LiveSessionPortfolio, LiveSignal, LiveTrade,
    LiveCorporateAction, LiveCapitalShadow,
    LiveApprovalQueue, LiveManualAction, LiveOutOfPoolDecision,
    LivePortfolioDaily,
    LiveSessionPendingChange,
    PortfolioStrategy, Strategy,
    Formula,
)
from core.tq.formula import TQFormula
from core.tq.utils import TDXLockTimeout
from core.engine.live.order_status import (
    order_status_note, strip_status_markers)
from tq_iquant_shared.constants import SignalType, TradeType

logger = logging.getLogger(__name__)

# B（2026-12-25）：T+1 待平仓状态机的持久化标记。
# 跨重启恢复不新建表/不加列（约束：只允许 A 的一个可空列），复用 live_orders：
#   order_type = "pending_risk_close"（不参与任何在途/deferred 状态机）
#   status     = "canceled"（终态，不会被回填/重发）
#   error_message = "pending_risk_close|<json>"（json.state = pending / done）
_PENDING_RISK_CLOSE_ORDER_TYPE = "pending_risk_close"
_PENDING_RISK_CLOSE_PREFIX = "pending_risk_close|"


def _pending_risk_close_row_state(row) -> Optional[str]:
    """标记行 ``state``（pending/done）；解析失败返回 None。"""
    try:
        raw = str(getattr(row, "error_message", "") or "")
        if not raw.startswith(_PENDING_RISK_CLOSE_PREFIX):
            return None
        data = json.loads(raw[len(_PENDING_RISK_CLOSE_PREFIX):])
    except (TypeError, ValueError, AttributeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("state")


def _is_risk_sell_order(order) -> bool:
    """是否为风控卖单（止损/止盈/移动止损/时间止损 time_stop）。

    与 Class 内同名静态方法的差别：额外把 ``CLOSE + signal_name=time_stop``
    （时间止损复用 CLOSE 触发全平，见 backtest_engine._is_risk_sell_order）算作风控
    卖单——待平仓状态必须覆盖它，否则时间止损同样会被 T+1 吞掉。
    """
    if getattr(order, "trade_type", None) != TradeType.SELL:
        return False
    if order.signal_type in _RISK_SELL_SIGNAL_TYPES:
        return True
    return (order.signal_type == SignalType.CLOSE
            and getattr(order, "signal_name", "") == "time_stop")


def _pending_risk_close_payload(item: dict, state: str) -> str:
    """待平仓标记行的 error_message（前缀 + JSON；失败时输出最小可用串）。"""
    try:
        trig = item.get("trigger_time")
        payload = {
            "state": state,
            "trigger_time": (trig.isoformat() if hasattr(trig, "isoformat") else trig),
            "trigger_price": (str(item.get("trigger_price"))
                              if item.get("trigger_price") is not None else None),
            "reason": item.get("reason"),
            "signal_type": getattr(item.get("signal_type"), "value",
                                   item.get("signal_type")),
        }
        return _PENDING_RISK_CLOSE_PREFIX + json.dumps(payload, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return _PENDING_RISK_CLOSE_PREFIX + '{"state":"pending"}'

# 2026-12-15：同线程活跃写事务会话（SQLite 单写者）。
# `_capture_account_snapshot` 的外层 db 事务尚未提交期间，观测类写入
# （差异台账 live_reconciliation_diffs / risk 事件落 LiveDecisionEvent）若另开
# SessionLocal 会与自身外层未提交事务抢写锁，白等 busy_timeout(5s) 后报
# "database is locked" 并丢台账行。登记外层会话后，这些观测写入复用同一连接
# 并包在 SAVEPOINT 里：随外层 commit 一起落库，失败只回滚 savepoint 不污染外层。
_AMBIENT_WRITE_SESSION = threading.local()


@contextmanager
def _ambient_write_session(db):
    prev = getattr(_AMBIENT_WRITE_SESSION, "session", None)
    _AMBIENT_WRITE_SESSION.session = db
    try:
        yield db
    finally:
        _AMBIENT_WRITE_SESSION.session = prev


def _current_ambient_write_session():
    return getattr(_AMBIENT_WRITE_SESSION, "session", None)

# 外部预警信号的方向分类：买入类走原开仓闸门（资金/槽位/单仓/敞口/现金），
# 卖出类跳过仓位与资金检查，但受「无持仓不卖」「T+1 可用不足拒单」约束。
# 其它 signal_type 视为不可解析动作：忽略 + 节流告警，绝不猜方向、不默认买入。
_BUY_SIGNAL_TYPES = (SignalType.OPEN, SignalType.ADD)


def plan_split_count(
    quantity: int, amount: Decimal, threshold: Decimal, *,
    count: int = 0, min_qty: int = 0,
    volume_pct: Optional[float] = None, bar_volume: Optional[int] = None,
) -> int:
    """H3 切片笔数推导（纯函数，便于聚焦测试）。

    基线：``ceil(成交额 / 阈值)``；可选约束依次叠加：
    - ``count``：显式指定笔数（>0 覆盖基线）；
    - ``volume_pct``：单笔 ≤ bar 成交量 × 比例 → 至少需要多少笔；
    - ``min_qty``：子单不低于最小股数 → 笔数上限；
    最终夹到 ``[1, quantity]``，未配置任何增强字段时与旧逻辑逐字一致。
    """
    if threshold and threshold > 0:
        n = int((amount / threshold).to_integral_value(rounding=ROUND_CEILING))
    else:
        n = 1
    if count and count > 0:
        n = int(count)
    if volume_pct and float(volume_pct) > 0 and bar_volume:
        cap_shares = int(int(bar_volume) * float(volume_pct))
        if cap_shares > 0:
            n = max(n, int(math.ceil(quantity / cap_shares)))
    if min_qty and min_qty > 0:
        n = min(n, max(1, quantity // int(min_qty)))
    return max(1, min(n, max(1, int(quantity))))


def choose_requote_price(
    orig_price: Decimal, step: Decimal, is_buy: bool,
    latest: Optional[Decimal], max_ticks: int,
) -> Decimal:
    """H4 追价价格：固定 ±1 tick，或按最新价追且不超过 max_ticks 档。

    无最新价 / max_ticks<=0 时退回 ±1 tick（与旧行为一致）。买入方向只向上
    追、卖出方向只向下追，且至少追一档——防止把最新价算回原价附近。
    """
    base = orig_price + step if is_buy else orig_price - step
    if latest is None or max_ticks <= 0:
        return base
    if is_buy:
        return min(max(latest + step, orig_price + step),
                   orig_price + step * max_ticks)
    return max(min(latest - step, orig_price - step),
               orig_price - step * max_ticks)


_SELL_SIGNAL_TYPES = (SignalType.REDUCE, SignalType.CLOSE)
# 不可解析动作告警节流：每 50 条打印一次（计数从 1 开始，首条即告警）。
_UNPARSEABLE_WARN_EVERY = 50
# 外部信号收盘复核时间（2026-11-30）：15:06 起、每日一次。用 TQ 在已完成日线上
# 重算同公式，判定 reconfirmed / disappeared / unverified；只写台账与告警，
# 绝不撤单/改单。日线轮次 15:05 用 TQ 拉日线，错开 1 分钟减少通道争用。
_EXTERNAL_VERIFY_TIME = (15, 6)
# 盘前放行截止余量（2026-11-11）：桥通道 30s（一次 HTTP 往返 + 受理确认足够）；
# UI 自动化通道按 25s/单估算（点字段 + 键入价 + 等 4s 防覆盖 + 弹窗处置），
# 下限 120s、上限 240s——窗口 09:15–09:20 共 300s，上限避免把窗口压没。
_PRE_OPEN_BRIDGE_MARGIN = 30
_PRE_OPEN_UI_MARGIN_MIN = 120
_PRE_OPEN_UI_MARGIN_MAX = 240
_PRE_OPEN_UI_PER_ORDER = 25
# P2-4：盘前单「开盘越价校验」的重试截止（上海时间）。首根 1m bar 迟到、个别标的
# 缺 open、撤单一时未收敛时保留后续 1m bar 的重试机会；10:00 之后开盘价对撤单决策
# 已无意义，停止重试并记 risk 事件（action=skip/rule=open_check_timeout）。
_PRE_OPEN_OPEN_CHECK_DEADLINE = (10, 0)
# 日线级 deferred 单的「开盘档」放行窗口（2026-11-24）：回测成交价是**下一根日线
# bar 的 open**（次日开盘价），所以日线单在开盘时刻就该报出，不能等首根已闭合的
# 1m bar——首根迟到（实证 10:16 才来）时成交价变成盘中价，与开盘价偏移方向不定。
# 09:30 起集合竞价已结束、开盘价可得；09:35 后交给既有首根 bar 路径兜底。
_OPEN_RELEASE_START = (9, 30)
_OPEN_RELEASE_END = (9, 35)
# 卖出释放资金后的买单补放（2026-12-07）：收盘后同一轮 16 个开仓信号，按当时可用
# 现金只有 2 只能进 deferred；风控卖单成交回款后应当继续放行其余信号单。本机制只在
# 开盘后连续竞价段生效，每 30s 复核一次可用资金，资金冗余 5%（目标 5 万 → 需 5.25 万），
# 09:40 硬截止——再晚买入价与回测「次日开盘价」执行假设脱钩。
_FUND_RELEASE_START = (9, 30)
_FUND_RELEASE_DEADLINE = (9, 40)
_FUND_RELEASE_INTERVAL = 30
_FUND_RELEASE_BUFFER = Decimal("1.05")
# 尾段缩量兜底（2026-12-08）：09:30–09:35 只等全尺寸回款；09:35 起若仍无单能达到
# 1.05 全尺寸，才按信号顺序对「可用 ≥ 目标×80%」的单缩量到整手提交（沿用旧资金闸
# 的 80% 门槛与向下取整手）；09:40 终局再扫一次，仍不足 80% 的才交回常规过期/顺延。
# 缩量只影响仓位大小，委托价仍是当日开盘价，不破坏回测 next-open 的成交价口径。
_FUND_RELEASE_SHRINK_START = (9, 35)
_FUND_RELEASE_MIN_FILL_RATIO = Decimal("0.8")
# P2-6：桥离线恢复补派的拉取根数区间。断线 3 分钟 → ~8 根；30 分钟 → ~35 根；
# 上午断到下午（跨午休）按墙钟分钟放大但超过 240 根（约一个交易日）就封顶，
# 更早的 bar 不再尝试（跨日缺口直接不做补派，见 _plan_gap_recovery）。
_GAP_BACKFILL_MIN_BARS = 10
_GAP_BACKFILL_MAX_BARS = 240
# 日线及以上周期（与 Portfolio._DAILY_PERIODS 同口径）：这类轮次驱动日线策略，
# 峰值更新允许；盘中的分钟 bar 对「全为日线策略」的组合只是噪声（P1-2）。
_DAILY_PERIODS = ("1d", "1w", "1mon")
# 日线风控终审的取数宽限（2026-11-25）：16:00 取不到（本地日线未落盘）时每 60s
# tick 重试，至 16:30 仍未新鲜 → 当日按「未裁定」留档 + 告警并停止重试，绝不整夜
# 反复全池拉日线，也不拿昨日 bar 冒充今日裁定。
_DAILY_RISK_FINAL_GIVEUP = (16, 30)
# 风控卖出信号类型（与 backtest_engine._RISK_SELL_TYPES 同口径）：风控卖单追价
# （risk_chase_ticks / risk_chase_max_attempts）只作用于这些类型的 SELL；
# 普通 CLOSE/REDUCE 仍走 requote_enabled 的既有追价口径。
_RISK_SELL_SIGNAL_TYPES = frozenset({
    SignalType.STOP_LOSS, SignalType.TAKE_PROFIT, SignalType.TRAILING_STOP,
})

# P0-1（外部信号「假已注入」）：注入后若一笔委托都没产生，槽回 pending 并允许
# 有限次重试（资金释放/审批放行后能再下单）；达到上限后当日不再重复驱动
# _handle_bar，只留台账原因，避免同一槽无限空转。
_EXTERNAL_GATE_RETRY_LIMIT = 3

# 提交链三态返回（M2 一键全平上报口径）：受理 / 被拦 / 顺延。
# 旧调用点不读取返回值，改为返回字符串不影响既有行为；_submit_reason 由
# 具体闸门点覆盖（默认「闸门拦截」），供接口按票回显原因。
_SUBMIT_SUBMITTED = "submitted"
_SUBMIT_BLOCKED = "blocked"
_SUBMIT_DEFERRED = "deferred"
_SUBMIT_REASON_DEFAULT = "闸门拦截（详见决策事件）"
# 系统无鉴权：高危操作审计的操作者固定留痕，不伪造身份。
_SUBMIT_OPERATOR_UNKNOWN = "无鉴权，无法识别操作者"


def _allow_peak_update(portfolio: Portfolio, bar: BarEvent) -> bool:
    """P1-2：本 bar 是否允许抬净值峰值（回撤分母）。

    对齐回测的峰值更新频率：回测按策略自身 bar 更新（日线策略每日一次、分钟策略
    每根一次）。实盘日线策略额外收到 1m bar，若也抬峰会让回撤分母偏高 → 比回测
    更易熔断，且熔断后「次日恢复」也难回正。规则：
    - 日线及以上轮次（15:05 收盘落定 / 14:50 提前收盘）→ 抬峰；
    - 组合内存在分钟周期策略 → 抬峰（分钟回测本就每根更新，保持两端一致）；
    - 其余（全是日线及以上策略的盘中分钟 bar）→ 不抬峰，只刷新 last_bar/prev_close
      与熔断次日恢复判断（daily_loss 基准不受影响）。
    """
    period = (getattr(bar, "period", "") or "1m").lower()
    if period in _DAILY_PERIODS:
        return True
    return any(
        (getattr(s, "period", "") or "1m").lower() not in _DAILY_PERIODS
        for s in getattr(portfolio, "strategies", [])
    )


def _parse_hhmm(value, default: Tuple[int, int]) -> Tuple[int, int]:
    """``"HH:MM"`` → (时, 分)；缺省/非法回退 default（日线风控终审等时点用）。"""
    text = str(value or "").strip()
    if not text:
        return default
    try:
        hour, minute = text.split(":", 1)
        h, m = int(hour), int(minute)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return (h, m)
    except Exception:  # noqa: BLE001
        pass
    logger.warning("时点配置非法 %r，回退 %02d:%02d", value, *default)
    return default


def _finite_or_none(value):
    """非有限浮点（inf / -inf / nan / DBL_MAX 哨兵）→ None，其它类型原样返回。

    桥侧已做清洗，这里是落库/回写路径的兜底：QMT 对停牌或异常持仓会返回
    inf（实测 601989 market_value=Infinity），一旦进库，会话详情接口的
    json.dumps 会直接 500（Out of range float values are not JSON compliant）。
    """
    if value is None or isinstance(value, bool):
        return value
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value
    return num if math.isfinite(num) else None


def _allocate_proportional(weights: list, total: int) -> list:
    """按权重把 total 拆成整数（最大余数法），保证各项之和恰为 total。

    多组合策略共享同一 QMT 账户、各维护虚拟持仓：桥只给账户合计数量，
    镜面覆盖时按各策略既有持仓比例分摊，避免某一策略被整仓覆盖吞掉。
    """
    base = sum(weights)
    if not weights or base <= 0 or total <= 0:
        return [0 for _ in weights]
    raw = [w * total / float(base) for w in weights]
    alloc = [int(x) for x in raw]
    remainder = total - sum(alloc)
    order = sorted(range(len(weights)),
                   key=lambda i: (raw[i] - alloc[i], weights[i]), reverse=True)
    for i in range(remainder):
        alloc[order[i % len(order)]] += 1
    return alloc


class ManualActionError(RuntimeError):
    """I1 人工操作被拒（携带建议 HTTP 状态码，路由层直接映射）。

    - 400 参数/额度非法；409 会话状态或组合/持仓不允许；
    - 429 操作过于频繁（防误触连点）。
    """

    def __init__(self, message: str, http_status: int = 400):
        super().__init__(message)
        self.http_status = http_status


def _expected_minute_labels(start: Optional[datetime],
                            end: Optional[datetime], *,
                            has_1130_bar: bool = True) -> List[datetime]:
    """(start, end] 内属于 A 股连续竞价时段的 1m bar 标签（P2-6 缺口审计用）。

    bar 标签是分钟**终点**（09:31 表示 09:30–09:31 这根）：只统计
    09:30 < t ≤ 11:30 与 13:00 < t ≤ 15:00。跨日返回空（跨日缺口不做逐分钟
    期望，调用方按「跨日」语义记录起止即可）。上限 300 根防异常输入死循环。

    ``has_1130_bar``：按数据源形态区分上午收尾根。QMT/掘金桥源上午确有
    11:30 这根（09:31–11:30、13:01–15:00 各 120 根），保持 ``(9:30, 11:30]``，
    缺 11:30 仍算真缺口；TDX 原生 `.lc1` 与快照合成源上午最后一根是 11:29
    （全天 239 根），用 ``(9:30, 11:29]``，不把源里本就不存在的 11:30 计为
    应有根。13:00 只是桶锚点、不是 bar 标签，下午首根为 13:01。

    P1-2（2026-11-12）：正在形成的分钟（其完成时刻 = 下一分钟整点）不能计入
    「应有分钟」，否则每轮审计必缺 1 根、`action` 恒为 `partial`。该保护由调用方
    ``_plan_gap_recovery`` 完成——它把 ``gap_end`` 取成 ``(now − 1s)`` 截到分钟，
    **已是最后一根已闭合 bar 的标签**；本函数按闭区间 ``(start, end]`` 计入 `end`
    本身（`end=10:05` → 含 10:05）。2026-11-13 修：旧实现这里**又**减 1 秒，
    双端各减一次 → `gap_bars` 每轮恒少 1 根（审计口径失真）。
    """
    if start is None or end is None or start.date() != end.date():
        return []
    am_close = (11, 30) if has_1130_bar else (11, 29)
    labels: List[datetime] = []
    t = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    stop = end.replace(second=0, microsecond=0)
    while t <= stop and len(labels) <= 300:
        hm = (t.hour, t.minute)
        if (9, 30) < hm <= am_close or (13, 0) < hm <= (15, 0):
            labels.append(t)
        t += timedelta(minutes=1)
    return labels


def _position_code(row) -> str:
    """真实持仓行的代码归一：symbol 优先，桥通道回退 instrument+exchange。

    TDX/THS 的 get_positions 返回带后缀 symbol；QMT/掘金桥 /positions 行
    没有 symbol，只有 instrument（601827）与 exchange（SH）。只认 symbol
    会让导入/快照把全部行静默丢掉（2026-11-06 实证：桥 15 只持仓、导入 0 只、
    工作台持仓表为空）。口径与 _intraday_reconcile_diffs/_reconcile_positions
    一致：instrument.exchange。
    """
    if not isinstance(row, dict):
        return ""
    code = str(row.get("symbol") or "").strip()
    if code:
        return code
    inst = str(row.get("instrument") or "").strip()
    exch = str(row.get("exchange") or "").strip()
    if inst and exch:
        return "%s.%s" % (inst, exch)
    return ""


def _position_cost(row, volume: int) -> Decimal:
    """导入仓成本价：行内 cost 优先；cost 字段缺失时才回退「市值÷股数」；否则 0=未知。

    口径（2026-11-10 B5 定稿）：
    - 行的 cost 字段**存在且 > 0** → 直接用（券商合并均价，唯一风控基准）；
    - cost 字段存在但 **<= 0 或为 None**（送转/分红后成本为负，实测 300413=-475.00、
      300722=-10.93；或柜台/桥取不到成本，桥给 None）→ 返回 Decimal("0") 表示
      **成本未知**，**绝不**回退「市值÷股数」——那等于拿现价冒充成本：盈亏恒 0、
      风控失效，且成本随价格每轮漂移（36.430→36.360）。风控见 avg_cost<=0 跳过该票；
    - cost 字段**缺失**（旧桥/通道不给该列）且市值可用 → 「市值÷股数」估值兜底；
    - 两者都拿不到（停牌票 QMT 市值 Infinity→None）→ 0（未知）。
    """
    if "cost" in row:
        # 显式带 cost 列（含 None）→ 只信这一列。桥取不到成本时给的是 None
        # （QMT 客户端无可用成本属性），语义是「未知」而不是「没有这一列」：
        # 回退「市值÷股数」= 拿现价冒充成本（盈亏恒 0、成本每轮漂移、风控假触发）。
        raw = row.get("cost")
        if raw is None:
            return Decimal("0")
        try:
            cost = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            return Decimal("0")
        if cost != cost:  # NaN 守卫
            return Decimal("0")
        return cost if cost > 0 else Decimal("0")
    try:
        mv = Decimal(str(row.get("market_value") or 0))
        vol = Decimal(int(volume))
    except Exception:  # noqa: BLE001
        return Decimal("0")
    if mv > 0 and vol > 0:
        return mv / vol
    return Decimal("0")


def _is_share_count_change(before_qty: int, before_cost: Decimal,
                           qty: int, cost: Decimal) -> bool:
    """数量增加但「总成本基本不变」→ 送转/拆股等股本变动，不是外部真买入。

    券商合并均价在送转后按新股数摊薄：``cost × qty ≈ before_cost × before_qty``
    （总成本守恒）；外部买入必然抬高总成本（≈新买入金额）。因此只有数量增加且
    总成本不增时才判为股本变动。

    保守条件：两侧成本都有效（>0）才判定。任一未知（柜台负成本/0）一律按
    「外部买入」处理——宁可多扣现金，也不让虚拟净值凭空虚增。
    容差 0.5%：送转的总成本是守恒的（差异只来自浮点），真实买入的最小增量
    （1 手）相对大额持仓可能很小，容差过大会把真买入误判成送转。
    """
    if before_qty <= 0 or qty <= before_qty or before_cost <= 0 or cost <= 0:
        return False
    return (cost * Decimal(int(qty))
            <= before_cost * Decimal(int(before_qty)) * Decimal("1.005"))


def _position_market_value(row, volume: int, cost: Decimal) -> Decimal:
    """真实持仓行市值：market_value 优先，缺失时按 cost×volume 估算，都无 → 0。

    用于「池内继承仓位从起账现金扣除」的扣减（起账现金 = 该组合配置资金，2026-11-11
    P1-①）。池内继承仓是配置资金已变成的持仓，只镜像数量而不扣虚拟现金会让净值 =
    起账现金 + 继承市值 → 双计（2026-11-07 实证：基准 27 万 + 继承市值 5.59 万 →
    净值 32.59 万，20% 单仓 6.52 万而非 5.46 万）。池外仓不走此扣减（P1-②）。"""
    try:
        mv = Decimal(str(row.get("market_value") or 0))
    except Exception:  # noqa: BLE001
        mv = Decimal("0")
    if mv > 0:
        return mv
    if cost and cost > 0 and volume > 0:
        return cost * Decimal(int(volume))
    return Decimal("0")


# 深交所收盘时点（上海 15:00）。收盘后禁止新下单——报不进交易所，会成待报单
# 冻结持仓永不成交（真机 2026-08-14 id40-41，bar_time=15:02:42）。
# 用 bar.bar_time 判定（非墙钟：不依赖本机时钟/时区）。仅拦新落单，信号仍推。
# 提交前价格刷新可接受的快照年龄（秒）。同日但超过该年龄的采样不再当作
# 「实时价」用于报单（陈旧价不标注当新价），退回信号价并记真实年龄。
_SUBMIT_PRICE_MAX_AGE_SECONDS = 180

_MARKET_CLOSE_TIME = (15, 0)
# 盘中持仓对账节流（秒）：快照采集 5s/60s 级，对账判定 5 分钟一次足够
_INTRADAY_RECONCILE_INTERVAL = 300.0
# 人工干预（柜台被人手动动过平台账内仓）的观测闸门名：只打标 + 落审计事件，
# 不阻断交易、不改变风控优先级（判定与修正见 _note_manual_intervention /
# _detect_counter_cleared_holdings / _apply_close_counter_correction）。
_MANUAL_INTERVENTION_GATE = "manual_intervention"
# 外部/人工成交覆盖的「剩余可补量」下限（元）：部分覆盖后只补差额，差额低于该金额
# （或不足一手）就放弃并记决策事件——宁可少买，也不为零碎差额再报一张单。
_EXTERNAL_COVER_MIN_REMAINDER_AMOUNT = Decimal("1000")
# 柜台持仓行「连续缺失」确认次数：桥/TQ 单次返回不完整时不得据此清零虚拟账本
# （清仓是记账动作），连续两次采集都缺才算真清仓（会话内 60s 级采集）。
_COUNTER_ABSENT_CONFIRM = 2
# 展示层事件去重表上限（条）：同一 (bar_time, 组合, 策略, 票, 闸门/信号) 只推一次，
# 溢出按插入序淘汰最旧，长跑会话不无限增长（不参与任何交易判断）。
_EVENT_DEDUPE_MAX = 5000
# D 恢复期告警阈值：一次 recover 重建的 deferred 日线单超过该条数 → risk 事件提示
# 人工确认（不阻断启动）。正常单日单组合是「几只票 × 一个方向」级别，两位数意味着
# 日线轮被重复驱动或旧版本重复行未清理（2026-11-04 实证 6 条重复止损卖单）。
DEFERRED_RECOVER_ALERT_THRESHOLD = 10
# deferred 放行宽限（自然日）：正常应于 signal_bar_date 的下一交易日放行。日历
# fail-open 年份（未收录休市表且桥不可用）会把节后首个交易日误算成节中工作日，
# 导致 due 偏早、节前 deferred 单在节后首日被判过期取消。给 7 天宽限兜住长假。
_DEFERRED_RELEASE_GRACE_DAYS = 7
# 反转 close_next_open 顺延上限（自然日）：次日一字跌停/无成交时顺延到可成交的
# 首根 bar；从首次不可成交日起超过该天数仍不可成交 → 终态取消并记 untradable，
# 防停牌/长期锁定无限挂单。
_REVERSAL_UNTRADABLE_MAX_DAYS = 10
# 可重排拒单的重试上限（P1-3/P1-4，2026-11-11）：涨跌停拦截、桥明确拒单、盘前越价
# 撤单都不再一次性作废，而是回 deferred 等**次一交易日 due 窗口 / 同一交易日 09:31
# 首根 1m bar** 再试；首报 + 2 次重排 = 最多 3 次尝试，仍失败才落终态 rejected。
# 与「每单每日只尝试一次」不冲突：重排不改变当日已尝试的事实，绝不当日重报。
_DEFERRED_RETRY_MAX = 2
# 单只「实际可买金额 / 目标份额」低于该比例 → 视为缩量残仓，整笔跳过（不缩量）。
# 2026-11-16：仓位份额按「组合总资产 × single_open_ratio」计算，与回测一致；
# 资金不足时宁可少开一只，也不把 17% 的目标仓位当成正常开仓。阈值做成常量便于调整。
# 2026-12-01 取舍（明确不做的方案）：**不新增「按可用现金实时定量」开关**。
#   理由：① 可用现金是「今天能买多少」的约束，不是仓位分母；按它定量会让单只
#   仓位随可用资金漂移，与回测（总资产 × 比例）不可比；② 保留 80% 门槛 +
#   「按可用额向下取整手」的缩量已覆盖可用不足的情形（目标份额买不满时只缩这一
#   只，不做等比稀释）；③ 再开一个开关等于给同一件事两套口径，排查成本更高。
#   需要改基准时走「按柜台总资产重置基准」，而不是临时改用可用现金。
_MIN_FILL_RATIO = Decimal("0.8")

# 放行价在当日涨跌停区间内要留的安全跳数（2026-12-01）：002011/601100/002130/
# 002422/300019 的顺延单被柜台以「价格错误，超过涨跌停限制」拒单，根因是放行价
# 贴着本地推算的涨停（涨停−1 跳），而本地前收口径与柜台差 1–2 分即越界。
# 留 2 跳余量：买价 ≤ 涨停−2 跳、卖价 ≥ 跌停+2 跳，仍在可成交区间内（集合竞价
# 单一价撮合，成交价恒为开盘价），只牺牲「贴板价」的极端情形。
_RELEASE_LIMIT_SAFETY_TICKS = 2

# 开盘竞价未成交补报（2026-12-01 新增）。
# 事故链：前一交易日收盘出 18 只信号（策略上限 10 只持仓）→ 次日 09:15 集合竞价
# 放行 10 笔 → 竞价/开盘后一只未成交 → 09:20 后既没有回 deferred 队列（deferred
# 放行只认队列里的单），也没有「剩余名额补齐」逻辑 → 当日空仓。
# 本机制只补「当日盘前（09:15–09:21）放行、零成交且已撤/已判废」的 BUY 单：
#   * 窗口：交易日 09:31–14:57 内（开盘价与首根 1m bar 都齐了才补，且不靠近收盘）；
#   * 次数上限 / 最小间隔：同一逻辑单每日最多 2 次，两次至少隔 5 分钟；
#   * 价格偏离上限：相对**原委托价**（= 信号价经盘前让价/涨跌停夹取后的价）2%，
#     超出不补；补报价仍由 _refresh_release_price 定价并夹涨跌停内收 1 跳；
#   * 名额：缺口 = max_positions − 平台持仓 − 在途 BUY，按原委托先后顺序补前面的；
#   * 只当日有效、只补 BUY；SELL 仍由风控/撤单路径负责（sell_scope 口径不变）；
#   * 提交复用 _submit_one_order 全闸门（资金/T+1/涨跌停/在途/熔断/成交量），不绕过；
#   * 每次补报或不补报都落 decision 事件（原因、第几次、价格、结果）。
# 原则：宁可少补不许补过头——任何条件不满足都显式落「不补报」原因，不静默。
_REPLENISH_MAX_ATTEMPTS = 2
_REPLENISH_MIN_INTERVAL_SECONDS = 300
_REPLENISH_MAX_DEVIATION_PCT = Decimal("0.02")
#: 补报窗口（含起点、不含终点）
_REPLENISH_WINDOW = ((9, 31), (14, 57))
#: 候选委托的创建窗口（本地时间，含起点、不含终点）：盘前集合竞价放行段
_REPLENISH_CREATED_WINDOW = ((9, 15), (9, 21))


def _in_clock_window(hm: tuple, window: tuple) -> bool:
    """(时, 分) 是否落在左闭右开的时间窗内。"""
    return window[0] <= hm < window[1]


# 「下单确认失败」的可恢复性分类（2026-12-01）：事件里直接写明「可自动恢复 /
# 需人工」，避免运维只能看原始文案猜。
_UNCONFIRMED_AUTO_HINTS = ("无法置顶", "被其它窗口遮挡", "被其他窗口遮挡",
                          "置顶重试", "窗口未激活", "无法激活")
_UNCONFIRMED_MANUAL_HINTS = ("可视区未见", "未见基线之后", "未发送行",
                             "待用户确认", "自动确认已关闭", "找不到本次委托行")


def _unconfirmed_recoverability(message: str) -> tuple:
    """把确认失败文案映射成 (level, 可读说明)。

    level: ``auto``=重试即可自愈（窗口遮挡/未激活）；``manual``=必须人工处理
    （窗口里根本没这行/未发送行残留）；``unknown``=文案无法识别，按人工处理。
    """
    text = message or ""
    for hint in _UNCONFIRMED_AUTO_HINTS:
        if hint in text:
            return ("auto",
                    "可自动恢复：确认窗口被遮挡/未激活，下一次确认会重新激活并重试，"
                    "无需人工")
    for hint in _UNCONFIRMED_MANUAL_HINTS:
        if hint in text:
            return ("manual",
                    "需人工：交易信号窗口未出现本单待发送行（或残留未发送行），"
                    "请人工核对窗口并『取消』残留行后再重试")
    return ("unknown", "原因不明，按需人工处理：请核对交易信号窗口与委托表")
# 重排次数落库标记（写 live_orders.error_message，与 deferred_extended: 同惯例，
# 不新增模型列/迁移）。格式：deferred_retry:n=<次数>; <原因>
_RETRY_MARKER = "deferred_retry:n="
# P1-1（2026-12-24）：提前信号残量次日续做的原因前缀（写续做后 deferred 行的
# error_message，随 `_RETRY_MARKER` 之后；也是「已续做过一次」的重启可读标记）。
_ADVANCE_RESIDUAL_MARKER = "advance_residual_requeue:"
# P1-3（2026-12-24）：提前轮的量价列识别。提前轮的 1d bar 只把 close 换成 14:50
# 价，volume/amount/high/low 仍是当日累计到 14:51 的残缺值——引用这些列的公式
# 在提前轮判定等于拿不完整的量做决定（开关默认关；开启后这类策略本轮回退到
# 15:05 收盘落定判定，并落 advance_close_volume_untrusted 事件）。
_VOLUME_FORMULA_RE = re.compile(
    r"\b(VOL|VOLUME|AMOUNT|AMO|HHV|LLV)\b", re.IGNORECASE)
# 拒单归因（P1-3）：用户口径是「只有参数错误/资金不足/通道不支持这类真错误才终态」，
# 故默认**可重排**，命中下列真错误关键词才终态。
_REJECT_TERMINAL_HINTS = (
    "资金不足", "可用资金", "可用不足", "可用数量", "可用股份",
    "数量非法", "委托数量", "价格非法", "非交易时间", "不在交易时间",
    "停牌", "重复委托", "invalid", "not supported", "不支持",
    "order confirm dialog", "missing order", "requires price", "exceeds",
)
# 次日盘前（集合竞价）执行窗口：交易日 09:15（开盘集合竞价开始）至结束时间
# （默认 09:20，之后进入不可撤单撮合段，不再新报）。左闭右开，按 (时, 分) 判定。
# 09:15–09:20 可报可撤，09:20–09:25 只可报不可撤——我们在 09:20 停止新报，
# 把「提交 + 撤单」都留在可撤窗口内。
_PRE_OPEN_START = (9, 15)
_PRE_OPEN_DEFAULT_END = (9, 20)
# 盘前委托价的**可选让价上限**（%，相对信号价）。None（默认）= 不设上限：
# 委托价直接取「涨跌停内收 1 跳」（买 = 涨停−1 跳，卖 = 跌停+1 跳）。集合竞价
# 是单一价撮合，挂到板上不会买贵/卖低（成交价恒为开盘价），只把跳空漏单率压到
# 最低；配置 0–10 时才作为上限生效（买 min(涨停−1 跳, 信号价×(1+上限))）。
_PRE_OPEN_DEFAULT_PRICE_BIAS_PCT = None
# 成交价偏离监控默认阈值（%）：桥通道回填的成交价相对审批价（委托价）绝对偏离超过
# 该值即发 risk 事件。配置 config.live.fill_price_deviation_pct 覆盖，<=0 关闭。
_DEFAULT_FILL_PRICE_DEVIATION_PCT = Decimal("1.0")


def _fill_price_deviation_limit(value):
    """config.live.fill_price_deviation_pct → Decimal 阈值；<=0/非法回退默认。

    None 表示调用方未注入：读 load_config()（缺键/异常都回退默认），保证测试可注入、
    且默认开启（偏离无人感知本身就是这次要修的问题）。
    """
    if value is None:
        try:
            value = (load_config().get("live") or {}).get("fill_price_deviation_pct")
        except Exception:  # noqa: BLE001 配置不可读 -> 用默认
            value = None
    if value is None:
        return _DEFAULT_FILL_PRICE_DEVIATION_PCT
    try:
        pct = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return _DEFAULT_FILL_PRICE_DEVIATION_PCT
    if pct != pct:  # NaN 守卫：Decimal("nan") 可构造，比较恒 False
        return _DEFAULT_FILL_PRICE_DEVIATION_PCT
    return pct if pct > 0 else None


def _is_retryable_reject(exc) -> bool:
    """P1-3：该拒单是否可重排（回 deferred，等下一窗口再试）。

    默认**可重排**（涨跌停拦截、桥业务拒单、柜台临时不可用都属「等一下可能就成了」），
    只有真错误才终态：参数错误、资金/可用不足、数量/价格非法、停牌、非交易时间、
    重复委托、通道不支持，以及认领键生成失败（BridgeOrderIdError——重排只会持续撞
    同一配置缺陷，必须人工处理）。与回测 `deferred.append(order)` 同口径。
    """
    if isinstance(exc, BridgeOrderIdError):
        return False
    text = str(exc or "").lower()
    return not any(h.lower() in text for h in _REJECT_TERMINAL_HINTS)


def _is_buy_trade_type(trade_type) -> bool:
    """trade_type 是否为 BUY（大小写无关归一化，P1#8，2026-11-16）。

    平台落库口径是小写 ``buy``/``sell``，但桥/UI 回执与历史行可能出现大写；
    旧代码在「在途 BUY 注入」处直接 ``lo.trade_type == "buy"``，一旦出现大写行
    就会漏计在途 BUY → OPEN 闸门少算持仓 → 超开一仓。入口统一走本函数判定，
    与 ``_reserved_buy_cash`` 的 ``(lo.trade_type or "").lower()`` 同口径。
    """
    return str(getattr(trade_type, "value", trade_type) or "").strip().lower() == "buy"


def _retry_count_from_message(message) -> int:
    """从 live_orders.error_message 读回重排次数（recover 跨重启仍受上限约束）。"""
    text = str(message or "")
    if _RETRY_MARKER not in text:
        return 0
    tail = text.split(_RETRY_MARKER, 1)[1]
    digits = ""
    for ch in tail:
        if ch.isdigit():
            digits += ch
        else:
            break
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


class PreOpenAuctionConfig:
    """次日盘前（集合竞价）执行日线级信号单的配置（config.tq_trade.pre_open_auction*）。

    默认开启（对齐回测「次日开盘执行」口径）：enabled=False 时引擎完全不进入盘前
    路径，行为与旧版一致（deferred 单只由「次一交易日首根完成 1m bar」放行，
    即约 09:31）。config.yaml 写 ``pre_open_auction_enabled: false`` 即可关闭。

    开启后仅在交易日 09:15 ≤ now < end_time 对「当日 due 的 deferred 日线信号
    单」直接报单到柜台集合竞价。依据：**集合竞价是单一价撮合，成交价就是开盘价
    = 回测的 next open**，因此「挂到板上」并不会买贵/卖低，只是把「跳空导致
    限价落在开盘价之外、整天漏单」的概率压到最低。

    委托价规则（price_bias_pct 只是可选上限，默认为 None = 不设上限）：
      - 默认：买 = 涨停价 − 1 跳，卖 = 跌停价 + 1 跳（收 1 跳是为绕开本地涨跌停
        校验：买 ≥ 涨停 / 卖 ≤ 跌停一律拦，实际不会把单挂到板上）；
      - 配置 0–10：在上述基础上再夹一层「信号价 × (1 ± 上限%)」的上限，供担心
        极端一字板时收敛让价幅度（0 = 完全不让价）。
    """

    def __init__(self, enabled: bool = True, end_time=None,
                 price_bias_pct=None):
        self.enabled = bool(enabled)
        self.end_time = self._parse_clock(end_time, _PRE_OPEN_DEFAULT_END)
        self.price_bias_pct = self._parse_bias(price_bias_pct)

    @classmethod
    def from_config(cls, cfg=None) -> "PreOpenAuctionConfig":
        """config.tq_trade 段 → 配置。缺键/非 dict → 用类默认（开启）。"""
        if not isinstance(cfg, dict):
            cfg = {}
        return cls(
            enabled=cfg.get("pre_open_auction_enabled", True),
            end_time=cfg.get("pre_open_auction_end_time"),
            price_bias_pct=cfg.get("pre_open_auction_price_bias_pct"),
        )

    @staticmethod
    def _parse_bias(value) -> Optional[Decimal]:
        """让价上限：None/空 = 不设上限（涨跌停内收 1 跳）；负数归 0。"""
        if value is None or str(value).strip() == "":
            return None
        try:
            bias = Decimal(str(value))
        except Exception:  # noqa: BLE001
            return _PRE_OPEN_DEFAULT_PRICE_BIAS_PCT
        return bias if bias >= 0 else Decimal("0")

    @staticmethod
    def _parse_clock(value, default: Tuple[int, int]) -> Tuple[int, int]:
        text = str(value or "").strip()
        if not text:
            return default  # 未配置 → 静默用默认
        try:
            hour, minute = text.split(":", 1)
            h, m = int(hour), int(minute)
            if 0 <= h <= 23 and 0 <= m <= 59:
                return (h, m)
        except Exception:  # noqa: BLE001
            pass
        logger.warning("盘前竞价结束时间非法 %r，回退 %02d:%02d", value, *default)
        return default

    def is_open(self, now: datetime) -> bool:
        """now 是否在盘前执行窗口内（不含交易日判定，由调用方叠加）。"""
        if not self.enabled:
            return False
        return _PRE_OPEN_START <= (now.hour, now.minute) < self.end_time


# _DAILY_CLOSE_TIME(14:30) / _DAILY_BARS_TIME(15:05) / _MARKET_CLOSE_SWEEP_TIME(15:05)
# 与日终/收盘编排一并迁入 core.engine.live.daily_closer.DailyCloser（0010 步骤 5）；
# 收盘新落单拦截仍留本模块（_MARKET_CLOSE_TIME，_submit_one_order 内按 bar_time 判定）：
# 2026-11-13 起改为「转 deferred」而非丢弃（次一交易日首根分钟 bar 放行）。

# 委托状态机/成交回填相关常量（_ORDER_REF_MATCH_TIMEOUT 等）与 OrderStateMachine 一并
# 迁入 core.engine.live.order_machine（0010 步骤 3），此处由顶部 import re-export，保持
# core.engine.live_engine 命名空间可见。


class LiveEngine:
    def __init__(
        self,
        session_id: int,
        portfolios: List[Portfolio],
        dispatcher: HttpBridgeDispatcher,
        bar_poller: BarPoller,
        db_session_factory: Callable[[], Session],
        poll_interval: float = 60.0,
        deals_poll_interval: float = 5.0,
        stream_ping_interval: float = 30.0,
        tq_formula: Optional[TQFormula] = None,
        formula_by_strategy: Optional[Dict[int, str]] = None,
        formula_count: int = 200,
        formula_count_by_name: Optional[Dict[str, int]] = None,
        code_period_count: Optional[Dict[tuple, int]] = None,
        trading_calendar: Optional[TradingCalendar] = None,
        regime_provider: Optional[Callable] = None,
        benchmark_codes: Optional[Dict[int, str]] = None,
        # 市场多空门控（2026-11-18）：gate_provider(portfolio_id, end_date) →
        # MarketGateTracker；gate_portfolio_ids 为启用门控的组合白名单。
        # 两者缺省(None/空)=不启用，行为与接线前逐字一致。
        gate_provider: Optional[Callable] = None,
        gate_portfolio_ids: Optional[set] = None,
        # 行业层决策（2026-11-22，默认 None=不启用）：provider(portfolio_id, end_date)
        # 返回 IndustryTracker；只对白名单组合每日更新，异常保留旧状态（fail-open）。
        industry_gate_provider: Optional[Callable] = None,
        industry_gate_portfolio_ids: Optional[set] = None,
        # E2：门控组合规格 {pid: {benchmark_index, market_gate_engine}}，
        # 用于每日门控快照落库；缺省不落快照。
        gate_specs: Optional[Dict[int, dict]] = None,
        # E1（默认关）：顺延次日单 / 盘前集合竞价单在提交前用执行日前一收盘
        # 的门控状态重判一次，空头则拦下并落决策事件。
        gate_recheck_on_execute: bool = False,
        # 公司行为（2026-11-18，J1/J2）：corporate_action_specs 为启用组合的标量
        # 配置（不持有 ORM 实例）；corporate_timeline_provider(portfolio_id) 现读
        # 事件表返回 CorporateActionTimeline。两者缺省(None/空)=不启用，行为不变。
        corporate_action_specs: Optional[Dict[int, dict]] = None,
        corporate_timeline_provider: Optional[Callable] = None,
        # 账户级聚合风控（D1/D2，2026-11-18）：enabled/max_drawdown/
        # daily_loss_limit/state（live_sessions 列）。缺省/关闭 = 零行为变化。
        account_risk_config: Optional[dict] = None,
        execution_mode: str = "auto",
        signal_monitor=None,
        signal_scheduler=None,
        formula_id_by_strategy: Optional[Dict[int, int]] = None,
        enable_signal_monitor: bool = False,
        # 外部信号注入（0011）：通达信条件预警文件路径。None=不启用；非空=建
        # ExternalSignalFileSource，独立节拍增量读取并经 _handle_bar 全套注入。
        signal_file_path: Optional[str] = None,
        # 外部信号文件轮询间隔（秒，仅 signal_file_path 非空时生效）：默认 5s。
        # 独立于主循环 60s 拉 bar 节拍——信号最坏延迟 = 本间隔 + 单次 _handle_bar，
        # 不再是被行情轮询拉长的近一分钟。只读一个小文本文件，开销可忽略。
        signal_poll_interval: float = 5.0,
        # 已注入后同槽（代码+交易日+方向+周期/公式）是否允许再次注入（默认
        # True=不允许，后续同槽只留档 superseded）。False 时同槽新一分钟触发
        # 会再次注入（可能重复加仓/重复卖出），仅特殊场景由配置显式打开。
        external_signal_daily_dedup: bool = True,
        # 外部信号台账「按策略分槽」开关（tq_trade.external_slot_per_strategy）。
        # 默认 False = 旧口径：去重/槽锁仍按「会话+代码+交易日+方向+公式/周期」
        # 这一**会话级槽**判定，台账只写 strategy_id 不读。True 为第三步启用后的
        # 口径（本轮只留读取分支骨架，见 _ext_slot_read_strategy_id）。
        external_slot_per_strategy: bool = False,
        # 14:50 提前收盘价（B，可选增强，仅 1d）：默认关 → 1d/1w/1mon 都在 15:05
        # 收盘落定后用完整 bar 算信号、次日开盘执行。开启后仅 1d 提前：用快照合成
        # 14:50 1m bar 收盘价定信号，委托价取 14:52 起始 1m bar 开盘价（14:51 兜底），
        # **该轮信号当日提交、尾盘成交**（不受 risk_timing=next_day 顺延）。
        # 1w/1mon 不提前（仍 15:05 收盘落定 + 次日执行）；仅 auto 模式；回测不读。
        advance_close_enabled: bool = False,
        advance_close_time: str = "14:51",
        # 盘中 1m 数据源（快照合成）：None=不启用（K 线轮询原行为）。TQ 通道
        # （tdx/ths/alert）盘中分钟 K 线只到上一交易日，快照合成器随 deals 节拍
        # 采样、经 SnapshotQuoteDispatcher 供 poller 读取。
        snapshot_synth: Optional[SnapshotBarSynthesizer] = None,
        # 账户全貌对齐：engine_key（快照表落库标记）、account_snapshot_interval
        # （采集节拍秒，0=禁用；live_service 按通道传 5/60）、pool_codes_by_portfolio
        # （组合→股票池代码集，外部持仓归属匹配用）。
        engine_key: str = "",
        account_snapshot_interval: float = 0.0,
        pool_codes_by_portfolio: Optional[Dict[int, set]] = None,
        # 行情轮询窗口（config.live.quote_polling）：交易日窗口外（15:05 收盘后 /
        # 次日 09:15 前 / 非交易日）完全停 BarPoller.poll()，消除收盘后对掘金桥
        # /quote 与通达信 TQ 的无谓压力。None → 安全默认（窗口 09:15–15:05，收盘后停）。
        quote_polling: Optional[Dict] = None,
        # 次日盘前（集合竞价）执行日线级信号单（config.tq_trade.pre_open_auction*）。
        # None/缺键 → 默认开启；显式 false 关闭，完全走「次日首根完成 1m bar 放行」。
        pre_open_auction: Optional[Dict] = None,
        # G2（2026-11-18）：盘前参数的来源标记（session=会话级覆盖 / global=全局），
        # 启动时落一条 gate=pre_open_auction_config/action=effective 决策事件。
        pre_open_config_source: str = "global",
        pre_open_config_overrides: Tuple[str, ...] = (),
        # G3（2026-11-18）：顺延单积压告警阈值，0=关闭；按数量/交易日年龄
        # 每交易日每规则最多一条 risk 事件 + 一次外发通知。
        deferred_backlog_warn_count: int = 0,
        deferred_backlog_warn_days: int = 0,
        # 错周期 bar 是否跑风控（会话级三态已在 live_service 解析为布尔）：
        # False（默认，对齐回测）→ 错周期 bar 只更新价格快照、不跑风控；
        # True → 旧行为（任何 bar 都按 close 评估持仓风险）。
        intraday_mismatched_risk_enabled: bool = False,
        # 09:31 deferred 兜底放行「保证成交」开关（可复现优先，默认关）：
        # False → 限价 = 当日首根 1m bar 开盘价；True → 通道默认对手价优先成交。
        deferred_release_ensure_fill: bool = False,
        # 成交价偏离监控阈值（%，config.live.fill_price_deviation_pct）：
        # None → 引擎内读配置（缺键/异常回退默认 1%，<=0 关闭）。
        fill_price_deviation_pct: Optional[float] = None,
        # 会话级「真实账户总资产」（live_sessions.live_capital，可选）：只作**真实侧
        # 总闸**的兜底上限（桥账户快照缺失时），**不再**覆盖各组合的虚拟起账资金
        # ——分账不分池（2026-11-11 P1-①）：每个组合起账 = 该组合配置资金。
        account_total_capital: Optional[Decimal] = None,
        # 资金基准来源（2026-12-01）：{source, fallback, filled_value,
        # effective_value, effective_total}。fallback=True（未设置 live_capital、
        # 各组合按自身 initial_capital 起账）时每交易日落一条
        # ``capital_baseline/fallback`` 决策事件，避免「按组合初始资金执行」只在日志里。
        capital_baseline: Optional[dict] = None,
        # A1 资金池（2026-11-18）：off/equal/risk_budget/priority；
        # rebalance_enabled=True 时每交易日首 bar 再平衡（默认关闭）。
        capital_pool_mode: str = "off",
        capital_pool_rebalance_enabled: bool = False,
        # F3 影子（0021，默认 None=关闭）：只在每根 bar 末尾追加
        # live_capital_shadow 一行，不参与任何交易决策；结构上不触下单入口。
        capital_shadow: Optional[dict] = None,
        # G1 资金强制（0021，默认关）：绑定拼盘时把借据净额计入组合可用现金与
        # 真实侧占比；开关 False 时两个入口的返回值与改动前逐字一致。
        capital_enforce: Optional[dict] = None,
        capital_enforce_enabled: bool = False,
        # G4 现金出口分级执行（0021）：OFF/P1/P2/P3；台账由
        # cash_outlet_service 写入，引擎只保存/刷新模式，不划转、不下单。
        cash_outlet_mode: str = "OFF",
        backup_engine: Optional[str] = None,
        failover_enabled: bool = False,
    ):
        # 交易日历（下单总闸）：默认桥 xtdata 权威日历，桥离线时 TradingCalendar
        # fail-open（工作日放行），测试可注入假日历。
        self._calendar = trading_calendar or TradingCalendar(dispatcher.query_calendar)
        self._bar_poller = bar_poller
        # 行情轮询窗口：窗口外整轮停行情拉取（账户快照/成交回填/收盘清扫不受影响）
        self._quote_polling = QuotePollingWindow.from_config(quote_polling)
        # P2-10：轮询窗口收盘端跟随日历——半日市 11:30 收盘后不再空拉快照
        # （常态日日历给 15:00，加原 5 分钟缓冲 = 15:05，旧行为逐字不变）。
        self._quote_polling.close_time_provider = (
            lambda d: self._calendar.session_close_time(d))
        # 盘前竞价执行窗口（默认开启）+ 当日已尝试集合（at-most-once 幂等）
        self._pre_open = PreOpenAuctionConfig.from_config(pre_open_auction)
        # G2：会话级覆盖来源（供启动事件留痕；不影响判定）
        self._pre_open_config_source = str(pre_open_config_source or "global")
        self._pre_open_config_overrides = tuple(pre_open_config_overrides or ())
        # G2：盘前生效配置只公告一次（start 时）
        self._pre_open_config_announced = False
        # G3：顺延单积压告警（0=关闭）+ 每交易日每规则去重标记
        self._deferred_backlog_warn_count = max(
            int(deferred_backlog_warn_count or 0), 0)
        self._deferred_backlog_warn_days = max(
            int(deferred_backlog_warn_days or 0), 0)
        self._deferred_backlog_warned: set = set()
        # 错周期 bar 风控（False=只更新价格快照，对齐回测）
        self._intraday_mismatched_risk = bool(intraday_mismatched_risk_enabled)
        # 09:31 deferred 兜底放行定价：False=首根 1m open 限价；True=对手价保成交
        self._deferred_release_ensure_fill = bool(deferred_release_ensure_fill)
        # 盘前已报出单（开盘后越价校验用）：[{day, code, side, limit, strategy_id, order}]
        self._pre_open_open_checks: List[dict] = []
        # 越价校验「当日已完成」标记：P2-4 起只在**真正完成比对**（每单有开盘价、
        # 撤单已收敛）或到达重试截止（10:00）后才置位；缺价/取数失败不置位，
        # 保留后续 1m bar 的重试机会（旧实现先置位后比对，首根 bar 迟到即漏撤）。
        self._pre_open_open_check_day: Optional[date] = None
        # P1-1（2026-11-12）：`_check_pre_open_orders_at_open` 由 `_handle_bar` 按
        # **组合**调用（一个组合一份 bar），同一根 1m bar 会被调 P 次 → 未收敛单
        # 每根 bar 被撤 P 次、`action=cancel` 事件重复 P 条。记录已处理过的 bar
        # 时间，同一根 bar 只跑一次（跨组合共享）。
        self._pre_open_open_check_bar: Optional[datetime] = None
        self._pre_open_day: Optional[date] = None
        self._pre_open_attempted: Set[tuple] = set()
        # 日线「开盘档」兜底放行（2026-11-24）：与盘前 attempted 隔离——盘前
        # 09:15 尝试失败（通道拒单 -1）不能挡住 09:30 用开盘价再报一次。
        self._open_release_day: Optional[date] = None
        self._open_release_attempted: Set[tuple] = set()
        # 「开盘价不可得 → 交首根 bar 路径」每交易日一条 risk 事件去重
        self._open_release_missing_noted: Set[date] = set()
        # 当日开盘价缓存（正价才缓存；取不到不缓存，留给后续 tick 重试）
        self._day_open_price_cache: Dict[Tuple[date, str], Decimal] = {}
        # 盘前能力闸拦截（QMT 桥不能确认指定价）：按日只记一条
        # gate=pre_open_auction/action=block 风险事件，避免 60s 主循环每轮刷屏。
        self._pre_open_blocked_day: Optional[date] = None
        # 盘前放行截止（2026-11-11）：窗口结束 - 通道余量。过点不再放新单（按日一条
        # gate=pre_open_auction/action=block 事件，rule=release_deadline）。
        self._pre_open_deadline_day: Optional[date] = None
        # 本次放行使用的截止时刻（只读留痕，写进每单 [pre-open] release 日志）。
        self._pre_open_release_cutoff: Optional[datetime] = None
        # 盘前单回显异常（2026-11-10）：仅盘前单的 /order 应答回显非 limit 时记录，
        # 后续盘前单整日拦截（盘中单用配置默认 price_type，回显与盘前无关）。
        self._pre_open_echo_bad: Optional[str] = None
        # 通道认领异常回调（TDX PRICE_MY 价差不符 → risk/claim_price_mismatch）。
        # 只挂给声明了该属性的通道（TdxTqDispatcher）；桥/THS 不受影响。
        # 用构造参数 dispatcher（self.ctx 尚未建立，self._dispatcher 属性不可用）。
        if hasattr(dispatcher, "on_claim_anomaly"):
            dispatcher.on_claim_anomaly = self._on_claim_anomaly
        # 成交价偏离监控（桥通道）：阈值 Decimal（None=关闭）+ 已检查去重集合
        # （键 (order_id, filled_quantity)，同一单的增量成交只在量变化时复查一次）
        self._fill_price_deviation_pct = _fill_price_deviation_limit(
            fill_price_deviation_pct)
        self._fill_dev_checked: Set[Tuple[int, int]] = set()
        # 暂停状态标记：只在进入/退出暂停时各打一条 INFO，避免每 tick 刷屏
        self._quote_poll_paused = False
        # 本次暂停原因（非交易日 / 午休 / 收盘后）：恢复事件文案据此区分
        self._quote_poll_pause_reason: Optional[str] = None
        # 提交前价格刷新「1m 行情非当日」告警去重（键 (code, bar 时间)）：同一根
        # 陈旧 bar 只 WARN 一次，避免 deferred 批量放行时刷屏
        self._stale_quote_warned: Optional[Set[Tuple[str, str]]] = None
        # 快照合成器（盘中 1m 数据源，TQ 通道专用；None=不启用）
        self._snapshot_synth = snapshot_synth
        # 16:00 终审附加对账（日线 close/volume vs 当日 1m 汇总）幂等日期 +
        # 自有分钟库懒加载缓存（未启用下载器/库不存在时保持 None，不建库）。
        self._daily_1m_cross_check_date: Optional[date] = None
        self._minute_store_cache = False
        # 14:50 提前收盘价（仅 1d）：原始配置，构造 DailyCloser 时再按 auto 模式收敛
        self._advance_close_enabled_cfg = bool(advance_close_enabled)
        self._advance_close_time_cfg = advance_close_time or "14:51"
        # 勾选但因执行模式不生效（alert）时的「已勾选但被忽略」提示去重（每交易日一次）
        self._advance_ignored_notified_date: Optional[date] = None
        # 日线风控两段式裁定时点（2026-11-25，config.tq_trade 可配）：
        # - 15:05 预判 = 日线收盘落定轮次，只留档、不生成可执行单；
        # - 16:00 终审 = 通达信本地日线收盘已落盘（判据与回测日线同源），同时
        #   避开 15:05–15:30 盘后固定价格交易；看板自动刷新顺延 16:10 避免抢锁。
        _trade_cfg = (load_config() or {}).get("tq_trade", {}) or {}
        self._daily_risk_precheck_time_cfg = str(
            _trade_cfg.get("daily_risk_precheck_time") or "15:05")
        self._daily_risk_final_time = _parse_hhmm(
            _trade_cfg.get("daily_risk_final_time"), (16, 0))
        # 终审幂等标记（跨重启）：live_sessions.daily_risk_final_done_date
        self._daily_risk_final_done_date = None
        # 放行闸缓存：(strategy_id, code, trade_date) → allow/drop/block
        self._daily_risk_gate_cache: Dict[tuple, str] = {}
        self._daily_risk_gate_alerted: Set[tuple] = set()
        # 日线风控「有预判无终审」体检的已告警交易日（问题 K，每交易日一条）。
        self._daily_risk_final_missing_alerted: Set[tuple] = set()
        # 信号判定维度（规范 2026-11-23）：period_close（默认）/ dynamic（1w/1mon，
        # 仅预警）。pre_close_1450 只由会话级 advance_close_enabled 显式开启。
        self._period_signal_mode_cfg = ps.period_signal_mode()
        # 账户全貌对齐（快照采集 + 外部持仓导入 + BUY 资金对齐）
        self._engine_key = engine_key
        self._acct_snap_interval = account_snapshot_interval
        self._last_acct_capture = 0.0
        # 资金释放补放：deals 短节拍里按 30s 节流复核；截止日只处理一次。
        # 均可在 config.yaml 的 tq_trade 覆盖（改 09:35 即严格继承回测 next-open）：
        #   fund_release_deadline / fund_release_buffer_pct / fund_release_check_seconds
        #   fund_release_shrink_start / fund_release_min_fill_ratio /
        #   fund_release_shrink_enabled（关掉即「宁可不买也不缩量」的严格口径）
        self._last_fund_release_check = 0.0
        self._fund_release_deadline_done_date = None
        # 终局档幂等（问题 G）：09:40 前的最后一分钟窗口内只扫一次，过点不再补报。
        self._fund_release_final_done_date = None
        self._fund_release_deadline = _parse_hhmm(
            _trade_cfg.get("fund_release_deadline"), _FUND_RELEASE_DEADLINE)
        self._fund_release_shrink_start = _parse_hhmm(
            _trade_cfg.get("fund_release_shrink_start"),
            _FUND_RELEASE_SHRINK_START)
        self._fund_release_interval = max(
            5, int(_trade_cfg.get("fund_release_check_seconds",
                                  _FUND_RELEASE_INTERVAL) or _FUND_RELEASE_INTERVAL))
        try:
            self._fund_release_buffer = Decimal("1") + (
                Decimal(str(_trade_cfg.get("fund_release_buffer_pct", 5))) / 100)
        except Exception:  # noqa: BLE001 — 非法配置退回默认 5%
            self._fund_release_buffer = _FUND_RELEASE_BUFFER
        raw_shrink = _trade_cfg.get("fund_release_shrink_enabled", True)
        if isinstance(raw_shrink, str):
            self._fund_release_shrink_enabled = (
                raw_shrink.strip().lower() not in ("", "0", "false", "no", "off"))
        else:
            self._fund_release_shrink_enabled = bool(raw_shrink)
        try:
            ratio = Decimal(str(_trade_cfg.get(
                "fund_release_min_fill_ratio", _MIN_FILL_RATIO)))
            if not (Decimal("0") < ratio <= Decimal("1")):
                ratio = _FUND_RELEASE_MIN_FILL_RATIO
        except Exception:  # noqa: BLE001 — 非法配置退回默认 80%
            ratio = _FUND_RELEASE_MIN_FILL_RATIO
        self._fund_release_min_fill_ratio = ratio
        # 价格口径（2026-12-08）：连续竞价段用「报单时最新价 + 显式限价」，并给
        # 相对当日开盘价的滑点帽；mode=open 可退回旧的开盘价限价口径。
        mode = str(_trade_cfg.get("fund_release_price_mode", "latest")
                   or "latest").strip().lower()
        self._fund_release_price_mode = (
            mode if mode in ("latest", "open") else "latest")
        try:
            slippage = Decimal(str(_trade_cfg.get(
                "fund_release_max_slippage_pct", 5)))
            if slippage < 0:
                slippage = Decimal("5")
        except Exception:  # noqa: BLE001 — 非法配置退回默认 5%
            slippage = Decimal("5")
        self._fund_release_max_slippage_pct = slippage
        # 账户读取不可信导致的「快照跳过」日志节流：连续跳过只在首次打 WARNING，
        # 之后降为 DEBUG，成功采集一轮后重置（详见 _capture_account_snapshot）。
        self._acct_snapshot_skip_logged = False
        # 静默空读留痕（2026-11-19）：持仓空表/资产空 dict/缺字段但未抛异常时
        # 记一条带形状与判据的 WARNING；相同形状只留首条，恢复正常后重置。
        self._acct_read_seq = 0
        self._acct_empty_read_state = None
        # 资金快照缺失窗口（问题 F）：读不到可信资金账户的起点（单调时钟）与
        # 上次外发告警时刻。只用于「可见提示」，绝不改账、不改变任何交易判定。
        self._cash_snapshot_missing_since: Optional[float] = None
        self._cash_snapshot_alerted_at = 0.0
        # 空读窗口：进入不可信读时记起始单调时刻；恢复后的首个成功快照补一次
        # live_portfolio_daily 缺失行（同一窗口只补一次，失败只告警）。
        self._acct_untrusted_since = None
        self._acct_gap_backfilled = False
        # P0-4（2026-11-24）：账户可信度拦截的外发告警节流（monotonic 秒）。
        self._account_trust_alerted_at = 0.0
        # 快照写入日志节流：每进程首条 INFO（带 pid/port），其余降 DEBUG——
        # 用于从日志区分「哪个进程在写快照」（2026-11-18 进程错配排查）。
        self._acct_snapshot_write_logged = False
        self._last_intraday_reconcile = 0.0
        self._latest_account_cash: Optional[Decimal] = None
        # 最新账户快照的采集时刻（上海 naive，与 LiveAccountSnapshot.captured_at 同口径）。
        # 用于判定哪些在途 BUY 已被柜台快照的「可用」扣过冻结：提交时间早于该时刻的
        # 单，快照可用里已含其冻结，不能再从真实侧重复扣（2026-11-10 001311 实证：
        # 56,115 → 5,155.30，3500 股被压到 300 股）。None=不可知 → 退回保守全额扣减。
        self._latest_account_cash_at: Optional[datetime] = None
        # ③ 柜台现金 vs 虚拟现金偏差告警节流（monotonic 秒）：只告警不改账
        self._last_cash_diff_at: float = 0.0
        # ③ 同一交易日同一结论只报一次：记 (trade_date, 已报偏差金额)。
        # 仅当偏差方向翻转或金额明显变化（≥max(1000 元, 上次|偏差|×20%)）才再报。
        self._cash_diff_reported: Optional[tuple] = None
        # ⑥ 真实账户总资产 vs 虚拟净值：最近一次比对结果（会话详情展示）+
        # 每会话只告警一次（>20% 视为账本与真实账户失同步，需人工核对）
        self._latest_equity_check: Optional[dict] = None
        self._equity_deviation_warned: bool = False
        # 无快照采集时间时走保守口径的日志去重（避免逐单刷屏）
        self._conservative_reserve_logged = False
        # 真实账户总资产兜底下限（live_capital）：仅当桥账户快照不可用时作真实侧
        # 总闸上限，**不**参与各组合虚拟起账（分账不分池）。
        self._account_total_capital = (
            Decimal(str(account_total_capital))
            if account_total_capital is not None else None)
        # 资金基准来源（None/空 dict = 按填写基线，不产生 fallback 事件）
        self._capital_baseline: dict = dict(capital_baseline or {})
        self._capital_baseline_notified_date: Optional[date] = None
        # A1 资金池：默认 off（不改既有分账语义）。首 bar 分配一次；开启再平衡后
        # 每个交易日首 bar 按当前总现金重新分配（只挪虚拟现金，不强制卖出）。
        # 合法集合与 API/会话编辑同源（cash_allocator.CAPITAL_POOL_MODES，含 off）；
        # 未知值回退 off 并留 warning，避免新模式被静默降级。
        self.capital_pool_mode = normalize_capital_pool_mode(capital_pool_mode)
        self._capital_pool_rebalance = bool(capital_pool_rebalance_enabled)
        self._capital_pool_day: Optional[date] = None
        # F3 影子：None=关闭（默认路径不取任何新数据、不写库）。
        self._capital_shadow = capital_shadow if isinstance(capital_shadow, dict) else None
        # G1 资金强制：配置只在绑定拼盘时构建；开关默认 False（零行为变化），
        # 运行中由会话列 30s 节流刷新 + API 写入即时同步，关闭即释放全部借据。
        self._capital_enforce = (
            capital_enforce if isinstance(capital_enforce, dict) else None)
        self._capital_enforce_enabled = bool(
            capital_enforce_enabled and self._capital_enforce)
        self._capital_enforce_checked_at = 0.0
        # G2 强度档（2026-12-23 问题 L）：资金对账恒等式的处置级别
        # off | warn（默认，只告警不阻断）| block（对账失败即停新增买入）。
        # 不改 ``capital_enforce_enabled`` 的既有语义（拼盘借据强开/关闭），
        # 只决定「对账失败时是否拦买入」。
        _enforce_mode = str(
            _trade_cfg.get("capital_enforce_mode") or "warn").strip().lower()
        if _enforce_mode not in ("off", "warn", "block"):
            logger.warning(
                "capital_enforce_mode=%r 非法，回退 warn（只告警不阻断）",
                _enforce_mode)
            _enforce_mode = "warn"
        self._capital_enforce_mode = _enforce_mode
        # G3：拼盘健康状态为 SUSPENDED/RETIRED 时暂停新增借出（不释放已有借据，
        # 也不强制平仓）；恢复由人工确认后下一次节流刷新自动解除。
        self._capital_health_blocked = False
        # G4：现金出口分级模式；只是运维台账的放行级别，不改变委托路径。
        self._cash_outlet_mode = str(cash_outlet_mode or "OFF").upper()
        if self._cash_outlet_mode not in ("OFF", "P1", "P2", "P3"):
            self._cash_outlet_mode = "OFF"
        self._cash_outlet_checked_at = 0.0
        # G2 对账：只读恒等式，30s 节流；(2)(3)(4)(6) 失败 → 停止新增买入。
        self._capital_reconcile_at = 0.0
        self._capital_reconcile_block = ""
        # B2 主备通道：主通道心跳失败时逐日写一条建议切换事件（不自动热切换；
        # 运行中切换必须经 stop/start 重建 dispatcher，由人工确认后走待生效队列）。
        self.backup_engine = backup_engine or None
        self._failover_enabled = bool(failover_enabled and self.backup_engine)
        self._failover_advised_day: Optional[date] = None
        # 「真实侧按资金占比缩量」事件节流：同一 (组合, 交易日) 只记一条
        self._cash_share_scale_days: Dict[tuple, date] = {}
        self._pool_codes_by_portfolio = pool_codes_by_portfolio or {}
        # 池外持仓上报去重（同一批代码只报一次，避免 5s 节拍刷屏）
        self._out_of_pool_reported: set = set()
        # I3：被人工「永久忽略」的池外代码 + 是否已从库加载（懒加载）
        self._out_of_pool_ignored: set = set()
        self._out_of_pool_ignored_loaded: bool = False
        # 池外持仓汇总决策事件（live_decision_events）去重：每会话每日最多一条
        self._out_of_pool_event_day: Optional[date] = None
        # 外部持仓快照（只读展示用）：真实账户行中未进入任何虚拟账本的部分
        # （池外仓/无策略组合/在途 BUY 覆盖），每轮采集刷新，由 /positions 合并返回。
        # 不进风控、不占槽位、平台不代卖——绝不是虚拟持仓的备份。
        self._external_positions: List[dict] = []
        # 无可归属组合策略的跳过上报去重（同批代码只报一次；配置恢复后重置）
        self._no_attr_reported: set = set()
        # 零股残行跳过日志去重：首次出现/N 变化报 INFO，其余同值降 DEBUG
        # （None=上次无零股行，再次出现按首次报 INFO）
        self._zero_skipped_reported: Optional[int] = None
        # 真实持仓行缺可用代码（symbol/instrument+exchange 都没有）的告警去重：
        # 一次采集节拍报一次 WARN，恢复后重置，避免 5s/60s 刷屏
        self._no_code_rows_reported = False
        # 导入仓成本未知（桥未给 cost 且市值不可用）的告警去重：每代码一次
        self._no_cost_warned: set = set()
        # 送转/拆股（数量增、合并均价摊薄、总成本未增）识别日志去重：每代码一次
        self._share_change_noted: set = set()
        # max_positions 缺失（该策略未配置）告警去重：每 (组合, 策略) 一次
        self._slot_limit_warned: set = set()
        # 协作者共享状态容器（0010 步骤 2a）：session_id/portfolios/dispatcher/
        # db_session_factory/code_period_count/clock 归 EngineContext，引擎上的同名
        # 属性保留为 property 委托（见类体下方），调用点与测试直连无需改动。
        self.ctx = EngineContext(
            session_id=session_id,
            portfolios=portfolios,
            dispatcher=dispatcher,
            db_session_factory=db_session_factory,
            code_period_count=code_period_count,
            clock=now_shanghai,
            # stop_session 会先同步置 _running=False/_stop_requested=True；长循环
            # （日终全池拉日线）据此尽快让出 executor，engine.stop() 才能收敛。
            stop_requested=lambda: (
                getattr(self, "_stop_requested", False)
                or not getattr(self, "_running", True)
            ),
        )
        # 卖出范围（存量/外部仓是否代卖）：初始取 build_engine 已解析的会话档位，
        # 之后由 _refresh_sell_scope 每轮 tick 重读会话列（运行中可切，无需重启）。
        _initial_scope = "platform_only"
        for _p in portfolios:
            _s = str(getattr(_p, "sell_scope", "") or "")
            if _s in ("full", "platform_only"):
                _initial_scope = _s
                break
        self._sell_scope = _initial_scope
        # B（2026-12-25，默认关）：T+1 待平仓状态机开关（config.tq_trade.
        # pending_risk_close_enabled）注入各组合。关闭时 Portfolio 全程不写不读
        # 待平仓状态 → 与改动前逐字段一致。
        _pending_close_on = pending_risk_close_enabled()
        for _p in portfolios:
            _p.pending_risk_close_enabled = _pending_close_on
        # 开启 full 后一次性「首笔存量/外部仓成交」前后对账的基线（内存态）。
        self._sell_scope_first_check: Optional[dict] = None
        # alert/auto mode
        self.execution_mode = execution_mode
        # M1 半自动审批队列（2026-11-18）：manual 模式下开仓类新单不直接下发，
        # 先入 live_approval_queue 等人工批准。配置惰性读取（缺键回退默认）。
        self._approval_cfg_cache: Optional[dict] = None
        # 方案 B（2026-12-25）：通道离线（行情停滞/客户端掉线/桥不可达）期间
        # 「停买不停卖」的会话级降级标志。由 EngineWatchdog 判定离线时写入本实例、
        # 判定恢复（channel_recovered）时置 None——买入自动放行，无需人工干预。
        # 结构：{active, rule, channel, seconds, since, message}；None = 在线。
        self._channel_offline: Optional[dict] = None
        # 开关 live.channel_offline.block_buys（默认开；惰性读取并缓存）
        self._channel_offline_block_cfg: Optional[bool] = None
        # 批准路径最近一次真正提交的 live_orders.id（None=被闸门拦下）
        self._approval_submitted_id: Optional[int] = None
        # 人工操作节流：action_type -> 上次成功时刻（monotonic）
        self._manual_last_at: Dict[str, float] = {}
        # C4 每日对账日报：当日已生成日期（内存幂等，DB 侧另有唯一键兜底）
        self._daily_report_date: Optional[date] = None
        self._formula_id_by_strategy = formula_id_by_strategy or {}
        self._tq_alert = None
        self._signal_monitor = signal_monitor
        # 保护窗暂缓信号补推的「已扫过」标记：DB 行是权威足迹，进程重启后
        # 首轮 tick 无条件扫一次（把上次运行遗留的 blocked_window 推出去）。
        self._blocked_signals_scanned = False
        if enable_signal_monitor and signal_monitor is None:
            from ..tq.alert import TQAlert
            from .live.signal_monitor import SignalMonitor
            self._tq_alert = TQAlert()
            self._signal_monitor = SignalMonitor(
                session_id, db_session_factory, self._tq_alert, self._emit,
                execution_mode,
            )
        # 外部信号注入源（0011）：signal_file_path 非空时启用——定时增量读取同花顺
        # 条件预警文件，公式名匹配策略后合成 bar 注入 signal_cache，经 _handle_bar
        # 全套执行（风控/审批/在途闸不绕过）。None=不启用，行为不变。
        self._signal_source: Optional[ExternalSignalFileSource] = None
        # 外部信号独立轮询节拍（仅源启用时起任务）：_signal_loop 在独立单 worker
        # 池里只读小文件 + 注入，不占主循环 60s 拉 bar 的 worker。
        self._signal_poll_interval = max(1.0, float(signal_poll_interval or 5.0))
        # 方向级去重开关：True（默认）= 同代码同日同方向只认第一条；False 时
        # 每次预警都注入。仅外部信号链路使用，默认关闭增强不影响既有行为。
        self._ext_daily_dedup = bool(external_signal_daily_dedup)
        # 分槽开关（第三步才启用）：默认 False → 台账只写 strategy_id、不参与
        # 任何判重/槽锁；True 时才让读键（trigger_status/touch_slot 查询）追加
        # strategy_id（见 _ext_slot_read_strategy_id）。
        self._ext_slot_per_strategy = bool(external_slot_per_strategy)
        self._signal_task: Optional[asyncio.Task] = None
        self._signal_executor: Optional[ThreadPoolExecutor] = None
        # TQ 盘中 1m 主备探测（只留痕，不切换数据源）：仅快照合成通道启动。
        # 独立单 worker 池 + 独立循环，不参与 BarPoller/Dispatcher 装配。
        self._tq_probe: Optional[TqMinuteProbe] = None
        self._tq_probe_task: Optional[asyncio.Task] = None
        self._tq_probe_executor: Optional[ThreadPoolExecutor] = None
        # _handle_bar 串行化锁：源未启用时完全不取（默认路径零变化）；启用后主
        # 循环 bar 与信号线程注入互斥，组合账本/信号评估不并发。锁序恒为
        # _handle_bar_lock → _book_lock（deals 池只取 _book_lock，无反向）。
        self._handle_bar_lock = threading.RLock()
        if signal_file_path:
            formula_names = {
                name for name in (formula_by_strategy or {}).values() if name
            }
            # 接线校验（不阻断启动，明确报错而不是静默不生效）：
            # ① 无公式名 → 文件里每一行都匹配不上，等于永不出信号；
            # ② 路径不存在 → 通达信可能尚未输出，持续轮询并在出现后自动恢复。
            if not formula_names:
                logger.error(
                    "external signal file configured but no strategy formula "
                    "names — every row will be ignored: %s (session %s)",
                    signal_file_path, session_id)
            if not os.path.isfile(signal_file_path):
                logger.error(
                    "external signal file not found at startup: %s (session %s); "
                    "will keep polling and pick it up when it appears — check the "
                    "通达信 条件预警 output path", signal_file_path, session_id)
            # 游标持久化到应用数据目录（不写信号文件目录）：同日重启可从上轮
            # 游标继续消费停机期间新行；首次启动无状态仍按 now 屏蔽历史补齐行。
            state_path = None
            try:
                from ..config import app_root
                state_path = os.path.join(
                    str(app_root()), "data", "external_signal_cursors",
                    "session_%s.json" % session_id)
            except Exception:  # noqa: BLE001 — 无持久化目录时降级为纯内存游标
                state_path = None
            self._signal_source = ExternalSignalFileSource(
                signal_file_path, formula_names,
                clock=now_shanghai, state_path=state_path)
            logger.info(
                "external signal source enabled: %s (formulas %s, poll %.0fs, "
                "daily_dedup=%s)",
                signal_file_path, sorted(formula_names),
                self._signal_poll_interval, self._ext_daily_dedup,
            )
        # 外部信号源跨日重置记账（audit Fix1）：长跑会话跨日不重置则游标停在
        # 昨日、方向去重集合也残留。记引擎启动日，_tick_external_signals 检测
        # 日期变更时清空 (代码, 方向) 去重集合并调 source.reset_daily()（游标
        # 归位当前时间）。
        self._ext_sig_last_date: date = now_shanghai().date()
        # 外部信号方向去重：旧口径「同代码+同日+同方向只认第一条」已由信号槽
        # 分阶段口径（2026-11-30）替换；该集合保留仅为兼容旧字段/日志，不再参与
        # 交易判定。
        self._ext_seen: Set[Tuple[str, str]] = set()
        # 不可解析动作（未知 signal_type）计数：每 50 条 warning 一次。
        self._ext_unparseable_count = 0
        # P0-1：槽「注入后零委托」的重试计数（槽 id → 次数）。槽按交易日独立建档，
        # 跨日清空；计数只用于限制重试，不参与交易判定。
        self._ext_gate_retries: Dict[int, int] = {}
        # 收盘复核完成日期（每日一次，幂等）。
        self._ext_verify_done_date: Optional[date] = None
        # 可观测计数（GET 会话详情的 signal_source 字段）：已消费信号行数 +
        # 最近一次消费的墙钟时间。cursor_time 只反映通达信时间戳，二者配合可
        # 判断「文件在长、引擎在收」。
        self._ext_consumed_count = 0
        self._ext_last_consumed_at: Optional[datetime] = None
        # 决策闸门采集（调参可观测性）：引擎级单例，注入执行引擎与各组合（set_recorder
        # 顺带透传到 risk_manager）。_handle_bar 每组合末尾 drain 落 LiveDecisionEvent + SSE。
        self._recorder = DecisionRecorder()
        for p in portfolios:
            p.set_recorder(self._recorder)
        # 方案 E（阶段二 A）：持仓峰值逐 bar 持久化。缓冲只在「峰值被抬高」时写入，
        # 由 _flush_position_peaks 在 bar 收尾/快照采集/recover 统一 UPSERT 到
        # live_position_peaks；回测不注入 hook，零影响。_peak_rows = 已知在表里的
        # (组合, 代码) 键，用于清仓删行与空转早退。
        self._peak_buffer: Dict[
            Tuple[int, str],
            Tuple[Decimal, Optional[datetime], str, bool]] = {}
        self._peak_rows: Set[Tuple[int, str]] = set()
        self._peak_lock = threading.Lock()
        for p in portfolios:
            p.peak_persist_hook = self._note_peak_raised
            p.peak_adjust_hook = self._note_peak_adjusted
            # 日线风控两段式裁定 sink：15:05 只留档（不生成可执行单），16:00 终审
            p.risk_judgement_sink = functools.partial(
                self._on_daily_risk_judgement, p)
        self._poll_interval = poll_interval
        # B5 市场状态闸（默认关）：regime_provider(code, end_date) → {date: Decimal}
        # 基准收盘全量历史；每组合每日首个 bar 重建因果跟踪器并注入
        # portfolio.current_regime。provider 为 None（默认）时完全不启用，行为不变。
        self._regime_provider = regime_provider
        self._benchmark_codes: Dict[int, str] = benchmark_codes or {}
        self._regime_updated: Dict[int, date] = {}
        # 市场多空门控（2026-11-18）：每组合每交易日首根非 baseline bar 重建
        # tracker 并注入 portfolio.current_market_gate（右移一日语义在 tracker 内）。
        # 只对白名单组合生效；provider 为 None 时完全不启用。
        self._gate_provider = gate_provider
        self._gate_portfolio_ids: set = set(gate_portfolio_ids or ())
        self._gate_specs: Dict[int, dict] = dict(gate_specs or {})
        self._gate_updated: Dict[int, date] = {}
        # 门控更新失败的去重水位：每组合每交易日只落一条 risk/决策事件，
        # 避免日内每分钟重试刷屏（fail-open 语义不变）。
        self._gate_failure_noted: Dict[int, date] = {}
        # 行业层决策（默认关闭）：每组合每交易日首根 bar 重建/命中缓存后注入
        # portfolio.current_industry_gate；provider=None 时整个分支零开销。
        self._industry_gate_provider = industry_gate_provider
        self._industry_gate_portfolio_ids: set = set(
            industry_gate_portfolio_ids or ())
        self._industry_gate_updated: Dict[int, date] = {}
        self._gate_recheck_on_execute = bool(gate_recheck_on_execute)
        # 公司行为（J1/J2，默认关）：组合标量配置 + 时间线提供者 + 每组合每日一次
        # 的应用水位；specs 为空时 _maybe_apply_corporate_actions 第一行即返回。
        self._corporate_action_specs: Dict[int, dict] = dict(corporate_action_specs or {})
        self._corporate_timeline_provider = corporate_timeline_provider
        self._ca_applied: Dict[int, date] = {}
        # 当日除权除息清单加载幂等键（日期集合）：每日只读一次事件表，零 TDX 调用。
        self._ex_div_loaded: set = set()
        # R3：每组合每日首根 bar 已调 enter_day（跨日补算上一日 daily_loss，
        # 与回测对齐——暂停/恢复在日首生效），防混合周期多 bar/日重复调用。
        self._enter_day_updated: Dict[int, date] = {}
        # trading_session（full/am/pm）时段闸：每组合每日首次跳过记 1 条决策
        # 事件防刷屏（内存 set 按 (portfolio_id, date)，Core 重启重记无碍）。
        self._session_skip_recorded: set = set()
        # A2：跨组合优先级排序键留痕（(portfolio_id, date) 去重，每日每组合一条）
        self._priority_recorded: set = set()
        # 事件级去重（进度/推送噪声收敛，不影响交易决策与下单）：
        # daily_closer 用同一份日线快照依次驱动 1d/1w/1mon，每次 _handle_bar 都对
        # 全部持仓跑风控 → 同一 (bar_time, 票, 规则) 的 decision/signal 会重复三轮。
        # 落单侧已有 deferred/在途/同 bar 同向去重，这里只收敛「决策事件落库 +
        # SSE 推送」。键含 bar_time，跨 bar 天然不同；上限按插入序淘汰防长跑膨胀。
        self._emitted_event_keys: "OrderedDict[tuple, None]" = OrderedDict()
        # B-1 未来函数闸门（对齐回测）：日线级信号当日不下单，订单暂存此内存队列，
        # 次一交易日首 bar（bar_time.date() 严格小于当前 bar 日期）放行重走提交链。
        # 持久化（P2，2026-11-09 强化）：DB 是权威足迹——defer 时落 status=deferred
        # 行；recover 只读不删（行 id 挂 order._deferred_row_id）；放行提交成功时
        # 删旧行建 submitted 新行；stop() 兜底把无行单重落库。任何时刻重启/掉电都
        # 能从 DB 重建队列，不再出现「已 recover 到内存、DB 已无行」的丢失窗口。
        self._signal_bar_deferred: List[OrderEvent] = []
        # 2026-12-15：TDX 批量推送模式（batch_row / batch_auto）待确认订单表：
        # key = dispatcher.order_id(order)（落库在 live_order.bridge_order_id），
        # value = {live_order_id, portfolio_id, strategy_id, ts}。_tick_deals 每轮
        # 消费 dispatcher.pop_batch_result(key)：未点击 → 立即回 deferred；已点击
        # → 清表等 _poll_deals legacy 回查认领（失败交既有 180s 复核/expire）。
        self._batch_confirm_watch: Dict[str, dict] = {}
        # 批次1 3a 撤单追价重下：次数记账（引擎内存，重启清零可接受——
        # requote_max_attempts 次数上限兜底，重启后最坏多追价一轮）。
        # key=(strategy_id, stock_code, signal_name, bar_date)，value=已用重试次数。
        self._requote_attempts: Dict[tuple, int] = {}
        # 撤单收敛统一 requote 挂点的防重 set（只触发一次）：条目两种形状——
        #   (strategy_id, stock_code, signal_name, bar_date, attempts)：同键同次数
        #   防重复触发；(“order”, order_id)：同一收敛单只进一次判定（同一单的收敛
        # 事件可能同时出现在主循环消失路径与 deals 池 53/54 终态路径的输入里）。
        self._requote_fired: set = set()
        # P1-1（2026-12-24）：14:50 提前轮次提交的委托行 id（只登记，不参与任何
        # 判定；用于把「提前轮委托」与分钟级/常规日线委托区分开——残量续做只针对
        # 前者）。进程内集合：引擎在 14:52 与 15:05 之间重启会丢标记，最坏退化为
        # 「不续做」（与关闭开关时一致），不会误续做别的单。
        self._advance_close_order_ids: Set[int] = set()
        # 已续做过一次的原委托行 id（保证每单最多续做一次；进程内去重）。
        self._advance_residual_done: Set[int] = set()
        # P1-3：量类公式回退事件的去重（(strategy_id, date)，每策略每交易日一条）
        # 与公式正文缓存（formula_id → content，会话内公式不变，按需懒加载）。
        self._advance_volume_formula_noted: Set[tuple] = set()
        self._formula_text_cache: Dict[int, str] = {}
        # P1-5：外部信号「本轮丢弃」告警节流（(日期, 计数组合)，每组合一条）。
        self._ext_dropped_noted: Set[tuple] = set()
        # P1-5：公式名不匹配告警节流（(公式名, 日期)，每公式每交易日一条）。
        self._ext_formula_mismatch_noted: Set[tuple] = set()
        # XB-2：未绑定公式告警节流（(公式名, 日期)）——只在该会话存在外部信号
        # 绑定时生效（无绑定 → 判定为空，行为与改动前一致）。
        self._ext_unbound_noted: Set[tuple] = set()
        # XB-2：绑定模式下忽略卖出语义信号（REDUCE/CLOSE）的告警节流
        # （(策略 id, signal_type)，进程内一次）。
        self._ext_binding_sell_noted: Set[tuple] = set()
        # 2026-11-26：TDX「已点击发送但委托表未出现」判 rejected 后的补报记账。
        # key 同 _requote_attempts；_unclaimed_retried 按 order id 保证单行只补一次。
        self._unclaimed_retries: Dict[tuple, int] = {}
        self._unclaimed_retried: set = set()
        # 开盘竞价未成交补报（2026-12-01）：key=(portfolio_id, strategy_id, code)，
        # value=当日已补报次数 / 上次补报时刻；_replenish_noted 去重「不补报」原因
        # （同一 key 同一原因每日只落一条事件，避免每 tick 刷屏）。
        self._replenish_day: Optional[date] = None
        self._replenish_attempts: Dict[tuple, int] = {}
        self._replenish_last_at: Dict[tuple, datetime] = {}
        self._replenish_noted: set = set()
        # 批次2：TDX 大额拆单队列（成交驱动）。key=(strategy_id, stock_code)，
        # value={"inflight": OrderEvent 当前在途子单, "pending": [OrderEvent 未提交子单],
        #        "portfolio": Portfolio, "period": str}。子单 1 落库提交后入队，
        # 由 _tick_split_children（deals 回填循环末尾）在前子单成交后逐笔续发。
        # 仅内存：Core 重启即丢（未提交子单不落库无从重建；已落库子单由 D6 去重
        # 防重放）。注意与 _signal_bar_deferred 不同——后者已 DB 持久化可重建。
        self._split_children: Dict[tuple, dict] = {}
        # 成交量残量补单队列（2026-11-19，当日有效）：
        # key=residual_id（vr-<session>-<ps>-<strategy>-<code>-<rand>），
        # value={"portfolio","template","period","target_qty","filled_qty","pending_qty",
        #        "inflight","attempts","ref_price","expire_at","last_bar_key",
        #        "signal_name","signal_bar_time","approved"}。
        # 语义：分钟/日线闸门缩掉的差额不丢弃，按后续完成的新 1m bar 重算可下量
        # 续发；仅内存（当日会话内有效，重启丢失 → 由 TTL/收盘兜底留痕）。
        self._volume_residuals: Dict[str, dict] = {}
        # 日线参考量缓存：(code, 交易日) → 前 5 个有效交易日日均成交量（股）。
        # 失败缓存 None（同一天不重复打 TQ），保证无前视：只取 trade_date 之前。
        self._daily_volume_ref_cache: Dict[tuple, Optional[int]] = {}
        # 残量放弃阈值（可被测试覆盖）：TTL 到当日 14:55、价格偏离 >2%、
        # 同组累计 20 次提交仍无进展。
        self.volume_residual_max_dev_pct = 0.02
        self.volume_residual_max_attempts = 20
        # G5：/deals 成交回报轮询独立节拍（默认 5s，比主循环 60s 更短）——成交秒级回报，
        # 持仓/资金反馈要近实时，不跟 bar 拉取同频。
        self._deals_poll_interval = deals_poll_interval
        # 实盘执行引擎：复用回测 ExecutionEngine，注入桥 dispatcher + 实盘 T+1 检查
        # F5：t1_checker 持每 bar 刷新的桥可用表（SELL 减仓上限用 m_nCanUseVolume）
        self._t1_checker = LiveT1Checker()
        # fail-open 单票最大放行量（2026-12-15）：桥 /positions 刷新失败/无该票时
        # 限制单票最多可卖股数，避免可用表失效时多策略无限放行。配置
        # live.t1_fail_open_max_qty（默认 100000 股；<=0 表示不限，保持旧全量放行）。
        try:
            _t1_cap = ((load_config() or {}).get("live") or {}).get(
                "t1_fail_open_max_qty", 100000)
            self._t1_checker.set_fail_open_max_qty(_t1_cap)
        except Exception:  # noqa: BLE001
            self._t1_checker.set_fail_open_max_qty(100000)
        self._engine = ExecutionEngine(dispatcher, self._t1_checker, recorder=self._recorder)
        # 执行契约文件交接层（file_handoff_enabled 门控，通道无关）：signal/decision/
        # risk 事件同步落 {work_dir}/{session_id}/ 下 signals/risk.jsonl，供外部
        # 诊断/对账。orders.jsonl 由 dispatcher 专职写（避免双写）；写失败不影响主流程。
        self._file_handoff = None
        if getattr(dispatcher, "file_handoff_enabled", False):
            try:
                from .live.file_handoff import FileHandoff
                self._file_handoff = FileHandoff(
                    getattr(dispatcher, "_work_dir", "data/ths"), session_id)
            except Exception:  # noqa: BLE001
                logger.warning("file handoff init failed", exc_info=True)

        # 行情/信号协作者（0010 步骤 2b）：预热/增量 bar 缓存、公式信号注入、周期边界
        # 分发、1w/1mon 通达信注入归 MarketDataService。on_bar 回调注入 self._handle_bar
        # （服务不反向 import LiveEngine，周期/日终 bar 经此回调交回引擎下单/风控）；
        # F5 可用持仓写回经 set_available_map 窄回调。引擎保留同名薄委托方法/property，
        # 既有调用点与测试直连（engine.signal_cache={...}、engine._preheat() 等）穿透。
        self.market_data = MarketDataService(
            self.ctx,
            bar_poller,
            on_bar=(
                self._handle_alert_bar
                if execution_mode == "alert" else self._handle_bar
            ),
            set_available_map=self._t1_checker.set_available_map,
            tq_formula=tq_formula,
            formula_by_strategy=formula_by_strategy,
            formula_count=formula_count,
            formula_count_by_name=formula_count_by_name,
            # 周期边界新鲜度闸（5m/15m/30m/1h）跳过时发 risk 事件（gate=period_bar_freshness）
            emit_risk=self._emit_risk_safe,
        )
        self._signal_scheduler = signal_scheduler
        if (enable_signal_monitor and execution_mode == "alert"
                and signal_scheduler is None):
            from .live.signal_scheduler import SignalScheduler
            self._signal_scheduler = SignalScheduler(
                self.ctx, self.market_data, lambda: self._calendar,
                self.market_data._formula_by_strategy,
                self.market_data._formula_count_by_name,
                self._formula_id_by_strategy,
                self._signal_monitor, self._tq_alert,
            )
        # 委托状态机/成交回填协作者（0010 步骤 3）：order_ref 匹配、/deals 轮询回填、
        # 终态同步、陈旧单失效、filled apply 归 OrderStateMachine。持有 _pending_orders/
        # _last_backfill_time。事件发射经 self._emit 回调注入（不反向 import LiveEngine）。
        # 引擎保留全部同名方法/属性为薄委托，既有测试直连穿透。
        self._order_machine = OrderStateMachine(
            self.ctx, self._emit, resolve_attribution=self._resolve_attribution,
            on_external_deals=self._cancel_deferred_covered_by_external)
        # 熔断编排协作者（0010 步骤 4）：每 bar update_peak/max_drawdown、日终 daily_loss、
        # 计数持久化、3 次转手动、手动恢复、重启读回归 BreakerService。持有 _breaker_count_written。
        # 事件发射经 self._emit 回调注入（不反向 import LiveEngine）。引擎保留同名薄委托。
        self._breaker = BreakerService(self.ctx, self._emit)
        # 账户级聚合风控（D1/D2，2026-11-18）：默认关闭；关闭时 on_bar 首行返回。
        self._account_risk = AccountRiskService(
            self.ctx, self._emit, account_risk_config)
        # 全局应急开关（M2，2026-11-18）：每 30s 从 live_global_switches 刷新一次；
        # 表/行缺失按关闭处理，关闭时订单列表零变化。
        self._global_halt = False
        self._global_switch_checked_at = 0.0
        # 日终/收盘时点编排协作者（0010 步骤 5）：14:30 日终估值（转 breaker）、
        # 15:05 日线级别轮次（1d/1w/1mon 完整 bar；转 market_data，经 on_bar 驱动）、
        # 15:05 收盘清扫（转 orders 回填/终态同步/兜底 cancel）。持有幂等日期标记。
        # on_bar/emit/set_bridge_offline 经回调注入（不反向 import LiveEngine）；
        # 引擎保留三个 _maybe_* 薄方法 + 同名可读写 property 兼容测试直连。
        self._closer = DailyCloser(
            self.ctx,
            self.market_data,
            self._breaker,
            self._order_machine,
            on_bar=self._handle_bar,
            # 日历以 provider 注入：测试在构造后替换 engine._calendar，需读到最新值。
            calendar_provider=lambda: self._calendar,
            emit=self._emit,
            set_bridge_offline=lambda: self._mark_bridge_offline(now_shanghai()),
            # 外部信号文件模式：日终 1w/1mon 通达信补注入同样停用（信号只来自文件）。
            external_signals_only=self._signal_source is not None,
            # 14:50 提前收盘价：仅 auto/shadow 模式生效（预警模式不下单，无意义）。
            advance_close_enabled=(
                self._advance_close_enabled_cfg
                and self.execution_mode in ("auto", "shadow")),
            advance_close_time=self._advance_close_time_cfg,
            # 日线轮次（15:05 预判）时点可配；同一轮次带 risk_judgement=preliminary
            daily_bars_time=self._daily_risk_precheck_time_cfg,
            snapshot_synth=self._snapshot_synth,
            # 规范 2026-11-23：周期末/动态模式的统一判定与预警回调
            period_signal_mode=self._period_signal_mode_cfg,
            on_period_alert=self._handle_period_alert,
            # 规范 3.6：14:50 反转 close_next_open → 次日 deferred 卖单
            on_reversal_close=self._handle_reversal_closes,
            # A3（2026-11-18）：14:30 日终写组合资金日序列
            on_daily_snapshot=self._write_daily_portfolio_snapshots,
            # F3（2026-11-18）：15:05 收盘清扫后输出当日缺失分钟段清单（只观测）
            on_daily_gap_report=self._report_daily_gap,
            # F4（2026-11-18）：15:05 收盘清扫后抽样交叉校验收盘价（只观测）
            on_daily_cross_check=self._report_daily_cross_check,
        )

        # 已分发过周期边界的 1m stime 集合——同根 bar 二次触发时挡掉重复周期分发。
        # BarPoller 按 code 独立判定完成：慢股票在下一轮 poll 才完成同一 stime
        # （真机 14:30 被二次驱动，15m 二次白拉）。周期分发全局重拉全 stock_codes +
        # 周期策略二次求值 = 白拉；1m 策略不受影响（每轮 bar.stocks 只含当轮新完成
        # 股票，慢股票仍在其完成那轮被驱动求值）。stime 含日期，跨日无碰撞。
        # 只在「成功派发」后才登记（新鲜度闸跳过不登记，留给 _pending_boundaries 补偿）。
        # 属 _on_bar 编排状态（非行情数据本身），留引擎。
        self._dispatched_boundaries: set = set()
        # 待补偿边界：{boundary_time: {period}}。周期边界因「最新完成 bar 非当日」
        # （gate=period_bar_freshness）整批跳过时登记；后续 1m bar 触发时重试，
        # 拿到当日 bar 派发成功即移除；超 _PENDING_BOUNDARY_TTL 放弃（记 WARNING）。
        self._pending_boundaries: Dict[datetime, Set[str]] = {}
        # F3：当日「仍缺」的分钟时间点（缺口补派后仍缺 + 周期边界超窗放弃），
        # 日终压缩为缺失分钟段清单（gate=bar_gap_daily）供人工判断影响。
        self._day_missing_minutes: Dict[date, Set[datetime]] = {}
        # F4：抽样交叉校验当日已执行标记（每日收盘清扫后一次）
        self._cross_check_done_date: Optional[date] = None

        self._running = False
        # I-5：stop 请求标记（stop() 首行置 True、start() 重置 False）。提交链入口
        # 据此拒新单——_running 兼作「循环是否在跑」，直调 _handle_bar 的同步路径
        # （测试/ recover 前置）需要放行，故用独立标记表达「已请求停止」语义。
        self._stop_requested = False
        self._task: Optional[asyncio.Task] = None
        # G5：/deals 回填轮询的独立任务（与主循环并行，见 _deals_loop）
        self._deals_task: Optional[asyncio.Task] = None
        # 审计 #3：_loop 的同步阻塞 I/O（heartbeat/poll/_maybe_daily_*，全用同步
        # httpx.Client）整轮丢到此单 worker 线程执行——事件循环不再被阻塞 I/O 冻结。
        # max_workers=1 让主循环 tick 严格串行：signal_cache / 行情缓存等主池私有状态
        # 无并发竞争（沿用既有「同事件循环协作式」的串行语义，只是换到线程）。
        # 单 worker 还保证 cancel 后已排队的 tick 不与下一轮重叠（asyncio.Lock 在 cancel
        # 时会释放，无法保证；单 worker 天然排队）。
        self._executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1)
        # I-8（audit）：_deals_loop 的 tick 投独立单 worker 池——与主循环各自的
        # 1-worker 池互不饿死（真机：主循环拉 ~73 只行情 50-57s/轮时，5s 节拍的
        # deals 回填不再排队等主 tick）。共享资源由 TQ 锁 get_tdx_lock 串行化；
        # I-8/C2（终审）：两池**真并发**后，跨池记账（pending_orders 增删遍历、
        # backfill/apply、持仓现金更新）不再靠协作式约定，由引擎级 _book_lock 串行化
        # （锁序恒为 book_lock → get_tdx_lock，无反向获取，无死锁）。
        self._deals_executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="live-deals"
        )
        # C2（终审）：引擎级记账锁。主池（bar/approve/submit/超时收割/收盘清扫）与
        # deals 池（5s 回填）独立后，三处真并发冲突点由调用点持锁串行：
        #   ① _tick_main 超时收割段（expire 兜底 + cancel_unfilled 收割 apply）
        #   ② 收盘清扫 apply 段（_maybe_close_sweep → DailyCloser）
        #   ③ _tick_deals 回填段（poll_deals → backfill → apply / pending 增删）
        #   ④ _handle_bar 遍历 _pending_orders.values()（vs 跨池 pop/整字典替换）
        # RLock：锁内允许调 SDK（get_tdx_lock 不反向取本锁），嵌套持锁安全。
        self._book_lock = threading.RLock()
        # P0-2：把引擎账本锁注入各组合。deals 回填池在另一线程插入新仓/镜像
        # quantity·avg_cost（同持 _book_lock），组合侧风控判定/额度计算/净值合计
        # 在锁内取值 → 不再出现「dictionary changed size during iteration」吞掉
        # 整批信号，止损数量也不会读到半更新持仓。回测装配不注入（book_lock=None）。
        for p in self.ctx.portfolios:
            p.book_lock = self._book_lock
        # _emit 跨线程投递用：start() 时捕获运行中的事件循环；worker 线程内 _emit 经
        # call_soon_threadsafe 回到事件线程 put_nowait（asyncio.Queue 非线程安全）。
        # None = 尚未 start（直接同步调 _emit 的旧测试路径 → 直接 put_nowait）。
        self._loop_ref: Optional[asyncio.AbstractEventLoop] = None
        self._bridge_online = True
        # 桥心跳观测（2026-11-30）：页面 GET /bridge-status 只读这两个内存字段，
        # 不再为了展示去发阻塞探针（TDX/TQ 忙时会排到 30s+）。
        self._bridge_last_ok_at: Optional[datetime] = None
        self._bridge_last_fail_at: Optional[datetime] = None
        self._bridge_last_error: Optional[str] = None
        # P2-6：桥离线起点（只记第一次，供恢复时计算缺口与补派 count；恢复成功后清空）
        self._offline_since: Optional[datetime] = None
        # 恢复首轮的补派计划（count/gap_start）与待消费的放大 count（P2-6）
        self._gap_recovery_plan: Optional[dict] = None
        self._pending_backfill_count: int = 0
        # P1-3（2026-11-12）：补派 poll 抛非 BridgeUnavailableError 异常时计数已被
        # 消费（旧实现静默清零 = 永久放弃补派）。保留计数重试，并按缺口计划只落
        # 一条 `gate=bar_gap/action=retry` 事件（成功审计或新缺口计划时复位）。
        self._backfill_retry_reported: bool = False
        # P2-8：上一轮各段耗时（ms）与最近一次饱和告警时间（工作台/日志可观测）
        self._last_tick_profile: Dict[str, int] = {}
        self._tick_profile_total_ms: int = 0
        self._tick_saturation_warned_at: Optional[datetime] = None
        # 掘金「桥 1m 放行探测」辅助状态（默认行情源仍是快照合成，桥只辅助）：
        # 本会话已借桥 bar 放行过的 code（不再重复探）+ 失败退避截止时间。
        self._bridge_probe_released_codes: set = set()
        self._bridge_probe_next_at: Optional[datetime] = None
        # 继承仓位市值扣减虚拟现金后若现金为负（资金基准填得小于继承市值），
        # 只告警一次，避免 60s 快照节拍刷屏。
        self._neg_cash_warned = False
        # 存活监控信号（进程内 watchdog 读）：主循环每轮起始刷新心跳；start 记录
        # 启动时刻用于预热宽限。仅两个赋值，不增加任何 TQ/桥调用。
        self._started_at: Optional[datetime] = None
        self._last_tick_at: Optional[datetime] = None
        # 三个幂等日期标记已迁入 self._closer（DailyCloser，0010 步骤 5）；下列赋值经
        # 同名 property 委托穿透到 closer 字段（初始化为 None，与 closer 默认一致）。
        self._last_daily_date = None
        self._last_daily_bar_date = None
        self._last_close_sweep_date = None
        self._last_advance_close_date = None
        # _pending_orders / _last_backfill_time 已迁入 self._order_machine（0010 步骤 3）；
        # 引擎保留同名可读写 property 委托（recover 直接赋值 self._pending_orders = {...}、
        # 测试直连 engine._pending_orders 穿透到同一份字典）。
        # F5：最近处理 bar 的强引用（看门狗取「最后一根 bar」的 period/bar_time；
        # 强引用防对象 id 复用）。None=尚未处理任何 bar。
        self._available_bar: Optional["BarEvent"] = None
        # P1#4（2026-11-16）：桥可用持仓刷新的判重键（按 bar_time，而非 bar 对象身份
        # ——1m 节拍与周期边界 bar 可能是同一时刻的两个不同 BarEvent）。
        self._available_bar_time: Optional[datetime] = None
        # P1（2026-11-09）：最近一次收到的分钟级 bar 的交易日，以及「上一根之前的
        # 值」（bar 日期推进时才更新，多组合共享同一 bar 时判定一致）。用于 deferred
        # 过期判定区分「due 当日行情失效、根本没机会放行」与「真跨过放行窗口」。
        self._last_minute_bar_date: Optional[date] = None
        self._prev_minute_bar_date: Optional[date] = None
        # D4/H4：每组合已持久化的熔断计数（LiveSessionPortfolio.circuit_breaker_count）
        # 已迁入 self._breaker（BreakerService，0010 步骤 4）；引擎保留同名可读写
        # property 委托（recover 直接赋值 self._breaker_count_written[pid]=n、测试直连
        # engine._breaker_count_written 穿透到同一份字典）。
        # D3：最近一次对账结果——虚拟持仓 vs 真实持仓按 code 比对的差异列表
        # （{code, virtual, real, diff, computed_at}）。只记录/告警，不自动修正账面
        # （首期安全）；recover/收盘复查/每轮账户采集导入后都会重算（见
        # _set_reconcile_mismatches）。
        self._reconcile_mismatches: List[dict] = []
        # I-7：收盘复查对账的幂等日期标记（每交易日一次，见 _maybe_reconcile_after_close）
        self._last_reconcile_date: Optional[date] = None
        # 取价梳理 F5：「顺延单在等首根 1m bar」的显式告警去重日期（每交易日一条）
        self._deferred_waiting_warned: set = set()
        # 人工干预：柜台持仓里「平台台账 + 在途单」解释不了的增减量的已报去重键
        # （code, virtual, real, action），防同一差异每轮采集重复刷审计/SSE。
        self._manual_intervention_reported: set = set()
        # 外部成交覆盖按「组合 + 代码 + 交易日」匹配、但成交归属落在别的策略上
        # 的留痕去重键（多策略共池时人工成交可能记到池内第一个策略）。
        self._external_cover_mismatch_noted: set = set()
        # 人工干预：柜台持仓行连续缺失计数（code -> 次数）。连续
        # _COUNTER_ABSENT_CONFIRM 次确认才按「柜台已清仓」清理虚拟账本，
        # 防单次行情/持仓读取不完整误清仓。
        self._counter_absent_streak: Dict[str, int] = {}
        # P1-8：零估值仓（三级兜底全缺 → 市值按 0）risk 事件去重（每 code 每日一次）
        self._valuation_gap_date: Optional[date] = None
        self._valuation_gap_noted: set = set()
        # B5：SSE 事件总线（0010 步骤 1 抽到 core.engine.live.event_bus.EventBus）。
        # 持有订阅队列集合、跨线程投递、ping 心跳；引擎保留 _emit/stream_events 薄委托，
        # 并暴露 _stream_subscribers/_stream_ping_interval 兼容测试直连。
        self._event_bus = EventBus(ping_interval=stream_ping_interval, clock=now_shanghai)

    @property
    def _stream_subscribers(self) -> List["asyncio.Queue"]:
        """兼容测试直连（append/extend/in）：转发到 EventBus 的订阅列表。"""
        return self._event_bus.subscribers

    @property
    def _stream_ping_interval(self) -> float:
        return self._event_bus.ping_interval

    @_stream_ping_interval.setter
    def _stream_ping_interval(self, value: float) -> None:
        self._event_bus.ping_interval = value

    # ---- EngineContext 委托（0010 步骤 2a）----
    # 这些字段已迁入 self.ctx；保留同名 property 让既有调用点与测试的直接赋值
    # （engine.portfolios=[...]、engine._code_period_count={...}、engine._dispatcher=...）
    # 穿透到同一份 ctx 对象，纯搬移不改行为。
    @property
    def session_id(self) -> int:
        return self.ctx.session_id

    @session_id.setter
    def session_id(self, value: int) -> None:
        self.ctx.session_id = value

    @property
    def portfolios(self) -> List[Portfolio]:
        return self.ctx.portfolios

    @portfolios.setter
    def portfolios(self, value: List[Portfolio]) -> None:
        self.ctx.portfolios = value
        # 构造后替换组合列表（测试直连 / recover 重建）也要注入决策采集器与账本锁
        rec = getattr(self, "_recorder", None)
        if rec is not None:
            for p in value:
                p.set_recorder(rec)
        lock = getattr(self, "_book_lock", None)
        if lock is not None:
            for p in value:
                p.book_lock = lock
        # 2026-11-25：组合列表被替换（recover 重建）时补挂日线风控裁定 sink
        for p in value:
            p.risk_judgement_sink = functools.partial(
                self._on_daily_risk_judgement, p)

    @property
    def _dispatcher(self) -> HttpBridgeDispatcher:
        return self.ctx.dispatcher

    @_dispatcher.setter
    def _dispatcher(self, value: HttpBridgeDispatcher) -> None:
        self.ctx.dispatcher = value

    @property
    def _db_session_factory(self) -> Callable[[], Session]:
        return self.ctx.db_session_factory

    @_db_session_factory.setter
    def _db_session_factory(self, value: Callable[[], Session]) -> None:
        self.ctx.db_session_factory = value

    @property
    def _code_period_count(self) -> Dict[tuple, int]:
        return self.ctx.code_period_count

    @_code_period_count.setter
    def _code_period_count(self, value: Dict[tuple, int]) -> None:
        self.ctx.code_period_count = value

    # ---- MarketDataService 委托（0010 步骤 2b）----
    # 缓存/公式注入配置归 MarketDataService；保留可读写 property 让既有测试直连
    # （engine.signal_cache={...}、engine._tq_formula.compute_injected_batch=...、
    # engine._preheat_cache[...] = ...）穿透到同一份服务对象。
    @property
    def signal_cache(self) -> Dict:
        return self.market_data.signal_cache

    @signal_cache.setter
    def signal_cache(self, value: Dict) -> None:
        self.market_data.signal_cache = value

    @property
    def _preheat_cache(self) -> Dict[tuple, dict]:
        return self.market_data._preheat_cache

    @property
    def _tq_formula(self):
        return self.market_data._tq_formula

    @property
    def _formula_by_strategy(self) -> Dict[int, str]:
        return self.market_data._formula_by_strategy

    @property
    def _formula_count(self) -> int:
        return self.market_data._formula_count

    @property
    def _formula_count_by_name(self) -> Dict[str, int]:
        return self.market_data._formula_count_by_name

    @property
    def _period_count(self) -> Dict[str, int]:
        return self.market_data._period_count

    @property
    def _strategy_periods(self) -> set:
        return self.market_data._strategy_periods

    # ---- OrderStateMachine 委托（0010 步骤 3）----
    # 在途单字典/最近回填时点归 OrderStateMachine；保留可读写 property 让 recover 的
    # 直接赋值（self._pending_orders = {...}）与测试直连穿透到同一份对象。
    @property
    def _pending_orders(self) -> Dict[int, "LiveOrder"]:
        return self._order_machine.pending_orders

    @_pending_orders.setter
    def _pending_orders(self, value: Dict[int, "LiveOrder"]) -> None:
        self._order_machine.pending_orders = value

    @property
    def _last_backfill_time(self) -> Optional[datetime]:
        return self._order_machine.last_backfill_time

    @_last_backfill_time.setter
    def _last_backfill_time(self, value: Optional[datetime]) -> None:
        self._order_machine.last_backfill_time = value

    # _breaker_count_written 归 BreakerService（0010 步骤 4）；返回活字典引用，
    # 让 recover 的 self._breaker_count_written[k]=n 与测试的 engine._breaker_count_written[k]=n
    # 穿透到同一份对象。
    @property
    def _breaker_count_written(self) -> Dict[int, int]:
        return self._breaker.counts_written

    @_breaker_count_written.setter
    def _breaker_count_written(self, value: Dict[int, int]) -> None:
        self._breaker.counts_written = value

    # ---- DailyCloser 委托（0010 步骤 5）----
    # 三个幂等日期标记归 DailyCloser；保留可读写 property 让测试直连
    # （engine._last_daily_date = today、engine._last_close_sweep_date 读判等）穿透。
    @property
    def _last_daily_date(self):
        return self._closer.last_daily_date

    @_last_daily_date.setter
    def _last_daily_date(self, value) -> None:
        self._closer.last_daily_date = value

    @property
    def _last_daily_bar_date(self):
        return self._closer.last_daily_bar_date

    @_last_daily_bar_date.setter
    def _last_daily_bar_date(self, value) -> None:
        self._closer.last_daily_bar_date = value

    @property
    def _last_close_sweep_date(self):
        return self._closer.last_close_sweep_date

    @_last_close_sweep_date.setter
    def _last_close_sweep_date(self, value) -> None:
        self._closer.last_close_sweep_date = value

    @property
    def _last_advance_close_date(self):
        return self._closer.last_advance_close_date

    @_last_advance_close_date.setter
    def _last_advance_close_date(self, value) -> None:
        self._closer.last_advance_close_date = value

    # ---------------- B5 SSE 事件流（委托 EventBus，0010 步骤 1）----------------
    def _first_emit_for_key(self, key: Optional[tuple]) -> bool:
        """同键事件只放行一次（key=None 不去重，用于无 bar_time 的事件）。

        仅用于展示层收敛（decision/signal 落库与 SSE），不参与任何交易闸门。
        """
        if key is None:
            return True
        if key in self._emitted_event_keys:
            return False
        self._emitted_event_keys[key] = None
        while len(self._emitted_event_keys) > _EVENT_DEDUPE_MAX:
            self._emitted_event_keys.popitem(last=False)
        return True

    def _emit(self, event_type: str, payload: dict) -> None:
        """向所有 SSE 订阅队列广播（委托 EventBus.emit，线程安全语义见 event_bus）。"""
        self._emit_file_handoff(event_type, payload)
        self._event_bus.emit(event_type, payload)

    def _emit_file_handoff(self, event_type: str, payload: dict) -> None:
        """挂了执行契约文件交接层的会话：signal/decision/risk 事件同步写交接文件。

        失败只 warning 不影响主流程（SSE 投递与落库是权威通道，交接文件是
        外部诊断/对账副本）。order 事件不落（orders.jsonl 由 dispatcher 专职写）。
        """
        handoff = self._file_handoff
        if handoff is None or event_type not in ("signal", "decision", "risk"):
            return
        try:
            entry = {"type": event_type, **payload}
            if event_type == "signal":
                handoff.write_signal(entry)
            else:
                handoff.write_risk(entry)
        except Exception:  # noqa: BLE001
            logger.warning("file handoff write failed (%s)", event_type, exc_info=True)

    def _emit_to_subscribers(self, ev: dict) -> None:
        """兼容旧调用/测试：直接向订阅队列投递（委托 EventBus）。"""
        self._event_bus._emit_to_subscribers(ev)

    def stream_events(self) -> AsyncIterator[dict]:
        """SSE 事件流（委托 EventBus.stream；公共签名不变，live.py 与测试仍调此方法）。

        直接返回内部 async generator（不用 `async for ... yield` 包裹），这样调用方
        aclose() 直接作用于 bus 的生成器，其 finally（退订队列）立即执行。
        """
        return self._event_bus.stream(lambda: self._running)

    # ---------------- 行情/信号缓存（委托 MarketDataService，0010 步骤 2b）----------------
    # 以下方法/静态方法保留为薄委托：实现已迁到 core.engine.live.market_data.MarketDataService，
    # 缓存（_preheat_cache/signal_cache）归服务所有。保留同名入口让既有调用点与测试直连
    # （engine._preheat()、engine._get_bars_with_increment(...)、LiveEngine._bars_to_formula_df(...)
    # 等）无需改动，纯搬移不改行为。
    def _preheat(self, only_missing: bool = False) -> None:
        self.market_data.preheat(only_missing=only_missing)

    def _make_cache_entry(self, bars: list, count: int) -> dict:
        return self.market_data._make_cache_entry(bars, count)

    def _get_bars_with_increment(self, code: str, period: str, count: int) -> list:
        return self.market_data.get_bars_with_increment(code, period, count)

    @staticmethod
    def _bar_stime(bar: dict) -> Optional[datetime]:
        return MarketDataService._bar_stime(bar)

    @staticmethod
    def _sort_and_cap(bars: list, count: int) -> list:
        return MarketDataService._sort_and_cap(bars, count)

    @staticmethod
    def _max_stime(bars: list) -> Optional[datetime]:
        return MarketDataService._max_stime(bars)

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        """起 asyncio 循环任务，绑定 BarPoller.on_bar 回调。"""
        if self._running:
            return
        self._running = True
        self._started_at = now_shanghai()
        self._last_tick_at = self._started_at
        self._stop_requested = False  # 重启支持：清掉上次 stop 的拒单闸
        # 审计 #3：捕获运行中的事件循环，供 _emit 跨线程 call_soon_threadsafe 回投。
        self._loop_ref = asyncio.get_running_loop()
        self._event_bus.bind_loop(self._loop_ref)
        # 审计 #3：stop() 会 shutdown executor（释放非 daemon worker 线程，防进程退出
        # 挂起）；若引擎被重启（同实例二次 start），旧 executor 已 shutdown → 重建一个。
        # 每次 start 重建开销可忽略（1 线程，session 生命周期内仅一次）。
        if self._executor is not None:
            try:
                self._executor.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        self._executor = ThreadPoolExecutor(max_workers=1)
        # I-8：deals 独立池同理随 start 重建（stop 已 shutdown 旧池）
        if self._deals_executor is not None:
            try:
                self._deals_executor.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        self._deals_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="live-deals"
        )
        # 外部信号轮询独立池（同 deals 池语义：不占主 worker、也不与 deals 抢
        # /deals 回填）；只有配置了 signal_file_path 才会起任务。
        if self._signal_executor is not None:
            try:
                self._signal_executor.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        self._signal_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="live-signal"
        )
        # TQ 盘中 1m 主备探测（0011 后续）：只在快照合成通道启动——周期性读 TQ 1m
        # 最新时间戳并留痕（[tq-1m-probe]），不切换数据源、不影响信号与下单。
        if self._tq_probe_executor is not None:
            try:
                self._tq_probe_executor.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        if self._snapshot_synth is not None:
            self._tq_probe_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="live-tqprobe"
            )
            self._tq_probe = TqMinuteProbe(
                self.session_id, self._tq_probe_codes,
                interval_seconds=_TQ_PROBE_INTERVAL,
            )
            self._tq_probe_task = asyncio.create_task(self._tq_probe_loop())
        # I-6（audit）：启动一次性同步重活（通达信 1w/1mon 注入 + 全量预热拉取）
        # 经 executor 执行——事件循环不被 TDX 计算/桥拉取阻塞（SSE/HTTP 保持响应）。
        # await 等其完成再起循环，时序语义与原同步内联一致。
        await self._loop_ref.run_in_executor(self._executor, self._sync_startup)
        # 通道价格模式声明（盘前强制 approval 时记一条决策事件，工作台可见）
        self._announce_pre_open_price_mode()
        # G2：盘前参数生效值（含会话级来源）只公告一次
        self._announce_pre_open_config()
        self._bar_poller.on_bar = self._on_bar
        # 基线那根（首次建基线/离线恢复首根）也交付引擎：只放行 deferred，不跑公式
        self._bar_poller.on_baseline_bar = self._on_bar
        # 1m 缺根审计：缺 bar 必须可见（不补派、不阻断）
        self._bar_poller.on_gap = self._on_minute_gap
        # 快照源冻结审计：冻结根已被合成器丢弃，这里出 risk 事件（可回放对账）
        if self._snapshot_synth is not None:
            self._snapshot_synth.on_frozen = self._on_snapshot_frozen
        self._task = asyncio.create_task(self._loop())
        self._task.add_done_callback(functools.partial(self._on_loop_done, "main"))
        # G5：独立 /deals 回填轮询（5s 节拍，不随主循环 60s 拉 bar 一起）
        if self.execution_mode != "alert":
            self._deals_task = asyncio.create_task(self._deals_loop())
            self._deals_task.add_done_callback(functools.partial(self._on_loop_done, "deals"))
            # 外部信号注入（0011）：独立短节拍只读预警文件，与 60s 主循环解耦。
            # alert 模式不注入（与主循环早退同口径）。
            if self._signal_source is not None:
                self._signal_task = asyncio.create_task(self._signal_loop())
                self._signal_task.add_done_callback(
                    functools.partial(self._on_loop_done, "signals"))

    def _on_loop_done(self, name: str, task: asyncio.Task) -> None:
        """循环任务死亡监控（防 2026-11-03 08:54 式静默僵死）。

        生产实证（2026-11-03）：``_loop`` 任务被 CancelledError 静默杀死
        （非 stop 路径——stop 先置 ``_running=False`` 再 cancel），引擎从此
        零 tick：当日 deferred 单永不放行、盘中风控停摆，且无任何日志。
        本回调分类处置：

        - cancelled 且 ``_running=False`` → 正常 stop，静默；
        - cancelled 且 ``_running=True`` → 异常死亡 → WARNING + 自愈重启；
        - 异常退出（``task.exception()`` 非 None）→ CRITICAL + 自愈重启；
        - 无异常退出（while 条件意外转假）→ WARNING + 自愈重启。

        注：SystemExit/KeyboardInterrupt 在 tick 内逃逸会直接杀死整个事件
        循环（CPython Task.__step 对 BaseException 子类 set_exception 后
        re-raise 进 loop.run_forever）——那是进程级崩溃（uvicorn 退出，必然
        可见），不属于本监控的静默僵尸范畴。done-callback 在事件循环线程
        执行，create_task 安全；name 由 partial 按任务绑定（main/deals
        双循环并发死亡不串标）。
        """
        if task.cancelled():
            if not self._running:
                return
            logger.warning(
                "%s loop task cancelled unexpectedly while running "
                "(session %s) — auto-restart",
                name, self.session_id,
            )
        else:
            exc = task.exception()
            if exc is not None:
                logger.critical(
                    "%s loop task died with %r (session %s) — auto-restart",
                    name, exc, self.session_id,
                )
            else:
                logger.warning(
                    "%s loop exited unexpectedly (session %s) — auto-restart",
                    name, self.session_id,
                )
        if not self._running:
            return
        if name == "main":
            coro = self._loop
        elif name == "deals":
            coro = self._deals_loop
        else:
            coro = self._signal_loop
        new_task = asyncio.create_task(coro())
        new_task.add_done_callback(functools.partial(self._on_loop_done, name))
        if name == "main":
            self._task = new_task
        elif name == "deals":
            self._deals_task = new_task
        else:
            self._signal_task = new_task

    def _sync_startup(self) -> None:
        """start() 的一次性同步重活（I-6：在主 executor worker 线程执行）。

        C6(C)：启动时通达信注入 1w/1mon 策略信号（桥端 xtdata 拉不到，仅此通路），
        一次同步 TDX 计算（get_tdx_lock 串行）；随后预热 1m/5m/15m/30m/1h 历史 bar
        到 _preheat_cache（运行期增量拼接，省每 bar/每边界全量重拉）。必须在 _loop
        起来前完成（否则首个 bar 触发时缓存未就绪）；单 (code,period) 失败不阻断，
        运行期自愈。
        """
        # 外部信号文件模式：1w/1mon 的 TQ 启动注入同样停用（信号只来自预警文件，
        # 避免启动即有 TQ 预填信号与文件路径并存）。预热保留（行情/风控仍需历史）。
        if self.execution_mode != "alert" and self._signal_source is None:
            now = now_shanghai()
            today = now.date()
            # 规范 2026-11-23：仅「周期末交易日 + 15:05 后」注入完成周期信号；
            # 盘中启动只预热行情，不写滚动 1w/1mon 信号（避免周内/月内翻转值入库）。
            after_close = (now.hour, now.minute) >= (15, 5)
            periods = tuple(
                p for p in ps.DYNAMIC_PERIODS
                if after_close and ps.is_period_end_day(self._calendar, p, today)
            )
            if periods:
                self._inject_startup_periods(
                    datetime.combine(today, datetime.min.time()), periods=periods
                )
        self._preheat()
        # 日线风控终审缺失体检（问题 K，2026-12-23）：上一交易日只有 15:05 预判、
        # 没有 16:00 终审 → 显式告警（不改「无 final 不执行卖出」的安全语义）。
        self._warn_missing_daily_risk_final_prev_day()

    def _dispatcher_close_safe(self) -> None:
        """TQ 1.3.1：释放 dispatcher 资源（best-effort，可安全重复调用）。

        stop() 经主 executor 执行本方法（I-5）：close 排队于在途 tick 之后——
        在途 tick 持 get_tdx_lock 跑完后 close 自然获得锁，事件循环不被 TDX
        退订对账阻塞。TdxTqDispatcher.close 做行情退订对账；其余通道 close 为
        轻量/无操作；QMT 桥无 close 则跳过。失败仅告警，不阻断停止流程。
        """
        close = getattr(self._dispatcher, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                logger.warning("dispatcher close failed on stop", exc_info=True)

    def _cancel_inflight_orders_on_stop(self) -> None:
        """I-3（终审）：stop 时对在途真实单 best-effort 撤单（主 executor worker 执行）。

        在途集合以 DB 为准（submitted/partial，与 poll_deals/sync_pending_orders 同一
        口径；_pending_orders 缓存的 ORM 实例可能已随原 session 关闭而 detached）：
        有 order_ref → 尽力 ``dispatcher.cancel_order(ref, code)``（复用 A-1 撤单；
        异常吞并计数）；通道不支持撤单（如 QMT 桥）或单无 order_ref → 计入风险汇总。
        停止后不再有轮询收敛这些单，撤单失败/无 ref 的部分汇成**一条**
        risk 事件（中文，工作台事件日志可见），提示人工核对柜台委托。
        """
        factory = self._db_session_factory
        if factory is None:
            return
        db = factory()
        if db is None:
            # alert 模式（无 DB、不下单）：无在途单可撤
            return
        try:
            inflight = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.status.in_(["submitted", "partial"]),
                )
                .all()
            )
            if not inflight:
                return
            logger.info(
                "stop: %d in-flight order(s) at stop, best-effort cancel (session %s)",
                len(inflight), self.session_id,
            )
            cancel = getattr(self._dispatcher, "cancel_order", None)
            supports_cancel = (
                callable(cancel)
                and getattr(self._dispatcher, "supports_cancel", True) is not False
            )
            failed: List[str] = []
            no_ref: List[str] = []
            for lo in inflight:
                label = "%s %s" % (lo.stock_code, (lo.trade_type or "").upper())
                ref = lo.order_ref
                if not ref:
                    no_ref.append(label)
                    continue
                if not supports_cancel:
                    failed.append("%s（%s，通道不支持撤单）" % (ref, label))
                    continue
                try:
                    if cancel(ref, lo.stock_code):
                        logger.info(
                            "stop: cancel requested for in-flight order %s (ref=%s)",
                            lo.id, ref,
                        )
                    else:
                        failed.append("%s（%s，撤单返回失败：%s）" % (
                            ref, label,
                            getattr(self._dispatcher, "last_error", "") or "无原因"))
                except Exception as e:  # noqa: BLE001 — best-effort：单笔失败不阻断停止
                    failed.append("%s（%s，撤单异常：%s）" % (ref, label, e))
                    logger.warning(
                        "stop: cancel_order error for order %s ref %s: %s", lo.id, ref, e,
                    )
            if not failed and not no_ref:
                return
            parts = []
            if failed:
                parts.append("撤单失败 %d 笔：%s" % (len(failed), "；".join(failed)))
            if no_ref:
                parts.append(
                    "无 order_ref 在途单 %d 笔（%s），停止后无法追踪终态"
                    % (len(no_ref), "、".join(no_ref))
                )
            message = (
                "会话停止时存在未完结在途单——%s，请人工核对柜台委托与成交" % "；".join(parts)
            )
            self._emit("risk", {"rule": "stop_inflight_orders", "message": message})
            logger.warning("stop: %s (session %s)", message, self.session_id)
        finally:
            db.close()

    async def stop(self) -> None:
        """停循环任务。"""
        logger.info(
            "engine.stop begin: session=%s %s main_task=%s deals_task=%s",
            self.session_id, process_tag(),
            self._task is not None, self._deals_task is not None)
        self._running = False
        # I-5：先置拒单闸——cancel 期间在途 tick 若再走 _handle_bar 不发新单
        self._stop_requested = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("live loop task ended with error on stop")
            self._task = None
        if self._deals_task is not None:
            self._deals_task.cancel()
            try:
                await self._deals_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("deals loop task ended with error on stop")
            self._deals_task = None
        if self._signal_task is not None:
            self._signal_task.cancel()
            try:
                await self._signal_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("signal loop task ended with error on stop")
            self._signal_task = None
        if self._tq_probe_task is not None:
            self._tq_probe_task.cancel()
            try:
                await self._tq_probe_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("tq 1m probe loop task ended with error on stop")
            self._tq_probe_task = None
        self._tq_probe = None
        # I-3（终审）：置闸后、close 前对在途真实单 best-effort 撤单。此刻两循环任务
        # 已 cancel，在途 tick 排在主单 worker 池里先跑完，本步经同一池串行执行——
        # 读到的 _pending_orders 不再被并发修改。撤单走 worker 线程（SDK/HTTP 同步调），
        # risk 汇总事件经 EventBus 跨线程回投（loop 引用尚未清空）。
        try:
            await asyncio.get_running_loop().run_in_executor(
                self._executor, self._cancel_inflight_orders_on_stop
            )
        except RuntimeError:
            self._cancel_inflight_orders_on_stop()
        # 审计 #3：停止后清空 loop 引用——worker 线程已不再产生 _emit；
        # 之后若再有同步直调 _emit（测试 / 外部），走「无 loop」直接 put_nowait 路径。
        self._loop_ref = None
        self._event_bus.clear_loop()
        # B-1：停会话前把内存 deferred 队列**如实重落库**——旧实现只清空内存并
        # 无条件打「kept in DB」，但 recover 转移语义下 DB 行早已被删，停会话即丢
        # （2026-11-09 实证：14:59 restart 后 4 单仅剩内存）。此处兜底：无行单补插
        # status=deferred 行、已有行不动，保证任何时刻重启都能从 DB 重建。
        if self._signal_bar_deferred:
            attempted = len(self._signal_bar_deferred)
            try:
                kept = await asyncio.get_running_loop().run_in_executor(
                    self._executor, self._persist_deferred_queue_on_stop
                )
            except RuntimeError:
                # executor 已 shutdown（重复 stop）→ 同步兜底
                kept = self._persist_deferred_queue_on_stop()
            logger.info(
                "stop: %d deferred daily-signal order(s) persisted as "
                "status=deferred (rows kept/created: %d), next session recover "
                "will restore (session %s)",
                attempted, kept, self.session_id,
            )
        self._signal_bar_deferred.clear()
        # M1：停会话作废未审批单（status=dropped）——批准动作依赖运行中实例，
        # 重启不重放（旧待批单可能已过时效/价格环境已变，宁可作废让人重新决策）。
        self._drop_pending_approvals()
        # 批次2：清空拆单队列。在途子单（已落库 submitted）由 I-3 stop 撤单与
        # 超时撤单兜底；未提交子单不落库，随队列丢弃（预期行为）。
        # P1#2（2026-11-16）：旧实现只打一行 INFO 就 clear，工作台完全看不出
        # 「拆单队列被丢弃 → 剩余量当天不再提交」。现在逐队列落
        # gate=split_children_lost / action=drop 决策事件（含剩余笔数与股数，
        # 供人工判断是否补单）。stop 之后不会再有 _drain_decisions，必须直接写库。
        if self._split_children:
            with self._book_lock:
                entries = list(self._split_children.values())
                dropped = sum(len(e.get("pending") or []) for e in entries)
                logger.info(
                    "stop: drop %d pending split child order(s) across %d queue(s) "
                    "(session %s)", dropped, len(entries), self.session_id,
                )
                for entry in entries:
                    pending = entry.get("pending") or []
                    remaining = sum(
                        int(getattr(c, "quantity", 0) or 0) for c in pending)
                    inflight = entry.get("inflight")
                    self._persist_decision_now(
                        "split_children_lost", "drop",
                        portfolio=entry.get("portfolio"),
                        order=inflight,
                        message=(
                            "停会话丢弃拆单队列：剩余 %d 笔子单（%d 股）未提交，不再补发；"
                            "在途子单由停止撤单/超时 expire 兜底"
                            % (len(pending), remaining)
                        ),
                        requested_qty=remaining,
                    )
                    # 告警外发（旁路）：拆单队列被丢弃（剩余量当天不再提交）
                    notify(
                        "warn", "拆单子单丢失（停会话）",
                        "停会话丢弃拆单队列：剩余 %d 笔子单（%d 股）未提交，"
                        "不再补发；在途子单由停止撤单/超时 expire 兜底"
                        % (len(pending), remaining),
                        gate="split_children_lost",
                        code=str(getattr(entry.get("portfolio"), "portfolio_id", "")),
                        trade_date=now_shanghai().date(),
                        fields={"会话": self.session_id,
                                "剩余笔数": len(pending), "剩余股数": remaining},
                    )
                # H2：把剩余子单持久化为「待补发」快照，供重启后一键补发
                self._persist_split_remainders_now(entries)
                self._split_children.clear()
        # A3 兜底：停止时若当日还没有组合资金日序列（14:30 前停过），补写一条
        # 快照；已有当日行（含 14:30 日终）则不动，避免用停止时点覆盖收盘口径。
        try:
            await asyncio.get_running_loop().run_in_executor(
                self._executor,
                functools.partial(
                    self.backfill_daily_portfolio_snapshot,
                    only_if_missing=True,
                ),
            )
        except RuntimeError:
            self.backfill_daily_portfolio_snapshot(only_if_missing=True)
        except Exception:  # noqa: BLE001 — 观测补写失败不得影响停会话
            logger.warning(
                "daily snapshot backfill on stop failed (session %s)",
                self.session_id, exc_info=True)
        # I-5：dispatcher.close 经同一主 executor 执行——在途 tick 持 get_tdx_lock
        # 跑完后 close 自然获得锁（同池 max_workers=1 串行排队），事件循环不被
        # TDX 退订对账阻塞（原先在事件循环线程同步 close，秒级冻结）。
        # RuntimeError = executor 已 shutdown（重复 stop）→ 同步兜底（close 幂等）。
        try:
            await asyncio.get_running_loop().run_in_executor(
                self._executor, self._dispatcher_close_safe
            )
        except RuntimeError:
            self._dispatcher_close_safe()
        # I-8：两池都 shutdown（wait=False：close 已在上方 await 完成，在途 tick
        # 是 loopback HTTP/本地计算，瞬间完成；任务已 cancel 不会再提交新 tick）。
        # 释放非 daemon worker 线程，防进程退出挂起。
        if self._executor is not None:
            self._executor.shutdown(wait=False)
        if self._deals_executor is not None:
            self._deals_executor.shutdown(wait=False)
        if self._signal_executor is not None:
            self._signal_executor.shutdown(wait=False)
        if self._tq_probe_executor is not None:
            self._tq_probe_executor.shutdown(wait=False)
        logger.info(
            "engine.stop done: session=%s %s（两循环已停止，快照/成交回填不再写入）",
            self.session_id, process_tag())

    async def _loop(self) -> None:
        """主循环：心跳 → 拉 bar → 日终 → sleep。桥离线则暂停下单、标状态，不抛异常。

        /deals 成交回报回填不在本循环（G5）：独立 _deals_loop 5s 节拍处理，
        免得成交秒级回报被 60s 拉 bar 节拍拖慢。

        审计 #3：同步阻塞 I/O（heartbeat/poll/_maybe_daily_*，全用同步 httpx.Client）
        整轮丢到单 worker 线程池执行（_tick_main），事件循环只负责调度 + sleep——
        不再被 60s 拉 bar / 桥超时阻塞，HTTP 请求与 SSE 流不再冻结。
        """
        while self._running:
            started = time.monotonic()
            try:
                await asyncio.get_running_loop().run_in_executor(
                    self._executor, self._tick_main
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                # _tick_main 内部已兜底各类异常并记日志；此处的 executor 层异常兜底防漏
                logger.exception("live loop executor error")
            # P2-8：按「轮次起点对齐」睡眠——旧实现每轮固定再睡满 poll_interval，
            # 实际节拍 = 轮次耗时 + 60s（真机 50-57s 拉行情 → 约 110s 一轮），
            # 1m bar 信号延迟被放大近一倍且行情一抖就顺延。现在补足剩余时间，
            # 让轮次起点稳定在 ~60s；轮次本身超时（>interval）时只留 1s 让出，
            # 下一轮立即开始（超时告警由 _record_tick_profile 记事件）。
            interval = max(0.0, float(self._poll_interval or 0))
            if interval <= 0:
                delay = 0.0
            else:
                delay = interval - (time.monotonic() - started)
                if delay < 0:
                    # 轮次已超时：生产节拍（≥10s）留 1s 让出；测试/极短节拍
                    # （0.01s 级）不额外减速，保持原「连续轮」语义
                    delay = min(1.0, interval) if interval >= 10 else 0.0
            await asyncio.sleep(delay)

    # ---------------- TQ 盘中 1m 主备探测（只留痕，不切换）----------------

    def _tq_probe_codes(self) -> List[str]:
        """探测样本：当前行情池（只读快照，不改池）。"""
        return list(getattr(self._bar_poller, "stock_codes", None) or [])

    def _tq_probe_once(self) -> None:
        """同步执行一轮探测（在独立单 worker 池里跑，TQ 阻塞不占事件循环）。"""
        probe = self._tq_probe
        if probe is None:
            return
        try:
            probe.tick()
        except Exception:  # noqa: BLE001 —— 探测失败绝不影响实盘主链路
            logger.debug("tq-1m-probe tick failed (session %s)", self.session_id, exc_info=True)

    async def _tq_probe_loop(self) -> None:
        """周期性探测 TQ 1m 最新时间戳并留痕；不切换数据源、不参与信号。"""
        # 首轮延后一个间隔：避开启动预热（1w/1mon 注入 + 全量拉取）的 TDX 锁竞争。
        while self._running:
            await asyncio.sleep(float(_TQ_PROBE_INTERVAL))
            if not self._running:
                break
            try:
                await asyncio.get_running_loop().run_in_executor(
                    self._tq_probe_executor, self._tq_probe_once
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("tq 1m probe loop error (session %s)", self.session_id)
            await asyncio.sleep(float(_TQ_PROBE_INTERVAL))

    # ---------------- 行情轮询窗口（收盘后停拉行情）----------------
    def _quote_window_open(self, now: datetime) -> bool:
        """now 是否落在轮询窗口内（交易日 + resume/pause 之间）。

        enabled=False（显式关窗）→ 永远 True（等价旧行为：全天轮询，非交易日也轮）。
        只判窗口，不含午休闸：断线补派（_plan_gap_recovery）沿用此口径，午休内
        也允许一次性补回上午缺口，避免把 11:30 那根误当「窗口外」重建基线。
        """
        window = self._quote_polling
        if not window.enabled:
            return True
        return self._calendar.is_trading_day(now.date()) and window.is_open(now)

    def _quote_poll_active(self, now: datetime) -> bool:
        """now 时刻是否允许行情轮询：窗口内 且 非午休。

        午休 11:30–13:00 交易所无新 bar（每轮 40 只 ETF 纯空转，2026-11-13 观测
        每分钟一轮），整段不拉。不丢 bar：BarPoller 把窗口内最新一根当「仍在形成」，
        11:30 那根本来就要等 13:00 出现新 bar 才判完成——13:00 恢复首轮 count=10
        的窗口一次取回，按完成 bar 派发（与暂停前的行为逐字一致）。
        09:31 首根、日线轮次、周期边界新鲜度闸均不受影响（都不在午休时段）。
        """
        if not self._quote_polling.enabled:
            return True
        if not self._quote_window_open(now):
            return False
        return not self._calendar.is_lunch_break(now)

    def _enter_quote_poll_pause(self, now: datetime) -> None:
        """进入轮询暂停：只在状态跳变时调用一次（不按 tick 刷屏）。"""
        if not self._calendar.is_trading_day(now.date()):
            reason = "非交易日"
            next_at = self._quote_polling.next_resume_at(
                now, self._calendar.is_trading_day)
        elif self._calendar.is_lunch_break(now):
            reason = "午休 11:30–13:00（交易所无新 bar）"
            next_at = self._calendar.lunch_end_at(now)
        else:
            reason = "已过收盘轮询截止 %s" % self._quote_polling.pause_time.strftime("%H:%M")
            next_at = self._quote_polling.next_resume_at(
                now, self._calendar.is_trading_day)
        self._quote_poll_pause_reason = reason
        next_text = next_at.strftime("%Y-%m-%d %H:%M") if next_at else "下一交易日"
        logger.info(
            "行情轮询已暂停（会话 %s）：%s，下次恢复 %s；账户快照/成交回填/收盘清扫照常",
            self.session_id,
            reason,
            next_text,
        )
        # 状态跳变同步发 risk 事件（SSE 可见）；调用方以 _quote_poll_paused 保证只发一次。
        self._emit("risk", {
            "rule": "quote_polling_paused",
            "session_id": self.session_id,
            "engine": self._engine_key,
            "reason": reason,
            "next_resume_at": next_at.strftime("%Y-%m-%d %H:%M") if next_at else None,
            "message": "行情轮询已暂停：%s，下次恢复 %s；快照/成交回填/收盘清扫照常"
                       % (reason, next_text),
        })

    def _leave_quote_poll_pause(self, now: datetime) -> None:
        """退出轮询暂停（恢复）：打边界守护 + 预热（仅补缺失缓存，不重拉历史）。"""
        if hasattr(self._bar_poller, "mark_resume_boundary"):
            # 无水位的新代码（暂停期扩池）只建基线；恢复当日之前的 bar 一律不触发
            self._bar_poller.mark_resume_boundary(now.date())
        started = time.perf_counter()
        try:
            self._preheat(only_missing=True)
        except Exception:  # noqa: BLE001
            logger.exception("恢复行情轮询预热失败（会话 %s）", self.session_id)
        elapsed = time.perf_counter() - started
        logger.info(
            "行情轮询已恢复（会话 %s，%s）：预热 %.1fs（仅补缺失缓存，不重拉历史）",
            self.session_id, now.strftime("%H:%M:%S"), elapsed,
        )
        is_lunch_resume = "午休" in (self._quote_poll_pause_reason or "")
        message = ("行情轮询已恢复：午休结束，已补取缺失行情"
                   if is_lunch_resume else
                   "行情轮询已恢复：进入 %s 窗口，已预热缺失行情"
                   % self._quote_polling.resume_time.strftime("%H:%M"))
        # 状态跳变同步发 risk 事件（SSE 可见）；调用方以 _quote_poll_paused 保证只发一次。
        self._emit("risk", {
            "rule": "quote_polling_resumed",
            "session_id": self.session_id,
            "engine": self._engine_key,
            "resumed_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "preheat_seconds": round(elapsed, 1),
            "message": message,
        })

    def _run_daily_schedule(self) -> None:
        """日终估值 / 15:05 日线级别轮次 / B 提前收盘价轮次（心跳门控之外）。

        P1（2026-11-09）：这三段只依赖本地快照、TQ 本地日线与 DB，不需要桥在线；
        原先挂在心跳成功之后，桥一离线（QMT/掘金桥断）当天就整段跳过，1d/1w/1mon
        信号与 daily_loss/熔断推进静默丢失一整天。现在照常执行，逐段兜异常：
        某段取数时桥刚断（BridgeUnavailableError）只跳过该段，不影响其余段与下轮。
        """
        for name, fn in (
            ("ex_dividend", lambda: self._maybe_load_ex_dividend_day(
                now_shanghai())),
            ("corporate_actions", lambda: self._maybe_apply_corporate_actions(
                now_shanghai())),
            ("daily_close", self._maybe_daily_close),
            ("daily_bars", self._maybe_daily_bars),
            ("daily_risk_final", self._maybe_daily_risk_final),
            ("advance_close", self._maybe_advance_daily_close),
        ):
            # stop 已同步置 _running=False/_stop_requested=True：剩余段不再执行，
            # 否则引擎主线程会让 engine.stop() 的收尾任务一直排队。
            if self._stop_requested or not self._running:
                logger.info(
                    "stop requested, skip remaining daily schedule from %s (session %s)",
                    name, self.session_id)
                break
            try:
                fn()
            except BridgeUnavailableError as e:
                self._mark_bridge_offline(now_shanghai())
                logger.warning("%s skipped: bridge unavailable: %s (session %s)",
                               name, e, self.session_id)
            except Exception:  # noqa: BLE001 — 单段失败不阻断其余段与下一轮
                logger.exception("%s error (session %s)", name, self.session_id)

    # ---------------- P2-6 桥离线缺口恢复 ----------------
    def _mark_bridge_offline(self, now: datetime, reason: Optional[str] = None) -> None:
        """置离线状态并只记录**首次**离线时点（缺口审计/补派起点）。

        2026-11-13：在线态 True→False 翻转时落一条 ``channel_offline`` 决策事件
        ——「退出后 1 分钟内重启」只要有一次心跳失败就留痕，不等 watchdog 阈值。

        2026-11-30：同时记 ``_bridge_last_fail_at`` / ``_bridge_last_error``，
        供 ``GET /sessions/{id}/bridge-status`` 展示最近失败原因（只读内存态，
        页面无需再发探针）。
        """
        was_online = self._bridge_online
        self._bridge_online = False
        self._bridge_last_fail_at = now
        self._bridge_last_error = reason or "heartbeat_failed"
        if self._offline_since is None:
            self._offline_since = now
        if was_online:
            self._record_channel_state(
                online=False, reason="heartbeat_failed", now=now)
            self._maybe_advise_failover(now)

    def _maybe_advise_failover(self, now: datetime) -> None:
        """B2：主通道心跳失败时逐日写一条建议切换备用通道的决策事件。

        不自动热切换 dispatcher（运行中切换必须 stop/start 重建引擎，避免
        在途委托/持仓状态错配）；事件只做提示，人工确认后经
        ``POST /sessions/{id}/failover`` 切换（运行中入待生效队列）。
        """
        if not self._failover_enabled or not self.backup_engine:
            return
        day = now.date()
        if self._failover_advised_day == day:
            return
        self._failover_advised_day = day
        message = (
            "主通道离线，建议切换备用通道 %s（会话 %s，%s）；"
            "切换需人工确认，运行中于下次启动生效"
            % (self.backup_engine, self.session_id,
               now.strftime("%Y-%m-%d %H:%M:%S")))
        factory = self._db_session_factory
        if factory is None:
            logger.warning("%s", message)
            return
        try:
            db = factory()
            try:
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate="channel_failover",
                    layer="live_gate",
                    action="manual_required",
                    param_name="backup_engine",
                    message=message[:200],
                ))
                db.commit()
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 提示链路失败不得影响交易
            logger.exception(
                "record failover advice failed (session %s)", self.session_id)

    def _mark_bridge_online(self, now: datetime) -> None:
        """置在线状态；仅 False→True 翻转时落一条 ``channel_recovered``。

        重复调用（已在线）不写库，避免每轮心跳都产生事件；但**新实例首个心跳**
        会反查库中残留的未闭环 ``channel_offline`` 补记恢复（2026-11-13：会话
        重启后 ``_bridge_online`` 初值即 True，id=1038 那条离线永远不闭环）。
        """
        if self._bridge_online:
            self._maybe_close_stale_offline(now)
            self._bridge_last_ok_at = now
            return
        seconds = 0.0
        if self._offline_since is not None:
            seconds = max((now - self._offline_since).total_seconds(), 0.0)
        self._bridge_online = True
        self._bridge_last_ok_at = now
        self._record_channel_state(
            online=True, reason="heartbeat_ok", now=now, seconds=seconds)

    def _maybe_close_stale_offline(self, now: datetime) -> None:
        """新实例在线确认时补齐上一条离线的恢复行（每实例只查一次）。

        判据 = 该会话该通道最新一条通道事件仍是 ``channel_offline``；写成功后最
        新一条即 ``channel_recovered``，重复心跳与后续重启都不会再补第二条。
        时长按离线行的 ``created_at``（SQLite UTC）到当前 UTC 计算。
        """
        if getattr(self, "_channel_recovery_checked", False):
            return
        factory = self._db_session_factory
        if factory is None:
            return
        self._channel_recovery_checked = True
        dispatcher = getattr(self, "_dispatcher", None)
        channel = str(getattr(dispatcher, "channel", "")
                      or getattr(self, "_engine_key", "") or "unknown")
        try:
            db = factory()
            try:
                last = (db.query(LiveDecisionEvent)
                        .filter(
                            LiveDecisionEvent.live_session_id == self.session_id,
                            LiveDecisionEvent.param_name
                            == ("channel:%s" % channel)[:40],
                            LiveDecisionEvent.gate.in_(
                                ("channel_offline", "channel_recovered")))
                        .order_by(LiveDecisionEvent.id.desc()).first())
                if last is None or last.gate != "channel_offline":
                    return
                seconds = 0.0
                if last.created_at is not None:
                    seconds = max(
                        (datetime.utcnow() - last.created_at).total_seconds(), 0.0)
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 观测链路失败不得影响交易
            logger.exception(
                "query stale channel_offline failed (session %s)", self.session_id)
            return
        self._record_channel_state(
            online=True, reason="heartbeat_ok_after_restart", now=now,
            seconds=seconds)

    def _record_channel_state(self, *, online: bool, reason: str,
                              now: datetime, seconds: float = 0.0) -> None:
        """通道在线态转场留痕（best-effort，复用 live_decision_events）。

        与 watchdog 的 ``channel_offline/channel_recovered`` 同 gate 口径，区别
        只在判据：这里是心跳转场（``heartbeat_failed``/``heartbeat_ok``），
        watchdog 是行情停摆/客户端消失/桥超时。失败只记日志，不影响下单记账。
        ``seconds`` 写进 ``actual_value`` 并在 message 标注，让「断了多久」可直接读。
        """
        factory = self._db_session_factory
        if factory is None:
            return
        dispatcher = getattr(self, "_dispatcher", None)
        channel = str(getattr(dispatcher, "channel", "")
                      or getattr(self, "_engine_key", "") or "unknown")
        span = "，已持续 %d 秒" % int(seconds) if seconds > 0 else ""
        text = ("通道恢复：%s（会话 %s，判据=%s，%s%s）" if online
                else "通道离线：%s（会话 %s，判据=%s，%s%s）")
        message = text % (channel, self.session_id, reason,
                          now.strftime("%Y-%m-%d %H:%M:%S"), span)
        logger.warning("%s", message)
        try:
            db = factory()
            try:
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate=("channel_recovered" if online else "channel_offline"),
                    layer="live_gate",
                    action=("recover" if online else "trigger"),
                    param_name=("channel:%s" % channel)[:40],
                    actual_value=float(seconds),
                    message=message[:200],
                ))
                db.commit()
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 观测链路失败不得影响交易
            logger.exception(
                "record channel state failed (session %s, online=%s)",
                self.session_id, online)

    def _plan_gap_recovery(self, now: datetime) -> Optional[dict]:
        """离线恢复时决定「补派 / 放弃 + 审计」的处置计划（P2-6）。

        - 行情源支持历史回补（QMT/掘金桥 /quote）且缺口在同一天、轮询窗口内 →
          ``action=replay``，按缺口墙钟分钟数放大 count（封顶 240 根）；
        - 快照合成源（tdx/ths/alert/goldminer）→ ``unrecoverable``：断线期的 bar
          客观不存在，只能记缺口起止 + 缺口根数，不能静默；
        - 跨日 / 已过轮询窗口 → ``skip``：不补派（跨日旧 bar 补派 = 用昨日价格
          驱动今日下单），同样记审计事件。
        """
        gap_start = self._bar_poller.last_completed_stime or self._offline_since
        if gap_start is None:
            return None
        # P1-2：gap_end 取「最近一根已闭合分钟」（now 所在分钟正在形成，不能算进去，
        # 否则审计每轮必缺 1 根 → action 恒 partial）。
        plan = {"gap_start": gap_start,
                "gap_end": (now - timedelta(seconds=1)).replace(
                    second=0, microsecond=0),
                # 桥源上午有 11:30 根；TDX 原生 .lc1 与快照源止于 11:29
                # （见 _expected_minute_labels 的 has_1130_bar）
                "has_1130_bar": bool(getattr(self._bar_poller,
                                              "supports_backfill", False))}
        if not getattr(self._bar_poller, "supports_backfill", False):
            plan.update(action="unrecoverable", reason="snapshot_source")
            return plan
        if gap_start.date() != now.date():
            plan.update(action="skip", reason="cross_day")
            return plan
        if not self._quote_window_open(now):
            plan.update(action="skip", reason="quote_window_closed")
            return plan
        span_min = max(1, int((now - gap_start).total_seconds() // 60))
        count = min(_GAP_BACKFILL_MAX_BARS, max(_GAP_BACKFILL_MIN_BARS, span_min + 5))
        plan.update(action="replay", reason="bridge_recovered", count=count)
        return plan

    def _recover_after_offline(self, now: datetime) -> None:
        """离线→在线转场：按处置计划补派或重建基线，并落缺口审计（P2-6）。"""
        plan = self._plan_gap_recovery(now)
        if plan is not None and plan.get("count"):
            self._pending_backfill_count = int(plan["count"])
            self._gap_recovery_plan = plan
            # P1-3：新缺口计划 = 新的补派周期，失败告警可再落一条
            self._backfill_retry_reported = False
            logger.info(
                "[bar-gap] bridge back online: backfill %d bars (%s → %s) (session %s)",
                plan["count"], plan["gap_start"], now, self.session_id,
            )
        else:
            # 不可补派：沿用旧行为重建基线（离线期 bar 不触发），但必须留痕
            self._bar_poller.reset_baseline()
            if plan is not None:
                expected = _expected_minute_labels(
                    plan["gap_start"], plan["gap_end"],
                    has_1130_bar=plan.get("has_1130_bar", True))
                self._emit_gap_event(
                    plan, plan.get("action", "unrecoverable"),
                    expected=len(expected), replayed=0,
                    missing=expected)
        # 预热缓存 last_stime 已过期，增量拉 10 根可能接不上（断档超 10 根）：
        # 清空后下次 _get_bars_with_increment 走"缓存未命中"全量拉重建。
        self._preheat_cache.clear()
        # 快照合成器同步重置：丢弃断线期 forming 态与差分基线
        if self._snapshot_synth is not None:
            self._snapshot_synth.reset()
        # 桥恢复 → 清退避，下一轮即可再试放行探测
        self._bridge_probe_next_at = None
        self._offline_since = None

    def _audit_gap_recovery(self, now: datetime,
                            triggered: List[BarEvent]) -> None:
        """补派后记录实际覆盖情况：完整 / 部分（桥 count 上限截断）（P2-6）。"""
        plan = self._gap_recovery_plan
        self._gap_recovery_plan = None
        # P1-3：本轮补派已落地（审计已写），失败告警标志复位
        self._backfill_retry_reported = False
        if not plan:
            return
        expected = _expected_minute_labels(
            plan["gap_start"], plan["gap_end"],
            has_1130_bar=plan.get("has_1130_bar", True))
        replayed_times = {b.bar_time for b in triggered}
        missing = [t for t in expected if t not in replayed_times]
        replayed = len(expected) - len(missing)
        self._emit_gap_event(
            plan, "replay" if not missing else "partial",
            expected=len(expected), replayed=replayed, missing=missing)

    def _emit_gap_event(self, plan: dict, action: str, *, expected: int,
                        replayed: int, missing: List[datetime]) -> None:
        """缺口审计事件（gate=bar_gap）：起止时间、缺口/补派根数、缺口首末。

        只写日志与 SSE 风险事件，不参与任何交易判断、不改账本。
        """
        gap_start = plan.get("gap_start")
        gap_end = plan.get("gap_end")
        reason = plan.get("reason") or ""
        payload = {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "bar_gap",
            "action": action,
            "rule": reason or action,
            "gap_start": gap_start.isoformat() if gap_start else None,
            "gap_end": gap_end.isoformat() if gap_end else None,
            "gap_bars": expected,
            "replayed_bars": replayed,
            "missing_bars": len(missing),
        }
        if missing:
            payload["missing_first"] = missing[0].isoformat()
            payload["missing_last"] = missing[-1].isoformat()
        text = (
            "行情缺口处置 action=%s reason=%s 起=%s 止=%s 应有 %d 根 补派 %d 根 缺 %d 根"
            % (action, reason or "-",
               gap_start.strftime("%Y-%m-%d %H:%M:%S") if gap_start else "-",
               gap_end.strftime("%Y-%m-%d %H:%M:%S") if gap_end else "-",
               expected, replayed, len(missing))
        )
        payload["message"] = text
        # F3：把「补派后仍缺」的分钟进入当日清单（日终统一输出缺失段）。
        self._record_missing_minutes(missing)
        if action == "replay":
            logger.info("[bar-gap] %s (session %s)", text, self.session_id)
        else:
            logger.warning("[bar-gap] %s (session %s)", text, self.session_id)
        self._emit("risk", payload)

    def _record_tick_profile(self, now: datetime, prof: Dict[str, int],
                             t_round: float) -> None:
        """记录本轮分段耗时（P2-8 观测）；轮次贴近/超过轮询间隔时告警 + 风险事件。

        - ``self._last_tick_profile`` 供测试/排查读取（最近一轮各段 ms）；
        - 阈值 = 轮询间隔的 85%（60s 间隔 → 51s），命中后每 5 分钟最多告警一次，
          避免每轮刷屏；``gate=loop_saturation`` 让工作台能看到「主循环饱和」。
        本方法只观测，不改变任何交易决策。
        """
        total = int((time.monotonic() - t_round) * 1000)
        prof["total"] = total
        self._last_tick_profile = prof
        self._tick_profile_total_ms = total
        interval = max(1.0, float(self._poll_interval or 0))
        if total < interval * 1000 * 0.85:
            return
        if (self._tick_saturation_warned_at is not None
                and (now - self._tick_saturation_warned_at).total_seconds() < 300):
            return
        self._tick_saturation_warned_at = now
        top = sorted(((k, v) for k, v in prof.items() if k != "total"),
                     key=lambda kv: kv[1], reverse=True)[:3]
        detail = ", ".join("%s=%dms" % (k, v) for k, v in top)
        logger.warning(
            "[tick-slow] round %dms ≥85%% of %ss interval (%s) (session %s)",
            total, self._poll_interval, detail or "-", self.session_id)
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "loop_saturation",
            "action": "notice",
            "rule": "tick_too_slow",
            "round_ms": total,
            "interval_s": self._poll_interval,
            "top_segments": detail,
            "message": "主循环单轮耗时 %dms 已贴近轮询间隔 %ss（%s）"
                       % (total, self._poll_interval, detail or "-"),
        })

    @staticmethod
    def _global_sell_scope() -> str:
        """全局默认卖出范围（缺键/非法回退 platform_only，即默认不代卖存量仓）。"""
        try:
            tq = load_config().get("tq_trade") or {}
            raw = str((tq.get("live_sell_scope")
                       if isinstance(tq, dict) else "") or "").strip()
        except Exception:  # noqa: BLE001 — 配置读取失败按默认关闭
            raw = ""
        return raw if raw in ("full", "platform_only") else "platform_only"

    def apply_sell_scope(self, value: str) -> None:
        """把卖出范围同步到各 Portfolio（供即时切换与每轮 tick 刷新共用）。

        只影响后续新卖单的收窄口径；不撤已提交未成交委托、不改风控阈值。
        """
        value = str(value or "").strip()
        if value not in ("full", "platform_only"):
            return
        # 注入「风控触发但未代卖」的显式告警回调（每轮 tick 都会走到这里，
        # 值不变时也要确保已注入；回测 Portfolio 无此回调，不会误发）。
        skip_notify = getattr(self, "_notify_sell_scope_skip", None)
        if skip_notify is not None:
            for port in getattr(self.ctx, "portfolios", None) or []:
                port.scope_skip_notify = skip_notify
        old = getattr(self, "_sell_scope", "platform_only")
        if value == old:
            return
        self._sell_scope = value
        for port in getattr(self.ctx, "portfolios", None) or []:
            port.sell_scope = value
        if value != "full":
            # 退出代卖范围 → 取消未执行的首笔对账武装
            self._sell_scope_first_check = None
        logger.warning(
            "实盘会话卖出范围生效 #%s: %s → %s（%s；已提交未成交委托不撤销）",
            self.session_id, old, value, process_tag())

    def _notify_sell_scope_skip(self, sig, pos, bar, requested_qty: int,
                                price, amplitude) -> None:
        """风控已触发但未代卖：按 (会话, 代码, 交易日) 每日首条 warn 外发告警。

        会话级去重在这里做（同代码多组合/多策略只发一条）；这里只组装可读文案
        （代码、方向、触发价/幅度、整仓与请求数量），事件本身由 Portfolio 落
        ``gate=sell_scope`` 供关键事件检索与健康总览计数。
        """
        try:
            from core.services.notify_service import notify
            trade_date_obj = (bar.bar_time.date()
                              if getattr(bar, "bar_time", None) else None)
            if trade_date_obj is not None:
                if not hasattr(self, "_scope_skip_notified"):
                    self._scope_skip_notified = set()
                nkey = (str(sig.stock_code), trade_date_obj)
                if nkey in self._scope_skip_notified:
                    return
                self._scope_skip_notified.add(nkey)
            rule = str(getattr(getattr(sig, "signal_type", None), "value", "")
                       or getattr(sig, "signal_type", "") or "—")
            trade_date = (trade_date_obj.isoformat()
                          if trade_date_obj is not None else "")
            price_text = "%.3f" % price if price is not None else "—"
            amp_text = "%+.2f%%" % amplitude if amplitude is not None else "—"
            avg_cost = float(getattr(pos, "avg_cost", 0) or 0)
            quantity = int(getattr(pos, "quantity", 0) or 0)
            notify(
                "warn", "风控触发但未代卖",
                "风控已触发但未代卖：%s %s，触发价 %s，整仓成本 %.3f，"
                "触发幅度 %s，整仓 %d 股，请求卖出 %d 股"
                "（live_sell_scope=platform_only、平台仓 0 且该标的未授权代卖，"
                "未生成卖单；可在实盘工作台持仓表开启「代卖授权」）"
                % (sig.stock_code, rule, price_text, avg_cost, amp_text,
                   quantity, int(requested_qty)),
                gate="sell_scope", code=str(sig.stock_code),
                trade_date=trade_date,
                fields={
                    "代码": str(sig.stock_code),
                    "方向": "卖出",
                    "规则": rule,
                    "触发价": price_text,
                    "触发幅度": amp_text,
                    "请求数量": str(int(requested_qty)),
                    "整仓数量": str(quantity),
                },
            )
        except Exception:  # noqa: BLE001 — 告警失败不影响风控/交易
            logger.warning("sell_scope 跳过告警发送失败", exc_info=True)

    def _refresh_sell_scope(self) -> None:
        """每轮 tick 重读 ``live_sessions.sell_scope``（运行中可切，下一轮生效）。

        DB 读失败/列缺失时保持当前值（fail-safe：不因读取失败而扩大代卖范围）。
        """
        if self._db_session_factory is None:
            return
        try:
            db = self._db_session_factory()
            try:
                row = db.query(LiveSession).filter(
                    LiveSession.id == self.session_id).first()
                raw = (str(getattr(row, "sell_scope", None) or "").strip()
                       if row is not None else "")
                value = (raw if raw in ("full", "platform_only")
                         else self._global_sell_scope())
                old_scope = getattr(self, "_sell_scope", "platform_only")
                self.apply_sell_scope(value)
                # 由 platform_only → full 且尚未武装：开启后首笔成交对账
                if (value == "full" and old_scope != "full"
                        and self._sell_scope_first_check is None):
                    self.arm_sell_scope_first_check(db)
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 读取失败保持当前档位
            logger.warning("refresh sell_scope failed (session %s)",
                           self.session_id, exc_info=True)
            return

    def _refresh_sell_scope_authorized(self) -> None:
        """每轮 tick 重读 ``live_position_scope`` 启用集合（按标的授权代卖）。

        默认无记录 = 空集合 = 维持 ``platform_only`` 原逻辑（纯外部仓不下单并记
        skip）。读库失败保持上一轮集合：既不会凭空扩大代卖范围，也不会因一次
        抖动把已授权的票退回「只卖平台仓」。
        """
        if self._db_session_factory is None:
            return
        try:
            db = self._db_session_factory()
            try:
                rows = (db.query(LivePositionScope.code)
                        .filter(LivePositionScope.session_id == self.session_id,
                                LivePositionScope.enabled.is_(True)).all())
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 读失败沿用上一轮集合
            logger.warning("refresh sell_scope authorized failed (session %s)",
                           self.session_id, exc_info=True)
            return
        codes = {str(row[0]) for row in rows if row and row[0]}
        self._authorized_sell_codes = codes
        for port in getattr(self.ctx, "portfolios", None) or []:
            port.sell_scope_authorized = codes

    def _refresh_pool_codes(self) -> None:
        """每轮 tick 比对股票池成分指纹，变了热更新内存池（pool_change_v1）。

        感知层与变更源解耦：写入层（通达信同步/指数调样/选股发布）只要把
        ``stock_pools.member_digest`` 升级，本方法下一轮即发现。只做只读比对，
        digest 未变零操作；变了才重查成分并更新三处：
          1. ``_pool_codes_by_portfolio``（行情订阅/池外仓判定口径；PIT 组合
             保留历史成员并集，与启动口径一致）；
          2. 每个策略 ctx 的 ``stock_pool``（信号归属：买入必须池内）；
          3. PIT 组合的 ``port.pool_timeline``（从 memberships 重建，避免
             新调入票被旧区间继续拦截）；
          4. ``bar_poller.add_codes``（新调入票补进轮询范围，否则无 bar 可用）。
        安全边界：只动 stock_pool 集合，绝不碰持仓——剔除票停止新开仓，但
        已持有的卖出/风控不受影响（与 _signal_to_order 的卖出侧语义一致）。
        读库失败保持上一轮快照（fail-safe，不因抖动清空池）。
        """
        if self._db_session_factory is None:
            return
        try:
            db = self._db_session_factory()
            try:
                # 池 → 成分：每轮重读会话绑定。运行中换池（选股挂接改写组合
                # stock_pool_id、或组合页改池）不需要重启会话——与
                # _refresh_sell_scope 同口径，下一轮 tick 自动生效。
                # 库里没有关联组合时保留注入/上一轮映射（测试注入与退化态）。
                from core.models import LiveSessionPortfolio, PortfolioStrategy, Strategy
                links = (db.query(LiveSessionPortfolio)
                         .filter(LiveSessionPortfolio.session_id == self.session_id)
                         .all())
                if links:
                    port_pool_ids, strategy_pool_ids = {}, {}
                    for link in links:
                        ps = db.query(PortfolioStrategy).filter_by(
                            id=link.portfolio_strategy_id).first()
                        if ps is None:
                            continue
                        from core.services.portfolio_pool_service import portfolio_pool_ids
                        pids = portfolio_pool_ids(db, ps)
                        # 单池保留旧缓存形状（int），多池才用 list，兼容既有
                        # 只读断言与热更新路径。
                        port_pool_ids[ps.id] = (
                            pids[0] if len(pids) == 1 else pids)
                        for st in db.query(Strategy).filter_by(
                                portfolio_id=ps.id).all():
                            # 无策略级池 → 取组合池并集（与装配期 assemble_portfolio
                            # 一致）；此前取 pids[0] 导致多池组合漏掉其余池。
                            if st.stock_pool_id is not None:
                                sid = int(st.stock_pool_id)
                            elif len(pids) > 1:
                                sid = list(pids)
                            else:
                                sid = pids[0] if pids else None
                            if sid is not None:
                                strategy_pool_ids[st.id] = sid
                    self._port_pool_ids = port_pool_ids
                    self._strategy_pool_ids = strategy_pool_ids
                port_pool_ids = getattr(self, "_port_pool_ids", None) or {}
                strategy_pool_ids = getattr(self, "_strategy_pool_ids", None) or {}

                # 缓存值既可能是列表（多池）也可能是单 int（旧路径/测试注入）。
                def _expand_pool_ids(value):
                    if value is None:
                        return ()
                    if isinstance(value, (list, tuple, set)):
                        return value
                    return (value,)

                all_pool_ids = (
                    set(pid for group in port_pool_ids.values()
                        for pid in _expand_pool_ids(group))
                    | set(pid for group in strategy_pool_ids.values()
                          for pid in _expand_pool_ids(group)))
                if not all_pool_ids:
                    return
                from core.models import StockPool, StockPoolStock
                from core.services.pool_change_service import compute_digest
                # 以 DB 当前成分为准算 digest，与内存快照比对
                rows = (db.query(StockPoolStock.pool_id, StockPoolStock.stock_code)
                        .filter(StockPoolStock.pool_id.in_(all_pool_ids))
                        .order_by(StockPoolStock.pool_id, StockPoolStock.stock_code).all())
                codes_by_pool: Dict[int, set] = {pid: set() for pid in all_pool_ids}
                for pid, code in rows:
                    if pid in codes_by_pool and code:
                        codes_by_pool[pid].add(code)
                digests = {pid: compute_digest(sorted(codes_by_pool[pid]))
                           for pid in all_pool_ids}
                snapshot = getattr(self, "_pool_digest_snapshot", None)
                if snapshot is None:
                    # 首轮只建立基线，不把「启动时的正常成分」误判成变更
                    self._pool_digest_snapshot = dict(digests)
                    return
                changed_pools = {pid for pid, d in digests.items()
                                 if pid in snapshot and snapshot[pid] != d}
                # 运行中换池：新绑定的池还没有基线，必须按「变更」处理，否则
                # 内存池/时间线/订阅会一直停在旧池上（改池不生效，只能重启）。
                changed_pools |= {pid for pid in all_pool_ids if pid not in snapshot}
                if not changed_pools:
                    return  # digest 未变：零操作、零写入

                # 变了：更新组合级内存池与策略 ctx.stock_pool
                touched_codes: set = set()
                self._pool_codes_by_portfolio = getattr(
                    self, "_pool_codes_by_portfolio", {}) or {}
                # PIT 组合启动时用「当前成分 ∪ 历史时点成员」做外部持仓归属与
                # 池外仓判定；热更新必须保持同一口径，否则被调出的历史持仓会
                # 突然被误判为池外。历史成员只进归属/订阅集合，绝不进
                # ctx.stock_pool —— 信号闸门仍只允许当前成分买入。
                from core.models import StockPoolMembership
                pit_codes_by_pool: Dict[int, set] = {}
                pit_ports: list = []
                for port in getattr(self.ctx, "portfolios", None) or []:
                    if not getattr(port, "pool_pit_enabled", False):
                        continue
                    pid = getattr(port, "portfolio_id", None)
                    own_pool_ids = set(_expand_pool_ids(port_pool_ids.get(pid)))
                    for ctx in getattr(port, "strategies", None) or []:
                        for _pid_ in _expand_pool_ids(
                                strategy_pool_ids.get(ctx.strategy_id)):
                            own_pool_ids.add(_pid_)
                    for _pid_ in own_pool_ids:
                        pit_codes_by_pool.setdefault(_pid_, set())
                    if own_pool_ids & changed_pools:
                        pit_ports.append((port, own_pool_ids))
                if pit_codes_by_pool:
                    for _pid_, _code in (
                        db.query(StockPoolMembership.pool_id,
                                 StockPoolMembership.stock_code)
                        .filter(StockPoolMembership.pool_id.in_(pit_codes_by_pool))
                        .distinct().all()
                    ):
                        if _pid_ in pit_codes_by_pool and _code:
                            pit_codes_by_pool[_pid_].add(_code)

                removed_held: Dict[int, List[str]] = {}
                for port in getattr(self.ctx, "portfolios", None) or []:
                    pid = getattr(port, "portfolio_id", None)
                    pool_ids = set(_expand_pool_ids(port_pool_ids.get(pid)))
                    if pool_ids:
                        prev = set(self._pool_codes_by_portfolio.get(pid) or ())
                        current: set = set()
                        for _pid_ in pool_ids:
                            current |= codes_by_pool.get(_pid_, set())
                            if getattr(port, "pool_pit_enabled", False):
                                current |= pit_codes_by_pool.get(_pid_, set())
                        # 本次被调出（且已不在历史成员并集内）的代码：若仍有持仓，
                        # 只发提醒、绝不代卖——退出交给既有卖出与风控（risk_only）。
                        gone = prev - current
                        if gone:
                            for ctx in getattr(port, "strategies", None) or []:
                                held = sorted(
                                    code for code, pos in (ctx.positions or {}).items()
                                    if int(getattr(pos, "quantity", 0) or 0) > 0
                                    and code in gone)
                                if held:
                                    removed_held.setdefault(pid, []).extend(held)
                        self._pool_codes_by_portfolio[pid] = current
                        touched_codes |= current
                    for ctx in getattr(port, "strategies", None) or []:
                        # 与装配期同口径：有策略级池只用该池，否则用组合池并集
                        ctx_pool_ids = _expand_pool_ids(
                            strategy_pool_ids.get(ctx.strategy_id))
                        if ctx_pool_ids:
                            ctx_codes: set = set()
                            for _pid_ in ctx_pool_ids:
                                ctx_codes |= codes_by_pool.get(_pid_, set())
                            if ctx_codes:
                                ctx.stock_pool = ctx_codes
                                touched_codes |= ctx_codes

                # PIT 时间线热重建：只换区间索引，不改持仓；新调入票从 memberships
                # 的新区间起可被 Portfolio 的 PIT 闸放行，不再被旧区间拦住。
                # 构建失败沿用上一轮 timeline（fail-safe，与启动取数失败一致）。
                if pit_ports:
                    from core.engine.pool_timeline import (
                        build_pool_timeline as build_timeline_from_rows)
                    for port, own_pool_ids in pit_ports:
                        try:
                            rows = (
                                db.query(StockPoolMembership)
                                .filter(StockPoolMembership.pool_id.in_(own_pool_ids))
                                .order_by(StockPoolMembership.stock_code,
                                          StockPoolMembership.effective_from).all())
                            # 与启动/回测同源（2026-12-22）：成员区间 + 序列池
                            # （selection_pool_intervals）一并构建，否则热更新后
                            # 时间线丢掉指数/快照池区间，PIT 闸门静默放行/误拦。
                            from core.services.selection_pool_service import (
                                pit_interval_rows)
                            rows = list(rows) + list(
                                pit_interval_rows(db, sorted(own_pool_ids)))
                            timeline = build_timeline_from_rows(rows)
                            if len(timeline):
                                port.pool_timeline = timeline
                        except Exception:  # noqa: BLE001 — 重建失败不影响本轮信号
                            logger.warning(
                                "refresh pool_timeline failed (session %s, portfolio %s)",
                                self.session_id, getattr(port, "portfolio_id", None),
                                exc_info=True)

                # 新调入票补进行情轮询范围（不缩容：旧票可能仍有持仓需 bar 风控）
                poller = getattr(self, "_bar_poller", None)
                if poller is not None and hasattr(poller, "add_codes") and touched_codes:
                    try:
                        poller.add_codes(sorted(touched_codes))
                    except Exception:  # noqa: BLE001 — 订阅扩展失败不影响池判定
                        logger.warning("pool refresh add_codes failed", exc_info=True)
                        # 不推进 digest：下一轮重新执行本轮热更新并重试订阅。
                        # 否则内存池已换、行情轮询却没新票，且永远不会再补订阅。
                        return

                # 快照推进 + 变更事件（SSE 通知，观测链路不阻断交易；
                # added/removed 明细由 pool_change_logs 提供，前端可查）
                self._pool_digest_snapshot.update(digests)
                self._emit("risk", {
                    "rule": "pool_change",
                    "layer": "signal_gate",
                    "action": "trigger",
                    "message": "股票池成分已更新，下一轮信号按新成分判定"
                               "（新增可买、剔除只拦新开仓，持仓卖出不受影响）",
                    "param_name": "pool_ids",
                    "param_value": len(changed_pools),
                })
                if removed_held:
                    # 被调出但仍持有：只提醒，不代卖（risk_only，退出交给风控/公式卖出）
                    detail = "；".join(
                        "组合%s：%s" % (pid, "、".join(codes[:8]))
                        for pid, codes in removed_held.items())
                    total = sum(len(v) for v in removed_held.values())
                    logger.warning("成分调出但仍持有 %d 只（session %s）：%s",
                                   total, self.session_id, detail)
                    self._emit("risk", {
                        "rule": "pool_exit_holding",
                        "layer": "signal_gate",
                        "action": "notice",
                        "message": "成分已调出但仍持有 %d 只（%s）：此后禁止加仓，"
                                   "卖出/风控照旧执行，平台不强平" % (total, detail),
                        "param_name": "pool_exit_holding",
                        "param_value": total,
                    })
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 读库失败保持上一轮内存池
            logger.warning("refresh pool codes failed (session %s)",
                           self.session_id, exc_info=True)
            return

    def arm_sell_scope_first_check(self, db: Optional[Session] = None) -> None:
        """开启 full 后武装「首笔存量/外部仓成交」前后对账（一次性，内存态）。

        基线 = 切换瞬间的虚拟现金 / 逐只数量 / 柜台快照 / 成交 id 水位；
        等第一笔涉及存量/外部仓的成交落库、且柜台快照更新后，由
        ``_maybe_sell_scope_first_check`` 比对增量，确认现金与持仓未变形。
        武装失败只告警，不影响开关本身生效。
        """
        own = None
        try:
            if db is None:
                if self._db_session_factory is None:
                    return
                own = self._db_session_factory()
                db = own
            trade_cursor = (db.query(func.max(LiveTrade.id))
                            .filter(LiveTrade.live_session_id == self.session_id)
                            .scalar() or 0)
            snap = (db.query(LiveAccountSnapshot)
                    .filter(LiveAccountSnapshot.live_session_id == self.session_id)
                    .order_by(LiveAccountSnapshot.captured_at.desc(),
                              LiveAccountSnapshot.id.desc())
                    .first())
            external: Set[str] = set()
            virtual: Dict[str, int] = {}
            for port in self.ctx.portfolios:
                for strat in (getattr(port, "strategies", None) or []):
                    for code, pos in (getattr(strat, "positions", None) or {}).items():
                        qty = int(getattr(pos, "quantity", 0) or 0)
                        if qty <= 0:
                            continue
                        virtual[code] = virtual.get(code, 0) + qty
                        try:
                            plat = int(getattr(pos, "platform_quantity", 0) or 0)
                        except (TypeError, ValueError):
                            plat = 0
                        if qty > plat:
                            external.add(code)
            counter: Dict[str, int] = {}
            counter_cash = None
            snap_id = 0
            if snap is not None:
                snap_id = int(snap.id or 0)
                if snap.available_cash is not None:
                    counter_cash = Decimal(str(snap.available_cash))
                for row in (snap.positions or []):
                    code = str(getattr(row, "stock_code", "") or "")
                    if not code:
                        continue
                    try:
                        vol = int(getattr(row, "quantity", 0) or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if vol:
                        counter[code] = counter.get(code, 0) + vol
            cash = sum((Decimal(str(p.account.cash or 0))
                        for p in self.ctx.portfolios), Decimal("0"))
            self._sell_scope_first_check = {
                "armed_at": now_shanghai().strftime("%Y-%m-%d %H:%M:%S"),
                "trade_cursor": int(trade_cursor or 0),
                "snapshot_id": snap_id,
                "cash": cash,
                "counter_cash": counter_cash,
                "virtual": virtual,
                "counter": counter,
                "external_codes": external,
            }
            logger.warning(
                "卖出范围首笔对账已武装 #%s：外部/存量代码 %d 只（%s），"
                "成交水位 %s，虚拟现金 %s，柜台现金 %s",
                self.session_id, len(external),
                ",".join(sorted(external)) or "-",
                trade_cursor, cash, counter_cash)
        except Exception:  # noqa: BLE001 — 武装失败不影响开关
            logger.warning("arm sell_scope first check failed (session %s)",
                           self.session_id, exc_info=True)
        finally:
            if own is not None:
                own.close()

    def _maybe_sell_scope_first_check(self) -> None:
        """首笔涉及存量/外部仓成交后，比对切换前后的现金与逐只持仓增量。

        只在 ``arm_sell_scope_first_check`` 武装后执行一次：等到（a）有新的
        该代码成交、（b）柜台快照比基线更新，才做前后差额比对；缺口超容差
        记 alert 决策事件（不改账、不撤单）。无新成交则保持武装等待。
        """
        check = getattr(self, "_sell_scope_first_check", None)
        if not check or self._db_session_factory is None:
            return
        db = None
        try:
            db = self._db_session_factory()
            hits = [
                t for t in db.query(LiveTrade).filter(
                    LiveTrade.live_session_id == self.session_id,
                    LiveTrade.id > check["trade_cursor"],
                ).all()
                if str(t.stock_code) in check["external_codes"]
            ]
            if not hits:
                return
            snap = (db.query(LiveAccountSnapshot)
                    .filter(LiveAccountSnapshot.live_session_id == self.session_id)
                    .order_by(LiveAccountSnapshot.captured_at.desc(),
                              LiveAccountSnapshot.id.desc())
                    .first())
            if snap is None or int(snap.id or 0) <= check["snapshot_id"]:
                return  # 等下一张柜台快照，避免用旧快照误判
            virtual_after: Dict[str, int] = {}
            for port in self.ctx.portfolios:
                for strat in (getattr(port, "strategies", None) or []):
                    for code, pos in (getattr(strat, "positions", None) or {}).items():
                        qty = int(getattr(pos, "quantity", 0) or 0)
                        if qty > 0:
                            virtual_after[code] = virtual_after.get(code, 0) + qty
            counter_after: Dict[str, int] = {}
            counter_cash_after = (Decimal(str(snap.available_cash))
                                  if snap.available_cash is not None else None)
            for row in (snap.positions or []):
                code = str(getattr(row, "stock_code", "") or "")
                if not code:
                    continue
                try:
                    vol = int(getattr(row, "quantity", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if vol:
                    counter_after[code] = counter_after.get(code, 0) + vol
            cash_after = sum((Decimal(str(p.account.cash or 0))
                              for p in self.ctx.portfolios), Decimal("0"))
            inflight = {
                row[0] for row in db.query(LiveOrder.stock_code).filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.status.in_(["submitted", "partial"]),
                ).all()
            }
            findings: List[str] = []
            codes = set(check["virtual"]) | set(check["counter"])
            for code in sorted(codes):
                before_v = int(check["virtual"].get(code, 0))
                after_v = int(virtual_after.get(code, 0))
                before_c = int(check["counter"].get(code, 0))
                after_c = int(counter_after.get(code, 0))
                if (after_v - before_v) != (after_c - before_c):
                    findings.append(
                        "%s 增量不一致：虚拟 %+d 股 / 柜台 %+d 股" % (
                            code, after_v - before_v, after_c - before_c))
                elif code not in inflight and after_v != after_c:
                    findings.append(
                        "%s 存量未对齐：虚拟 %d 股 / 柜台 %d 股" % (
                            code, after_v, after_c))
            cash_finding = None
            if check["counter_cash"] is None or counter_cash_after is None:
                cash_finding = "柜台现金缺失，无法校验现金增量"
            else:
                delta_v = cash_after - Decimal(str(check["cash"]))
                delta_c = counter_cash_after - Decimal(str(check["counter_cash"]))
                cash_tol = max(Decimal("1.00"),
                               abs(delta_c) * Decimal("0.001"))
                if abs(delta_v - delta_c) > cash_tol:
                    cash_finding = (
                        "现金增量不一致：虚拟 %s / 柜台 %s（容差 %s）" % (
                            delta_v, delta_c, cash_tol))
            ok = not findings and not cash_finding
            payload = {
                "session_id": self.session_id,
                "engine": self._engine_key,
                "gate": "sell_scope",
                "rule": "first_trade_check",
                "action": "notice" if ok else "alert",
                "message": (
                    "开启存量仓代卖后首笔成交对账通过：现金与持仓增量一致"
                    if ok else
                    "开启存量仓代卖后首笔成交对账异常（账本可能变形，"
                    "已保留原委托、未做任何改账）："
                    + "；".join(([cash_finding] if cash_finding else []) + findings)),
                "armed_at": check["armed_at"],
                "trades": [
                    {"id": getattr(t, "id", None),
                     "code": getattr(t, "stock_code", None)}
                    for t in hits
                ],
                "cash_before": str(check["cash"]),
                "cash_after": str(cash_after),
                "counter_cash_before": (
                    str(check["counter_cash"])
                    if check["counter_cash"] is not None else None),
                "counter_cash_after": (
                    str(counter_cash_after)
                    if counter_cash_after is not None else None),
                "findings": findings + ([cash_finding] if cash_finding else []),
                "snapshot_at": snap.captured_at.strftime("%Y-%m-%d %H:%M:%S")
                               if snap.captured_at else None,
            }
            self._emit_risk_safe(payload, persist=True)
            if ok:
                logger.warning(
                    "卖出范围首笔成交对账通过 #%s：虚拟现金 %s→%s，"
                    "柜台现金 %s→%s（成交 %s）",
                    self.session_id, check["cash"], cash_after,
                    check["counter_cash"], counter_cash_after,
                    ",".join(str(getattr(t, "id", "")) for t in hits))
            else:
                logger.warning(
                    "卖出范围首笔成交对账异常 #%s：%s（已保留原委托、未改账）",
                    self.session_id,
                    "；".join(([cash_finding] if cash_finding else []) + findings))
            self._sell_scope_first_check = None
        except Exception:  # noqa: BLE001 — 校验失败只告警，不阻断交易
            logger.warning("sell_scope first trade check failed (session %s)",
                           self.session_id, exc_info=True)
        finally:
            if db is not None:
                db.close()

    def _tick_main(self) -> None:
        """_loop 单轮同步体（在 worker 线程执行）：心跳 → poll → 日终。

        异常在此捕获（非 CancelledError）——与原 _loop 行为一致：记日志不外抛，
        下一轮继续。BridgeUnavailableError → 置离线，本轮跳过。
        """
        now = now_shanghai()
        self._last_tick_at = now  # 存活心跳（进程内 watchdog 读）
        # 卖出范围会话级开关：每轮重读一次（只读一列），运行中切换下一轮即生效。
        self._refresh_sell_scope()
        # 按标的授权代卖：每轮重读启用集合（默认空 = 维持 platform_only 原逻辑）
        self._refresh_sell_scope_authorized()
        # 股票池成分热更新（pool_change_v1）：每轮只读比对 digest，变了才更新内存池
        self._refresh_pool_codes()
        # 资金基准回落显式化（2026-12-01）：未设置 live_capital 时每日一条事件，
        # 与页面红字横幅同一来源；只在 fallback 时触发，正常会话零开销。
        self._maybe_notify_capital_baseline_fallback(now)
        # P2-8：分段耗时画像（ms）。只观测不改执行顺序——风控/对账/清扫一律保留。
        t_round = time.monotonic()
        prof: Dict[str, int] = {}

        def _seg(name: str, fn):
            t0 = time.monotonic()
            try:
                return fn()
            finally:
                prof[name] = prof.get(name, 0) + int((time.monotonic() - t0) * 1000)

        try:
            # 内置分钟下载线程监督：线程意外退出时在会话 tick 里重建（不新起线程）。
            # 未接下载器的会话（该属性不存在）零开销；监督异常绝不影响主循环。
            _minute_sup = getattr(self, "_minute_download_supervisor", None)
            if _minute_sup is not None:
                try:
                    _seg("minute_supervise", _minute_sup)
                except Exception:
                    logger.warning(
                        "minute download supervisor failed (session %s)",
                        self.session_id, exc_info=True)
            # 保护窗暂缓信号补推：TQ 收盘保护窗（14:55–15:10）内 send_warn 被闸
            # 拒绝的信号落 status=blocked_window，窗口结束后由本轮 tick 自动补推
            # （alert 模式同样需要，故放在 alert 分支之前）。
            _seg("blocked_signals", lambda: self._maybe_retry_blocked_signals(now))
            if self.execution_mode == "alert":
                _seg("alert", lambda: self._tick_alert(now))
                return            # E8：心跳前的在线状态，用于离线→在线转场时重建基线
            was_online = self._bridge_online
            if not _seg("heartbeat", self._dispatcher.heartbeat):
                self._mark_bridge_offline(now)
                logger.warning("bridge offline, pause trading (session %s)", self.session_id)
                # P1（2026-11-09）：桥离线 ≠ 当日收盘任务可跳过。日终估值与日线级别
                # 轮次只依赖本地快照/DB（tdx/ths/预警走 TQ 本地数据），照常执行，
                # 否则当天 1d/1w/1mon 信号与 daily_loss/熔断推进被静默吞掉一整天。
                self._run_daily_schedule()
                return
            self._mark_bridge_online(now)
            if not was_online:
                # E8：离线恢复。P2-6：行情源可回补历史 bar 时**不**重建基线，改为
                # 按缺口长度放大 count 幂等补派（见 _plan_gap_recovery）；快照合成源
                # 客观取不到断线期 bar，仍重建基线并记可审计缺口事件。
                self._recover_after_offline(now)
            # 次日盘前（集合竞价）执行日线信号单（默认开启，成交价=开盘价=回测 next open）：必须在行情 poll
            # 之前——09:15 一开窗就把昨日 deferred 日线单报进集合竞价。关闭时
            # 方法首行 return，队列/DB/价格/事件一律不动（旧行为逐字不变）。
            self._maybe_pre_open_auction(now)
            # 09:30 开盘档**补报**（2026-11-25 降级）：只兜底「竞价未报成/未
            # 尝试」的日线 deferred 单，不是主档（主档是上面的集合竞价）。
            self._maybe_daily_open_release(now)
            # G3：顺延单积压告警（默认关闭；每交易日每规则最多一条）
            self._check_deferred_backlog(now)
            # F5：显式标注「在等首根 1m bar」（每交易日一条，只观测不阻断）
            self._note_deferred_waiting_first_bar(now)
            # poll() 内部对每根完成的 bar 触发 self._on_bar 回调
            # 行情轮询窗口（收盘后停拉行情）：窗口外（交易日 15:05 后 / 次日 09:15 前 /
            # 非交易日）整轮不拉行情、不注入外部信号——这是收盘后对掘金桥 /quote
            # 与 TQ 压力最大的来源。暂停期间以下链路照常：心跳、账户快照采集与
            # 对账导入（_tick_deals）、超时收割/日终/收盘清扫/收盘对账复查。
            if self._quote_poll_active(now):
                if self._quote_poll_paused:
                    self._quote_poll_paused = False
                    self._leave_quote_poll_pause(now)
                # 掘金通道：桥 1m「今日已完成 bar」探测 → 立即放行 deferred，
                # 不等快照合成的首根完成 bar（其它通道该方法直接 return）
                self._maybe_bridge_deferred_release(now)
                if self._pending_backfill_count:
                    # P2-6：断线恢复首轮，用放大后的 count 一次取回缺口 bar，按
                    # per-code 水位补派；补派同样走 _on_bar 全套闸门（新鲜度/时段/
                    # bar 级幂等键），不绕过任何检查。
                    count = self._pending_backfill_count
                    self._pending_backfill_count = 0
                    try:
                        triggered = _seg(
                            "poll_backfill",
                            lambda: self._bar_poller.poll(backfill_count=count))
                    except BridgeUnavailableError:
                        # 桥又断了：交给外层 _mark_bridge_offline（行为不变）
                        raise
                    except Exception:  # noqa: BLE001
                        # P1-3（2026-11-12）：旧实现先清零再 poll，非 Bridge* 异常
                        # 抛出后计数已丢 = 本次补派永久放弃、静默丢缺口。现在保留
                        # 计数（下一轮重试），并按缺口计划只落一条 retry 事件。
                        self._pending_backfill_count = count
                        if not self._backfill_retry_reported:
                            self._backfill_retry_reported = True
                            plan = self._gap_recovery_plan or {}
                            self._emit("risk", {
                                "session_id": self.session_id,
                                "engine": self._engine_key,
                                "gate": "bar_gap",
                                "action": "retry",
                                "rule": "backfill_failed",
                                "gap_start": (
                                    plan["gap_start"].isoformat()
                                    if plan.get("gap_start") else None),
                                "gap_end": (
                                    plan["gap_end"].isoformat()
                                    if plan.get("gap_end") else None),
                                "count": count,
                                "message": ("缺口补派失败（非桥离线异常），保留 %d 根"
                                            "计数下一轮重试；缺口审计将延后出具"
                                            % count),
                            })
                        logger.exception(
                            "gap backfill failed, will retry (session %s)",
                            self.session_id)
                        raise
                    self._audit_gap_recovery(now, triggered)
                else:
                    _seg("poll", self._bar_poller.poll)
                # 0011 外部信号注入已移到独立 _signal_loop（默认 5s 节拍），不再
                # 挂在本 60s 轮次里——否则信号最坏延迟被行情轮询拉到近一分钟。
            elif not self._quote_poll_paused:
                self._quote_poll_paused = True
                self._enter_quote_poll_pause(now)
            # P2：超时检查移主循环——deals 循环被 60s 主循环饿死（单 worker 串行，
            # 主循环拉 ~73 只行情耗 50-57s/轮），180s 超时实际 440s 才跑到。移到主循环
            # 60s 节拍，最坏 60s 延迟。#1 修复后受理即丢弃已即时 rejected，此超时退为
            # 兜底（桥未丢但 order_ref 迟迟匹配不上的边缘场景）。同 _persist_breaker_count
            # 的 db session 模式；_expire_stale_orders 自身不 commit，由本块负责。
            db_tick = self._db_session_factory()
            try:
                _seg("sweep_timeout", lambda: self._sweep_timeout_orders(db_tick))
                # 开盘竞价未成交补报（2026-12-01）：09:15 放行的买单全未成交/判废后
                # 既无回队也无名额补齐 → 当日空仓。窗口内按剩余名额做有上限的补报；
                # 放在 sweep 之后，本轮刚撤掉的单同轮即可进入候选。
                _seg("replenish", lambda: self._maybe_replenish_unfilled(db_tick, now))
                # M1 半自动审批队列：超时未批准的开仓单转 expired（60s 节拍）。
                # 只在 manual 模式有队列；方法自身按表查询、无行即返回。
                _seg("expire_approvals", lambda: self._expire_approvals(db_tick))
            except Exception:  # noqa: BLE001
                db_tick.rollback()
                logger.exception("expire stale orders error (session %s)", self.session_id)
            finally:
                db_tick.close()
            # E5/E6 日终估值 + 15:05 日线级别轮次 + B 14:52 提前收盘价轮次，
            # 合并为心跳门控外的调度段（见 _run_daily_schedule：单段失败不影响其余段）。
            _seg("daily_schedule", self._run_daily_schedule)
            # 15:05 收盘清扫：交易日收盘后对仍未完结的单做确定性兜底（成交回填 +
            # 终态同步 + 剩余按 A 股收盘未成交=撤单标 canceled）。实时轮询的权威收口。
            _seg("close_sweep", self._maybe_close_sweep)
            # 外部信号单收盘复核（15:06 起每日一次）：日线及以上用 TQ 在已完成
            # 日线上重算同公式，标记 reconfirmed/disappeared/unverified 并发告警；
            # 只写台账与事件，绝不撤单/改单。
            _seg("external_verify", self._maybe_verify_external_signals)
            # I-7（audit）：收盘流程完成后每交易日一次对账复查（虚拟 vs 桥实际）——
            # 此时在途单已终态收敛、成交已回填，差异最可信。
            _seg("reconcile_after_close", self._maybe_reconcile_after_close)
            # 卖出范围开关：开启后首笔存量/外部仓成交的前后对账（一次性）
            _seg("sell_scope_first_check", self._maybe_sell_scope_first_check)
            # C4：收盘收口后落当日对账日报（只读聚合，同日报覆盖更新）。
            _seg("daily_report", self._maybe_daily_report)
        except BridgeUnavailableError as e:
            self._mark_bridge_offline(now)
            logger.warning("bridge unavailable: %s, skip this round", e)
        except Exception:  # noqa: BLE001
            logger.exception("live loop unexpected error")
        finally:
            # P2-8：记录本轮耗时画像/超时告警（观测，不改变本轮已执行内容）
            self._record_tick_profile(now, prof, t_round)

    def _maybe_pre_open_auction(self, now: datetime) -> None:
        """次日盘前（集合竞价）执行「当日 due」的 deferred 日线信号单（默认开启）。

        与 09:31 首根 bar 路径的关系（本需求最容易出错的地方）：
        - 开关关闭 → 本方法首行 return；deferred 队列、DB 行、价格、事件全不动，
          完全走既有「次一交易日首根完成 1m bar 放行」逻辑，行为逐字不变。
        - 开关开启 → 仅在交易日 09:15 ≤ now < end_time 的窗口内，把 due=今日 的
          deferred **日线**单从内存队列摘出（等价 bar 路径的放行动作），按
          「涨跌停内收 1 跳（可选让价上限）」定价后，走**同一条**
          `_submit_one_order` 闸门链（资金/整手/在途预留/审批/T+1/熔断/风控
          优先级全部复用，不另起一套）。不依赖任何 1 分钟 bar，不需快照合成。
        - 幂等/at-most-once：①每单每日只尝试一次（`_pre_open_attempted` 用逻辑
          键，与 DB 行 id 解耦——失败后重落 deferred 行换了 id 也不会二次尝试）；
          ②真正防重复建仓靠提交链自身「先删 deferred 行 + 落 submitted 行，再发
          桥」的次序：已报出（含受理未确认，行 status=submitted/partial）→ 不回
          队，09:31 不会再报；闸门拦截/异常回滚/桥明确拒单 → 行仍 deferred（或按
          原 signal bar_time 重落 deferred 行）并放回内存队列，由 09:31 常规路径
          重试。最坏结果是「盘前没报成、09:31 报一次」，不存在两次都报。
        """
        cfg = self._pre_open
        if not cfg.enabled or self.execution_mode != "auto":
            return
        if not cfg.is_open(now):
            return
        today = now.date()
        try:
            if not self._calendar.is_trading_day(today):
                return
        except Exception:  # noqa: BLE001
            logger.exception(
                "pre-open calendar check failed (session %s)", self.session_id)
            return
        # 通道能力闸（QMT 特有问题）：盘前委托价由平台算出，只有「平台确实掌握
        # 委托价」的通道才能报。判不出 / 桥会把 limit 回退成对手价 → fail-closed
        # 拦截，绝不静默按对手价报集合竞价；deferred 单顺延到 09:31 首根 bar。
        block_reason = self._pre_open_price_block_reason()
        if block_reason is not None:
            if self._pre_open_blocked_day != today:
                self._pre_open_blocked_day = today
                msg = "盘前集合竞价不放行：%s；deferred 单顺延至 09:31" % block_reason
                logger.warning(
                    "[pre-open] blocked: %s (session %s)", msg, self.session_id)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "gate": "pre_open_auction",
                    "action": "block",
                    "rule": "pre_open_price_capability",
                    "channel": getattr(self._dispatcher, "channel", ""),
                    "message": msg,
                })
            return
        if self._pre_open_day != today:
            self._pre_open_day = today
            self._pre_open_attempted.clear()
            # 回显异常按日重新取证（桥当天修复/重启后次日恢复，不跨日残留）
            self._pre_open_echo_bad = None
        # 放行截止（2026-11-11）：截止 = 窗口结束 - 通道余量。过点不再放新单，未放行
        # 的保持 deferred，由 09:31 首根 1m bar 兜底——避免「窗口后半段才报出去、
        # 桥/UI 还没受理就到了 09:20/09:25 不可撤也不可申报」的死角。
        margin = self._pre_open_release_margin(len(self._signal_bar_deferred))
        cutoff = datetime(
            today.year, today.month, today.day, cfg.end_time[0], cfg.end_time[1]
        ) - timedelta(seconds=margin)
        if now >= cutoff:
            if self._pre_open_deadline_day != today:
                self._pre_open_deadline_day = today
                msg = (
                    "盘前集合竞价放行已过截止时刻 %s（窗口结束 %02d:%02d − 通道余量 "
                    "%ds），剩余 deferred 单顺延至 09:31"
                    % (cutoff.strftime("%H:%M:%S"), cfg.end_time[0],
                       cfg.end_time[1], margin)
                )
                logger.warning(
                    "[pre-open] release window closed: %s (session %s)",
                    msg, self.session_id)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "gate": "pre_open_auction",
                    "action": "block",
                    "rule": "release_deadline",
                    "channel": getattr(self._dispatcher, "channel", ""),
                    "margin_seconds": margin,
                    "cutoff": cutoff.strftime("%H:%M:%S"),
                    "message": msg,
                })
            return
        self._pre_open_release_cutoff = cutoff
        for portfolio in list(self.portfolios):
            try:
                self._pre_open_release(portfolio, now)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "pre-open release failed (session %s, portfolio %s)",
                    self.session_id, portfolio.portfolio_id)

    def _pre_open_release_margin(self, batch_size: int) -> int:
        """放行截止余量（秒）：按通道类型，不写死引擎名。

        UI 自动化通道（ThsUiDispatcher 有 execute_mode）每单要定位字段 + 键入价格 +
        等 4s 防现价覆盖 + 处置确认弹窗，按 25s/单估算；HTTP 桥（QMT/掘金）一次往返
        即受理，30s 足够。
        """
        if hasattr(self._dispatcher, "execute_mode"):
            return min(
                _PRE_OPEN_UI_MARGIN_MAX,
                max(_PRE_OPEN_UI_MARGIN_MIN,
                    _PRE_OPEN_UI_PER_ORDER * max(1, int(batch_size))),
            )
        return _PRE_OPEN_BRIDGE_MARGIN

    def _pre_open_price_type(self) -> Optional[str]:
        """盘前单按单指定的委托价类型：通道自述 supports_price_type("limit") 才传。

        判据只看 dispatcher 能力（QMT/掘金同构 HTTP 桥都实现 supports_price_type），
        不写死引擎名；通达信/同花顺天然掌握委托价，返回 None（不传该参数，原行为）。
        """
        supports = getattr(self._dispatcher, "supports_price_type", None)
        if not callable(supports):
            return None
        try:
            return "limit" if supports("limit") is True else None
        except Exception:  # noqa: BLE001
            return None

    def _pre_open_price_block_reason(self) -> Optional[str]:
        """盘前竞价通道能力闸：None = 允许进入盘前路径；字符串 = 拦截原因。

        盘前单的委托价是平台算出来的（信号价 ± bias% 再夹涨跌停），只有「平台确实
        掌握委托价」的通道才能报：通达信 PRICE_MY、同花顺盘前强制 approval、掘金桥
        OrderType_Limit 天然满足（既有行为不变）。

        QMT 桥（2026-11-10 起）：盘前单**按单**显式带 ``price_type=limit``
        （prType=11，审批价原样下发），盘中单仍用配置默认（opponent），因此不再要求
        会话级 ``price_type: limit``——那个代价是盘中单也会被切成限价、可能挂一天
        不成交。放行只判两条：
        ①桥进程自述支持指定价（``supports_price_type("limit") is True``：/ping 声明
          或含 /price_limit 端点；未升级的桥会忽略该字段、静默按 prType=14 报出）；
        ②本会话的**盘前单**未被观测到回显非 limit（``_pre_open_echo_bad``，只采盘前
          单的 /order 应答，不会因盘中单的 opponent 回显误拦）。
        任一不满足 → 拦截（绝不静默降级成对手价），deferred 单顺延 09:31 首根 bar。
        """
        supports = getattr(self._dispatcher, "supports_price_type", None)
        if not callable(supports):
            # 非桥通道（通达信 PRICE_MY / 同花顺 approval 键入）各自掌握委托价：
            # 不做指定价能力校验（原行为）。桥通道（QMT iquant / 掘金 goldminer
            # 同构 HttpBridgeDispatcher）才受此闸约束。
            return None
        capable = None
        try:
            capable = supports("limit")
        except Exception:  # noqa: BLE001
            logger.warning(
                "[pre-open] probe bridge price_type failed (session %s)",
                self.session_id, exc_info=True)
            capable = None
        if capable is not True:
            return ("桥不支持指定价（/ping 未确认 price_type=limit 能力——"
                    "老桥 prType 固定 14、price 被丢弃）；盘前限价不可控")
        if self._pre_open_echo_bad is not None:
            return ("盘前单 /order 回显委托价类型为 %r（非 limit，桥未采纳指定价），"
                    "盘前限价不可控" % self._pre_open_echo_bad)
        return None

    def _on_claim_anomaly(self, payload: dict) -> None:
        """通道认领异常（TDX PRICE_MY 价差不符）→ risk 事件，工作台可见。"""
        if not isinstance(payload, dict):
            return
        body = dict(payload)
        body.setdefault("session_id", self.session_id)
        body.setdefault("engine", self._engine_key)
        self._emit("risk", body)

    def _announce_pre_open_price_mode(self) -> None:
        """启动声明：盘前竞价窗口内同花顺被强制 approval（价格由平台键入）。"""
        if not getattr(self._dispatcher, "price_mode_forced_pre_open", False):
            return
        msg = ("盘前竞价窗口（09:15-09:20）：同花顺强制 approval 价格模式，"
               "价格由平台键入（无视 ths_ui.price_mode）")
        logger.warning("%s (session %s)", msg, self.session_id)
        self._emit("decision", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "pre_open_price_mode",
            "action": "forced",
            "channel": getattr(self._dispatcher, "channel", ""),
            "price_mode": getattr(self._dispatcher, "ths_price_mode", "approval"),
            "message": msg,
        })

    def _announce_pre_open_config(self) -> None:
        """G2：启动声明本次生效的盘前参数（含来源），只落一条决策事件。

        live_sessions 没有 params_snapshot 列，用决策事件留痕「这次到底用了
        什么窗口/让价、是会话覆盖还是全局」，供事后回溯与工作台展示。
        同时落 ``live_bar_volume_unit=shares`` 版本标记：2026-11-20 起快照合成
        bar 的 volume 在出口统一由「手」换算为「股」，便于前后实盘事件对比。
        """
        if self._pre_open_config_announced:
            return
        self._pre_open_config_announced = True
        end_h, end_m = self._pre_open.end_time
        self._emit("decision", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "pre_open_auction_config",
            "action": "effective",
            "enabled": bool(self._pre_open.enabled),
            "end_time": "%02d:%02d" % (end_h, end_m),
            # None = 不设上限（涨跌停内收 1 跳），字符串化时归一为 "none"
            "price_bias_pct": (
                "none" if self._pre_open.price_bias_pct is None
                else str(self._pre_open.price_bias_pct)),
            "source": self._pre_open_config_source,
            "overrides": list(self._pre_open_config_overrides),
            "live_bar_volume_unit": "shares",
        })

    def _trading_day_age(self, start: date, end: date) -> int:
        """start（不含）到 end（含）之间的交易日数，最多统计 30 天。"""
        if start >= end:
            return 0
        age = 0
        cursor = start
        while cursor < end and age < 30:
            cursor += timedelta(days=1)
            try:
                if self._calendar.is_trading_day(cursor):
                    age += 1
            except Exception:  # noqa: BLE001 — 日历异常按自然日兜底
                age += 1
        return age

    def _check_deferred_backlog(self, now: datetime) -> None:
        """G3：顺延队列积压告警（数量 / 交易日年龄），默认全关。

        两个阈值任一 >0 才生效；每交易日每规则最多一条 risk 事件并外发一次，
        去重键 (交易日, rule) 仅保存在进程内（重启后当天会重新提醒一次）。
        """
        if (self._deferred_backlog_warn_count <= 0
                and self._deferred_backlog_warn_days <= 0):
            return
        queue = list(self._signal_bar_deferred)
        if not queue:
            return
        today = now.date()
        oldest = min(
            (getattr(o, "bar_time", now) or now).date() for o in queue)

        def _warn(rule: str, text: str, **extra) -> None:
            key = (today, rule)
            if key in self._deferred_backlog_warned:
                return
            self._deferred_backlog_warned.add(key)
            payload = {
                "session_id": self.session_id,
                "engine": self._engine_key,
                "gate": "deferred_backlog",
                "action": "warn",
                "rule": rule,
                "count": len(queue),
                "oldest_signal_date": oldest.isoformat(),
            }
            payload.update(extra)
            self._emit("risk", payload)
            try:
                notify("warn", "顺延单积压", text,
                       gate="deferred_backlog", trade_date=today)
            except Exception:  # noqa: BLE001 — 通知失败不影响主链路
                logger.debug("deferred backlog notify failed", exc_info=True)

        if (self._deferred_backlog_warn_count > 0
                and len(queue) >= self._deferred_backlog_warn_count):
            _warn(
                "count",
                "顺延委托 %d 笔，已达阈值 %d；请在工作台「待放行委托」处理。"
                % (len(queue), self._deferred_backlog_warn_count),
                threshold=self._deferred_backlog_warn_count,
            )
        age = self._trading_day_age(oldest, today)
        if (self._deferred_backlog_warn_days > 0
                and age > self._deferred_backlog_warn_days):
            _warn(
                "age",
                "最早顺延委托已积压 %d 个交易日（信号日 %s，阈值 %d）；"
                "请在工作台「待放行委托」处理。"
                % (age, oldest.isoformat(), self._deferred_backlog_warn_days),
                age_trading_days=age,
                threshold=self._deferred_backlog_warn_days,
            )

    def _daily_open_release_candidates(self, today: date) -> List[OrderEvent]:
        """当日 due 的**日线级** deferred 单（开盘档与「开盘价缺失」事件共用）。"""
        out: List[OrderEvent] = []
        if not self._signal_bar_deferred:
            return out
        by_pid = {p.portfolio_id: p for p in self.portfolios}
        drop: List[OrderEvent] = []
        with self._book_lock:
            for order in self._signal_bar_deferred:
                portfolio = by_pid.get(order.portfolio_id)
                if portfolio is None:
                    continue
                if order.bar_time is None or order.signal_bar_date is None:
                    continue
                if getattr(order, "_deferred_extended", False):
                    continue
                # 待资金释放的买单不参与盘前/开盘档首批放行：它们只等卖出回款，
                # 由 09:30–09:40 的 30s 轮询按信号顺序逐只补放。
                if getattr(order, "_awaiting_fund_release", False):
                    continue
                if self._next_trading_day(order.signal_bar_date) != today:
                    continue
                op = (self._order_period(portfolio, order) or "").lower()
                if op and op not in _DAILY_PERIODS:
                    continue
                # 日线风控终审闸（2026-11-25）：只放行 final 裁定触发的风控单；
                # 未触发 → 撤销 15:05 预判单；无 final → 「未裁定」保留队列并告警。
                verdict = self._daily_risk_release_gate(order)
                if verdict == "block":
                    continue
                if verdict == "drop":
                    drop.append(order)
                    continue
                out.append(order)
        for order in drop:
            self._discard_deferred_order(order)
        return out

    def _discard_deferred_order(self, order: OrderEvent) -> None:
        """撤销一条 deferred 单（终审未触发）：出内存队列 + DB 行置 canceled。"""
        try:
            self._signal_bar_deferred.remove(order)
        except ValueError:
            pass
        rid = getattr(order, "_deferred_row_id", None)
        if rid is None:
            return
        db = self._db_session_factory()
        try:
            row = db.get(LiveOrder, rid)
            if row is not None and row.status == "deferred":
                row.status = _ORDER_STATUS_CANCELED
                row.error_message = "日线风控终审未触发，撤销 15:05 预判单"
                db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("discard deferred order failed: id=%s", rid)
        finally:
            db.close()

    def _supersede_stale_risk_deferred(
        self, portfolio: Portfolio, order: OrderEvent, db: Session,
    ) -> int:
        """跨信号日风控卖单去重：同(组合,策略,代码,SELL)只保留最新信号日一条。

        场景（2026-12-07 早盘网络故障实证）：前一交易日风控卖单因通道故障未报出，
        仍滞留 deferred；下一交易日风控再次触发同一票 → 两批并存。放行时两批会
        被各自重定价并重复卖出同 6 只票。旧单此时仍在 deferred（未报出、未成交），
        可安全撤销；**价格不在此处决定**，仍由放行路径按当日涨跌停重定价。

        strategy_id 必须进键：同组合内不同策略可各自持有同一只票并各自触发风控，
        那是两笔合法卖单，不能跨策略合并。
        """
        if order.trade_type != TradeType.SELL:
            return 0
        if getattr(order, "signal_type", None) not in _RISK_SELL_SIGNAL_TYPES:
            return 0
        new_date = order.signal_bar_date or (
            order.bar_time.date() if order.bar_time is not None else None)
        if new_date is None:
            return 0

        stale: List[OrderEvent] = []
        with self._book_lock:
            for old in list(self._signal_bar_deferred):
                if old is order:
                    continue
                if (old.portfolio_id != portfolio.portfolio_id
                        or old.strategy_id != order.strategy_id
                        or old.stock_code != order.stock_code
                        or old.trade_type != TradeType.SELL
                        or getattr(old, "signal_type", None)
                        not in _RISK_SELL_SIGNAL_TYPES):
                    continue
                old_date = old.signal_bar_date or (
                    old.bar_time.date() if old.bar_time is not None else None)
                if old_date is not None and old_date < new_date:
                    stale.append((old, old_date))

        superseded = 0
        for old, old_date in stale:
            rid = getattr(old, "_deferred_row_id", None)
            try:
                self._signal_bar_deferred.remove(old)
            except ValueError:
                pass
            if rid is not None:
                row = db.get(LiveOrder, rid)
                if row is not None and row.status == "deferred":
                    row.status = _ORDER_STATUS_CANCELED
                    row.error_message = (
                        "跨信号日风控单去重：保留 %s 信号日单，撤销 %s 滞留单"
                        % (new_date.isoformat(), old_date.isoformat()))
            self._rec_live(
                "risk_duplicate_superseded", "cancel", portfolio, old,
                message=("同代码风控卖单去重：信号日 %s 的新单取代 %s 滞留单，"
                         "避免次日集合竞价重复报单"
                         % (new_date.isoformat(), old_date.isoformat())),
            )
            logger.warning(
                "[session %s] risk dup superseded: %s %s old=%s new=%s row=%s",
                self.session_id, order.strategy_id, order.stock_code,
                old_date, new_date, rid)
            superseded += 1

        # DB 权威兜底：重启后内存队列未恢复、但旧 deferred 行仍在 → 同样撤销，
        # 否则工作台「待放行委托」仍会显示同代码两批单。
        try:
            rows = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.status == "deferred",
                    LiveOrder.portfolio_strategy_id == portfolio.portfolio_id,
                    LiveOrder.strategy_id == order.strategy_id,
                    LiveOrder.stock_code == order.stock_code,
                    func.lower(LiveOrder.trade_type) == "sell",
                )
                .all()
            )
            for row in rows:
                row_date = row.bar_time.date() if row.bar_time else None
                if row_date is None or row_date >= new_date:
                    continue
                row.status = _ORDER_STATUS_CANCELED
                row.error_message = (
                    "跨信号日风控单去重：保留 %s 信号日单，撤销 %s 滞留单"
                    % (new_date.isoformat(), row_date.isoformat()))
                superseded += 1
        except Exception:  # noqa: BLE001 — 兜底清理失败不阻断新单入队
            db.rollback()
            logger.exception("risk duplicate DB sweep failed (session %s)",
                             self.session_id)
        return superseded

    def _maybe_daily_open_release(self, now: datetime) -> None:
        """日线级 deferred 单「开盘档」**补报**（09:30–09:35，非主档）。

        主档是 09:15–09:20 的集合竞价（`_maybe_pre_open_auction`）：竞价按开盘价
        单一价撮合，成交价 = 回测的 next open。本方法只在**竞价未报成/未尝试**时
        兜底（引擎 09:20 后才启动、竞价被通道能力闸拦下、竞价窗口内未排上等），
        此时 deferred 单仍在队列里。

        放开后的行为：价格取当日开盘价（`_day_open_price`，仍是竞价成交价），走
        与盘前同一条 `_pre_open_release` 提交链。取不到开盘价 → 本轮不报、单留
        队列，下一轮再试；过了 09:35 交给既有首根 bar 路径兜底，并记
        `open_price_missing` 风险事件（不再静默）。
        """
        if self.execution_mode != "auto":
            return
        hm = (now.hour, now.minute)
        if hm >= _OPEN_RELEASE_END:
            self._note_open_release_fallback(now)
            return
        if hm < _OPEN_RELEASE_START:
            return
        today = now.date()
        try:
            if not self._calendar.is_trading_day(today):
                return
        except Exception:  # noqa: BLE001
            logger.exception(
                "open release calendar check failed (session %s)", self.session_id)
            return
        if self._open_release_day != today:
            self._open_release_day = today
            self._open_release_attempted.clear()
            self._open_release_missing_noted = {
                d for d in self._open_release_missing_noted
                if (today - d).days <= 3
            }
            self._day_open_price_cache = {
                k: v for k, v in self._day_open_price_cache.items() if k[0] == today
            }
        if not self._daily_open_release_candidates(today):
            return
        # 同 tick 内同代码只查一次（多组合/多单共用），避免 60s 窗口内重复打 TQ
        resolved: Dict[str, Optional[Decimal]] = {}

        def _resolve(code: str) -> Optional[Decimal]:
            if code not in resolved:
                resolved[code] = self._day_open_price(code)
            return resolved[code]

        for portfolio in list(self.portfolios):
            try:
                self._pre_open_release(
                    portfolio, now,
                    price_resolver=_resolve,
                    attempted=self._open_release_attempted,
                    gate_tag="daily_open_release",
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "daily open release failed portfolio=%s (session %s)",
                    getattr(portfolio, "portfolio_id", None), self.session_id)

    def _note_open_release_fallback(self, now: datetime) -> None:
        """开盘档结束后仍有日线单未报出：明确标注「开盘价不可得，走首根 bar 兜底」。

        只观测，不改变放行行为；每交易日一条（persist=True 便于复盘，刷新页面不丢）。
        """
        today = now.date()
        if today in self._open_release_missing_noted:
            return
        # 只有「今天确实进入过开盘档」才谈「开盘档没取到价」；进程 10:00 才启动
        # 或订单是开盘后才 deferred 的，不产生这条事件（避免误导为开盘失败）。
        if self._open_release_day != today:
            return
        try:
            if not self._calendar.is_trading_day(today):
                return
        except Exception:  # noqa: BLE001
            return
        pending = self._daily_open_release_candidates(today)
        if not pending:
            return
        self._open_release_missing_noted.add(today)
        msg = ("日线顺延单 %d 笔未能在开盘档（09:30–09:35）取到当日开盘价，"
               "交由首根 1m bar 路径兜底（成交价可能偏离开盘价）" % len(pending))
        logger.warning("%s (session %s, now %s)", msg, self.session_id, now)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "daily_open_release",
            "layer": "live_gate",
            "rule": "open_price_missing",
            "action": "fallback",
            "reason": "open_price_missing",
            "count": len(pending),
            "observed_at": now.isoformat(),
            "portfolio_id": getattr(pending[0], "portfolio_id", None),
            "message": msg,
        }, persist=True)

    def _day_open_price(self, code: str) -> Optional[Decimal]:
        """当日开盘价（集合竞价成交价）；取不到返回 None，绝不伪造。

        与 `_day_first_bar_open` 的关键区别：这里**只认当日 09:30–09:31 那根**
        1m bar 的 open。`_day_first_bar_open` 取「当日最早一根」，首根迟到时
        （实证 10:16 才来）拿到的是盘中价，不是开盘价。通道 bar 的 `bar_time`
        是**结束时间**（`parse_bar_time`），故只认 09:30–09:31 这一分钟（兼容
        09:30 起始标签与 09:31 结束标签，取更早者），其余时间一律视为取不到；
        再退一步只认「当日日线 bar 的 open」（部分通道 1m 盘中不落库）。
        正价结果按 (交易日, code) 缓存，避免 60s 窗口内重复查询。
        """
        c = str(code or "").strip()
        if not c:
            return None
        today = now_shanghai().date()
        cached = self._day_open_price_cache.get((today, c))
        if cached is not None:
            return cached
        price = self._day_open_price_uncached(c, today)
        if price is not None:
            self._day_open_price_cache[(today, c)] = price
        return price

    def _day_open_price_uncached(self, code: str, today: date) -> Optional[Decimal]:
        synth = getattr(self, "_snapshot_synth", None)
        if synth is not None:
            start = datetime(today.year, today.month, today.day, 9, 30)
            try:
                opens = synth.open_at([code], start)
            except Exception:  # noqa: BLE001
                opens = None
            raw = (opens or {}).get(code)
            if raw is not None:
                try:
                    price = Decimal(str(raw))
                except Exception:  # noqa: BLE001
                    price = None
                if price is not None and price > 0:
                    return price
            # 合成器在但 09:30 那根没有（会话中途启动/丢采样）→ 继续试通道 1m
        try:
            bars = self._dispatcher.query_quote(code, period="1m", count=250)
        except Exception:  # noqa: BLE001
            return None
        labels: Dict[Tuple[int, int], Optional[Decimal]] = {
            (9, 31): None, (9, 30): None,
        }
        for row in bars or []:
            if not isinstance(row, dict):
                continue
            bar_time = parse_bar_time(row)
            if bar_time is None or bar_time.date() != today:
                continue
            hm = (bar_time.hour, bar_time.minute)
            if hm not in labels or labels[hm] is not None:
                continue
            try:
                px = Decimal(str(row.get("open")))
            except Exception:  # noqa: BLE001
                continue
            if px > 0:
                labels[hm] = px
        first_minute = labels.get((9, 30)) or labels.get((9, 31))
        if first_minute is not None:
            return first_minute
        # 最后一档：当日日线 bar 的 open（部分通道的 1m 盘中不落库，但日线当日行
        # 带 open）。严格校验 bar 日期 == 今天且 open > 0，避免把昨收当开盘价。
        try:
            daily = self._dispatcher.query_quote(code, period="1d", count=2)
        except Exception:  # noqa: BLE001
            return None
        for row in daily or []:
            if not isinstance(row, dict):
                continue
            bar_time = parse_bar_time(row)
            if bar_time is None or bar_time.date() != today:
                continue
            try:
                px = Decimal(str(row.get("open")))
            except Exception:  # noqa: BLE001
                continue
            if px > 0:
                return px
        return None

    def _pre_open_release(self, portfolio: Portfolio, now: datetime,
                          *, price_resolver: Optional[Callable] = None,
                          attempted: Optional[Set[tuple]] = None,
                          gate_tag: str = "pre_open_auction") -> None:
        """单组合的盘前放行：摘单 → 定价 → 批量资金分配 → 逐单提交 → 未报出回队。

        ``price_resolver``/``attempted``/``gate_tag`` 供「日线开盘档」复用（2026-11-24）：
        - 默认（None）＝盘前集合竞价，价格用 `_pre_open_price`，attempted 用
          `_pre_open_attempted`，行为逐字不变；
        - 传入 resolver 时以该函数返回的价为准（开盘价），返回 None 的单**不摘
          DB 行、不消耗尝试配额**，恢复原 bar_time 回队等下一轮（09:30–09:35 内
          每分钟重试），拿不到价绝不拿实时价冒充开盘价。
        """
        today = now.date()
        attempted = self._pre_open_attempted if attempted is None else attempted
        candidates: List[OrderEvent] = []
        dropped: List[OrderEvent] = []
        with self._book_lock:
            for order in list(self._signal_bar_deferred):
                if order.portfolio_id != portfolio.portfolio_id:
                    continue
                if order.bar_time is None or order.signal_bar_date is None:
                    continue
                # 已顺延一次的单（due 已后移）不参与本日盘前
                if getattr(order, "_deferred_extended", False):
                    continue
                # 待资金释放的买单不参与盘前/开盘档首批放行：它们只等卖出回款，
                # 由 09:30–09:40 的 30s 轮询按信号顺序逐只补放。
                if getattr(order, "_awaiting_fund_release", False):
                    continue
                # 只处理「当日 due」：signal_bar_date 的下一交易日 == 今天
                if self._next_trading_day(order.signal_bar_date) != today:
                    continue
                # 日线级（1d/1w/1mon）全部覆盖：1w/1mon 的 due 判定同样是
                # signal_bar_date 的下一交易日，与日线同口径参与集合竞价。
                # P1-3/P1-4：分钟级重排单（signal_bar_date 由重排写入）不进本窗口，
                # 交由次一交易日的首根 1m bar 路径（分钟单不受集合竞价时段闸支持，
                # 也不该占一次盘前尝试）。
                op = self._order_period(portfolio, order)
                if op and op.lower() not in _DAILY_PERIODS:
                    continue
                # 日线风控两段式放行闸（2026-11-25）：竞价放行只认前一日 16:00 终审。
                # block（未裁定/终审缺失）→ 留队列不报；drop（终审未触发）→ 出队撤销。
                risk_gate = self._daily_risk_release_gate(order)
                if risk_gate == "block":
                    continue
                if risk_gate == "drop":
                    dropped.append(order)
                    continue
                key = self._pre_open_key(portfolio, order)
                if key in attempted:
                    continue
                if price_resolver is None:
                    # 盘前档：选中即消耗当日尝试配额（at-most-once，失败也不重试）
                    attempted.add(key)
                candidates.append(order)
            if candidates:
                # 按身份摘除（OrderEvent 是 dataclass，remove 会按字段相等误删同值单）
                self._signal_bar_deferred = [
                    o for o in self._signal_bar_deferred
                    if not any(o is c for c in candidates)
                ]
        for order in dropped:
            self._discard_deferred_order(order)
        if not candidates:
            return
        db = self._db_session_factory()
        requeue: List[OrderEvent] = []
        try:
            # SELL 先于 BUY（与 _handle_bar 同口径）：卖出回款先于买单审批
            orders = sorted(
                candidates,
                key=lambda o: 0 if o.trade_type == TradeType.SELL else 1)
            for order in orders:
                # E1（默认关）：盘前集合竞价提交前重判门控，空头直接取消
                recheck_reason = self._gate_recheck_blocked(
                    portfolio, order, now)
                if recheck_reason:
                    self._gate_recheck_cancel(
                        portfolio, order, now, recheck_reason)
                    continue
                order._pre_open_bar_time = order.bar_time  # 原信号 bar 时间（回队恢复）
                # 2026-12-01：标记为「盘前/开盘放行单」——提交前必须按当日涨跌停
                # 重算区间并夹价（`_release_price_guard`），缺价不报。
                order._pre_open_placement = True
                order.bar_time = now  # 决策时间戳语义：本次报单时点
                if price_resolver is not None:
                    # 开盘档：只认当日开盘价。取不到 → 恢复原 bar_time 回队，
                    # 不落库、不消耗尝试配额（下一轮 tick 再试）。
                    resolved = price_resolver(order.stock_code)
                    if resolved is None:
                        order.bar_time = order._pre_open_bar_time
                        requeue.append(order)
                        continue
                    key = self._pre_open_key(portfolio, order)
                    if key in attempted:
                        order.bar_time = order._pre_open_bar_time
                        requeue.append(order)
                        continue
                    attempted.add(key)
                    order.price = Decimal(str(resolved))
                else:
                    price = self._pre_open_price(order)
                    if price is not None:
                        order.price = price
                if price_resolver is not None:
                    release_msg = (
                        "日线开盘放行：signal_bar_date=%s，委托价 %s"
                        "（当日开盘价/集合竞价成交价）"
                        % (order.signal_bar_date, fmt_price(order.price)))
                else:
                    _cap = self._pre_open.price_bias_pct
                    release_msg = (
                        "盘前集合竞价放行：signal_bar_date=%s，委托价 %s"
                        "（涨跌停内收 %d 跳%s；集合竞价按开盘价撮合）"
                        % (order.signal_bar_date, fmt_price(order.price),
                           int(_RELEASE_LIMIT_SAFETY_TICKS),
                           "，让价上限 %s%%" % _cap
                           if _cap is not None else ""))
                self._rec_live(
                    gate_tag, "release", portfolio, order, message=release_msg,
                )
                logger.info(
                    "[%s] release %s %s qty=%s price=%s signal_bar_time=%s "
                    "cutoff=%s pre_open=%s (session %s)",
                    gate_tag,
                    order.trade_type.value, order.stock_code, order.quantity,
                    fmt_price(order.price), order._pre_open_bar_time,
                    (self._pre_open_release_cutoff.strftime("%H:%M:%S")
                     if self._pre_open_release_cutoff else "-"),
                    price_resolver is None,
                    self.session_id,
                )
            orders = self._allocate_batch_buys(portfolio, orders, post_close=False)
            allocated_ids = {id(o) for o in orders}
            for order in candidates:
                if id(order) not in allocated_ids:
                    # 同批资金分配剔除（分配后不足 1 手）：保持 deferred 行，
                    # 回队等 09:31 首根 bar 路径按当轮资金重新评估
                    order.bar_time = order._pre_open_bar_time
                    requeue.append(order)
                    continue
                if self._pre_open_echo_bad is not None:
                    # 本轮已有盘前单被桥回显非 limit（未采纳指定价）：同批后续单
                    # 立即回队，不再报出（下一轮 60s 由能力闸统一拦截）
                    order.bar_time = order._pre_open_bar_time
                    self._requeue_pre_open(db, order)
                    requeue.append(order)
                    continue
                try:
                    # period：按订单实际周期（1d/1w/1mon 都在 _DAILY_PERIODS 内，
                    # 跳过分钟墙钟闸/收盘守卫）；emit_signal=False——信号事件昨日
                    # 已由收盘轮次推过，盘前只补「放行/报单」审计。
                    # price_type：QMT 桥**按单**显式指定 limit（prType=11，审批价
                    # 原样下发），不影响盘中单（仍走配置默认 opponent）；其它通道
                    # 天然掌握委托价，不传该参数（保持原行为）。
                    pre_open_price_type = self._pre_open_price_type()
                    if pre_open_price_type is not None:
                        # 清掉上一笔（可能是盘中单）的回显，只采本次盘前单的应答
                        try:
                            self._dispatcher.last_order_price_type = None
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        self._submit_one_order(
                            db, portfolio, order,
                            self._order_period(portfolio, order) or "1d",
                            emit_signal=False,
                            price_type=pre_open_price_type)
                    finally:
                        if pre_open_price_type is not None:
                            echo = getattr(
                                self._dispatcher, "last_order_price_type", None)
                            if echo is not None and str(echo).strip().lower() != "limit":
                                # 兜底校验（只针对盘前单）：桥未采纳 limit → 后续
                                # 盘前单整日拦截，绝不静默按对手价报出
                                self._pre_open_echo_bad = str(echo)
                                logger.error(
                                    "[pre-open] bridge echoed price_type=%r (expected "
                                    "limit) — pre-open blocked for the rest of the day "
                                    "(session %s)", echo, self.session_id)
                except Exception:  # noqa: BLE001
                    db.rollback()
                    logger.exception(
                        "[%s] submit failed, keep deferred for bar fallback: "
                        "%s %s qty=%s (session %s)",
                        gate_tag,
                        order.trade_type.value, order.stock_code,
                        order.quantity, self.session_id)
                    self._rec_live(
                        gate_tag, "block", portfolio, order,
                        message="提交异常，保持 deferred 交由首根 1m bar 路径重试",
                    )
                if self._pre_open_placed(db, order):
                    # 已真正报出（或已交给拆单队列承接）：不回队，防 09:31 重复
                    if getattr(order, "_deferred_row_id", None) is not None:
                        self._drop_pre_open_deferred_row(db, order)
                    # 登记「开盘后越价校验」（P5）：限价取本次实际委托价，
                    # 开盘后首根 1m bar 上若开盘价越过该限价 → 主动撤单。
                    self._pre_open_open_checks.append({
                        "day": today,
                        "code": order.stock_code,
                        "side": order.trade_type,
                        "limit": Decimal(str(order.price)),
                        "strategy_id": order.strategy_id,
                        # P1-4：撤单后可重排——保留订单对象，撤单确认后回 deferred，
                        # 交同一交易日 09:31 首根 1m 路径按真实开盘价重定限价重试。
                        "order": order,
                    })
                    continue
                # 未报出：恢复原 signal bar_time 并放回队列（09:31 常规路径重试）
                order.bar_time = order._pre_open_bar_time
                self._requeue_pre_open(db, order)
                requeue.append(order)
            self._drain_decisions(db, portfolio)
        finally:
            db.close()
        if requeue:
            with self._book_lock:
                existing = {id(o) for o in self._signal_bar_deferred}
                for order in requeue:
                    if id(order) not in existing:
                        self._signal_bar_deferred.append(order)
            logger.info(
                "[%s] requeued %d order(s) for bar fallback (session %s)",
                gate_tag, len(requeue), self.session_id)

    @staticmethod
    def _pre_open_key(portfolio: Portfolio, order: OrderEvent) -> tuple:
        """盘前幂等键（逻辑单身份，不含 DB 行 id / 数量——重落行、缩量后仍同一单）。"""
        return (
            portfolio.portfolio_id, order.strategy_id, order.stock_code,
            order.trade_type.value, order.signal_bar_date,
        )

    def _check_pre_open_orders_at_open(self, bar: BarEvent) -> None:
        """盘前已报出单的开盘越价校验（P5，2026-11-11）。

        集合竞价按统一开盘价撮合：买单限价 < 开盘价 / 卖单限价 > 开盘价时，该单
        在开盘价上必然不成交，只能以昨收信号推出来的限价挂在连续竞价簿上——等于
        全天被动挂单，因此开盘后主动撤出。

        **2026-11-11（P1-4）取舍反转**：旧版「撤单且不自动重报」，等于把一笔已决策
        交易直接作废；而回测按次日开盘价**无条件成交**，两端口径不一致（实盘系统性
        少做）。现改为：撤单**确认**后回 deferred，由同一交易日 09:31 首根 1m bar
        路径按真实开盘价重定限价重试，受 `_DEFERRED_RETRY_MAX` 次数上限约束；
        撤单未确认（accepted/pending/failed）时绝不重排（防双份成交）。

        时点：开盘后首根**完成** 1m bar（≥09:30）。09:15–09:20 可撤、**09:20–09:25
        是交易所集合竞价的不可撤单窗口**、09:25–09:30 无成交也无开盘价，因此本
        校验绝不在 09:25 前执行。

        P2-4（2026-11-11）：旧实现「先写每日完成标记，再比对」，首根 1m bar 迟到、
        或某只票在该 bar 里缺 open（停牌/停牌复牌首日/合成器丢采样）时，标记已被
        写死 → 当天永久漏撤。现在改为**逐单解决、完成才置位**：
        - 缺开盘价 → 保留登记，下一根 1m bar 重试；
        - 撤单未收敛（pending/failed）→ 保留登记重试；
        - 已比对（未越价 / 撤单确认 / 无在途可撤）→ 该单解决；
        - 全部解决才写完成标记；否则继续重试到 10:00（`_PRE_OPEN_OPEN_CHECK_DEADLINE`），
          到点仍未解决的按「无价可判」跳过并记 risk 事件（action=skip），不再无限重试。
        """
        if str(getattr(bar, "period", "")) != "1m":
            return
        bt = getattr(bar, "bar_time", None)
        if bt is None:
            return
        today = bt.date()
        if self._pre_open_open_check_day == today:
            return
        # P1-1（2026-11-12）：本方法由 `_handle_bar` 按组合调用，同一根 1m bar 会
        # 被调 P 次（P=组合数）。未收敛单若每份 bar 都撤一次，会重复发撤单请求、
        # 重复落 action=cancel 事件。同一根 bar 只跑一次（引擎级，跨组合共享）。
        if self._pre_open_open_check_bar == bt:
            return
        self._pre_open_open_check_bar = bt
        entries = [e for e in self._pre_open_open_checks
                   if e.get("day") == today]
        if not entries:
            return
        # 重试截止：10:00 之后不再校验（开盘价对撤单决策已无意义）
        deadline = (bt.hour, bt.minute) > _PRE_OPEN_OPEN_CHECK_DEADLINE
        stocks = getattr(bar, "stocks", None) or {}
        remaining: List[dict] = []
        unresolved_codes: List[str] = []
        for entry in entries:
            stock = stocks.get(entry["code"])
            open_px = getattr(stock, "open", None)
            if open_px is None and isinstance(stock, dict):
                open_px = stock.get("open")
            try:
                open_px = Decimal(str(open_px))
            except Exception:  # noqa: BLE001 缺价/停牌
                open_px = None
            if open_px is None or open_px <= 0:
                # 该 bar 里没有这只票的可信开盘价：留到下一根 1m bar 重试
                if not deadline:
                    remaining.append(entry)
                else:
                    unresolved_codes.append(entry["code"])
                continue
            limit = entry["limit"]
            crossed = (open_px > limit if entry["side"] == TradeType.BUY
                       else open_px < limit)
            if not crossed:
                continue  # 未越价：已解决
            if self._cancel_pre_open_order(entry, open_px):
                continue  # 撤单已收敛（含无在途可撤）：已解决
            # 撤单未收敛（pending/failed/异常）：保留登记，下一根 bar 再试
            if not deadline:
                remaining.append(entry)
            else:
                unresolved_codes.append(entry["code"])
        # 写回今日剩余登记（其它日期不动）：全部解决才置完成标记，否则下根 bar 重试
        self._pre_open_open_checks = [
            e for e in self._pre_open_open_checks if e.get("day") != today
        ] + remaining
        if remaining:
            return
        self._pre_open_open_check_day = today
        if unresolved_codes:
            msg = ("开盘越价校验到 %02d:%02d 截止仍未完成（缺可信开盘价或撤单未收敛）：%s"
                   % (_PRE_OPEN_OPEN_CHECK_DEADLINE[0],
                      _PRE_OPEN_OPEN_CHECK_DEADLINE[1],
                      "、".join(sorted(set(unresolved_codes)))))
            logger.warning("[pre-open] %s (session %s)", msg, self.session_id)
            self._emit("risk", {
                "session_id": self.session_id,
                "engine": self._engine_key,
                "gate": "pre_open_auction",
                "action": "skip",
                "rule": "open_check_timeout",
                "codes": sorted(set(unresolved_codes)),
                "message": msg,
            })

    def _cancel_pre_open_order(self, entry: dict, open_price: Decimal) -> bool:
        """撤掉「开盘即越过限价」的盘前单。

        返回 **该登记单是否已解决**（P2-4，供调用方决定「当天校验是否完成」）：
        - True：已比对完成——通道不支持撤单 / 无在途行 / 撤单确认 canceled
          （含撤单后成功回 deferred）；
        - False：撤单未收敛（accepted/pending/failed/异常），旧单可能仍在柜台撮合，
          需保留登记由下一根 1m bar 重试；绝不在此状态重排（防双份委托）。
        """
        cancel = getattr(self._dispatcher, "cancel_order", None)
        if not callable(cancel):
            return True
        # 老桥（无 /cancel 端点）404 后 dispatcher 会置 supports_cancel=False：
        # 之后逐单再发只会刷失败日志，直接按「通道不支持撤单」跳过。
        if getattr(self._dispatcher, "supports_cancel", True) is False:
            return True
        db = self._db_session_factory()
        try:
            row = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.strategy_id == entry["strategy_id"],
                    LiveOrder.stock_code == entry["code"],
                    # DB 落库为小写（order_machine: trade_type.value.lower()）；
                    # TradeType.SELL.value 是大写 "SELL"，直接比会永不命中 → 不撤单。
                    LiveOrder.trade_type == str(
                        getattr(entry["side"], "value", entry["side"])).lower(),
                    LiveOrder.status.in_(("submitted", "partial")),
                )
                .order_by(LiveOrder.id.desc())
                .first()
            )
            if row is None or not getattr(row, "order_ref", None):
                # 已无在途可撤（已成交/已撤/已终态）：该登记单无需再处理
                return True
            # 撤单结果判定（P1-4 安全阀）：只有**确认撤成**才允许重排。
            # accepted（桥受理但未观测到终态）/pending/failed 一律不重排——旧单可能
            # 仍在柜台撮合，重排会变成双份委托（真金白银）。last_cancel_result 先清空，
            # 避免读到上一笔撤单的残留值。
            try:
                self._dispatcher.last_cancel_result = None
            except Exception:  # noqa: BLE001
                pass
            try:
                cancel_ok = bool(cancel(row.order_ref, row.stock_code))
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[pre-open] cancel crossed order failed: ref=%s %s "
                    "(session %s)", row.order_ref, row.stock_code, self.session_id)
                # 撤单异常：柜台状态未知 → 保留登记重试（绝不在此状态重排）
                return False
            outcome = getattr(self._dispatcher, "last_cancel_result", None)
            if getattr(self._dispatcher, "supports_cancel", True) is False:
                # 本次尝试才发现通道不支持撤单（老桥 404）：再试只会刷失败日志，
                # 登记直接解决，退回 180s 超时 expire 兜底（与旧行为一致）
                return True
            confirmed = cancel_ok and outcome in (None, "canceled")
            logger.warning(
                "[pre-open] 开盘价 %s 越过限价 %s，撤单 %s %s ref=%s "
                "confirmed=%s (session %s)",
                fmt_price(open_price), fmt_price(entry["limit"]),
                entry["side"].value, entry["code"], row.order_ref,
                confirmed, self.session_id)
            requeued = False
            if confirmed:
                requeued = self._requeue_open_crossed_order(
                    db, entry, row, open_price)
            if requeued:
                return True
            # P1-5（2026-11-12）：桥返回 accepted = 撤单已受理但终态未观测到，
            # **不是已解决**。旧实现因 dispatcher 对 accepted 返回 True 而被
            # `return bool(cancel_ok)` 当成已解决 → 登记单被摘除、再无撤单机会。
            # 现在保留登记交给下一根 1m bar 再撤，并留痕（每单只落一条）。
            if outcome == "accepted":
                if not entry.get("cancel_accepted_reported"):
                    entry["cancel_accepted_reported"] = True
                    self._emit("risk", {
                        "session_id": self.session_id,
                        "engine": self._engine_key,
                        "gate": "pre_open_auction",
                        "action": "cancel",
                        "rule": "open_crossed_limit",
                        "status": "accepted",
                        "code": entry["code"],
                        "side": entry["side"].value,
                        "limit_price": float(entry["limit"]),
                        "open_price": float(open_price),
                        "order_ref": row.order_ref,
                        "message": ("开盘价已越过盘前限价，撤单已被受理但未观测到"
                                    "终态 → 保留登记，下一根 1m bar 再撤"),
                    })
                return False
            # 同一登记单的撤单结论事件只落一次（未收敛时会跨 bar 重试，避免刷屏）
            if not entry.get("cancel_reported"):
                entry["cancel_reported"] = True
                self._emit("risk", {
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "gate": "pre_open_auction",
                    "action": "cancel",
                    "rule": "open_crossed_limit",
                    "code": entry["code"],
                    "side": entry["side"].value,
                    "limit_price": float(entry["limit"]),
                    "open_price": float(open_price),
                    "order_ref": row.order_ref,
                    "message": ("开盘价已越过盘前限价，判定必然未成交，主动撤单；"
                                "撤单未确认或重排次数用尽 → 不重报"),
                })
            # 撤单已确认但未重排（次数用尽/无订单对象）→ 旧单已撤，登记解决；
            # 撤单未确认（pending/failed/传输失败）→ 保留登记下一根 bar 再试。
            # not_found/rejected 视为已解决：柜台已无此单或明确拒撤，再试也无意义。
            return bool(cancel_ok) or outcome in ("not_found", "rejected")
        finally:
            db.close()

    def _requeue_open_crossed_order(self, db: Session, entry: dict,
                                    row: LiveOrder, open_price: Decimal) -> bool:
        """P1-4：盘前越价撤单确认后把单放回 deferred（受重排次数上限约束）。

        与旧取舍的差异（2026-11-11 反转）：此前「开盘越价 → 撤单且不自动重报」，
        理由是「越价说明这笔价不想要了」。但回测按次日开盘价**无条件成交**，只撤
        不重报 = 系统性少做一笔已决策交易。改为：撤单后回 deferred，由**同一交易日
        09:31 首根 1m bar** 路径按真实开盘价重定限价再报（`_refresh_release_price`
        取当日首根 open，夹涨跌停）——既不是盲目挂昨收信号价，也不追价；次数受
        `_DEFERRED_RETRY_MAX` 约束，且撤单未确认时绝不重排（防双份成交）。
        """
        order = entry.get("order")
        if order is None:
            return False
        count = int(getattr(order, "_deferred_retry_count", 0) or 0)
        if count >= _DEFERRED_RETRY_MAX:
            return False
        count += 1
        order._deferred_retry_count = count
        prev_bar_time = getattr(order, "_pre_open_bar_time", None)
        if prev_bar_time is not None:
            # 恢复原 signal bar_time：早于今日 → 同一根 _on_bar 内即被放行
            order.bar_time = prev_bar_time
        if order.signal_bar_date is None and order.bar_time is not None:
            order.signal_bar_date = order.bar_time.date()
        # 限价由放行路径重定（首根 open）；清掉盘前 limit 覆盖与盘前标记
        order._price_type_override = None
        order._pre_open_bar_time = None
        order._deferred_row_id = row.id
        order._requeued_for_retry = True
        row.status = "deferred"
        row.error_message = (
            "%s%d; open_crossed_limit: 开盘价 %s 越过盘前限价 %s"
            % (_RETRY_MARKER, count, fmt_price(open_price),
               fmt_price(entry["limit"])))[:500]
        with self._book_lock:
            self._pending_orders.pop(row.id, None)
            if all(id(o) != id(order) for o in self._signal_bar_deferred):
                self._signal_bar_deferred.append(order)
            db.commit()
        logger.warning(
            "[pre-open] 越价撤单已确认 → 回 deferred，同一交易日 09:31 首根 1m 路径"
            "按真实开盘价重定限价重试（第 %d/%d 次尝试）%s ref=%s (session %s)",
            count + 1, _DEFERRED_RETRY_MAX + 1, entry["code"],
            row.order_ref, self.session_id)
        msg = (
            "开盘价已越过盘前限价，撤单后**回 deferred**：本次改为在同一交易日 "
            "09:31 首根 1m bar 上按真实开盘价重定限价重试，受 %d 次重排上限约束"
            "（不是终态）。动机：回测按次日开盘价无条件成交，只撤不重报会系统性"
            "少做一笔已决策交易；重定限价后不追价、不挂昨收信号价。"
            % _DEFERRED_RETRY_MAX)
        portfolio = next(
            (p for p in self.portfolios
             if p.find_strategy(entry.get("strategy_id")) is not None), None)
        if portfolio is not None:
            self._rec_live("pre_open_auction", "cancel_requeue", portfolio, order,
                           message=msg)
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "pre_open_auction",
            "action": "cancel_requeue",
            "rule": "open_crossed_limit",
            "code": entry["code"],
            "side": entry["side"].value,
            "limit_price": float(entry["limit"]),
            "open_price": float(open_price),
            "order_ref": row.order_ref,
            "attempt": count + 1,
            "max_attempts": _DEFERRED_RETRY_MAX + 1,
            "message": msg,
        })
        return True

    @staticmethod
    def _order_period(portfolio: Portfolio, order: OrderEvent) -> Optional[str]:
        """订单所属周期：优先 OrderEvent.period，其次策略上下文 period。"""
        period = getattr(order, "period", None)
        if period:
            return period
        ctx = portfolio.find_strategy(order.strategy_id)
        return getattr(ctx, "period", None) if ctx is not None else None

    def _pre_open_placed(self, db: Session, order: OrderEvent) -> bool:
        """盘前委托是否已真正落到柜台（submitted/partial，含「受理未确认」）。

        查询失败按「已报出」保守处理——宁可漏一次 09:31 重试，绝不重复建仓。
        大额拆单命中时父单本身无行（已转 4 笔子单队列），同样视为已报出。
        """
        key = (order.strategy_id, order.stock_code)
        entry = self._split_children.get(key)
        if entry is not None:
            inflight = entry.get("inflight")
            if (inflight is not None
                    and getattr(inflight, "trade_type", None) == order.trade_type
                    and inflight.bar_time is not None
                    and order.bar_time is not None
                    and (inflight.bar_time.year, inflight.bar_time.month,
                         inflight.bar_time.day, inflight.bar_time.hour,
                         inflight.bar_time.minute)
                    == (order.bar_time.year, order.bar_time.month,
                        order.bar_time.day, order.bar_time.hour,
                        order.bar_time.minute)):
                return True
        if getattr(order, "_deferred_row_id", None) is not None:
            # 提交链未删除 deferred 行 = 未走到落 submitted 行（闸门拦截/回滚）
            return False
        op = "buy" if order.trade_type == TradeType.BUY else "sell"
        try:
            row = db.query(LiveOrder.id).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.portfolio_strategy_id == order.portfolio_id,
                LiveOrder.strategy_id == order.strategy_id,
                LiveOrder.stock_code == order.stock_code,
                LiveOrder.bar_time == order.bar_time,
                LiveOrder.trade_type == op,
                LiveOrder.status.in_(["submitted", "partial"]),
            ).first()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "[pre-open] placed check failed, treat as placed (session %s)",
                self.session_id)
            return True
        return row is not None

    def _requeue_pre_open(self, db: Session, order: OrderEvent) -> None:
        """未报出的盘前单回 deferred 队列；DB 足迹缺失时按原 signal bar_time 重落行。

        保证「deferred 或 submitted 必居其一」：桥明确拒单/审批未过等路径里提交链
        已删除 deferred 行，若不重落，重启 recover 就会丢单；重落用原 signal
        bar_time（不是今天 09:1x），这样 recover 的 signal_bar_date 仍指向昨日、
        due 仍是今天，09:31 正常放行。
        """
        if getattr(order, "_deferred_row_id", None) is not None:
            return
        try:
            lo = self._persist_order_submitted(db, order, status="deferred")
            db.commit()
            order._deferred_row_id = lo.id
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "[pre-open] re-persist deferred failed (session %s): %s %s",
                self.session_id, order.trade_type.value, order.stock_code)

    def _drop_pre_open_deferred_row(self, db: Session, order: OrderEvent) -> None:
        """拆单承接场景：删除仍残留的 deferred 行，防重启 recover 重复放行父单。"""
        row_id = getattr(order, "_deferred_row_id", None)
        if row_id is None:
            return
        try:
            db.query(LiveOrder).filter(LiveOrder.id == row_id).delete()
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "[pre-open] drop deferred row failed (session %s, row %s)",
                self.session_id, row_id)
            return
        order._deferred_row_id = None

    def _price_limit_info(self, stock_code: str) -> Optional[dict]:
        """当日涨跌停区间 + 口径来源（通道实现可选）。

        优先用通道的 ``price_limit_info``（TDX：行情直给 ZTPrice/DTPrice 优先，
        缺失才用配置兜底幅度）；通道未实现时退回 ``price_limit_bounds`` 的三元组
        （口径来源标 ``channel``）。返回 None = 区间不可得（放行类订单不得报单）。
        """
        fn = getattr(self._dispatcher, "price_limit_info", None)
        if callable(fn):
            try:
                info = fn(stock_code)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "当日涨跌停取价失败：%s", stock_code, exc_info=True)
                info = None
            return info or None
        fn = getattr(self._dispatcher, "price_limit_bounds", None)
        if not callable(fn):
            return None
        try:
            bounds = fn(stock_code)
        except Exception:  # noqa: BLE001
            logger.warning(
                "当日涨跌停取价失败：%s", stock_code, exc_info=True)
            return None
        if not bounds:
            return None
        prev_close, limit_up, limit_down = bounds
        return {"prev_close": prev_close, "limit_up": limit_up,
                "limit_down": limit_down, "source": "channel",
                "hq_date": None, "rule": None}

    def _price_limit_bounds(self, stock_code: str):
        """当日涨跌停价 (prev_close, up, down)；取不到 → None（仍有 fail-open 调用方）。"""
        info = self._price_limit_info(stock_code)
        if not info:
            return None
        return (info.get("prev_close"), info.get("limit_up"),
                info.get("limit_down"))

    def _pre_open_price(self, order: OrderEvent) -> Optional[Decimal]:
        """盘前委托价：涨跌停内收 1 跳（买=涨停−1 跳，卖=跌停+1 跳）。

        依据（2026-11-25 修正）：集合竞价是**单一价撮合**，无论挂多高的买价 /
        多低的卖价，成交价都是开盘价（= 回测的 next open）。挂到板上不会买贵/
        卖低，却能把「跳空超过让价幅度 → 限价落在开盘价之外 → 整天漏单」的概率
        压到最低。收 1 跳是为绕开本地涨跌停校验（买 ≥ 涨停 / 卖 ≤ 跌停一律拦），
        实际不会把单挂到板上。

        `price_bias_pct` 仅在显式配置（0–10）时作为**上限**：买取
        min(涨停−1 跳, 信号价×(1+上限))，卖取 max(跌停+1 跳, 信号价×(1−上限))。
        0 = 完全不让价（等价旧「维持信号价」）。

        涨跌停数据取不到（fail-open 通道）时无法算板价：按信号价（或配置上限）
        保守报单，绝不猜板价。
        """
        tick = tick_size(order.stock_code) or Decimal("0.01")
        margin = tick * _RELEASE_LIMIT_SAFETY_TICKS
        cap = self._pre_open.price_bias_pct
        base = order.price if order.price is not None and order.price > 0 else None
        info = self._price_limit_info(order.stock_code) or {}
        prev_close = info.get("prev_close")
        limit_up = info.get("limit_up")
        limit_down = info.get("limit_down")
        if base is None and prev_close:
            base = Decimal(str(prev_close))
        if base is None:
            return None
        cap_ratio = (cap / Decimal("100")) if cap is not None else None
        if order.trade_type == TradeType.BUY:
            if limit_up:
                price = Decimal(str(limit_up)) - margin
            elif cap_ratio is not None:
                price = base * (Decimal("1") + cap_ratio)
            else:
                price = base
            if cap_ratio is not None:
                price = min(price, base * (Decimal("1") + cap_ratio))
        else:
            if limit_down:
                price = Decimal(str(limit_down)) + margin
            elif cap_ratio is not None:
                price = base * (Decimal("1") - cap_ratio)
            else:
                price = base
            if cap_ratio is not None:
                price = max(price, base * (Decimal("1") - cap_ratio))
        price = price.quantize(tick, rounding=ROUND_HALF_UP)
        return price if price > 0 else None

    def external_signal_status(self) -> Dict:
        """外部信号链路运行态（只读，随 GET 会话详情返回 signal_source）。

        接线生效判据（三项同时满足）：enabled=true、path_exists=true、
        formula_names 非空；运行判据：consumed_count 增长 / cursor_time 前移
        （文件在长但 consumed_count 不动 = 行未匹配公式名或被 lookback 挡住）。
        """
        src = self._signal_source
        if src is None:
            return {"enabled": False}
        return {
            "enabled": True,
            "path": src.path,
            "path_exists": os.path.isfile(src.path),
            "formula_names": sorted(src.formula_names),
            "poll_interval_seconds": self._signal_poll_interval,
            "daily_dedup": self._ext_daily_dedup,
            "cursor_time": (
                src.last_read_time.strftime("%Y-%m-%d %H:%M")
                if src.last_read_time else None),
            "cursor_rows": src.cursor_rows,
            "consumed_count": self._ext_consumed_count,
            "last_consumed_at": (
                self._ext_last_consumed_at.strftime("%Y-%m-%d %H:%M:%S")
                if self._ext_last_consumed_at else None),
            "verify_done_date": (
                self._ext_verify_done_date.isoformat()
                if self._ext_verify_done_date else None),
            "verify_time": "%02d:%02d" % _EXTERNAL_VERIFY_TIME,
        }

    def _tick_external_signals(self) -> None:
        """外部信号注入轮（由独立 _signal_loop 调用，默认 5s 一拍）。

        ExternalSignalFileSource 时间窗口增量读取预警文件（时间戳游标 +
        已消费行数 + lookback 窗口——通达信启动补齐的历史信号在源内过滤），
        逐条 _process_external_signal 注入；单条失败不阻断其余信号与主循环。
        源未启用（None）直接返回，行为不变。
        """
        if self._signal_source is None:
            return
        # 跨日重置（audit Fix1）：now_shanghai 日期变更 → reset_daily()（游标
        # 归位当前时间）+ 清空方向去重集合，同代码次日买卖两方向都可再触发。
        today = now_shanghai().date()
        if self._ext_sig_last_date != today:
            self._signal_source.reset_daily()
            self._ext_seen.clear()
            self._ext_gate_retries.clear()
            self._ext_sig_last_date = today
            logger.info(
                "external signal source reset for new day %s (session %s)",
                today, self.session_id)
        try:
            signals = self._signal_source.read_new_signals()
        except Exception:  # noqa: BLE001 — 读文件异常不阻断主循环
            logger.exception(
                "external signal read error (session %s)", self.session_id)
            return
        for sig in signals:
            try:
                self._process_external_signal(sig)
                self._ext_consumed_count += 1
                self._ext_last_consumed_at = now_shanghai()
            except Exception:  # noqa: BLE001 — 单条信号失败不阻断其余信号
                logger.exception(
                    "external signal process error (session %s)", self.session_id)
        # P1-5（2026-12-24）：本轮被丢弃的行（lookback 挡掉的 stale / 不可解析的
        # not_read）留台账 + 计数，面板「今日丢弃 N 条」据此展示；只写观测，任何
        # 失败都不得影响交易链路。
        self._flush_dropped_external_signals()
        # XB-2：未绑定公式告警（仅配置了外部信号绑定的会话生效）
        self._flush_unmatched_external_signals()

    def _flush_dropped_external_signals(self) -> None:
        """P1-5：把源本轮丢弃的预警行写台账（stale / not_read）并节流告警。

        只做观测：写 live_external_signals（新状态值，无需迁移）+ 每交易日一条
        汇总 WARNING/risk 事件；失败只记日志。绝不改变信号是否消费的判定。
        """
        try:
            dropped = list(getattr(self._signal_source, "last_dropped", None) or [])
        except Exception:  # noqa: BLE001
            return
        if not dropped:
            return
        by_status: Dict[str, int] = {}
        for row in dropped:
            status = str(row.get("drop_reason") or "not_read")
            by_status[status] = by_status.get(status, 0) + 1
            try:
                record_dropped(
                    self._db_session_factory, self.session_id, row,
                    status=status,
                    reason=DROP_REASON_TEXT.get(status, "被丢弃的预警行"))
            except Exception:  # noqa: BLE001 — 留档失败不影响交易
                logger.debug("dropped external signal persist failed",
                             exc_info=True)
        today = now_shanghai().date()
        key = (today, tuple(sorted(by_status.items())))
        if key in self._ext_dropped_noted:
            return
        self._ext_dropped_noted.add(key)
        detail = "、".join("%s=%d" % (k, v) for k, v in sorted(by_status.items()))
        message = (
            "外部信号本轮丢弃 %d 条（%s）：stale=晚到行超过 lookback 新鲜度窗口、"
            "not_read=行不可解析（编码/列数/时间格式）。丢弃行已留台账"
            "（live_external_signals，status=stale/not_read），可在外部信号面板"
            "查看「今日丢弃」。"
            % (sum(by_status.values()), detail))
        logger.warning("[external-signal] %s (session %s)", message, self.session_id)
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "external_signal_dropped",
            "action": "drop",
            "rule": "external_signal_dropped_rows",
            "message": message,
        })

    # ------------------------------------------------------------------
    # XB-2：外部信号显式绑定（来源=外部文件的公式 × 专用子策略）
    # ------------------------------------------------------------------
    def external_bindings(self) -> List[dict]:
        """本会话的外部信号绑定清单（只读；无绑定返回 []）。

        绑定 = 策略的公式标了「来源=外部文件」（formula.engine=external，装配时
        写入 ctx.signal_source）。未配置绑定时返回空，所有判定退化为改动前行为。
        """
        out: List[dict] = []
        for port in self.portfolios:
            for ctx in port.strategies:
                if getattr(ctx, "signal_source", "") != EXTERNAL_SOURCE:
                    continue
                if not ctx.formula_name:
                    continue
                out.append({
                    "strategy_id": ctx.strategy_id,
                    "portfolio_id": port.portfolio_id,
                    "formula_name": ctx.formula_name,
                    "direction": "buy",
                    "period": ctx.period,
                })
        return out

    def _binding_targets(self, formula_name: str) -> List[tuple]:
        """按公式名取绑定目标（绑定模式下只认 external 策略）。"""
        return [
            (port, ctx)
            for port in self.portfolios
            for ctx in port.strategies
            if getattr(ctx, "signal_source", "") == EXTERNAL_SOURCE
            and ctx.formula_name and ctx.formula_name == formula_name
        ]

    @staticmethod
    def _ext_common_strategy_id(contexts) -> Optional[int]:
        """一组策略的归属 strategy_id：唯一 → 该 id；多个/空 → None。

        台账只写不读（分槽第 1+2 步）：同槽多策略共用一行时无法归属单一策略，
        写 NULL 比随便挑一个更诚实；第三步按策略拆槽后这里恒为具体 id。
        """
        sids = {int(ctx.strategy_id) for ctx in contexts}
        return sids.pop() if len(sids) == 1 else None

    def _ext_slot_read_strategy_id(
            self, strategy_id: Optional[int]) -> Optional[int]:
        """台账读键的 strategy_id（分槽第三步骨架，**当前不生效**）。

        开关 ``tq_trade.external_slot_per_strategy`` 默认 False → 恒返回 None：
        ``trigger_status`` / ``touch_slot`` / ``record_trigger`` 的查询**只用
        旧键**（会话+代码+交易日+方向+公式/周期），连存量 strategy_id 为 NULL
        的行也能正常命中判重，行为与改动前逐字一致。True（第三步启用后）才
        追加 strategy_id 过滤，实现按策略分槽。本轮不切换默认值。
        """
        if not self._ext_slot_per_strategy:
            return None
        return strategy_id

    def _note_unbound_formula(self, formula_name: str, symbol: str) -> bool:
        """未绑定公式告警（每公式每交易日一次 + risk 事件）；返回是否新发。"""
        key = (formula_name, now_shanghai().date())
        if key in self._ext_unbound_noted:
            return False
        self._ext_unbound_noted.add(key)
        bindings = self.external_bindings()
        message = (
            "外部信号丢弃：公式名「%s」未绑定任何外部文件绑定（代码 %s）。"
            "本会话可用绑定：%s。请核对预警公式名与绑定公式名是否一致"
            "（同一公式名挂在两个策略下需用别名区分）；未绑定的行不产生委托。"
            % (formula_name or "—", symbol or "—", bindings_text(bindings)))
        logger.warning("[external-signal] %s (session %s)",
                       message, self.session_id)
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "external_signal_unbound_formula",
            "action": "drop",
            "rule": "external_signal_unbound_formula",
            "code": symbol,
            "message": message,
        })
        return True

    def _flush_unmatched_external_signals(self) -> None:
        """XB-2：文件源本轮「公式名未命中任何配置公式」的行 → 未绑定公式告警。

        只在会话有外部信号绑定时生效（无绑定 = 判定为空，行为与改动前一致）；
        只写 WARNING/risk 事件，不写委托、不改信号消费判定。
        """
        if not self.external_bindings():
            return
        try:
            rows = list(getattr(self._signal_source, "last_unmatched", None) or [])
        except Exception:  # noqa: BLE001 — 观测失败不影响交易
            return
        for row in rows:
            try:
                self._note_unbound_formula(
                    str(row.get("formula_name") or ""),
                    normalize_external_symbol(row.get("code")))
            except Exception:  # noqa: BLE001 — 单行告警失败不阻断其余行
                logger.debug("external unbound formula note failed", exc_info=True)

    def _process_external_signal(self, sig: dict, source: str = "file"):
        """单条外部信号注入入口：与主循环 _handle_bar 互斥（RLock，可重入）。

        独立信号线程执行整条处理（读持仓 → 方向去重 → 注入 signal_cache →
        _handle_bar 全套），与主循环 bar 的持仓/信号评估串行，避免并发读写
        组合账本。内部 _handle_bar 再取同一把 RLock 是重入，不额外阻塞。
        返回本条信号的处置结果（工作台手动导入逐行展示用）。
        """
        with self._handle_bar_lock:
            return self._process_external_signal_locked(sig, source=source)

    def _process_external_signal_locked(self, sig: dict, source: str = "file"):
        """单条外部信号注入：公式名匹配策略 → 方向分类/去重 → 合成 bar 注入
        signal_cache → _handle_bar 全套（风控/审批/在途闸/去重与 bar 驱动同链）。

        方向口径（买卖双向放行）：
        - 买入类（OPEN/ADD）：沿用原开仓闸门（资金占比 / max_positions / 单仓
          金额 / 敞口 / 可用现金，一行不改）；满槽或已持仓仍跳过。
        - 卖出类（REDUCE/CLOSE）：不做仓位/资金检查，只受两条硬约束——无持仓
          不卖（不得卖空，本层跳过）与 T+1 实际可用不足拒单（提交链
          LiveT1Checker 强制，不绕过）。
        - 其它 signal_type：不可解析动作，丢弃 + 每 50 条节流告警，绝不猜
          方向、绝不默认成买入。

        分阶段去重（2026-11-30）：信号槽键 = 会话 + 代码 + 交易日 + 方向 +
        周期/公式。未注入前同槽以最新一条为准（价格覆盖，保留首次/末次时间与
        累计次数）；一旦注入，后续同槽触发只留档 `superseded`，绝不重下；新价
        与注入价差超过 max(3 跳, 1%) 只发一次 `external_signal_price_drift`
        告警，绝不追价/撤单。方向不同不合并；同一物理行重复读取不重复处理。
        买入/卖出方向由策略公式信号配置决定（预警文件不含方向列）。

        周期映射：合成 bar 的 period = 目标子策略周期，不会被周期过滤丢弃；
        日内周期信号时间落在盘前/午休/盘后 → 明确拒绝并写原因（gate_blocked）。

        风控护栏：合成 bar 带 `external_signal=True`，Portfolio.on_bar 据此
        `skip_external_risk`——只驱动公式信号，不跑止损/止盈/移动止损（信号价
        可能落后数分钟，避免当天误触）；风控由下一根真实行情 bar 评估。

        预警文件 8 列没有数量/比例列：REDUCE 按清仓执行（signal_cache 以 CLOSE
        覆盖动作，日志 + risk 事件显式标注「未给出比例，按清仓执行」），不静默
        猜一个百分比；CLOSE 恒清仓。

        台账（live_external_signals）：每个出口都写一行「状态 + 原因」，供工作台
        展示解析/拒绝原因；写台账失败只告警，不影响任何交易判定。返回
        ``{"status","direction","reason","order_ids"}`` 供手动导入逐行回传。
        """
        signal_source = self._signal_source
        if signal_source is None:
            return None
        symbol = normalize_external_symbol(sig.get("code"))
        formula_name = sig.get("formula_name") or ""
        bar_time = sig.get("time")
        price = sig.get("price")
        trade_date = (bar_time.date() if isinstance(bar_time, datetime)
                      else now_shanghai().date())

        def _row(status: str, direction: str = "unknown",
                 period: Optional[str] = None, reason: str = "",
                 order_ids=None, slot_id=None, strategy_id=None):
            """写一行台账。``strategy_id`` 只落库（归属），读键仍由开关决定。"""
            try:
                record_trigger(
                    self._db_session_factory, self.session_id, sig,
                    source=source, direction=direction, period=period,
                    status=status, reason=reason, order_ids=order_ids,
                    slot_id=slot_id,
                    strategy_id=self._ext_slot_read_strategy_id(strategy_id),
                    row_strategy_id=strategy_id)
            except Exception:  # noqa: BLE001 — 台账失败绝不影响信号处理
                logger.warning(
                    "external signal record write failed (ignored) session=%s",
                    self.session_id, exc_info=True)
            return {
                "status": status, "direction": direction, "period": period,
                "reason": reason or None, "order_ids": list(order_ids or []),
            }

        if not symbol:
            logger.warning(
                "external signal invalid code %r (session %s)",
                sig.get("code"), self.session_id)
            return _row(
                STATUS_INVALID, reason="代码无效：%r" % (sig.get("code"),))
        # XB-2：绑定模式 = 本会话存在「来源=外部文件」的绑定。绑定模式下只认
        # 绑定策略（同一公式名挂在两个策略下已在校验层拒绝），未命中按
        # 「未绑定公式」告警；无绑定的会话沿用原口径（行为逐字不变）。
        bindings = self.external_bindings()
        binding_mode = bool(bindings)
        targets = (
            self._binding_targets(formula_name) if binding_mode
            else [
                (port, ctx)
                for port in self.portfolios
                for ctx in port.strategies
                if ctx.formula_name and ctx.formula_name == formula_name
            ]
        )
        if not targets and binding_mode:
            self._note_unbound_formula(formula_name, symbol)
            logger.info(
                "external signal dropped (unbound formula): %s %s formula=%s "
                "(session %s)", symbol, sig.get("time"), formula_name,
                self.session_id)
            return _row(
                STATUS_UNBOUND,
                reason="公式名「%s」未绑定任何外部文件绑定（可用绑定：%s）"
                       % (formula_name, bindings_text(bindings)))
        if not targets:
            # P1-5（2026-12-24）：公式名不匹配此前只有 INFO 日志、零痕迹；现聚合
            # 成每公式每交易日一条 WARNING + risk 事件（说明可用公式名集合），
            # 台账仍按行落 no_strategy（不改「不产生委托」的判定）。
            known = sorted({c.formula_name for p in self.portfolios
                            for c in p.strategies if c.formula_name})
            key = (formula_name, now_shanghai().date())
            if key not in self._ext_formula_mismatch_noted:
                self._ext_formula_mismatch_noted.add(key)
                message = (
                    "外部信号丢弃：公式名「%s」未匹配本会话任何策略（可用：%s）。"
                    "请核对预警公式名与策略公式名是否一致；不匹配的行不产生委托。"
                    % (formula_name, ",".join(known) if known else "（本会话无公式名）"))
                logger.warning("[external-signal] %s (session %s, code=%s)",
                               message, self.session_id, symbol)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "gate": "external_signal_formula_mismatch",
                    "action": "drop",
                    "rule": "external_signal_formula_mismatch",
                    "code": symbol,
                    "message": message,
                })
            logger.info(
                "external signal dropped (no matching strategy): %s %s "
                "formula=%s (session %s)",
                symbol, sig.get("time"), formula_name, self.session_id)
            return _row(
                STATUS_NO_STRATEGY,
                reason="公式名「%s」未匹配本会话任何策略" % formula_name)
        # 归属过滤（0011 接线）：会话/组合策略股票池不含该代码 → 不产生委托，
        # 并留 INFO 痕迹（不是静默丢弃）。卖出侧例外：只要该策略实际持有，池外
        # 也允许卖出（时点池把股票移出后不能把已有持仓锁死）。
        any_pool = any(
            ctx.stock_pool is None or symbol in ctx.stock_pool
            for _, ctx in targets)
        any_holding = any(
            ctx.positions.get(symbol) is not None
            and ctx.positions[symbol].quantity > 0
            for _, ctx in targets)
        if not any_pool and not any_holding:
            logger.info(
                "external signal out of scope (not in session stock pools, no "
                "holding): %s %s formula=%s (session %s)",
                symbol, sig.get("time"), formula_name, self.session_id)
            return _row(
                STATUS_OUT_OF_SCOPE,
                reason="代码不在本会话任何目标策略股票池内，且无持仓",
                strategy_id=self._ext_common_strategy_id(
                    ctx for _p, ctx in targets))
        # 逐目标策略按方向拆分公式信号配置（未知动作忽略 + 节流告警）。
        # 分阶段去重（2026-11-30）：槽 = 会话+代码+交易日+方向+周期/公式；
        # 未注入前同槽以最新一条为准，已注入后同槽只留档（superseded）。
        entries = []  # (port, ctx, direction, cfgs)
        notes: list = []
        has_buy_possible = has_sell_possible = False
        for port, ctx in targets:
            buy_cfgs, sell_cfgs = [], []
            for cfg in ctx.formula_signals:
                sig_type = cfg.get("signal_type")
                if sig_type in _BUY_SIGNAL_TYPES:
                    buy_cfgs.append(cfg)
                elif sig_type in _SELL_SIGNAL_TYPES:
                    sell_cfgs.append(cfg)
                else:
                    self._warn_unparseable_action(symbol, sig_type, formula_name)
            if (binding_mode
                    and getattr(ctx, "signal_source", "") == EXTERNAL_SOURCE):
                # 绑定 v1 只有买入语义：公式若配了 REDUCE/CLOSE，一律不注入，
                # 卖出一律走子策略既有风控（止损/止盈/移动止损/退出模式）。
                if sell_cfgs and (ctx.strategy_id, "sell") not in \
                        self._ext_binding_sell_noted:
                    self._ext_binding_sell_noted.add((ctx.strategy_id, "sell"))
                    logger.warning(
                        "[external-signal] 策略 %s 的外部信号绑定只允许买入语义，"
                        "已忽略 REDUCE/CLOSE 配置（卖出一律走子策略风控）"
                        "（session %s）", ctx.strategy_id, self.session_id)
                sell_cfgs = []
            held_pos = ctx.positions.get(symbol)
            holding = held_pos is not None and held_pos.quantity > 0
            in_pool = ctx.stock_pool is None or symbol in ctx.stock_pool
            # 买入必须池内；卖出只要实际持有（池外老持仓照样能卖）
            if in_pool and buy_cfgs and not holding:
                entries.append((port, ctx, "buy", buy_cfgs))
                has_buy_possible = True
            elif in_pool and buy_cfgs and holding:
                has_buy_possible = True
                add_cfgs = [c for c in buy_cfgs
                            if c.get("signal_type") == SignalType.ADD]
                if add_cfgs:
                    # 已持仓：只注入配置为 ADD 的加仓信号（OPEN 不重复开仓）；
                    # ADD 的数量/回撤阈值/max_add_count 由 Portfolio._signal_to_order
                    # 既有规则计算，资金审批照常。
                    entries.append((port, ctx, "buy", add_cfgs))
                    notes.append(
                        "策略%s已持有该股：仅注入 ADD 加仓（OPEN 不重复开仓）"
                        % ctx.strategy_id)
                else:
                    notes.append(
                        "策略%s已持有该股（OPEN 不重复开仓；配置 ADD 可加仓）"
                        % ctx.strategy_id)
            if sell_cfgs:
                has_sell_possible = True
                if holding:
                    entries.append((port, ctx, "sell", sell_cfgs))
                else:
                    notes.append("策略%s无持仓（不得卖空）" % ctx.strategy_id)
        if not entries:
            logger.info(
                "external signal not injected (no executable direction): %s %s "
                "(session %s)", symbol, sig.get("time"), self.session_id)
            targets_strategy_id = self._ext_common_strategy_id(
                ctx for _p, ctx in targets)
            if has_sell_possible and not any_holding and not has_buy_possible:
                return _row(
                    STATUS_NO_POSITION,
                    reason="卖出类信号但本会话无该股持仓（不得卖空）",
                    strategy_id=targets_strategy_id)
            return _row(
                STATUS_GATE_BLOCKED,
                reason="；".join(dict.fromkeys(notes)) or "闸门拦截，未注入",
                strategy_id=targets_strategy_id)
        # 按 (周期, 方向) 分组 = 信号槽；同组多策略共用一个槽、一次注入。
        groups: dict = {}
        for port, ctx, direction, cfgs in entries:
            groups.setdefault((ctx.period, direction), []).append(
                (port, ctx, cfgs))
        results: list = []
        for (period, direction), items in groups.items():
            # 台账归属策略（只写不读）：组内策略唯一 → 该 id，多策略共槽 → NULL。
            # 注意：它只作为新行的 strategy_id 落库；**判重/槽锁仍按旧键**。
            group_strategy_id = self._ext_common_strategy_id(
                ctx for _p, ctx, _c in items)
            # 同一行被重复读取（文件未变/源重复投递）：不重复处理、不重复计数。
            dup_status = trigger_status(
                self._db_session_factory, self.session_id, sig, period,
                direction,
                strategy_id=self._ext_slot_read_strategy_id(group_strategy_id))
            slot = touch_slot(
                self._db_session_factory, self.session_id,
                symbol=symbol, trade_date=trade_date, direction=direction,
                formula_name=formula_name, period=period,
                signal_time=bar_time, price=price,
                count_trigger=dup_status is None,
                strategy_id=self._ext_slot_read_strategy_id(group_strategy_id),
                slot_strategy_id=group_strategy_id,
            )
            slot_id = (slot or {}).get("id")
            if dup_status in (STATUS_INJECTED, STATUS_SUPERSEDED):
                reason = ("重复读取同一行（同槽同分钟，原状态 %s），本次不重复"
                          "处理；台账已保留首次结果" % dup_status)
                logger.info(
                    "external signal duplicate row ignored: %s %s dir=%s "
                    "formula=%s (session %s)", symbol, bar_time, direction,
                    formula_name, self.session_id)
                results.append(_row(dup_status, direction, period, reason,
                                    slot_id=slot_id,
                                    strategy_id=group_strategy_id))
                continue
            already_injected = bool(
                slot and slot.get("status") == SLOT_INJECTED
                and self._ext_daily_dedup)
            # 同槽已注入后，若已实际清仓（止盈/止损卖出成交）且无在途买单，
            # 允许当日再次入场；仍持仓/买单在途则继续只留档 superseded 防重复。
            reentry = bool(
                already_injected and direction == "buy"
                and self._external_reentry_allowed(items, symbol))
            if already_injected and reentry:
                logger.info(
                    "external signal re-entry allowed after prior position/"
                    "buy cleared: %s %s dir=%s formula=%s slot=%s (session %s)",
                    symbol, bar_time, direction, formula_name, slot_id,
                    self.session_id)
            elif already_injected:
                # 已注入：绝不重下、绝不追价、绝不撤单，只更新末次时间/次数
                injected_price = slot.get("injected_price")
                reason = "同槽已于 %s 注入（注入价 %s），本次只留档不重下" % (
                    (slot.get("last_time") or bar_time).strftime("%H:%M"),
                    injected_price if injected_price is not None else "—")
                drift = self._note_external_price_drift(
                    slot_id, symbol, formula_name, injected_price, price)
                if drift:
                    reason += "；新价偏离已注入价超过 max(3 跳, 1%%)，已发价格漂移告警"
                logger.info(
                    "external signal superseded: %s %s dir=%s formula=%s "
                    "slot=%s (session %s)", symbol, bar_time, direction,
                    formula_name, slot_id, self.session_id)
                res = _row(STATUS_SUPERSEDED, direction, period, reason,
                           slot_id=slot_id, strategy_id=group_strategy_id)
                results.append(res)
                continue
            # P0-1：上一轮「注入后零委托」的重试次数已达上限 → 当日不再重复驱动
            # _handle_bar（避免同一槽无资金也每 5s 空转），只把原因留在台账。
            attempts = int(self._ext_gate_retries.get(slot_id, 0)) if slot_id else 0
            if attempts >= _EXTERNAL_GATE_RETRY_LIMIT:
                reason = (
                    "注入后零委托（资金/审批/在途闸拦截）已重试 %d 次，本槽当日"
                    "不再重试；上次原因：%s"
                    % (attempts, (slot or {}).get("reason") or "未记录"))
                mark_slot_status(
                    self._db_session_factory, slot_id, "pending", reason)
                logger.warning(
                    "external signal gate retry exhausted: %s %s dir=%s slot=%s "
                    "(session %s)", symbol, bar_time, direction, slot_id,
                    self.session_id)
                results.append(_row(STATUS_GATE_BLOCKED, direction, period,
                                    reason, slot_id=slot_id,
                                    strategy_id=group_strategy_id))
                continue
            # 规范 2026-11-23：1w/1mon 的外部预警信号不得进入下单链。
            if period in ps.DYNAMIC_PERIODS:
                alert_only = False
                for port, ctx, cfgs in items:
                    outs = []
                    for cfg in cfgs:
                        if (direction == "sell"
                                and cfg.get("signal_type") == SignalType.REDUCE):
                            outs.append({
                                "name": cfg["signal_name"], "value": 1,
                                "signal_type": SignalType.CLOSE.value,
                            })
                        else:
                            outs.append({"name": cfg["signal_name"], "value": 1})
                    period_bar = BarEvent(
                        stocks={symbol: {
                            "open": price, "high": price, "low": price,
                            "close": price, "volume": 0,
                        }},
                        bar_time=bar_time,
                        period=ctx.period,
                        external_signal=True,
                    )
                    self.signal_cache[(ctx.strategy_id, symbol, bar_time)] = outs
                    if (ps.is_dynamic(ctx.period, self._period_signal_mode_cfg)
                            and self._signal_monitor is not None):
                        self._handle_period_alert(port, period_bar)
                        alert_only = True
                        logger.info(
                            "external period signal alert-only (dynamic): %s %s "
                            "period=%s (session %s)",
                            symbol, bar_time, ctx.period, self.session_id)
                    else:
                        logger.info(
                            "external period signal ignored (period_close "
                            "requires period-end bar): %s %s period=%s "
                            "(session %s)",
                            symbol, bar_time, ctx.period, self.session_id)
                if alert_only:
                    mark_slot_status(
                        self._db_session_factory, slot_id, "alert_only",
                        "1w/1mon 外部信号只进预警，不下单")
                    res = _row(STATUS_ALERT_ONLY, direction, period,
                               "1w/1mon 外部信号只进预警，不下单", slot_id=slot_id,
                               strategy_id=group_strategy_id)
                else:
                    mark_slot_status(
                        self._db_session_factory, slot_id, "pending",
                        "1w/1mon period_close 模式：非周期末信号忽略")
                    res = _row(
                        STATUS_PERIOD_IGNORED, direction, period,
                        "1w/1mon period_close 模式：非周期末信号忽略（不交易）",
                        slot_id=slot_id, strategy_id=group_strategy_id)
                results.append(res)
                continue
            # 周期映射：bar.period 直接取目标子策略周期（30m 组合收到 1m/level2
            # 公式信号也按 30m 注入），不经过周期过滤；唯一例外是日内周期的
            # 可下单时段闸——信号时间落在盘前/午休/盘后时明确拒绝并写原因。
            if (period not in self._DAILY_PERIODS
                    and not self._trading_allowed_for(bar_time, period)):
                block_reason = (
                    "信号时间 %s 不在该周期可下单时段（日内周期仅 "
                    "09:30–11:30 / 13:00–15:00），本行不交易"
                    % bar_time.strftime("%H:%M"))
                logger.info(
                    "external signal skip: %s %s period=%s outside intraday "
                    "session (session %s)", symbol, bar_time, period,
                    self.session_id)
                mark_slot_status(
                    self._db_session_factory, slot_id, "pending", block_reason)
                results.append(_row(
                    STATUS_GATE_BLOCKED, direction, period, block_reason,
                    slot_id=slot_id, strategy_id=group_strategy_id))
                continue
            # 买入类原闸门（一行不改）：槽位口径同 _submit_one_order。
            allowed_items = []
            for port, ctx, cfgs in items:
                if direction == "buy":
                    # ADD 加仓不占新槽位（已持仓本就占一名额），不受 max_positions
                    # 满槽闸拦截；仅 OPEN/新开仓受槽位上限约束。
                    is_add_only = bool(cfgs) and all(
                        c.get("signal_type") == SignalType.ADD for c in cfgs)
                    if is_add_only:
                        allowed_items.append((port, ctx, cfgs))
                        continue
                    held_count = self._platform_held_count(ctx)
                    pos_limit = self._slot_limit(port, ctx)
                    # 等权模式：不设持仓上限，跳过外部信号槽位闸
                    if (not getattr(ctx, "unlimited_equal_weight_enabled", False)
                            and pos_limit is not None
                            and held_count >= pos_limit):
                        logger.info(
                            "external signal skip: strategy %s max_positions "
                            "full (%d/%d) (session %s)", ctx.strategy_id,
                            held_count, pos_limit, self.session_id)
                        notes.append("策略%s槽位已满(%d/%d)"
                                     % (ctx.strategy_id, held_count, pos_limit))
                        continue
                allowed_items.append((port, ctx, cfgs))
            if not allowed_items:
                block_reason = "；".join(dict.fromkeys(notes)) or "闸门拦截，未注入"
                mark_slot_status(
                    self._db_session_factory, slot_id, "pending", block_reason)
                results.append(_row(
                    STATUS_GATE_BLOCKED, direction, period, block_reason,
                    slot_id=slot_id, strategy_id=group_strategy_id))
                continue
            reduce_ratio = (
                allowed_items[0][1].reduce_position_ratio
                if allowed_items and direction == "sell" else None)
            reduce_noted = False
            # 按组合聚合：同组合所有目标策略的 signal_cache 先全部写好，再只调一次
            # _handle_bar（否则逐策略调用会让先注入策略的信号在后续组合遍历中被
            # 重复评估，只靠同 bar 去重拦下，多出 bar_processed 拦截事件）。
            by_port: dict = {}
            for port, ctx, cfgs in allowed_items:
                outputs = []
                for cfg in cfgs:
                    if (direction == "sell"
                            and cfg.get("signal_type") == SignalType.REDUCE
                            and not reduce_noted):
                        # 预警文件无比例列：按策略默认 reduce_position_ratio 减仓
                        # （不再覆盖 CLOSE；信号类型保持配置的 REDUCE）。
                        reduce_noted = True
                        logger.info(
                            "external REDUCE uses strategy reduce_position_ratio=%s: "
                            "%s formula=%s signal=%s (session %s)",
                            reduce_ratio, symbol, formula_name,
                            cfg["signal_name"], self.session_id)
                    outputs.append({"name": cfg["signal_name"], "value": 1})
                self.signal_cache[(ctx.strategy_id, symbol, bar_time)] = outputs
                by_port.setdefault(port.portfolio_id, (port, []))[1].append(ctx)
            for _, (port, _ctxs) in by_port.items():
                bar = BarEvent(
                    stocks={symbol: {
                        "open": price, "high": price, "low": price,
                        "close": price, "volume": 0,
                    }},
                    bar_time=bar_time,
                    period=period,
                    external_signal=True,
                )
                self._handle_bar(port, bar)
            order_ids = query_orders_for_signal(
                self._db_session_factory, self.session_id, symbol, bar_time)
            if not order_ids:
                # P0-1（2026-12-24）：注入后必须核对「真的落了委托」。此前无条件
                # mark_slot_injected，资金不足/审批拦截/在途闸把单全丢了仍然写
                # 「已注入」并占满槽位——台账 17 条 injected、/order 0 次。真实
                # 原因（资金不足跳过等）只躺在 live_decision_events 里。
                block_reason = self._external_gate_block_reason(symbol, bar_time)
                attempts = int(self._ext_gate_retries.get(slot_id, 0)) + 1 \
                    if slot_id else 1
                if slot_id:
                    self._ext_gate_retries[slot_id] = attempts
                left = max(0, _EXTERNAL_GATE_RETRY_LIMIT - attempts)
                reason = "未产生委托（%s）；槽保持 pending" % block_reason
                if left:
                    reason += "，资金/审批放行后同槽新触发可再重试 %d 次" % left
                else:
                    reason += "，已达重试上限 %d 次，本槽当日不再重试" \
                        % _EXTERNAL_GATE_RETRY_LIMIT
                if notes:
                    reason += "；跳过：" + "；".join(dict.fromkeys(notes))
                mark_slot_status(
                    self._db_session_factory, slot_id, "pending", reason)
                logger.warning(
                    "external signal not injected (no order): %s %s dir=%s "
                    "formula=%s period=%s reason=%s (session %s)",
                    symbol, bar_time, direction, formula_name, period,
                    block_reason, self.session_id)
                results.append(_row(
                    STATUS_GATE_BLOCKED, direction, period, reason,
                    slot_id=slot_id, strategy_id=group_strategy_id))
                continue
            reason = ("已注入交易链路（方向 %s，实际产生 %d 笔委托；后续仍受"
                      "资金/审批/在途/T+1 等闸门约束）"
                      % (direction, len(order_ids)))
            if notes:
                reason += "；跳过：" + "；".join(dict.fromkeys(notes))
            mark_slot_injected(
                self._db_session_factory, slot_id, price, now_shanghai(),
                reason=reason)
            self._ext_gate_retries.pop(slot_id, None)
            logger.info(
                "external signal inject: %s %s price=%s formula=%s dir=%s "
                "period=%s -> %d strategy instance(s), %d order(s) (session %s)",
                symbol, bar_time, price, formula_name, direction, period,
                len(allowed_items), len(order_ids), self.session_id)
            results.append(_row(
                STATUS_INJECTED, direction, period, reason,
                order_ids=order_ids, slot_id=slot_id,
                strategy_id=group_strategy_id))
        if not results:
            return None
        if len(results) == 1:
            return results[0]
        first = dict(results[0])
        first["also"] = results[1:]
        return first

    def _external_gate_block_reason(self, symbol: str, bar_time) -> str:
        """注入后零委托的真实原因：优先本 bar 的决策事件，退化到通用口径。"""
        try:
            msgs = latest_block_reasons(
                self._db_session_factory, self.session_id, symbol, bar_time)
        except Exception:  # noqa: BLE001 — 观测查询失败不得影响台账写入口径
            msgs = []
        if msgs:
            return "；".join(msgs[:3])
        return "提交链未产生委托（资金/审批/在途/T+1 闸门拦截，详见决策事件）"

    def _external_reentry_allowed(self, items, symbol: str) -> bool:
        """已注入的同槽买信号是否可当日重新入场（前次仓位已清且无在途买单）。

        需同时满足：
        - 目标策略当前无该股持仓；
        - 无该股在途买单（_pending_orders）与 deferred 队列买单；
        - 当日存在已成交卖单（止盈/止损/清仓的实际清仓证据）。
        任一不满足 → 仍按 superseded 只留档不重下；查询失败按不允许处理（保守）。
        """
        sids = set()
        try:
            for _port, ctx, _cfgs in items:
                sids.add(ctx.strategy_id)
                pos = ctx.positions.get(symbol)
                if pos is not None and pos.quantity > 0:
                    return False
            with self._book_lock:
                for lo in self._pending_orders.values():
                    if (getattr(lo, "stock_code", None) == symbol
                            and getattr(lo, "strategy_id", None) in sids
                            and _is_buy_trade_type(
                                getattr(lo, "trade_type", ""))):
                        return False
            for o in self._signal_bar_deferred:
                if (getattr(o, "stock_code", None) == symbol
                        and getattr(o, "strategy_id", None) in sids
                        and _is_buy_trade_type(
                            getattr(o, "trade_type", ""))):
                    return False
            db = self._db_session_factory()
            try:
                row = (
                    db.query(LiveOrder.id)
                    .filter(
                        LiveOrder.live_session_id == self.session_id,
                        LiveOrder.strategy_id.in_(sids),
                        LiveOrder.stock_code == symbol,
                        LiveOrder.trade_type == "sell",
                        LiveOrder.status == "filled",
                    )
                    .first()
                )
                return row is not None
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 证据查询失败保守按不允许
            logger.warning(
                "external signal re-entry check failed (treat as superseded): "
                "%s (session %s)", symbol, self.session_id, exc_info=True)
            return False

    def _note_external_price_drift(
        self, slot_id, symbol: str, formula_name: str,
        injected_price, new_price,
    ) -> bool:
        """已注入槽的新价偏离超过 max(3 跳, 1%) → 告警一次（不追价、不撤单）。

        返回 True 表示本次确实发出了告警（供台账原因文案）。
        """
        try:
            base = (injected_price if injected_price is not None
                    else Decimal(str(new_price)))
            new = Decimal(str(new_price)) if new_price is not None else base
            step = tick_size(symbol) or Decimal("0.01")
            threshold = max(step * 3, base * Decimal("0.01"))
            if abs(new - base) <= threshold:
                return False
        except Exception:  # noqa: BLE001 — 展示/告警判定失败不阻断
            return False
        if not claim_drift_alert(self._db_session_factory, slot_id, new_price):
            return False
        msg = (
            "外部信号价格漂移：%s formula=%s 已注入价 %s，同槽新触发价 %s，"
            "偏离超过 max(3 跳, 1%%)；平台不追价、不撤单，已注入委托保持不变"
            % (symbol, formula_name, base, new))
        logger.warning("%s (session %s)", msg, self.session_id)
        self._emit("risk", {
            "rule": "external_signal_price_drift",
            "stock_code": symbol,
            "formula_name": formula_name,
            "injected_price": str(base),
            "new_price": str(new),
            "message": msg,
        })
        return True

    def _warn_unparseable_action(
        self, symbol: str, signal_type, formula_name: str
    ) -> None:
        """不可解析动作（未知 signal_type）告警：每 50 条 warning 一次。"""
        self._ext_unparseable_count += 1
        if (self._ext_unparseable_count - 1) % _UNPARSEABLE_WARN_EVERY == 0:
            logger.warning(
                "external signal unparseable action ignored: %s formula=%s "
                "signal_type=%r (warn #%d, every %d) (session %s)",
                symbol, formula_name, signal_type,
                self._ext_unparseable_count, _UNPARSEABLE_WARN_EVERY,
                self.session_id)

    # ------------------------------------------------------------------
    # 外部信号单：工作台手动导入 + 收盘复核（动态 K 线风险）
    # ------------------------------------------------------------------
    def import_external_signals(self, rows: list, source: str = "manual") -> list:
        """工作台手动导入：逐行走同一条注入链（全部闸门不绕过），回传逐行结果。

        前提：本会话必须已配置外部信号文件（signal_file_path）——外部信号模式
        与 TQ 公式模式互斥，未配置时手动注入会与 TQ 公式形成双触发，直接拒绝。
        仅允许盘中调用（由 API 层用 ``_quote_poll_active`` 把关），收盘后导入
        不会产生有效委托。
        """
        if self._signal_source is None:
            return [{
                "status": "rejected",
                "reason": "会话未启用外部信号文件模式（signal_file_path 为空），"
                          "手动导入会与 TQ 公式信号双触发，已拒绝",
            }]
        results: list = []
        for sig in rows or []:
            try:
                res = self._process_external_signal(sig, source=source) or {}
            except Exception as e:  # noqa: BLE001 — 单行失败不阻断其余行
                logger.exception(
                    "manual external signal import error (session %s)",
                    self.session_id)
                res = {"status": "rejected", "reason": "处理异常：%s" % e}
            res = dict(res)
            res.update({
                "code": sig.get("code"), "name": sig.get("name"),
                "formula_name": sig.get("formula_name"),
                "signal_time": (sig.get("time").strftime("%Y-%m-%d %H:%M")
                                if isinstance(sig.get("time"), datetime) else None),
                "price": (str(sig.get("price"))
                          if sig.get("price") is not None else None),
            })
            results.append(res)
        return results

    def preview_external_sizing(self, sig: dict) -> list:
        """只读预演：按组合策略参数估算每行信号的预计股数/占用资金/名额占用。

        与真实下单完全同一套参数与算法（capital_ratio × 组合净值 → 单票仓位比例
        → 100 股整手 → 名额上限），不写任何账本、不产生委托、不占用名额。
        卖出方向按当前策略持仓整数给出预计可卖数量（实际受 T+1 可用与代卖范围
        约束，导入时仍由提交链判定）。会话未运行/无匹配策略时返回空列表。
        """
        symbol = normalize_external_symbol(sig.get("code"))
        formula = sig.get("formula_name")
        try:
            price = Decimal(str(sig.get("price")))
        except (InvalidOperation, TypeError, ValueError):
            return []
        if not symbol or price <= 0:
            return []
        out: list = []
        # XB-2：绑定模式下预演与真实注入同口径（只认 external 绑定策略）
        _binding_mode = bool(self.external_bindings())
        with self._handle_bar_lock:
            for port in self.portfolios:
                for ctx in port.strategies:
                    if ctx.formula_name != formula:
                        continue
                    if _binding_mode and getattr(
                            ctx, "signal_source", "") != EXTERNAL_SOURCE:
                        continue
                    pos = ctx.positions.get(symbol)
                    holding = pos is not None and pos.quantity > 0
                    in_pool = ctx.stock_pool is None or symbol in ctx.stock_pool
                    held_count = self._platform_held_count(ctx)
                    limit = self._slot_limit(port, ctx)
                    lot = 100  # A 股整手（与 Portfolio._lot 同口径）
                    equity = port.total_value(BarEvent(
                        stocks={symbol: {
                            "open": price, "high": price, "low": price,
                            "close": price, "volume": 0,
                        }},
                        bar_time=sig.get("time"), period=ctx.period,
                    ))
                    if port.position_sizing == "fixed":
                        fund = ctx.capital_ratio * port.account.initial_capital
                    else:
                        cap = getattr(port, "equity_cap", None)
                        fund = ctx.capital_ratio * (
                            min(equity, cap) if cap is not None else equity)
                    buy_qty = int(
                        ctx.single_open_ratio * fund / price / lot) * lot
                    sell_qty = int(pos.quantity) if holding else 0
                    row = {
                        "strategy_id": ctx.strategy_id,
                        "portfolio_id": port.portfolio_id,
                        "period": ctx.period,
                        "in_pool": in_pool,
                        "holding": holding,
                        "max_positions": limit,
                        "positions_used": held_count,
                        "strategy_fund": float(fund),
                        "buy_quantity": buy_qty,
                        "buy_amount": float(price * buy_qty),
                        "sell_quantity": sell_qty,
                        "sell_amount": float(price * sell_qty),
                    }
                    if not in_pool and not holding:
                        row["note"] = "池外且无持仓：导入时按 out_of_scope 拒绝"
                    elif in_pool and not holding:
                        if limit is not None and held_count >= limit:
                            row["note"] = "名额已满（%d/%d）：导入时拦截" % (
                                held_count, limit)
                        else:
                            row["note"] = "预计买入 %d 股，占用约 %.2f 元" % (
                                buy_qty, float(price * buy_qty))
                    elif holding:
                        row["note"] = "已持仓：买入类信号不再开仓，卖出按持仓"
                    out.append(row)
        return out

    def _maybe_verify_external_signals(self, now: Optional[datetime] = None) -> None:
        """收盘后复核当日外部信号（日线及以上动态 K 线风险，每日一次）。

        通达信条件预警在盘中取**动态 K 线**，盘中触发的日线信号在收盘后条件可能
        不再成立（信号「消失」）。平台策略：
        - 保留导入台账，绝不因复核失败/消失而撤单或改单；
        - 15:06 后用 TQ 在**已完成日线**上重算同一公式：
          仍触发 → reconfirmed；不再触发 → disappeared 并发 risk 告警；
          取不到数据/公式不可用 → unverified（显式「未裁定」，不静默当通过）；
        - 只复核方向为买/双向的已注入记录（卖出侧同样保留台账，但卖出信号
          消失不改变已生成的卖单——卖单只受风控与 T+1 闸门约束）。
        复核只写台账与事件，不进入任何下单/撤单路径。
        """
        if self._signal_source is None:
            return
        now = now or now_shanghai()
        if (now.hour, now.minute) < _EXTERNAL_VERIFY_TIME:
            return
        today = now.date()
        if self._ext_verify_done_date == today:
            return
        try:
            if not self._calendar.is_trading_day(today):
                return
        except Exception:  # noqa: BLE001 — 日历异常不阻断（下轮重试）
            return
        rows = load_verifiable_slots(
            self._db_session_factory, self.session_id, today)
        if not rows:
            self._ext_verify_done_date = today
            return
        tq_formula = getattr(self, "_tq_formula", None)
        extract = getattr(self.market_data, "_extract_latest_signal", None)
        for row in rows:
            if row.get("verify_status"):
                continue  # 当日已复核过（跨重启重跑时幂等）
            targets = [
                ctx for port in self.portfolios for ctx in port.strategies
                if ctx.formula_name == row["formula_name"]
                and str(getattr(ctx, "period", "")).lower() == "1d"
            ]
            if not targets:
                continue  # 非日线级（30m/60m 等）：不在本复核范围
            ctx = targets[0]
            if getattr(ctx, "signal_source", "") == EXTERNAL_SOURCE:
                # XB-2：来源=外部文件的公式不参与 TQ 重算（无公式可算），
                # 复核结论显式标「未裁定」，不静默按已消失处理。
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_UNVERIFIED,
                    "来源=外部文件的公式不参与收盘重算（未参与计算），未裁定")
                continue
            if tq_formula is None or extract is None:
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_UNVERIFIED,
                    "收盘复核不可用：本通道无 TQ 公式引擎，无法在日线上重算")
                continue
            symbol = normalize_external_symbol(row["code"])
            cfgs = [
                c for c in ctx.formula_signals
                if c.get("signal_name")
                and c.get("signal_type") in (_BUY_SIGNAL_TYPES + _SELL_SIGNAL_TYPES)
            ]
            if not cfgs:
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_UNVERIFIED,
                    "收盘复核不可用：策略未配置可解释的公式信号输出")
                continue
            try:
                from core.tq.gate import P1, tdx_priority
                with tdx_priority(P1):
                    raw = tq_formula.compute(
                        row["formula_name"], "", [symbol], period="1d",
                        count=-1, dividend_type=0)
            except Exception as e:  # noqa: BLE001 — 复核失败只告警
                logger.warning(
                    "external signal verify failed %s %s (session %s): %s",
                    symbol, row["formula_name"], self.session_id, e)
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_UNVERIFIED,
                    "收盘复核取数失败：%s（未裁定，请人工确认）" % e)
                continue
            outputs = extract(raw, symbol)
            if not outputs:
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_UNVERIFIED,
                    "收盘复核无公式输出（数据未落盘或公式不可用，未裁定）")
                continue
            values = {o.get("name"): o.get("value") for o in outputs}
            triggered = False
            for cfg in cfgs:
                value = values.get(cfg.get("signal_name"))
                if value is None:
                    continue
                try:
                    if int(value) >= int(cfg.get("trigger_value", 1) or 1):
                        triggered = True
                        break
                except (TypeError, ValueError):
                    continue
            if triggered:
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_RECONFIRMED,
                    "收盘复核：日线收盘后同公式条件仍成立")
            else:
                last_hit = row.get("last_time")
                msg = (
                    "外部信号收盘复核消失（日线以上动态 K 线风险）：%s %s "
                    "formula=%s，盘中触发但收盘后条件不再成立；"
                    "已导入记录保留，平台不静默撤单，请人工确认是否处理"
                    % (symbol, last_hit, row["formula_name"]))
                logger.warning("%s (session %s)", msg, self.session_id)
                self._emit("risk", {
                    "rule": "external_signal_disappeared",
                    "stock_code": symbol,
                    "formula_name": row["formula_name"],
                    "last_trigger_time": (last_hit.strftime("%Y-%m-%d %H:%M")
                                          if last_hit else None),
                    "message": msg,
                })
                mark_slot_verified(
                    self._db_session_factory, row["id"], STATUS_DISAPPEARED,
                    "收盘后同公式条件不再成立（动态 K 线），记录保留、未撤单，"
                    "请人工确认")
        self._ext_verify_done_date = today
        logger.info(
            "external signal close verification done (session %s, %s): %d row(s)",
            self.session_id, today, len(rows))

    def _sweep_timeout_orders(self, db: Session) -> None:
        """主循环超时收割段（P2 + A-2）：expire 兜底收割 + 超时撤单收割，同块提交。

        C2（终审）：expire 的 remark 兜底回填与 cancel 成功后的即时收割都会
        backfill/apply 持仓现金——与 deals 池 5s 回填真并发，整段（含 commit）
        持 _book_lock 串行化。commit 必须在锁内：后进锁的 deals 回填据此看到
        已提交的终态（filled/partial），不会对同一单重复 backfill/apply。

        批次1 3a：撤单收敛 canceled 后，对开启 requote_enabled 的策略做有限
        追价重下（重下走 _submit_one_order 同款提交链，仍持 _book_lock——
        pending_orders 增删须与 deals 池串行；锁序恒 book_lock → 通道锁，无反向）。
        """
        with self._book_lock:
            self._expire_stale_orders(db)
            # A-2（I-4/C-1）：在途单超时未成交 → 真实撤单（与 expire 同块提交；
            # 配置 cancel_unfilled_minutes<=0 或通道不支持撤单时内部直接跳过）。
            finalized = self._cancel_unfilled_orders(db)
            db.commit()
            # 批次1 3a：对刚收敛 canceled 的超时单做有限追价重下（次数上限兜底）
            if finalized:
                self._requote_after_timeout_cancel(db, finalized)
                db.commit()
                # P1-1（默认关）：提前轮委托残量次日续做——放在 requote 之后，
                # 已追价重下的同单由 `_requote_fired` 排除，绝不重复下单。
                if self._maybe_requeue_advance_residuals(
                        finalized, source="timeout_cancel", db=db):
                    db.commit()
            # 2026-11-26：TDX「已点击发送但委托表始终无单」判 rejected 后补报一次
            # （order 35 事故：该路径不经过撤单收敛，之前完全没有重报）。
            if self._retry_unclaimed_rejections(db) > 0:
                db.commit()

    def _requote_after_timeout_cancel(self, db: Session, finalized: list) -> None:
        """批次1 3a：撤单收敛 canceled 后的有限追价重下（真机安全约束）。

        对本轮带撤单请求标记且收敛为 canceled 的单——两条收敛路径统一进本判定：
        主循环 _cancel_unfilled_orders 返回（委托表消失路径）+ deals 池
        _requote_after_cancel_converged 重查（53/54 终态同步路径，TDX/THS 当日
        委托表保留已撤单，真机主要走这条）；未带标记的单（GUI 手撤/收盘自动撤）
        不在两个入口的收集范围，维持现行为（终态 canceled），不重下：
        - 目标策略 requote_enabled 且 attempts < requote_max_attempts → 构造
          追价 OrderEvent 重下剩余量（quantity = 原量 − 已成交量，=0 不重下；
          price = 原价 ± tick_size，BUY +tick / SELL −tick；涨跌停界内不加校验，
          ENTER 后 THS/TDX 柜台校验兜底）；
        - 重下单 signal_bar_date 置 None（当 bar 走 _submit_one_order 同款提交链，
          不进 deferred 闸门）；
        - 次数记账 self._requote_attempts[(strategy_id, stock_code, signal_name,
          bar_date)]：重下单 attempts = 旧 n + 1（重启清零可接受——上限兜底）；
        - 非 requote 策略 / 超次数 → 维持现行为（终态 canceled），不重下。
        调用点持 _book_lock（pending_orders 增删与 deals 池串行）。
        """
        for lo in finalized:
            if lo.status != "canceled":
                continue  # 残余成交把单补齐（filled）等：非撤单终态不重下
            portfolio = next(
                (p for p in self.portfolios
                 if p.portfolio_id == lo.portfolio_strategy_id),
                None,
            )
            if portfolio is None:
                continue
            ctx = portfolio.find_strategy(lo.strategy_id)
            if ctx is None:
                continue
            # 2026-11-25：风控卖单撤单重下与 requote_enabled 解耦，改由策略级
            # risk_chase_max_attempts（默认 0=不重下）控制；普通单仍走 requote_enabled。
            is_risk_sell = self._is_risk_sell_order(lo)
            if not is_risk_sell and not getattr(ctx, "requote_enabled", False):
                continue
            remaining = int(lo.quantity or 0) - int(lo.filled_quantity or 0)
            if remaining <= 0:
                continue  # 已全部成交（或零量）：无可追
            if lo.signal_type is None:
                # order_id() 需要 signal_type.value；历史 NULL 单跳过重下（保守）
                logger.warning(
                    "requote skip: order %s has NULL signal_type (legacy row)",
                    lo.id,
                )
                continue
            key = (
                lo.strategy_id, lo.stock_code, lo.signal_name or "",
                lo.bar_time.date() if lo.bar_time else None,
            )
            attempts = self._requote_attempts.get(key, 0)
            if is_risk_sell:
                # 2026-12-08：与买单「资金释放补放」同截止（09:40）。风控卖单撤单
                # 重下原本只受次数上限约束、无时间窗，可能拖到收盘才释放资金；
                # 买单补放一旦 09:40 截止就会出现「卖单还在重下、买单已不放」的
                # 继承关系脱钩。到点后不再重下，写审计交回常规 deferred 机制。
                hm_now = (now_shanghai().hour, now_shanghai().minute)
                if hm_now >= self._fund_release_deadline:
                    self._rec_live(
                        "risk_chase_deadline", "skip", portfolio, lo,
                        message=("已过 09:40：风控卖单不再撤单重下，与资金释放"
                                 "补放同截止，避免回款时点不确定"))
                    continue
                max_attempts = int(
                    getattr(ctx, "risk_chase_max_attempts", 0) or 0)
            else:
                max_attempts = int(getattr(ctx, "requote_max_attempts", 2) or 0)
            if attempts >= max_attempts:
                logger.info(
                    "requote skip: order %s %s attempts %d >= max %d (session %s)",
                    lo.id, lo.stock_code, attempts, max_attempts, self.session_id,
                )
                continue
            # 防双触发（只触发一次）：同一收敛单可能同时出现在两条路径（消失 /
            # 53/54 终态）的输入里——按来源单 id 保证一单只判一次；另按
            # (strategy, code, signal, bar_date)+attempts 防同键同次数重复触发。
            fired_key = key + (attempts,)
            fired_order = ("order", lo.id)
            if fired_key in self._requote_fired or fired_order in self._requote_fired:
                logger.info(
                    "requote skip: order %s %s key=%s attempts=%d already fired "
                    "(dedup, session %s)",
                    lo.id, lo.stock_code, key, attempts, self.session_id,
                )
                continue
            step = tick_size(lo.stock_code)
            orig_price = Decimal(str(lo.price)) if lo.price is not None else None
            if orig_price is None:
                continue  # 无原价依据，不盲目追价
            price = (orig_price + step if (lo.trade_type or "").lower() == "buy"
                     else orig_price - step)
            if is_risk_sell:
                # 风控卖单：提交时已按 risk_chase_ticks 让到「触发价 − N 跳」上限，
                # 重下沿用同一价位（不再叠加漂移），并显式夹涨跌停内收 1 跳。
                price = self._clamp_release_price(lo, orig_price)
            # H4 自适应追价：adaptive 模式按最新价追（穿一档），但追价幅度不超过
            # requote_max_slippage_ticks 档，防止行情跳变时变成无限追高/杀跌。
            elif (getattr(ctx, "requote_price_mode", "tick") == "adaptive"):
                price = choose_requote_price(
                    orig_price, step,
                    (lo.trade_type or "").lower() == "buy",
                    self._latest_price_for_requote(lo.stock_code),
                    int(getattr(ctx, "requote_max_slippage_ticks", 5) or 0),
                )
            requote = OrderEvent(
                strategy_id=lo.strategy_id,
                portfolio_id=lo.portfolio_strategy_id,
                stock_code=lo.stock_code,
                trade_type=TradeType(lo.trade_type.upper()),
                signal_type=SignalType(lo.signal_type),
                quantity=remaining,
                price=price,
                bar_time=lo.bar_time,
                signal_name=lo.signal_name or "",
                signal_bar_date=None,  # 追价单当 bar 提交，不进 deferred 闸门
            )
            # H5 进度留痕：追价第几次 + 沿用原子单的拆单分组（若原单是子单）
            requote._requote_attempt = attempts + 1
            if getattr(lo, "split_group", None):
                requote._split_group = lo.split_group
                requote._split_seq = lo.split_seq
                requote._split_total = lo.split_total
            self._requote_attempts[key] = attempts + 1
            self._requote_fired.add(fired_key)
            self._requote_fired.add(fired_order)
            self._rec_live(
                "requote", "submit", portfolio, requote,
                message="撤单追价重下：第 %d/%d 次，%s %s 追价后价格 %s、数量 %d"
                        % (attempts + 1, max_attempts, requote.stock_code,
                           requote.trade_type.value, price, remaining),
            )
            logger.info(
                "requote: order %s timeout-canceled → resubmit %s %s qty=%s "
                "price=%s attempt %d/%d (session %s)",
                lo.id, requote.trade_type.value, requote.stock_code,
                remaining, price, attempts + 1, max_attempts, self.session_id,
            )
            # 重下走与 _handle_bar 相同的提交闸门链（emit_signal=False：非新信号）。
            # _requote 标记豁免「同一根 bar 只下一次单」的持久幂等门：这是同一张单
            # 的加价重报，不是新决策（原单标记仍在，重报不写新标记）。
            requote._requote = True
            self._submit_one_order(db, portfolio, requote, ctx.period, emit_signal=False)
            self._drain_decisions(db, portfolio)

    # /deals 自适应轮询上限（秒）：单轮耗时超过当前间隔时退避，最慢 30s 一轮。
    _DEALS_POLL_MAX_SECONDS = 30.0

    #: 2026-11-26：TDX「已点击发送但委托表始终无此单」的判废标记（非 remark 通道）。
    _UNCLAIMED_REJECT_MARK = "order match timeout:"
    #: 未认领补报的检索时间窗（分钟）：只捞最近判废的单，避免历史残留被反复扫描。
    _UNCLAIMED_RETRY_WINDOW_MIN = 15

    def _unclaimed_retry_max(self) -> int:
        """未认领补报上限（config.tq_trade.unclaimed_retry_max，默认 1；0=关闭）。"""
        try:
            tq = (load_config() or {}).get("tq_trade") or {}
            return max(0, int(tq.get("unclaimed_retry_max", 1)))
        except Exception:  # noqa: BLE001 — 配置异常不得打断主循环
            return 1

    #: 「迟到认领」的排除窗口（小时）：只排除最近这段时间内已认领的柜台委托号。
    _CLAIMED_REF_LOOKBACK_HOURS = 36

    def _claimed_broker_refs(self, db: Session) -> set:
        """已被**任一入口**认领的柜台委托号集合（平台各会话 + 缠论命令单）。

        「迟到认领」（`_adopt_late_broker_order`）只按「代码 + 方向 + 数量 + 柜台
        活单状态」匹配，不认入口；若不先排除别处已认领的 ref，平台会把缠论
        （或其它会话）已经绑定的同一张柜台单再次绑到自己的未认领单上——虚拟账本
        因此多记一笔成交（卖出场景是重复减仓），而真正的未报出单反而没有足迹。

        只读辅助查询，复用调用方会话（两个调用点都在写入之前）；查询失败回滚并
        按空集合处理（退化为旧行为：仍可能认领别处的单，但不会中断交易主链路）。
        """
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            hours=self._CLAIMED_REF_LOOKBACK_HOURS)
        refs: set = set()
        try:
            for (ref,) in (db.query(LiveOrder.order_ref)
                           .filter(LiveOrder.order_ref.isnot(None),
                                   LiveOrder.created_at >= cutoff)
                           .all()):
                text = str(ref or "").strip()
                if text:
                    refs.add(text)
            # 缠论命令单：当日（含仍在途的跨日 pending_send/submitted）拿到委托号
            # 即视为它自己的单，平台侧不得再认领。
            from core.models import ChanOrderSheet
            today = now_shanghai().date()
            rows = (db.query(ChanOrderSheet.order_ref)
                    .filter(
                        ChanOrderSheet.order_ref.isnot(None),
                        or_(ChanOrderSheet.trade_date == today,
                            ChanOrderSheet.status.in_(("submitted", "pending_send"))))
                    .all())
            for (ref,) in rows:
                text = str(ref or "").strip()
                if text:
                    refs.add(text)
        except Exception:  # noqa: BLE001 — 辅助查询失败不得影响交易
            logger.warning("读取已认领柜台委托号失败，按空集合处理（session %s）",
                           self.session_id, exc_info=True)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            refs = set()
        return refs

    def _retry_unclaimed_rejections(self, db: Session) -> int:
        """TDX「已点击发送但委托表未出现」判 expired/rejected 后补报一次（2026-11-26）。

        背景（order 35 事故）：风控卖出 603281 在通达信界面已点「发送」，但该行
        一直待发送、委托表始终无此单；184s 后 expire 判 rejected。该路径既不属于
        「撤单收敛」，也不受 requote_enabled / risk_chase_max_attempts 控制，止损
        因此静默漏执行。本方法补一条独立兜底：

        - 只处理 expire 专属标记 ``order match timeout:`` 的单——判废前
          order_machine 已复核委托表（查询成功且无踪迹）；remark 通道（QMT/掘金）
          不在此列，保持原行为；
        - 单行只补报一次（``_unclaimed_retried`` 按 order id 去重），次数上限
          ``tq_trade.unclaimed_retry_max``（默认 1，0=关闭）；
        - 价格按最新 1m 收盘穿一档（买 +1 tick / 卖 −1 tick）并夹涨跌停，无最新
          价则回退原价——补报必须有成交性，不能把未认领单原价再挂一次；
        - 走与 ``_handle_bar`` 相同的 ``_submit_one_order`` 闸门链
          （emit_signal=False），在途/资金/风控/熔断全部复用。
        """
        limit = self._unclaimed_retry_max()
        if limit <= 0:
            return 0
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            minutes=self._UNCLAIMED_RETRY_WINDOW_MIN)
        rows = (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status == "rejected",
                LiveOrder.error_message.like(self._UNCLAIMED_REJECT_MARK + "%"),
                LiveOrder.created_at >= cutoff,
            )
            .order_by(LiveOrder.id)
            .all()
        )
        # 2026-11-26：补报前必须先认领柜台活单——若真单只是迟到出现
        # （order 35 → 柜台 118693 已报），绑定 ref 回 submitted，
        # 绝不对仍在柜台撮合的单再报一次（双卖红线）。
        # 查询失败 = 无法确认柜台是否已有该单，与 expire 的「查不到≠不存在」
        # 同口径：本轮不补报，等下一轮能查到再说。
        try:
            broker_orders = self._dispatcher.query_orders()
        except Exception as exc:  # noqa: BLE001 — 通道离线/查询异常
            logger.warning(
                "unclaimed-retry: 委托表查询失败（%s），本轮不补报（session %s）",
                exc, self.session_id)
            return 0
        # 已被平台任一单认领的柜台 ref：用于区分「本单迟到成交」与「其他单/手工单」
        # 2026-12-02：扩到**跨入口**（其它平台会话 + 缠论命令单）——一张柜台单只能
        # 属于一个入口，重复认领会把别处的成交算到本单头上（虚拟账本重复记卖出）。
        claimed_refs = self._claimed_broker_refs(db)
        taken_refs: set = set(claimed_refs)
        retried = 0
        for lo in rows:
            if lo.id in self._unclaimed_retried:
                continue
            if self._adopt_late_broker_order(lo, broker_orders, taken_refs):
                taken_refs.add(str(lo.order_ref))
                self._unclaimed_retried.add(lo.id)
                continue
            remaining = int(lo.quantity or 0) - int(lo.filled_quantity or 0)
            if remaining <= 0 or lo.signal_type is None:
                continue
            portfolio = next(
                (p for p in self.portfolios
                 if p.portfolio_id == lo.portfolio_strategy_id), None)
            if portfolio is None:
                continue
            ctx = portfolio.find_strategy(lo.strategy_id)
            if ctx is None:
                continue
            # 补报前最后一道双卖闸：柜台已有同码同向同量、且未被任何平台单认领的
            # 已成交/部成委托 → 极可能是本单迟到落表并已成交，绝不能再报一次。
            orphan = self._unclaimed_filled_orphan(lo, broker_orders, claimed_refs)
            if orphan is not None:
                self._unclaimed_retried.add(lo.id)
                logger.warning(
                    "unclaimed-retry: order %s %s %s 柜台已有同码同向同量成交委托 "
                    "ref=%s 且未被平台认领 → 判定本单已在柜台成交，跳过补报"
                    "（session %s）",
                    lo.id, lo.trade_type, lo.stock_code,
                    orphan.get("order_ref"), self.session_id)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "rule": "unclaimed_orphan_filled",
                    "order_id": lo.id,
                    "stock_code": lo.stock_code,
                    "trade_type": str(lo.trade_type or "").upper(),
                    "quantity": int(lo.quantity or 0),
                    "broker_order_ref": orphan.get("order_ref"),
                    "message": (
                        "委托 %s（%s %s %s 股）判废后柜台出现同码同向同量已成交委托 "
                        "（柜台单号 %s，未经平台认领），已跳过补报避免重复成交；"
                        "请核对柜台成交与持仓后人工补录"
                        % (lo.id, lo.stock_code, str(lo.trade_type or "").upper(),
                           int(lo.quantity or 0), orphan.get("order_ref"))),
                })
                continue
            key = (lo.strategy_id, lo.stock_code, lo.signal_name or "",
                   lo.bar_time.date() if lo.bar_time else None)
            attempts = self._unclaimed_retries.get(key, 0)
            hint_level, hint_text = _unconfirmed_recoverability(
                lo.error_message or "")
            reason_raw = strip_status_markers(lo.error_message or "")[0]
            side = str(lo.trade_type or "").upper()
            now = now_shanghai()
            today = now.date()
            ctx_period = (getattr(ctx, "period", None) or "").lower()
            is_daily = (not ctx_period) or ctx_period in _DAILY_PERIODS
            # 允许重试的当日窗口：日线单只能靠盘前/开盘放行（09:15–09:36）；
            # 分钟单靠下一根 1m bar 放行（09:30–14:57）。窗口外直接判废+告警。
            window_open = (
                _in_clock_window((now.hour, now.minute), ((9, 15), (9, 36)))
                if is_daily else
                _in_clock_window((now.hour, now.minute), _REPLENISH_WINDOW))
            if attempts >= limit:
                self._unclaimed_retried.add(lo.id)
                self._record_unconfirmed_terminal(
                    db, portfolio, lo, attempts + 1,
                    "重试次数已用尽（%d/%d）" % (attempts, limit),
                    hint_level, hint_text)
                continue
            if not window_open:
                self._unclaimed_retried.add(lo.id)
                self._record_unconfirmed_terminal(
                    db, portfolio, lo, attempts + 1,
                    "已过当日重试窗口（%s）" % ("日线 09:15–09:36" if is_daily
                                              else "分钟 09:30–14:57"),
                    hint_level, hint_text)
                continue
            # 2026-12-01：确认失败 = 下单未成功，**不判终态**——回 deferred 等下一个
            # 允许窗口再报；次数随 `deferred_retry:n=` 落库（重启不归零），超上限
            # 才判废并告警。同日重试要求「signal_bar_date 的下一交易日 == 今天」，
            # 故写入前一交易日（盘前放行窗口按此判定 due）。
            count = attempts + 1
            self._unclaimed_retries[key] = count
            self._unclaimed_retried.add(lo.id)
            retry = OrderEvent(
                strategy_id=lo.strategy_id,
                portfolio_id=lo.portfolio_strategy_id,
                stock_code=lo.stock_code,
                trade_type=TradeType(side),
                signal_type=SignalType(lo.signal_type),
                quantity=remaining,
                # 补报价由放行路径按当日开盘价/最新价重定（_refresh_release_price），
                # 这里保留原价占位，不做「价源缺失就静默跳过」的旧行为。
                price=(Decimal(str(lo.price)) if lo.price is not None
                       else Decimal("0")),
                bar_time=lo.bar_time,
                signal_name=lo.signal_name or "",
                # 同日重试：due=今天（盘前/开盘档）；分钟单的 bar 放行按此也不受影响
                signal_bar_date=(today - timedelta(days=1)),
            )
            retry._deferred_row_id = lo.id
            retry._deferred_retry_count = count
            retry._requeued_for_retry = True
            retry._unconfirmed_hint = hint_text
            lo.status = "deferred"
            lo.error_message = ("%s%d; confirm_failed: %s"
                                % (_RETRY_MARKER, count, reason_raw))[:500]
            with self._book_lock:
                self._pending_orders.pop(lo.id, None)
                self._signal_bar_deferred.append(retry)
                db.commit()
            logger.warning(
                "unclaimed-retry: order %s %s %s 确认失败 → 回 deferred "
                "（第 %d/%d 次，%s）(session %s)",
                lo.id, lo.stock_code, lo.trade_type, count, limit,
                hint_text, self.session_id)
            self._rec_live(
                "order_unconfirmed", "requeue", portfolio, retry,
                message=("确认失败=下单未成功：回 deferred 等下一窗口重试"
                         "（第 %d/%d 次；原因：%s；%s）"
                         % (count, limit, reason_raw or "未点击/未见委托行",
                            hint_text)),
            )
            self._emit("risk", {
                "session_id": self.session_id,
                "engine": self._engine_key,
                "gate": "order_unconfirmed",
                "action": "requeue",
                "rule": "confirm_failed_requeue",
                "order_id": lo.id,
                "code": lo.stock_code,
                "side": side,
                "attempt": count,
                "max_attempts": limit,
                "recoverability": hint_level,
                "message": ("确认失败不判废：%s（第 %d/%d 次重试；%s）"
                            % (reason_raw or "未点击/未见委托行",
                               count, limit, hint_text)),
            })
            retried += 1
        return retried

    def _record_unconfirmed_terminal(self, db: Session, portfolio: Portfolio,
                                     lo: LiveOrder, attempt: int, why: str,
                                     hint_level: str, hint_text: str) -> None:
        """确认失败已达上限/出窗口：维持 rejected 终态，落事件 + 风险告警。"""
        reason = strip_status_markers(lo.error_message or "")[0]
        message = ("确认失败最终判废：%s（已尝试 %d 次；%s；%s）"
                   % (reason or "未点击/未见委托行", attempt - 1, why, hint_text))
        logger.error("[order_unconfirmed] order %s %s %s %s (session %s)",
                     lo.id, lo.stock_code, lo.trade_type, message,
                     self.session_id)
        try:
            signal_type = SignalType(lo.signal_type) if lo.signal_type else SignalType.OPEN
        except ValueError:
            signal_type = SignalType.OPEN
        self._rec_live(
            "order_unconfirmed", "reject", portfolio,
            OrderEvent(
                strategy_id=lo.strategy_id,
                portfolio_id=lo.portfolio_strategy_id,
                stock_code=lo.stock_code,
                trade_type=TradeType(str(lo.trade_type or "buy").upper()),
                signal_type=signal_type,
                quantity=int(lo.quantity or 0),
                price=Decimal(str(lo.price)) if lo.price is not None else Decimal("0"),
                bar_time=lo.bar_time,
                signal_name=lo.signal_name or "",
            ),
            message=message,
        )
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "order_unconfirmed",
            "action": "reject",
            "rule": "confirm_failed_terminal",
            "order_id": lo.id,
            "code": lo.stock_code,
            "recoverability": hint_level,
            "message": message,
        })
        try:
            self._drain_decisions(db, portfolio)
        except Exception:  # noqa: BLE001 — 观测失败不影响交易
            logger.exception("order_unconfirmed: drain decisions failed")

    def _replenish_already_bought_today(self, db: Session, lo: LiveOrder) -> bool:
        """该策略该标的当日是否已有 BUY 成交（补报前的 T+1 排重，保守口径）。

        补报带 ``_requote`` 标记（= 同一张逻辑单的续做），会豁免
        ``_submit_one_order`` 里按信号粒度的 bought_today 排重。若不在这里补一道
        检查，同日另一条信号已买过同码时补报会变成二次买入。查询失败按「已买过」
        处理（宁可少补）。
        """
        day = (lo.bar_time.date() if lo.bar_time else now_shanghai().date())
        day_start = datetime.combine(day, datetime.min.time())
        try:
            return (
                db.query(LiveTrade.id)
                .filter(
                    LiveTrade.live_session_id == self.session_id,
                    LiveTrade.portfolio_strategy_id == lo.portfolio_strategy_id,
                    LiveTrade.strategy_id == lo.strategy_id,
                    LiveTrade.stock_code == lo.stock_code,
                    func.lower(LiveTrade.trade_type) == "buy",
                    LiveTrade.trade_time >= day_start,
                    LiveTrade.trade_time < day_start + timedelta(days=1),
                )
                .first()
            ) is not None
        except Exception:  # noqa: BLE001 — 查不到按「已买过」保守处理
            logger.exception(
                "replenish: 当日成交查询失败，按已买过处理 (session %s)",
                self.session_id)
            return True

    def _note_replenish_skip(self, db: Session, portfolio: Portfolio, ctx,
                             lo: LiveOrder, key: tuple, reason: str) -> None:
        """落一条「不补报」决策事件（同一 key 同一原因每日只一条，避免刷屏）。"""
        noted_key = key + (reason,)
        if noted_key in self._replenish_noted:
            return
        self._replenish_noted.add(noted_key)
        self._recorder.record(
            gate="replenish", layer="live_gate", action="skip",
            portfolio_id=portfolio.portfolio_id,
            strategy_id=lo.strategy_id,
            stock_code=lo.stock_code,
            bar_time=lo.bar_time,
            message="不补报 %s BUY：%s" % (lo.stock_code, reason),
        )
        logger.info(
            "replenish skip: order %s %s %s — %s (session %s)",
            lo.id, lo.stock_code, lo.trade_type, reason, self.session_id)

    def _maybe_replenish_unfilled(self, db: Session, now: datetime) -> int:
        """盘前放行未成交的买单：当日窗口内按「剩余名额 − 在途 − 已成交」补报。

        事故链（2026-12-01 核定）：前一交易日收盘出 18 只信号（策略上限 10 只），
        次日 09:15 集合竞价放行 10 笔 → 全部未成交 → 09:20 后这些单既不在
        ``_signal_bar_deferred`` 队列（deferred 放行只认队列内单），也没有任何
        「按目标名额补齐」逻辑 → 09:31 之后不再报单，当日空仓。

        本方法只补**当日盘前（09:15–09:21）放行、零成交、已撤单/判废**的 BUY：
        - 窗口：交易日 09:31–14:57（开盘价/首根 1m bar 已就绪，且远离收盘）；
        - 上限：同一逻辑单每日最多 ``_REPLENISH_MAX_ATTEMPTS`` 次，两次间隔
          ≥ ``_REPLENISH_MIN_INTERVAL_SECONDS``（引擎内存计数，重启清零可接受）；
        - 价格：由 ``_refresh_release_price`` 定（当日开盘价/实时 close，夹涨跌停），
          相对原委托价偏离 > ``_REPLENISH_MAX_DEVIATION_PCT`` 则不补；
        - 名额：缺口 = max_positions − 平台持仓 − 在途 BUY，按原委托先后顺序补；
        - 只当日有效、只补 BUY（SELL 走风控/撤单路径，sell_scope 口径不变）；
        - 提交走 ``_submit_one_order``（资金/T+1/涨跌停/在途/熔断全闸门复用）；
        - 每次补报/不补报都落 decision 事件（原因、第几次、价格、结果），不静默。
        """
        if self.execution_mode != "auto":
            return 0
        if not _in_clock_window((now.hour, now.minute), _REPLENISH_WINDOW):
            return 0
        today = now.date()
        try:
            if not self._calendar.is_trading_day(today):
                return 0
        except Exception:  # noqa: BLE001 — 日历异常不得打断主循环
            logger.exception(
                "replenish: 交易日历查询失败，本轮不补报 (session %s)",
                self.session_id)
            return 0
        if self._replenish_day != today:
            self._replenish_day = today
            self._replenish_attempts.clear()
            self._replenish_last_at.clear()
            self._replenish_noted.clear()

        # created_at 是库内 UTC：当日 00:00（本地）换算成 UTC 下界，再按本地时间窗
        # 精确过滤；多留一天冗余，避免时区/入库延迟漏单。
        cutoff = datetime.combine(today, datetime.min.time()) - timedelta(hours=8)
        rows = (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.trade_type == "buy",
                LiveOrder.status.in_(("canceled", "rejected", "expired")),
                LiveOrder.filled_quantity == 0,
                LiveOrder.created_at >= cutoff,
            )
            .order_by(LiveOrder.id)
            .all()
        )
        candidates: List[LiveOrder] = []
        for lo in rows:
            created_local = lo.created_at + timedelta(hours=8)
            if created_local.date() != today:
                continue
            if not _in_clock_window(
                    (created_local.hour, created_local.minute),
                    _REPLENISH_CREATED_WINDOW):
                continue
            message = lo.error_message or ""
            if message.startswith(_MANUAL_REVIEW_MARKER):
                continue  # 待人工核对：禁止自动重报
            if message.startswith(self._UNCLAIMED_REJECT_MARK):
                continue  # 已有「未认领补报」专属路径，不重复补
            candidates.append(lo)
        if not candidates:
            return 0

        groups: Dict[tuple, List[LiveOrder]] = {}
        for lo in candidates:
            groups.setdefault(
                (lo.portfolio_strategy_id, lo.strategy_id), []).append(lo)

        submitted = 0
        touched: Dict[int, Portfolio] = {}
        for (pid, sid), items in groups.items():
            portfolio = next(
                (p for p in self.portfolios if p.portfolio_id == pid), None)
            if portfolio is None:
                continue
            ctx = portfolio.find_strategy(sid)
            if ctx is None:
                continue
            touched[pid] = portfolio
            pos_limit = self._slot_limit(portfolio, ctx)
            held = self._platform_held_count(ctx)
            inflight = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.portfolio_strategy_id == pid,
                    LiveOrder.strategy_id == sid,
                    LiveOrder.trade_type == "buy",
                    LiveOrder.status.in_(("submitted", "partial")),
                )
                .count()
            )
            # 缺口：无 max_positions（None）= 不按名额限制，仅受候选数与次数上限约束；
            # 等权模式同样不按名额限制（不设持仓上限）。
            gap = (None if (pos_limit is None or getattr(
                ctx, "unlimited_equal_weight_enabled", False))
                else int(pos_limit) - int(held) - int(inflight))
            picked = 0
            for lo in items:
                key = (pid, sid, lo.stock_code)
                attempts = self._replenish_attempts.get(key, 0)
                if attempts >= _REPLENISH_MAX_ATTEMPTS:
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key,
                        "补报次数已用尽（%d/%d）"
                        % (attempts, _REPLENISH_MAX_ATTEMPTS))
                    continue
                last_at = self._replenish_last_at.get(key)
                if (last_at is not None
                        and (now - last_at).total_seconds()
                        < _REPLENISH_MIN_INTERVAL_SECONDS):
                    continue  # 节流中：不记账，避免每 tick 刷一条
                if gap is not None and picked >= gap:
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key,
                        "名额已满：平台持仓 %d + 在途 BUY %d >= 上限 %d"
                        % (held, inflight, int(pos_limit)))
                    continue
                if self._replenish_already_bought_today(db, lo):
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key,
                        "当日已有同标的 BUY 成交（T+1 排重）")
                    continue
                signal_type = None
                if lo.signal_type:
                    try:
                        signal_type = SignalType(lo.signal_type)
                    except ValueError:
                        signal_type = None
                if signal_type is None:
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key,
                        "原委托缺少 signal_type，无法按同一逻辑单补报")
                    continue
                base = (Decimal(str(lo.price))
                        if lo.price is not None else None)
                order = OrderEvent(
                    strategy_id=lo.strategy_id,
                    portfolio_id=lo.portfolio_strategy_id,
                    stock_code=lo.stock_code,
                    trade_type=TradeType.BUY,
                    signal_type=signal_type,
                    quantity=int(lo.quantity or 0),
                    price=base or Decimal("0"),
                    bar_time=now,
                    signal_name=lo.signal_name or "",
                    # 日线语义：按「当日开盘价」定价（与竞价放行同口径）
                    signal_bar_date=(lo.bar_time.date() if lo.bar_time else today),
                )
                order._replenish_attempt = attempts + 1
                try:
                    price_source = self._refresh_release_price(order)
                except Exception:  # noqa: BLE001 — 取价异常按「不能定价」处理
                    logger.exception(
                        "replenish: pricing failed order %s %s (session %s)",
                        lo.id, lo.stock_code, self.session_id)
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key, "补报价取数异常，本轮不补")
                    continue
                if base is None or base <= 0:
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key, "无原委托价，无法校验价格偏离")
                    continue
                deviation = abs(order.price - base) / base
                if deviation > _REPLENISH_MAX_DEVIATION_PCT:
                    self._note_replenish_skip(
                        db, portfolio, ctx, lo, key,
                        "价格偏离 %.2f%% 超过上限 %.0f%%（补报价 %s / 原价 %s）"
                        % (float(deviation) * 100,
                           float(_REPLENISH_MAX_DEVIATION_PCT) * 100,
                           fmt_price(order.price), fmt_price(base)))
                    continue
                # 同一张逻辑单的续做：豁免 bar 幂等门与成交量二次缩量（首报已缩过、
                # 残量已入队）。bought_today 的严格口径已在上方单独校验。
                order._requote = True
                self._replenish_attempts[key] = attempts + 1
                self._replenish_last_at[key] = now
                self._rec_live(
                    "replenish", "submit", portfolio, order,
                    message=("盘前放行未成交补报：第 %d/%d 次，%s BUY 补报价 %s"
                             "（原价 %s，偏离 %.2f%%，定价来源 %s），数量 %d"
                             % (attempts + 1, _REPLENISH_MAX_ATTEMPTS,
                                lo.stock_code, fmt_price(order.price),
                                fmt_price(base), float(deviation) * 100,
                                price_source, int(order.quantity or 0))),
                )
                logger.warning(
                    "replenish: order %s %s %s 盘前未成交 → resubmit qty=%s "
                    "price=%s (%s) attempt %d/%d (session %s)",
                    lo.id, lo.stock_code, lo.trade_type,
                    int(order.quantity or 0), fmt_price(order.price),
                    price_source, attempts + 1, _REPLENISH_MAX_ATTEMPTS,
                    self.session_id)
                try:
                    self._submit_one_order(
                        db, portfolio, order, ctx.period, emit_signal=False)
                except Exception:  # noqa: BLE001 — 单票补报失败不打断主循环
                    db.rollback()
                    logger.exception(
                        "replenish: resubmit failed order %s %s (session %s)",
                        lo.id, lo.stock_code, self.session_id)
                    continue
                outcome = getattr(order, "_submit_outcome", None)
                if outcome != _SUBMIT_SUBMITTED:
                    self._rec_live(
                        "replenish", "block", portfolio, order,
                        message=("盘前放行未成交补报第 %d/%d 次未提交：%s（%s）"
                                 % (attempts + 1, _REPLENISH_MAX_ATTEMPTS,
                                    outcome or "unknown",
                                    getattr(order, "_submit_reason", None)
                                    or _SUBMIT_REASON_DEFAULT)),
                    )
                    continue
                submitted += 1
                picked += 1
        for portfolio in touched.values():
            try:
                self._drain_decisions(db, portfolio)
            except Exception:  # noqa: BLE001 — 观测链路失败不影响交易
                logger.exception(
                    "replenish: drain decisions failed (session %s)",
                    self.session_id)
        return submitted

    async def _deals_loop(self) -> None:
        """G5：/deals 成交回报回填的独立轮询（自适应，下限 deals_poll_interval=5s）。

        成交秒级回报，独立短节拍让 LiveTrade/持仓/资金反馈近实时；主循环保持 60s 拉 bar。
        I-8（audit）：tick 投独立单 worker 池（_deals_executor）——主循环拉全池行情
        50-57s/轮时 deals 不再被饿死（原共享单池，deals tick 要排队等主 tick）。
        共享资源（TQ 连接）由 get_tdx_lock 串行化；I-8/C2（终审）：两池真并发，
        跨池记账（backfill/apply、pending_orders 增删）由引擎级 _book_lock 在调用点
        串行化（_tick_deals 持锁调 _poll_deals）。_poll_deals 内部已兜底桥离线/查失败。

        自适应节拍：下一轮间隔 = clamp(上一轮耗时, [5s, 30s])。掘金桥单次 /deals
        实测 10~13s（gm 持 GIL + 桥内全局锁串行），固定 5s 等于「上一轮还没结束
        又到期」的连续自压，也会放大桥侧客户端提前断连；快返回时自然回落 5s。
        """
        while self._running:
            started = time.monotonic()
            try:
                await asyncio.get_running_loop().run_in_executor(
                    self._deals_executor, self._tick_deals
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("deals loop executor error")
            await asyncio.sleep(self._deals_next_interval(time.monotonic() - started))

    async def _signal_loop(self) -> None:
        """外部信号文件轮询（仅 signal_file_path 配置时启动）。

        独立短节拍（默认 5s）只读通达信条件预警文本文件；注入仍走 _handle_bar
        全套（风控/审批/在途闸不绕过）。与主循环 60s 拉 bar 解耦——旧实现挂在
        主循环里，信号最坏要等一整轮（真机拉行情 50-57s，实际约 60s+）才进引擎。

        窗口/模式口径与主循环一致：alert 模式不注入；行情轮询窗口外（收盘后/
        非交易日/午休）不读文件，避免无意义的磁盘读。轮次按起点对齐：单轮超出
        间隔时下一轮立即开始（与 _loop 同口径）。
        """
        while self._running:
            started = time.monotonic()
            try:
                if self._signal_tick_active(now_shanghai()):
                    await asyncio.get_running_loop().run_in_executor(
                        self._signal_executor, self._tick_external_signals
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("signal loop executor error")
            delay = self._signal_poll_interval - (time.monotonic() - started)
            await asyncio.sleep(delay if delay > 0 else 0.0)

    def _signal_tick_active(self, now: datetime) -> bool:
        """本轮是否读取信号文件：stop 闸 / alert 模式 / 行情轮询窗口外 → 不读。"""
        if self._stop_requested or self.execution_mode == "alert":
            return False
        return self._quote_poll_active(now)

    def _deals_next_interval(self, elapsed: float) -> float:
        """_deals_loop 下一轮间隔：clamp(上一轮耗时, [deals_poll_interval, 30s])。

        快返回（elapsed ≤ 5s）→ 5s；慢一轮（如掘金桥 13s）→ 按实测耗时退避；
        上限 30s（低于主循环 60s，保证成交回填近实时）。
        """
        floor = self._deals_poll_interval
        ceiling = max(self._DEALS_POLL_MAX_SECONDS, floor)
        if elapsed is None or elapsed <= 0:
            return floor
        return min(ceiling, max(floor, elapsed))

    def _fund_release_need(self, portfolio: Portfolio, order: OrderEvent) -> Decimal:
        """该单的目标份额金额：比例×策略资金；取不到时退回本单目标金额。"""
        target = self._order_target_share(portfolio, order)
        if target is not None:
            return target
        return (Decimal(str(order.price))
                * Decimal(int(order.quantity or 0)))

    def _submit_fund_release(
        self, db: Session, portfolio: Portfolio, order: OrderEvent,
        now: datetime, need: Decimal, avail: Decimal, shrink: bool,
    ) -> Optional[Decimal]:
        """放行一只待资金释放买单；成功返回占用金额（价×股），失败返回 None。

        shrink=False：可用 ≥ 目标×1.05 才报，数量不变；
        shrink=True ：可用 ≥ 目标×80% 时按可用额向下取整手缩量（沿用旧资金闸
        的 80% 门槛）。

        价格（2026-12-08）：连续竞价段默认取**报单时最新价**（当日 1m close /
        新鲜快照，走既有时效校验），买单 +1 跳后夹进涨跌停；相对当日开盘价涨幅
        超过 ``fund_release_max_slippage_pct`` 则不追（下一轮再看）；无新鲜盘口
        直接跳过本轮，不退回开盘价。``fund_release_price_mode=open`` 可退回旧的
        开盘价限价口径。最新价模式显式指定 ``price_type=limit``（通道支持时），
        不再依赖桥默认对手价。提交异常时恢复条数并重新入队，绝不丢单；
        提交链把单拦在闸门（blocked）时同样回队且不计入本轮占用资金（问题 I）。
        """
        original = (order.bar_time, order.price, order.quantity)
        open_price = self._day_open_price(order.stock_code)
        price_source = "当日开盘价"
        if self._fund_release_price_mode == "latest":
            source = self._refresh_submit_price(order)
            latest = order.price
            order.price = original[1]
            if source not in ("quote", "snapshot"):
                self._rec_live(
                    "fund_release", "skip", portfolio, order,
                    message=("无当日新鲜盘口（price_source=%s），本轮不补报，"
                             "下一轮再试" % source))
                return None
            if latest is None or Decimal(str(latest)) <= 0:
                return None
            tick = tick_size(order.stock_code) or Decimal("0.01")
            price = Decimal(str(latest)) + tick
            if open_price is not None and open_price > 0:
                cap = (open_price * (
                    Decimal("1") + self._fund_release_max_slippage_pct
                    / Decimal("100")))
                if price > cap:
                    self._rec_live(
                        "fund_release_price_cap", "skip", portfolio, order,
                        message=("最新价 %s 较当日开盘 %s 涨幅超 %s%%，"
                                 "不追价，下一轮再看"
                                 % (fmt_price(price), fmt_price(open_price),
                                    self._fund_release_max_slippage_pct)))
                    return None
                price = min(price, cap)
            price = self._clamp_release_price(order, price)
            price_source = "报单时最新价(%s)" % source
            order._price_type_override = self._pre_open_price_type()
            order._release_priced = True
        else:
            if open_price is None or open_price <= 0:
                self._rec_live(
                    "fund_release", "skip", portfolio, order,
                    message="当日开盘价不可得，本轮不放行，下一轮再试")
                return None
            price = Decimal(str(open_price))
        qty = int(order.quantity or 0)
        if shrink:
            if avail < need * self._fund_release_min_fill_ratio:
                return None
            lot = self._engine._lot(order.stock_code)
            qty = int(avail / price / lot) * lot
            if qty < lot:
                return None
        else:
            if avail < need * self._fund_release_buffer:
                return None
            # 最新价可能高于开盘价：再按实际价×目标股数兜一层，避免超买
            if avail < price * qty:
                self._rec_live(
                    "fund_release", "skip", portfolio, order,
                    message=("可用 %s 不足以覆盖最新价 %s×%d 股，本轮不报，"
                             "等下一笔回款" % (fmt_money(avail), fmt_price(price),
                                              qty)))
                return None
        self._signal_bar_deferred.remove(order)
        order._awaiting_fund_release = False
        order.bar_time = now
        order.price = Decimal(str(price))
        order.quantity = qty
        order._submit_reason = None
        if shrink:
            self._rec_live(
                "fund_release_shrink", "release", portfolio, order,
                message=("尾段缩量补放：可用 %s ≥ 目标 %s×%s，按可用额取整手 %d 股"
                         "（原目标 %d 股），委托价 %s（%s）"
                         % (fmt_money(avail), fmt_money(need),
                            self._fund_release_min_fill_ratio, qty,
                            int(original[2] or 0), fmt_price(price),
                            price_source)),
                requested_qty=int(original[2] or 0), final_qty=qty,
                param_name="cash", param_value=float(avail))
        else:
            self._rec_live(
                "fund_release", "release", portfolio, order,
                message=("卖出回款后补放：可用 %s ≥ 目标 %s×%s，委托价 %s（%s）"
                         % (fmt_money(avail), fmt_money(need),
                            self._fund_release_buffer, fmt_price(price),
                            price_source)))
        try:
            self._submit_one_order(
                db, portfolio, order,
                self._order_period(portfolio, order) or "1d",
                emit_signal=False)
        except Exception:  # noqa: BLE001
            db.rollback()
            order.bar_time, order.price, order.quantity = original
            order._awaiting_fund_release = True
            self._signal_bar_deferred.append(order)
            logger.exception(
                "fund release submit failed, requeued (session %s) %s",
                self.session_id, order.stock_code)
            return None
        # 提交链把单拦在闸门（blocked）时**必须回队**（问题 I，2026-12-23）：
        # 旧实现先出队再提交，返回 blocked 不回队 → 单被丢弃但 spent 仍记账
        # （同轮后续单误以为资金已占用，且该单再也不补放）。
        # deferred 分支由 _submit_one_order 自己回队，这里只保证不重复入队。
        outcome = getattr(order, "_submit_outcome", _SUBMIT_SUBMITTED)
        if outcome != _SUBMIT_SUBMITTED:
            if not any(o is order for o in self._signal_bar_deferred):
                order.bar_time, order.price, order.quantity = original
                order._awaiting_fund_release = True
                self._signal_bar_deferred.append(order)
            else:
                order._awaiting_fund_release = False
            logger.warning(
                "fund release submit not sent (%s: %s) → requeued, not counted as "
                "spent (session %s) %s",
                outcome, getattr(order, "_submit_reason", None) or "-",
                self.session_id, order.stock_code)
            self._rec_live(
                "fund_release", "block", portfolio, order,
                message=("补放未发出（%s：%s）→ 已回队，本轮不计占用资金"
                         % (outcome, getattr(order, "_submit_reason", None)
                            or _SUBMIT_REASON_DEFAULT)))
            return None
        return Decimal(str(price)) * qty

    def _hand_back_fund_waiting(self, waiting: List["OrderEvent"], reason: str) -> int:
        """把等待卖出回款的买单交回常规 deferred 路径（清标记 + 决策事件）。

        只清 ``_awaiting_fund_release``；单仍在 ``_signal_bar_deferred`` 里，由常规
        deferred 的「当日放行窗口 / 过期 / 顺延」语义接管（问题 G 与 J 共用同一收口）。
        """
        handed_back = 0
        for order in waiting:
            if not getattr(order, "_awaiting_fund_release", False):
                continue
            order._awaiting_fund_release = False
            order._submit_reason = "%s：交回常规 deferred 过期/顺延路径" % reason
            portfolio = self._approval_portfolio(order.portfolio_id)
            if portfolio is not None:
                self._rec_live(
                    "fund_release_deadline", "skip", portfolio, order,
                    message=("资金释放补放%s：可用仍低于目标 %d%%，不再补报，"
                             "交回常规 deferred 机制"
                             % (reason, int(self._fund_release_min_fill_ratio * 100))))
            handed_back += 1
        return handed_back

    def _release_fund_waiting_orders(self) -> None:
        """卖出回款后按信号顺序补放买单（09:30–09:40，每 30s 一轮）。

        分三段（2026-12-08 兼顾「仓位对齐」与「资金利用率」）：
          1) 09:30–09:35 全尺寸档：可用 ≥ 目标×1.05 才报，不缩量；
          2) 09:35 起尾段：先扫全尺寸；整轮无人能全尺寸时，才对信号顺序最早
             且可用 ≥ 目标×80% 的单缩量到整手提交（每轮一只）；
          3) 09:40 前最后一分钟：终局档**只执行一次**（全尺寸 → 缩量），仍报不出的
             留到截止点收口。
        **09:40 及以后一律不补报**（2026-12-23 问题 G）：过去把「过截止点」当终局档，
        通道停摆到下午恢复时首个 tick 会按最新价追买。现在过点只清
        ``_awaiting_fund_release`` 并把单交回常规 deferred 过期/顺延语义，绝不补报。
        缩量只改数量；价格默认取**报单时最新价**（+1 跳、显式限价、相对当日
        开盘价最多 +5% 滑点帽），``fund_release_price_mode=open`` 可退回开盘价
        口径；终局用本地 spent 逐笔扣减，避免一轮内多单重复占用同一笔回款。
        """
        if self.execution_mode != "auto":
            return
        now = now_shanghai()
        day = now.date()
        hm = (now.hour, now.minute)
        if hm < _FUND_RELEASE_START:
            return
        if (hm >= self._fund_release_deadline
                and self._fund_release_deadline_done_date == day):
            return
        try:
            if not self._calendar.is_trading_day(day):
                return
        except Exception:  # noqa: BLE001
            logger.exception("fund release calendar check failed (session %s)",
                             self.session_id)
            return

        db = None
        try:
            with self._book_lock:
                waiting = [
                    o for o in self._signal_bar_deferred
                    if getattr(o, "_awaiting_fund_release", False)]
                if not waiting:
                    return
                waiting.sort(key=lambda o: (
                    o.bar_time or datetime.min, self._bar_mark_seq(o)))
                db = self._db_session_factory()
                # 09:40 硬截止（2026-12-23 问题 G）：过点后**一律不补报**。旧实现把
                # 「hm >= deadline」当终局档，通道停摆到下午恢复时首个 tick 会按最新价
                # 全尺寸/缩量追买（与回测 next-open 口径彻底脱钩）。现在终局档只在
                # 09:40 前的最后一分钟窗口内执行一次，过点只做「交回 deferred」。
                deadline_min = (self._fund_release_deadline[0] * 60
                                + self._fund_release_deadline[1])
                now_min = hm[0] * 60 + hm[1]
                past_deadline = now_min >= deadline_min
                final = (
                    not past_deadline
                    and now_min >= deadline_min - 1
                    and self._fund_release_final_done_date != day)
                shrink_allowed = (
                    self._fund_release_shrink_enabled
                    and (final or hm >= self._fund_release_shrink_start))
                spent = {}
                blocked_round: set = set()

                def _budget(portfolio: Portfolio) -> Decimal:
                    left = (self._buy_available_cash(portfolio)
                            - spent.get(portfolio.portfolio_id, Decimal("0")))
                    return left if left > 0 else Decimal("0")

                def _try(order: OrderEvent, shrink: bool) -> bool:
                    if id(order) in blocked_round:
                        # 本轮已被闸门拦下：不再用另一种口径重试同一单（避免重复
                        # 决策事件），等下一轮再看。
                        return False
                    portfolio = self._approval_portfolio(order.portfolio_id)
                    if portfolio is None:
                        return False
                    need = self._fund_release_need(portfolio, order)
                    # 先归零提交结果，避免上一轮的 blocked/deferred 残留误判本轮。
                    order._submit_outcome = _SUBMIT_SUBMITTED
                    used = self._submit_fund_release(
                        db, portfolio, order, now, need,
                        _budget(portfolio), shrink=shrink)
                    if used is None:
                        if getattr(order, "_submit_outcome", None) in (
                                _SUBMIT_BLOCKED, _SUBMIT_DEFERRED):
                            blocked_round.add(id(order))
                        return False
                    pid = portfolio.portfolio_id
                    spent[pid] = spent.get(pid, Decimal("0")) + used
                    return True

                if past_deadline:
                    # 过 09:40：只交回，绝不补报（哪怕通道刚恢复、价格正好）。
                    handed_back = self._hand_back_fund_waiting(
                        waiting, "已过 09:40 硬截止")
                    self._fund_release_deadline_done_date = day
                    logger.warning(
                        "[session %s] fund release past deadline 09:40: %d order(s) "
                        "handed back to regular deferred path (no late fill)",
                        self.session_id, handed_back)
                elif final:
                    # 终局：全尺寸优先扫一遍，再缩量扫一遍（每单各试一次）
                    for order in list(waiting):
                        if getattr(order, "_awaiting_fund_release", False):
                            _try(order, shrink=False)
                    if shrink_allowed:
                        for order in list(waiting):
                            if getattr(order, "_awaiting_fund_release", False):
                                _try(order, shrink=True)
                    self._fund_release_final_done_date = day
                    logger.info(
                        "[session %s] fund release final sweep done before 09:40 "
                        "(remaining orders keep waiting until deadline)",
                        self.session_id)
                else:
                    released = False
                    for order in waiting:
                        if _try(order, shrink=False):
                            released = True
                            break
                    if not released and shrink_allowed:
                        for order in waiting:
                            if _try(order, shrink=True):
                                break
            if db is not None:
                for port in self.portfolios:
                    self._drain_decisions(db, port)
                db.commit()
        finally:
            if db is not None:
                db.close()

    def _tick_deals(self) -> None:
        """_deals_loop 单轮同步体（在 worker 线程执行）：查未完结单 → 回填 /deals。

        异常在此捕获（非 CancelledError）——与原 _deals_loop 行为一致：记日志不外抛。
        C2（终审）：poll_deals 的回填（backfill → apply / pending 增删）与主池的超时
        收割、收盘清扫真并发，整段记账持 _book_lock 串行化。
        """
        try:
            # 快照采样（盘中 1m 数据源）：deals 节拍 5s、独立池不占主 worker；
            # 采样失败仅告警，不影响本轮回填主职责。滚动完成在 sample 内部
            # （门控关闭也执行），主循环 poll() 经适配器读取。
            if self._snapshot_synth is not None:
                try:
                    self._snapshot_synth.sample(now_shanghai())
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "snapshot synth sample error (session %s)", self.session_id)
            # 账户全貌快照采集（per-channel 节流）：落库 + 外部持仓导入 +
            # 真实可用资金缓存。失败仅告警——辅助链路不阻断回填主职责。
            if self._acct_snap_interval > 0:
                nowm = time.monotonic()
                if nowm - self._last_acct_capture >= self._acct_snap_interval:
                    self._last_acct_capture = nowm
                    db_cap = self._db_session_factory()
                    try:
                        self._capture_account_snapshot(db_cap)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "account snapshot capture error (session %s)",
                            self.session_id)
                    finally:
                        db_cap.close()
            with self._book_lock:
                self._consume_execution_receipts()
                converged_ids = self._poll_deals() or []
                # 2026-12-15：TDX 批量确认结果消费（未点击立即回 deferred；已点击
                # 清表等本轮/下轮 _poll_deals 认领）——须在 _poll_deals 之后。
                try:
                    self._consume_tdx_batch_confirm_results()
                except Exception:  # noqa: BLE001
                    logger.exception("consume tdx batch confirm results error (session %s)",
                                     self.session_id)
                # 反转单成交后补 disposition=filled 留档（每单一次）。
                self._note_reversal_fills()
                # 成交价偏离监控（P0-3）：本轮回填已落库，核对成交价 vs 审批价。
                # 必须在 _poll_deals 之后（否则读不到本轮新成交）。
                self._check_fill_price_deviation()
                # 批次2：拆单队列成交驱动续发——必须在 _poll_deals 之后：
                # 依赖本轮回填/终态同步把队首子单推进到 filled/canceled/rejected，
                # 再决定续发下一笔或整队中止。同持 _book_lock（RLock 可重入）。
                self._tick_split_children()
                # 成交量闸门残量顺延：拆单队列之后、撤单收敛之前。被分钟/日线闸门
                # 缩掉的差额进「当日有效」残量队列，本 tick 按最新 1m bar 量重算
                # 可下单量续发；等待在途 chunk 终态、过期/偏离/无进展则放弃并留痕。
                self._tick_volume_residuals()
                # 撤单收敛统一 requote 挂点（53/54 终态同步路径）：带撤单请求
                # 标记的单在委托表呈 53/54 终态收敛 canceled 后做有限追价重下
                # （TDX/THS 当日委托表保留已撤单，真机超时撤单全走本路径）。
                # 持 _book_lock（重下走提交闸门链，pending_orders 增删须串行）。
                if converged_ids:
                    self._requote_after_cancel_converged(converged_ids)
                # 方案 E：成交回填可能已清仓 → 峰值表按「当前持仓」收敛（删已归零行）
                # 此处持仓账本已按成交更新、集合完整，允许清仓删行。
                self._flush_position_peaks(allow_delete=True)
            # 资金释放补放：成交回填已更新持仓/现金，按 30s 节流复核一次
            # 待资金释放买单；异常由本函数内部兜底，绝不打断成交回填主职责。
            nowm = time.monotonic()
            if nowm - self._last_fund_release_check >= self._fund_release_interval:
                self._last_fund_release_check = nowm
                try:
                    self._release_fund_waiting_orders()
                except Exception:  # noqa: BLE001
                    logger.exception("fund release tick error (session %s)",
                                     self.session_id)
        except Exception:  # noqa: BLE001
            logger.exception("deals loop unexpected error")

    def _check_fill_price_deviation(self) -> None:
        """成交价偏离监控：回填成交价 vs 审批价超阈值 → risk/fill_price_deviation。

        为什么需要：QMT 桥在 ``price_type=opponent``（默认，prType=14）下按卖1/买1
        成交，``price``（审批价）对它没有约束力；跳空或盘口薄时成交价可能明显偏离
        审批价，而平台此前毫无感知（涨跌停前置校验也拦不住实际成交价）。

        范围：只对 ``supports_remark=True`` 的 HTTP 桥通道（QMT/掘金）生效——
        TDX 按 ``PRICE_MY`` 下发且提交前有 OCR 价格比对，THS 现网 ``latest`` 模式
        根本不键入价格（±让价空转），把它们纳入只会刷屏，不属本次范围。

        去重：键 (order_id, filled_quantity)，同一单增量成交只在量变化时复查一次；
        5s 节拍重复调用不会重复报同一笔。
        """
        limit = self._fill_price_deviation_pct
        if limit is None or limit <= 0:
            return
        if not getattr(self._dispatcher, "supports_remark", False):
            return
        db = self._db_session_factory()
        try:
            rows = (db.query(LiveOrder)
                      .filter(LiveOrder.live_session_id == self.session_id,
                              LiveOrder.filled_quantity > 0,
                              LiveOrder.filled_price.isnot(None),
                              LiveOrder.price.isnot(None))
                      .all())
            for lo in rows:
                key = (int(lo.id), int(lo.filled_quantity or 0))
                if key in self._fill_dev_checked:
                    continue
                self._fill_dev_checked.add(key)
                try:
                    approval = Decimal(str(lo.price))
                    fill = Decimal(str(lo.filled_price))
                except Exception:  # noqa: BLE001 脏值跳过，不阻断回填主流程
                    continue
                if approval <= 0 or fill <= 0:
                    continue
                dev = (fill - approval) / approval * Decimal("100")
                if abs(dev) <= limit:
                    continue
                msg = ("成交价偏离审批价 %.2f%% > 阈值 %.2f%%（审批 %s，成交 %s，%s %s）"
                       % (float(dev), float(limit), fmt_price(approval),
                          fmt_price(fill), (lo.trade_type or "").upper(),
                          lo.stock_code))
                logger.warning("fill price deviation: %s (session %s)",
                               msg, self.session_id)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "rule": "fill_price_deviation",
                    "gate": "fill_price_deviation",
                    "order_id": lo.id,
                    "order_ref": lo.order_ref,
                    "portfolio_id": lo.portfolio_strategy_id,
                    "stock_code": lo.stock_code,
                    "trade_type": (lo.trade_type or "").upper(),
                    "approval_price": float(approval),
                    "fill_price": float(fill),
                    "deviation_pct": round(float(dev), 4),
                    "threshold_pct": float(limit),
                    "message": msg,
                })
        finally:
            db.close()

    # ---- 账户全貌对齐（快照采集 / 外部持仓导入 / 资金对齐）----

    def _read_account_overview(self):
        """统一读取真实账户：positions 三通道同形状（symbol/volume/available/
        cost/market_value），asset 有则附（TDX get_asset / THS get_account；
        QMT 桥缺资产端点 → 空 dict，现金对齐自动降级虚拟口径）。
        读取失败返回 None（本轮跳过）。"""
        self._acct_read_seq += 1
        d = self._dispatcher
        pos_fn = getattr(d, "get_positions", None)
        if not callable(pos_fn):
            pos_fn = getattr(d, "query_positions", None)
        if not callable(pos_fn):
            return None
        try:
            positions = pos_fn()
        except Exception:  # noqa: BLE001
            logger.warning(
                "account snapshot positions read failed (session %s)",
                self.session_id, exc_info=True)
            return None
        if positions is None:
            # 通道读失败（未登录/验证码/切页失败）≠ 真空仓：跳过本轮快照，
            # 否则会被当成 real=0 触发假对账差异（2026-11-06 实证）。
            logger.warning(
                "account snapshot positions unavailable (session %s): %s",
                self.session_id, getattr(d, "last_error", "") or "unknown")
            return None
        if not isinstance(positions, list):
            positions = []
        asset = self._read_account_asset()
        self._note_account_read_shape(asset, positions)
        return asset, positions

    def _read_account_asset(self) -> dict:
        """读取账户资产字典（get_asset / get_account 通道差异归一）。

        失败或缺端点返回 {}（调用方按「字段缺失」处理，不抛异常）。
        """
        asset = {}
        asset_fn = getattr(self._dispatcher, "get_asset", None)
        if not callable(asset_fn):
            asset_fn = getattr(self._dispatcher, "get_account", None)
        if callable(asset_fn):
            try:
                raw = asset_fn()
                if isinstance(raw, dict):
                    asset = raw
                elif isinstance(raw, list) and raw and isinstance(raw[0], dict):
                    asset = raw[0]
            except Exception:  # noqa: BLE001
                logger.warning(
                    "account snapshot asset read failed (session %s)",
                    self.session_id, exc_info=True)
        return asset

    def _note_account_read_shape(self, asset: dict, positions: list) -> None:
        """静默空读留痕（纯观测：不改变 ``_account_read_trustworthy`` 判定，也不
        改变「不可信读 → 跳过快照」的行为）。

        触发面：持仓返回空表、资产返回空 dict 或缺字段，且均未抛异常（异常分支
        已有独立 WARNING）。判据写进日志，便于区分「没登录/切页」与「真空仓」：
        前者是「空持仓 + total_asset/market_value/available 缺字段」，后者应能
        读到 total_asset，且 market_value≈0 或 total_asset≈available。
        相同形状连续出现只留首条 WARNING，其余 DEBUG；恢复到「有持仓 + 资产三
        字段齐全」后重置，下次异常重新告警。
        """
        required = ("total_asset", "market_value", "available")
        try:
            missing = [k for k in required if asset.get(k) is None]
            keys = sorted(asset.keys())
        except AttributeError:  # 防御：asset 非 dict（正常路径已归一为 dict）
            missing, keys = list(required), []
        shape = (len(positions), tuple(keys), tuple(missing))
        if positions and not missing:
            self._acct_empty_read_state = None
            return
        if not positions and missing:
            verdict = ("持仓空表 + 资产字段缺失 → 疑似通道未就绪/未登录或切页"
                       "（按不可信读处理）；真空仓应可读 total_asset，且 "
                       "market_value≈0 或 total_asset≈available")
        elif not positions:
            verdict = "持仓空表但资产可读 → 倾向真空仓（仍需对账确认）"
        else:
            verdict = "持仓可读但资产字段缺失 → 现金对齐降级为虚拟口径"
        if shape == self._acct_empty_read_state:
            logger.debug(
                "account read shape repeated (session %s, %s, read#%d): "
                "positions=%d row(s), asset_keys=%s, missing=%s；%s",
                self.session_id, process_tag(), self._acct_read_seq,
                len(positions), keys, missing or "—", verdict)
            return
        self._acct_empty_read_state = shape
        logger.warning(
            "account read shape anomaly (session %s, %s, read#%d): "
            "positions=%d row(s), asset_keys=%s, missing=%s → %s；"
            "后续相同形状降为 DEBUG",
            self.session_id, process_tag(), self._acct_read_seq,
            len(positions), keys, missing or "—", verdict)

    def _account_read_trustworthy(self, asset: dict, positions: list) -> bool:
        """本轮账户读取是否可信（只用于「柜台清仓」这类不可逆判定）。

        「查询不可用」的典型形态是：持仓返回空表 + 资产字段缺失（2026-11-13 实测：
        TDX 交易引擎未就绪时 ``query_stock_positions`` 返回 0 行且不置 last_error，
        同时 ``query_stock_asset`` 报「与通达信客户端建立连接失败」→ 空表被当成
        「人工清仓」，虚拟仓按成本回补现金，随后 09:15 卖单被 T+1 全拦）。
        真实清仓时现金/总资产仍然可读、账户市值归零。

        判据：持仓非空 → 可信；持仓为空时必须有 ``total_asset``，且要么账户级
        ``market_value`` 可读且 ≈0，要么 ``total_asset ≈ available``（全部是现金）。
        任一不满足 → 不可信，不得进人工清仓分支。
        """
        if positions:
            return True
        total = _finite_or_none(asset.get("total_asset"))
        if total is None:
            return False
        mv = _finite_or_none(asset.get("market_value"))
        if mv is None:
            cash = _finite_or_none(asset.get("available"))
            if cash is None:
                return False
            try:
                total_f, cash_f = float(total), float(cash)
            except (TypeError, ValueError):
                return False
            return abs(total_f - cash_f) <= max(1.0, abs(total_f) * 0.001)
        try:
            return float(mv) <= 0.01
        except (TypeError, ValueError):
            return False

    #: 账户读取连续不可信超过该秒数才拦新开仓（单次抖动/正常重连不拦）。
    _ACCOUNT_TRUST_BLOCK_AFTER_SECONDS = 120.0
    #: 账户可信度拦截的外发告警节流（秒）：同一故障不逐单刷 notify。
    _ACCOUNT_TRUST_ALERT_INTERVAL = 600.0

    def _account_trust_gate(self) -> Optional[str]:
        """提交链账户可信度闸门（P0-4 2026-11-24）→ 拦截原因或 None。

        仅当「本会话曾成功读到可信账户快照、随后连续不可信超过
        ``_ACCOUNT_TRUST_BLOCK_AFTER_SECONDS``」时返回原因：
        - 08:54 TDX 连接失败期间快照整轮跳过（`_acct_untrusted_since` 置位），
          但 `_latest_account_cash` 保留旧值，提交链 fail-open → BUY 额度继续按
          旧快照放大，直到 09:22 重启。此闸把「持有旧值」显式变成「停止新开仓」。
        - 从未成功过（`_latest_account_cash_at is None`）不拦：通道不支持账户
          查询/刚启动时真实侧由 live_capital 兜底，拦了会误伤。
        - 恢复后 `_acct_untrusted_since` 归零（成功快照路径），自动放行。
        """
        since = self._acct_untrusted_since
        if since is None or self._latest_account_cash_at is None:
            return None
        gap = time.monotonic() - since
        if gap < self._ACCOUNT_TRUST_BLOCK_AFTER_SECONDS:
            return None
        return ("账户读取不可信已持续 %ds（最后成功快照 %s），停止新开仓 BUY；"
                "持仓/可卖不受影响，恢复可信读取后自动放行"
                % (int(gap),
                   self._latest_account_cash_at.strftime("%Y-%m-%d %H:%M:%S")))

    def _notify_account_trust_block(self, reason: str) -> None:
        """账户可信度拦截的外发告警（10 分钟节流，失败不影响主链路）。"""
        nowm = time.monotonic()
        if nowm - getattr(self, "_account_trust_alerted_at", 0.0) < \
                self._ACCOUNT_TRUST_ALERT_INTERVAL:
            return
        self._account_trust_alerted_at = nowm
        try:
            notify("warning", "交易通道账户读取异常", reason,
                   gate="account_untrusted")
        except Exception:  # noqa: BLE001 — 外发失败只记日志
            logger.warning("account trust alert notify failed (session %s)",
                           self.session_id, exc_info=True)

    #: 资金快照连续缺失多久开始**可见**告警（秒）：必须早于账户可信度闸的停买
    #: 阈值（``_ACCOUNT_TRUST_BLOCK_AFTER_SECONDS``=120s），做到「先提示、后停买」。
    _CASH_SNAPSHOT_MISSING_ALERT_AFTER_SECONDS = 60.0
    #: 同一段持续缺失的外发告警节流（秒）。
    _CASH_SNAPSHOT_MISSING_ALERT_INTERVAL = 600.0

    def _note_cash_snapshot_missing(self, reason: str) -> None:
        """资金快照缺失超时告警（问题 F）：只提示，不改账、不改任何交易判定。

        背景（2026-12-22 日志）：柜台持续返回「资金账户未登录或不存在」，
        ``_capture_account_snapshot`` 反复跳过，但只有首条 WARNING（之后降 DEBUG），
        工作台无任何可见提示；直到账户可信度闸（120s）静默停掉新开仓。

        口径：连续缺失 ≥ 60s 起，每 10 分钟最多一条 risk 事件（落库）+ WARNING，
        内容明示原因、已持续时长与「若曾有成功快照将在 120s 后停买」；恢复
        （成功采集一轮）即清零。**不修改虚拟现金/持仓**（口径不变）。
        """
        nowm = time.monotonic()
        if self._cash_snapshot_missing_since is None:
            self._cash_snapshot_missing_since = nowm
        gap = nowm - self._cash_snapshot_missing_since
        if gap < self._CASH_SNAPSHOT_MISSING_ALERT_AFTER_SECONDS:
            return
        if nowm - self._cash_snapshot_alerted_at < \
                self._CASH_SNAPSHOT_MISSING_ALERT_INTERVAL:
            return
        self._cash_snapshot_alerted_at = nowm
        msg = (
            "资金快照缺失：已连续 %ds 读不到可信的资金账户（原因：%s）。虚拟账本"
            "不改；新开仓 BUY 的账户可信度闸将在 %ds 后停止（若本会话曾有成功快照），"
            "请检查柜台登录/切换页面后恢复"
            % (int(gap), reason,
               int(self._ACCOUNT_TRUST_BLOCK_AFTER_SECONDS)))
        logger.warning("%s (session %s)", msg, self.session_id)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "cash_snapshot",
            "rule": "cash_snapshot_missing",
            "action": "notice",
            "reason": reason,
            "elapsed_seconds": int(gap),
            "message": msg,
        }, persist=True)
        self._alert_message_safe("【实盘】%s" % msg)

    def _note_cash_diff(self, real_cash: Decimal) -> None:
        """③ 柜台可用现金 vs 虚拟现金偏差告警（只告警，不改账）。

        期望值 = 各组合虚拟现金合计 − 在途买单冻结（柜台「可用」在采集时已扣
        冻结，见 _reserved_buy_cash 的 since 口径说明）。偏差 ≥ max(1000 元, 1%)
        视为账本与柜台失同步（漏记入金/出金、人工调账、成交未回填）→ 同一交易日
        同一结论只报一条 risk 事件 + WARNING 日志；偏差方向翻转或金额明显变化
        （较上次已报偏差变化 ≥ max(1000 元, 上次|偏差|×20%)）才允许再报，且仍受
        10 分钟防抖窗口约束。**绝不据此改虚拟现金**：改账只能走「外部现金流台账」
        或成交回填，保证可审计、可重放。
        """
        try:
            virtual = sum((p.account.cash for p in self.portfolios), Decimal("0"))
            expected = virtual - self._reserved_buy_cash()
            diff = Decimal(str(real_cash)) - expected
        except Exception:  # noqa: BLE001 — 观测失败不阻断采集主链路
            logger.debug("cash diff compute failed (session %s)", self.session_id,
                         exc_info=True)
            return
        base = abs(expected) if expected > 0 else Decimal("1")
        if abs(diff) < max(Decimal("1000"), base * Decimal("0.01")):
            return
        # 同一交易日同一结论只报一次：金额未明显变化且方向未翻转 → 直接跳过。
        # 注意本判断在 10 分钟防抖之前：被防抖挡下的「显著变化」不写签名，
        # 防抖窗口过后会补报，不会丢告警。
        today = now_shanghai().date()
        last = self._cash_diff_reported
        if last is not None and last[0] == today:
            prev = last[1]
            sign_changed = (diff > 0) != (prev > 0)
            notable = abs(diff - prev) >= max(
                Decimal("1000"), abs(prev) * Decimal("0.2"))
            if not sign_changed and not notable:
                return
        nowm = time.monotonic()
        if nowm - self._last_cash_diff_at < 600:
            return
        self._last_cash_diff_at = nowm
        self._cash_diff_reported = (today, diff)
        logger.warning(
            "cash diff: 柜台可用 %s vs 虚拟现金合计 %s（扣在途冻结后 %s）偏差 %s "
            "(session %s) —— 仅告警，不改账",
            fmt_money(real_cash), fmt_money(virtual), fmt_money(expected),
            fmt_money(diff), self.session_id)
        self._emit_risk_safe({
            "gate": "cash_diff", "rule": "cash_diff", "action": "notice",
            "session_id": self.session_id,
            "real_cash": str(real_cash),
            "virtual_cash": str(virtual),
            "diff": str(diff),
            "message": ("柜台可用现金与虚拟现金不一致：柜台 %s / 虚拟 %s（扣在途冻结 "
                        "后 %s），偏差 %s。仅告警，未改账——如为入金/出金请登记"
                        "「现金流」台账" % (fmt_money(real_cash), fmt_money(virtual),
                                           fmt_money(expected), fmt_money(diff))),
        }, persist=True)
        # 告警外发（旁路）：账不平（只告警不改账），节流口径由既有 10 分钟窗口保证
        notify(
            "error", "柜台现金与虚拟账不平",
            "柜台可用 %s / 虚拟 %s（扣在途冻结后 %s），偏差 %s。仅告警未改账，"
            "入金/出金请登记「现金流」台账。"
            % (fmt_money(real_cash), fmt_money(virtual), fmt_money(expected),
               fmt_money(diff)),
            gate="cash_diff", code="cash",
            trade_date=now_shanghai().date(),
            fields={"会话": self.session_id},
        )
        # C1（2026-11-18）：差异台账。现金差按既有规则只留痕不改账。
        # P1-2（2026-11-24）：台账默认开启，detail 带完整口径与已知归因候选，
        # 让「差 -1,555.54」这类告警事后可核对，而不是只留一条 SSE。
        self._note_reconciliation_diff(
            "cash", expected=expected, actual=real_cash,
            detail=("virtual=%s;expected=%s;real=%s;diff=%s;reserved=%s;"
                    "候选归因：外部买入按快照价计入/佣金税费/成交未回填/人工调账"
                    % (virtual, expected, real_cash, diff,
                       virtual - expected)))

    # ---------------- 真实总资产 vs 虚拟净值（⑥） ----------------
    def virtual_equity(self) -> Decimal:
        """虚拟净值 = 各组合虚拟现金 + 持仓按最近已知价的市值（不含池外仓）。

        与 ``Portfolio.total_value`` 同口径（现金 + _holdings_value），供会话详情
        对比真实账户总资产。池外仓按设计不进虚拟账本（②），比对时从真实侧剔除。
        """
        total = Decimal("0")
        for p in self.portfolios:
            with self._book_lock:
                total += p.account.cash + p._holdings_value()
        return total

    def _row_price(self, code: str, row) -> Optional[Decimal]:
        """真实持仓行现价：组合最近已知价 → 行内价格字段；都无 → None。

        与 ``Portfolio._resolve_price`` 前两级同源（现价口径唯一来源）。**不用
        成本冒充现价**——成本兜底只允许调用方在最后一级显式使用。
        """
        for port in self.ctx.portfolios:
            px = (getattr(port, "_price_snapshot", None) or {}).get(code)
            try:
                if px is not None and float(px) > 0:
                    return Decimal(str(px))
            except (TypeError, ValueError):
                continue
        if isinstance(row, dict):
            for key in ("price", "current_price", "last_price", "cur_price",
                        "now", "Price"):
                v = _finite_or_none(row.get(key))
                if v is None:
                    continue
                try:
                    if float(v) > 0:
                        return Decimal(str(v))
                except (TypeError, ValueError, OverflowError):
                    continue
        return None

    def _row_market_value(self, code: str, row, volume: int,
                          cost: Decimal) -> Decimal:
        """真实持仓逐只市值 = 现价 × 数量（与顶层 ``market_value`` 同口径）。

        优先级：行内市值（柜台权威）→ 现价×数量 → 成本×数量（价格兜底的最后
        一级，仅当无任何价格来源）→ 0。**成本价只作价格兜底，绝不在有现价时
        代表市值**（2026-11-18 修：通达信持仓明细无市值列 → 账户快照逐只市值
        恒等于 数量×成本价，与顶层现价合计差 ~1.4 万）。
        """
        if isinstance(row, dict):
            mv = _finite_or_none(row.get("market_value"))
            try:
                if mv is not None and float(mv) > 0:
                    return Decimal(str(mv))
            except (TypeError, ValueError, OverflowError):
                pass
        try:
            vol = int(volume or 0)
        except (TypeError, ValueError, OverflowError):
            vol = 0
        px = self._row_price(code, row)
        if px is not None and px > 0 and vol > 0:
            return (px * Decimal(vol)).quantize(Decimal("0.01"))
        if cost and cost > 0 and vol > 0:
            return cost * Decimal(vol)
        return Decimal("0")

    def _out_of_pool_market_value(self, positions: list) -> Decimal:
        """真实持仓中不在任何组合股票池的市值合计（比对真实侧时剔除）。"""
        pools = self._pool_codes_by_portfolio or {}
        if not pools:
            return Decimal("0")
        all_codes: Set[str] = set()
        for codes in pools.values():
            all_codes.update(codes or ())
        total = Decimal("0")
        for r in positions or []:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            if not code or code in all_codes:
                continue
            try:
                vol = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if vol <= 0:
                continue
            total += self._row_market_value(code, r, vol, _position_cost(r, vol))
        return total

    def _note_equity_deviation(self, real_total: Decimal, positions: list) -> None:
        """⑥ 真实账户总资产 vs 虚拟净值比对；偏差 >20% 每会话只告警一次。

        真实侧剔除池外仓市值（池外按设计不进虚拟账本，②），否则有池外仓的
        会话会恒告警。只展示/告警，**不改任何账**：偏差是账本漏记（继承仓、
        未回填成交、外部调账）的信号，须人工核对后用「现金流台账」或重启
        recover 修正。
        """
        try:
            virtual = self.virtual_equity()
            out_value = self._out_of_pool_market_value(positions)
            expected = Decimal(real_total) - out_value
        except Exception:  # noqa: BLE001 — 观测失败不阻断采集主链路
            logger.debug("equity deviation compute failed (session %s)",
                         self.session_id, exc_info=True)
            return
        pct: Optional[Decimal] = None
        if virtual > 0:
            pct = (expected - virtual) / virtual
        self._latest_equity_check = {
            "real_total": str(real_total),
            "out_of_pool_value": str(out_value),
            "expected_total": str(expected),
            "virtual_total": str(virtual),
            "deviation_pct": str(pct) if pct is not None else None,
            "computed_at": now_shanghai().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if self._equity_deviation_warned or pct is None:
            return
        if abs(pct) < Decimal("0.20"):
            return
        self._equity_deviation_warned = True
        logger.warning(
            "equity deviation: 真实总资产 %s（剔除池外 %s 后 %s）vs 虚拟净值 %s，"
            "偏差 %s (session %s) —— 账本可能与真实账户失同步，请人工核对",
            fmt_money(real_total), fmt_money(out_value), fmt_money(expected),
            fmt_money(virtual), "%+.2f%%" % (pct * 100), self.session_id)
        self._emit_risk_safe({
            "gate": "equity_deviation", "rule": "equity_deviation",
            "action": "notice", "session_id": self.session_id,
            "real_total": str(real_total),
            "virtual_total": str(virtual),
            "out_of_pool_value": str(out_value),
            "deviation_pct": str(pct),
            "message": ("真实账户总资产 %s（剔除池外 %s）与虚拟净值 %s 偏差 %+.2f%%。"
                        "虚拟净值按组合配置资金起账，与柜台真实总资产不直接可比"
                        "（长期偏差属口径差）；如需对齐请调整组合资金配置，"
                        "不要用现金流台账抹平。" % (
                            fmt_money(real_total), fmt_money(out_value),
                            fmt_money(virtual), pct * 100)),
        }, persist=True)
        # 告警外发（旁路）：真实-虚拟净值偏差（每会话只告警一次，不改账）
        notify(
            "error", "真实账户与虚拟净值偏差",
            "真实总资产 %s（剔除池外 %s）与虚拟净值 %s 偏差 %+.2f%%，请人工核对"
            % (fmt_money(real_total), fmt_money(out_value),
               fmt_money(virtual), pct * 100),
            gate="equity_deviation", code="equity",
            trade_date=now_shanghai().date(),
            fields={"会话": self.session_id},
        )
        # C1（2026-11-18）：差异台账（默认关闭）。净值差只确认口径，不改账。
        self._note_reconciliation_diff(
            "equity", expected=expected, actual=real_total,
            detail="virtual=%s;deviation_pct=%s" % (virtual, pct))

    # ---------------- 外部现金流（③） ----------------
    def apply_cash_flow(self, portfolio_id: int, amount: Decimal) -> bool:
        """把一笔外部现金流计入运行中的虚拟账本（现金与累计净流入同增）。

        只改内存态：DB 台账行由服务层写入，重启时 recover 从台账重放（幂等
        口径以台账为准）。净流入同增 → 「净值 − 净流入」不变，入金/出金不会
        被误判成当日盈亏或回撤（回测无外部现金流，净流入恒 0）。
        """
        port = next(
            (p for p in self.portfolios if p.portfolio_id == portfolio_id), None)
        if port is None:
            return False
        with self._book_lock:
            port.account.cash += amount
            port.external_net_inflow += amount
            cash = port.account.cash
            net = port.external_net_inflow
        logger.info(
            "cash flow: 组合 %s 外部现金流 %s → 虚拟现金 %s（累计净流入 %s）"
            " (session %s)",
            portfolio_id, fmt_money(amount), fmt_money(cash), fmt_money(net),
            self.session_id)
        self._emit("risk", {
            "gate": "cash_flow", "rule": "external_cash_flow", "action": "apply",
            "session_id": self.session_id, "portfolio_id": portfolio_id,
            "cash": str(cash), "net_inflow": str(net),
            "message": ("外部现金流 %s 已计入组合 %s 虚拟账本（净值/回撤/日亏按"
                        "剔除累计净流入口径）" % (fmt_money(amount), portfolio_id)),
        })
        return True

    def _capture_account_snapshot(self, db: Session) -> None:
        """账户快照采集入口：把外层未提交 db 事务登记为线程活跃写会话。

        采集期间会触发差异台账 / risk 事件等观测写入；它们经
        `_ambient_write_session` 复用本连接（savepoint），不再另开 SessionLocal
        与自身未提交事务抢 SQLite 写锁（2026-12-15 修复 database is locked）。
        """
        if db is None:
            return self._capture_account_snapshot_impl(db)
        with _ambient_write_session(db):
            return self._capture_account_snapshot_impl(db)

    def _capture_account_snapshot_impl(self, db: Session) -> None:
        """采集真实账户全貌：落快照表 + 缓存真实可用资金 + 导入外部持仓 + 清理。

        同时持久化移动止损峰值（highest_price）：写入 = max(上次快照记录,
        当前虚拟账本峰值)；恢复 = 上次记录 > 账本峰值（重启丢峰）时还原——
        移动止损基准跨重启单调，不从启动价重新起算。

        采集归属：账户快照是**会话引擎级**采集，不是独立的账户级后台任务——唯一
        调用方是 ``_deals_loop``（``while self._running``），会话 stop 时路由同步
        置 ``_running=False`` 并 cancel ``_deals_task``，采集随之停止。2026-11-18
        实证（会话 #1 于 19:10 停、快照仍写到 21:05）不是「缺少 stop 判断」，而是
        stop 请求未落到持有引擎的进程/注册表（根因待运行时证据，见工单记录）。
        交易终端关闭/未就绪时读到「空持仓 + 资产不可信」属预期跳过，故重复跳过
        只告警一次，避免 5s 节拍刷屏。
        """
        # 读取前的下界时刻：读账户/持仓本身要花时间（桥 HTTP / THS 读表可达数秒），
        # 期间提交的单可能还没被柜台冻结进这份快照 → 在途预留去重只认「早于本时刻」
        # 提交的单（保守：读取期间提交的单仍计入预留）。
        read_at = now_shanghai()
        read = self._read_account_overview()
        if read is None:
            # 读取整体失败（账户未登录/通道未就绪）：同样要按「快照缺失」计时告警，
            # 否则这条最常见的失败路径连首条 WARNING 都没有（不改账、不写快照）。
            self._note_cash_snapshot_missing(
                getattr(self._dispatcher, "last_error", "") or "读账户返回空")
            return
        asset, positions = read
        account_ok = self._account_read_trustworthy(asset, positions)
        if not positions and not account_ok:
            # 持仓空表 + 资产不可信 = 读取失败（引擎未就绪/查询异常），不是真空仓。
            # 跳过本轮：不写空快照（会污染峰值/对账源）、不累计清仓确认；只对账内
            # 仍有虚拟仓的代码发一条 notice（每日去重），绝不进 apply 清仓分支。
            # 日志节流：终端关闭/未就绪时该状态会持续数小时，5s 节拍全量 WARNING
            # 会淹没日志；连续跳过仅首条 WARNING，其余 DEBUG，成功采集后重置。
            if self._acct_untrusted_since is None:
                # 空读窗口起点（单调时钟）：恢复后的首个成功快照据此补一次日序列。
                self._acct_untrusted_since = time.monotonic()
            # 资金快照缺失超时告警（2026-12-23 问题 F）：对应 12-22 日志里持续的
            # 「资金账户未登录或不存在」——过去只有首条 WARNING，之后全降 DEBUG，
            # 在迟疑阈值（账户可信度闸 120s 停买）之前没有任何可见提示。
            self._note_cash_snapshot_missing(
                "positions empty but account asset unavailable/inconsistent")
            skip_msg = (
                "account snapshot skipped: positions empty but account asset "
                "unavailable/inconsistent (session %s; total_asset=%r "
                "market_value=%r available=%r; %s)"
            )
            skip_args = (
                self.session_id, asset.get("total_asset"),
                asset.get("market_value"), asset.get("available"),
                process_tag())
            if self._acct_snapshot_skip_logged:
                logger.debug(skip_msg, *skip_args)
            else:
                self._acct_snapshot_skip_logged = True
                logger.warning(skip_msg + "；后续相同状态降为 DEBUG", *skip_args)
            try:
                self._detect_counter_cleared_holdings(
                    db, positions, read_at, account_ok=False)
            except Exception:  # noqa: BLE001 — 告警失败不阻断采集主链路
                logger.exception(
                    "detect counter cleared holdings failed (session %s)",
                    self.session_id)
            # 该分支不写快照、原本直接 return，notice 的决策事件随会话关闭被丢弃
            # （2026-11-19 09:52:18 实证）。这里显式提交，保证「只提示」也能落库。
            try:
                db.commit()
            except Exception:  # noqa: BLE001 — 审计落库失败不阻断采集主链路
                db.rollback()
                logger.warning(
                    "commit untrusted-read notice failed (session %s)",
                    self.session_id, exc_info=True)
            return
        # 本轮采集成功（写快照）：重置跳过日志节流状态。
        self._acct_snapshot_skip_logged = False
        # 资金快照缺失窗口结束（问题 F）：恢复后清标记与节流，下次缺失重新计时。
        self._cash_snapshot_missing_since = None
        self._cash_snapshot_alerted_at = 0.0
        # 复用本轮真实持仓回读结果作为 live_service.engine_external_positions 的
        # 60s TTL 缓存：快照线程已每 60s 读一次真实持仓，/positions 请求不应再
        # 独立等一次 GUI 读表（THS 单次 6-10s，冷读会顶到前端 20s 超时）。
        try:
            self._external_pos_cache = (time.monotonic(), positions)
        except Exception:  # noqa: BLE001
            pass
        now = now_shanghai()
        # 上一份快照的峰值（跨重启恢复源）
        prev_peaks: Dict[str, Decimal] = {}
        last_snap = (
            db.query(LiveAccountSnapshot)
            .filter(LiveAccountSnapshot.live_session_id == self.session_id)
            .order_by(LiveAccountSnapshot.captured_at.desc(),
                      LiveAccountSnapshot.id.desc())
            .first()
        )
        if last_snap is not None:
            for p in (last_snap.positions or []):
                if p.highest_price is not None:
                    prev_peaks[p.stock_code] = Decimal(str(p.highest_price))
        # 本轮判定为「旧持仓残留峰值」的代码（先清仓再重开）：不还原、不写快照、
        # 也不交给导入路径（否则重启后会反复复活旧高点）
        stale_peak_codes: set = set()
        # 全部策略 ctx 的峰值查找表（虚拟账本当前值）
        ctx_peaks: Dict[str, Decimal] = {}
        for port in self.ctx.portfolios:
            for ctx in (getattr(port, "strategies", None) or []):
                for code, pos in (getattr(ctx, "positions", None) or {}).items():
                    hp = getattr(pos, "highest_price", None)
                    if hp and hp > ctx_peaks.get(code, Decimal("0")):
                        ctx_peaks[code] = hp
        snap = LiveAccountSnapshot(
            live_session_id=self.session_id,
            engine=self._engine_key or "unknown",
            captured_at=now,
            # 2026-11-30：与 captured_at 同口径（上海墙钟）显式写入，避免
            # server_default=func.now() 在 SQLite 下写 UTC 造成同表两列差 8 小时。
            created_at=now,
            total_asset=_finite_or_none(asset.get("total_asset")),
            available_cash=_finite_or_none(asset.get("available")),
            market_value=_finite_or_none(asset.get("market_value")),
        )
        for r in positions:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            prev_hp = prev_peaks.get(code)
            cur_hp = ctx_peaks.get(code)
            holders = []
            for port in self.ctx.portfolios:
                for ctx in (getattr(port, "strategies", None) or []):
                    p = (getattr(ctx, "positions", None) or {}).get(code)
                    if p is not None and p.quantity > 0:
                        holders.append(p)
            # 上一份快照的峰值只对「快照之前就存在」的持仓有效：若该代码当前
            # 全部持仓都是快照之后新开的（同代码先清仓再重开），旧峰值属于上
            # 一轮持仓——既不还原到持仓，也不写进新快照（否则会跨重启反复复活，
            # 把峰值钉在旧高位 → drawdown 立即 ≥ 阈值 → 误触全仓卖出）。
            # holders 为空（重启后尚未导入虚拟账本）→ 仍信旧峰值，由导入路径还原。
            snap_at = getattr(last_snap, "captured_at", None)
            if holders and prev_hp is not None and snap_at is not None:
                if not any(h.buy_time is None or h.buy_time <= snap_at for h in holders):
                    prev_hp = None
                    stale_peak_codes.add(code)
            effective_hp = max(
                (h for h in (prev_hp, cur_hp) if h is not None),
                default=None,
            )
            # QMT 会对停牌/异常持仓返回 inf/nan/DBL_MAX（实测 601989 市值 inf）：
            # 直接落库会让会话详情 JSON 序列化 500——市值由 ``_row_market_value``
            # 统一归一（inf/nan → 视同缺失），这里只归一数量/成本/可用。
            volume = _finite_or_none(r.get("volume"))
            avail_qty = _finite_or_none(r.get("available"))
            cost = _finite_or_none(r.get("cost"))
            # 峰值兜底（2026-11-07）：既无历史快照峰值、也无内存峰值（继承仓在
            # 行情轮询窗口外启动 / 该票无 bar → update_high(close) 从未执行）时，
            # 用柜台成本作起点。否则该列永远 NULL（tdx 会话 5 实证 1888 行全空）→
            # 重启后移动止损从当根 bar 收盘重新起算。取舍见导入路径注释。
            seed_hp = Decimal(str(cost)) if (cost is not None and cost > 0) else None
            effective_hp = max(
                (h for h in (effective_hp, seed_hp) if h is not None),
                default=None,
            )
            # 现价：优先组合最近已知价（与 total_value 估值同源），其次通道行内
            # 价格字段，最后回落成本。此前该列从未被赋值（全表 5701 行为 NULL），
            # 既无法区分「收盘后无现价」与「通道未提供价格」，也让快照不可读。
            cur_px = self._row_price(code, r)
            if cur_px is None and cost is not None and cost > 0:
                cur_px = Decimal(str(cost))
            snap.positions.append(LiveAccountPositionSnapshot(
                stock_code=code,
                quantity=int(volume or 0),
                available_quantity=int(avail_qty) if avail_qty is not None else None,
                cost_price=Decimal(str(cost)) if cost is not None else None,
                current_price=cur_px,
                # 逐只市值 = 现价 × 数量（与顶层 market_value 同口径），成本价只在
                # 完全取不到现价时兜底。旧实现「市值缺失 → cost×volume」让每只
                # 持仓市值恒等于数量×成本价，与顶层现价合计差 ~1.4 万（2026-11-18）。
                market_value=self._row_market_value(
                    code, r, int(volume or 0),
                    Decimal(str(cost)) if cost is not None else Decimal("0")) or None,
                highest_price=effective_hp,
            ))
            # 账本峰值低于历史记录（重启丢峰）→ 还原（只升不降语义安全）。
            # 两个口径修正（2026-11-07）：
            # ① 必须覆盖**所有**持有该代码的策略/组合——此前只还原第一个匹配持仓
            #    （break），多组合同代码时其余组合重启后峰值从当前价重新起算，
            #    移动止损静默失效（等于重启即免疫移动止损）；
            # ② 本轮持仓建仓时间晚于上一份快照 → 该快照峰值属于上一轮持仓
            #    （同代码先清仓再重开），不得复活旧高点。
            if effective_hp:
                for port in self.ctx.portfolios:
                    for ctx in (getattr(port, "strategies", None) or []):
                        p = (getattr(ctx, "positions", None) or {}).get(code)
                        if p is None or int(getattr(p, "quantity", 0) or 0) <= 0:
                            continue
                        if (snap_at is not None and p.buy_time is not None
                                and p.buy_time > snap_at):
                            continue
                        if effective_hp > (p.highest_price or Decimal("0")):
                            p.update_high(effective_hp)
                            # 方案 E：快照还原抬峰同样落库（只升不降）
                            self._note_peak_raised(
                                port.portfolio_id, code, effective_hp, now,
                                "snapshot")
        db.add(snap)
        for _c in stale_peak_codes:
            prev_peaks.pop(_c, None)
        avail = _finite_or_none(asset.get("available"))
        if avail is not None:
            try:
                self._latest_account_cash = Decimal(str(avail))
                # 采集时刻取读取前下界（read_at），与 captured_at 同源（上海 naive）
                self._latest_account_cash_at = read_at
                # ③ 账本-柜台现金偏差观测（只告警不改账；同日同结论只报一次）
                self._note_cash_diff(self._latest_account_cash)
            except Exception:  # noqa: BLE001
                pass
        # 问题 6（2026-11-06 定稿）：先把桥 /positions 的数量/成本镜面覆盖到
        # 已存在的虚拟持仓（覆盖不累加），再导入账本缺失的代码。顺序不能反：
        # 先导入会把「已有仓」当新仓重复写入，先覆盖才能让对账差异归零
        # （归零路径是快照覆盖，不是再 apply 一次成交）。
        mirrored = self._mirror_bridge_positions(db, positions, now)
        imported = self._import_external_positions(db, positions, now, prev_peaks)
        # 槽位闸解释性口径（2026-11-30）：把「账户全仓只数」同步给各组合，只用于
        # max_positions_full 的文案（平台仓 N / 账户全仓 M / 本 bar 已排队 K），
        # **不参与判定**——名额仍只数 platform_quantity>0。空账户实证：18 个信号、
        # 上限 10 时前 10 个占位（本 bar 排队），后 8 个被拦，页面写「持股 10」会
        # 让人误以为凭空多了 10 个仓位。
        try:
            counter_count = 0
            for _r in positions:
                if not isinstance(_r, dict):
                    continue
                try:
                    if int(_finite_or_none(_r.get("volume")) or 0) > 0:
                        counter_count += 1
                except (TypeError, ValueError, OverflowError):
                    continue
            for _port in self.ctx.portfolios:
                _port.counter_position_count = counter_count
        except Exception:  # noqa: BLE001 — 纯展示字段，失败不影响采集主链路
            logger.debug("counter position count failed (session %s)",
                         self.session_id, exc_info=True)
        # ⑥ 真实账户总资产 vs 虚拟净值（导入/镜面之后比对，避免继承仓尚未入账
        # 时产生一次性大偏差误告警；偏差只展示/告警一次，不改账）
        total_asset = _finite_or_none(asset.get("total_asset"))
        if total_asset is not None:
            try:
                self._note_equity_deviation(Decimal(str(total_asset)), positions)
            except Exception:  # noqa: BLE001 — 观测失败不阻断采集主链路
                logger.debug("equity deviation note failed (session %s)",
                             self.session_id, exc_info=True)
        # 人工干预（2026-11-11）：柜台整行消失 = 人工/外部清仓。连续确认后清理
        # 虚拟账本（否则幽灵持仓继续参与风控并产生必被拒的卖单），留审计行。
        try:
            self._detect_counter_cleared_holdings(db, positions, now,
                                                 account_ok=account_ok)
        except Exception:  # noqa: BLE001 — 观测/修正失败不阻断采集主链路
            logger.exception(
                "detect counter cleared holdings failed (session %s)",
                self.session_id)
        # 对账面就地刷新：复用本轮已取到的真实持仓行（不再查 dispatcher），
        # 导入完成后立刻重算当期差异——否则 API 一直挂着启动时点（导入前）
        # 的旧照片（recover 对账先于导入，virtual=0/real=5300 会滞留一整天）。
        # 读取/计算失败 → 不调用替换（保留上一次差异与它原来的 computed_at）。
        diffs = None
        try:
            diffs = self._intraday_reconcile_diffs(db, positions)
            self._set_reconcile_mismatches(diffs, now)
        except Exception:  # noqa: BLE001
            logger.exception(
                "reconcile panel refresh failed (session %s)", self.session_id)
        # 盘中持仓对账（D3 同语义：仅告警不修正；节流 5 分钟）：虚拟聚合 vs
        # 快照真实持仓差异 → risk SSE 告警，把「收盘才发现的漂移」提前到盘中。
        # 复用上面已算好的 diffs，避免同一轮重复查询。
        nowm = time.monotonic()
        if nowm - self._last_intraday_reconcile >= _INTRADAY_RECONCILE_INTERVAL:
            self._last_intraday_reconcile = nowm
            try:
                if diffs is None:
                    diffs = self._intraday_reconcile_diffs(db, positions)
                for code, v, rr in diffs:
                    self._emit("risk", {
                        "session_id": self.session_id,
                        "rule": "reconcile_intraday",
                        "stock_code": code,
                        "virtual": v,
                        "real": rr,
                        "diff": rr - v,
                        "message": "盘中持仓对账差异 %s：虚拟=%d 真实=%d（仅告警，"
                                   "收盘对账口径一致）" % (code, v, rr),
                    })
            except Exception:  # noqa: BLE001
                logger.exception(
                    "intraday reconcile error (session %s)", self.session_id)
        # 保留 7 天
        db.query(LiveAccountSnapshot).filter(
            LiveAccountSnapshot.live_session_id == self.session_id,
            LiveAccountSnapshot.captured_at < now - timedelta(days=7),
        ).delete()
        # 方案 E：本轮还原/抬高的峰值随快照一并落库（清仓删行也在此收敛）
        # 镜面/导入已完成，持仓集合完整 → 允许清仓删行。
        self._flush_position_peaks(db, allow_delete=True)
        db.commit()
        if self._acct_snapshot_write_logged:
            logger.debug(
                "account snapshot written: session=%s %s total_asset=%s "
                "positions=%d",
                self.session_id, process_tag(),
                asset.get("total_asset"), len(positions))
        else:
            self._acct_snapshot_write_logged = True
            logger.info(
                "account snapshot 写入中：session=%s %s total_asset=%s "
                "positions=%d（进程内后续写入降为 DEBUG）",
                self.session_id, process_tag(),
                asset.get("total_asset"), len(positions))
        if mirrored:
            logger.info(
                "bridge mirror applied to %d holding(s) (session %s)",
                mirrored, self.session_id)
        if imported:
            logger.info(
                "alignment import %d external position(s) (session %s)",
                imported, self.session_id)
        self._backfill_after_untrusted_read(db)

    def _backfill_after_untrusted_read(self, db) -> None:
        """静默空读恢复后补一次日序列（同一空读窗口只做一次）。

        约束：只补「今日之前、接缝日之后、库里缺失」的 live_portfolio_daily
        （复用 ``_backfill_live_daily_from_account_snapshots``，不覆盖已存在行，
        14:30 日终仍以收盘口径写入）；不改现金/持仓。本轮账户快照已由正常采集
        写入。失败只告警并回滚，不影响主循环。
        """
        since = self._acct_untrusted_since
        if since is None or self._acct_gap_backfilled:
            return
        self._acct_gap_backfilled = True
        gap_s = max(0.0, time.monotonic() - since)
        try:
            # 局部导入：live_service 模块级依赖 LiveEngine，避免循环导入。
            from core.services.live_service import (
                _backfill_live_daily_from_account_snapshots,
            )
            rows = _backfill_live_daily_from_account_snapshots(
                db, self.session_id, engine=self)
            logger.info(
                "account read recovered after %.0fs：snapshot written, "
                "live_portfolio_daily backfill rows=%s (session %s, %s)",
                gap_s, rows, self.session_id, process_tag())
        except Exception:  # noqa: BLE001 — 补写失败只告警，不影响主循环
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                "gap backfill after untrusted read failed (session %s)",
                self.session_id, exc_info=True)
        finally:
            self._acct_untrusted_since = None
            self._acct_gap_backfilled = False

    def _strategy_ctx_for_code(self, code: str):
        """外部持仓归属：股票池包含该代码的组合 → 其首个策略；否则
        首个组合的首个策略。返回 (portfolio, strategy_ctx) 或 None。"""
        pools = self._pool_codes_by_portfolio or {}
        for port in self.ctx.portfolios:
            if code in (pools.get(port.portfolio_id) or ()):
                strategies = getattr(port, "strategies", None) or []
                if strategies:
                    return port, strategies[0]
        for port in self.ctx.portfolios:
            strategies = getattr(port, "strategies", None) or []
            if strategies:
                return port, strategies[0]
        return None

    def _resolve_attribution(self, code: str):
        """外部成交归属（注入 OrderStateMachine）：code -> (portfolio, strategy) id 元组。

        与外部持仓导入同一口径，避免同一位代码在「持仓导入」与「成交补记」里
        落到不同策略造成虚拟现金/持仓错位。
        """
        target = self._strategy_ctx_for_code(code)
        if target is None:
            return None
        port, strategy_ctx = target
        return port.portfolio_id, strategy_ctx.strategy_id

    def _deduct_inherited_value(self, port, value: Decimal, source: str) -> None:
        """继承仓位的市值从虚拟现金中扣除（起账现金 = 该组合配置资金）。

        分账不分池（2026-11-11 P1-①）：每个组合虚拟现金起账 = 自身配置资金，与回测
        单组合资金口径一致。池内继承/外部增仓的市值是该配置资金已经变成的持仓，
        若只把数量镜像进虚拟账本而不扣现金，净值会被重复计入这部分市值 → 单仓金额、
        敞口上限、回撤分母等比放大。池外仓不进虚拟账本，不会走到这里（P1-②）。

        只在「真实数量 > 虚拟数量」的新增部分调用：平台自管买入/成交回填已经由
        apply_trade 扣过现金，不会重复扣。

        调用点需已持有 _book_lock（mirror 在锁内调用；import 路径单独加锁）。
        """
        if value <= 0:
            return
        port.account.deduct_cash(value)
        if port.account.cash < 0 and not self._neg_cash_warned:
            self._neg_cash_warned = True
            logger.warning(
                "inherited positions value %s exceeds cash baseline for portfolio %s "
                "(cash %s < 0, source=%s, session %s): 实盘资金基准应按"
                "「账户总资产（可用资金 + 持仓市值）」填写",
                value, port.portfolio_id, port.account.cash, source,
                self.session_id)

    def _credit_released_value(self, port, value: Decimal, source: str) -> None:
        """柜台侧减少的持仓按账面成本退回虚拟现金（``_deduct_inherited_value`` 的对称口径）。

        用于「人工/外部卖出动了平台账内的仓」：数量由镜面覆盖下调，但虚拟现金必须
        同步回补，否则虚拟净值凭空少掉这部分（假回撤，可能误触 max_drawdown 熔断）。
        按成本而非现价入账 → 盈亏中性，不制造假收益。调用点需已持有 ``_book_lock``。
        """
        if value <= 0:
            return
        port.account.add_cash(value)
        logger.info(
            "manual/external decrease: credit %s back to virtual cash "
            "(portfolio %s, source=%s, session %s)",
            value, port.portfolio_id, source, self.session_id)

    def _note_manual_intervention(
        self, db: Session, code: str, virtual_qty: int, real_qty: int,
        direction: str, reason: str, action: str = "notice",
        source: str = "bridge_mirror", portfolio_id: Optional[int] = None,
    ) -> None:
        """人工干预打标：柜台持仓出现「平台台账 + 在途单」解释不了的增减量。

        与既有标记的分工（关键区别）：
        - ``out_of_pool_position``：代码根本不在组合股票池，平台**从未**管过它；
        - ``external_deal``（live_orders.bridge_order_id=ext:*）：柜台成交无平台委托，
          只留痕不记账；
        - ``manual_intervention``（本方法）：代码**在**虚拟账本里，但柜台数量被人工/
          外部操作改动（手动加仓、手动减仓、手动清仓），是「人在柜台动了平台账内仓」
          的唯一标记。

        只打标 + 落审计（工作台决策流 + SSE），**不阻断交易、不改风控优先级**：
        数量/成本仍由镜面覆盖与 _import/_detect 路径按柜台口径修正。

        字段：code / virtual_qty / real_qty / diff / direction / reason 进 SSE 与
        决策事件 message；决策事件用既有列承载（param_value=差额、requested_qty=虚拟、
        final_qty=真实），无需新增表。
        """
        diff = int(real_qty) - int(virtual_qty)
        key = (code, int(virtual_qty), int(real_qty), action,
               now_shanghai().date())
        if key in self._manual_intervention_reported:
            return
        self._manual_intervention_reported.add(key)
        if len(self._manual_intervention_reported) > _EVENT_DEDUPE_MAX:
            self._manual_intervention_reported.clear()
            self._manual_intervention_reported.add(key)
        reason_text = {
            "counter_gt_ledger": "柜台多于虚拟台账（人工买入/外部转入）",
            "counter_lt_ledger": "柜台少于虚拟台账（人工卖出/转出）",
            "counter_position_gone": "柜台已无此持仓（人工清仓）",
            "counter_position_gone_unverified": (
                "柜台持仓查询不可信（疑似引擎未就绪/读取失败），仅告警未清仓"),
            "close_reconcile_counter_zero": "收盘对账柜台已无此持仓，按柜台口径修正",
        }.get(reason, reason)
        direction_text = {"increase": "增加", "decrease": "减少"}.get(
            direction, direction)
        message = ("人工干预：%s 虚拟=%d 真实=%d 差额=%+d 方向=%s 原因=%s（%s）"
                   % (code, int(virtual_qty), int(real_qty), diff,
                      direction_text, reason_text, source))
        logger.warning(
            "manual intervention (session %s): %s virtual=%d real=%d diff=%+d "
            "direction=%s reason=%s action=%s source=%s",
            self.session_id, code, int(virtual_qty), int(real_qty), diff,
            direction, reason, action, source)
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "rule": _MANUAL_INTERVENTION_GATE,
            "action": action,
            "stock_code": code,
            "virtual": int(virtual_qty),
            "real": int(real_qty),
            "diff": diff,
            "direction": direction,
            "reason": reason,
            "message": message,
        })
        try:
            # 只提示类（action=notice）不占「未处理告警」：健康总览按
            # ack_summary.open 统计（非 acked 一律计入 open），故直接记 acked，
            # 并用 ack_note 标明系统自动归档，避免被误读为人工确认。
            auto_archived = action == "notice"
            db.add(LiveDecisionEvent(
                live_session_id=self.session_id,
                gate=_MANUAL_INTERVENTION_GATE,
                layer="live_gate",
                action=action,
                stock_code=code,
                param_name="diff_qty",
                param_value=float(diff),
                requested_qty=int(virtual_qty),
                final_qty=int(real_qty),
                message=message,
                ack_status="acked" if auto_archived else "open",
                ack_note=("系统自动归档（仅提示，无需人工确认）"
                          if auto_archived else None),
                ack_at=(now_shanghai() if auto_archived else None),
            ))
        except Exception:  # noqa: BLE001 — 观测链路失败不得影响记账
            logger.exception(
                "record manual intervention decision failed (session %s, code %s)",
                self.session_id, code)
        # C1（2026-11-18）：差异台账（默认关闭）。带价格提示，供「以柜台为准」
        # 改账时取价（台账只存差异本身，不存价格列）。失败只告警。
        price_hint = None
        if portfolio_id is not None:
            try:
                port = self._approval_portfolio(int(portfolio_id))
                if port is not None:
                    price_hint = port._resolve_price(code)
            except Exception:  # noqa: BLE001
                price_hint = None
        detail = "direction=%s;reason=%s;action=%s" % (direction, reason, action)
        if price_hint is not None:
            detail += ";price=%s" % price_hint
        self._note_reconciliation_diff(
            "position", portfolio_id=portfolio_id, stock_code=code,
            expected=int(virtual_qty), actual=int(real_qty), detail=detail)

    def _mirror_bridge_positions(self, db: Session, positions: list, now) -> int:
        """以桥 /positions 镜面覆盖虚拟账本的数量/可卖/成本（覆盖不累加）。

        口径（2026-11-06 定稿）：
        - 数量/可卖一律以柜台为准；成本用券商合并均价（``m_dOpenPrice``），
          作为止损/止盈/整仓盈亏的唯一基准。平台成交只更新 ``strategy_cost``
          归因，不再用它反推风控基准成本；
        - 在途单（DB submitted/partial）覆盖的代码跳过——提交到成交回填之间
          的持仓变动由成交回填负责，此时覆盖会与在途成交方向打架；
        - 桥没有对应行（已清仓）不强行清零：交给本地成交记录与对账收口
          （2026-11-11 起由 ``_detect_counter_cleared_holdings`` 连续确认后清仓 +
          审计，收盘再由 ``_apply_close_counter_correction`` 兜底），避免桥瞬时
          漏行把真实持仓抹掉；
        - 真实数量 > 虚拟数量（继承仓/外部手工增仓）的新增部分，按真实市值
          从虚拟现金扣除——资金基准是「账户总资产」口径，不扣会与基准双计；
        - 幂等：同一快照反复调用结果相同；只有实际变化才发 position 事件，
          避免 60s 节拍把同一持仓刷屏。
        """
        real: Dict[str, tuple] = {}
        for r in positions:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            if not code:
                continue
            try:
                vol = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            try:
                cost = _position_cost(r, vol)
            except Exception:  # noqa: BLE001
                cost = Decimal("0")
            avail = _finite_or_none(r.get("available"))
            real[code] = (
                max(0, vol), avail, cost,
                # 市值口径 = 现价 × 数量（不是 数量×成本价）：新增/继承部分
                # 按真实市值扣虚拟现金，用成本会在建仓瞬间制造假盈亏。
                self._row_market_value(code, r, vol, cost),
            )
        if not real:
            return 0
        inflight = {
            row[0] for row in db.query(LiveOrder.stock_code).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status.in_(["submitted", "partial"]),
            ).all()
        }
        query_date = now.date() if hasattr(now, "date") else now
        changed = 0
        with self._book_lock:
            for code, (vol, avail, cost, mv_total) in real.items():
                if code in inflight:
                    continue
                holders = []
                for port in self.ctx.portfolios:
                    for ctx in (getattr(port, "strategies", None) or []):
                        pos = (getattr(ctx, "positions", None) or {}).get(code)
                        if pos is not None and pos.quantity > 0:
                            holders.append((port, ctx, pos))
                if not holders:
                    continue  # 账本无此仓 → 由 _import_external_positions 导入
                # 人工干预（观测）：平台台账 + 在途单解释不了的数量差 → 打标 + 审计。
                # 此刻在途单覆盖的代码已被 inflight 跳过，平台自身成交已由
                # backfill/apply 记进账本，剩下的差异只可能来自柜台侧人工/外部操作。
                virt_total = sum(p.quantity for _, _, p in holders)
                if vol != virt_total:
                    self._note_manual_intervention(
                        db, code, virt_total, vol,
                        direction=("increase" if vol > virt_total else "decrease"),
                        reason=("counter_gt_ledger" if vol > virt_total
                                else "counter_lt_ledger"),
                        action="notice",
                        source="bridge_mirror",
                        portfolio_id=holders[0][0].portfolio_id,
                    )
                weights = [pos.quantity for _, _, pos in holders]
                qty_alloc = (_allocate_proportional(weights, vol)
                             if len(holders) > 1 else [vol])
                try:
                    sellable = vol if avail is None else max(0, min(int(avail), vol))
                except (TypeError, ValueError, OverflowError):
                    sellable = vol
                avail_alloc = (
                    qty_alloc if sellable >= vol
                    else _allocate_proportional(weights, sellable))
                for i, (port, ctx, pos) in enumerate(holders):
                    qty = qty_alloc[i]
                    sell = min(avail_alloc[i], qty)
                    before_qty, before_cost = pos.quantity, pos.avg_cost
                    pos.mirror_bridge(qty, sell, cost, query_date)
                    if cost <= 0:
                        # B5：柜台成本为负/未知 → avg_cost 已被 mirror_bridge 置 0
                        # （未知标记），止损/止盈阈值判断跳过（移动止损仍生效，
                        # 只看持仓期最高价）；一次性 risk 事件提示人工指定成本基准
                        # （同会话同票去重）。
                        self._note_cost_unknown(code, qty)
                    # 真实数量超出虚拟账本的部分 = 继承仓/外部手工增仓，其市值
                    # 已包含在资金基准（账户总资产）里 → 扣等额虚拟现金，避免双计。
                    # 例外（2026-11-10）：数量增但总成本未增 = 送转/拆股等股本变动
                    # （券商合并均价被摊薄），不是新买入 → **不扣现金**，否则虚拟
                    # 净值凭空少掉增量市值（假回撤 → 可能误触 max_drawdown 熔断）。
                    added = qty - before_qty
                    if added > 0 and mv_total > 0:
                        if _is_share_count_change(before_qty, before_cost, qty, cost):
                            if code not in self._share_change_noted:
                                self._share_change_noted.add(code)
                                logger.info(
                                    "bridge mirror: %s 数量 %d -> %d 且合并均价 %s -> %s"
                                    "（总成本未增）= 送转/拆股等股本变动，不扣虚拟现金"
                                    "（session %s）",
                                    code, before_qty, qty, before_cost, cost,
                                    self.session_id,
                                )
                            # C5：启发式识别也落公司行为台账（只记事件、不改账），
                            # 与手工台账同表同口径，审计可与回测侧对照。
                            self._record_heuristic_share_change(
                                db, port, code, int(added))
                        else:
                            self._deduct_inherited_value(
                                port,
                                mv_total / Decimal(vol) * Decimal(added),
                                "mirror",
                            )
                    removed = before_qty - qty
                    if removed > 0:
                        # 对称口径（2026-11-11）：柜台少掉的量 = 人工/外部卖出，
                        # 该部分市值按账面成本退回虚拟现金。不退回则虚拟净值凭空
                        # 少掉这部分（假回撤 → 可能误触 max_drawdown 熔断）。
                        # 用成本而非现价：账面按成本出仓，盈亏中性、不制造假收益。
                        self._credit_released_value(
                            port, before_cost * Decimal(removed), "mirror")
                    if pos.quantity == before_qty and pos.avg_cost == before_cost:
                        continue
                    changed += 1
                    logger.info(
                        "bridge mirror: %s %d -> %d (available=%d cost %s -> %s, "
                        "portfolio %s strategy %s, session %s)",
                        code, before_qty, pos.quantity, sell,
                        before_cost, pos.avg_cost, port.portfolio_id,
                        ctx.strategy_id, self.session_id)
                    self._emit("position", {
                        "portfolio_id": port.portfolio_id,
                        "strategy_id": ctx.strategy_id,
                        "stock_code": code,
                        "quantity": pos.quantity,
                        "avg_cost": float(dec_price(pos.avg_cost) or 0),
                        "market_value": float(dec_money(pos.market_value) or 0),
                        "pnl": 0,
                        "reason": "bridge_mirror",
                    })
        return changed

    def _detect_counter_cleared_holdings(
        self, db: Session, positions: list, now, account_ok: bool = True
    ) -> int:
        """柜台持仓行消失 → 连续确认后按「人工/外部清仓」清理虚拟账本并留审计。

        背景（2026-11-11）：用户在柜台把平台账内的仓手工卖光后，``/positions`` 里
        该代码整行消失（不是 0 股残行）。旧实现「桥没有对应行不强行清零」会让虚拟
        账本永久保留幽灵持仓：风控仍按它算止损/止盈并产生卖单（柜台拒单刷屏），
        收盘对账只告警不修正 → 幽灵仓跨日不消失。

        保守判据（缺一不可）：⓪``account_ok``=本轮账户读取可信（持仓空表且资产
        口径不可信时由调用方传 False：引擎未就绪/查询异常返回空表 ≠ 清仓，
        2026-11-13 实证误清三仓）；①本轮持仓读取成功（调用方已过滤读取失败）；
        ②该代码不在本轮真实持仓；③无在途平台单；④**连续**
        ``_COUNTER_ABSENT_CONFIRM`` 次采集都缺（单次返回不完整不得清仓）。满足才
        清零虚拟持仓 + 按账面成本退回虚拟现金 + 落 ``manual_intervention`` 审计
        （action=apply）。``account_ok=False`` 时**只发 notice、不累计确认、绝不清仓**。

        幂等：清仓后 quantity=0，下一轮自然跳过；``_counter_absent_streak`` 同步清空。
        """
        real_codes = set()
        for r in positions:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            if not code:
                continue
            try:
                vol = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if vol > 0:
                real_codes.add(code)
        inflight = {
            row[0] for row in db.query(LiveOrder.stock_code).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status.in_(["submitted", "partial"]),
            ).all()
        }
        query_date = now.date() if hasattr(now, "date") else now
        cleared = 0
        for port in self.ctx.portfolios:
            for ctx in (getattr(port, "strategies", None) or []):
                for code, pos in list((getattr(ctx, "positions", None) or {}).items()):
                    if pos is None or pos.quantity <= 0:
                        self._counter_absent_streak.pop(code, None)
                        continue
                    if code in real_codes:
                        self._counter_absent_streak.pop(code, None)
                        continue
                    if code in inflight:
                        continue
                    if not account_ok:
                        # 账户读取不可信（引擎未就绪/资产口径异常）：空表 ≠ 人工清仓。
                        # 只打标告警（notice，按 code/虚拟量/实量每日去重），不累计
                        # 确认次数、绝不进 apply 清仓分支。
                        self._note_manual_intervention(
                            db, code, pos.quantity, 0, direction="decrease",
                            reason="counter_position_gone_unverified",
                            action="notice", source="counter_gone",
                            portfolio_id=port.portfolio_id)
                        # 与上面的「account snapshot skipped」同源：不可信读取会持续
                        # 数小时，逐圈 WARNING 属重复噪音；人工干预本身已由
                        # _note_manual_intervention 每代码每日打一条 WARNING + 落库。
                        logger.debug(
                            "counter position row missing but account read "
                            "untrusted → notice only: %s (virtual=%d, session %s)",
                            code, pos.quantity, self.session_id)
                        continue
                    streak = self._counter_absent_streak.get(code, 0) + 1
                    self._counter_absent_streak[code] = streak
                    if streak < _COUNTER_ABSENT_CONFIRM:
                        logger.warning(
                            "counter position row missing, awaiting confirmation "
                            "%d/%d: %s (virtual=%d, session %s)",
                            streak, _COUNTER_ABSENT_CONFIRM, code,
                            pos.quantity, self.session_id)
                        continue
                    qty = pos.quantity
                    released = (pos.avg_cost or Decimal("0")) * Decimal(int(qty))
                    with self._book_lock:
                        self._credit_released_value(port, released, "counter_gone")
                        pos.mirror_bridge(0, 0, None, query_date)
                    self._counter_absent_streak.pop(code, None)
                    self._note_manual_intervention(
                        db, code, qty, 0, direction="decrease",
                        reason="counter_position_gone", action="apply",
                        source="counter_gone", portfolio_id=port.portfolio_id)
                    self._emit("position", {
                        "portfolio_id": port.portfolio_id,
                        "strategy_id": ctx.strategy_id,
                        "stock_code": code,
                        "quantity": 0,
                        "avg_cost": 0.0,
                        "market_value": 0.0,
                        "pnl": 0,
                        "reason": "manual_clear",
                    })
                    cleared += 1
        if cleared:
            logger.warning(
                "manual/external clear: %d holding(s) removed from virtual ledger "
                "because counter no longer reports them (session %s)",
                cleared, self.session_id)
        return cleared

    def _note_cost_unknown(self, code: str, volume: int) -> None:
        """柜台成本为负/未知：记一次性 WARN + risk 事件（同会话同代码只一条）。

        B5（2026-11-10）：cost<=0 不再用「市值÷数量」（=现价）冒充成本——
        那会让盈亏恒 0、风控形同失效且成本随价格每轮漂移。现在 Position.avg_cost
        保持 0（未知）。
        2026-11-11 文案校正：跳过的是**止损/止盈的阈值判断**（无成本基准）；
        **移动止损仍生效**——它只依赖「持仓期最高价」这条价格序列，不看成本
        （`risk_manager.check_trailing_stop`），是负成本/未知成本仓唯一的保护。
        展示侧同样按「成本未知」呈现，不显示漂移的现价。
        """
        if code in self._no_cost_warned:
            return
        self._no_cost_warned.add(code)
        logger.warning(
            "position %s x%d has negative/unknown broker cost — stop-loss / "
            "take-profit skipped (trailing-stop still active); set a cost basis "
            "manually; session %s",
            code, volume, self.session_id)
        self._emit("risk", {
            "rule": "position_cost_unknown",
            "stock_code": code,
            "quantity": int(volume),
            "session_id": self.session_id,
            "message": ("持仓 %s 柜台成本为负/未知（送转分红后常见），"
                        "该票不参与止损/止盈阈值判断，移动止损仍生效，"
                        "请人工指定成本基准"
                        % code),
        })

    def _import_external_positions(
        self, db: Session, positions: list, now,
        prev_peaks: Optional[Dict[str, Decimal]] = None,
        anchored_codes: Optional[Set[str]] = None,
    ) -> int:
        """真实持仓中虚拟账本缺失的代码 → 导入为对齐仓（挂主策略，纳入风控）。

        池内判定（2026-11-10）：代码属于某个组合股票池 → 仍按原逻辑归属并
        参与风控；**不属于任何池 → 不兜底归属**，只上报 out_of_pool_position，
        仓位留在展示层（engine_external_positions 的「外部持仓」行），不进
        虚拟账本（不占槽位、不参与风控、平台不代卖）。

        幂等：虚拟已有（quantity>0）→ 跳过；在途 BUY 覆盖的代码跳过
        （成交回填后自然进虚拟账本，重复导入会双计）。
        **池内**导入仓的市值同时从虚拟现金扣除——各组合虚拟现金起账 = 该组合配置资金
        （分账不分池，2026-11-11 P1-①），池内继承仓是「已用掉的配置资金」，不扣会与
        起账现金双计（净值虚高 → 单仓放大）。池外仓**不扣**：不进虚拟账本 → 不进虚拟
        现金/净值/回撤分母（P1-②），只在展示层单列「池外（不参与业绩）」。"""
        imported = 0
        imported_shares = 0
        deducted_value = Decimal("0")
        skipped_zero = 0
        no_code = 0
        out_of_pool = []  # [(code, volume)]：不在任何组合股票池
        no_attr = []  # [(code, volume)]：所有组合都没有策略 → 跳过且不受风控
        pools = self._pool_codes_by_portfolio or {}
        # 起账是否按当前市值扣减继承仓（会话级开关，默认 1）。取失败按默认开。
        adopt_inherited = True
        try:
            _sess_row = db.query(LiveSession).filter(
                LiveSession.id == self.session_id).first()
            if _sess_row is not None:
                adopt_inherited = bool(
                    getattr(_sess_row, "adopt_inherited_positions", True))
        except Exception:  # noqa: BLE001
            adopt_inherited = True
        for r in positions:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            if not code:
                # 换行/未知形状：以前在这里静默 continue（QMT 桥行只有
                # instrument+exchange，15 只持仓被全部丢掉且无任何日志）
                no_code += 1
                continue
            try:
                vol = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if vol <= 0:
                # 通达信/同花顺卖出后持仓表保留 0 股残行；不得导入成虚拟持仓
                skipped_zero += 1
                continue
            if pools and not any(
                    code in (pools.get(p.portfolio_id) or ())
                    for p in self.ctx.portfolios):
                # 柜台持仓不在任何组合股票池：**不做兜底归属**（2026-11-10）。
                # 只登记上报 + 展示层作为「外部持仓」行（engine_external_positions），
                # 不进任何组合策略的虚拟账本 → 不参与风控、不占槽位、不产生卖单；
                # 与 live_sell_scope=platform_only 同一口径。需要纳入策略时，
                # 把代码加入对应组合股票池，下一轮采集自动按池内仓导入。
                out_of_pool.append((code, vol))
                continue
            target = self._strategy_ctx_for_code(code)
            if target is None:
                # 所有已加载组合都没有策略：保持跳过语义（不进账本/不参与风控），
                # 但必须可见——否则真实仓位完全暴露于无保护状态且无任何痕迹
                no_attr.append((code, vol))
                continue
            port, ctx = target
            held = ctx.positions.get(code)
            if held is not None and held.quantity > 0:
                continue
            if anchored_codes and code in anchored_codes:
                # 接缝锚点已含该仓（重启从 seam_cash 起账时已按起账价扣过一次），
                # 不得再按当日现价扣一次——否则每次重启虚拟现金都随行情变一个数。
                continue
            inflight = db.query(LiveOrder).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.stock_code == code,
                LiveOrder.trade_type == "buy",
                LiveOrder.status.in_(["submitted", "partial"]),
            ).first()
            if inflight is not None:
                continue
            try:
                cost = _position_cost(r, vol)
            except Exception:  # noqa: BLE001
                cost = Decimal("0")
            if cost <= 0:
                self._note_cost_unknown(code, vol)
            pos = held if held is not None else Position(
                code, lot_size=self._engine._lot(code))
            # 与 _mirror_bridge_positions 同口径：数量/可卖/成本都以桥行镜像，
            # 不用 pos.buy（那会把 buy_time 记成今日 → T+1 当天不可卖）。
            try:
                avail = _finite_or_none(r.get("available"))
            except Exception:  # noqa: BLE001
                avail = None
            pos.mirror_bridge(vol, avail, cost,
                              now.date() if hasattr(now, "date") else now)
            # 继承仓市值从起账现金扣除：资金基准（baseline_value / live_capital）
            # 是「账户总资产」口径，继承仓本就包含在该基准里，不扣会双计。
            # 2026-11-16 资金基准对齐：按**当前市值**扣减（不是成本市值），并把起账
            # 估值价锚定在同一价格 → 起账净值严格等于资金基准，不产生开机假回撤
            # （旧口径扣成本、按市价估值，首帧凭空 -2.87%）。价格逐级回退：
            # recover 从最近账户快照种下的 _price_snapshot → 行内现价字段 →
            # 行市值÷股数 → 成本；取不到则跳过扣减并保持成本口径（绝不硬造现金）。
            inherited = Decimal("0")
            if adopt_inherited:
                px = None
                try:
                    px = port._price_snapshot.get(code)
                except Exception:  # noqa: BLE001
                    px = None
                if px is None or px <= 0:
                    for _price_key in ("price", "current_price", "last_price", "cur_price"):
                        raw_px = r.get(_price_key)
                        if raw_px is None:
                            continue
                        try:
                            cand = Decimal(str(raw_px))
                        except Exception:  # noqa: BLE001
                            continue
                        if cand > 0:
                            px = cand
                            break
                if px is None or px <= 0:
                    mv = _position_market_value(r, vol, cost)
                    if mv > 0 and vol > 0:
                        px = mv / Decimal(int(vol))
                if px is not None and px > 0:
                    inherited = (Decimal(int(vol)) * px).quantize(Decimal("0.01"))
                    port._price_snapshot[code] = px
                    if inherited > 0:
                        with self._book_lock:
                            self._deduct_inherited_value(port, inherited, "import")
                        deducted_value += inherited
            # 峰值恢复：上次快照记录的历史最高价 > 成本 → 还原（移动止损基准
            # 跨重启不丢）。无历史记录时**用柜台成本兜底**（2026-11-07）：
            # 继承仓若在行情轮询窗口外启动/该票无 bar，`update_high(close)` 从未
            # 执行，峰值恒为 0 → 快照该列永远 NULL → 重启后移动止损从当根 bar
            # 收盘重新起算（= 重启即免疫）。用成本而非现价作起点：成本是已知的
            # 真实入场基准，从成本起算严格紧于从现价起算，且不依赖行情；代价是
            # 「已从真实历史高点回撤、但仍在成本×(1-阈值) 上方」的继承仓不会
            # 因历史高点触发（历史高点不可得，属可接受取舍）。
            prev_hp = (prev_peaks or {}).get(code)
            before_hp = pos.highest_price or Decimal("0")
            if prev_hp and prev_hp > 0:
                pos.update_high(prev_hp)
            elif cost > 0:
                pos.update_high(cost)
            # 方案 E：导入仓的起点峰值同样落库（只升不降），下次重启即可读表
            if (pos.highest_price or Decimal("0")) > before_hp:
                self._note_peak_raised(
                    port.portfolio_id, code, pos.highest_price, now, "import")
            ctx.positions[code] = pos
            imported += 1
            imported_shares += vol
            # 动态扩池：导入仓纳入快照合成/行情轮询 → _check_risks 才能对其
            # 执行止损/止盈/移动止损（否则 stock_code not in bar.stocks 被跳过）
            if self._snapshot_synth is not None:
                try:
                    self._snapshot_synth.add_codes([code])
                except Exception:  # noqa: BLE001
                    logger.exception("synth add_codes error (session %s)", self.session_id)
            if self._bar_poller is not None and hasattr(self._bar_poller, "add_codes"):
                try:
                    self._bar_poller.add_codes([code])
                except Exception:  # noqa: BLE001
                    logger.exception("poller add_codes error (session %s)", self.session_id)
            self._emit("alignment_import", {
                "session_id": self.session_id,
                "stock_code": code,
                "quantity": vol,
                "cost_price": float(dec_price(cost) or 0),
                "portfolio_id": port.portfolio_id,
                "strategy_id": ctx.strategy_id,
                "message": "外部持仓导入：真实账户 %s ×%d（成本 %s）纳入 %d/%d 风控"
                           % (code, vol, fmt_price(cost), port.portfolio_id,
                              ctx.strategy_id),
            })
        # 外部持仓快照：本轮真实行中「未进入任何虚拟账本」的部分（池外仓、无策略
        # 组合、在途 BUY 覆盖）。只读展示用——不写入虚拟账本、不参与风控/槽位/卖出，
        # 也不影响本函数上面对池内仓的导入逻辑。
        virtual_codes = set()
        for p in self.ctx.portfolios:
            for ctx in p.strategies:
                for vcode, vpos in ctx.positions.items():
                    if getattr(vpos, "quantity", 0) > 0:
                        virtual_codes.add(vcode)
        snapshot = []
        for r in positions:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            if not code or code in virtual_codes:
                continue
            try:
                vol = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if vol <= 0:
                continue
            try:
                cost = _position_cost(r, vol)
            except Exception:  # noqa: BLE001
                cost = Decimal("0")
            try:
                # 逐只市值 = 现价 × 数量（成本只在完全无价时兜底）
                mv = self._row_market_value(code, r, vol, cost)
            except Exception:  # noqa: BLE001
                mv = Decimal("0")
            snapshot.append({
                "symbol": code,
                "volume": vol,
                "available": _finite_or_none(r.get("available")),
                # 成本 <=0（送转后负数/柜台无效值）→ 0，前端显示「成本未知」
                "cost": float(cost) if cost and cost > 0 else 0.0,
                "market_value": float(mv) if mv and mv > 0 else 0.0,
            })
        self._external_positions = snapshot
        if skipped_zero:
            if skipped_zero != self._zero_skipped_reported:
                logger.info(
                    "alignment import skipped %d zero-quantity position row(s) "
                    "(session %s)", skipped_zero, self.session_id)
                self._zero_skipped_reported = skipped_zero
            else:
                # 同值重复（5s 采集节拍）降 DEBUG，避免 INFO 刷屏
                logger.debug(
                    "alignment import skipped %d zero-quantity position row(s) "
                    "(session %s)", skipped_zero, self.session_id)
        else:
            # 零股行消失 → 重置；下次再出现按「首次」报 INFO
            self._zero_skipped_reported = None
        # 导入成功：可辨识的汇总日志（排障时一眼确认账本是否真写入）
        if imported:
            logger.info(
                "import legacy positions: %d codes, total %d shares, "
                "inherited market value %s deducted from virtual cash (session %s)",
                imported, imported_shares, deducted_value, self.session_id)
        if no_code:
            if not self._no_code_rows_reported:
                logger.warning(
                    "import legacy positions: %d real position row(s) skipped, "
                    "no usable code (symbol / instrument+exchange both empty) "
                    "(session %s)", no_code, self.session_id)
                self._no_code_rows_reported = True
        else:
            self._no_code_rows_reported = False
        self._report_out_of_pool(db, out_of_pool)
        self._report_no_attributable(no_attr)
        return imported

    def _report_out_of_pool(self, db, rows: list) -> None:
        """池外持仓显式上报（2026-11-10 起：池外仓**不再兜底归属**）。

        代码不属任何组合股票池的外部仓只在展示层作为「外部持仓」行可见，
        不进虚拟账本 → 不参与风控、不占槽位、不产生卖单（与 platform_only
        同一口径）。需要纳入策略时，把代码加入对应组合股票池即可。
        同批代码集合去重，避免每轮采集（60s）重复入决策流刷屏。
        另落**一条汇总型**决策事件（gate=out_of_pool_position/action=notice）
        让工作台「决策/拦截」列表可见，每会话每日最多一条（逐票明细只走
        日志 + SSE risk，不逐票落表）。
        """
        self._ensure_out_of_pool_ignored(db)
        rows = [(c, v) for c, v in rows
                if str(c).upper() not in self._out_of_pool_ignored]
        codes = {c for c, _ in rows}
        if not rows:
            self._out_of_pool_reported = set()  # 恢复后可再次上报
            return
        if codes == self._out_of_pool_reported:
            return  # 同一批池外持仓已报过，去重防 5s 刷屏
        self._out_of_pool_reported = set(codes)
        for code, vol in rows:
            logger.warning(
                "alignment import: out-of-pool position (session %s) "
                "code=%s quantity=%d reason=不在任何组合股票池（不归属、不进风控）",
                self.session_id, code, vol)
        logger.warning(
            "alignment import: %d out-of-pool position(s) detected (session %s): %s",
            len(rows), self.session_id, ", ".join("%s×%d" % r for r in rows))
        quantities = {c: v for c, v in rows}
        detail = ", ".join("%s×%d" % r for r in rows)
        message = ("柜台持有但不在任何组合股票池：%s。这些为外部持仓，"
                   "不参与策略风控与槽位、平台不代卖（仅在持仓列表展示）；"
                   "如需纳入策略管理，请把代码加入对应组合股票池。" % detail)
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "rule": "out_of_pool_position",
            "count": len(rows),
            "codes": sorted(codes),
            "quantities": quantities,
            "message": message,
        })
        self._note_out_of_pool_decision(db, rows, message)

    # ---------------- I3 池外外部仓处置 ----------------
    def _ensure_out_of_pool_ignored(self, db=None) -> None:
        """首次上报前从库加载「永久忽略」集合（每引擎实例只查一次）。"""
        if self._out_of_pool_ignored_loaded:
            return
        self.reload_out_of_pool_decisions(db)

    def reload_out_of_pool_decisions(self, db=None) -> None:
        """重载 ignore 集合（人工处置后立即生效；未迁移时静默为空集）。"""
        own = False
        try:
            if db is None:
                db = self._db_session_factory()
                own = db is not None
            if db is None:
                return
            try:
                rows = (
                    db.query(LiveOutOfPoolDecision)
                    .filter(
                        LiveOutOfPoolDecision.live_session_id == self.session_id,
                        LiveOutOfPoolDecision.action == "ignore",
                    )
                    .all()
                )
            except Exception:  # noqa: BLE001 — 未执行迁移时按无忽略处理
                rows = []
            self._out_of_pool_ignored = {
                str(r.stock_code).upper() for r in rows}
            self._out_of_pool_ignored_loaded = True
        finally:
            if own and db is not None:
                db.close()

    def include_pool_code(self, portfolio_id: int, code: str) -> None:
        """一键纳入后刷新内存：池代码立即生效、解除忽略、允许重新上报。"""
        code = str(code or "").upper()
        pid = int(portfolio_id)
        bucket = self._pool_codes_by_portfolio.get(pid)
        if bucket is None:
            bucket = set()
            self._pool_codes_by_portfolio[pid] = bucket
        elif not isinstance(bucket, set):
            bucket = set(bucket)
            self._pool_codes_by_portfolio[pid] = bucket
        bucket.add(code)
        self._out_of_pool_ignored.discard(code)
        self._out_of_pool_reported = set()

    def _note_out_of_pool_decision(self, db, rows: list, message: str) -> None:
        """落一条汇总型决策事件（每会话每日最多一条，防 60s 轮询刷表）。

        逐票明细仍只走日志与 SSE risk；表里只有一条汇总（代码×数量清单在
        message 里）。**不做 200 字符截断**：该事件每会话每日一条，完整入库
        才不会把结论句「请把代码加入对应组合股票池」切掉（2026-11-10 实证
        9 只池外仓时 212 字符被切到「…请把」）。写库失败只记异常，不影响
        导入/交易主链路（观测链路）。
        """
        today = now_shanghai().date()
        if self._out_of_pool_event_day == today:
            return
        # 进程重启会让内存去重归零（今天 15:06 与 15:44 两次重启已实证重复落表），
        # 故以「当日已落库的行」为准：created_at 存 UTC，按上海日界换算。
        day_start_utc = datetime.combine(today, datetime.min.time()) - timedelta(hours=8)
        try:
            existing = (
                db.query(LiveDecisionEvent.id)
                .filter(
                    LiveDecisionEvent.live_session_id == self.session_id,
                    LiveDecisionEvent.gate == "out_of_pool_position",
                    LiveDecisionEvent.created_at >= day_start_utc,
                    LiveDecisionEvent.created_at < day_start_utc + timedelta(days=1),
                )
                .first()
            )
        except Exception:  # noqa: BLE001 查询失败不阻断写库
            existing = None
        if existing is not None:
            self._out_of_pool_event_day = today
            return
        self._out_of_pool_event_day = today
        payload = {
            "session_id": self.session_id,
            "portfolio_id": None,
            "strategy_id": None,
            "stock_code": None,
            "gate": "out_of_pool_position",
            "layer": "live_gate",
            "action": "notice",
            "param_name": "out_of_pool_count",
            "param_value": len(rows),
            "actual_value": None,
            "requested_qty": None,
            "final_qty": None,
            "message": message,
            "bar_time": None,
        }
        try:
            db.add(LiveDecisionEvent(
                live_session_id=self.session_id,
                gate=payload["gate"],
                layer=payload["layer"],
                action=payload["action"],
                param_name=payload["param_name"],
                param_value=payload["param_value"],
                message=payload["message"],
            ))
        except Exception:  # noqa: BLE001 — 观测链路失败不得影响导入
            logger.exception(
                "record out-of-pool decision event failed (session %s)",
                self.session_id)
            return
        self._emit("decision", payload)

    def _report_no_attributable(self, rows: list) -> None:
        """无任何可归属组合策略时的跳过上报（不改变导入行为，只让静默分支可见）。

        该分支仍 ``continue`` 跳过：仓位不进虚拟账本、不参与风控、不生成卖单，
        因此真实仓位处于「完全无风控保护」状态，必须显式告警 + SSE 事件。
        """
        codes = {c for c, _ in rows}
        if not rows:
            self._no_attr_reported = set()  # 配置恢复后可再次上报
            return
        if codes == self._no_attr_reported:
            return  # 同一批已报过，去重防 5s 刷屏
        self._no_attr_reported = set(codes)
        for code, vol in rows:
            logger.warning(
                "alignment import: no attributable portfolio (session %s) "
                "code=%s quantity=%d reason=会话无可归属组合策略，该仓位未纳入风控",
                self.session_id, code, vol)
        logger.warning(
            "alignment import: %d position(s) skipped without attributable "
            "portfolio (session %s): %s",
            len(rows), self.session_id, ", ".join("%s×%d" % r for r in rows))
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "rule": "no_attributable_portfolio",
            "count": len(rows),
            "codes": sorted(codes),
            "quantities": {c: v for c, v in rows},
            "message": "会话无可归属组合策略：%s。该仓位完全不受风控保护，"
                       "请检查会话组合/策略配置（未导入虚拟账本，不参与风控）。"
                       % ", ".join("%s×%d" % r for r in rows),
        })

    def _on_bridge_slow(self, endpoint: str, elapsed: float,
                        summary: Optional[dict] = None) -> None:
        """桥单次调用超慢阈值告警（dispatcher 回调）。

        dispatcher 已按「会话」维度做窗口节流（每窗口最多一条，同一分钟内的多个
        端点合并）：``summary`` 非空表示上一窗口内还有被节流的慢请求，字段为
        ``{count, slowest_endpoint, slowest_elapsed_seconds, window_seconds}``。

        与「桥不可达/协议错误」区分：桥在线但响应慢（进程内查询排队），
        下单可能超时后转在途；只做观测告警，不改变交易行为。
        """
        summary = summary or {}
        prev_count = int(summary.get("count") or 0)
        message = "交易桥响应缓慢：%s 单次耗时 %.1fs" % (endpoint, elapsed)
        if prev_count:
            message += "；上一 %ss 窗口内另有 %d 次慢请求，最慢 %s %.1fs" % (
                int(float(summary.get("window_seconds") or 0)),
                prev_count,
                summary.get("slowest_endpoint") or endpoint,
                float(summary.get("slowest_elapsed_seconds") or 0.0),
            )
        message += ("。桥内查询排队，下单可能超时后转在途（等待委托回查认领），"
                    "与桥不可达/协议错误不同。")
        logger.warning(
            "bridge slow response: endpoint=%s elapsed=%.2fs (session %s)%s",
            endpoint, elapsed, self.session_id,
            " prev_window_count=%d" % prev_count if prev_count else "",
        )
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "rule": "bridge_slow",
            "endpoint": endpoint,
            "elapsed_seconds": round(float(elapsed), 2),
            "window_slow_count": prev_count,
            "slowest_endpoint": summary.get("slowest_endpoint"),
            "slowest_elapsed_seconds": summary.get("slowest_elapsed_seconds"),
            "message": message,
        })

    def _volume_cap_shares(self, code: str) -> Optional[int]:
        """最近完成 1m bar 成交量（股）——快照合成器出口已把手换算为股，
        与回测 TQ K 线量纲一致。无合成器/无 bar → None。"""
        if self._snapshot_synth is None:
            return None
        try:
            bars = self._snapshot_synth.completed_bars([code], 2).get(code) or []
        except Exception:  # noqa: BLE001
            return None
        if not bars:
            return None
        v = bars[-1].get("volume")
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _latest_price_for_requote(self, code: str) -> Optional[Decimal]:
        """H4 自适应追价价源：最近完成 1m bar 收盘价（与成交量同源）。

        无合成器/无 bar/收盘价非法 → None，调用方回退固定 ±1 tick。
        """
        if self._snapshot_synth is None:
            return None
        try:
            bars = self._snapshot_synth.completed_bars([code], 2).get(code) or []
        except Exception:  # noqa: BLE001
            return None
        if not bars:
            return None
        try:
            price = Decimal(str(bars[-1].get("close")))
        except (ArithmeticError, TypeError, ValueError):
            return None
        return price if price > 0 else None

    def _daily_reference_volume(self, code: str, trade_date: date) -> Optional[int]:
        """前 5 个有效交易日日均成交量（股），严格不含 trade_date 及以后。

        与回测 ``build_volume_ref_by_day`` 同口径：TQ 日线 Volume 单位=股，
        只取 ``date < trade_date`` 的完整交易日；不足 5 日按已有天数均值；
        无历史/取数失败 → None（调用方 fail-open 留痕），绝不回退当日量。
        按 (code, 交易日) 缓存，失败也缓存 None，避免盘中反复打 TQ。
        """
        key = (code, trade_date)
        if key in self._daily_volume_ref_cache:
            return self._daily_volume_ref_cache[key]
        ref: Optional[int] = None
        try:
            from core.tq.data import TQData
            end = (trade_date - timedelta(days=1)).isoformat()
            start = (trade_date - timedelta(days=21)).isoformat()
            raw = TQData().get_history_raw(
                [code], ["1d"], start=start, end=end,
                dividend_type="none", count=-1)
            vol_df = (raw.get("1d") or {}).get("Volume")
            if vol_df is not None and code in getattr(vol_df, "columns", []):
                vals: List[float] = []
                for dt, v in zip(vol_df.index, vol_df[code].to_list()):
                    try:
                        d = dt.date() if hasattr(dt, "date") else dt
                    except Exception:  # noqa: BLE001
                        continue
                    if d is None or d >= trade_date or v is None:
                        continue
                    try:
                        fv = float(v)
                    except (TypeError, ValueError):
                        continue
                    if fv > 0:
                        vals.append(fv)
                vals = vals[-5:]
                if vals:
                    ref = int(sum(vals) / len(vals))
        except Exception as exc:  # noqa: BLE001
            logger.warning("日线参考量取数失败 %s@%s: %s", code, trade_date, exc)
        self._daily_volume_ref_cache[key] = ref
        return ref

    def _latest_bar_snapshot(self, code: str) -> Optional[dict]:
        """最近一根已完成 1m bar（快照合成），无则 None（盘前/停牌/通道未启用）。"""
        if self._snapshot_synth is None:
            return None
        try:
            bars = self._snapshot_synth.completed_bars([code], 2).get(code) or []
        except Exception:  # noqa: BLE001
            return None
        return bars[-1] if bars else None

    def _apply_volume_cap(self, order, portfolio: Portfolio) -> None:
        """双层成交量闸门（2026-11-19，参数拆分后的实盘口径）。

        - 日线层：单笔 ≤ 前 5 个有效交易日日均量（股）× volume_limit_ratio，
          与回测统一、严格不含当日（无前视）；
        - 分钟层：**单次提交** ≤ 最近完成 1m bar 量（股，合成器出口已由手换算）
          × minute_volume_limit_ratio（独立参数；未配置 NULL 时回落到日线
          volume_limit_ratio，即默认 4%，不硬编码 10%——放宽单次可吃比例等同
          改风险偏好）；
        本次可提交量取两层较小值。缩掉的差额注册进当日残量补单队列，由后续
        新 1m bar 按同一口径续发，不再直接改 quantity 后丢弃（默认行为，无开关）。

        盘前无已完成 1m bar：按日线口径放行，并落 ``volume_cap/daily_fallback``
        事件（可事后追溯）；日线基准也取不到 → fail-open 留痕。
        残量 chunk 自带 ``_volume_residual_chunk``（tick 已算过量）→ 直接放行。
        """
        if getattr(order, "_volume_residual_chunk", False):
            return
        # 追价重下（撤单后同一张单加价重报）：数量已在首报时过闸，重报不再缩量，
        # 否则会为同一逻辑单重复登记残量（首报已登记「目标−首报量」，重报再缩
        # 会重复计入队列 → 累计目标大于信号目标）。
        if getattr(order, "_requote", False):
            return
        if not getattr(portfolio, "volume_limit_enabled", False):
            return
        daily_ratio = getattr(portfolio, "volume_limit_ratio", None)
        minute_ratio = getattr(portfolio, "minute_volume_limit_ratio", None)
        if minute_ratio is None:
            # NULL 回落：与日线占比一致（现存组合 volume_limit_ratio=4%），
            # 保持改动前的风险偏好；10% 仅作为显式可选值。
            minute_ratio = (daily_ratio if daily_ratio is not None
                            else Decimal("0.04"))
        target = int(order.quantity)
        if target <= 0:
            return
        trade_date = (order.bar_time.date() if order.bar_time
                      else now_shanghai().date())
        daily_ref = self._daily_reference_volume(order.stock_code, trade_date)
        bar = self._latest_bar_snapshot(order.stock_code)
        bar_vol: Optional[int] = None
        if bar is not None:
            try:
                # 合成器出口已统一为股（原为快照原始单位手），此处不再 ×100。
                bar_vol = int(bar.get("volume") or 0)
            except (TypeError, ValueError):
                bar_vol = None

        caps: List[Tuple[str, int]] = []
        if daily_ratio and daily_ratio > 0 and daily_ref:
            caps.append(("daily", int(Decimal(str(daily_ratio)) * Decimal(int(daily_ref)))))
        minute_ratio_f = Decimal(str(minute_ratio or 0))
        if minute_ratio_f > 0 and bar_vol and bar_vol > 0:
            caps.append(("minute", int(minute_ratio_f * Decimal(int(bar_vol)))))
        if not caps:
            self._rec_live(
                "volume_cap", "fail_open", portfolio, order,
                requested_qty=target, final_qty=target,
                message="成交量约束无可用基准（近5日均量=%s 股，1m bar 量=%s 股），放行不缩量"
                        % (daily_ref, bar_vol),
            )
            return

        cap_shares = min(c for _, c in caps)
        if not bar_vol:
            # 盘前兜底显式化：无 1m bar 时按日线口径放行并留痕（放行/缩量都记，
            # 可事后追溯「这根单的分钟闸门未生效、只用了日线基准」）。
            self._rec_live(
                "volume_cap", "daily_fallback", portfolio, order,
                requested_qty=target, final_qty=min(target, cap_shares),
                message="盘前无已完成 1m bar：按日线口径放行（近5日均量 %s 股 ×%s = %d 股）"
                        % (daily_ref, daily_ratio, cap_shares),
            )
        if target <= cap_shares:
            return
        lot = self._engine._lot(order.stock_code)
        is_buy = order.trade_type.value == "BUY"
        submit_qty = (cap_shares // lot) * lot if is_buy else cap_shares
        if is_buy and submit_qty < lot:
            submit_qty = 0
        residual = target - submit_qty
        if residual > 0:
            self._register_volume_residual(portfolio, order, residual)
        if submit_qty <= 0:
            order._volume_capped_out = True
            self._rec_live(
                "volume_cap", "queue", portfolio, order,
                requested_qty=target, final_qty=0,
                message="成交量约束：本次可提交 0 股（上限 %d 股不足一手），"
                        "整单 %d 股转当日补单队列" % (cap_shares, target),
            )
            return
        order.quantity = submit_qty
        self._rec_live(
            "volume_cap_shrink", "shrink", portfolio, order,
            requested_qty=target, final_qty=submit_qty,
            message="成交量约束：请求 %d 股 > 上限 %d 股（%s），本次提交 %d 股，"
                    "残量 %d 股转当日补单队列"
                    % (target, cap_shares,
                       "，".join("%s %d" % (k, c) for k, c in caps),
                       submit_qty, residual),
        )

    # ---- 成交量残量补单队列（2026-11-19，当日有效）----------------------

    def _register_volume_residual(self, portfolio: Portfolio, order: OrderEvent,
                                  residual_qty: int) -> None:
        """把闸门缩掉的差额注册进当日补单队列（不再直接丢弃）。

        队列只跟踪「未提交的残量」：首笔已提交部分由 live_orders 正常回填，
        不在这里重复记账；同一逻辑单同时最多 1 个在途 chunk。
        """
        if residual_qty <= 0:
            return
        now = now_shanghai()
        expire_at = self._volume_residual_expire_at(now)
        if expire_at is None or now >= expire_at:
            self._rec_live(
                "volume_residual", "abandon", portfolio, order,
                requested_qty=int(residual_qty), final_qty=0,
                message="残量 %d 股未入队：已过当日顺延截止（%s）"
                        % (residual_qty, expire_at),
            )
            return
        key = "vr-%s-%s-%s-%s-%s" % (
            self.session_id, portfolio.portfolio_id, order.strategy_id,
            order.stock_code, uuid4().hex[:8],
        )
        template = replace(order)
        template.quantity = int(residual_qty)
        template.signal_bar_date = None  # 残量当日续发，不再按跨日 deferred
        # 目标量留 0：每个 chunk 提交时按自身数量重新登记（达成率按 chunk 记账；
        # 队列整体目标见本队列的 volume_residual 决策事件）。
        template.target_quantity = 0
        self._volume_residuals[key] = {
            "portfolio": portfolio,
            "template": template,
            "period": getattr(order, "period", None),
            "target_qty": int(residual_qty),
            "filled_qty": 0,
            "pending_qty": 0,
            "inflight": None,
            "attempts": 0,
            "ref_price": Decimal(str(order.price)) if order.price else None,
            "expire_at": expire_at,
            "last_bar_key": self._bar_key_from_time(order.bar_time),
            "signal_name": getattr(order, "signal_name", ""),
            "signal_bar_time": order.bar_time,
            "approved": bool(getattr(order, "_approval_passed", False)),
        }
        self._rec_live(
            "volume_residual", "enqueue", portfolio, order,
            requested_qty=int(residual_qty), final_qty=0,
            message="残量 %d 股入当日补单队列（截止 %s，参考价 %s）"
                    % (residual_qty, expire_at.strftime("%H:%M"), order.price),
        )

    def _volume_residual_expire_at(self, now: datetime) -> Optional[datetime]:
        """当日残量顺延截止：收盘前 5 分钟（14:55）。"""
        try:
            return now.replace(hour=14, minute=55, second=0, microsecond=0)
        except (TypeError, ValueError):
            return None

    def _bar_key_from_time(self, dt: Optional[datetime]) -> Optional[str]:
        return dt.strftime("%Y%m%d%H%M%S") if dt else None

    def _bar_time_from_key(self, key: Optional[str]) -> Optional[datetime]:
        if not key:
            return None
        for fmt in ("%Y%m%d%H%M%S", "%Y%m%d%H%M"):
            try:
                return datetime.strptime(key, fmt)
            except ValueError:
                continue
        return None

    def _latest_bar_key(self, code: str) -> Optional[str]:
        bar = self._latest_bar_snapshot(code)
        if not bar:
            return None
        value = bar.get("stime") or bar.get("bar_time")
        return str(value) if value else None

    def _tick_volume_residuals(self) -> None:
        """推进全部残量队列（deals 循环末尾、持 _book_lock 调用）。

        节拍：每根新完成的 1m bar 最多发一次（同一 bar 不重复），等价于
        「每根新 1m bar 重算可下单量」；deals 5s 轮询只负责终态推进。
        """
        if not self._volume_residuals:
            return
        db = self._db_session_factory()
        try:
            first_port: Optional[Portfolio] = None
            for key in list(self._volume_residuals.keys()):
                entry = self._volume_residuals.get(key)
                if entry is None:
                    continue
                if first_port is None:
                    first_port = entry.get("portfolio")
                try:
                    self._advance_volume_residual(db, key, entry)
                except Exception:
                    # 单条队列异常不得吃掉整个 deals 轮次（成交/持仓回填优先）；
                    # 回滚本队列的写入，下一轮重试。
                    db.rollback()
                    logger.exception("残量补单队列推进失败 key=%s", key)
            self._drain_decisions(db, first_port)
        finally:
            db.close()

    def _advance_volume_residual(self, db: Session, key: str, entry: dict) -> None:
        """推进单个残量队列：终态结算 / 放弃判定 / 新 bar 续发。"""
        portfolio = entry.get("portfolio")
        template: Optional[OrderEvent] = entry.get("template")
        if portfolio is None or template is None:
            self._volume_residuals.pop(key, None)
            return
        now = now_shanghai()
        expire_at = entry.get("expire_at")
        if expire_at is None or now >= expire_at:
            self._finish_volume_residual(
                db, key, entry, "ttl", "到达当日顺延截止（14:55）")
            return
        code = template.stock_code
        bar_key = self._latest_bar_key(code)
        if not bar_key:
            return  # 盘前/停牌：无已完成 1m bar，等待（TTL 兜底）
        inflight: Optional[OrderEvent] = entry.get("inflight")
        if inflight is not None:
            row = self._find_volume_chunk_row(db, key)
            if row is None:
                # 提交未落库（审批/资金/前置闸门拦截）：只在「新 bar」记一次失败，
                # 5s tick 不重复计数（否则 100s 就误判为无进展）。
                entry["inflight"] = None
                entry["pending_qty"] = 0
                if bar_key != entry.get("last_bar_key"):
                    entry["attempts"] = int(entry.get("attempts") or 0) + 1
                    entry["last_bar_key"] = bar_key
                if entry["attempts"] >= self.volume_residual_max_attempts:
                    self._finish_volume_residual(
                        db, key, entry, "max_attempts", "累计提交未受理达上限")
                return
            # 非终态（submitted/partial/deferred…）一律等待：宁可等到 TTL 放弃，
            # 也不能在同一队列上重复提交（deferred 行会在后续 bar 由原语义释放）。
            if row.status not in ("filled", "canceled", "rejected"):
                entry["last_bar_key"] = bar_key  # 在途，等终态
                return
            chunk_qty = int(inflight.quantity or 0)
            entry["pending_qty"] = max(
                0, int(entry.get("pending_qty") or 0) - chunk_qty)
            entry["filled_qty"] = int(entry.get("filled_qty") or 0) + int(
                row.filled_quantity or 0)
            entry["inflight"] = None
            if row.status == "canceled":
                self._finish_volume_residual(
                    db, key, entry, "canceled",
                    "在途补单被撤单（人工/超时），不覆盖撤单意图")
                return
            if row.status == "rejected":
                if bar_key != entry.get("last_bar_key"):
                    entry["attempts"] = int(entry.get("attempts") or 0) + 1
                    entry["last_bar_key"] = bar_key
                if entry["attempts"] >= self.volume_residual_max_attempts:
                    self._finish_volume_residual(
                        db, key, entry, "max_attempts", "补单连续被拒达上限")
                return
            if int(entry["filled_qty"]) >= int(entry["target_qty"]):
                self._finish_volume_residual(
                    db, key, entry, "complete", "残量已全部成交")
                return
        # 同一根 1m bar 只发一次：终态结算可能就在本 bar 内完成，也不能立刻再发。
        if bar_key == entry.get("last_bar_key"):
            return

        # 放弃条件 2：价格偏离原始参考价超阈值（防追高/杀跌变成另一种成本）
        bar = self._latest_bar_snapshot(code)
        ref_price = entry.get("ref_price")
        cur_price: Optional[Decimal] = None
        if bar is not None:
            try:
                cur_price = Decimal(str(bar.get("close")))
            except (ArithmeticError, TypeError, ValueError):
                cur_price = None
        if ref_price and cur_price and ref_price > 0:
            dev = abs(float(cur_price) / float(ref_price) - 1.0)
            if dev > self.volume_residual_max_dev_pct:
                self._finish_volume_residual(
                    db, key, entry, "price_deviation",
                    "价格偏离参考价 %.2f%% > %.2f%%，放弃剩余"
                    % (dev * 100, self.volume_residual_max_dev_pct * 100))
                return

        remain = (int(entry["target_qty"]) - int(entry.get("filled_qty") or 0)
                  - int(entry.get("pending_qty") or 0))
        if remain <= 0:
            self._finish_volume_residual(
                db, key, entry, "complete", "残量已全部成交")
            return
        # 按与首笔完全相同的两层口径重算本次可下量（单笔口径，与回测一致：
        # 每次提交 ≤ 日线基准 × ratio，不按日内累计扣减）。
        allowed = remain
        daily_ratio = getattr(portfolio, "volume_limit_ratio", None)
        daily_ref = self._daily_reference_volume(code, now.date())
        if daily_ratio and daily_ratio > 0 and daily_ref:
            daily_cap = int(Decimal(str(daily_ratio)) * Decimal(int(daily_ref)))
            allowed = min(allowed, daily_cap)
        minute_ratio = getattr(portfolio, "minute_volume_limit_ratio", None)
        if minute_ratio is None:
            # NULL 回落：与日线占比一致（现存组合 volume_limit_ratio=4%），
            # 保持改动前的风险偏好；10% 仅作为显式可选值。
            minute_ratio = (daily_ratio if daily_ratio is not None
                            else Decimal("0.04"))
        bar_vol = 0
        if bar is not None:
            try:
                # 合成器出口已统一为股，此处不再 ×100。
                bar_vol = int(bar.get("volume") or 0)
            except (TypeError, ValueError):
                bar_vol = 0
        if Decimal(str(minute_ratio or 0)) > 0 and bar_vol > 0:
            minute_cap = int(Decimal(str(minute_ratio)) * Decimal(int(bar_vol)))
            allowed = min(allowed, minute_cap)
        is_buy = template.trade_type.value == "BUY"
        lot = self._engine._lot(code)
        if is_buy:
            allowed = (allowed // lot) * lot
        if allowed <= 0:
            entry["last_bar_key"] = bar_key
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            if entry["attempts"] >= self.volume_residual_max_attempts:
                self._finish_volume_residual(
                    db, key, entry, "no_progress", "连续多根 bar 可下量为 0")
            return
        chunk = replace(template)
        chunk.quantity = int(allowed)
        chunk.bar_time = self._bar_time_from_key(bar_key) or now
        chunk.signal_bar_date = None
        # 达成率口径：本 chunk 的目标量就是它自己的提交量（整笔逻辑单的目标量在
        # 首报行 orig_quantity 上，残量队列整体目标见 volume_residual 决策事件）。
        chunk.target_quantity = int(allowed)
        setattr(chunk, "_volume_residual_chunk", True)
        setattr(chunk, "_volume_residual_key", key)
        # 分组键 = 队列 key：落库后按 split_group 精确定位本 chunk 行（不依赖
        # bar_time，避免与同一根 bar 上策略正常信号单混淆）。
        setattr(chunk, "_split_group", key)
        if entry.get("approved"):
            setattr(chunk, "_approval_passed", True)
        entry["inflight"] = chunk
        entry["pending_qty"] = int(entry.get("pending_qty") or 0) + int(allowed)
        entry["last_bar_key"] = bar_key
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        self._submit_one_order(
            db, portfolio, chunk, entry.get("period"), emit_signal=False)
        if self._find_volume_chunk_row(db, key) is None:
            # 未受理：回滚 pending，下一根 bar 重试（attempts 已计数）
            entry["inflight"] = None
            entry["pending_qty"] = max(
                0, int(entry.get("pending_qty") or 0) - int(allowed))

    def _find_volume_chunk_row(self, db: Session, key: str) -> Optional[LiveOrder]:
        """残量 chunk 落库行（split_group=队列 key），终态也要能查到。"""
        return (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.split_group == key,
            )
            .order_by(LiveOrder.id.desc())
            .first()
        )

    def _finish_volume_residual(self, db: Session, key: str, entry: dict,
                                reason: str, text: str) -> None:
        """残量队列收尾：完成/放弃均落一条可追溯决策事件，然后清队。"""
        portfolio = entry.get("portfolio")
        template = entry.get("template")
        target = int(entry.get("target_qty") or 0)
        filled = int(entry.get("filled_qty") or 0)
        action = "complete" if reason == "complete" else "abandon"
        if portfolio is not None and template is not None:
            self._rec_live(
                "volume_residual", action, portfolio, template,
                requested_qty=target, final_qty=filled,
                message="残量补单%s：残量目标 %d 股，累计成交 %d 股（%.1f%%），原因：%s"
                        % ("完成" if reason == "complete" else "放弃",
                           target, filled,
                           (filled / target * 100.0) if target else 0.0,
                           text),
            )
        if reason != "complete":
            logger.warning(
                "volume residual abandoned (session %s) key=%s: %s, target=%d filled=%d",
                self.session_id, key, reason, target, filled)
        self._volume_residuals.pop(key, None)

    def _intraday_reconcile_diffs(self, db: Session, positions: list) -> list:
        """盘中对账差异集：(code, 虚拟聚合量, 真实量)，仅差异项。

        在途单（DB submitted/partial）覆盖的代码跳过——提交到成交回填之间
        的瞬时差异不是漂移（查 DB 而非内存 _pending_orders：重启后内存空、
        DB 是耐久源）。导入对齐语义：导入后的仓已入虚拟账本，双方一致。"""
        virt: Dict[str, int] = {}
        for port in self.ctx.portfolios:
            for ctx in (getattr(port, "strategies", None) or []):
                for code, pos in (getattr(ctx, "positions", None) or {}).items():
                    if pos.quantity:
                        virt[code] = virt.get(code, 0) + pos.quantity
        real: Dict[str, int] = {}
        for r in positions:
            if not isinstance(r, dict):
                continue
            code = _position_code(r)
            if not code:
                continue
            try:
                v = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if v:
                real[code] = v
        inflight_codes = {
            row[0] for row in db.query(LiveOrder.stock_code).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status.in_(["submitted", "partial"]),
            ).all()
        }
        diffs = []
        for code in sorted(set(virt) | set(real)):
            if code in inflight_codes:
                continue
            v, rr = virt.get(code, 0), real.get(code, 0)
            if v != rr:
                diffs.append((code, v, rr))
        return diffs

    def _snapshot_latest_price(self, code: str) -> Optional[Tuple[Decimal, Optional[datetime]]]:
        """快照合成的最新样本价 → (价格, 采样分钟终点)；无样本/异常 → None。

        平台自己的盘中实时源（TQ 本地 1m 盘中只到上一交易日），供
        ``_refresh_submit_price`` 在 1m 行情陈旧时兜底。
        """
        synth = self._snapshot_synth
        if synth is None:
            return None
        try:
            latest = synth.latest_price(code)
        except Exception:  # noqa: BLE001
            return None
        if not latest:
            return None
        try:
            price = Decimal(str(latest[0]))
        except Exception:  # noqa: BLE001
            return None
        if price <= 0:
            return None
        return price, latest[1]

    def _warn_stale_quote(self, order, bar_time: Optional[datetime]) -> None:
        """1m 行情非当日 → 节流 WARNING（同 code 同一根 bar 只报一次，防批量放行刷屏）。"""
        raw = bar_time.isoformat() if bar_time is not None else "unknown"
        key = (str(order.stock_code), raw)
        if self._stale_quote_warned is None:
            self._stale_quote_warned = set()
        if key in self._stale_quote_warned:
            return
        self._stale_quote_warned.add(key)
        logger.warning(
            "提交前价格刷新：1m 行情非当日，不采用该价 code=%s bar_time=%s "
            "(session %s)", order.stock_code, raw, self.session_id,
        )

    def _refresh_submit_price(self, order) -> str:
        """提交前价格刷新：order.price 用**当日**实时价；返回价格来源标签。

        回测继承价 = 信号 bar 收盘价，跨日已过期（THS 审批价限价模式跳空
        必不成交）。取价顺序（2026-11-10 修正）：

        1. ``quote``：dispatcher 1m 行情最新 bar 的 close，**且该 bar 的时间
           必须是当日（Asia/Shanghai）**——通达信通道盘中本地 1m 只到上一
           交易日，拿昨收当实时价会把委托价报错（真机 300415 报 18.20，
           当时盘口 18.46 → 挂单不成交 → 超时撤单）；
        2. ``snapshot``：1m 缺失/陈旧 → 平台快照合成的最新样本价；
        3. ``signal`` / ``quote_stale_fallback``：两条路都取不到 → 保持
           order.price（信号价，不刷新）。

        价格来源写入日志与决策事件（gate=submit_price），便于事后核对
        委托价从哪来。
        """
        code = order.stock_code
        today = now_shanghai().date()
        original = order.price
        stale = False
        stale_snapshot_age: Optional[int] = None
        snapshot_rejected = False
        price: Optional[Decimal] = None
        source = "signal"
        try:
            bars = self._dispatcher.query_quote(code, period="1m", count=2)
        except Exception:  # noqa: BLE001
            bars = []
        if bars and isinstance(bars[-1], dict):
            last = bars[-1]
            try:
                quote_price = Decimal(str(last.get("close")))
            except Exception:  # noqa: BLE001
                quote_price = None
            if quote_price is not None and quote_price > 0:
                bar_time = parse_bar_time(last)
                if bar_time is not None and bar_time.date() == today:
                    price, source = quote_price, "quote"
                else:
                    # 时间戳缺失同样不可信：无从证明是当日价 → 不采用
                    stale = True
                    self._warn_stale_quote(order, bar_time)
        if price is None:
            snap = self._snapshot_latest_price(code)
            if snap is not None:
                snap_price, snap_at = snap
                # P1（2026-11-24 取价梳理）：同日 ≠ 新鲜。快照样本可能是几十分钟
                # 前的采样，旧实现只校验日期就当成「实时价」用于报单，属「陈旧价
                # 不标注当新价用」。超过阈值（或时间戳缺失/非当日）一律不采用，
                # 退回信号价（报单委托价不依赖盘口 → 不阻断），并在事件中标注
                # 真实年龄，供复盘区分「信号价」与「过期快照价」。
                if snap_at is None or snap_at.date() != today:
                    snapshot_rejected = True
                else:
                    try:
                        age_s = int(
                            (self.ctx.clock() - snap_at).total_seconds())
                    except Exception:  # noqa: BLE001
                        age_s = None
                    if age_s is None or age_s > _SUBMIT_PRICE_MAX_AGE_SECONDS:
                        snapshot_rejected = True
                        stale_snapshot_age = age_s
                    else:
                        price, source = snap_price, "snapshot"
        if price is not None:
            order.price = price
        elif snapshot_rejected:
            source = "snapshot_stale"
        elif stale:
            source = "quote_stale_fallback"
        stale_note = (
            " snapshot_age_seconds=%s" % stale_snapshot_age
            if stale_snapshot_age is not None else "")
        logger.info(
            "提交前价格刷新 code=%s price_source=%s price=%s signal_price=%s%s "
            "(session %s)", code, source, order.price, original, stale_note,
            self.session_id,
        )
        self._recorder.record(
            gate="submit_price", layer="live_gate", action="refresh",
            portfolio_id=getattr(order, "portfolio_id", None),
            strategy_id=getattr(order, "strategy_id", None),
            stock_code=code, bar_time=order.bar_time,
            message="提交前价格刷新 price_source=%s price=%s signal_price=%s%s"
                    % (source, order.price, original, stale_note),
        )
        return source

    def _day_first_bar_open(self, code: str) -> Optional[Decimal]:
        """当日首根 1m bar 的 open（None=取不到/无当日 bar）。

        P2-3：有快照合成器时直接用**内存里**的 ``open_at``（当日 09:30–09:31
        那根的 open）。旧实现一律 ``dispatcher.query_quote(1m, 250)``——tdx / ths /
        预警通道的本地 1m 盘中只到上一交易日 → 恒 None（放行价退化成实时价，
        偏离回测「次日开盘成交」口径），且每单多打一次 250 根 TQ 查询（会卡通达信）。
        只有没有合成器（iquant 桥直连 1m）时才回退旧查询。
        """
        synth = self._snapshot_synth
        if synth is not None:
            today = now_shanghai().date()
            start = datetime(today.year, today.month, today.day, 9, 30)
            try:
                opens = synth.open_at([code], start)
            except Exception:  # noqa: BLE001
                return None
            raw = (opens or {}).get(code)
            if raw is None:
                return None
            try:
                price = Decimal(str(raw))
            except Exception:  # noqa: BLE001
                return None
            return price if price > 0 else None
        try:
            bars = self._dispatcher.query_quote(code, period="1m", count=250)
        except Exception:  # noqa: BLE001
            return None
        today = now_shanghai().date()
        first_time = None
        first = None
        for row in bars or []:
            if not isinstance(row, dict):
                continue
            bar_time = parse_bar_time(row)
            if bar_time is None or bar_time.date() != today:
                continue
            if first_time is None or bar_time < first_time:
                first_time, first = bar_time, row
        if first is None:
            return None
        try:
            price = Decimal(str(first.get("open")))
        except Exception:  # noqa: BLE001
            return None
        return price if price > 0 else None

    def _clamp_release_price(self, order, price: Decimal) -> Decimal:
        """放行价夹进当日涨跌停（各留 ``_RELEASE_LIMIT_SAFETY_TICKS`` 跳）。

        区间取自 ``_price_limit_info``：行情直给的 ZTPrice/DTPrice 优先（交易所
        口径），缺失才用配置兜底幅度。取不到区间时不夹（由
        ``_release_price_guard`` 在提交前决定「不报单」），绝不猜板价。
        """
        tick = tick_size(order.stock_code) or Decimal("0.01")
        info = self._price_limit_info(order.stock_code) or {}
        limit_up = info.get("limit_up")
        limit_down = info.get("limit_down")
        if limit_up is not None and limit_down is not None:
            up = Decimal(str(limit_up))
            down = Decimal(str(limit_down))
            margin = tick * _RELEASE_LIMIT_SAFETY_TICKS
            if order.trade_type == TradeType.BUY:
                price = min(price, up - margin)
            else:
                price = max(price, down + margin)
        return price.quantize(tick, rounding=ROUND_HALF_UP)

    def _is_release_like(self, order) -> bool:
        """是否为「放行/顺延重试/补报」类订单（必须走当日涨跌停硬闸）。"""
        return bool(
            getattr(order, "_release_priced", False)
            or getattr(order, "_pre_open_placement", False)
            or getattr(order, "_requeued_for_retry", False)
            or getattr(order, "_replenish_attempt", None)
            or getattr(order, "_deferred_retry_count", None))

    def _release_price_guard(self, order) -> Optional[str]:
        """放行前按**当日**涨跌停重算并夹价；算不出来就不报（返回原因）。

        2026-12-01（002011/002130/002422/601100/300019 被柜台判「价格错误，
        超过涨跌停限制」）：
          * 区间主路径 = 行情直给的涨停价/跌停价（交易所口径，不做百分比推导）；
            行情缺字段/未滚动到今日 → 配置兜底幅度（``fallback_config``）；
          * 拿到区间后把价夹进 ``[跌停+N跳, 涨停−N跳]``（买不高于涨停、卖不低于
            跌停），N=``_RELEASE_LIMIT_SAFETY_TICKS``；
          * 拿不到区间（缺当日参考价/缺幅度/通道异常）→ **不报**，落
            ``price_gate/skip``（rule=price_unavailable 或 limit_unavailable）
            事件并让调用方回队，而不是拿旧价去撞柜台；
          * 兜底幅度生效时额外落一条事件，标明「使用了兜底幅度」（便于事后核对）；
          * 返回 None=放行；返回字符串=不报原因。

        2026-12-01 追加「价格笼子」：09:25 之后（连续竞价）还要按有效申报价格
        范围再夹一次（买 ≤ 基准×(1+ratio)、卖 ≥ 基准×(1-ratio)，基准=对手一档，
        无对手价用最新价，比例来自配置）。集合竞价（09:15–09:25）保留贴涨跌停
        行为，不套笼子。两闸都命中时先涨跌停后笼子，最终价必须同时满足两者；
        笼子基准价缺失 → 不报单，落 ``cage_unavailable`` 事件。
        """
        tick = tick_size(order.stock_code) or Decimal("0.01")
        # 通道是否声明「涨跌停取价」能力：TDX 提供了 price_limit_info（行情直给 +
        # 配置兜底 + 可读来源）→ 严格口径（缺价不报）；仅实现旧三元组且返回 None
        # 的通道（以及测试替身）保持旧 fail-open，避免把「通道没这能力」误判成
        # 「当日参考价缺失」而掐死所有放行单。
        strict = callable(getattr(self._dispatcher, "price_limit_info", None))
        info = self._price_limit_info(order.stock_code)
        if not info:
            if not strict:
                return None
            reason = "缺当日参考价/涨跌停价（区间不可得），不报单"
            self._record_price_unavailable(order, reason, rule="price_unavailable")
            return reason
        limit_up = info.get("limit_up")
        limit_down = info.get("limit_down")
        if limit_up is None or limit_down is None:
            reason = "当日涨跌停区间不完整（%s/%s），不报单" % (limit_up, limit_down)
            self._record_price_unavailable(order, reason, rule="limit_unavailable")
            return reason
        source = info.get("source") or "unknown"
        up = Decimal(str(limit_up))
        down = Decimal(str(limit_down))
        if source == "fallback_config":
            rule = info.get("rule")
            msg = ("使用了兜底幅度（行情未给当日涨跌停价）：%s 前收 %s，"
                   "区间 [%s, %s]%s"
                   % (order.stock_code, info.get("prev_close"),
                      fmt_price(down), fmt_price(up),
                      "，%s" % rule.label if rule is not None else ""))
            logger.info("[price_gate] %s %s %s", order.stock_code,
                        order.trade_type.value, msg)
            self._record_price_gate_event(order, "fallback", msg)
        margin = tick * _RELEASE_LIMIT_SAFETY_TICKS
        price = order.price if order.price is not None else Decimal("0")
        if order.trade_type == TradeType.BUY:
            capped = min(price, up - margin)
        else:
            capped = max(price, down + margin)
        capped = capped.quantize(tick, rounding=ROUND_HALF_UP)
        if capped <= 0:
            reason = "夹价后价格非法（%s），不报单" % capped
            self._record_price_unavailable(order, reason, rule="price_unavailable")
            return reason
        if capped != price.quantize(tick, rounding=ROUND_HALF_UP):
            msg = ("【涨跌停】放行价越界已夹回：%s %s %s → %s"
                   "（当日涨跌停 [%s, %s]，source=%s，留 %d 跳余量）"
                   % (order.stock_code, order.trade_type.value,
                      fmt_price(price), fmt_price(capped),
                      fmt_price(down), fmt_price(up), source,
                      int(_RELEASE_LIMIT_SAFETY_TICKS)))
            logger.warning(
                "release price clamped by limit: %s %s %s → %s"
                "（当日涨跌停 [%s, %s]，source=%s） (session %s)",
                order.stock_code, order.trade_type.value, fmt_price(price),
                fmt_price(capped), fmt_price(down), fmt_price(up), source,
                self.session_id)
            self._record_price_gate_event(order, "clamp", msg)
        # ---- 连续竞价价格笼子（2026-12-01）----
        if self._cage_window_active(now_shanghai()):
            cage = self._price_cage_info(order)
            if cage is not None and cage.get("supported"):
                base = cage.get("base")
                ratio = cage.get("ratio")
                if base is None or ratio is None:
                    reason = "价格笼子基准价不可得：%s；不报单" % (
                        cage.get("reason") or "-")
                    self._record_price_unavailable(
                        order, reason, rule="cage_unavailable")
                    return reason
                base_dec = Decimal(str(base))
                ratio_dec = Decimal(str(ratio))
                if order.trade_type == TradeType.BUY:
                    bound = base_dec * (Decimal("1") + ratio_dec)
                    cage_price = min(capped, bound)
                else:
                    bound = base_dec * (Decimal("1") - ratio_dec)
                    cage_price = max(capped, bound)
                cage_price = cage_price.quantize(tick, rounding=ROUND_HALF_UP)
                if cage_price != capped:
                    kind = {"ask1": "卖一", "bid1": "买一",
                            "last": "最新价"}.get(cage.get("base_kind"), "基准价")
                    msg = ("【价格笼子】%s %s 申报 %s 超出有效申报价格范围"
                           "（%s %s，比例 %s，边界 %s），已夹回 %s；"
                           "原价 %s → 最终 %s；涨跌停 [%s, %s]"
                           % (order.stock_code, order.trade_type.value,
                              fmt_price(capped), kind, fmt_price(base_dec),
                              fmt_pct(ratio_dec), fmt_price(bound),
                              fmt_price(cage_price), fmt_price(price),
                              fmt_price(cage_price),
                              fmt_price(down), fmt_price(up)))
                    logger.warning(
                        "release price clamped by cage: %s %s %s → %s"
                        "（%s %s，ratio=%s） (session %s)",
                        order.stock_code, order.trade_type.value,
                        fmt_price(capped), fmt_price(cage_price), kind,
                        fmt_price(base_dec), ratio_dec, self.session_id)
                    self._record_price_gate_event(order, "clamp_cage", msg)
                    capped = cage_price
        order.price = capped
        return None

    @staticmethod
    def _cage_window_active(now: datetime) -> bool:
        """连续竞价（有价格笼子）时段：09:25–14:57；集合竞价不套笼子。"""
        hm = (now.hour, now.minute)
        return (9, 25) <= hm < (14, 57)

    def _price_cage_info(self, order) -> Optional[dict]:
        """通道提供的价格笼子口径；通道无此能力 → None（保持旧行为）。"""
        fn = getattr(self._dispatcher, "price_cage_info", None)
        if not callable(fn):
            return None
        try:
            return fn(order.stock_code,
                      str(getattr(order.trade_type, "value", order.trade_type)))
        except Exception as e:  # noqa: BLE001 取数异常按基准价不可得处理
            logger.warning("价格笼子取价失败（%s）：%s", order.stock_code, e)
            return {"supported": True, "base": None, "ratio": None,
                    "reason": "取数异常：%s" % e}

    def _record_price_gate_event(self, order, action: str, message: str) -> None:
        """落一条 price_gate 决策事件（不依赖 Portfolio 对象，放行闸内可用）。"""
        try:
            self._recorder.record(
                gate="price_gate", layer="live_gate", action=action,
                portfolio_id=getattr(order, "portfolio_id", None),
                strategy_id=getattr(order, "strategy_id", None),
                stock_code=order.stock_code, bar_time=order.bar_time,
                message=message,
            )
        except Exception:  # noqa: BLE001 — 观测失败不影响交易
            logger.exception("price_gate/%s: record failed", action)

    def _record_price_unavailable(self, order, reason: str,
                                  rule: str = "price_unavailable") -> None:
        """缺当日参考价/区间不完整 → 不报单，落可追溯事件（含可读原因）。"""
        logger.error(
            "[%s] %s %s %s：%s (session %s)", rule,
            order.stock_code, order.trade_type.value,
            fmt_price(order.price), reason, self.session_id)
        try:
            self._recorder.record(
                gate="price_gate", layer="live_gate", action="skip",
                portfolio_id=getattr(order, "portfolio_id", None),
                strategy_id=getattr(order, "strategy_id", None),
                stock_code=order.stock_code, bar_time=order.bar_time,
                message=("不报单（%s）：%s %s 原价 %s；%s"
                         % (rule, order.stock_code, order.trade_type.value,
                            fmt_price(order.price), reason)),
            )
        except Exception:  # noqa: BLE001 — 观测失败不影响交易
            logger.exception("%s: record failed", rule)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "engine": getattr(self, "_engine_key", None),
            "portfolio_id": getattr(order, "portfolio_id", None),
            "strategy_id": getattr(order, "strategy_id", None),
            "stock_code": order.stock_code,
            "trade_type": order.trade_type.value,
            "gate": "price_gate",
            "action": "skip",
            "rule": rule,
            "message": reason,
        }, persist=True)
        order._price_unavailable = True

    @staticmethod
    def _is_risk_sell_order(order) -> bool:
        """是否为风控卖出单（STOP_LOSS / TAKE_PROFIT / TRAILING_STOP 的 SELL）。"""
        trade_type = getattr(order, "trade_type", None)
        if str(getattr(trade_type, "value", trade_type)).upper() != TradeType.SELL.value:
            return False
        signal_type = getattr(order, "signal_type", None)
        if isinstance(signal_type, str):
            try:
                signal_type = SignalType(signal_type.upper())
            except ValueError:
                return False
        return signal_type in _RISK_SELL_SIGNAL_TYPES

    def _apply_minute_price_bias(self, portfolio: Portfolio, order: OrderEvent,
                                 ctx) -> None:
        """P1-5（2026-11-11）：分钟级单提交价在信号价上让 1 跳。

        问题：分钟级下单直接用 ``order.price``（信号 bar 收盘）做限价，价格逆势
        走开时首笔必挂（TDX 限价 / THS 键入审批价），只能等 180s 超时撤单后的
        ``_requote_after_timeout_cancel`` 再追——回测在下一根 bar 就成交了，实盘
        系统性少成交。本方法把「追价的一跳」前移到提交时：BUY +1 跳 / SELL −1 跳，
        仍夹当日涨跌停、quantize 到最小价位（复用 `_clamp_release_price`）。

        开关复用策略已有的 ``requote_enabled``（默认 False → 行为与旧版逐字一致）；
        未成交仍由既有追价路径兜底（`requote_max_attempts`、±1 跳）。日线及以上
        周期、deferred 放行价（`_release_priced`）、追价重下（±1 跳已加过）、
        盘前单（已按 bias% 让价）一律不动。

        2026-11-25 风控卖单追价：风控 SELL（止损/止盈/移动止损）与
        ``requote_enabled`` 解耦，按策略级 ``risk_chase_ticks``（默认 0=关闭，
        不让价）让价，上限 = 涨跌停内收 1 跳（SELL 取 ``max(跌停+1跳, 触发价
        - N跳)``，即 BUY 侧 ``min(涨停-1跳, 触发价 + N跳)`` 的卖方向镜像）。
        让到底价后不再让。
        """
        risk_sell = self._is_risk_sell_order(order)
        if not risk_sell and not getattr(ctx, "requote_enabled", False):
            return
        # 残量顺延 chunk 已在 `_advance_volume_residual` 里按最新价重算过提交价，
        # 不再叠加 1 跳让价（否则同一逻辑单每补一次就多偏 1 跳）。
        if getattr(order, "_volume_residual_chunk", False):
            return
        if getattr(order, "_requote", False):
            return
        if getattr(order, "_release_priced", False):
            return
        # P1-6（2026-11-12）：重排（deferred_retry）复用同一个 OrderEvent 再次进入
        # 本方法，旧实现会再让 1 跳 → 首报 + 2 次重排最多偏 3 跳。让过价就打标，
        # 同一笔单只让一次。
        if getattr(order, "_price_biased", False):
            return
        if getattr(order, "_pre_open_bar_time", None) is not None:
            return
        # I1（2026-11-18）：人工补单是「人已定价」的显式指令，不让价（让价属策略
        # 提交口径，人工单按填写价/实时价原样报出，避免人以为报了 A 价实际报 A+1 跳）。
        if getattr(order, "_manual_order", False):
            return
        period = self._order_period(portfolio, order)
        if period and period.lower() in _DAILY_PERIODS:
            return
        price = getattr(order, "price", None)
        if price is None or price <= 0:
            return
        if risk_sell:
            n = getattr(ctx, "risk_chase_ticks", 0)
            n = int(n) if n is not None else 0
            if n <= 0:
                return
            step = tick_size(order.stock_code)
            chase = price - step * n          # SELL 让价 = 向下 N 跳
            clamped = self._clamp_release_price(order, chase)
            if clamped is None or clamped >= price:
                # 已到跌停内收 1 跳（或无限制价）：不再让价，保持触发价
                return
            order.price = clamped
            order._price_biased = True
            logger.info("[risk-chase] %s 风控卖单让价 %s 跳：%s → %s（策略 %s）",
                        order.stock_code, n, price, clamped, ctx.strategy_id)
            self._rec_live(
                "risk_chase", "bias", portfolio, order,
                param_name="risk_chase_ticks", param_value=float(n),
                message=("风控卖单追价 %s 跳：%s → %s（上限=跌停内收 1 跳）"
                         % (n, fmt_price(price), fmt_price(clamped))),
            )
            return
        if order.trade_type == TradeType.BUY:
            biased = price + tick_size(order.stock_code)
            direction = "上让"
        else:
            biased = price - tick_size(order.stock_code)
            direction = "下让"
        clamped = self._clamp_release_price(order, biased)
        if clamped is None or clamped == price:
            return
        order.price = clamped
        order._price_biased = True
        logger.info(
            "[submit-price] 分钟单%s 1 跳：signal=%s → submit=%s %s %s "
            "(requote_enabled, session %s)",
            direction, fmt_price(price), fmt_price(clamped),
            order.trade_type.value, order.stock_code, self.session_id)
        self._rec_live(
            "submit_price", "bias", portfolio, order,
            message=("分钟级提交价%s 1 跳（%s → %s，requote_enabled）："
                     "降低逆势挂单不成交，未成交仍走既有追价路径"
                     % (direction, fmt_price(price), fmt_price(clamped))),
        )

    def _refresh_release_price(self, order) -> str:
        """deferred 放行定价兜底（P4，2026-11-11；2026-11-24 分档修正）。

        分钟单：调用方已优先用「本周期 bar 的 open」定价（与回测下一根同周期
        bar open 一致），走到这里说明该 bar 无 open → 退回当日首根 1m bar 的
        open / 实时 close。

        日线单（`signal_bar_date` 非空，见 OrderEvent 注释）：只看**当日开盘价**
        （`_day_open_price`，严格要求 09:30 那根）。旧实现用「当日最早一根 1m
        bar」的 open——首根迟到（实证 10:16 才来）时那是盘中价而非开盘价，与
        回测「次日开盘成交」偏离。

        取不到 → 退回 `_refresh_submit_price` 的当日实时 close，并记
        `gate=deferred_release / action=fallback` 风险事件（价格来源可审计）。
        `deferred_release_ensure_fill=True`（保证成交，默认关）→ 不覆盖价型，
        即通道默认对手价，优先成交。
        """
        # P1-5：放行价已按「开盘价 / 实时 close」定好，不得再叠加分钟让价。
        order._release_priced = True
        if self._deferred_release_ensure_fill:
            source = self._refresh_submit_price(order)
            order._price_type_override = None
            return "ensure_fill:" + source
        # signal_bar_date 非空 = 日线级信号（OrderEvent 字段语义）
        is_daily = getattr(order, "signal_bar_date", None) is not None
        if is_daily:
            open_price = self._day_open_price(order.stock_code)
            source_label = "当日开盘价"
        else:
            open_price = self._day_first_bar_open(order.stock_code)
            source_label = "当日首根 1m bar 开盘价"
        if open_price is not None:
            order.price = self._clamp_release_price(order, open_price)
            order._price_type_override = self._pre_open_price_type()
            logger.info(
                "[deferred] release price = %s %s (limit) code=%s "
                "(session %s)", source_label, fmt_price(order.price),
                order.stock_code, self.session_id)
            self._recorder.record(
                gate="deferred_release", layer="live_gate", action="release",
                portfolio_id=getattr(order, "portfolio_id", None),
                strategy_id=getattr(order, "strategy_id", None),
                stock_code=order.stock_code, bar_time=order.bar_time,
                message="放行价=%s %s（限价，涨跌停内收 %d 跳）"
                        % (source_label, fmt_price(order.price),
                           int(_RELEASE_LIMIT_SAFETY_TICKS)),
            )
            return "day_open" if is_daily else "first_bar_open"
        source = self._refresh_submit_price(order)
        order._price_type_override = self._pre_open_price_type()
        logger.warning(
            "[deferred] %s unavailable, fallback to %s price=%s "
            "code=%s (session %s)", source_label, source,
            fmt_price(order.price), order.stock_code, self.session_id)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "portfolio_id": getattr(order, "portfolio_id", None),
            "strategy_id": getattr(order, "strategy_id", None),
            "stock_code": order.stock_code,
            "trade_type": order.trade_type.value,
            "gate": "deferred_release",
            "action": "fallback",
            "rule": "first_bar_open_missing",
            "price": float(order.price),
            "price_source": source,
            "message": "%s不可得，退回实时价放行（非开盘价）" % source_label,
        }, persist=True)
        return "quote_close_fallback:" + source

    def _requote_after_cancel_converged(self, order_ids: list) -> None:
        """53/54 终态同步收敛的撤单 requote 挂点（deals 池；持 _book_lock 调用）。

        poll_deals 的 db session 已在 finally 关闭，此处按 id 重查（只认本 session
        且已收敛 canceled 的行），复用 _requote_after_timeout_cancel 判定：
        requote_enabled / attempts 上限 / 剩余量扣减 / _requote_fired 防双触发。
        """
        if not order_ids:
            return
        db = self._db_session_factory()
        try:
            rows = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.id.in_([int(i) for i in order_ids]),
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.status == "canceled",
                )
                .all()
            )
            if not rows:
                return
            self._requote_after_timeout_cancel(db, rows)
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            raise
        finally:
            db.close()

    def _consume_execution_receipts(self) -> None:
        """执行回执消费（file 交接层执行器拒单/接单 → 工作台立即可见）。

        执行器回执经 ``dispatcher.execution_receipts()`` 弹出（单消费者=引擎，
        deals 轮询点、记账锁内），按 ``status`` 分流：

        - ``rejected``：按 order_id（=确定性 bridge_order_id）匹配在途 submitted 单
          → 走既有 rejected 终态（error_message=回执 error + order 事件，形状同
          expire 收口）；
        - ``accepted``（P0-1）：带 ``ref``（合同编号）与 ``final_qty``（通道钳量后的
          真实提交量）。若 ``final_qty`` 与引擎审批量不一致（THS 按 UI 实时可买/
          可卖静默钳量），**以真实数量为准**改写订单委托量并记 risk 事件
          ``channel_qty_clamped``；随后的成交回填按真实量判 filled 并更新持仓/虚拟
          现金（按成交成本），不再「引擎以为没买、实际已买」。

        order_id 缺失/匹配不上时回退按 entry 形状（stock_code+direction+quantity）
        匹配在途单；匹配不上 → 记 warning 丢弃（该单由 180s expire 兜底，不阻塞
        后续回执）；空回执零开销。通道可选能力：dispatcher 未实现
        execution_receipts（duck-typed fake/旧通道）视为无回执，直接跳过。
        """
        receipts_fn = getattr(self._dispatcher, "execution_receipts", None)
        receipts = receipts_fn() if callable(receipts_fn) else []
        if not receipts:
            return
        db = self._db_session_factory()
        try:
            pending = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.status.in_(["submitted", "partial"]),
                )
                .all()
            )
            for r in receipts:
                is_accept = str(r.get("status") or "").lower() == "accepted"
                lo = self._match_receipt_order(
                    pending, r, allow_claimed=is_accept)
                if lo is None:
                    logger.warning(
                        "execution receipt unmatched, dropped (expire fallback): "
                        "order_id=%s status=%s error=%s",
                        r.get("order_id"), r.get("status"), r.get("error"))
                    continue
                if is_accept:
                    self._apply_accept_receipt(lo, r)
                    continue
                lo.status = "rejected"
                lo.error_message = str(r.get("error") or "executor rejected")
                self._pending_orders.pop(lo.id, None)
                logger.warning(
                    "execution receipt: order %s %s %s rejected by executor (%s)",
                    lo.id, lo.trade_type, lo.stock_code, lo.error_message,
                )
                self._emit("order", {
                    "portfolio_id": lo.portfolio_strategy_id,
                    "order_id": lo.id,
                    "status": "rejected",
                    "stock_code": lo.stock_code,
                    "trade_type": (lo.trade_type or "").upper(),
                    "quantity": lo.quantity,
                    "bar_time": lo.bar_time.isoformat() if lo.bar_time else None,
                    "error_message": strip_status_markers(lo.error_message)[0],
                })
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _apply_accept_receipt(self, lo: "LiveOrder", receipt: dict) -> None:
        """P0-1：消费执行器 accepted 回执——按通道真实提交量修正订单/账本。

        THS 会按 UI 实时「可买/可卖」静默钳量（引擎审批 1000 → 柜台实际 500），
        若不修正：legacy 认领数量不等 → 180s 判 rejected，但真实单已成交 →
        持仓账实不符且闸门释放后可能重复买入。此处把委托量改成 ``final_qty``，
        保持 submitted/partial 状态不变；成交回填（backfill_order 判
        filled_quantity >= quantity）随后的 apply 按真实量记持仓/虚拟现金。
        """
        ref = str(receipt.get("ref") or "")
        try:
            final_qty = int(receipt.get("final_qty") or 0)
        except (TypeError, ValueError):
            final_qty = 0
        engine_qty = int(lo.quantity or 0)
        if ref and not lo.order_ref:
            lo.order_ref = ref
        # 内存缓存（在途闸/风控读取的 _pending_orders）同步，避免下一轮 sync 前
        # 仍按审批量占用同股同向在途额度。
        cached = self._pending_orders.get(lo.id)
        if cached is not None and cached is not lo:
            if ref and not cached.order_ref:
                cached.order_ref = ref
            if final_qty > 0:
                try:
                    cached.quantity = final_qty
                except Exception:  # noqa: BLE001  detached/只读属性不阻断记账
                    pass
        if final_qty <= 0 or final_qty == engine_qty:
            return
        lo.quantity = final_qty
        logger.warning(
            "execution receipt: order %s %s %s quantity clamped by channel "
            "%s -> %s (using final quantity)",
            lo.id, lo.trade_type, lo.stock_code, engine_qty, final_qty)
        self._emit("risk", {
            "rule": "channel_qty_clamped",
            "session_id": self.session_id,
            "order_id": lo.id,
            "portfolio_id": lo.portfolio_strategy_id,
            "stock_code": lo.stock_code,
            "trade_type": (lo.trade_type or "").upper(),
            "engine_quantity": engine_qty,
            "final_quantity": final_qty,
            "message": "通道按可买/可卖钳量：审批 %d → 实际提交 %d，账本按实际量记账"
                       % (engine_qty, final_qty),
        })

    @staticmethod
    def _match_receipt_order(pending: list, receipt: dict,
                             allow_claimed: bool = False) -> Optional["LiveOrder"]:
        """回执 → 在途单匹配：order_id（=bridge_order_id）精确优先，
        entry 形状（stock_code+direction+quantity）回退。

        默认仅匹配 submitted 且无 order_ref 的单（rejected 回执→expire 同口径）；
        ``allow_claimed=True``（accepted 回执）时允许匹配已认领（order_ref 非空）
        或 partial 单——执行器接单回执可能晚于成交回填轮询到达。"""
        oid = str(receipt.get("order_id") or "")
        if oid:
            for lo in pending:
                if (lo.bridge_order_id == oid
                        and (allow_claimed
                             or (lo.status == "submitted"
                                 and lo.order_ref is None))):
                    return lo
        entry = receipt.get("entry") or {}
        code = str(entry.get("stock_code") or "")
        direction = str(entry.get("direction") or "").upper()
        volume = int(entry.get("quantity") or 0)
        if not code or not direction:
            return None
        for lo in pending:
            if not allow_claimed and (lo.status != "submitted"
                                      or lo.order_ref is not None):
                continue
            if str(lo.stock_code or "") != code:
                continue
            if (lo.trade_type or "").upper() != direction:
                continue
            if volume and int(lo.quantity or 0) != volume:
                continue
            return lo
        return None

    # ---------------- 日终/收盘时点编排（0010 步骤 5 转 DailyCloser）----------------
    # 14:30 日终估值、15:05 日线级别轮次（完整 bar）、15:05 收盘清扫的"时点判断 + 编排"已迁入
    # core.engine.live.daily_closer.DailyCloser。下列 _maybe_* 保留为薄委托（_tick_main
    # 与测试直连 engine._maybe_*(now=...) 穿透）；三个幂等日期标记经 property 委托到
    # DailyCloser，测试对 engine._last_daily_date 等的直接读写穿透到同一份状态。
    def _maybe_daily_close(self, now: Optional[datetime] = None) -> None:
        self._closer.maybe_daily_close(now)

    def _maybe_daily_bars(self, now: Optional[datetime] = None) -> None:
        self._closer.maybe_daily_bars(now)

    def _maybe_advance_daily_close(self, now: Optional[datetime] = None) -> None:
        """14:50 提前收盘价轮次（薄委托 → DailyCloser；仅 1d，会话级开关）。"""
        now = now or now_shanghai()
        self._maybe_notify_advance_ignored(now)
        self._closer.maybe_advance_daily_close(now)

    def _maybe_notify_capital_baseline_fallback(self, now: datetime) -> None:
        """资金基准未设置（回落各组合 initial_capital）时，每交易日落一条事件。

        2026-12-01：基准回落此前只写日志——页面上看不出「仓位是按示例资金算的」，
        事后也查不到。现在：
          * 会话状态接口返回 ``capital_baseline.source/effective_*``（前端红字横幅）；
          * 引擎每日落一条 ``LiveDecisionEvent(gate=capital_baseline,
            action=fallback)``（同一天只一条，跨重启也不重复）。
        要消除回落，走「按柜台总资产重置基准」（reset_baseline）入口。
        """
        cfg = getattr(self, "_capital_baseline", None) or {}
        if not cfg.get("fallback"):
            return
        today = now.date()
        if getattr(self, "_capital_baseline_notified_date", None) == today:
            return
        total = cfg.get("effective_total")
        try:
            total_text = "{:,.2f}".format(float(total)) if total is not None else "-"
        except (TypeError, ValueError):
            total_text = str(total)
        msg = ("资金基准未设置：按各组合 initial_capital 起账（合计 %s），仓位按此计算；"
               "可在会话页「按柜台总资产重置基准」显式设定" % total_text)
        db = None
        try:
            db = self._db_session_factory()
            start = datetime.combine(today, datetime.min.time())
            exists = (
                db.query(LiveDecisionEvent.id)
                .filter(LiveDecisionEvent.live_session_id == self.session_id,
                        LiveDecisionEvent.gate == "capital_baseline",
                        LiveDecisionEvent.action == "fallback",
                        LiveDecisionEvent.created_at >= start)
                .first()
            )
            if exists is None:
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate="capital_baseline",
                    layer="capital_gate",
                    action="fallback",
                    param_name="live_capital",
                    actual_value=(float(total) if total is not None else None),
                    message=msg[:200],
                ))
                db.commit()
        except Exception:  # noqa: BLE001 — 观测链路失败不得影响交易
            if db is not None:
                db.rollback()
            logger.warning(
                "capital baseline fallback persist failed (session %s)",
                self.session_id, exc_info=True)
        finally:
            if db is not None:
                db.close()
        self._capital_baseline_notified_date = today
        logger.warning("%s (session %s)", msg, self.session_id)
        self._emit("risk", {
            "session_id": self.session_id,
            "gate": "capital_baseline", "action": "fallback",
            "rule": "live_capital", "message": msg,
        })

    def _maybe_notify_advance_ignored(self, now: datetime) -> None:
        """勾选了 14:50 但执行模式不允许 → 当日落一条「已勾选但被忽略」。

        此前是静默失效：会话勾了开关、页面无任何提示、也查不到事件。现在只在
        alert（非 auto/shadow）下拉一条 LiveDecisionEvent + risk 事件，避免
        「勾了以为会提前成交」的误解；auto/shadow 正常执行，不产生噪声。
        """
        if not self._advance_close_enabled_cfg:
            return
        if self.execution_mode in ("auto", "shadow"):
            return
        today = now.date()
        if self._advance_ignored_notified_date == today:
            return
        msg = ("已勾选 14:50 提前收盘价（advance_close_enabled），但执行模式为 %s："
               "本日提前轮次不执行（仅 auto/shadow 生效）；日线信号仍按 15:05 "
               "收盘价判定、次日开盘执行" % self.execution_mode)
        # 先写库（页面可见），再广播（SSE 实时）。任一步失败都不得影响交易。
        db = None
        try:
            db = self._db_session_factory()
            start = datetime.combine(today, datetime.min.time())
            exists = (db.query(LiveDecisionEvent.id)
                      .filter(LiveDecisionEvent.live_session_id == self.session_id,
                              LiveDecisionEvent.gate == "advance_close_ignored",
                              LiveDecisionEvent.created_at >= start)
                      .first())
            if exists is None:
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate="advance_close_ignored",
                    layer="live_gate",
                    action="ignored",
                    param_name="advance_close_enabled",
                    message=msg[:200],
                ))
                db.commit()
        except Exception:  # noqa: BLE001 — 提示链路失败不得影响交易
            if db is not None:
                db.rollback()
            logger.warning("advance_close ignored persist failed", exc_info=True)
        finally:
            if db is not None:
                db.close()
        self._advance_ignored_notified_date = today
        logger.warning("%s (session %s)", msg, self.session_id)
        self._emit("risk", {
            "gate": "advance_close_ignored", "action": "ignored",
            "rule": "advance_close_enabled", "message": msg,
        })

    # ---------------- 日线风控两段式裁定（15:05 预判 / 16:00 终审） ----------------
    def _on_daily_risk_judgement(self, portfolio, phase, ctx, stock_code, pos,
                                 close, condition, threshold, bar,
                                 unauthorized: bool = False) -> None:
        """风控判定留档：preliminary（15:05，只留档）/ final（16:00，唯一可执行依据）。

        唯一键 (session, strategy, code, trade_date, phase) 幂等 upsert：同一交易日
        同一持仓只有一条终审裁定，重复执行只更新、不产生新指令。
        """
        trade_date = bar.bar_time.date() if bar.bar_time else None
        if trade_date is None:
            return
        db = self._db_session_factory()
        try:
            row = (
                db.query(LiveDailyRiskJudgement)
                .filter(
                    LiveDailyRiskJudgement.live_session_id == self.session_id,
                    LiveDailyRiskJudgement.strategy_id == ctx.strategy_id,
                    LiveDailyRiskJudgement.stock_code == stock_code,
                    LiveDailyRiskJudgement.trade_date == trade_date,
                    LiveDailyRiskJudgement.phase == phase,
                )
                .first()
            )
            if row is None:
                row = LiveDailyRiskJudgement(
                    live_session_id=self.session_id,
                    portfolio_id=portfolio.portfolio_id,
                    strategy_id=ctx.strategy_id,
                    stock_code=stock_code,
                    trade_date=trade_date,
                    phase=phase,
                )
                db.add(row)
            row.triggered = bool(condition)
            row.unauthorized = bool(unauthorized)
            row.condition = condition or ""
            row.close_price = close
            row.avg_cost = pos.avg_cost
            row.highest_price = pos.highest_price
            row.threshold = threshold
            db.commit()
        except Exception:  # noqa: BLE001 — 留档失败不影响交易主链路
            db.rollback()
            logger.exception(
                "daily risk judgement persist failed: session=%s strategy=%s %s %s",
                self.session_id, getattr(ctx, "strategy_id", None), stock_code, phase)
        finally:
            db.close()

    def _daily_risk_final_done(self, db, today: date) -> bool:
        """终审幂等：内存标记 + live_sessions.daily_risk_final_done_date。"""
        if self._daily_risk_final_done_date == today:
            return True
        try:
            row = db.get(LiveSession, self.session_id)
            if row is not None and row.daily_risk_final_done_date == today.isoformat():
                self._daily_risk_final_done_date = today
                return True
        except Exception:  # noqa: BLE001
            db.rollback()
        return False

    def _maybe_daily_risk_final(self, now: Optional[datetime] = None) -> None:
        """16:00 日线风控终审（可配）：重判 → 落 final → 生成/校正次日风控单。

        与 15:05 预判用**同一 close 口径**（当日已完成日线 bar 的 close，禁止
        high/low）；取数新鲜度校验同 15:05。16:00 的选择依据：通达信本地日线
        收盘已落盘，判据与回测日线同源，且避开 15:05–15:30 盘后固定价格交易。
        缺数 → 不写 final（次日放行闸按「未裁定」告警并拦单）。
        """
        now = now or now_shanghai()
        if (now.hour, now.minute) < self._daily_risk_final_time:
            return
        if self.execution_mode not in ("auto", "shadow"):
            return
        today = now.date()
        if not self._calendar.is_trading_day(today):
            return
        if self._stop_requested or not self._running:
            return
        db = self._db_session_factory()
        try:
            if self._daily_risk_final_done(db, today):
                return
            stocks, daily_time = self._closer.fetch_daily_risk_stocks(today)
            if not stocks:
                if (now.hour, now.minute) < _DAILY_RISK_FINAL_GIVEUP:
                    logger.warning(
                        "daily risk final: 日线不新鲜/取数失败，下轮重试 (session=%s date=%s)",
                        self.session_id, today)
                    return
                # 宽限过后仍无新鲜日线 → 当日「未裁定」：逐票记事件 + 告警，并标记
                # 当日终审已收口，避免整夜每 60s 全池重拉。次日放行闸无 final → 拦单。
                logger.error(
                    "daily risk final: 16:30 仍无新鲜日线，当日标记未裁定 (session=%s date=%s)",
                    self.session_id, today)
                self._reconcile_daily_risk_judgements(db, today)
                for portfolio in list(self.portfolios):
                    self._drain_decisions(db, portfolio)
                row = db.get(LiveSession, self.session_id)
                if row is not None:
                    row.daily_risk_final_done_date = today.isoformat()
                db.commit()
                self._daily_risk_final_done_date = today
                return
            # 16:00 终审附加对账：日线 close/volume vs 当日 1m 汇总（只告警）。
            # 放在取数成功之后、裁量之前：对账结果不参与任何判定。
            self._cross_check_daily_vs_1m(today, stocks)
            periods = self._closer.daily_risk_periods(today)
            for period in periods:
                bar = BarEvent(stocks=stocks, bar_time=daily_time,
                               period=period, post_close=True,
                               risk_judgement="final")
                for portfolio in list(self.portfolios):
                    try:
                        orders = portfolio.on_bar(
                            bar, period=period, risk_only=True)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "daily risk final on_bar failed: session=%s portfolio=%s",
                            self.session_id, portfolio.portfolio_id)
                        continue
                    for order in orders:
                        if order.signal_bar_date is None and order.bar_time is not None:
                            order.signal_bar_date = order.bar_time.date()
                        try:
                            self._submit_one_order(
                                db, portfolio, order, period, post_close=True)
                        except Exception:  # noqa: BLE001
                            db.rollback()
                            logger.exception(
                                "daily risk final submit failed: session=%s %s",
                                self.session_id, order.stock_code)
            self._reconcile_daily_risk_judgements(db, today)
            for portfolio in list(self.portfolios):
                self._drain_decisions(db, portfolio)
            self._flush_position_peaks()
            row = db.get(LiveSession, self.session_id)
            if row is not None:
                row.daily_risk_final_done_date = today.isoformat()
                db.commit()
            self._daily_risk_final_done_date = today
            logger.info(
                "daily risk final done: session=%s date=%s periods=%s stocks=%s",
                self.session_id, today, periods, len(stocks))
        finally:
            db.close()

    def _reconcile_daily_risk_judgements(self, db: Session, today: date) -> None:
        """逐票比对预判/终审，记不一致事件；预判有、终审无 → 未裁定告警。"""
        try:
            rows = (
                db.query(LiveDailyRiskJudgement)
                .filter(
                    LiveDailyRiskJudgement.live_session_id == self.session_id,
                    LiveDailyRiskJudgement.trade_date == today,
                )
                .all()
            )
        except Exception:  # noqa: BLE001
            db.rollback()
            return
        pre = {(r.strategy_id, r.stock_code): r
               for r in rows if r.phase == "preliminary"}
        fin = {(r.strategy_id, r.stock_code): r
               for r in rows if r.phase == "final"}
        for key, f in fin.items():
            p = pre.get(key)
            if p is None:
                self._recorder.record(
                    gate="daily_risk_final", layer="live_gate", action="final",
                    portfolio_id=f.portfolio_id, strategy_id=f.strategy_id,
                    stock_code=f.stock_code, bar_time=datetime.combine(today, datetime.min.time()),
                    message=("终审裁定（无 15:05 预判对照）：%s，收盘 %s，阈值 %s"
                             % (f.condition or "未触发", f.close_price, f.threshold)),
                )
                continue
            if bool(p.triggered) != bool(f.triggered) or (p.condition or "") != (f.condition or ""):
                self._recorder.record(
                    gate="daily_risk_final", layer="live_gate", action="mismatch",
                    portfolio_id=f.portfolio_id, strategy_id=f.strategy_id,
                    stock_code=f.stock_code, bar_time=datetime.combine(today, datetime.min.time()),
                    message=("预判/终审不一致：15:05 %s(阈值 %s，价 %s) → 16:00 %s(阈值 %s，价 %s)；"
                             "以终审为准"
                             % (p.condition or "未触发", p.threshold, p.close_price,
                                f.condition or "未触发", f.threshold, f.close_price)),
                )
        for key, p in pre.items():
            if key in fin:
                continue
            self._recorder.record(
                gate="daily_risk_final", layer="live_gate", action="unadjudicated",
                portfolio_id=p.portfolio_id, strategy_id=p.strategy_id,
                stock_code=p.stock_code, bar_time=datetime.combine(today, datetime.min.time()),
                message=("终审缺失（未裁定）：15:05 预判 %s，16:00 无 final 裁定；"
                         "次日不放行该持仓风控单" % (p.condition or "未触发")),
            )
            self._notify_unadjudicated(p.stock_code, today)

    def _notify_unadjudicated(self, stock_code: str, trade_date: date) -> None:
        try:
            notify(
                "日线风控终审缺失",
                "%s 的 %s 当日无终审裁定，次日集合竞价不放行其风控单，请检查数据/通道"
                % (trade_date.isoformat(), stock_code),
                level="warning",
            )
        except Exception:  # noqa: BLE001
            logger.debug("notify unadjudicated failed", exc_info=True)

    def _warn_missing_daily_risk_final_prev_day(self) -> None:
        """启动体检：上一交易日的日线风控终审是否缺失（best-effort，不阻断启动）。"""
        factory = self._db_session_factory
        if factory is None:
            return
        try:
            prev = self._prev_trading_day(now_shanghai().date())
        except Exception:  # noqa: BLE001
            logger.debug("daily risk final startup check skipped", exc_info=True)
            return
        if prev is None:
            return
        db = factory()
        try:
            self._warn_missing_daily_risk_final(db, prev)
        except Exception:  # noqa: BLE001 — 体检失败不影响启动
            db.rollback()
            logger.debug("daily risk final startup check failed", exc_info=True)
        finally:
            db.close()

    def _warn_missing_daily_risk_final(self, db: Session, trade_date: date) -> int:
        """「只有 preliminary、没有 final」的显式告警（问题 K，2026-12-23）。

        2026-12-15 库里只有 15:05 预判、无 16:00 终审：终审轮没跑成（引擎 16:00
        前退出 / 日线数据没到位），当天不卖 → 回款链断裂，而工作台**完全静默**
        （只有风控单真的撞到放行闸时才有一条 unadjudicated 事件）。

        这里按 (session, 交易日) 去重后给一次可见告警：WARNING + 决策事件
        （action=missing_final）+ risk 事件落库 + 外发提示，列出缺终审的代码。
        **不补写裁定、不放行卖出**——「无 final 不执行卖出」的安全语义完全不改。
        返回缺失终审的标的数（0 = 无缺失）。
        """
        key = (self.session_id, trade_date)
        if key in self._daily_risk_final_missing_alerted:
            return 0
        try:
            rows = (
                db.query(LiveDailyRiskJudgement)
                .filter(
                    LiveDailyRiskJudgement.live_session_id == self.session_id,
                    LiveDailyRiskJudgement.trade_date == trade_date,
                )
                .all()
            )
        except Exception:  # noqa: BLE001
            db.rollback()
            return 0
        pre = {r.stock_code for r in rows if r.phase == "preliminary"}
        fin = {r.stock_code for r in rows if r.phase == "final"}
        missing = sorted(pre - fin)
        if not missing:
            return 0
        self._daily_risk_final_missing_alerted.add(key)
        shown = ", ".join(missing[:8]) + ("…" if len(missing) > 8 else "")
        msg = (
            "日线风控终审缺失：%s 有 %d 只（%s）只有 15:05 预判、没有 16:00 终审裁定，"
            "当日不会执行对应风控卖出（坚持「无 final 不卖出」），卖出回款链可能中断。"
            "请检查 16:00 前后引擎是否在运行、日线数据是否到位"
            % (trade_date.isoformat(), len(missing), shown))
        logger.warning("%s (session %s)", msg, self.session_id)
        _rec = getattr(self, "_recorder", None)
        if _rec is not None:
            _rec.record(
                gate="daily_risk_final", layer="live_gate", action="missing_final",
                portfolio_id=rows[0].portfolio_id if rows else None,
                stock_code=(missing[0] if len(missing) == 1 else None),
                bar_time=datetime.combine(trade_date, datetime.min.time()),
                message=msg,
            )
        self._emit_risk_safe({
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "daily_risk_final",
            "rule": "daily_risk_final_missing",
            "action": "missing_final",
            "trade_date": trade_date.isoformat(),
            "stocks": missing[:50],
            "count": len(missing),
            "bar_time": datetime.combine(trade_date, datetime.min.time()),
            "message": msg,
        }, persist=True)
        self._alert_message_safe("【实盘】%s" % msg)
        for portfolio in list(self.portfolios):
            try:
                self._drain_decisions(db, portfolio)
            except Exception:  # noqa: BLE001 — 观测链路失败不影响启动
                logger.debug("drain decisions failed after final-missing alert",
                             exc_info=True)
        return len(missing)

    def _daily_risk_release_gate(self, order: OrderEvent) -> str:
        """末日线风控单放行闸：allow / drop / block。

        - 仅作用于**日线级策略**的风控卖单（STOP_LOSS/TAKE_PROFIT/TRAILING_STOP），
          分钟级策略（5m/15m/30m/1h/1m）不受影响（按各周期 bar 判定即执行）。
        - 终审 triggered=True → allow；triggered=False → drop（撤销预判单）。
        - 有预判（preliminary）但无 final → block（保留队列并告警「未裁定」，当日
          不放行该持仓风控单，不拿错数据下单）。
        - 既无 final 也无 preliminary（该股当日未跑两段式，如功能上线前遗留的
          deferred 单）→ allow，保持旧行为，避免把存量队列整日卡死。
        """
        if order.signal_type not in _RISK_SELL_SIGNAL_TYPES:
            return "allow"
        signal_date = getattr(order, "signal_bar_date", None)
        if signal_date is None:
            return "allow"
        ctx = None
        for p in self.portfolios:
            ctx = p.find_strategy(order.strategy_id)
            if ctx is not None:
                break
        if ctx is None or (getattr(ctx, "period", "") or "1m").lower() not in _DAILY_PERIODS:
            return "allow"
        key = (order.strategy_id, order.stock_code, signal_date)
        cached = self._daily_risk_gate_cache.get(key)
        if cached is not None:
            return cached
        db = self._db_session_factory()
        try:
            row = (
                db.query(LiveDailyRiskJudgement)
                .filter(
                    LiveDailyRiskJudgement.live_session_id == self.session_id,
                    LiveDailyRiskJudgement.strategy_id == order.strategy_id,
                    LiveDailyRiskJudgement.stock_code == order.stock_code,
                    LiveDailyRiskJudgement.trade_date == signal_date,
                    LiveDailyRiskJudgement.phase == "final",
                )
                .first()
            )
            preliminary_exists = False
            if row is None:
                preliminary_exists = (
                    db.query(LiveDailyRiskJudgement.id)
                    .filter(
                        LiveDailyRiskJudgement.live_session_id == self.session_id,
                        LiveDailyRiskJudgement.strategy_id == order.strategy_id,
                        LiveDailyRiskJudgement.stock_code == order.stock_code,
                        LiveDailyRiskJudgement.trade_date == signal_date,
                        LiveDailyRiskJudgement.phase == "preliminary",
                    )
                    .first()
                    is not None
                )
        except Exception:  # noqa: BLE001
            db.rollback()
            row = None
            preliminary_exists = False
        finally:
            db.close()
        if row is None and preliminary_exists:
            verdict = "block"
            if key not in self._daily_risk_gate_alerted:
                self._daily_risk_gate_alerted.add(key)
                msg = "终审缺失（未裁定）：%s 的风控单不放行" % signal_date
                self._recorder.record(
                    gate="daily_risk_final", layer="live_gate", action="unadjudicated",
                    portfolio_id=order.portfolio_id, strategy_id=order.strategy_id,
                    stock_code=order.stock_code, bar_time=order.bar_time,
                    message=msg,
                )
                self._notify_unadjudicated(order.stock_code, signal_date)
                # 问题 K（2026-12-23）：不只留 decision 事件与 notify，risk 流也要
                # 可见（过去只在工作台事件日志里一闪而过，容易被当成静默）。
                self._emit_risk_safe({
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "gate": "daily_risk_final",
                    "rule": "daily_risk_final_missing",
                    "action": "unadjudicated",
                    "portfolio_id": order.portfolio_id,
                    "strategy_id": order.strategy_id,
                    "stock_code": order.stock_code,
                    "trade_date": str(signal_date),
                    "bar_time": order.bar_time,
                    "message": ("%s（%s：%s）：当日只有 15:05 预判、无 16:00 终审，"
                                "按既有安全语义不执行卖出"
                                % (msg, order.stock_code, signal_date)),
                }, persist=True)
        elif row is None:
            verdict = "allow"      # 当日未跑两段式（存量 deferred 单）：保持旧行为
        else:
            verdict = "allow" if row.triggered else "drop"
        self._daily_risk_gate_cache[key] = verdict
        return verdict

    def _maybe_close_sweep(self, now: Optional[datetime] = None) -> None:
        """15:05 收盘清扫（薄委托 → DailyCloser）。

        C2（终审）：清扫的回填/apply/终态收敛与 deals 池回填真并发，
        整段持 _book_lock 串行化（清扫内部含自己的 session 与 commit）。
        """
        with self._book_lock:
            self._closer.maybe_close_sweep(now)
            # P1-1（默认关）：15:05 清扫把提前轮委托撤成 canceled 后，残量续做到
            # 次一交易日 09:15 集合竞价（开关关闭时零行为变化）。
            try:
                self._maybe_requeue_advance_residuals(None, source="close_sweep")
            except Exception:  # noqa: BLE001 — 观测增强不得影响收盘收口
                logger.exception("advance residual requeue failed (session %s)",
                                 self.session_id)

    # ---------------- C4 每日对账日报 ----------------
    def _build_reconciliation_report(self, db: Session) -> dict:
        """汇总柜台 vs 虚拟的持仓/现金/净值差异与当日委托/成交笔数（只读）。

        读虚拟账本持 ``_book_lock``（2026-11-28 审计修复）：HTTP 线程直调原实现
        与持锁的 deals 回填池真并发，可读到「现金已扣、持仓未更新」的撕裂快照
        （positions_diff/cash_diff 失真）。
        """
        with self._book_lock:
            return self._build_reconciliation_report_locked(db)

    def _build_reconciliation_report_locked(self, db: Session) -> dict:
        now = now_shanghai()
        today = now.date()
        snap = (
            db.query(LiveAccountSnapshot)
            .filter(LiveAccountSnapshot.live_session_id == self.session_id)
            .order_by(LiveAccountSnapshot.captured_at.desc(),
                      LiveAccountSnapshot.id.desc())
            .first()
        )
        counter: Dict[str, int] = {}
        cash_actual = None
        equity_actual = None
        if snap is not None:
            cash_actual = snap.available_cash
            equity_actual = snap.total_asset
            for p in (snap.positions or []):
                counter[str(p.stock_code)] = int(p.quantity or 0)
        virtual: Dict[str, int] = {}
        cash_expected = Decimal("0")
        for port in self.ctx.portfolios:
            cash_expected += Decimal(str(port.account.cash or 0))
            for strat in (getattr(port, "strategies", None) or []):
                for code, pos in (getattr(strat, "positions", None) or {}).items():
                    qty = int(getattr(pos, "quantity", 0) or 0)
                    if qty > 0:
                        virtual[code] = virtual.get(code, 0) + qty
        codes = set(counter) | set(virtual)
        matched = sum(1 for c in codes if counter.get(c, 0) == virtual.get(c, 0))
        equity_expected = self.virtual_equity()
        check = self._latest_equity_check or {}
        # 当日委托/成交：created_at 存 UTC，按上海日界换算（与 out_of_pool 事件同口径）。
        day_start_utc = (datetime.combine(today, datetime.min.time())
                         - timedelta(hours=8))
        order_count = (
            db.query(func.count(LiveOrder.id))
            .filter(LiveOrder.live_session_id == self.session_id,
                    LiveOrder.created_at >= day_start_utc)
            .scalar() or 0
        )
        trade_count = (
            db.query(func.count(LiveTrade.id))
            .filter(LiveTrade.live_session_id == self.session_id,
                    LiveTrade.created_at >= day_start_utc)
            .scalar() or 0
        )
        pct = None
        if equity_expected > 0 and equity_actual is not None:
            pct = ((Decimal(str(equity_actual)) - equity_expected)
                   / equity_expected)
        # G4：当日盘前效果（只读；失败不影响日报主体）
        pre_open_today = None
        try:
            from core.services.live_service import pre_open_stats
            stats = pre_open_stats(db, self.session_id, today, today, "day")
            if stats and stats.get("items"):
                pre_open_today = stats["items"][0]
        except Exception:  # noqa: BLE001 — 统计失败不阻断对账
            logger.debug("pre_open_stats failed in daily report", exc_info=True)
        return {
            "report_date": today,
            "engine": self._engine_key,
            "positions_total": len(codes),
            "positions_matched": matched,
            "positions_diff": len(codes) - matched,
            "cash_expected": cash_expected,
            "cash_actual": cash_actual,
            "cash_diff": (Decimal(str(cash_actual)) - cash_expected
                          if cash_actual is not None else None),
            "equity_expected": equity_expected,
            "equity_actual": equity_actual,
            "equity_deviation_pct": pct,
            "order_count": int(order_count),
            "trade_count": int(trade_count),
            "detail": {
                "position_diffs": [
                    {"stock_code": c, "counter_qty": counter.get(c, 0),
                     "virtual_qty": virtual.get(c, 0)}
                    for c in sorted(codes)
                    if counter.get(c, 0) != virtual.get(c, 0)
                ],
                "out_of_pool_value": check.get("out_of_pool_value"),
                "expected_total_ex_out_of_pool": check.get("expected_total"),
                "captured_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                # G4：盘前报出/成交/越价撤单/重排/积压（当日，可能为 None）
                "pre_open": pre_open_today,
                "snapshot_at": (
                    snap.captured_at.strftime("%Y-%m-%d %H:%M:%S")
                    if snap is not None and snap.captured_at else None),
            },
        }

    def _maybe_daily_report(self, now: Optional[datetime] = None) -> None:
        """15:05 收盘收口后每交易日生成一次对账日报（失败只告警，不影响交易）。

        与 `_maybe_close_sweep` 同点：此时在途单已终态收敛、成交已回填，
        柜台快照与虚拟账本的差异最可信。报表只读聚合，不改任何账。
        """
        if now is None:
            now = self.ctx.clock()
        if (now.hour, now.minute) < (15, 5):
            return
        today = now.date()
        if not self._calendar.is_trading_day(today):
            return
        if self._daily_report_date == today:
            return
        db = None
        try:
            from core.services.live_service import upsert_reconciliation_report
            db = self._db_session_factory()
            if db is None:
                return
            payload = self._build_reconciliation_report(db)
            _, err = upsert_reconciliation_report(db, self.session_id, payload)
            if err:
                logger.warning(
                    "daily reconciliation report failed (session %s): %s",
                    self.session_id, err)
                return
            self._daily_report_date = today
            logger.info(
                "daily reconciliation report written (session %s, %s)",
                self.session_id, today)
        except Exception:  # noqa: BLE001 — 观测报表失败不影响交易
            logger.warning(
                "daily reconciliation report error (session %s)",
                self.session_id, exc_info=True)
        finally:
            if db is not None:
                db.close()

    # ---------------- A3 组合资金日序列 ----------------
    def _write_daily_portfolio_snapshots(self, today: date) -> None:
        """14:30 日终写每组合一行资金快照（A3，upsert，失败只告警）。

        `risk_value` 与熔断/回撤同口径（扣累计外部净流入）；`total_value` 是
        实际资产（cash + 持仓市值），仓位分配口径。`weight` 按账户总市值占比。
        """
        db = self._db_session_factory()
        if db is None:
            return
        try:
            payloads = []
            account_total = Decimal("0")
            for port in (self.ctx.portfolios or []):
                with self._book_lock:
                    cash = Decimal(str(port.account.cash or 0))
                    market_value = port._holdings_value()
                    risk_value = port.risk_equity()
                    detail = []
                    price_snapshot = getattr(port, "_price_snapshot", {}) or {}
                    for strat in (getattr(port, "strategies", None) or []):
                        for code, pos in (getattr(strat, "positions", None) or {}).items():
                            qty = int(getattr(pos, "quantity", 0) or 0)
                            if qty <= 0:
                                continue
                            price = price_snapshot.get(code)
                            if price is None:
                                price = getattr(pos, "avg_cost", None)
                            mv = (Decimal(str(price)) * qty
                                  if price is not None else None)
                            detail.append({
                                "stock_code": code,
                                "quantity": qty,
                                "market_value": (str(mv) if mv is not None
                                                 else None),
                            })
                total = cash + market_value
                account_total += total
                payloads.append({
                    "live_session_id": self.session_id,
                    "portfolio_strategy_id": port.portfolio_id,
                    "trade_date": today,
                    "cash": cash,
                    "market_value": market_value,
                    "total_value": total,
                    "risk_value": risk_value,
                    "position_count": len(detail),
                    "detail": json.dumps(detail, ensure_ascii=False),
                })
            for payload in payloads:
                weight = None
                if account_total > 0:
                    weight = (payload["total_value"] / account_total
                              ).quantize(Decimal("0.000001"))
                values = dict(payload, weight=weight)
                stmt = sqlite_insert(LivePortfolioDaily).values(**values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["live_session_id",
                                    "portfolio_strategy_id", "trade_date"],
                    set_={
                        "cash": values["cash"],
                        "market_value": values["market_value"],
                        "total_value": values["total_value"],
                        "risk_value": values["risk_value"],
                        "weight": values["weight"],
                        "position_count": values["position_count"],
                        "detail": values["detail"],
                    },
                )
                db.execute(stmt)
            db.commit()
        except Exception:  # noqa: BLE001 — 观测快照失败不影响日终估值
            db.rollback()
            logger.warning(
                "daily portfolio snapshot write failed (session %s, %s)",
                self.session_id, today, exc_info=True)
        finally:
            db.close()

    def backfill_daily_portfolio_snapshot(self, only_if_missing: bool = False) -> None:
        """启动/停止兜底：交易日补写当日组合资金快照。

        原本只有 14:30 日终调度会写 ``live_portfolio_daily``，会话在 14:30 前
        被停止（或 alert 模式不进日终调度）就永远没有当日行。启动时持仓已
        recover、停止时内存账本仍完整，各补写一次；14:30 的日终 upsert 会把
        同日行覆盖成收盘口径。
        """
        today = now_shanghai().date()
        try:
            if not self._calendar.is_trading_day(today):
                return
        except Exception:  # noqa: BLE001 — 日历不可用时不猜交易日，绝不补写脏数据
            logger.warning(
                "daily snapshot backfill: 交易日历不可用，跳过 (session %s)",
                self.session_id, exc_info=True)
            return
        if only_if_missing and self._has_daily_portfolio_snapshot(today):
            return
        self._write_daily_portfolio_snapshots(today)
        logger.info(
            "daily portfolio snapshot backfilled (session %s, %s, only_if_missing=%s)",
            self.session_id, today, only_if_missing)

    def _has_daily_portfolio_snapshot(self, today: date) -> bool:
        factory = self._db_session_factory
        if factory is None:
            return False
        db = factory()
        if db is None:
            return False
        try:
            written = {
                int(row[0]) for row in
                db.query(LivePortfolioDaily.portfolio_strategy_id)
                .filter(
                    LivePortfolioDaily.live_session_id == self.session_id,
                    LivePortfolioDaily.trade_date == today,
                )
                .distinct()
                .all()
            }
            expected = {
                int(p.portfolio_id) for p in (self.ctx.portfolios or [])
            }
            # 多组合会话只要还有组合缺当日行，就允许补写（upsert 幂等）。
            return bool(expected) and expected.issubset(written)
        except Exception:  # noqa: BLE001 — 查询失败按「无行」处理，补写是 upsert
            return False
        finally:
            db.close()

    def _apply_account_halt(self, portfolio: Portfolio,
                            orders: List[OrderEvent]) -> List[OrderEvent]:
        """账户级熔断/日亏暂停 + 全局应急开关：剥掉本批 BUY，SELL 保留。"""
        if not orders:
            return orders
        rules = []
        if self._global_halt:
            rules.append(("global_emergency", "全局应急开关"))
        if self._account_risk.halted:
            rule = ("max_drawdown" if self._account_risk.breaker_active
                    else "daily_loss")
            rules.append(("account_risk_halt", "账户级 %s" % rule))
        if not rules:
            return orders
        stripped = [o for o in orders if o.trade_type == TradeType.BUY]
        if not stripped:
            return orders
        for gate, label in rules:
            for order in stripped:
                self._rec_live(
                    gate, "strip", portfolio, order,
                    message="%s 暂停新开仓：剥掉 BUY %s（%s）" % (
                        label, order.stock_code, order.signal_name),
                )
        logger.warning(
            "session %s portfolio %s 剥离 %d 个 BUY（%s）",
            self.session_id, portfolio.portfolio_id, len(stripped),
            "、".join(label for _, label in rules))
        return [o for o in orders if o.trade_type != TradeType.BUY]

    def _refresh_global_switch(self, force: bool = False) -> None:
        """M2：读取全局应急开关（30s 节流；失败保持旧值，不阻断交易）。"""
        now = time.monotonic()
        if not force and now - self._global_switch_checked_at < 30:
            return
        self._global_switch_checked_at = now
        db = self._db_session_factory()
        if db is None:
            return
        try:
            from core.models import LiveGlobalSwitch
            row = db.query(LiveGlobalSwitch).filter(
                LiveGlobalSwitch.id == 1).first()
            self._global_halt = bool(row and row.halt_new_positions)
        except Exception:  # noqa: BLE001 — 开关读取失败保持旧值
            logger.warning("global switch refresh failed (session %s)",
                           self.session_id, exc_info=True)
        finally:
            db.close()

    def set_global_halt(self, halted: bool) -> None:
        """M2：API 写入后即时同步内存态（无需等下一轮刷新）。"""
        self._global_halt = bool(halted)
        self._global_switch_checked_at = time.monotonic()

    def _refresh_capital_enforce_switch(self, force: bool = False) -> None:
        """G1：会话级资金强制开关（30s 节流；读取失败保持旧值，不阻断交易）。"""
        if self._capital_enforce is None:
            return
        now = time.monotonic()
        if not force and now - self._capital_enforce_checked_at < 30:
            return
        self._capital_enforce_checked_at = now
        db = self._db_session_factory()
        if db is None:
            return
        try:
            from core.models import CapitalPairingPlan, LiveSession
            row = db.query(LiveSession).filter(
                LiveSession.id == self.session_id).first()
            enabled = bool(getattr(row, "capital_enforce_enabled", False))
            self._set_capital_enforce_enabled(enabled)
            # G3：健康暂停只停“新增借出”，不释放已有借据（人工恢复即恢复）。
            plan_id = (self._capital_enforce or {}).get("plan_id")
            blocked = False
            if plan_id is not None:
                plan_row = db.query(CapitalPairingPlan.status).filter(
                    CapitalPairingPlan.id == int(plan_id)).first()
                blocked = bool(plan_row and plan_row[0] in (
                    "SUSPENDED", "RETIRED"))
            if blocked != self._capital_health_blocked:
                self._capital_health_blocked = blocked
                self._emit("risk", {
                    "gate": "capital_health",
                    "rule": "health_suspend" if blocked else "health_resume",
                    "action": "block_new_lending" if blocked else "restore",
                    "session_id": self.session_id,
                    "final_qty": None,
                    "message": ("拼盘健康状态为暂停/退役：停止新增借出，"
                                "存量借据按到期/召回自然回收" if blocked else
                                "拼盘健康状态恢复：重新允许借据计入可用资金"),
                })
        except Exception:  # noqa: BLE001 — 开关读取失败保持旧值
            logger.warning("capital enforce switch refresh failed (session %s)",
                           self.session_id, exc_info=True)
        finally:
            db.close()

    def set_cash_outlet_mode(self, mode: str) -> str:
        """G4：API 写入后即时同步；非法值回落 OFF（不影响交易链路）。"""
        target = str(mode or "OFF").upper()
        if target not in ("OFF", "P1", "P2", "P3"):
            target = "OFF"
        if target != self._cash_outlet_mode:
            previous = self._cash_outlet_mode
            self._cash_outlet_mode = target
            self._emit("risk", {
                "gate": "cash_outlet",
                "rule": "mode_change",
                "action": "%s->%s" % (previous, target),
                "session_id": self.session_id,
                "final_qty": None,
                "message": "现金管理分级模式切换：%s → %s（仅台账放行级别）"
                           % (previous, target),
            })
        self._cash_outlet_checked_at = time.monotonic()
        return self._cash_outlet_mode

    def _refresh_cash_outlet_mode(self, force: bool = False) -> None:
        """G4：会话级出口模式（30s 节流；读取失败保持旧值）。"""
        now = time.monotonic()
        if not force and now - self._cash_outlet_checked_at < 30:
            return
        self._cash_outlet_checked_at = now
        db = self._db_session_factory()
        if db is None:
            return
        try:
            from core.models import LiveSession
            row = db.query(LiveSession.cash_outlet_mode).filter(
                LiveSession.id == self.session_id).first()
            if row is not None:
                self.set_cash_outlet_mode(row[0])
        except Exception:  # noqa: BLE001 — 开关读取失败保持旧值
            logger.warning("cash outlet mode refresh failed (session %s)",
                           self.session_id, exc_info=True)
        finally:
            db.close()

    def set_capital_enforce_enabled(self, enabled: bool) -> bool:
        """G1：API 写入后即时同步；关闭当根 bar 起回到现有资金口径。"""
        self._capital_enforce_checked_at = time.monotonic()
        return self._set_capital_enforce_enabled(enabled)

    def _set_capital_enforce_enabled(self, enabled: bool) -> bool:
        """切换强制态；关闭时全额释放借据（只回收不新增）。

        额度按借据未归还余额实时计算，因此释放后 ``_buy_available_cash`` /
        ``_capital_share`` 立即恢复改动前口径，无需等待下次启动。
        """
        target = bool(enabled and self._capital_enforce)
        if target == self._capital_enforce_enabled:
            return target
        self._capital_enforce_enabled = target
        if not target:
            released = release_all(self._capital_enforce, self.ctx.clock())
            self._capital_reconcile_block = ""
            if released:
                self._emit("risk", {
                    "gate": "capital_enforce",
                    "rule": "kill_switch",
                    "action": "release",
                    "session_id": self.session_id,
                    "final_qty": None,
                    "message": ("资金强制已关闭：释放 %d 笔借据，停止新增借出，"
                                "立即回到原资金口径" % released),
                })
        else:
            self._emit("risk", {
                "gate": "capital_enforce",
                "rule": "enable",
                "action": "activate",
                "session_id": self.session_id,
                "final_qty": None,
                "message": "资金强制已开启：按借据未归还余额计入组合可用资金",
            })
        return target

    def _capital_enforce_net(self, portfolio_id: int) -> Decimal:
        """该组合借据净额；强制关闭、未绑定拼盘或健康暂停时恒为 0。"""
        if not self._capital_enforce_enabled or self._capital_enforce is None:
            return Decimal("0")
        if self._capital_health_blocked:
            return Decimal("0")
        return portfolio_delta(self._capital_enforce, portfolio_id)

    def _capital_reconcile_inputs(self) -> dict:
        """G2：把内存态整理成对账入参（只读，不改账）。"""
        ports: list = []
        for p in self.portfolios:
            positions: dict = {}
            for ctx in (getattr(p, "strategies", None) or []):
                for code, pos in (getattr(ctx, "positions", None) or {}).items():
                    positions[code] = (positions.get(code, Decimal("0"))
                                       + getattr(pos, "market_value",
                                                 Decimal("0")))
            try:
                total_value = p.current_value()
            except Exception:  # noqa: BLE001 — 无持仓快照时退回现金
                total_value = p.account.cash
            floor = Decimal("0")
            pct = getattr(p, "min_cash_reserve_pct", None)
            if pct:
                floor = (total_value * Decimal(str(pct))).quantize(
                    Decimal("0.01"))
            ports.append({
                "portfolio_id": p.portfolio_id,
                "cash": p.account.cash,
                "total_value": total_value,
                "positions": positions,
                "cash_floor": floor,
                "reserved_buy": self._reserved_buy_cash(p.portfolio_id),
            })
        real_available = self._latest_account_cash or self._account_total_capital
        real_quotas = None
        if real_available is not None:
            base = (Decimal(str(real_available)) * Decimal("0.98")).quantize(
                Decimal("0.01"))
            real_quotas = {
                p.portfolio_id: (base * self._capital_share(p)).quantize(
                    Decimal("0.01"))
                for p in self.portfolios
            }
        limits = [
            getattr(p, "max_single_position_pct", None)
            for p in self.portfolios
        ]
        limits = [x for x in limits if x is not None and x > 0]
        return {
            "portfolios": ports,
            "loan_book": (self._capital_enforce or {}).get("book"),
            "real_available": real_available,
            "real_quotas": real_quotas,
            "concentration_limit": max(limits) if limits else None,
        }

    def _maybe_reconcile_capital(self, bar) -> None:
        """G2：强开时 30s 节流跑 0019 恒等式；按 ``capital_enforce_mode`` 处置。

        2026-12-23（问题 L）：新增 ``capital_enforce_mode``（默认 **warn**）——
        - ``off``  ：不跑恒等式（零开销，相当于关掉这条对账）；
        - ``warn`` ：跑并告警（risk 事件落库 + 日志），**不阻断**买入（默认）；
        - ``block``：跑并在阻断类失败时停止新增买入（旧行为）。
        ``capital_enforce_enabled`` 的既有语义不变（拼盘借据强开/关闭）。
        失败只影响买入额度，不撤单、不强平；恢复通过自动消除（下一轮对账）。
        """
        if not self._capital_enforce_enabled or self._capital_enforce is None:
            return
        if getattr(self, "_capital_enforce_mode", "warn") == "off":
            return
        now = time.monotonic()
        if now - self._capital_reconcile_at < 30:
            return
        self._capital_reconcile_at = now
        try:
            report = reconcile_capital(**self._capital_reconcile_inputs())
        except Exception:  # noqa: BLE001 — 对账异常不阻断交易，保持旧态
            logger.warning("capital reconcile failed (session %s)",
                           self.session_id, exc_info=True)
            return
        block = ",".join(str(i) for i in report["blocking"])
        if block == self._capital_reconcile_block:
            return
        self._capital_reconcile_block = block
        mode = getattr(self, "_capital_enforce_mode", "warn")
        if block:
            names = [it["name"] for it in report["items"]
                     if it["id"] in report["blocking"]]
            # warn 档（默认）：只告警不阻断 —— 事件里写明「未阻断」避免误判。
            action = "block" if mode == "block" else "warn"
            suffix = ("停止新增买入" if mode == "block"
                      else "仅告警（capital_enforce_mode=warn），不阻断买入")
            payload = {
                "gate": "capital_reconcile",
                "rule": "identity_block",
                "action": action,
                "session_id": self.session_id,
                "final_qty": None,
                "message": ("资金对账失败（%s）：%s；%s"
                            % (block, "、".join(names), suffix)),
            }
            self._emit("risk", payload)
            if mode == "warn":
                logger.warning(
                    "capital reconcile identity failed (%s): %s → warn only, "
                    "买入未阻断 (session %s)",
                    block, "、".join(names), self.session_id)
                try:
                    self._persist_risk_decision(payload)
                except Exception:  # noqa: BLE001
                    logger.debug("persist capital warn failed", exc_info=True)
        else:
            self._emit("risk", {
                "gate": "capital_reconcile",
                "rule": "identity_block",
                "action": "resume",
                "session_id": self.session_id,
                "final_qty": None,
                "message": "资金对账通过，恢复新增买入",
            })

    def _dry_run_submit_outcome(
        self, db, portfolio: Portfolio, order: OrderEvent, period: str,
    ) -> Tuple[str, str]:
        """dry-run 闸门判定：复用真实提交链同一批只读闸门，不写任何行。

        顺序与 `_submit_one_order` 对齐（收盘顺延 → 交易日历 → B-1 deferred →
        D6 去重 → bar 幂等 → 在途/人工核对 → 资金/T+1 审批）。新增闸门时必须
        两处同步，避免 dry-run 与真实结果分叉。
        """
        ctx = portfolio.find_strategy(order.strategy_id)
        if ctx is None:
            return _SUBMIT_BLOCKED, "策略上下文缺失"
        bt = order.bar_time
        deferred_by_close = bool(
            bt is not None and (bt.hour, bt.minute) >= _MARKET_CLOSE_TIME)
        if deferred_by_close:
            order.signal_bar_date = bt.date()
            order._after_close_defer = True
        elif period not in self._DAILY_PERIODS and bt is not None:
            wall = self.ctx.clock()
            if (wall.date() == bt.date()
                    and (wall.hour, wall.minute) >= _MARKET_CLOSE_TIME):
                deferred_by_close = True
                order._after_close_defer = True
        if (bt is not None and not deferred_by_close
                and not self._trading_allowed_for(bt, period)):
            return _SUBMIT_BLOCKED, "非交易日/非交易时段"
        if deferred_by_close or self._should_defer_order(portfolio, order):
            return _SUBMIT_DEFERRED, "顺延至次一交易日"
        op = "buy" if order.trade_type == TradeType.BUY else "sell"
        if bt is not None:
            dup = db.query(LiveOrder).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.portfolio_strategy_id == order.portfolio_id,
                LiveOrder.strategy_id == order.strategy_id,
                LiveOrder.stock_code == order.stock_code,
                LiveOrder.bar_time == bt,
                LiveOrder.trade_type == op,
                LiveOrder.status.in_(["submitted", "partial", "filled"]),
            ).first()
            if dup is not None:
                return _SUBMIT_BLOCKED, "同 bar 同向单已存在（order=%s）" % dup.id
        if not getattr(order, "_requote", False):
            prev_mark = self._bar_already_processed(db, order)
            if prev_mark is not None:
                return _SUBMIT_BLOCKED, "该 bar 已处理（幂等跳过）"
        inflight = db.query(LiveOrder).filter(
            LiveOrder.live_session_id == self.session_id,
            LiveOrder.portfolio_strategy_id == order.portfolio_id,
            LiveOrder.strategy_id == order.strategy_id,
            LiveOrder.stock_code == order.stock_code,
            LiveOrder.trade_type == op,
            LiveOrder.status.in_(["submitted", "partial"]),
            or_(
                LiveOrder.error_message.is_(None),
                ~LiveOrder.error_message.like(_UNTRACEABLE_MARKER + "%"),
            ),
        ).first()
        if inflight is not None:
            return _SUBMIT_BLOCKED, "同向在途单未确认（order=%s）" % inflight.id
        review = db.query(LiveOrder).filter(
            LiveOrder.live_session_id == self.session_id,
            LiveOrder.portfolio_strategy_id == order.portfolio_id,
            LiveOrder.strategy_id == order.strategy_id,
            LiveOrder.stock_code == order.stock_code,
            LiveOrder.trade_type == op,
            LiveOrder.status.in_(["submitted", "partial"]),
            LiveOrder.error_message.startswith(_MANUAL_REVIEW_MARKER,
                                              autoescape=True),
        ).first()
        if review is not None:
            return _SUBMIT_BLOCKED, "同向委托 %s 待人工核对" % review.id
        pos = ctx.positions.get(order.stock_code)
        if pos is None:
            return _SUBMIT_BLOCKED, "无持仓（无可卖数量）"
        # 资金/T+1 审批只算不下单；SELL 走 T+1 可卖量。
        cash_cap = (self._buy_available_cash(portfolio)
                    if order.trade_type == TradeType.BUY else None)
        capped = self._engine.cap_quantity(
            order, portfolio.account, pos,
            available_cash_cap=cash_cap,
            **self._exposure_kwargs(portfolio, ctx, order),
        )
        if capped is None:
            return _SUBMIT_BLOCKED, "资金/T+1/仓位审批未通过"
        order.quantity = capped
        return _SUBMIT_SUBMITTED, ""

    def emergency_liquidate_all(
        self, reason: Optional[str] = None,
        operator: Optional[str] = None, dry_run: bool = False,
    ) -> dict:
        """M2 一键全平：逐组合逐持仓生成 SELL CLOSE，走既有提交闸门链。

        不绕过熔断/时点/T+1/在途门；任一单失败只记日志不中断其它组合。
        返回三态计数（受理 / 被拦 / 顺延）+ 逐票明细，计数取自提交链真实返回值，
        不再把「闸门静默拦截」算成提交成功。

        ``dry_run=True``：走同一套遍历、整仓取量与闸门判定，但**不提交、不写
        live_orders、不改持仓与资金**；三态语义为「真跑会发生什么」。审计照写，
        但 gate 标 `global_emergency_dry_run` 且 archived_at 已置（不计待处理告警）。
        """
        db = self._db_session_factory()
        if db is None:
            return {"submitted": 0, "blocked": 0, "deferred": 0,
                    "errors": 0, "details": [], "error": "db unavailable"}
        operator = (operator or "").strip() or _SUBMIT_OPERATOR_UNKNOWN
        submitted = 0
        blocked = 0
        deferred = 0
        errors = 0
        details: List[dict] = []
        try:
            now = self.ctx.clock()
            for portfolio in list(self.ctx.portfolios or []):
                price_snapshot = getattr(portfolio, "_price_snapshot", {}) or {}
                for strat in list(getattr(portfolio, "strategies", None) or []):
                    strategy_id = getattr(strat, "strategy_id", None)
                    positions = getattr(strat, "positions", None) or {}
                    for code, pos in list(positions.items()):
                        qty = int(getattr(pos, "quantity", 0) or 0)
                        if qty <= 0 or strategy_id is None:
                            continue
                        price = price_snapshot.get(code)
                        if price is None:
                            price = getattr(pos, "avg_cost", None)
                        order = None
                        final_qty = 0
                        if price is None:
                            outcome = _SUBMIT_BLOCKED
                            reason_txt = "无可用价格（行情快照与成本价均缺失）"
                            blocked += 1
                        else:
                            order = OrderEvent(
                                strategy_id=strategy_id,
                                portfolio_id=portfolio.portfolio_id,
                                stock_code=code, trade_type=TradeType.SELL,
                                signal_type=SignalType.CLOSE, quantity=qty,
                                price=Decimal(str(price)), bar_time=now,
                                signal_name="emergency_liquidate", period="1d",
                            )
                            try:
                                if dry_run:
                                    outcome, reason_txt = \
                                        self._dry_run_submit_outcome(
                                            db, portfolio, order, "1d")
                                else:
                                    # 三态以提交链写入 order 的 outcome 为准（提前
                                    # return 的路径无法靠返回值区分顺延/拦截）。
                                    self._submit_one_order(
                                        db, portfolio, order, "1d",
                                        emit_signal=False)
                                    outcome = getattr(
                                        order, "_submit_outcome", None) \
                                        or _SUBMIT_BLOCKED
                                    reason_txt = getattr(
                                        order, "_submit_reason", "") or ""
                            except Exception as exc:  # noqa: BLE001 — 单票失败不中断全平
                                db.rollback()
                                outcome = getattr(
                                    order, "_submit_outcome", _SUBMIT_BLOCKED)
                                outcome = outcome or _SUBMIT_BLOCKED
                                if outcome != _SUBMIT_SUBMITTED:
                                    errors += 1
                                reason_txt = "提交异常：%s" % exc
                                logger.exception(
                                    "组合 %s 应急全平提交失败（%s）",
                                    portfolio.portfolio_id, code)
                            if outcome == _SUBMIT_SUBMITTED:
                                submitted += 1
                                final_qty = int(
                                    getattr(order, "quantity", qty) or 0)
                            elif outcome == _SUBMIT_DEFERRED:
                                deferred += 1
                            else:
                                blocked += 1
                        details.append({
                            "code": code, "quantity": qty,
                            "status": outcome, "reason": reason_txt or "",
                        })
                        # 审计：成功/被拦/顺延/异常都落行，含操作者与结构化数量。
                        # dry-run 行用独立 gate 且 archived_at 已置（不进待处理告警）。
                        try:
                            db.add(LiveDecisionEvent(
                                live_session_id=self.session_id,
                                gate=("global_emergency_dry_run" if dry_run
                                      else "global_emergency"),
                                layer="global",
                                action=("liquidate_dry_run" if dry_run
                                        else "liquidate"),
                                bar_time=now,
                                portfolio_id=portfolio.portfolio_id,
                                strategy_id=strategy_id,
                                stock_code=code,
                                param_name="liquidate_all",
                                requested_qty=qty,
                                final_qty=final_qty,
                                operator=operator,
                                result=outcome,
                                archived_at=(now if dry_run else None),
                                archive_reason=("dry-run" if dry_run else None),
                                message=(("[dry-run] " if dry_run else "")
                                         + "应急全平 %s %s x%s [%s]：%s" % (
                                             portfolio.portfolio_id, code, qty,
                                             outcome, reason or reason_txt
                                             or ""))[:200],
                            ))
                            db.commit()
                        except Exception:  # noqa: BLE001
                            db.rollback()
            return {
                "submitted": submitted, "blocked": blocked,
                "deferred": deferred, "errors": errors,
                "details": details,
            }
        finally:
            db.close()

    # ---------------- bar 驱动 ----------------
    def _minute_store(self):
        """懒加载自有分钟库：未启用下载器 / 库文件不存在 → None（不主动建库）。"""
        if self._minute_store_cache is not False:
            return self._minute_store_cache
        store = None
        try:
            from core.services.minute_download.store import (
                MinuteStore, default_store_path,
            )
            path = default_store_path()
            if path.exists():
                store = MinuteStore(path)
        except Exception:  # noqa: BLE001 — 观测用途，失败按不可用处理
            store = None
        self._minute_store_cache = store
        return store

    def _cross_check_daily_vs_1m(self, today: date,
                                 daily_stocks: dict) -> None:
        """16:00 终审附加对账：日线 close/volume vs 当日 1m 汇总（只告警不阻断）。

        阈值：``live.minute_download.cross_check``（默认 close 0.1% / volume 0.5%，
        覆盖逐根「手→股」取整漂移）。不一致出 ``daily_1m_cross_check`` risk 事件，
        事件带两边数值与差异；不修改日线、不影响风控裁量与下单。每交易日一次；
        库不可用或无当日 1m 数据时静默跳过。
        """
        if self._daily_1m_cross_check_date == today:
            return
        store = self._minute_store()
        if store is None:
            return
        max_close, max_volume = 0.1, 0.5
        try:
            section = ((load_config() or {}).get("live") or {}).get(
                "minute_download") or {}
            qc_cfg = (section.get("cross_check")
                      if isinstance(section, dict) else None) or {}
            max_close = float(qc_cfg.get("max_close_dev_pct", 0.1))
            max_volume = float(qc_cfg.get("max_volume_dev_pct", 0.5))
        except (TypeError, ValueError):
            pass
        daily = {}
        for code, bar in (daily_stocks or {}).items():
            daily[str(code)] = {
                "close": bar.get("close"),
                "volume": bar.get("volume"),
            }
        try:
            from core.services.minute_download.qc import (
                cross_check_day, format_report,
            )
            report = cross_check_day(store, today, daily, max_close, max_volume)
        except Exception:  # noqa: BLE001 — 对账失败不影响终审
            logger.warning("daily_1m_qc 执行失败（跳过）", exc_info=True)
            return
        self._daily_1m_cross_check_date = today
        if not report.get("checked"):
            return
        text = format_report(report, today)
        if not report.get("mismatches"):
            logger.info("[daily-1m-qc] %s (session %s)", text, self.session_id)
            return
        logger.warning("[daily-1m-qc] %s (session %s)", text, self.session_id)
        self._emit_risk_safe({
            "rule": "daily_1m_cross_check",
            "gate": "daily_1m_cross_check",
            "session_id": self.session_id,
            "engine": self._engine_key,
            "trade_date": today.isoformat(),
            "checked": int(report["checked"]),
            "missing": list(report.get("missing") or [])[:50],
            "mismatch_count": len(report["mismatches"]),
            "max_close_dev_pct": report["max_close_dev_pct"],
            "max_volume_dev_pct": report["max_volume_dev_pct"],
            "mismatches": report["mismatches"][:20],
            "message": text,
            "at": now_shanghai().strftime("%Y-%m-%d %H:%M:%S"),
        }, persist=False)

    def _on_minute_gap(self, payload: dict) -> None:
        """1m 缺根审计（BarPoller.on_gap）：缺口必须可见，不允许静默少判定。

        过去源停写/跨源切换/窗口空洞只会让该分钟「没有触发」，日志与工作台
        都看不到，等于判定次数少一次且不可复现回测。这里只留痕（WARNING +
        risk 事件），不补派、不阻断——补派口径仍由桥离线缺口审计专管。

        同时把缺根写进自有库的「源级可解释缺口」台账（source=``tq_1m``，
        与回测取数同源）：11:30 在 2026-11-24 这类日被上游丢弃时，台账记录
        ``missing=["11:30"]``、``actual_total=239``、``affects_judgment=True``，
        回放据此对齐判定次数（实盘 240 vs 回测 239）。
        """
        try:
            total = int(payload.get("missing_total") or 0)
            codes = int(payload.get("codes") or 0)
            sample = payload.get("sample") or {}
            message = (
                "分钟数据缺口 %d 根（%d 只票），该时段无判定、不补派" % (total, codes))
            logger.warning("%s：%s", message, sample)
            self._emit("risk", {
                "rule": "minute_gap",
                "session_id": self.session_id,
                "engine": self._engine_key,
                "message": message,
                "missing_total": total,
                "codes": codes,
                "sample": sample,
                "at": now_shanghai().strftime("%Y-%m-%d %H:%M:%S"),
            })
            self._record_gap_ledger(payload.get("missing") or sample)
        except Exception:  # noqa: BLE001 — 审计投递失败不影响行情主链路
            logger.warning("分钟缺口事件投递失败", exc_info=True)

    def _record_gap_ledger(self, sample: dict) -> None:
        """把缺根样本并入当日台账（同源同日同票取并集，幂等）。

        只用于观测/回放对齐：``expected_total`` 固定 240，``actual_total`` 由
        缺失标签数反推（``240 - len(missing)``），上午/下午根数按 120 名义值
        反推展示——权威审计仍以 ``minute_labels.audit_day`` 为准。
        """
        if not isinstance(sample, dict) or not sample:
            return
        store = self._minute_store()
        if store is None:
            return
        day = now_shanghai().date().isoformat()
        try:
            existing = {
                row["code"]: row
                for row in store.label_gaps(trade_date=day, source="tq_1m")
            }
            rows = []
            for code, labels in sample.items():
                prev = existing.get(str(code)[:6])
                merged = sorted(set(
                    (prev["missing"] if prev else []) + [str(x) for x in labels]))
                morning_missing = [x for x in merged if x <= "11:30"]
                afternoon_missing = [x for x in merged if x >= "13:01"]
                rows.append({
                    "source": "tq_1m",
                    "trade_date": day,
                    "code": str(code)[:6],
                    "period": "1m",
                    "missing": merged,
                    "expected_total": 240,
                    "total": max(240 - len(merged), 0),
                    "morning": {"count": max(120 - len(morning_missing), 0)},
                    "afternoon": {"count": max(120 - len(afternoon_missing), 0)},
                    "known_lunch_mapping": False,
                    "affects_judgment": True,
                    "explainable": [],
                    "unexplained": merged,
                    "unexpected": [],
                    "total_ok": not merged,
                    "source_label": "TQ/7709 下载 1m（回测取数同源）",
                })
            store.upsert_label_gaps(rows)
        except Exception:  # noqa: BLE001 — 台账是观测，失败只告警
            logger.warning("缺根台账写入失败", exc_info=True)

    def _on_snapshot_frozen(self, payload: dict) -> None:
        """快照源冻结审计（SnapshotBarSynthesizer.on_frozen）：冻结根必须可见。

        实测 2026-11-25 002745：快照价/量冻结 7 分钟，库内同期正常成交。冻结根
        已由合成器丢弃、不推进新鲜度，这里只留痕（WARNING + risk 事件），让
        「今日判定次数 < 回测根数」有据可查（事件带逐根标签）。
        """
        try:
            code = str(payload.get("code") or "")
            bars = int(payload.get("bars") or 0)
            window = payload.get("window") or ["", ""]
            message = (
                "快照源冻结：%s 丢弃 %d 根（%s–%s），该时段无判定"
                % (code, bars, window[0], window[1]))
            logger.warning("%s", message)
            self._emit("risk", {
                "rule": "snapshot_frozen",
                "session_id": self.session_id,
                "engine": self._engine_key,
                "message": message,
                "code": code,
                "bars": bars,
                "window": window,
                "labels": payload.get("labels") or [],
                "freeze_min_bars": payload.get("freeze_min_bars"),
                "at": now_shanghai().strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception:  # noqa: BLE001 — 审计投递失败不影响行情主链路
            logger.warning("快照冻结事件投递失败", exc_info=True)

    def _on_bar(self, bar: BarEvent) -> None:
        """BarPoller 回调（1m 节拍）：① 驱动 1m 策略；② 按 bar stime 边界分发长周期。

        边界判定只读 1m bar stime（periods_on_boundary），不引入本机时钟；
        5m/15m/30m/1h 策略在边界时点才被驱动（C6(A)），1m 节拍不再每 bar 算长周期。
        C4(#28)：df_cache/raw_cache 建在此（跨组合共享）——同 (code,period) 只 query_quote
        一次、同 (code,period,formula) 只算一次（TQ 计算最贵）；同组 (formula,period) 的
        多 code 再合并成一次 compute_injected_batch（N set + 1 process，治 1m 全池节拍）。
        BarPoller 透传的本轮 bars（bar.bars_by_code）直接给 _handle_bar 注入复用——
        1m 判完成与算公式共用一次拉取，消除双拉（BarPoller 已拉 count=10，注入不再增量重拉）。
        """
        df_cache: Dict = {}
        raw_cache: Dict = {}
        bars_by_code = getattr(bar, "bars_by_code", None) or None
        is_baseline = bool(getattr(bar, "baseline", False))
        # P2-2：baseline 只拦「种子 bar 来自更早交易日」（离线残留 / iquant 首窗口
        # 只到上一交易日）。快照通道盘中启动时当日首根完成 bar（09:31）会被
        # BarPoller 当成基线 → 旧实现只放行 deferred、不跑公式与风控，等于每天
        # 稳定丢首分钟信号与止损。种子日 == 当日 → 按普通 bar 正常派发。
        if is_baseline and not self._is_stale_baseline(bar):
            bar = replace(bar, baseline=False)
            is_baseline = False
        handler = (
            self._handle_alert_bar
            if self.execution_mode == "alert" else self._handle_bar
        )
        # A1：当日首 bar 做一次资金池分配/再平衡（off 时直接返回，零开销）
        self._maybe_apply_capital_pool(bar.bar_time)
        for portfolio in self._prioritized_portfolios():
            # 基线 bar 只用于放行 deferred（alert 模式无交易、无 deferred）→ 跳过
            if is_baseline and self.execution_mode == "alert":
                continue
            try:
                handler(
                    portfolio, bar, bars_by_code=bars_by_code,
                    df_cache=df_cache, raw_cache=raw_cache,
                )
            except BridgeUnavailableError as e:
                # 下单时桥离线：标记并中断本 bar（循环下一轮心跳会暂停）。
                # P2-6：走 _mark_bridge_offline 记录离线起点——下单路径发觉的断线
                # 未必伴随心跳失败（心跳在前、/order 在后），不记起点就丢缺口审计。
                self._mark_bridge_offline(now_shanghai())
                logger.warning("bridge unavailable on bar %s: %s", bar.bar_time, e)
                return
            except Exception:  # noqa: BLE001
                logger.exception(
                    "handle_bar error (portfolio %s, bar %s)",
                    portfolio.portfolio_id, bar.bar_time,
                )
        # C6(A)：1m bar 边界 → 分发 5m/15m/30m/1h（可累积）。
        # 基线 bar 不分发（窗口里可能是历史 bar，分发=用旧 bar 重放长周期策略）。
        if is_baseline:
            return
        # 先补偿此前被新鲜度闸拦下的边界（拿到当日 bar 才派发；超窗放弃）。
        try:
            self._retry_pending_boundaries(bar.bar_time)
        except BridgeUnavailableError as e:
            self._mark_bridge_offline(now_shanghai())  # P2-6：记录缺口起点
            logger.warning("bridge unavailable on pending boundary %s: %s", bar.bar_time, e)
            return
        if bar.bar_time not in self._dispatched_boundaries:
            dispatched_any = False
            stale_periods: Set[str] = set()
            for period in periods_on_boundary(bar.bar_time):
                try:
                    status = self._dispatch_period_bar(period, bar.bar_time)
                except BridgeUnavailableError as e:
                    self._mark_bridge_offline(now_shanghai())  # P2-6：记录缺口起点
                    logger.warning(
                        "bridge unavailable on %s boundary %s: %s", period, bar.bar_time, e
                    )
                    return
                except Exception:  # noqa: BLE001
                    logger.exception("dispatch %s boundary %s error", period, bar.bar_time)
                    continue
                if status == "dispatched":
                    dispatched_any = True
                elif status in ("stale", "empty"):
                    # stale：最新完成 bar 非当日（gate=period_bar_freshness）；
                    # empty：全部 code 都取不到可用 bar（TQ 偶发空返回/预热未就绪）。
                    # P1#6（2026-11-16）：empty 与 stale 同等挂待补偿——旧实现只对
                    # stale 补偿，偶发空返回会让该 5m/15m/30m/1h 边界当日永久丢失。
                    # 补偿沿用既有上限：15 分钟或跨日放弃（_retry_pending_boundaries）。
                    stale_periods.add(period)
            # 只在成功派发后登记 boundary；整批被新鲜度闸拦下 → 挂待补偿，
            # 后续 1m bar 重试（不永久吞掉该 boundary，也绝不用旧 bar 触发）。
            if dispatched_any:
                self._dispatched_boundaries.add(bar.bar_time)
            if stale_periods:
                self._pending_boundaries.setdefault(bar.bar_time, set()).update(stale_periods)

    def _is_stale_baseline(self, bar: BarEvent) -> bool:
        """P2-2：baseline bar 是否「种子日早于当日」（只有这种才应跳过）。

        BarPoller 首次初始化 / 恢复时把窗口里最新一根标 baseline=True，本意是防
        「拿昨日旧 bar 重放信号」。但快照通道盘中启动时最新一根就是当日 09:31
        —— 那是当天真实的完成 bar，跳过它等于每天稳定丢一次首分钟公式信号与
        止损。故：种子日早于今天 → 仍是基线；当天 → 正常派发。
        """
        try:
            return bar.bar_time.date() < now_shanghai().date()
        except Exception:  # noqa: BLE001 — 时间异常时保守按基线处理（宁缺信号不重放旧 bar）
            return True

    # 非日内周期：bar_time 按约定是当日 00:00，只判交易日，不卡 09:30–15:00 时段。
    _DAILY_PERIODS = ("1d", "1w", "1mon")

    def _trading_allowed_for(self, bt: datetime, period: str) -> bool:
        """bar_time 是否允许下新单。日内周期判交易日+交易时段；日线及以上只判交易日。"""
        if period in self._DAILY_PERIODS:
            return self._calendar.is_trading_day(bt.date())
        return self._calendar.is_trading_allowed(bt)

    def _next_trading_day(self, d: date) -> date:
        """d 之后的下一个交易日（跨周末/节假日；日历退化时按工作日兜底）。"""
        cur = d + timedelta(days=1)
        for _ in range(31):
            if self._calendar.is_trading_day(cur):
                return cur
            cur += timedelta(days=1)
        return cur

    def _prev_trading_day(self, d: date) -> date:
        """d 之前的上一个交易日（跨周末/节假日；日历退化时按工作日兜底）。"""
        cur = d - timedelta(days=1)
        for _ in range(31):
            if self._calendar.is_trading_day(cur):
                return cur
            cur -= timedelta(days=1)
        return cur

    def _maybe_update_regime(self, portfolio: Portfolio, bar_date: date) -> None:
        """B5：每日首 bar 更新组合市场状态（纯因果——只吸收 ≤当日的基准收盘）。

        跳过条件：provider 未注入 / 组合无启用 regime 的策略（结果缓存于 ctx）/
        当日已更新 / 无 benchmark_code。provider 异常时告警并沿用旧标签（不中断 bar）。
        """
        if self._regime_provider is None:
            return
        if self._regime_updated.get(portfolio.portfolio_id) == bar_date:
            return
        enabled = getattr(portfolio, "_regime_any_enabled", None)
        if enabled is None:
            enabled = any(c.regime_filter_enabled for c in portfolio.strategies)
            portfolio._regime_any_enabled = enabled
        if not enabled:
            return
        code = self._benchmark_codes.get(portfolio.portfolio_id)
        if not code:
            return
        try:
            series = self._regime_provider(code, bar_date)  # {date: Decimal} 全量历史
            tracker = CausalRegimeTracker()
            tracker.feed_history(series)
            portfolio.current_regime = tracker.label
            self._regime_updated[portfolio.portfolio_id] = bar_date
        except Exception:
            logger.warning(
                "portfolio %s regime 更新失败（%s），沿用旧标签",
                portfolio.portfolio_id, code, exc_info=True,
            )

    # ---------------- 公司行为（J1/J2，默认关） ----------------

    def _ca_prev_trading_day(self, day: date) -> date:
        """上一个交易日（最多回退 10 个自然日）：用于「事件顺延到下一交易日」。"""
        cur = day - timedelta(days=1)
        for _ in range(10):
            if self._calendar.is_trading_day(cur):
                return cur
            cur -= timedelta(days=1)
        return day - timedelta(days=1)

    def _ca_applied_keys(self, db: Session, pid: int) -> set:
        rows = (db.query(LiveCorporateAction.code, LiveCorporateAction.event_type,
                         LiveCorporateAction.ex_date)
                .filter(LiveCorporateAction.live_session_id == self.session_id,
                        LiveCorporateAction.portfolio_strategy_id == pid)
                .all())
        return {(r[0], r[1], r[2]) for r in rows}

    def _maybe_apply_corporate_actions(self, now: datetime) -> None:
        """公司行为：每组合每交易日一次（分红入账 / 送转事件 / 退市停牌处置）。

        **默认关闭**：未配置任何组合时第一行即返回，不读库、不改账、不发事件。
        落账分工（与方案 §2.4 一致）：
        - 送转：**不手工改虚拟持仓**，柜台镜面 ``Position.mirror_bridge`` 已按真实
          数量覆盖（``_is_share_count_change`` 识别"数量增但总成本未增"），只记事件；
        - 现金分红：内核 ``add_cash`` 落虚拟现金 + 写 ``live_corporate_actions``
          台账（``recover`` 重放依据；**不走 live_cash_flows**，否则被当外部入金）；
        - 再投资：M1 审批队列上线前只记事件 + 告警，不下单（真下单属半自动范畴）；
        - 退市 / 长期停牌处置：按最后已知价生成 SELL 走 ``_submit_one_order``
          同一闸门链（默认关，``delist_force_close_enabled=0`` 时只记 notice）。
        """
        if not self._corporate_action_specs:
            return
        if self._corporate_timeline_provider is None:
            return
        factory = self._db_session_factory
        if factory is None:
            return
        day = now.date() if isinstance(now, datetime) else now
        if not self._calendar.is_trading_day(day):
            return
        after = self._ca_prev_trading_day(day)
        for portfolio in self.portfolios:
            pid = portfolio.portfolio_id
            spec = self._corporate_action_specs.get(pid)
            if not spec:
                continue
            if self._ca_applied.get(pid) == day:
                continue
            try:
                timeline = self._corporate_timeline_provider(pid)
            except Exception:  # noqa: BLE001 — 取事件失败不得影响交易主链路
                logger.warning("组合 %s 公司行为事件读取失败，本轮跳过", pid,
                               exc_info=True)
                self._ca_applied[pid] = day
                continue
            if timeline is None or timeline.is_empty():
                self._ca_applied[pid] = day
                continue
            db = factory()
            try:
                applied = self._ca_applied_keys(db, pid)
                filtered = CorporateActionTimeline([
                    ev for ev in timeline.events_up_to(day, after=after)
                    if (ev.code, ev.event_type, ev.ex_date) not in applied])
                actions = apply_corporate_day(
                    portfolio, filtered, day, None, mode="live",
                    reinvest_enabled=bool(spec.get("dividend_reinvest_enabled")),
                    price_resolver=lambda code: self._ca_live_price(portfolio, code),
                    dispose_days=int(spec.get("suspension_dispose_days") or 0),
                    delist_force_close=bool(spec.get("delist_force_close_enabled")),
                    apply_split=False,
                    last_action_date=after,
                )
                self._record_ca_ledger(db, portfolio, filtered, actions)
                self._dispatch_ca_actions(db, portfolio, actions, now)
                db.commit()
                self._ca_applied[pid] = day
            except Exception:  # noqa: BLE001 — 公司行为失败不影响交易主链路
                db.rollback()
                logger.exception("组合 %s 公司行为应用失败", pid)
            finally:
                db.close()

    def _maybe_load_ex_dividend_day(self, now: datetime) -> None:
        """加载当日除权除息清单（DB 读取，零 TDX 调用）：只拦 OPEN/ADD。

        数据源是 F 组 ``corporate_action_sync`` 回填的 ``corporate_actions`` 表
        （与回测 exact 档同一张表、同一套 ex_date）。读不到 / 表为空 →
        ``ex_dividend_data_ok=False``，Portfolio 闸 **fail-open 放行**，并每日最多
        记一条 ``ex_dividend_data_unavailable``，保证不误拦、也不静默。
        """
        factory = self._db_session_factory
        if factory is None:
            return
        day = now.date() if isinstance(now, datetime) else now
        if day in self._ex_div_loaded:
            return
        self._ex_div_loaded.add(day)
        info = {"ok": False, "codes": {}}
        db = factory()
        try:
            from core.services.corporate_action_sync import load_ex_date_codes
            info = load_ex_date_codes(db, day)
        except Exception:  # noqa: BLE001 — 除权闸数据失败不得阻断交易主链路
            logger.warning("当日除权清单加载失败（fail-open）", exc_info=True)
        finally:
            db.close()
        codes = frozenset(info.get("codes") or {})
        for portfolio in self.portfolios:
            portfolio.ex_dividend_codes = codes
            portfolio.ex_dividend_data_ok = bool(info.get("ok"))
        if codes:
            logger.info("当日除权除息代码 %s：%s", day, sorted(codes))

    def _ca_live_price(self, portfolio: Portfolio, code: str) -> Optional[Decimal]:
        for ctx in portfolio.strategies:
            pos = ctx.positions.get(code)
            if pos is not None:
                return portfolio._resolve_price(code, pos)
        return None

    def _record_ca_ledger(self, db: Session, portfolio: Portfolio,
                          timeline: CorporateActionTimeline, actions) -> None:
        """把已生效的分红/送转写入台账（幂等键冲突即跳过）。"""
        by_code: Dict[str, list] = {}
        for ev in timeline._events:
            by_code.setdefault(ev.code, []).append(ev)
        for act in actions:
            if act.kind == "dividend_cash":
                ev = self._ca_match_event(by_code, act)
                if ev is None:
                    continue
                self._ca_insert_ledger(
                    db, portfolio, ev, amount=act.cash, qty_delta=0,
                    note="分红入账（%s）" % act.reason)
            elif act.kind == KIND_SPLIT:
                ev = self._ca_match_event(by_code, act)
                if ev is None or not act.qty:
                    continue
                self._ca_insert_ledger(
                    db, portfolio, ev, amount=Decimal("0"), qty_delta=act.qty,
                    note="送转（柜台镜面吸收股数）")

    @staticmethod
    def _ca_match_event(by_code: Dict[str, list], act):
        for ev in by_code.get(act.code, ()):
            if act.kind == "dividend_cash" and ev.event_type == "dividend":
                return ev
            if act.kind == KIND_SPLIT and ev.event_type == "split":
                return ev
        return None

    def _ca_insert_ledger(self, db: Session, portfolio: Portfolio, ev,
                          *, amount: Decimal, qty_delta: int, note: str) -> None:
        stmt = sqlite_insert(LiveCorporateAction).values(
            live_session_id=self.session_id,
            portfolio_strategy_id=portfolio.portfolio_id,
            code=ev.code, event_type=ev.event_type, ex_date=ev.ex_date,
            applied_date=now_shanghai().date(),
            amount=amount, qty_delta=qty_delta, note=note[:200],
        ).on_conflict_do_nothing(
            index_elements=["live_session_id", "portfolio_strategy_id", "code",
                            "event_type", "ex_date"])
        db.execute(stmt)

    def _record_heuristic_share_change(
        self, db: Session, portfolio, code: str, qty_delta: int,
    ) -> None:
        """C5：启发式识别到的送转/拆股落公司行为台账（只记事件，不改账）。

        与手工台账同表同口径：`event_type=split`、`ex_date=applied_date=今天`、
        `qty_delta` = 柜台增量、`amount=0`。幂等键
        `(session, 组合, code, split, 今天)` 决定同一天重复镜面只记一次。
        """
        if db is None or qty_delta <= 0:
            return
        try:
            today = now_shanghai().date()
            stmt = sqlite_insert(LiveCorporateAction).values(
                live_session_id=self.session_id,
                portfolio_strategy_id=portfolio.portfolio_id,
                code=code, event_type="split",
                ex_date=today, applied_date=today,
                amount=Decimal("0"), qty_delta=int(qty_delta),
                note="启发式：柜台数量增且合并均价摊薄、总成本未增（送转/拆股）",
            ).on_conflict_do_nothing(
                index_elements=["live_session_id", "portfolio_strategy_id",
                                "code", "event_type", "ex_date"])
            # 用保存点隔离：镜像主链路在同一事务里还要写持仓/快照，不能在此
            # 提前 commit（也不允许一条台账失败回滚整轮镜面）。真正提交由
            # `_apply_bridge_account_snapshot` 末尾统一完成。
            with db.begin_nested():
                db.execute(stmt)
        except Exception:  # noqa: BLE001 — 观测台账失败不影响镜像主链路
            logger.warning(
                "heuristic share-change ledger write failed (session %s, %s)",
                self.session_id, code, exc_info=True)

    def _dispatch_ca_actions(self, db: Session, portfolio: Portfolio,
                             actions, now: datetime) -> None:
        """把内核意图落成实盘副作用（事件 / 告警 / 强平委托）。"""
        for act in actions:
            if act.kind == KIND_DELIST_CLOSE:
                self._submit_ca_force_close(db, portfolio, act, now)
            elif act.kind == KIND_REINVEST:
                self._emit_risk_safe({
                    "gate": "corporate_action", "rule": "dividend_reinvest",
                    "level": "warn", "portfolio_id": portfolio.portfolio_id,
                    "stock_code": act.code,
                    "message": "分红再投资建议 %.2f 元：审批队列上线前不下单，请人工决定"
                               % float(act.cash),
                }, persist=True)
            elif act.kind == KIND_SKIP_CASH:
                self._emit_risk_safe({
                    "gate": "corporate_action", "rule": "skip_cash",
                    "level": "warn", "portfolio_id": portfolio.portfolio_id,
                    "stock_code": act.code,
                    "message": "现金分红未生效：%s" % act.reason,
                }, persist=True)
            elif act.kind == KIND_SPLIT:
                self._emit_risk_safe({
                    "gate": "corporate_action", "rule": "split",
                    "level": "info", "portfolio_id": portfolio.portfolio_id,
                    "stock_code": act.code,
                    "message": "送转事件已登记（股数以柜台镜面为准）：%s" % act.reason,
                }, persist=True)
            elif act.kind == "notice":
                self._emit_risk_safe({
                    "gate": "corporate_action", "rule": "notice",
                    "level": "info", "portfolio_id": portfolio.portfolio_id,
                    "stock_code": act.code, "message": act.reason,
                }, persist=True)
            elif act.kind == "suspend_block":
                self._emit_risk_safe({
                    "gate": "corporate_action", "rule": "suspend",
                    "level": "warn", "portfolio_id": portfolio.portfolio_id,
                    "stock_code": act.code,
                    "message": "停牌期间禁止开仓/加仓（%s）" % act.reason,
                }, persist=True)

    def _submit_ca_force_close(self, db: Session, portfolio: Portfolio, act,
                               now: datetime) -> None:
        """退市/长期停牌强平：生成 SELL 走统一提交闸门（默认关闭）。"""
        ctx = portfolio.find_strategy(act.strategy_id)
        if ctx is None:
            return
        pos = ctx.positions.get(act.code)
        if pos is None or pos.quantity <= 0:
            return
        qty = min(int(act.qty or 0), pos.quantity)
        if qty <= 0:
            return
        order = OrderEvent(
            strategy_id=act.strategy_id, portfolio_id=portfolio.portfolio_id,
            stock_code=act.code, trade_type=TradeType.SELL,
            signal_type=SignalType.CLOSE, quantity=qty,
            price=act.price, bar_time=now, signal_name="corporate_action",
            period="1d",
        )
        try:
            self._submit_one_order(db, portfolio, order, "1d", emit_signal=False)
        except Exception:  # noqa: BLE001 — 强平失败不得中断其它组合
            logger.exception("组合 %s 退市/停牌强平提交失败（%s）",
                             portfolio.portfolio_id, act.code)

    def _gate_recheck_blocked(self, portfolio: Portfolio, order: OrderEvent,
                              when: datetime) -> Optional[str]:
        """E1：执行前重判门控（默认关）。

        仅在该会话开启 ``gate_recheck_on_execute`` 时生效；只拦 BUY（门控只
        作用于 OPEN/ADD，卖出/风控不受影响）。返回拦截原因文本，None=放行。
        判定异常一律放行（fail-open，绝不因门控观测问题卡单）。
        """
        if not self._gate_recheck_on_execute:
            return None
        if order.trade_type != TradeType.BUY:
            return None
        tracker = getattr(portfolio, "current_market_gate", None)
        if tracker is None:
            return None
        try:
            blocked = bool(tracker.blocks(when.date()))
        except Exception:  # noqa: BLE001
            logger.warning(
                "执行前门控重判异常，本次放行（fail-open）", exc_info=True)
            return None
        if not blocked:
            return None
        try:
            state = int(tracker.state_for(when.date()))
            strength = int(tracker.strength_for(when.date()))
        except Exception:  # noqa: BLE001
            state, strength = -1, 0
        return ("执行前重判门控：执行日 %s 基准为空头（state=%s，强度 %s），"
                "拦下信号日已决策的顺延单" % (when.date().isoformat(),
                                              state, strength))

    def _gate_recheck_cancel(self, portfolio: Portfolio, order: OrderEvent,
                             when: datetime, reason: str) -> None:
        """E1：重判拦下 → 决策事件 + risk 事件 +（若有行）DB 行置 canceled。"""
        self._rec_live("market_gate_recheck", "block", portfolio, order,
                       message=reason, bar_time=when)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "rule": "gate_recheck_blocked",
            "portfolio_id": portfolio.portfolio_id,
            "strategy_id": order.strategy_id,
            "stock_code": order.stock_code,
            "trade_type": order.trade_type.value,
            "quantity": int(order.quantity),
            "price": float(order.price) if order.price is not None else None,
            "signal_bar_date": str(order.signal_bar_date),
            "exec_date": when.date().isoformat(),
            "message": reason,
        })
        row_id = getattr(order, "_deferred_row_id", None)
        if not row_id or self._db_session_factory is None:
            return
        db = self._db_session_factory()
        try:
            row = db.query(LiveOrder).filter(LiveOrder.id == row_id).first()
            if row is not None:
                marker = "gate_recheck:%s" % reason
                row.status = "canceled"
                row.error_message = (
                    ((row.error_message + "; ") if row.error_message else "")
                    + marker)
                db.commit()
        except Exception:  # noqa: BLE001 — 观测/落库失败不影响交易主链路
            db.rollback()
            logger.warning("重判门控拦单落库失败（session %s）",
                           self.session_id, exc_info=True)
        finally:
            db.close()

    def _maybe_update_gate(self, portfolio: Portfolio, bar_date: date) -> None:
        """市场多空门控：每日首根非 baseline bar 更新组合门控状态。

        跳过条件：provider 未注入 / 组合不在启用白名单 / 当日已更新。
        provider 异常或返回 None 时保留旧状态（fail-open：绝不因取数失败变成
        "永不开仓"）。门控只拦 OPEN/ADD，持仓不强平。
        """
        if self._gate_provider is None:
            return
        pid = portfolio.portfolio_id
        if pid not in self._gate_portfolio_ids:
            return
        if self._gate_updated.get(pid) == bar_date:
            return
        try:
            tracker = self._gate_provider(pid, bar_date)
            if tracker is not None:
                portfolio.current_market_gate = tracker
            self._gate_updated[pid] = bar_date
            self._persist_gate_snapshot(
                pid, bar_date, tracker or portfolio.current_market_gate)
        except Exception as exc:
            logger.warning(
                "portfolio %s 市场门控更新失败，沿用旧状态（fail-open）",
                pid, exc_info=True,
            )
            self._note_gate_update_failure(pid, bar_date, exc)

    @staticmethod
    def _classify_gate_failure(exc: Exception) -> Tuple[str, str]:
        """门控失败原因分类：闸拒绝 / 通道超时 / 无数据 / 其他。

        区分原因是为了「对外文案随之区分」：闸拒绝要说明是保护窗，不是数据缺失。
        """
        from core.engine.market_gate import MarketGateUnavailableError
        from core.tq.gate import TDXLockTimeout, TdxTaskBlocked

        if isinstance(exc, TdxTaskBlocked):
            window = f"（保护窗 {exc.window}）" if exc.window else ""
            return "gate_blocked", f"TQ 通道闸拒绝{window}"
        if isinstance(exc, TDXLockTimeout):
            return "timeout", "TQ 通道等待超时"
        if isinstance(exc, MarketGateUnavailableError):
            return "no_data", f"门控取数无数据：{exc}"
        return "error", f"{type(exc).__name__}: {exc}"

    def _note_gate_update_failure(self, pid: int, bar_date: date,
                                  exc: Exception) -> None:
        """门控更新失败显式化：risk 事件 + 决策事件落库（每日每组合一条）。

        fail-open 不变：旧门控状态继续生效、不拦开仓，只是让失败可见，
        不再被 `except Exception` 静默吞掉。
        """
        if self._gate_failure_noted.get(pid) == bar_date:
            return
        self._gate_failure_noted[pid] = bar_date
        reason, detail = self._classify_gate_failure(exc)
        msg = (f"市场门控更新失败（{reason}）：{detail}；"
               f"沿用旧门控状态（fail-open，不拦开仓）")
        self._emit("risk", {
            "gate": "market_gate_update",
            "action": "fail",
            "reason": reason,
            "portfolio_id": pid,
            "bar_date": bar_date.isoformat(),
            "message": msg,
        })
        try:
            db = self._db_session_factory()
            if db is None:
                return
            try:
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    portfolio_id=pid,
                    layer="risk",
                    gate="market_gate_update",
                    action="fail",
                    bar_time=datetime(bar_date.year, bar_date.month,
                                      bar_date.day, 15, 0),
                    param_name=reason,
                    message=msg[:200],
                ))
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
        except Exception:
            logger.warning("门控失败事件落库失败（portfolio %s）", pid,
                           exc_info=True)

    def _maybe_update_industry_gate(self, portfolio: Portfolio,
                                    bar_date: date) -> None:
        """行业层决策数据：每日首根 bar 更新（默认关闭）。

        跳过条件：provider 未注入 / 组合不在白名单 / 当日已更新。provider 异常或
        返回 None 时保留旧状态（fail-open），与市场门控一致。
        """
        provider = self._industry_gate_provider
        if provider is None:
            return
        pid = portfolio.portfolio_id
        if pid not in self._industry_gate_portfolio_ids:
            return
        if self._industry_gate_updated.get(pid) == bar_date:
            return
        try:
            tracker = provider(pid, bar_date)
            if tracker is not None:
                portfolio.current_industry_gate = tracker
            self._industry_gate_updated[pid] = bar_date
        except Exception:
            logger.warning(
                "portfolio %s 行业层决策数据更新失败，沿用旧状态（fail-open）",
                pid, exc_info=True,
            )

    def _persist_gate_snapshot(self, pid: int, bar_date: date,
                               tracker) -> None:
        """E2：每日每组合落一条门控快照（同键覆盖），失败只告警。

        快照只记录当日生效方向/强度/基准与状态数据截至日，不参与交易判定。
        """
        if tracker is None or self._db_session_factory is None:
            return
        try:
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert
            from core.models.live_gate_snapshot import LiveGateSnapshot

            state = int(tracker.state_for(bar_date))
            strength = int(tracker.strength_for(bar_date))
            span = tracker.span()
            as_of = span[1] if span else None
            spec = self._gate_specs.get(pid) or {}
            from core.engine.market_gate import parse_gate_indices
            _codes = parse_gate_indices(spec.get("market_gate_indices"))
            benchmark = (",".join(_codes) if _codes
                         else spec.get("benchmark_index"))
            engine_name = spec.get("market_gate_engine") or "python"
            db = self._db_session_factory()
            try:
                stmt = sqlite_insert(LiveGateSnapshot).values(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=pid, snap_date=bar_date,
                    benchmark_index=benchmark, gate_engine=engine_name,
                    direction=state, strength=strength, as_of=as_of)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["live_session_id",
                                    "portfolio_strategy_id", "snap_date"],
                    set_={"benchmark_index": benchmark,
                          "gate_engine": engine_name,
                          "direction": state, "strength": strength,
                          "as_of": as_of})
                db.execute(stmt)
                db.commit()
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 观测落库失败不影响交易主链路
            logger.warning("门控快照落库失败（session %s, portfolio %s）",
                           self.session_id, pid, exc_info=True)

    def _maybe_retry_blocked_signals(self, now: Optional[datetime] = None) -> None:
        """补推「保护窗暂缓」的信号（TQ 收盘保护窗 14:55–15:10 被拒的那批）。

        背景：15:05 的日线信号轮次落在保护窗内，取数已按 P0 放行，但 send_warn
        是 P1 → 被闸拒绝。旧实现把它写成 ``status=failed``（页面「发送失败」），
        15:10 后也不再有轮次去补 → 信号永久丢失。现在改为 ``blocked_window``
        暂缓态，窗口一过由本 tick 自动补推；进程重启同样有效（DB 行是权威足迹）。
        """
        monitor = self._signal_monitor
        if monitor is None or not hasattr(monitor, "retry_blocked"):
            return
        if not getattr(monitor, "blocked_pending", False) and self._blocked_signals_scanned:
            return
        now = now or now_shanghai()
        try:
            from core.tq.gate import evaluate_policy
            policy = evaluate_policy(now)
        except Exception:  # noqa: BLE001 — 闸状态不可读：下轮再试，不误推
            return
        if policy.get("protected"):
            # 保护窗内不尝试：每轮都被拒一次只会刷日志，窗口结束后再推
            return
        self._blocked_signals_scanned = True
        try:
            stats = monitor.retry_blocked()
        except Exception:  # noqa: BLE001 — 补推失败不影响交易主链路
            logger.exception("保护窗暂缓信号补推失败（session %s）",
                             self.session_id)
            return
        if stats.get("sent"):
            logger.info("保护窗暂缓信号已补推 %d 条（session %s）",
                        stats["sent"], self.session_id)
            self._emit("notice", {
                "session_id": self.session_id,
                "message": "保护窗暂缓信号已补推 %d 条（TQ 收盘保护窗 15:10 结束）"
                           % stats["sent"],
            })
        # 待补推状态以本次返回值回写（仍被闸拒 → True，下轮再试）
        monitor.blocked_pending = bool(stats.get("pending"))

    def _tick_alert(self, now: Optional[datetime] = None) -> None:
        """alert 单轮：TQ 心跳 → 拉行情 → 调度信号；不碰委托/成交/持仓。"""
        was_online = self._bridge_online
        if not self._dispatcher.heartbeat():
            self._mark_bridge_offline(now_shanghai())
            return
        self._mark_bridge_online(now_shanghai())
        if not was_online:
            # 离线恢复：丢弃离线期间积压的 bar/预热缓存，避免恢复首轮补发陈旧预警。
            if hasattr(self._bar_poller, "reset_baseline"):
                self._bar_poller.reset_baseline()
            if self._snapshot_synth is not None:
                self._snapshot_synth.reset()
            self._preheat_cache.clear()
        now = now or now_shanghai()
        # 行情轮询窗口（同 _tick_main）：收盘后/非交易日不拉行情；信号调度照常
        # （调度是本地时点判断，不依赖行情，收盘后仍可能触发提醒执行）。
        if self._quote_poll_active(now):
            if self._quote_poll_paused:
                self._quote_poll_paused = False
                self._leave_quote_poll_pause(now)
            self._bar_poller.poll()
        elif not self._quote_poll_paused:
            self._quote_poll_paused = True
            self._enter_quote_poll_pause(now)
        if self._signal_scheduler is not None:
            for batch in self._signal_scheduler.due(now):
                self._signal_scheduler.execute(batch)

    def _handle_alert_bar(
        self,
        portfolio,
        bar,
        bars_by_code=None,
        df_cache=None,
        raw_cache=None,
    ) -> None:
        """alert 模式：只算公式 + 监控信号，不下单、不跑风控。"""
        self.market_data.fill_signal_cache(
            portfolio,
            bar,
            bars_by_code=bars_by_code,
            df_cache=df_cache,
            raw_cache=raw_cache,
        )
        if self._signal_monitor is not None:
            self._signal_monitor.evaluate(
                portfolio,
                bar,
                self.market_data.signal_cache,
                strategies=portfolio.strategies,
                frequency=bar.period or "1m",
            )

    # ------------------------------------------------------------------
    # B（2026-12-25）：T+1 待平仓状态机（默认关，portfolio.pending_risk_close_enabled）
    # ------------------------------------------------------------------

    def _pending_risk_close_orders(self, portfolio, bar, existing_orders=None):
        """到期「待平仓」项 → 无条件卖单（不重新评估阈值；开关关 → 空列表）。

        语义与回测 ``BacktestEngine._inject_pending_risk_closes`` 同口径：触发日
        早于本 bar 日期的待平仓项在本 bar 直接生成 SELL；同 (策略, 代码) 已有卖单
        （本批新单）则让位；无持仓/持仓归零 → 清状态。
        """
        if not getattr(portfolio, "pending_risk_close_enabled", False):
            return []
        bar_time = getattr(bar, "bar_time", None) or now_shanghai()
        day = getattr(bar_time, "date", lambda: bar_time)()
        due = portfolio.pending_risk_closes_due(day)
        if not due:
            return []
        occupied = {
            (o.strategy_id, o.stock_code) for o in (existing_orders or [])
            if o.trade_type == TradeType.SELL}
        out = []
        for item in due:
            sid = int(item["strategy_id"])
            code = item["stock_code"]
            ctx = portfolio.find_strategy(sid)
            pos = ctx.positions.get(code) if ctx is not None else None
            if ctx is None or pos is None or int(getattr(pos, "quantity", 0) or 0) <= 0:
                portfolio.clear_pending_risk_close(sid, code, reason="无持仓")
                continue
            if (sid, code) in occupied:
                continue
            ohlcv = (getattr(bar, "stocks", None) or {}).get(code) or {}
            price = ohlcv.get("close") or item.get("trigger_price")
            if price is None or Decimal(str(price)) <= 0:
                continue          # 本 bar 无价（停牌）→ 保留状态，下一根再试
            order = OrderEvent(
                strategy_id=sid,
                portfolio_id=portfolio.portfolio_id,
                stock_code=code,
                trade_type=TradeType.SELL,
                signal_type=(item.get("signal_type") or SignalType.STOP_LOSS),
                quantity=int(item.get("target_qty") or 0),
                price=Decimal(str(price)),
                bar_time=bar_time,
                signal_name="pending_risk_close",
                period=getattr(bar, "period", None),
            )
            order._pending_risk_close = True
            out.append(order)
            occupied.add((sid, code))
            self._rec_live(
                "pending_risk_close", "allow", portfolio, order,
                message=("待平仓执行：%s 于 %s 风控触发（%s）但 T+1 可卖不足，"
                         "本 bar 无条件卖出 %d 股（不重新评估阈值）"
                         % (code, item.get("trigger_time"), item.get("reason") or "-",
                            order.quantity)),
            )
        return out

    def _record_pending_risk_close_block(self, db, portfolio, order, position):
        """风控卖单被 T+1 可卖量整单挡下 → 记状态 + 落跨重启标记行（开关关 → 跳过）。"""
        if not getattr(portfolio, "pending_risk_close_enabled", False):
            return None
        if not _is_risk_sell_order(order):
            return None
        shortfall = self._engine.t1_sell_shortfall(order, position)
        if shortfall <= 0:
            return None
        item = portfolio.mark_pending_risk_close(
            strategy_id=order.strategy_id,
            stock_code=order.stock_code,
            trigger_time=order.bar_time,
            trigger_price=order.price,
            reason=order.signal_name,
            target_qty=shortfall,
            signal_type=order.signal_type,
        )
        if item is None:
            return None
        self._rec_live(
            "pending_risk_close", "defer", portfolio, order,
            message=("风控卖单被 T+1 可卖量挡下：%s 请求 %d 股、缺口 %d 股 → 记"
                     "「待平仓」，次一可卖时点无条件卖出（不重新评估阈值）"
                     % (order.stock_code, int(order.quantity or 0), shortfall)),
        )
        self._persist_pending_risk_close(db, portfolio, item)
        return item

    def _persist_pending_risk_close(self, db, portfolio, item) -> None:
        """把待平仓状态写成一行「终态却待处理」的 live_orders（跨重启恢复用）。

        用 ``order_type=pending_risk_close`` + ``status=canceled``（不进入任何
        deferred/submitted 状态机，绝不被当成在途单回填或重复提交）；恢复时按该
        组合扫描 error_message 里 ``state=pending`` 的行重建内存态。写失败只告警，
        不阻断交易（与风控其它观测写库同取向）。
        """
        try:
            row = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.portfolio_strategy_id == portfolio.portfolio_id,
                    LiveOrder.strategy_id == item["strategy_id"],
                    LiveOrder.stock_code == item["stock_code"],
                    LiveOrder.order_type == _PENDING_RISK_CLOSE_ORDER_TYPE,
                )
                .first()
            )
            payload = _pending_risk_close_payload(item, state="pending")
            if row is None:
                row = LiveOrder(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=portfolio.portfolio_id,
                    strategy_id=item["strategy_id"],
                    stock_code=item["stock_code"],
                    trade_type="SELL",
                    order_type=_PENDING_RISK_CLOSE_ORDER_TYPE,
                    status="canceled",
                )
                db.add(row)
            row.price = item.get("trigger_price")
            row.quantity = int(item.get("target_qty") or 0)
            row.orig_quantity = int(item.get("target_qty") or 0)
            row.signal_name = (item.get("reason") or "")[:50] or None
            row.signal_type = (
                getattr(item.get("signal_type"), "value", None)
                or item.get("signal_type"))
            row.bar_time = item.get("trigger_time")
            row.error_message = payload[:500]
            db.commit()
        except Exception:  # noqa: BLE001 — 观测写库失败不阻断下单
            db.rollback()
            logger.warning(
                "persist pending risk close failed (session %s, %s)",
                self.session_id, item.get("stock_code"), exc_info=True)

    def _settle_pending_risk_closes(self, db, portfolio, orders) -> None:
        """已提交的待平仓单 → **保留**状态（受理不清），只留痕「已受理」。

        旧实现「受理即清」：提交链一接受委托就清内存态并把标记行改成 done。若该笔
        委托随后被撤/废单而风控条件已不再成立（例如价格回升到止损线之上），这笔
        止损就永久丢失——回测侧是「成交才清」。现在与回测对齐：

        - 受理不动状态（标记行仍是 pending，跨重启可恢复）；
        - 成交按实际数量递减（``OrderMachine.apply_filled_trade`` →
          ``Portfolio.reduce_pending_risk_close``），减到 0 即清；
        - 撤单/废单同样**不清**状态：下一可卖时点由 ``_pending_risk_close_orders``
          继续按待平仓补卖（与在途卖单去重兜底，不会重复下单）。
        """
        for order in orders or []:
            if not getattr(order, "_pending_risk_close", False):
                continue
            self._rec_live(
                "pending_risk_close", "submit", portfolio, order,
                message=("待平仓卖单已受理（%d 股）：状态保留到成交或撤单收敛；"
                         "成交按量递减，撤单未成交时次一可卖时点仍按待平仓补卖"
                         % int(order.quantity or 0)),
            )
        self._sync_pending_risk_close_rows(db, portfolio)

    def _sync_pending_risk_close_rows(self, db, portfolio) -> int:
        """内存态 → 标记行对账：内存里已没有的待平仓项，标记行改 done。

        成交清（或持仓归零清）只改内存态，落库收尾在这里统一做；否则重启恢复会
        把已平的项当成仍待平仓再卖一次。``db=None``（单测/演练）直接跳过。
        """
        if db is None:
            return 0
        try:
            rows = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.portfolio_strategy_id == portfolio.portfolio_id,
                    LiveOrder.order_type == _PENDING_RISK_CLOSE_ORDER_TYPE,
                    LiveOrder.error_message.like(_PENDING_RISK_CLOSE_PREFIX + '%'),
                )
                .all()
            )
        except Exception:  # noqa: BLE001 — 未迁移/查询失败：跳过对账
            db.rollback()
            return 0
        alive = {
            (int(i["strategy_id"]), str(i["stock_code"]))
            for i in portfolio.pending_risk_close_items()
        }
        closed = 0
        for row in rows:
            if (int(row.strategy_id), str(row.stock_code)) in alive:
                continue
            if _pending_risk_close_row_state(row) != "pending":
                continue
            row.error_message = (_PENDING_RISK_CLOSE_PREFIX
                                 + json.dumps({"state": "done"},
                                              ensure_ascii=False))[:500]
            closed += 1
        if closed:
            db.commit()
        return closed

    def _restore_pending_risk_closes(self, db, ports_by_id) -> int:
        """重启恢复：按标记行重建内存待平仓状态（只填状态，不立即下单）。"""
        restored = 0
        try:
            rows = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.order_type == _PENDING_RISK_CLOSE_ORDER_TYPE,
                    LiveOrder.error_message.like(_PENDING_RISK_CLOSE_PREFIX + '%'),
                )
                .all()
            )
        except Exception:  # noqa: BLE001 — 未迁移/脏数据：跳过恢复
            db.rollback()
            return 0
        for row in rows:
            port = ports_by_id.get(row.portfolio_strategy_id)
            if port is None:
                continue
            try:
                raw = row.error_message[len(_PENDING_RISK_CLOSE_PREFIX):]
                data = json.loads(raw)
            except (TypeError, ValueError, IndexError):
                continue
            if not isinstance(data, dict) or data.get("state") != "pending":
                continue      # 已收尾（done）的行不恢复
            restored += port.restore_pending_risk_close([{
                "strategy_id": row.strategy_id,
                "stock_code": row.stock_code,
                "trigger_time": row.bar_time,
                "trigger_price": row.price,
                "reason": row.signal_name,
                "target_qty": row.quantity,
                "signal_type": (data.get("signal_type") or row.signal_type),
            }])
        if restored:
            logger.info(
                "recover: 恢复待平仓风控卖单 %d 笔 (session %s)",
                restored, self.session_id)
        return restored

    def _dedupe_inflight_sells(self, portfolio: Portfolio, orders) -> list:
        """B2（2026-11-10）：同票同向在途卖单去重（对称买入侧 inflight_opens）。

        ``_check_risks`` 每根 bar 全量重跑，上一轮的卖单还没回填（submitted/
        partial）时，同一只票会被重复生成止损/止盈/移动止损卖单——今天只靠
        T+1 可用量偶然拦住（同日第二次卖被拒），不是设计。这里在提交链之前
        按**未结单状态**（``_pending_orders`` 里的 submitted/partial SELL）判定：

        - 在途未成交数量 >= 本单目标数量 → 整单跳过，记一条
          ``gate=inflight_sell`` / ``skip`` 决策事件（同票同 bar 只记一条）；
        - 差额 > 0 → 按差额收窄本单数量继续提交（部分成交后剩余量仍会卖出），
          记 ``gate=inflight_sell`` / ``reduce``。
        同批多张同票卖单按序叠加占用，批内也不会重复。判据是「在途单」而非
        「当日卖过」——今天卖完后明天风控照常可以再卖。
        仅实盘路径（回测不走本方法），回测行为零变化。
        """
        if not orders:
            return orders
        inflight: Dict[tuple, int] = {}
        with self._book_lock:
            for lo in self._pending_orders.values():
                try:
                    if str(lo.trade_type).upper() != "SELL":
                        continue
                    if lo.portfolio_strategy_id != portfolio.portfolio_id:
                        continue
                    # 与 DB 同向门同口径（2026-11-11）：无法追溯（180s 起）或需人工
                    # 核对（grace 后）的单不再占用批内去重额度——否则止损卖单在
                    # 180s 释放后仍会被这里继续压住（最长到 600s），与统一口径矛盾。
                    err = str(getattr(lo, "error_message", "") or "")
                    if (err.startswith(_UNTRACEABLE_MARKER)
                            or err.startswith(_MANUAL_REVIEW_MARKER)):
                        continue
                    remaining = int(lo.quantity or 0) - int(lo.filled_quantity or 0)
                except DetachedInstanceError:
                    # 与 inflight_opens 同口径：属性不可读的单跳过，不打断整批
                    logger.warning(
                        "在途卖单属性不可读（detached+expired），inflight_sell 去重跳过该单")
                    continue
                if remaining <= 0:
                    continue
                key = (lo.strategy_id, lo.stock_code)
                inflight[key] = inflight.get(key, 0) + remaining
        if not inflight:
            return orders
        kept = []
        skip_recorded: set = set()
        for order in orders:
            if order.trade_type != TradeType.SELL:
                kept.append(order)
                continue
            key = (order.strategy_id, order.stock_code)
            reserved = inflight.get(key, 0)
            if reserved > 0:
                original = int(order.quantity or 0)
                remaining = original - reserved
                if remaining <= 0:
                    if key not in skip_recorded:
                        skip_recorded.add(key)
                        self._rec_live(
                            "inflight_sell", "skip", portfolio, order,
                            message="同票已有在途未结卖单 %d 股（submitted/partial），"
                                    "本次卖单跳过（防回填前重复卖出）" % reserved,
                        )
                    continue
                order.quantity = remaining
                self._rec_live(
                    "inflight_sell", "reduce", portfolio, order,
                    message="同票在途未结卖单 %d 股，本次卖单按差额收窄 %d → %d 股"
                            % (reserved, original, remaining),
                )
            kept.append(order)
            inflight[key] = reserved + int(order.quantity or 0)
        return kept

    def _note_valuation_gaps(self, portfolio: Portfolio, bar: BarEvent) -> None:
        """P1-8：零估值持仓（三级兜底全缺）→ WARNING + risk 事件，每 code 每日一次。

        ``Portfolio._holdings_value`` 已把「最后已知价/成本/前收都取不到」的代码
        收集到 ``_unpriced_codes``（这些仓按 0 计市值）。零估值不会中断交易，但
        会让组合净值偏低、回撤/日亏失真——必须让工作台能看见，不能静默。

        P1#7（2026-11-16）：去重键带 ``portfolio_id``。本方法按组合逐个调用，
        旧键只用 code → 多组合持同一只缺价票时，只有第一个组合报一次，第二个
        组合的缺价被吞（净值同样偏高失真却无任何痕迹）。
        """
        codes = portfolio.unpriced_codes()
        if not codes:
            return
        day = bar.bar_time.date()
        if self._valuation_gap_date != day:
            self._valuation_gap_date = day
            self._valuation_gap_noted = set()
        for code in sorted(codes):
            gap_key = (portfolio.portfolio_id, code)
            if gap_key in self._valuation_gap_noted:
                continue
            self._valuation_gap_noted.add(gap_key)
            logger.warning(
                "零估值持仓 code=%s（无最后已知价/成本未知/无前收，市值按 0 计），"
                "组合 %s bar=%s (session %s)",
                code, portfolio.portfolio_id, bar.bar_time, self.session_id,
            )
            self._emit_risk_safe({
                "session_id": self.session_id,
                "portfolio_id": portfolio.portfolio_id,
                "stock_code": code,
                "gate": "valuation_missing_price",
                "action": "notice",
                "rule": "price_unavailable",
                "bar_time": bar.bar_time.strftime("%Y-%m-%d %H:%M:%S"),
                "message": "持仓无可用估值价（最后已知价/成本/前收全缺），市值按 0 计；"
                           "净值与回撤可能偏低",
            }, persist=True)

    def _maybe_apply_capital_pool(self, bar_time) -> None:
        """A1：交易日首 bar 触发一次资金池分配/日再平衡（默认 off 直接返回）。"""
        if self.capital_pool_mode == "off" or not self.portfolios:
            return
        day = bar_time.date()
        if self._capital_pool_day == day:
            return
        if self._capital_pool_day is not None and not self._capital_pool_rebalance:
            return
        try:
            self._apply_capital_pool(bar_time)
        except Exception:  # noqa: BLE001 — 资金池是增强项，失败不得打断主循环
            logger.exception("capital pool allocation failed (session %s)",
                             self.session_id)

    def _apply_capital_pool(self, bar_time) -> None:
        """按模式权重把「各组合现金合计」重新分配到各组合（只挪虚拟现金）。

        分配结果天然落在当日日终快照的 ``cash`` / ``weight`` 字段（A3 日序列），
        另外逐组合写一条 ``gate=capital_pool`` 决策事件留痕（含权重与前后现金）。
        """
        ports = [p for p in self.portfolios
                 if getattr(p, "account", None) is not None]
        if not ports:
            return
        weights = compute_capital_pool_weights(ports, self.capital_pool_mode)
        total = sum(Decimal(str(p.account.cash)) for p in ports)
        plan = [(p, weight, Decimal(str(p.account.cash)))
                for p, weight in zip(ports, weights)]
        db = self._db_session_factory()
        try:
            for port, weight, before in plan:
                after = (total * Decimal(str(weight))).quantize(Decimal("0.01"))
                port.account.cash = after
                try:
                    self._recorder.record(
                        gate="capital_pool", layer="portfolio_capital",
                        action="rebalance", portfolio_id=port.portfolio_id,
                        strategy_id=None, stock_code=None, bar_time=bar_time,
                        param_name="weight", param_value=float(weight),
                        actual_value=float(after),
                        message=("资金池分配 mode=%s weight=%.4f cash %s -> %s"
                                 % (self.capital_pool_mode, weight,
                                    dec_money(before), dec_money(after))),
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("capital pool decision record failed")
            self._drain_decisions(db, None)
            db.commit()
        finally:
            db.close()
        self._capital_pool_day = bar_time.date()

    def _prioritized_portfolios(self) -> List[Portfolio]:
        """A2：按组合 priority 降序排列本 bar 的处理顺序（稳定排序，默认 0）。

        跨组合共享真实侧资金/通道时，优先级高的组合先走资金分配与下单链；
        全部为默认 0 时顺序与 ``self.portfolios`` 完全一致（行为不变）。
        """
        ports = list(self.portfolios)
        if len(ports) <= 1:
            return ports
        decorated = []
        for idx, port in enumerate(ports):
            try:
                prio = int(getattr(port, "priority", 0) or 0)
            except (TypeError, ValueError):
                prio = 0
            decorated.append((-prio, idx, port))
        decorated.sort(key=lambda x: (x[0], x[1]))
        return [item[2] for item in decorated]

    def _handle_period_alert(self, portfolio: Portfolio, bar: BarEvent) -> None:
        """dynamic 模式（1w/1mon）预警回调：只进 SignalMonitor，绝不进下单链。

        由 DailyCloser 每日 15:05 用滚动周期值触发；SignalMonitor 只落 LiveSignal
        并 send_warn，不产生委托。
        """
        if self._signal_monitor is None:
            return
        self._signal_monitor.evaluate(
            portfolio, bar, self.signal_cache,
            strategies=portfolio.strategies, frequency=bar.period,
        )

    def _handle_reversal_closes(
        self, portfolio: Portfolio, bar: BarEvent, mapping: Dict[int, Set[str]],
    ) -> None:
        """14:50 反转 close_next_open：生成次日 deferred 卖单（规范 3.6）。

        只走既有提交链（``_submit_one_order(post_close=True)`` → deferred →
        下一交易日首根 bar 放行），不新建下单路径；本方法不评估公式信号/风控。
        三源去重已在 DailyCloser 侧按「同日同标的一条 SELL」完成。
        """
        if self._db_session_factory is None:
            return
        # 护栏①：只撤「本轮由该信号新开的仓」。按当日 BUY 成交汇总
        # (策略 → 代码 → 股数) 作为可卖上限，当日之前的既有仓不动。
        new_open_qty: Optional[Dict[int, Dict[str, int]]] = None
        day = (bar.bar_time.date()
               if getattr(bar, "bar_time", None) is not None else None)
        if day is not None:
            start = datetime.combine(day, datetime.min.time())
            end = start + timedelta(days=1)
            qdb = self._db_session_factory()
            try:
                rows = (
                    qdb.query(
                        LiveTrade.strategy_id,
                        LiveTrade.stock_code,
                        func.sum(LiveTrade.quantity),
                    )
                    .filter(
                        LiveTrade.live_session_id == self.session_id,
                        func.lower(LiveTrade.trade_type) == "buy",
                        LiveTrade.trade_time >= start,
                        LiveTrade.trade_time < end,
                    )
                    .group_by(LiveTrade.strategy_id, LiveTrade.stock_code)
                    .all()
                )
                new_open_qty = {}
                for sid, code, qty in rows:
                    new_open_qty.setdefault(int(sid), {})[code] = int(qty or 0)
            except Exception:  # noqa: BLE001 — 归因失败退回持仓分桶
                logger.exception(
                    "reversal new-open attribution failed (portfolio %s)",
                    portfolio.portfolio_id)
                new_open_qty = None
            finally:
                qdb.close()
        try:
            orders = portfolio.forced_close_orders(
                bar, mapping, new_open_qty=new_open_qty)
        except Exception:  # noqa: BLE001
            logger.exception(
                "reversal close order build failed (portfolio %s)",
                portfolio.portfolio_id)
            return
        if not orders:
            logger.warning(
                "reversal close: no sellable position (portfolio %s, %s) — "
                "可能 14:50 成交尚未回填持仓或当日无新开仓，本档不生成委托",
                portfolio.portfolio_id, mapping)
            return
        orders = self._dedupe_inflight_sells(portfolio, orders)
        if not orders:
            return
        db = self._db_session_factory()
        try:
            for order in orders:
                try:
                    # 明确 signal_bar_date：deferred 生命周期/过期/顺延均以它为准。
                    if order.bar_time is not None:
                        order.signal_bar_date = order.bar_time.date()
                    self._submit_one_order(
                        db, portfolio, order, bar.period, post_close=True)
                    self._record_reversal_disposition(
                        db, order, "pending", bar.bar_time,
                        "close_next_open 次日 deferred，等待首根可成交 bar")
                except Exception:  # noqa: BLE001
                    db.rollback()
                    logger.exception(
                        "reversal close submit failed: %s %s qty=%s",
                        order.stock_code, order.signal_name, order.quantity)
        finally:
            db.close()

    def _record_reversal_disposition(
        self, db, order, action: str, bar_time, message: str = "",
    ) -> None:
        """反转处置档留档：pending / filled / superseded / untradable。"""
        try:
            db.add(LiveDecisionEvent(
                live_session_id=self.session_id,
                portfolio_id=(getattr(order, "portfolio_id", None)
                              or getattr(order, "portfolio_strategy_id", None)),
                strategy_id=getattr(order, "strategy_id", None),
                stock_code=getattr(order, "stock_code", None),
                bar_time=bar_time,
                gate="reversal_close",
                layer="signal",
                action=action,
                param_name="close_next_open",
                message=("reversal_disposition=%s %s" % (action, message))[:200],
            ))
            db.commit()
        except Exception:  # noqa: BLE001 — 留档失败不得影响交易
            db.rollback()
            logger.exception(
                "record reversal disposition failed: %s %s",
                getattr(order, "stock_code", None), action)

    def _note_reversal_action(
        self, order, action: str, bar_time, message: str = "",
    ) -> None:
        """独立会话写一条反转 disposition（untradable/superseded/filled 用）。"""
        if self._db_session_factory is None:
            return
        db = self._db_session_factory()
        try:
            self._record_reversal_disposition(db, order, action, bar_time, message)
        finally:
            db.close()

    @staticmethod
    def _is_reversal_sell(order) -> bool:
        return (order.trade_type == TradeType.SELL
                and getattr(order, "signal_name", "") == "reversal_close")

    def _reversal_sell_tradable(self, bar: BarEvent, order):
        """反转 SELL 在当前 bar 是否可成交 → (bool, 原因)。

        护栏③：一字跌停（high==low 且收在跌停价）或无成交（volume<=0/缺该标的
        bar）判不可成交，顺延到下一根 bar；缺数据/通道不提供涨跌停时 fail-open。
        """
        quote = (getattr(bar, "stocks", None) or {}).get(order.stock_code)
        if not isinstance(quote, dict):
            return False, "无成交（缺该标的 bar，停牌/无数据）"
        volume = quote.get("volume")
        if volume is not None:
            try:
                if float(volume) <= 0:
                    return False, "无成交（volume=0）"
            except (TypeError, ValueError):
                pass
        try:
            high = float(quote.get("high"))
            low = float(quote.get("low"))
            close = float(quote.get("close"))
        except (TypeError, ValueError):
            return True, ""
        bounds = self._price_limit_bounds(order.stock_code)
        if bounds and len(bounds) >= 3 and bounds[2] is not None:
            try:
                down = float(bounds[2])
            except (TypeError, ValueError):
                down = None
            if down is not None and high == low and close <= down:
                return False, "一字跌停（high==low<=%.3f）" % down
        return True, ""

    def _supersede_reversal_order(
        self, portfolio: Portfolio, order, message: str,
    ) -> None:
        """护栏②：同标同日已有风控/策略 SELL → 反转单让位（不叠加数量）。"""
        logger.warning(
            "reversal sell superseded: %s %s qty=%s (portfolio %s, %s)",
            order.stock_code, order.signal_name, order.quantity,
            portfolio.portfolio_id, message)
        row_id = getattr(order, "_deferred_row_id", None)
        if self._db_session_factory is None:
            return
        db = self._db_session_factory()
        try:
            if row_id:
                row = db.query(LiveOrder).filter(LiveOrder.id == row_id).first()
                if row is not None:
                    row.status = "canceled"
                    tail = "reversal_superseded: %s" % message
                    row.error_message = (
                        ((row.error_message + "; ") if row.error_message else "")
                        + tail
                    )[:500]
            self._record_reversal_disposition(
                db, order, "superseded", order.bar_time, message)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "supersede reversal order failed: %s", order.stock_code)
        finally:
            db.close()

    def _yield_reversal_sells(self, portfolio: Portfolio, orders) -> list:
        """护栏②：释放的反转单若与同标同日风控/策略 SELL 冲突则让位。

        同批冲突优先（本 bar 的风控/策略 SELL 已生成）；再查当日已提交的有效
        SELL（排除本 deferred 行自身与已失败/已撤终态），避免叠加数量。
        """
        if not orders:
            return orders
        reversals = [o for o in orders if self._is_reversal_sell(o)]
        if not reversals:
            return orders
        batch_keys = {
            (o.strategy_id, o.stock_code)
            for o in orders
            if o.trade_type == TradeType.SELL and not self._is_reversal_sell(o)
        }
        day = next(
            (o.bar_time.date() for o in reversals if o.bar_time is not None),
            None)
        db = self._db_session_factory() if self._db_session_factory else None
        dead = ("canceled", "rejected", "failed", "error", "submit_error", "junk")
        kept = []
        try:
            for order in orders:
                if not self._is_reversal_sell(order):
                    kept.append(order)
                    continue
                conflict = (order.strategy_id, order.stock_code) in batch_keys
                if not conflict and db is not None and day is not None:
                    start = datetime.combine(day, datetime.min.time())
                    end = start + timedelta(days=1)
                    q = db.query(LiveOrder.id).filter(
                        LiveOrder.live_session_id == self.session_id,
                        LiveOrder.portfolio_strategy_id == portfolio.portfolio_id,
                        LiveOrder.stock_code == order.stock_code,
                        func.lower(LiveOrder.trade_type) == "sell",
                        LiveOrder.bar_time >= start,
                        LiveOrder.bar_time < end,
                        ~LiveOrder.status.in_(dead),
                    )
                    row_id = getattr(order, "_deferred_row_id", None)
                    if row_id:
                        q = q.filter(LiveOrder.id != row_id)
                    conflict = q.first() is not None
                if conflict:
                    self._supersede_reversal_order(
                        portfolio, order,
                        "同标同日已有风控/策略 SELL，让位不叠加数量")
                else:
                    kept.append(order)
        finally:
            if db is not None:
                db.close()
        return kept

    def _note_reversal_fills(self) -> None:
        """反转单成交后补一条 disposition=filled（每单一次）。"""
        if self._db_session_factory is None:
            return
        noted = getattr(self, "_reversal_fill_noted", None)
        if noted is None:
            noted = set()
            self._reversal_fill_noted = noted
        db = self._db_session_factory()
        try:
            rows = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.signal_name == "reversal_close",
                    LiveOrder.status == "filled",
                )
                .all()
            )
            for row in rows:
                if row.id in noted:
                    continue
                noted.add(row.id)
                self._record_reversal_disposition(
                    db, row, "filled", row.bar_time,
                    "成交 %s 股 @ %s" % (row.filled_quantity, row.filled_price))
        except Exception:  # noqa: BLE001 — 留档失败不影响交易
            db.rollback()
            logger.exception("note reversal fills failed (session %s)",
                             self.session_id)
        finally:
            db.close()

    def _handle_bar(
        self,
        portfolio: Portfolio,
        bar: BarEvent,
        bars_by_code: Optional[Dict[str, list]] = None,
        df_cache: Optional[Dict] = None,
        raw_cache: Optional[Dict] = None,
        mismatched_risk: Optional[bool] = None,
    ) -> None:
        """_handle_bar 串行化入口（0011 外部信号独立轮询后新增）。

        源未启用 → 直接执行（默认路径不取任何新锁，与接线前逐字一致）；
        源启用 → 主循环 bar 与信号线程注入共用同一把 RLock，组合账本/信号
        评估/下单闸门不并发执行（信号线程只做一条信号的整套处理，不加其它锁）。
        """
        if self._signal_source is None:
            return self._handle_bar_impl(
                portfolio, bar, bars_by_code=bars_by_code, df_cache=df_cache,
                raw_cache=raw_cache, mismatched_risk=mismatched_risk,
            )
        with self._handle_bar_lock:
            return self._handle_bar_impl(
                portfolio, bar, bars_by_code=bars_by_code, df_cache=df_cache,
                raw_cache=raw_cache, mismatched_risk=mismatched_risk,
            )

    def _strip_advance_close_risk_sells(
        self, portfolio: Portfolio, bar: BarEvent, orders,
    ) -> list:
        """14:50 提前轮硬约束（规则 A）：风控卖单一律不在提前轮执行。

        提前轮用的是 14:50 的残缺价（非最终收盘价），拿它触发止损/止盈/移动止损
        会在 14:52 用代理价卖出真实持仓，绕过「无最终收盘价不卖出」的不变式。
        即使 ``include_risks`` 被后续改动误开、或新增旁路重新产出风控卖单，这里
        也按订单类型再剥一遍——不依赖任何开关的默认值。被剥的单落一条决策事件
        （``advance_close_risk_sell_deferred``），由子策略风控在正常时点
        （15:05 收盘落定 / 16:00 终审）按最终收盘价重新判定。
        """
        kept: list = []
        blocked: list = []
        for o in (orders or []):
            if (getattr(o, "trade_type", None) == TradeType.SELL
                    and getattr(o, "signal_type", None)
                    in _RISK_SELL_SIGNAL_TYPES):
                blocked.append(o)
            else:
                kept.append(o)
        if not blocked:
            return orders
        for o in blocked:
            self._recorder.record(
                gate="advance_close_risk_sell_deferred",
                layer="signal_gate", action="block",
                portfolio_id=getattr(portfolio, "portfolio_id", None),
                strategy_id=o.strategy_id,
                stock_code=o.stock_code,
                bar_time=bar.bar_time,
                requested_qty=o.quantity,
                final_qty=0,
                message=("14:50 提前轮不执行风控卖出（%s）：提前轮只用 14:50 "
                         "价、非最终收盘价，卖出留给子策略风控的正常执行时点"
                         % (o.signal_name or getattr(o.signal_type, "value", ""))),
            )
        logger.info(
            "advance close: %d risk sell order(s) withheld until normal risk "
            "timing (session %s): %s", len(blocked), self.session_id,
            ",".join(sorted({o.stock_code for o in blocked})))
        return kept

    # ---------------- P1-3 提前轮量类公式回退（默认关闭） ----------------
    def _advance_volume_formula_fallback_enabled(self) -> bool:
        """量类公式回退开关（config.yaml → ``live.advance_close_volume_formula_fallback``）。

        默认 False：关闭时 `_defer_advance_close_volume_formula_orders` 首行返回，
        提前轮的下单/信号与改前逐字段一致（仍用 14:51 的残缺量判定）。
        """
        try:
            live = (load_config() or {}).get("live") or {}
            return bool(live.get("advance_close_volume_formula_fallback", False))
        except Exception:  # noqa: BLE001 — 配置异常按关闭处理（保持旧行为）
            return False

    def _formula_text(self, strategy_id) -> str:
        """取策略公式正文（formula_id → Formula.content，按需懒加载 + 会话内缓存）。

        只在量类公式回退开启、且本根 bar 是提前轮时被调用；任何异常按空串处理
        （=识别不到量价列 → 维持旧行为，绝不影响下单）。
        """
        try:
            fid = (self._formula_id_by_strategy or {}).get(int(strategy_id))
        except (TypeError, ValueError):
            return ""
        if fid is None:
            return ""
        if fid in self._formula_text_cache:
            return self._formula_text_cache[fid]
        text = ""
        db = self._db_session_factory()
        if db is not None:
            try:
                row = db.query(Formula.content).filter(Formula.id == fid).first()
                text = str(row[0] or "") if row is not None else ""
            except Exception:  # noqa: BLE001 — 读公式失败按「识别不到」处理
                text = ""
                logger.warning(
                    "advance close: 读公式 %s 失败（按非量类处理）", fid,
                    exc_info=True)
            finally:
                db.close()
        self._formula_text_cache[fid] = text
        return text

    def _advance_volume_formula_strategies(self, portfolio) -> Dict[int, str]:
        """本组合中「公式引用了量价列」的策略 → {strategy_id: 公式名}。"""
        found: Dict[int, str] = {}
        for ctx in getattr(portfolio, "strategies", None) or []:
            sid = getattr(ctx, "strategy_id", None)
            if sid is None:
                continue
            text = self._formula_text(sid)
            if text and _VOLUME_FORMULA_RE.search(text):
                found[int(sid)] = str(getattr(ctx, "formula_name", "") or "")
        return found

    def _defer_advance_close_volume_formula_orders(
        self, portfolio: Portfolio, bar: BarEvent, orders,
    ) -> list:
        """P1-3：提前轮里引用量价列的公式本轮回退到收盘时点判定（默认关闭）。

        背景：提前轮只替换了日线 close，volume/amount/high/low 仍是 14:51 的
        残缺值。对引用 VOL/AMOUNT/HHV/LLV 的公式，拿这份残缺量算出的信号不可信。
        - 开关关闭（默认）：原样返回 orders，**零行为变化**（也不写新事件）；
        - 开关开启：这类策略本提前轮不产生委托（剥单），每策略每交易日落一条
          ``advance_close_volume_untrusted`` 事件说明「量类口径不可信、该公式本轮
          回退到 15:05 收盘落定轮次按完整日线判定（次日开盘执行）」；
        - 只剥公式单，风控卖单已在 `_strip_advance_close_risk_sells` 剥净（规则 A）。
        """
        if not getattr(bar, "advance_close", False):
            return orders
        if not self._advance_volume_formula_fallback_enabled():
            return orders
        flagged = self._advance_volume_formula_strategies(portfolio)
        if not flagged:
            return orders
        kept: list = []
        blocked: list = []
        for o in (orders or []):
            try:
                sid = int(getattr(o, "strategy_id", 0) or 0)
            except (TypeError, ValueError):
                sid = 0
            if sid in flagged:
                blocked.append(o)
            else:
                kept.append(o)
        if not blocked:
            return orders
        today = bar.bar_time.date() if bar.bar_time is not None else None
        for sid, name in flagged.items():
            codes = sorted({o.stock_code for o in blocked
                            if int(getattr(o, "strategy_id", 0) or 0) == sid})
            if not codes:
                continue
            key = (sid, today)
            if key in self._advance_volume_formula_noted:
                continue
            self._advance_volume_formula_noted.add(key)
            label = name or "strategy=%s" % sid
            message = (
                "提前轮量类口径不可信：公式「%s」引用了 VOL/AMOUNT/HHV/LLV 等量价"
                "列，而提前轮只替换日线收盘价，成交量/成交额/最高/最低仍是 14:51 "
                "的残缺值。本轮不出单（涉及 %d 只：%s），该公式回退到 15:05 收盘"
                "落定轮次按完整日线判定（次日开盘执行）"
                % (label, len(codes), ",".join(codes[:10])))
            self._recorder.record(
                gate="advance_close_volume_untrusted",
                layer="signal_gate", action="skip",
                portfolio_id=getattr(portfolio, "portfolio_id", None),
                strategy_id=sid,
                stock_code=codes[0],
                bar_time=bar.bar_time,
                requested_qty=sum(int(getattr(o, "quantity", 0) or 0)
                                  for o in blocked
                                  if int(getattr(o, "strategy_id", 0) or 0) == sid),
                final_qty=0,
                message=message,
            )
            self._emit("risk", {
                "session_id": self.session_id,
                "engine": self._engine_key,
                "gate": "advance_close_volume_untrusted",
                "action": "skip",
                "rule": "volume_columns_partial",
                "code": codes[0],
                "message": message,
            })
        logger.warning(
            "advance close: %d order(s) deferred to close-time judgement "
            "(volume-column formulas, session %s): %s",
            len(blocked), self.session_id,
            ",".join(sorted({o.stock_code for o in blocked})))
        return kept

    # ---------------- P1-4 提前轮「信号 → 订单」留痕 ----------------
    def _record_advance_close_orders(
        self, portfolio: Portfolio, bar: BarEvent, db, orders,
    ) -> None:
        """P1-4（2026-12-24）：提前轮每笔真实委托落一条 ``advance_close_order`` 事件。

        目的：让「14:50 判定价 → 信号 → 委托」可追溯（judgement 事件本身不含
        order_id，且同日幂等先于提交；这里提交后逐笔补一条独立 gate 的事件，
        message 内嵌 ``order_id=``）。

        **纯观测**：只读订单对象与 bar（判定价 = bar.stocks 的 close，执行价 =
        ``bar.exec_prices``），落库失败只告警，绝不影响已提交的委托/成交，也不
        改变任何下单行为（本事件在 _drain_decisions 之后写，不影响闸门事件）。
        """
        try:
            rows = []
            for o in (orders or []):
                oid = getattr(o, "_live_order_id", None)
                if not oid:
                    continue
                code = getattr(o, "stock_code", None)
                snap = (getattr(bar, "stocks", None) or {}).get(code) or {}
                judge = snap.get("close")
                exec_px = (getattr(bar, "exec_prices", None) or {}).get(code)
                rows.append(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate="advance_close_order",
                    layer="live_gate",
                    action="submit",
                    portfolio_id=getattr(portfolio, "portfolio_id", None),
                    strategy_id=getattr(o, "strategy_id", None),
                    stock_code=code,
                    bar_time=bar.bar_time,
                    param_name="advance_close",
                    param_value=float(judge) if judge is not None else None,
                    actual_value=(float(exec_px) if exec_px is not None else None),
                    message=(
                        "order_id=%s qty=%s judge=%s exec=%s signal=%s/%s "
                        "提前轮委托（14:50 判定价，当日尾盘成交）"
                        % (oid, getattr(o, "quantity", None), judge, exec_px,
                           getattr(getattr(o, "signal_type", None), "value", None),
                           getattr(o, "signal_name", "") or "-")
                    )[:200],
                ))
            if rows:
                for r in rows:
                    db.add(r)
                db.commit()
        except Exception:  # noqa: BLE001 — 观测失败不得影响已提交委托
            db.rollback()
            logger.warning(
                "advance close order trace persist failed (session %s)",
                self.session_id, exc_info=True)

    def _handle_bar_impl(
        self,
        portfolio: Portfolio,
        bar: BarEvent,
        bars_by_code: Optional[Dict[str, list]] = None,
        df_cache: Optional[Dict] = None,
        raw_cache: Optional[Dict] = None,
        mismatched_risk: Optional[bool] = None,
    ) -> None:
        """一根 bar：盯回撤 → 取信号/风控 → 先落 submitted → 发单 → 等回填。

        复用回测 Portfolio.on_bar（信号优先级/风控/主从/熔断全复用），
        通过 self._engine（已注入 HttpBridgeDispatcher + LiveT1Checker）做实盘下单。
        切片5 时序（G1）：先写 LiveOrder(status=submitted)+commit，再发 passorder——
        崩在 passorder 已发、未确认窗口时 DB 至少有 submitted 记录，供 _poll_deals 挂回回填。
        submitted 阶段不 apply_trade、不写 LiveTrade，真实成交回报由 _poll_deals 回填确认后 apply。
        E5/E6：每 bar 先调 update_peak（跨日刷新 prev_close + 更新峰值 + max_drawdown 熔断检测）。
        """
        # P1：记录分钟级 bar 的交易日（引擎级，多组合共享同一 bar 只推进一次），
        # 供 _release_signal_bar_deferred 判断「due 当日是否收到过行情」。
        self._note_minute_bar_date(bar)
        # M2（2026-11-18）：全局应急开关 30s 节流刷新；关闭时订单列表零变化。
        self._refresh_global_switch()
        # G1（2026-11-20）：会话级资金强制开关 30s 节流刷新；关闭时零行为变化。
        self._refresh_capital_enforce_switch()
        # G4（2026-11-20）：现金出口分级模式 30s 节流刷新；只影响台账放行级别。
        self._refresh_cash_outlet_mode()
        # 公司行为（J1/J2，默认关）：specs 为空时立即返回。必须在镜面刷新与信号
        # 评估之前——停牌闸（suspended_codes）与分红入账要先于本根 bar 生效。
        self._maybe_apply_corporate_actions(bar.bar_time)
        # 基线 bar（BarPoller 首次建基线/离线恢复首根）：只放行 deferred + 提交链，
        # 不跑公式信号评估与风控评估（防用历史 bar 重放），也不改风险状态。
        baseline = bool(getattr(bar, "baseline", False))
        # 错周期风控（会话三态解析结果）：None=未显式指定 → 用引擎级开关。
        # False 时 Portfolio.on_bar 对「非本策略周期」的 bar 只更新价格快照，
        # 不跑止损/止盈/移动止损（周线/月线同样只在自身周期边界评估）。
        if mismatched_risk is None:
            mismatched_risk = self._intraday_mismatched_risk
        # 盘前单开盘越价校验（P5，2026-11-11）：开盘后首根 1m bar 上检查盘前
        # 已报出单是否已被开盘价越过限价（必然未成交）→ 主动撤单。
        if not baseline:
            self._check_pre_open_orders_at_open(bar)
        # I-5（audit）：提交链入口拒单闸（deferred 放行与正常单共用此入口）——stop
        # 已请求后不再发起新单。竞态窗口：stop() cancel 任务后，worker 线程在途的
        # 最后一轮 tick 仍可能带着 bar 走进来。
        if self._stop_requested:
            return
        # trading_session（full/am/pm）组合时段闸（历史死配置首次接线）：非允许
        # 时段整轮跳过本组合（风控/信号/下单均不执行，与回测跳过 on_bar 同语义）。
        # 实盘按墙钟判定；时段约束仅对日内周期生效——日线及以上由 15:05 closer
        # 收盘落定轮次驱动（am 组合的日线策略若被闸过滤会永久卡死，session_allows_bar 周期判定）。
        # full=不筛（既有全局闸已管）。
        # A2：跨组合优先级排序键留痕（priority != 0 才记；每日每组合一条防刷屏）
        try:
            _prio = int(getattr(portfolio, "priority", 0) or 0)
        except (TypeError, ValueError):
            _prio = 0
        if _prio:
            _pkey = (portfolio.portfolio_id, bar.bar_time.date())
            if _pkey not in self._priority_recorded:
                self._priority_recorded.add(_pkey)
                self._recorder.record(
                    gate="capital_priority", layer="portfolio_capital",
                    action="order", portfolio_id=portfolio.portfolio_id,
                    strategy_id=None, stock_code=None, bar_time=bar.bar_time,
                    param_name="priority", param_value=float(_prio),
                    message="跨组合下单优先级：priority=%d（数值越大越先处理）"
                            % _prio,
                )
        # 跳过时每日首次记决策事件（gate=trading_session、layer=portfolio）防刷屏。
        session = getattr(portfolio, "trading_session", None) or "full"
        if session in ("am", "pm") and not session_allows_bar(
            session, now_shanghai().time(), bar.period
        ):
            key = (portfolio.portfolio_id, bar.bar_time.date())
            if key not in self._session_skip_recorded:
                self._session_skip_recorded.add(key)
                self._recorder.record(
                    gate="trading_session", layer="portfolio", action="skip",
                    portfolio_id=portfolio.portfolio_id,
                    strategy_id=None, stock_code=None, bar_time=bar.bar_time,
                    message="交易时段闸：%s 时段组合当前 %s 不在允许窗口（%s），本轮跳过"
                            % (session, now_shanghai().strftime("%H:%M:%S"),
                               "09:30–11:30" if session == "am" else "13:00–15:00"),
                )
            db = self._db_session_factory()
            try:
                self._drain_decisions(db, portfolio)
            finally:
                db.close()
            return
        # E5：每 bar 更新峰值/回撤（分钟级 prev_close 只在跨日刷新，不误触 daily_loss）
        # 基线 bar 跳过：其 bar_time 可能是历史 bar（iquant 首窗口），改风险状态=
        # 用旧估值回写峰值/熔断计数。
        if not baseline:
            # ③ 风险口径净值 = 总市值 − 累计外部净流入：入金/出金/分红不改变回撤
            # 与日亏的分子分母（回测无外部现金流，净流入恒 0，口径一致）。
            # 仓位分配仍用 total_value（入金带来的真实购买力应当可用）。
            total_value = portfolio.risk_value(bar)
            # P1-8：三级兜底（最后已知价 → 成本 → 前收）全缺的持仓按 0 计市值，
            # 净值会偏低 → 记 risk 事件（每 code 每日一次），不让「假回撤」静默发生。
            self._note_valuation_gaps(portfolio, bar)
            # R3：每日首根 bar 补算上一日 daily_loss（与回测 enter_day 对齐，镜像回测时序——
            # 必须在 on_bar_update 之前调用：后者会把 _last_bar_date 置为当日，enter_day
            # 的跨日判断将失效）。日内亏损暂停/次日恢复在日首即生效，14:30 closer 的
            # update_daily 仍做当日收尾。首根 bar（无上一日数据）不调用，行为不变。
            if self._enter_day_updated.get(portfolio.portfolio_id) != bar.bar_time.date():
                portfolio.risk_manager.enter_day(
                    bar.bar_time.date(), portfolio.account.initial_capital
                )
                self._enter_day_updated[portfolio.portfolio_id] = bar.bar_time.date()
            # update_peak + max_drawdown 次日自动恢复检测 + H4 计数持久化归 BreakerService（0010 步骤 4）
            # P1-2：日线及以上策略的盘中分钟 bar 不抬峰（与回测「每日一次」对齐）
            self._breaker.on_bar_update(
                portfolio, total_value, bar.bar_time.date(),
                allow_peak_update=_allow_peak_update(portfolio, bar),
            )
            # D1/D2（2026-11-18）：账户级聚合更新（同一 bar_time 只算一次）。
            # 关闭时首行返回；触发后本组合本批 BUY 在下方统一剥离。
            self._account_risk.on_bar(bar.bar_time)
        # F5：每 bar 刷一次桥可用持仓（同 bar_time 去重），SELL 减仓上限用
        # m_nCanUseVolume（T+1 可用），供 cap_quantity 取数。
        # P1#4（2026-11-16）：判重键从 **bar 对象身份** 改为 bar_time。1m 节拍的
        # BarEvent 与周期边界 dispatch 出来的 5m/15m/30m/1h BarEvent 是不同对象、
        # 却可能是同一个 bar_time；旧按身份判重会让两者各刷一次 map，把前一批
        # `consume_available` 的递减冲掉 → 同码多策略跨周期时「bar 内递减」失效
        # （同一分钟内可重复卖超可用量）。多组合共享同一 bar 对象，按 bar_time
        # 判重同样只刷一次。
        self._available_bar = bar
        if self._available_bar_time != bar.bar_time:
            self._available_bar_time = bar.bar_time
            self._refresh_available_map()
        # 信号来源互斥：配置了外部信号文件（signal_file_path）时，公式信号只来自
        # 预警文件（_process_external_signal 注入），不再跑 TQ 公式计算——否则
        # TQ 路径会按其它 bar_time 另行出信号，与文件路径形成双触发。风控仍按本
        # bar 价照常执行（不依赖 signal_cache），回到「除信号来源外其余不变」。
        if self._signal_source is None and not baseline:
            # P2-7：TQ 全局锁等待超时 → 本轮公式信号缺失，但风控（止损/止盈/
            # 移动止损）不依赖 signal_cache，必须继续执行，不能因取数被占用而
            # 丢掉保护。超时记 WARNING + risk 事件（不静默）。
            try:
                self._fill_signal_cache(
                    portfolio, bar, bars_by_code=bars_by_code,
                    df_cache=df_cache, raw_cache=raw_cache,
                )
            except TDXLockTimeout as e:
                logger.warning(
                    "[tq-lock] formula injection skipped: %s (session %s, bar %s)",
                    e, self.session_id, bar.bar_time)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "gate": "tq_lock_timeout",
                    "action": "skip",
                    "rule": "formula_injection",
                    "bar_time": (bar.bar_time.isoformat()
                                 if bar.bar_time else None),
                    "message": "通达信锁等待超时，本轮公式信号跳过（风控照常执行）",
                })
        if self._signal_monitor is not None and not baseline:
            self._signal_monitor.evaluate(
                portfolio,
                bar,
                self.signal_cache,
                strategies=portfolio.strategies,
                frequency=bar.period or "1m",
            )
        # C6：period 过滤——5m 边界 bar 不触发 1m 策略的风控单（_check_risks 读 bar.stocks close）
        # 在途单注入（OPEN 闸门 × max_positions）：_pending_orders 里的未成交 BUY
        # （submitted/partial）尚未落持仓（submitted 只建 quantity=0 的 Position），
        # 闸门 held 只数已成交——不注入则连续 bar 齐发 OPEN 超开/同票重复开仓。
        # partial 未 apply（只记账），整单仍在途，计入正确。
        # C2（终审）：跨池（deals 回填/超时收割）会并发 pop/替换 _pending_orders，
        # 遍历段持 _book_lock 防 dict changed size during iteration。
        inflight_opens: Dict[int, set] = {}
        with self._book_lock:
            for lo in self._pending_orders.values():
                try:
                    # P1#8（2026-11-16）：大小写归一化判定——直接比较 "buy" 时一条
                    # 大写回执行会让在途 BUY 漏计 → OPEN 闸少算 → 超开一仓。
                    if _is_buy_trade_type(lo.trade_type):
                        inflight_opens.setdefault(lo.strategy_id, set()).add(
                            lo.stock_code)
                except DetachedInstanceError:
                    # 兜底：在途集合应只存已加载对象（见 order_machine.detach_loaded），
                    # 万一残留 expired 实例，跳过该单而不是打断整根 bar 的信号评估。
                    logger.warning(
                        "在途单属性不可读（detached+expired），in-flight 注入跳过该单")
        # B5：每日首 bar 更新组合市场状态（未启用策略/provider 缺省 → 跳过，行为不变）
        if not baseline:
            self._maybe_update_regime(portfolio, bar.bar_time.date())
            # 市场多空门控：必须在 deferred 放行（下一行）之前更新，
            # 保证当日首根 bar 放行的 deferred 单读到当日门控状态。
            self._maybe_update_gate(portfolio, bar.bar_time.date())
            # 行业层决策数据（默认关闭）：与市场门控同水位，先于 deferred 放行。
            self._maybe_update_industry_gate(portfolio, bar.bar_time.date())
        # B-1 未来函数闸门放行：跨日后释放 deferred 的日线信号订单（bar_time 更新为
        # 当前 bar——决策时间戳语义），与 on_bar 新单合并重走同一提交链
        # （approve/收盘/日历/去重/在途门全复用，且放行单先行——对齐回测
        # 「上一 bar pending 先于本 bar 新信号成交」时序）。
        released = self._release_signal_bar_deferred(portfolio, bar)
        if baseline:
            # 基线 bar 不进入公式信号/风控评估（防重放），但 deferred 放行单照走
            # 批量资金分配与提交链。
            orders = list(released)
        else:
            orders = portfolio.on_bar(
                bar, signal_cache=self.signal_cache, period=bar.period,
                inflight_opens=inflight_opens or None,
                mismatched_risk=mismatched_risk,
                # P0-2（2026-12-24，规则 A）：14:50 提前收盘价轮次只切买入侧——
                # 风控（止损/止盈/移动止损）不得用残缺的 14:50 价在提前轮卖真实
                # 持仓，一律留给子策略风控的正常执行时点（15:05 收盘落定 / 16:00
                # 终审）。复用 include_risks 语义，不新增旁路。
                skip_external_risk=(
                    bool(getattr(bar, "external_signal", False))
                    or bool(getattr(bar, "advance_close", False))),
            )
            if getattr(bar, "advance_close", False):
                orders = self._strip_advance_close_risk_sells(
                    portfolio, bar, orders)
                # P1-3（默认关）：提前轮只替换了 close，量价列仍是 14:51 的残缺值
                # ——引用 VOL/AMOUNT/HHV/LLV 的公式本轮回退到 15:05 收盘判定。
                orders = self._defer_advance_close_volume_formula_orders(
                    portfolio, bar, orders)
                # P1-1：只给「提前轮新产生的委托」打标记（放行单在下面并入，
                # 不属于本轮新信号，不登记）——残量次日续做只针对这些单。
                for _o in orders or []:
                    try:
                        _o._advance_close = True
                    except Exception:  # noqa: BLE001 — 标记失败不影响提交
                        pass
            if released:
                orders = list(released) + list(orders or [])
            if getattr(bar, "external_signal", False):
                for _o in orders or []:
                    try:
                        _o._external_signal = True
                    except Exception:  # noqa: BLE001 — 标记失败不影响提交
                        pass
        # B（2026-12-25，默认关）：T+1 待平仓状态机——到期项无条件生成卖单（不重新
        # 评估阈值），并入本 bar 提交链（与在途卖单去重由 _dedupe_inflight_sells 兜底）。
        # 基线 bar（重放防呆）不注入；开关关闭时返回空列表。
        _pending_closes = [] if baseline else self._pending_risk_close_orders(
            portfolio, bar, orders)
        if _pending_closes:
            orders = list(_pending_closes) + list(orders or [])
        # 先卖后买：SELL 全部先于 BUY 提交（风控卖出优先——释放现金和持仓槽位）。
        # SELL 提交后不等待成交（回填由 _tick_deals 5s 轮询处理），BUY 随即提交——
        # BUY 审批用虚拟现金，SELL 未回填前现金未释放，BUY 可能因资金不足被拒/缩量，
        # 属保守正确（宁可 BUY 失败，不可超卖）；等 SELL 成交再发 BUY 会阻塞主循环
        # 60s 节拍。稳定排序：SELL/BUY 各自组内保持原相对顺序（released 放行单
        # 先行语义在同类内保留）。
        if orders:
            # B2：同票同向在途卖单去重（_check_risks 每 bar 全量重跑，回填未完成时
            # 会重复生成止损/止盈卖单）。按「目标数量 − 在途未成交数量」收窄或跳过，
            # 仅实盘路径；回测不经过本方法。
            orders = self._dedupe_inflight_sells(portfolio, orders)
            # 护栏②：反转 deferred 单若与同标同日风控/策略 SELL 冲突 → 让位。
            orders = self._yield_reversal_sells(portfolio, orders)
        if orders:
            orders.sort(key=lambda o: 0 if o.trade_type.value == "SELL" else 1)
            # D1：账户级熔断/日亏暂停 → 剥 BUY（SELL 保留），在资金分配之前，
            # 避免被剥单仍占用本批可用现金。
            orders = self._apply_account_halt(portfolio, orders)
        if orders:
            # 同批（同 bar/同组合）买单资金分配：先按目标金额比例分配并预留可用
            # 现金，再逐笔提交——避免 FIFO 先到先得让最后一笔在柜台因资金不足被拒。
            # deferred 单不参与（其可用资金以放行 bar 为准），单笔批次不分配。
            orders = self._allocate_batch_buys(
                portfolio, orders,
                post_close=bool(getattr(bar, "post_close", False)),
            )
        # db 会话在 on_bar 之后即开：决策闸门事件（熔断 halt/剥 BUY/风险触发）可能在无新单
        # 时也产生，需随本 bar 落库——故不再 orders 为空就早退，drain 放 finally 收尾。
        db = self._db_session_factory()
        # 本批提交失败的单（放行单需放回 deferred 队列重试，不能判 canceled）
        failed: List[object] = []
        try:
            for order in (orders or []):
                # 单笔订单走完整提交闸门链（撤单追价重下共用同一提交链，批次1 3a）。
                # 逐单隔离：单笔异常只回滚该笔事务并记录 ERROR，**不得终止同批其它单**
                # （2026-11-10 实证：一笔在途单属性不可读抛 DetachedInstanceError →
                # 整批中断，300286/300415 两笔 deferred 完全未提交）。
                try:
                    self._submit_one_order(
                        db, portfolio, order, bar.period,
                        post_close=bool(getattr(bar, "post_close", False)),
                    )
                except Exception:  # noqa: BLE001
                    db.rollback()
                    failed.append(order)
                    logger.exception(
                        "submit order failed (batch continues): %s %s %s qty=%s "
                        "price=%s bar=%s (session %s)",
                        order.trade_type.value, order.stock_code,
                        order.signal_name, order.quantity, order.price,
                        order.bar_time, self.session_id,
                    )
                    # 2026-12-18：把名额语义写清楚——本 bar 分配的名额在该单失败后
                    # 已释放（不占 _pending_orders），但**不做同 bar 二次回补**：
                    # 放行单回 deferred 队列、下一根 bar 重走分配链；新信号单则需等
                    # 下一 bar 信号仍在才重新排序。这与回测「失败当 bar 立即回补」
                    # 存在时序差异，此处留痕便于复盘，不改任何下单行为。
                    self._rec_live(
                        "submit_error", "reject", portfolio, order,
                        message="提交异常（单笔试错，不影响同批其它单）；"
                                "本 bar 名额已释放，不做同 bar 回补——"
                                "放行单回 deferred 队列下一 bar 重试，"
                                "新信号单需下一 bar 仍在才重排（与回测当 bar 回补有时序差异）",
                    )
            # 放行单收尾：被闸门拦下（未提交）的放行单把 DB 行推到 canceled 终态，
            # 防止 deferred 行残留导致每次重启重复恢复（提交成功的单已在
            # _submit_one_order 内删旧行建 submitted 新行，不进入本分支）。
            # 提交异常的单不在此列——它们仍带 _deferred_row_id，须放回队列等下一根
            # bar 重试（判 canceled 会让该笔信号永久消失）。
            if released:
                self._restore_released_orders(
                    [o for o in released if any(o is f for f in failed)])
                self._settle_unsubmitted_released(
                    db, portfolio,
                    [o for o in released if not any(o is f for f in failed)])
            # B（2026-12-25，默认关）：已被提交链接受的待平仓单 → 清内存态 +
            # 标记行收尾（未提交的留状态，次一可交易 bar 再发）。
            if _pending_closes:
                self._settle_pending_risk_closes(
                    db, portfolio,
                    [o for o in _pending_closes
                     if not any(o is f for f in failed)])
            # 方案 E：本 bar 抬高的持仓峰值随本轮回合落库（只升不降；只写被抬高的行）
            # 本 bar 的所有信号/成交已结算，持仓集合完整 → 允许清仓删行。
            if self._flush_position_peaks(db, allow_delete=True):
                db.commit()
            # 决策闸门事件随本 bar 统一落库 + SSE 推送（含 orders 为空时的 halt/strip 事件）。
            self._drain_decisions(db, portfolio)
            # P1-4（2026-12-24）：提前轮「信号 → 订单」留痕（只增事件，不改下单）。
            if getattr(bar, "advance_close", False):
                self._record_advance_close_orders(portfolio, bar, db, orders)
            # F3 影子（默认关）：只追加 live_capital_shadow，失败不影响交易。
            self._maybe_record_capital_shadow(db, portfolio, bar)
            # G2（2026-11-20）：资金对账（仅强开时，30s 节流）；阻断类失败停新增买入。
            self._maybe_reconcile_capital(bar)
        except Exception:
            db.rollback()
            # P3（2026-11-09）：放行即从 _signal_bar_deferred 摘除，若提交链抛异常，
            # 尚未真正提交的单必须放回队列（否则整笔单凭空消失，只能等自然过期）。
            self._restore_released_orders(released)
            raise
        finally:
            db.close()

    def _maybe_record_capital_shadow(self, db, portfolio: Portfolio,
                                     bar: BarEvent) -> None:
        """F3 影子：追加一行「计划 vs 实际」，不参与任何交易决策。

        关闭时（默认 ``None``）第一行返回：不取市值、不写库，默认路径零变化。
        开启时也只读 ``portfolio.account.cash`` / ``total_value``；异常只回滚
        本行并记日志，绝不影响委托、事件与账本。
        """
        shadow = self._capital_shadow
        if not shadow:
            return
        member_ids = {
            int(m["strategy_id"])
            for m in (shadow.get("members") or [])
            if m.get("strategy_id") is not None
        }
        held_ids = {ctx.strategy_id for ctx in getattr(portfolio, "strategies", [])}
        if not member_ids & held_ids:
            return
        try:
            total = portfolio.total_value(bar)
            payload = build_shadow_payload(
                portfolio_id=portfolio.portfolio_id,
                bar_time=bar.bar_time,
                loan_plan=shadow.get("loan_plan"),
                members=shadow.get("members"),
                cash=portfolio.account.cash,
                total_value=total,
                haircut=shadow.get("haircut"),
                drift_fields=shadow.get("drift_fields"),
                warning_codes=shadow.get("warning_codes"),
            )
            db.add(LiveCapitalShadow(
                live_session_id=self.session_id,
                portfolio_id=portfolio.portfolio_id,
                bar_time=bar.bar_time,
                payload_json=json.dumps(payload, ensure_ascii=False),
                version=payload["version"],
            ))
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "capital shadow record failed (trading unaffected): "
                "session=%s portfolio=%s bar=%s",
                self.session_id, getattr(portfolio, "portfolio_id", None),
                getattr(bar, "bar_time", None),
            )

    def _restore_released_orders(self, released) -> None:
        """放行单提交过程异常时回滚队列（幂等：已在队列/已提交的不重复放回）。"""
        if not released:
            return
        with self._book_lock:
            existing = {id(o) for o in self._signal_bar_deferred}
            for order in released:
                if id(order) in existing:
                    continue
                # _deferred_row_id 已被清空 = 单已真正提交（或已判过期），不回滚。
                if getattr(order, "_deferred_row_id", None) is None:
                    continue
                self._signal_bar_deferred.append(order)

    # ------------------------------------------------------------------ M1 审批队列
    def _is_manual_mode(self) -> bool:
        return (self.execution_mode or "").strip().lower() == "manual"

    def _approval_cfg(self) -> dict:
        """审批/人工操作配置（tq_trade 段，缺键回退默认；解析失败不抛异常）。"""
        if self._approval_cfg_cache is not None:
            return self._approval_cfg_cache
        tq = (load_config() or {}).get("tq_trade") or {}
        if not isinstance(tq, dict):
            tq = {}
        # approval_ttl_seconds 的 0 不是合法语义（审批单 0 秒即过期），
        # 下游 `ttl if ttl > 0 else 900.0` 也会拒绝 <=0，这里按违约回退默认。
        try:
            ttl = float(tq.get("approval_ttl_seconds") or 900)
        except (TypeError, ValueError):
            ttl = 900.0
        try:
            max_amount = Decimal(str(tq.get("manual_order_max_amount") or 0))
        except (ArithmeticError, TypeError, ValueError):
            max_amount = Decimal("0")
        # 显式 0 = 不限制同名人工操作间隔（`_manual_throttle` 文档与
        # `interval_ms if interval_ms >= 0` 均允许 0），不能被 `or 1000` 折叠；
        # 只有缺省/None/空串才回落 1000ms。
        raw_interval = tq.get("manual_action_min_interval_ms")
        if raw_interval is None or raw_interval == "":
            raw_interval = 1000
        try:
            interval_ms = int(raw_interval)
        except (TypeError, ValueError):
            interval_ms = 1000
        self._approval_cfg_cache = {
            "ttl_seconds": ttl if ttl > 0 else 900.0,
            # 卖出是否整体豁免审批（默认 true：人为延迟止损等于让风控失效）
            "exempt_sells": bool(tq.get("approval_exempt_sells", True)),
            # 人工补单单笔金额上限（<=0 不限）
            "manual_max_amount": max_amount if max_amount > 0 else Decimal("0"),
            # 同名人工操作最小间隔（毫秒，防误触连点）
            "min_interval_ms": interval_ms if interval_ms >= 0 else 0,
        }
        return self._approval_cfg_cache

    def _approval_exempt(self, order: OrderEvent) -> bool:
        """不需要人工批准的订单：风控卖出 / CLOSE / REDUCE；可配全部卖出豁免。

        买入（OPEN/ADD）一律要批——半自动的语义就是「开仓由人把关」。
        """
        if order.trade_type != TradeType.SELL:
            return False
        if order.signal_type in (
                SignalType.STOP_LOSS, SignalType.TAKE_PROFIT,
                SignalType.TRAILING_STOP, SignalType.CLOSE, SignalType.REDUCE):
            return True
        return bool(self._approval_cfg()["exempt_sells"])

    def _enqueue_approval(self, db: Session, portfolio: Portfolio,
                          order: OrderEvent, period: Optional[str]) -> None:
        """把已过全部非资金闸门的开仓单写进 live_approval_queue（不落 live_orders）。

        批准时以「当下」重走完整闸门链（含资金），所以这里只记录信号意图与目标量。
        """
        cfg = self._approval_cfg()
        now = self.ctx.clock()
        row = LiveApprovalQueue(
            live_session_id=self.session_id,
            portfolio_strategy_id=portfolio.portfolio_id,
            strategy_id=order.strategy_id,
            stock_code=order.stock_code,
            trade_type=order.trade_type.value,
            price=order.price,
            quantity=int(order.quantity or 0),
            signal_type=(order.signal_type.value if order.signal_type else None),
            signal_name=(order.signal_name or None),
            period=period,
            bar_time=order.bar_time,
            signal_bar_date=getattr(order, "signal_bar_date", None),
            status="pending",
            expires_at=now + timedelta(seconds=cfg["ttl_seconds"]),
            created_at=now,
        )
        try:
            db.add(row)
            db.commit()
            db.refresh(row)
        except Exception:  # noqa: BLE001 — 多为未执行迁移
            db.rollback()
            logger.exception("approval: 入队失败（未执行迁移？）session=%s",
                             self.session_id)
            self._emit_risk_safe({
                "gate": "approval_queue", "rule": "approval_queue",
                "level": "error", "portfolio_id": portfolio.portfolio_id,
                "stock_code": order.stock_code,
                "message": "审批队列不可用：请先执行数据库迁移（alembic upgrade head）",
            }, persist=True)
            return
        self._emit_risk_safe({
            "gate": "approval_queue", "rule": "approval_queue",
            "action": "queue", "level": "info",
            "portfolio_id": portfolio.portfolio_id,
            "strategy_id": order.strategy_id,
            "stock_code": order.stock_code,
            "approval_id": row.id,
            "requested_qty": int(order.quantity or 0),
            "message": "半自动模式：开仓单已进入审批队列（%d 秒内有效）"
                       % int(cfg["ttl_seconds"]),
        }, persist=False)
        logger.info("[approval] queued id=%s %s %s %s股",
                    row.id, order.stock_code, order.trade_type.value,
                    order.quantity)

    def list_approvals(self) -> list:
        """当前会话待批队列（按创建时间升序）。

        2026-11-19：补列表展示所需字段（策略名/组合名/金额/是否已过期），
        仅查询补序列化，不动表结构；队列仍只返回 pending，过期未清理的行
        以 ``expired=true`` 标出，避免「点了通过才发现过期」。
        """
        db = self._db_session_factory()
        try:
            rows = (
                db.query(LiveApprovalQueue)
                .filter_by(live_session_id=self.session_id, status="pending")
                .order_by(LiveApprovalQueue.id)
                .all()
            )
            if not rows:
                return []
            ps_ids = {r.portfolio_strategy_id for r in rows}
            st_ids = {r.strategy_id for r in rows}
            ps_names = dict(
                db.query(PortfolioStrategy.id, PortfolioStrategy.name)
                .filter(PortfolioStrategy.id.in_(ps_ids)).all())
            st_names = dict(
                db.query(Strategy.id, Strategy.name)
                .filter(Strategy.id.in_(st_ids)).all())
            now = self.ctx.clock()
            items = []
            for r in rows:
                item = self.serialize_approval(r)
                item["portfolio_name"] = ps_names.get(r.portfolio_strategy_id)
                item["strategy_name"] = st_names.get(r.strategy_id)
                item["amount"] = (
                    float(r.price) * int(r.quantity)
                    if r.price is not None else None)
                item["expired"] = bool(
                    r.expires_at is not None and now > r.expires_at)
                items.append(item)
            return items
        finally:
            db.close()

    @staticmethod
    def serialize_approval(row) -> dict:
        return {
            "id": row.id,
            "portfolio_strategy_id": row.portfolio_strategy_id,
            "strategy_id": row.strategy_id,
            "stock_code": row.stock_code,
            "trade_type": row.trade_type,
            "price": (None if row.price is None else float(row.price)),
            "quantity": row.quantity,
            "signal_type": row.signal_type,
            "signal_name": row.signal_name,
            "period": row.period,
            "bar_time": (None if row.bar_time is None else row.bar_time.isoformat()),
            "signal_bar_date": (None if row.signal_bar_date is None
                                else row.signal_bar_date.isoformat()),
            "status": row.status,
            "reason": row.reason,
            "expires_at": (None if row.expires_at is None
                           else row.expires_at.isoformat()),
            "created_at": (None if row.created_at is None
                           else row.created_at.isoformat()),
        }

    def _approval_portfolio(self, portfolio_id: int) -> Optional[Portfolio]:
        for p in self.portfolios:
            if p.portfolio_id == portfolio_id:
                return p
        return None

    def approve_approval(self, approval_id: int) -> dict:
        """批准一条审批单：以当下时间重建订单并**重走全部闸门**后提交。

        返回 ``{"status": approved|rejected|expired|blocked, ...}``。
        并发认领（2026-11-28 审计修复）：先条件更新 pending→submitting 原子
        认领，0 行即 409——check-then-act 原实现下双页签同时批准会各自重建
        OrderEvent（bar_time 不同）→ 闸键全错开 → 同一信号双份真实委托。
        """
        db = self._db_session_factory()
        try:
            row = db.get(LiveApprovalQueue, approval_id)
            if row is None or row.live_session_id != self.session_id:
                raise LookupError("审批单不存在")
            claimed = (db.query(LiveApprovalQueue)
                       .filter(LiveApprovalQueue.id == approval_id,
                               LiveApprovalQueue.status == "pending")
                       .update({"status": "submitting"},
                               synchronize_session=False))
            db.commit()
            if claimed == 0:
                raise ValueError("审批单状态为 %s，不可再批准" % row.status)
            row.status = "submitting"
            now = self.ctx.clock()
            if row.expires_at is not None and now > row.expires_at:
                row.status = "expired"
                row.reason = "超过审批时限"
                row.decided_at = now
                db.commit()
                return {"status": "expired", "approval_id": approval_id}
            portfolio = self._approval_portfolio(row.portfolio_strategy_id)
            if portfolio is None:
                raise ValueError("组合不在本会话运行实例中，请停止后重新启动会话")
            signal_type = (
                SignalType(row.signal_type) if row.signal_type else SignalType.OPEN)
            order = OrderEvent(
                strategy_id=row.strategy_id,
                portfolio_id=row.portfolio_strategy_id,
                stock_code=row.stock_code,
                trade_type=TradeType(row.trade_type),
                signal_type=signal_type,
                quantity=int(row.quantity or 0),
                price=(Decimal(str(row.price)) if row.price is not None else None),
                # 批准即「当下」下单：bar_time 用当前时刻，信号日保留用于 B-1 判定
                bar_time=now,
                signal_name=(row.signal_name or ""),
                signal_bar_date=row.signal_bar_date,
                period=row.period,
            )
            order._approval_passed = True
            self._approval_submitted_id = None
            self._submit_one_order(db, portfolio, order, row.period,
                                   emit_signal=False)
            submitted_id = getattr(order, "_approval_submitted_id", None) or \
                self._approval_submitted_id
            row.decided_at = now
            if submitted_id is None:
                row.status = "rejected"
                row.reason = "已批准，但重走闸门未通过（详见决策事件）"
            else:
                row.status = "approved"
                row.reason = None
            db.commit()
            return {
                "status": row.status,
                "approval_id": approval_id,
                "live_order_id": submitted_id,
                "reason": row.reason,
            }
        finally:
            db.close()

    def reject_approval(self, approval_id: int, reason: Optional[str] = None) -> dict:
        """拒绝一条审批单（幂等：非 pending 状态直接报错，不改历史）。"""
        db = self._db_session_factory()
        try:
            row = db.get(LiveApprovalQueue, approval_id)
            if row is None or row.live_session_id != self.session_id:
                raise LookupError("审批单不存在")
            if row.status != "pending":
                raise ValueError("审批单状态为 %s，不可再拒绝" % row.status)
            row.status = "rejected"
            row.reason = (reason or "人工拒绝")[:200]
            row.decided_at = self.ctx.clock()
            db.commit()
            logger.info("[approval] rejected id=%s reason=%s", approval_id, row.reason)
            return {"status": "rejected", "approval_id": approval_id}
        finally:
            db.close()

    # ---- G1：待放行顺延委托的人工放行 / 放弃（2026-11-18）----

    @staticmethod
    def _deferred_retry_count(row) -> int:
        """从 error_message 的 deferred_retry:n= 标记读本次重试次数。"""
        msg = row.error_message or ""
        if _RETRY_MARKER in msg:
            try:
                return int(msg.split(_RETRY_MARKER, 1)[1].split(";", 1)[0])
            except (ValueError, IndexError):
                return 0
        return 0

    def serialize_deferred_order(self, row, in_memory: bool = False) -> dict:
        # 与 live_service.serialize_order 同口径（共用 core.engine.live.order_status）：
        # 运行中会话的「待放行委托」走本方法（不走 svc.session_deferred_orders），
        # 等待提示必须走 status_note，历史 marker 不得再出现在 error 列。
        fund_waiting = (
            "awaiting_fund_release:" in str(row.error_message or "")
            or bool(in_memory and any(
                getattr(o, "_deferred_row_id", None) == row.id
                and getattr(o, "_awaiting_fund_release", False)
                for o in self._signal_bar_deferred)))
        return {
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
            "retry_count": self._deferred_retry_count(row),
            "error_message": strip_status_markers(row.error_message)[0],
            "status_note": order_status_note(row),
            "in_memory": bool(in_memory),
            # 资金可达性（由 list_deferred_orders 按放行顺序逐笔扣减后覆盖；
            # 单行调用时只表达内存可达，避免前端误判「可放行」）
            "required_amount": (
                float(Decimal(str(row.price)) * Decimal(int(row.quantity or 0)))
                if row.price is not None else None),
            "cash_available": None,
            "shortfall": 0.0,
            "reachable": bool(in_memory),
            # 资金释放补放（2026-12-07）：等待卖出回款的买单单独标记，前端把它
            # 与「可达」区分开，操作列不再提供人工放行按钮（避免绕过资金闸）。
            "fund_release_waiting": bool(fund_waiting),
            "release_state": (
                "待资金释放后放行" if fund_waiting else
                "可达" if in_memory else "待恢复"),
        }

    def list_deferred_orders(self) -> list:
        """G1：本会话待放行的顺延委托（DB 权威 + 内存队列可达性 + 现金可达性）。

        现金可达性按「列表顺序（bar_time, id）= 放行顺序」逐笔扣减可用现金：
        前面的大额单先占额度，后面的单标出 ``shortfall``（还差多少），页面据此
        显示「现金不足」而不是一律「可达」。
        """
        db = self._db_session_factory()
        try:
            rows = (
                db.query(LiveOrder)
                .filter(LiveOrder.live_session_id == self.session_id,
                        LiveOrder.status == "deferred")
                .order_by(LiveOrder.bar_time, LiveOrder.id)
                .all()
            )
            memory_ids = {
                getattr(o, "_deferred_row_id", None)
                for o in self._signal_bar_deferred
            }
            items = []
            remaining: Dict[int, Decimal] = {}
            for r in rows:
                item = self.serialize_deferred_order(
                    r, in_memory=r.id in memory_ids)
                pid = r.portfolio_strategy_id
                if (str(r.trade_type or "").lower() == "buy"
                        and pid is not None and item["required_amount"]):
                    portfolio = self._approval_portfolio(pid)
                    if portfolio is not None:
                        if pid not in remaining:
                            remaining[pid] = self._buy_available_cash(portfolio)
                        need = Decimal(str(item["required_amount"]))
                        avail = remaining[pid]
                        item["cash_available"] = float(avail)
                        if item["fund_release_waiting"]:
                            # 等回款的单不占额度，也不参与「按列表顺序扣减」——
                            # 否则 14 只互相把可用压到 0，shortfall 失去意义。
                            item["shortfall"] = float(
                                max(need - avail, Decimal("0")).quantize(
                                    Decimal("0.01")))
                            item["reachable"] = False
                            continue
                        if need <= avail:
                            remaining[pid] = avail - need
                            item["shortfall"] = 0.0
                        else:
                            item["shortfall"] = float(
                                (need - avail).quantize(Decimal("0.01")))
                        item["reachable"] = (
                            bool(item["in_memory"]) and item["shortfall"] <= 0)
                items.append(item)
            return items
        finally:
            db.close()

    def release_deferred_order(self, order_id: int) -> dict:
        """G1：人工放行一条顺延委托（仅 auto；重走完整闸门链）。

        语义与自动放行一致：摘内存队列 → bar_time 改为当下 → 按当日首根 1m
        open 重定限价 → `_submit_one_order`。成功时旧 deferred 行被同一事务
        删除并写入 submitted 行；被闸门拦下或异常时回队并保留 deferred 行，
        绝不产生双份委托。全过程写 gate=deferred_manual 审计事件。
        """
        if self.execution_mode != "auto":
            raise ValueError("仅全自动（auto）会话支持人工放行顺延委托")
        db = self._db_session_factory()
        try:
            row = db.get(LiveOrder, order_id)
            if row is None or row.live_session_id != self.session_id:
                raise LookupError("顺延委托不存在")
            if row.status != "deferred":
                raise ValueError("顺延委托状态为 %s，不可放行" % row.status)
            target = None
            for order in self._signal_bar_deferred:
                if getattr(order, "_deferred_row_id", None) == row.id:
                    target = order
                    break
            if target is None:
                raise ValueError(
                    "该顺延单不在内存队列（可能已过期或重启后未恢复），"
                    "请等待自动放行或放弃")
            portfolio = self._approval_portfolio(row.portfolio_strategy_id)
            if portfolio is None:
                raise ValueError("组合不在本会话运行实例中，请停止后重新启动会话")
            now = self.ctx.clock()
            # 回队必须还原原信号 bar 时间：若把改写后的 now 留在内存，后续每根
            # bar 的跨日判定都不再成立，单子会被静默跳过（2026-11-24 实盘事故）。
            # now 只用于本次放行尝试的决策时间。
            orig_bar_time = target.bar_time
            with self._book_lock:
                self._signal_bar_deferred = [
                    o for o in self._signal_bar_deferred if o is not target]
            target.bar_time = now
            self._refresh_release_price(target)
            # 放行前资金复核（2026-12-01）：建单时的现金可能在次日已变化（卖出
            # 未成交/资金被其它单占用/账户可用下降）。按「当前可用现金 − 其它
            # 顺延单占用」再次校验，超出即拒绝并回报缺口，不静默缩量。
            if target.trade_type == TradeType.BUY:
                price = getattr(target, "price", None)
                qty = int(getattr(target, "quantity", 0) or 0)
                if price is not None and price > 0 and qty > 0:
                    need = Decimal(str(price)) * Decimal(qty)
                    avail = self._deferred_buy_available(
                        portfolio, exclude=target)
                    if need > avail:
                        shortfall = (need - avail).quantize(Decimal("0.01"))
                        msg = ("顺延委托放行被资金闸拦下：需 %s（%d 股 @%s），"
                               "当前可用现金 %s，还差 %s"
                               % (fmt_money(need), qty, fmt_price(price),
                                  fmt_money(avail), fmt_money(shortfall)))
                        target.bar_time = orig_bar_time
                        with self._book_lock:
                            if all(o is not target
                                   for o in self._signal_bar_deferred):
                                self._signal_bar_deferred.append(target)
                        self._rec_live(
                            "deferred_manual", "block", portfolio, target,
                            message=msg, requested_qty=qty, final_qty=0,
                            param_name="cash", param_value=float(avail))
                        self._drain_decisions(db, portfolio)
                        db.commit()
                        return {
                            "status": "blocked",
                            "reason": "insufficient_cash",
                            "order_id": order_id,
                            "required": float(need),
                            "available": float(avail),
                            "shortfall": float(shortfall),
                            "message": msg,
                        }
            row_id = getattr(target, "_deferred_row_id", None)
            try:
                self._submit_one_order(
                    db, portfolio, target, "1m", emit_signal=False)
            except Exception:
                target.bar_time = orig_bar_time
                with self._book_lock:
                    if all(o is not target for o in self._signal_bar_deferred):
                        self._signal_bar_deferred.append(target)
                self._rec_live(
                    "deferred_manual", "release_error", portfolio, target,
                    message="人工放行提交异常，已回队等待自动重试")
                self._drain_decisions(db, portfolio)
                db.commit()
                raise
            submitted = (row_id is not None
                         and getattr(target, "_deferred_row_id", None) is None)
            if not submitted:
                target.bar_time = orig_bar_time
                with self._book_lock:
                    if all(o is not target for o in self._signal_bar_deferred):
                        self._signal_bar_deferred.append(target)
                self._rec_live(
                    "deferred_manual", "release_blocked", portfolio, target,
                    message="人工放行被闸门拦下，已回队")
                self._drain_decisions(db, portfolio)
                db.commit()
                return {"status": "blocked", "order_id": order_id}
            self._rec_live(
                "deferred_manual", "release", portfolio, target,
                message="人工放行顺延委托（重走完整闸门链）")
            self._drain_decisions(db, portfolio)
            db.commit()
            return {
                "status": "released",
                "order_id": order_id,
                "live_order_id": getattr(target, "_live_order_id", None),
            }
        finally:
            db.close()

    def abandon_deferred_order(self, order_id: int,
                               reason: Optional[str] = None) -> dict:
        """G1：人工放弃一条顺延委托（终态 canceled，写审计，不物理删除）。"""
        db = self._db_session_factory()
        try:
            row = db.get(LiveOrder, order_id)
            if row is None or row.live_session_id != self.session_id:
                raise LookupError("顺延委托不存在")
            if row.status != "deferred":
                raise ValueError("顺延委托状态为 %s，不可放弃" % row.status)
            target = None
            for order in self._signal_bar_deferred:
                if getattr(order, "_deferred_row_id", None) == row.id:
                    target = order
                    break
            if target is not None:
                with self._book_lock:
                    self._signal_bar_deferred = [
                        o for o in self._signal_bar_deferred if o is not target]
                target._deferred_row_id = None
            detail = (reason or "未填写原因").strip()[:200]
            row.status = "canceled"
            row.error_message = ("人工放弃：%s" % detail)[:500]
            db.commit()
            portfolio = None
            for p in self.portfolios:
                if p.portfolio_id == row.portfolio_strategy_id:
                    portfolio = p
                    break
            if target is not None and portfolio is not None:
                self._rec_live(
                    "deferred_manual", "abandon", portfolio, target,
                    message="人工放弃顺延委托：%s" % detail,
                    bar_time=self.ctx.clock())
                self._drain_decisions(db, portfolio)
                db.commit()
            else:
                self._recorder.record(
                    gate="deferred_manual", layer="live_gate", action="abandon",
                    portfolio_id=row.portfolio_strategy_id,
                    strategy_id=row.strategy_id,
                    stock_code=row.stock_code, bar_time=self.ctx.clock(),
                    message="人工放弃顺延委托：%s" % detail,
                )
            logger.info("[deferred] abandoned id=%s reason=%s (session %s)",
                        order_id, detail, self.session_id)
            return {"status": "abandoned", "order_id": order_id,
                    "reason": detail}
        finally:
            db.close()

    def _expire_approvals(self, db: Session) -> int:
        """超时审批单转 expired（主循环调用；整批一条日志，不刷屏）。"""
        now = self.ctx.clock()
        try:
            rows = (
                db.query(LiveApprovalQueue)
                .filter(LiveApprovalQueue.live_session_id == self.session_id,
                        LiveApprovalQueue.status == "pending",
                        LiveApprovalQueue.expires_at < now)
                .all()
            )
            if not rows:
                return 0
            for row in rows:
                row.status = "expired"
                row.reason = "超过审批时限"
                row.decided_at = now
            db.commit()
            logger.warning("[approval] %d 条审批单超时失效（session %s）",
                           len(rows), self.session_id)
            return len(rows)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("[approval] 超时清理失败（session %s）", self.session_id)
            return 0

    def _drop_pending_approvals(self) -> None:
        """停止会话：清空待批队列（dropped），重启不重放。"""
        if self._db_session_factory is None:  # 单测/无库实例（stop 不受影响）
            return
        db = self._db_session_factory()
        if db is None:  # 测试里 factory 是 Mock → 返回 None，不做队列清理
            return
        try:
            rows = (
                db.query(LiveApprovalQueue)
                .filter_by(live_session_id=self.session_id, status="pending")
                .all()
            )
            if not rows:
                return
            now = self.ctx.clock()
            for row in rows:
                row.status = "dropped"
                row.reason = "会话已停止，未审批单作废"
                row.decided_at = now
            db.commit()
            logger.warning("[approval] 停止会话：%d 条未审批单作废（session %s）",
                           len(rows), self.session_id)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("[approval] 停止清理失败（session %s）", self.session_id)
        finally:
            db.close()

    def _count_pending_approvals(self) -> int:
        if self._db_session_factory is None:
            return 0
        db = self._db_session_factory()
        try:
            return (
                db.query(LiveApprovalQueue)
                .filter_by(live_session_id=self.session_id, status="pending")
                .count()
            )
        except Exception:  # noqa: BLE001
            return 0
        finally:
            db.close()

    # ------------------------------------------------------- I1 人工补单 / 强平
    def _manual_ctx(self, portfolio: Portfolio,
                    strategy_id: Optional[int] = None):
        """人工操作归因的策略上下文：显式 strategy_id 优先，否则组合内第一个策略。"""
        if strategy_id is not None:
            ctx = portfolio.find_strategy(int(strategy_id))
            if ctx is None:
                raise ManualActionError(
                    "strategy_id=%s 不属于组合 %s" % (strategy_id, portfolio.portfolio_id))
            return ctx
        strategies = list(getattr(portfolio, "strategies", None) or [])
        if not strategies:
            raise ManualActionError(
                "组合 %s 内没有可用策略，无法归因人工单" % portfolio.portfolio_id, 409)
        return strategies[0]

    def _manual_throttle(self, key: str) -> None:
        """同名人工操作最小间隔（`manual_action_min_interval_ms`，<=0 不限制）。"""
        interval_ms = int(self._approval_cfg().get("min_interval_ms") or 0)
        if interval_ms <= 0:
            return
        now = time.monotonic()
        last = self._manual_last_at.get(key)
        if last is not None and (now - last) * 1000.0 < interval_ms:
            raise ManualActionError(
                "人工操作过于频繁（同一操作最小间隔 %d ms），请稍后重试" % interval_ms, 429)
        self._manual_last_at[key] = now

    def _manual_price(self, portfolio: Portfolio, code: str,
                      price, trade_type: TradeType) -> Decimal:
        """人工单价格：显式价格优先；缺省取最后已知价（持仓/快照），都缺则拒绝。"""
        if price is not None:
            try:
                px = Decimal(str(price))
            except (ArithmeticError, TypeError, ValueError):
                raise ManualActionError("price 非法：%r" % (price,))
            if not px.is_finite() or px <= 0:
                raise ManualActionError("price 必须为正数：%r" % (price,))
            return px
        ctx = None
        for strategy in getattr(portfolio, "strategies", None) or []:
            pos = (getattr(strategy, "positions", None) or {}).get(code)
            if pos is not None:
                ctx = strategy
                break
        px = portfolio._resolve_price(code, pos if ctx is not None else None) \
            if hasattr(portfolio, "_resolve_price") else None
        if px is None or px <= 0:
            raise ManualActionError("缺少 %s 的可用价格，请显式传 price" % code)
        return Decimal(px)

    def _record_manual_action(
        self, *, action_type: str, portfolio_id: int,
        stock_code: Optional[str] = None, trade_type: Optional[str] = None,
        quantity: Optional[int] = None, price: Optional[Decimal] = None,
        result: str = "accepted", live_order_id: Optional[int] = None,
        cash_delta: Optional[Decimal] = None, reason: Optional[str] = None,
    ) -> None:
        """写 `live_manual_actions` 审计行（含被拦下的尝试）；失败只告警。"""
        db = self._db_session_factory()
        try:
            db.add(LiveManualAction(
                live_session_id=self.session_id,
                portfolio_strategy_id=portfolio_id,
                action_type=action_type,
                stock_code=stock_code,
                trade_type=(trade_type.value if isinstance(trade_type, TradeType)
                            else trade_type),
                quantity=quantity,
                price=price,
                result=result,
                live_order_id=live_order_id,
                cash_delta=cash_delta,
                reason=(str(reason)[:200] if reason else None),
            ))
            db.commit()
        except Exception:  # noqa: BLE001 — 审计失败绝不改变交易结果
            db.rollback()
            logger.warning("live_manual_actions 写入失败 action=%s (session %s)",
                           action_type, self.session_id, exc_info=True)
        finally:
            db.close()

    def _record_manual_overdraft(self, db, code: str, *, need: Decimal,
                                 cash: Decimal, amount: Decimal,
                                 comm: Decimal) -> None:
        """补录成交透支放行：落现金差异事件（gate=cash_diff / action=overdraft）。

        透支只是「记账口径」，不会从柜台扣钱；差额最终由每日对账暴露，故这里
        必须留一条可检索的事件，避免事后只能从台账推断（2026-11-30）。
        """
        msg = ("手工成交透支放行（已显式确认）：%s 买入需要 %s"
               "（成交额 %s + 手续费 %s），虚拟可用现金 %s，透支 %s；"
               "差额将进入现金差异对账"
               % (code, need, amount, comm, cash, need - cash))
        try:
            db.add(LiveDecisionEvent(
                live_session_id=self.session_id, gate="cash_diff", layer="finance",
                action="overdraft", stock_code=code,
                param_name="allow_overdraft", message=msg[:200]))
            db.commit()
        except Exception:  # noqa: BLE001 — 台账/事件失败不得阻断已确认的入账
            db.rollback()
            logger.warning("manual trade overdraft event persist failed", exc_info=True)
        self._emit("risk", {"gate": "cash_diff", "action": "overdraft",
                            "rule": "manual_trade", "message": msg})

    def submit_manual_trade(self, portfolio_id: int, stock_code: str,
                            trade_type, quantity: int, price=None,
                            strategy_id: Optional[int] = None,
                            commission=None,
                            note: Optional[str] = None,
                            confirm: bool = False,
                            allow_overdraft: bool = False) -> dict:
        """I4 手工成交录入：柜台已成交（电话/其他终端），把成交补进虚拟账本。

        与 I1 人工补单不同：**不经过桥、不占审批、不做闸门检查**——成交已经发生，
        这里只是把既成事实落成 `live_orders(order_type='manual', status='filled')`
        + `live_trades`，再走与真实成交回报完全相同的 `_apply_filled_trade`
        （持仓/现金/成本/风控冷静期/策略归因一次到位）。

        开放范围（2026-11-30）：`manual` 与 `auto` 会话都可用；auto 必须
        ``confirm=True`` 二次确认，并额外落 `manual_trade_recorded` 决策事件。
        卖出要求虚拟持仓足额；买入按虚拟可用现金校验，超现金必须
        ``allow_overdraft=True``（差额落 cash_diff 事件）；手续费必填（API 层强制），
        以免现金差异进对账。

        记账段（落库 + _apply_filled_trade）持 ``_book_lock``（2026-11-28 审计
        修复）：HTTP 线程直调原实现与持锁的 deals 回填池真并发——违反「跨池
        记账一律 _book_lock」的自定约束。
        """
        mode = (self.execution_mode or "").strip().lower()
        if mode not in ("manual", "auto"):
            raise ManualActionError(
                "手工成交录入仅在 execution_mode=manual 或 auto 的会话可用"
                "（当前 %s）" % (self.execution_mode or "未知"), 409)
        if mode == "auto" and not confirm:
            raise ManualActionError(
                "auto 会话补录成交会直接写实盘账本、占 max_positions 名额并让策略"
                "认定该票已持有；它只记账、不经柜台、不做买入闸门检查。"
                "确需补录请显式确认（confirm=true）", 400)
        portfolio = self._approval_portfolio(portfolio_id)
        if portfolio is None:
            raise ManualActionError("组合 %s 不在本会话运行实例中" % portfolio_id, 409)
        code = str(stock_code or "").strip().upper()
        if not code:
            raise ManualActionError("stock_code 不能为空")
        try:
            tt = TradeType(str(trade_type or "").strip().upper())
        except ValueError:
            raise ManualActionError("trade_type 仅支持 BUY/SELL")
        try:
            qty = int(quantity or 0)
        except (TypeError, ValueError):
            raise ManualActionError("quantity 非法：%r" % (quantity,))
        if qty <= 0:
            raise ManualActionError("quantity 必须为正整数")
        ctx = self._manual_ctx(portfolio, strategy_id)
        px = self._manual_price(portfolio, code, price, tt)
        try:
            comm = Decimal(str(commission)) if commission is not None \
                else Decimal("0")
        except (ArithmeticError, TypeError, ValueError):
            raise ManualActionError("commission 非法：%r" % (commission,))
        if not comm.is_finite() or comm < 0:
            raise ManualActionError("commission 不能为负数")
        pos = (getattr(ctx, "positions", None) or {}).get(code)
        held = int(getattr(pos, "quantity", 0) or 0) if pos is not None else 0
        if tt == TradeType.SELL and held <= 0:
            raise ManualActionError(
                "%s 无虚拟持仓，不能录入手工卖出（外部仓请先纳入管理）" % code, 409)
        if tt == TradeType.SELL and qty > held:
            raise ManualActionError(
                "卖出 %s 股超过虚拟持仓 %s 股（%s）" % (qty, held, code))
        if tt == TradeType.BUY:
            signal_type = SignalType.ADD if held > 0 else SignalType.OPEN
        else:
            signal_type = SignalType.CLOSE if qty >= held else SignalType.REDUCE

        amount = (px * Decimal(qty)).quantize(Decimal("0.01"))
        now = self.ctx.clock()
        remark = "手工成交录入" + ("：" + str(note) if note else "")
        db = self._db_session_factory()
        if db is None:
            raise ManualActionError("会话未绑定数据库，无法录入手工成交", 503)
        try:
            overdraft = False
            if tt == TradeType.BUY:
                # 按虚拟可用现金校验（2026-11-30）：补录成交虽不走柜台，但会改虚拟账本；
                # 超现金必须显式 allow_overdraft，并把差额落成现金差异事件。
                cash = Decimal(str(
                    getattr(getattr(portfolio, "account", None), "cash", 0) or 0))
                need = amount + comm
                if need > cash:
                    if not allow_overdraft:
                        raise ManualActionError(
                            "虚拟可用现金不足：需要 %s（成交额 %s + 手续费 %s），"
                            "当前可用 %s；请调小数量或先做现金改账。如确需透支，"
                            "请显式勾选「允许透支」后重试（差额会进现金差异对账）"
                            % (need, amount, comm, cash), 400)
                    overdraft = True
                    self._record_manual_overdraft(
                        db, code, need=need, cash=cash, amount=amount, comm=comm)
            live_order = LiveOrder(
                live_session_id=self.session_id,
                portfolio_strategy_id=portfolio.portfolio_id,
                strategy_id=ctx.strategy_id,
                stock_code=code,
                trade_type=tt.value,
                order_type="manual",
                price=px,
                quantity=qty,
                filled_quantity=qty,
                filled_price=px,
                status="filled",
                signal_name=remark[:50],
                signal_type=signal_type.value,
                bar_time=now,
            )
            db.add(live_order)
            db.commit()
            db.refresh(live_order)

            trade = LiveTrade(
                live_session_id=self.session_id,
                live_order_id=live_order.id,
                portfolio_strategy_id=portfolio.portfolio_id,
                strategy_id=ctx.strategy_id,
                stock_code=code,
                trade_type=tt.value,
                price=px,
                quantity=qty,
                amount=amount,
                commission=comm,
                stamp_duty=Decimal("0"),
                trade_time=now,
            )
            db.add(trade)
            db.commit()
            db.refresh(trade)

            # 记账段持 _book_lock（2026-11-28 审计修复：与 deals 回填池互斥）
            with self._book_lock:
                self._apply_filled_trade(live_order, px, qty, amount, comm)
            flags = []
            if mode == "auto":
                flags.append("auto 会话补录（仅记账、未走柜台）")
            if overdraft:
                flags.append("透支放行（差额进现金差异对账）")
            audit_reason = "；".join(
                [str(note).strip()] + flags if note else flags)
            self._record_manual_action(
                action_type="manual_trade", portfolio_id=portfolio.portfolio_id,
                stock_code=code, trade_type=tt, quantity=qty, price=px,
                live_order_id=live_order.id,
                cash_delta=(-amount - comm if tt == TradeType.BUY
                            else amount - comm),
                reason=audit_reason or None,
            )
            if mode == "auto":
                # 审计双落（2026-11-30）：台账之外再落一条决策事件，页面「决策事件」
                # 可直接检索；写明只记账、占名额、策略视为已持有。
                try:
                    db.add(LiveDecisionEvent(
                        live_session_id=self.session_id,
                        gate="manual_trade_recorded", layer="live_gate",
                        action="record", stock_code=code,
                        message=("auto 会话补录成交（仅记账、未走柜台）：%s %s %s 股 @ %s，"
                                 "手续费 %s；该票计入平台仓、占 max_positions 名额，"
                                 "策略按已持有处理" % (code, tt.value, qty, px, comm))[:200],
                    ))
                    db.commit()
                except Exception:  # noqa: BLE001 — 审计失败不影响已入账成交
                    db.rollback()
                    logger.warning("manual trade record event persist failed",
                                   exc_info=True)
            logger.info(
                "[manual-trade] %s %s %s @ %s (order=%s trade=%s session=%s)",
                tt.value, qty, code, px, live_order.id, trade.id, self.session_id)
            return {
                "status": "filled",
                "live_order_id": live_order.id,
                "trade_id": trade.id,
                "stock_code": code,
                "trade_type": tt.value,
                "quantity": qty,
                "price": str(px),
                "amount": str(amount),
                "commission": str(comm),
                "signal_type": signal_type.value,
            }
        except ManualActionError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("[manual-trade] 落库失败 (session %s)", self.session_id)
            raise ManualActionError("手工成交落库失败", 500)
        finally:
            db.close()

    def submit_manual_order(self, portfolio_id: int, stock_code: str,
                            trade_type, quantity: int,
                            price=None, strategy_id: Optional[int] = None,
                            note: Optional[str] = None) -> dict:
        """I1 人工补单：走与策略单相同的提交链（闸门/去重/资金/T+1 全生效）。

        仅在 `execution_mode=manual` 的会话开放（半自动会话的「人工补一手」）；
        单笔金额上限 `tq_trade.manual_order_max_amount`（<=0 不限），同名操作
        最小间隔 `tq_trade.manual_action_min_interval_ms`。人工单不参与
        bought_today 信号级排重、不让价（`_manual_order` 标记）。
        """
        if not self._is_manual_mode():
            raise ManualActionError(
                "人工补单仅在 execution_mode=manual 的会话可用", 409)
        portfolio = self._approval_portfolio(portfolio_id)
        if portfolio is None:
            raise ManualActionError("组合 %s 不在本会话运行实例中" % portfolio_id, 409)
        code = str(stock_code or "").strip().upper()
        if not code:
            raise ManualActionError("stock_code 不能为空")
        try:
            tt = TradeType(str(trade_type or "").strip().upper())
        except ValueError:
            raise ManualActionError("trade_type 仅支持 BUY/SELL")
        try:
            qty = int(quantity or 0)
        except (TypeError, ValueError):
            raise ManualActionError("quantity 非法：%r" % (quantity,))
        if qty <= 0:
            raise ManualActionError("quantity 必须为正整数")
        ctx = self._manual_ctx(portfolio, strategy_id)
        px = self._manual_price(portfolio, code, price, tt)
        max_amount = self._approval_cfg()["manual_max_amount"]
        if max_amount > 0 and px * Decimal(qty) > max_amount:
            self._record_manual_action(
                action_type="manual_order", portfolio_id=portfolio_id,
                stock_code=code, trade_type=tt, quantity=qty, price=px,
                result="rejected",
                reason="单笔金额 %s 超过上限 %s" % (px * Decimal(qty), max_amount))
            raise ManualActionError(
                "人工单金额 %s 超过上限 %s（tq_trade.manual_order_max_amount）"
                % (px * Decimal(qty), max_amount), 400)
        self._manual_throttle("order:%s" % portfolio_id)
        order = OrderEvent(
            strategy_id=ctx.strategy_id,
            portfolio_id=portfolio_id,
            stock_code=code,
            trade_type=tt,
            signal_type=(SignalType.CLOSE if tt == TradeType.SELL
                         else SignalType.OPEN),
            quantity=qty,
            price=px,
            bar_time=self.ctx.clock(),
            signal_name="manual",
            period=None,
        )
        order._manual_order = True
        db = self._db_session_factory()
        try:
            self._submit_one_order(db, portfolio, order, period=None,
                                   emit_signal=False)
        except ManualActionError:
            raise
        except Exception as exc:  # noqa: BLE001 — 交给路由层转 500
            self._record_manual_action(
                action_type="manual_order", portfolio_id=portfolio_id,
                stock_code=code, trade_type=tt, quantity=qty, price=px,
                result="rejected", reason="提交异常: %s: %s"
                % (type(exc).__name__, exc))
            raise
        finally:
            db.close()
        order_id = getattr(order, "_live_order_id", None)
        status = "accepted" if order_id else "blocked"
        self._record_manual_action(
            action_type="manual_order", portfolio_id=portfolio_id,
            stock_code=code, trade_type=tt, quantity=qty, price=px,
            result=status, live_order_id=order_id,
            reason=(note if order_id else "提交链闸门拦截（详见决策事件）"))
        return {
            "status": status,
            "live_order_id": order_id,
            "stock_code": code,
            "trade_type": tt.value,
            "quantity": qty,
            "price": str(px),
            "strategy_id": ctx.strategy_id,
        }

    def force_close_position(self, portfolio_id: int, stock_code: str,
                             strategy_id: Optional[int] = None,
                             price=None, note: Optional[str] = None) -> dict:
        """I1 人工平仓：按虚拟持仓全额生成 SELL CLOSE 单（T+1 由提交链收窄）。

        `live_sell_scope=platform_only` 下纯外部仓（platform_quantity<=0）拒绝——
        与策略卖单同一口径，人工也不能绕过该配置（要卖请先改配置或在柜台操作）。
        """
        portfolio = self._approval_portfolio(portfolio_id)
        if portfolio is None:
            raise ManualActionError("组合 %s 不在本会话运行实例中" % portfolio_id, 409)
        code = str(stock_code or "").strip().upper()
        if not code:
            raise ManualActionError("stock_code 不能为空")
        ctx = self._manual_ctx(portfolio, strategy_id)
        pos = (getattr(ctx, "positions", None) or {}).get(code)
        if pos is None or int(getattr(pos, "quantity", 0) or 0) <= 0:
            self._record_manual_action(
                action_type="force_close", portfolio_id=portfolio_id,
                stock_code=code, trade_type="SELL", quantity=0,
                result="rejected", reason="该组合策略无持仓")
            raise ManualActionError(
                "组合 %s 策略 %s 无 %s 持仓" % (portfolio_id, ctx.strategy_id, code), 409)
        if (getattr(portfolio, "sell_scope", "platform_only") == "platform_only"
                and int(getattr(pos, "platform_quantity", 0) or 0) <= 0):
            authorized = code in (getattr(portfolio, "sell_scope_authorized", set()) or set())
            if not authorized:
                self._record_manual_action(
                    action_type="force_close", portfolio_id=portfolio_id,
                    stock_code=code, trade_type="SELL", quantity=int(pos.quantity),
                    result="blocked",
                    reason="live_sell_scope=platform_only：平台仓 0 且未授权代卖")
                raise ManualActionError(
                    "live_sell_scope=platform_only：%s 平台仓为 0 且未授权代卖；"
                    "请先在持仓行「代卖授权」放开后重试（或在柜台操作）" % code, 409)
            # 已授权代卖：按整仓可卖量放行（T+1/涨跌停/审批/时点等闸门仍由提交链收窄）
            logger.warning("人工平仓按代卖授权放行：%s（会话 %s，整仓 %s 股）",
                           code, self.session_id, int(pos.quantity))
        qty = int(pos.quantity)
        self._manual_throttle("close:%s:%s" % (portfolio_id, code))
        px = self._manual_price(portfolio, code, price, TradeType.SELL)
        order = OrderEvent(
            strategy_id=ctx.strategy_id,
            portfolio_id=portfolio_id,
            stock_code=code,
            trade_type=TradeType.SELL,
            signal_type=SignalType.CLOSE,
            quantity=qty,
            price=px,
            bar_time=self.ctx.clock(),
            signal_name="manual_close",
            period=None,
        )
        order._manual_order = True
        db = self._db_session_factory()
        try:
            self._submit_one_order(db, portfolio, order, period=None,
                                   emit_signal=False)
        except ManualActionError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._record_manual_action(
                action_type="force_close", portfolio_id=portfolio_id,
                stock_code=code, trade_type="SELL", quantity=qty, price=px,
                result="rejected", reason="提交异常: %s: %s"
                % (type(exc).__name__, exc))
            raise
        finally:
            db.close()
        order_id = getattr(order, "_live_order_id", None)
        status = "accepted" if order_id else "blocked"
        self._record_manual_action(
            action_type="force_close", portfolio_id=portfolio_id,
            stock_code=code, trade_type="SELL", quantity=qty, price=px,
            result=status, live_order_id=order_id,
            reason=(note if order_id else "提交链闸门拦截（详见决策事件）"))
        return {
            "status": status,
            "live_order_id": order_id,
            "stock_code": code,
            "quantity": qty,
            "price": str(px),
            "strategy_id": ctx.strategy_id,
        }

    # ------------------------------------------- C1/I2 差异台账 + 接受柜台口径
    def _diff_ledger_enabled(self) -> bool:
        """C1 差异台账开关（`tq_trade.reconciliation_ledger_enabled`）。

        P1-2（2026-11-24）：默认改为**开启**。现金差每天只发一条 SSE/外发，
        实际无人处置（2026-11-24 17:19 差 -1,555.54 仅告警）；落一行台账才能
        事后归因/闭环。写台账不改账，失败只告警，不影响主链；需要静默时仍可
        在配置里显式置 false。
        """
        try:
            cfg = load_config()
            tq = cfg.get("tq_trade", {}) if isinstance(cfg, dict) else {}
            return bool(tq.get("reconciliation_ledger_enabled", True)) \
                if isinstance(tq, dict) else False
        except Exception:  # noqa: BLE001 — 配置坏了不影响主链
            return False

    def _note_reconciliation_diff(
        self, diff_type: str, *, portfolio_id: Optional[int] = None,
        stock_code: Optional[str] = None, expected=None, actual=None,
        detail: Optional[str] = None,
    ) -> None:
        """把差异写进 `live_reconciliation_diffs`（默认关闭；失败只告警）。

        插入点在既有告警之后：告警口径不变，台账只是让差异「可闭环」而不是
        每天一条 SSE 之后没人管。
        """
        if not self._diff_ledger_enabled():
            return
        if self._db_session_factory is None:
            return
        ambient = _current_ambient_write_session()
        if ambient is not None:
            # 外层快照事务未提交：复用同连接（savepoint），不另开 session 自锁；
            # commit=False 只 flush，随外层 commit 一起落库。
            try:
                from ..services.live_service import record_reconciliation_diff
                with ambient.begin_nested():
                    record_reconciliation_diff(
                        ambient, self.session_id, diff_type,
                        portfolio_id=portfolio_id, stock_code=stock_code,
                        expected=expected, actual=actual, detail=detail,
                        commit=False)
            except Exception:  # noqa: BLE001
                logger.warning("差异台账写入失败 type=%s (session %s)",
                               diff_type, self.session_id, exc_info=True)
            return
        try:
            from ..services.live_service import record_reconciliation_diff
            db = self._db_session_factory()
            if db is None:
                return
            try:
                record_reconciliation_diff(
                    db, self.session_id, diff_type,
                    portfolio_id=portfolio_id, stock_code=stock_code,
                    expected=expected, actual=actual, detail=detail)
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            logger.warning("差异台账写入失败 type=%s (session %s)",
                           diff_type, self.session_id, exc_info=True)

    def accept_counter_truth(
        self, portfolio_id: int, stock_code: str, actual_qty: int,
        price=None, note: Optional[str] = None,
    ) -> Optional[dict]:
        """C1/I2「以柜台为准」：把虚拟持仓改到柜台量并同步内存 + 现金。

        落库走合成 `live_trades`（重启 recover 重放一致），内存按**同一笔成交**
        走 ``Position.apply_trade`` / ``Account.apply_trade`` / ``note_trade``，
        与回填路径完全同口径（不复用「直接赋值」的捷径，避免 avg_cost 漂移）。
        """
        portfolio = self._approval_portfolio(portfolio_id)
        if portfolio is None:
            return {"status": "error", "message": "组合不在本会话运行实例中"}
        code = str(stock_code or "").strip().upper()
        if not code:
            return {"status": "error", "message": "stock_code 不能为空"}
        try:
            actual = int(actual_qty)
        except (TypeError, ValueError):
            return {"status": "error", "message": "actual_qty 非法"}
        try:
            ctx = self._manual_ctx(portfolio)
        except ManualActionError as exc:
            return {"status": "error", "message": str(exc)}
        pos = (getattr(ctx, "positions", None) or {}).get(code)
        virtual = int(getattr(pos, "quantity", 0) or 0) if pos is not None else 0
        delta = actual - virtual
        if delta == 0:
            return {"status": "noop", "virtual": virtual, "actual": actual}
        px = self._manual_price(portfolio, code, price, TradeType.SELL)
        from ..services.live_service import adjust_position_virtual
        db = self._db_session_factory()
        if db is None:
            return {"status": "error", "message": "无数据库会话，无法落账"}
        try:
            data, error = adjust_position_virtual(
                db, self.session_id, portfolio_id, ctx.strategy_id, code,
                delta, px, note=(note or "接受柜台为准"))
        finally:
            db.close()
        if error is not None:
            return {"status": "error", "message": error}
        # 内存同步（与 recover 重放同一顺序：持仓 → 现金 → 冷静期/峰值记录）
        trade = TradeEvent(
            strategy_id=ctx.strategy_id,
            portfolio_id=portfolio_id,
            stock_code=code,
            trade_type=(TradeType.BUY if delta > 0 else TradeType.SELL),
            price=px,
            quantity=abs(delta),
            amount=px * Decimal(abs(delta)),
            commission=Decimal("0"),
            stamp_duty=Decimal("0"),
            trade_time=self.ctx.clock(),
            signal_type=None,
        )
        if pos is None:
            pos = Position(code)
            ctx.positions[code] = pos
        # 内存记账段持 _book_lock（2026-11-28 审计修复：与 deals 回填池互斥）
        with self._book_lock:
            applied = pos.apply_trade(trade)
            if applied < abs(delta):
                logger.warning(
                    "accept_counter_truth: 持仓改账按可应用量入账 %s < %s (%s)",
                    applied, abs(delta), code)
            if applied > 0:
                portfolio.account.apply_trade(trade.scaled_to(applied))
                portfolio.note_trade(trade.scaled_to(applied))
        self._record_manual_action(
            action_type="position_adjust", portfolio_id=portfolio_id,
            stock_code=code,
            trade_type=("BUY" if delta > 0 else "SELL"),
            quantity=abs(delta), price=px, result="applied",
            cash_delta=str(-(px * Decimal(abs(delta))) if delta > 0
                       else px * Decimal(abs(delta))),
            reason=(note or "接受柜台为准（差异台账）"))
        return {
            "status": "applied",
            "stock_code": code,
            "virtual_before": virtual,
            "actual": actual,
            "delta": delta,
            "price": str(px),
            "trade_id": (data or {}).get("trade_id"),
        }

    def _should_defer_order(
        self, portfolio: Portfolio, order: OrderEvent, post_close: bool = False
    ) -> bool:
        """B-1 未来函数闸门判定（提交链与批量资金分配共用同一口径）。

        日线级信号（signal_bar_date 非 None）在 signal_bar_date 当日及之前不提交；
        risk_timing=immediate（当日确认立即执行）跳过本闸门。post_close（15:05
        收盘落定轮次）无条件 defer——收盘后报单报不进交易所。
        """
        # 收盘后（bar_time/墙钟 ≥ 15:00）的分钟级信号：提交链已置
        # `_after_close_defer` 并写入 signal_bar_date，这里无条件 defer——否则
        # risk_timing=immediate 的策略会绕过闸门在 15:00 直接报单（必成待废单）。
        # 放行时 `bar_time` 已改写为次一交易日首根分钟 bar（> signal_bar_date），
        # 条件自然失效，不会把放行单再 defer 回去。
        if (getattr(order, "_after_close_defer", False)
                and order.signal_bar_date is not None
                and order.bar_time is not None
                and order.bar_time.date() <= order.signal_bar_date):
            return True
        # P1（2026-11-09）：post_close 判据前置——收盘落定轮次恒 defer，不受
        # signal_bar_date 是否为空（外部信号注入 / 风控单也可能走到这里）影响。
        if post_close:
            return True
        if order.signal_bar_date is None or order.bar_time is None:
            return False
        ctx = portfolio.find_strategy(order.strategy_id)
        if ctx is None:
            return False
        return (order.bar_time.date() <= order.signal_bar_date
                and getattr(ctx, "risk_timing", "next_day") != "immediate")

    @staticmethod
    def _order_submit_at(lo) -> Optional[datetime]:
        """在途单提交时刻的**上界**估计（上海 naive）；不可知 → None。

        内存标记 ``_submit_at``（提交路径写入，微秒精度）优先；recover /
        sync_pending_orders 重建的在途单没有该标记，回退 DB ``created_at``
        （SQLite CURRENT_TIMESTAMP=UTC naive，**秒精度、向下截断**）＋8h ＋1s
        上界，与 recover 补记 ``_submit_times`` 的换算同口径。取上界是为了只在
        「确定早于快照采集时刻」时跳过预留，同一秒内的单按未反映处理（保守）。
        """
        at = getattr(lo, "_submit_at", None)
        if isinstance(at, datetime):
            return at
        created = getattr(lo, "created_at", None)
        if isinstance(created, datetime):
            return created + timedelta(hours=8, seconds=1)
        return None

    def _reserved_buy_cash(self, portfolio_id: Optional[int] = None,
                           since: Optional[datetime] = None) -> Decimal:
        """在途 BUY 已占用的资金预留（挂单价 × **未成交**量）。

        ``portfolio_id=None`` → 会话级合计（多组合共享同一资金账户时，真实可用
        额度必须按会话统一扣减，否则各组合各自吃满整账户）。

        ``since`` 非 None 时只计**提交时间晚于该时刻**的在途单：柜台账户快照的
        「可用」在采集时已扣掉此前提交单的冻结，再扣一次会把真实额度系统性低估
        （2026-11-10 001311 实证：56,115 → 5,155.30，3500 股被压到 300 股）。
        提交时间不可知的单按「未反映」计入（保守，宁可少买不超买）。

        预留从 ``_pending_orders`` 派生而非独立台账：全成交/拒单/撤单把单移出
        ``_pending_orders`` → 预留自动释放；recover 后 ``sync_pending_orders``
        天然重建。只预留**未成交量**（quantity − filled_quantity）：部分成交已由
        apply_filled_trade 增量扣减虚拟现金，再按整笔预留会把已花掉的部分二次占用，
        partial 窗口里可用现金被系统性低估。
        ``_pending_orders`` 由主池/deals 池跨线程增删，遍历必须在 ``_book_lock`` 内。
        """
        total = Decimal("0")
        with self._book_lock:
            for lo in self._pending_orders.values():
                try:
                    trade_type = (lo.trade_type or "").lower()
                    if trade_type != "buy":
                        continue
                    if lo.status not in ("submitted", "partial"):
                        continue
                    # M2（2026-11-16 修）：柜台不可核（untraceable）的委托不占资金预留，
                    # 与同向委托闸（gate=inflight_sell 同口径）一致。这类单可能已在
                    # 柜台成交而平台无法确认，继续按未成交量预留会永久压低可用资金；
                    # 可核的 submitted/partial 仍照常占用（绝不放宽真实在途单）。
                    if str(getattr(lo, "error_message", None) or "").startswith(
                            _UNTRACEABLE_MARKER):
                        continue
                    if portfolio_id is not None and \
                            lo.portfolio_strategy_id != portfolio_id:
                        continue
                    if since is not None:
                        submitted_at = self._order_submit_at(lo)
                        if submitted_at is not None and submitted_at <= since:
                            # 提交早于/等于快照采集时刻 → 其冻结已反映在可用里
                            continue
                    qty = (int(lo.quantity or 0)
                           - int(getattr(lo, "filled_quantity", 0) or 0))
                    if qty <= 0 or lo.price is None:
                        continue
                    total += Decimal(str(lo.price)) * qty
                except DetachedInstanceError:
                    # 兜底：在途集合应只存已加载对象（order_machine.detach_loaded）。
                    # 残留 expired 实例时跳过该单并告警——绝不能因预留口径把整批
                    # 提交打断（2026-11-10 实证：此处的 DetachedInstanceError 直接
                    # 让 300286/300415 两笔 deferred 未提交）。
                    logger.warning(
                        "在途单属性不可读（detached+expired），资金预留跳过该单")
        return total

    def _capital_share(self, portfolio: Portfolio) -> Decimal:
        """该组合配置资金占全会话配置资金的比重（真实账户缩量分配口径）。

        分账不分池（2026-11-11 P1-①）：各组合虚拟现金独立（起账 = 各自配置资金），
        真实账户只作**合计总闸**；真实可用不足时按该比重缩量分配，避免「先到的
        组合吃满、后到的组合饿死」。真实账户足以覆盖全部配置资金时，本比重不构成
        额外约束（各组合仍受自身账本现金限制）。
        """
        total = Decimal("0")
        for p in self.portfolios:
            try:
                total += self._effective_capital(p)
            except Exception:  # noqa: BLE001
                continue
        if total <= 0:
            return Decimal("1")
        try:
            cap = self._effective_capital(portfolio)
            share = cap / total
        except Exception:  # noqa: BLE001
            return Decimal("1")
        return share if share > 0 else Decimal("0")

    def _effective_capital(self, portfolio: Portfolio) -> Decimal:
        """配置资金 + G1 借据净额（借入为 +、贷出为 −，下限 0）。

        强制关闭时净额恒为 0，与改动前口径一致。
        """
        try:
            base = portfolio.capital_base()
        except AttributeError:
            cap = getattr(portfolio, "initial_capital", None)
            if cap is None:
                cap = portfolio.account.initial_capital
            base = Decimal(str(cap))
        cap = base + self._capital_enforce_net(portfolio.portfolio_id)
        return cap if cap > 0 else Decimal("0")

    def _note_cash_share_scale(self, portfolio: Portfolio, real_cap: Decimal,
                               share: Decimal, shared_cap: Decimal) -> None:
        """真实账户可用不足、按配置资金占比缩量 → 每 (组合, 交易日) 记一条事件。"""
        today = now_shanghai().date()
        key = (portfolio.portfolio_id, today)
        if self._cash_share_scale_days.get(key) == today:
            return
        self._cash_share_scale_days[key] = today
        pct = (share * Decimal("100")).quantize(Decimal("0.01"))
        logger.warning(
            "真实账户可用 %s 不足，组合 %s 按配置资金占比 %s%% 缩量（上限 %s）",
            fmt_money(real_cap), portfolio.portfolio_id, pct, fmt_money(shared_cap))
        self._emit("risk", {
            "gate": "cash_share_scale",
            "rule": "real_account_insufficient",
            "action": "scale",
            "session_id": self.session_id,
            "portfolio_id": portfolio.portfolio_id,
            "param_value": str(pct),
            "final_qty": None,
            "message": ("真实账户可用 %s 不足覆盖全部组合配置资金，按配置资金占比 "
                        "%s%% 缩量分配（本组合本批上限 %s）"
                        % (fmt_money(real_cap), pct, fmt_money(shared_cap))),
        })

    def _buy_available_cash(self, portfolio: Portfolio) -> Decimal:
        """BUY 可用现金 = min(账本现金 − 本组合预留, 真实侧额度)。

        账本现金只在成交回填时扣减（submitted 阶段 apply=False），已提交未成交的
        BUY 不占账本余额，必须显式预留；真实可用快照在 bar 内可能滞后（5/60s
        刷新），不能反映本轮刚提交的单，故用「账本 − 预留」这条自记账口径兜住
        同 bar 内与跨 bar 的未成交占用。

        真实侧额度：多组合会话共享同一柜台资金账户，真实账户只作**合计总闸**
        （分账不分池，P1-①）——
          * 桥账户快照可用 → 扣「提交时间晚于快照 captured_at」的会话级在途预留；
            快照采集时间不可知时退回保守全额扣减（2026-11-10 001311 实证：快照
            可用本身已含采集前提交单的冻结，再全额扣一次会把额度系统性低估）；
          * 快照不可用但会话配置了 `live_capital`（真实账户总资产）→ 以它为兜底
            上限（×0.98 缓冲），同样扣会话级在途预留；
          * 两者都没有 → 只受账本现金约束（旧行为）。
        真实侧额度再按**该组合配置资金占全会话配置资金的比重**切分：真实账户
        缩水时各组合等比缩量（不按先到先得吃满），并记 `cash_share_scale` 事件。

        G1（默认关）：绑定拼盘且会话开关打开时，再叠加借据净额（借入 + /
        贷出 −）；借据按未归还余额实时计算，kill switch 释放后立即归零。

        G2（问题 L，2026-12-23）：``capital_enforce_mode`` 决定阻断强度——默认
        ``warn``（只告警不阻断），``block`` 才在对账失败（(2)(3)(4)(6)）期间返回 0
        停止新增买入，``off`` 连对账都不跑；不撤单、不强平，下一轮对账通过后自动恢复。
        """
        if (self._capital_enforce_enabled and self._capital_reconcile_block
                and getattr(self, "_capital_enforce_mode", "warn") == "block"):
            return Decimal("0")
        avail = (portfolio.account.cash
                 - self._reserved_buy_cash(portfolio.portfolio_id)
                 # G1：拼盘借据净额（借入 + / 贷出 −）；强制关闭时为 0
                 + self._capital_enforce_net(portfolio.portfolio_id))
        if avail < 0:
            avail = Decimal("0")
        real_cap: Optional[Decimal] = None
        if self._latest_account_cash is not None:
            if self._latest_account_cash_at is None:
                # 保守口径：不知道快照何时采的 → 全部在途预留都扣（宁可少买不超买）
                if not self._conservative_reserve_logged:
                    self._conservative_reserve_logged = True
                    logger.warning(
                        "资金闸门：账户快照采集时间不可知，真实侧在途预留按保守口径"
                        "全额扣减（宁可少买不超买，session %s）", self.session_id)
                reserved = self._reserved_buy_cash()
            else:
                reserved = self._reserved_buy_cash(since=self._latest_account_cash_at)
            real_cap = (self._latest_account_cash * Decimal("0.98")
                        - reserved).quantize(Decimal("0.01"))
        elif self._account_total_capital is not None:
            # 桥快照不可用 → 会话配置的账户总资产作真实侧兜底总闸
            real_cap = (self._account_total_capital * Decimal("0.98")
                        - self._reserved_buy_cash()).quantize(Decimal("0.01"))
        if real_cap is not None:
            if real_cap < 0:
                real_cap = Decimal("0")
            share = self._capital_share(portfolio)
            shared_cap = (real_cap * share).quantize(Decimal("0.01"))
            if shared_cap < avail:
                self._note_cash_share_scale(portfolio, real_cap, share, shared_cap)
                avail = shared_cap
        return avail

    def _deferred_buy_committed(self, portfolio_id: int,
                                exclude: Optional[OrderEvent] = None) -> Decimal:
        """顺延队列里本组合买单已占用的资金（price × quantity 合计）。

        顺延单没有提交到柜台，不占 ``_pending_orders`` 的资金预留；若不在放行前
        逐笔扣减，收盘后同一轮 10+ 个信号会各自按「比例 × 策略资金」排队，金额
        总和远超账户可用现金（2026-12-01 实证：10 笔 15.97 万 vs 可用 9.9 万）。
        """
        total = Decimal("0")
        with self._book_lock:
            for o in self._signal_bar_deferred:
                if o is exclude:
                    continue
                if getattr(o, "portfolio_id", None) != portfolio_id:
                    continue
                if getattr(o, "trade_type", None) != TradeType.BUY:
                    continue
                # 待资金释放的单尚未报出，不占真实可用现金；若也计入占用，
                # 后面 14 只会互相把额度压到 0，永远等不到卖出回款。
                if getattr(o, "_awaiting_fund_release", False):
                    continue
                price = getattr(o, "price", None)
                qty = int(getattr(o, "quantity", 0) or 0)
                if price is None or price <= 0 or qty <= 0:
                    continue
                total += Decimal(str(price)) * Decimal(qty)
        return total

    def _deferred_buy_available(self, portfolio: Portfolio,
                                exclude: Optional[OrderEvent] = None) -> Decimal:
        """顺延买单可用现金 = 账户可用现金 − 已在队列的顺延买单占用。"""
        avail = (self._buy_available_cash(portfolio)
                 - self._deferred_buy_committed(portfolio.portfolio_id, exclude))
        return avail if avail > 0 else Decimal("0")

    def _gate_deferred_buy_cash(self, portfolio: Portfolio,
                                order: OrderEvent) -> bool:
        """顺延买单的资金闸（建单时逐笔扣减，True=可入队）。

        口径与 ``_allocate_batch_buys`` 一致：目标份额 = ``single_open_ratio ×
        策略资金``（未取整）。资金足够则正常入队；不足则**不再丢弃、也不缩量**，
        全部入队并标 ``_awaiting_fund_release``，由开盘后的资金释放补放机制按
        信号顺序逐只等待（可用 ≥ 目标 × 1.05 才报全尺寸）；09:35 起尾段若仍无
        单能全尺寸，才按 80% 门槛缩量到整手兜底，09:40 硬截止。这样卖出回款后
        能继续买入，优先保持实盘每只仓位与回测一致，尾段再兼顾资金利用率。
        顺延单放行时仍会按「当时的可用现金」再复核一次，两处都不放宽。
        """
        if order.trade_type != TradeType.BUY:
            return True
        price = getattr(order, "price", None)
        qty = int(getattr(order, "quantity", 0) or 0)
        if price is None or price <= 0 or qty <= 0:
            order._submit_reason = "顺延买单价格/数量无效"
            order._submit_outcome = _SUBMIT_BLOCKED
            return False
        need = Decimal(str(price)) * Decimal(qty)
        avail = self._deferred_buy_available(portfolio)
        if need <= avail:
            return True
        target = self._order_target_share(portfolio, order) or need
        shortfall = (need - avail).quantize(Decimal("0.01"))
        # 资金不足：整笔进队列但标「待资金释放后放行」，不缩量、不丢弃。
        # 不占顺延资金额度（_deferred_buy_committed 跳过该标记），因此后面的单
        # 都能留在队列；卖出回款后由 30s 轮询按信号顺序逐只补放。
        order._awaiting_fund_release = True
        msg = ("待资金释放后放行：目标份额 %s（%d 股 @%s），当前顺延可用 %s，"
               "差 %s；卖出回款且可用 ≥ 目标×%s 后于 09:40 前补报"
               % (fmt_money(target), qty, fmt_price(price), fmt_money(avail),
                  fmt_money(shortfall), self._fund_release_buffer))
        self._rec_live(
            "awaiting_fund_release", "defer", portfolio, order,
            message=msg, requested_qty=qty, final_qty=0,
            param_name="cash", param_value=float(avail),
        )
        order._submit_reason = "待资金释放后放行（差 %s）" % fmt_money(shortfall)
        order._submit_outcome = _SUBMIT_DEFERRED
        logger.info("%s（session %s）", msg, self.session_id)
        return True

    def _order_target_share(
        self, portfolio: Portfolio, order: OrderEvent,
    ) -> Optional[Decimal]:
        """该单的「目标份额」金额（组合口径）：比例 × 策略资金。

        与 ``Portfolio._signal_to_order`` 的 OPEN 定量公式同源
        （``single_open_ratio × strategy_fund / close``），故这里乘回价格就是
        信号当时的完整目标仓位金额（未取整）。ADD 用 ``add_position_ratio``。
        取不到 ctx / 资金时返回 None，调用方退回「本单目标金额」当参照。
        """
        try:
            eqw_target = getattr(order, "_eqw_target_amount", None)
            if eqw_target is not None:
                # 等权模式：目标份额由执行批次按「可用现金 ÷ N」动态给出，
                # 不再回落到 single_open_ratio × 策略资金。
                target = Decimal(str(eqw_target))
                return target if target > 0 else None
            ctx = portfolio.find_strategy(order.strategy_id)
            if ctx is None:
                return None
            ratio = ctx.single_open_ratio
            if order.signal_type == SignalType.ADD:
                ratio = ctx.add_position_ratio
            share = Decimal(str(ratio)) * portfolio._strategy_fund(ctx)
            return share if share > 0 else None
        except Exception:  # noqa: BLE001 — 参照失败不得阻断下单
            return None

    def _allocate_batch_buys(
        self, portfolio: Portfolio, orders: List[OrderEvent],
        post_close: bool = False,
    ) -> List[OrderEvent]:
        """同 bar 同组合买单：按「目标份额」整手逐笔下单，资金不足则整笔跳过。

        口径（2026-11-16 资金基准对齐，**覆盖旧的按可用等比例瓜分**）：
          * 每笔目标量来自信号生成时的「比例 × 策略资金」（已整手），回测/实盘
            同源；目标份额金额 = ``_order_target_share``（未取整的理论仓位）。
          * 按信号产生顺序（bar_time + 拆单 seq，稳定排序）逐笔检查剩余可用：
            实际可买金额 < 目标份额 × ``_MIN_FILL_RATIO``（80%）→ 整笔跳过并记
            ``insufficient_cash/skip`` 事件（含目标份额/可用/可买/比例）；
            否则按可买额取整手提交，**不做等比缩量**。
          * deferred 单不参与（其额度以放行 bar 为准）；放行后同走本方法。
        目的：实盘每只仓位规模与回测一致（组合总资产 × single_open_ratio），
        而非按可用资金把每只稀释成小仓（那样两端收益不可比）。卖出释放资金只让
        「更多只买得满」，不抬高单只份额。

        2026-12-01 明确取舍：**不引入「按可用现金实时定量」开关**——保留本方法的
        80% 门槛与「按可用额向下缩量」，分母恒为总资产口径的策略资金；要改变仓位
        规模只能改资金基准（reset_baseline）。另：基准变更**不重算**已生成的顺延单
        （数量在信号生成时锁定），需人工放弃或重跑。
        """
        candidates = [
            o for o in (orders or [])
            if o.trade_type == TradeType.BUY
            and not self._should_defer_order(
                portfolio, o, post_close=post_close)
            and o.price is not None and o.price > 0
            and int(o.quantity or 0) > 0
        ]
        if not candidates:
            return orders
        avail = self._buy_available_cash(portfolio)
        # 组合级护栏（仅实盘接线）：分母 = 组合总资产（现金 + 持仓市值）。
        # 阈值 None/0 = 不设限 → caps 直接返回原 qty（行为与接线前一致）。
        equity = self._allocation_equity(portfolio)
        skipped: set = set()
        # 等权模式（2026-12-23，默认关）：开启该模式的策略按「可用现金 ÷ N」定量，
        # 其余策略保持原 80% 门槛逐笔审批（关闭时本分支不进入，逐字不变）。
        eqw_groups: dict = {}
        legacy: List[OrderEvent] = []
        for o in candidates:
            ctx = portfolio.find_strategy(o.strategy_id)
            if ctx is not None and getattr(
                    ctx, "unlimited_equal_weight_enabled", False):
                eqw_groups.setdefault(ctx.strategy_id, []).append(o)
            else:
                legacy.append(o)
        eqw_committed = Decimal("0")
        if eqw_groups:
            eqw_committed = self._allocate_equal_weight_batches(
                portfolio, eqw_groups, avail, equity, skipped)
        legacy_avail = avail - eqw_committed
        if legacy_avail < 0:
            legacy_avail = Decimal("0")
        if not legacy:
            return [o for o in orders if id(o) not in skipped]
        # 资金审批内核与回测多组合共享（N1，2026-11-18）：顺序（bar_time + 拆单
        # seq，稳定排序）、80% 门槛、不做等比缩量、caps 回调顺序全部由
        # ``cash_allocator`` 唯一实现，本方法只负责事件记录与过滤。
        decisions = allocate_batch_buys(
            legacy, legacy_avail,
            lot_of=lambda code: self._engine._lot(code),
            target_share_of=lambda o: self._order_target_share(portfolio, o),
            caps=lambda o, qty, avail_now, pending: self._apply_allocation_caps(
                portfolio, o, qty, avail_now, equity,
                self._engine._lot(o.stock_code), pending),
            sort_key=lambda o: (o.bar_time or datetime.min,
                                self._bar_mark_seq(o)),
        )
        for decision in decisions:
            if decision.accepted:
                continue
            skipped.add(id(decision.order))
            # P0-1（2026-11-24）：批量资金分配跳过的单从未调用 dispatcher，不可能
            # 重复成交；标记可重试，放行单在收口时回 deferred 而不是判死 canceled。
            # 具体原因写进 _submit_reason，供收口事件回显（不再只剩一句「闸门拦截」）。
            decision.order._safe_to_retry = True
            if decision.reason == REASON_INSUFFICIENT_CASH:
                decision.order._submit_reason = (
                    "资金不足跳过（低于目标份额 %d%% 门槛）" % int(_MIN_FILL_RATIO * 100))
            else:
                decision.order._submit_reason = (
                    "资金分配跳过（%s）" % (decision.reason or "cap"))
            if decision.reason != REASON_INSUFFICIENT_CASH:
                continue
            o = decision.order
            target_share = decision.target_share
            affordable = decision.available_before
            pct = ((affordable / target_share) * Decimal("100")).quantize(
                Decimal("0.01")) if target_share > 0 else Decimal("0")
            self._recorder.record(
                gate="insufficient_cash", layer="live_gate",
                action="skip",
                portfolio_id=portfolio.portfolio_id,
                strategy_id=o.strategy_id,
                stock_code=o.stock_code,
                bar_time=o.bar_time,
                param_name="single_open_ratio",
                param_value=float(target_share),
                actual_value=float(affordable),
                requested_qty=decision.original_qty,
                final_qty=0,
                message=("资金不足跳过：目标份额 %s（%d 股 @%s），实际可买 %s"
                         "（%s%%，低于目标 %d%% 门槛），本笔不下单"
                         % (fmt_money(target_share), decision.original_qty,
                            fmt_price(o.price), fmt_money(affordable), pct,
                            int(_MIN_FILL_RATIO * 100))),
            )
        return [o for o in orders if id(o) not in skipped]

    def _allocate_equal_weight_batches(
        self, portfolio: Portfolio, groups: dict, avail: Decimal,
        equity: Decimal, skipped: set,
    ) -> Decimal:
        """等权模式：按策略分组做「可用现金 ÷ N」动态等权定量。

        返回本批等权已占用金额（供同 bar 其它策略的旧审批扣减）。
        N = 本批该策略唯一代码的可执行 OPEN 数；target 同时受单仓上限
        ``single_position_cap_pct × E_eff`` 约束；不足一手/低于最小金额 → 跳过
        并留痕（不跨股票合并、不做批内再分配，余数留现金）。
        """
        e_eff = compute_equity_eff(equity, getattr(portfolio, "equity_cap", None))
        pct = getattr(portfolio, "min_cash_reserve_pct", None)
        reserve = Decimal("0")
        if pct is not None:
            try:
                reserve = Decimal(str(pct)) * e_eff
            except (InvalidOperation, TypeError, ValueError):
                reserve = Decimal("0")
        fee = self._eqw_fee_fn(portfolio)
        cash = avail
        used = Decimal("0")
        for sid, group in groups.items():
            ctx = portfolio.find_strategy(sid)
            if ctx is None:
                continue
            budget_used = Decimal("0")
            if getattr(ctx, "capital_budget", None) is not None:
                budget_used = portfolio._holdings_value(ctx)
            plan = plan_equal_weight_batch(
                list(group), equity_eff=e_eff, free_cash=cash,
                reserve_amount=reserve, budget_used=budget_used,
                lot_of=lambda code: self._engine._lot(code),
                price_of=lambda o: o.price,
                fee_of=fee,
                cap_pct=ctx.single_position_cap_pct,
                min_amount=ctx.equal_weight_min_position_amount,
            )
            for d in plan.decisions:
                o = d.order
                if d.accepted:
                    qty = self._eqw_apply_amount_cap(
                        portfolio, ctx, o, d.price, d.qty,
                        lot=self._engine._lot(o.stock_code))
                    if qty <= 0:
                        # 单笔上限削到不足一手：本轮不报，留待下次按新价/新额度
                        skipped.add(id(o))
                        o._safe_to_retry = True
                        o._submit_reason = "等权单笔上限削至不足一手"
                        continue
                    o.quantity = qty
                    o._eqw_target_amount = d.target_amount
                    self._note_eqw_buy_snapshot(
                        portfolio, ctx, o, plan.equity_eff)
                    cash -= d.price * Decimal(qty)
                    used += d.price * Decimal(qty)
                    continue
                skipped.add(id(o))
                o._safe_to_retry = True
                o._submit_reason = "等权跳过（%s）" % d.reason
                self._recorder.record(
                    gate=d.reason, layer="live_gate", action="skip",
                    portfolio_id=portfolio.portfolio_id,
                    strategy_id=o.strategy_id, stock_code=o.stock_code,
                    bar_time=o.bar_time,
                    param_name=(
                        "equal_weight_min_position_amount"
                        if d.reason in (REASON_BELOW_LOT, REASON_BELOW_MIN)
                        else "cash"),
                    param_value=float(d.target), actual_value=float(d.avail),
                    requested_qty=int(getattr(o, "quantity", 0) or 0),
                    final_qty=0,
                    message=("等权跳过（%s）：本批 N=%d，可用 %s，等权目标 %s"
                             % (d.reason, d.n, fmt_money(d.avail),
                                fmt_money(d.target))),
                )
            self._recorder.record(
                gate="equal_weight_batch", layer="live_gate", action="allocate",
                portfolio_id=portfolio.portfolio_id, strategy_id=sid,
                bar_time=(group[0].bar_time if group else None),
                param_name="unlimited_equal_weight_enabled",
                param_value=float(plan.target), actual_value=float(plan.avail),
                requested_qty=plan.n, final_qty=len(plan.accepted),
                message=("等权批次（%s）：E_eff %s，可用 %s，N=%d，等权目标 %s，"
                         "候选成交 %d；跳过 %s"
                         % (getattr(ctx, "equal_weight_batch_version", "eqw_v1"),
                            fmt_money(plan.equity_eff), fmt_money(plan.avail),
                            plan.n, fmt_money(plan.target), len(plan.accepted),
                            plan.skipped_reasons or "无")),
            )
            self._note_eqw_cap_drift(portfolio, ctx, e_eff)
        return used

    def _eqw_order_amount_cap(self, portfolio: Portfolio, ctx):
        """等权模式单笔硬上限：min(max_order_amount, 比例 × 策略资金)。"""
        return resolve_order_amount_cap(ctx, portfolio._strategy_fund(ctx))

    def _eqw_apply_amount_cap(self, portfolio: Portfolio, ctx, order,
                              price, qty, *, lot=None) -> int:
        """等权批次按单笔上限整手削量并留痕；返回削后数量（0=不足一手）。

        ``actual_value`` 记本次削掉金额（留现金、不重新分摊），供汇总累计削量。
        """
        cap = self._eqw_order_amount_cap(portfolio, ctx)
        if cap is None:
            return qty
        lot = int(lot or self._engine._lot(order.stock_code) or 1)
        capped = cap_qty_by_amount(qty, price, cap, lot)
        if capped >= qty:
            return qty
        price_d = Decimal(str(price)) if price is not None else Decimal("0")
        keep = capped if capped >= lot else 0
        trimmed = (Decimal(qty) - Decimal(keep)) * price_d
        self._recorder.record(
            gate="order_amount_cap",
            action="shrink" if keep else "reject",
            layer="live_gate", portfolio_id=portfolio.portfolio_id,
            strategy_id=getattr(order, "strategy_id", None),
            stock_code=order.stock_code, bar_time=order.bar_time,
            param_name="max_order_amount", param_value=float(cap),
            actual_value=float(trimmed),
            requested_qty=int(qty), final_qty=int(keep),
            message=("等权批次单笔上限削量：请求 %d 股 × %s = %s 超上限 %s，"
                     "整手削至 %d 股（削掉 %s 留现金，不重新分摊）"
                     % (qty, fmt_money(price_d),
                        fmt_money(price_d * Decimal(qty)), fmt_money(cap),
                        keep, fmt_money(trimmed))),
        )
        return keep

    def _eqw_fee_fn(self, portfolio: Portfolio):
        """实盘买入费用估计（最低佣金 + 买入费率 + 过户费），用于等权费用复核。"""
        try:
            cp = getattr(portfolio, "cost_params", None) or {}
            min_comm = Decimal(str(cp.get("min_commission", 5) or 0))
            rate = Decimal(str(cp.get("buy_commission_rate", 0) or 0))
            transfer = Decimal(str(cp.get("transfer_fee_rate", 0) or 0))
        except (InvalidOperation, TypeError, ValueError):
            return None

        def _fee(price: Decimal, qty: int) -> Decimal:
            amount = price * Decimal(int(qty or 0))
            commission = amount * rate
            if commission < min_comm:
                commission = min_comm
            return commission + amount * transfer
        return _fee

    def _note_eqw_buy_snapshot(self, portfolio: Portfolio, ctx, order,
                               equity_eff) -> None:
        """落「上次买入时的单仓上限快照」，供超仓告警判定来源（不参与下单）。

        上限数量 = floor(cap × 有效净资产 ÷ 买入价 ÷ 手数) × 手数。买入后若持仓
        数量 ≤ 该值，后续权重继续上升只能来自价格/净资产变动（price_drift）；
        若当前数量 > 该值，说明买入阶段叠加超限（buy_stacking）。
        """
        price = getattr(order, "price", None)
        if price is None or Decimal(str(price)) <= 0:
            return
        snaps = getattr(self, "_eqw_buy_snaps", None)
        if snaps is None:
            snaps = {}
            self._eqw_buy_snaps = snaps
        lot = int(self._engine._lot(order.stock_code) or 1)
        cap = Decimal(str(getattr(ctx, "single_position_cap_pct", 0) or 0))
        e_eff = Decimal(str(equity_eff or 0))
        limit_qty = 0
        if cap > 0 and e_eff > 0:
            limit_qty = int(cap * e_eff / Decimal(str(price)) / lot) * lot
        snaps[(portfolio.portfolio_id, ctx.strategy_id, order.stock_code)] = {
            "day": now_shanghai().date(),
            "price": Decimal(str(price)),
            "cap": cap,
            "equity_eff": e_eff,
            "limit_qty": limit_qty,
            "lot": lot,
        }

    def _note_eqw_cap_drift(self, portfolio: Portfolio, ctx, equity_eff) -> None:
        """旧仓超单仓上限告警（``single_position_over_cap``）：每组合/策略/日一条汇总。

        按来源分类（仅标记，不削仓、不产生卖单）：
          * ``price_drift``：当前数量 ≤ 上次买入后上限数量 → 权重上升来自价格/
            净资产变动，只记录、不升级；
          * ``buy_stacking``：当前数量 > 上次买入后上限数量 → 买入叠加（该拦未
            拦住），单独可筛。
        判定依据（上次买入日/价/有效净资产/cap/上限数量/手数）写进告警内容。
        """
        day = now_shanghai().date()
        key = (portfolio.portfolio_id, ctx.strategy_id, day)
        alerted = getattr(self, "_eqw_cap_alerted", None)
        if alerted is None:
            alerted = set()
            self._eqw_cap_alerted = alerted
        if key in alerted:
            return

        def _price(code):
            pos = ctx.positions.get(code)
            return portfolio._resolve_price(code, pos) if pos is not None else None
        hits = over_cap_positions(
            ctx.positions, price_of=_price, equity_eff=equity_eff,
            cap_pct=ctx.single_position_cap_pct)
        if not hits:
            return
        alerted.add(key)
        cap = Decimal(str(ctx.single_position_cap_pct))
        equity = Decimal(str(equity_eff))
        snaps = getattr(self, "_eqw_buy_snaps", None) or {}
        for code, value, ratio in hits:
            pos = ctx.positions.get(code)
            qty = int(getattr(pos, "quantity", 0) or 0)
            snap = snaps.get((portfolio.portfolio_id, ctx.strategy_id, code))
            limit_qty = int(snap["limit_qty"]) if snap else None
            if limit_qty is not None and qty > limit_qty:
                source = "buy_stacking"
            else:
                source = "price_drift"
            excess_amt = Decimal(str(value)) - cap * equity
            if snap:
                evidence = (
                    "上次买入 %s：价 %s、有效净资产 %s、cap %.2f%%、手数 %d → "
                    "上限数量 %d 股；当前数量 %d 股"
                    % (snap["day"], snap["price"], fmt_money(snap["equity_eff"]),
                       float(snap["cap"]) * 100, snap["lot"], limit_qty, qty))
            else:
                evidence = ("无上次买入快照（会话重启或历史仓），无法证明叠加，"
                            "按漂移记录；当前数量 %d 股" % qty)
            if source == "buy_stacking":
                conclusion = ("当前数量超出上限数量 %d 股 → 判为买入叠加（该拦未拦住），"
                              "请核查同日多批同码/竞价实际价/净值口径"
                              % (qty - int(limit_qty)))
                action = "buy_stacking"
            else:
                conclusion = ("当前数量未超上限数量 → 判为价格/净资产漂移，"
                              "只记录不升级、不改仓")
                action = "price_drift"
            self._recorder.record(
                gate="single_position_over_cap", layer="live_gate",
                action=action, portfolio_id=portfolio.portfolio_id,
                strategy_id=ctx.strategy_id, stock_code=code,
                bar_time=None,
                param_name="single_position_cap_pct",
                param_value=float(cap), actual_value=float(ratio),
                requested_qty=qty, final_qty=(limit_qty if limit_qty is not None else 0),
                message=("超单仓上限：%s 当前权重 %.2f%% > 上限 %.2f%%"
                         "（超出 %.2f 个百分点 / %s）；判定来源 %s；%s；%s；"
                         "只告警不改仓（force_trim 未实现）"
                         % (code, float(ratio) * 100, float(cap) * 100,
                            (float(ratio) - float(cap)) * 100,
                            fmt_money(excess_amt), source, evidence, conclusion)),
            )

    @staticmethod
    def _allocation_equity(portfolio: Portfolio) -> Decimal:
        """分配口径的组合总资产（现金 + 持仓市值，非可用现金）。

        优先用本 bar 已刷新的 ``_bar_equity``（on_bar 顶部 total_value）；未处理 bar
        （如盘前集合竞价放行前的首轮）回落现场估值。估值异常不阻断下单——
        退回账本现金，最坏情况是分母偏小、约束偏严（fail-safe）。
        """
        equity = getattr(portfolio, "_bar_equity", None)
        if equity is not None and equity > 0:
            return Decimal(equity)
        try:
            return portfolio.account.cash + portfolio._holdings_value()
        except Exception:  # noqa: BLE001
            return portfolio.account.cash

    @staticmethod
    def _code_market_value(portfolio: Portfolio, code: str) -> Decimal:
        """组合内**全部策略**该代码持仓市值（单票集中度的分子基数）。

        估值价与净值同口径（``_resolve_price`` 三级兜底）；三级全缺回退成本价，
        成本也未知按 0 计——与 ``Portfolio.positions_detail`` 一致。
        """
        total = Decimal("0")
        for ctx in getattr(portfolio, "strategies", []):
            pos = ctx.positions.get(code)
            if pos is None or pos.quantity <= 0:
                continue
            price = portfolio._resolve_price(code, pos)
            if price is None:
                cost = getattr(pos, "avg_cost", None)
                price = cost if cost is not None and cost > 0 else Decimal("0")
            total += price * pos.quantity
        return total

    def _apply_allocation_caps(
        self, portfolio: Portfolio, order: OrderEvent, qty: int,
        avail: Decimal, equity: Decimal, lot: int, pending_value: Decimal,
    ) -> int:
        """组合级护栏：单票集中度上限 + 现金留存下限（**仅实盘**，默认不约束）。

        执行位置（顺序不可颠倒，避免重复扣减/互相覆盖）：
          1. ``_buy_available_cash``：账本现金 − 在途预留，且 min 真实可用 × 0.98
             按组合占比切分后的额度；
          2. ``insufficient_cash``：剩余 < 目标份额 × 80% 整笔跳过（不缩量）；
          3. **本方法**：先单票集中度、再现金留存，各自独立截断（取更小者，
             两个都命中就各记一条事件），截断后不足 1 手 → 跳过；
          4. ``_submit_one_order`` → ``cap_quantity``/``approve_order``（费用感知）
             最终权威复核：只可能再缩 1~2 手（佣金/过户费），绝不会放大本方法结果。

        口径：
          * 单票上限：``(组合内该代码全部策略市值 + 本批已分配同代码金额) ÷ equity
            ≤ max_single_position_pct``；超额按「阈值对应整手」截断。现有持仓也
            计入分子（加仓时同样受限）。
          * 现金下限：``(本批可用 avail − 本单买入额) ÷ equity ≥ min_cash_reserve_pct``；
            不足按可留现金反推整手买入额。用 ``avail``（已扣在途预留与真实侧额度）
            而非账本现金，比账本口径更保守。
          * 阈值 None / <=0 → 完全不进入（与接线前逐字一致）；``equity<=0`` 或价格
            非法 → 原样返回（fail-open，不因护栏把单全拦掉）。
        """
        price = order.price
        if price is None or price <= 0 or equity <= 0:
            return qty
        pct = getattr(portfolio, "max_single_position_pct", None)
        if pct is not None and pct > 0:
            existing = (
                self._code_market_value(portfolio, order.stock_code) + pending_value
            )
            allowed = pct * equity - existing
            max_qty = (int(allowed / price / lot) * lot) if allowed > 0 else 0
            if max_qty < qty:
                before, qty = qty, max_qty
                final = qty if qty >= lot else 0
                after_value = existing + price * Decimal(before)
                ratio = after_value / equity
                self._recorder.record(
                    gate="max_single_position", layer="live_gate",
                    action="shrink" if final else "block",
                    portfolio_id=portfolio.portfolio_id,
                    strategy_id=order.strategy_id,
                    stock_code=order.stock_code,
                    bar_time=order.bar_time,
                    param_name="max_single_position_pct",
                    param_value=float(pct),
                    actual_value=float(ratio),
                    requested_qty=before,
                    final_qty=final,
                    message=("单票集中度上限 %s%%：买入后该票市值 %s ÷ 组合总资产 %s"
                             " = %s%%，%d 股 → %d 股%s"
                             % (fmt_pct(pct), fmt_money(after_value),
                                fmt_money(equity), fmt_pct(ratio), before, final,
                                "（不足 1 手，跳过）" if not final else "")),
                )
                if not final:
                    return 0
        reserve_pct = getattr(portfolio, "min_cash_reserve_pct", None)
        if reserve_pct is not None and reserve_pct > 0:
            floor = reserve_pct * equity
            spendable = avail - floor
            max_qty = (int(spendable / price / lot) * lot) if spendable > 0 else 0
            if max_qty < qty:
                before, qty = qty, max_qty
                final = qty if qty >= lot else 0
                remain_ratio = (avail - price * Decimal(before)) / equity
                self._recorder.record(
                    gate="min_cash_reserve", layer="live_gate",
                    action="shrink" if final else "block",
                    portfolio_id=portfolio.portfolio_id,
                    strategy_id=order.strategy_id,
                    stock_code=order.stock_code,
                    bar_time=order.bar_time,
                    param_name="min_cash_reserve_pct",
                    param_value=float(reserve_pct),
                    actual_value=float(remain_ratio),
                    requested_qty=before,
                    final_qty=final,
                    message=("现金留存下限 %s%%：买入后剩余现金 %s ÷ 组合总资产 %s"
                             " = %s%%，%d 股 → %d 股%s"
                             % (fmt_pct(reserve_pct),
                                fmt_money(avail - price * Decimal(before)),
                                fmt_money(equity), fmt_pct(remain_ratio),
                                before, final,
                                "（不足 1 手，跳过）" if not final else "")),
                )
                if not final:
                    return 0
        return qty

    @staticmethod
    def _platform_held_count(ctx) -> int:
        """槽位闸的持仓口径（方案 A）：只数「平台自己买入成交过」的持仓。

        判据 ``Position.platform_quantity > 0``——该字段只由平台成交累加
        （apply_trade，成交回填 / recover 重放同一入口），外部/手工导入仓
        （快照 import、mirror 新建）与外部成交补记（note_strategy_trade）都不写，
        故恒为 0 → 不占名额（如 510050 手工仓）。

        不用 DB ``live_trades`` 判据：该表没有「持有期」概念，某代码历史上的
        平台买入会永久占名额（平台清仓后人工再买入仍被当成平台仓）；且外部
        成交补记行（order_type=external）也在表里，裸“有买入记录”会把手工
        成交算成平台仓。内存计数在全平/桥镜面归 0 时同步清零，天然支持
        「外部仓卖出后平台再买入」重新占位（再次成交时 apply_trade 累加）。

        作用域不变：ctx 是 ``portfolio.find_strategy(order.strategy_id)`` 返回的
        该组合策略自己的虚拟持仓，按组合策略各自计（与原来数 ctx.positions 一致）。
        """
        return sum(
            1 for p in (getattr(ctx, "positions", None) or {}).values()
            if p.quantity > 0 and getattr(p, "platform_quantity", 0) > 0)

    def _slot_limit(self, portfolio, ctx) -> Optional[int]:
        """取该组合策略自身的槽位上限；None = 参数缺失 → 跳过槽位闸（不限）。

        取值链路：strategies.max_positions（该策略行）→ assemble_portfolio →
        StrategyContext.max_positions → effective_max_positions(regime)。
        None 时绝不回落 5（5 只是成长组合自己的回测值，其他组合各不相同），
        只告警一次并放行（跳过槽位闸）——拒绝启动会让运行中的实盘会话停摆，
        而“不限”至少保持交易连续，缺口由 WARNING 暴露给人补配置。
        """
        pos_limit = ctx.effective_max_positions(
            getattr(portfolio, "current_regime", None))
        if pos_limit is None:
            key = (portfolio.portfolio_id, ctx.strategy_id)
            if key not in self._slot_limit_warned:
                self._slot_limit_warned.add(key)
                logger.warning(
                    "portfolio %s strategy %s: max_positions 缺失（strategies."
                    "max_positions 为空）→ 槽位闸跳过（不限持仓数），不回落默认 5；"
                    "请在组合策略配置补上该参数（session %s）",
                    portfolio.portfolio_id, ctx.strategy_id, self.session_id)
        return pos_limit

    # ------------------------------------------------------------------
    # 同一根 bar 只下一次单的**持久**幂等标记（2026-11-11）
    # ------------------------------------------------------------------
    def _bar_mark_seq(self, order: OrderEvent) -> int:
        """同一次决策内的大额拆单子单序号（0=普通单/拆单父单）。"""
        return int(getattr(order, "_split_seq", 0) or 0)

    def _bar_mark_key(self, order: OrderEvent, seq: Optional[int] = None):
        """(session, 组合, 策略, 股票, bar_time, 方向, seq)；bar_time 缺失 → None。"""
        if order.bar_time is None:
            return None
        return (
            self.session_id,
            order.portfolio_id,
            order.strategy_id,
            order.stock_code,
            order.bar_time,
            "buy" if order.trade_type == TradeType.BUY else "sell",
            self._bar_mark_seq(order) if seq is None else seq,
        )

    def _bar_already_processed(self, db: Session, order: OrderEvent) -> Optional[int]:
        """该 bar/方向是否已产生过下单动作（不看订单终态）。返回标记行 id 或 None。

        判据是「历史上提交过一次」，故原单 canceled/rejected 后重启重驱同一根 bar
        仍会被拦住——旧 D6 门只在 submitted/partial/filled 时生效，覆盖不到。
        """
        key = self._bar_mark_key(order)
        if key is None:
            return None
        row = db.query(LiveBarOrderMark.id).filter(
            LiveBarOrderMark.live_session_id == key[0],
            LiveBarOrderMark.portfolio_strategy_id == key[1],
            LiveBarOrderMark.strategy_id == key[2],
            LiveBarOrderMark.stock_code == key[3],
            LiveBarOrderMark.bar_time == key[4],
            LiveBarOrderMark.direction == key[5],
            LiveBarOrderMark.seq == key[6],
        ).first()
        return row[0] if row is not None else None

    def _mark_bar_processed(self, db: Session, order: OrderEvent,
                            seq: Optional[int] = None) -> bool:
        """写「该 bar 已处理」标记，唯一索引冲突即忽略（不抛、不重复）。

        返回 False 表示标记已存在（同一键被并发/重复提交）——调用方必须把该单
        视为重复并回滚，不能继续发桥。
        """
        key = self._bar_mark_key(order, seq)
        if key is None:
            return True
        stmt = sqlite_insert(LiveBarOrderMark).values(
            live_session_id=key[0], portfolio_strategy_id=key[1],
            strategy_id=key[2], stock_code=key[3], bar_time=key[4],
            direction=key[5], seq=key[6],
        ).on_conflict_do_nothing(index_elements=[
            "live_session_id", "portfolio_strategy_id", "strategy_id",
            "stock_code", "bar_time", "direction", "seq",
        ])
        result = db.execute(stmt)
        return bool(result.rowcount)

    def _clear_bar_mark(self, db: Session, key) -> None:
        """删除本次提交写入的「该 bar 已处理」标记（P0-1 异常回滚专用）。

        `_mark_bar_processed` 与订单行同事务落库；异常回滚后若不清掉标记，
        同一 bar 同向重试会在 `_mark_bar_processed` 撞唯一索引被静默回滚
        （= 当天该信号永久丢失）。key 为 None（bar_time 缺失 / 追价重下不写
        标记）时直接返回。清标记失败只告警，不阻断回滚主流程。
        """
        if key is None:
            return
        try:
            db.query(LiveBarOrderMark).filter(
                LiveBarOrderMark.live_session_id == key[0],
                LiveBarOrderMark.portfolio_strategy_id == key[1],
                LiveBarOrderMark.strategy_id == key[2],
                LiveBarOrderMark.stock_code == key[3],
                LiveBarOrderMark.bar_time == key[4],
                LiveBarOrderMark.direction == key[5],
                LiveBarOrderMark.seq == key[6],
            ).delete(synchronize_session=False)
            db.commit()
        except Exception:  # noqa: BLE001 — 清标记失败不改变已回滚的订单状态
            logger.warning(
                "clear bar mark failed: %s (session %s)", key, self.session_id)
            db.rollback()

    def _dispatcher_may_have_sent(
        self,
        prev_enqueued_oid: Optional[str],
        prev_unconfirmed_oid: Optional[str],
        prev_broker_oid: Optional[str],
    ) -> bool:
        """execute 抛非 Bridge* 异常时判定「委托是否可能已发出」（P0-1）。

        各 dispatcher 的 `place_order` 起始处都会重置 `last_enqueued_order_id` /
        `last_unconfirmed_order_id` / `last_broker_order_id` 三个哨兵，只有真正走到
        发单路径（入队 / 柜台受理未认领 / 拿到柜台委托号）才会写新值。因此
        「本次 execute 后任一哨兵为非 None 且与进入前不同」= 请求已发出。

        已发出时柜台可能已受理，**绝不能**把 DB 行回滚成 rejected——那会让一笔
        真实在途单脱离跟踪（无 ref、成交不回填、无法撤）。
        """
        for attr, prev in (
            ("last_enqueued_order_id", prev_enqueued_oid),
            ("last_unconfirmed_order_id", prev_unconfirmed_oid),
            ("last_broker_order_id", prev_broker_oid),
        ):
            cur = getattr(self._dispatcher, attr, None)
            if cur is not None and cur != prev:
                return True
        return False

    def _offline_blocks_buys(self) -> bool:
        """通道离线期间是否拦截买入（``live.channel_offline.block_buys``，默认开）。"""
        if self._channel_offline_block_cfg is None:
            self._channel_offline_block_cfg = channel_offline_block_buys()
        return bool(self._channel_offline_block_cfg)

    @staticmethod
    def _order_origin(order: OrderEvent) -> str:
        """买入来源标签（离线拦截事件用）：外部文件/人工/拆单/续做/审批/信号。"""
        if getattr(order, "_external_signal", False):
            return "external_file"
        if getattr(order, "_manual_order", False):
            return "manual"
        if getattr(order, "_split_child", False):
            return "split_child"
        if (getattr(order, "_requote", False)
                or getattr(order, "_requeued_for_retry", False)
                or int(getattr(order, "_deferred_retry_count", 0) or 0) > 0):
            return "retry"
        if getattr(order, "_approval_passed", False):
            return "approval"
        return "signal"

    def _block_buy_when_offline(self, portfolio: Portfolio,
                                order: OrderEvent) -> bool:
        """方案 B：通道离线期间**停买不停卖**（返回 True = 已拦下并留痕）。

        判据由 ``EngineWatchdog`` 写到本实例（``_channel_offline``；判定离线时写、
        ``channel_recovered`` 时清），行情停滞/客户端掉线/桥不可达都算离线：此时
        最新价不可信，买入（开仓/加仓/信号/外部文件/14:50 提前轮）一律不提交，
        只落一条 ``offline_buy_blocked`` 决策事件（代码/方向/来源/停滞秒数）。
        **卖出方向不受影响**（风控止损/止盈/移动止损/时间止损/公式卖出照常报单）：
        行情停滞时阻断卖出等于让风控失效，比按陈旧价成交更危险。
        开关 ``live.channel_offline.block_buys`` 默认开，键缺失按开处理。
        """
        if order.trade_type != TradeType.BUY:
            return False
        state = getattr(self, "_channel_offline", None)
        if not isinstance(state, dict) or not state.get("active"):
            return False
        if not self._offline_blocks_buys():
            return False
        rule = str(state.get("rule") or "channel_offline")
        stalled = int(float(state.get("seconds") or 0.0))
        message = (
            "通道离线期间买入不提交（停买不停卖）：%s %s 来源=%s 判据=%s 停滞=%ds"
            % (order.stock_code, order.trade_type.value, self._order_origin(order),
               rule, stalled))
        self._rec_live(
            "offline_buy_blocked", "block", portfolio, order,
            param_name=("channel_offline:%s" % rule)[:40],
            param_value=float(stalled),
            message=message,
        )
        logger.warning("%s (session %s)", message, self.session_id)
        order._submit_reason = "通道离线（%s）期间停买" % rule
        return True

    def _submit_one_order(
        self,
        db: Session,
        portfolio: Portfolio,
        order: OrderEvent,
        period: Optional[str],
        emit_signal: bool = True,
        post_close: bool = False,
        price_type: Optional[str] = None,
    ) -> None:
        """提交单笔订单走完整闸门链（_handle_bar 与撤单追价重下共用，批次1 3a）。

        闸门序（与原 _handle_bar 内联段逐字等价，continue→return）：
        1w/1mon signal SSE → 收盘后守卫（bar_time/墙钟 ≥15:00 转 deferred）→
        交易日历总闸（收盘 deferred 单豁免）→ B-1 未来函数 deferred
        （risk_timing=immediate 跳过）→ 资金/T+1 审批 → 跨重启去重（D6）→
        在途单门（F7）→ 落 submitted → 发桥（桥离线/拒单收口）。
        闸门拦截时静默返回（决策事件已记录）；异常向上抛由调用方回滚。

        price_type：盘前集合竞价路径显式传 ``"limit"``；盘中金额硬顶买单也可由
        `_protect_buy_amount_cap` 改为保护限价。None = 通道按配置默认（盘中 opponent）。
        """
        # 三态默认「被拦」：任何未显式改写 outcome 的提前 return 都按拦截上报，
        # 顺延/受理点各自覆盖 reason（一键全平按此统计，不再靠事后数订单表）。
        order._submit_outcome = _SUBMIT_BLOCKED
        order._submit_reason = _SUBMIT_REASON_DEFAULT
        # P0-1（2026-11-24）：可重排标记逐次复位——只有本次确实「未发出且闸门可重试」
        # 才由具体闸门点置 True，避免上一根 bar 的标记残留到另一次提交。
        order._safe_to_retry = False
        ctx = portfolio.find_strategy(order.strategy_id)
        if ctx is None:
            return
        # 达成率埋点（2026-11-19）：首次进入提交链的数量即「信号目标股数」。
        # 此后任何闸门/拆单/残量 chunk 都保留该值不覆盖；落库到 orig_quantity。
        if not int(getattr(order, "target_quantity", 0) or 0):
            order.target_quantity = int(order.quantity)
        # 方案 B（2026-12-25）：通道离线（行情停滞/客户端掉线/桥不可达）期间
        # **停买不停卖**——买入一律不提交（只落 offline_buy_blocked 事件），
        # 卖出照常走完后续闸门提交；watchdog 恢复后标志自动清除即放行。
        if self._block_buy_when_offline(portfolio, order):
            return
        # 每单价型覆盖（P4）：deferred 放行按单下发 limit，未显式传参时取订单上
        # 的标记（None = 通道按配置默认，盘中单不受影响）。
        if price_type is None:
            price_type = getattr(order, "_price_type_override", None)
        # P1-5（2026-11-11）：分钟级信号单提交价让 1 跳——信号 bar 收盘价逆势时
        # 系统性欠成交（TDX 限价 / THS 键入价）。开关复用 requote_enabled（默认关
        # = 行为与旧版逐字一致），日线及以上路径与 deferred 放行价不受影响。
        self._apply_minute_price_bias(portfolio, order, ctx)
        # 1w/1mon 的 signal_cache 由注入路径提供、monitor 不重算，
        # 保留旧成单 SSE 避免前端丢信号；其余周期由 monitor 统一发。
        # 追价重下单非新信号（emit_signal=False），不重复推。
        # 同一 (bar_time, 组合, 策略, 票, 信号) 只推一轮：daily_closer 依次驱动
        # 1d/1w/1mon 会让同一批风控信号在 1w/1mon 各推一次（重复两轮）。
        if emit_signal and (self._signal_monitor is None or period in ("1w", "1mon")):
            sig_key = None
            if order.bar_time is not None:
                sig_key = (
                    order.bar_time, portfolio.portfolio_id, order.strategy_id,
                    order.stock_code,
                    order.signal_type.value if order.signal_type else None,
                    order.signal_name,
                )
            if self._first_emit_for_key(sig_key):
                self._emit("signal", {
                    "portfolio_id": portfolio.portfolio_id,
                    "strategy_id": order.strategy_id,
                    "stock_code": order.stock_code,
                    "signal_name": order.signal_name,
                    "signal_type": order.signal_type.value if order.signal_type else None,
                    "bar_time": order.bar_time.isoformat() if order.bar_time else None,
                })
        # 收盘后信号改 deferred（方案 A，2026-11-13）：bar 结束时间（bar_time）≥ 15:00
        # 或墙钟已过 15:00 时，报单报不进交易所（真机 2026-08-14 id40-41 实证成待报单
        # 冻结持仓），但**不再丢弃信号**——置 `_after_close_defer` 并写入 signal_bar_date，
        # 落进下方既有 deferred 分支：次一交易日 09:31 首根 1m bar 按当日开盘价限价放行。
        # 与回测同口径（15:00 bar 的信号本就在次日首根 bar 开盘成交），也避免收盘止损
        # 静默不执行、留仓过夜。分钟级单不进 09:15–09:20 集合竞价（见
        # `_pre_open_release` 的 `_DAILY_PERIODS` 过滤）。
        bt = order.bar_time
        deferred_by_close = False
        if bt is not None and (bt.hour, bt.minute) >= _MARKET_CLOSE_TIME:
            deferred_by_close = True
            order.signal_bar_date = bt.date()
            logger.info(
                "defer after-close order %s %s %s bar=%s (bar_time >= 15:00)",
                order.trade_type.value, order.stock_code, order.signal_name,
                bt,
            )
        # P2（2026-11-09）：墙钟闸——分钟级单在 15:00 之后才被处理（主循环 60s 延迟 /
        # 队列积压 / 桥慢）同样转 deferred：bar_time 守卫只能拦「bar 本身晚于 15:00」，
        # 拦不住 14:59 的 bar 拖到 15:01 才走到提交（此时报价/撮合已不可用）。
        # 日线级单不适用（post_close 恒 defer，由闸门另行处理）。
        if (not deferred_by_close and order.bar_time is not None
                and (period not in self._DAILY_PERIODS
                     or getattr(order, "_external_signal", False))):
            # 用注入时钟（ctx.clock，默认上海时区）。只在「墙钟与 bar 同一自然日」时
            # 生效：这才是「14:59 的 bar 拖到 15:01 才提交」的场景；跨日（历史 bar
            # 回放/单测固定日期）不适用，避免误挡。
            wall = self.ctx.clock()
            if wall.date() != order.bar_time.date():
                wall = None
            if wall is not None and (wall.hour, wall.minute) >= _MARKET_CLOSE_TIME:
                deferred_by_close = True
                order.signal_bar_date = order.bar_time.date()
                logger.info(
                    "defer after-close order %s %s %s wall=%s period=%s (wall >= 15:00)",
                    order.trade_type.value, order.stock_code, order.signal_name,
                    wall.strftime("%H:%M:%S"), period,
                )
        if deferred_by_close:
            order._after_close_defer = True
        # 交易日历总闸：非交易日不下新单。用 bar_time（非墙钟，见上方收盘守卫同理）。
        # 桥日历时 fail-open（工作日放行），只在权威日历明确判定"非交易"时才拦——
        # 周末/节假日绝不误下，真实交易日不误挡。风控 update_peak 与 signal 事件仍
        # 照常执行（只拦落单）。
        # 日内周期(1m/5m...)额外卡交易时段 09:30–15:00；1d/1w/1mon 的 bar_time 按
        # 约定是当日 00:00（由 15:05「收盘落定」轮次 / B 的 14:52 提前轮次驱动），
        # 不套时段门，只判交易日，否则会把合法的日线单误杀。
        # 收盘后转 deferred 的单（15:00 已不在交易时段内）不套本闸——否则会被
        # non_trading_block 提前 return，走不到下方 deferred 分支；交易日/时段
        # 由放行时（次日首根分钟 bar）重新判定。
        if (bt is not None and not deferred_by_close
                and not self._trading_allowed_for(bt, period)):
            # P1（2026-11-24）：旧消息只有「非交易日/非交易时段」，事后无法区分
            # 是日历判休市、连续竞价时段外还是午休——事件只剩计数没有原因。
            # 这里补子原因（不改拦截语义）：
            #   calendar_closed / lunch_break / pre_open / after_close / outside_session
            if not self._calendar.is_trading_day(bt.date()):
                why = "calendar_closed"
            elif period in self._DAILY_PERIODS:
                why = "outside_session"
            elif (bt.hour, bt.minute) >= (15, 0):
                why = "after_close"
            elif (bt.hour, bt.minute) < (9, 30):
                why = "pre_open"
            elif (11, 30) <= (bt.hour, bt.minute) < (13, 0):
                why = "lunch_break"
            else:
                why = "outside_session"
            logger.info(
                "skip non-trading order %s %s %s bar=%s period=%s (calendar/closed: %s)",
                order.trade_type.value, order.stock_code, order.signal_name,
                bt, period, why,
            )
            self._rec_live(
                "non_trading_block", "block", portfolio, order,
                param_name="non_trading_reason:%s" % why,
                message=("非交易日/非交易时段（%s）period=%s bar=%s"
                         % (why, period, bt)),
            )
            order._submit_reason = "非交易日/非交易时段（%s）" % why
            # 未发出、无重复成交风险：放行单被本闸拦下时可安全回 deferred 重排
            order._safe_to_retry = True
            return
        # B-1 未来函数闸门（与回测同式判定 t.date() <= signal_bar_date）：
        # 日线级信号（signal_bar_date 非 None，signal bar 为当日 00:00，close
        # 未确认）当日不下单——实盘若当日即真实下单、回测却次日开盘成交，
        # 回测结果对实盘不可预测。订单进 deferred 队列，次一交易日首 bar 放行。
        # 持久化：落 status=deferred 行，行 id 挂单上；recover/stop 均以 DB 行
        # 为权威足迹（2026-11-09 起 recover 不再删行）。
        # 批次1 risk_timing=immediate（当日确认立即执行）跳过本闸门，
        # 当日直接提交；next_day（默认）维持次日执行。
        # post_close（15:05 收盘落定轮次）无条件 defer：收盘后报单报不进交易所，
        # 只会成为待报/废单，immediate 策略也不例外。
        if self._should_defer_order(portfolio, order, post_close=post_close):
            # A 源头幂等（长期防护）：同一 deferred 键只保留一行。2026-11-04 实证
            # 日线轮被重复驱动 → 同股同向 deferred 重复落库（重复止损卖单）。已存在
            # 同键行 → 跳过落库，打可读日志指出已存在行 id（不静默）；仅作用在
            # deferred 落库层，不影响已提交/已成交流程。
            dup = self._find_duplicate_deferred_row(db, order)
            if dup is not None:
                logger.warning(
                    "defer duplicate skipped (session %s): portfolio=%s strategy=%s "
                    "%s %s qty=%s signal_bar_date=%s; existing deferred row id=%s",
                    self.session_id, order.portfolio_id, order.strategy_id,
                    order.trade_type.value, order.stock_code, order.quantity,
                    order.signal_bar_date, dup.id,
                )
                # 内部幂等提示不推给工作台（用户可见事件只保留决策/信号本身）：
                # 同键 deferred 已由首轮 decision 事件承载，这里只留日志。
                # 该行若尚未在内存队列（如未经 recover 的场景）则接管进队，避免
                # 既有行既不执行也不清理；已在队则直接丢弃本次重复单。
                if not any(getattr(o, "_deferred_row_id", None) == dup.id
                           for o in self._signal_bar_deferred):
                    order._deferred_row_id = dup.id
                    self._signal_bar_deferred.append(order)
                order._submit_outcome = _SUBMIT_DEFERRED
                order._submit_reason = "同键已顺延（去重）"
                return
            # 资金闸（顺延单也必须在建单时过）：deferred 不占 _pending_orders 的
            # 资金预留，旧实现直接入队 → 收盘后同一轮 10+ 个信号各按「比例 ×
            # 策略资金」排队，合计金额可远超可用现金（2026-12-01 实证 1.6 倍），
            # 页面又只标「可达」，放行时才逐笔失败。这里按可用现金逐笔扣减。
            # 位置在幂等去重之后：已存在的同键行不重复占用额度。
            if not self._gate_deferred_buy_cash(portfolio, order):
                return
            # 跨信号日风控卖单去重：同(组合,策略,代码)的旧风控单若仍滞留 deferred，
            # 撤销并写审计，避免次日集合竞价重复卖出同一批票。价格仍走放行档重定价。
            self._supersede_stale_risk_deferred(portfolio, order, db)
            self._signal_bar_deferred.append(order)
            # P2 持久化：deferred 落库（status=deferred），重启 recover 重建
            # 内存队列——否则日线级止损/信号单随重启消失、永不执行
            # （2026-11-03 实证：止损 defer 57 次零执行）。行 id 挂单上，
            # 放行转 submitted 时删除旧行（防同一逻辑单双行）。
            try:
                lo = self._persist_order_submitted(db, order, status="deferred")
                if getattr(order, "_awaiting_fund_release", False):
                    # 持久化标记：重启 recover 读回，工作台也能从 error_message
                    # 看出该单在等卖出回款（strip_status_markers 会保留中文说明）
                    lo.error_message = "awaiting_fund_release:待资金释放后放行"
                db.commit()
                order._deferred_row_id = lo.id
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.exception(
                    "deferred order persist failed (session %s)", self.session_id)
            if getattr(order, "_after_close_defer", False):
                self._rec_live(
                    "after_close_defer", "defer", portfolio, order,
                    message="收盘后信号次日执行：bar %s 已过 15:00，延至次一交易日"
                            "首根 1m bar 按当日开盘价限价提交" % (order.bar_time,),
                )
            else:
                self._rec_live(
                    "signal_bar_date", "defer", portfolio, order,
                    message="日线级信号次日执行：signal_bar_date=%s，本 bar %s 不下单，"
                            "延至次一交易日首 bar 提交" % (order.signal_bar_date, order.bar_time),
                )
            order._submit_outcome = _SUBMIT_DEFERRED
            order._submit_reason = "顺延至次一交易日"
            return
        # P0-4（2026-11-24）：账户读取可信度闸门（仅拦新开仓 BUY）。
        # 2026-11-24 08:54 TDX 连接失败 → 快照整轮跳过，但 `_latest_account_cash`
        # 保留失败前的旧值、提交链没有任何可信度判定（fail-open），BUY 资金额度
        # 与仓位上限继续按旧快照放大；直到 09:22 重启会话才恢复。
        # 口径：只拦「曾成功读取、随后连续不可信超过阈值」的场景；从未成功过
        # （通道不支持账户查询/刚启动）不拦，真实侧仍由 live_capital 兜底，避免
        # 误伤无账户快照的通道。SELL（降敞口）永不拦。
        # 位置在「顺延」之后：日线信号该 defer 的仍先落 deferred 行，不因本闸丢信号。
        if _is_buy_trade_type(order.trade_type):
            trust_block = self._account_trust_gate()
            if trust_block:
                order._submit_reason = trust_block
                # 未发出、无重复成交风险：账户可信度恢复后可安全重排
                order._safe_to_retry = True
                self._rec_live(
                    "account_untrusted", "block", portfolio, order,
                    message=trust_block,
                )
                self._notify_account_trust_block(trust_block)
                return
        # 审批（cap_quantity）+ 拆单 + submitted 落库注册整体下移到
        # _approve_split_and_register，与 pending 注册同处 _book_lock 临界区
        # （P1#5，2026-11-16：BUY 资金上限在锁外算会让 deals 池 requote 与主池新单
        # 并发看到同一笔尚未预留的现金 → 双份占用；拆单子单 1 的递归提交沿用
        # _maybe_split_order 既有语义，仍在同一把 RLock 内）。
        # 跨重启去重门（D6）：同 (组合/策略/股票/bar_time/方向) 已有未完结单则跳过。
        # 根因：14:30 后页面停止/再启动 = Core 重启 = 新 LiveEngine = 实例内存丢失，
        # 1d/1w/1mon 会被重新驱动到同一 bar_time，且 order_id=live_order.id（自增 PK）
        # 每次重启都新号，桥侧 _placed 幂等无效 → 重复下单。
        # 按 (策略+股票+bar_time+方向) 去重：分钟策略不同 bar（10:00 vs 10:05）不被误杀、
        # 同组合多策略同 bar 同股各自开仓不被误拦，仅「同策略重驱到同 bar 同方向」才拦。
        # BUY/SELL 对称去重：重复 SELL 危害不亚于重复 BUY（已卖完再卖 → 超卖/桥拒单噪音）。
        # 分钟策略不同 bar 的合法平仓不受影响（bar_time 不同即不拦）。
        if order.bar_time is not None:
            op = "buy" if order.trade_type == TradeType.BUY else "sell"
            dup = db.query(LiveOrder).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.portfolio_strategy_id == order.portfolio_id,
                LiveOrder.strategy_id == order.strategy_id,
                LiveOrder.stock_code == order.stock_code,
                LiveOrder.bar_time == order.bar_time,
                LiveOrder.trade_type == op,
                LiveOrder.status.in_(["submitted", "partial", "filled"]),
            ).first()
            if dup is not None:
                logger.info(
                    "skip dup %s %s %s bar=%s already placed (order %s)",
                    op.upper(), order.stock_code, order.signal_name,
                    order.bar_time, dup.id,
                )
                self._rec_live(
                    "dup_skip", "block", portfolio, order,
                    message="同 bar 同向单已存在 order=%s" % dup.id,
                )
                order._submit_reason = "同 bar 同向单已存在（order=%s）" % dup.id
                return
        # 持久幂等门（2026-11-11）：同 (session/组合/策略/股票/bar_time/方向, 子单
        # 序号) 历史上提交过一次即视为该 bar 已处理——**不看订单当前终态**。上面的
        # D6 门只覆盖 submitted/partial/filled，原单 canceled/rejected 后重启重驱
        # 同一根 bar（1d/1w/1mon 典型）会再次下单，只能靠持仓/资金/在途闸兜底。
        # 豁免：追价重下（同一张单的加价重报，不是新决策）；盘前 deferred 放行会把
        # bar_time 改写成当日（新键，自然通过）；拆单子单按 _split_seq 带序号区分。
        if not getattr(order, "_requote", False):
            prev_mark = self._bar_already_processed(db, order)
            if prev_mark is not None:
                logger.info(
                    "skip bar-processed %s %s %s bar=%s (mark %s)",
                    order.trade_type.value, order.stock_code, order.signal_name,
                    order.bar_time, prev_mark,
                )
                self._rec_live(
                    "bar_processed", "block", portfolio, order,
                    message="跳过：该 bar 已处理（mark=%s，同 bar 同向历史已下过单，"
                            "不看原单终态）" % prev_mark,
                )
                order._submit_reason = "该 bar 已处理（幂等跳过）"
                return
        # 在途单门（F7）：同 (组合,策略,股票) 已有同向未确认单（submitted/partial）
        # → 压掉新同向单。根因：下单→/deals 成交回填之间存在在途窗口，期间虚拟
        # 持仓未更新，连续 bar 的 OPEN/CLOSE 信号看持仓是旧的 → 同股同向重复
        # 买单/卖单（真机 2026-08-13：159888/159929/159936 两根连续 bar 两次 OPEN）。
        # 按「同向」拦：在途 BUY 不拦 SELL、在途 SELL 不拦 BUY——风控止损/平仓
        # 卖出不被未确认的买入挡住。bar_time 不是放行理由（不同 bar 只是两次
        # 信号时点，上一单未确认就再下同向单仍是重复）。回填确认（filled）后由
        # portfolio.py 持仓守卫接管；rejected 释放门（被拒不会成交，必须允许重试）。
        # 终态（filled/canceled/rejected）都不在 submitted/partial 内，正确释放门；
        # 仅在途单占门。比重复买入更安全（prType=14 秒成秒回填，正常路径不受影响）。
        # 追价重下单在原单收敛 canceled 之后构造（不在途），天然过门。
        # 在途闸口径统一（2026-11-10）：已打 _UNTRACEABLE_MARKER 的单（桥通道 180s
        # 仍查不到 order_ref）**不再占用同股同向门**——否则一笔不可追溯的止损卖单
        # 会把后续止损/平仓压最长 10 分钟（桥通道账务收口窗口 600s）。
        # 它们仍是 submitted（不判 rejected、迟到成交仍回填纠正），只是不再挡新单：
        # 180s 内 /orders 与 /deals 双双查不到，几乎只能是「没报到柜台」，而真在途
        # 的单会在 /orders 里被 order_ref 追平（那时不打标记、继续占门）。
        op = "buy" if order.trade_type == TradeType.BUY else "sell"
        inflight = db.query(LiveOrder).filter(
            LiveOrder.live_session_id == self.session_id,
            LiveOrder.portfolio_strategy_id == order.portfolio_id,
            LiveOrder.strategy_id == order.strategy_id,
            LiveOrder.stock_code == order.stock_code,
            LiveOrder.trade_type == op,
            LiveOrder.status.in_(["submitted", "partial"]),
            or_(
                LiveOrder.error_message.is_(None),
                ~LiveOrder.error_message.like(_UNTRACEABLE_MARKER + "%"),
            ),
        ).first()
        if inflight is not None:
            logger.info(
                "skip inflight %s %s %s bar=%s (order %s still %s)",
                op.upper(), order.stock_code, order.signal_name,
                order.bar_time, inflight.id, inflight.status,
            )
            self._rec_live(
                "inflight_skip", "block", portfolio, order,
                message="同向在途单未确认 order=%s status=%s" % (inflight.id, inflight.status),
            )
            order._submit_reason = "同向在途单未确认（order=%s）" % inflight.id
            # 未发出、无重复成交风险；在途单收敛后可安全重排（P0-1 2026-11-24）
            order._safe_to_retry = True
            return
        # 人工核对闸（2026-11-11）：桥通道超过 grace 仍无法追溯的单不再判 rejected，
        # 而是打 bridge_order_manual_review 标记留在途（柜台可能仍挂着旧单）。这里挡住
        # 同 (组合策略, 策略, 代码, 方向) 的自动重报，直到人工核对或柜台回读终态——
        # 防止「旧单还在柜台 + 平台又报一张」的双份成交。只拦同向：反向单是独立决策，
        # 仍走各自的资金/持仓/槽位闸。
        review = db.query(LiveOrder).filter(
            LiveOrder.live_session_id == self.session_id,
            LiveOrder.portfolio_strategy_id == order.portfolio_id,
            LiveOrder.strategy_id == order.strategy_id,
            LiveOrder.stock_code == order.stock_code,
            LiveOrder.trade_type == op,
            LiveOrder.status.in_(["submitted", "partial"]),
            LiveOrder.error_message.startswith(_MANUAL_REVIEW_MARKER,
                                              autoescape=True),
        ).first()
        if review is not None:
            logger.error(
                "block %s %s %s: order %s awaits manual review "
                "(untraceable past grace, avoid duplicate fill)",
                op.upper(), order.stock_code, order.signal_name, review.id,
            )
            self._rec_live(
                "manual_review", "block", portfolio, order,
                message="同向委托 %s 超过 grace 仍无法追溯，已保留在途等待人工核对，"
                        "禁止自动重报" % review.id,
            )
            order._submit_reason = "同向委托 %s 待人工核对" % review.id
            # 未发出、无重复成交风险；人工核对收敛后可安全重排（P0-1 2026-11-24）
            order._safe_to_retry = True
            return
        # 外部/人工成交覆盖闸（2026-12-15）：同一逻辑单已由人工在客户端点发送成交
        # 并记为 external_deal → 绝不再重复报同一单。deferred 重放路径因
        # _deferred_retry_count>0 会跳过下方 bought_today 排重（同单续做语义），
        # 导致「集合竞价手动成交 + 09:30 开盘档又报一次」。BUY/SELL 对称。
        # 2026-12-23 修正（问题 A/D）：
        # - 部分覆盖（人工成交 3000 / 本单 6000）不再全量重放，按差额只补剩余量；
        # - 覆盖查询异常（None）按「已覆盖」处理，本单不报（fail-closed，与竞价侧
        #   「查询失败按已报出」同向），不再 fail-open 放行。
        cover_day = (
            order.signal_bar_date
            or (order.bar_time.date() if order.bar_time is not None else None))
        ext_cover = self._external_trade_cover(
            db, order.portfolio_id, order.strategy_id, order.stock_code, op,
            cover_day)
        if ext_cover is None:
            logger.warning(
                "skip %s %s %s: external cover query failed → treat as covered "
                "(fail-closed, no re-report; session %s)",
                op.upper(), order.stock_code, order.signal_name, self.session_id)
            self._rec_live(
                "external_covered", "block", portfolio, order,
                message="人工/外部成交覆盖查询失败（覆盖未知）→ 按已覆盖处理，"
                        "本单不报，等下一轮复核")
            order._submit_reason = "外部成交覆盖查询失败（按已覆盖处理）"
            # 未发出、无重复成交风险；查询恢复后可安全重排
            order._safe_to_retry = True
            return
        if ext_cover > 0:
            requested_qty = int(order.quantity or 0)
            if ext_cover >= requested_qty:
                logger.warning(
                    "skip duplicate %s %s %s: already covered by external/manual "
                    "trade %d shares (order qty %s, session %s)",
                    op.upper(), order.stock_code, order.signal_name, ext_cover,
                    order.quantity, self.session_id)
                self._rec_live(
                    "external_covered", "block", portfolio, order,
                    message="人工/外部成交已覆盖本单（累计 %d 股）→ 跳过重复报单"
                            % ext_cover)
                order._submit_reason = "人工/外部成交已覆盖（%d 股）" % ext_cover
                return
            # 部分覆盖：只补「本单数量 − 已覆盖股数」的差额，绝不全量重放。
            remaining = requested_qty - ext_cover
            lot = 100
            try:
                lot = int(portfolio._lot(order.stock_code) or 100)
            except Exception:  # noqa: BLE001 — 手数取不到按 100 股
                lot = 100
            min_amount = _EXTERNAL_COVER_MIN_REMAINDER_AMOUNT
            est_amount = Decimal(str(order.price or 0)) * Decimal(remaining)
            if remaining < lot or est_amount < min_amount:
                logger.warning(
                    "skip %s %s %s: partial external cover %d/%d leaves %d share(s) "
                    "(lot %d, amount %s < %s) → 不足一手/低于最小金额，放弃本次报单 "
                    "(session %s)",
                    op.upper(), order.stock_code, order.signal_name, ext_cover,
                    requested_qty, remaining, lot, fmt_money(est_amount),
                    fmt_money(min_amount), self.session_id)
                self._rec_live(
                    "external_covered", "block", portfolio, order,
                    message=("人工/外部成交部分覆盖（%d/%d 股）：剩余 %d 股不足一手或"
                             "低于最小金额 %s（约 %s），放弃本次报单，不做全量重放"
                             % (ext_cover, requested_qty, remaining,
                                fmt_money(min_amount), fmt_money(est_amount))),
                    requested_qty=requested_qty, final_qty=0,
                )
                order._submit_reason = (
                    "人工/外部成交部分覆盖后剩余不足一手（%d 股）" % remaining)
                return
            logger.warning(
                "partial external cover %s %s %s: %d/%d shares covered → submit "
                "only remaining %d (session %s)",
                op.upper(), order.stock_code, order.signal_name, ext_cover,
                requested_qty, remaining, self.session_id)
            self._rec_live(
                "external_covered", "partial", portfolio, order,
                message=("人工/外部成交部分覆盖（%d/%d 股）→ 只补剩余 %d 股，"
                         "不全量重放" % (ext_cover, requested_qty, remaining)),
                requested_qty=requested_qty, final_qty=remaining,
            )
            order.quantity = remaining
        # 批次1 外部信号改造：BUY 槽位/排重闸（SELL 不受限——风控卖出必须放行）。
        # ① 槽位闸：已持仓数 + 本策略在途 BUY 单数 >= max_positions → 拦截
        # （portfolio.on_bar 的 OPEN 闸用内存 _pending_orders 口径，此处用 DB
        # 口径兜底——跨池回填/重启恢复的在途单不漏数）。已持仓股票的 BUY
        # （ADD 补仓）不占新槽位，槽位闸不适用；拆单子单豁免（同一笔逻辑单的
        # 等量切片，槽位/排重按父单口径判定）。
        # ② 排重闸（T+1）：该策略该股票当日已有 BUY 成交（live_trades）→ 重复
        # 信号拦截——通达信条件预警是电平信号会反复触发，当日二次开仓不交易。
        if (order.trade_type == TradeType.BUY
                and not getattr(order, "_split_child", False)
                and not self._split_children.get(
                    (order.strategy_id, order.stock_code))):
            # 拆单队列在途（同策略同股）→ 本单是大额拆单的后续信号，
            # 交由 _maybe_split_order 排队（既有拆单语义，闸门不拦）。
            held_pos = ctx.positions.get(order.stock_code)
            # 等权模式（2026-12-23，默认关）：显式跳过槽位闸——不设持仓上限，
            # 由执行批次的等权定量与单仓上限约束仓位。
            if ((held_pos is None or held_pos.quantity <= 0)
                    and not getattr(
                        ctx, "unlimited_equal_weight_enabled", False)):
                pos_limit = self._slot_limit(portfolio, ctx)
                # 槽位只数「平台自己买入成交过」的持仓（方案 A）：外部/手工导入仓
                # （如 510050）不占名额；None=该策略未配置 → 跳过槽位闸（见 _slot_limit）
                held = self._platform_held_count(ctx)
                inflight_buys = db.query(LiveOrder).filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.portfolio_strategy_id == order.portfolio_id,
                    LiveOrder.strategy_id == order.strategy_id,
                    LiveOrder.trade_type == "buy",
                    LiveOrder.status.in_(["submitted", "partial"]),
                ).count()
                if pos_limit is not None and held + inflight_buys >= pos_limit:
                    logger.info(
                        "skip buy %s %s: positions full (%d platform held + %d inflight >= %d)",
                        order.stock_code, order.signal_name,
                        held, inflight_buys, pos_limit,
                    )
                    self._rec_live(
                        "position_full", "block", portfolio, order,
                        message="槽位已满：平台买入持仓 %d + 在途 BUY %d >= max_positions %d，"
                                "跳过 BUY" % (held, inflight_buys, pos_limit),
                    )
                    order._submit_reason = "槽位已满（max_positions=%d）" % pos_limit
                    # 未发出、无重复成交风险；槽位释放后可安全重排（P0-1 2026-11-24）
                    order._safe_to_retry = True
                    return
            # T+1 排重按订单 bar_time 的自然日（bar 驱动口径，与收盘/日历闸一致；
            # bar_time 缺省回退当前上海时间）。
            ref_day = (order.bar_time or now_shanghai()).date()
            day_start = datetime(ref_day.year, ref_day.month, ref_day.day)
            # P1#12（2026-11-16）：同一张逻辑单的续做不是新信号——追价重下
            # （_requote_after_timeout_cancel / _requote_after_cancel_converged）与
            # 「拒单/盘前越价撤单 → 回 deferred 重试」（_requeued_for_retry /
            # _deferred_retry_count）带的都是**原单未成交剩余量**。若仍走信号级
            # bought_today 排重，BUY 一旦 partial 成交（如 300/800），剩余量追价重下
            # 会被判「当日已买过」直接拦掉，剩量静默丢失、与回测口径偏离。
            # 这里只绕 bought_today（槽位/在途/bar 幂等闸照旧）；对**新信号**的
            # bought_today 仍保持严格（同日同策略同代码只买一次，保守方向）。
            same_order_continuation = (
                bool(getattr(order, "_requote", False))
                or bool(getattr(order, "_requeued_for_retry", False))
                or int(getattr(order, "_deferred_retry_count", 0) or 0) > 0
                # 人工补单/人工平仓（I1）：人工明确要求，不受「当日同股只买一次」
                # 信号级排重约束（槽位/在途/资金闸照旧）
                or bool(getattr(order, "_manual_order", False))
            )
            if same_order_continuation:
                logger.info(
                    "skip bought_today dedupe for same-order continuation: %s %s "
                    "qty=%s bar=%s (session %s)",
                    order.stock_code, order.signal_name, order.quantity,
                    order.bar_time, self.session_id,
                )
            else:
                bought_today = db.query(LiveTrade).filter(
                    LiveTrade.live_session_id == self.session_id,
                    LiveTrade.portfolio_strategy_id == order.portfolio_id,
                    LiveTrade.strategy_id == order.strategy_id,
                    LiveTrade.stock_code == order.stock_code,
                    LiveTrade.trade_type == "buy",
                    LiveTrade.trade_time >= day_start,
                    # P1#10（2026-11-16）：补上界。旧查询只有下界，一条异常的未来时间
                    # 成交行（桥回执时间错位/脏数据）会让该策略该股票被永久判定「当日
                    # 已买过」而永久阻断后续 BUY。
                    LiveTrade.trade_time < day_start + timedelta(days=1),
                ).first()
                if bought_today is not None:
                    logger.info(
                        "skip duplicate-signal buy %s %s: already bought today "
                        "(trade %s order %s)",
                        order.stock_code, order.signal_name,
                        bought_today.id, bought_today.live_order_id,
                    )
                    self._rec_live(
                        "duplicate_signal", "block", portfolio, order,
                        message="同股当日已有 BUY 成交（trade %s，T+1 排重），跳过重复信号"
                                % bought_today.id,
                    )
                    order._submit_reason = "同股当日已有成交（T+1 排重）"
                    return
        # ①' M1 半自动审批队列（2026-11-18）：manual 模式下的**开仓类**新单不直接
        # 下发，先入队等人工批准。入队点选在「全部非资金闸门已过、尚未拆单/落库」
        # 处：资金/T+1/涨跌停/在途/时段等闸门在批准时以「当下」重走一遍（见
        # approve_approval），因此队列里存的只是信号意图与目标量。
        # 卖出默认豁免（延迟止损 = 让风控失效）；批准回放（_approval_passed）与
        # 追价/拆单子单/人工单同样不得再次入队。
        if (self._is_manual_mode()
                and not getattr(order, "_approval_passed", False)
                and not getattr(order, "_manual_order", False)
                and not getattr(order, "_split_child", False)
                and not getattr(order, "_requote", False)
                and not self._approval_exempt(order)):
            self._enqueue_approval(db, portfolio, order, period)
            order._submit_reason = "已转入人工审批队列"
            return
        # ① 金额硬顶价格保护必须在最终审批/拆单前完成：保护限价变更后，
        # cap_quantity 与单仓预算守卫都按同一委托价定量；父单先封顶再拆单，
        # 子单总额不会突破本单上限。人工审批队列在批准回放时也会重新走到这里。
        price_type = self._protect_buy_amount_cap(
            portfolio, order, ctx, price_type)
        # ① 审批 + 拆单 + submitted 落库注册：整段在 _book_lock 内完成
        # （P1#5，2026-11-16）。旧实现 BUY 资金上限（读 _pending_orders 预留）在锁外
        # 算、pending 注册在锁内做；deals 池的 requote 重下与主池新单并发时会同时
        # 看到同一笔尚未预留的现金 → 双份占用（超买）。现在「算 cap → 拆单 →
        # 写库 + 在途注册」同一临界区，窗口内无其他线程插入。
        # 记账锁范围必须把写库语句一起包住：若本线程先 flush（持有 sqlite 写锁）
        # 再去等 _book_lock，而 deals 池正持 _book_lock 做 commit，就会互相等待
        # 到 sqlite busy timeout（~5s）并丢掉一轮成交回填。故先取锁再落库。
        # 在途表增删与 deals 池的 sync_pending_orders（按 DB 查询整表替换）串行化：
        # dict 写入与 commit 必须同锁——否则 DB 查询先于 commit 的整表替换会把本单
        # 丢掉，该 bar 的 inflight_opens 占位失效（max_positions 漏计 → 超开一仓），
        # 且 _tick_split_children 遍历期间并发增删会抛
        # "dictionary changed size during iteration"（整轮回填作废）。
        # _book_lock 为 RLock，_requote_* / _maybe_split_order / _reserved_buy_cash
        # 在锁内二次进入安全；锁序仍为 _book_lock → get_tdx_lock，无反向获取。
        registered = self._approve_split_and_register(
            db, portfolio, order, ctx, period)
        if registered is None:
            # 审批/成交量/幂等/拆单队列拦截：reason 已在 _approve_split_and_register
            # 或默认值里给出，这里只保证 outcome 为 blocked。
            return
        live_order, bar_mark_key, had_deferred_row = registered
        # I1：把落库行 id 挂回订单，人工补单 / 人工平仓据此判断「已受理 vs 闸门拦截」
        order._live_order_id = live_order.id
        # M1：批准回放路径把真正提交的 live_orders.id 挂到订单对象上回传
        # approve_approval——经 order 传递（2026-11-28 审计修复）避免共享变量
        # `_approval_submitted_id` 在并发批准不同审批单时串号
        if getattr(order, "_approval_passed", False):
            order._approval_submitted_id = live_order.id
            self._approval_submitted_id = live_order.id
        # 审批用的 Position 在临界区内取得；这里重取同一对象供 execute 二次审批/回填用
        # （approve 中 BUY 首次建仓已保证存在，SELL 取不到则为 None，语义与旧代码一致）。
        pos = ctx.positions.get(order.stock_code)
        # THS file_builtin 入队标记：place_order 秒回 None 但指令已写入
        # 交接文件时非 None（=本单确定性 order_id）。其它通道恒 None。
        enqueued_oid: Optional[str] = None
        # 入队标记哨兵：本次 execute 若在前置审批就失败，place_order 根本不会被调用，
        # dispatcher 的 last_enqueued_order_id 会残留「上一单」的值。比较哨兵后
        # 只有本次新写入的标记才算入队，避免把 approval failed 误判成已受理。
        prev_enqueued_oid = getattr(self._dispatcher, "last_enqueued_order_id", None)
        # 「已受理未认领」哨兵（TDX）：place_order 柜台受理成功但回查窗口内委托表
        # 未见该单 → 返回 None 并留本单 order_id 标记。与入队哨兵同理，只有本次
        # 新写入的标记才有效，避免残留值把 approval failed 误判成已受理。
        prev_unconfirmed_oid = getattr(
            self._dispatcher, "last_unconfirmed_order_id", None)
        # P0-1：柜台委托号哨兵（桥受理应答带 cl_ord_id）——与上面两个哨兵同理，
        # 用于判定「请求是否已真正发出」，决定异常时能否安全回滚。
        prev_broker_oid = getattr(self._dispatcher, "last_broker_order_id", None)
        try:
            # 2026-12-01：放行/顺延/补报类订单提交前必须按**当日**涨跌停重算区间
            # 并夹价（行情直给优先、配置幅度兜底）；区间算不出来就不报单，回队
            # 等下一窗口，绝不用旧价硬撞柜台（002011/601100/002130/002422/300019
            # 被柜台判「价格错误，超过涨跌停限制」的根因修复）。
            if self._is_release_like(order):
                limit_reason = self._release_price_guard(order)
                if limit_reason is not None:
                    self._requeue_price_unavailable(
                        db, portfolio, order, live_order, limit_reason)
                    order._submit_reason = "价格区间不可得：%s" % limit_reason
                    return
            # 涨跌停前置校验（price_limit_check_enabled 配置门控，通道无关，
            # 口径与回测同源）：approve（cap_quantity）之后、place_order 之前。
            # 返回拒绝原因 → raise BridgeOrderRejected 沿用既有拒单路径
            # （rejected 落库 + 决策事件 + SSE 回显原因）。配置关闭 → 完全跳过；
            # 通道未实现该校验（测试替身/未来新通道）→ 视为 fail-open 放行。
            check_price_limit = getattr(
                self._dispatcher, "check_price_limit", None)
            if portfolio.price_limit_check_enabled and check_price_limit is not None:
                reason = check_price_limit(
                    order.stock_code,
                    "buy" if order.trade_type == TradeType.BUY else "sell",
                    order.price,
                )
                if reason is not None:
                    raise BridgeOrderRejected(reason)
            # ② 再发 passorder（apply=False：submitted 阶段不更新账户持仓）
            # B-2：execute 内部二次 cap_quantity/approve 同样透传敞口上限
            # （跳空/价格变动后的重批与首审同口径）。
            # Fix4：buy_fee_cfg 透传组合费用口径——execute 发单前做 BUY
            # 费用感知前置钳制（approve 只卡价×量，尾款不足佣金会透支
            # 虚拟现金；桥通道无法发单后改量重发）。
            trade = self._engine.execute(
                order, portfolio.account, pos, apply=False,
                buy_fee_cfg=self._buy_fee_cfg(portfolio),
                price_type=price_type,
                **self._exposure_kwargs(portfolio, ctx, order),
            )
        except BridgeUnavailableError:
            # 桥离线：标 rejected + 置离线暂停（_on_bar 上层心跳循环据此暂停下单）
            live_order.status = "rejected"
            live_order.error_message = "bridge unavailable"
            # P2-6：下单时才发觉的断线也要记缺口起点（心跳在本轮开头可能还是通的）
            self._mark_bridge_offline(now_shanghai())
            self._rec_live(
                "bridge_unavailable", "reject", portfolio, order,
                message="桥离线（dispatcher 不可达）",
            )
            order._submit_reason = "桥离线（dispatcher 不可达）"
            with self._book_lock:
                self._pending_orders.pop(live_order.id, None)
                self._emit("order", {
                    "portfolio_id": portfolio.portfolio_id,
                    "order_id": live_order.id,
                    "status": "rejected",
                    "stock_code": live_order.stock_code,
                    "trade_type": (live_order.trade_type or "").upper(),
                    "quantity": live_order.quantity,
                    "bar_time": live_order.bar_time.isoformat() if live_order.bar_time else None,
                    "error_message": strip_status_markers(live_order.error_message)[0],
                })
                db.commit()
            return
        except BridgeOrderRejected as e:
            # P1-3（2026-11-11）：价格闸拦截 / 桥明确拒单不再一次性作废——按回测
            # 口径回 deferred（次一交易日 due 窗口或同一交易日 09:31 首根 bar 再试），
            # 受 _DEFERRED_RETRY_MAX 上限约束；只有参数错误/资金不足/通道不支持这类
            # 真错误（_is_retryable_reject=False）或次数用尽才落终态 rejected。
            # 回显桥侧真实原因（此前被吞成笼统 "approval failed"，真机查不了原因）。
            # 2026-12-01：把「窗口被遮挡/未见到行」归类成「可自动恢复 / 需人工」，
            # 直接写进回队事件，避免运维只能读原始文案。
            _hint_level, _hint_text = _unconfirmed_recoverability(str(e))
            if _is_retryable_reject(e) and self._requeue_rejected_order(
                    db, portfolio, order, live_order, str(e),
                    event_message=(
                        "下单确认失败（%s）：回 deferred 等下一窗口重试"
                        "（第 %d/%d 次尝试；可恢复性=%s：%s）"
                        % (str(e),
                           int(getattr(order, "_deferred_retry_count", 0) or 0) + 2,
                           _DEFERRED_RETRY_MAX + 1, _hint_level, _hint_text))):
                order._submit_outcome = _SUBMIT_DEFERRED
                order._submit_reason = "桥拒单可重排：%s" % str(e)
                return
            live_order.status = "rejected"
            live_order.error_message = str(e)
            order._submit_reason = "桥拒单：%s" % str(e)
            # 终态拒单不得留在 deferred 队列里（否则同一逻辑单会被反复重试）
            if any(id(o) == id(order) for o in self._signal_bar_deferred):
                with self._book_lock:
                    self._signal_bar_deferred[:] = [
                        o for o in self._signal_bar_deferred if id(o) != id(order)]
            self._rec_live(
                "bridge_rejected", "reject", portfolio, order,
                message="桥业务拒单: %s" % str(e),
            )
            with self._book_lock:
                self._pending_orders.pop(live_order.id, None)
                self._emit("order", {
                    "portfolio_id": portfolio.portfolio_id,
                    "order_id": live_order.id,
                    "status": "rejected",
                    "stock_code": live_order.stock_code,
                    "trade_type": (live_order.trade_type or "").upper(),
                    "quantity": live_order.quantity,
                    "bar_time": live_order.bar_time.isoformat() if live_order.bar_time else None,
                    "error_message": strip_status_markers(live_order.error_message)[0],
                })
                db.commit()
            return
        except Exception as e:  # noqa: BLE001 — P0-1：兜住 TDXLockTimeout 等非 Bridge* 异常
            # P0-1（2026-11-12）：旧实现只捕 BridgeUnavailableError / BridgeOrderRejected，
            # TDXLockTimeout（TQ 锁超时）等其它异常直接外抛 → DB 留 submitted 幻影行、
            # `_pending_orders` 留幻影在途（`_dedupe_inflight_sells` 把同码同向重试判死）、
            # 本 bar 幂等标记已占键（重试被唯一索引静默拦下）→ 当天该信号永久丢失。
            # 语义：**只有「dispatcher 明确还没返回 order_id」才允许回滚**。
            detail = "%s: %s" % (type(e).__name__, e)
            if self._dispatcher_may_have_sent(
                    prev_enqueued_oid, prev_unconfirmed_oid, prev_broker_oid):
                # 请求已发出（柜台可能已受理）：保留 submitted，绝不回滚成 rejected
                # ——否则真实在途单脱离跟踪（无 ref、成交不回填、无法撤）。
                live_order.error_message = (
                    "submit_error_after_send: %s（请求已发出，柜台状态待核对，"
                    "保留 submitted 等回填/超时收口）" % detail)[:500]
                self._rec_live(
                    "submit_error", "keep", portfolio, order,
                    message=("发单后异常（%s）：请求已发出，保留 submitted 待核对，"
                             "不回滚、不重报" % detail),
                )
                with self._book_lock:
                    db.commit()
                detach_loaded(db, live_order)
                # 请求已发出、柜台可能已受理：按「已受理」上报（不谎报被拦）。
                order._submit_outcome = _SUBMIT_SUBMITTED
                order._submit_reason = "发单后异常，请求已发出待核对"
                raise
            # 明确未发出：同事务回滚幻影（订单行 / 在途集合 / bar 幂等标记）
            self._rec_live(
                "submit_error", "rollback", portfolio, order,
                message=("发单异常（%s）且请求未发出：回滚本单（不留在途、不占 bar 标记）"
                         % detail),
            )
            if had_deferred_row and self._requeue_rejected_order(
                    db, portfolio, order, live_order,
                    "submit_error: %s" % detail):
                # 放行单：回 deferred 可重排（受既有次数上限约束），并清掉本次写入的
                # bar 标记，避免重试被 `_mark_bar_processed` 唯一索引静默拦下。
                self._clear_bar_mark(db, bar_mark_key)
                order._submit_outcome = _SUBMIT_DEFERRED
                order._submit_reason = "发单异常已回顺延队列（可重排）"
                return
            live_order.status = "rejected"
            live_order.error_message = ("submit_error: %s" % detail)[:500]
            with self._book_lock:
                # 摘掉幻影在途；`_reserved_buy_cash` 按在途单实时汇总，pop 即释放预留
                self._pending_orders.pop(live_order.id, None)
                self._emit("order", {
                    "portfolio_id": portfolio.portfolio_id,
                    "order_id": live_order.id,
                    "status": "rejected",
                    "stock_code": live_order.stock_code,
                    "trade_type": (live_order.trade_type or "").upper(),
                    "quantity": live_order.quantity,
                    "bar_time": live_order.bar_time.isoformat() if live_order.bar_time else None,
                    "error_message": strip_status_markers(live_order.error_message)[0],
                })
                db.commit()
            detach_loaded(db, live_order)
            self._clear_bar_mark(db, bar_mark_key)
            order._submit_reason = "发单异常且请求未发出（已回滚）"
            raise
        if trade is None:
            # 2026-12-15 批量推送模式（tdx batch_row / batch_auto）：dispatcher 已把
            # 本单推入「交易信号」窗口并入批（等合并窗口后统一一次 OCR 点击），返回
            # None + last_submit_state=batch_queued。语义同「已受理未认领」保持
            # submitted（不判拒单、不丢在途），但不写未认领告警；批量结果由
            # _tick_deals 的 _consume_tdx_batch_confirm_results 消费：未点击任何
            # 『发送』→ 立即回 deferred；已点击 → 等 _poll_deals legacy 回查认领。
            batch_key = getattr(self._dispatcher, "last_batch_order_key", None)
            if (batch_key
                    and str(getattr(self._dispatcher, "last_submit_state", "") or "")
                    == "batch_queued"
                    and batch_key == self._dispatcher.order_id(order)):
                live_order.bridge_order_id = batch_key
                live_order.error_message = None
                order._submit_outcome = _SUBMIT_SUBMITTED
                order._submit_reason = "已推送「交易信号」窗口，批量确认中"
                if order.trade_type == TradeType.SELL:
                    self._t1_checker.consume_available(
                        order.stock_code, order.quantity)
                self._batch_confirm_watch[batch_key] = {
                    "live_order_id": live_order.id,
                    "portfolio_id": live_order.portfolio_strategy_id,
                    "strategy_id": live_order.strategy_id,
                    "ts": time.monotonic(),
                }
                db.commit()
                detach_loaded(db, live_order)
                logger.info(
                    "order accepted (batch-pending confirm): id=%s %s %s qty=%s "
                    "key=%s (session %s)",
                    live_order.id, order.trade_type.value, order.stock_code,
                    live_order.quantity, batch_key[:8], self.session_id,
                )
                return
            # TDX：柜台已受理（ErrorId=0）但委托表暂未见该单——**保持 submitted**，
            # 绝不能判 rejected（真实在途单会脱离跟踪：无 ref、成交不回填、无法撤，
            # 虚拟持仓/现金与柜台脱节）。后续 poll_deals 每轮仍做 legacy 模糊认领，
            # 最坏 180s expire 收口；SELL 先扣本 bar 可用量防同 bar 二次卖出。
            unconfirmed_oid = getattr(
                self._dispatcher, "last_unconfirmed_order_id", None)
            if (unconfirmed_oid and unconfirmed_oid != prev_unconfirmed_oid
                    and unconfirmed_oid == self._dispatcher.order_id(order)):
                live_order.bridge_order_id = self._dispatcher.order_id(order)
                # 受理应答已带柜台委托号（掘金 cl_ord_id）时同样受理即落库：桥的
                # /orders 回读常常当场查不到该单（当日委托查询不含废单、桥重启丢
                # 内存台账），不能因此丢掉唯一的精确认领键。DB 是记帐真相。
                broker_oid = getattr(self._dispatcher, "last_broker_order_id", None)
                if broker_oid and live_order.order_ref is None:
                    live_order.order_ref = str(broker_oid)
                # 原因优先取 dispatcher 的可读线索（HTTP 桥：超时/无委托标识/回查
                # 未确认；TDX：委托表暂未见），无则回退通道无关文案。
                live_order.error_message = (
                    getattr(self._dispatcher, "last_unconfirmed_message", None)
                    or "已受理未认领：委托表暂未见，等待回填/超时收口"
                )
                # 不再重复推 order/submitted：落库前已推过一次（见上方 _persist_order_submitted
                # 之后的 _emit），此处只补一条 order_unconfirmed 决策事件说明「已受理未认领」，
                # 前端不会看到两条一模一样的「提交」事件。error_message 已写进
                # live_order（随下次 order 事件/详情接口带出）。
                self._rec_live(
                    "order_unconfirmed", "warn", portfolio, order,
                    message="柜台已受理但暂未认领委托号，保持 submitted 等待回填",
                )
                order._submit_outcome = _SUBMIT_SUBMITTED
                order._submit_reason = "柜台已受理未认领（等待回填）"
                if order.trade_type == TradeType.SELL:
                    self._t1_checker.consume_available(
                        order.stock_code, order.quantity)
                db.commit()
                # 在途集合只存已加载的 detached 对象（commit 已把它置为 expired）
                detach_loaded(db, live_order)
                logger.warning(
                    "order accepted but unclaimed: id=%s %s %s qty=%s (session %s)",
                    live_order.id, order.trade_type.value, order.stock_code,
                    live_order.quantity, self.session_id,
                )
                return
            # THS file_builtin：place_order 已把指令写入交接文件并秒回 None
            # → 本单已受理入队，保持 submitted 等内置执行器执行 + UI 回填
            # 链路确认成交（执行失败单由执行器落 results rejected 回执，
            # 残留 submitted 单由 180s expire 兜底标 rejected）。
            enqueued_oid = getattr(self._dispatcher, "last_enqueued_order_id", None)
            if (enqueued_oid and enqueued_oid != prev_enqueued_oid
                    and enqueued_oid == self._dispatcher.order_id(order)):
                logger.info(
                    "order enqueued to ths handoff: id=%s %s %s qty=%s (session %s)",
                    live_order.id, order.trade_type.value, order.stock_code,
                    live_order.quantity, self.session_id,
                )
            else:
                # 兜底：execute 内部审批不过（前置 cap 与 execute 间账户变化）
                # 或桥返回 {ok:false} 无 error（非 JSON 故障路径，#24）→ rejected
                live_order.status = "rejected"
                live_order.error_message = "approval failed"
                self._rec_live(
                    "approval_failed", "reject", portfolio, order,
                    message="发单兜底失败（审批不过/桥返回 ok:false 无原因）",
                )
                order._submit_reason = "发单兜底失败（审批不过/桥无原因）"
                with self._book_lock:
                    self._pending_orders.pop(live_order.id, None)
                    self._emit("order", {
                        "portfolio_id": portfolio.portfolio_id,
                        "order_id": live_order.id,
                        "status": "rejected",
                        "stock_code": live_order.stock_code,
                        "trade_type": (live_order.trade_type or "").upper(),
                        "quantity": live_order.quantity,
                        "bar_time": live_order.bar_time.isoformat() if live_order.bar_time else None,
                        "error_message": strip_status_markers(live_order.error_message)[0],
                    })
                    db.commit()
                return
        # ③ 桥受理成功：回写幂等 order_id，尝试同步定位 OrderRef（失败下轮回填再找）
        live_order.bridge_order_id = self._dispatcher.order_id(order)
        # 受理即落柜台委托号（掘金 cl_ord_id）：DB 是记帐真相——桥进程重启会丢内存
        # 台账（废单/已成交行当日委托查询也不回显），只有 DB 里的 order_ref 重启后仍
        # 能精确认领；后续 /orders、/deals 均按该 ref 匹配，无需再靠模糊匹配。
        # 注意：bridge_order_id 保持确定性 oid（其前 20 位是写进柜台的 remark 认领键），
        # 不能被 cl_ord_id 覆盖，两者语义不同。
        broker_oid = getattr(self._dispatcher, "last_broker_order_id", None)
        if broker_oid and live_order.order_ref is None:
            live_order.order_ref = str(broker_oid)
        # THS file_builtin：指令刚入队、执行器尚未真正下单，立即回查只会
        # 碰到 120s 认领窗内的同形状旧单（误绑 → 成交回填张冠李戴）。
        # ref 留 None，执行器下单后由 /deals 回填周期再定位（彼时本单是
        # 最新同形状行，与 direct 模式同一口径）。
        if enqueued_oid != live_order.bridge_order_id:
            # 批次2：提交时认领必须携带 DB 已占 refs——TDX/THS legacy 模糊匹配按
            # 代码+方向+数量认领，同票同向等量的后续单（拆单等量子单/同量重下）
            # 若 claimed 为空会把在提交窗口内可见的前单委托行绑到自己头上 →
            # /deals 按 ref 双份回填 → 持仓翻倍。带全量已占 ref 后前单被排除，
            # 只能绑自己的委托行（找不到则留 None 下轮回填再找，行为不变）。
            claimed_refs_now = {
                r[0] for r in db.query(LiveOrder.order_ref).filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.order_ref.isnot(None),
                ).all()
            }
            self._try_match_order_ref(live_order, claimed_refs=claimed_refs_now)
        # F6：SELL 已发单成功 → 从 bar 可用量扣减（同 bar 后续 SELL 见递减后的值，
        # 避免 A 卖 600+B 卖 400 超券商 available；扣过量钳到 0，券商端仍兜底）。
        if order.trade_type == TradeType.SELL:
            self._t1_checker.consume_available(order.stock_code, order.quantity)
            self._recover_t1_blocks(order.stock_code, trigger="sell_submitted")
        db.commit()
        # 在途集合只存已加载的 detached 对象（commit 已把它置为 expired；session
        # 在本批结束即 close，不摘出会变成 detached+expired → 下一根 bar 读
        # 在途单属性抛 DetachedInstanceError，打断整批提交）
        detach_loaded(db, live_order)
        logger.info(
            "order accepted: id=%s %s %s %s qty=%s price=%s bar=%s (session %s)",
            live_order.id, order.trade_type.value, order.stock_code,
            order.signal_name, live_order.quantity, live_order.price,
            order.bar_time, self.session_id,
        )
        order._submit_outcome = _SUBMIT_SUBMITTED
        order._submit_reason = ""
        return _SUBMIT_SUBMITTED

    def _approve_split_and_register(
        self, db: Session, portfolio: Portfolio, order: OrderEvent, ctx,
        period: Optional[str],
    ) -> Optional[tuple]:
        """审批 + 拆单 + submitted 落库注册，整段持 ``_book_lock``（P1#5）。

        返回 ``(live_order, bar_mark_key, had_deferred_row)``；``None`` = 本单被
        审批/成交量/幂等闸挡下或已转拆单队列，调用方直接 return（不下单）。

        **为什么必须在同一临界区**：旧实现里 BUY 资金上限 ``_buy_available_cash``
        （读 ``_pending_orders`` 预留）在锁外计算，pending 注册在锁内做；deals 池的
        ``_requote_after_cancel_converged`` 重下与主池新单并发时，两边都能在对方
        注册前读到同一笔未预留现金 → 双份占用同一笔钱（超买）。现在「算 cap →
        审批 → 拆单 → 写库 + 在途注册」之间不存在其他线程插入窗口。

        锁语义：``_book_lock`` 是 RLock——``_maybe_split_order`` 内部再取锁、
        ``_reserved_buy_cash`` 内部再取锁都安全；锁序仍恒为
        ``_book_lock → get_tdx_lock``（本方法内无反向获取）。
        ``place_order`` 仍在锁外执行（例外是拆单子单 1 的递归提交：它本来就在
        ``_maybe_split_order`` 的锁内提交，属既有行为，未改变）。
        """
        with self._book_lock:
            # BUY 首次建仓：确保 Position 存在（同回测 BacktestEngine；submitted 不 apply）
            pos = ctx.positions.get(order.stock_code)
            if pos is None and order.trade_type == TradeType.BUY:
                pos = Position(order.stock_code)
                ctx.positions[order.stock_code] = pos
            # F5/BUY 量上限：先定最终下单量（账户资金审批 / 桥 T+1 可用）再落
            # submitted——DB 下单量与实发一致，回填不误判 partial。None=不通过不下单。
            # B-2 策略级敞口上限：与回测 _exposure_kwargs 完全同式透传
            # （strategy_position_value/strategy_capital_limit），多策略上限之和
            # 可超 100% 时实盘敞口不再系统性大于回测。
            # （提交价不在此刷新：分钟级信号价=最新完成 bar 收盘（C6 刻意语义），
            # 真正跨日过期的 deferred 放行单在 _release_signal_bar_deferred 刷新。）
            # BUY 审批资金对齐：min(虚拟现金 − 本组合在途 BUY 预留, 真实可用×0.98)。
            # 预留从 _pending_orders 派生（同 bar 先提交的单尚未回填、账本现金未扣；
            # 真实可用快照在 bar 内可能滞后），逐单复核因此不会重复使用同一笔现金。
            cash_cap = None
            if order.trade_type == TradeType.BUY:
                cash_cap = self._buy_available_cash(portfolio)
            capped = self._engine.cap_quantity(
                order, portfolio.account, pos,
                available_cash_cap=cash_cap,
                **self._exposure_kwargs(portfolio, ctx, order),
            )
            if capped is None:
                logger.info(
                    "skip order %s %s %s: cap_quantity None（资金/持仓上限拦截，不下单）",
                    order.trade_type.value, order.stock_code, order.signal_name,
                )
                # P1（2026-11-09）：审批拦截必须留决策事件——否则工作台只看到信号、
                # 看不到「为什么没执行」（资金不足 / T+1 可卖量不足 / 仓位上限）。
                if order.trade_type == TradeType.SELL:
                    _block_msg = (
                        "T+1 可卖不足审批未通过（cap_quantity=None），本单不下单；"
                        "目标 %s 股" % order.quantity)
                else:
                    _block_msg = (
                        "资金/仓位审批未通过（cap_quantity=None），本单不下单；"
                        "目标 %s 股%s"
                        % (order.quantity,
                           ("，可用现金上限 %s" % cash_cap)
                           if cash_cap is not None else ""))
                self._rec_live(
                    "approval", "block", portfolio, order,
                    message=_block_msg,
                )
                order._submit_reason = "资金/T+1/仓位审批未通过"
                # 未发出、无重复成交风险；资金/可卖量/仓位任一放开后可安全重排
                # （P0-1 2026-11-24：旧逻辑仅凭 deferred 行存在就判 canceled → 漏单）
                order._safe_to_retry = True
                # B（2026-12-25，默认关）：T+1 可卖量整单挡下的**风控**卖单落
                # 「待平仓」状态（次一可卖时点无条件执行，不再重新评估阈值）。
                # 非 T+1 原因（资金/仓位上限）不落状态；开关关闭时函数首行返回。
                if order.trade_type == TradeType.SELL:
                    self._record_pending_risk_close_block(
                        db, portfolio, order, pos)
                return None
            order.quantity = capped
            # 成交量约束（实盘化，对齐回测 #2）：快照合成 bar 量 × volume_limit_ratio。
            # BUY 薄量拒单标 _volume_capped_out → 不落库不进在途（量足后的信号重试）。
            self._apply_volume_cap(order, portfolio)
            if getattr(order, "_volume_capped_out", False):
                # 薄量拒单由「量足后的新信号」重试，不是 deferred 重排：不放行 _safe_to_retry
                order._submit_reason = "成交量上限（薄量）拒单"
                return None
            # 批次2：TDX 大额拆单——资格命中则不提交原单，拆为等量子单队列：
            # 仅立即提交子单 1，其余由 _tick_split_children 在前子单成交回填后
            # 逐笔续发（F7 同向在途闸：前一子单未离场前续发必被拦；真实柜台按笔
            # 独立冻结资金，顺序提交不等成交会超预算——成交结算后子单审批现金才对）。
            # 资格判定在原单落库前——原单不落库，子单 1 带同 bar_time 落库，
            # 重启重驱同一信号由 D6 去重挡住，不会重复下单。
            # 残量顺延 chunk 是「同一逻辑单的补量」，已由闸门算过量；跳过拆单，
            # 避免残量 chunk 再被拆成子单队列（两套队列互相等待 → 死锁式停滞）。
            if (not getattr(order, "_volume_residual_chunk", False)
                    and self._maybe_split_order(db, portfolio, order, ctx, period)):
                return None
            # ① 先写 submitted + commit（I4 命门窗口闭合）；计入在途集合（G7 计数）
            # 放行的 deferred 单：删除 B-1 时落库的 deferred 旧行（防同一逻辑单双行）
            # 并在同事务内写 submitted 新行——外部任何时刻都看得到该单的足迹
            # （deferred 或 submitted 必居其一）。行 id 随单挂在 _deferred_row_id，
            # 重启 recover 重建的单同样带此标记（2026-11-09 起）。
            _dr = getattr(order, "_deferred_row_id", None)
            # P0-1：放行单标记（异常回滚时决定「回 deferred 重排」还是「落 rejected」）
            had_deferred_row = bool(_dr)
            # P0-1：本次写入的 bar 幂等标记键（回滚时必须清掉，否则同 bar 重试被判重）
            bar_mark_key = None
            if _dr:
                db.query(LiveOrder).filter(LiveOrder.id == _dr).delete()
                order._deferred_row_id = None
            live_order = self._persist_order_submitted(db, order)
            # 持久幂等标记与订单行**同事务**落库：唯一索引兜底并发（应用层先查后写
            # 在多线程下会漏）。冲突 = 同一根 bar 已被处理 → 回滚本单，绝不发桥。
            # 追价重下不写标记（同一张单的加价重报，原单标记已在）；残量 chunk
            # 不是信号重放（去重由残量队列「同 bar 只发一次」保证），不占信号标记，
            # 避免与同一根 bar 的策略正常信号单撞唯一索引而互相压制。
            if not (getattr(order, "_requote", False)
                    or getattr(order, "_volume_residual_chunk", False)):
                bar_mark_key = self._bar_mark_key(order)
                bar_mark_ok = self._mark_bar_processed(db, order)
                if not bar_mark_ok:
                    lo_id = live_order.id
                    db.rollback()
                    logger.warning(
                        "bar-processed conflict: %s %s bar=%s → 回滚本单（session %s）",
                        order.trade_type.value, order.stock_code,
                        order.bar_time, self.session_id,
                    )
                    self._rec_live(
                        "bar_processed", "block", portfolio, order,
                        message="跳过：该 bar 已处理（并发重复提交，已回滚本单 order=%s）"
                                % lo_id,
                    )
                    order._submit_reason = "该 bar 已处理（并发幂等冲突）"
                    return None
            live_order._submit_at = now_shanghai()
            self._pending_orders[live_order.id] = live_order
            # P1-1：登记提前轮委托行（只登记，不改变任何提交行为；供收盘残量续做
            # 判定「这单是不是提前轮的」）。
            if getattr(order, "_advance_close", False):
                try:
                    self._advance_close_order_ids.add(int(live_order.id))
                except (TypeError, ValueError):
                    pass
            # B5：订单状态推送（submitted——真实成交回报由 _poll_deals 回填后推 filled）
            self._emit("order", {
                "portfolio_id": portfolio.portfolio_id,
                "order_id": live_order.id,
                "strategy_id": live_order.strategy_id,
                "stock_code": live_order.stock_code,
                "trade_type": (live_order.trade_type or "").upper(),
                "status": "submitted",
                "quantity": live_order.quantity,
                "price": float(live_order.price) if live_order.price is not None else None,
                "bar_time": live_order.bar_time.isoformat() if live_order.bar_time else None,
            })
            db.commit()
            return live_order, bar_mark_key, had_deferred_row

    # ---------------- 批次2：TDX 大额拆单（成交驱动子单队列）----------------

    def _maybe_split_order(self, db: Session, portfolio: Portfolio,
                           order: OrderEvent, ctx, period: Optional[str]) -> bool:
        """TDX 大额拆单资格判定 + 子单队列建立。True=已拆单（调用方不再提交原单）。

        资格：ctx.split_order_enabled 且通道 tdx_tq 且 price×quantity ≥
        split_order_threshold（阈值 ≤0 视为未配置不拆；金额=阈值 → n=1 不拆）。
        命中则按 n=ceil(金额/阈值) 拆等量子单（vol//n，余数依次补给前 vol%n 笔，
        Σ=原量，每子单金额 ≤ 阈值+一手内偏差），子单 1 立即走完整提交闸门链
        （独立审批 cap_quantity/exposure），其余入 _split_children 队列等续发。

        同 (策略,股票) 已有队列且队首子单同向 → 新单子单 append 排队（F7 保证
        同向在途唯一，撞键仅发生在「队首已成交待续发」窗口）。队首子单**反方向**
        → 不拆不排队，单笔直提（return False 走正常提交链）：反方向大单——尤其
        风控止损/清仓 SELL——排队等待 BUY 队列会拖垮退出时效，且 SELL 不冻结
        现金无超预算问题。子单带 _split_child
        标记不再二次拆分。子单 bar_time 毫秒级递增：D6 跨重启去重键互异，
        收盘守卫/日历/deferred 按 date/hour/minute 判定不受毫秒影响。
        """
        if getattr(order, "_split_child", False):
            return False
        if not getattr(ctx, "split_order_enabled", False):
            return False
        if getattr(self._dispatcher, "channel", None) != "tdx_tq":
            return False
        threshold = getattr(ctx, "split_order_threshold", None)
        if (order.price is None or not order.quantity or threshold is None
                or threshold <= 0):
            return False
        amount = order.price * order.quantity
        if amount < threshold:
            return False
        vol_pct = getattr(ctx, "split_order_volume_pct", None)
        bar_vol = self._volume_cap_shares(order.stock_code) if vol_pct else None
        n = plan_split_count(
            order.quantity, amount, threshold,
            count=int(getattr(ctx, "split_order_count", 0) or 0),
            min_qty=int(getattr(ctx, "split_order_min_qty", 0) or 0),
            volume_pct=vol_pct, bar_volume=bar_vol,
        )
        if n <= 1:
            return False
        # 子单量必须整手：A 股（含可转债）买卖申报为 100 股（转债 10 张）整数倍
        # （余额不足一手一次性卖出除外）；科创板 688/689、北交所 4/8/92 允许
        # 1 股递增，不受整手约束。原实现直接 vol//n 均分——1000 股拆 3 笔得
        # 334/333/333，柜台按「非 100 整数倍」直接拒单，整组子单失败。
        # 故可整手拆分时按整手均分（余数按整手补给前几笔），否则回退按股均分。
        lot = 10 if order.stock_code[:2] in ("11", "12") else 100
        use_lot = (
            order.quantity % lot == 0
            and not order.stock_code.startswith(("688", "689", "4", "8", "92"))
        )
        if use_lot:
            total_lots = order.quantity // lot
            n = min(n, total_lots)
            if n <= 1:
                return False
            base_lots = total_lots // n
            rem_lots = total_lots - base_lots * n
            quantities = [
                (base_lots + (1 if i < rem_lots else 0)) * lot for i in range(n)
            ]
        else:
            base = order.quantity // n
            rem = order.quantity - base * n
            quantities = [base + (1 if i < rem else 0) for i in range(n)]
        children: List[OrderEvent] = []
        # H5 进度分组：同一大额决策的 N 笔子单共享 group，前端可展示 x/N
        split_group = "sp-%s-%s-%s-%s" % (
            order.strategy_id, order.stock_code,
            getattr(order.trade_type, "value", order.trade_type),
            int(order.bar_time.timestamp()) if order.bar_time else 0,
        )
        for i, qty in enumerate(quantities):
            child = replace(order, quantity=qty)
            child._split_child = True
            # 子单序号：持久幂等标记按 seq 区分，同一决策的多笔子单各成一键，
            # 不会第二笔被自己的第一笔挡住（父单固定 seq=0）。
            child._split_seq = i + 1
            child._split_group = split_group[:64]
            child._split_total = n
            if child.bar_time is not None:
                child.bar_time = child.bar_time + timedelta(milliseconds=i)
            children.append(child)
        split_msg = (
            "大额拆单：金额 %s ≥ 阈值 %s，拆为 %d 笔子单（%s 股），成交驱动依次提交"
            % (amount, threshold, n, "+".join(str(c.quantity) for c in children))
        )
        with self._book_lock:
            key = (order.strategy_id, order.stock_code)
            entry = self._split_children.get(key)
            if entry is not None:
                inflight = entry.get("inflight")
                if (inflight is not None
                        and getattr(inflight, "trade_type", None) != order.trade_type):
                    # 反方向大单不拆不排队：单笔直提，保风控退出时效
                    # （docstring 承诺：SELL 不冻结现金无超预算问题）
                    self._rec_live(
                        "split_order", "skip", portfolio, order,
                        message="反方向拆单队列在途：本单不拆不排队，单笔直提（保风控退出时效）",
                    )
                    return False
            # 父单也打「该 bar 已处理」标记（seq=0）：重启重驱同一根 bar 在闸门处即被
            # 拦住，不会重新拆单排队。并发撞键（另一线程已处理）→ 不建队列、原单不提交。
            # **必须写在反方向旁路之后**：旁路 return False 会让原单继续走正常提交链，
            # 父单标记若先落地并 commit，原单就在 _submit_one_order 的同键幂等处被回滚
            # （SELL 单凭空消失，2026-11-11 修）。
            if not self._mark_bar_processed(db, order, seq=0):
                logger.info(
                    "split aborted: bar already processed %s bar=%s (session %s)",
                    order.stock_code, order.bar_time, self.session_id,
                )
                self._rec_live(
                    "bar_processed", "block", portfolio, order,
                    message="跳过：该 bar 已处理（拆单父单并发重复，不建队列/不提交）",
                )
                return True
            # 立即持久化：拆单排队分支不会再提交任何订单行，标记必须自己落地，
            # 否则会话回滚/重启后就丢了这道门。
            db.commit()
            if entry is not None:
                # 同策略同票已有队列：新单子单排队等待当前队列完成，不并行提交
                self._rec_live(
                    "split_order", "split", portfolio, order, message=split_msg,
                )
                entry["pending"].extend(children)
                self._rec_live(
                    "split_order", "split", portfolio, order,
                    message="已有拆单队列在途：本单 %d 笔子单排队等待依次提交"
                            % len(children),
                )
                return True
            self._rec_live(
                "split_order", "split", portfolio, order, message=split_msg,
            )
            self._split_children[key] = {
                "inflight": children[0],
                "pending": children[1:],
                "portfolio": portfolio,
                "period": period,
                # H3 子单间隔（成交后额外等待；主循环 60s 粒度）
                "interval": getattr(ctx, "split_order_interval_seconds", None),
                "jitter": bool(getattr(ctx, "split_order_interval_jitter", False)),
                "next_emit_at": 0.0,
            }
            # 子单 1 立即提交（走完整闸门链）。提交返回时落库行必已 commit
            # （submitted 或 rejected），deals 池据行状态续发/中止。
            self._submit_one_order(db, portfolio, children[0], period,
                                   emit_signal=False)
            if self._find_split_child_row(db, children[0]) is None:
                # 防御：子单 1 被前置闸门吞掉且未落库（审批/deferred 等）→ 不建队列
                self._split_children.pop(key, None)
                self._rec_live(
                    "split_order", "abort", portfolio, order,
                    message="拆单中止：子单 1 未受理（前置闸门拦截），剩余 %d 笔不提交"
                            % (n - 1),
                )
        return True

    def _find_split_child_row(self, db: Session,
                              child: Optional[OrderEvent]) -> Optional[LiveOrder]:
        """子单 OrderEvent → LiveOrder 落库行。不过滤状态（终态也要能查到）。

        子单 bar_time 毫秒级互异 + 原单不落库，(session, 组合, 策略, 股票, 方向,
        bar_time) 精确唯一定位本子单。"""
        if child is None:
            return None
        op = "buy" if child.trade_type == TradeType.BUY else "sell"
        return (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.portfolio_strategy_id == child.portfolio_id,
                LiveOrder.strategy_id == child.strategy_id,
                LiveOrder.stock_code == child.stock_code,
                LiveOrder.trade_type == op,
                LiveOrder.bar_time == child.bar_time,
            )
            .order_by(LiveOrder.id.desc())
            .first()
        )

    def _tick_split_children(self) -> None:
        """批次2：拆单队列成交驱动续发（_tick_deals 回填后调用，持 _book_lock）。

        遍历队列：队首（inflight）子单 filled → pop 并提交下一笔（走
        _submit_one_order 完整闸门链，独立审批）；pending 已空 → complete 决策
        事件 + 清队。队首子单 canceled/rejected（超时撤单/柜台废单/桥拒单）→
        整队丢弃 + abort 决策事件（message 含剩余数量）。submitted/partial →
        等下轮回填。"""
        if not self._split_children:
            return
        db = self._db_session_factory()
        try:
            first_port: Optional[Portfolio] = None
            for key in list(self._split_children.keys()):
                entry = self._split_children.get(key)
                if entry is None:
                    continue
                if first_port is None:
                    first_port = entry.get("portfolio")
                self._advance_split_queue(db, key, entry)
            self._drain_decisions(db, first_port)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _advance_split_queue(self, db: Session, key: tuple, entry: dict) -> None:
        """推进单个拆单队列（持 _book_lock 调用）：续发 / 完成 / 中止 / 等待。"""
        portfolio = entry.get("portfolio")
        inflight: Optional[OrderEvent] = entry.get("inflight")
        if portfolio is None or inflight is None:
            self._split_children.pop(key, None)  # 组合/子单缺失（理论不可达）：清队
            return
        row = self._find_split_child_row(db, inflight)
        pending: List[OrderEvent] = entry.get("pending") or []
        if row is None:
            # 防御：在途子单无落库行（正常路径子单落库后才建队）→ 视同废单中止
            self._abort_split_queue(key, portfolio, inflight, 0, pending,
                                    reason="在途子单无落库记录")
            return
        if row.status == "filled":
            if not pending:
                self._rec_live(
                    "split_order", "complete", portfolio, inflight,
                    message="拆单队列完成：全部子单已成交",
                )
                self._split_children.pop(key, None)
                return
            if time.monotonic() < float(entry.get("next_emit_at") or 0):
                # H3 子单间隔未到：本轮不续发，等下次主循环 tick（60s 粒度）
                return
            nxt = pending.pop(0)
            entry["inflight"] = nxt
            entry["pending"] = pending
            self._submit_one_order(db, portfolio, nxt, entry.get("period"),
                                   emit_signal=False)
            interval = float(entry.get("interval") or 0)
            if interval > 0:
                factor = random.uniform(0.5, 1.5) if entry.get("jitter") else 1.0
                entry["next_emit_at"] = time.monotonic() + interval * factor
            if self._find_split_child_row(db, nxt) is None:
                # 续发子单未落库（审批/前置闸门拦截）→ 中止剩余，防队列空转
                self._abort_split_queue(key, portfolio, nxt, 0, pending,
                                        reason="续发子单未受理（前置闸门拦截）")
            return
        if row.status in ("canceled", "rejected"):
            self._abort_split_queue(
                key, portfolio, inflight,
                int(row.quantity or 0) - int(row.filled_quantity or 0), pending,
                reason="子单%s（%s）" % (
                    "已撤单" if row.status == "canceled" else "已废单/被拒",
                    (row.error_message or row.status or "")[:80],
                ),
            )
        # submitted/partial：等下轮回填

    def _abort_split_queue(self, key: tuple, portfolio: Portfolio,
                           order: OrderEvent, unfilled: int,
                           pending: List[OrderEvent], reason: str) -> None:
        """整队中止：abort 决策事件（中文含剩余数量）+ 清队。剩余 = 在途子单
        未成交量 + 全部未提交子单量（已成交部分保留账面，不回滚）。"""
        remaining = max(0, unfilled) + sum(c.quantity for c in pending)
        self._rec_live(
            "split_order", "abort", portfolio, order,
            message="拆单中止：%s，丢弃剩余 %d 股（未提交 %d 笔）"
                    % (reason, remaining, len(pending)),
        )
        logger.warning(
            "split queue aborted (session %s) key=%s: %s, remaining=%d",
            self.session_id, key, reason, remaining,
        )
        self._split_children.pop(key, None)

    def _note_minute_bar_date(self, bar: BarEvent) -> None:
        """记录最近一次收到的分钟级 bar 交易日（日期推进时同步记上一值）。

        `_prev_minute_bar_date` 只在日期推进时更新，因此同一根 bar 驱动多个组合时
        顺延判定一致（不会因先处理的组合推进了日期而改变后处理组合的判定）。
        """
        if bar is None or bar.bar_time is None:
            return
        if getattr(bar, "period", None) in self._DAILY_PERIODS:
            return
        d = bar.bar_time.date()
        if self._last_minute_bar_date is None or d > self._last_minute_bar_date:
            self._prev_minute_bar_date = self._last_minute_bar_date
            self._last_minute_bar_date = d

    def _note_deferred_waiting_first_bar(self, now: datetime) -> None:
        """显式标记「顺延单在等首根 1m bar」，避免复盘误判成引擎故障。

        行情链路未就绪时（当日还没有任何分钟 bar）deferred 单一律没有放行触发，
        旧实现只留下「未提交」计数，页面上与报单失败无法区分。这里在交易日
        09:31 后检查一次，每交易日最多一条 risk 事件 + INFO 日志；只做观测，
        不改变任何放行/下单行为。

        注意（2026-11-24 修正）：对**日线级**策略，「等首根已闭合 1m bar」不是
        与回测对齐——回测按下一根日线 bar 的 open 成交；日线单已由
        `_maybe_daily_open_release` 在 09:30 开盘档放行。这里只描述分钟级
        （尤其分钟策略自身周期 bar 迟到）的等待。
        """
        try:
            today = now.date()
            if (now.hour, now.minute) < (9, 31):
                return
            if (self._last_minute_bar_date is not None
                    and self._last_minute_bar_date >= today):
                return
            queue = list(self._signal_bar_deferred)
            if not queue:
                return
            calendar = getattr(self, "_calendar", None)
            if calendar is not None and not calendar.is_trading_day(today):
                return
            if today in self._deferred_waiting_warned:
                return
            self._deferred_waiting_warned.add(today)
            self._deferred_waiting_warned = {
                d for d in self._deferred_waiting_warned
                if (today - d).days <= 3
            }
            oldest_at = min(
                (getattr(o, "bar_time", now) or now) for o in queue)
            message = (
                "等待首根 1m bar：行情链路未就绪，%d 笔顺延单尚未放行"
                "（最早信号 %s，等待起点 %s）。这是等待，不是报单失败。"
                % (len(queue), oldest_at.strftime("%Y-%m-%d %H:%M"),
                   now.strftime("%H:%M"))
            )
            logger.info("%s (session %s, now %s)",
                        message, self.session_id, now)
            self._emit_risk_safe({
                "session_id": self.session_id,
                "engine": self._engine_key,
                "gate": "deferred_release",
                "rule": "deferred_waiting_first_bar",
                "action": "waiting",
                "portfolio_id": getattr(queue[0], "portfolio_id", None),
                "strategy_id": getattr(queue[0], "strategy_id", None),
                "stock_code": getattr(queue[0], "stock_code", None),
                "count": len(queue),
                "oldest_signal_date": oldest_at.date().isoformat(),
                "waiting_since": oldest_at.isoformat(),
                "observed_at": now.isoformat(),
                "reason": "no_minute_bar_today",
                "message": message,
            })
        except Exception:  # noqa: BLE001 — 观测失败不影响主链路
            logger.debug("deferred waiting-first-bar note failed", exc_info=True)

    # 掘金桥 1m 放行探测的硬预算：单轮最多占用主循环的秒数（实测单只 ~5s）
    _BRIDGE_PROBE_BUDGET_SECONDS = 15.0
    # 预留的最小单次调用预算：剩余不足即放弃本轮（单次调用最坏 = HTTP 10s 超时）
    _BRIDGE_PROBE_MIN_SLICE_SECONDS = 5.0
    # 探测失败 / 拿不到今日完成 bar 后的退避时长（分钟）
    _BRIDGE_PROBE_BACKOFF_MINUTES = 5

    def _maybe_bridge_deferred_release(self, now: datetime) -> None:
        """掘金通道：桥 /quote 的「今日已完成 1m bar」→ 立即放行 deferred。

        定位：默认行情源仍是通达信快照合成，桥数据只做**放行闸**辅助，成本必须
        接近零——只探真正挂着「跨日未放行」deferred 的 code（无单不探）、已借桥
        放行过的 code 本会话不再探、失败/无当日完成 bar 退避 5 分钟、单轮硬预算
        15s（超时放弃并 WARNING，绝不把 60s 主循环拖住）。

        背景：goldminer 的 1m 驱动行情走快照合成（gm history_n 单只 ~5s 云端往返，
        150 只一轮 ~12 分钟，不能当 1m 轮询源）；合成器启动时没有历史，最早要等
        启动后的下一分钟边界才有首根完成 bar。**日线级**单自 2026-11-24 起由
        `_maybe_daily_open_release` 在 09:30 用开盘价放行，不再依赖本探测；本探测
        只服务分钟级 deferred 单的「今日已完成同周期 bar」放行。

        数值不混用：只用桥 bar 的日期/时间判定「今日已有完成 bar」，构造
        baseline=True 的 BarEvent 交给 _on_bar——baseline 只放行 deferred + 走提交
        链，不跑公式/风控评估，也不改动快照 bar 流。

        跳过：非掘金通道 / alert 模式 / 09:31 前 / 无跨日 deferred / 退避期内。
        桥不可达或返回空 → WARNING 后返回：不放行、不清单，等快照首根完成 bar
        兜底（与桥断时 iquant 通道的行为一致，绝不静默切回另一套 bar）。
        """
        if self.execution_mode == "alert" or str(self._engine_key or "") != "goldminer":
            return
        if (now.hour, now.minute) < (9, 31):
            return
        next_at = self._bridge_probe_next_at
        if next_at is not None and now < next_at:
            return
        today = now.date()
        pending = [
            o for o in self._signal_bar_deferred
            if o.bar_time is not None and o.bar_time.date() < today
            and o.stock_code not in self._bridge_probe_released_codes
        ]
        if not pending:
            return
        codes: List[str] = []
        for o in pending:
            if o.stock_code not in codes:
                codes.append(o.stock_code)
        retry_at = now + timedelta(minutes=self._BRIDGE_PROBE_BACKOFF_MINUTES)
        deadline = time.monotonic() + self._BRIDGE_PROBE_BUDGET_SECONDS
        for code in codes:
            if deadline - time.monotonic() < self._BRIDGE_PROBE_MIN_SLICE_SECONDS:
                logger.warning(
                    "goldminer 桥 1m 放行探测超出单轮预算 %.0fs，放弃本轮并退避 %d 分钟"
                    "（session %s）",
                    self._BRIDGE_PROBE_BUDGET_SECONDS,
                    self._BRIDGE_PROBE_BACKOFF_MINUTES, self.session_id,
                )
                self._bridge_probe_next_at = retry_at
                return
            try:
                bars = self._dispatcher.query_quote(code, period="1m", count=3)
            except Exception as e:  # noqa: BLE001 - 桥不可达及其它异常同一处置
                logger.warning(
                    "goldminer 桥 1m 放行探测失败，%d 分钟内不再探测、等快照首根完成 bar："
                    "%s（session %s）",
                    self._BRIDGE_PROBE_BACKOFF_MINUTES, e, self.session_id,
                )
                self._bridge_probe_next_at = retry_at
                return
            cb = latest_completed_bar(bars)
            bt = parse_bar_time(cb) if cb is not None else None
            if bt is None or bt.date() != today:
                continue  # 该只今日尚无完成 bar（停牌/刚开盘）→ 试下一只
            self._bridge_probe_released_codes.add(code)
            logger.info(
                "goldminer 桥 1m 已完成 bar 放行 deferred：bar=%s code=%s 待放行单=%d（session %s）",
                bt.strftime("%Y-%m-%d %H:%M"), code, len(pending), self.session_id,
            )
            self._on_bar(BarEvent(
                stocks={code: to_ohlcv(cb)}, bar_time=bt,
                period="1m", baseline=True,
            ))
            return
        # 全部候选 code 都没有今日完成 bar：退避后再试（不连打云端）
        self._bridge_probe_next_at = retry_at

    def _release_signal_bar_deferred(
        self, portfolio: Portfolio, bar: BarEvent
    ) -> List[OrderEvent]:
        """B-1：跨日放行 deferred 的日线信号订单（引擎级队列，只取本组合的）。

        放行条件与回测闸门同源：order.bar_time.date() < 当前 bar 日期（严格小于
        =已跨日，同日后续 bar 不放行）。放行时把 order.bar_time 更新为当前 bar
        时间（决策时间戳语义），随后重走完整提交链。

        过期规则（2026-11-09）：只允许在「signal_bar_date 的下一交易日」放行。
        当前 bar 日期已跨过该交易日（长假停跑/漏开机/长跑进程跳过交易日）→
        置 canceled + 决策事件，绝不拿过期信号追单。

        P1 顺延（2026-11-09）：若 due 当日引擎一根分钟级 bar 都没收到（行情链路
        故障/快照合成停摆），说明「没机会放行」而非「信号过期」→ 顺延一个交易日
        放行一次。DB 行 error_message 记 ``deferred_extended:due=<原due>``（重启
        recover 读回），第二个到期日仍无机会才正常取消，绝不无限顺延。

        分档（2026-11-24）：日线级单的主放行点是 `_maybe_daily_open_release`
        （09:30 开盘价，不等首根已闭合 1m bar——回测按次日 open 成交）；本方法
        对日线单只是**兜底**（开盘档取不到价/错过窗口时）。分钟级单只在其**自身
        周期** bar 上放行，并按该 bar 的 open 定价（对齐回测周期路由）。
        """
        if not self._signal_bar_deferred:
            return []
        # P0（2026-11-09）：只允许**分钟级** bar 放行 deferred。
        # 收盘后启动时，15:05 日线级别轮次会先于次日首根分钟 bar 到达——旧实现把
        # 它当放行 bar：deferred 单被真实报出（收盘后必成废单/待报单），且 bar_time
        # 被改写成当日 00:00，令 15:00 收盘守卫（按 bar_time 判定）失效。日线及以上
        # 周期与收盘落定轮次一律不放行，等次一交易日首根分钟 bar。
        if (getattr(bar, "period", None) in self._DAILY_PERIODS
                or getattr(bar, "post_close", False)):
            return []
        if bar.bar_time is None:
            return []
        bar_date = bar.bar_time.date()
        released: List[OrderEvent] = []
        remaining: List[OrderEvent] = []
        drop: List[OrderEvent] = []
        for order in self._signal_bar_deferred:
            # 待资金释放买单只在专门的补放路径处理，首根 bar 兜底不抢报。
            # 2026-12-23（问题 J）：但**不能**永久排除在过期判定之外——旧实现直接
            # continue，资金补放路径若整日没跑（引擎 09:45 后才启动 / 通道停摆），
            # 该单会永远滞留在队列里，既不放行也不取消、也不告警。现在纳入同一套
            # due/grace 口径：只有跨过到期日（含容错）才清标记并走常规过期取消。
            if getattr(order, "_awaiting_fund_release", False):
                due_a, grace_a = self._deferred_due_and_grace(order, bar_date)
                if (order.portfolio_id == portfolio.portfolio_id
                        and due_a is not None
                        and bar_date > due_a + timedelta(days=grace_a)):
                    order._awaiting_fund_release = False
                    logger.warning(
                        "expire awaiting-fund order %s %s qty=%s: 等待资金释放已过到期日 "
                        "%s（bar %s，grace=%d）→ 清标记并按常规 deferred 过期取消 "
                        "(session %s)",
                        order.trade_type.value, order.stock_code, order.quantity,
                        due_a, bar_date, grace_a, self.session_id)
                    self._rec_live(
                        "fund_release_deadline", "expire", portfolio, order,
                        message=("等待资金释放的买单已跨过到期日 %s（当前 %s）："
                                 "清标记并按 deferred 过期取消，不追单"
                                 % (due_a.isoformat(), bar_date.isoformat())))
                    self._expire_deferred_order(order, portfolio, bar_date, due_a)
                    continue
                remaining.append(order)
                continue
            # 跨日判定以入队时固化的 signal_bar_date 为准：bar_time 可能被人工放行
            # 等路径临时改写为当日，若只看 bar_time.date() 会让该单当天及以后永远
            # 不满足严格小于而被静默跳过（2026-11-24）。缺失时回退 bar_time。
            signal_date = order.signal_bar_date
            if signal_date is None and order.bar_time is not None:
                signal_date = order.bar_time.date()
            if not (order.portfolio_id == portfolio.portfolio_id
                    and signal_date is not None
                    and signal_date < bar_date):
                remaining.append(order)
                continue
            # W4 周期路由（实盘侧，2026-11-24）：回测里 5m 单只在下一根 **5m** bar
            # 的 open 成交（backtest_engine 周期路由闸），实盘若用首根 1m bar 放行，
            # 会提前并以 1m 开盘价成交，两端错位。分钟级单只在其自身周期 bar 上
            # 放行；日线级单不受此闸限制（由 `_maybe_daily_open_release` 在开盘档
            # 负责，本路径仅兜底）。
            order_period = (self._order_period(portfolio, order) or "").lower()
            bar_period = (getattr(bar, "period", "") or "1m").lower()
            if (order_period and order_period not in _DAILY_PERIODS
                    and order_period != bar_period):
                remaining.append(order)
                continue
            # 日线风控终审闸（2026-11-25）：与 09:15/09:30 档同口径——final 未触发
            # → 撤销预判单；无 final → 保留队列并告警「未裁定」，不拿错数据下单。
            verdict = self._daily_risk_release_gate(order)
            if verdict == "block":
                remaining.append(order)
                continue
            if verdict == "drop":
                drop.append(order)
                continue
            signal_day = order.signal_bar_date
            due, grace_days = self._deferred_due_and_grace(order, bar_date)
            extended = bool(getattr(order, "_deferred_extended", False))
            # 护栏③（反转 close_next_open）：只允许在到期后「可成交的首根 bar」放行。
            # 一字跌停/无成交 → 留在队列逐 bar 重试并记 untradable；超过
            # _REVERSAL_UNTRADABLE_MAX_DAYS 仍不可成交才终态取消。该分支绕过下方
            # 通用过期判定（通用判定只允许 due 当日放行，无法表达「顺延」）。
            is_reversal = self._is_reversal_sell(order)
            if is_reversal and due is not None:
                if bar_date < due:
                    remaining.append(order)
                    continue
                tradable, why = self._reversal_sell_tradable(bar, order)
                if not tradable:
                    first = getattr(order, "_reversal_untradable_since", None)
                    if first is None:
                        order._reversal_untradable_since = bar_date
                        first = bar_date
                    noted = getattr(order, "_reversal_untradable_noted", None)
                    if noted is None:
                        noted = set()
                        order._reversal_untradable_noted = noted
                    if bar_date not in noted:
                        noted.add(bar_date)
                        self._note_reversal_action(
                            order, "untradable", bar.bar_time, why)
                    if (bar_date - first).days > _REVERSAL_UNTRADABLE_MAX_DAYS:
                        self._cancel_reversal_untradable(
                            order, portfolio, bar.bar_time, why)
                        continue
                    remaining.append(order)
                    continue
            if (not is_reversal and due is not None
                    and bar_date > due + timedelta(days=grace_days)):
                # P1：due 当日一根分钟 bar 都没收到（行情失效）→ 顺延一个交易日。
                # 「bar 日期恰好是 due 的下一交易日」给顺延幅度封顶，停摆多日不会
                # 拿过期信号追单；_prev_minute_bar_date 为本次 bar 之前引擎收到的
                # 最后一根分钟 bar 日期（None=从没收到过）。
                no_bar_on_due = (self._prev_minute_bar_date is None
                                 or self._prev_minute_bar_date < due)
                if (not extended and grace_days == 0 and no_bar_on_due
                        and bar_date == self._next_trading_day(due)):
                    self._extend_deferred_order(order, portfolio, due)
                else:
                    self._expire_deferred_order(order, portfolio, bar_date, due)
                    continue
            # E1（默认关）：执行前用「执行日之前最近收盘」的门控再判一次，
            # 空头则取消本单（不拿信号日决策硬执行）。
            recheck_reason = self._gate_recheck_blocked(
                portfolio, order, bar.bar_time)
            if recheck_reason:
                self._gate_recheck_cancel(
                    portfolio, order, bar.bar_time, recheck_reason)
                continue
            order.bar_time = bar.bar_time
            # 放行定价（2026-11-24 分档）：
            # - 分钟单 → 本周期 bar 的 open（= 回测「下一根同周期 bar open」）；
            # - 日线单（bar 兜底路径）→ 当日开盘价（`_day_open_price`，只认
            #   09:30 那根），不再用「当日最早一根 1m bar」的 open 冒充开盘价。
            # 取不到才退回实时 close 并记 fallback 事件（价格来源可审计）。
            bar_open = None
            if (order_period and order_period not in _DAILY_PERIODS
                    and order_period == bar_period):
                ohlcv = (getattr(bar, "stocks", {}) or {}).get(order.stock_code)
                if isinstance(ohlcv, dict):
                    raw_open = ohlcv.get("open")
                    try:
                        raw_open = Decimal(str(raw_open))
                    except Exception:  # noqa: BLE001
                        raw_open = None
                    if raw_open is not None and raw_open > 0:
                        bar_open = raw_open
            if bar_open is not None:
                order._release_priced = True
                order.price = self._clamp_release_price(order, bar_open)
                order._price_type_override = self._pre_open_price_type()
                logger.info(
                    "[deferred] release price = %s bar open %s (limit) code=%s "
                    "(session %s)", bar_period, fmt_price(order.price),
                    order.stock_code, self.session_id)
                self._recorder.record(
                    gate="deferred_release", layer="live_gate", action="release",
                    portfolio_id=getattr(order, "portfolio_id", None),
                    strategy_id=getattr(order, "strategy_id", None),
                    stock_code=order.stock_code, bar_time=order.bar_time,
                    message="放行价=同周期 %s bar 开盘价 %s（限价，涨跌停内收 %d 跳）"
                            % (bar_period, fmt_price(order.price),
                               int(_RELEASE_LIMIT_SAFETY_TICKS)),
                )
            else:
                self._refresh_release_price(order)
            released.append(order)
        self._signal_bar_deferred = remaining
        for order in drop:
            self._discard_deferred_order(order)
        return released

    def _cancel_reversal_untradable(
        self, order, portfolio: Portfolio, bar_time, why: str,
    ) -> None:
        """反转单长期不可成交 → 终态取消（disposition=untradable 留档）。"""
        msg = ("反转单顺延超过 %d 个自然日仍不可成交（%s），终态取消"
               % (_REVERSAL_UNTRADABLE_MAX_DAYS, why))
        logger.warning(
            "reversal sell canceled untradable: %s qty=%s (portfolio %s, %s)",
            order.stock_code, order.quantity, portfolio.portfolio_id, msg)
        if self._db_session_factory is None:
            return
        db = self._db_session_factory()
        try:
            row_id = getattr(order, "_deferred_row_id", None)
            if row_id:
                row = db.query(LiveOrder).filter(LiveOrder.id == row_id).first()
                if row is not None:
                    row.status = "canceled"
                    row.error_message = (
                        ((row.error_message + "; ") if row.error_message else "")
                        + "reversal_untradable: %s" % why
                    )[:500]
            self._record_reversal_disposition(
                db, order, "untradable", bar_time, msg)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "cancel reversal untradable failed: %s", order.stock_code)
        finally:
            db.close()

    def _extend_deferred_order(
        self, order: OrderEvent, portfolio: Portfolio, due: date
    ) -> None:
        """P1：due 当日无任何分钟 bar → 顺延一个交易日放行（只一次）。

        顺延标记写 DB 行 error_message（``deferred_extended:due=<原due>``），
        重启 recover 时读回 ``_deferred_extended``，第二个到期日正常取消。
        """
        order._deferred_extended = True
        msg = ("deferred 顺延：signal_bar_date=%s 应于 %s 放行，但该日未收到任何"
               "分钟级行情（行情链路/快照合成故障），顺延一个交易日执行（仅一次）"
               % (order.signal_bar_date, due.isoformat()))
        logger.warning(
            "extend deferred %s %s qty=%s signal_bar_date=%s due=%s "
            "(due 当日无分钟 bar，顺延一交易日) (session %s)",
            order.trade_type.value, order.stock_code, order.quantity,
            order.signal_bar_date, due, self.session_id,
        )
        self._rec_live("signal_bar_date", "extend", portfolio, order, message=msg)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "rule": "deferred_extended",
            "portfolio_id": portfolio.portfolio_id,
            "strategy_id": order.strategy_id,
            "stock_code": order.stock_code,
            "trade_type": order.trade_type.value,
            "quantity": int(order.quantity),
            "price": float(order.price) if order.price is not None else None,
            "signal_bar_date": str(order.signal_bar_date),
            "due": due.isoformat(),
            "message": msg,
        })
        self._alert_message_safe("【实盘】%s" % msg)
        row_id = getattr(order, "_deferred_row_id", None)
        if not row_id or self._db_session_factory is None:
            return
        db = self._db_session_factory()
        try:
            row = db.query(LiveOrder).filter(LiveOrder.id == row_id).first()
            if row is not None:
                marker = "deferred_extended:due=%s" % due.isoformat()
                row.error_message = (
                    ((row.error_message + "; ") if row.error_message else "") + marker
                )[:500]
                db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "extend deferred row update failed id=%s (session %s)",
                row_id, self.session_id)
        finally:
            db.close()

    def _emit_risk_safe(self, payload: dict, persist: bool = False) -> None:
        """risk 事件投递（观测链路）：失败只记日志，绝不影响放行/过期主链路。

        ``persist=True``：同时落一条 ``live_decision_events``（P1#3，2026-11-16）。
        这类事件（valuation_missing_price / deferred_release fallback /
        deferred_dropped_stale / cash_diff / equity_deviation / daily_bar_freshness）
        原本只推 SSE，刷新页面即消失，注释却写「让工作台可见」。落库频率由各调用点
        既有节流保证（每 code 每日一次 / 10 分钟 / 每会话一次 / 每交易日一条），
        不会刷爆决策表；落库失败只告警，不影响主链路。
        """
        try:
            self._emit("risk", payload)
        except Exception:  # noqa: BLE001
            logger.warning(
                "emit risk event failed rule=%s (session %s)",
                payload.get("rule"), self.session_id, exc_info=True)
        if persist:
            self._persist_risk_decision(payload)

    def _persist_risk_decision(self, payload: dict) -> None:
        """把 risk 事件落库（best-effort，绝不抛）。gate 取 payload 的 gate/rule。"""
        if self._db_session_factory is None:
            return
        gate = payload.get("gate") or payload.get("rule")
        if not gate:
            return
        bar_time = None
        raw_bt = payload.get("bar_time")
        if isinstance(raw_bt, datetime):
            bar_time = raw_bt
        elif isinstance(raw_bt, str) and raw_bt:
            try:
                bar_time = datetime.strptime(raw_bt[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                bar_time = None
        rule = payload.get("rule")
        ev = LiveDecisionEvent(
            live_session_id=self.session_id,
            gate=str(gate)[:40],
            layer="risk",
            action=str(payload.get("action") or "notice")[:40],
            portfolio_id=payload.get("portfolio_id"),
            strategy_id=payload.get("strategy_id"),
            stock_code=payload.get("stock_code"),
            bar_time=bar_time,
            param_name=(str(rule)[:60] if rule else None),
            message=str(payload.get("message") or "")[:200],
            requested_qty=payload.get("requested_qty"),
            final_qty=payload.get("final_qty"),
        )
        ambient = _current_ambient_write_session()
        if ambient is not None:
            # 外层快照事务未提交：复用同连接（savepoint），不另开 session 自锁。
            try:
                with ambient.begin_nested():
                    ambient.add(ev)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "persist risk decision failed gate=%s (session %s)",
                    gate, self.session_id, exc_info=True)
            return
        db = None
        try:
            db = self._db_session_factory()
            db.add(ev)
            db.commit()
        except Exception:  # noqa: BLE001
            if db is not None:
                db.rollback()
            logger.warning(
                "persist risk decision failed gate=%s (session %s)",
                gate, self.session_id, exc_info=True)
        finally:
            if db is not None:
                db.close()

    def _alert_message_safe(self, msg: str) -> None:
        """TQ 告警通道（可选）：未启用/发送失败都不影响主链路。"""
        alert = getattr(self, "_tq_alert", None)
        send = getattr(alert, "send_message", None) if alert is not None else None
        if send is None:
            return
        try:
            send(msg)
        except Exception:  # noqa: BLE001
            logger.warning(
                "tq alert send failed (session %s)", self.session_id, exc_info=True)

    def _deferred_due_and_grace(
        self, order: OrderEvent, bar_date: date
    ) -> Tuple[Optional[date], int]:
        """deferred 单的放行到期日与容错天数（P1 顺延口径的唯一来源）。

        到期日 = signal_bar_date 的下一交易日（``_deferred_extended`` 再顺延一个
        交易日）；容错天数只在日历 fail-open 年份放宽 1 天，或「收盘后才启动」
        （due 当日放行窗口已过，允许次一交易日首根分钟 bar 放行）时放宽 1 天。

        抽出来给「等待资金释放」的买单复用（问题 J）：该标记过去完全绕过过期
        判定，引擎晚启动时单会永久滞留。
        """
        signal_day = order.signal_bar_date
        due = self._next_trading_day(signal_day) if signal_day is not None else None
        grace_days = 0
        if due is not None:
            # 只在日历 fail-open 的年份放宽：fail-open 把长假中的工作日误算成
            # 交易日 → due 偏早，节前单会在节后首个真实交易日被判过期作废。
            # 权威/内置日历年份保持「一交易日即过期」的严格语义。
            try:
                if self._calendar.is_fail_open(bar_date):
                    grace_days = _DEFERRED_RELEASE_GRACE_DAYS
            except AttributeError:  # 测试用轻量日历无此方法
                grace_days = 0
            # 收盘后才启动（due 当日的放行窗口已过）：允许顺延到次一交易日首根
            # 分钟 bar 放行，而不是把上一交易日的待执行单直接作废。日线/收盘
            # 落定轮次仍不放行（上方守卫），所以不会出现「收盘后报单」。
            started = getattr(self, "_started_at", None)
            if grace_days == 0 and started is not None:
                missed = (started.date() > due or (
                    started.date() == due
                    and (started.hour, started.minute) >= _MARKET_CLOSE_TIME))
                if missed:
                    grace_days = 1
            if bool(getattr(order, "_deferred_extended", False)):
                # 已顺延过一次：到期日 = 原 due 的下一交易日，再超即取消（不再顺延）
                due = self._next_trading_day(due)
        return due, grace_days

    def _expire_deferred_order(
        self, order: OrderEvent, portfolio: Portfolio, bar_date: date, due: date
    ) -> None:
        """deferred 过期：cancel + 决策事件 + risk 事件 +（若有行）DB 行置 canceled。

        放行窗口 = 「signal_bar_date 的下一交易日」（顺延过一次则为顺延后的到期日）；
        跨过即过期。DB 行保留（改 canceled 留审计），之后不再进入内存队列，不会在
        后续重启中被反复恢复。
        """
        msg = ("deferred 过期：signal_bar_date=%s 应于 %s 放行，当前 bar 日期 "
               "%s 已超过放行窗口，取消不下单"
               % (order.signal_bar_date, due.isoformat(), bar_date.isoformat()))
        logger.warning(
            "expire deferred %s %s qty=%s signal_bar_date=%s due=%s now=%s "
            "(session %s)",
            order.trade_type.value, order.stock_code, order.quantity,
            order.signal_bar_date, due, bar_date, self.session_id,
        )
        self._rec_live(
            "signal_bar_date", "expire", portfolio, order, message=msg,
        )
        self._emit_risk_safe({
            "session_id": self.session_id,
            "rule": "deferred_expired",
            "portfolio_id": portfolio.portfolio_id,
            "strategy_id": order.strategy_id,
            "stock_code": order.stock_code,
            "trade_type": order.trade_type.value,
            "quantity": int(order.quantity),
            "price": float(order.price) if order.price is not None else None,
            "signal_bar_date": str(order.signal_bar_date),
            "due": due.isoformat(),
            "bar_date": bar_date.isoformat(),
            "extended": bool(getattr(order, "_deferred_extended", False)),
            "message": msg,
        })
        self._alert_message_safe("【实盘】%s" % msg)
        row_id = getattr(order, "_deferred_row_id", None)
        if not row_id or self._db_session_factory is None:
            return
        db = self._db_session_factory()
        try:
            row = db.query(LiveOrder).filter(LiveOrder.id == row_id).first()
            if row is not None:
                row.status = "canceled"
                row.error_message = (
                    "stale_release: deferred 过期（signal_bar_date=%s，应于 %s 放行，"
                    "当前 bar 日期 %s）"
                    % (order.signal_bar_date, due, bar_date)
                )[:500]
                db.commit()
            order._deferred_row_id = None
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception(
                "expire deferred row update failed id=%s (session %s)",
                row_id, self.session_id)
        finally:
            db.close()

    def _requeue_price_unavailable(
        self, db: Session, portfolio: Portfolio, order: OrderEvent,
        live_order: LiveOrder, reason: str,
    ) -> None:
        """放行价区间不可得 → 不报单：回 deferred（受重试上限）或终态 rejected。

        走 ``_requeue_rejected_order`` 既有语义（行保持 deferred、次数落
        ``deferred_retry:n=``、重启可恢复、上限 2 次后终态），避免缺价时在同一
        窗口反复空转；事件 gate 用 ``price_gate`` 便于与涨跌停拦截区分。
        """
        attempt = int(getattr(order, "_deferred_retry_count", 0) or 0) + 1
        if self._requeue_rejected_order(
            db, portfolio, order, live_order, reason, gate="price_gate",
            event_message=(
                "价格区间不可得（%s）：回 deferred 等下一窗口重试"
                "（第 %d/%d 次尝试；不拿旧价硬报）"
                % (reason, attempt, _DEFERRED_RETRY_MAX + 1)),
        ):
            order._submit_outcome = _SUBMIT_DEFERRED
            return
        live_order.status = "rejected"
        live_order.error_message = ("price_unavailable: %s" % reason)[:500]
        order._submit_reason = "价格区间不可得：%s" % reason
        self._rec_live(
            "price_gate", "reject", portfolio, order,
            message="价格区间不可得，重试次数用尽判废：%s" % reason)
        with self._book_lock:
            self._pending_orders.pop(live_order.id, None)
            self._emit("order", {
                "portfolio_id": portfolio.portfolio_id,
                "order_id": live_order.id,
                "status": "rejected",
                "stock_code": live_order.stock_code,
                "trade_type": (live_order.trade_type or "").upper(),
                "quantity": live_order.quantity,
                "bar_time": (live_order.bar_time.isoformat()
                             if live_order.bar_time else None),
                "error_message": strip_status_markers(
                    live_order.error_message)[0],
            })
            db.commit()

    def _requeue_rejected_order(
        self, db: Session, portfolio: Portfolio, order: OrderEvent,
        live_order: LiveOrder, reason: str,
        gate: str = "bridge_rejected",
        event_message: Optional[str] = None,
    ) -> bool:
        """P1-3：把可重排拒单写回 deferred 行并放回内存队列。

        返回 True = 已重排（调用方直接 return，不判终态）；False = 次数用尽，
        交调用方走原终态 rejected 分支。

        语义边界（与 at-most-once 不冲突）：
        - 重排不是「当日重报」——bar_time 保持本次已尝试的 bar，`signal_bar_date`
          对齐该日（recover 同口径），下次放行只能发生在**次一交易日**的 due 窗口
          （日线）或下一根 bar（分钟，due=None 时按 `bar_time.date() < bar_date`）；
        - 次数随 `error_message` 的 deferred_retry:n= 标记落库，重启 recover 读回，
          不会因重启把上限刷回 0；
        - 行保持 deferred（不新建行），保证「同一逻辑单只有一行足迹」。
        """
        count = int(getattr(order, "_deferred_retry_count", 0) or 0)
        if count >= _DEFERRED_RETRY_MAX:
            return False
        count += 1
        order._deferred_retry_count = count
        live_order.status = "deferred"
        live_order.error_message = ("%s%d; %s" % (_RETRY_MARKER, count, reason))[:500]
        # 重排 = 下一交易日 due 窗口：signal_bar_date 对齐**原信号 bar 日**（盘前单存
        # 在 _pre_open_bar_time；其余取当前 bar_time），与 recover 同口径；否则日线单
        # 会在次日直接落「过期取消」分支。
        retry_bar_time = getattr(order, "_pre_open_bar_time", None) or order.bar_time
        if retry_bar_time is not None:
            order.signal_bar_date = retry_bar_time.date()
            if getattr(order, "_pre_open_bar_time", None) is not None:
                # DB 行同步回原信号 bar 日（recover 才能按 due=今日 重建）
                live_order.bar_time = retry_bar_time
        order._deferred_row_id = live_order.id
        order._requeued_for_retry = True
        with self._book_lock:
            self._pending_orders.pop(live_order.id, None)
            if all(id(o) != id(order) for o in self._signal_bar_deferred):
                self._signal_bar_deferred.append(order)
            self._emit("order", {
                "portfolio_id": portfolio.portfolio_id,
                "order_id": live_order.id,
                "strategy_id": live_order.strategy_id,
                "stock_code": live_order.stock_code,
                "trade_type": (live_order.trade_type or "").upper(),
                "status": "deferred",
                "quantity": live_order.quantity,
                "price": float(live_order.price) if live_order.price is not None else None,
                "bar_time": live_order.bar_time.isoformat() if live_order.bar_time else None,
                # 状态说明与错误分开（前端据此显示灰/蓝角标，不从 marker 猜）
                "error_message": strip_status_markers(live_order.error_message)[0],
                "status_note": order_status_note(live_order),
            })
            db.commit()
        logger.warning(
            "[reject-requeue] %s %s 第 %d/%d 次尝试被拒 → 回 deferred，等下一窗口重试: %s "
            "(session %s)", order.trade_type.value, order.stock_code,
            count + 1, _DEFERRED_RETRY_MAX + 1, reason, self.session_id)
        self._rec_live(
            gate, "requeue", portfolio, order,
            message=(event_message
                     or "可重排拒单（%s）：回 deferred，次一交易日 due 窗口/下一根 bar 重试"
                     "（第 %d/%d 次尝试；上限 %d 次重排）"
                     % (reason, count + 1, _DEFERRED_RETRY_MAX + 1, _DEFERRED_RETRY_MAX)),
        )
        self._emit("risk", {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": gate,
            "action": "requeue",
            "rule": "order_requeued",
            "code": order.stock_code,
            "side": order.trade_type.value,
            "attempt": count + 1,
            "max_attempts": _DEFERRED_RETRY_MAX + 1,
            "message": event_message or "可重排拒单：%s（回 deferred 重试，不是终态）" % reason,
        })
        return True

    # ---------------- P1-1 提前信号残量次日续做（默认关闭） ----------------
    def _advance_residual_requeue_enabled(self) -> bool:
        """残量续做开关（config.yaml → ``live.advance_close_residual_requeue``）。

        默认 False：关闭时 `_maybe_requeue_advance_residuals` 首行即返回，
        成交时点/撤单语义/资金占用与改前逐字段一致（与回测对齐的默认口径）。
        配置读取失败按关闭处理（绝不让配置异常改变交易行为）。
        """
        try:
            live = (load_config() or {}).get("live") or {}
            return bool(live.get("advance_close_residual_requeue", False))
        except Exception:  # noqa: BLE001 — 配置异常按关闭处理（保持旧行为）
            return False

    def _maybe_requeue_advance_residuals(
        self, rows: Optional[List[LiveOrder]], *, source: str,
        db: Optional[Session] = None,
    ) -> int:
        """P1-1：把提前轮委托的残量续做到次日 09:15 集合竞价（最多一次）。

        调用点（都是提前轮委托当日被撤成 canceled 之后）：
        - 3 分钟超时撤单收敛（``_sweep_timeout_orders``，rows=本轮收敛单）；
        - 15:05 收盘清扫（``_maybe_close_sweep``，rows 为 None → 按登记表自查）。

        语义与边界：
        - **默认关闭**：开关未开时首行返回 0，不建行、不改状态、不发事件；
        - 只认 ``_advance_close_order_ids`` 登记过的委托（提前轮次提交的单），
          分钟级/常规日线委托的撤单语义不变；
        - 只续做**剩余量**（``quantity − filled_quantity``，已成交部分绝不重报）；
        - 走 ``_requeue_rejected_order`` 同一路径：新建/复用 deferred 行、
          ``signal_bar_date`` 对齐信号日，次日 09:15 集合竞价由既有盘前放行链报出
          （日线级 deferred 的既有口径，不新增旁路）；
        - 每单最多一次：原 canceled 行在 error_message 落 ``advance_residual_requeue``
          标记（重启可读）+ 进程内 ``_advance_residual_done`` 去重；
        - 已 requote 追价重下的单不续做（同一残量不得下两次单）。
        返回续做的单数。
        """
        if not rows and not self._advance_close_order_ids:
            return 0
        if not self._advance_residual_requeue_enabled():
            return 0
        own_db = db is None
        if own_db:
            db = self._db_session_factory()
            if db is None:
                return 0
        done = 0
        try:
            candidates: List[LiveOrder] = []
            if rows:
                candidates = [lo for lo in rows if lo is not None
                              and int(getattr(lo, "id", 0) or 0)
                              in self._advance_close_order_ids]
            else:
                ids = sorted(self._advance_close_order_ids)
                if not ids:
                    return 0
                candidates = (
                    db.query(LiveOrder)
                    .filter(LiveOrder.id.in_(ids))
                    .all()
                )
            for lo in candidates:
                if int(lo.id) in self._advance_residual_done:
                    continue
                raw_msg = str(lo.error_message or "")
                if _ADVANCE_RESIDUAL_MARKER in raw_msg:
                    continue  # 已续做过（重启后由标记兜底）
                # 已 requote 追价重下的同一残量不再续做（否则同一量下两次单）
                if ("order", lo.id) in self._requote_fired:
                    continue
                if lo.status != "canceled":
                    # 只在「已撤成终态」时续做：在途/部分/已成交/已 deferred 的单
                    # 由既有路径处置，绝不与它们抢同一笔量。
                    continue
                remaining = int(lo.quantity or 0) - int(lo.filled_quantity or 0)
                if remaining <= 0:
                    continue
                portfolio = next(
                    (p for p in self.portfolios
                     if p.portfolio_id == lo.portfolio_strategy_id), None)
                if portfolio is None:
                    logger.warning(
                        "[advance-residual] 找不到组合 %s（order %s），跳过续做 "
                        "(session %s)", lo.portfolio_strategy_id, lo.id,
                        self.session_id)
                    continue
                ctx = portfolio.find_strategy(lo.strategy_id)
                if ctx is None:
                    logger.warning(
                        "[advance-residual] 找不到策略 %s（order %s），跳过续做 "
                        "(session %s)", lo.strategy_id, lo.id, self.session_id)
                    continue
                if lo.trade_type is None or lo.signal_type is None:
                    logger.warning(
                        "[advance-residual] order %s 缺 trade_type/signal_type，"
                        "跳过续做 (session %s)", lo.id, self.session_id)
                    continue
                try:
                    order = OrderEvent(
                        strategy_id=lo.strategy_id,
                        portfolio_id=lo.portfolio_strategy_id,
                        stock_code=lo.stock_code,
                        trade_type=TradeType((lo.trade_type or "").upper()),
                        signal_type=SignalType(lo.signal_type),
                        quantity=remaining,
                        price=lo.price,
                        bar_time=lo.bar_time,
                        signal_name=lo.signal_name or "",
                        # 与 recover 同口径：bar_time 即信号日（defer 定义）
                        signal_bar_date=(
                            lo.bar_time.date() if lo.bar_time else None),
                    )
                except Exception:  # noqa: BLE001 — 单笔重建失败不阻断其余
                    logger.exception(
                        "[advance-residual] 重建订单事件失败 id=%s (session %s)",
                        lo.id, self.session_id)
                    continue
                # 残量行独立落库（原 canceled 行保留成交足迹：live_trades 仍指向它，
                # 绝不复用/删除该行），随即走 _requeue_rejected_order 同一路径。
                try:
                    residual_row = self._persist_order_submitted(
                        db, order, status="deferred")
                except Exception:  # noqa: BLE001
                    db.rollback()
                    logger.exception(
                        "[advance-residual] 写残量 deferred 行失败 id=%s "
                        "(session %s)", lo.id, self.session_id)
                    continue
                ok = self._requeue_rejected_order(
                    db, portfolio, order, residual_row,
                    "%s 提前轮委托当日未成交残量 %d 股"
                    % (_ADVANCE_RESIDUAL_MARKER, remaining),
                    gate="advance_close_residual",
                    event_message=(
                        "提前信号残量续做：%s %s 当日未成交 %d/%d 股，回 deferred "
                        "次一交易日 09:15 集合竞价补报（最多一次）"
                        % (order.stock_code, order.trade_type.value,
                           remaining, int(lo.quantity or 0))),
                )
                if not ok:
                    # 重排次数超限：残量行落回 canceled，保留可观足迹
                    residual_row.status = "canceled"
                    residual_row.error_message = (
                        "advance_residual_requeue_skipped: 重排次数已用尽，"
                        "残量 %d 股不再续做" % remaining)[:500]
                    db.commit()
                    continue
                self._advance_residual_done.add(int(lo.id))
                lo.error_message = (
                    _ADVANCE_RESIDUAL_MARKER
                    + " 次日 09:15 集合竞价补报残量 %d 股（原单 %d 股，已成交 %d 股）；"
                    "原撤单原因：%s"
                    % (remaining, int(lo.quantity or 0),
                       int(lo.filled_quantity or 0), raw_msg)
                )[:500]
                db.commit()
                done += 1
                logger.warning(
                    "[advance-residual] order %s %s %s 残量 %d 股 → 次日集合竞价"
                    "续做（source=%s, session %s）",
                    lo.id, order.trade_type.value, order.stock_code, remaining,
                    source, self.session_id)
                self._emit_risk_safe({
                    "session_id": self.session_id,
                    "engine": self._engine_key,
                    "portfolio_id": portfolio.portfolio_id,
                    "strategy_id": order.strategy_id,
                    "stock_code": order.stock_code,
                    "trade_type": order.trade_type.value,
                    "gate": "advance_close_residual",
                    "action": "requeue",
                    "rule": "advance_close_residual_requeue",
                    "message": (
                        "提前信号残量续做：%s %s 残量 %d 股次一交易日 09:15 "
                        "集合竞价补报（最多一次）"
                        % (order.stock_code, order.trade_type.value, remaining)),
                }, persist=True)
            return done
        finally:
            if own_db and db is not None:
                db.close()

    def _settle_unsubmitted_released(
        self, db: Session, portfolio: Portfolio, orders: List[OrderEvent]
    ) -> None:
        """放行但未提交的 deferred 单收尾：可重试 → 回 deferred；否则 canceled。

        放行后单已离开内存队列；若被资金/仓位/交易时段/去重等闸门拦下而不收尾，
        该行会一直以 deferred 留在库里，下次重启被再次恢复 → 永远重试的脏足迹。

        P0-1（2026-11-24）：旧实现仅凭 `_deferred_row_id` 非空就判 canceled，把
        「未发出（dispatcher 根本没调用，不可能重复成交）」与「可能已发出」混为一谈，
        10:16 放行单因资金分配 80% 门槛被整笔跳过 → 静默 canceled（漏单）。
        现在按三态收口：
        - `_submit_outcome == submitted`：绝不在这里改终态（防御性跳过）；
        - 未发出且 `_safe_to_retry`：`_requeue_rejected_order` 回 deferred 计次
          （受 `_DEFERRED_RETRY_MAX` 上限约束，随 error_message 落库）；
        - 其余（不可重试闸门 / 重排次数用尽）：才写 canceled，并带回真实原因。

        P1-3 例外保持：被桥明确拒单/价格闸拦截后**已重排**（`_requeued_for_retry`）
        的单行已是 deferred 且已回队，绝不能在这里改 canceled（否则重试被吞）。
        """
        for order in orders:
            if getattr(order, "_requeued_for_retry", False):
                continue
            row_id = getattr(order, "_deferred_row_id", None)
            if not row_id:
                continue
            # 已真正发出的单不会带 deferred 行 id（提交链已删旧行建新行）；防御性跳过。
            if getattr(order, "_submit_outcome", None) == _SUBMIT_SUBMITTED:
                continue
            reason = (getattr(order, "_submit_reason", None)
                      or _SUBMIT_REASON_DEFAULT)
            row = db.query(LiveOrder).filter(LiveOrder.id == row_id).first()
            if row is None:
                order._deferred_row_id = None
                continue
            if getattr(order, "_safe_to_retry", False):
                try:
                    requeued = self._requeue_rejected_order(
                        db, portfolio, order, row,
                        "released_not_submitted: %s" % reason,
                        gate="deferred_release",
                        event_message=(
                            "放行后未提交（%s）：未发出、无重复成交风险 → 回 deferred "
                            "等下一窗口重试（第 %d/%d 次尝试；上限 %d 次重排）"
                            % (reason,
                               int(getattr(order, "_deferred_retry_count", 0) or 0) + 1,
                               _DEFERRED_RETRY_MAX + 1, _DEFERRED_RETRY_MAX)),
                    )
                except Exception:  # noqa: BLE001 — 重排失败退回终态，不阻断本批
                    logger.exception(
                        "released deferred requeue failed: %s %s row=%s",
                        order.trade_type.value, order.stock_code, row_id)
                    requeued = False
                if requeued:
                    order._submit_outcome = _SUBMIT_DEFERRED
                    continue
            logger.warning(
                "released deferred %s %s not submitted (%s), mark canceled (row %s)",
                order.trade_type.value, order.stock_code, reason, row_id)
            self._rec_live(
                "deferred_release", "drop", portfolio, order,
                message=("放行后未提交（%s）→ 取消原 deferred 单（该闸门不可重试，"
                         "或重排次数已用尽；已发出的单绝不在此收口）" % reason),
            )
            row.status = "canceled"
            row.error_message = ("released_not_submitted: %s" % reason)[:500]
            order._deferred_row_id = None

    def _external_trade_cover(
        self, db: Session, portfolio_id: int, strategy_id: Optional[int],
        stock_code: str, trade_type: str, since_day=None,
    ) -> Optional[int]:
        """人工/外部成交（order_type=external）对某逻辑单的累计覆盖股数。

        2026-12-15 真机防重：集合竞价 4 笔日线 BUY 自动确认失败进 deferred，人工在
        客户端「全部发送」已成交并补记为 external_deal；重启恢复 deferred 后 09:30
        开盘档又放行 → 连续竞价重复报单（603680 再买 6000、600841 再买 6500 等）。

        匹配口径（2026-12-23 修正，问题 B）：以 **(组合, 代码, 方向, 交易日)** 为主键，
        ``strategy_id`` 降为次要条件——人工成交的归属取「池内含该代码的组合的第一个
        策略」，多策略共池时会把覆盖记到非信号策略上，旧实现按 strategy_id 过滤会
        漏掉覆盖而重复报单。匹配到别的策略时留 WARNING + risk 事件（不静默）。
        成交时间只设下界（>= 信号日 00:00）、**不设上界**：信号日收盘后 defer、次日
        开盘前人工成交（成交时间在次日）必须仍算覆盖。

        返回累计覆盖股数；**查询异常返回 ``None``**（= 覆盖未知）。旧实现异常返回 0
        等于「没覆盖过」→ 直接放行重报，与竞价侧「查询失败按已报出」方向相反；
        现在调用方一律把 None 当「已覆盖」处理（问题 D：fail-closed，不重报）。
        """
        try:
            q = (
                db.query(LiveTrade.quantity, LiveTrade.strategy_id)
                .join(LiveOrder, LiveTrade.live_order_id == LiveOrder.id)
                .filter(
                    LiveTrade.live_session_id == self.session_id,
                    LiveTrade.portfolio_strategy_id == portfolio_id,
                    LiveTrade.stock_code == stock_code,
                    LiveTrade.trade_type == str(trade_type or "").lower(),
                    LiveOrder.order_type == "external",
                )
            )
            if since_day is not None:
                if isinstance(since_day, datetime):
                    since_day = since_day.date()
                q = q.filter(LiveTrade.trade_time >= datetime.combine(
                    since_day, datetime.min.time()))
            rows = q.all()
        except Exception:  # noqa: BLE001 — 查询失败按「已覆盖」处理（见 docstring）
            logger.exception(
                "external trade cover query failed (session %s, portfolio %s, %s %s)",
                self.session_id, portfolio_id, stock_code, trade_type)
            self._emit_risk_safe({
                "session_id": self.session_id,
                "engine": self._engine_key,
                "rule": "external_cover_query_failed",
                "action": "fail_closed",
                "portfolio_id": portfolio_id,
                "strategy_id": strategy_id,
                "stock_code": stock_code,
                "trade_type": str(trade_type or "").lower(),
                "message": ("人工/外部成交覆盖查询失败：按「已覆盖」处理，本单不重报"
                            "（fail-closed，等下一轮复核）"),
            }, persist=True)
            return None
        total = sum(int(qty or 0) for qty, _sid in rows)
        if total <= 0 or strategy_id is None:
            return total
        others = sorted({
            int(sid) for _qty, sid in rows
            if sid is not None and int(sid) != int(strategy_id)
        })
        if not others:
            return total
        day_key = since_day.date() if isinstance(since_day, datetime) else since_day
        key = (portfolio_id, str(stock_code), str(trade_type or "").lower(),
               day_key, int(strategy_id))
        if key in self._external_cover_mismatch_noted:
            return total
        self._external_cover_mismatch_noted.add(key)
        if len(self._external_cover_mismatch_noted) > _EVENT_DEDUPE_MAX:
            self._external_cover_mismatch_noted.clear()
            self._external_cover_mismatch_noted.add(key)
        logger.warning(
            "external cover matched by (portfolio, code, day) only: "
            "portfolio=%s code=%s side=%s day=%s 累计 %d 股，其中归属策略 %s "
            "≠ 信号策略 %s（多策略共池人工成交归属错配）→ 仍按覆盖计入（宁可少买）"
            " (session %s)",
            portfolio_id, stock_code, str(trade_type or "").upper(), day_key,
            total, others, strategy_id, self.session_id)
        self._emit_risk_safe({
            "session_id": self.session_id,
            "engine": self._engine_key,
            "rule": "external_cover_attribution",
            "action": "notice",
            "portfolio_id": portfolio_id,
            "strategy_id": strategy_id,
            "stock_code": stock_code,
            "trade_type": str(trade_type or "").lower(),
            "message": ("人工/外部成交覆盖按「组合+代码+交易日」计入（累计 %d 股），"
                        "成交归属策略 %s 与信号策略 %s 不同——多策略共池归属错配，"
                        "已按覆盖处理避免重复报单" % (total, others, strategy_id)),
        }, persist=True)
        return total

    def _cancel_deferred_covered_by_external(self, db: Session) -> int:
        """把已由人工/外部成交覆盖的 deferred 单撤销（内存队列 + DB 行）。

        由 OrderStateMachine.record_external_deals 补记完成后回调（deals 池）；
        recover 另有逐行同口径检查。撤销后不再进入 09:30 开盘档/次日放行，避免
        「手动已发送成交 + 平台再报一次」的双份委托。
        """
        try:
            rows = db.query(LiveOrder).filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status == "deferred",
            ).all()
        except Exception:  # noqa: BLE001
            logger.exception("deferred external reconcile query failed (session %s)",
                             self.session_id)
            return 0
        canceled: List[int] = []
        partial_noted = 0
        with self._book_lock:
            for lo in rows:
                qty = int(lo.quantity or 0)
                if qty <= 0:
                    continue
                since = lo.bar_time.date() if lo.bar_time else None
                cover = self._external_trade_cover(
                    db, lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                    lo.trade_type, since)
                if cover is None:
                    # 覆盖查询异常：不动队列/行（撤销是不可逆动作），只留痕；
                    # 真正的拦截由提交前闸门按 fail-closed「按已覆盖」执行。
                    logger.warning(
                        "deferred external reconcile skipped: cover query failed "
                        "(row %s, session %s) → 不撤销，交由提交闸按已覆盖拦截",
                        lo.id, self.session_id)
                    continue
                if cover >= qty:
                    lo.status = "canceled"
                    lo.error_message = (
                        "external_covered: 人工/外部成交已覆盖（累计 %d 股），"
                        "同一逻辑单已成交，撤销 deferred 防重复报单" % cover)[:500]
                    canceled.append(lo.id)
                    for o in list(self._signal_bar_deferred):
                        if (getattr(o, "_deferred_row_id", None) == lo.id
                                or (o.portfolio_id == lo.portfolio_strategy_id
                                    and o.strategy_id == lo.strategy_id
                                    and o.stock_code == lo.stock_code
                                    and o.trade_type.value.lower()
                                    == (lo.trade_type or "").lower()
                                    and int(o.quantity or 0) == qty)):
                            try:
                                self._signal_bar_deferred.remove(o)
                            except ValueError:
                                pass
                    continue
                if cover > 0:
                    # 部分覆盖：不撤销（剩余量仍要执行），只留痕；放行时提交闸
                    # 会按差额补报（问题 A 的统一口径）。
                    partial_noted += 1
                    logger.warning(
                        "deferred partial external cover: row %s %s %s covered "
                        "%d/%d shares → 保留队列，放行时只补剩余 %d 股 (session %s)",
                        lo.id, (lo.trade_type or "").upper(), lo.stock_code,
                        cover, qty, qty - cover, self.session_id)
            if canceled:
                try:
                    db.commit()
                except Exception:  # noqa: BLE001
                    db.rollback()
                    logger.exception(
                        "deferred external reconcile commit failed (session %s)",
                        self.session_id)
                    return 0
        if canceled:
            logger.warning(
                "deferred reconciled: %d 单已由人工/外部成交覆盖 → 撤销，不再放行报单 "
                "(session %s, rows=%s)",
                len(canceled), self.session_id, sorted(canceled))
        # 已发出的单同样可能被人为覆盖（问题 C）：同一回调里一并收口，不静默。
        try:
            self._handle_submitted_external_cover(db)
        except Exception:  # noqa: BLE001 — 收口失败不阻断成交补记
            db.rollback()
            logger.exception(
                "submitted external cover reconcile failed (session %s)",
                self.session_id)
        return len(canceled)

    def _handle_submitted_external_cover(self, db: Session) -> int:
        """已在途（submitted/partial）的平台单遇到人工/外部成交覆盖（问题 C）。

        背景：人工在客户端「全部发送」时，平台可能已经报出过同一逻辑单（submitted
        在途、尚未回填成交）。此时既不能继续等它成交（重复持仓），也不能静默放过。

        处置：
        - 未成交（filled_quantity==0）、已覆盖满本单数量、通道支持撤单且有
          ``order_ref`` → **撤单**并留痕（决策事件 action=cancel）；
        - 不可撤（无 order_ref / 通道不支持）或已有成交（partial/filled）→ 不撤，
          记 ``manual_intervention`` 决策事件（action=notice）说明已纳入对账，
          由持仓/现金对账兜底，绝不静默。

        只读内存态判定 + 撤单一次；不修改虚拟账本（持仓/现金以桥快照镜面为准）。
        返回撤单成功的条数。
        """
        rows = (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status.in_(["submitted", "partial"]),
            )
            .all()
        )
        if not rows:
            return 0
        cancel_fn = getattr(self._dispatcher, "cancel_order", None)
        supports_cancel = (
            callable(cancel_fn)
            and getattr(self._dispatcher, "supports_cancel", True) is not False
        )
        canceled: List[int] = []
        for lo in rows:
            qty = int(lo.quantity or 0)
            filled = int(lo.filled_quantity or 0)
            if qty <= 0:
                continue
            since = lo.bar_time.date() if lo.bar_time else None
            cover = self._external_trade_cover(
                db, lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                lo.trade_type, since)
            if cover is None or cover <= 0:
                # 覆盖未知：不在这里动在途单（撤单不可逆），提交闸已按 fail-closed
                # 拦新单；已发出的单继续由既有在途/人工核对闸守着。
                continue
            unfilled = max(0, qty - filled)
            covered_enough = cover >= max(unfilled, 1)
            message_base = (
                "人工/外部成交覆盖在途单：%s %s 委托 %d 股（已成交 %d），"
                "当日人工成交累计 %d 股" % (
                    (lo.trade_type or "").upper(), lo.stock_code, qty, filled, cover))
            if filled == 0 and covered_enough and supports_cancel and lo.order_ref:
                try:
                    ok = cancel_fn(lo.order_ref, lo.stock_code)
                except Exception as e:  # noqa: BLE001 — 撤单异常按不可撤处理
                    ok = False
                    logger.warning(
                        "external cover cancel failed: order %s ref %s: %s "
                        "(session %s)", lo.id, lo.order_ref, e, self.session_id)
                if ok:
                    lo.status = "canceled"
                    lo.error_message = (
                        "external_covered: 人工/外部成交已覆盖本单，撤单防重复成交"
                        "（累计 %d 股）" % cover)[:500]
                    canceled.append(lo.id)
                    logger.warning(
                        "external cover: cancel in-flight order %s %s %s qty=%s "
                        "(ref %s, covered %d; session %s)",
                        lo.id, lo.trade_type, lo.stock_code, qty, lo.order_ref,
                        cover, self.session_id)
                    self._recorder.record(
                        gate="external_covered", layer="live_gate", action="cancel",
                        portfolio_id=lo.portfolio_strategy_id,
                        strategy_id=lo.strategy_id, stock_code=lo.stock_code,
                        bar_time=lo.bar_time,
                        message=message_base + " → 未成交且可撤，已撤单防重复成交",
                    )
                    continue
                reason = "撤单失败"
            elif filled > 0:
                reason = "本单已有成交（不可撤）"
            elif not lo.order_ref:
                reason = "无 order_ref（不可撤）"
            elif not supports_cancel:
                reason = "通道不支持撤单"
            else:
                reason = "覆盖量未达本单未成交量"
            # 不可撤/已成交/覆盖不足：不静默，记 manual_intervention 并纳入对账。
            logger.warning(
                "external cover on in-flight order: %s, %s → 记 manual_intervention，"
                "纳入持仓/现金对账（session %s）", message_base, reason, self.session_id)
            self._recorder.record(
                gate=_MANUAL_INTERVENTION_GATE, layer="live_gate", action="notice",
                portfolio_id=lo.portfolio_strategy_id,
                strategy_id=lo.strategy_id, stock_code=lo.stock_code,
                bar_time=lo.bar_time,
                message=(message_base + "；%s → 不撤单，纳入对账（持仓/现金以柜台"
                         "快照镜面为准，人工核对柜台委托）" % reason),
            )
        if canceled:
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.exception(
                    "external cover cancel commit failed (session %s)",
                    self.session_id)
                return 0
            logger.warning(
                "external cover: %d in-flight order(s) canceled to avoid duplicate "
                "fill (session %s, rows=%s)",
                len(canceled), self.session_id, sorted(canceled))
        return len(canceled)

    def _find_duplicate_deferred_row(
        self, db: Session, order: OrderEvent
    ) -> Optional[LiveOrder]:
        """A 源头幂等：查同键已存在的 deferred 落库行（无则返回 None）。

        键 = (组合, 策略, 股票, 方向, signal_bar_date, 数量)。相对需求给的 4 元组
        (portfolio_strategy_id, stock_code, trade_type, signal_bar_date) 多带
        strategy_id 与 quantity，理由是存在合法的同日同向多笔：
        - strategy_id：同一组合内多策略可各持同一只票，同日各自触发止损/减仓
          （positions 按策略独立维护）。4 元组会把第二笔合法卖单误判为重复丢弃，
          导致该策略持仓卖不掉；
        - quantity：同策略同日分批减仓（reduce_ratio 分档止盈）需要多笔，仅按方向
          去重会吞掉后一档。
        重启重复驱动产生的是字段全同的同一逻辑单，仍会被拦下（2026-11-04 的 6 条
       重复卖单即 portfolio/strategy/代码/方向/日期/数量全同）。

        deferred 落库时 signal_bar_date 恒等于 bar_time 当日（defer 闸门定义），
        故用 bar_time 当日区间查。
        """
        d = order.signal_bar_date
        if d is None:
            return None
        start = datetime.combine(d, datetime.min.time())
        return (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status == "deferred",
                LiveOrder.portfolio_strategy_id == order.portfolio_id,
                LiveOrder.strategy_id == order.strategy_id,
                LiveOrder.stock_code == order.stock_code,
                LiveOrder.trade_type == order.trade_type.value.lower(),
                LiveOrder.quantity == order.quantity,
                LiveOrder.bar_time >= start,
                LiveOrder.bar_time < start + timedelta(days=1),
            )
            .order_by(LiveOrder.id)
            .first()
        )

    def _persist_deferred_queue_on_stop(self) -> int:
        """stop() 兜底：把内存 deferred 队列逐单确保有 status='deferred' 的 DB 行。

        - 行 id 存在且该行仍是 deferred → 不动（最常见：defer 时已落库）；
        - 无行 id / 行已被删（提交失败回滚、旧版本内存单）→ 先按 A 幂等键查重，
          命中则接管该行 id，未命中才补插一行。
        返回「最终有 DB 行」的条数，供 stop 日志如实汇报（不再无条件写 kept in DB）。
        任一单失败只告警，不阻断 stop（队列仍会清空，但已尽量落库）。
        """
        orders = list(self._signal_bar_deferred)
        if not orders or self._db_session_factory is None:
            return 0
        db = self._db_session_factory()
        kept = 0
        try:
            for order in orders:
                row_id = getattr(order, "_deferred_row_id", None)
                if row_id:
                    exists = (
                        db.query(LiveOrder.id)
                        .filter(LiveOrder.id == row_id,
                                LiveOrder.status == "deferred")
                        .first()
                    )
                    if exists is not None:
                        kept += 1
                        continue
                try:
                    dup = self._find_duplicate_deferred_row(db, order)
                    if dup is not None:
                        order._deferred_row_id = dup.id
                        kept += 1
                        continue
                    lo = self._persist_order_submitted(db, order, status="deferred")
                    db.flush()
                    order._deferred_row_id = lo.id
                    kept += 1
                except Exception:  # noqa: BLE001
                    db.rollback()
                    logger.exception(
                        "stop: re-persist deferred %s %s failed (session %s)",
                        order.trade_type.value, order.stock_code, self.session_id)
            db.commit()
        finally:
            db.close()
        return kept

    def _protect_buy_amount_cap(self, portfolio: Portfolio, order: OrderEvent,
                                ctx, price_type: Optional[str]) -> Optional[str]:
        """BUY 金额上限的实盘价格保护（最终审批/拆单前调用）。

        HTTP 桥默认对手价会忽略 ``order.price``，只做价×量审批不能保证实际成交
        金额不越界。桥明确支持按单限价时，取当日最新价、买方让 1 跳并夹涨跌停，
        以 ``price_type=limit`` 下发；后续 cap_quantity 按该保护限价缩量，因此
        实际买价不高于限价，成交金额不会超过 max_order_amount。

        老桥或 TDX/THS 市价模式无法提供该保证：保留原执行语义，但显式落
        ``order_amount_cap_price/approval_only``，不得把它当作实际成交硬顶。
        """
        if not _is_buy_trade_type(order.trade_type):
            return price_type
        max_amount = self._exposure_kwargs(portfolio, ctx, order).get("max_order_amount")
        if max_amount is None or max_amount <= 0:
            return price_type
        dispatcher = self._dispatcher
        supports = getattr(dispatcher, "supports_price_type", None)
        if callable(supports):
            resolved = price_type or getattr(order, "_price_type_override", None)
            if resolved is None:
                try:
                    resolved = dispatcher.resolved_price_type()
                except Exception:  # noqa: BLE001 — 能力探测失败按非限价处理
                    resolved = None
            if resolved == "limit":
                return price_type
            try:
                capable = supports("limit") is True
            except Exception:  # noqa: BLE001
                capable = False
            if capable:
                source = self._refresh_submit_price(order)
                # 仅新鲜盘口（quote/snapshot）才设保护限价：陈旧价
                # （snapshot_stale / quote_stale_fallback / signal）作限价会与回测
                # 开盘成交价脱钩（限价偏低挂不上、偏高则基准失效），退回 approval_only
                # 并显式标注 price_source，由 cap_quantity 按信号价审批，不冒充硬顶。
                if source in ("quote", "snapshot"):
                    price = order.price
                    if price is not None and price > 0:
                        price = Decimal(str(price)) + (
                            tick_size(order.stock_code) or Decimal("0.01"))
                        order.price = self._clamp_release_price(
                            order, Decimal(str(price)))
                    order._price_type_override = "limit"
                    self._rec_live(
                        "order_amount_cap_price", "protect_limit", portfolio, order,
                        param_name="max_order_amount", param_value=float(max_amount),
                        message=("单笔金额硬顶使用保护限价：%s（price_source=%s），"
                                 "按该价审批数量，实际买价不高于限价"
                                 % (fmt_price(order.price), source)),
                    )
                    return "limit"
                self._rec_live(
                    "order_amount_cap_price", "approval_only", portfolio, order,
                    param_name="max_order_amount", param_value=float(max_amount),
                    message=("提交价来源陈旧（price_source=%s），不设保护限价以免与"
                             "回测开盘成交口径脱钩；仅按信号价审批金额，对手价实际"
                             "成交可能超限，未标为实际成交硬顶" % source),
                )
                return price_type
            self._rec_live(
                "order_amount_cap_price", "approval_only", portfolio, order,
                param_name="max_order_amount", param_value=float(max_amount),
                message=("桥未确认支持按单保护限价：当前仅保证审批价×数量不超限；"
                         "对手价实际成交仍可能超限，未标为实际成交硬顶"),
            )
            return price_type

        channel = getattr(dispatcher, "channel", None)
        tdx_mode = getattr(dispatcher, "_price_mode", None)
        ths_mode = getattr(dispatcher, "ths_price_mode", None)
        approval_only = (
            (channel == "tdx_tq" and tdx_mode not in (None, "my", "cage"))
            or (ths_mode is not None and ths_mode != "approval")
        )
        if approval_only:
            self._rec_live(
                "order_amount_cap_price", "approval_only", portfolio, order,
                param_name="max_order_amount", param_value=float(max_amount),
                message=("当前市价/跟价模式不受审批价约束：仅保证委托审批金额，"
                         "实际成交可能超限；改用自填价/approval 才形成价格硬顶"),
            )
        return price_type

    def _exposure_kwargs(self, portfolio: Portfolio, ctx, order=None) -> dict:
        """B-2 策略级敞口上限（#3，与 BacktestEngine._exposure_kwargs 完全同式）。

        enabled 判定 exposure_cap_enabled；策略持仓市值口径 = portfolio.holdings_value(ctx)
        （该策略虚拟持仓按最近已知价估值，_handle_bar 顶部 total_value(bar) 已刷新
        价格快照，与回测「上一 bar 收盘估值」同口径）；上限 = capital_ratio × 组合
        初始资金。关闭返回空 dict，cap_quantity/execute 走默认 None（行为不变）。

        同时携带策略级单笔最大买入金额（可选 None=不限，与回测同式透传
        cap_quantity，双端生效）。
        """
        kwargs = {}
        # 等权模式（2026-12-23 用户裁定）：max_order_amount / max_order_pct_equity
        # 恢复为硬上限（与普通审批段同式，signals 定量后整手削量、余量留现金）；
        # 单仓预算仍用本单等权目标金额做成交价复核。
        if getattr(ctx, "unlimited_equal_weight_enabled", False):
            if getattr(ctx, "exposure_cap_enabled", False):
                kwargs["strategy_position_value"] = portfolio.holdings_value(ctx)
                kwargs["strategy_capital_limit"] = (
                    ctx.capital_ratio * portfolio.account.initial_capital)
            kwargs["max_order_amount"] = resolve_order_amount_cap(
                ctx, portfolio._strategy_fund(ctx))
            target = getattr(order, "_eqw_target_amount", None)
            kwargs["single_open_budget"] = (
                Decimal(str(target)) if target is not None else None)
            return kwargs
        if getattr(ctx, "exposure_cap_enabled", False):
            kwargs["strategy_position_value"] = portfolio.holdings_value(ctx)
            kwargs["strategy_capital_limit"] = (
                ctx.capital_ratio * portfolio.account.initial_capital
            )
        _moa = getattr(ctx, "max_order_amount", None)
        if _moa is not None:
            _moa = Decimal(str(_moa))
        # 单笔权益比例上限（2026-12-05，与回测同式）：比例 × 策略资金，与绝对金额取小
        _pct = getattr(ctx, "max_order_pct_equity", None)
        if _pct is not None:
            try:
                _pct_d = Decimal(str(_pct))
            except (InvalidOperation, TypeError, ValueError):
                _pct_d = None
            if _pct_d is not None and _pct_d > 0:
                _eq_cap = _pct_d * portfolio._strategy_fund(ctx)
                _moa = _eq_cap if _moa is None else min(_moa, _eq_cap)
        kwargs["max_order_amount"] = (
            Decimal(str(_moa)) if _moa is not None else None
        )
        # 单仓预算守卫（信号价失效保护）：与回测同式，按 single_open_ratio × 策略资金。
        # 这是单笔开仓预算，不等同于组合级 max_single_position_pct 累计仓位上限。
        _open_ratio = getattr(ctx, "single_open_ratio", None)
        if _open_ratio is not None:
            try:
                _open_ratio = Decimal(str(_open_ratio))
            except (InvalidOperation, TypeError, ValueError):
                _open_ratio = None
            if _open_ratio is not None and _open_ratio > 0:
                kwargs["single_open_budget"] = (
                    _open_ratio * portfolio._strategy_fund(ctx))
        return kwargs

    @staticmethod
    def _buy_fee_cfg(portfolio: Portfolio) -> Optional[tuple]:
        """Fix4：组合费用参数 → execute 费用感知钳制口径 (最低佣金, 买入费率)。

        cost_params 缺项（理论不可达，assemble_portfolio 恒全量装配）→ None，
        execute 跳过前置钳制（原行为）。
        """
        cp = getattr(portfolio, "cost_params", None) or {}
        min_comm = cp.get("min_commission")
        rate = cp.get("buy_commission_rate")
        if min_comm is None or rate is None:
            return None
        return (min_comm, rate)

    def _rec_live(
        self, gate: str, action: str, portfolio: Portfolio, order: OrderEvent,
        message: Optional[str] = None, bar_time: Optional[datetime] = None,
        requested_qty: Optional[int] = None, final_qty: Optional[int] = None,
        param_name: Optional[str] = None, param_value: Optional[float] = None,
    ) -> None:
        """记录一条实盘专属闸门事件（收盘/日历/去重/在途/桥拒单/成交量）。

        requested_qty/final_qty 用于达成率与缩量幅度统计（与回测同字段口径）。
        """
        self._recorder.record(
            gate=gate, layer="live_gate", action=action,
            portfolio_id=portfolio.portfolio_id,
            strategy_id=order.strategy_id,
            stock_code=order.stock_code,
            bar_time=bar_time or order.bar_time,
            message=message,
            requested_qty=requested_qty,
            final_qty=final_qty,
            param_name=param_name,
            param_value=param_value,
        )

    def _t1_state_map(self) -> dict:
        """T+1 拦截事件聚合状态：key=(session, 组合, 策略, 代码, 日期) → 计数。"""
        state = getattr(self, "_t1_block_state", None)
        if state is None:
            state = {}
            self._t1_block_state = state
        return state

    @staticmethod
    def _t1_block_key(ev):
        """判定事件是否属「T+1 当日可卖不足拦截」并返回聚合键（否则 None）。

        cap_quantity 的 ``t1_insufficient`` 与审批失败兜底的 ``approval/block``
        （message 含 T+1）是同一原因的两条观测事件，按同一键聚合；其他闸门
        （资金不足/仓位上限/涨跌停等）不参与，行为完全不变。
        """
        gate = getattr(ev, "gate", None)
        action = getattr(ev, "action", None)
        bt = getattr(ev, "bar_time", None)
        if bt is None:
            return None
        is_t1 = False
        if gate == "t1_insufficient" and action == "block":
            is_t1 = True
        elif gate == "approval" and action == "block":
            msg = getattr(ev, "message", "") or ""
            is_t1 = "T+1 可卖不足" in msg
        if not is_t1:
            return None
        return (
            getattr(ev, "portfolio_id", None),
            getattr(ev, "strategy_id", None),
            getattr(ev, "stock_code", None),
            bt.date(),
        )

    def _prune_t1_states(self, today: date) -> None:
        state = getattr(self, "_t1_block_state", None)
        if not state:
            return
        cutoff = today - timedelta(days=5)
        for key in [k for k in state if k[-1] < cutoff]:
            state.pop(key, None)

    def _recover_t1_blocks(
        self, stock_code: Optional[str] = None, *, available=None,
        trigger: str = "",
    ) -> None:
        """T+1 拦截状态解除：把聚合计数转成一条状态变化事件（排队待落库+SSE）。"""
        state = getattr(self, "_t1_block_state", None)
        if not state:
            return
        pending = getattr(self, "_pending_t1_recoveries", None)
        if pending is None:
            pending = []
            self._pending_t1_recoveries = pending
        for key in list(state):
            pid, sid, code, day = key
            if stock_code is not None and code != stock_code:
                continue
            rec = state.pop(key)
            count = int(rec.get("count", 1) or 1)
            first_bt = rec.get("first_bar_time")
            last_bt = rec.get("last_bar_time")
            avail_txt = ("当前桥可用 %s 股" % available) if available is not None else "状态已变化"
            msg = (
                "T+1 可卖不足状态解除（%s）：当日累计拦截 %d 次，首次 %s，末次 %s；%s"
                % (trigger or "state_changed", count,
                   first_bt.strftime("%H:%M") if isinstance(first_bt, datetime) else first_bt,
                   last_bt.strftime("%H:%M") if isinstance(last_bt, datetime) else last_bt,
                   avail_txt)
            )
            pending.append({
                "gate": "t1_insufficient_recovered",
                "layer": "t1",
                "action": "notice",
                "portfolio_id": rec.get("portfolio_id"),
                "strategy_id": rec.get("strategy_id"),
                "stock_code": code,
                "bar_time": last_bt,
                "param_name": "suppressed_count",
                "param_value": float(count),
                "actual_value": (float(available) if available is not None else None),
                "requested_qty": rec.get("requested_qty"),
                "final_qty": None,
                "message": msg,
            })

    def _drain_decisions(self, db, portfolio: Portfolio) -> None:
        """把本 bar 缓冲的决策闸门事件落 LiveDecisionEvent + 推 SSE，一次 commit。

        同一 (bar_time, 组合, 策略, 票, 闸门, 动作, 参数) 只保留首条——daily_closer
        用同一份日线快照依次驱动 1d/1w/1mon，风控会在每个周期重跑一遍，事件级去重
        避免同一决策被落库/推送三轮（去重只作用于观测链路，不影响交易本身）。

        T+1 当日可卖不足拦截聚合（2026-12-15）：同一 (组合, 策略, 票, 日期) 的
        t1_insufficient / approval(T+1) 拦截首次落库+推 SSE，后续同状态只累加
        计数不再刷事件；可卖量恢复/卖出提交后由 ``_recover_t1_blocks`` 发一条
        解除事件（t1_insufficient_recovered）带累计拦截次数。不影响任何交易判定。
        失败不影响交易主链路（仅观测）：回滚本批事件行、记异常，不抛出。
        """
        events = self._recorder.drain()
        recoveries = list(getattr(self, "_pending_t1_recoveries", None) or [])
        if recoveries:
            self._pending_t1_recoveries = []
        if not events and not recoveries:
            return
        try:
            for ev in events:
                t1_key = self._t1_block_key(ev)
                if t1_key is not None:
                    state = self._t1_state_map()
                    rec = state.get(t1_key)
                    if rec is not None:
                        rec["count"] = int(rec.get("count", 0)) + 1
                        rec["last_bar_time"] = ev.bar_time
                        continue
                    state[t1_key] = {
                        "count": 1,
                        "first_bar_time": ev.bar_time,
                        "last_bar_time": ev.bar_time,
                        "portfolio_id": ev.portfolio_id,
                        "strategy_id": ev.strategy_id,
                        "stock_code": ev.stock_code,
                        "requested_qty": ev.requested_qty,
                    }
                    self._prune_t1_states(ev.bar_time.date())
                key = None
                if ev.bar_time is not None:
                    key = (
                        ev.bar_time, ev.portfolio_id, ev.strategy_id,
                        ev.stock_code, ev.gate, ev.action, ev.param_name,
                    )
                if not self._first_emit_for_key(key):
                    continue
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate=ev.gate,
                    layer=ev.layer,
                    action=ev.action,
                    portfolio_id=ev.portfolio_id,
                    strategy_id=ev.strategy_id,
                    stock_code=ev.stock_code,
                    bar_time=ev.bar_time,
                    param_name=ev.param_name,
                    param_value=ev.param_value,
                    actual_value=ev.actual_value,
                    requested_qty=ev.requested_qty,
                    final_qty=ev.final_qty,
                    message=(ev.message or "")[:200],
                ))
                self._emit("decision", {
                    "portfolio_id": ev.portfolio_id,
                    "strategy_id": ev.strategy_id,
                    "stock_code": ev.stock_code,
                    "gate": ev.gate,
                    "layer": ev.layer,
                    "action": ev.action,
                    "param_name": ev.param_name,
                    "param_value": ev.param_value,
                    "actual_value": ev.actual_value,
                    "requested_qty": ev.requested_qty,
                    "final_qty": ev.final_qty,
                    "message": ev.message,
                    "bar_time": ev.bar_time.isoformat() if ev.bar_time else None,
                })
            for rec_ev in recoveries:
                db.add(LiveDecisionEvent(
                    live_session_id=self.session_id,
                    gate=rec_ev["gate"],
                    layer=rec_ev["layer"],
                    action=rec_ev["action"],
                    portfolio_id=rec_ev.get("portfolio_id"),
                    strategy_id=rec_ev.get("strategy_id"),
                    stock_code=rec_ev.get("stock_code"),
                    bar_time=rec_ev.get("bar_time"),
                    param_name=rec_ev.get("param_name"),
                    param_value=rec_ev.get("param_value"),
                    actual_value=rec_ev.get("actual_value"),
                    requested_qty=rec_ev.get("requested_qty"),
                    final_qty=rec_ev.get("final_qty"),
                    message=(rec_ev.get("message") or "")[:200],
                ))
                bt = rec_ev.get("bar_time")
                self._emit("decision", {
                    "portfolio_id": rec_ev.get("portfolio_id"),
                    "strategy_id": rec_ev.get("strategy_id"),
                    "stock_code": rec_ev.get("stock_code"),
                    "gate": rec_ev["gate"],
                    "layer": rec_ev["layer"],
                    "action": rec_ev["action"],
                    "param_name": rec_ev.get("param_name"),
                    "param_value": rec_ev.get("param_value"),
                    "actual_value": rec_ev.get("actual_value"),
                    "requested_qty": rec_ev.get("requested_qty"),
                    "final_qty": rec_ev.get("final_qty"),
                    "message": rec_ev.get("message"),
                    "bar_time": bt.isoformat() if isinstance(bt, datetime) else bt,
                })
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("drain decision events failed (session %s)", self.session_id)

    def _persist_decision_now(
        self, gate: str, action: str, *, layer: str = "live_gate",
        portfolio: Optional[Portfolio] = None, order=None, message: str = "",
        requested_qty: Optional[int] = None, final_qty: Optional[int] = None,
    ) -> None:
        """同步落一条决策事件（best-effort，绝不抛）。

        `_rec_live` 只把事件放进 recorder 缓冲，等下一根 bar 的 `_drain_decisions`
        统一 commit + 推 SSE。停会话 / 重启恢复这类「之后不会再有下一轮 drain」的
        路径必须直接写库，否则事件丢失（P1#2，2026-11-16）。
        """
        if self._db_session_factory is None:
            return
        db = None
        try:
            db = self._db_session_factory()
            db.add(LiveDecisionEvent(
                live_session_id=self.session_id,
                gate=str(gate)[:40],
                layer=str(layer)[:20],
                action=str(action)[:20],
                portfolio_id=getattr(portfolio, "portfolio_id", None),
                strategy_id=getattr(order, "strategy_id", None),
                stock_code=getattr(order, "stock_code", None),
                bar_time=getattr(order, "bar_time", None),
                requested_qty=requested_qty,
                final_qty=final_qty,
                message=(message or "")[:200],
            ))
            db.commit()
        except Exception:  # noqa: BLE001
            if db is not None:
                db.rollback()
            logger.warning(
                "persist decision event failed gate=%s (session %s)",
                gate, self.session_id, exc_info=True)
        finally:
            if db is not None:
                db.close()

    # ------------------------------------------------------------------
    # H2 拆单剩余量持久化 / 一键补发
    # ------------------------------------------------------------------
    def _persist_split_remainders_now(self, entries) -> None:
        """停会话时把未提交子单写成 ``split_remainder`` 待补发行（best-effort）。

        写一张 ``live_session_pending_changes`` 行/子单：old_value 存
        ``code|signal_name``，new_value 存 ``trade_type|qty|price|signal_type|period``。
        不用 JSON 是因为 new_value 只有 64 字符；拆成列存可避免截断关键字段。
        本次快照会先作废旧 pending 快照（避免重启后重复补发历史剩余量）。
        """
        if self._db_session_factory is None:
            return
        db = None
        try:
            db = self._db_session_factory()
            db.query(LiveSessionPendingChange).filter(
                LiveSessionPendingChange.live_session_id == self.session_id,
                LiveSessionPendingChange.field == "split_remainder",
                LiveSessionPendingChange.status == "pending",
            ).update(
                {LiveSessionPendingChange.status: "discarded"},
                synchronize_session=False,
            )
            for entry in entries:
                portfolio = entry.get("portfolio")
                pid = getattr(portfolio, "portfolio_id", None)
                for child in entry.get("pending") or []:
                    qty = int(getattr(child, "quantity", 0) or 0)
                    if qty <= 0:
                        continue
                    tt = getattr(child, "trade_type", None)
                    st = getattr(child, "signal_type", None)
                    price = getattr(child, "price", None)
                    code = str(getattr(child, "stock_code", "") or "")
                    sig_name = str(getattr(child, "signal_name", "") or "")
                    period = str(
                        getattr(child, "period", None)
                        or entry.get("period") or "")
                    new_value = "|".join([
                        str(getattr(tt, "value", tt) or ""),
                        str(qty),
                        "" if price is None else str(price),
                        str(getattr(st, "value", st) or ""),
                        period[:10],
                    ])
                    db.add(LiveSessionPendingChange(
                        live_session_id=self.session_id,
                        portfolio_strategy_id=pid,
                        strategy_id=getattr(child, "strategy_id", None),
                        field="split_remainder",
                        old_value=("%s|%s" % (code, sig_name))[:64],
                        new_value=new_value[:64],
                        status="pending",
                        note="停会话丢失拆单剩余，待人工一键补发",
                    ))
            db.commit()
        except Exception:  # noqa: BLE001
            if db is not None:
                db.rollback()
            logger.warning(
                "persist split remainders failed (session %s)",
                self.session_id, exc_info=True)
        finally:
            if db is not None:
                db.close()

    def reorder_split_remainders(self, items: List[dict]) -> dict:
        """H2 一键补发：逐笔重建订单并重走完整提交链（须运行中引擎）。

        ``items`` 由 service 解析待补发行得到：portfolio_strategy_id / strategy_id /
        stock_code / trade_type / quantity / price / signal_type / period / id。
        与人工补单共用 ``_submit_one_order``（闸门/去重/资金/T+1 全生效），
        但**不要求 manual 模式**——这是对停止丢弃子单的补偿，不是人工新单。
        """
        results: List[dict] = []
        for item in items:
            row_id = item.get("id")
            try:
                pid = int(item.get("portfolio_strategy_id"))
                portfolio = self._approval_portfolio(pid)
                if portfolio is None:
                    raise ManualActionError(
                        "组合 %s 不在本会话运行实例中" % pid, 409)
                code = str(item.get("stock_code") or "").strip().upper()
                if not code:
                    raise ManualActionError("stock_code 不能为空")
                try:
                    tt = TradeType(str(item.get("trade_type") or "").upper())
                except ValueError:
                    raise ManualActionError("trade_type 仅支持 BUY/SELL")
                qty = int(item.get("quantity") or 0)
                if qty <= 0:
                    raise ManualActionError("quantity 必须为正整数")
                ctx = self._manual_ctx(portfolio, item.get("strategy_id"))
                px = self._manual_price(portfolio, code, item.get("price"), tt)
                try:
                    st = SignalType(
                        str(item.get("signal_type") or "").upper()
                        or (SignalType.CLOSE.value if tt == TradeType.SELL
                            else SignalType.OPEN.value))
                except ValueError:
                    st = SignalType.CLOSE if tt == TradeType.SELL else SignalType.OPEN
                order = OrderEvent(
                    strategy_id=ctx.strategy_id,
                    portfolio_id=pid,
                    stock_code=code,
                    trade_type=tt,
                    signal_type=st,
                    quantity=qty,
                    price=px,
                    bar_time=self.ctx.clock(),
                    signal_name="split_reorder",
                    period=item.get("period") or None,
                )
                db = self._db_session_factory()
                try:
                    self._submit_one_order(db, portfolio, order, period=None,
                                           emit_signal=False)
                finally:
                    db.close()
                accepted = bool(getattr(order, "_live_order_id", None))
                results.append({
                    "id": row_id,
                    "stock_code": code,
                    "trade_type": tt.value,
                    "quantity": qty,
                    "price": float(px),
                    "status": "accepted" if accepted else "blocked",
                })
            except Exception as exc:  # noqa: BLE001 — 逐笔互不影响
                results.append({
                    "id": row_id,
                    "stock_code": item.get("stock_code"),
                    "trade_type": item.get("trade_type"),
                    "quantity": item.get("quantity"),
                    "status": "rejected",
                    "reason": "%s: %s" % (type(exc).__name__, exc),
                })
        return {"results": results}

    # 重启恢复拆单一致性校验的回溯窗口：拆单子单通常当日/次日成交完毕，10 天足够
    # 覆盖「停机跨周末」，同时避免全表扫描。
    _SPLIT_RECOVER_LOOKBACK_DAYS = 10

    def _audit_split_children_on_recover(self, db: Session) -> None:
        """P1#2（2026-11-16）：重启后校验「拆单子单目标量 − 已成交量」与内存队列。

        未提交子单只存在内存 `_split_children`，重启即丢（恢复后内存队列必为空）。
        这里用持久痕迹反查：`live_bar_order_marks` 的 seq>0 行 = 某父单拆出的子单
        标记，对应 `live_orders` 里同 bar_time 的子单行。若仍存在 submitted/partial
        子单（未成交量 > 0）而内存队列已空 → 剩余子单永远不会续发，记告警事件
        （只提示不补单：补发会改变当日成交笔数，属人工决策口径）。
        """
        try:
            cutoff = now_shanghai() - timedelta(days=self._SPLIT_RECOVER_LOOKBACK_DAYS)
            marks = (
                db.query(
                    LiveBarOrderMark.portfolio_strategy_id,
                    LiveBarOrderMark.strategy_id,
                    LiveBarOrderMark.stock_code,
                    LiveBarOrderMark.bar_time,
                    LiveBarOrderMark.direction,
                )
                .filter(
                    LiveBarOrderMark.live_session_id == self.session_id,
                    LiveBarOrderMark.seq > 0,
                    LiveBarOrderMark.bar_time >= cutoff,
                )
                .all()
            )
            if not marks:
                return
            keys = set(marks)
            times = {k[3] for k in keys}
            rows = (
                db.query(LiveOrder)
                .filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.bar_time.in_(times),
                    LiveOrder.status.in_(["submitted", "partial"]),
                )
                .all()
            )
            groups: Dict[tuple, Dict[str, int]] = {}
            for lo in rows:
                k = (lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                     lo.bar_time, str(lo.trade_type or "").lower())
                if k not in keys:
                    continue
                g = groups.setdefault(k, {"qty": 0, "filled": 0, "count": 0})
                g["qty"] += int(lo.quantity or 0)
                g["filled"] += int(lo.filled_quantity or 0)
                g["count"] += 1
            for (pid, sid, code, bt, direction), g in groups.items():
                remaining = g["qty"] - g["filled"]
                if remaining <= 0:
                    continue
                msg = (
                    "重启恢复发现拆单子单仍在途（%s %s bar=%s，%d 笔，剩余未成交 %d 股），"
                    "但内存拆单队列已随重启丢失：后续子单不会再提交，请人工确认是否补单"
                    % ((direction or "").upper() or "-", code, bt, g["count"], remaining)
                )
                logger.warning("recover: %s (session %s)", msg, self.session_id)
                self._emit_risk_safe({
                    "session_id": self.session_id,
                    "gate": "split_children_lost",
                    "action": "notice",
                    "rule": "split_queue_lost_on_restart",
                    "portfolio_id": pid,
                    "strategy_id": sid,
                    "stock_code": code,
                    "bar_time": bt.strftime("%Y-%m-%d %H:%M:%S") if bt else None,
                    "requested_qty": g["qty"],
                    "final_qty": g["filled"],
                    "message": msg,
                }, persist=True)
                # 告警外发（旁路）：重启后拆单队列丢失，剩余量不再提交
                notify(
                    "warn", "拆单子单丢失（重启遗留）", msg,
                    gate="split_children_lost_restart", code=code,
                    trade_date=now_shanghai().date(),
                    fields={"会话": self.session_id, "组合": pid,
                            "剩余未成交": "%d 股" % remaining},
                )
        except Exception:  # noqa: BLE001 — 观测性校验失败不阻断起账
            db.rollback()
            logger.warning("recover: 拆单一致性校验失败 (session %s)",
                           self.session_id, exc_info=True)

    def _persist_breaker_count(
        self, portfolio: Portfolio, total_value: Decimal = None
    ) -> None:
        """H4：薄委托 → BreakerService.persist_count（0010 步骤 4）。"""
        self._breaker.persist_count(portfolio, total_value)

    def recover_breaker(self, portfolio_id: int) -> bool:
        """手动恢复某组合熔断（公共方法，薄委托 → BreakerService.recover，0010 步骤 4）。"""
        return self._breaker.recover(portfolio_id)

    def _dispatch_period_bar(self, period: str, boundary_time: datetime) -> str:
        """C6(A) 边界分发（薄委托 → MarketDataService.dispatch_period_bar）。

        返回 "dispatched" / "stale" / "empty" / "no_strategy"（语义见
        MarketDataService 同名方法），引擎据此决定 boundary 是否登记、是否挂待补偿
        （stale 与 empty 都挂待补偿，no_strategy 不挂）。
        """
        return self.market_data.dispatch_period_bar(period, boundary_time)

    # 待补偿边界最长等待：手册 refresh_cache 刷新窗口为 10 分钟（正文）/ 5 分钟（示例
    # 注释），取 15 分钟覆盖一个刷新窗口；超窗后旧边界不再派发（迟到的信号可能已与
    # 当前仓位/价格脱节），只记 WARNING。
    _PENDING_BOUNDARY_TTL = timedelta(minutes=15)

    def _retry_pending_boundaries(self, now_bar_time: datetime) -> None:
        """重试被新鲜度闸拦下的周期边界（拿到当日 bar 才派发，fail-safe 补偿）。

        每根 1m bar 调一次：逐 boundary 逐 period 重跑 _dispatch_period_bar；
        返回 "dispatched" 即从 pending 移除该 period，全部移除后清 boundary。
        跨日残留或超 _PENDING_BOUNDARY_TTL 放弃（旧 bar 不再触发，记 WARNING）。
        BridgeUnavailableError 向上抛（与正常边界分发同口径，由 _on_bar 置离线）。
        """
        if not self._pending_boundaries:
            return
        for bt in list(self._pending_boundaries):
            cross_day = bt.date() != now_bar_time.date()
            if cross_day or now_bar_time - bt > self._PENDING_BOUNDARY_TTL:
                periods = sorted(self._pending_boundaries[bt])
                backfill_status: Dict[str, str] = {}
                # 超窗放弃前最后兜底：尝试从已下载的原生分钟数据回补该周期 bar
                # （跨日不补——旧交易日 bar 不再触发交易，保留放弃策略）。
                if not cross_day:
                    for period in list(periods):
                        try:
                            st = self.market_data.backfill_period_bar_from_native(
                                period, bt)
                        except Exception:  # noqa: BLE001
                            logger.exception(
                                "native backfill %s boundary %s error", period, bt)
                            st = "error"
                        backfill_status[period] = st
                        if st == "dispatched":
                            self._pending_boundaries[bt].discard(period)
                    periods = sorted(self._pending_boundaries.get(bt) or ())
                if periods:
                    reason = (
                        "跨日" if cross_day
                        else "超窗 %d 分钟"
                             % int(self._PENDING_BOUNDARY_TTL.total_seconds() // 60)
                    )
                    logger.warning(
                        "周期边界补偿放弃：boundary=%s periods=%s（%s，原生回补未命中）",
                        bt, periods, reason,
                    )
                    # F3：放弃的周期边界即当日永久缺失的分钟，进入日终缺失段清单。
                    self._record_missing_minutes([bt])
                    self._report_boundary_abandoned(
                        bt, periods, cross_day, backfill_status)
                self._pending_boundaries.pop(bt, None)
                continue
            for period in list(self._pending_boundaries[bt]):
                try:
                    status = self._dispatch_period_bar(period, bt)
                except BridgeUnavailableError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("retry %s boundary %s error", period, bt)
                    continue
                if status == "dispatched":
                    self._pending_boundaries[bt].discard(period)
            if not self._pending_boundaries.get(bt):
                self._pending_boundaries.pop(bt, None)

    def _report_boundary_abandoned(
        self, boundary_time: datetime, periods: List[str], cross_day: bool,
        backfill_status: Optional[dict] = None,
    ) -> None:
        """周期边界缺失明确告警（risk 事件 + 落库，gate=period_boundary_abandoned）。"""
        reason = (
            "跨日" if cross_day
            else "超过 %d 分钟补偿窗口"
                 % int(self._PENDING_BOUNDARY_TTL.total_seconds() // 60)
        )
        detail = ""
        if backfill_status:
            detail = "；原生分钟回补结果：" + ",".join(
                "%s=%s" % (k, v) for k, v in sorted(backfill_status.items()))
        msg = (
            "周期边界缺失告警：boundary=%s periods=%s 已放弃（%s）%s；"
            "对应周期 bar 当日永久缺失，已登记日终缺失分钟段"
            % (boundary_time.strftime("%Y-%m-%d %H:%M"),
               ",".join(periods), reason, detail)
        )
        logger.warning("[period-boundary-abandoned] %s", msg)
        payload = {
            "rule": "period_boundary_missing",
            "gate": "period_boundary_abandoned",
            "level": "warning",
            "action": "notice",
            "periods": list(periods),
            "boundary_time": boundary_time.strftime("%Y-%m-%d %H:%M:%S"),
            "bar_time": boundary_time.strftime("%Y-%m-%d %H:%M:%S"),
            "cross_day": bool(cross_day),
            "backfill_status": dict(backfill_status or {}),
            "message": msg,
        }
        try:
            self._emit_risk_safe(payload, persist=True)
        except Exception:  # noqa: BLE001
            logger.warning("emit period_boundary_abandoned risk failed", exc_info=True)

    # ---------------- F3：日终缺失分钟段清单 ----------------
    def _record_missing_minutes(self, missing) -> None:
        """登记「仍缺」的分钟时间点（按交易日分桶，只留最近 5 天防无限增长）。"""
        if not missing:
            return
        if getattr(self, "_day_missing_minutes", None) is None:
            self._day_missing_minutes = {}
        for m in missing:
            if not isinstance(m, datetime):
                continue
            self._day_missing_minutes.setdefault(m.date(), set()).add(m)
        if len(self._day_missing_minutes) > 5:
            for d in sorted(self._day_missing_minutes)[:-5]:
                self._day_missing_minutes.pop(d, None)

    # ---------------- F4：收盘后抽样交叉校验（只观测）----------------
    def _report_daily_cross_check(self, today: date) -> None:
        """抽样比较通达信日线与实盘行情路径的当日收盘价（默认关闭）。

        默认关闭（``live.cross_check.enabled=false``）：首行返回，不取数、不发事件。
        只观测：偏差超阈值记 ``gate=data_cross_check`` 的 risk 事件（落库 + 通知），
        不写账本、不产生订单、不影响任何交易判定。每交易日一次。
        """
        try:
            cfg = (load_config() or {}).get("live") or {}
        except Exception:  # noqa: BLE001
            return
        section = cfg.get("cross_check") or {}
        if not isinstance(section, dict) or not bool(section.get("enabled", False)):
            return
        if self._cross_check_done_date == today:
            return
        try:
            size = int(section.get("sample_size", 5) or 0)
        except (TypeError, ValueError):
            size = 5
        try:
            max_dev = float(section.get("max_dev_pct", 1.0))
        except (TypeError, ValueError):
            max_dev = 1.0
        codes = pick_sample(getattr(self._bar_poller, "stock_codes", []), size)
        if not codes:
            return
        primary = self._tq_daily_closes(codes, today)
        secondary, secondary_name = self._live_daily_closes(codes, today)
        self._cross_check_done_date = today
        if not primary or not secondary:
            logger.info(
                "daily cross check skipped：两路取数不完整（tq=%d, live=%d, "
                "session %s, %s）",
                len(primary), len(secondary), self.session_id, today,
            )
            return
        report = compare_closes(primary, secondary, max_dev)
        text = format_report(
            report, primary_name="tq_1d", secondary_name=secondary_name)
        if not report["deviations"]:
            logger.info("[data-cross-check] %s (session %s)", text, self.session_id)
            return
        payload = {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "data_cross_check",
            "action": "deviation",
            "rule": "close_price_mismatch",
            "trade_date": today.isoformat(),
            "primary": "tq_1d",
            "secondary": secondary_name,
            "checked": int(report["checked"]),
            "deviation_count": len(report["deviations"]),
            "max_dev_pct": report["max_dev_pct"],
            "deviations": report["deviations"][:20],
            "message": text,
        }
        logger.warning("[data-cross-check] %s (session %s)", text, self.session_id)
        self._emit_risk_safe(payload, persist=True)
        try:
            notify("warn", "行情交叉校验偏差", text,
                   gate="data_cross_check", trade_date=today)
        except Exception:  # noqa: BLE001 — 通知失败不影响日终
            logger.debug("cross check notify failed", exc_info=True)

    @staticmethod
    def _tq_daily_closes(codes: List[str], today: date) -> Dict[str, float]:
        """通达信 1d 当日收盘价（只取索引最后一行且日期必须是今天）。

        口径：**不复权**——与桥 /quote（dividend_type=none）交叉校验同口径，
        否则除权日两侧收盘天然不等，会把口径差误报成行情偏差。
        """
        try:
            from core.tq.data import TQData
            raw = TQData().get_history_raw(
                stocks=list(codes), periods=["1d"],
                start=today.strftime("%Y%m%d"), end=today.strftime("%Y%m%d"),
                dividend_type="none", count=-1,
            )
        except Exception:  # noqa: BLE001 — 取数失败只是本日不校验
            logger.warning("daily cross check: TQ 日线取数失败", exc_info=True)
            return {}
        close_df = ((raw or {}).get("1d") or {}).get("Close")
        if close_df is None or len(getattr(close_df, "index", [])) == 0:
            return {}
        last = close_df.index[-1]
        last_date = last.date() if hasattr(last, "date") else last
        if last_date != today:
            return {}
        out: Dict[str, float] = {}
        columns = getattr(close_df, "columns", [])
        for code in codes:
            if code not in columns:
                continue
            px = positive_price(close_df.loc[last, code])
            if px is not None:
                out[code] = px
        return out

    def _live_daily_closes(
        self, codes: List[str], today: date,
    ):
        """实盘行情路径的当日收盘价：快照合成最后一根 1m，或桥 1d bar。"""
        synth = self._snapshot_synth
        if synth is not None:
            try:
                completed = synth.completed_bars(list(codes), count=30) or {}
            except Exception:  # noqa: BLE001
                logger.warning(
                    "daily cross check: 快照合成取数失败", exc_info=True)
                completed = {}
            out: Dict[str, float] = {}
            for code, rows in completed.items():
                for row in reversed(rows or []):
                    st = parse_bar_time(row)
                    if st is None:
                        continue
                    if st.date() == today:
                        px = positive_price(row.get("close"))
                        if px is not None:
                            out[code] = px
                        break
            return out, "snapshot_1m_close"
        out = {}
        for code in codes:
            try:
                rows = self._ctx.dispatcher.query_quote(
                    code, period="1d", count=2)
            except BridgeUnavailableError:
                # 收盘后观测失败不置离线（不影响交易链路），本日该 code 不比较
                continue
            except Exception:  # noqa: BLE001
                logger.debug(
                    "daily cross check: 桥 1d 取数失败 %s", code, exc_info=True)
                continue
            for row in reversed(rows or []):
                st = parse_bar_time(row)
                if st is None:
                    continue
                if st.date() == today:
                    px = positive_price(row.get("close"))
                    if px is not None:
                        out[code] = px
                    break
        return out, "bridge_1d"

    def _report_daily_gap(self, today: date) -> None:
        """日终输出当日缺失分钟段清单（gate=bar_gap_daily，落库 + 通知）。

        只观测：不补派、不改账本、不影响任何交易判定；报告后清空该日记录，
        保证同一交易日只输出一次（DailyCloser 15:05 清扫完成后回调）。
        """
        bucket = getattr(self, "_day_missing_minutes", None)
        minutes = sorted(bucket.pop(today, set())) if bucket else []
        if not minutes:
            return
        segments = compress_missing_segments(minutes)
        shown = segments[:20]
        text = (
            "日终缺失分钟段：%d 段 / %d 分钟（%s ~ %s）"
            % (len(segments), len(minutes),
               minutes[0].strftime("%H:%M"), minutes[-1].strftime("%H:%M"))
        )
        if len(segments) > len(shown):
            text += "，仅列前 %d 段" % len(shown)
        if shown:
            text += "；段首：" + "、".join(
                s["start"][11:16] for s in shown)
        payload = {
            "session_id": self.session_id,
            "engine": self._engine_key,
            "gate": "bar_gap_daily",
            "action": "missing_report",
            "rule": "daily_missing_minutes",
            "trade_date": today.isoformat(),
            "missing_minutes": len(minutes),
            "segment_count": len(segments),
            "segments": shown,
            "message": text,
        }
        logger.warning("[bar-gap-daily] %s (session %s)", text, self.session_id)
        self._emit_risk_safe(payload, persist=True)
        try:
            notify("warn", "实盘当日缺失分钟段", text,
                   gate="bar_gap_daily", trade_date=today)
        except Exception:  # noqa: BLE001 — 通知失败不影响日终
            logger.debug("daily gap notify failed", exc_info=True)

    # ---------------- F5：桥可用持仓（SELL 减仓上限）----------------
    def _refresh_available_map(self) -> None:
        """F5：拉桥 /positions 聚合 m_nCanUseVolume（薄委托 → MarketDataService）。

        失败（返回 False）→ 标记 T+1 检查器 fail-open（单票放行上限保护）；
        成功后检查已聚合的 T+1 拦截状态：桥可用量恢复 > 0 的票发解除事件。
        """
        ok = self.market_data.refresh_available_map()
        checker = getattr(self, "_t1_checker", None)
        if checker is None:
            return
        if hasattr(checker, "mark_fail_open"):
            checker.mark_fail_open(not ok)
        if ok:
            self._recover_available_blocks()

    def _recover_available_blocks(self) -> None:
        """桥可用量表刷新成功后，解除「可用 > 0」的 T+1 拦截聚合状态。"""
        state = getattr(self, "_t1_block_state", None)
        if not state:
            return
        checker = getattr(self, "_t1_checker", None)
        peek = getattr(checker, "peek_available", None) if checker is not None else None
        if peek is None:
            return
        codes = {key[2] for key in state}
        for code in codes:
            try:
                avail = peek(code)
            except Exception:  # noqa: BLE001
                continue
            if avail is not None and avail > 0:
                self._recover_t1_blocks(code, available=avail,
                                        trigger="available_refresh")

    # ---------------- 公式信号注入（0010 + C4 #28 三维去重）----------------
    def _fill_signal_cache(
        self,
        portfolio: Portfolio,
        bar: BarEvent,
        bars_by_code: Optional[Dict[str, list]] = None,
        df_cache: Optional[Dict] = None,
        raw_cache: Optional[Dict] = None,
    ) -> None:
        """实盘逐 bar 算公式信号填 signal_cache（薄委托 → MarketDataService）。"""
        self.market_data.fill_signal_cache(
            portfolio, bar, bars_by_code=bars_by_code,
            df_cache=df_cache, raw_cache=raw_cache,
        )

    def _fetch_cached_bars(
        self,
        df_cache: Dict,
        bars_by_code: Optional[Dict[str, list]],
        code: str,
        period: str,
        count: int,
    ) -> list:
        """拉取去重（单 bar 生命周期，薄委托 → MarketDataService）。"""
        return self.market_data._fetch_cached_bars(
            df_cache, bars_by_code, code, period, count
        )

    def _reuse_provided_with_cache(self, code: str, period: str, provided: list, count: int) -> list:
        """BarPoller 透传 bars 并入预热缓存复用（薄委托 → MarketDataService）。"""
        return self.market_data._reuse_provided_with_cache(code, period, provided, count)

    @staticmethod
    def _bars_to_formula_df(bars: list, code: str) -> Optional[dict]:
        """桥 bar dict 列表 → OHLCV DataFrame dict（薄委托 → MarketDataService）。"""
        return MarketDataService._bars_to_formula_df(bars, code)

    @staticmethod
    def _extract_latest_signal(raw: Optional[dict], code: str) -> List[dict]:
        """取公式返回最后一条 bar 的信号（薄委托 → MarketDataService）。"""
        return MarketDataService._extract_latest_signal(raw, code)

    def _inject_startup_periods(self, daily_time: datetime, *, periods=None) -> None:
        """C6(C)：1w/1mon 通达信启动注入（薄委托 → MarketDataService）。

        规范 2026-11-23：只有「周期末交易日 + 已收盘」才允许在启动时写入完成
        周期信号；盘中启动不得把滚动周期值写进 signal_cache。
        """
        self.market_data.inject_startup_periods(daily_time, periods=periods)

    def _startup_periods_missing(self, daily_time: datetime) -> bool:
        """1w/1mon 信号是否全部已预填（薄委托 → MarketDataService）。"""
        return self.market_data.startup_periods_missing(daily_time)

    # ---------------- 订单状态机 + 成交回报回填（委托 OrderStateMachine，0010 步骤 3）----------------
    # 下列方法为薄委托：实现已迁入 core.engine.live.order_machine.OrderStateMachine。
    # 同名方法/静态方法保留于此，既有调用点与测试直连（engine._poll_deals()、
    # engine._backfill_order(...)、engine._match_by_remark(...) 等）穿透到协作者。
    def _persist_order_submitted(self, db: Session, order: OrderEvent,
                                 status: str = "submitted") -> LiveOrder:
        return self._order_machine.persist_order_submitted(db, order, status=status)

    def _try_match_order_ref(self, live_order: LiveOrder, claimed_refs=None,
                             orders=None) -> None:
        self._order_machine.try_match_order_ref(
            live_order, claimed_refs=claimed_refs, orders=orders)

    @staticmethod
    def _match_by_remark(orders, expected_remark, claimed):
        return OrderStateMachine.match_by_remark(orders, expected_remark, claimed)

    @staticmethod
    def _match_legacy_fuzzy(live_order, orders, claimed):
        return OrderStateMachine.match_legacy_fuzzy(live_order, orders, claimed)

    def _poll_deals(self) -> list:
        """薄委托 → OrderStateMachine.poll_deals；返回撤单收敛（canceled）单 id 列表。"""
        return self._order_machine.poll_deals()

    def _sync_terminal_order_status(self, db: Session, pending: list,
                                    orders: Optional[list],
                                    deals: Optional[list]) -> None:
        self._order_machine.sync_terminal_order_status(db, pending, orders, deals)

    #: 柜台仍在撮合/可撤的活单状态（46/47 见 order_machine 状态表）。
    _BROKER_LIVE_STATUS = (50, 51, 52, 55)
    #: 柜台已成交/部成（补报前的「可能已成交」判据）。
    _BROKER_FILLED_STATUS = (55, 56)

    def _unclaimed_filled_orphan(self, lo: LiveOrder, orders: Optional[list],
                                 claimed_refs: set) -> Optional[dict]:
        """补报前最后一道双卖闸（2026-11-26）：柜台已出现同码同向同量、且未被

        任何平台单认领的**已成交/部成**委托 → 极可能是本单点击后迟到落表并已成交
        （180s 复核时尚未出现），此时补报就是重复成交。返回该委托，由调用方跳过
        补报并留 risk 事件待人工核对；没有则返回 None。
        """
        code = str(getattr(lo, "stock_code", "") or "")
        qty = int(getattr(lo, "quantity", 0) or 0)
        if not code or qty <= 0:
            return None
        want_dir = 48 if str(getattr(lo, "trade_type", "")).upper() == "BUY" else 49
        for o in orders or []:
            if int(o.get("direction") or 0) != want_dir:
                continue
            if "%s.%s" % (o.get("instrument") or "", o.get("exchange") or "") != code:
                continue
            if int(o.get("volume") or 0) != qty:
                continue
            if int(o.get("status") or 0) not in self._BROKER_FILLED_STATUS:
                continue
            ref = str(o.get("order_ref") or "").strip()
            if not ref or ref in claimed_refs:
                continue
            return o
        return None

    def _adopt_late_broker_order(self, lo: LiveOrder,
                                 orders: Optional[list],
                                 taken_refs: Optional[set] = None) -> bool:
        """把「迟到出现在柜台的同码同向同量活单」认领回本单（2026-11-26）。

        事故：order 35（风控卖出 603281 2400 @15.33）在通达信界面 09:30:41 点击
        发送，柜台 09:31:20 才出现委托 118693（已报 0 成交）。TDX 通道 get_orders
        对陌生 ref 补记插入时间并标 ``insert_fabricated=True``，状态机 legacy 匹配
        **一律跳过 fabricated 候选**，于是 180s 复核判「无匹配候选」→ 本单 rejected，
        柜台留下孤儿单 118693（平台侧无在途、随时可能重复卖）。

        这里做保守认领：代码 + 方向 + 委托量完全相等、状态为柜台活单、ref 未被本批
        其他单占用；**唯一候选**才绑定，歧义不绑（宁可下轮再看）。认领后回写
        order_ref、恢复 submitted，交由 poll_deals 正常跟踪成交/撤单。
        """
        if getattr(lo, "order_ref", None):
            return False
        code = str(getattr(lo, "stock_code", "") or "")
        qty = int(getattr(lo, "quantity", 0) or 0)
        if not code or qty <= 0:
            return False
        want_dir = 48 if str(getattr(lo, "trade_type", "")).upper() == "BUY" else 49
        taken = taken_refs if taken_refs is not None else set()
        cands = []
        for o in orders or []:
            if int(o.get("direction") or 0) != want_dir:
                continue
            if "%s.%s" % (o.get("instrument") or "", o.get("exchange") or "") != code:
                continue
            if int(o.get("volume") or 0) != qty:
                continue
            if int(o.get("status") or 0) not in self._BROKER_LIVE_STATUS:
                continue
            ref = str(o.get("order_ref") or "").strip()
            if not ref or ref in taken:
                continue
            cands.append(o)
        if len(cands) != 1:
            return False
        o = cands[0]
        ref = str(o.get("order_ref"))
        lo.order_ref = ref
        lo.status = "submitted"
        if (lo.error_message or "").startswith(
                "order match timeout:"):
            lo.error_message = None
        logger.warning(
            "late-claim: order %s %s %s 柜台出现同码同向同量活单 ref=%s"
            "（insert_fabricated=%s，已报/部成）→ 认领回本单，不再判废/补报",
            getattr(lo, "id", None), lo.trade_type, code, ref,
            o.get("insert_fabricated"))
        return True

    def _consume_tdx_batch_confirm_results(self) -> None:
        """消费 TDX 批量推送模式（batch_row / batch_auto）逐笔确认结果（2026-12-15）。

        由 ``_tick_deals`` 每轮（5s）在 ``_book_lock`` 内、``_poll_deals`` 之后调用：
        - ``ok`` 或 ``clicks>0``（已点击过『发送』，含已点未认领）：只清 watch，
          委托号认领由既有 ``_poll_deals``（legacy 模糊匹配）完成；仍未认领的交
          既有 180s 复核/expire 收口（绝不重复点）；
        - ``clicks==0 且 !ok``（未点击任何『发送』）：与串行确认失败同语义——未
          报出、无重复成交风险 → 立即走 ``_requeue_rejected_order`` 回 deferred
          （受 ``_DEFERRED_RETRY_MAX`` 上限约束），不必等 180s；
        - 超时保护：watch 超过 120s 仍无结果（flush 线程异常等）→ 清表，交既有
          expire/复核路径收口。
        """
        watch = getattr(self, "_batch_confirm_watch", None)
        if not watch:
            return
        pop = getattr(self._dispatcher, "pop_batch_result", None)
        if not callable(pop):
            return
        db: Optional[Session] = None
        try:
            for key, info in list(watch.items()):
                rec = pop(key)
                if rec is None:
                    if time.monotonic() - float(info.get("ts", 0) or 0) > 120.0:
                        watch.pop(key, None)
                        logger.warning(
                            "[tdx-batch] order_id=%s 批量确认结果超时未回 → 清表，"
                            "交 expire/复核路径收口 (session %s)",
                            info.get("live_order_id"), self.session_id)
                    continue
                watch.pop(key, None)
                ok = bool(rec.get("ok"))
                clicks = int(rec.get("clicks") or 0)
                if ok or clicks > 0:
                    logger.info(
                        "[tdx-batch] order_id=%s 批量确认=%s ref=%s clicks=%d "
                        "mode=%s（%s）(session %s)",
                        info.get("live_order_id"),
                        "ok" if ok else "clicked-unclaimed",
                        rec.get("ref") or "-", clicks, rec.get("mode"),
                        rec.get("detail") or "", self.session_id)
                    continue
                # 未点击任何『发送』：判未报出 → 与串行确认失败同路径回 deferred
                if db is None:
                    db = self._db_session_factory()
                lo = (db.query(LiveOrder)
                      .filter(LiveOrder.live_session_id == self.session_id,
                              LiveOrder.id == info.get("live_order_id"))
                      .first())
                if lo is None:
                    continue
                if (str(getattr(lo, "status", "") or "") not in
                        ("submitted", "partial")
                        or getattr(lo, "order_ref", None)):
                    continue
                portfolio = next(
                    (p for p in self.portfolios
                     if p.portfolio_id == info.get("portfolio_id")), None)
                if portfolio is None:
                    continue
                try:
                    order = OrderEvent(
                        strategy_id=lo.strategy_id,
                        portfolio_id=lo.portfolio_strategy_id,
                        stock_code=lo.stock_code,
                        trade_type=TradeType(lo.trade_type.upper()),
                        signal_type=(SignalType(lo.signal_type)
                                     if lo.signal_type else SignalType.CLOSE),
                        quantity=lo.quantity,
                        price=lo.price,
                        bar_time=lo.bar_time,
                        signal_name=lo.signal_name or "",
                        signal_bar_date=(lo.bar_time.date()
                                         if lo.bar_time else None),
                    )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "[tdx-batch] 重建订单事件失败，跳过多单 %s", lo.id)
                    continue
                reason = ("tdx_batch_unconfirmed: 批量确认未点击『发送』（%s）"
                          % (rec.get("detail") or "未定位到本批目标行"))
                order._deferred_row_id = lo.id
                order._deferred_retry_count = _retry_count_from_message(
                    getattr(lo, "error_message", None))
                requeued = False
                try:
                    requeued = self._requeue_rejected_order(
                        db, portfolio, order, lo, reason,
                        gate="tdx_batch_confirm",
                        event_message=(
                            "批量确认未点击『发送』（%s）：判未报出、无重复成交"
                            "风险 → 回 deferred 重试（受 %d 次重排上限约束）"
                            % (rec.get("detail") or "未定位/未点击",
                               _DEFERRED_RETRY_MAX)))
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "[tdx-batch] 重排失败，交 expire order_id=%s", lo.id)
                if requeued:
                    order._submit_outcome = _SUBMIT_DEFERRED
                    order._submit_reason = "批量确认未点击『发送』：回 deferred 重试"
                    logger.warning(
                        "[tdx-batch] order %s %s %s x%s 未点击『发送』→ 回 deferred"
                        "（第 %d/%d 次尝试；%s）(session %s)",
                        lo.id, order.trade_type.value, order.stock_code,
                        order.quantity,
                        int(getattr(order, "_deferred_retry_count", 0) or 0) + 1,
                        _DEFERRED_RETRY_MAX + 1,
                        rec.get("detail") or "", self.session_id)
                else:
                    logger.warning(
                        "[tdx-batch] order %s %s x%s 未点击『发送』但重排次数已用尽"
                        "（%d），保持 submitted 交 expire 收口（%s）(session %s)",
                        lo.id, order.stock_code, order.quantity,
                        _DEFERRED_RETRY_MAX, rec.get("detail") or "",
                        self.session_id)
        except Exception:  # noqa: BLE001
            logger.exception(
                "consume tdx batch confirm results error (session %s)",
                self.session_id)
            if db is not None:
                db.rollback()
        finally:
            if db is not None:
                db.close()

    def _recheck_unconfirmed_pending_rows(
        self, db: Session, pending: Optional[list] = None
    ) -> None:
        """180s 到期前再核一次「已受理未认领」的待发送行（2026-11-18）。

        TDX 通道点击未生效时，客户端的行仍停在『发送』，dispatcher 当时按
        「已受理未认领」返回 None（不是拒单），订单以 submitted 留在在途集合，
        180s 后被 expire 判 rejected 终态 —— 决策静默丢失。这里在 expire 之前
        让通道复核该行（只读截图 + OCR，不点击、不取消）：
        - 仍在待发送（``pending``）→ 判未报出，回 deferred 重排（与 P1-3 同源，
          受 ``_DEFERRED_RETRY_MAX`` 与 error_message 标记约束，当日绝不重报）；
        - 行已消失/已转『已发送』（``absent``）或无法判定（``unknown``）→ 保持
          现行为（交 expire / 委托表回填），绝不把可能已报出的单再报一次。

        只对有 ``pending_row_state`` 的通道生效（HTTP 桥/THS 无此属性 → 跳过）。
        """
        state_fn = getattr(
            getattr(self, "_dispatcher", None), "pending_row_state", None)
        if not callable(state_fn):
            return
        if pending is None:
            # 与 OrderStateMachine.expire_stale_orders 同口径（DB 为记账真相；
            # _pending_orders 只是内存在途子集，不能当全量）
            try:
                pending = (
                    db.query(LiveOrder)
                    .filter(
                        LiveOrder.live_session_id == self.session_id,
                        LiveOrder.status.in_(["submitted", "partial"]),
                    )
                    .all()
                )
            except Exception:  # noqa: BLE001
                logger.exception("[unconfirmed-recheck] 查询在途单失败，跳过复核")
                return
        rows = list(pending)
        if not rows:
            return
        # 2026-11-26：先尝试把「迟到出现在柜台」的同码同向同量活单认领回本单
        # （TDX 点击后委托行可能晚 20~40s 出现，且 get_orders 补记时间被 legacy
        #  模糊匹配跳过 → 真单被误判 unclaimed）。查询失败按无候选处理。
        try:
            broker_orders = self._dispatcher.query_orders()
        except Exception:  # noqa: BLE001
            broker_orders = []
        # 已认领 ref 跨入口排除（平台其它会话 + 缠论命令单）：懒加载，只有真的要
        # 认领时才查一次，避免每个 tick 都多一次辅助查询。
        taken_refs: Optional[set] = None
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        ports = {p.portfolio_id: p for p in self.portfolios}
        for lo in rows:
            if getattr(lo, "order_ref", None):
                continue
            if str(getattr(lo, "status", "") or "").lower() not in (
                    "submitted", "partial"):
                continue
            if not getattr(lo, "bridge_order_id", None):
                continue
            created_at = getattr(lo, "created_at", None)
            if not isinstance(created_at, datetime):
                continue
            created_naive = (created_at.replace(tzinfo=None)
                             if created_at.tzinfo else created_at)
            if (now_utc - created_naive) < _ORDER_REF_MATCH_TIMEOUT:
                continue
            if taken_refs is None:
                taken_refs = self._claimed_broker_refs(db)
            if self._adopt_late_broker_order(lo, broker_orders, taken_refs):
                taken_refs.add(str(lo.order_ref))
                continue
            try:
                state = state_fn(lo)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[unconfirmed-recheck] 待发送复核异常，保持现行为 order_id=%s",
                    lo.id)
                continue
            if state != "pending":
                logger.info(
                    "[unconfirmed-recheck] %s %s order_id=%s 复核=%s，"
                    "保持 expire/回填现行为",
                    getattr(lo, "trade_type", ""), lo.stock_code, lo.id, state)
                continue
            portfolio = ports.get(lo.portfolio_strategy_id)
            if portfolio is None:
                logger.warning(
                    "[unconfirmed-recheck] 找不到组合 %s，跳过多单 %s（交 expire）",
                    lo.portfolio_strategy_id, lo.id)
                continue
            try:
                order = OrderEvent(
                    strategy_id=lo.strategy_id,
                    portfolio_id=lo.portfolio_strategy_id,
                    stock_code=lo.stock_code,
                    trade_type=TradeType(lo.trade_type.upper()),
                    signal_type=(SignalType(lo.signal_type)
                                 if lo.signal_type else SignalType.CLOSE),
                    quantity=lo.quantity,
                    price=lo.price,
                    bar_time=lo.bar_time,
                    signal_name=lo.signal_name or "",
                    # 与 recover 同口径：defer 的定义即 signal_bar_date=bar_time 当日，
                    # 放行只能发生在次一交易日的 due 窗口（当日绝不重报）
                    signal_bar_date=lo.bar_time.date() if lo.bar_time else None,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[unconfirmed-recheck] 重建订单事件失败，跳过多单 %s", lo.id)
                continue
            order._deferred_row_id = lo.id
            order._deferred_retry_count = _retry_count_from_message(
                getattr(lo, "error_message", None))
            reason = ("order_unconfirmed: 180s 内『交易信号』行仍待发送"
                      "（点击未生效，未报出）")
            try:
                requeued = self._requeue_rejected_order(
                    db, portfolio, order, lo, reason,
                    gate="order_unconfirmed",
                    event_message=(
                        "已点击『发送』但行仍待发送（点击未生效）：判为未报出，"
                        "回 deferred 重试（不是终态；受 %d 次重排上限约束）"
                        % _DEFERRED_RETRY_MAX))
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[unconfirmed-recheck] 重排失败，交 expire order_id=%s", lo.id)
                continue
            if requeued:
                logger.warning(
                    "[unconfirmed-recheck] %s %s x%s order_id=%s 180s 后行仍待发送 "
                    "→ 回 deferred（第 %d 次重排）。该行仍在通达信「交易信号」窗口"
                    "待发送，系统不会自动点/撤，请人工核对后手动『取消』"
                    "（session %s）",
                    lo.trade_type, lo.stock_code, lo.quantity, lo.id,
                    getattr(order, "_deferred_retry_count", 0), self.session_id)
                # 告警外发（旁路）：点击未生效 → 回 deferred 重排
                notify(
                    "error", "订单未确认超时重排",
                    "%s %s x%s 点击『发送』后 180s 行仍待发送（点击未生效），"
                    "已回 deferred 重试（第 %d 次重排）。该行仍在通达信「交易信号」"
                    "窗口待发送，请人工核对后手动『取消』。"
                    % (lo.trade_type, lo.stock_code, lo.quantity,
                       getattr(order, "_deferred_retry_count", 0)),
                    gate="order_unconfirmed", code=lo.stock_code,
                    trade_date=lo.bar_time.date() if lo.bar_time else None,
                    fields={"会话": self.session_id, "订单": lo.id},
                )
            else:
                logger.warning(
                    "[unconfirmed-recheck] %s %s order_id=%s 行仍待发送但重排次数"
                    "已用尽（%d），交 expire 落 rejected 终态；该行需人工『取消』"
                    "（session %s）",
                    lo.trade_type, lo.stock_code, lo.id,
                    _DEFERRED_RETRY_MAX, self.session_id)
                # 告警外发（旁路）：重排次数用尽，交 expire
                notify(
                    "critical", "订单未确认且重排耗尽",
                    "%s %s x%s 行仍待发送但重排次数已用尽（%d），将 expire 落 "
                    "rejected 终态；该行需人工『取消』。"
                    % (lo.trade_type, lo.stock_code, lo.quantity,
                       _DEFERRED_RETRY_MAX),
                    gate="order_unconfirmed_exhausted", code=lo.stock_code,
                    trade_date=lo.bar_time.date() if lo.bar_time else None,
                    fields={"会话": self.session_id, "订单": lo.id},
                )

    def _expire_stale_orders(self, db: Session, pending: Optional[list] = None) -> None:
        # 先复核「已受理未认领」的待发送行：仍在待发送 → 回 deferred（不是
        # rejected 终态）；absent/unknown/无该能力通道 → 保持原有 expire 行为。
        self._recheck_unconfirmed_pending_rows(db, pending)
        self._order_machine.expire_stale_orders(db, pending)

    def _cancel_unfilled_orders(self, db: Session) -> list:
        """A-2（I-4/C-1）：在途单超时未成交 → 真实撤单（薄委托 → OrderStateMachine）。

        返回本轮收敛为 canceled 的单（批次1 3a 追价重下挂点；其余调用方忽略）。
        """
        return self._order_machine.cancel_unfilled_orders(db)

    def _sync_pending_orders(self, db: Session) -> None:
        self._order_machine.sync_pending_orders(db)

    def _backfill_order(self, db: Session, live_order: LiveOrder, matched_deals: list) -> None:
        self._order_machine.backfill_order(db, live_order, matched_deals)

    @staticmethod
    def _parse_trade_time(deal: dict) -> datetime:
        return OrderStateMachine.parse_trade_time(deal)

    def _apply_filled_trade(self, live_order: LiveOrder, price: Decimal,
                            qty: int, amount: Decimal, commission: Decimal) -> None:
        self._order_machine.apply_filled_trade(
            live_order, price, qty, amount, commission)

    # ---------------- 峰值持久化 + 补种（与回测口径对齐，2026-11-12） ----------------
    # 回测峰值 = max(建仓成交价, 建仓后该策略周期每根完成 bar 的 close)，逐根累积、
    # 只升不降（峰值从入场价起算）。
    #
    # 实盘口径（2026-11-25 收敛）：峰值在被抬高时逐 bar UPSERT 到
    # ``live_position_peaks``；recover **只认两个权威来源**：
    # ① 表值（引擎自己逐 bar 抬峰落库的峰值）；
    # ② 基准价 ``peak_base_price``（入场价/成本；表里没有就用 ``avg_cost``），
    #    等价于回测「建仓当日峰值 = 建仓价」。
    # 历史口径（用策略周期 bar / 日线 close / 账户快照 highest_price MAX 回补）
    # 已删除：它把继承仓峰值抬到入场前的高点，与回测不同源，移动止损偏早触发。
    # 全程只 update_high（只升不降）。回测不注入 peak_persist_hook，零影响。
    _PEAK_TABLE_STALE_DAYS = 30        # live_position_peaks 超期未更新（交易日）→ 清理

    def _note_peak_raised(self, portfolio_id: int, code: str, price,
                          bar_time: Optional[datetime] = None,
                          source: str = "bar") -> None:
        """峰值抬高回调（注入 Portfolio.peak_persist_hook，只实盘用）。

        只在「新值 > 已缓冲值」时更新内存缓冲（不每 bar 都写库）；真正 UPSERT 由
        ``_flush_position_peaks`` 在 bar 收尾/快照采集/recover 时统一执行。任何异常
        都不得冒泡（风控主链路不能被观测性代码打断）。

        D6：同步记录峰值来源 ``source``（bar/table/period/daily/snapshot/cost/import），
        随峰值行落库，持仓页据此展示「峰值来自哪里」。
        """
        try:
            value = Decimal(str(price))
        except Exception:  # noqa: BLE001
            return
        if value <= 0:
            return
        key = (int(portfolio_id), str(code))
        with self._peak_lock:
            prev = self._peak_buffer.get(key)
            if prev is not None and value <= prev[0]:
                return
            # 待写缓冲里若是一条「除息强制下调」，DB 里仍是除息前的旧峰值，
            # 这次抬峰必须继续带强制标记，否则灌库时的「只升不降」WHERE 会把
            # 下调后的新基准挡在库外。
            force = bool(prev[3]) if prev is not None else False
            self._peak_buffer[key] = (value, bar_time, source, force)

    def _note_peak_adjusted(self, portfolio_id: int, code: str, price) -> None:
        """现金分红除息：峰值随价格空间同减，强制落库（2026-11-25）。

        与 ``_note_peak_raised`` 的「只升不降」相反，这里必须覆盖库里更高的
        除息前峰值，否则重启补种会把旧峰值读回来、除息日误触发移动止损。
        ``peak_bar_time`` / ``peak_source`` 保持原值（下调不是新高峰）。
        """
        try:
            value = Decimal(str(price))
        except Exception:  # noqa: BLE001
            return
        if value <= 0:
            return
        key = (int(portfolio_id), str(code))
        with self._peak_lock:
            prev = self._peak_buffer.get(key)
            if prev is not None and prev[3] and prev[0] >= value:
                return
            self._peak_buffer[key] = (value, None, "corporate_action", True)

    def _load_position_peaks(
            self, db: Session
    ) -> Dict[Tuple[int, str], Tuple[Decimal, Optional[datetime], Optional[str],
                                     Optional[Decimal], Optional[datetime]]]:
        """读本会话的 live_position_peaks。

        返回 ``{(组合, 代码): (峰值, 抬峰 bar 时间, 来源, 基准价, 基准时刻)}``。
        基准价/基准时刻是「入场价 + 入场时刻」（``peak_base_price`` /
        ``peak_base_at``），只在缺失时由补种按持仓成本/买入时刻回填。
        """
        try:
            rows = (
                db.query(LivePositionPeak)
                .filter(LivePositionPeak.live_session_id == self.session_id)
                .all()
            )
        except Exception:  # noqa: BLE001 — 表缺失（未迁移）/查询失败：退基准价补种
            logger.warning("[peak-table] 读取峰值表失败（session %s），走基准价补种",
                           self.session_id, exc_info=True)
            return {}
        out: Dict[Tuple[int, str],
                  Tuple[Decimal, Optional[datetime], Optional[str],
                        Optional[Decimal], Optional[datetime]]] = {}
        for row in rows:
            try:
                price = Decimal(str(row.highest_price))
            except Exception:  # noqa: BLE001
                continue
            if price <= 0:
                continue
            out[(int(row.portfolio_strategy_id), str(row.stock_code))] = (
                price, row.peak_bar_time, row.peak_source,
                getattr(row, "peak_base_price", None),
                getattr(row, "peak_base_at", None))
        return out

    def _cleanup_stale_position_peaks(self, db: Session) -> None:
        """清理超过 30 个交易日**未写入**的峰值行（recover 时一次），记 INFO。

        阈值按 ``updated_at`` 计，语义是「最后一次写入」而非「最后一次创新高」：
        补种期对仍持有的票会做一次等值 UPSERT（只刷新 updated_at 的心跳），
        因此长期不创新高但仍在持有的行不会被误删；只有连补种都没再写过（即该
        会话很久没有该票、或该票已清仓）的行才会到期。
        口径按**交易日**（内置休市表）而非自然日：长假后 30 个交易日仍在持有区间
        内的行不会被误删。行被清理后，下次补种会按策略周期重算，不影响正确性。
        """
        cutoff_day = now_shanghai().date()
        for _ in range(self._PEAK_TABLE_STALE_DAYS):
            cutoff_day = self._prev_trading_day(cutoff_day)
        cutoff = datetime.combine(cutoff_day, datetime.min.time())
        try:
            rows = (
                db.query(LivePositionPeak)
                .filter(
                    LivePositionPeak.live_session_id == self.session_id,
                    LivePositionPeak.updated_at < cutoff,
                )
                .all()
            )
            for row in rows:
                db.delete(row)
        except Exception:  # noqa: BLE001 — 清理失败不阻断起账
            logger.warning("[peak-table] 清理超期峰值行失败（session %s）",
                           self.session_id, exc_info=True)
            return
        if rows:
            logger.info(
                "[peak-table] 清理 %d 条超过 %d 个交易日未更新的峰值行"
                "（session %s，截止 %s）",
                len(rows), self._PEAK_TABLE_STALE_DAYS, self.session_id,
                cutoff_day.isoformat(),
            )

    def _alive_position_keys(self) -> Set[Tuple[int, str]]:
        """当前仍持有的 (组合, 代码) 集合（数量 > 0），清仓删行的判据。"""
        alive: Set[Tuple[int, str]] = set()
        for port in self.ctx.portfolios:
            for ctx in (getattr(port, "strategies", None) or []):
                for code, pos in (getattr(ctx, "positions", None) or {}).items():
                    if pos is not None and int(getattr(pos, "quantity", 0) or 0) > 0:
                        alive.add((int(port.portfolio_id), str(code)))
        return alive

    def _flush_position_peaks(self, db: Optional[Session] = None,
                              allow_delete: bool = False) -> bool:
        """把缓冲的抬峰 UPSERT 进 live_position_peaks（清仓删行需显式开启）。

        UPSERT 只在「新值 ≥ 当前值」时写：值更高就抬高，**等值也刷新 updated_at**
        （时间戳心跳），绝不写低。峰值列的 ``peak_bar_time`` 只在真正抬高时更新。

        清仓删行由 ``allow_delete`` 显式控制（默认 False）：
        - False = **只 UPSERT，绝不删行**——补种阶段持仓集合还不完整（继承仓/外部
          仓尚未导入），此时按 ``_alive_position_keys`` 删行会把它们的峰值行误判成
          「已清仓」而删掉（002745 峰值回退的根因）；
        - True = 追加「DB 有、当前无任何策略持有」的删行收敛——只能在**确定当前
          完整持仓集合**的时机使用（bar 收尾 / 快照采集 / 成交回填）。

        ``db=None`` 时自开短事务并提交；传入会话时只执行不提交（由调用方提交），
        且吞掉异常（观测性链路不得打断交易主链路）。返回是否有写入。
        """
        own = db is None
        with self._peak_lock:
            has_work = bool(self._peak_buffer) or (allow_delete and bool(self._peak_rows))
        if own and not has_work:
            return False
        if own:
            db = self._db_session_factory()
        changed = False
        try:
            now = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC（§created_at 同口径）
            with self._peak_lock:
                pending = list(self._peak_buffer.items())
                self._peak_buffer.clear()
            for (pid, code), (price, bar_time, source, force) in pending:
                stmt = sqlite_insert(LivePositionPeak).values(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=pid,
                    stock_code=code,
                    highest_price=price,
                    peak_bar_time=bar_time,
                    peak_source=source,
                    updated_at=now,
                )
                if force:
                    # 除息下调（2026-11-25）：必须覆盖库里更高的旧峰值，
                    # 只改 highest_price（peak_bar_time/source 保持原值）。
                    stmt = stmt.on_conflict_do_update(
                        index_elements=[
                            "live_session_id", "portfolio_strategy_id",
                            "stock_code"],
                        set_={
                            "highest_price": stmt.excluded.highest_price,
                            "updated_at": stmt.excluded.updated_at,
                        },
                    )
                    db.execute(stmt)
                    with self._peak_lock:
                        self._peak_rows.add((pid, code))
                    changed = True
                    continue
                # 等值（excluded == 当前）也命中 WHERE：只刷新 updated_at 心跳，
                # 峰值与 peak_bar_time 用 CASE 保持原值 → 绝不写低、也不清空来源时间。
                raised = LivePositionPeak.highest_price < stmt.excluded.highest_price
                stmt = stmt.on_conflict_do_update(
                    index_elements=[
                        "live_session_id", "portfolio_strategy_id", "stock_code"],
                    set_={
                        "highest_price": case(
                            (raised, stmt.excluded.highest_price),
                            else_=LivePositionPeak.highest_price),
                        "peak_bar_time": case(
                            (raised, stmt.excluded.peak_bar_time),
                            else_=LivePositionPeak.peak_bar_time),
                        "peak_source": case(
                            (raised, stmt.excluded.peak_source),
                            else_=LivePositionPeak.peak_source),
                        "updated_at": stmt.excluded.updated_at,
                    },
                    where=(
                        LivePositionPeak.highest_price <= stmt.excluded.highest_price),
                )
                db.execute(stmt)
                with self._peak_lock:
                    self._peak_rows.add((pid, code))
                changed = True
            if not allow_delete:
                # 补种期：只 UPSERT，绝不清仓删行（持仓集合可能不完整）
                if own:
                    db.commit()
                return changed
            # 清仓删行：DB 里存在、但当前没有任何策略持有的 (组合, 代码) 一律删
            alive = self._alive_position_keys()
            rows = (
                db.query(
                    LivePositionPeak.portfolio_strategy_id,
                    LivePositionPeak.stock_code,
                )
                .filter(LivePositionPeak.live_session_id == self.session_id)
                .all()
            )
            for pid, code in rows:
                key = (int(pid), str(code))
                if key in alive:
                    continue
                (
                    db.query(LivePositionPeak)
                    .filter(
                        LivePositionPeak.live_session_id == self.session_id,
                        LivePositionPeak.portfolio_strategy_id == key[0],
                        LivePositionPeak.stock_code == key[1],
                    )
                    .delete(synchronize_session=False)
                )
                with self._peak_lock:
                    self._peak_rows.discard(key)
                changed = True
            if own:
                db.commit()
        except Exception:  # noqa: BLE001 — 落库失败只告警，不影响风控/下单
            if own:
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
            logger.warning("[peak-table] 峰值落库失败（session %s）",
                           self.session_id, exc_info=True)
            return False
        finally:
            if own:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass
        return changed

    def _seed_position_peaks(self, db: Session,
                             ports_by_id: Dict[int, Portfolio],
                             first_buy_at: Dict[tuple, datetime],
                             skip_keys: Optional[Set[tuple]] = None,
                             ) -> Set[tuple]:
        """recover 峰值补种（2026-11-25 收敛）：表值 → 基准价。

        峰值只认两个权威来源：
        ① ``live_position_peaks`` 表值——引擎自己逐 bar 抬峰落库，重启直接复用；
        ② 基准价 ``peak_base_price``（缺失则用 ``avg_cost`` 即入场价/成本），
           等价于回测「建仓当日峰值 = 建仓价」。
        历史上「用策略周期 bar / 日线 close / 快照 highest_price 历史 MAX 回补」
        的来源已删除：它们把继承仓/存量仓的峰值抬到入场前的高点，与回测不同源，
        移动止损会提前触发（301383.SZ 即此类）。补种只用于重启不丢，不补历史。

        基准价与基准时刻（入场价 + 入场时刻）在缺失时回填表列
        ``peak_base_price`` / ``peak_base_at``，供下次重启复用与审计。
        各候选取 max 后 update_high（只升不降）。返回本轮处理过的键集合。
        """
        skip_keys = skip_keys or set()
        done: Set[tuple] = set()
        targets: List[tuple] = []
        for pid, port in ports_by_id.items():
            for ctx in (getattr(port, "strategies", None) or []):
                for code, pos in (getattr(ctx, "positions", None) or {}).items():
                    if pos is None or int(getattr(pos, "quantity", 0) or 0) <= 0:
                        continue
                    targets.append((pid, ctx, code, pos))
        if not targets:
            return done
        # 表值 + 基准价（一次查全量；同时登记 _peak_rows 供清仓清扫）
        table_peaks = self._load_position_peaks(db)
        with self._peak_lock:
            self._peak_rows = set(table_peaks.keys())
        base_writes: List[tuple] = []
        for pid, ctx, code, pos in targets:
            if (pid, code) in skip_keys:
                # 上一轮已补种（live_trades 重放路径）：不重复写表
                done.add((pid, code))
                continue
            done.add((pid, code))
            cur = getattr(pos, "highest_price", None) or Decimal("0")
            row = table_peaks.get((pid, code))
            table_val = row[0] if row is not None else None
            base_price = row[3] if row is not None else None
            base_at = row[4] if row is not None else None
            need_base_write = False
            if base_price is None or base_price <= 0:
                base_price = Decimal(str(getattr(pos, "avg_cost", 0) or 0))
                need_base_write = True
            if base_price <= 0:
                base_price = cur
            if base_at is None:
                base_at = (first_buy_at.get((pid, code))
                           or getattr(pos, "buy_time", None))
                need_base_write = True
            final, source = cur, "baseline"
            if table_val is not None:
                final, source = max(cur, table_val), (row[2] or "table")
            elif base_price > final:
                final = base_price
            if final > cur:
                pos.update_high(final)
            # 落库（只升不降；下一轮重启即可直接读表、不再重算）
            self._note_peak_raised(
                pid, code, final, row[1] if row is not None else None, source)
            if need_base_write:
                base_writes.append((pid, code, base_price, base_at))
            logger.info(
                "[peak-seed:%s] %s 表值=%s 基准价=%s 现值=%s 最终=%s "
                "（session %s, 组合 %s, 策略 %s）",
                source, code, table_val, base_price, cur, final,
                self.session_id, pid, ctx.strategy_id,
            )
        # 补种结果统一落库（不提交，recover 末尾由服务层提交）。
        # 补种期持仓集合不完整（继承仓/外部仓尚未导入）→ 只 UPSERT，禁止清仓删行。
        self._flush_position_peaks(db)
        # 基准价/基准时刻回填（仅在缺失时写，避免每次重启把基准挪到新成本）
        for pid, code, base_price, base_at in base_writes:
            try:
                (
                    db.query(LivePositionPeak)
                    .filter(
                        LivePositionPeak.live_session_id == self.session_id,
                        LivePositionPeak.portfolio_strategy_id == pid,
                        LivePositionPeak.stock_code == code,
                    )
                    .update(
                        {
                            "peak_base_price": base_price,
                            "peak_base_at": base_at,
                        },
                        synchronize_session=False,
                    )
                )
            except Exception:  # noqa: BLE001 — 基准列未迁移：不影响峰值本身
                logger.warning("[peak-table] 回填峰值基准列失败（session %s）",
                               self.session_id, exc_info=True)
                break
        return done

    # ---------------- 持仓恢复 ----------------
    @staticmethod
    def _seam_anchor_payload(raw) -> Tuple[list, Optional[int]]:
        """解析接缝存量仓 JSON → ``(positions, flow_cursor)``。

        兼容两代格式：v3 为 ``{"positions": [...], "seam_bar_time", "flow_cursor"}``；
        旧格式为纯 list（无流水水位 → flow_cursor=None，调用方按接缝日保守过滤）。
        解析失败一律当空（不影响起账）。
        """
        if not raw:
            return [], None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return [], None
        if isinstance(data, dict):
            cursor = data.get("flow_cursor")
            try:
                cursor = int(cursor) if cursor is not None else None
            except (TypeError, ValueError):
                cursor = None
            return list(data.get("positions") or []), cursor
        if isinstance(data, list):
            return data, None
        return [], None

    def _load_seam_anchors(
            self, db: Session, ports_by_id: Dict[int, Portfolio]) -> Dict[int, dict]:
        """读取各组合的接缝锚点：首次起账落库的虚拟现金 / 存量仓 / 重放水位。

        P0（2026-11-18）：重启只允许「锚点 + 之后新增成交/流水」重放。旧实现每次
        重启都拿当日真实总资产重新截断起账基准、并按当日现价重新扣一遍继承仓，
        账户市值随盘中价格波动 → 同一会话每次重启虚拟现金都会变一个数（实测柜台
        可用恒 10,414.71，虚拟现金 7,464.19 → 7,134.19 → 8,183.19 → 6,942.19）。

        锚点可信判定（防「已计入锚点」的成交/流水再算一次）：
        - ``seam_trade_cursor > 0`` → 按该水位右开重放（精确，capture_seam 落在
          recover 之后，锚点已含水位内全部成交）；
        - ``seam_trade_cursor`` 为 NULL/0 → 仅当「接缝日及之前没有任何成交」时可用
          （此时锚点必然未含任何成交）；否则整组跳过并告警，退回旧的全量重放路径。
        取不到表/解析失败 → 返回空（不阻断启动）。
        """
        result: Dict[int, dict] = {}
        try:
            links = (
                db.query(LiveSessionPortfolio)
                .filter(LiveSessionPortfolio.session_id == self.session_id)
                .all()
            )
        except Exception:  # noqa: BLE001 — 迁移未执行/读失败：退回旧全量重放
            db.rollback()
            logger.warning(
                "recover: live_session_portfolios 读取失败 → 接缝锚点不可用，"
                "本次按全量重放起账 (session %s)", self.session_id, exc_info=True)
            return result
        for link in links:
            pid = link.portfolio_strategy_id
            if pid not in ports_by_id:
                continue
            if link.seam_date is None or link.seam_cash is None:
                continue
            positions, flow_cursor = self._seam_anchor_payload(link.seam_positions_json)
            try:
                cursor = int(getattr(link, "seam_trade_cursor", None) or 0)
            except (TypeError, ValueError):
                cursor = 0
            if cursor <= 0:
                seam_start = datetime.combine(
                    link.seam_date, datetime.min.time()) + timedelta(days=1)
                prior = (
                    db.query(LiveTrade.id)
                    .filter(
                        LiveTrade.live_session_id == self.session_id,
                        LiveTrade.portfolio_strategy_id == pid,
                        LiveTrade.trade_time < seam_start,
                    )
                    .first()
                )
                if prior is not None:
                    logger.warning(
                        "recover: 组合 %s 接缝无成交水位（旧接缝）且接缝日及之前已有"
                        "成交，锚点不可信 → 退回全量重放 (session %s)",
                        pid, self.session_id)
                    logger.warning(
                        "[seam] portfolio=%s legacy_anchor_skipped (session %s)",
                        pid, self.session_id)
                    continue
            try:
                cash = Decimal(str(link.seam_cash))
            except (TypeError, ValueError):
                continue
            result[pid] = {
                "cash": cash,
                "positions": positions,
                "trade_cursor": cursor,
                "flow_cursor": flow_cursor,
                "seam_date": link.seam_date,
            }
        return result

    def _restore_seam_positions(self, port: Portfolio, items: list) -> Set[str]:
        """把接缝存量仓灌回组合（字段与 capture_seam 落库一一对应）。

        返回实际灌回的代码集合——recover 末尾的继承仓导入据此跳过这些代码，
        防「锚点已按起账价扣过一次，重启又按当日现价再扣一次」。
        """
        by_strategy = {ctx.strategy_id: ctx for ctx in port.strategies}
        default_ctx = port.strategies[0] if port.strategies else None
        restored: Set[str] = set()
        for item in items or []:
            if not isinstance(item, dict):
                continue
            code = item.get("stock_code")
            if not code:
                continue
            try:
                qty = int(item.get("quantity") or 0)
            except (TypeError, ValueError):
                continue
            if qty <= 0:
                continue
            sid = item.get("strategy_id")
            try:
                ctx = by_strategy.get(int(sid)) if sid is not None else default_ctx
            except (TypeError, ValueError):
                ctx = default_ctx
            if ctx is None:
                ctx = default_ctx
            if ctx is None:
                continue
            try:
                cost = Decimal(str(item.get("avg_cost") or 0))
            except (TypeError, ValueError):
                cost = Decimal("0")
            try:
                hp = Decimal(str(item.get("highest_price") or 0))
            except (TypeError, ValueError):
                hp = Decimal("0")
            pos = Position(code, lot_size=self._engine._lot(code))
            pos.quantity = qty
            pos.avg_cost = cost
            pos.highest_price = hp if hp > 0 else cost
            buy_date = item.get("buy_date")
            if buy_date:
                try:
                    bd = date.fromisoformat(str(buy_date)[:10])
                except ValueError:
                    bd = None
                if bd is not None:
                    pos.buy_time = datetime.combine(bd, datetime.min.time())
                    # 时间止损口径（2026-12-24）：接缝里的 buy_date 是库里唯一
                    # 可信的建仓日，回填首次建仓日；此后 mirror_bridge 不会改写。
                    pos.first_buy_date = bd
                    # T+1：「接缝日及之前买入」在重启当日即可卖（_lots 按买入日）
                    pos._lots = {bd: qty}
            ctx.positions[code] = pos
            restored.add(code)
        return restored

    @staticmethod
    def _flow_included_in_anchor(flow, anchor: Optional[dict]) -> bool:
        """该笔外部现金流是否已含在接缝现金里（含则重启不得再加减一次）。"""
        if anchor is None:
            return False
        cursor = anchor.get("flow_cursor")
        fid = getattr(flow, "id", None)
        if cursor is not None:
            return fid is not None and fid <= cursor
        # 旧接缝无流水水位：按 flow_date > seam_date 保守过滤（与增量侧重放同口径）
        fdate = getattr(flow, "flow_date", None)
        seam_date = anchor.get("seam_date")
        return (fdate is not None and seam_date is not None and fdate <= seam_date)

    def _replay_external_cash(self, port: Portfolio, trade_row) -> None:
        """重启重放：把「接缝水位之后」的外部成交现金影响补回虚拟账本（只动现金）。

        与运行期 ``OrderStateMachine.apply_external_cash`` 同口径（买扣成交额+佣金+
        印花税，卖加成交额−费用），**绝不改虚拟持仓**（数量/成本由桥快照镜面覆盖）。
        水位（id <= trade_cursor）之前的成交已含在接缝现金里，不重复入账。
        """
        try:
            amount = Decimal(str(trade_row.amount or 0))
            if amount <= 0:
                return
            trade = TradeEvent(
                strategy_id=trade_row.strategy_id,
                portfolio_id=trade_row.portfolio_strategy_id,
                stock_code=trade_row.stock_code,
                trade_type=TradeType((trade_row.trade_type or "").upper()),
                price=Decimal(str(trade_row.price or 0)),
                quantity=int(trade_row.quantity or 0),
                amount=amount,
                commission=Decimal(str(trade_row.commission or 0)),
                stamp_duty=Decimal(str(trade_row.stamp_duty or 0)),
                trade_time=trade_row.trade_time,
                signal_type=None,
            )
            port.account.apply_trade(trade)
            logger.info(
                "recover: external trade cash replayed %s %s qty=%s amount=%s → "
                "组合现金 %s (portfolio %s, session %s)",
                trade.trade_type.value, trade_row.stock_code, trade.quantity,
                fmt_money(amount), fmt_money(port.account.cash),
                port.portfolio_id, self.session_id)
        except Exception:  # noqa: BLE001 — 重放失败只告警，不阻断其余成交恢复
            logger.exception(
                "recover: replay external trade cash failed %s (portfolio %s, "
                "session %s)", getattr(trade_row, "stock_code", "?"),
                getattr(trade_row, "portfolio_strategy_id", "?"), self.session_id)

    def recover(self, db: Session) -> None:
        """Core 重启后从 live_trades 重放，重建各组合虚拟持仓/虚拟现金。

        按 trade_time 顺序重放本 session 全部 live_trades：BUY 累加持仓+扣现金，
        SELL 减持仓+加现金。signal_type 从关联 LiveOrder 取（LiveTrade 无此列），
        用于 Position.apply_trade 区分 ADD（影响 add_count）。虚拟现金以成本计（§93）。

        P0（2026-11-18）起账锚点：有接缝（live_session_portfolios.seam_*，首次起账
        时 capture_seam 落库）时，现金/存量仓直接从锚点恢复，只重放水位之后的新增
        成交/流水——重启 = 只重读账本，绝不因当日总资产/当日现价变化而改数。
        """
        ports_by_id = {p.portfolio_id: p for p in self.portfolios}
        # B（2026-12-25，默认关）：恢复「待平仓」风控卖单状态（跨重启不丢止损）。
        # 关闭时 Portfolio 侧直接返回 0，且不会写任何标记行。
        self._restore_pending_risk_closes(db, ports_by_id)
        # 接缝锚点（见 _load_seam_anchors）：无锚点/锚点不可信时为 {}，走旧全量重放。
        anchors = self._load_seam_anchors(db, ports_by_id)
        anchored_codes: Set[str] = set()
        for pid, anchor in anchors.items():
            port = ports_by_id.get(pid)
            if port is None:
                continue
            port.account.cash = anchor["cash"]
            restored = self._restore_seam_positions(port, anchor["positions"])
            anchored_codes |= restored
            logger.info(
                "recover: 组合 %s 从接缝锚点起账（现金 %s，存量仓 %d 笔，成交水位 %s，"
                "session %s）",
                pid, fmt_money(anchor["cash"]), len(restored),
                anchor["trade_cursor"], self.session_id)
        trades = (
            db.query(LiveTrade)
            .filter(LiveTrade.live_session_id == self.session_id)
            .order_by(LiveTrade.trade_time, LiveTrade.id)
            .all()
        )
        # 预取关联 LiveOrder 的 signal_type（LiveTrade 无 signal_type 列）
        order_ids = {t.live_order_id for t in trades if t.live_order_id is not None}
        sig_type_by_order: Dict[int, Optional[str]] = {}
        order_type_by_order: Dict[int, str] = {}
        if order_ids:
            for lo in db.query(LiveOrder).filter(LiveOrder.id.in_(order_ids)).all():
                sig_type_by_order[lo.id] = lo.signal_type
                order_type_by_order[lo.id] = lo.order_type or ""
        applied_by_order: Dict[int, tuple] = {}
        # 峰值补种锚点：每个 (组合, 代码) 最早一笔买入的成交时间（顺路取 min，零额外查询）
        first_buy_at: Dict[tuple, datetime] = {}
        for tr in trades:
            port = ports_by_id.get(tr.portfolio_strategy_id)
            if port is None:
                continue
            if (tr.trade_type or "").lower() == "buy":
                bkey = (tr.portfolio_strategy_id, tr.stock_code)
                prev_buy = first_buy_at.get(bkey)
                if (prev_buy is None
                        or (tr.trade_time is not None and tr.trade_time < prev_buy)):
                    first_buy_at[bkey] = tr.trade_time
            # 补记单（对账发现的陌生/人工成交，order_type=external）：**持仓**只留痕、
            # 不记账（会话运行期 record_external_deals 就刻意不动持仓，数量/成本由桥
            # 快照镜面覆盖）——否则外部卖出会被 Position.sell 截断为 0 持仓却照加卖出
            # 所得（虚拟现金虚增）。
            # 但**现金**必须回写（2026-12-23 问题 E）：不回写会让账面比柜台系统性虚高
            # 6.7 万~20 万（买入没扣、卖出没入）。口径与运行期同源：已含在接缝现金里
            # 的（id <= trade_cursor）不再重放，水位之后的才补一次；同时记「已入账量」
            # 供 seed 回填（本会话后到的分笔只补增量，绝不重复入账）。
            if order_type_by_order.get(tr.live_order_id) == "external":
                if tr.live_order_id is not None:
                    oq, oa, oc = applied_by_order.get(
                        tr.live_order_id, (0, Decimal("0"), Decimal("0")))
                    applied_by_order[tr.live_order_id] = (
                        oq + int(tr.quantity or 0),
                        oa + Decimal(str(tr.amount or 0)),
                        oc + Decimal(str(tr.commission or 0)),
                    )
                anchor = anchors.get(tr.portfolio_strategy_id)
                if not (anchor is not None and tr.id is not None
                        and tr.id <= anchor["trade_cursor"]):
                    self._replay_external_cash(port, tr)
                continue
            ctx = port.find_strategy(tr.strategy_id)
            if ctx is None:
                continue
            sig_type_str = sig_type_by_order.get(tr.live_order_id)
            trade = TradeEvent(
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
                signal_type=SignalType(sig_type_str) if sig_type_str else None,
            )
            anchor = anchors.get(tr.portfolio_strategy_id)
            if (anchor is not None and tr.id is not None
                    and tr.id <= anchor["trade_cursor"]):
                # 该笔已含在接缝现金/存量仓里：只补冷静期，不重复计账（P0-1 口径）
                port.note_trade(trade)
                continue
            pos = ctx.positions.get(tr.stock_code)
            if pos is None:
                pos = Position(tr.stock_code)
                ctx.positions[tr.stock_code] = pos
            # 先持仓、后现金：持仓返回**实际扣减量**，现金按该量缩放后的成交额入账
            # （P0-1）。继承仓只有 SELL 没有 BUY 时虚拟持仓为 0 → 不入现金，
            # 保证「重启重放不改变虚拟现金」；人工减仓 + 在途卖单成交也只补一次。
            applied = pos.apply_trade(trade)
            if applied != trade.quantity:
                logger.warning(
                    "recover: SELL %s 成交 %s 超出虚拟持仓，按实际 %s 入账（P0-1，"
                    "portfolio %s, strategy %s, order %s）",
                    tr.stock_code, trade.quantity, applied,
                    tr.portfolio_strategy_id, tr.strategy_id, tr.live_order_id,
                )
                trade = trade.scaled_to(applied)
            if applied > 0:
                port.account.apply_trade(trade)
                # 风控冷静期恢复（与回测/回填共用 Portfolio.note_trade）：重启重放
                # 时从 live_trades 重建冷静期起点，避免重启即「冷却失效」。
                port.note_trade(trade)
            # 同步「已记账量」到委托状态机（重放后迟到成交/重复回填只补增量）
            if tr.live_order_id is not None:
                oq, oa, oc = applied_by_order.get(
                    tr.live_order_id, (0, Decimal("0"), Decimal("0")))
                applied_by_order[tr.live_order_id] = (
                    oq + int(tr.quantity or 0),
                    oa + Decimal(str(tr.amount or 0)),
                    oc + Decimal(str(tr.commission or 0)),
                )
        self._order_machine.seed_applied(applied_by_order)
        # 切片5 I4：挂回未完结 LiveOrder（submitted/partial）供主循环 _poll_deals 回填。
        # 跨重启场景：passorder 已发券商、Core 崩在落库前 → DB 无 live_trades 但有
        # submitted 记录，挂回后 _poll_deals 按 OrderRef 匹配真实成交补记（G2/G6）。
        pending = (
            db.query(LiveOrder)
            .filter(
                LiveOrder.live_session_id == self.session_id,
                LiveOrder.status.in_(["submitted", "partial"]),
            )
            .all()
        )
        # 在途集合只存「已加载的 detached 对象」：recover 后续还会 commit
        # （breaker.restore_counts / deferred 收尾等），不先摘出会 expired+detached。
        detach_loaded(db, *pending)
        self._pending_orders = {lo.id: lo for lo in pending}
        # A-4（C-2）：重启恢复单的 ref 并入 dispatcher 的 _known_refs（A-5 防重放基线），
        # 并按 created_at（UTC naive）换算上海时间补记 _submit_times——通达信委托表
        # 无时间列，重启后不补记则 legacy 窗口匹配（_ORDER_INSERT_TOLERANCE）不可用，
        # 挂回单的成交回填/认领会全部哑火。
        submit_times = getattr(self._dispatcher, "_submit_times", None)
        known_refs = getattr(self._dispatcher, "_known_refs", None)
        claimed_refs = getattr(self._dispatcher, "_claimed_refs", None)
        for lo in pending:
            ref = lo.order_ref
            if not ref:
                continue
            if known_refs is not None:
                known_refs.add(ref)
            # 批次 A 评审：挂回单的 ref 已绑定 DB 单（语义即已认领），必须同时进
            # _claimed_refs——否则重启后 _claimed_refs 为空，新单 fallback
            # 「形状匹配且未 claimed」可能绑到已恢复单的 ref，deals 按 ref 双份回填。
            if claimed_refs is not None:
                claimed_refs.add(ref)
            if submit_times is not None and ref not in submit_times:
                if lo.created_at is not None:
                    sh = lo.created_at + timedelta(hours=8)  # UTC naive → 上海 naive
                else:
                    sh = now_shanghai()
                submit_times[ref] = (sh.strftime("%Y%m%d"), sh.strftime("%H%M%S"))
        if pending:
            logger.info(
                "recover: %d pending live orders to backfill (session %s)",
                len(pending), self.session_id,
            )
        # ③ 外部现金流台账重放：虚拟现金随台账增减（入金加、出金减），同时记录
        # 累计净流入。放在成交重放之后（现金基数 = 起账资金 + 成交流水）、风控态
        # 还原之前（peak/prev_close 是剔除净流入后的口径，需先有净流入）。
        flows = []
        try:
            flows = (
                db.query(LiveCashFlow)
                .filter(LiveCashFlow.live_session_id == self.session_id)
                .all()
            )
        except Exception:  # noqa: BLE001 — 迁移未执行时无该表：降级为无台账，不阻断起账
            db.rollback()
            logger.warning(
                "recover: live_cash_flows 读取失败（是否未执行迁移？）→ 本次按无外部"
                "现金流重放 (session %s)", self.session_id, exc_info=True)
        net_by_portfolio: Dict[int, Decimal] = {}
        replay_by_portfolio: Dict[int, Decimal] = {}
        for flow in flows:
            try:
                amt = Decimal(str(flow.amount or 0))
            except (TypeError, ValueError):
                continue
            pid = flow.portfolio_strategy_id
            # 累计净流入按**全量**台账（净值/收益率/回撤要剔除全部历史流入）
            net_by_portfolio[pid] = net_by_portfolio.get(pid, Decimal("0")) + amt
            # 现金重放只补接缝水位之后的流水（水位内已含在接缝现金里，防重复加减）
            if self._flow_included_in_anchor(flow, anchors.get(pid)):
                continue
            replay_by_portfolio[pid] = (
                replay_by_portfolio.get(pid, Decimal("0")) + amt)
        for pid, net in net_by_portfolio.items():
            port = ports_by_id.get(pid)
            if port is None:
                continue
            replay = replay_by_portfolio.get(pid, Decimal("0"))
            if replay != 0:
                port.account.cash += replay
            port.external_net_inflow = net
            if replay != 0:
                logger.info(
                    "recover: 组合 %s 外部现金流累计净流入 %s（本次重放 %s）→ 虚拟现金 %s "
                    "(session %s)",
                    pid, fmt_money(net), fmt_money(replay),
                    fmt_money(port.account.cash), self.session_id)
        # 公司行为分红重放（J1，2026-11-18）：现金分红不是成交、不在 live_trades
        # 里，不重放则重启后虚拟现金少一整笔分红。接缝现金捕获时已含接缝日及之前
        # 的分红 → 只重放 seam_date 之后的行（无锚点则全量重放，与旧行为一致）。
        try:
            ca_rows = (
                db.query(LiveCorporateAction)
                .filter(LiveCorporateAction.live_session_id == self.session_id)
                .order_by(LiveCorporateAction.applied_date, LiveCorporateAction.id)
                .all()
            )
        except Exception:  # noqa: BLE001 — 迁移未执行时无该表：跳过分红重放
            db.rollback()
            ca_rows = []
            logger.warning(
                "recover: live_corporate_actions 读取失败（是否未执行迁移？）→ "
                "本次跳过分红重放 (session %s)", self.session_id, exc_info=True)
        ca_by_pid: Dict[int, Decimal] = {}
        for row in ca_rows:
            try:
                amt = Decimal(str(row.amount or 0))
            except (TypeError, ValueError):
                continue
            if amt == 0:
                continue
            anchor = anchors.get(row.portfolio_strategy_id)
            if anchor is not None and row.applied_date is not None:
                seam = anchor.get("seam_date")
                if seam is not None and row.applied_date <= seam:
                    continue
            pid = row.portfolio_strategy_id
            ca_by_pid[pid] = ca_by_pid.get(pid, Decimal("0")) + amt
        for pid, amt in ca_by_pid.items():
            port = ports_by_id.get(pid)
            if port is None:
                continue
            port.account.cash += amt
            logger.info(
                "recover: 组合 %s 公司行为分红重放 %s → 虚拟现金 %s (session %s)",
                pid, fmt_money(amt), fmt_money(port.account.cash), self.session_id)
        # P1-8：起账估值种子——从最近一次账户快照的 current_price 回填各组合的
        # 「最后已知价」（跨日持久）。否则重启后到首根 bar 之前，没有 bar 的停牌仓
        # 只能退回成本；成本未知（avg_cost=0）时会被按 0 估值 → 假回撤/假日亏。
        try:
            last_snap = (
                db.query(LiveAccountSnapshot)
                .filter(LiveAccountSnapshot.live_session_id == self.session_id)
                .order_by(LiveAccountSnapshot.id.desc())
                .first()
            )
            seeded: Dict[str, Decimal] = {}
            if last_snap is not None:
                for row in last_snap.positions:
                    try:
                        px = Decimal(str(row.current_price or 0))
                    except (TypeError, ValueError):
                        px = Decimal("0")
                    if px <= 0:
                        try:
                            qty = Decimal(str(row.quantity or 0))
                            if qty > 0:
                                px = Decimal(str(row.market_value or 0)) / qty
                        except (TypeError, ValueError):
                            px = Decimal("0")
                    if px > 0:
                        seeded[row.stock_code] = px
            for port in ports_by_id.values():
                for code, px in seeded.items():
                    port._price_snapshot.setdefault(code, px)
            if seeded:
                logger.info(
                    "recover: 估值价种子 %d 只（来自最近账户快照，session %s）",
                    len(seeded), self.session_id)
        except Exception:  # noqa: BLE001 — 种子失败不影响起账（退回成本/前收兜底）
            db.rollback()
            logger.warning(
                "recover: 从账户快照回填估值价失败（session %s）→ 估值走成本/前收兜底",
                self.session_id, exc_info=True)
        # D4：读回熔断计数（重启不丢累计次数，达 3 次转手动恢复）归 BreakerService
        # （0010 步骤 4）；预置 counts_written 避免首 bar 重复落库。
        self._breaker.restore_counts(db, ports_by_id)
        # 峰值补种（阶段二 A/B）：live_position_peaks 表值优先（有则不调 TQ）→ 该策略
        # 自身周期 close → 日线 → 快照 MAX → 成本，只升不降。必须在 deferred 队列重建
        # 之前（峰值只影响后续风控判定，不碰任何订单数据）。
        # 本轮只补 live_trades 重放出的持仓；继承仓（无成交记录）在下方导入后再补一次。
        seeded_keys = self._seed_position_peaks(db, ports_by_id, first_buy_at)
        # 峰值表清理：超过 30 个交易日未更新的行（已清仓但删行漏掉的残留）记 INFO。
        self._cleanup_stale_position_peaks(db)
        # 补种/清理结果立即提交：后续账户总览取不到时走不到末尾的 commit 分支，
        # 不提交就会导致「本次算了峰值、下次重启又重算」。峰值只影响风控判定，
        # 提前提交不影响其余恢复步骤的幂等性。
        try:
            db.commit()
        except Exception:  # noqa: BLE001 — 提交失败不阻断起账（下次重启重算）
            logger.warning("recover: commit peak seed failed (session %s)",
                           self.session_id, exc_info=True)
        # M1：待批队列只做提示，不自动重放（停止已把未批单置 dropped；残留 pending
        # 多为异常停机留下的行，批准动作需要运行中实例与「当下」行情，交人工处理）。
        # submitting（2026-11-28 并发认领引入的中间态）：批准进行中进程崩溃的残留行
        # ——既非 pending（不可再批准）也无 live_order，卡死即死行；recover 统一收敛
        # 为 rejected 留审计（人工可重发信号/手工补单）。
        try:
            submitting = (db.query(LiveApprovalQueue)
                          .filter(LiveApprovalQueue.live_session_id == self.session_id,
                                  LiveApprovalQueue.status == "submitting").all())
            for _row in submitting:
                _row.status = "rejected"
                _row.reason = "批准中断（进程重启），审批行收敛为 rejected"
                _row.decided_at = now_shanghai()
            if submitting:
                db.commit()
                logger.warning(
                    "recover: %d 条 submitting 审批单（批准中断残留）已收敛 rejected "
                    "(session %s)", len(submitting), self.session_id)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.warning("recover: submitting 审批单收敛失败 (session %s)",
                           self.session_id, exc_info=True)
        try:
            pending_approvals = self._count_pending_approvals()
            if pending_approvals:
                logger.warning(
                    "recover: %d 条审批单仍为 pending（异常停机会残留），列表可见、"
                    "可批准/拒绝，超时后自动失效 (session %s)",
                    pending_approvals, self.session_id)
        except Exception:  # noqa: BLE001
            logger.warning("recover: 待批审批计数失败 (session %s)",
                           self.session_id, exc_info=True)
        # P2 持久化恢复：deferred 日线单重建内存队列，**DB 行保留**（2026-11-09
        # 起不再「转移删除」）——行 id 挂 order._deferred_row_id，放行提交成功时
        # 删旧行建 submitted 新行。这样 recover 之后到放行之前的任何时刻崩溃/
        # 停会话，都能再次从 DB 重建，不再有「内存有、库里无」的丢失窗口。
        # 重建失败的单记日志跳过（防坏行阻断其余恢复，行保留待人工处理）。
        # order_by(id)：重建顺序 = 信号落库顺序（同 bar 多单按此顺序进内存队列，
        # 批量分配再按 bar_time+seq 稳定排序，保证「先产生的信号先拿资金」）。
        deferred_rows = db.query(LiveOrder).filter(
            LiveOrder.live_session_id == self.session_id,
            LiveOrder.status == "deferred",
        ).order_by(LiveOrder.id).all()
        today = now_shanghai().date()
        # 陈旧阈值 = 「上一交易日」而非日历天 -1（2026-11-09 修正）：旧实现用
        # today - 1 天，周五 defer → 周一启动会被误判陈旧（周五 < 周日）而丢弃。
        # 现在只丢「早于上一交易日」的残留：保住「当日 defer、次日（交易日）放行」。
        prev_trading_day = self._prev_trading_day(today)
        # 恢复行元快照（id/组合/策略/代码/方向/bar 日/数量）：commit 后 SessionLocal
        # （expire_on_commit=True）属性会过期，告警所需字段须在 commit 前取好。
        kept_meta: List[tuple] = []
        duplicate_meta: List[tuple] = []
        stale_meta: List[tuple] = []
        stale_dropped = 0
        duplicate_dropped = 0
        covered_dropped = 0
        seen_keys: Set[tuple] = set()
        for lo in deferred_rows:
            # C 陈旧 deferred 丢弃（恢复期兜底）：bar_time 早于「上一交易日」的单不再
            # 执行——多为前日及更早残留，跨多日后放行等于拿过期信号追单。置 canceled
            # + 原因，不转入内存、不提交、不删行（保留审计）。
            if lo.bar_time is not None and lo.bar_time.date() < prev_trading_day:
                lo.status = "canceled"
                lo.error_message = (
                    "stale_restart: 陈旧 deferred 单（bar_time=%s，早于上一交易日 %s），"
                    "重启恢复时丢弃" % (lo.bar_time, prev_trading_day.isoformat())
                )
                stale_dropped += 1
                stale_meta.append((
                    lo.id, lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                    (lo.trade_type or "").lower(), lo.bar_time.date(), lo.quantity,
                ))
                logger.warning(
                    "recover: drop stale deferred id=%s %s %s bar_time=%s "
                    "(session %s; older than prev trading day %s)",
                    lo.id, lo.trade_type, lo.stock_code, lo.bar_time,
                    self.session_id, prev_trading_day,
                )
                continue
            # A 幂等键去重（恢复期）：旧版本/手工回灌可能留下同键多行（同组合+策略+
            # 股票+方向+数量+signal_bar_date）。保留首个，其余置 canceled，避免同一
            # 逻辑单被放行两次（D6 能挡第二次提交，但会留下永不清理的 deferred 行）。
            row_day = lo.bar_time.date() if lo.bar_time else None
            key = (lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                   (lo.trade_type or "").lower(), lo.quantity, row_day)
            if key in seen_keys:
                lo.status = "canceled"
                lo.error_message = (
                    "duplicate_deferred: 重启恢复发现同键重复 deferred 行"
                    "（保留首行，本行取消）"
                )
                duplicate_dropped += 1
                duplicate_meta.append((
                    lo.id, lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                    (lo.trade_type or "").lower(), row_day, lo.quantity,
                ))
                logger.warning(
                    "recover: drop duplicate deferred id=%s %s %s qty=%s bar=%s "
                    "(session %s)",
                    lo.id, lo.trade_type, lo.stock_code, lo.quantity,
                    lo.bar_time, self.session_id,
                )
                continue
            seen_keys.add(key)
            # 外部/人工成交覆盖（2026-12-15）：该逻辑单已由人工点发送成交并补记为
            # external_deal → 重启不再恢复为 deferred（否则开盘档/次日再报一次）。
            # 2026-12-23（问题 A）：部分覆盖不再整单放行，恢复时直接按差额收缩数量；
            # 查询异常（None）不丢单，转交提交闸按 fail-closed「按已覆盖」拦截。
            _cov_day = lo.bar_time.date() if lo.bar_time is not None else None
            _cov = self._external_trade_cover(
                db, lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                lo.trade_type, _cov_day)
            _row_qty = int(lo.quantity or 0)
            if _cov is None:
                logger.warning(
                    "recover: external cover query failed for deferred id=%s %s %s "
                    "→ 保留行，提交闸将按已覆盖拦截 (session %s)",
                    lo.id, lo.trade_type, lo.stock_code, self.session_id)
            elif _row_qty > 0 and _cov >= _row_qty:
                lo.status = "canceled"
                lo.error_message = (
                    "external_covered: 重启恢复时发现人工/外部成交已覆盖（累计 %d 股），"
                    "撤销 deferred 防重复报单" % _cov)[:500]
                covered_dropped += 1
                logger.warning(
                    "recover: drop covered deferred id=%s %s %s qty=%s "
                    "(external filled %d; session %s)",
                    lo.id, lo.trade_type, lo.stock_code, lo.quantity,
                    _cov, self.session_id)
                continue
            elif _cov > 0:
                # 部分覆盖：只恢复「剩余量」，绝不按原量全量重放。
                lo.quantity = _row_qty - _cov
                logger.warning(
                    "recover: partial external cover deferred id=%s %s %s: "
                    "%d/%d covered → restore remaining %d (session %s)",
                    lo.id, lo.trade_type, lo.stock_code, _cov, _row_qty,
                    lo.quantity, self.session_id)
            # 隐式契约（P1#11，2026-11-16，刻意不新增列）：`live_orders` **没有**
            # signal_bar_date 列——deferred 单的「信号 bar 日」一律由 bar_time.date()
            # 重建（defer 定义即 signal_bar_date=bar_time 当日；_requeue_rejected_order
            # 会把 bar_time 写回原信号 bar 日以保持同一口径，盘前单存 _pre_open_bar_time）。
            # 改这里的口径必须同步 _release_signal_bar_deferred 的 due 计算、
            # _requeue_rejected_order 与 _retry_count_from_message 三条路径。
            try:
                order = OrderEvent(
                    strategy_id=lo.strategy_id,
                    portfolio_id=lo.portfolio_strategy_id,
                    stock_code=lo.stock_code,
                    trade_type=TradeType(lo.trade_type.upper()),
                    signal_type=(SignalType(lo.signal_type)
                                 if lo.signal_type else SignalType.CLOSE),
                    quantity=lo.quantity,
                    price=lo.price,
                    bar_time=lo.bar_time,
                    signal_name=lo.signal_name or "",
                    # defer 的定义即 signal_bar_date=bar_time 当日（放行条件
                    # bar_time.date() < 当前 bar 日期由此成立）
                    signal_bar_date=lo.bar_time.date() if lo.bar_time else None,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "deferred row rebuild failed id=%s (session %s)",
                    lo.id, self.session_id)
                continue
            # 保留 DB 行（不再删）：行 id 挂单上，放行提交成功时由 _submit_one_order
            # 删旧行建 submitted 新行；再次重启仍能从该行重建。DB 是权威足迹。
            order._deferred_row_id = lo.id
            # P1：读回「已顺延一次」标记（首次顺延写 error_message，重启后靠它
            # 阻止第二次顺延；第二个到期日正常取消）。
            if "deferred_extended:" in str(lo.error_message or ""):
                order._deferred_extended = True
            # 资金释放补放标记（重启后仍需等卖出回款，不能按常规路径抢报）
            if "awaiting_fund_release:" in str(lo.error_message or ""):
                order._awaiting_fund_release = True
            # P1-3：读回重排次数（写在同一 error_message 标记里），重启后仍受上限约束。
            retry_count = _retry_count_from_message(lo.error_message)
            if retry_count:
                order._deferred_retry_count = retry_count
            self._signal_bar_deferred.append(order)
            kept_meta.append((
                lo.id, lo.portfolio_strategy_id, lo.strategy_id, lo.stock_code,
                (lo.trade_type or "").lower(), row_day, lo.quantity,
            ))
        if deferred_rows:
            db.commit()
            logger.info(
                "recover: %d deferred daily-signal order(s) restored, %d stale "
                "dropped, %d duplicate dropped (session %s; rows kept in DB)",
                len(kept_meta), stale_dropped, duplicate_dropped, self.session_id)
            if covered_dropped:
                logger.warning(
                    "recover: %d deferred row(s) dropped: already covered by "
                    "external/manual trade (session %s)",
                    covered_dropped, self.session_id)
        # P0（2026-11-09）：陈旧 deferred 丢弃必须可见——旧实现只留 WARNING 日志，
        # 重启后单子静默消失（工作台无事件）。逐单发 risk 事件 +（可选）TQ 告警。
        for m in stale_meta:
            msg = (
                "重启恢复丢弃陈旧 deferred 单：%s %s 数量=%s bar_time=%s 早于上一"
                "交易日 %s（该日无行情或跨多日未放行），未下单"
                % ((m[4] or "").upper() or "-", m[3], m[6], m[5],
                   prev_trading_day.isoformat())
            )
            self._emit_risk_safe({
                "session_id": self.session_id,
                "rule": "deferred_dropped_stale",
                "row_id": m[0],
                "portfolio_id": m[1],
                "strategy_id": m[2],
                "stock_code": m[3],
                "trade_type": m[4],
                "quantity": m[6],
                "bar_date": m[5].isoformat() if m[5] else None,
                "prev_trading_day": prev_trading_day.isoformat(),
                "message": msg,
            }, persist=True)
            self._alert_message_safe("【实盘】%s" % msg)
        # D 恢复期异常告警（走既有 risk 事件流；只提示人工确认，不阻断启动）：
        # ① 重建条数超阈值：疑似日线轮被重复驱动 / 旧重复行未清理；
        # ② 同键多行（A 幂等键穿透，旧版本遗留）：同股同向同量同日多笔，可能是重复
        #    买卖单。分组键与 A 的去重键一致（含 strategy/quantity），避免把「同组合
        #    多策略各自止损」「同策略分批减仓」这类合法多笔误报为异常。
        if kept_meta:
            if len(kept_meta) > DEFERRED_RECOVER_ALERT_THRESHOLD:
                codes = sorted({m[3] for m in kept_meta})
                msg = (
                    "重启恢复发现 %d 条 deferred 日线单（阈值 %d），涉及 %s："
                    "疑似日线轮被重复驱动或旧重复行未清理，请人工确认后继续交易"
                    % (len(kept_meta), DEFERRED_RECOVER_ALERT_THRESHOLD, "、".join(codes))
                )
                logger.warning("recover: %s (session %s)", msg, self.session_id)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "rule": "deferred_recover_volume",
                    "count": len(kept_meta),
                    "threshold": DEFERRED_RECOVER_ALERT_THRESHOLD,
                    "stock_codes": codes,
                    "message": msg,
                })
            groups: Dict[tuple, List[tuple]] = {}
            for m in list(kept_meta) + list(duplicate_meta):
                # 键 = (组合, 策略, 代码, 方向, bar 日, 数量)
                groups.setdefault((m[1], m[2], m[3], m[4], m[5], m[6]), []).append(m)
            for key, metas in groups.items():
                if len(metas) < 2:
                    continue
                row_ids = [m[0] for m in metas]
                kept_id = min(row_ids)   # 去重保留最小 row id，其余已置 canceled
                msg = (
                    "重启恢复发现同键 deferred 多行（%s %s %s 数量=%s）：row id=%s，"
                    "已自动取消重复行（保留 row id=%s），疑似重复买卖单，需人工确认"
                    % (key[2], (key[3] or "").upper(), key[4], key[5], row_ids, kept_id)
                )
                logger.warning("recover: %s (session %s)", msg, self.session_id)
                self._emit("risk", {
                    "session_id": self.session_id,
                    "rule": "deferred_recover_duplicate",
                    "stock_code": key[2],
                    "trade_type": (key[3] or "").upper(),
                    "bar_date": key[4].isoformat() if key[4] else None,
                    "quantity": key[5],
                    "count": len(metas),
                    "row_ids": row_ids,
                    "message": msg,
                })
        # P1#2（2026-11-16）：拆单子队列只存在内存，重启即丢——这里用持久足迹
        # （bar 幂等标记 seq>0 + 子单行）反查「目标量 − 已成交量」是否还有未提交
        # 剩余量，不一致即告警（只提示，不自动补单）。
        self._audit_split_children_on_recover(db)
        # 日切幂等跨重启：当日日线信号已落库 → 恢复 DailyCloser 内存标记，
        # 防启动重驱动当日日线轮重复 defer/trigger（2026-11-03 实证 57 条重复）。
        # B（advance_close_enabled=1）时 14:50 提前轮次也会写当日 live_signals，
        # 这里不能据此判定「15:05 收盘落定轮次已跑」——否则周五/月末重启会跳过
        # 当日 1w/1mon 周期末轮次。B 开启时交给 daily_bars_done_date 判定。
        _today = now_shanghai().date()
        _has_today = db.query(LiveSignal.id).filter(
            LiveSignal.live_session_id == self.session_id,
            LiveSignal.bar_time == datetime.combine(_today, datetime.min.time()),
        ).first()
        if _has_today and not getattr(self, "_advance_close_enabled_cfg", False):
            self._closer.last_daily_bar_date = _today
            logger.info(
                "recover: today's daily bar already driven, skip re-drive "
                "(session %s)", self.session_id)
        # 启动期顺序：先导入外部持仓，再对账。recover 的虚拟账本只来自 live_trades
        # 重放，柜台原有持仓（有仓无账）此刻尚未导入；直接对账会产出
        # 「virtual=0 / real=5300」假差异（重启瞬间旧照片 + 假告警）。
        # 读取失败/导入异常不吞问题：跳过导入，仍按原逻辑对账，真实差异照旧保留。
        try:
            overview = self._read_account_overview()
            if overview is not None:
                _, positions = overview
                self._import_external_positions(
                    db, positions, now_shanghai(),
                    anchored_codes=anchored_codes)
                # 继承仓（有仓无账）在上一轮补种时还不在 ctx.positions 里，三级重算
                # 全被跳过，峰值只能靠导入路径的 prev_hp/成本兜底。导入后补一次，
                # skip_keys 排除已补过的票（不重复取数、不重复写表）。
                self._seed_position_peaks(
                    db, ports_by_id, first_buy_at, skip_keys=seeded_keys)
                # 导入会顺带落「池外仓汇总」决策事件（观测）；recover 末尾无统一
                # commit，这里显式提交，避免事件随 Session 关闭被回滚。
                db.commit()
        except Exception:  # noqa: BLE001
            logger.exception(
                "recover: startup external position import failed (session %s)",
                self.session_id)
        # D3：虚拟持仓 vs 桥实际 /positions 对账（仅告警不修正，见 _reconcile_positions）
        self._reconcile_positions()

    def _reconcile_positions(self) -> bool:
        """D3：对账——虚拟持仓(按 code 聚合) vs 桥实际 /positions，不一致仅记录+告警。

        recover 重建的虚拟持仓以 live_trades 为唯一源；桥 /positions 是账户真实持仓。
        比对口径：按 stock_code 聚合所有组合策略虚拟净持仓 vs 桥 volume。
        差异记 `_reconcile_mismatches` + 告警日志 + risk SSE 事件（I-7：工作台事件
        日志立即可见，无需翻 Core 日志），**不自动修正账面**（首期安全：
        在途单未回填/桥行情延迟期可能假不一致，自动修正反而引入错账；真机跑顺后
        如需自动校准再放开）。桥离线 → 记日志跳过（保留上次差异结果，不闪空）。
        附加提示：实际有仓但虚拟无仓（如 Core 宕机期手动下单）也记录，供人工核对。

        返回本轮是否成功算得差异（True）还是因读数不可用/不可信而跳过（False）。
        跳过时不清空也不改写 `_reconcile_mismatches`，且调用方不得据此清账。
        """
        try:
            rows = self._dispatcher.query_positions()
        except BridgeUnavailableError:
            logger.warning("reconcile skipped: bridge offline (session %s)", self.session_id)
            return False
        if rows is None:
            # 读失败 ≠ 真空仓：保留上次对账结果，不能把 real 当 0 算差异。
            logger.warning(
                "reconcile skipped: positions unavailable (session %s): %s",
                self.session_id,
                getattr(self._dispatcher, "last_error", "") or "unknown")
            return False
        if not rows:
            # 空表 ≠ 真空仓（2026-11-19 实证：收盘后 TQ 静默返回空持仓 + 资产字段
            # 缺失，旧实现把 real 当 0 → 收盘对账把四只虚拟持仓按「人工清仓」清零）。
            # 与快照同判据：空持仓必须资产可读且能证明「全部为现金/市值≈0」才可信；
            # 否则跳过对账、留痕，绝不作为清账依据。
            asset = self._read_account_asset()
            if not self._account_read_trustworthy(asset, rows):
                logger.warning(
                    "reconcile skipped: untrusted empty account read (session %s): "
                    "positions=0 row(s), asset_keys=%s → 不按空持仓清账；"
                    "上次对账结果保留",
                    self.session_id,
                    sorted(asset.keys()) if isinstance(asset, dict) else [])
                return False
        real: Dict[str, int] = {}
        for r in rows:
            inst = r.get("instrument")
            exch = r.get("exchange")
            vol = r.get("volume")
            if inst and exch and vol is not None:
                real["%s.%s" % (inst, exch)] = int(vol)
        virtual: Dict[str, int] = {}
        for port in self.portfolios:
            for ctx in port.strategies:
                for code, pos in ctx.positions.items():
                    if pos.quantity == 0:
                        continue
                    virtual[code] = virtual.get(code, 0) + pos.quantity
        diffs = []
        for code in sorted(set(real) | set(virtual)):
            v = virtual.get(code, 0)
            r = real.get(code, 0)
            if v == r:
                continue
            diffs.append((code, v, r))
            # I-7（audit）：差异推 risk 事件（形状照既有 risk：rule + message）
            self._emit("risk", {
                "rule": "reconcile_mismatch",
                "stock_code": code,
                "virtual": v,
                "real": r,
                "diff": v - r,
                "message": "持仓对账差异 %s：虚拟=%d 桥实际=%d 差=%d" % (code, v, r, v - r),
            })
            logger.warning(
                "reconcile mismatch (session %s) %s: virtual=%d real=%d diff=%d",
                self.session_id, code, v, r, v - r,
            )
        self._set_reconcile_mismatches(diffs)
        return True

    def _set_reconcile_mismatches(
        self, diffs, computed_at: Optional[datetime] = None
    ) -> None:
        """整体替换对账面（空集也清空——旧照片不能留到下一次对账）。

        只在成功算得差异时调用；读取/计算失败路径不调用 → 保留旧值与旧时间戳。
        computed_at 为本次差异的计算时点，每行携带，前端据此显示「算于何时」。
        """
        stamp = (computed_at or now_shanghai()).isoformat()
        self._reconcile_mismatches = [
            {"code": code, "virtual": v, "real": r, "diff": v - r,
             "computed_at": stamp}
            for code, v, r in diffs
        ]

    def _apply_close_counter_correction(self, now: Optional[datetime] = None) -> int:
        """收盘对账：按柜台口径修正虚拟台账（每交易日一次，幂等）+ 保留审计行。

        只处理「虚拟有量、柜台整行缺失」的代码（人工/外部清仓）：清零虚拟持仓 +
        按账面成本退回虚拟现金 + 落 ``manual_intervention`` 审计
        （action=apply / reason=close_reconcile_counter_zero，含代码、虚拟量、
        真实量、差额、方向），可回溯「哪一天因为什么被修正过」。

        不处理柜台有量而虚拟缺失/偏少的方向：池外仓由 ``out_of_pool_position``
        口径隔离，池内仓由每轮采集的导入/镜面覆盖处理；有在途单的代码一律跳过
        （成交可能仍在路上，交给 expire/backfill 收口）。
        """
        targets = [
            m for m in self._reconcile_mismatches
            if int(m.get("virtual") or 0) > 0 and not int(m.get("real") or 0)
        ]
        if not targets:
            return 0
        query_date = (now or now_shanghai()).date()
        db = self._db_session_factory()
        cleared: list = []
        try:
            inflight = {
                row[0] for row in db.query(LiveOrder.stock_code).filter(
                    LiveOrder.live_session_id == self.session_id,
                    LiveOrder.status.in_(["submitted", "partial"]),
                ).all()
            }
            for m in targets:
                code = m["code"]
                if code in inflight:
                    continue
                for port in self.ctx.portfolios:
                    for ctx in (getattr(port, "strategies", None) or []):
                        pos = (getattr(ctx, "positions", None) or {}).get(code)
                        if pos is None or pos.quantity <= 0:
                            continue
                        qty = pos.quantity
                        released = (pos.avg_cost or Decimal("0")) * Decimal(int(qty))
                        with self._book_lock:
                            self._credit_released_value(
                                port, released, "close_reconcile")
                            pos.mirror_bridge(0, 0, None, query_date)
                        self._note_manual_intervention(
                            db, code, qty, 0, direction="decrease",
                            reason="close_reconcile_counter_zero", action="apply",
                            source="close_reconcile", portfolio_id=port.portfolio_id)
                        cleared.append(code)
            db.commit()
        except Exception:  # noqa: BLE001 — 修正失败不阻断收盘流程，只留日志
            db.rollback()
            logger.exception(
                "close counter correction failed (session %s)", self.session_id)
            return 0
        finally:
            db.close()
        if cleared:
            done = set(cleared)
            self._reconcile_mismatches = [
                m for m in self._reconcile_mismatches if m["code"] not in done
            ]
            logger.warning(
                "close reconcile: virtual ledger corrected to counter for %s "
                "(session %s)", ", ".join(sorted(done)), self.session_id)
        return len(cleared)

    def _maybe_reconcile_after_close(self, now: Optional[datetime] = None) -> None:
        """I-7（audit）：每日收盘清扫完成后复查一次对账（幂等，每交易日一次）。

        挂点在 _tick_main 的 _maybe_close_sweep 之后：此时在途单已终态收敛、
        成交已回填，对账差异最可信。用 closer 的 last_close_sweep_date 判定
        「清扫已完成」（deferred 重试轮不置位 → 顺延到清扫真正完成的那轮）。
        """
        today = (now or now_shanghai()).date()
        if self._last_reconcile_date == today:
            return
        if self._last_close_sweep_date != today:
            return
        # 读数不可用/不可信时本轮跳过：不落「今日已对账」标记（下一轮 tick 重试），
        # 也绝不进入柜台口径清零——不可信读数不能作为清账依据（2026-11-19 实证）。
        if not self._reconcile_positions():
            logger.warning(
                "close reconcile deferred (session %s, %s): 账户读数不可用/不可信，"
                "本轮跳过柜台口径清零，下一轮 tick 重试", self.session_id, today)
            return
        self._last_reconcile_date = today
        # 人工干预收口（2026-11-11）：收盘后把「虚拟有、柜台整行缺失」的仓按柜台
        # 口径清零并留审计；只修正这一方向，不做反向写入或对池外仓动手。
        self._apply_close_counter_correction(now)

    @property
    def reconcile_mismatches(self) -> List[dict]:
        """I-7：最近一次对账差异摘要（[] = 无差异/未对账），session API 序列化用。"""
        return self._reconcile_mismatches

    @property
    def bridge_online(self) -> bool:
        """桥是否在线（心跳/下单成功为 True，离线暂停期间为 False）。"""
        return self._bridge_online

    @property
    def pending_orders_count(self) -> int:
        """在途未完结单数（submitted/partial），供 session API 桥状态并入（G7）。"""
        return len(self._pending_orders)

    @property
    def last_backfill_time(self) -> Optional[datetime]:
        """最近一次 /deals 成交回报回填时点（None=尚无回填）。"""
        return self._last_backfill_time

    @property
    def dispatcher(self):
        """暴露 dispatcher 供桥状态查询等只读访问。"""
        return self._dispatcher
